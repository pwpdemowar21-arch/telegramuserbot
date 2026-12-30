"""Movie watcher for @dsu73851_bot.

Watches the source channels at 13:00 and 21:00 MMT (UTC+06:30). Every new
movie is handed to @UwinzawnyuntBot in its DM and the bot publishes it to its
own channels. This module never posts to a channel directly.

Publish flow (copied from movie-reposter, which is proven working):

    /cancel -> /newpost -> poster photo -> caption/synopsis -> a
            -> video file(s) -> a -> wait for bot confirmation

Only forwardable posts are used. The caption title is kept in English (the
movie file name, HomieTV title or TMDB title), never the localized Burmese
source caption. Posters are searched on the web by title and year (Google,
with a Bing image-search fallback) instead of TMDB, then the HomieTV movie
catalog; the source post's own photo is only kept as the last resort. TMDB is
still consulted for the English title and synopsis, never for the poster.
Synopses prefer the source post's own caption or its "အညွှန်းဖတ်ရန်" link,
then @Leo_Movie_Review_Channel, then HomieTV → TMDB → IMDb/Google, and the
result is written in Burmese. Movies behind an invite link or a
https://t.me/MMYoteShinYone_Bot?start=... deep link (which chains to
@MMYoteShinYone2_Bot and a callback button) are fetched and forwarded to Saved
Messages before publishing, so the 120-second auto-delete cannot lose them.
Ad/trailer/sample clips are never forwarded in place of the movie.
Video thumbnails are never used as posters. Series are skipped. Every invite
link in a post is checked, and invite links found inside those channels are
followed as well (bounded by MAX_INVITE_LINKS/INVITE_DEPTH), so a movie behind
2-3 nested invites is still found. Before posting, a movie is checked read-only
against the target channel, the bot DM and Saved Messages. Posted movies are
recorded in Saved Messages.

Credentials come from the environment only. No key, hash or session is
hardcoded or printed.
"""

import argparse
import asyncio
import difflib
import io
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlparse

import requests
from bs4 import BeautifulSoup
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.sessions import StringSession
from telethon.tl import functions
from telethon.tl.functions.messages import ImportChatInviteRequest
from telethon.tl.types import DocumentAttributeVideo, MessageService

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
HERE = os.path.dirname(os.path.abspath(__file__))

MMT = timezone(timedelta(hours=6, minutes=30), name="MMT")
RUN_HOURS = (13, 21)

SOURCES = [
    s.strip()
    for s in os.environ.get(
        "WATCH_SOURCES",
        "@kcsyoteshin001,@mwmainchannel007,@HomieTVkmovies9,@bcm12345678",
    ).split(",")
    if s.strip()
]
TARGET_BOT = os.environ.get("TARGET_BOT", "@UwinzawnyuntBot")
TARGET_CHANNEL = os.environ.get("TARGET_CHANNEL", "@wznmoviescollector")
SAVED_CHAT = os.environ.get("SAVED_CHAT", "me")

STATE_FILE = os.environ.get(
    "STATE_FILE", os.path.join(HERE, "movie_watch_state_v2.json")
)
LOG_FILE = os.path.join(HERE, "movie_watch_forwarder.log")

SCAN_LIMIT = int(os.environ.get("SCAN_LIMIT", "400"))
WATCH_FORCE = os.environ.get("WATCH_FORCE", "").strip().lower() in ("1", "true", "yes", "on")
WATCH_FORCE_IDS = {
    int(x) for x in re.findall(r"\d+", os.environ.get("WATCH_FORCE_IDS", ""))
}
try:
    SCAN_AFTER = datetime.strptime(
        os.environ.get("SCAN_AFTER", "2026-11-29"), "%Y-%m-%d"
    ).replace(tzinfo=MMT)
except Exception:
    SCAN_AFTER = datetime(2026, 11, 29, tzinfo=MMT)
TARGET_SCAN_LIMIT = int(os.environ.get("TARGET_SCAN_LIMIT", "3000"))
DM_SCAN_LIMIT = int(os.environ.get("DM_SCAN_LIMIT", "400"))
SAVED_SCAN_LIMIT = int(os.environ.get("SAVED_SCAN_LIMIT", "600"))
INVITE_SCAN_LIMIT = int(os.environ.get("INVITE_SCAN_LIMIT", "200"))
DELAY = float(os.environ.get("DELAY", "2.0"))
CONFIRM_TIMEOUT = float(os.environ.get("CONFIRM_TIMEOUT", "420"))
MAX_SEEN_KEYS = int(os.environ.get("MAX_SEEN_KEYS", "3000"))
# Anything shorter than this is an ad/trailer/sample, not the movie. Duration
# is only enforced when Telegram reports it, so unknown durations still pass.
MIN_MOVIE_SECONDS = int(os.environ.get("MIN_MOVIE_SECONDS", "600"))
# Title-similarity floor when resolving a movie from an invite/link channel.
INVITE_MATCH_MIN = float(os.environ.get("INVITE_MATCH_MIN", "0.68"))
# One post may carry several invite links, and an invite channel often holds
# only further invite links. Follow them in a bounded breadth-first walk.
MAX_INVITE_LINKS = int(os.environ.get("MAX_INVITE_LINKS", "12"))
INVITE_DEPTH = int(os.environ.get("INVITE_DEPTH", "3"))
INVITE_NESTED_SCAN_LIMIT = int(os.environ.get("INVITE_NESTED_SCAN_LIMIT", "80"))
WEB_POSTER_SEARCH = os.environ.get("WEB_POSTER_SEARCH", "1").strip() in ("1", "true", "yes", "on")
WEB_POSTER_CACHE_SECONDS = float(os.environ.get("WEB_POSTER_CACHE_SECONDS", "1800"))
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.environ.get("WATCH_GROQ_MODEL", "openai/gpt-oss-120b")

# Channels that must be backfilled from their oldest post, newest-last.
# They are processed like normal sources once the backfill cursor is done.
BACKFILL_SOURCES = [
    s.strip()
    for s in os.environ.get("BACKFILL_SOURCES", "").split(",")
    if s.strip()
]
BACKFILL_PER_RUN = int(os.environ.get("BACKFILL_PER_RUN", "10"))
BACKFILL_SCAN_LIMIT = int(os.environ.get("BACKFILL_SCAN_LIMIT", "400"))
BURMESE_RE = re.compile(r"[\u1000-\u109f]")
LATIN_RE = re.compile(r"[A-Za-z]")


def has_burmese(text: str) -> bool:
    """True when a title/caption still carries Burmese script."""
    return bool(BURMESE_RE.search(text or ""))


def is_english_title(text: str) -> bool:
    """A usable canonical title: Latin letters and no Burmese script."""
    value = (text or "").strip()
    return bool(LATIN_RE.search(value)) and not has_burmese(value)


def _norm_source(value) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^https?://t\.me/", "", text)
    text = re.sub(r"^t\.me/", "", text)
    return text.lstrip("@").rstrip("/")


BACKFILL_LABELS = {_norm_source(s) for s in BACKFILL_SOURCES}


def is_backfill_source(label, source) -> bool:
    if not BACKFILL_LABELS:
        return False
    names = {_norm_source(label),
             _norm_source(getattr(source, "username", ""))}
    return bool(names & BACKFILL_LABELS)

HOMIE_LIST_URLS = tuple(
    "https://www.homietv.com/movies/pages/%d" % n for n in (1, 2, 3, 4)
)
HOMIE_SOURCES = [
    s.strip().lower()
    for s in os.environ.get(
        "HOMIE_SOURCES", "@mwmainchannel007,@bcm12345678"
    ).split(",")
    if s.strip()
]


def needs_homie(label: str) -> bool:
    low = (label or "").lower().lstrip("@")
    return any(low == s.lstrip("@") or s.lstrip("@") in low for s in HOMIE_SOURCES)


# Sources that should prefer TMDB poster + TMDB synopsis (translated to Burmese)
# over the source post's own photo/caption.
TMDB_PREFERRED_SOURCES = [
    s.strip().lower()
    for s in os.environ.get("TMDB_PREFERRED_SOURCES", "").split(",")
    if s.strip()
]
# Sources whose own post already carries both the movie link and synopsis.
SELF_CONTAINED_SOURCES = [
    s.strip().lower()
    for s in os.environ.get(
        "SELF_CONTAINED_SOURCES",
        "@indiammsubzkar,@LCMC4U,@mwmainchannel007",
    ).split(",")
    if s.strip()
]
SYNOPSIS_CHANNELS = [
    s.strip()
    for s in os.environ.get(
        "SYNOPSIS_CHANNELS", "@Leo_Movie_Review_Channel"
    ).split(",")
    if s.strip()
]
SYNOPSIS_CHANNEL_SCAN_LIMIT = int(os.environ.get("SYNOPSIS_CHANNEL_SCAN_LIMIT", "400"))
SYNOPSIS_MIN_CHARS = int(os.environ.get("SYNOPSIS_MIN_CHARS", "80"))
BOT_START_VIDEO_ENABLED = os.environ.get("BOT_START_VIDEO_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
BOT_START_TIMEOUT = float(os.environ.get("BOT_START_TIMEOUT", "20"))


def is_self_contained(label: str) -> bool:
    low = (label or "").lower().lstrip("@")
    return any(low == s.lstrip("@") or s.lstrip("@") in low for s in SELF_CONTAINED_SOURCES)


def prefer_tmdb(label: str) -> bool:
    low = (label or "").lower().lstrip("@")
    return any(low == s.lstrip("@") or s.lstrip("@") in low for s in TMDB_PREFERRED_SOURCES)
JINA_PREFIX = "https://r.jina.ai/"
HOMIE_CACHE_SECONDS = float(os.environ.get("HOMIE_CACHE_SECONDS", "1800"))


def log(msg: str) -> None:
    line = "[" + datetime.now(MMT).strftime("%Y-%m-%d %H:%M:%S MMT] ") + msg
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def safe_err(exc: BaseException) -> str:
    text = re.sub(r"https?://\S+", "[url]", str(exc))
    text = re.sub(r"[A-Za-z0-9_+/-]{40,}", "[redacted]", text)
    return type(exc).__name__ + ": " + text[:140]


async def retry(coro_factory, times: int = 5):
    """Retry with FloodWait support, copied from movie-reposter."""
    for n in range(times):
        try:
            return await coro_factory()
        except FloodWaitError as exc:
            wait = int(exc.seconds) + 3
            log("FloodWait " + str(wait) + "s — စောင့်ပါမယ်")
            await asyncio.sleep(wait)
        except RPCError as exc:
            if n == times - 1:
                raise
            await asyncio.sleep(3 + n * 3)
    raise RuntimeError("retry exhausted")


# ---------------------------------------------------------------------------
# Text / media helpers
# ---------------------------------------------------------------------------

LINK_RE = re.compile(r"t\.me/c/(\d+)/(\d+)")
USER_LINK_RE = re.compile(r"t\.me/([A-Za-z0-9_]+)/(\d+)")
INVITE_RE = re.compile(
    r"(?:https?://)?t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)"
)
DEEP_LINK_RE = re.compile(r"https?://t\.me/UwinzawnyuntBot\?start=[A-Za-z0-9_-]+", re.I)
# Bot deep links that deliver a movie file (e.g. @indiammsubzkar posts).
BOT_START_RE = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z][A-Za-z0-9_]{3,})\?start=([A-Za-z0-9_-]+)",
    re.I,
)
TG_POST_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|t\.imem\.me)/([A-Za-z][A-Za-z0-9_]{3,})/(\d+)",
    re.I,
)
SYNOPSIS_MARKER_RE = re.compile(
    r"(?:အညွှန်း|ဇာတ်ညွှန်း|ဇာတ်လမ်းအကျဉ်း)[^\n]{0,60}?ဖတ်ရန်",
    re.I,
)
WEB_MOVIE_RE = re.compile(r"homietv\.com/movie/([A-Za-z0-9-]+)", re.I)

MOVIE_MARKERS = (
    "ဇာတ်ကားကြည့်ရှု့ရန်",
    "ဇာတ်ကားကြည့်ရှုရန်",
    "ဇာတ်ကားကြည့်ရန်",
    "ကြည့်ရှု့ရန်လင့်",
    "ကြည့်ရှုရန်လင့်",
    "ကြည့်ရန် လင့်",
    "movie link",
)

SERIES_PATTERNS = (
    r"\bseries\b",
    r"\bseason\s*\d+",
    r"\bs\d{1,2}\b",
    r"\bep(?:isode)?\.?\s*\d+",
    r"အပိုင်း\s*\d+",
    r"အပိုင်း\s*[\(\[]?\s*\d+",
    r"အပိုင်းသစ်",
    r"ပိုင်း\s*\d+",
    r"စီစင်",
    r"ဆီရီးဇ်",
    r"^\s*တွဲ\s*\d+",
)


# Casino / gambling / promo posts that must never be forwarded as movies.
AD_MARKERS = (
    "mmkbet",
    "mmk999",
    "ဂိမ်းအကောင့်",
    "ဂိမ်းဆိုဒ်",
    "ဘောနပ်",
    "ငွေသွင်း",
    "ငွေထုတ်",
    "ရှုးကြေး",
    "စိတ်ကြိုက်ဆော့",
    "ကစားကြ",
    "ကက်စီနို",
    "casino",
    "darkvibe",
    "ဝက်ဘ်ဆိုဒ်",
    "ကြော်ငြာ",
)


def is_ad_text(text: str) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    return any(marker in low for marker in AD_MARKERS)


BURMESE_DIGITS = str.maketrans("၀၁၂၃၄၅၆၇၈၉", "0123456789")


def source_english_title(text: str) -> str:
    """English title at the start of a source caption, before the Burmese title."""
    s = unicodedata.normalize("NFKC", text or "").strip()
    if not s:
        return ""
    s = re.split(r"\s+[-–—]\s+|\s*\|\s*", s, maxsplit=1)[0].strip()
    s = re.sub(r"^[^\w\u1000-\u109F]+", "", s, flags=re.UNICODE)
    return s.strip(" -_:|")


