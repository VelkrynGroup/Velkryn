"""payments.* part 2 (25 methods): saved Star Gifts, gift collections, star-ref connections, Stars subscriptions,
revenue stats and store purchases.  Builds on the Stars ledger in ``payments.py``.

  saved gifts   getSavedStarGifts, getSavedStarGift, saveStarGift, convertStarGift, toggleStarGiftsPinnedToTop,
                toggleChatStarGiftNotifications, getUniqueStarGift, getResaleStarGifts, checkCanSendGift,
                getStarGiftActiveAuctions   (convertStarGift, getUniqueStarGift, getResaleStarGifts, checkCanSendGift: gifts.py)
  collections   getStarGiftCollections, createStarGiftCollection, updateStarGiftCollection,
                reorderStarGiftCollections, deleteStarGiftCollection
  star-ref      connectStarRefBot, editConnectedStarRefBot  (+ getConnectedStarRefBot(s) in payments.py read them)
  subscriptions changeStarsSubscription, fulfillStarsSubscription, botCancelStarsSubscription
                (+ getStarsSubscriptions in payments.py lists them)
  revenue       getStarsRevenueStats (real, from the ledger), getStarsRevenueWithdrawalUrl, getStarsRevenueAdsAccountUrl
  store         assignAppStoreTransaction, assignPlayMarketTransaction (Google Play / App Store receipts: store_receipts.py)

Operator API: ``grant_saved_gift`` (put a gift TL into an account), ``create_subscription`` (user subscribes to a
bot: charges the first period).  Sending, converting, upgrading, transferring and reselling gifts, the shop and the
unique-gift look-ups are in gifts.py (its handlers are registered first and answer those methods).
Withdrawals: getStarsRevenueWithdrawalUrl debits the account and returns a signed link into the operator's payout
service (VELKRYN_PAYOUT_URL; without it the method answers STARS_WITHDRAWAL_UNAVAILABLE); payout_failed() gives the
Stars back, payout_done() closes the request. getStarsRevenueAdsAccountUrl returns VELKRYN_ADS_ACCOUNT_URL if set.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.payments.payments as pay

err, g, _now, _q, _exec, _ok = pay.err, pay.g, pay._now, pay._q, pay._exec, pay._ok
MAX_LIMIT = 100
MAX_PINNED = 6
MAX_COLLECTIONS = 15
MAX_COLLECTION_GIFTS = 1000
COLLECTION_TITLE_MAX = 12
SUBS_PAGE = 20
USD_PER_STAR = 0.013          # what a bot owner gets per Star (shown in revenue stats)
DAY = 86400
PAYOUT_MIN_STARS = int(os.environ.get("VELKRYN_PAYOUT_MIN_STARS", "1000"))


def payout_enabled() -> bool:
    return bool(os.environ.get("VELKRYN_PAYOUT_URL"))


def payout_failed(token: str) -> bool:
    """Operator API: the payout did not happen - give the held Stars back. True if a pending request was refunded."""
    r = _q("SELECT * FROM stars_withdrawals WHERE token=? AND status='pending'", (token,)).fetchone()
    if r is None:
        return False
    pay._add(r["account_id"], r["amount"], "withdrawal", title="Withdrawal returned", is_refund=True)
    _exec("UPDATE stars_withdrawals SET status='failed' WHERE token=?", (token,))
    return True


def payout_done(token: str) -> bool:
    """Operator API: the payout went through."""
    r = _q("SELECT 1 FROM stars_withdrawals WHERE token=? AND status='pending'", (token,)).fetchone()
    if r is None:
        return False
    _exec("UPDATE stars_withdrawals SET status='done' WHERE token=?", (token,))
    return True


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS saved_gifts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, from_id INTEGER, date INTEGER NOT NULL,
            gift TEXT NOT NULL, gift_id INTEGER NOT NULL DEFAULT 0, is_unique INTEGER NOT NULL DEFAULT 0, slug TEXT,
            message TEXT, name_hidden INTEGER NOT NULL DEFAULT 0, unsaved INTEGER NOT NULL DEFAULT 0,
            convert_stars INTEGER NOT NULL DEFAULT 0, upgrade_stars INTEGER NOT NULL DEFAULT 0,
            can_upgrade INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0, pin_order INTEGER NOT NULL DEFAULT 0,
            resell_stars INTEGER NOT NULL DEFAULT 0, limited INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_saved_gifts_owner ON saved_gifts(owner_id, date);
        CREATE INDEX IF NOT EXISTS idx_saved_gifts_slug ON saved_gifts(slug);
        CREATE INDEX IF NOT EXISTS idx_saved_gifts_gift ON saved_gifts(gift_id, is_unique, resell_stars);
        CREATE TABLE IF NOT EXISTS gift_collections (
            owner_id INTEGER NOT NULL, collection_id INTEGER NOT NULL, title TEXT NOT NULL, pos INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (owner_id, collection_id));
        CREATE TABLE IF NOT EXISTS gift_collection_items (
            owner_id INTEGER NOT NULL, collection_id INTEGER NOT NULL, gift_row INTEGER NOT NULL, pos INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (owner_id, collection_id, gift_row));
        CREATE TABLE IF NOT EXISTS gift_chat_notify (chat_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS starref_connections (
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, slug TEXT NOT NULL UNIQUE,
            date INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0, participants INTEGER NOT NULL DEFAULT 0,
            revenue INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_starref_conn_owner ON starref_connections(owner_id, id);
        CREATE TABLE IF NOT EXISTS stars_subscriptions (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, title TEXT, stars INTEGER NOT NULL,
            period INTEGER NOT NULL, until_date INTEGER NOT NULL, canceled INTEGER NOT NULL DEFAULT 0,
            bot_canceled INTEGER NOT NULL DEFAULT 0, missing_balance INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_stars_subs_user ON stars_subscriptions(user_id, until_date);
        CREATE TABLE IF NOT EXISTS stars_withdrawals (
            token TEXT PRIMARY KEY, account_id INTEGER NOT NULL, requested_by INTEGER NOT NULL, amount INTEGER NOT NULL,
            date INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
    """)
    conn.commit()


