"""The parts of layers 224/225 that only exist as *behaviour* (no new RPC of their own), finished here.

  messages.toggleNoForwards (+request_msg_id)   groups/channels: creator only, writes messageActionNoForwardsToggle and an
                                                admin-log entry. Private chats follow https://core.telegram.org/api/content-protection:
                                                either user may switch protection ON at once (Premium required; not bots/support);
                                                whoever enabled it can switch it off at once; the *other* user's "off" only sends a
                                                messageActionNoForwardsRequest to the enabler, who answers with request_msg_id
                                                (enabled=false accepts, enabled=true refuses; both emit a Toggle reply, answered
                                                requests become `expired`, a reused id -> REQUEST_MSG_EXPIRED). A Toggle is emitted
                                                only on a real change, except as the reply to a request. userFull gets
                                                noforwards_my_enabled / noforwards_peer_enabled. Messages are NOT flagged noforwards
                                                in private chats (that flag is bot-only there); forwardMessages is refused.
  message.from_rank                             the sender's tag (chat_participants.rank) in groups / supergroups
  message.guestchat_via_from                    on a bot's answer to a guest-chat query: the user who summoned the bot
  bots.createBot (managed bots)                 updateManagedBot (user_id, bot_id, qts) to the manager bot only
                                                (messageActionManagedBotCreated is the user's service message to the manager bot
                                                produced by messages.sendBotRequestedPeer, see messages_final)
  channelParticipantBanned.rank                 see __main__.to_tl_banned_participant
"""
from __future__ import annotations

import json
import time

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL

NOFORWARDS_TTL = 3 * 86400

_H = None


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _now() -> int:
    return int(time.time())


def _bool_tl(v: bool) -> TL:
    return TL.from_dict({"_": "boolTrue" if v else "boolFalse"})


def _conn():
    return db.get_conn()


def _pair(a: int, b: int) -> tuple[int, int]:
    return (a, b) if a < b else (b, a)


# --------------------------------------------------------------------------
# private chat "restrict saving content"
# --------------------------------------------------------------------------

def pair_noforwards(a: int, b: int) -> bool:
    x, y = _pair(a, b)
    return _conn().execute("SELECT 1 FROM user_noforwards WHERE a=? AND b=?", (x, y)).fetchone() is not None


def pair_enabler(a: int, b: int) -> int | None:
    """Who switched content protection on in the private chat a<->b (None = off)."""
    x, y = _pair(a, b)
    r = _conn().execute("SELECT enabler FROM user_noforwards WHERE a=? AND b=?", (x, y)).fetchone()
    return (r[0] or x) if r else None


def userfull_flags(me_id: int, other_id: int) -> dict:
    e = pair_enabler(me_id, other_id)
    return {"noforwards_my_enabled": True if e == me_id else None,
            "noforwards_peer_enabled": True if e is not None and e != me_id else None}


def _set_pair(a: int, b: int, on: bool, enabler: int | None = None) -> None:
    x, y = _pair(a, b)
    if on:
        _conn().execute("INSERT OR REPLACE INTO user_noforwards (a, b, since, enabler) VALUES (?,?,?,?)",
                        (x, y, _now(), enabler or a))
    else:
        _conn().execute("DELETE FROM user_noforwards WHERE a=? AND b=?", (x, y))
    _conn().commit()


