"""
Minimal persistent storage for velkryn.

This intentionally uses the stdlib `sqlite3` module instead of SQLAlchemy
(which the README's TODO mentions eventually wanting) so it works with zero
extra dependencies. Everything here is synchronous - velkryn runs a single
asyncio event loop and these queries are tiny/local, so blocking it for a
sub-millisecond sqlite call is an acceptable trade-off for a project at this
stage. If this ever needs real concurrency/scale, swap this module out for
SQLAlchemy + a proper async driver.

Covers just enough to make basic accounts/DMs/profile/avatar/group-chats work:
  - users:     phone -> account (id, name, username, about, access_hash, avatar)
  - sessions:  auth_key_id -> user_id (a client is "logged in" once its
               auth_key is bound to a user by auth.signIn/auth.signUp),
               plus the pending phone/code for an in-progress login
  - messages:  a message log shared by private chats and basic group chats.
               A row belongs to exactly one of the two: private messages set
               to_user_id (and leave to_chat_id NULL), group messages set
               to_chat_id (and leave to_user_id NULL). Service messages
               (group created/title changed/member added/removed) reuse the
               same table via the action_type/action_data columns instead of
               `text`.
  - id_sequence: single shared counter for users.id/chats.id (see the
               comment in init_db() - real Telegram guarantees a peer id is
               never reused across users/chats/channels, and clients like
               Telethon rely on that for their local entity cache)
  - chats:     basic (non-channel) group chats, AND channels/supergroups
               (kind='group' | 'megagroup' | 'broadcast') - id/title/photo/
               version/username/access_hash/about/pts
  - chat_participants: chat_id <-> user_id membership (works for basic
               groups and channels alike), who invited whom, whether
               they're the creator, and whether they're an admin
  - file_parts: scratch space for upload.saveFilePart while a file is being
               uploaded in chunks, before photos.uploadProfilePhoto/
               editChatPhoto assembles it
  - dialog_pins: per-user pinned/favorite dialogs (messages.toggleDialogPin
               & friends)
  - chat_invites: one reusable invite link per chat/channel
               (messages.exportChatInvite & friends)
  - chat_bans: per-channel restricted/banned members (channels.editBanned)
  - privacy_rules: per-user, per-key (phone/status/photo/...) audience
               (account.getPrivacy & account.setPrivacy)
  - blocked_users: who has blocked whom (contacts.block/unblock/getBlocked)
  - global_privacy_settings: the handful of account-wide toggles under
               account.getGlobalPrivacySettings/setGlobalPrivacySettings
"""

from __future__ import annotations

import hashlib
import contextvars
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "velkryn.db"

_local = threading.local()


def get_conn() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # The server commits after almost every statement; with the default
        # rollback journal each commit is an fsync that blocks the whole event
        # loop. WAL + synchronous=NORMAL keeps crash-safety (no corruption, at
        # worst the last commits are lost on power failure) and makes commits
        # several times cheaper. busy_timeout avoids "database is locked" when
        # tools/*_admin.py scripts touch the same file.
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA cache_size = -65536")      # 64 MiB page cache (default ~2 MiB)
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA mmap_size = 268435456")    # 256 MiB mmap reads
            conn.execute("PRAGMA wal_autocheckpoint = 2000")
        except sqlite3.DatabaseError:
            pass
        _install_session_cache_hook(conn)
        _local.conn = conn
    return conn


# --- push fan-out cache: user_id -> auth keys (sessions + live temp keys) -------------------------------------
# Invalidation: any INSERT/UPDATE/DELETE/REPLACE that mentions `sessions` or `temp_auth_keys` on this connection
# (caught by the trace hook, so f-string / other-module writes are covered too) bumps _SESS_VER and drops the whole
# cache; writes by OTHER processes (tools/*_admin.py) are caught through PRAGMA data_version. Temp-key expiry is
# re-checked on every read, so the cache never serves an expired key.
_SESS_VER = 0
_SESS_CACHE: dict = {}
_SESS_CACHE_MAX = 20000


def _install_session_cache_hook(conn) -> None:
    def _trace(stmt: str) -> None:
        global _SESS_VER
        head = stmt[:12].lstrip().upper()
        if head.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE")):
            low = stmt.lower()
            if "sessions" in low or "temp_auth_keys" in low:
                _SESS_VER += 1
                _SESS_CACHE.clear()
    try:
        conn.set_trace_callback(_trace)
    except Exception:
        pass


def invalidate_session_cache() -> None:
    global _SESS_VER
    _SESS_VER += 1
    _SESS_CACHE.clear()


_STORY_FK_MIGRATED = False


def _migrate_story_peer_fk(conn) -> None:
    """Channel stories are stored under peer_id = -channel_id, so peer_id must
    not reference users(id). Databases created before that still carry the FK:
    rebuild those two tables once without it. Called from init_db and (lazily,
    for servers that hot-reloaded without a restart) before story writes."""
    global _STORY_FK_MIGRATED
    import re as _re
    for _tbl in ("stories", "story_albums"):
        _row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (_tbl,)
        ).fetchone()
        if _row and _re.search(r"peer_id\s+INTEGER NOT NULL\s+REFERENCES users\(id\)", _row["sql"]):
            _new_sql = _re.sub(
                r"(peer_id\s+INTEGER NOT NULL)\s+REFERENCES users\(id\)", r"\1", _row["sql"], count=1
            )
            conn.commit()
            conn.execute(f"ALTER TABLE {_tbl} RENAME TO {_tbl}_fkold")
            conn.execute(_new_sql)
            conn.execute(f"INSERT INTO {_tbl} SELECT * FROM {_tbl}_fkold")
            conn.execute(f"DROP TABLE {_tbl}_fkold")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_stories_expire ON stories(deleted, expire_date)")
            conn.commit()
    _STORY_FK_MIGRATED = True


