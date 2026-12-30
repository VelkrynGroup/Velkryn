"""Storage for the channels.* methods that go beyond plain membership.

Everything here hangs off the existing `chats` row (a channel / supergroup is
just a `chats` row with kind='megagroup' | 'broadcast', see db.py) - this
module only adds what was missing:

  chats (+columns)       join_to_send / join_request / antispam /
                         participants_hidden / autotranslation /
                         restricted_sponsored / boosts_unrestrict /
                         paid_messages_stars / broadcast_messages_allowed /
                         main_tab / linked_chat_id / geo_* / color_* /
                         profile_color_* / emoji_status_*
  chat_usernames         every username of a channel when it owns more than
                         the one editable @username (collectible ones;
                         toggleUsername / reorderUsernames /
                         deactivateAllUsernames)
  channel_admin_log      the "Recent actions" log (channels.getAdminLog)
  channel_user_settings  per-viewer settings (view forum as messages)
  channel_reports        channels.reportSpam / reportAntiSpamFalsePositive
  chat_join_requests     pending requests when join_request is on
  channel_left           channels a user has left (channels.getLeftChannels)
  read_contents          "voice/round message was played" (readMessageContents)
  search_posts_log       free-search quota of channels.searchPosts

All tables / columns are created idempotently by `init_tables`, which
db.init_db calls on every start, so existing databases upgrade themselves.
"""
from __future__ import annotations

import json
import re
import time
from typing import Optional

import velkryn.db as db

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

MAX_ACTIVE_USERNAMES = 10          # per channel, editable one included
SEARCH_POSTS_FREE_DAILY = 10       # distinct free queries per rolling 24 h
SEARCH_POSTS_STARS = 10            # price of one more query once those are used
INACTIVE_AFTER = 30 * 24 * 3600    # channels.getInactiveChannels threshold
ADMIN_LOG_LIMIT = 100
BOOSTS_UNRESTRICT_MAX = 8
PAID_MESSAGES_MAX_STARS = 10000

PROFILE_TABS = ("posts", "gifts", "media", "files", "music", "voice", "links", "gifs")

# admin-log categories (what channelAdminLogEventsFilter flags select)
LOG_CATEGORIES = (
    "join", "leave", "invite", "ban", "unban", "kick", "unkick", "promote",
    "demote", "info", "settings", "pinned", "edit", "delete", "group_call",
    "invites", "send", "forums", "sub_extend", "edit_rank",
)


def _now() -> int:
    return int(time.time())


