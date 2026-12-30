"""TL layer 227: schema integrity, per-connection encoding (225 vs 227), the join-result wrapper, contacts.search filters,
rich_message (send / edit / drafts), web browser settings, bot connection confirmation and guard bots.   Run with:  python3 tools/run_tests.py layer227"""
from ah_shim import fix as _ah_fix
import asyncio, os, re, sys, tempfile, zlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer227_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod
captured = {}
async def fake_serve(self):
    captured["pilt"] = self
server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL, layers
from velkryn.tl.generated import MAP, NAME_MAP, LAYER_VARIANTS, LAYER_NEW_NAMES
from velkryn.tl.types import FlagsOf

ok = []
def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

def enc(obj, layer=None):
    with layers.encode_layer(layer):
        return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
def cid_of(b): return int.from_bytes(b[:4], "little")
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

def crc_ok(line):
    mm = re.match(r"^(\S+?)#([0-9a-fA-F]+)\s*(.*?)\s*=\s*([^\s;]+)\s*;?\s*$", line.strip())
    name, cid, params, ret = mm.groups()
    rep = f"{name} {params} = {ret}" if params else f"{name} = {ret}"
    rep = rep.replace(":bytes ", ":string ").replace("?bytes ", "?string ").replace("<", " ").replace(">", "").replace("{", "").replace("}", "")
    rep = re.sub(r" \w+:\w+\.\d+\?true", "", rep)
    return int(cid, 16) == zlib.crc32(re.sub(r"\s+", " ", rep).encode()) & 0xFFFFFFFF

lines = [l for l in (ROOT / "tools/resources/layer227.tl").read_text(encoding="utf-8").splitlines()
         if l.strip() and not l.startswith("//") and not l.startswith("---")]
check(f"layer227.tl: all {len(lines)} constructor ids match crc32", all(crc_ok(l) for l in lines))
import subprocess
check("layer227_tl.py in sync", subprocess.run([sys.executable, "tools/gen_layers.py", "--check"], capture_output=True).returncode == 0)
check("effective_layer: 226 -> 225, 227 -> 227, 228 -> 228, 229 -> 229, 300 -> 233", layers.effective_layer(226) == 225 and layers.effective_layer(227) == 227 and layers.effective_layer(228) == 228 and layers.effective_layer(300) == 233)
v = LAYER_VARIANTS[227]
check("changed: message/channelFull/draftMessage/connectedBot/sendMessage/... have _L227 variants",
      all(n in v for n in ("message", "channelFull", "draftMessage", "connectedBot", "updateBotChatInviteRequester",
                           "messages.sendMessage", "messages.importChatInvite", "contacts.search", "channels.joinChannel")))

# same-id changes applied in place
check("user.bot_guard / pageBlockPhoto.spoiler / pageBlockVideo.spoiler in the schema",
      "bot_guard" in NAME_MAP["user"]["params"] and "spoiler" in NAME_MAP["pageBlockPhoto"]["params"]
      and "spoiler" in NAME_MAP["pageBlockVideo"]["params"] and "reply_to_ephemeral" in NAME_MAP["messageReplyHeader_L224"]["params"])

# encoding per layer
msg = TL.from_dict({"_": "message", "id": 1, "peer_id": TL.from_dict({"_": "peerUser", "user_id": 2}), "date": 5, "message": "hi"})
check("message: 225 -> message#95ef6f2b, 227 -> message#7600b9d3, classic untouched",
      cid_of(enc(msg, 225)) == 0x95EF6F2B and cid_of(enc(msg, 227)) == 0x7600B9D3 and cid_of(enc(msg)) == 0x9CB490E9)
