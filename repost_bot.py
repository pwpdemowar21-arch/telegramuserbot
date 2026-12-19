"""Forwarded movie posts -> Burmese human-style rewrite -> new channel.

Flow:
  1. You forward a movie post (or send it) to this bot in DM.
  2. The bot rewrites the caption in natural Burmese, removes every original
     link / Chinese character, and picks one random promo link.
  3. The bot copies the movie media + new caption into REPOST_TARGET_CHANNEL.

Only standard library is used (urllib / json / sqlite-free).
"""

import json
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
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

TOKEN = os.getenv("REPOST_BOT_TOKEN", "").strip()
API = "https://api.telegram.org/bot%s/" % TOKEN
TARGET = os.getenv("REPOST_TARGET_CHANNEL", "@ai18moviebywzncinemahub").strip()

DEFAULT_LINKS = [
    "https://t.me/ai18moviebywzncinemahub",
    "https://t.me/everyboyhobby",
    "https://t.me/wznmoviescollector",
]
LINKS = [x.strip() for x in os.getenv(
    "REPOST_LINKS", ",".join(DEFAULT_LINKS)).split(",") if x.strip()]

_allowed_raw = os.getenv("REPOST_ALLOWED_USERS", os.getenv("ADMIN_CHAT_ID", ""))
ALLOWED_USERS = {
    int(x.strip()) for x in _allowed_raw.replace(";", ",").split(",")
    if x.strip().lstrip("-").isdigit()
}

# Ignore forwards coming from these source chats (e.g. music library) so they
# are not rewritten/reposted by this movie-recap bot.
_IGNORE_RAW = os.getenv(
    "REPOST_IGNORE_SOURCES",
    "@wznmusiclibary,-1003785717514,@MyDatabasechannel,-1002831162525,"
    + str(os.getenv("REPOST_TARGET_CHANNEL", "@ai18moviebywzncinemahub")).strip(),
)
REPOST_IGNORE_SOURCES = {
    x.strip().lower().lstrip("@") for x in _IGNORE_RAW.replace(";", ",").split(",")
    if x.strip()
}
_target_norm = str(os.getenv("REPOST_TARGET_CHANNEL", "@ai18moviebywzncinemahub") or "").strip().lower().lstrip("@")
if _target_norm:
    REPOST_IGNORE_SOURCES.add(_target_norm)

GROQ_KEY = os.getenv("REPOST_GROQ_API_KEY", os.getenv("GROQ_API_KEY", "")).strip()
GROQ_MODEL = os.getenv("REPOST_GROQ_MODEL", "openai/gpt-oss-120b").strip()
OPENROUTER_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.getenv(
    "OPENROUTER_MODEL", "nvidia/nemotron-3.5-super-vl:free").strip()

CJK_RE = re.compile(r"[\u2e80-\u2fff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
BURMESE_RE = re.compile(r"[\u1000-\u109f]")
URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.I)
MENTION_RE = re.compile(r"@[A-Za-z0-9_]{3,}")
LATIN_RE = re.compile(r"[A-Za-z]+")
SPACE_RE = re.compile(r"[ \t]+")
NEWLINE_RE = re.compile(r"\n{3,}")
REFUSAL_RE = re.compile(
    r"sorry|can'?t help|cannot help|unable to|not able to|i can'?t|i cannot|"
    r"မတင်နိုင်ပါ|မလုပ်နိုင်ပါ|မကူညီနိုင်|ငြင်းပယ်|ခွင့်မလွှတ်|မဖြစ်နိုင်ပါ",
    re.I,
)
# Adult wording stripped BEFORE the model sees the caption, so it does not refuse.
EXPLICIT_RE = re.compile(
    "内射|肉棒|精液|子宫|母狗|求操|无套|乱伦|淫|裸|性交|强奸|做爱|高潮|"
    "乳房|鸡巴|骚|荡妇|奸|射精|色情|成人|18禁|性奴|奴隶|堕落|插|穴|屄|屌|"
    r"\bsex\b|\bporn\w*|\bnude\b|\bnaked\b|\bxxx\b|\badult\b|18\+",
    re.I,
)

POST_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/"
    r"(?:c/(?P<priv>\d+)|(?P<user>[A-Za-z0-9_]+))/(?P<msg>\d+)",
    re.I,
)
TG_LINK_RE = re.compile(
    r"tg://resolve\?domain=(?P<user>[A-Za-z0-9_]+)(?:&(?:amp;)?post=(?P<msg>\d+))?",
    re.I,
)


def extract_post_link(text):
    """Return a canonical t.me post URL from a user message, or ''."""
    text = text or ""
    m = POST_LINK_RE.search(text)
    if m:
        if m.group("priv"):
            return "https://t.me/c/%s/%s" % (m.group("priv"), m.group("msg"))
        return "https://t.me/%s/%s" % (m.group("user"), m.group("msg"))
    m = TG_LINK_RE.search(text)
    if m and m.group("msg"):
        return "https://t.me/%s/%s" % (m.group("user"), m.group("msg"))
    return ""


