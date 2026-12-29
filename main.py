import asyncio
import json
import logging
import os
import re
import sys
import threading
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone

# Fix for Python 3.14: Pyrogram needs an event loop before import
try:
    asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait
from pyrogram.raw.functions.channels import GetChannels
from pyrogram.raw.types import InputChannel
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)

API_ID = int(os.environ.get("API_ID", 0) or 0)
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ALLOWED_USERS = [
    int(x)
    for x in os.environ.get("ALLOWED_USERS", "").split(",")
    if x.strip().isdigit()
]
ADMIN_FILTER = filters.user(ALLOWED_USERS) if ALLOWED_USERS else filters.all
FILTER_CHANNEL = os.environ.get("FILTER_CHANNEL", "").strip()
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
OMDB_API_KEY = os.environ.get("OMDB_API_KEY", "").strip()
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
DATA_FILE = os.environ.get("DATA_FILE", "filters.json")
DB_PEER_HASH = os.environ.get("DB_PEER_HASH", "").strip()
DB_PEER_HASH_FILE = os.path.join(
    tempfile.gettempdir(), "db_peer_hash.txt"
)
BOT_VERSION = "v32"
_watch_lock = asyncio.Lock()
MMT = timezone(timedelta(hours=6, minutes=30), name="MMT")
POSTERFIX_CHANNEL = os.environ.get("POSTERFIX_CHANNEL", "-1003753299714").strip()
POSTERFIX_FROM = os.environ.get("POSTERFIX_FROM", "2026-12-11").strip()
POSTERFIX_MAX = int(os.environ.get("POSTERFIX_MAX", "400"))
POSTERFIX_DELAY = float(os.environ.get("POSTERFIX_DELAY", "3.0"))

URL_PATTERN = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
MYANMAR_PATTERN = re.compile(r"[\u1000-\u109F]")
NUM_TOKEN_PATTERN = re.compile(r"(?<![\w])[0-9]+(?:[.,/\-]?[0-9]+)*(?![\w])", re.UNICODE)
LEAD_NUM_PATTERN = re.compile(r"^#?\s*[0-9]+(?:[.,:\-]\s*|\s+)(?=\S)")
AUTO_DELETE_PATTERN = re.compile(
    r"Auto\s?Delete|Save\s?Message|Forward|forward|AutoDelete|မိနစ်|Auto ?delete",
    re.IGNORECASE | re.UNICODE,
)
EMOJI_PATTERN = re.compile(
    "["
    "\U0001F000-\U0001FFFF"
    "\u2600-\u27BF"
    "\u2300-\u23FF"
    "\u2B00-\u2BFF"
    "\uFE0F"
    "\u200D"
    "\u3030"
    "\u303D"
    "\u00A9"
    "\u00AE"
    "\u2122"
    "\u2190-\u21FF"
    "\U0001F1E6-\U0001F1FF"
    "]",
    re.UNICODE,
)
JUNK_PATTERNS = [
    r"auto\s*delete",
    r"auto.?gone",
    r"5\s*minute",
    r"5\s*မိနစ်",
    r"save\s*message",
    r"saved\s*messages",
    r"forward.*copy\s*link",
    r"delete.*in.*(min|hour)",
]

app = Client(
    "movie_filter_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)


class Store:
    def __init__(self):
        self.mongo = None
        self.movies_col = None
        if MONGODB_URI:
            try:
                from pymongo import MongoClient

                self.client = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=5000)
                try:
                    db = self.client.get_default_database()
                except Exception:
                    db = None
                if db is None:
                    db = self.client["movie_filter"]
                self.movies_col = db["movies"]
                self.pending_col = db["pending"]
                self.db = db
                self.client.admin.command("ping")
                self.mongo = True
                logger.info("MongoDB connected")
            except Exception as e:
                logger.error(f"MongoDB connection failed, using JSON file: {e}")
                self.mongo = None

    def next_num(self):
        if self.mongo:
            doc = self.movies_col.find_one_and_update(
                {"_id": "counter"},
                {"$inc": {"n": 1}},
                upsert=True,
                return_document=True,
            )
            return doc["n"]
        data = load_json()
        n = data.get("next_num", 1)
        data["next_num"] = n + 1
        save_json(data)
        return n

    def add_movie(self, rec):
        if self.mongo:
            rec["_id"] = rec["num"]
            self.movies_col.replace_one({"_id": rec["num"]}, rec, upsert=True)
            return
        data = load_json()
        data.setdefault("movies", [])
        data["movies"] = [m for m in data["movies"] if m.get("num") != rec["num"]]
        data["movies"].append(rec)
        save_json(data)

    def all_movies(self):
        if self.mongo:
            return list(self.movies_col.find({"_id": {"$ne": "counter"}}))
        return load_json().get("movies", [])

    def count(self):
        if self.mongo:
            return self.movies_col.count_documents({"_id": {"$ne": "counter"}})
        return len(load_json().get("movies", []))

    def save_pending(self, user_id, items):
        if self.mongo:
            self.pending_col.replace_one(
                {"_id": user_id},
                {"_id": user_id, "items": items},
                upsert=True,
            )
            return
        data = load_json()
        data["pending"] = items
        save_json(data)

    def load_pending(self):
        if self.mongo:
            doc = self.pending_col.find_one({"_id": None})
            return (doc or {}).get("items", [])
        return load_json().get("pending", [])

    def clear_pending(self):
        if self.mongo:
            self.pending_col.delete_many({})
            return
        data = load_json()
        data.pop("pending", None)
        save_json(data)

    def get_watch_session(self):
        if not self.mongo:
            return ""
        try:
            doc = self.db["watch_session"].find_one({"_id": "main"})
            return str((doc or {}).get("session", "") or "").strip()
        except Exception as exc:
            logger.warning(f"watch session read failed: {exc}")
            return ""

    def set_watch_session(self, session):
        if not self.mongo:
            return False
        try:
            self.db["watch_session"].replace_one(
                {"_id": "main"},
                {"_id": "main", "session": str(session).strip()},
                upsert=True,
            )
            return True
        except Exception as exc:
            logger.error(f"watch session save failed: {exc}")
            return False


def load_json():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_json(data):
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"save_json: {e}")


store = Store()
pending = []
current_tag = ""
pending_logins = {}


def clean_text(text):
    if not text:
        return ""
    text = URL_PATTERN.sub(" ", text)
    text = EMOJI_PATTERN.sub("", text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if MYANMAR_PATTERN.search(line):
            continue
        low = line.lower()
        if any(re.search(p, low) for p in JUNK_PATTERNS):
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


SEASON_EP_RE = re.compile(
    r'\bS\d{1,3}[\s\-–]?E\s?\d{1,4}\b'
    r'|\bS\s?\d{1,3}[\s\-–]?EP?\s?\d{1,4}\b'
    r'|\bSeason\s*\d{1,3}(?:\s*(?:and|&|,)?\s*Episode\s*\d{1,4})?'
    r'|\bEpisode\s*\d{1,4}\b',
    re.I)


def find_season_episode(text):
    if not text:
        return ""
    m = SEASON_EP_RE.search(text)
    if not m:
        return ""
    return re.sub(r'\s+', ' ', m.group(0)).strip()


def extract_movie_name(text):
    if not text:
        return ""
    se = find_season_episode(text)
    m = re.search(r'[\w .\-()\'&,]+\.(?:mp4|mkv|avi|mov|wmv|flv|webm)', text, re.I)
    if m:
        name = m.group(0).strip()
        name = re.sub(r'^copy of\s+', '', name, flags=re.I)
        name = re.sub(r'^[^\w()\[\]]+', '', name)
        name = re.sub(r'^\[[^\]]*\]\s*', '', name)
        name = re.sub(r'^\d{1,3}\.\s*(?=[A-Za-z])', '', name)
        paren = re.match(r'^\(([^)]*)\)\s*', name)
        if paren and not find_season_episode(paren.group(1)):
            name = re.sub(r'^\([^)]*\)\s*', '', name)
        name = re.sub(r'\s{2,}', ' ', name).strip()
        if se and not find_season_episode(name):
            name = f"{se} {name}".strip()
        return name
    junk_re = re.compile(
        r'filesize|duration|join|subscribe|vip|ads?\b|https?://|t\.me|'
        r'quality|language|imdb|rated\b|directed|\bcast\b|release|channel', re.I)
    label_re = re.compile(r'^(?:file\s*name|filename|title|name)\s*[:\-–]?\s*', re.I)
    for raw_line in text.splitlines():
        line = label_re.sub('', clean_text(raw_line)).strip()
        if line and not junk_re.search(line):
            if se and not find_season_episode(line):
                line = f"{se} {line}".strip()
            return line
    return ""
def clean_save_caption(text):
    if not text:
        return ""
    text = EMOJI_PATTERN.sub("", text)
    lines = []
    for line in text.splitlines():
        if AUTO_DELETE_PATTERN.search(line):
            continue
        line = re.sub(r"[ \t]+", " ", line).strip(" .-,")
        if not line:
            continue
        lines.append(line)
    cleaned = "\n".join(lines)
    cleaned = LEAD_NUM_PATTERN.sub("", cleaned)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned)
    return cleaned.strip()


