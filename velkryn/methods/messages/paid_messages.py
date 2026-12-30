"""Paid messages to users (layer 222, https://core.telegram.org/api/paid-messages).

A Premium user sets a price in Stars with ``account.setGlobalPrivacySettings(noncontact_peers_paid_stars)``.  From then
on everybody who is not exempt must pay that price per message:

* exempt: contacts of the recipient, users the recipient wrote to first, users added with
  ``account.toggleNoPaidMessagesException``, bots, the recipient themselves;
* ``messages.sendMessage / sendMedia / sendMultiMedia / forwardMessages`` to such a user need ``allow_paid_stars`` of at
  least price x messages, otherwise the answer is ``403 ALLOW_PAYMENT_REQUIRED_<amount>`` (more than needed is fine:
  only the real price is charged); not enough Stars -> ``400 BALANCE_TOO_LOW``;
* the sender pays the full amount, the recipient gets it minus the commission
  (``VELKRYN_PAID_MSG_COMMISSION_PERMILLE``, default 850 = 85 %);
* ``userFull.send_paid_messages_stars`` is what *this* viewer must pay (unset when exempt), ``user.send_paid_messages_stars``
  is the plain price;
* ``account.getPaidMessagesRevenue`` = Stars the user paid for messages to me, not refunded yet (``parent_peer`` limits it
  to a channel's direct messages);
* ``account.toggleNoPaidMessagesException(refund_charged)`` returns everything that user paid (sender gets the full
  amount back, recipient gives back what they received) and the user becomes exempt.

Installed like send_limits: the guards wrap the first handler of each method.
"""
from __future__ import annotations

import asyncio
import os
import time
import weakref

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL

MAX_PRICE = int(os.environ.get("VELKRYN_PAID_MSG_MAX_STARS", "10000"))
COMMISSION = int(os.environ.get("VELKRYN_PAID_MSG_COMMISSION_PERMILLE", "850"))
REQUIRE_PREMIUM = os.environ.get("VELKRYN_PAID_MSG_REQUIRE_PREMIUM", "1") != "0"

# Один отправитель платит последовательно: между проверкой цены/баланса и списанием есть await (сама отправка), и
# параллельные сообщения иначе видели бы временный контакт, созданный первым из них (бесплатно), либо тратили бы одни и те же Stars.
_SEND_LOCKS: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()


def _sender_lock(uid: int) -> asyncio.Lock:
    lk = _SEND_LOCKS.get(uid)
    if lk is None:
        lk = _SEND_LOCKS[uid] = asyncio.Lock()
    return lk


SEND_METHODS = ("messages.sendMessage", "messages.sendMedia", "messages.sendMultiMedia", "messages.forwardMessages")


def _q(sql, params=()):
    return db.get_conn().execute(sql, params)


def _exec(sql, params=()):
    conn = db.get_conn()
    cur = conn.execute(sql, params)
    conn.commit()
    return cur


