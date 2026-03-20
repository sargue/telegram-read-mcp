#!/usr/bin/env python3
"""First-time Telegram login to create a session file.

Run this interactively once. It will prompt for your phone number
and verification code, then save a .session file for the server.
"""

import asyncio
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient

load_dotenv()


async def login():
    api_id = os.environ.get("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH")
    session_path = os.environ.get("TG_SESSION_PATH", "telegram_read_mcp")

    if not api_id or not api_hash:
        print("Error: TG_API_ID and TG_API_HASH must be set in .env or environment.")
        print("Get them from https://my.telegram.org")
        sys.exit(1)

    client = TelegramClient(session_path, int(api_id), api_hash)
    await client.start()
    me = await client.get_me()
    print(f"Logged in as: {me.first_name} (@{me.username})")
    print(f"Session saved to: {session_path}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(login())
