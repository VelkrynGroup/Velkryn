"""Discussion groups (channel comments) and message replies.

What real Telegram does, and what this module reproduces:

  * Every post of a channel that has a linked discussion group is copied
    ("automatically forwarded") into that group. The copy is a regular row of
    `messages` (to_chat_id = group) carrying fwd_chat_id / fwd_post_id that point
    back at the post. It is shown as a message from the channel itself
    (from_id = peerChannel + fwd_from with channel_post / saved_from_peer).
  * A comment is a reply in the group whose reply_to_top_id is the copy's id.
  * The post carries `replies` (comments=True, channel_id = group, count ...), so
    the client shows "N comments" / "Leave a comment" under it.
  * messages.getDiscussionMessage(channel, post_id) -> the copy in the group (the
    client opens the comment thread from it). This is the call that failed with
    "this post has been removed from the discussion group" before: the copy
    never existed, nor did replies at all.
  * messages.getReplies(group|channel, msg_id) lists the comments,
    messages.readDiscussion marks them read.

Posts made before the group was linked get their copy lazily, the first time
somebody opens their comments (ensure_copy).

Storage: four new columns on `messages` (reply_to_msg_id, reply_to_top_id,
fwd_chat_id, fwd_post_id) and the `discussion_read` table; both are created /
migrated at start by init_tables().
"""
from __future__ import annotations

import contextvars

import time

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL

