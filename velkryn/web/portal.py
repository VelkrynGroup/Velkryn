"""Web portal - the server's own "my.telegram.org": sign in (code from the app, plus the cloud password when the account
has two-step verification), create / edit your API application (api_id + api_hash), delete your account (needs an
11-character code from the app), log out.

It runs inside the main server process (started from __main__ via ``install``), so the confirmation code can be
delivered straight into the account's chat with the system account.  Pure standard library, no extra packages.

Settings (environment):
  VELKRYN_PORTAL_PORT=8081        port of the web site; 0 turns the portal off
  VELKRYN_PORTAL_HOST=0.0.0.0     address to listen on
  VELKRYN_BRAND=Velkryn          name shown on the site
  VELKRYN_PORTAL_MAX_APPS=1       applications per account (the real service allows one)
  VELKRYN_PORTAL_SECURE=1         mark cookies Secure (set when the site is served over HTTPS)
  VELKRYN_PORTAL_TRUST_PROXY=1    take the client address from X-Forwarded-For (only behind your own reverse proxy)
Run it behind a reverse proxy with TLS in production; the portal itself speaks plain HTTP.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.api_apps_db as apps
from velkryn.utils import srp

WEB = Path(__file__).resolve().parent
PLATFORMS = [("android", "Android"), ("ios", "iOS"), ("wp", "Windows Phone"), ("bb", "BlackBerry"),
             ("desktop", "Desktop"), ("web", "Web"), ("ubp", "Ubuntu phone"), ("other", "Other (specify in description)")]
CODE_TTL = 300                    # seconds a confirmation code is valid
CODE_ATTEMPTS = 5                 # wrong guesses before the code is burnt
DELETE_CODE_BYTES = 8             # token_urlsafe(8) -> 11 characters like "wEbpFWCNSMY"
DELETE_CODE_RE = re.compile(r"[A-Za-z0-9_-]{11}")
MAX_PASSWORD_LEN = 512
SESSION_TTL = 24 * 3600           # a session without "keep me signed in"
REMEMBER_TTL = 30 * 24 * 3600
MAX_BODY = 64 * 1024
STATIC_FILES = {"style.css": "text/css; charset=utf-8", "app.js": "application/javascript; charset=utf-8",
                "favicon.svg": "image/svg+xml", "logo.png": "image/png"}

# set by install(): how to talk to the rest of the server
_ctx: dict = {"send_text": None, "push_changed": None, "host": "127.0.0.1", "port": 4430, "dc": 2, "server": None}


# ------------------------------------------------------------------ settings

def brand() -> str:
    return os.environ.get("VELKRYN_BRAND", "Velkryn").strip() or "Velkryn"


def max_apps() -> int:
    try:
        return max(1, int(os.environ.get("VELKRYN_PORTAL_MAX_APPS", "1")))
    except ValueError:
        return 1


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------------------------ storage

def init_tables() -> None:
    c = db.get_conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS portal_sessions (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
            created INTEGER NOT NULL, expires INTEGER NOT NULL, ip TEXT NOT NULL DEFAULT '', ua TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS portal_sessions_user ON portal_sessions (user_id);
        CREATE TABLE IF NOT EXISTS portal_codes (random_hash TEXT PRIMARY KEY, purpose TEXT NOT NULL,
            phone TEXT NOT NULL DEFAULT '', user_id INTEGER NOT NULL DEFAULT 0, code_hash TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS portal_rate (key TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS portal_rate_key ON portal_rate (key, ts);
        """
    )
    c.commit()


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


_hits = 0


def hit(key: str, limit: int, window: int) -> bool:
    """Count one hit on ``key``; False when more than ``limit`` hits happened in the last ``window`` seconds."""
    global _hits
    _hits += 1
    if _hits % 200 == 0:
        cleanup()                                   # keep the rate / code / session tables from growing without bound
    c = db.get_conn()
    now = int(time.time())
    n = c.execute("SELECT COUNT(*) FROM portal_rate WHERE key=? AND ts>?", (key, now - window)).fetchone()[0]
    if n >= limit:
        return False
    c.execute("INSERT INTO portal_rate (key, ts) VALUES (?,?)", (key, now))
    c.commit()
    return True


def cleanup() -> None:
    c = db.get_conn()
    now = int(time.time())
    c.execute("DELETE FROM portal_sessions WHERE expires<?", (now,))
    c.execute("DELETE FROM portal_codes WHERE expires<?", (now,))
    c.execute("DELETE FROM portal_rate WHERE ts<?", (now - 86400,))
    c.commit()


