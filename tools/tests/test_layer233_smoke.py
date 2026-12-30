"""TL layer 233: overlay integrity, wire round-trips, old-layer fallbacks, real widget handlers. Run: python3 tools/run_tests.py layer233"""
import asyncio
import re
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from velkryn.tl import TL  # noqa: E402
from velkryn.tl.generated import LAYER_VARIANTS, LAYER_NEW_NAMES, MAP  # noqa: E402
from velkryn.tl.layers import effective_layer, encode_layer, updates_for_layer  # noqa: E402

fails = []


def check(name, ok):
    print(f"[{'OK  ' if ok else 'FAIL'}] {name}")
    if not ok:
        fails.append(name)


tl = (ROOT / "tools/resources/layer233.tl").read_text(encoding="utf-8")
names = [m.group(1) for m in (re.match(r"^(\S+?)#", l) for l in tl.splitlines()) if m]
reg = set(LAYER_NEW_NAMES[233]) | set(LAYER_VARIANTS[233])
check("layer233.tl has 28 definitions, all registered", len(names) == 28 and all(n in reg for n in names))
check("effective_layer", effective_layer(233) == 233 and effective_layer(250) == 233 and effective_layer(232) == 232)
full = (ROOT / "api_layer_233.tl").read_text(encoding="utf-8")
ids = {m.group(1): int(m.group(2), 16) for m in (re.match(r"^(\S+?)#([0-9a-f]+)", l) for l in full.splitlines()) if m}
check("every 233 id of the delta is known", all(ids[n] in MAP for n in names))
check("channel / user carry the new sidebar flags", "forum_sidebar" in MAP[0x7ad15240]["params"] and "bot_forum_sidebar" in MAP[0xb1b8cc83]["params"])

import velkryn.db as db  # noqa: E402
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer233_smoke_test.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
import velkryn.methods.messages.layer233 as l233  # noqa: E402
import velkryn.methods.messages.messages_extra as mse  # noqa: E402
import velkryn.methods.messages.messages_final as msf  # noqa: E402

# ---- wire round trips
w = TL.from_dict({"_": "messageMediaWidget", "can_query": True, "width": 300, "height": 200, "payload": b"<b>hi</b>", "public_data": "x", "public_data_hash": 5, "widget_id": 9})
with encode_layer(233):
    raw = TL.encode(w)
from io import BytesIO  # noqa: E402
back = TL.decode(BytesIO(raw))
check("messageMediaWidget round trip", back._ == "messageMediaWidget" and back.payload == b"<b>hi</b>" and back.widget_id == 9 and back.can_query)
with encode_layer(232):
    old = TL.decode(BytesIO(TL.encode(w)))
check("232 client gets messageMediaUnsupported", old._ == "messageMediaUnsupported")
bm = TL.from_dict({"_": "botInlineMessageWidget", "width": 1, "height": 1, "payload": b"x", "message": "hello"})
with encode_layer(228):
    old = TL.decode(BytesIO(TL.encode(bm)))
check("old client gets a text inline result", old._ == "botInlineMessageText" and old.message == "hello")
u = TL.from_dict({"_": "updateEditForumTopic", "peer": TL.from_dict({"_": "peerChannel", "channel_id": 5}), "topic_id": 3, "title": "T", "closed": True})
check("updateEditForumTopic kept for 233, dropped for 232", len(updates_for_layer([u], 233)) == 1 and updates_for_layer([u], 232) == [])
with encode_layer(233):
    q = TL.decode(BytesIO(TL.encode(TL.from_dict({"_": "updateBotWidgetQuery", "query_id": 1, "query_type": TL.from_dict({"_": "widgetQueryTypeData", "with_wallet": True}),
          "user_id": 2, "peer": TL.from_dict({"_": "peerUser", "user_id": 2}), "msg_id": 3, "chat_instance": 4, "chat_type": "private", "data": b"d"}))))
check("updateBotWidgetQuery round trip", q.query_type._ == "widgetQueryTypeData" and q.query_type.with_wallet and q.chat_type == "private")
tf = TL.decode(BytesIO(TL.encode(TL.from_dict({"_": "channels.toggleForum_L233", "channel": TL.from_dict({"_": "inputChannelEmpty"}), "enabled": True, "tabs": True, "sidebar": True}))))
check("toggleForum(sidebar) decodes to the canonical name", tf._ == "channels.toggleForum" and tf.sidebar is True)

# ---- handlers
c = db.get_conn()
c.executescript("CREATE TABLE IF NOT EXISTS inline_queries (query_id INTEGER PRIMARY KEY, bot_id INTEGER);")
CHAINS = {}
N = lambda **kw: types.SimpleNamespace(**kw)
pilt = types.SimpleNamespace(on_message=lambda n: (lambda f: CHAINS.setdefault(n, []).append(f) or f), handlers=CHAINS)
USERS = {7: {"id": 7, "first_name": "bot", "bot": True}, 8: {"id": 8, "first_name": "bob"}}
cur = {"id": 8}
resolvers, renderers = {}, []
helpers = types.SimpleNamespace(current_user=lambda cl: USERS[cur["id"]], AUTH_KEY_UNREGISTERED="unauth",
                                resolve_input_peer=lambda p, me: ("user", USERS[7 if me["id"] == 8 else 8]), build_updates=lambda *a: {"_": "updates"},
                                media_resolvers=resolvers, media_renderers=renderers)
