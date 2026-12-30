"""End-to-end over the real MTProto framing (no socket): handshake -> encrypted messages.sendMessage -> the client
gets its confirmation. Also the retransmission case behind "the message hangs on the clock until the chat is
reopened": the answer is lost with the first connection, the client resends the SAME msg_id on a new connection
(same auth key) and must get an answer there.
Run with:  python3 tools/tests/test_send_roundtrip_smoke.py"""
import asyncio, os, sys, tempfile, time
from pathlib import Path
os.environ["VELKRYN_ENFORCE_MSGID"] = "0"
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(Path(__file__).resolve().parent)); os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_send_roundtrip_test.sqlite3"
if db.DB_PATH.exists(): db.DB_PATH.unlink()
import test_handshake_smoke as hs
import velkryn.server as server_mod
from velkryn.enums import Transport
from velkryn.tl import TL
import velkryn.__main__ as m
from io import BytesIO
from velkryn.tl.types import CoreMessage  # noqa


def answers(key, frames):
    """every (inner) object the server sent, flattened out of msg_containers"""
    out = []
    for f in frames:
        _, obj = hs.server_frame_parse(key, f)
        if obj._ == "msg_container":
            for inner in obj.messages:
                out.append(TL.decode(BytesIO(inner.body)) if hasattr(inner, "body") else inner.obj)
        else:
            out.append(obj)
    return out


def result_of(objs, req_id):
    for o in objs:
        if o._ == "rpc_result" and o.req_msg_id == req_id:
            return o.result
    return None


def new_conn(pilt, template):
    cl = server_mod.Client(server=pilt, transport=Transport.Intermediate, stream=None, peerinfo=("127.0.0.1", 10))
    cl.conn = hs.FakeConn()
    return cl