def _init_tables() -> None:
    c = _conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS user_noforwards (a INTEGER NOT NULL, b INTEGER NOT NULL, since INTEGER NOT NULL,
                                                    enabler INTEGER, PRIMARY KEY (a, b));
        CREATE TABLE IF NOT EXISTS noforwards_requests (
            msg_id INTEGER PRIMARY KEY, from_id INTEGER NOT NULL, to_id INTEGER NOT NULL,
            new_value INTEGER NOT NULL, state INTEGER NOT NULL DEFAULT 0, date INTEGER NOT NULL);
    """)
    if "enabler" not in {r[1] for r in c.execute("PRAGMA table_info(user_noforwards)")}:
        c.execute("ALTER TABLE user_noforwards ADD COLUMN enabler INTEGER")
    c.commit()


# --------------------------------------------------------------------------
# service-message actions (hooked into messages_ext.action_tl)
# --------------------------------------------------------------------------

def action_tl(action_type: str, data: dict):
    if action_type == "noforwards_toggle":
        return TL.from_dict({"_": "messageActionNoForwardsToggle", "prev_value": bool(data.get("prev")),
                             "new_value": bool(data.get("new"))})
    if action_type == "noforwards_request":
        expired = bool(data.get("expired")) or _now() > int(data.get("until") or 0)
        return TL.from_dict({"_": "messageActionNoForwardsRequest", "expired": True if expired else None,
                             "prev_value": bool(data.get("prev")),
                             "new_value": bool(data.get("new"))})
    if action_type == "managed_bot_created":
        return TL.from_dict({"_": "messageActionManagedBotCreated", "bot_id": int(data["bot_id"])})
    return None


def extras(row: dict, viewer_id: int) -> dict:
    """Extra message fields: from_rank, guestchat_via_from."""
    ex: dict = {}
    try:
        if row.get("action_type"):
            return ex
        cid = row.get("to_chat_id")
        if cid:
            r = _conn().execute("SELECT rank FROM chat_participants WHERE chat_id=? AND user_id=?",
                                (cid, row["from_user_id"])).fetchone()
            if r and r[0]:
                ex["from_rank"] = r[0]
            g_ = _conn().execute("SELECT user_id FROM guest_via WHERE msg_id=?", (row["id"],)).fetchone()
            if g_:
                ex["guestchat_via_from"] = TL.from_dict({"_": "peerUser", "user_id": g_[0]})
    except Exception:
        logger.exception("layer225_more.extras")
    return ex


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    import velkryn.methods.messages.messages_ext as mx

    _init_tables()
    cu = helpers.current_user

    # ---- hook the extras / actions into messages_ext (the chain __main__ already consults) ----
    if not getattr(mx.message_extras, "_l225m", False):
        _orig_extras, _orig_action = mx.message_extras, mx.action_tl

        def _extras(row, viewer_id):
            out = _orig_extras(row, viewer_id)
            out.update(extras(row, viewer_id))
            return out

        def _action(action_type, data):
            return action_tl(action_type, data) or _orig_action(action_type, data)

        _extras._l225m = True
        mx.message_extras, mx.action_tl = _extras, _action

    def need(client):
        me = cu(client)
        return me, (None if me else helpers.AUTH_KEY_UNREGISTERED)

    async def _post_service(client, me, kind, target, from_id, action_type, data, reply_to=None, extra_updates=()):
        svc = mx._add_service(from_id, target["id"] if kind == "user" else None,
                              target["id"] if kind == "chat" else None, action_type, data, reply_to=reply_to)
        row = db.get_message(svc["id"])
        ups = [mx._new_msg_update(me, kind, target, row), *extra_updates]
        return await mx._sync(client, me, kind, target, ups), row

    def _edit_update(me, msg_id: int, **changes):
        row = db.get_message(msg_id)
        if row is None:
            return None
        d = json.loads(row["action_data"] or "{}")
        d.update(changes)
        _conn().execute("UPDATE messages SET action_data=? WHERE id=?", (json.dumps(d), msg_id))
        _conn().commit()
        row = db.get_message(msg_id)
        return TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                             "pts": 0, "pts_count": 1})

    # ------------------------------------------------------------------ messages.toggleNoForwards

    async def toggle_no_forwards(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None:
            return _err(400, "PEER_ID_INVALID")
        kind, target = r
        enabled = bool(o.enabled)
        req_id = getattr(o, "request_msg_id", None)
        if kind == "chat":
            return await _toggle_chat(client, me, target, enabled, req_id)
        if kind == "user":
            return await _toggle_private(client, me, target, enabled, req_id)
        return _err(400, "PEER_ID_INVALID")

    async def _toggle_chat(client, me, chat, enabled, req_id):
        if chat.get("monoforum_of"):
            return _err(400, "PEER_ID_INVALID")
        if req_id:
            return _err(400, "MESSAGE_ID_INVALID")  # requests exist only in private chats
        if chat["creator_id"] != me["id"]:
            return _err(403, "CHAT_ADMIN_REQUIRED")
        prev = mx.noforwards(chat["id"])
        if enabled == prev:
            return _err(400, "CHAT_NOT_MODIFIED")
        mx._exec("INSERT OR REPLACE INTO chat_flags (chat_id, noforwards) VALUES (?,?)", (chat["id"], 1 if enabled else 0))
        is_ch = chat["kind"] in ("megagroup", "broadcast")
        upd = (TL.from_dict({"_": "updateChannel", "channel_id": chat["id"]}) if is_ch
               else TL.from_dict({"_": "updateChat", "chat_id": chat["id"]}))
        if is_ch:
            try:
                import velkryn.methods.db.channels_db as chdb
                chdb.log_event(chat["id"], me["id"], "settings", "ToggleNoForwards", {"new": enabled})
            except Exception:
                logger.exception("admin log: noforwards")
        if chat["kind"] == "broadcast":  # like Telegram: no service message in broadcast channels
            return TL.from_dict(await mx._sync(client, me, "chat", chat, [upd]))
        svc = mx._add_service(me["id"], None, chat["id"], "noforwards_toggle", {"prev": prev, "new": enabled})
        row = db.get_message(svc["id"])
        res = await mx._sync(client, me, "chat", chat, [upd, mx._new_msg_update(me, "chat", chat, row)])
        return TL.from_dict(res)

    async def _toggle_private(client, me, other, enabled, req_id):
        if other["id"] == me["id"] or other.get("bot") or me.get("bot") or other.get("deleted") or other["id"] == 777000:
            return _err(400, "PEER_ID_INVALID")
        c = _conn()
        cur_by = pair_enabler(me["id"], other["id"])
        cur = cur_by is not None
        if req_id:  # answer to a request of the other user
            rq = c.execute("SELECT * FROM noforwards_requests WHERE msg_id=?", (req_id,)).fetchone()
            if rq is None or rq["to_id"] != me["id"] or rq["from_id"] != other["id"]:
                return _err(400, "MESSAGE_ID_INVALID")
            if rq["state"] != 0 or _now() > rq["date"] + NOFORWARDS_TTL:
                return _err(400, "REQUEST_MSG_EXPIRED")
            accept = enabled == bool(rq["new_value"])
            new_state = bool(rq["new_value"]) if accept else cur
            c.execute("UPDATE noforwards_requests SET state=? WHERE msg_id=?", (1 if accept else 2, req_id))
            c.commit()
            if accept:
                _set_pair(me["id"], other["id"], new_state, other["id"] if new_state else None)
            edit = _edit_update(me, req_id, expired=True)
            # the reply is always emitted, with prev == new when the request was refused
            res, _ = await _post_service(client, me, "user", other, me["id"], "noforwards_toggle",
                                         {"prev": cur, "new": new_state}, reply_to=req_id,
                                         extra_updates=[edit] if edit else [])
            return TL.from_dict(res)
        if enabled == cur:
            return TL.from_dict(await mx._sync(client, me, "user", other, []))  # nothing changed -> nothing emitted
        if enabled:
            from velkryn.methods.premium import premium as _prem
            if not _prem.is_premium(me["id"]):
                return _err(403, "PREMIUM_ACCOUNT_REQUIRED")
            _set_pair(me["id"], other["id"], True, me["id"])
            res, _ = await _post_service(client, me, "user", other, me["id"], "noforwards_toggle",
                                         {"prev": False, "new": True})
            return TL.from_dict(res)
        if cur_by == me["id"]:  # the enabler may switch it off at once
            _set_pair(me["id"], other["id"], False)
            res, _ = await _post_service(client, me, "user", other, me["id"], "noforwards_toggle",
                                         {"prev": True, "new": False})
            return TL.from_dict(res)
        # the other user enabled it: all I can do is ask them to switch it off (an older open request of mine stays valid)
        from velkryn.methods.auth import auth as _auth
        if db.is_blocked(other["id"], me["id"]):
            return _err(403, "USER_IS_BLOCKED")
        if not _auth.rate_hit(f"nfreq:{me['id']}:{other['id']}", 3, 86400):
            return _err(420, "FLOOD_WAIT_86400")
        now = _now()
        svc = mx._add_service(me["id"], other["id"], None, "noforwards_request",
                              {"prev": True, "new": False, "until": now + NOFORWARDS_TTL})
        c.execute("INSERT INTO noforwards_requests (msg_id, from_id, to_id, new_value, state, date) VALUES (?,?,?,?,0,?)",
                  (svc["id"], me["id"], other["id"], 0, now))
        c.commit()
        row = db.get_message(svc["id"])
        return TL.from_dict(await mx._sync(client, me, "user", other, [mx._new_msg_update(me, "user", other, row)]))

    # replace the creator-only handler of messages_ext (forwardMessages there already calls pair_noforwards)
    chain_nf = pilt.handlers.get("messages.toggleNoForwards")
    if chain_nf:
        chain_nf[0] = toggle_no_forwards
    else:
        pilt.on_message("messages.toggleNoForwards")(toggle_no_forwards)

    # ------------------------------------------------------------------ managed bots: service message + update
    chain = pilt.handlers.get("bots.createBot")
    if chain and not getattr(chain[0], "_l225m", False):
        orig = chain[0]

        async def create_bot(client, request, session_id):
            res = await orig(client, request, session_id)
            try:
                rd = res if isinstance(res, dict) else getattr(res, "_get_recursive_dict", lambda: {})()
                if rd.get("_") == "user":
                    me = cu(client)
                    r = _conn().execute("SELECT manager_id FROM managed_bots WHERE bot_id=?", (rd["id"],)).fetchone()
                    if me is not None and r is not None:
                        await _announce_managed_bot(client, me, db.get_user(r[0]), rd["id"])
            except Exception:
                logger.exception("managed bot announce")
            return res

        create_bot._l225m = True
        chain[0] = create_bot

    async def _announce_managed_bot(client, owner, manager, bot_id):
        if manager is None:
            return
        # updateManagedBot for the manager bot's own sessions
        upd = TL.from_dict({"_": "updateManagedBot", "user_id": owner["id"], "bot_id": bot_id,
                            "qts": db.bump_global_qts()})
        env = TL.from_dict(helpers.build_updates([upd], helpers.users_tl_for_ids({owner["id"], bot_id}, manager), [],
                                                 _now()))
        try:
            await client.server.push_to_users({manager["id"]}, env)
        except Exception:
            logger.exception("updateManagedBot push")
