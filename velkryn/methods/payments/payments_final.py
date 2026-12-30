"""payments.* part 3 (23 methods): payment forms for Stars invoices, gift codes, giveaways, gift upgrade / transfer /
resale / offers / crafting, auctions.  Together with payments.py and payments_ext.py every payments.* method of the
schema has a handler.

  invoices      exportInvoice (bot, XTR only -> https://t.me/$slug), getPaymentForm, validateRequestedInfo,
                sendPaymentForm, sendStarsForm (real: charges the Stars ledger, user -> bot), getPaymentReceipt
  gift codes    checkGiftCode, applyGiftCode (codes are created with ``create_gift_code``)
  giveaways     getGiveawayInfo, launchPrepaidGiveaway (giveaways.py)
  saved gifts   craftStarGift, getCraftStarGifts, getStarGiftWithdrawalUrl, sendStarGiftOffer, resolveStarGiftOffer
                (transfer / price / upgrade / previews / value info: gifts.py)
  auctions      getStarGiftAuctionState, getStarGiftAuctionAcquiredGifts (gift_market.py)

Only Stars (currency XTR) can be paid, or a Google Play / App Store receipt (Google Pay / Apple Pay credentials, see
store_receipts.py); bank cards are not available (PAYMENT_PROVIDER_INVALID).  Gift invoices
(send / upgrade / transfer / resale / premium for Stars) are handled first by gifts.py; this module takes the rest.
Crafting: gifts.craft_gifts.  Not done: Fragment withdrawal.  Offers and auctions: gift_market.py.
"""
from __future__ import annotations

import json
import secrets

from loguru import logger

from velkryn.tl import TL
import velkryn.methods.premium.premium as premium
import velkryn.db as db
import velkryn.methods.payments.payments as pay

