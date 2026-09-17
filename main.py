import os
import re
import asyncio

# Fix for Python 3.14: Pyrogram needs an event loop before import
try:
    asyncio.get_event_loop()
except RuntimeError:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

import logging
import traceback
from flask import Flask
import threading
from pyrogram import Client, filters
from pyrogram.types import Message

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

API_ID = int(os.environ.get("API_ID", 0))
API_HASH = os.environ.get("API_HASH", "")
SESSION_STRING = os.environ.get("SESSION_STRING", "")

raw_users = os.environ.get("ALLOWED_USERS", "")
ALLOWED_USERS = [int(u.strip()) for u in raw_users.split(",") if u.strip()] if raw_users else []

print("=" * 50)
print("🎬 MOVIE BOT - STARTING (မြန်မာ)")
print("=" * 50)
print(f"API_ID ပါ ဒါ :  {'OK' if API_ID else 'မရှိပါ!'}")
print(f"API_HASH ပါ ဒါ : {'OK' if API_HASH else 'မရှိပါ!'}")
print(f"SESSION_STRING ပါ ဒါ : {'OK' if SESSION_STRING else 'မရှိပါ!'}")
print(f"ALLOWED_USERS : {ALLOWED_USERS if ALLOWED_USERS else 'အားလုံးခွင့်ပြု'}")

if not API_ID or not API_HASH or not SESSION_STRING:
    print("❌ ခုလို ထည့်ပါ:")
    print("   API_ID = 123456 (မင်းရဲ့အကောင့် ID)")
    print("   API_HASH = abcdef (မင်းရဲ့ HASH)")
    print("   SESSION_STRING = 1BVts... (get_session.py ကရလာတဲ့ string)")
    raise SystemExit("အရေးကြီး: API_ID, API_HASH, SESSION_STRING env vars မထည့်ရသေးပါ!")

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
    match = re.search(r't\.me/c/(\d+)/(\d+)', url)
    if match:
        return match.group(1), int(match.group(2))
    match = re.search(r't\.me/([^/]+)/(\d+)', url)
    if match:
        return match.group(1), int(match.group(2))
    return None, None


async def _get_messages(target, message_id, limit=5):
    messages = []
    try:
        msg = await app.get_messages(target, message_ids=message_id)
        if msg and msg.id:
            messages.append(msg)
            if getattr(msg, "media_group_id", None):
                try:
                    group = await app.get_media_group(target, message_id)
                    for m in group:
                        if m.id not in [x.id for x in messages]:
                            messages.append(m)
                except Exception as e:
                    logger.error(f"Media group ရှာမရ: {e}")
    except Exception as e:
        logger.error(f"get_messages error: {e}")
    if not messages:
        try:
            async for m in app.get_chat_history(target, offset_id=message_id + 1, limit=limit * 2):
                if m.id < message_id - limit:
                    break
                messages.append(m)
        except Exception as e:
            logger.error(f"History error: {e}")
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
        "🎬 Movie Bot - မင်္ဂလာပါ!\n\n"
        "⬇️ ဒီလို အသုံးပြုပါ:\n"
        "1. Channel/group ထဲက movie post ကိုဖွင့်ပါ\n"
        "2. ⋮ → Copy Message Link နှိပ်ပါ\n"
        "3. ဒီကို ပြန်ပို့လိုက်ပါ\n"
        "4. Movie ကို မင်းဆီ ပို့ပေးပါမယ် 🎬\n\n"
        "Hilp အတွက် /help နှိပ်ပါ"
    )


@app.on_message(filters.command("help"))
async def help_cmd(client, message: Message):
    await message.reply_text(
        "📖 အသုံးပြုနည်း:\n\n"
        "⬇️ Post link ပို့ပုံ:\n"
        "• Channel ထဲက movie post ကိုဖွင့်ပါ\n"
        "• ⋮ (3 dots) → Copy Message Link\n"
        "• ဒီကို Paste ပြီး ပို့ပါ\n\n"
        "ကိုယ့်ဘာသာ ရမယ့်အရာ:\n"
        "• Movie/Video ကို မင်းဆီ forward ပို့ပေးမယ် 🎬\n"
        "• Download links ရှိရင် ထုတ်ပေးမယ် 🔗\n\n"
        "⚠️ မှတ်ချက်:\n"
        "• Account က channel ထဲ member ဖြစ်နေရမယ်\n"
        "• Forward ပိတ်ထား post ဆို video copy လို့မရဘူး\n"
        "• Link ထည့်ထားရင်တော့ link ရလာမယ်"
    )


def get_origin(msg):
    try:
        origin = msg.forward_origin
        if origin and hasattr(origin, "chat") and hasattr(origin, "message_id"):
            return origin.chat.id, origin.message_id
    except Exception:
        pass
    if getattr(msg, "forward_from_chat", None) and getattr(msg, "forward_from_message_id", None):
        return msg.forward_from_chat.id, msg.forward_from_message_id
    return None, None


