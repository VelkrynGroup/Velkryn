"""account.* - the rest of the group: RPC layer + storage.

  notifications  updateNotifySettings / resetNotifySettings / getNotifyExceptions
                 (+ real peerNotifySettings in dialogs / fullUser / fullChat),
                 get/setReactionsNotifySettings, registerDevice / unregisterDevice,
                 setContactSignUpNotification
  account        deleteAccount, set/getAccountTTL, updateDeviceLocked,
                 sendChangePhoneCode / changePhone, sendConfirmPhoneCode /
                 confirmPhone, sendVerifyPhoneCode / verifyPhone,
                 sendVerifyEmailCode / verifyEmail, invalidateSignInCodes
  password       resetPassword / declinePasswordReset, confirm/resend/cancelPasswordEmail,
                 getTmpPassword
  sessions       getWebAuthorizations / resetWebAuthorization(s),
                 initTakeoutSession / finishTakeoutSession
  profile        updateEmojiStatus + recent/default/collectible lists,
                 toggleUsername / reorderUsernames, setMainProfileTab,
                 toggleSponsoredMessages, get/setContentSettings
  media          get/saveAutoDownloadSettings, get/saveAutoSaveSettings,
                 deleteAutoSaveExceptions, getSavedRingtones / saveRingtone /
                 uploadRingtone, uploadTheme
  reports        reportPeer / reportProfilePhoto
  misc           getDefaultGroupPhotoEmojis / getDefaultBackgroundEmojis

Passport, Business and paid-messages methods live in velkryn/methods/account/account_biz.py.

Helpers living in __main__'s closure are injected by `register`.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time

from loguru import logger

import velkryn.db as db
from velkryn.methods.auth.auth import new_code, mask_email, sent_code_dict, valid_phone, _digits, rate_hit
import velkryn.methods.auth.auth as auth_mod
from velkryn.utils import messaging
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium

_H = None
OK = {"_": "boolTrue"}

CODE_TTL = 600                       # seconds a phone/e-mail code stays valid
RESET_WAIT = int(os.getenv("VELKRYN_PASSWORD_RESET_WAIT", 7 * 86400))
DEFAULT_TTL_DAYS = 180
MAX_TTL_DAYS = 730
MAX_RECENT_STATUSES = 50
MAX_RINGTONES = 100
MAX_RINGTONE_SIZE = 300 * 1024
RINGTONE_MIMES = {"audio/mpeg", "audio/ogg", "audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac", "audio/mp3"}
MUTE_FOREVER = 2147483647
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


def tl_dict(x):
    """TL object -> plain dict (None passes through)."""
    return x._get_recursive_dict() if isinstance(x, TL) else x


def deep_tl(x):
    if isinstance(x, dict) and "_" in x:
        return TL.from_dict({k: deep_tl(v) for k, v in x.items()})
    if isinstance(x, list):
        return [deep_tl(i) for i in x]
    return x


def tg_hash(ids) -> int:
    """Telegram's list hash (what clients echo back as `hash`) as a signed long."""
    h = 0
    m = 0xFFFFFFFFFFFFFFFF
    for i in ids:
        h ^= h >> 21
        h ^= (h << 35) & m
        h ^= h >> 4
        h = (h + i) & m
    return h - (1 << 64) if h >= (1 << 63) else h


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "users",
        {
            "deleted": "INTEGER NOT NULL DEFAULT 0",
            "account_ttl_days": "INTEGER NOT NULL DEFAULT %d" % DEFAULT_TTL_DAYS,
            "emoji_status_doc": "INTEGER",
            "emoji_status_until": "INTEGER",
            **__import__("velkryn.methods.payments.gift_looks", fromlist=["x"]).COLUMNS,
        },
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS notify_settings (
            user_id   INTEGER NOT NULL,
            scope     TEXT NOT NULL,              -- peer | users | chats | broadcasts
            peer_kind TEXT NOT NULL DEFAULT '',   -- user | chat   (scope=peer)
            peer_id   INTEGER NOT NULL DEFAULT 0,
            topic_id  INTEGER NOT NULL DEFAULT 0,
            data      TEXT NOT NULL,
            PRIMARY KEY (user_id, scope, peer_kind, peer_id, topic_id)
        );

        CREATE TABLE IF NOT EXISTS account_kv (
            user_id INTEGER NOT NULL,
            key     TEXT NOT NULL,
            value   TEXT NOT NULL,
            PRIMARY KEY (user_id, key)
        );

        CREATE TABLE IF NOT EXISTS device_tokens (
            user_id    INTEGER NOT NULL,
            token_type INTEGER NOT NULL,
            token      TEXT NOT NULL,
            no_muted   INTEGER NOT NULL DEFAULT 0,
            sandbox    INTEGER NOT NULL DEFAULT 0,
            secret     BLOB,
            other_uids TEXT NOT NULL DEFAULT '[]',
            date       INTEGER NOT NULL,
            PRIMARY KEY (user_id, token_type, token)
        );

        CREATE TABLE IF NOT EXISTS web_authorizations (
            hash         INTEGER PRIMARY KEY,
            user_id      INTEGER NOT NULL,
            bot_id       INTEGER NOT NULL DEFAULT 0,
            domain       TEXT NOT NULL DEFAULT '',
            browser      TEXT NOT NULL DEFAULT '',
            platform     TEXT NOT NULL DEFAULT '',
            date_created INTEGER NOT NULL,
            date_active  INTEGER NOT NULL,
            ip           TEXT NOT NULL DEFAULT '',
            region       TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_web_auth_user ON web_authorizations(user_id);

        CREATE TABLE IF NOT EXISTS takeout_sessions (
            id      INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            date    INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recent_emoji_statuses (
            user_id     INTEGER NOT NULL,
            document_id INTEGER NOT NULL,
            until       INTEGER,
            date        INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id)
        );

        CREATE TABLE IF NOT EXISTS saved_ringtones (
            user_id     INTEGER NOT NULL,
            document_id INTEGER NOT NULL,
            date        INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id)
        );

        CREATE TABLE IF NOT EXISTS peer_reports (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            photo_id  INTEGER,
            reason    TEXT NOT NULL,
            message   TEXT NOT NULL DEFAULT '',
            date      INTEGER NOT NULL
        );
        """
    )


# --- key/value ---------------------------------------------------------------

def kv_get(user_id: int, key: str, default=None):
    row = db.get_conn().execute(
        "SELECT value FROM account_kv WHERE user_id = ? AND key = ?", (user_id, key)
    ).fetchone()
    return default if row is None else json.loads(row["value"])


def kv_set(user_id: int, key: str, value) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO account_kv (user_id, key, value) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        (user_id, key, json.dumps(value)),
    )
    conn.commit()


def kv_del(user_id: int, key: str) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM account_kv WHERE user_id = ? AND key = ?", (user_id, key))
    conn.commit()


# --- notification settings -----------------------------------------------------

NOTIFY_FIELDS = ("show_previews", "silent", "mute_until", "sound",
                 "stories_muted", "stories_hide_sender", "stories_sound")


def _notify_key(scope: str, peer_kind: str = "", peer_id: int = 0, topic_id: int = 0):
    return (scope, peer_kind, peer_id, topic_id)


def get_notify(user_id: int, scope: str, peer_kind: str = "", peer_id: int = 0, topic_id: int = 0) -> dict | None:
    row = db.get_conn().execute(
        "SELECT data FROM notify_settings WHERE user_id = ? AND scope = ? AND peer_kind = ? "
        "AND peer_id = ? AND topic_id = ?",
        (user_id, scope, peer_kind, peer_id, topic_id),
    ).fetchone()
    return None if row is None else json.loads(row["data"])


def set_notify(user_id: int, scope: str, peer_kind: str, peer_id: int, topic_id: int, data: dict) -> None:
    conn = db.get_conn()
    if all(data.get(f) is None for f in NOTIFY_FIELDS):
        conn.execute(
            "DELETE FROM notify_settings WHERE user_id = ? AND scope = ? AND peer_kind = ? "
            "AND peer_id = ? AND topic_id = ?",
            (user_id, scope, peer_kind, peer_id, topic_id),
        )
    else:
        conn.execute(
            "INSERT INTO notify_settings (user_id, scope, peer_kind, peer_id, topic_id, data) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, scope, peer_kind, peer_id, topic_id) "
            "DO UPDATE SET data = excluded.data",
            (user_id, scope, peer_kind, peer_id, topic_id, json.dumps(data)),
        )
    conn.commit()


def reset_notify(user_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM notify_settings WHERE user_id = ?", (user_id,))
    conn.commit()


def notify_exceptions(user_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM notify_settings WHERE user_id = ? AND scope = 'peer' ORDER BY peer_kind, peer_id, topic_id",
        (user_id,),
    ).fetchall()
    return [dict(r, data=json.loads(r["data"])) for r in rows]


def notify_tl(user_id: int, scope: str, peer_kind: str = "", peer_id: int = 0, topic_id: int = 0) -> TL:
    """peerNotifySettings for one peer (default values when nothing is stored)."""
    return TL.from_dict(peer_notify_dict(get_notify(user_id, scope, peer_kind, peer_id, topic_id)))


def peer_notify_dict(data: dict | None) -> dict:
    if not data:
        return {"_": "peerNotifySettings", "show_previews": True, "silent": False}
    out: dict = {"_": "peerNotifySettings"}
    for k in ("show_previews", "silent", "mute_until", "stories_muted", "stories_hide_sender"):
        if data.get(k) is not None:
            out[k] = data[k]
    if data.get("sound"):
        s = deep_tl(data["sound"])
        out["ios_sound"] = out["android_sound"] = out["other_sound"] = s
    if data.get("stories_sound"):
        s = deep_tl(data["stories_sound"])
        out["stories_ios_sound"] = out["stories_android_sound"] = out["stories_other_sound"] = s
    return out


def input_notify_data(s) -> dict:
    """inputPeerNotifySettings -> the stored dict (unset fields stay None)."""
    return {
        "show_previews": g(s, "show_previews"),
        "silent": g(s, "silent"),
        "mute_until": g(s, "mute_until"),
        "sound": tl_dict(g(s, "sound")),
        "stories_muted": g(s, "stories_muted"),
        "stories_hide_sender": g(s, "stories_hide_sender"),
        "stories_sound": tl_dict(g(s, "stories_sound")),
    }


# --- web authorizations --------------------------------------------------------

def add_web_authorization(user_id: int, bot_id: int, domain: str, browser: str = "", platform: str = "",
                          ip: str = "", region: str = "") -> int:
    conn = db.get_conn()
    h = secrets.randbits(62)
    now = int(time.time())
    conn.execute(
        "INSERT INTO web_authorizations (hash, user_id, bot_id, domain, browser, platform, date_created, "
        "date_active, ip, region) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (h, user_id, bot_id, domain, browser, platform, now, now, ip, region),
    )
    conn.commit()
    return h


def takeout_exists(user_id: int, takeout_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM takeout_sessions WHERE id = ? AND user_id = ?", (takeout_id, user_id)
    ).fetchone() is not None


# --- hooks used by __main__ ------------------------------------------------------

def user_fields(u: dict) -> dict:
    """Extra keys for to_tl_user: emoji status + usernames list."""
    out: dict = {}
    doc = u.get("emoji_status_doc")
    import velkryn.methods.payments.gift_looks as gl
    collectible = gl.user_status(u)                  # a worn unique gift (no Premium check: the gift is the badge)
    if collectible is not None:
        out["emoji_status"] = collectible
    elif doc and premium.is_premium(u.get("id")):    # status disappears when Premium ends
        until = u.get("emoji_status_until")
        if not until or until > time.time():
            st = {"_": "emojiStatus", "document_id": doc}
            if until:
                st["until"] = until
            out["emoji_status"] = TL.from_dict(st)
    if not u.get("deleted"):
        rows = db.user_usernames(u["id"]) if u.get("id") else []
        if rows or u.get("username"):
            out["usernames"] = [TL.from_dict(
                {"_": "username", "editable": r["editable"], "active": r["active"], "username": r["username"]}
            ) for r in rows]
    if u.get("deleted"):
        out.update(deleted=True, first_name=None, last_name=None, username=None, phone=None,
                   photo=None, usernames=None, emoji_status=None)
    else:
        from velkryn.methods.bots import bots as _bots      # collectible bot usernames, main app flag, verification badge
        out.update(_bots.user_fields(u))
    return out


def full_user_extras(me: dict, target: dict) -> dict:
    out: dict = {}
    if me["id"] == target["id"]:
        if kv_get(me["id"], "sponsored_enabled", True):
            out["sponsored_enabled"] = True
        tab = kv_get(me["id"], "main_tab")
        if tab:
            out["main_tab"] = TL.from_dict({"_": tab})
    return out


def pending_reset_date(user_id: int) -> int | None:
    rec = kv_get(user_id, "pw_reset")
    return rec["until"] if rec else None


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------

AUTODOWNLOAD_DEFAULTS = {
    "low": {"disabled": False, "photo_size_max": 1048576, "video_size_max": 1048576, "file_size_max": 1048576,
            "video_upload_maxbitrate": 50, "small_queue_active_operations_max": 2,
            "large_queue_active_operations_max": 2},
    "medium": {"disabled": False, "photo_size_max": 1048576, "video_size_max": 10485760, "file_size_max": 1048576,
               "video_upload_maxbitrate": 100, "small_queue_active_operations_max": 2,
               "large_queue_active_operations_max": 2},
    "high": {"disabled": False, "photo_size_max": 1048576, "video_size_max": 10485760, "file_size_max": 3145728,
             "video_upload_maxbitrate": 100, "small_queue_active_operations_max": 5,
             "large_queue_active_operations_max": 5},
}
AUTODOWNLOAD_FIELDS = ("disabled", "video_preload_large", "audio_preload_next", "phonecalls_less_data",
                       "stories_preload", "photo_size_max", "video_size_max", "file_size_max",
                       "video_upload_maxbitrate", "small_queue_active_operations_max",
                       "large_queue_active_operations_max")
AUTOSAVE_FIELDS = ("photos", "videos", "video_max_size")


def purge_account(uid: int, reason: str | None = None) -> None:
    """Delete an account for good (DB part): blank the profile, free the phone, drop credentials and per-user data.
    Shared by account.deleteAccount and the web portal; the caller pushes the "user changed" update and ends sessions."""
    logger.warning("account.deleteAccount: user {u} deleted (reason={r!r})", u=uid, r=reason)
    conn = db.get_conn()
    conn.execute(
        "UPDATE users SET deleted = 1, phone = ?, username = NULL, first_name = '', last_name = '', "
        "about = '', photo_id = NULL, photo = NULL, emoji_status_doc = NULL, emoji_status_until = NULL "
        "WHERE id = ?",
        (f"deleted{uid}", uid),
    )
    conn.execute("DELETE FROM user_passwords WHERE user_id = ?", (uid,))
    conn.execute("DELETE FROM no_paid_exceptions WHERE owner_id = ? OR user_id = ?", (uid, uid))
    conn.execute("DELETE FROM connected_bots WHERE bot_id = ?", (uid,))
    for t in ("device_tokens", "web_authorizations", "takeout_sessions", "recent_emoji_statuses",
              "saved_ringtones", "notify_settings", "account_kv", "secure_values", "secure_files",
              "passport_grants", "connected_bots", "connected_bot_peers", "business_chat_links",
              "bot_send_allowed", "bot_emoji_perm"):
        conn.execute(f"DELETE FROM {t} WHERE user_id = ?", (uid,))
    conn.commit()


def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def me_or_none(client):
        return current_user(client)

    async def push(client, user_ids, updates, users=(), chats=(), include_self=False):
        user_ids = {u for u in user_ids if u is not None}
        if not user_ids or not updates:
            return
        env = TL.from_dict({"_": "updates", "updates": updates, "users": list(users), "chats": list(chats),
                            "date": int(time.time()), "seq": 0})
        try:
            await client.server.push_to_users(user_ids, env, exclude_client=None if include_self else client)
        except Exception:
            logger.exception("account push failed")

    # ======================= notifications ==================================

    def parse_notify_peer(me, np):
        """InputNotifyPeer -> (scope, peer_kind, peer_id, topic_id, row, error)."""
        t = getattr(np, "_", None)
        if t == "inputNotifyUsers":
            return "users", "", 0, 0, None, None
        if t == "inputNotifyChats":
            return "chats", "", 0, 0, None, None
        if t == "inputNotifyBroadcasts":
            return "broadcasts", "", 0, 0, None, None
        if t in ("inputNotifyPeer", "inputNotifyForumTopic"):
            resolved = helpers.resolve_input_peer(np.peer, me)
            if resolved is None:
                return None, None, None, None, None, err(400, "PEER_ID_INVALID")
            kind, row = resolved
            topic = np.top_msg_id if t == "inputNotifyForumTopic" else 0
            return "peer", kind, row["id"], topic, row, None
        return None, None, None, None, None, err(400, "PEER_ID_INVALID")

    def notify_peer_dict(scope, kind, peer_id, topic_id, row=None):
        if scope == "users":
            return {"_": "notifyUsers"}
        if scope == "chats":
            return {"_": "notifyChats"}
        if scope == "broadcasts":
            return {"_": "notifyBroadcasts"}
        if kind == "user":
            peer = {"_": "peerUser", "user_id": peer_id}
        else:
            chat = row or db.get_chat(peer_id)
            peer = helpers.peer_dict_for_chat(chat) if chat else {"_": "peerChat", "chat_id": peer_id}
        if topic_id:
            return {"_": "notifyForumTopic", "peer": TL.from_dict(peer), "top_msg_id": topic_id}
        return {"_": "notifyPeer", "peer": TL.from_dict(peer)}

    @on("account.getNotifySettings")
    async def get_notify_settings(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        scope, kind, pid, topic, _row, e = parse_notify_peer(me, request.obj.peer)
        if e:
            return e
        return peer_notify_dict(get_notify(me["id"], scope, kind, pid, topic))

    @on("account.updateNotifySettings")
    async def update_notify_settings(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        scope, kind, pid, topic, row, e = parse_notify_peer(me, request.obj.peer)
        if e:
            return e
        data = input_notify_data(request.obj.settings)
        mu = data.get("mute_until")
        if mu is not None and mu < 0:
            return err(400, "MUTE_UNTIL_INVALID")
        if mu is not None and mu <= time.time():
            data["mute_until"] = None   # already over == not muted
        set_notify(me["id"], scope, kind, pid, topic, data)
        upd = TL.from_dict({
            "_": "updateNotifySettings",
            "peer": TL.from_dict(notify_peer_dict(scope, kind, pid, topic, row)),
            "notify_settings": TL.from_dict(peer_notify_dict(data)),
        })
        await push(client, [me["id"]], [upd])
        return OK

    @on("account.resetNotifySettings")
    async def reset_notify_settings(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        reset_notify(me["id"])
        updates = []
        for scope in ("users", "chats", "broadcasts"):
            updates.append(TL.from_dict({
                "_": "updateNotifySettings",
                "peer": TL.from_dict(notify_peer_dict(scope, "", 0, 0)),
                "notify_settings": TL.from_dict(peer_notify_dict(None)),
            }))
        await push(client, [me["id"]], updates)
        return OK

    @on("account.getNotifyExceptions")
    async def get_notify_exceptions(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        only = None
        if g(o, "peer") is not None:
            scope, kind, pid, topic, _row, e = parse_notify_peer(me, o.peer)
            if e:
                return e
            only = (scope, kind, pid, topic)
        updates, user_ids, chats = [], set(), []
        seen_chats = set()
        for r in notify_exceptions(me["id"]):
            key = ("peer", r["peer_kind"], r["peer_id"], r["topic_id"])
            if only is not None and only[0] == "peer" and key != only:
                continue
            if only is not None and only[0] != "peer":
                continue
            d = r["data"]
            if g(o, "compare_sound") and d.get("sound") is None:
                continue
            if g(o, "compare_stories") and d.get("stories_muted") is None and d.get("stories_sound") is None \
                    and d.get("stories_hide_sender") is None:
                continue
            if r["peer_kind"] == "user":
                u = db.get_user(r["peer_id"])
                if u is None:
                    continue
                user_ids.add(u["id"])
            else:
                chat = db.get_chat(r["peer_id"])
                if chat is None:
                    continue
                if chat["id"] not in seen_chats:
                    seen_chats.add(chat["id"])
                    chats.append(TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"])))
            updates.append(TL.from_dict({
                "_": "updateNotifySettings",
                "peer": TL.from_dict(notify_peer_dict("peer", r["peer_kind"], r["peer_id"], r["topic_id"])),
                "notify_settings": TL.from_dict(peer_notify_dict(d)),
            }))
        return {"_": "updates", "updates": updates, "users": helpers.users_tl_for_ids(sorted(user_ids), me),
                "chats": chats, "date": int(time.time()), "seq": 0}

    # --- reactions notifications -------------------------------------------------

    def reactions_notify_tl(me_id: int) -> dict:
        s = kv_get(me_id, "reactions_notify", {})
        out = {
            "_": "reactionsNotifySettings",
            "sound": deep_tl(s.get("sound") or {"_": "notificationSoundDefault"}),
            "show_previews": s.get("show_previews", True),
        }
        out["messages_notify_from"] = TL.from_dict({"_": s.get("messages_notify_from", "reactionNotificationsFromContacts")})
        out["stories_notify_from"] = TL.from_dict({"_": s.get("stories_notify_from", "reactionNotificationsFromContacts")})
        out["poll_votes_notify_from"] = TL.from_dict(  # layer 224
            {"_": s.get("poll_votes_notify_from", "reactionNotificationsFromContacts")})
        return out

    @on("account.getReactionsNotifySettings")
    async def get_reactions_notify(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        return reactions_notify_tl(me["id"])

    @on("account.setReactionsNotifySettings")
    async def set_reactions_notify(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        s = request.obj.settings
        rec = {"show_previews": bool(g(s, "show_previews", True)), "sound": tl_dict(g(s, "sound"))}
        for k in ("messages_notify_from", "stories_notify_from", "poll_votes_notify_from"):
            v = g(s, k)
            if v is not None:
                rec[k] = v._
        kv_set(me["id"], "reactions_notify", rec)
        return reactions_notify_tl(me["id"])

    # --- devices ------------------------------------------------------------------

    @on("account.registerDevice")
    async def register_device(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        if not o.token:
            return err(400, "TOKEN_INVALID")
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO device_tokens (user_id, token_type, token, no_muted, sandbox, secret, other_uids, date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, token_type, token) DO UPDATE SET "
            "no_muted = excluded.no_muted, sandbox = excluded.sandbox, secret = excluded.secret, "
            "other_uids = excluded.other_uids, date = excluded.date",
            (me["id"], o.token_type, o.token, int(bool(g(o, "no_muted"))), int(bool(g(o, "app_sandbox"))),
             g(o, "secret"), json.dumps(list(g(o, "other_uids", []))), int(time.time())),
        )
        conn.commit()
        return OK

    @on("account.unregisterDevice")
    async def unregister_device(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        conn = db.get_conn()
        conn.execute("DELETE FROM device_tokens WHERE user_id = ? AND token_type = ? AND token = ?",
                     (me["id"], o.token_type, o.token))
        conn.commit()
        return OK

    @on("account.updateDeviceLocked")
    async def update_device_locked(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if request.obj.period < 0:
            return err(400, "PERIOD_INVALID")
        if request.obj.period == 0:
            kv_del(me["id"], "device_locked")
        else:   # push_notify hides message texts once `period` seconds have passed since this call
            kv_set(me["id"], "device_locked", {"period": int(request.obj.period), "at": int(time.time())})
        return OK

    # --- simple flags ---------------------------------------------------------------

    @on("account.getContactSignUpNotification")
    async def get_signup_notification(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        return {"_": "boolTrue"} if kv_get(me["id"], "signup_silent", False) else {"_": "boolFalse"}

    @on("account.setContactSignUpNotification")
    async def set_signup_notification(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        kv_set(me["id"], "signup_silent", bool(request.obj.silent))
        return OK

    @on("account.getContentSettings")
    async def get_content_settings(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        return {"_": "account.contentSettings", "sensitive_enabled": bool(kv_get(me["id"], "sensitive", False)),
                "sensitive_can_change": True}

    @on("account.setContentSettings")
    async def set_content_settings(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        kv_set(me["id"], "sensitive", bool(g(request.obj, "sensitive_enabled")))
        return OK

    @on("account.toggleSponsoredMessages")
    async def toggle_sponsored(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        kv_set(me["id"], "sponsored_enabled", bool(request.obj.enabled))
        await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
        return OK

    @on("account.setMainProfileTab")
    async def set_main_profile_tab(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        tab = getattr(request.obj.tab, "_", "")
        if not tab.startswith("profileTab"):
            return err(400, "TAB_INVALID")
        kv_set(me["id"], "main_tab", tab)
        await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
        return OK

    @on("account.invalidateSignInCodes")
    async def invalidate_sign_in_codes(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        codes = {str(c).strip() for c in (request.obj.codes or []) if str(c).strip()}
        if not codes:
            return OK
        phone = _digits(me.get("phone") or "")
        conn = db.get_conn()
        for r in conn.execute("SELECT auth_key_id, pending_phone, code FROM sessions WHERE code IS NOT NULL").fetchall():
            if str(r["code"]) in codes and _digits(r["pending_phone"] or "") == phone:
                db.clear_pending_code(r["auth_key_id"])       # reported as not requested by the user: it stops working
        for r in conn.execute("SELECT key, value FROM account_kv WHERE user_id = ? AND key LIKE 'code:%'", (me["id"],)).fetchall():
            try:
                rec = json.loads(r["value"])
            except ValueError:
                continue
            if isinstance(rec, dict) and str(rec.get("code")) in codes:
                kv_del(me["id"], r["key"])
        return OK

    # ======================= account TTL / delete ============================

    @on("account.getAccountTTL")
    async def get_account_ttl(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        return {"_": "accountDaysTTL", "days": me.get("account_ttl_days") or DEFAULT_TTL_DAYS}

    @on("account.setAccountTTL")
    async def set_account_ttl(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        days = request.obj.ttl.days
        if not 1 <= days <= MAX_TTL_DAYS:
            return err(400, "TTL_DAYS_INVALID")
        conn = db.get_conn()
        conn.execute("UPDATE users SET account_ttl_days = ? WHERE id = ?", (days, me["id"]))
        conn.commit()
        return OK

    @on("account.deleteAccount")
    async def delete_account(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        auth_key_id = str(client.auth_data.auth_key_id)
        pw = db.get_password_row(me["id"])
        if pw is not None:
            ok, e = helpers.verify_password_proof(auth_key_id, me["id"], g(request.obj, "password"))
            if not ok:
                return e
        uid = me["id"]
        purge_account(uid, request.obj.reason)
        # tell everyone who knows the account it is gone, then drop every session
        deleted = db.get_user(uid)
        await helpers.push_user_changed(client, deleted, include_own=False)
        for key in db.get_sessions_for_user(uid):
            db.delete_session(key)
        return OK

    # ======================= phone / e-mail codes ============================

    async def start_code(user_id: int, purpose: str, phone: str) -> dict:
        if not rate_hit(f"codegen:{user_id}", 10, 3600):
            return err(420, "FLOOD_WAIT_300")
        code_hash = secrets.token_hex(8)
        code = new_code()
        kv_set(user_id, f"code:{purpose}", {"phone": _digits(phone), "hash": code_hash, "code": code,
                                              "ts": int(time.time()), "attempt": 0})
        if messaging.strict():
            try:
                await messaging.asend_sms(_digits(phone), messaging.code_texts(code)[0])
            except messaging.MessagingError as e:
                logger.error("code for account.{p} to {phone} not sent: {e}", p=purpose, phone=phone, e=e)
                kv_del(user_id, f"code:{purpose}")
                return err(400, "SMS_CODE_CREATE_FAILED")
            return sent_code_dict(code_hash, 1, len(code))          # type "sms"
        logger.success("Code for account.{p} ({phone}): {code}", p=purpose, phone=phone, code=code)
        return sent_code_dict(code_hash, 0, len(code))

    def check_code(user_id: int, purpose: str, code_hash: str, code: str, phone: str | None = None):
        """-> (rec, None) or (None, rpc_error). Consumes the code on success."""
        if not code:
            return None, err(400, "PHONE_CODE_EMPTY")
        rec = kv_get(user_id, f"code:{purpose}")
        if rec is None or rec["hash"] != code_hash or time.time() - rec["ts"] > CODE_TTL:
            return None, err(400, "PHONE_CODE_EXPIRED")
        if phone is not None and rec["phone"] != _digits(phone):
            return None, err(400, "PHONE_NUMBER_INVALID")
        import hmac as _hmac
        if not _hmac.compare_digest(code.strip().encode(), str(rec["code"]).encode()):
            rec["attempt"] = int(rec.get("attempt") or 0) + 1
            if rec["attempt"] >= 5:
                kv_del(user_id, f"code:{purpose}")
                return None, err(400, "PHONE_CODE_EXPIRED")
            kv_set(user_id, f"code:{purpose}", rec)
            return None, err(400, "PHONE_CODE_INVALID")
        kv_del(user_id, f"code:{purpose}")
        return rec, None

    def phone_in_use(phone: str, exclude: int) -> bool:
        d = _digits(phone)
        for variant in (d, "+" + d):
            u = db.get_user_by_phone(variant)
            if u is not None and u["id"] != exclude and not u.get("deleted"):
                return True
        return False

    def _code_ok(user_id: int, key: str, rec: dict, given: str) -> bool:
        """Constant-time code check; 5 wrong guesses burn the stored code (SECURITY: no unlimited guessing)."""
        import hmac as _hmac
        if _hmac.compare_digest(str(given).strip().encode(), str(rec["code"]).encode()):
            return True
        rec["attempt"] = int(rec.get("attempt") or 0) + 1
        if rec["attempt"] >= 5:
            kv_del(user_id, key)
        else:
            kv_set(user_id, key, rec)
        return False

    @on("account.sendChangePhoneCode")
    async def send_change_phone_code(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        phone = request.obj.phone_number
        if not valid_phone(phone):
            return err(400, "PHONE_NUMBER_INVALID")
        if _digits(phone) == _digits(me["phone"]) or phone_in_use(phone, me["id"]):
            return err(400, "PHONE_NUMBER_OCCUPIED")
        return await start_code(me["id"], "change", phone)

    @on("account.changePhone")
    async def change_phone(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        if not valid_phone(o.phone_number):
            return err(400, "PHONE_NUMBER_INVALID")
        if phone_in_use(o.phone_number, me["id"]):
            return err(400, "PHONE_NUMBER_OCCUPIED")
        rec, e = check_code(me["id"], "change", o.phone_code_hash, o.phone_code, o.phone_number)
        if e:
            return e
        # keep the stored format the account already uses ("+" or not)
        new_phone = ("+" if str(me["phone"]).startswith("+") else "") + _digits(o.phone_number)
        conn = db.get_conn()
        try:
            conn.execute("UPDATE users SET phone = ? WHERE id = ?", (new_phone, me["id"]))
            conn.commit()
        except sqlite3.IntegrityError:
            return err(400, "PHONE_NUMBER_OCCUPIED")
        me = db.get_user(me["id"])
        await helpers.push_user_changed(client, me)
        return TL.from_dict(helpers.to_tl_user(me, self_flag=True, viewer_id=me["id"]))

    @on("account.sendConfirmPhoneCode")
    async def send_confirm_phone_code(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if not request.obj.hash:
            return err(400, "HASH_INVALID")
        return await start_code(me["id"], "confirm", me["phone"])

    @on("account.confirmPhone")
    async def confirm_phone(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        _rec, e = check_code(me["id"], "confirm", request.obj.phone_code_hash, request.obj.phone_code)
        return e or OK

    @on("account.sendVerifyPhoneCode")
    async def send_verify_phone_code(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if not valid_phone(request.obj.phone_number):
            return err(400, "PHONE_NUMBER_INVALID")
        return await start_code(me["id"], "verify", request.obj.phone_number)

    @on("account.verifyPhone")
    async def verify_phone(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        _rec, e = check_code(me["id"], "verify", o.phone_code_hash, o.phone_code, o.phone_number)
        if e:
            return e
        done = kv_get(me["id"], "verified_phones", [])
        if _digits(o.phone_number) not in done:
            kv_set(me["id"], "verified_phones", done + [_digits(o.phone_number)])
        return OK

    # --- e-mail ------------------------------------------------------------------

    async def mail_code(email: str, code: str) -> dict | None:
        """Send an e-mail verification code (strict mode: SMTP; otherwise the debug code is just logged). -> rpc_error or None."""
        if messaging.strict():
            _sms, subject, body = messaging.code_texts(code)
            try:
                await messaging.asend_email(email, "Your e-mail verification code", body.replace("login code", "verification code"))
            except messaging.MessagingError as e:
                logger.error("e-mail code to {email} not sent: {e}", email=email, e=e)
                return err(400, "SEND_CODE_UNAVAILABLE")
        else:
            logger.success("E-mail code for {email}: {code}", email=email, code=code)
        return None

    async def email_code_reply(user_id: int, email: str) -> dict:
        if not rate_hit(f"codegen:{user_id}", 10, 3600):
            return err(420, "FLOOD_WAIT_300")
        code = new_code()
        e = await mail_code(email, code)
        if e:
            return e
        kv_set(user_id, "email_code", {"email": email, "code": code, "ts": int(time.time())})
        return {"_": "account.sentEmailCode", "email_pattern": mask_email(email), "length": len(code)}

    def login_setup_session(client, purpose):
        """emailVerifyPurposeLoginSetup before sign-in: the connection must hold the pending code for that phone number."""
        session = db.get_session(str(client.auth_data.auth_key_id))
        if session is None or not session["phone_code_hash"] or session["phone_code_hash"] != purpose.phone_code_hash:
            return None, err(400, "PHONE_CODE_EXPIRED")
        if _digits(session["pending_phone"]) != _digits(purpose.phone_number):
            return None, err(400, "PHONE_NUMBER_INVALID")
        if auth_mod.user_by_phone(session["pending_phone"]) is not None:
            return None, err(400, "EMAIL_NOT_ALLOWED")     # an existing account sets its login e-mail from a signed-in session
        return session, None

    @on("account.sendVerifyEmailCode")
    async def send_verify_email_code(client, request, session_id):
        me = me_or_none(client)
        email = (request.obj.email or "").strip()
        if not EMAIL_RE.match(email) or len(email) > 254:
            return err(400, "EMAIL_INVALID")
        purpose = request.obj.purpose
        if me is None:
            if getattr(purpose, "_", "") != "emailVerifyPurposeLoginSetup":
                return unauth
            session, e = login_setup_session(client, purpose)
            if e:
                return e
            digits = _digits(session["pending_phone"])
            if not rate_hit(f"emailsetup:{digits}", 5, 3600):
                return err(420, "FLOOD_WAIT_300")
            code = new_code()
            e = await mail_code(email, code)
            if e:
                return e
            auth_mod.PENDING_LOGIN_EMAIL[digits] = {"email": email, "code": code, "ts": time.time(), "verified": False, "attempt": 0}
            return {"_": "account.sentEmailCode", "email_pattern": mask_email(email), "length": len(code)}
        return await email_code_reply(me["id"], email)

    @on("account.verifyEmail")
    async def verify_email(client, request, session_id):
        me = me_or_none(client)
        ver = request.obj.verification
        if me is None:
            purpose = request.obj.purpose
            if getattr(purpose, "_", "") != "emailVerifyPurposeLoginSetup":
                return unauth
            session, e = login_setup_session(client, purpose)
            if e:
                return e
            rec = auth_mod.pending_email(session["pending_phone"])
            if rec is None:
                return err(400, "CODE_HASH_INVALID")
            if getattr(ver, "_", None) != "emailVerificationCode":
                return err(400, "EMAIL_TOKEN_INVALID")
            if not ver.code:
                return err(400, "CODE_EMPTY")
            import hmac as _hmac
            if not _hmac.compare_digest(str(ver.code).strip().encode(), str(rec["code"]).encode()):
                rec["attempt"] += 1
                if rec["attempt"] >= 5:
                    auth_mod.PENDING_LOGIN_EMAIL.pop(_digits(session["pending_phone"]), None)
                return err(400, "CODE_INVALID")
            rec["verified"] = True
            sent = await auth_mod.dispatch_login_code(session["pending_phone"], session["phone_code_hash"], session["code"], 0)
            if sent.get("_") == "rpc_error":
                return sent
            return {"_": "account.emailVerifiedLogin", "email": rec["email"], "sent_code": TL.from_dict(sent)}
        rec = kv_get(me["id"], "email_code")
        if rec is None or time.time() - rec["ts"] > CODE_TTL:
            return err(400, "CODE_HASH_INVALID")
        if getattr(ver, "_", None) != "emailVerificationCode":
            return err(400, "EMAIL_TOKEN_INVALID")
        if not ver.code:
            return err(400, "CODE_EMPTY")
        if not _code_ok(me["id"], "email_code", rec, ver.code):
            return err(400, "CODE_INVALID")
        kv_del(me["id"], "email_code")
        if getattr(request.obj.purpose, "_", "") != "emailVerifyPurposePassport":
            kv_set(me["id"], "login_email", rec["email"])
        else:
            done = kv_get(me["id"], "verified_emails", [])
            if rec["email"].lower() not in done:
                kv_set(me["id"], "verified_emails", done + [rec["email"].lower()])
        return {"_": "account.emailVerified", "email": rec["email"]}

    # --- 2FA e-mail / reset ----------------------------------------------------------

    @on("account.resendPasswordEmail")
    async def resend_password_email(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        pw = db.get_password_row(me["id"])
        if pw is None or not pw["email"]:
            return err(400, "EMAIL_HASH_EXPIRED")
        if not rate_hit(f"codegen:{me['id']}", 10, 3600):
            return err(420, "FLOOD_WAIT_300")
        code = new_code()
        e = await mail_code(pw["email"], code)
        if e:
            return e
        kv_set(me["id"], "pw_email_code", {"code": code, "ts": int(time.time())})
        return OK

    @on("account.confirmPasswordEmail")
    async def confirm_password_email(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        rec = kv_get(me["id"], "pw_email_code")
        if rec is None or time.time() - rec["ts"] > CODE_TTL:
            return err(400, "EMAIL_HASH_EXPIRED")
        if not request.obj.code:
            return err(400, "CODE_EMPTY")
        if not _code_ok(me["id"], "pw_email_code", rec, request.obj.code):
            return err(400, "CODE_INVALID")
        kv_del(me["id"], "pw_email_code")
        return OK

    @on("account.cancelPasswordEmail")
    async def cancel_password_email(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        kv_del(me["id"], "pw_email_code")
        return OK

    @on("account.resetPassword")
    async def reset_password(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if db.get_password_row(me["id"]) is None:
            return err(400, "PASSWORD_EMPTY")
        rec = kv_get(me["id"], "pw_reset")
        now = int(time.time())
        if rec is not None and now >= rec["until"]:
            db.clear_password(me["id"])
            kv_del(me["id"], "pw_reset")
            return {"_": "account.resetPasswordOk"}
        if rec is None:
            rec = {"until": now + RESET_WAIT}
            kv_set(me["id"], "pw_reset", rec)
        return {"_": "account.resetPasswordRequestedWait", "until_date": rec["until"]}

    @on("account.declinePasswordReset")
    async def decline_password_reset(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if kv_get(me["id"], "pw_reset") is None:
            return err(400, "RESET_REQUEST_MISSING")
        kv_del(me["id"], "pw_reset")
        return OK

    @on("account.getTmpPassword")
    async def get_tmp_password(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        if db.get_password_row(me["id"]) is None:
            return err(400, "TMP_PASSWORD_DISABLED")
        ok, e = helpers.verify_password_proof(str(client.auth_data.auth_key_id), me["id"], request.obj.password)
        if not ok:
            return e
        period = max(1, min(request.obj.period, 86400))
        tmp = secrets.token_bytes(32)
        valid_until = int(time.time()) + period
        c = db.get_conn()                                     # remembered, so payments.withdrawStarGift & co can check it
        c.execute("CREATE TABLE IF NOT EXISTS tmp_passwords (user_id INTEGER NOT NULL, token BLOB NOT NULL, valid_until INTEGER NOT NULL, PRIMARY KEY (user_id, token))")
        c.execute("DELETE FROM tmp_passwords WHERE valid_until < ?", (int(time.time()),))
        c.execute("INSERT OR REPLACE INTO tmp_passwords (user_id, token, valid_until) VALUES (?,?,?)", (me["id"], tmp, valid_until))
        c.commit()
        return {"_": "account.tmpPassword", "tmp_password": tmp, "valid_until": valid_until}

    # ======================= web sessions / takeout ===========================

    @on("account.getWebAuthorizations")
    async def get_web_authorizations(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        rows = db.get_conn().execute(
            "SELECT * FROM web_authorizations WHERE user_id = ? ORDER BY date_active DESC", (me["id"],)
        ).fetchall()
        bots = sorted({r["bot_id"] for r in rows if r["bot_id"]})
        return {
            "_": "account.webAuthorizations",
            "authorizations": [TL.from_dict({
                "_": "webAuthorization", "hash": r["hash"], "bot_id": r["bot_id"], "domain": r["domain"],
                "browser": r["browser"], "platform": r["platform"], "date_created": r["date_created"],
                "date_active": r["date_active"], "ip": r["ip"], "region": r["region"],
            }) for r in rows],
            "users": helpers.users_tl_for_ids(bots, me),
        }

    @on("account.resetWebAuthorization")
    async def reset_web_authorization(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        cur = conn.execute("DELETE FROM web_authorizations WHERE user_id = ? AND hash = ?",
                           (me["id"], request.obj.hash))
        conn.commit()
        return OK if cur.rowcount else err(400, "HASH_INVALID")

    @on("account.resetWebAuthorizations")
    async def reset_web_authorizations(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        conn.execute("DELETE FROM web_authorizations WHERE user_id = ?", (me["id"],))
        conn.commit()
        return OK

    @on("account.initTakeoutSession")
    async def init_takeout(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        row = conn.execute("SELECT id FROM takeout_sessions WHERE user_id = ?", (me["id"],)).fetchone()
        if row is not None:
            return {"_": "account.takeout", "id": row["id"]}
        tid = secrets.randbits(62) | (1 << 40)
        conn.execute("INSERT INTO takeout_sessions (id, user_id, date) VALUES (?, ?, ?)",
                     (tid, me["id"], int(time.time())))
        conn.commit()
        return {"_": "account.takeout", "id": tid}

    @on("account.finishTakeoutSession")
    async def finish_takeout(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        cur = conn.execute("DELETE FROM takeout_sessions WHERE user_id = ?", (me["id"],))
        conn.commit()
        return OK if cur.rowcount else err(400, "TAKEOUT_REQUIRED")

    # ======================= emoji statuses / usernames ========================

    def status_ids(rows):
        return [r["document_id"] for r in rows]

    def emoji_statuses_reply(rows, req_hash: int):
        h = tg_hash(status_ids(rows))
        if req_hash and req_hash == h:
            return {"_": "account.emojiStatusesNotModified"}
        sts = []
        for r in rows:
            st = {"_": "emojiStatus", "document_id": r["document_id"]}
            if r["until"]:
                st["until"] = r["until"]
            sts.append(TL.from_dict(st))
        return {"_": "account.emojiStatuses", "hash": h, "statuses": sts}

    @on("account.updateEmojiStatus")
    async def update_emoji_status(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        st = request.obj.emoji_status
        t = getattr(st, "_", "")
        conn = db.get_conn()
        if t == "emojiStatusEmpty":
            doc, until = None, None
        elif t == "emojiStatus":
            if not premium.is_premium(me["id"]):
                return err(400, "PREMIUM_ACCOUNT_REQUIRED")
            doc, until = st.document_id, g(st, "until")
            if until is not None and until <= time.time():
                return err(400, "EMOJI_STATUS_INVALID")
        elif t == "inputEmojiStatusCollectible":
            import velkryn.methods.payments.gift_looks as gl
            until = g(st, "until")
            if until is not None and until <= time.time():
                return err(400, "EMOJI_STATUS_INVALID")
            if gl.gift_row(st.collectible_id, me["id"]) is None:       # must be a unique gift the user owns
                return err(400, "EMOJI_STATUS_INVALID")
            gl.set_status(me["id"], st.collectible_id, until)
            await helpers.push_user_changed(client, db.get_user(me["id"]))
            return OK
        else:
            return err(400, "EMOJI_STATUS_INVALID")
        conn.execute("UPDATE users SET emoji_status_doc = ?, emoji_status_until = ?, emoji_status_collectible = NULL WHERE id = ?",
                     (doc, until, me["id"]))
        if doc:
            conn.execute(
                "INSERT INTO recent_emoji_statuses (user_id, document_id, until, date) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, document_id) DO UPDATE SET until = excluded.until, date = excluded.date",
                (me["id"], doc, until, int(time.time())),
            )
            conn.execute(
                "DELETE FROM recent_emoji_statuses WHERE user_id = ? AND document_id NOT IN ("
                "SELECT document_id FROM recent_emoji_statuses WHERE user_id = ? ORDER BY date DESC LIMIT ?)",
                (me["id"], me["id"], MAX_RECENT_STATUSES),
            )
        conn.commit()
        await helpers.push_user_changed(client, db.get_user(me["id"]))
        return OK

    @on("account.getRecentEmojiStatuses")
    async def get_recent_emoji_statuses(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        rows = db.get_conn().execute(
            "SELECT * FROM recent_emoji_statuses WHERE user_id = ? ORDER BY date DESC", (me["id"],)
        ).fetchall()
        return emoji_statuses_reply(rows, request.obj.hash)

    @on("account.clearRecentEmojiStatuses")
    async def clear_recent_emoji_statuses(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        conn.execute("DELETE FROM recent_emoji_statuses WHERE user_id = ?", (me["id"],))
        conn.commit()
        return OK

    @on("account.getDefaultEmojiStatuses")
    async def get_default_emoji_statuses(client, request, session_id):
        if me_or_none(client) is None:
            return unauth
        import velkryn.methods.db.sticker_db as sdb
        rows = [{"document_id": d, "until": None} for d in sdb.default_emoji_document_ids()]
        return emoji_statuses_reply(rows, request.obj.hash)

    @on("account.getChannelDefaultEmojiStatuses")
    async def get_channel_default_emoji_statuses(client, request, session_id):
        if me_or_none(client) is None:
            return unauth
        import velkryn.methods.db.sticker_db as sdb
        rows = [{"document_id": d, "until": None} for d in sdb.default_emoji_document_ids()]
        return emoji_statuses_reply(rows, request.obj.hash)

    @on("account.getCollectibleEmojiStatuses")
    async def empty_emoji_statuses(client, request, session_id):
        """Collectible statuses: VELKRYN_COLLECTIBLE_STATUSES = "document_id,document_id,..." (custom emoji ids)."""
        if me_or_none(client) is None:
            return unauth
        import velkryn.methods.payments.gift_looks as gl
        me = me_or_none(client)
        sts = [gl.status_tl(r) for r in gl.owned_rows(me["id"])]
        sts = [x for x in sts if x is not None]
        ids = [int(x) for x in os.environ.get("VELKRYN_COLLECTIBLE_STATUSES", "").split(",") if x.strip().isdigit()]
        sts += [TL.from_dict({"_": "emojiStatus", "document_id": i}) for i in ids]
        h = tg_hash([getattr(x, "collectible_id", None) or x.document_id for x in sts])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "account.emojiStatusesNotModified"}
        return {"_": "account.emojiStatuses", "hash": h, "statuses": sts}

    @on("account.getChannelRestrictedStatusEmojis")
    async def empty_emoji_list(client, request, session_id):
        # custom emoji that can't be used as a channel status: VELKRYN_RESTRICTED_STATUS_EMOJIS = "id,id,..."
        if me_or_none(client) is None:
            return unauth
        ids = []
        for x in os.environ.get("VELKRYN_RESTRICTED_STATUS_EMOJIS", "").split(","):
            if x.strip().lstrip("-").isdigit():
                ids.append(int(x))
        h = tg_hash(ids)
        if ids and request.obj.hash and request.obj.hash == h:
            return {"_": "emojiListNotModified"}
        return {"_": "emojiList", "hash": h, "document_id": ids}

    @on("account.getDefaultProfilePhotoEmojis")
    @on("account.getDefaultGroupPhotoEmojis")
    @on("account.getDefaultBackgroundEmojis")
    async def default_emoji_list(client, request, session_id):
        """Custom emoji offered as a profile / group photo or background: those of the installed emoji sets."""
        if me_or_none(client) is None:
            return unauth
        import velkryn.methods.db.sticker_db as sdb
        ids = sdb.default_emoji_document_ids()
        h = tg_hash(ids)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "emojiListNotModified"}
        return {"_": "emojiList", "hash": h, "document_id": ids}

    @on("account.toggleUsername")
    async def toggle_username(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        name = (request.obj.username or "").lstrip("@")
        row = next((r for r in db.user_usernames(me["id"]) if r["username"].lower() == name.lower()), None)
        if row is None or row["editable"]:            # the editable @username cannot be switched off
            return err(400, "USERNAME_INVALID")
        if row["active"] == bool(request.obj.active):
            return err(400, "USERNAME_NOT_MODIFIED")
        db.toggle_user_username(me["id"], name, bool(request.obj.active))
        await _push_self_user(me["id"])
        return OK

    @on("account.reorderUsernames")
    async def reorder_usernames(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        have = sorted(r["username"].lower() for r in db.user_usernames(me["id"]))
        order = [x.lstrip("@").lower() for x in request.obj.order]
        if sorted(order) != have and not set(order) <= set(have):
            return err(400, "USERNAME_INVALID")
        db.reorder_user_usernames(me["id"], order)
        await _push_self_user(me["id"])
        return OK

    async def _push_self_user(uid: int) -> None:
        try:
            from velkryn.web import fragment as _fr
            await _fr.push_user(uid)
        except Exception:
            logger.exception("push user after username change failed")

    # ======================= auto-download / auto-save =========================

    def autodl_all(me_id: int) -> dict:
        saved = kv_get(me_id, "autodl", {})
        return {k: {**AUTODOWNLOAD_DEFAULTS[k], **saved.get(k, {})} for k in ("low", "medium", "high")}

    def autodl_tl(d: dict) -> TL:
        return TL.from_dict({"_": "autoDownloadSettings", **d})

    @on("account.getAutoDownloadSettings")
    async def get_auto_download(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        a = autodl_all(me["id"])
        return {"_": "account.autoDownloadSettings", "low": autodl_tl(a["low"]),
                "medium": autodl_tl(a["medium"]), "high": autodl_tl(a["high"])}

    @on("account.saveAutoDownloadSettings")
    async def save_auto_download(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        s = o.settings
        d = {}
        for f in AUTODOWNLOAD_FIELDS:
            v = g(s, f)
            if v is not None:
                d[f] = v
        for f in ("photo_size_max", "video_size_max", "file_size_max"):
            if d.get(f, 0) < 0:
                return err(400, "SETTINGS_INVALID")
        slot = "low" if g(o, "low") else "high" if g(o, "high") else "medium"
        saved = kv_get(me["id"], "autodl", {})
        base = {f: False for f in ("disabled", "video_preload_large", "audio_preload_next",
                                   "phonecalls_less_data", "stories_preload")}
        saved[slot] = {**base, **d}
        kv_set(me["id"], "autodl", saved)
        return OK

    def autosave_all(me_id: int) -> dict:
        s = kv_get(me_id, "autosave", {})
        s.setdefault("scopes", {})
        s.setdefault("exceptions", {})
        return s

    def autosave_tl(d: dict | None) -> TL:
        d = d or {}
        out = {"_": "autoSaveSettings", "photos": bool(d.get("photos")), "videos": bool(d.get("videos"))}
        if d.get("videos") or d.get("video_max_size"):
            out["video_max_size"] = d.get("video_max_size") or 104857600
        return TL.from_dict(out)

    @on("account.getAutoSaveSettings")
    async def get_auto_save(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        s = autosave_all(me["id"])
        excs, user_ids, chats = [], [], []
        for key, d in s["exceptions"].items():
            kind, _, pid = key.partition(":")
            pid = int(pid)
            if kind == "user":
                if db.get_user(pid) is None:
                    continue
                peer = {"_": "peerUser", "user_id": pid}
                user_ids.append(pid)
            else:
                chat = db.get_chat(pid)
                if chat is None:
                    continue
                peer = helpers.peer_dict_for_chat(chat)
                chats.append(TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"])))
            excs.append(TL.from_dict({"_": "autoSaveException", "peer": TL.from_dict(peer),
                                      "settings": autosave_tl(d)}))
        return {
            "_": "account.autoSaveSettings",
            "users_settings": autosave_tl(s["scopes"].get("users")),
            "chats_settings": autosave_tl(s["scopes"].get("chats")),
            "broadcasts_settings": autosave_tl(s["scopes"].get("broadcasts")),
            "exceptions": excs, "chats": chats,
            "users": helpers.users_tl_for_ids(user_ids, me),
        }

    @on("account.saveAutoSaveSettings")
    async def save_auto_save(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        st = o.settings
        d = {"photos": bool(g(st, "photos")), "videos": bool(g(st, "videos")),
             "video_max_size": g(st, "video_max_size")}
        if d["video_max_size"] is not None and d["video_max_size"] < 0:
            return err(400, "SETTINGS_INVALID")
        s = autosave_all(me["id"])
        if g(o, "peer") is not None:
            resolved = helpers.resolve_input_peer(o.peer, me)
            if resolved is None:
                return err(400, "PEER_ID_INVALID")
            kind, row = resolved
            s["exceptions"][f"{kind}:{row['id']}"] = d
        else:
            for flag, scope in (("users", "users"), ("chats", "chats"), ("broadcasts", "broadcasts")):
                if g(o, flag):
                    s["scopes"][scope] = d
        kv_set(me["id"], "autosave", s)
        return OK

    @on("account.deleteAutoSaveExceptions")
    async def delete_auto_save_exceptions(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        s = autosave_all(me["id"])
        s["exceptions"] = {}
        kv_set(me["id"], "autosave", s)
        return OK

    # ======================= ringtones / theme files ===========================

    def ringtone_rows(me_id: int):
        return db.get_conn().execute(
            "SELECT document_id FROM saved_ringtones WHERE user_id = ? ORDER BY date DESC", (me_id,)
        ).fetchall()

    @on("account.getSavedRingtones")
    async def get_saved_ringtones(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        ids = [r["document_id"] for r in ringtone_rows(me["id"])]
        h = tg_hash(ids)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "account.savedRingtonesNotModified"}
        docs = []
        for i in ids:
            info = db.get_media_file(i)
            if info is not None:
                docs.append(helpers.media_document_tl(info))
        return {"_": "account.savedRingtones", "hash": h, "ringtones": docs}

    @on("account.saveRingtone")
    async def save_ringtone(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        doc = request.obj.id
        if getattr(doc, "_", None) != "inputDocument":
            return err(400, "RINGTONE_INVALID")
        conn = db.get_conn()
        if request.obj.unsave:
            conn.execute("DELETE FROM saved_ringtones WHERE user_id = ? AND document_id = ?", (me["id"], doc.id))
            conn.commit()
            return {"_": "account.savedRingtone"}
        info = db.get_media_file(doc.id)
        if info is None or info.get("kind") != "document":
            return err(400, "RINGTONE_INVALID")
        if len(ringtone_rows(me["id"])) >= MAX_RINGTONES:
            return err(400, "RINGTONE_INVALID")
        conn.execute(
            "INSERT INTO saved_ringtones (user_id, document_id, date) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, document_id) DO UPDATE SET date = excluded.date",
            (me["id"], doc.id, int(time.time())),
        )
        conn.commit()
        return {"_": "account.savedRingtone"}

    @on("account.uploadRingtone")
    async def upload_ringtone(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        if (o.mime_type or "").lower() not in RINGTONE_MIMES:
            return err(400, "RINGTONE_MIME_INVALID")
        data = db.assemble_file(o.file.id)
        if not data or len(data) > MAX_RINGTONE_SIZE:
            return err(400, "RINGTONE_FILE_INVALID")
        name = o.file_name or "ringtone"
        info = db.add_media_file("document", me["id"], o.mime_type, data, file_name=name,
                                 attributes=[{"_": "documentAttributeFilename", "file_name": name}])
        return helpers.media_document_tl(info)

    @on("account.uploadTheme")
    async def upload_theme(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        data = db.assemble_file(o.file.id)
        if not data or len(data) > 1024 * 1024:
            return err(400, "THEME_FILE_INVALID")
        thumb = None
        if g(o, "thumb") is not None:
            thumb = db.assemble_file(o.thumb.id) or None
        name = o.file_name or "theme"
        info = db.add_media_file("document", me["id"], o.mime_type or "application/x-tgtheme-android", data,
                                 file_name=name, thumb=thumb,
                                 attributes=[{"_": "documentAttributeFilename", "file_name": name}])
        return helpers.media_document_tl(info)

    # ======================= reports ===========================================

    def save_report(me, peer, reason, message, photo_id=None):
        resolved = helpers.resolve_input_peer(peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, row = resolved
        if kind == "user" and row["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID")
        rtype = getattr(reason, "_", "inputReportReasonOther")
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO peer_reports (user_id, peer_kind, peer_id, photo_id, reason, message, date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (me["id"], kind, row["id"], photo_id, rtype, message or "", int(time.time())),
        )
        conn.commit()
        logger.warning("Report from {u} on {k}:{p} ({r}) {m!r}", u=me["id"], k=kind, p=row["id"], r=rtype, m=message)
        return None

    @on("account.reportPeer")
    async def report_peer(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        return save_report(me, request.obj.peer, request.obj.reason, request.obj.message) or OK

    @on("account.reportProfilePhoto")
    async def report_profile_photo(client, request, session_id):
        me = me_or_none(client)
        if me is None:
            return unauth
        o = request.obj
        pid = g(o.photo_id, "id")
        if getattr(o.photo_id, "_", None) != "inputPhoto":
            return err(400, "PHOTO_ID_INVALID")
        return save_report(me, o.peer, o.reason, o.message, pid) or OK
