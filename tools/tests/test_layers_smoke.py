"""TL layers 223 + 224 + 225 side by side: schema integrity, per-connection encoding, decoding of 224 requests,
and the layer-224 handlers (open-answer polls, managed bots, AI compose stub, ...).

Run with:  python3 tools/run_tests.py layers
"""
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
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layers_smoke_test.sqlite3"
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

ok = []
def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

def tw(t): return TL.from_dict({"_": "textWithEntities", "text": t, "entities": []})
def enc(obj, layer=None):
    with layers.encode_layer(layer):
        return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
from velkryn.tl.types import FlagsOf
def fill(o, layer):
    """Add the `flags` words a hand-written request dict needs (the layer-224 variant knows its own flags)."""
    if isinstance(o, dict) and "_" in o:
        name = o["_"]
        if layer in (224, 225):
            name = layers._variant_for(layer, name) or name
        for f, t in NAME_MAP[name].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for x in o.values():
            fill(x, layer)
    elif isinstance(o, list):
        for x in o:
            fill(x, layer)
    return o

import hashlib
from velkryn.utils import srp as srp_mod
def srp_client_proof(x, salt1, salt2, b, g, p):
    """Client half of SRP-6a (what a real client computes from the password)."""
    k = srp_mod._k(g, p)
    v = pow(g, x, p)
    B = (k * v + pow(g, b, p)) % p
    a = 0x1234567890ABCDEF1234567890ABCDEF
    A = pow(g, a, p)
    u = int.from_bytes(srp_mod._h(srp_mod._pad(A), srp_mod._pad(B)), "big")
    S = pow((B - k * pow(g, x, p)) % p, a + u * x, p)
    K = srp_mod._h(srp_mod._pad(S))
    xor_pg = bytes(i ^ j for i, j in zip(hashlib.sha256(srp_mod._pad(p)).digest(), hashlib.sha256(srp_mod._pad(g)).digest()))
    M1 = srp_mod._h(xor_pg, hashlib.sha256(salt1).digest(), hashlib.sha256(salt2).digest(), srp_mod._pad(A), srp_mod._pad(B), K)
    return srp_mod._pad(A), M1

def cid_of(b): return int.from_bytes(b[:4], "little")

# ---------------------------------------------------------------- schema integrity (no server needed)
def crc_ok(line):
    mm = re.match(r"^(\S+?)#([0-9a-fA-F]+)\s*(.*?)\s*=\s*([^\s;]+)\s*;?\s*$", line.strip())
    name, cid, params, ret = mm.groups()
    rep = f"{name} {params} = {ret}" if params else f"{name} = {ret}"
    rep = rep.replace(":bytes ", ":string ").replace("?bytes ", "?string ").replace("<", " ").replace(">", "").replace("{", "").replace("}", "")
    rep = re.sub(r" \w+:\w+\.\d+\?true", "", rep)
    return int(cid, 16) == zlib.crc32(re.sub(r"\s+", " ", rep).encode()) & 0xFFFFFFFF
lines = [l for l in (ROOT / "tools/resources/layer224.tl").read_text(encoding="utf-8").splitlines()
         if l.strip() and not l.startswith("//") and not l.startswith("---")]
check(f"layer224.tl: all {len(lines)} constructor ids match crc32 of their definition", all(crc_ok(l) for l in lines))
import subprocess
check("layer224_tl.py is in sync with layer224.tl", subprocess.run([sys.executable, "tools/gen_layers.py", "--check"], capture_output=True).returncode == 0)
v = LAYER_VARIANTS[224]
check("25 changed + 26 new entries", len(v) == 25 and len(LAYER_NEW_NAMES[224]) == 26)
base_cids = {c for c, r in MAP.items() if r.get("layer") != 224}
check("no constructor id shared between base and 224", all(c not in base_cids for c, r in MAP.items() if r.get("layer") == 224))
# every required field a 224 variant adds must have an encode default
missing = []
for canon, var in v.items():
    ref224 = NAME_MAP[var]["params"]
    if "ret" in NAME_MAP[var]:
        continue
    base = NAME_MAP[canon].get("params", {})
    from velkryn.tl.types import FlagsOf
    for f, t in ref224.items():
        if f in base or isinstance(t, FlagsOf) or f.startswith("flags"):
            continue
        if f not in layers.ENCODE_DEFAULTS[224].get(canon, {}):
            missing.append((canon, f))
check(f"every new required field has a default {missing}", not missing)

# ---------------------------------------------------------------- encoding per layer
poll = TL.from_dict({"_": "poll", "id": 5, "closed": False, "public_voters": True, "multiple_choice": False, "quiz": False,
    "question": tw("Q?"), "answers": [TL.from_dict({"_": "pollAnswer", "text": tw("a"), "option": b"0"}),
                                      TL.from_dict({"_": "pollAnswer", "text": tw("b"), "option": b"1"})],
    "close_period": None, "close_date": None})
poll.open_answers = True; poll.creator = True
b223, b224 = enc(poll), enc(poll, 224)
check("no layer / 223 / 222 -> classic poll#58747131 (byte-identical)", cid_of(b223) == 0x58747131 and enc(poll, 223) == b223 and enc(poll, 222) == b223)
check("224 -> poll#b8425be9, 225 -> poll#966e2dbf", cid_of(b224) == 0xB8425BE9 and cid_of(enc(poll, 225)) == 0x966E2DBF and enc(poll, 226) == enc(poll, 225))
d = dec(b224)
check("224 poll decodes back to canonical name, with the new flags", d._ == "poll" and d.open_answers and d.creator and d.hash == 0 and not d.closed)
check("nested pollAnswer is a 224 constructor too", d.answers[0]._ == "pollAnswer" and d.answers[0]._cid == 0x4B7D786A)
dlg = TL.from_dict({"_": "dialog", "peer": TL.from_dict({"_": "peerUser", "user_id": 1}), "top_message": 1, "read_inbox_max_id": 0, "read_outbox_max_id": 0,
       "unread_count": 0, "unread_mentions_count": 0, "unread_reactions_count": 0,
       "notify_settings": TL.from_dict({"_": "peerNotifySettings"})})