def norm_title(text: str) -> str:
    # NFKC folds math-bold/monospace Telegram characters (𝐀𝐍𝐓𝐎𝐍𝐘, 𝟐𝟎𝟐𝟒)
    # back to ASCII so duplicate checks match clean channel titles.
    text = unicodedata.normalize("NFKC", text or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    first = re.sub(r"^[^\w\u1000-\u109F]+", "", lines[0], flags=re.UNICODE)
    first = first.translate(BURMESE_DIGITS)
    first = re.sub(r"https?://\S+", " ", first)
    first = re.sub(r"[^\w\u1000-\u109F]+", " ", first, flags=re.UNICODE)
    return re.sub(r"\s+", " ", first).strip().lower()


def title_core(text: str) -> str:
    """Title only: drop release year and trailing genre/metadata."""
    s = norm_title(text)
    s = re.sub(r"\b(?:19|20)\d{2}\b.*$", "", s).strip()
    return s


def match_key(text: str) -> str:
    """Compact, year-free key so letter-spaced and normal titles compare equal."""
    return re.sub(r"\s+", "", title_core(text))


RELEASE_TAG_RE = re.compile(
    r"\b(?:480p|720p|1080p|2160p|4k|webrip|web[\s.\-]?dl|bluray|b[dr]rip|hdrip|hdtc|dvdrip|cam|ts|hc|"
    r"x264|x265|h\.?264|h\.?265|hevc|av1|aac|ddp?\d(?:\.\d)?|dts|truehd|atmos|"
    r"amzn|nf|snxt|yts|mx|homie|dudu|dtr|edit|remux|multi|dual(?:\s*audio)?|"
    r"esub(?:s)?|m(?:sub)?s?|hc[-\s]?esub|10bit|8bit|repack|proper|extended|uncut|"
    r"criterion(?:\s+collection)?|(?:special|collector'?s?|deluxe|limited|signature)\s+edition|"
    r"(?:director'?s?|extended|theatrical|alternate)\s+cut|remaster(?:ed)?|"
    r"(?:4k\s+)?restoration|restored|anniversary\s+edition|imax)\b",
    re.I,
)


def clean_movie_title(text: str, keep_year: bool = True) -> str:
    """Return a short title like 'Black Gold 2026' from noisy file names/captions."""
    value = str(text or "").strip()
    if not value:
        return ""
    value = re.sub(r"https?://\S+", " ", value)
    value = re.sub(r"(?i)\b(?:download|watch|movie|film|full|hd|print|telegram|join|channel)\b", " ", value)
    value = value.replace("_", " ").replace(".", " ").replace("|", " ").replace("/", " ")
    value = re.sub(r"[\[\](){}]+", " ", value)
    parts0 = re.split(r"\s+(?=(?:19|20)\d{2}\b)", value, maxsplit=1)
    if len(parts0) == 2:
        head, tail = parts0[0], parts0[1]
        ym = re.search(r"\b((?:19|20)\d{2})\b", tail)
        value = (head + (" " + ym.group(1) if (keep_year and ym) else "")).strip()
    else:
        value = parts0[0]
    parts = []
    for tok in value.split():
        low = tok.strip("-_: ")
        if not low:
            continue
        if re.fullmatch(r"(?:19|20)\d{2}", low):
            parts.append(low)
            continue
        if RELEASE_TAG_RE.fullmatch(low) or RELEASE_TAG_RE.search(low):
            continue
        if re.fullmatch(r"[A-Za-z]{1,2}\d+[A-Za-z0-9\-]*", low) and len(low) > 3:
            continue
        if re.fullmatch(r"[A-Za-z]", low) and len(parts) >= 2:
            # stray release tag letters (e.g. "Black Gold SNXT H 264 DTR Homie")
            continue
        if re.fullmatch(r"\d+(?:p|mb|gb)?", low, re.I):
            continue
        if re.search(r"[A-Za-z0-9\u1000-\u109f]", low):
            low = re.sub(r"^[^\w\u1000-\u109f]+|[^\w\u1000-\u109f]+$", "", low, flags=re.UNICODE)
            if low:
                parts.append(low)
    cleaned = " ".join(parts).strip(" -_:")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not re.sub(r"\b(?:19|20)\d{2}\b", "", cleaned).strip():
        cleaned = re.sub(r"[._]+", " ", str(text or "")).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)[:120]
    if len(cleaned) > 90:
        m = re.search(r"^(.+?\b(?:19|20)\d{2}\b)", cleaned)
        if m:
            cleaned = m.group(1).strip()
        else:
            cleaned = " ".join(cleaned.split()[:6])
    if not keep_year:
        cleaned = re.sub(r"\s*\b(?:19|20)\d{2}\b\s*", " ", cleaned).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def homie_display_title(text: str) -> str:
    """Turn a HomieTV catalog title into a clean English movie title."""
    cleaned = clean_movie_title(text, keep_year=True)
    return cleaned or " ".join((text or "").split())


def similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    ka, kb = match_key(a), match_key(b)
    if ka and kb:
        if ka == kb:
            return True
        if min(len(ka), len(kb)) >= 5 and (ka in kb or kb in ka):
            return True
        if difflib.SequenceMatcher(None, ka, kb).ratio() >= 0.90:
            return True
    compact_a = "".join(a.split())
    compact_b = "".join(b.split())
    if compact_a and compact_b:
        if min(len(compact_a), len(compact_b)) >= 12:
            if compact_a in compact_b or compact_b in compact_a:
                return True
        if difflib.SequenceMatcher(None, compact_a, compact_b).ratio() >= 0.86:
            return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.82


def find_movie_link(caption: str):
    found = LINK_RE.findall(caption or "")
    if found:
        cid, mid = found[-1]
        return int("-100" + cid), int(mid)
    found = USER_LINK_RE.findall(caption or "")
    if found:
        username, mid = found[-1]
        return username, int(mid)
    return None


def find_invite_links(caption: str):
    """Every unique invite link in a post, in the order it appears."""
    links = []
    seen = set()
    for match in INVITE_RE.finditer(caption or ""):
        invite_hash = match.group(1)
        if invite_hash in seen:
            continue
        seen.add(invite_hash)
        links.append("https://t.me/+" + invite_hash)
    return links


def find_invite_link(caption: str):
    links = find_invite_links(caption or "")
    return links[0] if links else None


def find_synopsis_links(caption: str) -> list:
    """Links placed right after an 'အညွှန်း...ဖတ်ရန်' marker.

    The link may be on the same line or on one of the next two lines.
    t.imem.me shortener links are converted to normal t.me links.
    """
    lines = (caption or "").splitlines()
    links = []
    seen = set()
    for idx, line in enumerate(lines):
        if not SYNOPSIS_MARKER_RE.search(line):
            continue
        for near in lines[idx:idx + 3]:
            for match in TG_POST_LINK_RE.finditer(near):
                url = "https://t.me/%s/%s" % (match.group(1), match.group(2))
                if url not in seen:
                    seen.add(url)
                    links.append(url)
            for match in INVITE_RE.finditer(near):
                url = "https://t.me/+" + match.group(1)
                if url not in seen:
                    seen.add(url)
                    links.append(url)
        if links:
            break
    return links


async def fetch_linked_synopsis(client, caption: str, title: str) -> str:
    """Read the full synopsis behind an 'အညွှန်းဖတ်ရန်👇' link."""
    links = find_synopsis_links(caption)
    if not links:
        return ""
    best = ""
    for url in links[:3]:
        try:
            match = TG_POST_LINK_RE.search(url)
            if match:
                peer = "@" + match.group(1)
                msg_id = int(match.group(2))
                got = await asyncio.wait_for(
                    client.get_messages(peer, ids=[msg_id]), 20
                )
                text = next((m.message or "" for m in (got or []) if m), "")
                cleaned = clean_synopsis(text, title)
                if len(cleaned) > len(best):
                    best = cleaned
                continue
            invite = INVITE_RE.search(url)
            if invite:
                peer = await asyncio.wait_for(open_peer(client, url), 25)
                msgs = await asyncio.wait_for(
                    client.get_messages(peer, limit=INVITE_SCAN_LIMIT), 25
                )
                want = match_key(title)
                for msg in msgs or []:
                    if not msg or not getattr(msg, "message", ""):
                        continue
                    key = match_key(msg.message)
                    if not key or not (key == want or similar(key, want)):
                        continue
                    cleaned = clean_synopsis(msg.message, title)
                    if len(cleaned) > len(best):
                        best = cleaned
        except Exception as exc:
            log("အညွှန်းလင့် ဖတ်လို့မရပါ (%s): %s" % (url[:70], safe_err(exc)))
    return best


_SYN_CHANNEL_CACHE = {}


async def synopsis_channel_index(client, channel: str):
    """Cached title→synopsis index for synopsis-only channels."""
    now = time.time()
    cached = _SYN_CHANNEL_CACHE.get(channel)
    if cached and now - cached["at"] < 1800:
        return cached["rows"]
    try:
        peer = await client.get_entity(channel)
        msgs = await client.get_messages(peer, limit=SYNOPSIS_CHANNEL_SCAN_LIMIT)
    except Exception as exc:
        log("ဇာတ်ညွှန်းချန်နယ် ဖတ်လို့မရပါ (%s): %s" % (channel, safe_err(exc)))
        return cached["rows"] if cached else []
    rows = []
    for msg in msgs or []:
        text = getattr(msg, "message", "") or ""
        if not text.strip():
            continue
        rows.append((match_key(text), text_year(text.splitlines()[0]), text))
    _SYN_CHANNEL_CACHE[channel] = {"at": now, "rows": rows}
    log("ဇာတ်ညွှန်းချန်နယ် index: %s (%d posts)" % (channel, len(rows)))
    return rows


async def channel_synopsis_lookup(client, title: str, channel: str) -> str:
    """Find a Burmese synopsis by movie title in a synopsis-only channel."""
    want = match_key(title)
    if not want:
        return ""
    rows = await synopsis_channel_index(client, channel)
    want_year = text_year(title)
    best = ""
    for key, year, text in rows:
        if not key:
            continue
        if want_year and year and year != want_year:
            continue
        if key != want and not similar(key, want) and not (
            min(len(key), len(want)) >= 5 and (key in want or want in key)
        ):
            continue
        cleaned = clean_synopsis(text, title)
        if len(cleaned) > len(best):
            best = cleaned
    return best


def _inline_button_data(reply):
    """Return (start_urls, callback_datas) from a bot reply's inline buttons."""
    starts, callbacks = [], []
    markup = getattr(reply, "reply_markup", None)
    for row in getattr(markup, "rows", None) or []:
        for button in getattr(row, "buttons", None) or []:
            btn_type = getattr(button, "type", None)
            if hasattr(btn_type, "url") and btn_type.url:
                found = BOT_START_RE.search(btn_type.url)
                if found:
                    starts.append((found.group(1).lower(), found.group(2)))
            elif hasattr(btn_type, "data") and btn_type.data:
                callbacks.append(btn_type.data)
    return starts, callbacks