def init_db() -> None:
    conn = get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            phone         TEXT UNIQUE NOT NULL,
            first_name    TEXT NOT NULL DEFAULT '',
            last_name     TEXT NOT NULL DEFAULT '',
            username      TEXT UNIQUE,
            about         TEXT NOT NULL DEFAULT '',
            access_hash   INTEGER NOT NULL,
            photo_id      INTEGER,
            photo         BLOB,
            created_at    INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sessions (
            auth_key_id     TEXT PRIMARY KEY,
            user_id         INTEGER REFERENCES users(id),
            pending_phone   TEXT,
            phone_code_hash TEXT,
            code            TEXT
        );

        CREATE TABLE IF NOT EXISTS messages (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user_id  INTEGER NOT NULL REFERENCES users(id),
            to_user_id    INTEGER REFERENCES users(id),
            to_chat_id    INTEGER REFERENCES chats(id),
            text          TEXT NOT NULL DEFAULT '',
            action_type   TEXT,
            action_data   TEXT,
            date          INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS chats (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            title         TEXT NOT NULL,
            creator_id    INTEGER NOT NULL REFERENCES users(id),
            photo_id      INTEGER,
            photo         BLOB,
            version       INTEGER NOT NULL DEFAULT 1,
            date          INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS chat_participants (
            chat_id       INTEGER NOT NULL REFERENCES chats(id),
            user_id       INTEGER NOT NULL REFERENCES users(id),
            inviter_id    INTEGER NOT NULL REFERENCES users(id),
            is_creator    INTEGER NOT NULL DEFAULT 0,
            date          INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );

        -- Multiple auth_keys (devices) can be bound to the same user_id -
        -- see the `sessions` table above. This index lets
        -- get_sessions_for_user() find every device of a user quickly, so
        -- server-side pushes (see push_to_users in server.py) can reach
        -- all of a user's logged-in devices, not just the one that made
        -- the request.
        CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);

        CREATE TABLE IF NOT EXISTS file_parts (
            file_id  INTEGER NOT NULL,
            part     INTEGER NOT NULL,
            data     BLOB NOT NULL,
            PRIMARY KEY (file_id, part)
        );

        CREATE TABLE IF NOT EXISTS auth_keys (
            auth_key_id TEXT PRIMARY KEY,
            auth_key    BLOB NOT NULL
        );

        -- Per-user "I cleared this conversation" watermark, used by
        -- messages.deleteHistory. Deleting/clearing a chat's history is a
        -- per-viewer action in real Telegram (revoke=False just hides it
        -- for you) - but `messages` is one shared table/row per message,
        -- not one copy per recipient, so we can't just DELETE the rows
        -- without also erasing the conversation for every other
        -- participant. Instead we record, per (user, peer), the highest
        -- message id that user has "cleared" and filter those messages
        -- back out of *that user's own* dialog list (see get_dialogs/
        -- get_user_chats below). peer_kind is 'user' for private chats,
        -- 'chat' for basic groups/channels.
        CREATE TABLE IF NOT EXISTS dialog_state (
            user_id       INTEGER NOT NULL REFERENCES users(id),
            peer_kind     TEXT NOT NULL,
            peer_id       INTEGER NOT NULL,
            cleared_up_to INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );

        -- Per-user "I've read up to this message" watermark, one row per
        -- (user, peer) - same peer_kind/peer_id convention as dialog_state
        -- ('user' for a private chat, 'chat' for a basic group/channel).
        -- Used by messages.readHistory/channels.readHistory to persist a
        -- real read state (they used to be no-ops that always reported
        -- unread_count=0 without recording anything), and in turn by
        -- updates.getState/get_total_unread_count to report a real
        -- unread_count instead of a hardcoded 0.
        CREATE TABLE IF NOT EXISTS read_state (
            user_id       INTEGER NOT NULL REFERENCES users(id),
            peer_kind     TEXT NOT NULL,
            peer_id       INTEGER NOT NULL,
            read_max_id   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );

        -- Per-user update counter ("pts" of the common message box).
        -- Android/tdesktop/Telethon require that every update pushed to a
        -- user carries pts == (that user's previous pts) + pts_count with
        -- no gaps. Message row ids are global (shared by every user), so
        -- using them as pts (as this project used to) makes the sequence
        -- have holes as soon as anyone else on the server sends anything -
        -- the client then thinks it missed updates, parks the incoming
        -- message in a queue and (for accounts with pts == 0 or an unknown
        -- sender) can end up throwing the message away without ever
        -- showing it or notifying. See db.get_user_pts/alloc_user_pts.
        CREATE TABLE IF NOT EXISTS user_pts (
            user_id  INTEGER PRIMARY KEY,
            pts      INTEGER NOT NULL
        );

        -- Favorites/pinned dialogs (messages.toggleDialogPin,
        -- messages.getPinnedDialogs, messages.reorderPinnedDialogs). Each
        -- user has their own private pin list, same peer_kind/peer_id
        -- convention as dialog_state ('user' for a private chat, 'chat'
        -- for a basic group/channel/supergroup row). sort_order is
        -- ascending = topmost; a freshly pinned dialog gets an order
        -- smaller than everything already pinned, which lands it at the
        -- top without having to renumber the rest (same end result as
        -- real Telegram, which always pins to the top of the list).
        CREATE TABLE IF NOT EXISTS dialog_pins (
            user_id       INTEGER NOT NULL REFERENCES users(id),
            peer_kind     TEXT NOT NULL,
            peer_id       INTEGER NOT NULL,
            sort_order    INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );

        -- Invite links (messages.exportChatInvite/checkChatInvite/
        -- importChatInvite). Works for both basic groups and channels/
        -- supergroups, since both live in `chats`. This project only
        -- models a single reusable ("permanent") link per chat rather
        -- than the full multi-link management UI (getExportedChatInvites
        -- etc.) - exporting again just reuses the existing active link,
        -- matching what most clients show for "Invite Link" in group/
        -- channel settings.
        CREATE TABLE IF NOT EXISTS chat_invites (
            hash        TEXT PRIMARY KEY,
            chat_id     INTEGER NOT NULL REFERENCES chats(id),
            creator_id  INTEGER NOT NULL REFERENCES users(id),
            created_at  INTEGER NOT NULL,
            revoked     INTEGER NOT NULL DEFAULT 0,
            usage       INTEGER NOT NULL DEFAULT 0
        );

        -- Banned/restricted members of a channel/supergroup
        -- (channels.editBanned). A fully-banned user (banned_rights.
        -- view_messages) is also removed from chat_participants (they're
        -- kicked out, same as real Telegram); a partially-restricted user
        -- (e.g. send_messages only) stays in chat_participants too, this
        -- table just layers the restriction on top. rights_json is the
        -- flags of the ChatBannedRights the admin set, for display back
        -- via channelParticipantBanned.
        CREATE TABLE IF NOT EXISTS chat_bans (
            chat_id     INTEGER NOT NULL REFERENCES chats(id),
            user_id     INTEGER NOT NULL REFERENCES users(id),
            rights_json TEXT NOT NULL,
            until_date  INTEGER NOT NULL DEFAULT 0,
            kicked_by   INTEGER NOT NULL REFERENCES users(id),
            date        INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );

        -- Per-user log of message-deletion events, keyed by the same
        -- per-user pts sequence as user_pts. updates.getDifference used
        -- to reconstruct a catch-up response purely from *current*
        -- state (last message per dialog, chat/channel rows) because
        -- there was no record of what actually changed between the
        -- client's old pts and now - which meant a deletion that
        -- happened while a recipient's session had a pts gap (offline
        -- for a moment, reconnecting, a missed live push, ...) was
        -- never replayed: the client kept the message in its local
        -- cache forever, even though messages.deleteMessages/
        -- channels.deleteMessages already removed the row for real on
        -- the server. Every recipient of an updateDeleteMessages/
        -- updateDeleteChannelMessages push (see sync_updates) gets one
        -- row here per deleted id, stamped with the exact pts that
        -- update carried for them, so getDifference can look up
        -- "every deletion between old pts and new pts" and hand back
        -- the same update it would have delivered live.
        CREATE TABLE IF NOT EXISTS deleted_message_events (
            user_id     INTEGER NOT NULL REFERENCES users(id),
            message_id  INTEGER NOT NULL,
            channel_id  INTEGER,
            pts         INTEGER NOT NULL,
            date        INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_deleted_message_events_user_pts
            ON deleted_message_events(user_id, pts);

        -- Per-user log of every pts event (see alloc_user_pts). Lets
        -- updates.getDifference replay exactly what a client missed
        -- (every message, read receipt, deletion) instead of a snapshot.
        -- A row with neither message_id nor payload is an event nobody
        -- described: it makes getDifference fall back to the snapshot.
        CREATE TABLE IF NOT EXISTS user_pts_events (
            user_id    INTEGER NOT NULL,
            pts        INTEGER NOT NULL,
            pts_count  INTEGER NOT NULL,
            message_id INTEGER,
            payload    BLOB,
            date       INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_user_pts_events_user_pts
            ON user_pts_events(user_id, pts);

        -- Per-channel log of every pts event (new / edited / deleted / pinned
        -- channel messages). Shared by all members: pts of a channel is one
        -- sequence. updates.getChannelDifference replays it exactly instead of
        -- handing back "recent history". Filled centrally by
        -- journal_channel_updates() from everything the server sends/pushes.
        CREATE TABLE IF NOT EXISTS channel_pts_events (
            channel_id INTEGER NOT NULL,
            pts        INTEGER NOT NULL,
            pts_count  INTEGER NOT NULL,
            kind       TEXT NOT NULL,
            message_id INTEGER,
            payload    BLOB,
            date       INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (channel_id, pts)
        );
        """
    )

    # `messages` used to be private-chat-only (to_user_id NOT NULL, no
    # to_chat_id/action_* columns). Migrate older databases in place so
    # existing dev DBs don't need to be deleted to pick up group chats.
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(messages)")}
    for col, ddl in (
        ("to_chat_id", "ALTER TABLE messages ADD COLUMN to_chat_id INTEGER REFERENCES chats(id)"),
        ("action_type", "ALTER TABLE messages ADD COLUMN action_type TEXT"),
        ("action_data", "ALTER TABLE messages ADD COLUMN action_data TEXT"),
        # JSON-encoded list of MessageEntity dicts (bold/italic/url/mention/etc - whatever the client sent
        # alongside `message` in messages.sendMessage), stored so that mentions/links survive a history re-
        # fetch.
        ("entities", "ALTER TABLE messages ADD COLUMN entities TEXT"),
        # --- media (messages.sendMedia / sendMultiMedia) -------------------
        # JSON descriptor of the attached MessageMedia, or NULL for a plain
        # text message. Files themselves (photo/document bytes) live in
        # `media_files`; this only references them:
        #   {"t": "photo",    "id": <media_files.id>, "spoiler": bool, "ttl": int|null}
        #   {"t": "document", "id": <media_files.id>, "spoiler": bool, "ttl": int|null}
        #   {"t": "geo", "lat", "long", "acc"} / {"t": "venue", ...} /
        #   {"t": "contact", ...} / {"t": "dice", "emoticon", "value"}
        # For a media message `text` is the caption.
        ("media", "ALTER TABLE messages ADD COLUMN media TEXT"),
        # Coarse kind of the media ('photo' | 'video' | 'round' | 'voice' |
        # 'audio' | 'gif' | 'sticker' | 'document' | 'geo' | 'venue' |
        # 'contact' | 'dice'), only used to answer the "Shared media"
        # search filters (messages.search / getSearchCounters).
        ("media_kind", "ALTER TABLE messages ADD COLUMN media_kind TEXT"),
        # Album id: every message of one sendMultiMedia call shares it.
        ("grouped_id", "ALTER TABLE messages ADD COLUMN grouped_id INTEGER"),
        # Client-chosen random_id of the sendMedia/sendMessage request, so
        # a retried request (lost answer, reconnect) doesn't post twice.
        ("random_id", "ALTER TABLE messages ADD COLUMN random_id INTEGER"),
        # Time of the last messages.editMessage (text / caption / media).
        ("edit_date", "ALTER TABLE messages ADD COLUMN edit_date INTEGER"),
    ):
        if col not in existing_cols:
            conn.execute(ddl)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_random_id ON messages(from_user_id, random_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_media_kind ON messages(media_kind)")
    # history / dialogs / search all filter messages by peer; without these every
    # getHistory is a full table scan
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_id ON messages(to_chat_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_pair ON messages(from_user_id, to_user_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_to_user ON messages(to_user_id, from_user_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date, id)")

    # Uploaded photos/documents that are (or will be) attached to messages.
    # One row per file; ids are random 62-bit numbers (never overlapping the
    # avatar/story photo id ranges) shared by photos and documents, exactly
    # like Telegram's photo.id / document.id, and are what the client sends
    # back in inputPhotoFileLocation / inputDocumentFileLocation /
    # inputMediaPhoto / inputMediaDocument.
    #   data   - the file itself; for a photo the original image
    #   thumb  - optional small JPEG preview (photo size "m" / document thumb)
    #   attributes - JSON list of DocumentAttribute dicts (documents only)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS media_files (
            id           INTEGER PRIMARY KEY,
            kind         TEXT NOT NULL,
            owner_id     INTEGER,
            access_hash  INTEGER NOT NULL,
            mime_type    TEXT NOT NULL,
            size         INTEGER NOT NULL,
            w            INTEGER NOT NULL DEFAULT 0,
            h            INTEGER NOT NULL DEFAULT 0,
            file_name    TEXT,
            attributes   TEXT,
            data         BLOB NOT NULL,
            thumb        BLOB,
            thumb_w      INTEGER NOT NULL DEFAULT 0,
            thumb_h      INTEGER NOT NULL DEFAULT 0,
            date         INTEGER NOT NULL
        )
        """
    )

    # `chats` used to only ever be basic (non-channel) groups. Channels and
    # supergroups reuse the same table (see the `kind` column) so the rest
    # of the code - messages, history, participants, dialogs - works for
    # them without duplicating every query. Migrate in place for the same
    # reason as above.
    existing_chat_cols = {row["name"] for row in conn.execute("PRAGMA table_info(chats)")}
    for col, ddl in (
        # 'group' (basic group, the original behaviour) | 'megagroup' | 'broadcast'
        ("kind", "ALTER TABLE chats ADD COLUMN kind TEXT NOT NULL DEFAULT 'group'"),
        ("username", "ALTER TABLE chats ADD COLUMN username TEXT"),
        ("access_hash", "ALTER TABLE chats ADD COLUMN access_hash INTEGER"),
        ("about", "ALTER TABLE chats ADD COLUMN about TEXT NOT NULL DEFAULT ''"),
        # Per-channel pts counter for updates.getChannelDifference. Basic
        # groups don't use this (they piggyback on the global update flow).
        ("pts", "ALTER TABLE chats ADD COLUMN pts INTEGER NOT NULL DEFAULT 1"),
    ):
        if col not in existing_chat_cols:
            conn.execute(ddl)

    existing_participant_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(chat_participants)")
    }
    for col, ddl in (
        ("is_admin", "ALTER TABLE chat_participants ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0"),
        # Full ChatAdminRights matrix (JSON-encoded dict of the individual
        # flags: change_info, post_messages, edit_messages, delete_messages,
        # ban_users, invite_users, pin_messages, add_admins, anonymous,
        # manage_call, other, manage_topics, post_stories, edit_stories,
        # delete_stories, manage_direct_messages) for this participant, or
        # NULL if they're a regular (non-admin) member. This replaces the
        # old all-or-nothing `is_admin` boolean - see
        # set_participant_admin_rights/get_participant_admin_rights below.
        # `is_admin` above is kept in sync (admin_rights IS NOT NULL) purely
        # for the handful of call sites that only need a yes/no check.
        ("admin_rights", "ALTER TABLE chat_participants ADD COLUMN admin_rights TEXT"),
        # Optional custom admin title ("rank"), e.g. "Owner"/"Moderator",
        # shown next to a promoted admin's name - channels.editAdmin and
        # messages.editChatAdmin both accept it.
        ("rank", "ALTER TABLE chat_participants ADD COLUMN rank TEXT"),
    ):
        if col not in existing_participant_cols:
            conn.execute(ddl)

    for col, ddl in (
        # Per-participant restrictions that apply to every *non-admin*
        # member of the chat/channel at once (ChatBannedRights, JSON-
        # encoded same as chat_bans.rights_json) - e.g. "only admins can
        # post" for a broadcast group. NULL means no channel-wide
        # restriction beyond individual chat_bans rows.
        ("default_banned_rights", "ALTER TABLE chats ADD COLUMN default_banned_rights TEXT"),
        # A megagroup that has been converted to a "broadcast group"
        # (channels.convertToGigagroup): still kind='megagroup' (messages
        # still show as normal user messages, not channel posts) but only
        # admins may post and the member cap is effectively unlimited.
        ("gigagroup", "ALTER TABLE chats ADD COLUMN gigagroup INTEGER NOT NULL DEFAULT 0"),
        # Per-channel/group toggle for whether member usernames/signatures
        # show on posts (channels.toggleSignatures).
        ("signatures_enabled", "ALTER TABLE chats ADD COLUMN signatures_enabled INTEGER NOT NULL DEFAULT 0"),
        # layer 225 channels.toggleSignatures(profiles_enabled): show the author's profile on signed posts.
        ("signature_profiles_enabled", "ALTER TABLE chats ADD COLUMN signature_profiles_enabled INTEGER NOT NULL DEFAULT 0"),
        # Forum mode (topics) - channels.toggleForum.
        ("forum", "ALTER TABLE chats ADD COLUMN forum INTEGER NOT NULL DEFAULT 0"),
        # channels.togglePreHistoryHidden.
        ("hidden_prehistory", "ALTER TABLE chats ADD COLUMN hidden_prehistory INTEGER NOT NULL DEFAULT 0"),
        # channels.toggleSlowMode, in seconds (0 = off).
        ("slowmode_seconds", "ALTER TABLE chats ADD COLUMN slowmode_seconds INTEGER NOT NULL DEFAULT 0"),
        # messages.migrateChat (basic group -> supergroup). The OLD basic group
        # row stays (its history is still readable) with migrated_to_id set to
        # the NEW supergroup's id; the new row points back via migrated_from_id.
        ("migrated_to_id", "ALTER TABLE chats ADD COLUMN migrated_to_id INTEGER"),
        ("migrated_from_id", "ALTER TABLE chats ADD COLUMN migrated_from_id INTEGER"),
    ):
        if col not in existing_chat_cols:
            conn.execute(ddl)
        existing_chat_cols.add(col)

    # Real Telegram guarantees a single numeric ID is never reused across users, basic groups, AND
    # channels - every client (Telethon included) relies on that: their local entity caches key purely by
    # id, with no separate "type" field, on the assumption that id alone is enough to identify a peer.
    # id_sequence hands out ids for users, chats, AND channels from one shared counter - seeded past
    # whatever ids already exist so upgrading an existing dev database doesn't retroactively create new
    # collisions.
    # Full history of a user's profile photos (photos.getUserPhotos,
    # photos.updateProfilePhoto, photos.deletePhotos). `users.photo_id`/
    # `users.photo` above only ever hold the *current* avatar - this table
    # is the source of truth for every avatar a user has ever set, so an
    # old one can still be listed, re-selected, downloaded, or individually
    # deleted instead of being lost the instant a newer photo replaces it.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_photos (
            id       INTEGER PRIMARY KEY,
            user_id  INTEGER NOT NULL REFERENCES users(id),
            data     BLOB NOT NULL,
            date     INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_user_photos_user_id ON user_photos(user_id)")
    # Animated (video) avatar of a user_photos row: photo id -> mp4 bytes. The still image stays in user_photos.data
    # (that is what compact avatars / old clients show); the video is served as the photo's "u" video size.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_photo_videos (
            photo_id INTEGER PRIMARY KEY,
            data     BLOB NOT NULL
        )
        """
    )

    # --- Stories (stories.sendStory & friends) --------------------------
    # Photo-only "stories/posts" (video stories would need an entire
    # document/DC file pipeline this project doesn't have at all yet - see
    # the comment on upload.getFile in __main__.py). Modeled as one row
    # per posted story, numbered per-owner starting at 1 (story_next_id)
    # exactly like real Telegram story ids are scoped to their peer rather
    # than being a single global counter.
    #
    #   stories:      the story itself - who posted it, its media, caption,
    #                 privacy, pin/expiry state. `deleted` is a tombstone
    #                 (kept, not removed) so stories.getStoriesByID can
    #                 still answer with storyItemDeleted for an id a client
    #                 still has cached instead of just silently omitting it.
    #   story_media:  the uploaded photo bytes for a story, same shape/
    #                 pattern as user_photos - photo id -> bytes, fetched
    #                 back via upload.getFile (see resolve_avatar_bytes).
    #   story_views:  one row per (story, viewer) the first time that
    #                 viewer opens it - backs the view counter and viewer
    #                 list (stories.getStoryViewsList).
    #   story_read_state: per (viewer, story owner) "seen up to this story
    #                 id" watermark, same watermark-not-per-message-copy
    #                 approach as read_state above - stories.readStories/
    #                 getAllReadPeerStories.
    #   story_next_id: the per-owner story id counter.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS stories (
            peer_id            INTEGER NOT NULL,
            story_id           INTEGER NOT NULL,
            media_id           INTEGER NOT NULL,
            caption            TEXT NOT NULL DEFAULT '',
            entities           TEXT,
            privacy_type       TEXT NOT NULL DEFAULT 'everyone',
            privacy_user_ids   TEXT,
            pinned             INTEGER NOT NULL DEFAULT 0,
            noforwards         INTEGER NOT NULL DEFAULT 0,
            edited             INTEGER NOT NULL DEFAULT 0,
            views_count        INTEGER NOT NULL DEFAULT 0,
            date               INTEGER NOT NULL,
            expire_date        INTEGER NOT NULL,
            deleted            INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (peer_id, story_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_media (
            id    INTEGER PRIMARY KEY,
            data  BLOB NOT NULL,
            w     INTEGER NOT NULL,
            h     INTEGER NOT NULL,
            date  INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_views (
            peer_id    INTEGER NOT NULL,
            story_id   INTEGER NOT NULL,
            viewer_id  INTEGER NOT NULL REFERENCES users(id),
            date       INTEGER NOT NULL,
            PRIMARY KEY (peer_id, story_id, viewer_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_read_state (
            user_id  INTEGER NOT NULL REFERENCES users(id),
            peer_id  INTEGER NOT NULL,
            max_id   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, peer_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_next_id (
            peer_id  INTEGER PRIMARY KEY,
            next_id  INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    # stories.togglePeerStoriesHidden: per-viewer "move this peer's stories
    # into my Archived Stories folder instead of the main bar" - purely a
    # viewer-side display preference, doesn't affect who can see what.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_peer_hidden (
            user_id  INTEGER NOT NULL REFERENCES users(id),
            peer_id  INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_id)
        )
        """
    )
    # stories.createAlbum/getAlbums/updateAlbum/reorderAlbums/deleteAlbum
    # and stories.getAlbumStories: a peer's story albums (their own custom
    # "collections" grouping a subset of their stories, shown alongside
    # the Archive) and which stories belong to each, in display order.
    #   story_albums:       one row per album - title + its position among
    #                       the peer's other albums (stories.reorderAlbums).
    #   story_album_items:  membership - which story ids are in an album,
    #                       and their position *within* that album
    #                       (stories.updateAlbum's add_stories/order).
    #   story_album_next_id: per-peer album id counter, same scheme as
    #                       story_next_id above.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_albums (
            peer_id   INTEGER NOT NULL,
            album_id  INTEGER NOT NULL,
            title     TEXT NOT NULL,
            position  INTEGER NOT NULL,
            PRIMARY KEY (peer_id, album_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_album_items (
            peer_id   INTEGER NOT NULL,
            album_id  INTEGER NOT NULL,
            story_id  INTEGER NOT NULL,
            position  INTEGER NOT NULL,
            PRIMARY KEY (peer_id, album_id, story_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_album_next_id (
            peer_id  INTEGER PRIMARY KEY,
            next_id  INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    _migrate_story_peer_fk(conn)
    _ensure_columns(conn, "stories", {"live_call_id": "INTEGER"})      # live stories: the group call behind the story
    _ensure_columns(conn, "stories", {"media_areas": "TEXT", "music_doc_id": "INTEGER"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stories_expire ON stories(deleted, expire_date)")

    # stories.togglePinnedToTop: which of a peer's *already-pinned*
    # (profile) stories are highlighted first in the profile row, and in
    # what order. NULL (the default) means "not promoted" - such stories
    # still show in get_pinned_stories, just ordered after any
    # pinned-to-top ones by story_id as before.
    existing_story_cols = {row["name"] for row in conn.execute("PRAGMA table_info(stories)")}
    if "pinned_to_top_pos" not in existing_story_cols:
        conn.execute("ALTER TABLE stories ADD COLUMN pinned_to_top_pos INTEGER")

    # stories.sendReaction / getStoryReactionsList: one row per (story,
    # user) who's reacted, replacing on a repeat reaction (a user has at
    # most one reaction per story, like real Telegram) and removed
    # entirely when they send reactionEmpty. `reaction` is a small
    # JSON dict - {"type": "emoji", "emoticon": "..."} or
    # {"type": "custom", "document_id": ...} - always built with the same
    # key order (see reaction_from_tl in __main__.py) so it can also be
    # compared as a plain TEXT equality filter.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS story_reactions (
            peer_id    INTEGER NOT NULL,
            story_id   INTEGER NOT NULL,
            user_id    INTEGER NOT NULL REFERENCES users(id),
            reaction   TEXT NOT NULL,
            date       INTEGER NOT NULL,
            PRIMARY KEY (peer_id, story_id, user_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_story_reactions_story ON story_reactions(peer_id, story_id)"
    )

    # A single shared counter for the `qts` field real Telegram stamps on
    # a handful of Update constructors (updateChannelParticipant among the
    # ones this project emits) and reports back via updates.getState/
    # updates.getDifference. Real Telegram's qts is tracked per-user; this
    # project's pts already takes the same shortcut of reusing one shared
    # value across every recipient of a given update rather than a true
    # per-session sequence (see get_max_message_id/get_user_pts below), so
    # one shared counter here is consistent with that - see
    # bump_global_qts for the full story.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS global_qts (
            id   INTEGER PRIMARY KEY CHECK (id = 1),
            qts  INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    # privacy_rules: one row per (user, privacy key) - account.getPrivacy /
    # account.setPrivacy. `key` is the InputPrivacyKey name with the
    # "inputPrivacyKey" prefix stripped (e.g. "PhoneNumber", "StatusTimestamp"),
    # so any key a client sends round-trips even if we don't special-case
    # enforcing it below. `rule_type` is our collapsed base audience
    # ("everyone" | "contacts" | "nobody" - same three-way model
    # can_view_story uses for stories, see check_privacy below), with
    # allow_users/disallow_users as JSON id lists layered on top as
    # per-user exceptions - exactly what real clients send (one base rule
    # plus optional AllowUsers/DisallowUsers overrides).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_rules (
            user_id         INTEGER NOT NULL,
            key             TEXT NOT NULL,
            rule_type       TEXT NOT NULL DEFAULT 'everyone',
            allow_users     TEXT NOT NULL DEFAULT '[]',
            disallow_users  TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (user_id, key)
        )
        """
    )
    # `rules`: the full canonical rule set (JSON, see privacy_canon) - close friends, premium, bots, chat
    # participants and the "disallow contacts" rule do not fit the three legacy columns above, which stay as a
    # derived summary for old readers.
    _ensure_columns(conn, "privacy_rules", {"rules": "TEXT"})
    # blocked_users: user_id blocked peer_id at `date`.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blocked_users (
            user_id  INTEGER NOT NULL,
            peer_id  INTEGER NOT NULL,
            date     INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_id)
        )
        """
    )
    # global_privacy_settings: account.getGlobalPrivacySettings /
    # account.setGlobalPrivacySettings, one row per user.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS global_privacy_settings (
            user_id                                  INTEGER PRIMARY KEY,
            archive_and_mute_new_noncontact_peers     INTEGER NOT NULL DEFAULT 0,
            keep_archived_unmuted                     INTEGER NOT NULL DEFAULT 0,
            keep_archived_folders                     INTEGER NOT NULL DEFAULT 0,
            hide_read_marks                           INTEGER NOT NULL DEFAULT 0,
            new_noncontact_peers_require_premium      INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # Backfill: a user whose current photo was set before this table
    # existed has no row here yet - without this, their existing avatar
    # would vanish from getUserPhotos and stop resolving in upload.getFile
    # the moment this upgrade runs, even though nothing about their photo
    # actually changed.
    conn.execute(
        """
        INSERT INTO user_photos (id, user_id, data, date)
        SELECT u.photo_id, u.id, u.photo, u.created_at
        FROM users u
        WHERE u.photo_id IS NOT NULL
          AND NOT EXISTS (SELECT 1 FROM user_photos up WHERE up.id = u.photo_id)
        """
    )

    conn.execute("CREATE TABLE IF NOT EXISTS id_sequence (next_id INTEGER NOT NULL)")
    if conn.execute("SELECT COUNT(*) AS c FROM id_sequence").fetchone()["c"] == 0:
        max_user_id = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM users").fetchone()["m"]
        max_chat_id = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM chats").fetchone()["m"]
        conn.execute(
            "INSERT INTO id_sequence (next_id) VALUES (?)",
            (max(max_user_id, max_chat_id) + 1,),
        )

    # user_passwords: the "cloud password" (2FA) for accounts that have set
    # one. We never see the actual password - only the SRP verifier the
    # client derived from it (see velkryn/utils/srp.py). No row here means
    # the account has no password set (account.getPassword's has_password).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_passwords (
            user_id     INTEGER PRIMARY KEY REFERENCES users(id),
            salt1       BLOB NOT NULL,
            salt2       BLOB NOT NULL,
            g           INTEGER NOT NULL,
            p           BLOB NOT NULL,
            verifier    BLOB NOT NULL,
            hint        TEXT,
            email       TEXT,
            updated_at  INTEGER NOT NULL
        )
        """
    )

    # Session/device-management (account.getAuthorizations & friends) and
    # cloud-password login (auth.signIn -> SESSION_PASSWORD_NEEDED ->
    # auth.checkPassword) both need columns the original `sessions` table
    # (see CREATE TABLE above) didn't have. That table may already exist
    # with data in it on an upgrade, so add the missing columns instead of
    # relying on CREATE TABLE IF NOT EXISTS (which is a no-op once the
    # table exists).
    _ensure_columns(
        conn,
        "sessions",
        {
            "device_model": "TEXT NOT NULL DEFAULT ''",
            "system_version": "TEXT NOT NULL DEFAULT ''",
            "app_version": "TEXT NOT NULL DEFAULT ''",
            "platform": "TEXT NOT NULL DEFAULT ''",
            "api_id": "INTEGER NOT NULL DEFAULT 0",
            "ip": "TEXT NOT NULL DEFAULT ''",
            "official_app": "INTEGER NOT NULL DEFAULT 0",
            "session_hash": "INTEGER",
            "date_created": "INTEGER",
            "date_active": "INTEGER",
            "encrypted_requests_disabled": "INTEGER NOT NULL DEFAULT 0",
            "call_requests_disabled": "INTEGER NOT NULL DEFAULT 0",
            # Set after a correct login code when the account also has a
            # cloud password, while we wait for the matching
            # auth.checkPassword - see auth.signIn/auth.checkPassword.
            "pending_password_user_id": "INTEGER",
        },
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_hash ON sessions(session_hash)"
    )

    _ensure_columns(
        conn,
        "users",
        {
            # account.setAuthorizationTTL / account.getAuthorizations'
            # authorization_ttl_days - how many days of inactivity before a
            # session is auto-terminated. Real default is 15.
            "authorization_ttl_days": "INTEGER NOT NULL DEFAULT 15",
        },
    )


    # Sticker sets / installed sets / recent+faved stickers / saved GIFs.
    import velkryn.methods.db.sticker_db as _sticker_db

    _sticker_db.init_tables(conn)

    # upload.* bookkeeping: part metadata / stale-part purge / web files.
    import velkryn.methods.db.upload_db as _upload_db

    _upload_db.init_tables(conn)

    # Birthdays, peer colors, chat themes/wallpapers, cloud themes.
    import velkryn.methods.db.chat_settings_db as _chat_settings_db

    _chat_settings_db.init_tables(conn)

    # Address book, phonebook, close friends, top peers, tokens, nearby.
    import velkryn.methods.db.contacts_db as _contacts_db

    _contacts_db.init_tables(conn)

    # Personal/suggested contact photos, saved profile music.
    import velkryn.methods.db.profile_db as _profile_db

    _profile_db.init_tables(conn)

    # QR login tokens, recovery codes, temp auth keys, bots, passkeys.
    import velkryn.methods.db.auth_db as _auth_db

    _auth_db.init_tables(conn)

    # channels.*: admin log, extra usernames, discussion link, join requests...
    import velkryn.methods.db.channels_db as _channels_db

    _channels_db.init_tables(conn)

    # Discussion groups / replies: reply + auto-forward columns on `messages`.
    import velkryn.methods.messages.discussion as _discussion

    _discussion.init_tables(conn)

    # Channel direct messages ("Директ"): companion chat, saved_peer_user.
    import velkryn.methods.messages.monoforum as _monoforum

    _monoforum.init_tables(conn)

    # More messages.* (pins, forwards, drafts, invites ...): velkryn/methods/messages/messages_ext.py
    import velkryn.methods.messages.messages_ext as _messages_ext

    _messages_ext.init_tables(conn)

    # Scheduled / auto-delete / quick replies / fact checks / forum topics: velkryn/methods/messages/messages_more.py
    import velkryn.methods.messages.messages_more as _messages_more

    _messages_more.init_tables(conn)
    # Pinned saved dialogs / inline & callback queries / web views / history import: velkryn/methods/messages/messages_extra.py
    import velkryn.methods.messages.messages_extra as _messages_extra

    _messages_extra.init_tables(conn)

    # Secret chats (messages.requestEncryption / sendEncrypted* ...): velkryn/methods/messages/secret_chats.py
    import velkryn.methods.messages.secret_chats as _secret_chats

    _secret_chats.init_tables(conn)

    # 1:1 audio calls (phone.requestCall / acceptCall / ...): velkryn/methods/phone/calls.py
    import velkryn.methods.phone.calls as _calls

    _calls.init_tables(conn)

    # Group calls / voice chats / conference calls: velkryn/methods/phone/groupcalls.py
    import velkryn.methods.phone.groupcalls as _groupcalls

    _groupcalls.init_tables(conn)

    # Last 27 messages.* methods (games, todo lists, suggested posts, web views, ...): velkryn/methods/messages/messages_final.py
    import velkryn.methods.messages.messages_final as _messages_final

    _messages_final.init_tables(conn)

    # bots.*: commands, menu button, previews, usernames, star-ref, verification: velkryn/methods/bots/bots.py
    import velkryn.methods.bots.bots as _bots

    _bots.init_tables(conn)

    import velkryn.methods.payments.payments as _payments

    _payments.init_tables(conn)

    # account.*: notify settings, devices, web sessions, emoji status, ringtones...
    import velkryn.methods.account.account_ext as _account_ext

    _account_ext.init_tables(conn)

    import velkryn.methods.account.account_biz as _account_biz

    _account_biz.init_tables(conn)

    # Message reactions and polls.
    import velkryn.methods.messages.reactions as _reactions
    import velkryn.methods.messages.polls as _polls

    _reactions.init_tables(conn)
    _polls.init_tables(conn)

    # Folders / shared folders (chatlists), stats, boosts, smsjobs, fragment.
    import velkryn.methods.chatlists.chatlists as _chatlists
    import velkryn.methods.stats.stats_boosts as _stats_boosts

    _chatlists.init_tables(conn)
    _stats_boosts.init_tables(conn)

    conn.commit()
    apply_perf_indexes(conn)


_PERF_INDEXES = (
    ("users", "username COLLATE NOCASE"), ("users", "photo_id"), ("users", "bot"),
    ("chats", "username COLLATE NOCASE"), ("chats", "photo_id"), ("chats", "creator_id, kind"),
    ("chats", "linked_chat_id"), ("chats", "stickerset_id"), ("chats", "emoji_stickerset_id"), ("chats", "kind"),
    ("chat_participants", "user_id, chat_id"),
    ("chat_invites", "chat_id, revoked, permanent"), ("chat_invites", "chat_id, creator_id, revoked"),
    ("join_guard_queries", "chat_id, user_id, status"),
    ("no_paid_exceptions", "parent_id, user_id"), ("no_paid_exceptions", "owner_id"), ("no_paid_exceptions", "user_id"),
    ("story_views", "viewer_id, date"),
    ("media_files", "size, mime_type"),
    ("connected_bots", "bot_id"), ("takeout_sessions", "user_id"), ("wallpapers", "media_id"),
    ("encrypted_files", "chat_id"), ("poll_unread_votes", "poll_id, creator_id"), ("history_ttl", "period"),
    ("gift_collection_items", "gift_row"), ("gift_offers", "saved_id, status"), ("gift_offers", "msg_id"),
    ("gift_offers", "status, expires"), ("gift_auctions", "status"), ("gift_auction_bids", "user_id, returned"),
    ("gift_auction_bids", "gift_id"), ("gift_auction_awards", "gift_id, user_id"), ("gift_sales", "slug, seq"),
    ("giveaway_boosts", "giveaway_id"), ("giveaway_boosts", "prepaid_id"), ("giveaways", "msg_id"),
    ("giveaways", "results_msg_id"), ("giveaways", "creator_id, random_id"), ("giveaway_prepaid", "chat_id"),
    ("stars_tx", "charge_id"), ("saved_gifts", "is_unique"), ("saved_gifts", "prepaid_hash"),
    ("star_gift_attrs", "kind"), ("star_gifts", "hidden, sort"),
    ("sticker_sets", "kind, featured"), ("sticker_sets", "short_name"), ("featured_read", "set_id"),
    ("featured_read", "user_id"), ("sticker_set_items", "set_id, position"),
    ("chat_wallpapers", "peer_kind, peer_id"), ("user_themes", "theme_id, installed"),
    ("wallpaper_aliases", "old_id"),
    ("contact_tokens", "expires"), ("contact_tokens", "user_id"), ("located", "expires"), ("located", "user_id"),
    ("login_tokens", "expires_at"), ("export_auth_tokens", "expires_at"),
    ("search_posts_log", "date"), ("contact_photos", "owner_id"), ("contact_photos", "target_id"),
    ("file_parts", "created_at"), ("file_part_meta", "created_at"), ("file_part_meta", "owner_id"),
    ("phone_calls", "state"), ("group_calls", "state"), ("group_calls", "state, schedule_date"),
    ("group_call_participants", "call_id, left"), ("group_call_participants", "left, last_seen"),
    ("web_view_sessions", "bot_id"), ("store_transactions", "id"),
)


def apply_perf_indexes(conn=None) -> None:
    """Idempotent: create secondary indexes for hot lookups that otherwise do a full table scan on the single event
    loop thread. Tables/columns that do not exist (yet) are skipped silently; call again after lazy table creation."""
    conn = conn or get_conn()
    for tbl, cols in _PERF_INDEXES:
        name = "idx_perf_" + tbl + "_" + "".join(c if c.isalnum() else "_" for c in cols).strip("_")[:60]
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {tbl}({cols})")
        except sqlite3.DatabaseError:
            pass
    try:
        conn.execute("PRAGMA optimize")
    except sqlite3.DatabaseError:
        pass
    conn.commit()


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """ALTER TABLE ... ADD COLUMN for whichever of `columns` (name -> SQL
    type/constraints) `table` doesn't already have. sqlite has no
    `ADD COLUMN IF NOT EXISTS`, so check PRAGMA table_info first - this
    runs on every startup and must stay a no-op once already applied."""
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def _next_global_id(conn) -> int:
    """Hand out the next id from the shared users/chats/channels id space
    (see the id_sequence comment in init_db). Must be called within the
    same commit as the INSERT that consumes it."""
    conn.execute("UPDATE id_sequence SET next_id = next_id + 1")
    return conn.execute("SELECT next_id FROM id_sequence").fetchone()["next_id"]


def _row_to_user(row: Optional[sqlite3.Row]) -> Optional[dict]:
    if row is None:
        return None
    return dict(row)


# --- users -------------------------------------------------------------

def create_user(phone: str, first_name: str, last_name: str = "") -> dict:
    conn = get_conn()
    access_hash = secrets.randbits(62)
    user_id = _next_global_id(conn)
    conn.execute(
        "INSERT INTO users (id, phone, first_name, last_name, access_hash, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, phone, first_name, last_name, access_hash, int(time.time())),
    )
    conn.commit()
    return get_user(user_id)


def get_user(user_id: int) -> Optional[dict]:
    conn = get_conn()
    return _row_to_user(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def display_phone(u: dict):
    """The phone shown in the profile: the collectible +888 number assigned on the marketplace, else the real one."""
    try:
        r = get_conn().execute("SELECT number FROM fr_numbers WHERE assigned_user_id = ? AND status = 'sold' AND owner_id = ?",
                               (u["id"], u["id"])).fetchone()
    except sqlite3.Error:
        return u["phone"]
    return r["number"] if r else u["phone"]


def get_user_by_assigned_number(digits: str) -> Optional[dict]:
    try:
        r = get_conn().execute("SELECT assigned_user_id FROM fr_numbers WHERE number = ? AND status = 'sold' AND assigned_user_id IS NOT NULL",
                               (digits,)).fetchone()
    except sqlite3.Error:
        return None
    return get_user(r["assigned_user_id"]) if r else None


def get_user_by_phone(phone: str) -> Optional[dict]:
    conn = get_conn()
    return _row_to_user(conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone())


def get_user_by_username(username: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    if row is None:                                    # an extra active (collectible) username of someone
        try:
            r = conn.execute("SELECT user_id FROM user_usernames WHERE username = ? COLLATE NOCASE AND active = 1",
                             (username,)).fetchone()
        except sqlite3.Error:
            r = None
        if r is not None:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (r["user_id"],)).fetchone()
    return _row_to_user(row)


def get_user_by_photo_id(photo_id: int) -> Optional[dict]:
    conn = get_conn()
    return _row_to_user(
        conn.execute("SELECT * FROM users WHERE photo_id = ?", (photo_id,)).fetchone()
    )


def fragment_reserved_owner(username: str):
    """Marketplace (web/fragment.py): None = not a marketplace username, 0 = still for sale, else the owner's user id."""
    try:
        r = get_conn().execute("SELECT status, owner_id FROM fr_usernames WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    return (r["owner_id"] or 0) if r["status"] == "sold" else 0


def username_taken(username: str, exclude_user_id: int = None) -> bool:
    existing = get_user_by_username(username)          # includes extra active usernames
    if existing is not None and existing["id"] != exclude_user_id:
        return True
    try:
        r = get_conn().execute("SELECT user_id FROM user_usernames WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
        if r is not None and r["user_id"] != exclude_user_id:
            return True
    except sqlite3.Error:
        pass
    owner = fragment_reserved_owner(username)      # bought / listed on the marketplace: only its owner may use it
    return owner is not None and owner != exclude_user_id


def update_profile(user_id: int, first_name: str = None, last_name: str = None, about: str = None) -> dict:
    conn = get_conn()
    if first_name is not None:
        conn.execute("UPDATE users SET first_name = ? WHERE id = ?", (first_name, user_id))
    if last_name is not None:
        conn.execute("UPDATE users SET last_name = ? WHERE id = ?", (last_name, user_id))
    if about is not None:
        conn.execute("UPDATE users SET about = ? WHERE id = ?", (about, user_id))
    conn.commit()
    return get_user(user_id)


_UN_READY: set = set()


def _un_conn():
    """Connection with the user_usernames table (all usernames of a user: the editable one + collectibles)."""
    conn = get_conn()
    key = (id(conn), str(DB_PATH))
    if key not in _UN_READY or conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_usernames'").fetchone() is None:
        conn.execute("CREATE TABLE IF NOT EXISTS user_usernames (user_id INTEGER NOT NULL, username TEXT NOT NULL COLLATE NOCASE, "
                     "active INTEGER NOT NULL DEFAULT 1, pos INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, username))")
        conn.execute("CREATE INDEX IF NOT EXISTS user_usernames_name ON user_usernames (username COLLATE NOCASE)")
        conn.commit()
        _UN_READY.add(key)
    return conn


def is_collectible_username(user_id: int, username: str) -> bool:
    """True if ``username`` was bought on the marketplace by this user (fr_usernames, status sold)."""
    try:
        r = get_conn().execute("SELECT owner_id FROM fr_usernames WHERE username = ? COLLATE NOCASE AND status = 'sold'",
                               (username,)).fetchone()
    except sqlite3.Error:
        return False
    return r is not None and r["owner_id"] == user_id


def _un_sync(user_id: int) -> None:
    """users.username = the first active username in the user's order (NULL if none)."""
    conn = _un_conn()
    r = conn.execute("SELECT username FROM user_usernames WHERE user_id = ? AND active = 1 ORDER BY pos, rowid LIMIT 1",
                     (user_id,)).fetchone()
    conn.execute("UPDATE users SET username = ? WHERE id = ?", (r["username"] if r else None, user_id))


def user_usernames(user_id: int) -> list[dict]:
    """[{username, active, editable, pos}] in order. The legacy users.username is imported lazily."""
    conn = _un_conn()
    u = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    q = "SELECT username, active, pos FROM user_usernames WHERE user_id = ? ORDER BY pos, rowid"
    rows = conn.execute(q, (user_id,)).fetchall()
    if u is not None and u["username"] and not any(r["username"].lower() == u["username"].lower() for r in rows):
        conn.execute("INSERT OR IGNORE INTO user_usernames (user_id, username, active, pos) VALUES (?,?,1,?)",
                     (user_id, u["username"], min([r["pos"] for r in rows], default=1) - 1))
        conn.commit()
        rows = conn.execute(q, (user_id,)).fetchall()
    return [{"username": r["username"], "active": bool(r["active"]), "pos": r["pos"],
             "editable": not is_collectible_username(user_id, r["username"])} for r in rows]


def set_username(user_id: int, username: str) -> dict:
    """Set / clear the EDITABLE username (collectible ones are kept as they are)."""
    conn = _un_conn()
    cur = user_usernames(user_id)
    old = [r for r in cur if r["editable"]]
    pos = old[0]["pos"] if old else min([r["pos"] for r in cur], default=1) - 1
    for r in old:
        conn.execute("DELETE FROM user_usernames WHERE user_id = ? AND username = ? COLLATE NOCASE", (user_id, r["username"]))
    if username:
        conn.execute("INSERT OR REPLACE INTO user_usernames (user_id, username, active, pos) VALUES (?,?,1,?)", (user_id, username, pos))
    _un_sync(user_id)
    conn.commit()
    return get_user(user_id)


def add_collectible_username(user_id: int, username: str) -> dict:
    """Attach a bought username to the account as an additional one (the editable @username stays)."""
    conn = _un_conn()
    cur = user_usernames(user_id)
    if not any(r["username"].lower() == username.lower() for r in cur):
        conn.execute("INSERT INTO user_usernames (user_id, username, active, pos) VALUES (?,?,1,?)",
                     (user_id, username, max([r["pos"] for r in cur], default=0) + 1))
    else:
        conn.execute("UPDATE user_usernames SET active = 1 WHERE user_id = ? AND username = ? COLLATE NOCASE", (user_id, username))
    _un_sync(user_id)
    conn.commit()
    return get_user(user_id)


def remove_user_username(user_id: int, username: str) -> dict:
    conn = _un_conn()
    user_usernames(user_id)
    conn.execute("DELETE FROM user_usernames WHERE user_id = ? AND username = ? COLLATE NOCASE", (user_id, username))
    _un_sync(user_id)
    conn.commit()
    return get_user(user_id)


def toggle_user_username(user_id: int, username: str, active: bool) -> bool:
    conn = _un_conn()
    row = next((r for r in user_usernames(user_id) if r["username"].lower() == username.lower()), None)
    if row is None or row["editable"]:
        return False
    conn.execute("UPDATE user_usernames SET active = ? WHERE user_id = ? AND username = ? COLLATE NOCASE", (1 if active else 0, user_id, username))
    _un_sync(user_id)
    conn.commit()
    return True


def reorder_user_usernames(user_id: int, order: list[str]) -> None:
    conn = _un_conn()
    rows = user_usernames(user_id)
    names = {r["username"].lower(): r["username"] for r in rows}
    seen = [o.lower() for o in order if o.lower() in names]
    rest = [r["username"] for r in rows if r["username"].lower() not in seen]
    for i, n in enumerate([names[o] for o in seen] + rest):
        conn.execute("UPDATE user_usernames SET pos = ? WHERE user_id = ? AND username = ? COLLATE NOCASE", (i, user_id, n))
    _un_sync(user_id)
    conn.commit()


def add_user_photo(user_id: int, photo_id: int, data: bytes) -> dict:
    """Record a newly-uploaded avatar in the user's photo history AND make
    it the current one (photos.uploadProfilePhoto). Never overwrites/loses
    the previous photo - it just stops being "current" and stays listable
    via get_user_photos/downloadable via get_user_photo_by_id."""
    conn = get_conn()
    conn.execute(
        "INSERT INTO user_photos (id, user_id, data, date) VALUES (?, ?, ?, ?)",
        (photo_id, user_id, data, int(time.time())),
    )
    conn.execute("UPDATE users SET photo_id = ?, photo = ? WHERE id = ?", (photo_id, data, user_id))
    conn.commit()
    return get_user(user_id)


def set_photo_video(photo_id: int, data: bytes) -> None:
    """Attach (or replace) the animated avatar of a profile photo."""
    conn = get_conn()
    conn.execute("INSERT OR REPLACE INTO user_photo_videos (photo_id, data) VALUES (?, ?)", (photo_id, data))
    conn.commit()


def get_photo_video(photo_id: int | None) -> Optional[bytes]:
    """mp4 bytes of a video avatar, or None for an ordinary photo."""
    if not photo_id:
        return None
    row = get_conn().execute("SELECT data FROM user_photo_videos WHERE photo_id = ?", (photo_id,)).fetchone()
    return row["data"] if row else None


def photo_video_size(photo_id: int | None) -> int:
    """Byte size of a video avatar (0 if the photo has none) without loading the blob."""
    if not photo_id:
        return 0
    row = get_conn().execute("SELECT LENGTH(data) AS n FROM user_photo_videos WHERE photo_id = ?", (photo_id,)).fetchone()
    return int(row["n"]) if row else 0


def get_user_photos(user_id: int, offset: int = 0, max_id: int = 0, limit: int = 20) -> list[dict]:
    """A user's profile photo history, newest first (photos.getUserPhotos).
    `max_id`, if given, restricts the list to photos older than that id -
    same "id, not offset, is the real cursor" semantics as the message
    history windows elsewhere in this module."""
    conn = get_conn()
    where_sql = "user_id = ?"
    params: list = [user_id]
    if max_id:
        where_sql += " AND id < ?"
        params.append(max_id)
    params.extend([limit, offset])
    rows = conn.execute(
        f"SELECT * FROM user_photos WHERE {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def count_user_photos(user_id: int) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM user_photos WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row["c"]


def get_user_photo_by_id(photo_id: int) -> Optional[dict]:
    """A single historical (or current) profile photo by id, regardless of
    whether it's still the user's current avatar - used by upload.getFile
    so an older photo (still shown in photos.getUserPhotos) keeps
    downloading correctly after being superseded."""
    conn = get_conn()
    row = conn.execute("SELECT * FROM user_photos WHERE id = ?", (photo_id,)).fetchone()
    return dict(row) if row is not None else None


def set_current_user_photo(user_id: int, photo_id: int) -> Optional[dict]:
    """photos.updateProfilePhoto: make an already-uploaded photo (must
    belong to `user_id`) the current avatar again. Returns None if
    `photo_id` doesn't exist or belongs to someone else."""
    photo = get_user_photo_by_id(photo_id)
    if photo is None or photo["user_id"] != user_id:
        return None
    conn = get_conn()
    conn.execute(
        "UPDATE users SET photo_id = ?, photo = ? WHERE id = ?", (photo_id, photo["data"], user_id)
    )
    conn.commit()
    return get_user(user_id)


def delete_user_photo(user_id: int, photo_id: int) -> bool:
    """photos.deletePhotos: remove one photo from a user's history. If it
    was the current avatar, the next-most-recent remaining photo (if any)
    becomes current, otherwise the user goes back to having no avatar -
    matching real Telegram's "deleting your current photo reveals the
    previous one" behaviour instead of leaving a dangling photo_id."""
    photo = get_user_photo_by_id(photo_id)
    if photo is None or photo["user_id"] != user_id:
        return False
    conn = get_conn()
    conn.execute("DELETE FROM user_photos WHERE id = ?", (photo_id,))
    user = get_user(user_id)
    if user is not None and user["photo_id"] == photo_id:
        remaining = get_user_photos(user_id, limit=1)
        if remaining:
            conn.execute(
                "UPDATE users SET photo_id = ?, photo = ? WHERE id = ?",
                (remaining[0]["id"], remaining[0]["data"], user_id),
            )
        else:
            conn.execute("UPDATE users SET photo_id = NULL, photo = NULL WHERE id = ?", (user_id,))
    conn.commit()
    return True


def get_known_peer_user_ids(user_id: int) -> set[int]:
    """Every other user who could plausibly have `user_id` cached locally
    right now: anyone with a private-message history with them, plus every
    co-member of any group/channel they're in. Used to fan out an
    updateUser push (see notify_profile_changed in __main__.py) so a
    contact's client re-fetches a changed avatar/name instead of showing a
    stale cached one - real Telegram does the same "tell whoever might
    have you cached" fan-out for profile changes."""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT DISTINCT peer_id FROM (
            SELECT to_user_id AS peer_id FROM messages WHERE from_user_id = ? AND to_user_id IS NOT NULL
            UNION
            SELECT from_user_id AS peer_id FROM messages WHERE to_user_id = ?
            UNION
            SELECT cp2.user_id AS peer_id
            FROM chat_participants cp1
            JOIN chat_participants cp2 ON cp2.chat_id = cp1.chat_id
            WHERE cp1.user_id = ?
        )
        """,
        (user_id, user_id, user_id),
    ).fetchall()
    known = {r["peer_id"] for r in rows if r["peer_id"] != user_id}
    # The address book counts too, in both directions: people who saved
    # this user as a contact have them cached (and have a "contact" entry
    # that must stay intact), and the user's own contacts / close friends
    # are who their stories and profile changes are meant for. Without
    # this, a contact you never wrote to got no live pushes at all and only
    # saw changes after a re-login.
    for sql in (
        "SELECT contact_id AS pid FROM contacts WHERE owner_id = ?",
        "SELECT owner_id AS pid FROM contacts WHERE contact_id = ?",
        "SELECT user_id AS pid FROM close_friends WHERE owner_id = ?",
    ):
        try:
            known.update(r["pid"] for r in conn.execute(sql, (user_id,)).fetchall())
        except sqlite3.OperationalError:
            pass  # contacts tables are created by contacts_db at startup
    known.discard(user_id)
    return known


def viewer_knows_user(viewer_id: int, uid: int) -> bool:
    """Whether `viewer_id` has a legitimate relation to `uid` (self, contact in
    either direction, a private conversation, or a common group/channel).
    Used to accept an input peer whose access_hash is missing/stale."""
    if viewer_id == uid:
        return True
    conn = get_conn()
    try:
        if conn.execute(
            "SELECT 1 FROM contacts WHERE (owner_id = ? AND contact_id = ?) OR (owner_id = ? AND contact_id = ?) LIMIT 1",
            (viewer_id, uid, uid, viewer_id),
        ).fetchone():
            return True
    except Exception:
        pass
    if conn.execute(
        "SELECT 1 FROM messages WHERE (from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?) LIMIT 1",
        (viewer_id, uid, uid, viewer_id),
    ).fetchone():
        return True
    return conn.execute(
        "SELECT 1 FROM chat_participants a JOIN chat_participants b ON a.chat_id = b.chat_id "
        "WHERE a.user_id = ? AND b.user_id = ? LIMIT 1",
        (viewer_id, uid),
    ).fetchone() is not None


def are_contacts(a_id: int, b_id: int) -> bool:
    """Whether `b_id` is in `a_id`'s address book (the "contacts" privacy
    audience: a's rule `contacts` lets exactly a's contacts through). Rows
    for people a already talked to were seeded by contacts_db at migration."""
    if a_id == b_id:
        return True
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM contacts WHERE owner_id = ? AND contact_id = ?", (a_id, b_id)
    ).fetchone()
    return row is not None


def get_privacy_rule(user_id: int, key: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM privacy_rules WHERE user_id = ? AND key = ?",
        (user_id, key),
    ).fetchone()
    return dict(row) if row else None


PRIVACY_FLAGS = ("allow_all", "allow_contacts", "allow_close_friends", "allow_premium", "allow_bots",
                 "disallow_all", "disallow_contacts", "disallow_bots")
PRIVACY_LISTS = ("allow_users", "disallow_users", "allow_chats", "disallow_chats")


def privacy_canon(row: Optional[dict]) -> dict:
    """The canonical rule set of a privacy_rules row (None = never configured = everyone).

    Flags:  allow_all / allow_contacts / allow_close_friends / allow_premium / allow_bots,
            disallow_all / disallow_contacts / disallow_bots.
    Lists:  allow_users / disallow_users (user ids), allow_chats / disallow_chats (chat ids; members of them)."""
    c: dict = {f: False for f in PRIVACY_FLAGS}
    c.update({k: [] for k in PRIVACY_LISTS})
    if row is None:
        c["allow_all"] = True
        return c
    raw = row.get("rules")
    if raw:
        try:
            data = json.loads(raw)
            for f in PRIVACY_FLAGS:
                c[f] = bool(data.get(f))
            for k in PRIVACY_LISTS:
                c[k] = [int(x) for x in data.get(k) or []]
            return c
        except (ValueError, TypeError):
            pass
    # legacy row (no `rules`): base audience + user exceptions
    rt = row.get("rule_type") or "everyone"
    c["allow_all"], c["allow_contacts"], c["disallow_all"] = rt == "everyone", rt == "contacts", rt != "everyone"
    c["allow_users"] = json.loads(row["allow_users"]) if row.get("allow_users") else []
    c["disallow_users"] = json.loads(row["disallow_users"]) if row.get("disallow_users") else []
    return c


def _canon_summary(c: dict) -> str:
    """Legacy `rule_type` for a canonical rule set."""
    if c["allow_all"] and not c["disallow_contacts"]:
        return "everyone"
    if c["allow_contacts"] or c["allow_close_friends"] or c["allow_premium"] or c["allow_all"]:
        return "contacts"
    return "nobody" if c["disallow_all"] else "everyone"


def set_privacy_rule(
    user_id: int, key: str, rule_type: str, allow_users: list[int], disallow_users: list[int],
    rules: Optional[dict] = None,
) -> dict:
    """Store a privacy rule.  `rules` is a canonical dict (see privacy_canon); without it the legacy
    (rule_type, allow_users, disallow_users) triple is converted."""
    if rules is None:
        rules = privacy_canon({"rule_type": rule_type, "allow_users": json.dumps(allow_users),
                               "disallow_users": json.dumps(disallow_users)})
    canon = privacy_canon({"rules": json.dumps(rules)})
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO privacy_rules (user_id, key, rule_type, allow_users, disallow_users, rules)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (user_id, key) DO UPDATE SET
            rule_type = excluded.rule_type,
            allow_users = excluded.allow_users,
            disallow_users = excluded.disallow_users,
            rules = excluded.rules
        """,
        (user_id, key, _canon_summary(canon), json.dumps(canon["allow_users"]),
         json.dumps(canon["disallow_users"]), json.dumps(canon)),
    )
    conn.commit()
    return get_privacy_rule(user_id, key)


def _is_close_friend(owner_id: int, user_id: int) -> bool:
    return get_conn().execute("SELECT 1 FROM close_friends WHERE owner_id = ? AND user_id = ?",
                              (owner_id, user_id)).fetchone() is not None


def _is_premium_user(user_id: int) -> bool:
    try:
        r = get_conn().execute("SELECT until FROM premium_subs WHERE user_id = ?", (user_id,)).fetchone()
    except sqlite3.Error:
        return False
    return bool(r) and int(r[0]) > time.time()


def _is_bot_user(user_id: int) -> bool:
    u = get_user(user_id)
    return bool(u and u.get("bot"))


def privacy_decide(owner_id: int, canon: dict, viewer_id: int) -> bool:
    """Evaluate a canonical rule set for one viewer (the owner is handled by the caller).

    Order, like Telegram: personal lists (disallow beats allow) -> chat lists (disallow beats allow) -> bot rules ->
    base audience.  A set with no allow-ish flag and no disallow_all behaves as "everyone" (only exceptions given)."""
    if viewer_id in canon["disallow_users"]:
        return False
    if viewer_id in canon["allow_users"]:
        return True
    for lst, verdict in (("disallow_chats", False), ("allow_chats", True)):
        for cid in canon[lst]:
            if is_chat_member(cid, viewer_id):
                return verdict
    if _is_bot_user(viewer_id):
        if canon["disallow_bots"]:
            return False
        if canon["allow_bots"]:
            return True
    contact = are_contacts(owner_id, viewer_id)
    if contact and canon["disallow_contacts"]:
        return False
    if canon["allow_close_friends"] and _is_close_friend(owner_id, viewer_id):
        return True
    if canon["allow_contacts"] and contact:
        return True
    if canon["allow_premium"] and _is_premium_user(viewer_id):
        return True
    if canon["allow_all"]:
        return True
    if canon["disallow_all"] or canon["allow_contacts"] or canon["allow_close_friends"] or canon["allow_premium"]:
        return False
    return True


def check_privacy(owner_id: int, key: str, viewer_id: Optional[int]) -> bool:
    """Whether `viewer_id` may see `owner_id`'s data gated by privacy key `key` (an inputPrivacyKey name without the
    "inputPrivacyKey" prefix, e.g. "PhoneNumber").  Unset rule = "everyone" (the phone number: "My contacts").
    Someone the owner blocked never passes."""
    if viewer_id is not None and viewer_id == owner_id:
        return True
    rule = get_privacy_rule(owner_id, key)
    if viewer_id is not None and is_blocked(owner_id, viewer_id):
        return False
    if rule is None:
        # Telegram's own default for the phone number is "My contacts"; every other key defaults to "everyone".
        if key == "PhoneNumber":
            return viewer_id is not None and are_contacts(owner_id, viewer_id)
        return True
    canon = privacy_canon(rule)
    if viewer_id is None:
        # unknown viewer = a stranger: only the open-to-everyone part of the rule applies
        restricted = (canon["disallow_all"] or canon["allow_contacts"] or canon["allow_close_friends"]
                      or canon["allow_premium"])
        return canon["allow_all"] or not restricted
    return privacy_decide(owner_id, canon, viewer_id)


def can_invite_user(inviter_id: int, user_id: int) -> bool:
    """Whether `inviter_id` may add `user_id` to a group / channel ("Who can add me to groups": ChatInvite).
    Bots and the user themselves are always allowed; so is anyone who is allowed by the rule."""
    if inviter_id == user_id or _is_bot_user(user_id):
        return True
    return check_privacy(user_id, "ChatInvite", inviter_id)


def block_user(user_id: int, peer_id: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO blocked_users (user_id, peer_id, date) VALUES (?, ?, ?)",
        (user_id, peer_id, int(time.time())),
    )
    conn.commit()


def unblock_user(user_id: int, peer_id: int) -> None:
    conn = get_conn()
    conn.execute(
        "DELETE FROM blocked_users WHERE user_id = ? AND peer_id = ?", (user_id, peer_id)
    )
    conn.commit()


def is_blocked(user_id: int, peer_id: int) -> bool:
    """Whether `user_id` has blocked `peer_id`."""
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM blocked_users WHERE user_id = ? AND peer_id = ?", (user_id, peer_id)
    ).fetchone()
    return row is not None


def get_blocked_users(user_id: int, offset: int = 0, limit: int = 100) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT peer_id, date FROM blocked_users
        WHERE user_id = ?
        ORDER BY date DESC
        LIMIT ? OFFSET ?
        """,
        (user_id, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def count_blocked_users(user_id: int) -> int:
    conn = get_conn()
    return conn.execute(
        "SELECT COUNT(*) AS c FROM blocked_users WHERE user_id = ?", (user_id,)
    ).fetchone()["c"]


def get_global_privacy_settings(user_id: int) -> dict:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM global_privacy_settings WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return {
            "archive_and_mute_new_noncontact_peers": False,
            "keep_archived_unmuted": False,
            "keep_archived_folders": False,
            "hide_read_marks": False,
            "new_noncontact_peers_require_premium": False,
        }
    return {
        "archive_and_mute_new_noncontact_peers": bool(row["archive_and_mute_new_noncontact_peers"]),
        "keep_archived_unmuted": bool(row["keep_archived_unmuted"]),
        "keep_archived_folders": bool(row["keep_archived_folders"]),
        "hide_read_marks": bool(row["hide_read_marks"]),
        "new_noncontact_peers_require_premium": bool(row["new_noncontact_peers_require_premium"]),
    }


def set_global_privacy_settings(user_id: int, **fields) -> dict:
    current = get_global_privacy_settings(user_id)
    current.update({k: bool(v) for k, v in fields.items() if v is not None})
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO global_privacy_settings (
            user_id, archive_and_mute_new_noncontact_peers, keep_archived_unmuted,
            keep_archived_folders, hide_read_marks, new_noncontact_peers_require_premium
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (user_id) DO UPDATE SET
            archive_and_mute_new_noncontact_peers = excluded.archive_and_mute_new_noncontact_peers,
            keep_archived_unmuted = excluded.keep_archived_unmuted,
            keep_archived_folders = excluded.keep_archived_folders,
            hide_read_marks = excluded.hide_read_marks,
            new_noncontact_peers_require_premium = excluded.new_noncontact_peers_require_premium
        """,
        (
            user_id,
            int(current["archive_and_mute_new_noncontact_peers"]),
            int(current["keep_archived_unmuted"]),
            int(current["keep_archived_folders"]),
            int(current["hide_read_marks"]),
            int(current["new_noncontact_peers_require_premium"]),
        ),
    )
    conn.commit()
    return current


# --- sessions (auth_key_id -> account binding) --------------------------

def get_session(auth_key_id: str) -> Optional[sqlite3.Row]:
    conn = get_conn()
    return conn.execute("SELECT * FROM sessions WHERE auth_key_id = ?", (auth_key_id,)).fetchone()


def get_session_user(auth_key_id: str) -> Optional[dict]:
    row = get_session(auth_key_id)
    if row is None or row["user_id"] is None:
        return None
    return get_user(row["user_id"])


def set_pending_code(auth_key_id: str, phone: str, phone_code_hash: str, code: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO sessions (auth_key_id, pending_phone, phone_code_hash, code) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(auth_key_id) DO UPDATE SET "
        "pending_phone = excluded.pending_phone, "
        "phone_code_hash = excluded.phone_code_hash, "
        "code = excluded.code",
        (auth_key_id, phone, phone_code_hash, code),
    )
    conn.commit()


def clear_pending_code(auth_key_id: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE sessions SET pending_phone = NULL, phone_code_hash = NULL, code = NULL "
        "WHERE auth_key_id = ?",
        (auth_key_id,),
    )
    conn.commit()


def bind_session(auth_key_id: str, user_id: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO sessions (auth_key_id, user_id) VALUES (?, ?) "
        "ON CONFLICT(auth_key_id) DO UPDATE SET user_id = excluded.user_id",
        (auth_key_id, user_id),
    )
    conn.commit()


# --- session/device management (account.getAuthorizations & friends) ----

# Real Telegram apps you'd see in an authorizations list; used purely to
# fill in Authorization.official_app for the handful of api_ids that
# belong to them. Nothing security-sensitive hinges on this - it's cosmetic
# (matches the "hmm yes yes I trust you, the api_id is always correct"
# philosophy already established for initConnection above).
OFFICIAL_API_IDS = {2040, 2496, 6, 21724}


def _session_hash(auth_key_id: str) -> int:
    """A stable per-device id for Authorization.hash / account.
    resetAuthorization's `hash` param. Derived from auth_key_id instead of
    a separate counter so it survives being recomputed without needing its
    own migration-proof identity column."""
    digest = hashlib.sha256(auth_key_id.encode()).digest()[:8]
    value = int.from_bytes(digest, "big")
    if value >= 2**63:
        value -= 2**64
    return value


def _guess_platform(device_model: str, system_version: str) -> str:
    s = f"{device_model} {system_version}".lower()
    if "iphone" in s or "ipad" in s or "ios" in s:
        return "iOS"
    if "android" in s:
        return "Android"
    if "windows" in s or "win32" in s or "win64" in s:
        return "Windows"
    if "mac" in s or "darwin" in s:
        return "macOS"
    if "linux" in s:
        return "Linux"
    return "Other"


def touch_session_client_info(
    auth_key_id: str,
    *,
    api_id: int,
    device_model: str,
    system_version: str,
    app_version: str,
    ip: str,
) -> None:
    """Record/refresh this connection's device info, called from
    initConnection. Safe to call before the session is bound to a user
    (during the phone-code login flow) - it just updates whichever
    `sessions` row already exists for this auth_key_id (creating a bare one
    if needed), the same way set_pending_code does."""
    conn = get_conn()
    now = int(time.time())
    session_hash = _session_hash(auth_key_id)
    official_app = 1 if api_id in OFFICIAL_API_IDS else 0
    platform = _guess_platform(device_model, system_version)
    conn.execute(
        "INSERT INTO sessions ("
        "  auth_key_id, api_id, device_model, system_version, app_version,"
        "  platform, ip, official_app, session_hash, date_created, date_active"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(auth_key_id) DO UPDATE SET "
        "  api_id = excluded.api_id,"
        "  device_model = excluded.device_model,"
        "  system_version = excluded.system_version,"
        "  app_version = excluded.app_version,"
        "  platform = excluded.platform,"
        "  ip = excluded.ip,"
        "  official_app = excluded.official_app,"
        "  session_hash = excluded.session_hash,"
        "  date_active = excluded.date_active",
        (
            auth_key_id, api_id, device_model, system_version, app_version,
            platform, ip, official_app, session_hash, now, now,
        ),
    )
    conn.commit()


def get_full_sessions_for_user(user_id: int) -> list[sqlite3.Row]:
    """Every device/session currently signed in as this user, newest-active
    first - the data behind account.getAuthorizations."""
    conn = get_conn()
    return conn.execute(
        "SELECT * FROM sessions WHERE user_id = ? ORDER BY date_active DESC",
        (user_id,),
    ).fetchall()


def get_session_by_hash(user_id: int, hash_: int) -> Optional[sqlite3.Row]:
    for row in get_full_sessions_for_user(user_id):
        if row["session_hash"] == hash_:
            return row
    return None


def delete_session(auth_key_id: str) -> None:
    """Fully log out one device (account.resetAuthorization / auth.logOut) -
    the auth_key stops being bound to any account and its row disappears
    from account.getAuthorizations."""
    conn = get_conn()
    conn.execute("DELETE FROM sessions WHERE auth_key_id = ?", (auth_key_id,))
    conn.commit()


def delete_other_sessions(user_id: int, keep_auth_key_id: str) -> int:
    """auth.resetAuthorizations: terminate every session of this user
    except the one making the request. Returns how many were removed."""
    conn = get_conn()
    cur = conn.execute(
        "DELETE FROM sessions WHERE user_id = ? AND auth_key_id != ?",
        (user_id, keep_auth_key_id),
    )
    conn.commit()
    return cur.rowcount


def set_session_authorization_settings(
    user_id: int,
    hash_: int,
    encrypted_requests_disabled: Optional[bool] = None,
    call_requests_disabled: Optional[bool] = None,
) -> bool:
    """account.changeAuthorizationSettings - per-device toggles for
    accepting secret chats / calls. Returns False if `hash_` doesn't match
    any of this user's sessions."""
    row = get_session_by_hash(user_id, hash_)
    if row is None:
        return False
    sets = []
    params: list = []
    if encrypted_requests_disabled is not None:
        sets.append("encrypted_requests_disabled = ?")
        params.append(1 if encrypted_requests_disabled else 0)
    if call_requests_disabled is not None:
        sets.append("call_requests_disabled = ?")
        params.append(1 if call_requests_disabled else 0)
    if sets:
        conn = get_conn()
        params.append(row["auth_key_id"])
        conn.execute(f"UPDATE sessions SET {', '.join(sets)} WHERE auth_key_id = ?", params)
        conn.commit()
    return True


def get_authorization_ttl_days(user_id: int) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT authorization_ttl_days FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return row["authorization_ttl_days"] if row is not None else 15


def set_authorization_ttl_days(user_id: int, days: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE users SET authorization_ttl_days = ? WHERE id = ?", (days, user_id))
    conn.commit()


# --- cloud password (2FA) ------------------------------------------------

def get_password_row(user_id: Optional[int]) -> Optional[sqlite3.Row]:
    if user_id is None:
        return None
    conn = get_conn()
    return conn.execute(
        "SELECT * FROM user_passwords WHERE user_id = ?", (user_id,)
    ).fetchone()


def set_password(
    user_id: int,
    salt1: bytes,
    salt2: bytes,
    g: int,
    p: bytes,
    verifier: bytes,
    hint: Optional[str],
    email: Optional[str],
) -> None:
    """Set or replace this user's cloud password. `verifier` is the SRP
    verifier the *client* computed (g**x mod p) - velkryn never sees the
    plaintext password itself, see velkryn/utils/srp.py."""
    conn = get_conn()
    conn.execute(
        "INSERT INTO user_passwords "
        "(user_id, salt1, salt2, g, p, verifier, hint, email, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "salt1 = excluded.salt1, salt2 = excluded.salt2, g = excluded.g, "
        "p = excluded.p, verifier = excluded.verifier, hint = excluded.hint, "
        "email = excluded.email, updated_at = excluded.updated_at",
        (
            user_id, bytes(salt1), bytes(salt2), g, bytes(p), bytes(verifier),
            hint or None, email or None, int(time.time()),
        ),
    )
    conn.commit()


def clear_password(user_id: int) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM user_passwords WHERE user_id = ?", (user_id,))
    conn.commit()


def set_pending_password(auth_key_id: str, user_id: int) -> None:
    """Recorded by auth.signIn once the phone code was correct but the
    account also has a cloud password set - the client must now follow up
    with auth.checkPassword using this same connection before we bind the
    session, matching real Telegram's SESSION_PASSWORD_NEEDED flow."""
    conn = get_conn()
    conn.execute(
        "INSERT INTO sessions (auth_key_id, pending_password_user_id) VALUES (?, ?) "
        "ON CONFLICT(auth_key_id) DO UPDATE SET "
        "pending_password_user_id = excluded.pending_password_user_id",
        (auth_key_id, user_id),
    )
    conn.commit()


def clear_pending_password(auth_key_id: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE sessions SET pending_password_user_id = NULL WHERE auth_key_id = ?",
        (auth_key_id,),
    )
    conn.commit()


# In-memory-only SRP challenge state (per connection): the server's secret
# exponent `b` handed out by account.getPassword, needed again once the
# client replies with its (A, M1) proof to auth.checkPassword /
# account.updatePasswordSettings / account.getPasswordSettings. This never
# needs to survive a server restart (a restart just means the client has
# to call account.getPassword again), so unlike everything else in this
# module it deliberately isn't persisted to sqlite.
_srp_challenges: dict[str, dict] = {}
_SRP_CHALLENGE_TTL_SECONDS = 600


def store_srp_challenge(auth_key_id: str, srp_id: int, user_id: int, b: int) -> None:
    _srp_challenges[auth_key_id] = {
        "srp_id": srp_id,
        "user_id": user_id,
        "b": b,
        "created_at": time.time(),
    }


def get_srp_challenge(auth_key_id: str) -> Optional[dict]:
    challenge = _srp_challenges.get(auth_key_id)
    if challenge is None:
        return None
    if time.time() - challenge["created_at"] > _SRP_CHALLENGE_TTL_SECONDS:
        del _srp_challenges[auth_key_id]
        return None
    return challenge


def clear_srp_challenge(auth_key_id: str) -> None:
    _srp_challenges.pop(auth_key_id, None)


# --- messages (private-chat + group-chat log) ---------------------------

def send_message(
    from_user_id: int,
    to_user_id: int,
    text: str,
    entities: list | None = None,
    media: dict | None = None,
    media_kind: str | None = None,
    grouped_id: int | None = None,
    random_id: int | None = None,
) -> dict:
    conn = get_conn()
    date = int(time.time())
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_user_id, text, entities, media, media_kind, grouped_id, random_id, date) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            from_user_id, to_user_id, text, json.dumps(entities) if entities else None,
            json.dumps(media) if media else None, media_kind if media else None,
            grouped_id, random_id, date,
        ),
    )
    conn.commit()
    return {"id": cur.lastrowid, "date": date}


