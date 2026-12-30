"""Gift offers and gift auctions (payments.sendStarGiftOffer / resolveStarGiftOffer, getStarGiftAuctionState,
getStarGiftActiveAuctions, getStarGiftAuctionAcquiredGifts, inputInvoiceStarGiftAuctionBid).

OFFERS  A buyer offers Stars for somebody's unique gift.  The Stars are held (debited) at once.  The owner accepts
        (the gift moves, the owner gets SELLER_PERMILLE of the price) or declines; an offer that nobody answers
        expires and the Stars go back.  Both sides see a service message that is edited as the offer changes.

AUCTIONS  ``create_auction(gift_id, gifts_per_round, rounds, round_seconds, min_bid)`` turns a catalogue gift into an
        auction (it can no longer be bought directly).  One bid per user (it can only be raised; the difference is
        held).  At the end of every round the top ``gifts_per_round`` bids win a gift each (the bid is spent); the rest
        stay in for the next round; after the last round the remaining bids are returned.  Settlement runs lazily on
        every auction call and from a background task.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets

import velkryn.db as db
from velkryn.tl import TL
import velkryn.methods.payments.payments as pay
import velkryn.methods.payments.gifts as gifts

err, g, _now, _q, _exec = pay.err, pay.g, pay._now, pay._q, pay._exec
log = logging.getLogger(__name__)

OFFER_DEFAULT_SECS = 86400
OFFER_MIN_SECS = 60
OFFER_MAX_SECS = 7 * 86400
_H = None
_PILT = None


# ------------------------------------------------------------------ schema / operator API
def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS gift_offers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, saved_id INTEGER NOT NULL, gift_id INTEGER NOT NULL,
            slug TEXT NOT NULL, buyer_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, price INTEGER NOT NULL,
            expires INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', msg_id INTEGER, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS gift_auctions (
            gift_id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, start_date INTEGER NOT NULL, round_len INTEGER NOT NULL,
            total_rounds INTEGER NOT NULL, per_round INTEGER NOT NULL, min_bid INTEGER NOT NULL, settled INTEGER NOT NULL DEFAULT 0,
            gifts_left INTEGER NOT NULL, last_num INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active');
        CREATE TABLE IF NOT EXISTS gift_auction_bids (
            gift_id INTEGER NOT NULL, user_id INTEGER NOT NULL, amount INTEGER NOT NULL, date INTEGER NOT NULL,
            peer_id INTEGER NOT NULL, hide_name INTEGER NOT NULL DEFAULT 0, message TEXT, returned INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (gift_id, user_id));
        CREATE TABLE IF NOT EXISTS gift_auction_awards (
            id INTEGER PRIMARY KEY AUTOINCREMENT, gift_id INTEGER NOT NULL, user_id INTEGER NOT NULL, peer_id INTEGER NOT NULL,
            date INTEGER NOT NULL, bid_amount INTEGER NOT NULL, round INTEGER NOT NULL, pos INTEGER NOT NULL,
            name_hidden INTEGER NOT NULL DEFAULT 0, message TEXT, gift_num INTEGER NOT NULL);
    """)
    conn.commit()


def create_auction(gift_id: int, *, gifts_per_round: int = 1, rounds: int = 3, round_seconds: int = 3600,
                   min_bid: int = 50, start_in: int = 0) -> str:
    """Operator API: turn catalogue gift ``gift_id`` into an auction. Returns the auction slug."""
    r = gifts._gift(gift_id)
    if r is None or min(gifts_per_round, rounds, round_seconds, min_bid) <= 0:
        raise ValueError("bad auction")
    init_tables(db.get_conn())
    total = gifts_per_round * rounds
    slug = "auc" + secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")
    _exec("INSERT OR REPLACE INTO gift_auctions (gift_id, slug, start_date, round_len, total_rounds, per_round, min_bid, "
          "gifts_left) VALUES (?,?,?,?,?,?,?,?)", (gift_id, slug, _now() + start_in, round_seconds, rounds, gifts_per_round,
                                                  min_bid, total))
    _exec("UPDATE star_gifts SET total=?, remains=?, sold_out=0 WHERE id=?", (total, total, gift_id))
    return slug


def _auction(gid):
    return _q("SELECT * FROM gift_auctions WHERE gift_id=?", (gid,)).fetchone()


def is_auction(gid: int) -> bool:
    try:
        return _auction(gid) is not None
    except Exception:
        return False