# ------------------------------------------------------------------ API for operators / future flows
def grant_saved_gift(owner_id: int, gift: dict, from_id: int | None = None, message: str | None = None,
                     convert_stars: int = 0, upgrade_stars: int = 0, name_hidden: bool = False,
                     resell_stars: int = 0) -> int:
    """Put a gift (a TL dict: ``starGift`` or ``starGiftUnique``) into an account's collection. Returns the row id
    (what ``inputSavedStarGiftUser.msg_id`` / ``inputSavedStarGiftChat.saved_id`` refer to)."""
    if db.get_user(owner_id) is None or gift.get("_") not in ("starGift", "starGiftUnique"):
        raise ValueError("bad owner / gift")
    uniq = gift["_"] == "starGiftUnique"
    cur = _exec(
        "INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, slug, message, name_hidden, "
        "convert_stars, upgrade_stars, can_upgrade, resell_stars, limited) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (owner_id, from_id, _now(), json.dumps(gift), gift.get("gift_id" if uniq else "id", 0), 1 if uniq else 0,
         gift.get("slug") if uniq else None, message, 1 if name_hidden else 0, 0 if uniq else convert_stars,
         upgrade_stars, 1 if upgrade_stars and not uniq else 0, resell_stars,
         1 if (not uniq and gift.get("availability_total")) else 0))
    return cur.lastrowid


def create_subscription(user_id: int, bot_id: int, stars: int, period: int = 30 * DAY, title: str = "") -> str:
    """User subscribes to a bot: charges the first period (ledger) and records the subscription. Returns its id."""
    if period <= 0:
        raise ValueError("bad period")
    cid = pay.record_charge(user_id, bot_id, stars, title or "Subscription")
    _exec("INSERT INTO stars_subscriptions (id, user_id, bot_id, title, stars, period, until_date) VALUES (?,?,?,?,?,?,?)",
          (cid, user_id, bot_id, title, stars, period, _now() + period))
    return cid


def subscriptions_tl(rows) -> list:
    out = []
    for r in rows:
        d = {"_": "starsSubscription", "id": r["id"], "peer": TL.from_dict({"_": "peerUser", "user_id": r["bot_id"]}),
             "until_date": r["until_date"], "canceled": bool(r["canceled"]), "bot_canceled": bool(r["bot_canceled"]),
             "missing_balance": bool(r["missing_balance"]),
             "pricing": TL.from_dict({"_": "starsSubscriptionPricing", "period": r["period"], "amount": r["stars"]})}
        if r["title"]:
            d["title"] = r["title"]
        out.append(TL.from_dict(d))
    return out


def connected_tl(rows) -> list:
    import velkryn.methods.bots.bots as bots
    out = []
    for r in rows:
        prog = bots._starref_row(r["bot_id"]) or {}
        d = {"_": "connectedBotStarRef", "revoked": bool(r["revoked"]), "url": _link(r), "date": r["date"],
             "bot_id": r["bot_id"], "commission_permille": prog.get("commission_permille", 0),
             "participants": r["participants"], "revenue": r["revenue"]}
        if prog.get("duration_months"):
            d["duration_months"] = prog["duration_months"]
        out.append(TL.from_dict(d))
    return out


def _link(r) -> str:
    bot = db.get_user(r["bot_id"]) or {}
    return f"https://t.me/{bot.get('username') or 'bot'}?start={r['slug']}"


def _i64(s: str) -> int:
    return int.from_bytes(hashlib.sha1(s.encode()).digest()[:8], "big", signed=True)


def _page(o, default=MAX_LIMIT):
    try:
        off = int(o.offset) if g(o, "offset", None) else 0
    except ValueError:
        return None, None
    return off, max(1, min(g(o, "limit", 0) or default, MAX_LIMIT))


SAVED_RESULT = None