def get_message(message_id: int):
    """One raw messages row (private, group or channel alike) by id."""
    conn = get_conn()
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return dict(row) if row is not None else None


def find_message_by_random_id(from_user_id: int, random_id: int):
    """The message this user already sent with this client random_id (a
    retried sendMessage/sendMedia), or None. Lets a retried RPC (lost
    answer, reconnect mid-request) return the original result instead of
    posting the same message a second time."""
    if not random_id:
        return None
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM messages WHERE from_user_id = ? AND random_id = ? ORDER BY id LIMIT 1",
        (from_user_id, random_id),
    ).fetchone()
    return dict(row) if row is not None else None


def delete_messages(actor_id: int, ids: list[int]) -> list[dict]:
    """Permanently remove every message in `ids` that `actor_id` is
    allowed to delete - their own message anywhere, either side of a
    private chat (matches modern Telegram, where 1-1 delete is really
    "delete for everyone" by default), or any message in a basic
    group/megagroup/broadcast channel they created or administer.

    Unlike clear_dialog_history (a per-viewer "cleared up to" watermark -
    `messages` is one shared row per conversation, not one copy per
    recipient, so a plain history clear can't touch that shared row
    without wiping the chat for everyone else too), an explicit
    messages.deleteMessages/channels.deleteMessages call names exact
    message ids the caller wants gone for everyone right now, so the
    row is actually deleted here rather than just hidden from one
    viewer. Returns the deleted rows (as they were just before removal)
    so the caller can still see from_user_id/to_user_id/to_chat_id to
    fan the corresponding update out to whoever needs to hear about it.
    """
    if not ids:
        return []
    conn = get_conn()
    placeholders = ",".join("?" for _ in ids)
    rows = [
        dict(r) for r in conn.execute(
            f"SELECT * FROM messages WHERE id IN ({placeholders})", ids
        ).fetchall()
    ]
    allowed = []
    for row in rows:
        if row["from_user_id"] == actor_id:
            allowed.append(row)
        elif row["to_chat_id"] is not None:
            chat = get_chat(row["to_chat_id"])
            if chat is not None and (
                chat["creator_id"] == actor_id or is_chat_admin(chat["id"], actor_id)
            ):
                allowed.append(row)
        elif row["to_user_id"] == actor_id:
            allowed.append(row)
    if not allowed:
        return []
    del_ids = [r["id"] for r in allowed]
    placeholders = ",".join("?" for _ in del_ids)
    conn.execute(f"DELETE FROM messages WHERE id IN ({placeholders})", del_ids)
    conn.commit()
    return allowed