def clean_movie_caption(text):
    if not text:
        return ""
    extracted = extract_movie_name(text)
    if extracted:
        text = extracted
    text = EMOJI_PATTERN.sub("", text)
    text = re.sub(r"[-–—]+", " ", text)
    text = clean_save_caption(text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip(" .-,")


SCRIPT_COUNTRY = [
    (r"[\uAC00-\uD7AF]", "#korean"),
    (r"[\u0E00-\u0E7F]", "#thai"),
    (r"[\u3040-\u30FF]", "#japanese"),
    (r"[\u4E00-\u9FFF]", "#chinese"),
    (r"[\u0900-\u097F]", "#indian"),
    (r"[\u0600-\u06FF]", "#arabic"),
]

BURMESE_KEYWORDS = [
    ("တောင်ကိုရီးယား", "#korean"),
    ("ကိုရီးယား", "#korean"),
    ("ထိုင်း", "#thai"),
    ("ဂျပန်", "#japanese"),
    ("တရုတ်", "#chinese"),
    ("တိုင်ဝမ်", "#chinese"),
    ("ဟောင်ကောင်", "#chinese"),
    ("အိန္ဒိယ", "#indian"),
    ("ဗီယက်နမ်", "#vietnamese"),
    ("အင်ဒိုနီးရှား", "#indonesian"),
    ("အင်ဒို", "#indonesian"),
    ("ဖိလစ်ပိုင်", "#filipino"),
    ("ဖိလစပ်", "#filipino"),
    ("မလေးရှား", "#malay"),
    ("မလေး", "#malay"),
    ("အာရပ်", "#arabic"),
    ("ဟောလိဝုဒ်", "#hollywood"),
    ("အမေရိကန်", "#hollywood"),
    ("အင်္ဂလိပ်", "#hollywood"),
    ("မြန်မာ့", "#burmese"),
    ("မြန်မာ", "#burmese"),
]

KEYWORD_COUNTRY = [
    ("korean", "#korean"),
    ("korea", "#korean"),
    ("thailand", "#thai"),
    ("thai", "#thai"),
    ("chinese", "#chinese"),
    ("china", "#chinese"),
    ("taiwan", "#chinese"),
    ("japanese", "#japanese"),
    ("japan", "#japanese"),
    ("hindi", "#indian"),
    ("tamil", "#indian"),
    ("telugu", "#indian"),
    ("bollywood", "#indian"),
    ("indian", "#indian"),
    ("india", "#indian"),
    ("burmese", "#burmese"),
    ("myanmar", "#burmese"),
    ("vietnamese", "#vietnamese"),
    ("vietnam", "#vietnamese"),
    ("indonesian", "#indonesian"),
    ("indonesia", "#indonesian"),
    ("filipino", "#filipino"),
    ("pinoy", "#filipino"),
    ("philippines", "#filipino"),
    ("malay", "#malay"),
    ("malaysia", "#malay"),
    ("arabic", "#arabic"),
    ("arab", "#arabic"),
    ("hollywood", "#hollywood"),
    ("english", "#hollywood"),
    ("usa", "#hollywood"),
    ("american", "#hollywood"),
]


def detect_country(text):
    if not text:
        return ""
    for pattern, tag in SCRIPT_COUNTRY:
        if re.search(pattern, text):
            return tag
    for kw, tag in BURMESE_KEYWORDS:
        if kw in text:
            return tag
    low = text.lower()
    for kw, tag in KEYWORD_COUNTRY:
        if kw in low:
            return tag
    return ""


COMMON_COUNTRY_MAP = [
    ("south korea", "#korean"),
    ("north korea", "#korean"),
    ("korea", "#korean"),
    ("thailand", "#thai"),
    ("japan", "#japanese"),
    ("hong kong", "#chinese"),
    ("taiwan", "#chinese"),
    ("china", "#chinese"),
    ("india", "#indian"),
    ("myanmar", "#burmese"),
    ("burma", "#burmese"),
    ("vietnam", "#vietnamese"),
    ("indonesia", "#indonesian"),
    ("philippines", "#filipino"),
    ("malaysia", "#malay"),
    ("egypt", "#arabic"),
    ("saudi arabia", "#arabic"),
    ("united arab emirates", "#arabic"),
    ("iraq", "#arabic"),
    ("syria", "#arabic"),
    ("jordan", "#arabic"),
    ("lebanon", "#arabic"),
    ("morocco", "#arabic"),
    ("algeria", "#arabic"),
    ("tunisia", "#arabic"),
    ("qatar", "#arabic"),
    ("kuwait", "#arabic"),
    ("oman", "#arabic"),
    ("bahrain", "#arabic"),
    ("usa", "#hollywood"),
    ("united states", "#hollywood"),
    ("united kingdom", "#hollywood"),
    ("uk", "#hollywood"),
    ("canada", "#hollywood"),
    ("australia", "#hollywood"),
    ("new zealand", "#hollywood"),
    ("france", "#hollywood"),
    ("germany", "#hollywood"),
    ("spain", "#hollywood"),
    ("italy", "#hollywood"),
    ("mexico", "#hollywood"),
    ("brazil", "#hollywood"),
    ("argentina", "#hollywood"),
    ("russia", "#hollywood"),
    ("ireland", "#hollywood"),
    ("sweden", "#hollywood"),
    ("denmark", "#hollywood"),
    ("norway", "#hollywood"),
    ("finland", "#hollywood"),
    ("poland", "#hollywood"),
]


def country_to_tag(country):
    if not country:
        return ""
    low = country.lower()
    for kw, tag in COMMON_COUNTRY_MAP:
        if kw in low:
            return tag
    return ""


LANG_TO_TAG = {
    "ko": "#korean",
    "th": "#thai",
    "ja": "#japanese",
    "zh": "#chinese",
    "hi": "#indian",
    "ta": "#indian",
    "te": "#indian",
    "kn": "#indian",
    "ml": "#indian",
    "bn": "#indian",
    "pa": "#indian",
    "my": "#burmese",
    "vi": "#vietnamese",
    "id": "#indonesian",
    "tl": "#filipino",
    "ms": "#malay",
    "ar": "#arabic",
    "en": "#hollywood",
    "es": "#hollywood",
    "fr": "#hollywood",
    "de": "#hollywood",
    "it": "#hollywood",
    "ru": "#hollywood",
    "pt": "#hollywood",
    "sv": "#hollywood",
    "da": "#hollywood",
    "no": "#hollywood",
    "fi": "#hollywood",
    "pl": "#hollywood",
    "nl": "#hollywood",
}


ISO_COUNTRY_TO_TAG = {
    "KR": "#korean",
    "KP": "#korean",
    "TH": "#thai",
    "JP": "#japanese",
    "CN": "#chinese",
    "TW": "#chinese",
    "HK": "#chinese",
    "IN": "#indian",
    "LK": "#indian",
    "MM": "#burmese",
    "VN": "#vietnamese",
    "ID": "#indonesian",
    "PH": "#filipino",
    "MY": "#malay",
    "SG": "#malay",
    "AE": "#arabic",
    "SA": "#arabic",
    "EG": "#arabic",
    "IQ": "#arabic",
    "JO": "#arabic",
    "LB": "#arabic",
    "QA": "#arabic",
    "KW": "#arabic",
    "OM": "#arabic",
    "BH": "#arabic",
    "US": "#hollywood",
    "GB": "#hollywood",
    "CA": "#hollywood",
    "AU": "#hollywood",
    "NZ": "#hollywood",
    "FR": "#hollywood",
    "DE": "#hollywood",
    "ES": "#hollywood",
    "IT": "#hollywood",
    "MX": "#hollywood",
    "BR": "#hollywood",
    "AR": "#hollywood",
    "RU": "#hollywood",
    "IE": "#hollywood",
    "SE": "#hollywood",
    "DK": "#hollywood",
    "NO": "#hollywood",
    "FI": "#hollywood",
    "PL": "#hollywood",
    "NL": "#hollywood",
    "ZA": "#hollywood",
}


LOOKUP_CACHE = {}


def tmdb_lookup(title):
    if not TMDB_API_KEY or not title:
        return ""
    if title in LOOKUP_CACHE:
        return LOOKUP_CACHE[title]
    try:
        import json as _json
        import urllib.parse as _up
        import urllib.request as _ur

        q = _up.quote(title)
        bearer = TMDB_API_KEY.startswith("eyJ")
        if bearer:
            search_url = f"https://api.themoviedb.org/3/search/movie?query={q}"
            headers = {"Authorization": f"Bearer {TMDB_API_KEY}", "Accept": "application/json"}
            req = _ur.Request(search_url, headers=headers)
        else:
            search_url = f"https://api.themoviedb.org/3/search/movie?api_key={TMDB_API_KEY}&query={q}"
            req = _ur.Request(search_url)

        with _ur.urlopen(req, timeout=6) as r:
            data = _json.load(r)
        results = data.get("results") or []

        def pick_tag(codes):
            codes = [str(c).upper() for c in (codes or [])]
            found = [ISO_COUNTRY_TO_TAG[c] for c in codes if c in ISO_COUNTRY_TO_TAG]
            for t in found:
                if t != "#hollywood":
                    return t
            return found[0] if found else ""

        tag = ""
        matched = None
        if results:
            qv = set(re.findall(r"[a-z0-9]+", title.lower()))
            best = results[0]
            best_score = 0
            for res in results[:10]:
                rv = set(re.findall(r"[a-z0-9]+", (res.get("title") or "").lower()))
                score = len(qv & rv)
                if score > best_score:
                    best_score = score
                    best = res
            matched = best
            tag = pick_tag(matched.get("origin_country") or [])
            if not tag and matched.get("id"):
                if bearer:
                    detail_url = f"https://api.themoviedb.org/3/movie/{matched['id']}"
                    req2 = _ur.Request(detail_url, headers=headers)
                else:
                    detail_url = f"https://api.themoviedb.org/3/movie/{matched['id']}?api_key={TMDB_API_KEY}"
                    req2 = _ur.Request(detail_url)
                with _ur.urlopen(req2, timeout=6) as r2:
                    detail = _json.load(r2)
                pcs = []
                for pc in detail.get("production_countries") or []:
                    t2 = country_to_tag(pc.get("name") or "")
                    if t2:
                        pcs.append(t2)
                for t2 in pcs:
                    if t2 != "#hollywood":
                        tag = t2
                        break
                if not tag and pcs:
                    tag = pcs[0]
            if not tag:
                lang = (matched.get("original_language") or "").lower()
                tag = LANG_TO_TAG.get(lang, "")
        matched_info = ""
        if matched:
            y = (matched.get("release_date") or "")[:4]
            matched_info = f"{matched.get('title')} {('(' + y + ')') if y else ''}"
        logger.info(
            f"tmdb tag for {title!r}: matched={matched_info!r} "
            f"origin={matched.get('origin_country') if matched else None} -> {tag or '(none)'}"
        )
        LOOKUP_CACHE[title] = tag
        return tag
    except Exception as e:
        logger.error(f"tmdb lookup ({title}): {e}")
        LOOKUP_CACHE[title] = ""
    return ""


def omdb_lookup(title):
    if not OMDB_API_KEY or not title:
        return ""
    key = "omdb:" + title
    if key in LOOKUP_CACHE:
        return LOOKUP_CACHE[key]
    try:
        import json as _json
        import urllib.parse as _up
        import urllib.request as _ur

        q = _up.quote(title)
        url = f"https://www.omdbapi.com/?t={q}&apikey={OMDB_API_KEY}"
        with _ur.urlopen(url, timeout=5) as r:
            data = _json.load(r)
        country = ""
        if data.get("Response") == "True":
            country = (data.get("Country") or "").strip()
        LOOKUP_CACHE[key] = country
        return country
    except Exception as e:
        logger.error(f"omdb lookup ({title}): {e}")
        LOOKUP_CACHE[key] = ""
    return ""


def extract_title(text):
    if not text:
        return ""
    first = [l for l in text.splitlines() if l.strip()]
    if not first:
        return ""
    title = re.sub(
        r"\b(1080p|2160p|720p|480p|4k|8k|bluray|hdrip|webrip|hdtv|web)\b",
        "",
        first[0],
        flags=re.IGNORECASE,
    )
    title = re.sub(r"[^\w\s\-_().,']", "", title)
    title = re.sub(r"\s{2,}", " ", title).strip(" .-")
    return title


def msg_media_file(message):
    for attr in ("video", "document", "audio", "photo", "animation", "voice"):
        obj = getattr(message, attr, None)
        if obj is not None:
            return attr, obj
    return None, None


async def send_media(client, chat_id, message, caption=None):
    attr, obj = msg_media_file(message)
    if attr == "video":
        return await client.send_video(
            chat_id,
            obj.file_id,
            file_name=obj.file_name,
            caption=caption,
            supports_streaming=True,
        )
    if attr == "document":
        return await client.send_document(
            chat_id,
            obj.file_id,
            file_name=obj.file_name,
            caption=caption,
        )
    if attr == "audio":
        return await client.send_audio(
            chat_id,
            obj.file_id,
            file_name=obj.file_name,
            caption=caption,
        )
    if attr == "photo":
        return await client.send_photo(chat_id, obj.file_id, caption=caption)
    if attr == "animation":
        return await client.send_animation(chat_id, obj.file_id, caption=caption)
    if attr == "voice":
        return await client.send_voice(chat_id, obj.file_id, caption=caption)
    return await message.copy(chat_id=chat_id)


_resolved_channel = None


async def resolve_channel(client):
    global _resolved_channel
    if _resolved_channel is not None:
        return _resolved_channel
    ref = FILTER_CHANNEL
    if not ref:
        raise ValueError("FILTER_CHANNEL env var MISSING")
    s = str(ref).strip()
    if not s.lstrip("-").isdigit():
        chat = await client.get_chat(s)
        _resolved_channel = chat.id
        return chat.id
    cid = int(s)
    try:
        try:
            cached = await client.storage.get_peer_by_id(cid)
            logger.info(f"resolve_channel: target {s} -> cached peer {cached}")
        except Exception:
            logger.warning(f"resolve_channel: target {s} NOT in storage (never saw channel)")
        chat = await client.get_chat(cid)
        _resolved_channel = chat.id
        return chat.id
    except Exception as e:
        await asyncio.sleep(1)
        logger.warning(
            f"resolve_channel: direct get_chat({s}) failed -> {type(e).__name__}: {e}"
        )
    try:
        raw_id = abs(cid) - 1000000000000
        res = await client.invoke(
            GetChannels(id=[InputChannel(channel_id=raw_id, access_hash=0)])
        )
        chats = getattr(res, "chats", None) or []
        found = None
        for c in chats:
            if int(getattr(c, "id", 0)) == raw_id:
                found = c
                break
        if found is None and chats:
            found = chats[0]
        if found is None:
            raise ValueError("GetChannels returned no channels")
        full_id = -(1000000000000 + int(found.id))
        username = str(found.username or "")
        await client.storage.update_peers(
            [(full_id, int(found.access_hash), "channel", username, "")]
        )
        try:
            with open(DB_PEER_HASH_FILE, "w", encoding="utf-8") as fh:
                fh.write(str(int(found.access_hash)))
        except Exception:
            pass
        chat = await client.get_chat(full_id)
        _resolved_channel = chat.id
        logger.info(
            f"resolve_channel: GetChannels OK → title={getattr(chat, 'title', '')!r} "
            f"real access_hash cached for {full_id}"
        )
        return chat.id
    except Exception as e2:
        logger.error(
            f"resolve_channel: GetChannels fallback failed for {s} -> "
            f"{type(e2).__name__}: {e2}"
        )
        raise ValueError(
            f"DB channel ကို မရပါဘူး — FILTER_CHANNEL (`{ref}`).\n"
            f"ဒါဆို bot က channel admin/member မဟုတ် (သို့) FILTER_CHANNEL ID မှား ဖြစ်နေတယ်။\n"
            f"1) DB channel ထဲ မက်ဆေ့တစ်ခုခု post ထည့်ပြီး 5 စက္ကန့်စောင့်ပြီး `/save` ထပ်ရိုက်ပါ\n"
            f"2) မရသေးရင် bot ကို channel admin ထပ်သေချာထည့်ပြီး `/save` ထပ်ရိုက်ပါ\n"
            f"\n(error: {type(e2).__name__}: {e2})"
        ) from e2


if FILTER_CHANNEL:

    @app.on_message(filters.chat(int(FILTER_CHANNEL)))
    async def handle_db_channel_post(_, message: Message):
        try:
            p = await app.storage.get_peer_by_id(int(FILTER_CHANNEL))
            logger.info(
                f"DB channel post seen: id={p[0]} hash={p[1]} title={(message.chat.title or '')[:30]}"
            )
            try:
                with open(DB_PEER_HASH_FILE, "w", encoding="utf-8") as fh:
                    fh.write(str(p[1]))
                logger.info(
                    f"DB channel hash persisted to {DB_PEER_HASH_FILE} — /save will work without env from now on"
                )
            except Exception as fe:
                logger.warning(f"could not persist hash: {fe}")
        except Exception:
            logger.info("DB channel post seen (peer not cached yet)")


def _watch_credentials():
    raw_id = os.getenv("WATCH_API_ID") or os.getenv("TG_API_ID") or str(API_ID or "")
    api_hash = os.getenv("WATCH_API_HASH") or os.getenv("TG_API_HASH") or API_HASH
    session = ""
    try:
        session = store.get_watch_session() or ""
    except Exception:
        session = ""
    if not session:
        session = os.getenv("WATCH_SESSION") or os.getenv("TG_SESSION") or ""
    try:
        api_id = int(raw_id)
    except (TypeError, ValueError):
        api_id = 0
    return api_id, (api_hash or "").strip(), session.strip()


async def run_watch_scan(dry_run: bool = False, timeout: float = 1800):
    """Run one movie-watcher scan without stopping the existing bot."""
    api_id, api_hash, session = _watch_credentials()
    if not (api_id and api_hash and session):
        missing = []
        if not api_id:
            missing.append("WATCH_API_ID")
        if not api_hash:
            missing.append("WATCH_API_HASH")
        if not session:
            missing.append("WATCH_SESSION")
        return False, (
            "Watcher session မရှိသေးပါ။ ပျောက်နေတာ: "
            + ", ".join(missing)
            + "။ Render env မှာ ထည့်ပါ။"
        )
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
        import watcher
    except Exception as exc:
        return False, "Watcher module မရနိုင်ပါ: " + type(exc).__name__

    async with _watch_lock:
        client = TelegramClient(StringSession(session), api_id, api_hash)
        try:
            await client.connect()
            state = watcher.State(watcher.STATE_FILE)
            await asyncio.wait_for(
                watcher.scan_once(client, state, dry_run=dry_run), timeout=timeout
            )
            state.save()
            return True, "စစ်ဆေးမှု ပြီးပါပြီ။"
        except asyncio.TimeoutError:
            watcher.log("watch command timeout")
            return False, (
                "scan timeout (%d မိနစ်) — ကျန်တာ နောက်တစ်ခေါက် ဆက်လုပ်မယ်။"
                % int(timeout // 60)
            )
        except Exception as exc:
            watcher.log("watch command error: " + type(exc).__name__)
            return False, "scan error: " + type(exc).__name__
        finally:
            await client.disconnect()


_POSTER_TITLE_RE = re.compile(
    r"^(?P<title>[^|\n]{1,140}?)\s*[\(\[]\s*(?P<year>(?:19|20)\d{2})\s*[\)\]]"
)
_POSTER_TITLE_TAIL_RE = re.compile(
    r"^(?P<title>[^|\n]{2,140}?)\s+(?P<year>(?:19|20)\d{2})\s*(?:\||$)"
)


def posterfix_match(caption):
    """Pull (title, year) from the first line of a poster caption.

    Only handles captions that literally show 'Title (Year)' or 'Title [Year]'.
    Burmese-only captions and Burmese-numeral years return ('', '') so they are
    skipped instead of getting a wrong TMDB match.
    """
    first = ""
    for line in (caption or "").splitlines():
        line = line.strip()
        if line:
            first = line
            break
    if not first:
        return "", ""
    for pattern in (_POSTER_TITLE_RE, _POSTER_TITLE_TAIL_RE):
        m = pattern.match(first)
        if not m:
            continue
        title = " ".join(m.group("title").split()).strip(" -–—:|[](){}\"'")
        year = m.group("year")
        if len(title) < 2:
            return "", ""
        if not (re.search(r"[A-Za-z]", title) or re.fullmatch(r"\d{3,4}", title)):
            return "", ""
        return title, year
    return "", ""


def _posterfix_audit(doc):
    if not store.mongo:
        return
    try:
        store.db["posterfix_runs"].insert_one(doc)
    except Exception as exc:
        logger.warning(f"posterfix audit: {exc}")


async def run_posterfix(rep, arg):
    """Replace posters of existing channel posts with TMDB posters in place.

    Usage: /posterfix [from YYYY-MM-DD] [to YYYY-MM-DD] [live]
    Dry-run by default. Captions, formatting entities and inline buttons are
    preserved. A post is only touched when TMDB has a confident match.
    """
    tokens = [t for t in (arg or "").split() if t]
    live = any(t.lower() in ("live", "apply", "yes", "true", "1") for t in tokens)
    dates = [t for t in tokens if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t)]
    allowed = set(dates) | {"live", "apply", "yes", "true", "1"}
    bad = [t for t in tokens if t not in allowed and t.lower() not in allowed]
    if bad or len(dates) > 2:
        await rep.reply_text(
            "📌 **/posterfix [from] [to] [live]**\n\n"
            "• `/posterfix` — 2026-12-11 ကနေ ယနေ့အထိ စစ်ရန် (dry-run)\n"
            "• `/posterfix 2026-12-11` — ရက်သတ်မှတ်ပြီး စစ်ရန်\n"
            "• `/posterfix 2026-12-11 live` — တကယ် အစားထိုးရန်"
        )
        return
    from_s = dates[0] if dates else POSTERFIX_FROM
    to_s = dates[1] if len(dates) > 1 else ""
    try:
        start_dt = datetime.strptime(from_s, "%Y-%m-%d").replace(tzinfo=MMT)
        if to_s:
            end_dt = datetime.strptime(to_s, "%Y-%m-%d").replace(tzinfo=MMT) + timedelta(days=1)
        else:
            end_dt = datetime.now(timezone.utc)
    except ValueError as exc:
        await rep.reply_text(f"⚠️ ရက်စွဲ မမှန်ပါ: {exc}")
        return
    if end_dt <= start_dt:
        await rep.reply_text("⚠️ နောက်ဆုံးရက်က စတင်ရက်ထက် စောနေပါတယ်။")
        return

    api_id, api_hash, session = _watch_credentials()
    if not (api_id and api_hash and session):
        await rep.reply_text(
            "⚠️ Watcher session မရှိပါ။ Render မှာ `/watchqr` နဲ့ session အရင်ထုတ်ပါ။"
        )
        return
    try:
        from telethon import TelegramClient
        from telethon.errors import FloodWaitError
        from telethon.sessions import StringSession
        import watcher
    except Exception as exc:
        await rep.reply_text("⚠️ Watcher module မရနိုင်ပါ: " + type(exc).__name__)
        return

    mode = "LIVE ✍️" if live else "DRY-RUN 🔎"
    status_msg = None
    last_update = 0.0

    async def _status(text, force=False):
        nonlocal status_msg, last_update
        now = time.time()
        if not force and now - last_update < 4:
            return
        last_update = now
        try:
            if status_msg is None:
                status_msg = await rep.reply_text(text)
            else:
                await status_msg.edit_text(text)
        except Exception:
            pass

    started = time.time()
    scanned = candidates = edited = reposted = skipped = 0
    planned = []
    misses = []
    errors = []
    perm_note = ""
    try:
        async with _watch_lock:
            client = TelegramClient(StringSession(session), api_id, api_hash)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("watcher session authorized မဟုတ်တော့ပါ")
                entity = None
                for ref in (POSTERFIX_CHANNEL, "wznmoviescollector"):
                    if not ref:
                        continue
                    try:
                        entity = await client.get_entity(
                            int(ref) if ref.lstrip("-").isdigit() else ref
                        )
                        break
                    except Exception:
                        continue
                if entity is None:
                    raise RuntimeError("target channel ကို မရနိုင်ပါ")
                try:
                    perms = await client.get_permissions(entity, "me")
                    if not (getattr(perms, "is_admin", False) or getattr(perms, "is_creator", False)):
                        perm_note = "⚠️ ဒီအကောင့်က channel admin မဟုတ်ပါ — edit လုပ်လို့မရနိုင်ပါ"
                except Exception:
                    pass

                await _status(
                    f"🔎 posterfix စစ်နေပါပြီ ({mode})\n"
                    f"📅 {start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')}",
                    force=True,
                )

                async for msg in client.iter_messages(entity, offset_date=end_dt):
                    if msg.date < start_dt:
                        break
                    scanned += 1
                    if scanned > POSTERFIX_MAX:
                        break
                    if scanned % 10 == 0 or (live and edited and edited % 5 == 0):
                        await _status(
                            f"🔎 {mode} — စစ်ပြီး {scanned}\n"
                            f"✍️ edit {edited} | 🎯 TMDB {len(planned)} | ❔ skip {skipped}"
                        )
                    if msg.photo is None or msg.grouped_id:
                        continue
                    caption = msg.message or ""
                    title, year = posterfix_match(caption)
                    if not (title and year):
                        skipped += 1
                        continue
                    candidates += 1
                    data = await watcher.tmdb_movie(f"{title} ({year})")
                    if not data or not data.get("image"):
                        misses.append(f"{msg.id} {title} ({year})")
                        continue
                    planned.append(f"{msg.id} {title} ({year}) → {data.get('title')}")
                    if not live:
                        continue
                    try:
                        raw = await asyncio.to_thread(watcher.download_image, data["image"])

                        async def apply_edit():
                            await client.edit_message(
                                entity,
                                msg.id,
                                file=watcher.photo_upload(raw),
                                text=caption,
                                formatting_entities=msg.entities or [],
                                buttons=msg.reply_markup,
                                parse_mode=None,
                            )

                        try:
                            await apply_edit()
                        except FloodWaitError as exc:
                            wait = int(getattr(exc, "seconds", 30) or 30) + 3
                            await _status(f"⏳ FloodWait {wait}s — ခဏစောင့်ပါ", force=True)
                            await asyncio.sleep(wait)
                            await apply_edit()
                        edited += 1
                    except Exception as exc:
                        name = type(exc).__name__
                        if name in (
                            "MessageAuthorRequiredError",
                            "MessageEditTimeExpiredError",
                        ):
                            # Telegram refused the media edit. Post the new
                            # photo first, then remove the old post only after
                            # the new one exists, so a failure never loses it.
                            try:
                                sent = await client.send_file(
                                    entity,
                                    watcher.photo_upload(raw),
                                    caption=caption,
                                    formatting_entities=msg.entities or [],
                                    buttons=msg.reply_markup,
                                    parse_mode=None,
                                )
                            except FloodWaitError as exc2:
                                await asyncio.sleep(int(getattr(exc2, "seconds", 30) or 30) + 3)
                                sent = await client.send_file(
                                    entity,
                                    watcher.photo_upload(raw),
                                    caption=caption,
                                    formatting_entities=msg.entities or [],
                                    buttons=msg.reply_markup,
                                    parse_mode=None,
                                )
                            try:
                                await client.delete_messages(entity, [msg.id])
                            except FloodWaitError as exc2:
                                await asyncio.sleep(int(getattr(exc2, "seconds", 30) or 30) + 3)
                                await client.delete_messages(entity, [msg.id])
                            except Exception as exc2:
                                # New post is already live; just report that
                                # the stale one could not be removed.
                                errors.append(
                                    f"{msg.id}: old post delete {type(exc2).__name__}"
                                )
                            reposted += 1
                            logger.info(
                                "posterfix repost %s -> %s"
                                % (msg.id, getattr(sent, "id", "?"))
                            )
                        elif name == "MessageNotModifiedError":
                            skipped += 1
                        else:
                            errors.append(f"{msg.id}: {name}")
                            logger.warning(
                                f"posterfix edit {msg.id}: {name}: {exc}"
                            )
                    await asyncio.sleep(POSTERFIX_DELAY)
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
    except Exception as exc:
        errors.append(f"run: {type(exc).__name__}: {exc}")
        logger.exception("posterfix run failed")

    finished = time.time()
    _posterfix_audit(
        {
            "ts": finished,
            "live": live,
            "from": start_dt.isoformat(),
            "to": end_dt.isoformat(),
            "scanned": scanned,
            "candidates": candidates,
            "planned": planned[:200],
            "edited": edited,
            "reposted": reposted,
            "misses": misses[:200],
            "skipped": skipped,
            "errors": errors[:50],
            "seconds": round(finished - started, 1),
        }
    )

    lines = [
        f"📸 **posterfix — {mode}**",
        f"📅 {start_dt.strftime('%Y-%m-%d')} → {end_dt.strftime('%Y-%m-%d')} (MMT)",
        "",
        f"👀 စစ်ခဲ့: **{scanned}** | ခေါင်းစဉ်ရ: **{candidates}**",
        f"🎯 TMDB တွေ့: **{len(planned)}**",
        f"✍️ edit လုပ်: **{edited}**" if live else "",
        f"♻️ edit မရ — delete+repost: **{reposted}**" if reposted else "",
        f"❔ ခေါင်းစဉ် မကိုက်/ကျော်: **{skipped}**",
        f"🚫 TMDB မတွေ့: **{len(misses)}**",
    ]
    if perm_note:
        lines.append(perm_note)
    if planned:
        lines += ["", "✅ အစားထိုးမည့်/ထားပြီးသား:"] + ["• " + x for x in planned[:30]]
        if len(planned) > 30:
            lines.append(f"… နောက်ထပ် {len(planned) - 30} ခု")
    if misses:
        lines += ["", "🚫 TMDB မတွေ့ (ပုံဟောင်းအတိုင်း):"] + ["• " + x for x in misses[:10]]
        if len(misses) > 10:
            lines.append(f"… နောက်ထပ် {len(misses) - 10} ခု")
    if errors:
        lines += ["", f"⚠️ အမှား **{len(errors)}** ခု:"] + ["• " + x for x in errors[:5]]
    if not live:
        lines += ["", "🔎 dry-run ပါ။ တကယ်လုပ်ရန် `/posterfix %s live` ရိုက်ပါ။" % from_s]
    text = "\n".join(x for x in lines if x != "")
    if len(text) > 3900:
        text = text[:3900] + "\n…"
    await _status(text, force=True)
    if status_msg is None:
        await rep.reply_text(text)


async def _login_cleanup(uid):
    state = pending_logins.pop(uid, None)
    if not state:
        return
    task = state.get("task")
    if task and not task.done():
        task.cancel()
    client = state.get("client")
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


async def _save_watch_session(uid):
    state = pending_logins.get(uid)
    if not state:
        return False
    try:
        session = state["client"].session.save()
        saved = store.set_watch_session(session)
    except Exception as exc:
        logger.error(f"watch session save failed: {type(exc).__name__}")
        saved = False
    try:
        await state["client"].disconnect()
    except Exception:
        pass
    pending_logins.pop(uid, None)
    return saved


async def _qr_login_wait(uid, chat_id):
    state = pending_logins.get(uid)
    if not state:
        return
    try:
        await state["qr"].wait()
    except Exception as exc:
        name = type(exc).__name__
        if name == "SessionPasswordNeededError":
            await app.send_message(chat_id, "🔐 2FA password လိုပါတယ် — `/watchpass <password>` ပို့ပါ။")
            return
        await app.send_message(chat_id, "⚠️ QR login မပြီးပါ: " + name + "။ `/watchqr` ပြန်စပါ။")
        await _login_cleanup(uid)
        return
    saved = await _save_watch_session(uid)
    if saved:
        await app.send_message(chat_id, "✅ QR login ပြီးပါပြီ။ Session သိမ်းပြီး — `/watchdry` စစ်လို့ရပြီ။")
    else:
        await app.send_message(chat_id, "⚠️ Session ရပေမယ့် DB မှာ မသိမ်းနိုင်ပါ။")


async def handle_watch_login(message, cmd, arg, uid):
    """Create a fresh watcher session on Render and keep it only in MongoDB."""
    global pending_logins
    api_id, api_hash, _ = _watch_credentials()
    if not (api_id and api_hash):
        await message.reply_text("⚠️ Watcher API credentials မရှိပါ။")
        return

    if cmd in ("watchqr", "watchlogin"):
        await _login_cleanup(uid)
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession

            client = TelegramClient(StringSession(), api_id, api_hash)
            await client.connect()
            if cmd == "watchqr":
                import io
                import qrcode

                qr = await client.qr_login()
                buf = io.BytesIO()
                qrcode.make(qr.url).save(buf, format="PNG")
                buf.seek(0)
                pending_logins[uid] = {
                    "client": client,
                    "qr": qr,
                    "task": None,
                }
                await message.reply_photo(
                    photo=buf,
                    caption="📱 Telegram → Settings → Devices → Scan QR နဲ့ ဒီ QR ကို scan ပါ။ Scan ပြီးရင် session အသစ် အလိုအလျောက် သိမ်းပေးမယ်။",
                )
                state = pending_logins.get(uid)
                if state:
                    state["task"] = asyncio.create_task(
                        _qr_login_wait(uid, message.chat.id)
                    )
            else:
                phone = arg.strip()
                if not phone:
                    await client.disconnect()
                    await message.reply_text("📲 `/watchlogin <phone>` ပို့ပါ။")
                    return
                sent = await client.send_code_request(phone, force_sms=True)
                pending_logins[uid] = {
                    "client": client,
                    "phone": phone,
                    "hash": sent.phone_code_hash,
                    "task": None,
                }
                await message.reply_text(
                    "✅ Code ပို့ပြီးပါပြီ။ Telegram app ထဲက **Telegram** service chat မှာရော "
                    "SMS ထဲပါ ကြည့်ပါ။ ရရင် `/watchcode <code>` ပြန်ပို့ပါ။"
                )
        except Exception as exc:
            await _login_cleanup(uid)
            await message.reply_text("⚠️ Login စတင်လို့မရပါ: " + type(exc).__name__)
        return

    state = pending_logins.get(uid)
    if not state:
        await message.reply_text("⚠️ အရင် `/watchqr` သို့ `/watchlogin` မလုပ်ရသေးပါ။")
        return

    if cmd == "watchcode":
        if "hash" not in state:
            await message.reply_text("⚠️ QR login ဖြစ်နေတယ် — QR ကို scan ပါ။")
            return
        code = arg.strip()
        if not code:
            await message.reply_text("⚠️ `/watchcode <code>` ပို့ပါ။")
            return
        try:
            await state["client"].sign_in(
                state["phone"], code, phone_code_hash=state["hash"]
            )
        except Exception as exc:
            if type(exc).__name__ == "SessionPasswordNeededError":
                await message.reply_text("🔐 2FA password လိုပါတယ် — `/watchpass <password>` ပို့ပါ။")
            else:
                await message.reply_text("⚠️ Code မအောင်မြင်ပါ: " + type(exc).__name__)
            return
    elif cmd == "watchpass":
        try:
            await state["client"].sign_in(password=arg.strip())
        except Exception as exc:
            await message.reply_text("⚠️ Password မအောင်မြင်ပါ: " + type(exc).__name__)
            return
    else:
        return

    task = state.get("task")
    if task and not task.done():
        task.cancel()
    saved = await _save_watch_session(uid)
    await message.reply_text(
        "✅ Session အသစ် သိမ်းပြီးပါပြီ။ `/watchdry` စစ်လို့ရပြီ။"
        if saved
        else "⚠️ Session ရပေမယ့် DB မှာ မသိမ်းနိုင်ပါ။"
    )


HELP_TEXT = (
    "🎬 Movie Vault Bot (File Saving)\n\n"
    "📥 **Movie သိမ်းခြင်း:**\n"
    "• သူများချန်နယ်က movie post ကို forward လုပ်ပြီး ဒီ bot ဆီ ပို့ပါ\n"
    "• Poster(ပုံ) နှင့် movie(video) နှင့် ဇာတ်ညွှန်းတွေ အကုန်ပို့ပါ\n"
    "• သိမ်းတဲ့ **caption (post)** တိုင်း ရှေ့မှာ **နံပါတ်** ကပ်တွဲပါမယ် (ဥပမာ `1 - Movie Name`) — movie(video) တွေမှာ မပါဘူး\n"
    "• TMDB ကနေ နိုင်ငံတွေ့ရင် `#country` လေးပါ ထည့်ပေးမယ်\n"
    "• ပြီးရင် **/save** ရိုက်ပါ - **နံပါတ် - caption** နဲ့အတူ ဇာတ်ညွှန်းစာတွေကို DB channel ထဲ သိမ်းပေးမယ်\n"
    "• /admin - Admin Menu (ခလုတ်တွေနဲ့ အလုပ်လုပ်လို့ရတယ်)\n"
    "• /clear - စာရင်းရှင်းပြီး အသစ်စတင်မယ်\n\n"
    "📊 /stats - သိမ်းထားတဲ့ movie အရေအတွက်\n"
    "🔗 /sources - forward လုပ်ခဲ့တဲ့ ရင်းမြစ်များ (channel id + title)\n"
    "🧪 /debug - config စစ်ဆေးရန်\n"
    "🔑 /hash <access_hash> - DB channel access_hash ထည့်ရန်\n"
    "🎬 /watch - ဇာတ်ကားစောင့်ကြည့်စစ်ဆေးမှု ချက်ချင်းလုပ်ရန်\n"
    "🧪 /watchdry - ဘာမှ မပို့ဘဲ ဆုံးဖြတ်ချက်ကိုသာ ကြည့်ရန်\n"
    "➕ /addwatch <@username|link> [backfill] - စောင့်ကြည့်ချန်နယ် ထည့်ရန်\n"
    "➖ /delwatch <နံပါတ်> - bot ကနေ ထည့်ထားတဲ့ ချန်နယ် ဖယ်ရန်\n"
    "📋 /watchsrc - စောင့်ကြည့်နေတဲ့ ချန်နယ်စာရင်း ကြည့်ရန်\n"
    "🔐 /watchqr - QR scan ဖြင့် Watcher session အသစ်ထုတ်ရန်\n"
    "📲 /watchlogin <phone> - SMS code ဖြင့် session ထုတ်ရန်\n"
    "📸 /posterfix [from] [to] [live] - TMDB poster ဖြင့် post ပုံဟောင်းများ အစားထိုးရန်"
)


def parse_cmd(text):
    if not text or not text.startswith("/"):
        return "", ""
    parts = text.split(maxsplit=1)
    cmd = parts[0].lstrip("/").lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""
    return cmd, arg


async def dm_stats(rep):
    cnt = store.count()
    await rep.reply_text(
        f"📊 သိမ်းထားတဲ့ movie ဦးရေ: **{cnt}**\n"
        f"⏳ pending (မသိမ်းရသေး): **{len(pending)}** post"
    )


async def dm_sources(rep):
    movies = store.all_movies()
    rows = []
    for m in movies:
        src = m.get("fwd_src") or {}
        if not src or not src.get("id"):
            continue
        num = m.get("num")
        title = (m.get("title") or "Unknown")[:30]
        rows.append(
            f"• **{num}** - {title}\n"
            f"   🔗 `{src.get('id')}` ({src.get('title') or '-'})"
        )
    if not rows:
        await rep.reply_text(
            "🔗 **Forward source** record မရှိသေးပါဘူး။\n\n"
            "နောက်ကနေ forward လုပ်ပြီးပို့လာတဲ့ movie တွေကို /save လုပ်တိုင်း "
            "forward လုပ်ခဲ့တဲ့ ရင်းမြစ် (channel id + title) ကို database ထဲမှာ သိမ်းပေးမယ်။ "
            "ပြီးရင် /sources ရိုက်ပြီး ပြန်ကြည့်လို့ရပါတယ်။"
        )
        return
    lines = ["🔗 **Forward Sources (သိမ်းပြီးသား):**", "", *rows[:20]]
    if len(rows) > 20:
        lines.append("")
        lines.append(f"... စုစုပေါင်း **{len(rows)}** ခု (ဒါက အရင်ဆုံး 20 ခုပဲပြတယ်)")
    await rep.reply_text("\n".join(lines))


async def dm_debug(rep):
    if FILTER_CHANNEL and str(FILTER_CHANNEL).lstrip("-").isdigit():
        try:
            p = await app.storage.get_peer_by_id(int(FILTER_CHANNEL))
            hash_line = f"• DB peer hash (cached): `{p[1]}`"
        except Exception as pe:
            logger.warning(
                f"debug: get_peer_by_id({FILTER_CHANNEL}) -> {type(pe).__name__}: {pe}"
            )
            hash_line = "• DB peer hash: (not cached)"
    else:
        hash_line = "• DB peer hash: (not cached)"
    try:
        chan_id = await resolve_channel(app)
        try:
            ch = await app.get_chat(chan_id)
            title = getattr(ch, "title", "") or "no-title"
            chan_line = f"• DB channel: `{chan_id}` ({title}) ✅"
        except Exception:
            chan_line = f"• DB channel: `{chan_id}` ✅"
    except Exception as e:
        chan_line = f"• DB channel: ⚠️ {str(e)[:140]}"
    if "(not cached)" in hash_line:
        hash_line += (
            "\n💡 **hash ရဖို့ (မဖြစ်မနေ):**\n"
            "1) Bot ကို MyDatabasechannel ထဲ **Admin** ထည့်ပါ\n"
            "   (Manage Channel → Administrators → Add Admin → bot ရွေး)\n"
            "2) **Channel ထဲ** message တစ်ခုခု Post ထည့်ပါ\n"
            "   (⚠️ bot ဆီ forward ပို့တာ မဟုတ်ဘူး)\n"
            "3) 5 စက္ကန့်စောင့်ပြီး `/save` ရိုက်ပါ\n\n"
            "Peer cached ဖြစ်သွားရင် ဒီနေရာမှာ နံပါတ်ပေါ်မယ်"
        )
    chat_lines = ["(bots က chats စာရင်း မရနိုင်ဘူး — channel ID ရဖို့ channel post တစ်ခုကို bot ဆီ forward ပို့ပါ)"]
    chats_txt = "\n".join(chat_lines)
    lines = [
        "🧪 **Debug info**",
        f"• Version: `{BOT_VERSION}`",
        f"• API_ID: `{'set' if API_ID else 'MISSING'}`",
        f"• API_HASH: `{'set' if API_HASH else 'MISSING'}`",
        f"• BOT_TOKEN: `{'set (' + BOT_TOKEN[:8] + '...)' if BOT_TOKEN else 'MISSING'}`",
        f"• ALLOWED_USERS: `{ALLOWED_USERS}`",
        f"• FILTER_CHANNEL: `{FILTER_CHANNEL or 'MISSING'}`",
        f"• DB_PEER_HASH env: `{'SET (len=' + str(len(DB_PEER_HASH)) + ')' if DB_PEER_HASH else 'NOT SET'}`",
        chan_line,
        hash_line,
        f"• MongoDB: `{'ON' if store.mongo else 'JSON (filters.json)'}`",
        f"• TMDB: `{'set' if TMDB_API_KEY else 'no'}` / OMDB: `{'set' if OMDB_API_KEY else 'no'}`",
        f"• DB movies: `{store.count()}`",
        f"• pending: `{len(pending)}`",
        "",
        "🗂️ Chats (bot ရှိနေတဲ့ chats):",
        chats_txt,
    ]
    await rep.reply_text("\n".join(lines))


async def dm_clear(rep):
    global pending, current_tag
    pending = []
    current_tag = ""
    uid = rep.from_user.id if (rep.from_user and hasattr(rep, "from_user")) else None
    if uid and uid in buffer_status:
        try:
            await buffer_status[uid].delete()
        except Exception:
            pass
        buffer_status.pop(uid, None)
    cancel_buffer_status(uid)
    store.clear_pending()
    await rep.reply_text("🧹 စာရင်းရှင်းပြီးပါပြီ။ အသစ်တွေစတင်ပို့နိုင်ပါတယ်။")


async def dm_tag(rep, arg):
    global current_tag
    if not arg:
        await rep.reply_text("ဥပမာ: /tag korean သို့မဟုတ် /tag thailand")
        return
    raw = arg.strip().lower().split()[0]
    current_tag = raw if raw.startswith("#") else "#" + raw
    await rep.reply_text(f"🏷️ Tag သတ်မှတ်ပြီးပါပြီ (အခု auto-tag မထည့်တော့ပါ): **{current_tag}**\nPost တွေပို့ပြီး /save ရိုက်ပါ")


async def dm_admin(rep):
    logger.info("admin_cmd triggered")
    try:
        await rep.reply_text(
            "👑 **Admin Menu** - အောက်က ခလုတ်တွေ နှိပ်ပြီး အလုပ်လုပ်လို့ရပါတယ်",
            reply_markup=ADMIN_MENU,
        )
    except Exception:
        logger.exception("admin reply_markup failed")
        await rep.reply_text(
            "👑 **Admin Menu** (plain text)\n\n"
            "• 💾 **/save** - ပို့ထားတဲ့ post များကို သိမ်းရန်\n"
            "• 🧹 **/clear** - စာရင်းရှင်းရန်\n"
            "• 📊 **/stats** - စာရင်းကြည့်ရန်\n"
            "• 🧪 **/debug** - config စစ်ရန်\n"
            "• 🏷️ **/tag korean** - ကိုယ်တိုင်နိုင်ငံ tag\n\n"
            "Post ပို့နည်း: poster/ဇာတ်ညွှန်း/video forward ပို့ပြီး /save"
        )


buffer_status = {}
_status_tasks = {}
last_fwd = {}


def buffer_status_text(pending, uid=None):
    total = len(pending)
    list_text, summary = pending_receipt(pending)
    fwd_note = ""
    if uid and uid in last_fwd:
        fid, ftitle, ph = last_fwd[uid]
        fwd_note = f"🔗 Forward ရင်းမြစ်: `{fid}` ({ftitle})\n"
        if ph:
            fwd_note += f"🔑 DB_PEER_HASH: `{ph}`\n"
        fwd_note += "\n"
    return (
        f"📥 ဖိုင်များ လက်ခံပြီးပါပြီ — **{total} ခု**\n\n"
        f"{fwd_note}"
        f"📦 {summary}\n\n"
        f"{list_text}\n\n"
        f"ဆက်ပို့ပါ — ပြီးရင် **/save** သို့မဟုတ် Admin Menu မှ Save နှိပ်ပါ"
    )


def schedule_buffer_status(uid):
    task = _status_tasks.get(uid)
    if task and not task.done():
        task.cancel()

    async def worker():
        try:
            await asyncio.sleep(1.0)
            msg = buffer_status.get(uid)
            if msg is None:
                return
            await msg.edit_text(buffer_status_text(pending, uid))
        except Exception as e:
            logger.error(f"buffer status debounce: {e}")
        finally:
            if _status_tasks.get(uid) is asyncio.current_task():
                _status_tasks.pop(uid, None)

    _status_tasks[uid] = asyncio.create_task(worker())


def cancel_buffer_status(uid):
    task = _status_tasks.get(uid)
    if task and not task.done():
        task.cancel()
    _status_tasks.pop(uid, None)


def pending_receipt(pending):
    lines = []
    counts = {}
    icons = {
        "photo": "🖼️ Poster",
        "video": "🎬 Movie",
        "document": "🎬 File",
        "audio": "🎵 Audio",
        "animation": "🪄 GIF",
        "voice": "🎙️ Voice",
    }
    for i, p in enumerate(pending, 1):
        m = p.get("msg")
        attr, _ = msg_media_file(m)
        icon = icons.get(attr, "📝 ဇာတ်ညွှန်း")
        counts[icon] = counts.get(icon, 0) + 1
        lines.append(f"{i:02d}│{icon}")
    if len(lines) > 100:
        lines = lines[:100] + ["··· (နောက်ထပ် ဆက်ပါ)"]
    summary = " ".join(f"{k} ×{v}" for k, v in counts.items())
    return "\n".join(lines), summary or "📝 ဇာတ်ညွှန်း ×0"


async def dm_watchsrc(message: Message):
    """List watched channels (env base + bot-added extras)."""
    try:
        import watcher
        base, extras = watcher.watch_sources_info()
    except Exception as exc:
        await message.reply_text("⚠️ watcher module မရနိုင်ပါ: " + type(exc).__name__)
        return
    lines = ["📋 စောင့်ကြည့်နေတဲ့ ချန်နယ်စာရင်း:", ""]
    for i, s in enumerate(base, 1):
        lines.append(f"{i}. {s} (env)")
    if extras:
        lines.append("")
        lines.append("Bot ကနေ ထည့်ထားတာ (/delwatch <နံပါတ်> နဲ့ ဖယ်နိုင်):")
        for i, it in enumerate(extras, 1):
            tag = " [backfill]" if it.get("backfill") else ""
            lines.append(f"  {i}. {it['source']}{tag}")
    else:
        lines.append("")
        lines.append("Bot ကနေ ထည့်ထားတာ: မရှိသေးပါ (/addwatch နဲ့ ထည့်ပါ)")
    await message.reply_text("\n".join(lines))


async def dm_addwatch(message: Message, arg: str):
    """Add a channel to watcher sources from the bot DM."""
    parts = (arg or "").strip().split()
    if not parts:
        await message.reply_text(
            "📌 **/addwatch <@username | https://t.me/+...> [backfill]**\n\n"
            "ချန်နယ်ကို စောင့်ကြည့်စာရင်းထဲ ထည့်ပေးမယ်။\n"
            "အဟောင်းပို့စ်တွေပါ ပြန်ဆွဲချင်ရင် နောက်ဆုံးမှာ `backfill` ထည့်ပါ။"
        )
        return
    raw = parts[0]
    backfill = any(p.lower() == "backfill" for p in parts[1:])
    try:
        import watcher
        ok, msg = watcher.add_watch_source(raw, backfill=backfill)
    except Exception as exc:
        await message.reply_text("⚠️ ထည့်လို့မရပါ: " + type(exc).__name__)
        return
    await message.reply_text(("✅ " if ok else "⚠️ ") + msg)


async def dm_delwatch(message: Message, arg: str):
    """Remove a bot-added channel by its /watchsrc number."""
    try:
        import watcher
        ok, msg = watcher.remove_watch_source((arg or "").strip())
    except Exception as exc:
        await message.reply_text("⚠️ ဖယ်လို့မရပါ: " + type(exc).__name__)
        return
    await message.reply_text(("✅ " if ok else "⚠️ ") + msg)


@app.on_message(filters.private)
async def dm_router(_, message: Message):
    if ALLOWED_USERS and (not message.from_user or message.from_user.id not in ALLOWED_USERS):
        return
    global pending, current_tag
    text = (message.text or "").strip()

    if text.startswith("/"):
        cmd, arg = parse_cmd(text)
        safe_arg = "[redacted]" if cmd in ("watchlogin", "watchcode", "watchpass", "watchqr") else arg
        logger.info(f"dm cmd: /{cmd} arg={safe_arg!r}")

        if cmd in ("start", "help"):
            await message.reply_text(HELP_TEXT)
            return

        if cmd in ("stats", "count"):
            await dm_stats(message)
            return
        if cmd == "sources":
            await dm_sources(message)
            return
        if cmd == "debug":
            await dm_debug(message)
            return
        if cmd == "hash":
            if not arg:
                await message.reply_text(
                    "📌 **/hash <number>**\n\n"
                    "DB channel access_hash ထည့်ဖို့။ (ပုံမှန်ဆို မလိုဘူး — channel ထဲ post "
                    "ဝင်ရင် bot က အလိုအလျောက်ရတယ်)\n"
                    "အသုံးပြုရန်: access_hash ရနေပြီးသားဆိုရင် "
                    "`/hash 1234567890123456789` လို့ ပို့ပါ\n"
                    "ပြီးရင် `/save` အလုပ်လုပ်မယ် (env/redeploy မလိုဘူး)"
                )
                return
            ok, err = await persist_db_peer_hash(app, arg)
            if ok:
                global _resolved_channel
                _resolved_channel = None
                await message.reply_text(
                    "✅ DB channel peer + hash ထည့်ပြီးပါပြီ။ `/save` ချက်ချင်းရိုက်လို့ရပါတယ်"
                )
            else:
                await message.reply_text(f"❌ hash မှားပါတယ်: {err}")
            return
        if cmd in ("clear", "reset"):
            await dm_clear(message)
            return
        if cmd in ("tag", "cat", "country"):
            await dm_tag(message, arg)
            return
        if cmd == "admin":
            await dm_admin(message)
            return
        if cmd == "save":
            await do_save(message)
            return
        if cmd == "ping":
            await message.reply_text("✅ pong - bot အလုပ်လုပ်နေပါတယ်")
            return
        if cmd in ("watchqr", "watchlogin", "watchcode", "watchpass"):
            uid = message.from_user.id if message.from_user else None
            await handle_watch_login(message, cmd, arg, uid)
            return
        if cmd == "watch":
            await message.reply_text("🔄 စစ်ဆေးနေပါပြီ...")
            ok, msg = await run_watch_scan(dry_run=False, timeout=3600)
            await message.reply_text(("✅ " if ok else "⚠️ ") + msg)
            return
        if cmd == "watchdry":
            await message.reply_text("🔄 စစ်ဆေးနေပါပြီ...")
            ok, msg = await run_watch_scan(dry_run=True, timeout=1800)
            await message.reply_text(("✅ " if ok else "⚠️ ") + msg)
            return
        if cmd in ("addwatch", "watchadd"):
            await dm_addwatch(message, arg)
            return
        if cmd in ("delwatch", "watchdel"):
            await dm_delwatch(message, arg)
            return
        if cmd in ("watchsrc", "watchsources", "watchlist"):
            await dm_watchsrc(message)
            return
        if cmd == "posterfix":
            await run_posterfix(message, arg)
            return
        return

    if text.startswith("#") and " " not in text:
        current_tag = text.lower()
        await message.reply_text(f"🏷️ Tag သတ်မှတ်ပြီးပါပြီ (အခု auto-tag မထည့်တော့ပါ): **{current_tag}**\nPost တွေပို့ပြီး /save ရိုက်ပါ")
        return

    attr, _ = msg_media_file(message)
    uid = message.from_user.id if message.from_user else None
    fchat = getattr(message, "forward_from_chat", None)
    fwd = None
    if fchat is not None:
        fid = fchat.id
        ftitle = (getattr(fchat, "title", "") or "")[:30]
        p_hash = None
        if uid:
            try:
                p = await app.storage.get_peer_by_id(fid)
                p_hash = p[1]
            except Exception:
                p_hash = None
            last_fwd[uid] = (fid, ftitle, p_hash)
            logger.info(f"forward source: {fid} {ftitle} hash={p_hash}")
        fwd = {"id": str(fid), "title": ftitle, "hash": p_hash}
    elif uid and uid in last_fwd:
        fid, ftitle, ph = last_fwd[uid]
        fwd = {"id": str(fid), "title": ftitle, "hash": ph}

    if not attr and not text:
        if fwd is not None:
            try:
                if fwd.get("hash"):
                    msg_txt = (
                        f"🔗 Forward ရင်းမြစ်: `{fwd['id']}` ({fwd['title']})\n"
                        f"🔑 DB_PEER_HASH: `{fwd['hash']}`\n\n"
                        "ဒီနံပါတ်ကို Render env **DB_PEER_HASH** ထဲထည့်ပြီး save လုပ်ပါ — နောက်ကစ /save အမြဲအလုပ်လုပ်မယ်"
                    )
                else:
                    msg_txt = f"🔗 Forward ရင်းမြစ်: `{fwd['id']}` ({fwd['title']})\n(hash မရသေးဘူး)"
                await message.reply_text(msg_txt)
            except Exception as e:
                logger.error(f"fwd info reply: {e}")
        return
    pending.append({"msg": message, "chat": str(message.chat.id), "msg_id": message.id, "fwd": fwd})
    if not uid:
        return
    try:
        old = buffer_status.get(uid)
        if old is None:
            sm = await message.reply_text(buffer_status_text(pending, uid))
            buffer_status[uid] = sm
        else:
            schedule_buffer_status(uid)
    except Exception as e:
        logger.error(f"buffer status: {e}")


def build_entries(msgs):
    msgs = sorted(msgs, key=lambda x: x.id)
    entries = []
    cur = None
    last_gid = None
    for m in msgs:
        attr, _ = msg_media_file(m)
        gid = getattr(m, "media_group_id", None)
        same_group = gid is not None and last_gid is not None and gid == last_gid
        if attr in ("photo", "video", "document", "audio", "voice", "animation"):
            if cur is None or not same_group:
                if cur is not None:
                    entries.append(cur)
                cur = {"poster": None, "videos": [], "texts": [], "extra": []}
                last_gid = gid
                if attr == "photo":
                    cur["poster"] = m
                else:
                    cur["videos"].append(m)
            else:
                if attr == "photo":
                    cur["extra"].append(m)
                else:
                    cur["videos"].append(m)
        else:
            if cur is None:
                cur = {"poster": None, "videos": [], "texts": [], "extra": []}
            if m.text:
                cur["texts"].append(m.text or "")
    if cur is not None:
        entries.append(cur)
    return entries


async def do_save(rep):
    global pending
    uid = rep.from_user.id if (rep.from_user and hasattr(rep, "from_user")) else None
    progress_msg = None

    async def _status(text):
        nonlocal progress_msg
        try:
            if progress_msg is not None:
                return await progress_msg.edit_text(text)
            progress_msg = await rep.reply_text(text)
            return progress_msg
        except Exception:
            try:
                progress_msg = await rep.reply_text(text)
                return progress_msg
            except Exception:
                return None

    try:
        if not pending:
            await _status(
                "📝 Post တွေ မရောက်သေးပါဘူး။\n"
                "Poster/စာသား/video တွေ forward ပို့ပြီးမှ Save နှိပ်ပါ။\n"
                "(📊 /stats ရိုက်ပြီး pending အရေအတွက် ကြည့်လို့ရတယ်)"
            )
            return
    except Exception:
        pass

    logger.info(f"save: started by {uid}, pending={len(pending)}")
    await _status(f"⏳ စတင်နေပါပြီ... **{len(pending)} ခု**")
    await asyncio.sleep(0.5)

    async def pace():
        await asyncio.sleep(3)

    try:
        entries = build_entries([p["msg"] for p in pending if p.get("msg")])
        fwd_map = {}
        for _p in pending:
            _m = _p.get("msg")
            if _m is not None:
                fwd_map[_m.id] = _p.get("fwd")
        total_entries = len(entries)
        if not entries:
            await _status("📝 Post တွေ မရောက်သေးပါဘူး။")
            return

        db_chat = await resolve_channel(app)
        done = 0
        errors = []
        first_num = None
        last_num = None
        last_title = ""
        last_post_title = ""

        for i, entry in enumerate(entries, 1):
            try:
                poster = entry.get("poster")
                videos = entry.get("videos") or []
                texts = entry.get("texts") or []

                src = None
                if poster is not None:
                    src = fwd_map.get(poster.id)
                if src is None and videos:
                    for v in videos:
                        src = fwd_map.get(v.id)
                        if src:
                            break

                raw_parts = []
                if poster and (poster.caption or "").strip():
                    raw_parts.append(poster.caption)
                if videos and (videos[0].caption or "").strip():
                    raw_parts.append(videos[0].caption)
                if texts:
                    raw_parts.append("\n".join(texts))
                raw_synopsis = "\n\n".join(raw_parts)

                synopsis = clean_save_caption(raw_synopsis)
                title_src = "\n".join(
                    l for l in raw_synopsis.splitlines() if not MYANMAR_PATTERN.search(l)
                )
                title = extract_title(LEAD_NUM_PATTERN.sub("", title_src)) or "Unknown"
                await _status(f"⏳ သိမ်းနေပါပြီ... **{i}/{total_entries}** 🎬 {title}")
                post_entry = poster is not None or not videos
                num = store.next_num() if post_entry else None
                if num is not None:
                    if first_num is None:
                        first_num = num
                    last_num = num
                last_title = title

                if num is not None:
                    country_tag = tmdb_lookup(title)
                    if not country_tag:
                        country_tag = country_to_tag(omdb_lookup(title))
                    if not country_tag:
                        country_tag = detect_country(raw_synopsis)

                    slines = synopsis.splitlines()
                    first = slines[0].strip() if slines else ""
                    rest = "\n".join(slines[1:]).strip() if len(slines) > 1 else ""
                    head = f"{num} - {first}" if first else str(num)
                    cap_parts = [head]
                    if country_tag:
                        cap_parts.append(country_tag)
                    if rest:
                        cap_parts.append(rest)
                    post_caption = "\n".join(cap_parts)
                    last_post_title = first or title
                else:
                    country_tag = ""
                    post_caption = synopsis

                poster_msg_id = None
                if poster:
                    pm = await send_media(app, db_chat, poster, post_caption)
                    poster_msg_id = pm.id
                    await pace()
                elif not videos:
                    await app.send_message(db_chat, post_caption or "(no caption)")
                    await pace()

                video_msg_ids = []
                for v in videos:
                    if poster:
                        video_cap = None
                    else:
                        vcap = videos[0].caption or synopsis
                        mc = extract_movie_name(vcap) or clean_movie_caption(synopsis)
                        if not mc:
                            mc = clean_movie_caption(synopsis)
                        if MYANMAR_PATTERN.search(mc) and last_post_title:
                            mc = last_post_title
                        video_cap = mc or None
                    vm = await send_media(app, db_chat, v, video_cap)
                    video_msg_ids.append(vm.id)
                    await pace()

                if num is not None:
                    rec = {
                        "num": num,
                        "title": title,
                        "tag": country_tag,
                        "type": "series" if len(videos) > 1 else "movie",
                        "chat": str(db_chat),
                        "poster_msg": poster_msg_id,
                        "synopsis_msg": None,
                        "videos": video_msg_ids,
                        "fwd_src": src,
                        "ts": time.time(),
                    }
                    store.add_movie(rec)
                done += 1
                num_str = f" {num}" if num is not None else ""
                await _status(f"⏳ **{i}/{total_entries}** ✅{num_str} 🎬 {title}")
            except Exception as e:
                errors.append(str(e))
                logger.exception(f"save entry {i} failed")

        pending = []
        if uid and uid in buffer_status:
            try:
                await buffer_status[uid].delete()
            except Exception:
                pass
            buffer_status.pop(uid, None)
        cancel_buffer_status(uid)

        msg = f"✅ **{done} ခု** သိမ်းပြီးပါပြီ!"
        if first_num is not None:
            msg += f"\n🔢 {first_num} ... {last_num}"
            msg += f"\n🎬 {last_title}"
        msg += f"\n📊 စုစုပေါင်း: {store.count()}"
        if errors:
            msg += f"\n\n⚠️ အမှားများ: {len(errors)} ခု ({errors[0][:100]})"
        await _status(msg)
    except Exception as e:
        logger.exception("save failed")
        await _status(f"❌ သိမ်းရာမှာ အမှားဖြစ်သွားပါတယ်: {e}")


ADMIN_MENU = InlineKeyboardMarkup(
    [
        [InlineKeyboardButton("📥 Post ပို့နည်း", callback_data="admin_help")],
        [
            InlineKeyboardButton("💾 Save", callback_data="admin_save"),
            InlineKeyboardButton("🧹 Clear", callback_data="admin_clear"),
        ],
        [
            InlineKeyboardButton("📊 Stats", callback_data="admin_stats"),
            InlineKeyboardButton("🧪 Debug", callback_data="admin_debug"),
        ],
        [
            InlineKeyboardButton("🏷️ Tag သတ်မှတ်", callback_data="admin_tag"),
        ],
    ]
)


@app.on_callback_query(ADMIN_FILTER)
async def admin_menu_cb(client: Client, cb: CallbackQuery):
    data = cb.data
    await cb.answer()
    msg = cb.message

    if data == "admin_help":
        await msg.edit_text(
            "📥 **Post ပို့နည်း:**\n\n"
            "1. Poster ပုံ/စာသား/video တွေကို ဒီ bot ဆီ forward ပို့ပါ\n"
            "2. 📥 အခြေအနေမှာ လက်ခံရရှိကြောင်း ပြမယ်\n"
            "3. အကုန်ပို့ပြီးရင် **💾 Save** နှိပ်ပါ\n"
            "4. DB channel မှာ **#နံပါတ် + caption** နဲ့ သိမ်းပြီး ✅ ပြန်ပြမယ်\n\n"
            "🏷️ Tag: #korean စသည်ဖြင့် ကိုယ်တိုင်သတ်မှတ်ချင်ရင် /tag korean ရိုက်ပါ",
            reply_markup=ADMIN_MENU,
        )
        return

    if data == "admin_save":
        await msg.edit_text("💾 စတင်နေပါပြီ...")
        await do_save(msg)
        return

    if data == "admin_clear":
        if ALLOWED_USERS and (not msg.from_user or msg.from_user.id not in ALLOWED_USERS):
            return
        global pending, current_tag
        pending = []
        current_tag = ""
        store.clear_pending()
        await msg.edit_text("🧹 စာရင်းရှင်းပြီးပါပြီ။\n📥 Post အသစ်တွေ စတင်ပို့နိုင်ပါပြီ။", reply_markup=ADMIN_MENU)
        return

    if data == "admin_stats":
        await msg.edit_text(
            f"📊 သိမ်းထားတဲ့ movie ဦးရေ: **{store.count()}**\n"
            f"⏳ pending: **{len(pending)}** post",
            reply_markup=ADMIN_MENU,
        )
        return

    if data == "admin_debug":
        lines = [
            "🧪 **Debug info**",
            f"• API_ID: `{'set' if API_ID else 'MISSING'}`",
            f"• BOT_TOKEN: `{'set (' + BOT_TOKEN[:8] + '...)' if BOT_TOKEN else 'MISSING'}`",
            f"• ALLOWED_USERS: `{ALLOWED_USERS}`",
            f"• FILTER_CHANNEL: `{FILTER_CHANNEL or 'MISSING'}`",
            f"• MongoDB: `{'ON' if store.mongo else 'JSON (filters.json)'}`",
            f"• TMDB: `{'set' if TMDB_API_KEY else 'no'}` / OMDB: `{'set' if OMDB_API_KEY else 'no'}`",
            f"• DB movies: `{store.count()}`",
            f"• pending: `{len(pending)}`",
        ]
        await msg.edit_text("\n".join(lines), reply_markup=ADMIN_MENU)
        return

    if data == "admin_tag":
        await msg.edit_text(
            "🏷️ Country tag ကိုယ်တိုင်သတ်မှတ်ရန်: `/tag korean` စသည်ဖြင့် ရိုက်ပါ။\n"
            "သို့မဟုတ် Post မပို့ခင် `#korean` ဆိုပြီး သီးသန့် message ပို့ပါ။\n"
            "မသတ်မှတ်ရင် bot က TMDb/OMDb/keyword ကနေ အလိုအလျောက် ရှာပါတယ်။",
            reply_markup=ADMIN_MENU,
        )
        return


def run_web():
    try:
        from flask import Flask

        flask_app = Flask(__name__)

        @flask_app.route("/")
        def health():
            return "ok"

        flask_app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
    except Exception as e:
        logger.error(f"web server: {e}")


def run_keepalive():
    """Keep the free Render web service awake by pinging its public URL."""
    url = os.environ.get("KEEPALIVE_URL", "").strip()
    if not url:
        host = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "").strip()
        if host:
            url = "https://" + host + "/"
    if not url:
        return
    logger.info("keepalive: self-ping %s every 5 min", url)
    time.sleep(20)
    first_ok = False
    while True:
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "keepalive/1.0"})
            with urllib.request.urlopen(req, timeout=90) as res:
                res.read(1)
            if not first_ok:
                first_ok = True
                logger.info("keepalive: first ping OK")
        except Exception as exc:
            logger.warning("keepalive ping failed: %s: %s",
                           type(exc).__name__, str(exc)[:100])
        time.sleep(300)


