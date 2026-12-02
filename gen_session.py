# Ek baar apne PC/Termux pe chalao, jo SESSION_STRING mile use host ke env vars me daalo.
from telethon.sync import TelegramClient
from telethon.sessions import StringSession

api_id = int(input("API_ID: "))
api_hash = input("API_HASH: ").strip()
with TelegramClient(StringSession(), api_id, api_hash) as c:
    print("\nSESSION_STRING (kisi ko mat dena):\n")
    print(c.session.save())
