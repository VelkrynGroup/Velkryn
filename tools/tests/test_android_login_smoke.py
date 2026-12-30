"""Simulates what an Android client does on first login, byte for byte on the wire, against the real
Client/Server code (no socket): handshake -> first request carrying the *handshake* salt -> bad_server_salt
-> resend with the new salt (also inside a container) -> get_future_salts -> auth.sendCode.

Run with:  DISABLE_HR=1 python3 tools/tests/test_android_login_smoke.py
"""
import asyncio
import os
os.environ["VELKRYN_ENFORCE_SALT"] = "1"
os.environ["VELKRYN_NEW_SESSION"] = "0"  # these tests read raw frames one by one
os.environ["VELKRYN_ENFORCE_MSGID"] = "0"   # hand-built frames carry fake timestamps
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_android_login_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL
import test_handshake_smoke as hs  # noqa: E402  (re-patches Server.serve, uses its own `captured`)
from test_handshake_smoke import handshake, client_frame, server_frame_parse  # noqa: E402

I64 = lambda v: v.to_bytes(8, "little", signed=True)
I32 = lambda v: v.to_bytes(4, "little", signed=False)


def sample_init(query):
    return {"_": "invokeWithLayer", "layer": 223, "query": {
        "_": "initConnection", "flags": 0, "api_id": 4, "device_model": "Pixel", "system_version": "SDK 34",
        "app_version": "12.0.0", "system_lang_code": "en", "lang_pack": "android", "lang_code": "en",
        "query": query}}


def flatten(obj):
    """-> list of TL objects from a (possibly container / rpc_result wrapped) server frame."""
    if obj._ == "msg_container":
        out = []
        for inner in obj.messages:
            out.extend(flatten(inner.obj))
        return out
    return [obj]


async def run():
    await m.main()
    pilt = hs.captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    cl, key, kid, _ = await handshake(pilt)
    sid = 0x1122334455667788
    clock = [int(time.time()) << 32]

    def next_id():
        clock[0] += 4
        return clock[0]

    seq = [0]

    def next_seq(content=True):
        v = seq[0] * 2
        if content:
            seq[0] += 1
            v += 1
        return v

    async def send(obj, salt, content=True, msg_id=None):
        cl.conn.sent.clear()
        mid = msg_id or next_id()
        cl.conn.inbox.append(client_frame(key, kid, sid, mid, next_seq(content), TL.from_dict(obj), salt=salt))
        await cl.recv()
        frames = []
        for raw in cl.conn.sent:
            salt_srv, o = server_frame_parse(key, raw)
            frames.append((salt_srv, o))
        return mid, frames

    # Android's first message uses the salt from the handshake (new_nonce ^ server_nonce), never the server's.
    handshake_salt = os.urandom(8)
    cfg_query = {"_": "help.getConfig"}
    mid, frames = await send(sample_init(cfg_query), handshake_salt)
    objs = [o for _, f in frames for o in flatten(f)]
    bad = [o for o in objs if o._ == "bad_server_salt"]
    check("first request with the handshake salt gets exactly one bad_server_salt", len(bad) == 1 and len(objs) == 1)
    new_salt = bad[0].new_server_salt
    check("bad_msg_id is the request's msg_id", bad[0].bad_msg_id == mid)
    check("new salt is acceptable", I64(new_salt) in pilt.valid_salts(kid))

    # resend with the new salt, new msg_id / seq_no (Android re-generates both)
    mid, frames = await send(sample_init(cfg_query), I64(new_salt))
    objs = [o for _, f in frames for o in flatten(f)]
    check("resend is answered with rpc_result(config)",
          len(objs) == 1 and objs[0]._ == "rpc_result" and objs[0].req_msg_id == mid and objs[0].result._ == "config")

    # get_future_salts (bare future_salts answer)
    mid, frames = await send({"_": "get_future_salts", "num": 32}, I64(new_salt))
    objs = [o for _, f in frames for o in flatten(f)]
    check("get_future_salts answered with future_salts",
          len(objs) == 1 and objs[0]._ == "future_salts" and objs[0].req_msg_id == mid)
    now = int(time.time())
    cur = [s for s in objs[0].salts if s.valid_since <= now < s.valid_until]
    check("a future salt valid right now exists and equals the current salt", len(cur) == 1 and cur[0].salt == pilt.salt_for(kid))

    # the same, but wrapped in a container (Android batches requests)
    inner = TL.encode(TL.from_dict({"_": "auth.sendCode", "phone_number": "+79991234567", "api_id": 4,
                                   "api_hash": "x", "settings": TL.from_dict({"_": "codeSettings", "flags": 0})}))
    ack = TL.encode(TL.from_dict({"_": "msgs_ack", "msg_ids": [1, 5]}))
    mid_a, mid_b = next_id(), next_id()
    entries = [I64(mid_a) + I32(next_seq(False)) + I32(len(ack)) + ack,
               I64(mid_b) + I32(next_seq(True)) + I32(len(inner)) + inner]
    container = TL.from_dict({"_": "msg_container", "messages": entries})
    cl.conn.sent.clear()
    cl.conn.inbox.append(client_frame(key, kid, sid, next_id(), next_seq(False), container, salt=I64(new_salt)))
    await cl.recv()
    objs = [o for raw in cl.conn.sent for o in flatten(server_frame_parse(key, raw)[1])]
    names = [o._ for o in objs]
    print("container reply:", names)
    res = [o for o in objs if o._ == "rpc_result" and o.req_msg_id == mid_b]
    check("auth.sendCode in a container is answered", len(res) == 1 and res[0].result._ == "auth.sentCode")

    # the whole thing again but with a bad salt inside a container: bad_msg_id must be the container's id
    cid = next_id()
    cl.conn.sent.clear()
    cl.conn.inbox.append(client_frame(key, kid, sid, cid, next_seq(False), container, salt=handshake_salt))
    await cl.recv()
    objs = [o for raw in cl.conn.sent for o in flatten(server_frame_parse(key, raw)[1])]
    check("bad salt on a container gives bad_server_salt", [o._ for o in objs] == ["bad_server_salt"])

    # Android keeps ONE salt list per DC and uses it on all its connections, which run on different auth keys
    # (permanent / temporary PFS / media). A salt learned on one key must work on another.
    cl2, key2, kid2, _ = await handshake(pilt)
    cl2.conn.sent.clear()
    cl2.conn.inbox.append(client_frame(key2, kid2, 4242, next_id(), 1,
                                       TL.from_dict({"_": "ping", "ping_id": 1}), salt=I64(new_salt)))
    await cl2.recv()
    _, o = server_frame_parse(key2, cl2.conn.sent[-1])
    check("a salt learned on key A is valid on key B (shared salt list of the DC)", o._ == "pong")

    # and the very first message of a fresh key, sent with the handshake salt, needs no bad_server_salt at all
    cl3, key3, kid3, _ = await handshake(pilt)
    cl3.conn.sent.clear()
    cl3.conn.inbox.append(client_frame(key3, kid3, 4343, next_id(), 1, TL.from_dict(sample_init(cfg_query)),
                                       salt=cl3.client_initial_salt))
    await cl3.recv()
    objs = [o for raw in cl3.conn.sent for o in flatten(server_frame_parse(key3, raw)[1])]
    check("first request with the real handshake salt is answered right away",
          len(objs) == 1 and objs[0]._ == "rpc_result" and objs[0].result._ == "config")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