def auction_fields(gid: int) -> dict:
    """Extra starGift fields for an auction gift."""
    a = _auction(gid)
    if a is None or a["status"] != "active":
        return {}
    return {"auction": True, "auction_slug": a["slug"], "gifts_per_round": a["per_round"],
            "auction_start_date": a["start_date"]}


# ------------------------------------------------------------------ push helpers
async def _push(helpers, row, edit_ids=()):
    """Deliver a service message (and edits of earlier ones) to both parties without a request/client."""
    a, b = row["from_user_id"], row["to_user_id"]
    for uid in {a, b}:
        u = db.get_user(uid)
        if u is None:
            continue
        ups = [TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, uid),
                             "pts": 0, "pts_count": 1})]
        for mid in edit_ids:
            m = db.get_message(mid)
            if m is not None:
                ups.append(TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(m, uid),
                                         "pts": 0, "pts_count": 1}))
        env = TL.from_dict(helpers.build_updates(ups, helpers.users_tl_for_ids({a, b}, u), [], _now()))
        try:
            await _PILT.push_to_users({uid}, env)
        except Exception:
            log.exception("gift_market push")


def _service(from_id, to_id, action_type, data):
    import velkryn.methods.messages.messages_ext as mx
    return mx._add_service(from_id, to_id, None, action_type, data)


# ------------------------------------------------------------------ offers
def _unique_row(slug):
    return _q("SELECT * FROM saved_gifts WHERE slug=? AND is_unique=1", (slug,)).fetchone()


def _offer(oid):
    return _q("SELECT * FROM gift_offers WHERE id=?", (oid,)).fetchone()


def create_offer(buyer: dict, owner_id: int, slug: str, price: int, duration: int) -> dict:
    row = _unique_row(slug)
    if row is None:
        raise gifts.GiftError("STARGIFT_SLUG_INVALID")
    if row["owner_id"] != owner_id:
        raise gifts.GiftError("PEER_ID_INVALID")
    if "withdrawn" in row.keys() and row["withdrawn"]:      # layer 232: NFT in the TON wallet
        raise gifts.GiftError("STARGIFT_WITHDRAWN")
    if owner_id == buyer["id"]:
        raise gifts.GiftError("USER_ID_INVALID")
    if db.is_blocked(owner_id, buyer["id"]):
        raise gifts.GiftError("USER_IS_BLOCKED")
    if price <= 0:
        raise gifts.GiftError("STARGIFT_RESELL_AMOUNT_INVALID")
    duration = max(OFFER_MIN_SECS, min(OFFER_MAX_SECS, duration or OFFER_DEFAULT_SECS))
    if pay.balance_of(buyer["id"]) < price:
        raise gifts.GiftError("BALANCE_TOO_LOW")
    pay._add(buyer["id"], -price, "gift_offer_hold", owner_id, row["slug"], meta=json.dumps({"slug": slug}))
    cur = _exec("INSERT INTO gift_offers (saved_id, gift_id, slug, buyer_id, owner_id, price, expires, date) "
                "VALUES (?,?,?,?,?,?,?,?)", (row["id"], row["gift_id"], slug, buyer["id"], owner_id, price,
                                              _now() + duration, _now()))
    return _offer(cur.lastrowid)


def _refund_offer(o, status):
    pay._add(o["buyer_id"], o["price"], "gift_offer_refund", o["owner_id"], o["slug"], meta=json.dumps({"slug": o["slug"]}))
    _exec("UPDATE gift_offers SET status=? WHERE id=?", (status, o["id"]))