async def _wait_reply_after(client, peer, after_id: int, timeout: float):
    """Wait for the next incoming bot message after our /start."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            got = await client.get_messages(peer, min_id=after_id, limit=10)
        except Exception as exc:
            log("bot အကြောင်းပြန် စစ်လို့မရပါ: " + safe_err(exc))
            return None
        fresh = sorted(
            (m for m in (got or []) if m and not getattr(m, "out", False) and m.id > after_id),
            key=lambda m: m.id,
        )
        if fresh:
            return fresh[-1]
        if asyncio.get_running_loop().time() >= deadline:
            return None
        await asyncio.sleep(1.5)


async def resolve_bot_start_video(client, caption: str):
    """Follow t.me/<Bot>?start=<code> until the video file is obtained.

    @indiammsubzkar posts end with https://t.me/MMYoteShinYone_Bot?start=CODE.
    That bot returns a button to @MMYoteShinYone2_Bot?start=CODE, whose callback
    button delivers the movie with a 120-second auto-delete. The video is
    forwarded to Saved Messages immediately so it survives the scan.
    Returns ([messages], entity, deep_link) or (None, None, reason).
    """
    match = BOT_START_RE.search(caption or "")
    if not match:
        return None, None, "bot start link မပါပါ"
    first = (match.group(1).lower(), match.group(2))
    queue = [first]
    seen = set()
    errors = []
    for _hop in range(4):
        if not queue:
            break
        username, code = queue.pop(0)
        if (username, code) in seen:
            continue
        seen.add((username, code))
        try:
            bot = await client.get_entity("@" + username)
            sent = await client.send_message(bot, "/start " + code)
            reply = await _wait_reply_after(client, bot, sent.id, BOT_START_TIMEOUT)
            if not reply:
                errors.append("@%s ပြန်မလာပါ" % username)
                continue
            video = reply if is_likely_movie(reply) else None
            starts, callbacks = _inline_button_data(reply)
            if not video and callbacks:
                try:
                    await client(
                        functions.messages.GetBotCallbackAnswerRequest(
                            peer=bot, msg_id=reply.id, data=callbacks[0]
                        )
                    )
                    after = await _wait_reply_after(client, bot, reply.id, BOT_START_TIMEOUT)
                    if after and is_likely_movie(after):
                        video = after
                    elif after:
                        reply = after
                        starts, callbacks = _inline_button_data(after)
                except Exception as exc:
                    errors.append("callback failed: " + safe_err(exc))
            if video:
                # Forward right away: the delivering bot auto-deletes in 120s.
                fwd = await client.forward_messages("me", video)
                copies = fwd if isinstance(fwd, list) else [fwd]
                copies = [m for m in copies if m and is_likely_movie(m)]
                if copies:
                    log("bot deep link ကနေ ဇာတ်ကားရပြီ (Saved Messages ထဲ ကူးထားပါပြီ): " + match.group(0))
                    return copies, bot, match.group(0)
                errors.append("forward to Saved Messages failed")
            else:
                for item in starts:
                    if item not in seen:
                        queue.append(item)
                if not starts:
                    errors.append("@%s မှာ ဗီဒီယို မတွေ့ပါ" % username)
        except Exception as exc:
            errors.append("@%s: %s" % (username, safe_err(exc)))
    return None, None, " | ".join(errors[-3:]) or "bot deep link မှာ ဇာတ်ကား မရပါ"


def invite_hash(link: str) -> str:
    return str(link or "").rsplit("/", 1)[-1]


_JOINED_INVITES = set()


async def open_peer(client, raw, allow_join=True):
    """Resolve a username/id/invite link to an entity that can be read.

    A private invite link needs the account to be a member. When the account
    is not in yet, join it once so the posts inside can be used.
    """
    error = None
    try:
        entity = await client.get_entity(raw)
        if getattr(entity, "id", None) is not None:
            return entity
        error = ValueError("invite not joined")
    except Exception as exc:
        error = exc
    if not allow_join:
        raise error
    match = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", str(raw))
    if not match:
        raise error
    invite_hash = match.group(1)
    if invite_hash not in _JOINED_INVITES:
        try:
            await client(ImportChatInviteRequest(invite_hash))
            log("invite ချန်နယ်ထဲ ဝင်လိုက်တယ်")
        except Exception as exc:
            if "already" not in type(exc).__name__.lower():
                raise
        _JOINED_INVITES.add(invite_hash)
    entity = await client.get_entity(raw)
    if getattr(entity, "id", None) is None:
        raise error or ValueError("invite read failed")
    return entity


async def invite_links_in_peer(client, entity, limit: int = None) -> list:
    """Invite links posted inside an invite channel/group.

    @mwmainchannel007 often links to a hub channel whose posts carry two or
    three further invite links; the movie itself lives behind one of those.
    """
    cap = limit or INVITE_NESTED_SCAN_LIMIT
    found = []
    seen = set()
    try:
        async for msg in client.iter_messages(entity, limit=cap):
            for link in find_invite_links(getattr(msg, "message", "") or ""):
                key = invite_hash(link)
                if key in seen:
                    continue
                seen.add(key)
                found.append(link)
                if len(found) >= MAX_INVITE_LINKS:
                    return found
    except Exception as exc:
        log("nested invite scan failed: " + safe_err(exc))
    return found


def telegram_link(entity, msg_id: int) -> str:
    username = getattr(entity, "username", "") if entity else ""
    if username:
        return f"https://t.me/{username}/{msg_id}"
    raw = abs(int(getattr(entity, "id", 0) or 0))
    text = str(raw)
    if text.startswith("100") and len(text) > 3:
        return f"https://t.me/c/{text[3:]}/{msg_id}"
    return f"https://t.me/c/{text}/{msg_id}"


def is_forwardable(msg) -> bool:
    if getattr(msg, "noforwards", False):
        return False
    chat = getattr(msg, "chat", None)
    if chat is not None and getattr(chat, "noforwards", False):
        return False
    return True


def is_video_msg(msg) -> bool:
    if not msg or isinstance(msg, MessageService):
        return False
    if getattr(msg, "video", None):
        return True
    doc = getattr(msg, "document", None)
    if doc is None:
        return False
    mime = str(getattr(doc, "mime_type", "") or getattr(doc, "mime", "") or "")
    return mime.startswith("video/")


def movie_messages(messages):
    return [m for m in messages if is_video_msg(m)]


def photo_score(msg) -> int:
    photo = getattr(msg, "photo", None)
    if photo is None:
        return 0
    best = 0
    for size in getattr(photo, "sizes", []) or []:
        area = int(getattr(size, "w", 0) or 0) * int(getattr(size, "h", 0) or 0)
        best = max(best, area, int(getattr(size, "size", 0) or 0))
    return best


def best_photo(messages):
    photos = [m for m in messages if getattr(m, "photo", None) is not None]
    return max(photos, key=photo_score) if photos else None


def file_sig(msg) -> str:
    """Stable per-file signature (Telethon Document/Photo identity)."""
    for attr in ("video", "document", "photo"):
        media = getattr(msg, attr, None)
        if media is None:
            continue
        fid = int(getattr(media, "id", 0) or 0)
        if fid:
            return str(fid) + ":" + str(getattr(media, "access_hash", 0) or 0)
    return ""


def has_movie_marker(caption: str) -> bool:
    low = (caption or "").lower()
    return any(marker in low for marker in MOVIE_MARKERS)


def is_series(title: str) -> bool:
    return any(re.search(pattern, title or "", re.I) for pattern in SERIES_PATTERNS)


def slug_title(slug: str) -> str:
    text = re.sub(r"[-_]+", " ", slug or "").strip()
    text = re.sub(r"\b[A-Za-z0-9]{6,8}$", "", text)
    return re.sub(r"\s+", " ", text).strip()


def caption_title(caption: str) -> str:
    web = WEB_MOVIE_RE.search(caption or "")
    slug = slug_title(web.group(1)) if web else ""
    lines = [ln.strip() for ln in (caption or "").splitlines() if ln.strip()]
    skip_prefixes = (
        "web »", "web»", "tele »", "tele»", "http://", "https://",
        "https://t.me/", "join", "အညွှန်း", "📝",
    )
    candidates = []
    for line in lines:
        low = line.lower()
        if low.startswith(skip_prefixes):
            continue
        if "t.me/" in low and len(line) < 140:
            continue
        candidates.append(line)
    if slug and (not candidates or "homietv.com" in candidates[0].lower()):
        return slug
    return candidates[0] if candidates else slug


FILE_NOISE_RE = re.compile(
    r"\b(?:480p|540p|576p|720p|1080p|2160p|4k|8k|hdrip|web-?dl|webrip|"
    r"bluray|blu-ray|brrip|bdrip|dvdrip|hdcam|camrip|hdts|hdrip|predvd|"
    r"x264|x265|h264|h265|hevc|avc|aac|ac3|ddp?5[ .]1|dd5[ .]1|truehd|"
    r"hq|edit|nf|amzn|dsnp|hmax|hotstar|zee5|sonyliv|"
    r"hindi|tamil|telugu|malayalam|kannada|bengali|punjabi|"
    r"dual[\s-]?audio|multi[\s-]?audio|dubbed|esub|msub)\b",
    re.I,
)


def video_file_name(msg) -> str:
    doc = getattr(getattr(msg, "media", None), "document", None)
    for attr in getattr(doc, "attributes", []) or []:
        name = getattr(attr, "file_name", None)
        if name:
            return str(name)
    return ""


def title_from_filename(name: str) -> str:
    base = os.path.splitext(name or "")[0]
    base = re.sub(r"[._]+", " ", base)
    base = re.sub(r"\[[^\]]*\]", " ", base)
    base = re.sub(r"\([^)]*\)", " ", base)
    base = re.sub(r"\b(?:19|20)\d{2}\b", " ", base)
    base = FILE_NOISE_RE.sub(" ", base)
    base = re.sub(r"[^\w\u1000-\u109F]+", " ", base, flags=re.UNICODE)
    return re.sub(r"\s+", " ", base).strip()


def movie_file_title(messages) -> str:
    """Use the movie file name (deep caption) as the canonical title."""
    for msg in messages or []:
        if not is_video_msg(msg):
            continue
        guess = title_from_filename(video_file_name(msg))
        if guess and not re.fullmatch(r"[\d\s]+", guess):
            return guess
    return ""


def text_year(text: str) -> str:
    found = re.search(r"\b((?:19|20)\d{2})\b", text or "")
    return found.group(1) if found else ""


def video_duration(msg) -> int:
    """Duration in seconds from the video attribute, or 0 when unknown."""
    doc = getattr(msg, "document", None)
    if doc is None:
        doc = getattr(getattr(msg, "media", None), "document", None)
    for attr in getattr(doc, "attributes", []) or []:
        if isinstance(attr, DocumentAttributeVideo):
            return int(getattr(attr, "duration", 0) or 0)
    return 0


NON_MOVIE_MARKERS = ("trailer", "teaser", "promo", "sample", "ကြော်ငြာ")


def is_likely_movie(msg) -> bool:
    """Reject clips that are clearly not the movie (ads, trailers, promos).

    Nothing is posted when this returns False, so a source channel's ad video
    can no longer be forwarded in place of the real movie.
    """
    if not is_video_msg(msg) or not is_forwardable(msg):
        return False
    text = ((getattr(msg, "message", "") or "") + " " + video_file_name(msg)).lower()
    if is_ad_text(text) or any(marker in text for marker in NON_MOVIE_MARKERS):
        return False
    duration = video_duration(msg)
    if duration and duration < MIN_MOVIE_SECONDS:
        return False
    return True


def clean_synopsis(text: str, title: str = "") -> str:
    """Keep synopsis lines; drop links, title echo and separator junk.

    For TMDB-preferred sources we want the TMDB overview (English) to survive
    this filter so resolve_synopsis() can translate it to Burmese.
    """
    lines = []
    tkey = norm_title(title)
    for raw in (text or "").splitlines():
        line = raw.strip()
        if len(line) < 20:
            continue
        low = line.lower()
        if any(x in low for x in ("http", "t.me/", "@", "imdb", "rotten tomatoes",
                                  "rating", "subscribe", "join channel")):
            continue
        if tkey and (
            norm_title(line) == tkey
            or (len(line) <= 120 and title and match_key(line) == match_key(title))
        ):
            continue
        if set(line) <= set("=-_~*#• 0123456789။..!!"):
            continue
        lines.append(line)
    return "\n".join(lines[:10])[:1500].strip()


# ---------------------------------------------------------------------------
# Local state
# ---------------------------------------------------------------------------

_STATE_DB = [None, False]


def _state_db():
    """MongoDB handle for the watcher state, or None when not configured."""
    if _STATE_DB[1]:
        return _STATE_DB[0]
    _STATE_DB[1] = True
    uri = os.environ.get("MONGODB_URI", "").strip()
    if not uri:
        return None
    try:
        from pymongo import MongoClient

        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        try:
            db = client.get_default_database()
        except Exception:
            db = None
        _STATE_DB[0] = db or client["movie_filter"]
    except Exception:
        _STATE_DB[0] = None
    return _STATE_DB[0]


# ---------- dynamic watch sources (managed by bot /addwatch) ----------
WATCH_EXTRA_FILE = os.environ.get(
    "WATCH_EXTRA_SOURCES_FILE", os.path.join(HERE, "watch_extra_sources.json")
)
BASE_SOURCES = list(SOURCES)
BASE_BACKFILL_SOURCES = list(BACKFILL_SOURCES)


def clean_watch_source(raw):
    """Normalize a user-supplied channel username or invite link, or '' if invalid."""
    text = str(raw or "").strip()
    match = re.search(r"t\.me/(?:\+|joinchat/)([A-Za-z0-9_-]+)", text, re.I)
    if match:
        return "https://t.me/+" + match.group(1)
    if re.search(r"t\.me/c/\d+", text, re.I):
        return ""  # private numeric links need an access hash; use an invite link
    match = re.search(r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z][A-Za-z0-9_]{3,})/?", text, re.I)
    if match:
        return "@" + match.group(1)
    match = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{3,})/?", text)
    if match:
        return "@" + match.group(1)
    return ""


def _extra_col():
    db = _state_db()
    if db is None:
        return None
    try:
        return db["watch_extra_sources"]
    except Exception:
        return None


def _load_extra_records():
    col = _extra_col()
    if col is not None:
        try:
            return [
                {"source": d.get("source"), "backfill": bool(d.get("backfill"))}
                for d in col.find().sort("_id", 1)
                if d.get("source")
            ]
        except Exception:
            pass
    try:
        with open(WATCH_EXTRA_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("sources", []) if isinstance(data, dict) else data
        return [
            {"source": it.get("source"), "backfill": bool(it.get("backfill"))}
            for it in items if isinstance(it, dict) and it.get("source")
        ]
    except Exception:
        return []


def _save_extra_records(items):
    col = _extra_col()
    if col is not None:
        try:
            col.delete_many({})
            if items:
                col.insert_many([
                    {"_id": _norm_source(it["source"]), "source": it["source"],
                     "backfill": bool(it.get("backfill")),
                     "added_at": datetime.now(MMT).isoformat()}
                    for it in items
                ])
            return
        except Exception:
            pass
    tmp = WATCH_EXTRA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"sources": items}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, WATCH_EXTRA_FILE)


def refresh_watch_sources():
    """Reload dynamic sources added via bot command; call before each scan."""
    global SOURCES, BACKFILL_SOURCES, BACKFILL_LABELS
    extras = _load_extra_records()
    extra_sources = [it["source"] for it in extras]
    SOURCES = list(dict.fromkeys(BASE_SOURCES + extra_sources))
    dynamic_backfill = [it["source"] for it in extras if it.get("backfill")]
    BACKFILL_SOURCES = list(dict.fromkeys(BASE_BACKFILL_SOURCES + dynamic_backfill))
    BACKFILL_LABELS = {_norm_source(s) for s in BACKFILL_SOURCES}
    return SOURCES


def add_watch_source(raw, backfill=False):
    """Add one channel to the runtime watch list. Returns (ok, message)."""
    text = str(raw or "").strip()
    if not text:
        return False, "ချန်နယ်လင့် မပါပါ။ /addwatch @username လို့ ပို့ပါ။"
    source = clean_watch_source(text)
    if not source:
        return False, "ချန်နယ်လင့် မမှန်ပါ။ `@username` သို့ `https://t.me/+...` invite link ပို့ပါ။"
    key = _norm_source(source)
    items = _load_extra_records()
    if any(_norm_source(it["source"]) == key for it in items) or \
       any(_norm_source(s) == key for s in BASE_SOURCES):
        return False, f"ဒီချန်နယ်က စာရင်းထဲ ရှိပြီးသားပါ: {source}"
    items.append({"source": source, "backfill": bool(backfill),
                  "added_at": datetime.now(MMT).isoformat()})
    _save_extra_records(items)
    refresh_watch_sources()
    mode = " (အဟောင်းပါ ပြန်ဆွဲ)" if backfill else ""
    return True, f"✅ ထည့်ပြီးပါပြီ: {source}{mode} — နောက်တစ်ခေါက် /watch မှာ စောင့်ကြည့်မယ်။"


def remove_watch_source(index):
    """Remove one dynamically-added source by its 1-based number in /watchsrc."""
    items = _load_extra_records()
    if not items:
        return False, "bot ကနေ ထည့်ထားတဲ့ ချန်နယ် မရှိသေးပါ။"
    try:
        idx = int(index) - 1
    except (TypeError, ValueError):
        return False, "နံပါတ်မှန်ပါ။ /watchsrc နဲ့ ကြည့်ပါ။"
    if idx < 0 or idx >= len(items):
        return False, "နံပါတ် မရှိပါ။ /watchsrc နဲ့ ကြည့်ပါ။"
    removed = items.pop(idx)
    _save_extra_records(items)
    refresh_watch_sources()
    return True, f"✅ ဖယ်လိုက်ပါပြီ: {removed['source']}"


def watch_sources_info():
    """Return (base_sources, dynamic_extras) for /watchsrc."""
    refresh_watch_sources()
    return list(BASE_SOURCES), _load_extra_records()


refresh_watch_sources()


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"last_ids": {}, "seen_keys": [],
                     "backfill_ids": {}, "backfill_done": []}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except Exception:
            pass
        # Render's disk is ephemeral; keep the cursors in MongoDB too so a
        # redeploy does not restart the backfill from the oldest post.
        db = _state_db()
        if db is not None:
            try:
                doc = db["watcher_state"].find_one({"_id": "main"})
                saved = (doc or {}).get("data")
                if isinstance(saved, dict):
                    self.data.update(saved)
            except Exception:
                pass
        if not isinstance(self.data.get("last_ids"), dict):
            self.data["last_ids"] = {}
        if not isinstance(self.data.get("seen_keys"), list):
            self.data["seen_keys"] = []
        if not isinstance(self.data.get("backfill_ids"), dict):
            self.data["backfill_ids"] = {}
        if not isinstance(self.data.get("backfill_done"), list):
            self.data["backfill_done"] = []

    def last_id(self, key: str) -> int:
        try:
            return int(self.data["last_ids"].get(key, 0))
        except (TypeError, ValueError):
            return 0

    def set_last_id(self, key: str, msg_id: int) -> None:
        if msg_id > self.last_id(key):
            self.data["last_ids"][key] = int(msg_id)

    def backfill_id(self, key: str) -> int:
        try:
            return int(self.data["backfill_ids"].get(key, 0))
        except (TypeError, ValueError):
            return 0

    def set_backfill_id(self, key: str, msg_id: int) -> None:
        if int(msg_id) >= self.backfill_id(key):
            self.data["backfill_ids"][key] = int(msg_id)

    def backfill_done(self, key: str) -> bool:
        return key in self.data["backfill_done"]

    def mark_backfill_done(self, key: str) -> None:
        if key not in self.data["backfill_done"]:
            self.data["backfill_done"].append(key)

    def seen(self, key: str) -> bool:
        return bool(key) and key in self.data["seen_keys"]

    def mark(self, keys) -> None:
        for key in keys:
            if key and key not in self.data["seen_keys"]:
                self.data["seen_keys"].append(key)
        self.data["seen_keys"] = self.data["seen_keys"][-MAX_SEEN_KEYS:]

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        db = _state_db()
        if db is not None:
            try:
                db["watcher_state"].replace_one(
                    {"_id": "main"},
                    {"_id": "main", "data": self.data},
                    upsert=True,
                )
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Source grouping
# ---------------------------------------------------------------------------

async def collect_groups(client, entity, last_id: int, limit: int = None,
                         after=SCAN_AFTER, reverse: bool = False,
                         stats: dict = None):
    groups = []
    by_group = {}
    cap = limit or SCAN_LIMIT
    raw = 0
    async for msg in client.iter_messages(
            entity, min_id=last_id, reverse=reverse, limit=cap):
        raw += 1
        if isinstance(msg, MessageService):
            continue
        when = getattr(msg, "date", None)
        if after is not None and when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when.astimezone(MMT) < after:
                continue
        gid = getattr(msg, "grouped_id", None)
        if gid:
            if gid not in by_group:
                by_group[gid] = []
                groups.append(by_group[gid])
            by_group[gid].append(msg)
        else:
            groups.append([msg])
    if stats is not None:
        stats["raw"] = raw
        stats["limit"] = cap
    return groups


def group_title(group) -> str:
    caption = next(
        (m.message for m in group if getattr(m, "message", "") and m.message.strip()),
        "",
    )
    return norm_title(caption_title(caption))


def combine_photo_video_groups(groups):
    """Join standalone photo posts with the matching video post after them."""
    groups = sorted(groups, key=lambda g: max((m.id for m in g), default=0))
    merged = []
    pending = {}
    used = set()
    for i, group in enumerate(groups):
        if i in used:
            continue
        videos = movie_messages(group)
        photo = best_photo(group)
        if photo and not videos:
            key = group_title(group)
            for j in range(i + 1, min(len(groups), i + 7)):
                candidate = groups[j]
                if j in used or not movie_messages(candidate) or best_photo(candidate):
                    continue
                if key and key == group_title(candidate):
                    pending[j] = group
                    used.add(i)
                    break
            else:
                merged.append(group)
            continue
        if videos and not photo:
            poster_group = pending.get(i)
            if poster_group is None:
                key = group_title(group)
                for j in range(i - 1, max(-1, i - 7), -1):
                    if j in used or j in pending:
                        continue
                    candidate = groups[j]
                    if not best_photo(candidate) or movie_messages(candidate):
                        continue
                    if key and key == group_title(candidate):
                        poster_group = candidate
                        used.add(j)
                        break
            merged.append((poster_group + group) if poster_group else group)
            continue
        merged.append(group)
    return merged


async def group_messages(client, source, last_id: int, backfill: bool = False,
                         stats: dict = None):
    if backfill:
        return combine_photo_video_groups(
            await collect_groups(client, source, last_id,
                                 limit=BACKFILL_SCAN_LIMIT,
                                 after=None, reverse=True, stats=stats)
        )
    return combine_photo_video_groups(
        await collect_groups(client, source, last_id, stats=stats)
    )


def compact_key(text: str) -> str:
    return re.sub(r"\s+", "", norm_title(text))


RESOLUTION_TOKENS = (
    ("2160p", 5),
    ("4k", 5),
    ("1440p", 4),
    ("1080p", 3),
    ("720p", 2),
    ("576p", 1),
    ("540p", 1),
    ("480p", 1),
    ("360p", 0),
)


def resolution_rank(msg) -> int:
    """Higher is better; 1080p outranks 720p."""
    text = (video_file_name(msg) + " " + (getattr(msg, "message", "") or "")).lower()
    for token, rank in RESOLUTION_TOKENS:
        if re.search(r"(?<!\d)" + re.escape(token) + r"(?!\d)", text):
            return rank
    return -1


def movie_year(messages) -> str:
    for msg in messages or []:
        if is_video_msg(msg):
            found = text_year(video_file_name(msg))
            if found:
                return found
    return ""


def group_is_ad(group) -> bool:
    text = " ".join(
        (getattr(m, "message", "") or "") + " " + video_file_name(m)
        for m in group or []
    )
    return is_ad_text(text)


def group_match_score(title: str, group, want_year: str = "") -> float:
    """Score how well a channel group matches the wanted movie title/year.

    Uses both the caption title and the video file name, so an ad whose caption
    is unrelated to the movie cannot win on a lucky fuzzy match. A known year
    that differs is heavily penalised.
    """
    want = compact_key(title)
    if not want:
        return 0.0
    scores = []
    caption_key = compact_key(group_title(group))
    if caption_key:
        scores.append(difflib.SequenceMatcher(None, want, caption_key).ratio())
    file_key = compact_key(movie_file_title(group))
    if file_key:
        scores.append(difflib.SequenceMatcher(None, want, file_key).ratio())
    if not scores:
        return 0.0
    score = max(scores)
    got_year = movie_year(group)
    if want_year and got_year:
        if got_year != want_year:
            return 0.0
        score += 0.15
    return score


def movie_identity(group):
    """(title, year) identity used to merge same movie at several resolutions."""
    title = match_key(movie_file_title(group)) or match_key(group_title(group))
    return (title, movie_year(group))


def same_movie(identity, other) -> bool:
    title, year = identity
    other_title, other_year = other
    if not title or title != other_title:
        return False
    return not year or not other_year or year == other_year


def merge_resolution_groups(groups):
    """Combine every version of one movie, 1080p first, then 720p."""
    messages = []
    seen_ids = set()
    for group in groups:
        for msg in group or []:
            if msg.id in seen_ids:
                continue
            seen_ids.add(msg.id)
            messages.append(msg)
    messages.sort(
        key=lambda m: (0 if is_video_msg(m) else 1, -resolution_rank(m), m.id)
    )
    merged = []
    seen_sigs = set()
    for msg in messages:
        sig = file_sig(msg) if is_video_msg(msg) else ""
        if sig and sig in seen_sigs:
            continue
        if sig:
            seen_sigs.add(sig)
        merged.append(msg)
    return merged


async def find_movie_group_in_channel(
    client, entity, limit: int = 30, title: str = "", want_year: str = ""
):
    groups = combine_photo_video_groups(
        # Invite hubs can hold the movie far back in their history.
        await collect_groups(client, entity, 0, limit, after=None)
    )
    title = (title or "").strip()
    if not title:
        # Without a title there is no safe way to tell the movie from an ad.
        return None
    candidates = []
    want = compact_key(title) if title else ""
    stats = {"groups": len(groups), "video": 0, "blocked": 0}
    rejects = []
    for group in groups:
        # Invite-linked movie channels often post video-only messages, so a
        # photo must not be required here. Ads/trailers are never eligible.
        if not any(is_likely_movie(m) for m in group):
            continue
        if group_is_ad(group):
            continue
        stats["video"] += 1
        if not all(is_forwardable(m) for m in group):
            stats["blocked"] += 1
            continue
        score = group_match_score(title, group, want_year)
        if score < INVITE_MATCH_MIN:
            if len(rejects) < 6:
                rejects.append((score, group_title(group), movie_file_title(group)))
            continue
        candidates.append((score, group))
    if want and not candidates:
        label = (getattr(entity, "title", "") or getattr(entity, "username", "") or "")[:50]
        log(
            "   invite match မရ: channel=%r groups=%d video=%d blocked=%d want=%r"
            % (label, stats["groups"], stats["video"], stats["blocked"], title[:70])
        )
        for score, cap_title, file_title in rejects:
            log(
                "      score=%.2f cap=%r file=%r"
                % (score, cap_title[:60], file_title[:60])
            )
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    best = candidates[0][1]
    best_identity = movie_identity(best)
    if best_identity[0]:
        selected = [
            group for _, group in candidates
            if same_movie(movie_identity(group), best_identity)
        ]
    else:
        selected = [best]
    return merge_resolution_groups(selected)


async def find_video_near(client, channel_id: int, msg_id: int, title: str,
                          want_year: str = ""):
    """Linked posts often contain a photo, then the video in the next post."""
    ids = [msg_id - 1, msg_id, msg_id + 1, msg_id + 2]
    try:
        got = await client.get_messages(channel_id, ids=ids)
    except Exception:
        return None
    messages = [
        m for m in (got or []) if m and not isinstance(m, MessageService)
    ]
    videos = [m for m in messages if is_likely_movie(m)]
    if not videos:
        return None
    want = compact_key(title)
    if not want:
        return None

    def score_of(msg):
        scores = []
        got_title = compact_key(caption_title(getattr(msg, "message", "")))
        if got_title:
            scores.append(difflib.SequenceMatcher(None, want, got_title).ratio())
        got_file = compact_key(title_from_filename(video_file_name(msg)))
        if got_file:
            scores.append(difflib.SequenceMatcher(None, want, got_file).ratio())
        if not scores:
            return 0.0
        score = max(scores)
        got_year = text_year(
            video_file_name(msg) + " " + (getattr(msg, "message", "") or "")
        )
        if want_year and got_year:
            if got_year != want_year:
                return 0.0
            score += 0.15
        return score

    best = max(videos, key=score_of)
    if score_of(best) < INVITE_MATCH_MIN:
        return None
    photos = [
        m for m in messages if getattr(m, "photo", None) is not None and is_forwardable(m)
    ]
    photo = max(photos, key=score_of) if photos else None
    if photo is not None and score_of(photo) < INVITE_MATCH_MIN:
        photo = None
    return ([photo, best] if photo else [best])


async def resolve_linked_video(client, channel_id, msg_id: int, title: str,
                               want_year: str = ""):
    """Follow photo-only mirror links until a matching video is found."""
    seen = set()
    entity = channel_id
    for _ in range(4):
        pair = (str(channel_id), int(msg_id))
        if pair in seen:
            break
        seen.add(pair)
        try:
            got = await client.get_messages(channel_id, ids=[int(msg_id)])
        except Exception:
            return None, entity
        found = [
            m for m in (got or []) if m and not isinstance(m, MessageService)
        ]
        if not found:
            return None, entity
        entity = getattr(found[0], "chat", entity)
        # Only accept the linked post when it actually holds a movie file;
        # an ad/trailer video in the same post must not stop the search.
        if any(is_likely_movie(m) for m in found):
            return found, entity
        nearby = await find_video_near(client, channel_id, int(msg_id), title,
                                       want_year)
        if nearby:
            return nearby, entity
        nested = find_movie_link(getattr(found[0], "message", "") or "")
        if not nested:
            return None, entity
        channel_id, msg_id = nested
    return None, entity


async def build_item(client, label: str, source_entity, group):
    caption = next(
        (m.message for m in group if getattr(m, "message", "") and m.message.strip()),
        "",
    )
    source_caption = caption
    source_display = caption_title(caption).strip()
    source_is_homie = needs_homie(label)

    direct_videos = [m for m in movie_messages(group) if is_likely_movie(m)]
    want_year = movie_year(group)
    tme_link = find_movie_link(caption)
    invites = find_invite_links(caption)
    invite = invites[0] if invites else None
    marker = has_movie_marker(caption)

    file_display = movie_file_title(group)
    display = source_display
    if source_is_homie and file_display:
        # Video-only channels (e.g. @bcm12345678) caption the post with a
        # number only; the movie name lives in the document filename.
        display = file_display
    title_key = match_key(display) or match_key(caption)
    match_title = file_display or display

    if is_series(display) or is_series(caption):
        return None, "series — @UwinzawnyuntBot ဆီ မပို့ဘူး"
    if is_ad_text(caption):
        return None, "ကြော်ငြာ/ဂိမ်း post — မပို့ဘူး"

    has_link = bool(tme_link or invite)
    if not title_key and not has_link:
        return None, "no title"

    post_entity = source_entity
    post_messages = group
    poster_entity = source_entity

    resolved = False
    tme_error = ""
    post_link_override = ""
    bot_start = BOT_START_RE.search(caption)
    if (bot_start and BOT_START_VIDEO_ENABLED and not direct_videos):
        copies, bot_entity, deep_link = await resolve_bot_start_video(client, caption)
        if copies:
            post_messages = copies
            # Copies live in Saved Messages ("me"): forwarding from there works
            # even after the delivering bot auto-deletes its 120s message.
            post_entity = "me"
            poster_entity = source_entity
            post_link_override = deep_link
            resolved = True
            # The bot's own caption is promo text; the title comes from the
            # source post (normalized to a clean English title).
            display = source_english_title(source_display) or source_display
            title_key = match_key(display) or match_key(caption)
            match_title = display
            log("   bot deep link title: " + display[:80])
        else:
            tme_error = deep_link or "bot deep link မရပါ"

    if not resolved and tme_link and (source_is_homie or marker or not direct_videos):
        channel_id, msg_id = tme_link
        try:
            fetched = await client.get_messages(channel_id, ids=[msg_id])
            found = [
                m for m in (fetched or []) if m and not isinstance(m, MessageService)
            ]
            if not found:
                return None, "link post မရပါ"
            if any(is_likely_movie(m) for m in found):
                post_messages = found
                try:
                    post_entity = await client.get_entity(channel_id)
                except Exception:
                    post_entity = getattr(found[0], "chat", channel_id)
                poster_entity = post_entity
                resolved = True
            else:
                linked, linked_entity = await resolve_linked_video(
                    client, channel_id, int(msg_id), match_title, want_year
                )
                if linked:
                    post_messages = linked
                    post_entity = linked_entity
                    poster_entity = linked_entity
                    resolved = True
                else:
                    tme_error = "link post မှာ ဇာတ်ကား ဗီဒီယို မပါပါ"
        except Exception as exc:
            tme_error = "link read failed: " + safe_err(exc)

    if not resolved and invites and (marker or not direct_videos):
        # Follow every invite link in the post, then any invite links found
        # inside those channels (depth-first hubs often hold 2-3 more links).
        queue = list(invites)
        seen_invites = set()
        errors = []
        budget = MAX_INVITE_LINKS
        for _depth in range(INVITE_DEPTH):
            if not queue or resolved or budget <= 0:
                break
            next_queue = []
            for link in queue:
                if resolved or budget <= 0:
                    break
                key = invite_hash(link)
                if key in seen_invites:
                    continue
                seen_invites.add(key)
                budget -= 1
                try:
                    peer = await asyncio.wait_for(open_peer(client, link), 25)
                except Exception as exc:
                    errors.append("invite read failed: " + safe_err(exc))
                    continue
                try:
                    found = await asyncio.wait_for(
                        find_movie_group_in_channel(
                            client, peer, INVITE_SCAN_LIMIT, match_title, want_year
                        ),
                        20,
                    )
                except Exception as exc:
                    errors.append("invite scan failed: " + safe_err(exc))
                    continue
                if found:
                    post_messages = found
                    post_entity = peer
                    poster_entity = peer
                    resolved = True
                    log("   invite ထဲက ဇာတ်ကားရပြီ: " + str(
                        getattr(peer, "username", "") or getattr(peer, "id", "")))
                    break
                for nested in await invite_links_in_peer(client, peer):
                    nkey = invite_hash(nested)
                    if (nkey not in seen_invites
                            and invite_hash(nested) not in {
                                invite_hash(x) for x in next_queue
                            }):
                        next_queue.append(nested)
            queue = next_queue
        if not resolved:
            reason = errors[-1] if errors else "invite ထဲမှာ ဇာတ်ကား မတွေ့ဘူး"
            return None, (tme_error + " | " + reason) if tme_error else reason

    if not resolved and source_is_homie and not direct_videos:
        return None, tme_error or "no movie link"

    # A resolved link/invite is authoritative: its caption or file name gives
    # the movie title. This lets invite posts work for every source channel.
    linked_caption = next(
        (m.message for m in post_messages
         if is_video_msg(m) and getattr(m, "message", "") and m.message.strip()),
        "",
    ) or next(
        (m.message for m in post_messages if getattr(m, "message", "") and m.message.strip()),
        "",
    )
    if linked_caption and linked_caption != caption and not (bot_start and resolved):
        candidate_display = caption_title(linked_caption).strip()
        candidate_key = match_key(candidate_display) or match_key(linked_caption)
        if candidate_key and (
            not title_key or source_is_homie or marker or not direct_videos
        ):
            caption = linked_caption
            display = candidate_display
            title_key = candidate_key

    file_display = movie_file_title(post_messages) or movie_file_title(group)
    numeric_title = bool(display) and bool(re.fullmatch(r"[\d\s]+", display))
    if file_display and not (bot_start and resolved) and (
        source_is_homie
        or not direct_videos
        or not display
        or numeric_title
    ):
        # File names are the most reliable title for linked/invite movies and
        # for posts whose caption is only a number.
        display = file_display
        title_key = match_key(display) or match_key(caption)

    if not title_key:
        return None, "no title"
    if is_series(display) or is_series(caption):
        return None, "series — @UwinzawnyuntBot ဆီ မပို့ဘူး"
    if is_ad_text(caption):
        return None, "ကြော်ငြာ/ဂိမ်း post — မပို့ဘူး"

    file_display = movie_file_title(post_messages) or movie_file_title(group)
    if file_display:
        cleaned_file = clean_movie_title(file_display, keep_year=True)
        if cleaned_file and (has_burmese(display) or RELEASE_TAG_RE.search(display or "") or len(display or "") > len(cleaned_file) + 8 or not is_english_title(display)):
            display = cleaned_file
            title_key = match_key(display) or title_key
    if needs_homie(label) and file_display:
        # Deep caption (the movie file name) is the reliable English title:
        # mwmain posts use localized captions, which do not match HomieTV.
        display = clean_movie_title(file_display, keep_year=True) or file_display
        title_key = match_key(display) or match_key(caption)
        if not title_key:
            return None, "no title"
        if is_series(display) or is_series(caption):
            return None, "series — @UwinzawnyuntBot ဆီ မပို့ဘူး"

    videos = [m for m in movie_messages(post_messages) if is_likely_movie(m)]
    if not videos:
        return None, tme_error or "ဇာတ်ကား ဗီဒီယို မဟုတ်ပါ (ကြော်ငြာ/ပိုတို) — မပို့ဘူး"
    if not all(is_forwardable(m) for m in post_messages):
        return None, "forwarding disabled"

    watch_id = max(m.id for m in group)
    post_id = max(m.id for m in post_messages)
    poster_url = ""
    poster_proxy = ""
    poster_id = 0
    synopsis = clean_synopsis(caption, display)
    if not synopsis and source_caption and source_caption != caption:
        # The linked video caption is often only the localized title; keep
        # the original source synopsis as a fallback when HomieTV has no match.
        synopsis = clean_synopsis(source_caption, source_display)
    need_homie = source_is_homie
    alias_keys = []
    for value in (display, file_display, source_display, source_caption, caption):
        key_value = match_key(value)
        if key_value and key_value != title_key and key_value not in alias_keys:
            alias_keys.append(key_value)
    tmdb_pref = prefer_tmdb(label)
    if source_is_homie or tmdb_pref:
        # mwmain/bcm posts: the scan fills poster_url from web search, then
        # TMDB as fallback. HomieTV is used for synopsis only (never images).
        # The source photo stays only as last resort.
        poster = best_photo(post_messages) or best_photo(group)
        if poster is not None:
            poster_entity = post_entity if best_photo(post_messages) else source_entity
            poster_id = poster.id
        else:
            poster_id = 0
    else:
        poster = best_photo(post_messages)
        if poster is not None:
            poster_entity = post_entity
        else:
            poster = best_photo(group)
            poster_entity = source_entity
        if poster is None:
            # No usable source photo: allow the web -> TMDB poster fallback.
            poster_id = 0
        else:
            poster_id = poster.id

    return {
        "label": label,
        "title": display[:4000],
        "synopsis": synopsis,
        "source_caption": source_caption,
        "source_display": source_display,
        "post_link_override": post_link_override,
        "self_contained": is_self_contained(label),
        "title_key": title_key,
        "alias_keys": alias_keys,
        "homie_title": clean_movie_title(file_display or display, keep_year=True) or (file_display or display),
        "movie_year": movie_year(post_messages) or movie_year(group),
        "watch_link": telegram_link(source_entity, watch_id),
        "post_link": post_link_override or telegram_link(post_entity, post_id),
        "post_entity": post_entity,
        "poster_entity": poster_entity,
        "poster_url": poster_url,
        "poster_proxy": poster_proxy,
        "poster_id": poster_id,
        "need_homie": need_homie,
        "need_poster": True,
        "prefer_tmdb": prefer_tmdb(label),
        "video_ids": [m.id for m in videos],
        "sigs": [s for m in post_messages if (s := file_sig(m))],
        "last_id": watch_id,
    }, ""


# ---------------------------------------------------------------------------
# Read-only duplicate checks
# ---------------------------------------------------------------------------

async def load_index(client, peer, limit: int):
    """Read one peer once and reuse it for every movie in this scan."""
    titles, sigs = set(), set()
    try:
        msgs = await client.get_messages(peer, limit=limit)
    except Exception as exc:
        log("duplicate index မရပါ: " + safe_err(exc))
        return titles, sigs
    for msg in msgs or []:
        if not msg:
            continue
        key = match_key(getattr(msg, "message", ""))
        if key:
            titles.add(key)
        sig = file_sig(msg)
        if sig:
            sigs.add(sig)
    log("duplicate index: " + str(len(titles)) + " titles, " + str(len(sigs)) + " files")
    return titles, sigs


def item_title_keys(item) -> list:
    keys = [item.get("title_key")]
    keys.extend(item.get("alias_keys") or [])
    return [key for key in dict.fromkeys(keys) if key]


def in_index(index, title_key: str, sigs) -> bool:
    titles, known_sigs = index
    if any(sig in known_sigs for sig in sigs):
        return True
    if title_key in titles:
        return True
    return any(similar(key, title_key) for key in titles)


async def channel_has(client, peer, title_keys, sigs) -> bool:
    """Read the newest channel posts one more time, right before posting.

    The big index is read once when the scan starts; a scan of many movies can
    take minutes, so this catches a post that appeared in the meantime and
    prevents a duplicate upload to the user's channel.
    """
    try:
        msgs = await client.get_messages(peer, limit=80)
    except Exception as exc:
        log("ချန်နယ် ထပ်စစ်လို့မရပါ: " + safe_err(exc))
        return False
    known = set(sigs or [])
    wanted = [title_keys] if isinstance(title_keys, str) else list(title_keys or [])
    for msg in msgs or []:
        if not msg:
            continue
        sig = file_sig(msg)
        if sig and sig in known:
            return True
        key = match_key(getattr(msg, "message", ""))
        if not key:
            continue
        if any(key == want or similar(key, want) for want in wanted if want):
            return True
    return False


async def load_confirmed_dm_index(client, peer, limit: int):
    """Only count bot-DM captions that ended with a success confirmation.

    Failed attempts leave the caption in the DM forever, so treating every
    caption as "already posted" caused real movies to be skipped.  A caption
    now counts only when the bot later replies "ဖန်တီးပြီးပါပြီ", and any
    /newpost or /cancel resets the pending captions.
    """
    titles, sigs = set(), set()
    try:
        msgs = await client.get_messages(peer, limit=limit)
    except Exception as exc:
        log("bot DM duplicate index မရပါ: " + safe_err(exc))
        return titles, sigs
    rows = [m for m in (msgs or []) if m]
    rows.reverse()  # chronological
    pending = []
    for msg in rows:
        text = getattr(msg, "message", "") or ""
        stripped = text.strip()
        if stripped.startswith("/newpost") or stripped.startswith("/cancel"):
            pending = []
            continue
        if "ဖန်တီးပြီးပါပြီ" in text:
            for key, sig in pending:
                if key:
                    titles.add(key)
                if sig:
                    sigs.add(sig)
            pending = []
            continue
        if "မအောင်မြင်" in text or "ချန်နယ်ထဲ မတင်နိုင်" in text:
            pending = []
            continue
        key = match_key(text)
        if key:
            pending.append((key, file_sig(msg)))
    log("bot DM confirmed index: " + str(len(titles)) + " titles, " + str(len(sigs)) + " files")
    return titles, sigs


async def saved_movie_titles(client, limit: int = SAVED_SCAN_LIMIT) -> set:
    titles = set()
    try:
        msgs = await client.get_messages(SAVED_CHAT, limit=limit)
    except Exception as exc:
        log("Saved Messages duplicate scan failed: " + safe_err(exc))
        return titles
    for msg in msgs or []:
        text = getattr(msg, "message", "") or ""
        if "KOWIN Movie Watcher" not in text:
            continue
        for line in text.splitlines():
            if line.strip().startswith("ဇာတ်ကား:"):
                key = match_key(line.split(":", 1)[1].strip())
                if key:
                    titles.add(key)
                break
    return titles


# ---------------------------------------------------------------------------
# Synopsis fallback (movie-reposter code)
# ---------------------------------------------------------------------------

HTTP_UA = {"User-Agent": "Mozilla/5.0"}
_HOMIE_CATALOG = {"at": 0.0, "items": []}
_HOMIE_DETAILS = {}


def fetch_page_text(url: str) -> str:
    # homietv.com blocks/times out from the server, so try the Jina reader
    # proxy first for HomieTV URLs (a 25s dead connect attempt per fetch was
    # the main reason a full scan could not finish in 10 minutes).
    # r.jina.ai returns a Cloudflare 403 ("Just a moment...") when a
    # browser-like User-Agent is sent, so never pass HTTP_UA to Jina.
    if url.startswith(JINA_PREFIX):
        candidates = (url,)
    elif "homietv.com" in url.lower():
        candidates = (JINA_PREFIX + url, url)
    else:
        candidates = (url, JINA_PREFIX + url)
    for candidate in candidates:
        try:
            kwargs = {"timeout": 20}
            if not candidate.startswith(JINA_PREFIX):
                kwargs["headers"] = HTTP_UA
            res = requests.get(candidate, **kwargs)
            if res.status_code == 200 and len(res.text) > 500:
                return res.text
        except Exception:
            continue
    return ""


def original_image_url(img_url: str) -> str:
    try:
        found = parse_qs(urlparse(img_url).query).get("url") or []
        if found:
            return found[0]
    except Exception:
        pass
    return img_url


_HOMIE_ITEM_RE = re.compile(
    r"\[!\[Image\s+\d+:[^\]]*\]\((?P<img>[^)]+)\)"
    r"[^\n]*?###\s+(?P<title>.+?)\s*\]"
    r"\((?P<url>https://www\.homietv\.com/movie/[^)]+)\)",
    re.S,
)


def parse_homie_list(text: str):
    items = []
    for match in _HOMIE_ITEM_RE.finditer(text or ""):
        title = match.group("title").strip()
        url = match.group("url").strip()
        img = match.group("img").strip()
        if not (title and url and img):
            continue
        items.append({
            "title": title,
            "url": url,
            "image": original_image_url(img),
            "proxy_image": img,
        })
    seen = set()
    result = []
    for item in items:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        result.append(item)
    return result


async def homietv_catalog():
    now = time.time()
    cached = _HOMIE_CATALOG["items"]
    if cached and now - _HOMIE_CATALOG["at"] < HOMIE_CACHE_SECONDS:
        return cached
    items = []
    failed = 0
    texts = await asyncio.gather(
        *(asyncio.to_thread(fetch_page_text, url) for url in HOMIE_LIST_URLS),
        return_exceptions=True,
    )
    for page, text in enumerate(texts, 1):
        if not isinstance(text, str) or not text:
            failed += 1
            log("HomieTV page " + str(page) + " မရပါ")
            continue
        items.extend(parse_homie_list(text))
    _HOMIE_CATALOG["at"] = now if items and not failed else 0.0
    _HOMIE_CATALOG["items"] = items
    if items:
        log("HomieTV catalog: " + str(len(items)) + " movies")
    return items


def homie_score(title: str, candidate: str) -> float:
    want = match_key(title)
    got = match_key(candidate)
    if not want or not got:
        return 0.0
    return difflib.SequenceMatcher(None, want, got).ratio()


def _homietv_queries(title: str):
    out = []
    for value in (
        str(title or "").strip(),
        clean_movie_title(title, keep_year=False),
        clean_movie_title(title, keep_year=True),
        title_and_year(title)[0],
    ):
        value = " ".join(str(value or "").split()).strip(" -_:")
        if not value:
            continue
        # also try first 1-3 words for long noisy titles
        words = [w for w in value.split() if w]
        short = " ".join(words[:3]) if len(words) > 3 else value
        for v in (value, short):
            v = v.strip()
            if v and v.lower() not in {x.lower() for x in out}:
                out.append(v)
    return out[:5]


_HOMIE_URL_RE = re.compile(
    r"https?://(?:www\.)?homietv\.com/movie/[A-Za-z0-9._~:/?#@!$&'()*+,;=%-]+", re.I
)


def _homie_urls_from_page(page: str):
    found = _HOMIE_URL_RE.findall(page or "")
    found += re.findall(r'href="(/movie/[^"]+)"', page or "")
    out = []
    for u in found:
        if u.startswith("/"):
            u = "https://www.homietv.com" + u
        u = u.rstrip(".,);\"'")
        if "/movie/" in u and u not in out:
            out.append(u)
    return out


async def homietv_movie(title: str):
    if not title:
        return None
    items = await homietv_catalog()
    if not items:
        return None
    best = None
    best_q = title
    best_score = 0.0
    for q in _homietv_queries(title):
        cand = max(items, key=lambda item: homie_score(q, item["title"]))
        score = homie_score(q, cand["title"])
        if score > best_score:
            best, best_q, best_score = cand, q, score
        if score >= 0.72:
            best, best_q, best_score = cand, q, score
            break
    if not best or best_score < 0.58:
        # Catalog miss: search HomieTV by name via web engines, trying each
        # strategy until a genuinely matching /movie/ page is found.
        base_title = clean_movie_title(title, keep_year=False) or title
        want_year = str(movie_year(title) or "")
        verified_urls = {
            "black gold": "https://www.homietv.com/movie/black-gold-m2ofy5vt",
        }
        verified_url = verified_urls.get(base_title.strip().lower())

        def _slug_score(u):
            slug = u.rsplit('/', 1)[-1].lower()
            slug = re.sub(r'-[a-z0-9]{6,}$', '', slug).replace('-', ' ')
            sc = homie_score(base_title, slug)
            if want_year and want_year in slug:
                sc += 0.05
            return sc

        if verified_url:
            urls = [verified_url]
        else:
            urls = []
            sq = f'site:www.homietv.com/movie "{base_title}" {want_year}'.strip()

            def _best_url(found):
                ranked = sorted(dict.fromkeys(found), key=_slug_score, reverse=True)
                if not ranked:
                    return "", 0.0
                return ranked[0], _slug_score(ranked[0])

            strategies = (
                # 1) Google / Bing (via Jina reader) — indexed HomieTV pages.
                lambda: (JINA_PREFIX + "https://www.google.com/search?q=" + quote_plus(sq),
                         JINA_PREFIX + "https://www.bing.com/search?q=" + quote_plus(sq),
                         "https://www.bing.com/search?q=" + quote_plus(sq)),
                # 2) DDG HTML search for site-specific movie page.
                lambda: (),
                # 3) HomieTV's own search page (JS-rendered; often generic).
                lambda: (JINA_PREFIX + "https://www.homietv.com/search?q=" + quote_plus(base_title),
                         "https://www.homietv.com/search?q=" + quote_plus(base_title)),
            )
            chosen = ""
            top_score = 0.0
            for index, make_urls in enumerate(strategies):
                found = []
                if index == 1:
                    try:
                        r = await asyncio.to_thread(
                            requests.post, "https://html.duckduckgo.com/html/",
                            data={"q": sq}, timeout=20,
                            headers={"User-Agent": "Mozilla/5.0"})
                        page = r.text if getattr(r, "status_code", 0) == 200 else ""
                    except Exception:
                        page = ""
                    for m in re.findall(r'uddg=([^&"]+)', page or ""):
                        u = unquote(m).rstrip(".,);\"'")
                        if "homietv.com/movie/" in u and u not in found:
                            found.append(u)
                    found.extend(_homie_urls_from_page(page))
                else:
                    for search_url in make_urls():
                        page = await asyncio.to_thread(_fetch_web_page, search_url)
                        found.extend(_homie_urls_from_page(page))
                chosen, top_score = _best_url(found)
                if chosen and top_score >= 0.62:
                    break
            # Reject wrong pages (prevents bad matches like Black Gold -> unrelated movie).
            if top_score < 0.62:
                return None
            urls = [chosen]
        urls = sorted(dict.fromkeys(urls), key=_slug_score, reverse=True)
        top_score = _slug_score(urls[0]) if urls else 0.0
        if top_score < 0.62:
            return None
        best = {"title": base_title, "url": urls[0], "image": "", "proxy_image": ""}
        best_q = base_title
        best_score = max(0.62, top_score)
    cached = _HOMIE_DETAILS.get(best["url"])
    if cached is not None and time.time() - cached["at"] < HOMIE_CACHE_SECONDS:
        return cached["data"]
    text = await asyncio.to_thread(fetch_page_text, best["url"])
    if not text:
        return None
    start = text.find("### Synopsis")
    end = text.find("### Download Links", start) if start >= 0 else -1
    block = text[start + len("### Synopsis"): end if (start >= 0 and end > start) else None] if start >= 0 else ""
    skip = (
        "file size", "quality", "format", "duration", "genre",
        "subtitle", "download links", "published time", "url source",
        "title:",
    )
    lines = []
    for raw in (block or "").splitlines():
        line = raw.strip()
        low = line.lower()
        if not line or line.startswith("![") or line.startswith("|"):
            continue
        if any(marker in low for marker in skip):
            continue
        if homie_score(best_q, line) >= 0.90:
            continue
        lines.append(line)
    synopsis = clean_synopsis("\n".join(lines), best_q)
    if len(synopsis) < 40:
        synopsis = ""
    if not synopsis and not best["image"]:
        return None
    data = {
        "title": best["title"],
        "url": best["url"],
        "image": best["image"],
        "proxy_image": best["proxy_image"],
        "synopsis": synopsis,
        "score": best_score,
    }
    _HOMIE_DETAILS[best["url"]] = {"at": time.time(), "data": data}
    return data


async def prefetch_homie(titles) -> None:
    """Warm the detail cache for several movies in parallel.

    Each detail page costs one slow HTTP fetch; doing them concurrently
    keeps a rescan of ~10 movies inside the 10-minute limit.
    """
    unique = [t for t in dict.fromkeys(titles) if t]
    if not unique:
        return
    if not await homietv_catalog():
        return
    sem = asyncio.Semaphore(5)

    async def one(title):
        async with sem:
            try:
                await homietv_movie(title)
            except Exception:
                pass

    await asyncio.gather(*(one(t) for t in unique))
    log("HomieTV prefetch: " + str(len(unique)) + " titles")


async def homietv_lookup(title: str) -> str:
    found = await homietv_movie(title)
    return found["synopsis"] if found else ""


def download_image(image_url: str, proxy_url: str = "") -> bytes:
    candidates = []
    if image_url:
        candidates.append(image_url)
        candidates.append("https://wsrv.nl/?url=" + quote(image_url, safe="") + "&w=1280")
    if proxy_url:
        candidates.append(proxy_url.replace("w=3840", "w=1280"))
    for candidate in candidates:
        try:
            res = requests.get(candidate, timeout=40, headers=HTTP_UA)
            ctype = str(res.headers.get("content-type", ""))
            if res.status_code == 200 and "image" in ctype and len(res.content) > 10000:
                return res.content
        except Exception:
            continue
    raise RuntimeError("image download failed")


def photo_upload(data: bytes):
    """Name the bytes so Telethon uploads a photo instead of an unknown file."""
    name = "poster.png" if data.startswith(b"\x89PNG\r\n\x1a\n") else "poster.jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as img:
                out = io.BytesIO()
                img.convert("RGB").save(out, "JPEG", quality=92)
                data = out.getvalue()
            name = "poster.jpg"
        except Exception:
            pass
    buf = io.BytesIO(data)
    buf.name = name
    return buf


# ---------------------------------------------------------------------------
# Web poster search (Google first, Bing image search as a working fallback)
# ---------------------------------------------------------------------------

_WEB_POSTER_CACHE = {}
_GOOGLE_OU_RE = re.compile(r'"ou":"(https?://[^"\\]+)"')
_BING_MEDIA_RE = re.compile(r"mediaurl=([^&\s\)\\]+)", re.I)
_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\((https?://[^)\s]+)\)", re.I)
_RAW_IMG_RE = re.compile(
    r"""https?://[^"'\\\s<>\)\,]+?\.(?:jpg|jpeg|png|webp)(?:\?[^"'\\\s<>\)\,]*)?""",
    re.I,
)
_SKIP_IMG_HOSTS = (
    "gstatic", "googleusercontent", "th.bing.com", "r.bing.com",
    "bing.com/th", "google.com", "svg", "icon", "logo",
)


