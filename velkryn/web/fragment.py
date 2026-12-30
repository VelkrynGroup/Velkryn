"""Fragment - the server's own marketplace website (a black/green clone of fragment.com that works with accounts and Stars).

Everything is paid in Stars from the account balance (the same balance the apps show in Settings -> My Stars); there is no TON,
no wallet connection.  Sign in is the same as on the portal: the code arrives in the app (chat with the system account), plus
the cloud password when the account has two-step verification.

What is sold:
  * usernames        collectible @usernames: fixed price in Stars; bought -> assigned to your account or to a channel / group you own
  * anonymous numbers +888 xxxx xxxx numbers: bought -> you can sign up / sign in to the app with the number; the login code
                      is shown on the site (Account -> My numbers) instead of being sent by SMS
  * gifts            the Stars gift catalogue (gifts for yourself or a friend) and Telegram Premium for a friend
  * ads              sponsored messages in channels (all channels or one) and "promoted in search" for your channel / bot / profile

Settings (environment):
  VELKRYN_FRAGMENT_PORT=8082              port of the site; 0 turns it off
  VELKRYN_FRAGMENT_HOST=0.0.0.0           address to listen on
  VELKRYN_FRAGMENT_BRAND=Fragment         name shown on the site
  VELKRYN_FRAGMENT_AD_MSG_ALL=1500        Stars per day for a sponsored message shown in every channel
  VELKRYN_FRAGMENT_AD_MSG_CHANNEL=400     Stars per day for a sponsored message in one channel
  VELKRYN_FRAGMENT_AD_PEER=300            Stars per day for a promotion in the global search
  VELKRYN_FRAGMENT_ADS_MODERATION=0       1 = new ads wait for  tools/fragment_admin.py ads-approve <id>
The portal's other settings (VELKRYN_PORTAL_SECURE, VELKRYN_PORTAL_TRUST_PROXY, ...) apply here too.  Run it behind a reverse
proxy with TLS in production.  Items are managed with  tools/fragment_admin.py .
"""
from __future__ import annotations

import asyncio
import html
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from loguru import logger

import velkryn.db as db
import velkryn.methods.payments.gifts as gifts
import velkryn.methods.payments.payments as pay
import velkryn.methods.premium.premium as premium
from velkryn.tl import TL
from velkryn.web import portal
from velkryn.web.portal import Response, hit, json_resp, redirect

WEB = Path(__file__).resolve().parent
STATIC = WEB / "fragment_static"
STATIC_FILES = {"fragment.css": "text/css; charset=utf-8", "fragment.js": "application/javascript; charset=utf-8",
                "logo.svg": "image/svg+xml", "favicon.svg": "image/svg+xml"}
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
CODE_TTL = 600                       # how long the login code of an anonymous number stays visible
AD_DAYS = (1, 3, 7, 14, 30)
PAGE = 48
esc = html.escape

_ctx: dict = {"server": None}


# ------------------------------------------------------------------ settings

def brand() -> str:
    return os.environ.get("VELKRYN_FRAGMENT_BRAND", "Fragment").strip() or "Fragment"


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def ad_price(kind: str, all_channels: bool = False) -> int:
    if kind == "peer":
        return _int_env("VELKRYN_FRAGMENT_AD_PEER", 300)
    return _int_env("VELKRYN_FRAGMENT_AD_MSG_ALL", 1500) if all_channels else _int_env("VELKRYN_FRAGMENT_AD_MSG_CHANNEL", 400)


def moderation() -> bool:
    return os.environ.get("VELKRYN_FRAGMENT_ADS_MODERATION", "").strip().lower() in ("1", "true", "yes", "on")


# ------------------------------------------------------------------ storage