l233.register(pilt, helpers)
call = lambda n, **kw: asyncio.run(CHAINS[n][0](None, types.SimpleNamespace(obj=N(**kw)), 0))
check("media resolvers registered", "inputMediaWidget" in resolvers and "inputMediaWidgetId" in resolvers and renderers)

cur["id"] = 8
md, kind, err = resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="<p>", width=100, height=50, allow_queries=True, shared_widget=True), USERS[8])
check("a user cannot post a widget directly", md is None and err["error_message"] == "WIDGET_FORBIDDEN")
USERS[7]["bot"] = True
md, kind, err = resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="<p>", width=100, height=50, allow_queries=True, shared_widget=True, public_data="p1", chat_data="c1"), USERS[7])
check("bot posts a shared widget", err is None and kind == "widget" and md["copy"] is False and md.get("chat_data") == "c1")
wid = md["wid"]
check("size / html validated", resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="<p>", width=0, height=5), USERS[7])[2]["error_message"] == "WIDGET_SIZE_INVALID"
      and resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="", width=5, height=5), USERS[7])[2]["error_message"] == "WIDGET_HTML_INVALID")
md2, _, err = resolvers["inputMediaWidgetId"](N(_="inputMediaWidgetId", widget_id=wid, chat_data="c2"), USERS[7])
check("shared widget can be reposted as a copy", err is None and md2["copy"] is True and md2["chat_data"] == "c2")
USERS[9] = {"id": 9, "first_name": "other", "bot": True}
check("another bot cannot reuse a foreign shared widget id", resolvers["inputMediaWidgetId"](N(_="inputMediaWidgetId", widget_id=wid), USERS[9])[2]["error_message"] == "WIDGET_ID_INVALID")
a, _, _ = resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="<i>", width=5, height=5), USERS[7])
b, _, _ = resolvers["inputMediaWidget"](N(_="inputMediaWidget", html="<i>", width=5, height=5), USERS[7])
check("identical private widgets are deduplicated", a["wid"] == b["wid"])
l233.MAX_SHARED_PER_BOT = 2
errs = [resolvers["inputMediaWidget"](N(_="inputMediaWidget", html=f"<s{i}>", width=5, height=5, shared_widget=True), USERS[7])[2] for i in range(3)]
check("shared-widget quota per bot", errs[-1] and errs[-1]["error_message"] == "WIDGET_LIMIT_EXCEEDED")
l233.MAX_SHARED_PER_BOT = 1000
check("unknown widget id rejected", resolvers["inputMediaWidgetId"](N(_="inputMediaWidgetId", widget_id=1), USERS[7])[2]["error_message"] == "WIDGET_ID_INVALID")
t = renderers[0](md, {"id": 1}, 8)
check("rendered messageMediaWidget", t._ == "messageMediaWidget" and t.payload == b"<p>" and t.widget_id == wid and t.can_query and t.background_query and t.public_data == "p1")
check("copy flag rendered", renderers[0](md2, {"id": 2}, 8).is_copy)

ROW = {"id": 11, "from_user_id": 7, "to_user_id": 8, "media_kind": "widget", "media": __import__("json").dumps(md), "text": "", "entities": None}
db.get_user = lambda i: USERS.get(i)
db.get_message = lambda i: dict(ROW) if i == 11 else None
msf._visible_in_peer = lambda *a: True
mse._is_bot = lambda u: bool(u and u.get("bot"))
mse._has_sessions = lambda uid: True
pushed = []


async def fake_push(uid, me, ups):
    pushed.append((uid, ups))
mse._push_to = fake_push
msf.inline_msg_id = lambda mid: None


async def flow(copy=False):
    if copy:
        ROW["media"] = __import__("json").dumps(md2)
    q = asyncio.ensure_future(CHAINS["messages.getBotWidgetQueryAnswer"][0](None, types.SimpleNamespace(obj=N(
        peer=N(_="inputPeerUser"), msg_id=11, query_type=N(_="widgetQueryTypeData", with_wallet=False), data=b"ping")), 0))
    await asyncio.sleep(0.05)
    upd = pushed[-1][1][0]
    cur["id"] = 7
    r = await CHAINS["messages.setBotWidgetQueryAnswer"][0](None, types.SimpleNamespace(obj=N(query_id=upd.query_id, result="pong")), 0)
    cur["id"] = 8
    return upd, r, await q


