"""End-to-end test of the gift / Stars economy (gifts.py).  DISABLE_HR=1 python3 tools/tests/test_gifts_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _receipts as R
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_gifts_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.db.auth_db as adb
import velkryn.methods.bots.bots as bots
import velkryn.methods.payments.payments as pay
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf

def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o
class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)
    async def propagate(self, *a, **k): return None
class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0

async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    for i, u in enumerate((alice, bob, carol), 1): db.bind_session(str(i), u["id"])
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))
    async def call(c, name, /, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)): TL.encode(res)
        return list(res.data) if getattr(res, "_", "") == "vector" else res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    ip = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    iu = lambda u: {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    import velkryn.methods.payments.gifts as gifts
    import velkryn.methods.premium.premium as prem
    bal = lambda u: pay.balance_of(u["id"])
    async def pay_inv(c, inv):
        f = await call(c, "payments.getPaymentForm", invoice=inv)
        if err_of(f): return f
        return await call(c, "payments.sendStarsForm", form_id=f.form_id, invoice=inv)

    shop = await call(ca, "payments.getStarGifts", hash=0)
    byt = {x.title: x for x in shop.gifts}
    check("shop: 15 gifts with stickers", len(shop.gifts) == 15 and all(x.sticker.mime_type == "application/x-tgsticker" for x in shop.gifts))
    heart, star = byt["Heart"], byt["Lucky Star"]
    check("shop: limited has supply", star.limited and star.availability_total == 5000 and star.upgrade_stars == 300 and star.upgrade_variants == 6)
    inv = lambda to, gid, **k: {"_": "inputInvoiceStarGift", "peer": ip(to), "gift_id": gid, **k}
    check("form: unknown gift", err_of(await call(ca, "payments.getPaymentForm", invoice=inv(bob, 1))) == "STARGIFT_INVALID")
    check("send: no stars", err_of(await pay_inv(ca, inv(bob, heart.id))) == "BALANCE_TOO_LOW")
    check("topup via store", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("stars_topup_2000", "G-%d" % __import__("time").time_ns())), purpose={"_": "inputStorePaymentStarsTopup", "stars": 2000, "currency": "USD", "amount": 3980})) is None and bal(alice) == 2000)
    r = await pay_inv(ca, inv(bob, heart.id, message={"_": "textWithEntities", "text": "hi", "entities": []}))
    check("send heart ok", getattr(r, "_", "") == "payments.paymentResult" and bal(alice) == 1985)
    msgs = [u.message for u in r.updates.updates if u._ == "updateNewMessage"]
    check("chat message: messageActionStarGift", msgs and msgs[0].action._ == "messageActionStarGift" and msgs[0].action.message.text == "hi" and msgs[0].action.convert_stars == 12)
    mid = msgs[0].id
    sg = lambda m: {"_": "inputSavedStarGiftUser", "msg_id": m}
    lst = await call(cb, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=10)
    check("recipient sees gift", lst.count == 1 and lst.gifts[0].msg_id == mid and lst.gifts[0].from_id.user_id == alice["id"])
    check("send: self/other cannot convert", err_of(await call(cc, "payments.convertStarGift", stargift=sg(mid))) == "STARGIFT_NOT_FOUND")
    check("convert", await call(cb, "payments.convertStarGift", stargift=sg(mid)) is not None and bal(bob) == 12)
    check("gift gone after convert", (await call(cb, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=10)).count == 0)
    st = await call(cb, "payments.getStarsTransactions", peer={"_": "inputPeerSelf"}, offset="", limit=10)
    check("ledger: conversion row has gift", st.history[0].gift and st.history[0].stargift.id == heart.id and st.history[0].amount.amount == 12)
    # limited gift: supply, premium-only, hidden name, prepaid upgrade
    check("limited: price incl. upgrade", (await call(ca, "payments.getPaymentForm", invoice=inv(bob, star.id, include_upgrade=True))).invoice.prices[1].amount == 300)
    r = await pay_inv(ca, inv(bob, star.id, include_upgrade=True, hide_name=True))
    check("send limited + upgrade", getattr(r, "_", "") == "payments.paymentResult" and bal(alice) == 1985 - 550)
    check("supply dropped", (await call(ca, "payments.getStarGifts", hash=0)).gifts[11].availability_remains == 4999)
    vis = await call(cc, "payments.getSavedStarGifts", peer=ip(bob), offset="", limit=10)
    check("visitor: hidden sender", vis.count == 1 and getattr(vis.gifts[0], "from_id", None) is None)
    check("owner: sender visible", getattr(await call(cb, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=10), "gifts")[0].from_id.user_id == alice["id"])
    prev = await call(cb, "payments.getStarGiftUpgradePreview", gift_id=star.id)
    check("upgrade preview", len(prev.sample_attributes) == 9 and prev.prices[0].upgrade_stars == 300)
    b0 = bal(bob)
    # send + include_upgrade unpacks the prepaid gift right away (do_send -> do_upgrade): the same updates carry the unique-gift message
    um = [u.message for u in r.updates.updates if u._ == "updateNewMessage" and u.message.action._ == "messageActionStarGiftUnique"][0]
    ug = um.action.gift
    check("auto-upgrade after send: unique gift (prepaid, no charge)", um.action._ == "messageActionStarGiftUnique" and um.action.upgrade and ug._ == "starGiftUnique" and ug.num == 1 and bal(bob) == b0)
    check("unique: model/pattern/backdrop", sorted(a._ for a in ug.attributes) == ["starGiftAttributeBackdrop", "starGiftAttributeModel", "starGiftAttributePattern"] and ug.slug == "LuckyStar-1")
    check("upgrade twice refused", err_of(await call(cb, "payments.upgradeStarGift", stargift=sg(um.id))) == "STARGIFT_UPGRADE_UNAVAILABLE")
    check("getUniqueStarGift", (await call(cc, "payments.getUniqueStarGift", slug="LuckyStar-1")).gift.owner_id.user_id == bob["id"])
    # unpaid upgrade by owner via invoice
    await pay_inv(ca, inv(bob, star.id))
    m3 = [i for i in db.get_conn().execute("SELECT msg_id FROM saved_gifts WHERE owner_id=? AND is_unique=0", (bob["id"],))][0][0]
    check("upgrade invoice: balance low", err_of(await pay_inv(cb, {"_": "inputInvoiceStarGiftUpgrade", "stargift": sg(m3)})) == "BALANCE_TOO_LOW")
    pay.credit_stars(bob["id"], 1000)
    b0 = bal(bob)
    r = await pay_inv(cb, {"_": "inputInvoiceStarGiftUpgrade", "stargift": sg(m3), "keep_original_details": False})
    check("upgrade invoice charges 300", getattr(r, "_", "") == "payments.paymentResult" and bal(bob) == b0 - 300)
    # the SENDER upgrades a gift he gave to somebody else (pays the upgrade, the recipient keeps the unique gift)
    pay.credit_stars(alice["id"], 1000)
    r = await pay_inv(ca, inv(bob, star.id))
    m4 = [u.message for u in r.updates.updates if u._ == "updateNewMessage"][0].id
    check("sender-upgrade: third party refused", err_of(await call(cc, "payments.upgradeStarGift", stargift=sg(m4))) == "SAVED_ID_INVALID")
    a0 = bal(alice); b1 = bal(bob)
    r = await call(ca, "payments.upgradeStarGift", keep_original_details=True, stargift=sg(m4))
    um4 = [u.message for u in r.updates if u._ == "updateNewMessage"][0]
    check("sender-upgrade: sender pays 300, recipient pays nothing", um4.action._ == "messageActionStarGiftUnique"
          and bal(alice) == a0 - 300 and bal(bob) == b1)
    own = db.get_conn().execute("SELECT owner_id, is_unique FROM saved_gifts WHERE msg_id=?", (um4.id,)).fetchone()
    check("sender-upgrade: gift is unique and still owned by the recipient", own and own["is_unique"] == 1 and own["owner_id"] == bob["id"])
    check("sender-upgrade: twice refused", err_of(await call(ca, "payments.upgradeStarGift", stargift=sg(um4.id))) == "SAVED_ID_INVALID")
    # transfer
    check("transfer: not owner", err_of(await call(cc, "payments.transferStarGift", stargift=sg(um.id), to_id=ip(carol))) == "SAVED_ID_INVALID")
    b0 = bal(bob)
    t = await call(cb, "payments.transferStarGift", stargift=sg(um.id), to_id=ip(carol))
    check("transfer: fee + owner changed", bal(bob) == b0 - gifts.TRANSFER_STARS and (await call(cc, "payments.getUniqueStarGift", slug="LuckyStar-1")).gift.owner_id.user_id == carol["id"])
    tm = [u.message for u in t.updates if u._ == "updateNewMessage"][0]
    check("transfer message", tm.action._ == "messageActionStarGiftUnique" and tm.action.transferred)
    # resale
    check("price too low", err_of(await call(cc, "payments.updateStarGiftPrice", stargift={"_": "inputSavedStarGiftSlug", "slug": "LuckyStar-1"}, resell_amount={"_": "starsAmount", "amount": 10, "nanos": 0})) == "STARGIFT_RESELL_AMOUNT_INVALID")
    await call(cc, "payments.updateStarGiftPrice", stargift={"_": "inputSavedStarGiftSlug", "slug": "LuckyStar-1"}, resell_amount={"_": "starsAmount", "amount": 400, "nanos": 0})
    rs = await call(ca, "payments.getResaleStarGifts", gift_id=star.id, offset="", limit=10)
    check("resale list + counters", rs.count == 1 and rs.gifts[0].resell_amount[0].amount == 400 and len(rs.counters) == 3)
    check("buy own", err_of(await pay_inv(cc, {"_": "inputInvoiceStarGiftResale", "slug": "LuckyStar-1", "to_id": ip(carol)})) == "USER_ID_INVALID")
    a0, c0 = bal(alice), bal(carol)
    r = await pay_inv(ca, {"_": "inputInvoiceStarGiftResale", "slug": "LuckyStar-1", "to_id": ip(alice)})
    check("resale: buyer pays, seller gets 80%", getattr(r, "_", "") == "payments.paymentResult" and bal(alice) == a0 - 400 and bal(carol) == c0 + 320)
    check("resale: ownership + delisted", (await call(ca, "payments.getUniqueStarGift", slug="LuckyStar-1")).gift.owner_id.user_id == alice["id"] and (await call(ca, "payments.getResaleStarGifts", gift_id=star.id, offset="", limit=10)).count == 0)
    vi = await call(ca, "payments.getUniqueStarGiftValueInfo", slug="LuckyStar-1")
    check("value info from sales", vi.last_sale_price == 400)
    # premium for a friend, stars gift, sold out, premium-only
    check("premium gift: months invalid", err_of(await call(ca, "payments.getPaymentForm", invoice={"_": "inputInvoicePremiumGiftStars", "user_id": iu(bob), "months": 5})) == "MONTHS_INVALID")
    pay.credit_stars(alice["id"], 1000); a0 = bal(alice)
    r = await pay_inv(ca, {"_": "inputInvoicePremiumGiftStars", "user_id": iu(bob), "months": 3})
    check("premium for stars", getattr(r, "_", "") == "payments.paymentResult" and prem.is_premium(bob["id"]) and bal(alice) == a0 - 1000)
    r = await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("stars_gift_100", "G-%d" % __import__("time").time_ns())), purpose={"_": "inputStorePaymentStarsGift", "user_id": iu(carol), "stars": 100, "currency": "USD", "amount": 199})
    check("stars gift to friend", err_of(r) is None and bal(carol) == c0 + 320 + 100)
    pid = gifts.add_gift("VIP", 10, supply=1, require_premium=True)
    check("premium-only refused", err_of(await call(cc, "payments.getPaymentForm", invoice=inv(bob, pid))) == "PREMIUM_ACCOUNT_REQUIRED")
    check("check can send: fail reason", (await call(cc, "payments.checkCanSendGift", gift_id=pid))._ == "payments.checkCanSendGiftResultFail")
    check("premium-only ok for premium", getattr(await pay_inv(cb, inv(carol, pid)), "_", "") == "payments.paymentResult")
    check("sold out", err_of(await call(ca, "payments.getPaymentForm", invoice=inv(bob, pid))) == "STARGIFT_USAGE_LIMITED")
    gifts.restock_gift(pid, 5)
    check("restock", (await call(ca, "payments.checkCanSendGift", gift_id=pid))._ == "payments.checkCanSendGiftResultFail")  # still premium-only
    pay.credit_stars(carol["id"], 2000)
    opt = {"_": "premiumGiftCodeOption", "users": 1, "months": 6, "currency": "USD", "amount": 2500}
    pinv = {"_": "inputInvoicePremiumGiftCode", "purpose": {"_": "inputStorePaymentPremiumGiftCode", "users": [iu(alice)], "currency": "USD", "amount": 2500}, "option": opt}
    c0 = bal(carol)
    _pr = await pay_inv(cc, pinv)
    check("premium gift sheet (gift code invoice) paid in Stars", getattr(_pr, "_", "") == "payments.paymentResult" and bal(carol) == c0 - 1500 and prem.is_premium(alice["id"]))
    cfg = {o.key: o.value for o in (await call(ca, "help.getAppConfig", hash=0)).config.value}
    check("app config: gifts enabled", cfg["stars_gifts_enabled"].value is True and cfg["stargifts_blocked"].value is False)
    check("app config: Passkeys are shown in Privacy settings (settings_display_passkeys=true, max 5)",
          cfg["settings_display_passkeys"].value is True and cfg["passkeys_account_passkeys_max"].value == 5)
    check("userFull count", pay.shown_gifts_count(carol["id"]) >= 1)
    ok_n = sum(ok); print(f"\n{ok_n}/{len(ok)} checks passed")
    sys.exit(0 if ok_n == len(ok) else 1)

asyncio.run(run())
