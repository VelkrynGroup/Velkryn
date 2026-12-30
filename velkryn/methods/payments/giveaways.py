"""Giveaways of channels: Telegram Premium and Stars, prepaid giveaways, Premium gift codes, boosts.

Launch (all paths end in ``launch``)
  payments.assignPlayMarketTransaction / assignAppStoreTransaction / sendPaymentForm with Google Pay / Apple Pay
  credentials (store receipts, store_receipts.py) with inputStorePaymentPremiumGiveaway / ...StarsGiveaway;
  payments.sendStarsForm for the same invoices (inputInvoicePremiumGiftCode / inputInvoiceStars): paid in Stars
  (Premium: gifts.PREMIUM_STARS per winner, Stars giveaway: the prize pool);
  payments.launchPrepaidGiveaway for a prepaid giveaway (``create_prepaid_giveaway``, shown in premium.getBoostsStatus).
A launch posts the giveaway message (messageMediaGiveaway) and a messageActionGiveawayLaunch into the channel.

Who takes part: members of the channel and of the additional channels at the end time who are not admins of any of
them, whose phone country is allowed (countries_iso2) and, with only_new_subscribers, who joined after the launch.
At ``until_date`` (background task, ``VELKRYN_GIVEAWAY_SWEEP`` seconds, or ``run_due``) winners are drawn at random:
  Premium  a gift code per winner (messageActionGiftCode from "Telegram", via_giveaway)
  Stars    stars // quantity to each winner's balance (messageActionPrizeStars)
The channel gets a results message (messageMediaGiveawayResults, replying to the launch message) and
messageActionGiveawayResults.  No participant -> ``refunded``; Stars of unclaimed prizes go back to the organiser.
payments.getGiveawayInfo answers for the launch message (before / after the end).

Boosts: a giveaway gives the channel boosts at once (Premium: BOOSTS_PER_PREMIUM[months] per winner for the prize
length, Stars: the tier's yearly boosts for a year); gift codes sent with a boost_peer give boosts too.  They are added to
the boost count and shown as giveaway / gift boosts in premium.getBoostsStatus / getBoostsList.

Gift codes: ``send_gift_codes`` (inputStorePaymentPremiumGiftCode) and the codes of giveaways live in ``gift_codes``;
payments.checkGiftCode shows the organiser (channel), the giveaway message and the recipient.
Operator API: ``create_prepaid_giveaway``, ``cancel`` (refund of a store purchase), ``finish_now``.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import secrets
import sqlite3
import time
from types import SimpleNamespace

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.premium.premium as premium
import velkryn.methods.payments.countries as countries
import velkryn.methods.payments.payments as pay
import velkryn.methods.messages.messages_ext as mx

err, g, _now, _q, _exec = pay.err, pay.g, pay._now, pay._q, pay._exec
TELEGRAM_ID = 777000
BOOSTS_PER_PREMIUM = {3: 4, 6: 7, 12: 14}
PREMIUM_MONTHS = (3, 6, 12)
GIFT_USERS = (1, 3, 5, 7, 10, 25, 50, 100)
MAX_QUANTITY = int(os.environ.get("VELKRYN_GIVEAWAY_MAX_WINNERS", "1000"))
MIN_SECONDS = int(os.environ.get("VELKRYN_GIVEAWAY_MIN_SECONDS", "10"))
MAX_DAYS = int(os.environ.get("VELKRYN_GIVEAWAY_MAX_DAYS", "31"))
MAX_COUNTRIES = 10
MAX_EXTRA = 10
MAX_PRIZE_TEXT = 128
MAX_WINNERS_SHOWN = 100
SWEEP = float(os.environ.get("VELKRYN_GIVEAWAY_SWEEP", "5"))

_H = None
_PILT = None


class GiveawayError(Exception):
    """The message is the RPC error name."""


def boosts_per_winner(months: int) -> int:
    return BOOSTS_PER_PREMIUM.get(months) or max(1, months * 14 // 12)


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS giveaways (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, creator_id INTEGER NOT NULL,
            kind TEXT NOT NULL, quantity INTEGER NOT NULL, months INTEGER, stars INTEGER, start_date INTEGER NOT NULL,
            until_date INTEGER NOT NULL, only_new INTEGER NOT NULL DEFAULT 0, visible INTEGER NOT NULL DEFAULT 0,
            prize TEXT, countries TEXT, extra TEXT, random_id INTEGER, msg_id INTEGER, results_msg_id INTEGER,
            state TEXT NOT NULL DEFAULT 'active', winners_count INTEGER NOT NULL DEFAULT 0,
            unclaimed INTEGER NOT NULL DEFAULT 0, finish_date INTEGER, refunded INTEGER NOT NULL DEFAULT 0,
            source TEXT);
        CREATE INDEX IF NOT EXISTS idx_giveaways_due ON giveaways(state, until_date);
        CREATE INDEX IF NOT EXISTS idx_giveaways_msg ON giveaways(msg_id);
        CREATE TABLE IF NOT EXISTS giveaway_winners (
            giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL, slug TEXT, stars INTEGER, tx_id TEXT,
            claimed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (giveaway_id, user_id));
        CREATE TABLE IF NOT EXISTS giveaway_prepaid (
            id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, kind TEXT NOT NULL, quantity INTEGER NOT NULL,
            months INTEGER, stars INTEGER, boosts INTEGER NOT NULL DEFAULT 0, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS giveaway_boosts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, giveaway_id INTEGER, prepaid_id INTEGER,
            count INTEGER NOT NULL, date INTEGER NOT NULL, expires INTEGER NOT NULL, stars INTEGER, gift INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_gwb_chat ON giveaway_boosts(chat_id, expires);
        CREATE TABLE IF NOT EXISTS store_forms (
            form_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, spec TEXT NOT NULL, date INTEGER NOT NULL,
            paid INTEGER NOT NULL DEFAULT 0);
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gift_codes)")}
    for col, ddl in (("from_chat_id", "INTEGER"), ("to_id", "INTEGER"), ("giveaway_id", "INTEGER"),
                     ("giveaway_msg_id", "INTEGER"), ("boost_chat_id", "INTEGER"), ("via_giveaway", "INTEGER NOT NULL DEFAULT 0")):
        if col not in cols:
            conn.execute(f"ALTER TABLE gift_codes ADD COLUMN {col} {ddl}")
    conn.commit()


# ------------------------------------------------------------------ helpers
def _row(gid):
    r = _q("SELECT * FROM giveaways WHERE id=?", (gid,)).fetchone()
    return dict(r) if r else None


def by_msg(msg_id: int):
    r = _q("SELECT * FROM giveaways WHERE msg_id=? OR results_msg_id=?", (msg_id, msg_id)).fetchone()
    return dict(r) if r else None


def _chats_of(gw: dict) -> list[int]:
    return [gw["chat_id"]] + list(json.loads(gw["extra"] or "[]"))


def _countries_of(gw: dict) -> list[str]:
    return list(json.loads(gw["countries"] or "[]"))


def _peer_channel(cid: int) -> TL:
    return TL.from_dict({"_": "peerChannel", "channel_id": cid})


def _text_tl(text, entities=None) -> TL:
    return TL.from_dict({"_": "textWithEntities", "text": text or "", "entities": entities or []})


def user_countries(uid: int) -> set[str]:
    """ISO codes that fit the dial code of the user's phone (shared codes give several)."""
    u = db.get_user(uid) or {}
    phone = "".join(ch for ch in str(u.get("phone") or "") if ch.isdigit())
    best, found = 0, set()
    for row in countries.COUNTRIES:
        dial = row[2]
        if phone.startswith(dial):
            if len(dial) > best:
                best, found = len(dial), {row[0]}
            elif len(dial) == best:
                found.add(row[0])
    return found