SYSTEM_PROMPT = """You are a Myanmar (Burmese) movie promoter writing a Telegram post.
You receive a Chinese movie caption. Rewrite it completely in natural Burmese as if you are
personally recommending the movie to a friend. Do not translate word by word.

Strict rules:
- Output ONLY the Burmese post body. No explanation, no markdown, no quotes.
- Use ONLY Myanmar script, Arabic digits, and normal punctuation.
- Never use Chinese characters (Hanzi). Never use English/Latin letters or English words
  (write "အရည်အသွေးမြင့်" instead of HD, "သိပ္ပံစိတ်ကူးယဉ်" instead of sci-fi, etc.).
- Never include URLs, t.me links, channel names, usernames, phone numbers, or promo codes.
- Translate/transliterate the movie title and actor names into Burmese script.
- Keep the useful details: title, year, genre, quality, and an exciting story hook.
- Sound like a real person talking enthusiastically to another person.
- Keep it under 700 characters. End with a short invitation to watch.
- If the source caption contains adult / explicit sexual wording, do NOT repeat or translate
  those explicit words. Treat it as an 18+ mature drama and describe it tastefully
  (romance, suspense, family conflict) instead.
- Never refuse and never reply in English. Always produce the Burmese promotional caption.
"""


def now():
    return datetime.now(MMT).strftime("%Y-%m-%d %H:%M:%S")


def log(*parts):
    print(now(), "|", " ".join(str(p) for p in parts), flush=True)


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
    api("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    })


def clean_source(text):
    """Remove links/mentions/explicit wording before the model sees it.

    Adult source captions make the model refuse outright, so strip those
    words here; the rewrite then stays safe while the promo copy still
    reads like a normal movie recommendation.
    """
    text = text or ""
    text = URL_RE.sub(" ", text)
    text = MENTION_RE.sub(" ", text)
    text = EXPLICIT_RE.sub(" ", text)
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = SPACE_RE.sub(" ", text)
    text = NEWLINE_RE.sub("\n\n", text)
    return text.strip()[:4000]


def clean_burmese(text):
    """Enforce: no Chinese, no Latin, no links, only Burmese + digits."""
    text = text or ""
    text = URL_RE.sub(" ", text)
    text = MENTION_RE.sub(" ", text)
    text = CJK_RE.sub(" ", text)
    text = LATIN_RE.sub(" ", text)
    text = text.replace("#", " ")
    text = re.sub(r"[*_~`|<>\[\]{}]+", " ", text)
    text = SPACE_RE.sub(" ", text)
    text = re.sub(r" +([။၊,.;:!?%\)\]])", r"\1", text)
    text = re.sub(r"([(\[])+ ", r"\1", text)
    text = NEWLINE_RE.sub("\n\n", text)
    text = text.strip()
    if not BURMESE_RE.search(text):
        return ""
    if len(text) > 850:
        cut = text[:850]
        pos = max(cut.rfind("။"), cut.rfind("\n"), cut.rfind("."))
        text = cut[:pos + 1].rstrip() if pos > 300 else cut.rstrip()
    return text


def looks_refusal(text):
    """True when the model output is a refusal or an unusable stub."""
    raw = (text or "").strip()
    if not raw:
        return True
    if REFUSAL_RE.search(raw):
        return True
    if len(raw) < 80 and "။" not in raw:
        return True
    return False


def _chat_completion(url, key, model, source, max_tokens=3000,
                     reasoning_effort=None):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": source},
        ],
        "temperature": 0.7,
        "max_tokens": max_tokens,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json",
        },
        method="POST",
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as res:
                data = json.loads(res.read().decode("utf-8") or "{}")
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                wait = 0
                try:
                    wait = int(exc.headers.get("Retry-After") or 0)
                except Exception:
                    wait = 0
                wait = min(wait or 15, 65)
                log("LLM_RATE_LIMIT", model, "sleep=" + str(wait))
                time.sleep(wait)
                continue
            raise
    else:
        return "", {"finish": "rate_limited", "len": 0}
    choices = data.get("choices") or []
    if not choices:
        return "", {"finish": "no_choice", "len": 0}
    choice = choices[0]
    content = (choice.get("message") or {}).get("content") or ""
    meta = {
        "finish": choice.get("finish_reason"),
        "len": len(content),
    }
    return content, meta


def _provider_attempts(source):
    """(name, callable) pairs, best model first, incl. fallback models."""
    attempts = []
    if GROQ_KEY:
        groq_models = [
            (GROQ_MODEL, 2000, "low"),
            # one retry: the same model sometimes refuses at random
            (GROQ_MODEL, 2000, "low"),
            ("openai/gpt-oss-20b", 2000, "low"),
            # qwen's free tier caps output tokens per minute, keep it small
            ("qwen/qwen3.8-27b", 900, None),
        ]
        for model, max_tokens, effort in groq_models:
            def call(_m=model, _t=max_tokens, _e=effort, _s=source):
                return _chat_completion(
                    "https://api.groq.com/openai/v1/chat/completions",
                    GROQ_KEY, _m, _s, max_tokens=_t, reasoning_effort=_e)
            call.model = model
            attempts.append(("groq", call))
    if OPENROUTER_KEY:
        def call(_s=source):
            return _chat_completion(
                "https://openrouter.ai/api/v1/chat/completions",
                OPENROUTER_KEY, OPENROUTER_MODEL, _s, max_tokens=1200)
        call.model = OPENROUTER_MODEL
        attempts.append(("openrouter", call))
    return attempts