def read_persisted_db_peer_hash():
    try:
        with open(DB_PEER_HASH_FILE, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    except Exception:
        return ""


async def persist_db_peer_hash(client, hash_value):
    s = str(FILTER_CHANNEL).strip()
    if not FILTER_CHANNEL or not s.lstrip("-").isdigit():
        return False, "FILTER_CHANNEL is not a valid channel id"
    try:
        await client.storage.update_peers(
            [(int(s), int(hash_value), "channel", "", "")]
        )
        with open(DB_PEER_HASH_FILE, "w", encoding="utf-8") as fh:
            fh.write(str(hash_value))
        logger.info(f"DB channel peer + hash saved for {s} (len={len(str(hash_value))})")
        return True, ""
    except ValueError:
        return False, "hash must be an integer (digits only, no quotes/prefix)"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def restore_db_peer(client):
    if not FILTER_CHANNEL:
        logger.error("restore_db_peer: FILTER_CHANNEL env MISSING — check Render env")
        return False
    s = str(FILTER_CHANNEL).strip()
    if not s.lstrip("-").isdigit():
        logger.error(f"restore_db_peer: FILTER_CHANNEL is not a channel id ({s!r})")
        return False
    hash_value = DB_PEER_HASH or read_persisted_db_peer_hash()
    if not hash_value:
        logger.error(
            "restore_db_peer: no DB_PEER_HASH env and no persisted hash — post a message"
            " INTO the DB channel (bot admin) so the hash is captured, or use /hash <access_hash>"
        )
        return False
    ok, err = await persist_db_peer_hash(client, hash_value)
    if ok:
        logger.info(
            "DB channel peer restored (env" if DB_PEER_HASH else
            "DB channel peer restored (from persisted hash file)"
        )
        return True
    logger.error(f"restore_db_peer: {err}")
    return False


async def warmup_db_channel(client):
    try:
        cid = await resolve_channel(client)
        logger.info(f"DB channel reachable: {cid}")
        return True
    except Exception as e:
        logger.warning(f"DB channel not cached yet: {str(e)[:200]}")
        return False


async def start_with_retry(client):
    while True:
        try:
            await client.start()
            return
        except FloodWait as e:
            logger.warning(f"FloodWait on start: waiting {e.value}s")
            await asyncio.sleep(float(e.value) + 3)
        except Exception:
            logger.exception("start attempt failed, retrying in 20s")
            await asyncio.sleep(20)


async def watch_worker():
    """Keep the 9/17/21/22 MMT watcher schedule without stopping the bot."""
    while True:
        try:
            import watcher

            seconds, _ = watcher.seconds_to_next_slot()
            await asyncio.sleep(max(1.0, seconds))
            if _watch_lock.locked():
                continue
            ok, msg = await run_watch_scan(dry_run=False, timeout=5400)
            if not ok:
                logger.warning("watcher: " + msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"watch worker error: {type(exc).__name__}")
            await asyncio.sleep(60)


async def watch_startup_scan():
    """Optional one-off scan after boot, enabled with WATCH_SCAN_ON_START=1."""
    await asyncio.sleep(20)
    if _watch_lock.locked():
        return
    ok, msg = await run_watch_scan(dry_run=False, timeout=5400)
    if ok:
        logger.info("startup watcher: " + msg)
    else:
        logger.warning("startup watcher: " + msg)


async def bootstrap():
    logger.info(
        "bootstrap v%s: FILTER_CHANNEL=%r DB_PEER_HASH=%s",
        BOT_VERSION,
        FILTER_CHANNEL or "MISSING",
        f"SET(len={len(DB_PEER_HASH)})" if DB_PEER_HASH else "NOT SET",
    )
    await start_with_retry(app)
    logger.info("Client started")
    await asyncio.sleep(0.5)
    try:
        if await restore_db_peer(app):
            _r = await resolve_channel(app)
            logger.info(f"DB channel ready: {_r}")
        else:
            await warmup_db_channel(app)
        try:
            _p = await app.storage.get_peer_by_id(int(FILTER_CHANNEL))
            logger.info(f"post-setup storage peer for {FILTER_CHANNEL}: {_p}")
        except Exception as _pe:
            logger.warning(f"post-setup storage peer check: {type(_pe).__name__}: {_pe}")
    except Exception as e:
        logger.error(f"peer setup: {e}")
    asyncio.create_task(watch_worker())
    if os.environ.get("WATCH_SCAN_ON_START", "").strip().lower() in (
        "1", "true", "yes", "on"
    ):
        logger.info("watcher: startup scan armed (WATCH_SCAN_ON_START)")
        asyncio.create_task(watch_startup_scan())
    await idle()


_TME_LINK_RE = re.compile(
    r"t\.me/(?:c/(?P<priv>\d+)|(?P<user>[A-Za-z0-9_]+))/(?P<msg>\d+)", re.I)


def _parse_tme_post(url):
    m = _TME_LINK_RE.search(url or "")
    if not m:
        return None
    if m.group("priv"):
        return int("-100" + m.group("priv")), int(m.group("msg"))
    return m.group("user"), int(m.group("msg"))


async def _forward_link_to_repost_bot(url, limit=100):
    """Forward the linked post + the next N posts into the repost bot DM."""
    api_id, api_hash, session = _watch_credentials()
    if not (api_id and api_hash and session):
        return False, "watch session မရှိပါ"
    parsed = _parse_tme_post(url)
    if not parsed:
        return False, "လင့်ပုံစံ မမှန်ပါ"
    chat_ref, msg_id = parsed
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(200, limit))

    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession

    acquired = False
    client = TelegramClient(StringSession(session), api_id, api_hash)
    try:
        try:
            await asyncio.wait_for(_watch_lock.acquire(), timeout=60)
            acquired = True
        except asyncio.TimeoutError:
            return False, "watcher အလုပ်ရှုပ်နေတယ် — ခဏနေမှ ပြန်စမ်းပါ"
        await client.connect()
        if not await client.is_user_authorized():
            return False, "watch session သက်တမ်းမရှိတော့ပါ"
        me = await client.get_me()
        bridge = "%s|%s" % (getattr(me, "id", 0),
                            getattr(me, "username", "") or "")
        try:
            entity = await client.get_entity(chat_ref)
        except Exception:
            entity = chat_ref

        # Collect the linked post and the posts that follow it, keeping
        # albums grouped so they arrive as one album in the bot DM.
        groups = []
        async for m in client.iter_messages(
                entity, min_id=max(0, msg_id - 1), reverse=True, limit=limit):
            if not m or getattr(m, "empty", False):
                continue
            gid = getattr(m, "grouped_id", None)
            if gid and groups and groups[-1]["gid"] == gid:
                groups[-1]["ids"].append(m.id)
            else:
                groups.append({"gid": gid, "ids": [m.id]})
        if not groups:
            return False, "post မတွေ့ပါ"

        bot_entity = await client.get_entity(
            os.environ.get("REPOST_BOT_USERNAME", "@movierecapbot_bot").strip())

        forwarded = 0
        burst = 0
        for group in groups:
            ok_group = False
            try:
                await client.forward_messages(
                    bot_entity, group["ids"], from_peer=entity)
                ok_group = True
            except FloodWaitError as exc:
                await asyncio.sleep(int(getattr(exc, "seconds", 5)) + 2)
                try:
                    await client.forward_messages(
                        bot_entity, group["ids"], from_peer=entity)
                    ok_group = True
                except Exception:
                    ok_group = False
            except Exception:
                ok_group = False
            if ok_group:
                forwarded += len(group["ids"])
            else:
                # Restricted/unsupported forward: re-upload each item.
                for mid in group["ids"]:
                    try:
                        m = await client.get_messages(entity, ids=mid)
                    except Exception:
                        m = None
                    if not m or getattr(m, "empty", False):
                        continue
                    try:
                        if getattr(m, "media", None):
                            await client.send_file(
                                bot_entity, m.media,
                                caption=getattr(m, "message", "") or "")
                        elif getattr(m, "message", ""):
                            await client.send_message(bot_entity, m.message)
                        else:
                            continue
                        forwarded += 1
                    except FloodWaitError as exc:
                        await asyncio.sleep(
                            int(getattr(exc, "seconds", 5)) + 2)
                    except Exception:
                        continue
            burst += len(group["ids"])
            if burst >= 10:
                await asyncio.sleep(1.2)
                burst = 0
        if not forwarded:
            return False, "post တင်ပို့မရပါ"
        return True, "%s|%d" % (bridge, forwarded)
    except Exception as exc:
        logger.warning("repost link forward: %s: %s",
                       type(exc).__name__, str(exc)[:120])
        return False, type(exc).__name__
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        if acquired:
            _watch_lock.release()


