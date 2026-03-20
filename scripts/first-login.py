#!/usr/bin/env python3
"""First-time Telegram login to create a session file.

Run this interactively once. It will prompt for your phone number
and verification code, then save a .session file for the server.
"""

import asyncio
import getpass
import logging
import os
import sys

from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

load_dotenv()

logging.basicConfig(level=logging.INFO)


async def login_qr(client, session_path):
    """Login by scanning a QR code with the Telegram mobile app."""
    import qrcode

    print("Scan this QR code with Telegram on your phone:")
    print("  Phone app > Settings > Devices > Link Desktop Device")
    print()

    qr_login = await client.qr_login()

    # Print QR code in terminal
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L)
    qr.add_data(qr_login.url)
    qr.print_ascii(invert=True)

    try:
        # Wait for the user to scan (timeout 120s, recreate QR if expired)
        while True:
            try:
                await qr_login.wait(timeout=30)
                break
            except asyncio.TimeoutError:
                print("\nQR code expired, generating a new one...\n")
                await qr_login.recreate()
                qr = qrcode.QRCode(
                    error_correction=qrcode.constants.ERROR_CORRECT_L
                )
                qr.add_data(qr_login.url)
                qr.print_ascii(invert=True)
    except SessionPasswordNeededError:
        print("\n2FA password required.")
        password = getpass.getpass("Enter your 2FA password: ")
        await client.sign_in(password=password)


async def login_code(client, session_path):
    """Login with phone number + code + optional 2FA."""
    await client.start(
        phone=lambda: input("Enter your phone number (e.g. +34...): "),
        code_callback=lambda: input("Enter the login code: "),
        password=lambda: getpass.getpass("Enter your 2FA password: "),
    )


async def login():
    api_id = os.environ.get("TG_API_ID")
    api_hash = os.environ.get("TG_API_HASH")
    session_path = os.environ.get("TG_SESSION_PATH", "telegram_read_mcp")

    if not api_id or not api_hash:
        print("Error: TG_API_ID and TG_API_HASH must be set in .env or environment.")
        print("Get them from https://my.telegram.org")
        sys.exit(1)

    print(f"Session path: {session_path}")

    client = TelegramClient(session_path, int(api_id), api_hash)
    await client.connect()

    if await client.is_user_authorized():
        print("Already authorized!")
    else:
        print()
        print("Login methods:")
        print("  1. QR code (scan with phone — recommended)")
        print("  2. Phone number + code")
        choice = input("Choose [1/2]: ").strip()

        if choice == "2":
            await client.disconnect()
            client = TelegramClient(session_path, int(api_id), api_hash)
            await login_code(client, session_path)
        else:
            await login_qr(client, session_path)

    me = await client.get_me()
    print(f"\nLogged in as: {me.first_name} (@{me.username})")
    print(f"Session saved to: {session_path}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(login())