def rewrite_burmese(source):
    source = clean_source(source)
    if not source:
        return ""
    errors = []
    for name, call in _provider_attempts(source):
        model = getattr(call, "model", "?")
        try:
            raw, meta = call()
            out = clean_burmese(raw)
            refusal = looks_refusal(raw) or (
                bool(out) and looks_refusal(out) and len(out) < 200)
            if out and not refusal:
                log("REWRITE_OK", name, "model=" + model,
                    "finish=" + str(meta.get("finish")),
                    "raw=" + str(meta.get("len")), "chars=" + str(len(out)))
                return out
            reason = "refusal" if refusal else (meta.get("finish") or "empty")
            errors.append("%s/%s:%s" % (name, model, reason))
            log("REWRITE_REFUSED" if refusal else "REWRITE_EMPTY",
                name, "model=" + model, "finish=" + str(meta.get("finish")),
                "raw=" + str(meta.get("len")))
        except urllib.error.HTTPError as exc:
            errors.append("%s/%s:http%s" % (name, model, exc.code))
        except Exception as exc:
            errors.append("%s/%s:%s" % (name, model, type(exc).__name__))
    log("REWRITE_FAIL", ",".join(errors) or "no_provider")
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
    doc = msg.get("document")
    if doc and str(doc.get("mime_type", "")).startswith("video/"):
        items.append(("document", doc.get("file_id")))
    return [(kind, fid) for kind, fid in items if fid]


def is_photo_only(messages):
    """True when post/album has photo(s) but no video/animation."""
    kinds = [k for msg in messages for k, _ in media_items(msg)]
    return bool(kinds) and all(k == "photo" for k in kinds)


def is_movie_post(msg):
    """Only process media posts or forwarded posts, never random DM text."""
    if media_items(msg):
        return True
    if (msg.get("forward_origin") or msg.get("forward_from_chat")
            or msg.get("forward_from")):
        return True
    return False


# --- link bridge (userbot fetches t.me posts and forwards them to this bot) ---
LINK_FETCHER = None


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


BATCH_COUNT = _env_int("REPOST_BATCH_COUNT", 100, 1, 200)
POST_DELAY = _env_float("REPOST_POST_DELAY", 6.0, 0.0, 120.0)
LINK_TIMEOUT = 900
SEEN_PATH = os.path.join(ROOT, ".repost_seen.json")
SEEN_MAX = _env_int("REPOST_SEEN_MAX", 5000, 100, 50000)
_seen_lock = threading.Lock()
_seen_cache = None
STOP_ALL = [False]

PENDING_LINK = {
    "chat": None, "ts": 0.0, "url": "", "bridge": None,
    "expected": 0, "seen": 0, "started": 0.0, "abort": False,
}
_last_post = [0.0]
_batch_lock = threading.Lock()

# Batch posts are queued so the polling loop stays free to see /stop.
BATCH_QUEUE = queue.Queue()
_batch_worker_lock = threading.Lock()
_batch_worker_ref = [None]

# Forwarded batch posts are held here briefly so albums can be regrouped
# and everything is posted in the same order as the source channel.
BATCH_BUFFER = []
# Sticky /stop flag: set when the user stops, cleared on the next link.
# Queue items already tagged as batch must not post after this turns on.
BATCH_STOP = [False]


def _batch_worker():
    while True:
        item = BATCH_QUEUE.get()
        try:
            if item is None:
                return
            batch, messages = item
            process_messages(messages, batch=batch)
        except Exception as exc:
            log("BATCH_WORKER_ERR", type(exc).__name__, str(exc)[:160])
        finally:
            BATCH_QUEUE.task_done()


def _ensure_batch_worker():
    with _batch_worker_lock:
        worker = _batch_worker_ref[0]
        if worker is not None and worker.is_alive():
            return
        worker = threading.Thread(target=_batch_worker,
                                  name="repost-batch", daemon=True)
        worker.start()
        _batch_worker_ref[0] = worker


def dispatch(messages):
    """Queue posts while a link batch runs; post inline otherwise."""
    if PENDING_LINK.get("chat"):
        _ensure_batch_worker()
        BATCH_QUEUE.put(
            (True, sorted(messages, key=lambda m: m.get("message_id", 0))))
    else:
        process_messages(messages)


def take_ordered_batch(now=None, force=False):
    """Pop settled posts from BATCH_BUFFER in source order.

    Telegram gives every forwarded copy a higher message_id than the one
    before it, so sorting by message_id restores the source channel order.
    A group is only released once a later post arrived (so an album is
    complete) or after a short quiet period.
    """
    now = time.time() if now is None else now
    BATCH_BUFFER.sort(key=lambda e: e["msg"].get("message_id", 0))
    groups = []
    i = 0
    while i < len(BATCH_BUFFER):
        gid = BATCH_BUFFER[i]["msg"].get("media_group_id")
        j = i + 1
        while (j < len(BATCH_BUFFER)
               and BATCH_BUFFER[j]["msg"].get("media_group_id") == gid):
            j += 1
        run = BATCH_BUFFER[i:j]
        later = j < len(BATCH_BUFFER)
        quiet = now - run[-1]["ts"]
        limit = 3.0 if gid else 1.5
        if force or later or quiet >= limit:
            groups.append([entry["msg"] for entry in run])
            i = j
        else:
            break
    del BATCH_BUFFER[:i]
    return groups