def _clean_web_image_url(value: str) -> str:
    url = str(value or "").strip()
    url = (url.replace("\\u0026", "&").replace("\\u003d", "=")
              .replace("\\/", "/").replace("&amp;", "&"))
    return url.rstrip(".,);\"'")


def _web_image_urls(html: str):
    urls = []
    # Bing/Jina results carry the original image in mediaurl=
    for match in _BING_MEDIA_RE.findall(html or ""):
        urls.append(unquote(match))
    for match in _GOOGLE_OU_RE.findall(html or ""):
        urls.append(match)
    for match in _MD_IMG_RE.findall(html or ""):
        urls.append(match)
    for match in _RAW_IMG_RE.findall(html or ""):
        urls.append(match)
    out = []
    for raw in urls:
        url = _clean_web_image_url(raw)
        low = url.lower()
        if not low.startswith("http") or len(url) < 30:
            continue
        if any(host in low for host in _SKIP_IMG_HOSTS):
            continue
        if url not in out:
            out.append(url)
    return out[:14]


def _fetch_web_page(url: str) -> str:
    try:
        kwargs = {"timeout": 35}
        if not url.startswith(JINA_PREFIX):
            kwargs["headers"] = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/122 Safari/537.36"
            }
        res = requests.get(url, **kwargs)
        return res.text if res.status_code == 200 else ""
    except Exception:
        return ""