def _is_admin(chat_id: int, uid: int) -> bool:
    c = db.get_chat(chat_id)
    return bool(c and (c["creator_id"] == uid or db.is_chat_admin(chat_id, uid)))


def _joined(chat_id: int, uid: int):
    r = _q("SELECT date FROM chat_participants WHERE chat_id=? AND user_id=?", (chat_id, uid)).fetchone()
    return r[0] if r else None


def eligibility(gw: dict, uid: int):
    """-> (ok, reason dict).  Reasons: joined_too_early (date), admin_chat, country (iso), not_member (chat id)."""
    for cid in _chats_of(gw):
        if _is_admin(cid, uid):
            return False, {"admin_chat": cid}
    for cid in _chats_of(gw):
        if _joined(cid, uid) is None:
            return False, {"not_member": cid}
    if gw["only_new"]:
        for cid in _chats_of(gw):
            d = _joined(cid, uid)
            if d < gw["start_date"]:
                return False, {"joined_too_early": d}
    allowed = _countries_of(gw)
    if allowed and not (user_countries(uid) & set(allowed)):
        return False, {"country": (sorted(user_countries(uid)) or ["??"])[0]}
    return True, {}


# ------------------------------------------------------------------ parameters
def _channel_of(me, peer, need_admin=True):
    r = _H.resolve_input_peer(peer, me)
    if r is None or r[0] != "chat" or r[1]["kind"] != "broadcast":
        raise GiveawayError("BOOST_PEER_INVALID")
    if need_admin and not _is_admin(r[1]["id"], me["id"]):
        raise GiveawayError("CHAT_ADMIN_REQUIRED")
    return r[1]


def spec_from_purpose(me, purpose, months=None, quantity=None) -> dict:
    """inputStorePaymentPremiumGiveaway / ...StarsGiveaway -> launch spec (validated).  Premium takes the months and
    the number of winners from the product (option), Stars from the purpose."""
    t = purpose._
    chat = _channel_of(me, purpose.boost_peer)
    extra = []
    for p in g(purpose, "additional_peers", None) or []:
        c = _channel_of(me, p)
        if c["id"] != chat["id"] and c["id"] not in extra:
            extra.append(c["id"])
    if len(extra) > MAX_EXTRA:
        raise GiveawayError("ADDITIONAL_PEERS_TOO_MUCH")
    iso = [s.upper() for s in (g(purpose, "countries_iso2", None) or [])]
    known = {r[0] for r in countries.COUNTRIES}
    if len(iso) > MAX_COUNTRIES or any(s not in known for s in iso):
        raise GiveawayError("COUNTRIES_INVALID")
    prize = g(purpose, "prize_description", None)
    if prize is not None and len(prize) > MAX_PRIZE_TEXT:
        raise GiveawayError("PRIZE_DESCRIPTION_TOO_LONG")
    until = int(purpose.until_date)
    now = _now()
    if not now + MIN_SECONDS <= until <= now + MAX_DAYS * 86400:
        raise GiveawayError("UNTIL_DATE_INVALID")
    spec = {"kind": "premium" if t == "inputStorePaymentPremiumGiveaway" else "stars", "chat_id": chat["id"],
            "extra": extra, "countries": iso, "only_new": bool(g(purpose, "only_new_subscribers", False)),
            "visible": bool(g(purpose, "winners_are_visible", False)), "prize": prize or None, "until": until,
            "random_id": int(purpose.random_id)}
    if spec["kind"] == "premium":
        if months not in PREMIUM_MONTHS or not quantity or not 1 <= quantity <= MAX_QUANTITY:
            raise GiveawayError("PURPOSE_INVALID")
        spec.update(months=months, quantity=int(quantity), stars=None)
    else:
        stars, users = int(purpose.stars), int(purpose.users)
        tier = {s: b for s, b in pay.GIVEAWAY_TIERS}
        if stars not in tier or users not in pay.GIVEAWAY_WINNERS or stars // users < pay.GIVEAWAY_MIN_PER_USER:
            raise GiveawayError("PURPOSE_INVALID")
        spec.update(months=None, quantity=users, stars=stars, boosts=tier[stars])
    return spec