upd, r, ans = asyncio.run(flow())
check("bot receives updateBotWidgetQuery", upd._ == "updateBotWidgetQuery" and upd.data == b"ping" and upd.msg_id == 11 and upd.widget_id == wid and upd.chat_type == "private")
check("answer delivered", r["_"] == "boolTrue" and ans["_"] == "messages.botWidgetQueryAnswer" and ans["result"] == "pong")
upd, r, ans = asyncio.run(flow(copy=True))
check("copy sends updateBotWidgetCopyQuery", upd._ == "updateBotWidgetCopyQuery" and upd.widget_id == wid and ans["result"] == "pong")
ROW["media"] = __import__("json").dumps(md)
cur["id"] = 7
check("answer of a stranger query rejected", call("messages.setBotWidgetQueryAnswer", query_id=1, result="x")["error_message"] == "QUERY_ID_INVALID")
cur["id"] = 8

# ---- public data
cur["id"] = 8
pd = call("messages.getWidgetPublicData", peer=N(_="inputPeerUser"), msg_id=11, hash=0)
check("public data returned", pd["_"] == "messages.widgetPublicData" and pd["data"] == "p1" and pd["period"] > 0)
check("hash match -> notModified", call("messages.getWidgetPublicData", peer=N(_="inputPeerUser"), msg_id=11, hash=pd["hash"])["_"] == "messages.widgetPublicDataNotModified")
cur["id"] = 7
check("editWidgetData", call("messages.editWidgetData", widget_id=wid, public_data="p2", cache_time=60)["_"] == "boolTrue")
cur["id"] = 8
check("editWidgetData by a non-bot rejected", call("messages.editWidgetData", widget_id=wid, public_data="p3")["error_message"] == "USER_BOT_REQUIRED")
USERS[9] = {"id": 9, "first_name": "other", "bot": True}
cur["id"] = 9
check("editWidgetData of another bot's widget rejected", call("messages.editWidgetData", widget_id=wid, public_data="p3")["error_message"] == "WIDGET_ID_INVALID")
cur["id"] = 8
ROW["media"] = __import__("json").dumps({k: v for k, v in md.items() if k != "public_data"})
pd2 = call("messages.getWidgetPublicData", peer=N(_="inputPeerUser"), msg_id=11, hash=pd["hash"])
check("new public data after editWidgetData (period 60)", pd2["data"] == "p2" and pd2["period"] == 60)
cur["id"] = 7
check("editMessageWidgetData needs data", call("messages.editMessageWidgetData", peer=N(_="inputPeerUser"), id=11)["error_message"] == "WIDGET_DATA_EMPTY")

# ---- transcription
cur["id"] = 8
check("langs", "en" in call("messages.getTranscriptionLangs", peer=None)["data"])
mse.TRANSCRIBER = None
import os  # noqa: E402
os.environ.pop("VELKRYN_TRANSCRIBE_CMD", None)
db.save_file_part = getattr(db, "save_file_part", None)
c.executescript('CREATE TABLE IF NOT EXISTS file_parts (file_id INTEGER, part INTEGER, data BLOB, created_at INTEGER, PRIMARY KEY (file_id, part)); CREATE TABLE IF NOT EXISTS file_part_meta (file_id INTEGER PRIMARY KEY, owner_id INTEGER DEFAULT 0);')
c.execute("INSERT OR REPLACE INTO file_parts (file_id, part, data, created_at) VALUES (5, 0, ?, 0)", (b"\x00" * 100,))
c.commit()
check("no engine -> TRANSCRIPTION_UNAVAILABLE", call("messages.transcribeAudioFile", file=N(_="inputFile", id=5, name="a.ogg"))["error_message"] == "TRANSCRIPTION_UNAVAILABLE")
mse.TRANSCRIBER = lambda data, mime: f"heard {len(data)} bytes {mime}"
c.execute("INSERT OR REPLACE INTO file_parts (file_id, part, data, created_at) VALUES (6, 0, ?, 0)", (b"\x00" * 100,))
c.commit()
r = call("messages.transcribeAudioFile", file=N(_="inputFile", id=6, name="a.mp3"))
check("transcribed", r["_"] == "messages.transcribedAudio" and r["text"] == "heard 100 bytes audio/mpeg" and r["transcription_id"])
c.execute("INSERT OR REPLACE INTO file_part_meta (file_id, owner_id) VALUES (6, 99)")
c.execute("INSERT OR REPLACE INTO file_parts (file_id, part, data, created_at) VALUES (6, 0, ?, 0)", (b"\x00" * 10,))
c.commit()
check("foreign upload cannot be transcribed", call("messages.transcribeAudioFile", file=N(_="inputFile", id=6, name="a.mp3"))["error_message"] == "FILE_PARTS_INVALID")
check("missing file rejected", call("messages.transcribeAudioFile", file=N(_="inputFile", id=99, name="a.ogg"))["error_message"] == "FILE_PARTS_INVALID")

print("FAILED" if fails else "ALL OK")
sys.exit(1 if fails else 0)
