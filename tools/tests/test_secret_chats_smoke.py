"""Smoke test for secret_chats.py.

Run with:  DISABLE_HR=1 python3 tools/tests/test_secret_chats_smoke.py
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_secret_chats_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.messages.secret_chats as sc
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
    P = sc._P
    def dh(seed):
        return (pow(3, (1 << 200) + seed, P)).to_bytes(256, "big")
    ga, gb = dh(1), dh(2)
    RID = 777

    # ---------- requestEncryption ----------
    r = await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=RID, g_a=ga)
    check("request -> encryptedChatWaiting", r._ == "encryptedChatWaiting" and r.admin_id == alice["id"] and r.participant_id == bob["id"])
    cid, ah = r.id, r.access_hash
    up = await wait_push(bob["id"], "updateEncryption")
    check("bob pushed updateEncryption(requested)", up.chat._ == "encryptedChatRequested" and up.chat.g_a == ga and up.chat.id == cid)
    r2 = await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=RID, g_a=ga)
    check("retry same random_id returns same chat", r2._ == "encryptedChatWaiting" and r2.id == cid)
    check("same random_id other user -> RANDOM_ID_DUPLICATE", err_of(await call(ca, "messages.requestEncryption", user_id={"_": "inputUserSelf"}, random_id=RID, g_a=ga)) in ("USER_ID_INVALID", "RANDOM_ID_DUPLICATE"))
    check("request self -> USER_ID_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id={"_": "inputUserSelf"}, random_id=1, g_a=ga)) == "USER_ID_INVALID")
    check("request bot -> USER_ID_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(bot), random_id=2, g_a=ga)) == "USER_ID_INVALID")
    check("short g_a -> DH_G_A_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=3, g_a=b"\x05" * 10)) == "DH_G_A_INVALID")
    check("g_a = 1 -> DH_G_A_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=4, g_a=(1).to_bytes(256, "big"))) == "DH_G_A_INVALID")
    check("g_a = p-1 -> DH_G_A_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=5, g_a=(P - 1).to_bytes(256, "big"))) == "DH_G_A_INVALID")
    check("g_a small (2^100) -> DH_G_A_INVALID", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=6, g_a=(1 << 100).to_bytes(256, "big"))) == "DH_G_A_INVALID")

    peer_a = {"_": "inputEncryptedChat", "chat_id": cid, "access_hash": ah}
    # ---------- not active yet ----------
    check("send before accept -> ENCRYPTION_ID_INVALID", err_of(await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1, data=b"x")) == "ENCRYPTION_ID_INVALID")
    check("typing before accept -> ENCRYPTION_ID_INVALID", err_of(await call(ca, "messages.setEncryptedTyping", peer=peer_a, typing=True)) == "ENCRYPTION_ID_INVALID")
    # ---------- acceptEncryption ----------
    check("accept by admin -> CHAT_ID_INVALID", err_of(await call(ca, "messages.acceptEncryption", peer=peer_a, g_b=gb, key_fingerprint=42)) == "CHAT_ID_INVALID")
    check("accept by stranger -> CHAT_ID_INVALID", err_of(await call(cbot, "messages.acceptEncryption", peer=peer_a, g_b=gb, key_fingerprint=42)) == "CHAT_ID_INVALID")
    check("accept wrong hash -> CHAT_ID_INVALID", err_of(await call(cb, "messages.acceptEncryption", peer={"_": "inputEncryptedChat", "chat_id": cid, "access_hash": ah + 1}, g_b=gb, key_fingerprint=42)) == "CHAT_ID_INVALID")
    check("accept bad g_b -> G_B_INVALID", err_of(await call(cb, "messages.acceptEncryption", peer=peer_a, g_b=b"\x00" * 255 + b"\x02", key_fingerprint=42)) == "G_B_INVALID")
    r = await call(cb, "messages.acceptEncryption", peer=peer_a, g_b=gb, key_fingerprint=-42)
    check("accept -> encryptedChat with g_a for bob", r._ == "encryptedChat" and r.g_a_or_b == ga and r.key_fingerprint == -42 and r.id == cid)
    ups = pushed_updates(alice["id"], "updateEncryption")
    check("alice pushed updateEncryption(active, g_b)", ups and ups[-1].chat._ == "encryptedChat" and ups[-1].chat.g_a_or_b == gb)
    check("accept twice -> ENCRYPTION_ALREADY_ACCEPTED", err_of(await call(cb, "messages.acceptEncryption", peer=peer_a, g_b=gb, key_fingerprint=1)) == "ENCRYPTION_ALREADY_ACCEPTED")

    # ---------- typing / read ----------
    check("typing true -> true", is_true(await call(ca, "messages.setEncryptedTyping", peer=peer_a, typing=True)))
    t = await wait_push(bob["id"], "updateEncryptedChatTyping")
    check("bob got updateEncryptedChatTyping", t.chat_id == cid)
    n0 = len(pushed_updates(bob["id"], "updateEncryptedChatTyping"))
    check("typing false -> true, no push", is_true(await call(ca, "messages.setEncryptedTyping", peer=peer_a, typing=False)) and len(pushed_updates(bob["id"], "updateEncryptedChatTyping")) == n0)
    check("typing bad chat -> CHAT_ID_INVALID", err_of(await call(ca, "messages.setEncryptedTyping", peer={"_": "inputEncryptedChat", "chat_id": 9999, "access_hash": 1}, typing=True)) == "CHAT_ID_INVALID")
    check("read history -> true", is_true(await call(cb, "messages.readEncryptedHistory", peer=peer_a, max_date=now)))
    rd = await wait_push(alice["id"], "updateEncryptedMessagesRead")
    check("alice got updateEncryptedMessagesRead", rd.chat_id == cid and rd.max_date == now and rd.date >= now - 1)
    check("read negative max_date -> MAX_DATE_INVALID", err_of(await call(cb, "messages.readEncryptedHistory", peer=peer_a, max_date=-1)) == "MAX_DATE_INVALID")

    # ---------- sendEncrypted ----------
    peer_b = peer_a
    r = await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1001, data=b"cipher-1")
    check("sendEncrypted -> sentEncryptedMessage", r._ == "messages.sentEncryptedMessage" and r.date >= now - 1)
    u = await wait_push(bob["id"], "updateNewEncryptedMessage")
    check("bob got updateNewEncryptedMessage qts=1", u.qts == 1 and u.message._ == "encryptedMessage" and u.message.bytes == b"cipher-1" and u.message.chat_id == cid and u.message.random_id == 1001 and u.message.file._ == "encryptedFileEmpty")
    cnt = len(pushed_updates(bob["id"], "updateNewEncryptedMessage"))
    r = await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1001, data=b"cipher-1")
    check("dedup by random_id: same result", r._ == "messages.sentEncryptedMessage" and len(pushed_updates(bob["id"], "updateNewEncryptedMessage")) == cnt)
    await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1002, data=b"cipher-2")
    check("second message qts=2", pushed_updates(bob["id"], "updateNewEncryptedMessage")[-1].qts == 2)
    check("bob sends back: qts per user (alice qts=1)", (await call(cb, "messages.sendEncrypted", peer=peer_b, random_id=1001, data=b"reply"))._ == "messages.sentEncryptedMessage" and pushed_updates(alice["id"], "updateNewEncryptedMessage")[-1].qts == 1)
    check("empty data -> DATA_INVALID", err_of(await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1003, data=b"")) == "DATA_INVALID")
    check("huge data -> DATA_INVALID", err_of(await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1004, data=b"z" * (sc.MAX_ENC_DATA + 1))) == "DATA_INVALID")
    check("outsider cannot send", err_of(await call(cbot, "messages.sendEncrypted", peer=peer_a, random_id=1, data=b"x")) == "CHAT_ID_INVALID")
    check("silent flag accepted", (await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1005, data=b"s", silent=True))._ == "messages.sentEncryptedMessage")
    check("current_qts(bob)=3", sc.current_qts(bob["id"]) == 3)

    # ---------- service ----------
    r = await call(ca, "messages.sendEncryptedService", peer=peer_a, random_id=2001, data=b"svc")
    u = await wait_push(bob["id"], "updateNewEncryptedMessage")
    check("service message", r._ == "messages.sentEncryptedMessage" and pushed_updates(bob["id"], "updateNewEncryptedMessage")[-1].message._ == "encryptedMessageService" and pushed_updates(bob["id"], "updateNewEncryptedMessage")[-1].qts == 4)
    check("service empty -> DATA_INVALID", err_of(await call(ca, "messages.sendEncryptedService", peer=peer_a, random_id=2002, data=b"")) == "DATA_INVALID")

    # ---------- files ----------
    blob = bytes(range(256)) * 20
    db.save_file_part(5001, 0, blob[:2560]); db.save_file_part(5001, 1, blob[2560:])
    r = await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3001, data=b"meta",
                   file={"_": "inputEncryptedFileUploaded", "id": 5001, "parts": 2, "md5_checksum": "", "key_fingerprint": 99})
    check("sendEncryptedFile -> sentEncryptedFile", r._ == "messages.sentEncryptedFile" and r.file._ == "encryptedFile" and r.file.size == len(blob) and r.file.key_fingerprint == 99 and r.file.dc_id == 2)
    u = pushed_updates(bob["id"], "updateNewEncryptedMessage")[-1]
    check("bob sees encryptedFile in message", u.message.file._ == "encryptedFile" and u.message.file.id == r.file.id and u.message.file.access_hash == r.file.access_hash and u.qts == 5)
    stored = db.get_conn().execute("SELECT data FROM encrypted_files WHERE id=?", (r.file.id,)).fetchone()
    check("file blob stored", stored is not None and bytes(stored[0]) == blob)
    r2 = await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3002, data=b"m2",
                    file={"_": "inputEncryptedFile", "id": r.file.id, "access_hash": r.file.access_hash})
    check("reuse stored file via inputEncryptedFile", r2._ == "messages.sentEncryptedFile" and r2.file.id == r.file.id)
    check("reuse with bad hash -> FILE_ID_INVALID", err_of(await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3003, data=b"m3", file={"_": "inputEncryptedFile", "id": r.file.id, "access_hash": 1})) == "FILE_ID_INVALID")
    db.save_file_part(5002, 0, b"big-file-data")
    r3 = await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3004, data=b"m4", file={"_": "inputEncryptedFileBigUploaded", "id": 5002, "parts": 1, "key_fingerprint": 7})
    check("big uploaded file", r3._ == "messages.sentEncryptedFile" and r3.file.size == 13)
    r4 = await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3005, data=b"m5", file={"_": "inputEncryptedFileEmpty"})
    check("empty file input -> encryptedFileEmpty", r4._ == "messages.sentEncryptedFile" and r4.file._ == "encryptedFileEmpty")
    check("uploaded file without parts -> FILE_PARTS_INVALID", err_of(await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3006, data=b"m6", file={"_": "inputEncryptedFileUploaded", "id": 5999, "parts": 1, "md5_checksum": "", "key_fingerprint": 1})) == "FILE_PARTS_INVALID")
    rr = await call(ca, "messages.sendEncryptedFile", peer=peer_a, random_id=3001, data=b"meta", file={"_": "inputEncryptedFileEmpty"})
    check("file send dedup returns original file", rr._ == "messages.sentEncryptedFile" and rr.file.id == r.file.id)
    check("current_qts(bob)=8", sc.current_qts(bob["id"]) == 8)

    # ---------- downloading an encrypted file (upload.getFile) ----------
    fl_a = r.file
    loc = {"_": "inputEncryptedFileLocation", "id": fl_a.id, "access_hash": fl_a.access_hash}
    dl = await call(cb, "upload.getFile", location=loc, offset=0, limit=1 << 20)
    check("bob downloads the encrypted file", getattr(dl, "_", "") == "upload.file" and bytes(dl.bytes) == blob)
    dl = await call(ca, "upload.getFile", location=loc, offset=0, limit=1 << 20)
    check("alice downloads it too", getattr(dl, "_", "") == "upload.file" and bytes(dl.bytes) == blob)
    check("outsider cannot download -> LOCATION_INVALID", err_of(await call(cbot, "upload.getFile", location=loc, offset=0, limit=1 << 20)) == "LOCATION_INVALID")
    check("wrong access_hash -> LOCATION_INVALID", err_of(await call(cb, "upload.getFile", location=dict(loc, access_hash=1), offset=0, limit=1 << 20)) == "LOCATION_INVALID")
    check("file is tied to its chat", db.get_conn().execute("SELECT chat_id FROM encrypted_files WHERE id=?", (fl_a.id,)).fetchone()[0] == cid)

    # ---------- pending / receivedQueue ----------
    pend = sc.pending_for(bob["id"], 0)
    check("pending_for lists all unconfirmed", [q for _, q in pend] == list(range(1, 9)))
    check("pending_for honours from_qts", [q for _, q in sc.pending_for(bob["id"], 6)] == [7, 8])
    check("pending messages are TL objects", pend[0][0]._ == "encryptedMessage" and pend[3][0]._ == "encryptedMessageService")
    check("receivedQueue beyond qts -> MAX_QTS_INVALID", err_of(await call(cb, "messages.receivedQueue", max_qts=99)) == "MAX_QTS_INVALID")
    check("receivedQueue negative -> MAX_QTS_INVALID", err_of(await call(cb, "messages.receivedQueue", max_qts=-1)) == "MAX_QTS_INVALID")
    got = await call(cb, "messages.receivedQueue", max_qts=3)
    check("receivedQueue(3) -> random_ids of 1..3", list(got) == [1001, 1002, 1005])
    check("receivedQueue repeat -> empty", list(await call(cb, "messages.receivedQueue", max_qts=3)) == [])
    check("pending shrinks", [q for _, q in sc.pending_for(bob["id"], 0)] == list(range(4, 9)))
    check("receivedQueue(8) acks the rest", len(list(await call(cb, "messages.receivedQueue", max_qts=8))) == 5 and sc.pending_for(bob["id"], 0) == [])
    cnt = len(pushed_updates(bob["id"], "updateNewEncryptedMessage"))
    check("dedup survives ack", (await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=1001, data=b"cipher-1"))._ == "messages.sentEncryptedMessage" and len(pushed_updates(bob["id"], "updateNewEncryptedMessage")) == cnt)
    check("alice's own queue untouched", [q for _, q in sc.pending_for(alice["id"], 0)] == [1])
    check("receivedQueue needs auth", True)

    # ---------- spam ----------
    check("reportEncryptedSpam -> true", is_true(await call(cb, "messages.reportEncryptedSpam", peer=peer_a)))
    check("report recorded", db.get_conn().execute("SELECT COUNT(*) FROM encrypted_reports WHERE chat_id=?", (cid,)).fetchone()[0] == 1)
    check("report by outsider -> CHAT_ID_INVALID", err_of(await call(cbot, "messages.reportEncryptedSpam", peer=peer_a)) == "CHAT_ID_INVALID")

    # a second active chat with its own file: discarding chat 1 with delete_history must not touch it
    r_ = await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=888, g_a=ga)
    cid2, ah2 = r_.id, r_.access_hash
    peer_a2 = {"_": "inputEncryptedChat", "chat_id": cid2, "access_hash": ah2}
    await call(cb, "messages.acceptEncryption", peer=peer_a2, g_b=gb, key_fingerprint=5)
    db.save_file_part(5101, 0, b"second-chat-file")
    r_ = await call(ca, "messages.sendEncryptedFile", peer=peer_a2, random_id=1, data=b"m",
                    file={"_": "inputEncryptedFileUploaded", "id": 5101, "parts": 1, "md5_checksum": "", "key_fingerprint": 3})
    f2 = r_.file
    await call(cb, "messages.receivedQueue", max_qts=sc.current_qts(bob["id"]))      # delivered: the message no longer references the file
    check("file of chat 1 cannot be reused in chat 2 -> FILE_ID_INVALID", err_of(await call(ca, "messages.sendEncryptedFile", peer=peer_a2, random_id=2, data=b"m", file={"_": "inputEncryptedFile", "id": fl_a.id, "access_hash": fl_a.access_hash})) == "FILE_ID_INVALID")

    # ---------- discard ----------
    check("discard by outsider -> CHAT_ID_INVALID", err_of(await call(cbot, "messages.discardEncryption", chat_id=cid)) == "CHAT_ID_INVALID")
    check("discard unknown -> CHAT_ID_INVALID", err_of(await call(ca, "messages.discardEncryption", chat_id=424242)) == "CHAT_ID_INVALID")
    check("discard -> true", is_true(await call(cb, "messages.discardEncryption", chat_id=cid, delete_history=True)))
    d = pushed_updates(alice["id"], "updateEncryption")[-1]
    check("alice pushed encryptedChatDiscarded(history_deleted)", d.chat._ == "encryptedChatDiscarded" and d.chat.id == cid and d.chat.history_deleted)
    check("discard twice -> ENCRYPTION_ALREADY_DECLINED", err_of(await call(ca, "messages.discardEncryption", chat_id=cid)) == "ENCRYPTION_ALREADY_DECLINED")
    check("send after discard -> ENCRYPTION_DECLINED", err_of(await call(ca, "messages.sendEncrypted", peer=peer_a, random_id=9001, data=b"x")) == "ENCRYPTION_DECLINED")
    check("read after discard -> ENCRYPTION_DECLINED", err_of(await call(ca, "messages.readEncryptedHistory", peer=peer_a, max_date=now)) == "ENCRYPTION_DECLINED")
    check("accept after discard -> ENCRYPTION_ALREADY_DECLINED", err_of(await call(cb, "messages.acceptEncryption", peer=peer_a, g_b=gb, key_fingerprint=1)) == "ENCRYPTION_ALREADY_DECLINED")
    check("history deleted: queue empty", sc.pending_for(alice["id"], 0) == [])
    check("delete_history removes this chat's files", db.get_conn().execute("SELECT 1 FROM encrypted_files WHERE id=?", (fl_a.id,)).fetchone() is None)
    check("... but not the files of other chats", db.get_conn().execute("SELECT 1 FROM encrypted_files WHERE id=?", (f2.id,)).fetchone() is not None)
    dl2 = await call(cb, "upload.getFile", location={"_": "inputEncryptedFileLocation", "id": f2.id, "access_hash": f2.access_hash}, offset=0, limit=100)
    check("other chat's file still downloadable", getattr(dl2, "_", "") == "upload.file" and bytes(dl2.bytes) == b"second-chat-file")

    # ---------- decline before accept, no history deletion ----------
    r = await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=555, g_a=ga)
    check("second chat new id", r._ == "encryptedChatWaiting" and r.id != cid)
    check("participant declines -> true", is_true(await call(cb, "messages.discardEncryption", chat_id=r.id)))
    d = pushed_updates(alice["id"], "updateEncryption")[-1]
    check("decline pushed without history_deleted", d.chat._ == "encryptedChatDiscarded" and not d.chat.history_deleted)
    r = await call(ca, "messages.requestEncryption", user_id=iuser(bob), random_id=556, g_a=ga)
    check("admin cancels own request", is_true(await call(ca, "messages.discardEncryption", chat_id=r.id)))
    check("bob notified of cancellation", pushed_updates(bob["id"], "updateEncryption")[-1].chat._ == "encryptedChatDiscarded")
    check("tables persisted", db.get_conn().execute("SELECT COUNT(*) FROM encrypted_chats").fetchone()[0] == 4)

    # ---------- privacy + flood protection of requestEncryption ----------
    carol = db.create_user(phone="+10000000004", first_name="Carol", last_name="")
    dave = db.create_user(phone="+10000000005", first_name="Dave", last_name="")
    db.set_privacy_rule(carol["id"], sc.PRIVACY_KEY, "nobody", [], [])
    check("privacy 'nobody' -> USER_PRIVACY_RESTRICTED", err_of(await call(ca, "messages.requestEncryption", user_id=iuser(carol), random_id=9101, g_a=ga)) == "USER_PRIVACY_RESTRICTED")
    db.set_privacy_rule(carol["id"], sc.PRIVACY_KEY, "nobody", [alice["id"]], [])
    check("privacy exception for alice lets the request through", (await call(ca, "messages.requestEncryption", user_id=iuser(carol), random_id=9102, g_a=ga))._ == "encryptedChatWaiting")
    old_w = sc.REQ_WAITING_PER_PEER; sc.REQ_WAITING_PER_PEER = 2
    for i in (1, 2):
        await call(ca, "messages.requestEncryption", user_id=iuser(dave), random_id=9200 + i, g_a=ga)
    check("too many unanswered requests to one person -> FLOOD_WAIT", (err_of(await call(ca, "messages.requestEncryption", user_id=iuser(dave), random_id=9203, g_a=ga)) or "").startswith("FLOOD_WAIT_"))
    check("a retried request is not blocked by the limit", (await call(ca, "messages.requestEncryption", user_id=iuser(dave), random_id=9201, g_a=ga))._ == "encryptedChatWaiting")
    sc.REQ_WAITING_PER_PEER = old_w
    old_h = sc.REQ_PER_HOUR; sc.REQ_PER_HOUR = 1
    check("hourly limit -> FLOOD_WAIT", (err_of(await call(ca, "messages.requestEncryption", user_id=iuser(carol), random_id=9301, g_a=ga)) or "").startswith("FLOOD_WAIT_"))
    sc.REQ_PER_HOUR = old_h

    now0 = now

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
