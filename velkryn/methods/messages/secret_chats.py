"""Secret chats (MTProto 2.0 end-to-end encrypted chats): 10 messages.* methods.

  handshake   requestEncryption, acceptEncryption, discardEncryption
  traffic     sendEncrypted, sendEncryptedFile, sendEncryptedService
  signals     setEncryptedTyping, readEncryptedHistory
  delivery    receivedQueue
  moderation  reportEncryptedSpam

The server never sees plaintext: it only stores DH halves (g_a / g_b), the key fingerprint and opaque
``bytes`` blobs.  Every message goes into a per-recipient queue with a per-user, monotonically increasing
``qts``; the recipient is pushed ``updateNewEncryptedMessage`` and confirms with ``receivedQueue(max_qts)``.
Unconfirmed messages are delivered by updates.getDifference (``pending_for``) - see ``current_qts``.

Chat states: waiting (requested, not yet accepted) -> active -> discarded (or waiting/requested -> discarded).
Encrypted files (``InputEncryptedFile*``) are stored in ``encrypted_files`` as they were uploaded (already
encrypted by the client) and returned as ``encryptedFile`` (dc_id=2).
"""
from __future__ import annotations

import os
import secrets
import time

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL
from velkryn.utils.gen_primes import CURRENT_DH_PRIME

_H = None
_PILT = None

MAX_ENC_DATA = 256 * 1024
# requestEncryption flood protection: at most REQ_PER_HOUR new chats per hour from one user and REQ_WAITING_PER_PEER
# unanswered ("waiting") requests to the same person; beyond that FLOOD_WAIT_x.
REQ_PER_HOUR = int(os.environ.get("VELKRYN_SECRET_REQ_PER_HOUR", "30"))
REQ_WAITING_PER_PEER = int(os.environ.get("VELKRYN_SECRET_WAITING_PER_PEER", "5"))
# privacy key ("Who can add me to chats") that gates strangers opening a secret chat with a user
PRIVACY_KEY = "ChatInvite"
DH_SAFE_BITS = 64
DC_ID = 2

_P = CURRENT_DH_PRIME


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def _now() -> int:
    return int(time.time())


def _q(sql: str, params=()):
    return db.get_conn().execute(sql, params)


def _exec(sql: str, params=()):
    conn = db.get_conn()
    cur = conn.execute(sql, params)
    conn.commit()
    return cur


def _ok(v: bool = True) -> dict:
    return {"_": "boolTrue" if v else "boolFalse"}


def g(o, name, default=None):
    v = getattr(o, name, None)
    return default if v is None else v


def _rand63() -> int:
    return secrets.randbits(62) | 1


