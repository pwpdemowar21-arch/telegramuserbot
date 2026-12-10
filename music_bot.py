"""Music channel/group links -> daily oldest-first repost into a music channel.

Flow:
  1. Send a t.me channel / group link to this bot in DM. The source is saved.
  2. Every day (or when you send the link / /run) the bot takes the next
     MUSIC_PER_RUN posts from the oldest unposted message of each source.
  3. A userbot (watch session) reads the source and forwards those posts into
     this bot DM, oldest first.
  4. The bot reposts each song to MUSIC_TARGET_CHANNEL, keeping the original
     order and caption, with these changes:
       - source links become the music channel link
       - emoji keycap numbers (1️⃣ 2️⃣ ...) become plain digits
       - identical captions get " #1", " #2", ... so parts are distinct
  5. A per-source cursor is stored in MongoDB so the next day continues
     where the previous day stopped (Render's disk is ephemeral).

Only standard library modules are used (urllib / json / threads / pymongo).
"""

import json
import os
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(ROOT, ".env")
MMT = timezone(timedelta(hours=6, minutes=30))


def load_env():
    if not os.path.exists(ENV_PATH):
        return
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()

TOKEN = os.getenv("MUSIC_BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot%s/" % TOKEN
TARGET = os.getenv("MUSIC_TARGET_CHANNEL", "@wznmusiclibary").strip()
PROMO = os.getenv("MUSIC_CHANNEL_LINK", "https://t.me/wznmusiclibary").strip()

_allowed_raw = os.getenv("MUSIC_ALLOWED_USERS", os.getenv("ADMIN_CHAT_ID", ""))
ALLOWED_USERS = {
    int(x.strip()) for x in _allowed_raw.replace(";", ",").split(",")
    if x.strip().lstrip("-").isdigit()
}
NOTIFY_CHAT = next(iter(ALLOWED_USERS), None)

DEFAULT_SOURCES = [
    "https://t.me/lilih_homies",
    "https://t.me/BoTawpay1",
    "https://t.me/aung_myat_tar",
]

URL_RE = re.compile(
    r"(?:https?://|www\.|t\.me/|telegram\.me/)\S+", re.I)
LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/"
    r"(?:c/\d+(?:/\d+)?|\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|"
    r"[A-Za-z0-9_]+(?:/\d+)?)",
    re.I,
)
SOURCE_RE = re.compile(
    r"t\.me/(?:c/(?P<priv>\d+)(?:/(?P<pmsg>\d+))?|"
    r"(?P<inv>\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+)|"
    r"(?P<user>[A-Za-z0-9_]+)(?:/(?P<msg>\d+))?)",
    re.I,
)
# Keycap emoji numbers: 1️⃣ (1 + FE0F + 20E3) and 1⃣ (1 + 20E3).
KEYCAP_RE = re.compile(r"([0-9#*])\ufe0f?\u20e3")


def now():
    return datetime.now(MMT).strftime("%Y-%m-%d %H:%M:%S")


def log(*parts):
    print(now(), "|", " ".join(str(p) for p in parts), flush=True)


