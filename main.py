import asyncio
import json
import logging
import os
import re
import sys
import threading
import time

# Fix for Python 3.14: Pyrogram needs an event loop before import
try:
    asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

from pyrogram import Client, filters, idle
from pyrogram.errors import FloodWait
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
GROUPS = [g.strip() for g in os.environ.get("GROUPS", "").split(",") if g.strip()]
SEARCH_CHANNELS = [
    c.strip() for c in os.environ.get("SEARCH_CHANNELS", "").split(",") if c.strip()
]
MONGODB_URI = os.environ.get("MONGODB_URI", "").strip()
OMDB_API_KEY = os.environ.get("OMDB_API_KEY", "").strip()
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
DATA_FILE = os.environ.get("DATA_FILE", "filters.json")
DB_PEER_HASH = os.environ.get("DB_PEER_HASH", "").strip()
BOT_VERSION = "v11"

URL_PATTERN = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
MYANMAR_PATTERN = re.compile(r"[\u1000-\u109F]")
SEARCH_PREFIX = re.compile(r"^(?:/|!)?movie\s+(.+)$", re.IGNORECASE)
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
                db = self.client.get_default_database()
                if db is None or ("?" not in MONGODB_URI and "/" not in MONGODB_URI.replace("mongodb+srv://", "")):
                    db = self.client["movie_filter"]
                self.movies_col = db["movies"]
                self.pending_col = db["pending"]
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


def has_url(text):
    return bool(text) and bool(URL_PATTERN.search(text))


def clean_text(text):
    if not text:
        return ""
    text = URL_PATTERN.sub(" ", text)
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
            url = f"https://api.themoviedb.org/3/search/movie?query={q}"
            req = _ur.Request(url, headers={"Authorization": f"Bearer {TMDB_API_KEY}"})
        else:
            url = f"https://api.themoviedb.org/3/search/movie?api_key={TMDB_API_KEY}&query={q}"
            req = _ur.Request(url)

        with _ur.urlopen(req, timeout=5) as r:
            data = _json.load(r)
        results = data.get("results") or []
        tag = ""
        if results:
            lang = (results[0].get("original_language") or "").lower()
            tag = LANG_TO_TAG.get(lang, "")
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


def find_best(movies, text):
    m = SEARCH_PREFIX.match(text)
    if m:
        kw = m.group(1).strip()
        if not kw:
            return None
        if kw.startswith("#"):
            tag = kw.lower()
            matches = [rec for rec in movies if (rec.get("tag") or "").lower() == tag]
            if not matches:
                return None
            return {"multi": matches}
        keywords = set(kw.lower().split())
        scored = []
        for rec in movies:
            title_low = (rec.get("title") or "").lower()
            title_set = set(title_low.split())
            hit = keywords & title_set
            if not hit:
                continue
            score = 10 * len(hit) if keywords.issubset(title_set) else len(hit)
            scored.append((score, title_low.startswith(kw.lower()), rec))
        if not scored:
            return None
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return scored[0][2]
    low = text.lower()
    for rec in movies:
        if (rec.get("title") or "").lower() == low:
            return rec
    return None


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
    try:
        if s.lstrip("-").isdigit():
            chat = await client.get_chat(int(s))
        else:
            chat = await client.get_chat(s)
    except Exception as e:
        hint = ""
        if "Peer id invalid" in str(e) or "peer id" in str(e).lower():
            hint = (
                "\n💡 Bot က channel ထဲက update တစ်ခု မမြင်ရသေးလို့ပါ။\n"
                "ဒီအဆင့်တွေ လုပ်ပါ:\n"
                "1) DB channel ထဲ **message တစ်ခုခု ပို့ပါ** (ဥပမာ movie post forward)\n"
                "2) 5 စက္ကန့် စောင့်ပြီး `/save` ထပ်ရိုက်ပါ (redeploy မလိုဘူး)\n"
                "3) မရသေးရင် `@getmyid_bot` ဆီ channel post ကို forward ပို့ပြီး ထွက်လာတဲ့ **-100... ID** အတိအကျကို env ထဲ ထည့်ပါ"
            )
        raise ValueError(
            f"DB channel ကို မရပါဘူး — FILTER_CHANNEL (`{ref}`) ကို စစ်ပါ:"
            f" bot admin ဖြစ်ဖို့လို / ID မှန်ဖို့လို{hint}"
            f"\n({e})"
        ) from e
    _resolved_channel = chat.id
    return chat.id