def configure_link_fetcher(fetcher):
    """main.py passes a sync callable(url, count) -> (ok, "bridge|username|count")."""
    global LINK_FETCHER
    LINK_FETCHER = fetcher


def clear_pending_link():
    PENDING_LINK.update(chat=None, ts=0.0, url="", bridge=None,
                        expected=0, seen=0, started=0.0, abort=False)


def _load_seen():
    global _seen_cache
    if _seen_cache is not None:
        return _seen_cache
    try:
        with open(SEEN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            _seen_cache = [str(x) for x in data if x]
        else:
            _seen_cache = []
    except Exception:
        _seen_cache = []
    return _seen_cache


def _save_seen():
    data = _load_seen()[-SEEN_MAX:]
    tmp = SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, SEEN_PATH)


def seen_key_for(msg):
    gid = msg.get("media_group_id")
    if gid:
        return "g:%s:%s" % ((msg.get("chat") or {}).get("id"), gid)
    fchat = (msg.get("forward_from_chat") or {}).get("id")
    fmid = msg.get("forward_from_message_id")
    if fchat and fmid:
        return "f:%s:%s" % (fchat, fmid)
    origin = msg.get("forward_origin") or {}
    omid = origin.get("message_id")
    ochat = (origin.get("chat") or {}).get("id")
    if ochat and omid:
        return "fo:%s:%s" % (ochat, omid)
    return "m:%s:%s" % ((msg.get("chat") or {}).get("id"), msg.get("message_id"))


def seen_key_for_messages(messages):
    for msg in messages or []:
        key = seen_key_for(msg)
        if key:
            return key
    return ""


def is_seen(key):
    if not key:
        return False
    with _seen_lock:
        return key in _load_seen()


def mark_seen(key):
    if not key:
        return False
    with _seen_lock:
        seen = _load_seen()
        if key in seen:
            return False
        seen.append(key)
        del seen[:-SEEN_MAX]
        _save_seen()
        return True


def _batch_seen(count):
    if not PENDING_LINK.get("chat"):
        return
    with _batch_lock:
        PENDING_LINK["seen"] = int(PENDING_LINK.get("seen") or 0) + max(0, count)
        PENDING_LINK["ts"] = time.time()


def _batch_finished():
    with _batch_lock:
        expected = int(PENDING_LINK.get("expected") or 0)
        seen = int(PENDING_LINK.get("seen") or 0)
    return bool(expected) and seen >= expected


def _batch_step(reply_chat, count, stop_word=False, skip_word=False):
    """Count processed source posts and close the batch when done."""
    _batch_seen(count)
    seen = int(PENDING_LINK.get("seen") or 0)
    expected = int(PENDING_LINK.get("expected") or 0)
    if skip_word:
        send(reply_chat, "⏭️ ပုံပဲပါတာမို့ ကျော်လိုက်တယ် (%d/%d)။" % (seen, expected))
    if expected and seen and seen % 20 == 0 and seen < expected:
        send(reply_chat, "📤 %d/%d စစ်ပြီး..." % (seen, expected))
    if _batch_finished():
        if stop_word:
            send(reply_chat, "🛑 ရပ်ပြီးပါပြီ (%d/%d)။" % (seen, expected))
        else:
            send(reply_chat, "🎉 လင့်ထဲက post %d ခု အားလုံး စစ်ပြီးပါပြီ။"
                 % expected)
        log("BATCH_DONE", "seen=" + str(seen), "expected=" + str(expected))
        clear_pending_link()


def handle_link(msg, url):
    chat_id = msg["chat"]["id"]
    if LINK_FETCHER is None:
        send(chat_id, "❌ လင့်ကနေ ဖတ်ဖို့ userbot session မရှိပါ။\n"
                      "Post ကို တိုက်ရိုက် forward ပေးပါ။")
        return
    if PENDING_LINK.get("chat") and (
            time.time() - PENDING_LINK.get("ts", 0) < LINK_TIMEOUT):
        send(chat_id, "⏳ အရင်ပို့တဲ့ လင့် မပြီးသေးပါ။ ခဏစောင့်ပြီး ထပ်ပို့ပါ။")
        return
    clear_pending_link()
    BATCH_STOP[0] = False
    count = BATCH_COUNT
    PENDING_LINK.update(chat=chat_id, ts=time.time(), url=url,
                        started=time.time())
    send(chat_id, "🔎 လင့်ကနေ post %d ခုအထိ ရှာနေတယ်..." % count)
    try:
        try:
            ok, info = LINK_FETCHER(url, count)
        except TypeError:
            ok, info = LINK_FETCHER(url)
    except Exception as exc:
        ok, info = False, type(exc).__name__
    if not ok:
        clear_pending_link()
        send(chat_id, "❌ လင့်ကနေ မရနိုင်ပါ — " + str(info)[:120])
        return
    # info is "id|username|count" of the userbot that forwarded the posts
    parts = str(info).split("|")
    try:
        bridge_id = int(parts[0])
    except (TypeError, ValueError):
        bridge_id = None
    fetched = count
    if len(parts) >= 3:
        try:
            fetched = int(parts[2])
        except (TypeError, ValueError):
            fetched = count
    if fetched <= 0:
        clear_pending_link()
        send(chat_id, "❌ ဒီလင့်မှာ တင်ထားတဲ့ post မတွေ့ပါ။")
        return
    PENDING_LINK.update(bridge=bridge_id, expected=fetched, seen=0,
                        ts=time.time())
    log("LINK_FORWARDED", "url=" + url, "bridge=" + str(bridge_id),
        "count=" + str(fetched))
    send(chat_id, "✅ post %d ခု ရပြီ။ တစ်ပုဒ်ချင်း မြန်မာလို ပြန်ရေးပြီး "
                  "တင်မယ် — ခဏစောင့်ပါ။\n(ရပ်ချင်ရင် /stop ပို့ပါ)" % fetched)