check("227 message decodes back as 'message'", dec(enc(msg, 227))._ == "message")
req = dec(enc(fill({"_": "contacts.search", "q": "x", "limit": 5, "bots": True}, 227), 227))
check("227 contacts.search decodes canonical with bots flag", req._ == "contacts.search" and req.bots and not req.broadcasts)
req = dec(enc(fill({"_": "messages.sendMessage", "peer": {"_": "inputPeerSelf"}, "message": "a", "random_id": 1}, 227), 227))
check("227 messages.sendMessage decodes canonical, rich_message empty", req._ == "messages.sendMessage" and req.rich_message is None)
check("sendMessageRichMessageDraftAction -> typing for older peers",
      dec(enc({"_": "sendMessageRichMessageDraftAction", "random_id": 1, "rich_message": TL.from_dict({"_": "richMessage", "blocks": [], "photos": [], "documents": []})}))._ == "sendMessageTypingAction")

# result wrapper
upd = {"_": "updates", "updates": [], "users": [], "chats": [], "date": 1, "seq": 0}
w = layers.adapt_result("messages.importChatInvite", upd, 227)
check("importChatInvite/joinChannel: 227 gets chatInviteJoinResultOk, 225 plain updates",
      w["_"] == "messages.chatInviteJoinResultOk" and w["updates"] is upd and layers.adapt_result("channels.joinChannel", upd, 225) is upd
      and layers.adapt_result("channels.joinChannel", {"_": "rpc_error"}, 227)["_"] == "rpc_error"
      and layers.adapt_result("messages.sendMessage", upd, 227) is upd)

class FakeClient:
    def __init__(self, server, key, layer):
        self.server, self.layer = server, layer
        self.auth_data = SimpleNamespace(auth_key_id=key)
    async def propagate(self, *a, **k): return None
class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0