async def copy_media_with_name(msg, user_id):
    client = msg._client
    caption = msg.caption or ""

    if msg.document:
        await client.send_document(
            user_id,
            msg.document.file_id,
            file_name=msg.document.file_name,
            caption=caption,
        )
        return True
    if msg.video:
        await client.send_video(
            user_id,
            msg.video.file_id,
            file_name=msg.video.file_name,
            caption=caption,
        )
        return True
    if msg.audio:
        await client.send_audio(
            user_id,
            msg.audio.file_id,
            file_name=msg.audio.file_name,
            caption=caption,
        )
        return True
    if msg.animation:
        await client.send_animation(
            user_id,
            msg.animation.file_id,
            caption=caption,
        )
        return True
    if msg.voice:
        await client.send_voice(user_id, msg.voice.file_id, caption=caption)
        return True
    if msg.video_note:
        await client.send_video_note(user_id, msg.video_note.file_id)
        return True
    if msg.photo:
        await client.send_photo(user_id, msg.photo.file_id, caption=caption)
        return True
    await msg.copy(chat_id=user_id)
    return True


async def copy_with_fallback(msg, user_id):
    errors = []
    try:
        await copy_media_with_name(msg, user_id)
        return True, errors
    except Exception as e:
        errors.append(str(e))
        logger.error(f"Copy failed: {e}")

    if hasattr(msg, "_client"):
        orig_chat, orig_msg_id = get_origin(msg)
        if orig_chat and orig_msg_id:
            try:
                orig_msg = await msg._client.get_messages(orig_chat, message_ids=orig_msg_id)
                if orig_msg and orig_msg.id:
                    await copy_media_with_name(orig_msg, user_id)
                    return True, errors
            except Exception as e:
                errors.append(str(e))
                logger.error(f"Original copy failed: {e}")

    return False, errors


@app.on_message(filters.text & ~filters.command(["start", "help"]))
async def handle_message(client, message: Message):
    user_id = message.from_user.id

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await message.reply_text("❌ ဒီ bot ကို သုံးခွင့်မရှိပါ။")
        return

    text = message.text
    links = extract_links(text)

    if not links:
        await message.reply_text("🔗 Link မတွေ့ဘူး။ Movie post link ပို့ပါ။")
        return

    await message.reply_text("⏳ ရှာနေပါပြီ... ခဏစောင့်ပါ")

    found_links = []
    found_media = []
    chat_errors = []

    for link in links:
        if "t.me" in link or "telegram.me" in link:
            channel, msg_id = parse_tg_link(link)
            if channel and msg_id:
                target = None
                chat_ok = False
                try:
                    if channel.isdigit():
                        target = int(f"-100{channel}")
                        await client.get_chat(target)
                    else:
                        target = channel
                        await client.get_chat(target)
                    chat_ok = True
                except Exception:
                    pass
                if not chat_ok:
                    try:
                        target = int(channel)
                        await client.get_chat(target)
                        chat_ok = True
                    except Exception as e:
                        chat_errors.append(f"Channel/Group ({channel}) ဝင်လို့မရ: {e}")
                        logger.error(f"Chat not found: {e}")
                        continue

                try:
                    msgs = await _get_messages(target, msg_id, limit=5)
                except Exception as e:
                    chat_errors.append(f"Message ရှာဖို့မရ: {e}")
                    logger.error(f"Message ရှာဖို့မရ: {e}")
                    continue

                for msg in msgs:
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
    failed_forward = 0
    copy_errors = []
    for msg in found_media:
        ok, errs = await copy_with_fallback(msg, message.from_user.id)
        if ok:
            forwarded += 1
        else:
            failed_forward += 1
            copy_errors.extend(errs)

    parts = []
    if forwarded:
        parts.append(f"🎬 Movie {forwarded} ခု ပို့လိုက်ပြီ!")
    if failed_forward:
        parts.append(f"❌ {failed_forward} ခု copy မရဘူး")
        if copy_errors:
            parts.append("✔ Error အသေးစိတ်:\n- " + "\n- ".join(copy_errors[:3]))

    if found_links:
        parts.append("\n🔗 Download links:\n")
        for i, link in enumerate(found_links, 1):
            parts.append(f"{i}. {link}")

    if parts:
        await message.reply_text("\n".join(parts))
    elif chat_errors:
        await message.reply_text(
            "❌ Channel/Group ထဲဝင်လို့မရဘူး\n\n"
            + "\n".join(chat_errors)
            + "\n\n💡 ဖြေရှင်းနည်း: မင်း account က အဲ့ channel/group ထဲ member ဖြစ်နေလား အရင်စစ်ပါ။"
        )
    else:
        await message.reply_text(
            "❌ ဘာမှ မတွေ့ဘူး\n\n"
            "ဖြစ်နိုင်တဲ့ အကြောင်းရင်းတွေ:\n"
            "1️⃣ Account က channel ထဲ မဝင်ရသေးဘူး\n"
            "2️⃣ Link မှားနေတယ်\n"
            "3️⃣ Forward/copy ပိတ်ထားတဲ့ post\n"
            "4️⃣ Post ထဲမှာ link မပါဘူး"
        )


def run_web():
    port = int(os.environ.get("PORT", 10000))
    print(f"🌐 Web server စတင်နေပြီ (port {port})")
    try:
        web.run(host="0.0.0.0", port=port)
    except Exception as e:
        print(f"🌐 Web server error: {e}")


def run_bot():
    print("🤖 Bot log in လုပ်နေပါပြီ...")
    try:
        app.run()
    except Exception:
        print("=" * 50)
        print("❌ BOT START မအောင်မြင်ပါ! Error ဒီမှာ:\n")
        traceback.print_exc()
        print("=" * 50)


if __name__ == "__main__":
    print("🔄 Bot စတင်နေပါပြီ...")
    t = threading.Thread(target=run_web, daemon=True)
    t.start()
    run_bot()