def source_caption(msg, all_messages=None):
    for item in (all_messages or [msg]):
        text = item.get("caption") or item.get("text") or ""
        if text.strip():
            return text.strip()
    for item in (all_messages or [msg]):
        for key in ("video", "document", "audio", "animation"):
            obj = item.get(key) or {}
            name = obj.get("file_name") or ""
            if name:
                name = os.path.splitext(name)[0]
                name = re.sub(r"[._\-]+", " ", name).strip()
                if name:
                    return name
    return "ဇာတ်ကားအသစ်"


GENERIC_FALLBACK = (
    "ဒီဇာတ်ကားလေးက ကြည့်ရတာ စွဲလမ်းစရာကောင်းပါတယ်။ "
    "ဇာတ်လမ်းအလှည့်အပြောင်းတွေနဲ့ ခံစားချက်ကို ထိခိုက်စေတဲ့ အခန်းတွေ ပါဝင်ပါတယ်။ "
    "အချိန်ရရင် ကြည့်ကြည့်ပါဦး — နောင်တရမှာ မဟုတ်ပါဘူး။"
)


def build_caption(source_text):
    burmese = rewrite_burmese(source_text)
    if not burmese:
        # Never leave the user with nothing: post a clean generic promo instead.
        burmese = GENERIC_FALLBACK
        log("REWRITE_FALLBACK", "generic")
    link = random.choice(LINKS)
    suffix = "\n\n🎬 ဇာတ်ကားကြည့်ရန် -\n" + link
    room = 1024 - len(suffix)
    if len(burmese) > room:
        cut = burmese[:room]
        pos = max(cut.rfind("။"), cut.rfind("\n"), cut.rfind("."))
        burmese = cut[:pos + 1].rstrip() if pos > 200 else cut.rstrip()
    return burmese + suffix


def target_link(message_id):
    if not message_id:
        return ""
    if TARGET.startswith("@"):
        return "https://t.me/%s/%s" % (TARGET.lstrip("@"), message_id)
    num = TARGET.lstrip("-")
    if num.startswith("100"):
        num = num[3:]
    return "https://t.me/c/%s/%s" % (num, message_id)


_member_cache = {"ts": 0.0, "ok": False, "linked_chat_id": None}


def bot_can_post():
    if time.time() - _member_cache["ts"] < 600:
        return _member_cache["ok"]
    me = (api("getMe") or {}).get("result") or {}
    bot_id = me.get("id")
    chat = (api("getChat", {"chat_id": TARGET}) or {}).get("result") or {}
    chat_id = chat.get("id")
    linked_chat_id = chat.get("linked_chat_id")
    ok = False
    if bot_id and chat_id:
        mem = (api("getChatMember", {
            "chat_id": chat_id, "user_id": bot_id,
        }) or {}).get("result") or {}
        status = mem.get("status")
        can_post = mem.get("can_post_messages")
        ok = status in ("administrator", "creator") and (
            can_post is not False)
    _member_cache.update(ts=time.time(), ok=ok, linked_chat_id=linked_chat_id)
    return ok


def linked_discussion_chat():
    if time.time() - _member_cache["ts"] >= 600:
        bot_can_post()
    cid = _member_cache.get("linked_chat_id")
    if cid:
        return cid
    chat = (api("getChat", {"chat_id": TARGET}) or {}).get("result") or {}
    cid = chat.get("linked_chat_id")
    if cid:
        _member_cache["linked_chat_id"] = cid
    return cid


def comment_on_post(message_id, text="✅ တင်ပြီးပါပြီ။"):
    """Best-effort: comment under the channel post in the linked discussion group."""
    if not message_id:
        return False
    disc = linked_discussion_chat()
    if not disc:
        log("COMMENT_SKIP no linked discussion group for target")
        return False
    res = api("sendMessage", {
        "chat_id": disc,
        "text": text,
        "reply_parameters": {"message_id": int(message_id)},
    })
    if res.get("ok"):
        return True
    log("COMMENT_FAIL", str(res.get("error_code")),
        str((res.get("description") or ""))[:160])
    return False