def accept_offer(o):
    row = _saved(o["saved_id"])
    buyer = db.get_user(o["buyer_id"])
    if (row is None or not row["is_unique"] or row["owner_id"] != o["owner_id"] or buyer is None
            or ("withdrawn" in row.keys() and row["withdrawn"])):
        _refund_offer(o, "declined")
        raise gifts.GiftError("STARGIFT_NOT_FOUND")
    meta = json.dumps({"slug": o["slug"]})
    pay._add(o["owner_id"], o["price"] * gifts.SELLER_PERMILLE // 1000, "gift_resale_sell", o["buyer_id"], o["slug"], meta=meta)
    _exec("INSERT INTO gift_sales (gift_id, slug, stars, date) VALUES (?,?,?,?)", (o["gift_id"], o["slug"], o["price"], _now()))
    gifts._move(row, buyer, o["price"])
    _exec("UPDATE gift_offers SET status='accepted' WHERE id=?", (o["id"],))
    # other offers on the same gift are void now
    for other in _q("SELECT * FROM gift_offers WHERE saved_id=? AND status='pending'", (o["saved_id"],)).fetchall():
        _refund_offer(other, "declined")


def _saved(rid):
    return _q("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()


async def send_offer(client, helpers, me, request):
    o = request.obj
    r = helpers.resolve_input_peer(o.peer, me)
    if r is None or r[0] != "user":
        return err(400, "PEER_ID_INVALID")
    try:
        offer = create_offer(me, r[1]["id"], o.slug, int(getattr(o.price, "amount", 0)), int(g(o, "duration", 0) or 0))
    except gifts.GiftError as e:
        return err(400, str(e))
    row = _service(me["id"], r[1]["id"], "gift_offer", {"offer": offer["id"]})
    _exec("UPDATE gift_offers SET msg_id=? WHERE id=?", (row["id"], offer["id"]))
    ups = [TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                         "pts": 0, "pts_count": 1})]
    return await helpers.sync_updates(client, ups, helpers.users_tl_for_ids({me["id"], r[1]["id"]}, me), [], _now())


async def resolve_offer(client, helpers, me, request):
    o = request.obj
    offer = _q("SELECT * FROM gift_offers WHERE msg_id=?", (o.offer_msg_id,)).fetchone()
    if offer is None or offer["owner_id"] != me["id"]:
        return err(400, "MESSAGE_ID_INVALID")
    if offer["status"] != "pending":
        return err(400, "STARGIFT_OFFER_ALREADY_RESOLVED")
    if offer["expires"] <= _now():
        await expire_offers()
        return err(400, "STARGIFT_OFFER_EXPIRED")
    decline = bool(g(o, "decline", False))
    try:
        if decline:
            _refund_offer(offer, "declined")
        else:
            accept_offer(offer)
    except gifts.GiftError as e:
        return err(400, str(e))
    follow = _service(me["id"], offer["buyer_id"], "gift_offer_declined" if decline else "star_gift_unique",
                      {"offer": offer["id"], "expired": False} if decline else
                      {"row": offer["saved_id"], "from": me["id"], "transferred": True, "resale": offer["price"]})
    if not decline:
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (follow["id"], offer["saved_id"]))
    ups = [TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(follow, me["id"]),
                         "pts": 0, "pts_count": 1}),
           TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(db.get_message(offer["msg_id"]), me["id"]),
                         "pts": 0, "pts_count": 1})]
    return await helpers.sync_updates(client, ups, helpers.users_tl_for_ids({me["id"], offer["buyer_id"]}, me), [], _now())


async def expire_offers() -> None:
    for o in _q("SELECT * FROM gift_offers WHERE status='pending' AND expires<=?", (_now(),)).fetchall():
        _refund_offer(o, "expired")
        row = _service(o["owner_id"], o["buyer_id"], "gift_offer_declined", {"offer": o["id"], "expired": True})
        await _push(_H, row, edit_ids=[o["msg_id"]] if o["msg_id"] else ())


def offer_action_tl(action_type: str, d: dict):
    o = _offer(d["offer"])
    if o is None:
        return TL.from_dict({"_": "messageActionEmpty"})
    row = _saved(o["saved_id"])
    gift = gifts.gift_tl_for_row(row)
    price = TL.from_dict({"_": "starsAmount", "amount": o["price"], "nanos": 0})
    if action_type == "gift_offer":
        return TL.from_dict({"_": "messageActionStarGiftPurchaseOffer", "accepted": o["status"] == "accepted",
                             "declined": o["status"] in ("declined", "expired"), "gift": gift, "price": price,
                             "expires_at": o["expires"]})
    return TL.from_dict({"_": "messageActionStarGiftPurchaseOfferDeclined", "expired": bool(d.get("expired")),
                         "gift": gift, "price": price})


# ------------------------------------------------------------------ auctions: engine
def _bids(gid):
    return _q("SELECT * FROM gift_auction_bids WHERE gift_id=? AND returned=0 ORDER BY amount DESC, date ASC, user_id",
              (gid,)).fetchall()