def normalize_phone(raw: str) -> str | None:
    digits = re.sub(r"[\s\-().]", "", raw or "")
    if digits.startswith("+"):
        digits = digits[1:]
    return digits if digits.isdigit() and 7 <= len(digits) <= 15 else None


def find_user(digits: str):
    """Account that may use the portal for this phone, else None (bots, system accounts and deleted ones cannot)."""
    u = db.get_user_by_phone("+" + digits) or db.get_user_by_phone(digits)
    if u is None or u.get("bot") or u.get("deleted"):
        return None
    try:
        import velkryn.methods.bots.system_accounts as sysacc
        if sysacc.is_system(u["id"]):
            return None
    except Exception:
        pass
    return u


async def _send_text(user_id: int, text: str) -> None:
    fn = _ctx.get("send_text")
    if fn is not None:
        await fn(user_id, text)


def start_code(purpose: str, phone: str, user, token: bool = False) -> tuple[str, str | None]:
    """Create a confirmation code record -> (random_hash, code or None).  For an unknown phone a record nobody can satisfy is created,
    so the answer looks the same (no account enumeration).  The caller delivers the code."""
    code = (secrets.token_urlsafe(DELETE_CODE_BYTES) if token else f"{secrets.randbelow(10**6):06d}") \
        if user is not None else secrets.token_hex(8)
    rh = secrets.token_urlsafe(18)
    c = db.get_conn()
    c.execute("INSERT INTO portal_codes (random_hash, purpose, phone, user_id, code_hash, expires) VALUES (?,?,?,?,?,?)",
              (rh, purpose, phone, user["id"] if user else 0, _h(rh + code), int(time.time()) + CODE_TTL))
    c.commit()
    return rh, (code if user is not None else None)


def check_code(purpose: str, random_hash: str, code: str, phone: str | None = None, user_id: int | None = None):
    """-> (user_id, None) or (None, (message, restart)).  A record survives wrong guesses until CODE_ATTEMPTS."""
    c = db.get_conn()
    r = c.execute("SELECT * FROM portal_codes WHERE random_hash=? AND purpose=?", (random_hash or "", purpose)).fetchone()
    if r is None or r["expires"] < time.time():
        return None, ("The confirmation code has expired. Please start again.", True)
    if (phone is not None and r["phone"] != phone) or (user_id is not None and r["user_id"] != user_id):
        return None, ("Invalid confirmation code.", True)
    if r["attempts"] >= CODE_ATTEMPTS:
        c.execute("DELETE FROM portal_codes WHERE random_hash=?", (random_hash,)); c.commit()
        return None, ("Too many attempts. Please start again.", True)
    c.execute("UPDATE portal_codes SET attempts=attempts+1 WHERE random_hash=?", (random_hash,))
    c.commit()
    if r["user_id"] == 0 or not hmac.compare_digest(_h(random_hash + (code or "").strip()), r["code_hash"]):
        return None, ("Invalid confirmation code.", False)
    c.execute("DELETE FROM portal_codes WHERE random_hash=?", (random_hash,)); c.commit()
    return r["user_id"], None


def start_password_step(phone: str, user_id: int) -> str:
    """A record that says "this phone / account is now waiting for its cloud password" -> random_hash."""
    rh = secrets.token_urlsafe(18)
    c = db.get_conn()
    c.execute("INSERT INTO portal_codes (random_hash, purpose, phone, user_id, code_hash, expires) VALUES (?,?,?,?,?,?)",
              (rh, "login_pw", phone, user_id, "-", int(time.time()) + CODE_TTL))
    c.commit()
    return rh


async def check_cloud_password(random_hash: str, phone: str, password: str, ip: str):
    """-> (user_id, None) or (None, (message, restart)).  The password is checked against the stored SRP verifier;
    guesses are limited per record, per account and per IP."""
    c = db.get_conn()
    r = c.execute("SELECT * FROM portal_codes WHERE random_hash=? AND purpose='login_pw'", (random_hash or "",)).fetchone()
    if r is None or r["expires"] < time.time():
        return None, ("The session has expired. Please start again.", True)
    if r["phone"] != phone or r["user_id"] == 0:
        return None, ("Invalid password.", True)
    if r["attempts"] >= CODE_ATTEMPTS:
        c.execute("DELETE FROM portal_codes WHERE random_hash=?", (random_hash,)); c.commit()
        return None, ("Too many attempts. Please start again.", True)
    uid = r["user_id"]
    if not hit(f"pw:u:{uid}", 10, 900) or not hit(f"pw:ip:{ip}", 40, 3600):
        return None, ("Too many attempts. Please try again later.", False)
    c.execute("UPDATE portal_codes SET attempts=attempts+1 WHERE random_hash=?", (random_hash,)); c.commit()
    pw = db.get_password_row(uid)
    if pw is None:
        return None, ("Two-step verification was turned off. Please start again.", True)
    if not password or len(password) > MAX_PASSWORD_LEN:
        return None, ("Invalid password.", False)
    ok = await asyncio.to_thread(srp.check_password, password, pw["g"], pw["p"], pw["salt1"], pw["salt2"], pw["verifier"])
    if not ok:
        return None, ("Invalid password.", False)
    c.execute("DELETE FROM portal_codes WHERE random_hash=?", (random_hash,)); c.commit()
    return uid, None


