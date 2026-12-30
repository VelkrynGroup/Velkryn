"""More messages.* methods (pins, forwards, drafts, mentions, invites, ...).

  getMessages, getChats, getCommonChats, getMessagesViews, receivedMessages
  forwardMessages                  real forward header (table msg_fwd), albums keep grouping
  updatePinnedMessage, unpinAllMessages      (table msg_pins, service message, updatePinned*)
  saveDraft, clearAllDrafts        (+ getAllDrafts / dialog.draft via helpers below)
  markDialogUnread, getDialogUnreadMarks
  getUnreadMentions, readMentions, readMessageContents
  toggleNoForwards                 (table chat_flags; enforced by forwardMessages)
  hidePeerSettingsBar, reportSpam, report
  getOutboxReadDate, getMessageReadParticipants   (read_log, filled by a db.mark_history_read wrapper)
  getSearchResultsCalendar, sendScreenshotNotification
  getExportedChatInvites, getExportedChatInvite, editExportedChatInvite,
  deleteExportedChatInvite, deleteRevokedExportedChatInvites, getAdminsWithInvites
  (+ exportChatInvite with expire/limit/title/request_needed: see export_invite())

Hooks used from __main__: message_extras, dialog_extras, action_tl, all_drafts, pinned_id,
pinned_search, common_count, noforwards, peer_bar_hidden, invite_error.
"""
from __future__ import annotations

import json
import re
import secrets
import time

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.db.channels_db as chdb
import velkryn.methods.messages.discussion as discussion_mod
import velkryn.methods.contacts.contacts as contacts_mod

_H = None
DAY = 86400
READ_DATE_MAX_AGE = 7 * DAY
CHANNEL_KINDS = ("megagroup", "broadcast")


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(o, name, default=None):
    v = getattr(o, name, None)
    return default if v is None else v


