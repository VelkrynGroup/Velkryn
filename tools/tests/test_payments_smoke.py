"""Smoke test for payments.py (Stars ledger + 16 payments.* methods).  DISABLE_HR=1 python3 tools/tests/test_payments_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_payments_smoke_test.sqlite3"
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

    names = ("getStarsTransactions getStarsTransactionsByID getStarsSubscriptions getStarsTopupOptions getStarsGiftOptions "
             "getStarsGiveawayOptions getPremiumGiftCodeOptions canPurchaseStore getStarGifts refundStarsCharge getSavedInfo "
             "clearSavedInfo getBankCardData getSuggestedStarRefBots getConnectedStarRefBots getConnectedStarRefBot").split()
    check("16 methods registered", all("payments." + n in pilt.handlers for n in names) and len(names) == 16)
    o = await call(ca, "payments.getStarsTopupOptions")
    check("topup options", len(o) >= 5 and o[0].stars == 50 and o[0].currency == "USD" and o[0].amount > 0)
    check("gift options", len(await call(ca, "payments.getStarsGiftOptions", user_id=iu(bob))) >= 3)
    check("gift options: bad user", err_of(await call(ca, "payments.getStarsGiftOptions", user_id={"_": "inputUser", "user_id": 9999, "access_hash": 1})) == "USER_ID_INVALID")
    go = await call(ca, "payments.getStarsGiveawayOptions")
    check("giveaway options: priced tiers with winner choices", len(go) >= 3 and go[0].stars > 0 and go[0].amount > 0 and go[0].winners)
    check("premium gift code options", [x.months for x in await call(ca, "payments.getPremiumGiftCodeOptions") if x.currency != "XTR"] == [3, 6, 12])
    check("canPurchaseStore", T(await call(ca, "payments.canPurchaseStore", purpose={"_": "inputStorePaymentStarsTopup", "stars": 50, "currency": "USD", "amount": 99})))
    r = await call(ca, "payments.getStarGifts", hash=0)
    check("getStarGifts: real shop", r._ == "payments.starGifts" and len(r.gifts) >= 15 and r.hash != 0 and all(x.sticker.id for x in r.gifts))
    check("getStarGifts: hash -> not modified", (await call(ca, "payments.getStarGifts", hash=r.hash))._ == "payments.starGiftsNotModified")

    st = await call(ca, "payments.getStarsStatus", peer=me_peer)
    check("getStarsStatus: zero balance", st.balance.amount == 0)
    tx = pay.credit_stars(alice["id"], 500)
    pay.credit_stars(alice["id"], 100, "Bonus")
    st = await call(ca, "payments.getStarsStatus", peer=me_peer)
    check("getStarsStatus: real balance", st.balance.amount == 600)
    cid = pay.record_charge(alice["id"], bot["id"], 250, "Pizza", "1 pizza", b"payload")
    check("record_charge: balance moves", pay.balance_of(alice["id"]) == 350 and pay.balance_of(bot["id"]) == 250)
    try:
        pay.record_charge(alice["id"], bot["id"], 10 ** 6); low = False
    except ValueError as e:
        low = str(e) == "BALANCE_TOO_LOW"
    check("record_charge: BALANCE_TOO_LOW", low and pay.balance_of(alice["id"]) == 350)
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=10)
    check("transactions newest first", r._ == "payments.starsStatus" and r.balance.amount == 350 and len(r.history) == 3
          and r.history[0].amount.amount == -250 and r.history[0].title == "Pizza" and r.history[0].peer._ == "starsTransactionPeer"
          and r.history[0].bot_payload == b"payload" and any(u.id == bot["id"] for u in r.users))
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=10, ascending=True)
    check("ascending", [h.amount.amount for h in r.history] == [500, 100, -250] and r.history[0].peer._ == "starsTransactionPeerPremiumBot")
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=10, inbound=True)
    check("inbound only", [h.amount.amount for h in r.history] == [100, 500])
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=10, outbound=True)
    check("outbound only", [h.amount.amount for h in r.history] == [-250])
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=2)
    check("paging: next_offset", len(r.history) == 2 and r.next_offset == "2")
    r2 = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset=r.next_offset, limit=2)
    check("paging: last page", len(r2.history) == 1 and getattr(r2, "next_offset", None) is None)
    check("bad offset", err_of(await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="x", limit=2)) == "OFFSET_INVALID")
    check("foreign account rejected", err_of(await call(ca, "payments.getStarsTransactions", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}, offset="", limit=5)) == "PEER_ID_INVALID")
    r = await call(ca, "payments.getStarsTransactions", peer=bot_peer, offset="", limit=5)
    check("owner sees the bot's ledger", r.balance.amount == 250 and r.history[0].amount.amount == 250)
    check("non-owner cannot", err_of(await call(cb, "payments.getStarsTransactions", peer=bot_peer, offset="", limit=5)) == "PEER_ID_INVALID")
    r = await call(ca, "payments.getStarsTransactionsByID", peer=me_peer, id=[{"_": "inputStarsTransaction", "id": cid}])
    check("by id", len(r.history) == 1 and r.history[0].id == cid)
    check("by id: unknown", (await call(ca, "payments.getStarsTransactionsByID", peer=me_peer, id=[{"_": "inputStarsTransaction", "id": "nope"}])).history == [])
    r = await call(ca, "payments.getStarsSubscriptions", peer=me_peer, offset="")
    check("subscriptions: none", r.balance.amount == 350 and r.subscriptions == [])

    # refunds
    chg = {"user_id": iu(alice), "charge_id": cid}
    check("refund: users cannot", err_of(await call(ca, "payments.refundStarsCharge", **chg)) == "USER_BOT_REQUIRED")
    check("refund: other bot's charge", err_of(await call(cbot2, "payments.refundStarsCharge", **chg)) == "CHARGE_ID_INVALID")
    check("refund: unknown charge", err_of(await call(cbot, "payments.refundStarsCharge", user_id=iu(alice), charge_id="zz")) == "CHARGE_ID_INVALID")
    check("refund: bad user", err_of(await call(cbot, "payments.refundStarsCharge", user_id=iu(bot2), charge_id=cid)) == "USER_ID_INVALID")
    r = await call(cbot, "payments.refundStarsCharge", **chg)
    check("refund ok", r._ == "updates" and pay.balance_of(alice["id"]) == 600 and pay.balance_of(bot["id"]) == 0)
    check("refund twice", err_of(await call(cbot, "payments.refundStarsCharge", **chg)) == "CHARGE_ALREADY_REFUNDED")
    r = await call(ca, "payments.getStarsTransactions", peer=me_peer, offset="", limit=10)
    check("refund shows in history", r.history[0].refund and r.history[0].amount.amount == 250)

    # saved info / cards
    r = await call(ca, "payments.getSavedInfo")
    check("saved info empty", r._ == "payments.savedInfo" and not r.has_saved_credentials)
    db.get_conn().execute("INSERT INTO payment_saved_info (user_id, info, has_credentials) VALUES (?,?,1)",
                          (alice["id"], '{"_": "paymentRequestedInfo", "name": "Alice A", "email": "a@x.org"}')); db.get_conn().commit()
    r = await call(ca, "payments.getSavedInfo")
    check("saved info present", r.has_saved_credentials and r.saved_info.name == "Alice A")
    check("clearSavedInfo info", T(await call(ca, "payments.clearSavedInfo", info=True)))
    r = await call(ca, "payments.getSavedInfo")
    check("info cleared, credentials kept", r.has_saved_credentials and getattr(r, "saved_info", None) is None)
    await call(ca, "payments.clearSavedInfo", credentials=True)
    check("credentials cleared", not (await call(ca, "payments.getSavedInfo")).has_saved_credentials)
    r = await call(ca, "payments.getBankCardData", number="4111 1111 1111 1111")
    check("card: Visa", r.title == "Visa" and r.open_urls == [])
    check("card: Mastercard", (await call(ca, "payments.getBankCardData", number="5555555555554444")).title == "Mastercard")
    check("card: bad Luhn", err_of(await call(ca, "payments.getBankCardData", number="4111111111111112")) == "CARD_NUMBER_INVALID")
    check("card: garbage", err_of(await call(ca, "payments.getBankCardData", number="abc")) == "CARD_NUMBER_INVALID")

    # star-ref
    check("no programs yet", (await call(ca, "payments.getSuggestedStarRefBots", peer=me_peer, offset="", limit=10)).count == 0)
    await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=100, duration_months=6)
    await call(cbot2, "bots.updateStarRefProgram", bot=iu(bot2), commission_permille=300)
    r = await call(ca, "payments.getSuggestedStarRefBots", peer=me_peer, offset="", limit=10)
    check("suggested: ranked by commission", r.count == 2 and [p.bot_id for p in r.suggested_bots] == [bot2["id"], bot["id"]] and len(r.users) >= 2)
    r = await call(ca, "payments.getSuggestedStarRefBots", peer=me_peer, offset="", limit=1)
    check("suggested: paging", len(r.suggested_bots) == 1 and r.next_offset == "1")
    r = await call(ca, "payments.getSuggestedStarRefBots", peer=me_peer, offset="", limit=10, order_by_date=True)
    check("suggested: by date", r.count == 2)
    check("connected: empty", (await call(ca, "payments.getConnectedStarRefBots", peer=me_peer, limit=10)).count == 0)
    check("connected one: empty", (await call(ca, "payments.getConnectedStarRefBot", peer=me_peer, bot=iu(bot))).count == 0)
    check("connected one: bad bot", err_of(await call(ca, "payments.getConnectedStarRefBot", peer=me_peer, bot={"_": "inputUser", "user_id": 99999, "access_hash": 1})) == "BOT_INVALID")
    anon = FakeClient(pilt, "nobody")
    codes = []
    for n, f in (("payments.getSavedInfo", {}), ("payments.getStarsTopupOptions", {}), ("payments.getStarGifts", {"hash": 0})):
        codes.append(getattr(await call(anon, n, **f), "error_code", 0))
    check("unauthenticated 401", codes == [401, 401, 401])
    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok): sys.exit(1)
asyncio.run(run())