def open_session(req, uid: int, remember: bool) -> dict:
    token, ttl = new_session(uid, remember, req.ip, req.headers.get("user-agent", ""))
    req.set_cookies.append(cookie("pt_session", token, ttl if remember else None))
    cleanup()
    return {"ok": True, "redirect": getattr(req, "login_redirect", "/apps")}


def new_session(user_id: int, remember: bool, ip: str, ua: str) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    ttl = REMEMBER_TTL if remember else SESSION_TTL
    c = db.get_conn()
    c.execute("INSERT INTO portal_sessions (token_hash, user_id, created, expires, ip, ua) VALUES (?,?,?,?,?,?)",
              (_h(token), user_id, int(time.time()), int(time.time()) + ttl, ip[:64], ua[:200]))
    c.execute("DELETE FROM portal_sessions WHERE user_id=? AND token_hash NOT IN "
              "(SELECT token_hash FROM portal_sessions WHERE user_id=? ORDER BY created DESC LIMIT 10)", (user_id, user_id))
    c.commit()
    return token, ttl


def session_user(token: str | None):
    if not token:
        return None
    r = db.get_conn().execute("SELECT user_id, expires FROM portal_sessions WHERE token_hash=?", (_h(token),)).fetchone()
    if r is None or r["expires"] < time.time():
        return None
    u = db.get_user(r["user_id"])
    return u if u is not None and not u.get("deleted") else None


def drop_session(token: str | None) -> None:
    if token:
        c = db.get_conn()
        c.execute("DELETE FROM portal_sessions WHERE token_hash=?", (_h(token),)); c.commit()


# ------------------------------------------------------------------ rendering

def tpl(name: str, **vals) -> str:
    out = (WEB / "templates" / name).read_text(encoding="utf8")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: vals.get(m.group(1), m.group(0)), out)     # one pass: values are never re-scanned


esc = html.escape


def page(req, title: str, content: str, user=None, active: str = "", narrow: bool = False) -> bytes:
    if user is not None:
        chev = '<svg class="chev" viewBox="0 0 24 24"><path d="M9 6l6 6-6 6"/></svg>'
        def item(path, label, sub, key, cls=""):
            act = " active" if active == key else ""
            return (f'<a class="mi{act}{cls}" href="{path}"><span class="mi-t"><b>{label}</b><small>{sub}</small></span>{chev}</a>')
        nav = ('<nav class="menu">'
               + item("/apps", "Development Tools", "Create and manage your API apps.", "apps")
               + item("/delete", "Delete account", "Permanently remove your account.", "delete", " danger")
               + f'<form method="post" action="/auth/logout"><input type="hidden" name="csrf" value="{esc(req.csrf)}">'
                 f'<button class="mi" type="submit"><span class="mi-t"><b>Log out</b><small>Sign out on this device.</small></span>{chev}</button></form>'
               + '</nav>')                                                              # logout is always last
    else:
        nav = ""
    return tpl("base.html", title=esc(title), brand=esc(brand()), csrf=esc(req.csrf), nav=nav, content=content,
               main_class="narrow" if narrow else "").encode("utf8")


def app_fields(a: dict | None = None) -> str:
    a = a or {}
    plat = a.get("platform") or "android"
    radios = "".join(
        f'<label><input type="radio" name="platform" value="{k}"{" checked" if k == plat else ""}> {esc(v)}</label>'
        for k, v in PLATFORMS)
    return tpl("app_fields.html", title=esc(a.get("title", "")), short_name=esc(a.get("short_name", "")),
               url=esc(a.get("url", "")), desc=esc(a.get("description", "")), platforms=radios)


def server_info() -> dict:
    pem = ""
    try:
        pem = (Path(__file__).resolve().parent.parent.parent / "data" / "secrets" / "pubkey.asc").read_text().strip()
    except OSError:
        pass
    return {"host": _ctx["host"], "port": _ctx["port"], "dc": _ctx["dc"], "pem": pem}


