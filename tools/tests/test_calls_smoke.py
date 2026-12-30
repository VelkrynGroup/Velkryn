"""Smoke test for calls.py + turn.py (1:1 audio and video calls, reflector, STUN/TURN).

Run with:  DISABLE_HR=1 python3 tools/tests/test_calls_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_calls_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.phone.calls as cl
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

    push_meta = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))
            push_meta.append((i, exclude_client, kw))

    pilt.push_to_users = fake_push
    ok = []
    await asyncio.sleep(0.1)
    if cl._TURN is not None:                    # the one register() started (fixed port): replace by a private one
        cl._TURN.close(); cl._TURN = None
    turn_srv = await cl.start_turn(port=0, host="127.0.0.1")

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    bot, token = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("Helper", "helper_bot")
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    for i, u in enumerate((alice, bob, bot, carol), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cbot, cc = (FakeClient(pilt, i) for i in (1, 2, 3, 4))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def A(o, name, default=None):
        try:
            return getattr(o, name)
        except AttributeError:
            return default

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def iuser(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def pushed_updates(uid, typ):
        out = []
        for i, payload in pushed:
            if i == uid:
                payload = TL.decode(BytesIO(TL.encode(payload)))   # also proves the push is serialisable
                for u in (A(payload, "updates", None) or [A(payload, "update")]):
                    if u is not None and u._ == typ:
                        out.append(u)
        return out

    async def wait_push(uid, typ, tries=200):
        for _ in range(tries):
            r = pushed_updates(uid, typ)
            if r:
                return r[-1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"no {typ} pushed")

    import hashlib, socket
    import struct as _st0
    from velkryn.utils.gen_primes import CURRENT_DH_PRIME as P
    def dh(seed):
        return pow(3, (1 << 200) + seed, P).to_bytes(256, "big")
    ga, gb = dh(1), dh(2)
    gah = hashlib.sha256(ga).digest()
    proto = {"_": "phoneCallProtocol", "udp_p2p": True, "udp_reflector": True, "min_layer": 65, "max_layer": 92,
             "library_versions": ["2.4.4", "7.0.0"]}
    proto_b = {**proto, "min_layer": 80, "max_layer": 110, "library_versions": ["7.0.0", "9.0.0"]}
    reason = lambda n: {"_": "phoneCallDiscardReason" + n}
    peer = lambda c: {"_": "inputPhoneCall", "id": c.id, "access_hash": c.access_hash}

    r = await call(ca, "phone.getCallConfig")
    check("getCallConfig -> dataJSON", r._ == "dataJSON")

    # ---------- requestCall validation ----------
    check("call self -> USER_ID_INVALID", err_of(await call(ca, "phone.requestCall", user_id={"_": "inputUserSelf"}, random_id=1, g_a_hash=gah, protocol=proto)) == "USER_ID_INVALID")
    check("call bot -> USER_ID_INVALID", err_of(await call(ca, "phone.requestCall", user_id=iuser(bot), random_id=1, g_a_hash=gah, protocol=proto)) == "USER_ID_INVALID")
    check("bad layer range -> CALL_PROTOCOL_FLAGS_INVALID", err_of(await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=1, g_a_hash=gah, protocol={**proto, "min_layer": 90, "max_layer": 10})) == "CALL_PROTOCOL_FLAGS_INVALID")
    cl.CALL_FLOOD_LIMIT = 1000
    check("short g_a_hash -> DH_G_A_INVALID", err_of(await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=1, g_a_hash=b"x" * 5, protocol=proto)) == "DH_G_A_INVALID")
    check("no p2p/reflector -> CALL_PROTOCOL_FLAGS_INVALID", err_of(await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=1, g_a_hash=gah, protocol={**proto, "udp_p2p": False, "udp_reflector": False})) == "CALL_PROTOCOL_FLAGS_INVALID")

    # ---------- full happy path ----------
    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=100, g_a_hash=gah, protocol=proto)
    pc = r.phone_call
    check("requestCall -> phoneCallWaiting", r._ == "phone.phoneCall" and pc._ == "phoneCallWaiting" and pc.admin_id == alice["id"] and pc.participant_id == bob["id"])
    cid = pc.id
    up = await wait_push(bob["id"], "updatePhoneCall")
    check("bob pushed phoneCallRequested(g_a_hash)", up.phone_call._ == "phoneCallRequested" and up.phone_call.g_a_hash == gah and up.phone_call.id == cid)
    r2 = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=100, g_a_hash=gah, protocol=proto)
    check("retry same random_id -> same call", r2.phone_call.id == cid)
    pb = {"_": "inputPhoneCall", "id": cid, "access_hash": up.phone_call.access_hash}
    pa = peer(pc)

    check("stranger can't touch call", err_of(await call(cc, "phone.receivedCall", peer=pa)) == "CALL_PEER_INVALID")
    check("wrong access_hash", err_of(await call(cb, "phone.receivedCall", peer={**pb, "access_hash": 1})) == "CALL_PEER_INVALID")
    check("caller can't receivedCall", err_of(await call(ca, "phone.receivedCall", peer=pa)) == "CALL_PEER_INVALID")
    check("receivedCall -> true", is_true(await call(cb, "phone.receivedCall", peer=pb)))
    up = await wait_push(alice["id"], "updatePhoneCall")
    check("alice pushed phoneCallWaiting with receive_date (ringing)", up.phone_call._ == "phoneCallWaiting" and A(up.phone_call, "receive_date"))

    check("accept by caller -> CALL_PEER_INVALID", err_of(await call(ca, "phone.acceptCall", peer=pa, g_b=gb, protocol=proto_b)) == "CALL_PEER_INVALID")
    check("accept bad g_b -> DH_G_B_INVALID", err_of(await call(cb, "phone.acceptCall", peer=pb, g_b=b"\x00" * 255 + b"\x02", protocol=proto_b)) == "DH_G_B_INVALID")
    check("accept incompatible layers -> CALL_PROTOCOL_LAYER_INVALID", err_of(await call(cb, "phone.acceptCall", peer=pb, g_b=gb, protocol={**proto_b, "min_layer": 200, "max_layer": 210})) == "CALL_PROTOCOL_LAYER_INVALID")
    r = await call(cb, "phone.acceptCall", peer=pb, g_b=gb, protocol=proto_b)
    check("acceptCall -> phoneCallWaiting", r.phone_call._ == "phoneCallWaiting")
    up = await wait_push(alice["id"], "updatePhoneCall")
    check("alice pushed phoneCallAccepted(g_b)", up.phone_call._ == "phoneCallAccepted" and up.phone_call.g_b == gb)
    check("accept twice -> CALL_ALREADY_ACCEPTED", err_of(await call(cb, "phone.acceptCall", peer=pb, g_b=gb, protocol=proto_b)) == "CALL_ALREADY_ACCEPTED")

    check("confirm by callee -> CALL_PEER_INVALID", err_of(await call(cb, "phone.confirmCall", peer=pb, g_a=ga, key_fingerprint=7, protocol=proto)) == "CALL_PEER_INVALID")
    check("confirm wrong g_a (hash mismatch) -> DH_G_A_INVALID", err_of(await call(ca, "phone.confirmCall", peer=pa, g_a=dh(99), key_fingerprint=7, protocol=proto)) == "DH_G_A_INVALID")
    r = await call(ca, "phone.confirmCall", peer=pa, g_a=ga, key_fingerprint=-7, protocol=proto)
    c1 = r.phone_call
    check("confirmCall -> phoneCall for caller (g_b, relay connection, fingerprint)",
          c1._ == "phoneCall" and c1.g_a_or_b == gb and c1.key_fingerprint == -7 and len(c1.connections) == 2
          and c1.connections[0]._ == "phoneConnection" and c1.connections[0].port == cl.UDP_PORT and len(c1.connections[0].peer_tag) == 16 and c1.p2p_allowed)
    check("negotiated protocol = intersection", c1.protocol.min_layer == 80 and c1.protocol.max_layer == 92 and list(c1.protocol.library_versions) == ["7.0.0"])
    up = await wait_push(bob["id"], "updatePhoneCall")
    check("bob pushed phoneCall(g_a) with same tag", up.phone_call._ == "phoneCall" and up.phone_call.g_a_or_b == ga and up.phone_call.connections[0].peer_tag == c1.connections[0].peer_tag and up.phone_call.key_fingerprint == -7)
    check("confirm retry -> same phoneCall", (await call(ca, "phone.confirmCall", peer=pa, g_a=ga, key_fingerprint=-7, protocol=proto)).phone_call._ == "phoneCall")

    # ---------- busy ----------
    r = await call(cc, "phone.requestCall", user_id=iuser(bob), random_id=1, g_a_hash=gah, protocol=proto)
    check("calling a user in a call -> phoneCallDiscarded(busy)", r.phone_call._ == "phoneCallDiscarded" and r.phone_call.reason._ == "phoneCallDiscardReasonBusy")
    check("busy: bob not rung", len([u for u in pushed_updates(bob["id"], "updatePhoneCall") if u.phone_call._ == "phoneCallRequested"]) == 1)

    # ---------- signalling ----------
    check("signaling -> true", is_true(await call(ca, "phone.sendSignalingData", peer=pa, data=b"sig-1")))
    s = await wait_push(bob["id"], "updatePhoneCallSignalingData")
    check("bob got signalling data", s.phone_call_id == cid and s.data == b"sig-1")
    check("signaling empty -> DATA_INVALID", err_of(await call(ca, "phone.sendSignalingData", peer=pa, data=b"")) == "DATA_INVALID")
    check("save debug/log -> true", is_true(await call(ca, "phone.saveCallDebug", peer=pa, debug={"_": "dataJSON", "data": "{}"})))

    # ---------- relay ----------
    tagA = bytes(c1.connections[0].peer_tag)
    tagB = tagA[:12] + b"\x0a\x0b\x0c\x0d"          # tgcalls: same 12 bytes, own random last 4
    sent = []
    class FakeTransport:
        def sendto(self, data, addr): sent.append((data, addr))
    relay = cl.CallRelay(); relay.connection_made(FakeTransport())
    relay.datagram_received(tagA + b"hello", ("1.1.1.1", 1000))
    check("relay: first packet goes nowhere", sent == [])
    relay.datagram_received(tagB + b"world", ("2.2.2.2", 2000))
    check("relay: tags that differ in the last 4 bytes still meet", sent == [(tagB + b"world", ("1.1.1.1", 1000))])
    sent.clear()
    ping = tagB + b"\xff" * 12 + b"\xfe\xff\xff\xff" + b"12345678"
    relay.datagram_received(ping, ("2.2.2.2", 2000))
    reply = sent[0][0] if len(sent) == 1 and sent[0][1] == ("2.2.2.2", 2000) else b""
    import struct as _st
    check("relay: ping answered (to sender only) with udpReflector.selfInfo",
          len(reply) == 16 + 12 + 4 + 4 + 8 + 16 + 4 and reply[:16] == tagB and reply[16:28] == b"\xff" * 12
          and _st.unpack("<I", reply[28:32])[0] == 0xC01572C7 and reply[36:44] == b"12345678"
          and reply[44:60] == b"\x00" * 10 + b"\xff\xff" + bytes([2, 2, 2, 2]) and _st.unpack("<i", reply[60:64])[0] == 2000
          and abs(_st.unpack("<i", reply[32:36])[0] - int(time.time())) < 5)
    sent.clear()
    relay.datagram_received(tagA + b"\xff" * 12 + b"junk-request", ("1.1.1.1", 1000))
    check("relay: other reflector requests are never forwarded", sent == [])
    relay.datagram_received(b"\x01" * 16 + b"x", ("3.3.3.3", 3))
    check("relay: unknown tag dropped", sent == [])
    relay.datagram_received(tagA + b"x" * (cl.MAX_PACKET), ("1.1.1.1", 1000))
    check("relay: oversized packet dropped", sent == [])
    for i in range(6):
        relay.datagram_received(tagA + b"p", ("9.9.9." + str(i), 5000 + i))
    check("relay: at most MAX_ADDRS_PER_CALL addresses per call", len(relay.peers[cl._tag_key(tagA)]) <= cl.MAX_ADDRS_PER_CALL)
    relay2 = cl.CallRelay(); relay2.connection_made(FakeTransport()); sent.clear()
    relay2.datagram_received(tagA + b"a", ("1.1.1.1", 1)); relay2.datagram_received(tagA + b"b", ("2.2.2.2", 2))
    for _ in range(cl.PACKET_BURST * 2):
        relay2.datagram_received(tagA + b"flood", ("2.2.2.2", 2))
    check("relay: per-call packet budget enforced", cl.PACKET_BURST * 0.9 < len(sent) < cl.PACKET_BURST * 1.2)

    # ---------- hangup with duration ----------
    await asyncio.sleep(1.1)
    r = await call(ca, "phone.discardCall", peer=pa, duration=5, reason=reason("Hangup"), connection_id=0)
    check("discardCall -> updates with phoneCallDiscarded + service message",
          r._ == "updates" and [u._ for u in r.updates] == ["updatePhoneCall", "updateNewMessage"]
          and r.updates[0].phone_call._ == "phoneCallDiscarded" and 1 <= r.updates[0].phone_call.duration <= 4
          and r.updates[0].phone_call.need_rating)
    msg = r.updates[1].message
    check("service message messageActionPhoneCall (out for caller)", msg._ == "messageService" and msg.action._ == "messageActionPhoneCall" and msg.action.call_id == cid and 1 <= msg.action.duration <= 4 and msg.out)
    d = await wait_push(bob["id"], "updateNewMessage")
    check("bob got the service message (incoming)", d.message.action._ == "messageActionPhoneCall" and not d.message.out)
    dp = [u for u in pushed_updates(bob["id"], "updatePhoneCall")][-1]
    check("bob got phoneCallDiscarded", dp.phone_call._ == "phoneCallDiscarded" and dp.phone_call.id == cid)
    check("discard twice -> CALL_ALREADY_DECLINED", err_of(await call(cb, "phone.discardCall", peer=pb, duration=0, reason=reason("Hangup"), connection_id=0)) == "CALL_ALREADY_DECLINED")
    check("signal after discard -> CALL_ALREADY_DECLINED", err_of(await call(ca, "phone.sendSignalingData", peer=pa, data=b"x")) == "CALL_ALREADY_DECLINED")
    check("tag removed from relay", cl._tag_key(tagA) not in cl._TAGS)
    check("rating bad -> RATING_INVALID", err_of(await call(ca, "phone.setCallRating", peer=pa, rating=9, comment="")) == "RATING_INVALID")
    check("rating -> updates", (await call(ca, "phone.setCallRating", peer=pa, rating=5, comment="ok"))._ == "updates")
    # history shows the call
    hist = await call(ca, "messages.getHistory", peer=ip(bob), offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    check("history contains the call", any(getattr(x, "_", "") == "messageService" and x.action._ == "messageActionPhoneCall" for x in hist.messages))

    # ---------- decline while ringing / cancel / timeout ----------
    r = await call(cb, "phone.requestCall", user_id=iuser(alice), random_id=200, g_a_hash=gah, protocol=proto)
    c2 = r.phone_call; pa2 = peer(c2)
    up = await wait_push(alice["id"], "updatePhoneCall")
    pb2 = {"_": "inputPhoneCall", "id": c2.id, "access_hash": c2.access_hash}
    r = await call(ca, "phone.discardCall", peer=pb2, duration=0, reason=reason("Busy"), connection_id=0)
    check("callee declines -> discarded busy, no duration", r.updates[0].phone_call.reason._ == "phoneCallDiscardReasonBusy" and A(r.updates[0].phone_call, "duration") in (None, 0) and not A(r.updates[0].phone_call, "need_rating"))
    check("declined: message action reason busy", r.updates[1].message.action.reason._ == "phoneCallDiscardReasonBusy")

    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=201, g_a_hash=gah, protocol=proto)
    c3 = r.phone_call
    check("caller cancels while waiting", r.phone_call._ == "phoneCallWaiting")
    r = await call(ca, "phone.discardCall", peer=peer(c3), duration=0, reason=reason("Missed"), connection_id=0)
    check("cancel -> discarded missed", r.updates[0].phone_call.reason._ == "phoneCallDiscardReasonMissed")

    # server-side ring timeout
    cl.RING_TIMEOUT = 1
    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=202, g_a_hash=gah, protocol=proto)
    c4 = r.phone_call
    n = len(pushed_updates(bob["id"], "updatePhoneCall"))
    await asyncio.sleep(1.5)
    dd = pushed_updates(bob["id"], "updatePhoneCall")[-1]
    check("ring timeout -> bob gets phoneCallDiscarded(missed)", len(pushed_updates(bob["id"], "updatePhoneCall")) > n and dd.phone_call._ == "phoneCallDiscarded" and dd.phone_call.reason._ == "phoneCallDiscardReasonMissed")
    check("timeout call is finished in db", cl._call(c4.id)["state"] == "discarded")

    # new call ends my stale one
    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=203, g_a_hash=gah, protocol=proto)
    c5 = r.phone_call
    r = await call(ca, "phone.requestCall", user_id=iuser(carol), random_id=204, g_a_hash=gah, protocol=proto)
    check("new call ends caller's previous unanswered call", cl._call(c5.id)["state"] == "discarded" and r.phone_call._ == "phoneCallWaiting")

    # privacy / block
    db.block_user(bob["id"], alice["id"])
    check("blocked -> USER_IS_BLOCKED", err_of(await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=300, g_a_hash=gah, protocol=proto)) == "USER_IS_BLOCKED")
    db.unblock_user(bob["id"], alice["id"])
    db.set_privacy_rule(bob["id"], "PhoneCall", "nobody", [], [])
    check("privacy nobody -> USER_PRIVACY_RESTRICTED", err_of(await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=301, g_a_hash=gah, protocol=proto)) == "USER_PRIVACY_RESTRICTED")
    uf = await call(ca, "users.getFullUser", id=iuser(bob))
    check("userFull: phone_calls_available + private", uf.full_user.phone_calls_available and uf.full_user.phone_calls_private)
    uf = await call(ca, "users.getFullUser", id=iuser(carol))
    check("userFull: carol callable", uf.full_user.phone_calls_available and not uf.full_user.phone_calls_private)


    # ======================= second round: everything beyond the basics =======================
    def reset_calls():
        db.get_conn().execute("UPDATE phone_calls SET state='discarded'"); db.get_conn().commit()
        cl._TAGS.clear(); cl._FLOOD.clear()
    reset_calls()
    db.set_privacy_rule(bob["id"], "PhoneCall", "everyone", [], [])
    for i, u in ((5, bob), (6, alice)):
        db.bind_session(str(i), u["id"])
    cb2, ca2 = FakeClient(pilt, 5), FakeClient(pilt, 6)

    async def handshake(caller_c, callee_c, caller, callee, rid, video=False, **kw):
        extra = {"video": True} if video else {}
        r = await call(caller_c, "phone.requestCall", user_id=iuser(callee), random_id=rid, g_a_hash=gah, protocol=proto, **extra)
        pc_ = r.phone_call
        up_ = await wait_push(callee["id"], "updatePhoneCall")
        pcal = {"_": "inputPhoneCall", "id": pc_.id, "access_hash": pc_.access_hash}
        return pc_, up_, pcal

    # ---------- video flag travels through every constructor ----------
    pcv, upv, pav = await handshake(ca, cb, alice, bob, 400, video=True)
    check("video: phoneCallWaiting.video", pcv.video)
    check("video: phoneCallRequested.video", upv.phone_call.video)
    await call(cb, "phone.acceptCall", peer=pav, g_b=gb, protocol=proto_b)
    check("video: phoneCallAccepted.video", (await wait_push(alice["id"], "updatePhoneCall")).phone_call.video)
    r = await call(ca, "phone.confirmCall", peer=pav, g_a=ga, key_fingerprint=1, protocol=proto)
    check("video: phoneCall.video", r.phone_call.video and (await wait_push(bob["id"], "updatePhoneCall")).phone_call.video)
    r = await call(ca, "phone.discardCall", peer=pav, duration=0, reason=reason("Hangup"), connection_id=0)
    check("video: phoneCallDiscarded.video + messageActionPhoneCall.video", r.updates[0].phone_call.video and r.updates[1].message.action.video)
    uf = await call(ca, "users.getFullUser", id=iuser(bob))
    check("userFull: video_calls_available", uf.full_user.video_calls_available)
    uf = await call(ca, "users.getFullUser", id={"_": "inputUserSelf"})
    check("userFull(self): no calls to yourself", not uf.full_user.phone_calls_available and not uf.full_user.video_calls_available)

    # ---------- several devices ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 410)
    n_meta = len(push_meta)
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)
    gone = [(i, ex, kw) for (i, ex, kw), (j, pl) in zip(push_meta[n_meta:], pushed[n_meta:])
            if i == bob["id"] and any(u._ == "updatePhoneCall" and u.phone_call._ == "phoneCallDiscarded"
                                       for u in TL.decode(BytesIO(TL.encode(pl))).updates)]
    check("accept: callee's other devices get phoneCallDiscarded, accepting device's connections excluded",
          len(gone) == 1 and gone[0][1] is cb and gone[0][2].get("exclude_same_session") is True)
    check("second device accepting too late -> CALL_ALREADY_ACCEPTED", err_of(await call(cb2, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)) == "CALL_ALREADY_ACCEPTED")
    check("other device of callee can't drive the call (discard)", err_of(await call(cb2, "phone.discardCall", peer=pa_, duration=0, reason=reason("Hangup"), connection_id=0)) == "CALL_PEER_INVALID")
    check("other device of callee may signal (camera negotiation must never be blocked by device binding)", is_true(await call(cb2, "phone.sendSignalingData", peer=pa_, data=b"x")))
    check("other device of caller can't confirm", err_of(await call(ca2, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)) == "CALL_PEER_INVALID")
    await call(ca, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)
    check("other device of caller can't hang up an active call", err_of(await call(ca2, "phone.discardCall", peer=pa_, duration=0, reason=reason("Hangup"), connection_id=0)) == "CALL_PEER_INVALID")
    check("call still alive after the rejected attempts", cl._call(pc.id)["state"] == "active")
    # a new call from the same caller ends it as "disconnect" and tells both sides
    r = await call(ca, "phone.discardCall", peer=pa_, duration=0, reason=reason("Disconnect"), connection_id=0)
    check("owner device may hang up", r.updates[0].phone_call._ == "phoneCallDiscarded" and r.updates[1].message.action.reason._ == "phoneCallDiscardReasonDisconnect")

    # ---------- any device may decline while it rings; wording normalised ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 420)
    r = await call(cb2, "phone.discardCall", peer={**pa_}, duration=0, reason=reason("Hangup"), connection_id=0)
    check("callee hanging up before accept -> 'declined' (busy)", r.updates[1].message.action.reason._ == "phoneCallDiscardReasonBusy")
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 421)
    r = await call(ca, "phone.discardCall", peer=pa_, duration=0, reason=reason("Hangup"), connection_id=0)
    check("caller hanging up before accept -> 'missed/cancelled'", r.updates[1].message.action.reason._ == "phoneCallDiscardReasonMissed")

    # ---------- duration is clamped to what the server saw ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 430)
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)
    await call(ca, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)
    r = await call(cb, "phone.discardCall", peer=pa_, duration=99999, reason=reason("Hangup"), connection_id=0)
    check("client duration can't exceed server-side elapsed time", r.updates[0].phone_call.duration is None or r.updates[0].phone_call.duration <= 1)

    # ---------- getDifference replays a ringing call ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 440)
    dif = await call(cb, "updates.getDifference", pts=db.get_user_pts(bob["id"]), date=int(time.time()), qts=0)
    ring = [u for u in (A(dif, "other_updates", []) or []) if u._ == "updatePhoneCall"]
    check("getDifference: incoming ringing call delivered", dif._ == "updates.difference" and len(ring) == 1 and ring[0].phone_call._ == "phoneCallRequested" and ring[0].phone_call.id == pc.id)
    check("getDifference: caller's user is included", alice["id"] in {u.id for u in dif.users})
    check("getDifference: not replayed to the caller while waiting", not [u for u in (A(await call(ca, "updates.getDifference", pts=db.get_user_pts(alice["id"]), date=int(time.time()), qts=0), "other_updates", []) or []) if u._ == "updatePhoneCall"])
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)
    dif = await call(ca, "updates.getDifference", pts=db.get_user_pts(alice["id"]), date=int(time.time()), qts=0)
    acc = [u for u in (A(dif, "other_updates", []) or []) if u._ == "updatePhoneCall"]
    check("getDifference: accepted-but-unconfirmed call delivered to the caller", len(acc) == 1 and acc[0].phone_call._ == "phoneCallAccepted" and acc[0].phone_call.g_b == gb)
    dif = await call(cb, "updates.getDifference", pts=db.get_user_pts(bob["id"]), date=int(time.time()), qts=0)
    check("getDifference: nothing replayed once accepted", dif._ == "updates.differenceEmpty")

    # ---------- flood protection ----------
    reset_calls()
    cl.CALL_FLOOD_LIMIT = 2
    for rid in (450, 451):
        r = await call(ca, "phone.requestCall", user_id=iuser(carol), random_id=rid, g_a_hash=gah, protocol=proto)
    e = err_of(await call(ca, "phone.requestCall", user_id=iuser(carol), random_id=452, g_a_hash=gah, protocol=proto))
    check("too many calls -> FLOOD_WAIT_x", e is not None and e.startswith("FLOOD_WAIT_") and int(e.split("_")[-1]) > 0)
    cl.CALL_FLOOD_LIMIT = 1000

    # ---------- protocol negotiation ----------
    a_ = {"udp_p2p": True, "udp_reflector": True, "min_layer": 65, "max_layer": 92, "library_versions": ["2.4.4", "7.0.0", "9.0.0"]}
    b_ = {**a_, "library_versions": ["9.0.0", "2.4.4"]}
    check("negotiate: AUDIO call also gets a video-capable library when common (camera can be enabled mid-call)", cl.negotiate(a_, b_)["library_versions"] == ["9.0.0"])
    check("negotiate: audio, only libtgvoip common -> libtgvoip", cl.negotiate(a_, {**a_, "library_versions": ["2.4.4"]})["library_versions"] == ["2.4.4"])
    c_ = {**a_, "library_versions": ["7.0.0", "9.0.0"]}
    check("negotiate: ONE version, the newest common, otherwise", cl.negotiate(a_, c_)["library_versions"] == ["9.0.0"])
    saved = cl.PREFER_VERSIONS; cl.PREFER_VERSIONS = []
    check("negotiate: no preference configured -> newest common", cl.negotiate(a_, b_)["library_versions"] == ["9.0.0"])
    cl.PREFER_VERSIONS = saved
    check("negotiate: VIDEO never gets libtgvoip when something better is common", cl.negotiate(a_, b_, video=True)["library_versions"] == ["9.0.0"])
    check("negotiate: video, only libtgvoip common -> audio-only fallback", cl.negotiate(a_, {**a_, "library_versions": ["2.4.4"]}, video=True)["library_versions"] == ["2.4.4"])
    v1 = {**a_, "library_versions": ["2.4.4", "2.7.7", "5.0.0", "11.0.0", "9.0.0"]}
    check("negotiate: versions compare numerically (11 > 9)", cl.negotiate(v1, v1, video=True)["library_versions"] == ["11.0.0"])
    cl.PREFER_VIDEO_VERSIONS = ["2.7.7"]
    check("negotiate: VELKRYN_CALLS_PREFER_VIDEO_VERSIONS honoured", cl.negotiate(v1, v1, video=True)["library_versions"] == ["2.7.7"])
    cl.PREFER_VIDEO_VERSIONS = []
    check("video_capable: 2.4.4 no, 2.7.7 yes, 5.0.0 yes, junk no", [cl.video_capable(x) for x in ("2.4.4", "2.7.7", "5.0.0", "x")] == [False, True, True, False])
    check("negotiate: disjoint layers -> None", cl.negotiate(a_, {**a_, "min_layer": 100, "max_layer": 120}) is None)
    check("negotiate: no common library version -> None", cl.negotiate(a_, {**a_, "library_versions": ["1.0.0"]}) is None)
    check("negotiate: p2p only if both want it", cl.negotiate(a_, {**b_, "udp_p2p": False})["udp_p2p"] is False)

    # ---------- p2p_allowed follows privacy and the agreed protocol ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 460)
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol={**proto_b, "udp_p2p": False})
    r = await call(ca, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)
    check("p2p not allowed when the callee's protocol has no udp_p2p", not A(r.phone_call, "p2p_allowed"))
    reset_calls()
    db.set_privacy_rule(bob["id"], "PhoneP2P", "nobody", [], [])
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 461)
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)
    r = await call(ca, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)
    check("p2p not allowed when the callee's privacy forbids it", not A(r.phone_call, "p2p_allowed"))
    db.set_privacy_rule(bob["id"], "PhoneP2P", "everyone", [], [])

    # ---------- sweeper (restart safety) ----------
    reset_calls()
    old_ts = int(time.time()) - 30_000
    cx = db.get_conn()
    ids = []
    for st, extra in (("requested", {}), ("ringing", {}), ("accepted", {}), ("active", {"start_date": old_ts})):
        cur = cx.execute("INSERT INTO phone_calls (access_hash, admin_id, participant_id, random_id, g_a_hash, protocol_a, peer_tag, state, date, start_date) VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (7, carol["id"], bob["id"], 9000 + len(ids), b"x" * 32, '{"udp_p2p":true,"udp_reflector":true,"min_layer":1,"max_layer":2,"library_versions":["1"]}', bytes([len(ids)]) * 16, st, old_ts, extra.get("start_date")))
        ids.append(cur.lastrowid)
    cx.commit()
    cl._SWEEP and await cl._SWEEP()
    rows = [cl._call(i) for i in ids]
    check("sweeper finishes expired requested/ringing (missed), accepted/active (disconnect)",
          [r_["state"] for r_ in rows] == ["discarded"] * 4 and [r_["reason"] for r_ in rows] == ["missed", "missed", "disconnect", "disconnect"])
    check("sweeper leaves service messages in history", sum(1 for (d_,) in cx.execute("SELECT action_data FROM messages WHERE action_type='phone_call'").fetchall() if __import__("json").loads(d_)["call_id"] in ids) == 4)
    # a young call is untouched
    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=470, g_a_hash=gah, protocol=proto)
    await cl._SWEEP()
    check("sweeper leaves fresh calls alone", cl._call(r.phone_call.id)["state"] == "requested")


    # ---------- real UDP sockets through start_relay ----------
    reset_calls()
    pc, up, pa_ = await handshake(ca, cb, alice, bob, 480)
    await call(cb, "phone.acceptCall", peer=pa_, g_b=gb, protocol=proto_b)
    rc = await call(ca, "phone.confirmCall", peer=pa_, g_a=ga, key_fingerprint=1, protocol=proto)
    rtag = bytes(rc.phone_call.connections[0].peer_tag)
    relay_real = await cl.start_relay(port=0, host="127.0.0.1")
    rport = relay_real.transport.get_extra_info("sockname")[1]
    loop = asyncio.get_running_loop()
    class Sock(asyncio.DatagramProtocol):
        def __init__(self): self.got = asyncio.Queue()
        def datagram_received(self, data, addr): self.got.put_nowait(data)
    ta, sa = await loop.create_datagram_endpoint(Sock, remote_addr=("127.0.0.1", rport))
    tb, sb = await loop.create_datagram_endpoint(Sock, remote_addr=("127.0.0.1", rport))
    ta.sendto(rtag + b"\xff" * 12 + b"\xfe\xff\xff\xff" + b"abcdefgh")
    pong = await asyncio.wait_for(sa.got.get(), 2)
    check("udp: ping answered over a real socket", pong[28:32] == b"\xc7\x72\x15\xc0" and pong[36:44] == b"abcdefgh")
    tb.sendto(rtag[:12] + b"\x01\x02\x03\x04" + b"hi")
    ta.sendto(rtag + b"voice-frame-1")
    got = await asyncio.wait_for(sb.got.get(), 2)
    check("udp: audio frame relayed from caller to callee", got == rtag + b"voice-frame-1")
    got = await asyncio.wait_for(sa.got.get(), 2)
    check("udp: and the other way round", got == rtag[:12] + b"\x01\x02\x03\x04" + b"hi")
    await call(ca, "phone.discardCall", peer=pa_, duration=0, reason=reason("Hangup"), connection_id=0)
    ta.sendto(rtag + b"after-hangup")
    await asyncio.sleep(0.2)
    check("udp: nothing is relayed after the call ended", sb.got.empty())
    ta.close(); tb.close(); relay_real.transport.close()

    # ---------- video call: negotiation, WebRTC connection, STUN/TURN ----------
    import os as _os, struct as _s
    import velkryn.methods.phone.turn as T
    reset_calls()
    pV = {**proto, "library_versions": ["2.4.4", "2.7.7", "9.0.0"]}
    pVb = {**proto_b, "library_versions": ["2.4.4", "2.7.7", "5.0.0", "9.0.0"]}
    r = await call(ca, "phone.requestCall", video=True, user_id=iuser(bob), random_id=600, g_a_hash=gah, protocol=pV)
    vid = r.phone_call.id
    upv = await wait_push(bob["id"], "updatePhoneCall")
    pbv = {"_": "inputPhoneCall", "id": vid, "access_hash": upv.phone_call.access_hash}
    pav = peer(r.phone_call)
    check("accept with disjoint library versions -> CALL_PROTOCOL_LAYER_INVALID", err_of(await call(cb, "phone.acceptCall", peer=pbv, g_b=gb, protocol={**pVb, "library_versions": ["1.0.0"]})) == "CALL_PROTOCOL_LAYER_INVALID")
    r = await call(cb, "phone.acceptCall", peer=pbv, g_b=gb, protocol=pVb)
    acc = (await wait_push(alice["id"], "updatePhoneCall")).phone_call
    check("video call: agreed library is ONE video-capable version (not libtgvoip)", list(acc.protocol.library_versions) == ["9.0.0"] and list(r.phone_call.protocol.library_versions) == ["9.0.0"])
    rc = await call(ca, "phone.confirmCall", peer=pav, g_a=ga, key_fingerprint=5, protocol=pV)
    cc_a = rc.phone_call
    cc_b = (await wait_push(bob["id"], "updatePhoneCall")).phone_call
    check("video call: phoneCall carries the single negotiated version", list(cc_a.protocol.library_versions) == ["9.0.0"] and list(cc_b.protocol.library_versions) == ["9.0.0"])
    wa = [x for x in cc_a.connections if x._ == "phoneConnectionWebrtc"]
    wb = [x for x in cc_b.connections if x._ == "phoneConnectionWebrtc"]
    check("video call: caller and callee get phoneConnectionWebrtc (turn+stun) next to the reflector",
          len(wa) == 1 and len(wb) == 1 and wa[0].turn and wa[0].stun and wa[0].port == turn_srv.transport.get_extra_info("sockname")[1]
          and cc_a.connections[0]._ == "phoneConnection" and wa[0].ip == cl._PUBLIC_IP)
    check("video call: credentials are per participant", wa[0].username == f"{vid}:{alice['id']}" and wb[0].username == f"{vid}:{bob['id']}" and wa[0].password != wb[0].password)

    loop = asyncio.get_running_loop()
    class TC(asyncio.DatagramProtocol):
        def __init__(self): self.q = asyncio.Queue()
        def datagram_received(self, data, addr): self.q.put_nowait(data)
    tport = turn_srv.transport.get_extra_info("sockname")[1]

    async def sock():
        t_, p_ = await loop.create_datagram_endpoint(TC, remote_addr=("127.0.0.1", tport))
        return t_, p_, t_.get_extra_info("sockname")

    async def rpc(s_, mtype, attrs, key=None, tid=None, fp=True, timeout=2.0):
        t_, p_, _ = s_
        tid = tid or _os.urandom(12)
        t_.sendto(T.build(mtype, tid, attrs, key=key, fingerprint=fp))
        while True:
            data = await asyncio.wait_for(p_.q.get(), timeout)
            msg = T.parse(data)
            if msg and msg[1] == tid:
                return msg, data, tid

    def amap(msg):
        return {t_: v for t_, v, _ in msg[2]}

    def code_of(msg):
        v = amap(msg).get(T.A_ERROR)
        return v[2] * 100 + v[3] if v else None

    TR = (T.A_TRANSPORT, bytes([17, 0, 0, 0]))

    async def alloc(s_, user, pw, extra=(), tid=None, transport=TR):
        msg, _, _ = await rpc(s_, T.ALLOCATE_REQ, [transport] if transport else [])
        a = amap(msg)
        key = T.long_term_key(user, pw)
        attrs = ([transport] if transport else []) + list(extra) + [(T.A_USERNAME, user.encode()), (T.A_REALM, a[T.A_REALM]), (T.A_NONCE, a[T.A_NONCE])]
        m2, d2, tid2 = await rpc(s_, T.ALLOCATE_REQ, attrs, key=key, tid=tid)
        return m2, d2, key, a[T.A_REALM], a[T.A_NONCE], attrs

    def authed(user, key, realm, nonce, extra):
        return list(extra) + [(T.A_USERNAME, user.encode()), (T.A_REALM, realm), (T.A_NONCE, nonce)]

    ua, pa_pw = wa[0].username, wa[0].password
    ub, pb_pw = wb[0].username, wb[0].password

    # --- end to end: the credentials from the REAL phoneCall carry live video between two libwebrtc peers ---
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import webrtc_relay_probe as wp
        have_browser = wp.async_playwright is not None
    except Exception:
        have_browser = False
    if have_browser:
        res = await wp.probe(wa[0].port, [[wa[0].username, wa[0].password], [wb[0].username, wb[0].password]])
        check("libwebrtc e2e: both peers connect through the call's TURN credentials, relay/relay", res["state"] == ["connected", "connected"] and res["pairType"] == "relay/relay")
        check("libwebrtc e2e: live VIDEO frames are decoded on the other side, data channel works", res["frames"] > 15 and res["got"] == ["hello over turn"])
        for _ in range(40):
            if not turn_srv.allocs:
                break
            await asyncio.sleep(0.05)
        for a_ in list(turn_srv.allocs.values()):
            turn_srv._close(a_)
    else:
        print("[SKIP] libwebrtc e2e (playwright not installed)")

    # --- STUN binding ---
    sA = await sock()
    msg, data, tid = await rpc(sA, T.BINDING_REQ, [])
    xm = T.parse_xor_addr(amap(msg)[T.A_XOR_MAPPED], tid)
    check("STUN: Binding -> XOR-MAPPED-ADDRESS = the sender's own address, valid FINGERPRINT", msg[0] == T.BINDING_OK and xm == ("127.0.0.1", sA[2][1]) and T.fingerprint_ok(data, msg[2]))
    # --- authentication ---
    msg, _, _ = await rpc(sA, T.ALLOCATE_REQ, [TR])
    check("TURN: Allocate without credentials -> 401 + REALM + NONCE", msg[0] == T.ALLOCATE_ERR and code_of(msg) == 401 and amap(msg)[T.A_REALM] == T.REALM.encode() and amap(msg)[T.A_NONCE])
    m_, _, _, realm, nonce, _ = await alloc(sA, ua, "wrong-password")
    check("TURN: wrong password -> 401", m_[0] == T.ALLOCATE_ERR and code_of(m_) == 401)
    m_, _, _, _, _, _ = await alloc(sA, f"{vid}:{carol['id']}", "x")
    check("TURN: user that does not take part in the call -> 401", code_of(m_) == 401)
    m_, _, _, _, _, _ = await alloc(sA, "nonsense", "x")
    check("TURN: malformed user name -> 401", code_of(m_) == 401)
    old_ts = f"{int(time.time()) - 7200:x}"
    import hmac as _hm
    stale = (old_ts + _hm.new(turn_srv.auth.secret, b"nonce" + old_ts.encode(), hashlib.sha1).hexdigest()[:24]).encode()
    m_, _, _ = await rpc(sA, T.ALLOCATE_REQ, authed(ua, None, T.REALM.encode(), stale, [TR]), key=T.long_term_key(ua, pa_pw))
    check("TURN: stale nonce -> 438 with a fresh nonce", code_of(m_) == 438 and amap(m_)[T.A_NONCE] != stale)
    m_, _, _ = await rpc(sA, T.ALLOCATE_REQ, authed(ua, None, T.REALM.encode(), b"forged-nonce", [TR]), key=T.long_term_key(ua, pa_pw))
    check("TURN: forged nonce -> 401", code_of(m_) == 401)
    m_, _, _ = await rpc(sA, T.ALLOCATE_REQ, [TR, (T.A_USERNAME, ua.encode())], key=b"k" * 16)
    check("TURN: integrity without realm/nonce -> 400", code_of(m_) == 400)

    # --- allocate: caller ---
    m1, d1, keyA, realmA, nonceA, attrsA = await alloc(sA, ua, pa_pw)
    relA = T.parse_xor_addr(amap(m1)[T.A_XOR_RELAYED], m1[1])
    check("TURN: Allocate OK -> relayed address in the configured range, LIFETIME, MESSAGE-INTEGRITY, FINGERPRINT",
          m1[0] == T.ALLOCATE_OK and relA[0] == cl._PUBLIC_IP and turn_srv.ports[0] <= relA[1] <= turn_srv.ports[1]
          and _s.unpack(">I", amap(m1)[T.A_LIFETIME])[0] == T.DEFAULT_LIFETIME and T.integrity_ok(d1, m1[2], keyA) and T.fingerprint_ok(d1, m1[2])
          and T.parse_xor_addr(amap(m1)[T.A_XOR_MAPPED], m1[1]) == ("127.0.0.1", sA[2][1]))
    msg, d1b, _ = await rpc(sA, T.ALLOCATE_REQ, attrsA, key=keyA, tid=m1[1])
    check("TURN: retransmitted Allocate (same transaction) -> same answer, no second allocation", d1b == d1 and len(turn_srv.allocs) == 1)
    m_, _, _ = await rpc(sA, T.ALLOCATE_REQ, authed(ua, None, realmA, nonceA, [TR]), key=keyA)
    check("TURN: second Allocate on the same 5-tuple -> 437", code_of(m_) == 437)
    sX = await sock()
    m_, _, _, _, _, _ = await alloc(sX, ua, pa_pw, transport=(T.A_TRANSPORT, bytes([6, 0, 0, 0])))
    check("TURN: TCP transport -> 442", code_of(m_) == 442)
    m_, _, _, _, _, _ = await alloc(sX, ua, pa_pw, transport=None)
    check("TURN: no REQUESTED-TRANSPORT -> 400", code_of(m_) == 400)
    m_, _, _, _, _, _ = await alloc(sX, ua, pa_pw, extra=[(0x0030, b"\0\0\0\0")])
    check("TURN: unknown comprehension-required attribute -> 420 + UNKNOWN-ATTRIBUTES", code_of(m_) == 420 and amap(m_)[T.A_UNKNOWN] == _s.pack(">H", 0x0030))
    m_, _, _, _, _, _ = await alloc(sX, ua, pa_pw, extra=[(T.A_FAMILY, bytes([2, 0, 0, 0]))])
    check("TURN: IPv6 relay requested -> 440", code_of(m_) == 440)
    check("TURN: failed requests left no allocation behind", len(turn_srv.allocs) == 1)

    # --- allocate: callee, permissions, data both ways ---
    sB = await sock()
    m2, d2, keyB, realmB, nonceB, _ = await alloc(sB, ub, pb_pw)
    relB = T.parse_xor_addr(amap(m2)[T.A_XOR_RELAYED], m2[1])
    check("TURN: callee allocates too (different relay port)", m2[0] == T.ALLOCATE_OK and relB[1] != relA[1])

    async def perm(s_, user, key, realm, nonce, ip, port=0):
        t_ = _os.urandom(12)
        m_, d_, _ = await rpc(s_, T.PERMISSION_REQ, authed(user, key, realm, nonce, [(T.A_XOR_PEER, T.xor_addr(ip, port, t_))]), key=key, tid=t_)
        return m_

    def send_ind(s_, peer_addr, payload):
        t_ = _os.urandom(12)
        s_[0].sendto(T.build(T.SEND_IND, t_, [(T.A_XOR_PEER, T.xor_addr(peer_addr[0], peer_addr[1], t_)), (T.A_DATA, payload)], fingerprint=False))

    async def next_msg(s_, timeout=2.0):
        data = await asyncio.wait_for(s_[1].q.get(), timeout)
        return data

    send_ind(sA, relB, b"too early")
    await asyncio.sleep(0.15)
    check("TURN: Send before CreatePermission is dropped", sB[1].q.empty())
    check("TURN: CreatePermission without peer -> 400", code_of((await rpc(sA, T.PERMISSION_REQ, authed(ua, keyA, realmA, nonceA, []), key=keyA))[0]) == 400)
    m_ = await perm(sA, ua, keyA, realmA, nonceA, "224.0.0.1")
    check("TURN: CreatePermission for a multicast address -> 403", code_of(m_) == 403)
    m_ = await perm(sA, ua, keyA, realmA, nonceA, relB[0])
    check("TURN: CreatePermission -> success with MESSAGE-INTEGRITY", m_[0] == T.PERMISSION_OK)
    m_ = await perm(sB, ub, keyB, realmB, nonceB, relA[0])
    send_ind(sA, relB, b"hello from caller")
    d = T.parse(await next_msg(sB))
    check("TURN: Send indication A -> relay -> relay -> Data indication at B (from A's relayed address)",
          d and d[0] == T.DATA_IND and T.parse_xor_addr(amap(d)[T.A_XOR_PEER], d[1]) == relA and amap(d)[T.A_DATA] == b"hello from caller")
    t_ = _os.urandom(12)
    m_, _, _ = await rpc(sB, T.CHANNEL_REQ, authed(ub, keyB, realmB, nonceB, [(T.A_CHANNEL, _s.pack(">HH", 0x4001, 0)), (T.A_XOR_PEER, T.xor_addr(relA[0], relA[1], t_))]), key=keyB, tid=t_)
    check("TURN: ChannelBind -> success", m_[0] == T.CHANNEL_OK)
    send_ind(sA, relB, b"second")
    cd = await next_msg(sB)
    check("TURN: peer -> client data on a bound channel arrives as ChannelData", cd[:2] == b"\x40\x01" and _s.unpack(">H", cd[2:4])[0] == 6 and cd[4:10] == b"second")
    sB[0].sendto(_s.pack(">HH", 0x4001, 5) + b"reply")
    d = T.parse(await next_msg(sA))
    check("TURN: ChannelData B -> A arrives as Data indication", d and d[0] == T.DATA_IND and amap(d)[T.A_DATA] == b"reply" and T.parse_xor_addr(amap(d)[T.A_XOR_PEER], d[1]) == relB)
    sB[0].sendto(_s.pack(">HH", 0x4002, 3) + b"bad")
    await asyncio.sleep(0.15)
    check("TURN: ChannelData on an unbound channel is dropped", sA[1].q.empty())
    t_ = _os.urandom(12)
    m_, _, _ = await rpc(sB, T.CHANNEL_REQ, authed(ub, keyB, realmB, nonceB, [(T.A_CHANNEL, _s.pack(">HH", 0x4001, 0)), (T.A_XOR_PEER, T.xor_addr("8.8.8.8", 9, t_))]), key=keyB, tid=t_)
    check("TURN: ChannelBind of a bound channel to another peer -> 400", code_of(m_) == 400)
    t_ = _os.urandom(12)
    m_, _, _ = await rpc(sB, T.CHANNEL_REQ, authed(ub, keyB, realmB, nonceB, [(T.A_CHANNEL, _s.pack(">HH", 0x4002, 0)), (T.A_XOR_PEER, T.xor_addr(relA[0], relA[1], t_))]), key=keyB, tid=t_)
    check("TURN: ChannelBind of a bound peer to another channel -> 400", code_of(m_) == 400)
    t_ = _os.urandom(12)
    m_, _, _ = await rpc(sB, T.CHANNEL_REQ, authed(ub, keyB, realmB, nonceB, [(T.A_CHANNEL, _s.pack(">HH", 0x3FFF, 0)), (T.A_XOR_PEER, T.xor_addr("8.8.8.8", 9, t_))]), key=keyB, tid=t_)
    check("TURN: channel number out of range -> 400", code_of(m_) == 400)

    # --- an outside peer (a UDP socket) can reach the relayed address only with a permission ---
    class Ext(asyncio.DatagramProtocol):
        def __init__(self): self.got = asyncio.Queue()
        def datagram_received(self, data, addr): self.got.put_nowait((data, addr))
    te, pe = await loop.create_datagram_endpoint(Ext, local_addr=("127.0.0.1", 0))
    eaddr = te.get_extra_info("sockname")
    turn_srv.allocs[sA[2]].perms.clear()
    te.sendto(b"uninvited", ("127.0.0.1", relA[1]))
    await asyncio.sleep(0.15)
    check("TURN: datagram from a peer without permission is dropped", sA[1].q.empty())
    await perm(sA, ua, keyA, realmA, nonceA, "127.0.0.1")
    te.sendto(b"invited", ("127.0.0.1", relA[1]))
    d = T.parse(await next_msg(sA))
    check("TURN: with permission it is delivered as a Data indication from the peer's address", amap(d)[T.A_DATA] == b"invited" and T.parse_xor_addr(amap(d)[T.A_XOR_PEER], d[1]) == eaddr)
    send_ind(sA, eaddr, b"to-the-outside")
    got, frm = await asyncio.wait_for(pe.got.get(), 2)
    check("TURN: Send to an outside peer leaves from the relayed port", got == b"to-the-outside" and frm[1] == relA[1])
    send_ind(sA, eaddr, b"x" * (T.MAX_PAYLOAD + 1))
    await asyncio.sleep(0.15)
    check("TURN: oversized payload is dropped", pe.got.empty())
    te.close()

    # --- refresh / credentials / quota ---
    m_, _, _ = await rpc(sA, T.REFRESH_REQ, authed(ub, keyB, realmA, nonceA, [(T.A_LIFETIME, _s.pack(">I", 300))]), key=keyB)
    check("TURN: Refresh with another participant's credentials -> 441", code_of(m_) == 441)
    m_, dd, _ = await rpc(sA, T.REFRESH_REQ, authed(ua, keyA, realmA, nonceA, [(T.A_LIFETIME, _s.pack(">I", 99999))]), key=keyA)
    check("TURN: Refresh -> LIFETIME capped", m_[0] == T.REFRESH_OK and _s.unpack(">I", amap(m_)[T.A_LIFETIME])[0] == T.MAX_LIFETIME and T.integrity_ok(dd, m_[2], keyA))
    socks = []
    for i in range(T.MAX_ALLOCS_PER_USER):
        s_ = await sock(); socks.append(s_)
        mm, _, _, _, _, _ = await alloc(s_, ub, pb_pw)
        if mm[0] != T.ALLOCATE_OK:
            break
    mm, _, _, _, _, _ = await alloc(await sock(), ub, pb_pw)
    check("TURN: per-user allocation quota -> 486", code_of(mm) == 486)
    for s_ in socks:
        s_[0].close()
    for s_ in list(turn_srv.allocs):
        if s_ not in (sA[2], sB[2]):
            turn_srv._close(turn_srv.allocs[s_])
    m_, _, _ = await rpc(sA, T.REFRESH_REQ, authed(ua, keyA, realmA, nonceA, [(T.A_LIFETIME, _s.pack(">I", 0))]), key=keyA)
    check("TURN: Refresh lifetime=0 deletes the allocation, its port is freed", m_[0] == T.REFRESH_OK and relA[1] not in turn_srv.by_port and sA[2] not in turn_srv.allocs)
    m_, _, _ = await rpc(sA, T.REFRESH_REQ, authed(ua, keyA, realmA, nonceA, []), key=keyA)
    check("TURN: Refresh without allocation -> 437", code_of(m_) == 437)
    # unauthenticated flood is rate limited
    sF = await sock()
    for _ in range(T.UNAUTH_BURST * 3):
        sF[0].sendto(T.build(T.ALLOCATE_REQ, _os.urandom(12), [TR]))
    await asyncio.sleep(0.4)
    check("TURN: unauthenticated flood gets at most a burst of answers", sF[1].q.qsize() <= T.UNAUTH_BURST + 5)
    srv_pub = T.TurnServer("93.184.216.34", turn_srv.auth)
    check("TURN: on a public address, private/loopback peers are refused, own address and public peers are fine",
          not srv_pub._peer_allowed("10.0.0.1", 1) and not srv_pub._peer_allowed("127.0.0.1", 1) and not srv_pub._peer_allowed("169.254.1.1", 1)
          and srv_pub._peer_allowed("93.184.216.34", 1) and srv_pub._peer_allowed("8.8.8.8", 1) and not srv_pub._peer_allowed("224.0.0.1", 1) and not srv_pub._peer_allowed("::1", 1))

    # --- the call ends: relay ports are released, credentials stop working ---
    check("TURN: callee's allocation still present while the call runs", sB[2] in turn_srv.allocs)
    # signalling flood protection
    saved_b, saved_r = cl.SIGNAL_BURST, cl.SIGNAL_RATE
    cl.SIGNAL_BURST, cl.SIGNAL_RATE = 3, 0.0001
    cl._SIGNAL.clear()
    rs = [err_of(await call(ca, "phone.sendSignalingData", peer=pav, data=b"s%d" % i)) for i in range(5)]
    check("signalling is rate limited per call (FLOOD_WAIT)", rs[:3] == [None] * 3 and rs[3] == "FLOOD_WAIT_1")
    cl.SIGNAL_BURST, cl.SIGNAL_RATE = saved_b, saved_r
    r = await call(ca, "phone.discardCall", video=True, peer=pav, duration=0, reason=reason("Hangup"), connection_id=0)
    await asyncio.sleep(0.1)
    check("hang-up releases the call's TURN allocations and ports", not [a_ for a_ in turn_srv.allocs.values() if a_.call_id == vid] and relB[1] not in turn_srv.by_port)
    sZ = await sock()
    m_, _, _, _, _, _ = await alloc(sZ, ub, pb_pw)
    check("credentials of a finished call are rejected", code_of(m_) == 401)

    # --- audio-only libtgvoip call: no WebRTC connection offered ---
    reset_calls()
    pL = {**proto, "library_versions": ["2.4.4"]}
    r = await call(ca, "phone.requestCall", user_id=iuser(bob), random_id=610, g_a_hash=gah, protocol=pL)
    upl = await wait_push(bob["id"], "updatePhoneCall")
    pbl = {"_": "inputPhoneCall", "id": r.phone_call.id, "access_hash": upl.phone_call.access_hash}
    await call(cb, "phone.acceptCall", peer=pbl, g_b=gb, protocol={**proto_b, "library_versions": ["2.4.4"]})
    rl = await call(ca, "phone.confirmCall", peer=peer(r.phone_call), g_a=ga, key_fingerprint=1, protocol=pL)
    check("libtgvoip call: reflector only, no phoneConnectionWebrtc", [x._ for x in rl.phone_call.connections] == ["phoneConnection"] and list(rl.phone_call.protocol.library_versions) == ["2.4.4"])
    # the TURN secret survives restarts: same secret from the database
    check("TURN secret is persisted", cl._turn_secret() == cl._turn_secret() and len(cl._turn_secret()) == 32)
    turn_srv.close()

    # ---------- schema migration of databases created by the first version ----------
    import sqlite3
    mc = sqlite3.connect(":memory:")
    mc.executescript("""CREATE TABLE phone_calls (id INTEGER PRIMARY KEY AUTOINCREMENT, access_hash INTEGER NOT NULL, admin_id INTEGER NOT NULL,
        participant_id INTEGER NOT NULL, random_id INTEGER NOT NULL, g_a_hash BLOB NOT NULL, g_a BLOB, g_b BLOB, key_fingerprint INTEGER,
        protocol_a TEXT NOT NULL, protocol_b TEXT, protocol TEXT, peer_tag BLOB NOT NULL, p2p_allowed INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'requested', date INTEGER NOT NULL, receive_date INTEGER, start_date INTEGER, end_date INTEGER,
        reason TEXT, duration INTEGER, discarded_by INTEGER, rating INTEGER, rating_comment TEXT, UNIQUE (admin_id, random_id));""")
    cl.init_tables(mc)
    check("migration adds video/admin_key/part_key", {"video", "admin_key", "part_key"} <= {r_[1] for r_ in mc.execute("PRAGMA table_info(phone_calls)")})
    cl.init_tables(mc)
    check("migration is idempotent", True)

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