err, g, _now, _q, _exec, _ok = pay.err, pay.g, pay._now, pay._q, pay._exec, pay._ok
MAX_TITLE = 32
MAX_DESC = 255
MAX_LIMIT = 100


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS payment_invoices (
            slug TEXT PRIMARY KEY, bot_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            stars INTEGER NOT NULL, payload BLOB, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS payment_forms (
            form_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, slug TEXT NOT NULL, date INTEGER NOT NULL,
            paid INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS gift_codes (
            slug TEXT PRIMARY KEY, from_id INTEGER, days INTEGER NOT NULL, date INTEGER NOT NULL,
            used_by INTEGER, used_date INTEGER);
    """)
    conn.commit()
    import velkryn.methods.premium.premium as premium
    premium.init_tables(conn)
    import velkryn.methods.payments.gift_market as gift_market
    gift_market.init_tables(conn)
    import velkryn.methods.payments.giveaways as giveaways
    giveaways.init_tables(conn)
    import velkryn.methods.payments.store_receipts as store_receipts
    store_receipts.init_tables(conn)
    import velkryn.methods.payments.paid_media as paid_media
    paid_media.init_tables(conn)


def create_gift_code(days: int = 90, from_id: int | None = None) -> str:
    """Operator API: make a Premium gift code (checkGiftCode / applyGiftCode work on it). Returns the slug."""
    if days <= 0:
        raise ValueError("bad days")
    slug = secrets.token_urlsafe(12)
    _exec("INSERT INTO gift_codes (slug, from_id, days, date) VALUES (?,?,?,?)", (slug, from_id, days, _now()))
    return slug


def _empty_updates() -> TL:
    import velkryn.methods.messages.messages_ext as mx
    return mx._empty_updates()


def months_from_receipt(data) -> int:
    """Subscription length from a store receipt / product id (1 month by default)."""
    t = str(data or "").lower()
    if any(k in t for k in ("annual", "year", "12m", "12_", "_12", "12 ")):
        return 12
    if any(k in t for k in ("semi", "6m", "6_", "_6", "half")):
        return 6
    return 1


def _i64() -> int:
    return secrets.randbits(63) or 1


def register(pilt, helpers) -> None:
    add = pilt.on_message

    async def premium_updates(client, me, also=()):
        """`updates` for the caller: fresh user objects (premium flag) + updateUser; pushed to the other sessions too."""
        ids = [me["id"], *also]
        users = helpers.users_tl_for_ids(ids, me)
        ups = [TL.from_dict({"_": "updateUser", "user_id": i}) for i in ids]
        env = TL.from_dict({"_": "updates", "updates": ups, "users": users, "chats": [],
                            "date": _now(), "seq": 0})
        try:
            await client.server.push_to_users({me["id"]}, env, exclude_client=client, exclude_same_session=True)
            for uid in also:
                other = db.get_user(uid)
                if other is not None:
                    await client.server.push_to_users({uid}, TL.from_dict({
                        "_": "updates", "updates": [TL.from_dict({"_": "updateUser", "user_id": uid})],
                        "users": helpers.users_tl_for_ids([uid], other), "chats": [], "date": _now(), "seq": 0}),
                        exclude_client=None, exclude_same_session=False)
        except Exception:
            pass
        return env

    async def store_purchase(client, request, receipt_data):
        me, e = need(client)
        if e:
            return e
        p = request.obj.purpose
        t = getattr(p, "_", "")
        if t in ("inputStorePaymentStarsTopup", "inputStorePaymentStarsGift"):
            return await pilt.stars_store_purchase(client, request, receipt_data)
        if not receipt_data:
            return err(400, "RECEIPT_EMPTY")
        if t == "inputStorePaymentPremiumSubscription":
            premium.grant(me["id"], premium.months_to_days(months_from_receipt(receipt_data)))
            return await premium_updates(client, me)
        if t == "inputStorePaymentGiftPremium":
            r = helpers.resolve_input_user(p.user_id, me)
            if r is None:
                return err(400, "USER_ID_INVALID")
            premium.grant(r["id"], premium.months_to_days(months_from_receipt(receipt_data)))
            return await premium_updates(client, me, also=[r["id"]] if r["id"] != me["id"] else ())
        return None

    pilt.premium_store_purchase = store_purchase

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def saved_mine(me, isg):
        """InputSavedStarGift -> saved_gifts row of me (or of a bot I own); None otherwise."""
        import velkryn.methods.payments.payments_ext as px
        t = getattr(isg, "_", "")
        row = None
        if t == "inputSavedStarGiftUser":
            import velkryn.methods.bots.bots as _bots
            cands = (list(_q("SELECT * FROM saved_gifts WHERE msg_id=?", (isg.msg_id,)).fetchall())
                     + list(_q("SELECT * FROM saved_gifts WHERE msg_id IS NULL AND id=?", (isg.msg_id,)).fetchall()))
            for c_ in cands:
                if c_["owner_id"] == me["id"] or _bots.get_bot_owner(c_["owner_id"]) == me["id"]:
                    row = c_
                    break
        elif t == "inputSavedStarGiftChat":
            r = helpers.resolve_input_peer(isg.peer, me)
            if r is None or r[0] != "user":
                return None
            row = _q("SELECT * FROM saved_gifts WHERE id=? AND owner_id=?", (isg.saved_id, r[1]["id"])).fetchone()
        elif t == "inputSavedStarGiftSlug":
            row = _q("SELECT * FROM saved_gifts WHERE slug=?", (isg.slug,)).fetchone()
        if row is None:
            return None
        if "withdrawn" in row.keys() and row["withdrawn"]:      # layer 232: the gift lives in the TON wallet as an NFT
            return None
        import velkryn.methods.bots.bots as bots
        ok = row["owner_id"] == me["id"] or bots.get_bot_owner(row["owner_id"]) == me["id"]
        return row if ok else None

    # ------------------------------------------------------------------ invoices / payment forms
    @add("payments.exportInvoice")
    async def export_invoice(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not me.get("bot"):
            return err(400, "USER_BOT_REQUIRED")
        m = request.obj.invoice_media
        if getattr(m, "_", "") != "inputMediaInvoice":
            return err(400, "INVOICE_INVALID")
        inv = m.invoice
        title, desc = m.title or "", m.description or ""
        prices = list(getattr(inv, "prices", []) or [])
        if not title or len(title) > MAX_TITLE or len(desc) > MAX_DESC or not prices:
            return err(400, "INVOICE_INVALID")
        if getattr(inv, "currency", "") != "XTR":
            return err(400, "CURRENCY_INVALID")           # only Stars can be paid here
        if len(prices) != 1 or prices[0].amount <= 0:
            return err(400, "AMOUNT_INVALID")
        if not m.payload or len(m.payload) > 128:
            return err(400, "BOT_PAYLOAD_INVALID")
        slug = secrets.token_urlsafe(12)
        _exec("INSERT INTO payment_invoices (slug, bot_id, title, description, stars, payload, date) VALUES (?,?,?,?,?,?,?)",
              (slug, me["id"], title, desc, prices[0].amount, m.payload, _now()))
        return {"_": "payments.exportedInvoice", "url": f"https://t.me/${slug}"}

    def invoice_row(inv):
        t = getattr(inv, "_", "")
        if t == "inputInvoiceSlug":
            return _q("SELECT * FROM payment_invoices WHERE slug=?", (inv.slug,)).fetchone(), "INVOICE_SLUG_INVALID"
        if t == "inputInvoiceMessage":
            return None, "MESSAGE_ID_INVALID"             # invoice messages are not produced by this server
        return None, "INVOICE_INVALID"

    def stars_invoice_tl(r):
        return TL.from_dict({"_": "invoice", "currency": "XTR", "flags": 0, "prices": [
            TL.from_dict({"_": "labeledPrice", "label": r["title"], "amount": r["stars"]})]})

    @add("payments.getPaymentForm")
    async def get_payment_form(client, request, session_id):
        logger.info("payments.getPaymentForm: invoice={t} option={o}", t=getattr(request.obj.invoice, "_", "?"),
                    o=(getattr(getattr(request.obj.invoice, "option", None), "currency", None),
                       getattr(getattr(request.obj.invoice, "option", None), "months", None)))
        r = await pilt.gift_invoice_handlers["payments.getPaymentForm"](client, request, session_id)
        if r is not None:
            return r
        me, e = need(client)
        if e:
            return e
        row, bad = invoice_row(request.obj.invoice)
        if row is None:
            return err(400, bad)
        fid = _i64()
        _exec("INSERT INTO payment_forms (form_id, user_id, slug, date) VALUES (?,?,?,?)", (fid, me["id"], row["slug"], _now()))
        return {"_": "payments.paymentFormStars", "form_id": fid, "bot_id": row["bot_id"], "title": row["title"],
                "description": row["description"] or row["title"], "invoice": stars_invoice_tl(row),
                "users": helpers.users_tl_for_ids([row["bot_id"]], me)}

    @add("payments.validateRequestedInfo")
    async def validate_requested_info(client, request, session_id):
        r = await pilt.gift_invoice_handlers["payments.validateRequestedInfo"](client, request, session_id)
        if r is not None:
            return r
        me, e = need(client)
        if e:
            return e
        row, bad = invoice_row(request.obj.invoice)
        if row is None:
            return err(400, bad)
        return {"_": "payments.validatedRequestedInfo"}   # Stars invoices ask for no info and have no shipping

    def pay_form(me, form_id, invoice):
        f = _q("SELECT * FROM payment_forms WHERE form_id=? AND user_id=?", (form_id, me["id"])).fetchone()
        if f is None:
            return None, err(400, "FORM_ID_INVALID")
        row, bad = invoice_row(invoice)
        if row is None:
            return None, err(400, bad)
        if row["slug"] != f["slug"]:
            return None, err(400, "FORM_ID_INVALID")
        if f["paid"]:
            return None, err(400, "FORM_ALREADY_PAID")   # a form can be paid once
        if pay.balance_of(me["id"]) < row["stars"]:
            return None, err(400, "BALANCE_TOO_LOW")
        _exec("UPDATE payment_forms SET paid=1 WHERE form_id=?", (form_id,))
        pay.record_charge(me["id"], row["bot_id"], row["stars"], row["title"], row["description"], row["payload"])
        return row, None

    @add("payments.sendStarsForm")
    async def send_stars_form(client, request, session_id):
        logger.info("payments.sendStarsForm: form_id={f} invoice={t}", f=request.obj.form_id, t=getattr(request.obj.invoice, "_", "?"))
        r = await pilt.gift_invoice_handlers["payments.sendStarsForm"](client, request, session_id)
        if r is not None:
            return r
        me, e = need(client)
        if e:
            return e
        o = request.obj
        row, bad = pay_form(me, o.form_id, o.invoice)
        if bad:
            return bad
        return {"_": "payments.paymentResult", "updates": _empty_updates()}

    @add("payments.sendPaymentForm")
    async def send_payment_form(client, request, session_id):
        r = await pilt.gift_invoice_handlers["payments.sendPaymentForm"](client, request, session_id)
        if r is not None:
            return r
        me, e = need(client)
        if e:
            return e
        o = request.obj
        if g(o, "credentials") is not None and getattr(o.credentials, "_", "") not in ("inputPaymentCredentialsStars",):
            return err(400, "PAYMENT_PROVIDER_INVALID")   # cards / Apple Pay / Google Pay are not available
        row, bad = pay_form(me, o.form_id, o.invoice)
        if bad:
            return bad
        return {"_": "payments.paymentResult", "updates": _empty_updates()}

    @add("payments.getPaymentReceipt")
    async def get_payment_receipt(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if helpers.resolve_input_peer(request.obj.peer, me) is None:
            return err(400, "PEER_ID_INVALID")
        return err(400, "MESSAGE_ID_INVALID")             # no invoice messages -> no receipts

    # ------------------------------------------------------------------ gift codes / giveaways
    @add("payments.checkGiftCode")
    async def check_gift_code(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = _q("SELECT * FROM gift_codes WHERE slug=?", (request.obj.slug,)).fetchone()
        if r is None:
            return err(400, "GIFT_SLUG_INVALID")
        import velkryn.methods.payments.giveaways as gw
        d = gw.check_gift_code_fields(r, me)
        d["_"] = "payments.checkedGiftCode"
        return d

    @add("payments.applyGiftCode")
    async def apply_gift_code(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = _q("SELECT * FROM gift_codes WHERE slug=?", (request.obj.slug,)).fetchone()
        if r is None:
            return err(400, "GIFT_SLUG_INVALID")
        if r["used_by"]:
            return err(400, "GIFT_SLUG_EXPIRED")
        _c = db.get_conn()
        cur_ = _c.execute("UPDATE gift_codes SET used_by=?, used_date=? WHERE slug=? AND used_by IS NULL", (me["id"], _now(), r["slug"]))
        _c.commit()
        if cur_.rowcount == 0:
            return err(400, "GIFT_SLUG_EXPIRED")
        premium.grant(me["id"], r["days"])
        import velkryn.methods.payments.giveaways as gw
        gw.on_code_applied(r, me["id"])
        return await premium_updates(client, me)

    # ------------------------------------------------------------------ saved gifts
    @add("payments.craftStarGift")
    async def craft_star_gift(client, request, session_id):
        """Burn 1-4 unique gifts of one collection for a chance (25 % each) at a new one; see gifts.craft_gifts."""
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.payments.gifts as gifts
        items = list(request.obj.stargift or [])
        if not (gifts.CRAFT_MIN <= len(items) <= gifts.CRAFT_MAX):
            return err(400, "STARGIFT_CRAFT_INVALID")
        rows = [saved_mine(me, i) for i in items]
        if any(r is None for r in rows):
            return err(400, "SAVED_ID_INVALID")
        try:
            # burnt gifts vanish; success -> service message with the new gift, failure -> updateStarGiftCraftFail
            return await gifts.DO_CRAFT(client, me, rows)
        except gifts.GiftError as ex:
            return err(400, str(ex))

    @add("payments.getCraftStarGifts")
    async def get_craft_star_gifts(client, request, session_id):
        """The caller's unique gifts of collection ``gift_id`` that can be burnt (not listed for resale)."""
        me, e = need(client)
        if e:
            return e
        if not (1 <= request.obj.limit <= MAX_LIMIT):
            return err(400, "LIMIT_INVALID")
        import velkryn.methods.payments.gifts as gifts
        import velkryn.methods.payments.payments_ext as px
        rows = gifts.craftable_rows(me["id"], request.obj.gift_id)
        try:
            off = int(request.obj.offset or 0)
        except ValueError:
            return err(400, "OFFSET_INVALID")
        lim = request.obj.limit
        page = rows[max(off, 0):max(off, 0) + lim]
        nxt = str(off + lim) if off + lim < len(rows) else None
        return px.SAVED_RESULT(me, page, len(rows), nxt)

    @add("payments.getStarGiftWithdrawalUrl")
    async def get_gift_withdrawal_url(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = saved_mine(me, request.obj.stargift)
        if row is None:
            return err(400, "SAVED_ID_INVALID")
        if not row["is_unique"]:
            return err(400, "STARGIFT_NOT_UNIQUE")
        return err(400, "STARGIFT_WITHDRAWAL_UNAVAILABLE")   # no TON / Fragment here

    import velkryn.methods.payments.gift_market as market
    market.register(pilt, helpers)

    @add("payments.sendStarGiftOffer")
    async def send_star_gift_offer(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return await market.send_offer(client, helpers, me, request)

    @add("payments.resolveStarGiftOffer")
    async def resolve_star_gift_offer(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return await market.resolve_offer(client, helpers, me, request)

    # ------------------------------------------------------------------ auctions
    @add("payments.getStarGiftAuctionState")
    async def get_auction_state(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return await market.auction_state(helpers, me, request)

    @add("payments.getStarGiftAuctionAcquiredGifts")
    async def get_auction_acquired(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return market.acquired(helpers, me, request.obj.gift_id)