def _repost_link_fetcher(loop, url, count=100):
    try:
        fut = asyncio.run_coroutine_threadsafe(
            _forward_link_to_repost_bot(url, count), loop)
        return fut.result(timeout=900)
    except Exception as exc:
        logger.warning("repost link fetcher: %s", type(exc).__name__)
        return False, type(exc).__name__


async def _forward_music_source(url, limit=30, after_id=0):
    """Forward the next N posts after after_id from a source into the music bot DM."""
    api_id, api_hash, session = _watch_credentials()
    if not (api_id and api_hash and session):
        return False, "watch session မရှိပါ"
    match = re.search(
        r"t\.me/(?:c/(?P<priv>\d+)(?:/(?P<pmsg>\d+))?|"
        r"(?P<inv>\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)|"
        r"(?P<user>[A-Za-z0-9_]+)(?:/(?P<msg>\d+))?)",
        url or "", re.I)
    if not match:
        return False, "လင့်ပုံစံ မမှန်ပါ"
    if match.group("priv"):
        chat_ref = int("-100" + match.group("priv"))
        start = int(match.group("pmsg") or 0)
    elif match.group("inv"):
        raw = match.group("inv")
        if raw.lower().startswith("joinchat/"):
            raw = "+" + raw.split("/", 1)[1]
        chat_ref = "https://t.me/" + raw
        start = 0
    else:
        chat_ref = match.group("user")
        start = int(match.group("msg") or 0)
    try:
        after = int(after_id or 0)
    except (TypeError, ValueError):
        after = 0
    if after <= 0 and start > 0:
        after = start - 1
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 30
    limit = max(1, min(200, limit))

    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession
    from telethon.tl.functions.channels import JoinChannelRequest
    import watcher as watch_mod

    client = TelegramClient(StringSession(session), api_id, api_hash)
    acquired = False
    try:
        try:
            await asyncio.wait_for(_watch_lock.acquire(), timeout=60)
            acquired = True
        except asyncio.TimeoutError:
            return False, "watcher အလုပ်ရှုပ်နေတယ် — ခဏနေမှ ပြန်စမ်းပါ"
        await client.connect()
        if not await client.is_user_authorized():
            return False, "watch session သက်တမ်းမရှိတော့ပါ"
        me = await client.get_me()
        bridge = int(getattr(me, "id", 0) or 0)
        try:
            entity = await watch_mod.open_peer(client, chat_ref)
        except Exception:
            # Public group/channel that this account has not joined yet.
            if isinstance(chat_ref, str) and not chat_ref.startswith("https://"):
                try:
                    await client(JoinChannelRequest(chat_ref))
                except Exception:
                    pass
            entity = await client.get_entity(chat_ref)

        scan = {"max": 0}
        # Scan further than the per-run quota so photos/chatter between songs
        # do not shrink the batch; still bound the work per run.
        max_scan = max(limit * 10, 150)

        def _is_audio(m):
            if getattr(m, "audio", None) or getattr(m, "voice", None):
                return True
            doc = getattr(m, "document", None)
            mime = (getattr(doc, "mime_type", "") or "") if doc else ""
            return mime.startswith("audio/")

        async def _collect_music_msgs():
            rows = []
            async for m in client.iter_messages(
                    entity, min_id=after, reverse=True, limit=max_scan):
                if not m or getattr(m, "empty", False):
                    continue
                scan["max"] = max(scan["max"], int(getattr(m, "id", 0) or 0))
                if getattr(m, "action", None):
                    continue
                # Only songs (audio/voice), never photos/chatter.
                if not _is_audio(m):
                    continue
                rows.append(m)
                if len(rows) >= limit:
                    break
            return rows

        try:
            msgs = await _collect_music_msgs()
        except Exception:
            # Public group that this account has not joined yet.
            if isinstance(chat_ref, str) and not chat_ref.startswith("https://"):
                try:
                    await client(JoinChannelRequest(chat_ref))
                except Exception:
                    pass
                entity = await client.get_entity(chat_ref)
                msgs = await _collect_music_msgs()
            else:
                raise
        if not msgs:
            return True, "%d|0||%d" % (bridge, scan["max"])

        groups = []
        for m in msgs:
            gid = getattr(m, "grouped_id", None)
            if gid and groups and groups[-1]["gid"] == gid:
                groups[-1]["ids"].append(m.id)
            else:
                groups.append({"gid": gid, "ids": [m.id]})

        bot_ref = os.environ.get("MUSIC_BOT_USERNAME", "@wznmovbot").strip()
        bot_entity = await client.get_entity(bot_ref)
        sent_ids = []
        burst = 0
        for group in groups:
            ok_group = False
            try:
                await client.forward_messages(
                    bot_entity, group["ids"], from_peer=entity)
                ok_group = True
            except FloodWaitError as exc:
                await asyncio.sleep(int(getattr(exc, "seconds", 5)) + 2)
                try:
                    await client.forward_messages(
                        bot_entity, group["ids"], from_peer=entity)
                    ok_group = True
                except Exception:
                    ok_group = False
            except Exception:
                ok_group = False
            if ok_group:
                sent_ids.extend(group["ids"])
            else:
                # Restricted/unsupported forward: re-upload each item.
                before = len(sent_ids)
                for mid in group["ids"]:
                    try:
                        m = await client.get_messages(entity, ids=mid)
                    except Exception:
                        m = None
                    if not m or getattr(m, "empty", False):
                        continue
                    try:
                        if getattr(m, "media", None):
                            await client.send_file(
                                bot_entity, m.media,
                                caption=getattr(m, "message", "") or "")
                        elif getattr(m, "message", ""):
                            await client.send_message(bot_entity, m.message)
                        else:
                            continue
                        sent_ids.append(mid)
                    except FloodWaitError as exc:
                        await asyncio.sleep(
                            int(getattr(exc, "seconds", 5)) + 2)
                    except Exception:
                        continue
                if len(sent_ids) == before:
                    # Nothing from this group could be forwarded. Stop here so
                    # the cursor stays before it and the next run retries it.
                    logger.warning("music source forward stopped at group %s",
                                   group["ids"][:1])
                    break
            burst += len(group["ids"])
            if burst >= 10:
                await asyncio.sleep(1.2)
                burst = 0
        if not sent_ids:
            return False, "post တင်ပို့မရပါ"
        return True, "%d|%d|%s|%d" % (
            bridge, len(sent_ids), ",".join(str(x) for x in sent_ids),
            scan["max"])
    except Exception as exc:
        logger.warning("music source forward: %s: %s",
                       type(exc).__name__, str(exc)[:120])
        return False, type(exc).__name__
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        if acquired:
            _watch_lock.release()