def _like(text: str) -> str:
    """LIKE pattern for a substring match (db._like_escape already adds the
    surrounding % wildcards and escapes %, _ and backslash)."""
    return db._like_escape(text)


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "chats",
        {
            "join_to_send": "INTEGER NOT NULL DEFAULT 0",
            "join_request": "INTEGER NOT NULL DEFAULT 0",
            "guard_bot_id": "INTEGER NOT NULL DEFAULT 0",
            "guard_invites": "INTEGER NOT NULL DEFAULT 0",
            "antispam": "INTEGER NOT NULL DEFAULT 0",
            "participants_hidden": "INTEGER NOT NULL DEFAULT 0",
            "autotranslation": "INTEGER NOT NULL DEFAULT 0",
            "restricted_sponsored": "INTEGER NOT NULL DEFAULT 0",
            "boosts_unrestrict": "INTEGER NOT NULL DEFAULT 0",
            "paid_messages_stars": "INTEGER NOT NULL DEFAULT 0",
            "broadcast_messages_allowed": "INTEGER NOT NULL DEFAULT 0",
            "main_tab": "TEXT",
            "linked_chat_id": "INTEGER",
            "geo_lat": "REAL",
            "geo_long": "REAL",
            "geo_address": "TEXT",
            "color_id": "INTEGER",
            "color_emoji_id": "INTEGER",
            "profile_color_id": "INTEGER",
            "profile_color_emoji_id": "INTEGER",
            "emoji_status_id": "INTEGER",
            "emoji_status_until": "INTEGER",
            "emoji_status_collectible": "INTEGER",
        },
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chat_usernames (
            chat_id   INTEGER NOT NULL REFERENCES chats(id),
            username  TEXT NOT NULL COLLATE NOCASE,
            active    INTEGER NOT NULL DEFAULT 1,
            editable  INTEGER NOT NULL DEFAULT 0,
            position  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, username)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_usernames_name
            ON chat_usernames(username COLLATE NOCASE);

        CREATE TABLE IF NOT EXISTS channel_admin_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id   INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            date      INTEGER NOT NULL,
            category  TEXT NOT NULL,
            action    TEXT NOT NULL,
            data      TEXT NOT NULL DEFAULT '{}',
            search    TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_channel_admin_log_chat
            ON channel_admin_log(chat_id, id);

        CREATE TABLE IF NOT EXISTS channel_user_settings (
            chat_id                 INTEGER NOT NULL,
            user_id                 INTEGER NOT NULL,
            view_forum_as_messages  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chat_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS channel_reports (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id         INTEGER NOT NULL,
            reporter_id     INTEGER NOT NULL,
            kind            TEXT NOT NULL,
            participant_id  INTEGER,
            message_id      INTEGER,
            date            INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS join_guard_queries (
            query_id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            bot_id INTEGER NOT NULL, date INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS chat_join_requests (
            chat_id  INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,
            date     INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );

        -- who came in through which invite link (joined=1) or asked to (joined=0, a pending request)
        CREATE TABLE IF NOT EXISTS chat_invite_importers (
            chat_id     INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            link_hash   TEXT NOT NULL,
            date        INTEGER NOT NULL,
            joined      INTEGER NOT NULL DEFAULT 1,
            approved_by INTEGER,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_invite_importers_link ON chat_invite_importers(chat_id, link_hash, date);

        CREATE TABLE IF NOT EXISTS channel_left (
            user_id  INTEGER NOT NULL,
            chat_id  INTEGER NOT NULL,
            date     INTEGER NOT NULL,
            PRIMARY KEY (user_id, chat_id)
        );

        CREATE TABLE IF NOT EXISTS read_contents (
            user_id     INTEGER NOT NULL,
            message_id  INTEGER NOT NULL,
            PRIMARY KEY (user_id, message_id)
        );

        CREATE TABLE IF NOT EXISTS search_posts_log (
            user_id  INTEGER NOT NULL,
            query    TEXT NOT NULL,
            date     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_search_posts_log_user
            ON search_posts_log(user_id, date);
        """
    )
    # layer 225: tag changes have their own filter flag (edit_rank); older rows were filed under "info"
    conn.execute("UPDATE channel_admin_log SET category = 'edit_rank' WHERE action = 'ParticipantEditRank' AND category != 'edit_rank'")
    conn.commit()


def purge_chat(chat_id: int) -> None:
    """Forget everything stored about a deleted channel (db.delete_chat)."""
    conn = db.get_conn()
    conn.execute("UPDATE chats SET linked_chat_id = NULL WHERE linked_chat_id = ?", (chat_id,))
    for table in ("chat_usernames", "channel_admin_log", "channel_user_settings",
                  "channel_reports", "chat_join_requests", "channel_left", "chat_invite_importers"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))
    conn.commit()


# --------------------------------------------------------------------------
# permissions
# --------------------------------------------------------------------------

def admin_rights_of(chat: dict, user_id: int) -> Optional[dict]:
    """The ChatAdminRights flags `user_id` effectively holds in `chat`, or
    None if they are not an admin. The creator holds every right; an admin
    row without a stored matrix (promoted before this project modelled one)
    is treated as holding every right too, same as the display fallback in
    __main__.admin_rights_tl."""
    if chat["creator_id"] == user_id:
        return {f: True for f in db.ADMIN_RIGHT_FIELDS}
    conn = db.get_conn()
    row = conn.execute(
        "SELECT is_admin, admin_rights FROM chat_participants WHERE chat_id = ? AND user_id = ?",
        (chat["id"], user_id),
    ).fetchone()
    if row is None or not row["is_admin"]:
        return None
    if not row["admin_rights"]:
        return {f: True for f in db.ADMIN_RIGHT_FIELDS}
    stored = json.loads(row["admin_rights"])
    return {f: bool(stored.get(f, False)) for f in db.ADMIN_RIGHT_FIELDS}


def can(chat: dict, user_id: int, right: Optional[str] = None) -> bool:
    """Is `user_id` the creator / an admin of `chat` (holding `right`, if given)?"""
    rights = admin_rights_of(chat, user_id)
    if rights is None:
        return False
    return True if right is None else bool(rights.get(right))


def user_ban(chat_id: int, user_id: int) -> Optional[dict]:
    return db.get_chat_ban(chat_id, user_id)


def is_kicked(chat_id: int, user_id: int) -> bool:
    """Fully banned from the channel (ChatBannedRights.view_messages, and the
    ban has not run out)."""
    ban = db.get_chat_ban(chat_id, user_id)
    if ban is None or not ban["rights"].get("view_messages"):
        return False
    until = ban.get("until_date") or 0
    return until == 0 or until > _now()


# --------------------------------------------------------------------------
# simple per-channel settings
# --------------------------------------------------------------------------

def set_flags(chat_id: int, **fields) -> dict:
    """Generic setter for the toggle/value columns above (bumps `version`)."""
    return db.set_chat_flags(chat_id, **fields)


def set_color(chat_id: int, for_profile: bool, color_id: Optional[int], emoji_id: Optional[int]) -> dict:
    prefix = "profile_color" if for_profile else "color"
    return db.set_chat_flags(chat_id, **{f"{prefix}_id": color_id, f"{prefix}_emoji_id": emoji_id})


def get_color(chat: dict, for_profile: bool) -> Optional[dict]:
    prefix = "profile_color" if for_profile else "color"
    cid, eid = chat.get(f"{prefix}_id"), chat.get(f"{prefix}_emoji_id")
    if cid is None and eid is None:
        return None
    return {"color": cid, "emoji": eid}


def set_emoji_status(chat_id: int, document_id: Optional[int], until: Optional[int],
                     collectible_id: Optional[int] = None) -> dict:
    return db.set_chat_flags(chat_id, emoji_status_id=document_id, emoji_status_until=until,
                             emoji_status_collectible=collectible_id)


def get_emoji_status(chat: dict) -> Optional[dict]:
    """Plain custom-emoji status, or a worn unique gift ("Wear"): {"collectible_id", "owner"} (owner = -channel_id)."""
    if chat.get("emoji_status_collectible"):
        return {"collectible_id": chat["emoji_status_collectible"], "owner": -chat["id"],
                "until": chat.get("emoji_status_until")}
    if not chat.get("emoji_status_id"):
        return None
    return {"document_id": chat["emoji_status_id"], "until": chat.get("emoji_status_until")}


def set_location(chat_id: int, lat: Optional[float], lon: Optional[float], address: Optional[str]) -> dict:
    return db.set_chat_flags(chat_id, geo_lat=lat, geo_long=lon, geo_address=address)


def get_location(chat: dict) -> Optional[dict]:
    if chat.get("geo_lat") is None or chat.get("geo_long") is None:
        return None
    return {"lat": chat["geo_lat"], "long": chat["geo_long"], "address": chat.get("geo_address") or ""}


def get_view_forum_as_messages(chat_id: int, user_id: int) -> bool:
    row = db.get_conn().execute(
        "SELECT view_forum_as_messages FROM channel_user_settings WHERE chat_id = ? AND user_id = ?",
        (chat_id, user_id),
    ).fetchone()
    return bool(row["view_forum_as_messages"]) if row else False


def set_view_forum_as_messages(chat_id: int, user_id: int, enabled: bool) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO channel_user_settings (chat_id, user_id, view_forum_as_messages) VALUES (?, ?, ?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET view_forum_as_messages = excluded.view_forum_as_messages",
        (chat_id, user_id, 1 if enabled else 0),
    )
    conn.commit()


def get_available_min_id(chat_id: int, user_id: int) -> int:
    """Highest message id this viewer has cleared (channels.deleteHistory
    without for_everyone) - the `available_min_id` of channelFull."""
    row = db.get_conn().execute(
        "SELECT cleared_up_to FROM dialog_state WHERE user_id = ? AND peer_kind = 'chat' AND peer_id = ?",
        (user_id, chat_id),
    ).fetchone()
    return int(row["cleared_up_to"]) if row else 0


# --------------------------------------------------------------------------
# usernames
# --------------------------------------------------------------------------

def get_usernames(chat_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT username, active, editable, position FROM chat_usernames "
        "WHERE chat_id = ? ORDER BY position ASC, rowid ASC",
        (chat_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def active_usernames(chat: dict) -> list[str]:
    """Every active username of the channel, primary first (what the
    ChangeUsernames admin-log event records)."""
    rows = [r["username"] for r in get_usernames(chat["id"]) if r["active"]]
    if rows:
        return rows
    return [chat["username"]] if chat.get("username") else []


def username_in_use(username: str, exclude_chat_id: Optional[int] = None) -> bool:
    """Is `username` held by some channel's extra-username table (active or
    not - a deactivated collectible stays reserved for its channel)?"""
    row = db.get_conn().execute(
        "SELECT chat_id FROM chat_usernames WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    return row is not None and row["chat_id"] != exclude_chat_id


def _sync_primary(chat_id: int) -> dict:
    """Keep chats.username (what clients resolve) equal to the first active
    username of the channel's username list."""
    conn = db.get_conn()
    rows = get_usernames(chat_id)
    if rows:
        primary = next((r["username"] for r in rows if r["active"]), None)
        conn.execute(
            "UPDATE chats SET username = ?, version = version + 1 WHERE id = ?", (primary, chat_id)
        )
        conn.commit()
    return db.get_chat(chat_id)


def on_editable_username_changed(chat_id: int, username: Optional[str]) -> None:
    """channels.updateUsername wrote chats.username; if the channel also owns
    collectible usernames, mirror that into the username list."""
    conn = db.get_conn()
    rows = get_usernames(chat_id)
    if not rows:
        return
    conn.execute("DELETE FROM chat_usernames WHERE chat_id = ? AND editable = 1", (chat_id,))
    if username:
        first = min((r["position"] for r in rows), default=0)
        conn.execute(
            "INSERT OR REPLACE INTO chat_usernames (chat_id, username, active, editable, position) "
            "VALUES (?, ?, 1, 1, ?)",
            (chat_id, username, first - 1),
        )
    conn.commit()
    _sync_primary(chat_id)


def add_collectible_username(chat_id: int, username: str, active: bool = True) -> dict:
    """Give a channel an extra (collectible) username - the Fragment purchase
    of the real service, exposed here through tools/channels_admin.py."""
    conn = db.get_conn()
    chat = db.get_chat(chat_id)
    if chat is None or chat["kind"] not in ("megagroup", "broadcast"):
        raise ValueError("no such channel")
    if db.username_taken(username) or db.chat_username_taken(username, exclude_chat_id=chat_id):
        raise ValueError("username is taken")
    rows = get_usernames(chat_id)
    if not rows and chat.get("username"):
        # first collectible: materialise the editable username as a row too
        conn.execute(
            "INSERT OR IGNORE INTO chat_usernames (chat_id, username, active, editable, position) "
            "VALUES (?, ?, 1, 1, 0)",
            (chat_id, chat["username"]),
        )
        rows = get_usernames(chat_id)
    pos = max((r["position"] for r in rows), default=-1) + 1
    conn.execute(
        "INSERT INTO chat_usernames (chat_id, username, active, editable, position) VALUES (?, ?, ?, 0, ?)",
        (chat_id, username, 1 if active else 0, pos),
    )
    conn.commit()
    return _sync_primary(chat_id)


def remove_collectible_username(chat_id: int, username: str) -> dict:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM chat_usernames WHERE chat_id = ? AND username = ? COLLATE NOCASE AND editable = 0",
        (chat_id, username),
    )
    conn.commit()
    if not any(not r["editable"] for r in get_usernames(chat_id)):
        # no collectibles left: back to the plain single-username model
        was_editable = any(r["editable"] for r in get_usernames(chat_id))
        conn.execute("DELETE FROM chat_usernames WHERE chat_id = ?", (chat_id,))
        chat = db.get_chat(chat_id)
        if not was_editable and (chat.get("username") or "").lower() == username.lower():
            # the removed name was the channel's only (collectible) public name
            conn.execute("UPDATE chats SET username = NULL WHERE id = ?", (chat_id,))
        conn.commit()
        return db.get_chat(chat_id)
    return _sync_primary(chat_id)


def toggle_username(chat_id: int, username: str, active: bool) -> dict:
    conn = db.get_conn()
    conn.execute(
        "UPDATE chat_usernames SET active = ? WHERE chat_id = ? AND username = ? COLLATE NOCASE",
        (1 if active else 0, chat_id, username),
    )
    conn.commit()
    return _sync_primary(chat_id)


def reorder_usernames(chat_id: int, order: list[str]) -> dict:
    """Listed usernames first, in the given order; the rest keep their
    relative order after them."""
    conn = db.get_conn()
    rows = get_usernames(chat_id)
    lowered = [o.lower() for o in order]
    listed = [r for o in lowered for r in rows if r["username"].lower() == o]
    rest = [r for r in rows if r["username"].lower() not in lowered]
    for pos, r in enumerate(listed + rest):
        conn.execute(
            "UPDATE chat_usernames SET position = ? WHERE chat_id = ? AND username = ? COLLATE NOCASE",
            (pos, chat_id, r["username"]),
        )
    conn.commit()
    return _sync_primary(chat_id)


def deactivate_collectible_usernames(chat_id: int) -> dict:
    conn = db.get_conn()
    conn.execute("UPDATE chat_usernames SET active = 0 WHERE chat_id = ? AND editable = 0", (chat_id,))
    conn.commit()
    return _sync_primary(chat_id)


# --------------------------------------------------------------------------
# discussion group link
# --------------------------------------------------------------------------

def set_linked_chat(broadcast_id: int, group_id: Optional[int]) -> list[dict]:
    """Link `broadcast_id` to the discussion `group_id` (None = unlink),
    breaking whatever either side was linked to before. Returns every chat row
    whose link changed (old partners included) so the caller can announce it."""
    conn = db.get_conn()
    touched = {broadcast_id}
    old_group = db.get_chat(broadcast_id)["linked_chat_id"]
    if old_group:
        touched.add(old_group)
        conn.execute("UPDATE chats SET linked_chat_id = NULL WHERE id = ?", (old_group,))
    if group_id:
        old_broadcast = db.get_chat(group_id)["linked_chat_id"]
        if old_broadcast:
            touched.add(old_broadcast)
            conn.execute("UPDATE chats SET linked_chat_id = NULL WHERE id = ?", (old_broadcast,))
        touched.add(group_id)
    conn.execute("UPDATE chats SET linked_chat_id = ? WHERE id = ?", (group_id, broadcast_id))
    if group_id:
        conn.execute("UPDATE chats SET linked_chat_id = ? WHERE id = ?", (broadcast_id, group_id))
    for cid in touched:
        conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (cid,))
    conn.commit()
    return [c for c in (db.get_chat(cid) for cid in touched) if c is not None]


def groups_for_discussion(user_id: int) -> list[dict]:
    """Supergroups the user may link to a channel: not linked yet, and the
    user owns them or is an admin with change_info."""
    rows = db.get_conn().execute(
        "SELECT c.id FROM chats c JOIN chat_participants cp ON cp.chat_id = c.id AND cp.user_id = ? "
        "WHERE c.kind = 'megagroup' AND c.linked_chat_id IS NULL AND c.gigagroup = 0 "
        "ORDER BY c.date DESC, c.id DESC",
        (user_id,),
    ).fetchall()
    out = []
    for r in rows:
        chat = db.get_chat(r["id"])
        if can(chat, user_id, "change_info"):
            out.append(chat)
    return out


# --------------------------------------------------------------------------
# ownership
# --------------------------------------------------------------------------

def future_creator(chat_id: int) -> Optional[dict]:
    """Who becomes the owner if the creator leaves: the longest-serving admin,
    otherwise the longest-serving member. None if nobody else is in."""
    chat = db.get_chat(chat_id)
    rows = db.get_conn().execute(
        "SELECT user_id FROM chat_participants WHERE chat_id = ? AND user_id != ? "
        "ORDER BY is_admin DESC, date ASC, user_id ASC",
        (chat_id, chat["creator_id"]),
    ).fetchall()
    for r in rows:
        u = db.get_user(r["user_id"])
        if u is not None:
            return u
    return None


def transfer_ownership(chat_id: int, new_owner_id: int) -> dict:
    """Make `new_owner_id` (a member) the creator. The previous owner stays
    in as an admin holding every right."""
    conn = db.get_conn()
    chat = db.get_chat(chat_id)
    old_id = chat["creator_id"]
    full = json.dumps({f: True for f in db.ADMIN_RIGHT_FIELDS})
    conn.execute("UPDATE chats SET creator_id = ?, version = version + 1 WHERE id = ?", (new_owner_id, chat_id))
    conn.execute(
        "UPDATE chat_participants SET is_creator = 1, is_admin = 1, admin_rights = ? "
        "WHERE chat_id = ? AND user_id = ?",
        (full, chat_id, new_owner_id),
    )
    if old_id != new_owner_id:
        conn.execute(
            "UPDATE chat_participants SET is_creator = 0, is_admin = 1, admin_rights = ? "
            "WHERE chat_id = ? AND user_id = ?",
            (full, chat_id, old_id),
        )
    conn.commit()
    return db.get_chat(chat_id)


# --------------------------------------------------------------------------
# messages
# --------------------------------------------------------------------------

def get_channel_messages(chat_id: int, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    ph = ",".join("?" for _ in ids)
    rows = db.get_conn().execute(
        f"SELECT * FROM messages WHERE to_chat_id = ? AND id IN ({ph})", (chat_id, *ids)
    ).fetchall()
    return {r["id"]: dict(r) for r in rows}


def delete_chat_messages(chat_id: int, user_id: Optional[int] = None, max_id: int = 0) -> list[dict]:
    """Remove (and return) messages of a channel: all of them, or only those of
    one author, optionally up to `max_id`."""
    conn = db.get_conn()
    sql, params = "SELECT * FROM messages WHERE to_chat_id = ?", [chat_id]
    if user_id is not None:
        sql += " AND from_user_id = ?"
        params.append(user_id)
    if max_id:
        sql += " AND id <= ?"
        params.append(max_id)
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY id", params).fetchall()]
    if rows:
        ids = [r["id"] for r in rows]
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            conn.execute(f"DELETE FROM messages WHERE id IN ({','.join('?' for _ in chunk)})", chunk)
        conn.commit()
    return rows


def mark_contents_read(user_id: int, message_ids: list[int]) -> None:
    conn = db.get_conn()
    conn.executemany(
        "INSERT OR IGNORE INTO read_contents (user_id, message_id) VALUES (?, ?)",
        [(user_id, m) for m in message_ids],
    )
    conn.commit()


def is_content_read(user_id: int, message_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM read_contents WHERE user_id = ? AND message_id = ?", (user_id, message_id)
    ).fetchone() is not None


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------

def add_report(chat_id: int, reporter_id: int, kind: str,
               participant_id: Optional[int] = None, message_ids: Optional[list[int]] = None) -> None:
    conn = db.get_conn()
    now = _now()
    for mid in (message_ids or [None]):
        conn.execute(
            "INSERT INTO channel_reports (chat_id, reporter_id, kind, participant_id, message_id, date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, reporter_id, kind, participant_id, mid, now),
        )
    conn.commit()


# --------------------------------------------------------------------------
# join requests
# --------------------------------------------------------------------------

def add_join_request(chat_id: int, user_id: int) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT OR IGNORE INTO chat_join_requests (chat_id, user_id, date) VALUES (?, ?, ?)",
        (chat_id, user_id, _now()),
    )
    conn.commit()
    return cur.rowcount > 0


def get_join_requests(chat_id: int, offset_date: int = 0, offset_user: int = 0,
                      limit: int = 100, q: str = "") -> list[dict]:
    """Pending requests, newest first, paged by (date, user_id)."""
    sql = ("SELECT r.* FROM chat_join_requests r JOIN users u ON u.id = r.user_id "
           "WHERE r.chat_id = ?")
    params: list = [chat_id]
    if offset_date:
        sql += " AND (r.date < ? OR (r.date = ? AND r.user_id < ?))"
        params += [offset_date, offset_date, offset_user]
    if q:
        sql += (" AND (LOWER(u.first_name || ' ' || u.last_name) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\')")
        pat = _like(q.lower())
        params += [pat, pat]
    sql += " ORDER BY r.date DESC, r.user_id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in db.get_conn().execute(sql, params).fetchall()]


def count_join_requests(chat_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM chat_join_requests WHERE chat_id = ?", (chat_id,)
    ).fetchone()["c"]


def has_join_request(chat_id: int, user_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM chat_join_requests WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    ).fetchone() is not None


def remove_join_request(chat_id: int, user_id: int) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "DELETE FROM chat_join_requests WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    )
    conn.commit()
    return cur.rowcount > 0


def record_importer(chat_id: int, user_id: int, link_hash: str, joined: bool = True,
                    approved_by: Optional[int] = None) -> None:
    """Remember that `user_id` came (joined=True) or asked to come (joined=False) through the invite link."""
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO chat_invite_importers (chat_id, user_id, link_hash, date, joined, approved_by) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, user_id) DO UPDATE SET link_hash = excluded.link_hash, "
        "date = excluded.date, joined = excluded.joined, approved_by = excluded.approved_by",
        (chat_id, user_id, link_hash, _now(), int(joined), approved_by),
    )
    conn.commit()


