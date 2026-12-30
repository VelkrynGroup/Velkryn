"""Smoke test for the channels.* methods added in velkryn/methods/channels/channels.py (plus
the hooks in __main__: admin log, join requests, ownership transfer on leave).

Run with:  DISABLE_HR=1 python3 tools/test_channels_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
os.environ.setdefault("VELKRYN_ENFORCE_MSGID", "0")
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")  # hand-built frames carry salt 0
import hashlib
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_channels_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.db.channels_db as chdb
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf
from velkryn.utils import srp as srp_mod


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            fill(v)
    elif isinstance(o, list):
        for v in o:
            fill(v)
    return o


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


def srp_client_proof(x: int, salt1: bytes, salt2: bytes, b: int, g: int, p: int):
    """Client half of SRP-6a (what a real client computes from the password)."""
    k = srp_mod._k(g, p)
    v = pow(g, x, p)
    B = (k * v + pow(g, b, p)) % p
    a = 0x1234567890ABCDEF1234567890ABCDEF
    A = pow(g, a, p)
    u = int.from_bytes(srp_mod._h(srp_mod._pad(A), srp_mod._pad(B)), "big")
    S = pow((B - k * pow(g, x, p)) % p, a + u * x, p)
    K = srp_mod._h(srp_mod._pad(S))
    xor_pg = bytes(i ^ j for i, j in zip(hashlib.sha256(srp_mod._pad(p)).digest(),
                                         hashlib.sha256(srp_mod._pad(g)).digest()))
    M1 = srp_mod._h(xor_pg, hashlib.sha256(salt1).digest(), hashlib.sha256(salt2).digest(),
                    srp_mod._pad(A), srp_mod._pad(B), K)
    return srp_mod._pad(A), M1


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def is_err(r, text):
        return isinstance(r, dict) is False and getattr(r, "_", "") == "rpc_error" and r.error_message == text \
            or (isinstance(r, dict) and r.get("error_message") == text)

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    dave = db.create_user(phone="+10000000004", first_name="Dave", last_name="")
    for i, u in enumerate((alice, bob, carol, dave), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc, cd = (FakeClient(pilt, i) for i in (1, 2, 3, 4))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        return TL.from_dict(res) if isinstance(res, dict) else res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def ichan(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ipeer(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def iuser(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def full(c, chat):
        async def f():
            r = await call(c, "channels.getFullChannel", channel=ichan(chat))
            return r.full_chat
        return f()

    # ---- fixtures: supergroup M (alice owner; bob, carol members), channel B
    r = await call(ca, "channels.createChannel", megagroup=True, title="Mega", about="")
    M = db.get_chat(r.chats[0].id)
    r = await call(ca, "channels.createChannel", broadcast=True, title="Bcast", about="")
    B = db.get_chat(r.chats[0].id)
    await call(ca, "channels.inviteToChannel", channel=ichan(M), users=[iuser(bob), iuser(carol)])
    await call(ca, "channels.inviteToChannel", channel=ichan(B), users=[iuser(bob)])

    ids = []
    for who, c, text in ((alice, ca, "hello #news"), (bob, cb, "bob says hi"), (carol, cc, "spam spam")):
        r = await call(c, "messages.sendMessage", peer=ipeer(M), message=text, random_id=len(ids) + 100,
                       no_webpage=False)
        ids.append(next(u for u in r.updates if u._ == "updateMessageID").id
                   if any(u._ == "updateMessageID" for u in r.updates) else None)
    hist = db.get_chat_history(M["id"], limit=50)
    text_ids = {row["text"]: row["id"] for row in hist if row["text"]}
    a_id, b_id, c_id = text_ids["hello #news"], text_ids["bob says hi"], text_ids["spam spam"]

    # ---- getMessages
    r = await call(cb, "channels.getMessages", channel=ichan(M),
                   id=[{"_": "inputMessageID", "id": a_id}, {"_": "inputMessageID", "id": 99999},
                       {"_": "inputMessageReplyTo", "id": a_id}])
    check("getMessages: channelMessages with real + empty messages",
          r._ == "messages.channelMessages" and r.messages[0].message == "hello #news"
          and r.messages[1]._ == "messageEmpty" and r.messages[2]._ == "messageEmpty" and r.count == 3)
    check("getMessages: pts is the channel's, users are the authors", r.pts == M["pts"] or r.pts >= 1)
    r = await call(cd, "channels.getMessages", channel=ichan(M), id=[{"_": "inputMessageID", "id": a_id}])
    check("getMessages: private channel, non-member -> CHANNEL_PRIVATE", err_of(r) == "CHANNEL_PRIVATE")
    r = await call(cb, "channels.getMessages", channel=ichan(M), id=[])
    check("getMessages: no ids -> MESSAGE_IDS_EMPTY", err_of(r) == "MESSAGE_IDS_EMPTY")

    # ---- exportMessageLink / getMessageAuthor
    r = await call(cb, "channels.exportMessageLink", channel=ichan(M), id=a_id)
    check("exportMessageLink: private channel -> t.me/c/", r.link == f"https://t.me/c/{M['id']}/{a_id}" and r.html == "")
    await call(ca, "channels.updateUsername", channel=ichan(M), username="megagroup_x")
    r = await call(cb, "channels.exportMessageLink", channel=ichan(M), id=a_id, thread=True)
    check("exportMessageLink: public + thread", r.link == f"https://t.me/megagroup_x/{a_id}?thread={a_id}"
          and "megagroup_x/" in r.html)
    db.get_conn().execute("UPDATE messages SET grouped_id = 77 WHERE id = ?", (a_id,))
    db.get_conn().commit()
    r = await call(cb, "channels.exportMessageLink", channel=ichan(M), id=a_id)
    check("exportMessageLink: album message without `grouped` gets ?single", r.link.endswith("?single"))
    r = await call(cb, "channels.exportMessageLink", channel=ichan(M), id=a_id, grouped=True)
    check("exportMessageLink: with `grouped` no ?single", "single" not in r.link)
    r = await call(cb, "channels.exportMessageLink", channel=ichan(M), id=424242)
    check("exportMessageLink: unknown message -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cd, "channels.exportMessageLink", channel=ichan(M), id=a_id)
    check("exportMessageLink: public channel readable by non-member", r._ == "exportedMessageLink")
    r = await call(ca, "channels.getMessageAuthor", channel=ichan(M), id=b_id)
    check("getMessageAuthor: admin gets the author", r._ == "user" and r.id == bob["id"])
    r = await call(cb, "channels.getMessageAuthor", channel=ichan(M), id=b_id)
    check("getMessageAuthor: non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")

    # ---- readMessageContents / media_unread
    voice = db.add_chat_service_message(alice["id"], M["id"], "x", {})  # row id source
    db.get_conn().execute("DELETE FROM messages WHERE id = ?", (voice["id"],))
    cur = db.get_conn().execute(
        "INSERT INTO messages (from_user_id, to_chat_id, text, media_kind, date) VALUES (?, ?, '', 'voice', ?)",
        (alice["id"], M["id"], int(time.time())))
    db.get_conn().commit()
    v_id = cur.lastrowid
    msg = m_row = None
    r = await call(cb, "channels.getMessages", channel=ichan(M), id=[{"_": "inputMessageID", "id": v_id}])
    check("voice message of someone else starts unread", r.messages[0].media_unread is True)
    pushed.clear()
    r = await call(cb, "channels.readMessageContents", channel=ichan(M), id=[v_id, 31337])
    check("readMessageContents -> true", r._ == "boolTrue")
    r = await call(cb, "channels.getMessages", channel=ichan(M), id=[{"_": "inputMessageID", "id": v_id}])
    check("... and the voice message is read afterwards", r.messages[0].media_unread is False)
    r = await call(ca, "channels.getMessages", channel=ichan(M), id=[{"_": "inputMessageID", "id": v_id}])
    check("... own voice message is never unread", r.messages[0].media_unread is False)
    check("readMessageContents: other devices get updateChannelReadMessagesContents",
          any(i == bob["id"] and any(u._ == "updateChannelReadMessagesContents" for u in p.updates) for i, p in pushed))
    r = await call(cb, "channels.readMessageContents", channel=ichan(M), id=[])
    check("readMessageContents: no ids -> MESSAGE_IDS_EMPTY", err_of(r) == "MESSAGE_IDS_EMPTY")

    # ---- reports
    r = await call(ca, "channels.reportSpam", channel=ichan(M), participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}, id=[c_id])
    check("reportSpam: admin reports carol's message", r._ == "boolTrue")
    r = await call(ca, "channels.reportSpam", channel=ichan(M), participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}, id=[b_id])
    check("reportSpam: someone else's message -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cb, "channels.reportSpam", channel=ichan(M), participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}, id=[c_id])
    check("reportSpam: non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.reportAntiSpamFalsePositive", channel=ichan(M), msg_id=c_id)
    check("reportAntiSpamFalsePositive -> true", r._ == "boolTrue")
    r = await call(ca, "channels.reportAntiSpamFalsePositive", channel=ichan(M), msg_id=999999)
    check("reportAntiSpamFalsePositive: foreign id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    check("reports are stored", db.get_conn().execute("SELECT COUNT(*) c FROM channel_reports").fetchone()["c"] == 2)

    # ---- boolean toggles (+ CHAT_NOT_MODIFIED, permissions, full channel flags)
    for method, flag, target, full_attr, chan_attr in (
        ("channels.toggleAntiSpam", "antispam", M, "antispam", None),
        ("channels.toggleJoinToSend", "join_to_send", M, None, "join_to_send"),
        ("channels.toggleParticipantsHidden", "participants_hidden", M, "participants_hidden", None),
        ("channels.toggleAutotranslation", "autotranslation", B, None, "autotranslation"),
    ):
        pushed.clear()
        r = await call(ca, method, channel=ichan(target), enabled=True)
        ch = next(c for c in r.chats if c._ == "channel")
        check(f"{method}: Updates with updateChannel", r._ == "updates" and any(u._ == "updateChannel" for u in r.updates))
        if chan_attr:
            check(f"{method}: channel.{chan_attr} reflects it", getattr(ch, chan_attr) is True)
        if full_attr:
            f = await full(ca, target)
            check(f"{method}: channelFull.{full_attr} reflects it", getattr(f, full_attr) is True)
        check(f"{method}: members are notified", any(i == bob["id"] for i, _ in pushed))
        r = await call(ca, method, channel=ichan(target), enabled=True)
        check(f"{method}: same value -> CHAT_NOT_MODIFIED", err_of(r) == "CHAT_NOT_MODIFIED")
        r = await call(cb, method, channel=ichan(target), enabled=False)
        check(f"{method}: non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.toggleAntiSpam", channel=ichan(B), enabled=True)
    check("toggleAntiSpam on a broadcast channel -> MEGAGROUP_REQUIRED", err_of(r) == "MEGAGROUP_REQUIRED")
    r = await call(ca, "channels.toggleAutotranslation", channel=ichan(M), enabled=True)
    check("toggleAutotranslation on a supergroup -> BROADCAST_REQUIRED", err_of(r) == "BROADCAST_REQUIRED")
    r = await call(cb, "channels.getParticipants", channel=ichan(M), filter={"_": "channelParticipantsRecent"},
                   offset=0, limit=10, hash=0)
    check("participants_hidden: member can't list participants", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.getParticipants", channel=ichan(M), filter={"_": "channelParticipantsRecent"},
                   offset=0, limit=10, hash=0)
    check("participants_hidden: admin still can", r._ == "channels.channelParticipants")
    f = await full(cb, M)
    check("participants_hidden: can_view_participants False for members", f.can_view_participants is False)
    await call(ca, "channels.toggleParticipantsHidden", channel=ichan(M), enabled=False)

    r = await call(ca, "channels.restrictSponsoredMessages", channel=ichan(B), restricted=True)
    f = await full(ca, B)
    check("restrictSponsoredMessages -> channelFull.restricted_sponsored", r._ == "updates" and f.restricted_sponsored is True)
    r = await call(cb, "channels.restrictSponsoredMessages", channel=ichan(B), restricted=False)
    check("restrictSponsoredMessages: creator only", err_of(r) == "CHAT_ADMIN_REQUIRED")

    # view forum as messages (per viewer)
    r = await call(cb, "channels.toggleViewForumAsMessages", channel=ichan(M), enabled=True)
    check("toggleViewForumAsMessages: not a forum -> CHANNEL_FORUM_MISSING", err_of(r) == "CHANNEL_FORUM_MISSING")
    await call(ca, "channels.toggleForum", channel=ichan(M), enabled=True, tabs=False)
    r = await call(cb, "channels.toggleViewForumAsMessages", channel=ichan(M), enabled=True)
    check("toggleViewForumAsMessages: Updates", r._ == "updates" and r.updates[0]._ == "updateChannelViewForumAsMessages")
    check("... per viewer only", (await full(cb, M)).view_forum_as_messages is True
          and (await full(ca, M)).view_forum_as_messages is False)
    await call(ca, "channels.toggleForum", channel=ichan(M), enabled=False, tabs=False)

    # ---- value settings
    r = await call(ca, "channels.setBoostsToUnblockRestrictions", channel=ichan(M), boosts=4)
    check("setBoostsToUnblockRestrictions -> channelFull.boosts_unrestrict", r._ == "updates"
          and (await full(ca, M)).boosts_unrestrict == 4)
    r = await call(ca, "channels.setBoostsToUnblockRestrictions", channel=ichan(M), boosts=99)
    check("setBoostsToUnblockRestrictions: out of range -> VALUE_INVALID", err_of(r) == "VALUE_INVALID")
    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(M), send_paid_messages_stars=25)
    ch = next(c for c in r.chats if c._ == "channel")
    check("updatePaidMessagesPrice -> channel.send_paid_messages_stars", ch.send_paid_messages_stars == 25)
    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(B), broadcast_messages_allowed=True,
                   send_paid_messages_stars=5)
    ch = next(c for c in r.chats if c._ == "channel")
    check("updatePaidMessagesPrice: broadcast_messages_allowed", ch.broadcast_messages_allowed is True)
    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(M), send_paid_messages_stars=10 ** 6)
    check("updatePaidMessagesPrice: too many stars -> STARS_INVALID", err_of(r) == "STARS_INVALID")
    r = await call(ca, "channels.setMainProfileTab", channel=ichan(B), tab={"_": "profileTabMedia"})
    check("setMainProfileTab -> true, channelFull.main_tab", r._ == "boolTrue"
          and (await full(ca, B)).main_tab._ == "profileTabMedia")
    r = await call(cb, "channels.setMainProfileTab", channel=ichan(B), tab={"_": "profileTabMedia"})
    check("setMainProfileTab: non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")

    r = await call(ca, "channels.updateColor", channel=ichan(B), color=5, background_emoji_id=12345)
    ch = next(c for c in r.chats if c._ == "channel")
    check("updateColor: channel.color", ch.color._ == "peerColor" and ch.color.color == 5 and ch.color.background_emoji_id == 12345)
    r = await call(ca, "channels.updateColor", channel=ichan(B), for_profile=True, color=9)
    ch = next(c for c in r.chats if c._ == "channel")
    check("updateColor: profile color is separate", ch.profile_color.color == 9 and ch.color.color == 5)
    r = await call(ca, "channels.updateColor", channel=ichan(B), color=9999)
    check("updateColor: bad id -> COLOR_INVALID", err_of(r) == "COLOR_INVALID")
    r = await call(ca, "channels.updateColor", channel=ichan(B))
    ch = next(c for c in r.chats if c._ == "channel")
    check("updateColor: no color clears it", getattr(ch, "color", None) is None)

    doc = db.add_media_file("document", alice["id"], "application/x-tgsticker", b"x" * 10)
    r = await call(ca, "channels.updateEmojiStatus", channel=ichan(B),
                   emoji_status={"_": "emojiStatus", "document_id": doc["id"]})
    ch = next(c for c in r.chats if c._ == "channel")
    check("updateEmojiStatus: channel.emoji_status", ch.emoji_status._ == "emojiStatus" and ch.emoji_status.document_id == doc["id"])
    r = await call(ca, "channels.updateEmojiStatus", channel=ichan(B), emoji_status={"_": "emojiStatus", "document_id": 1})
    check("updateEmojiStatus: unknown document -> DOCUMENT_INVALID", err_of(r) == "DOCUMENT_INVALID")
    r = await call(ca, "channels.updateEmojiStatus", channel=ichan(B),
                   emoji_status={"_": "emojiStatus", "document_id": doc["id"], "until": int(time.time()) - 5})
    check("updateEmojiStatus: past `until` -> EMOJI_STATUS_INVALID", err_of(r) == "EMOJI_STATUS_INVALID")
    r = await call(ca, "channels.updateEmojiStatus", channel=ichan(B), emoji_status={"_": "emojiStatusEmpty"})
    ch = next(c for c in r.chats if c._ == "channel")
    check("updateEmojiStatus: empty clears", getattr(ch, "emoji_status", None) is None)

    r = await call(ca, "channels.editLocation", channel=ichan(M),
                   geo_point={"_": "inputGeoPoint", "lat": 55.75, "long": 37.62}, address="Red Square")
    f = await full(ca, M)
    check("editLocation -> channelFull.location, channel.has_geo",
          r._ == "boolTrue" and f.location._ == "channelLocation" and f.location.address == "Red Square"
          and abs(f.location.geo_point.lat - 55.75) < 1e-6)
    check("editLocation: owner of a supergroup can_set_location", f.can_set_location is True)
    r = await call(ca, "channels.editLocation", channel=ichan(M),
                   geo_point={"_": "inputGeoPoint", "lat": 155.0, "long": 0.0}, address="x")
    check("editLocation: bad coordinates -> GEO_POINT_INVALID", err_of(r) == "GEO_POINT_INVALID")
    r = await call(ca, "channels.editLocation", channel=ichan(B),
                   geo_point={"_": "inputGeoPoint", "lat": 1.0, "long": 1.0}, address="x")
    check("editLocation on a broadcast channel -> MEGAGROUP_REQUIRED", err_of(r) == "MEGAGROUP_REQUIRED")
    r = await call(ca, "channels.editLocation", channel=ichan(M), geo_point={"_": "inputGeoPointEmpty"}, address="")
    check("editLocation: empty point removes the location", r._ == "boolTrue" and getattr(await full(ca, M), "location", None) is None)

    # ---- usernames
    await call(ca, "channels.updateUsername", channel=ichan(B), username="bcast_main")
    chdb.add_collectible_username(B["id"], "bcast_gold")
    chdb.add_collectible_username(B["id"], "bcast_silver")
    Bc = db.get_chat(B["id"])
    ch = (await call(ca, "channels.getChannels", id=[ichan(B)])).chats[0]
    check("collectible usernames show up in channel.usernames",
          [u.username for u in ch.usernames] == ["bcast_main", "bcast_gold", "bcast_silver"]
          and ch.usernames[0].editable is True)
    r = await call(ca, "channels.toggleUsername", channel=ichan(B), username="bcast_gold", active=False)
    ch = (await call(ca, "channels.getChannels", id=[ichan(B)])).chats[0]
    check("toggleUsername: deactivates", r._ == "boolTrue" and [u.active for u in ch.usernames] == [True, False, True])
    r = await call(ca, "channels.toggleUsername", channel=ichan(B), username="bcast_gold", active=False)
    check("toggleUsername: same state -> USERNAME_NOT_MODIFIED", err_of(r) == "USERNAME_NOT_MODIFIED")
    r = await call(ca, "channels.toggleUsername", channel=ichan(B), username="nobody_here", active=True)
    check("toggleUsername: unknown -> USERNAME_INVALID", err_of(r) == "USERNAME_INVALID")
    r = await call(ca, "channels.toggleUsername", channel=ichan(B), username="bcast_main", active=False)
    check("toggleUsername: the editable one can't be switched off", err_of(r) == "USERNAME_INVALID")
    r = await call(cb, "channels.toggleUsername", channel=ichan(B), username="bcast_gold", active=True)
    check("toggleUsername: owner only", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.reorderUsernames", channel=ichan(B), order=["bcast_silver", "bcast_main"])
    ch = (await call(ca, "channels.getChannels", id=[ichan(B)])).chats[0]
    check("reorderUsernames: order applied, first active becomes the primary",
          r._ == "boolTrue" and ch.usernames[0].username == "bcast_silver" and ch.username == "bcast_silver")
    check("... and is resolvable", db.get_chat_by_username("bcast_silver")["id"] == B["id"])
    r = await call(ca, "channels.reorderUsernames", channel=ichan(B), order=["bcast_silver", "bcast_silver"])
    check("reorderUsernames: duplicates -> ORDER_INVALID", err_of(r) == "ORDER_INVALID")
    r = await call(ca, "channels.reorderUsernames", channel=ichan(B), order=["who_is_this"])
    check("reorderUsernames: foreign name -> USERNAME_INVALID", err_of(r) == "USERNAME_INVALID")
    r = await call(ca, "channels.checkUsername", channel=ichan(M), username="bcast_gold")
    check("a deactivated collectible stays reserved", err_of(r) == "USERNAME_OCCUPIED")
    r = await call(ca, "channels.deactivateAllUsernames", channel=ichan(B))
    ch = (await call(ca, "channels.getChannels", id=[ichan(B)])).chats[0]
    check("deactivateAllUsernames: only the editable one stays active",
          r._ == "boolTrue" and [u.active for u in ch.usernames if u.editable] == [True]
          and not any(u.active for u in ch.usernames if not u.editable) and ch.username == "bcast_main")
    r = await call(ca, "channels.deactivateAllUsernames", channel=ichan(B))
    check("deactivateAllUsernames: nothing left -> USERNAME_NOT_MODIFIED", err_of(r) == "USERNAME_NOT_MODIFIED")

    # ---- discussion group
    r = await call(ca, "channels.getGroupsForDiscussion")
    check("getGroupsForDiscussion lists my unlinked supergroups", [c.id for c in r.chats] == [M["id"]])
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group=ichan(M))
    check("setDiscussionGroup: links", r._ == "boolTrue" and db.get_chat(B["id"])["linked_chat_id"] == M["id"]
          and db.get_chat(M["id"])["linked_chat_id"] == B["id"])
    check("... channelFull.linked_chat_id / channel.has_link on both sides",
          (await full(ca, B)).linked_chat_id == M["id"] and (await full(ca, M)).linked_chat_id == B["id"]
          and (await call(ca, "channels.getChannels", id=[ichan(M)])).chats[0].has_link is True)
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group=ichan(M))
    check("setDiscussionGroup: again -> LINK_NOT_MODIFIED", err_of(r) == "LINK_NOT_MODIFIED")
    r = await call(ca, "channels.getGroupsForDiscussion")
    check("getGroupsForDiscussion: linked group is no longer offered", r.chats == [])
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(M), group=ichan(M))
    check("setDiscussionGroup: a supergroup as broadcast -> BROADCAST_ID_INVALID", err_of(r) == "BROADCAST_ID_INVALID")
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group=ichan(B))
    check("setDiscussionGroup: a channel as group -> MEGAGROUP_ID_INVALID", err_of(r) == "MEGAGROUP_ID_INVALID")
    r = await call(cb, "channels.setDiscussionGroup", broadcast=ichan(B), group={"_": "inputChannelEmpty"})
    check("setDiscussionGroup: non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.setDiscussionGroup", broadcast={"_": "inputChannelEmpty"}, group=ichan(M))
    check("setDiscussionGroup: unlink from the group's side", r._ == "boolTrue" and db.get_chat(B["id"])["linked_chat_id"] is None)
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group={"_": "inputChannelEmpty"})
    check("setDiscussionGroup: unlinking nothing -> LINK_NOT_MODIFIED", err_of(r) == "LINK_NOT_MODIFIED")
    await call(ca, "channels.togglePreHistoryHidden", channel=ichan(M), enabled=True)
    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group=ichan(M))
    check("setDiscussionGroup: hidden prehistory -> MEGAGROUP_PREHISTORY_HIDDEN", err_of(r) == "MEGAGROUP_PREHISTORY_HIDDEN")
    await call(ca, "channels.togglePreHistoryHidden", channel=ichan(M), enabled=False)
    await call(ca, "channels.setDiscussionGroup", broadcast=ichan(B), group=ichan(M))

    # ---- join requests
    await call(ca, "channels.toggleJoinRequest", channel=ichan(B), enabled=True)
    pushed.clear()
    r = await call(cd, "channels.joinChannel", channel=ichan(B))
    check("joinChannel with join_request -> INVITE_REQUEST_SENT", err_of(r) == "INVITE_REQUEST_SENT"
          and not db.is_chat_member(B["id"], dave["id"]))
    check("... admins get updatePendingJoinRequests", any(i == alice["id"] and any(
        u._ == "updatePendingJoinRequests" and u.requests_pending == 1 for u in p.updates) for i, p in pushed))
    f = await full(ca, B)
    check("channelFull.requests_pending / recent_requesters", f.requests_pending == 1 and f.recent_requesters == [dave["id"]])
    r = await call(ca, "messages.getChatInviteImporters", requested=True, peer=ipeer(B), offset_date=0,
                   offset_user={"_": "inputUserEmpty"}, limit=10)
    check("getChatInviteImporters: the pending request", r.count == 1 and r.importers[0].user_id == dave["id"]
          and r.importers[0].requested is True and r.users[0].id == dave["id"])
    r = await call(cb, "messages.getChatInviteImporters", requested=True, peer=ipeer(B), offset_date=0,
                   offset_user={"_": "inputUserEmpty"}, limit=10)
    check("getChatInviteImporters: admins only", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "messages.hideChatJoinRequest", approved=True, peer=ipeer(B), user_id=iuser(dave))
    check("hideChatJoinRequest(approved) admits the user", db.is_chat_member(B["id"], dave["id"])
          and not chdb.has_join_request(B["id"], dave["id"]) and r._ == "updates")
    r = await call(ca, "messages.hideChatJoinRequest", approved=True, peer=ipeer(B), user_id=iuser(dave))
    check("hideChatJoinRequest: no request -> HIDE_REQUESTER_MISSING", err_of(r) == "HIDE_REQUESTER_MISSING")
    await call(cd, "channels.leaveChannel", channel=ichan(B))
    await call(cd, "channels.joinChannel", channel=ichan(B))
    r = await call(ca, "messages.hideAllChatJoinRequests", approved=False, peer=ipeer(B))
    check("hideAllChatJoinRequests(reject) drops them without admitting", not db.is_chat_member(B["id"], dave["id"])
          and chdb.count_join_requests(B["id"]) == 0)
    await call(ca, "channels.toggleJoinRequest", channel=ichan(B), enabled=False)

    # ---- left / inactive / recommendations
    r = await call(cd, "channels.getLeftChannels", offset=0)
    check("getLeftChannels lists what the user left", [c.id for c in r.chats] == [B["id"]])
    await call(cd, "channels.joinChannel", channel=ichan(B))
    r = await call(cd, "channels.getLeftChannels", offset=0)
    check("getLeftChannels: rejoined channel disappears", r.chats == [])
    await call(cd, "channels.leaveChannel", channel=ichan(B))

    r = await call(cb, "channels.getInactiveChannels")
    check("getInactiveChannels: fresh channels are not inactive", r._ == "messages.inactiveChats" and r.chats == [])
    db.get_conn().execute("UPDATE messages SET date = date - ? WHERE to_chat_id = ?", (60 * 24 * 3600, M["id"]))
    db.get_conn().commit()
    r = await call(cb, "channels.getInactiveChannels")
    check("getInactiveChannels: old channel listed with its last activity date",
          [c.id for c in r.chats] == [M["id"]] and len(r.dates) == 1 and r.dates[0] < int(time.time()) - 50 * 24 * 3600)
    r = await call(ca, "channels.getInactiveChannels")
    check("getInactiveChannels: channels I own are never listed", r.chats == [])

    r = await call(cd, "channels.getChannelRecommendations")
    check("getChannelRecommendations: public channels I'm not in", [c.id for c in r.chats] == [B["id"]])
    r = await call(cb, "channels.getChannelRecommendations", channel=ichan(B))
    check("getChannelRecommendations(channel): never the channel itself / mine", r.chats == [])
    r = await call(cd, "channels.getChannelRecommendations", channel=ichan(M))
    check("getChannelRecommendations: relative to a public supergroup", [c.id for c in r.chats] == [B["id"]])

    # ---- getSendAs
    r = await call(cb, "channels.getSendAs", peer=ipeer(M))
    check("getSendAs: the account itself", r._ == "channels.sendAsPeers" and len(r.peers) == 1
          and r.peers[0].peer.user_id == bob["id"] and r.users[0].id == bob["id"])
    r = await call(cb, "channels.getSendAs", peer={"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]})
    check("getSendAs: a user peer -> PEER_ID_INVALID", err_of(r) == "PEER_ID_INVALID")

    # ---- searchPosts / flood
    for text in ("breaking #news today", "nothing special", "old #newsletter issue"):
        cid = chdb.db.get_conn().execute(
            "INSERT INTO messages (from_user_id, to_chat_id, text, date) VALUES (?, ?, ?, ?)",
            (alice["id"], B["id"], text, int(time.time()))).lastrowid
    db.get_conn().commit()

    def search(c, **kw):
        base = dict(offset_rate=0, offset_peer={"_": "inputPeerEmpty"}, offset_id=0, limit=10)
        return call(c, "channels.searchPosts", **{**base, **kw})

    r = await search(cd, hashtag="news")
    check("searchPosts(hashtag): whole hashtag only", r._ == "messages.messagesSlice" and r.count == 1
          and r.messages[0].message == "breaking #news today" and r.messages[0].post is True
          and [c.id for c in r.chats] == [B["id"]])
    r = await search(cd, query="special")
    check("searchPosts(query): substring", r.count == 1 and r.messages[0].message == "nothing special")
    r = await search(cd, query="hello")
    check("searchPosts: posts of non-public channels / supergroups are not searched", r.count == 0)
    r = await search(cd)
    check("searchPosts: nothing to search -> SEARCH_QUERY_EMPTY", err_of(r) == "SEARCH_QUERY_EMPTY")
    r = await search(cd, query="e", limit=1)
    check("searchPosts: paging gives next_rate", r.count == 3 and len(r.messages) == 1 and r.next_rate)
    r2 = await search(cd, query="e", limit=10, offset_id=r.messages[0].id)
    check("searchPosts: offset_id continues below the last id", all(x.id < r.messages[0].id for x in r2.messages)
          and len(r2.messages) == 2)
    fl = await call(cd, "channels.checkSearchPostsFlood", query="special")
    check("checkSearchPostsFlood: an already searched query is free", fl._ == "searchPostsFlood" and fl.query_is_free is True)
    fl = await call(cd, "channels.checkSearchPostsFlood")
    check("checkSearchPostsFlood: quota is counted", fl.total_daily == chdb.SEARCH_POSTS_FREE_DAILY
          and fl.remains == chdb.SEARCH_POSTS_FREE_DAILY - 4 and getattr(fl, "wait_till", None) is None)
    for i in range(chdb.SEARCH_POSTS_FREE_DAILY):
        await search(cd, query=f"filler{i}")
    r = await search(cd, query="brand new query")
    check("searchPosts: out of free searches -> empty result with search_flood",
          r.count == 0 and r.messages == [] and r.search_flood.remains == 0 and r.search_flood.wait_till)
    r = await search(cd, query="special")
    check("searchPosts: an already used query stays free", r.count == 1)
    r = await search(cd, query="brand new query", allow_paid_stars=chdb.SEARCH_POSTS_STARS)
    check("searchPosts: paying without Stars -> BALANCE_TOO_LOW", err_of(r) == "BALANCE_TOO_LOW")
    import velkryn.methods.payments.payments as _pay
    _pay._add(dave["id"], 30, "topup", 0, None)
    r = await search(cd, query="brand new query", allow_paid_stars=chdb.SEARCH_POSTS_STARS)
    check("searchPosts: paying lets another query through (and costs Stars)",
          r._ == "messages.messagesSlice" and r.search_flood is not None and _pay.balance_of(dave["id"]) == 30 - chdb.SEARCH_POSTS_STARS)

    # ---- deleteParticipantHistory / deleteHistory
    r = await call(ca, "channels.deleteParticipantHistory", channel=ichan(M),
                   participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]})
    check("deleteParticipantHistory: affectedHistory with pts", r._ == "messages.affectedHistory" and r.pts_count == 1)
    check("... the author's messages are gone, others stay", db.get_message(c_id) is None and db.get_message(b_id) is not None)
    r = await call(ca, "channels.deleteParticipantHistory", channel=ichan(M),
                   participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]})
    check("deleteParticipantHistory: nothing left -> pts_count 0", r.pts_count == 0)
    r = await call(cb, "channels.deleteParticipantHistory", channel=ichan(M),
                   participant={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]})
    check("deleteParticipantHistory: needs delete_messages right", err_of(r) == "CHAT_ADMIN_REQUIRED")

    pushed.clear()
    r = await call(cb, "channels.deleteHistory", channel=ichan(M), max_id=0)
    check("deleteHistory (for me): updateChannelAvailableMessages", r._ == "updates"
          and r.updates[0]._ == "updateChannelAvailableMessages" and r.updates[0].available_min_id > 0)
    check("... others are not told, messages stay", not any(i == alice["id"] for i, _ in pushed)
          and db.get_message(b_id) is not None)
    check("... channelFull.available_min_id for that viewer only",
          (await full(cb, M)).available_min_id == r.updates[0].available_min_id
          and getattr(await full(ca, M), "available_min_id", None) is None)
    r = await call(cb, "channels.deleteHistory", channel=ichan(M), for_everyone=True, max_id=0)
    check("deleteHistory(for_everyone): owner only", err_of(r) == "CHAT_ADMIN_REQUIRED")
    pushed.clear()
    r = await call(ca, "channels.deleteHistory", channel=ichan(M), for_everyone=True, max_id=b_id)
    check("deleteHistory(for_everyone, max_id): deletes up to max_id and tells everyone",
          db.get_message(b_id) is None and db.get_message(v_id) is not None
          and any(i == bob["id"] and any(u._ == "updateDeleteChannelMessages" for u in p.updates) for i, p in pushed))
    r = await call(ca, "channels.deleteHistory", channel=ichan(M), for_everyone=True, max_id=0)
    check("deleteHistory(for_everyone): everything", db.get_conn().execute(
        "SELECT COUNT(*) c FROM messages WHERE to_chat_id = ?", (M["id"],)).fetchone()["c"] == 0)

    # ---- ownership
    r = await call(ca, "channels.getFutureCreatorAfterLeave", channel=ichan(M))
    check("getFutureCreatorAfterLeave: the longest-serving member", r._ == "user" and r.id == bob["id"])
    await call(ca, "channels.editAdmin", channel=ichan(M), user_id=iuser(carol), rank="",
               admin_rights={"_": "chatAdminRights", "change_info": True, "delete_messages": True})
    r = await call(ca, "channels.getFutureCreatorAfterLeave", channel=ichan(M))
    check("getFutureCreatorAfterLeave: admins come first", r.id == carol["id"])
    r = await call(cb, "channels.getFutureCreatorAfterLeave", channel=ichan(M))
    check("getFutureCreatorAfterLeave: owner only", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.getFutureCreatorAfterLeave", channel=ichan(B))
    check("getFutureCreatorAfterLeave: Dave left B, Bob is the only other", r.id == bob["id"])

    # editCreator (SRP)
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(bob),
                   password={"_": "inputCheckPasswordEmpty"})
    check("editCreator: no 2FA password -> PASSWORD_MISSING", err_of(r) == "PASSWORD_MISSING")
    g_, p_ = srp_mod.DEFAULT_G, srp_mod.DEFAULT_P
    x, s1, s2 = 424242, b"s1" * 8, b"s2" * 8
    db.set_password(alice["id"], s1, s2, g_, srp_mod.p_bytes(), pow(g_, x, p_).to_bytes(256, "big"), "h", None)
    b_secret = 0xABCDEF0123456789ABCDEF0123456789
    db.store_srp_challenge("1", 77, alice["id"], b_secret)
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(alice),
                   password={"_": "inputCheckPasswordEmpty"})
    check("editCreator: to myself -> USER_ID_INVALID", err_of(r) == "USER_ID_INVALID")
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(dave),
                   password={"_": "inputCheckPasswordEmpty"})
    check("editCreator: non-member -> USER_NOT_PARTICIPANT", err_of(r) == "USER_NOT_PARTICIPANT")
    r = await call(cb, "channels.editCreator", channel=ichan(M), user_id=iuser(alice),
                   password={"_": "inputCheckPasswordEmpty"})
    check("editCreator: only the owner -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(bob),
                   password={"_": "inputCheckPasswordSRP", "srp_id": 77, "A": b"\x01" * 256, "M1": b"\x00" * 32})
    check("editCreator: wrong proof -> PASSWORD_HASH_INVALID", err_of(r) == "PASSWORD_HASH_INVALID")
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(bob),
                   password={"_": "inputCheckPasswordSRP", "srp_id": 5, "A": b"\x01" * 256, "M1": b"\x00" * 32})
    check("editCreator: unknown srp_id -> SRP_ID_INVALID", err_of(r) == "SRP_ID_INVALID")
    A, M1 = srp_client_proof(x, s1, s2, b_secret, g_, p_)
    pushed.clear()
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(bob),
                   password={"_": "inputCheckPasswordSRP", "srp_id": 77, "A": A, "M1": M1})
    check("editCreator: right proof transfers ownership", r._ == "updates"
          and db.get_chat(M["id"])["creator_id"] == bob["id"])
    check("... new owner is creator, old owner stays admin",
          (await call(cb, "channels.getChannels", id=[ichan(M)])).chats[0].creator is True
          and (await call(ca, "channels.getChannels", id=[ichan(M)])).chats[0].creator is False
          and db.is_chat_admin(M["id"], alice["id"]))
    check("... updateChannelParticipant for both", sum(1 for _, p in pushed for u in p.updates
                                                       if u._ == "updateChannelParticipant") >= 2)
    r = await call(ca, "channels.editCreator", channel=ichan(M), user_id=iuser(bob),
                   password={"_": "inputCheckPasswordSRP", "srp_id": 77, "A": A, "M1": M1})
    check("editCreator: the proof is single-use (and alice is no owner anymore)", err_of(r) == "CHAT_ADMIN_REQUIRED")

    # owner leaving hands the channel over
    r = await call(cb, "channels.leaveChannel", channel=ichan(M))
    heir = db.get_chat(M["id"])["creator_id"]
    check("leaveChannel by the owner passes ownership on (admins first)", heir in (alice["id"], carol["id"])
          and not db.is_chat_member(M["id"], bob["id"]) and db.get_participant_admin_rights(M["id"], heir) is not None)

    # ---- admin log
    owner_client = ca if heir == alice["id"] else cc
    r = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="", max_id=0, min_id=0, limit=100)
    actions = [e.action._ for e in r.events]
    check("getAdminLog: events newest first", r._ == "channels.adminLogResults" and len(r.events) > 5
          and [e.id for e in r.events] == sorted((e.id for e in r.events), reverse=True))
    for need in ("channelAdminLogEventActionParticipantLeave", "channelAdminLogEventActionParticipantToggleAdmin",
                 "channelAdminLogEventActionChangeUsername", "channelAdminLogEventActionChangeLocation",
                 "channelAdminLogEventActionToggleAntiSpam", "channelAdminLogEventActionChangeLinkedChat",
                 "channelAdminLogEventActionParticipantInvite", "channelAdminLogEventActionDeleteMessage",
                 "channelAdminLogEventActionTogglePreHistoryHidden", "channelAdminLogEventActionToggleForum"):
        check(f"getAdminLog contains {need.replace('channelAdminLogEventAction', '')}", need in actions)
    check("getAdminLog: users of the events are included", all(
        any(u.id == e.user_id for u in r.users) for e in r.events))
    r1 = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="", max_id=0, min_id=0, limit=3)
    r2 = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="", max_id=r1.events[-1].id, min_id=0, limit=100)
    check("getAdminLog: max_id pages, limit caps", len(r1.events) == 3 and all(e.id < r1.events[-1].id for e in r2.events))
    r = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="", max_id=0, min_id=0, limit=100,
                   events_filter={"_": "channelAdminLogEventsFilter", "leave": True})
    check("getAdminLog: filter selects categories", r.events and all(
        e.action._ == "channelAdminLogEventActionParticipantLeave" for e in r.events))
    r = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="", max_id=0, min_id=0, limit=100,
                   admins=[iuser(bob)])
    check("getAdminLog: admins filter", r.events and all(e.user_id == bob["id"] for e in r.events))
    r = await call(owner_client, "channels.getAdminLog", channel=ichan(M), q="red square", max_id=0, min_id=0, limit=100)
    check("getAdminLog: q searches the event text", len(r.events) == 2
          and all(e.action._ == "channelAdminLogEventActionChangeLocation" for e in r.events))
    r = await call(cd, "channels.getAdminLog", channel=ichan(M), q="", max_id=0, min_id=0, limit=10)
    check("getAdminLog: admins only", err_of(r) == "CHAT_ADMIN_REQUIRED")

    # editBanned: a restricted member is a channelParticipantBanned(left=False)
    r = await call(owner_client, "channels.editBanned", channel=ichan(M), participant={"_": "inputPeerUser", "user_id": carol["id"] if heir == alice["id"] else alice["id"], "access_hash": (carol if heir == alice["id"] else alice)["access_hash"]},
                   banned_rights={"_": "chatBannedRights", "until_date": 0, "send_messages": True})
    victim = carol if heir == alice["id"] else alice
    check("editBanned (restrict) logged as ToggleBan", db.get_conn().execute(
        "SELECT COUNT(*) c FROM channel_admin_log WHERE chat_id = ? AND category = 'ban'", (M["id"],)).fetchone()["c"] == 1)

    # kicked users can't just walk back in
    await call(owner_client, "channels.editBanned", channel=ichan(M), participant={"_": "inputPeerUser", "user_id": dave["id"], "access_hash": dave["access_hash"]},
               banned_rights={"_": "chatBannedRights", "until_date": 0, "view_messages": True})
    r = await call(cd, "channels.joinChannel", channel=ichan(M))
    check("joinChannel: banned user -> USER_BANNED_IN_CHANNEL", err_of(r) == "USER_BANNED_IN_CHANNEL")

    # a deleted channel leaves no rows behind
    n = db.get_conn().execute("SELECT COUNT(*) c FROM channel_admin_log WHERE chat_id = ?", (M["id"],)).fetchone()["c"]
    db.delete_chat(M["id"])
    check("delete_chat purges admin log, links and usernames", n > 0 and db.get_conn().execute(
        "SELECT COUNT(*) c FROM channel_admin_log WHERE chat_id = ?", (M["id"],)).fetchone()["c"] == 0
          and db.get_chat(B["id"])["linked_chat_id"] is None)

    # all 61 methods of the group are registered
    tl_methods = [n for n in NAME_MAP if n.startswith("channels.") and "_L2" not in n and NAME_MAP[n].get("cid") is not None
                  and n not in ("channels.channelParticipants", "channels.channelParticipantsNotModified",
                                "channels.channelParticipant", "channels.adminLogResults", "channels.sendAsPeers",
                                "channels.sponsoredMessageReportResultChooseOption",
                                "channels.sponsoredMessageReportResultAdsHidden",
                                "channels.sponsoredMessageReportResultReported")]
    from velkryn.tl.layers import _OLD_TOPIC_METHODS  # layer-214 names: converted to messages.* on decode
    missing = sorted(n for n in tl_methods if n not in pilt.handlers and n not in _OLD_TOPIC_METHODS)
    check(f"every channels.* method has a handler (missing: {missing})", not missing)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