def _music_link_fetcher(loop, url, count=30, after_id=0):
    try:
        fut = asyncio.run_coroutine_threadsafe(
            _forward_music_source(url, count, after_id), loop)
        return fut.result(timeout=7200)
    except Exception as exc:
        logger.warning("music link fetcher: %s", type(exc).__name__)
        return False, type(exc).__name__


def start_music_bot(loop=None):
    """Start the optional music repost bot (saved channel links -> music channel)."""
    if not os.environ.get("MUSIC_BOT_TOKEN", "").strip():
        logger.info("music bot: MUSIC_BOT_TOKEN not set — disabled")
        return
    try:
        import music_bot
        if loop is not None:
            music_bot.configure_link_fetcher(
                lambda url, count=30, after=0:
                _music_link_fetcher(loop, url, count, after))
        threading.Thread(
            target=music_bot.run, name="music-bot", daemon=True
        ).start()
        logger.info(
            "music bot: thread started (target=%s, per_run=%s)",
            os.environ.get("MUSIC_TARGET_CHANNEL", "@wznmusiclibary"),
            os.environ.get("MUSIC_PER_RUN", "30"),
        )
    except Exception as e:
        logger.error(f"music bot: failed to start: {type(e).__name__}: {e}")


def start_repost_bot(loop=None):
    """Start the optional repost bot thread (link/forwarded movie posts -> new channel)."""
    if not os.environ.get("REPOST_BOT_TOKEN", "").strip():
        logger.info("repost bot: REPOST_BOT_TOKEN not set — disabled")
        return
    try:
        import repost_bot
        if loop is not None:
            repost_bot.configure_link_fetcher(
                lambda url, count=100: _repost_link_fetcher(loop, url, count))
        threading.Thread(
            target=repost_bot.run, name="repost-bot", daemon=True
        ).start()
        logger.info(
            "repost bot: thread started (target=%s, links=%s)",
            os.environ.get("REPOST_TARGET_CHANNEL", "?"),
            "enabled" if loop is not None else "disabled",
        )
    except Exception as e:
        logger.error(f"repost bot: failed to start: {type(e).__name__}: {e}")


