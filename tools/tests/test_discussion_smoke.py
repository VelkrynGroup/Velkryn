"""Smoke test for discussion groups (channel comments) and message replies.

Covers: auto-forward of channel posts into the linked group, messages.
getDiscussionMessage / getReplies / readDiscussion, comments (reply with
top_msg_id), the comments counter on the post, lazy copies for old posts,
deleting a post removes its copy, updateMessageID in send results, replies in
private chats. Every response is also TL-encoded to prove it is serialisable.

Run with:  DISABLE_HR=1 python3 tools/test_discussion_smoke.py
"""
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_discussion_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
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
    for i, u in enumerate((alice, bob, carol), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def ichan(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ipeer(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    async def new_channel(c, title, megagroup):
        r = await call(c, "channels.createChannel", title=title, about="", megagroup=megagroup, broadcast=not megagroup)
        return db.get_chat(r.chats[0].id)

    channel = await new_channel(ca, "News", False)
    group = await new_channel(ca, "News chat", True)
    _pub(ichan(channel))
    await call(cb, "channels.joinChannel", channel=ichan(channel))
    _pub(ichan(channel))
    await call(cc, "channels.joinChannel", channel=ichan(channel))

    # a post made BEFORE the link exists
    r = await call(ca, "messages.sendMessage", peer=ipeer(channel), message="old post", random_id=1)
    old_post_id = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    check("send result carries updateMessageID", any(u._ == "updateMessageID" and u.id == old_post_id and u.random_id == 1 for u in r.updates))

    r = await call(ca, "channels.setDiscussionGroup", broadcast=ichan(channel), group=ichan(group))
    check("setDiscussionGroup ok", r is True or getattr(r, "_", "") == "boolTrue")
    channel, group = db.get_chat(channel["id"]), db.get_chat(group["id"])
    check("link stored both ways", channel["linked_chat_id"] == group["id"] and group["linked_chat_id"] == channel["id"])

    # new post -> auto-forwarded into the group
    pushed.clear()
    r = await call(ca, "messages.sendMessage", peer=ipeer(channel), message="Bla", random_id=2)
    post_id = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    copy = db.get_conn().execute("SELECT * FROM messages WHERE fwd_post_id = ?", (post_id,)).fetchone()
    check("post copied into discussion group", copy is not None and copy["to_chat_id"] == group["id"] and copy["text"] == "Bla")
    # the group's members (alice only so far) are told
    check("copy pushed live to group members", any(any(getattr(u, "_", "") == "updateNewChannelMessage" and u.message.peer_id.channel_id == group["id"] for u in getattr(p, "updates", [])) for _, p in pushed))

    # channel history: post has replies header
    h = await call(cb, "messages.getHistory", peer=ipeer(channel), offset_id=0, offset_date=0, add_offset=0,
                   limit=10, max_id=0, min_id=0, hash=0)
    post_tl = [x for x in h.messages if x.id == post_id][0]
    check("post has replies{comments, channel_id=group}", getattr(post_tl, "replies", None) is not None and post_tl.replies.comments and post_tl.replies.channel_id == group["id"] and post_tl.replies.replies == 0)

    # group history shows the copy as a message from the channel
    h = await call(ca, "messages.getHistory", peer=ipeer(group), offset_id=0, offset_date=0, add_offset=0,
                   limit=10, max_id=0, min_id=0, hash=0)
    copy_tl = [x for x in h.messages if x.id == copy["id"]][0]
    check("copy: from_id=channel, fwd_from.channel_post=post", copy_tl.from_id._ == "peerChannel" and copy_tl.from_id.channel_id == channel["id"]
          and copy_tl.fwd_from.channel_post == post_id and copy_tl.fwd_from.saved_from_msg_id == post_id)
    check("group history includes the channel in chats", any(c.id == channel["id"] for c in h.chats))

    # bob opens comments
    d = await call(cb, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=post_id)
    check("getDiscussionMessage -> discussionMessage", getattr(d, "_", "") == "messages.discussionMessage" and d.messages[0].id == copy["id"])
    check("discussionMessage chats = group + channel", {c.id for c in d.chats} >= {group["id"], channel["id"]})
    check("unread_count 0 before comments", d.unread_count == 0)

    # old post: copy is created lazily
    d_old = await call(cb, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=old_post_id)
    check("old post gets its copy on demand", getattr(d_old, "_", "") == "messages.discussionMessage")
    check("non-post id -> MSG_ID_INVALID", err_of(await call(cb, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=999999)) == "MSG_ID_INVALID")

    # bob comments (never joined the group)
    check("bob not yet in group", not db.is_chat_member(group["id"], bob["id"]))
    pushed.clear()
    r = await call(cb, "messages.sendMessage", peer=ipeer(group), message="first!", random_id=3,
                   reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": copy["id"], "top_msg_id": copy["id"]})
    check("bob can comment", getattr(r, "_", "") == "updates" and err_of(r) is None)
    comment = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("comment has reply header with top id", comment.reply_to.reply_to_msg_id == copy["id"] and comment.reply_to.reply_to_top_id == copy["id"])
    check("updateMessageID for the comment", any(u._ == "updateMessageID" and u.random_id == 3 and u.id == comment.id for u in r.updates))
    check("bob became a group member silently", db.is_chat_member(group["id"], bob["id"]))
    check("channel members were sent the edited post (counter)", any(getattr(u, "_", "") == "updateEditChannelMessage" for _, p in pushed for u in getattr(p, "updates", [])))

    # carol (channel subscriber) replies to bob's comment without top_msg_id
    r = await call(cc, "messages.sendMessage", peer=ipeer(group), message="second", random_id=4,
                   reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": comment.id})
    comment2 = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("reply inherits the thread root", comment2.reply_to.reply_to_top_id == copy["id"] and comment2.reply_to.reply_to_msg_id == comment.id)

    # a non-subscriber cannot comment
    dave = db.create_user(phone="+10000000004", first_name="Dave", last_name="")
    db.bind_session("4", dave["id"])
    cd = FakeClient(pilt, 4)
    r = await call(cd, "messages.sendMessage", peer=ipeer(group), message="spam", random_id=5)
    check("outsider cannot write in the group", err_of(r) is not None)

    # counters
    h = await call(cb, "messages.getHistory", peer=ipeer(channel), offset_id=0, offset_date=0, add_offset=0,
                   limit=10, max_id=0, min_id=0, hash=0)
    post_tl = [x for x in h.messages if x.id == post_id][0]
    check("post shows 2 comments", post_tl.replies.replies == 2 and len(post_tl.replies.recent_repliers) == 2)

    rep = await call(cb, "messages.getReplies", peer=ipeer(channel), msg_id=post_id, offset_id=0, offset_date=0,
                     add_offset=0, limit=50, max_id=0, min_id=0, hash=0)
    check("getReplies(channel, post) lists comments", getattr(rep, "_", "") == "messages.channelMessages" and rep.count == 2 and [x.id for x in rep.messages] == [comment2.id, comment.id])
    rep = await call(ca, "messages.getReplies", peer=ipeer(group), msg_id=copy["id"], offset_id=0, offset_date=0,
                     add_offset=0, limit=50, max_id=0, min_id=0, hash=0)
    check("getReplies(group, copy) same result", rep.count == 2)
    rep = await call(ca, "messages.getReplies", peer=ipeer(group), msg_id=copy["id"], offset_id=comment2.id, offset_date=0,
                     add_offset=0, limit=50, max_id=0, min_id=0, hash=0)
    check("getReplies pagination (offset_id)", [x.id for x in rep.messages] == [comment.id])

    # unread + readDiscussion
    d = await call(ca, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=post_id)
    check("alice has 2 unread comments", d.unread_count == 2 and d.max_id == comment2.id)
    r = await call(ca, "messages.readDiscussion", peer=ipeer(channel), msg_id=post_id, read_max_id=comment2.id)
    d = await call(ca, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=post_id)
    check("readDiscussion clears unread", d.unread_count == 0 and d.read_inbox_max_id == comment2.id)

    # deleting the post removes the copy and the comments
    r = await call(ca, "channels.deleteMessages", channel=ichan(channel), id=[post_id])
    left = db.get_conn().execute("SELECT COUNT(*) c FROM messages WHERE id IN (?,?,?)", (copy["id"], comment.id, comment2.id)).fetchone()["c"]
    check("deleting the post removes copy + comments", left == 0)
    check("opening comments of a deleted post fails", err_of(await call(cb, "messages.getDiscussionMessage", peer=ipeer(channel), msg_id=post_id)) == "MSG_ID_INVALID")

    # replies in a private chat
    r = await call(ca, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]},
                   message="hi", random_id=6)
    first_id = r.id
    r = await call(cb, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]},
                   message="hello", random_id=7, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": first_id})
    h = await call(ca, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]},
                   offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    reply_tl = [x for x in h.messages if x.message == "hello"][0]
    check("private reply keeps its header", reply_tl.reply_to.reply_to_msg_id == first_id)
    r = await call(cb, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]},
                   message="bad", random_id=8, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": 424242})
    check("reply to unknown message -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
