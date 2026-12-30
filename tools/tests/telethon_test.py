import asyncio
import logging

from telethon import TelegramClient
from telethon.tl.functions.account import UpdateUsernameRequest

logging.basicConfig(level=logging.INFO)

# Remember to use your own values from my.telegram.org for a REAL Telegram
# connection - for velkryn these aren't checked, so any values work.
api_id = 12345
api_hash = "0123456789abcdef0123456789abcdef"

# A named (file-based) session, so the login is remembered between runs -
# velkryn now has real persistent accounts backed by velkryn/db.py,
# instead of always pretending you're already logged in as a fixed dummy
# user. Delete velkryn_session.session to "log out" and register a
# different phone number.
client = TelegramClient(session="velkryn_session", api_id=api_id, api_hash=api_hash)


async def main():
    # There is no real SMS provider hooked up. Whatever phone number you
    # enter here, the login code will simply be printed to the SERVER's
    # own console (see auth.sendCode in velkryn/__main__.py) - go read it
    # from there and type it in when prompted.
    await client.start()

    me = await client.get_me()
    print("\nLogged in as:")
    print(me.stringify())

    # --- pick a username (optional) ---
    if not me.username:
        username = input(
            "\nNo username set yet - pick one now (blank to skip): "
        ).strip()
        if username:
            me = await client(UpdateUsernameRequest(username))
            print("Username set to:", me.username)

    # --- send a DM to another account registered on this same server ---
    peer_username = input(
        "\nUsername of another account on this server to DM (blank to skip): "
    ).strip()
    if peer_username:
        text = input("Message text [Привет из velkryn!]: ").strip() or "Привет из velkryn!"
        await client.send_message(peer_username, text)
        print(f"Sent to @{peer_username}: {text}")

        history = await client.get_messages(peer_username, limit=10)
        print("\nLast messages in this chat:")
        for m in reversed(list(history)):
            who = "me" if m.out else f"@{peer_username}"
            print(f"  {who}: {m.text}")

    # --- dialogs list ---
    print("\nYour dialogs:")
    async for dialog in client.iter_dialogs():
        print(f"  {dialog.name}: {dialog.message.text if dialog.message else ''}")


with client:
    client.loop.run_until_complete(main())