def _fetch_history_window(
    conn,
    where_sql: str,
    where_params: list,
    limit: int,
    offset_id: int,
    add_offset: int,
    min_id: int,
    max_id: int,
) -> list[dict]:
    """Shared pagination logic for messages.getHistory, matching real
    Telegram's semantics: `offset_id` (if set) restricts the window to
    messages with id < offset_id, `min_id`/`max_id` (if set) further clamp
    the id range, and `add_offset` then shifts the starting point within
    that window (negative values move towards newer messages) before
    `limit` rows are taken, newest-first.

    Ignoring `add_offset` here (as an earlier version of this function did)
    breaks Telethon's reverse/chronological iteration, which relies on a
    negative `add_offset` to page forward from the start of the chat -
    without it, requests like "give me the oldest messages first" silently
    return nothing.
    """
    range_sql = where_sql
    range_params = list(where_params)
    if min_id:
        range_sql += " AND id > ?"
        range_params.append(min_id)
    if max_id:
        range_sql += " AND id < ?"
        range_params.append(max_id)

    head_count = 0
    if offset_id:
        head_row = conn.execute(
            f"SELECT COUNT(*) AS c FROM messages WHERE {range_sql} AND id >= ?",
            (*range_params, offset_id),
        ).fetchone()
        head_count = head_row["c"]

    effective_offset = max(0, head_count + add_offset)

    rows = conn.execute(
        f"SELECT * FROM messages WHERE {range_sql} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*range_params, limit, effective_offset),
    ).fetchall()
    return [dict(r) for r in rows]


