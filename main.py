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

from pyrogram import Client, filters
from pyrogram.types import Message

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

FILTER_CHANNEL = os.environ.get("FILTER_CHANNEL", "").strip()
GROUPS = [g.strip() for g in os.environ.get("GROUPS", "").split(",") if g.strip()]
DATA_FILE = os.environ.get("DATA_FILE", "filters.json")

URL_PATTERN = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
SEARCH_PREFIX = re.compile(r"^(?:/|!)?movie\s+(.+)$", re.IGNORECASE)

app = Client(
    "movie_filter_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
)


def load_filters():
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "movies" in data:
            return data
        return {"movies": [], "next_id": 1}
    except Exception:
        return {"movies": [], "next_id": 1}


def save_filters(data):
    try:
        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"save_filters: {e}")


def has_url(text):
    return bool(text) and bool(URL_PATTERN.search(text))


def clean_text(text):
    if not text:
        return ""
    cleaned = URL_PATTERN.sub("", text)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def movie_title(message):
    text = message.caption or message.text or ""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if lines:
        return lines[0]
    for attr in ("document", "video", "audio", "animation"):
        obj = getattr(message, attr, None)
        if obj is not None and getattr(obj, "file_name", None):
            return obj.file_name
    return ""


def index_message(data, message):
    title = movie_title(message)
    if not title:
        return False
    chat = str(message.chat.id)
    for m in data.get("movies", []):
        if m.get("chat") == chat and m.get("msg_id") == message.id:
            return False
    rec = {
        "id": data.get("next_id", 1),
        "chat": chat,
        "msg_id": message.id,
        "title": title,
        "text": message.caption or message.text or "",
    }
    data.setdefault("movies", [])
    data["movies"].append(rec)
    data["next_id"] = (data.get("next_id", 1) + 1) % 90000
    data["movies"] = data["movies"][-5000:]
    save_filters(data)
    logger.info(f"Indexed: {title} (id={rec['id']})")
    return True


def find_best(movies, text):
    m = SEARCH_PREFIX.match(text)
    if m:
        kw = m.group(1).strip()
        if not kw:
            return None
        keywords = set(kw.lower().split())
        scored = []
        for rec in movies:
            title_low = rec.get("title", "").lower()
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
        if rec.get("title", "").lower() == low:
            return rec
    return None


async def send_movie(client, chat_id, rec):
    chat = rec.get("chat")
    msg_id = int(rec.get("msg_id", 0))
    try:
        cid = int(chat)
    except (TypeError, ValueError):
        cid = chat

    if rec.get("text"):
        await client.send_message(chat_id, rec["text"])

    try:
        group_messages = await client.get_media_group(cid, msg_id)
    except Exception:
        group_messages = None

    messages = group_messages or [await client.get_messages(cid, msg_id)]
    messages = [m for m in messages if m is not None and getattr(m, "media", None)]
    if not messages:
        return False

    for m in messages:
        if m.document:
            await client.send_document(
                chat_id,
                m.document.file_id,
                file_name=m.document.file_name,
                caption=m.caption,
            )
        elif m.video:
            await client.send_video(
                chat_id,
                m.video.file_id,
                file_name=m.video.file_name,
                caption=m.caption,
                supports_streaming=True,
            )
        elif m.audio:
            await client.send_audio(
                chat_id,
                m.audio.file_id,
                file_name=m.audio.file_name,
                caption=m.caption,
            )
        elif m.photo:
            await client.send_photo(chat_id, m.photo.file_id, caption=m.caption)
        elif m.animation:
            await client.send_animation(chat_id, m.animation.file_id, caption=m.caption)
        elif m.voice:
            await client.send_voice(chat_id, m.voice.file_id, caption=m.caption)
        elif m.video_note:
            await client.send_video_note(chat_id, m.video_note.file_id)
        else:
            await m.copy(chat_id=chat_id)
    return True


HELP_TEXT = (
    "🎬 Movie Filter Bot\n\n"
    "📥 **Admin (Channel):**\n"
    "• Movie post (ပုံ/ဗီဒီယို + စာသား) ကို channel ထဲ ပို့ပါ\n"
    "• Links ပါလာရင် bot က ဖျက်ပြီး စင်တဲ့ post အဖြစ် သိမ်းပေးမယ်\n\n"
    "🔍 **Group ထဲကလူတွေ:**\n"
    "• `movie <နာမည်>` ရိုက်ပြီး ရှာနိုင်ပါတယ်\n"
    "• ဇာတ်ကားနာမည် အတိအကျ ရိုက်ရင်လည်း ရပါတယ်\n"
    "• ⛔ Group ထဲ links ပို့ရင် bot က ဖျက်ပါတယ်\n\n"
    "🔗 **Deep link:**\n"
    "• `t.me/<botusername>?start=<movie>` ဆိုရင် ရှာပေးပါမယ်\n\n"
    "📊 /stats - သိမ်းထားတဲ့ movie အရေအတွက်"
)


