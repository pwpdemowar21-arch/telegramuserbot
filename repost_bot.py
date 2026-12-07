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
import random
import re
import sys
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
    req = urllib.request.Request(API + method, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        # Never echo anything that could contain the token.
        log("TG_HTTP_ERR", exc.code, method, body[:160].replace("\n", " "))
        return {}
    except Exception as exc:
        log("TG_ERR", type(exc).__name__, method)
        return {}


def send(chat_id, text):
    api("sendMessage", {
        "chat_id": chat_id,
        "text": text[:4000],
        "disable_web_page_preview": True,
    })


def clean_source(text):
    """Remove links/mentions before the model sees the caption."""
    text = text or ""
    text = URL_RE.sub(" ", text)
    text = MENTION_RE.sub(" ", text)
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


def _chat_completion(url, key, model, source):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": source},
        ],
        "temperature": 0.7,
        "max_tokens": 1200,
    }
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
    with urllib.request.urlopen(req, timeout=120) as res:
        data = json.loads(res.read().decode("utf-8") or "{}")
    choices = data.get("choices") or []
    if not choices:
        return ""
    return (choices[0].get("message") or {}).get("content", "") or ""


def rewrite_burmese(source):
    source = clean_source(source)
    if not source:
        return ""
    errors = []
    providers = []
    if GROQ_KEY:
        providers.append((
            "groq",
            lambda: _chat_completion(
                "https://api.groq.com/openai/v1/chat/completions",
                GROQ_KEY, GROQ_MODEL, source),
        ))
    if OPENROUTER_KEY:
        providers.append((
            "openrouter",
            lambda: _chat_completion(
                "https://openrouter.ai/api/v1/chat/completions",
                OPENROUTER_KEY, OPENROUTER_MODEL, source),
        ))
    for name, call in providers:
        try:
            raw = call()
            out = clean_burmese(raw)
            if out:
                log("REWRITE_OK", name, "chars=" + str(len(out)))
                return out
            errors.append(name + ":empty")
        except urllib.error.HTTPError as exc:
            errors.append(name + ":http" + str(exc.code))
        except Exception as exc:
            errors.append(name + ":" + type(exc).__name__)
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


def is_movie_post(msg):
    """Only process media posts or forwarded posts, never random DM text."""
    if media_items(msg):
        return True
    if (msg.get("forward_origin") or msg.get("forward_from_chat")
            or msg.get("forward_from")):
        return True
    return False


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


def build_caption(source_text):
    burmese = rewrite_burmese(source_text)
    if not burmese:
        return ""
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
    result = api("sendMediaGroup", {
        "chat_id": TARGET, "media": media,
    })
    if result.get("ok"):
        rows = result.get("result") or []
        return rows[0].get("message_id") if rows else None
    return None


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
    "ဒီ bot ကို movie post တစ်ခု (ပုံ/ဗီဒီယို + caption) forward ပေးပါ။\n"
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
    "/test <စာသား> — ဘာသာပြန်ချက် preview (channel မတင်ဘူး)\n"
    "/test — post forward ပြီး preview ကြည့်"
)


def handle_command(msg, text):
    chat_id = msg["chat"]["id"]
    parts = text.split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""
    if cmd in ("/start", "/help"):
        send(chat_id, HELP)
    elif cmd == "/id":
        send(chat_id, "chat_id=%s\nuser_id=%s\ntarget=%s" % (
            chat_id, (msg.get("from") or {}).get("id"), TARGET))
    elif cmd == "/links":
        send(chat_id, "\n".join(LINKS))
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


def process_messages(messages, preview_only=False):
    messages = sorted(messages, key=lambda m: m.get("message_id", 0))
    first = messages[0]
    chat_id = first["chat"]["id"]
    source = source_caption(first, messages)
    log("PROCESS", "msgs=" + str(len(messages)), "src_chars=" + str(len(source)),
        "user=" + str((first.get("from") or {}).get("id")))
    if not preview_only:
        send(chat_id, "⏳ လက်ခံရပြီ — မြန်မာလို ပြန်ရေးနေတယ်...")
    caption = build_caption(source)
    if not caption:
        send(chat_id, "❌ ဘာသာပြန် မရပါ။ ခဏနေရင် ထပ်စမ်းပါ။")
        return
    if preview_only:
        send(chat_id, "PREVIEW (channel မတင်ရသေးဘူး):\n\n" + caption)
        return
    if not bot_can_post():
        send(chat_id, "❌ ဒီ bot က target channel မှာ admin မဖြစ်သေးပါ။")
        return
    message_id = post_movie(messages, caption)
    if message_id:
        link = target_link(message_id)
        log("POSTED", "msg_id=" + str(message_id))
        send(chat_id, "✅ တင်ပြီးပါပြီ။\n" + (link or ""))
    else:
        log("POST_FAIL")
        send(chat_id, "❌ Channel မှာ တင်မရပါ။ Bot admin right / media ပြန်စစ်ပါ။")


def is_allowed(msg):
    if not ALLOWED_USERS:
        return True
    user_id = (msg.get("from") or {}).get("id")
    return user_id in ALLOWED_USERS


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
                "timeout": 25,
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

                if not is_movie_post(msg):
                    send(msg["chat"]["id"],
                         "Movie post (ပုံ/ဗီဒီယို + caption) ကို forward ပေးပါ။\n"
                         "/start ကြည့်ပါ။")
                    continue

                group_id = msg.get("media_group_id")
                if group_id:
                    entry = pending.setdefault(
                        group_id, {"items": [], "ts": time.time()})
                    entry["items"].append(msg)
                    entry["ts"] = time.time()
                    continue

                process_messages([msg])

            # Flush album buffers after a short quiet period.
            ready = [gid for gid, e in pending.items()
                     if time.time() - e["ts"] >= 1.5]
            for gid in ready:
                entry = pending.pop(gid)
                process_messages(entry["items"])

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