def _award(a, rnd, pos, bid):
    """Give one gift of the auction to the bid's recipient (the bid itself is the payment)."""
    r = gifts._gift(a["gift_id"])
    _exec("UPDATE star_gifts SET remains=MAX(0, remains-1), sold_out=CASE WHEN remains-1<=0 THEN 1 ELSE sold_out END, "
          "first_sale_date=COALESCE(first_sale_date, ?), last_sale_date=? WHERE id=?", (_now(), _now(), a["gift_id"]))
    num = a["last_num"] + 1
    _exec("UPDATE gift_auctions SET last_num=?, gifts_left=gifts_left-1, version=version+1 WHERE gift_id=?", (num, a["gift_id"]))
    cur = _exec(
        "INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, message, name_hidden, convert_stars, "
        "upgrade_stars, can_upgrade, limited, upgrade_paid, prepaid_hash, paid_stars) VALUES (?,?,?,?,?,0,?,?,?,?,?,1,0,?,?)",
        (bid["peer_id"], bid["user_id"], _now(), json.dumps({"gift_id": a["gift_id"]}), a["gift_id"], bid["message"],
         bid["hide_name"], r["convert_stars"], r["upgrade_stars"], 1 if r["upgrade_stars"] else 0,
         secrets.token_urlsafe(9) if r["upgrade_stars"] else None, bid["amount"]))
    _exec("INSERT INTO gift_auction_awards (gift_id, user_id, peer_id, date, bid_amount, round, pos, name_hidden, message, gift_num) "
          "VALUES (?,?,?,?,?,?,?,?,?,?)", (a["gift_id"], bid["user_id"], bid["peer_id"], _now(), bid["amount"], rnd, pos,
                                            bid["hide_name"], bid["message"], num))
    _exec("DELETE FROM gift_auction_bids WHERE gift_id=? AND user_id=?", (a["gift_id"], bid["user_id"]))
    return cur.lastrowid


def settle(gid: int) -> list:
    """Run every round that is due. Returns the saved_gifts row ids awarded (to be announced)."""
    awarded = []
    a = _auction(gid)
    while a is not None and a["status"] == "active":
        due = min(a["total_rounds"], max(0, (_now() - a["start_date"]) // a["round_len"]))
        if a["settled"] >= due:
            break
        rnd = a["settled"] + 1
        winners = _bids(gid)[:min(a["per_round"], a["gifts_left"])]
        for pos, bid in enumerate(winners, 1):
            awarded.append(_award(a, rnd, pos, bid))
            a = _auction(gid)
        _exec("UPDATE gift_auctions SET settled=?, version=version+1 WHERE gift_id=?", (rnd, gid))
        a = _auction(gid)
        if a["settled"] >= a["total_rounds"] or a["gifts_left"] <= 0:
            for bid in _bids(gid):
                pay._add(bid["user_id"], bid["amount"], "gift_auction_refund", 0, gifts._gift(gid)["title"],
                         meta=json.dumps({"gift_id": gid}))
                _exec("UPDATE gift_auction_bids SET returned=1 WHERE gift_id=? AND user_id=?", (gid, bid["user_id"]))
            _exec("UPDATE gift_auctions SET status='finished', version=version+1 WHERE gift_id=?", (gid,))
            _exec("UPDATE star_gifts SET sold_out=1, remains=0 WHERE id=? AND remains<=0", (gid,))
            a = _auction(gid)
    return awarded


def place_bid(me: dict, gid: int, amount: int, to_id: int, hide_name: bool, message: str | None, update: bool) -> None:
    a = _auction(gid)
    if a is None:
        raise gifts.GiftError("STARGIFT_AUCTION_INVALID")
    settle(gid)
    a = _auction(gid)
    if a["status"] != "active" or _now() < a["start_date"]:
        raise gifts.GiftError("STARGIFT_AUCTION_INVALID")
    to = db.get_user(to_id)
    if to is None or to.get("bot") or to.get("deleted"):
        raise gifts.GiftError("USER_ID_INVALID")
    if to_id != me["id"] and db.is_blocked(to_id, me["id"]):      # подарок аукциона не доставляется тому, кто заблокировал ставящего
        raise gifts.GiftError("USER_IS_BLOCKED")
    mine = _q("SELECT * FROM gift_auction_bids WHERE gift_id=? AND user_id=? AND returned=0", (gid, me["id"])).fetchone()
    if mine is not None and not update:
        raise gifts.GiftError("STARGIFT_AUCTION_BID_EXISTS")
    if mine is None and update:
        raise gifts.GiftError("STARGIFT_AUCTION_BID_INVALID")
    if amount < a["min_bid"] or (mine is not None and amount <= mine["amount"]):
        raise gifts.GiftError("STARGIFT_AUCTION_BID_TOO_SMALL")
    diff = amount - (mine["amount"] if mine else 0)
    if pay.balance_of(me["id"]) < diff:
        raise gifts.GiftError("BALANCE_TOO_LOW")
    pay._add(me["id"], -diff, "gift_auction_bid", to_id, gifts._gift(gid)["title"], meta=json.dumps({"gift_id": gid}))
    _exec("INSERT INTO gift_auction_bids (gift_id, user_id, amount, date, peer_id, hide_name, message) VALUES (?,?,?,?,?,?,?) "
          "ON CONFLICT(gift_id, user_id) DO UPDATE SET amount=excluded.amount, date=excluded.date, peer_id=excluded.peer_id, "
          "hide_name=excluded.hide_name, message=excluded.message",
          (gid, me["id"], amount, _now(), to_id, int(hide_name), (message or "").strip()[:gifts.MAX_MESSAGE] or None))
    _exec("UPDATE gift_auctions SET version=version+1 WHERE gift_id=?", (gid,))


def _award_data(saved_id):
    row = _saved(saved_id)
    return {"row": row["id"], "gift_id": row["gift_id"], "from": row["from_id"], "to": row["owner_id"],
            "name_hidden": bool(row["name_hidden"]), "message": row["message"], "convert_stars": row["convert_stars"],
            "upgrade_stars": row["upgrade_stars"], "prepaid_upgrade": False, "prepaid_hash": row["prepaid_hash"],
            "entities": []}


async def announce(saved_ids) -> None:
    for sid in saved_ids:
        row = _saved(sid)
        if row is None:
            continue
        msg = _service(row["from_id"], row["owner_id"], "star_gift", _award_data(sid))
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], sid))
        await _push(_H, msg)


