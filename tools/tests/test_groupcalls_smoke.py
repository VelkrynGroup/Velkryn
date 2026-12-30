"""Smoke test for groupcalls.py (group calls, voice chats, conference calls).

Run with:  DISABLE_HR=1 python3 tools/tests/test_groupcalls_smoke.py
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_groupcalls_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.phone.calls as cl
import velkryn.methods.phone.groupcalls as gc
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


    import json as _json
    cl.CALL_FLOOD_LIMIT = 1000
    alice_u = db.create_user(phone="+10000000011", first_name="Alice", last_name="")
    bob_u = db.create_user(phone="+10000000012", first_name="Bob", last_name="")
    # (re-bind: `alice`/`bob` names above are the 1:1 test's; here fresh users)
    outsider = db.create_user(phone="+10000000015", first_name="Out", last_name="")
    eve = db.create_user(phone="+10000000016", first_name="Eve", last_name="")
    for i, u in enumerate((alice_u, bob_u, outsider, eve), 11):
        db.bind_session(str(i), u["id"])
    ca, cb, co, ce = (FakeClient(pilt, i) for i in (11, 12, 13, 14))
    alice, bob = alice_u, bob_u
    db.bind_session("14", eve["id"])

    chat = db.create_chat(alice["id"], "Team", [bob["id"], eve["id"]])
    chan = db.create_channel(alice["id"], "Mega", "", megagroup=True)
    db.add_chat_user(chan["id"], bob["id"], alice["id"])

    def ipc(ch):
        return {"_": "inputPeerChat", "chat_id": ch["id"]}

    def ipch(ch):
        return {"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}

    def icall(c):
        return {"_": "inputGroupCall", "id": c.id, "access_hash": c.access_hash}

    def jp(ssrc, video=False):
        d = {"ufrag": "u", "pwd": "p", "fingerprints": [], "ssrc": ssrc}
        if video:
            d["ssrc-groups"] = [{"semantics": "FID", "sources": [ssrc + 1, ssrc + 2]}]
        return {"_": "dataJSON", "data": _json.dumps(d)}

    # ---------- create ----------
    check("non-admin can't create", err_of(await call(cb, "phone.createGroupCall", peer=ipc(chat), random_id=1)) == "CHAT_ADMIN_REQUIRED")
    check("outsider can't create", err_of(await call(co, "phone.createGroupCall", peer=ipc(chat), random_id=1)) is not None)
    check("user peer rejected", err_of(await call(ca, "phone.createGroupCall", peer=ip(bob), random_id=1)) == "PEER_ID_INVALID")
    r = await call(ca, "phone.createGroupCall", peer=ipc(chat), random_id=1, title="Standup")
    ug = [u for u in r.updates if u._ == "updateGroupCall"][0]
    call1 = ug.call
    check("createGroupCall -> updateGroupCall(groupCall, creator, title)", call1._ == "groupCall" and call1.title == "Standup" and A(call1, "creator") and call1.participants_count == 0)
    check("service message 'voice chat started' in result", any(u._ == "updateNewMessage" and u.message.action._ == "messageActionGroupCall" for u in r.updates))
    check("members pushed updateGroupCall", (await wait_push(bob["id"], "updateGroupCall")).call.id == call1.id)
    r2 = await call(ca, "phone.createGroupCall", peer=ipc(chat), random_id=1, title="Standup")
    check("retry same random_id -> same call", [u for u in r2.updates if u._ == "updateGroupCall"][0].call.id == call1.id)
    check("second call in chat refused", err_of(await call(ca, "phone.createGroupCall", peer=ipc(chat), random_id=2)) == "GROUPCALL_ALREADY_STARTED")
    check("chat TL call_active", db.get_chat(chat["id"]) and gc.chat_call_flags(chat["id"]) == (True, False))
    check("chatFull-style input call", gc.chat_input_call(chat["id"]).id == call1.id)

    # ---------- join ----------
    ic = icall(call1)
    check("outsider can't join", err_of(await call(co, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(100))) == "GROUPCALL_FORBIDDEN")
    check("bad access_hash", err_of(await call(cb, "phone.getGroupCall", call={**ic, "access_hash": 5}, limit=10)) == "GROUPCALL_INVALID")
    check("bad params json", err_of(await call(cb, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params={"_": "dataJSON", "data": "nope"})) == "DATA_JSON_INVALID")
    r = await call(ca, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(1000), muted=False)
    pu = [u for u in r.updates if u._ == "updateGroupCallParticipants"][0]
    check("join -> participants update with self, source", pu.participants[0].source == 1000 and A(pu.participants[0], "self") and pu.version >= 2)
    r = await call(cb, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(2000, video=True), muted=True)
    pb = [u for u in r.updates if u._ == "updateGroupCallParticipants"][0].participants[0]
    check("video params -> participant.video with source groups", pb.video is not None and list(pb.video.source_groups[0].sources) == [2001, 2002])
    up = await wait_push(alice["id"], "updateGroupCallParticipants")
    check("alice pushed bob's join", up.participants[0].peer.user_id == bob["id"] and not A(up.participants[0], "self"))
    check("participants_count 2, call_not_empty", gc._count(call1.id) == 2 and gc.chat_call_flags(chat["id"]) == (True, True))
    g1 = await call(ca, "phone.getGroupCall", call=ic, limit=1)
    check("getGroupCall paginates", g1._ == "phone.groupCall" and len(g1.participants) == 1 and g1.participants_next_offset == "1" and g1.call.participants_count == 2)
    g2 = await call(ca, "phone.getGroupParticipants", call=ic, ids=[], sources=[], offset="1", limit=10)
    check("getGroupParticipants next page", g2.count == 2 and len(g2.participants) == 1 and g2.next_offset == "")
    g3 = await call(ca, "phone.getGroupParticipants", call=ic, ids=[], sources=[2000], offset="", limit=10)
    check("getGroupParticipants by source", len(g3.participants) == 1 and g3.participants[0].peer.user_id == bob["id"])
    chk = await call(ca, "phone.checkGroupCall", call=ic, sources=[1000, 777])
    check("checkGroupCall returns live sources", list(chk.data) == [1000])

    # ---------- settings / roles ----------
    check("non-admin can't change settings", err_of(await call(cb, "phone.toggleGroupCallSettings", call=ic, join_muted=True)) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "phone.toggleGroupCallSettings", call=ic, join_muted=True)
    check("join_muted set", [u for u in r.updates if u._ == "updateGroupCall"][0].call.join_muted)
    r = await call(ca, "phone.editGroupCallTitle", call=ic, title="Renamed")
    check("title changed", [u for u in r.updates if u._ == "updateGroupCall"][0].call.title == "Renamed")
    check("title not modified", err_of(await call(ca, "phone.editGroupCallTitle", call=ic, title="Renamed")) == "GROUPCALL_NOT_MODIFIED")
    # bob is muted; join_muted forbids self-unmute only for those who joined after; admin mutes bob explicitly
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant=ip(bob), muted=True)
    check("admin mutes bob -> can_self_unmute off", not A(r.updates[0].participants[0], "can_self_unmute", False) and A(r.updates[0].participants[0], "muted"))
    check("bob can't self-unmute", err_of(await call(cb, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, muted=False)) == "GROUPCALL_FORBIDDEN")
    r = await call(cb, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, raise_hand=True)
    check("raise hand sets rating", A(r.updates[0].participants[0], "raise_hand_rating"))
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant=ip(bob), muted=False)
    p_ = r.updates[0].participants[0]
    check("admin unmutes: can_self_unmute, hand lowered", not A(p_, "muted") and A(p_, "can_self_unmute") and A(p_, "raise_hand_rating") is None)
    r = await call(cb, "phone.editGroupCallParticipant", call=ic, participant=ip(alice), muted=True, volume=5000)
    check("non-admin edit of another = local only (muted_by_you, volume)", A(r.updates[0].participants[0], "muted_by_you") and r.updates[0].participants[0].volume == 5000)
    g4 = await call(ca, "phone.getGroupParticipants", call=ic, ids=[ip(alice)], sources=[], offset="", limit=10)
    check("...and invisible to alice", not A(g4.participants[0], "muted_by_you") and not A(g4.participants[0], "muted", False))
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant=ip(bob), volume=3000)
    check("admin volume -> volume_by_admin", A(r.updates[0].participants[0], "volume_by_admin"))
    r = await call(cb, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=True)
    check("video_stopped clears video", A(r.updates[0].participants[0], "video") is None)
    # tgcalls puts the camera SSRCs into every join payload; the camera is started later with video_stopped=false
    r = await call(cb, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=False)
    pv = r.updates[0].participants[0]
    check("video_stopped=false restarts the camera from the join SSRCs", pv.video is not None and A(pv, "video_joined")
          and list(pv.video.source_groups[0].sources) == [2001, 2002])
    gv = await call(ca, "phone.getGroupParticipants", call=ic, ids=[ip(bob)], sources=[], offset="", limit=10)
    check("other participants see bob's video", gv.participants[0].video is not None
          and list(gv.participants[0].video.source_groups[0].sources) == [2001, 2002])
    check("only the owner starts the camera", err_of(await call(ca, "phone.editGroupCallParticipant", call=ic, participant=ip(bob), video_stopped=False)) == "GROUPCALL_FORBIDDEN")
    r = await call(cb, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=True)
    check("camera off again", A(r.updates[0].participants[0], "video") is None and not A(r.updates[0].participants[0], "video_joined"))
    # joined with the camera off: SSRCs are kept, not thrown away
    r = await call(ca, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(1000, video=True), muted=False, video_stopped=True)
    pa = [u for u in r.updates if u._ == "updateGroupCallParticipants"][0].participants[0]
    check("join with video_stopped hides video", A(pa, "video") is None)
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=False)
    check("...and the camera starts later", r.updates[0].participants[0].video is not None
          and list(r.updates[0].participants[0].video.source_groups[0].sources) == [1001, 1002])
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=True)
    nested = {"_": "dataJSON", "data": _json.dumps({"ufrag": "u", "pwd": "p", "fingerprints": [], "ssrc": 1000,
                                                    "video": {"endpoint": "cam1", "ssrc-groups": [{"semantics": "FID", "sources": [1001, 1002]}]}})}
    r = await call(ca, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=nested, muted=False)
    pn = [u for u in r.updates if u._ == "updateGroupCallParticipants"][0].participants[0]
    check("video ssrc-groups nested under 'video' are understood", pn.video is not None and pn.video.endpoint == "cam1")
    r = await call(ca, "phone.editGroupCallParticipant", call=ic, participant={"_": "inputPeerSelf"}, video_stopped=True)

    # ---------- invites ----------
    l1 = await call(ca, "phone.exportGroupCallInvite", call=ic, can_self_unmute=True)
    l2 = await call(ca, "phone.exportGroupCallInvite", call=ic)
    check("invite links differ by role", l1.link != l2.link and "voicechat=" in l1.link)
    check("non-admin can't export", err_of(await call(cb, "phone.exportGroupCallInvite", call=ic)) == "CHAT_ADMIN_REQUIRED")
    h_listen = l2.link.split("voicechat=")[1]
    r = await call(co, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(3000), invite_hash=h_listen)
    po = [u for u in r.updates if u._ == "updateGroupCallParticipants"][0].participants[0]
    check("outsider joins by listen link (muted, can't unmute)", po.muted and not A(po, "can_self_unmute", False))
    await call(co, "phone.leaveGroupCall", call=ic, source=3000)
    r = await call(ca, "phone.inviteToGroupCall", call=ic, users=[iuser(eve)])
    check("inviteToGroupCall -> service message", any(u._ == "updateNewMessage" and u.message.action._ == "messageActionInviteToGroupCall" for u in r.updates))
    check("invite of non-member refused", err_of(await call(ca, "phone.inviteToGroupCall", call=ic, users=[iuser(outsider)])) == "USER_NOT_PARTICIPANT")

    # ---------- join_as ----------
    ja = await call(ca, "phone.getGroupCallJoinAs", peer=ipc(chat))
    check("joinAs lists self + owned channel", len(ja.peers) == 2 and ja.peers[1]._ == "peerChannel")
    check("join_as someone else's channel refused", err_of(await call(cb, "phone.joinGroupCall", call=ic, join_as=ipch(chan), params=jp(2100))) == "JOIN_AS_PEER_INVALID")
    check("save default join_as", is_true(await call(ca, "phone.saveDefaultGroupCallJoinAs", peer=ipc(chat), join_as=ipch(chan))))
    check("default join_as visible", gc.default_join_as(alice["id"], chat["id"])["_"] == "peerChannel")

    # ---------- call chat ----------
    r = await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=1, message={"_": "textWithEntities", "text": "hi", "entities": []})
    um = await wait_push(alice["id"], "updateGroupCallMessage")
    check("call message relayed", um.message.message.text == "hi" and um.message.from_id.user_id == bob["id"])
    await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=1, message={"_": "textWithEntities", "text": "hi", "entities": []})
    check("random_id dedup", gc._q("SELECT COUNT(*) FROM group_call_messages WHERE call_id=?", (call1.id,)).fetchone()[0] == 1)
    check("empty message refused", err_of(await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=2, message={"_": "textWithEntities", "text": " ", "entities": []})) == "MESSAGE_EMPTY")
    import velkryn.methods.payments.payments as pay
    T = lambda t: {"_": "textWithEntities", "text": t, "entities": []}
    check("paid message without balance refused", err_of(await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=3, allow_paid_stars=5, message=T("x"))) == "BALANCE_TOO_LOW")
    check("paid message bad amount refused", err_of(await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=3, allow_paid_stars=10**9, message=T("x"))) == "STARS_INVALID")
    pay.credit_stars(bob["id"], 20)
    await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=3, allow_paid_stars=5, message=T("paid"))
    um = await wait_push(alice["id"], "updateGroupCallMessage")
    check("paid message carries stars", um.message.paid_message_stars == 5)
    await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=3, allow_paid_stars=5, message=T("paid"))
    check("paid message not charged twice", pay.balance_of(bob["id"]) == 15)
    st = await call(ca, "phone.getGroupCallStars", call=ic)
    check("stars total + donor", st.total_stars == 5 and len(st.top_donors) == 1 and st.top_donors[0].stars == 5)
    st = await call(cb, "phone.getGroupCallStars", call=ic)
    check("my donation flagged", st.top_donors[0].my is True and st.top_donors[0].top is True)
    await call(ca, "phone.toggleGroupCallSettings", call=ic, messages_enabled=False)
    check("messages disabled", err_of(await call(cb, "phone.sendGroupCallMessage", call=ic, random_id=4, message={"_": "textWithEntities", "text": "x", "entities": []})) == "GROUPCALL_FORBIDDEN")
    await call(ca, "phone.deleteGroupCallParticipantMessages", call=ic, participant=ip(bob))
    check("admin deletes participant messages", gc._q("SELECT COUNT(*) FROM group_call_messages WHERE call_id=?", (call1.id,)).fetchone()[0] == 0)

    # ---------- presentation / record ----------
    r = await call(cb, "phone.joinGroupCallPresentation", call=ic, params=jp(5000, video=True))
    check("presentation set", A(r.updates[0].participants[0], "presentation") is not None)
    check("second presenter refused", err_of(await call(ca, "phone.joinGroupCallPresentation", call=ic, params=jp(6000, video=True))) == "GROUPCALL_FORBIDDEN")
    await call(cb, "phone.leaveGroupCallPresentation", call=ic)
    check("presentation removed", A(gc._part(call1.id, bob["id"]), "presentation") is None)
    r = await call(ca, "phone.toggleGroupCallRecord", call=ic, start=True, title="rec")
    check("record started flag", A([u for u in r.updates if u._ == "updateGroupCall"][0].call, "record_start_date"))
    check("record twice refused", err_of(await call(ca, "phone.toggleGroupCallRecord", call=ic, start=True)) == "GROUPCALL_NOT_MODIFIED")
    await call(ca, "phone.toggleGroupCallRecord", call=ic)

    # ---------- leave / discard ----------
    r = await call(cb, "phone.leaveGroupCall", call=ic, source=2000)
    check("leave -> participant left=true", A(r.updates[0].participants[0], "left"))
    check("leave again idempotent", err_of(await call(cb, "phone.leaveGroupCall", call=ic, source=2000)) is None)
    check("non-admin can't discard", err_of(await call(cb, "phone.discardGroupCall", call=ic)) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "phone.discardGroupCall", call=ic)
    check("discard -> groupCallDiscarded + duration message", [u for u in r.updates if u._ == "updateGroupCall"][0].call._ == "groupCallDiscarded"
          and any(u._ == "updateNewMessage" and u.message.action._ == "messageActionGroupCall" and A(u.message.action, "duration") is not None for u in r.updates))
    check("joining ended call -> GROUPCALL_INVALID", err_of(await call(cb, "phone.joinGroupCall", call=ic, join_as={"_": "inputPeerSelf"}, params=jp(7))) == "GROUPCALL_INVALID")
    check("chat flags cleared", gc.chat_call_flags(chat["id"]) == (False, False) and gc.chat_input_call(chat["id"]) is None)

    # ---------- scheduled call in a supergroup ----------
    check("past schedule refused", err_of(await call(ca, "phone.createGroupCall", peer=ipch(chan), random_id=10, schedule_date=int(time.time()) - 5)) == "SCHEDULE_DATE_INVALID")
    r = await call(ca, "phone.createGroupCall", peer=ipch(chan), random_id=11, schedule_date=int(time.time()) + 3600, title="Later")
    sc = [u for u in r.updates if u._ == "updateGroupCall"][0].call
    check("scheduled call has schedule_date", sc.schedule_date and any(u.message.action._ == "messageActionGroupCallScheduled" for u in r.updates if u._ == "updateNewChannelMessage"))
    check("join before start refused", err_of(await call(cb, "phone.joinGroupCall", call=icall(sc), join_as={"_": "inputPeerSelf"}, params=jp(8))) == "GROUPCALL_INVALID")
    r = await call(cb, "phone.toggleGroupCallStartSubscription", call=icall(sc), subscribed=True)
    check("subscribed flag", A([u for u in r.updates if u._ == "updateGroupCall"][0].call, "schedule_start_subscribed"))
    check("non-admin can't start", err_of(await call(cb, "phone.startScheduledGroupCall", call=icall(sc))) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "phone.startScheduledGroupCall", call=icall(sc))
    check("started: no schedule_date", A([u for u in r.updates if u._ == "updateGroupCall"][0].call, "schedule_date") is None)
    r = await call(cb, "phone.joinGroupCall", call=icall(sc), join_as={"_": "inputPeerSelf"}, params=jp(9))
    check("join after start", gc._count(sc.id) == 1)
    # live stream / rtmp
    await call(ca, "phone.discardGroupCall", call=icall(sc))
    r = await call(ca, "phone.createGroupCall", peer=ipch(chan), random_id=12, rtmp_stream=True)
    rt = [u for u in r.updates if u._ == "updateGroupCall"][0].call
    check("rtmp call flagged", A(rt, "rtmp_stream"))
    k1 = await call(ca, "phone.getGroupCallStreamRtmpUrl", peer=ipch(chan), revoke=False)
    k2 = await call(ca, "phone.getGroupCallStreamRtmpUrl", peer=ipch(chan), revoke=False)
    k3 = await call(ca, "phone.getGroupCallStreamRtmpUrl", peer=ipch(chan), revoke=True)
    check("rtmp key stable, revoke rotates", k1.key == k2.key != k3.key)
    check("stream channels", (await call(ca, "phone.getGroupCallStreamChannels", call=icall(rt)))._ == "phone.groupCallStreamChannels")
    await call(ca, "phone.discardGroupCall", call=icall(rt))

    # ---------- conference ----------
    blk = lambda n: bytes([n]) * 40
    pk = (1 << 200) + 5
    check("conference join needs block", err_of(await call(ca, "phone.createConferenceCall", random_id=50, join=True, public_key=pk, block=b"", params=jp(10))) == "BLOCK_INVALID")
    r = await call(ca, "phone.createConferenceCall", random_id=50, join=True, public_key=pk, block=blk(1), params=jp(10))
    cf = [u for u in r.updates if u._ == "updateGroupCall"][0].call
    check("createConferenceCall(join) -> conference call with link, me joined", A(cf, "conference") and "t.me/call/" in cf.invite_link and gc._count(cf.id) == 1)
    r_again = await call(ca, "phone.createConferenceCall", random_id=50, join=True, public_key=pk, block=blk(1), params=jp(10))
    check("conference create retry idempotent", [u for u in r_again.updates if u._ == "updateGroupCall"][0].call.id == cf.id)
    icf = icall(cf)
    check("stranger can't read conference", err_of(await call(co, "phone.getGroupCall", call=icf, limit=5)) == "GROUPCALL_FORBIDDEN")
    r = await call(ca, "phone.inviteConferenceCallParticipant", call=icf, user_id=iuser(bob), video=True)
    invm = r.updates[0].message
    check("invite -> messageActionConferenceCall(active, video)", invm.action._ == "messageActionConferenceCall" and A(invm.action, "active") and A(invm.action, "video") and invm.action.call_id == cf.id)
    pm = await wait_push(bob["id"], "updateNewMessage")
    check("bob got the invitation message", pm.message.action._ == "messageActionConferenceCall")
    check("invite already-invited user ok / self refused", err_of(await call(ca, "phone.inviteConferenceCallParticipant", call=icf, user_id={"_": "inputUserSelf"})) == "USER_ID_INVALID")
    r = await call(cb, "phone.joinGroupCall", call={"_": "inputGroupCallInviteMessage", "msg_id": pm.message.id}, join_as={"_": "inputPeerSelf"}, params=jp(20), public_key=pk, block=blk(2))
    check("bob joins via invitation message", gc._count(cf.id) == 2)
    cb_up = await wait_push(alice["id"], "updateGroupCallChainBlocks")
    check("alice got bob's join block on sub-chain 0", cb_up.sub_chain_id == 0 and bytes(cb_up.blocks[0]) == blk(2))
    check("join without block refused", err_of(await call(eve and ce, "phone.joinGroupCall", call={"_": "inputGroupCallSlug", "slug": cf.invite_link.rsplit("/", 1)[1]}, join_as={"_": "inputPeerSelf"}, params=jp(30), public_key=pk, block=b"")) == "BLOCK_INVALID")
    r = await call(ce, "phone.joinGroupCall", call={"_": "inputGroupCallSlug", "slug": cf.invite_link.rsplit("/", 1)[1]}, join_as={"_": "inputPeerSelf"}, params=jp(30), public_key=pk, block=blk(3))
    check("eve joins by slug", gc._count(cf.id) == 3)
    check("bad slug", err_of(await call(co, "phone.joinGroupCall", call={"_": "inputGroupCallSlug", "slug": "nope"}, join_as={"_": "inputPeerSelf"}, params=jp(31), public_key=pk, block=blk(3))) == "GROUPCALL_INVALID")
    r = await call(ca, "phone.getGroupCallChainBlocks", call=icf, sub_chain_id=0, offset=1, limit=10)
    u0 = r.updates[0]
    check("getGroupCallChainBlocks from offset", [bytes(b) for b in u0.blocks] == [blk(2), blk(3)] and u0.next_offset == 3)
    await call(cb, "phone.sendConferenceCallBroadcast", call=icf, block=blk(9))
    bu = await wait_push(alice["id"], "updateGroupCallChainBlocks")
    check("broadcast block relayed on sub-chain 1", bu.sub_chain_id == 1 and bytes(bu.blocks[0]) == blk(9))
    check("broadcast needs block", err_of(await call(cb, "phone.sendConferenceCallBroadcast", call=icf, block=b"")) is not None)
    check("encrypted message relayed", is_true(await call(cb, "phone.sendGroupCallEncryptedMessage", call=icf, encrypted_message=b"secret")))
    em = await wait_push(alice["id"], "updateGroupCallEncryptedMessage")
    check("...to others with sender", bytes(em.encrypted_message) == b"secret" and em.from_id.user_id == bob["id"])
    check("non-creator can't kick", err_of(await call(cb, "phone.deleteConferenceCallParticipants", call=icf, ids=[eve["id"]], kick=True, block=blk(4))) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "phone.deleteConferenceCallParticipants", call=icf, ids=[eve["id"]], kick=True, block=blk(4))
    check("creator kicks eve: left + block", gc._count(cf.id) == 2 and A(r.updates[0].participants[0], "left"))
    check("eve can't read blocks? (still invited/participant row) - she is left", gc._part(cf.id, eve["id"])["left"] == 1)
    r = await call(cb, "phone.deleteConferenceCallParticipants", call=icf, ids=[bob["id"]], block=blk(5))
    check("self removal allowed", gc._count(cf.id) == 1)
    # decline flow
    r = await call(ca, "phone.inviteConferenceCallParticipant", call=icf, user_id=iuser(eve))
    dm = r.updates[0].message
    emsg = (await wait_push(eve["id"], "updateNewMessage")).message
    r = await call(ce, "phone.declineConferenceCallInvite", msg_id=emsg.id)
    check("decline -> edited message not active / not missed", r.updates[0]._ == "updateEditMessage" and not A(r.updates[0].message.action, "active", False))
    check("decline twice refused", err_of(await call(ce, "phone.declineConferenceCallInvite", call=None, msg_id=emsg.id)) == "GROUPCALL_NOT_MODIFIED")
    # ending: last participant leaves -> conference ends, invite messages updated
    r = await call(ca, "phone.inviteConferenceCallParticipant", call=icf, user_id=iuser(bob))
    r = await call(ca, "phone.leaveGroupCall", call=icf, source=10)
    check("last leave ends the conference", gc._call(cf.id)["state"] == "discarded")
    mrow = db.get_message(int(pm.message.id))
    check("old invitation became missed/inactive", _json.loads(mrow["action_data"]).get("active") is False)
    check("ended conference refuses join", err_of(await call(cb, "phone.joinGroupCall", call=icf, join_as={"_": "inputPeerSelf"}, params=jp(40), public_key=pk, block=blk(1))) == "GROUPCALL_INVALID")

    # ---------- sweeper ----------
    r = await call(ca, "phone.createGroupCall", peer=ipc(chat), random_id=70)
    c3 = [u for u in r.updates if u._ == "updateGroupCall"][0].call
    await call(cb, "phone.joinGroupCall", call=icall(c3), join_as={"_": "inputPeerSelf"}, params=jp(70))
    gc._exec("UPDATE group_call_participants SET last_seen=? WHERE call_id=?", (int(time.time()) - 10000, c3.id))
    await gc.register.sweep()
    check("idle participant swept", gc._count(c3.id) == 0)

    # ---------- media backend seam ----------
    class Backend:
        async def join(self, c, p, params, presentation):
            return {"transport": {"ufrag": "srv", "pwd": "pw", "fingerprints": [], "candidates": []}}
        async def leave(self, c, p):
            pass
    gc.set_media_backend(Backend())
    r = await call(cb, "phone.joinGroupCall", call=icall(c3), join_as={"_": "inputPeerSelf"}, params=jp(71))
    conn_u = [u for u in r.updates if u._ == "updateGroupCallConnection"]
    check("media backend answer -> updateGroupCallConnection", conn_u and "srv" in conn_u[0].params.data)
    gc.set_media_backend(None)

    # ---------- misc ----------
    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
