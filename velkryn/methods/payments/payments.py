"""payments.* (16 methods here + 25 in payments_ext.py) on top of a small Stars ledger.

  options     getStarsTopupOptions, getStarsGiftOptions, getStarsGiveawayOptions, getPremiumGiftCodeOptions,
              canPurchaseStore  (the gift shop, sending, upgrades, resale: gifts.py)
  ledger      getStarsTransactions, getStarsTransactionsByID, getStarsSubscriptions (none), refundStarsCharge,
              + getStarsStatus (in __main__) now shows the real balance and history
  saved info  getSavedInfo, clearSavedInfo
  cards       getBankCardData (Luhn check + issuer name; no bank lookup)
  star-ref    getSuggestedStarRefBots (bots with an active bots.updateStarRefProgram program),
              getConnectedStarRefBots, getConnectedStarRefBot (connect / edit: payments_ext.py)

There is no real money here: Stars appear through ``credit_stars`` (admin / tests), the store purchase API
(gifts.py, ``VELKRYN_STARS_STORE_TRUST``) and conversions of received gifts, and move through ``record_charge`` (user
pays a bot) and the gift flows in gifts.py.
Balances are kept per account (user or bot), transactions are signed rows in ``stars_tx``.
Other payments.* methods: payments_ext.py, payments_final.py.
"""
from __future__ import annotations

import json
import secrets
import time

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.messages.messages_ext as mx
import velkryn.methods.messages.messages_more as mm

