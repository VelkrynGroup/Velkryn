"""
Two-account smoke test for velkryn's channel/supergroup support, focused
on the broadcast-channel write restriction: only the owner (creator) can
post; regular members can read but get ChatWriteForbiddenError if they try
to send. Along the way it also exercises invite, promote-to-admin (which
lifts the write restriction), rename, getFullChannel and getParticipants.

Usage: run velkryn (python3 -m velkryn) in one terminal, then in another:

    cd velkryn  (repo root, next to telethon_test.py / group_chat_test_new.py)
    python3 telethon_channels_test.py

It reuses the same two accounts as group_chat_test_new.py (session files
"gc_test_a"/"gc_test_b" - delete them to start over). Like the other test
scripts, there's no real SMS, so when prompted for a login code, go read
it off velkryn's own server console.
"""

import asyncio
import logging

from telethon import TelegramClient
from telethon.errors import ChatWriteForbiddenError
from telethon.tl.functions.account import UpdateUsernameRequest
from telethon.tl.functions.channels import (
    CreateChannelRequest,
    EditAdminRequest,
    EditTitleRequest,
    GetFullChannelRequest,
    GetParticipantsRequest,
    InviteToChannelRequest,
)
from telethon.tl.types import ChannelParticipantsRecent, ChatAdminRights

logging.basicConfig(level=logging.WARNING)  # quiet by default; flip to INFO if something's off

api_id = 12345
api_hash = "0123456789abcdef0123456789abcdef"


async def login(session: str, label: str) -> TelegramClient:
    client = TelegramClient(session=session, api_id=api_id, api_hash=api_hash)
    await client.start()
    me = await client.get_me()
    if not me.username:
        default_uname = f"gc_test_{label.lower()}"
        uname = input(f"[{label}] no username set yet, pick one (e.g. {default_uname}): ").strip()
        if not uname:
            # Blank input (common over some terminals/Termux) would silently
            # leave the username unset, which later breaks InviteToChannelRequest
            # (it needs a username or a previously-seen peer to resolve users[]).
            uname = default_uname
            print(f"[{label}] no input received, defaulting to @{uname}")
        await client(UpdateUsernameRequest(uname))
        me = await client.get_me()
        if not me.username:
            raise RuntimeError(
                f"[{label}] failed to set a username (still None after UpdateUsernameRequest) - "
                "this account needs one so the other account can resolve/invite it."
            )
    print(f"[{label}] logged in as {me.first_name} (@{me.username}, id={me.id})")
    return client


async def dump_history(client: TelegramClient, chat, label: str) -> None:
    print(f"[{label}] history:")
    async for msg in client.iter_messages(chat, limit=20, reverse=True):
        who = "me" if msg.out else f"user#{msg.sender_id}"
        text = msg.text if msg.text else f"<service: {msg.action.__class__.__name__}>" if msg.action else "<?>"
        print(f"    #{msg.id} {who}: {text}")


async def main():
    client_a = await login("gc_test_a", "A")  # will be the channel owner
    client_b = await login("gc_test_b", "B")  # a regular (non-admin) member

    me_a = await client_a.get_me()
    me_b = await client_b.get_me()

    # --- A creates a broadcast channel ---
    print("\n== channels.createChannel (broadcast) ==")
    result = await client_a(
        CreateChannelRequest(title="Velkryn Test Channel", about="smoke test", broadcast=True)
    )
    channel = result.chats[0]
    print(f"[A] created channel id={channel.id} title={channel.title!r} broadcast={channel.broadcast}")

    # --- A invites B ---
    print("\n== channels.inviteToChannel ==")
    if not me_b.username:
        raise RuntimeError("[B] has no username set - can't be resolved for InviteToChannelRequest")
    await client_a(InviteToChannelRequest(channel=channel, users=[me_b.username]))
    full = await client_a(GetFullChannelRequest(channel=channel))
    print(f"[A] participants after invite: {full.full_chat.participants_count}")

    # --- owner (A) posts - should succeed ---
    print("\n== sendMessage (A, owner -> channel) ==")
    await client_a.send_message(channel, "Официальный пост от владельца")
    print("[A] sent OK")

    # --- non-admin member (B) tries to post - should be rejected ---
    print("\n== sendMessage (B, regular member -> channel) ==")
    try:
        await client_b.send_message(channel, "А можно и я напишу?")
        print("[B] !!! message went through - write restriction is NOT working !!!")
    except ChatWriteForbiddenError:
        print("[B] got ChatWriteForbiddenError, as expected - only the owner can post")

    # --- history should only show A's message ---
    print()
    await dump_history(client_a, channel, "A")
    await dump_history(client_b, channel, "B")

    # --- participants list ---
    print("\n== channels.getParticipants ==")
    participants = await client_a.get_participants(channel, filter=ChannelParticipantsRecent())
    for p in participants:
        print(f"    user#{p.id} @{p.username}")

    # --- promote B to admin, then B's write should start working ---
    print("\n== channels.editAdmin (promote B) ==")
    await client_a(
        EditAdminRequest(
            channel=channel,
            user_id=me_b.username,
            admin_rights=ChatAdminRights(post_messages=True, other=True),
            rank="editor",
        )
    )
    print("[B] sendMessage after promotion:")
    await client_b.send_message(channel, "Теперь я админ и тоже могу писать")
    print("[B] sent OK")

    await dump_history(client_a, channel, "A")

    # --- rename, just to prove editTitle round-trips too ---
    print("\n== channels.editTitle ==")
    await client_a(EditTitleRequest(channel=channel, title="Velkryn Test Channel (renamed)"))
    full = await client_a(GetFullChannelRequest(channel=channel))
    print(f"[A] getFullChannel -> title={full.chats[0].title!r} participants={full.full_chat.participants_count}")

    print(
        "\nDone. If B's first send raised ChatWriteForbiddenError, the second one "
        "went through after promotion, and both sides' history/participants look "
        "right, channel write-permission enforcement works."
    )

    await client_a.disconnect()
    await client_b.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