def _env_int(name, default, low, high):
    try:
        value = int(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _env_float(name, default, low, high):
    try:
        value = float(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


PER_RUN = _env_int("MUSIC_PER_RUN", 30, 1, 200)
CHUNK_SIZE = _env_int("MUSIC_CHUNK", 100, 1, 500)
POST_DELAY = _env_float("MUSIC_POST_DELAY", 6.0, 0.0, 120.0)
SETTLE = _env_float("MUSIC_SETTLE", 20.0, 3.0, 120.0)
RUN_HOUR = _env_int("MUSIC_RUN_HOUR", 15, 0, 23)
RUN_MINUTE = _env_int("MUSIC_RUN_MINUTE", 0, 0, 59)
LINK_TIMEOUT = 6 * 3600


def api(method, payload=None, timeout=45):
    data = None
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    for attempt in range(3):
        req = urllib.request.Request(API + method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            wait = 0
            try:
                wait = int((json.loads(body).get("parameters") or {})
                           .get("retry_after") or 0)
            except Exception:
                wait = 0
            if not wait:
                try:
                    wait = int(exc.headers.get("Retry-After") or 0)
                except Exception:
                    wait = 0
            if exc.code == 429 and attempt < 2:
                wait = min(wait or 8, 65)
                log("TG_RATE_LIMIT", method, "sleep=" + str(wait))
                time.sleep(wait)
                continue
            # Never echo anything that could contain the token.
            log("TG_HTTP_ERR", exc.code, method,
                body[:160].replace("\n", " "))
            return {}
        except Exception as exc:
            log("TG_ERR", type(exc).__name__, method)
            return {}
    return {}


def send(chat_id, text):
    if not chat_id:
        return
    api("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    })


# --- caption rules ---------------------------------------------------------

def plain_numbers(text):
    """1️⃣ / 2️⃣ ... -> 1 / 2 ...; 🔟 -> 10."""
    text = KEYCAP_RE.sub(lambda m: m.group(1), text or "")
    return text.replace("\U0001f51f", "10")


def rewrite_caption(text):
    """Keep the source caption, swap links, and turn emoji numbers to text."""
    text = plain_numbers(text or "")
    had_link = bool(URL_RE.search(text))
    if had_link:
        text = URL_RE.sub(" ", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if had_link:
        text = (text + "\n\n" if text else "") + "🎵 " + PROMO
    if len(text) > 1024:
        text = text[:1020].rstrip() + "…"
    return text


def source_caption(msg):
    text = msg.get("caption") or msg.get("text") or ""
    if text.strip():
        return text.strip()
    for key in ("audio", "document", "video", "animation", "voice"):
        obj = msg.get(key) or {}
        name = obj.get("title") or obj.get("file_name") or ""
        if name:
            return os.path.splitext(name)[0]
    return ""


def media_items(msg):
    items = []
    photo = msg.get("photo")
    if photo:
        items.append(("photo", photo[-1].get("file_id")))
    video = msg.get("video")
    if video:
        items.append(("video", video.get("file_id")))
    animation = msg.get("animation")
    if animation:
        items.append(("animation", animation.get("file_id")))
    audio = msg.get("audio")
    if audio:
        items.append(("audio", audio.get("file_id")))
    voice = msg.get("voice")
    if voice:
        items.append(("voice", voice.get("file_id")))
    doc = msg.get("document")
    if doc:
        items.append(("document", doc.get("file_id")))
    return [(kind, fid) for kind, fid in items if fid]


def has_content(msg):
    return bool(media_items(msg) or source_caption(msg).strip())


def extract_music_link(text):
    match = LINK_RE.search(text or "")
    if not match:
        return ""
    link = match.group(0)
    if not link.lower().startswith("http"):
        link = "https://" + link
    return link


def normalize_source(url):
    """Return {'key', 'url', 'start'} for a channel/group/post link."""
    match = SOURCE_RE.search(url or "")
    if not match:
        return None
    if match.group("priv"):
        num = match.group("priv")
        return {
            "key": "id:" + num,
            "url": "https://t.me/c/" + num,
            "start": int(match.group("pmsg") or 0),
        }
    if match.group("inv"):
        raw = match.group("inv")
        if raw.lower().startswith("joinchat/"):
            raw = "+" + raw.split("/", 1)[1]
        return {
            "key": raw.lower(),
            "url": "https://t.me/" + raw,
            "start": 0,
        }
    user = match.group("user")
    return {
        "key": user.lower(),
        "url": "https://t.me/" + user,
        "start": int(match.group("msg") or 0),
    }


# --- persistent sources and cursors ---------------------------------------

_STATE_DB = [None, False]
STATE_LOCK = threading.RLock()
STATE = {"sources": {}, "order": []}


def _state_db():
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


def load_state():
    db = _state_db()
    if db is None:
        return
    try:
        doc = db["music_state"].find_one({"_id": "main"})
        data = (doc or {}).get("data")
        if isinstance(data, dict):
            if isinstance(data.get("sources"), dict):
                STATE["sources"] = data["sources"]
            if isinstance(data.get("order"), list):
                STATE["order"] = data["order"]
    except Exception:
        pass


def save_state():
    db = _state_db()
    if db is None:
        return
    try:
        db["music_state"].replace_one(
            {"_id": "main"},
            {"_id": "main", "data": STATE},
            upsert=True,
        )
    except Exception:
        pass


def add_source(url):
    info = normalize_source(url)
    if not info:
        return None
    with STATE_LOCK:
        src = STATE["sources"].get(info["key"])
        if src is None:
            src = {
                "url": info["url"],
                "cursor": max(0, info["start"] - 1),
                "added": int(time.time()),
            }
            STATE["sources"][info["key"]] = src
            if info["key"] not in STATE["order"]:
                STATE["order"].append(info["key"])
            save_state()
            log("MUSIC_SOURCE_ADD", info["key"], info["url"])
        elif info["start"] and not int(src.get("cursor") or 0):
            src["cursor"] = info["start"] - 1
            save_state()
        return info["key"]


def _advance_cursor(key, msg_id):
    if not key:
        return
    with STATE_LOCK:
        src = STATE["sources"].get(key)
        if not src:
            return
        try:
            msg_id = int(msg_id)
        except (TypeError, ValueError):
            return
        if msg_id > int(src.get("cursor") or 0):
            src["cursor"] = msg_id
            save_state()


load_state()


# --- link bridge (userbot forwards source posts into this bot DM) ----------

LINK_FETCHER = None

PENDING = {
    "active": False, "chat": None, "ts": 0.0, "url": "", "bridge": None,
    "expected": 0, "seen": 0, "started": 0.0, "abort": False,
    "ids": [], "source_key": None, "last_rx": 0.0, "reason": "",
}
BUFFER = []
BUFFER_LAST = [0.0]
BUFFER_LOCK = threading.Lock()
STOP = [False]
FETCH_DONE = [False]
POSTED_TOTAL = [0]
_last_post = [0.0]
_worker_busy = threading.Lock()
RUN_LOCK = threading.Lock()
BATCH_DONE = threading.Event()

CHUNK_QUEUE = queue.Queue()


def configure_link_fetcher(fetcher):
    global LINK_FETCHER
    LINK_FETCHER = fetcher


def target_link(message_id):
    if not message_id:
        return ""
    if TARGET.startswith("@"):
        return "https://t.me/%s/%s" % (TARGET.lstrip("@"), message_id)
    num = TARGET.lstrip("-")
    if num.startswith("100"):
        num = num[3:]
    return "https://t.me/c/%s/%s" % (num, message_id)


_member_cache = {"ts": 0.0, "ok": False}


def bot_can_post():
    if time.time() - _member_cache["ts"] < 600:
        return _member_cache["ok"]
    me = (api("getMe") or {}).get("result") or {}
    bot_id = me.get("id")
    chat = (api("getChat", {"chat_id": TARGET}) or {}).get("result") or {}
    chat_id = chat.get("id")
    ok = False
    if bot_id and chat_id:
        mem = (api("getChatMember", {
            "chat_id": chat_id, "user_id": bot_id,
        }) or {}).get("result") or {}
        status = mem.get("status")
        can_post = mem.get("can_post_messages")
        ok = status in ("administrator", "creator") and (
            can_post is not False)
    _member_cache.update(ts=time.time(), ok=ok)
    return ok


def post_single(msg, caption):
    if media_items(msg):
        result = api("copyMessage", {
            "chat_id": TARGET,
            "from_chat_id": msg["chat"]["id"],
            "message_id": msg["message_id"],
            "caption": caption,
        })
        if result.get("ok"):
            return (result.get("result") or {}).get("message_id")
        return None
    result = api("sendMessage", {
        "chat_id": TARGET,
        "text": caption,
        "disable_web_page_preview": True,
    })
    return (result.get("result") or {}).get("message_id") if result.get("ok") else None


def post_album(messages, caption):
    media = []
    for msg in messages:
        items = media_items(msg)
        if not items:
            return None
        kind, fid = items[0]
        if kind not in ("photo", "video"):
            # Audio/document cannot go into an album; copy the first item.
            return post_single(messages[0], caption)
        entry = {"type": kind, "media": fid}
        if kind == "video":
            entry["supports_streaming"] = True
        if not media:
            entry["caption"] = caption
        media.append(entry)
    if len(media) == 1:
        entry = dict(media[0])
        entry.pop("caption", None)
        return post_single(messages[0], caption)
    first_id = None
    for start in range(0, len(media), 10):
        chunk = media[start:start + 10]
        if start and "caption" in chunk[0]:
            chunk[0] = dict(chunk[0])
            chunk[0].pop("caption", None)
        result = api("sendMediaGroup", {"chat_id": TARGET, "media": chunk})
        if not result.get("ok"):
            return first_id
        rows = result.get("result") or []
        if first_id is None and rows:
            first_id = rows[0].get("message_id")
    return first_id


def post_group(messages, caption):
    if len(messages) == 1:
        return post_single(messages[0], caption)
    return post_album(messages, caption)


def _wait_turn():
    wait = POST_DELAY - (time.time() - _last_post[0])
    if wait > 0:
        time.sleep(wait)
    _last_post[0] = time.time()


def caption_with_duplicates(captions):
    """Append #1/#2/... to identical captions inside one ordered run."""
    counts = Counter(c for c in captions if c)
    seen = Counter()
    out = []
    for cap in captions:
        if cap and counts[cap] > 1:
            seen[cap] += 1
            out.append("%s #%d" % (cap, seen[cap]))
        else:
            out.append(cap)
    return out


def post_chunk(messages, reply_chat):
    """Post one ordered chunk, applying duplicate-name #1/#2 suffixes."""
    messages = sorted(messages, key=lambda m: m.get("message_id", 0))
    captions = caption_with_duplicates(
        [rewrite_caption(source_caption(m)) for m in messages])

    posted = 0
    i = 0
    while i < len(messages):
        if STOP[0] or PENDING.get("abort"):
            break
        gid = messages[i].get("media_group_id")
        j = i + 1
        while (gid and j < len(messages)
               and messages[j].get("media_group_id") == gid):
            j += 1
        group = messages[i:j]
        caption = captions[i]
        _wait_turn()
        if not bot_can_post():
            log("POST_FAIL", "bot not admin")
            send(reply_chat, "❌ ဒီ bot က target channel မှာ admin မဖြစ်သေးပါ။")
            STOP[0] = True
            break
        message_id = post_group(group, caption)
        if message_id:
            src_ids = [m.get("_music_src_id") for m in group
                       if m.get("_music_src_id")]
            if src_ids:
                _advance_cursor(PENDING.get("source_key"), max(src_ids))
            posted += len(group)
            POSTED_TOTAL[0] += len(group)
            log("POSTED", "msg_id=" + str(message_id),
                "total=" + str(POSTED_TOTAL[0]))
        else:
            log("POST_FAIL", "msg_id=" + str(group[0].get("message_id")))
            # Stop so the cursor cannot jump over the failed song.
            STOP[0] = True
            break
        i = j
    return posted


def _chunk_worker():
    while True:
        item = CHUNK_QUEUE.get()
        try:
            if item is None:
                return
            chunk, reply_chat = item
            with _worker_busy:
                post_chunk(chunk, reply_chat)
        except Exception as exc:
            log("CHUNK_WORKER_ERR", type(exc).__name__, str(exc)[:160])
        finally:
            CHUNK_QUEUE.task_done()


def _ensure_worker():
    if getattr(_ensure_worker, "thread", None) and _ensure_worker.thread.is_alive():
        return
    worker = threading.Thread(target=_chunk_worker, name="music-chunk", daemon=True)
    worker.start()
    _ensure_worker.thread = worker


def _take_chunk():
    with BUFFER_LOCK:
        take = min(CHUNK_SIZE, len(BUFFER))
        if take <= 0:
            return []
        chunk = BUFFER[:take]
        del BUFFER[:take]
        return chunk


def _buffered_count():
    with BUFFER_LOCK:
        return len(BUFFER)


def maybe_process():
    """Release a chunk once enough posts arrived or the source went quiet."""
    if not PENDING.get("active") or _worker_busy.locked():
        return
    if not FETCH_DONE[0]:
        return
    count = _buffered_count()
    if not count:
        return
    expected = int(PENDING.get("expected") or 0)
    seen = int(PENDING.get("seen") or 0)
    quiet = time.time() - BUFFER_LAST[0]

    if count >= CHUNK_SIZE:
        ready = True
    elif expected and seen >= expected:
        ready = True
    else:
        ready = quiet >= SETTLE
    if not ready:
        return
    chunk = _take_chunk()
    if chunk:
        _ensure_worker()
        CHUNK_QUEUE.put((chunk, PENDING.get("chat") or chunk[0]["chat"]["id"]))


def _finish_if_done():
    if not PENDING.get("active") or not FETCH_DONE[0]:
        return
    if _buffered_count() or CHUNK_QUEUE.unfinished_tasks:
        return
    expected = int(PENDING.get("expected") or 0)
    seen = int(PENDING.get("seen") or 0)
    last_rx = float(PENDING.get("last_rx") or 0.0)
    stale = last_rx and (time.time() - last_rx) >= max(SETTLE, 30.0)
    if seen < expected and not stale:
        return

    reply = PENDING.get("chat")
    stopped = STOP[0] or PENDING.get("abort")
    if not stopped and seen < expected:
        stopped = True  # some forwards never arrived
    PENDING.update(active=False, chat=None, ts=0.0, url="", bridge=None,
                   expected=0, seen=0, started=0.0, abort=False,
                   ids=[], source_key=None, last_rx=0.0, reason="")
    FETCH_DONE[0] = False
    if stopped:
        send(reply, "🛑 ရပ်လိုက်ပြီ။ ဒီ run မှာ %d ပုဒ် တင်ပြီးပါပြီ။"
             % POSTED_TOTAL[0])
    else:
        send(reply, "✅ ဒီ run ပြီးပါပြီ။ %d ပုဒ် တင်ပြီးပါပြီ။"
             % POSTED_TOTAL[0])
    log("MUSIC_RUN_DONE", "posted=" + str(POSTED_TOTAL[0]),
        "stopped=" + str(bool(stopped)))
    POSTED_TOTAL[0] = 0
    STOP[0] = False
    BATCH_DONE.set()


def clear_pending():
    with BUFFER_LOCK:
        del BUFFER[:]
    PENDING.update(active=False, chat=None, ts=0.0, url="", bridge=None,
                   expected=0, seen=0, started=0.0, abort=False,
                   ids=[], source_key=None, last_rx=0.0, reason="")
    FETCH_DONE[0] = False


def _parse_fetch_info(info):
    """info is 'bridge_id|count|id1,id2,...' from main.py."""
    bridge = None
    count = 0
    ids = []
    parts = str(info).split("|", 2)
    try:
        bridge = int(parts[0])
    except (TypeError, ValueError):
        bridge = None
    if len(parts) >= 2:
        try:
            count = int(parts[1])
        except (TypeError, ValueError):
            count = 0
    if len(parts) >= 3 and parts[2].strip():
        for token in parts[2].split(","):
            token = token.strip()
            if token.isdigit():
                ids.append(int(token))
    if not count:
        count = len(ids)
    return bridge, count, ids


def run_source(key, reason="manual", notify_chat=None):
    """Fetch + post the next PER_RUN songs of one source. Blocks until done."""
    if not RUN_LOCK.acquire(blocking=False):
        if notify_chat:
            send(notify_chat, "⏳ အရင် run မပြီးသေးပါ။ ခဏစောင့်ပါ။")
        return False, "busy"
    try:
        with STATE_LOCK:
            src = STATE["sources"].get(key)
        if not src:
            return False, "unknown source"
        cursor = int(src.get("cursor") or 0)
        STOP[0] = False
        FETCH_DONE[0] = False
        BATCH_DONE.clear()
        with BUFFER_LOCK:
            del BUFFER[:]
        PENDING.update(active=True, chat=notify_chat, ts=time.time(),
                       url=src["url"], bridge=None, expected=0, seen=0,
                       started=time.time(), abort=False, ids=[],
                       source_key=key, last_rx=time.time(), reason=reason)
        log("MUSIC_SOURCE_RUN", "key=" + str(key), "url=" + src["url"],
            "cursor=" + str(cursor), "per_run=" + str(PER_RUN),
            "reason=" + reason)
        if notify_chat:
            send(notify_chat, "🎵 %s\nအဟောင်းဆုံးကနေ %d ပုဒ် ယူနေတယ်..."
                 % (src["url"], PER_RUN))
        if LINK_FETCHER is None:
            send(notify_chat, "❌ userbot session မရှိပါ။")
            clear_pending()
            BATCH_DONE.set()
            return False, "no session"
        try:
            try:
                ok, info = LINK_FETCHER(src["url"], PER_RUN, cursor)
            except TypeError:
                ok, info = LINK_FETCHER(src["url"], PER_RUN)
        except Exception as exc:
            ok, info = False, type(exc).__name__
        if not ok:
            log("MUSIC_SOURCE_FAIL", "key=" + str(key),
                "info=" + str(info)[:120])
            if notify_chat:
                send(notify_chat, "❌ %s — %s" % (src["url"], str(info)[:120]))
            clear_pending()
            BATCH_DONE.set()
            return False, str(info)

        bridge, count, ids = _parse_fetch_info(info)
        if count <= 0:
            if notify_chat:
                send(notify_chat, "✅ %s — အသစ် မရှိတော့ပါ။" % src["url"])
            clear_pending()
            BATCH_DONE.set()
            return True, "empty"

        # Assign each already-buffered forward its source message id (the
        # bridge sent them in the same order) so the cursor can advance.
        with BUFFER_LOCK:
            PENDING.update(bridge=bridge, expected=count, ids=ids,
                           last_rx=time.time())
            for idx, msg in enumerate(BUFFER):
                if idx < len(ids) and "_music_src_id" not in msg:
                    msg["_music_src_id"] = ids[idx]
        FETCH_DONE[0] = True
        log("MUSIC_SOURCE_FETCH", "key=" + str(key),
            "count=" + str(count))
        if not BATCH_DONE.wait(timeout=7200):
            STOP[0] = True
            PENDING["abort"] = True
            return False, "timeout"
        return True, "done"
    finally:
        RUN_LOCK.release()


def _seconds_to_next_run():
    now_dt = datetime.now(MMT)
    target = now_dt.replace(hour=RUN_HOUR, minute=RUN_MINUTE,
                            second=0, microsecond=0)
    if target <= now_dt:
        target += timedelta(days=1)
    return (target - now_dt).total_seconds()


def _daily_worker():
    # Give startup a moment before the first schedule calculation.
    time.sleep(5)
    while True:
        try:
            wait = _seconds_to_next_run()
            log("MUSIC_DAILY_NEXT", "seconds=" + str(int(wait)),
                "at=%02d:%02d MMT" % (RUN_HOUR, RUN_MINUTE))
            time.sleep(max(30.0, wait))
            log("MUSIC_DAILY_START")
            with STATE_LOCK:
                keys = list(STATE["order"])
            for key in keys:
                if STOP[0]:
                    break
                ok, msg = run_source(key, reason="daily",
                                     notify_chat=NOTIFY_CHAT)
                log("MUSIC_DAILY_SOURCE", key, "ok=" + str(ok),
                    str(msg)[:80])
                time.sleep(5)
            log("MUSIC_DAILY_END")
        except Exception as exc:
            log("MUSIC_DAILY_ERR", type(exc).__name__, str(exc)[:160])
            time.sleep(60)


# --- commands and polling --------------------------------------------------

HELP = (
    "🎵 Music Repost Bot\n\n"
    "ဒီ bot ကို —\n"
    "• သီချင်းရှိတဲ့ channel/group link ပို့ပါ\n"
    "  (ဥပမာ https://t.me/lilih_homies)\n"
    "• ပို့တာနဲ့ အဟောင်းဆုံးကနေ %d ပုဒ် စတင်တင်မယ်\n"
    "• နောက်ရက်တွေမှာ နေ့စဉ် %02d:%02d MMT မှာ %d ပုဒ် ဆက်တင်မယ်\n\n"
    "Bot က —\n"
    "• source အတိုင်း အစဉ်လိုက် ပြန်တင်မယ်\n"
    "• caption ထဲက လင့်တွေနေရာမှာ %s ထည့်မယ်\n"
    "• 1️⃣ 2️⃣ လို emoji နံပါတ်တွေကို 1 2 စာသားပြောင်းမယ်\n"
    "• နာမည်တူ caption တွေကို #1 #2 ထည့်ပြီး တင်မယ်\n\n"
    "Commands:\n"
    "/start — ဒီအကူအညီ\n"
    "/id — chat id / target ကြည့်\n"
    "/sources — ထည့်ထားတဲ့ ချန်နယ်တွေ + cursor\n"
    "/run — အားလုံးအတွက် ဒီနေ့ အပုဒ် ယူ\n"
    "/run <နာမည်> — ချန်နယ်တစ်ခုပဲ ယူ\n"
    "/daily <n> — တစ်ရက် အပုဒ်ရေ ပြောင်း (ယခု %d)\n"
    "/setcursor <နာမည်> <id> — စတင်မယ့် source message id သတ်မှတ်\n"
    "/stop — လက်ရှိ တင်နေတာ ရပ်\n"
    "/test <စာသား> — caption ပြင်ထားတာ preview"
)


def handle_command(msg, text):
    global PER_RUN
    chat_id = msg["chat"]["id"]
    parts = text.split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/start", "/help"):
        send(chat_id, HELP % (PER_RUN, RUN_HOUR, RUN_MINUTE, PER_RUN,
                              PROMO, PER_RUN))
    elif cmd == "/id":
        send(chat_id, "chat_id=%s\nuser_id=%s\ntarget=%s" % (
            chat_id, (msg.get("from") or {}).get("id"), TARGET))
    elif cmd == "/sources":
        with STATE_LOCK:
            rows = []
            for key in STATE["order"]:
                src = STATE["sources"].get(key) or {}
                rows.append("%s  cursor=%s" % (
                    key, src.get("cursor", 0)))
        send(chat_id, "📚 Sources (%d):\n%s" % (
            len(rows), "\n".join(rows) or "မရှိပါ"))
    elif cmd == "/daily":
        if rest.isdigit() and 1 <= int(rest) <= 200:
            PER_RUN = int(rest)
            send(chat_id, "✅ တစ်ရက် %d ပုဒ် ယူမယ်။" % PER_RUN)
        else:
            send(chat_id, "အခု တစ်ရက် %d ပုဒ်။ /daily 30 လို့ ပို့ပါ (1–200)။"
                 % PER_RUN)
    elif cmd == "/run":
        if PENDING.get("active") or RUN_LOCK.locked():
            send(chat_id, "⏳ တင်နေတာ ရှိပါတယ် — ပြီးမှ ထပ်စမ်းပါ။")
        elif rest:
            key = rest.lower()
            with STATE_LOCK:
                exists = key in STATE["sources"]
            if not exists:
                send(chat_id, "❌ အဲ့နာမည် မတွေ့ပါ။ /sources ကြည့်ပါ။")
            else:
                threading.Thread(
                    target=run_source, args=(key, "manual", chat_id),
                    daemon=True).start()
        else:
            threading.Thread(
                target=_run_all_sources, args=(chat_id,),
                daemon=True).start()
    elif cmd == "/setcursor":
        pair = rest.split()
        if len(pair) == 2 and pair[1].isdigit():
            key = pair[0].lower()
            with STATE_LOCK:
                src = STATE["sources"].get(key)
                if src is not None:
                    src["cursor"] = int(pair[1])
                    save_state()
                    ok = True
                else:
                    ok = False
            if ok:
                send(chat_id, "✅ %s cursor = %s" % (key, pair[1]))
            else:
                send(chat_id, "❌ အဲ့နာမည် မတွေ့ပါ။ /sources ကြည့်ပါ။")
        else:
            send(chat_id, "ပုံစံ: /setcursor <နာမည်> <message id>")
    elif cmd == "/stop":
        STOP[0] = True
        PENDING["abort"] = True
        with BUFFER_LOCK:
            del BUFFER[:]
        send(chat_id, "🛑 ရပ်လိုက်ပြီ — ကျန်တဲ့ သီချင်းတွေ မတင်တော့ဘူး။")
    elif cmd == "/test":
        source = rest or source_caption(msg.get("reply_to_message") or msg)
        if not source.strip():
            send(chat_id, "စာသား ထည့်ပါ ဒါမှမဟုတ် post ကို reply လုပ်ပါ။")
            return
        out = rewrite_caption(source)
        send(chat_id, "PREVIEW (channel မတင်ရသေးဘူး):\n\n" + out)
    else:
        send(chat_id, "မသိတဲ့ command။ /start ပို့ကြည့်ပါ။")


def _run_all_sources(chat_id):
    with STATE_LOCK:
        keys = list(STATE["order"])
    if not keys:
        send(chat_id, "ချန်နယ် မရှိသေးပါ။ link ပို့ပါ။")
        return
    for key in keys:
        if STOP[0]:
            break
        ok, msg = run_source(key, reason="manual", notify_chat=chat_id)
        log("MUSIC_RUN_ALL", key, "ok=" + str(ok), str(msg)[:80])
        time.sleep(5)


def handle_link(msg, url):
    chat_id = msg["chat"]["id"]
    key = add_source(url)
    if not key:
        send(chat_id, "❌ လင့်ပုံစံ မမှန်ပါ။ t.me channel/group link ပို့ပါ။")
        return
    with STATE_LOCK:
        src = dict(STATE["sources"].get(key) or {})
    send(chat_id, "✅ %s ထည့်ပြီး။\nအဟောင်းဆုံးကနေ %d ပုဒ် စတင်တင်မယ်...\n"
                  "(cursor=%s)"
             % (src.get("url", url), PER_RUN, src.get("cursor", 0)))
    if PENDING.get("active") or RUN_LOCK.locked():
        send(chat_id, "⏳ အခု တင်နေတာ ရှိလို့ ဒီချန်နယ်ကို run ပြီးမှ ဆက်တင်မယ်။")
        return
    threading.Thread(
        target=run_source, args=(key, "manual", chat_id),
        daemon=True).start()


def is_allowed(msg):
    if not ALLOWED_USERS:
        return True
    user_id = (msg.get("from") or {}).get("id")
    if user_id in ALLOWED_USERS:
        return True
    # While a source run is active, the watch userbot forwards channel posts
    # into this DM. They arrive before the fetcher returns its bridge id, so
    # accept channel forwards during an active run.
    if PENDING.get("active") and (
            msg.get("forward_origin") or msg.get("forward_from_chat")
            or msg.get("forward_from")):
        return True
    bridge = PENDING.get("bridge")
    return bool(bridge and user_id == bridge)


def run():
    if not TOKEN:
        log("MUSIC_BOT_TOKEN_MISSING — music bot skipped")
        return
    log("MUSIC_BOT_START", "target=" + TARGET, "promo=" + PROMO,
        "per_run=" + str(PER_RUN), "run_at=%02d:%02d" % (RUN_HOUR, RUN_MINUTE))

    # Default sources (env MUSIC_SOURCES overrides the list).
    raw_sources = os.getenv("MUSIC_SOURCES", "").strip()
    source_list = ([x.strip() for x in raw_sources.split(",") if x.strip()]
                   if raw_sources else DEFAULT_SOURCES)
    for source in source_list:
        add_source(source)

    threading.Thread(target=_daily_worker, name="music-daily",
                     daemon=True).start()

    offset = 0
    pending_groups = {}  # media_group_id -> {"items": [...], "ts": float}

    while True:
        try:
            timeout = 2 if (_buffered_count() or pending_groups) else 25
            updates = api("getUpdates", {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": ["message"],
            }, timeout=60)
            rows = updates.get("result") or []
            for upd in rows:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                msg = upd.get("message")
                if not msg:
                    continue
                if (msg.get("from") or {}).get("is_bot"):
                    continue
                if not is_allowed(msg):
                    send(msg["chat"]["id"], "ဒီ bot ကို သုံးခွင့် မရှိပါ။")
                    continue
                text = (msg.get("text") or "").strip()
                if text.startswith("/"):
                    handle_command(msg, text)
                    continue

                link = extract_music_link(text)
                if link and not media_items(msg):
                    handle_link(msg, link)
                    continue

                if PENDING.get("active"):
                    with BUFFER_LOCK:
                        idx = int(PENDING.get("seen") or 0)
                        ids = PENDING.get("ids") or []
                        if idx < len(ids):
                            msg["_music_src_id"] = ids[idx]
                        BUFFER.append(msg)
                        PENDING["seen"] = idx + 1
                        PENDING["last_rx"] = time.time()
                    BUFFER_LAST[0] = time.time()
                    continue

                if not has_content(msg):
                    continue
                # Forwarded song sent directly (not via a saved source).
                group_id = msg.get("media_group_id")
                if group_id:
                    entry = pending_groups.setdefault(
                        group_id, {"items": [], "ts": time.time()})
                    entry["items"].append(msg)
                    entry["ts"] = time.time()
                    continue
                send(msg["chat"]["id"], "🎵 လက်ခံရပြီ — တင်နေတယ်...")
                _ensure_worker()
                CHUNK_QUEUE.put(([msg], msg["chat"]["id"]))

            # Direct-forwarded albums.
            ready_groups = [gid for gid, e in pending_groups.items()
                            if time.time() - e["ts"] >= 1.5]
            for gid in ready_groups:
                entry = pending_groups.pop(gid)
                _ensure_worker()
                CHUNK_QUEUE.put((entry["items"],
                                 entry["items"][0]["chat"]["id"]))

            maybe_process()
            _finish_if_done()
        except Exception as exc:
            log("MUSIC_LOOP_ERR", type(exc).__name__, str(exc)[:160])
            time.sleep(2)