_search_chat_cache = {}


async def resolve_search_chat(client, ref):
    key = str(ref)
    if key in _search_chat_cache:
        return _search_chat_cache[key]
    s = key.strip()
    if s.lstrip("-").isdigit():
        _search_chat_cache[key] = int(s)
        return _search_chat_cache[key]
    try:
        chat = await client.get_chat(ref)
        _search_chat_cache[key] = chat.id
    except Exception as e:
        logger.error(f"SEARCH_CHANNELS resolve {ref!r}: {e}")
        _search_chat_cache[key] = None
    return _search_chat_cache[key]


async def search_from_channels(client, query, limit=4):
    results = []
    for ref in SEARCH_CHANNELS:
        cid = await resolve_search_chat(client, ref)
        if cid is None:
            continue
        try:
            async for m in client.search_messages(cid, query, limit=limit):
                if len(results) >= limit:
                    break
                if m.media_group_id or m.media or (m.text or "").strip():
                    results.append((cid, m))
        except Exception as e:
            logger.error(f"search {ref} ({query}): {e}")
        if len(results) >= limit:
            break
    return results


async def forward_search_result(client, chat_id, cid, m):
    try:
        if m.media_group_id:
            group = await client.get_media_group(cid, m.id)
            ids = [x.id for x in group]
            await client.copy_media_group(chat_id, cid, ids)
        else:
            await client.copy_message(chat_id, cid, m.id)
    except Exception as e:
        logger.error(f"forward search hit: {e}")
        raise