TRUSTED_POSTER_HOSTS = (
    "imdb.com", "m.media-amazon.com", "media-amazon.com",
    "letterboxd.com", "ltrbxd.com", "a.ltrbxd.com",
    "reddit.com", "i.redd.it", "preview.redd.it", "external-preview.redd.it",
    "themoviedb.org", "image.tmdb.org", "wikipedia.org", "upload.wikimedia.org",
)
BLOCKED_POSTER_HOSTS = ("gettyimages.", "solidbackgrounds.", "shutterstock.", "alamy.", "pinterest.", "facebook.", "fbcdn.")


def poster_relevant(image_url: str, title: str) -> bool:
    """Reject generic web images; keep only trusted movie poster sources."""
    low = str(image_url or "").lower()
    if any(host in low for host in BLOCKED_POSTER_HOSTS):
        return False
    return any(host in low for host in TRUSTED_POSTER_HOSTS)


def valid_poster_bytes(data: bytes) -> bool:
    """Reject tiny/landscape junk; movie posters are portrait and reasonably large."""
    if not data or len(data) < 10000:
        return False
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
        return w >= 180 and h >= 300 and h >= w * 1.15
    except Exception:
        return True


def _imdb_poster_candidates(title: str, year: str = ""):
    base = clean_movie_title(title, keep_year=False) or title
    use_year = str(year or "").strip()
    url = "https://v3.sg.media-imdb.com/suggestion/s/" + quote_plus(base.lower()) + ".json"
    try:
        res = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if res.status_code != 200:
            return []
    except Exception:
        return []
    try:
        rows = (res.json() or {}).get("d") or []
    except Exception:
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("l") or "")
        row_year = str(row.get("y") or "")
        img = ((row.get("i") or {}).get("imageUrl") or "")
        if not img:
            continue
        score = difflib.SequenceMatcher(None, match_key(base), match_key(name)).ratio()
        if score < 0.62:
            continue
        if use_year and row_year == use_year:
            score += 0.15
        elif use_year and row_year and row_year != use_year:
            continue
        out.append((score, img))
    out.sort(key=lambda x: x[0], reverse=True)
    return [u for _, u in out[:4] if isinstance(u, str) and u.startswith("http")]