def get_history(
    user_id: int,
    peer_id: int,
    limit: int = 100,
    offset_id: int = 0,
    add_offset: int = 0,
    min_id: int = 0,
    max_id: int = 0,
) -> list[dict]:
    conn = get_conn()
    where_sql = "((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))"
    where_params = [user_id, peer_id, peer_id, user_id]
    return _fetch_history_window(conn, where_sql, where_params, limit, offset_id, add_offset, min_id, max_id)


def get_dialogs(user_id: int) -> list[dict]:
    """One row per peer this user has ever exchanged a message with, along
    with the id of the most recent message in that conversation.

    Messages the user has cleared via messages.deleteHistory (see
    dialog_state/clear_dialog_history) are excluded from this view - and if
    clearing removed the *only* messages with that peer, the peer drops out
    of the result entirely, matching real Telegram's "conversation vanishes
    from the chat list until new activity happens" behaviour."""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT u.peer_id AS peer_id, MAX(u.id) AS last_message_id
        FROM (
            SELECT id, to_user_id AS peer_id FROM messages WHERE from_user_id = ? AND to_user_id IS NOT NULL
            UNION ALL
            SELECT id, from_user_id AS peer_id FROM messages WHERE to_user_id = ?
        ) AS u
        WHERE u.id > COALESCE(
            (SELECT ds.cleared_up_to FROM dialog_state ds
             WHERE ds.user_id = ? AND ds.peer_kind = 'user' AND ds.peer_id = u.peer_id),
            0
        )
        GROUP BY u.peer_id
        HAVING last_message_id > 0
        ORDER BY last_message_id DESC
        """,
        (user_id, user_id, user_id),
    ).fetchall()
    return [dict(r) for r in rows]


def clear_dialog_history(user_id: int, peer_kind: str, peer_id: int, up_to_id: int) -> None:
    """Record that `user_id` has cleared their view of `peer_kind`/`peer_id`
    up to and including message id `up_to_id` (used by
    messages.deleteHistory). Only ever moves the watermark forward."""
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO dialog_state (user_id, peer_kind, peer_id, cleared_up_to)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id, peer_kind, peer_id)
        DO UPDATE SET cleared_up_to = MAX(cleared_up_to, excluded.cleared_up_to)
        """,
        (user_id, peer_kind, peer_id, up_to_id),
    )
    conn.commit()


def get_max_message_id() -> int:
    """Highest message id issued so far. Every handler that emits an
    update-carrying `pts` already reuses a message row id for that purpose
    (see updateNewMessage users throughout __main__.py), so this doubles as
    a decent proxy for "the current global pts" - used by updates.getState/
    updates.getDifference to answer honestly instead of always claiming
    pts=0 / nothing changed."""
    conn = get_conn()
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
    return row["m"]


def get_user_pts(user_id: int) -> int:
    """Current pts of `user_id`'s common message box (what updates.getState
    reports and what the next pushed update will be numbered from).

    The row is created lazily. Its starting value is max(1, highest message
    id) so that it is never *lower* than a pts a client may have stored
    from the old global-id scheme - otherwise such a client would think it
    is "ahead" of the server and ignore every update forever. It is also
    never 0: an Android client whose local pts is 0 answers any
    updates.getDifference with a plain updates.getState (dropping the very
    message that made it ask)."""
    conn = get_conn()
    row = conn.execute("SELECT pts FROM user_pts WHERE user_id = ?", (user_id,)).fetchone()
    if row is not None:
        return row["pts"]
    base = max(1, get_max_message_id())
    conn.execute("INSERT OR IGNORE INTO user_pts (user_id, pts) VALUES (?, ?)", (user_id, base))
    conn.commit()
    return conn.execute("SELECT pts FROM user_pts WHERE user_id = ?", (user_id,)).fetchone()["pts"]


def alloc_user_pts(
    user_id: int, count: int = 1, message_id: int | None = None, payload: bytes | None = None
) -> int:
    """Register `count` new update events for `user_id` and return the pts
    that the update carrying them must have (old pts + count).

    The event is also journaled in user_pts_events so updates.getDifference
    can replay it: `message_id` marks a new-message event, `payload` is a
    TL-encoded update (see set_pts_event_payload)."""
    get_user_pts(user_id)  # make sure the row exists
    conn = get_conn()
    conn.execute("UPDATE user_pts SET pts = pts + ? WHERE user_id = ?", (count, user_id))
    new_pts = conn.execute("SELECT pts FROM user_pts WHERE user_id = ?", (user_id,)).fetchone()["pts"]
    conn.execute(
        "INSERT INTO user_pts_events (user_id, pts, pts_count, message_id, payload, date) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, new_pts, count, message_id, payload, int(time.time())),
    )
    conn.commit()
    return new_pts


def set_pts_event_payload(user_id: int, pts: int, payload: bytes | None, message_id: int | None = None) -> None:
    """Describe an already allocated pts event (so it can be replayed)."""
    conn = get_conn()
    conn.execute(
        "UPDATE user_pts_events SET payload = ?, message_id = COALESCE(?, message_id) WHERE user_id = ? AND pts = ?",
        (payload, message_id, user_id, pts),
    )
    conn.commit()


def get_pts_events(user_id: int, since_pts: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM user_pts_events WHERE user_id = ? AND pts > ? ORDER BY pts",
        (user_id, since_pts),
    ).fetchall()
    return [dict(r) for r in rows]


def log_deleted_message_event(
    user_id: int, message_ids: list[int], pts: int, date: int, channel_id: int | None = None
) -> None:
    """Record that `user_id`'s updateDeleteMessages/updateDeleteChannelMessages
    push (numbered `pts`, see sync_updates) removed `message_ids`, so a
    later updates.getDifference gap can replay it - see the
    deleted_message_events table comment in init_db for why this exists."""
    if not message_ids:
        return
    conn = get_conn()
    conn.executemany(
        "INSERT INTO deleted_message_events (user_id, message_id, channel_id, pts, date) "
        "VALUES (?, ?, ?, ?, ?)",
        [(user_id, mid, channel_id, pts, date) for mid in message_ids],
    )
    conn.commit()


def get_deleted_message_events(
    user_id: int, since_pts: int, upto_pts: int, channel_id: int | None = None
) -> list[dict]:
    """Every deletion event logged for `user_id` with `since_pts` < pts <=
    `upto_pts` - i.e. exactly the deletions a getDifference/
    getChannelDifference call covering that pts range needs to replay.

    `channel_id` selects which pts space `since_pts`/`upto_pts` are in:
    None (the default) means the common per-user box pts used by
    updates.getDifference and only returns non-channel deletions;
    passing a channel id means that channel's own pts space (used by
    updates.getChannelDifference) and only returns that channel's
    deletions - the two pts sequences are unrelated, so mixing them in
    one range comparison would return nonsense.
    """
    conn = get_conn()
    if channel_id is None:
        rows = conn.execute(
            "SELECT * FROM deleted_message_events "
            "WHERE user_id = ? AND channel_id IS NULL AND pts > ? AND pts <= ? ORDER BY pts",
            (user_id, since_pts, upto_pts),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM deleted_message_events "
            "WHERE user_id = ? AND channel_id = ? AND pts > ? AND pts <= ? ORDER BY pts",
            (user_id, channel_id, since_pts, upto_pts),
        ).fetchall()
    return [dict(r) for r in rows]


# --- read state / unread counts -------------------------------------------

def mark_history_read(user_id: int, peer_kind: str, peer_id: int, max_id: int) -> None:
    """Record that `user_id` has read up to (and including) message id
    `max_id` in `peer_kind`/`peer_id` (messages.readHistory /
    channels.readHistory). Only ever moves the watermark forward - a
    request carrying a stale/smaller max_id (e.g. reordered network
    packets) must never un-read messages that were already marked read."""
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO read_state (user_id, peer_kind, peer_id, read_max_id)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id, peer_kind, peer_id)
        DO UPDATE SET read_max_id = MAX(read_max_id, excluded.read_max_id)
        """,
        (user_id, peer_kind, peer_id, max_id),
    )
    conn.commit()


def get_read_max_id(user_id: int, peer_kind: str, peer_id: int) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT read_max_id FROM read_state WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
        (user_id, peer_kind, peer_id),
    ).fetchone()
    return row["read_max_id"] if row is not None else 0


def get_effective_read_max_id(user_id: int, peer_kind: str, peer_id: int) -> int:
    """Read watermark used for read_inbox_max_id / unread_count: the
    explicit read_state value, or the id of the last message this user
    themselves sent into the dialog - whichever is higher (writing into a
    chat marks everything before it as read, same as real Telegram).

    IMPORTANT: this is 0 for a dialog that has never been read/answered.
    The dialog handlers used to fall back to "top message id" in that case
    (`read_max_id or last_message_id`), i.e. they told the client that the
    newest incoming message was ALREADY READ. The client then flags it as
    read: no notification, no unread badge, no sound."""
    conn = get_conn()
    read_max_id = get_read_max_id(user_id, peer_kind, peer_id)
    if peer_kind == "chat":
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE to_chat_id = ? AND from_user_id = ?",
            (peer_id, user_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE from_user_id = ? AND to_user_id = ?",
            (user_id, peer_id),
        ).fetchone()
    return max(read_max_id, row["m"])


def get_unread_count(user_id: int, peer_kind: str, peer_id: int) -> int:
    """Number of incoming (not sent by `user_id`) messages in this peer
    newer than `user_id`'s read watermark for it. `peer_id` is the other
    user's id for peer_kind='user', or the chat/channel id for 'chat'."""
    conn = get_conn()
    read_max_id = get_effective_read_max_id(user_id, peer_kind, peer_id)
    if peer_kind == "chat":
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM messages "
            "WHERE to_chat_id = ? AND from_user_id != ? AND id > ?",
            (peer_id, user_id, read_max_id),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM messages "
            "WHERE from_user_id = ? AND to_user_id = ? AND id > ?",
            (peer_id, user_id, read_max_id),
        ).fetchone()
    return row["c"]


def get_total_unread_count(user_id: int) -> int:
    """Sum of get_unread_count() across every dialog this user currently
    has (private chats and group/channel chats alike) - backs the
    top-level `unread_count` in updates.getState/updates.difference,
    which used to always be hardcoded to 0 regardless of how many unread
    messages actually existed."""
    total = 0
    for row in get_dialogs(user_id):
        total += get_unread_count(user_id, "user", row["peer_id"])
    for row in get_user_chats(user_id):
        total += get_unread_count(user_id, "chat", row["chat_id"])
    return total


# --- search ----------------------------------------------------------------

def _like_escape(query: str) -> str:
    """Escape %, _ and \\ in a user-supplied search string so it's safe to
    embed in a SQL LIKE pattern, then wrap it in wildcards for a substring
    match (matching real Telegram's "contains" search semantics)."""
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _search_where(peer_kind: str, user_id: int, peer_id: int) -> tuple[str, list]:
    if peer_kind == "chat":
        return "to_chat_id = ?", [peer_id]
    return (
        "((from_user_id = ? AND to_user_id = ?) OR (from_user_id = ? AND to_user_id = ?))",
        [user_id, peer_id, peer_id, user_id],
    )


def search_messages(
    user_id: int,
    peer_kind: str,
    peer_id: int,
    query: str = "",
    from_id: int | None = None,
    min_date: int = 0,
    max_date: int = 0,
    offset_id: int = 0,
    add_offset: int = 0,
    limit: int = 100,
    min_id: int = 0,
    max_id: int = 0,
    media_kinds: tuple[str, ...] | None = None,
) -> list[dict]:
    """Text search within a single peer's history (messages.search).
    Reuses the exact windowing semantics of _fetch_history_window (see its
    docstring) so search results page the same way regular getHistory
    does - just with extra `text LIKE`/from_id/date-range predicates
    layered on top. An empty `query` matches every (non-service) message
    in the peer, which is what real clients rely on when combining
    min_date/max_date/offset_id with an empty q to "jump" through history
    rather than to text-search it.
    """
    conn = get_conn()
    where_sql, where_params = _search_where(peer_kind, user_id, peer_id)
    if query:
        where_sql += " AND text LIKE ? ESCAPE '\\'"
        where_params.append(_like_escape(query))
    if from_id:
        where_sql += " AND from_user_id = ?"
        where_params.append(from_id)
    if min_date:
        where_sql += " AND date >= ?"
        where_params.append(min_date)
    if max_date:
        where_sql += " AND date <= ?"
        where_params.append(max_date)
    # Service messages ("X added Y", "group created", ...) have no real
    # text and shouldn't clutter a text search.
    where_sql += " AND action_type IS NULL"
    if media_kinds:
        where_sql += " AND media_kind IN (%s)" % ",".join("?" * len(media_kinds))
        where_params.extend(media_kinds)

    return _fetch_history_window(
        conn, where_sql, where_params, limit, offset_id, add_offset, min_id, max_id
    )


def count_search_messages(
    user_id: int,
    peer_kind: str,
    peer_id: int,
    query: str = "",
    from_id: int | None = None,
    media_kinds: tuple[str, ...] | None = None,
) -> int:
    """Total number of matches for search_messages() ignoring pagination -
    used for messages.messagesSlice.count and messages.getSearchCounters."""
    conn = get_conn()
    where_sql, where_params = _search_where(peer_kind, user_id, peer_id)
    if query:
        where_sql += " AND text LIKE ? ESCAPE '\\'"
        where_params.append(_like_escape(query))
    if from_id:
        where_sql += " AND from_user_id = ?"
        where_params.append(from_id)
    where_sql += " AND action_type IS NULL"
    if media_kinds:
        where_sql += " AND media_kind IN (%s)" % ",".join("?" * len(media_kinds))
        where_params.extend(media_kinds)
    row = conn.execute(
        f"SELECT COUNT(*) AS c FROM messages WHERE {where_sql}", where_params
    ).fetchone()
    return row["c"]


def search_messages_global(
    user_id: int,
    query: str,
    limit: int = 100,
    only_chat_ids: set[int] | None = None,
    only_user_ids: set[int] | None = None,
    offset_rate: int = 0,
    offset_id: int = 0,
    min_date: int = 0,
    max_date: int = 0,
    with_total: bool = False,
):
    """messages.searchGlobal: text search across every private chat and every
    group/channel `user_id` is a member of, newest first, ordered by
    (date DESC, id DESC) - the same order real Telegram pages in.

    Pagination is keyset-based on that order: `offset_rate` is the date of
    the last message of the previous page and `offset_id` its id, so the next
    page is everything strictly older than (offset_rate, offset_id).
    `min_date`/`max_date` (unix time, 0 = unbounded) bound the date range.
    With `with_total=True` returns (rows, total_matches) where the total
    ignores the offset (what `messages.messagesSlice.count` means).

    `only_chat_ids`/`only_user_ids`, if given, additionally restrict results
    to messages in those chats/private dialogs (the groups_only /
    broadcasts_only / users_only request flags).
    """
    conn = get_conn()
    pattern = _like_escape(query)
    where_sql = (
        "m.text LIKE ? ESCAPE '\\' AND m.action_type IS NULL AND ("
        "  m.to_user_id = ? OR m.from_user_id = ?"
        "  OR m.to_chat_id IN (SELECT chat_id FROM chat_participants WHERE user_id = ?)"
        ")"
    )
    params: list = [pattern, user_id, user_id, user_id]

    if only_chat_ids is not None or only_user_ids is not None:
        allowed_chats = only_chat_ids or set()
        allowed_users = only_user_ids or set()
        if not allowed_chats and not allowed_users:
            return ([], 0) if with_total else []
        clauses = []
        if allowed_chats:
            clauses.append(
                "m.to_chat_id IN (%s)" % ",".join("?" * len(allowed_chats))
            )
            params.extend(allowed_chats)
        if allowed_users:
            clauses.append(
                "(m.to_chat_id IS NULL AND (m.from_user_id IN (%s) OR m.to_user_id IN (%s)))"
                % (",".join("?" * len(allowed_users)), ",".join("?" * len(allowed_users)))
            )
            params.extend(allowed_users)
            params.extend(allowed_users)
        where_sql += " AND (" + " OR ".join(clauses) + ")"
    if min_date:
        where_sql += " AND m.date >= ?"
        params.append(int(min_date))
    if max_date:
        where_sql += " AND m.date <= ?"
        params.append(int(max_date))

    total = None
    if with_total:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM messages m WHERE {where_sql}", params).fetchone()["c"]

    page_sql, page_params = where_sql, list(params)
    if offset_rate or offset_id:
        # strictly older than the last message of the previous page
        page_sql += " AND (m.date < ? OR (m.date = ? AND m.id < ?))"
        page_params += [int(offset_rate), int(offset_rate), int(offset_id) if offset_id else 2**62]
    page_params.append(max(1, int(limit or 100)))
    rows = conn.execute(
        f"SELECT m.* FROM messages m WHERE {page_sql} ORDER BY m.date DESC, m.id DESC LIMIT ?",
        page_params,
    ).fetchall()
    rows = [dict(r) for r in rows]
    return (rows, total) if with_total else rows


# --- group chats ---------------------------------------------------------

def create_chat(creator_id: int, title: str, member_ids: list[int]) -> dict:
    """Create a basic (non-channel) group chat with `creator_id` plus every
    id in `member_ids` (creator included automatically) as participants."""
    conn = get_conn()
    date = int(time.time())
    chat_id = _next_global_id(conn)
    conn.execute(
        "INSERT INTO chats (id, title, creator_id, version, date) VALUES (?, ?, ?, 1, ?)",
        (chat_id, title, creator_id, date),
    )

    all_members = {creator_id, *member_ids}
    for uid in all_members:
        conn.execute(
            "INSERT INTO chat_participants (chat_id, user_id, inviter_id, is_creator, date) "
            "VALUES (?, ?, ?, ?, ?)",
            (chat_id, uid, creator_id, 1 if uid == creator_id else 0, date),
        )
    conn.commit()
    return get_chat(chat_id)


def get_chat(chat_id: int) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
    if row is None:
        return None
    chat = dict(row)
    chat["participants_count"] = conn.execute(
        "SELECT COUNT(*) AS c FROM chat_participants WHERE chat_id = ?", (chat_id,)
    ).fetchone()["c"]
    chat["default_banned_rights"] = (
        json.loads(chat["default_banned_rights"]) if chat.get("default_banned_rights") else None
    )
    return chat


def get_chat_participants(chat_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM chat_participants WHERE chat_id = ? ORDER BY date ASC", (chat_id,)
    ).fetchall()
    out = []
    for r in rows:
        p = dict(r)
        p["admin_rights"] = json.loads(p["admin_rights"]) if p.get("admin_rights") else None
        out.append(p)
    return out


def is_chat_member(chat_id: int, user_id: int) -> bool:
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM chat_participants WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    ).fetchone()
    return row is not None


def add_chat_user(chat_id: int, user_id: int, inviter_id: int) -> dict:
    conn = get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO chat_participants (chat_id, user_id, inviter_id, is_creator, date) "
        "VALUES (?, ?, ?, 0, ?)",
        (chat_id, user_id, inviter_id, int(time.time())),
    )
    conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (chat_id,))
    conn.commit()
    return get_chat(chat_id)


def remove_chat_user(chat_id: int, user_id: int) -> dict:
    conn = get_conn()
    conn.execute(
        "DELETE FROM chat_participants WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    )
    conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (chat_id,))
    conn.commit()
    return get_chat(chat_id)


def edit_chat_title(chat_id: int, title: str) -> dict:
    conn = get_conn()
    conn.execute(
        "UPDATE chats SET title = ?, version = version + 1 WHERE id = ?", (title, chat_id)
    )
    conn.commit()
    return get_chat(chat_id)


def edit_chat_photo(chat_id: int, photo_id: int, data: bytes) -> dict:
    conn = get_conn()
    conn.execute(
        "UPDATE chats SET photo_id = ?, photo = ?, version = version + 1 WHERE id = ?",
        (photo_id, data, chat_id),
    )
    conn.commit()
    return get_chat(chat_id)


def get_chat_by_photo_id(photo_id: int) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT id FROM chats WHERE photo_id = ?", (photo_id,)).fetchone()
    return get_chat(row["id"]) if row else None


def migrate_chat_to_megagroup(chat_id: int) -> Optional[dict]:
    """Convert a basic group into a supergroup (messages.migrateChat).

    Like real Telegram this creates a NEW peer (new id, new access_hash, kind
    'megagroup') and leaves the old basic group behind as a deactivated chat
    that points at it (chats.migrated_to_id). Members - with their admin
    rights and tags - the title/photo/about and the default permissions are
    carried over. Returns the new supergroup row, or None if `chat_id` isn't
    a basic group that hasn't been migrated yet."""
    conn = get_conn()
    old = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
    if old is None or old["kind"] != "group" or old["migrated_to_id"] is not None:
        return None

    new_id = _next_global_id(conn)
    conn.execute(
        "INSERT INTO chats (id, title, creator_id, photo_id, photo, version, date, kind, "
        "access_hash, about, default_banned_rights, migrated_from_id) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, 'megagroup', ?, ?, ?, ?)",
        (
            new_id, old["title"], old["creator_id"], old["photo_id"], old["photo"],
            old["date"], secrets.randbits(62), old["about"], old["default_banned_rights"], chat_id,
        ),
    )
    full_rights = json.dumps({f: True for f in ADMIN_RIGHT_FIELDS})
    for p in conn.execute("SELECT * FROM chat_participants WHERE chat_id = ?", (chat_id,)).fetchall():
        is_creator = bool(p["is_creator"])
        conn.execute(
            "INSERT INTO chat_participants (chat_id, user_id, inviter_id, is_creator, date, "
            "is_admin, admin_rights, rank) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id, p["user_id"], p["inviter_id"], 1 if is_creator else 0, p["date"],
                1 if (is_creator or p["is_admin"]) else 0,
                full_rights if is_creator else p["admin_rights"],
                p["rank"],
            ),
        )
    conn.execute("UPDATE chats SET migrated_to_id = ?, version = version + 1 WHERE id = ?", (new_id, chat_id))
    conn.commit()
    return get_chat(new_id)


