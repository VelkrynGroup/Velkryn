"""account.* - Passport, Business and paid messages: RPC layer + storage.

  passport   getAllSecureValues / getSecureValue / saveSecureValue /
             deleteSecureValue / getAuthorizationForm / acceptAuthorization
             (+ upload.getFile of inputSecureFileLocation)
  business   updateBusinessWorkHours / Location / GreetingMessage /
             AwayMessage / Intro  (+ userFull.business_*)
             updateConnectedBot / getConnectedBots / getBotBusinessConnection /
             toggleConnectedBotPaused / disablePeerConnectedBot
             create/edit/delete/get/resolveBusinessChatLink
  paid       getPaidMessagesRevenue / toggleNoPaidMessagesException

What is stored but not *acted on* (no quick replies, no bot business API on
this server): greeting/away messages are saved and returned (shortcut_id is
kept as given), connected bots are recorded and the bot is told with
updateBotBusinessConnect, but nothing is auto-sent and
invokeWithBusinessConnection is still refused. Stars do not exist here, so
paid-message revenue is always 0.

Helpers that live in __main__'s closure are injected by `register`.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from datetime import datetime, timezone

from loguru import logger

import velkryn.db as db
from velkryn.methods.account.account_ext import kv_get, kv_set, kv_del, tl_dict, deep_tl, g, err
from velkryn.tl import TL

_H = None
OK = {"_": "boolTrue"}

MAX_BUSINESS_LINKS = 100
MAX_LINK_TITLE = 32
MAX_LINK_MESSAGE = 4096
MAX_INTRO_TITLE = 32
MAX_INTRO_DESC = 70
MAX_SECURE_FILE = 20 * 1024 * 1024
WEEK = 7 * 1440
GREETING_DAYS = (7, 14, 21, 28)

SECURE_TYPES = {
    "personal_details": "secureValueTypePersonalDetails",
    "passport": "secureValueTypePassport",
    "driver_license": "secureValueTypeDriverLicense",
    "identity_card": "secureValueTypeIdentityCard",
    "internal_passport": "secureValueTypeInternalPassport",
    "address": "secureValueTypeAddress",
    "utility_bill": "secureValueTypeUtilityBill",
    "bank_statement": "secureValueTypeBankStatement",
    "rental_agreement": "secureValueTypeRentalAgreement",
    "passport_registration": "secureValueTypePassportRegistration",
    "temporary_registration": "secureValueTypeTemporaryRegistration",
    "phone_number": "secureValueTypePhone",
    "email": "secureValueTypeEmail",
}
TL_TO_SCOPE = {v: k for k, v in SECURE_TYPES.items()}


def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS secure_values (
            user_id INTEGER NOT NULL,
            type    TEXT NOT NULL,
            value   TEXT NOT NULL,
            date    INTEGER NOT NULL,
            PRIMARY KEY (user_id, type)
        );

        CREATE TABLE IF NOT EXISTS secure_files (
            id          INTEGER PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            access_hash INTEGER NOT NULL,
            size        INTEGER NOT NULL,
            date        INTEGER NOT NULL,
            file_hash   BLOB NOT NULL,
            secret      BLOB NOT NULL,
            data        BLOB NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_secure_files_user ON secure_files(user_id);

        CREATE TABLE IF NOT EXISTS passport_grants (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            bot_id      INTEGER NOT NULL,
            scope       TEXT NOT NULL,
            public_key  TEXT NOT NULL,
            hashes      TEXT NOT NULL,
            credentials TEXT NOT NULL,
            date        INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS connected_bots (
            user_id       INTEGER PRIMARY KEY,
            bot_id        INTEGER NOT NULL,
            connection_id TEXT NOT NULL UNIQUE,
            recipients    TEXT NOT NULL,
            rights        TEXT NOT NULL,
            date          INTEGER NOT NULL,
            confirmed     INTEGER NOT NULL DEFAULT 1,
            device        TEXT NOT NULL DEFAULT '',
            location      TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS connected_bot_peers (
            user_id  INTEGER NOT NULL,
            peer_id  INTEGER NOT NULL,
            paused   INTEGER NOT NULL DEFAULT 0,
            disabled INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, peer_id)
        );

        CREATE TABLE IF NOT EXISTS business_chat_links (
            slug     TEXT PRIMARY KEY,
            user_id  INTEGER NOT NULL,
            message  TEXT NOT NULL,
            entities TEXT,
            title    TEXT,
            views    INTEGER NOT NULL DEFAULT 0,
            date     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_business_links_user ON business_chat_links(user_id);

        CREATE TABLE IF NOT EXISTS no_paid_exceptions (
            owner_id  INTEGER NOT NULL,
            parent_id INTEGER NOT NULL DEFAULT 0,
            user_id   INTEGER NOT NULL,
            PRIMARY KEY (owner_id, parent_id, user_id)
        );
        """
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _strip_flags(x):
    """Plain dict/list tree without the codec's `flags*` words."""
    if isinstance(x, dict):
        return {k: _strip_flags(v) for k, v in x.items() if not (k.startswith("flags") and k[5:].isdigit() or k == "flags")}
    if isinstance(x, list):
        return [_strip_flags(i) for i in x]
    if isinstance(x, (bytes, bytearray)):
        return {"__b": base64.b64encode(bytes(x)).decode()}
    return x