def _now() -> int:
    return int(time.time())


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS msg_pins (
            msg_id   INTEGER NOT NULL,
            owner_id INTEGER NOT NULL DEFAULT 0,
            date     INTEGER NOT NULL,
            PRIMARY KEY (msg_id, owner_id)
        );
        CREATE TABLE IF NOT EXISTS msg_fwd (
            msg_id       INTEGER PRIMARY KEY,
            from_kind    TEXT NOT NULL,
            from_id      INTEGER,
            from_name    TEXT,
            orig_date    INTEGER NOT NULL,
            channel_post INTEGER,
            src_msg_id   INTEGER,
            src_chat_id  INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_msg_fwd_src ON msg_fwd(src_msg_id);
        CREATE TABLE IF NOT EXISTS msg_views (
            msg_id  INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            PRIMARY KEY (msg_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS drafts (
            user_id      INTEGER NOT NULL,
            peer_kind    TEXT NOT NULL,
            peer_id      INTEGER NOT NULL,
            text         TEXT NOT NULL DEFAULT '',
            entities     TEXT,
            reply_to     INTEGER,
            no_webpage   INTEGER NOT NULL DEFAULT 0,
            invert_media INTEGER NOT NULL DEFAULT 0,
            date         INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS dialog_unread (
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS mention_reads (
            user_id INTEGER NOT NULL,
            msg_id  INTEGER NOT NULL,
            PRIMARY KEY (user_id, msg_id)
        );
        CREATE TABLE IF NOT EXISTS read_log (
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            max_id    INTEGER NOT NULL,
            date      INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_read_log ON read_log(peer_kind, peer_id, user_id, max_id);
        CREATE TABLE IF NOT EXISTS msg_reports (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            msg_ids   TEXT NOT NULL,
            option    TEXT NOT NULL,
            message   TEXT NOT NULL DEFAULT '',
            date      INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS peer_bar_hidden (
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS chat_flags (
            chat_id    INTEGER PRIMARY KEY,
            noforwards INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(chat_invites)")}
    for name, ddl in (
        ("title", "ALTER TABLE chat_invites ADD COLUMN title TEXT"),
        ("expire_date", "ALTER TABLE chat_invites ADD COLUMN expire_date INTEGER"),
        ("usage_limit", "ALTER TABLE chat_invites ADD COLUMN usage_limit INTEGER"),
        ("request_needed", "ALTER TABLE chat_invites ADD COLUMN request_needed INTEGER NOT NULL DEFAULT 0"),
        ("permanent", "ALTER TABLE chat_invites ADD COLUMN permanent INTEGER NOT NULL DEFAULT 1"),
    ):
        if name not in cols:
            conn.execute(ddl)
    db._ensure_columns(conn, "msg_views", {"date": "INTEGER"})
    conn.commit()


def _q(sql: str, params=()):
    return db.get_conn().execute(sql, params)


def _exec(sql: str, params=()):
    conn = db.get_conn()
    conn.execute(sql, params)
    conn.commit()


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _resolve_user(inp, me: dict):
    """InputUser / InputPeer(user) -> user row."""
    t = getattr(inp, "_", None)
    if t in ("inputUserSelf", "inputPeerSelf"):
        return me
    if t in ("inputUser", "inputPeerUser"):
        return db.get_user(inp.user_id)
    return None


def _is_admin(chat: dict, user_id: int) -> bool:
    return chat["creator_id"] == user_id or db.is_chat_admin(chat["id"], user_id)


def _cleared_up_to(user_id: int, row: dict) -> int:
    if row.get("to_chat_id"):
        kind, pid = "chat", row["to_chat_id"]
    else:
        kind = "user"
        pid = row["to_user_id"] if row["from_user_id"] == user_id else row["from_user_id"]
    r = _q("SELECT cleared_up_to FROM dialog_state WHERE user_id=? AND peer_kind=? AND peer_id=?",
           (user_id, kind, pid)).fetchone()
    return r[0] if r else 0


def can_see(me: dict, row: dict | None) -> bool:
    if row is None:
        return False
    cid = row.get("to_chat_id")
    if cid:
        chat = db.get_chat(cid)
        if chat is None or chat.get("monoforum_of"):
            return False
        if not db.is_chat_member(cid, me["id"]):
            if not (chat.get("username") and chat["kind"] in CHANNEL_KINDS):
                return False
    elif me["id"] not in (row["from_user_id"], row.get("to_user_id")):
        return False
    return row["id"] > _cleared_up_to(me["id"], row)


def _row_in_peer(me: dict, kind: str, target: dict, row: dict | None) -> bool:
    if row is None:
        return False
    if kind == "user":
        return row.get("to_chat_id") is None and {row["from_user_id"], row.get("to_user_id")} == {me["id"], target["id"]}
    return row.get("to_chat_id") == target["id"]


def _peer_tl(kind: str, target: dict) -> TL:
    if kind == "user":
        return TL.from_dict({"_": "peerUser", "user_id": target["id"]})
    return TL.from_dict(_H.peer_dict_for_chat(target))


def _is_channel(kind: str, target: dict) -> bool:
    return kind == "chat" and target["kind"] in CHANNEL_KINDS


def _pack(me: dict, rows: list[dict], *, slice_count: int | None = None) -> dict:
    msgs = [_H.row_to_tl_message(r, me["id"]) for r in rows]
    chat_ids = {r["to_chat_id"] for r in rows if r.get("to_chat_id")}
    chats = []
    for cid in chat_ids:
        c = db.get_chat(cid)
        if c is not None:
            chats.append(TL.from_dict(_H.chat_or_channel_tl(c, me["id"])))
    uids = {me["id"]}
    for r in rows:
        uids.add(r["from_user_id"])
        if r.get("to_user_id"):
            uids.add(r["to_user_id"])
    out = {"_": "messages.messages", "messages": msgs, "topics": [], "chats": chats,
           "users": _H.users_tl_for_ids(uids, me)}
    if slice_count is not None:
        out["_"] = "messages.messagesSlice"
        out["count"] = slice_count
    return out


def _chat_users(chat: dict, me: dict) -> list:
    return _H.users_tl_for_ids({p["user_id"] for p in db.get_chat_participants(chat["id"])} | {me["id"]}, me)


def _add_service(from_id: int, to_user, to_chat, action_type: str, data: dict, reply_to=None) -> dict:
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_user_id, to_chat_id, text, action_type, action_data, date, reply_to_msg_id) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (from_id, to_user, to_chat, "", action_type, json.dumps(data), _now(), reply_to))
    conn.commit()
    return db.get_message(cur.lastrowid)


def _new_msg_update(me: dict, kind: str, target: dict, row: dict) -> TL:
    msg = _H.row_to_tl_message(row, me["id"])
    if _is_channel(kind, target):
        return TL.from_dict({"_": "updateNewChannelMessage", "message": msg,
                             "pts": db.bump_chat_pts(target["id"]), "pts_count": 1})
    return TL.from_dict({"_": "updateNewMessage", "message": msg, "pts": 0, "pts_count": 1})


async def _sync(client, me: dict, kind: str, target: dict, updates: list, date: int | None = None, only_me: bool = False):
    """Fan `updates` out to everyone in the peer; returns the envelope dict for the RPC result."""
    if only_me:
        users, chats = _H.users_tl_for_ids({me["id"]}, me), []
    elif kind == "user":
        users, chats = _H.users_tl_for_ids({me["id"], target["id"]}, me), []
    else:
        users = _chat_users(target, me)
        chats = [TL.from_dict(_H.chat_or_channel_tl(target, me["id"]))]
    return await _H.sync_updates(client, updates, users, chats, date or _now())


def _empty_updates() -> TL:
    return TL.from_dict(_H.build_updates([], [], [], _now()))


def action_tl(action_type: str, data: dict):
    if action_type == "pin_message":
        return TL.from_dict({"_": "messageActionPinMessage"})
    if action_type == "screenshot":
        return TL.from_dict({"_": "messageActionScreenshotTaken"})
    if action_type in ("star_gift", "star_gift_unique", "gift_premium", "gift_stars"):
        import velkryn.methods.payments.gifts as gifts
        return gifts.action_tl(action_type, data)
    if action_type in ("gift_code", "giveaway_launch", "giveaway_results", "prize_stars"):
        import velkryn.methods.payments.giveaways as giveaways
        return giveaways.action_tl(action_type, data)
    return None


# --------------------------------------------------------------------------
# flags / pins / forwards / mentions
# --------------------------------------------------------------------------

def noforwards(chat_id: int) -> bool:
    r = _q("SELECT noforwards FROM chat_flags WHERE chat_id=?", (chat_id,)).fetchone()
    return bool(r and r[0])


def _fwd_row(msg_id: int):
    r = _q("SELECT * FROM msg_fwd WHERE msg_id=?", (msg_id,)).fetchone()
    return dict(r) if r else None


def _is_pinned(msg_id: int, viewer_id: int) -> bool:
    return _q("SELECT 1 FROM msg_pins WHERE msg_id=? AND owner_id IN (0, ?)", (msg_id, viewer_id)).fetchone() is not None


def _pin_rows(me: dict, kind: str, target: dict) -> list[int]:
    """Pinned message ids of a peer as `me` sees them, newest pin first."""
    if kind == "user":
        sql = ("SELECT p.msg_id FROM msg_pins p JOIN messages m ON m.id = p.msg_id "
               "WHERE p.owner_id IN (0, ?) AND m.to_chat_id IS NULL AND "
               "((m.from_user_id=? AND m.to_user_id=?) OR (m.from_user_id=? AND m.to_user_id=?)) "
               "ORDER BY p.date DESC, p.msg_id DESC")
        params = (me["id"], me["id"], target["id"], target["id"], me["id"])
    else:
        sql = ("SELECT p.msg_id FROM msg_pins p JOIN messages m ON m.id = p.msg_id "
               "WHERE p.owner_id IN (0, ?) AND m.to_chat_id=? ORDER BY p.date DESC, p.msg_id DESC")
        params = (me["id"], target["id"])
    return [r[0] for r in _q(sql, params).fetchall()]


def pinned_id(kind: str, peer_id: int, viewer_id: int):
    me = {"id": viewer_id}
    ids = _pin_rows(me, kind, {"id": peer_id})
    return ids[0] if ids else None


def pinned_search(me: dict, kind: str, target: dict, o) -> dict:
    ids = _pin_rows(me, kind, target)
    offset_id = g(o, "offset_id", 0)
    if offset_id:
        ids = [i for i in ids if i < offset_id]
    ids = sorted(ids, reverse=True)
    total = len(ids)
    rows = [r for r in (db.get_message(i) for i in ids[: g(o, "limit", 100) or 100]) if r]
    return _pack(me, rows, slice_count=total)


def _is_mention(row: dict, user_id: int, username: str | None) -> bool:
    if row["from_user_id"] == user_id or row.get("action_type") or not row.get("to_chat_id"):
        return False
    try:
        ents = json.loads(row["entities"]) if row.get("entities") else []
    except ValueError:
        ents = []
    for e in ents:
        if e.get("_") in ("messageEntityMentionName", "inputMessageEntityMentionName") and e.get("user_id") == user_id:
            return True
    text = row.get("text") or ""
    if username and re.search(r"(?<!\w)@" + re.escape(username) + r"(?!\w)", text, re.I):
        return True
    rid = row.get("reply_to_msg_id")
    if rid:
        parent = db.get_message(rid)
        if parent is not None and parent["from_user_id"] == user_id:
            return True
    return False


def _mention_unread(row: dict, user_id: int) -> bool:
    if _q("SELECT 1 FROM mention_reads WHERE user_id=? AND msg_id=?", (user_id, row["id"])).fetchone():
        return False
    u = db.get_user(user_id) or {}
    return _is_mention(row, user_id, u.get("username"))


def _unread_mention_ids(me: dict, chat: dict, limit: int = 300) -> list[int]:
    if chat["kind"] == "broadcast":
        return []
    read_max = db.get_effective_read_max_id(me["id"], "chat", chat["id"])
    out = []
    for r in _q("SELECT * FROM messages WHERE to_chat_id=? AND id>? ORDER BY id DESC LIMIT ?",
                (chat["id"], read_max, limit)).fetchall():
        r = dict(r)
        if _mention_unread(r, me["id"]):
            out.append(r["id"])
    return out


def message_extras(row: dict, viewer_id: int) -> dict:
    ex: dict = {}
    try:
        mid = row["id"]
        if _is_pinned(mid, viewer_id):
            ex["pinned"] = True
        f = _fwd_row(mid)
        if f is not None:
            hdr = {"_": "messageFwdHeader", "date": f["orig_date"]}
            if f["from_kind"] == "user" and f["from_id"]:
                if db.check_privacy(f["from_id"], "Forwards", viewer_id):
                    hdr["from_id"] = TL.from_dict({"_": "peerUser", "user_id": f["from_id"]})
                else:
                    hdr["from_name"] = f["from_name"] or ""
            elif f["from_kind"] == "chat" and f["from_id"]:
                src = db.get_chat(f["from_id"])
                hdr["from_id"] = TL.from_dict(_H.peer_dict_for_chat(src) if src else {"_": "peerChannel", "channel_id": f["from_id"]})
                if f["channel_post"]:
                    hdr["channel_post"] = f["channel_post"]
            else:
                hdr["from_name"] = f["from_name"] or ""
            ex["fwd_from"] = TL.from_dict(hdr)
        cid = row.get("to_chat_id")
        if cid:
            if noforwards(cid):
                ex["noforwards"] = True
            chat = db.get_chat(cid)
            if chat is not None and chat["kind"] == "broadcast" and not row.get("action_type"):
                ex["views"] = max(1, _q("SELECT COUNT(*) FROM msg_views WHERE msg_id=?", (mid,)).fetchone()[0])
                ex["forwards"] = _q("SELECT COUNT(*) FROM msg_fwd WHERE src_msg_id=?", (mid,)).fetchone()[0] or None
            if _mention_unread(row, viewer_id):
                ex["mentioned"] = True
    except Exception:  # extras must never break message rendering
        logger.exception("messages_ext.message_extras")
    return ex


# --------------------------------------------------------------------------
# drafts / unread marks (dialog hooks)
# --------------------------------------------------------------------------

def _draft_tl(d: dict) -> TL:
    ents = None
    if d.get("entities"):
        ents = [TL.from_dict(e) for e in json.loads(d["entities"])] or None
    reply = None
    if d.get("reply_to"):
        reply = TL.from_dict({"_": "inputReplyToMessage", "reply_to_msg_id": d["reply_to"]})
    return TL.from_dict({"_": "draftMessage", "no_webpage": bool(d["no_webpage"]),
                         "invert_media": bool(d["invert_media"]), "reply_to": reply,
                         "message": d["text"], "entities": ents, "date": d["date"]})


def _get_draft(user_id: int, kind: str, peer_id: int):
    r = _q("SELECT * FROM drafts WHERE user_id=? AND peer_kind=? AND peer_id=?", (user_id, kind, peer_id)).fetchone()
    return dict(r) if r else None


def dialog_extras(user_id: int, kind: str, peer_id: int) -> dict:
    ex: dict = {}
    try:
        ex["unread_mark"] = _q("SELECT 1 FROM dialog_unread WHERE user_id=? AND peer_kind=? AND peer_id=?",
                               (user_id, kind, peer_id)).fetchone() is not None
        d = _get_draft(user_id, kind, peer_id)
        if d is not None:
            ex["draft"] = _draft_tl(d)
        if kind == "chat":
            chat = db.get_chat(peer_id)
            if chat is not None:
                ex["unread_mentions_count"] = len(_unread_mention_ids({"id": user_id}, chat))
    except Exception:
        logger.exception("messages_ext.dialog_extras")
    return ex


def all_drafts(me: dict) -> dict:
    updates, user_ids, chat_ids = [], {me["id"]}, set()
    for r in _q("SELECT * FROM drafts WHERE user_id=?", (me["id"],)).fetchall():
        d = dict(r)
        if d["peer_kind"] == "user":
            peer = {"_": "peerUser", "user_id": d["peer_id"]}
            user_ids.add(d["peer_id"])
        else:
            chat = db.get_chat(d["peer_id"])
            if chat is None:
                continue
            peer = _H.peer_dict_for_chat(chat)
            chat_ids.add(chat["id"])
        updates.append(TL.from_dict({"_": "updateDraftMessage", "peer": TL.from_dict(peer), "draft": _draft_tl(d)}))
    chats = [TL.from_dict(_H.chat_or_channel_tl(db.get_chat(c), me["id"])) for c in chat_ids]
    return _H.build_updates(updates, _H.users_tl_for_ids(user_ids, me), chats, _now())


def common_count(me: dict, target: dict) -> int:
    if me["id"] == target["id"]:
        return 0
    return len(_common_chat_ids(me["id"], target["id"]))


def _common_chat_ids(a: int, b: int) -> list[int]:
    rows = _q("SELECT c.id FROM chats c JOIN chat_participants p1 ON p1.chat_id=c.id AND p1.user_id=? "
              "JOIN chat_participants p2 ON p2.chat_id=c.id AND p2.user_id=? "
              "WHERE c.kind != 'broadcast' AND c.monoforum_of IS NULL AND c.migrated_to_id IS NULL "
              "ORDER BY c.id DESC", (a, b)).fetchall()
    return [r[0] for r in rows]


def peer_bar_hidden(user_id: int, kind: str, peer_id: int) -> bool:
    return _q("SELECT 1 FROM peer_bar_hidden WHERE user_id=? AND peer_kind=? AND peer_id=?",
              (user_id, kind, peer_id)).fetchone() is not None


# --------------------------------------------------------------------------
# invites
# --------------------------------------------------------------------------

def invite_error(inv: dict) -> str | None:
    """Reason a link can't be used any more, else None."""
    if inv["revoked"]:
        return "INVITE_HASH_EXPIRED"
    exp = inv.get("expire_date")
    if exp and exp <= _now():
        return "INVITE_HASH_EXPIRED"
    lim = inv.get("usage_limit")
    if lim and inv["usage"] >= lim:
        return "USERS_TOO_MUCH"
    return None


def _link_hash(link: str) -> str:
    h = (link or "").strip().rstrip("/").rsplit("/", 1)[-1]
    return h.lstrip("+")


def _invite_tl(inv: dict) -> TL:
    return TL.from_dict({
        "_": "chatInviteExported", "revoked": bool(inv["revoked"]), "permanent": bool(inv.get("permanent", 1)),
        "request_needed": bool(inv.get("request_needed")),
        "link": f"https://t.me/joinchat/{inv['hash']}", "admin_id": inv["creator_id"], "date": inv["created_at"],
        "expire_date": inv.get("expire_date") or None, "usage_limit": inv.get("usage_limit") or None,
        "usage": inv["usage"], "title": inv.get("title") or None,
    })


def export_invite(chat: dict, me: dict, o) -> TL:
    """messages.exportChatInvite with extra options: a new, non-permanent link."""
    if g(o, "legacy_revoke_permanent", False):
        _exec("UPDATE chat_invites SET revoked=1 WHERE chat_id=? AND permanent=1 AND revoked=0", (chat["id"],))
    h = secrets.token_urlsafe(16)
    request_needed = 1 if g(o, "request_needed", False) else 0
    lim = g(o, "usage_limit", 0)
    if request_needed:
        lim = 0  # real Telegram: usage_limit and request_needed are mutually exclusive
    _exec("INSERT INTO chat_invites (hash, chat_id, creator_id, created_at, revoked, usage, title, expire_date, "
          "usage_limit, request_needed, permanent) VALUES (?,?,?,?,0,0,?,?,?,?,0)",
          (h, chat["id"], me["id"], _now(), g(o, "title", None) or None, g(o, "expire_date", 0) or None,
           lim or None, request_needed))
    return _invite_tl(db.get_invite_by_hash(h))


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    resolve_peer = helpers.resolve_input_peer

    # record when somebody read a history (getOutboxReadDate / getMessageReadParticipants)
    if not getattr(db.mark_history_read, "_mx_wrapped", False):
        _orig_mark = db.mark_history_read

        def _mark(user_id, peer_kind, peer_id, max_id):
            _orig_mark(user_id, peer_kind, peer_id, max_id)
            try:
                _exec("INSERT INTO read_log (user_id, peer_kind, peer_id, max_id, date) VALUES (?,?,?,?,?)",
                      (user_id, peer_kind, peer_id, max_id, _now()))
            except Exception:
                logger.exception("read_log")

        _mark._mx_wrapped = True
        db.mark_history_read = _mark

    def need_user(client):
        me = current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def peer_or_err(me, peer):
        r = resolve_peer(peer, me)
        if r is None:
            return None, None, err(400, "PEER_ID_INVALID")
        kind, target = r
        if kind == "chat" and target.get("monoforum_of"):
            return None, None, err(400, "PEER_ID_INVALID")
        return kind, target, None

    def send_error(me, kind, target):
        if kind == "user":
            if target["id"] != me["id"] and db.is_blocked(target["id"], me["id"]):
                return err(403, "USER_IS_BLOCKED")
            return None
        if (not db.is_chat_member(target["id"], me["id"]) and not discussion_mod.try_comment_join(target, me["id"])) \
                or target.get("migrated_to_id"):
            return err(400, "PEER_ID_INVALID")
        if _is_admin(target, me["id"]):
            return None
        if target["kind"] == "broadcast":
            return err(403, "CHAT_WRITE_FORBIDDEN")
        if (target.get("default_banned_rights") or {}).get("send_messages"):
            return err(403, "CHAT_WRITE_FORBIDDEN")
        ban = db.get_chat_ban(target["id"], me["id"])
        if ban is not None and ban["rights"].get("send_messages"):
            return err(403, "CHAT_WRITE_FORBIDDEN")
        return None

    def pin_error(me, kind, target):
        if kind == "user":
            return None
        if target.get("migrated_to_id") or not db.is_chat_member(target["id"], me["id"]):
            return err(400, "PEER_ID_INVALID")
        if _is_admin(target, me["id"]):
            return None
        if target["kind"] == "broadcast" or (target.get("default_banned_rights") or {}).get("pin_messages"):
            return err(403, "CHAT_ADMIN_REQUIRED")
        ban = db.get_chat_ban(target["id"], me["id"])
        if ban is not None and ban["rights"].get("pin_messages"):
            return err(403, "CHAT_ADMIN_REQUIRED")
        return None

    # ---------------- reading ----------------

    @on("messages.getMessages")
    async def get_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        rows, seen = [], set()
        for inp in request.obj.id:
            t = getattr(inp, "_", None)
            mid = g(inp, "id", 0)
            if t == "inputMessageReplyTo":
                base = db.get_message(mid)
                mid = base.get("reply_to_msg_id") if base and can_see(me, base) else 0
            elif t != "inputMessageID":
                continue
            row = db.get_message(mid) if mid else None
            if row is not None and can_see(me, row) and row["id"] not in seen:
                seen.add(row["id"])
                rows.append(row)
        return _pack(me, rows)

    @on("messages.getChats")
    async def get_chats(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chats = []
        for cid in request.obj.id:
            c = db.get_chat(cid)
            if c is not None and c["kind"] not in CHANNEL_KINDS and db.is_chat_member(cid, me["id"]):
                chats.append(TL.from_dict(_H.chat_or_channel_tl(c, me["id"])))
        return {"_": "messages.chats", "chats": chats}

    @on("messages.getCommonChats")
    async def get_common_chats(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        user = _resolve_user(request.obj.user_id, me)
        if user is None:
            return err(400, "USER_ID_INVALID")
        if user["id"] == me["id"]:
            return {"_": "messages.chats", "chats": []}
        ids = _common_chat_ids(me["id"], user["id"])
        max_id = g(request.obj, "max_id", 0)
        if max_id:
            ids = [i for i in ids if i < max_id]
        limit = min(max(g(request.obj, "limit", 100), 1), 100)
        chats = [TL.from_dict(_H.chat_or_channel_tl(db.get_chat(i), me["id"])) for i in ids[:limit]]
        return {"_": "messages.chats", "chats": chats}

    @on("messages.getMessagesViews")
    async def get_messages_views(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        out = []
        for mid in request.obj.id:
            row = db.get_message(mid)
            if kind != "chat" or target["kind"] != "broadcast" or not _row_in_peer(me, kind, target, row) or row.get("action_type"):
                out.append(TL.from_dict({"_": "messageViews"}))
                continue
            if g(request.obj, "increment", False):
                _exec("INSERT OR IGNORE INTO msg_views (msg_id, user_id, date) VALUES (?,?,?)", (mid, me["id"], int(time.time())))
            d = {"_": "messageViews",
                 "views": max(1, _q("SELECT COUNT(*) FROM msg_views WHERE msg_id=?", (mid,)).fetchone()[0]),
                 "forwards": _q("SELECT COUNT(*) FROM msg_fwd WHERE src_msg_id=?", (mid,)).fetchone()[0]}
            replies = discussion_mod.replies_tl(row)
            if replies is not None:
                d["replies"] = replies
            out.append(TL.from_dict(d))
        chats = [TL.from_dict(_H.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        return {"_": "messages.messageViews", "views": out, "chats": chats,
                "users": _H.users_tl_for_ids({me["id"]}, me)}

    @on("messages.receivedMessages")
    async def received_messages(client, request, session_id):
        # cloud chats need no delivery receipts (this was only for secret chats before)
        me, e = need_user(client)
        if e:
            return e
        max_id = int(getattr(request.obj, "max_id", 0) or 0)
        rows = db.get_conn().execute(
            "SELECT id FROM messages WHERE to_user_id = ? AND from_user_id != ? AND id <= ? ORDER BY id DESC LIMIT 100",
            (me["id"], me["id"], max_id)).fetchall()
        return {"_": "vector", "data": [TL.from_dict({"_": "receivedNotifyMessage", "id": r[0], "flags": 0})
                                        for r in reversed(rows)]}

    # ---------------- forwarding ----------------

    @on("messages.forwardMessages")
    async def forward_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        ids = list(o.id)
        rand = list(o.random_id)
        if not ids or len(ids) != len(rand):
            return err(400, "RANDOM_ID_INVALID" if ids else "MESSAGE_ID_INVALID")
        if g(o, "schedule_date", 0):
            return err(400, "SCHEDULE_DATE_INVALID")
        fkind, fpeer, e = peer_or_err(me, o.from_peer)
        if e:
            return e
        tkind, tpeer, e = peer_or_err(me, o.to_peer)
        if e:
            return e
        if (fkind == "chat" and noforwards(fpeer["id"])) or (
                fkind == "user" and __import__("velkryn.methods.messages.layer225_more", fromlist=["x"]).pair_noforwards(
                    me["id"], fpeer["id"])):
            return err(400, "CHAT_FORWARDS_RESTRICTED")
        e = send_error(me, tkind, tpeer)
        if e:
            return e
        sources = []
        for mid, rid in zip(ids, rand):
            row = db.get_message(mid)
            if not _row_in_peer(me, fkind, fpeer, row) or not can_see(me, row):
                return err(400, "MESSAGE_ID_INVALID")
            if row.get("action_type"):
                continue
            sources.append((row, rid))
        if not sources:
            return err(400, "MESSAGE_ID_INVALID")
        reply_id, reply_top, e = discussion_mod.resolve_reply(g(o, "reply_to", None), tkind, tpeer, me["id"])
        if e is not None:
            return e
        contacts_mod.bump_for_message(me["id"], tkind, tpeer["id"], tpeer.get("kind") if tkind == "chat" else None)

        drop_author = g(o, "drop_author", False)
        drop_caps = g(o, "drop_media_captions", False)
        album_map: dict = {}
        id_updates, new_updates, mirror = [], [], []
        for src, rid in sources:
            dup = db.find_message_by_random_id(me["id"], rid)
            if dup is not None and dup["id"] > 0:
                saved_row = dup
                fresh = False
            else:
                fresh = True
                media = json.loads(src["media"]) if src.get("media") else None
                ents = json.loads(src["entities"]) if src.get("entities") else None
                text = src.get("text") or ""
                if media and drop_caps:
                    text, ents = "", None
                grouped = None
                if src.get("grouped_id"):
                    grouped = album_map.setdefault(src["grouped_id"], secrets.randbits(62))
                if tkind == "chat":
                    saved = db.send_chat_message(me["id"], tpeer["id"], text, entities=ents, media=media,
                                                 media_kind=src.get("media_kind"), grouped_id=grouped, random_id=rid)
                else:
                    saved = db.send_message(me["id"], tpeer["id"], text, entities=ents, media=media,
                                            media_kind=src.get("media_kind"), grouped_id=grouped, random_id=rid)
                discussion_mod.set_reply(saved["id"], reply_id, reply_top)
                if not drop_author:
                    _record_forward(src, fkind, fpeer, saved["id"])
                saved_row = db.get_message(saved["id"])
            id_updates.append(TL.from_dict({"_": "updateMessageID", "id": saved_row["id"], "random_id": rid}))
            if fresh:
                new_updates.append(_new_msg_update(me, tkind, tpeer, saved_row))
                mirror.append(saved_row["id"])
        env = await _sync(client, me, tkind, tpeer, new_updates)
        env["updates"][0:0] = id_updates
        if tkind == "chat" and tpeer["kind"] == "broadcast":
            for mid in mirror:
                await discussion_mod.mirror_post(client, tpeer, mid)
        return TL.from_dict(env)

    def _record_forward(src, fkind, fpeer, new_id):
        prev = _fwd_row(src["id"])
        if prev is not None:
            rec = (new_id, prev["from_kind"], prev["from_id"], prev["from_name"], prev["orig_date"], prev["channel_post"])
        elif src.get("fwd_chat_id") and src.get("fwd_post_id"):
            rec = (new_id, "chat", src["fwd_chat_id"], None, src["date"], src["fwd_post_id"])
        elif fkind == "chat" and fpeer["kind"] == "broadcast":
            rec = (new_id, "chat", fpeer["id"], None, src["date"], src["id"])
        else:
            # the author is always recorded; whether a viewer sees the link or just the name is decided on
            # display (message_extras) from the author's "Forwards" privacy rule
            author = db.get_user(src["from_user_id"]) or {}
            name = " ".join(x for x in (author.get("first_name"), author.get("last_name")) if x)
            rec = (new_id, "user", src["from_user_id"], name, src["date"], None)
        _exec("INSERT OR REPLACE INTO msg_fwd (msg_id, from_kind, from_id, from_name, orig_date, channel_post, "
              "src_msg_id, src_chat_id) VALUES (?,?,?,?,?,?,?,?)",
              (*rec, src["id"], src.get("to_chat_id")))

    # ---------------- pins ----------------

    @on("messages.updatePinnedMessage")
    async def update_pinned(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        e = pin_error(me, kind, target)
        if e:
            return e
        row = db.get_message(o.id)
        if not _row_in_peer(me, kind, target, row) or not can_see(me, row) or row.get("action_type"):
            return err(400, "MESSAGE_ID_INVALID")
        unpin = g(o, "unpin", False)
        oneside = kind == "user" and g(o, "pm_oneside", False)
        owner = me["id"] if oneside else 0
        if unpin:
            changed = _q("DELETE FROM msg_pins WHERE msg_id=? AND owner_id IN (0, ?)" if not oneside else
                         "DELETE FROM msg_pins WHERE msg_id=? AND owner_id=?", (row["id"], me["id"])).rowcount > 0
            db.get_conn().commit()
        else:
            changed = not _is_pinned(row["id"], me["id"])
            _exec("INSERT OR REPLACE INTO msg_pins (msg_id, owner_id, date) VALUES (?,?,?)", (row["id"], owner, _now()))
        if not changed:
            return _empty_updates()
        ups = [_pin_update(kind, target, row["id"], not unpin, me)]
        if not unpin and not oneside:
            svc = _add_service(me["id"], target["id"] if kind == "user" else None,
                               target["id"] if kind == "chat" else None, "pin_message", {}, reply_to=row["id"])
            ups.append(_new_msg_update(me, kind, target, svc))
        env = await _sync(client, me, kind, target, ups, only_me=oneside)
        return TL.from_dict(env)

    def _pin_update(kind, target, ids, pinned: bool, me):
        ids = ids if isinstance(ids, list) else [ids]
        if _is_channel(kind, target):
            return TL.from_dict({"_": "updatePinnedChannelMessages", "pinned": pinned, "channel_id": target["id"],
                                 "messages": ids, "pts": db.bump_chat_pts(target["id"], len(ids)), "pts_count": len(ids)})
        return TL.from_dict({"_": "updatePinnedMessages", "pinned": pinned, "peer": _peer_tl(kind, target),
                             "messages": ids, "pts": 0, "pts_count": len(ids)})

    @on("messages.unpinAllMessages")
    async def unpin_all(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        e = pin_error(me, kind, target)
        if e:
            return e
        ids = _pin_rows(me, kind, target)
        if not ids:
            return {"_": "messages.affectedHistory", "pts": db.get_user_pts(me["id"]), "pts_count": 0, "offset": 0}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            _exec(f"DELETE FROM msg_pins WHERE msg_id IN ({','.join('?' * len(chunk))}) AND owner_id IN (0, ?)",
                  (*chunk, me["id"]))
        upd = _pin_update(kind, target, ids, False, me)
        env = await _sync(client, me, kind, target, [upd])
        pts = env["updates"][0].pts if env["updates"] else 0
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": len(ids), "offset": 0}

    # ---------------- drafts / unread marks ----------------

    async def _push_me(client, me, updates):
        await client.server.push_to_users(
            {me["id"]}, TL.from_dict(_H.build_updates(updates, [], [], _now())), exclude_client=client)

    @on("messages.saveDraft")
    async def save_draft(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        text = g(o, "message", "")
        reply_id = None
        rt = g(o, "reply_to", None)
        if rt is not None and getattr(rt, "_", None) == "inputReplyToMessage":
            reply_id = g(rt, "reply_to_msg_id", 0) or None
        peer = _peer_tl(kind, target)
        if not text and not reply_id:
            _exec("DELETE FROM drafts WHERE user_id=? AND peer_kind=? AND peer_id=?", (me["id"], kind, target["id"]))
            draft = TL.from_dict({"_": "draftMessageEmpty"})
        else:
            ents = _H.with_auto_mention_entities(text, g(o, "entities", None))
            now = _now()
            _exec("INSERT OR REPLACE INTO drafts (user_id, peer_kind, peer_id, text, entities, reply_to, no_webpage, "
                  "invert_media, date) VALUES (?,?,?,?,?,?,?,?,?)",
                  (me["id"], kind, target["id"], text, json.dumps(ents) if ents else None, reply_id,
                   1 if g(o, "no_webpage", False) else 0, 1 if g(o, "invert_media", False) else 0, now))
            draft = _draft_tl(_get_draft(me["id"], kind, target["id"]))
        await _push_me(client, me, [TL.from_dict({"_": "updateDraftMessage", "peer": peer, "draft": draft})])
        return {"_": "boolTrue"}

    @on("messages.clearAllDrafts")
    async def clear_all_drafts(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        ups = []
        for r in _q("SELECT peer_kind, peer_id FROM drafts WHERE user_id=?", (me["id"],)).fetchall():
            if r[0] == "user":
                peer = {"_": "peerUser", "user_id": r[1]}
            else:
                chat = db.get_chat(r[1])
                if chat is None:
                    continue
                peer = _H.peer_dict_for_chat(chat)
            ups.append(TL.from_dict({"_": "updateDraftMessage", "peer": TL.from_dict(peer),
                                     "draft": TL.from_dict({"_": "draftMessageEmpty"})}))
        _exec("DELETE FROM drafts WHERE user_id=?", (me["id"],))
        if ups:
            await _push_me(client, me, ups)
        return {"_": "boolTrue"}

    def _dialog_peer(me, inp):
        if getattr(inp, "_", None) != "inputDialogPeer":
            return None, None
        r = resolve_peer(inp.peer, me)
        return (r[0], r[1]) if r else (None, None)

    @on("messages.markDialogUnread")
    async def mark_dialog_unread(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target = _dialog_peer(me, request.obj.peer)
        if kind is None:
            return err(400, "PEER_ID_INVALID")
        unread = g(request.obj, "unread", False)
        if unread:
            _exec("INSERT OR IGNORE INTO dialog_unread (user_id, peer_kind, peer_id) VALUES (?,?,?)",
                  (me["id"], kind, target["id"]))
        else:
            _exec("DELETE FROM dialog_unread WHERE user_id=? AND peer_kind=? AND peer_id=?",
                  (me["id"], kind, target["id"]))
        await _push_me(client, me, [TL.from_dict({
            "_": "updateDialogUnreadMark", "unread": unread,
            "peer": TL.from_dict({"_": "dialogPeer", "peer": _peer_tl(kind, target)})})])
        return {"_": "boolTrue"}

    @on("messages.getDialogUnreadMarks")
    async def get_dialog_unread_marks(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        out = []
        for r in _q("SELECT peer_kind, peer_id FROM dialog_unread WHERE user_id=?", (me["id"],)).fetchall():
            if r[0] == "user":
                peer = {"_": "peerUser", "user_id": r[1]}
            else:
                chat = db.get_chat(r[1])
                if chat is None:
                    continue
                peer = _H.peer_dict_for_chat(chat)
            out.append(TL.from_dict({"_": "dialogPeer", "peer": TL.from_dict(peer)}))
        return {"_": "vector", "data": out}

    # ---------------- mentions / contents ----------------

    @on("messages.getUnreadMentions")
    async def get_unread_mentions(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        if kind != "chat":
            return _pack(me, [], slice_count=0)
        ids = sorted(_unread_mention_ids(me, target, limit=2000), reverse=True)
        total = len(ids)
        if g(o, "offset_id", 0):
            ids = [i for i in ids if i < o.offset_id]
        if g(o, "max_id", 0):
            ids = [i for i in ids if i < o.max_id]
        if g(o, "min_id", 0):
            ids = [i for i in ids if i > o.min_id]
        ids = ids[: min(g(o, "limit", 100) or 100, 100)]
        return _pack(me, [r for r in (db.get_message(i) for i in ids) if r], slice_count=total)

    @on("messages.readMentions")
    async def read_mentions(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind == "chat":
            for mid in _unread_mention_ids(me, target, limit=2000):
                _exec("INSERT OR IGNORE INTO mention_reads (user_id, msg_id) VALUES (?,?)", (me["id"], mid))
        pts = target.get("pts", 1) if _is_channel(kind, target) else db.get_user_pts(me["id"])
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": 0, "offset": 0}

    @on("messages.readMessageContents")
    async def read_message_contents(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        rows = [r for r in (db.get_message(i) for i in request.obj.id) if r and can_see(me, r)]
        ids = [r["id"] for r in rows]
        if ids:
            chdb.mark_contents_read(me["id"], ids)
            for i in ids:
                _exec("INSERT OR IGNORE INTO mention_reads (user_id, msg_id) VALUES (?,?)", (me["id"], i))
        pts, count = db.get_user_pts(me["id"]), 0
        by_sender: dict[int, list[int]] = {}
        for r in rows:
            if not r.get("to_chat_id") and r["from_user_id"] != me["id"]:
                by_sender.setdefault(r["from_user_id"], []).append(r["id"])
        for sender, mids in by_sender.items():
            upd = TL.from_dict({"_": "updateReadMessagesContents", "messages": mids, "pts": 0, "pts_count": len(mids),
                                "date": _now()})
            env = await _sync(client, me, "user", {"id": sender}, [upd])
            pts, count = env["updates"][0].pts, count + len(mids)
        return {"_": "messages.affectedMessages", "pts": pts, "pts_count": count}

    # ---------------- chat flags ----------------

    @on("messages.toggleNoForwards")
    async def toggle_no_forwards(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind != "chat":
            return err(400, "PEER_ID_INVALID")
        if target["creator_id"] != me["id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        enabled = bool(request.obj.enabled)
        if enabled == noforwards(target["id"]):
            return err(400, "CHAT_NOT_MODIFIED")
        _exec("INSERT OR REPLACE INTO chat_flags (chat_id, noforwards) VALUES (?,?)", (target["id"], 1 if enabled else 0))
        upd = (TL.from_dict({"_": "updateChannel", "channel_id": target["id"]}) if _is_channel(kind, target)
               else TL.from_dict({"_": "updateChat", "chat_id": target["id"]}))
        return TL.from_dict(await _sync(client, me, kind, target, [upd]))

    # ---------------- spam / reports ----------------

    @on("messages.hidePeerSettingsBar")
    async def hide_peer_settings_bar(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        _exec("INSERT OR IGNORE INTO peer_bar_hidden (user_id, peer_kind, peer_id) VALUES (?,?,?)",
              (me["id"], kind, target["id"]))
        return {"_": "boolTrue"}

    @on("messages.reportSpam")
    async def report_spam(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind == "user" and target["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID")
        _exec("INSERT INTO peer_reports (user_id, peer_kind, peer_id, reason, message, date) VALUES (?,?,?,?,?,?)",
              (me["id"], kind, target["id"], "spam", "", _now()))
        _exec("INSERT OR IGNORE INTO peer_bar_hidden (user_id, peer_kind, peer_id) VALUES (?,?,?)",
              (me["id"], kind, target["id"]))
        return {"_": "boolTrue"}

    REPORT_OPTIONS = (("Spam", b"spam"), ("Violence", b"violence"), ("Pornography", b"porn"),
                      ("Child abuse", b"child_abuse"), ("Illegal goods", b"illegal"), ("Other", b"other"))

    @on("messages.report")
    async def report(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        requested = list(o.id or [])
        peer_report = not requested          # empty id = report the chat / channel / user itself
        if peer_report:
            if kind == "user" and target["id"] == me["id"]:
                return err(400, "PEER_ID_INVALID")
            ids = []
        else:
            ids = [i for i in requested if _row_in_peer(me, kind, target, db.get_message(i))]
            if not ids:
                return err(400, "MESSAGE_ID_INVALID")
        option = bytes(g(o, "option", b"") or b"")
        message = g(o, "message", "") or ""
        if not option:
            return TL.from_dict({"_": "reportResultChooseOption",
                                 "title": "Why are you reporting this?" if peer_report else "Why are you reporting this message?",
                                 "options": [TL.from_dict({"_": "messageReportOption", "text": t, "option": b})
                                             for t, b in REPORT_OPTIONS]})
        if option not in {b for _, b in REPORT_OPTIONS}:
            return err(400, "OPTION_INVALID")
        if option == b"other" and not message:
            return TL.from_dict({"_": "reportResultAddComment", "optional": False, "option": option})
        if peer_report:
            _exec("INSERT INTO peer_reports (user_id, peer_kind, peer_id, reason, message, date) VALUES (?,?,?,?,?,?)",
                  (me["id"], kind, target["id"], option.decode(), message[:500], _now()))
            return TL.from_dict({"_": "reportResultReported"})
        _exec("INSERT INTO msg_reports (user_id, peer_kind, peer_id, msg_ids, option, message, date) VALUES (?,?,?,?,?,?,?)",
              (me["id"], kind, target["id"], json.dumps(ids), option.decode(), message[:500], _now()))
        return TL.from_dict({"_": "reportResultReported"})

    # ---------------- read receipts ----------------

    def _read_date(reader_id: int, kind: str, peer_id: int, row: dict):
        r = _q("SELECT MIN(date) FROM read_log WHERE user_id=? AND peer_kind=? AND peer_id=? AND max_id>=?",
               (reader_id, kind, peer_id, row["id"])).fetchone()
        if r and r[0]:
            return r[0]
        if db.get_read_max_id(reader_id, kind, peer_id) >= row["id"]:
            return row["date"]  # read before read_log existed
        return None

    @on("messages.getOutboxReadDate")
    async def get_outbox_read_date(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        row = db.get_message(request.obj.msg_id)
        if kind != "user" or not _row_in_peer(me, kind, target, row) or row["from_user_id"] != me["id"] \
                or target["id"] == me["id"] or row.get("action_type"):
            return err(400, "MESSAGE_ID_INVALID")
        if _now() - row["date"] > READ_DATE_MAX_AGE:
            return err(400, "MESSAGE_TOO_OLD")
        d = _read_date(target["id"], "user", me["id"], row)
        if d is None:
            return err(400, "MESSAGE_NOT_READ_YET")
        return {"_": "outboxReadDate", "date": d}

    @on("messages.getMessageReadParticipants")
    async def get_message_read_participants(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        row = db.get_message(request.obj.msg_id)
        if not _row_in_peer(me, kind, target, row) or row["from_user_id"] != me["id"] or row.get("action_type"):
            return err(400, "MESSAGE_ID_INVALID")
        if _now() - row["date"] > READ_DATE_MAX_AGE:
            return err(400, "MESSAGE_TOO_OLD")
        if kind == "user":
            readers = [(target["id"], "user", me["id"])] if target["id"] != me["id"] else []
        elif target["kind"] == "broadcast":
            return err(400, "CHAT_ID_INVALID")
        else:
            readers = [(p["user_id"], "chat", target["id"]) for p in db.get_chat_participants(target["id"])
                       if p["user_id"] != me["id"]]
            if len(readers) > 50:
                return err(400, "CHAT_TOO_BIG")
        out = []
        for uid, pk, pid in readers:
            d = _read_date(uid, pk, pid, row)
            if d is not None:
                out.append(TL.from_dict({"_": "readParticipantDate", "user_id": uid, "date": d}))
        return {"_": "vector", "data": out}

    # ---------------- calendar / screenshot ----------------

    @on("messages.getSearchResultsCalendar")
    async def get_search_results_calendar(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        crit = helpers.search_criteria(o.filter, "", me)
        if crit is None:
            return {"_": "messages.searchResultsCalendar", "count": 0, "min_date": 0, "min_msg_id": 0,
                    "periods": [], "messages": [], "chats": [], "users": []}
        query, media_kinds = crit
        rows = db.search_messages(me["id"], kind, target["id"], query=query, media_kinds=media_kinds,
                                  offset_id=g(o, "offset_id", 0), max_date=g(o, "offset_date", 0), limit=5000)
        rows = [r for r in rows if not r.get("action_type")]
        total = db.count_search_messages(me["id"], kind, target["id"], query=query, from_id=None, media_kinds=media_kinds)
        days: dict[int, list[dict]] = {}
        for r in rows:
            days.setdefault(r["date"] - r["date"] % DAY, []).append(r)
        periods, firsts = [], []
        for day in sorted(days, reverse=True)[:100]:
            rs = days[day]
            periods.append(TL.from_dict({"_": "searchResultsCalendarPeriod", "date": day,
                                         "min_msg_id": min(r["id"] for r in rs),
                                         "max_msg_id": max(r["id"] for r in rs), "count": len(rs)}))
            firsts.append(max(rs, key=lambda r: r["id"]))
        packed = _pack(me, firsts)
        oldest = min(rows, key=lambda r: r["id"]) if rows else None
        return {"_": "messages.searchResultsCalendar", "inexact": len(rows) >= 5000, "count": total,
                "min_date": oldest["date"] if oldest else 0, "min_msg_id": oldest["id"] if oldest else 0,
                "periods": periods, "messages": packed["messages"], "chats": packed["chats"], "users": packed["users"]}

    @on("messages.sendScreenshotNotification")
    async def send_screenshot_notification(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind != "user" or target["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID")
        if db.is_blocked(target["id"], me["id"]):
            return err(403, "USER_IS_BLOCKED")
        reply_id = None
        rt = g(request.obj, "reply_to", None)
        if rt is not None and getattr(rt, "_", None) == "inputReplyToMessage":
            ref = db.get_message(g(rt, "reply_to_msg_id", 0))
            if _row_in_peer(me, kind, target, ref):
                reply_id = ref["id"]
        svc = _add_service(me["id"], target["id"], None, "screenshot", {}, reply_to=reply_id)
        env = await _sync(client, me, kind, target, [_new_msg_update(me, kind, target, svc)])
        env["updates"].insert(0, TL.from_dict({"_": "updateMessageID", "id": svc["id"], "random_id": request.obj.random_id}))
        return TL.from_dict(env)

    # ---------------- invite links ----------------

    def invite_peer(me, peer):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, e
        if kind != "chat":
            return None, err(400, "PEER_ID_INVALID")
        if not _is_admin(target, me["id"]):
            return None, err(403, "CHAT_ADMIN_REQUIRED")
        return target, None

    def invite_of(chat, link):
        inv = db.get_invite_by_hash(_link_hash(link))
        if inv is None or inv["chat_id"] != chat["id"]:
            return None
        return inv

    def invite_users(me, invs):
        return _H.users_tl_for_ids({me["id"], *(i["creator_id"] for i in invs)}, me)

    @on("messages.getExportedChatInvites")
    async def get_exported_chat_invites(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = invite_peer(me, o.peer)
        if e:
            return e
        admin = _resolve_user(o.admin_id, me)
        if admin is None:
            return err(400, "ADMIN_ID_INVALID")
        revoked = 1 if g(o, "revoked", False) else 0
        rows = [dict(r) for r in _q(
            "SELECT * FROM chat_invites WHERE chat_id=? AND creator_id=? AND revoked=? ORDER BY created_at DESC, hash DESC",
            (chat["id"], admin["id"], revoked)).fetchall()]
        if (not rows and not revoked and admin["id"] == me["id"] and chat["creator_id"] == me["id"]
                and not g(o, "offset_date", 0) and not g(o, "offset_link", "")):
            # Real Telegram always has a primary invite link for the creator;
            # clients (Android's channel-create flow) read invites[0] right
            # after createChannel and crash on an empty list.
            db.get_or_create_permanent_invite(chat["id"], me["id"])
            rows = [dict(r) for r in _q(
                "SELECT * FROM chat_invites WHERE chat_id=? AND creator_id=? AND revoked=? ORDER BY created_at DESC, hash DESC",
                (chat["id"], admin["id"], revoked)).fetchall()]
        total = len(rows)
        od, ol = g(o, "offset_date", 0), _link_hash(g(o, "offset_link", ""))
        if od:
            rows = [r for r in rows if (r["created_at"], r["hash"]) < (od, ol)]
        rows = rows[: min(max(g(o, "limit", 50), 1), 100)]
        return {"_": "messages.exportedChatInvites", "count": total,
                "invites": [_invite_tl(r) for r in rows], "users": invite_users(me, rows)}

    @on("messages.getExportedChatInvite")
    async def get_exported_chat_invite(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chat, e = invite_peer(me, request.obj.peer)
        if e:
            return e
        inv = invite_of(chat, request.obj.link)
        if inv is None:
            return err(400, "INVITE_HASH_INVALID")
        return {"_": "messages.exportedChatInvite", "invite": _invite_tl(inv), "users": invite_users(me, [inv])}

    @on("messages.editExportedChatInvite")
    async def edit_exported_chat_invite(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = invite_peer(me, o.peer)
        if e:
            return e
        inv = invite_of(chat, o.link)
        if inv is None:
            return err(400, "INVITE_HASH_INVALID")
        if g(o, "revoked", False):
            if inv["revoked"]:
                return err(400, "INVITE_REVOKED_MISSING")
            _exec("UPDATE chat_invites SET revoked=1 WHERE hash=?", (inv["hash"],))
            old = db.get_invite_by_hash(inv["hash"])
            if inv.get("permanent", 1):
                new = db.get_or_create_permanent_invite(chat["id"], me["id"])
                return {"_": "messages.exportedChatInviteReplaced", "invite": _invite_tl(old),
                        "new_invite": _invite_tl(new), "users": invite_users(me, [old, new])}
            return {"_": "messages.exportedChatInvite", "invite": _invite_tl(old), "users": invite_users(me, [old])}
        if inv["revoked"]:
            return err(400, "INVITE_REVOKED_MISSING")
        sets, params = [], []
        if getattr(o, "expire_date", None) is not None:
            sets.append("expire_date=?")
            params.append(o.expire_date or None)
        if getattr(o, "usage_limit", None) is not None:
            if o.usage_limit and o.usage_limit < inv["usage"]:
                return err(400, "USAGE_LIMIT_INVALID")
            sets.append("usage_limit=?")
            params.append(o.usage_limit or None)
        if getattr(o, "request_needed", None) is not None:
            sets.append("request_needed=?")
            params.append(1 if o.request_needed else 0)
            if o.request_needed:
                sets.append("usage_limit=NULL")
        if getattr(o, "title", None) is not None:
            sets.append("title=?")
            params.append(o.title or None)
        if sets:
            _exec(f"UPDATE chat_invites SET {', '.join(sets)} WHERE hash=?", (*params, inv["hash"]))
        new = db.get_invite_by_hash(inv["hash"])
        return {"_": "messages.exportedChatInvite", "invite": _invite_tl(new), "users": invite_users(me, [new])}

    @on("messages.deleteExportedChatInvite")
    async def delete_exported_chat_invite(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chat, e = invite_peer(me, request.obj.peer)
        if e:
            return e
        inv = invite_of(chat, request.obj.link)
        if inv is None:
            return err(400, "INVITE_HASH_INVALID")
        if not inv["revoked"]:
            return err(400, "INVITE_REVOKED_MISSING")
        _exec("DELETE FROM chat_invites WHERE hash=?", (inv["hash"],))
        return {"_": "boolTrue"}

    @on("messages.deleteRevokedExportedChatInvites")
    async def delete_revoked_invites(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chat, e = invite_peer(me, request.obj.peer)
        if e:
            return e
        admin = _resolve_user(request.obj.admin_id, me)
        if admin is None:
            return err(400, "ADMIN_ID_INVALID")
        _exec("DELETE FROM chat_invites WHERE chat_id=? AND creator_id=? AND revoked=1", (chat["id"], admin["id"]))
        return {"_": "boolTrue"}

    @on("messages.getAdminsWithInvites")
    async def get_admins_with_invites(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chat, e = invite_peer(me, request.obj.peer)
        if e:
            return e
        if chat["creator_id"] != me["id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        rows = _q("SELECT creator_id, SUM(revoked=0), SUM(revoked=1) FROM chat_invites WHERE chat_id=? GROUP BY creator_id",
                  (chat["id"],)).fetchall()
        admins = [TL.from_dict({"_": "chatAdminWithInvites", "admin_id": r[0], "invites_count": r[1] or 0,
                                "revoked_invites_count": r[2] or 0}) for r in rows]
        return {"_": "messages.chatAdminsWithInvites", "admins": admins,
                "users": _H.users_tl_for_ids({me["id"], *(r[0] for r in rows)}, me)}
