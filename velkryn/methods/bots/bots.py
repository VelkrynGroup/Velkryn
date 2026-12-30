"""bots.* - all 30 methods of the group, plus the storage and the hooks they need.

  commands / menu      setBotCommands, resetBotCommands, getBotCommands, setBotMenuButton, getBotMenuButton
  profile              setBotInfo, getBotInfo, setBotBroadcastDefaultAdminRights, setBotGroupDefaultAdminRights
  usernames            toggleUsername, reorderUsernames
  store previews       addPreviewMedia, editPreviewMedia, deletePreviewMedia, reorderPreviewMedias,
                       getPreviewInfo, getPreviewMedias
  messaging            canSendMessage, allowSendMessage
  custom requests      sendCustomRequest, invokeWebViewCustomMethod, answerWebhookJSONQuery
  mini apps            getPopularAppBots, checkDownloadFileParams
  emoji status         updateUserEmojiStatus, toggleUserEmojiStatusPermission
  business             getAdminedBots, updateStarRefProgram, setCustomVerification, getBotRecommendations

Who may call what (there is no BotFather in this project, so bot ownership is its own small table):

* *bot-only* methods (the caller must be logged in as a bot, otherwise ``USER_BOT_REQUIRED``):
  setBotCommands, resetBotCommands, getBotCommands, setBotMenuButton, getBotMenuButton,
  setBotBroadcastDefaultAdminRights, setBotGroupDefaultAdminRights, sendCustomRequest,
  answerWebhookJSONQuery, updateUserEmojiStatus.
* *bot or its owner* (a bot passes nothing / itself in ``bot``, an owner passes the bot; otherwise
  ``BOT_INVALID``): setBotInfo, getBotInfo, toggleUsername, reorderUsernames, add/edit/delete/reorder
  PreviewMedia, getPreviewInfo, updateStarRefProgram, setCustomVerification.
* *user* methods (the caller must not be a bot, otherwise ``USER_BOT_INVALID``): canSendMessage,
  allowSendMessage, invokeWebViewCustomMethod, toggleUserEmojiStatusPermission, getAdminedBots.
* open to everybody: getPreviewMedias, getPopularAppBots, getBotRecommendations, checkDownloadFileParams.

Admin / tool side (``tools/auth_admin.py`` has the CLI for the first two):
``set_bot_owner``, ``add_bot_username`` (collectible usernames), ``set_bot_verifier``,
``set_bot_privacy_policy``, ``register_custom_method`` (server-side handler for sendCustomRequest /
invokeWebViewCustomMethod), ``request_webhook_json`` (coroutine other server parts can use to ask a bot).

What this adds to the rest of the API (all wired by hooks, see ``user_fields`` / ``full_user_extras`` /
``chat_bot_infos`` / ``verification_*``): ``userFull.bot_info`` (description, commands for the viewer, menu
button, preview flag, verifier settings, privacy policy), ``bot_group_admin_rights`` /
``bot_broadcast_admin_rights``, ``bot_can_manage_emoji_status``, ``starref_program``, ``bot_verification``;
``user.usernames`` with collectible usernames, ``bot_has_main_app``, ``bot_verification_icon``; ``chatFull`` /
``channelFull`` ``bot_info`` for the bots in the chat and ``channelFull.bot_verification``.
Live updates: ``updateBotCommands``, ``updateBotMenuButton``, ``updateBotWebhookJSONQuery``,
``updateUserEmojiStatus`` + ``updateUser`` for profile / username / verification changes.
"""
from __future__ import annotations

import asyncio
from velkryn.utils.lane import wait_external
import json
import os
import re
import secrets
import time
from urllib.parse import urlsplit

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.messages.messages_ext as mx
import velkryn.methods.messages.messages_more as mm

_H = None
_PILT = None

BOT_TIMEOUT = float(os.environ.get("VELKRYN_BOT_TIMEOUT", "10"))
MAX_COMMANDS = 100
MAX_COMMAND_LEN = 32
MAX_COMMAND_DESCRIPTION = 256
MAX_NAME = 64
MAX_ABOUT = 120
MAX_DESCRIPTION = 512
MAX_PREVIEWS = 12
MAX_MENU_TEXT = 64
MAX_URL = 2048
MAX_VERIFICATION_DESCRIPTION = 70
MAX_STARREF_PERMILLE = 900
MAX_STARREF_MONTHS = 36
STARREF_END_DELAY = 24 * 3600
MAX_POPULAR = 100
MAX_RECOMMENDATIONS = 20
MAX_PUSH_FANOUT = 500
MAX_CUSTOM_JSON = 65536
MAX_FILE_NAME = 255

COMMAND_RE = re.compile(r"^[a-z0-9_]{1,32}$")
LANG_RE = re.compile(r"^(|[a-z]{2})$")
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
METHOD_RE = re.compile(r"^[A-Za-z0-9_.]{1,64}$")

SCOPES = {
    "botCommandScopeDefault": "default",
    "botCommandScopeUsers": "users",
    "botCommandScopeChats": "chats",
    "botCommandScopeChatAdmins": "chat_admins",
    "botCommandScopePeer": "peer",
    "botCommandScopePeerAdmins": "peer_admins",
    "botCommandScopePeerUser": "peer_user",
}

err = mm.err
g = mm.g
_now = mm._now
_q = mm._q
_exec = mm._exec
_ok = mm._ok
_bool = mm._bool