async def settle_all() -> None:
    for a in _q("SELECT gift_id FROM gift_auctions WHERE status='active'").fetchall():
        await announce(settle(a["gift_id"]))


# ------------------------------------------------------------------ auctions: TL
def _resolve(auction_input):
    t = getattr(auction_input, "_", "")
    if t == "inputStarGiftAuction":
        return _auction(auction_input.gift_id)
    if t == "inputStarGiftAuctionSlug":
        return _q("SELECT * FROM gift_auctions WHERE slug=?", (auction_input.slug,)).fetchone()
    return None


def _user_state(a, me):
    mine = _q("SELECT * FROM gift_auction_bids WHERE gift_id=? AND user_id=?", (a["gift_id"], me["id"])).fetchone()
    got = _q("SELECT COUNT(*) FROM gift_auction_awards WHERE gift_id=? AND user_id=?", (a["gift_id"], me["id"])).fetchone()[0]
    d = {"_": "starGiftAuctionUserState", "acquired_count": got}
    if mine is not None and not mine["returned"]:
        d.update({"bid_amount": mine["amount"], "bid_date": mine["date"], "min_bid_amount": mine["amount"] + 1,
                  "bid_peer": TL.from_dict({"_": "peerUser", "user_id": mine["peer_id"]})})
    elif mine is not None:
        d["returned"] = True
    return TL.from_dict(d)