def copy_single(msg, caption):
    result = api("copyMessage", {
        "chat_id": TARGET,
        "from_chat_id": msg["chat"]["id"],
        "message_id": msg["message_id"],
        "caption": caption,
    })
    if result.get("ok"):
        return (result.get("result") or {}).get("message_id")
    return None


SEND_METHOD = {
    "photo": "sendPhoto",
    "video": "sendVideo",
    "animation": "sendAnimation",
    "document": "sendDocument",
}


def send_media_item(entry, caption):
    method = SEND_METHOD.get(entry.get("type"))
    if not method:
        return None
    payload = {
        "chat_id": TARGET,
        entry["type"]: entry["media"],
        "caption": caption,
    }
    if entry["type"] in ("video", "animation"):
        payload["supports_streaming"] = True
    result = api(method, payload)
    if result.get("ok"):
        return (result.get("result") or {}).get("message_id")
    return None


def send_album(messages, caption):
    media = []
    for msg in messages:
        items = media_items(msg)
        if not items:
            continue
        kind, fid = items[0]
        entry = {"type": kind, "media": fid}
        if kind in ("video", "animation"):
            entry["supports_streaming"] = True
        if not media:
            entry["caption"] = caption
        media.append(entry)
    if not media:
        return None
    if len(media) == 1:
        entry = dict(media[0])
        entry.pop("caption", None)
        return send_media_item(entry, caption)
    # Telegram accepts at most 10 items per album. Split longer groups so a
    # big forwarded album cannot fail the whole post.
    first_id = None
    for start in range(0, len(media), 10):
        chunk = media[start:start + 10]
        if start and "caption" in chunk[0]:
            chunk[0] = dict(chunk[0])
            chunk[0].pop("caption", None)
        result = api("sendMediaGroup", {
            "chat_id": TARGET, "media": chunk,
        })
        if not result.get("ok"):
            return first_id
        rows = result.get("result") or []
        if first_id is None and rows:
            first_id = rows[0].get("message_id")
    return first_id


def post_movie(messages, caption):
    if len(messages) == 1:
        items = media_items(messages[0])
        if items:
            return copy_single(messages[0], caption)
        result = api("sendMessage", {
            "chat_id": TARGET,
            "text": caption,
            "disable_web_page_preview": False,
        })
        return (result.get("result") or {}).get("message_id") if result.get("ok") else None
    return send_album(messages, caption)


HELP = (
    "🎬 Movie Repost Bot\n\n"
    "ဒီ bot ကို —\n"
    "• ဇာတ်ကား post ရဲ့ t.me link ပို့ပါ (ဥပမာ https://t.me/channel/123)\n"
    "  → အဲ့ post ကနေ နောက်ထပ် post ၁၀၀ ခုအထိ ဆွဲပြီး တစ်ပုဒ်ချင်း တင်မယ်\n"
    "• ဒါမှမဟုတ် post ကို တိုက်ရိုက် forward ပေးပါ\n\n"
    "Bot က —\n"
    "• caption ကို မြန်မာလို လူတစ်ယောက်ပြောသလို ပြန်ရေးမယ်\n"
    "• တရုတ်စာလုံး အားလုံး ဖျက်မယ်\n"
    "• မူရင်းလင့်တွေ ဖျက်မယ်\n"
    "• လင့် ၃ ခုထဲက ၁ ခုကို ကျပန်းထည့်မယ်\n"
    "• target channel ထဲ တင်မယ်\n\n"
    "Commands:\n"
    "/start — ဒီအကူအညီ\n"
    "/id — chat id / target ကြည့်\n"
    "/links — လင့် ၃ ခု ကြည့်\n"
    "/batch <n> — link တစ်ခုပို့ရင် ဆွဲမယ့် post အရေအတွက် (ယခု %d)\n"
    "/stop — လက်ရှိ batch ကို ရပ်\n"
    "/test <စာသား> — ဘာသာပြန်ချက် preview (channel မတင်ဘူး)\n"
    "/test — post/link ကို reply လုပ်ပြီး preview ကြည့်"
)