def render_apps(req, user) -> bytes:
    mine = apps.list_apps(user["id"])
    parts = []
    si = server_info()
    key_block = f'<pre class="key">{esc(si["pem"])}</pre>' if si["pem"] else '<span class="muted">not available</span>'
    for a in mine[:max_apps()]:
        status = '<span class="badge bad">Blocked</span>' if a["banned"] \
            else '<span class="badge">Active</span>'
        parts.append(tpl("app_config.html", api_id=str(a["api_id"]), api_hash=esc(a["api_hash"]),
                         created=esc(datetime.fromtimestamp(a["created"]).strftime("%Y-%m-%d %H:%M")), status=status,
                         form_fields=app_fields(dict(a)), host=esc(str(si["host"])), port=str(si["port"]),
                         dc=str(si["dc"]), pubkey_block=key_block))
    if not mine:
        parts.append(tpl("apps_new.html", brand=esc(brand()), form_fields=app_fields()))
    return page(req, "API development tools", "\n".join(parts), user, "apps")


def render_delete(req, user) -> bytes:
    return page(req, "Delete account", tpl("delete.html", brand=esc(brand())), user, "delete")


# ------------------------------------------------------------------ requests

class Request:
    def __init__(self, method, path, query, headers, body, ip):
        self.method, self.path, self.query, self.headers, self.ip = method, path, query, headers, ip
        self.cookies = {}
        for part in headers.get("cookie", "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                self.cookies[k] = v
        self.form = {k: v[-1] for k, v in parse_qs(body.decode("utf8", "replace"), keep_blank_values=True).items()} \
            if body else {}
        self.csrf = self.cookies.get("pt_csrf", "")      # (the page carries the token in a <meta>, so the cookie can be HttpOnly)
        self.new_csrf = None
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", self.csrf):
            self.csrf = self.new_csrf = secrets.token_urlsafe(24)
        self.user = session_user(self.cookies.get("pt_session"))
        self.set_cookies: list[str] = []


class Response:
    def __init__(self, status=200, body: bytes | str = b"", ctype="text/html; charset=utf-8", headers=None):
        self.status = status
        self.body = body.encode("utf8") if isinstance(body, str) else body
        self.headers = {"Content-Type": ctype, **(headers or {})}


def json_resp(obj: dict, status=200) -> Response:
    return Response(status, json.dumps(obj), "application/json; charset=utf-8")


def redirect(to: str) -> Response:
    return Response(303, b"", headers={"Location": to})


def cookie(name, value, max_age=None, http_only=True) -> str:
    c = f"{name}={value}; Path=/; SameSite=Lax" + ("; HttpOnly" if http_only else "")
    if max_age is not None:
        c += f"; Max-Age={max_age}"
    if _flag("VELKRYN_PORTAL_SECURE"):
        c += "; Secure"
    return c


def csrf_ok(req: Request) -> bool:
    sent = req.headers.get("x-csrf-token") or req.form.get("csrf", "")
    if req.new_csrf is not None or not sent or not hmac.compare_digest(sent, req.csrf):
        return False
    origin = req.headers.get("origin") or ""
    if origin and origin != "null" and urlsplit(origin).netloc != req.headers.get("host", ""):
        return False
    return True


# ---- pages

async def h_home(req):
    return redirect("/apps" if req.user else "/auth")


async def h_auth(req):
    if req.user:
        return redirect("/apps")
    content = tpl("login.html", brand=esc(brand()))
    if req.query.get("deleted"):
        content = '<div class="msg ok show">Your account has been deleted.</div>' + content
    elif req.query.get("out"):
        content = '<div class="msg ok show">You have been signed out.</div>' + content
    return Response(200, page(req, "Sign in", content, None, narrow=True))


async def h_apps(req):
    return Response(200, render_apps(req, req.user)) if req.user else redirect("/auth")


async def h_delete(req):
    return Response(200, render_delete(req, req.user)) if req.user else redirect("/auth")


# ---- actions

async def a_send_password(req):
    phone = normalize_phone(req.form.get("phone", ""))
    if phone is None:
        return json_resp({"error": "Please enter a valid phone number in international format."}, 400)
    if not hit(f"sp:ip:{req.ip}", 30, 3600) or not hit(f"sp:ph:{phone}", 5, 600):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    user = find_user(phone)
    c = db.get_conn()                                   # a new request kills the older unused codes for this number
    c.execute("DELETE FROM portal_codes WHERE purpose='login' AND phone=?", (phone,)); c.commit()
    # the code is always sent first; an account with two-step verification is then asked for its cloud password as well
    # (see a_login), so the answer here is identical for every number
    rh, code = start_code("login", phone, user)
    if user is not None and code:
        if _flag("VELKRYN_PORTAL_LOG_CODES"):             # codes are secrets: never in the log unless explicitly enabled (dev)
            logger.success("Portal login code for +{p}: {c}", p=phone, c=code)
        await _send_text(user["id"], f"Web login code: {code}\n\nThis code lets someone sign in to your account on the "
                                     f"{brand()} website. Do not give it to anyone. If you did not request it, ignore this message.")
    return json_resp({"random_hash": rh, "mode": "code"})


async def a_login(req):
    phone = normalize_phone(req.form.get("phone", ""))
    if phone is None or not hit(f"lg:ip:{req.ip}", 60, 3600):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    if not hit(f"lg:ph:{phone}", 12, 3600):             # total guesses at one number's 6-digit code, whatever the IP / record
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    uid, e = check_code("login", req.form.get("random_hash", ""), req.form.get("password", ""), phone=phone)
    if e:
        return json_resp({"error": e[0], "restart": e[1]}, 400)
    user = db.get_user(uid)
    if user is None or user.get("deleted"):
        return json_resp({"error": "Invalid confirmation code.", "restart": True}, 400)
    pw = db.get_password_row(uid)
    if pw is not None:                  # code accepted, but the account has 2FA -> the cloud password is still needed
        return json_resp({"need_password": True, "random_hash": start_password_step(phone, uid), "hint": pw["hint"] or ""})
    return json_resp(open_session(req, uid, bool(req.form.get("remember"))))


async def a_check_password(req):
    phone = normalize_phone(req.form.get("phone", ""))
    if phone is None:
        return json_resp({"error": "Invalid password.", "restart": True}, 400)
    uid, e = await check_cloud_password(req.form.get("random_hash", ""), phone, req.form.get("password", ""), req.ip)
    if e:
        return json_resp({"error": e[0], "restart": e[1]}, 429 if e[0].startswith("Too many attempts. Please try again") else 400)
    user = db.get_user(uid)
    if user is None or user.get("deleted"):
        return json_resp({"error": "Invalid password.", "restart": True}, 400)
    return json_resp(open_session(req, uid, bool(req.form.get("remember"))))


async def a_logout(req):
    drop_session(req.cookies.get("pt_session"))
    req.set_cookies.append(cookie("pt_session", "", 0))
    if "application/json" in req.headers.get("accept", ""):
        return json_resp({"ok": True, "redirect": "/auth?out=1"})
    return redirect("/auth?out=1")


def validate_app(form) -> tuple[dict | None, str | None]:
    title = (form.get("title") or "").strip()
    short = (form.get("short_name") or "").strip()
    url = (form.get("url") or "").strip()
    platform = form.get("platform") or ""
    desc = (form.get("desc") or "").strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in title + short + url) or any(ord(ch) < 32 and ch not in "\n\r\t" for ch in desc):
        return None, "Text contains invalid characters."
    if not title or len(title) > 64:
        return None, "App title is required (up to 64 characters)."
    if not re.fullmatch(r"[A-Za-z0-9]{5,32}", short):
        return None, "Short name must be 5 to 32 letters or digits."
    if url and (len(url) > 256 or not re.match(r"https?://[^\s]+$", url)):
        return None, "URL must start with http:// or https://."
    if platform not in {k for k, _ in PLATFORMS}:
        return None, "Please choose a platform."
    if len(desc) > 512:
        return None, "Description is too long (512 characters at most)."
    return {"title": title, "short_name": short, "url": url, "platform": platform, "description": desc}, None