async def run():
    await m.main()
    pilt = hs.captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    cl, key, kid, _ = await hs.handshake(pilt)
    alice = db.create_user(phone="+10000000101", first_name="Alice")
    bob = db.create_user(phone="+10000000102", first_name="Bob")
    db.bind_session(str(kid), alice["id"])
    salt = pilt.salt_for(kid).to_bytes(8, "little", signed=True)
    now = int(time.time())
    peer = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": 0}
    import velkryn.access_hash as ah_mod
    try:
        peer["access_hash"] = ah_mod.user(bob["id"], alice["id"])
    except Exception:
        pass
    def send_obj(text, rid):
        return TL.from_dict({"_": "messages.sendMessage", "peer": TL.from_dict(peer), "message": text, "random_id": rid})

    # ping_delay_disconnect is sent by clients like ping: even seq_no, no ack needed
    pdd = TL.from_dict({"_": "ping_delay_disconnect", "ping_id": 6, "disconnect_delay": 35})
    check("ping_delay_disconnect is not content-related (clients send it with an even seq_no)",
          server_mod.Client.is_content_related(pdd) is False
          and cl.update_incoming_content_related_msgs(pdd, 4242, 8) == 0)

    # the layer belongs to the auth key: a NEW connection that never sends invokeWithLayer is still answered in the
    # layer the client announced on its first one (otherwise a 227 client gets the classic schema and drops the link)
    import hashlib as _h
    import tgcrypto as _tg
    from velkryn.utils import kdf as _kdf
    def raw_plain(frame):
        mk = frame[8:24]; k, iv = _kdf(key, mk, False)
        return _tg.ige256_decrypt(frame[24:], k, iv)
    cl.conn.inbox.append(hs.client_frame(key, kid, 900, (now << 32) + 40, 1,
        TL.from_dict({"_": "invokeWithLayer", "layer": 227, "query": TL.from_dict({"_": "ping", "ping_id": 1})}), salt=salt))
    await cl.recv()
    clN = new_conn(pilt, cl)
    clN.conn.inbox.append(hs.client_frame(key, kid, 905, (now << 32) + 44, 1, send_obj("layer inherited", 444), salt=salt))
    await clN.recv()
    check("a new connection without invokeWithLayer inherits the key's layer (227 message constructor on the wire)",
          clN.layer == 227 and b"\xd3\xb9\x00\x76" in raw_plain(clN.conn.sent[-1]))
    check("... and the layer survives in the database (a restarted server still knows it)",
          db.get_conn().execute("SELECT layer FROM auth_key_layers WHERE auth_key_id=?", (str(kid),)).fetchone()[0] == 227)
    cl.layer = None
    pilt.key_layers.clear()

    # a connection on a TEMP key (PFS) bound to this permanent key, and one on another key of the same account,
    # inherit the announced layer too
    clT, keyT, kidT, _ = await hs.handshake(pilt)
    import velkryn.methods.db.auth_db as auth_db
    auth_db.bind_temp_key(str(kidT), str(kid), int(time.time()) + 3600)
    check("a temp key bound to the permanent key inherits its layer", pilt.layer_for_key(kidT) == 227)
    clU, keyU, kidU, _ = await hs.handshake(pilt)
    db.bind_session(str(kidU), alice["id"])
    pilt.key_layers.clear()
    check("another key of the same account inherits the account's most recent layer", pilt.layer_for_key(kidU) == 227)
    clZ, keyZ, kidZ, _ = await hs.handshake(pilt)
    check("an unrelated key stays on the classic schema", pilt.layer_for_key(kidZ) is None)
    pilt.key_layers.clear()

    # 1. plain round trip
    mid1 = (now << 32) + 4
    cl.conn.sent.clear()
    cl.conn.inbox.append(hs.client_frame(key, kid, 900, mid1, 1, send_obj("N", 111), salt=salt))
    await cl.recv()
    objs = answers(key, cl.conn.sent)
    res = result_of(objs, mid1)
    check("sendMessage gets an rpc_result", res is not None)
    check("the confirmation is a full updates with updateMessageID(random_id) + updateNewMessage",
          res is not None and res._ == "updates" and res.updates[0]._ == "updateMessageID" and res.updates[0].random_id == 111
          and res.updates[1]._ == "updateNewMessage")

    # 2. the answer is lost with the first connection; same msg_id resent on a NEW connection (same key)
    mid2 = (now << 32) + 8
    cl.conn.sent.clear()
    real_send = cl.conn.send
    async def dead_send(data):
        raise ConnectionResetError("client went away")
    cl.conn.send = dead_send
    cl.conn.inbox.append(hs.client_frame(key, kid, 900, mid2, 3, send_obj("lost answer", 222), salt=salt))
    try:
        await cl.recv()
    except BaseException as e:
        print("   first connection ended with", type(e).__name__)
    cl2 = new_conn(pilt, cl)
    cl2.conn.inbox.append(hs.client_frame(key, kid, 901, mid2, 3, send_obj("lost answer", 222), salt=salt))
    await cl2.recv()
    objs = answers(key, cl2.conn.sent)
    res = result_of(objs, mid2)
    check("the retransmitted request (same msg_id, new connection) is answered", res is not None)
    check("... and the answer confirms the stored message", res is not None and res._ == "updates" and res.updates[0].random_id == 222)
    n = db.get_conn().execute("SELECT COUNT(*) FROM messages WHERE text='lost answer'").fetchone()[0]
    check("the message was stored exactly once", n == 1)

    # 3. the request dies BEFORE an answer exists (handler interrupted): the retransmission must still be answered
    mid3 = (now << 32) + 12
    cl3 = new_conn(pilt, cl)
    calls = {"n": 0}
    orig = pilt.handlers["messages.sendMessage"][0]
    async def boom(client, request, session_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.CancelledError()
        return await orig(client, request, session_id)
    pilt.handlers["messages.sendMessage"][0] = boom
    try:
        cl3.conn.inbox.append(hs.client_frame(key, kid, 902, mid3, 5, send_obj("interrupted", 333), salt=salt))
        try:
            await cl3.recv()
        except BaseException as e:
            print("   interrupted connection ended with", type(e).__name__)
        cl4 = new_conn(pilt, cl)
        cl4.conn.inbox.append(hs.client_frame(key, kid, 903, mid3, 5, send_obj("interrupted", 333), salt=salt))
        await cl4.recv()
        res = result_of(answers(key, cl4.conn.sent), mid3)
        check("a request interrupted before its answer is executed on retransmission (not silently dropped)", res is not None)
    finally:
        pilt.handlers["messages.sendMessage"][0] = orig

    # a 227-only request (sendMessage's constructor id) proves the layer even when invokeWithLayer was never seen
    from velkryn.tl import layers as _tl_layers
    clH, keyH, kidH, _ = await hs.handshake(pilt)
    db.bind_session(str(kidH), alice["id"])
    pilt.key_layers.clear(); db.get_conn().execute("DELETE FROM auth_key_layers"); db.get_conn().commit()
    with _tl_layers.encode_layer(227):     # what a layer-227 client puts on the wire
        frame = hs.client_frame(keyH, kidH, 906, (now << 32) + 48, 1, send_obj("hint", 555),
                                salt=pilt.salt_for(kidH).to_bytes(8, "little", signed=True))
    clH.conn.inbox.append(frame)
    await clH.recv()
    check("a request built from 227-only constructor ids sets the connection to layer 227 (no invokeWithLayer)", clH.layer == 227)
    check("... and the key remembers it", pilt.layer_for_key(kidH) == 227)
    clH2 = new_conn(pilt, cl)
    clH2.conn.inbox.append(hs.client_frame(keyH, kidH, 907, (now << 32) + 52, 1,
                                           TL.from_dict({"_": "ping", "ping_id": 3}), salt=pilt.salt_for(kidH).to_bytes(8, "little", signed=True)))
    await clH2.recv()
    check("a later plain ping connection of that key is on 227 too", clH2.layer == 227)
    pilt.key_layers.clear()

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)

if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
