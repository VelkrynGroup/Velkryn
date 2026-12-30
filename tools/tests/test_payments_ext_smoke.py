"""Smoke test for payments_ext.py (25 payments.* methods: gifts, collections, star-ref, subscriptions, revenue, store).  DISABLE_HR=1 python3 tools/tests/test_payments_smoke.py"""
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
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_payments_ext_smoke_test.sqlite3"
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
    me_peer = {"_": "inputPeerSelf"}
    bot_peer = {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}


    NAMES = ("getSavedStarGifts getSavedStarGift saveStarGift convertStarGift toggleStarGiftsPinnedToTop toggleChatStarGiftNotifications "
             "getUniqueStarGift getResaleStarGifts checkCanSendGift getStarGiftActiveAuctions getStarGiftCollections "
             "createStarGiftCollection updateStarGiftCollection reorderStarGiftCollections deleteStarGiftCollection "
             "connectStarRefBot editConnectedStarRefBot changeStarsSubscription fulfillStarsSubscription botCancelStarsSubscription "
             "getStarsRevenueStats getStarsRevenueWithdrawalUrl getStarsRevenueAdsAccountUrl assignAppStoreTransaction "
             "assignPlayMarketTransaction").split()
    check("25 methods registered", len(NAMES) == 25 and all("payments." + n in pilt.handlers for n in NAMES))
    import velkryn.methods.payments.payments_ext as px

    # ---- saved gifts
    doc = {"_": "documentEmpty", "id": 1}
    g1 = {"_": "starGift", "id": 77, "sticker": doc, "stars": 100, "convert_stars": 60}
    g2 = {"_": "starGift", "id": 78, "sticker": doc, "stars": 50, "convert_stars": 30, "limited": True, "availability_remains": 5, "availability_total": 10}
    g3 = {"_": "starGiftUnique", "id": 900, "gift_id": 77, "title": "Rare", "slug": "Rare-1", "num": 1, "attributes": [], "availability_issued": 1, "availability_total": 10}
    r1 = px.grant_saved_gift(alice["id"], g1, from_id=bob["id"], message="hi", convert_stars=60)
    r2 = px.grant_saved_gift(alice["id"], g2, from_id=bob["id"], convert_stars=30)
    r3 = px.grant_saved_gift(alice["id"], g3, from_id=bob["id"], resell_stars=500)
    r = await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10)
    check("saved gifts: list", r.count == 3 and len(r.gifts) == 3 and r.gifts[0].msg_id == r3 and any(u.id == bob["id"] for u in r.users))
    r = await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="1", limit=1)
    check("saved gifts: paging", len(r.gifts) == 1 and r.next_offset == "2")
    check("saved gifts: exclude_unique", (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10, exclude_unique=True)).count == 2)
    check("saved gifts: exclude_unlimited", (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10, exclude_unlimited=True)).count == 2)
    check("saved gifts: bad peer", err_of(await call(ca, "payments.getSavedStarGifts", peer={"_": "inputPeerUser", "user_id": 9999, "access_hash": 1}, offset="", limit=5)) == "PEER_ID_INVALID")
    bob_peer = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    check("saved gifts: others see only public", (await call(cb, "payments.getSavedStarGifts", peer=bob_peer, offset="", limit=10)).count == 3)
    isg = lambda i: {"_": "inputSavedStarGiftUser", "msg_id": i}
    check("saveStarGift: hide", T(await call(ca, "payments.saveStarGift", unsave=True, stargift=isg(r1))))
    check("hidden gift not public", (await call(cb, "payments.getSavedStarGifts", peer=bob_peer, offset="", limit=10)).count == 2)
    check("hidden gift visible to owner, flagged", any(x.unsaved for x in (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10)).gifts))
    check("exclude_unsaved", (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10, exclude_unsaved=True)).count == 2)
    await call(ca, "payments.saveStarGift", stargift=isg(r1))
    check("saveStarGift: not mine", err_of(await call(cb, "payments.saveStarGift", stargift=isg(r1))) == "STARGIFT_NOT_FOUND")
    r = await call(ca, "payments.getSavedStarGift", stargift=[isg(r1), isg(r2), isg(99999)])
    check("getSavedStarGift", r.count == 2)
    check("getSavedStarGift: by slug", (await call(ca, "payments.getSavedStarGift", stargift=[{"_": "inputSavedStarGiftSlug", "slug": "Rare-1"}])).count == 1)
    # pin
    check("pin 2 gifts", T(await call(ca, "payments.toggleStarGiftsPinnedToTop", peer=me_peer, stargift=[isg(r2), isg(r1)])))
    r = await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10)
    check("pinned first, in order", [x.msg_id for x in r.gifts][:2] == [r2, r1] and r.gifts[0].pinned_to_top)
    check("pin: too many", err_of(await call(ca, "payments.toggleStarGiftsPinnedToTop", peer=me_peer, stargift=[isg(r1)] * 1 + [isg(i) for i in range(r1 + 100, r1 + 107)])) == "STARGIFT_NOT_FOUND")
    check("pin: clear", T(await call(ca, "payments.toggleStarGiftsPinnedToTop", peer=me_peer, stargift=[])))
    # unique / resale
    r = await call(ca, "payments.getUniqueStarGift", slug="Rare-1")
    check("getUniqueStarGift", r._ == "payments.uniqueStarGift" and r.gift.slug == "Rare-1" and len(r.users) >= 1)
    check("getUniqueStarGift: bad slug", err_of(await call(ca, "payments.getUniqueStarGift", slug="nope")) == "STARGIFT_SLUG_INVALID")
    r = await call(cb, "payments.getResaleStarGifts", gift_id=77, offset="", limit=10)
    check("resale list", r.count == 1 and r.gifts[0].slug == "Rare-1")
    check("resale: other gift empty", (await call(cb, "payments.getResaleStarGifts", gift_id=1, offset="", limit=10)).count == 0)
    # collections
    check("collections: empty", (await call(ca, "payments.getStarGiftCollections", peer=me_peer, hash=0)).collections == [])
    c1 = await call(ca, "payments.createStarGiftCollection", peer=me_peer, title="Favs", stargift=[isg(r1), isg(r2)])
    check("create collection", c1.title == "Favs" and c1.gifts_count == 2 and c1.collection_id == 1)
    c2 = await call(ca, "payments.createStarGiftCollection", peer=me_peer, title="Rare", stargift=[])
    check("create 2nd collection", c2.collection_id == 2 and c2.gifts_count == 0)
    check("collection: bad title", err_of(await call(ca, "payments.createStarGiftCollection", peer=me_peer, title="", stargift=[])) == "COLLECTION_NAME_INVALID")
    check("collection: title too long", err_of(await call(ca, "payments.createStarGiftCollection", peer=me_peer, title="x" * 13, stargift=[])) == "COLLECTION_NAME_INVALID")
    check("collection: foreign gift", err_of(await call(cb, "payments.createStarGiftCollection", peer={"_": "inputPeerSelf"}, title="Hack", stargift=[isg(r1)])) == "STARGIFT_NOT_FOUND")
    r = await call(ca, "payments.updateStarGiftCollection", peer=me_peer, collection_id=2, title="Rares", add_stargift=[isg(r3), isg(r1)])
    check("update: rename + add", r.title == "Rares" and r.gifts_count == 2)
    r = await call(ca, "payments.updateStarGiftCollection", peer=me_peer, collection_id=2, delete_stargift=[isg(r1)], order=[isg(r3)])
    check("update: delete", r.gifts_count == 1)
    check("update: bad id", err_of(await call(ca, "payments.updateStarGiftCollection", peer=me_peer, collection_id=99, title="z")) == "COLLECTION_ID_INVALID")
    r = await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10, collection_id=1)
    check("filter by collection", r.count == 2 and all(1 in x.collection_id for x in r.gifts))
    check("reorder collections", T(await call(ca, "payments.reorderStarGiftCollections", peer=me_peer, order=[2, 1])))
    r = await call(ca, "payments.getStarGiftCollections", peer=me_peer, hash=0)
    check("collections in new order", [c.collection_id for c in r.collections] == [2, 1])
    check("reorder: bad id", err_of(await call(ca, "payments.reorderStarGiftCollections", peer=me_peer, order=[9])) == "COLLECTION_ID_INVALID")
    h = (await call(ca, "payments.getStarGiftCollections", peer=me_peer, hash=0))
    import velkryn.methods.payments.payments_ext as _px
    hh = _px._i64("|".join(str(c.hash) for c in h.collections))
    check("collections: not modified", (await call(ca, "payments.getStarGiftCollections", peer=me_peer, hash=hh))._ == "payments.starGiftCollectionsNotModified")
    check("delete collection", T(await call(ca, "payments.deleteStarGiftCollection", peer=me_peer, collection_id=2)))
    check("delete: gone", err_of(await call(ca, "payments.deleteStarGiftCollection", peer=me_peer, collection_id=2)) == "COLLECTION_ID_INVALID")
    check("gift survives collection delete", (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10)).count == 3)
    # convert
    before = pay.balance_of(alice["id"])
    check("convert", T(await call(ca, "payments.convertStarGift", stargift=isg(r2))))
    check("convert: stars credited", pay.balance_of(alice["id"]) == before + 30)
    check("convert: gift gone, removed from collection", (await call(ca, "payments.getSavedStarGifts", peer=me_peer, offset="", limit=10)).count == 2 and (await call(ca, "payments.getStarGiftCollections", peer=me_peer, hash=0)).collections[0].gifts_count == 1)
    check("convert: twice", err_of(await call(ca, "payments.convertStarGift", stargift=isg(r2))) == "STARGIFT_NOT_FOUND")
    check("convert: unique not convertible", err_of(await call(ca, "payments.convertStarGift", stargift=isg(r3))) == "STARGIFT_CONVERT_UNAVAILABLE")
    check("checkCanSendGift", err_of(await call(ca, "payments.checkCanSendGift", gift_id=77)) == "STARGIFT_INVALID")
    check("active auctions empty", (await call(ca, "payments.getStarGiftActiveAuctions", hash=0)).auctions == [])
    check("toggleChatStarGiftNotifications on a user", err_of(await call(ca, "payments.toggleChatStarGiftNotifications", peer=me_peer, enabled=True)) == "PEER_ID_INVALID")

    # ---- star-ref connect
    bp2 = {"_": "inputPeerUser", "user_id": bot2["id"], "access_hash": bot2["access_hash"]}
    check("connect: no program", err_of(await call(ca, "payments.connectStarRefBot", peer=me_peer, bot=iu(bot))) == "STARREF_PROGRAM_MISSING")
    await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=150, duration_months=3)
    r = await call(ca, "payments.connectStarRefBot", peer=me_peer, bot=iu(bot))
    cb0 = r.connected_bots[0]
    check("connect", r.count == 1 and cb0.bot_id == bot["id"] and cb0.commission_permille == 150 and cb0.duration_months == 3 and "start=" in cb0.url and not getattr(cb0, "revoked", False) and len(r.users) == 1)
    check("connect: idempotent", (await call(ca, "payments.connectStarRefBot", peer=me_peer, bot=iu(bot))).connected_bots[0].url == cb0.url)
    check("connect: not a bot", err_of(await call(ca, "payments.connectStarRefBot", peer=me_peer, bot=iu(bob))) == "BOT_INVALID")
    check("connect: foreign peer", err_of(await call(ca, "payments.connectStarRefBot", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}, bot=iu(bot))) == "PEER_ID_INVALID")
    r = await call(ca, "payments.getConnectedStarRefBots", peer=me_peer, limit=10)
    check("getConnectedStarRefBots reads it", r.count == 1 and r.connected_bots[0].url == cb0.url)
    check("getConnectedStarRefBot reads it", (await call(ca, "payments.getConnectedStarRefBot", peer=me_peer, bot=iu(bot))).count == 1)
    r = await call(ca, "payments.editConnectedStarRefBot", peer=me_peer, link=cb0.url, revoked=True)
    check("edit: revoke", r.connected_bots[0].revoked)
    check("edit: bad link", err_of(await call(ca, "payments.editConnectedStarRefBot", peer=me_peer, link="https://t.me/x?start=zzz", revoked=True)) == "STARREF_LINK_INVALID")
    r = await call(ca, "payments.connectStarRefBot", peer=me_peer, bot=iu(bot))
    check("connect after revoke: new link", r.connected_bots[0].url != cb0.url and not getattr(r.connected_bots[0], "revoked", False))
    check("connected list: 2 incl. revoked", (await call(ca, "payments.getConnectedStarRefBots", peer=me_peer, limit=10)).count == 2)
    r = await call(ca, "payments.getConnectedStarRefBots", peer=me_peer, limit=1, offset_date=1, offset_link=r.connected_bots[0].url)
    check("connected list: paging by link", len(r.connected_bots) == 1 and r.connected_bots[0].url == cb0.url)

    # ---- subscriptions
    pay.credit_stars(alice["id"], 1000)
    sid = px.create_subscription(alice["id"], bot["id"], 100, 30 * 86400, "Premium club")
    r = await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="")
    check("subscriptions listed", len(r.subscriptions) == 1 and r.subscriptions[0].id == sid and r.subscriptions[0].pricing.amount == 100 and r.subscriptions[0].title == "Premium club" and any(u.id == bot["id"] for u in r.users))
    check("subscription: charged", pay.balance_of(bot["id"]) >= 100)
    check("cancel", T(await call(ca, "payments.changeStarsSubscription", peer=me_peer, subscription_id=sid, canceled=True)))
    check("canceled flag", (await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="")).subscriptions[0].canceled)
    check("restore", T(await call(ca, "payments.changeStarsSubscription", peer=me_peer, subscription_id=sid, canceled=False)))
    check("change: bad id", err_of(await call(ca, "payments.changeStarsSubscription", peer=me_peer, subscription_id="nope", canceled=True)) == "SUBSCRIPTION_ID_INVALID")
    check("change: not yours", err_of(await call(cb, "payments.changeStarsSubscription", peer={"_": "inputPeerSelf"}, subscription_id=sid, canceled=True)) == "SUBSCRIPTION_ID_INVALID")
    check("fulfill: not due", err_of(await call(ca, "payments.fulfillStarsSubscription", peer=me_peer, subscription_id=sid)) == "SUBSCRIPTION_NOT_DUE")
    pay._exec("UPDATE stars_subscriptions SET until_date=? WHERE id=?", (pay._now() - 10, sid))
    bal = pay.balance_of(alice["id"])
    check("fulfill: renews", T(await call(ca, "payments.fulfillStarsSubscription", peer=me_peer, subscription_id=sid)) and pay.balance_of(alice["id"]) == bal - 100)
    check("fulfill: new until_date", (await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="")).subscriptions[0].until_date > pay._now())
    check("botCancel: non-bot", err_of(await call(ca, "payments.botCancelStarsSubscription", user_id=iu(alice), charge_id=sid)) == "USER_BOT_REQUIRED")
    check("botCancel: bad charge", err_of(await call(cbot, "payments.botCancelStarsSubscription", user_id=iu(alice), charge_id="zz")) == "CHARGE_ID_INVALID")
    check("botCancel", T(await call(cbot, "payments.botCancelStarsSubscription", user_id=iu(alice), charge_id=sid)))
    check("bot_canceled flag", (await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="")).subscriptions[0].bot_canceled)
    check("restore after bot cancel refused", err_of(await call(ca, "payments.changeStarsSubscription", peer=me_peer, subscription_id=sid, canceled=False)) == "SUBSCRIPTION_CANT_RESTORE")
    check("botCancel: restore", T(await call(cbot, "payments.botCancelStarsSubscription", restore=True, user_id=iu(alice), charge_id=sid)))
    pay._exec("UPDATE stars_subscriptions SET missing_balance=1 WHERE id=?", (sid,))
    r = await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="", missing_balance=True)
    check("missing_balance filter + total", len(r.subscriptions) == 1 and r.subscriptions_missing_balance == 100)

    # ---- revenue
    bot_peer_o = {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    r = await call(ca, "payments.getStarsRevenueStats", peer=bot_peer_o)
    import json as _j
    gj = _j.loads(r.revenue_graph.json.data)
    check("revenue stats: totals", r.status.overall_revenue.amount >= 200 and r.status.current_balance.amount == pay.balance_of(bot["id"]) and not getattr(r.status, "withdrawal_enabled", False) and r.usd_rate > 0)
    check("revenue graph: 30 days, today has revenue", len(gj["columns"][0]) == 31 and sum(gj["columns"][1][1:]) >= 200)
    check("top hours graph: 24 columns", len(_j.loads(r.top_hours_graph.json.data)["columns"][1]) == 25)
    check("revenue stats: ton", (await call(ca, "payments.getStarsRevenueStats", peer=bot_peer_o, ton=True)).status.overall_revenue.amount == 0)
    check("revenue stats: not your bot", err_of(await call(ca, "payments.getStarsRevenueStats", peer=bp2)) == "PEER_ID_INVALID")
    srp = {"_": "inputCheckPasswordEmpty"}
    check("withdrawal url unavailable", err_of(await call(ca, "payments.getStarsRevenueWithdrawalUrl", peer=bot_peer_o, password=srp)) == "STARS_WITHDRAWAL_UNAVAILABLE")
    os.environ["VELKRYN_PAYOUT_URL"] = "https://pay.example/w"
    check("withdrawal: payout configured but no 2FA -> PASSWORD_MISSING", err_of(await call(ca, "payments.getStarsRevenueWithdrawalUrl", peer=bot_peer_o, password=srp)) == "PASSWORD_MISSING")
    del os.environ["VELKRYN_PAYOUT_URL"]
    check("ads account url unavailable", err_of(await call(ca, "payments.getStarsRevenueAdsAccountUrl", peer=bot_peer_o)) == "ADS_ACCOUNT_UNAVAILABLE")
    check("withdrawal: bad peer", err_of(await call(ca, "payments.getStarsRevenueWithdrawalUrl", peer=bp2, password=srp)) == "PEER_ID_INVALID")

    # ---- store
    good = {"_": "inputStorePaymentStarsTopup", "stars": 50, "currency": "USD", "amount": 99}
    _b0 = pay.balance_of(alice["id"])
    check("appstore: stars top-up credits", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("stars_topup_50", "E-1")), purpose=good)) is None and pay.balance_of(alice["id"]) == _b0 + 50)
    check("appstore: unknown purpose", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=R.app(("x", "E-2")), purpose={"_": "inputStorePaymentAuthCode", "phone_number": "1", "phone_code_hash": "x", "currency": "USD", "amount": 1})) == "PURPOSE_INVALID")
    check("appstore: empty receipt", err_of(await call(ca, "payments.assignAppStoreTransaction", receipt=b"", purpose=good)) == "RECEIPT_EMPTY")
    check("playmarket: stars top-up credits", err_of(await call(ca, "payments.assignPlayMarketTransaction", receipt=R.play("stars_topup_50"), purpose=good)) is None and pay.balance_of(alice["id"]) == _b0 + 100)
    check("playmarket: empty receipt", err_of(await call(ca, "payments.assignPlayMarketTransaction", receipt={"_": "dataJSON", "data": ""}, purpose=good)) == "RECEIPT_EMPTY")

    # ---- auth
    anon = FakeClient(pilt, "nobody")
    codes = []
    for n, f in (("payments.getSavedStarGifts", {"peer": me_peer, "offset": "", "limit": 1}), ("payments.getStarGiftCollections", {"peer": me_peer, "hash": 0}),
                 ("payments.connectStarRefBot", {"peer": me_peer, "bot": iu(bot)}), ("payments.getStarGiftActiveAuctions", {"hash": 0}),
                 ("payments.assignAppStoreTransaction", {"receipt": b"x", "purpose": good})):
        codes.append(getattr(await call(anon, n, **f), "error_code", 0))
    check("unauthenticated 401", codes == [401] * 5)
    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok): sys.exit(1)
asyncio.run(run())
