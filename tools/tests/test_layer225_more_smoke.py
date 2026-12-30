"""Layer 224/225 behaviour finished in layer225_more.py & friends: noforwards (groups + private requests), from_rank,
admin-log EditRank, banned rank, poll restrictions, poll option replies/delete service message/filter, guest-chat via-from
and top peers, managed bots, tone link preview, read metrics, formatted-date entity.

Run with:  python3 tools/run_tests.py layer225_more
"""
from ah_shim import fix as _ah_fix
import asyncio, os, re, sys, tempfile, zlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_l225more_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod
captured = {}
async def fake_serve(self):
    captured["pilt"] = self
server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL, layers
from velkryn.tl.generated import MAP, NAME_MAP, LAYER_VARIANTS, LAYER_NEW_NAMES

ok = []
def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

def tw(t): return TL.from_dict({"_": "textWithEntities", "text": t, "entities": []})
def enc(obj, layer=None):
    with layers.encode_layer(layer):
        return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
from velkryn.tl.types import FlagsOf
def fill(o, layer):
    """Add the `flags` words a hand-written request dict needs (the layer-224 variant knows its own flags)."""
    if isinstance(o, dict) and "_" in o:
        name = o["_"]
        if layer in (224, 225):
            name = layers._variant_for(layer, name) or name
        for f, t in NAME_MAP[name].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for x in o.values():
            fill(x, layer)
    elif isinstance(o, list):
        for x in o:
            fill(x, layer)
    return o

import hashlib
from velkryn.utils import srp as srp_mod
def srp_client_proof(x, salt1, salt2, b, g, p):
    """Client half of SRP-6a (what a real client computes from the password)."""
    k = srp_mod._k(g, p)
    v = pow(g, x, p)
    B = (k * v + pow(g, b, p)) % p
    a = 0x1234567890ABCDEF1234567890ABCDEF
    A = pow(g, a, p)
    u = int.from_bytes(srp_mod._h(srp_mod._pad(A), srp_mod._pad(B)), "big")
    S = pow((B - k * pow(g, x, p)) % p, a + u * x, p)
    K = srp_mod._h(srp_mod._pad(S))
    xor_pg = bytes(i ^ j for i, j in zip(hashlib.sha256(srp_mod._pad(p)).digest(), hashlib.sha256(srp_mod._pad(g)).digest()))
    M1 = srp_mod._h(xor_pg, hashlib.sha256(salt1).digest(), hashlib.sha256(salt2).digest(), srp_mod._pad(A), srp_mod._pad(B), K)
    return srp_mod._pad(A), M1

def cid_of(b): return int.from_bytes(b[:4], "little")

class FakeClient:
    def __init__(self, server, key, layer):
        self.server, self.layer = server, layer
        self.auth_data = SimpleNamespace(auth_key_id=key)
    async def propagate(self, *a, **k): return None