_H = None  # helpers injected by register()


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "messages",
        {
            "reply_to_msg_id": "INTEGER",
            "reply_to_top_id": "INTEGER",
            "fwd_chat_id": "INTEGER",
            "fwd_post_id": "INTEGER",
            "send_as_chat_id": "INTEGER",
        },
    )
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_messages_reply_top
            ON messages(to_chat_id, reply_to_top_id);
        CREATE INDEX IF NOT EXISTS idx_messages_fwd_post
            ON messages(fwd_post_id);

        CREATE TABLE IF NOT EXISTS discussion_read (
            user_id      INTEGER NOT NULL,
            top_id       INTEGER NOT NULL,
            read_max_id  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, top_id)
        );
        """
    )


# --------------------------------------------------------------------------
# storage helpers
# --------------------------------------------------------------------------

# layer 224: inputReplyToMessage.poll_option (reply to one answer of a poll). resolve_reply() validates it and leaves it
# here for the set_reply() call that follows in the same request.
_POLL_OPT: contextvars.ContextVar = contextvars.ContextVar("reply_poll_option", default=None)
_PO_READY = False


def _po_table() -> None:
    global _PO_READY
    if not _PO_READY:
        db.get_conn().execute("CREATE TABLE IF NOT EXISTS reply_poll_option (msg_id INTEGER PRIMARY KEY, option BLOB NOT NULL)")
        db.get_conn().commit()
        _PO_READY = True


def poll_option_of(message_id: int) -> bytes | None:
    _po_table()
    r = db.get_conn().execute("SELECT option FROM reply_poll_option WHERE msg_id = ?", (message_id,)).fetchone()
    return bytes(r[0]) if r else None


def set_reply(message_id: int, reply_to_msg_id: int | None, top_id: int | None) -> None:
    opt = _POLL_OPT.get()
    _POLL_OPT.set(None)
    if not reply_to_msg_id:
        return
    conn = db.get_conn()
    conn.execute(
        "UPDATE messages SET reply_to_msg_id = ?, reply_to_top_id = ? WHERE id = ?",
        (reply_to_msg_id, top_id or None, message_id),
    )
    if opt:
        _po_table()
        conn.execute("INSERT OR REPLACE INTO reply_poll_option (msg_id, option) VALUES (?,?)", (message_id, opt))
    conn.commit()


def copy_of_post(post_id: int, group_id: int | None = None) -> dict | None:
    conn = db.get_conn()
    if group_id:
        row = conn.execute(
            "SELECT * FROM messages WHERE fwd_post_id = ? AND to_chat_id = ? ORDER BY id LIMIT 1",
            (post_id, group_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM messages WHERE fwd_post_id = ? ORDER BY id DESC LIMIT 1", (post_id,)
        ).fetchone()
    return dict(row) if row is not None else None


def ensure_copy(post: dict, group_id: int) -> tuple[dict, bool]:
    """The discussion-group copy of channel post `post`; created if missing.
    Returns (copy_row, created)."""
    existing = copy_of_post(post["id"], group_id)
    if existing is not None:
        return existing, False
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_chat_id, text, entities, media, media_kind, "
        "grouped_id, date, fwd_chat_id, fwd_post_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            post["from_user_id"], group_id, post.get("text") or "", post.get("entities"),
            post.get("media"), post.get("media_kind"), post.get("grouped_id"),
            post["date"], post["to_chat_id"], post["id"],
        ),
    )
    conn.commit()
    return db.get_message(cur.lastrowid), True


def comments_count(top_id: int) -> int:
    row = db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM messages WHERE reply_to_top_id = ? AND fwd_post_id IS NULL",
        (top_id,),
    ).fetchone()
    return row["c"]


def recent_repliers(top_id: int, limit: int = 3) -> list[int]:
    rows = db.get_conn().execute(
        "SELECT from_user_id FROM messages WHERE reply_to_top_id = ? AND fwd_post_id IS NULL "
        "ORDER BY id DESC LIMIT 50",
        (top_id,),
    ).fetchall()
    out: list[int] = []
    for r in rows:
        if r["from_user_id"] not in out:
            out.append(r["from_user_id"])
        if len(out) >= limit:
            break
    return out


def last_comment_id(top_id: int) -> int | None:
    row = db.get_conn().execute(
        "SELECT MAX(id) AS m FROM messages WHERE reply_to_top_id = ? AND fwd_post_id IS NULL",
        (top_id,),
    ).fetchone()
    return row["m"] or None


def get_read_max(user_id: int, top_id: int) -> int:
    row = db.get_conn().execute(
        "SELECT read_max_id FROM discussion_read WHERE user_id = ? AND top_id = ?", (user_id, top_id)
    ).fetchone()
    return row["read_max_id"] if row is not None else 0


def set_read_max(user_id: int, top_id: int, read_max_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO discussion_read (user_id, top_id, read_max_id) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, top_id) DO UPDATE SET read_max_id = MAX(read_max_id, excluded.read_max_id)",
        (user_id, top_id, read_max_id),
    )
    conn.commit()


def unread_comments(user_id: int, top_id: int) -> int:
    row = db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM messages WHERE reply_to_top_id = ? AND fwd_post_id IS NULL "
        "AND id > ? AND from_user_id != ?",
        (top_id, get_read_max(user_id, top_id), user_id),
    ).fetchone()
    return row["c"]


def linked_group(chat: dict | None) -> dict | None:
    """The discussion group of a broadcast channel (or None)."""
    if chat is None or chat.get("kind") != "broadcast" or not chat.get("linked_chat_id"):
        return None
    group = db.get_chat(chat["linked_chat_id"])
    if group is None or group.get("kind") != "megagroup":
        return None
    return group


def linked_channel(chat: dict | None) -> dict | None:
    """The channel a discussion group belongs to (or None)."""
    if chat is None or chat.get("kind") != "megagroup" or not chat.get("linked_chat_id"):
        return None
    ch = db.get_chat(chat["linked_chat_id"])
    if ch is None or ch.get("kind") != "broadcast":
        return None
    return ch


def can_read_channel(channel: dict, user_id: int) -> bool:
    return db.is_chat_member(channel["id"], user_id) or bool(channel.get("username"))


def try_comment_join(group: dict | None, user_id: int) -> bool:
    """Subscribers of a channel may write in its discussion group without ever
    having "joined" it. This adds them as a (silent - no service message)
    participant the first time they comment, so that every existing membership
    check, live update and read counter just works for them afterwards."""
    channel = linked_channel(group)
    if channel is None or not db.is_chat_member(channel["id"], user_id):
        return False
    ban = db.get_chat_ban(group["id"], user_id)
    if ban is not None and (ban.get("rights") or {}).get("view_messages"):
        return False
    db.add_chat_user(group["id"], user_id, user_id)
    return True


def resolve_reply(reply_to, kind: str, target: dict, me_id: int):
    """InputReplyTo of a send* request -> (reply_to_msg_id, top_id, error).
    Only inputReplyToMessage is understood (stories / monoforum replies are
    ignored). `top_id` is the root of the thread: the explicit top_msg_id the
    client sends inside a comment thread, else the parent's own root, else the
    parent itself if it is a discussion-group copy of a channel post."""
    if reply_to is None or getattr(reply_to, "_", None) != "inputReplyToMessage":
        return None, None, None
    rid = getattr(reply_to, "reply_to_msg_id", None)
    if not rid:
        return None, None, None
    parent = db.get_message(rid)
    ok = False
    if parent is not None:
        if kind == "chat":
            ok = parent.get("to_chat_id") == target["id"]
        else:
            pair = {parent["from_user_id"], parent.get("to_user_id")}
            ok = parent.get("to_chat_id") is None and pair == {me_id, target["id"]}
    if not ok:
        return None, None, err(400, "MESSAGE_ID_INVALID")
    _POLL_OPT.set(None)
    po = getattr(reply_to, "poll_option", None)
    if po:
        import velkryn.methods.messages.polls as _polls
        p = _polls.poll_of_row(parent)
        if p is None or bytes(po).hex() not in {a["option"] for a in p["answers"]}:
            return None, None, err(400, "OPTION_INVALID")
        _POLL_OPT.set(bytes(po))
    top = getattr(reply_to, "top_msg_id", None) or parent.get("reply_to_top_id")
    if not top and parent.get("fwd_post_id"):
        top = parent["id"]
    return rid, top, None


# --------------------------------------------------------------------------
# TL pieces used by __main__.row_to_tl_message
# --------------------------------------------------------------------------

def _peer_channel(channel_id: int) -> dict:
    return {"_": "peerChannel", "channel_id": channel_id}


def replies_tl(row: dict) -> TL | None:
    """`message.replies` for a channel post whose channel has a discussion group."""
    chat = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
    group = linked_group(chat)
    if group is None or row.get("action_type"):
        return None
    copy = copy_of_post(row["id"], group["id"])
    count = comments_count(copy["id"]) if copy else 0
    repliers = recent_repliers(copy["id"]) if copy else []
    return TL.from_dict(
        {
            "_": "messageReplies",
            "comments": True,
            "replies": count,
            "replies_pts": group.get("pts") or 0,
            "recent_repliers": [TL.from_dict({"_": "peerUser", "user_id": u}) for u in repliers] or None,
            "channel_id": group["id"],
            "max_id": last_comment_id(copy["id"]) if copy else None,
            "read_max_id": None,
        }
    )


def message_extras(row: dict, viewer_id: int) -> dict:
    """Extra / overriding keys for a plain `message` built from `row`."""
    extras: dict = {}
    if row.get("reply_to_msg_id"):
        hdr = {
            "_": "messageReplyHeader",
            "reply_to_msg_id": row["reply_to_msg_id"],
            "reply_to_top_id": row.get("reply_to_top_id") or None,
        }
        if row.get("id"):
            opt = poll_option_of(row["id"])
            if opt:
                hdr["poll_option"] = opt
        extras["reply_to"] = TL.from_dict(hdr)
    if row.get("fwd_post_id") and row.get("fwd_chat_id"):
        ch = row["fwd_chat_id"]
        extras["out"] = False
        extras["from_id"] = TL.from_dict(_peer_channel(ch))
        extras["fwd_from"] = TL.from_dict(
            {
                "_": "messageFwdHeader",
                "from_id": TL.from_dict(_peer_channel(ch)),
                "date": row["date"],
                "channel_post": row["fwd_post_id"],
                "saved_from_peer": TL.from_dict(_peer_channel(ch)),
                "saved_from_msg_id": row["fwd_post_id"],
            }
        )
    else:
        replies = replies_tl(row)
        if replies is not None:
            extras["replies"] = replies
    return extras


def with_referenced_channels(chats: list, messages: list, viewer_id: int) -> list:
    """`chats` plus every channel a message in `messages` is "from" (the
    auto-forwarded post copies): the client resolves from_id against `chats`."""
    out = list(chats or [])
    have = {getattr(c, "id", None) for c in out}
    for m in messages or []:
        f = getattr(m, "from_id", None)
        if f is not None and getattr(f, "_", None) == "peerChannel" and f.channel_id not in have:
            c = db.get_chat(f.channel_id)
            if c is not None:
                out.append(TL.from_dict(_H.to_tl_channel(c, viewer_id)))
                have.add(c["id"])
    return out


# --------------------------------------------------------------------------
# live fan-out (called from the send / delete handlers in __main__)
# --------------------------------------------------------------------------

def _member_ids(chat: dict) -> list[int]:
    return [p["user_id"] for p in db.get_chat_participants(chat["id"])]


async def mirror_post(client, channel: dict, post_id: int) -> None:
    """A new post in `channel`: copy it into the discussion group and tell the
    group's members."""
    try:
        group = linked_group(channel)
        post = db.get_message(post_id)
        me = _H.current_user(client)
        if group is None or post is None or me is None:
            return
        copy, created = ensure_copy(post, group["id"])
        if not created:
            return
        pts = db.bump_chat_pts(group["id"])
        await _H.sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": _H.row_to_tl_message(copy, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                )
            ],
            _H.users_tl_for_ids(_member_ids(group), me),
            [TL.from_dict(_H.to_tl_channel(group, me["id"])), TL.from_dict(_H.to_tl_channel(channel, me["id"]))],
            copy["date"],
        )
    except Exception:
        logger.exception("discussion: failed to mirror post {pid}", pid=post_id)


