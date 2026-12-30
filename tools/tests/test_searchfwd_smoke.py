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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_searchfwd_smoke_test.sqlite3"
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

    # ---------------- searchGlobal pagination
    for i in range(7):
        await call(ca, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]},
                   message=f"needle {i}", random_id=900 + i, no_webpage=False)
    await call(ca, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]},
               message="haystack", random_id=999, no_webpage=False)

    async def sg(**kw):
        base = dict(q="needle", filter={"_": "inputMessagesFilterEmpty"}, min_date=0, max_date=0, offset_rate=0,
                    offset_peer={"_": "inputPeerEmpty"}, offset_id=0, limit=3)
        base.update(kw)
        return await call(ca, "messages.searchGlobal", **base)

    p1 = await sg()
    check("page 1: 3 newest, count == total matches (7)", len(p1.messages) == 3 and p1.count == 7)
    check("page 1 has next_rate", getattr(p1, "next_rate", None) is not None)
    last = p1.messages[-1]
    p2 = await sg(offset_rate=last.date, offset_id=last.id)
    check("page 2: 3 more, strictly older, no overlap",
          len(p2.messages) == 3 and not ({x.id for x in p1.messages} & {x.id for x in p2.messages})
          and max(x.id for x in p2.messages) < min(x.id for x in p1.messages))
    last = p2.messages[-1]
    p3 = await sg(offset_rate=last.date, offset_id=last.id)
    check("page 3: the last 1, no next_rate", len(p3.messages) == 1 and getattr(p3, "next_rate", None) is None)
    seen = [x.message for x in p1.messages + p2.messages + p3.messages]
    check("paging walks all 7 in order (newest first)", seen == [f"needle {i}" for i in range(6, -1, -1)])
    p = await sg(max_date=1, limit=50)
    check("max_date bounds the range", len(p.messages) == 0 and p.count == 0)
    p = await sg(min_date=0, max_date=2**31 - 1, limit=50)
    check("wide date range returns everything", len(p.messages) == 7)

    # ---------------- stats.getMessagePublicForwards
    r = await call(ca, "channels.createChannel", broadcast=True, title="Src", about="")
    S = db.get_chat(r.chats[0].id)
    r = await call(ca, "channels.createChannel", broadcast=True, title="PubDst", about="")
    D = db.get_chat(r.chats[0].id)
    r = await call(ca, "channels.createChannel", broadcast=True, title="PrivDst", about="")
    P = db.get_chat(r.chats[0].id)
    await call(ca, "channels.updateUsername", channel=ichan(D), username="pubdst_chan")
    await call(ca, "messages.sendMessage", peer=ipeer(S), message="original post", random_id=1234, no_webpage=False)
    src_id = db.get_chat_history(S["id"], limit=1)[0]["id"]
    for dst, rid in ((D, 2001), (D, 2002), (P, 2003)):
        await call(ca, "messages.forwardMessages", from_peer=ipeer(S), id=[src_id], random_id=[rid],
                   to_peer=ipeer(dst))
    async def pf(**kw):
        base = dict(channel=ichan(S), msg_id=src_id, offset="", limit=100)
        base.update(kw)
        return await call(ca, "stats.getMessagePublicForwards", **base)
    r = await pf()
    check("public forwards: only copies in PUBLIC channels (2 of 3)", r._ == "stats.publicForwards" and r.count == 2
          and len(r.forwards) == 2 and all(f._ == "publicForwardMessage" for f in r.forwards))
    check("public forwards: chats include the destination channel", any(c.id == D["id"] for c in r.chats))
    r1 = await pf(limit=1)
    check("public forwards: paging gives next_offset", len(r1.forwards) == 1 and getattr(r1, "next_offset", None))
    r2 = await pf(limit=1, offset=r1.next_offset)
    check("public forwards: second page is the other copy",
          len(r2.forwards) == 1 and r2.forwards[0].message.id != r1.forwards[0].message.id)
    r = await pf(offset="garbage")
    check("public forwards: bad offset -> OFFSET_INVALID", err_of(r) == "OFFSET_INVALID")
    r = await pf(msg_id=99999999)
    check("public forwards: unknown message -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
