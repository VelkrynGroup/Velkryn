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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_chandiff_smoke_test.sqlite3"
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
        db.journal_channel_updates(payload)  # what the real push_to_users does first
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
        res = TL.from_dict(res) if isinstance(res, dict) else res
        server_mod.Client._journal(res)
        return res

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

    r = await call(ca, "channels.createChannel", megagroup=True, title="Mega", about="")
    M = db.get_chat(r.chats[0].id)
    await call(ca, "channels.inviteToChannel", channel=ichan(M), users=[iuser(bob), iuser(carol)])

    def pts_now():
        return db.get_chat(M["id"])["pts"]

    async def diff(c, since, limit=100):
        return await call(c, "updates.getChannelDifference", channel=ichan(M), filter={"_": "channelMessagesFilterEmpty"},
                          pts=since, limit=limit)

    base = pts_now()
    sent = []
    for i, (who, c) in enumerate(((alice, ca), (bob, cb), (carol, cc), (bob, cb))):
        r = await call(c, "messages.sendMessage", peer=ipeer(M), message=f"msg{i}", random_id=500 + i, no_webpage=False)
    rows = {row["text"]: row["id"] for row in db.get_chat_history(M["id"], limit=50) if row["text"]}
    check("journal: every pts bump of the channel has an event row",
          len(db.get_channel_pts_events(M["id"], base)) == pts_now() - base and pts_now() > base)

    r = await diff(cc, base)
    check("exact replay: channelDifference, final, pts == channel pts",
          r._ == "updates.channelDifference" and r.final and r.pts == pts_now())
    texts = [x.message for x in r.new_messages if getattr(x, "message", None) is not None]
    check("exact replay: the 4 new messages in order", texts == ["msg0", "msg1", "msg2", "msg3"])

    # edit + delete + pin
    await call(cb, "messages.editMessage", peer=ipeer(M), id=rows["msg1"], message="msg1 edited", no_webpage=False)
    await call(ca, "channels.deleteMessages", channel=ichan(M), id=[rows["msg2"], rows["msg3"]])
    await call(ca, "messages.updatePinnedMessage", peer=ipeer(M), id=rows["msg0"])
    mid = pts_now()
    r = await diff(cc, base)
    kinds = [u._ for u in r.other_updates]
    check("replay has edit, delete(2 ids) and pin updates",
          "updateEditChannelMessage" in kinds and "updateDeleteChannelMessages" in kinds
          and "updatePinnedChannelMessages" in kinds)
    dele = next(u for u in r.other_updates if u._ == "updateDeleteChannelMessages")
    check("delete event carries both ids", sorted(dele.messages) == sorted([rows["msg2"], rows["msg3"]]))
    edit = next(u for u in r.other_updates if u._ == "updateEditChannelMessage")
    check("edit replays the CURRENT text", edit.message.message == "msg1 edited")
    check("deleted messages are not resent as new",
          all(getattr(x, "message", "") not in ("msg2", "msg3") for x in r.new_messages))

    # pts arithmetic: every journaled event satisfies prev + pts_count == pts
    ev = db.get_channel_pts_events(M["id"], base)
    chain, prev = True, base
    for e in ev:
        chain &= (prev + e["pts_count"] == e["pts"])
        prev = e["pts"]
    check("journal is a gapless chain (pts == prev + pts_count)", chain and prev == pts_now())

    # paging
    r1 = await diff(cc, base, limit=2)
    check("paging: limit=2 -> final=False, pts = 2nd event", r1._ == "updates.channelDifference" and not r1.final
          and r1.pts == ev[1]["pts"])
    r2 = await diff(cc, r1.pts, limit=100)
    check("paging: second page final=True, reaches channel pts", r2.final and r2.pts == pts_now())

    # up to date
    r = await diff(cc, pts_now())
    check("up to date -> channelDifferenceEmpty", r._ == "updates.channelDifferenceEmpty")

    # gap (client pts not on an event boundary / pre-journal) falls back to the snapshot, still valid
    r = await diff(cc, base - 1 if base > 1 else 0)
    check("pts older than the journal -> snapshot fallback still answers",
          r._ in ("updates.channelDifference", "updates.channelDifferenceTooLong"))

    # idempotent journaling
    n0 = len(db.get_channel_pts_events(M["id"], 0))
    db.journal_channel_updates(TL.from_dict({"_": "updateShort", "update": TL.from_dict({
        "_": "updateDeleteChannelMessages", "channel_id": M["id"], "messages": [1], "pts": pts_now(), "pts_count": 1}),
        "date": 0}))
    check("journaling the same event twice stores it once", len(db.get_channel_pts_events(M["id"], 0)) == n0)

    # non-member still refused
    r = await diff(cd, base)
    check("non-member -> CHANNEL_PRIVATE", err_of(r) == "CHANNEL_PRIVATE")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
