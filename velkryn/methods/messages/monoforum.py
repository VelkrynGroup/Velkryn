"""Channel direct messages ("Директ" / monoforum).

When an admin switches "Direct messages" on for a broadcast channel
(channels.updatePaidMessagesPrice with broadcast_messages_allowed), Telegram
creates a hidden companion supergroup - the monoforum - and links the two:

    channel.linked_monoforum_id = <monoforum id>
    monoforum.monoforum = True (a channel peer of its own)

Subscribers write to the monoforum peer and see only their own thread with the
channel. Admins (creator / `manage_direct_messages`) see every thread: the
thread list is messages.getSavedDialogs(parent_peer=monoforum) (monoForumDialog
items), one thread is messages.getSavedHistory(parent_peer, peer=user), and
they answer with sendMessage(monoforum, reply_to=inputReplyToMonoForum(user)).

Until now only the flag was stored, so switching it on did nothing.

Storage: chats.monoforum_of (on the companion) / chats.linked_monoforum_id (on
the channel), messages.saved_peer_user (whose thread a message belongs to) and
the monoforum_read table (per-thread read pointers). The companion is a regular
`megagroup` row with NO participants: access is decided by is_admin()/
can_write() below, so no existing membership list can leak other people's
threads.

Not modelled: paid direct messages (stars are never charged), suggested posts,
"no paid messages" exceptions.
"""
from __future__ import annotations

import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.channels_db as chdb
from velkryn.tl import TL

_H = None  # helpers injected by register()


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


