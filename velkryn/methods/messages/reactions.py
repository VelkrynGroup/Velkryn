"""Message reactions: messages.* methods.

  sending        sendReaction / sendPaidReaction / togglePaidReactionPrivacy /
                 getPaidReactionPrivacy
  reading        getMessagesReactions / getMessageReactionsList /
                 getUnreadReactions / readReactions / reportReaction
  chat settings  setChatAvailableReactions (+ available_reactions /
                 reactions_limit / paid_reactions_available in chatFull/channelFull)
  catalogue      getAvailableReactions / getTopReactions / getRecentReactions /
                 clearRecentReactions / setDefaultReaction / getDefaultTagReactions
  saved tags     getSavedReactionTags / updateSavedReactionTag
                 (reactions on Saved Messages are "tags")

Storage: message_reactions (one row per user+reaction+message), recent_reactions,
saved_reaction_tags, available_reactions (the picker catalogue - loaded by
`python3 tools/reactions_admin.py`, the server has no built-in animations),
reaction_reports; columns chats.available_reactions / reactions_limit /
paid_reactions and users.default_reaction / paid_privacy.

Every reaction change is pushed as updateMessageReactions to everybody who can
see the message, personalised per viewer (chosen_order, `my`, `unread`).

Paid reactions cost Stars: sendPaidReaction debits the sender (BALANCE_TOO_LOW if short), credits 80% to the
channel's creator, keeps the totals in paid_reaction_votes and shows them as reactionPaid + top_reactors.

Helpers living in __main__'s closure are injected by `register`.
"""
from __future__ import annotations

import hashlib
import json
import time

import velkryn.db as db
import velkryn.methods.db.channels_db as chdb
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium

_H = None
OK = {"_": "boolTrue"}