async def a_apps_create(req):
    if not hit(f"ac:u:{req.user['id']}", 20, 3600):
        return json_resp({"error": "Too many requests. Please try again later."}, 429)
    f, e = validate_app(req.form)
    if e:
        return json_resp({"error": e}, 400)
    if len(apps.list_apps(req.user["id"])) >= max_apps():
        return json_resp({"error": "You can't create more applications."}, 400)
    apps.create_app(req.user["id"], f["title"], f["short_name"], f["url"], f["platform"], f["description"])
    return json_resp({"ok": True, "reload": True})


async def a_apps_save(req):
    if not hit(f"as:u:{req.user['id']}", 60, 3600):
        return json_resp({"error": "Too many requests. Please try again later."}, 429)
    f, e = validate_app(req.form)
    if e:
        return json_resp({"error": e}, 400)
    try:
        api_id = int(req.form.get("api_id", ""))
    except ValueError:
        return json_resp({"error": "Unknown application."}, 400)
    a = apps.get_app(api_id)
    if a is None or a["owner_id"] != req.user["id"]:
        return json_resp({"error": "Unknown application."}, 404)
    if a["banned"]:
        return json_resp({"error": "This application is blocked and cannot be edited."}, 403)
    apps.update_app(api_id, title=f["title"], short_name=f["short_name"], url=f["url"], platform=f["platform"],
                    description=f["description"])
    return json_resp({"ok": True})