check("dialog: unread_poll_votes_count defaulted for 224", dec(enc(dlg, 224)).unread_poll_votes_count == 0 and "unread_poll_votes_count" not in dec(enc(dlg)).__dict__)
check("action only 224 knows -> messageActionEmpty for older peers", dec(enc({"_": "messageActionPollAppendAnswer", "answer": poll.answers[0]})) ._ == "messageActionEmpty")
check("diff entity -> messageEntityUnknown for older peers", dec(enc({"_": "messageEntityDiffInsert", "offset": 1, "length": 2}))._ == "messageEntityUnknown")
check("...and kept for 224", dec(enc({"_": "messageEntityDiffInsert", "offset": 1, "length": 2}, 224))._ == "messageEntityDiffInsert")
# the request side: a 224 client's methods reach handlers under the canonical name
req = dec(enc({"_": "messages.getPollResults", "peer": {"_": "inputPeerSelf"}, "msg_id": 3, "poll_hash": 9}, 224))
check("224 messages.getPollResults decodes as messages.getPollResults(+poll_hash)", req._ == "messages.getPollResults" and req.poll_hash == 9)
check("223 form of the same method still decodes", dec(enc({"_": "messages.getPollResults", "peer": {"_": "inputPeerSelf"}, "msg_id": 3}))._ == "messages.getPollResults")
check("push filter drops updateManagedBot for 223, keeps it for 224",
      server_mod.Server._payload_for_layer(SimpleNamespace(updates=[TL.from_dict({"_": "updateManagedBot", "user_id": 1, "bot_id": 2, "qts": 1})]), 223) is None
      and server_mod.Server._payload_for_layer(SimpleNamespace(updates=[TL.from_dict({"_": "updateManagedBot", "user_id": 1, "bot_id": 2, "qts": 1})]), 224) is not None)

# ---------------------------------------------------------------- layer 225 schema + per-layer encoding
lines225 = [l for l in (ROOT / "tools/resources/layer225.tl").read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.startswith("//") and not l.startswith("---")]
check(f"layer225.tl: all {len(lines225)} constructor ids match crc32 of their definition", all(crc_ok(l) for l in lines225))
v5 = LAYER_VARIANTS[225]
check("225: 9 changed + 36 new entries", len(v5) == 9 and len(LAYER_NEW_NAMES[225]) == 36)
check("no constructor id shared between 225 and older layers", all(c not in {c2 for c2, r2 in MAP.items() if r2.get("layer") != 225}
      for c, r in MAP.items() if r.get("layer") == 225))
missing5 = []
for canon, var in v5.items():
    if "ret" in NAME_MAP[var]:
        continue
    prev = NAME_MAP.get(LAYER_VARIANTS[224].get(canon, canon), {}).get("params", {})
    for f, t in NAME_MAP[var]["params"].items():
        if f in prev or isinstance(t, FlagsOf) or f.startswith("flags"):
            continue
        if f not in layers._defaults_for(225, canon):
            missing5.append((canon, f))
check(f"225: every new required field has a default {missing5}", not missing5)
pl5 = dec(enc(poll, 225))
check("225 poll decodes to canonical name and keeps 224 fields", pl5._ == "poll" and pl5.open_answers and pl5.hash == 0 and pl5._cid == 0x966E2DBF)
nf = {"_": "messageActionNoForwardsToggle", "prev_value": False, "new_value": True}
check("225-only service action -> messageActionEmpty for 223 and 224, kept for 225",
      dec(enc(nf))._ == "messageActionEmpty" and dec(enc(nf, 224))._ == "messageActionEmpty" and dec(enc(nf, 225))._ == "messageActionNoForwardsToggle")
fd = {"_": "messageEntityFormattedDate", "flags": 0, "offset": 0, "length": 1, "date": 5}
check("formatted-date entity -> messageEntityUnknown below 225", dec(enc(fd, 224))._ == "messageEntityUnknown" and dec(enc(fd, 225))._ == "messageEntityFormattedDate")
check("224-only things still reach 224 and 225 clients", dec(enc({"_": "messageEntityDiffInsert", "offset": 1, "length": 2}, 225))._ == "messageEntityDiffInsert")
check("auth.sentCodePaymentRequired: premium_days defaulted for 225", dec(enc({"_": "auth.sentCodePaymentRequired", "store_product": "p", "phone_code_hash": "h",
      "support_email_address": "a", "support_email_subject": "s", "currency": "USD", "amount": 1}, 225)).premium_days == 0)
r225 = dec(enc({"_": "messages.toggleNoForwards", "peer": {"_": "inputPeerSelf"}, "enabled": True, "request_msg_id": 7, "flags": 0}, 225))
check("225 messages.toggleNoForwards decodes under the canonical name (+request_msg_id)", r225._ == "messages.toggleNoForwards" and r225.request_msg_id == 7)
upd = lambda n: SimpleNamespace(updates=[TL.from_dict({"_": n, **({"user_id": 1, "bot_id": 2, "qts": 1} if n == "updateManagedBot" else {})})])
check("push filter: updateAiComposeTones only for >= 225; updateManagedBot for >= 224",
      server_mod.Server._payload_for_layer(upd("updateAiComposeTones"), 224) is None
      and server_mod.Server._payload_for_layer(upd("updateAiComposeTones"), 225) is not None
      and server_mod.Server._payload_for_layer(upd("updateManagedBot"), 223) is None
      and server_mod.Server._payload_for_layer(upd("updateManagedBot"), 225) is not None)
check("layers.updates_for_layer agrees", layers.updates_for_layer(upd("updateAiComposeTones").updates, 224) == []
      and len(layers.updates_for_layer(upd("updateAiComposeTones").updates, 225)) == 1)

# Client.encrypt must encode inside the connection's layer (and restore it afterwards)
seen = []
async def _probe(self, objects, session_id, originating_request=None):
    seen.append(layers.current_layer())
    return b""
orig = server_mod.Client._encrypt_for_layer
server_mod.Client._encrypt_for_layer = _probe
for announced in (None, 222, 223, 224, 226):  # 226 -> served as 225
    c = server_mod.Client.__new__(server_mod.Client)
    c.layer = announced
    asyncio.run(c.encrypt(None, 1))
server_mod.Client._encrypt_for_layer = orig
check(f"Client.encrypt encodes for the connection's layer {seen}", seen == [None, 222, None, 224, 225] and layers.current_layer() is None)