# --- channels / supergroups ----------------------------------------------
#
# Channels and supergroups are stored as ordinary rows in `chats`
# (kind='broadcast' or kind='megagroup' instead of the default 'group'),
# so every basic-group helper above (participants, history, service
# messages, dialogs) already works for them unchanged. The functions below
# only cover what's genuinely different: creation shape, username/
# access_hash (channels are addressed by (id, access_hash) + optionally a
# public username, basic groups are not), admin flags, and per-channel pts.

def create_channel(
    creator_id: int, title: str, about: str = "", megagroup: bool = False
) -> dict:
    conn = get_conn()
    date = int(time.time())
    access_hash = secrets.randbits(62)
    kind = "megagroup" if megagroup else "broadcast"
    chat_id = _next_global_id(conn)
    conn.execute(
        "INSERT INTO chats (id, title, creator_id, version, date, kind, access_hash, about) "
        "VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
        (chat_id, title, creator_id, date, kind, access_hash, about),
    )
    conn.execute(
        "INSERT INTO chat_participants (chat_id, user_id, inviter_id, is_creator, is_admin, admin_rights, date) "
        "VALUES (?, ?, ?, 1, 1, ?, ?)",
        (chat_id, creator_id, creator_id, json.dumps({f: True for f in ADMIN_RIGHT_FIELDS}), date),
    )
    conn.commit()
    return get_chat(chat_id)


def get_chat_by_username(username: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT id FROM chats WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    return get_chat(row["id"]) if row else None


def chat_username_taken(username: str, exclude_chat_id: int = None) -> bool:
    existing = get_chat_by_username(username)
    if existing is not None and existing["id"] != exclude_chat_id:
        return True
    # collectible usernames a channel owns (active or not) stay reserved
    row = get_conn().execute(
        "SELECT chat_id FROM chat_usernames WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if row is not None and row["chat_id"] != exclude_chat_id:
        return True
    owner = fragment_reserved_owner(username)      # marketplace username: only its owner (the chat's creator) may use it
    if owner is None:
        return False
    chat = get_chat(exclude_chat_id) if exclude_chat_id else None
    return not (chat is not None and owner and chat["creator_id"] == owner)


def set_chat_username(chat_id: int, username: Optional[str]) -> dict:
    conn = get_conn()
    conn.execute(
        "UPDATE chats SET username = ?, version = version + 1 WHERE id = ?",
        (username or None, chat_id),
    )
    conn.commit()
    return get_chat(chat_id)


def set_chat_about(chat_id: int, about: str) -> dict:
    conn = get_conn()
    conn.execute("UPDATE chats SET about = ? WHERE id = ?", (about, chat_id))
    conn.commit()
    return get_chat(chat_id)


def get_or_create_permanent_invite(chat_id: int, creator_id: int) -> dict:
    """The chat's single reusable invite link, creating one if it doesn't
    exist yet. Re-exporting (messages.exportChatInvite called again) just
    returns the same still-active link, matching what real clients expect
    when re-opening "Invite Link" in group/channel settings."""
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM chat_invites WHERE chat_id = ? AND revoked = 0 AND permanent = 1 "
        "ORDER BY created_at DESC LIMIT 1",
        (chat_id,),
    ).fetchone()
    if row is not None:
        return dict(row)

    invite_hash = secrets.token_urlsafe(16)
    date = int(time.time())
    conn.execute(
        "INSERT INTO chat_invites (hash, chat_id, creator_id, created_at, revoked, usage) "
        "VALUES (?, ?, ?, ?, 0, 0)",
        (invite_hash, chat_id, creator_id, date),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM chat_invites WHERE hash = ?", (invite_hash,)).fetchone())


def revoke_chat_invites(chat_id: int) -> None:
    conn = get_conn()
    conn.execute("UPDATE chat_invites SET revoked = 1 WHERE chat_id = ?", (chat_id,))
    conn.commit()


def get_invite_by_hash(invite_hash: str) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM chat_invites WHERE hash = ?", (invite_hash,)).fetchone()
    return dict(row) if row is not None else None


def use_chat_invite(invite_hash: str) -> None:
    conn = get_conn()
    conn.execute("UPDATE chat_invites SET usage = usage + 1 WHERE hash = ?", (invite_hash,))
    conn.commit()


# --- pinned dialogs / favorites -------------------------------------------

def is_dialog_pinned(user_id: int, peer_kind: str, peer_id: int) -> bool:
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM dialog_pins WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
        (user_id, peer_kind, peer_id),
    ).fetchone()
    return row is not None


def set_dialog_pinned(user_id: int, peer_kind: str, peer_id: int, pinned: bool) -> None:
    conn = get_conn()
    if pinned:
        min_order = conn.execute(
            "SELECT MIN(sort_order) AS m FROM dialog_pins WHERE user_id = ?", (user_id,)
        ).fetchone()["m"]
        next_order = (min_order - 1) if min_order is not None else 0
        conn.execute(
            "INSERT INTO dialog_pins (user_id, peer_kind, peer_id, sort_order) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, peer_kind, peer_id) DO NOTHING",
            (user_id, peer_kind, peer_id, next_order),
        )
    else:
        conn.execute(
            "DELETE FROM dialog_pins WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
            (user_id, peer_kind, peer_id),
        )
    conn.commit()


def get_pinned_peers(user_id: int) -> list[dict]:
    """Pinned (peer_kind, peer_id) pairs for this user, topmost first."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT peer_kind, peer_id FROM dialog_pins WHERE user_id = ? ORDER BY sort_order ASC",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def reorder_pinned_dialogs(user_id: int, ordered_peers: list[tuple[str, int]]) -> None:
    """Replace this user's pin list wholesale with `ordered_peers` (list of
    (peer_kind, peer_id), topmost first) - same semantics as real
    Telegram's messages.reorderPinnedDialogs, which always sends the full
    desired order rather than a delta."""
    conn = get_conn()
    conn.execute("DELETE FROM dialog_pins WHERE user_id = ?", (user_id,))
    for order, (peer_kind, peer_id) in enumerate(ordered_peers):
        conn.execute(
            "INSERT INTO dialog_pins (user_id, peer_kind, peer_id, sort_order) VALUES (?, ?, ?, ?)",
            (user_id, peer_kind, peer_id, order),
        )
    conn.commit()


# --- banned/restricted channel participants -------------------------------

def set_chat_ban(chat_id: int, user_id: int, rights: dict, until_date: int, kicked_by: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO chat_bans (chat_id, user_id, rights_json, until_date, kicked_by, date) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET "
        "rights_json = excluded.rights_json, until_date = excluded.until_date, "
        "kicked_by = excluded.kicked_by, date = excluded.date",
        (chat_id, user_id, json.dumps(rights), until_date, kicked_by, int(time.time())),
    )
    if rights.get("view_messages"):
        # view_messages=True is "kicked out entirely" in Telegram's model,
        # not just restricted while still a member.
        conn.execute(
            "DELETE FROM chat_participants WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        )
        conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (chat_id,))
    conn.commit()


def clear_chat_ban(chat_id: int, user_id: int) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM chat_bans WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
    conn.commit()


def get_chat_ban(chat_id: int, user_id: int) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM chat_bans WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
    ).fetchone()
    if row is None:
        return None
    ban = dict(row)
    ban["rights"] = json.loads(ban["rights_json"])
    return ban


def get_banned_participants(chat_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM chat_bans WHERE chat_id = ? ORDER BY date DESC", (chat_id,)
    ).fetchall()
    out = []
    for r in rows:
        ban = dict(r)
        ban["rights"] = json.loads(ban["rights_json"])
        out.append(ban)
    return out


# The full set of individual restrictions a ChatBannedRights can carry
# (mirrors api_tl.py's chatBannedRights, minus until_date which is stored/
# passed separately). Duplicated from the identical constant in
# __main__.py (rather than imported) to keep db.py dependency-free of the
# handler module - this list only changes if the TL schema itself does.
BANNED_RIGHT_FIELDS = (
    "view_messages", "send_messages", "send_media", "send_stickers", "send_gifs",
    "send_games", "send_inline", "embed_links", "send_polls", "change_info",
    "invite_users", "pin_messages", "manage_topics", "send_photos", "send_videos",
    "send_roundvideos", "send_audios", "send_voices", "send_docs", "send_plain",
    "edit_rank", "send_reactions",  # layer 223 / 225
)

# The full set of individual permissions a ChatAdminRights can carry
# (mirrors the TL schema field-for-field, see api_tl.py's chatAdminRights).
# Used both to normalize what we store and to build a "promote with every
# right" matrix.
ADMIN_RIGHT_FIELDS = (
    "change_info", "post_messages", "edit_messages", "delete_messages",
    "ban_users", "invite_users", "pin_messages", "add_admins", "anonymous",
    "manage_call", "other", "manage_topics", "post_stories", "edit_stories",
    "delete_stories", "manage_direct_messages",
    "manage_ranks",  # layer 223: may edit the tag (rank) of any member
)


# Sentinel for "leave the stored rank alone" (layer 223 channels.editAdmin:
# when the `rank` flag is not set the rank must stay unchanged).
KEEP_RANK = object()


def set_participant_admin_rights(
    chat_id: int, user_id: int, rights: Optional[dict], rank=None
) -> None:
    """Promote (rights is a dict of the ADMIN_RIGHT_FIELDS flags) or demote
    (rights is None / has no flags set) a chat/channel participant. This is
    the single source of truth for admin status - `is_admin` is kept as a
    derived 0/1 mirror of "admin_rights is not NULL" purely so simple
    yes/no checks (is_chat_admin, and the handful of SQL queries that
    filter on it) don't need to touch/parse the JSON column."""
    conn = get_conn()
    has_any_right = rights is not None and any(rights.get(f, False) for f in ADMIN_RIGHT_FIELDS)
    normalized = (
        json.dumps({f: bool(rights.get(f, False)) for f in ADMIN_RIGHT_FIELDS})
        if has_any_right
        else None
    )
    if rank is KEEP_RANK:
        conn.execute(
            "UPDATE chat_participants SET admin_rights = ?, is_admin = ? "
            "WHERE chat_id = ? AND user_id = ?",
            (normalized, 1 if has_any_right else 0, chat_id, user_id),
        )
    else:
        conn.execute(
            "UPDATE chat_participants SET admin_rights = ?, is_admin = ?, rank = ? "
            "WHERE chat_id = ? AND user_id = ?",
            (normalized, 1 if has_any_right else 0, rank, chat_id, user_id),
        )
    conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (chat_id,))
    conn.commit()


def set_participant_rank(chat_id: int, user_id: int, rank: Optional[str]) -> None:
    """Set/clear a member's tag (layer 223 messages.editChatParticipantRank)."""
    conn = get_conn()
    conn.execute(
        "UPDATE chat_participants SET rank = ? WHERE chat_id = ? AND user_id = ?",
        (rank or None, chat_id, user_id),
    )
    conn.execute("UPDATE chats SET version = version + 1 WHERE id = ?", (chat_id,))
    conn.commit()


def set_participant_admin(chat_id: int, user_id: int, is_admin: bool) -> None:
    """Back-compat helper: promote with every right granted, or demote."""
    rights = {f: True for f in ADMIN_RIGHT_FIELDS} if is_admin else None
    set_participant_admin_rights(chat_id, user_id, rights)


def get_participant_admin_rights(chat_id: int, user_id: int) -> Optional[dict]:
    """This participant's ChatAdminRights flags, or None if they're not an
    admin (including if they're not a member at all)."""
    conn = get_conn()
    row = conn.execute(
        "SELECT admin_rights FROM chat_participants WHERE chat_id = ? AND user_id = ?",
        (chat_id, user_id),
    ).fetchone()
    if row is None or not row["admin_rights"]:
        return None
    return json.loads(row["admin_rights"])


def is_chat_admin(chat_id: int, user_id: int) -> bool:
    conn = get_conn()
    row = conn.execute(
        "SELECT is_creator, is_admin FROM chat_participants WHERE chat_id = ? AND user_id = ?",
        (chat_id, user_id),
    ).fetchone()
    return row is not None and bool(row["is_creator"] or row["is_admin"])


def set_chat_default_banned_rights(chat_id: int, rights: dict) -> dict:
    """The restrictions that apply to every non-admin member at once
    (messages.editChatDefaultBannedRights) - e.g. "only admins can send
    messages" for a gigagroup, or "members can't invite others" for an
    ordinary group."""
    conn = get_conn()
    conn.execute(
        "UPDATE chats SET default_banned_rights = ?, version = version + 1 WHERE id = ?",
        (json.dumps(rights), chat_id),
    )
    conn.commit()
    return get_chat(chat_id)


def convert_to_gigagroup(chat_id: int) -> dict:
    """channels.convertToGigagroup: turn a megagroup into a broadcast
    group. Stays kind='megagroup' (own messages still render normally,
    not as channel posts - that's how real Telegram tells a gigagroup
    apart from a broadcast channel), but only admins may post from here
    on, enforced the same way as any other default_banned_rights."""
    conn = get_conn()
    conn.execute(
        "UPDATE chats SET gigagroup = 1, version = version + 1 WHERE id = ?", (chat_id,)
    )
    conn.commit()
    rights = {f: False for f in BANNED_RIGHT_FIELDS}
    rights["send_messages"] = True
    rights["send_media"] = True
    rights["send_plain"] = True
    return set_chat_default_banned_rights(chat_id, rights)


def get_sessions_for_user(user_id: int) -> list[str]:
    """auth_key_ids of every device currently signed in as this user - used
    to fan a server-pushed update out to all of a user's logged-in
    sessions (see Server.push_to_users in server.py), not just the one
    that triggered it. Cached (see the invalidation notes above)."""
    conn = get_conn()
    try:
        dv = conn.execute("PRAGMA data_version").fetchone()[0]
    except sqlite3.DatabaseError:
        dv = None
    if _SESS_CACHE.get("_dv") != dv:
        _SESS_CACHE.clear()
        _SESS_CACHE["_dv"] = dv
    ent = _SESS_CACHE.get(user_id)
    if ent is None:
        rows = conn.execute(
            "SELECT auth_key_id FROM sessions WHERE user_id = ?", (user_id,)
        ).fetchall()
        perm = [r["auth_key_id"] for r in rows]
        temps: list[tuple[str, int]] = []
        # Live temporary auth keys (auth.bindTempAuthKey) bound to one of those
        # permanent keys receive the same pushes.
        try:
            import velkryn.methods.db.auth_db as _auth_db

            for pk in perm:
                for r in conn.execute(
                    "SELECT temp_auth_key_id, expires_at FROM temp_auth_keys WHERE perm_auth_key_id = ?", (pk,)
                ).fetchall():
                    temps.append((r["temp_auth_key_id"], r["expires_at"]))
        except Exception:
            pass
        if len(_SESS_CACHE) > _SESS_CACHE_MAX:
            _SESS_CACHE.clear()
            _SESS_CACHE["_dv"] = dv
        ent = (perm, temps)
        # Never cache while a transaction is open: it may hold uncommitted writes to these tables, and a later
        # ROLLBACK (explicit or implicit) would leave a cache entry describing data that was never committed.
        # Committed state only; the next read after COMMIT/ROLLBACK repopulates it.
        if not conn.in_transaction:
            _SESS_CACHE[user_id] = ent
    perm, temps = ent
    keys = list(perm)
    now = int(time.time())
    for tid, exp in temps:
        if exp >= now and tid not in keys:
            keys.append(tid)
    return keys


def get_users_with_sessions() -> set[int]:
    """Every user that is signed in somewhere (used to fan out a public
    story: stories.getAllStories shows an 'everyone' story to any account,
    so the live push has to reach any account too, not only known peers)."""
    conn = get_conn()
    rows = conn.execute("SELECT DISTINCT user_id FROM sessions WHERE user_id IS NOT NULL").fetchall()
    return {r["user_id"] for r in rows}


def bump_chat_pts(chat_id: int, count: int = 1) -> int:
    """Increment this channel's pts by `count` (the pts_count of the update
    that will carry it) and return the new value. Clients check
    `local_pts + pts_count == update.pts`, so `count` must match the update's
    pts_count. Basic groups don't call this."""
    count = max(1, int(count or 1))
    conn = get_conn()
    conn.execute("UPDATE chats SET pts = pts + ? WHERE id = ?", (count, chat_id))
    conn.commit()
    return conn.execute("SELECT pts FROM chats WHERE id = ?", (chat_id,)).fetchone()["pts"]


CHANNEL_PTS_UPDATES = {
    "updateNewChannelMessage": "new",
    "updateEditChannelMessage": "edit",
    "updateDeleteChannelMessages": "delete",
    "updatePinnedChannelMessages": "pin",
    "updateChannelWebPage": "webpage",
}
CHANNEL_JOURNAL_KEEP = 20000  # events kept per channel


def _channel_update_channel_id(u) -> int | None:
    cid = getattr(u, "channel_id", None)
    if cid is not None:
        return int(cid)
    msg = getattr(u, "message", None)
    peer = getattr(msg, "peer_id", None)
    if peer is not None and getattr(peer, "_", None) == "peerChannel":
        return int(peer.channel_id)
    return None


def journal_channel_updates(obj, _depth: int = 0) -> int:
    """Record every channel pts update found in an outgoing TL object
    ('updates' / 'updatesCombined' / 'updateShort' or any result that wraps
    one in `.updates`) into channel_pts_events. Idempotent: the same event is
    seen once per recipient plus once as the RPC result. Returns the number
    of newly stored events."""
    if obj is None or _depth > 2:
        return 0
    name = getattr(obj, "_", None)
    if name in ("updates", "updatesCombined"):
        items = list(getattr(obj, "updates", None) or [])
    elif name == "updateShort":
        items = [obj.update]
    elif name in CHANNEL_PTS_UPDATES:
        items = [obj]
    else:
        inner = getattr(obj, "updates", None)
        if inner is not None and not isinstance(inner, (list, tuple)):
            return journal_channel_updates(inner, _depth + 1)
        return 0
    stored = 0
    conn = None
    for u in items:
        kind = CHANNEL_PTS_UPDATES.get(getattr(u, "_", None))
        if kind is None:
            continue
        pts = getattr(u, "pts", None)
        cnt = getattr(u, "pts_count", None)
        cid = _channel_update_channel_id(u)
        if not pts or not cnt or cid is None:
            continue
        from velkryn.tl import TL  # lazy: avoid import cycle at module load
        try:
            payload = TL.encode(u)
        except Exception:
            payload = None
        msg = getattr(u, "message", None)
        mid = getattr(msg, "id", None) if kind in ("new", "edit") else None
        if conn is None:
            conn = get_conn()
        cur = conn.execute(
            "INSERT OR IGNORE INTO channel_pts_events (channel_id, pts, pts_count, kind, message_id, payload, date) "
            "VALUES (?,?,?,?,?,?,?)",
            (cid, int(pts), int(cnt), kind, mid, payload, int(time.time())),
        )
        if cur.rowcount:
            stored += 1
            if int(pts) % 200 == 0:
                conn.execute(
                    "DELETE FROM channel_pts_events WHERE channel_id=? AND pts < ?",
                    (cid, int(pts) - CHANNEL_JOURNAL_KEEP),
                )
    if conn is not None:
        conn.commit()
    return stored


def get_channel_pts_events(channel_id: int, since_pts: int, limit: int = 0) -> list[dict]:
    conn = get_conn()
    sql = "SELECT * FROM channel_pts_events WHERE channel_id = ? AND pts > ? ORDER BY pts"
    params: list = [channel_id, since_pts]
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_global_qts() -> int:
    """Current value of the shared qts counter (see bump_global_qts) - what
    updates.getState/updates.getDifference report. 0 until the first
    qts-carrying update has ever been pushed."""
    conn = get_conn()
    row = conn.execute("SELECT qts FROM global_qts WHERE id = 1").fetchone()
    return row["qts"] if row is not None else 0


def bump_global_qts() -> int:
    """Increment and return the shared qts counter.

    This used to not exist at all: every handler that builds an
    updateChannelParticipant (channels.editAdmin/editBanned/
    messages.editChatAdmin) stamped its `qts` field with
    bump_chat_pts(chat_id) instead - that's the wrong counter twice over:
    (1) it's a per-*channel* value, so two different channels could hand
    out the exact same "qts", which is supposed to be a single ordered
    stream; (2) updates.getState/getDifference had no idea it existed and
    always reported qts=0 regardless, so a client seeding its local state
    from getState could never make sense of the qts numbers arriving on
    live updates. Every qts read/write in this project now goes through
    this pair of functions instead, so at least the two are consistent
    with each other.

    No real per-qts getDifference catch-up stream exists here (same
    documented gap as updates.getChannelDifference/getDifference above -
    there's no per-event log to replay from an old qts to the new one),
    so a client that falls behind still can't be handed the exact missed
    updateChannelParticipant events; it'll pick up the resulting state on
    its next full channel/chat fetch instead. What this fixes is that the
    *number* itself is now real, monotonic and shared with getState rather
    than actively misleading."""
    conn = get_conn()
    conn.execute(
        "INSERT INTO global_qts (id, qts) VALUES (1, 1) "
        "ON CONFLICT(id) DO UPDATE SET qts = qts + 1"
    )
    conn.commit()
    return conn.execute("SELECT qts FROM global_qts WHERE id = 1").fetchone()["qts"]


def delete_chat(chat_id: int) -> None:
    conn = get_conn()
    import velkryn.methods.db.channels_db as _channels_db

    _channels_db.purge_chat(chat_id)
    conn.execute("DELETE FROM messages WHERE to_chat_id = ?", (chat_id,))
    for table in ("chat_participants", "chat_invites", "chat_bans"):
        conn.execute(f"DELETE FROM {table} WHERE chat_id = ?", (chat_id,))
    conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
    conn.commit()