async def a_delete_send(req):
    uid = req.user["id"]
    if not hit(f"ds:u:{uid}", 3, 600):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    rh, code = start_code("delete", req.user["phone"], req.user, token=True)
    if _flag("VELKRYN_PORTAL_LOG_CODES"):
        logger.success("Portal account-deletion code for user {u}: {c}", u=uid, c=code)
    await _send_text(uid, f"Account deletion code: {code}\n\n(11 characters, letters are case-sensitive.) Someone asked to permanently delete your {brand()} account "
                          "on the website. If it was not you, do not give this code to anyone and change your password.")
    return json_resp({"random_hash": rh})


class _PortalClient:
    """Stands in for a connected client when the portal pushes updates (nothing to exclude)."""
    def __init__(self, server):
        self.server, self.session_id, self.auth_data, self.peerinfo = server, 0, None, ("0.0.0.0", 0)


async def a_delete_confirm(req):
    uid = req.user["id"]
    if not DELETE_CODE_RE.fullmatch((req.form.get("password") or "").strip()):
        return json_resp({"error": "Enter the 11-character code from the app."}, 400)
    uid_ok, e = check_code("delete", req.form.get("random_hash", ""), req.form.get("password", ""), user_id=uid)
    if e:
        return json_resp({"error": e[0], "restart": e[1]}, 400)
    import velkryn.methods.account.account_ext as acc
    reason = (req.form.get("reason") or "")[:256] or None
    acc.purge_account(uid, reason or "deleted on the web portal")
    for a in apps.list_apps(uid):
        apps.delete_app(a["api_id"])
    c = db.get_conn()
    c.execute("DELETE FROM portal_sessions WHERE user_id=?", (uid,)); c.commit()
    deleted = db.get_user(uid)
    push = _ctx.get("push_changed")
    if push is not None and deleted is not None:
        try:
            await push(_PortalClient(_ctx.get("server")), deleted, include_own=False)
        except Exception:
            logger.exception("portal: push after account deletion")
    for key in db.get_sessions_for_user(uid):
        db.delete_session(key)
    req.set_cookies.append(cookie("pt_session", "", 0))
    return json_resp({"ok": True, "redirect": "/auth?deleted=1"})



# ---- onramp (wallet top-up) payment page + provider webhook
def _onramp_session(sid: str):
    if not re.fullmatch(r"[0-9a-f]{32}", sid or ""):
        return None
    return db.get_conn().execute("SELECT * FROM onramp_sessions WHERE session_id=?", (sid,)).fetchone()


def _onramp_page(req, s, note: str = "") -> bytes:
    nano = int(s["nano"] or 0)
    state = "Paid" if s["status"] == 1 else ("Expired" if s["expires"] < int(time.time()) else "Waiting for payment")
    rows = (f"<p>Top up TON wallet <code>{esc(s['address'])}</code></p><p>Amount: <b>{nano / 1e9:.4f} TON</b>"
            + (f" ({esc(s['base_amount'])} {esc(s['base_currency'])})" if s["base_amount"] and s["base_currency"] else "")
            + f"</p><p>Status: <b>{state}</b></p>")
    form = ""
    if s["status"] == 0 and s["expires"] >= int(time.time()) and _flag("VELKRYN_ONRAMP_AUTOCONFIRM"):
        form = (f'<form method="post" action="/onramp/pay"><input type="hidden" name="csrf" value="{esc(req.csrf)}">'
                f'<input type="hidden" name="s" value="{esc(s["session_id"])}"><button type="submit">Confirm payment</button></form>')
    elif s["status"] == 0 and s["expires"] >= int(time.time()):
        form = "<p>The payment is confirmed by the payment provider; this page does not need to stay open.</p>"
    msg = f'<div class="msg ok show">{esc(note)}</div>' if note else ""
    return page(req, "Top up", msg + "<h2>Top up wallet</h2>" + rows + form, None, narrow=True)


async def h_onramp(req):
    s = _onramp_session(req.query.get("s", ""))
    if s is None:
        return Response(404, b"Not found", "text/plain")
    return Response(200, _onramp_page(req, s))