def register(pilt, helpers) -> None:
    add = pilt.on_message

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def owned_accounts(me) -> set[int]:
        # was: every bot of the whole server + one bot_owners lookup per bot, on every call
        ids = {me["id"]}
        for r in _q("SELECT o.bot_id FROM bot_owners o JOIN users u ON u.id = o.bot_id "
                    "WHERE o.owner_id=? AND u.bot=1", (me["id"],)).fetchall():
            ids.add(r[0])
        import velkryn.methods.payments.gifts as _g
        ids.update(-c for c in _g.administered_channels(me["id"]))      # channels I administer own gifts too
        return ids

    def pay_account(me, peer):
        r = helpers.resolve_input_peer(peer, me)
        if r is not None and r[0] == "chat" and r[1].get("kind") == "broadcast":
            return {"id": -r[1]["id"], "channel": True} if _chan_admin(me, r[1]["id"]) else None
        if r is None or r[0] != "user":
            return None
        u = r[1]
        if u["id"] == me["id"]:
            return u
        import velkryn.methods.bots.bots as bots
        return u if u.get("bot") and bots.get_bot_owner(u["id"]) == me["id"] else None

    # ---------------------------------------------------------------- saved-gift helpers
    def resolve_saved(me, isg):
        """InputSavedStarGift -> saved_gifts row owned by me (or a bot of mine); None if missing / not yours."""
        t = getattr(isg, "_", "")
        row = None
        if t == "inputSavedStarGiftUser":
            _own = owned_accounts(me)
            cands = (list(_q("SELECT * FROM saved_gifts WHERE msg_id=?", (isg.msg_id,)).fetchall())
                     + list(_q("SELECT * FROM saved_gifts WHERE msg_id IS NULL AND id=?", (isg.msg_id,)).fetchall()))
            row = next((c_ for c_ in cands if c_["owner_id"] in _own), None)
        elif t == "inputSavedStarGiftChat":
            acct = pay_account(me, isg.peer)
            if acct is None:
                return None
            row = _q("SELECT * FROM saved_gifts WHERE id=? AND owner_id=?", (isg.saved_id, acct["id"])).fetchone()
        elif t == "inputSavedStarGiftSlug":
            row = _q("SELECT * FROM saved_gifts WHERE slug=?", (isg.slug,)).fetchone()
        if row is None:
            return None
        if "withdrawn" in row.keys() and row["withdrawn"]:      # layer 232: lives in the TON wallet as an NFT
            return None
        return row if row["owner_id"] in owned_accounts(me) else None

    def collections_of(owner, row_id) -> list[int]:
        return [r[0] for r in _q("SELECT collection_id FROM gift_collection_items WHERE owner_id=? AND gift_row=? "
                                 "ORDER BY collection_id", (owner, row_id)).fetchall()]

    def collections_map(rows) -> dict:
        """{(owner_id, row_id): [collection ids]} for a page of rows with ONE query per owner (was one per gift)."""
        out: dict = {}
        for owner in {r["owner_id"] for r in rows}:
            ids = [r["id"] for r in rows if r["owner_id"] == owner]
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                for gr, cid in _q("SELECT gift_row, collection_id FROM gift_collection_items WHERE owner_id=? AND gift_row IN (%s) "
                                  "ORDER BY collection_id" % ",".join("?" * len(chunk)), (owner, *chunk)).fetchall():
                    out.setdefault((owner, gr), []).append(cid)
        return out

    def saved_tl(r, owner_view=True, cols=None) -> TL:
        import velkryn.methods.payments.gifts as gifts
        hidden = bool(r["name_hidden"]) and not owner_view     # visitors of a profile do not see who sent it
        d = {"_": "savedStarGift", "date": r["date"], "gift": gifts.gift_tl_for_row(r), "msg_id": r["msg_id"] or r["id"],
             "name_hidden": bool(r["name_hidden"]), "unsaved": bool(r["unsaved"]), "can_upgrade": bool(r["can_upgrade"]),
             "pinned_to_top": bool(r["pinned"])}
        if r["from_id"] and not hidden:
            d["from_id"] = gifts._peer(r["from_id"])
        if r["message"] and not hidden:
            d["message"] = TL.from_dict({"_": "textWithEntities", "text": r["message"], "entities": []})
        if r["convert_stars"]:
            d["convert_stars"] = r["convert_stars"]
        if r["upgrade_stars"] and not r["upgrade_paid"]:
            d["upgrade_stars"] = r["upgrade_stars"]
        if r["is_unique"]:
            d["gift_num"] = r["num"]
            d["can_craft_at"] = gifts.can_craft_at(r)      # "Craft" in the gift menu needs this + craft_chance_permille
            if r["transfer_stars"]:
                d["transfer_stars"] = r["transfer_stars"]
            if r["can_transfer_at"] > _now():
                d["can_transfer_at"] = r["can_transfer_at"]
            if r["can_resell_at"] > _now():
                d["can_resell_at"] = r["can_resell_at"]
        if r["prepaid_hash"] and r["can_upgrade"] and not r["upgrade_paid"]:
            d["prepaid_upgrade_hash"] = r["prepaid_hash"]
        cl = collections_of(r["owner_id"], r["id"]) if cols is None else cols.get((r["owner_id"], r["id"]))
        if cl:
            d["collection_id"] = cl
        return TL.from_dict(d)

    def _chan_admin(me, cid):
        ch = db.get_chat(cid)
        return bool(ch and (ch["creator_id"] == me["id"] or db.is_chat_admin(cid, me["id"])))

    def saved_result(me, rows, total, nxt=None, notif=None):
        mine = owned_accounts(me)
        ids = {me["id"]} | {r["from_id"] for r in rows if r["from_id"] and r["from_id"] > 0} | {r["owner_id"] for r in rows if r["owner_id"] > 0}
        cmap = collections_map(rows)
        chats = []
        mk = getattr(helpers, "chat_or_channel_tl", None)
        for cid in sorted({-r["owner_id"] for r in rows if r["owner_id"] < 0} | {-r["from_id"] for r in rows if r["from_id"] and r["from_id"] < 0}):
            ch = db.get_chat(cid)
            if ch is not None and mk is not None:
                chats.append(TL.from_dict(mk(ch, me["id"])))
        d = {"_": "payments.savedStarGifts", "count": total,
             "gifts": [saved_tl(r, (r["owner_id"] in mine) or (r["owner_id"] < 0 and _chan_admin(me, -r["owner_id"])), cmap) for r in rows],
             "chats": chats, "users": helpers.users_tl_for_ids(sorted(ids), me)}
        if nxt is not None:
            d["next_offset"] = nxt
        if notif is not None:
            d["chat_notifications_enabled"] = bool(notif)
        return d

    global SAVED_RESULT
    SAVED_RESULT = saved_result          # used by payments_final (crafting)

    @add("payments.getSavedStarGifts")
    async def get_saved_star_gifts(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None:
            return err(400, "PEER_ID_INVALID")
        off, lim = _page(o, 50)
        if off is None:
            return err(400, "OFFSET_INVALID")
        notif_chat = None
        if r[0] == "chat":        # channel gifts: stored with owner_id = -channel_id
            if r[1].get("kind") != "broadcast":
                return saved_result(me, [], 0)
            n = _q("SELECT enabled FROM gift_chat_notify WHERE chat_id=?", (r[1]["id"],)).fetchone()
            notif_chat = bool(n and n[0])
            owner = {"id": -r[1]["id"]}
            mine = _chan_admin(me, r[1]["id"])
        else:
            owner = r[1]
            mine = owner["id"] in owned_accounts(me)
        sql, par = "SELECT s.* FROM saved_gifts s WHERE s.owner_id=?", [owner["id"]]
        if not mine or g(o, "exclude_unsaved", False):
            sql += " AND s.unsaved=0"
        if mine and g(o, "exclude_saved", False):
            sql += " AND s.unsaved=1"
        if g(o, "exclude_unlimited", False):
            sql += " AND (s.is_unique=1 OR s.limited=1)"
        if g(o, "exclude_unique", False):
            sql += " AND s.is_unique=0"
        # collectibles are neither "upgradable" nor "unupgradable": the flags only concern regular gifts. The client sends
        # both at once to ask for collectibles only (profile-cover picker), so they must not exclude unique gifts.
        if g(o, "exclude_upgradable", False):
            sql += " AND (s.is_unique=1 OR s.can_upgrade=0)"
        if g(o, "exclude_unupgradable", False):
            sql += " AND (s.is_unique=1 OR s.can_upgrade=1)"
        cid = g(o, "collection_id", None)
        if cid is not None:
            sql += " AND s.id IN (SELECT gift_row FROM gift_collection_items WHERE owner_id=? AND collection_id=?)"
            par += [owner["id"], cid]
        order = "s.convert_stars DESC, s.id DESC" if g(o, "sort_by_value", False) else "s.date DESC, s.id DESC"
        if g(o, "peer_color_available", False):      # profile-cover picker: only collectibles that carry a peer_color
            sql += " AND s.is_unique=1"
        order_sql = " ORDER BY s.pinned DESC, s.pin_order ASC, " + order
        if not g(o, "peer_color_available", False):
            ids = [r[0] for r in _q(sql.replace("SELECT s.* FROM", "SELECT s.id FROM", 1) + order_sql, par).fetchall()]
            page_ids = ids[off:off + lim]
            by_id = {}
            if page_ids:
                by_id = {x["id"]: x for x in _q("SELECT * FROM saved_gifts WHERE id IN (%s)" % ",".join("?" * len(page_ids)),
                                                page_ids).fetchall()}
            page = [by_id[i] for i in page_ids if i in by_id]
            return saved_result(me, page, len(ids), str(off + lim) if off + lim < len(ids) else None, notif=notif_chat)
        rows = _q(sql + order_sql, par).fetchall()
        if g(o, "peer_color_available", False):
            import velkryn.methods.payments.gift_looks as gl
            rows = [x for x in rows if gl.peer_color_tl(x) is not None]
        page = rows[off:off + lim]
        if g(o, "peer_color_available", False):
            import logging
            logging.getLogger("velkryn.gifts").info(
                "getSavedStarGifts peer_color_available user=%s -> %d of %d gifts (unique total: %d)", owner["id"], len(page),
                len(rows), _q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND is_unique=1", (owner["id"],)).fetchone()[0])
        return saved_result(me, page, len(rows), str(off + lim) if off + lim < len(rows) else None)

    @add("payments.getSavedStarGift")
    async def get_saved_star_gift(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        rows = [x for x in (resolve_saved(me, i) for i in request.obj.stargift) if x is not None]
        return saved_result(me, rows, len(rows))

    @add("payments.saveStarGift")
    async def save_star_gift(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = resolve_saved(me, request.obj.stargift)
        if row is None:
            return err(400, "STARGIFT_NOT_FOUND")
        _exec("UPDATE saved_gifts SET unsaved=? WHERE id=?", (1 if g(request.obj, "unsave", False) else 0, row["id"]))
        return _ok()

    @add("payments.toggleStarGiftsPinnedToTop")
    async def toggle_pinned(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        rows, seen = [], set()
        for i in o.stargift:
            row = resolve_saved(me, i)
            if row is None or row["owner_id"] != acct["id"]:
                return err(400, "STARGIFT_NOT_FOUND")
            if row["id"] not in seen:
                seen.add(row["id"])
                rows.append(row)
        if len(rows) > MAX_PINNED:
            return err(400, "PINNED_TOO_MUCH")
        _exec("UPDATE saved_gifts SET pinned=0, pin_order=0 WHERE owner_id=?", (acct["id"],))
        for pos, row in enumerate(rows):
            _exec("UPDATE saved_gifts SET pinned=1, pin_order=? WHERE id=?", (pos, row["id"]))
        return _ok()

    @add("payments.toggleChatStarGiftNotifications")
    async def toggle_chat_notifications(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = helpers.resolve_input_peer(request.obj.peer, me)
        if r is None or r[0] != "chat" or r[1].get("kind") != "broadcast":
            return err(400, "PEER_ID_INVALID")
        ch = r[1]
        if ch["creator_id"] != me["id"] and not db.get_participant_admin_rights(ch["id"], me["id"]):
            return err(400, "CHAT_ADMIN_REQUIRED")
        _exec("INSERT INTO gift_chat_notify (chat_id, enabled) VALUES (?,?) "
              "ON CONFLICT(chat_id) DO UPDATE SET enabled=excluded.enabled",
              (ch["id"], 1 if g(request.obj, "enabled", False) else 0))
        return _ok()

    @add("payments.getStarGiftActiveAuctions")
    async def get_active_auctions(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.payments.gift_market as market
        return await market.active_auctions(helpers, me)

    # ---------------------------------------------------------------- collections
    def coll_tl(owner, c) -> TL:
        ids = [r[0] for r in _q("SELECT gift_row FROM gift_collection_items WHERE owner_id=? AND collection_id=? "
                                "ORDER BY pos", (owner, c["collection_id"])).fetchall()]
        return TL.from_dict({"_": "starGiftCollection", "collection_id": c["collection_id"], "title": c["title"],
                             "gifts_count": len(ids),
                             "hash": _i64(f"{c['collection_id']}|{c['title']}|{','.join(map(str, ids))}")})

    def colls(owner):
        return _q("SELECT * FROM gift_collections WHERE owner_id=? ORDER BY pos, collection_id", (owner,)).fetchall()

    def valid_title(t):
        t = (t or "").strip()
        return t if 1 <= len(t) <= COLLECTION_TITLE_MAX else None

    def resolve_rows(me, owner, items):
        rows, seen = [], set()
        for i in items:
            row = resolve_saved(me, i)
            if row is None or row["owner_id"] != owner:
                return None
            if row["id"] not in seen:
                seen.add(row["id"])
                rows.append(row["id"])
        return rows

    @add("payments.getStarGiftCollections")
    async def get_collections(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = helpers.resolve_input_peer(request.obj.peer, me)
        if r is None:
            return err(400, "PEER_ID_INVALID")
        if r[0] != "user":
            return {"_": "payments.starGiftCollections", "collections": []}
        owner = r[1]["id"]
        items = [coll_tl(owner, c) for c in colls(owner)]
        h = _i64("|".join(str(c.hash) for c in items)) if items else 0
        if request.obj.hash and request.obj.hash == h:
            return {"_": "payments.starGiftCollectionsNotModified"}
        return {"_": "payments.starGiftCollections", "collections": items}

    @add("payments.createStarGiftCollection")
    async def create_collection(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        title = valid_title(o.title)
        if title is None:
            return err(400, "COLLECTION_NAME_INVALID")
        if len(colls(acct["id"])) >= MAX_COLLECTIONS:
            return err(400, "STARGIFT_COLLECTIONS_TOO_MUCH")
        rows = resolve_rows(me, acct["id"], o.stargift)
        if rows is None:
            return err(400, "STARGIFT_NOT_FOUND")
        if len(rows) > MAX_COLLECTION_GIFTS:
            return err(400, "STARGIFT_COLLECTION_GIFTS_TOO_MUCH")
        cid = (_q("SELECT MAX(collection_id) FROM gift_collections WHERE owner_id=?", (acct["id"],)).fetchone()[0] or 0) + 1
        pos = len(colls(acct["id"]))
        _exec("INSERT INTO gift_collections (owner_id, collection_id, title, pos) VALUES (?,?,?,?)",
              (acct["id"], cid, title, pos))
        for i, rid in enumerate(rows):
            _exec("INSERT INTO gift_collection_items (owner_id, collection_id, gift_row, pos) VALUES (?,?,?,?)",
                  (acct["id"], cid, rid, i))
        return coll_tl(acct["id"], _q("SELECT * FROM gift_collections WHERE owner_id=? AND collection_id=?",
                                      (acct["id"], cid)).fetchone())

    @add("payments.updateStarGiftCollection")
    async def update_collection(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        ow = acct["id"]
        c = _q("SELECT * FROM gift_collections WHERE owner_id=? AND collection_id=?", (ow, o.collection_id)).fetchone()
        if c is None:
            return err(400, "COLLECTION_ID_INVALID")
        title = g(o, "title", None)
        if title is not None and valid_title(title) is None:
            return err(400, "COLLECTION_NAME_INVALID")
        dele = resolve_rows(me, ow, g(o, "delete_stargift", None) or [])
        addr = resolve_rows(me, ow, g(o, "add_stargift", None) or [])
        order = resolve_rows(me, ow, g(o, "order", None) or [])
        if dele is None or addr is None or order is None:
            return err(400, "STARGIFT_NOT_FOUND")
        cur = [r[0] for r in _q("SELECT gift_row FROM gift_collection_items WHERE owner_id=? AND collection_id=? ORDER BY pos",
                                (ow, o.collection_id)).fetchall()]
        cur = [x for x in cur if x not in set(dele)]
        cur += [x for x in addr if x not in cur]
        if len(cur) > MAX_COLLECTION_GIFTS:
            return err(400, "STARGIFT_COLLECTION_GIFTS_TOO_MUCH")
        if order:
            cur = [x for x in order if x in cur] + [x for x in cur if x not in set(order)]
        _exec("DELETE FROM gift_collection_items WHERE owner_id=? AND collection_id=?", (ow, o.collection_id))
        for i, rid in enumerate(cur):
            _exec("INSERT INTO gift_collection_items (owner_id, collection_id, gift_row, pos) VALUES (?,?,?,?)",
                  (ow, o.collection_id, rid, i))
        if title is not None:
            _exec("UPDATE gift_collections SET title=? WHERE owner_id=? AND collection_id=?",
                  (title.strip(), ow, o.collection_id))
        return coll_tl(ow, _q("SELECT * FROM gift_collections WHERE owner_id=? AND collection_id=?",
                              (ow, o.collection_id)).fetchone())

    @add("payments.reorderStarGiftCollections")
    async def reorder_collections(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        acct = pay_account(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        existing = [c["collection_id"] for c in colls(acct["id"])]
        want = [x for x in dict.fromkeys(request.obj.order)]
        if any(x not in existing for x in want):
            return err(400, "COLLECTION_ID_INVALID")
        final = want + [x for x in existing if x not in want]
        for pos, cid in enumerate(final):
            _exec("UPDATE gift_collections SET pos=? WHERE owner_id=? AND collection_id=?", (pos, acct["id"], cid))
        return _ok()

    @add("payments.deleteStarGiftCollection")
    async def delete_collection(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        acct = pay_account(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        cid = request.obj.collection_id
        if _q("SELECT 1 FROM gift_collections WHERE owner_id=? AND collection_id=?", (acct["id"], cid)).fetchone() is None:
            return err(400, "COLLECTION_ID_INVALID")
        _exec("DELETE FROM gift_collection_items WHERE owner_id=? AND collection_id=?", (acct["id"], cid))
        _exec("DELETE FROM gift_collections WHERE owner_id=? AND collection_id=?", (acct["id"], cid))
        return _ok()

    # ---------------------------------------------------------------- star-ref connections
    @add("payments.connectStarRefBot")
    async def connect_star_ref_bot(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.bots.bots as bots
        acct = pay_account(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        bot = helpers.resolve_input_user(request.obj.bot, me)
        if bot is None or not bot.get("bot") or bot["id"] == acct["id"]:
            return err(400, "BOT_INVALID")
        if not bots._starref_active(bots._starref_row(bot["id"])):
            return err(400, "STARREF_PROGRAM_MISSING")
        row = _q("SELECT * FROM starref_connections WHERE owner_id=? AND bot_id=? AND revoked=0",
                 (acct["id"], bot["id"])).fetchone()
        if row is None:
            _exec("INSERT INTO starref_connections (owner_id, bot_id, slug, date) VALUES (?,?,?,?)",
                  (acct["id"], bot["id"], secrets.token_urlsafe(9).replace("-", "a").replace("_", "b"), _now()))
            row = _q("SELECT * FROM starref_connections WHERE owner_id=? AND bot_id=? AND revoked=0 ORDER BY id DESC",
                     (acct["id"], bot["id"])).fetchone()
        return {"_": "payments.connectedStarRefBots", "count": 1, "connected_bots": connected_tl([row]),
                "users": helpers.users_tl_for_ids([bot["id"]], me)}

    @add("payments.editConnectedStarRefBot")
    async def edit_connected_star_ref_bot(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        m = re.search(r"[?&]start=([\w-]+)|/([\w-]+)/?$", o.link or "")
        slug = (m.group(1) or m.group(2)) if m else None
        row = _q("SELECT * FROM starref_connections WHERE owner_id=? AND slug=?", (acct["id"], slug)).fetchone() if slug else None
        if row is None:
            return err(400, "STARREF_LINK_INVALID")
        if g(o, "revoked", False) and not row["revoked"]:
            _exec("UPDATE starref_connections SET revoked=1 WHERE id=?", (row["id"],))
            row = _q("SELECT * FROM starref_connections WHERE id=?", (row["id"],)).fetchone()
        return {"_": "payments.connectedStarRefBots", "count": 1, "connected_bots": connected_tl([row]),
                "users": helpers.users_tl_for_ids([row["bot_id"]], me)}

    # ---------------------------------------------------------------- subscriptions
    def sub_row(sid):
        return _q("SELECT * FROM stars_subscriptions WHERE id=?", (sid,)).fetchone()

    @add("payments.changeStarsSubscription")
    async def change_stars_subscription(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        s = sub_row(o.subscription_id)
        if s is None or s["user_id"] != acct["id"]:
            return err(400, "SUBSCRIPTION_ID_INVALID")
        v = g(o, "canceled", None)
        if v is None:
            return _ok()
        cancel = v is True or getattr(v, "_", "") == "boolTrue"
        if not cancel and (s["bot_canceled"] or s["until_date"] <= _now()):
            return err(400, "SUBSCRIPTION_CANT_RESTORE")
        _exec("UPDATE stars_subscriptions SET canceled=? WHERE id=?", (1 if cancel else 0, s["id"]))
        return _ok()

    @add("payments.fulfillStarsSubscription")
    async def fulfill_stars_subscription(client, request, session_id):
        """Renew now (the user's explicit 'pay the missing period'): needs an active, due subscription."""
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        s = sub_row(o.subscription_id)
        if s is None or s["user_id"] != acct["id"]:
            return err(400, "SUBSCRIPTION_ID_INVALID")
        if s["canceled"] or s["bot_canceled"]:
            return err(400, "SUBSCRIPTION_CANCELED")
        if s["until_date"] > _now() and not s["missing_balance"]:
            return err(400, "SUBSCRIPTION_NOT_DUE")
        if pay.balance_of(s["user_id"]) < s["stars"]:
            _exec("UPDATE stars_subscriptions SET missing_balance=1 WHERE id=?", (s["id"],))
            return err(400, "BALANCE_TOO_LOW")
        pay.record_charge(s["user_id"], s["bot_id"], s["stars"], s["title"] or "Subscription")
        _exec("UPDATE stars_subscriptions SET until_date=?, missing_balance=0 WHERE id=?",
              (max(s["until_date"], _now()) + s["period"], s["id"]))
        return _ok()

    @add("payments.botCancelStarsSubscription")
    async def bot_cancel_stars_subscription(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not me.get("bot"):
            return err(400, "USER_BOT_REQUIRED")
        o = request.obj
        user = helpers.resolve_input_user(o.user_id, me)
        if user is None or user.get("bot"):
            return err(400, "USER_ID_INVALID")
        s = sub_row(o.charge_id)
        if s is None or s["user_id"] != user["id"] or s["bot_id"] != me["id"]:
            return err(400, "CHARGE_ID_INVALID")
        _exec("UPDATE stars_subscriptions SET bot_canceled=? WHERE id=?", (0 if g(o, "restore", False) else 1, s["id"]))
        return _ok()

    # ---------------------------------------------------------------- revenue
    def graph(columns_x, ys, name, color="#3497ed") -> TL:
        data = {"columns": [["x"] + columns_x, ["y0"] + ys], "types": {"y0": "bar", "x": "x"},
                "names": {"y0": name}, "colors": {"y0": color}, "hidden": False}
        return TL.from_dict({"_": "statsGraph", "json": TL.from_dict({"_": "dataJSON", "data": json.dumps(data)})})

    @add("payments.getStarsRevenueStats")
    async def get_stars_revenue_stats(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        acct = pay_account(me, o.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        if g(o, "ton", False):
            z = TL.from_dict({"_": "starsTonAmount", "amount": 0})
            bal, overall = z, z
            now = _now()
            today = now - now % DAY
            xs, ys, hy = [(today - i * DAY) * 1000 for i in range(29, -1, -1)], [0] * 30, [0] * 24
        else:
            now = _now()
            today = now - now % DAY
            rows = _q("SELECT date, amount FROM stars_tx WHERE user_id=? AND kind IN ('charge','refund') AND date>=?",
                      (acct["id"], today - 29 * DAY)).fetchall()
            days = {today - i * DAY: 0 for i in range(29, -1, -1)}
            hy = [0] * 24
            for r in rows:
                days[r["date"] - r["date"] % DAY] += r["amount"]
                hy[(r["date"] % DAY) // 3600] += max(r["amount"], 0)
            xs, ys = [d * 1000 for d in days], list(days.values())
            tot = _q("SELECT COALESCE(SUM(amount),0) FROM stars_tx WHERE user_id=? AND kind IN ('charge','refund')",
                     (acct["id"],)).fetchone()[0]
            bal = TL.from_dict({"_": "starsAmount", "amount": pay.balance_of(acct["id"]), "nanos": 0})
            overall = TL.from_dict({"_": "starsAmount", "amount": max(tot, 0), "nanos": 0})
        zero = TL.from_dict({"_": "starsTonAmount", "amount": 0} if g(o, "ton", False) else
                            {"_": "starsAmount", "amount": 0, "nanos": 0})
        status = TL.from_dict({"_": "starsRevenueStatus", "withdrawal_enabled": payout_enabled() and not g(o, "ton", False), "current_balance": bal,
                               "available_balance": zero, "overall_revenue": overall})
        return {"_": "payments.starsRevenueStats", "top_hours_graph": graph([h * 3600000 for h in range(24)], hy, "Stars"),
                "revenue_graph": graph(xs, ys, "Revenue"), "status": status, "usd_rate": USD_PER_STAR}

    @add("payments.getStarsRevenueWithdrawalUrl")
    async def get_withdrawal_url(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        acct = pay_account(me, request.obj.peer)
        if acct is None:
            return err(400, "PEER_ID_INVALID")
        o = request.obj
        if not payout_enabled() or g(o, "ton", False):
            return err(400, "STARS_WITHDRAWAL_UNAVAILABLE")     # no payout provider configured / only Stars are paid out
        if db.get_password_row(me["id"]) is None:
            return err(400, "PASSWORD_MISSING")
        ok, perr = helpers.verify_password_proof(str(client.auth_data.auth_key_id), me["id"], o.password)
        if not ok:
            return perr
        db.clear_srp_challenge(str(client.auth_data.auth_key_id))
        bal = pay.balance_of(acct["id"])
        amount = g(o, "amount") or bal
        if amount < PAYOUT_MIN_STARS:
            return err(400, "AMOUNT_TOO_SMALL")
        if amount > bal:
            return err(400, "BALANCE_TOO_LOW")
        token = secrets.token_urlsafe(24)
        try:
            pay._add(acct["id"], -amount, "withdrawal", title="Withdrawal", meta=json.dumps({"token": token}))
        except ValueError:
            return err(400, "BALANCE_TOO_LOW")
        _exec("INSERT INTO stars_withdrawals (token, account_id, requested_by, amount, date) VALUES (?,?,?,?,?)",
              (token, acct["id"], me["id"], amount, _now()))
        base = os.environ["VELKRYN_PAYOUT_URL"]
        q = f"token={token}&account={acct['id']}&user={me['id']}&amount={amount}"
        key = os.environ.get("VELKRYN_PAYOUT_SECRET", "")
        if key:
            q += "&sig=" + hmac.new(key.encode(), q.encode(), hashlib.sha256).hexdigest()
        return {"_": "payments.starsRevenueWithdrawalUrl", "url": base + ("&" if "?" in base else "?") + q}

    @add("payments.getStarsRevenueAdsAccountUrl")
    async def get_ads_account_url(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if pay_account(me, request.obj.peer) is None:
            return err(400, "PEER_ID_INVALID")
        url = os.environ.get("VELKRYN_ADS_ACCOUNT_URL")
        if not url:
            return err(400, "ADS_ACCOUNT_UNAVAILABLE")          # no ads platform configured
        return {"_": "payments.starsRevenueAdsAccountUrl", "url": url}

    # ---------------------------------------------------------------- store purchases
    _PURPOSES = {"inputStorePaymentPremiumSubscription", "inputStorePaymentGiftPremium", "inputStorePaymentPremiumGiftCode",
                 "inputStorePaymentPremiumGiveaway", "inputStorePaymentStarsTopup", "inputStorePaymentStarsGift",
                 "inputStorePaymentStarsGiveaway", "inputStorePaymentAuthCode"}

    @add("payments.assignAppStoreTransaction")
    async def assign_app_store(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return await pilt.store_assign(client, request, "app", request.obj.receipt)

    @add("payments.assignPlayMarketTransaction")
    async def assign_play_market(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return await pilt.store_assign(client, request, "play", getattr(request.obj.receipt, "data", ""))