_H = None
err, g, _now, _q, _exec, _ok = mm.err, mm.g, mm._now, mm._q, mm._exec, mm._ok
MAX_LIMIT = 100
TOPUP_STARS = (50, 100, 250, 500, 1000, 2500, 5000, 10000)
# Star giveaways (payments.getStarsGiveawayOptions): (stars to spend, boosts the channel gets for a year)
GIVEAWAY_TIERS = ((1000, 6), (2500, 15), (5000, 30), (10000, 60))
GIVEAWAY_WINNERS = (5, 10, 25, 50)          # allowed numbers of winners
GIVEAWAY_DEFAULT_TIER = 2500
GIVEAWAY_DEFAULT_WINNERS = 10
GIVEAWAY_MIN_PER_USER = 50                  # smallest prize one winner may get, in Stars
GIFT_STARS = (50, 100, 250, 500, 1000, 2500)
PREMIUM_MONTHS = ((3, 1500), (6, 2500), (12, 4500))
CENTS_PER_STAR = 1.99


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS stars_balance (
            user_id INTEGER PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS stars_tx (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, user_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            date INTEGER NOT NULL, peer_id INTEGER NOT NULL DEFAULT 0, kind TEXT NOT NULL, title TEXT, description TEXT,
            payload BLOB, refunded INTEGER NOT NULL DEFAULT 0, is_refund INTEGER NOT NULL DEFAULT 0, charge_id TEXT);
        CREATE INDEX IF NOT EXISTS idx_stars_tx_user ON stars_tx(user_id, seq);
        CREATE INDEX IF NOT EXISTS idx_stars_tx_id ON stars_tx(user_id, id);
        CREATE TABLE IF NOT EXISTS payment_saved_info (
            user_id INTEGER PRIMARY KEY, info TEXT, has_credentials INTEGER NOT NULL DEFAULT 0);
    """)
    conn.commit()
    import velkryn.methods.payments.payments_ext as px
    px.init_tables(conn)
    import velkryn.methods.payments.payments_final as pf
    pf.init_tables(conn)
    import velkryn.methods.payments.gifts as gifts
    gifts.init_tables(conn)


# ------------------------------------------------------------------ ledger API (admin / other modules)
def balance_of(uid: int) -> int:
    r = _q("SELECT balance FROM stars_balance WHERE user_id=?", (uid,)).fetchone()
    return r[0] if r else 0


def _add(uid, amount, kind, peer_id=0, title=None, description=None, payload=None, tx_id=None, charge_id=None,
         is_refund=False, meta=None) -> str:
    if amount < 0 and not is_refund and balance_of(uid) + amount < 0:
        # defence in depth: callers check the balance first, but a ledger debit must never drive it below zero
        raise ValueError("INSUFFICIENT_STARS")
    _exec("INSERT INTO stars_balance (user_id, balance) VALUES (?,?) "
          "ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance", (uid, amount))
    tx_id = tx_id or secrets.token_hex(12)
    _exec("INSERT INTO stars_tx (id, user_id, amount, date, peer_id, kind, title, description, payload, is_refund, "
          "charge_id, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
          (tx_id, uid, amount, _now(), peer_id, kind, title, description, payload, 1 if is_refund else 0, charge_id, meta))
    return tx_id


def account_for(me: dict, peer) -> dict | None:
    """Ledger account addressed by an InputPeer: yourself, a bot you own, or a channel you administer. None otherwise
    (foreign users' balances / transactions are never readable)."""
    if peer is None or getattr(peer, "_", "") == "inputPeerSelf":
        return me
    r = _H.resolve_input_peer(peer, me) if _H is not None else None
    if r is None:
        return None
    if r[0] == "chat" and r[1]["kind"] == "broadcast":
        c = r[1]
        return {"id": -c["id"], "channel": True} if (c["creator_id"] == me["id"] or db.is_chat_admin(c["id"], me["id"])) else None
    if r[0] != "user":
        return None
    u = r[1]
    if u["id"] == me["id"]:
        return u
    import velkryn.methods.bots.bots as bots
    return u if u.get("bot") and bots.get_bot_owner(u["id"]) == me["id"] else None


def shown_gifts_count(uid: int) -> int:
    """Gifts on a user's profile (saved, not hidden) - the number userFull.stargifts_count shows."""
    r = _q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND unsaved=0", (uid,)).fetchone()
    return r[0] if r else 0


def credit_stars(uid: int, amount: int, title: str = "Top-up") -> str:
    """Add Stars to an account (operator-approved top-up). Returns the transaction id."""
    if amount <= 0 or db.get_user(uid) is None:
        raise ValueError("bad amount / user")
    return _add(uid, amount, "topup", title=title)


def record_charge(user_id: int, bot_id: int, stars: int, title: str = "", description: str = "",
                  payload: bytes | None = None) -> str:
    """User pays a bot: debit the user, credit the bot. Returns the charge id (what refundStarsCharge takes)."""
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot") or stars <= 0:
        raise ValueError("bad charge")
    if balance_of(user_id) < stars:
        raise ValueError("BALANCE_TOO_LOW")
    cid = secrets.token_hex(12)
    _add(user_id, -stars, "charge", bot_id, title, description, payload, tx_id=cid, charge_id=cid)
    _add(bot_id, stars, "charge", user_id, title, description, payload, tx_id=cid, charge_id=cid)
    return cid


# ------------------------------------------------------------------ TL helpers
def _amount(v: int) -> TL:
    return TL.from_dict({"_": "starsAmount", "amount": v, "nanos": 0})


def _tx_tl(r) -> TL:
    if r["kind"] == "topup":
        peer = {"_": "starsTransactionPeerPremiumBot"}
    elif r["kind"] == "withdrawal":
        peer = {"_": "starsTransactionPeerFragment"}
    elif r["kind"] == "topup_store":
        try:
            store = json.loads(r["meta"] or "{}").get("store")
        except (TypeError, ValueError):
            store = None
        peer = {"_": "starsTransactionPeerPlayMarket" if store == "play" else "starsTransactionPeerAppStore"}
    elif r["peer_id"]:
        peer = {"_": "starsTransactionPeer", "peer": TL.from_dict({"_": "peerUser", "user_id": r["peer_id"]})}
    else:
        peer = {"_": "starsTransactionPeerUnsupported"}
    d = {"_": "starsTransaction", "id": r["id"] if not r["is_refund"] else r["id"] + "r", "amount": _amount(r["amount"]),
         "date": r["date"], "peer": TL.from_dict(peer), "refund": bool(r["is_refund"])}
    for k in ("title", "description"):
        if r[k]:
            d[k] = r[k]
    if r["payload"]:
        d["bot_payload"] = bytes(r["payload"])
    import velkryn.methods.payments.gifts as gifts
    d.update(gifts.tx_extra(r))
    return TL.from_dict(d)


def _channel_ids(rows) -> list[int]:
    out = []
    for r in rows or []:
        try:
            cid = json.loads(r["meta"] or "{}").get("peer_channel")
        except (TypeError, ValueError):
            cid = None
        if cid and cid not in out:
            out.append(cid)
    return out


def _card_title(n: str) -> str:
    if n[0] == "4":
        return "Visa"
    if n[:2] in ("34", "37"):
        return "American Express"
    if n[:2] == "22":
        return "Mir"
    if n[:2] in ("51", "52", "53", "54", "55") or n[0] == "2":
        return "Mastercard"
    if n[:2] == "62":
        return "UnionPay"
    return "Bank card"


def _luhn(n: str) -> bool:
    s = 0
    for i, ch in enumerate(reversed(n)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        s += d
    return s % 10 == 0


def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    add = pilt.on_message
    import velkryn.methods.payments.gifts as _gifts
    _gifts.register(pilt, helpers)       # first, so its handlers answer before the older ones below

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def account_of(me, peer):
        """The account whose ledger is meant: yourself or a bot you own."""
        r = helpers.resolve_input_peer(peer, me)
        if r is not None and r[0] == "chat" and r[1]["kind"] == "broadcast":
            c = r[1]          # a channel's Stars (paid media income): account -channel_id, for its creator / admins
            return {"id": -c["id"], "channel": True} if (c["creator_id"] == me["id"] or db.is_chat_admin(c["id"], me["id"])) else None
        if r is None or r[0] != "user":
            return None
        u = r[1]
        if u["id"] == me["id"]:
            return u
        import velkryn.methods.bots.bots as bots
        return u if u.get("bot") and bots.get_bot_owner(u["id"]) == me["id"] else None

    def status(me, acct, rows, next_offset=None, subs=None, subs_next=None, ton=False):
        # the TON wallet is empty here: a TON request gets a TON amount (the client reads the type) and no history
        bal = TL.from_dict({"_": "starsTonAmount", "amount": 0}) if ton else _amount(balance_of(acct["id"]))
        d = {"_": "payments.starsStatus", "balance": bal, "chats": [], "users": []}
        if rows is not None:
            d["history"] = [_tx_tl(r) for r in rows]
        sub_rows = subs or []
        if subs is not None:
            import velkryn.methods.payments.payments_ext as px
            d["subscriptions"] = px.subscriptions_tl(sub_rows)
            if subs_next is not None:
                d["subscriptions_next_offset"] = subs_next
            missing = sum(r["stars"] for r in sub_rows if r["missing_balance"])
            if missing:
                d["subscriptions_missing_balance"] = missing
        if next_offset is not None:
            d["next_offset"] = next_offset
        peers = {r["peer_id"] for r in rows or [] if r["peer_id"]}
        peers |= {r["bot_id"] for r in sub_rows}
        d["users"] = helpers.users_tl_for_ids(sorted(p for p in peers | {me["id"]} if p > 0), me)
        chs = [db.get_chat(c) for c in _channel_ids(rows)]
        d["chats"] = [TL.from_dict(helpers.chat_or_channel_tl(c, me["id"])) for c in chs if c is not None]
        return d

    def history(me, o, ids=None):
        acct = account_of(me, o.peer)
        if acct is None:
            return None, err(400, "PEER_ID_INVALID")
        sql, par = "SELECT * FROM stars_tx WHERE user_id=?", [acct["id"]]
        if ids is not None:
            sql += " AND id IN (%s)" % ",".join("?" * len(ids)) if ids else " AND 0"
            par += list(ids)
        if g(o, "inbound", False) and not g(o, "outbound", False):
            sql += " AND amount > 0"
        if g(o, "outbound", False) and not g(o, "inbound", False):
            sql += " AND amount < 0"
        sql += " ORDER BY seq " + ("ASC" if g(o, "ascending", False) else "DESC")
        off, lim = 0, MAX_LIMIT
        if ids is None:
            try:
                off = int(o.offset) if o.offset else 0
            except ValueError:
                return None, err(400, "OFFSET_INVALID")
            lim = max(1, min(o.limit or MAX_LIMIT, MAX_LIMIT))
        rows = _q(sql + " LIMIT ? OFFSET ?", (*par, lim + 1, off)).fetchall()
        more = len(rows) > lim
        return (acct, rows[:lim], str(off + lim) if more else None), None

    @add("payments.getStarsTransactions")
    async def get_stars_transactions(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        ton = bool(g(request.obj, "ton", False))
        r, e = history(me, request.obj)
        if e:
            return e
        acct, rows, nxt = r
        return status(me, acct, [] if ton else rows, None if ton else nxt, ton=ton)

    @add("payments.getStarsTransactionsByID")
    async def get_stars_transactions_by_id(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        ids = [i.id[:-1] if i.id.endswith("r") and g(i, "refund", False) else i.id for i in request.obj.id]
        if not ids:
            return status(me, me, [])
        r, e = history(me, request.obj, ids)
        if e:
            return e
        acct, rows, _ = r
        return status(me, acct, rows)

    @add("payments.getStarsSubscriptions")
    async def get_stars_subscriptions(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        acct = account_of(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        try:
            off = int(request.obj.offset) if request.obj.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        sql = "SELECT * FROM stars_subscriptions WHERE user_id=?"
        if g(request.obj, "missing_balance", False):
            sql += " AND missing_balance=1"
        rows = _q(sql + " ORDER BY until_date DESC, id", (acct["id"],)).fetchall()
        page = rows[off:off + 20]
        return status(me, acct, None, subs=page, subs_next=str(off + 20) if off + 20 < len(rows) else None)

    @add("payments.getStarsTopupOptions")
    async def get_topup(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.payments.store_receipts as sr
        out = []
        for s in TOPUP_STARS:
            d = {"_": "starsTopupOption", "extended": s >= 1000, "stars": s, "currency": "USD", "amount": round(s * CENTS_PER_STAR)}
            if sr.topup_product(s):
                d["store_product"] = sr.topup_product(s)
            out.append(TL.from_dict(d))
        return {"_": "vector", "data": out}

    @add("payments.getStarsGiftOptions")
    async def get_gift_options(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        uid = g(request.obj, "user_id", None)
        if uid is not None and helpers.resolve_input_user(uid, me) is None:
            return err(400, "USER_ID_INVALID")
        import velkryn.methods.payments.store_receipts as sr
        out = []
        for s in GIFT_STARS:
            d = {"_": "starsGiftOption", "extended": s >= 1000, "stars": s, "currency": "USD", "amount": round(s * CENTS_PER_STAR)}
            if sr.gift_product(s):
                d["store_product"] = sr.gift_product(s)
            out.append(TL.from_dict(d))
        return {"_": "vector", "data": out}

    @add("payments.getStarsGiveawayOptions")
    async def get_giveaway_options(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        out = []
        for stars, boosts in GIVEAWAY_TIERS:
            winners = [TL.from_dict({"_": "starsGiveawayWinnersOption", "default": n == GIVEAWAY_DEFAULT_WINNERS,
                                     "users": n, "per_user_stars": stars // n})
                       for n in GIVEAWAY_WINNERS if stars // n >= GIVEAWAY_MIN_PER_USER]
            import velkryn.methods.payments.store_receipts as sr
            od = {"_": "starsGiveawayOption", "extended": stars >= 5000, "default": stars == GIVEAWAY_DEFAULT_TIER,
                  "stars": stars, "yearly_boosts": boosts, "currency": "USD", "amount": round(stars * CENTS_PER_STAR),
                  "winners": winners}
            if sr.giveaway_product(stars):
                od["store_product"] = sr.giveaway_product(stars)
            out.append(TL.from_dict(od))
        return {"_": "vector", "data": out}

    @add("payments.getPremiumGiftCodeOptions")
    async def get_premium_options(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        from velkryn.methods.payments.gifts import PREMIUM_STARS
        out = [TL.from_dict({"_": "premiumGiftCodeOption", "users": 1, "months": m, "currency": "USD", "amount": a})
               for m, a in PREMIUM_MONTHS]
        out += [TL.from_dict({"_": "premiumGiftCodeOption", "users": 1, "months": m, "currency": "XTR",
                              "amount": PREMIUM_STARS[m]}) for m in sorted(PREMIUM_STARS)]
        return {"_": "vector", "data": out}

    @add("payments.canPurchaseStore")
    async def can_purchase_store(client, request, session_id):
        me, e = need(client)
        return e or _ok(True)

    @add("payments.refundStarsCharge")
    async def refund_stars_charge(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not me.get("bot"):
            return err(400, "USER_BOT_REQUIRED")
        user = helpers.resolve_input_user(request.obj.user_id, me)
        if user is None or user.get("bot"):
            return err(400, "USER_ID_INVALID")
        cid = request.obj.charge_id or ""
        row = _q("SELECT * FROM stars_tx WHERE user_id=? AND id=? AND kind='charge' AND amount<0 AND peer_id=?",
                 (user["id"], cid, me["id"])).fetchone()
        if row is None:
            return err(400, "CHARGE_ID_INVALID")
        if row["refunded"]:
            return err(400, "CHARGE_ALREADY_REFUNDED")
        amt = -row["amount"]
        if balance_of(me["id"]) < amt:      # бот уже потратил Stars: возврат не должен уводить баланс в минус (чеканка Stars)
            return err(400, "BOT_BALANCE_TOO_LOW")
        _exec("UPDATE stars_tx SET refunded=1 WHERE charge_id=? AND kind='charge'", (cid,))
        _add(user["id"], amt, "refund", me["id"], row["title"], row["description"], tx_id=cid, charge_id=cid, is_refund=True)
        _add(me["id"], -amt, "refund", user["id"], row["title"], row["description"], tx_id=cid, charge_id=cid, is_refund=True)
        return mx._empty_updates()

    # ---- saved info / cards
    @add("payments.getSavedInfo")
    async def get_saved_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = _q("SELECT * FROM payment_saved_info WHERE user_id=?", (me["id"],)).fetchone()
        d = {"_": "payments.savedInfo", "has_saved_credentials": bool(r and r["has_credentials"])}
        if r and r["info"]:
            d["saved_info"] = TL.from_dict(json.loads(r["info"]))
        return d

    @add("payments.clearSavedInfo")
    async def clear_saved_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        if g(o, "info", False):
            _exec("UPDATE payment_saved_info SET info=NULL WHERE user_id=?", (me["id"],))
        if g(o, "credentials", False):
            _exec("UPDATE payment_saved_info SET has_credentials=0 WHERE user_id=?", (me["id"],))
        return _ok()

    @add("payments.getBankCardData")
    async def get_bank_card_data(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        n = "".join(request.obj.number.split())
        if not n.isdigit() or not 12 <= len(n) <= 19 or not _luhn(n):
            return err(400, "CARD_NUMBER_INVALID")
        return {"_": "payments.bankCardData", "title": _card_title(n), "open_urls": []}

    # ---- star-ref
    @add("payments.getSuggestedStarRefBots")
    async def get_suggested(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        if account_of(me, o.peer) is None:
            return err(400, "PEER_ID_INVALID")
        import velkryn.methods.bots.bots as bots
        try:
            off = int(o.offset) if o.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        lim = max(1, min(o.limit or 20, 100))
        rows = _q("SELECT b.bot_id FROM bot_star_ref b JOIN users u ON u.id=b.bot_id WHERE b.commission_permille>0 "
                  "AND (b.end_date IS NULL OR b.end_date>?) AND u.deleted=0 ORDER BY b.commission_permille DESC, "
                  "b.start_date DESC, b.bot_id", (_now(),)).fetchall() if not g(o, "order_by_date", False) else \
               _q("SELECT b.bot_id FROM bot_star_ref b JOIN users u ON u.id=b.bot_id WHERE b.commission_permille>0 "
                  "AND (b.end_date IS NULL OR b.end_date>?) AND u.deleted=0 ORDER BY b.start_date DESC, b.bot_id",
                  (_now(),)).fetchall()
        page = [r[0] for r in rows[off:off + lim]]
        d = {"_": "payments.suggestedStarRefBots", "count": len(rows),
             "suggested_bots": [bots._starref_tl(bots._starref_row(b)) for b in page],
             "users": helpers.users_tl_for_ids(page, me)}
        if off + lim < len(rows):
            d["next_offset"] = str(off + lim)
        return d

    @add("payments.getConnectedStarRefBots")
    async def get_connected(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = account_of(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        import velkryn.methods.payments.payments_ext as px
        total = _q("SELECT COUNT(*) FROM starref_connections WHERE owner_id=?", (acct["id"],)).fetchone()[0]
        sql, par = "SELECT * FROM starref_connections WHERE owner_id=?", [acct["id"]]
        link = _q("SELECT id FROM starref_connections WHERE owner_id=? AND slug=?",
                  (acct["id"], (g(o, "offset_link", "") or "").rsplit("=", 1)[-1])).fetchone() if g(o, "offset_link", None) else None
        if link is not None:
            sql += " AND id<?"; par.append(link[0])
        elif g(o, "offset_date", None):
            sql += " AND date<?"; par.append(o.offset_date)
        rows = _q(sql + " ORDER BY id DESC LIMIT ?", (*par, max(1, min(o.limit or 20, 100)))).fetchall()
        return {"_": "payments.connectedStarRefBots", "count": total, "connected_bots": px.connected_tl(rows),
                "users": helpers.users_tl_for_ids(sorted({r["bot_id"] for r in rows}), me)}

    @add("payments.getConnectedStarRefBot")
    async def get_connected_one(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        acct = account_of(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        bot = helpers.resolve_input_user(request.obj.bot, me)
        if bot is None:
            return err(400, "BOT_INVALID")
        import velkryn.methods.payments.payments_ext as px
        row = _q("SELECT * FROM starref_connections WHERE owner_id=? AND bot_id=? ORDER BY revoked, id DESC",
                 (acct["id"], bot["id"])).fetchone()
        return {"_": "payments.connectedStarRefBots", "count": 1 if row else 0,
                "connected_bots": px.connected_tl([row]) if row else [],
                "users": helpers.users_tl_for_ids([bot["id"]], me) if row else []}

    import velkryn.methods.payments.payments_ext as _px
    _px.register(pilt, helpers)
    import velkryn.methods.payments.payments_final as _pf
    _pf.register(pilt, helpers)
    import velkryn.methods.payments.giveaways as _gw
    _gw.register(pilt, helpers)
    import velkryn.methods.payments.store_receipts as _sr
    _sr.register(pilt, helpers)
    import velkryn.methods.payments.paid_media as _pm
    _pm.register(pilt, helpers)
