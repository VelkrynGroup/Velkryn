"""messages.requestUrlAuth / acceptUrlAuth: "Log in with Telegram" for inline-keyboard url-auth buttons and plain links.

* A ``keyboardButtonUrlAuth`` of a bot message (``peer`` + ``msg_id`` + ``button_id``) names the bot (the message's sender)
  and the link.  A bare ``url`` names the bot through ``bot_domains`` (operator: ``register_bot_domain(bot_id, domain)``).
  Anything else -> ``urlAuthResultDefault`` (just open the link).
* First visit -> ``urlAuthResultRequest`` (bot, domain, write access offered); a repeat visit of an approved domain ->
  ``urlAuthResultAccepted`` at once.  ``acceptUrlAuth`` stores the grant (``url_auth_grants``) and returns the link with the
  Login Widget payload ``#tgAuthResult=<base64url json>``: id, first_name, last_name, username, auth_date and
  ``hash`` = HMAC-SHA256(sha256(bot_token), "key=value\\n..." sorted), the check the website does with the bot token.
* Match codes (layer 225, ``VELKRYN_URLAUTH_MATCH=1``): the first-visit request also stores a one-time code
  (``url_auth_pending``, 5 min) and offers it among decoys in ``match_codes``; ``acceptUrlAuth(match_code)`` must carry the
  right one, ``checkUrlAuthMatchCode`` verifies it without consuming it.
* ``declineUrlAuth`` drops the pending request and forgets the grant of that domain (the next visit asks again).
* ``write_allowed`` is remembered, and lets the bot message the user (``bots.canSendMessage``-style permission is not changed).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse

import velkryn.db as db
from velkryn.tl import TL


def init_tables(conn=None) -> None:
    conn = conn or db.get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS bot_domains (
            bot_id INTEGER NOT NULL, domain TEXT NOT NULL, PRIMARY KEY (bot_id, domain));
        CREATE TABLE IF NOT EXISTS url_auth_grants (
            user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, domain TEXT NOT NULL,
            write_allowed INTEGER NOT NULL DEFAULT 0, date INTEGER NOT NULL,
            phone_shared INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, bot_id, domain));
        CREATE TABLE IF NOT EXISTS url_auth_pending (
            user_id INTEGER NOT NULL, domain TEXT NOT NULL, bot_id INTEGER NOT NULL,
            code TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY (user_id, domain));
    """)
    for table, col in (("bot_domains", "request_phone"), ("url_auth_grants", "phone_shared")):  # older databases
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def register_bot_domain(bot_id: int, domain: str, request_phone: bool = False) -> None:
    """request_phone: logins on this domain ask for the user's phone number (urlAuthResultRequest.request_phone_number)."""
    init_tables()
    c = db.get_conn()
    c.execute("INSERT OR IGNORE INTO bot_domains (bot_id, domain) VALUES (?, ?)", (bot_id, domain.lower()))
    c.execute("UPDATE bot_domains SET request_phone=? WHERE bot_id=? AND domain=?", (1 if request_phone else 0, bot_id, domain.lower()))
    c.commit()


def _phone_requested(bot_id: int, dom: str) -> bool:
    r = db.get_conn().execute("SELECT request_phone FROM bot_domains WHERE bot_id=? AND domain=?", (bot_id, dom)).fetchone()
    return bool(r and r[0])


def _browser_info(client) -> dict:
    """urlAuthResultRequest.browser/platform/ip/region (all four travel under one flag) from the asking session.
    There is no GeoIP database: region is only told apart as local network / unknown."""
    import ipaddress
    row = None
    try:
        row = db.get_session(str(client.auth_data.auth_key_id))
    except Exception:
        pass
    ip = ""
    if row is not None:
        ip = (row["ip"] or "")
    if not ip:
        pi = getattr(client, "peerinfo", None)
        ip = str(pi[0]) if pi else ""
    try:
        a = ipaddress.ip_address(ip)
        region = "Local network" if (a.is_private or a.is_loopback) else "Unknown"
    except ValueError:
        region = "Unknown"
    dev = (row["device_model"] if row is not None else "") or "Unknown"
    plat = (row["platform"] if row is not None else "") or "Unknown"
    return {"browser": dev, "platform": plat, "ip": ip or "Unknown", "region": region}