def _unbytes(x):
    if isinstance(x, dict):
        if set(x) == {"__b"}:
            return base64.b64decode(x["__b"])
        return {k: _unbytes(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_unbytes(i) for i in x]
    return x


def dump(x) -> str:
    return json.dumps(_strip_flags(tl_dict(x) if isinstance(x, TL) else x))


def load(s: str):
    return _unbytes(json.loads(s))


def entities_in(x):
    return [_strip_flags(tl_dict(e)) for e in x] if x else None


def _bool_flags(d: dict, names) -> dict:
    return {n: True for n in names if d.get(n)}


# --- secure files / values -----------------------------------------------------

def secure_file_bytes(user_id: int, file_id: int, access_hash: int) -> bytes | None:
    row = db.get_conn().execute(
        "SELECT data, access_hash FROM secure_files WHERE id = ? AND user_id = ?", (file_id, user_id)
    ).fetchone()
    if row is None or row["access_hash"] != access_hash:
        return None
    return bytes(row["data"])


def _secure_file_tl(row) -> TL:
    return TL.from_dict({
        "_": "secureFile", "id": row["id"], "access_hash": row["access_hash"], "size": row["size"],
        "dc_id": 2, "date": row["date"], "file_hash": bytes(row["file_hash"]), "secret": bytes(row["secret"]),
    })


def _file_rows(user_id: int, ids):
    out = []
    for i in ids or []:
        row = db.get_conn().execute("SELECT * FROM secure_files WHERE id = ? AND user_id = ?", (i, user_id)).fetchone()
        if row is not None:
            out.append(row)
    return out


def _value_hash(tname: str, v: dict, file_rows: dict) -> bytes:
    h = hashlib.sha256()
    h.update(tname.encode())
    d = v.get("data")
    if d:
        h.update(d["data_hash"])
    for key in ("front_side", "reverse_side", "selfie"):
        if v.get(key):
            h.update(bytes(file_rows[v[key]]["file_hash"]))
    for key in ("translation", "files"):
        for i in v.get(key) or []:
            h.update(bytes(file_rows[i]["file_hash"]))
    pl = v.get("plain")
    if pl:
        h.update(json.dumps(pl, sort_keys=True).encode())
    return h.digest()


def secure_value_tl(user_id: int, tname: str, v: dict) -> TL:
    ids = [v[k] for k in ("front_side", "reverse_side", "selfie") if v.get(k)]
    ids += list(v.get("translation") or []) + list(v.get("files") or [])
    rows = {r["id"]: r for r in _file_rows(user_id, ids)}
    out: dict = {"_": "secureValue", "type": TL.from_dict({"_": tname}), "hash": _value_hash(tname, v, rows)}
    if v.get("data"):
        out["data"] = TL.from_dict({"_": "secureData", **v["data"]})
    for key in ("front_side", "reverse_side", "selfie"):
        if v.get(key) in rows:
            out[key] = _secure_file_tl(rows[v[key]])
    for key in ("translation", "files"):
        if v.get(key) is not None:
            out[key] = [_secure_file_tl(rows[i]) for i in v[key] if i in rows]
    if v.get("plain"):
        pl = v["plain"]
        out["plain_data"] = TL.from_dict(
            {"_": "securePlainPhone", "phone": pl["phone"]} if "phone" in pl
            else {"_": "securePlainEmail", "email": pl["email"]}
        )
    return TL.from_dict(out)


def stored_values(user_id: int) -> dict:
    rows = db.get_conn().execute("SELECT type, value FROM secure_values WHERE user_id = ?", (user_id,)).fetchall()
    return {r["type"]: load(r["value"]) for r in rows}


def _gc_secure_files(user_id: int) -> None:
    used = set()
    for v in stored_values(user_id).values():
        for k in ("front_side", "reverse_side", "selfie"):
            if v.get(k):
                used.add(v[k])
        used.update(v.get("translation") or [])
        used.update(v.get("files") or [])
    conn = db.get_conn()
    for r in conn.execute("SELECT id FROM secure_files WHERE user_id = ?", (user_id,)).fetchall():
        if r["id"] not in used:
            conn.execute("DELETE FROM secure_files WHERE id = ?", (r["id"],))
    conn.commit()


# --- scope parsing -------------------------------------------------------------

def parse_scope(scope: str):
    """-> list of requirements: {"types": [names], "one_of": bool, "selfie", "translation", "native_names"}
    or None when the scope is not valid."""
    scope = (scope or "").strip()
    if not scope:
        return None
    reqs = []

    def one(item):
        if isinstance(item, str):
            item = {"type": item}
        t = item.get("type")
        if t not in SECURE_TYPES:
            return None
        return {"type": t, "selfie": bool(item.get("selfie")), "translation": bool(item.get("translation")),
                "native_names": bool(item.get("native_names"))}

    if scope.startswith("{"):
        try:
            data = json.loads(scope)
        except ValueError:
            return None
        items = data.get("data") or data.get("d")
        if not isinstance(items, list) or not items:
            return None
        for it in items:
            if isinstance(it, dict) and "one_of" in it:
                subs = [one(x) for x in it["one_of"]] if isinstance(it["one_of"], list) else [None]
                if not subs or any(s is None for s in subs):
                    return None
                reqs.append({"one_of": True, "items": subs})
            else:
                o = one(it)
                if o is None:
                    return None
                reqs.append({"one_of": False, "items": [o]})
    else:
        for name in scope.replace(",", " ").split():
            o = one(name)
            if o is None:
                return None
            reqs.append({"one_of": False, "items": [o]})
    return reqs


def required_type_tl(req) -> TL:
    def rt(o):
        d = {"_": "secureRequiredType", "type": TL.from_dict({"_": SECURE_TYPES[o["type"]]})}
        for flag in ("native_names", "selfie", "translation"):
            if o[flag]:
                d[{"selfie": "selfie_required", "translation": "translation_required"}.get(flag, flag)] = True
        return TL.from_dict(d)
    if req["one_of"]:
        return TL.from_dict({"_": "secureRequiredTypeOneOf", "types": [rt(o) for o in req["items"]]})
    return rt(req["items"][0])


# --- business ----------------------------------------------------------------------

def _recip_in(ri, me, resolve, bot: bool = False):
    """InputBusinessRecipients / InputBusinessBotRecipients -> stored dict (or an rpc_error)."""
    flags = ("existing_chats", "new_chats", "contacts", "non_contacts", "exclude_selected")
    d = {f: bool(g(ri, f)) for f in flags}
    d["users"], d["exclude_users"] = [], []
    for key in (("users", "exclude_users") if bot else ("users",)):
        for iu in g(ri, key, []):
            u = resolve(iu, me)
            if u is None:
                return err(400, "USER_ID_INVALID")
            d[key].append(u["id"])
    if not any(d[f] for f in flags if f != "exclude_selected") and not d["users"]:
        return err(400, "BUSINESS_RECIPIENTS_EMPTY")
    return d


def _recip_out(d: dict, bot: bool = False) -> TL:
    out = {"_": "businessBotRecipients" if bot else "businessRecipients"}
    for f in ("existing_chats", "new_chats", "contacts", "non_contacts", "exclude_selected"):
        if d.get(f):
            out[f] = True
    if d.get("users"):
        out["users"] = list(d["users"])
    if bot and d.get("exclude_users"):
        out["exclude_users"] = list(d["exclude_users"])
    return TL.from_dict(out)


def _tz(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def tz_known(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo("Europe/Moscow")
        except ZoneInfoNotFoundError:
            return True          # no tz database installed: cannot judge
        try:
            ZoneInfo(name)
            return True
        except Exception:
            return False
    except Exception:
        return True


def is_open_now(wh: dict, now: float | None = None) -> bool:
    t = datetime.fromtimestamp(now if now is not None else time.time(), _tz(wh["timezone_id"]))
    m = t.weekday() * 1440 + t.hour * 60 + t.minute
    return any(a <= m < b or a <= m + WEEK < b for a, b in wh["weekly_open"])


def work_hours_tl(wh: dict) -> TL:
    out = {"_": "businessWorkHours", "timezone_id": wh["timezone_id"],
           "weekly_open": [TL.from_dict({"_": "businessWeeklyOpen", "start_minute": a, "end_minute": b})
                           for a, b in wh["weekly_open"]]}
    if is_open_now(wh):
        out["open_now"] = True
    return TL.from_dict(out)


def location_tl(loc: dict) -> TL:
    out = {"_": "businessLocation", "address": loc.get("address") or ""}
    if loc.get("geo"):
        geo = {"_": "geoPoint", "lat": loc["geo"]["lat"], "long": loc["geo"]["long"],
               "access_hash": loc["geo"].get("access_hash", 0)}
        if loc["geo"].get("accuracy_radius") is not None:
            geo["accuracy_radius"] = loc["geo"]["accuracy_radius"]
        out["geo_point"] = TL.from_dict(geo)
    return TL.from_dict(out)


def greeting_tl(gm: dict) -> TL:
    return TL.from_dict({"_": "businessGreetingMessage", "shortcut_id": gm["shortcut_id"],
                         "recipients": _recip_out(gm["recipients"]), "no_activity_days": gm["no_activity_days"]})


def away_tl(am: dict) -> TL:
    sch = am["schedule"]
    out = {"_": "businessAwayMessage", "shortcut_id": am["shortcut_id"],
           "schedule": TL.from_dict(sch), "recipients": _recip_out(am["recipients"])}
    if am.get("offline_only"):
        out["offline_only"] = True
    return TL.from_dict(out)


def full_user_extras(me: dict, target: dict) -> dict:
    """userFull business_* fields. Hours / location / intro are public;
    greeting and away message are only shown to their owner."""
    out: dict = {}
    if _H is None:
        return out
    uid = target["id"]
    wh = kv_get(uid, "biz_hours")
    if wh:
        out["business_work_hours"] = work_hours_tl(wh)
    loc = kv_get(uid, "biz_location")
    if loc:
        out["business_location"] = location_tl(loc)
    intro = kv_get(uid, "biz_intro")
    if intro:
        out["business_intro"] = intro_tl(intro)
    if me["id"] == uid:
        gm = kv_get(uid, "biz_greeting")
        if gm:
            out["business_greeting_message"] = greeting_tl(gm)
        am = kv_get(uid, "biz_away")
        if am:
            out["business_away_message"] = away_tl(am)
    return out


def intro_tl(intro: dict) -> TL:
    out = {"_": "businessIntro", "title": intro["title"], "description": intro["description"]}
    if intro.get("sticker"):
        info = db.get_media_file(intro["sticker"])
        if info is not None:
            out["sticker"] = _H.media_document_tl(info)
    return TL.from_dict(out)


def has_no_paid_exception(owner_id: int, user_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM no_paid_exceptions WHERE owner_id = ? AND user_id = ?", (owner_id, user_id)
    ).fetchone() is not None


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    resolve_user = helpers.resolve_input_user

    # ======================= Passport ========================================

    def parse_types(types):
        names = []
        for t in types:
            n = TL_TO_SCOPE.get(getattr(t, "_", ""))
            if n is None:
                return None
            names.append(n)
        return names

    @on("account.getAllSecureValues")
    async def get_all_secure_values(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        vals = stored_values(me["id"])
        return {"_": "vector", "data": [secure_value_tl(me["id"], SECURE_TYPES[k], v) for k, v in vals.items()]}

    @on("account.getSecureValue")
    async def get_secure_value(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        names = parse_types(request.obj.types)
        if names is None:
            return err(400, "SECURE_VALUE_TYPE_INVALID")
        vals = stored_values(me["id"])
        return {"_": "vector", "data": [secure_value_tl(me["id"], SECURE_TYPES[n], vals[n]) for n in names if n in vals]}

    def verified_ok(me, plain) -> str | None:
        from velkryn.methods.auth.auth import _digits
        if getattr(plain, "_", "") == "securePlainPhone":
            d = _digits(plain.phone)
            if d != _digits(me["phone"]) and d not in kv_get(me["id"], "verified_phones", []):
                return "PHONE_VERIFICATION_NEEDED"
        elif getattr(plain, "_", "") == "securePlainEmail":
            if (plain.email or "").lower() not in kv_get(me["id"], "verified_emails", []):
                return "EMAIL_VERIFICATION_NEEDED"
        else:
            return "SECURE_VALUE_INVALID"
        return None

    @on("account.saveSecureValue")
    async def save_secure_value(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        val = o.value
        tname = getattr(val.type, "_", "")
        name = TL_TO_SCOPE.get(tname)
        if name is None:
            return err(400, "SECURE_VALUE_TYPE_INVALID")
        if db.get_password_row(me["id"]) is None:
            return err(400, "PASSWORD_REQUIRED")
        if not o.secure_secret_id:
            return err(400, "SECURE_SECRET_REQUIRED")

        rec: dict = {}
        if g(val, "plain_data") is not None:
            if name not in ("phone_number", "email"):
                return err(400, "SECURE_VALUE_INVALID")
            e = verified_ok(me, val.plain_data)
            if e:
                return err(400, e)
            pd = val.plain_data
            rec["plain"] = {"phone": pd.phone} if pd._ == "securePlainPhone" else {"email": pd.email}
        elif name in ("phone_number", "email"):
            return err(400, "SECURE_VALUE_EMPTY")
        if g(val, "data") is not None:
            d = val.data
            if not d.data or not d.data_hash or not d.secret:
                return err(400, "SECURE_VALUE_INVALID")
            rec["data"] = {"data": bytes(d.data), "data_hash": bytes(d.data_hash), "secret": bytes(d.secret)}
        if not rec:
            only_files = any(g(val, k) is not None for k in ("front_side", "reverse_side", "selfie", "files", "translation"))
            if not only_files:
                return err(400, "SECURE_VALUE_EMPTY")

        conn = db.get_conn()

        def take_file(f):
            """InputSecureFile -> stored secure_files id (or an rpc_error)."""
            if f._ == "inputSecureFileUploaded":
                data = db.assemble_file(f.id)
                if not data or len(data) > MAX_SECURE_FILE:
                    return err(400, "SECURE_FILE_INVALID")
                new_id = secrets.randbits(62) | (1 << 40)
                conn.execute(
                    "INSERT INTO secure_files (id, user_id, access_hash, size, date, file_hash, secret, data) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (new_id, me["id"], secrets.randbits(62), len(data), int(time.time()),
                     bytes(f.file_hash), bytes(f.secret), data),
                )
                return new_id
            row = conn.execute("SELECT id, access_hash FROM secure_files WHERE id = ? AND user_id = ?",
                               (f.id, me["id"])).fetchone()
            if row is None or row["access_hash"] != f.access_hash:
                return err(400, "SECURE_FILE_INVALID")
            return row["id"]

        try:
            for key in ("front_side", "reverse_side", "selfie"):
                f = g(val, key)
                if f is not None:
                    r = take_file(f)
                    if isinstance(r, dict):
                        conn.rollback()
                        return r
                    rec[key] = r
            for key in ("translation", "files"):
                fl = g(val, key)
                if fl is not None:
                    ids = []
                    for f in fl:
                        r = take_file(f)
                        if isinstance(r, dict):
                            conn.rollback()
                            return r
                        ids.append(r)
                    rec[key] = ids
            conn.execute(
                "INSERT INTO secure_values (user_id, type, value, date) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(user_id, type) DO UPDATE SET value = excluded.value, date = excluded.date",
                (me["id"], name, dump(rec), int(time.time())),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        kv_set(me["id"], "secure_secret_id", o.secure_secret_id)
        _gc_secure_files(me["id"])
        return secure_value_tl(me["id"], tname, stored_values(me["id"])[name])

    @on("account.deleteSecureValue")
    async def delete_secure_value(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        names = parse_types(request.obj.types)
        if names is None:
            return err(400, "SECURE_VALUE_TYPE_INVALID")
        conn = db.get_conn()
        for n in names:
            conn.execute("DELETE FROM secure_values WHERE user_id = ? AND type = ?", (me["id"], n))
        conn.commit()
        _gc_secure_files(me["id"])
        return OK

    def check_form_request(o):
        """-> (bot_row, requirements, None) or (None, None, rpc_error)."""
        if not o.public_key or "PUBLIC KEY" not in o.public_key:
            return None, None, err(400, "PUBLIC_KEY_REQUIRED")
        bot = db.get_user(o.bot_id)
        if bot is None or not bot.get("bot") or bot.get("deleted"):
            return None, None, err(400, "BOT_INVALID")
        reqs = parse_scope(o.scope)
        if reqs is None:
            return None, None, err(400, "SCOPE_INVALID" if (o.scope or "").strip() else "SCOPE_EMPTY")
        return bot, reqs, None

    @on("account.getAuthorizationForm")
    async def get_authorization_form(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        bot, reqs, e = check_form_request(request.obj)
        if e:
            return e
        vals = stored_values(me["id"])
        wanted = []
        for r in reqs:
            for it in r["items"]:
                if it["type"] in vals and it["type"] not in wanted:
                    wanted.append(it["type"])
        return {
            "_": "account.authorizationForm",
            "required_types": [required_type_tl(r) for r in reqs],
            "values": [secure_value_tl(me["id"], SECURE_TYPES[n], vals[n]) for n in wanted],
            "errors": [],
            "users": helpers.users_tl_for_ids([bot["id"]], me),
        }

    @on("account.acceptAuthorization")
    async def accept_authorization(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        bot, reqs, e = check_form_request(o)
        if e:
            return e
        cred = o.credentials
        if not cred.data or not cred.hash or not cred.secret:
            return err(400, "CREDENTIALS_INVALID")
        vals = stored_values(me["id"])
        allowed = {it["type"] for r in reqs for it in r["items"]}
        sent = []
        for h in o.value_hashes:
            n = TL_TO_SCOPE.get(getattr(h.type, "_", ""))
            if n is None or n not in allowed:
                return err(400, "SECURE_VALUE_TYPE_INVALID")
            if n not in vals:
                return err(400, "SECURE_VALUE_EMPTY")
            cur = secure_value_tl(me["id"], SECURE_TYPES[n], vals[n]).hash
            if bytes(h.hash) != bytes(cur):
                return err(400, "SECURE_VALUE_HASH_INVALID")
            sent.append(n)
        for r in reqs:
            if not r["one_of"] and r["items"][0]["type"] not in sent:
                return err(400, "SECURE_VALUE_EMPTY")
            if r["one_of"] and not any(it["type"] in sent for it in r["items"]):
                return err(400, "SECURE_VALUE_EMPTY")
        conn = db.get_conn()
        conn.execute(
            "INSERT INTO passport_grants (user_id, bot_id, scope, public_key, hashes, credentials, date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (me["id"], bot["id"], o.scope, o.public_key, json.dumps(sent),
             dump({"data": bytes(cred.data), "hash": bytes(cred.hash), "secret": bytes(cred.secret)}),
             int(time.time())),
        )
        conn.commit()
        logger.info("Passport: user {u} shared {t} with bot {b}", u=me["id"], t=sent, b=bot["id"])
        return OK

    # ======================= Business profile =================================

    @on("account.updateBusinessWorkHours")
    async def update_work_hours(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        wh = g(request.obj, "business_work_hours")
        if wh is None:
            kv_del(me["id"], "biz_hours")
        else:
            if not wh.timezone_id or not tz_known(wh.timezone_id):
                return err(400, "BUSINESS_WORK_HOURS_TIMEZONE_INVALID")
            spans = sorted((w.start_minute, w.end_minute) for w in wh.weekly_open)
            if not spans:
                return err(400, "BUSINESS_WORK_HOURS_EMPTY")
            for a, b in spans:
                if not (0 <= a < b <= WEEK + 1440):
                    return err(400, "BUSINESS_WORK_HOURS_PERIOD_INVALID")
            for (a1, b1), (a2, _b2) in zip(spans, spans[1:]):
                if a2 < b1:
                    return err(400, "BUSINESS_WORK_HOURS_PERIOD_INVALID")
            if spans[-1][1] > WEEK + spans[0][0]:
                return err(400, "BUSINESS_WORK_HOURS_PERIOD_INVALID")
            kv_set(me["id"], "biz_hours", {"timezone_id": wh.timezone_id, "weekly_open": spans})
        await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
        return OK

    @on("account.updateBusinessLocation")
    async def update_location(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        address, geo = g(o, "address"), g(o, "geo_point")
        if address is None and geo is None:
            kv_del(me["id"], "biz_location")
        else:
            if not (address or "").strip():
                return err(400, "BUSINESS_ADDRESS_INVALID")
            if len(address) > 96:
                return err(400, "BUSINESS_ADDRESS_INVALID")
            rec = {"address": address.strip()}
            if geo is not None and getattr(geo, "_", "") == "inputGeoPoint":
                if not (-90 <= geo.lat <= 90 and -180 <= geo.long <= 180):
                    return err(400, "GEO_POINT_INVALID")
                rec["geo"] = {"lat": geo.lat, "long": geo.long, "access_hash": secrets.randbits(62),
                              "accuracy_radius": g(geo, "accuracy_radius")}
            kv_set(me["id"], "biz_location", rec)
        await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
        return OK

    @on("account.updateBusinessGreetingMessage")
    async def update_greeting(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        m = g(request.obj, "message")
        if m is None:
            kv_del(me["id"], "biz_greeting")
            return OK
        if m.shortcut_id <= 0:
            return err(400, "SHORTCUT_INVALID")
        if m.no_activity_days not in GREETING_DAYS:
            return err(400, "BUSINESS_GREETING_NO_ACTIVITY_DAYS_INVALID")
        rec = _recip_in(m.recipients, me, resolve_user)
        if isinstance(rec, dict) and rec.get("_") == "rpc_error":
            return rec
        kv_set(me["id"], "biz_greeting", {"shortcut_id": m.shortcut_id, "recipients": rec,
                                           "no_activity_days": m.no_activity_days})
        return OK

    @on("account.updateBusinessAwayMessage")
    async def update_away(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        m = g(request.obj, "message")
        if m is None:
            kv_del(me["id"], "biz_away")
            return OK
        if m.shortcut_id <= 0:
            return err(400, "SHORTCUT_INVALID")
        st = getattr(m.schedule, "_", "")
        if st == "businessAwayMessageScheduleCustom":
            if m.schedule.start_date >= m.schedule.end_date:
                return err(400, "BUSINESS_AWAY_MESSAGE_SCHEDULE_INVALID")
            sch = {"_": st, "start_date": m.schedule.start_date, "end_date": m.schedule.end_date}
        elif st == "businessAwayMessageScheduleOutsideWorkHours":
            if not kv_get(me["id"], "biz_hours"):
                return err(400, "BUSINESS_WORK_HOURS_EMPTY")
            sch = {"_": st}
        elif st == "businessAwayMessageScheduleAlways":
            sch = {"_": st}
        else:
            return err(400, "BUSINESS_AWAY_MESSAGE_SCHEDULE_INVALID")
        rec = _recip_in(m.recipients, me, resolve_user)
        if isinstance(rec, dict) and rec.get("_") == "rpc_error":
            return rec
        kv_set(me["id"], "biz_away", {"shortcut_id": m.shortcut_id, "recipients": rec, "schedule": sch,
                                       "offline_only": bool(g(m, "offline_only"))})
        return OK

    @on("account.updateBusinessIntro")
    async def update_intro(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        i = g(request.obj, "intro")
        if i is None:
            kv_del(me["id"], "biz_intro")
            await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
            return OK
        title, desc = (i.title or "").strip(), (i.description or "").strip()
        if len(title) > MAX_INTRO_TITLE:
            return err(400, "BUSINESS_INTRO_TITLE_TOO_LONG")
        if len(desc) > MAX_INTRO_DESC:
            return err(400, "BUSINESS_INTRO_DESCRIPTION_TOO_LONG")
        rec = {"title": title, "description": desc}
        st = g(i, "sticker")
        if st is not None:
            if getattr(st, "_", "") != "inputDocument":
                return err(400, "DOCUMENT_INVALID")
            info = db.get_media_file(st.id)
            if info is None or info.get("kind") != "document":
                return err(400, "DOCUMENT_INVALID")
            rec["sticker"] = st.id
        kv_set(me["id"], "biz_intro", rec)
        await helpers.push_user_changed(client, me, viewer_ids=[], include_own=True)
        return OK

    # ======================= connected bots ====================================

    def rights_out(d: dict) -> TL:
        return TL.from_dict({"_": "businessBotRights", **_bool_flags(d, RIGHTS)})

    RIGHTS = ("reply", "read_messages", "delete_sent_messages", "delete_received_messages", "edit_name",
              "edit_bio", "edit_profile_photo", "edit_username", "view_gifts", "sell_gifts",
              "change_gift_settings", "transfer_and_upgrade_gifts", "transfer_stars", "manage_stories")

    def connection_tl(row, disabled: bool = False) -> TL:
        d = {"_": "botBusinessConnection", "connection_id": row["connection_id"], "user_id": row["user_id"],
             "dc_id": 2, "date": row["date"], "rights": rights_out(json.loads(row["rights"]))}
        if disabled:
            d["disabled"] = True
        return TL.from_dict(d)

    async def tell_bot(client, owner: dict, row, disabled: bool = False):
        env = TL.from_dict({
            "_": "updates",
            "updates": [TL.from_dict({"_": "updateBotBusinessConnect", "connection": connection_tl(row, disabled),
                                      "qts": 0})],
            "users": [TL.from_dict(helpers.to_tl_user(owner, viewer_id=row["bot_id"]))],
            "chats": [], "date": int(time.time()), "seq": 0,
        })
        try:
            await client.server.push_to_users({row["bot_id"]}, env, exclude_client=None)
        except Exception:
            logger.exception("business connection push failed")

    for _col, _ddl in (("confirmed", "INTEGER NOT NULL DEFAULT 1"), ("device", "TEXT NOT NULL DEFAULT ''"),
                       ("location", "TEXT NOT NULL DEFAULT ''")):
        if _col not in {r[1] for r in db.get_conn().execute("PRAGMA table_info(connected_bots)")}:
            db.get_conn().execute(f"ALTER TABLE connected_bots ADD COLUMN {_col} {_ddl}")
    db.get_conn().commit()

    def session_info(client) -> tuple[str, str]:
        """(device, location) of the session that made the request, as shown in the "new bot connection" notice."""
        try:
            r = db.get_conn().execute("SELECT device_model, app_version, ip FROM sessions WHERE auth_key_id = ?",
                                      (str(client.auth_data.auth_key_id),)).fetchone()
        except Exception:
            r = None
        if not r:
            return "Unknown device", "Unknown"
        dev = " ".join(x for x in (r[0], r[1]) if x) or "Unknown device"
        ip = r[2] or ""
        loc = "Local network" if ip.startswith(("127.", "10.", "192.168.", "172.16.", "::1")) or not ip else ip
        return dev, loc

    def new_connection_update(row, confirmed: bool) -> TL:
        d = {"_": "updateNewBotConnection", "confirmed": confirmed, "bot_id": row["bot_id"]}
        if not confirmed:
            d.update(date=row["date"], device=row["device"] or "Unknown device", location=row["location"] or "Unknown")
        return TL.from_dict(d)

    async def push_me(client, uid, upd, exclude=True):
        env = TL.from_dict({"_": "updates", "updates": [upd], "users": [], "chats": [], "date": int(time.time()), "seq": 0})
        try:
            await client.server.push_to_users({uid}, env, exclude_client=client if exclude else None)
        except Exception:
            logger.exception("bot connection notice push failed")

    def empty_updates() -> dict:
        return {"_": "updates", "updates": [], "users": [], "chats": [], "date": int(time.time()), "seq": 0}

    @on("account.updateConnectedBot")
    async def update_connected_bot(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        bot = resolve_user(o.bot, me)
        if bot is None or not bot.get("bot"):
            return err(400, "BOT_INVALID")
        conn = db.get_conn()
        cur = conn.execute("SELECT * FROM connected_bots WHERE user_id = ?", (me["id"],)).fetchone()
        if g(o, "deleted"):
            if cur is None or cur["bot_id"] != bot["id"]:
                return err(400, "BOT_BUSINESS_MISSING")
            conn.execute("DELETE FROM connected_bots WHERE user_id = ?", (me["id"],))
            conn.execute("DELETE FROM connected_bot_peers WHERE user_id = ?", (me["id"],))
            conn.commit()
            await tell_bot(client, me, cur, disabled=True)
            return empty_updates()
        rec = _recip_in(o.recipients, me, resolve_user, bot=True)
        if isinstance(rec, dict) and rec.get("_") == "rpc_error":
            return rec
        rights = {r: bool(g(o.rights, r)) for r in RIGHTS} if g(o, "rights") is not None else {}
        if cur is not None and cur["bot_id"] != bot["id"]:
            await tell_bot(client, me, cur, disabled=True)
        cid = cur["connection_id"] if cur is not None and cur["bot_id"] == bot["id"] else secrets.token_hex(8)
        conn.execute(
            "INSERT INTO connected_bots (user_id, bot_id, connection_id, recipients, rights, date) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET bot_id = excluded.bot_id, "
            "connection_id = excluded.connection_id, recipients = excluded.recipients, "
            "rights = excluded.rights, date = excluded.date",
            (me["id"], bot["id"], cid, json.dumps(rec), json.dumps(rights), int(time.time())),
        )
        fresh = cur is None or cur["bot_id"] != bot["id"]
        if fresh:
            conn.execute("DELETE FROM connected_bot_peers WHERE user_id = ?", (me["id"],))
            dev, loc = session_info(client)
            conn.execute("UPDATE connected_bots SET confirmed = 0, device = ?, location = ? WHERE user_id = ?",
                         (dev, loc, me["id"]))
        conn.commit()
        newrow = conn.execute("SELECT * FROM connected_bots WHERE user_id = ?", (me["id"],)).fetchone()
        await tell_bot(client, me, newrow)
        if fresh:   # layer 227: the account's other sessions are asked to confirm the new connection
            await push_me(client, me["id"], new_connection_update(newrow, False))
        return empty_updates()

    @on("account.getConnectedBots")
    async def get_connected_bots(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row = db.get_conn().execute("SELECT * FROM connected_bots WHERE user_id = ?", (me["id"],)).fetchone()
        if row is None:
            return {"_": "account.connectedBots", "connected_bots": [], "users": []}
        return {
            "_": "account.connectedBots",
            "connected_bots": [TL.from_dict({
                "_": "connectedBot", "flags": 0, "bot_id": row["bot_id"],
                "recipients": _recip_out(json.loads(row["recipients"]), bot=True),
                "rights": rights_out(json.loads(row["rights"])),
                "date": row["date"], "device": row["device"] or None, "location": row["location"] or None,
            })],
            "users": helpers.users_tl_for_ids([row["bot_id"]], me),
        }

    @on("account.confirmBotConnection")
    async def confirm_bot_connection(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        bot = resolve_user(request.obj.bot_id, me)
        if bot is None or not bot.get("bot"):
            return err(400, "BOT_INVALID")
        conn = db.get_conn()
        row = conn.execute("SELECT * FROM connected_bots WHERE user_id = ? AND bot_id = ?", (me["id"], bot["id"])).fetchone()
        if row is None:
            return err(400, "BOT_BUSINESS_MISSING")
        if not row["confirmed"]:
            conn.execute("UPDATE connected_bots SET confirmed = 1 WHERE user_id = ?", (me["id"],))
            conn.commit()
            await push_me(client, me["id"], new_connection_update(row, True))
        return {"_": "boolTrue"}

    @on("account.getBotBusinessConnection")
    async def get_bot_business_connection(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        if not me.get("bot"):
            return err(400, "BOT_METHOD_INVALID")
        row = db.get_conn().execute(
            "SELECT * FROM connected_bots WHERE connection_id = ? AND bot_id = ?",
            (request.obj.connection_id, me["id"]),
        ).fetchone()
        if row is None:
            return err(400, "CONNECTION_ID_INVALID")
        owner = db.get_user(row["user_id"])
        return {
            "_": "updates",
            "updates": [TL.from_dict({"_": "updateBotBusinessConnect", "connection": connection_tl(row), "qts": 0})],
            "users": [TL.from_dict(helpers.to_tl_user(owner, viewer_id=me["id"]))],
            "chats": [], "date": int(time.time()), "seq": 0,
        }

    def peer_user_for_bot(me, peer):
        resolved = helpers.resolve_input_peer(peer, me)
        if resolved is None or resolved[0] != "user" or resolved[1]["id"] == me["id"]:
            return None
        return resolved[1]

    @on("account.toggleConnectedBotPaused")
    async def toggle_connected_bot_paused(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        u = peer_user_for_bot(me, request.obj.peer)
        if u is None:
            return err(400, "PEER_ID_INVALID")
        conn = db.get_conn()
        if conn.execute("SELECT 1 FROM connected_bots WHERE user_id = ?", (me["id"],)).fetchone() is None:
            return err(400, "BOT_BUSINESS_MISSING")
        conn.execute(
            "INSERT INTO connected_bot_peers (user_id, peer_id, paused) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, peer_id) DO UPDATE SET paused = excluded.paused",
            (me["id"], u["id"], int(bool(request.obj.paused))),
        )
        conn.commit()
        return OK

    @on("account.disablePeerConnectedBot")
    async def disable_peer_connected_bot(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        u = peer_user_for_bot(me, request.obj.peer)
        if u is None:
            return err(400, "PEER_ID_INVALID")
        conn = db.get_conn()
        if conn.execute("SELECT 1 FROM connected_bots WHERE user_id = ?", (me["id"],)).fetchone() is None:
            return err(400, "BOT_BUSINESS_MISSING")
        conn.execute(
            "INSERT INTO connected_bot_peers (user_id, peer_id, disabled) VALUES (?, ?, 1) "
            "ON CONFLICT(user_id, peer_id) DO UPDATE SET disabled = 1",
            (me["id"], u["id"]),
        )
        conn.commit()
        return OK

    # ======================= business chat links ===============================

    def link_tl(row) -> TL:
        out = {"_": "businessChatLink", "link": f"https://t.me/m/{row['slug']}", "message": row["message"],
               "views": row["views"]}
        if row["entities"]:
            out["entities"] = deep_tl(load(row["entities"]))
        if row["title"]:
            out["title"] = row["title"]
        return TL.from_dict(out)

    def check_link_input(li):
        msg = li.message or ""
        if not msg.strip():
            return None, err(400, "MESSAGE_EMPTY")
        if len(msg) > MAX_LINK_MESSAGE:
            return None, err(400, "MESSAGE_TOO_LONG")
        title = (g(li, "title") or "").strip()
        if len(title) > MAX_LINK_TITLE:
            return None, err(400, "CHATLINK_TITLE_TOO_LONG")
        return (msg, dump(entities_in(g(li, "entities"))) if g(li, "entities") else None, title or None), None

    @on("account.createBusinessChatLink")
    async def create_business_chat_link(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        vals, e = check_link_input(request.obj.link)
        if e:
            return e
        conn = db.get_conn()
        n = conn.execute("SELECT COUNT(*) c FROM business_chat_links WHERE user_id = ?", (me["id"],)).fetchone()["c"]
        if n >= MAX_BUSINESS_LINKS:
            return err(400, "CHATLINKS_TOO_MUCH")
        slug = secrets.token_hex(6)
        conn.execute(
            "INSERT INTO business_chat_links (slug, user_id, message, entities, title, views, date) "
            "VALUES (?, ?, ?, ?, ?, 0, ?)", (slug, me["id"], vals[0], vals[1], vals[2], int(time.time())))
        conn.commit()
        return link_tl(conn.execute("SELECT * FROM business_chat_links WHERE slug = ?", (slug,)).fetchone())

    def slug_of(s: str) -> str:
        s = (s or "").strip()
        return s.rsplit("/", 1)[-1]

    @on("account.editBusinessChatLink")
    async def edit_business_chat_link(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        slug = slug_of(request.obj.slug)
        row = conn.execute("SELECT * FROM business_chat_links WHERE slug = ? AND user_id = ?",
                           (slug, me["id"])).fetchone()
        if row is None:
            return err(400, "CHATLINK_SLUG_EXPIRED")
        vals, e = check_link_input(request.obj.link)
        if e:
            return e
        conn.execute("UPDATE business_chat_links SET message = ?, entities = ?, title = ? WHERE slug = ?",
                     (vals[0], vals[1], vals[2], slug))
        conn.commit()
        return link_tl(conn.execute("SELECT * FROM business_chat_links WHERE slug = ?", (slug,)).fetchone())

    @on("account.deleteBusinessChatLink")
    async def delete_business_chat_link(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        conn = db.get_conn()
        cur = conn.execute("DELETE FROM business_chat_links WHERE slug = ? AND user_id = ?",
                           (slug_of(request.obj.slug), me["id"]))
        conn.commit()
        return OK if cur.rowcount else err(400, "CHATLINK_SLUG_EXPIRED")

    @on("account.getBusinessChatLinks")
    async def get_business_chat_links(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        rows = db.get_conn().execute(
            "SELECT * FROM business_chat_links WHERE user_id = ? ORDER BY date DESC", (me["id"],)).fetchall()
        return {"_": "account.businessChatLinks", "links": [link_tl(r) for r in rows], "chats": [], "users": []}

    @on("account.resolveBusinessChatLink")
    async def resolve_business_chat_link(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        slug = slug_of(request.obj.slug)
        if not slug:
            return err(400, "CHATLINK_SLUG_EMPTY")
        conn = db.get_conn()
        row = conn.execute("SELECT * FROM business_chat_links WHERE slug = ?", (slug,)).fetchone()
        owner = db.get_user(row["user_id"]) if row is not None else None
        if row is None or owner is None or owner.get("deleted"):
            return err(400, "CHATLINK_SLUG_EXPIRED")
        if owner["id"] != me["id"]:
            conn.execute("UPDATE business_chat_links SET views = views + 1 WHERE slug = ?", (slug,))
            conn.commit()
        out = {"_": "account.resolvedBusinessChatLinks",
               "peer": TL.from_dict({"_": "peerUser", "user_id": owner["id"]}),
               "message": row["message"], "chats": [], "users": helpers.users_tl_for_ids([owner["id"]], me)}
        if row["entities"]:
            out["entities"] = deep_tl(load(row["entities"]))
        return out

    # ======================= paid messages =====================================

    def parent_of(me, o):
        """-> (parent_id, None) or (None, rpc_error)."""
        if g(o, "parent_peer") is None:
            return 0, None
        resolved = helpers.resolve_input_peer(o.parent_peer, me)
        if resolved is None or resolved[0] != "chat" or resolved[1]["kind"] != "broadcast":
            return None, err(400, "PEER_ID_INVALID")
        if resolved[1]["creator_id"] != me["id"]:
            return None, err(400, "CHAT_ADMIN_REQUIRED")
        return resolved[1]["id"], None

    @on("account.getPaidMessagesRevenue")
    async def get_paid_messages_revenue(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        _parent, e = parent_of(me, request.obj)
        if e:
            return e
        if resolve_user(request.obj.user_id, me) is None:
            return err(400, "USER_ID_INVALID")
        from velkryn.methods.messages import paid_messages as _pm
        return {"_": "account.paidMessagesRevenue",
                "stars_amount": _pm.revenue(me["id"], request.obj.user_id.user_id if hasattr(request.obj.user_id, "user_id")
                                            else resolve_user(request.obj.user_id, me)["id"])}

    @on("account.toggleNoPaidMessagesException")
    async def toggle_no_paid_messages_exception(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        parent, e = parent_of(me, o)
        if e:
            return e
        u = resolve_user(o.user_id, me)
        if u is None or u["id"] == me["id"]:
            return err(400, "USER_ID_INVALID")
        conn = db.get_conn()
        if g(o, "require_payment"):
            conn.execute("DELETE FROM no_paid_exceptions WHERE owner_id = ? AND parent_id = ? AND user_id = ?",
                         (me["id"], parent, u["id"]))
        else:
            conn.execute("INSERT OR IGNORE INTO no_paid_exceptions (owner_id, parent_id, user_id) VALUES (?, ?, ?)",
                         (me["id"], parent, u["id"]))
        conn.commit()
        return OK
