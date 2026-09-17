import os
import re
import asyncio
import logging
from flask import Flask
import threading
from pyrogram import Client, filters
from pyrogram.types import Message

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

API_ID = int(os.environ.get("API_ID", 0))
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")

raw_users = os.environ.get("ALLOWED_USERS", "")
ALLOWED_USERS = [int(u.strip()) for u in raw_users.split(",") if u.strip()] if raw_users else []

if not API_ID or not API_HASH or not SESSION_STRING:
    raise ValueError("API_ID, API_HASH, SESSION_STRING must be set")

app = Client(":memory:", api_id=API_ID, api_hash=API_HASH, session_string=SESSION_STRING)

web = Flask(__name__)

@web.route("/")
def index():
    return "Bot is running 24/7..."

@web.route("/health")
def health():
    return "OK"

def extract_links(text):
    if not text:
        return []
    patterns = [
        r'https?://[^\s<>"]+',
        r'www\.[^\s<>"]+',
    ]
    links = []
    for pattern in patterns:
        links.extend(re.findall(pattern, text))
    return list(set(links))


def is_media_link(url):
    media_ext = ['.mp4', '.mkv', '.avi', '.mov', '.mp3', '.zip', '.rar']
    download_kw = ['download', 'dl', 'mega', 'drive', 'mediafire', 'terabox',
                    'gofile', 'streamtape', 'pixeldrain', 'streamable']
    url_lower = url.lower()
    return any(ext in url_lower for ext in media_ext) or any(kw in url_lower for kw in download_kw)


def parse_tg_link(url):
    match = re.search(r't\.me/([^/]+)/(\d+)', url)
    if match:
        return match.group(1), int(match.group(2))
    match = re.search(r't\.me/c/(\d+)/(\d+)', url)
    if match:
        return match.group(1), int(match.group(2))
    return None, None


def get_channel_messages_bot(target, message_id, limit=5):
    try:
        msgs = asyncio.get_event_loop().run_until_complete(
            _get_messages(target, message_id, limit)
        )
        return msgs
    except RuntimeError:
        return []


async def _get_messages(target, message_id, limit=5):
    messages = []
    async for msg in app.get_chat_history(target, limit=limit):
        if msg.id >= message_id:
            messages.append(msg)
        if msg.id < message_id - limit:
            break
    return messages


def extract_text_links(msg):
    links = []
    text = msg.text or msg.caption or ""
    links.extend(extract_links(text))

    if msg.entities:
        for entity in msg.entities:
            if entity.type == "url":
                url = text[entity.offset:entity.offset + entity.length]
                links.append(url)
            elif entity.type == "text_link":
                links.append(entity.url)

    return list(set(links))


@app.on_message(filters.command("start"))
async def start(client, message: Message):
    await message.reply_text(
        "🎬 Movie Link Bot\n\n"
        "Private channel/post link ပို့ပါ\n"
        "ငါ download links ထုတ်ပေးမယ်\n\n"
        "Usage: https://t.me/channel/123"
    )


@app.on_message(filters.command("help"))
async def help_cmd(client, message: Message):
    await message.reply_text(
        "📌 How to use:\n\n"
        "1. Private channel/discussion ထဲက post link ကူးပါ\n"
        "2. Bot ဆီပို့ပါ\n"
        "3. Movie ကို မင်းဆီ forward ပို့ပေးမယ် + download links တွေပါ ထုတ်ပေးမယ်\n\n"
        "⚠️ Note: Bot account က channel ထဲ ဝင်ထားရမယ်"
    )


@app.on_message(filters.text & ~filters.command(["start", "help"]))
async def handle_message(client, message: Message):
    user_id = message.from_user.id

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await message.reply_text("❌ Access denied.")
        return

    text = message.text
    links = extract_links(text)

    if not links:
        await message.reply_text("Link မတွေ့ဘူး။ Post link ထည့်ပါ။")
        return

    await message.reply_text("⏳ Processing...")

    found_links = []
    found_media = []

    for link in links:
        if "t.me" in link:
            channel, msg_id = parse_tg_link(link)
            if channel and msg_id:
                target = None
                try:
                    if channel.isdigit():
                        target = int(f"-100{channel}")
                        await client.get_chat(target)
                    else:
                        target = channel
                        await client.get_chat(target)
                except Exception:
                    try:
                        target = int(channel)
                        await client.get_chat(target)
                    except Exception as e:
                        logger.error(f"Chat not found: {e}")
                        continue

                msgs = await _get_messages(target, msg_id, limit=5)
                for msg in msgs:
                    if msg.id < msg_id - 5:
                        continue
                    msg_links = extract_text_links(msg)
                    for l in msg_links:
                        if is_media_link(l):
                            found_links.append(l)

                    if msg.media:
                        found_media.append(msg)
        elif is_media_link(link):
            found_links.append(link)

    found_links = list(set(found_links))

    forwarded = 0
    for msg in found_media:
        try:
            await msg.copy(chat_id=message.from_user.id)
            forwarded += 1
        except Exception as e:
            logger.error(f"Forward failed: {e}")

    if found_links and forwarded:
        result = "✅ Media forwarded + Download links:\n\n"
        for i, link in enumerate(found_links, 1):
            result += f"{i}. {link}\n"
        await message.reply_text(result)
    elif forwarded:
        await message.reply_text(f"✅ Movie {forwarded} ခု ပို့လိုက်ပြီ! (Download links မတွေ့ပါ)")
    elif found_links:
        result = "✅ Download links:\n\n"
        for i, link in enumerate(found_links, 1):
            result += f"{i}. {link}\n"
        await message.reply_text(result)
    else:
        await message.reply_text(
            "❌ Download links ရှာမတွေ့ဘူး\n\n"
            "Possible reasons:\n"
            "1. Bot account channel ထဲ မဝင်ရသေးဘူး\n"
            "2. Link မှားနေတယ်\n"
            "3. Post ထဲမှာ download link မပါဘူး"
        )


def run_web():
    port = int(os.environ.get("PORT", 10000))
    web.run(host="0.0.0.0", port=port)


def run_bot():
    print("Starting userbot...")
    app.run()


if __name__ == "__main__":
    t = threading.Thread(target=run_web, daemon=True)
    t.start()
    run_bot()