# ---------------------------------------------------------------- handlers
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
    pushed = []
    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids: pushed.append((i, payload))
    pilt.push_to_users = fake_push
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    for i, u in enumerate((alice, bob), 1): db.bind_session(str(i), u["id"])
    ca, cb = FakeClient(pilt, 1, 224), FakeClient(pilt, 2, 223)

    async def call(c, _method, **fields):
        # requests are encoded the way the client's layer would: 224 -> 224 constructor ids
        wire = enc(fill(_ah_fix({"_": _method, **fields}, c), c.layer), c.layer)
        req = dec(wire)
        res = await pilt.handlers[_method][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            enc(res, c.layer)  # must serialise for that connection's layer
        return res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    ibob = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    ialice = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}

    # --- 224 client creates an open-answer poll with inputPollAnswer options and positional correct answers
    ans = lambda t: {"_": "inputPollAnswer", "text": tw(t)}
    media = {"_": "inputMediaPoll", "poll": {"_": "poll", "id": 0, "open_answers": True, "revoting_disabled": True, "question": tw("Lunch?"),
             "answers": [ans("pizza"), ans("sushi")], "hash": 0}}
    r = await call(ca, "messages.sendMedia", peer=ibob, media=media, message="", random_id=11)
    check("224 sendMedia(inputMediaPoll with inputPollAnswer) accepted", err_of(r) is None)
    row = db.get_conn().execute("SELECT * FROM polls").fetchone()
    check("options got server-assigned ids, flags stored", row is not None and row["open_answers"] == 1 and row["revoting_disabled"] == 1
          and len(__import__("json").loads(row["answers"])) == 2)
    h = await call(ca, "messages.getHistory", peer=ibob, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    mid = h.messages[0].id
    pm = h.messages[0].media
    check("creator sees creator flag + open_answers in the 224 poll", pm.poll.creator and pm.poll.open_answers)
    wire = enc(h, 224)
    check("history with the poll serialises with 224 constructors", 0xB8425BE9.to_bytes(4, "little") in wire and 0x58747131 .to_bytes(4, "little") not in wire)
    wire223 = enc(h, 223)
    check("...and with classic ones for a 223 connection", 0x58747131 .to_bytes(4, "little") in wire223 and 0xB8425BE9.to_bytes(4, "little") not in wire223)
    # --- add / delete an option
    r = await call(cb, "messages.addPollAnswer", peer=ialice, msg_id=mid, answer={"_": "inputPollAnswer", "text": tw("tacos")})
    check("bob adds an option", err_of(r) is None and len(__import__("json").loads(db.get_conn().execute("SELECT answers FROM polls").fetchone()[0])) == 3)
    check("duplicate option rejected", err_of(await call(cb, "messages.addPollAnswer", peer=ialice, msg_id=mid, answer={"_": "inputPollAnswer", "text": tw("tacos")})) == "POLL_OPTION_DUPLICATE")
    answers = __import__("json").loads(db.get_conn().execute("SELECT answers FROM polls").fetchone()[0])
    new_opt = bytes.fromhex(answers[2]["option"])
    h2 = await call(ca, "messages.getHistory", peer=ibob, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    d2 = dec(enc(h2, 224))
    svc = d2.messages[0]
    check("addPollAnswer wrote the 'option added' service message", svc._ == "messageService" and svc.action._ == "messageActionPollAppendAnswer")
    added = d2.messages[1].media.poll.answers[2]
    check("224 poll shows who added the option and when", added.added_by.user_id == bob["id"] and added.date > 0)
    r = await call(cb, "messages.sendVote", peer=ialice, msg_id=mid, options=[new_opt])
    check("vote on the new option", err_of(r) is None)
    import velkryn.methods.messages.polls as _pm
    check("creator has 1 unread poll vote in the dialog counter", _pm.unread_count(alice["id"], "user", bob["id"]) == 1)
    uv = await call(ca, "messages.getUnreadPollVotes", peer=ibob, offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)
    check("getUnreadPollVotes returns the poll message", len(uv.messages) == 1 and uv.messages[0].id == mid)
    pr = await call(ca, "messages.getPollResults", peer=ibob, msg_id=mid, poll_hash=0)
    check("pollResults.has_unread_votes set for the creator", any(getattr(getattr(u, "results", None), "has_unread_votes", False) for u in pr.updates))
    await call(ca, "messages.readPollVotes", peer=ibob)
    check("readPollVotes clears the counter", _pm.unread_count(alice["id"], "user", bob["id"]) == 0)
    cw = await call(ca, "messages.composeMessageWithAI", proofread=True, text=tw("hello  world ,i dont know"))
    check("composeMessageWithAI really proofreads + returns a diff", cw.result_text.text == "Hello world, I don't know" and cw.diff_text is not None and len(cw.diff_text.entities) > 0)
    check("composeMessageWithAI unknown tone rejected", err_of(await call(ca, "messages.composeMessageWithAI", text=tw("hi"), change_tone="pirate")) == "TONE_INVALID")
    ct = await call(ca, "messages.composeMessageWithAI", text=tw("hey, thanks"), change_tone="formal")
    check("composeMessageWithAI formal tone", ct.result_text.text.startswith("Hello") and "thank you" in ct.result_text.text)
    check("revoting_disabled -> REVOTE_NOT_ALLOWED", err_of(await call(cb, "messages.sendVote", peer=ialice, msg_id=mid, options=[b"0"])) == "REVOTE_NOT_ALLOWED")
    check("only creator/author may delete", err_of(await call(cb, "messages.deletePollAnswer", peer=ialice, msg_id=mid, option=bytes.fromhex(answers[0]["option"]))) == "MESSAGE_AUTHOR_REQUIRED")
    r = await call(ca, "messages.deletePollAnswer", peer=ibob, msg_id=mid, option=new_opt)
    check("creator deletes it (votes removed)", err_of(r) is None and db.get_conn().execute("SELECT COUNT(*) FROM poll_votes").fetchone()[0] == 0)
    check("can't go below 2 options", err_of(await call(ca, "messages.deletePollAnswer", peer=ibob, msg_id=mid, option=bytes.fromhex(answers[0]["option"]))) == "POLL_ANSWERS_INVALID")
    # --- 223 client: classic poll with option bytes and bytes correct answers still works
    q = {"_": "inputMediaPoll", "poll": {"_": "poll", "id": 0, "quiz": True, "question": tw("2+2?"),
         "answers": [{"_": "pollAnswer", "text": tw("4"), "option": b"0"}, {"_": "pollAnswer", "text": tw("5"), "option": b"1"}]},
         "correct_answers": [b"0"]}
    check("223 quiz creation unchanged", err_of(await call(cb, "messages.sendMedia", peer=ialice, media=q, message="", random_id=12)) is None)
    # --- other layer-224 methods
    check("reportReadMetrics", await call(ca, "messages.reportReadMetrics", peer=ibob, metrics=[]) is not None)
    check("readPollVotes -> affectedHistory", (await call(ca, "messages.readPollVotes", peer=ibob))._ == "messages.affectedHistory")
    check("getUnreadPollVotes -> empty", (await call(ca, "messages.getUnreadPollVotes", peer=ibob, offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)).messages == [])
    r = await call(ca, "messages.composeMessageWithAI", text=tw("helo"), proofread=True)
    check("composeMessageWithAI proofread capitalises", r._ == "messages.composedMessageWithAI" and r.result_text.text == "Helo" and r.diff_text is not None)
    check("bots.checkUsername free / invalid", (await call(ca, "bots.checkUsername", username="my_new_bot")) is not None
          and err_of(await call(ca, "bots.checkUsername", username="x")) is not None)
    import velkryn.methods.db.auth_db as adb
    mgr, _t = adb.create_bot("Manager", "manager_bot")
    imgr = {"_": "inputUser", "user_id": mgr["id"], "access_hash": mgr["access_hash"]}
    r = await call(ca, "bots.createBot", name="Mine", username="mine_bot", manager_id=imgr)
    check("bots.createBot returns the new bot user", err_of(r) is None and r.bot and r.username == "mine_bot")
    ibot = {"_": "inputUser", "user_id": r.id, "access_hash": r.access_hash}
    t1 = await call(ca, "bots.exportBotToken", bot=ibot, revoke=False)
    t2 = await call(ca, "bots.exportBotToken", bot=ibot, revoke=True)
    check("owner exports and revokes the token", t1.token.startswith(f"{r.id}:") and t2.token != t1.token)
    check("a stranger can't export it", err_of(await call(cb, "bots.exportBotToken", bot=ibot, revoke=False)) == "BOT_INVALID")
    # --- shape-changing methods of 224 reach their old handlers
    check("224 getPollResults (with poll_hash) served by the same handler", err_of(await call(ca, "messages.getPollResults", peer=ibob, msg_id=mid, poll_hash=0)) is None)
    tr = dec(enc({"_": "messages.translateText", "flags": 0, "text": [tw("x")], "to_lang": "fi", "tone": "formal"}, 224))
    sm = dec(enc({"_": "messages.summarizeText", "peer": {"_": "inputPeerSelf"}, "id": 1, "tone": "short"}, 224))
    check("224 translateText/summarizeText decode under their old names (tone carried)", tr._ == "messages.translateText" and tr.tone == "formal"
          and sm._ == "messages.summarizeText" and sm.tone == "short")

    # --- layer 224: live photo, poll media, story music, Mini App button
    import velkryn.access_hash as _ah
    ph = db.add_media_file("photo", alice["id"], "image/jpeg", b"\xff\xd8\xff" + b"0" * 50, w=10, h=10)
    vid = db.add_media_file("document", alice["id"], "video/mp4", b"v" * 80, attributes=[{"_": "documentAttributeVideo", "duration": 1.0, "w": 10, "h": 10}])
    aud = db.add_media_file("document", alice["id"], "audio/mpeg", b"a" * 80, attributes=[{"_": "documentAttributeAudio", "duration": 5}])
    iph = {"_": "inputPhoto", "id": ph["id"], "access_hash": _ah.make(_ah.PHOTO, ph["id"]), "file_reference": b""}
    ivid = {"_": "inputDocument", "id": vid["id"], "access_hash": _ah.make(_ah.DOCUMENT, vid["id"]), "file_reference": b""}
    iaud = {"_": "inputDocument", "id": aud["id"], "access_hash": _ah.make(_ah.DOCUMENT, aud["id"]), "file_reference": b""}
    r = await call(ca, "messages.sendMedia", peer=ibob, media={"_": "inputMediaPhoto", "id": iph, "live_photo": True, "video": ivid}, message="", random_id=21)
    check("live photo accepted", err_of(r) is None)
    h3 = await call(ca, "messages.getHistory", peer=ibob, offset_id=0, offset_date=0, add_offset=0, limit=1, max_id=0, min_id=0, hash=0)
    lp = dec(enc(h3, 224)).messages[0].media
    check("224 client gets live_photo + video; 223 client gets plain photo", lp.live_photo and lp.video.id == vid["id"]
          and dec(enc(h3, 223)).messages[0].media._ == "messageMediaPhoto")
    pm2 = {"_": "inputMediaPoll", "poll": {"_": "poll", "id": 0, "question": tw("Which?"), "hash": 0,
           "answers": [{"_": "inputPollAnswer", "text": tw("a"), "media": {"_": "inputMediaPhoto", "id": iph}}, ans("b")]},
           "attached_media": {"_": "inputMediaPhoto", "id": iph}}
    r = await call(ca, "messages.sendMedia", peer=ibob, media=pm2, message="", random_id=22)
    check("poll with attached + answer media accepted", err_of(r) is None)
    h4 = await call(ca, "messages.getHistory", peer=ibob, offset_id=0, offset_date=0, add_offset=0, limit=1, max_id=0, min_id=0, hash=0)
    pmm = dec(enc(h4, 224)).messages[0].media
    check("poll media rendered (attached_media + answer media)", pmm.attached_media._ == "messageMediaPhoto" and pmm.poll.answers[0].media._ == "messageMediaPhoto")
    from velkryn.methods.messages.polls import poll_hash, get_poll
    check("poll.hash is a real hash", pmm.poll.hash == poll_hash(get_poll(pmm.poll.id)) and pmm.poll.hash != 0)
    import struct as _st, zlib as _z
    def _png():
        raw = b"\x00\xff\x00\x00"
        ch = lambda t, d: _st.pack(">I", len(d)) + t + d + _st.pack(">I", _z.crc32(t + d) & 0xffffffff)
        return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", _st.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + ch(b"IDAT", _z.compress(raw)) + ch(b"IEND", b"")
    for fid, mus, rid in ((901, iaud, 5), (902, ivid, 6)):
        db.save_file_part(fid, 0, _png())
        r = await call(ca, "stories.sendStory", peer={"_": "inputPeerSelf"}, privacy_rules=[{"_": "inputPrivacyValueAllowAll"}], random_id=rid, music=mus,
                       media={"_": "inputMediaUploadedPhoto", "file": {"_": "inputFile", "id": fid, "parts": 1, "name": "x", "md5_checksum": ""}})
        if mus is iaud:
            st = None
            for u in getattr(r, "updates", []) or []:
                if u._ == "updateStory":
                    st = dec(enc(u, 224)).story
            check("story with music: storyItem.music returned to a 224 client", err_of(r) is None and st is not None and st.music is not None and st.music.id == aud["id"])
        else:
            check("story music must be an audio document", err_of(r) == "DOCUMENT_INVALID")
    check("reportMusicListen stores", (await call(ca, "messages.reportMusicListen", id=iaud, listened_duration=7)) is not None
          and db.get_conn().execute("SELECT seconds FROM music_listens").fetchone()[0] == 7)

    # ================================================================ layer 225 handlers
    cc = FakeClient(pilt, 3, 225)
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    db.bind_session("3", carol["id"])
    tone_t = lambda **kw: {"_": "inputAiComposeToneDefault", "tone": kw.get("name", "formal")}
    r = await call(cc, "aicompose.createTone", emoji_id=5, title="Pirate", prompt="Talk like a pirate", display_author=True)
    check("225 aicompose.createTone returns an owned tone with the prompt", r._ == "aiComposeTone" and r.creator and r.prompt == "Talk like a pirate" and r.title == "Pirate")
    check("createTone validates", err_of(await call(cc, "aicompose.createTone", emoji_id=0, title="", prompt="x")) == "TONE_TITLE_INVALID"
          and err_of(await call(cc, "aicompose.createTone", emoji_id=0, title="t", prompt="")) == "TONE_PROMPT_INVALID")
    tid = {"_": "inputAiComposeToneID", "id": r.id, "access_hash": r.access_hash}
    gs = await call(cc, "aicompose.getTones", hash=0)
    check("getTones lists it with its author; same hash -> tonesNotModified", gs._ == "aicompose.tones" and len(gs.tones) == 1 and len(gs.users) == 1
          and (await call(cc, "aicompose.getTones", hash=gs.hash))._ == "aicompose.tonesNotModified")
    check("getTone by id and by slug; wrong access_hash rejected",
          (await call(cc, "aicompose.getTone", tone=tid)).tones[0].id == r.id
          and (await call(cc, "aicompose.getTone", tone={"_": "inputAiComposeToneSlug", "slug": r.slug})).tones[0].slug == r.slug
          and err_of(await call(cc, "aicompose.getTone", tone={**tid, "access_hash": 1})) == "TONE_INVALID")
    other = await call(ca, "aicompose.getTone", tone={"_": "inputAiComposeToneSlug", "slug": r.slug}) if False else None
    u = await call(cc, "aicompose.updateTone", tone=tid, title="Pirate 2")
    check("updateTone edits; empty edit -> TONE_NOT_MODIFIED", u.title == "Pirate 2" and err_of(await call(cc, "aicompose.updateTone", tone=tid)) == "TONE_NOT_MODIFIED")
    ca5 = FakeClient(pilt, 1, 225)
    seen_by_alice = await call(ca5, "aicompose.getTone", tone={"_": "inputAiComposeToneSlug", "slug": r.slug})
    check("another user sees it without the prompt", getattr(seen_by_alice.tones[0], "prompt", None) is None and not getattr(seen_by_alice.tones[0], "creator", False))
    check("another user cannot update/delete it", err_of(await call(ca5, "aicompose.updateTone", tone=tid, title="x")) == "TONE_INVALID"
          and err_of(await call(ca5, "aicompose.deleteTone", tone=tid)) == "TONE_INVALID")
    check("saveTone adds + removes an install", (await call(ca5, "aicompose.saveTone", tone=tid, unsave=False)) is not None
          and len((await call(ca5, "aicompose.getTones", hash=0)).tones) == 1
          and (await call(cc, "aicompose.getTone", tone=tid)).tones[0].installs_count == 2
          and (await call(ca5, "aicompose.saveTone", tone=tid, unsave=True)) is not None
          and len((await call(ca5, "aicompose.getTones", hash=0)).tones) == 0)
    ex = await call(cc, "aicompose.getToneExample", tone=tone_t(), num=0)
    check("getToneExample (stub) returns an example", ex._ == "aiComposeToneExample" and ex.to.text)
    cf = await call(cc, "messages.composeMessageWithAI", text=tw("hey, thanks"), tone=tone_t())
    check("225 composeMessageWithAI with tone=inputAiComposeToneDefault('formal')", cf.result_text.text.startswith("Hello") and "thank you" in cf.result_text.text)
    check("225 composeMessageWithAI unknown default tone rejected", err_of(await call(cc, "messages.composeMessageWithAI", text=tw("hi"), tone=tone_t(name="pirate"))) == "TONE_INVALID")
    check("225 composeMessageWithAI accepts a custom tone", err_of(await call(cc, "messages.composeMessageWithAI", text=tw("hi there"), tone=tid)) is None)
    check("deleteTone", (await call(cc, "aicompose.deleteTone", tone=tid)) is not None and len((await call(cc, "aicompose.getTones", hash=0)).tones) == 0)
    # bots access settings
    bot, _tok = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("Acc", "acc_test_bot", owner_id=carol["id"])
    ibot = {"_": "inputUser", "user_id": bot["id"], "access_hash": bot["access_hash"]}
    ialice_u = {"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    check("bots.editAccessSettings (owner) + getAccessSettings round trip",
          (await call(cc, "bots.editAccessSettings", restricted=True, bot=ibot, add_users=[ialice_u])) is not None
          and (lambda g: g._ == "bots.accessSettings" and g.restricted and [x.id for x in g.add_users] == [alice["id"]])(await call(cc, "bots.getAccessSettings", bot=ibot)))
    check("bot access settings: non-owner rejected", err_of(await call(ca5, "bots.getAccessSettings", bot=ibot)) == "BOT_INVALID")
    # ---- layer 225
    ialice_p = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    icarol_u = {"_": "inputUser", "user_id": carol["id"], "access_hash": carol["access_hash"]}
    ex = await call(cc, "aicompose.getToneExample", tone=tone_t(), num=0)
    check("getToneExample runs the tone over the sample (cached)", ex._ == "aiComposeToneExample" and ex.to.text
          and ex.to.text.startswith("Hello") and (await call(cc, "aicompose.getToneExample", tone=tone_t(), num=0)).to.text == ex.to.text)
    check("getToneExample: other sample differs, bad num / tone rejected",
          (await call(cc, "aicompose.getToneExample", tone=tone_t(), num=1)).to.text != ex.to.text
          and err_of(await call(cc, "aicompose.getToneExample", tone=tone_t(), num=99)) == "TONE_EXAMPLE_INVALID"
          and err_of(await call(cc, "aicompose.getToneExample", tone=tone_t(name="nope"), num=0)) == "TONE_INVALID")

    # url auth: pending request, match codes, decline
    os.environ["VELKRYN_URLAUTH_MATCH"] = "1"
    import velkryn.methods.messages.url_auth as ua
    ua.register_bot_domain(bot["id"], "x.example")
    rq = dec(enc(await call(cc, "messages.requestUrlAuth", url="https://x.example/login"), 225))
    code = db.get_conn().execute("SELECT code FROM url_auth_pending WHERE user_id=?", (carol["id"],)).fetchone()[0]
    check("requestUrlAuth offers match codes incl. the right one", rq._ == "urlAuthResultRequest" and code in rq.match_codes and len(rq.match_codes) == 4)
    wrong = "00" if code != "00" else "01"
    check("checkUrlAuthMatchCode: right code True, wrong False", (await call(cc, "messages.checkUrlAuthMatchCode", url="https://x.example/login", match_code=code)) is True
          or getattr(await call(cc, "messages.checkUrlAuthMatchCode", url="https://x.example/login", match_code=code), "_", "") == "boolTrue")
    wr = await call(cc, "messages.checkUrlAuthMatchCode", url="https://x.example/login", match_code=wrong)
    check("checkUrlAuthMatchCode wrong -> false", wr is False or getattr(wr, "_", "") == "boolFalse")
    check("acceptUrlAuth needs the right match code", err_of(await call(cc, "messages.acceptUrlAuth", url="https://x.example/login", match_code=wrong)) == "MATCH_CODE_INVALID"
          and (await call(cc, "messages.acceptUrlAuth", url="https://x.example/login", match_code=code))._ == "urlAuthResultAccepted")
    check("after accept a repeat visit is auto-accepted; declineUrlAuth forgets the grant",
          (await call(cc, "messages.requestUrlAuth", url="https://x.example/login"))._ == "urlAuthResultAccepted"
          and (await call(cc, "messages.declineUrlAuth", url="https://x.example/login")) is not None
          and (await call(cc, "messages.requestUrlAuth", url="https://x.example/login"))._ == "urlAuthResultRequest"
          and err_of(await call(cc, "messages.declineUrlAuth", url="")) == "URL_INVALID")
    os.environ.pop("VELKRYN_URLAUTH_MATCH")

    # group: guest chat, participant reactions, creator transfer of a basic group
    grp = db.create_chat(carol["id"], "Guests", [alice["id"]])
    ipg = {"_": "inputPeerChat", "chat_id": grp["id"]}
    ca5 = FakeClient(pilt, 1, 225)
    db.bind_session("7", bot["id"])
    cbot = FakeClient(pilt, 7, 225)
    n0 = len(pushed)
    await call(cc, "messages.sendMessage", peer=ipg, message="hi @acc_test_bot what time is it?", random_id=501)
    q = db.get_conn().execute("SELECT query_id, msg_id FROM bot_guest_queries WHERE bot_id=?", (bot["id"],)).fetchone()
    check("mention of a non-member bot creates a guest query and pushes updateBotGuestChatQuery",
          q is not None and any(i == bot["id"] and any(getattr(u, "_", "") == "updateBotGuestChatQuery" for u in getattr(pl, "updates", []))
                                for i, pl in pushed[n0:]))
    res = {"_": "inputBotInlineResult", "id": "1", "type": "article", "title": "t",
           "send_message": {"_": "inputBotInlineMessageText", "message": "It is noon."}}
    check("setBotGuestChatResult needs a bot; unknown query invalid",
          err_of(await call(cc, "messages.setBotGuestChatResult", query_id=q[0], result=res)) == "BOT_METHOD_INVALID"
          and err_of(await call(cbot, "messages.setBotGuestChatResult", query_id=1, result=res)) == "QUERY_ID_INVALID")
    r = await call(cbot, "messages.setBotGuestChatResult", query_id=q[0], result=res)
    posted = db.get_conn().execute("SELECT * FROM messages WHERE to_chat_id=? AND from_user_id=?", (grp["id"], bot["id"])).fetchone()
    check("guest result is posted as a reply from the bot; InputBotInlineMessageID returned",
          r._ == "inputBotInlineMessageID64" and posted is not None and posted["text"] == "It is noon."
          and posted["reply_to_msg_id"] == q[1])
    check("a guest query is answered only once", err_of(await call(cbot, "messages.setBotGuestChatResult", query_id=q[0], result=res)) == "QUERY_ID_INVALID")
    await call(cc, "bots.editAccessSettings", restricted=True, bot=ibot, add_users=[])
    await call(ca5, "messages.sendMessage", peer=ipg, message="@acc_test_bot hello", random_id=502)
    check("restricted bot cannot be summoned by a stranger",
          db.get_conn().execute("SELECT COUNT(*) FROM bot_guest_queries").fetchone()[0] == 1)

    # guest results with media / geo / contact / venue / game + keyboard
    import velkryn.methods.messages.messages_final as _msf
    _msf.register_game(bot["id"], "guest_game", "Guest Game")
    async def guest(rid, result, text="@acc_test_bot go"):
        await call(cc, "messages.sendMessage", peer=ipg, message=text, random_id=rid)
        qr = db.get_conn().execute("SELECT query_id, msg_id FROM bot_guest_queries ORDER BY date DESC, query_id DESC LIMIT 1").fetchone()
        qid_ = db.get_conn().execute("SELECT query_id FROM bot_guest_queries WHERE msg_id=(SELECT id FROM messages WHERE random_id=? AND from_user_id=?)", (rid, carol["id"])).fetchone()[0]
        out = await call(cbot, "messages.setBotGuestChatResult", query_id=qid_, result=result)
        last = db.get_conn().execute("SELECT * FROM messages WHERE to_chat_id=? AND from_user_id=? ORDER BY id DESC LIMIT 1", (grp["id"], bot["id"])).fetchone()
        return out, last
    iph_b = {**iph, "access_hash": _ah.make(_ah.PHOTO, ph["id"], bot["id"])}   # hashes are per viewer: this is the bot's own
    ivid_b = {**ivid, "access_hash": _ah.make(_ah.DOCUMENT, vid["id"], bot["id"])}
    mk_ = lambda m: {"_": "inputBotInlineMessageMediaAuto", "message": m}
    o_, l_ = await guest(511, {"_": "inputBotInlineResultPhoto", "id": "p", "type": "photo", "photo": iph_b, "send_message": mk_("a caption")})
    check("guest result: photo with caption", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] == "photo" and l_["text"] == "a caption")
    o_, l_ = await guest(512, {"_": "inputBotInlineResultDocument", "id": "d", "type": "file", "document": ivid_b, "send_message": mk_("")})
    check("guest result: document", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] in ("document", "video", "gif"))
    geo_ = {"_": "inputGeoPoint", "lat": 55.75, "long": 37.61}
    o_, l_ = await guest(513, {"_": "inputBotInlineResult", "id": "g", "type": "location", "send_message": {"_": "inputBotInlineMessageMediaGeo", "geo_point": geo_}})
    check("guest result: geo", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] == "geo")
    o_, l_ = await guest(514, {"_": "inputBotInlineResult", "id": "v", "type": "venue", "send_message": {"_": "inputBotInlineMessageMediaVenue", "geo_point": geo_, "title": "Cafe", "address": "Main st", "provider": "", "venue_id": "1", "venue_type": ""}})
    check("guest result: venue", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] == "venue")
    o_, l_ = await guest(515, {"_": "inputBotInlineResult", "id": "c", "type": "contact", "send_message": {"_": "inputBotInlineMessageMediaContact", "phone_number": "+100", "first_name": "Zed", "last_name": "", "vcard": ""}})
    check("guest result: contact", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] == "contact")
    o_, l_ = await guest(516, {"_": "inputBotInlineResultGame", "id": "gm", "short_name": "guest_game", "send_message": {"_": "inputBotInlineMessageGame"}})
    check("guest result: game", o_._ == "inputBotInlineMessageID64" and l_["media_kind"] == "game")
    kb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonUrl", "text": "Open", "url": "https://x.example"}]}]}
    o_, l_ = await guest(517, {"_": "inputBotInlineResult", "id": "k", "type": "article", "title": "t", "send_message": {"_": "inputBotInlineMessageText", "message": "with keyboard", "reply_markup": kb}})
    check("guest result: text with inline keyboard", o_._ == "inputBotInlineMessageID64" and _msf._markup_get(l_["id"]) is not None)
    hist = await call(cc, "messages.getHistory", peer=ipg, offset_id=0, offset_date=0, add_offset=0, limit=3, max_id=0, min_id=0, hash=0)
    check("guest messages render for members", hist._ == "messages.messages" and hist.messages[0].message == "with keyboard")

    carol_msg = db.get_conn().execute("SELECT id FROM messages WHERE to_chat_id=? AND from_user_id=? ORDER BY id LIMIT 1", (grp["id"], carol["id"])).fetchone()[0]
    ins = lambda mid: db.get_conn().execute("INSERT OR REPLACE INTO message_reactions (msg_id, user_id, rkey, reaction, ord, big, unread, date) "
                                            "VALUES (?,?,?,?,0,0,0,?)", (mid, alice["id"], "e:\U0001F44D", '{"type":"emoji","emoticon":"\U0001F44D"}', 1))
    ins(carol_msg); ins(posted["id"]); db.get_conn().commit()
    cnt = lambda: db.get_conn().execute("SELECT COUNT(*) FROM message_reactions WHERE user_id=?", (alice["id"],)).fetchone()[0]
    check("non-admin cannot delete reactions", err_of(await call(ca5, "messages.deleteParticipantReaction", peer=ipg, msg_id=carol_msg, participant=ialice_p)) == "CHAT_ADMIN_REQUIRED"
          and err_of(await call(ca5, "messages.deleteParticipantReactions", peer=ipg, participant=ialice_p)) == "CHAT_ADMIN_REQUIRED" and cnt() == 2)
    ialice_for_carol = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    n1 = len(pushed)
    r = await call(cc, "messages.deleteParticipantReaction", peer=ipg, msg_id=carol_msg, participant=ialice_for_carol)
    check("owner deletes one reaction of a member (updates + push)", r._ == "updates" and cnt() == 1 and len(pushed) > n1)
    check("owner deletes all reactions of a member", (await call(cc, "messages.deleteParticipantReactions", peer=ipg, participant=ialice_for_carol)) is not None and cnt() == 0)
    check("reaction deletion needs a group peer", err_of(await call(cc, "messages.deleteParticipantReactions", peer=ialice_p, participant=ialice_p)) == "PEER_ID_INVALID")

    check("basic group: future owner is the longest-serving member",
          (await call(cc, "messages.getFutureChatCreatorAfterLeave", peer=ipg)).id == alice["id"]
          and err_of(await call(ca5, "messages.getFutureChatCreatorAfterLeave", peer=ipg)) == "CHAT_ADMIN_REQUIRED")
    ialice_u = {"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    pw0 = {"_": "inputCheckPasswordEmpty"}
    check("basic group editChatCreator: owner only, password required, valid target",
          err_of(await call(ca5, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=pw0)) == "CHAT_ADMIN_REQUIRED"
          and err_of(await call(cc, "messages.editChatCreator", peer=ipg, user_id=icarol_u, password=pw0)) == "USER_ID_INVALID"
          and err_of(await call(cc, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=pw0)) == "PASSWORD_MISSING")
    check("editChatCreator / getFuture... on a user peer -> PEER_ID_INVALID",
          err_of(await call(cc, "messages.getFutureChatCreatorAfterLeave", peer=ialice_p)) == "PEER_ID_INVALID"
          and err_of(await call(cc, "messages.editChatCreator", peer=ialice_p, user_id=ialice_u, password=pw0)) == "PEER_ID_INVALID")
    g_, p_ = srp_mod.DEFAULT_G, srp_mod.DEFAULT_P
    x_, s1_, s2_ = 424242, b"s1" * 8, b"s2" * 8
    db.set_password(carol["id"], s1_, s2_, g_, srp_mod.p_bytes(), pow(g_, x_, p_).to_bytes(256, "big"), "h", None)
    b_secret = 0xABCDEF0123456789ABCDEF0123456789
    db.store_srp_challenge("3", 77, carol["id"], b_secret)
    srp_pw = lambda sid, A, M1: {"_": "inputCheckPasswordSRP", "srp_id": sid, "A": A, "M1": M1}
    check("editChatCreator: wrong proof -> PASSWORD_HASH_INVALID; unknown srp_id -> SRP_ID_INVALID",
          err_of(await call(cc, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=srp_pw(77, b"\x01" * 256, b"\x00" * 32))) == "PASSWORD_HASH_INVALID"
          and err_of(await call(cc, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=srp_pw(5, b"\x01" * 256, b"\x00" * 32))) == "SRP_ID_INVALID"
          and db.get_chat(grp["id"])["creator_id"] == carol["id"])
    A_, M1_ = srp_client_proof(x_, s1_, s2_, b_secret, g_, p_)
    db.store_srp_challenge("3", 77, carol["id"], b_secret)
    n2 = len(pushed)
    r = await call(cc, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=srp_pw(77, A_, M1_))
    gnew = db.get_chat(grp["id"])
    check("editChatCreator (basic group, right SRP proof): ownership moves, old owner stays admin",
          r._ == "updates" and gnew["creator_id"] == alice["id"] and db.is_chat_admin(grp["id"], carol["id"])
          and db.is_chat_admin(grp["id"], alice["id"]))
    names_ = [u._ for i, pl in pushed[n2:] for u in getattr(pl, "updates", [])]
    check("... updateChatParticipantAdmin + updateChatParticipants reach the other members",
          "updateChatParticipantAdmin" in names_ and "updateChatParticipants" in names_
          and [u._ for u in r.updates if u._ == "updateChatParticipants"])
    full = await call(ca5, "messages.getFullChat", chat_id=grp["id"])
    ptc = {p.user_id: p._ for p in full.full_chat.participants.participants}
    check("... getFullChat shows the new creator", ptc.get(alice["id"]) == "chatParticipantCreator" and ptc.get(carol["id"]) == "chatParticipantAdmin")
    check("... the proof is single-use and carol is no owner any more",
          err_of(await call(cc, "messages.editChatCreator", peer=ipg, user_id=ialice_u, password=srp_pw(77, A_, M1_))) == "CHAT_ADMIN_REQUIRED")

    # personal channel history
    pch = db.create_channel(carol["id"], "Carol news", "")
    db.get_conn().execute("UPDATE chats SET username=? WHERE id=?", ("carol_news", pch["id"])); db.get_conn().commit()
    for i in range(3):
        db.send_chat_message(carol["id"], pch["id"], f"post {i}", random_id=700 + i)
    empty = await call(ca5, "messages.getPersonalChannelHistory", user_id=icarol_u, limit=10, max_id=0, min_id=0, hash=0)
    check("getPersonalChannelHistory without a personal channel is empty", empty._ == "messages.messages" and not empty.messages)
    from velkryn.methods.db import profile_db as _pdb
    _pdb.set_personal_channel(carol["id"], pch["id"])
    ph_ = await call(ca5, "messages.getPersonalChannelHistory", user_id=icarol_u, limit=2, max_id=0, min_id=0, hash=0)
    check("getPersonalChannelHistory returns the newest posts of the channel", ph_._ == "messages.channelMessages" and ph_.count == 3
          and [x.message for x in ph_.messages] == ["post 2", "post 1"] and len(ph_.chats) == 1)
    check("getPersonalChannelHistory: bad user rejected", err_of(await call(ca5, "messages.getPersonalChannelHistory", user_id={"_": "inputUser", "user_id": 99999, "access_hash": 1}, limit=2, max_id=0, min_id=0, hash=0)) == "USER_ID_INVALID")

    # poll stats
    cb5 = FakeClient(pilt, 2, 225)
    from velkryn.methods.messages.polls import poll_of_row as _por
    _pid = _por(db.get_message(mid))["poll_id"]
    import time as _t
    ps0 = await call(ca5, "stats.getPollStats", peer=ibob, msg_id=mid)
    check("getPollStats without votes -> statsGraphError", ps0.votes_graph._ == "statsGraphError")
    for k, (uid_, dt_) in enumerate(((bob["id"], int(_t.time()) - 7200), (carol["id"], int(_t.time()) - 100), (alice["id"], int(_t.time())))):
        db.get_conn().execute("INSERT OR REPLACE INTO poll_votes (poll_id, user_id, option, date) VALUES (?,?,?,?)", (_pid, uid_, "0", dt_))
    db.get_conn().commit()
    nv = db.get_conn().execute("SELECT COUNT(*) FROM poll_votes WHERE poll_id=?", (_pid,)).fetchone()[0]
    ps = await call(ca5, "stats.getPollStats", peer=ibob, msg_id=mid)
    _gd = ps.votes_graph.json
    _gd = _gd["data"] if isinstance(_gd, dict) else _gd.data
    check("getPollStats draws the votes graph for the poll creator", nv > 0 and ps._ == "stats.pollStats" and ps.votes_graph._ == "statsGraph"
          and "Votes" in _gd
          and sum(__import__("json").loads(_gd)["columns"][1][1:]) == 3)
    check("getPollStats: only creator/admin; plain messages are not polls",
          err_of(await call(cb5, "stats.getPollStats", peer=ialice, msg_id=mid)) == "CHAT_ADMIN_REQUIRED"
          and err_of(await call(ca5, "stats.getPollStats", peer=ibob, msg_id=carol_msg)) == "MESSAGE_ID_INVALID")

asyncio.run(run())
print(f"\n{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