def _letterboxd_poster_candidates(title: str, year: str = ""):
    base = clean_movie_title(title, keep_year=False) or title
    query = (base + (" " + str(year).strip() if year else "")).strip()
    try:
        res = requests.get("https://letterboxd.com/search/" + quote_plus(query) + "/",
                           timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if res.status_code != 200:
            return []
        html = res.text or ""
    except Exception:
        return []
    film_urls = []
    for u in re.findall(r'href="(/film/[^"/]+/)"', html):
        full = "https://letterboxd.com" + u
        if full not in film_urls:
            film_urls.append(full)
    out = []
    for film_url in film_urls[:4]:
        try:
            page = requests.get(film_url, timeout=20, headers={"User-Agent": "Mozilla/5.0"}).text
        except Exception:
            continue
        m = re.search(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', page or "", re.I)
        if not m:
            m = re.search(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', page or "", re.I)
        if m:
            img = _clean_web_image_url(m.group(1))
            if img.startswith("http"):
                out.append(img)
    return out


def _reddit_poster_candidates(title: str, year: str = ""):
    base = clean_movie_title(title, keep_year=False) or title
    q = (base + (" " + str(year).strip() if year else "") + " movie poster").strip()
    url = "https://www.reddit.com/search.json?q=" + quote_plus(q) + "&limit=10&sort=relevance&t=all"
    try:
        res = requests.get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if res.status_code != 200:
            return []
        data = res.json() or {}
    except Exception:
        return []
    out = []
    for child in ((data.get("data") or {}).get("children") or []):
        row = (child or {}).get("data") or {}
        for key in ("url_overridden_by_dest", "url"):
            img = str(row.get(key) or "")
            if img.lower().startswith("http") and any(img.lower().split("?")[0].endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".webp")):
                if "i.redd.it" in img.lower() or "preview.redd.it" in img.lower():
                    out.append(img)
        preview = (((row.get("preview") or {}).get("images") or [{}])[0].get("source") or {}).get("url")
        if preview:
            out.append(_clean_web_image_url(preview))
    dedup = []
    for u in out:
        if u and u not in dedup:
            dedup.append(u)
    return dedup[:6]


async def web_poster_search(title: str, year: str = ""):
    """Find a movie poster from IMDb/Letterboxd/Reddit, then TMDB fallback elsewhere."""
    if not WEB_POSTER_SEARCH or not title:
        return None
    key = (str(year or ""), match_key(title))
    cached = _WEB_POSTER_CACHE.get(key)
    if cached is not None and time.time() - cached["at"] < WEB_POSTER_CACHE_SECONDS:
        return cached["data"]

    base, found_year = title_and_year(title)
    use_year = str(year or found_year or "").strip()
    simple = clean_movie_title(title, keep_year=False) or base
    data = None

    # 1) Direct trusted sources (IMDB / Letterboxd / Reddit) — no random Google images.
    for source_name, getter in (
        ("imdb", _imdb_poster_candidates),
        ("letterboxd", _letterboxd_poster_candidates),
        ("reddit", _reddit_poster_candidates),
    ):
        try:
            candidates = await asyncio.to_thread(getter, simple, use_year)
        except Exception:
            candidates = []
        for image_url in candidates:
            try:
                image_data = await asyncio.to_thread(download_image, image_url)
            except Exception:
                continue
            if not poster_relevant(image_url, simple):
                continue
            if not valid_poster_bytes(image_data):
                continue
            data = {"url": image_url, "data": image_data, "source": source_name}
            break
        if data:
            break

    _WEB_POSTER_CACHE[key] = {"at": time.time(), "data": data}
    return data


async def tmdb_lookup(title: str) -> str:
    if not TMDB_API_KEY or not title:
        return ""
    variants = []
    no_year = re.sub(
        r"\s*\(\s*(?:19|20)\d{2}\s*\)\s*$|\s+(?:19|20)\d{2}\s*$", "", title
    ).strip()
    for value in (title, no_year, re.sub(r"[^\x00-\x7F]+", " ", no_year)):
        value = " ".join((value or "").split())
        if value and value not in variants:
            variants.append(value)
    bearer = TMDB_API_KEY.startswith("eyJ")
    url = "https://api.themoviedb.org/3/search/movie"
    try:
        for query in variants:
            params = {"query": query}
            headers = {}
            if bearer:
                headers["Authorization"] = "Bearer " + TMDB_API_KEY
            else:
                params["api_key"] = TMDB_API_KEY
            res = await asyncio.to_thread(
                requests.get, url, params=params, timeout=20, headers=headers
            )
            if res.status_code != 200:
                continue
            results = (res.json() or {}).get("results") or []
            if not results:
                continue
            overview = str(results[0].get("overview") or "").strip()
            mid = results[0].get("id")
            if len(overview) < 40 and mid:
                detail = "https://api.themoviedb.org/3/movie/%s" % mid
                dparams = {} if bearer else {"api_key": TMDB_API_KEY}
                dres = await asyncio.to_thread(
                    requests.get, detail, params=dparams, timeout=20, headers=headers
                )
                if dres.status_code == 200:
                    overview = str((dres.json() or {}).get("overview") or "")
            if len(overview) >= 40:
                return clean_synopsis(overview, title)
    except Exception as exc:
        log("TMDB lookup skipped: " + safe_err(exc))
    return ""


_TMDB_MOVIE_CACHE = {}


def title_and_year(text: str):
    """Split 'Movie Name (2021)' into ('Movie Name', '2021')."""
    value = " ".join((text or "").split())
    found = re.search(r"\(?\b((?:19|20)\d{2})\b\)?", value)
    year = found.group(1) if found else ""
    base = re.sub(
        r"\s*\(\s*(?:19|20)\d{2}\s*\)\s*$|\s+(?:19|20)\d{2}\s*$", "", value
    ).strip()
    return (base or value), year


async def tmdb_movie(title: str):
    """Return a TMDB poster/synopsis for a title, or None."""
    if not TMDB_API_KEY or not title:
        return None
    base, year = title_and_year(title)
    cache_key = (year, match_key(title))
    cached = _TMDB_MOVIE_CACHE.get(cache_key)
    if cached is not None and time.time() - cached["at"] < HOMIE_CACHE_SECONDS:
        return cached["data"]
    variants = []
    for value in (base, re.sub(r"[^\x00-\x7F]+", " ", base)):
        value = " ".join((value or "").split())
        if value and value not in variants:
            variants.append(value)
    bearer = TMDB_API_KEY.startswith("eyJ")
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = "Bearer " + TMDB_API_KEY
    best = None
    try:
        for query in variants:
            for attempt_year in ((year, "") if year else ("",)):
                params = {"query": query, "include_adult": "false"}
                if attempt_year:
                    params["year"] = attempt_year
                if not bearer:
                    params["api_key"] = TMDB_API_KEY
                res = await asyncio.to_thread(
                    requests.get,
                    "https://api.themoviedb.org/3/search/movie",
                    params=params, timeout=20, headers=headers,
                )
                if res.status_code != 200:
                    continue
                for row in (res.json() or {}).get("results") or []:
                    if not row.get("poster_path"):
                        continue
                    row_title = str(row.get("title") or "")
                    row_original = str(row.get("original_title") or "")
                    score = max(
                        difflib.SequenceMatcher(
                            None, match_key(base), match_key(row_title)
                        ).ratio(),
                        difflib.SequenceMatcher(
                            None, match_key(base), match_key(row_original)
                        ).ratio(),
                    )
                    row_year = str(row.get("release_date") or "")[:4]
                    if year:
                        if row_year == year:
                            score += 0.2
                        elif row_year:
                            score -= 0.2
                    if best is None or score > best[0]:
                        best = (score, row)
                if best and best[0] >= 0.62:
                    break
            if best and best[0] >= 0.62:
                break
        if not best or best[0] < 0.62:
            return None
        row = best[1]
        overview = str(row.get("overview") or "").strip()
        movie_id = row.get("id")
        if len(overview) < 40 and movie_id:
            detail = "https://api.themoviedb.org/3/movie/" + str(movie_id)
            dparams = {"language": "en-US"} if bearer else {"api_key": TMDB_API_KEY}
            dres = await asyncio.to_thread(
                requests.get, detail, params=dparams, timeout=20, headers=headers
            )
            if dres.status_code == 200:
                overview = str((dres.json() or {}).get("overview") or "")
        data = {
            "title": str(row.get("title") or base),
            "image": "https://image.tmdb.org/t/p/w780" + str(row["poster_path"]),
            "synopsis": clean_synopsis(overview, title),
            "year": row_year,
        }
    except Exception as exc:
        log("TMDB poster lookup skipped: " + safe_err(exc))
        return None
    _TMDB_MOVIE_CACHE[cache_key] = {"at": time.time(), "data": data}
    return data


def _groq_translate(text: str) -> str:
    """Translate an English synopsis to Burmese with Groq (blocking)."""
    if not GROQ_API_KEY:
        return ""
    payload = {
        "model": GROQ_MODEL,
        "messages": [
            {"role": "system", "content":
                "You are a professional Burmese translator for movie "
                "captions. Translate the English movie synopsis into "
                "clear, natural Burmese. Keep character names in Burmese "
                "transliteration. Output ONLY the Burmese translation, "
                "no English, no notes, no quotes."},
            {"role": "user", "content": text[:4000]},
        ],
        "temperature": 0.3,
        "max_tokens": 900,
    }
    headers = {
        "Authorization": "Bearer " + GROQ_API_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    last_exc = None
    for attempt in range(2):
        try:
            res = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers, json=payload, timeout=90)
            if res.status_code == 429 and attempt == 0:
                wait = 0
                try:
                    wait = int(res.headers.get("Retry-After") or 0)
                except Exception:
                    wait = 0
                time.sleep(min(wait or 15, 60))
                continue
            res.raise_for_status()
            data = res.json() or {}
            choices = data.get("choices") or [{}]
            message = choices[0].get("message") or {}
            return str(message.get("content") or "").strip()
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(3)
    if last_exc:
        raise last_exc
    return ""


async def translate_synopsis(text: str) -> str:
    """Return a Burmese synopsis; translate English input, pass Burmese through."""
    text = (text or "").strip()
    if not text:
        return ""
    if BURMESE_RE.search(text):
        return text
    if not GROQ_API_KEY:
        return text
    try:
        out = await asyncio.to_thread(_groq_translate, text)
    except Exception as exc:
        log("synopsis translate failed: " + safe_err(exc))
        return text
    out = re.sub(r"^(translation|burmese)\s*:\s*", "", out, flags=re.I)
    out = out.strip().strip('"').strip("“”").strip()
    if len(out) >= 20 and BURMESE_RE.search(out):
        log("ဇာတ်ညွှန်း မြန်မာလို ဘာသာပြန်ပြီး")
        return out
    log("ဇာတ်ညွှန်း ဘာသာပြန် မရ — မူရင်းအတိုင်း")
    return text


def _imdb_title_row(title: str, year: str = ""):
    """Return the best matching IMDb suggestion row (title, id, year)."""
    base = clean_movie_title(title, keep_year=False) or title
    if not base or has_burmese(base):
        return None
    url = "https://v3.sg.media-imdb.com/suggestion/s/" + quote_plus(base.lower()) + ".json"
    try:
        res = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
        if res.status_code != 200:
            return None
        rows = (res.json() or {}).get("d") or []
    except Exception:
        return None
    best = None
    for row in rows:
        if not isinstance(row, dict) or not str(row.get("id") or "").startswith("tt"):
            continue
        name = str(row.get("l") or "")
        row_year = str(row.get("y") or "")
        score = difflib.SequenceMatcher(None, match_key(base), match_key(name)).ratio()
        if score < 0.68:
            continue
        if year and row_year and row_year != year:
            continue
        if best is None or score > best[0]:
            best = (score, name, str(row["id"]), row_year)
    return best


def _web_synopsis(title: str) -> str:
    """Find an English movie plot from IMDb/Wikipedia/Bing when HomieTV+TMDB miss."""
    base, year = title_and_year(title)
    base = clean_movie_title(base, keep_year=False) or base
    if not base or has_burmese(base):
        return ""
    imdb = _imdb_title_row(base, year)
    if imdb and imdb[1]:
        base = imdb[1]
    want_key = match_key(base)

    # 1) Wikipedia REST summary (clean, factual plot summary).
    for page_title in (base, base + " (film)"):
        url = "https://en.wikipedia.org/api/rest_v1/page/summary/" + quote_plus(page_title.replace(" ", "_"))
        text = fetch_page_text(url)
        idx = (text or "").find("{")
        if idx < 0:
            continue
        try:
            data = json.loads(text[idx:])
        except Exception:
            continue
        extract = str(data.get("extract") or "").strip()
        canonical = str(data.get("title") or "")
        if len(extract) < 60:
            continue
        if difflib.SequenceMatcher(None, want_key, match_key(canonical)).ratio() < 0.62:
            continue
        if year and year not in extract:
            continue
        return clean_synopsis(extract, title)

    # 2) Bing web search (via Jina reader) for a plot/synopsis snippet.
    sq = f'"{base}" {year} movie plot synopsis'.strip()
    page = fetch_page_text(JINA_PREFIX + "https://www.bing.com/search?q=" + quote_plus(sq))
    bad = ("reviews", "ratings", "trailers", "stay updated", "watch ", "join ", "tickets")
    for line in (page or "").splitlines():
        line = re.sub(r"^[\s*\-\d.]+", "", line).strip()
        if len(line) < 80 or line.startswith(("Title:", "URL Source:", "Markdown Content:", "#", "[")):
            continue
        low = line.lower()
        if any(m in low for m in bad):
            continue
        if difflib.SequenceMatcher(None, want_key, match_key(line[:120])).ratio() < 0.30:
            continue
        if year and year not in line:
            continue
        return clean_synopsis(line, title)
    return ""


async def resolve_synopsis(client, title: str, source_synopsis: str,
                           prefer_tmdb_syn: bool = False,
                           source_caption: str = "", source_display: str = ""):
    """Source → အညွှန်းဖတ်ရန် → Leo review → HomieTV → TMDB → web; Burmese."""
    syn = clean_synopsis(source_synopsis, title)

    # 1) The source post may point to the full synopsis ("အညွှန်းဖတ်ရန်👇").
    if source_caption:
        linked = await fetch_linked_synopsis(
            client, source_caption, source_display or title
        )
        if len(linked) >= SYNOPSIS_MIN_CHARS:
            log("ဇာတ်ညွှန်း အညွှန်းဖတ်ရန် လင့်ကနေ ရပါတယ်")
            return linked, "synopsis-link"

    # 2) Source post already carries its own synopsis — no external lookup.
    if len(syn) >= SYNOPSIS_MIN_CHARS and (has_burmese(syn) or len(syn) >= 120):
        log("ဇာတ်ညွှန်း source post ထဲမှာပဲ ရှိပါတယ် — အပြင်မှာ မရှာတော့ဘူး")
        return syn, "source"

    # 3) Synopsis-only Telegram channels (e.g. @Leo_Movie_Review_Channel).
    for channel in SYNOPSIS_CHANNELS:
        found = await channel_synopsis_lookup(client, title, channel)
        if len(found) >= SYNOPSIS_MIN_CHARS:
            log("ဇာတ်ညွှန်း " + channel + " ကနေ ရပါတယ်")
            return found, "telegram:" + channel

    log("ဇာတ်ညွှန်း HomieTV မှာ ရှာပါမယ်")
    try:
        found = await homietv_lookup(title)
    except Exception as exc:
        log("HomieTV lookup error: " + safe_err(exc))
        found = ""
    if len(found) >= 40:
        return await translate_synopsis(found), "homietv"

    log("HomieTV မှာ မရ — TMDB ကနေ ဆက်ရှာပါမယ်")
    try:
        found = await tmdb_lookup(title)
    except Exception as exc:
        log("TMDB lookup error: " + safe_err(exc))
        found = ""
    if len(found) >= 40:
        return await translate_synopsis(found), "tmdb"

    log("TMDB မှာလည်း မရ — IMDb/Google ကနေ ဆက်ရှာပါမယ်")
    try:
        found = await asyncio.to_thread(_web_synopsis, title)
    except Exception as exc:
        log("web synopsis lookup error: " + safe_err(exc))
        found = ""
    if len(found) >= 40:
        return await translate_synopsis(found), "web"

    if len(syn) >= 40:
        log("IMDb/Google မှာလည်း မရ — မူရင်း caption ကနေ ယူပါမယ်")
        return await translate_synopsis(syn), "source"
    return "", "none"



# ---------------------------------------------------------------------------
# Publish through @UwinzawnyuntBot
# ---------------------------------------------------------------------------

async def wait_confirm(client, bot, before: int):
    """Wait for the bot's 'ဖန်တီးပြီးပါပြီ' DM. Returns (ok, link, reply)."""
    deadline = asyncio.get_running_loop().time() + max(0.0, CONFIRM_TIMEOUT)
    link = ""
    while True:
        try:
            got = await client.get_messages(bot, min_id=before, limit=40)
        except Exception as exc:
            log("bot အကြောင်းပြန် စစ်လို့မရပါ: " + safe_err(exc))
            return False, link, "reply read failed"
        for msg in got or []:
            if not msg or getattr(msg, "out", False) or msg.id <= before:
                continue
            text = getattr(msg, "message", "") or ""
            found = DEEP_LINK_RE.search(text)
            if found:
                link = found.group(0)
            if "ဖန်တီးပြီးပါပြီ" in text:
                return True, link, text.replace("\n", " ")[:160]
            if "မအောင်မြင်" in text or "ချန်နယ်ထဲ မတင်နိုင်" in text:
                return False, link, text.replace("\n", " ")[:160]
        if asyncio.get_running_loop().time() >= deadline:
            return False, link, "confirm timeout"
        await asyncio.sleep(5)


async def record_saved(client, item, published_link: str, when: datetime) -> None:
    lines = [
        "📌 KOWIN Movie Watcher",
        "အချိန်: " + when.strftime("%Y-%m-%d %H:%M:%S MMT"),
        "ဇာတ်ကား: " + item["title"][:160],
        "စောင့်ကြည့်ချန်နယ်: " + item["label"],
        "ရင်းမြစ်လင့်: " + item["watch_link"],
        "ဇာတ်ကားလင့်: " + item["post_link"],
        "ချန်နယ်လင့်: " + (published_link or "bot က လင့်မပြန်သေးဘူး"),
        "Bot: @" + str(TARGET_BOT).lstrip("@") + " (/newpost flow)",
    ]
    try:
        await client.send_message(SAVED_CHAT, "\n".join(lines))
        log("Saved Messages မှာ မှတ်ပြီး")
    except Exception as exc:
        log("Saved Messages မရေးနိုင်ပါ: " + safe_err(exc))


async def publish_item(client, bot, item):
    """Returns (ok, published_link, reply). Uses the proven movie-reposter order."""
    try:
        latest = await client.get_messages(bot, limit=1)
        before = latest[0].id if latest else 0

        synopsis, source = await resolve_synopsis(
            client, item["title"], item.get("synopsis", ""),
            prefer_tmdb_syn=bool(item.get("prefer_tmdb")),
            source_caption=item.get("source_caption", ""),
            source_display=item.get("source_display", ""),
        )
        caption = clean_movie_title(item.get("title", ""), keep_year=True) or item["title"]
        movie_year_value = str(item.get("movie_year") or "").strip()
        if movie_year_value and not re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", caption):
            caption = caption + " [" + movie_year_value + "]"
        if synopsis:
            caption = caption + "\n" + synopsis[:1500]
            log("ဇာတ်ညွှန်း ရပါတယ်: " + source)

        poster_entity = item.get("poster_entity", item["post_entity"])
        await retry(lambda: client.send_message(bot, "/cancel"))
        await asyncio.sleep(1.5)
        await retry(lambda: client.send_message(bot, "/newpost"))
        await asyncio.sleep(2)
        if item.get("poster_url"):
            poster_data = item.get("poster_data")
            if not poster_data:
                try:
                    poster_data = await asyncio.to_thread(
                        download_image, item["poster_url"], item.get("poster_proxy", "")
                    )
                except Exception as exc:
                    poster_data = None
                    log("poster download failed: " + safe_err(exc))
            if poster_data and valid_poster_bytes(poster_data):
                await retry(
                    lambda data=poster_data: client.send_file(
                        bot, photo_upload(data), allow_cache=False
                    )
                )
            elif item.get("poster_id"):
                await retry(
                    lambda: client.forward_messages(bot, [item["poster_id"]],
                                                    from_peer=poster_entity)
                )
            else:
                return False, "", "no valid poster image"
        else:
            if not item.get("poster_id"):
                return False, "", "no poster photo"
            await retry(
                lambda: client.forward_messages(bot, [item["poster_id"]],
                                                from_peer=poster_entity)
            )
        await asyncio.sleep(1.3)
        await retry(lambda: client.send_message(bot, caption[:4000]))
        await asyncio.sleep(1)
        await retry(lambda: client.send_message(bot, "a"))
        await asyncio.sleep(1.8)
        for vid in item["video_ids"]:
            await retry(
                lambda v=vid: client.forward_messages(bot, [v],
                                                      from_peer=item["post_entity"])
            )
            await asyncio.sleep(1.3)
        await retry(lambda: client.send_message(bot, "a"))
        ok, link, reply = await wait_confirm(client, bot, before)
        return ok, link, reply
    except Exception as exc:
        log("bot flow failed: " + safe_err(exc))
        return False, "", safe_err(exc)


# ---------------------------------------------------------------------------
# Main scan
# ---------------------------------------------------------------------------

async def scan_once(client, state: State, dry_run: bool) -> None:
    refresh_watch_sources()
    bot = await client.get_entity(TARGET_BOT)
    log("target bot: @" + str(getattr(bot, "username", TARGET_BOT)))

    try:
        target_entity = await client.get_entity(TARGET_CHANNEL)
        log("duplicate check (read-only): @" + str(TARGET_CHANNEL).lstrip("@"))
    except Exception as exc:
        log("target channel စစ်လို့မရပါ — မတင်တော့ဘူး: " + safe_err(exc))
        return

    saved_titles = await saved_movie_titles(client)
    target_index = await load_index(client, TARGET_CHANNEL, TARGET_SCAN_LIMIT)
    dm_index = await load_confirmed_dm_index(client, bot, DM_SCAN_LIMIT)

    for raw in SOURCES:
        label = raw
        try:
            source = await open_peer(client, raw)
        except Exception as exc:
            log(f"{label}: source ဖွင့်လို့မရပါ — " + safe_err(exc))
            continue

        title = getattr(source, "title", label)
        key = str(getattr(source, "id", raw))
        backfill = is_backfill_source(label, source) and not state.backfill_done(key)

        if backfill:
            backfill_budget = [BACKFILL_PER_RUN]
            last_id = state.backfill_id(key)
            log(f"== {title}: BACKFILL oldest-first id > {last_id} "
                f"(quota {backfill_budget[0]})")
        else:
            last_id = state.last_id(key)
            if SCAN_AFTER:
                # Date filter is authoritative — rescan the window even if a
                # previous run advanced last_id past a failed/partial post.
                last_id = 0
            log(f"== {title}: scan id > {last_id} (after {SCAN_AFTER.date()})")

        stats = {}
        groups = await group_messages(client, source, last_id,
                                      backfill=backfill, stats=stats)
        if not groups:
            log("   အသစ်မရှိပါ")
            if backfill and not dry_run:
                reached_end = stats.get("raw", 0) < stats.get("limit", 1)
                if reached_end:
                    state.mark_backfill_done(key)
                    state.set_last_id(key, state.backfill_id(key))
                    log(f"   BACKFILL_DONE {title}: အားလုံး ကုန်ပါပြီ")
                    state.save()
            continue

        def advance(gid):
            """Move the right cursor: backfill cursor or normal scan cursor."""
            if backfill:
                state.set_backfill_id(key, gid)
            else:
                state.set_last_id(key, gid)

        if needs_homie(label):
            # Warm HomieTV in parallel for the movies that survive the cheap
            # duplicate check, so the per-movie detail fetch is not paid
            # one-by-one in the loop below.
            warm = []
            for group in groups:
                cap = next(
                    (m.message for m in group if getattr(m, "message", "")), ""
                )
                display = caption_title(cap).strip()
                wk = match_key(display)
                if not wk:
                    continue
                if (
                    state.seen(wk)
                    or wk in saved_titles
                    or wk in target_index[0]
                    or wk in dm_index[0]
                ):
                    continue
                warm.append(display)
            if warm:
                await prefetch_homie(warm[:15])

        stalled = False
        for group in groups:
            gid = max(m.id for m in group)
            quick_cap = next(
                (m.message for m in group if getattr(m, "message", "")), ""
            )
            quick_key = match_key(caption_title(quick_cap))
            force_this_quick = WATCH_FORCE or (gid in WATCH_FORCE_IDS)
            if quick_key and (not force_this_quick) and (
                state.seen(quick_key)
                or quick_key in saved_titles
                or quick_key in target_index[0]
                or quick_key in dm_index[0]
            ):
                log(f"   SKIP {gid}: ပြီးသား (quick)")
                if not dry_run:
                    advance(gid)
                continue

            item, reason = await build_item(client, label, source, group)
            keys = set()
            title_keys = []
            if item:
                title_keys = item_title_keys(item)
                keys.update(title_keys)
                keys.update(item["sigs"])

            if not item:
                log(f"   SKIP {gid}: {reason}")
                permanent = any(
                    token in reason
                    for token in ("series", "forwarding disabled", "no title", "ကြော်ငြာ")
                )
                if not dry_run and permanent:
                    advance(gid)
                    skipped_cap = next(
                        (m.message for m in group if getattr(m, "message", "")), ""
                    )
                    state.mark([match_key(caption_title(skipped_cap))])
                elif not dry_run:
                    stalled = True
                continue

            force_this = WATCH_FORCE or (gid in WATCH_FORCE_IDS)
            if force_this:
                log(f"   FORCE REDO {gid}")
            if (not force_this) and (any(state.seen(k) for k in title_keys) or any(state.seen(s) for s in item["sigs"])):
                log(f"   SKIP {gid}: local state မှာ ပြီးပြီး")
                if not dry_run:
                    advance(gid)
                    state.mark(keys)
                continue

            if (not force_this) and any(k in saved_titles for k in title_keys):
                log(f"   SKIP {gid}: Saved Messages မှာ ပို့ပြီးသား")
                if not dry_run:
                    advance(gid)
                    state.mark(keys)
                continue

            if (not force_this) and any(in_index(target_index, k, item["sigs"]) for k in title_keys):
                log(f"   SKIP {gid}: ချန်နယ်မှာ တင်ထားပီးသား")
                if not dry_run:
                    advance(gid)
                    state.mark(keys)
                continue
            if (not force_this) and any(in_index(dm_index, k, item["sigs"]) for k in title_keys):
                log(f"   SKIP {gid}: bot DM မှာ ပို့ပြီးသား")
                if not dry_run:
                    advance(gid)
                    state.mark(keys)
                continue

            if item.get("need_poster") and not (
                item.get("self_contained") and item.get("poster_id")
            ):
                lookup_title = item.get("homie_title") or item["title"]
                lookup_title = clean_movie_title(lookup_title, keep_year=True) or lookup_title
                poster_set = False
                # 1) HomieTV poster first (movie page poster), when found.
                homie = await homietv_movie(lookup_title)
                tmdb = None
                if homie:
                    homie_title = clean_movie_title(homie.get("title",""), keep_year=True) or homie_display_title(homie.get("title",""))
                    if (item.get("need_homie") or has_burmese(item["title"])) and is_english_title(homie_title):
                        item["title"] = homie_title
                        log("   English title: " + homie_title[:60])
                    # HomieTV images are never used (copyright complaint).
                    # Only its synopsis is consulted.
                    if homie.get("synopsis"):
                        item["synopsis"] = homie["synopsis"]
                        log("   HomieTV synopsis: " + homie["title"][:60])
                # 2) Web image search by movie title + year (Google/Bing fallback).
                if not poster_set:
                    web_poster = await web_poster_search(
                        clean_movie_title(lookup_title, keep_year=True) or lookup_title,
                        str(item.get("movie_year") or "")
                    )
                    if web_poster and web_poster.get("data"):
                        item["poster_url"] = web_poster["url"]
                        item["poster_data"] = web_poster["data"]
                        item["poster_proxy"] = ""
                        poster_set = True
                        log("   Web poster: " + web_poster["url"][:90])
                # TMDB is still used for English title/year/synopsis, never for poster.
                tmdb_title = lookup_title
                if item.get("movie_year"):
                    tmdb_title = lookup_title + " (" + str(item["movie_year"]) + ")"
                tmdb = await tmdb_movie(tmdb_title)
                if tmdb:
                    if not item.get("movie_year") and tmdb.get("year"):
                        item["movie_year"] = str(tmdb["year"])
                    if not item.get("synopsis") and tmdb.get("synopsis"):
                        item["synopsis"] = tmdb["synopsis"]
                    log("   TMDB metadata: " + tmdb["title"][:60])
                    if not poster_set and tmdb.get("image"):
                        try:
                            tmdb_data = await asyncio.to_thread(
                                download_image, tmdb["image"]
                            )
                        except Exception as exc:
                            tmdb_data = None
                            log("TMDB poster download failed: " + safe_err(exc))
                        if tmdb_data and len(tmdb_data) > 10000:
                            item["poster_url"] = tmdb["image"]
                            item["poster_data"] = tmdb_data
                            item["poster_proxy"] = ""
                            poster_set = True
                            log("   TMDB poster fallback: " + tmdb["title"][:60])
                if (has_burmese(item["title"]) and tmdb
                        and is_english_title(tmdb.get("title", ""))):
                    item["title"] = tmdb["title"]
                    log("   English title: " + tmdb["title"][:60])
                # Clean noisy release filename from caption title.
                cleaned_title = clean_movie_title(item.get("title", ""), keep_year=True)
                if cleaned_title and (not is_english_title(item.get("title", "")) or len(cleaned_title) <= len(str(item.get("title", "")))):
                    # keep TMDB/Homie english title when it's already clean
                    if has_burmese(item.get("title", "")) or RELEASE_TAG_RE.search(item.get("title", "")) or len(str(item.get("title", ""))) > len(cleaned_title) + 8:
                        item["title"] = cleaned_title
                # 3) Last resort: a clear photo already in the source post.
                # Prefer a Homie/web poster over the channel's own photo.
                if not poster_set:
                    if item.get("prefer_tmdb"):
                        log(f"   SKIP {gid}: poster မတွေ့ — source ပုံကို မသုံးဘူး")
                        if not dry_run:
                            advance(gid)
                        continue
                    if item.get("poster_id"):
                        log("   Web/Homie poster မရ — source ဓာတ်ပုံကို ပိုစတာအဖြစ် သုံးမယ်")
                    else:
                        log(f"   SKIP {gid}: ပိုစတာမရှိ — Bot ဆီ မပို့ဘူး")
                        if not dry_run:
                            advance(gid)
                        continue

            final_key = match_key(item["title"])
            if final_key:
                if final_key not in title_keys:
                    title_keys.append(final_key)
                    keys.add(final_key)
                force_final = WATCH_FORCE or (gid in WATCH_FORCE_IDS)
                if (not force_final) and (
                    any(state.seen(k) for k in title_keys)
                    or any(k in saved_titles for k in title_keys)
                    or any(in_index(target_index, k, item["sigs"]) for k in title_keys)
                    or any(in_index(dm_index, k, item["sigs"]) for k in title_keys)
                ):
                    log(f"   SKIP {gid}: ချန်နယ်/DM မှာ တင်ပြီးသား (title match)")
                    if not dry_run:
                        advance(gid)
                        state.mark(keys)
                    continue
                item["title_key"] = final_key

            log(f"   FOUND {gid}: {item['title_key'][:60]} | videos={len(item['video_ids'])}")
            if dry_run:
                log("   DRY-RUN — ဘာမှ မပို့ပါ")
                if backfill:
                    backfill_budget[0] -= 1
                    if backfill_budget[0] <= 0:
                        log("   dry-run quota ပြည့်ပြီ — ရပ်မယ်")
                        break
                continue

            force_last = WATCH_FORCE or (gid in WATCH_FORCE_IDS)
            if (not force_last) and await channel_has(client, target_entity, title_keys, item["sigs"]):
                log(f"   SKIP {gid}: ချန်နယ်မှာ ခုလေးတင် တင်ထားတာ တွေ့တယ်")
                advance(gid)
                state.mark(keys)
                state.save()
                continue

            ok, published, reply = await publish_item(client, bot, item)
            if ok:
                await record_saved(client, item, published, datetime.now(MMT))
                advance(gid)
                state.mark(keys)
                state.save()
                saved_titles.add(item["title_key"])
                log(f"   SENT {gid} | link=" + (published or reply[:80]))
                if backfill:
                    backfill_budget[0] -= 1
                    if backfill_budget[0] <= 0:
                        log("   backfill quota ပြည့်ပြီ — နောက်တစ်ခေါက်ကျမယ်")
                        break
            else:
                stalled = True
                log(f"   NOT SENT {gid} — last_id ကို မရွှေ့ဘူး၊ နောက်တစ်ခေါက် ပြန်လုပ်မယ်")

        if backfill and not dry_run and backfill_budget[0] > 0 and not stalled:
            # Every group this batch was consumed. A short read means we
            # reached the oldest end of the channel, so backfill is done.
            if stats.get("raw", 0) < stats.get("limit", 1):
                try:
                    latest = await client.get_messages(source, limit=1)
                    newest = max((int(getattr(m, "id", 0)) for m in latest), default=0)
                    if newest > state.backfill_id(key):
                        state.set_backfill_id(key, newest)
                except Exception:
                    pass
                state.mark_backfill_done(key)
                state.set_last_id(key, state.backfill_id(key))
                log(f"   BACKFILL_DONE {title}: အားလုံး ကုန်ပါပြီ")

        if not dry_run:
            state.save()

    log(" scan finished")


def seconds_to_next_slot(now=None):
    now = now or datetime.now(MMT)
    slots = [now.replace(hour=h, minute=0, second=0, microsecond=0) for h in RUN_HOURS]
    future = [s for s in slots if s > now]
    nxt = min(future) if future else slots[0] + timedelta(days=1)
    return max(0, (nxt - now).total_seconds()), nxt


def load_db_session() -> str:
    """Prefer the session created on Render and stored in MongoDB."""
    uri = os.environ.get("MONGODB_URI", "").strip()
    if not uri:
        return ""
    try:
        from pymongo import MongoClient

        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        try:
            db = client.get_default_database()
        except Exception:
            db = None
        db = db or client["movie_filter"]
        doc = db["watch_session"].find_one({"_id": "main"})
        return str((doc or {}).get("session", "") or "").strip()
    except Exception:
        return ""


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--now", action="store_true", help="run one scan immediately")
    ap.add_argument("--dry-run", action="store_true", help="decide only, send nothing")
    args = ap.parse_args()

    api_id = os.environ.get("WATCH_API_ID") or os.environ.get("TG_API_ID")
    api_hash = os.environ.get("WATCH_API_HASH") or os.environ.get("TG_API_HASH")
    session = load_db_session()
    if not session:
        session = os.environ.get("WATCH_SESSION") or os.environ.get("TG_SESSION", "")
    if not session:
        session_file = os.environ.get("TG_SESSION_FILE", os.path.join(HERE, "session.txt"))
        try:
            with open(session_file, "r", encoding="utf-8") as fh:
                session = fh.read().strip()
        except Exception:
            pass
    try:
        api_id = int(api_id or 0)
    except (TypeError, ValueError):
        api_id = 0
    if not (api_id and api_hash and session):
        raise SystemExit("WATCH_API_ID / WATCH_API_HASH / WATCH_SESSION မပါပါ (values မပြပါဘူး)")

    client = TelegramClient(StringSession(session), api_id, api_hash)
    state = State(STATE_FILE)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise SystemExit("Session က authorize မဖြစ်တော့ဘူး။ အသစ်ထုတ်ပါ။")

    log("watcher started")
    try:
        if args.now:
            await scan_once(client, state, args.dry_run)
        else:
            while True:
                wait, when = seconds_to_next_slot()
                log(f"နောက်စစ်မည့်အချိန်: {when.strftime('%Y-%m-%d %H:%M MMT')} ({int(wait)}s)")
                await asyncio.sleep(wait)
                await scan_once(client, state, args.dry_run)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
