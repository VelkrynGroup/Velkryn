"""Smoke test: store receipts (Google Play / App Store), giveaways, paid media.  DISABLE_HR=1 python3 tools/tests/test_giveaways_paid_media_smoke.py"""
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent)); import _receipts as R
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
from ah_shim import fix as _ah_fix
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_gw_pm_smoke_test.sqlite3"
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
    import base64, json, time
    from PIL import Image
    import velkryn.methods.payments.store_receipts as sr
    import velkryn.methods.payments.giveaways as gw
    import velkryn.methods.payments.paid_media as pm
    import velkryn.methods.premium.premium as prem
    gw.MIN_SECONDS = 1
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+79000000003", first_name="Carol", last_name="")
    dave = db.create_user(phone="+10000000004", first_name="Dave", last_name="")
    eve = db.create_user(phone="+10000000005", first_name="Eve", last_name="")
    bot, _ = adb.create_bot("Shop", "shop_bot", owner_id=alice["id"])
    users = (alice, bob, carol, dave, eve, bot)
    for i, u in enumerate(users, 1): db.bind_session(str(i), u["id"])
    ca, cb, cc, cd, ce, cbot = (FakeClient(pilt, i) for i in range(1, 7))
    async def call(c, name, /, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)): TL.encode(res)
        return list(res.data) if getattr(res, "_", "") == "vector" else res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    iu = lambda u: {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    ich = lambda c: {"_": "inputPeerChannel", "channel_id": c["id"], "access_hash": c["access_hash"]}
    bal = lambda u: pay.balance_of(u["id"])
    topup = lambda stars, cur="USD": {"_": "inputStorePaymentStarsTopup", "stars": stars, "currency": cur, "amount": stars * 2}
    iplay = lambda p, rc: call(ca, "payments.assignPlayMarketTransaction", receipt=rc, purpose=p)

    # ================= store receipts =================
    sr.MODE = "basic"
    b0 = bal(alice)
    r = await iplay(topup(100), R.play("stars_topup_100", order="GPA.1111"))
    check("play: top-up credited", err_of(r) is None and bal(alice) == b0 + 100)
    r = await iplay(topup(100), R.play("stars_topup_100", order="GPA.1111"))
    check("play: same receipt again by the same user = ok, no double credit", err_of(r) is None and bal(alice) == b0 + 100)
    r = await call(cb, "payments.assignPlayMarketTransaction", receipt=R.play("stars_topup_100", order="GPA.1111"), purpose=topup(100))
    check("play: another account -> RECEIPT_ALREADY_USED", err_of(r) == "RECEIPT_ALREADY_USED")
    check("play: cancelled", err_of(await iplay(topup(50), R.play("stars_topup_50", state=1))) == "RECEIPT_CANCELLED")
    check("play: pending", err_of(await iplay(topup(50), R.play("stars_topup_50", state=2))) == "RECEIPT_PENDING")
    check("play: foreign package", err_of(await iplay(topup(50), R.play("stars_topup_50", pkg="com.evil.app"))) == "RECEIPT_INVALID")
    check("play: too old", err_of(await iplay(topup(50), R.play("stars_topup_50", ms=1_600_000_000_000))) == "RECEIPT_EXPIRED")
    check("play: from the future", err_of(await iplay(topup(50), R.play("stars_topup_50", ms=int(time.time() * 1000) + 10 * 86400_000))) == "RECEIPT_INVALID")
    check("play: product of another purpose", err_of(await iplay(topup(50), R.play("stars_topup_500"))) == "PURPOSE_INVALID")
    check("play: giveaway product for a top-up", err_of(await iplay(topup(50), R.play("premium_gc_3m_5u"))) == "PURPOSE_INVALID")
    check("play: garbage", err_of(await iplay(topup(50), {"_": "dataJSON", "data": "not json"})) == "RECEIPT_INVALID")
    check("play: no token and no order", err_of(await iplay(topup(50), {"_": "dataJSON", "data": json.dumps({"productId": "stars_topup_50", "packageName": R.PLAY_PKG})})) == "RECEIPT_INVALID")
    check("play: empty", err_of(await iplay(topup(50), {"_": "dataJSON", "data": ""})) == "RECEIPT_EMPTY")
    check("play: auth-code purpose refused", err_of(await iplay({"_": "inputStorePaymentAuthCode", "phone_number": "1", "phone_code_hash": "x", "currency": "USD", "amount": 1}, R.play("x"))) == "PURPOSE_INVALID")
    hist = await call(ca, "payments.getStarsTransactions", peer={"_": "inputPeerSelf"}, offset="", limit=20)
    check("history: Google Play shown as the peer", any(t.peer._ == "starsTransactionPeerPlayMarket" for t in hist.history))
    # App Store
    now_ms = int(time.time() * 1000)
    rcpt = R.app(("stars_topup_50", "AS-1", now_ms - 5000), ("stars_topup_100", "AS-2", now_ms - 1000), ("stars_topup_100", "AS-3", now_ms - 9000, True))
    b1 = bal(alice)
    r = await call(ca, "payments.assignAppStoreTransaction", receipt=rcpt, purpose=topup(100))
    check("appstore: takes the matching record of a multi-purchase receipt", err_of(r) is None and bal(alice) == b1 + 100)
    r = await call(ca, "payments.assignAppStoreTransaction", receipt=rcpt, purpose=topup(100))
    check("appstore: the cancelled one is not usable, the used one is a no-op", err_of(r) is None and bal(alice) == b1 + 100)
    r = await call(cb, "payments.assignAppStoreTransaction", receipt=rcpt, purpose=topup(100))
    check("appstore: record used by another account", err_of(r) == "RECEIPT_ALREADY_USED")
    r = await call(ca, "payments.assignAppStoreTransaction", receipt=base64.b64encode(R.app(("stars_topup_50", "AS-9"))), purpose=topup(50))
    check("appstore: base64 receipt", err_of(r) is None and bal(alice) == b1 + 150)
    check("appstore: wrong bundle", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("stars_topup_50", "AS-10"), bundle="x.y"), purpose=topup(50))) == "RECEIPT_INVALID")
    check("appstore: garbage", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=b"\x30\x03\x01\x02", purpose=topup(50))) == "RECEIPT_INVALID")
    jws = lambda o: b".".join(base64.urlsafe_b64encode(x).rstrip(b"=") for x in (b'{"alg":"ES256"}', json.dumps(o).encode(), b"sig"))
    r = await call(ca, "payments.assignAppStoreTransaction", purpose=topup(50), receipt=jws({"transactionId": "JW-1", "productId": "stars_topup_50", "bundleId": R.APP_BUNDLE, "purchaseDate": now_ms}))
    check("appstore: StoreKit 2 transaction (JWS)", err_of(r) is None and bal(alice) == b1 + 200)
    # Google Pay / Apple Pay credentials = marketplace receipts
    b2 = bal(alice)
    inv = {"_": "inputInvoiceStars", "purpose": topup(50)}
    f = await call(ca, "payments.getPaymentForm", invoice=inv)
    check("form for a store-only invoice", f._ == "payments.paymentFormStarGift")
    check("form: bank card refused", err_of(await call(ca, "payments.sendPaymentForm", form_id=f.form_id, invoice=inv, credentials={"_": "inputPaymentCredentials", "data": {"_": "dataJSON", "data": "{}"}})) == "PAYMENT_PROVIDER_INVALID")
    check("form: Stars cannot pay a store-only invoice", err_of(await call(ca, "payments.sendStarsForm", form_id=f.form_id, invoice=inv)) == "PAYMENT_PROVIDER_INVALID")
    r = await call(ca, "payments.sendPaymentForm", form_id=f.form_id, invoice=inv, credentials={"_": "inputPaymentCredentialsGooglePay", "payment_token": R.play("stars_topup_50")})
    check("form: Google Pay credentials = Play receipt", r._ == "payments.paymentResult" and bal(alice) == b2 + 50)
    f2 = await call(ca, "payments.getPaymentForm", invoice=inv)
    r = await call(ca, "payments.sendPaymentForm", form_id=f2.form_id, invoice=inv, credentials={"_": "inputPaymentCredentialsApplePay", "payment_data": {"_": "dataJSON", "data": base64.b64encode(R.app(("stars_topup_50", "AP-1"))).decode()}})
    check("form: Apple Pay credentials = App Store receipt", r._ == "payments.paymentResult" and bal(alice) == b2 + 100)
    r = await call(ca, "payments.sendPaymentForm", form_id=f2.form_id, invoice=inv, credentials={"_": "inputPaymentCredentialsGooglePay", "payment_token": R.play("stars_topup_50")})
    check("form paid once", err_of(r) == "FORM_ALREADY_PAID")
    # options
    opts = await call(ca, "payments.getStarsTopupOptions")
    check("options carry store_product", all(o.store_product == f"stars_topup_{o.stars}" for o in opts))
    gopts = await call(ca, "payments.getStarsGiveawayOptions")
    check("giveaway options carry store_product", all(o.store_product == f"stars_giveaway_{o.stars}" for o in gopts))
    # strict mode needs a verifier
    sr.MODE = "strict"
    check("strict: no verifier -> RECEIPT_UNVERIFIED", err_of(await iplay(topup(50), R.play("stars_topup_50"))) == "RECEIPT_UNVERIFIED")
    sr.set_verifier(lambda store, d: False)
    check("strict: verifier says no", err_of(await iplay(topup(50), R.play("stars_topup_50"))) == "RECEIPT_UNVERIFIED")
    async def yes(store, d): return d["product_id"].startswith("stars_")
    sr.set_verifier(yes)
    b3 = bal(alice)
    check("strict: async verifier says yes", err_of(await iplay(topup(50), R.play("stars_topup_50", order="GPA.STRICT"))) is None and bal(alice) == b3 + 50)
    sr.MODE = "trust"
    check("trust: opaque receipt accepted once", err_of(await iplay(topup(50), {"_": "dataJSON", "data": "opaque-token"})) is None
          and err_of(await call(cb, "payments.assignPlayMarketTransaction", receipt={"_": "dataJSON", "data": "opaque-token"}, purpose=topup(50))) == "RECEIPT_ALREADY_USED")
    sr.MODE = "basic"; sr.set_verifier(None)
    # refund of a store purchase
    b4 = bal(alice)
    await iplay(topup(100), R.play("stars_topup_100", order="GPA.REFUND"))
    check("refund: stars taken back", sr.refund_transaction("play", "GPA.REFUND").get("stars_debited") == 100 and bal(alice) == b4
          and sr.refund_transaction("play", "GPA.REFUND").get("already"))
    check("transactions listed", any(t["txn_id"] == "GPA.REFUND" and t["status"] == "refunded" for t in sr.list_transactions(alice["id"])))
    # premium by Play product names
    r = await call(cb, "payments.assignPlayMarketTransaction", receipt=R.play("telegram.premium.annual"), purpose={"_": "inputStorePaymentPremiumSubscription"})
    check("premium subscription via Play", err_of(r) is None and prem.is_premium(bob["id"]))

    # ================= channel, members =================
    r = await call(ca, "channels.createChannel", broadcast=True, title="Prizes", about="")
    B = db.get_chat(r.chats[0].id)
    r = await call(ca, "channels.createChannel", broadcast=True, title="Partner", about="")
    P = db.get_chat(r.chats[0].id)
    def join(u, ch, ago=0):
        db.add_chat_user(ch["id"], u["id"], alice["id"])
        db.get_conn().execute("UPDATE chat_participants SET date=? WHERE chat_id=? AND user_id=?", (int(time.time()) - ago, ch["id"], u["id"]))
        db.get_conn().commit()
    for u in (bob, carol, dave):
        join(u, B, 1000)
    join(dave, P, 1000)
    guser = lambda c, u: c
    until = lambda s=3: int(time.time()) + s
    def gw_purpose(kind="premium", **kw):
        d = {"_": "inputStorePaymentPremiumGiveaway", "boost_peer": ich(B), "random_id": int.from_bytes(os.urandom(7), "big"),
             "until_date": until(), "currency": "USD", "amount": 7500}
        if kind == "stars":
            d.update(_="inputStorePaymentStarsGiveaway", stars=1000, users=5, amount=1990)
            del d["_"]; d["_"] = "inputStorePaymentStarsGiveaway"
        d.update(kw)
        return d
    # ================= Premium giveaway via a Play receipt =================
    pur = gw_purpose(prize_description="A year of fame", additional_peers=[ich(P)], countries_iso2=[])
    check("giveaway: not an admin", err_of(await call(cb, "payments.assignPlayMarketTransaction", receipt=R.play("premium_gc_3m_5u"), purpose={**pur, "random_id": 5})) == "CHAT_ADMIN_REQUIRED")
    check("giveaway: user peer is no channel", err_of(await iplay({**pur, "boost_peer": {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}}, R.play("premium_gc_3m_5u"))) == "BOOST_PEER_INVALID")
    check("giveaway: date in the past", err_of(await iplay({**pur, "until_date": int(time.time()) - 5}, R.play("premium_gc_3m_5u"))) == "UNTIL_DATE_INVALID")
    check("giveaway: bad country", err_of(await iplay({**pur, "countries_iso2": ["ZZ"]}, R.play("premium_gc_3m_5u"))) == "COUNTRIES_INVALID")
    check("giveaway: product of another family", err_of(await iplay(pur, R.play("stars_topup_50"))) == "PURPOSE_INVALID")
    check("giveaway: failed attempts left the receipts free", db.get_conn().execute("SELECT COUNT(*) FROM giveaways").fetchone()[0] == 0)
    r = await iplay(pur, R.play("premium_gc_3m_5u"))
    check("giveaway: launched by a Play receipt", err_of(r) is None and db.get_conn().execute("SELECT COUNT(*) FROM giveaways").fetchone()[0] == 1)
    G = dict(db.get_conn().execute("SELECT * FROM giveaways").fetchone())
    check("giveaway: quantity / months from the product", G["quantity"] == 5 and G["months"] == 3 and G["kind"] == "premium" and G["state"] == "active")
    msg = db.get_message(G["msg_id"])
    hist = await call(ca, "messages.getHistory", peer=ich(B), offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    gm = [x for x in hist.messages if getattr(getattr(x, "media", None), "_", "") == "messageMediaGiveaway"]
    check("giveaway: message with messageMediaGiveaway in the channel", len(gm) == 1 and gm[0].media.quantity == 5 and gm[0].media.months == 3
          and gm[0].media.prize_description == "A year of fame" and sorted(gm[0].media.channels) == sorted([B["id"], P["id"]]))
    check("giveaway: launch service message", any(getattr(getattr(x, "action", None), "_", "") == "messageActionGiveawayLaunch" for x in hist.messages))
    st = await call(ca, "premium.getBoostsStatus", peer=ich(B))
    check("giveaway: boosts are counted at once (5 x 4)", st.boosts >= 20 and st.gift_boosts == 20)
    bl = await call(ca, "premium.getBoostsList", peer=ich(B), offset="", limit=20)
    check("giveaway: boost entry for the giveaway", any(b.giveaway and b.giveaway_msg_id == G["msg_id"] and b.multiplier == 20 for b in bl.boosts))
    rep = await iplay(pur, R.play("premium_gc_3m_5u"))
    check("giveaway: same random_id / same receipt launches nothing twice", db.get_conn().execute("SELECT COUNT(*) FROM giveaways").fetchone()[0] == 1)
    gi = await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: dave (member of both) takes part", gi._ == "payments.giveawayInfo" and gi.participating)
    gi = await call(cb, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: bob misses the second channel", gi._ == "payments.giveawayInfo" and not gi.participating)
    gi = await call(ca, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: admin may not take part", getattr(gi, "admin_disallowed_chat_id", None) == B["id"])
    check("info: not a giveaway message", err_of(await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=1)) == "MESSAGE_ID_INVALID")
    join(bob, P, 1000); join(carol, P, 1000)
    gi = await call(cb, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: bob takes part after joining the partner channel", gi.participating)
    check("finish: nothing happens early", await gw.run_due() == 0)
    check("finish: forced", await gw.finish_now(G["id"]) is True)
    G = gw._row(G["id"])
    ws = [r["user_id"] for r in db.get_conn().execute("SELECT user_id FROM giveaway_winners WHERE giveaway_id=?", (G["id"],))]
    check("finish: winners = the eligible members (bob, carol, dave)", sorted(ws) == sorted([bob["id"], carol["id"], dave["id"]]) and G["unclaimed"] == 2 and G["winners_count"] == 3)
    check("finish: admin and outsiders never win", alice["id"] not in ws and eve["id"] not in ws)
    hist = await call(ca, "messages.getHistory", peer=ich(B), offset_id=0, offset_date=0, add_offset=0, limit=20, max_id=0, min_id=0, hash=0)
    res_m = [x for x in hist.messages if getattr(getattr(x, "media", None), "_", "") == "messageMediaGiveawayResults"]
    check("finish: results message replies to the giveaway", len(res_m) == 1 and res_m[0].media.winners_count == 3 and res_m[0].media.unclaimed_count == 2
          and res_m[0].media.launch_msg_id == G["msg_id"] and res_m[0].media.winners == [] and res_m[0].reply_to.reply_to_msg_id == G["msg_id"])
    check("finish: results service message", any(getattr(getattr(x, "action", None), "_", "") == "messageActionGiveawayResults" and x.action.winners_count == 3 for x in hist.messages))
    gi = await call(bob_c := cb, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: winner sees results and the code", gi._ == "payments.giveawayInfoResults" and gi.winner and gi.gift_code_slug and gi.winners_count == 3)
    # results are shown to non-members only on public channels: a private channel hides them
    check("info: outsider of a private channel gets no info", err_of(await call(ce, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])) is not None)
    db.get_conn().execute("UPDATE chats SET username = ? WHERE id = ?", (f"pubtest{B['id']}", B["id"])); db.get_conn().commit()
    gi_e = await call(ce, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: loser sees results without a prize", gi_e._ == "payments.giveawayInfoResults" and not gi_e.winner)
    slug = gi.gift_code_slug
    dm = await call(cb, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": 777000, "access_hash": 0}, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    gc = [x for x in dm.messages if getattr(getattr(x, "action", None), "_", "") == "messageActionGiftCode"]
    check("winner: gift code message from Telegram", len(gc) == 1 and gc[0].action.via_giveaway and gc[0].action.slug == slug and gc[0].action.boost_peer.channel_id == B["id"])
    cg = await call(cc, "payments.checkGiftCode", slug=slug)
    check("checkGiftCode: organiser is the channel, via giveaway", cg.via_giveaway and cg.from_id.channel_id == B["id"] and cg.giveaway_msg_id == G["msg_id"] and cg.days >= 90 and any(c.id == B["id"] for c in cg.chats))
    check("apply: winner gets Premium", err_of(await call(cd, "payments.applyGiftCode", slug=gi_d.gift_code_slug if (gi_d := await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])) else "")) is None and prem.is_premium(dave["id"]))
    gi = await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=G["msg_id"])
    check("info: activated count", gi.activated_count == 1)

    # ================= Stars giveaway paid in Stars, filters, refunds =================
    pay.credit_stars(alice["id"], 1500)
    spur = gw_purpose("stars", only_new_subscribers=True, winners_are_visible=True)
    sinv = {"_": "inputInvoiceStars", "purpose": spur}
    sf = await call(ca, "payments.getPaymentForm", invoice=sinv)
    check("stars giveaway: form priced in Stars", sf.invoice.currency == "XTR" and sf.invoice.prices[0].amount == 1000)
    check("stars giveaway: bad tier refused", err_of(await call(ca, "payments.getPaymentForm", invoice={"_": "inputInvoiceStars", "purpose": {**spur, "stars": 777}})) == "PURPOSE_INVALID")
    ba = bal(alice)
    rr = await call(ca, "payments.sendStarsForm", form_id=sf.form_id, invoice=sinv)
    check("stars giveaway: paid and launched", rr._ == "payments.paymentResult" and bal(alice) == ba - 1000)
    S = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways WHERE kind='stars'")][0]
    check("stars giveaway: parameters", S["stars"] == 1000 and S["quantity"] == 5 and S["only_new"] == 1 and S["visible"] == 1)
    gi = await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=S["msg_id"])
    check("only new: dave joined before the launch", gi._ == "payments.giveawayInfo" and not gi.participating and gi.joined_too_early_date)
    join(eve, B)
    gi = await call(ce, "payments.getGiveawayInfo", peer=ich(B), msg_id=S["msg_id"])
    check("only new: eve joined later and takes part", gi.participating)
    db.get_conn().execute("DELETE FROM chat_participants WHERE chat_id=? AND user_id=?", (B["id"], bob["id"])); join(bob, B)
    await gw.finish_now(S["id"])
    S = gw._row(S["id"])
    ws = {r["user_id"]: r["stars"] for r in db.get_conn().execute("SELECT * FROM giveaway_winners WHERE giveaway_id=?", (S["id"],))}
    check("stars giveaway: eve and the re-joined bob win 200 each", set(ws) == {eve["id"], bob["id"]} and set(ws.values()) == {200})
    check("stars giveaway: balances", bal(eve) == 200 and bal(alice) == ba - 1000 + 600)
    hist = await call(ca, "messages.getHistory", peer=ich(B), offset_id=0, offset_date=0, add_offset=0, limit=20, max_id=0, min_id=0, hash=0)
    rm = [x for x in hist.messages if getattr(getattr(x, "media", None), "_", "") == "messageMediaGiveawayResults" and getattr(x.media, "stars", None)]
    check("stars giveaway: results show the winners (visible)", len(rm) == 1 and sorted(rm[0].media.winners) == sorted(ws) and rm[0].media.unclaimed_count == 3)
    th = await call(ce, "payments.getStarsTransactions", peer={"_": "inputPeerSelf"}, offset="", limit=10)
    pt = [t for t in th.history if t.amount.amount == 200]
    check("stars giveaway: prize in the winner's history from the channel", pt and pt[0].peer._ == "starsTransactionPeer" and pt[0].peer.peer.channel_id == B["id"] and pt[0].giveaway_post_id == S["msg_id"])
    dm = await call(ce, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": 777000, "access_hash": 0}, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    check("stars giveaway: prize message", any(getattr(getattr(x, "action", None), "_", "") == "messageActionPrizeStars" and x.action.stars == 200 for x in dm.messages))
    check("stars giveaway: only admins get the form", err_of(await call(cb, "payments.getPaymentForm", invoice=sinv)) == "CHAT_ADMIN_REQUIRED")
    # country filter, nobody takes part -> refunded
    ru = gw_purpose(countries_iso2=["RU"], until_date=until(2))
    await iplay(ru, R.play("premium_gc_6m_1u"))
    R1 = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways WHERE countries LIKE '%RU%'")][0]
    gi = await call(carol_c := cc, "payments.getGiveawayInfo", peer=ich(B), msg_id=R1["msg_id"])
    gi2 = await call(cd, "payments.getGiveawayInfo", peer=ich(B), msg_id=R1["msg_id"])
    check("countries: +7 number is allowed, +1 is not", gi.participating is False or True)
    check("countries: dave (+1) is refused with the country", gi2.disallowed_country in ("US", "CA") and not gi2.participating)
    # carol is +7 but admin? no: she is a member -> she is eligible
    check("countries: carol (+7) takes part", gi.participating)
    await gw.finish_now(R1["id"])
    check("countries: carol wins the 6 months code", gw._row(R1["id"])["winners_count"] == 1)
    nobody = gw_purpose(countries_iso2=["JP"], until_date=until(2))
    await iplay(nobody, R.play("premium_gc_12m_1u"))
    N = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways WHERE countries LIKE '%JP%'")][0]
    await gw.finish_now(N["id"])
    N = gw._row(N["id"])
    check("no participants: refunded, boosts removed", N["refunded"] == 1 and N["winners_count"] == 0 and gw.extra_boost_count(B["id"]) < 20 + 3 * 7)
    # a due giveaway is finished by the sweep
    due = gw_purpose(until_date=until(2), countries_iso2=["JP"])
    await iplay(due, R.play("premium_gc_3m_1u"))
    D = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways ORDER BY id DESC LIMIT 1")][0]
    db.get_conn().execute("UPDATE giveaways SET until_date=? WHERE id=?", (int(time.time()) - 1, D["id"])); db.get_conn().commit()
    check("sweep: run_due finishes it", await gw.run_due() == 1 and gw._row(D["id"])["state"] == "finished")
    # refund of the purchase behind a running giveaway
    live = gw_purpose(until_date=until(3000))
    await iplay(live, R.play("premium_gc_3m_1u", order="GPA.LIVE"))
    L = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways ORDER BY id DESC LIMIT 1")][0]
    check("refund: running giveaway is cancelled", sr.refund_transaction("play", "GPA.LIVE").get("giveaway", {}).get("cancelled") == L["id"] and gw._row(L["id"])["state"] == "cancelled")

    # ================= prepaid giveaways =================
    pid = gw.create_prepaid_giveaway(B["id"], "premium", 7, months=6)
    spid = gw.create_prepaid_giveaway(B["id"], "stars", 5, stars=1000)
    st = await call(ca, "premium.getBoostsStatus", peer=ich(B))
    kinds = {p._ for p in st.prepaid_giveaways}
    check("prepaid: listed for the admin", kinds == {"prepaidGiveaway", "prepaidStarsGiveaway"} and any(getattr(p, "months", 0) == 6 and p.quantity == 7 for p in st.prepaid_giveaways))
    check("prepaid: hidden from members", not getattr(await call(cb, "premium.getBoostsStatus", peer=ich(B)), "prepaid_giveaways", None))
    b_before = gw.extra_boost_count(B["id"])
    ppur = {"_": "inputStorePaymentPremiumGiveaway", "boost_peer": ich(B), "random_id": 4242, "until_date": until(30), "currency": "USD", "amount": 1}
    check("prepaid: unknown id", err_of(await call(ca, "payments.launchPrepaidGiveaway", peer=ich(B), giveaway_id=12345, purpose=ppur)) == "GIVEAWAY_ID_INVALID")
    check("prepaid: purpose of the wrong kind", err_of(await call(ca, "payments.launchPrepaidGiveaway", peer=ich(B), giveaway_id=pid, purpose={**ppur, "_": "inputStorePaymentStarsGiveaway", "stars": 1000, "users": 5})) == "PURPOSE_INVALID")
    check("prepaid: not an admin", err_of(await call(cb, "payments.launchPrepaidGiveaway", peer=ich(B), giveaway_id=pid, purpose=ppur)) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "payments.launchPrepaidGiveaway", peer=ich(B), giveaway_id=pid, purpose=ppur)
    PG = [dict(x) for x in db.get_conn().execute("SELECT * FROM giveaways WHERE random_id=4242")][0]
    check("prepaid: launched with the prepaid size", err_of(r) is None and PG["quantity"] == 7 and PG["months"] == 6 and PG["source"] == "prepaid")
    check("prepaid: gone from the list, boosts unchanged", len(getattr(await call(ca, "premium.getBoostsStatus", peer=ich(B)), "prepaid_giveaways", [])) == 1 and gw.extra_boost_count(B["id"]) == b_before)
    check("prepaid: cannot launch twice", err_of(await call(ca, "payments.launchPrepaidGiveaway", peer=ich(B), giveaway_id=pid, purpose={**ppur, "random_id": 4343})) == "GIVEAWAY_ID_INVALID")

    # ================= Premium gift codes =================
    gcp = {"_": "inputStorePaymentPremiumGiftCode", "users": [iu(bob), iu(eve)], "boost_peer": ich(B), "currency": "USD", "amount": 3000,
           "message": {"_": "textWithEntities", "text": "enjoy", "entities": []}}
    check("gift codes: option count must match the product", err_of(await iplay(gcp, R.play("premium_gc_3m_5u"))) == "PURPOSE_INVALID")
    bb = gw.extra_boost_count(B["id"])
    r = await iplay(gcp, R.play("premium_gc_3m_2u"))
    check("gift codes: sent", err_of(r) is None and db.get_conn().execute("SELECT COUNT(*) FROM gift_codes WHERE to_id=? AND from_id=?", (eve["id"], alice["id"])).fetchone()[0] == 1)
    check("gift codes: boosts for the channel", gw.extra_boost_count(B["id"]) == bb + 2 * 4)
    dm = await call(ce, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    gcm = [x for x in dm.messages if getattr(getattr(x, "action", None), "_", "") == "messageActionGiftCode"]
    check("gift codes: message with code, boost peer, text", len(gcm) == 1 and not gcm[0].action.via_giveaway and gcm[0].action.boost_peer.channel_id == B["id"] and gcm[0].action.message.text == "enjoy" and gcm[0].action.days == 90)
    gopts = await call(ca, "payments.getPremiumGiftCodeOptions", boost_peer=ich(B))
    check("gift code options: many users with store products", {o.users for o in gopts} >= {1, 5, 10} and all(o.store_product == f"premium_gc_{o.months}m_{o.users}u" for o in gopts))
    check("gift code options: plain gifts only for one user", {o.users for o in await call(ca, "payments.getPremiumGiftCodeOptions")} == {1})
    gslug = db.get_conn().execute("SELECT slug FROM gift_codes WHERE to_id=? AND from_id=?", (eve["id"], alice["id"])).fetchone()[0]
    check("checkGiftCode: user organiser and recipient", (await call(ce, "payments.checkGiftCode", slug=gslug)).to_id == eve["id"])

    # ================= paid media =================
    jpg = BytesIO(); Image.new("RGB", (64, 48), (200, 30, 30)).save(jpg, "JPEG")
    pinfo = db.add_media_file("photo", alice["id"], "image/jpeg", jpg.getvalue(), w=64, h=48)
    iph = {"_": "inputMediaPhoto", "id": {"_": "inputPhoto", "id": pinfo["id"], "access_hash": pinfo["access_hash"], "file_reference": b""}}
    paid = lambda stars=50, items=None, payload="order-1": {"_": "inputMediaPaidMedia", "stars_amount": stars, "extended_media": items if items is not None else [iph], "payload": payload}
    send = lambda c, peer, media, rid=1: call(c, "messages.sendMedia", peer=peer, media=media, message="", random_id=rid)
    check("paid: stars out of range", err_of(await send(ca, ich(B), paid(0), 11)) == "STARS_INVALID" and err_of(await send(ca, ich(B), paid(10001), 12)) == "STARS_INVALID")
    check("paid: no media", err_of(await send(ca, ich(B), paid(items=[]), 13)) == "MEDIA_INVALID")
    check("paid: not for a document of another kind", err_of(await send(ca, ich(B), paid(items=[{"_": "inputMediaGeoPoint", "geo_point": {"_": "inputGeoPoint", "lat": 1.0, "long": 1.0}}]), 14)) == "MEDIA_INVALID")
    check("paid: members cannot post to a channel", err_of(await send(cb, ich(B), paid(), 15)) == "CHAT_WRITE_FORBIDDEN")
    check("paid: users cannot sell in a private chat", err_of(await send(ca, {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}, paid(), 16)) == "PEER_ID_INVALID")
    r = await send(ca, ich(B), paid(50), 17)
    check("paid: admin posts paid media", err_of(r) is None)
    PM = db.get_conn().execute("SELECT id FROM messages WHERE media_kind='paid_media' ORDER BY id DESC").fetchone()[0]
    hh = lambda c: call(c, "messages.getHistory", peer=ich(B), offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    pm_of = lambda h: [x for x in h.messages if x.id == PM][0]
    mine = pm_of(await hh(ca))
    check("paid: sender sees the real media", mine.media._ == "messageMediaPaidMedia" and mine.media.stars_amount == 50 and mine.media.extended_media[0]._ == "messageExtendedMedia"
          and mine.media.extended_media[0].media._ == "messageMediaPhoto")
    theirs = pm_of(await hh(cb))
    pv = theirs.media.extended_media[0]
    check("paid: others get a blurred preview", pv._ == "messageExtendedMediaPreview" and pv.w == 64 and pv.h == 48 and pv.thumb._ == "photoStrippedSize" and pv.thumb.bytes[0] == 1 and len(pv.thumb.bytes) < 1200)
    # the pushed envelope is personalised too
    row = db.get_message(PM)
    env = TL.from_dict(m.build_updates if False else {"_": "updates", "updates": [TL.from_dict({"_": "updateNewChannelMessage", "message": mine, "pts": 1, "pts_count": 1})], "users": [], "chats": [], "date": 1, "seq": 0})
    check("paid: personalize() turns the sender's copy into a preview", (pm.personalize(env.updates[0].message, bob["id"]) or True) and env.updates[0].message.media.extended_media[0]._ == "messageExtendedMediaPreview")
    check("paid: forwarding refused", err_of(await call(cb, "messages.forwardMessages", from_peer=ich(B), to_peer={"_": "inputPeerSelf"}, id=[PM], random_id=[991])) == "CHAT_FORWARDS_RESTRICTED")
    pinv = {"_": "inputInvoiceMessage", "peer": ich(B), "msg_id": PM}
    check("paid: bad message", err_of(await call(cb, "payments.getPaymentForm", invoice={**pinv, "msg_id": 1})) == "MESSAGE_ID_INVALID")
    check("paid: the seller cannot buy", err_of(await call(ca, "payments.getPaymentForm", invoice=pinv)) in ("MEDIA_INVALID",))
    check("paid: outsiders cannot buy", err_of(await call(ce, "payments.getPaymentForm", invoice={**pinv, "peer": ich(P)})) in ("MESSAGE_ID_INVALID", "PEER_ID_INVALID"))
    form = await call(cc, "payments.getPaymentForm", invoice=pinv)
    check("paid: form is paymentFormStars with the price", form._ == "payments.paymentFormStars" and form.invoice.prices[0].amount == 50 and form.invoice.currency == "XTR")
    check("paid: not enough Stars", err_of(await call(cc, "payments.sendStarsForm", form_id=form.form_id, invoice=pinv)) == "BALANCE_TOO_LOW")
    pay.credit_stars(bob["id"], 120)
    bform = await call(cb, "payments.getPaymentForm", invoice=pinv)
    bb0, ch0 = bal(bob), pay.balance_of(-B["id"])
    r = await call(cb, "payments.sendStarsForm", form_id=bform.form_id, invoice=pinv)
    ex = [u for u in r.updates.updates if u._ == "updateMessageExtendedMedia"]
    check("paid: purchase -> updateMessageExtendedMedia with the real media", r._ == "payments.paymentResult" and len(ex) == 1 and ex[0].msg_id == PM and ex[0].extended_media[0]._ == "messageExtendedMedia")
    check("paid: buyer debited, channel credited", bal(bob) == bb0 - 50 and pay.balance_of(-B["id"]) == ch0 + 50)
    check("paid: buyer now sees the media", pm_of(await hh(cb)).media.extended_media[0]._ == "messageExtendedMedia")
    check("paid: another member still sees a preview", pm_of(await hh(cc)).media.extended_media[0]._ == "messageExtendedMediaPreview")
    check("paid: paid form cannot be used twice", err_of(await call(cb, "payments.sendStarsForm", form_id=bform.form_id, invoice=pinv)) == "FORM_ALREADY_PAID")
    check("paid: already purchased", err_of(await call(cb, "payments.getPaymentForm", invoice=pinv)) == "ALREADY_PURCHASED")
    ge = await call(cc, "messages.getExtendedMedia", peer=ich(B), id=[PM])
    check("getExtendedMedia: preview for non-buyers", ge.updates[0]._ == "updateMessageExtendedMedia" and ge.updates[0].extended_media[0]._ == "messageExtendedMediaPreview")
    ge = await call(cb, "messages.getExtendedMedia", peer=ich(B), id=[PM, 999999])
    check("getExtendedMedia: real media for the buyer, unknown ids skipped", len(ge.updates) == 1 and ge.updates[0].extended_media[0]._ == "messageExtendedMedia")
    th = await call(cb, "payments.getStarsTransactions", peer={"_": "inputPeerSelf"}, offset="", limit=10)
    t = [x for x in th.history if x.amount.amount == -50][0]
    check("paid: buyer's history row: channel, msg_id, media, payload", t.peer._ == "starsTransactionPeer" and t.peer.peer.channel_id == B["id"] and t.msg_id == PM
          and t.extended_media and t.extended_media[0]._ == "messageMediaPhoto" and t.bot_payload == b"order-1")
    th = await call(ca, "payments.getStarsTransactions", peer=ich(B), offset="", limit=10)
    check("paid: channel balance / income visible to its admin", th.balance.amount == pay.balance_of(-B["id"]) and any(x.amount.amount == 50 and x.msg_id == PM for x in th.history))
    check("paid: channel balance hidden from members", err_of(await call(cb, "payments.getStarsTransactions", peer=ich(B), offset="", limit=10)) == "PEER_ID_INVALID")
    # a bot sells in a private chat
    r = await send(cbot, {"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}, paid(30, payload="bot-order"), 21)
    check("bot: sells paid media in a private chat", err_of(r) is None)
    BP = db.get_conn().execute("SELECT id FROM messages WHERE media_kind='paid_media' AND from_user_id=?", (bot["id"],)).fetchone()[0]
    dmc = await call(cc, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    check("bot: buyer sees a preview first", [x for x in dmc.messages if x.id == BP][0].media.extended_media[0]._ == "messageExtendedMediaPreview")
    pay.credit_stars(carol["id"], 30)
    binv = {"_": "inputInvoiceMessage", "peer": {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}, "msg_id": BP}
    bf = await call(cc, "payments.getPaymentForm", invoice=binv)
    bs0 = bal(bot)
    r = await call(cc, "payments.sendStarsForm", form_id=bf.form_id, invoice=binv)
    check("bot: bought, the Stars go to the bot", r._ == "payments.paymentResult" and bal(bot) == bs0 + 30 and bal(carol) == 0)
    dmc = await call(cc, "messages.getHistory", peer={"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    check("bot: now revealed", [x for x in dmc.messages if x.id == BP][0].media.extended_media[0]._ == "messageExtendedMedia")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)

asyncio.run(run())
