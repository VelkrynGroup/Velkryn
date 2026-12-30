"""Smoke test, second batch of former stubs:  DISABLE_HR=1 python3 tools/tests/test_stub_removal2_smoke.py

help.getTermsOfServiceUpdate, help.getAppUpdate, help.saveAppLog, help.getInviteText, messages.getEmojiURL,
account.getDefault{ProfilePhoto,GroupPhoto,Background}Emojis, account.getChannelDefaultEmojiStatuses,
stories.sendReaction(add_to_recent), messages.getWebPagePreview / getWebPage (link_preview)."""
from ah_shim import fix as _ah_fix
import asyncio, json, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_TOS_TEXT"] = "Be nice."
os.environ["VELKRYN_APP_UPDATE"] = json.dumps({"id": 7, "version": "99.1", "text": "New!", "url": "https://example.org/app"})
os.environ["VELKRYN_INVITE_TEXT"] = "Join me!"
os.environ["VELKRYN_EMOJI_TRANSLATE_URL"] = "https://tr.example.org/emoji/{lang}"
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_stub_removal2_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.messages.link_preview as lp
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o


class Conn:
    def __init__(self, server, key):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 1)
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): pass


class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


PAGE = b"""<html><head><title>Fallback</title><meta property="og:title" content="Hello &amp; welcome">
<meta property="og:description" content="A test page"><meta property="og:site_name" content="Demo"></head></html>"""


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redir":
            self.send_response(302); self.send_header("Location", "/page"); self.end_headers(); return
        ctype = "image/png" if self.path == "/img" else "text/html; charset=utf-8"
        self.send_response(200); self.send_header("Content-Type", ctype); self.end_headers(); self.wfile.write(PAGE)
    def log_message(self, *a): pass


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = None
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)): TL.encode(res)
        return list(res.data) if getattr(res, "_", "") == "vector" else res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    def T(r): return r is True or getattr(r, "_", "") == "boolTrue"

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    db.bind_session("1", alice["id"]); db.bind_session("2", bob["id"])
    ca, cb, anon = Conn(pilt, 1), Conn(pilt, 2), Conn(pilt, 9)
    peer = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    # ---- terms of service
    t = await call(ca, "help.getTermsOfServiceUpdate")
    tid = json.loads(t.terms_of_service.id.data)["id"] if t._ == "help.termsOfServiceUpdate" else None
    check("ToS: configured text is offered to a new account", t._ == "help.termsOfServiceUpdate" and t.terms_of_service.text == "Be nice." and tid)
    check("ToS: not offered before login", (await call(anon, "help.getTermsOfServiceUpdate"))._ == "help.termsOfServiceUpdateEmpty")
    check("ToS: accept -> true", T(await call(ca, "help.acceptTermsOfService", id={"_": "dataJSON", "data": json.dumps({"id": tid})})))
    check("ToS: accepted -> empty", (await call(ca, "help.getTermsOfServiceUpdate"))._ == "help.termsOfServiceUpdateEmpty")
    check("ToS: other account still asked", (await call(cb, "help.getTermsOfServiceUpdate"))._ == "help.termsOfServiceUpdate")

    # ---- app update / invite text / emoji url
    au = await call(ca, "help.getAppUpdate", source="")
    check("appUpdate: from VELKRYN_APP_UPDATE", au._ == "help.appUpdate" and au.version == "99.1" and au.url == "https://example.org/app" and au.id == 7)
    check("inviteText from env", (await call(ca, "help.getInviteText")).message == "Join me!")
    check("emojiURL from template", (await call(ca, "messages.getEmojiURL", lang_code="pt-br")).url == "https://tr.example.org/emoji/pt-br")

    # ---- saveAppLog
    ev = {"_": "inputAppEvent", "time": 1.5, "type": "open", "peer": 5, "data": {"_": "jsonString", "value": "x"}}
    check("saveAppLog: true", T(await call(ca, "help.saveAppLog", events=[ev, ev])))
    n = db.get_conn().execute("SELECT COUNT(*) FROM app_log_events WHERE user_id=? AND type='open'", (alice["id"],)).fetchone()[0]
    check("saveAppLog: events stored", n == 2)

    # ---- default emoji lists
    conn = db.get_conn()
    check("profile photo emojis: empty without emoji sets", (await call(ca, "account.getDefaultProfilePhotoEmojis", hash=0)).document_id == [])
    conn.execute("INSERT INTO sticker_sets (id, access_hash, short_name, title, kind, date) VALUES (2, 2, 'emo', 'Emo', 'emojis', 0)")
    conn.execute("INSERT INTO sticker_set_items (set_id, document_id, position, emoji) VALUES (2, 501, 0, 'A'), (2, 502, 1, 'B')")
    conn.commit()
    for name in ("getDefaultProfilePhotoEmojis", "getDefaultGroupPhotoEmojis", "getDefaultBackgroundEmojis"):
        r = await call(ca, "account." + name, hash=0)
        nm = await call(ca, "account." + name, hash=r.hash)
        check(f"{name}: emoji of installed sets + hash/NotModified", r._ == "emojiList" and r.document_id == [501, 502] and nm._ == "emojiListNotModified")
    cs = await call(ca, "account.getChannelDefaultEmojiStatuses", hash=0)
    check("getChannelDefaultEmojiStatuses: same emoji as statuses", cs._ == "account.emojiStatuses" and [s.document_id for s in cs.statuses] == [501, 502])
    check("getChannelRestrictedStatusEmojis: nothing restricted", (await call(ca, "account.getChannelRestrictedStatusEmojis", hash=0)).document_id == [])

    # ---- story reaction -> recent reactions
    story = db.create_story(alice["id"], 1, "c", None, "everyone", None, False, False, 86400)
    base = {"peer": peer(alice), "story_id": story["story_id"], "reaction": {"_": "reactionEmoji", "emoticon": "\U0001F44D"}}
    await call(cb, "stories.sendReaction", add_to_recent=False, **base)
    rr = await call(cb, "messages.getRecentReactions", limit=10, hash=0)
    check("story reaction without add_to_recent: not in recent", not getattr(rr, "reactions", None))
    await call(cb, "stories.sendReaction", add_to_recent=True, **base)
    rr = await call(cb, "messages.getRecentReactions", limit=10, hash=0)
    check("story reaction with add_to_recent: remembered", [r.emoticon for r in rr.reactions] == ["\U0001F44D"])

    # ---- link previews
    check("normalize: only http(s)", lp.normalize("file:///etc/passwd") is None and lp.normalize("ftp://x.org/a") is None
          and lp.normalize("www.Example.org/a#frag") == "http://www.Example.org/a")
    ent = [TL.from_dict({"_": "messageEntityUrl", "offset": 4, "length": 19})]
    check("first_url: entity and plain text", lp.first_url("see https://a.example/x now", ent) == "https://a.example/x"
          and lp.first_url("go to https://b.example/y, ok") == "https://b.example/y" and lp.first_url("no link") is None)
    srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/page"
    r = await call(ca, "messages.getWebPagePreview", message="look " + url)
    check("preview disabled by default: messageMediaEmpty", r.media._ == "messageMediaEmpty")
    check("getWebPage disabled: WEBPAGE_NOT_FOUND", err_of(await call(ca, "messages.getWebPage", url=url, hash=0)) == "WEBPAGE_NOT_FOUND")
    os.environ["VELKRYN_LINK_PREVIEWS"] = "1"
    r = await call(ca, "messages.getWebPagePreview", message="look " + url)
    check("SSRF guard: loopback address is never fetched", r.media._ == "messageMediaEmpty")
    real_public = lp._public_host
    lp._public_host = lambda host: host == "127.0.0.1"          # pretend the test server is a public host
    r = await call(ca, "messages.getWebPagePreview", message="look " + url)
    w = r.media.webpage if r.media._ == "messageMediaWebPage" else None
    check("preview: og:title / description / site parsed", w is not None and w.title == "Hello & welcome" and w.description == "A test page" and w.site_name == "Demo")
    r2 = await call(ca, "messages.getWebPage", url=url, hash=0)
    check("getWebPage: messages.webPage with the same page", r2._ == "messages.webPage" and r2.webpage.url == w.url and r2.webpage.id == w.id)
    check("getWebPage: matching hash -> webPageNotModified", (await call(ca, "messages.getWebPage", url=url, hash=w.hash)).webpage._ == "webPageNotModified")
    r3 = await call(ca, "messages.getWebPage", url=url.replace("/page", "/redir"), hash=0)
    check("redirect followed", r3._ == "messages.webPage" and r3.webpage.title == "Hello & welcome")
    check("non-HTML content is ignored", err_of(await call(ca, "messages.getWebPage", url=url.replace("/page", "/img"), hash=0)) == "WEBPAGE_NOT_FOUND")
    lp._public_host = real_public
    srv.shutdown()

    print(f"\n{sum(ok)}/{len(ok)} passed")
    return all(ok)


sys.exit(0 if asyncio.run(run()) else 1)
