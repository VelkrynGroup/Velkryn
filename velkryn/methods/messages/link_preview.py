"""Link previews (messages.getWebPagePreview / messages.getWebPage).

The server fetches the page itself, so this is OFF unless VELKRYN_LINK_PREVIEWS=1 (a server that fetches
URLs chosen by its users must be enabled on purpose).  Guards: http/https only, the host must resolve to
public addresses only (no loopback / private / link-local / reserved ranges; re-checked on every redirect),
at most 3 redirects, 5 s timeout, at most 512 KiB of HTML read, only text/html.  Results are cached in
`web_pages` for an hour.  Photos are not downloaded: a preview carries text (site, title, description)."""
from __future__ import annotations

import asyncio
import hashlib
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import time
import urllib.parse
from html.parser import HTMLParser

import velkryn.db as db

MAX_BYTES = 512 * 1024
TIMEOUT = 5
MAX_REDIRECTS = 3
CACHE_SECONDS = 3600
URL_RE = re.compile(r"(?:https?://|www\.)[^\s<>\"']+", re.IGNORECASE)


def enabled() -> bool:
    return os.environ.get("VELKRYN_LINK_PREVIEWS", "") in ("1", "true", "yes")


def init_tables() -> None:
    conn = db.get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS web_pages (id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, "
                 "data TEXT NOT NULL, date INTEGER NOT NULL)")
    conn.commit()


def normalize(url: str) -> str | None:
    url = (url or "").strip().rstrip(".,;:!?)")
    if url.lower().startswith("www."):
        url = "http://" + url
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, ""))