def get_chats_by_ids(chat_ids: list[int]) -> list[dict]:
    return [c for c in (get_chat(cid) for cid in chat_ids) if c is not None]


def set_chat_flags(chat_id: int, **fields) -> dict:
    """Generic setter for the simple boolean/int toggle columns on `chats`
    (signatures_enabled, forum, hidden_prehistory, slowmode_seconds) -
    channels.toggleSignatures/toggleForum/togglePreHistoryHidden/
    toggleSlowMode all just flip one column and bump `version`."""
    if not fields:
        return get_chat(chat_id)
    conn = get_conn()
    set_sql = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE chats SET {set_sql}, version = version + 1 WHERE id = ?",
        (*fields.values(), chat_id),
    )
    conn.commit()
    return get_chat(chat_id)


def get_admined_public_channels(user_id: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT c.id FROM chats c
        JOIN chat_participants cp ON cp.chat_id = c.id AND cp.user_id = ?
        WHERE c.kind IN ('megagroup', 'broadcast')
          AND c.username IS NOT NULL
          AND (cp.is_creator = 1 OR cp.is_admin = 1)
        """,
        (user_id,),
    ).fetchall()
    return get_chats_by_ids([r["id"] for r in rows])


def get_channels_for_posting_stories(user_id: int) -> list[dict]:
    """stories.getChatsToSend: broadcast channels this user can post a
    channel story to - channels they created, or where they're an admin
    with the post_stories right. Megagroups aren't included; channel
    stories are a broadcast-channel-only feature in real Telegram."""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT c.id, cp.is_creator, cp.is_admin, cp.admin_rights
        FROM chats c
        JOIN chat_participants cp ON cp.chat_id = c.id AND cp.user_id = ?
        WHERE c.kind = 'broadcast'
        """,
        (user_id,),
    ).fetchall()
    ids = []
    for r in rows:
        if r["is_creator"]:
            ids.append(r["id"])
        elif r["is_admin"]:
            rights = json.loads(r["admin_rights"]) if r["admin_rights"] else None
            if rights is None or rights.get("post_stories"):
                ids.append(r["id"])
    return get_chats_by_ids(ids)


def message_hidden_for_user(user_id: int, row: dict) -> bool:
    """True if `row` belongs to a dialog the user deleted / left / cleared
    (cleared_up_to watermark, or no longer a chat member). Used by
    updates.getDifference so the pts-journal replay doesn't bring back
    dialogs the user already removed."""
    conn = get_conn()
    if row.get("to_chat_id"):
        cid = row["to_chat_id"]
        if not is_chat_member(cid, user_id):
            return True
        kind, pid = "chat", cid
    else:
        a, b = row.get("from_user_id"), row.get("to_user_id")
        if a is None or b is None:
            return False
        kind, pid = "user", (b if a == user_id else a)
    r = conn.execute(
        "SELECT cleared_up_to FROM dialog_state WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
        (user_id, kind, pid),
    ).fetchone()
    return bool(r) and row["id"] <= r["cleared_up_to"]


def get_user_chats(user_id: int) -> list[dict]:
    """Every chat this user is currently a participant of that still has
    visible history for them, newest last message first, along with the id
    of that last message.

    Messages cleared via messages.deleteHistory (see dialog_state/
    clear_dialog_history) don't count - if that clears everything, the
    chat drops out of this list entirely (same "hidden until new activity"
    behaviour as get_dialogs, and the other half of the actual fix: without
    this, remaining a chat_participants row was enough for the group to
    keep showing up in messages.getDialogs even after being "deleted" from
    the chat list, since deleting never touched membership)."""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT c.id AS chat_id,
               COALESCE(MAX(m.id), 0) AS last_message_id
        FROM chats c
        JOIN chat_participants cp ON cp.chat_id = c.id AND cp.user_id = ?
        LEFT JOIN messages m
               ON m.to_chat_id = c.id
              AND m.id > COALESCE(
                    (SELECT ds.cleared_up_to FROM dialog_state ds
                     WHERE ds.user_id = ? AND ds.peer_kind = 'chat' AND ds.peer_id = c.id),
                    0
                  )
        WHERE c.migrated_to_id IS NULL
        GROUP BY c.id
        HAVING last_message_id > 0
        ORDER BY last_message_id DESC
        """,
        (user_id, user_id),
    ).fetchall()
    return [dict(r) for r in rows]


# "send as" identity (a chat id) for the message being stored; set by velkryn/methods/messages/send_as.py around a send handler
SEND_AS: contextvars.ContextVar = contextvars.ContextVar("send_as_chat_id", default=None)


def send_chat_message(
    from_user_id: int,
    chat_id: int,
    text: str,
    entities: list | None = None,
    media: dict | None = None,
    media_kind: str | None = None,
    grouped_id: int | None = None,
    random_id: int | None = None,
) -> dict:
    conn = get_conn()
    date = int(time.time())
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_chat_id, text, entities, media, media_kind, grouped_id, random_id, date, "
        "send_as_chat_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            from_user_id, chat_id, text, json.dumps(entities) if entities else None,
            json.dumps(media) if media else None, media_kind if media else None,
            grouped_id, random_id, date, SEND_AS.get(),
        ),
    )
    conn.commit()
    return {"id": cur.lastrowid, "date": date}


def add_chat_service_message(from_user_id: int, chat_id: int, action_type: str, action_data: dict) -> dict:
    """Log a service event (chat created / title changed / member added or
    removed) as a message row so it shows up in history alongside regular
    messages, the same way real Telegram groups do."""
    conn = get_conn()
    date = int(time.time())
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_chat_id, text, action_type, action_data, date) "
        "VALUES (?, ?, '', ?, ?, ?)",
        (from_user_id, chat_id, action_type, json.dumps(action_data), date),
    )
    conn.commit()
    return {"id": cur.lastrowid, "date": date}


def get_chat_history(
    chat_id: int,
    limit: int = 100,
    offset_id: int = 0,
    add_offset: int = 0,
    min_id: int = 0,
    max_id: int = 0,
) -> list[dict]:
    conn = get_conn()
    where_sql = "to_chat_id = ?"
    where_params = [chat_id]
    return _fetch_history_window(conn, where_sql, where_params, limit, offset_id, add_offset, min_id, max_id)


def save_auth_key(auth_key_id: str, auth_key: bytes) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO auth_keys (auth_key_id, auth_key) VALUES (?, ?) "
        "ON CONFLICT(auth_key_id) DO UPDATE SET auth_key = excluded.auth_key",
        (auth_key_id, auth_key),
    )
    conn.commit()


def delete_auth_key(auth_key_id: str) -> None:
    """Forget an auth key for good (MTProto destroy_auth_key)."""
    conn = get_conn()
    conn.execute("DELETE FROM auth_keys WHERE auth_key_id = ?", (auth_key_id,))
    conn.commit()


def load_auth_key(auth_key_id: str) -> Optional[bytes]:
    conn = get_conn()
    row = conn.execute(
        "SELECT auth_key FROM auth_keys WHERE auth_key_id = ?", (auth_key_id,)
    ).fetchone()
    return row["auth_key"] if row else None


# --- file uploads (for avatars) ------------------------------------------

def save_file_part(file_id: int, part: int, data: bytes) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO file_parts (file_id, part, data) VALUES (?, ?, ?) "
        "ON CONFLICT(file_id, part) DO UPDATE SET data = excluded.data",
        (file_id, part, data),
    )
    conn.commit()


def assemble_file(file_id: int) -> bytes:
    conn = get_conn()
    rows = conn.execute(
        "SELECT data FROM file_parts WHERE file_id = ? ORDER BY part ASC", (file_id,)
    ).fetchall()
    conn.execute("DELETE FROM file_parts WHERE file_id = ?", (file_id,))
    conn.execute("DELETE FROM file_part_meta WHERE file_id = ?", (file_id,))
    conn.commit()
    return b"".join(r["data"] for r in rows)


# --- media files (photos / documents attached to messages) ----------------

_MEDIA_INFO_COLS = (
    "id, kind, owner_id, access_hash, mime_type, size, w, h, file_name, attributes, "
    "(thumb IS NOT NULL) AS has_thumb, thumb_w, thumb_h, LENGTH(thumb) AS thumb_size, date"
)


def _attrs_dumps(attributes: list) -> str:
    """JSON for DocumentAttribute dicts. Some carry raw bytes (a voice
    message's `waveform`), which plain json.dumps rejects."""
    import base64

    def default(o):
        if isinstance(o, (bytes, bytearray, memoryview)):
            return {"__bytes__": base64.b64encode(bytes(o)).decode("ascii")}
        raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")

    return json.dumps(attributes, default=default)


def _attrs_loads(raw: str) -> list:
    import base64

    def hook(d):
        if len(d) == 1 and "__bytes__" in d:
            return base64.b64decode(d["__bytes__"])
        return d

    return json.loads(raw, object_hook=hook)


def add_media_file(
    kind: str,
    owner_id: int | None,
    mime_type: str,
    data: bytes,
    w: int = 0,
    h: int = 0,
    file_name: str | None = None,
    attributes: list | None = None,
    thumb: bytes | None = None,
    thumb_w: int = 0,
    thumb_h: int = 0,
    fixed_id: int | None = None,
    fixed_access_hash: int | None = None,
) -> dict:
    """Store an uploaded photo ("photo") or document ("document") and
    return its info row (without the blobs). Ids are drawn from the same
    random space stories/avatars already use for photo ids so they never
    collide with a users.photo_id or a story's media_id."""
    conn = get_conn()
    date = int(time.time())
    if fixed_id is not None:
        # Content-addressed assets (imported chat-theme wallpapers): the same content always gets the same
        # id / access_hash, so re-importing never orphans an id a client has already cached.
        conn.execute("DELETE FROM media_files WHERE id = ?", (fixed_id,))
        if _MEDIA_CACHE is not None:
            for k in ((fixed_id, False), (fixed_id, True)):
                old = _MEDIA_CACHE.pop(k, None)
                if old is not None:
                    global _MEDIA_CACHE_BYTES
                    _MEDIA_CACHE_BYTES -= len(old)
    for _ in range(10):
        media_id = fixed_id if fixed_id is not None else secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
        access_hash = fixed_access_hash if fixed_access_hash is not None else secrets.randbits(62)
        try:
            conn.execute(
                "INSERT INTO media_files (id, kind, owner_id, access_hash, mime_type, size, w, h, "
                "file_name, attributes, data, thumb, thumb_w, thumb_h, date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    media_id, kind, owner_id, access_hash, mime_type, len(data), w, h, file_name,
                    _attrs_dumps(attributes) if attributes else None, data, thumb or None,
                    thumb_w if thumb else 0, thumb_h if thumb else 0, date,
                ),
            )
            break
        except sqlite3.IntegrityError:
            continue
    else:
        raise RuntimeError("could not allocate a media id")
    conn.commit()
    return get_media_file(media_id)


def get_media_file(media_id: int):
    """Metadata of an uploaded photo/document (no blobs - see
    get_media_data for the bytes)."""
    conn = get_conn()
    row = conn.execute(
        f"SELECT {_MEDIA_INFO_COLS} FROM media_files WHERE id = ?", (media_id,)
    ).fetchone()
    if row is None:
        return None
    info = dict(row)
    info["has_thumb"] = bool(info["has_thumb"])
    info["attributes"] = _attrs_loads(info["attributes"]) if info["attributes"] else []
    return info


_MEDIA_CACHE: "OrderedDict[tuple[int, bool], bytes | None]" = None  # set below
_MEDIA_CACHE_BYTES = 0
_MEDIA_CACHE_LIMIT = 96 * 1024 * 1024
_MEDIA_CACHE_ITEM_LIMIT = 24 * 1024 * 1024


def get_media_data(media_id: int, thumb: bool = False):
    """Whole blob (data, or the thumbnail if thumb=True) for a stored
    media file, or None if it (or the thumbnail) doesn't exist. Same
    "hand back the full bytes, let the caller slice by offset/limit"
    pattern resolve_avatar_bytes already uses for avatars/story photos.

    upload.getFile asks for a file chunk by chunk (and Android fetches many files at once, e.g. the
    wallpapers of every chat theme), so recently used blobs are kept in a small in-memory LRU instead of
    re-reading the whole row from sqlite for every 64 KB chunk.  Media rows are immutable per id."""
    global _MEDIA_CACHE, _MEDIA_CACHE_BYTES
    from collections import OrderedDict
    if _MEDIA_CACHE is None:
        _MEDIA_CACHE = OrderedDict()
    key = (media_id, bool(thumb))
    if key in _MEDIA_CACHE:
        _MEDIA_CACHE.move_to_end(key)
        return _MEDIA_CACHE[key]
    conn = get_conn()
    col = "thumb" if thumb else "data"
    row = conn.execute(
        f"SELECT {col} AS b FROM media_files WHERE id = ?", (media_id,)
    ).fetchone()
    if row is None:
        return None
    blob = row["b"]
    if blob is not None and len(blob) <= _MEDIA_CACHE_ITEM_LIMIT:
        blob = bytes(blob)
        _MEDIA_CACHE[key] = blob
        _MEDIA_CACHE_BYTES += len(blob)
        while _MEDIA_CACHE_BYTES > _MEDIA_CACHE_LIMIT and len(_MEDIA_CACHE) > 1:
            _, old = _MEDIA_CACHE.popitem(last=False)
            _MEDIA_CACHE_BYTES -= len(old or b"")
    return blob


# --- stories ---------------------------------------------------------------
#
# Photo-only "stories" (see the schema comment in init_db for why video
# isn't supported). Story ids are per-owner (peer_id, story_id) just like
# real Telegram, NOT drawn from the shared users/chats id_sequence.
#
# Privacy is modeled as (privacy_type, privacy_user_ids) where the *meaning*
# of the id list depends on the type - this mirrors what every real client
# actually sends (one base rule plus an optional per-user exception list),
# simplified to a single base rule instead of an arbitrary rule chain:
#   - privacy_type == "selected":  privacy_user_ids is the ALLOW list
#                                   (only these users, besides the owner,
#                                   can see the story)
#   - privacy_type in ("everyone", "contacts", "close_friends"):
#                                   privacy_user_ids is an EXCLUDE list
#                                   layered on top of that base audience
#   - privacy_type == "nobody":    only the owner can see it (used for
#                                   stories kept solely in the archive)
#
# "contacts" has no dedicated phonebook in this project (see
# contacts.getContacts in __main__.py) - it reuses
# get_known_peer_user_ids(owner), i.e. anyone the owner has DMed or shares
# a group with. "close_friends" is treated the same way (no separate close
# friends list is modeled) - see can_view_story below.


def _next_story_id(conn, peer_id: int) -> int:
    row = conn.execute(
        "SELECT next_id FROM story_next_id WHERE peer_id = ?", (peer_id,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO story_next_id (peer_id, next_id) VALUES (?, 2)", (peer_id,)
        )
        return 1
    conn.execute(
        "UPDATE story_next_id SET next_id = next_id + 1 WHERE peer_id = ?", (peer_id,)
    )
    return row["next_id"]


def add_story_media(media_id: int, data: bytes, w: int, h: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO story_media (id, data, w, h, date) VALUES (?, ?, ?, ?, ?)",
        (media_id, data, w, h, int(time.time())),
    )
    conn.commit()


def get_story_media(media_id: int) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute("SELECT * FROM story_media WHERE id = ?", (media_id,)).fetchone()
    return dict(row) if row is not None else None


def create_story(
    peer_id: int,
    media_id: int,
    caption: str,
    entities: Optional[list],
    privacy_type: str,
    privacy_user_ids: Optional[list[int]],
    pinned: bool,
    noforwards: bool,
    period: int,
) -> dict:
    conn = get_conn()
    if not _STORY_FK_MIGRATED:
        _migrate_story_peer_fk(conn)
    story_id = _next_story_id(conn, peer_id)
    now = int(time.time())
    expire_date = now + max(int(period or 86400), 1)
    conn.execute(
        "INSERT INTO stories (peer_id, story_id, media_id, caption, entities, "
        "privacy_type, privacy_user_ids, pinned, noforwards, edited, views_count, "
        "date, expire_date, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 0)",
        (
            peer_id,
            story_id,
            media_id,
            caption or "",
            json.dumps(entities) if entities else None,
            privacy_type,
            json.dumps(privacy_user_ids) if privacy_user_ids else None,
            1 if pinned else 0,
            1 if noforwards else 0,
            now,
            expire_date,
        ),
    )
    conn.commit()
    return get_story(peer_id, story_id, include_deleted=True)


def get_story(peer_id: int, story_id: int, include_deleted: bool = False) -> Optional[dict]:
    conn = get_conn()
    where = "peer_id = ? AND story_id = ?"
    if not include_deleted:
        where += " AND deleted = 0"
    row = conn.execute(f"SELECT * FROM stories WHERE {where}", (peer_id, story_id)).fetchone()
    return dict(row) if row is not None else None


def get_stories_by_ids(peer_id: int, ids: list[int]) -> dict[int, dict]:
    """id -> row (deleted ones included, so the caller can tell a
    never-existed id apart from a deleted one if it ever needs to)."""
    if not ids:
        return {}
    conn = get_conn()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM stories WHERE peer_id = ? AND story_id IN ({placeholders})",
        (peer_id, *ids),
    ).fetchall()
    return {r["story_id"]: dict(r) for r in rows}


def get_active_stories(peer_id: int) -> list[dict]:
    """Non-expired, non-deleted stories for `peer_id`, oldest first (the
    order they're shown in the story-viewer bar)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM stories WHERE peer_id = ? AND deleted = 0 AND expire_date > ? "
        "ORDER BY story_id ASC",
        (peer_id, int(time.time())),
    ).fetchall()
    return [dict(r) for r in rows]


def get_pinned_stories(peer_id: int, offset_id: int, limit: int) -> list[dict]:
    """Stories kept on the profile past their 24h expiry
    (stories.togglePinned) - visible regardless of expire_date, paginated
    by story_id like get_user_photos above. Any stories promoted to the
    top row (stories.togglePinnedToTop) sort first, in the order they
    were pinned-to-top; everything else follows, newest first."""
    conn = get_conn()
    where = "peer_id = ? AND deleted = 0 AND pinned = 1"
    params: list = [peer_id]
    if offset_id and offset_id > 0:
        where += " AND story_id < ?"
        params.append(offset_id)
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM stories WHERE {where} "
        "ORDER BY (pinned_to_top_pos IS NULL), pinned_to_top_pos ASC, story_id DESC LIMIT ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def get_profile_stories(peer_id: int, offset_id: int = 0, limit: int = 20) -> list[dict]:
    """Everything the profile's "Posts" list should show for `peer_id`:
    the stories kept on the profile (pinned, any age) AND the currently
    active ones that were not pinned. Real Telegram lists only the pinned
    ones there, but then a fresh story is reachable solely through the
    avatar ring - here the list must show it too (it is the only way to
    open a story "through the list"). Pinned-to-top first, then newest
    first. No visibility filtering - the caller applies can_view_story
    BEFORE paging (filtering a page afterwards loses/short-counts pages)."""
    conn = get_conn()
    where = "peer_id = ? AND deleted = 0 AND (pinned = 1 OR expire_date > ?)"
    params: list = [peer_id, int(time.time())]
    if offset_id and offset_id > 0:
        where += " AND story_id < ?"
        params.append(offset_id)
    rows = conn.execute(
        f"SELECT * FROM stories WHERE {where} "
        "ORDER BY (pinned_to_top_pos IS NULL), pinned_to_top_pos ASC, story_id DESC",
        params,
    ).fetchall()
    result = [dict(r) for r in rows]
    return result[:limit] if limit else result


def get_pinned_to_top(peer_id: int) -> list[int]:
    """The current stories.togglePinnedToTop selection for this peer, in
    display order - for storyItem's `pinned_to_top` field."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT story_id FROM stories WHERE peer_id = ? AND deleted = 0 "
        "AND pinned_to_top_pos IS NOT NULL ORDER BY pinned_to_top_pos ASC",
        (peer_id,),
    ).fetchall()
    return [r["story_id"] for r in rows]


def set_pinned_to_top(peer_id: int, ids: list[int]) -> None:
    """stories.togglePinnedToTop: replace the peer's "always show these
    first" selection with `ids`, in that order. An empty list clears it
    back to the default (newest-pinned-first)."""
    conn = get_conn()
    conn.execute("UPDATE stories SET pinned_to_top_pos = NULL WHERE peer_id = ?", (peer_id,))
    for pos, story_id in enumerate(ids, start=1):
        conn.execute(
            "UPDATE stories SET pinned_to_top_pos = ? WHERE peer_id = ? AND story_id = ?",
            (pos, peer_id, story_id),
        )
    conn.commit()


def get_stories_archive(peer_id: int, offset_id: int, limit: int) -> list[dict]:
    """Every story the owner has ever posted (expired or not, pinned or
    not) - only ever shown to the owner themself (stories.getStoriesArchive)."""
    conn = get_conn()
    where = "peer_id = ? AND deleted = 0"
    params: list = [peer_id]
    if offset_id and offset_id > 0:
        where += " AND story_id < ?"
        params.append(offset_id)
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM stories WHERE {where} ORDER BY story_id DESC LIMIT ?", params
    ).fetchall()
    return [dict(r) for r in rows]