def start_repost_bridge(loop=None):
    """Start the userbot-side bridge that feeds the @wznmovbot music service."""
    if not os.environ.get("REPOST_DB", "").strip():
        logger.info("repost bridge: REPOST_DB not set — disabled")
        return
    try:
        import repost_bridge

        repost_bridge.configure(
            lambda url, limit, after: _forward_music_source(url, limit, after))
        if loop is not None:
            loop.create_task(repost_bridge.worker())
        else:
            asyncio.create_task(repost_bridge.worker())
        logger.info(
            "repost bridge: worker scheduled (db=%s, health=%s)",
            os.environ.get("REPOST_DB"),
            "set" if os.environ.get("MUSIC_BOT_HEALTH_URL", "").strip() else "off",
        )
    except Exception as e:
        logger.error(f"repost bridge: failed to start: {type(e).__name__}: {e}")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if not (API_ID and API_HASH and BOT_TOKEN):
        raise SystemExit("API_ID / API_HASH / BOT_TOKEN env vars required")
    if not FILTER_CHANNEL:
        raise SystemExit("FILTER_CHANNEL env var required (target DB channel for saving)")
    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=run_keepalive, daemon=True).start()
    loop = asyncio.get_event_loop()
    start_repost_bot(loop)
    start_music_bot(loop)
    start_repost_bridge(loop)
    logger.info("Starting Movie Vault Bot...")
    loop.run_until_complete(bootstrap())