def first_url(text: str, entities=()) -> str | None:
    """The link a client would preview: the first url / text-url entity, else the first URL in the text."""
    best = None
    for e in entities or []:
        kind = getattr(e, "_", "")
        if kind == "messageEntityTextUrl":
            cand, pos = e.url, e.offset
        elif kind == "messageEntityUrl":
            utf16 = (text or "").encode("utf-16-le")
            cand, pos = utf16[e.offset * 2:(e.offset + e.length) * 2].decode("utf-16-le", "ignore"), e.offset
        else:
            continue
        if best is None or pos < best[1]:
            best = (cand, pos)
    if best is not None:
        return normalize(best[0])
    m = URL_RE.search(text or "")
    return normalize(m.group(0)) if m else None


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_public(ip_text: str) -> bool:
    """True for a globally routable unicast address.  IPv4-mapped (::ffff:a.b.c.d) and NAT64 (64:ff9b::/96) addresses are
    judged by the IPv4 address they carry, so ``::ffff:127.0.0.1`` cannot be used to reach loopback."""
    try:
        ip = ipaddress.ip_address(ip_text.split("%")[0].strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` currently resolves to (a literal IP resolves to itself)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    out: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def _public_host(host: str) -> bool:
    """``host`` is a public IP, or a name whose addresses are ALL public (kept as the single policy hook)."""
    try:
        ipaddress.ip_address(host.split("%")[0].strip("[]"))
        return _ip_is_public(host)
    except ValueError:
        pass
    ips = _resolve(host, 0)
    return bool(ips) and all(_ip_is_public(ip) for ip in ips)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connects to an address that was ALREADY validated, never resolving the name again (DNS rebinding: a second lookup
    between "is it public?" and "connect" could answer 127.0.0.1).  The Host header keeps the original name."""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Same as above; TLS still verifies the certificate against (and sends SNI for) the original host name."""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and len(self.title) < 300:
            self.title += data


TOTAL_DEADLINE = 15          # seconds for the whole fetch, whatever the server drips out


def _get(url: str, deadline: float):
    """One GET with the address pinned.  -> (status, headers, body | None, location | None); None when blocked/unreachable."""
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    try:
        port = p.port or (443 if p.scheme == "https" else 80)
    except ValueError:
        return None
    ips = _resolve(p.hostname, port)
    if not ips or not all(_public_host(ip) for ip in ips):         # EVERY address must be public, then we connect to one of them
        return None
    target = urllib.parse.urlunsplit(("", "", p.path or "/", p.query, ""))
    cls = _PinnedHTTPSConnection if p.scheme == "https" else _PinnedHTTPConnection
    for ip in ips:
        conn = cls(p.hostname, port, ip, TIMEOUT)
        try:
            conn.request("GET", target, headers={"User-Agent": "TelegramBot (like TwitterBot)", "Accept": "text/html",
                                                 "Connection": "close"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                return resp.status, resp.headers, None, resp.headers.get("Location")
            if not 200 <= resp.status < 300:
                return None
            if "text/html" not in (resp.headers.get("Content-Type") or "").lower():
                return None
            chunks, total = [], 0
            while total < MAX_BYTES:
                if time.monotonic() > deadline:
                    return None
                chunk = resp.read(min(16384, MAX_BYTES - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return resp.status, resp.headers, b"".join(chunks), None
        except (OSError, http.client.HTTPException, ValueError, ssl.SSLError):
            continue                                                 # try the next validated address
        finally:
            conn.close()
    return None


def _fetch(url: str) -> dict | None:
    deadline = time.monotonic() + TOTAL_DEADLINE
    for _ in range(MAX_REDIRECTS + 1):
        p = urllib.parse.urlsplit(url)
        got = _get(url, deadline)
        if got is None:
            return None
        status, headers, raw, location = got
        if raw is None:                                              # a redirect: the next hop is validated from scratch
            if not location:
                return None
            url = urllib.parse.urljoin(url, location)
            continue
        charset = headers.get_content_charset() or "utf-8"
        parser = _Meta()
        try:
            parser.feed(raw.decode(charset, "replace"))
        except Exception:
            pass
        m = parser.meta
        title = html.unescape(m.get("og:title") or m.get("twitter:title") or parser.title).strip()
        desc = html.unescape(m.get("og:description") or m.get("description") or m.get("twitter:description") or "").strip()
        if not title and not desc:
            return None
        host = urllib.parse.urlsplit(url).hostname or ""
        return {"url": url, "display_url": host + (p.path if p.path not in ("", "/") else ""),
                "site_name": (m.get("og:site_name") or host)[:100], "title": title[:200], "description": desc[:500],
                "type": m.get("og:type") or "article"}
    return None


def _page_id(url: str) -> int:
    return int.from_bytes(hashlib.sha256(url.encode()).digest()[:8], "big") & 0x7FFFFFFFFFFFFFFF


def page_tl(data: dict) -> dict:
    blob = json.dumps(data, sort_keys=True)
    out = {"_": "webPage", "id": _page_id(data["url"]), "url": data["url"], "display_url": data["display_url"],
           "hash": int.from_bytes(hashlib.sha256(blob.encode()).digest()[:4], "big") & 0x7FFFFFFF,
           "type": data.get("type"), "site_name": data.get("site_name") or None,
           "title": data.get("title") or None, "description": data.get("description") or None}
    return {k: v for k, v in out.items() if v is not None}


_TONE_RE = re.compile(r"^/addtone/([A-Za-z0-9_-]{1,64})/?$")
_OWN_HOSTS = {"t.me", "telegram.me", "telegram.dog"}


def _tone_preview(url: str) -> dict | None:
    """Layer 225: a link to a custom AI tone (t.me/addtone/<slug>) is answered from the database - the server never
    fetches it - with a webPageAttributeAiComposeTone."""
    p = urllib.parse.urlsplit(url)
    hosts = _OWN_HOSTS | {h.strip().lower() for h in os.environ.get("VELKRYN_LINK_DOMAINS", "").split(",") if h.strip()}
    m = _TONE_RE.match(p.path or "")
    if (p.hostname or "").lower() not in hosts or not m:
        return None
    try:
        t = db.get_conn().execute("SELECT * FROM ai_tones WHERE slug = ?", (m.group(1),)).fetchone()
    except Exception:
        return None
    if t is None:
        return None
    data = {"url": url, "display_url": url.split("://", 1)[-1], "type": "telegram_tone", "site_name": "Telegram",
            "title": t["title"], "description": f"AI tone, {t['installs']} installs" if t["installs"] else "AI tone"}
    out = page_tl(data)
    out["attributes"] = [{"_": "webPageAttributeAiComposeTone", "emoji_id": int(t["emoji_id"] or 0)}]
    return out


async def get_preview(url: str | None) -> dict | None:
    """webPage dict for `url`, or None (disabled, unreachable, not HTML, blocked address)."""
    url = normalize(url) if url else None
    if url:
        tone = _tone_preview(url)
        if tone is not None:
            return tone
    if not url or not enabled():
        return None
    init_tables()
    conn = db.get_conn()
    row = conn.execute("SELECT data, date FROM web_pages WHERE url = ?", (url,)).fetchone()
    if row is not None and time.time() - row["date"] < CACHE_SECONDS:
        return page_tl(json.loads(row["data"]))
    data = await asyncio.get_running_loop().run_in_executor(None, _fetch, url)
    if data is None:
        return None
    data["url"] = url
    conn.execute("INSERT OR REPLACE INTO web_pages (id, url, data, date) VALUES (?,?,?,?)",
                 (_page_id(url), url, json.dumps(data), int(time.time())))
    conn.commit()
    return page_tl(data)