def mark_importer_joined(chat_id: int, user_id: int, approved_by: int) -> None:
    """A pending request through a link was approved: the user is a member now."""
    conn = db.get_conn()
    conn.execute("UPDATE chat_invite_importers SET joined = 1, approved_by = ?, date = ? "
                 "WHERE chat_id = ? AND user_id = ? AND joined = 0", (approved_by, _now(), chat_id, user_id))
    conn.commit()


def forget_importer(chat_id: int, user_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM chat_invite_importers WHERE chat_id = ? AND user_id = ? AND joined = 0", (chat_id, user_id))
    conn.commit()


def get_importers(chat_id: int, link_hash: str = "", offset_date: int = 0, offset_user: int = 0,
                  limit: int = 50, q: str = "") -> list[dict]:
    """Members who joined through an invite link (optionally one link), newest first, paged by (date, user_id)."""
    sql = ("SELECT i.* FROM chat_invite_importers i JOIN users u ON u.id = i.user_id "
           "WHERE i.chat_id = ? AND i.joined = 1")
    params: list = [chat_id]
    if link_hash:
        sql += " AND i.link_hash = ?"
        params.append(link_hash)
    if offset_date:
        sql += " AND (i.date < ? OR (i.date = ? AND i.user_id < ?))"
        params += [offset_date, offset_date, offset_user]
    if q:
        sql += (" AND (LOWER(u.first_name || ' ' || u.last_name) LIKE ? ESCAPE '\\' "
                "OR LOWER(COALESCE(u.username, '')) LIKE ? ESCAPE '\\')")
        pat = _like(q.lower())
        params += [pat, pat]
    sql += " ORDER BY i.date DESC, i.user_id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in db.get_conn().execute(sql, params).fetchall()]


def count_importers(chat_id: int, link_hash: str = "") -> int:
    sql = "SELECT COUNT(*) AS c FROM chat_invite_importers WHERE chat_id = ? AND joined = 1"
    params: list = [chat_id]
    if link_hash:
        sql += " AND link_hash = ?"
        params.append(link_hash)
    return db.get_conn().execute(sql, params).fetchone()["c"]


def pending_link_users(chat_id: int, link_hash: str) -> set[int]:
    return {r["user_id"] for r in db.get_conn().execute(
        "SELECT user_id FROM chat_invite_importers WHERE chat_id = ? AND link_hash = ? AND joined = 0",
        (chat_id, link_hash)).fetchall()}


def clear_join_requests(chat_id: int) -> list[int]:
    conn = db.get_conn()
    ids = [r["user_id"] for r in conn.execute(
        "SELECT user_id FROM chat_join_requests WHERE chat_id = ? ORDER BY date", (chat_id,)).fetchall()]
    conn.execute("DELETE FROM chat_join_requests WHERE chat_id = ?", (chat_id,))
    conn.commit()
    return ids


# --------------------------------------------------------------------------
# left channels / inactive channels / recommendations
# --------------------------------------------------------------------------

def record_left(user_id: int, chat_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO channel_left (user_id, chat_id, date) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, chat_id) DO UPDATE SET date = excluded.date",
        (user_id, chat_id, _now()),
    )
    conn.commit()