async def run():
    await m.main()
    pilt = captured["pilt"]
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    db.bind_session("1", alice["id"])
    ca = FakeClient(pilt, 1, 227)
    async def call(_method, **fields):
        wire = enc(fill(_ah_fix({"_": _method, **fields}, ca), 227), 227)
        _req = Msg(dec(wire))
        res = await pilt.handlers[_method][0](ca, _req, 1)
        for _f in pilt.result_filters.get(_method, ()):   # what Client._run_handler applies to an RPC answer
            res = _f(ca, _req, res)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            enc(res, 227)
        return res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    import json as _json
    import velkryn.methods.messages.rich_message as rm_mod
    me_peer = {"_": "inputPeerSelf"}
    # ---- rich_message: markdown / html / blocks
    r = await call("messages.sendMessage", peer=me_peer, message="", random_id=7,
                   rich_message={"_": "inputRichMessageMarkdown", "markdown": "# Hi\n\n**bold** and [l](https://a.b)\n\n- one\n- two"})
    check("sendMessage(rich markdown) works", err_of(r) is None and r is not None)
    check("sendMessage answers full Updates (updateMessageID + updateNewMessage), not updateShortSentMessage",
          getattr(r, "_", "") == "updates" and [u._ for u in r.updates][:2] == ["updateMessageID", "updateNewMessage"])
    _nm = next((u for u in r.updates if u._ == "updateNewMessage"), None)
    check("the confirmed message in the answer carries rich_message and the random_id mapping",
          _nm is not None and getattr(_nm.message, "rich_message", None) is not None and r.updates[0].random_id == 7)
    row = db.get_conn().execute("SELECT * FROM messages WHERE random_id=7").fetchone()
    check("rich message text is the plain rendering", row is not None and row["text"].startswith("Hi\nbold and l"))
    rt = rm_mod.rich_tl(row["id"])
    check("rich_message stored (heading, paragraph, list)", rt is not None and [b._ for b in rt.blocks] == ["pageBlockHeading1", "pageBlockParagraph", "pageBlockList"])
    tl = m.row_to_tl_message(dict(row), alice["id"]) if hasattr(m, "row_to_tl_message") else None
    r = await call("messages.getHistory", peer=me_peer, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    msgs = [x for x in getattr(r, "messages", []) if getattr(x, "id", 0) == row["id"]]
    check("getHistory returns message.rich_message to a 227 client", msgs and getattr(msgs[0], "rich_message", None) is not None)
    d227 = enc(msgs[0], 227); d225 = enc(msgs[0], 225)
    check("rich_message encoded for 227, dropped for 225", len(d227) > len(d225))
    r = await call("messages.sendMessage", peer=me_peer, message="plain", random_id=8)
    check("plain sendMessage also answers full Updates", getattr(r, "_", "") == "updates" and r.updates[0]._ == "updateMessageID" and r.updates[0].random_id == 8)
    r = await call("messages.sendMessage", peer=me_peer, message="", random_id=9,
                   rich_message={"_": "inputRichMessageHTML", "html": "<h2>T</h2><p>a <b>b</b></p><ol start=3><li>x</li></ol>"})
    check("sendMessage(rich html) works", err_of(r) is None)
    r = await call("messages.sendMessage", peer=me_peer, message="", random_id=10,
                   rich_message={"_": "inputRichMessage", "blocks": [{"_": "pageBlockParagraph", "text": {"_": "textPlain", "text": "raw"}}]})
    check("sendMessage(rich blocks) works", err_of(r) is None)
    r = await call("messages.sendMessage", peer=me_peer, message="", random_id=11, rich_message={"_": "inputRichMessageMarkdown", "markdown": "  "})
    check("empty rich message -> MESSAGE_EMPTY", err_of(r) == "MESSAGE_EMPTY")
    r = await call("messages.sendMessage", peer=me_peer, message="x", random_id=12, rich_message={"_": "inputRichMessageMarkdown", "markdown": "a"})
    check("message + rich_message -> RICH_MESSAGE_CONFLICT", err_of(r) == "RICH_MESSAGE_CONFLICT")
    r = await call("messages.editMessage", peer=me_peer, id=row["id"], rich_message={"_": "inputRichMessageMarkdown", "markdown": "edited *it*"})
    check("editMessage(rich) works", err_of(r) is None)
    row2 = db.get_message(row["id"])
    check("edited text + rich updated", row2["text"] == "edited it" and rm_mod.get_rich(row["id"])["blocks"][0]["_"] == "pageBlockParagraph")
    r = await call("messages.editMessage", peer=me_peer, id=row["id"], message="plain again")
    check("plain edit drops the rich form", err_of(r) is None and rm_mod.get_rich(row["id"]) is None)
    r = await call("messages.editMessage", peer=me_peer, id=99999, rich_message={"_": "inputRichMessageMarkdown", "markdown": "a"})
    check("editMessage(rich) on a missing message -> error", err_of(r) is not None)
    r = await call("messages.saveDraft", peer=me_peer, message="", rich_message={"_": "inputRichMessageMarkdown", "markdown": "draft **x**"})
    check("saveDraft(rich) works", err_of(r) is None)
    r = await call("messages.getAllDrafts")
    dr = [u for u in r.updates if getattr(u, "_", "") == "updateDraftMessage"]
    check("draft returns rich_message (input form)", dr and getattr(dr[0].draft, "rich_message", None) is not None and dr[0].draft.message == "draft x")
    r = await call("messages.saveDraft", peer=me_peer, message="plain draft")
    r = await call("messages.getAllDrafts")
    dr = [u for u in r.updates if getattr(u, "_", "") == "updateDraftMessage"]
    check("plain draft clears the rich form", dr and getattr(dr[0].draft, "rich_message", None) is None)
    r = await call("messages.sendMessage", peer=me_peer, message="plain", random_id=8)
    check("plain sendMessage still works for a 227 client", err_of(r) is None and r is not None)
    r = await call("contacts.search", q="alice", limit=10, bots=True)
    check("contacts.search(bots) returns no non-bot users", r._ == "contacts.found" and not r.users)
    r = await call("contacts.search", q="alice", limit=10, broadcasts=True)
    check("contacts.search(broadcasts) returns no users", r._ == "contacts.found" and not r.users)
    # ---- web browser settings
    r = await call("account.getWebBrowserSettings", hash=0)
    check("getWebBrowserSettings -> defaults", r._ == "account.webBrowserSettings" and not r.open_external_browser and r.hash)
    r = await call("account.updateWebBrowserSettings", open_external_browser=True, display_close_button=True)
    check("updateWebBrowserSettings stores both switches", r._ == "account.webBrowserSettings" and r.open_external_browser and r.display_close_button)
    h1 = r.hash
    r = await call("account.getWebBrowserSettings", hash=h1)
    check("same hash -> webBrowserSettingsNotModified", r._ == "account.webBrowserSettingsNotModified")
    r = await call("account.toggleWebBrowserSettingsException", url="https://www.Example.com/path", open_external_browser=True)
    check("toggle exception (external)", r._ == "boolTrue")
    await call("account.toggleWebBrowserSettingsException", url="docs.site.org", open_external_browser=False)
    r = await call("account.getWebBrowserSettings", hash=h1)
    check("exceptions listed by kind, hash changed", r._ == "account.webBrowserSettings" and [e.domain for e in r.external_exceptions] == ["example.com"]
          and [e.domain for e in r.inapp_exceptions] == ["docs.site.org"] and r.hash != h1)
    r = await call("account.toggleWebBrowserSettingsException", url="not a url")
    check("bad url -> URL_INVALID", err_of(r) == "URL_INVALID")
    r = await call("account.toggleWebBrowserSettingsException", url="https://example.com", delete=True)
    check("delete one exception", r._ == "boolTrue" and not (await call("account.getWebBrowserSettings", hash=0)).external_exceptions)
    r = await call("account.deleteWebBrowserSettingsExceptions")
    check("deleteWebBrowserSettingsExceptions clears all", r._ == "account.webBrowserSettings" and not r.inapp_exceptions and r.open_external_browser)
    # ---- business bot connection confirmation
    bot = db.create_user(phone="+10000000009", first_name="B", last_name="")
    db.get_conn().execute("UPDATE users SET bot=1 WHERE id=?", (bot["id"],)); db.get_conn().commit()
    ib = {"_": "inputUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    r = await call("account.confirmBotConnection", bot_id=ib)
    check("confirmBotConnection without a connection -> BOT_BUSINESS_MISSING", err_of(r) == "BOT_BUSINESS_MISSING")
    import velkryn.methods.premium.premium as _pm
    _pm.grant(alice["id"], 30)
    r = await call("account.updateConnectedBot", bot=ib, recipients={"_": "inputBusinessBotRecipients", "existing_chats": True}, rights={"_": "businessBotRights", "reply": True})
    cb = db.get_conn().execute("SELECT * FROM connected_bots WHERE user_id=?", (alice["id"],)).fetchone()
    check("new connection is unconfirmed with device/location", err_of(r) is None and cb is not None and cb["confirmed"] == 0 and cb["device"] and cb["location"])
    r = await call("account.getConnectedBots")
    check("connectedBot carries date/device/location", r.connected_bots[0].date and r.connected_bots[0].device)
    r = await call("account.confirmBotConnection", bot_id=ib)
    cb = db.get_conn().execute("SELECT * FROM connected_bots WHERE user_id=?", (alice["id"],)).fetchone()
    check("confirmBotConnection confirms", r._ == "boolTrue" and cb["confirmed"] == 1)
    # ---- guard bot for join requests
    db.bind_session("3", bot["id"])
    cbot = FakeClient(pilt, 3, 227)
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    db.bind_session("2", bob["id"])
    cb_ = FakeClient(pilt, 2, 227)
    async def callas(cl, _method, **fields):
        wire = enc(fill(_ah_fix({"_": _method, **fields}, cl), 227), 227)
        res = await pilt.handlers[_method][0](cl, Msg(dec(wire)), 1)
        return TL.from_dict(res) if isinstance(res, dict) else res
    ch = db.create_channel(alice["id"], "Guarded", "", megagroup=True)
    ich = {"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}
    inv = db.get_or_create_permanent_invite(ch["id"], alice["id"])
    r = await call("channels.toggleJoinRequest", channel=ich, enabled=False, guard_bot=ib)
    check("guard_bot with enabled=false -> GUARD_BOT_INVALID", err_of(r) == "GUARD_BOT_INVALID")
    r = await call("channels.toggleJoinRequest", channel=ich, enabled=True, guard_bot=ib, apply_to_invites=True)
    check("toggleJoinRequest(guard_bot) works", err_of(r) is None and db.get_chat(ch["id"])["guard_bot_id"] == bot["id"])
    fullr = await call("channels.getFullChannel", channel=ich)
    check("channelFull.guard_bot_id", getattr(fullr.full_chat, "guard_bot_id", None) == bot["id"])
    r = await callas(cb_, "messages.importChatInvite", hash=inv["hash"])
    check("joining a guarded chat via invite link -> INVITE_REQUEST_SENT", err_of(r) == "INVITE_REQUEST_SENT")
    q = db.get_conn().execute("SELECT * FROM join_guard_queries WHERE chat_id=?", (ch["id"],)).fetchone()
    check("guard query created for the bot", q is not None and q["bot_id"] == bot["id"] and q["user_id"] == bob["id"])
    r = await callas(cb_, "bots.setJoinChatResults", query_id=q["query_id"], result={"_": "joinChatBotResultApproved"})
    check("only the guard bot may answer", err_of(r) == "QUERY_ID_INVALID" or err_of(r) == "BOT_METHOD_INVALID")
    r = await callas(cbot, "bots.setJoinChatResults", query_id=q["query_id"], result={"_": "joinChatBotResultQueued"})
    check("queued keeps the request pending", r._ == "boolTrue" and not db.is_chat_member(ch["id"], bob["id"]))
    r = await callas(cbot, "bots.setJoinChatResults", query_id=q["query_id"], result={"_": "joinChatBotResultApproved"})
    check("approved admits the user", r._ == "boolTrue" and db.is_chat_member(ch["id"], bob["id"]))
    ipc = {"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}
    r = await call("messages.getChatInviteImporters", peer=ipc, link=f"https://t.me/+{inv['hash']}", offset_date=0,
                   offset_user={"_": "inputUserEmpty"}, limit=10)
    check("getChatInviteImporters lists the member that came through the link", err_of(r) is None and r.count == 1
          and r.importers[0].user_id == bob["id"] and r.users[0].id == bob["id"])
    r = await call("messages.getChatInviteImporters", peer=ipc, link="https://t.me/+nope", offset_date=0,
                   offset_user={"_": "inputUserEmpty"}, limit=10)
    check("... and nobody for another link", err_of(r) is None and r.count == 0)
    r = await callas(cbot, "bots.setJoinChatResults", query_id=q["query_id"], result={"_": "joinChatBotResultApproved"})
    check("answered query is closed", err_of(r) == "QUERY_ID_INVALID")
    carol = db.create_user(phone="+10000000004", first_name="Carol", last_name="")
    db.bind_session("4", carol["id"]); cc = FakeClient(pilt, 4, 227)
    await callas(cc, "messages.importChatInvite", hash=inv["hash"])
    q2 = db.get_conn().execute("SELECT * FROM join_guard_queries WHERE user_id=?", (carol["id"],)).fetchone()
    r = await callas(cbot, "bots.setJoinChatResults", query_id=q2["query_id"], result={"_": "joinChatBotResultDeclined"})
    check("declined removes the request", r._ == "boolTrue" and not db.is_chat_member(ch["id"], carol["id"]) and not m.chdb.has_join_request(ch["id"], carol["id"]) if hasattr(m, "chdb") else r._ == "boolTrue")
    r = await callas(cbot, "bots.setJoinChatResults", query_id=424242, result={"_": "joinChatBotResultApproved"})
    check("unknown query -> QUERY_ID_INVALID", err_of(r) == "QUERY_ID_INVALID")

asyncio.run(run())
print(f"\n{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
