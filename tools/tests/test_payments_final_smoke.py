"""Smoke test for payments_final.py (23 payments.* methods: forms, gift codes, gift ops).  DISABLE_HR=1 python3 tools/tests/test_payments_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent)); import _receipts as R
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_payments_final_smoke_test.sqlite3"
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
    bot, _ = adb.create_bot("Shop", "shop_bot", owner_id=alice["id"])
    bot2, _ = adb.create_bot("Other", "other_bot")
    for i, u in enumerate((alice, bob, bot, bot2), 1): db.bind_session(str(i), u["id"])
    ca, cb, cbot, cbot2 = (FakeClient(pilt, i) for i in range(1, 5))
    async def call(c, name, /, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)): TL.encode(res)
        return list(res.data) if getattr(res, "_", "") == "vector" else res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    def T(r): return r is True or getattr(r, "_", "") == "boolTrue"
    iu = lambda u: {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    import velkryn.methods.payments.payments_ext as px, velkryn.methods.payments.payments_final as pf
    ip = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    pay.credit_stars(bob["id"], 500)
    def media(stars, cur="XTR", payload=b"p1", title="Pizza"):
        return {"_": "inputMediaInvoice", "title": title, "description": "d", "payload": payload, "provider_data": {"_": "dataJSON", "data": "{}"},
                "invoice": {"_": "invoice", "currency": cur, "prices": [{"_": "labeledPrice", "label": "x", "amount": stars}]}}
    check("export: user not bot", err_of(await call(ca, "payments.exportInvoice", invoice_media=media(10))) == "USER_BOT_REQUIRED")
    check("export: currency", err_of(await call(cbot, "payments.exportInvoice", invoice_media=media(10, "USD"))) == "CURRENCY_INVALID")
    check("export: amount", err_of(await call(cbot, "payments.exportInvoice", invoice_media=media(0))) == "AMOUNT_INVALID")
    r = await call(cbot, "payments.exportInvoice", invoice_media=media(120))
    check("export ok", getattr(r, "url", "").startswith("https://t.me/$"))
    slug = r.url.rsplit("$", 1)[1]
    inv = {"_": "inputInvoiceSlug", "slug": slug}
    check("form: bad slug", err_of(await call(cb, "payments.getPaymentForm", invoice={"_": "inputInvoiceSlug", "slug": "zz"})) == "INVOICE_SLUG_INVALID")
    check("validate ok", getattr(await call(cb, "payments.validateRequestedInfo", invoice=inv, info={"_": "paymentRequestedInfo"}), "_", "") == "payments.validatedRequestedInfo")
    f = await call(cb, "payments.getPaymentForm", invoice=inv)
    check("form stars", getattr(f, "_", "") == "payments.paymentFormStars" and f.bot_id == bot["id"])
    check("pay: wrong form", err_of(await call(cb, "payments.sendStarsForm", form_id=1, invoice=inv)) == "FORM_ID_INVALID")
    big = (await call(cbot, "payments.exportInvoice", invoice_media=media(99999))).url.rsplit("$", 1)[1]
    binv = {"_": "inputInvoiceSlug", "slug": big}
    bf = await call(cb, "payments.getPaymentForm", invoice=binv)
    check("pay: too low", err_of(await call(cb, "payments.sendStarsForm", form_id=bf.form_id, invoice=binv)) == "BALANCE_TOO_LOW")
    f = await call(cb, "payments.getPaymentForm", invoice=inv)
    check("pay: card creds rejected", err_of(await call(cb, "payments.sendPaymentForm", form_id=f.form_id, invoice=inv, credentials={"_": "inputPaymentCredentialsApplePay", "payment_data": {"_": "dataJSON", "data": "{}"}})) == "PAYMENT_PROVIDER_INVALID")
    b0, k0 = pay.balance_of(bob["id"]), pay.balance_of(bot["id"])
    r = await call(cb, "payments.sendStarsForm", form_id=f.form_id, invoice=inv)
    check("pay ok", getattr(r, "_", "") == "payments.paymentResult")
    check("balances moved", pay.balance_of(bob["id"]) == b0 - 120 and pay.balance_of(bot["id"]) == k0 + 120)
    check("pay twice", err_of(await call(cb, "payments.sendStarsForm", form_id=f.form_id, invoice=inv)) == "FORM_ALREADY_PAID")
    check("receipt: no msg", err_of(await call(cb, "payments.getPaymentReceipt", peer=ip(bot), msg_id=1)) == "MESSAGE_ID_INVALID")
    # gift codes
    import velkryn.methods.premium.premium as prem
    sub = {"_": "inputStorePaymentPremiumSubscription"}
    check("premium: initially off", not prem.is_premium(bob["id"]))
    check("premium: empty receipt", err_of(await call(cb, "payments.assignAppStoreTransaction", receipt=b"", purpose=sub)) == "RECEIPT_EMPTY")
    r = await call(cb, "payments.assignAppStoreTransaction", receipt=R.app(("telegram.premium.monthly", "F-1")), purpose=sub)
    check("premium: subscribe -> updates", getattr(r, "_", "") == "updates" and any(getattr(u, "premium", False) for u in r.users if u.id == bob["id"]))
    check("premium: on (1 month)", prem.is_premium(bob["id"]) and 29 * 86400 < prem.until_of(bob["id"]) - __import__("time").time() <= 31 * 86400)
    u0 = prem.until_of(bob["id"])
    await call(cb, "payments.assignPlayMarketTransaction", receipt=R.play("telegram.premium.annual"), purpose=sub)
    check("premium: extends by 12 months", prem.until_of(bob["id"]) - u0 == 365 * 86400)
    promo = await call(cb, "help.getPremiumPromo")
    check("promo: options + current", [o.months for o in promo.period_options] == [1, 6, 12] and "active" in promo.status_text)
    check("promo: not premium", "Subscribe" in (await call(ca, "help.getPremiumPromo")).status_text)
    r = await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("telegram.premium.monthly", "F-3")), purpose={"_": "inputStorePaymentGiftPremium", "user_id": iu(bob), "currency": "USD", "amount": 499})
    check("premium: gift to bob extends", prem.until_of(bob["id"]) - u0 > 365 * 86400 and prem.is_premium(alice["id"]) is False)
    # ---- paid features switch on with the subscription (bob is premium here, carol is not)
    carol = db.create_user(phone="+10000000009", first_name="Carol", last_name="")
    db.bind_session("9", carol["id"]); cc = FakeClient(pilt, 9)
    def cfg(r): return {o.key: o.value.value for o in r.config.value}
    ca_, cb_ = cfg(await call(cc, "help.getAppConfig", hash=0)), cfg(await call(cb, "help.getAppConfig", hash=0))
    check("app config: premium flag", ca_["premium"] is False and cb_["premium"] is True)
    check("app config: limits", ca_["dialogs_pinned_limit_default"] == 5 and ca_["dialogs_pinned_limit_premium"] == 10 and cb_["dialog_filters_limit_premium"] == 20)
    check("config: caption max 1024 -> 2048", (await call(cc, "help.getConfig")).caption_length_max == 1024 and (await call(cb, "help.getConfig")).caption_length_max == 2048)
    check("about: free 70", err_of(await call(cc, "account.updateProfile", flags=4, about="x" * 71)) == "ABOUT_TOO_LONG")
    check("about: premium 140", err_of(await call(cb, "account.updateProfile", flags=4, about="x" * 140)) is None)
    check("about: premium > 140", err_of(await call(cb, "account.updateProfile", flags=4, about="x" * 141)) == "ABOUT_TOO_LONG")
    others = [db.create_user(phone=f"+1000000010{i}", first_name=f"U{i}", last_name="") for i in range(10)]
    async def pin_all(c):
        res = []
        for u in others:
            res.append(err_of(await call(c, "messages.toggleDialogPin", pinned=True, peer={"_": "inputDialogPeer", "peer": ip(u)})))
        return res
    rc, rb = await pin_all(cc), await pin_all(cb)
    check("pins: free stops at 5", rc[:5] == [None] * 5 and rc[5] == "PINNED_DIALOGS_TOO_MUCH")
    check("pins: premium stops at 10", rb == [None] * 10)
    check("emoji status: free refused", err_of(await call(cc, "account.updateEmojiStatus", emoji_status={"_": "emojiStatus", "document_id": 1})) == "PREMIUM_ACCOUNT_REQUIRED")
    check("emoji status: premium ok", err_of(await call(cb, "account.updateEmojiStatus", emoji_status={"_": "emojiStatus", "document_id": 1})) is None)
    check("profile color: free refused", err_of(await call(cc, "account.updateColor", for_profile=True, color={"_": "peerColor", "color": 8})) == "PREMIUM_ACCOUNT_REQUIRED")
    check("upload: free max 4000 parts", err_of(await call(cc, "upload.saveBigFilePart", file_id=1, file_part=0, file_total_parts=4001, bytes=b"x")) == "FILE_PARTS_INVALID")
    _r = await call(cb, "upload.saveBigFilePart", file_id=2, file_part=0, file_total_parts=8000, bytes=b"x" * 524288); check("upload: premium 8000 parts", err_of(_r) is None)
    prem.revoke(bob["id"])
    check("premium: revoked", not prem.is_premium(bob["id"]))
    check("premium: limits drop back", (await call(cb, "help.getConfig")).caption_length_max == 1024)
    check("gc: invalid", err_of(await call(cb, "payments.checkGiftCode", slug="nope")) == "GIFT_SLUG_INVALID")
    code = pf.create_gift_code(30, from_id=alice["id"])
    c = await call(cb, "payments.checkGiftCode", slug=code)
    check("gc: check", c.days == 30 and getattr(c, "to_id", None) is None)
    check("gc: apply", getattr(await call(cb, "payments.applyGiftCode", slug=code), "_", "") in ("updates", "updatesCombined", "updateShort", "updatesTooLong"))
    check("gc: premium granted", prem.is_premium(bob["id"]))
    check("gc: used", (await call(ca, "payments.checkGiftCode", slug=code)).to_id == bob["id"])
    check("gc: apply twice", err_of(await call(ca, "payments.applyGiftCode", slug=code)) == "GIFT_SLUG_EXPIRED")
    check("giveaway info", err_of(await call(cb, "payments.getGiveawayInfo", peer=ip(alice), msg_id=1)) == "MESSAGE_ID_INVALID")
    check("giveaway launch", err_of(await call(cb, "payments.launchPrepaidGiveaway", peer=ip(alice), giveaway_id=1, purpose={"_": "inputStorePaymentStarsTopup", "stars": 1, "currency": "USD", "amount": 1})) == "BOOST_PEER_INVALID")
    # gifts
    plain = {"_": "starGift", "id": 11, "sticker": {"_": "documentEmpty", "id": 0}, "stars": 50, "convert_stars": 30}
    uniq = {"_": "starGiftUnique", "id": 1, "gift_id": 99, "title": "T", "slug": "T-1", "num": 1, "attributes": [], "availability_issued": 1, "availability_total": 10}
    try:
        rp = px.grant_saved_gift(alice["id"], plain, from_id=bob["id"], upgrade_stars=100)
        ru = px.grant_saved_gift(alice["id"], uniq, from_id=bob["id"])
    except Exception as ex:
        print("grant fail", ex); raise
    sg = lambda r: {"_": "inputSavedStarGiftUser", "msg_id": r}
    check("transfer: not mine", err_of(await call(cb, "payments.transferStarGift", stargift=sg(ru), to_id=ip(alice))) == "SAVED_ID_INVALID")
    check("transfer: not unique", err_of(await call(ca, "payments.transferStarGift", stargift=sg(rp), to_id=ip(bob))) == "STARGIFT_NOT_UNIQUE")
    check("price: not unique", err_of(await call(ca, "payments.updateStarGiftPrice", stargift=sg(rp), resell_amount={"_": "starsAmount", "amount": 500, "nanos": 0})) == "STARGIFT_NOT_UNIQUE")
    check("price: too low", err_of(await call(ca, "payments.updateStarGiftPrice", stargift=sg(ru), resell_amount={"_": "starsAmount", "amount": 5, "nanos": 0})) == "STARGIFT_RESELL_AMOUNT_INVALID")
    await call(ca, "payments.updateStarGiftPrice", stargift=sg(ru), resell_amount={"_": "starsAmount", "amount": 500, "nanos": 0})
    check("price set", px._q("SELECT resell_stars FROM saved_gifts WHERE id=?", (ru,)).fetchone()[0] == 500)
    vi = await call(ca, "payments.getUniqueStarGiftValueInfo", slug="T-1")
    check("value info", vi.floor_price == 500 and vi.listed_count == 1)
    check("value info: bad slug", err_of(await call(ca, "payments.getUniqueStarGiftValueInfo", slug="x")) == "STARGIFT_SLUG_INVALID")
    check("upgrade unavailable", err_of(await call(ca, "payments.upgradeStarGift", stargift=sg(rp))) == "STARGIFT_UPGRADE_UNAVAILABLE")
    check("craft unique-only", err_of(await call(ca, "payments.craftStarGift", stargift=[sg(rp), sg(ru)])) == "STARGIFT_NOT_UNIQUE")
    check("craft needs 1-4 gifts", err_of(await call(ca, "payments.craftStarGift", stargift=[])) == "STARGIFT_CRAFT_INVALID")
    check("craft list", (await call(ca, "payments.getCraftStarGifts", gift_id=1, offset="", limit=10)).count == 0)
    check("preview invalid", err_of(await call(ca, "payments.getStarGiftUpgradePreview", gift_id=1)) == "STARGIFT_INVALID")
    check("attrs invalid", err_of(await call(ca, "payments.getStarGiftUpgradeAttributes", gift_id=1)) == "STARGIFT_INVALID")
    check("withdraw: not unique", err_of(await call(ca, "payments.getStarGiftWithdrawalUrl", stargift=sg(rp), password={"_": "inputCheckPasswordEmpty"})) == "STARGIFT_NOT_UNIQUE")
    check("withdraw unavailable", err_of(await call(ca, "payments.getStarGiftWithdrawalUrl", stargift=sg(ru), password={"_": "inputCheckPasswordEmpty"})) == "STARGIFT_WITHDRAWAL_UNAVAILABLE")
    check("offer: bad slug", err_of(await call(cb, "payments.sendStarGiftOffer", peer=ip(alice), slug="x", price={"_": "starsAmount", "amount": 10, "nanos": 0}, duration=60, random_id=1)) == "STARGIFT_SLUG_INVALID")
    offer_r = await call(cb, "payments.sendStarGiftOffer", peer=ip(alice), slug="T-1", price={"_": "starsAmount", "amount": 10, "nanos": 0}, duration=60, random_id=1)
    check("offer sent (owner gets a service message)", getattr(offer_r, "_", "") == "updates" and any(u._ == "updateNewMessage" for u in offer_r.updates))
    check("offer resolve unknown message", err_of(await call(ca, "payments.resolveStarGiftOffer", offer_msg_id=4242)) == "MESSAGE_ID_INVALID")
    res_r = await call(ca, "payments.resolveStarGiftOffer", offer_msg_id=1)
    check("offer resolve (accept) transfers the gift", getattr(res_r, "_", "") == "updates" and any(
        getattr(getattr(getattr(u, "message", None), "action", None), "_", "") == "messageActionStarGiftUnique" for u in res_r.updates))
    check("offer resolve twice", err_of(await call(ca, "payments.resolveStarGiftOffer", offer_msg_id=1)) == "STARGIFT_OFFER_ALREADY_RESOLVED")
    check("auction state", err_of(await call(ca, "payments.getStarGiftAuctionState", auction={"_": "inputStarGiftAuctionSlug", "slug": "a"}, version=0)) == "STARGIFT_AUCTION_INVALID")
    check("auction acquired", (await call(ca, "payments.getStarGiftAuctionAcquiredGifts", gift_id=1)).gifts == [])
    await call(ca, "payments.transferStarGift", stargift=sg(ru), to_id=ip(bob))
    check("transferred", px._q("SELECT owner_id FROM saved_gifts WHERE id=?", (ru,)).fetchone()[0] == bob["id"])
    anon = FakeClient(pilt, "nobody")
    c401 = [getattr(await call(anon, n, **f), "error_code", 0) for n, f in (("payments.checkGiftCode", {"slug": "a"}), ("payments.getCraftStarGifts", {"gift_id": 1, "offset": "", "limit": 1}), ("payments.exportInvoice", {"invoice_media": media(1)}))]
    check("unauthenticated 401", c401 == [401] * 3)
    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok): sys.exit(1)
asyncio.run(run())