def clear_left(user_id: int, chat_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM channel_left WHERE user_id = ? AND chat_id = ?", (user_id, chat_id))
    conn.commit()


def get_left_channels(user_id: int) -> list[dict]:
    """Channels the user left (and is not back in), most recently left first."""
    rows = db.get_conn().execute(
        "SELECT l.chat_id FROM channel_left l JOIN chats c ON c.id = l.chat_id "
        "WHERE l.user_id = ? AND c.kind IN ('megagroup', 'broadcast') "
        "AND NOT EXISTS (SELECT 1 FROM chat_participants p WHERE p.chat_id = l.chat_id AND p.user_id = l.user_id) "
        "ORDER BY l.date DESC, l.chat_id DESC",
        (user_id,),
    ).fetchall()
    return db.get_chats_by_ids([r["chat_id"] for r in rows])


def get_inactive_channels(user_id: int, now: Optional[int] = None) -> list[tuple[dict, int]]:
    """(channel, last activity date) for channels the user is in but does not
    own, with no message for INACTIVE_AFTER seconds - least active first."""
    now = _now() if now is None else now
    rows = db.get_conn().execute(
        "SELECT c.id AS id, COALESCE((SELECT MAX(m.date) FROM messages m WHERE m.to_chat_id = c.id), c.date) AS last "
        "FROM chats c JOIN chat_participants cp ON cp.chat_id = c.id AND cp.user_id = ? "
        "WHERE c.kind IN ('megagroup', 'broadcast') AND c.creator_id != ? "
        "ORDER BY last ASC, c.id ASC",
        (user_id, user_id),
    ).fetchall()
    out = []
    for r in rows:
        if r["last"] <= now - INACTIVE_AFTER:
            chat = db.get_chat(r["id"])
            if chat is not None:
                out.append((chat, int(r["last"])))
    return out


def recommend_channels(user_id: int, base_chat_id: Optional[int] = None, limit: int = 10) -> list[dict]:
    """Public broadcast channels the user is not in. With a base channel they
    are ranked by how many of its members they share, then by size."""
    conn = db.get_conn()
    params: list = []
    shared_sql = "0"
    if base_chat_id is not None:
        shared_sql = ("(SELECT COUNT(*) FROM chat_participants a JOIN chat_participants b "
                      "ON b.user_id = a.user_id AND b.chat_id = ? WHERE a.chat_id = c.id)")
        params.append(base_chat_id)
    params += [user_id]
    sql = (
        f"SELECT c.id, {shared_sql} AS shared, "
        "(SELECT COUNT(*) FROM chat_participants p WHERE p.chat_id = c.id) AS size "
        "FROM chats c WHERE c.kind = 'broadcast' AND c.username IS NOT NULL "
        "AND c.id NOT IN (SELECT chat_id FROM chat_participants WHERE user_id = ?) "
    )
    if base_chat_id is not None:
        sql += "AND c.id != ? "
        params.append(base_chat_id)
    sql += "ORDER BY shared DESC, size DESC, c.id ASC"
    out = []
    for r in conn.execute(sql, params).fetchall():
        if is_kicked(r["id"], user_id):
            continue
        out.append(db.get_chat(r["id"]))
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------------
# channels.searchPosts
# --------------------------------------------------------------------------

def _norm_query(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").strip().lower())


def search_query_key(query: Optional[str], hashtag: Optional[str]) -> str:
    if hashtag:
        return "#" + hashtag.lstrip("#").lower()
    return _norm_query(query or "")


def search_posts_flood(user_id: int, key: str) -> dict:
    now = _now()
    rows = db.get_conn().execute(
        "SELECT query, MIN(date) AS first FROM search_posts_log WHERE user_id = ? AND date > ? GROUP BY query",
        (user_id, now - 86400),
    ).fetchall()
    seen = {r["query"]: r["first"] for r in rows}
    remains = max(0, SEARCH_POSTS_FREE_DAILY - len(seen))
    return {
        "total_daily": SEARCH_POSTS_FREE_DAILY,
        "remains": remains,
        "query_is_free": bool(key) and key in seen,
        "wait_till": (min(seen.values()) + 86400) if (remains == 0 and seen) else None,
        "stars_amount": SEARCH_POSTS_STARS,
    }


def log_search(user_id: int, key: str) -> None:
    if not key:
        return
    conn = db.get_conn()
    conn.execute("INSERT INTO search_posts_log (user_id, query, date) VALUES (?, ?, ?)", (user_id, key, _now()))
    conn.execute("DELETE FROM search_posts_log WHERE date < ?", (_now() - 2 * 86400,))
    conn.commit()


def search_public_posts(query: Optional[str], hashtag: Optional[str], offset_id: int,
                        limit: int) -> tuple[list[dict], int]:
    """Posts of public broadcast channels matching `query` (substring) and/or
    `hashtag` (whole hashtag), newest first, ids below `offset_id`. Also the
    total number of matches ignoring the offset."""
    conn = db.get_conn()
    base = ("FROM messages m JOIN chats c ON c.id = m.to_chat_id "
            "WHERE c.kind = 'broadcast' AND c.username IS NOT NULL AND m.action_type IS NULL "
            "AND m.text != ''")
    params: list = []
    tag_re = None
    if hashtag:
        tag = hashtag.lstrip("#")
        base += " AND m.text LIKE ? ESCAPE '\\'"
        params.append(_like("#" + tag))
        tag_re = re.compile(r"(?<![\w#])#" + re.escape(tag) + r"(?!\w)", re.IGNORECASE)
    if query:
        base += " AND m.text LIKE ? ESCAPE '\\'"
        params.append(_like(query.strip()))

    def keep(row) -> bool:
        return tag_re is None or tag_re.search(row["text"]) is not None

    if tag_re is None:
        total = conn.execute(f"SELECT COUNT(*) AS c {base}", params).fetchone()["c"]
    else:
        total = sum(1 for r in conn.execute(f"SELECT m.text AS text {base}", params).fetchall() if keep(r))

    sql = f"SELECT m.* {base}"
    p = list(params)
    if offset_id:
        sql += " AND m.id < ?"
        p.append(offset_id)
    sql += " ORDER BY m.id DESC"
    rows: list[dict] = []
    for r in conn.execute(sql, p):
        if keep(r):
            rows.append(dict(r))
            if len(rows) >= limit:
                break
    return rows, total


# --------------------------------------------------------------------------
# admin log
# --------------------------------------------------------------------------

def log_event(chat_id: int, user_id: int, category: str, action: str,
              data: Optional[dict] = None, search: str = "") -> int:
    """Append one entry to the channel's "Recent actions" log. `action` is the
    channelAdminLogEventAction constructor suffix (e.g. "ChangeTitle"),
    `category` selects which channelAdminLogEventsFilter flag shows it."""
    assert category in LOG_CATEGORIES, category
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT INTO channel_admin_log (chat_id, user_id, date, category, action, data, search) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (chat_id, user_id, _now(), category, action, json.dumps(data or {}), (search or "").lower()),
    )
    conn.commit()
    return cur.lastrowid


def get_events(chat_id: int, categories: Optional[set] = None, admin_ids: Optional[set] = None,
               q: str = "", max_id: int = 0, min_id: int = 0, limit: int = 100) -> list[dict]:
    sql, params = "SELECT * FROM channel_admin_log WHERE chat_id = ?", [chat_id]
    if categories is not None:
        if not categories:
            return []
        sql += f" AND category IN ({','.join('?' for _ in categories)})"
        params += sorted(categories)
    if admin_ids is not None:
        if not admin_ids:
            return []
        sql += f" AND user_id IN ({','.join('?' for _ in admin_ids)})"
        params += sorted(admin_ids)
    if q:
        sql += " AND search LIKE ? ESCAPE '\\'"
        params.append(_like(q.lower()))
    if max_id:
        sql += " AND id < ?"
        params.append(max_id)
    if min_id:
        sql += " AND id > ?"
        params.append(min_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, ADMIN_LOG_LIMIT)))
    out = []
    for r in db.get_conn().execute(sql, params).fetchall():
        ev = dict(r)
        ev["data"] = json.loads(ev["data"])
        out.append(ev)
    return out