# --------------------------------------------------------------------------
# schema + lifecycle
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(
        conn, "chats", {"linked_monoforum_id": "INTEGER", "monoforum_of": "INTEGER"}
    )
    db._ensure_columns(conn, "messages", {"saved_peer_user": "INTEGER"})
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_messages_saved_peer
            ON messages(to_chat_id, saved_peer_user);

        CREATE TABLE IF NOT EXISTS monoforum_read (
            monoforum_id    INTEGER NOT NULL,
            user_id         INTEGER NOT NULL,
            admin_read_max  INTEGER NOT NULL DEFAULT 0,
            user_read_max   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (monoforum_id, user_id)
        );
        """
    )
    conn.commit()
    # Channels that already had the switch on get their companion now.
    rows = conn.execute(
        "SELECT id FROM chats WHERE kind = 'broadcast' AND broadcast_messages_allowed = 1 "
        "AND linked_monoforum_id IS NULL"
    ).fetchall()
    for r in rows:
        try:
            enable(db.get_chat(r["id"]))
        except Exception:
            logger.exception("monoforum: could not create companion for channel {c}", c=r["id"])


def enable(channel: dict) -> dict | None:
    """Make sure `channel` (a broadcast) has its monoforum; returns it."""
    if channel is None or channel.get("kind") != "broadcast":
        return None
    if channel.get("linked_monoforum_id"):
        existing = db.get_chat(channel["linked_monoforum_id"])
        if existing is not None:
            return existing
    mf = db.create_channel(channel["creator_id"], channel["title"], "", megagroup=True)
    conn = db.get_conn()
    # no participants at all (see module docstring)
    conn.execute("DELETE FROM chat_participants WHERE chat_id = ?", (mf["id"],))
    conn.execute("UPDATE chats SET monoforum_of = ? WHERE id = ?", (channel["id"], mf["id"]))
    conn.execute(
        "UPDATE chats SET linked_monoforum_id = ?, version = version + 1 WHERE id = ?",
        (mf["id"], channel["id"]),
    )
    conn.commit()
    return db.get_chat(mf["id"])


def sync_title(channel: dict) -> None:
    """Keep the companion's title equal to the channel's."""
    if channel.get("linked_monoforum_id"):
        conn = db.get_conn()
        conn.execute(
            "UPDATE chats SET title = ?, version = version + 1 WHERE id = ?",
            (channel["title"], channel["linked_monoforum_id"]),
        )
        conn.commit()


# --------------------------------------------------------------------------
# access
# --------------------------------------------------------------------------

def is_monoforum(chat: dict | None) -> bool:
    return bool(chat and chat.get("monoforum_of"))


def channel_of(mf: dict) -> dict | None:
    return db.get_chat(mf["monoforum_of"]) if mf and mf.get("monoforum_of") else None


def is_admin(mf: dict, user_id: int) -> bool:
    ch = channel_of(mf)
    return ch is not None and chdb.can(ch, user_id, "manage_direct_messages")


def admin_ids(mf: dict) -> list[int]:
    ch = channel_of(mf)
    if ch is None:
        return []
    return [p["user_id"] for p in db.get_chat_participants(ch["id"]) if chdb.can(ch, p["user_id"], "manage_direct_messages")]


def can_write(mf: dict, user_id: int) -> bool:
    """May `user_id` open a thread with the channel?"""
    ch = channel_of(mf)
    if ch is None or not ch.get("broadcast_messages_allowed"):
        return False
    if chdb.is_kicked(ch["id"], user_id):
        return False
    return db.is_chat_member(ch["id"], user_id) or bool(ch.get("username"))


def can_see(mf: dict, user_id: int) -> bool:
    return is_admin(mf, user_id) or can_write(mf, user_id)


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------

def set_thread(message_id: int, thread_user_id: int, reply_to_msg_id: int | None = None) -> None:
    conn = db.get_conn()
    conn.execute(
        "UPDATE messages SET saved_peer_user = ?, reply_to_msg_id = COALESCE(?, reply_to_msg_id) WHERE id = ?",
        (thread_user_id, reply_to_msg_id, message_id),
    )
    conn.commit()


def thread_rows(mf: dict, thread_user_id: int, limit=100, offset_id=0, add_offset=0, min_id=0, max_id=0) -> list[dict]:
    return db._fetch_history_window(
        db.get_conn(), "to_chat_id = ? AND saved_peer_user = ?", [mf["id"], thread_user_id],
        limit, offset_id, add_offset, min_id, max_id,
    )


def thread_count(mf: dict, thread_user_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM messages WHERE to_chat_id = ? AND saved_peer_user = ?",
        (mf["id"], thread_user_id),
    ).fetchone()["c"]


def threads(mf: dict) -> list[dict]:
    """[{user_id, top_id}] newest thread first."""
    rows = db.get_conn().execute(
        "SELECT saved_peer_user AS uid, MAX(id) AS top FROM messages "
        "WHERE to_chat_id = ? AND saved_peer_user IS NOT NULL GROUP BY saved_peer_user ORDER BY top DESC",
        (mf["id"],),
    ).fetchall()
    return [{"user_id": r["uid"], "top_id": r["top"]} for r in rows]


def _read_row(mf_id: int, user_id: int) -> dict:
    row = db.get_conn().execute(
        "SELECT admin_read_max, user_read_max FROM monoforum_read WHERE monoforum_id = ? AND user_id = ?",
        (mf_id, user_id),
    ).fetchone()
    return dict(row) if row is not None else {"admin_read_max": 0, "user_read_max": 0}


def mark_admin_read(mf_id: int, user_id: int, max_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO monoforum_read (monoforum_id, user_id, admin_read_max) VALUES (?, ?, ?) "
        "ON CONFLICT(monoforum_id, user_id) DO UPDATE SET admin_read_max = MAX(admin_read_max, excluded.admin_read_max)",
        (mf_id, user_id, max_id),
    )
    conn.commit()


def mark_user_read(mf_id: int, user_id: int, max_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO monoforum_read (monoforum_id, user_id, user_read_max) VALUES (?, ?, ?) "
        "ON CONFLICT(monoforum_id, user_id) DO UPDATE SET user_read_max = MAX(user_read_max, excluded.user_read_max)",
        (mf_id, user_id, max_id),
    )
    conn.commit()


def admin_unread(mf: dict, user_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM messages WHERE to_chat_id = ? AND saved_peer_user = ? "
        "AND from_user_id = ? AND id > ?",
        (mf["id"], user_id, user_id, _read_row(mf["id"], user_id)["admin_read_max"]),
    ).fetchone()["c"]


def delete_thread(mf: dict, user_id: int, max_id: int = 0) -> list[int]:
    conn = db.get_conn()
    sql = "SELECT id FROM messages WHERE to_chat_id = ? AND saved_peer_user = ?"
    params: list = [mf["id"], user_id]
    if max_id:
        sql += " AND id <= ?"
        params.append(max_id)
    ids = [r["id"] for r in conn.execute(sql, params).fetchall()]
    if ids:
        conn.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' for _ in ids)})", ids)
        conn.commit()
    return ids


# --------------------------------------------------------------------------
# TL pieces used by __main__
# --------------------------------------------------------------------------

def message_extras(row: dict, viewer_id: int) -> dict:
    uid = row.get("saved_peer_user")
    if not uid:
        return {}
    extras = {"saved_peer_id": TL.from_dict({"_": "peerUser", "user_id": uid})}
    mf = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
    if mf is not None and row["from_user_id"] != uid:
        # an admin answering: shown as the channel itself
        extras["from_id"] = TL.from_dict({"_": "peerChannel", "channel_id": mf["monoforum_of"]})
        extras["out"] = is_admin(mf, viewer_id)
    return extras


def personalize_out(node, viewer_id: int) -> None:
    """`out` of an admin-sent monoforum message, for one recipient (see
    __main__._personalize_out_flags)."""
    f = getattr(node, "from_id", None)
    if (
        getattr(node, "saved_peer_id", None) is not None
        and f is not None and getattr(f, "_", None) == "peerChannel"
    ):
        ch = db.get_chat(f.channel_id)
        node.out = bool(ch is not None and chdb.can(ch, viewer_id, "manage_direct_messages"))


def paid_price_for(c: dict, viewer_id: int) -> int:
    """Stars this viewer pays per message into the companion `c` (0: free for admins and exceptions).  The price lives
    on the parent broadcast channel; clients take it from the companion's `channel` AND `channelFull`, so both must
    carry it - a companion without it makes the client send without allow_paid_stars (ALLOW_PAYMENT_REQUIRED_<N>)."""
    from velkryn.methods.messages import paid_messages
    try:
        return paid_messages.mono_required_for(viewer_id, c)
    except Exception:
        return 0


def adjust_channel_tl(c: dict, viewer_id: int, d: dict) -> dict:
    """Viewer-specific fields of the companion's `channel` TL: nobody has to
    "join" it, channel admins are its admins, subscribers just write."""
    if not c.get("monoforum_of"):
        return d
    ch = channel_of(c)
    d["monoforum"] = True
    d["megagroup"] = True
    d["broadcast"] = False
    d["left"] = False
    d["participants_count"] = None
    d["send_paid_messages_stars"] = paid_price_for(c, viewer_id) or None
    d["linked_monoforum_id"] = c["monoforum_of"]
    d["broadcast_messages_allowed"] = False
    d["has_link"] = False
    admin = is_admin(c, viewer_id)
    d["creator"] = bool(ch and ch["creator_id"] == viewer_id)
    if admin:
        rights = chdb.admin_rights_of(ch, viewer_id) or {}
        d["admin_rights"] = TL.from_dict({
            **{f: bool(rights.get(f, False)) for f in db.ADMIN_RIGHT_FIELDS if f not in ("manage_ranks",)},
            "_": "chatAdminRights",
        })
    else:
        d["admin_rights"] = None
    return d


def attach_companions(result, client):
    """Every response that carries a channel with direct messages enabled also
    carries the companion channel. The client resolves
    channel.linked_monoforum_id against the chats it has cached; without the
    companion there the "Message" button did nothing when tapped."""
    try:
        if _H is None:
            return result
        if isinstance(result, dict):
            result = TL.from_dict(result)
        chats = getattr(result, "chats", None)
        if not isinstance(chats, list) or not chats:
            return result
        me = _H.current_user(client)
        if me is None:
            return result
        have = {getattr(c, "id", None) for c in chats}
        extra = []
        for c in chats:
            mid = getattr(c, "linked_monoforum_id", None) if getattr(c, "_", "") == "channel" else None
            if mid and mid not in have:
                mf = db.get_chat(mid)
                if mf is not None:
                    extra.append(TL.from_dict(_H.to_tl_channel(mf, me["id"])))
                    have.add(mid)
        if extra:
            result.chats = chats + extra
    except Exception:
        logger.exception("monoforum: attach_companions failed")
    return result


def dialog_tl(mf: dict, thread_user_id: int, top_id: int, viewer_id: int) -> TL:
    exc = db.get_conn().execute("SELECT 1 FROM no_paid_exceptions WHERE parent_id = ? AND user_id = ? LIMIT 1",
                                (mf.get("monoforum_of") or 0, thread_user_id)).fetchone() is not None
    return TL.from_dict({
        "_": "monoForumDialog",
        **({"nopaid_messages_exception": True} if exc else {}),
        "peer": TL.from_dict({"_": "peerUser", "user_id": thread_user_id}),
        "top_message": top_id,
        "read_inbox_max_id": _read_row(mf["id"], thread_user_id)["admin_read_max"],
        "read_outbox_max_id": top_id,
        "unread_count": admin_unread(mf, thread_user_id),
        "unread_reactions_count": 0,
    })


# --------------------------------------------------------------------------
# sending (called from messages.sendMessage / sendMedia in __main__)
# --------------------------------------------------------------------------

def _member_ids_for(mf: dict, thread_user_id: int, actor_id: int) -> list[int]:
    ids = {thread_user_id, actor_id, *admin_ids(mf)}
    return sorted(ids)


async def send(client, mf: dict, text: str, entities, media, media_kind, reply_to, random_id) -> dict | TL:
    me = _H.current_user(client)
    if me is None:
        return _H.AUTH_KEY_UNREGISTERED
    ch = channel_of(mf)
    reply_msg_id = None
    if is_admin(mf, me["id"]):
        thread = None
        kind = getattr(reply_to, "_", None)
        if kind == "inputReplyToMonoForum":
            thread = getattr(getattr(reply_to, "monoforum_peer_id", None), "user_id", None)
        elif kind == "inputReplyToMessage":
            # clients may also put the thread's user into inputReplyToMessage
            thread = getattr(getattr(reply_to, "monoforum_peer_id", None), "user_id", None)
            rid = getattr(reply_to, "reply_to_msg_id", None)
            if rid:
                parent = db.get_message(rid)
                if parent is not None and parent.get("to_chat_id") == mf["id"] and parent.get("saved_peer_user"):
                    reply_msg_id = rid
                    thread = thread or parent["saved_peer_user"]
                elif not thread:
                    return err(400, "MESSAGE_ID_INVALID")
        if not thread or db.get_user(thread) is None:
            return err(400, "REPLY_TO_MONOFORUM_PEER_INVALID")
    else:
        if not can_write(mf, me["id"]):
            return err(403, "CHAT_WRITE_FORBIDDEN")
        thread = me["id"]
        if getattr(reply_to, "_", None) == "inputReplyToMessage":
            parent = db.get_message(reply_to.reply_to_msg_id)
            if parent is not None and parent.get("to_chat_id") == mf["id"] and parent.get("saved_peer_user") == thread:
                reply_msg_id = parent["id"]

    saved = db.send_chat_message(
        me["id"], mf["id"], text, entities=entities, media=media, media_kind=media_kind, random_id=random_id
    )
    set_thread(saved["id"], thread, reply_msg_id)
    pts = db.bump_chat_pts(mf["id"])
    row = db.get_message(saved["id"])
    updates = await _H.sync_updates(
        client,
        [
            TL.from_dict(
                {
                    "_": "updateNewChannelMessage",
                    "message": _H.row_to_tl_message(row, me["id"]),
                    "pts": pts,
                    "pts_count": 1,
                }
            )
        ],
        _H.users_tl_for_ids(_member_ids_for(mf, thread, me["id"]), me),
        [TL.from_dict(_H.to_tl_channel(mf, me["id"])), TL.from_dict(_H.to_tl_channel(ch, me["id"]))],
        saved["date"],
    )
    updates["updates"].insert(
        0, TL.from_dict({"_": "updateMessageID", "id": saved["id"], "random_id": random_id})
    )
    return TL.from_dict(updates)


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user

    def parent_monoforum(me: dict, parent_peer):
        """-> (monoforum, error). `parent_peer` must be an admin-visible monoforum."""
        resolved = helpers.resolve_input_peer(parent_peer, me) if parent_peer is not None else None
        if resolved is None or resolved[0] != "chat" or not is_monoforum(resolved[1]):
            return None, err(400, "PEER_ID_INVALID")
        mf = resolved[1]
        if not is_admin(mf, me["id"]):
            return None, err(403, "CHAT_ADMIN_REQUIRED")
        return mf, None

    def thread_user(me: dict, peer):
        if peer is None or getattr(peer, "_", None) not in ("inputPeerUser",):
            return None
        u = helpers.resolve_input_peer_user(peer, me)
        return u

    def chats_for(me: dict, mf: dict, tl_messages: list) -> list:
        ch = channel_of(mf)
        chats = [TL.from_dict(helpers.to_tl_channel(mf, me["id"])), TL.from_dict(helpers.to_tl_channel(ch, me["id"]))]
        return chats

    @on("messages.getSavedDialogs")
    async def get_saved_dialogs(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        parent = getattr(request.obj, "parent_peer", None)
        if parent is None:
            # plain "Saved Messages" dialogs list: this server keeps no
            # per-source breakdown of them
            return {"_": "messages.savedDialogs", "dialogs": [], "messages": [], "chats": [], "users": []}
        mf, e = parent_monoforum(me, parent)
        if e is not None:
            return e
        limit = max(1, min(request.obj.limit or 50, 100))
        offset_id = request.obj.offset_id or 0
        items = [t for t in threads(mf) if not offset_id or t["top_id"] < offset_id][:limit]
        msgs = [helpers.row_to_tl_message(db.get_message(t["top_id"]), me["id"]) for t in items]
        uids = {t["user_id"] for t in items} | {me["id"]}
        return {
            "_": "messages.savedDialogs",
            "dialogs": [dialog_tl(mf, t["user_id"], t["top_id"], me["id"]) for t in items],
            "messages": msgs,
            "chats": chats_for(me, mf, msgs),
            "users": helpers.users_tl_for_ids(sorted(uids), me),
        }

    @on("messages.getSavedDialogsByID")
    async def get_saved_dialogs_by_id(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        parent = getattr(request.obj, "parent_peer", None)
        if parent is None:
            return {"_": "messages.savedDialogs", "dialogs": [], "messages": [], "chats": [], "users": []}
        mf, e = parent_monoforum(me, parent)
        if e is not None:
            return e
        wanted = []
        for p in request.obj.ids or []:
            u = thread_user(me, p)
            if u is not None:
                wanted.append(u["id"])
        items = [t for t in threads(mf) if t["user_id"] in wanted]
        msgs = [helpers.row_to_tl_message(db.get_message(t["top_id"]), me["id"]) for t in items]
        return {
            "_": "messages.savedDialogs",
            "dialogs": [dialog_tl(mf, t["user_id"], t["top_id"], me["id"]) for t in items],
            "messages": msgs,
            "chats": chats_for(me, mf, msgs),
            "users": helpers.users_tl_for_ids(sorted({t["user_id"] for t in items} | {me["id"]}), me),
        }

    @on("messages.getSavedHistory")
    async def get_saved_history(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        parent = getattr(request.obj, "parent_peer", None)
        if parent is None:
            return {"_": "messages.messages", "messages": [], "topics": [], "chats": [], "users": []}
        mf, e = parent_monoforum(me, parent)
        if e is not None:
            return e
        u = thread_user(me, request.obj.peer)
        if u is None:
            return err(400, "PEER_ID_INVALID")
        rows = thread_rows(
            mf, u["id"], max(1, min(request.obj.limit or 50, 200)), request.obj.offset_id or 0,
            request.obj.add_offset or 0, request.obj.min_id or 0, request.obj.max_id or 0,
        )
        msgs = [helpers.row_to_tl_message(r, me["id"]) for r in rows]
        return {
            "_": "messages.channelMessages",
            "inexact": False,
            "pts": mf.get("pts") or 0,
            "count": thread_count(mf, u["id"]),
            "messages": msgs,
            "topics": [],
            "chats": chats_for(me, mf, msgs),
            "users": helpers.users_tl_for_ids(sorted({u["id"], me["id"]}), me),
        }

    @on("messages.readSavedHistory")
    async def read_saved_history(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        mf, e = parent_monoforum(me, request.obj.parent_peer)
        if e is not None:
            return e
        u = thread_user(me, request.obj.peer)
        if u is None:
            return err(400, "PEER_ID_INVALID")
        mark_admin_read(mf["id"], u["id"], request.obj.max_id or 0)
        return {"_": "boolTrue"}

    @on("messages.deleteSavedHistory")
    async def delete_saved_history(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        mf, e = parent_monoforum(me, getattr(request.obj, "parent_peer", None))
        if e is not None:
            return e
        u = thread_user(me, request.obj.peer)
        if u is None:
            return err(400, "PEER_ID_INVALID")
        ids = delete_thread(mf, u["id"], request.obj.max_id or 0)
        pts = db.get_chat(mf["id"]).get("pts") or 0
        if ids:
            pts = db.bump_chat_pts(mf["id"])
            await helpers.sync_updates(
                client,
                [TL.from_dict({"_": "updateDeleteChannelMessages", "channel_id": mf["id"], "messages": ids,
                               "pts": pts, "pts_count": 1})],
                helpers.users_tl_for_ids(_member_ids_for(mf, u["id"], me["id"]), me),
                [TL.from_dict(helpers.to_tl_channel(mf, me["id"]))],
                int(time.time()),
            )
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": 1 if ids else 0, "offset": 0}
