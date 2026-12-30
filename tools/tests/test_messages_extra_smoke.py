"""Smoke test for messages_extra.py (saved-dialog pins, bots, inline, web views, history import, ...).

Run with:  DISABLE_HR=1 python3 tools/tests/test_messages_extra_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_messages_extra_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.messages.messages_extra as mse
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            fill(v)
    elif isinstance(o, list):
        for v in o:
            fill(v)
    return o


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None

    async def send(self, obj, session_id, *a, **k):
        self.sent = getattr(self, "sent", [])
        self.sent.append(obj)


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    bot, token = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("Helper", "helper_bot")
    for i, u in enumerate((alice, bob, bot), 1):
        db.bind_session(str(i), u["id"])
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30); _prem.grant(bob["id"], 30)  # transcribeAudio is Premium-gated
    ca, cb, cbot = (FakeClient(pilt, i) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def A(o, name, default=None):
        try:
            return getattr(o, name)
        except AttributeError:
            return default

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def iuser(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def pushed_updates(uid, typ):
        out = []
        for i, payload in pushed:
            if i == uid:
                payload = TL.decode(BytesIO(TL.encode(payload)))   # also proves the push is serialisable
                for u in (A(payload, "updates", None) or [A(payload, "update")]):
                    if u is not None and u._ == typ:
                        out.append(u)
        return out

    async def wait_push(uid, typ, tries=200):
        for _ in range(tries):
            r = pushed_updates(uid, typ)
            if r:
                return r[-1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"no {typ} pushed")

    now = int(time.time())

    # ---------------- getDhConfig ----------------
    r = await call(ca, "messages.getDhConfig", version=0, random_length=64)
    check("getDhConfig returns config", r._ == "messages.dhConfig" and r.g == 3 and len(r.p) == 256 and len(r.random) == 64)
    p = int.from_bytes(r.p, "big")
    check("getDhConfig prime is odd 2048-bit", p.bit_length() == 2048 and p % 2 == 1)
    r2 = await call(ca, "messages.getDhConfig", version=r.version, random_length=16)
    check("getDhConfig not modified", r2._ == "messages.dhConfigNotModified" and len(r2.random) == 16)
    check("getDhConfig bad length", err_of(await call(ca, "messages.getDhConfig", version=0, random_length=5000)) == "RANDOM_LENGTH_INVALID")

    # ---------------- saved dialog pins ----------------
    self_peer = {"_": "inputDialogPeer", "peer": {"_": "inputPeerSelf"}}
    r = await call(ca, "messages.getPinnedSavedDialogs")
    check("getPinnedSavedDialogs empty", r._ == "messages.savedDialogs" and r.dialogs == [])
    check("toggleSavedDialogPin pin self", is_true(await call(ca, "messages.toggleSavedDialogPin", pinned=True, peer=self_peer)))
    r = await call(ca, "messages.getPinnedSavedDialogs")
    check("pinned dialog hidden while no notes", r.dialogs == [])
    await call(ca, "messages.sendMessage", peer={"_": "inputPeerSelf"}, message="note", random_id=1)
    r = await call(ca, "messages.getPinnedSavedDialogs")
    check("pinned saved dialog shows top message", len(r.dialogs) == 1 and r.dialogs[0].pinned and r.messages[0].message == "note")
    check("updatePinnedSavedDialogs pushed", len(pushed_updates(alice["id"], "updatePinnedSavedDialogs")) >= 1)
    check("toggleSavedDialogPin bad peer", err_of(await call(ca, "messages.toggleSavedDialogPin", pinned=True, peer={"_": "inputDialogPeerFolder", "folder_id": 1})) == "PEER_ID_INVALID")
    check("reorderPinnedSavedDialogs", is_true(await call(ca, "messages.reorderPinnedSavedDialogs", force=True, order=[self_peer])))
    check("reorder unknown peer rejected", err_of(await call(ca, "messages.reorderPinnedSavedDialogs", order=[{"_": "inputDialogPeer", "peer": ip(bob)}])) == "PEER_ID_INVALID")
    check("unpin", is_true(await call(ca, "messages.toggleSavedDialogPin", peer=self_peer)))
    r = await call(ca, "messages.getPinnedSavedDialogs")
    check("unpinned list empty", r.dialogs == [])

    # ---------------- startBot ----------------
    r = await call(ca, "messages.startBot", bot=iuser(bot), peer=ip(bot), random_id=101, start_param="ref_42")
    check("startBot sends /start param", r._ == "updates" and any(u._ == "updateNewMessage" and u.message.message == "/start ref_42" for u in r.updates))
    msg = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("startBot bot_command entity", msg.entities and msg.entities[0]._ == "messageEntityBotCommand" and msg.entities[0].length == 6)
    check("startBot not a bot", err_of(await call(ca, "messages.startBot", bot=iuser(bob), peer=ip(bob), random_id=102, start_param="")) == "BOT_INVALID")
    check("startBot bad param", err_of(await call(ca, "messages.startBot", bot=iuser(bot), peer=ip(bot), random_id=103, start_param="a b")) == "START_PARAM_INVALID")
    check("startBot wrong peer", err_of(await call(ca, "messages.startBot", bot=iuser(bot), peer=ip(bob), random_id=104, start_param="")) == "PEER_ID_INVALID")

    # ---------------- callback queries ----------------
    bm = db.send_message(bot["id"], alice["id"], "pick one")
    ptext = db.send_message(bob["id"], alice["id"], "human message")
    task = asyncio.ensure_future(call(ca, "messages.getBotCallbackAnswer", peer=ip(bot), msg_id=bm["id"], data=b"btn1"))
    upd = await wait_push(bot["id"], "updateBotCallbackQuery")
    check("bot gets updateBotCallbackQuery", upd.data == b"btn1" and upd.user_id == alice["id"] and upd.msg_id == bm["id"] and upd.peer.user_id == alice["id"])
    check("setBotCallbackAnswer by wrong user", err_of(await call(cb, "messages.setBotCallbackAnswer", query_id=upd.query_id, cache_time=0)) == "BOT_INVALID")
    check("setBotCallbackAnswer unknown query", err_of(await call(cbot, "messages.setBotCallbackAnswer", query_id=1, cache_time=0)) == "QUERY_ID_INVALID")
    check("setBotCallbackAnswer too long", err_of(await call(cbot, "messages.setBotCallbackAnswer", query_id=upd.query_id, cache_time=0, message="x" * 201)) == "MESSAGE_TOO_LONG")
    check("setBotCallbackAnswer ok", is_true(await call(cbot, "messages.setBotCallbackAnswer", query_id=upd.query_id, alert=True, message="Done!", cache_time=60)))
    r = await task
    check("getBotCallbackAnswer result", r._ == "messages.botCallbackAnswer" and r.alert and r.message == "Done!" and r.cache_time == 60)
    r = await call(ca, "messages.getBotCallbackAnswer", peer=ip(bot), msg_id=bm["id"], data=b"btn1")
    check("getBotCallbackAnswer cached", r._ == "messages.botCallbackAnswer" and r.message == "Done!")
    check("getBotCallbackAnswer non-bot message", err_of(await call(ca, "messages.getBotCallbackAnswer", peer=ip(bob), msg_id=ptext["id"], data=b"x")) == "BOT_RESPONSE_TIMEOUT")
    check("getBotCallbackAnswer data too long", err_of(await call(ca, "messages.getBotCallbackAnswer", peer=ip(bot), msg_id=bm["id"], data=b"x" * 65)) == "DATA_INVALID")
    check("getBotCallbackAnswer wrong peer", err_of(await call(ca, "messages.getBotCallbackAnswer", peer=ip(bob), msg_id=bm["id"], data=b"x")) == "MESSAGE_ID_INVALID")
    mse.BOT_TIMEOUT = 0.2
    check("getBotCallbackAnswer timeout", err_of(await call(ca, "messages.getBotCallbackAnswer", peer=ip(bot), msg_id=bm["id"], data=b"other")) == "BOT_RESPONSE_TIMEOUT")

    # ---------------- inline queries ----------------
    mse.BOT_TIMEOUT = 5
    check("getInlineBotResults non-bot", err_of(await call(ca, "messages.getInlineBotResults", bot=iuser(bob), peer=ip(bob), query="q", offset="")) == "BOT_INVALID")
    task = asyncio.ensure_future(call(ca, "messages.getInlineBotResults", bot=iuser(bot), peer=ip(bob), query="cats", offset=""))
    iq = await wait_push(bot["id"], "updateBotInlineQuery")
    check("bot gets updateBotInlineQuery", iq.query == "cats" and iq.user_id == alice["id"] and iq.peer_type._ == "inlineQueryPeerTypePM")
    txt = {"_": "inputBotInlineMessageText", "message": "Cat #1", "entities": [{"_": "messageEntityBold", "offset": 0, "length": 3}]}
    results = [
        {"_": "inputBotInlineResult", "id": "r1", "type": "article", "title": "Cat one", "description": "d", "send_message": txt},
        {"_": "inputBotInlineResult", "id": "r2", "type": "geo", "title": "Place", "send_message": {"_": "inputBotInlineMessageMediaGeo", "geo_point": {"_": "inputGeoPoint", "lat": 1.5, "long": 2.5}}},
    ]
    check("setInlineBotResults dup id", err_of(await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[results[0], results[0]])) == "RESULT_ID_DUPLICATE")
    check("setInlineBotResults unknown game", err_of(await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[{"_": "inputBotInlineResultGame", "id": "g", "short_name": "x", "send_message": {"_": "inputBotInlineMessageGame"}}])) == "GAME_INVALID")
    check("setInlineBotResults bad type", err_of(await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[{"_": "inputBotInlineResult", "id": "g", "type": "article", "send_message": {"_": "inputBotInlineMessageGame"}, "title": "x"}])) == "RESULT_TYPE_INVALID")
    check("setInlineBotResults foreign query", err_of(await call(cb, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[])) == "BOT_INVALID")
    check("setInlineBotResults ok", is_true(await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=300, results=results, next_offset="2", switch_pm={"_": "inlineBotSwitchPM", "text": "Settings", "start_param": "set"})))
    check("setInlineBotResults twice rejected", err_of(await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[])) == "QUERY_ID_INVALID")
    r = await task
    check("getInlineBotResults results", r._ == "messages.botResults" and [x.id for x in r.results] == ["r1", "r2"] and r.next_offset == "2" and r.switch_pm.start_param == "set")
    check("botInlineMessageText content", r.results[0].send_message._ == "botInlineMessageText" and r.results[0].send_message.message == "Cat #1" and r.results[1].send_message._ == "botInlineMessageMediaGeo")
    n_before = len(pushed_updates(bot["id"], "updateBotInlineQuery"))
    r_cached = await call(ca, "messages.getInlineBotResults", bot=iuser(bot), peer=ip(bob), query="cats", offset="")
    check("getInlineBotResults cached (no new push)", r_cached.query_id == r.query_id and len(pushed_updates(bot["id"], "updateBotInlineQuery")) == n_before)
    check("sendInlineBotResult bad query", err_of(await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=5, id="r1", random_id=201)) == "QUERY_ID_EMPTY")
    check("sendInlineBotResult bad result", err_of(await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=r.query_id, id="nope", random_id=202)) == "RESULT_ID_INVALID")
    check("sendInlineBotResult foreign user", err_of(await call(cb, "messages.sendInlineBotResult", peer=ip(alice), query_id=r.query_id, id="r1", random_id=203)) == "QUERY_ID_EMPTY")
    s = await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=r.query_id, id="r1", random_id=204)
    sent = [u for u in s.updates if u._ == "updateNewMessage"][0].message
    check("sendInlineBotResult text posted", sent.message == "Cat #1" and sent.entities and sent.entities[0]._ == "messageEntityBold" and sent.from_id.user_id == alice["id"])
    check("bot gets updateBotInlineSend", (await wait_push(bot["id"], "updateBotInlineSend")).id == "r1")
    s = await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=r.query_id, id="r2", random_id=205)
    check("sendInlineBotResult geo posted", [u for u in s.updates if u._ == "updateNewMessage"][0].message.media._ == "messageMediaGeo")
    mse.BOT_TIMEOUT = 0.2
    check("getInlineBotResults timeout", err_of(await call(ca, "messages.getInlineBotResults", bot=iuser(bot), peer=ip(bob), query="dogs", offset="")) == "BOT_RESPONSE_TIMEOUT")
    mse.BOT_TIMEOUT = 5

    # ---------------- prepared inline messages ----------------
    check("savePreparedInlineMessage non-bot", err_of(await call(ca, "messages.savePreparedInlineMessage", user_id=iuser(alice), result=results[0])) == "BOT_INVALID")
    check("savePreparedInlineMessage bot user rejected", err_of(await call(cbot, "messages.savePreparedInlineMessage", user_id=iuser(bot), result=results[0])) == "USER_ID_INVALID")
    pm = await call(cbot, "messages.savePreparedInlineMessage", user_id=iuser(alice), result=results[0], peer_types=[{"_": "inlineQueryPeerTypePM"}])
    check("savePreparedInlineMessage", pm._ == "messages.botPreparedInlineMessage" and pm.id and pm.expire_date > now)
    check("getPreparedInlineMessage other user", err_of(await call(cb, "messages.getPreparedInlineMessage", bot=iuser(bot), id=pm.id)) == "MESSAGE_ID_INVALID")
    pr = await call(ca, "messages.getPreparedInlineMessage", bot=iuser(bot), id=pm.id)
    check("getPreparedInlineMessage", pr._ == "messages.preparedInlineMessage" and pr.result.id == "r1" and pr.peer_types[0]._ == "inlineQueryPeerTypePM")
    s = await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=pr.query_id, id="r1", random_id=206)
    check("prepared message can be sent", [u for u in s.updates if u._ == "updateNewMessage"][0].message.message == "Cat #1")

    # ---------------- attach menu / web views ----------------
    check("getAttachMenuBot without web app", err_of(await call(ca, "messages.getAttachMenuBot", bot=iuser(bot))) == "BOT_INVALID")
    check("toggleBotInAttachMenu without web app", err_of(await call(ca, "messages.toggleBotInAttachMenu", bot=iuser(bot), enabled=True)) == "BOT_INVALID")
    check("requestSimpleWebView without web app", err_of(await call(ca, "messages.requestSimpleWebView", bot=iuser(bot), platform="android")) == "BOT_INVALID")
    mse.register_web_app(bot["id"], "https://app.example.org/game", "Game")
    ab = await call(ca, "messages.getAttachMenuBot", bot=iuser(bot))
    check("getAttachMenuBot inactive", ab._ == "attachMenuBotsBot" and ab.bot.inactive and ab.bot.short_name == "Game" and ab.bot.bot_id == bot["id"])
    check("toggleBotInAttachMenu enable", is_true(await call(ca, "messages.toggleBotInAttachMenu", bot=iuser(bot), enabled=True, write_allowed=True)))
    check("getAttachMenuBot active", not A(await call(ca, "messages.getAttachMenuBot", bot=iuser(bot)), "bot").inactive)
    lst = await call(ca, "messages.getAttachMenuBots", hash=0)
    check("getAttachMenuBots lists enabled bot", lst._ == "attachMenuBots" and [b.bot_id for b in lst.bots] == [bot["id"]])
    check("toggleBotInAttachMenu disable", is_true(await call(ca, "messages.toggleBotInAttachMenu", bot=iuser(bot), enabled=False)))
    check("getAttachMenuBots empty again", (await call(ca, "messages.getAttachMenuBots", hash=0)).bots == [])

    def parse_init(url):
        frag = dict(x.split("=", 1) for x in url.split("#", 1)[1].split("&"))
        from urllib.parse import unquote, parse_qsl
        return dict(parse_qsl(unquote(frag["tgWebAppData"]), keep_blank_values=True)), frag

    def verify(fields):
        import hashlib, hmac
        h = fields.pop("hash")
        check_s = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        return hmac.new(secret, check_s.encode(), hashlib.sha256).hexdigest() == h

    sw = await call(ca, "messages.requestSimpleWebView", bot=iuser(bot), platform="android", start_param="s1")
    fields, frag = parse_init(sw.url)
    check("requestSimpleWebView url + signed initData", sw._ == "webViewResultUrl" and sw.url.startswith("https://app.example.org/game#") and verify(dict(fields)) and frag["tgWebAppPlatform"] == "android")
    check("requestSimpleWebView explicit url", (await call(ca, "messages.requestSimpleWebView", bot=iuser(bot), platform="ios", url="https://other.example.org/x")).url.startswith("https://other.example.org/x#"))
    check("requestSimpleWebView http url rejected", err_of(await call(ca, "messages.requestSimpleWebView", bot=iuser(bot), platform="ios", url="http://x.org")) == "URL_INVALID")
    wv = await call(ca, "messages.requestWebView", peer=ip(bot), bot=iuser(bot), platform="android")
    fields, _ = parse_init(wv.url)
    check("requestWebView query_id + signed initData", wv.query_id and fields["query_id"].startswith("AAH") and verify(dict(fields)))
    check("prolongWebView", is_true(await call(ca, "messages.prolongWebView", peer=ip(bot), bot=iuser(bot), query_id=wv.query_id)))
    check("prolongWebView foreign user", err_of(await call(cb, "messages.prolongWebView", peer=ip(bot), bot=iuser(bot), query_id=wv.query_id)) == "QUERY_ID_INVALID")
    check("prolongWebView bad query", err_of(await call(ca, "messages.prolongWebView", peer=ip(bot), bot=iuser(bot), query_id=7)) == "QUERY_ID_INVALID")

    # ---------------- transcription ----------------
    ogg = db.add_media_file("document", alice["id"], "audio/ogg", b"OggS-fake", attributes=[{"_": "documentAttributeAudio", "voice": True, "duration": 2}])
    vm = db.send_message(alice["id"], bob["id"], "", media={"t": "document", "id": ogg["id"]}, media_kind="voice")
    tm = db.send_message(alice["id"], bob["id"], "just text")
    check("transcribeAudio non-voice", err_of(await call(ca, "messages.transcribeAudio", peer=ip(bob), msg_id=tm["id"])) == "MSG_ID_INVALID")
    check("transcribeAudio no engine", err_of(await call(ca, "messages.transcribeAudio", peer=ip(bob), msg_id=vm["id"])) == "TRANSCRIPTION_UNAVAILABLE")
    mse.TRANSCRIBER = lambda data, mime: f"heard {len(data)} bytes {mime}"
    r = await call(cb, "messages.transcribeAudio", peer=ip(alice), msg_id=vm["id"])
    check("transcribeAudio with engine", r._ == "messages.transcribedAudio" and r.text == "heard 9 bytes audio/ogg" and r.transcription_id)
    check("transcribeAudio cached", (await call(ca, "messages.transcribeAudio", peer=ip(bob), msg_id=vm["id"])).transcription_id == r.transcription_id)
    check("rateTranscribedAudio", is_true(await call(cb, "messages.rateTranscribedAudio", peer=ip(alice), msg_id=vm["id"], transcription_id=r.transcription_id, good=True)))
    check("rateTranscribedAudio bad id", err_of(await call(cb, "messages.rateTranscribedAudio", peer=ip(alice), msg_id=vm["id"], transcription_id=5, good=False)) == "TRANSCRIPTION_ID_INVALID")
    mse.TRANSCRIBER = None

    # ---------------- translation ----------------
    T = lambda s: {"_": "textWithEntities", "text": s, "entities": []}
    check("translateText no engine", err_of(await call(ca, "messages.translateText", to_lang="de", text=[T("hello")])) == "TRANSLATION_UNAVAILABLE")
    mse.TRANSLATOR = lambda text, lang: f"[{lang}] {text}"
    r = await call(ca, "messages.translateText", to_lang="de", text=[T("hello"), T("world")])
    check("translateText text", r._ == "messages.translateResult" and [x.text for x in r.result] == ["[de] hello", "[de] world"])
    r = await call(ca, "messages.translateText", to_lang="fr", peer=ip(bob), id=[tm["id"]])
    check("translateText messages", r.result[0].text == "[fr] just text")
    check("translateText bad lang", err_of(await call(ca, "messages.translateText", to_lang="x!", text=[T("a")])) == "TO_LANG_INVALID")
    check("translateText empty", err_of(await call(ca, "messages.translateText", to_lang="de", text=[T("  ")])) == "INPUT_TEXT_EMPTY")
    check("translateText nothing", err_of(await call(ca, "messages.translateText", to_lang="de")) == "INPUT_TEXT_EMPTY")
    check("translateText too long", err_of(await call(ca, "messages.translateText", to_lang="de", text=[T("a" * 5000)])) == "INPUT_TEXT_TOO_LONG")
    check("translateText foreign message", err_of(await call(ca, "messages.translateText", to_lang="de", peer=ip(bot), id=[tm["id"]])) == "MSG_ID_INVALID")
    mse.TRANSLATOR = None

    # ---------------- searchCustomEmoji / report sponsored ----------------
    conn = db.get_conn()
    conn.execute("INSERT INTO sticker_sets (id, access_hash, short_name, title, kind, date) VALUES (900, 1, 'emo', 'Emo', 'emojis', 1)")
    conn.execute("INSERT INTO sticker_set_items (set_id, document_id, position, emoji, keywords) VALUES (900, 5001, 0, '\U0001F600', 'smile grin')")
    conn.execute("INSERT INTO sticker_set_items (set_id, document_id, position, emoji, keywords) VALUES (900, 5002, 1, '\U0001F622', 'cry')")
    conn.commit()
    r = await call(ca, "messages.searchCustomEmoji", emoticon="\U0001F600", hash=0)
    check("searchCustomEmoji by emoji", r._ == "emojiList" and r.document_id == [5001])
    check("searchCustomEmoji by keyword", (await call(ca, "messages.searchCustomEmoji", emoticon="cry", hash=0)).document_id == [5002])
    h_cry = (await call(ca, "messages.searchCustomEmoji", emoticon="cry", hash=0)).hash
    check("searchCustomEmoji not modified", (await call(ca, "messages.searchCustomEmoji", emoticon="cry", hash=h_cry))._ == "emojiListNotModified")
    check("searchCustomEmoji nothing", (await call(ca, "messages.searchCustomEmoji", emoticon="zzz", hash=0)).document_id == [])
    check("reportSponsoredMessage", (await call(ca, "messages.reportSponsoredMessage", random_id=b"abc", option=b""))._ == "channels.sponsoredMessageReportResultReported")
    check("reportSponsoredMessage empty id", err_of(await call(ca, "messages.reportSponsoredMessage", random_id=b"", option=b"")) == "RANDOM_ID_INVALID")

    # ---------------- history import ----------------
    wa = ("12/31/20, 10:15 PM - Messages are end-to-end encrypted.\n"
          "12/31/20, 10:16 PM - Ann: Happy new year\n"
          "12/31/20, 10:17 PM - Bob: and you!\nsecond line\n"
          "1/2/21, 9:00 AM - Ann: IMG-1.jpg (file attached)\n")
    check("checkHistoryImport pm", (await call(ca, "messages.checkHistoryImport", import_head=wa)).pm is True)
    grp = wa + "1/3/21, 9:00 AM - Cid: hi\n1/3/21, 9:01 AM - Ann created group “Friends”\n"
    gr = await call(ca, "messages.checkHistoryImport", import_head=grp)
    check("checkHistoryImport group + title", gr.group is True and gr.title == "Friends")
    check("checkHistoryImport garbage", err_of(await call(ca, "messages.checkHistoryImport", import_head="hello there")) == "IMPORT_FILE_INVALID")
    check("checkHistoryImportPeer", "Bob" in (await call(ca, "messages.checkHistoryImportPeer", peer=ip(bob))).confirm_text)
    check("checkHistoryImportPeer self", err_of(await call(ca, "messages.checkHistoryImportPeer", peer={"_": "inputPeerSelf"})) == "PEER_ID_INVALID")
    check("checkHistoryImportPeer bot", err_of(await call(ca, "messages.checkHistoryImportPeer", peer=ip(bot))) == "PEER_ID_INVALID")

    def upload(data: bytes, fid: int):
        db.save_file_part(fid, 0, data)
        return {"_": "inputFile", "id": fid, "parts": 1, "name": "chat.txt", "md5_checksum": ""}

    check("initHistoryImport garbage", err_of(await call(ca, "messages.initHistoryImport", peer=ip(bob), file=upload(b"nothing here", 11), media_count=0)) == "IMPORT_FILE_INVALID")
    hi = await call(ca, "messages.initHistoryImport", peer=ip(bob), file=upload(wa.encode(), 12), media_count=1)
    check("initHistoryImport", hi._ == "messages.historyImport" and hi.id)
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (8, 6), (200, 10, 10)).save(buf, "JPEG")
    pf = {"_": "inputFile", "id": 13, "parts": 1, "name": "IMG-1.jpg", "md5_checksum": ""}
    db.save_file_part(13, 0, buf.getvalue())
    check("uploadImportedMedia bad import id", err_of(await call(ca, "messages.uploadImportedMedia", peer=ip(bob), import_id=1, file_name="IMG-1.jpg", media={"_": "inputMediaUploadedPhoto", "file": pf})) == "IMPORT_ID_INVALID")
    check("uploadImportedMedia bad media", err_of(await call(ca, "messages.uploadImportedMedia", peer=ip(bob), import_id=hi.id, file_name="IMG-1.jpg", media={"_": "inputMediaGeoPoint", "geo_point": {"_": "inputGeoPointEmpty"}})) == "MEDIA_INVALID")
    um = await call(ca, "messages.uploadImportedMedia", peer=ip(bob), import_id=hi.id, file_name="IMG-1.jpg", media={"_": "inputMediaUploadedPhoto", "file": pf})
    check("uploadImportedMedia", um._ == "messageMediaPhoto")
    check("startHistoryImport wrong peer", err_of(await call(ca, "messages.startHistoryImport", peer=ip(bot), import_id=hi.id)) == "PEER_ID_INVALID")
    check("startHistoryImport foreign user", err_of(await call(cb, "messages.startHistoryImport", peer=ip(alice), import_id=hi.id)) == "IMPORT_ID_INVALID")
    check("startHistoryImport", is_true(await call(ca, "messages.startHistoryImport", peer=ip(bob), import_id=hi.id)))
    check("startHistoryImport twice", err_of(await call(ca, "messages.startHistoryImport", peer=ip(bob), import_id=hi.id)) == "IMPORT_ID_INVALID")
    H = dict(peer=ip(bob), offset_id=0, offset_date=0, add_offset=0, limit=100, max_id=0, min_id=0, hash=0)
    hist = [m for m in (await call(ca, "messages.getHistory", **H)).messages if m.message.startswith(("Ann", "Bob"))]
    hist.sort(key=lambda m: m.id)
    check("history imported with names, multiline and original order", [m.message for m in hist] == ["Ann: Happy new year", "Bob: and you!\nsecond line", "Ann:"])
    import calendar
    check("import keeps original dates", hist[0].date == calendar.timegm((2020, 12, 31, 22, 16, 0)))
    check("import attaches uploaded media", hist[-1].media is not None and hist[-1].media._ == "messageMediaPhoto")


    # ---------------- history import into a broadcast channel ----------------
    def ichan(c):
        return {"_": "inputChannel", "channel_id": c["id"], "access_hash": c.get("access_hash", 0)}
    def ipchan(c):
        return {"_": "inputPeerChannel", "channel_id": c["id"], "access_hash": c.get("access_hash", 0)}
    chr_ = await call(ca, "channels.createChannel", broadcast=True, title="Archive", about="")
    CH = db.get_chat(chr_.chats[0].id)
    await call(ca, "channels.inviteToChannel", channel=ichan(CH), users=[iuser(bob)])
    pushed.clear()
    hi2 = await call(ca, "messages.initHistoryImport", peer=ipchan(CH), file=upload(wa.encode(), 22), media_count=0)
    check("channel: initHistoryImport", hi2._ == "messages.historyImport")
    r2 = await call(ca, "messages.startHistoryImport", peer=ipchan(CH), import_id=hi2.id)
    check("channel: startHistoryImport ok", is_true(r2))
    await asyncio.sleep(0.2)
    got = [u for u in pushed_updates(bob["id"], "updateNewChannelMessage")]
    check("channel: member receives imported messages", len(got) >= 3)
    check("channel: imported are channel posts", all(getattr(u.message, "post", False) for u in got))
    hist2 = (await call(cb, "channels.getMessages", channel=ichan(CH), id=[{"_": "inputMessageID", "id": i} for i in range(1, 200)]))
    own = [u for o in getattr(ca, "sent", []) for u in (A(o, "updates", None) or [])]
    check("channel: importer's own connection gets the messages", sum(u._ == "updateNewChannelMessage" for u in own) >= 3)
    done = [u for u in pushed_updates(alice["id"], "updateChannelUserTyping") if u.action._ == "sendMessageHistoryImportAction"]
    check("channel: import progress 100 sent to importer", done and done[-1].action.progress == 100 and done[-1].channel_id == CH["id"] and done[-1].from_id.user_id == alice["id"])
    check("channel: no progress leaked to other members", not pushed_updates(bob["id"], "updateChannelUserTyping"))
    # private chat gets the same finish marker
    hi3 = await call(ca, "messages.initHistoryImport", peer=ip(bob), file=upload(wa.encode(), 23), media_count=0)
    pushed.clear()
    check("user: startHistoryImport", is_true(await call(ca, "messages.startHistoryImport", peer=ip(bob), import_id=hi3.id)))
    done = [u for u in pushed_updates(alice["id"], "updateUserTyping") if u.action._ == "sendMessageHistoryImportAction"]
    check("user: import progress 100 sent to importer", done and done[-1].action.progress == 100 and done[-1].user_id == bob["id"])

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
