"""Smoke test for the MTProto "core" service methods (velkryn/methods/core/core_api.py,
server.py) and the upload.* layer (velkryn/methods/upload/upload_api.py).

Two harnesses:
  * a REAL `Client` over a fake connection: client->server frames are built and
    encrypted by this test exactly like a Telegram client does (MTProto 2.0),
    pushed through Client.recv() (decrypt -> decode -> handlers -> encrypt) and
    the server's answers are decrypted and decoded again. This is how the
    service messages (get_future_salts, msgs_state_req, msg_resend_req,
    destroy_*, ...) are checked on the wire, including that the bare ones are
    NOT wrapped in rpc_result.
  * plain handler calls (requests round-tripped through the TL codec) for upload.*

A throwaway sqlite database is used and no socket is bound.

Run with:  DISABLE_HR=1 python3 tools/test_core_upload_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
os.environ.setdefault("VELKRYN_ENFORCE_MSGID", "0")
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")  # hand-built frames carry salt 0
os.environ["VELKRYN_NEW_SESSION"] = "0"  # these tests read raw frames one by one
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_core_upload_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.upload.upload_api as upload_api
import velkryn.methods.db.upload_db as udb
from velkryn.enums import Transport
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf
from velkryn.utils import kdf

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"\xff\xd9"


# --------------------------------------------------------------------- wire

class FakeConn:
    """Stands in for the transport: `inbox` is what the client sends,
    `sent` collects what the server writes."""

    def __init__(self):
        self.inbox = []
        self.sent = []
        self.closed = False

    async def recv(self):
        return self.inbox.pop(0)

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True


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


def client_frame(auth_key, auth_key_id, session_id, msg_id, seq_no, obj):
    """Encrypt a client->server message (MTProto 2.0)."""
    body = TL.encode(fill(obj))
    plain = (
        (0).to_bytes(8, "little")  # salt
        + session_id.to_bytes(8, "little", signed=True)
        + msg_id.to_bytes(8, "little", signed=True)
        + seq_no.to_bytes(4, "little")
        + len(body).to_bytes(4, "little")
        + body
    )
    plain += os.urandom(-(len(plain) + 12) % 16 + 12)
    msg_key = hashlib.sha256(auth_key[88 : 88 + 32] + plain).digest()[8:24]
    import tgcrypto

    key, iv = kdf(auth_key, msg_key, True)
    return auth_key_id.to_bytes(8, "little") + msg_key + tgcrypto.ige256_encrypt(plain, key, iv)


def server_frame_parse(auth_key, frame):
    """Decrypt a server->client frame -> list of (msg_id, seq_no, TL object)."""
    import tgcrypto

    msg_key = frame[8:24]
    key, iv = kdf(auth_key, msg_key, False)
    plain = tgcrypto.ige256_decrypt(frame[24:], key, iv)
    assert hashlib.sha256(auth_key[96 : 96 + 32] + plain).digest()[8:24] == msg_key, "bad server msg_key"
    msg_id = int.from_bytes(plain[16:24], "little", signed=True)
    seq_no = int.from_bytes(plain[24:28], "little")
    length = int.from_bytes(plain[28:32], "little")
    obj = TL.decode(BytesIO(plain[32 : 32 + length]))
    if obj._ == "msg_container":
        return [(mm.message_id, mm.seq_no, mm.obj) for mm in obj.messages]
    return [(msg_id, seq_no, obj)]


class Msg:
    def __init__(self, obj, message_id=1, seq_no=0):
        self.obj = obj
        self.message_id = message_id
        self.seq_no = seq_no


class FakeClient:
    """Enough of a Client for plain handler calls."""

    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)

    async def propagate(self, *a, **k):
        return None


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def is_err(r, message):
        return getattr(r, "_", None) == "rpc_error" and r.error_message == message

    # ===================================================== real Client ======
    auth_key = os.urandom(256)
    auth_key_id = int.from_bytes(hashlib.sha1(auth_key).digest()[-8:], "little")
    await pilt.register_auth_key(auth_key_id, auth_key)

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="A")
    db.bind_session(str(auth_key_id), alice["id"])

    client = server_mod.Client(server=pilt, transport=Transport.Intermediate, stream=None, peerinfo=("127.0.0.1", 1))
    client.conn = FakeConn()
    SESSION = 777
    counter = {"n": 0}

    def next_msg_id():
        counter["n"] += 1
        return (int(time.time()) << 32) + counter["n"] * 4

    async def rpc(obj, session_id=SESSION):
        """Send one client message through Client.recv(); return the server's
        answers (flattened) as [(msg_id, seq_no, obj)]."""
        mid = next_msg_id()
        client.conn.sent.clear()
        client.conn.inbox.append(client_frame(auth_key, auth_key_id, session_id, mid, counter["n"] * 2 + 1, obj))
        await client.recv()
        out = []
        for frame in client.conn.sent:
            out += server_frame_parse(auth_key, frame)
        return mid, out

    # --- get_future_salts ---
    mid, out = await rpc({"_": "get_future_salts", "num": 5})
    check("get_future_salts: one bare future_salts (not rpc_result)", len(out) == 1 and out[0][2]._ == "future_salts")
    fs = out[0][2]
    check("future_salts echoes req_msg_id", fs.req_msg_id == mid)
    check("future_salts has the requested count", len(fs.salts) == 5)
    check("future_salts windows are contiguous and cover now",
          all(fs.salts[i].valid_until == fs.salts[i + 1].valid_since for i in range(4))
          and fs.salts[0].valid_since <= fs.now < fs.salts[0].valid_until)
    check("future_salts carry the salt the server really uses", all(s.salt == pilt.salt_for(auth_key_id, s.valid_since) for s in fs.salts))
    _, out = await rpc({"_": "get_future_salts", "num": 1000})
    check("get_future_salts clamps num to 64", len(out[0][2].salts) == 64)
    _, out = await rpc({"_": "get_future_salts", "num": 0})
    check("get_future_salts clamps num to >= 1", len(out[0][2].salts) == 1)

    # --- ping / ping_delay_disconnect ---
    _, out = await rpc({"_": "ping", "ping_id": 42})
    check("ping -> bare pong", out[0][2]._ == "pong" and out[0][2].ping_id == 42)
    mid, out = await rpc({"_": "ping_delay_disconnect", "ping_id": 43, "disconnect_delay": 1})
    check("ping_delay_disconnect -> pong", out[0][2]._ == "pong" and out[0][2].msg_id == mid)
    check("ping_delay_disconnect arms a timer", client._disconnect_timer is not None)
    await rpc({"_": "ping_delay_disconnect", "ping_id": 44, "disconnect_delay": 0})
    check("delay 0 cancels the timer", client._disconnect_timer is None)
    await rpc({"_": "ping_delay_disconnect", "ping_id": 45, "disconnect_delay": 1})
    await asyncio.sleep(1.3)
    check("connection is closed when no new ping arrives in time", client.conn.closed and client._closing)
    client.conn.closed = False
    client._closing = False

    # --- msgs_state_req ---
    mid_a, _ = await rpc({"_": "ping", "ping_id": 1})
    mid_future = ((int(time.time()) + 3600) << 32) + 4
    mid_old = ((int(time.time()) - 86400) << 32) + 4
    mid_unseen = next_msg_id() + 400
    mid_s, out = await rpc({"_": "msgs_state_req", "msg_ids": [mid_a, mid_future, mid_old, mid_unseen]})
    info = out[0][2]
    check("msgs_state_info is bare and echoes req_msg_id", info._ == "msgs_state_info" and info.req_msg_id == mid_s)
    check("known message: received (4) + no-ack-needed (16) for a ping", info.info[0] & 4 and info.info[0] & 16)
    check("msg_id far in the future -> 3", info.info[1] == 3)
    check("msg_id long ago and unknown -> 1", info.info[2] == 1)
    check("recent unseen msg_id -> 2", info.info[3] == 2)
    mid_q, _ = await rpc({"_": "help.getNearestDc"})
    _, out = await rpc({"_": "msgs_state_req", "msg_ids": [mid_q]})
    check("answered query is marked processed+answered (4|32|64)", out[0][2].info[0] == 4 | 32 | 64)

    # --- msg_container: inner messages are tracked and answered ---
    inner1, inner2 = next_msg_id(), next_msg_id()
    parts = []
    for imid, iseq, iobj in ((inner1, 1, {"_": "get_future_salts", "num": 2}), (inner2, 3, {"_": "help.getNearestDc"})):
        body = TL.encode(fill(iobj))
        parts.append(imid.to_bytes(8, "little") + iseq.to_bytes(4, "little") + len(body).to_bytes(4, "little") + body)
    mid_c, out = await rpc({"_": "msg_container", "messages": parts})
    kinds = sorted(o[2]._ for o in out)
    check("msg_container: both inner requests are answered", kinds == ["future_salts", "rpc_result"])
    _, out = await rpc({"_": "msgs_state_req", "msg_ids": [inner1, inner2]})
    check("msg_container: inner msg_ids are tracked as received", all(b & 4 for b in out[0][2].info))

    # --- rpc_drop_answer ---
    mid_q, out_q = await rpc({"_": "help.getNearestDc"})
    check("setup: getNearestDc answered inside rpc_result", out_q[0][2]._ == "rpc_result" and out_q[0][2].req_msg_id == mid_q)
    ans_msg_id, ans_seq = out_q[0][0], out_q[0][1]
    _, out = await rpc({"_": "rpc_drop_answer", "req_msg_id": mid_q})
    r = out[0][2].result
    check("rpc_drop_answer -> rpc_answer_dropped with the real msg_id/seq_no",
          r._ == "rpc_answer_dropped" and r.msg_id == ans_msg_id and r.seq_no == ans_seq and r.bytes > 0)
    _, out = await rpc({"_": "rpc_drop_answer", "req_msg_id": mid_q})
    check("second drop -> rpc_answer_unknown", out[0][2].result._ == "rpc_answer_unknown")
    _, out = await rpc({"_": "rpc_drop_answer", "req_msg_id": 12345})
    check("unknown request -> rpc_answer_unknown", out[0][2].result._ == "rpc_answer_unknown")

    # --- msg_resend_req ---
    mid_q, out_q = await rpc({"_": "help.getNearestDc"})
    ans_msg_id = out_q[0][0]
    _, out = await rpc({"_": "msg_resend_req", "msg_ids": [ans_msg_id, 999]})
    check("msg_resend_req resends the stored answer under its ORIGINAL msg_id",
          len(out) == 1 and out[0][0] == ans_msg_id and out[0][2]._ == "rpc_result" and out[0][2].req_msg_id == mid_q)
    _, out = await rpc({"_": "msg_resend_req", "msg_ids": [999]})
    check("msg_resend_req for unknown ids sends nothing", out == [])

    # --- invoke wrappers ---
    _, out = await rpc({"_": "invokeAfterMsgs", "msg_ids": [1, 2], "query": {"_": "help.getNearestDc"}})
    check("invokeAfterMsgs runs the query", out[0][2]._ == "rpc_result" and out[0][2].result._ == "nearestDc")
    _, out = await rpc({"_": "invokeWithMessagesRange", "range": {"_": "messageRange", "min_id": 1, "max_id": 5},
                        "query": {"_": "help.getNearestDc"}})
    check("invokeWithMessagesRange runs the query", out[0][2].result._ == "nearestDc")
    _, out = await rpc({"_": "invokeWithMessagesRange", "range": {"_": "messageRange", "min_id": 9, "max_id": 5},
                        "query": {"_": "help.getNearestDc"}})
    check("invokeWithMessagesRange rejects an inverted range", is_err(out[0][2].result, "MSG_RANGE_INVALID"))
    for name, extra in (
        ("invokeWithGooglePlayIntegrity", {"nonce": "n", "token": "t"}),
        ("invokeWithApnsSecret", {"nonce": "n", "secret": "s"}),
        ("invokeWithReCaptcha", {"token": "t"}),
    ):
        _, out = await rpc({"_": name, **extra, "query": {"_": "help.getNearestDc"}})
        check(f"{name} runs the query", out[0][2].result._ == "nearestDc")
    _, out = await rpc({"_": "invokeWithTakeout", "takeout_id": 5, "query": {"_": "help.getNearestDc"}})
    check("invokeWithTakeout -> TAKEOUT_INVALID", is_err(out[0][2].result, "TAKEOUT_INVALID"))
    _, out = await rpc({"_": "invokeWithBusinessConnection", "connection_id": "x", "query": {"_": "help.getNearestDc"}})
    check("invokeWithBusinessConnection -> CONNECTION_ID_INVALID", is_err(out[0][2].result, "CONNECTION_ID_INVALID"))

    # --- updates.* over the wire ---
    _, out = await rpc({"_": "updates.getState"})
    check("updates.getState answers updates.state", out[0][2].result._ == "updates.state")
    _, out = await rpc({"_": "updates.getDifference", "pts": -1, "date": 0, "qts": 0})
    check("updates.getDifference rejects negative pts", is_err(out[0][2].result, "PERSISTENT_TIMESTAMP_INVALID"))
    _, out = await rpc({"_": "updates.getChannelDifference", "channel": {"_": "inputChannelEmpty"},
                        "filter": {"_": "channelMessagesFilterEmpty"}, "pts": 1, "limit": 10})
    check("updates.getChannelDifference: empty channel -> CHANNEL_INVALID", is_err(out[0][2].result, "CHANNEL_INVALID"))
    # unauthenticated session
    stranger_key = os.urandom(256)
    stranger_id = int.from_bytes(hashlib.sha1(stranger_key).digest()[-8:], "little")
    await pilt.register_auth_key(stranger_id, stranger_key)
    stranger = server_mod.Client(server=pilt, transport=Transport.Intermediate, stream=None, peerinfo=("127.0.0.1", 2))
    stranger.conn = FakeConn()
    stranger.conn.inbox.append(client_frame(stranger_key, stranger_id, 5, next_msg_id(), 1, {"_": "updates.getState"}))
    await stranger.recv()
    res = server_frame_parse(stranger_key, stranger.conn.sent[-1])[0][2].result
    check("updates.getState without login -> AUTH_KEY_UNREGISTERED", is_err(res, "AUTH_KEY_UNREGISTERED"))

    # --- destroy_session ---
    await rpc({"_": "ping", "ping_id": 1}, session_id=900)  # makes session 900 known
    _, out = await rpc({"_": "destroy_session", "session_id": 900})
    check("destroy_session of a known session -> ok", out[0][2].result._ == "destroy_session_ok")
    _, out = await rpc({"_": "destroy_session", "session_id": 900})
    check("destroying it again -> destroy_session_none", out[0][2].result._ == "destroy_session_none")
    _, out = await rpc({"_": "destroy_session", "session_id": 31337})
    check("destroying a never-seen session -> destroy_session_none", out[0][2].result._ == "destroy_session_none")

    # --- upload.* over the wire (bare TL objects, real Client) ---
    _, out = await rpc({"_": "upload.saveFilePart", "file_id": 1, "file_part": 0, "bytes": b""})
    check("saveFilePart over the wire: FILE_PART_EMPTY", is_err(out[0][2].result, "FILE_PART_EMPTY"))

    # --- destroy_auth_key (last: it kills the key) ---
    _, out = await rpc({"_": "destroy_auth_key"})
    check("destroy_auth_key -> destroy_auth_key_ok", out[0][2].result._ == "destroy_auth_key_ok")
    check("key is gone from memory and db", auth_key_id not in pilt.auth_keys and db.load_auth_key(str(auth_key_id)) is None)
    check("its session was logged out", db.get_session(str(auth_key_id)) is None)
    check("the connection is flagged for closing", client._closing)
    client.conn.sent.clear()
    client.conn.inbox.append(client_frame(auth_key, auth_key_id, SESSION, next_msg_id(), 99, {"_": "ping", "ping_id": 1}))
    client._closing = False
    try:
        await client.recv()
        rejected = False
    except Exception as e:  # Disconnection
        rejected = type(e).__name__ == "Disconnection"
    check("a destroyed key is refused afterwards (even on the same live connection)", rejected)
    status = await pilt.destroy_auth_key(auth_key_id)
    check("destroying it twice -> none", status == "none")

    # ========================================================= upload.* =====
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="B")
    db.bind_session("222", bob["id"])
    cb = FakeClient(pilt, 222)
    anon = FakeClient(pilt, 333)

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        if isinstance(res, dict):
            res = TL.from_dict(res)
        return TL.decode(BytesIO(TL.encode(res))) if res._ not in ("vector",) else res

    # --- saveFilePart / saveBigFilePart validation ---
    r = await call(anon, "upload.saveFilePart", file_id=5, file_part=0, bytes=b"x" * 10)
    check("saveFilePart needs a login", is_err(r, "AUTH_KEY_UNREGISTERED"))
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=-1, bytes=b"x" * 10)
    check("negative part -> FILE_PART_INVALID", is_err(r, "FILE_PART_INVALID"))
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=3000, bytes=b"x" * 10)
    check("part 3000 -> FILE_PART_INVALID", is_err(r, "FILE_PART_INVALID"))
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=0, bytes=b"")
    check("empty part -> FILE_PART_EMPTY", is_err(r, "FILE_PART_EMPTY"))
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=0, bytes=b"x" * (512 * 1024 + 1))
    check("part > 512 KiB -> FILE_PART_TOO_BIG", is_err(r, "FILE_PART_TOO_BIG"))
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=0, bytes=b"A" * 1000)
    check("saveFilePart ok", r._ == "boolTrue")
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=1, bytes=b"B" * 500)
    check("saveFilePart part 1 ok", r._ == "boolTrue")
    r = await call(cb, "upload.saveFilePart", file_id=5, file_part=1, bytes=b"C" * 500)
    check("re-sending a part overwrites it", r._ == "boolTrue")
    check("assemble_file joins the parts in order", db.assemble_file(5) == b"A" * 1000 + b"C" * 500)
    check("assemble_file removed the parts and their meta",
          db.assemble_file(5) == b"" and db.get_conn().execute("SELECT COUNT(*) c FROM file_part_meta WHERE file_id=5").fetchone()["c"] == 0)

    half = 256 * 1024
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=0, file_total_parts=0, bytes=b"x" * half)
    check("big: 0 total parts -> FILE_PARTS_INVALID", is_err(r, "FILE_PARTS_INVALID"))
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=0, file_total_parts=8001, bytes=b"x" * half)
    check("big: >8000 total parts -> FILE_PARTS_INVALID", is_err(r, "FILE_PARTS_INVALID"))
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=3, file_total_parts=3, bytes=b"x" * half)
    check("big: part >= total -> FILE_PART_INVALID", is_err(r, "FILE_PART_INVALID"))
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=0, file_total_parts=3, bytes=b"x" * 1000 + b"y")
    check("big: odd size of a non-last part -> FILE_PART_SIZE_INVALID", is_err(r, "FILE_PART_SIZE_INVALID"))
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=0, file_total_parts=3, bytes=b"a" * half)
    check("big part 0 ok", r._ == "boolTrue")
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=1, file_total_parts=4, bytes=b"b" * half)
    check("big: changing total_parts mid-upload -> FILE_PARTS_INVALID", is_err(r, "FILE_PARTS_INVALID"))
    r = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=1, file_total_parts=3, bytes=b"b" * half)
    r2 = await call(cb, "upload.saveBigFilePart", file_id=6, file_part=2, file_total_parts=3, bytes=b"c" * 123)
    check("big: last part may have any size", r._ == "boolTrue" and r2._ == "boolTrue")
    check("big file assembles", db.assemble_file(6) == b"a" * half + b"b" * half + b"c" * 123)

    # stale uploads are purged
    db.get_conn().execute("INSERT INTO file_parts (file_id, part, data, created_at) VALUES (77, 0, x'00', 1)")
    db.get_conn().commit()
    check("purge_stale_parts drops abandoned uploads", udb.purge_stale_parts() >= 1
          and db.get_conn().execute("SELECT COUNT(*) c FROM file_parts WHERE file_id=77").fetchone()["c"] == 0)

    # --- getFile ---
    payload = bytes(range(256)) * 1200  # 307200 bytes
    doc = db.add_media_file("document", bob["id"], "video/mp4", payload, file_name="a.mp4")
    loc = {"_": "inputDocumentFileLocation", "id": doc["id"], "access_hash": doc["access_hash"],
           "file_reference": b"", "thumb_size": ""}
    r = await call(anon, "upload.getFile", location=loc, offset=0, limit=4096, precise=False, cdn_supported=False)
    check("getFile needs a login", is_err(r, "AUTH_KEY_UNREGISTERED"))
    r = await call(cb, "upload.getFile", location=loc, offset=0, limit=4096, precise=False, cdn_supported=False)
    check("getFile first chunk", r._ == "upload.file" and r.bytes == payload[:4096] and r.type._ == "storage.fileMp4")
    for label, bad in (("a wrong access_hash", doc["access_hash"] ^ 1), ("access_hash 0", 0)):
        r = await call(cb, "upload.getFile", location=dict(loc, access_hash=bad), offset=0, limit=4096,
                       precise=False, cdn_supported=False)
        check(f"getFile with {label} is refused (id alone is not enough)", r._ == "rpc_error")
    r = await call(cb, "upload.getFile", location=loc, offset=4096 * 10, limit=4096, precise=False, cdn_supported=False)
    check("getFile honours offset", r.bytes == payload[40960:45056])
    r = await call(cb, "upload.getFile", location=loc, offset=len(payload) - 100, limit=4096, precise=False, cdn_supported=False)
    check("getFile last (short) chunk", r.bytes == payload[-100:])
    r = await call(cb, "upload.getFile", location=loc, offset=len(payload), limit=4096, precise=False, cdn_supported=False)
    check("getFile at EOF -> empty bytes", r._ == "upload.file" and r.bytes == b"")
    r = await call(cb, "upload.getFile", location=loc, offset=len(payload) + 4096, limit=4096, precise=False, cdn_supported=False)
    check("getFile past EOF -> empty bytes", r._ == "upload.file" and r.bytes == b"")
    r = await call(cb, "upload.getFile", location=loc, offset=-1, limit=4096, precise=False, cdn_supported=False)
    check("getFile negative offset -> OFFSET_INVALID", is_err(r, "OFFSET_INVALID"))
    r = await call(cb, "upload.getFile", location=loc, offset=0, limit=0, precise=False, cdn_supported=False)
    check("getFile limit 0 -> LIMIT_INVALID", is_err(r, "LIMIT_INVALID"))
    r = await call(cb, "upload.getFile", location=loc, offset=0, limit=1024 * 1024 + 4096, precise=False, cdn_supported=False)
    check("getFile limit > 1 MiB -> LIMIT_INVALID", is_err(r, "LIMIT_INVALID"))
    r = await call(cb, "upload.getFile", location=loc, offset=0, limit=1024 * 1024, precise=True, cdn_supported=True)
    check("getFile limit == 1 MiB (precise, cdn_supported) returns the whole file", r.bytes == payload)
    r = await call(cb, "upload.getFile", location=dict(loc, id=1), offset=0, limit=4096, precise=False, cdn_supported=False)
    check("getFile unknown file -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))
    r = await call(cb, "upload.getFile", location={"_": "inputFileLocation", "volume_id": 1, "local_id": 1, "secret": 1,
                                                    "file_reference": b""}, offset=0, limit=4096, precise=False, cdn_supported=False)
    check("getFile unsupported location kind -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))

    # --- getFileHashes ---
    r = await call(cb, "upload.getFileHashes", location=loc, offset=0)
    hs = r.data
    check("getFileHashes: ceil(size/128KiB) blocks", len(hs) == 3 and [h.offset for h in hs] == [0, 131072, 262144])
    check("getFileHashes: limits and sha256",
          [h.limit for h in hs] == [131072, 131072, len(payload) - 262144]
          and hs[0].hash == hashlib.sha256(payload[:131072]).digest()
          and hs[2].hash == hashlib.sha256(payload[262144:]).digest())
    r = await call(cb, "upload.getFileHashes", location=loc, offset=131072)
    check("getFileHashes honours offset", [h.offset for h in r.data] == [131072, 262144])
    r = await call(cb, "upload.getFileHashes", location=loc, offset=10 ** 9)
    check("getFileHashes past EOF -> empty vector", len(r.data) == 0)
    r = await call(cb, "upload.getFileHashes", location=loc, offset=-5)
    check("getFileHashes negative offset -> OFFSET_INVALID", is_err(r, "OFFSET_INVALID"))
    r = await call(cb, "upload.getFileHashes", location=dict(loc, id=1), offset=0)
    check("getFileHashes unknown file -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))
    r = await call(anon, "upload.getFileHashes", location=loc, offset=0)
    check("getFileHashes needs a login", is_err(r, "AUTH_KEY_UNREGISTERED"))

    # --- getWebFile ---
    ah = udb.add_web_file("https://example.com/pic.png", "image/png", b"\x89PNG" + b"p" * 5000)
    wl = {"_": "inputWebFileLocation", "url": "https://example.com/pic.png", "access_hash": ah}
    r = await call(cb, "upload.getWebFile", location=wl, offset=0, limit=4096)
    check("getWebFile serves a published web file", r._ == "upload.webFile" and r.size == 5004 and len(r.bytes) == 4096
          and r.mime_type == "image/png" and r.file_type._ == "storage.filePng")
    r = await call(cb, "upload.getWebFile", location=wl, offset=4096, limit=4096)
    check("getWebFile offset/limit", len(r.bytes) == 5004 - 4096)
    r = await call(cb, "upload.getWebFile", location=dict(wl, access_hash=ah + 1), offset=0, limit=4096)
    check("getWebFile wrong access_hash -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))
    r = await call(cb, "upload.getWebFile", location=dict(wl, url="https://nope"), offset=0, limit=4096)
    check("getWebFile unknown url -> WEBFILE_NOT_AVAILABLE", is_err(r, "WEBFILE_NOT_AVAILABLE"))
    r = await call(cb, "upload.getWebFile", location=wl, offset=-1, limit=4096)
    check("getWebFile bad offset -> OFFSET_INVALID", is_err(r, "OFFSET_INVALID"))
    r = await call(cb, "upload.getWebFile", location=wl, offset=0, limit=0)
    check("getWebFile bad limit -> LIMIT_INVALID", is_err(r, "LIMIT_INVALID"))
    r = await call(anon, "upload.getWebFile", location=wl, offset=0, limit=4096)
    check("getWebFile needs a login", is_err(r, "AUTH_KEY_UNREGISTERED"))
    geo = {"_": "inputWebFileGeoPointLocation", "geo_point": {"_": "inputGeoPoint", "lat": 10.0, "long": 20.0},
           "access_hash": 0, "w": 256, "h": 256, "zoom": 15, "scale": 1}
    r = await call(cb, "upload.getWebFile", location=geo, offset=0, limit=4096)
    check("getWebFile map tile -> a PNG of w*scale x h*scale", getattr(r, "_", "") == "upload.webFile" and r.mime_type == "image/png"
          and r.bytes[:8] == b"\x89PNG\r\n\x1a\n" and int.from_bytes(r.bytes[16:20], "big") == 256 and int.from_bytes(r.bytes[20:24], "big") == 256)
    r = await call(cb, "upload.getWebFile", location=dict(geo, scale=2), offset=0, limit=65536)
    check("getWebFile map tile @2x is 512 px wide", int.from_bytes(r.bytes[16:20], "big") == 512)
    r = await call(cb, "upload.getWebFile", location=dict(geo, zoom=3), offset=0, limit=4096)
    check("getWebFile map tile with bad zoom -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))

    # album art: embedded ID3v2.3 APIC, ID3v2.4 and ID3v2.2 PIC
    def frame23(fid, content):
        return fid + len(content).to_bytes(4, "big") + b"\x00\x00" + content

    def synchsafe(n):
        return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])

    cover = b"\xff\xd8\xff\xe0COVER" + b"\x07" * 50 + b"\xff\xd9"
    title = frame23(b"TIT2", b"\x00song")
    apic = frame23(b"APIC", b"\x00" + b"image/jpeg\x00" + b"\x03" + b"front\x00" + cover)
    body = title + apic + b"\x00" * 20
    mp3 = b"ID3\x03\x00\x00" + synchsafe(len(body)) + body + b"\xff\xfb" + b"\x00" * 100
    check("id3_cover (v2.3)", upload_api.id3_cover(mp3) == (cover, "image/jpeg"))
    body4 = (b"TIT2" + synchsafe(5) + b"\x00\x00" + b"\x00song"
             + b"APIC" + synchsafe(len(b"\x00image/png\x00\x03\x00") + len(cover)) + b"\x00\x00"
             + b"\x00image/png\x00\x03\x00" + cover)
    check("id3_cover (v2.4, png)", upload_api.id3_cover(b"ID3\x04\x00\x00" + synchsafe(len(body4)) + body4) ==
          (cover, "image/png"))
    pic2 = b"PIC" + (len(b"\x00JPG\x03\x00") + len(cover)).to_bytes(3, "big") + b"\x00JPG\x03\x00" + cover
    check("id3_cover (v2.2 PIC)", upload_api.id3_cover(b"ID3\x02\x00\x00" + synchsafe(len(pic2)) + pic2) ==
          (cover, "image/jpeg"))
    check("id3_cover: no tag / no cover -> None", upload_api.id3_cover(b"nothing") is None
          and upload_api.id3_cover(b"ID3\x03\x00\x00" + synchsafe(len(title)) + title) is None)

    song = db.add_media_file("document", bob["id"], "audio/mpeg", mp3, file_name="s.mp3")
    albumloc = {"_": "inputWebFileAudioAlbumThumbLocation", "small": False,
                "document": {"_": "inputDocument", "id": song["id"], "access_hash": song["access_hash"], "file_reference": b""}}
    r = await call(cb, "upload.getWebFile", location=albumloc, offset=0, limit=4096)
    check("getWebFile album thumb returns the embedded cover", r._ == "upload.webFile" and r.bytes == cover
          and r.mime_type == "image/jpeg" and r.file_type._ == "storage.fileJpeg")
    plain_song = db.add_media_file("document", bob["id"], "audio/mpeg", b"\xff\xfb" + b"\x00" * 100,
                                   file_name="p.mp3", thumb=JPEG, thumb_w=10, thumb_h=10)
    r = await call(cb, "upload.getWebFile", offset=0, limit=4096,
                   location=dict(albumloc, document=dict(albumloc["document"], id=plain_song["id"])))
    check("getWebFile album thumb falls back to the stored thumbnail", r._ == "upload.webFile" and r.bytes == JPEG)
    bare_song = db.add_media_file("document", bob["id"], "audio/mpeg", b"\xff\xfb" + b"\x00" * 100, file_name="b.mp3")
    r = await call(cb, "upload.getWebFile", offset=0, limit=4096,
                   location=dict(albumloc, document=dict(albumloc["document"], id=bare_song["id"])))
    check("getWebFile album thumb without any art -> WEBFILE_NOT_AVAILABLE", is_err(r, "WEBFILE_NOT_AVAILABLE"))
    r = await call(cb, "upload.getWebFile", offset=0, limit=4096,
                   location=dict(albumloc, document=dict(albumloc["document"], id=1)))
    check("getWebFile album thumb of an unknown document -> LOCATION_INVALID", is_err(r, "LOCATION_INVALID"))
    r = await call(cb, "upload.getWebFile", offset=0, limit=4096,
                   location={"_": "inputWebFileAudioAlbumThumbLocation", "small": True, "title": "t", "performer": "p"})
    check("getWebFile album thumb by title only -> WEBFILE_NOT_AVAILABLE", is_err(r, "WEBFILE_NOT_AVAILABLE"))

    # --- CDN ---
    r = await call(cb, "upload.getCdnFile", file_token=b"tok", offset=0, limit=4096)
    check("getCdnFile -> FILE_TOKEN_INVALID", is_err(r, "FILE_TOKEN_INVALID"))
    r = await call(cb, "upload.getCdnFile", file_token=b"tok", offset=-1, limit=4096)
    check("getCdnFile bad offset -> OFFSET_INVALID", is_err(r, "OFFSET_INVALID"))
    r = await call(cb, "upload.getCdnFile", file_token=b"tok", offset=0, limit=0)
    check("getCdnFile bad limit -> LIMIT_INVALID", is_err(r, "LIMIT_INVALID"))
    r = await call(cb, "upload.reuploadCdnFile", file_token=b"tok", request_token=b"r")
    check("reuploadCdnFile -> FILE_TOKEN_INVALID", is_err(r, "FILE_TOKEN_INVALID"))
    r = await call(cb, "upload.getCdnFileHashes", file_token=b"tok", offset=0)
    check("getCdnFileHashes -> FILE_TOKEN_INVALID", is_err(r, "FILE_TOKEN_INVALID"))

    # --- every upload.* / core function of the schema has a handler ---
    wanted = [
        "get_future_salts", "msgs_state_req", "msg_resend_req", "rpc_drop_answer", "destroy_session",
        "destroy_auth_key", "ping", "ping_delay_disconnect", "http_wait", "invokeAfterMsg", "invokeAfterMsgs",
        "invokeWithLayer", "invokeWithoutUpdates", "invokeWithMessagesRange", "invokeWithTakeout",
        "invokeWithBusinessConnection", "invokeWithGooglePlayIntegrity", "invokeWithApnsSecret",
        "invokeWithReCaptcha", "initConnection",
        "updates.getState", "updates.getDifference", "updates.getChannelDifference",
        "upload.saveFilePart", "upload.saveBigFilePart", "upload.getFile", "upload.getWebFile",
        "upload.getCdnFile", "upload.reuploadCdnFile", "upload.getCdnFileHashes", "upload.getFileHashes",
    ]
    missing = [w for w in wanted if not pilt.handlers.get(w)]
    check(f"all core/updates/upload methods have a handler (missing: {missing})", not missing)
    dup = [w for w in wanted if len(pilt.handlers.get(w, [])) > 1]
    check(f"no method is registered twice (dups: {dup})", not dup)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