def handle_command(msg, text):
    global BATCH_COUNT
    chat_id = msg["chat"]["id"]
    parts = text.split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/start", "/help"):
        send(chat_id, HELP % BATCH_COUNT)
    elif cmd == "/id":
        send(chat_id, "chat_id=%s\nuser_id=%s\ntarget=%s" % (
            chat_id, (msg.get("from") or {}).get("id"), TARGET))
    elif cmd == "/links":
        send(chat_id, "\n".join(LINKS))
    elif cmd == "/batch":
        if rest.isdigit() and 1 <= int(rest) <= 200:
            BATCH_COUNT = int(rest)
            send(chat_id, "✅ link တစ်ခုပို့ရင် post %d ခုအထိ ဆွဲမယ်။"
                 % BATCH_COUNT)
        else:
            send(chat_id, "အခု batch = %d။ ပြောင်းချင်ရင် /batch 50 လို့ ပို့ပါ "
                          "(၁–၂၀၀)။" % BATCH_COUNT)
    elif cmd == "/stop":
        BATCH_STOP[0] = True
        STOP_ALL[0] = True
        BATCH_BUFFER.clear()
        while True:
            try:
                BATCH_QUEUE.get_nowait()
                BATCH_QUEUE.task_done()
            except Exception:
                break
        if PENDING_LINK.get("chat"):
            PENDING_LINK["abort"] = True
            PENDING_LINK["ts"] = time.time()
            clear_pending_link()
        send(chat_id, "🛑 ရပ်လိုက်ပြီ — auto repost ကို ခဏရပ်ထားမယ်။ /startrun နဲ့ ပြန်ဖွင့်နိုင်တယ်။")
    elif cmd == "/startrun":
        STOP_ALL[0] = False
        BATCH_STOP[0] = False
        send(chat_id, "▶️ repost ပြန်ဖွင့်လိုက်ပြီ။")
    elif cmd == "/status":
        send(chat_id,
             "status\nstop_all=%s\nbatch_stop=%s\npending=%s\nseen=%s"
             % (STOP_ALL[0], BATCH_STOP[0], bool(PENDING_LINK.get("chat")),
                len(_load_seen())))
    elif cmd == "/test":
        target_msg = msg.get("reply_to_message") or msg
        source = rest or source_caption(target_msg)
        out = build_caption(source)
        if out:
            send(chat_id, "PREVIEW (channel မတင်ရသေးဘူး):\n\n" + out)
        else:
            send(chat_id, "ဘာသာပြန်မရဘူး — Groq/OpenRouter key/provider စစ်ပါ။")
    else:
        send(chat_id, "မသိတဲ့ command။ /start ပို့ကြည့်ပါ။")


def process_messages(messages, preview_only=False, batch=False):
    messages = sorted(messages, key=lambda m: m.get("message_id", 0))
    first = messages[0]
    chat_id = first["chat"]["id"]
    pending_chat = PENDING_LINK.get("chat")
    from_link = batch or bool(pending_chat)
    reply_chat = pending_chat or chat_id

    # /stop was pressed: drop the rest of the batch silently. The sticky
    # flag also covers queue items that are processed after the link
    # state was already cleared.
    if batch and BATCH_STOP[0]:
        _batch_step(reply_chat, len(messages), stop_word=True)
        return
    if from_link and PENDING_LINK.get("abort"):
        _batch_step(reply_chat, len(messages), stop_word=True)
        return
    if (not preview_only) and STOP_ALL[0]:
        if from_link:
            _batch_step(reply_chat, len(messages), stop_word=True)
        return

    dup_key = "" if preview_only else seen_key_for_messages(messages)
    if dup_key and is_seen(dup_key):
        log("SKIP_DUPLICATE", dup_key)
        if from_link:
            _batch_step(reply_chat, len(messages), skip_word=True)
        return

    source = source_caption(first, messages)
    log("PROCESS", "msgs=" + str(len(messages)), "src_chars=" + str(len(source)),
        "user=" + str((first.get("from") or {}).get("id")),
        "via=" + ("link" if from_link else "forward"))

    # Nothing to repost (service message, poll, sticker, empty caption):
    # skip it but keep the batch counter moving.
    if from_link and not media_items(first) and not source.strip():
        log("BATCH_SKIP", "msg_id=" + str(first.get("message_id")))
        _batch_step(reply_chat, len(messages))
        return

    # Link batch: skip photo-only posts (no video). Keep video/photo albums.
    if from_link and is_photo_only(messages):
        log("BATCH_SKIP_PHOTO_ONLY", "msg_id=" + str(first.get("message_id")),
            "count=" + str(len(messages)))
        _batch_step(reply_chat, len(messages), skip_word=True)
        return
    try:
        if not preview_only and not from_link:
            send(reply_chat, "⏳ လက်ခံရပြီ — မြန်မာလို ပြန်ရေးနေတယ်...")
        caption = build_caption(source)
        if not caption:
            send(reply_chat, "❌ ဘာသာပြန် မရပါ။ ခဏနေရင် ထပ်စမ်းပါ။")
            return
        if preview_only:
            send(reply_chat, "PREVIEW (channel မတင်ရသေးဘူး):\n\n" + caption)
            return
        if not bot_can_post():
            send(reply_chat, "❌ ဒီ bot က target channel မှာ admin မဖြစ်သေးပါ။")
            return
        # Space out channel posts so Telegram does not rate-limit us.
        wait = POST_DELAY - (time.time() - _last_post[0])
        if wait > 0:
            time.sleep(wait)
        message_id = post_movie(messages, caption)
        _last_post[0] = time.time()
        if message_id:
            if dup_key:
                mark_seen(dup_key)
            link = target_link(message_id)
            log("POSTED", "msg_id=" + str(message_id))
            # Comment under the channel post (needs linked discussion group).
            commented = comment_on_post(message_id, "✅ တင်ပြီးပါပြီ။")
            if not from_link:
                note = "✅ တင်ပြီးပါပြီ။"
                if commented:
                    note += " (comment လည်း ထည့်ပြီး)"
                send(reply_chat, note + "\n" + (link or ""))
        else:
            log("POST_FAIL")
            send(reply_chat, "❌ Channel မှာ တင်မရပါ။ Bot admin right / media ပြန်စစ်ပါ။")
    finally:
        if from_link and not preview_only:
            _batch_step(reply_chat, len(messages))