def _boosts_of(spec: dict) -> tuple[int, int]:
    """-> (boosts, seconds they last)."""
    if spec["kind"] == "premium":
        return spec["quantity"] * boosts_per_winner(spec["months"]), premium.months_to_days(spec["months"]) * 86400
    return int(spec.get("boosts") or dict(pay.GIVEAWAY_TIERS).get(spec["stars"], 0)), 365 * 86400


# ------------------------------------------------------------------ posting
async def _push_channel(client, actor, chat, row_ids):
    ups = []
    for rid in row_ids:
        row = db.get_message(rid)
        ups.append(TL.from_dict({"_": "updateNewChannelMessage", "message": _H.row_to_tl_message(row, actor["id"]),
                                 "pts": db.bump_chat_pts(chat["id"]), "pts_count": 1}))
    ids = {p["user_id"] for p in db.get_chat_participants(chat["id"])} | {actor["id"]}
    users = _H.users_tl_for_ids(ids, actor)
    chats = [TL.from_dict(_H.chat_or_channel_tl(chat, actor["id"]))]
    res = await _H.sync_updates(client or _system_client(), ups, users, chats, _now())
    try:
        import velkryn.methods.messages.discussion as discussion
        for rid in row_ids:
            if not db.get_message(rid).get("action_type"):
                await discussion.mirror_post(client or _system_client(), chat, rid)
    except Exception:
        logger.exception("giveaway: discussion mirror")
    return TL.from_dict(res)


def _system_client():
    return SimpleNamespace(server=_PILT, layer=None, auth_data=SimpleNamespace(auth_key_id="system"))


async def _post_private(client, from_id, to_id, action_type, data, chats=()):
    """Service message between two users, pushed to both (and returned as an Updates dict)."""
    row = mx._add_service(from_id, to_id, None, action_type, data)
    viewer = db.get_user(to_id)
    ups = [TL.from_dict({"_": "updateNewMessage", "message": _H.row_to_tl_message(row, to_id), "pts": 0, "pts_count": 1})]
    users = _H.users_tl_for_ids({from_id, to_id}, viewer)
    res = await _H.sync_updates(client or _system_client(), ups, users, list(chats), _now())
    return TL.from_dict(res), row["id"]


# ------------------------------------------------------------------ launch
async def launch(client, me, spec: dict, source: str, prepaid_id=None, paid_stars=0):
    """Start a giveaway.  -> (Updates, giveaway id).  Repeating a random_id returns the same giveaway."""
    old = _q("SELECT * FROM giveaways WHERE creator_id=? AND random_id=?", (me["id"], spec["random_id"])).fetchone()
    chat = db.get_chat(spec["chat_id"])
    if chat is None:
        raise GiveawayError("BOOST_PEER_INVALID")
    if old is not None:
        row = db.get_message(old["msg_id"]) if old["msg_id"] else None
        return await _push_channel(client, me, chat, [old["msg_id"]]) if row else mx._empty_updates(), old["id"]
    now = _now()
    cur = _exec("INSERT INTO giveaways (chat_id, creator_id, kind, quantity, months, stars, start_date, until_date, only_new, "
                "visible, prize, countries, extra, random_id, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (chat["id"], me["id"], spec["kind"], spec["quantity"], spec.get("months"), spec.get("stars"), now,
                 spec["until"], 1 if spec["only_new"] else 0, 1 if spec["visible"] else 0, spec.get("prize"),
                 json.dumps(spec["countries"]), json.dumps(spec["extra"]), spec["random_id"], source))
    gid = cur.lastrowid
    if prepaid_id is not None:
        _exec("UPDATE giveaway_boosts SET giveaway_id=?, prepaid_id=NULL WHERE prepaid_id=?", (gid, prepaid_id))
        _exec("DELETE FROM giveaway_prepaid WHERE id=?", (prepaid_id,))
    else:
        n, secs = _boosts_of(spec)
        _exec("INSERT INTO giveaway_boosts (chat_id, giveaway_id, count, date, expires, stars) VALUES (?,?,?,?,?,?)",
              (chat["id"], gid, n, now, max(now, spec["until"]) + secs, spec.get("stars")))
    saved = db.send_chat_message(me["id"], chat["id"], "", media={"t": "giveaway", "id": gid}, media_kind="giveaway")
    svc = mx._add_service(me["id"], None, chat["id"], "giveaway_launch", {"gid": gid, "stars": spec.get("stars") or 0})
    _exec("UPDATE giveaways SET msg_id=? WHERE id=?", (saved["id"], gid))
    res = await _push_channel(client, me, chat, [saved["id"], svc["id"]])
    logger.info("giveaway {g} launched in {c} by {u} ({k} x{q}) via {s}", g=gid, c=chat["id"], u=me["id"],
                k=spec["kind"], q=spec["quantity"], s=source)
    return res, gid


