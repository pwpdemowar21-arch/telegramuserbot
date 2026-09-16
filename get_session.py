import asyncio
import os
import time
import tempfile
from pyrogram import Client

# Time skew workaround: local clock is ~60s ahead of Telegram server time.
# Telegram rejects msg_id that are too far in the future (error 17).
import pyrogram.session.internals.msg_id as _msg_id

_offset = -60  # adjust if your clock skew differs
_orig_time = time.time

def _patched_time():
    return _orig_time() + _offset

_msg_id.time.time = _patched_time

API_ID = int(input("Enter your API_ID: "))
API_HASH = input("Enter your API_HASH: ")

session_path = os.path.join(tempfile.gettempdir(), "tg_session_export")

async def main():
    async with Client(session_path, api_id=API_ID, api_hash=API_HASH) as app:
        me = await app.get_me()
        print(f"Logged in as: {me.first_name}")
        session = await app.export_session_string()
        print("\n=== SESSION STRING ===\n")
        print(session)
        print("\n=======================\n")
        print("Render env var SESSION_STRING ထဲမှာ ဒါကို ကူးထည့်ပါ")

asyncio.run(main())