def _rid() -> int:
    return secrets.randbits(62) | 1


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bot_owners (
            bot_id   INTEGER PRIMARY KEY,
            owner_id INTEGER NOT NULL,
            date     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bot_owners_owner ON bot_owners(owner_id);
        CREATE TABLE IF NOT EXISTS bot_settings (
            bot_id             INTEGER PRIMARY KEY,
            group_rights       TEXT,
            broadcast_rights   TEXT,
            privacy_policy_url TEXT,
            main_username_pos  INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS bot_commands (
            bot_id   INTEGER NOT NULL,
            scope    TEXT NOT NULL,
            peer_id  INTEGER NOT NULL DEFAULT 0,
            user_id  INTEGER NOT NULL DEFAULT 0,
            lang     TEXT NOT NULL DEFAULT '',
            commands TEXT NOT NULL,
            PRIMARY KEY (bot_id, scope, peer_id, user_id, lang)
        );
        CREATE TABLE IF NOT EXISTS bot_menu_buttons (
            bot_id  INTEGER NOT NULL,
            user_id INTEGER NOT NULL DEFAULT 0,
            button  TEXT NOT NULL,
            PRIMARY KEY (bot_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS bot_info_texts (
            bot_id      INTEGER NOT NULL,
            lang        TEXT NOT NULL DEFAULT '',
            name        TEXT,
            about       TEXT,
            description TEXT,
            PRIMARY KEY (bot_id, lang)
        );
        CREATE TABLE IF NOT EXISTS bot_usernames (
            bot_id   INTEGER NOT NULL,
            username TEXT NOT NULL COLLATE NOCASE,
            active   INTEGER NOT NULL DEFAULT 1,
            pos      INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (bot_id, username)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_usernames_name ON bot_usernames(username COLLATE NOCASE);
        CREATE TABLE IF NOT EXISTS bot_send_allowed (
            user_id INTEGER NOT NULL,
            bot_id  INTEGER NOT NULL,
            date    INTEGER NOT NULL,
            PRIMARY KEY (user_id, bot_id)
        );
        CREATE TABLE IF NOT EXISTS bot_previews (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id     INTEGER NOT NULL,
            lang       TEXT NOT NULL DEFAULT '',
            media      TEXT NOT NULL,
            media_kind TEXT NOT NULL,
            media_id   INTEGER NOT NULL,
            pos        INTEGER NOT NULL DEFAULT 0,
            date       INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bot_previews ON bot_previews(bot_id, lang, pos);
        CREATE TABLE IF NOT EXISTS bot_emoji_perm (
            user_id INTEGER NOT NULL,
            bot_id  INTEGER NOT NULL,
            date    INTEGER NOT NULL,
            PRIMARY KEY (user_id, bot_id)
        );
        CREATE TABLE IF NOT EXISTS bot_star_ref (
            bot_id              INTEGER PRIMARY KEY,
            commission_permille INTEGER NOT NULL,
            duration_months     INTEGER,
            start_date          INTEGER NOT NULL,
            end_date            INTEGER
        );
        CREATE TABLE IF NOT EXISTS bot_verifier (
            bot_id                  INTEGER PRIMARY KEY,
            icon                    INTEGER NOT NULL DEFAULT 0,
            company                 TEXT NOT NULL DEFAULT '',
            can_modify_description  INTEGER NOT NULL DEFAULT 0,
            custom_description      TEXT
        );
        CREATE TABLE IF NOT EXISTS bot_verifications (
            bot_id      INTEGER NOT NULL,
            peer_kind   TEXT NOT NULL,
            peer_id     INTEGER NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            date        INTEGER NOT NULL,
            PRIMARY KEY (bot_id, peer_kind, peer_id)
        );
        CREATE INDEX IF NOT EXISTS idx_bot_verifications_peer ON bot_verifications(peer_kind, peer_id);
        """
    )
    conn.commit()


# --------------------------------------------------------------------------
# admin / tool side
# --------------------------------------------------------------------------

def _bot_row(bot_id: int) -> dict:
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot"):
        raise ValueError("not a bot")
    return bot


def set_bot_owner(bot_id: int, owner_id: int | None) -> None:
    """Make `owner_id` the owner of the bot (None removes the owner)."""
    _bot_row(bot_id)
    if owner_id is None:
        _exec("DELETE FROM bot_owners WHERE bot_id=?", (bot_id,))
        return
    owner = db.get_user(owner_id)
    if owner is None or owner.get("bot"):
        raise ValueError("owner must be a regular user")
    _exec("INSERT INTO bot_owners (bot_id, owner_id, date) VALUES (?,?,?) "
          "ON CONFLICT(bot_id) DO UPDATE SET owner_id=excluded.owner_id", (bot_id, owner_id, _now()))


def get_bot_owner(bot_id: int) -> int | None:
    r = _q("SELECT owner_id FROM bot_owners WHERE bot_id=?", (bot_id,)).fetchone()
    return r[0] if r else None


def _name_taken(username: str, exclude_bot: int | None = None) -> bool:
    if db.username_taken(username) or db.chat_username_taken(username):
        return True
    r = _q("SELECT bot_id FROM bot_usernames WHERE username=? COLLATE NOCASE", (username,)).fetchone()
    return r is not None and r[0] != exclude_bot


def add_bot_username(bot_id: int, username: str, active: bool = True) -> None:
    """Give the bot an extra (collectible-style) username next to its editable one."""
    _bot_row(bot_id)
    username = (username or "").lstrip("@")
    if not USERNAME_RE.match(username):
        raise ValueError("bad username")
    if _name_taken(username):
        raise ValueError("username already taken")
    pos = _q("SELECT COALESCE(MAX(pos), 0) + 1 FROM bot_usernames WHERE bot_id=?", (bot_id,)).fetchone()[0]
    _exec("INSERT INTO bot_usernames (bot_id, username, active, pos) VALUES (?,?,?,?)",
          (bot_id, username, 1 if active else 0, pos))


def set_bot_verifier(bot_id: int, icon_document_id: int, company: str, can_modify_custom_description: bool = False,
                     custom_description: str | None = None) -> None:
    """Turn the bot into a verifier (it may then call bots.setCustomVerification)."""
    _bot_row(bot_id)
    if custom_description is not None and len(custom_description) > MAX_VERIFICATION_DESCRIPTION:
        raise ValueError("description too long")
    _exec("INSERT INTO bot_verifier (bot_id, icon, company, can_modify_description, custom_description) "
          "VALUES (?,?,?,?,?) ON CONFLICT(bot_id) DO UPDATE SET icon=excluded.icon, company=excluded.company, "
          "can_modify_description=excluded.can_modify_description, custom_description=excluded.custom_description",
          (bot_id, int(icon_document_id), company or "", 1 if can_modify_custom_description else 0,
           custom_description))


def set_bot_privacy_policy(bot_id: int, url: str | None) -> None:
    _bot_row(bot_id)
    if url is not None and not _https_url(url):
        raise ValueError("url must be https")
    _exec("INSERT INTO bot_settings (bot_id, privacy_policy_url) VALUES (?,?) "
          "ON CONFLICT(bot_id) DO UPDATE SET privacy_policy_url=excluded.privacy_policy_url", (bot_id, url))


# server-side custom methods: name -> fn(ctx: dict, params: Any) -> JSON-able (sync or async).
# ctx = {"bot": row, "user": row | None}   (user is None for sendCustomRequest)
CUSTOM_METHODS: dict = {}


def register_custom_method(name: str, fn) -> None:
    if not METHOD_RE.match(name or ""):
        raise ValueError("bad method name")
    CUSTOM_METHODS[name] = fn


def _builtin_ping(ctx, params):
    return {"ok": True, "date": _now(), "bot_id": ctx["bot"]["id"]}


CUSTOM_METHODS["velkryn.ping"] = _builtin_ping

# queries waiting for a bot's answerWebhookJSONQuery
_WEBHOOK_PENDING: dict[int, dict] = {}


async def request_webhook_json(bot_id: int, data, timeout: float | None = None, user: dict | None = None) -> str:
    """Send `data` (str or JSON-able) to the bot as updateBotWebhookJSONQuery and wait for its answer
    (a JSON string). Raises asyncio.TimeoutError when the bot does not answer, LookupError if it is offline."""
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot") or not _has_sessions(bot_id):
        raise LookupError("bot offline")
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    t = BOT_TIMEOUT if timeout is None else timeout
    qid = _rid()
    fut = asyncio.get_running_loop().create_future()
    _WEBHOOK_PENDING[qid] = {"bot": bot_id, "fut": fut}
    upd = TL.from_dict({"_": "updateBotWebhookJSONQuery", "query_id": qid,
                        "data": TL.from_dict({"_": "dataJSON", "data": payload}), "timeout": max(1, int(t))})
    try:
        await _push(bot_id, [upd], user or bot)
        return await wait_external(fut, t)
    finally:
        _WEBHOOK_PENDING.pop(qid, None)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _has_sessions(user_id: int) -> bool:
    try:
        return bool(db.get_sessions_for_user(user_id))
    except Exception:
        return False


async def _push(user_id: int, ups: list, via: dict) -> None:
    users = _H.users_tl_for_ids([via["id"], user_id], via)
    env = TL.from_dict(_H.build_updates(ups, users, [], _now()))
    await _PILT.push_to_users({user_id}, env)


def _https_url(url) -> bool:
    try:
        p = urlsplit(url or "")
    except ValueError:
        return False
    return p.scheme == "https" and bool(p.hostname) and len(url) <= MAX_URL


def _json_ok(text) -> bool:
    if not isinstance(text, str) or len(text) > MAX_CUSTOM_JSON:
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _norm_lang(lang) -> str | None:
    lang = (lang or "").strip().lower()
    return lang if LANG_RE.match(lang) else None


def _data_json(obj) -> dict:
    return {"_": "dataJSON", "data": obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)}


def _cmd_tl(c: dict) -> TL:
    return TL.from_dict({"_": "botCommand", "command": c["command"], "description": c["description"]})


# ---- commands --------------------------------------------------------------------------------------

def _stored_commands(bot_id: int, scope: str, peer_id: int, user_id: int, lang: str):
    """Commands stored for exactly this scope key; the requested language first, then the default one."""
    for lg in ((lang, "") if lang else ("",)):
        r = _q("SELECT commands FROM bot_commands WHERE bot_id=? AND scope=? AND peer_id=? AND user_id=? AND lang=?",
               (bot_id, scope, peer_id, user_id, lg)).fetchone()
        if r:
            return json.loads(r[0])
    return None


def effective_commands(bot_id: int, viewer_id: int, chat_id: int | None = None, lang: str = "",
                       viewer_is_admin: bool = False) -> list[dict]:
    """The command list `viewer_id` sees for the bot in a private chat (chat_id None) or in a group/channel.
    Priority (like Telegram): peer+user > peer admins > peer > chat admins > chats|users > default."""
    order: list[tuple] = []
    if chat_id is None:
        order += [("peer_user", viewer_id, viewer_id), ("peer", viewer_id, 0), ("users", 0, 0)]
    else:
        order.append(("peer_user", chat_id, viewer_id))
        if viewer_is_admin:
            order.append(("peer_admins", chat_id, 0))
        order.append(("peer", chat_id, 0))
        if viewer_is_admin:
            order.append(("chat_admins", 0, 0))
        order.append(("chats", 0, 0))
    order.append(("default", 0, 0))
    for scope, peer_id, user_id in order:
        cmds = _stored_commands(bot_id, scope, peer_id, user_id, lang)
        if cmds is not None:
            return cmds
    return []


def _is_chat_admin(chat_id: int, user_id: int) -> bool:
    r = _q("SELECT is_creator, is_admin FROM chat_participants WHERE chat_id=? AND user_id=?",
           (chat_id, user_id)).fetchone()
    return bool(r and (r[0] or r[1]))


# ---- profile texts ---------------------------------------------------------------------------------

def _info_row(bot_id: int, lang: str) -> dict:
    r = _q("SELECT * FROM bot_info_texts WHERE bot_id=? AND lang=?", (bot_id, lang)).fetchone()
    return dict(r) if r else {}


def info_texts(bot: dict, lang: str = "") -> dict:
    """name / about / description for a language. The default language ('') is backed by the account itself."""
    row = _info_row(bot["id"], lang)
    if lang == "":
        return {"name": bot["first_name"] or "", "about": bot.get("about") or "",
                "description": row.get("description") or ""}
    return {"name": row.get("name") or "", "about": row.get("about") or "",
            "description": row.get("description") or ""}


def _settings(bot_id: int) -> dict:
    r = _q("SELECT * FROM bot_settings WHERE bot_id=?", (bot_id,)).fetchone()
    return dict(r) if r else {"bot_id": bot_id, "group_rights": None, "broadcast_rights": None,
                              "privacy_policy_url": None, "main_username_pos": 0}


def _set_setting(bot_id: int, **cols) -> None:
    _exec("INSERT OR IGNORE INTO bot_settings (bot_id) VALUES (?)", (bot_id,))
    sets = ", ".join(f"{k}=?" for k in cols)
    _exec(f"UPDATE bot_settings SET {sets} WHERE bot_id=?", (*cols.values(), bot_id))


# ---- menu button -----------------------------------------------------------------------------------

def _menu_button(bot_id: int, user_id: int) -> dict:
    for uid in ((user_id, 0) if user_id else (0,)):
        r = _q("SELECT button FROM bot_menu_buttons WHERE bot_id=? AND user_id=?", (bot_id, uid)).fetchone()
        if r:
            return json.loads(r[0])
    return {"_": "botMenuButtonDefault"}


def _menu_tl(b: dict) -> TL:
    return TL.from_dict(dict(b))


# ---- usernames -------------------------------------------------------------------------------------

def usernames_of(bot: dict) -> list[dict]:
    """[{username, active, editable}] - active ones first, each group in the bot's chosen order."""
    items = []
    if bot.get("username"):
        items.append({"username": bot["username"], "active": True, "editable": True,
                      "pos": _settings(bot["id"])["main_username_pos"]})
    for r in _q("SELECT username, active, pos FROM bot_usernames WHERE bot_id=?", (bot["id"],)).fetchall():
        items.append({"username": r["username"], "active": bool(r["active"]), "editable": False, "pos": r["pos"]})
    items.sort(key=lambda i: (not i["active"], i["pos"], not i["editable"], i["username"].lower()))
    return items


def _usernames_tl(bot: dict) -> list[TL]:
    return [TL.from_dict({"_": "username", "editable": i["editable"], "active": i["active"],
                          "deletable": not i["editable"], "username": i["username"]}) for i in usernames_of(bot)]


def user_by_extra_username(name: str) -> dict | None:
    """contacts.resolveUsername hook: a bot reached through one of its extra *active* usernames."""
    r = _q("SELECT bot_id FROM bot_usernames WHERE username=? COLLATE NOCASE AND active=1", (name,)).fetchone()
    return db.get_user(r[0]) if r else None


# ---- previews --------------------------------------------------------------------------------------

def _preview_rows(bot_id: int, lang: str) -> list[dict]:
    return [dict(r) for r in _q("SELECT * FROM bot_previews WHERE bot_id=? AND lang=? ORDER BY pos, id",
                                (bot_id, lang)).fetchall()]


def _preview_tl(row: dict) -> TL:
    media = _H.build_message_media_tl({"media": row["media"], "media_kind": row["media_kind"]})
    return TL.from_dict({"_": "botPreviewMedia", "date": row["date"],
                         "media": media if media is not None else TL.from_dict({"_": "messageMediaEmpty"})})


def _media_ref(m) -> int | None:
    """Photo / document id an InputMedia points at (None if it is an upload or something else)."""
    t = getattr(m, "_", "")
    inner = getattr(m, "id", None)
    if t in ("inputMediaPhoto", "inputMediaDocument") and inner is not None:
        return getattr(inner, "id", None)
    return None


# ---- verification ----------------------------------------------------------------------------------

def _verification_row(peer_kind: str, peer_id: int):
    r = _q("SELECT v.*, f.icon AS icon FROM bot_verifications v JOIN bot_verifier f ON f.bot_id = v.bot_id "
           "WHERE v.peer_kind=? AND v.peer_id=? ORDER BY v.date DESC LIMIT 1", (peer_kind, peer_id)).fetchone()
    return dict(r) if r else None


def verification_icon(peer_kind: str, peer_id: int) -> int | None:
    r = _verification_row(peer_kind, peer_id)
    return r["icon"] if r and r["icon"] else None


def verification_tl(peer_kind: str, peer_id: int) -> TL | None:
    r = _verification_row(peer_kind, peer_id)
    if r is None:
        return None
    return TL.from_dict({"_": "botVerification", "bot_id": r["bot_id"], "icon": r["icon"],
                         "description": r["description"]})


# ---- star ref --------------------------------------------------------------------------------------

def _starref_row(bot_id: int):
    r = _q("SELECT * FROM bot_star_ref WHERE bot_id=?", (bot_id,)).fetchone()
    return dict(r) if r else None


def _starref_tl(row: dict) -> TL:
    d = {"_": "starRefProgram", "bot_id": row["bot_id"], "commission_permille": row["commission_permille"]}
    if row.get("duration_months"):
        d["duration_months"] = row["duration_months"]
    if row.get("end_date"):
        d["end_date"] = row["end_date"]
    return TL.from_dict(d)


def _starref_active(row) -> bool:
    return bool(row) and row["commission_permille"] > 0 and (not row["end_date"] or row["end_date"] > _now())


# ---- hooks used by __main__ / account_ext / contacts -----------------------------------------------

def _table_exists(name: str) -> bool:
    return bool(_q("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def user_fields(u: dict) -> dict:
    """Extra keys for to_tl_user: collectible usernames, main app flag, verification badge."""
    out: dict = {}
    if u.get("deleted"):
        return out
    if u.get("bot"):
        if _q("SELECT 1 FROM bot_usernames WHERE bot_id=? LIMIT 1", (u["id"],)).fetchone():
            out["usernames"] = _usernames_tl(u)
        if (_q("SELECT 1 FROM web_apps WHERE bot_id=? LIMIT 1", (u["id"],)).fetchone()
                or _q("SELECT 1 FROM bot_apps WHERE bot_id=? LIMIT 1", (u["id"],)).fetchone()):
            out["bot_has_main_app"] = True
        try:  # monthly-ish "N monthly users" label: distinct users who exchanged messages with the bot (capped by the query)
            n = _q("SELECT COUNT(*) FROM (SELECT from_user_id AS u FROM messages WHERE to_user_id=? "
                   "UNION SELECT to_user_id FROM messages WHERE from_user_id=? AND to_user_id IS NOT NULL)",
                   (u["id"], u["id"])).fetchone()[0]
            if n and n > 1:
                out["bot_active_users"] = int(n) - 1 if n > 1 else int(n)
        except Exception:
            pass
        out["bot_guard"] = True   # layer 227: any bot can vet join requests (channels.toggleJoinRequest guard_bot)
        # layer 225 user flags (flags2.18 / flags2.19)
        try:
            if _q("SELECT 1 FROM managed_bots WHERE manager_id=? LIMIT 1", (u["id"],)).fetchone():
                out["bot_can_manage_bots"] = True
        except Exception:  # managed_bots is created lazily by messages/layer224.py
            pass
        if os.environ.get("VELKRYN_GUEST_CHAT", "1") != "0":
            r = _q("SELECT restricted FROM bot_access WHERE bot_id=?", (u["id"],)).fetchone() if _table_exists("bot_access") else None
            if not (r and r[0]):  # a bot restricted to its owner is not offered to everybody as a guest-mode bot
                out["bot_guestchat"] = True
    icon = verification_icon("user", u["id"])
    if icon:
        out["bot_verification_icon"] = icon
    return out


def bot_info_tl(bot: dict, viewer_id: int, chat_id: int | None = None, lang: str = "") -> TL:
    d: dict = {"_": "botInfo", "user_id": bot["id"]}
    desc = info_texts(bot, lang)["description"] or info_texts(bot, "")["description"]
    if desc:
        d["description"] = desc
    admin = chat_id is not None and _is_chat_admin(chat_id, viewer_id)
    cmds = effective_commands(bot["id"], viewer_id, chat_id, lang, admin)
    if cmds:
        d["commands"] = [_cmd_tl(c) for c in cmds]
    if chat_id is None:
        mb = _menu_button(bot["id"], viewer_id)
        if mb.get("_") != "botMenuButtonDefault":
            d["menu_button"] = _menu_tl(mb)
    st = _settings(bot["id"])
    if st.get("privacy_policy_url"):
        d["privacy_policy_url"] = st["privacy_policy_url"]
    if _q("SELECT 1 FROM bot_previews WHERE bot_id=? LIMIT 1", (bot["id"],)).fetchone():
        d["has_preview_medias"] = True
    v = _q("SELECT * FROM bot_verifier WHERE bot_id=?", (bot["id"],)).fetchone()
    if v:
        vs = {"_": "botVerifierSettings", "can_modify_custom_description": bool(v["can_modify_description"]),
              "icon": v["icon"], "company": v["company"]}
        if v["custom_description"]:
            vs["custom_description"] = v["custom_description"]
        d["verifier_settings"] = TL.from_dict(vs)
    return TL.from_dict(d)


def full_user_extras(me: dict, target: dict) -> dict:
    """Extra keys for userFull."""
    out: dict = {}
    if target.get("bot") and not target.get("deleted"):
        out["bot_info"] = bot_info_tl(target, me["id"])
        st = _settings(target["id"])
        if st.get("group_rights"):
            out["bot_group_admin_rights"] = TL.from_dict(json.loads(st["group_rights"]))
        if st.get("broadcast_rights"):
            out["bot_broadcast_admin_rights"] = TL.from_dict(json.loads(st["broadcast_rights"]))
        if _q("SELECT 1 FROM bot_emoji_perm WHERE user_id=? AND bot_id=?", (me["id"], target["id"])).fetchone():
            out["bot_can_manage_emoji_status"] = True
        sr = _starref_row(target["id"])
        if _starref_active(sr):
            out["starref_program"] = _starref_tl(sr)
    v = verification_tl("user", target["id"])
    if v is not None:
        out["bot_verification"] = v
    return out


def chat_bot_infos(chat_id: int, viewer_id: int) -> list[TL]:
    """botInfo for every bot that is a member of the group / channel."""
    out = []
    for r in _q("SELECT p.user_id FROM chat_participants p JOIN users u ON u.id = p.user_id "
                "WHERE p.chat_id=? AND u.bot=1 AND u.deleted=0 ORDER BY p.date", (chat_id,)).fetchall():
        bot = db.get_user(r[0])
        if bot is not None:
            out.append(bot_info_tl(bot, viewer_id, chat_id))
    return out


# --------------------------------------------------------------------------
# register
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    add = pilt.on_message

    def need_user(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def need_bot(client):
        me, e = need_user(client)
        if e:
            return None, e
        if not me.get("bot"):
            return None, err(400, "USER_BOT_REQUIRED")
        return me, None

    def need_human(client):
        me, e = need_user(client)
        if e:
            return None, e
        if me.get("bot"):
            return None, err(400, "USER_BOT_INVALID")
        return me, None

    def is_empty_input(inp) -> bool:
        return inp is None or getattr(inp, "_", "") == "inputUserEmpty"

    def target_bot(client, inp):
        """Bot the call is about: the bot itself, or a bot owned by the (human) caller."""
        me, e = need_user(client)
        if e:
            return None, e
        if me.get("bot"):
            if is_empty_input(inp) or inp._ == "inputUserSelf":
                return me, None
            u = helpers.resolve_input_user(inp, me)
            return (me, None) if u is not None and u["id"] == me["id"] else (None, err(400, "BOT_INVALID"))
        if is_empty_input(inp):
            return None, err(400, "USER_BOT_REQUIRED")
        u = helpers.resolve_input_user(inp, me)
        if u is None or not u.get("bot") or u.get("deleted") or get_bot_owner(u["id"]) != me["id"]:
            return None, err(400, "BOT_INVALID")
        return u, None

    def any_bot(me, inp):
        """A bot named by any user (no ownership needed)."""
        if is_empty_input(inp):
            return None, err(400, "BOT_INVALID")
        u = helpers.resolve_input_user(inp, me)
        if u is None or not u.get("bot") or u.get("deleted"):
            return None, err(400, "BOT_INVALID")
        return u, None

    async def user_changed(client, subject_id: int) -> None:
        u = db.get_user(subject_id)
        if u is not None:
            await helpers.push_user_changed(client, u)

    # ============================ commands ===============================================================

    def parse_scope(me, scope):
        """-> (key=(scope, peer_id, user_id), affected-users hint, error)."""
        name = SCOPES.get(getattr(scope, "_", ""))
        if name is None:
            return None, None, err(400, "BOT_COMMAND_SCOPE_INVALID")
        if name in ("default", "users", "chats", "chat_admins"):
            return (name, 0, 0), None, None
        r = helpers.resolve_input_peer(scope.peer, me)
        if r is None:
            return None, None, err(400, "PEER_ID_INVALID")
        kind, target = r
        if kind == "chat" and not db.is_chat_member(target["id"], me["id"]):
            return None, None, err(400, "PEER_ID_INVALID")
        user_id = 0
        if name == "peer_user":
            u = helpers.resolve_input_user(scope.user_id, me)
            if u is None:
                return None, None, err(400, "USER_ID_INVALID")
            user_id = u["id"]
        return (name, target["id"], user_id), (kind, target), None

    def affected_viewers(bot_id: int, key, hint) -> list[tuple[int, int | None]]:
        """[(viewer_id, chat_id|None)] whose command list may have changed."""
        scope, peer_id, user_id = key
        out: list[tuple[int, int | None]] = []
        if scope == "peer_user":
            out.append((user_id, None if hint and hint[0] == "user" else peer_id))
        elif scope in ("peer", "peer_admins"):
            if hint and hint[0] == "user":
                out.append((peer_id, None))
            else:
                for p in db.get_chat_participants(peer_id)[:MAX_PUSH_FANOUT]:
                    if p["user_id"] != bot_id:
                        out.append((p["user_id"], peer_id))
        elif scope in ("chats", "chat_admins"):
            # every group the bot is a member of; for chat_admins only that group's admins see the change
            budget = MAX_PUSH_FANOUT
            for cr in _q("SELECT chat_id FROM chat_participants WHERE user_id=?", (bot_id,)).fetchall():
                for p in db.get_chat_participants(cr[0]):
                    if budget <= 0:
                        break
                    if p["user_id"] == bot_id:
                        continue
                    if scope == "chat_admins" and not _is_chat_admin(cr[0], p["user_id"]):
                        continue
                    out.append((p["user_id"], cr[0]))
                    budget -= 1
        elif scope in ("default", "users"):
            rows = _q("SELECT DISTINCT from_user_id AS u FROM messages WHERE to_user_id=? "
                      "UNION SELECT DISTINCT to_user_id FROM messages WHERE from_user_id=? AND to_user_id IS NOT NULL "
                      "LIMIT ?", (bot_id, bot_id, MAX_PUSH_FANOUT)).fetchall()
            out = [(r[0], None) for r in rows if r[0] != bot_id]
        return out

    async def push_commands(bot: dict, key, hint) -> None:
        try:
            for viewer, chat_id in affected_viewers(bot["id"], key, hint):
                admin = chat_id is not None and _is_chat_admin(chat_id, viewer)
                cmds = effective_commands(bot["id"], viewer, chat_id, "", admin)
                peer = ({"_": "peerUser", "user_id": bot["id"]} if chat_id is None
                        else mm._peer_dict("chat", chat_id))
                upd = TL.from_dict({"_": "updateBotCommands", "peer": TL.from_dict(peer), "bot_id": bot["id"],
                                    "commands": [_cmd_tl(c) for c in cmds]})
                await _push(viewer, [upd], bot)
        except Exception:
            logger.exception("updateBotCommands push failed")

    @add("bots.setBotCommands")
    async def set_bot_commands(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        lang = _norm_lang(o.lang_code)
        if lang is None:
            return err(400, "LANG_CODE_INVALID")
        key, hint, e = parse_scope(me, o.scope)
        if e:
            return e
        cmds, seen = [], set()
        for c in o.commands:
            name, desc = c.command or "", c.description or ""
            if not COMMAND_RE.match(name) or name in seen:
                return err(400, "BOT_COMMAND_INVALID")
            if not 1 <= len(desc) <= MAX_COMMAND_DESCRIPTION:
                return err(400, "BOT_COMMAND_DESCRIPTION_INVALID")
            seen.add(name)
            cmds.append({"command": name, "description": desc})
        if len(cmds) > MAX_COMMANDS:
            return err(400, "COMMANDS_TOO_MUCH")
        if cmds:
            _exec("INSERT INTO bot_commands (bot_id, scope, peer_id, user_id, lang, commands) VALUES (?,?,?,?,?,?) "
                  "ON CONFLICT(bot_id, scope, peer_id, user_id, lang) DO UPDATE SET commands=excluded.commands",
                  (me["id"], *key, lang, json.dumps(cmds, ensure_ascii=False)))
        else:
            _exec("DELETE FROM bot_commands WHERE bot_id=? AND scope=? AND peer_id=? AND user_id=? AND lang=?",
                  (me["id"], *key, lang))
        await push_commands(me, key, hint)
        return _ok()

    @add("bots.resetBotCommands")
    async def reset_bot_commands(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        lang = _norm_lang(request.obj.lang_code)
        if lang is None:
            return err(400, "LANG_CODE_INVALID")
        key, hint, e = parse_scope(me, request.obj.scope)
        if e:
            return e
        _exec("DELETE FROM bot_commands WHERE bot_id=? AND scope=? AND peer_id=? AND user_id=? AND lang=?",
              (me["id"], *key, lang))
        await push_commands(me, key, hint)
        return _ok()

    @add("bots.getBotCommands")
    async def get_bot_commands(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        lang = _norm_lang(request.obj.lang_code)
        if lang is None:
            return err(400, "LANG_CODE_INVALID")
        key, hint, e = parse_scope(me, request.obj.scope)
        if e:
            return e
        r = _q("SELECT commands FROM bot_commands WHERE bot_id=? AND scope=? AND peer_id=? AND user_id=? AND lang=?",
               (me["id"], *key, lang)).fetchone()
        return {"_": "vector", "data": [_cmd_tl(c) for c in (json.loads(r[0]) if r else [])]}

    # ============================ menu button ============================================================

    def menu_target(me, inp):
        """inputUserEmpty -> 0 (default for everybody); otherwise the user id."""
        if is_empty_input(inp):
            return 0, None
        u = helpers.resolve_input_user(inp, me)
        if u is None or u.get("bot"):
            return None, err(400, "USER_ID_INVALID")
        return u["id"], None

    @add("bots.setBotMenuButton")
    async def set_bot_menu_button(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        uid, e = menu_target(me, request.obj.user_id)
        if e:
            return e
        b = request.obj.button
        t = getattr(b, "_", "")
        if t == "botMenuButton":
            text, url = b.text or "", b.url or ""
            if not 1 <= len(text) <= MAX_MENU_TEXT:
                return err(400, "BUTTON_TEXT_INVALID")
            if not _https_url(url):
                return err(400, "URL_INVALID")
            data = {"_": "botMenuButton", "text": text, "url": url}
        elif t in ("botMenuButtonDefault", "botMenuButtonCommands"):
            data = {"_": t}
        else:
            return err(400, "BUTTON_INVALID")
        if uid and t == "botMenuButtonDefault":      # back to whatever the default is
            _exec("DELETE FROM bot_menu_buttons WHERE bot_id=? AND user_id=?", (me["id"], uid))
        else:
            _exec("INSERT INTO bot_menu_buttons (bot_id, user_id, button) VALUES (?,?,?) "
                  "ON CONFLICT(bot_id, user_id) DO UPDATE SET button=excluded.button",
                  (me["id"], uid, json.dumps(data)))
        try:
            if uid:
                await _push(uid, [TL.from_dict({"_": "updateBotMenuButton", "bot_id": me["id"],
                                                "button": _menu_tl(_menu_button(me["id"], uid))})], me)
            else:
                for viewer, _c in affected_viewers(me["id"], ("default", 0, 0), None):
                    await _push(viewer, [TL.from_dict({"_": "updateBotMenuButton", "bot_id": me["id"],
                                                       "button": _menu_tl(_menu_button(me["id"], viewer))})], me)
        except Exception:
            logger.exception("updateBotMenuButton push failed")
        return _ok()

    @add("bots.getBotMenuButton")
    async def get_bot_menu_button(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        uid, e = menu_target(me, request.obj.user_id)
        if e:
            return e
        return _menu_tl(_menu_button(me["id"], uid))

    # ============================ default admin rights ===================================================

    def rights_json(rights) -> str:
        d = rights._get_recursive_dict() if isinstance(rights, TL) else dict(rights)
        d["_"] = "chatAdminRights"
        return json.dumps(d)

    @add("bots.setBotBroadcastDefaultAdminRights")
    async def set_broadcast_rights(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        _set_setting(me["id"], broadcast_rights=rights_json(request.obj.admin_rights))
        await user_changed(client, me["id"])
        return _ok()

    @add("bots.setBotGroupDefaultAdminRights")
    async def set_group_rights(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        _set_setting(me["id"], group_rights=rights_json(request.obj.admin_rights))
        await user_changed(client, me["id"])
        return _ok()

    # ============================ profile texts ==========================================================

    @add("bots.setBotInfo")
    async def set_bot_info(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, g(o, "bot", None))
        if e:
            return e
        lang = _norm_lang(o.lang_code)
        if lang is None:
            return err(400, "LANG_CODE_INVALID")
        name, about, desc = g(o, "name", None), g(o, "about", None), g(o, "description", None)
        if name is not None and (lang == "" and not name.strip() or len(name) > MAX_NAME):
            return err(400, "FIRSTNAME_INVALID")
        if about is not None and len(about) > MAX_ABOUT:
            return err(400, "ABOUT_TOO_LONG")
        if desc is not None and len(desc) > MAX_DESCRIPTION:
            return err(400, "DESCRIPTION_TOO_LONG")
        changed_user = False
        if lang == "":
            if name is not None and name != bot["first_name"]:
                db.update_profile(bot["id"], first_name=name)
                changed_user = True
            if about is not None and about != (bot.get("about") or ""):
                db.update_profile(bot["id"], about=about)
                changed_user = True
            if desc is not None:
                _exec("INSERT INTO bot_info_texts (bot_id, lang, description) VALUES (?,?,?) "
                      "ON CONFLICT(bot_id, lang) DO UPDATE SET description=excluded.description",
                      (bot["id"], "", desc))
        else:
            _exec("INSERT OR IGNORE INTO bot_info_texts (bot_id, lang) VALUES (?,?)", (bot["id"], lang))
            for col, val in (("name", name), ("about", about), ("description", desc)):
                if val is not None:
                    _exec(f"UPDATE bot_info_texts SET {col}=? WHERE bot_id=? AND lang=?", (val, bot["id"], lang))
            row = _info_row(bot["id"], lang)
            if not any(row.get(c) for c in ("name", "about", "description")):
                _exec("DELETE FROM bot_info_texts WHERE bot_id=? AND lang=?", (bot["id"], lang))
        if changed_user or desc is not None:
            await user_changed(client, bot["id"])
        return _ok()

    @add("bots.getBotInfo")
    async def get_bot_info(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, g(o, "bot", None))
        if e:
            return e
        lang = _norm_lang(o.lang_code)
        if lang is None:
            return err(400, "LANG_CODE_INVALID")
        t = info_texts(bot, lang)
        return {"_": "bots.botInfo", "name": t["name"], "about": t["about"], "description": t["description"]}

    # ============================ usernames ==============================================================

    @add("bots.toggleUsername")
    async def toggle_username(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, o.bot)
        if e:
            return e
        name = (o.username or "").lstrip("@")
        want = _bool(o.active)
        cur = next((i for i in usernames_of(bot) if i["username"].lower() == name.lower()), None)
        if cur is None:
            return err(400, "USERNAME_INVALID")
        if cur["editable"]:      # the one editable @username cannot be switched off
            return err(400, "USERNAME_NOT_MODIFIED") if want else err(400, "USERNAME_INVALID")
        if cur["active"] == want:
            return err(400, "USERNAME_NOT_MODIFIED")
        pos = _q("SELECT COALESCE(MAX(pos), 0) + 1 FROM bot_usernames WHERE bot_id=?", (bot["id"],)).fetchone()[0]
        _exec("UPDATE bot_usernames SET active=?, pos=? WHERE bot_id=? AND username=? COLLATE NOCASE",
              (1 if want else 0, pos, bot["id"], name))
        await user_changed(client, bot["id"])
        return _ok()

    @add("bots.addUsername")
    async def add_username(client, request, session_id):  # layer 231
        o = request.obj
        bot, e = target_bot(client, o.bot)
        if e:
            return e
        name = (o.username or "").lstrip("@")
        if not USERNAME_RE.match(name):
            return err(400, "USERNAME_INVALID")
        if _name_taken(name):
            return err(400, "USERNAME_OCCUPIED")
        if len([i for i in usernames_of(bot) if not i["editable"]]) >= 10:
            return err(400, "USERNAMES_ACTIVE_TOO_MUCH")
        add_bot_username(bot["id"], name, True)
        await user_changed(client, bot["id"])
        return _ok()

    @add("bots.removeUsername")
    async def remove_username(client, request, session_id):  # layer 231
        o = request.obj
        bot, e = target_bot(client, o.bot)
        if e:
            return e
        name = (o.username or "").lstrip("@")
        cur = next((i for i in usernames_of(bot) if i["username"].lower() == name.lower()), None)
        if cur is None:
            return err(400, "USERNAME_INVALID")
        if cur["editable"]:
            return err(400, "USERNAME_NOT_MODIFIED")  # the main @username is changed with account.updateUsername-like flow
        _exec("DELETE FROM bot_usernames WHERE bot_id=? AND username=? COLLATE NOCASE", (bot["id"], name))
        await user_changed(client, bot["id"])
        return _ok()

    @add("bots.reorderUsernames")
    async def reorder_usernames(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, o.bot)
        if e:
            return e
        order = [x.lstrip("@") for x in o.order]
        lowered = [x.lower() for x in order]
        active = {i["username"].lower(): i for i in usernames_of(bot) if i["active"]}
        if len(set(lowered)) != len(lowered) or set(lowered) != set(active):
            return err(400, "USERNAME_INVALID")
        for pos, low in enumerate(lowered):
            if active[low]["editable"]:
                _set_setting(bot["id"], main_username_pos=pos)
            else:
                _exec("UPDATE bot_usernames SET pos=? WHERE bot_id=? AND username=? COLLATE NOCASE",
                      (pos, bot["id"], low))
        await user_changed(client, bot["id"])
        return _ok()

    # ============================ store previews =========================================================

    def check_preview_media(me, media):
        md, kind, e = helpers.resolve_input_media(media, me)
        if e:
            return None, None, None, err(400, "MEDIA_INVALID")
        if kind not in ("photo", "video"):
            return None, None, None, err(400, "MEDIA_INVALID")
        return md, kind, md["id"], None

    def find_preview(bot_id: int, lang: str, media):
        ref = _media_ref(media)
        if ref is None:
            return None
        for r in _preview_rows(bot_id, lang):
            if r["media_id"] == ref:
                return r
        return None

    def preview_ctx(client, o):
        bot, e = target_bot(client, o.bot)
        if e:
            return None, None, e
        lang = _norm_lang(o.lang_code)
        if lang is None:
            return None, None, err(400, "LANG_CODE_INVALID")
        return bot, lang, None

    @add("bots.addPreviewMedia")
    async def add_preview_media(client, request, session_id):
        o = request.obj
        bot, lang, e = preview_ctx(client, o)
        if e:
            return e
        me = helpers.current_user(client)
        if len(_preview_rows(bot["id"], lang)) >= MAX_PREVIEWS:
            return err(400, "PREVIEWS_TOO_MUCH")
        md, kind, mid, e = check_preview_media(me, o.media)
        if e:
            return e
        pos = _q("SELECT COALESCE(MAX(pos), 0) + 1 FROM bot_previews WHERE bot_id=? AND lang=?",
                 (bot["id"], lang)).fetchone()[0]
        cur = _exec("INSERT INTO bot_previews (bot_id, lang, media, media_kind, media_id, pos, date) "
                    "VALUES (?,?,?,?,?,?,?)", (bot["id"], lang, json.dumps(md), kind, mid, pos, _now()))
        row = dict(_q("SELECT * FROM bot_previews WHERE id=?", (cur.lastrowid,)).fetchone())
        await user_changed(client, bot["id"])
        return _preview_tl(row)

    @add("bots.editPreviewMedia")
    async def edit_preview_media(client, request, session_id):
        o = request.obj
        bot, lang, e = preview_ctx(client, o)
        if e:
            return e
        me = helpers.current_user(client)
        old = find_preview(bot["id"], lang, o.media)
        if old is None:
            return err(400, "MEDIA_INVALID")
        md, kind, mid, e = check_preview_media(me, o.new_media)
        if e:
            return err(400, "MEDIA_NEW_INVALID")
        _exec("UPDATE bot_previews SET media=?, media_kind=?, media_id=?, date=? WHERE id=?",
              (json.dumps(md), kind, mid, _now(), old["id"]))
        row = dict(_q("SELECT * FROM bot_previews WHERE id=?", (old["id"],)).fetchone())
        await user_changed(client, bot["id"])
        return _preview_tl(row)

    @add("bots.deletePreviewMedia")
    async def delete_preview_media(client, request, session_id):
        o = request.obj
        bot, lang, e = preview_ctx(client, o)
        if e:
            return e
        rows = []
        for m in o.media:
            r = find_preview(bot["id"], lang, m)
            if r is None:
                return err(400, "MEDIA_INVALID")
            rows.append(r)
        for r in rows:
            _exec("DELETE FROM bot_previews WHERE id=?", (r["id"],))
        await user_changed(client, bot["id"])
        return _ok()

    @add("bots.reorderPreviewMedias")
    async def reorder_preview_medias(client, request, session_id):
        o = request.obj
        bot, lang, e = preview_ctx(client, o)
        if e:
            return e
        rows = [find_preview(bot["id"], lang, m) for m in o.order]
        ids = [r["id"] if r else None for r in rows]
        have = {r["id"] for r in _preview_rows(bot["id"], lang)}
        if None in ids or len(set(ids)) != len(ids) or set(ids) != have:
            return err(400, "MEDIA_INVALID")
        for pos, pid in enumerate(ids):
            _exec("UPDATE bot_previews SET pos=? WHERE id=?", (pos, pid))
        return _ok()

    @add("bots.getPreviewInfo")
    async def get_preview_info(client, request, session_id):
        o = request.obj
        bot, lang, e = preview_ctx(client, o)
        if e:
            return e
        langs = [r[0] for r in _q("SELECT DISTINCT lang FROM bot_previews WHERE bot_id=? ORDER BY lang",
                                  (bot["id"],)).fetchall()]
        return {"_": "bots.previewInfo", "media": [_preview_tl(r) for r in _preview_rows(bot["id"], lang)],
                "lang_codes": langs}

    @add("bots.getPreviewMedias")
    async def get_preview_medias(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        bot, e = any_bot(me, request.obj.bot)
        if e:
            return e
        rows = _preview_rows(bot["id"], "")
        return {"_": "vector", "data": [_preview_tl(r) for r in rows]}

    # ============================ send permission ========================================================

    def can_send(user_id: int, bot_id: int) -> bool:
        if db.is_blocked(user_id, bot_id):
            return False
        if _q("SELECT 1 FROM bot_send_allowed WHERE user_id=? AND bot_id=?", (user_id, bot_id)).fetchone():
            return True
        if _q("SELECT 1 FROM bot_app_allowed WHERE user_id=? AND bot_id=? AND write_allowed=1",
              (user_id, bot_id)).fetchone():
            return True
        if _q("SELECT 1 FROM attach_menu_enabled WHERE user_id=? AND bot_id=? AND write_allowed=1",
              (user_id, bot_id)).fetchone():
            return True
        return _q("SELECT 1 FROM messages WHERE from_user_id=? AND to_user_id=? LIMIT 1",
                  (user_id, bot_id)).fetchone() is not None

    @add("bots.canSendMessage")
    async def can_send_message(client, request, session_id):
        me, e = need_human(client)
        if e:
            return e
        bot, e = any_bot(me, request.obj.bot)
        if e:
            return e
        return _ok(can_send(me["id"], bot["id"]))

    @add("bots.allowSendMessage")
    async def allow_send_message(client, request, session_id):
        me, e = need_human(client)
        if e:
            return e
        bot, e = any_bot(me, request.obj.bot)
        if e:
            return e
        if db.is_blocked(me["id"], bot["id"]):
            return err(400, "USER_IS_BLOCKED")
        if can_send(me["id"], bot["id"]):
            _exec("INSERT OR IGNORE INTO bot_send_allowed (user_id, bot_id, date) VALUES (?,?,?)",
                  (me["id"], bot["id"], _now()))
            return mx._empty_updates()
        _exec("INSERT OR IGNORE INTO bot_send_allowed (user_id, bot_id, date) VALUES (?,?,?)",
              (me["id"], bot["id"], _now()))
        row = mx._add_service(me["id"], bot["id"], None, "bot_allowed", {"from_request": True})
        row = db.get_message(row["id"])
        return await mx._sync(client, me, "user", bot, [mx._new_msg_update(me, "user", bot, row)])

    # ============================ custom requests ========================================================

    async def run_custom(name: str, ctx: dict, params_text: str):
        fn = CUSTOM_METHODS.get(name)
        if fn is None:
            return None
        try:
            res = fn(ctx, json.loads(params_text))
            if asyncio.iscoroutine(res):
                res = await res
        except Exception:
            logger.exception("custom method {n} failed", n=name)
            return {"error": "internal_error"}
        return res

    @add("bots.sendCustomRequest")
    async def send_custom_request(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        if not METHOD_RE.match(o.custom_method or ""):
            return err(400, "METHOD_INVALID")
        text = o.params.data
        if not _json_ok(text):
            return err(400, "DATA_JSON_INVALID")
        if o.custom_method not in CUSTOM_METHODS:
            return err(400, "METHOD_INVALID")
        res = await run_custom(o.custom_method, {"bot": me, "user": None}, text)
        return _data_json(res)

    @add("bots.invokeWebViewCustomMethod")
    async def invoke_web_view_custom_method(client, request, session_id):
        me, e = need_human(client)
        if e:
            return e
        o = request.obj
        bot, e = any_bot(me, o.bot)
        if e:
            return e
        if not METHOD_RE.match(o.custom_method or ""):
            return err(400, "METHOD_INVALID")
        text = o.params.data
        if not _json_ok(text):
            return err(400, "DATA_JSON_INVALID")
        if o.custom_method in CUSTOM_METHODS:
            return _data_json(await run_custom(o.custom_method, {"bot": bot, "user": me}, text))
        # not a server method: the bot itself answers through bots.answerWebhookJSONQuery
        try:
            ans = await request_webhook_json(
                bot["id"], {"method": o.custom_method, "params": json.loads(text), "user_id": me["id"]}, user=me)
        except (asyncio.TimeoutError, LookupError):
            return err(400, "BOT_RESPONSE_TIMEOUT")
        return _data_json(ans)

    @add("bots.answerWebhookJSONQuery")
    async def answer_webhook_json_query(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        p = _WEBHOOK_PENDING.get(o.query_id)
        if p is None or p["bot"] != me["id"] or p["fut"].done():
            return err(400, "QUERY_ID_INVALID")
        if not _json_ok(o.data.data):
            return err(400, "DATA_JSON_INVALID")
        p["fut"].set_result(o.data.data)
        return _ok()

    # ============================ mini apps ==============================================================

    @add("bots.getPopularAppBots")
    async def get_popular_app_bots(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        try:
            offset = int(o.offset) if o.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        if offset < 0:
            return err(400, "OFFSET_INVALID")
        limit = max(1, min(int(o.limit or MAX_POPULAR), MAX_POPULAR))
        rows = _q(
            """
            SELECT b.bot_id AS bot_id, COUNT(DISTINCT s.user_id) AS score FROM (
                SELECT bot_id FROM web_apps UNION SELECT bot_id FROM bot_apps
            ) b
            JOIN users u ON u.id = b.bot_id AND u.bot = 1 AND u.deleted = 0
            LEFT JOIN (
                SELECT bot_id, user_id FROM bot_app_allowed
                UNION SELECT bot_id, user_id FROM attach_menu_enabled
                UNION SELECT bot_id, user_id FROM web_view_sessions
            ) s ON s.bot_id = b.bot_id
            GROUP BY b.bot_id ORDER BY score DESC, b.bot_id ASC LIMIT ? OFFSET ?
            """, (limit + 1, offset)).fetchall()
        more = len(rows) > limit
        ids = [r["bot_id"] for r in rows[:limit]]
        out = {"_": "bots.popularAppBots", "users": helpers.users_tl_for_ids(ids, me)}
        if more:
            out["next_offset"] = str(offset + limit)
        return out

    def host_allowed(bot_id: int, host: str) -> bool:
        extra = {h.strip().lower() for h in os.environ.get("VELKRYN_BOT_DOWNLOAD_HOSTS", "").split(",") if h.strip()}
        if "*" in extra:
            return True
        hosts = set(extra)
        for tbl in ("web_apps", "bot_apps"):
            for r in _q(f"SELECT url FROM {tbl} WHERE bot_id=?", (bot_id,)).fetchall():
                try:
                    h = urlsplit(r[0]).hostname
                except ValueError:
                    h = None
                if h:
                    hosts.add(h.lower())
        return any(host == h or host.endswith("." + h) for h in hosts)

    @add("bots.checkDownloadFileParams")
    async def check_download_file_params(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = any_bot(me, o.bot)
        if e:
            return e
        name, url = o.file_name or "", o.url or ""
        if (not name or len(name) > MAX_FILE_NAME or name in (".", "..") or any(c in name for c in "/\\\0")
                or any(ord(c) < 32 for c in name)):
            return _ok(False)
        if not _https_url(url):
            return _ok(False)
        return _ok(host_allowed(bot["id"], urlsplit(url).hostname.lower()))

    # ============================ emoji status ===========================================================

    @add("bots.toggleUserEmojiStatusPermission")
    async def toggle_user_emoji_status_permission(client, request, session_id):
        me, e = need_human(client)
        if e:
            return e
        o = request.obj
        bot, e = any_bot(me, o.bot)
        if e:
            return e
        if _bool(o.enabled):
            _exec("INSERT OR IGNORE INTO bot_emoji_perm (user_id, bot_id, date) VALUES (?,?,?)",
                  (me["id"], bot["id"], _now()))
        else:
            _exec("DELETE FROM bot_emoji_perm WHERE user_id=? AND bot_id=?", (me["id"], bot["id"]))
        return _ok()

    @add("bots.updateUserEmojiStatus")
    async def update_user_emoji_status(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        user = helpers.resolve_input_user(o.user_id, me) if not is_empty_input(o.user_id) else None
        if user is None or user.get("bot") or user.get("deleted"):
            return err(400, "USER_ID_INVALID")
        if not _q("SELECT 1 FROM bot_emoji_perm WHERE user_id=? AND bot_id=?", (user["id"], me["id"])).fetchone():
            return err(400, "USER_PERMISSION_DENIED")
        st = o.emoji_status
        t = getattr(st, "_", "")
        if t == "emojiStatusEmpty":
            doc, until = None, None
        elif t == "emojiStatus":
            doc, until = st.document_id, g(st, "until")
            if until is not None and until <= _now():
                return err(400, "EMOJI_STATUS_INVALID")
        else:        # collectible gifts do not exist on this server
            return err(400, "EMOJI_STATUS_INVALID")
        _exec("UPDATE users SET emoji_status_doc=?, emoji_status_until=? WHERE id=?", (doc, until, user["id"]))
        try:
            fresh = db.get_user(user["id"])
            await helpers.push_user_changed(client, fresh)
            status = ({"_": "emojiStatusEmpty"} if doc is None else
                      {"_": "emojiStatus", "document_id": doc, **({"until": until} if until else {})})
            await _push(user["id"], [TL.from_dict({"_": "updateUserEmojiStatus", "user_id": user["id"],
                                                   "emoji_status": TL.from_dict(status)})], me)
        except Exception:
            logger.exception("emoji status push failed")
        return _ok()

    # ============================ business / growth ======================================================

    @add("bots.getAdminedBots")
    async def get_admined_bots(client, request, session_id):
        me, e = need_human(client)
        if e:
            return e
        ids = [r[0] for r in _q("SELECT o.bot_id FROM bot_owners o JOIN users u ON u.id = o.bot_id "
                                "WHERE o.owner_id=? AND u.deleted=0 ORDER BY o.bot_id", (me["id"],)).fetchall()]
        return {"_": "vector", "data": helpers.users_tl_for_ids(ids, me)}

    @add("bots.updateStarRefProgram")
    async def update_star_ref_program(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, o.bot)
        if e:
            return e
        pm, months = o.commission_permille, g(o, "duration_months", None)
        if not (pm == 0 or 1 <= pm <= MAX_STARREF_PERMILLE):
            return err(400, "STARREF_PERMILLE_INVALID")
        if months is not None and not 1 <= months <= MAX_STARREF_MONTHS:
            return err(400, "STARREF_EXPIRE_INVALID")
        cur = _starref_row(bot["id"])
        now = _now()
        if cur and cur["end_date"] and cur["end_date"] > now:           # the previous program is still winding down
            if pm == 0:
                return _starref_tl(cur)
            return err(400, "STARREF_AWAITING_END")
        if cur and cur["end_date"] and cur["end_date"] <= now:
            cur = None
        if pm == 0:
            if cur is None:
                return _starref_tl({"bot_id": bot["id"], "commission_permille": 0})
            _exec("UPDATE bot_star_ref SET end_date=? WHERE bot_id=?", (now + STARREF_END_DELAY, bot["id"]))
        else:
            _exec("INSERT INTO bot_star_ref (bot_id, commission_permille, duration_months, start_date, end_date) "
                  "VALUES (?,?,?,?,NULL) ON CONFLICT(bot_id) DO UPDATE SET commission_permille=excluded.commission_permille, "
                  "duration_months=excluded.duration_months, start_date=excluded.start_date, end_date=NULL",
                  (bot["id"], pm, months, now))
        await user_changed(client, bot["id"])
        return _starref_tl(_starref_row(bot["id"]))

    @add("bots.setCustomVerification")
    async def set_custom_verification(client, request, session_id):
        o = request.obj
        bot, e = target_bot(client, g(o, "bot", None))
        if e:
            return e
        me = helpers.current_user(client)
        ver = _q("SELECT * FROM bot_verifier WHERE bot_id=?", (bot["id"],)).fetchone()
        if ver is None:
            return err(400, "USER_PERMISSION_DENIED")
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = r
        pkind = "user" if kind == "user" else "chat"
        if pkind == "user" and target.get("bot") and target["id"] == bot["id"]:
            return err(400, "PEER_ID_INVALID")
        if _bool(g(o, "enabled", None)):
            desc = g(o, "custom_description", None)
            if desc is not None and not isinstance(desc, str):  # layer 231: TextWithEntities
                desc = g(desc, "text", "") or ""
            if desc is not None:
                if not ver["can_modify_description"]:
                    return err(400, "USER_PERMISSION_DENIED")
                if len(desc) > MAX_VERIFICATION_DESCRIPTION:
                    return err(400, "DESCRIPTION_TOO_LONG")
            if desc is None:
                desc = ver["custom_description"] or ver["company"] or ""
            _exec("INSERT INTO bot_verifications (bot_id, peer_kind, peer_id, description, date) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(bot_id, peer_kind, peer_id) DO UPDATE SET description=excluded.description, "
                  "date=excluded.date", (bot["id"], pkind, target["id"], desc, _now()))
        else:
            _exec("DELETE FROM bot_verifications WHERE bot_id=? AND peer_kind=? AND peer_id=?",
                  (bot["id"], pkind, target["id"]))
        if pkind == "user":
            await user_changed(client, target["id"])
        return _ok()

    @add("bots.getBotRecommendations")
    async def get_bot_recommendations(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        bot, e = any_bot(me, request.obj.bot)
        if e:
            return e
        rows = _q(
            """
            SELECT m2.to_user_id AS bot_id, COUNT(DISTINCT m2.from_user_id) AS c
            FROM messages m1
            JOIN messages m2 ON m2.from_user_id = m1.from_user_id AND m2.to_user_id != m1.to_user_id
            JOIN users u ON u.id = m2.to_user_id AND u.bot = 1 AND u.deleted = 0
            JOIN users h ON h.id = m1.from_user_id AND h.bot = 0
            WHERE m1.to_user_id = ?
            GROUP BY m2.to_user_id ORDER BY c DESC, m2.to_user_id ASC LIMIT ?
            """, (bot["id"], MAX_RECOMMENDATIONS)).fetchall()
        return {"_": "users.users", "users": helpers.users_tl_for_ids([r["bot_id"] for r in rows], me)}
