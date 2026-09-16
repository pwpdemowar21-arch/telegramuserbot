import re
import logging
import requests
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes
from config import BOT_TOKEN, ALLOWED_USERS

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def extract_links(text):
    patterns = [
        r'https?://[^\s<>"]+',
        r'www\.[^\s<>"]+',
        r't\.me/[^\s<>"]+',
    ]
    links = []
    for pattern in patterns:
        links.extend(re.findall(pattern, text))
    return list(set(links))


def get_tg_content(url):
    try:
        resp = requests.get(f"https://t.me/{url.split('t.me/')[-1]}", timeout=10)
        if resp.status_code == 200:
            return resp.text
        return None
    except Exception as e:
        logger.error(f"Error fetching: {e}")
        return None


def extract_download_links(html):
    links = []
    patterns = [
        r'href="(https?://[^"]*(?:download|dl|mega|drive|mediafire|terabox|gofile|streamtape|pixeldrain)[^"]*)"',
        r'(https?://[^\s<>"]*(?:\.mp4|\.mkv|\.avi|\.mp3|\.zip)[^\s<>"]*)',
    ]
    for pattern in patterns:
        links.extend(re.findall(pattern, html, re.IGNORECASE))
    return list(set(links))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Movie Link Bot 🎬\n\n"
        "Post link ပို့ပါ - ငါ download links ထုတ်ပေးမယ်\n\n"
        "Usage: Post link ကို message ထဲမှာ ထည့်ပြီး ပို့ပါ\n"
        "Example: https://t.me/channel/123"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id

    if ALLOWED_USERS and user_id not in ALLOWED_USERS:
        await update.message.reply_text("Access denied.")
        return

    text = update.message.text or ""
    links = extract_links(text)

    if not links:
        await update.message.reply_text("Link မတွေ့ဘူး။ Post link ထည့်ပါ။")
        return

    await update.message.reply_text("Processing...")

    found_links = []
    for link in links:
        if "t.me" in link:
            content = get_tg_content(link)
            if content:
                dl = extract_download_links(content)
                found_links.extend(dl)
        elif any(ext in link.lower() for ext in [".mp4", ".mkv", ".avi", ".mp3"]):
            found_links.append(link)

    found_links = list(set(found_links))

    if found_links:
        result = "Download links:\n\n"
        for i, link in enumerate(found_links, 1):
            result += f"{i}. {link}\n"
        await update.message.reply_text(result)
    else:
        await update.message.reply_text("Download links ရှာမတွေ့ဘူး။ Post link ကို ပြန်စစ်ပါ။")


async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.error(f"Error: {context.error}")


def main():
    if BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        print("Please set BOT_TOKEN in config.py")
        return

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(error_handler)

    print("Bot started...")
    app.run_polling()


if __name__ == "__main__":
    main()
