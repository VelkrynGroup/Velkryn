"""Smoke test for channel direct messages ("Директ" / monoforum).

Run with:  DISABLE_HR=1 python3 tools/test_monoforum_smoke.py
"""
import velkryn.access_hash as _AH
from ah_shim import fix as _ah_fix
import asyncio
import os
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db
def _pub(ic):
    """Joining by id+access_hash alone is no longer allowed for private channels: make it public for the test."""
    cid = ic["channel_id"] if isinstance(ic, dict) else ic.channel_id
    db.get_conn().execute("UPDATE chats SET username = COALESCE(username, ?) WHERE id = ?", (f"pubtest{cid}", cid))
    db.get_conn().commit()

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_monoforum_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.messages.monoforum as mono
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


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


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        TL.encode(payload)  # everything pushed live must be serialisable
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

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
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            TL.encode(res)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def ichan(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ipeer(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def iuser(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    hist = dict(offset_id=0, offset_date=0, add_offset=0, limit=20, max_id=0, min_id=0, hash=0)

    r = await call(ca, "channels.createChannel", title="News", about="", megagroup=False, broadcast=True)
    channel = db.get_chat(r.chats[0].id)
    for c in (cb, cc):
        # private channel: members get in via an invite, not by id + access_hash alone
        _u = {cb: bob, cc: carol}[c]
        db.add_chat_user(channel["id"], _u["id"], _u["id"])

    tl = await call(cb, "channels.getFullChannel", channel=ichan(channel))
    check("before enabling: no linked_monoforum_id", getattr(tl.chats[0], "linked_monoforum_id", None) is None)

    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(channel), broadcast_messages_allowed=True,
                   send_paid_messages_stars=0)
    channel = db.get_chat(channel["id"])
    mf = db.get_chat(channel["linked_monoforum_id"]) if channel.get("linked_monoforum_id") else None
    check("enabling creates the companion chat", mf is not None and mf["monoforum_of"] == channel["id"])
    tl = await call(cb, "channels.getFullChannel", channel=ichan(channel))
    ch_tl = tl.chats[0]
    check("channel TL: broadcast_messages_allowed + linked_monoforum_id", ch_tl.broadcast_messages_allowed and ch_tl.linked_monoforum_id == mf["id"])

    tl = await call(cb, "channels.getFullChannel", channel=ichan(mf))
    mf_tl = tl.chats[0]
    check("companion TL for a subscriber: monoforum, not left, no admin rights", mf_tl.monoforum and not mf_tl.left and getattr(mf_tl, "admin_rights", None) is None and not mf_tl.broadcast)
    tl = await call(ca, "channels.getFullChannel", channel=ichan(mf))
    check("companion TL for the owner: creator + admin rights", tl.chats[0].creator and tl.chats[0].admin_rights is not None)

    # the channel's responses must carry the companion (tapping "Message" resolves it from the cache)
    res = await server_mod.Client._run_handler(cb, pilt.handlers["channels.getFullChannel"][0], Msg(TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": "channels.getFullChannel", "channel": ichan(channel)}, cb)))))), 1)
    check("getFullChannel(channel) also returns the companion channel", {c.id for c in res.chats} == {channel["id"], mf["id"]})

    # bob writes
    pushed.clear()
    r = await call(cb, "messages.sendMessage", peer=ipeer(mf), message="hello admins", random_id=11)
    check("subscriber can write to direct messages", getattr(r, "_", "") == "updates" and err_of(r) is None)
    sent = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("updateMessageID present", any(u._ == "updateMessageID" and u.random_id == 11 for u in r.updates))
    check("message belongs to bob's thread", sent.saved_peer_id.user_id == bob["id"] and sent.out)
    check("admin (owner) is notified live", any(i == alice["id"] for i, _ in pushed))

    h = await call(cb, "messages.getHistory", peer=ipeer(mf), **hist)
    check("bob sees his own message", [x.id for x in h.messages] == [sent.id])
    h = await call(cc, "messages.getHistory", peer=ipeer(mf), **hist)
    check("carol sees none of bob's thread", len(h.messages) == 0)

    # admin inbox
    r = await call(ca, "messages.getSavedDialogs", parent_peer=ipeer(mf), offset_date=0, offset_id=0,
                   offset_peer={"_": "inputPeerEmpty"}, limit=20, hash=0)
    check("admin thread list has bob's thread", getattr(r, "_", "") == "messages.savedDialogs" and len(r.dialogs) == 1
          and r.dialogs[0]._ == "monoForumDialog" and r.dialogs[0].peer.user_id == bob["id"] and r.dialogs[0].unread_count == 1)
    check("thread list carries users + chats", any(u.id == bob["id"] for u in r.users) and any(c.id == mf["id"] for c in r.chats))
    r = await call(ca, "messages.getSavedHistory", parent_peer=ipeer(mf), peer=iuser(bob), **hist)
    check("getSavedHistory returns the thread", [x.id for x in r.messages] == [sent.id] and r.count == 1)
    r = await call(cc, "messages.getSavedDialogs", parent_peer=ipeer(mf), offset_date=0, offset_id=0,
                   offset_peer={"_": "inputPeerEmpty"}, limit=20, hash=0)
    check("non-admin cannot list threads", err_of(r) == "CHAT_ADMIN_REQUIRED")

    # admin answers
    pushed.clear()
    r = await call(ca, "messages.sendMessage", peer=ipeer(mf), message="hi bob", random_id=12,
                   reply_to={"_": "inputReplyToMonoForum", "monoforum_peer_id": iuser(bob)})
    check("admin can answer a thread", err_of(r) is None and getattr(r, "_", "") == "updates")
    answer = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("answer is shown as the channel, thread = bob", answer.from_id._ == "peerChannel" and answer.from_id.channel_id == channel["id"] and answer.saved_peer_id.user_id == bob["id"])
    to_bob = [p for i, p in pushed if i == bob["id"]]
    pm = [u for p in to_bob for u in getattr(p, "updates", []) if getattr(u, "_", "") == "updateNewChannelMessage"]
    check("bob receives the answer live, as incoming", len(pm) == 1 and pm[0].message.out is False)
    check("carol receives nothing", not any(i == carol["id"] for i, _ in pushed))
    h = await call(cb, "messages.getHistory", peer=ipeer(mf), **hist)
    check("bob's history: his message + the answer", [x.id for x in h.messages] == [answer.id, sent.id] and any(c.id == channel["id"] for c in h.chats))
    r = await call(ca, "messages.sendMessage", peer=ipeer(mf), message="who?", random_id=13)
    check("admin without a thread -> REPLY_TO_MONOFORUM_PEER_INVALID", err_of(r) == "REPLY_TO_MONOFORUM_PEER_INVALID")
    r = await call(cd, "messages.sendMessage", peer=ipeer(mf), message="spam", random_id=14)
    check("non-subscriber cannot write", err_of(r) == "CHAT_WRITE_FORBIDDEN")

    # read pointers
    r = await call(ca, "messages.readSavedHistory", parent_peer=ipeer(mf), peer=iuser(bob), max_id=sent.id)
    r = await call(ca, "messages.getSavedDialogs", parent_peer=ipeer(mf), offset_date=0, offset_id=0,
                   offset_peer={"_": "inputPeerEmpty"}, limit=20, hash=0)
    check("readSavedHistory clears unread", r.dialogs[0].unread_count == 0 and r.dialogs[0].top_message == answer.id)

    # difference for the subscriber
    r = await call(cb, "updates.getChannelDifference", channel=ichan(mf), filter={"_": "channelMessagesFilterEmpty"}, pts=0, limit=50)
    check("channel difference works for the subscriber (own thread only)", getattr(r, "_", "") == "updates.channelDifference" and {x.id for x in r.new_messages} == {sent.id, answer.id})
    r = await call(cc, "updates.getChannelDifference", channel=ichan(mf), filter={"_": "channelMessagesFilterEmpty"}, pts=0, limit=50)
    check("channel difference for carol is empty", len(getattr(r, "new_messages", [])) == 0)

    # the owner reconnects: difference for the companion as admin
    r = await call(ca, "updates.getChannelDifference", channel=ichan(mf), filter={"_": "channelMessagesFilterEmpty"}, pts=0, limit=50)
    check("channel difference works for the owner", getattr(r, "_", "") == "updates.channelDifference" and {x.id for x in r.new_messages} == {sent.id, answer.id})
    # owner answers with inputReplyToMessage carrying monoforum_peer_id (what clients send)
    r = await call(ca, "messages.sendMessage", peer=ipeer(mf), message="again", random_id=15,
                   reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": 0, "monoforum_peer_id": iuser(bob)})
    check("owner answer via inputReplyToMessage+monoforum_peer_id", err_of(r) is None and getattr(r, "_", "") == "updates")
    r = await call(ca, "messages.getPeerDialogs", peers=[{"_": "inputDialogPeer", "peer": ipeer(mf)}])
    check("getPeerDialogs for the companion does not crash", getattr(r, "_", "") == "messages.peerDialogs")
    r = await call(ca, "messages.getDialogs", offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=50, hash=0)
    check("getDialogs for the owner works", getattr(r, "_", "") in ("messages.dialogs", "messages.dialogsSlice"))

    # stale access_hash for the companion (client cached an old one): the owner must still get in
    stale = {"_": "inputPeerChannel", "channel_id": mf["id"], "access_hash": 123456789}
    r = await call(ca, "messages.getSavedHistory", parent_peer=stale, peer=iuser(bob), **hist)
    check("stale companion hash: owner can open the thread", err_of(r) is None and r.count >= 1)
    tl = await call(ca, "channels.getFullChannel", channel={"_": "inputChannel", "channel_id": mf["id"], "access_hash": 123456789})
    check("stale companion hash: getFullChannel works", err_of(tl) is None)
    r = await call(ca, "channels.readHistory", channel={"_": "inputChannel", "channel_id": mf["id"], "access_hash": 123456789}, max_id=32)
    check("owner channels.readHistory on companion", err_of(r) is None)
    r = await call(cb, "channels.readHistory", channel=ichan(mf), max_id=0)
    check("subscriber channels.readHistory on companion", err_of(r) is None)

    # delete the thread
    r = await call(ca, "messages.deleteSavedHistory", parent_peer=ipeer(mf), peer=iuser(bob), max_id=0)
    h = await call(cb, "messages.getHistory", peer=ipeer(mf), **hist)
    check("deleteSavedHistory wipes the thread", len(h.messages) == 0)

    # channels that had the switch on before this feature existed get a companion at start
    r = await call(ca, "channels.createChannel", title="Old", about="", megagroup=False, broadcast=True)
    old = db.get_chat(r.chats[0].id)
    db.get_conn().execute("UPDATE chats SET broadcast_messages_allowed = 1 WHERE id = ?", (old["id"],))
    db.get_conn().commit()
    mono.init_tables(db.get_conn())
    check("migration creates missing companions", db.get_chat(old["id"])["linked_monoforum_id"])

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