def _state_tl(a):
    start, end = a["start_date"], a["start_date"] + a["round_len"] * a["total_rounds"]
    if a["status"] != "active":
        avg = _q("SELECT COALESCE(AVG(bid_amount), 0) FROM gift_auction_awards WHERE gift_id=?", (a["gift_id"],)).fetchone()[0]
        return TL.from_dict({"_": "starGiftAuctionStateFinished", "start_date": start, "end_date": end,
                             "average_price": int(avg)})
    bids = _bids(a["gift_id"])
    cur = min(a["total_rounds"], max(0, (_now() - a["start_date"]) // a["round_len"]) + 1)
    return TL.from_dict({
        "_": "starGiftAuctionState", "version": a["version"], "start_date": start, "end_date": end,
        "min_bid_amount": a["min_bid"],
        "bid_levels": [TL.from_dict({"_": "auctionBidLevel", "pos": i, "amount": b["amount"], "date": b["date"]})
                       for i, b in enumerate(bids[:20], 1)],
        "top_bidders": [b["user_id"] for b in bids[:3]],
        "next_round_at": a["start_date"] + a["round_len"] * cur, "last_gift_num": a["last_num"],
        "gifts_left": a["gifts_left"], "current_round": cur, "total_rounds": a["total_rounds"],
        "rounds": [TL.from_dict({"_": "starGiftAuctionRound", "num": i, "duration": a["round_len"]})
                   for i in range(1, a["total_rounds"] + 1)]})


def _gift_for(a):
    r = gifts._gift(a["gift_id"])
    return gifts.gift_tl(r)


async def auction_state(helpers, me, request):
    a = _resolve(request.obj.auction)
    if a is None:
        return err(400, "STARGIFT_AUCTION_INVALID")
    await announce(settle(a["gift_id"]))
    a = _auction(a["gift_id"])
    top = [b["user_id"] for b in _bids(a["gift_id"])[:3]] if a["status"] == "active" else []
    return {"_": "payments.starGiftAuctionState", "gift": _gift_for(a), "state": _state_tl(a),
            "user_state": _user_state(a, me), "timeout": 30,
            "users": helpers.users_tl_for_ids({me["id"], *top}, me), "chats": []}


async def active_auctions(helpers, me):
    await settle_all()
    rows = _q("SELECT a.* FROM gift_auctions a JOIN gift_auction_bids b ON b.gift_id=a.gift_id "
              "WHERE a.status='active' AND b.user_id=? AND b.returned=0", (me["id"],)).fetchall()
    out, ids = [], {me["id"]}
    for a in rows:
        ids |= {b["user_id"] for b in _bids(a["gift_id"])[:3]}
        out.append(TL.from_dict({"_": "starGiftActiveAuctionState", "gift": _gift_for(a), "state": _state_tl(a),
                                 "user_state": _user_state(a, me)}))
    return {"_": "payments.starGiftActiveAuctions", "auctions": out, "users": helpers.users_tl_for_ids(ids, me), "chats": []}


def acquired(helpers, me, gift_id):
    rows = _q("SELECT * FROM gift_auction_awards WHERE gift_id=? AND user_id=? ORDER BY id", (gift_id, me["id"])).fetchall()
    gl = []
    for r in rows:
        d = {"_": "starGiftAuctionAcquiredGift", "name_hidden": bool(r["name_hidden"]),
             "peer": TL.from_dict({"_": "peerUser", "user_id": r["peer_id"]}), "date": r["date"],
             "bid_amount": r["bid_amount"], "round": r["round"], "pos": r["pos"], "gift_num": r["gift_num"]}
        if r["message"]:
            d["message"] = TL.from_dict({"_": "textWithEntities", "text": r["message"], "entities": []})
        gl.append(TL.from_dict(d))
    ids = {me["id"], *(r["peer_id"] for r in rows)}
    return {"_": "payments.starGiftAuctionAcquiredGifts", "gifts": gl, "users": helpers.users_tl_for_ids(ids, me), "chats": []}


# ------------------------------------------------------------------ invoice hook (used by gifts.invoice_spec)
def bid_spec(helpers, me, inv):
    """inputInvoiceStarGiftAuctionBid -> (spec, prices) / (None, error)."""
    a = _auction(inv.gift_id)
    if a is None:
        return None, "STARGIFT_AUCTION_INVALID"
    peer = g(inv, "peer", None)
    to_id = me["id"]
    if peer is not None:
        r = helpers.resolve_input_peer(peer, me)
        if r is None or r[0] != "user":
            return None, "PEER_ID_INVALID"
        to_id = r[1]["id"]
        if to_id != me["id"] and db.is_blocked(to_id, me["id"]):
            return None, "USER_IS_BLOCKED"
    msg = g(inv, "message", None)
    mine = _q("SELECT amount FROM gift_auction_bids WHERE gift_id=? AND user_id=? AND returned=0", (inv.gift_id, me["id"])).fetchone()
    spec = {"kind": "auction_bid", "gift_id": inv.gift_id, "amount": int(inv.bid_amount), "to": to_id,
            "hide_name": bool(g(inv, "hide_name", False)), "update": bool(g(inv, "update_bid", False)),
            "message": getattr(msg, "text", None) if msg is not None else None}
    return spec, [("Bid", int(inv.bid_amount) - (mine["amount"] if mine else 0))]


async def do_bid(helpers, me, spec):
    place_bid(me, spec["gift_id"], spec["amount"], spec["to"], spec["hide_name"], spec["message"], spec["update"])
    await announce(settle(spec["gift_id"]))
    import velkryn.methods.messages.messages_ext as mx
    return mx._empty_updates()


# ------------------------------------------------------------------ background
def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    init_tables(db.get_conn())

    async def loop():
        while True:
            await asyncio.sleep(30)
            try:
                await expire_offers()
                await settle_all()
            except Exception:
                log.exception("gift_market sweep")

    try:
        asyncio.get_running_loop().create_task(loop())
    except RuntimeError:
        pass