async def a_onramp_pay(req):
    s = _onramp_session(req.form.get("s", ""))
    if s is None:
        return Response(404, b"Not found", "text/plain")
    if not _flag("VELKRYN_ONRAMP_AUTOCONFIRM"):
        return Response(403, b"Forbidden", "text/plain")
    from velkryn import wallet_core
    r = wallet_core.credit_onramp(s["session_id"])
    note = {"ok": "Payment confirmed, the wallet is topped up.", "already": "Already paid.", "expired": "This session has expired.",
            "nowallet": "The wallet no longer matches this session."}.get(r, "Unknown session.")
    return Response(200, _onramp_page(req, _onramp_session(s["session_id"]), note))


async def a_onramp_webhook(req):
    """Payment provider callback: form fields session_id, status=paid, sig=HMAC-SHA256(VELKRYN_ONRAMP_SECRET, "session_id:status")."""
    secret = os.environ.get("VELKRYN_ONRAMP_SECRET", "")
    sid, st, sig = req.form.get("session_id", ""), req.form.get("status", ""), req.form.get("sig", "")
    if not secret or not hit(f"onramp_wh:{req.ip}", 60, 60):
        return json_resp({"error": "forbidden"}, 403)
    want = hmac.new(secret.encode(), f"{sid}:{st}".encode(), "sha256").hexdigest()
    if not hmac.compare_digest(want, sig):
        return json_resp({"error": "bad signature"}, 403)
    if st != "paid" or _onramp_session(sid) is None:
        return json_resp({"error": "unknown session or status"}, 400)
    from velkryn import wallet_core
    return json_resp({"result": wallet_core.credit_onramp(sid)})


# (method, path) -> (handler, needs_login)
ROUTES = {
    ("GET", "/"): (h_home, False), ("GET", "/auth"): (h_auth, False),
    ("GET", "/apps"): (h_apps, False), ("GET", "/delete"): (h_delete, False),
    ("POST", "/auth/send_password"): (a_send_password, False), ("POST", "/auth/login"): (a_login, False),
    ("POST", "/auth/check_password"): (a_check_password, False),
    ("POST", "/auth/logout"): (a_logout, False),
    ("POST", "/apps/create"): (a_apps_create, True), ("POST", "/apps/save"): (a_apps_save, True),
    ("GET", "/onramp"): (h_onramp, False), ("POST", "/onramp/pay"): (a_onramp_pay, False),
    ("POST", "/onramp/webhook"): (a_onramp_webhook, False),
    ("POST", "/delete/send_code"): (a_delete_send, True), ("POST", "/delete/confirm"): (a_delete_confirm, True),
}


async def dispatch(req: Request) -> Response:
    if req.method == "HEAD":
        req.method, req.is_head = "GET", True
    if req.method == "GET" and req.path.startswith("/static/"):
        name = req.path[len("/static/"):]
        if name in STATIC_FILES:
            return Response(200, (WEB / "static" / name).read_bytes(), STATIC_FILES[name],
                            {"Cache-Control": "public, max-age=3600"})
        return Response(404, b"Not found", "text/plain")
    if req.method == "GET" and req.path == "/favicon.ico":
        return redirect("/static/logo.png")
    route = ROUTES.get((req.method, req.path))
    if route is None:
        known = {p for _, p in ROUTES}
        return Response(405 if req.path in known else 404, b"Not found", "text/plain")
    fn, needs_login = route
    if req.method == "POST" and req.path != "/onramp/webhook" and not csrf_ok(req):
        return json_resp({"error": "Your session has expired. Please reload the page."}, 403)
    if needs_login and req.user is None:
        return json_resp({"error": "Please sign in first.", "redirect": "/auth"}, 401)
    return await fn(req)


REASONS = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           405: "Method Not Allowed", 408: "Request Timeout", 413: "Payload Too Large", 429: "Too Many Requests",
           431: "Request Header Fields Too Large", 500: "Internal Server Error"}
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self' https://cdnjs.cloudflare.com; connect-src 'self'; "
                               "frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=(), payment=()",
}


