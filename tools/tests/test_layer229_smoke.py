"""TL layer 229: overlay integrity, changed constructors/methods, button re-shaping, ephemeral/forward/communities, stubs. Run: python3 tools/run_tests.py layer229"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer229_smoke_test.sqlite3"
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

check("overlay 229 registered", 229 in LAYER_VARIANTS and 229 in LAYER_NEW_NAMES)
check("effective_layer(228/229/300)", layers.effective_layer(228) == 228 and layers.effective_layer(229) == 229 and layers.effective_layer(300) == 233)
check("new names", {"ephemeral.getWelcomeMessages", "auth.initFirebasePnvLogin", "messages.requestChatJoinWebView", "textButton", "keyboardInlineButton"} <= LAYER_NEW_NAMES[229])
check("changed variants", {"user", "keyboardButton", "replyInlineMarkup", "ephemeralMessage", "ephemeral.sendMessage", "messages.chatInviteJoinResultWebView"} <= set(LAYER_VARIANTS[229]))
for cid in (0xb1b8cc83, 0x2f67a72f, 0xb2b15770, 0xdd27bee9, 0xba8d5f35, 0x61ca29d3, 0x8d7ae6af): check(f"id {cid:08x} in MAP", cid in MAP)
for n in ("chatFull", "channelFull_L227"): check(f"{n}.has_welcome_messages", "has_welcome_messages" in NAME_MAP[n]["params"])
check("chatAdminRights.manage_welcome_messages", "manage_welcome_messages" in NAME_MAP["chatAdminRights"]["params"])
check("replyKeyboardMarkup.force_reply / pageBlockTable.compact / forwardMessages.from_ephemeral / communities.create.hidden",
      "force_reply" in NAME_MAP["replyKeyboardMarkup"]["params"] and "compact" in NAME_MAP["pageBlockTable"]["params"]
      and "from_ephemeral" in NAME_MAP["messages.forwardMessages"]["params"] and "hidden" in NAME_MAP["communities.create"]["params"])
# buttons: classic shape in the handlers, 229 shape on the wire, classic again after decode
ikb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
    {"_": "keyboardButtonCallback", "flags": 0, "text": "Go", "data": b"go"}, {"_": "keyboardButtonUrl", "flags": 0, "text": "U", "url": "https://x.y"}]}]}
b = enc(dict(ikb), 229)
check("replyInlineMarkup 229 id", cid_of(b) == 0xb2b15770)
rows = TL.decode(BytesIO(b)).rows
check("229 inline markup decodes back to classic buttons", [x._ for x in rows[0].buttons] == ["keyboardButtonCallback", "keyboardButtonUrl"] and rows[0].buttons[1].url == "https://x.y"
      and rows[0].buttons[0].data == b"go")
check("228 keeps the classic replyInlineMarkup", cid_of(enc(dict(ikb), 228)) == 0x48a30254)
rkb = {"_": "replyKeyboardMarkup", "flags": 0, "resize": True, "rows": [{"_": "keyboardButtonRow", "buttons": [
    {"_": "keyboardButton", "flags": 0, "text": "A"}, {"_": "keyboardButtonRequestPhone", "flags": 0, "text": "P"}]}]}
d = TL.decode(BytesIO(enc(dict(rkb), 229)))
check("229 reply keyboard round-trips", [x._ for x in d.rows[0].buttons] == ["keyboardButton", "keyboardButtonRequestPhone"] and d.resize)
wire = enc(dict(rkb), 229)
check("229 reply keyboard really uses keyboardButton#2f67a72f", (0x2f67a72f).to_bytes(4, "little") in wire and (0x417efd8f).to_bytes(4, "little") not in wire)
# join web view
b = enc({"_": "messages.chatInviteJoinResultWebView", "bot_id": 5, "url": "https://x.y", "query_id": 7, "users": []}, 229)
d = dec(b)
check("joinResultWebView 229: query_id only", cid_of(b) == 0x61ca29d3 and d.query_id == 7 and not hasattr(d, "webview"))
check("joinResultWebView 228 still carries the web view", cid_of(enc({"_": "messages.chatInviteJoinResultWebView", "bot_id": 5, "url": "https://x.y", "query_id": 7, "users": []}, 228)) == 0x2f51c337)
# ephemeral message for a 229 client
em = {"_": "ephemeralMessage", "flags": 0, "id": 1, "from_id": {"_": "peerUser", "user_id": 2}, "peer_id": {"_": "peerUser", "user_id": 2}, "receiver_id": 3,
      "date": 1, "message": "hi", "welcome_template": True, "anchor_msg_id": 9, "chat_instance": 5}
b = enc(em, 229); d = dec(b)
check("ephemeralMessage 229 carries welcome/anchor/chat_instance", cid_of(b) == 0xdd27bee9 and d.welcome_template and d.anchor_msg_id == 9 and d.chat_instance == 5)
check("ephemeralMessage 228 stays", cid_of(enc(em, 228)) == 0xd9c6dc1a)
check("sendMessageStopDraftAction -> cancel on 228", dec(enc({"_": "sendMessageStopDraftAction", "random_id": 1}, 228))._ == "sendMessageCancelAction")
check("user.linked_community_id on 229", dec(enc({"_": "user", "id": 1, "flags": 0, "flags2": 0, "linked_community_id": 77}, 229)).linked_community_id == 77)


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
    ca, cb, cbot = FakeClient(pilt, 1, 229), FakeClient(pilt, 2, 229), FakeClient(pilt, 3, 229)
    async def call(cl, _method, **fields):
        wire = enc(fill(_ah_fix({"_": _method, **fields}, cl), 229), 229)
        res = await pilt.handlers[_method][0](cl, Msg(dec(wire)), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool): enc(res, 229)
        return res
    md = {"_": "inputRichMessageMarkdown", "markdown": "hello"}
    ia = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    iu = {"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    ib = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    bp = {"_": "inputPeerUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    r = await call(ca, "messages.composeRichMessageWithAI", proofread=True)
    check("composeRichMessageWithAI without text (optional in 229) -> INPUT_TEXT_EMPTY", err_of(r) == "INPUT_TEXT_EMPTY")
    # ephemeral 229
    r = await call(cbot, "ephemeral.sendMessage", receiver_id=iu, message="no peer", random_id=1)
    check("ephemeral.sendMessage without peer (private chat with the receiver)", r._ == "updates" and r.updates[0]._ == "updateNewEphemeralMessage")
    eid = r.updates[0].message.id
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="anchored", random_id=2, anchor=True, noforwards=True, invert_media=True,
                   reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": 5})
    m_ = r.updates[0].message
    check("anchor / noforwards / invert_media stored", m_.anchor_msg_id == 5 and m_.noforwards and m_.invert_media)
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="anchor w/o reply", random_id=3, anchor=True)
    check("anchor without reply_to -> REPLY_TO_INVALID", err_of(r) == "REPLY_TO_INVALID")
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, random_id=4, message="rich",
                   rich_message={"_": "inputRichMessageMarkdown", "flags": 0, "markdown": "# T\n\nbody", "files": []})
    check("rich ephemeral message carries rich_message", r._ == "updates" and getattr(r.updates[0].message, "rich_message", None) is not None)
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="welcome!", random_id=6, welcome=True)
    check("welcome template is stored and flagged", r._ == "updates" and r.updates[0].message.welcome_template
          and db.get_conn().execute("SELECT welcome FROM ephemeral_messages WHERE id=?", (r.updates[0].message.id,)).fetchone()[0] == 1)
    # forward from ephemeral
    r = await call(ca, "messages.forwardMessages", from_ephemeral=True, from_peer=bp, id=[eid], random_id=[91], to_peer=ib)
    check("forwardMessages(from_ephemeral) sends the text to the target", err_of(r) is None and db.get_conn().execute("SELECT COUNT(*) FROM messages WHERE text='no peer'").fetchone()[0] == 1)
    nf = [row[0] for row in db.get_conn().execute("SELECT id FROM ephemeral_messages WHERE noforwards=1")][0]
    r = await call(ca, "messages.forwardMessages", from_ephemeral=True, from_peer=bp, id=[nf], random_id=[92], to_peer=ib)
    check("noforwards ephemeral message -> CHAT_FORWARDS_RESTRICTED", err_of(r) == "CHAT_FORWARDS_RESTRICTED")
    r = await call(ca, "messages.forwardMessages", from_ephemeral=True, from_peer=bp, id=[999999], random_id=[93], to_peer=ib)
    check("unknown ephemeral id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    # delete without peer
    r = await call(ca, "ephemeral.deleteMessage", receiver_id=iu, id=eid)
    check("ephemeral.deleteMessage without peer (by the receiver)", r._ == "boolTrue" and db.get_conn().execute(
        "SELECT COUNT(*) FROM ephemeral_messages WHERE id=?", (eid,)).fetchone()[0] == 0)
    # ---- security hardening
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    ic = {"_": "inputPeerUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}
    icu = {"_": "inputUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}
    r = await call(cbot, "ephemeral.sendMessage", peer=ib, receiver_id=iu, message="spoof", random_id=501)
    check("SEC: bot cannot show an ephemeral message to a user inside somebody else's private chat", err_of(r) == "PEER_ID_INVALID")
    db.get_conn().execute("INSERT OR IGNORE INTO blocks (user_id, blocked_id, date) VALUES (?,?,0)", (alice["id"], bot["id"])) if False else None
    para = {"_": "pageBlockParagraph", "text": {"_": "textPlain", "text": "hello"}}
    r = await call(ca, "messages.sendMessage", peer=ib, random_id=601, message="", rich_message={
        "_": "inputRichMessage", "flags": 0, "blocks": [para], "photos": [{"_": "inputPhoto", "id": 4242, "access_hash": 1, "file_reference": b""}]})
    check("SEC: rich message with a photo quoted without a valid access_hash is refused", err_of(r) in ("PHOTO_INVALID",))
    mid_a = db.get_conn().execute("SELECT id FROM messages WHERE text='no peer' LIMIT 1").fetchone()[0]
    iaf = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    before = db.get_conn().execute("SELECT COUNT(*) FROM message_rich WHERE message_id=?", (mid_a,)).fetchone()[0]
    r = await call(cb, "messages.editMessage", peer=ib if False else {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]},
                   id=mid_a, message="", rich_message={"_": "inputRichMessage", "flags": 0, "blocks": [para]})
    after = db.get_conn().execute("SELECT COUNT(*) FROM message_rich WHERE message_id=?", (mid_a,)).fetchone()[0]
    check("SEC: rich edit of a foreign message neither succeeds nor stores the rich form", err_of(r) is not None and before == after)
    kb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
        {"_": "keyboardButtonUrl", "flags": 0, "text": "bad", "url": "javascript:alert(1)"},
        {"_": "keyboardButtonCallback", "flags": 0, "text": "big", "data": b"x" * 65},
        {"_": "keyboardButtonUrl", "flags": 0, "text": "ok", "url": "https://example.org"}]}]}
    r = await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="kb", random_id=502, reply_markup=kb)
    g_ = lambda x, k: x[k] if isinstance(x, dict) else getattr(x, k)
    btns = [b for row in r.updates[0].message.reply_markup.rows for b in g_(row, "buttons")]
    check("SEC: bot markup is sanitized (javascript: URL and oversized callback data are dropped)", [g_(b, "text") for b in btns] == ["ok"])
    r = await call(ca, "ephemeral.getToneExample" if False else "messages.reportReadMetrics", peer=ib, metrics=[
        {"_": "inputMessageReadMetric", "msg_id": 2**40, "view_id": 1, "time_in_view_ms": 1, "active_time_in_view_ms": 1,
         "height_to_viewport_ratio_permille": 1, "seen_range_ratio_permille": 1}])
    check("SEC: reportReadMetrics bounds msg_id (no 64-bit overflow crash)", err_of(r) == "METRICS_INVALID")
    # welcome templates + edit
    wid = db.get_conn().execute("SELECT id FROM ephemeral_messages WHERE welcome=1").fetchone()[0]
    r = await call(ca, "ephemeral.getWelcomeMessages", peer=bp, hash=0)
    check("getWelcomeMessages returns the bot's templates", r._ == "ephemeral.welcomeMessages" and len(r.messages) == 1 and r.messages[0].welcome_template and r.hash)
    r2 = await call(ca, "ephemeral.getWelcomeMessages", peer=bp, hash=r.hash)
    check("getWelcomeMessages with the same hash -> NotModified", r2._ == "ephemeral.welcomeMessagesNotModified")
    r = await call(cbot, "ephemeral.editMessage", welcome=True, peer=ia, receiver_id=iu, id=wid, message="welcome v2")
    check("editMessage edits a welcome template", r._ == "updates" and r.updates[0]._ == "updateEditEphemeralMessage" and r.updates[0].message.message == "welcome v2")
    r = await call(cbot, "ephemeral.editMessage", welcome=True, peer=ia, receiver_id=iu, id=wid, message="welcome v2")
    check("editMessage without changes -> MESSAGE_NOT_MODIFIED", err_of(r) == "MESSAGE_NOT_MODIFIED")
    r = await call(ca, "ephemeral.editMessage", peer=ia, receiver_id=iu, id=wid, message="x")
    check("editMessage by a non-bot -> BOT_METHOD_INVALID", err_of(r) == "BOT_METHOD_INVALID")
    r = await call(cbot, "ephemeral.editMessage", peer=ia, receiver_id=iu, id=999999, message="x")
    check("editMessage unknown id -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cbot, "ephemeral.deleteWelcomeMessage", peer=ia, id=wid)
    check("deleteWelcomeMessage", r._ == "boolTrue")
    r = await call(cbot, "ephemeral.deleteWelcomeMessage", peer=ia, id=wid)
    check("deleteWelcomeMessage twice -> MESSAGE_ID_INVALID", err_of(r) == "MESSAGE_ID_INVALID")
    await call(cbot, "ephemeral.sendMessage", peer=ia, receiver_id=iu, message="w2", random_id=77, welcome=True)
    r = await call(cbot, "ephemeral.deleteAllWelcomeMessages", peer=ia)
    check("deleteAllWelcomeMessages", r._ == "boolTrue" and db.get_conn().execute("SELECT COUNT(*) FROM ephemeral_messages WHERE welcome=1").fetchone()[0] == 0)
    r = await call(ca, "messages.requestChatJoinWebView", query_id=424242, platform="android")
    check("requestChatJoinWebView unknown query -> QUERY_ID_INVALID", err_of(r) == "QUERY_ID_INVALID")
    # communities.create(hidden)
    ch = db.create_channel(alice["id"], "Chan", "", megagroup=False) if hasattr(db, "create_channel") else None
    if ch is not None:
        ich = {"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}
        r = await call(ca, "communities.create", hidden=True, title="Comm", peer=ich)
        check("communities.create(hidden) links the peer hidden", r._.startswith("updates") and db.get_conn().execute(
            "SELECT visible FROM community_peers WHERE peer_id=?", (ch["id"],)).fetchone()[0] == 0)

    # firebase PNV
    r = await call(ca, "auth.initFirebasePnvLogin", api_id=1, api_hash="x")
    check("initFirebasePnvLogin returns a nonce", r._ == "auth.firebasePnvIntent" and r.nonce)
    nonce = r.nonce
    r = await call(ca, "auth.finishFirebasePnvLogin", google_token="a.b.c")
    check("finishFirebasePnvLogin disabled without a secret", err_of(r) == "FIREBASE_PNV_DISABLED")
    import hmac, hashlib, base64, json as _j, time as _t
    os.environ["VELKRYN_FIREBASE_PNV_SECRET"] = "sek"
    def jwt(claims, secret="sek"):
        b = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
        h, p = b(b'{"alg":"HS256"}'), b(_j.dumps(claims).encode())
        return f"{h}.{p}.{b(hmac.new(secret.encode(), f'{h}.{p}'.encode(), hashlib.sha256).digest())}"
    r = await call(ca, "auth.finishFirebasePnvLogin", google_token=jwt({"nonce": nonce, "phone_number": "+10000000002"}, "wrong"))
    check("bad signature -> FIREBASE_TOKEN_INVALID", err_of(r) == "FIREBASE_TOKEN_INVALID")
    r = await call(ca, "auth.finishFirebasePnvLogin", google_token=jwt({"nonce": "zzz", "phone_number": "+10000000002"}))
    check("wrong nonce -> FIREBASE_NONCE_INVALID", err_of(r) == "FIREBASE_NONCE_INVALID")
    r = await call(ca, "auth.finishFirebasePnvLogin", google_token=jwt({"nonce": nonce, "phone_number": "+10000000002", "exp": _t.time() + 100}))
    check("valid token for an existing phone -> authorization", r._ == "auth.authorization" and r.user.id == bob["id"])
    r = await call(ca, "auth.initFirebasePnvLogin", api_id=1, api_hash="x")
    r = await call(ca, "auth.finishFirebasePnvLogin", google_token=jwt({"nonce": r.nonce, "phone_number": "+10000000077"}))
    check("unknown phone -> authorizationSignUpRequired", r._ == "auth.authorizationSignUpRequired")
    r = await call(ca, "auth.firebasePnvSignUp", first_name="New", last_name="U")
    check("firebasePnvSignUp creates the account", r._ == "auth.authorization" and r.user.first_name == "New")
    r = await call(ca, "auth.firebasePnvSignUp", first_name="X", last_name="")
    check("firebasePnvSignUp twice -> PHONE_CODE_EXPIRED", err_of(r) == "PHONE_CODE_EXPIRED")

asyncio.run(run())
print(f"\n{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