# quick-reaction fallback when no usage statistics / catalogue exist yet
DEFAULT_REACTIONS = ["👍", "👎", "❤", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢", "🎉", "🤩", "🤮", "💩", "🙏"]
MAX_LIMIT = 11
DM_LIMIT = 3
LIST_PAGE = 100


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


def _now() -> int:
    return int(time.time())


def _hash(parts, bits: int = 63) -> int:
    d = hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).digest()
    return int.from_bytes(d[:8], "big") & ((1 << bits) - 1)


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(conn, "chats", {
        "available_reactions": "TEXT",
        "reactions_limit": "INTEGER",
        "paid_reactions": "INTEGER NOT NULL DEFAULT 0",
    })
    db._ensure_columns(conn, "users", {"default_reaction": "TEXT", "paid_privacy": "TEXT"})
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS message_reactions (
            msg_id    INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            rkey      TEXT NOT NULL,
            reaction  TEXT NOT NULL,
            ord       INTEGER NOT NULL DEFAULT 0,
            big       INTEGER NOT NULL DEFAULT 0,
            unread    INTEGER NOT NULL DEFAULT 0,
            date      INTEGER NOT NULL,
            PRIMARY KEY (msg_id, user_id, rkey)
        );
        CREATE INDEX IF NOT EXISTS idx_mr_msg ON message_reactions(msg_id, date);
        CREATE INDEX IF NOT EXISTS idx_mr_unread ON message_reactions(unread, msg_id);

        CREATE TABLE IF NOT EXISTS paid_reaction_votes (
            msg_id    INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            stars     INTEGER NOT NULL,
            anonymous INTEGER NOT NULL DEFAULT 0,
            date      INTEGER NOT NULL,
            PRIMARY KEY (msg_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS paid_reaction_ids (
            user_id   INTEGER NOT NULL,
            random_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, random_id)
        );

        CREATE TABLE IF NOT EXISTS recent_reactions (
            user_id   INTEGER NOT NULL,
            rkey      TEXT NOT NULL,
            reaction  TEXT NOT NULL,
            date      INTEGER NOT NULL,
            PRIMARY KEY (user_id, rkey)
        );

        CREATE TABLE IF NOT EXISTS saved_reaction_tags (
            user_id   INTEGER NOT NULL,
            rkey      TEXT NOT NULL,
            reaction  TEXT NOT NULL,
            title     TEXT,
            PRIMARY KEY (user_id, rkey)
        );

        CREATE TABLE IF NOT EXISTS available_reactions (
            emoticon        TEXT PRIMARY KEY,
            title           TEXT NOT NULL,
            pos             INTEGER NOT NULL DEFAULT 0,
            premium         INTEGER NOT NULL DEFAULT 0,
            inactive        INTEGER NOT NULL DEFAULT 0,
            static_icon     INTEGER NOT NULL,
            appear          INTEGER NOT NULL,
            select_anim     INTEGER NOT NULL,
            activate        INTEGER NOT NULL,
            effect          INTEGER NOT NULL,
            around          INTEGER,
            center          INTEGER
        );

        CREATE TABLE IF NOT EXISTS reaction_reports (
            msg_id        INTEGER NOT NULL,
            reporter_id   INTEGER NOT NULL,
            reactor_id    INTEGER NOT NULL,
            date          INTEGER NOT NULL,
            PRIMARY KEY (msg_id, reporter_id, reactor_id)
        );
        """
    )


# --------------------------------------------------------------------------
# reaction values
# --------------------------------------------------------------------------

def rkey(r: dict) -> str:
    return ("c:%d" % r["document_id"]) if r["type"] == "custom" else "e:" + r["emoticon"]


def reaction_tl(r: dict) -> TL:
    if r["type"] == "custom":
        return TL.from_dict({"_": "reactionCustomEmoji", "document_id": r["document_id"]})
    return TL.from_dict({"_": "reactionEmoji", "emoticon": r["emoticon"]})


def parse_reaction(tl) -> dict | None:
    """Reaction TL -> {"type": "emoji"|"custom", ...}; None if empty / paid / unknown."""
    if tl is None:
        return None
    if tl._ == "reactionEmoji" and tl.emoticon:
        return {"type": "emoji", "emoticon": tl.emoticon}
    if tl._ == "reactionCustomEmoji":
        return {"type": "custom", "document_id": tl.document_id}
    return None


def parse_reactions(tls) -> tuple[list[dict] | None, str | None]:
    """A client's list -> (deduplicated list, error). Empty / reactionEmpty entries are skipped."""
    out, seen = [], set()
    for t in tls or []:
        if t._ == "reactionEmpty":
            continue
        r = parse_reaction(t)
        if r is None:
            return None, "REACTION_INVALID"
        if rkey(r) not in seen:
            seen.add(rkey(r))
            out.append(r)
    return out, None


# --------------------------------------------------------------------------
# catalogue
# --------------------------------------------------------------------------

def catalogue() -> list[dict]:
    return [dict(r) for r in db.get_conn().execute("SELECT * FROM available_reactions ORDER BY pos, rowid")]


def _doc(doc_id):
    info = db.get_media_file(doc_id) if doc_id else None
    if info is None:
        return None
    doc = _H.media_document_tl(info)
    # media_document_tl already returns a built TL object (not a dict)
    return TL.from_dict(doc) if isinstance(doc, dict) else doc


def available_reaction_tl(r: dict) -> TL:
    return TL.from_dict({
        "_": "availableReaction",
        "inactive": bool(r["inactive"]), "premium": bool(r["premium"]),
        "reaction": r["emoticon"], "title": r["title"],
        "static_icon": _doc(r["static_icon"]), "appear_animation": _doc(r["appear"]),
        "select_animation": _doc(r["select_anim"]), "activate_animation": _doc(r["activate"]),
        "effect_animation": _doc(r["effect"]),
        "around_animation": _doc(r["around"]), "center_icon": _doc(r["center"]),
    })


def _active_emoji() -> list[str]:
    return [r["emoticon"] for r in catalogue() if not r["inactive"]]


# --------------------------------------------------------------------------
# per-chat policy
# --------------------------------------------------------------------------

def get_policy(chat: dict | None) -> dict:
    """{"t": "all", "custom": bool} | {"t": "none"} | {"t": "some", "list": [reaction...]}.
    Unset = every catalogue emoji."""
    raw = (chat or {}).get("available_reactions")
    if raw:
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            pass
    return {"t": "all", "custom": False}


def chat_reactions_tl(spec: dict | None) -> TL:
    spec = spec or {"t": "all", "custom": False}
    if spec["t"] == "none":
        return TL.from_dict({"_": "chatReactionsNone"})
    if spec["t"] == "some":
        return TL.from_dict({"_": "chatReactionsSome", "reactions": [reaction_tl(r) for r in spec["list"]]})
    return TL.from_dict({"_": "chatReactionsAll", "allow_custom": bool(spec.get("custom"))})


def parse_policy(tl) -> tuple[dict | None, str | None]:
    if tl._ == "chatReactionsNone":
        return {"t": "none"}, None
    if tl._ == "chatReactionsAll":
        return {"t": "all", "custom": bool(g(tl, "allow_custom", False))}, None
    if tl._ == "chatReactionsSome":
        lst, e = parse_reactions(tl.reactions)
        if e:
            return None, e
        return {"t": "some", "list": lst}, None
    return None, "REACTION_INVALID"


def chat_limit(chat: dict) -> int | None:
    return chat.get("reactions_limit") or None


def _allowed(spec: dict, r: dict) -> bool:
    if spec["t"] == "none":
        return False
    if spec["t"] == "some":
        return rkey(r) in {rkey(x) for x in spec["list"]}
    if r["type"] == "custom":
        return bool(spec.get("custom"))
    cat = _active_emoji()
    return (r["emoticon"] in cat) if cat else True


def config_extras(user: dict | None) -> dict:
    """help.getConfig: the user's default (double-tap) reaction."""
    raw = (user or {}).get("default_reaction")
    if not raw:
        return {}
    try:
        return {"reactions_default": reaction_tl(json.loads(raw))}
    except ValueError:
        return {}


def full_extras(chat: dict) -> dict:
    """Fields for chatFull / channelFull."""
    return {
        "available_reactions": chat_reactions_tl(get_policy(chat)),
        "reactions_limit": chat_limit(chat),
    }


# --------------------------------------------------------------------------
# messages
# --------------------------------------------------------------------------

def _public(chat: dict) -> bool:
    return chat["kind"] in ("megagroup", "broadcast") and bool(chat.get("username"))


def locate(me: dict, peer, msg_id: int):
    """(kind, target, row, error) for a (peer, msg_id) pair the caller may see."""
    resolved = _H.resolve_input_peer(peer, me)
    if resolved is None:
        return None, None, None, err(400, "PEER_ID_INVALID")
    kind, target = resolved
    if kind == "chat" and target.get("monoforum_of"):
        return None, None, None, err(400, "PEER_ID_INVALID")
    row = db.get_message(msg_id) if msg_id else None
    if row is None or row.get("action_type"):
        return None, None, None, err(400, "MESSAGE_ID_INVALID")
    if kind == "user":
        a, b = row["from_user_id"], row.get("to_user_id")
        if row.get("to_chat_id") is not None or {a, b} != {me["id"], target["id"]}:
            return None, None, None, err(400, "MESSAGE_ID_INVALID")
    else:
        if row.get("to_chat_id") != target["id"]:
            return None, None, None, err(400, "MESSAGE_ID_INVALID")
        if not db.is_chat_member(target["id"], me["id"]) and not _public(target):
            return None, None, None, err(400, "CHANNEL_PRIVATE" if target["kind"] != "chat" else "PEER_ID_INVALID")
    return kind, target, row, None


def audience(kind: str, target: dict, row: dict, me_id: int) -> set[int]:
    if kind == "chat":
        ids = {p["user_id"] for p in db.get_chat_participants(target["id"])}
    else:
        ids = {row["from_user_id"], row["to_user_id"]}
    ids.add(me_id)
    return ids


def peer_for(row: dict, viewer: int) -> TL:
    if row.get("to_chat_id"):
        chat = db.get_chat(row["to_chat_id"])
        return TL.from_dict(_H.peer_dict_for_chat(chat) if chat else {"_": "peerChat", "chat_id": row["to_chat_id"]})
    other = row["to_user_id"] if row["from_user_id"] == viewer else row["from_user_id"]
    return TL.from_dict({"_": "peerUser", "user_id": other})


def _is_saved(row: dict) -> bool:
    return not row.get("to_chat_id") and row["from_user_id"] == row.get("to_user_id")


def reactions_tl(row: dict, viewer: int) -> TL | None:
    """MessageReactions of a message as seen by `viewer`; None if nobody reacted."""
    conn = db.get_conn()
    mid = row["id"]
    agg = conn.execute(
        "SELECT rkey, reaction, COUNT(*) c, MIN(date) d FROM message_reactions WHERE msg_id = ? "
        "GROUP BY rkey ORDER BY c DESC, d ASC", (mid,)
    ).fetchall()
    paid = conn.execute("SELECT user_id, stars, anonymous FROM paid_reaction_votes WHERE msg_id = ? "
                        "ORDER BY stars DESC, date ASC", (mid,)).fetchall()
    if not agg and not paid:
        return None
    mine = {r["rkey"]: r["ord"] for r in conn.execute(
        "SELECT rkey, ord FROM message_reactions WHERE msg_id = ? AND user_id = ?", (mid, viewer))}
    chat = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
    broadcast = chat is not None and chat["kind"] == "broadcast"
    tags = _is_saved(row)
    can_list = not broadcast and not tags
    results = [
        TL.from_dict({"_": "reactionCount", "chosen_order": mine.get(a["rkey"]),
                      "reaction": reaction_tl(json.loads(a["reaction"])), "count": a["c"]})
        for a in agg
    ]
    top_reactors = None
    if paid:
        my_paid = next((r for r in paid if r["user_id"] == viewer), None)
        results.insert(0, TL.from_dict({"_": "reactionCount", "chosen_order": 0 if my_paid else None,
                                        "reaction": TL.from_dict({"_": "reactionPaid"}),
                                        "count": sum(r["stars"] for r in paid)}))
        top_reactors = []
        for i, r in enumerate(paid[:3]):
            d = {"_": "messageReactor", "top": True, "my": r["user_id"] == viewer,
                 "anonymous": bool(r["anonymous"]), "count": r["stars"]}
            if not r["anonymous"] or r["user_id"] == viewer:
                d["peer_id"] = TL.from_dict({"_": "peerUser", "user_id": r["user_id"]})
            top_reactors.append(TL.from_dict(d))
        if my_paid is not None and all(not t.my for t in top_reactors):
            d = {"_": "messageReactor", "my": True, "anonymous": bool(my_paid["anonymous"]), "count": my_paid["stars"],
                 "peer_id": TL.from_dict({"_": "peerUser", "user_id": viewer})}
            top_reactors.append(TL.from_dict(d))
    recent = None
    if can_list:
        recent = [
            TL.from_dict({
                "_": "messagePeerReaction", "big": bool(r["big"]),
                "unread": bool(r["unread"]) and row["from_user_id"] == viewer,
                "my": r["user_id"] == viewer,
                "peer_id": TL.from_dict({"_": "peerUser", "user_id": r["user_id"]}),
                "date": r["date"], "reaction": reaction_tl(json.loads(r["reaction"])),
            })
            for r in conn.execute(
                "SELECT * FROM message_reactions WHERE msg_id = ? ORDER BY date DESC, rowid DESC LIMIT 50", (mid,))
        ]
    return TL.from_dict({
        "_": "messageReactions", "min": False, "can_see_list": can_list, "reactions_as_tags": tags,
        "results": results, "recent_reactions": recent, "top_reactors": top_reactors,
    })


def _empty_reactions() -> TL:
    return TL.from_dict({"_": "messageReactions", "min": False, "can_see_list": False,
                         "reactions_as_tags": False, "results": [], "recent_reactions": None, "top_reactors": None})


def message_extras(row: dict, viewer: int) -> dict:
    """Extra key for a plain `message` TL built from `row` (see row_to_tl_message)."""
    r = reactions_tl(row, viewer)
    return {"reactions": r} if r is not None else {}


def unread_count(user_id: int, peer_kind: str, peer_id: int) -> int:
    if peer_kind == "chat":
        where, params = "m.to_chat_id = ?", [peer_id]
    else:
        where, params = "m.to_chat_id IS NULL AND m.to_user_id = ?", [peer_id]
    row = db.get_conn().execute(
        "SELECT COUNT(DISTINCT m.id) c FROM message_reactions r JOIN messages m ON m.id = r.msg_id "
        f"WHERE r.unread = 1 AND m.from_user_id = ? AND {where}", [user_id] + params).fetchone()
    return row["c"]


def _reactor_ids(msg_id: int, limit: int = 50) -> list[int]:
    return [r["user_id"] for r in db.get_conn().execute(
        "SELECT DISTINCT user_id FROM message_reactions WHERE msg_id = ? LIMIT ?", (msg_id, limit))]


def _update_for(row: dict, viewer: int) -> TL:
    return TL.from_dict({
        "_": "updateMessageReactions", "peer": peer_for(row, viewer), "msg_id": row["id"],
        "reactions": reactions_tl(row, viewer) or _empty_reactions(),
    })


async def broadcast(client, me: dict, kind: str, target: dict, row: dict) -> TL:
    """Push updateMessageReactions to everyone who sees the message (personalised);
    returns the envelope for `me` (the RPC result)."""
    date = _now()
    reactors = _reactor_ids(row["id"])
    mine = None
    for uid in audience(kind, target, row, me["id"]):
        viewer = db.get_user(uid)
        if viewer is None:
            continue
        users = _H.users_tl_for_ids({uid, row["from_user_id"], *reactors}, viewer)
        chats = [TL.from_dict(_H.chat_or_channel_tl(target, uid))] if kind == "chat" else []
        env = TL.from_dict(_H.build_updates([_update_for(row, uid)], users, chats, date))
        if uid == me["id"]:
            mine = env
        await client.server.push_to_users({uid}, env, exclude_client=client)
    return mine


# --------------------------------------------------------------------------
# storage ops
# --------------------------------------------------------------------------

def my_reactions(msg_id: int, user_id: int) -> list[dict]:
    return [dict(r) for r in db.get_conn().execute(
        "SELECT * FROM message_reactions WHERE msg_id = ? AND user_id = ? ORDER BY ord", (msg_id, user_id))]


def set_reactions(row: dict, user_id: int, new: list[dict], big: bool, notify_author: bool) -> list[dict]:
    """Replace the user's reaction set on a message. Returns the newly added ones."""
    conn = db.get_conn()
    old = {r["rkey"]: r for r in my_reactions(row["id"], user_id)}
    conn.execute("DELETE FROM message_reactions WHERE msg_id = ? AND user_id = ?", (row["id"], user_id))
    now = _now()
    added = []
    for i, r in enumerate(new):
        k = rkey(r)
        prev = old.get(k)
        if prev is not None:
            conn.execute(
                "INSERT INTO message_reactions (msg_id, user_id, rkey, reaction, ord, big, unread, date) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (row["id"], user_id, k, prev["reaction"], i, prev["big"], prev["unread"], prev["date"]))
        else:
            added.append(r)
            conn.execute(
                "INSERT INTO message_reactions (msg_id, user_id, rkey, reaction, ord, big, unread, date) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (row["id"], user_id, k, json.dumps(r), i, 1 if big else 0,
                 1 if notify_author and row["from_user_id"] != user_id else 0, now))
    conn.commit()
    return added


def add_recent(user_id: int, reactions: list[dict]) -> None:
    conn = db.get_conn()
    now = _now()
    for r in reactions:
        conn.execute("INSERT OR REPLACE INTO recent_reactions (user_id, rkey, reaction, date) VALUES (?,?,?,?)",
                     (user_id, rkey(r), json.dumps(r), now))
    conn.execute("DELETE FROM recent_reactions WHERE user_id = ? AND rkey NOT IN "
                 "(SELECT rkey FROM recent_reactions WHERE user_id = ? ORDER BY date DESC LIMIT 50)", (user_id, user_id))
    conn.commit()


def _reactions_list(items: list[dict], hash_: int):
    h = _hash([rkey(r) for r in items])
    if hash_ and hash_ == h:
        return {"_": "messages.reactionsNotModified"}
    return {"_": "messages.reactions", "hash": h, "reactions": [reaction_tl(r) for r in items]}


def _emoji_list(names) -> list[dict]:
    return [{"type": "emoji", "emoticon": e} for e in names]


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    conn_ = db.get_conn

    # ---------------- sending ----------------

    @on("messages.sendReaction")
    async def send_reaction(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, e = locate(me, o.peer, o.msg_id)
        if e:
            return e
        new, perr = parse_reactions(g(o, "reaction", []))
        if perr:
            return err(400, perr)
        if kind == "chat":
            if target.get("migrated_to_id"):
                return err(400, "PEER_ID_INVALID")
            if target["kind"] != "broadcast" and not db.is_chat_member(target["id"], me["id"]):
                return err(403, "CHAT_WRITE_FORBIDDEN")
            is_admin = target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])
            if not is_admin:
                if (target.get("default_banned_rights") or {}).get("send_reactions"):
                    return err(403, "CHAT_WRITE_FORBIDDEN")
                ban = db.get_chat_ban(target["id"], me["id"])
                if ban is not None and (ban["rights"].get("send_reactions") or ban["rights"].get("view_messages")):
                    return err(403, "CHAT_WRITE_FORBIDDEN")
            spec, limit = get_policy(target), chat_limit(target) or MAX_LIMIT
        else:
            spec, limit = {"t": "all", "custom": True}, DM_LIMIT
        if new and spec["t"] == "none":
            return err(400, "REACTION_INVALID")
        if not premium.is_premium(me["id"]):
            prem_emo = {r_["emoticon"] for r_ in catalogue() if r_["premium"]}
            if any(r["type"] == "custom" or r.get("emoticon") in prem_emo for r in new):
                return err(400, "PREMIUM_ACCOUNT_REQUIRED")
        for r in new:
            if not _allowed(spec, r):
                return err(400, "REACTION_INVALID")
        if len(new) > min(limit, premium.limit(me["id"], "reactions_user_max")):
            return err(400, "REACTIONS_TOO_MANY")
        notify = not (kind == "chat" and target["kind"] == "broadcast") and not _is_saved(row)
        added = set_reactions(row, me["id"], new, bool(g(o, "big", False)), notify)
        if g(o, "add_to_recent", False) and added:
            add_recent(me["id"], added)
            await client.server.push_to_users({me["id"]}, TL.from_dict(
                _H.build_updates([TL.from_dict({"_": "updateRecentReactions"})], [], [], _now())), exclude_client=client)
        return await broadcast(client, me, kind, target, row)

    @on("messages.getMessagesReactions")
    async def get_messages_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        resolved = helpers.resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        updates, uids = [], {me["id"]}
        for mid in list(request.obj.id or [])[:100]:
            _, _, row, e = locate(me, request.obj.peer, mid)
            if e:
                continue
            r = reactions_tl(row, me["id"])
            if r is not None:
                updates.append(TL.from_dict({"_": "updateMessageReactions", "peer": peer_for(row, me["id"]),
                                             "msg_id": mid, "reactions": r}))
                uids.update(_reactor_ids(mid))
        chats = [TL.from_dict(helpers.chat_or_channel_tl(resolved[1], me["id"]))] if resolved[0] == "chat" else []
        return TL.from_dict(helpers.build_updates(updates, helpers.users_tl_for_ids(uids, me), chats, _now()))

    @on("messages.getMessageReactionsList")
    async def get_message_reactions_list(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, e = locate(me, o.peer, o.id)
        if e:
            return e
        if _is_saved(row) or (kind == "chat" and target["kind"] == "broadcast"):
            return err(403, "BROADCAST_FORBIDDEN")
        sql, params = "FROM message_reactions WHERE msg_id = ?", [o.id]
        rf = g(o, "reaction")
        if rf is not None and rf._ != "reactionEmpty":
            r = parse_reaction(rf)
            if r is None:
                return err(400, "REACTION_INVALID")
            sql += " AND rkey = ?"
            params.append(rkey(r))
        total = conn_().execute("SELECT COUNT(*) c " + sql, params).fetchone()["c"]
        limit = max(1, min(int(g(o, "limit", 50) or 50), LIST_PAGE))
        try:
            off = int(o.offset) if g(o, "offset") else 0
        except ValueError:
            off = 0
        rows = conn_().execute("SELECT * " + sql + " ORDER BY date DESC, rowid DESC LIMIT ? OFFSET ?",
                               params + [limit, off]).fetchall()
        items = [TL.from_dict({
            "_": "messagePeerReaction", "big": bool(r["big"]),
            "unread": bool(r["unread"]) and row["from_user_id"] == me["id"], "my": r["user_id"] == me["id"],
            "peer_id": TL.from_dict({"_": "peerUser", "user_id": r["user_id"]}),
            "date": r["date"], "reaction": reaction_tl(json.loads(r["reaction"])),
        }) for r in rows]
        more = off + len(rows) < total
        chats = [TL.from_dict(helpers.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        return {"_": "messages.messageReactionsList", "count": total, "reactions": items, "chats": chats,
                "users": helpers.users_tl_for_ids({me["id"], *(r["user_id"] for r in rows)}, me),
                "next_offset": str(off + len(rows)) if more else None}

    # ---------------- chat settings ----------------

    @on("messages.setChatAvailableReactions")
    async def set_chat_available_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = helpers.resolve_input_peer(o.peer, me)
        if resolved is None or resolved[0] != "chat":
            return err(400, "PEER_ID_INVALID")
        chat = resolved[1]
        rights = db.get_participant_admin_rights(chat["id"], me["id"])
        if chat["creator_id"] != me["id"] and not (rights and rights.get("change_info")):
            return err(400, "CHAT_ADMIN_REQUIRED")
        spec, perr = parse_policy(o.available_reactions)
        if perr:
            return err(400, perr)
        limit = g(o, "reactions_limit")
        if limit is not None and not (0 <= limit <= MAX_LIMIT):
            return err(400, "REACTIONS_TOO_MANY")
        paid = g(o, "paid_enabled")
        paid = None if paid is None else (paid is True or getattr(paid, "_", "") == "boolTrue")
        if paid and chat["kind"] == "chat":
            return err(400, "CHAT_ID_INVALID")
        prev = get_policy(chat)
        new_limit = (limit or None) if limit is not None else chat.get("reactions_limit")
        new_paid = int(paid) if paid is not None else chat.get("paid_reactions", 0)
        if spec == prev and new_limit == chat.get("reactions_limit") and new_paid == chat.get("paid_reactions", 0):
            return err(400, "CHAT_NOT_MODIFIED")
        conn_().execute("UPDATE chats SET available_reactions = ?, reactions_limit = ?, paid_reactions = ? WHERE id = ?",
                        (json.dumps(spec), new_limit, new_paid, chat["id"]))
        conn_().commit()
        chat = db.get_chat(chat["id"])
        if chat["kind"] in ("megagroup", "broadcast") and spec != prev:
            chdb.log_event(chat["id"], me["id"], "settings", "ChangeAvailableReactions", {"prev": prev, "new": spec})
        upd = ({"_": "updateChannel", "channel_id": chat["id"]} if chat["kind"] != "chat"
               else {"_": "updateChat", "chat_id": chat["id"]})
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        return TL.from_dict(await helpers.sync_updates(
            client, [TL.from_dict(upd)], helpers.users_tl_for_ids(member_ids, me),
            [TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"]))], _now()))

    # ---------------- catalogue ----------------

    @on("messages.getAvailableReactions")
    async def get_available_reactions(client, request, session_id):
        if current_user(client) is None:
            return helpers.AUTH_KEY_UNREGISTERED
        rows = catalogue()
        h = _hash([[r["emoticon"], r["title"], r["static_icon"], r["pos"], r["premium"], r["inactive"]] for r in rows], 31)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.availableReactionsNotModified"}
        return {"_": "messages.availableReactions", "hash": h, "reactions": [available_reaction_tl(r) for r in rows]}

    @on("messages.getTopReactions")
    async def get_top_reactions(client, request, session_id):
        if current_user(client) is None:
            return helpers.AUTH_KEY_UNREGISTERED
        limit = max(1, min(int(request.obj.limit or 50), 100))
        active = set(_active_emoji())
        used = [r["rkey"][2:] for r in conn_().execute(
            "SELECT rkey, COUNT(*) c FROM message_reactions WHERE rkey LIKE 'e:%' GROUP BY rkey ORDER BY c DESC LIMIT 200")]
        names = [e for e in used if not active or e in active]
        for e in (_active_emoji() or DEFAULT_REACTIONS):
            if e not in names:
                names.append(e)
        return _reactions_list(_emoji_list(names[:limit]), request.obj.hash)

    @on("messages.getRecentReactions")
    async def get_recent_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        limit = max(1, min(int(request.obj.limit or 50), 100))
        items = [json.loads(r["reaction"]) for r in conn_().execute(
            "SELECT reaction FROM recent_reactions WHERE user_id = ? ORDER BY date DESC LIMIT ?", (me["id"], limit))]
        return _reactions_list(items, request.obj.hash)

    @on("messages.clearRecentReactions")
    async def clear_recent_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        conn_().execute("DELETE FROM recent_reactions WHERE user_id = ?", (me["id"],))
        conn_().commit()
        await client.server.push_to_users({me["id"]}, TL.from_dict(
            helpers.build_updates([TL.from_dict({"_": "updateRecentReactions"})], [], [], _now())), exclude_client=client)
        return OK

    @on("messages.setDefaultReaction")
    async def set_default_reaction(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        r = parse_reaction(request.obj.reaction)
        if r is None:
            return err(400, "REACTION_INVALID")
        if r["type"] == "emoji":
            cat = _active_emoji()
            if cat and r["emoticon"] not in cat:
                return err(400, "REACTION_INVALID")
        conn_().execute("UPDATE users SET default_reaction = ? WHERE id = ?", (json.dumps(r), me["id"]))
        conn_().commit()
        await client.server.push_to_users({me["id"]}, TL.from_dict(
            helpers.build_updates([TL.from_dict({"_": "updateConfig"})], [], [], _now())), exclude_client=client)
        return OK

    @on("messages.getDefaultTagReactions")
    async def get_default_tag_reactions(client, request, session_id):
        if current_user(client) is None:
            return helpers.AUTH_KEY_UNREGISTERED
        names = [r["emoticon"] for r in catalogue() if not r["inactive"] and not r["premium"]] or DEFAULT_REACTIONS
        return _reactions_list(_emoji_list(names), request.obj.hash)

    # ---------------- saved tags ----------------

    @on("messages.getSavedReactionTags")
    async def get_saved_reaction_tags(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        uid = me["id"]
        counts = {r["rkey"]: (r["reaction"], r["c"]) for r in conn_().execute(
            "SELECT r.rkey, r.reaction, COUNT(*) c FROM message_reactions r JOIN messages m ON m.id = r.msg_id "
            "WHERE r.user_id = ? AND m.to_chat_id IS NULL AND m.from_user_id = ? AND m.to_user_id = ? GROUP BY r.rkey",
            (uid, uid, uid))}
        titles = {r["rkey"]: (r["reaction"], r["title"]) for r in conn_().execute(
            "SELECT rkey, reaction, title FROM saved_reaction_tags WHERE user_id = ?", (uid,))}
        tags = []
        for k in set(counts) | {k for k, v in titles.items() if v[1]}:
            reaction = counts[k][0] if k in counts else titles[k][0]
            tags.append({"k": k, "reaction": json.loads(reaction), "count": counts.get(k, (0, 0))[1],
                         "title": (titles.get(k) or (None, None))[1]})
        tags.sort(key=lambda t: (-t["count"], t["k"]))
        h = _hash([[t["k"], t["count"], t["title"]] for t in tags])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.savedReactionTagsNotModified"}
        return {"_": "messages.savedReactionTags", "hash": h, "tags": [
            TL.from_dict({"_": "savedReactionTag", "reaction": reaction_tl(t["reaction"]),
                          "title": t["title"], "count": t["count"]}) for t in tags]}

    @on("messages.updateSavedReactionTag")
    async def update_saved_reaction_tag(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        r = parse_reaction(request.obj.reaction)
        if r is None:
            return err(400, "REACTION_INVALID")
        title = (g(request.obj, "title", "") or "").strip()
        if len(title) > 12:
            return err(400, "REACTION_INVALID")
        if title:
            conn_().execute("INSERT OR REPLACE INTO saved_reaction_tags (user_id, rkey, reaction, title) VALUES (?,?,?,?)",
                            (me["id"], rkey(r), json.dumps(r), title))
        else:
            conn_().execute("DELETE FROM saved_reaction_tags WHERE user_id = ? AND rkey = ?", (me["id"], rkey(r)))
        conn_().commit()
        await client.server.push_to_users({me["id"]}, TL.from_dict(
            helpers.build_updates([TL.from_dict({"_": "updateSavedReactionTags"})], [], [], _now())), exclude_client=client)
        return OK

    # ---------------- unread / report ----------------

    def _unread_ids(me_id: int, kind: str, target: dict, top_msg_id=None) -> list[int]:
        if kind == "chat":
            where, params = "m.to_chat_id = ?", [target["id"]]
        else:
            where, params = "m.to_chat_id IS NULL AND m.to_user_id = ?", [target["id"]]
        if top_msg_id:
            where += " AND (m.reply_to_top_id = ? OR m.id = ?)"
            params += [top_msg_id, top_msg_id]
        return [r["id"] for r in conn_().execute(
            "SELECT DISTINCT m.id FROM message_reactions r JOIN messages m ON m.id = r.msg_id "
            f"WHERE r.unread = 1 AND m.from_user_id = ? AND {where} ORDER BY m.id DESC", [me_id] + params)]

    @on("messages.getUnreadReactions")
    async def get_unread_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = helpers.resolve_input_peer(o.peer, me)
        if resolved is None or resolved[0] == "user" and resolved[1]["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID") if resolved is None else {
                "_": "messages.messages", "messages": [], "topics": [], "chats": [], "users": []}
        kind, target = resolved
        ids = _unread_ids(me["id"], kind, target, g(o, "top_msg_id"))
        if o.offset_id:
            ids = [i for i in ids if i < o.offset_id]
        if o.max_id:
            ids = [i for i in ids if i <= o.max_id]
        if o.min_id:
            ids = [i for i in ids if i > o.min_id]
        total = len(ids)
        ids = ids[max(0, o.add_offset or 0):][:max(1, min(o.limit or 50, 100))]
        rows = [db.get_message(i) for i in ids]
        msgs = [helpers.row_to_tl_message(r, me["id"]) for r in rows if r]
        uids = {me["id"]}
        for r in rows:
            uids.add(r["from_user_id"])
            uids.update(_reactor_ids(r["id"]))
        chats = [TL.from_dict(helpers.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        users = helpers.users_tl_for_ids(uids, me)
        if kind == "chat" and target["kind"] != "chat":
            return {"_": "messages.channelMessages", "pts": target.get("pts") or 0, "count": total,
                    "messages": msgs, "topics": [], "chats": chats, "users": users}
        return {"_": "messages.messages", "messages": msgs, "topics": [], "chats": chats, "users": users}

    @on("messages.readReactions")
    async def read_reactions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = helpers.resolve_input_peer(o.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        ids = _unread_ids(me["id"], kind, target, g(o, "top_msg_id"))
        if ids:
            conn_().execute(
                f"UPDATE message_reactions SET unread = 0 WHERE unread = 1 AND msg_id IN ({','.join('?' * len(ids))})", ids)
            conn_().commit()
        pts = (target.get("pts") or 0) if kind == "chat" and target["kind"] != "chat" else db.get_user_pts(me["id"])
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": 0, "offset": 0}

    @on("messages.reportReaction")
    async def report_reaction(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, e = locate(me, o.peer, o.id)
        if e:
            return e
        reactor = helpers.resolve_input_peer(o.reaction_peer, me)
        if reactor is None or reactor[0] != "user":
            return err(400, "PEER_ID_INVALID")
        is_admin = kind == "chat" and (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"]))
        if row["from_user_id"] != me["id"] and not is_admin:
            return err(400, "CHAT_ADMIN_REQUIRED")
        if not any(r["user_id"] == reactor[1]["id"] for r in conn_().execute(
                "SELECT user_id FROM message_reactions WHERE msg_id = ?", (row["id"],))):
            return err(400, "REACTION_INVALID")
        conn_().execute("INSERT OR IGNORE INTO reaction_reports (msg_id, reporter_id, reactor_id, date) VALUES (?,?,?,?)",
                        (row["id"], me["id"], reactor[1]["id"], _now()))
        conn_().commit()
        return OK

    # ---------------- paid reactions ----------------

    def privacy_tl(raw: str | None) -> TL:
        spec = json.loads(raw) if raw else {"t": "default"}
        if spec["t"] == "anonymous":
            return TL.from_dict({"_": "paidReactionPrivacyAnonymous"})
        if spec["t"] == "peer":
            return TL.from_dict({"_": "paidReactionPrivacyPeer", "peer": TL.from_dict(
                {"_": "inputPeerSelf"})})
        return TL.from_dict({"_": "paidReactionPrivacyDefault"})

    def privacy_spec(tl) -> dict:
        return {"default": {"t": "default"}, "anonymous": {"t": "anonymous"}}.get(
            tl._.replace("paidReactionPrivacy", "").lower(), {"t": "peer"})

    @on("messages.sendPaidReaction")
    async def send_paid_reaction(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        o = request.obj
        kind, target, row, e = locate(me, o.peer, o.msg_id)
        if e:
            return e
        if not (1 <= int(o.count or 0) <= 2500):
            return err(400, "REACTION_INVALID")
        if kind != "chat" or target["kind"] == "chat" or not target.get("paid_reactions"):
            return err(400, "REACTION_INVALID")
        from velkryn.methods.payments import payments as pay
        conn = conn_()
        count = int(o.count)
        rid = int(o.random_id or 0)
        if rid and conn.execute("SELECT 1 FROM paid_reaction_ids WHERE user_id = ? AND random_id = ?",
                                (me["id"], rid)).fetchone():
            return TL.from_dict(helpers.build_updates([], [], [], _now()))          # retransmission: already charged
        if pay.balance_of(me["id"]) < count:
            return err(400, "BALANCE_TOO_LOW")
        priv = g(o, "private", None)
        raw = conn.execute("SELECT paid_privacy FROM users WHERE id = ?", (me["id"],)).fetchone()["paid_privacy"]
        spec = privacy_spec(priv) if priv is not None else (json.loads(raw) if raw else {"t": "default"})
        anonymous = spec["t"] == "anonymous"
        if priv is not None:                                  # the choice made with this vote becomes the default
            conn.execute("UPDATE users SET paid_privacy = ? WHERE id = ?", (json.dumps(spec), me["id"]))
        recipient = target["creator_id"]
        title = target.get("title") or "Channel"
        meta = json.dumps({"msg_id": row["id"], "chat_id": target["id"]})
        pay._add(me["id"], -count, "paid_reaction", recipient, title, "Paid reaction", meta=meta)
        share = count * 80 // 100
        if share > 0 and recipient != me["id"]:
            pay._add(recipient, share, "paid_reaction_income", me["id"], title, "Paid reaction", meta=meta)
        conn.execute(
            "INSERT INTO paid_reaction_votes (msg_id, user_id, stars, anonymous, date) VALUES (?,?,?,?,?) "
            "ON CONFLICT(msg_id, user_id) DO UPDATE SET stars = stars + excluded.stars, anonymous = excluded.anonymous",
            (row["id"], me["id"], count, int(anonymous), _now()))
        if rid:
            conn.execute("INSERT OR IGNORE INTO paid_reaction_ids VALUES (?,?)", (me["id"], rid))
        conn.commit()
        return await broadcast(client, me, kind, target, row)

    @on("messages.togglePaidReactionPrivacy")
    async def toggle_paid_reaction_privacy(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        kind, target, row, e = locate(me, request.obj.peer, request.obj.msg_id)
        if e:
            return e
        conn_().execute("UPDATE users SET paid_privacy = ? WHERE id = ?",
                        (json.dumps(privacy_spec(request.obj.private)), me["id"]))
        conn_().commit()
        return OK

    @on("messages.getPaidReactionPrivacy")
    async def get_paid_reaction_privacy(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        raw = conn_().execute("SELECT paid_privacy FROM users WHERE id = ?", (me["id"],)).fetchone()["paid_privacy"]
        return TL.from_dict(helpers.build_updates(
            [TL.from_dict({"_": "updatePaidReactionPrivacy", "private": privacy_tl(raw)})], [], [], _now()))
