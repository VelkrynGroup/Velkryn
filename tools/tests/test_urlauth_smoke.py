"""messages.requestUrlAuth / acceptUrlAuth:  DISABLE_HR=1 python3 tools/tests/test_urlauth_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, base64, hashlib, hmac, json, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "urlauth_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.db.auth_db as adb
import velkryn.methods.messages.url_auth as ua
import velkryn.methods.messages.messages_final as msf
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


def verify(url, token):
    frag = url.split("#tgAuthResult=")[1]
    data = json.loads(base64.urlsafe_b64decode(frag + "=" * (-len(frag) % 4)))
    h = data.pop("hash")
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    return hmac.new(hashlib.sha256(token.encode()).digest(), check.encode(), hashlib.sha256).hexdigest() == h, data


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        from velkryn.tl import layers as _layers
        with _layers.encode_layer(225):  # the request is what a layer-225 client would send
            raw = TL.encode(fill(_ah_fix({"_": name, **f}, c)))
        req = TL.decode(BytesIO(raw))
        res = None
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        return TL.from_dict(res) if isinstance(res, dict) else res
    a = db.create_user(phone="+10000000031", first_name="Ann", last_name="")
    db.bind_session("1", a["id"]); ca = Conn(pilt, 1); pilt.clients.setdefault("1", set()).add(ca)
    bot, token = adb.create_bot("LoginBot", "login_test_bot")
    ua.register_bot_domain(bot["id"], "site.example")
    r = await call(ca, "messages.requestUrlAuth", url="https://other.example/x")
    check("unknown domain -> default", r._ == "urlAuthResultDefault")
    r = await call(ca, "messages.requestUrlAuth", url="https://site.example/login?x=1")
    check("registered domain -> request with bot and domain", r._ == "urlAuthResultRequest" and r.domain == "site.example" and r.bot.id == bot["id"])
    r = await call(ca, "messages.acceptUrlAuth", url="https://site.example/login?x=1", write_allowed=True)
    good, data = verify(r.url, token) if r._ == "urlAuthResultAccepted" else (False, {})
    check("accept -> accepted url with a valid Login Widget hash", good and data["id"] == a["id"] and r.url.startswith("https://site.example/login?x=1#tgAuthResult="))
    r = await call(ca, "messages.requestUrlAuth", url="https://site.example/other")
    check("repeat visit -> accepted at once", r._ == "urlAuthResultAccepted")
    grant = db.get_conn().execute("SELECT write_allowed FROM url_auth_grants WHERE user_id=? AND bot_id=?", (a["id"], bot["id"])).fetchone()
    check("write access remembered", grant and grant[0] == 1)
    # button of a bot message
    saved = db.send_message(bot["id"], a["id"], "log in")
    mid = saved["id"]
    mk = msf.normalize_markup(TL.decode(BytesIO(TL.encode(fill({"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
        {"_": "inputKeyboardButtonUrlAuth", "text": "Go", "url": "https://btn.example/p", "bot": {"_": "inputUserEmpty"}}]}]})))))
    msf._markup_set(mid, mk)
    bid = msf._markup_get(mid).rows[0].buttons[0].button_id
    peer = {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    r = await call(ca, "messages.requestUrlAuth", peer=peer, msg_id=mid, button_id=bid)
    check("button -> request (bot = message sender)", r._ == "urlAuthResultRequest" and r.domain == "btn.example")
    r = await call(ca, "messages.requestUrlAuth", peer=peer, msg_id=mid, button_id=bid + 5)
    check("unknown button id -> BUTTON_ID_INVALID", getattr(r, "error_message", "") == "BUTTON_ID_INVALID")
    # layer 225: phone number sharing + browser info
    ua.register_bot_domain(bot["id"], "phone.example", request_phone=True)
    r = await call(ca, "messages.requestUrlAuth", url="https://phone.example/login")
    check("request_phone_number offered for a domain that asks for it", r._ == "urlAuthResultRequest" and r.request_phone_number)
    check("browser/platform/ip/region present (all four)", all(getattr(r, k, None) for k in ("browser", "platform", "ip", "region")))
    r = await call(ca, "messages.requestUrlAuth", url="https://phone.example/login", in_app_origin="https://phone.example")
    check("in_app_origin -> no browser info", r._ == "urlAuthResultRequest" and not getattr(r, "browser", None))
    r = await call(ca, "messages.requestUrlAuth", url="https://site.example/new")
    check("plain domain does not ask for the phone", r._ == "urlAuthResultAccepted")
    r = await call(ca, "messages.acceptUrlAuth", url="https://phone.example/login", share_phone_number=True)
    good, data = verify(r.url, token)
    check("share_phone_number -> phone_number in the signed payload", good and data.get("phone_number") == a["phone"].lstrip("+"))
    r = await call(ca, "messages.requestUrlAuth", url="https://phone.example/again")
    good, data = verify(r.url, token)
    check("repeat visit keeps the sharing decision", r._ == "urlAuthResultAccepted" and "phone_number" in data)
    await call(ca, "messages.declineUrlAuth", url="https://phone.example/login")
    r = await call(ca, "messages.acceptUrlAuth", url="https://phone.example/login")
    good, data = verify(r.url, token)
    check("accept without share_phone_number -> no phone", good and "phone_number" not in data)
    r = await call(ca, "messages.acceptUrlAuth", url="https://site.example/x", share_phone_number=True)
    good, data = verify(r.url, token)
    check("phone is never sent to a domain that did not ask", good and "phone_number" not in data)
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
