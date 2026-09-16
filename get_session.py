import asyncio
from pyrogram import Client

API_ID = int(input("Enter your API_ID: "))
API_HASH = input("Enter your API_HASH: ")

async def main():
    async with Client(":memory:", api_id=API_ID, api_hash=API_HASH) as app:
        me = await app.get_me()
        print(f"Logged in as: {me.first_name}")
        session = await app.export_session_string()
        print("\n=== SESSION STRING ===\n")
        print(session)
        print("\n=======================\n")
        print("Render env var SESSION_STRING ထဲမှာ ဒါကို ကူးထည့်ပါ")

asyncio.run(main())