def snapshot_participant(chat_id: int, user_id: int) -> dict:
    """What a member currently is, in a JSON-safe shape the admin log can keep
    and later turn back into a ChannelParticipant. A restriction wins over
    plain membership (a restricted member is a channelParticipantBanned)."""
    ban = db.get_chat_ban(chat_id, user_id)
    member = db.get_conn().execute(
        "SELECT * FROM chat_participants WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    ).fetchone()
    if ban is not None:
        return {
            "k": "b", "user_id": user_id, "left": member is None,
            "kicked_by": ban["kicked_by"], "date": ban["date"],
            "until_date": ban["until_date"], "rights": ban["rights"],
        }
    if member is not None:
        p = dict(member)
        return {
            "k": "p", "user_id": user_id, "is_creator": bool(p["is_creator"]),
            "is_admin": bool(p["is_admin"]), "inviter_id": p["inviter_id"], "date": p["date"],
            "admin_rights": json.loads(p["admin_rights"]) if p.get("admin_rights") else None,
            "rank": p.get("rank"),
        }
    return {"k": "left", "user_id": user_id}


def _is_admin_snap(s: dict) -> bool:
    return s.get("k") == "p" and (s.get("is_creator") or s.get("is_admin"))


def _user_search_text(user_id: int) -> str:
    u = db.get_user(user_id)
    if u is None:
        return ""
    return f"{u['first_name']} {u['last_name']} {u.get('username') or ''}".strip()


def log_participant_change(chat_id: int, actor_id: int, prev: dict, new: dict, kind: str) -> Optional[int]:
    """Log an admin promotion/demotion (kind='admin') or a ban/restriction
    change (kind='ban') of one member, from two snapshot_participant results."""
    target = new.get("user_id") or prev.get("user_id")
    if kind == "admin":
        was, now = _is_admin_snap(prev), _is_admin_snap(new)
        if not was and not now:
            return None
        if was and now and prev.get("admin_rights") == new.get("admin_rights") \
                and prev.get("rank") == new.get("rank"):
            return None
        return log_event(chat_id, actor_id, "promote" if now else "demote", "ParticipantToggleAdmin",
                         {"prev": prev, "new": new}, _user_search_text(target))
    was_b, now_b = prev.get("k") == "b", new.get("k") == "b"
    if not was_b and not now_b:
        return None
    if now_b:
        category = "kick" if new["rights"].get("view_messages") else "ban"
    else:
        category = "unkick" if prev["rights"].get("view_messages") else "unban"
    return log_event(chat_id, actor_id, category, "ParticipantToggleBan",
                     {"prev": prev, "new": new}, _user_search_text(target))


def log_participant_join(chat_id: int, user_id: int) -> int:
    return log_event(chat_id, user_id, "join", "ParticipantJoin", {}, _user_search_text(user_id))


def log_participant_leave(chat_id: int, user_id: int) -> int:
    return log_event(chat_id, user_id, "leave", "ParticipantLeave", {}, _user_search_text(user_id))


def log_participant_invite(chat_id: int, actor_id: int, invited_id: int) -> int:
    return log_event(chat_id, actor_id, "invite", "ParticipantInvite",
                     {"participant": snapshot_participant(chat_id, invited_id)},
                     _user_search_text(invited_id))


def log_deleted_messages(chat_id: int, actor_id: int, rows: list[dict]) -> None:
    for row in rows:
        log_event(chat_id, actor_id, "delete", "DeleteMessage", {"row": row}, row.get("text") or "")


def log_info_change(chat_id: int, actor_id: int, action: str, prev, new, category: str = "info") -> int:
    """ChangeTitle / ChangeAbout / ChangeUsername and the like: two plain values."""
    text = " ".join(str(v) for v in (prev, new) if isinstance(v, str))
    return log_event(chat_id, actor_id, category, action, {"prev": prev, "new": new}, text)


# --------------------------------------------------------------------------
# misc
# --------------------------------------------------------------------------

def pending_requesters(chat_id: int, limit: int = 3) -> list[int]:
    return [r["user_id"] for r in get_join_requests(chat_id, limit=limit)]