async def send_gift_codes(client, me, purpose, months: int, source: str):
    """inputStorePaymentPremiumGiftCode: one code per recipient, posted into the private chat (+ boosts for boost_peer)."""
    if months not in PREMIUM_MONTHS:
        raise GiveawayError("PURPOSE_INVALID")
    users = []
    for iu in g(purpose, "users", None) or []:
        u = _H.resolve_input_user(iu, me)
        if u is None or u.get("bot"):
            raise GiveawayError("USER_ID_INVALID")
        users.append(u)
    if not users or len(users) > 1000:
        raise GiveawayError("USERS_TOO_MUCH" if users else "USER_ID_INVALID")
    chat = _channel_of(me, purpose.boost_peer) if g(purpose, "boost_peer", None) is not None else None
    msg = g(purpose, "message", None)
    days = premium.months_to_days(months)
    per = (int(g(purpose, "amount", 0)) // len(users)) if g(purpose, "amount", None) else 0
    slugs, res = [], mx._empty_updates()
    for u in users:
        slug = secrets.token_urlsafe(12)
        _exec("INSERT INTO gift_codes (slug, from_id, days, date, to_id, boost_chat_id) VALUES (?,?,?,?,?,?)",
              (slug, me["id"], days, _now(), u["id"], chat["id"] if chat else None))
        data = {"slug": slug, "days": days, "boost_chat": chat["id"] if chat else None, "currency": g(purpose, "currency", None),
                "amount": per or None}
        if msg is not None and getattr(msg, "text", None):
            data["message"] = {"text": msg.text, "entities": [e._get_recursive_dict() for e in (msg.entities or [])]}
        res, mid = await _post_private(client, me["id"], u["id"], "gift_code", data,
                                       [TL.from_dict(_H.chat_or_channel_tl(chat, u["id"]))] if chat else [])
        slugs.append(slug)
    if chat:
        now = _now()
        _exec("INSERT INTO giveaway_boosts (chat_id, count, date, expires, gift) VALUES (?,?,?,?,1)",
              (chat["id"], boosts_per_winner(months) * len(users), now, now + days * 86400))
    return res, slugs


# ------------------------------------------------------------------ finish
def _draw(gw: dict) -> list[int]:
    main = db.get_chat_participants(gw["chat_id"])
    pool = []
    for p in main:
        u = db.get_user(p["user_id"])
        if u is None or u.get("bot") or u.get("system"):
            continue
        if eligibility(gw, p["user_id"])[0]:
            pool.append(p["user_id"])
    random.SystemRandom().shuffle(pool)
    return pool[:gw["quantity"]]


async def finish(gid: int) -> bool:
    gw = _row(gid)
    if gw is None or gw["state"] != "active":
        return False
    if _exec("UPDATE giveaways SET state='finishing' WHERE id=? AND state='active'", (gid,)).rowcount == 0:
        return False
    chat = db.get_chat(gw["chat_id"])
    creator = db.get_user(gw["creator_id"])
    winners = _draw(gw) if chat is not None else []
    per = (gw["stars"] // gw["quantity"]) if gw["kind"] == "stars" else 0
    for uid in winners:
        slug = tx = None
        if gw["kind"] == "premium":
            slug = secrets.token_urlsafe(12)
            _exec("INSERT INTO gift_codes (slug, from_id, days, date, to_id, from_chat_id, giveaway_id, giveaway_msg_id, "
                  "boost_chat_id, via_giveaway) VALUES (?,?,?,?,?,?,?,?,?,1)",
                  (slug, None, premium.months_to_days(gw["months"]), _now(), uid, gw["chat_id"], gid, gw["msg_id"],
                   gw["chat_id"]))
        else:
            tx = pay._add(uid, per, "giveaway_prize", 0, chat["title"] if chat else "Giveaway",
                          meta=json.dumps({"peer_channel": gw["chat_id"], "giveaway_post_id": gw["msg_id"]}))
        _exec("INSERT OR REPLACE INTO giveaway_winners (giveaway_id, user_id, slug, stars, tx_id) VALUES (?,?,?,?,?)",
              (gid, uid, slug, per or None, tx))
    unclaimed = gw["quantity"] - len(winners)
    refunded = 1 if not winners else 0
    if gw["kind"] == "stars" and unclaimed and creator is not None:
        pay._add(creator["id"], per * unclaimed, "giveaway_refund", 0, chat["title"] if chat else "Giveaway",
                 meta=json.dumps({"peer_channel": gw["chat_id"], "giveaway_post_id": gw["msg_id"]}))
    if refunded:
        _exec("DELETE FROM giveaway_boosts WHERE giveaway_id=?", (gid,))
    _exec("UPDATE giveaways SET winners_count=?, unclaimed=?, refunded=?, finish_date=?, state='finished' WHERE id=?",
          (len(winners), unclaimed, refunded, _now(), gid))
    gw = _row(gid)
    # the channel: results card + service message
    if chat is not None and creator is not None:
        try:
            card = db.send_chat_message(gw["creator_id"], chat["id"], "", media={"t": "giveaway_results", "id": gid},
                                        media_kind="giveaway_results")
            import velkryn.methods.messages.discussion as discussion
            discussion.set_reply(card["id"], gw["msg_id"], None)
            svc = mx._add_service(gw["creator_id"], None, chat["id"], "giveaway_results",
                                  {"stars": gw["kind"] == "stars", "winners": len(winners), "unclaimed": unclaimed},
                                  reply_to=gw["msg_id"])
            _exec("UPDATE giveaways SET results_msg_id=? WHERE id=?", (card["id"], gid))
            await _push_channel(None, creator, chat, [card["id"], svc["id"]])
        except Exception:
            logger.exception("giveaway results post")
    for uid in winners:
        try:
            w = _q("SELECT * FROM giveaway_winners WHERE giveaway_id=? AND user_id=?", (gid, uid)).fetchone()
            ch = [TL.from_dict(_H.chat_or_channel_tl(chat, uid))]
            if gw["kind"] == "premium":
                await _post_private(None, TELEGRAM_ID, uid, "gift_code",
                                    {"slug": w["slug"], "days": premium.months_to_days(gw["months"]), "boost_chat": gw["chat_id"],
                                     "via_giveaway": True, "giveaway_msg": gw["msg_id"]}, ch)
            else:
                await _post_private(None, TELEGRAM_ID, uid, "prize_stars",
                                    {"stars": per, "tx": w["tx_id"], "boost_chat": gw["chat_id"], "giveaway_msg": gw["msg_id"]}, ch)
        except Exception:
            logger.exception("giveaway: telling winner {u}", u=uid)
    logger.info("giveaway {g} finished: {w} winners, {u} unclaimed", g=gid, w=len(winners), u=unclaimed)
    return True


async def run_due(now: int | None = None) -> int:
    n = 0
    for r in _q("SELECT id FROM giveaways WHERE state='active' AND until_date<=? ORDER BY until_date", (now or _now(),)).fetchall():
        try:
            n += 1 if await finish(r[0]) else 0
        except Exception:
            logger.exception("giveaway finish")
    return n


async def finish_now(gid: int) -> bool:
    _exec("UPDATE giveaways SET until_date=? WHERE id=? AND state='active'", (_now(), gid))
    return await finish(gid)


def cancel(gid: int) -> dict:
    """Refund of the purchase behind a giveaway that is still running: it never finishes and its boosts go."""
    gw = _row(gid)
    if gw is None:
        return {"error": "unknown"}
    if gw["state"] != "active":
        return {"state": gw["state"]}
    _exec("UPDATE giveaways SET state='cancelled', refunded=1, finish_date=? WHERE id=?", (_now(), gid))
    _exec("DELETE FROM giveaway_boosts WHERE giveaway_id=?", (gid,))
    return {"cancelled": gid}


# ------------------------------------------------------------------ prepaid
def create_prepaid_giveaway(chat_id: int, kind: str, quantity: int, months: int | None = None, stars: int | None = None) -> int:
    """Operator API: a giveaway paid for but not launched yet (shown to the channel's admins, launch with
    payments.launchPrepaidGiveaway).  Its boosts count from now."""
    if kind == "premium" and months not in PREMIUM_MONTHS or kind not in ("premium", "stars") or quantity <= 0:
        raise ValueError("bad prepaid giveaway")
    if db.get_chat(chat_id) is None:
        raise ValueError("no such channel")
    spec = {"kind": kind, "months": months, "quantity": quantity, "stars": stars}
    n, secs = _boosts_of(spec)
    pid = secrets.randbits(62) or 1
    now = _now()
    _exec("INSERT INTO giveaway_prepaid (id, chat_id, kind, quantity, months, stars, boosts, date) VALUES (?,?,?,?,?,?,?,?)",
          (pid, chat_id, kind, quantity, months, stars, n, now))
    _exec("INSERT INTO giveaway_boosts (chat_id, prepaid_id, count, date, expires, stars) VALUES (?,?,?,?,?,?)",
          (chat_id, pid, n, now, now + secs, stars))
    return pid


def prepaid_tl(r) -> TL:
    if r["kind"] == "premium":
        return TL.from_dict({"_": "prepaidGiveaway", "id": r["id"], "months": r["months"], "quantity": r["quantity"], "date": r["date"]})
    return TL.from_dict({"_": "prepaidStarsGiveaway", "id": r["id"], "stars": r["stars"], "quantity": r["quantity"],
                         "boosts": r["boosts"], "date": r["date"]})


# ------------------------------------------------------------------ boosts
def extra_boost_count(chat_id: int) -> int:
    r = _q("SELECT COALESCE(SUM(count),0) FROM giveaway_boosts WHERE chat_id=? AND expires>?", (chat_id, _now())).fetchone()
    return int(r[0])


def boost_entries(chat_id: int) -> list[TL]:
    out = []
    for r in _q("SELECT * FROM giveaway_boosts WHERE chat_id=? AND expires>? ORDER BY date DESC", (chat_id, _now())).fetchall():
        d = {"_": "boost", "gift": bool(r["gift"]), "giveaway": r["giveaway_id"] is not None or r["prepaid_id"] is not None,
             "unclaimed": True, "id": f"gb{r['id']}", "date": r["date"], "expires": r["expires"], "multiplier": r["count"]}
        if r["giveaway_id"] is not None:
            gw = _row(r["giveaway_id"])
            if gw and gw["msg_id"]:
                d["giveaway_msg_id"] = gw["msg_id"]
        if r["stars"]:
            d["stars"] = r["stars"]
        if not (d["gift"] or d["giveaway"]):
            continue
        if d["giveaway"] and "giveaway_msg_id" not in d:
            d["giveaway_msg_id"] = 0
        out.append(TL.from_dict(d))
    return out


# ------------------------------------------------------------------ TL
def media_tl(media: dict, row: dict, viewer_id):
    t = media.get("t")
    if t == "giveaway":
        gw = _row(media["id"])
        if gw is None:
            return TL.from_dict({"_": "messageMediaUnsupported"})
        d = {"_": "messageMediaGiveaway", "only_new_subscribers": bool(gw["only_new"]),
             "winners_are_visible": bool(gw["visible"]), "channels": _chats_of(gw), "quantity": gw["quantity"],
             "until_date": gw["until_date"]}
        if _countries_of(gw):
            d["countries_iso2"] = _countries_of(gw)
        if gw["prize"]:
            d["prize_description"] = gw["prize"]
        if gw["kind"] == "premium":
            d["months"] = gw["months"]
        else:
            d["stars"] = gw["stars"]
        return TL.from_dict(d)
    if t == "giveaway_results":
        gw = _row(media["id"])
        if gw is None:
            return TL.from_dict({"_": "messageMediaUnsupported"})
        ws = [r[0] for r in _q("SELECT user_id FROM giveaway_winners WHERE giveaway_id=? ORDER BY rowid LIMIT ?",
                               (gw["id"], MAX_WINNERS_SHOWN)).fetchall()] if gw["visible"] else []
        d = {"_": "messageMediaGiveawayResults", "only_new_subscribers": bool(gw["only_new"]), "refunded": bool(gw["refunded"]),
             "channel_id": gw["chat_id"], "launch_msg_id": gw["msg_id"] or 0, "winners_count": gw["winners_count"],
             "unclaimed_count": gw["unclaimed"], "winners": ws, "until_date": gw["until_date"]}
        if json.loads(gw["extra"] or "[]"):
            d["additional_peers_count"] = len(json.loads(gw["extra"]))
        if gw["prize"]:
            d["prize_description"] = gw["prize"]
        if gw["kind"] == "premium":
            d["months"] = gw["months"]
        else:
            d["stars"] = gw["stars"]
        return TL.from_dict(d)
    return None


def action_tl(action_type: str, data: dict):
    try:
        if action_type == "giveaway_launch":
            d = {"_": "messageActionGiveawayLaunch"}
            if data.get("stars"):
                d["stars"] = data["stars"]
            return TL.from_dict(d)
        if action_type == "giveaway_results":
            return TL.from_dict({"_": "messageActionGiveawayResults", "stars": bool(data.get("stars")),
                                 "winners_count": data.get("winners", 0), "unclaimed_count": data.get("unclaimed", 0)})
        if action_type == "gift_code":
            d = {"_": "messageActionGiftCode", "via_giveaway": bool(data.get("via_giveaway")), "days": data["days"],
                 "slug": data["slug"], "unclaimed": False}
            if data.get("boost_chat"):
                d["boost_peer"] = _peer_channel(data["boost_chat"])
            if data.get("currency") and data.get("amount"):
                d["currency"], d["amount"] = data["currency"], int(data["amount"])
            if data.get("message"):
                m = data["message"]
                d["message"] = _text_tl(m["text"], [TL.from_dict(e) for e in m.get("entities") or []])
            return TL.from_dict(d)
        if action_type == "prize_stars":
            return TL.from_dict({"_": "messageActionPrizeStars", "unclaimed": False, "stars": data["stars"],
                                 "transaction_id": data.get("tx") or "", "boost_peer": _peer_channel(data["boost_chat"]),
                                 "giveaway_msg_id": data["giveaway_msg"]})
    except Exception:
        logger.exception("giveaways.action_tl")
        return TL.from_dict({"_": "messageActionEmpty"})
    return None


def check_gift_code_fields(r, me) -> dict:
    """Extra fields for payments.checkedGiftCode from a gift_codes row."""
    d = {"date": r["date"], "days": r["days"], "chats": [], "users": []}
    uids = []
    if r["from_chat_id"]:
        d["from_id"] = _peer_channel(r["from_chat_id"])
        c = db.get_chat(r["from_chat_id"])
        if c:
            d["chats"] = [TL.from_dict(_H.chat_or_channel_tl(c, me["id"]))]
    elif r["from_id"]:
        d["from_id"] = TL.from_dict({"_": "peerUser", "user_id": r["from_id"]})
        uids.append(r["from_id"])
    if r["via_giveaway"]:
        d["via_giveaway"] = True
        if r["giveaway_msg_id"]:
            d["giveaway_msg_id"] = r["giveaway_msg_id"]
    to = r["used_by"] or r["to_id"]
    if to:
        d["to_id"] = to
    if r["used_by"]:
        d["used_date"] = r["used_date"]
    if uids:
        d["users"] = _H.users_tl_for_ids(uids, me)
    return d


def on_code_applied(r, uid: int) -> None:
    if r["giveaway_id"]:
        _exec("UPDATE giveaway_winners SET claimed=1 WHERE giveaway_id=? AND user_id=?", (r["giveaway_id"], uid))


def info_tl(gw: dict, uid: int):
    ok, why = eligibility(gw, uid)
    if gw["state"] in ("finished", "cancelled"):
        w = _q("SELECT * FROM giveaway_winners WHERE giveaway_id=? AND user_id=?", (gw["id"], uid)).fetchone()
        act = _q("SELECT COUNT(*) FROM giveaway_winners WHERE giveaway_id=? AND claimed=1", (gw["id"],)).fetchone()[0]
        d = {"_": "payments.giveawayInfoResults", "winner": w is not None, "refunded": bool(gw["refunded"]),
             "start_date": gw["start_date"], "finish_date": gw["finish_date"] or gw["until_date"],
             "winners_count": gw["winners_count"]}
        if gw["kind"] == "premium":
            d["activated_count"] = act
            if w is not None and w["slug"]:
                d["gift_code_slug"] = w["slug"]
        elif w is not None:
            d["stars_prize"] = w["stars"]
        return TL.from_dict(d)
    d = {"_": "payments.giveawayInfo", "participating": ok, "preparing_results": gw["until_date"] <= _now(),
         "start_date": gw["start_date"]}
    if "joined_too_early" in why:
        d["joined_too_early_date"] = why["joined_too_early"]
    if "admin_chat" in why:
        d["admin_disallowed_chat_id"] = why["admin_chat"]
    if "country" in why:
        d["disallowed_country"] = why["country"]
    return TL.from_dict(d)


# ------------------------------------------------------------------ registration
def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    import velkryn.methods.payments.gifts as gifts
    import velkryn.methods.stats.stats_boosts as sb
    init_tables(db.get_conn())
    helpers.media_renderers.append(media_tl)

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    # ---- boosts: count and status
    if not getattr(sb.boost_count, "_gw", False):
        orig_count = sb.boost_count

        def boost_count(chat_id):
            return orig_count(chat_id) + extra_boost_count(chat_id)
        boost_count._gw = True
        sb.boost_count = boost_count

    def wrap(name, fn):
        chain = pilt.handlers.get(name)
        if chain:
            orig = chain[0]
            chain[0] = fn(orig)

    def _kind(res):
        return res.get("_") if isinstance(res, dict) else getattr(res, "_", None)

    def _set(res, k, v):
        if isinstance(res, dict):
            res[k] = v
        else:
            setattr(res, k, v)

    def _get(res, k):
        return res[k] if isinstance(res, dict) else getattr(res, k)

    def status_wrap(orig):
        async def handler(client, request, session_id):
            res = await orig(client, request, session_id)
            me = helpers.current_user(client)
            r = helpers.resolve_input_peer(request.obj.peer, me) if me else None
            if _kind(res) != "premium.boostsStatus" or r is None or r[0] != "chat":
                return res
            cid = r[1]["id"]
            gb = extra_boost_count(cid)
            if gb:
                _set(res, "gift_boosts", gb)
            if _is_admin(cid, me["id"]):
                pre = _q("SELECT * FROM giveaway_prepaid WHERE chat_id=? ORDER BY date", (cid,)).fetchall()
                if pre:
                    _set(res, "prepaid_giveaways", [prepaid_tl(p) for p in pre])
            return res
        return handler

    def list_wrap(orig):
        async def handler(client, request, session_id):
            res = await orig(client, request, session_id)
            me = helpers.current_user(client)
            r = helpers.resolve_input_peer(request.obj.peer, me) if me else None
            if _kind(res) != "premium.boostsList" or r is None or r[0] != "chat" or request.obj.offset:
                return res
            extra = boost_entries(r[1]["id"])
            if extra:
                _set(res, "boosts", extra + list(_get(res, "boosts")))
                _set(res, "count", _get(res, "count") + len(extra))
            return res
        return handler

    def install_boost_wraps():
        """premium.* is registered after payments.*: called from __main__ right after stats_boosts.register."""
        wrap("premium.getBoostsStatus", status_wrap)
        wrap("premium.getBoostsList", list_wrap)

    pilt.install_giveaway_boost_wraps = install_boost_wraps

    # ---- options with store products
    import velkryn.methods.payments.store_receipts as sr

    def options_wrap(orig):
        async def handler(client, request, session_id):
            me, e = need(client)
            if e:
                return e
            users = (1,)
            if g(request.obj, "boost_peer", None) is not None:
                try:
                    _channel_of(me, request.obj.boost_peer)
                except GiveawayError as ex:
                    return err(400, str(ex))
                users = GIFT_USERS
            out = []
            for u in users:
                for m, cents in pay.PREMIUM_MONTHS:
                    d = {"_": "premiumGiftCodeOption", "users": u, "months": m, "currency": "USD", "amount": cents * u}
                    prod = sr.gift_code_product(m, u)
                    if prod:
                        d["store_product"] = prod
                    out.append(TL.from_dict(d))
            if g(request.obj, "boost_peer", None) is None:
                # Premium for ONE friend can also be paid in Stars (inputInvoicePremiumGiftStars): the apps take the
                # Stars price of the Gift Premium sheet from the currency="XTR" options of this list.
                from velkryn.methods.payments.gifts import PREMIUM_STARS
                for m in sorted(PREMIUM_STARS):
                    out.append(TL.from_dict({"_": "premiumGiftCodeOption", "users": 1, "months": m,
                                             "currency": "XTR", "amount": PREMIUM_STARS[m]}))
            return {"_": "vector", "data": out}
        return handler

    wrap("payments.getPremiumGiftCodeOptions", options_wrap)

    # ---- payments_final: gift codes and giveaway info / prepaid
    @pilt.on_message("payments.getGiveawayInfo")
    async def get_giveaway_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = helpers.resolve_input_peer(request.obj.peer, me)
        if r is None:
            return err(400, "PEER_ID_INVALID")
        gw = by_msg(request.obj.msg_id) if r[0] == "chat" else None
        if gw is None or gw["chat_id"] != r[1]["id"]:
            return err(400, "MESSAGE_ID_INVALID")
        return info_tl(gw, me["id"])

    @pilt.on_message("payments.launchPrepaidGiveaway")
    async def launch_prepaid(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        try:
            chat = _channel_of(me, request.obj.peer)
            pre = _q("SELECT * FROM giveaway_prepaid WHERE id=? AND chat_id=?", (request.obj.giveaway_id, chat["id"])).fetchone()
            if pre is None:
                return err(400, "GIVEAWAY_ID_INVALID")
            p = request.obj.purpose
            want = "inputStorePaymentPremiumGiveaway" if pre["kind"] == "premium" else "inputStorePaymentStarsGiveaway"
            if getattr(p, "_", "") != want:
                return err(400, "PURPOSE_INVALID")
            if pre["kind"] == "stars":
                if int(p.stars) != pre["stars"] or int(p.users) != pre["quantity"]:
                    return err(400, "PURPOSE_INVALID")
                spec = spec_from_purpose(me, p)
            else:
                spec = spec_from_purpose(me, p, months=pre["months"], quantity=pre["quantity"])
            if spec["chat_id"] != chat["id"]:
                return err(400, "BOOST_PEER_INVALID")
            res, _ = await launch(client, me, spec, "prepaid", prepaid_id=pre["id"])
            return res
        except GiveawayError as ex:
            return err(400, str(ex))

    # ---- forms: Stars-paid giveaways, store-only forms, Google Pay / Apple Pay receipts
    orig_inv = dict(pilt.gift_invoice_handlers)

    def giveaway_form_spec(me, inv):
        t = getattr(inv, "_", "")
        p = getattr(inv, "purpose", None)
        pt = getattr(p, "_", "")
        if t == "inputInvoicePremiumGiftCode" and pt == "inputStorePaymentPremiumGiveaway":
            months, qty = inv.option.months, inv.option.users
            if months not in gifts.PREMIUM_STARS:
                return None, "MONTHS_INVALID"
            spec = spec_from_purpose(me, p, months=months, quantity=qty)
            return {"kind": "gw_launch", "g": spec, "total": gifts.PREMIUM_STARS[months] * qty,
                    "label": "Premium giveaway"}, None
        if t == "inputInvoiceStars" and pt == "inputStorePaymentStarsGiveaway":
            spec = spec_from_purpose(me, p)
            return {"kind": "gw_launch", "g": spec, "total": spec["stars"], "label": "Stars giveaway"}, None
        if t == "inputInvoiceStars" and pt in ("inputStorePaymentStarsTopup", "inputStorePaymentStarsGift"):
            return {"kind": "store_only", "total": int(p.amount), "currency": p.currency, "label": "Stars"}, None
        return None, None

    def form_invoice(spec):
        if spec["kind"] == "store_only":
            return TL.from_dict({"_": "invoice", "currency": spec["currency"], "flags": 0,
                                 "prices": [TL.from_dict({"_": "labeledPrice", "label": spec["label"], "amount": spec["total"]})]})
        return gifts_form_tl([(spec["label"], spec["total"])])

    def gifts_form_tl(prices):
        return TL.from_dict({"_": "invoice", "currency": "XTR", "flags": 0, "prices": [
            TL.from_dict({"_": "labeledPrice", "label": lbl, "amount": int(a)}) for lbl, a in prices]})

    def wrap_inv(name, fn):
        prev = orig_inv.get(name)

        async def h(client, request, session_id):
            r = await fn(client, request, session_id)
            if r is not None:
                return r
            return await prev(client, request, session_id) if prev else None
        pilt.gift_invoice_handlers[name] = h

    async def get_form(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        try:
            spec, bad = giveaway_form_spec(me, request.obj.invoice)
        except GiveawayError as ex:
            return err(400, str(ex))
        if bad:
            return err(400, bad)
        if spec is None:
            return None
        fid = secrets.randbits(63) or 1
        _exec("INSERT INTO store_forms (form_id, user_id, spec, date) VALUES (?,?,?,?)", (fid, me["id"], json.dumps(spec), _now()))
        return {"_": "payments.paymentFormStarGift", "form_id": fid, "invoice": form_invoice(spec)}

    async def validate_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        try:
            spec, bad = giveaway_form_spec(me, request.obj.invoice)
        except GiveawayError as ex:
            return err(400, str(ex))
        if bad:
            return err(400, bad)
        return {"_": "payments.validatedRequestedInfo"} if spec else None

    def my_form(me, form_id):
        r = _q("SELECT * FROM store_forms WHERE form_id=? AND user_id=?", (form_id, me["id"])).fetchone()
        return dict(r) if r else None

    async def pay_form(client, request, session_id, creds=None):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        f = my_form(me, o.form_id)
        if f is None:
            return None
        if f["paid"]:
            return err(400, "FORM_ALREADY_PAID")
        stored = json.loads(f["spec"])
        store, data = pilt.store_credentials_receipt(creds) if creds is not None else (None, None)
        try:
            spec, bad = giveaway_form_spec(me, o.invoice)
        except GiveawayError as ex:
            return err(400, str(ex))
        if bad or spec is None or {k: v for k, v in stored.items()} != spec:
            return err(400, bad or "FORM_ID_INVALID")
        if store is not None:                                   # a Play / App Store receipt pays the invoice
            shim = SimpleNamespace(obj=SimpleNamespace(purpose=o.invoice.purpose))
            res = await pilt.store_assign(client, shim, store, data)
            if isinstance(res, dict) and res.get("_") == "rpc_error":
                return res
        elif spec["kind"] != "gw_launch":
            return err(400, "PAYMENT_PROVIDER_INVALID")         # store-only form: needs a receipt
        else:
            if pay.balance_of(me["id"]) < spec["total"]:
                return err(400, "BALANCE_TOO_LOW")
            try:
                gs = spec["g"]
                _ = _channel_of(me, o.invoice.purpose.boost_peer)
                pay._add(me["id"], -spec["total"], "giveaway_launch", 0, spec["label"],
                         meta=json.dumps({"peer_channel": gs["chat_id"]}))
                try:
                    res, _gid = await launch(client, me, gs, "stars", paid_stars=spec["total"])
                except Exception:
                    pay._add(me["id"], spec["total"], "giveaway_refund", 0, spec["label"], is_refund=True)
                    raise
            except GiveawayError as ex:
                return err(400, str(ex))
        _exec("UPDATE store_forms SET paid=1 WHERE form_id=?", (o.form_id,))
        return {"_": "payments.paymentResult", "updates": res}

    async def send_stars(client, request, session_id):
        return await pay_form(client, request, session_id)

    async def send_payment(client, request, session_id):
        cr = g(request.obj, "credentials", None)
        if cr is not None and getattr(cr, "_", "") in ("inputPaymentCredentialsGooglePay", "inputPaymentCredentialsApplePay"):
            return await pay_form(client, request, session_id, creds=cr)
        if cr is not None and getattr(cr, "_", "") != "inputPaymentCredentialsStars":
            me = helpers.current_user(client)
            if me and my_form(me, request.obj.form_id):
                return err(400, "PAYMENT_PROVIDER_INVALID")     # bank cards are not available
        return await pay_form(client, request, session_id)

    wrap_inv("payments.getPaymentForm", get_form)
    wrap_inv("payments.validateRequestedInfo", validate_info)
    wrap_inv("payments.sendStarsForm", send_stars)
    wrap_inv("payments.sendPaymentForm", send_payment)

    async def loop():
        while True:
            await asyncio.sleep(SWEEP)
            try:
                await run_due()
            except Exception:
                logger.exception("giveaway sweep")

    try:
        asyncio.get_running_loop().create_task(loop())
    except RuntimeError:
        pass
