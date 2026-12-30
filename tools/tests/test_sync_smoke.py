"""Smoke test: transport framing + synchronisation (updates.getState /
getDifference / getChannelDifference) of the server.

Drives the REAL Client/Server code with an in-memory connection and a tiny
MTProto client side (AES-IGE with a fixed auth key), so what is checked is
what a real client would see on its socket: msg_id / seq_no of the replies,
containers, error codes, the catch-up after being offline, ...

Run with:  DISABLE_HR=1 python3 tools/test_sync_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
os.environ.setdefault("VELKRYN_ENFORCE_MSGID", "0")
os.environ.setdefault("VELKRYN_DEDUP_MSGID", "0")   # this test reuses msg_ids for different requests
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")  # hand-built frames carry salt 0
os.environ["VELKRYN_NEW_SESSION"] = "0"  # these tests read raw frames one by one
import hashlib
import os
import struct
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import tgcrypto

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_sync_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.enums import Transport
from velkryn.server import Client
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf, MSG_CONTAINER_CID
from velkryn.utils import kdf

AUTH_KEY = bytes((i * 7 + 3) % 256 for i in range(256))
AUTH_KEY_ID = int.from_bytes(hashlib.sha1(AUTH_KEY).digest()[-8:], "little")


class FakeConn:
    """Stands in for the transport: records the frames the server writes and
    hands it the frames we queue."""

    def __init__(self):
        self.out: list[bytes] = []
        self.inq: list[bytes] = []

    async def init(self):
        return self

    async def send(self, data: bytes):
        self.out.append(data)

    async def recv(self) -> bytes:
        return self.inq.pop(0)

    async def close(self):
        pass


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


def enc(name, **fields) -> bytes:
    return TL.encode(fill({"_": name, **fields}))


def client_frame(session_id: int, msg_id: int, seq_no: int, body: bytes, auth_key=AUTH_KEY, auth_key_id=AUTH_KEY_ID):
    data = (
        bytes(8)
        + struct.pack("<q", session_id)
        + struct.pack("<q", msg_id)
        + struct.pack("<i", seq_no)
        + struct.pack("<i", len(body))
        + body
    )
    padding = os.urandom(-(len(data) + 12) % 16 + 12)
    msg_key = hashlib.sha256(auth_key[88 : 88 + 32] + data + padding).digest()[8:24]
    key, iv = kdf(auth_key, msg_key, True)
    return struct.pack("<q", auth_key_id) + msg_key + tgcrypto.ige256_encrypt(data + padding, key, iv)


def server_frame(frame: bytes, auth_key=AUTH_KEY):
    """Decrypt one frame written by the server -> (msg_id, seq_no, TL object)."""
    msg_key = frame[8:24]
    ct = frame[24:]
    assert len(ct) % 16 == 0, f"server ciphertext is {len(ct)} bytes (not a multiple of 16)"
    key, iv = kdf(auth_key, msg_key, False)
    plain = tgcrypto.ige256_decrypt(ct, key, iv)
    assert hashlib.sha256(auth_key[96 : 96 + 32] + plain).digest()[8:24] == msg_key, "bad msg_key on server frame"
    msg_id = struct.unpack("<q", plain[16:24])[0]
    seq_no = struct.unpack("<i", plain[24:28])[0]
    length = struct.unpack("<i", plain[28:32])[0]
    return msg_id, seq_no, TL.decode(BytesIO(plain[32 : 32 + length]))


def container_bytes(items: list[tuple[int, int, bytes]]) -> bytes:
    out = struct.pack("<I", MSG_CONTAINER_CID) + struct.pack("<i", len(items))
    for msg_id, seq_no, body in items:
        out += struct.pack("<q", msg_id) + struct.pack("<i", seq_no) + struct.pack("<i", len(body)) + body
    return out


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id
        self.seq_no = 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def new_client():
        c = Client(server=pilt, transport=Transport.Intermediate, stream=None, peerinfo=("127.0.0.1", 1))
        c.conn = FakeConn()
        c.auth_data = SimpleNamespace(auth_key=AUTH_KEY, auth_key_id=AUTH_KEY_ID)
        pilt.auth_keys[AUTH_KEY_ID] = (AUTH_KEY, c.auth_data)
        return c

    SESSION = 0x1122334455667788

    # the framing tests below run as a logged-in user: an unauthorised
    # session is (correctly) answered AUTH_KEY_UNREGISTERED by updates.*
    framing_user = db.create_user(phone="10000000009", first_name="Framing", last_name="F")
    db.bind_session(str(AUTH_KEY_ID), framing_user["id"])

    async def feed(client, body, msg_id, seq_no=1):
        client.conn.inq.append(client_frame(SESSION, msg_id, seq_no, body))
        await client.recv()

    # ------------------------------------------------------------------ containers
    c = new_client()
    get_config = enc(
        "invokeWithLayer",
        layer=223,
        query={
            "_": "initConnection",
            "api_id": 1, "device_model": "t", "system_version": "t", "app_version": "t",
            "system_lang_code": "en", "lang_pack": "", "lang_code": "en",
            "query": {"_": "help.getConfig"},
        },
    )
    get_state = enc("updates.getState")
    await feed(
        c,
        container_bytes([(1000 * 4, 1, get_config), (1001 * 4, 3, get_state)]),
        msg_id=1002 * 4,
        seq_no=0,
    )
    frames = [server_frame(f) for f in c.conn.out]
    check("container request -> exactly one frame back", len(frames) == 1)
    outer_id, outer_seq, outer = frames[0]
    check("... it is a msg_container with 2 rpc_results",
          outer._ == "msg_container" and len(outer.messages) == 2
          and all(x.obj._ == "rpc_result" for x in outer.messages))
    inner_ids = [x.message_id for x in outer.messages]
    check("... outer msg_id differs from every inner msg_id (client would drop a duplicate)",
          outer_id not in inner_ids)
    check("... inner msg_ids are unique and increasing", len(set(inner_ids)) == 2 and inner_ids == sorted(inner_ids))
    check("... the container itself is not content-related (even seq_no)", outer_seq % 2 == 0)
    check("... inner results are content-related (odd seq_no)", all(x.seq_no % 2 == 1 for x in outer.messages))
    check("... results answer the right requests",
          [x.obj.req_msg_id for x in outer.messages] == [1000 * 4, 1001 * 4])

    # one unknown constructor inside a container must not kill the others
    c = new_client()
    unknown = struct.pack("<I", 0x12345678) + bytes(8)
    await feed(
        c,
        container_bytes([(2000 * 4, 1, unknown), (2001 * 4, 3, get_state)]),
        msg_id=2002 * 4,
        seq_no=0,
    )
    frames = [server_frame(f) for f in c.conn.out]
    answers = {}
    for _, _, obj in frames:
        items = obj.messages if obj._ == "msg_container" else [SimpleNamespace(obj=obj)]
        for x in items:
            if x.obj._ == "rpc_result":
                answers[x.obj.req_msg_id] = x.obj.result
    check("unknown constructor in a container: the good request is still answered",
          2001 * 4 in answers and answers[2001 * 4]._ == "updates.state")
    check("... and the bad one gets a 400 rpc_error (not silence)",
          2000 * 4 in answers and answers[2000 * 4]._ == "rpc_error" and answers[2000 * 4].error_code == 400)

    # ------------------------------------------------------------------ errors are final (never 5xx)
    c = new_client()
    await feed(c, enc("help.getNearestDc"), msg_id=3000 * 4)
    frames = [server_frame(f) for f in c.conn.out]
    res = frames[0][2].result if frames and frames[0][2]._ == "rpc_result" else None
    # whatever it answers, a 5xx would make clients retry forever
    check("unimplemented/unknown request never answered with a 5xx (clients retry those forever)",
          res is not None and not (res._ == "rpc_error" and res.error_code >= 500))

    async def boom(client, request, session_id):
        raise RuntimeError("boom " + "x" * 5000)

    pilt.handlers["help.getAppConfig"].insert(0, boom)
    c = new_client()
    await feed(c, enc("help.getAppConfig", hash=0), msg_id=3100 * 4)
    frames = [server_frame(f) for f in c.conn.out]
    res = frames[0][2].result
    check("a crashing handler is answered with a final 4xx error, not a retry-forever 5xx",
          res._ == "rpc_error" and 400 <= res.error_code < 500)
    pilt.handlers["help.getAppConfig"].pop(0)

    # ------------------------------------------------------------------ wrappers
    # invokeWithTakeout only forwards for a takeout id issued by
    # account.initTakeoutSession
    fc = SimpleNamespace(auth_data=SimpleNamespace(auth_key_id=AUTH_KEY_ID), server=pilt, layer=223)
    takeout = await pilt.handlers["account.initTakeoutSession"][0](
        fc, Msg(TL.decode(BytesIO(enc("account.initTakeoutSession", flags=0)))), 1
    )
    takeout_id = takeout["id"] if isinstance(takeout, dict) else takeout.id
    for wrapper, extra in (
        ("invokeAfterMsgs", {"msg_ids": [1]}),
        ("invokeWithTakeout", {"takeout_id": takeout_id}),
        ("invokeWithMessagesRange", {"range": {"_": "messageRange", "min_id": 0, "max_id": 0}}),
        ("invokeWithBusinessConnection", {"connection_id": "x"}),
        ("invokeWithoutUpdates", {}),
    ):
        c = new_client()
        await feed(c, enc(wrapper, **extra, query={"_": "updates.getState"}), msg_id=3200 * 4)
        frames = [server_frame(f) for f in c.conn.out]
        r = frames[0][2].result if frames and frames[0][2]._ == "rpc_result" else None
        if wrapper == "invokeWithBusinessConnection":
            # no business connections exist on this server: the wrapper is
            # understood and answered with its own error
            check(f"{wrapper}(updates.getState) is answered CONNECTION_ID_INVALID",
                  r is not None and r._ == "rpc_error" and r.error_message == "CONNECTION_ID_INVALID")
            continue
        check(f"{wrapper}(updates.getState) is unwrapped and answered", r is not None and r._ == "updates.state")

    # ---- replay protection: the same msg_id is never executed twice for one auth key (even on another connection)
    os.environ["VELKRYN_DEDUP_MSGID"] = "1"
    c1 = new_client()
    await feed(c1, enc("updates.getState"), msg_id=9100 * 4)
    first = [server_frame(f) for f in c1.conn.out]
    check("dedup: first delivery is answered (updates.state)",
          bool(first) and first[0][2]._ == "rpc_result" and first[0][2].result._ == "updates.state")
    c2 = new_client()                     # another connection, same auth key = a replaying / reconnecting client
    await feed(c2, enc("get_future_salts", num=3), msg_id=9100 * 4)     # same msg_id, DIFFERENT (forged) body
    again = [server_frame(f) for f in c2.conn.out]
    inner = [x.obj for x in again[0][2].messages] if again and again[0][2]._ == "msg_container" else []
    check("dedup: the replayed msg_id is not executed (the forged body is ignored)",
          not any(getattr(o, "_", "") == "future_salts" for o in inner))
    check("dedup: the cached answer of the original query is re-sent",
          len(inner) == 1 and inner[0]._ == "rpc_result" and inner[0].req_msg_id == 9100 * 4)
    c3 = new_client()
    await feed(c3, enc("updates.getState"), msg_id=9101 * 4)
    check("dedup: a fresh msg_id still works", any(server_frame(f)[2]._ == "rpc_result" for f in c3.conn.out))
    os.environ["VELKRYN_DEDUP_MSGID"] = "0"

    c = new_client()
    await feed(c, enc("get_future_salts", num=3), msg_id=3300 * 4)
    frames = [server_frame(f) for f in c.conn.out]
    # future_salts is a bare answer (req_msg_id inside), not wrapped in rpc_result
    r = frames[0][2] if frames and frames[0][2]._ == "future_salts" else None
    check("get_future_salts is answered with future_salts", r is not None and r.req_msg_id == 3300 * 4)

    # ------------------------------------------------------------------ transports
    from velkryn.connection import TCPIntermediatePadded, TCPFull
    from velkryn.utils.buffered_stream import BufferedStream

    class W:
        def __init__(self):
            self.buf = b""

        def write(self, d):
            self.buf += d

        async def drain(self):
            pass

    class S:
        def __init__(self):
            self.w = W()

        def write(self, d):
            self.w.write(d)

        async def drain(self):
            pass

    s = S()
    t = TCPIntermediatePadded(stream=s)
    payload = bytes(range(24)) + bytes(16)  # 40 bytes: not a multiple of 16
    await t.send(payload)
    declared = struct.unpack("<I", s.w.buf[:4])[0]
    check("padded intermediate: declared length == bytes actually written (else the stream desyncs)",
          declared == len(s.w.buf) - 4)

    # TCPFull must survive a skipped seq_no without wedging every later frame
    from zlib import crc32

    def full_frame(seq, body):
        head = struct.pack("<I", 12 + len(body)) + struct.pack("<I", seq) + body
        return head + struct.pack("<I", crc32(head))

    class R:
        def __init__(self, data):
            self.data = data

        async def read(self, n=...):
            if n is ...:
                n = len(self.data)
            if len(self.data) < n:
                from velkryn.exceptions import Disconnection
                raise Disconnection()
            d, self.data = self.data[:n], self.data[n:]
            return d

    tf = TCPFull(stream=R(full_frame(0, b"A" * 8) + full_frame(5, b"B" * 8) + full_frame(6, b"C" * 8)))
    got = []
    for _ in range(3):
        try:
            got.append(await tf.recv())
        except AssertionError:
            got.append(None)
    check("TCPFull: one out-of-order seq_no does not make every later frame fail",
          got[2] == b"C" * 8)

    # ------------------------------------------------------------------ sync (getState / getDifference)
    def attach(conn):
        pilt.clients.setdefault(str(conn.auth_data.auth_key_id), set()).add(conn)
        return conn

    class Conn:
        def __init__(self, auth_key_id):
            self.server = pilt
            self.layer = 223
            self.session_id = auth_key_id
            self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)
            self.got = []
            self.no_updates = False

        async def propagate(self, *a, **k):
            return None

        async def send(self, payload, session_id=0):
            self.got.append(payload)

    async def call(client, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, client)))))
        res = await pilt.handlers[name][0](client, Msg(req), 1)
        assert res is not None, f"{name}: no result"
        return TL.from_dict(res) if isinstance(res, dict) else res

    alice = db.create_user(phone="10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="10000000002", first_name="Bob", last_name="B")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    a1 = attach(Conn(111))   # alice online
    # bob is OFFLINE (no live connection)
    bob_cli = SimpleNamespace(auth_data=SimpleNamespace(auth_key_id=222), server=pilt, layer=223)
    alice_cli = a1

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    st0 = await call(bob_cli, "updates.getState")
    for i, text in enumerate(("one", "two", "three")):
        await call(alice_cli, "messages.sendMessage", peer=ip(bob), message=text, random_id=9000 + i,
                   no_webpage=False, silent=False, background=False, clear_draft=False)
    st1 = await call(bob_cli, "updates.getState")
    check("offline bob: pts advanced by 3", st1.pts == st0.pts + 3)

    d = await call(bob_cli, "updates.getDifference", pts=st0.pts, date=0, qts=0)
    check("getDifference returns ALL 3 missed messages (used to be only the last one)",
          d._ == "updates.difference" and [x.message for x in d.new_messages] == ["one", "two", "three"])
    check("... state is bob's current pts", d.state.pts == st1.pts)
    check("... sender user object is included", any(u.id == alice["id"] for u in d.users))

    d2 = await call(bob_cli, "updates.getDifference", pts=st1.pts, date=0, qts=0)
    check("up to date -> differenceEmpty", d2._ == "updates.differenceEmpty")

    d3 = await call(bob_cli, "updates.getDifference", pts=st0.pts, pts_limit=2, date=0, qts=0)
    check("pts_limit=2 -> differenceSlice with 2 messages and an intermediate state",
          d3._ == "updates.differenceSlice" and len(d3.new_messages) == 2
          and d3.intermediate_state.pts == st0.pts + 2)
    d4 = await call(bob_cli, "updates.getDifference", pts=d3.intermediate_state.pts, date=0, qts=0)
    check("... the next call finishes the rest", d4._ == "updates.difference" and [x.message for x in d4.new_messages] == ["three"])

    # retry of the same sendMessage must not duplicate
    before = len(db.get_history(alice["id"], bob["id"], limit=50))
    res = await call(alice_cli, "messages.sendMessage", peer=ip(bob), message="one", random_id=9000,
                     no_webpage=False, silent=False, background=False, clear_draft=False)
    after = len(db.get_history(alice["id"], bob["id"], limit=50))
    check("retried sendMessage (same random_id) does not post twice", before == after and res._ == "updateShortSentMessage")

    # read receipt: bob reads -> alice learns (updateReadHistoryOutbox), replayable too
    a1.got.clear()
    sa0 = await call(alice_cli, "updates.getState")
    await call(bob_cli, "messages.readHistory", peer=ip(alice), max_id=0)
    outs = [u for p in a1.got for u in (getattr(p, "updates", None) or []) if u._ == "updateReadHistoryOutbox"]
    check("readHistory pushes updateReadHistoryOutbox to the sender", len(outs) == 1 and outs[0].peer.user_id == bob["id"])
    da = await call(alice_cli, "updates.getDifference", pts=sa0.pts, date=0, qts=0)
    check("... and getDifference replays it for a client that missed the push",
          da._ == "updates.difference" and any(u._ == "updateReadHistoryOutbox" for u in da.other_updates))

    # client AHEAD of the server must be re-based, not told "nothing new"
    dz = await call(bob_cli, "updates.getDifference", pts=st1.pts + 5000, date=0, qts=0)
    check("client pts ahead of server -> difference carrying the server's pts",
          dz._ == "updates.difference" and dz.state.pts == (await call(bob_cli, "updates.getState")).pts)

    # a pts event nobody described (kind 'other') falls back to the snapshot
    db.alloc_user_pts(bob["id"], 1)
    st2 = await call(bob_cli, "updates.getState")
    dq = await call(bob_cli, "updates.getDifference", pts=st2.pts - 1, date=0, qts=0)
    check("unreplayable event -> snapshot fallback, still a valid difference", dq._ == "updates.difference")

    # invokeWithoutUpdates sockets get no pushes
    nu = attach(Conn(111))
    nu.no_updates = True
    a1.got.clear(); nu.got.clear()
    await pilt.push_to_users({alice["id"]}, TL.from_dict({"_": "updateShort", "update": TL.from_dict({"_": "updateUserStatus", "user_id": 1, "status": TL.from_dict({"_": "userStatusOnline", "expires": 1})}), "date": 1}))
    check("push skips invokeWithoutUpdates sockets (no duplicate deliveries)", len(a1.got) == 1 and not nu.got)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