HELP_TEXT = (
    "🎬 Movie Vault Bot\n\n"
    "📥 **Movie သိမ်းခြင်း (Admin):**\n"
    "• သူများချန်နယ်က movie post ကို forward လုပ်ပြီး ဒီ bot ဆီ ပို့ပါ\n"
    "• Poster(ပုံ) နှင့် movie(video) နှင့် ဇာတ်ညွှန်းတွေ အကုန်ပို့ပါ\n"
    "• /tag <country> - နိုင်ငံ hashtag သတ်မှတ်ပါ (ဥပမာ /tag korean)\n"
    "• ပြီးရင် /save ရိုက်ပါ - နံပါတ်စဉ်နဲ့ DB channel ထဲ သိမ်းပေးမယ်\n"
    "• /admin - Admin Menu (ခလုတ်တွေနဲ့ အလုပ်လုပ်လို့ရတယ်)\n"
    "• /clear - စာရင်းရှင်းပြီး အသစ်စတင်မယ်\n\n"
    "🔍 **Group ထဲကလူတွေ (Search):**\n"
    "• `movie <နာမည်>` ရိုက်ရှာရင် movie file ပို့ပေးမယ်\n"
    "• `movie #korean` ဆို Country အလိုက် ရှာပါတယ်\n"
    "• ⛔ Group ထဲ links ပို့ရင် ဖျက်ပါတယ်\n\n"
    "📊 /stats - သိမ်းထားတဲ့ movie အရေအတွက်"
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


async def dm_debug(rep):
    try:
        chan_id = await resolve_channel(app)
        try:
            p = await app.storage.get_peer_by_id(chan_id)
            hash_line = f"• DB peer hash: `{p[1]}` (env `DB_PEER_HASH`)"
        except Exception:
            hash_line = "• DB peer hash: (not cached)"
        try:
            ch = await app.get_chat(chan_id)
            title = getattr(ch, "title", "") or "no-title"
            chan_line = f"• DB channel: `{chan_id}` ({title}) ✅"
        except Exception:
            chan_line = f"• DB channel: `{chan_id}` ✅"
    except Exception as e:
        chan_line = f"• DB channel: ⚠️ {str(e)[:140]}"
        hash_line = ""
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
        chan_line,
        hash_line,
        f"• GROUPS: `{GROUPS}`",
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
    await rep.reply_text(f"🏷️ Country tag သတ်မှတ်ပြီးပါပြီ: **{current_tag}**\nPost တွေပို့ပြီး /save ရိုက်ပါ")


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


if FILTER_CHANNEL:

    @app.on_message(
        filters.chat(FILTER_CHANNEL)
        & ADMIN_FILTER
        & (filters.media | filters.text)
        & ~filters.command(["start", "help", "stats", "count", "clear", "save"])
    )
    async def handle_channel_direct(_, message: Message):
        if message.media_group_id:
            try:
                group = await message._client.get_media_group(message.chat.id, message.id)
            except Exception:
                return
            first = min(group, key=lambda m: m.id)
            if message.id != first.id:
                return
            messages = group
        else:
            messages = [message]

        texts = [(m.caption or m.text or "") for m in messages]
        need_clean = any(has_url(t) or MYANMAR_PATTERN.search(t) for t in texts)
        if not need_clean:
            return

        for m in messages:
            try:
                await m.delete()
            except Exception as e:
                logger.error(f"delete: {e}")

        for m in sorted(messages, key=lambda x: x.id):
            cap = clean_text(m.caption) if m.caption else None
            try:
                db_chat = await resolve_channel(m._client)
                await send_media(app, db_chat, m, cap or None)
            except Exception as e:
                logger.error(f"repost: {e}")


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


@app.on_message(filters.private)
async def dm_router(_, message: Message):
    if ALLOWED_USERS and (not message.from_user or message.from_user.id not in ALLOWED_USERS):
        return
    global pending, current_tag
    text = (message.text or "").strip()

    if text.startswith("/"):
        cmd, arg = parse_cmd(text)
        logger.info(f"dm cmd: /{cmd} arg={arg!r}")

        if cmd in ("start", "help"):
            if arg:
                keyword = arg.strip()
                rec = find_best(store.all_movies(), keyword)
                if rec and isinstance(rec, dict) and "multi" in rec:
                    matches = rec["multi"]
                    lines = [f"{m.get('num')}. {m.get('title')}" for m in matches[:50]]
                    await message.reply_text(
                        f"🔍 `{keyword}` Country ထဲမှာ **{len(matches)}** ခု တွေ့ပါတယ်:\n\n" + "\n".join(lines)
                    )
                    return
                if rec:
                    await send_rec_to_chat(message.chat.id, rec)
                    return
                await message.reply_text("⚠️ ဒီဇာတ်ကားကို ရှာမတွေ့ပါဘူး။")
                return
            await message.reply_text(HELP_TEXT)
            return

        if cmd in ("stats", "count"):
            await dm_stats(message)
            return
        if cmd == "debug":
            await dm_debug(message)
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
        return

    if text.startswith("#") and " " not in text:
        current_tag = text.lower()
        await message.reply_text(f"🏷️ Country tag သတ်မှတ်ပြီးပါပြီ: **{current_tag}**\nPost တွေပို့ပြီး /save ရိုက်ပါ")
        return

    attr, _ = msg_media_file(message)
    uid = message.from_user.id if message.from_user else None
    fchat = getattr(message, "forward_from_chat", None)
    if fchat is not None and uid:
        fid = fchat.id
        p_hash = None
        try:
            p = await app.storage.get_peer_by_id(fid)
            p_hash = p[1]
        except Exception:
            p_hash = None
        last_fwd[uid] = (
            fid,
            (getattr(fchat, "title", "") or "")[:30],
            p_hash,
        )
        logger.info(f"forward source: {fid} {getattr(fchat, 'title', '')} hash={p_hash}")

    if not attr and not text:
        if fchat is not None and uid:
            try:
                fid, ftitle, ph = last_fwd[uid]
                if ph:
                    msg_txt = (
                        f"🔗 Forward ရင်းမြစ်: `{fid}` ({ftitle})\n"
                        f"🔑 DB_PEER_HASH: `{ph}`\n\n"
                        "ဒီနံပါတ်ကို Render env **DB_PEER_HASH** ထဲထည့်ပြီး save လုပ်ပါ — နောက်ကစ /save အမြဲအလုပ်လုပ်မယ်"
                    )
                else:
                    msg_txt = f"🔗 Forward ရင်းမြစ်: `{fid}` ({ftitle})\n(hash မရသေးဘူး)"
                await message.reply_text(msg_txt)
            except Exception as e:
                logger.error(f"fwd info reply: {e}")
        return
    pending.append({"msg": message, "chat": str(message.chat.id), "msg_id": message.id})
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
        if attr in ("photo", "video", "document"):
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

        for i, entry in enumerate(entries, 1):
            try:
                poster = entry.get("poster")
                videos = entry.get("videos") or []
                texts = entry.get("texts") or []

                raw_synopsis = ""
                if videos and (videos[0].caption or "").strip():
                    raw_synopsis = videos[0].caption
                elif poster and (poster.caption or "").strip():
                    raw_synopsis = poster.caption
                elif texts:
                    raw_synopsis = "\n".join(texts)

                synopsis = clean_text(raw_synopsis)
                title = extract_title(synopsis) or extract_title(raw_synopsis) or "Unknown"
                await _status(f"⏳ သိမ်းနေပါပြီ... **{i}/{total_entries}** 🎬 {title}")
                num = store.next_num()
                if first_num is None:
                    first_num = num
                last_num = num
                last_title = title

                country_tag = current_tag or ""
                if not country_tag:
                    country_tag = tmdb_lookup(title)
                if not country_tag:
                    country_tag = country_to_tag(omdb_lookup(title))
                if not country_tag:
                    country_tag = detect_country(raw_synopsis)
                is_series = len(videos) > 1
                type_tag = "#series" if is_series else "#movie"
                tags = " ".join([t for t in (country_tag, type_tag) if t])
                header = f"🏷️ #{num} {tags}".strip()
                from_caption = bool(
                    (videos and (videos[0].caption or "").strip())
                    or (poster and (poster.caption or "").strip())
                )
                merge_cap = from_caption and bool(synopsis)

                def build_cap():
                    return f"{header}\n\n{synopsis}\n\n{tags}" if merge_cap else header

                poster_msg_id = None
                if poster:
                    pm = await send_media(app, db_chat, poster, build_cap())
                    poster_msg_id = pm.id
                    await pace()
                elif not videos:
                    await app.send_message(db_chat, build_cap())
                    await pace()

                synopsis_msg_id = None
                if synopsis and not from_caption:
                    sm = await app.send_message(
                        db_chat,
                        f"{header}\n\n{synopsis}\n\n{tags}",
                    )
                    synopsis_msg_id = sm.id
                    await pace()

                video_msg_ids = []
                for idx, v in enumerate(videos):
                    cap = build_cap() if (idx == 0 and not poster and merge_cap) else header
                    vm = await send_media(app, db_chat, v, cap)
                    video_msg_ids.append(vm.id)
                    await pace()

                rec = {
                    "num": num,
                    "title": title,
                    "tag": country_tag,
                    "type": "series" if is_series else "movie",
                    "chat": str(db_chat),
                    "poster_msg": poster_msg_id,
                    "synopsis_msg": synopsis_msg_id,
                    "videos": video_msg_ids,
                    "ts": time.time(),
                }
                store.add_movie(rec)
                done += 1
                await _status(f"⏳ **{i}/{total_entries}** ✅ #{num} 🎬 {title}")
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
            msg += f"\n🔢 #{first_num} ... #{last_num}"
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
            "4. DB channel မှာ နံပါတ်စဉ်နဲ့ သိမ်းပြီး ✅ ပြန်ပြမယ်\n\n"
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
            f"• GROUPS: `{GROUPS}`",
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


async def send_rec_to_chat(chat_id, rec):
    try:
        cid = int(rec.get("chat") or "")
    except (TypeError, ValueError):
        cid = None
    if cid is None:
        try:
            cid = await resolve_channel(app)
        except Exception as e:
            logger.error(f"resolve channel: {e}")
            return

    if rec.get("poster_msg"):
        try:
            pm = await app.get_messages(cid, rec["poster_msg"])
            if pm and pm.media:
                await send_media(app, chat_id, pm)
        except Exception as e:
            logger.error(f"send poster: {e}")

    if rec.get("synopsis_msg"):
        try:
            sm = await app.get_messages(cid, rec["synopsis_msg"])
            if sm:
                await app.send_message(chat_id, sm.text or "")
        except Exception as e:
            logger.error(f"send synopsis: {e}")

    videos = rec.get("videos") or []
    for mid in videos:
        try:
            vm = await app.get_messages(cid, mid)
            if vm and vm.media:
                await send_media(app, chat_id, vm)
        except Exception as e:
            logger.error(f"send video: {e}")


@app.on_message(
    filters.chat(GROUPS)
    & (filters.text | filters.media)
    & ~filters.command(["start", "help", "stats", "count"])
)
async def group_handler(_, message: Message):
    is_admin = bool(message.from_user and (not ALLOWED_USERS or message.from_user.id in ALLOWED_USERS))

    if not is_admin:
        text = message.text or message.caption or ""
        if has_url(text):
            try:
                await message.delete()
            except Exception as e:
                logger.error(f"link delete: {e}")
            try:
                await message.reply_text("⛔ Group ထဲမှာ links ပို့လို့မရပါဘူး!")
            except Exception as e:
                logger.error(f"warn send: {e}")
            return

    text = (message.text or "").strip()
    if not text or len(text) > 100:
        return

    m = SEARCH_PREFIX.match(text)
    if m and SEARCH_CHANNELS:
        kw = m.group(1).strip()
        if kw:
            logger.info(f"channel search: {kw!r}")
            results = await search_from_channels(app, kw, limit=4)
            if not results:
                await message.reply_text(f"🔍 `{kw}` ကို ချန်နယ်တွေထဲမှာ ရှာမတွေ့ပါဘူး။")
                return
            await message.reply_text(f"🔍 `{kw}` → channel ထဲက **{len(results)} ခု** တွေ့ပါတယ်:")
            for cid, hit in results:
                try:
                    await forward_search_result(app, message.chat.id, cid, hit)
                except Exception as e:
                    logger.error(f"send hit: {e}")
            return

    movies = store.all_movies()
    if not movies:
        return

    rec = find_best(movies, text)
    if not rec:
        return

    if isinstance(rec, dict) and "multi" in rec:
        matches = rec["multi"]
        lines = [f"{m.get('num')}. {m.get('title')}" for m in matches[:50]]
        await message.reply_text(
            f"🔍 `{text}` Country ထဲမှာ **{len(matches)}** ခု တွေ့ပါတယ်:\n\n"
            + "\n".join(lines)
            + "\n\nဇာတ်ကားနာမည် ရိုက်ပြီး ယူနိုင်ပါတယ် (ဥပမာ `movie <နာမည်>`)"
        )
        return

    try:
        await send_rec_to_chat(message.chat.id, rec)
    except Exception as e:
        logger.error(f"group reply: {e}")
        await message.reply_text("⚠️ movie ပို့ရာမှာ အမှားတစ်ခုဖြစ်သွားပါတယ်။")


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


async def restore_db_peer(client):
    if not FILTER_CHANNEL or not DB_PEER_HASH:
        return False
    s = str(FILTER_CHANNEL).strip()
    if not s.lstrip("-").isdigit():
        return False
    try:
        await client.storage.update_peers(
            [(int(s), int(DB_PEER_HASH), "channel", "", "")]
        )
        logger.info("DB channel peer restored from DB_PEER_HASH env")
        return True
    except Exception as e:
        logger.error(f"restore peer: {e}")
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


async def bootstrap():
    await start_with_retry(app)
    logger.info("Client started")
    await asyncio.sleep(0.5)
    try:
        if await restore_db_peer(app):
            _r = await resolve_channel(app)
            logger.info(f"DB channel ready: {_r}")
        else:
            await warmup_db_channel(app)
    except Exception as e:
        logger.error(f"peer setup: {e}")
    await idle()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if not (API_ID and API_HASH and BOT_TOKEN):
        raise SystemExit("API_ID / API_HASH / BOT_TOKEN env vars required")
    if not FILTER_CHANNEL and not SEARCH_CHANNELS:
        raise SystemExit("FILTER_CHANNEL or SEARCH_CHANNELS env var required")
    threading.Thread(target=run_web, daemon=True).start()
    logger.info("Starting Movie Vault Bot...")
    loop = asyncio.get_event_loop()
    loop.run_until_complete(bootstrap())