def init_tables() -> None:
    c = db.get_conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS fr_usernames (
            username TEXT PRIMARY KEY COLLATE NOCASE, price INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'sale',
            owner_id INTEGER, target_type TEXT, target_id INTEGER, listed INTEGER NOT NULL, sold_at INTEGER);
        CREATE INDEX IF NOT EXISTS fr_usernames_owner ON fr_usernames (owner_id);
        CREATE TABLE IF NOT EXISTS fr_numbers (
            number TEXT PRIMARY KEY, price INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'sale',
            owner_id INTEGER, listed INTEGER NOT NULL, sold_at INTEGER);
        CREATE INDEX IF NOT EXISTS fr_numbers_owner ON fr_numbers (owner_id);
        CREATE TABLE IF NOT EXISTS fr_codes (number TEXT PRIMARY KEY, code TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS fr_ads (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, kind TEXT NOT NULL, sponsored_id INTEGER NOT NULL,
            title TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', audience TEXT NOT NULL DEFAULT '',
            stars INTEGER NOT NULL, days INTEGER NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active');
        CREATE INDEX IF NOT EXISTS fr_ads_user ON fr_ads (user_id, id);
        """
    )
    c.executescript("""
        CREATE TABLE IF NOT EXISTS fr_listings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, item TEXT NOT NULL, seller_id INTEGER NOT NULL,
            mode TEXT NOT NULL, price INTEGER NOT NULL, ends INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',
            bid INTEGER, bidder_id INTEGER, bids INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, sold_at INTEGER);
        CREATE UNIQUE INDEX IF NOT EXISTS fr_listings_active ON fr_listings (kind, item) WHERE status='active';
        CREATE INDEX IF NOT EXISTS fr_listings_status ON fr_listings (status, ends);
    """)
    if "assigned_user_id" not in {r[1] for r in c.execute("PRAGMA table_info(fr_numbers)").fetchall()}:
        c.execute("ALTER TABLE fr_numbers ADD COLUMN assigned_user_id INTEGER")
    c.commit()
    import velkryn.methods.db.sponsored_db as sdb
    sdb.init_tables()


def reserved_owner(username: str):
    """Used by db.username_taken: None = not a Fragment username, 0 = for sale, else the owner's user id."""
    try:
        r = db.get_conn().execute("SELECT status, owner_id FROM fr_usernames WHERE username=?", (username,)).fetchone()
    except sqlite3.Error:
        return None
    if r is None:
        return None
    return (r["owner_id"] or 0) if r["status"] == "sold" else 0


def anon_state(digits: str):
    """Anonymous-number gate for auth.sendCode: None = an ordinary number, True = sold (the code goes to the site),
    False = listed but not sold yet (nobody can use it)."""
    if len(digits) != 11 or not digits.startswith("888"):
        return None
    try:
        r = db.get_conn().execute("SELECT status FROM fr_numbers WHERE number=?", (digits,)).fetchone()
    except sqlite3.Error:
        return None
    return None if r is None else False             # marketplace numbers are display-only: nobody can log in with them


def mark_collectible(kind: str, value: str, stars: int, url: str) -> None:
    """Record the purchase in `collectibles` (fragment.getCollectibleInfo): the client then shows it as collectible."""
    try:
        c = db.get_conn()
        c.execute("CREATE TABLE IF NOT EXISTS collectibles (kind TEXT NOT NULL, value TEXT NOT NULL COLLATE NOCASE, "
                  "purchase_date INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'USD', amount INTEGER NOT NULL DEFAULT 0, "
                  "crypto_currency TEXT NOT NULL DEFAULT 'TON', crypto_amount INTEGER NOT NULL DEFAULT 0, url TEXT NOT NULL DEFAULT '', "
                  "PRIMARY KEY (kind, value))")
        c.execute("INSERT OR REPLACE INTO collectibles (kind, value, purchase_date, currency, amount, crypto_currency, crypto_amount, url) "
                  "VALUES (?,?,?,?,?,?,?,?)", (kind, value, int(time.time()), "XTR", int(stars), "XTR", int(stars), url))
        c.commit()
    except Exception:
        logger.exception("fragment: mark collectible {k} {v}", k=kind, v=value)


def _fragment_base() -> str:
    return os.getenv("VELKRYN_FRAGMENT_URL", "http://127.0.0.1:" + os.getenv("VELKRYN_FRAGMENT_PORT", "8082")).rstrip("/")


def anon_owner(digits: str):
    r = db.get_conn().execute("SELECT owner_id FROM fr_numbers WHERE number=? AND status='sold'", (digits,)).fetchone()
    return r["owner_id"] if r else None


def store_code(digits: str, code: str) -> None:
    c = db.get_conn()
    c.execute("INSERT OR REPLACE INTO fr_codes (number, code, ts) VALUES (?,?,?)", (digits, code, int(time.time())))
    c.commit()


# ------------------------------------------------------------------ small helpers

def stars_s(n: int) -> str:
    return f"{int(n):,}".replace(",", "\u202f")


STAR = '<span class="star">\u2605</span>'


def price_html(n: int) -> str:
    return f'<span class="price">{stars_s(n)}{STAR}</span>'


def fmt_number(d: str) -> str:
    return f"+{d[:3]} {d[3:7]} {d[7:]}"


def fmt_date(ts) -> str:
    return datetime.fromtimestamp(int(ts)).strftime("%d %b %Y, %H:%M") if ts else ""


def now() -> int:
    return int(time.time())


def clean(s: str, limit: int) -> str:
    s = (s or "").strip()
    s = "".join(ch for ch in s if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    return s[:limit]


def user_label(u: dict | None) -> str:
    if not u:
        return "Unknown"
    return ("@" + u["username"]) if u.get("username") else (u.get("first_name") or f"User {u['id']}")


ERRORS = {
    "BALANCE_TOO_LOW": "Not enough Stars on your balance.",
    "STARGIFT_INVALID": "This gift is not available.",
    "STARGIFT_USAGE_LIMITED": "This gift is sold out.",
    "PREMIUM_ACCOUNT_REQUIRED": "This gift can only be bought by Premium accounts.",
    "PEER_ID_INVALID": "This recipient cannot receive gifts.",
    "USER_IS_BLOCKED": "This user has blocked you.",
    "MESSAGE_TOO_LONG": "The message is too long.",
    "STARGIFT_UPGRADE_UNAVAILABLE": "This gift cannot be upgraded.",
    "MONTHS_INVALID": "Unknown Premium plan.",
    "USER_ID_INVALID": "This recipient cannot receive Premium.",
}


def gift_error(e: Exception) -> str:
    code = str(e)
    return ERRORS.get(code, f"Could not complete the purchase ({code}).")


def left_text(g, sold: bool) -> str:
    if sold:
        return "Sold out"
    return f"{g['remains']:,} of {g['total']:,} left".replace(",", "\u202f")


def balance(uid: int) -> int:
    return pay.balance_of(uid)


# ------------------------------------------------------------------ pages: layout

NAV = (("usernames", "/usernames", "Usernames"), ("numbers", "/numbers", "Numbers"), ("gifts", "/gifts", "Gifts"),
       ("premium", "/premium", "Premium"), ("ads", "/ads", "Ads"))


def tpl(name: str, **vals) -> str:
    out = (WEB / "fragment_templates" / name).read_text(encoding="utf8")
    return re.sub(r"\{\{(\w+)\}\}", lambda m: vals.get(m.group(1), m.group(0)), out)


def layout(req, title: str, body: str, active: str = "", desc: str = "") -> bytes:
    user = req.user
    links = "".join(f'<a class="tab{" on" if k == active else ""}" href="{p}">{lbl}</a>' for k, p, lbl in NAV)
    if user is not None:
        side = (f'<a class="bal" href="/account" title="Your balance">{price_html(balance(user["id"]))}</a>'
                f'<a class="btn sm ghost" href="/account">{esc(user_label(user))}</a>')
    else:
        side = '<a class="btn sm login" href="/auth?next=' + quote(req.path + (("?" + req.raw_query) if getattr(req, "raw_query", "") else "")) + '">Login</a>'
    return tpl("base.html", title=esc(title), brand=esc(brand()), csrf=esc(req.csrf), nav=links, side=side,
               body=body, desc=esc(desc or f"{brand()} - usernames, numbers, gifts and ads, paid in Stars.")).encode("utf8")


def flash(kind: str, text: str) -> str:
    return f'<div class="msg {kind} show">{text}</div>'


def empty(text: str) -> str:
    return f'<div class="empty">{esc(text)}</div>'


def login_hint(req, what: str) -> str:
    return (f'<div class="note">Log in to {esc(what)}. <a class="btn sm login" href="/auth?next={quote(req.path)}">Log in</a></div>')


# ------------------------------------------------------------------ gifts art

def _shade(col: str, k: float) -> str:
    c = col.lstrip("#")
    rgb = [int(c[i:i + 2], 16) for i in (0, 2, 4)]
    return "#" + "".join(f"{max(0, min(255, int(v * k))):02x}" for v in rgb)


def gift_art(g, size: int = 96) -> str:
    """The REAL gift: the .tgs (Lottie) sticker is rendered in the browser (lottie-web); thumbnail / generated art are only
    the placeholder shown until the animation is ready. (No inline style= : the CSP forbids it - size is set by fragment.js.)"""
    ph = gift_svg(g, size)
    try:
        sid = g["sticker_id"]
        info = db.get_media_file(sid) if sid else None
        if info:
            if info.get("has_thumb"):
                ph = f'<img src="/gift_art/{int(g["id"])}" width="{size}" height="{size}" alt="" loading="lazy">'
            if (info.get("mime_type") or "") == "application/x-tgsticker":
                return f'<div class="gart" data-size="{size}" data-tgs="/gift_tgs/{int(g["id"])}">{ph}</div>'
            return f'<div class="gart" data-size="{size}">{ph}</div>'
    except Exception:
        pass
    return ph


def gift_svg(g, size: int = 96) -> str:
    col = g["color"] if re.fullmatch(r"#[0-9a-fA-F]{6}", g["color"] or "") else "#FFC83D"
    try:
        pts = gifts._points(g["shape"] or "star5", 44)
    except Exception:
        pts = gifts._points("star5", 44)
    poly = " ".join(f"{50 + x:.1f},{50 + y:.1f}" for x, y in pts)
    gid = f"gg{g['id']}"
    return (f'<svg class="gart" viewBox="0 0 100 100" width="{size}" height="{size}" aria-hidden="true"><defs>'
            f'<linearGradient id="{gid}" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{col}"/>'
            f'<stop offset="1" stop-color="{_shade(col, 0.55)}"/></linearGradient></defs>'
            f'<polygon points="{poly}" fill="url(#{gid})"/>'
            f'<text x="50" y="61" text-anchor="middle" font-size="30">{esc(g["emoji"] or "")}</text></svg>')


# ------------------------------------------------------------------ targets (where a username can be assigned)

def targets_for(user: dict) -> list[dict]:
    out = [{"value": "user", "label": "My account", "cur": user.get("username") or ""}]
    rows = db.get_conn().execute(
        "SELECT id, title, username, kind FROM chats WHERE creator_id=? AND kind IN ('broadcast','megagroup') ORDER BY id",
        (user["id"],)).fetchall()
    for r in rows:
        out.append({"value": f"chat:{r['id']}", "label": f"{r['title']} ({'channel' if r['kind'] == 'broadcast' else 'group'})",
                    "cur": r["username"] or ""})
    return out


def parse_target(user: dict, raw: str):
    """-> (type, id, current username) or None when the target is not the user's."""
    raw = (raw or "").strip()
    if raw == "user":
        return "user", user["id"], user.get("username") or ""
    m = re.fullmatch(r"chat:(\d{1,18})", raw)
    if m:
        chat = db.get_chat(int(m.group(1)))
        if chat and chat["creator_id"] == user["id"] and chat.get("kind") in ("broadcast", "megagroup"):
            return "chat", chat["id"], chat.get("username") or ""
    return None


def target_options(user: dict, selected: str = "user") -> str:
    parts = []
    for t in targets_for(user):
        cur = f' <small>(now @{esc(t["cur"])})</small>' if t["cur"] else ""
        chk = " checked" if t["value"] == selected else ""
        parts.append(f'<label class="opt"><input type="radio" name="target" value="{esc(t["value"])}"{chk}> {esc(t["label"])}{cur}</label>')
    return "".join(parts)


async def push_user(uid: int) -> None:
    """Tell the user's sessions that the profile changed (username)."""
    try:
        import velkryn.methods.bots.system_accounts as sysacc
        H, P = sysacc._H, sysacc._PILT
        user = db.get_user(uid)
        if H is None or P is None or user is None:
            return
        users = H.users_tl_for_ids([uid], user)
        await P.push_to_users({uid}, TL.from_dict({"_": "updates", "updates": [TL.from_dict({"_": "updateUser", "user_id": uid})],
                                                   "users": users, "chats": [], "date": now(), "seq": 0}),
                              exclude_client=None, exclude_same_session=False)
    except Exception:
        logger.exception("fragment: push user")


async def push_service(sender_id: int, to_id: int, action_type: str, data: dict):
    """A service message (gift / premium) in the chat of the two users, delivered to both of them. -> message row."""
    import velkryn.methods.messages.messages_ext as mx
    import velkryn.methods.bots.system_accounts as sysacc
    row = mx._add_service(sender_id, to_id, None, action_type, data)
    H, P = sysacc._H, sysacc._PILT
    if H is None or P is None:
        return row
    for uid in {sender_id, to_id}:
        user = db.get_user(uid)
        if user is None:
            continue
        try:
            pts = db.alloc_user_pts(uid, 1, message_id=row["id"])
            ups = [TL.from_dict({"_": "updateNewMessage", "message": H.row_to_tl_message(row, uid), "pts": pts, "pts_count": 1})]
            env = TL.from_dict(H.build_updates(ups, H.users_tl_for_ids({sender_id, to_id}, user), [], now()))
            await P.push_to_users({uid}, env)
        except Exception:
            logger.exception("fragment: push message to {u}", u=uid)
    return row


# ------------------------------------------------------------------ page: home

def _eprice(r):
    return r["eprice"] if "eprice" in r.keys() else r["price"]


def _listing_sub(r) -> str:
    keys = r.keys()
    if "lid" in keys and r["lid"]:
        if r["lmode"] == "auction":
            return f'Auction \u00b7 {left_s(r["lends"])} left' + (f' \u00b7 {r["lbids"]} bids' if r["lbids"] else "")
        return "For sale by owner"
    return ""


def _username_rows(rows, show_status=True) -> str:
    if not rows:
        return empty("Nothing here yet.")
    out = ['<div class="tbl"><div class="th"><span>Username</span><span>Price</span></div>']
    for r in rows:
        lsub = _listing_sub(r)
        sale = r["status"] == "sale" or bool(lsub)
        right = price_html(_eprice(r)) if sale else '<span class="price muted">' + esc(fmt_date(r["sold_at"])) + "</span>"
        sub = lsub or ("On sale" if sale else "Sold")
        u = esc(r["username"])
        out.append(f'<a class="tr" href="/username/{u}"><span class="u"><b>@{u}</b><small>{u}.t.me</small></span>'
                   f'<span class="b">{right}<small>{sub}</small></span><i class="chev"></i></a>')
    out.append("</div>")
    return "".join(out)


def _number_rows(rows) -> str:
    if not rows:
        return empty("Nothing here yet.")
    out = ['<div class="list">']
    for r in rows:
        lsub = _listing_sub(r)
        sale = r["status"] == "sale" or bool(lsub)
        badge = f'<span class="badge ok">{esc(lsub or "On sale")}</span>' if sale else '<span class="badge">Sold</span>'
        right = price_html(_eprice(r)) if sale else '<span class="muted">' + esc(fmt_date(r["sold_at"])) + "</span>"
        out.append(f'<a class="row" href="/number/{esc(r["number"])}"><span class="nm mono">{esc(fmt_number(r["number"]))}</span>'
                   f'{badge}<span class="rt">{right}</span></a>')
    out.append("</div>")
    return "".join(out)


async def h_home(req):
    c = db.get_conn()
    us = c.execute("SELECT * FROM fr_usernames WHERE status='sale' ORDER BY listed DESC, username LIMIT 6").fetchall()
    ns = c.execute("SELECT * FROM fr_numbers WHERE status='sale' ORDER BY listed DESC, number LIMIT 6").fetchall()
    gs = _catalogue()[:6]
    cards = "".join(f'<a class="gcard" href="/gift/{g["id"]}">{gift_svg(g, 84)}<b>{esc(g["title"])}</b>{price_html(g["stars"])}</a>' for g in gs)
    body = tpl("home.html", brand=esc(brand()), usernames=_username_rows(us, False), numbers=_number_rows(ns),
               gifts=cards or empty("The catalogue is empty."),
               n_users=str(c.execute("SELECT COUNT(*) FROM fr_usernames WHERE status='sale'").fetchone()[0]),
               n_nums=str(c.execute("SELECT COUNT(*) FROM fr_numbers WHERE status='sale'").fetchone()[0]))
    return Response(200, layout(req, brand(), body, "home"))


# ------------------------------------------------------------------ page: auth / logout

async def h_auth(req):
    if req.user:
        return redirect(safe_next(req.query.get("next")))
    body = tpl("login.html", brand=esc(brand()))
    return Response(200, layout(req, "Log in", body, ""))


def safe_next(n: str | None) -> str:
    n = n or "/"
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n and "\n" not in n else "/"


async def a_logout(req):
    portal.drop_session(req.cookies.get("pt_session"))
    req.set_cookies.append(portal.cookie("pt_session", "", 0))
    return json_resp({"ok": True, "redirect": "/"})


# ------------------------------------------------------------------ usernames

def _like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def h_usernames(req):
    q = re.sub(r"[^A-Za-z0-9_]", "", req.query.get("q", ""))[:32]
    flt = req.query.get("filter", "sale")
    flt = flt if flt in ("sale", "sold", "all") else "sale"
    sort = req.query.get("sort", "new")
    order = {"price_asc": "eprice ASC, username", "price_desc": "eprice DESC, username", "az": "username",
             "new": "elisted DESC, username"}.get(sort, "elisted DESC, username")
    try:
        page = max(0, int(req.query.get("page", "0")))
    except ValueError:
        page = 0
    base = ("SELECT u.*, l.id AS lid, l.mode AS lmode, l.ends AS lends, l.bids AS lbids, COALESCE(l.bid, l.price, u.price) AS eprice, "
            "COALESCE(l.created, u.listed) AS elisted FROM fr_usernames u "
            "LEFT JOIN fr_listings l ON l.kind='username' AND l.item=u.username AND l.status='active'")
    where, args = [], []
    if flt == "sale":
        where.append("(u.status='sale' OR l.id IS NOT NULL)")
    elif flt == "sold":
        where.append("u.status='sold' AND l.id IS NULL")
    if q:
        where.append("u.username LIKE ? ESCAPE '\\'"); args.append("%" + _like(q) + "%")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    c = db.get_conn()
    total = c.execute(f"SELECT COUNT(*) FROM ({base} {w})", args).fetchone()[0]
    rows = c.execute(f"{base} {w} ORDER BY {order} LIMIT ? OFFSET ?", args + [PAGE, page * PAGE]).fetchall()
    body = tpl("usernames.html", q=esc(q), rows=_username_rows(rows), total=str(total),
               f_sale=" selected" if flt == "sale" else "", f_sold=" selected" if flt == "sold" else "", f_all=" selected" if flt == "all" else "",
               s_new=" selected" if sort == "new" else "", s_pa=" selected" if sort == "price_asc" else "",
               s_pd=" selected" if sort == "price_desc" else "", s_az=" selected" if sort == "az" else "",
               pager=_pager("/usernames", {"q": q, "filter": flt, "sort": sort}, page, total))
    return Response(200, layout(req, "Usernames", body, "usernames"))


def _pager(path: str, params: dict, page: int, total: int) -> str:
    return _pager_n(path, params, page, total, PAGE)


def _pager_n(path: str, params: dict, page: int, total: int, PAGE: int) -> str:
    """Numbered pagination menu: first / prev / 1 ... n-1 [n] n+1 ... last / next."""
    pages = (total - 1) // PAGE + 1 if total > 0 else 1
    if pages <= 1:
        return ""
    def href(p):
        qs = "&".join(f"{k}={quote(str(v))}" for k, v in {**params, "page": p}.items() if v != "")
        return f"{path}?{qs}"
    def link(p, text, cls=""):
        return f'<a class="pg {cls}" href="{href(p)}">{text}</a>'
    nums = sorted({0, pages - 1, *range(max(0, page - 2), min(pages, page + 3))})
    out = ['<nav class="pager" aria-label="Pages">']
    out.append(link(page - 1, "\u2039", "arr") if page > 0 else '<span class="pg arr off">\u2039</span>')
    prev = None
    for n in nums:
        if prev is not None and n - prev > 1:
            out.append('<span class="pg gap">\u2026</span>')
        out.append(f'<span class="pg cur">{n + 1}</span>' if n == page else link(n, str(n + 1)))
        prev = n
    out.append(link(page + 1, "\u203a", "arr") if page + 1 < pages else '<span class="pg arr off">\u203a</span>')
    out.append(f'</nav><p class="muted small pg-info">Page {page + 1} of {pages} \u00b7 {total} total</p>')
    return "".join(out)


async def h_username(req, name: str):
    if not USERNAME_RE.match(name):
        return Response(404, layout(req, "Not found", empty("There is no such username."), "usernames"))
    r = db.get_conn().execute("SELECT * FROM fr_usernames WHERE username=?", (name,)).fetchone()
    if r is None:
        taken = db.get_user_by_username(name) is not None or db.get_chat_by_username(name) is not None
        msg = "This username is taken by a regular account." if taken else "This username is not listed on the marketplace."
        return Response(404, layout(req, "@" + name, f'<h1 class="title">@{esc(name)}</h1>{empty(msg)}', "usernames"))
    user = req.user
    head = f'<div class="hero-card"><div class="big">@{esc(r["username"])}</div>'
    if r["status"] == "sale":
        head += f'<div class="sub"><span class="badge ok">On sale</span></div><div class="bigprice">{price_html(r["price"])}</div>'
    else:
        head += f'<div class="sub"><span class="badge">Sold</span> <span class="muted">{esc(fmt_date(r["sold_at"]))}</span></div>'
    head += f'<a class="tglink" href="https://t.me/{esc(r["username"])}">t.me/{esc(r["username"])}</a></div>'
    panel = ""
    if r["status"] == "sale":
        if user is None:
            panel = login_hint(req, "buy this username")
        else:
            bal = balance(user["id"])
            low = bal < r["price"]
            panel = tpl("buy_username.html", username=esc(r["username"]), price=str(r["price"]), price_html=price_html(r["price"]),
                        options=target_options(user), balance=price_html(bal),
                        warn='<div class="msg err show">Your balance is too low. Top up Stars in the app (Settings \u2192 My Stars).</div>' if low else "",
                        disabled=" disabled" if low else "")
    elif user is not None and r["owner_id"] == user["id"]:
        cur = ""
        if r["target_type"] == "user":
            cur = "assigned to your account"
        elif r["target_type"] == "chat":
            ch = db.get_chat(r["target_id"] or 0)
            cur = f'assigned to {esc(ch["title"]) if ch else "a chat"}'
        else:
            cur = "not assigned yet"
        panel = tpl("manage_username.html", username=esc(r["username"]), state=cur,
                    options=target_options(user, "user"))
    if r["status"] == "sold":
        await settle_item("username", r["username"])
        panel = (await market_panel(req, "username", r["username"], r["owner_id"])) + panel
    return Response(200, layout(req, "@" + r["username"], head + panel, "usernames"))


def _release_target(ttype, tid, name):
    """Remove ``name`` from the account / chat it is assigned to."""
    if ttype == "user":
        if db.get_user(tid or 0):
            db.remove_user_username(tid, name)
    elif ttype == "chat":
        ch = db.get_chat(tid or 0)
        if ch and (ch.get("username") or "").lower() == name.lower():
            db.set_chat_username(ch["id"], None)


def assign_username(item, user: dict, target) -> None:
    """Put the owned username on target = (type, id, current). The username that was there is released (a Fragment
    username of the same owner becomes unassigned); the item's old place is cleared."""
    c = db.get_conn()
    name, (ttype, tid, cur) = item["username"], target
    if item["target_type"] == ttype and item["target_id"] == tid and (
            (ttype == "user" and any(r["username"].lower() == name.lower() for r in db.user_usernames(tid)))
            or (ttype != "user" and cur.lower() == name.lower())):
        return
    _release_target(item["target_type"], item["target_id"], name)
    if ttype == "user":
        db.add_collectible_username(tid, name)      # an ADDITIONAL username: the editable one and other collectibles stay
    else:
        old = c.execute("SELECT username FROM fr_usernames WHERE target_type=? AND target_id=? AND username<>?",
                        (ttype, tid, name)).fetchall()
        db.set_chat_username(tid, name)
        for o in old:
            c.execute("UPDATE fr_usernames SET target_type=NULL, target_id=NULL WHERE username=?", (o["username"],))
    c.execute("UPDATE fr_usernames SET target_type=?, target_id=? WHERE username=?", (ttype, tid, name))
    c.commit()


async def a_username_buy(req):
    user = req.user
    name = (req.form.get("username") or "").strip()
    target = parse_target(user, req.form.get("target", ""))
    if not USERNAME_RE.match(name) or target is None:
        return json_resp({"error": "Choose where the username should go."}, 400)
    if not hit(f"fr:buy:{user['id']}", 20, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    c = db.get_conn()
    r = c.execute("SELECT * FROM fr_usernames WHERE username=?", (name,)).fetchone()
    if r is None or r["status"] != "sale":
        return json_resp({"error": "This username has already been sold."}, 409)
    taken = db.get_user_by_username(name) or db.get_chat_by_username(name)
    if taken is not None:
        c.execute("UPDATE fr_usernames SET status='taken' WHERE username=? AND status='sale'", (name,)); c.commit()
        return json_resp({"error": "This username is no longer available."}, 409)
    if balance(user["id"]) < r["price"]:
        return json_resp({"error": ERRORS["BALANCE_TOO_LOW"]}, 402)
    cur = c.execute("UPDATE fr_usernames SET status='sold', owner_id=?, sold_at=? WHERE username=? AND status='sale'",
                    (user["id"], now(), name))
    if cur.rowcount != 1:
        c.rollback()
        return json_resp({"error": "This username has already been sold."}, 409)
    c.commit()
    pay._add(user["id"], -r["price"], "fragment_username", 0, f"@{r['username']}", "Collectible username",
             meta=json.dumps({"fragment": "username", "name": r["username"]}))
    item = c.execute("SELECT * FROM fr_usernames WHERE username=?", (name,)).fetchone()
    mark_collectible("username", r["username"], r["price"], f"{_fragment_base()}/username/{r['username']}")
    try:
        assign_username(item, user, target)
    except Exception:
        logger.exception("fragment: assign {n}", n=name)
        return json_resp({"ok": True, "redirect": f"/username/{r['username']}", "note": "bought, assign it from the page"})
    if target[0] == "user":
        await push_user(user["id"])
    return json_resp({"ok": True, "redirect": f"/username/{r['username']}"})


async def a_username_assign(req):
    user = req.user
    name = (req.form.get("username") or "").strip()
    c = db.get_conn()
    item = c.execute("SELECT * FROM fr_usernames WHERE username=? AND status='sold' AND owner_id=?", (name, user["id"])).fetchone() \
        if USERNAME_RE.match(name) else None
    if item is None:
        return json_resp({"error": "This username is not yours."}, 403)
    if req.form.get("action") == "unassign":
        _release_target(item["target_type"], item["target_id"], item["username"])
        c.execute("UPDATE fr_usernames SET target_type=NULL, target_id=NULL WHERE username=?", (name,)); c.commit()
        if item["target_type"] == "user":
            await push_user(item["target_id"])
        return json_resp({"ok": True, "reload": True})
    target = parse_target(user, req.form.get("target", ""))
    if target is None:
        return json_resp({"error": "Choose where the username should go."}, 400)
    assign_username(item, user, target)
    for t in {item["target_type"], target[0]}:
        if t == "user":
            await push_user(user["id"])
    return json_resp({"ok": True, "reload": True})


# ------------------------------------------------------------------ numbers

async def h_numbers(req):
    q = re.sub(r"\D", "", req.query.get("q", ""))[:11]
    flt = req.query.get("filter", "sale")
    flt = flt if flt in ("sale", "sold", "all") else "sale"
    sort = req.query.get("sort", "new")
    order = {"price_asc": "eprice ASC, number", "price_desc": "eprice DESC, number", "az": "number"}.get(sort, "elisted DESC, number")
    try:
        page = max(0, int(req.query.get("page", "0")))
    except ValueError:
        page = 0
    base = ("SELECT n.*, l.id AS lid, l.mode AS lmode, l.ends AS lends, l.bids AS lbids, COALESCE(l.bid, l.price, n.price) AS eprice, "
            "COALESCE(l.created, n.listed) AS elisted FROM fr_numbers n "
            "LEFT JOIN fr_listings l ON l.kind='number' AND l.item=n.number AND l.status='active'")
    where, args = [], []
    if flt == "sale":
        where.append("(n.status='sale' OR l.id IS NOT NULL)")
    elif flt == "sold":
        where.append("n.status='sold' AND l.id IS NULL")
    if q:
        where.append("n.number LIKE ?"); args.append("%" + q + "%")
    w = ("WHERE " + " AND ".join(where)) if where else ""
    c = db.get_conn()
    total = c.execute(f"SELECT COUNT(*) FROM ({base} {w})", args).fetchone()[0]
    rows = c.execute(f"{base} {w} ORDER BY {order} LIMIT ? OFFSET ?", args + [PAGE, page * PAGE]).fetchall()
    body = tpl("numbers.html", q=esc(q), rows=_number_rows(rows), total=str(total),
               f_sale=" selected" if flt == "sale" else "", f_sold=" selected" if flt == "sold" else "", f_all=" selected" if flt == "all" else "",
               s_new=" selected" if sort == "new" else "", s_pa=" selected" if sort == "price_asc" else "",
               s_pd=" selected" if sort == "price_desc" else "", s_az=" selected" if sort == "az" else "",
               pager=_pager("/numbers", {"q": q, "filter": flt, "sort": sort}, page, total))
    return Response(200, layout(req, "Anonymous numbers", body, "numbers"))


async def h_number(req, digits: str):
    r = db.get_conn().execute("SELECT * FROM fr_numbers WHERE number=?", (digits,)).fetchone() if re.fullmatch(r"888\d{8}", digits) else None
    if r is None:
        return Response(404, layout(req, "Not found", empty("There is no such number."), "numbers"))
    user = req.user
    head = f'<div class="hero-card"><div class="big mono">{esc(fmt_number(r["number"]))}</div>'
    if r["status"] == "sale":
        head += f'<div class="sub"><span class="badge ok">On sale</span></div><div class="bigprice">{price_html(r["price"])}</div></div>'
        if user is None:
            panel = login_hint(req, "buy this number")
        else:
            bal = balance(user["id"])
            low = bal < r["price"]
            panel = tpl("buy_number.html", number=esc(r["number"]), price=str(r["price"]), price_html=price_html(r["price"]),
                        balance=price_html(bal), disabled=" disabled" if low else "",
                        warn='<div class="msg err show">Your balance is too low. Top up Stars in the app (Settings \u2192 My Stars).</div>' if low else "")
    else:
        head += f'<div class="sub"><span class="badge">Sold</span> <span class="muted">{esc(fmt_date(r["sold_at"]))}</span></div></div>'
        panel = ""
        if user is not None and r["owner_id"] == user["id"]:
            on = r["assigned_user_id"] == user["id"]
            panel = tpl("my_number.html", number=esc(r["number"]), pretty=esc(fmt_number(r["number"])),
                        state="shown on your account" if on else "not shown on your account")
        await settle_item("number", r["number"])
        panel = (await market_panel(req, "number", r["number"], r["owner_id"])) + panel
    return Response(200, layout(req, fmt_number(r["number"]), head + panel, "numbers"))


async def a_number_buy(req):
    user = req.user
    digits = (req.form.get("number") or "").strip()
    if not re.fullmatch(r"888\d{8}", digits):
        return json_resp({"error": "Unknown number."}, 400)
    if not hit(f"fr:buy:{user['id']}", 20, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    c = db.get_conn()
    r = c.execute("SELECT * FROM fr_numbers WHERE number=?", (digits,)).fetchone()
    if r is None or r["status"] != "sale":
        return json_resp({"error": "This number has already been sold."}, 409)
    if balance(user["id"]) < r["price"]:
        return json_resp({"error": ERRORS["BALANCE_TOO_LOW"]}, 402)
    cur = c.execute("UPDATE fr_numbers SET status='sold', owner_id=?, sold_at=? WHERE number=? AND status='sale'", (user["id"], now(), digits))
    if cur.rowcount != 1:
        c.rollback()
        return json_resp({"error": "This number has already been sold."}, 409)
    c.commit()
    pay._add(user["id"], -r["price"], "fragment_number", 0, fmt_number(digits), "Anonymous number",
             meta=json.dumps({"fragment": "number", "number": digits}))
    mark_collectible("phone", digits, r["price"], f"{_fragment_base()}/number/{digits}")
    return json_resp({"ok": True, "redirect": f"/number/{digits}"})


async def a_number_assign(req):
    """Show a bought +888 number on the account (profile, search by phone). Login stays on the real phone."""
    user = req.user
    digits = (req.form.get("number") or "").strip()
    c = db.get_conn()
    r = c.execute("SELECT * FROM fr_numbers WHERE number=? AND status='sold' AND owner_id=?", (digits, user["id"])).fetchone() \
        if re.fullmatch(r"888\d{8}", digits) else None
    if r is None:
        return json_resp({"error": "This number is not yours."}, 403)
    if req.form.get("action") == "unassign":
        c.execute("UPDATE fr_numbers SET assigned_user_id=NULL WHERE number=?", (digits,))
    else:
        c.execute("UPDATE fr_numbers SET assigned_user_id=NULL WHERE assigned_user_id=?", (user["id"],))
        c.execute("UPDATE fr_numbers SET assigned_user_id=? WHERE number=?", (user["id"], digits))
    c.commit()
    await push_user(user["id"])
    return json_resp({"ok": True, "reload": True})


# ------------------------------------------------------------------ gifts + premium

def _catalogue():
    try:
        gifts.seed_catalogue()
    except Exception:
        pass
    rows = db.get_conn().execute("SELECT * FROM star_gifts WHERE hidden=0 ORDER BY sort, id").fetchall()
    out = []
    for g in rows:
        try:
            from velkryn.methods.payments import gift_market
            if gift_market.is_auction(g["id"]):
                continue
        except Exception:
            pass
        out.append(g)
    return out


def resolve_user(ref: str, me: dict):
    ref = (ref or "").strip()
    if not ref:
        return None
    if ref.lower() in ("me", "self", "myself"):
        return me
    if ref.startswith("@") or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", ref):
        u = db.get_user_by_username(ref.lstrip("@"))
    else:
        digits = re.sub(r"[\s\-()+]", "", ref)
        u = db.get_user_by_phone("+" + digits) or db.get_user_by_phone(digits) if digits.isdigit() else None
    if u is None or u.get("bot") or u.get("deleted"):
        return None
    return u


GIFTS_PAGE = 24


async def h_gifts(req):
    allg = _catalogue()
    q = (req.query.get("q") or "").strip()[:40]
    flt = req.query.get("filter", "all")
    flt = flt if flt in ("all", "avail", "limited", "premium", "upgrade") else "all"
    sort = req.query.get("sort", "default")
    sort = sort if sort in ("default", "price_asc", "price_desc", "az") else "default"
    try:
        per = int(req.query.get("per", GIFTS_PAGE))
    except (TypeError, ValueError):
        per = GIFTS_PAGE
    per = per if per in (12, 24, 48, 96) else GIFTS_PAGE
    def is_sold(g):
        return bool(g["sold_out"] or (g["total"] and g["remains"] <= 0))
    items = [g for g in allg
             if (not q or q.lower() in (g["title"] or "").lower())
             and (flt == "all" or (flt == "avail" and not is_sold(g)) or (flt == "limited" and g["total"])
                  or (flt == "premium" and g["require_premium"]) or (flt == "upgrade" and g["upgrade_stars"]))]
    if sort == "price_asc":
        items.sort(key=lambda g: g["stars"])
    elif sort == "price_desc":
        items.sort(key=lambda g: -g["stars"])
    elif sort == "az":
        items.sort(key=lambda g: (g["title"] or "").lower())
    try:
        page = max(0, int(req.query.get("page", "0")))
    except (TypeError, ValueError):
        page = 0
    total = len(items)
    if page * per >= total:
        page = max(0, (total - 1) // per)
    cards = []
    for g in items[page * per:(page + 1) * per]:
        sold = is_sold(g)
        tags = ""
        if g["total"]:
            tags += f'<span class="tag">{left_text(g, sold)}</span>'
        if g["require_premium"]:
            tags += '<span class="tag pr">Premium</span>'
        if g["upgrade_stars"]:
            tags += '<span class="tag up">Upgradable</span>'
        cards.append(f'<a class="gcard{" dim" if sold else ""}" href="/gift/{g["id"]}">{gift_art(g)}<b>{esc(g["title"])}</b>'
                     f'{price_html(g["stars"])}<span class="tags">{tags}</span></a>')
    sel = lambda cond: " selected" if cond else ""
    body = tpl("gifts.html", cards="".join(cards) or empty("No gifts found."), q=esc(q), total=str(total),
               f_all=sel(flt == "all"), f_avail=sel(flt == "avail"), f_limited=sel(flt == "limited"),
               f_premium=sel(flt == "premium"), f_upgrade=sel(flt == "upgrade"),
               s_def=sel(sort == "default"), s_pa=sel(sort == "price_asc"), s_pd=sel(sort == "price_desc"), s_az=sel(sort == "az"),
               p12=sel(per == 12), p24=sel(per == 24), p48=sel(per == 48), p96=sel(per == 96),
               pager=_pager_n("/gifts", {"q": q, "filter": flt, "sort": sort, "per": per}, page, total, per))
    return Response(200, layout(req, "Gifts", body, "gifts"))


async def h_gift_art(req, gid: str):
    g = db.get_conn().execute("SELECT sticker_id FROM star_gifts WHERE id=? AND hidden=0", (int(gid),)).fetchone()
    data = db.get_media_data(g["sticker_id"], thumb=True) if g and g["sticker_id"] else None
    if not data:
        return Response(404, b"Not found", "text/plain")
    data = bytes(data)
    ct = ("image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[:4] == b"RIFF" else
          "image/jpeg" if data[:2] == b"\xff\xd8" else "image/svg+xml" if data[:1] == b"<" else "application/octet-stream")
    return Response(200, data, ct, {"Cache-Control": "public, max-age=86400"})


async def h_gift_tgs(req, gid: str):
    import gzip
    g = db.get_conn().execute("SELECT sticker_id FROM star_gifts WHERE id=? AND hidden=0", (int(gid),)).fetchone()
    data = db.get_media_data(g["sticker_id"]) if g and g["sticker_id"] else None
    if not data:
        return Response(404, b"Not found", "text/plain")
    data = bytes(data)
    if data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except Exception:
            return Response(404, b"Not found", "text/plain")
    return Response(200, data, "application/json", {"Cache-Control": "public, max-age=86400"})


async def h_gift(req, gid: str):
    g = db.get_conn().execute("SELECT * FROM star_gifts WHERE id=? AND hidden=0", (int(gid),)).fetchone() if gid.isdigit() else None
    if g is None:
        return Response(404, layout(req, "Not found", empty("There is no such gift."), "gifts"))
    sold = g["sold_out"] or (g["total"] and g["remains"] <= 0)
    info = f'<div class="hero-card">{gift_art(g, 160)}<div class="big">{esc(g["title"])}</div><div class="bigprice">{price_html(g["stars"])}</div>'
    if g["total"]:
        info += f'<div class="sub muted">{left_text(g, sold)}</div>'
    if g["require_premium"]:
        info += '<div class="sub"><span class="badge">Premium accounts only</span></div>'
    info += "</div>"
    if req.user is None:
        panel = login_hint(req, "send this gift")
    elif sold:
        panel = empty("This gift is sold out.")
    else:
        bal = balance(req.user["id"])
        up = (f'<label class="check"><input type="checkbox" name="upgrade" value="1"> Prepay the upgrade to a unique gift '
              f'({price_html(g["upgrade_stars"])})</label>') if g["upgrade_stars"] else ""
        panel = tpl("send_gift.html", gid=str(g["id"]), title=esc(g["title"]), price=str(g["stars"]), upgrade_price=str(g["upgrade_stars"]),
                    price_html=price_html(g["stars"]), upgrade=up, balance=price_html(bal))
    return Response(200, layout(req, g["title"], info + panel, "gifts"))


def gift_msg_data(row, entities=None) -> dict:
    return {"row": row["id"], "gift_id": row["gift_id"], "from": row["from_id"], "to": row["owner_id"],
            "name_hidden": bool(row["name_hidden"]), "message": row["message"], "convert_stars": row["convert_stars"],
            "upgrade_stars": row["upgrade_stars"], "prepaid_upgrade": bool(row["upgrade_paid"]),
            "prepaid_hash": row["prepaid_hash"], "entities": entities or []}


async def a_gift_send(req):
    me = req.user
    gid = req.form.get("gift_id", "")
    if not gid.isdigit():
        return json_resp({"error": "Unknown gift."}, 400)
    if not hit(f"fr:gift:{me['id']}", 30, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    to = resolve_user(req.form.get("to", ""), me)
    if to is None:
        return json_resp({"error": "Recipient not found. Enter @username, a phone number or \"me\"."}, 404)
    message = clean(req.form.get("message", ""), gifts.MAX_MESSAGE) or None
    try:
        row = gifts.send_gift(me, to, int(gid), hide_name=bool(req.form.get("hide")), include_upgrade=bool(req.form.get("upgrade")),
                              message=message)
    except gifts.GiftError as e:
        return json_resp({"error": gift_error(e)}, 400)
    try:
        if req.form.get("upgrade"):                           # send && upgrade: the unique gift arrives at once
            try:
                new = gifts.upgrade_gift(row, me["id"], False)
                msg = await push_service(me["id"], to["id"], "star_gift_unique",
                                         {"row": new["id"], "from": me["id"], "upgrade": True, "prepaid_upgrade": True})
                db.get_conn().execute("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], new["id"]))
                db.get_conn().commit()
                return json_resp({"ok": True, "redirect": "/account?sent=gift"})
            except gifts.GiftError:
                logger.exception("fragment: auto-upgrade")
        msg = await push_service(me["id"], to["id"], "star_gift", gift_msg_data(row))
        db.get_conn().execute("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], row["id"]))
        db.get_conn().commit()
    except Exception:
        logger.exception("fragment: gift message")
    return json_resp({"ok": True, "redirect": "/account?sent=gift"})


async def h_premium(req):
    plans = []
    for months, stars in sorted(gifts.PREMIUM_STARS.items()):
        label = f"{months} months" if months < 12 else ("1 year" if months == 12 else f"{months // 12} years")
        plans.append(f'<label class="plan"><input type="radio" name="months" value="{months}"{" checked" if months == 12 else ""}>'
                     f'<b>{label}</b>{price_html(stars)}</label>')
    if req.user is None:
        form = login_hint(req, "gift Premium")
    else:
        form = tpl("premium_form.html", plans="".join(plans), balance=price_html(balance(req.user["id"])))
    return Response(200, layout(req, "Premium", tpl("premium.html", form=form), "premium"))


async def a_premium_send(req):
    me = req.user
    months = req.form.get("months", "")
    if not months.isdigit() or int(months) not in gifts.PREMIUM_STARS:
        return json_resp({"error": ERRORS["MONTHS_INVALID"]}, 400)
    if not hit(f"fr:gift:{me['id']}", 30, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    to = resolve_user(req.form.get("to", ""), me)
    if to is None:
        return json_resp({"error": "Recipient not found. Enter @username, a phone number or \"me\"."}, 404)
    message = clean(req.form.get("message", ""), gifts.MAX_MESSAGE) or None
    try:
        stars = gifts.gift_premium_for_stars(me, to, int(months), message)
    except gifts.GiftError as e:
        return json_resp({"error": gift_error(e)}, 400)
    try:
        await push_service(me["id"], to["id"], "gift_premium",
                           {"stars": stars, "days": premium.months_to_days(int(months)), "message": message})
        await push_user(to["id"])
    except Exception:
        logger.exception("fragment: premium message")
    return json_resp({"ok": True, "redirect": "/account?sent=premium"})


# ------------------------------------------------------------------ ads

def _owned_peer(me: dict, name: str):
    """Channel / group / bot / profile that the user may promote -> (peer_id, label) or None."""
    name = name.strip().lstrip("@")
    if not name:
        return None
    u = db.get_user_by_username(name)
    if u is not None:
        if u["id"] == me["id"]:
            return u["id"], "@" + u["username"]
        if u.get("bot"):
            import velkryn.methods.bots.bots as bots
            if bots.get_bot_owner(u["id"]) == me["id"]:
                return u["id"], "@" + u["username"]
        return None
    ch = db.get_chat_by_username(name)
    if ch is not None and ch["creator_id"] == me["id"] and ch.get("kind") in ("broadcast", "megagroup"):
        return -ch["id"], "@" + ch["username"]
    return None


def _ad_status_badge(a) -> str:
    cls = {"active": "ok", "pending": "warn", "rejected": "bad"}.get(a["status"], "")
    return f'<span class="badge {cls}">{esc(a["status"].capitalize())}</span>'


def my_ads_html(uid: int) -> str:
    c = db.get_conn()
    rows = c.execute("SELECT * FROM fr_ads WHERE user_id=? ORDER BY id DESC LIMIT 50", (uid,)).fetchall()
    if not rows:
        return empty("You have no ads yet.")
    out = ['<div class="ads-list">']
    for a in rows:
        views = clicks = 0
        if a["kind"] == "message":
            s = c.execute("SELECT views, clicks FROM sponsored_messages WHERE id=?", (a["sponsored_id"],)).fetchone()
            if s:
                views, clicks = s["views"], s["clicks"]
        stat = f'{views} views \u00b7 {clicks} clicks</span>' if a["kind"] == "message" else '<span class="muted">search promotion</span>'
        stop = ""
        if a["status"] in ("active", "pending"):
            stop = (f'<form class="ajax inline" data-api="/api/ads/stop" data-confirm="Stop this ad? Spent Stars are not refunded.">'
                    f'<input type="hidden" name="id" value="{a["id"]}"><button class="btn sm ghost">Stop</button></form>')
        out.append(f'<div class="ad"><div class="ad-t"><b>{esc(a["title"])}</b>{_ad_status_badge(a)}</div>'
                   f'<div class="ad-s">{esc(a["audience"])} \u00b7 until {esc(fmt_date(a["expires"]))}</div>'
                   f'<div class="ad-b"><span class="muted">{stat}</span>{price_html(a["stars"])}{stop}</div></div>')
    out.append("</div>")
    return "".join(out)


async def h_ads(req):
    prices = {"msg_all": ad_price("message", True), "msg_one": ad_price("message", False), "peer": ad_price("peer")}
    days = "".join(f'<option value="{d}"{" selected" if d == 7 else ""}>{d} day{"s" if d > 1 else ""}</option>' for d in AD_DAYS)
    if req.user is None:
        form = login_hint(req, "create an ad")
    else:
        form = tpl("ads_form.html", days=days, p_all=str(prices["msg_all"]), p_one=str(prices["msg_one"]), p_peer=str(prices["peer"]),
                   balance=price_html(balance(req.user["id"])),
                   note="New ads are checked by a moderator before they go live." if moderation() else "Ads go live immediately.")
    mine = my_ads_html(req.user["id"]) if req.user else ""
    body = tpl("ads.html", form=form, mine=(f'<h2 class="h2">My ads</h2>{mine}' if req.user else ""),
               p_all=price_html(prices["msg_all"]), p_one=price_html(prices["msg_one"]), p_peer=price_html(prices["peer"]))
    return Response(200, layout(req, "Ads", body, "ads"))


async def a_ads_create(req):
    me = req.user
    f = req.form
    kind = f.get("kind", "")
    days = f.get("days", "")
    if kind not in ("message", "peer") or not days.isdigit() or int(days) not in AD_DAYS:
        return json_resp({"error": "Choose the ad type and duration."}, 400)
    days = int(days)
    if not hit(f"fr:ad:{me['id']}", 10, 3600):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    import velkryn.methods.db.sponsored_db as sdb
    sdb.init_tables()
    c = db.get_conn()
    expires = now() + days * 86400
    if kind == "message":
        title, text = clean(f.get("title", ""), 48), clean(f.get("text", ""), 160)
        url, button = clean(f.get("url", ""), 256), clean(f.get("button", ""), 20) or "Open"
        if not title or not text:
            return json_resp({"error": "Enter a title and the ad text."}, 400)
        if not re.fullmatch(r"(https?://[^\s<>\"']+|tg://[^\s<>\"']+)", url):
            return json_resp({"error": "The link must start with https://, http:// or tg://."}, 400)
        if f.get("audience") == "all":
            peer_id, audience, per_day = 0, "All channels", ad_price("message", True)
        else:
            ch = db.get_chat_by_username(f.get("channel", "").strip().lstrip("@")) if f.get("channel", "").strip() else None
            if ch is None or ch.get("kind") != "broadcast":
                return json_resp({"error": "Enter the @username of a public channel."}, 400)
            peer_id, audience, per_day = -ch["id"], "@" + ch["username"], ad_price("message", False)
    else:
        title = clean(f.get("title", ""), 48)
        target = _owned_peer(me, f.get("peer", ""))
        if target is None:
            return json_resp({"error": "You can only promote your own profile, bots and channels."}, 400)
        peer_id, audience = target
        per_day, text, url, button = ad_price("peer"), "", "", ""
        title = title or audience
        keyword = clean(f.get("keyword", ""), 32).lower()
        audience += f" \u00b7 keyword \u201c{keyword}\u201d" if keyword else " \u00b7 every search"
    cost = per_day * days
    if balance(me["id"]) < cost:
        return json_resp({"error": ERRORS["BALANCE_TOO_LOW"]}, 402)
    status = "pending" if moderation() else "active"
    if kind == "message":
        sid = sdb.add_message(title, text, url, button_text=button, peer_id=peer_id, sponsor_info=f"Paid via {brand()}", expires=expires)
        if status == "pending":
            c.execute("UPDATE sponsored_messages SET active=0 WHERE id=?", (sid,))
    else:
        sid = sdb.add_peer(peer_id, sponsor_info=f"Paid via {brand()}", keyword=keyword)
        if status == "pending":
            c.execute("UPDATE sponsored_peers SET active=0 WHERE id=?", (sid,))
    c.execute("INSERT INTO fr_ads (user_id, kind, sponsored_id, title, text, url, audience, stars, days, created, expires, status) "
              "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (me["id"], kind, sid, title, text, url, audience, cost, days, now(), expires, status))
    c.commit()
    pay._add(me["id"], -cost, "fragment_ads", 0, "Ad: " + title, f"{days} days, {audience}",
             meta=json.dumps({"fragment": "ads"}))
    return json_resp({"ok": True, "redirect": "/ads#mine"})


def stop_ad(a, status: str = "stopped") -> None:
    c = db.get_conn()
    if a["kind"] == "message":
        c.execute("UPDATE sponsored_messages SET active=0 WHERE id=?", (a["sponsored_id"],))
    else:
        c.execute("UPDATE sponsored_peers SET active=0 WHERE id=?", (a["sponsored_id"],))
    c.execute("UPDATE fr_ads SET status=? WHERE id=?", (status, a["id"]))
    c.commit()


async def a_ads_stop(req):
    me = req.user
    i = req.form.get("id", "")
    a = db.get_conn().execute("SELECT * FROM fr_ads WHERE id=? AND user_id=?", (int(i), me["id"])).fetchone() if i.isdigit() else None
    if a is None or a["status"] not in ("active", "pending"):
        return json_resp({"error": "This ad cannot be stopped."}, 400)
    stop_ad(a)
    return json_resp({"ok": True, "reload": True})


# ------------------------------------------------------------------ account

async def h_account(req):
    me = req.user
    c = db.get_conn()
    names = c.execute("SELECT * FROM fr_usernames WHERE owner_id=? AND status='sold' ORDER BY sold_at DESC", (me["id"],)).fetchall()
    nums = c.execute("SELECT * FROM fr_numbers WHERE owner_id=? AND status='sold' ORDER BY sold_at DESC", (me["id"],)).fetchall()
    txs = c.execute("SELECT * FROM stars_tx WHERE user_id=? ORDER BY seq DESC LIMIT 30", (me["id"],)).fetchall()
    n_html = "".join(
        f'<a class="row" href="/username/{esc(r["username"])}"><span class="nm">@{esc(r["username"])}</span>'
        f'<span class="badge{" ok" if r["target_type"] else ""}">{"Assigned" if r["target_type"] else "Not assigned"}</span></a>' for r in names)
    p_html = "".join(f'<a class="row" href="/number/{esc(r["number"])}"><span class="nm mono">{esc(fmt_number(r["number"]))}</span>'
                     f'<span class="badge ok">Yours</span></a>' for r in nums)
    t_html = "".join(
        f'<div class="row static"><span class="nm">{esc(t["title"] or t["kind"].replace("_", " ").capitalize())}'
        f'<small>{esc(fmt_date(t["date"]))}</small></span><span class="rt {"pos" if t["amount"] > 0 else "neg"}">'
        f'{"+" if t["amount"] > 0 else ""}{stars_s(t["amount"])}{STAR}</span></div>' for t in txs)
    sent = req.query.get("sent")
    note = flash("ok", "Your gift has been sent.") if sent == "gift" else flash("ok", "Premium has been gifted.") if sent == "premium" else ""
    body = tpl("account.html", uname=esc(user_label(me)), balance=price_html(balance(me["id"])), note=note,
               usernames=f'<div class="list">{n_html}</div>' if n_html else empty("You do not own any usernames."),
               numbers=f'<div class="list">{p_html}</div>' if p_html else empty("You do not own any numbers."),
               ads=my_ads_html(me["id"]),
               txs=f'<div class="list">{t_html}</div>' if t_html else empty("No transactions yet."))
    return Response(200, layout(req, "Account", body, "account"))


# ------------------------------------------------------------------ routing

async def _login_send(req):
    req.login_redirect = "/"
    return await portal.a_send_password(req)


async def _login(req):
    req.login_redirect = "/"
    return await portal.a_login(req)


async def _login_pw(req):
    req.login_redirect = "/"
    return await portal.a_check_password(req)



# ------------------------------------------------------------------ market: users resell usernames / numbers (fixed price or auction)

def fee_percent() -> int:
    try:
        return max(0, min(50, int(os.getenv("VELKRYN_FRAGMENT_FEE_PERCENT", "5"))))
    except ValueError:
        return 5


def _net(amount: int) -> int:
    return amount - amount * fee_percent() // 100


def min_next_bid(l) -> int:
    if l["bid"] is None:
        return l["price"]
    return l["bid"] + max(1, -(-l["bid"] * 5 // 100))        # +5 %


def left_s(ts: int) -> str:
    d = max(0, int(ts) - now())
    if d >= 86400:
        return f"{d // 86400}d {d % 86400 // 3600}h"
    if d >= 3600:
        return f"{d // 3600}h {d % 3600 // 60}m"
    return f"{d // 60}m {d % 60}s"


def item_label(kind: str, item: str) -> str:
    return "@" + item if kind == "username" else fmt_number(item)


def item_url(kind: str, item: str) -> str:
    return f"/{kind}/{item}"


def owns(kind: str, item: str, uid: int) -> bool:
    c = db.get_conn()
    if kind == "username":
        return c.execute("SELECT 1 FROM fr_usernames WHERE username=? AND status='sold' AND owner_id=?", (item, uid)).fetchone() is not None
    if kind == "number":
        return c.execute("SELECT 1 FROM fr_numbers WHERE number=? AND status='sold' AND owner_id=?", (item, uid)).fetchone() is not None
    return False


def active_listing(kind: str, item: str):
    return db.get_conn().execute("SELECT * FROM fr_listings WHERE kind=? AND item=? AND status='active'", (kind, item)).fetchone()


async def _transfer(kind: str, item: str, seller_id: int, buyer_id: int, price: int) -> None:
    c = db.get_conn()
    if kind == "username":
        r = c.execute("SELECT * FROM fr_usernames WHERE username=?", (item,)).fetchone()
        if r is not None:
            _release_target(r["target_type"], r["target_id"], item)
        c.execute("UPDATE fr_usernames SET owner_id=?, target_type=NULL, target_id=NULL, sold_at=? WHERE username=?", (buyer_id, now(), item))
        c.commit()
        mark_collectible("username", item, price, f"{_fragment_base()}/username/{item}")
    else:
        c.execute("UPDATE fr_numbers SET owner_id=?, assigned_user_id=NULL, sold_at=? WHERE number=?", (buyer_id, now(), item))
        c.commit()
        mark_collectible("phone", item, price, f"{_fragment_base()}/number/{item}")
    await push_user(seller_id)
    await push_user(buyer_id)


async def _finish(l, buyer_id: int, price: int) -> None:
    """The listing was just marked sold: move the item, pay the seller."""
    label = item_label(l["kind"], l["item"])
    await _transfer(l["kind"], l["item"], l["seller_id"], buyer_id, price)
    net = _net(price)
    pay._add(l["seller_id"], net, "fragment_sale", 0, label, f"Sold on the market (fee {fee_percent()}%)",
             meta=json.dumps({"fragment": "sale", "kind": l["kind"], "item": l["item"]}))


async def settle_item(kind: str, item: str) -> None:
    l = active_listing(kind, item)
    if l is not None and l["mode"] == "auction" and l["ends"] <= now():
        await _settle(l)


async def _settle(l) -> None:
    c = db.get_conn()
    if l["bidder_id"] is None:
        c.execute("UPDATE fr_listings SET status='expired' WHERE id=? AND status='active'", (l["id"],)); c.commit()
        return
    cur = c.execute("UPDATE fr_listings SET status='sold', sold_at=? WHERE id=? AND status='active' AND ends<=?", (now(), l["id"], now()))
    c.commit()
    if cur.rowcount == 1:
        await _finish(l, l["bidder_id"], l["bid"])


async def settle_due() -> None:
    rows = db.get_conn().execute("SELECT * FROM fr_listings WHERE status='active' AND mode='auction' AND ends<=?", (now(),)).fetchall()
    for l in rows:
        try:
            await _settle(l)
        except Exception:
            logger.exception("fragment: settle listing {i}", i=l["id"])


def _int(v, lo=1, hi=10**9):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


async def a_list_create(req):
    user = req.user
    kind = req.form.get("kind", "")
    item = (req.form.get("item") or "").strip()
    mode = req.form.get("mode", "fixed")
    if kind not in ("username", "number") or mode not in ("fixed", "auction"):
        return json_resp({"error": "Bad request."}, 400)
    if not hit(f"fr:list:{user['id']}", 20, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    if not owns(kind, item, user["id"]):
        return json_resp({"error": "This item is not yours."}, 403)
    price = _int(req.form.get("price"), 1, 10**8)
    if price is None:
        return json_resp({"error": "Enter a price in Stars (1 or more)."}, 400)
    ends = 0
    if mode == "auction":
        days = _int(req.form.get("days"), 1, 7)
        if days is None:
            return json_resp({"error": "Auction duration: 1 to 7 days."}, 400)
        ends = now() + days * 86400
    c = db.get_conn()
    try:
        c.execute("INSERT INTO fr_listings (kind, item, seller_id, mode, price, ends, created) VALUES (?,?,?,?,?,?,?)",
                  (kind, item, user["id"], mode, price, ends, now()))
        c.commit()
    except sqlite3.IntegrityError:
        return json_resp({"error": "This item is already listed."}, 409)
    return json_resp({"ok": True, "reload": True})


async def a_list_cancel(req):
    user = req.user
    c = db.get_conn()
    l = c.execute("SELECT * FROM fr_listings WHERE id=? AND status='active' AND seller_id=?", (_int(req.form.get("id"), 1, 10**12) or 0, user["id"])).fetchone()
    if l is None:
        return json_resp({"error": "Listing not found."}, 404)
    if l["bidder_id"] is not None:
        return json_resp({"error": "An auction with bids cannot be cancelled."}, 409)
    c.execute("UPDATE fr_listings SET status='cancelled' WHERE id=? AND status='active' AND bidder_id IS NULL", (l["id"],)); c.commit()
    return json_resp({"ok": True, "reload": True})


async def a_list_buy(req):
    user = req.user
    c = db.get_conn()
    l = c.execute("SELECT * FROM fr_listings WHERE id=? AND status='active' AND mode='fixed'", (_int(req.form.get("id"), 1, 10**12) or 0,)).fetchone()
    if l is None:
        return json_resp({"error": "This listing is no longer available."}, 409)
    if l["seller_id"] == user["id"]:
        return json_resp({"error": "You cannot buy your own item."}, 400)
    if not hit(f"fr:buy:{user['id']}", 20, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    if balance(user["id"]) < l["price"]:
        return json_resp({"error": ERRORS["BALANCE_TOO_LOW"]}, 402)
    cur = c.execute("UPDATE fr_listings SET status='sold', bidder_id=?, bid=price, sold_at=? WHERE id=? AND status='active' AND mode='fixed'",
                    (user["id"], now(), l["id"]))
    if cur.rowcount != 1:
        c.rollback()
        return json_resp({"error": "This listing is no longer available."}, 409)
    c.commit()
    label = item_label(l["kind"], l["item"])
    pay._add(user["id"], -l["price"], "fragment_" + l["kind"], 0, label, "Bought on the market",
             meta=json.dumps({"fragment": "market", "kind": l["kind"], "item": l["item"]}))
    await _finish(l, user["id"], l["price"])
    return json_resp({"ok": True, "redirect": item_url(l["kind"], l["item"])})


async def a_list_bid(req):
    user = req.user
    c = db.get_conn()
    l = c.execute("SELECT * FROM fr_listings WHERE id=? AND status='active' AND mode='auction'", (_int(req.form.get("id"), 1, 10**12) or 0,)).fetchone()
    if l is None or l["ends"] <= now():
        return json_resp({"error": "This auction has ended."}, 409)
    if l["seller_id"] == user["id"]:
        return json_resp({"error": "You cannot bid on your own item."}, 400)
    if not hit(f"fr:bid:{user['id']}", 30, 60):
        return json_resp({"error": "Too many attempts. Please try again later."}, 429)
    amount = _int(req.form.get("amount"), 1, 10**9)
    need = min_next_bid(l)
    if amount is None or amount < need:
        return json_resp({"error": f"The minimum bid is {stars_s(need)} Stars."}, 400)
    extra = amount - (l["bid"] if l["bidder_id"] == user["id"] else 0)       # raising your own bid only charges the difference
    if balance(user["id"]) < extra:
        return json_resp({"error": ERRORS["BALANCE_TOO_LOW"]}, 402)
    ends = max(l["ends"], now() + 300) if l["ends"] - now() < 300 else l["ends"]    # anti-sniping: +5 min in the last 5 minutes
    cur = c.execute("UPDATE fr_listings SET bid=?, bidder_id=?, bids=bids+1, ends=? WHERE id=? AND status='active' AND ends>? "
                    "AND COALESCE(bid,0)=? AND COALESCE(bidder_id,0)=?",
                    (amount, user["id"], ends, l["id"], now(), l["bid"] or 0, l["bidder_id"] or 0))
    if cur.rowcount != 1:
        c.rollback()
        return json_resp({"error": "Someone bid first. Reload the page and try again."}, 409)
    c.commit()
    label = item_label(l["kind"], l["item"])
    pay._add(user["id"], -extra, "fragment_bid", 0, label, "Auction bid (held until the auction ends)",
             meta=json.dumps({"fragment": "bid", "kind": l["kind"], "item": l["item"]}))
    if l["bidder_id"] is not None and l["bidder_id"] != user["id"]:
        pay._add(l["bidder_id"], l["bid"], "fragment_bid_refund", 0, label, "You were outbid: Stars returned",
                 meta=json.dumps({"fragment": "bid_refund", "kind": l["kind"], "item": l["item"]}))
    return json_resp({"ok": True, "reload": True})


async def market_panel(req, kind: str, item: str, owner_id) -> str:
    """Listing box on an item page: buy / bid for others, cancel for the seller, 'sell' form for the owner."""
    user = req.user
    l = active_listing(kind, item)
    if l is None:
        if user is not None and owner_id == user["id"]:
            return (f'<form class="card ajax" data-api="/api/market/create"><h2 class="h2">Sell {esc(item_label(kind, item))}</h2>'
                    f'<p class="muted">Sell for a fixed price or run an auction. The buyer pays in Stars, you receive the price minus {fee_percent()}% fee. '
                    f'The item leaves your account when it is sold.</p>'
                    f'<input type="hidden" name="kind" value="{kind}"><input type="hidden" name="item" value="{esc(item)}">'
                    '<div class="opts"><label class="opt"><input type="radio" name="mode" value="fixed" checked> Fixed price</label>'
                    '<label class="opt"><input type="radio" name="mode" value="auction"> Auction (starting bid)</label></div>'
                    '<div class="field"><label for="sl-price">Price in Stars</label><input id="sl-price" type="number" name="price" min="1" max="100000000" required placeholder="Stars"></div>'
                    '<div class="field"><label for="sl-days">Auction duration, days (1-7, auction only)</label><input id="sl-days" type="number" name="days" min="1" max="7" value="3"></div>'
                    '<div class="msg"></div><div class="buyrow"><button class="btn" type="submit">List for sale</button></div></form>')
        return ""
    head = f'<div class="card"><h2 class="h2">{"Auction" if l["mode"] == "auction" else "For sale by its owner"}</h2>'
    if l["mode"] == "auction":
        top = f'Current bid: {price_html(l["bid"])} ({l["bids"]} bids)' if l["bid"] is not None else f'Starting bid: {price_html(l["price"])}'
        head += f'<p>{top}</p><p class="muted">Ends in {left_s(l["ends"])} · {fmt_date(l["ends"])}</p>'
    else:
        head += f'<div class="bigprice">{price_html(l["price"])}</div>'
    if user is None:
        return head + "</div>" + login_hint(req, "bid" if l["mode"] == "auction" else "buy")
    if l["seller_id"] == user["id"]:
        dis = " disabled" if l["bidder_id"] is not None else ""
        note = '<p class="muted small">An auction with bids cannot be cancelled.</p>' if dis else ""
        return (head + note + f'<form class="ajax" data-api="/api/market/cancel"><input type="hidden" name="id" value="{l["id"]}">'
                f'<div class="msg"></div><button class="btn ghost" type="submit"{dis}>Cancel listing</button></form></div>')
    bal = balance(user["id"])
    if l["mode"] == "auction":
        need = min_next_bid(l)
        mine = '<p class="msg ok show">You are the top bidder.</p>' if l["bidder_id"] == user["id"] else ""
        return (head + mine + f'<form class="ajax" data-api="/api/market/bid"><input type="hidden" name="id" value="{l["id"]}">'
                f'<div class="field"><label for="bid-amount">Your bid (min {stars_s(need)} Stars). Stars are held until the auction ends; if you are outbid they come back.</label>'
                f'<input id="bid-amount" type="number" name="amount" min="{need}" value="{need}" required></div><div class="msg"></div>'
                f'<div class="buyrow"><span>Your balance: {price_html(bal)}</span><button class="btn" type="submit">Place bid</button></div></form></div>')
    dis = " disabled" if bal < l["price"] else ""
    return (head + f'<form class="ajax" data-api="/api/market/buy" data-confirm="Buy {esc(item_label(kind, item))} for {l["price"]} Stars?">'
            f'<input type="hidden" name="id" value="{l["id"]}"><div class="msg"></div>'
            f'<div class="buyrow"><span>Your balance: {price_html(bal)}</span><button class="btn" type="submit"{dis}>Buy for {price_html(l["price"])}</button></div></form></div>')


ROUTES = {
    ("GET", "/"): (h_home, False), ("GET", "/auth"): (h_auth, False),
    ("GET", "/usernames"): (h_usernames, False), ("GET", "/numbers"): (h_numbers, False),
    ("GET", "/gifts"): (h_gifts, False), ("GET", "/premium"): (h_premium, False), ("GET", "/ads"): (h_ads, False),
    ("GET", "/account"): (h_account, True),
    ("POST", "/api/market/create"): (a_list_create, True), ("POST", "/api/market/cancel"): (a_list_cancel, True),
    ("POST", "/api/market/buy"): (a_list_buy, True), ("POST", "/api/market/bid"): (a_list_bid, True),
    ("POST", "/auth/send_password"): (_login_send, False), ("POST", "/auth/login"): (_login, False),
    ("POST", "/auth/check_password"): (_login_pw, False), ("POST", "/auth/logout"): (a_logout, True),
    ("POST", "/api/username/buy"): (a_username_buy, True), ("POST", "/api/username/assign"): (a_username_assign, True),
    ("POST", "/api/number/buy"): (a_number_buy, True), ("POST", "/api/number/assign"): (a_number_assign, True),
    ("POST", "/api/gift/send"): (a_gift_send, True), ("POST", "/api/premium/send"): (a_premium_send, True),
    ("POST", "/api/ads/create"): (a_ads_create, True), ("POST", "/api/ads/stop"): (a_ads_stop, True),
}
PATTERNS = [
    ("GET", re.compile(r"/username/([A-Za-z0-9_]{1,40})"), h_username),
    ("GET", re.compile(r"/number/(\d{1,15})"), h_number),
    ("GET", re.compile(r"/gift/(\d{1,18})"), h_gift),
    ("GET", re.compile(r"/gift_art/(\d{1,18})"), h_gift_art),
    ("GET", re.compile(r"/gift_tgs/(\d{1,18})"), h_gift_tgs),
]


async def dispatch(req) -> Response:
    if req.method == "HEAD":
        req.method, req.is_head = "GET", True
    req.raw_query = ""
    if req.method == "GET" and req.path.startswith("/static/"):
        name = req.path[len("/static/"):]
        if name in STATIC_FILES:
            return Response(200, (STATIC / name).read_bytes(), STATIC_FILES[name], {"Cache-Control": "public, max-age=3600"})
        return Response(404, b"Not found", "text/plain")
    if req.method == "GET" and req.path == "/favicon.ico":
        return redirect("/static/favicon.svg")
    req.login_redirect = "/"
    route = ROUTES.get((req.method, req.path))
    if route is None:
        for m, rx, fn in PATTERNS:
            mt = rx.fullmatch(req.path) if m == req.method else None
            if mt:
                return await fn(req, *mt.groups())
        if req.path in {p for _, p in ROUTES}:
            return Response(405, b"Method not allowed", "text/plain")
        return Response(404, layout(req, "Not found", empty("Page not found."), ""))
    fn, needs_login = route
    if req.method == "POST" and not portal.csrf_ok(req):
        return json_resp({"error": "Your session has expired. Please reload the page."}, 403)
    if needs_login and req.user is None:
        if req.method == "POST":
            return json_resp({"error": "Please log in first.", "redirect": "/auth"}, 401)
        return redirect("/auth?next=" + quote(req.path))
    return await fn(req)


# ------------------------------------------------------------------ background + startup

def expire_ads() -> int:
    c = db.get_conn()
    rows = c.execute("SELECT * FROM fr_ads WHERE status IN ('active','pending') AND expires<?", (now(),)).fetchall()
    for a in rows:
        stop_ad(a, "expired")
    return len(rows)


async def _janitor():
    while True:
        try:
            await settle_due()
        except Exception:
            logger.exception("fragment: settle auctions")
        try:
            expire_ads()
        except Exception:
            logger.exception("fragment: janitor")
        await asyncio.sleep(60)


async def serve(host: str, port: int):
    init_tables()
    portal.init_tables()
    srv = await portal.serve(host, port, dispatcher=dispatch, label=f"{brand()} (marketplace)")
    asyncio.get_running_loop().create_task(_janitor())
    return srv


def install(pilt) -> None:
    """Start the site inside the running server (call from __main__ next to the portal)."""
    port = int(os.environ.get("VELKRYN_FRAGMENT_PORT", "8082") or 0)
    if port <= 0:
        return
    _ctx["server"] = pilt

    async def _start():
        try:
            await serve(os.environ.get("VELKRYN_FRAGMENT_HOST", "0.0.0.0"), port)
        except Exception:
            logger.exception("Fragment site failed to start (port {p})", p=port)
    asyncio.get_running_loop().create_task(_start())


if __name__ == "__main__":          # stand-alone for development (set VELKRYN_PORTAL_LOG_CODES=1 to see login codes)
    async def _main():
        db.init_db()
        srv = await serve(os.environ.get("VELKRYN_FRAGMENT_HOST", "127.0.0.1"), int(os.environ.get("VELKRYN_FRAGMENT_PORT", "8082")))
        async with srv:
            await srv.serve_forever()
    asyncio.run(_main())