def is_allowed(msg):
    if not ALLOWED_USERS:
        return True
    user_id = (msg.get("from") or {}).get("id")
    if user_id in ALLOWED_USERS:
        return True
    bridge = PENDING_LINK.get("bridge")
    return bool(bridge and user_id == bridge)


def is_ignored_source(msg):
    chats = []
    if isinstance(msg, dict):
        fwd = msg.get("forward_from_chat") or {}
        if fwd:
            chats.append(fwd)
        origin = msg.get("forward_origin") or {}
        oc = origin.get("chat") or {}
        if oc:
            chats.append(oc)
        sc = msg.get("sender_chat") or {}
        if sc:
            chats.append(sc)
    target_name = str(TARGET or "").strip().lower().lstrip("@")
    for c in chats:
        cid = str(c.get("id") or "").strip().lower()
        uname = str(c.get("username") or "").strip().lower().lstrip("@")
        if target_name and uname == target_name:
            return True
        if cid and cid in REPOST_IGNORE_SOURCES:
            return True
        if uname and uname in REPOST_IGNORE_SOURCES:
            return True
    return False


def run():
    if not TOKEN:
        log("REPOST_BOT_TOKEN_MISSING — repost bot skipped")
        return
    log("REPOST_BOT_START", "target=" + TARGET, "links=" + str(len(LINKS)))
    if not GROQ_KEY and not OPENROUTER_KEY:
        log("WARNING no translation key")
    offset = 0
    pending = {}  # media_group_id -> {"items": [...], "ts": float}
    while True:
        try:
            updates = api("getUpdates", {
                "offset": offset,
                "timeout": 2 if (pending or BATCH_BUFFER) else 25,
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
                if is_ignored_source(msg):
                    log("IGNORE forwarded from ignored/source channel",
                        "chat=" + str((msg.get("forward_from_chat") or msg.get("sender_chat") or {}).get("id")))
                    continue
                text = (msg.get("text") or "").strip()
                if text.startswith("/"):
                    handle_command(msg, text)
                    continue
                if STOP_ALL[0]:
                    continue

                link = extract_post_link(text)
                if link and not media_items(msg) and not is_movie_post(msg):
                    handle_link(msg, link)
                    continue

                if not is_movie_post(msg):
                    send(msg["chat"]["id"],
                         "ဇာတ်ကား post ရဲ့ t.me link ပို့ပါ ဒါမှမဟုတ် "
                         "post ကို forward ပေးပါ။\n/start ကြည့်ပါ။")
                    continue

                # While a link batch is running, buffer everything and
                # release it in source order (see take_ordered_batch).
                if PENDING_LINK.get("chat"):
                    if is_seen(seen_key_for(msg)):
                        _batch_step(PENDING_LINK.get("chat"), 1, skip_word=True)
                        continue
                    BATCH_BUFFER.append({"msg": msg, "ts": time.time()})
                    continue
                if is_seen(seen_key_for(msg)):
                    log("SKIP_DUPLICATE_EARLY", seen_key_for(msg))
                    continue

                group_id = msg.get("media_group_id")
                if group_id:
                    entry = pending.setdefault(
                        group_id, {"items": [], "ts": time.time()})
                    entry["items"].append(msg)
                    entry["ts"] = time.time()
                    continue

                dispatch([msg])

            if STOP_ALL[0]:
                dropped = len(BATCH_BUFFER)
                BATCH_BUFFER.clear()
                if dropped:
                    log("STOP_ALL dropped buffered", dropped)
                if pending:
                    pending.clear()
            if BATCH_BUFFER and (PENDING_LINK.get("abort") or BATCH_STOP[0] or STOP_ALL[0]):
                # /stop: count the buffered posts without posting them.
                dropped = len(BATCH_BUFFER)
                del BATCH_BUFFER[:]
                _batch_step(PENDING_LINK.get("chat"), dropped,
                            stop_word=True)

            if BATCH_BUFFER:
                force = not PENDING_LINK.get("chat")
                for group in take_ordered_batch(force=force):
                    if force:
                        process_messages(group)
                    else:
                        dispatch(group)

            # Flush album buffers after a short quiet period.
            wait = 3.0 if PENDING_LINK.get("chat") else 1.5
            ready = [gid for gid, e in pending.items()
                     if time.time() - e["ts"] >= wait]
            for gid in ready:
                entry = pending.pop(gid)
                dispatch(entry["items"])

            # Expire a link request that never finished forwarding.
            if PENDING_LINK.get("chat") and (
                    time.time() - PENDING_LINK.get("ts", 0) > LINK_TIMEOUT):
                user = PENDING_LINK["chat"]
                seen = int(PENDING_LINK.get("seen") or 0)
                expected = int(PENDING_LINK.get("expected") or 0)
                clear_pending_link()
                send(user, "⌛ အချိန်ကျော်သွားလို့ ရပ်လိုက်တယ် (%d/%d)။ "
                           "ထပ်ပို့ပါ။" % (seen, expected))

            if not rows:
                time.sleep(1)
        except Exception as exc:
            log("LOOP_ERR", type(exc).__name__, str(exc)[:160])
            time.sleep(3)


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        pass