def init_tables() -> None:
    conn = db.get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS paid_dm_settings (user_id INTEGER PRIMARY KEY, stars INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS paid_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id INTEGER NOT NULL, recipient_id INTEGER NOT NULL,
            parent_id INTEGER NOT NULL DEFAULT 0, stars INTEGER NOT NULL, received INTEGER NOT NULL,
            count INTEGER NOT NULL DEFAULT 1, date INTEGER NOT NULL, refunded INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS paid_msg_stars (msg_id INTEGER PRIMARY KEY, stars INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_paid_msg_rcpt ON paid_messages(recipient_id, sender_id, parent_id, refunded);
    """)
    conn.commit()


# ------------------------------------------------------------------ model
def get_price(uid: int) -> int:
    r = _q("SELECT stars FROM paid_dm_settings WHERE user_id=?", (uid,)).fetchone()
    return int(r[0]) if r else 0


def set_price(uid: int, stars: int) -> None:
    _exec("INSERT INTO paid_dm_settings (user_id, stars) VALUES (?,?) "
          "ON CONFLICT(user_id) DO UPDATE SET stars=excluded.stars", (uid, stars))


def required_for(sender_id: int, recipient_id: int) -> int:
    """Stars per message `sender_id` has to pay to write to `recipient_id` (0 = free)."""
    if sender_id == recipient_id:
        return 0
    price = get_price(recipient_id)
    if price <= 0:
        return 0
    sender = db.get_user(sender_id)
    if sender is None or sender.get("bot"):
        return 0
    import velkryn.methods.db.contacts_db as kdb
    if kdb.is_contact(recipient_id, sender_id):
        return 0
    from velkryn.methods.account.account_biz import has_no_paid_exception
    if has_no_paid_exception(recipient_id, sender_id):
        return 0
    # privacy key "Who can message me for free" (only when the owner configured it: unset = nobody)
    if db.get_privacy_rule(recipient_id, "NoPaidMessages") is not None and \
            db.check_privacy(recipient_id, "NoPaidMessages", sender_id):
        return 0
    if _q("SELECT 1 FROM messages WHERE from_user_id=? AND to_user_id=? LIMIT 1",
          (recipient_id, sender_id)).fetchone() is not None:
        return 0
    return price


def mono_required_for(sender_id: int, mf: dict) -> int:
    """Stars per message to write into a channel's direct messages (monoforum `mf`); 0 = free."""
    import velkryn.methods.messages.monoforum as mono
    ch = mono.channel_of(mf)
    if ch is None:
        return 0
    price = int(ch.get("paid_messages_stars") or 0)
    if price <= 0 or mono.is_admin(mf, sender_id) or ch["creator_id"] == sender_id:
        return 0
    if has_mono_exception(ch["id"], sender_id):
        return 0
    return price


def has_mono_exception(channel_id: int, user_id: int) -> bool:
    return _q("SELECT 1 FROM no_paid_exceptions WHERE parent_id=? AND user_id=? LIMIT 1",
              (channel_id, user_id)).fetchone() is not None


def revenue(recipient_id: int, user_id: int, parent_id: int = 0) -> int:
    if parent_id:
        r = _q("SELECT COALESCE(SUM(stars),0) FROM paid_messages WHERE parent_id=? AND sender_id=? AND refunded=0",
               (parent_id, user_id)).fetchone()
    else:
        r = _q("SELECT COALESCE(SUM(stars),0) FROM paid_messages WHERE recipient_id=? AND sender_id=? AND parent_id=0 "
               "AND refunded=0", (recipient_id, user_id)).fetchone()
    return int(r[0])


def _account(recipient_id: int, parent_id: int) -> int:
    """Stars account that is paid: the user, or the channel (-id) for its direct messages."""
    return -parent_id if parent_id else recipient_id


def charge(sender_id: int, recipient_id: int, total: int, count: int = 1, parent_id: int = 0) -> int:
    """Debit the sender, credit the recipient (minus commission), write the ledger.  Returns the recipient's share."""
    import velkryn.methods.payments.payments as pay
    got = total * COMMISSION // 1000
    acct = _account(recipient_id, parent_id)
    pay._add(sender_id, -total, "paid_message", 0 if parent_id else recipient_id, "Paid message")
    if got > 0:
        pay._add(acct, got, "paid_message_in", sender_id, "Paid message")
    _exec("INSERT INTO paid_messages (sender_id, recipient_id, parent_id, stars, received, count, date) "
          "VALUES (?,?,?,?,?,?,?)", (sender_id, recipient_id, parent_id, total, got, count, int(time.time())))
    return got


def refund(recipient_id: int, user_id: int, parent_id: int = 0) -> tuple[int, int]:
    """Give everything back.  Returns (messages, stars)."""
    import velkryn.methods.payments.payments as pay
    if parent_id:
        rows = _q("SELECT * FROM paid_messages WHERE parent_id=? AND sender_id=? AND refunded=0",
                  (parent_id, user_id)).fetchall()
    else:
        rows = _q("SELECT * FROM paid_messages WHERE recipient_id=? AND sender_id=? AND parent_id=0 AND refunded=0",
                  (recipient_id, user_id)).fetchall()
    n = stars = 0
    for r in sorted(rows, key=lambda x: x["id"]):
        acct = _account(r["recipient_id"], r["parent_id"])
        # получатель мог уже потратить заработанное: возврат отправителю без списания с получателя создал бы Stars из воздуха
        if r["received"] > 0 and pay.balance_of(acct) < r["received"]:
            continue
        pay._add(user_id, r["stars"], "paid_message", 0 if r["parent_id"] else r["recipient_id"],
                 "Paid message refund", is_refund=True)
        if r["received"] > 0:
            pay._add(acct, -r["received"], "paid_message_in", user_id, "Paid message refund", is_refund=True)
        _exec("UPDATE paid_messages SET refunded=1 WHERE id=?", (r["id"],))
        n += r["count"]
        stars += r["stars"]
    return n, stars


def message_extras(row: dict, viewer_id: int) -> dict:
    """``message.paid_message_stars``: what the sender paid for this message (the same for both sides)."""
    if row.get("action_type"):
        return {}
    r = _q("SELECT stars FROM paid_msg_stars WHERE msg_id=?", (row["id"],)).fetchone()
    return {"paid_message_stars": int(r[0])} if r else {}


def _new_message_ids(res, sender_id: int) -> list[int]:
    """Ids of the messages the sender just created, taken from the Updates answer of a send method."""
    res = _as_tl(res)
    out = []
    items = list(getattr(res, "updates", None) or [])
    for u in items:
        t = getattr(u, "_", "")
        if t in ("updateNewMessage", "updateNewChannelMessage", "updateNewScheduledMessage"):
            m = getattr(u, "message", None)
            fid = getattr(getattr(m, "from_id", None), "user_id", None)
            if m is not None and getattr(m, "out", False) or fid == sender_id:
                out.append(m.id)
    if not out and getattr(res, "_", "") == "updateShortSentMessage":
        out.append(res.id)
    return out


def mark_paid(msg_ids, stars: int) -> None:
    for mid in msg_ids:
        _exec("INSERT OR REPLACE INTO paid_msg_stars (msg_id, stars) VALUES (?,?)", (mid, stars))


# ------------------------------------------------------------------ helpers
def _err(code: int, msg: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _is_error(res) -> bool:
    return (res.get("_") if isinstance(res, dict) else getattr(res, "_", None)) == "rpc_error"


def _as_tl(res):
    return TL.from_dict(res) if isinstance(res, dict) else res


def _user_items(res):
    """User objects inside a getUsers / getFullUser answer."""
    if res is None:
        return []
    if isinstance(res, (list, tuple)):
        return list(res)
    if getattr(res, "_", None) == "vector":
        return list(res.data)
    return list(getattr(res, "users", None) or [])


def install(pilt, current_user, resolve_input_peer) -> None:
    init_tables()

    async def push_balance(uid: int) -> None:
        try:
            import velkryn.methods.payments.payments as pay
            import velkryn.methods.messages.messages_ext as mx
            h = mx._H
            upd = TL.from_dict({"_": "updateStarsBalance", "balance": TL.from_dict(
                {"_": "starsAmount", "amount": int(pay.balance_of(uid)), "nanos": 0})})
            user = db.get_user(uid)
            env = TL.from_dict(h.build_updates([upd], h.users_tl_for_ids({uid}, user), [], int(time.time())))
            await pilt.push_to_users({uid}, env)
        except Exception:
            logger.exception("paid messages: balance update failed")

    # ---- sending
    def guard(orig, name):
        async def paying(client, request, session_id):
            lock = None
            try:
                me0 = current_user(client)
                o0 = request.obj
                peer0 = getattr(o0, "peer", None) or getattr(o0, "to_peer", None)
                if me0 is not None and peer0 is not None:
                    r0 = resolve_input_peer(peer0, me0)
                    if r0 is not None and ((r0[0] == "user" and get_price(r0[1]["id"]) > 0)
                                           or (r0[0] == "chat" and r0[1].get("monoforum_of"))):
                        lock = _sender_lock(me0["id"])
            except Exception:
                logger.exception("paid messages lock selection failed")
            if lock is None:
                return await paying_inner(client, request, session_id)
            async with lock:
                return await paying_inner(client, request, session_id)

        async def paying_inner(client, request, session_id):
            total = per = count = parent = 0
            me = target = None
            auto_contact = False
            try:
                me = current_user(client)
                o = request.obj
                peer = getattr(o, "peer", None) or getattr(o, "to_peer", None)
                if me is not None and peer is not None:
                    resolved = resolve_input_peer(peer, me)
                    n = 1
                    if name == "messages.sendMultiMedia":
                        n = max(1, len(getattr(o, "multi_media", None) or []))
                    elif name == "messages.forwardMessages":
                        n = max(1, len(getattr(o, "id", None) or []))
                    if resolved is not None and resolved[0] == "user":
                        target = resolved[1]
                        per = required_for(me["id"], target["id"])
                    elif resolved is not None and resolved[0] == "chat" and resolved[1].get("monoforum_of"):
                        target = resolved[1]
                        per = mono_required_for(me["id"], target)
                        parent = target["monoforum_of"]
                    if per:
                        total, count = per * n, n
                        if int(getattr(o, "allow_paid_stars", None) or 0) < total:
                            return _err(403, f"ALLOW_PAYMENT_REQUIRED_{total}")
                        import velkryn.methods.payments.payments as pay
                        if pay.balance_of(me["id"]) < total:
                            return _err(400, "BALANCE_TOO_LOW")
                        if not parent:
                            import velkryn.methods.db.contacts_db as kdb
                            # sending a first message auto-adds both people to each other's address book;
                            # a payer must not become a free contact because of it
                            auto_contact = kdb.get_contact(target["id"], me["id"]) is None
            except Exception:
                logger.exception("paid messages check failed")
                total = 0
            res = await orig(client, request, session_id)
            if total and res is not None and not _is_error(res):
                try:
                    charge(me["id"], 0 if parent else target["id"], total, count, parent)
                    mark_paid(_new_message_ids(res, me["id"]), per)
                    # clients show the Stars balance from updateStarsBalance; without it the payment looks like it
                    # never happened until the balance screen is reopened
                    await push_balance(me["id"])
                    if not parent:
                        await push_balance(target["id"])
                    if auto_contact:
                        import velkryn.methods.db.contacts_db as kdb
                        kdb.delete_contacts(target["id"], [me["id"]])
                except Exception:
                    logger.exception("paid messages charge failed")
            return res
        paying.__wrapped__ = orig
        return paying

    # ---- global privacy settings (price)
    def with_price(res, uid):
        if res is None or _is_error(res):
            return res
        res = _as_tl(res)
        p = get_price(uid)
        res.noncontact_peers_paid_stars = p or None
        return res

    def settings_get(orig):
        async def get(client, request, session_id):
            me = current_user(client)
            res = await orig(client, request, session_id)
            return with_price(res, me["id"]) if me is not None else res
        return get

    def settings_set(orig):
        async def set_(client, request, session_id):
            me = current_user(client)
            if me is None:
                return await orig(client, request, session_id)
            price = int(getattr(request.obj.settings, "noncontact_peers_paid_stars", None) or 0)
            if price:
                if not 1 <= price <= MAX_PRICE:
                    return _err(400, "STARS_INVALID")
                import velkryn.methods.premium.premium as premium_mod
                if REQUIRE_PREMIUM and not premium_mod.is_premium(me["id"]):
                    return _err(403, "PREMIUM_ACCOUNT_REQUIRED")
            res = await orig(client, request, session_id)
            if res is None or _is_error(res):
                return res
            set_price(me["id"], price)
            return with_price(res, me["id"])
        return set_

    # ---- price visible to other users
    def users_wrap(orig, full):
        async def users(client, request, session_id):
            res = await orig(client, request, session_id)
            if res is None or _is_error(res):
                return res
            res = _as_tl(res)
            me = current_user(client)
            if me is None:
                return res
            for u in _user_items(res):
                uid = getattr(u, "id", None)
                if getattr(u, "_", None) == "user" and uid and uid != me["id"]:
                    p = required_for(me["id"], uid)       # what THIS viewer pays; nothing when exempt
                    u.send_paid_messages_stars = p or None
            if full and getattr(res, "full_user", None) is not None:
                fu = res.full_user
                if fu.id != me["id"]:
                    fu.send_paid_messages_stars = required_for(me["id"], fu.id) or None
            return res
        return users

    # ---- revenue + refunds
    def parent_id_of(me, o):
        if getattr(o, "parent_peer", None) is None:
            return 0
        resolved = resolve_input_peer(o.parent_peer, me)
        return resolved[1]["id"] if resolved is not None and resolved[0] == "chat" else 0

    def revenue_wrap(orig):
        async def rev(client, request, session_id):
            res = await orig(client, request, session_id)          # auth, parent / user validation
            if res is None or _is_error(res):
                return res
            me = current_user(client)
            uid = getattr(request.obj.user_id, "user_id", None)
            if me is None or not uid:
                return res
            return {"_": "account.paidMessagesRevenue", "stars_amount": revenue(me["id"], uid, parent_id_of(me, request.obj))}
        return rev

    async def push_updates(uids, updates, me, exclude=None):
        import velkryn.methods.messages.messages_ext as mx
        h = mx._H
        env = TL.from_dict(h.build_updates(updates, h.users_tl_for_ids(set(uids) | {me["id"]}, me), [], int(time.time())))
        await pilt.push_to_users(set(uids), env)

    def toggle_wrap(orig):
        async def toggle(client, request, session_id):
            o = request.obj
            me = current_user(client)
            uid = getattr(o.user_id, "user_id", None)
            want_refund = bool(getattr(o, "refund_charged", None))
            parent = parent_id_of(me, o) if me is not None else 0
            res = await orig(client, request, session_id)
            if me is None or not uid or res is None or _is_error(res):
                return res
            if want_refund:
                try:
                    n, stars = refund(me["id"], uid, parent)
                    if n and not parent:
                        # messageActionPaidMessagesRefunded in the private chat
                        import velkryn.methods.messages.messages_ext as mx
                        target = db.get_user(uid)
                        svc = mx._add_service(me["id"], uid, None, "paid_messages_refunded", {"count": n, "stars": stars})
                        await mx._sync(client, me, "user", target, [mx._new_msg_update(me, "user", target, svc)])
                except Exception:
                    logger.exception("paid messages refund failed")
            if parent:
                try:
                    # updateMonoForumNoPaidException to the other admins (and the admin's other sessions)
                    import velkryn.methods.messages.monoforum as mono
                    ch = db.get_chat(parent)
                    mf = db.get_chat(ch["linked_monoforum_id"]) if ch and ch.get("linked_monoforum_id") else None
                    if mf is not None:
                        exc = has_mono_exception(parent, uid)
                        d = {"_": "updateMonoForumNoPaidException", "channel_id": mf["id"],
                             "saved_peer_id": TL.from_dict({"_": "peerUser", "user_id": uid})}
                        if exc:
                            d["exception"] = True
                        await push_updates(mono.admin_ids(mf), [TL.from_dict(d)], me)
                except Exception:
                    logger.exception("paid messages monoforum exception update failed")
            return res
        return toggle

    plan = [("account.getGlobalPrivacySettings", settings_get), ("account.setGlobalPrivacySettings", settings_set),
            ("users.getFullUser", lambda f: users_wrap(f, True)), ("users.getUsers", lambda f: users_wrap(f, False)),
            ("account.getPaidMessagesRevenue", revenue_wrap), ("account.toggleNoPaidMessagesException", toggle_wrap)]
    n = 0
    for name in SEND_METHODS:
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = guard(chain[0], name)
            n += 1
    for name, mk in plan:
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = mk(chain[0])
            n += 1
    logger.info("Paid messages installed for {n} methods", n=n)
