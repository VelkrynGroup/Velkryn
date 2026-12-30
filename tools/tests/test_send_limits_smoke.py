"""Slowmode / join_to_send enforcement and emoji-group hash:  DISABLE_HR=1 python3 tools/tests/test_send_limits_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "send_limits_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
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
        return TL.from_dict(res) if isinstance(res, dict) else res
    a = db.create_user(phone="+10000000011", first_name="A", last_name="")
    b = db.create_user(phone="+10000000012", first_name="B", last_name="")
    db.bind_session("1", a["id"]); db.bind_session("2", b["id"])
    ca, cb = Conn(pilt, 1), Conn(pilt, 2)
    for k, c in (("1", ca), ("2", cb)): pilt.clients.setdefault(k, set()).add(c)
    chat = db.create_chat(a["id"], "g", [b["id"]])
    peer = {"_": "inputPeerChat", "chat_id": chat["id"]}
    r = await call(cb, "messages.sendMessage", peer=peer, message="1", random_id=1)
    check("no slowmode: first send ok", getattr(r, "error_message", "") == "")
    r = await call(cb, "messages.sendMessage", peer=peer, message="2", random_id=2)
    check("no slowmode: second send ok", getattr(r, "error_message", "") == "")
    db.set_chat_flags(chat["id"], slowmode_seconds=30)
    r = await call(cb, "messages.sendMessage", peer=peer, message="3", random_id=3)
    check("slowmode: member blocked (SLOWMODE_WAIT)", getattr(r, "error_message", "").startswith("SLOWMODE_WAIT_"))
    r = await call(ca, "messages.sendMessage", peer=peer, message="4", random_id=4)
    check("slowmode: creator exempt", getattr(r, "error_message", "") == "")
    db.get_conn().execute("UPDATE messages SET date = date - 100 WHERE to_chat_id = ?", (chat["id"],)); db.get_conn().commit()
    r = await call(cb, "messages.sendMessage", peer=peer, message="5", random_id=5)
    check("slowmode: allowed after interval", getattr(r, "error_message", "") == "")
    from velkryn.methods.messages import send_limits
    c2 = dict(db.get_chat(chat["id"])); c2["join_to_send"] = 1
    stranger = db.create_user(phone="+10000000013", first_name="C", last_name="")
    check("join_to_send: guest refused", (send_limits.check(stranger, "chat", c2) or {}).get("error_message") == "CHAT_GUEST_SEND_FORBIDDEN")
    check("join_to_send: member passes", send_limits.check(b, "chat", {**c2, "slowmode_seconds": 0}) is None)
    r = await call(ca, "messages.getEmojiGroups", hash=0)
    check("getEmojiGroups answers", getattr(r, "_", "") in ("messages.emojiGroups",))
    # archive folder in getDialogs
    r = await call(ca, "messages.getDialogs", offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=50, hash=0)
    check("getDialogs main list has the group", any(getattr(d.peer, "chat_id", None) == chat["id"] or getattr(d.peer, "channel_id", None) == chat["id"] for d in r.dialogs))
    await call(ca, "folders.editPeerFolders", folder_peers=[{"_": "inputFolderPeer", "peer": peer, "folder_id": 1}])
    r = await call(ca, "messages.getDialogs", offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=50, hash=0)
    check("archived chat leaves main list", not any(getattr(d.peer, "chat_id", None) == chat["id"] for d in r.dialogs))
    r = await call(ca, "messages.getDialogs", folder_id=1, offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=50, hash=0)
    check("folder_id=1 lists it with folder_id", [getattr(d, "folder_id", None) for d in r.dialogs if getattr(d.peer, "chat_id", None) == chat["id"]] == [1])
    # channels.getMessages: reply / pinned
    mg = db.create_channel(a["id"], "mg", "", megagroup=True)
    db.get_conn().execute("INSERT OR IGNORE INTO chat_participants (chat_id, user_id, inviter_id, is_creator, date) VALUES (?,?,?,0,0)", (mg["id"], b["id"], a["id"])); db.get_conn().commit()
    ipeer = {"_": "inputPeerChannel", "channel_id": mg["id"], "access_hash": mg["access_hash"]}
    ichan = {"_": "inputChannel", "channel_id": mg["id"], "access_hash": mg["access_hash"]}
    await call(ca, "messages.sendMessage", peer=ipeer, message="root", random_id=21)
    root = db.get_conn().execute("SELECT MAX(id) FROM messages WHERE to_chat_id=?", (mg["id"],)).fetchone()[0]
    await call(ca, "messages.sendMessage", peer=ipeer, message="re", random_id=22, reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": root})
    child = db.get_conn().execute("SELECT MAX(id) FROM messages WHERE to_chat_id=?", (mg["id"],)).fetchone()[0]
    r = await call(ca, "channels.getMessages", channel=ichan, id=[{"_": "inputMessageReplyTo", "id": child}])
    check("getMessages ReplyTo resolves the parent", [getattr(x, "id", None) for x in r.messages] == [root])
    await call(ca, "messages.updatePinnedMessage", peer=ipeer, id=root)
    r = await call(ca, "channels.getMessages", channel=ichan, id=[{"_": "inputMessagePinned"}])
    check("getMessages Pinned resolves the pin", [getattr(x, "id", None) for x in r.messages] == [root])
    # send as
    import velkryn.methods.db.channels_db as chdb
    bc = db.create_channel(a["id"], "bc", "", megagroup=False)
    chdb.set_linked_chat(bc["id"], mg["id"])
    r = await call(ca, "channels.getSendAs", peer=ipeer)
    got = [(p.peer._, getattr(p.peer, "channel_id", getattr(p.peer, "user_id", None))) for p in r.peers]
    check("getSendAs: self + group (anonymous) + linked channel", got == [("peerUser", a["id"]), ("peerChannel", mg["id"]), ("peerChannel", bc["id"])])
    r = await call(cb, "channels.getSendAs", peer=ipeer)
    check("getSendAs: plain member gets only self", [p.peer._ for p in r.peers] == ["peerUser"])
    ibc = {"_": "inputPeerChannel", "channel_id": bc["id"], "access_hash": bc["access_hash"]}
    await call(ca, "messages.sendMessage", peer=ipeer, message="as channel", random_id=31, send_as=ibc)
    row = db.get_conn().execute("SELECT * FROM messages WHERE to_chat_id=? ORDER BY id DESC LIMIT 1", (mg["id"],)).fetchone()
    check("send_as stored on the message", row["send_as_chat_id"] == bc["id"] and row["from_user_id"] == a["id"])
    h = await call(cb, "messages.getHistory", peer=ipeer, offset_id=0, offset_date=0, add_offset=0, limit=20, max_id=0, min_id=0, hash=0)
    shown = [x for x in h.messages if getattr(x, "message", "") == "as channel"]
    check("history shows the message from the channel (from_id peerChannel)", shown and shown[0].from_id._ == "peerChannel" and shown[0].from_id.channel_id == bc["id"])
    r = await call(ca, "messages.sendMessage", peer=ipeer, message="bad", random_id=32, send_as={"_": "inputPeerChannel", "channel_id": 999999, "access_hash": 1})
    check("foreign identity -> SEND_AS_PEER_INVALID", getattr(r, "error_message", "") == "SEND_AS_PEER_INVALID")
    r = await call(cb, "messages.sendMessage", peer=ipeer, message="bad2", random_id=33, send_as=ibc)
    check("member cannot send as the channel", getattr(r, "error_message", "") == "SEND_AS_PEER_INVALID")
    await call(ca, "messages.saveDefaultSendAs", peer=ipeer, send_as=ibc)
    await call(ca, "messages.sendMessage", peer=ipeer, message="default", random_id=34)
    row = db.get_conn().execute("SELECT * FROM messages WHERE to_chat_id=? ORDER BY id DESC LIMIT 1", (mg["id"],)).fetchone()
    check("saved default send_as is used", row["send_as_chat_id"] == bc["id"])
    await call(ca, "messages.saveDefaultSendAs", peer=ipeer, send_as={"_": "inputPeerSelf"})
    await call(ca, "messages.sendMessage", peer=ipeer, message="self", random_id=35)
    row = db.get_conn().execute("SELECT * FROM messages WHERE to_chat_id=? ORDER BY id DESC LIMIT 1", (mg["id"],)).fetchone()
    check("default reset to self", row["send_as_chat_id"] is None)
    # paid searchPosts
    import velkryn.methods.payments.payments as pay
    now = int(__import__("time").time())
    for i in range(10):
        db.get_conn().execute("INSERT INTO search_posts_log (user_id, query, date) VALUES (?,?,?)", (a["id"], f"q{i}", now))
    db.get_conn().commit()
    r = await call(ca, "channels.searchPosts", hashtag="foo", offset_rate=0, offset_peer={"_": "inputPeerEmpty"}, offset_id=0, limit=10, allow_paid_stars=10)
    check("paid searchPosts without Stars -> BALANCE_TOO_LOW", getattr(r, "error_message", "") == "BALANCE_TOO_LOW")
    pay._add(a["id"], 25, "topup", 0, None)
    r = await call(ca, "channels.searchPosts", hashtag="foo", offset_rate=0, offset_peer={"_": "inputPeerEmpty"}, offset_id=0, limit=10, allow_paid_stars=10)
    check("paid searchPosts charges 10 Stars", getattr(r, "_", "") == "messages.messagesSlice" and pay.balance_of(a["id"]) == 15)
    r = await call(ca, "channels.searchPosts", hashtag="foo", offset_rate=0, offset_peer={"_": "inputPeerEmpty"}, offset_id=0, limit=10, allow_paid_stars=10)
    check("the same query again is free", pay.balance_of(a["id"]) == 15)
    r = await call(ca, "payments.getStarsTransactions", peer={"_": "inputPeerSelf"}, offset="", limit=20, **{})
    check("star history still renders", getattr(r, "_", "") == "payments.starsStatus")
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