async def _read_request(reader, peer_ip: str, trust_proxy: bool):
    head = await reader.readuntil(b"\r\n\r\n")
    if len(head) > 16384:
        raise ValueError("header too large")
    lines = head.decode("latin-1").split("\r\n")
    method, target, version = lines[0].split(" ")
    if not version.startswith("HTTP/1."):
        raise ValueError("bad version")
    if len(lines) > 100:
        raise ValueError("too many headers")
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            k = k.strip().lower()
            if k in ("content-length", "host", "origin", "cookie") and k in headers:
                raise ValueError("duplicate " + k)        # ambiguous framing / CSRF-relevant headers are refused
            headers[k] = v.strip()
    if "transfer-encoding" in headers:
        raise ValueError("chunked bodies are not supported")
    n = int(headers.get("content-length", "0") or 0)
    if n < 0 or n > MAX_BODY:
        raise OverflowError
    body = await reader.readexactly(n) if n else b""
    sp = urlsplit(target)
    ip = peer_ip
    if trust_proxy and headers.get("x-forwarded-for"):
        ip = headers["x-forwarded-for"].split(",")[-1].strip() or peer_ip
    query = {k: v[-1] for k, v in parse_qs(sp.query).items()}
    return Request(method.upper(), sp.path, query, headers, body, ip)


async def _handle(reader, writer, sem, dispatcher=None):
    dispatcher = dispatcher or dispatch
    async with sem:
        status_resp = None
        try:
            peer = writer.get_extra_info("peername") or ("?", 0)
            try:
                req = await asyncio.wait_for(_read_request(reader, str(peer[0]), _flag("VELKRYN_PORTAL_TRUST_PROXY")), 15)
            except OverflowError:
                status_resp = Response(413, b"Too large", "text/plain")
                req = None
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, UnicodeError):
                status_resp = Response(400, b"Bad request", "text/plain")
                req = None
            if req is not None:
                try:
                    status_resp = await dispatcher(req)
                except Exception:
                    logger.exception("portal: {m} {p}", m=req.method, p=req.path)
                    status_resp = json_resp({"error": "Internal error."}, 500) if req.method == "POST" \
                        else Response(500, b"Internal error", "text/plain")
                if req.new_csrf is not None:
                    req.set_cookies.append(cookie("pt_csrf", req.new_csrf))
            r = status_resp
            lines = [f"HTTP/1.1 {r.status} {REASONS.get(r.status, 'OK')}"]
            if _flag("VELKRYN_PORTAL_SECURE"):
                hdrs0 = {"Strict-Transport-Security": "max-age=31536000"}
            else:
                hdrs0 = {}
            hdrs = {**SECURITY_HEADERS, **hdrs0, **r.headers, "Content-Length": str(len(r.body)), "Connection": "close"}
            if r.headers.get("Content-Type", "").startswith(("text/html", "application/json")):
                hdrs.setdefault("Cache-Control", "no-store")
            lines += [f"{k}: {v}" for k, v in hdrs.items()]
            if req is not None:
                lines += [f"Set-Cookie: {c}" for c in req.set_cookies]
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + (b"" if getattr(req, "is_head", False) else r.body))
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass


async def serve(host: str, port: int, dispatcher=None, label: str = None):
    init_tables()
    sem = asyncio.Semaphore(200)
    server = await asyncio.start_server(lambda r, w: _handle(r, w, sem, dispatcher), host, port, limit=32768)
    if label:
        logger.success("{l}: http://{h}:{p}/", l=label, h="localhost" if host in ("0.0.0.0", "::") else host, p=port)
        return server
    logger.success("Web portal: http://{h}:{p}/  ({b} Core)", h="localhost" if host in ("0.0.0.0", "::") else host,
                   p=port, b=brand())
    return server


def install(pilt, push_user_changed=None, public_ip: str = "127.0.0.1") -> None:
    """Start the portal inside the running server (call from __main__ before pilt.serve())."""
    port = int(os.environ.get("VELKRYN_PORTAL_PORT", "8081") or 0)
    if port <= 0:
        return
    import velkryn.methods.bots.system_accounts as sysacc

    async def send_text(user_id: int, text: str) -> None:
        await sysacc.send_text(user_id, sysacc.TELEGRAM_ID, text)

    _ctx.update(send_text=send_text, push_changed=push_user_changed, host=public_ip,
                port=getattr(pilt, "port", None) or getattr(pilt, "PORT", 4430), dc=2, server=pilt)

    async def _start():
        try:
            await serve(os.environ.get("VELKRYN_PORTAL_HOST", "0.0.0.0"), port)
        except Exception:
            logger.exception("Web portal failed to start (port {p})", p=port)
    asyncio.get_running_loop().create_task(_start())


if __name__ == "__main__":          # stand-alone for development: codes are only written to the log
    async def _main():
        db.init_db()
        srv = await serve(os.environ.get("VELKRYN_PORTAL_HOST", "127.0.0.1"), int(os.environ.get("VELKRYN_PORTAL_PORT", "8081")))
        async with srv:
            await srv.serve_forever()
    asyncio.run(_main())