@app.on_message(filters.command(["start", "help"]))
async def start_help(_, message: Message):
    args = message.text.split()
    if len(args) > 1:
        keyword = " ".join(args[1:])
        data = load_filters()
        rec = find_best(data.get("movies", []), keyword)
        if rec:
            await send_movie(app, message.chat.id, rec)
            return
        await message.reply_text("⚠️ ဒီဇာတ်ကားကို ရှာမတွေ့ပါဘူး။")
        return
    await message.reply_text(HELP_TEXT)


@app.on_message(filters.command(["stats", "count"]))
async def stats_cmd(_, message: Message):
    if message.from_user and message.from_user.id not in ALLOWED_USERS:
        return
    data = load_filters()
    await message.reply_text(f"📊 သိမ်းထားတဲ့ movie ဦးရေ: **{len(data.get('movies', []))}**")


@app.on_message(filters.chat(FILTER_CHANNEL) & filters.user(ALLOWED_USERS))
async def handle_channel_post(_, message: Message):
    if not (message.media or message.text):
        return

    if message.media_group_id:
        try:
            group = await message._client.get_media_group(message.chat.id, message.id)
        except Exception as e:
            logger.error(f"get_media_group: {e}")
            return
        first = min(group, key=lambda m: m.id)
        if message.id != first.id:
            return
        group = sorted(group, key=lambda x: x.id)
        texts = [m.caption or m.text or "" for m in group]
        data = load_filters()
        if any(has_url(t) for t in texts):
            for m in group:
                try:
                    await m.delete()
                except Exception as e:
                    logger.error(f"album delete: {e}")
            for m in group:
                cap = clean_text(m.caption) if m.caption else None
                try:
                    await resend_clean(FILTER_CHANNEL, m, cap)
                except Exception as e:
                    logger.error(f"album repost: {e}")
        else:
            index_message(data, first)
        return

    data = load_filters()
    text = message.caption or message.text or ""

    if has_url(text):
        try:
            await message.delete()
        except Exception as e:
            logger.error(f"delete: {e}")
        cap = clean_text(text)
        try:
            if message.media:
                await resend_clean(FILTER_CHANNEL, message, cap or None)
            else:
                await app.send_message(FILTER_CHANNEL, cap)
        except Exception as e:
            logger.error(f"repost: {e}")
            return
    else:
        index_message(data, message)


async def resend_clean(chat_id, message, caption):
    if message.document:
        await app.send_document(
            chat_id,
            message.document.file_id,
            file_name=message.document.file_name,
            caption=caption,
        )
    elif message.video:
        await app.send_video(
            chat_id,
            message.video.file_id,
            file_name=message.video.file_name,
            caption=caption,
            supports_streaming=True,
        )
    elif message.audio:
        await app.send_audio(
            chat_id,
            message.audio.file_id,
            file_name=message.audio.file_name,
            caption=caption,
        )
    elif message.photo:
        await app.send_photo(chat_id, message.photo.file_id, caption=caption)
    elif message.animation:
        await app.send_animation(chat_id, message.animation.file_id, caption=caption)
    elif message.voice:
        await app.send_voice(chat_id, message.voice.file_id, caption=caption)
    elif message.video_note:
        await app.send_video_note(chat_id, message.video_note.file_id)
    else:
        await message.copy(chat_id=chat_id)


@app.on_message(
    filters.chat(GROUPS)
    & (filters.text | filters.media)
    & ~filters.command(["start", "help", "stats", "count"])
)
async def group_handler(_, message: Message):
    is_admin = bool(message.from_user and message.from_user.id in ALLOWED_USERS)

    if not is_admin:
        text = message.text or message.caption or ""
        if has_url(text):
            try:
                await message.delete()
            except Exception as e:
                logger.error(f"link delete: {e}")
            try:
                warn = "⛔ Group ထဲမှာ links ပို့လို့မရပါဘူး!"
                await message.reply_text(warn)
            except Exception as e:
                logger.error(f"warn send: {e}")
            return

    text = (message.text or "").strip()
    if not text or len(text) > 100:
        return

    data = load_filters()
    movies = data.get("movies", [])
    if not movies:
        return

    rec = find_best(movies, text)
    if not rec:
        return

    try:
        ok = await send_movie(app, message.chat.id, rec)
        if not ok:
            await message.reply_text("⚠️ ဒီဇာတ်ကားကို ရှာမတွေ့တော့ပါဘူး။")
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


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if not (API_ID and API_HASH and BOT_TOKEN):
        raise SystemExit("API_ID / API_HASH / BOT_TOKEN env vars required")
    if not FILTER_CHANNEL:
        raise SystemExit("FILTER_CHANNEL env var required")
    threading.Thread(target=run_web, daemon=True).start()
    logger.info("Starting Movie Filter Bot...")
    app.run()