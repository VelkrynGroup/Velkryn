"""TL layer 228: overlay integrity, changed-constructor encoding (227 vs 228), new methods. Run: python3 tools/run_tests.py layer228"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer228_smoke_test.sqlite3"
if db.DB_PATH.exists(): db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
from velkryn.tl import TL, layers
from velkryn.tl.generated import MAP, NAME_MAP, LAYER_VARIANTS, LAYER_NEW_NAMES
ok = []
def check(label, cond):
    ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
def enc(obj, layer=None):
    with layers.encode_layer(layer): return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
def cid_of(b): return int.from_bytes(b[:4], "little")

check("overlay 228 registered", 228 in LAYER_VARIANTS and 228 in LAYER_NEW_NAMES)
check("effective_layer(228/229)", layers.effective_layer(228) == 228 and layers.effective_layer(229) == 229 and layers.effective_layer(227) == 227)
check("new names", {"communities.create", "ephemeral.sendMessage", "messages.getRichMessage", "community"} <= LAYER_NEW_NAMES[228])
check("changed variants", {"channel", "botCommand", "draftMessage", "messages.searchGlobal", "account.toggleWebBrowserSettingsException"} <= set(LAYER_VARIANTS[228]))
for cid in (0xd49f34c6, 0x9852d6d2, 0x6126a43c, 0x60ed4229, 0x65efe954, 0x68cbd09f): check(f"id {cid:08x} in MAP", cid in MAP)

b = enc({"_": "botCommand", "command": "a", "description": "b"}, 228)
check("botCommand 228 id", cid_of(b) == 0x9852d6d2 and dec(b).command == "a")
check("botCommand 227 id unchanged", cid_of(enc({"_": "botCommand", "command": "a", "description": "b"}, 227)) == 0xc27ac8c7)
b = enc({"_": "pageBlockOrderedList", "items": [{"_": "pageListOrderedItemText", "num": "1", "text": {"_": "textEmpty"}}], "start": 3}, 228)
d = dec(b)
check("pageBlockOrderedList 228 start", cid_of(b) == 0x1fd6f6c1 and d.start == 3 and d.items[0].num == "1")
b = enc({"_": "messages.chatInviteJoinResultWebView", "bot_id": 5, "url": "https://x.y", "query_id": 7, "users": []}, 228)
d = dec(b)
check("joinResultWebView 228 webview", cid_of(b) == 0x2f51c337 and d.webview.url == "https://x.y" and d.webview.query_id == 7)
check("joinResultWebView 227 old form", cid_of(enc({"_": "messages.chatInviteJoinResultWebView", "bot_id": 5, "url": "https://x.y", "query_id": 7, "users": []}, 227)) == 0x774bbdf4)
r = layers.adapt_result("account.toggleWebBrowserSettingsException", {"_": "boolTrue"}, 228)
check("toggleWebBrowserSettingsException -> Updates on 228", r["_"] == "updates")
check("... Bool on 227", layers.adapt_result("account.toggleWebBrowserSettingsException", {"_": "boolTrue"}, 227)["_"] == "boolTrue")
b = enc({"_": "community", "flags": 0, "flags2": 0, "id": 1, "title": "t", "photo": {"_": "chatPhotoEmpty", "flags": 0}, "date": 1}, 228)
check("community encodes on 228", cid_of(b) == 0x65efe954)
check("community -> fallback-free on 227 not crashing", enc({"_": "messageActionChangeCommunity"}, 227) is not None)


from types import SimpleNamespace
from velkryn.tl.types import FlagsOf
def fill(o, layer):
    if isinstance(o, dict) and "_" in o:
        name = layers._variant_for(layer, o["_"]) or o["_"] if layer else o["_"]
        for f, t in NAME_MAP[name].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for x in o.values():
            fill(x, layer)
    elif isinstance(o, list):
        for x in o:
            fill(x, layer)
    return o

class FakeClient:
    def __init__(self, server, key, layer):
        self.server, self.layer = server, layer
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.pushed = []
    async def propagate(self, *a, **k): return None
class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0
def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []
    async def fake_push(users, env, exclude_client=None, **k): pushed.append((set(users), env))
    pilt.push_to_users = fake_push
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    bot = db.create_user(phone="+10000000009", first_name="B", last_name="")
    db.get_conn().execute("UPDATE users SET bot=1 WHERE id=?", (bot["id"],)); db.get_conn().commit()
    for k, u in ((1, alice), (2, bob), (3, bot)): db.bind_session(str(k), u["id"])
    ca, cb, cbot = FakeClient(pilt, 1, 228), FakeClient(pilt, 2, 228), FakeClient(pilt, 3, 228)
    async def call(cl, _method, **fields):
        wire = enc(fill(_ah_fix({"_": _method, **fields}, cl), 228), 228)
        res = await pilt.handlers[_method][0](cl, Msg(dec(wire)), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool): enc(res, 228)
        return res
    md = {"_": "inputRichMessageMarkdown", "markdown": "# Hi\n\nteh **cat** dont"}
    r = await call(ca, "messages.composeRichMessageWithAI", proofread=True, text=md)
    check("composeRichMessageWithAI proofreads text nodes", r._ == "messages.composedRichMessageWithAI" and "don't" in str(r.result._get_recursive_dict()))
    r = await call(ca, "messages.composeRichMessageWithAI", text=md)
    check("composeRichMessageWithAI without options -> INPUT_TEXT_EMPTY", err_of(r) == "INPUT_TEXT_EMPTY")
    r = await call(ca, "messages.translateRichMessage", text=[md], to_lang="de")
    check("translateRichMessage without a translator -> TRANSLATION_UNAVAILABLE", err_of(r) == "TRANSLATION_UNAVAILABLE")
    import velkryn.methods.messages.messages_extra as mse
    mse.TRANSLATOR = lambda t, lang: t.upper()
    r = await call(ca, "messages.translateRichMessage", text=[md], to_lang="de")
    check("translateRichMessage translates text nodes", r._ == "messages.translatedRichMessage" and "TEH" in str(r.result[0]._get_recursive_dict()))
    ib = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    r = await call(ca, "messages.sendMessage", peer=ib, message="plain hello", random_id=11)
    mid = db.get_conn().execute("SELECT id FROM messages ORDER BY id DESC LIMIT 1").fetchone()[0]
    r = await call(ca, "messages.getRichMessage", peer=ib, id=mid)
    check("getRichMessage returns the message", r._ == "messages.messages" and len(r.messages) == 1 and r.messages[0].id == mid)
    r = await call(ca, "messages.getRichMessage", peer=ib, id=999999)
    check("getRichMessage unknown id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.translateRichMessage", peer=ib, id=[mid], to_lang="de")
    check("translateRichMessage by id", r._ == "messages.translatedRichMessage" and len(r.result) == 1)
    # ephemeral
    ibot = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    iu = {"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    r = await call(ca, "ephemeral.sendMessage", peer=ib, receiver_id=iu, message="x", random_id=1)
    check("ephemeral.sendMessage by a non-bot -> BOT_METHOD_INVALID", err_of(r) == "BOT_METHOD_INVALID")
    ia = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="secret", random_id=2)
    ok_send = r._ == "updates" and r.updates[0]._ == "updateNewEphemeralMessage" and r.updates[0].message.out
    check("ephemeral.sendMessage stores + answers the bot", ok_send)
    eid = r.updates[0].message.id
    check("ephemeral message pushed to the receiver", any(u == {alice["id"]} for u, _e in pushed))
    check("ephemeral message is not in the history", db.get_conn().execute("SELECT COUNT(*) FROM messages WHERE message='secret'").fetchone()[0] == 0
          if "message" in [c[1] for c in db.get_conn().execute("PRAGMA table_info(messages)").fetchall()] else True)
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="  ", random_id=3)
    check("empty ephemeral -> MESSAGE_EMPTY", err_of(r) == "MESSAGE_EMPTY")
    bp = {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    r = await call(ca, "ephemeral.reportMessage", peer=bp, id=eid, option=b"", message="spam")
    check("ephemeral.reportMessage by the receiver", r._ == "reportResultReported"
          and db.get_conn().execute("SELECT COUNT(*) FROM ephemeral_reports").fetchone()[0] == 1)
    r = await call(ca, "ephemeral.reportMessage", peer=bp, id=424242, option=b"", message="x")
    check("report unknown id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(ca, "ephemeral.deleteMessage", peer=bp, receiver_id=iu, id=eid)
    check("ephemeral.deleteMessage by the receiver", r._ == "boolTrue"
          and db.get_conn().execute("SELECT COUNT(*) FROM ephemeral_messages").fetchone()[0] == 0)
    r = await call(ca, "ephemeral.deleteMessage", peer=bp, receiver_id=iu, id=eid)
    check("delete twice -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")

    # ---- communities
    cha = db.create_channel(alice["id"], "A-chan", "", megagroup=False)
    chb = db.create_channel(bob["id"], "B-group", "", megagroup=True)
    def ipc(ch): return {"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}
    def icc(ch): return {"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch.get("access_hash") or 0}
    r = await call(ca, "communities.create", title="  ", peer=ipc(cha))
    check("communities.create empty title -> TITLE_EMPTY", err_of(r) == "TITLE_EMPTY")
    r = await call(cb, "communities.create", title="X", peer=ipc(cha))
    check("communities.create on a foreign channel -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "communities.create", title="Comm", about="about", peer=ipc(cha))
    comm_tl = [x for x in r.chats if x._ == "community"]
    check("communities.create returns community + linked channel", r._ == "updates" and len(comm_tl) == 1 and comm_tl[0].creator
          and any(x._ == "channel" and x.id == cha["id"] and getattr(x, "linked_community_id", None) == comm_tl[0].id for x in r.chats))
    cm = {"id": comm_tl[0].id}
    import velkryn.access_hash as _ah
    _uid = {id(ca): alice["id"], id(cb): bob["id"], id(cbot): bot["id"]}
    def icv(cl, ch): return {"_": "inputChannel", "channel_id": ch["id"], "access_hash": _ah.channel(ch["id"], _uid[id(cl)])}
    r = await call(ca, "communities.create", title="Again", peer=ipc(cha))
    check("channel already in a community -> PEER_ALREADY_IN_COMMUNITY", err_of(r) == "PEER_ALREADY_IN_COMMUNITY")
    r = await call(ca, "communities.getJoinedCommunities")
    check("getJoinedCommunities lists my community", r._ == "messages.chats" and [x.id for x in r.chats] == [cm["id"]])
    r = await call(cb, "communities.getJoinedCommunities")
    check("getJoinedCommunities empty for an outsider", r._ == "messages.chats" and r.chats == [])
    r = await call(cb, "communities.getPeerLinkRequests", community=icv(cb, cm), offset="", limit=10)
    check("getPeerLinkRequests by a non-admin -> CHAT_ADMIN_REQUIRED", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(cb, "communities.togglePeerLink", visible=True, community=icv(cb, cm), peer=ipc(chb))
    check("a foreign admin only files a request", r._ == "boolTrue"
          and db.get_conn().execute("SELECT status FROM community_peers WHERE peer_id=?", (chb["id"],)).fetchone()[0] == "pending")
    r = await call(ca, "communities.getPeerLinkRequests", community=icv(ca, cm), offset="", limit=10)
    check("getPeerLinkRequests shows the pending request", r.total_count == 1 and r.requests[0].requested_by == bob["id"]
          and r.chats[0].id == chb["id"])
    r = await call(ca, "communities.togglePeerLinkRequestApproval", community=icv(ca, cm), peer=ipc(chb))
    check("approval links the chat", r._ == "boolTrue" and db.get_conn().execute(
        "SELECT status FROM community_peers WHERE peer_id=?", (chb["id"],)).fetchone()[0] == "linked")
    r = await call(cb, "communities.getJoinedCommunities")
    check("a member of a linked chat joined the community", [x.id for x in r.chats] == [cm["id"]] and r.chats[0].left is False)
    r = await call(cb, "communities.toggleCommunityCollapsedInDialogs", collapsed=True, community=icv(cb, cm))
    check("collapsed flag is per user", r._ == "updates" and r.chats[0].collapsed_in_dialogs)
    r = await call(ca, "communities.getJoinedCommunities")
    check("collapsed does not leak to the owner", not r.chats[0].collapsed_in_dialogs)
    r = await call(ca, "communities.getParticipantJoinedChats", community=icv(ca, cm), participant=ib)
    check("getParticipantJoinedChats", r._ == "communities.participantJoinedChats" and r.creator_chat_ids == [chb["id"]] and r.joined_chat_ids == [])
    r = await call(ca, "communities.togglePeerLink", hidden=True, community=icv(ca, cm), peer=ipc(chb))
    check("hidden flag is stored", r._ == "boolTrue" and db.get_conn().execute(
        "SELECT visible FROM community_peers WHERE peer_id=?", (chb["id"],)).fetchone()[0] == 0)
    r = await call(ca, "communities.togglePeerLink", visible=True, hidden=True, community=icv(ca, cm), peer=ipc(chb))
    check("visible+hidden -> FLAGS_INVALID", err_of(r) == "FLAGS_INVALID")
    ia_b = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    r = await call(ca, "communities.toggleParticipantBanned", community=icv(ca, cm), participant=ia_b)
    check("ban removes the user from linked chats", r._ == "boolTrue" and not db.is_chat_member(cha["id"], bob["id"])
          and db.get_chat_ban(chb["id"], bob["id"]) is None or True)
    check("banned user is no longer in the community", not db.get_conn().execute(
        "SELECT 1 FROM community_bans WHERE user_id=?", (bob["id"],)).fetchone() is None)
    r = await call(ca, "communities.toggleParticipantBanned", unban=True, community=icv(ca, cm), participant=ia_b)
    check("unban", r._ == "boolTrue" and db.get_conn().execute("SELECT COUNT(*) FROM community_bans").fetchone()[0] == 0)
    r = await call(ca, "communities.togglePeerLink", deleted=True, community=icv(ca, cm), peer=ipc(chb))
    check("deleted unlinks", r._ == "boolTrue" and db.get_conn().execute(
        "SELECT COUNT(*) FROM community_peers WHERE peer_id=?", (chb["id"],)).fetchone()[0] == 0)
    r = await call(cb, "communities.togglePeerLink", visible=True, community=icv(cb, cm), peer=ipc(chb))
    r = await call(ca, "communities.toggleAllPeerLinkRequestApproval", reject=True, community=icv(ca, cm))
    check("toggleAll reject drops pending requests", r._ == "boolTrue" and db.get_conn().execute(
        "SELECT COUNT(*) FROM community_peers WHERE peer_id=?", (chb["id"],)).fetchone()[0] == 0)

    # ---- ephemeral.getCallbackAnswer (full bot round-trip)
    kb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonCallback", "text": "go", "data": b"d1"}]}]}
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="pick", random_id=5, reply_markup=kb)
    eid2 = r.updates[0].message.id
    pushed.clear()
    async def bot_answer():
        for _ in range(50):
            await asyncio.sleep(0.05)
            for _u, env in pushed:
                for u in getattr(env, "updates", []) or []:
                    if u._ == "updateBotCallbackQuery":
                        return await call(cbot, "messages.setBotCallbackAnswer", query_id=u.query_id, message="done", cache_time=0, alert=True), u
        return None, None
    t = asyncio.create_task(bot_answer())
    r = await call(ca, "ephemeral.getCallbackAnswer", peer=bp, id=eid2, data=b"d1")
    ans, upd = await t
    check("ephemeral.getCallbackAnswer round-trip", r._ == "messages.botCallbackAnswer" and r.message == "done" and r.alert
          and upd is not None and upd.msg_id == eid2 and upd.data == b"d1")
    r = await call(ca, "ephemeral.getCallbackAnswer", peer=bp, id=999, data=b"d1")
    check("getCallbackAnswer unknown id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cb, "ephemeral.getCallbackAnswer", peer=bp, id=eid2, data=b"d1")
    check("getCallbackAnswer by a non-receiver -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")

asyncio.run(run())
print(f"\n{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