def edit_story(
    peer_id: int,
    story_id: int,
    *,
    media_id: int = None,
    caption: str = None,
    entities: Optional[list] = None,
    entities_set: bool = False,
    privacy_type: str = None,
    privacy_user_ids: Optional[list[int]] = None,
) -> Optional[dict]:
    story = get_story(peer_id, story_id)
    if story is None:
        return None
    conn = get_conn()
    if media_id is not None:
        conn.execute(
            "UPDATE stories SET media_id = ? WHERE peer_id = ? AND story_id = ?",
            (media_id, peer_id, story_id),
        )
    if caption is not None:
        conn.execute(
            "UPDATE stories SET caption = ? WHERE peer_id = ? AND story_id = ?",
            (caption, peer_id, story_id),
        )
    if entities_set:
        conn.execute(
            "UPDATE stories SET entities = ? WHERE peer_id = ? AND story_id = ?",
            (json.dumps(entities) if entities else None, peer_id, story_id),
        )
    if privacy_type is not None:
        conn.execute(
            "UPDATE stories SET privacy_type = ?, privacy_user_ids = ? "
            "WHERE peer_id = ? AND story_id = ?",
            (
                privacy_type,
                json.dumps(privacy_user_ids) if privacy_user_ids else None,
                peer_id,
                story_id,
            ),
        )
    conn.execute(
        "UPDATE stories SET edited = 1 WHERE peer_id = ? AND story_id = ?", (peer_id, story_id)
    )
    conn.commit()
    return get_story(peer_id, story_id)


def delete_stories(peer_id: int, ids: list[int]) -> list[int]:
    conn = get_conn()
    deleted = []
    for story_id in ids:
        row = conn.execute(
            "SELECT story_id FROM stories WHERE peer_id = ? AND story_id = ? AND deleted = 0",
            (peer_id, story_id),
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE stories SET deleted = 1 WHERE peer_id = ? AND story_id = ?",
                (peer_id, story_id),
            )
            deleted.append(story_id)
    conn.commit()
    return deleted


def toggle_pinned_stories(peer_id: int, ids: list[int], pinned: bool) -> list[int]:
    conn = get_conn()
    updated = []
    for story_id in ids:
        row = conn.execute(
            "SELECT story_id FROM stories WHERE peer_id = ? AND story_id = ? AND deleted = 0",
            (peer_id, story_id),
        ).fetchone()
        if row is not None:
            conn.execute(
                "UPDATE stories SET pinned = ? WHERE peer_id = ? AND story_id = ?",
                (1 if pinned else 0, peer_id, story_id),
            )
            updated.append(story_id)
    conn.commit()
    return updated


def can_view_story(story: dict, viewer_id: int) -> bool:
    """Whether `viewer_id` is allowed to see `story` (owned by
    story['peer_id']) - see the module-level comment above for the
    privacy model this implements."""
    owner_id = story["peer_id"]
    if viewer_id == owner_id:
        return True
    ptype = story["privacy_type"]
    if owner_id < 0:
        # channel story (stored under -channel_id): visible to everyone who can
        # see the channel; "nobody" (archive-only) stays with the channel's admins
        if ptype != "nobody":
            return True
        ch = get_chat(-owner_id)
        return bool(ch and (ch["creator_id"] == viewer_id or is_chat_admin(ch["id"], viewer_id)))
    if ptype == "nobody":
        return False
    conn = get_conn()
    # "Hide my stories from" list (contacts.block my_stories_from) and full blocks.
    if conn.execute(
        "SELECT 1 FROM blocked_stories WHERE user_id = ? AND peer_id = ?", (owner_id, viewer_id)
    ).fetchone() is not None or is_blocked(owner_id, viewer_id):
        return False
    ids = json.loads(story["privacy_user_ids"]) if story.get("privacy_user_ids") else []
    if ptype == "selected":
        return viewer_id in ids
    if ptype == "close_friends":
        if conn.execute(
            "SELECT 1 FROM close_friends WHERE owner_id = ? AND user_id = ?", (owner_id, viewer_id)
        ).fetchone() is None:
            return False
        return viewer_id not in ids
    if ptype == "contacts":
        if not are_contacts(owner_id, viewer_id):
            return False
        return viewer_id not in ids
    # "everyone"
    return viewer_id not in ids


def get_peers_with_stories_for_viewer(viewer_id: int) -> list[int]:
    """Every user id (the viewer's own included, if they have an active
    story themselves) with at least one currently-active story visible to
    `viewer_id`, for stories.getAllStories."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT DISTINCT peer_id FROM stories WHERE deleted = 0 AND expire_date > ?",
        (int(time.time()),),
    ).fetchall()
    result = []
    for r in rows:
        owner_id = r["peer_id"]
        if owner_id == viewer_id or any(
            can_view_story(s, viewer_id) for s in get_active_stories(owner_id)
        ):
            result.append(owner_id)
    return result


def record_story_view(peer_id: int, story_id: int, viewer_id: int) -> bool:
    """Record `viewer_id` having opened this story. Returns True the
    first time (and bumps the view counter); False on a repeat view."""
    conn = get_conn()
    existing = conn.execute(
        "SELECT 1 FROM story_views WHERE peer_id = ? AND story_id = ? AND viewer_id = ?",
        (peer_id, story_id, viewer_id),
    ).fetchone()
    if existing is not None:
        return False
    conn.execute(
        "INSERT INTO story_views (peer_id, story_id, viewer_id, date) VALUES (?, ?, ?, ?)",
        (peer_id, story_id, viewer_id, int(time.time())),
    )
    conn.execute(
        "UPDATE stories SET views_count = views_count + 1 WHERE peer_id = ? AND story_id = ?",
        (peer_id, story_id),
    )
    conn.commit()
    return True


def get_story_view_count(peer_id: int, story_id: int) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT views_count FROM stories WHERE peer_id = ? AND story_id = ?", (peer_id, story_id)
    ).fetchone()
    return row["views_count"] if row is not None else 0


def get_story_viewers(peer_id: int, story_id: int, offset: int, limit: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT viewer_id, date FROM story_views WHERE peer_id = ? AND story_id = ? "
        "ORDER BY date DESC LIMIT ? OFFSET ?",
        (peer_id, story_id, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


# --- story reactions (stories.sendReaction / getStoryReactionsList) -----
# `reaction` is always the small JSON dict built by reaction_from_tl in
# __main__.py ({"type": "emoji", "emoticon": ...} or {"type": "custom",
# "document_id": ...}), serialized with json.dumps using the same key
# order every time, so it can also be matched with a plain TEXT equality
# filter (see reaction_filter below) without needing sqlite's json1
# extension.

def set_story_reaction(peer_id: int, story_id: int, user_id: int, reaction: Optional[dict]) -> None:
    """Set (or, if `reaction` is None - i.e. the client sent reactionEmpty
    - clear) `user_id`'s reaction to this story. A user has at most one
    reaction per story, like real Telegram."""
    conn = get_conn()
    if reaction is None:
        conn.execute(
            "DELETE FROM story_reactions WHERE peer_id = ? AND story_id = ? AND user_id = ?",
            (peer_id, story_id, user_id),
        )
    else:
        conn.execute(
            "INSERT INTO story_reactions (peer_id, story_id, user_id, reaction, date) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(peer_id, story_id, user_id) "
            "DO UPDATE SET reaction = excluded.reaction, date = excluded.date",
            (peer_id, story_id, user_id, json.dumps(reaction), int(time.time())),
        )
    conn.commit()


def get_story_reaction(peer_id: int, story_id: int, user_id: int) -> Optional[dict]:
    """`user_id`'s own reaction to this story, or None - storyItem's
    `sent_reaction` field."""
    conn = get_conn()
    row = conn.execute(
        "SELECT reaction FROM story_reactions WHERE peer_id = ? AND story_id = ? AND user_id = ?",
        (peer_id, story_id, user_id),
    ).fetchone()
    return json.loads(row["reaction"]) if row is not None else None


def get_story_reaction_counts(peer_id: int, story_id: int) -> list[tuple[dict, int]]:
    """(reaction, count) pairs for this story, most common first -
    storyViews.reactions, shown only to the story's own owner."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT reaction, COUNT(*) AS c FROM story_reactions "
        "WHERE peer_id = ? AND story_id = ? GROUP BY reaction ORDER BY c DESC",
        (peer_id, story_id),
    ).fetchall()
    return [(json.loads(r["reaction"]), r["c"]) for r in rows]


def get_story_reaction_total(peer_id: int, story_id: int, reaction: Optional[dict] = None) -> int:
    conn = get_conn()
    where = "peer_id = ? AND story_id = ?"
    params: list = [peer_id, story_id]
    if reaction is not None:
        where += " AND reaction = ?"
        params.append(json.dumps(reaction))
    row = conn.execute(f"SELECT COUNT(*) AS c FROM story_reactions WHERE {where}", params).fetchone()
    return row["c"] if row is not None else 0


def get_story_reactions_list(
    peer_id: int, story_id: int, offset: int, limit: int, reaction: Optional[dict] = None
) -> list[dict]:
    """Reactions on this story, newest first - stories.getStoryReactionsList.
    `reaction` optionally restricts to just that one reaction, matching
    the request's own `reaction` filter field."""
    conn = get_conn()
    where = "peer_id = ? AND story_id = ?"
    params: list = [peer_id, story_id]
    if reaction is not None:
        where += " AND reaction = ?"
        params.append(json.dumps(reaction))
    params += [limit, offset]
    rows = conn.execute(
        f"SELECT * FROM story_reactions WHERE {where} ORDER BY date DESC LIMIT ? OFFSET ?",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


# --- stories.searchPosts -------------------------------------------------

def search_stories(
    hashtag: Optional[str], peer_id: Optional[int], offset: str, limit: int
) -> list[dict]:
    """Stories whose caption contains `#hashtag` (case-insensitive),
    optionally restricted to one peer - stories.searchPosts. Scoped to
    stories that are still publicly visible on a profile (active right
    now, or kept pinned past expiry) same as what a client could actually
    browse to from that profile; privacy (can_view_story) is applied by
    the caller since that decision belongs with the rest of the story
    privacy model in __main__.py, not here.

    `offset` is an opaque "date:peer_id:story_id" cursor (this project's
    own encoding - real Telegram's is opaque to clients too) into the
    global date-descending order, empty string for the first page. Like
    messages.searchGlobal elsewhere in this project, pagination is a
    simple keyset scan with no separate covering index, which is fine at
    this project's scale but isn't the real offset_rate-based ranking a
    production server would use."""
    conn = get_conn()
    where = ["deleted = 0", "(expire_date > ? OR pinned = 1)"]
    params: list = [int(time.time())]
    if peer_id is not None:
        where.append("peer_id = ?")
        params.append(peer_id)
    if hashtag:
        where.append("caption LIKE ? ESCAPE '\\'")
        escaped = hashtag.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%#{escaped}%")
    if offset:
        try:
            off_date_s, off_peer_s, off_story_s = offset.split(":")
            off_date, off_peer, off_story = int(off_date_s), int(off_peer_s), int(off_story_s)
            where.append(
                "(date < ? OR (date = ? AND (peer_id < ? OR (peer_id = ? AND story_id < ?))))"
            )
            params += [off_date, off_date, off_peer, off_peer, off_story]
        except ValueError:
            pass
    params.append(limit)
    sql = (
        f"SELECT * FROM stories WHERE {' AND '.join(where)} "
        "ORDER BY date DESC, peer_id DESC, story_id DESC LIMIT ?"
    )
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def mark_stories_read(viewer_id: int, peer_id: int, max_id: int) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO story_read_state (user_id, peer_id, max_id) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, peer_id) DO UPDATE SET max_id = MAX(max_id, excluded.max_id)",
        (viewer_id, peer_id, max_id),
    )
    conn.commit()


def get_story_read_max(viewer_id: int, peer_id: int) -> int:
    conn = get_conn()
    row = conn.execute(
        "SELECT max_id FROM story_read_state WHERE user_id = ? AND peer_id = ?",
        (viewer_id, peer_id),
    ).fetchone()
    return row["max_id"] if row is not None else 0


def set_peer_stories_hidden(user_id: int, peer_id: int, hidden: bool) -> None:
    conn = get_conn()
    if hidden:
        conn.execute(
            "INSERT OR IGNORE INTO story_peer_hidden (user_id, peer_id) VALUES (?, ?)",
            (user_id, peer_id),
        )
    else:
        conn.execute(
            "DELETE FROM story_peer_hidden WHERE user_id = ? AND peer_id = ?",
            (user_id, peer_id),
        )
    conn.commit()


def is_peer_stories_hidden(user_id: int, peer_id: int) -> bool:
    conn = get_conn()
    row = conn.execute(
        "SELECT 1 FROM story_peer_hidden WHERE user_id = ? AND peer_id = ?",
        (user_id, peer_id),
    ).fetchone()
    return row is not None


# --- story albums ---------------------------------------------------------
# See the CREATE TABLE comment above for story_albums/story_album_items.
# Every function here is scoped to a single peer_id (album ids, like story
# ids, are only unique per-owner) and only ever touched by that peer's own
# client - stories.getAlbumStories is the one exception that a *viewer*
# also calls, which is why it goes through get_stories_by_ids (privacy
# filtering happens in __main__.py, same as every other stories.* reader).


def _next_album_id(conn, peer_id: int) -> int:
    row = conn.execute(
        "SELECT next_id FROM story_album_next_id WHERE peer_id = ?", (peer_id,)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO story_album_next_id (peer_id, next_id) VALUES (?, 2)", (peer_id,)
        )
        return 1
    conn.execute(
        "UPDATE story_album_next_id SET next_id = next_id + 1 WHERE peer_id = ?", (peer_id,)
    )
    return row["next_id"]


def create_album(peer_id: int, title: str, story_ids: list[int]) -> dict:
    """stories.createAlbum: a new album for peer_id, seeded with whichever
    of `story_ids` belong to an existing, non-deleted story of theirs (an
    id that doesn't is silently dropped, same as edit_story/
    toggle_pinned_stories do for unknown story ids elsewhere in this
    module), in the order given."""
    conn = get_conn()
    album_id = _next_album_id(conn, peer_id)
    max_pos = conn.execute(
        "SELECT COALESCE(MAX(position), -1) AS m FROM story_albums WHERE peer_id = ?", (peer_id,)
    ).fetchone()["m"]
    conn.execute(
        "INSERT INTO story_albums (peer_id, album_id, title, position) VALUES (?, ?, ?, ?)",
        (peer_id, album_id, title, max_pos + 1),
    )
    pos = 0
    for story_id in story_ids:
        exists = conn.execute(
            "SELECT 1 FROM stories WHERE peer_id = ? AND story_id = ? AND deleted = 0",
            (peer_id, story_id),
        ).fetchone()
        if exists is None:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO story_album_items (peer_id, album_id, story_id, position) "
            "VALUES (?, ?, ?, ?)",
            (peer_id, album_id, story_id, pos),
        )
        pos += 1
    conn.commit()
    return get_album(peer_id, album_id)


def get_album(peer_id: int, album_id: int) -> Optional[dict]:
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM story_albums WHERE peer_id = ? AND album_id = ?", (peer_id, album_id)
    ).fetchone()
    return dict(row) if row is not None else None


def get_albums(peer_id: int) -> list[dict]:
    """stories.getAlbums, in the order stories.reorderAlbums last left
    them (creation order if that's never been called)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM story_albums WHERE peer_id = ? ORDER BY position ASC", (peer_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_story_albums(peer_id: int, story_id: int) -> list[int]:
    """Which albums (if any) this story of peer_id's has been added to -
    the reverse lookup of get_album_story_ids, for storyItem.albums."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT album_id FROM story_album_items WHERE peer_id = ? AND story_id = ? "
        "ORDER BY album_id ASC",
        (peer_id, story_id),
    ).fetchall()
    return [r["album_id"] for r in rows]


def get_album_story_ids(peer_id: int, album_id: int) -> list[int]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT story_id FROM story_album_items WHERE peer_id = ? AND album_id = ? "
        "ORDER BY position ASC",
        (peer_id, album_id),
    ).fetchall()
    return [r["story_id"] for r in rows]


def get_album_stories(peer_id: int, album_id: int, offset: int, limit: int) -> list[dict]:
    """stories.getAlbumStories: a page of this album's stories in album
    order. Unlike get_pinned_stories/get_stories_archive above, this
    method's `offset`/`limit` TL params are a plain position index/count
    into the album, not an offset_id cursor - so this just slices the
    already-ordered id list instead of using SQL LIMIT/OFFSET on story_id."""
    ids = get_album_story_ids(peer_id, album_id)
    page_ids = ids[offset : offset + limit] if limit else ids[offset:]
    by_id = get_stories_by_ids(peer_id, page_ids)
    return [by_id[sid] for sid in page_ids if sid in by_id]


def update_album(
    peer_id: int,
    album_id: int,
    title: Optional[str] = None,
    delete_story_ids: Optional[list[int]] = None,
    add_story_ids: Optional[list[int]] = None,
    order: Optional[list[int]] = None,
) -> Optional[dict]:
    """stories.updateAlbum. Returns None if there's no such album. The
    four ops are applied in the same order a real client sends them -
    delete, then add, then explicit reorder - so a request that both
    drops and re-adds an id, or reorders right after adding, behaves the
    way it looks like it should from the params alone."""
    conn = get_conn()
    if get_album(peer_id, album_id) is None:
        return None
    if title is not None:
        conn.execute(
            "UPDATE story_albums SET title = ? WHERE peer_id = ? AND album_id = ?",
            (title, peer_id, album_id),
        )
    if delete_story_ids:
        placeholders = ",".join("?" for _ in delete_story_ids)
        conn.execute(
            f"DELETE FROM story_album_items WHERE peer_id = ? AND album_id = ? "
            f"AND story_id IN ({placeholders})",
            (peer_id, album_id, *delete_story_ids),
        )
    if add_story_ids:
        existing_ids = set(get_album_story_ids(peer_id, album_id))
        next_pos = (
            conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS m FROM story_album_items "
                "WHERE peer_id = ? AND album_id = ?",
                (peer_id, album_id),
            ).fetchone()["m"]
            + 1
        )
        for story_id in add_story_ids:
            if story_id in existing_ids:
                continue
            exists = conn.execute(
                "SELECT 1 FROM stories WHERE peer_id = ? AND story_id = ? AND deleted = 0",
                (peer_id, story_id),
            ).fetchone()
            if exists is None:
                continue
            conn.execute(
                "INSERT INTO story_album_items (peer_id, album_id, story_id, position) "
                "VALUES (?, ?, ?, ?)",
                (peer_id, album_id, story_id, next_pos),
            )
            existing_ids.add(story_id)
            next_pos += 1
    if order:
        current_ids = get_album_story_ids(peer_id, album_id)
        current_set = set(current_ids)
        wanted = [sid for sid in order if sid in current_set]
        wanted += [sid for sid in current_ids if sid not in wanted]
        for pos, story_id in enumerate(wanted):
            conn.execute(
                "UPDATE story_album_items SET position = ? "
                "WHERE peer_id = ? AND album_id = ? AND story_id = ?",
                (pos, peer_id, album_id, story_id),
            )
    conn.commit()
    return get_album(peer_id, album_id)


def delete_album(peer_id: int, album_id: int) -> bool:
    conn = get_conn()
    if get_album(peer_id, album_id) is None:
        return False
    conn.execute(
        "DELETE FROM story_albums WHERE peer_id = ? AND album_id = ?", (peer_id, album_id)
    )
    conn.execute(
        "DELETE FROM story_album_items WHERE peer_id = ? AND album_id = ?", (peer_id, album_id)
    )
    conn.commit()
    return True


def reorder_albums(peer_id: int, order: list[int]) -> bool:
    conn = get_conn()
    current_ids = [a["album_id"] for a in get_albums(peer_id)]
    current_set = set(current_ids)
    wanted = [aid for aid in order if aid in current_set]
    wanted += [aid for aid in current_ids if aid not in wanted]
    if not wanted:
        return False
    for pos, album_id in enumerate(wanted):
        conn.execute(
            "UPDATE story_albums SET position = ? WHERE peer_id = ? AND album_id = ?",
            (pos, peer_id, album_id),
        )
    conn.commit()
    return True


# --------------------------------------------------------------------------
# media-related message helpers (editMessage, getDocumentByHash, searchSentMedia)
# --------------------------------------------------------------------------

def edit_message_row(message_id: int, text: str, entities: list | None,
                     media: dict | None, media_kind: str | None, edit_date: int) -> dict | None:
    """Overwrite text/caption, entities and media of a message and stamp
    edit_date. Also refreshes the copy of a channel post in the linked
    discussion group (fwd_post_id)."""
    conn = get_conn()
    vals = (text, json.dumps(entities) if entities else None,
            json.dumps(media) if media else None, media_kind if media else None, edit_date)
    conn.execute(
        "UPDATE messages SET text = ?, entities = ?, media = ?, media_kind = ?, edit_date = ? WHERE id = ?",
        (*vals, message_id),
    )
    try:
        conn.execute(
            "UPDATE messages SET text = ?, entities = ?, media = ?, media_kind = ?, edit_date = ? "
            "WHERE fwd_post_id = ?",
            (*vals, message_id),
        )
    except Exception:
        pass  # no discussion column on very old databases
    conn.commit()
    return get_message(message_id)


def find_document_by_hash(sha256: bytes, size: int, mime_type: str) -> dict | None:
    """A stored non-photo media file with this exact sha256/size/mime."""
    import hashlib
    conn = get_conn()
    for r in conn.execute(
        "SELECT id, data FROM media_files WHERE kind != 'photo' AND size = ? AND mime_type = ? ORDER BY id",
        (size, mime_type),
    ):
        if hashlib.sha256(bytes(r["data"])).digest() == bytes(sha256):
            return get_media_file(r["id"])
    return None


def search_sent_media(user_id: int, query: str, media_kinds: tuple[str, ...] | None, limit: int) -> list[dict]:
    """Newest messages with media this user sent, across all peers."""
    conn = get_conn()
    sql = "SELECT * FROM messages WHERE from_user_id = ? AND action_type IS NULL AND media IS NOT NULL"
    params: list = [user_id]
    if media_kinds:
        sql += " AND media_kind IN (%s)" % ",".join("?" * len(media_kinds))
        params.extend(media_kinds)
    if query:
        sql += " AND text LIKE ? ESCAPE '\\'"
        params.append(_like_escape(query))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit or 50, 100)))
    return [dict(r) for r in conn.execute(sql, params).fetchall()]