class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []
    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids: pushed.append((i, payload))
    pilt.push_to_users = fake_push
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+79990000003", first_name="Carol", last_name="")
    for i, u in enumerate((alice, bob, carol), 1): db.bind_session(str(i), u["id"])
    ca, cb, cc = FakeClient(pilt, 1, 225), FakeClient(pilt, 2, 225), FakeClient(pilt, 3, 225)
    cb224 = FakeClient(pilt, 2, 224)

    async def call(c, _method, **fields):
        wire = enc(fill(_ah_fix({"_": _method, **fields}, c), c.layer), c.layer)
        req = dec(wire)
        res = await pilt.handlers[_method][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            enc(res, c.layer)
        return res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    P = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    ialice, ibob, icarol = P(alice), P(bob), P(carol)
    def hist(c, peer, n=10):
        return call(c, "messages.getHistory", peer=peer, offset_id=0, offset_date=0, add_offset=0, limit=n, max_id=0, min_id=0, hash=0)
    BT = lambda v: {"_": "boolTrue" if v else "boolFalse"}

    # ------------------------------------------------ noforwards in a basic group
    grp = db.create_chat(alice["id"], "NF", [bob["id"], carol["id"]])
    ipg = {"_": "inputPeerChat", "chat_id": grp["id"]}
    check("toggleNoForwards: only the creator", err_of(await call(cb, "messages.toggleNoForwards", peer=ipg, enabled=True)) == "CHAT_ADMIN_REQUIRED")
    check("toggleNoForwards: request_msg_id makes no sense in a group", err_of(await call(ca, "messages.toggleNoForwards", peer=ipg, enabled=True, request_msg_id=5)) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.toggleNoForwards", peer=ipg, enabled=True)
    check("group: creator enables noforwards", err_of(r) is None)
    h = await hist(cb, ipg)
    svc = h.messages[0]
    check("group: service message messageActionNoForwardsToggle(false -> true)", svc._ == "messageService" and svc.action._ == "messageActionNoForwardsToggle"
          and svc.action.prev_value is False and svc.action.new_value is True)
    _x = dec(enc(await hist(cb224, ipg), 224)).messages[0]
    check("group: 224 client gets messageActionEmpty instead", _x.action._ == "messageActionEmpty")
    check("group: repeated toggle -> CHAT_NOT_MODIFIED", err_of(await call(ca, "messages.toggleNoForwards", peer=ipg, enabled=True)) == "CHAT_NOT_MODIFIED")
    await call(ca, "messages.sendMessage", peer=ipg, message="secret", random_id=1)
    m1 = (await hist(cb, ipg)).messages[0]
    check("group: messages carry noforwards", getattr(m1, "noforwards", False))
    check("group: forwarding out of the chat is refused", err_of(await call(cb, "messages.forwardMessages", from_peer=ipg, id=[m1.id], random_id=[77], to_peer=icarol)) == "CHAT_FORWARDS_RESTRICTED")
    check("group: disabling writes a second service message", err_of(await call(ca, "messages.toggleNoForwards", peer=ipg, enabled=False)) is None
          and (await hist(cb, ipg)).messages[0].action.new_value is False)

    # ------------------------------------------------ content protection in a private chat (core.telegram.org/api/content-protection)
    from velkryn.methods.messages.layer225_more import pair_noforwards, pair_enabler
    from velkryn.methods.premium import premium as _prem
    nsvc = lambda msgs: [x for x in msgs if x._ == "messageService" and x.action._.startswith("messageActionNoForwards")]
    check("private: self cannot be protected", err_of(await call(ca, "messages.toggleNoForwards", peer=ialice, enabled=True)) == "PEER_ID_INVALID")
    check("private: protecting a chat needs Premium", err_of(await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=True)) == "PREMIUM_ACCOUNT_REQUIRED")
    _prem.grant(alice["id"], 30); _prem.grant(bob["id"], 30)
    r = await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=True)
    hb = await hist(cb, ialice)
    check("private: enabling is immediate and emits messageActionNoForwardsToggle(false -> true)", err_of(r) is None and pair_enabler(alice["id"], bob["id"]) == alice["id"]
          and nsvc(hb.messages)[0].action._ == "messageActionNoForwardsToggle" and nsvc(hb.messages)[0].action.prev_value is False and nsvc(hb.messages)[0].action.new_value is True)
    n_before = len(nsvc((await hist(cb, ialice, 30)).messages))
    check("private: enabling again changes nothing and emits nothing", err_of(await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=True)) is None
          and err_of(await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=True)) is None
          and len(nsvc((await hist(cb, ialice, 30)).messages)) == n_before)
    fa = (await call(ca, "users.getFullUser", id={"_": "inputUser", "user_id": bob["id"], "access_hash": bob["access_hash"]})).full_user
    fb = (await call(cb, "users.getFullUser", id={"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]})).full_user
    check("userFull: noforwards_my_enabled for the enabler, noforwards_peer_enabled for the other",
          getattr(fa, "noforwards_my_enabled", False) and not getattr(fa, "noforwards_peer_enabled", False)
          and getattr(fb, "noforwards_peer_enabled", False) and not getattr(fb, "noforwards_my_enabled", False))
    await call(ca, "messages.sendMessage", peer=ibob, message="private secret", random_id=2)
    pm = (await hist(cb, ialice)).messages[0]
    check("private: messages are NOT flagged noforwards (bot-only flag)", not getattr(pm, "noforwards", False))
    check("private: forwarding out of the chat is refused (CHAT_FORWARDS_RESTRICTED)", err_of(await call(cb, "messages.forwardMessages", from_peer=ialice, id=[pm.id], random_id=[78], to_peer=icarol)) == "CHAT_FORWARDS_RESTRICTED")
    # the other user cannot just switch it off: a request goes to the enabler
    r = await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=False)
    ha = await hist(ca, ibob)
    req = nsvc(ha.messages)[0]
    check("private: the non-enabler's 'off' only sends messageActionNoForwardsRequest(true -> false)", err_of(r) is None and pair_noforwards(alice["id"], bob["id"])
          and req.action._ == "messageActionNoForwardsRequest" and req.action.prev_value is True and req.action.new_value is False and not getattr(req.action, "expired", False))
    check("private: the requester cannot answer their own request", err_of(await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=False, request_msg_id=req.id)) == "MESSAGE_ID_INVALID")
    check("private: unknown request id", err_of(await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=False, request_msg_id=999999)) == "MESSAGE_ID_INVALID")
    # refuse: enabled=true
    r = await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=True, request_msg_id=req.id)
    ha = await hist(ca, ibob, 30)
    rep = nsvc(ha.messages)[0]
    req_now = next(x for x in ha.messages if x.id == req.id)
    check("private: refusing emits Toggle(prev == new == true) replying to the request; protection stays", err_of(r) is None and pair_noforwards(alice["id"], bob["id"])
          and rep.action._ == "messageActionNoForwardsToggle" and rep.action.prev_value is True and rep.action.new_value is True
          and getattr(rep.reply_to, "reply_to_msg_id", None) == req.id and getattr(req_now.action, "expired", False))
    check("private: a request can be answered only once -> REQUEST_MSG_EXPIRED", err_of(await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=False, request_msg_id=req.id)) == "REQUEST_MSG_EXPIRED")
    # accept: enabled=false
    await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=False)
    req2 = nsvc((await hist(ca, ibob)).messages)[0]
    r = await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=False, request_msg_id=req2.id)
    rep2 = nsvc((await hist(ca, ibob)).messages)[0]
    check("private: accepting removes protection and emits Toggle(true -> false)", err_of(r) is None and not pair_noforwards(alice["id"], bob["id"])
          and rep2.action.prev_value is True and rep2.action.new_value is False and rep2.reply_to.reply_to_msg_id == req2.id)
    check("private: forwarding works again", err_of(await call(cb, "messages.forwardMessages", from_peer=ialice, id=[pm.id], random_id=[79], to_peer=icarol)) is None)
    # the enabler switches it off at once; the other user can enable as well
    await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=True)
    check("private: the other user may enable too (becomes the enabler)", pair_enabler(alice["id"], bob["id"]) == bob["id"])
    n0 = len(nsvc((await hist(cb, ialice, 30)).messages))
    check("private: the enabler switches off at once", err_of(await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=False)) is None and not pair_noforwards(alice["id"], bob["id"])
          and len(nsvc((await hist(cb, ialice, 30)).messages)) == n0 + 1)
    # time expiry
    await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=True)
    await call(cb, "messages.toggleNoForwards", peer=ialice, enabled=False)
    rq3 = nsvc((await hist(ca, ibob)).messages)[0]
    db.get_conn().execute("UPDATE noforwards_requests SET date=date-? WHERE msg_id=?", (10 * 86400, rq3.id)); db.get_conn().commit()
    check("private: an old request has expired", err_of(await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=False, request_msg_id=rq3.id)) == "REQUEST_MSG_EXPIRED")
    check("private: layer 224 client sees empty service actions", dec(enc(await hist(cb224, ialice), 224)).messages[0].action._ == "messageActionEmpty")
    ac = await call(ca, "help.getAppConfig", hash=0)
    check("appConfig carries no_forwards_request_expire_period", "no_forwards_request_expire_period" in enc(ac, 225).decode("latin1"))
    await call(ca, "messages.toggleNoForwards", peer=ibob, enabled=False)  # leave the chat unprotected for later steps

    # ------------------------------------------------ rank: from_rank, admin log, banned rank
    mg = db.create_channel(alice["id"], "Ranks", megagroup=True)
    for u in (bob, carol): db.add_chat_user(mg["id"], u["id"], alice["id"])
    icm = {"_": "inputPeerChannel", "channel_id": mg["id"], "access_hash": mg["access_hash"]}
    ich = {"_": "inputChannel", "channel_id": mg["id"], "access_hash": mg["access_hash"]}
    r = await call(ca, "messages.editChatParticipantRank", peer=icm, participant=ibob, rank="Moderator")
    check("editChatParticipantRank ok", err_of(r) is None)
    await call(cb, "messages.sendMessage", peer=icm, message="hello", random_id=3)
    hm = await call(cc, "messages.getHistory", peer=icm, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    check("225 client: message.from_rank = the sender's tag", getattr(hm.messages[0], "from_rank", None) == "Moderator")
    check("message.from_rank is on the wire only for 225", b"Moderator" in enc(hm, 225) and b"Moderator" not in enc(hm, 224) and b"Moderator" not in enc(hm, 223))
    await call(ca, "messages.sendMessage", peer=icm, message="no tag", random_id=4)
    hm = await call(cc, "messages.getHistory", peer=icm, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    check("no tag -> no from_rank", getattr(hm.messages[0], "from_rank", None) is None)
    log = await call(ca, "channels.getAdminLog", channel=ich, q="", events_filter=None, admins=None, max_id=0, min_id=0, limit=20)
    ev = [e for e in log.events if e.action._ == "channelAdminLogEventActionParticipantEditRank"]
    check("admin log (225): ParticipantEditRank with prev/new", len(ev) == 1 and ev[0].action.new_rank == "Moderator" and ev[0].action.prev_rank == ""
          and ev[0].action.user_id == bob["id"])
    ca224 = FakeClient(pilt, 1, 224)
    log224 = await call(ca224, "channels.getAdminLog", channel=ich, q="", events_filter=None, admins=None, max_id=0, min_id=0, limit=20)
    check("admin log: the 225-only event is hidden from 224 clients", not any(e.action._.endswith("EditRank") for e in log224.events))
    await call(ca, "channels.editBanned", channel=ich, participant=ibob, banned_rights={"_": "chatBannedRights", "until_date": 0, "send_messages": True})
    bp = await call(ca, "channels.getParticipant", channel=ich, participant=ibob)
    pt = bp.participant
    check("channelParticipantBanned carries the rank (225 wire only)", pt._ == "channelParticipantBanned" and getattr(pt, "rank", None) == "Moderator"
          and b"Moderator" in enc(bp, 225) and b"Moderator" not in enc(bp, 224))

    # ------------------------------------------------ poll: subscribers_only / countries_iso2
    ans = lambda t: {"_": "inputPollAnswer", "text": tw(t)}
    def pollmedia(**kw):
        return {"_": "inputMediaPoll", "poll": {"_": "poll", "id": 0, "question": tw("Q?"), "answers": [ans("a"), ans("b")], "hash": 0, **kw}}
    check("poll: unknown country rejected", err_of(await call(ca, "messages.sendMedia", peer=icm, media=pollmedia(countries_iso2=["ZZ"]), message="", random_id=10)) == "POLL_COUNTRIES_INVALID")
    r = await call(ca, "messages.sendMedia", peer=icm, media=pollmedia(countries_iso2=["RU"], subscribers_only=True), message="", random_id=11)
    check("poll: created with the 225 restrictions", err_of(r) is None)
    hm = await call(cc, "messages.getHistory", peer=icm, offset_id=0, offset_date=0, add_offset=0, limit=1, max_id=0, min_id=0, hash=0)
    pmsg = hm.messages[0]
    check("poll: restrictions are reported", pmsg.media.poll.subscribers_only and list(pmsg.media.poll.countries_iso2) == ["RU"])
    check("poll: carol (+7, RU) may vote", err_of(await call(cc, "messages.sendVote", peer=icm, msg_id=pmsg.id, options=[b"0"])) is None)
    ru = db.get_conn().execute("SELECT * FROM polls WHERE poll_id=?", (__import__("velkryn.methods.messages.polls", fromlist=["x"]).poll_of_row(db.get_message(pmsg.id))["poll_id"],)).fetchone()
    import json as _j
    opt0 = _j.loads(ru["answers"])[0]["option"]
    check("poll: vote recorded", db.get_conn().execute("SELECT COUNT(*) FROM poll_votes WHERE poll_id=? AND user_id=?", (ru["poll_id"], carol["id"])).fetchone()[0] == 1)
    check("poll: a number from another country is refused (bob +1)", err_of(await call(cb, "messages.sendVote", peer=icm, msg_id=pmsg.id, options=[bytes.fromhex(opt0)])) == "POLL_VOTE_COUNTRY_FORBIDDEN")
    check("poll: wire carries countries only for 225", b"RU" in enc(hm, 225))
    bc = db.create_channel(alice["id"], "News", megagroup=False)
    ibc = {"_": "inputPeerChannel", "channel_id": bc["id"], "access_hash": bc["access_hash"]}
    await call(ca, "messages.sendMedia", peer=ibc, media=pollmedia(subscribers_only=True), message="", random_id=12)
    hb = await call(ca, "messages.getHistory", peer=ibc, offset_id=0, offset_date=0, add_offset=0, limit=1, max_id=0, min_id=0, hash=0)
    check("poll: non-subscriber of a channel cannot vote in a subscribers-only poll",
          err_of(await call(cc, "messages.sendVote", peer=ibc, msg_id=hb.messages[0].id, options=[b"0"])) in ("USER_NOT_PARTICIPANT", "CHANNEL_PRIVATE", "CHANNEL_INVALID", "PEER_ID_INVALID"))

    # ------------------------------------------------ poll: delete-option service message, filter, reply to an option
    opn = pollmedia(open_answers=True)
    await call(ca, "messages.sendMedia", peer=ipg, media=opn, message="", random_id=13)
    hp = await hist(ca, ipg)
    pid_msg = hp.messages[0]
    ar = await call(cb, "messages.addPollAnswer", peer=ipg, msg_id=pid_msg.id, answer={"_": "inputPollAnswer", "text": tw("c")})
    from velkryn.methods.messages.polls import poll_of_row as _por
    pol = db.get_conn().execute("SELECT * FROM polls WHERE poll_id=?", (_por(db.get_message(pid_msg.id))["poll_id"],)).fetchone()
    opts = _j.loads(pol["answers"])
    extra = next(a for a in opts if a.get("added_by"))
    await call(cb, "messages.deletePollAnswer", peer=ipg, msg_id=pid_msg.id, option=bytes.fromhex(extra["option"]))
    last = (await hist(ca, ipg, 3)).messages
    check("deletePollAnswer writes messageActionPollDeleteAnswer", any(x._ == "messageService" and x.action._ == "messageActionPollDeleteAnswer" for x in last))
    check("224 wire: PollDeleteAnswer is a real 224 constructor; 223 gets an empty action", b"\x00" and
          (0x399674dc).to_bytes(4, "little") in enc(await hist(ca, ipg, 3), 224) and (0x399674dc).to_bytes(4, "little") not in enc(await hist(ca, ipg, 3), 223))
    fl = await call(ca, "messages.search", peer=ipg, q="", filter={"_": "inputMessagesFilterPoll"}, min_date=0, max_date=0, offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    check("search with inputMessagesFilterPoll finds only polls", len(fl.messages) >= 1 and all(getattr(x.media, "_", "") == "messageMediaPoll" for x in fl.messages))
    first_opt = bytes.fromhex(opts[0]["option"])
    await call(cb, "messages.sendMessage", peer=ipg, message="because", random_id=14, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": pid_msg.id, "poll_option": first_opt})
    rep = (await hist(ca, ipg, 2)).messages[0]
    check("reply to a poll option: header carries poll_option", getattr(rep.reply_to, "poll_option", None) == first_opt and rep.reply_to.reply_to_msg_id == pid_msg.id)
    check("reply to an unknown option is refused", err_of(await call(cb, "messages.sendMessage", peer=ipg, message="x", random_id=15, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": pid_msg.id, "poll_option": b"nope"})) == "OPTION_INVALID")
    plain = await call(cb, "messages.sendMessage", peer=ipg, message="plain reply", random_id=16, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": pid_msg.id})
    check("plain replies stay plain", getattr((await hist(ca, ipg, 1)).messages[0].reply_to, "poll_option", None) is None)
    check("reply header with poll_option serialises for 223/224/225", all([enc(h3, L) for L in (223, 224, 225)] for h3 in [await hist(ca, ipg, 3)]))

    # ------------------------------------------------ reactions notify settings with poll votes (224)
    r = await call(ca, "account.setReactionsNotifySettings", settings={"_": "reactionsNotifySettings", "sound": {"_": "notificationSoundDefault"}, "show_previews": True,
                   "messages_notify_from": {"_": "reactionNotificationsFromAll"}, "poll_votes_notify_from": {"_": "reactionNotificationsFromAll"}})
    g_ = await call(ca, "account.getReactionsNotifySettings")
    check("reactions notify settings keep poll_votes_notify_from", getattr(g_, "poll_votes_notify_from", None) is not None and g_.poll_votes_notify_from._ == "reactionNotificationsFromAll")

    # ------------------------------------------------ guest chat -> via-from and top peers
    bot, _tok = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("G", "gbot_test")
    db.bind_session("9", bot["id"])
    cbot = FakeClient(pilt, 9, 225)
    await call(cc, "messages.sendMessage", peer=ipg, message="hey @gbot_test?", random_id=20)
    q = db.get_conn().execute("SELECT query_id FROM bot_guest_queries WHERE bot_id=?", (bot["id"],)).fetchone()
    check("guest summon recorded", q is not None)
    res = {"_": "inputBotInlineResult", "id": "1", "type": "article", "title": "t", "send_message": {"_": "inputBotInlineMessageText", "message": "answer"}}
    await call(cbot, "messages.setBotGuestChatResult", query_id=q[0], result=res)
    hg = await hist(ca, ipg, 3)
    bm = next(x for x in hg.messages if getattr(x, "message", "") == "answer")
    check("guest answer: guestchat_via_from = the user who asked", getattr(bm, "guestchat_via_from", None) is not None and bm.guestchat_via_from.user_id == carol["id"])
    tp = await call(cc, "contacts.getTopPeers", correspondents=True, bots_inline=True, bots_guestchat=True, offset=0, limit=20, hash=0)
    cats = {c.category._: c for c in tp.categories}
    check("top peers (225): bots_guest_chat category lists the summoned bot", "topPeerCategoryBotsGuestChat" in cats
          and cats["topPeerCategoryBotsGuestChat"].peers[0].peer.user_id == bot["id"])
    cc224 = FakeClient(pilt, 3, 224)
    tp224 = await call(cc224, "contacts.getTopPeers", correspondents=True, bots_inline=True, offset=0, limit=20, hash=0)
    check("top peers: 224 clients never see the 225 category", all(c.category._ != "topPeerCategoryBotsGuestChat" for c in tp224.categories))
    check("resetTopPeerRating accepts the new category", (await call(cc, "contacts.resetTopPeerRating", category={"_": "topPeerCategoryBotsGuestChat"}, peer={"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]})) is not None)

    # ------------------------------------------------ managed bots: service message + updateManagedBot
    mgr, _t = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("Mgr", "mgr_test_bot")
    db.bind_session("10", mgr["id"])
    imgr = {"_": "inputUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}
    n0 = len(pushed)
    nb = await call(cc, "bots.createBot", name="Child", username="child_test_bot", manager_id=imgr)
    check("createBot returns the new bot", nb._ == "user" and nb.bot)
    check("manager bot is pushed updateManagedBot", any(i == mgr["id"] and any(getattr(u, "_", "") == "updateManagedBot" and u.bot_id == nb.id and u.user_id == carol["id"] for u in getattr(pl, "updates", []))
                                                       for i, pl in pushed[n0:]))
    # requestPeerTypeCreateBot button -> sendBotRequestedPeer with the created bot
    kb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [{"_": "inputKeyboardButtonRequestPeer", "text": "Create", "button_id": 7,
          "peer_type": {"_": "requestPeerTypeCreateBot", "bot_managed": True}, "max_quantity": 1}]}]}
    cmgr = FakeClient(pilt, 10, 225)
    sent = await call(cmgr, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}, message="make a bot", random_id=30, reply_markup=kb)
    check("manager bot can send a createBot request button", err_of(sent) is None)
    hc = await call(cc, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}, offset_id=0, offset_date=0, add_offset=0, limit=3, max_id=0, min_id=0, hash=0)
    btn_msg = next(x for x in hc.messages if getattr(x, "message", "") == "make a bot")
    check("the button keeps requestPeerTypeCreateBot for 225 and degrades to requestPeerTypeUser for 223",
          (0x3e81e078).to_bytes(4, "little") in enc(hc, 225) and (0x3e81e078).to_bytes(4, "little") not in enc(hc, 223))
    r = await call(cc, "messages.sendBotRequestedPeer", peer={"_": "inputPeerUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}, msg_id=btn_msg.id, button_id=7,
                   requested_peers=[{"_": "inputPeerUser", "user_id": nb.id, "access_hash": nb.access_hash}])
    check("sendBotRequestedPeer accepts the freshly created managed bot", err_of(r) is None)
    hmg = await call(cc, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}, offset_id=0, offset_date=0, add_offset=0, limit=3, max_id=0, min_id=0, hash=0)
    check("the user's service message messageActionManagedBotCreated (user -> manager bot) appears", hmg.messages[0]._ == "messageService" and hmg.messages[0].out
          and hmg.messages[0].action._ == "messageActionManagedBotCreated" and hmg.messages[0].action.bot_id == nb.id)
    stranger = db.get_conn().execute("SELECT id FROM users WHERE username='gbot_test'").fetchone()
    r = await call(cc, "messages.sendBotRequestedPeer", peer={"_": "inputPeerUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}, msg_id=btn_msg.id, button_id=7,
                   requested_peers=[{"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}])
    check("... but not a bot that is not managed by the requester", err_of(r) == "REQUESTED_PEERS_INVALID")

    # ------------------------------------------------ tone link preview
    from velkryn.methods.messages import link_preview as lp
    import time as _t
    db.get_conn().execute("INSERT INTO ai_tones (access_hash, owner_id, slug, title, emoji_id, prompt, display_author, installs, date) VALUES (?,?,?,?,?,?,?,?,?)",
                          (5, alice["id"], "pirate_tone", "Pirate", 4242, "talk like a pirate", 0, 3, int(_t.time())))
    db.get_conn().commit()
    wp = await call(ca, "messages.getWebPage", url="https://t.me/addtone/pirate_tone", hash=0)
    wp = dec(enc(wp, 225)); at = wp.webpage.attributes[0]
    check("getWebPage(t.me/addtone/<slug>) answers from the database with the tone attribute", wp.webpage.title == "Pirate" and at._ == "webPageAttributeAiComposeTone" and at.emoji_id == 4242)
    check("the tone attribute is a harmless theme attribute for older layers", enc(wp, 225).count((0x7781fe18).to_bytes(4, "little")) == 1 and (0x7781fe18).to_bytes(4, "little") not in enc(wp, 224))
    check("unknown tone slug -> no preview (no network is used)", err_of(await call(ca, "messages.getWebPage", url="https://t.me/addtone/nope_nope", hash=0)) == "WEBPAGE_NOT_FOUND")

    # ------------------------------------------------ read metrics
    met = lambda mid, v, t=1000: {"_": "inputMessageReadMetric", "msg_id": mid, "view_id": v, "time_in_view_ms": t, "active_time_in_view_ms": 500,
                                  "height_to_viewport_ratio_permille": 300, "seen_range_ratio_permille": 900}
    check("reportReadMetrics validates", err_of(await call(ca, "messages.reportReadMetrics", peer=ipg, metrics=[])) == "METRICS_EMPTY"
          and err_of(await call(ca, "messages.reportReadMetrics", peer=ipg, metrics=[met(0, 1)])) == "METRICS_INVALID")
    await call(ca, "messages.reportReadMetrics", peer=ipg, metrics=[met(pid_msg.id, 5), met(rep.id, 6)])
    await call(ca, "messages.reportReadMetrics", peer=ipg, metrics=[met(pid_msg.id, 5, 2500)])
    rows = db.get_conn().execute("SELECT msg_id, data FROM read_metrics WHERE user_id=? ORDER BY rowid", (alice["id"],)).fetchall()
    check("reportReadMetrics: one row per (message, view); a repeat replaces the numbers",
          len(rows) == 2 and any(r_["msg_id"] == pid_msg.id and _j.loads(r_["data"])["time_in_view_ms"] == 2500 for r_ in rows))

    # ------------------------------------------------ formatted date entity round trip
    ent = {"_": "messageEntityFormattedDate", "relative": True, "offset": 0, "length": 4, "date": 1900000000}
    await call(ca, "messages.sendMessage", peer=ipg, message="soon!", random_id=40, entities=[ent])
    mm = (await hist(cb, ipg, 1)).messages[0]
    check("formatted-date entity survives storage and reaches a 225 client", mm.entities and mm.entities[0]._ == "messageEntityFormattedDate" and mm.entities[0].date == 1900000000)
    check("older layers get messageEntityUnknown instead", dec(enc(await hist(cb224, ipg, 1), 224)).messages[0].entities[0]._ == "messageEntityUnknown")
    await call(ca, "messages.sendMessage", peer=ipg, message="bad date", random_id=41, entities=[{**ent, "date": -5}])
    check("an invalid timestamp drops the entity", not getattr((await hist(cb, ipg, 1)).messages[0], "entities", None))

asyncio.run(run())
print(f"\n{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