async def notify_comment(client, comment: dict) -> None:
    """A comment was written: the channel post's `replies` changed, so push the
    edited post to the channel's members (live comment counter)."""
    try:
        top = comment.get("reply_to_top_id")
        copy = db.get_message(top) if top else None
        if copy is None or not copy.get("fwd_post_id"):
            return
        post = db.get_message(copy["fwd_post_id"])
        channel = db.get_chat(copy["fwd_chat_id"])
        me = _H.current_user(client)
        if post is None or channel is None or me is None:
            return
        pts = db.bump_chat_pts(channel["id"])
        await _H.sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateEditChannelMessage",
                        "message": _H.row_to_tl_message(post, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                )
            ],
            _H.users_tl_for_ids(_member_ids(channel), me),
            [TL.from_dict(_H.to_tl_channel(channel, me["id"]))],
            int(time.time()),
        )
    except Exception:
        logger.exception("discussion: failed to push comment counter")


async def purge_copies(client, post_ids: list[int]) -> None:
    """Posts were deleted from a channel: remove their copies (and the
    comments under them) from the discussion group."""
    try:
        if not post_ids:
            return
        me = _H.current_user(client)
        conn = db.get_conn()
        marks = ",".join("?" for _ in post_ids)
        copies = [dict(r) for r in conn.execute(
            f"SELECT * FROM messages WHERE fwd_post_id IN ({marks})", post_ids
        ).fetchall()]
        if not copies:
            return
        by_group: dict[int, list[int]] = {}
        for c in copies:
            ids = by_group.setdefault(c["to_chat_id"], [])
            ids.append(c["id"])
            for r in conn.execute(
                "SELECT id FROM messages WHERE reply_to_top_id = ? AND to_chat_id = ?",
                (c["id"], c["to_chat_id"]),
            ).fetchall():
                ids.append(r["id"])
        for ids in by_group.values():
            conn.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' for _ in ids)})", ids)
        conn.commit()
        for group_id, ids in by_group.items():
            group = db.get_chat(group_id)
            if group is None or me is None:
                continue
            pts = db.bump_chat_pts(group_id)
            await _H.sync_updates(
                client,
                [
                    TL.from_dict(
                        {
                            "_": "updateDeleteChannelMessages",
                            "channel_id": group_id,
                            "messages": ids,
                            "pts": pts,
                            "pts_count": 1,
                        }
                    )
                ],
                _H.users_tl_for_ids(_member_ids(group), me),
                [TL.from_dict(_H.to_tl_channel(group, me["id"]))],
                int(time.time()),
            )
    except Exception:
        logger.exception("discussion: failed to purge copies")


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user

    def chats_and_users(me: dict, group: dict, channel: dict | None, tl_messages: list):
        chats = [TL.from_dict(helpers.to_tl_channel(group, me["id"]))]
        if channel is not None:
            chats.append(TL.from_dict(helpers.to_tl_channel(channel, me["id"])))
        chats = with_referenced_channels(chats, tl_messages, me["id"])
        uids = {p["user_id"] for p in db.get_chat_participants(group["id"])}
        uids.add(me["id"])
        for m in tl_messages:
            f = getattr(m, "from_id", None)
            if f is not None and getattr(f, "_", None) == "peerUser":
                uids.add(f.user_id)
        return chats, helpers.users_tl_for_ids(sorted(uids), me)

    def locate_thread(me: dict, peer, msg_id: int):
        """(group, channel, top_row, post_row, error) for a (peer, msg_id) pair
        as sent by the client: either the channel + post id, or the discussion
        group + the id of any message inside it."""
        resolved = helpers.resolve_input_peer(peer, me)
        if resolved is None or resolved[0] != "chat":
            return None, None, None, None, err(400, "PEER_ID_INVALID")
        chat = resolved[1]
        msg = db.get_message(msg_id)
        if chat["kind"] == "broadcast":
            group = linked_group(chat)
            if msg is None or msg.get("to_chat_id") != chat["id"] or group is None:
                return None, None, None, None, err(400, "MSG_ID_INVALID")
            if not can_read_channel(chat, me["id"]):
                return None, None, None, None, err(400, "CHANNEL_PRIVATE")
            top, _ = ensure_copy(msg, group["id"])
            return group, chat, top, msg, None
        if chat["kind"] == "megagroup":
            if msg is None or msg.get("to_chat_id") != chat["id"]:
                return None, None, None, None, err(400, "MSG_ID_INVALID")
            channel = linked_channel(chat)
            if not db.is_chat_member(chat["id"], me["id"]) and not (
                channel is not None and can_read_channel(channel, me["id"])
            ):
                return None, None, None, None, err(400, "CHANNEL_PRIVATE")
            top = msg
            if not msg.get("fwd_post_id") and msg.get("reply_to_top_id"):
                top = db.get_message(msg["reply_to_top_id"]) or msg
            post = db.get_message(top["fwd_post_id"]) if top.get("fwd_post_id") else None
            return chat, channel, top, post, None
        return None, None, None, None, err(400, "PEER_ID_INVALID")

    @on("messages.getDiscussionMessage")
    async def get_discussion_message(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        group, channel, top, post, error = locate_thread(me, request.obj.peer, request.obj.msg_id)
        if error is not None:
            return error
        if not top.get("fwd_post_id"):
            return err(400, "MSG_ID_INVALID")
        tl_msg = helpers.row_to_tl_message(top, me["id"])
        chats, users = chats_and_users(me, group, channel, [tl_msg])
        read_max = get_read_max(me["id"], top["id"])
        return {
            "_": "messages.discussionMessage",
            "messages": [tl_msg],
            "max_id": last_comment_id(top["id"]),
            "read_inbox_max_id": read_max or None,
            "read_outbox_max_id": None,
            "unread_count": unread_comments(me["id"], top["id"]),
            "chats": chats,
            "users": users,
        }

    @on("messages.getReplies")
    async def get_replies(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        obj = request.obj
        group, channel, top, post, error = locate_thread(me, obj.peer, obj.msg_id)
        if error is not None:
            return error
        limit = max(1, min(obj.limit or 50, 200))
        rows = db._fetch_history_window(
            db.get_conn(),
            "to_chat_id = ? AND reply_to_top_id = ? AND fwd_post_id IS NULL",
            [group["id"], top["id"]],
            limit,
            obj.offset_id or 0,
            obj.add_offset or 0,
            obj.min_id or 0,
            obj.max_id or 0,
        )
        tl_msgs = [helpers.row_to_tl_message(r, me["id"]) for r in rows]
        chats, users = chats_and_users(me, group, channel, tl_msgs)
        return {
            "_": "messages.channelMessages",
            "inexact": False,
            "pts": group.get("pts") or 0,
            "count": comments_count(top["id"]),
            "messages": tl_msgs,
            "topics": [],
            "chats": chats,
            "users": users,
        }

    @on("messages.readDiscussion")
    async def read_discussion(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        group, channel, top, post, error = locate_thread(me, request.obj.peer, request.obj.msg_id)
        if error is not None:
            return error
        set_read_max(me["id"], top["id"], request.obj.read_max_id or 0)
        return {"_": "boolTrue"}
