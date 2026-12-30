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
def _pub(ic):
    """Joining by id+access_hash alone is no longer allowed for private channels: make it public for the test."""
    cid = ic["channel_id"] if isinstance(ic, dict) else ic.channel_id
    db.get_conn().execute("UPDATE chats SET username = COALESCE(username, ?) WHERE id = ?", (f"pubtest{cid}", cid))
    db.get_conn().commit()

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_paid_dm_smoke_test.sqlite3"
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
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    for i, u in enumerate((alice, bob, carol), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))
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


    import velkryn.methods.payments.payments as pay
    import velkryn.methods.messages.paid_messages as pm
    import velkryn.methods.premium.premium as premium_mod
    import time as _t
    gps = lambda price: {"_": "globalPrivacySettings", "noncontact_peers_paid_stars": price} if price else {"_": "globalPrivacySettings"}
    send = lambda c, to, rid, paid=0, text="hi": call(c, "messages.sendMessage", peer=ip(to), message=text, random_id=rid, **({"allow_paid_stars": paid} if paid else {}))

    # price setting needs Premium
    check("non-premium can't set price", err_of(await call(ca, "account.setGlobalPrivacySettings", settings=gps(5))) == "PREMIUM_ACCOUNT_REQUIRED")
    db.get_conn().execute("INSERT OR REPLACE INTO premium_subs (user_id, until) VALUES (?,?)", (alice["id"], int(_t.time()) + 99999)); db.get_conn().commit()
    check("price out of range", err_of(await call(ca, "account.setGlobalPrivacySettings", settings=gps(10**7))) == "STARS_INVALID")
    r = await call(ca, "account.setGlobalPrivacySettings", settings=gps(5))
    check("price stored + returned", r.noncontact_peers_paid_stars == 5)
    r = await call(ca, "account.getGlobalPrivacySettings")
    check("price read back", r.noncontact_peers_paid_stars == 5)

    # visibility
    fu = await call(cb, "users.getFullUser", id=iuser(alice))
    check("userFull shows price to payer", fu.full_user.send_paid_messages_stars == 5)
    us = await call(cb, "users.getUsers", id=[iuser(alice)])
    check("user shows price flag", us[0].send_paid_messages_stars == 5 if isinstance(us, list) else us.data[0].send_paid_messages_stars == 5)

    # sending
    check("missing allow_paid_stars -> ALLOW_PAYMENT_REQUIRED_5", err_of(await send(cb, alice, 1)) == "ALLOW_PAYMENT_REQUIRED_5")
    check("too low -> ALLOW_PAYMENT_REQUIRED_5", err_of(await send(cb, alice, 1, paid=2)) == "ALLOW_PAYMENT_REQUIRED_5")
    check("no balance", err_of(await send(cb, alice, 1, paid=5)) == "BALANCE_TOO_LOW")
    pay.credit_stars(bob["id"], 100)
    r = await send(cb, alice, 1, paid=50)
    check("send ok", err_of(r) is None and r is not None)
    check("only the real price charged", pay.balance_of(bob["id"]) == 95)
    check("recipient got price minus commission", pay.balance_of(alice["id"]) == 5 * pm.COMMISSION // 1000)
    check("revenue = what bob paid", (await call(ca, "account.getPaidMessagesRevenue", user_id=iuser(bob))).stars_amount == 5)
    check("revenue of stranger is 0", (await call(ca, "account.getPaidMessagesRevenue", user_id=iuser(carol))).stars_amount == 0)
    await send(cb, alice, 2, paid=5, text="again")
    check("revenue accumulates", (await call(ca, "account.getPaidMessagesRevenue", user_id=iuser(bob))).stars_amount == 10)

    # replying makes the thread free, contacts and exceptions are exempt
    await send(ca, bob, 3, text="hello bob")
    check("recipient wrote first -> free", err_of(await send(cb, alice, 4)) is None and pay.balance_of(bob["id"]) == 90)
    pay.credit_stars(carol["id"], 20)
    await call(ca, "account.toggleNoPaidMessagesException", user_id=iuser(carol))
    fu = await call(cc, "users.getFullUser", id=iuser(alice))
    check("exception -> free for carol", not A(fu.full_user, "send_paid_messages_stars", None))
    check("exception send free", err_of(await send(cc, alice, 5)) is None and pay.balance_of(carol["id"]) == 20)

    # refund
    bal_a, bal_b = pay.balance_of(alice["id"]), pay.balance_of(bob["id"])
    check("refund ok", is_true(await call(ca, "account.toggleNoPaidMessagesException", user_id=iuser(bob), refund_charged=True)))
    check("sender got full stars back", pay.balance_of(bob["id"]) == bal_b + 10)
    check("recipient gave back received", pay.balance_of(alice["id"]) == bal_a - 10 * pm.COMMISSION // 1000)
    check("revenue 0 after refund", (await call(ca, "account.getPaidMessagesRevenue", user_id=iuser(bob))).stars_amount == 0)
    check("refund is idempotent", is_true(await call(ca, "account.toggleNoPaidMessagesException", user_id=iuser(bob), refund_charged=True)) and pay.balance_of(bob["id"]) == bal_b + 10)

    # paid_message_stars inside the message + refund service message
    hist = dict(offset_id=0, offset_date=0, add_offset=0, limit=50, max_id=0, min_id=0, hash=0)
    h = await call(cb, "messages.getHistory", peer=ip(alice), **hist)
    paid_msgs = [x for x in h.messages if A(x, "paid_message_stars", None)]
    check("paid_message_stars on sent messages (sender view)", len(paid_msgs) == 2 and all(x.paid_message_stars == 5 for x in paid_msgs))
    h = await call(ca, "messages.getHistory", peer=ip(bob), **hist)
    check("paid_message_stars visible to recipient too", len([x for x in h.messages if A(x, "paid_message_stars", None) == 5]) == 2)
    check("free message has no stars", all(not A(x, "paid_message_stars", None) for x in h.messages if A(x, "message", "") in ("hello bob", "") and not A(x, "action", None)))
    ref = [x for x in h.messages if getattr(A(x, "action", None), "_", "") == "messageActionPaidMessagesRefunded"]
    check("refund service message in the chat", len(ref) == 1 and ref[0].action.count == 2 and ref[0].action.stars == 10)

    # channel direct messages (monoforum)
    r = await call(ca, "channels.createChannel", title="News", about="", megagroup=False, broadcast=True)
    channel = db.get_chat(r.chats[0].id)
    ichan = lambda c: {"_": "inputChannel", "channel_id": c["id"], "access_hash": c["access_hash"]}
    ipch = lambda c: {"_": "inputPeerChannel", "channel_id": c["id"], "access_hash": c["access_hash"]}
    for c in (cb, cc):
        _pub(ichan(channel))
        await call(c, "channels.joinChannel", channel=ichan(channel))
    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(channel), broadcast_messages_allowed=True, send_paid_messages_stars=3)
    channel = db.get_chat(channel["id"]); mf = db.get_chat(channel["linked_monoforum_id"])
    svc = [x for x in (A(r, "updates", []) or []) if getattr(x, "_", "") == "updateNewChannelMessage"]
    check("price service message in channel", len(svc) == 1 and svc[0].message.action._ == "messageActionPaidMessagesPrice" and svc[0].message.action.stars == 3 and svc[0].message.action.broadcast_messages_allowed is True)
    r = await call(ca, "channels.updatePaidMessagesPrice", channel=ichan(channel), broadcast_messages_allowed=True, send_paid_messages_stars=3)
    check("no service message when nothing changed", not [x for x in (A(r, "updates", []) or []) if getattr(x, "_", "") == "updateNewChannelMessage"])
    mfp = {"_": "inputPeerChannel", "channel_id": mf["id"], "access_hash": mf["access_hash"]}
    sendm = lambda c, rid, paid=0, text="q": call(c, "messages.sendMessage", peer=mfp, message=text, random_id=rid, **({"allow_paid_stars": paid} if paid else {}))
    pay.credit_stars(carol["id"], 50)
    # the client takes the price from the companion's channel AND channelFull; without it it sends without allow_paid_stars
    ff = await call(cc, "channels.getFullChannel", channel=ichan(mf))
    check("mono: companion channelFull carries the price for a subscriber", ff.full_chat.send_paid_messages_stars == 3)
    cmp_ch = [x for x in ff.chats if x.id == mf["id"]]
    check("mono: companion channel carries the price for a subscriber", cmp_ch and cmp_ch[0].send_paid_messages_stars == 3)
    ffa = await call(ca, "channels.getFullChannel", channel=ichan(mf))
    check("mono: companion channelFull has no price for an admin", not A(ffa.full_chat, "send_paid_messages_stars", None))
    check("mono: payment required", err_of(await sendm(cc, 11)) == "ALLOW_PAYMENT_REQUIRED_3")
    r = await sendm(cc, 11, paid=3)
    check("mono: paid send ok", err_of(r) is None and pay.balance_of(carol["id"]) == 67)
    check("mono: channel account credited", pay.balance_of(-channel["id"]) == 3 * pm.COMMISSION // 1000)
    nrow = db.get_conn().execute("SELECT id FROM messages WHERE to_chat_id=? ORDER BY id DESC LIMIT 1", (mf["id"],)).fetchone()
    check("mono: paid_message_stars stored", pm.message_extras({"id": nrow[0]}, 1).get("paid_message_stars") == 3)
    rv = await call(ca, "account.getPaidMessagesRevenue", parent_peer=ipch(channel), user_id=iuser(carol))
    check("mono: revenue by parent_peer", rv.stars_amount == 3)
    check("mono: admin writes free", err_of(await call(ca, "messages.sendMessage", peer=mfp, message="re", random_id=12, reply_to={"_": "inputReplyToMonoForum", "monoforum_peer_id": ip(carol)})) is None)
    await call(ca, "account.toggleNoPaidMessagesException", parent_peer=ipch(channel), user_id=iuser(carol), require_payment=False)
    check("mono: exception -> free", err_of(await sendm(cc, 13)) is None and pay.balance_of(carol["id"]) == 67)
    check("mono: exception flag on dialog", pm.has_mono_exception(channel["id"], carol["id"]))
    await call(ca, "account.toggleNoPaidMessagesException", parent_peer=ipch(channel), user_id=iuser(carol), require_payment=True, refund_charged=True)
    check("mono: refund returns stars", pay.balance_of(carol["id"]) == 70)
    check("mono: revenue 0 after refund", (await call(ca, "account.getPaidMessagesRevenue", parent_peer=ipch(channel), user_id=iuser(carol))).stars_amount == 0)
    check("mono: payment required again", err_of(await sendm(cc, 14)) == "ALLOW_PAYMENT_REQUIRED_3")

    # disable
    await call(ca, "account.setGlobalPrivacySettings", settings=gps(0))
    check("price disabled", (await call(ca, "account.getGlobalPrivacySettings")).noncontact_peers_paid_stars in (None, 0))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
