"""
Quick two-account smoke test for velkryn's group chat support.

Usage: run velkryn (python3 -m velkryn) in one terminal, then in another:

    cd velkryn  (repo root, next to telethon_test.py)
    python3 group_chat_test.py

It logs in TWO separate accounts (session files "gc_test_a"/"gc_test_b" -
delete them to start over), has account A create a group chat and invite B,
both sides exchange messages, and a few more group RPCs get exercised
(rename, getFullChat, removing a member). Everything is printed so you can
eyeball that it actually round-trips instead of erroring out.

Like telethon_test.py: there's no real SMS, so when prompted for a login
code, go read it off velkryn's own server console.
"""

import asyncio
import logging

from telethon import TelegramClient
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.messages import (
    AddChatUserRequest,
    CreateChatRequest,
    DeleteChatUserRequest,
    EditChatTitleRequest,
    GetFullChatRequest,
)

logging.basicConfig(level=logging.WARNING)  # quiet by default; flip to INFO if something's off

api_id = 12345
api_hash = "0123456789abcdef0123456789abcdef"


async def login(session: str, label: str) -> TelegramClient:
    client = TelegramClient(session=session, api_id=api_id, api_hash=api_hash)
    await client.start()
    me = await client.get_me()
    if not me.username:
        uname = input(f"[{label}] no username set yet, pick one (e.g. gc_test_{label.lower()}): ").strip()
        if uname:
            await client(UpdateUsernameRequest(uname))
            me = await client.get_me()
    print(f"[{label}] logged in as {me.first_name} (@{me.username}, id={me.id})")
    return client


async def dump_history(client: TelegramClient, chat, label: str) -> None:
    print(f"[{label}] history:")
    async for msg in client.iter_messages(chat, limit=20, reverse=True):
        who = "me" if msg.out else f"user#{msg.sender_id}"
        text = msg.text if msg.text else f"<service: {msg.action.__class__.__name__}>" if msg.action else "<?>"
        print(f"    #{msg.id} {who}: {text}")


async def dump_dialogs(client: TelegramClient, label: str) -> None:
    print(f"[{label}] dialogs:")
    async for d in client.iter_dialogs():
        kind = "group" if d.is_group else "user"
        print(f"    [{kind}] {d.name}: {d.message.text if d.message else ''}")


async def main():
    client_a = await login("gc_test_a", "A")
    client_b = await login("gc_test_b", "B")

    me_a = await client_a.get_me()
    me_b = await client_b.get_me()

    # --- A creates a group and invites B by username ---
    print("\n== createChat ==")
    result = await client_a(CreateChatRequest(users=[me_b.username], title="Velkryn Test Group"))
    chat = result.updates.chats[0]
    print(f"[A] created chat id={chat.id} title={chat.title!r} members={chat.participants_count}")

    # --- both sides send a message ---
    print("\n== sendMessage (A -> group) ==")
    await client_a.send_message(chat, "Привет, группа!")

    print("\n== sendMessage (B -> group) ==")
    await client_b.send_message(chat, "И тебе привет!")

    # --- history from both sides ---
    print()
    await dump_history(client_a, chat, "A")
    await dump_history(client_b, chat, "B")

    # --- dialogs list should now include the group for both ---
    print()
    await dump_dialogs(client_a, "A")
    await dump_dialogs(client_b, "B")

    # --- rename ---
    print("\n== editChatTitle ==")
    await client_a(EditChatTitleRequest(chat_id=chat.id, title="Velkryn Test Group (renamed)"))
    full = await client_a(GetFullChatRequest(chat_id=chat.id))
    print(f"[A] getFullChat -> title={full.chats[0].title!r} participants={len(full.full_chat.participants.participants)}")

    # --- remove B, confirm they drop out of the participant list ---
    print("\n== deleteChatUser (kick B) ==")
    await client_a(DeleteChatUserRequest(chat_id=chat.id, user_id=me_b.username))
    full = await client_a(GetFullChatRequest(chat_id=chat.id))
    print(f"[A] participants after kick: {len(full.full_chat.participants.participants)}")

    # --- add B back, just to prove addChatUser works too ---
    print("\n== addChatUser (re-add B) ==")
    await client_a(AddChatUserRequest(chat_id=chat.id, user_id=me_b.username, fwd_limit=0))
    full = await client_a(GetFullChatRequest(chat_id=chat.id))
    print(f"[A] participants after re-add: {len(full.full_chat.participants.participants)}")

    print("\nDone. If nothing above raised and the counts/messages look right, group chats work.")

    await client_a.disconnect()
    await client_b.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
