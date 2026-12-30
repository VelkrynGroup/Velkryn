"""help.*: remaining methods (getAppUpdate, getSupport, getSupportName, setBotUpdatesStatus,
getCdnConfig, getRecentMeUrls, acceptTermsOfService, getDeepLinkInfo, getPassportConfig,
getUserInfo/editUserInfo, hidePromoData, dismissSuggestion, getTimezonesList)."""
from __future__ import annotations

import json
import os
import re
import time
import zlib

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL

OK = {"_": "boolTrue"}
MAX_RECENT_ME_URLS = 20
# t.me/<username>, optionally with a scheme / www / telegram.me; service paths (joinchat, addstickers, ...) are not usernames
_ME_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(?P<name>(?!(?:joinchat|addstickers|addemoji|addtheme|addlist|"
    r"share|c|s|proxy|socks|setlanguage|boost|invoice|login|iv|\+)\b)[A-Za-z][A-Za-z0-9_]{3,31})\b(?:/\S*)?",
    re.IGNORECASE)

TIMEZONES = [
    ("Pacific/Midway", "Midway", -39600), ("Pacific/Honolulu", "Honolulu", -36000),
    ("America/Anchorage", "Anchorage", -32400), ("America/Los_Angeles", "Los Angeles", -28800),
    ("America/Denver", "Denver", -25200), ("America/Chicago", "Chicago", -21600),
    ("America/New_York", "New York", -18000), ("America/Halifax", "Halifax", -14400),
    ("America/Sao_Paulo", "Sao Paulo", -10800), ("Atlantic/Azores", "Azores", -3600),
    ("UTC", "UTC", 0), ("Europe/London", "London", 0), ("Europe/Berlin", "Berlin", 3600),
    ("Europe/Paris", "Paris", 3600), ("Europe/Kiev", "Kyiv", 7200), ("Europe/Istanbul", "Istanbul", 10800),
    ("Europe/Moscow", "Moscow", 10800), ("Asia/Dubai", "Dubai", 14400), ("Asia/Tehran", "Tehran", 12600),
    ("Asia/Karachi", "Karachi", 18000), ("Asia/Kolkata", "Kolkata", 19800), ("Asia/Dhaka", "Dhaka", 21600),
    ("Asia/Bangkok", "Bangkok", 25200), ("Asia/Shanghai", "Shanghai", 28800),
    ("Asia/Tokyo", "Tokyo", 32400), ("Australia/Sydney", "Sydney", 36000),
    ("Pacific/Noumea", "Noumea", 39600), ("Pacific/Auckland", "Auckland", 43200),
]

PASSPORT_COUNTRIES = {"RU": {"native": "ru", "latin": "en"}, "US": {"native": "en", "latin": "en"},
                      "DE": {"native": "de", "latin": "en"}, "FR": {"native": "fr", "latin": "en"},
                      "UA": {"native": "uk", "latin": "en"}, "GB": {"native": "en", "latin": "en"}}


def _hash(obj) -> int:
    return zlib.crc32(json.dumps(obj, sort_keys=True).encode()) & 0x7FFFFFFF


def _init() -> None:
    db.get_conn().executescript("""
        CREATE TABLE IF NOT EXISTS help_user_info (
            user_id INTEGER PRIMARY KEY, message TEXT NOT NULL, entities TEXT NOT NULL DEFAULT '[]',
            author TEXT NOT NULL DEFAULT '', date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS help_dismissed (
            user_id INTEGER NOT NULL, peer TEXT NOT NULL, suggestion TEXT NOT NULL,
            PRIMARY KEY (user_id, peer, suggestion));
        CREATE TABLE IF NOT EXISTS help_tos_accepted (
            user_id INTEGER NOT NULL, tos_id TEXT NOT NULL, date INTEGER NOT NULL,
            PRIMARY KEY (user_id, tos_id));
    """)
    db.get_conn().commit()


def _peer_key(p) -> str:
    t = getattr(p, "_", "")
    for f in ("user_id", "chat_id", "channel_id"):
        v = getattr(p, f, None)
        if v is not None:
            return f"{t}:{v}"
    return t


def register(pilt, helpers) -> None:
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    try:
        _init()
    except Exception:
        logger.exception("help_ext init failed")

    @on("help.getAppUpdate")
    async def get_app_update(client, request, session_id):
        """VELKRYN_APP_UPDATE = {"id": 1, "version": "12.0", "text": "...", "url": "https://...", "can_not_skip": false}
        announces an update to every client; unset means there is none."""
        raw = os.environ.get("VELKRYN_APP_UPDATE", "")
        if not raw:
            return {"_": "help.noAppUpdate"}
        try:
            cfg = json.loads(raw)
            out = {"_": "help.appUpdate", "id": int(cfg.get("id", 1)), "version": str(cfg["version"]),
                   "text": str(cfg.get("text", "")), "entities": [], "can_not_skip": bool(cfg.get("can_not_skip"))}
            if cfg.get("url"):
                out["url"] = str(cfg["url"])
            return out
        except (ValueError, KeyError, TypeError):
            logger.error("VELKRYN_APP_UPDATE is not valid JSON with a 'version'")
            return {"_": "help.noAppUpdate"}

    @on("help.getTermsOfServiceUpdate")
    async def get_tos_update(client, request, session_id):
        """VELKRYN_TOS_TEXT turns on Terms of Service: every account must accept them once
        (help.acceptTermsOfService); changing the text asks everyone again."""
        text = os.environ.get("VELKRYN_TOS_TEXT", "").strip()
        me = current_user(client)
        now = int(time.time())
        empty = {"_": "help.termsOfServiceUpdateEmpty", "expires": now + 86400}
        if not text or me is None:
            return empty
        tos_id = "%08x" % (zlib.crc32(text.encode()) & 0xFFFFFFFF)
        done = db.get_conn().execute("SELECT 1 FROM help_tos_accepted WHERE user_id = ? AND tos_id = ?",
                                     (me["id"], tos_id)).fetchone()
        if done is not None:
            return empty
        terms = {"_": "help.termsOfService", "popup": True, "id": TL.from_dict({"_": "dataJSON", "data": json.dumps({"id": tos_id})}),
                 "text": text, "entities": []}
        min_age = os.environ.get("VELKRYN_TOS_MIN_AGE", "")
        if min_age.isdigit():
            terms["min_age_confirm"] = int(min_age)
        return {"_": "help.termsOfServiceUpdate", "expires": now + 3600, "terms_of_service": TL.from_dict(terms)}

    @on("help.getCdnConfig")
    async def get_cdn_config(client, request, session_id):
        import velkryn.methods.upload.cdn as cdn
        return cdn.cdn_config_tl()

    @on("help.setBotUpdatesStatus")
    async def set_bot_updates_status(client, request, session_id):
        o = request.obj
        me = current_user(client)
        if me is None:
            return {"_": "rpc_error", "error_code": 401, "error_message": "AUTH_KEY_UNREGISTERED"}
        if not me.get("bot"):
            return {"_": "rpc_error", "error_code": 400, "error_message": "BOT_METHOD_INVALID"}
        if o.pending_updates_count < 0:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PENDING_UPDATES_COUNT_INVALID"}
        # the bot's own report of its webhook backlog; the owner reads it through getBotUpdatesStatus (tools/api_admin.py)
        db.get_conn().execute(
            "INSERT INTO account_kv (user_id, key, value) VALUES (?, 'bot_updates_status', ?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
            (me["id"], json.dumps({"pending": int(o.pending_updates_count), "message": (o.message or "")[:512],
                                   "at": int(time.time())})))
        db.get_conn().commit()
        logger.info("bot updates status: bot={} pending={} message={!r}", me["id"], o.pending_updates_count, o.message)
        return OK

    @on("help.getRecentMeUrls")
    async def get_recent_me_urls(client, request, session_id):
        """t.me links the user came across recently: the `referer` link itself, then links found in
        their latest messages. Links to a known user / group / channel come back with the object attached."""
        me = current_user(client)
        if me is None:
            return unauth
        found: list[str] = []

        seen_names: set[str] = set()

        def add_links(text):
            for m in _ME_URL_RE.finditer(text or ""):
                # t.me/x and https://t.me/x/ are the same link: keep the first spelling only
                key = m.group("name").lower()
                if key not in seen_names:
                    seen_names.add(key)
                    found.append(m.group(0))

        add_links(getattr(request.obj, "referer", "") or "")
        rows = db.get_conn().execute(
            "SELECT text FROM messages WHERE (from_user_id = ? OR to_user_id = ? OR to_chat_id IN "
            "(SELECT chat_id FROM chat_participants WHERE user_id = ?)) AND action_type IS NULL "
            "AND (text LIKE '%t.me/%' OR text LIKE '%telegram.me/%') ORDER BY id DESC LIMIT 50",
            (me["id"], me["id"], me["id"])).fetchall()
        for r in rows:
            add_links(r["text"])
        urls, users, chats = [], {}, {}
        for url in found[:MAX_RECENT_ME_URLS]:
            name = _ME_URL_RE.match(url).group("name")
            user = db.get_user_by_username(name) if name else None
            chat = None if user else (db.get_chat_by_username(name) if name else None)
            if user is not None and not user.get("deleted"):
                users[user["id"]] = user
                urls.append(TL.from_dict({"_": "recentMeUrlUser", "url": url, "user_id": user["id"]}))
            elif chat is not None:
                chats[chat["id"]] = chat
                urls.append(TL.from_dict({"_": "recentMeUrlChat", "url": url, "chat_id": chat["id"]}))
            else:
                urls.append(TL.from_dict({"_": "recentMeUrlUnknown", "url": url}))
        return {"_": "help.recentMeUrls", "urls": urls,
                "chats": [TL.from_dict(helpers.chat_or_channel_tl(c, me["id"])) for c in chats.values()],
                "users": helpers.users_tl_for_ids(set(users) | {me["id"]}, me)}

    @on("help.acceptTermsOfService")
    async def accept_tos(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        try:
            tos_id = json.loads(request.obj.id.data)
            tos_id = str(tos_id.get("id", tos_id) if isinstance(tos_id, dict) else tos_id)
        except Exception:
            tos_id = str(getattr(request.obj.id, "data", ""))
        conn = db.get_conn()
        conn.execute("INSERT OR REPLACE INTO help_tos_accepted VALUES (?,?,?)", (me["id"], tos_id, int(time.time())))
        conn.commit()
        return OK

    @on("help.getDeepLinkInfo")
    async def get_deep_link_info(client, request, session_id):
        """VELKRYN_DEEPLINKS = {"path": {"message": "text", "update_app": false}, ...} - what a tg:// deep link
        the client doesn't know shows. Unknown paths: empty."""
        path = (request.obj.path or "").strip()
        try:
            cfg = json.loads(os.environ.get("VELKRYN_DEEPLINKS", "") or "{}")
        except ValueError:
            cfg = {}
        item = cfg.get(path) if isinstance(cfg, dict) else None
        if not isinstance(item, dict) or not item.get("message"):
            return {"_": "help.deepLinkInfoEmpty"}
        d = {"_": "help.deepLinkInfo", "message": str(item["message"]), "entities": []}
        if item.get("update_app"):
            d["update_app"] = True
        return d

    @on("help.getPassportConfig")
    async def get_passport_config(client, request, session_id):
        h = _hash(PASSPORT_COUNTRIES)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "help.passportConfigNotModified"}
        return {"_": "help.passportConfig", "hash": h,
                "countries_langs": TL.from_dict({"_": "dataJSON", "data": json.dumps(PASSPORT_COUNTRIES)})}

    @on("help.getSupportName")
    async def get_support_name(client, request, session_id):
        return {"_": "help.supportName", "name": os.environ.get("VELKRYN_SUPPORT_NAME", "Support")}

    @on("help.getSupport")
    async def get_support(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        sup = None
        sid = os.environ.get("VELKRYN_SUPPORT_USER_ID")
        if sid and sid.isdigit():
            sup = db.get_user(int(sid))
        if sup is None:
            sup = db.get_user_by_username(os.environ.get("VELKRYN_SUPPORT_USERNAME", "support"))
        if sup is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "SUPPORT_NOT_AVAILABLE"}
        u = TL.from_dict(helpers.to_tl_user(sup, self_flag=(sup["id"] == me["id"]), viewer_id=me["id"]))
        return {"_": "help.support", "phone_number": sup.get("phone") or "", "user": u}

    def _info_tl(row):
        if not row:
            return {"_": "help.userInfoEmpty"}
        try:
            ents = [TL.from_dict(e) for e in json.loads(row["entities"] or "[]")]
        except Exception:
            ents = []
        return {"_": "help.userInfo", "message": row["message"], "entities": ents,
                "author": row["author"], "date": row["date"]}

    @on("help.getUserInfo")
    async def get_user_info(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = helpers.resolve_input_user(request.obj.user_id, me)
        if target is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_ID_INVALID"}
        row = db.get_conn().execute("SELECT * FROM help_user_info WHERE user_id=?", (target["id"],)).fetchone()
        return _info_tl(row)

    @on("help.editUserInfo")
    async def edit_user_info(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        target = helpers.resolve_input_user(o.user_id, me)
        if target is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_ID_INVALID"}
        admins = {x.strip() for x in os.environ.get("VELKRYN_HELP_ADMINS", "").split(",") if x.strip()}
        if str(me["id"]) not in admins:
            return {"_": "rpc_error", "error_code": 403, "error_message": "USER_ACCESS_DENIED"}
        conn = db.get_conn()
        if not o.message:
            conn.execute("DELETE FROM help_user_info WHERE user_id=?", (target["id"],))
            conn.commit()
            return {"_": "help.userInfoEmpty"}
        try:
            ents = json.dumps([e.to_dict() for e in (o.entities or [])])
        except Exception:
            ents = "[]"
        author = me.get("first_name") or "Support"
        conn.execute("INSERT OR REPLACE INTO help_user_info VALUES (?,?,?,?,?)",
                     (target["id"], o.message, ents, author, int(time.time())))
        conn.commit()
        row = conn.execute("SELECT * FROM help_user_info WHERE user_id=?", (target["id"],)).fetchone()
        return _info_tl(row)

    @on("help.hidePromoData")
    async def hide_promo_data(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        conn.execute("INSERT OR IGNORE INTO help_dismissed VALUES (?,?,?)",
                     (me["id"], _peer_key(request.obj.peer), "__promo__"))
        conn.commit()
        return OK

    @on("help.dismissSuggestion")
    async def dismiss_suggestion(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        conn.execute("INSERT OR IGNORE INTO help_dismissed VALUES (?,?,?)",
                     (me["id"], _peer_key(request.obj.peer), request.obj.suggestion))
        conn.commit()
        return OK

    @on("help.getTimezonesList")
    async def get_timezones_list(client, request, session_id):
        h = _hash(TIMEZONES)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "help.timezonesListNotModified"}
        tz = [TL.from_dict({"_": "timezone", "id": i, "name": n, "utc_offset": o}) for i, n, o in TIMEZONES]
        return {"_": "help.timezonesList", "timezones": tz, "hash": h}