def domain_of(url: str) -> str | None:
    try:
        u = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return None
    return (u.hostname or "").lower() or None


def _err(msg: str) -> dict:
    return {"_": "rpc_error", "error_code": 400, "error_message": msg}


def _find_button(msg_id: int, button_id: int):
    import velkryn.methods.messages.messages_final as msf
    mk = msf._markup_get(msg_id)
    for row in getattr(mk, "rows", None) or []:
        for b in row.buttons:
            if getattr(b, "_", "") == "keyboardButtonUrlAuth" and b.button_id == button_id:
                return b
    return None


def resolve(helpers, me: dict, obj):
    """-> (bot_row | None, url | None, error | None)."""
    init_tables()
    peer = getattr(obj, "peer", None)
    msg_id = getattr(obj, "msg_id", None)
    button_id = getattr(obj, "button_id", None)
    url = getattr(obj, "url", None)
    if peer is not None and msg_id is not None:
        resolved = helpers.resolve_input_peer(peer, me)
        if resolved is None:
            return None, None, _err("PEER_ID_INVALID")
        kind, target = resolved
        row = db.get_message(msg_id)
        if row is None:
            return None, None, _err("MESSAGE_ID_INVALID")
        if kind == "chat":
            same = row.get("to_chat_id") == target["id"]
        else:
            same = row.get("to_chat_id") is None and {row["from_user_id"], row.get("to_user_id")} == {me["id"], target["id"]}
        if not same:
            return None, None, _err("MESSAGE_ID_INVALID")
        btn = _find_button(msg_id, button_id)
        if btn is None:
            return None, None, _err("BUTTON_ID_INVALID")
        bot = db.get_user(row["from_user_id"])
        if bot is None or not bot.get("bot"):
            return None, None, _err("BOT_INVALID")
        return bot, btn.url, None
    if url:
        dom = domain_of(url)
        if not dom:
            return None, None, _err("URL_INVALID")
        r = db.get_conn().execute("SELECT bot_id FROM bot_domains WHERE domain=? ORDER BY bot_id LIMIT 1", (dom,)).fetchone()
        return (db.get_user(r[0]) if r else None), url, None
    return None, None, _err("URL_INVALID")


PENDING_TTL = 300


def match_enabled() -> bool:
    return os.environ.get("VELKRYN_URLAUTH_MATCH", "0") == "1"


def _pending(user_id: int, dom: str):
    r = db.get_conn().execute("SELECT bot_id, code, created FROM url_auth_pending WHERE user_id=? AND domain=?",
                              (user_id, dom)).fetchone()
    if r is None or r[2] + PENDING_TTL < int(time.time()):
        return None
    return {"bot_id": r[0], "code": r[1]}


def _store_pending(user_id: int, dom: str, bot_id: int, code: str) -> None:
    c = db.get_conn()
    c.execute("DELETE FROM url_auth_pending WHERE created < ?", (int(time.time()) - PENDING_TTL,))
    c.execute("INSERT OR REPLACE INTO url_auth_pending (user_id, domain, bot_id, code, created) VALUES (?,?,?,?,?)",
              (user_id, dom, bot_id, code, int(time.time())))
    c.commit()


def check_match_code(user_id: int, url: str, code: str) -> bool:
    """True if `code` is the live match code of this user's pending request for the link's domain."""
    init_tables()
    dom = domain_of(url or "")
    p = _pending(user_id, dom) if dom else None
    return bool(p and code and hmac.compare_digest(p["code"], str(code).strip()))


def decline(user_id: int, url: str) -> bool:
    """Forget the pending request and the grant for the link's domain. False if the url is unusable."""
    init_tables()
    dom = domain_of(url or "")
    if not dom:
        return False
    c = db.get_conn()
    c.execute("DELETE FROM url_auth_pending WHERE user_id=? AND domain=?", (user_id, dom))
    c.execute("DELETE FROM url_auth_grants WHERE user_id=? AND domain=?", (user_id, dom))
    c.commit()
    return True