def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS encrypted_chats (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            access_hash     INTEGER NOT NULL,
            admin_id        INTEGER NOT NULL,
            participant_id  INTEGER NOT NULL,
            random_id       INTEGER NOT NULL,
            g_a             BLOB NOT NULL,
            g_b             BLOB,
            key_fingerprint INTEGER,
            state           TEXT NOT NULL DEFAULT 'waiting',
            date            INTEGER NOT NULL,
            discarded_by    INTEGER,
            history_deleted INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_encrypted_chats_users ON encrypted_chats(admin_id, participant_id);
        CREATE TABLE IF NOT EXISTS encrypted_qts (
            user_id INTEGER PRIMARY KEY,
            qts     INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS encrypted_files (
            id              INTEGER PRIMARY KEY,
            access_hash     INTEGER NOT NULL,
            size            INTEGER NOT NULL,
            key_fingerprint INTEGER NOT NULL,
            data            BLOB NOT NULL,
            chat_id         INTEGER
        );
        CREATE TABLE IF NOT EXISTS encrypted_messages (
            to_user_id   INTEGER NOT NULL,
            qts          INTEGER NOT NULL,
            chat_id      INTEGER NOT NULL,
            from_user_id INTEGER NOT NULL,
            random_id    INTEGER NOT NULL,
            date         INTEGER NOT NULL,
            data         BLOB NOT NULL,
            file_id      INTEGER,
            is_service   INTEGER NOT NULL DEFAULT 0,
            acked        INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (to_user_id, qts)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_encrypted_messages_rid
            ON encrypted_messages(chat_id, from_user_id, random_id);
        CREATE TABLE IF NOT EXISTS encrypted_reads (
            chat_id  INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,
            max_date INTEGER NOT NULL,
            PRIMARY KEY (chat_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS encrypted_chat_events (
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            date    INTEGER NOT NULL,
            PRIMARY KEY (user_id, chat_id)
        );
        CREATE TABLE IF NOT EXISTS encrypted_reports (
            chat_id     INTEGER NOT NULL,
            reporter_id INTEGER NOT NULL,
            date        INTEGER NOT NULL,
            PRIMARY KEY (chat_id, reporter_id)
        );
        """
    )
    # databases created before files were tied to their chat
    db._ensure_columns(conn, "encrypted_files", {"chat_id": "INTEGER"})
    conn.commit()


# --------------------------------------------------------------------------
# storage helpers
# --------------------------------------------------------------------------

def _chat(chat_id: int):
    r = _q("SELECT * FROM encrypted_chats WHERE id=?", (chat_id,)).fetchone()
    return dict(r) if r else None


def current_qts(user_id: int) -> int:
    """qts a client of this user must report in updates.state (getState / getDifference): the user's own
    secret-chat counter, never below the shared counter that other qts-carrying updates draw from."""
    r = _q("SELECT qts FROM encrypted_qts WHERE user_id=?", (user_id,)).fetchone()
    return max(r[0] if r else 0, db.get_global_qts())


def _next_qts(user_id: int) -> int:
    conn = db.get_conn()
    q = current_qts(user_id) + 1
    conn.execute("INSERT INTO encrypted_qts (user_id, qts) VALUES (?, ?) "
                 "ON CONFLICT(user_id) DO UPDATE SET qts = excluded.qts", (user_id, q))
    conn.commit()
    return q


def _log_event(user_id: int, chat_id: int) -> None:
    """Remember that `user_id` was told about a state change of this chat (replayed by getDifference)."""
    _exec("INSERT INTO encrypted_chat_events (user_id, chat_id, date) VALUES (?,?,?) "
          "ON CONFLICT(user_id, chat_id) DO UPDATE SET date = excluded.date", (user_id, chat_id, _now()))


def _file_tl(file_id):
    if not file_id:
        return TL.from_dict({"_": "encryptedFileEmpty"})
    r = _q("SELECT * FROM encrypted_files WHERE id=?", (file_id,)).fetchone()
    if r is None:
        return TL.from_dict({"_": "encryptedFileEmpty"})
    return TL.from_dict({"_": "encryptedFile", "id": r["id"], "access_hash": r["access_hash"], "size": r["size"],
                         "dc_id": DC_ID, "key_fingerprint": r["key_fingerprint"]})


def _message_tl(row) -> TL:
    if row["is_service"]:
        return TL.from_dict({"_": "encryptedMessageService", "random_id": row["random_id"], "chat_id": row["chat_id"],
                             "date": row["date"], "bytes": bytes(row["data"])})
    return TL.from_dict({"_": "encryptedMessage", "random_id": row["random_id"], "chat_id": row["chat_id"],
                         "date": row["date"], "bytes": bytes(row["data"]), "file": _file_tl(row["file_id"])})


def pending_for(user_id: int, from_qts: int = 0) -> list:
    """Unconfirmed messages (qts > from_qts) as ``[(EncryptedMessage TL, qts)]`` for updates.getDifference
    (``new_encrypted_messages`` takes the TL objects)."""
    rows = _q("SELECT * FROM encrypted_messages WHERE to_user_id=? AND qts>? AND acked=0 ORDER BY qts",
              (user_id, from_qts)).fetchall()
    return [(_message_tl(r), r["qts"]) for r in rows]


def chats_for_pending(pending: list) -> list:
    """Chat rows of the messages returned by pending_for()."""
    ids = {m.chat_id for m, _q in pending}
    return [c for c in (_chat(i) for i in sorted(ids)) if c is not None]


def chat_updates_since(user_id: int, date: int) -> list:
    """``updateEncryption`` objects (chat as the user must see it now) for chats whose state changed for this
    user at or after `date` - what updates.getDifference puts into other_updates."""
    out = []
    for r in _q("SELECT chat_id, date FROM encrypted_chat_events WHERE user_id=? AND date>=? ORDER BY date, chat_id",
                (user_id, max(0, date or 0))).fetchall():
        c = _chat(r["chat_id"])
        if c is not None:
            out.append(TL.from_dict({"_": "updateEncryption", "chat": chat_tl(c, user_id), "date": r["date"]}))
    return out


def difference_users(user_id: int, pending: list, events: list) -> set:
    """User ids a client needs to render `pending` messages and `events` (the chat partners)."""
    ids = {user_id}
    for c in chats_for_pending(pending):
        ids |= {c["admin_id"], c["participant_id"]}
    for u in events:
        if getattr(u, "_", "") == "updatePhoneCall":      # pending call (velkryn/methods/phone/calls.py)
            pc = u.phone_call
            ids |= {x for x in (getattr(pc, "admin_id", None), getattr(pc, "participant_id", None)) if x}
            continue
        c = _chat(u.chat.id) if getattr(u.chat, "id", None) else None
        if c is not None:
            ids |= {c["admin_id"], c["participant_id"]}
    return ids


def file_bytes_for(me: dict, file_id: int, access_hash: int):
    """Bytes of an encrypted file for upload.getFile(inputEncryptedFileLocation), or None. The caller must know
    id + access_hash and belong to the chat the file was uploaded to (files stored before chat_id existed: hash only)."""
    r = _q("SELECT data, access_hash, chat_id FROM encrypted_files WHERE id=?", (file_id,)).fetchone()
    if r is None or r["access_hash"] != access_hash:
        return None
    if r["chat_id"] is not None:
        c = _chat(r["chat_id"])
        if c is None or me["id"] not in (c["admin_id"], c["participant_id"]):
            return None
    return bytes(r["data"])


def chat_tl(c: dict, viewer_id: int) -> TL:
    """EncryptedChat as ``viewer_id`` must see it."""
    st = c["state"]
    if st == "discarded":
        d = {"_": "encryptedChatDiscarded", "id": c["id"]}
        if c["history_deleted"]:
            d["history_deleted"] = True
        return TL.from_dict(d)
    base = {"id": c["id"], "access_hash": c["access_hash"], "date": c["date"],
            "admin_id": c["admin_id"], "participant_id": c["participant_id"]}
    if st == "waiting":
        if viewer_id == c["admin_id"]:
            return TL.from_dict({"_": "encryptedChatWaiting", **base})
        return TL.from_dict({"_": "encryptedChatRequested", **base, "g_a": bytes(c["g_a"])})
    # active: the admin gets g_b, the participant gets g_a
    half = c["g_b"] if viewer_id == c["admin_id"] else c["g_a"]
    return TL.from_dict({"_": "encryptedChat", **base, "g_a_or_b": bytes(half),
                         "key_fingerprint": c["key_fingerprint"]})


def _dh_ok(x: bytes) -> bool:
    if not x or len(x) != 256:
        return False
    v = int.from_bytes(x, "big")
    lo = 1 << (2048 - DH_SAFE_BITS)
    return 1 < v < _P - 1 and lo <= v <= _P - lo


async def _push(user_id: int, ups: list, exclude=None):
    me = db.get_user(user_id)
    if me is None:
        return
    # Both parties of every secret chat the updates concern must be in the envelope: a client that does not know the
    # other user (a fresh request / acceptance, a first message) drops the update until it re-syncs (= "re-enter the app").
    ids = {user_id}
    for u in ups:
        cid = getattr(u, "chat_id", None)
        if cid is None:
            cid = getattr(getattr(u, "chat", None), "id", None)
        if cid is None:
            cid = getattr(getattr(u, "message", None), "chat_id", None)
        row = _chat(cid) if cid is not None else None
        if row is not None:
            ids.update({row["admin_id"], row["participant_id"]})
    users = _H.users_tl_for_ids(ids, me)
    env = TL.from_dict(_H.build_updates(ups, users, [], _now()))
    try:
        if exclude is not None:
            await _PILT.push_to_users({user_id}, env, exclude_client=exclude)
        else:
            await _PILT.push_to_users({user_id}, env)
    except Exception:
        logger.exception("secret_chats push")


def _other(c: dict, uid: int) -> int:
    return c["participant_id"] if uid == c["admin_id"] else c["admin_id"]


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    add = pilt.on_message

    def need_user(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def get_chat(me, inp):
        """InputEncryptedChat -> (chat row, error)."""
        if getattr(inp, "_", "") != "inputEncryptedChat":
            return None, err(400, "CHAT_ID_INVALID")
        c = _chat(inp.chat_id)
        if c is None or me["id"] not in (c["admin_id"], c["participant_id"]) or c["access_hash"] != inp.access_hash:
            return None, err(400, "CHAT_ID_INVALID")
        return c, None

    def active_chat(me, inp):
        c, e = get_chat(me, inp)
        if e:
            return None, e
        if c["state"] == "discarded":
            return None, err(400, "ENCRYPTION_DECLINED")
        if c["state"] != "active":
            return None, err(400, "ENCRYPTION_ID_INVALID")
        return c, None

    # ================= handshake =================

    @add("messages.requestEncryption")
    async def request_encryption(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        peer = helpers.resolve_input_user(o.user_id, me)
        if peer is None or peer["id"] == me["id"] or peer.get("bot") or peer.get("deleted"):
            return err(400, "USER_ID_INVALID")
        old = _q("SELECT * FROM encrypted_chats WHERE admin_id=? AND random_id=?", (me["id"], o.random_id)).fetchone()
        if old is not None:                         # retried request
            if old["participant_id"] != peer["id"]:
                return err(400, "RANDOM_ID_DUPLICATE")
            return chat_tl(dict(old), me["id"])
        if not _dh_ok(bytes(o.g_a or b"")):
            return err(400, "DH_G_A_INVALID")
        try:
            if db.is_blocked(peer["id"], me["id"]):
                return err(400, "USER_IS_BLOCKED")
        except Exception:
            pass
        try:
            allowed = db.check_privacy(peer["id"], PRIVACY_KEY, me["id"])
        except Exception:
            allowed = True
        if not allowed:
            return err(403, "USER_PRIVACY_RESTRICTED")
        now = _now()
        recent = [r[0] for r in _q("SELECT date FROM encrypted_chats WHERE admin_id=? AND date>? ORDER BY date",
                                   (me["id"], now - 3600)).fetchall()]
        if len(recent) >= REQ_PER_HOUR:
            return err(420, "FLOOD_WAIT_%d" % max(1, recent[0] + 3600 - now + 1))
        waiting = _q("SELECT COUNT(*) FROM encrypted_chats WHERE admin_id=? AND participant_id=? AND state='waiting'",
                     (me["id"], peer["id"])).fetchone()[0]
        if waiting >= REQ_WAITING_PER_PEER:
            return err(420, "FLOOD_WAIT_60")
        cur = _exec("INSERT INTO encrypted_chats (access_hash, admin_id, participant_id, random_id, g_a, state, date) "
                    "VALUES (?,?,?,?,?, 'waiting', ?)",
                    (_rand63(), me["id"], peer["id"], o.random_id, bytes(o.g_a), _now()))
        c = _chat(cur.lastrowid)
        _log_event(peer["id"], c["id"])
        _log_event(me["id"], c["id"])
        await _push(peer["id"], [TL.from_dict({"_": "updateEncryption", "chat": chat_tl(c, peer["id"]),
                                               "date": c["date"]})])
        return chat_tl(c, me["id"])

    @add("messages.acceptEncryption")
    async def accept_encryption(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_chat(me, o.peer)
        if e:
            return e
        if c["participant_id"] != me["id"]:
            return err(400, "CHAT_ID_INVALID")
        if c["state"] == "discarded":
            return err(400, "ENCRYPTION_ALREADY_DECLINED")
        if c["state"] == "active":
            return err(400, "ENCRYPTION_ALREADY_ACCEPTED")
        if not _dh_ok(bytes(o.g_b or b"")):
            return err(400, "G_B_INVALID")
        _exec("UPDATE encrypted_chats SET state='active', g_b=?, key_fingerprint=? WHERE id=? AND state='waiting'",
              (bytes(o.g_b), o.key_fingerprint, c["id"]))
        c = _chat(c["id"])
        d = _now()
        _log_event(c["admin_id"], c["id"])
        _log_event(me["id"], c["id"])
        await _push(c["admin_id"], [TL.from_dict({"_": "updateEncryption", "chat": chat_tl(c, c["admin_id"]),
                                                  "date": d})])
        await _push(me["id"], [TL.from_dict({"_": "updateEncryption", "chat": chat_tl(c, me["id"]), "date": d})],
                    exclude=client)
        return chat_tl(c, me["id"])

    @add("messages.discardEncryption")
    async def discard_encryption(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c = _chat(o.chat_id)
        if c is None or me["id"] not in (c["admin_id"], c["participant_id"]):
            return err(400, "CHAT_ID_INVALID")
        if c["state"] == "discarded":
            return err(400, "ENCRYPTION_ALREADY_DECLINED")
        dh = bool(g(o, "delete_history", False))
        _exec("UPDATE encrypted_chats SET state='discarded', discarded_by=?, history_deleted=? WHERE id=?",
              (me["id"], 1 if dh else 0, c["id"]))
        if dh:
            _exec("DELETE FROM encrypted_messages WHERE chat_id=?", (c["id"],))
            _exec("DELETE FROM encrypted_files WHERE chat_id=?", (c["id"],))     # only this chat's files
        c = _chat(c["id"])
        _log_event(_other(c, me["id"]), c["id"])
        _log_event(me["id"], c["id"])
        await _push(_other(c, me["id"]), [TL.from_dict({
            "_": "updateEncryption", "chat": chat_tl(c, _other(c, me["id"])), "date": _now()})])
        return _ok()

    # ================= signals =================

    @add("messages.setEncryptedTyping")
    async def set_encrypted_typing(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = active_chat(me, request.obj.peer)
        if e:
            return e
        ty = request.obj.typing
        if ty is True or getattr(ty, "_", None) == "boolTrue":
            await _push(_other(c, me["id"]), [TL.from_dict({"_": "updateEncryptedChatTyping", "chat_id": c["id"]})])
        return _ok()

    @add("messages.readEncryptedHistory")
    async def read_encrypted_history(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = active_chat(me, o.peer)
        if e:
            return e
        if o.max_date is None or o.max_date < 0:
            return err(400, "MAX_DATE_INVALID")
        _exec("INSERT INTO encrypted_reads (chat_id, user_id, max_date) VALUES (?,?,?) "
              "ON CONFLICT(chat_id, user_id) DO UPDATE SET max_date = MAX(max_date, excluded.max_date)",
              (c["id"], me["id"], o.max_date))
        await _push(_other(c, me["id"]), [TL.from_dict({
            "_": "updateEncryptedMessagesRead", "chat_id": c["id"], "max_date": o.max_date, "date": _now()})])
        return _ok()

    # ================= traffic =================

    def resolve_file(me, inp, c):
        """InputEncryptedFile -> (file_id | None, error). Files belong to the chat they were uploaded to."""
        t = getattr(inp, "_", "")
        if t in ("inputEncryptedFileEmpty", ""):
            return None, None
        if t in ("inputEncryptedFileUploaded", "inputEncryptedFileBigUploaded"):
            data = db.assemble_file(inp.id)
            if not data:
                return None, err(400, "FILE_PARTS_INVALID")
            fid = _rand63()
            _exec("INSERT INTO encrypted_files (id, access_hash, size, key_fingerprint, data, chat_id) VALUES (?,?,?,?,?,?)",
                  (fid, _rand63(), len(data), inp.key_fingerprint, data, c["id"]))
            return fid, None
        if t == "inputEncryptedFile":
            r = _q("SELECT id, chat_id FROM encrypted_files WHERE id=? AND access_hash=?", (inp.id, inp.access_hash)).fetchone()
            if r is None or r["chat_id"] not in (None, c["id"]):
                return None, err(400, "FILE_ID_INVALID")
            return r[0], None
        return None, err(400, "FILE_ID_INVALID")

    def deliver(me, c, o, file_id, service):
        """Queue the message for the other side. Returns (date, file_id, row, is_new)."""
        data = bytes(o.data or b"")
        if not data or len(data) > MAX_ENC_DATA:
            return None, err(400, "DATA_INVALID")
        if not o.random_id:
            return None, err(400, "RANDOM_ID_INVALID")
        dup = _q("SELECT * FROM encrypted_messages WHERE chat_id=? AND from_user_id=? AND random_id=?",
                 (c["id"], me["id"], o.random_id)).fetchone()
        if dup is not None:
            return (dict(dup), False), None
        to = _other(c, me["id"])
        qts = _next_qts(to)
        d = _now()
        _exec("INSERT INTO encrypted_messages (to_user_id, qts, chat_id, from_user_id, random_id, date, data, "
              "file_id, is_service) VALUES (?,?,?,?,?,?,?,?,?)",
              (to, qts, c["id"], me["id"], o.random_id, d, data, file_id, 1 if service else 0))
        row = _q("SELECT * FROM encrypted_messages WHERE to_user_id=? AND qts=?", (to, qts)).fetchone()
        return (dict(row), True), None

    async def send_common(client, request, with_file: bool, service: bool):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = active_chat(me, o.peer)
        if e:
            return e
        file_id = None
        if with_file:
            file_id, e = resolve_file(me, o.file, c)
            if e:
                return e
        res, e = deliver(me, c, o, file_id, service)
        if e:
            return e
        row, is_new = res
        if is_new:
            await _push(row["to_user_id"], [TL.from_dict({
                "_": "updateNewEncryptedMessage", "message": _message_tl(row), "qts": row["qts"]})])
        if with_file:
            return {"_": "messages.sentEncryptedFile", "date": row["date"], "file": _file_tl(row["file_id"])}
        return {"_": "messages.sentEncryptedMessage", "date": row["date"]}

    @add("messages.uploadEncryptedFile")
    async def upload_encrypted_file(client, request, session_id):
        """Store an already-encrypted file for a secret chat without sending a message yet.
        The returned `encryptedFile` is later referenced by `inputEncryptedFile` in sendEncryptedFile."""
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = active_chat(me, o.peer)
        if e:
            return e
        file_id, e = resolve_file(me, o.file, c)
        if e:
            return e
        return _file_tl(file_id)

    @add("messages.sendEncrypted")
    async def send_encrypted(client, request, session_id):
        return await send_common(client, request, False, False)

    @add("messages.sendEncryptedFile")
    async def send_encrypted_file(client, request, session_id):
        return await send_common(client, request, True, False)

    @add("messages.sendEncryptedService")
    async def send_encrypted_service(client, request, session_id):
        return await send_common(client, request, False, True)

    # ================= delivery / moderation =================

    @add("messages.receivedQueue")
    async def received_queue(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        mq = request.obj.max_qts
        if mq is None or mq < 0 or mq > current_qts(me["id"]):
            return err(400, "MAX_QTS_INVALID")
        rows = _q("SELECT qts, random_id FROM encrypted_messages WHERE to_user_id=? AND qts<=? AND acked=0 "
                  "ORDER BY qts", (me["id"], mq)).fetchall()
        # confirmed messages leave the queue (the row stays only to dedupe a retried send)
        _exec("UPDATE encrypted_messages SET acked=1, data=x'', file_id=NULL WHERE to_user_id=? AND qts<=? AND acked=0",
              (me["id"], mq))
        from velkryn.tl.types import Long
        return [Long(r["random_id"]) for r in rows]      # Vector<long>

    @add("messages.reportEncryptedSpam")
    async def report_encrypted_spam(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = get_chat(me, request.obj.peer)
        if e:
            return e
        _exec("INSERT OR REPLACE INTO encrypted_reports (chat_id, reporter_id, date) VALUES (?,?,?)",
              (c["id"], me["id"], _now()))
        return _ok()