def signed_url(bot: dict, me: dict, url: str, share_phone: bool = False) -> str:
    data = {"id": me["id"], "first_name": me.get("first_name") or "", "auth_date": int(time.time())}
    if share_phone and me.get("phone"):
        data["phone_number"] = str(me["phone"]).lstrip("+")
    if me.get("last_name"):
        data["last_name"] = me["last_name"]
    if me.get("username"):
        data["username"] = me["username"]
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    key = hashlib.sha256((bot.get("bot_token") or "").encode()).digest()
    data["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    payload = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    base = url.split("#", 1)[0]
    return f"{base}#tgAuthResult={payload}"


def request(helpers, me: dict, obj, client=None):
    bot, url, e = resolve(helpers, me, obj)
    if e:
        return e
    if bot is None:
        return {"_": "urlAuthResultDefault"}
    dom = domain_of(url) or ""
    g = db.get_conn().execute("SELECT phone_shared FROM url_auth_grants WHERE user_id=? AND bot_id=? AND domain=?",
                              (me["id"], bot["id"], dom)).fetchone()
    want_phone = _phone_requested(bot["id"], dom)
    if g:
        return {"_": "urlAuthResultAccepted", "url": signed_url(bot, me, url, bool(g[0]) and want_phone)}
    out = {"_": "urlAuthResultRequest", "request_write_access": True, "bot": helpers.users_tl_for_ids({bot["id"]}, me)[0],
           "domain": dom}
    if want_phone:
        out["request_phone_number"] = True
    if client is not None and not getattr(obj, "in_app_origin", None):
        out.update(_browser_info(client))  # a login started in the app's own browser (in_app_origin) has nothing to show
    if match_enabled():
        code = f"{secrets.randbelow(100):02d}"
        decoys = []
        while len(decoys) < 3:
            d = f"{secrets.randbelow(100):02d}"
            if d != code and d not in decoys:
                decoys.append(d)
        opts = decoys + [code]
        secrets.SystemRandom().shuffle(opts)
        _store_pending(me["id"], dom, bot["id"], code)
        tl = TL.from_dict(out)
        tl.match_codes = opts  # layer-224 field: a plain attribute, TL.encode writes it for 224+ connections only
        tl.match_codes_first = True  # layer 225 flag: the client shows the code picker before the confirmation
        return tl
    return out


def accept(helpers, me: dict, obj):
    bot, url, e = resolve(helpers, me, obj)
    if e:
        return e
    if bot is None:
        return {"_": "urlAuthResultDefault"}
    dom = domain_of(url) or ""
    pend = _pending(me["id"], dom)
    if pend is not None and pend["bot_id"] == bot["id"]:
        mc = getattr(obj, "match_code", None)
        if not mc or not hmac.compare_digest(pend["code"], str(mc).strip()):
            return _err("MATCH_CODE_INVALID")
        db.get_conn().execute("DELETE FROM url_auth_pending WHERE user_id=? AND domain=?", (me["id"], dom))
    write = 1 if getattr(obj, "write_allowed", False) is True or getattr(getattr(obj, "write_allowed", None), "_", "") == "true" else 0
    share = bool(getattr(obj, "share_phone_number", False)) and _phone_requested(bot["id"], dom)  # only if it was asked for
    conn = db.get_conn()
    conn.execute("INSERT INTO url_auth_grants (user_id, bot_id, domain, write_allowed, phone_shared, date) VALUES (?,?,?,?,?,?) "
                 "ON CONFLICT(user_id, bot_id, domain) DO UPDATE SET write_allowed=MAX(write_allowed, excluded.write_allowed), "
                 "phone_shared=excluded.phone_shared, date=excluded.date",
                 (me["id"], bot["id"], dom, write, 1 if share else 0, int(time.time())))
    conn.commit()
    return {"_": "urlAuthResultAccepted", "url": signed_url(bot, me, url, share)}
