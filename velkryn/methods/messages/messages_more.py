"""Even more messages.* methods (scheduled, auto-delete, quick replies, fact checks, forum topics, ...).

New methods (35) + three upgraded stubs:

  scheduled     getScheduledMessages, deleteScheduledMessages, sendScheduledMessages
                (+ real getScheduledHistory; sendMessage(schedule_date=...) stores the request and a background
                 task delivers it when due; has_scheduled in dialog/full objects)
  auto-delete   setHistoryTTL, setDefaultHistoryTTL (+ real getDefaultHistoryTTL); a sweeper deletes expired messages
  quick replies getQuickReplies, checkQuickReplyShortcut, editQuickReplyShortcut, deleteQuickReplyShortcut,
                reorderQuickReplies, getQuickReplyMessages, sendQuickReplyMessages, deleteQuickReplyMessages
                (+ sendMessage(quick_reply_shortcut=...) stores a template message)
  fact checks   getFactCheck, editFactCheck, deleteFactCheck (message.factcheck is filled through message_extras)
  forum topics  createForumTopic, editForumTopic, getForumTopics, getForumTopicsByID, updatePinnedForumTopic,
                reorderPinnedForumTopics, deleteTopicHistory
  misc          reportMessagesDelivery, togglePeerTranslations, toggleDialogFilterTags, saveDefaultSendAs,
                getRecentLocations, deletePhoneCallHistory, getEmojiGameInfo, requestUrlAuth, acceptUrlAuth,
                getSponsoredMessages, viewSponsoredMessage, clickSponsoredMessage

Hooks used from __main__: has_scheduled, ttl_for, translations_disabled (full objects / dialogs).
Handlers are put into the existing chain (wrapping handlers[name][0]) so older callers keep working.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

import asyncio
import hashlib
import json
import os
import re
import time
from io import BytesIO
from types import SimpleNamespace

from loguru import logger

from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf
import velkryn.db as db
import velkryn.methods.db.contacts_db as cdb
import velkryn.methods.messages.discussion as discussion_mod
import velkryn.methods.messages.messages_ext as mx

_H = None
_PILT = None
DAY = 86400
ONLINE_DATE = 0x7FFFFFFE          # schedule_date "when online"
MAX_SCHEDULED_PER_PEER = 100
MAX_SCHEDULE_AHEAD = 366 * DAY
MAX_TTL = 366 * DAY
MAX_QR_SHORTCUTS = 100
MAX_QR_MESSAGES = 20
MAX_PINNED_TOPICS = 5
TOPIC_COLORS = (0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F)
GENERAL_ID = 1
QR_NAME_RE = re.compile(r"^\w{1,32}$", re.UNICODE)
SWEEP_SECONDS = float(os.environ.get("VELKRYN_MSG_SWEEP_SECONDS", "3"))
TTL_SWEEP_SECONDS = 15


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(o, name, default=None):
    v = getattr(o, name, None)
    return default if v is None else v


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


def _bool(v):
    """TL Bool object / python bool / None -> bool | None."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    return getattr(v, "_", None) == "boolTrue"


def _tg_hash(ids) -> int:
    """Telegram's usual 64-bit list hash (signed)."""
    m = (1 << 64) - 1
    h = 0
    for i in ids:
        h = (h ^ (h >> 21)) & m
        h = (h ^ (h << 35)) & m
        h = (h ^ (h >> 4)) & m
        h = (h + int(i)) & m
    return h - (1 << 64) if h >= (1 << 63) else h


def _fill(o):
    """Add flag words so a plain dict can be encoded as a TL request (see tools/test_*_smoke.py)."""
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            _fill(v)
    elif isinstance(o, list):
        for v in o:
            _fill(v)
    return o


def _make_req(name: str, **fields):
    fields = {k: v for k, v in fields.items() if v is not None}
    return TL.decode(BytesIO(TL.encode(_fill({"_": name, **fields}))))


def _plain(entities) -> list:
    return [e._get_recursive_dict() if isinstance(e, TL) else e for e in (entities or [])]


def _entities_tl(raw):
    if not raw:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    return [TL.from_dict(dict(e)) for e in data] or None


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sched_msgs (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            peer_kind     TEXT NOT NULL,
            peer_id       INTEGER NOT NULL,
            text          TEXT NOT NULL DEFAULT '',
            entities      TEXT,
            schedule_date INTEGER NOT NULL,
            random_id     INTEGER,
            raw           BLOB NOT NULL,
            created       INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sched_due ON sched_msgs(schedule_date);
        CREATE INDEX IF NOT EXISTS idx_sched_peer ON sched_msgs(user_id, peer_kind, peer_id);

        CREATE TABLE IF NOT EXISTS history_ttl (
            peer_kind TEXT NOT NULL,
            a         INTEGER NOT NULL,
            b         INTEGER NOT NULL DEFAULT 0,
            period    INTEGER NOT NULL,
            set_by    INTEGER,
            date      INTEGER NOT NULL,
            PRIMARY KEY (peer_kind, a, b)
        );
        CREATE TABLE IF NOT EXISTS default_history_ttl (
            user_id INTEGER PRIMARY KEY,
            period  INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quick_replies (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  INTEGER NOT NULL,
            shortcut TEXT NOT NULL,
            pos      INTEGER NOT NULL DEFAULT 0,
            UNIQUE (user_id, shortcut)
        );
        CREATE TABLE IF NOT EXISTS quick_reply_msgs (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            qr_id    INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,
            text     TEXT NOT NULL DEFAULT '',
            entities TEXT,
            date     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_qr_msgs ON quick_reply_msgs(qr_id);

        CREATE TABLE IF NOT EXISTS fact_checks (
            msg_id    INTEGER PRIMARY KEY,
            text      TEXT NOT NULL,
            entities  TEXT,
            country   TEXT NOT NULL,
            editor_id INTEGER,
            hash      INTEGER NOT NULL,
            date      INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS forum_topics (
            chat_id       INTEGER NOT NULL,
            id            INTEGER NOT NULL,
            title         TEXT NOT NULL,
            icon_color    INTEGER NOT NULL,
            icon_emoji_id INTEGER,
            closed        INTEGER NOT NULL DEFAULT 0,
            hidden        INTEGER NOT NULL DEFAULT 0,
            pinned        INTEGER NOT NULL DEFAULT 0,
            pin_order     INTEGER NOT NULL DEFAULT 0,
            creator_id    INTEGER,
            date          INTEGER NOT NULL,
            PRIMARY KEY (chat_id, id)
        );

        CREATE TABLE IF NOT EXISTS peer_translations_off (
            user_id   INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS default_send_as (
            user_id    INTEGER NOT NULL,
            peer_kind  TEXT NOT NULL,
            peer_id    INTEGER NOT NULL,
            send_as_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS msg_more_user_flags (
            user_id     INTEGER PRIMARY KEY,
            filter_tags INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS delivery_reports (
            user_id INTEGER NOT NULL,
            msg_id  INTEGER NOT NULL,
            push    INTEGER NOT NULL DEFAULT 0,
            date    INTEGER NOT NULL,
            PRIMARY KEY (user_id, msg_id)
        );
        """
    )
    conn.commit()


# --------------------------------------------------------------------------
# generic helpers
# --------------------------------------------------------------------------

def _is_admin(chat: dict, uid: int) -> bool:
    return chat["creator_id"] == uid or db.is_chat_admin(chat["id"], uid)


def _admin_right(chat: dict, uid: int, right: str) -> bool:
    if chat["creator_id"] == uid:
        return True
    if not db.is_chat_admin(chat["id"], uid):
        return False
    try:
        rights = db.get_participant_admin_rights(chat["id"], uid) or {}
    except Exception:
        rights = {}
    return bool(rights.get(right, True))


def _peer_tl(kind: str, target: dict) -> TL:
    return mx._peer_tl(kind, target)


def _peer_dict(kind: str, pid: int) -> dict:
    if kind == "user":
        return {"_": "peerUser", "user_id": pid}
    chat = db.get_chat(pid)
    return _H.peer_dict_for_chat(chat) if chat is not None else {"_": "peerChat", "chat_id": pid}


def _users(ids, me):
    return _H.users_tl_for_ids(set(ids) | {me["id"]}, me)


def _empty_updates() -> TL:
    return mx._empty_updates()


def _updates(ups: list, users: list, chats: list, date: int | None = None) -> dict:
    return _H.build_updates(ups, users, chats, date or _now())


async def _push_me(client, me, ups: list, chats=None, extra_users=()):
    users = _users({me["id"], *extra_users}, me)
    env = TL.from_dict(_H.build_updates(ups, users, chats or [], _now()))
    await client.server.push_to_users({me["id"]}, env, exclude_client=client)


def _system_client():
    return SimpleNamespace(server=_PILT, layer=None, auth_data=SimpleNamespace(auth_key_id="system"))


def _client_for(user_id: int):
    keys = db.get_sessions_for_user(user_id)
    if not keys:
        return None
    return SimpleNamespace(server=_PILT, layer=None, auth_data=SimpleNamespace(auth_key_id=keys[0]))


def _canon(me_id: int, kind: str, target_id: int):
    if kind == "user":
        a, b = sorted((me_id, target_id))
        return "user", a, b
    return "chat", target_id, 0


# --------------------------------------------------------------------------
# hooks for __main__ (dialogs / full objects / messages)
# --------------------------------------------------------------------------

def has_scheduled(user_id: int, kind: str, peer_id: int) -> bool:
    try:
        return _q("SELECT 1 FROM sched_msgs WHERE user_id=? AND peer_kind=? AND peer_id=? LIMIT 1",
                  (user_id, kind, peer_id)).fetchone() is not None
    except Exception:
        return False


def ttl_for(user_id: int, kind: str, peer_id: int):
    try:
        k, a, b = _canon(user_id, kind, peer_id)
        r = _q("SELECT period FROM history_ttl WHERE peer_kind=? AND a=? AND b=?", (k, a, b)).fetchone()
        return r[0] if r and r[0] else None
    except Exception:
        return None


def translations_disabled(user_id: int, kind: str, peer_id: int) -> bool:
    try:
        return _q("SELECT 1 FROM peer_translations_off WHERE user_id=? AND peer_kind=? AND peer_id=?",
                  (user_id, kind, peer_id)).fetchone() is not None
    except Exception:
        return False


def _msg_ttl(row: dict, viewer_id: int):
    if row.get("to_chat_id"):
        return ttl_for(viewer_id, "chat", row["to_chat_id"])
    other = row["to_user_id"] if row["from_user_id"] == viewer_id else row["from_user_id"]
    return ttl_for(viewer_id, "user", other)


def _factcheck_row(msg_id: int):
    r = _q("SELECT * FROM fact_checks WHERE msg_id=?", (msg_id,)).fetchone()
    return dict(r) if r else None


def _factcheck_tl(fc: dict | None):
    if not fc:
        return None
    return TL.from_dict({
        "_": "factCheck", "country": fc["country"], "hash": fc["hash"],
        "text": TL.from_dict({"_": "textWithEntities", "text": fc["text"],
                              "entities": _entities_tl(fc["entities"]) or []}),
    })


_orig_extras = None
_orig_action = None


def _extras(row: dict, viewer_id: int) -> dict:
    ex = _orig_extras(row, viewer_id) if _orig_extras else {}
    try:
        if not row.get("action_type"):
            fc = _factcheck_tl(_factcheck_row(row["id"]))
            if fc is not None:
                ex["factcheck"] = fc
            ttl = _msg_ttl(row, viewer_id)
            if ttl:
                ex["ttl_period"] = ttl
    except Exception:
        logger.exception("messages_more.extras")
    return ex


def _action(action_type: str, data: dict):
    if action_type == "set_ttl":
        return TL.from_dict({"_": "messageActionSetMessagesTTL", "period": int(data.get("period", 0))})
    if action_type == "topic_create":
        d = {"_": "messageActionTopicCreate", "title": data.get("title", ""), "icon_color": data.get("icon_color", 0)}
        if data.get("icon_emoji_id"):
            d["icon_emoji_id"] = data["icon_emoji_id"]
        return TL.from_dict(d)
    if action_type == "topic_edit":
        d = {"_": "messageActionTopicEdit"}
        if data.get("title") is not None:
            d["title"] = data["title"]
        if data.get("icon_emoji_id") is not None:
            d["icon_emoji_id"] = data["icon_emoji_id"]
        if data.get("closed") is not None:
            d["closed"] = bool(data["closed"])
        if data.get("hidden") is not None:
            d["hidden"] = bool(data["hidden"])
        return TL.from_dict(d)
    return _orig_action(action_type, data) if _orig_action else None


# --------------------------------------------------------------------------
# scheduled messages
# --------------------------------------------------------------------------

def _sched_tl(row: dict) -> TL:
    me_id = row["user_id"]
    d = {
        "_": "message", "out": True, "id": row["id"],
        "from_id": TL.from_dict({"_": "peerUser", "user_id": me_id}),
        "peer_id": TL.from_dict(_peer_dict(row["peer_kind"], row["peer_id"])),
        "date": row["schedule_date"], "message": row["text"],
    }
    ents = _entities_tl(row["entities"])
    if ents:
        d["entities"] = ents
    if row["peer_kind"] == "chat":
        chat = db.get_chat(row["peer_id"])
        d["post"] = bool(chat is not None and chat["kind"] == "broadcast")
    return TL.from_dict(d)


def _sched_pack(me: dict, rows: list[dict]) -> dict:
    uids, chats, seen = {me["id"]}, [], set()
    for r in rows:
        if r["peer_kind"] == "user":
            uids.add(r["peer_id"])
        elif r["peer_id"] not in seen:
            seen.add(r["peer_id"])
            c = db.get_chat(r["peer_id"])
            if c is not None:
                chats.append(TL.from_dict(_H.chat_or_channel_tl(c, me["id"])))
    return {"_": "messages.messages", "messages": [_sched_tl(r) for r in rows], "topics": [],
            "chats": chats, "users": _H.users_tl_for_ids(uids, me)}


def _sched_rows(me_id: int, kind: str, pid: int, ids=None) -> list[dict]:
    rows = [dict(r) for r in _q(
        "SELECT * FROM sched_msgs WHERE user_id=? AND peer_kind=? AND peer_id=? ORDER BY schedule_date DESC, id DESC",
        (me_id, kind, pid)).fetchall()]
    if ids is not None:
        want = set(ids)
        rows = [r for r in rows if r["id"] in want]
    return rows


def _send_error(me, kind, target):
    if kind == "user":
        if target["id"] != me["id"] and db.is_blocked(target["id"], me["id"]):
            return err(403, "USER_IS_BLOCKED")
        return None
    if (not db.is_chat_member(target["id"], me["id"])) or target.get("migrated_to_id"):
        return err(400, "PEER_ID_INVALID")
    if _is_admin(target, me["id"]):
        return None
    if target["kind"] == "broadcast":
        return err(403, "CHAT_WRITE_FORBIDDEN")
    if (target.get("default_banned_rights") or {}).get("send_messages"):
        return err(403, "CHAT_WRITE_FORBIDDEN")
    ban = db.get_chat_ban(target["id"], me["id"])
    if ban is not None and ban["rights"].get("send_messages"):
        return err(403, "CHAT_WRITE_FORBIDDEN")
    return None


async def _deliver(row: dict, client=None):
    """Send one scheduled message now through the regular sendMessage handler. Returns (ok, sent_id|None, error)."""
    sid = row["id"]
    if _exec("DELETE FROM sched_msgs WHERE id=?", (sid,)).rowcount == 0:
        return False, None, None  # somebody else delivered / deleted it
    me = db.get_user(row["user_id"])
    client = client or _client_for(row["user_id"])
    if me is None or client is None:
        # no live session: put it back, try again later
        _exec("INSERT INTO sched_msgs (id, user_id, peer_kind, peer_id, text, entities, schedule_date, random_id, raw, created) "
              "VALUES (?,?,?,?,?,?,?,?,?,?)",
              (sid, row["user_id"], row["peer_kind"], row["peer_id"], row["text"], row["entities"],
               row["schedule_date"], row["random_id"], row["raw"], row["created"]))
        return False, None, None
    req = TL.decode(BytesIO(row["raw"]))
    req.schedule_date = None
    old_seen = cdb.get_last_seen(me["id"])
    try:
        res = await _ORIG_SEND(client, SimpleNamespace(obj=req, message_id=1, seq_no=0), 0)
    finally:
        if old_seen is not None:  # a scheduled send must not make the user look online
            cdb.touch_last_seen(me["id"], old_seen)
    res = TL.from_dict(res) if isinstance(res, dict) else res
    if getattr(res, "_", "") == "rpc_error":
        logger.warning("scheduled message {sid} failed: {e}", sid=sid, e=res.error_message)
        await _push_deleted(client, me, row, [], [sid])
        return False, None, res
    sent_id = getattr(res, "id", None)
    if sent_id is None:
        for u in getattr(res, "updates", []) or []:
            if getattr(u, "_", "") == "updateMessageID":
                sent_id = u.id
    await _push_deleted(client, me, row, [sent_id] if sent_id else [], [sid], res)
    return True, sent_id, res


async def _push_deleted(client, me, row, sent_ids, ids, sent_res=None):
    d = {"_": "updateDeleteScheduledMessages", "peer": TL.from_dict(_peer_dict(row["peer_kind"], row["peer_id"])),
         "messages": ids}
    if sent_ids:
        d["sent_messages"] = sent_ids
    ups, users, chats = [], None, None
    # The delivery runs on a synthetic client, so the RPC result of the real send (the sent message itself)
    # never reaches the sender's live connection. Push it together with the "scheduled message gone" update,
    # otherwise the message just vanishes from the sender's chat until the next getDifference.
    try:
        kind = getattr(sent_res, "_", "")
        if kind == "updateShortSentMessage" and sent_ids:
            m = db.get_message(sent_ids[0])
            if m is not None:
                ups.append(TL.from_dict({"_": "updateNewMessage", "message": _H.row_to_tl_message(m, me["id"]),
                                         "pts": sent_res.pts, "pts_count": sent_res.pts_count}))
        elif kind in ("updates", "updatesCombined"):
            ups = [u for u in (sent_res.updates or []) if getattr(u, "_", "") != "updateMessageID"]
            users, chats = list(sent_res.users or []), list(sent_res.chats or [])
    except Exception:
        logger.exception("scheduled message: could not build the sent-message update")
        ups = []
    ups.append(TL.from_dict(d))
    extra = {row["peer_id"]} if row["peer_kind"] == "user" else ()
    if users is None:
        await _push_me(client, me, ups, None, extra)
    else:
        env = TL.from_dict(_H.build_updates(ups, users, chats, _now()))
        await client.server.push_to_users({me["id"]}, env, exclude_client=client)


async def run_due(now: int | None = None) -> int:
    """Deliver every scheduled message that is due. Returns the number of delivered messages."""
    now = now or _now()
    rows = [dict(r) for r in _q(
        "SELECT * FROM sched_msgs WHERE schedule_date <= ? OR schedule_date = ? ORDER BY schedule_date, id",
        (now, ONLINE_DATE)).fetchall()]
    n = 0
    for row in rows:
        try:
            ok, _, _ = await _deliver(row)
            n += 1 if ok else 0
        except Exception:
            logger.exception("scheduled delivery failed")
    return n


# --------------------------------------------------------------------------
# auto-delete sweeper
# --------------------------------------------------------------------------

async def sweep_ttl(now: int | None = None) -> int:
    now = now or _now()
    total = 0
    for t in [dict(r) for r in _q("SELECT * FROM history_ttl WHERE period > 0").fetchall()]:
        cutoff = now - t["period"]
        if t["peer_kind"] == "user":
            rows = _q("SELECT id, from_user_id FROM messages WHERE to_chat_id IS NULL AND action_type IS NULL AND date <= ? "
                      "AND ((from_user_id=? AND to_user_id=?) OR (from_user_id=? AND to_user_id=?)) ORDER BY id LIMIT 200",
                      (cutoff, t["a"], t["b"], t["b"], t["a"])).fetchall()
        else:
            rows = _q("SELECT id, from_user_id FROM messages WHERE to_chat_id=? AND action_type IS NULL AND date <= ? "
                      "ORDER BY id LIMIT 200", (t["a"], cutoff)).fetchall()
        if not rows:
            continue
        by_sender: dict[int, list[int]] = {}
        for r in rows:
            by_sender.setdefault(r["from_user_id"], []).append(r["id"])
        deleted = []
        for sender, ids in by_sender.items():
            deleted += [d["id"] for d in db.delete_messages(sender, ids)]
        if not deleted:
            continue
        total += len(deleted)
        try:
            await _notify_deleted(t, deleted)
        except Exception:
            logger.exception("ttl sweep notify failed")
    return total


async def _notify_deleted(t: dict, ids: list[int]):
    sysc = _system_client()
    if t["peer_kind"] == "user":
        me = db.get_user(t["a"])
        if me is None:
            return
        upd = TL.from_dict({"_": "updateDeleteMessages", "messages": ids, "pts": 0, "pts_count": len(ids)})
        await _H.sync_updates(sysc, [upd], _H.users_tl_for_ids({t["a"], t["b"]}, me), [], _now())
        return
    chat = db.get_chat(t["a"])
    if chat is None:
        return
    members = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
    anchor = db.get_user(chat["creator_id"]) or db.get_user(members[0])
    if chat["kind"] in mx.CHANNEL_KINDS:
        upd = TL.from_dict({"_": "updateDeleteChannelMessages", "channel_id": chat["id"], "messages": ids,
                            "pts": db.bump_chat_pts(chat["id"], len(ids)), "pts_count": len(ids)})
    else:
        upd = TL.from_dict({"_": "updateDeleteMessages", "messages": ids, "pts": 0, "pts_count": len(ids)})
    await _H.sync_updates(sysc, [upd], _H.users_tl_for_ids(set(members), anchor),
                          [TL.from_dict(_H.chat_or_channel_tl(chat, anchor["id"]))], _now())


async def _background(pilt):
    last_ttl = 0.0
    while True:
        try:
            await asyncio.sleep(SWEEP_SECONDS)
            await run_due()
            if time.monotonic() - last_ttl >= TTL_SWEEP_SECONDS:
                last_ttl = time.monotonic()
                await sweep_ttl()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("messages_more background loop")


# --------------------------------------------------------------------------
# quick replies helpers
# --------------------------------------------------------------------------

def _qr_list(uid: int) -> list[dict]:
    return [dict(r) for r in _q("SELECT * FROM quick_replies WHERE user_id=? ORDER BY pos, id", (uid,)).fetchall()]


def _qr_msgs(qr_id: int) -> list[dict]:
    return [dict(r) for r in _q("SELECT * FROM quick_reply_msgs WHERE qr_id=? ORDER BY id", (qr_id,)).fetchall()]


def _qr_tl(qr: dict) -> TL:
    msgs = _qr_msgs(qr["id"])
    return TL.from_dict({"_": "quickReply", "shortcut_id": qr["id"], "shortcut": qr["shortcut"],
                         "top_message": msgs[-1]["id"] if msgs else 0, "count": len(msgs)})


def _qr_msg_tl(me_id: int, qr: dict, m: dict) -> TL:
    d = {"_": "message", "out": True, "id": m["id"],
         "from_id": TL.from_dict({"_": "peerUser", "user_id": me_id}),
         "peer_id": TL.from_dict({"_": "peerUser", "user_id": me_id}),
         "date": m["date"], "message": m["text"], "quick_reply_shortcut_id": qr["id"]}
    ents = _entities_tl(m["entities"])
    if ents:
        d["entities"] = ents
    return TL.from_dict(d)


def _qr_valid_name(name: str) -> bool:
    return bool(name) and bool(QR_NAME_RE.match(name))


# --------------------------------------------------------------------------
# forum helpers
# --------------------------------------------------------------------------

def _topic_row(chat_id: int, tid: int):
    r = _q("SELECT * FROM forum_topics WHERE chat_id=? AND id=?", (chat_id, tid)).fetchone()
    if r:
        return dict(r)
    if tid == GENERAL_ID:  # "General" always exists, state is created lazily
        return {"chat_id": chat_id, "id": GENERAL_ID, "title": "General", "icon_color": TOPIC_COLORS[0],
                "icon_emoji_id": None, "closed": 0, "hidden": 0, "pinned": 0, "pin_order": 0,
                "creator_id": None, "date": (db.get_chat(chat_id) or {}).get("date") or 0}
    return None


def _topic_top_message(chat_id: int, tid: int) -> int:
    if tid == GENERAL_ID:
        r = _q("SELECT MAX(id) FROM messages WHERE to_chat_id=? AND reply_to_top_id IS NULL "
               "AND (action_type IS NULL OR action_type NOT LIKE 'topic\\_%' ESCAPE '\\')", (chat_id,)).fetchone()
        if r and r[0]:
            return r[0]
        r = _q("SELECT MIN(id) FROM messages WHERE to_chat_id=?", (chat_id,)).fetchone()
        return (r[0] if r else 0) or 0
    r = _q("SELECT MAX(id) FROM messages WHERE to_chat_id=? AND (id=? OR reply_to_top_id=?)",
           (chat_id, tid, tid)).fetchone()
    return (r[0] if r else 0) or tid


def _topic_tl(me: dict, chat: dict, t: dict) -> TL:
    top = _topic_top_message(chat["id"], t["id"])
    d = {"_": "forumTopic", "id": t["id"], "date": t["date"], "peer": _peer_tl("chat", chat),
         "title": t["title"], "icon_color": t["icon_color"], "top_message": top,
         "read_inbox_max_id": top, "read_outbox_max_id": top, "unread_count": 0,
         "unread_mentions_count": 0, "unread_reactions_count": 0,
         "unread_poll_votes_count": __import__("velkryn.methods.messages.polls", fromlist=["x"]).topic_unread_count(me["id"], chat["id"], t["id"]),
         "from_id": TL.from_dict({"_": "peerUser", "user_id": t["creator_id"] or chat["creator_id"]}),
         "notify_settings": TL.from_dict({"_": "peerNotifySettings"}),
         "my": t["creator_id"] == me["id"], "closed": bool(t["closed"]), "pinned": bool(t["pinned"]),
         "hidden": bool(t["hidden"])}
    if t.get("icon_emoji_id"):
        d["icon_emoji_id"] = t["icon_emoji_id"]
    return TL.from_dict(d)


def _topics_pack(me: dict, chat: dict, topics: list, count: int) -> dict:
    tls, msgs, seen = [], [], set()
    for t in topics:
        if isinstance(t, int):
            tls.append(TL.from_dict({"_": "forumTopicDeleted", "id": t}))
            continue
        tl = _topic_tl(me, chat, t)
        tls.append(tl)
        if tl.top_message and tl.top_message not in seen:
            row = db.get_message(tl.top_message)
            if row is not None and row.get("to_chat_id") == chat["id"]:
                seen.add(tl.top_message)
                msgs.append(_H.row_to_tl_message(row, me["id"]))
    uids = {me["id"]}
    for m in msgs:
        fid = getattr(getattr(m, "from_id", None), "user_id", None)
        if fid:
            uids.add(fid)
    for t in topics:
        if not isinstance(t, int) and t.get("creator_id"):
            uids.add(t["creator_id"])
    return {"_": "messages.forumTopics", "count": count, "topics": tls, "messages": msgs,
            "chats": [TL.from_dict(_H.chat_or_channel_tl(chat, me["id"]))],
            "users": _H.users_tl_for_ids(uids, me), "pts": chat.get("pts", 1) or 1}


def _fact_perm(me: dict, chat: dict) -> bool:
    """Fact-checkers: VELKRYN_FACTCHECKERS (comma separated user ids, '*' = everybody);
    unset -> creators/admins of the chat the message lives in."""
    cfg = os.environ.get("VELKRYN_FACTCHECKERS", "").strip()
    if cfg == "*":
        return True
    if cfg:
        return str(me["id"]) in {x.strip() for x in cfg.split(",")}
    return _is_admin(chat, me["id"])


# --------------------------------------------------------------------------
# register
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H, _PILT, _ORIG_SEND, _orig_extras, _orig_action
    _H, _PILT = helpers, pilt
    current_user = helpers.current_user
    resolve_peer = helpers.resolve_input_peer

    def add(name):
        """Register a brand-new handler (appended to the chain)."""
        return pilt.on_message(name)

    def replace(name, factory):
        """Replace handlers[name][0] with factory(orig); keeps tests that call handlers[name][0] working."""
        chain = pilt.handlers.get(name) or []
        orig = chain[0] if chain else None
        fn = factory(orig)
        if chain:
            chain[0] = fn
        else:
            pilt.handlers[name].append(fn)

    if not getattr(mx.message_extras, "_mm_wrapped", False):
        _orig_extras, _orig_action = mx.message_extras, mx.action_tl
        _extras._mm_wrapped = True
        mx.message_extras, mx.action_tl = _extras, _action

    def need_user(client):
        me = current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def peer_or_err(me, peer):
        r = resolve_peer(peer, me)
        if r is None:
            return None, None, err(400, "PEER_ID_INVALID")
        kind, target = r
        if kind == "chat" and target.get("monoforum_of"):
            return None, None, err(400, "PEER_ID_INVALID")
        return kind, target, None

    def forum_peer(me, peer, need_admin_right: str | None = None):
        """Resolve a forum supergroup. Returns (chat, error)."""
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, e
        if kind != "chat" or target["kind"] != "megagroup":
            return None, err(400, "CHANNEL_INVALID")
        if not db.is_chat_member(target["id"], me["id"]):
            return None, err(400, "CHANNEL_PRIVATE")
        if not target.get("forum"):
            return None, err(400, "CHANNEL_FORUM_MISSING")
        if need_admin_right and not _admin_right(target, me["id"], need_admin_right):
            return None, err(403, "CHAT_ADMIN_REQUIRED")
        return target, None

    # ================= scheduled messages =================

    _chain = pilt.handlers.get("messages.sendMessage") or []
    _ORIG_SEND = _chain[0] if _chain else None

    async def _schedule(client, me, o, sd: int):
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        e = _send_error(me, kind, target)
        if e:
            return e
        now = _now()
        if sd != ONLINE_DATE:
            if sd <= now:
                return err(400, "SCHEDULE_DATE_INVALID")
            if sd > now + MAX_SCHEDULE_AHEAD:
                return err(400, "SCHEDULE_DATE_TOO_LATE")
        text = g(o, "message", "")
        if not text:
            return err(400, "MESSAGE_EMPTY")
        if len(text) > 4096:
            return err(400, "MESSAGE_TOO_LONG")
        if _q("SELECT COUNT(*) FROM sched_msgs WHERE user_id=? AND peer_kind=? AND peer_id=?",
              (me["id"], kind, target["id"])).fetchone()[0] >= MAX_SCHEDULED_PER_PEER:
            return err(400, "SCHEDULE_TOO_MUCH")
        ents = _H.with_auto_mention_entities(text, g(o, "entities", None))
        rid = g(o, "random_id", 0)
        dup = _q("SELECT * FROM sched_msgs WHERE user_id=? AND random_id=? AND random_id != 0", (me["id"], rid)).fetchone() if rid else None
        if dup is not None:
            row = dict(dup)
        else:
            cur = _exec(
                "INSERT INTO sched_msgs (user_id, peer_kind, peer_id, text, entities, schedule_date, random_id, raw, created) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (me["id"], kind, target["id"], text, json.dumps(ents) if ents else None, sd, rid, TL.encode(o), now))
            row = dict(_q("SELECT * FROM sched_msgs WHERE id=?", (cur.lastrowid,)).fetchone())
        ups = [TL.from_dict({"_": "updateMessageID", "id": row["id"], "random_id": rid}),
               TL.from_dict({"_": "updateNewScheduledMessage", "message": _sched_tl(row)})]
        users = _users({me["id"], target["id"]} if kind == "user" else {me["id"]}, me)
        chats = [TL.from_dict(_H.chat_or_channel_tl(target, me["id"]))] if kind == "chat" else []
        if dup is None:
            await _push_me(client, me, ups[1:], chats, {target["id"]} if kind == "user" else ())
        return _updates(ups, users, chats)

    async def _qr_store(client, me, o, qs):
        t = getattr(qs, "_", "")
        if t == "inputQuickReplyShortcutId":
            qr = _q("SELECT * FROM quick_replies WHERE id=? AND user_id=?", (qs.shortcut_id, me["id"])).fetchone()
            if qr is None:
                return err(400, "SHORTCUT_INVALID")
            qr, created = dict(qr), False
        else:
            name = (g(qs, "shortcut", "") or "").strip()
            if not _qr_valid_name(name):
                return err(400, "SHORTCUT_INVALID")
            r = _q("SELECT * FROM quick_replies WHERE user_id=? AND shortcut=?", (me["id"], name)).fetchone()
            created = r is None
            if created:
                if _q("SELECT COUNT(*) FROM quick_replies WHERE user_id=?", (me["id"],)).fetchone()[0] >= MAX_QR_SHORTCUTS:
                    return err(400, "QUICK_REPLIES_TOO_MUCH")
                pos = (_q("SELECT COALESCE(MAX(pos),0)+1 FROM quick_replies WHERE user_id=?", (me["id"],)).fetchone()[0])
                cur = _exec("INSERT INTO quick_replies (user_id, shortcut, pos) VALUES (?,?,?)", (me["id"], name, pos))
                r = _q("SELECT * FROM quick_replies WHERE id=?", (cur.lastrowid,)).fetchone()
            qr = dict(r)
        text = g(o, "message", "")
        if not text:
            return err(400, "MESSAGE_EMPTY")
        if len(text) > 4096:
            return err(400, "MESSAGE_TOO_LONG")
        if len(_qr_msgs(qr["id"])) >= MAX_QR_MESSAGES:
            return err(400, "QUICK_REPLIES_TOO_MUCH")
        ents = _H.with_auto_mention_entities(text, g(o, "entities", None))
        cur = _exec("INSERT INTO quick_reply_msgs (qr_id, user_id, text, entities, date) VALUES (?,?,?,?,?)",
                    (qr["id"], me["id"], text, json.dumps(ents) if ents else None, _now()))
        m = dict(_q("SELECT * FROM quick_reply_msgs WHERE id=?", (cur.lastrowid,)).fetchone())
        ups = []
        if created:
            ups.append(TL.from_dict({"_": "updateNewQuickReply", "quick_reply": _qr_tl(qr)}))
        ups.append(TL.from_dict({"_": "updateQuickReplyMessage", "message": _qr_msg_tl(me["id"], qr, m)}))
        await _push_me(client, me, ups)
        return _updates([TL.from_dict({"_": "updateMessageID", "id": m["id"], "random_id": g(o, "random_id", 0)}), *ups],
                        _users({me["id"]}, me), [])

    if _ORIG_SEND is not None:
        def _send_factory(orig):
            async def send_message(client, request, session_id):
                o = request.obj
                qs = g(o, "quick_reply_shortcut", None)
                sd = g(o, "schedule_date", 0)
                if qs is None and not sd:
                    return await orig(client, request, session_id)
                me, e = need_user(client)
                if e:
                    return e
                if qs is not None:
                    return await _qr_store(client, me, o, qs)
                return await _schedule(client, me, o, sd)
            return send_message

        replace("messages.sendMessage", _send_factory)

    def _sched_peer(me, peer):
        kind, target, e = peer_or_err(me, peer)
        return kind, target, e

    def _history_handler(_orig):
        async def get_scheduled_history(client, request, session_id):
            me, e = need_user(client)
            if e:
                return e
            kind, target, e = _sched_peer(me, request.obj.peer)
            if e:
                return e
            rows = _sched_rows(me["id"], kind, target["id"])
            return _sched_pack(me, rows)
        return get_scheduled_history

    replace("messages.getScheduledHistory", _history_handler)

    @add("messages.getScheduledMessages")
    async def get_scheduled_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = _sched_peer(me, request.obj.peer)
        if e:
            return e
        return _sched_pack(me, _sched_rows(me["id"], kind, target["id"], request.obj.id))

    @add("messages.deleteScheduledMessages")
    async def delete_scheduled_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = _sched_peer(me, request.obj.peer)
        if e:
            return e
        rows = _sched_rows(me["id"], kind, target["id"], request.obj.id)
        if not rows:
            return _empty_updates()
        ids = [r["id"] for r in rows]
        _exec(f"DELETE FROM sched_msgs WHERE id IN ({','.join('?' * len(ids))})", ids)
        upd = TL.from_dict({"_": "updateDeleteScheduledMessages", "peer": _peer_tl(kind, target), "messages": ids})
        await _push_me(client, me, [upd])
        return _updates([upd], _users({me["id"]}, me), [])

    @add("messages.sendScheduledMessages")
    async def send_scheduled_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = _sched_peer(me, request.obj.peer)
        if e:
            return e
        rows = sorted(_sched_rows(me["id"], kind, target["id"], request.obj.id), key=lambda r: (r["schedule_date"], r["id"]))
        if not rows:
            return err(400, "MESSAGE_ID_INVALID")
        ups, sent, deleted = [], [], []
        sysc = _client_for(me["id"]) or client
        for r in rows:
            ok, new_id, res = await _deliver(r, sysc)
            if ok:
                deleted.append(r["id"])
                if new_id:
                    sent.append(new_id)
            elif res is not None:
                return res
        if deleted:
            d = {"_": "updateDeleteScheduledMessages", "peer": _peer_tl(kind, target), "messages": deleted}
            if sent:
                d["sent_messages"] = sent
            ups.append(TL.from_dict(d))
        return _updates(ups, _users({me["id"], target["id"]} if kind == "user" else {me["id"]}, me), [])

    # ================= auto-delete timers =================

    def _valid_period(p: int) -> bool:
        return p == 0 or 1 <= p <= MAX_TTL

    @add("messages.setHistoryTTL")
    async def set_history_ttl(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        period = int(request.obj.period or 0)
        if not _valid_period(period):
            return err(400, "TTL_PERIOD_INVALID")
        if kind == "chat":
            if not db.is_chat_member(target["id"], me["id"]) or target.get("migrated_to_id"):
                return err(400, "PEER_ID_INVALID")
            if target["kind"] == "broadcast" and not _admin_right(target, me["id"], "change_info"):
                return err(403, "CHAT_ADMIN_REQUIRED")
            if target["kind"] != "broadcast" and not _is_admin(target, me["id"]):
                return err(403, "CHAT_ADMIN_REQUIRED")
        elif target["id"] != me["id"] and db.is_blocked(target["id"], me["id"]):
            return err(403, "USER_IS_BLOCKED")
        k, a, b = _canon(me["id"], kind, target["id"])
        if (ttl_for(me["id"], kind, target["id"]) or 0) == period:
            return _empty_updates()
        if period:
            _exec("INSERT OR REPLACE INTO history_ttl (peer_kind, a, b, period, set_by, date) VALUES (?,?,?,?,?,?)",
                  (k, a, b, period, me["id"], _now()))
        else:
            _exec("DELETE FROM history_ttl WHERE peer_kind=? AND a=? AND b=?", (k, a, b))
        svc = mx._add_service(me["id"], target["id"] if kind == "user" else None,
                              target["id"] if kind == "chat" else None, "set_ttl", {"period": period})
        env = await mx._sync(client, me, kind, target, [mx._new_msg_update(me, kind, target, svc)])
        return TL.from_dict(env)

    @add("messages.setDefaultHistoryTTL")
    async def set_default_history_ttl(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        period = int(request.obj.period or 0)
        if not _valid_period(period):
            return err(400, "TTL_PERIOD_INVALID")
        _exec("INSERT OR REPLACE INTO default_history_ttl (user_id, period) VALUES (?,?)", (me["id"], period))
        return _ok()

    def _default_ttl_factory(_orig):
        async def get_default_history_ttl(client, request, session_id):
            me, e = need_user(client)
            if e:
                return e
            r = _q("SELECT period FROM default_history_ttl WHERE user_id=?", (me["id"],)).fetchone()
            return {"_": "defaultHistoryTTL", "period": r[0] if r else 0}
        return get_default_history_ttl

    replace("messages.getDefaultHistoryTTL", _default_ttl_factory)

    # ================= quick replies =================

    def _qr_by_id(me, sid):
        r = _q("SELECT * FROM quick_replies WHERE id=? AND user_id=?", (sid, me["id"])).fetchone()
        return dict(r) if r else None

    def _qr_hash(uid: int) -> int:
        ids = []
        for qr in _qr_list(uid):
            ms = _qr_msgs(qr["id"])
            ids += [qr["id"], len(ms), ms[-1]["id"] if ms else 0]
        return _tg_hash(ids)

    @add("messages.getQuickReplies")
    async def get_quick_replies(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        h = _qr_hash(me["id"])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.quickRepliesNotModified"}
        lst = _qr_list(me["id"])
        msgs = []
        for qr in lst:
            ms = _qr_msgs(qr["id"])
            if ms:
                msgs.append(_qr_msg_tl(me["id"], qr, ms[-1]))
        return {"_": "messages.quickReplies", "quick_replies": [_qr_tl(q) for q in lst], "messages": msgs,
                "chats": [], "users": _users({me["id"]}, me)}

    @add("messages.checkQuickReplyShortcut")
    async def check_quick_reply_shortcut(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        name = (request.obj.shortcut or "").strip()
        if not _qr_valid_name(name):
            return _ok(False)
        taken = _q("SELECT 1 FROM quick_replies WHERE user_id=? AND shortcut=?", (me["id"], name)).fetchone()
        return _ok(taken is None)

    async def _push_list(client, me):
        await _push_me(client, me, [TL.from_dict({"_": "updateQuickReplies",
                                                  "quick_replies": [_qr_tl(q) for q in _qr_list(me["id"])]})])

    @add("messages.editQuickReplyShortcut")
    async def edit_quick_reply_shortcut(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        qr = _qr_by_id(me, request.obj.shortcut_id)
        if qr is None:
            return err(400, "SHORTCUT_INVALID")
        name = (request.obj.shortcut or "").strip()
        if not _qr_valid_name(name):
            return err(400, "SHORTCUT_INVALID")
        if name == qr["shortcut"]:
            return _ok()
        if _q("SELECT 1 FROM quick_replies WHERE user_id=? AND shortcut=?", (me["id"], name)).fetchone():
            return err(400, "SHORTCUT_OCCUPIED")
        _exec("UPDATE quick_replies SET shortcut=? WHERE id=?", (name, qr["id"]))
        await _push_list(client, me)
        return _ok()

    @add("messages.deleteQuickReplyShortcut")
    async def delete_quick_reply_shortcut(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        qr = _qr_by_id(me, request.obj.shortcut_id)
        if qr is None:
            return err(400, "SHORTCUT_INVALID")
        _exec("DELETE FROM quick_reply_msgs WHERE qr_id=?", (qr["id"],))
        _exec("DELETE FROM quick_replies WHERE id=?", (qr["id"],))
        await _push_me(client, me, [TL.from_dict({"_": "updateDeleteQuickReply", "shortcut_id": qr["id"]})])
        return _ok()

    @add("messages.reorderQuickReplies")
    async def reorder_quick_replies(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        mine = {q["id"] for q in _qr_list(me["id"])}
        order = [i for i in request.obj.order if i in mine]
        order += [q["id"] for q in _qr_list(me["id"]) if q["id"] not in order]
        for pos, qid in enumerate(order, 1):
            _exec("UPDATE quick_replies SET pos=? WHERE id=?", (pos, qid))
        await _push_list(client, me)
        return _ok()

    @add("messages.getQuickReplyMessages")
    async def get_quick_reply_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        qr = _qr_by_id(me, request.obj.shortcut_id)
        if qr is None:
            return err(400, "SHORTCUT_INVALID")
        ms = _qr_msgs(qr["id"])
        want = g(request.obj, "id", None)
        if want:
            ms = [m for m in ms if m["id"] in set(want)]
        h = _tg_hash([m["id"] for m in ms])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.messagesNotModified", "count": len(ms)}
        return {"_": "messages.messages", "messages": [_qr_msg_tl(me["id"], qr, m) for m in ms], "topics": [],
                "chats": [], "users": _users({me["id"]}, me)}

    @add("messages.deleteQuickReplyMessages")
    async def delete_quick_reply_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        qr = _qr_by_id(me, request.obj.shortcut_id)
        if qr is None:
            return err(400, "SHORTCUT_INVALID")
        have = {m["id"] for m in _qr_msgs(qr["id"])}
        ids = [i for i in request.obj.id if i in have]
        if not ids:
            return _empty_updates()
        _exec(f"DELETE FROM quick_reply_msgs WHERE id IN ({','.join('?' * len(ids))})", ids)
        ups = [TL.from_dict({"_": "updateDeleteQuickReplyMessages", "shortcut_id": qr["id"], "messages": ids})]
        if not _qr_msgs(qr["id"]):  # a shortcut without messages disappears
            _exec("DELETE FROM quick_replies WHERE id=?", (qr["id"],))
            ups.append(TL.from_dict({"_": "updateDeleteQuickReply", "shortcut_id": qr["id"]}))
        await _push_me(client, me, ups)
        return _updates(ups, _users({me["id"]}, me), [])

    @add("messages.sendQuickReplyMessages")
    async def send_quick_reply_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        qr = _qr_by_id(me, o.shortcut_id)
        if qr is None:
            return err(400, "SHORTCUT_INVALID")
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        if kind == "user" and target["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID")
        ids, rids = list(o.id), list(o.random_id)
        if not ids or len(ids) != len(rids):
            return err(400, "MESSAGE_ID_INVALID")
        by_id = {m["id"]: m for m in _qr_msgs(qr["id"])}
        if any(i not in by_id for i in ids):
            return err(400, "MESSAGE_ID_INVALID")
        send = pilt.handlers["messages.sendMessage"][0]
        ups, users, chats, seen_u, seen_c = [], [], [], set(), set()
        for mid, rid in zip(ids, rids):
            m = by_id[mid]
            req = _make_req("messages.sendMessage", peer=_input_peer_dict(me, kind, target), message=m["text"],
                            random_id=rid, entities=_plain(_entities_tl(m["entities"])) or None)
            res = await send(client, SimpleNamespace(obj=req, message_id=1, seq_no=0), 0)
            res = TL.from_dict(res) if isinstance(res, dict) else res
            t = getattr(res, "_", "")
            if t == "rpc_error":
                return res
            if t == "updateShortSentMessage":
                row = db.get_message(res.id)
                ups.append(TL.from_dict({"_": "updateMessageID", "id": res.id, "random_id": rid}))
                ups.append(TL.from_dict({"_": "updateNewMessage", "message": _H.row_to_tl_message(row, me["id"]),
                                         "pts": res.pts, "pts_count": 1}))
                for u in _users({me["id"], target["id"]}, me):
                    if u.id not in seen_u:
                        seen_u.add(u.id)
                        users.append(u)
            else:
                ups.extend(getattr(res, "updates", []) or [])
                for u in getattr(res, "users", []) or []:
                    if u.id not in seen_u:
                        seen_u.add(u.id)
                        users.append(u)
                for c in getattr(res, "chats", []) or []:
                    if c.id not in seen_c:
                        seen_c.add(c.id)
                        chats.append(c)
        return _updates(ups, users, chats)

    def _input_peer_dict(me, kind, target) -> dict:
        if kind == "user":
            if target["id"] == me["id"]:
                return {"_": "inputPeerSelf"}
            return {"_": "inputPeerUser", "user_id": target["id"], "access_hash": ah_mod.user(target["id"], me["id"])}
        if target["kind"] in mx.CHANNEL_KINDS:
            return {"_": "inputPeerChannel", "channel_id": target["id"], "access_hash": ah_mod.channel(target["id"], me["id"])}
        return {"_": "inputPeerChat", "chat_id": target["id"]}

    # ================= fact checks =================

    def _fc_target(me, peer, msg_id, need_perm: bool):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, None, e
        if kind != "chat":
            return None, None, err(400, "PEER_ID_INVALID")
        if not db.is_chat_member(target["id"], me["id"]):
            return None, None, err(400, "PEER_ID_INVALID")
        if need_perm and not _fact_perm(me, target):
            return None, None, err(403, "USER_PERMISSION_DENIED")
        row = db.get_message(msg_id)
        if row is None or row.get("to_chat_id") != target["id"] or row.get("action_type") or not mx.can_see(me, row):
            return None, None, err(400, "MESSAGE_ID_INVALID")
        return target, row, None

    async def _fc_updates(client, me, target, row):
        row = db.get_message(row["id"])
        msg = _H.row_to_tl_message(row, me["id"])
        if mx._is_channel("chat", target):
            upd = TL.from_dict({"_": "updateEditChannelMessage", "message": msg,
                                "pts": db.bump_chat_pts(target["id"]), "pts_count": 1})
        else:
            upd = TL.from_dict({"_": "updateEditMessage", "message": msg, "pts": 0, "pts_count": 1})
        return TL.from_dict(await mx._sync(client, me, "chat", target, [upd]))

    @add("messages.getFactCheck")
    async def get_fact_check(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind != "chat" or not db.is_chat_member(target["id"], me["id"]):
            return err(400, "PEER_ID_INVALID")
        out = []
        for mid in list(request.obj.msg_id)[:100]:
            row = db.get_message(mid)
            fc = _factcheck_row(mid) if row is not None and row.get("to_chat_id") == target["id"] else None
            out.append(_factcheck_tl(fc) or TL.from_dict({"_": "factCheck", "hash": 0}))
        return {"_": "vector", "data": out}

    @add("messages.editFactCheck")
    async def edit_fact_check(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        target, row, e = _fc_target(me, request.obj.peer, request.obj.msg_id, True)
        if e:
            return e
        text = (g(request.obj.text, "text", "") or "").strip()
        if not text:
            return err(400, "MESSAGE_EMPTY")
        if len(text) > 1024:
            return err(400, "MESSAGE_TOO_LONG")
        ents = _plain(g(request.obj.text, "entities", []))
        h = int.from_bytes(hashlib.sha1(json.dumps([text, ents], sort_keys=True).encode()).digest()[:8], "big", signed=True)
        _exec("INSERT OR REPLACE INTO fact_checks (msg_id, text, entities, country, editor_id, hash, date) VALUES (?,?,?,?,?,?,?)",
              (row["id"], text, json.dumps(ents) if ents else None,
               os.environ.get("VELKRYN_FACTCHECK_COUNTRY", "ZZ"), me["id"], h, _now()))
        return await _fc_updates(client, me, target, row)

    @add("messages.deleteFactCheck")
    async def delete_fact_check(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        target, row, e = _fc_target(me, request.obj.peer, request.obj.msg_id, True)
        if e:
            return e
        if _exec("DELETE FROM fact_checks WHERE msg_id=?", (row["id"],)).rowcount == 0:
            return _empty_updates()
        return await _fc_updates(client, me, target, row)

    # ================= forum topics =================

    @add("messages.createForumTopic")
    async def create_forum_topic(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer)
        if e:
            return e
        if not _is_admin(chat, me["id"]):
            ban = db.get_chat_ban(chat["id"], me["id"])
            if (chat.get("default_banned_rights") or {}).get("manage_topics") or \
                    (ban is not None and ban["rights"].get("manage_topics")):
                return err(403, "CHAT_ADMIN_REQUIRED")
        title = (o.title or "").strip()
        if not title:
            return err(400, "TOPIC_TITLE_EMPTY")
        if len(title) > 128:
            return err(400, "TOPIC_TITLE_TOO_LONG")
        color = g(o, "icon_color", None)
        if color not in TOPIC_COLORS:
            color = TOPIC_COLORS[_now() % len(TOPIC_COLORS)] if color is None else TOPIC_COLORS[0]
        emoji = g(o, "icon_emoji_id", None)
        data = {"title": title, "icon_color": color}
        if emoji:
            data["icon_emoji_id"] = emoji
        svc = mx._add_service(me["id"], None, chat["id"], "topic_create", data)
        _exec("INSERT INTO forum_topics (chat_id, id, title, icon_color, icon_emoji_id, creator_id, date) VALUES (?,?,?,?,?,?,?)",
              (chat["id"], svc["id"], title, color, emoji, me["id"], svc["date"]))
        ups = [TL.from_dict({"_": "updateMessageID", "id": svc["id"], "random_id": o.random_id}),
               mx._new_msg_update(me, "chat", chat, svc)]
        return TL.from_dict(await mx._sync(client, me, "chat", chat, ups))

    @add("messages.editForumTopic")
    async def edit_forum_topic(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer)
        if e:
            return e
        t = _topic_row(chat["id"], o.topic_id)
        if t is None:
            return err(400, "TOPIC_ID_INVALID")
        admin = _admin_right(chat, me["id"], "manage_topics")
        if not admin and not (t["creator_id"] == me["id"] and t["id"] != GENERAL_ID):
            return err(403, "CHAT_ADMIN_REQUIRED")
        title, emoji = g(o, "title", None), g(o, "icon_emoji_id", None)
        closed, hidden = _bool(g(o, "closed", None)), _bool(g(o, "hidden", None))
        if hidden is not None and (t["id"] != GENERAL_ID or not admin):
            return err(400, "TOPIC_ID_INVALID" if t["id"] != GENERAL_ID else "CHAT_ADMIN_REQUIRED")
        if t["id"] == GENERAL_ID and (title is not None or emoji is not None):
            return err(400, "TOPIC_NOT_MODIFIED")
        new, change = dict(t), {}
        if title is not None:
            title = title.strip()
            if not title:
                return err(400, "TOPIC_TITLE_EMPTY")
            if len(title) > 128:
                return err(400, "TOPIC_TITLE_TOO_LONG")
            if title != t["title"]:
                change["title"], new["title"] = title, title
        if emoji is not None and (emoji or None) != t["icon_emoji_id"]:
            change["icon_emoji_id"], new["icon_emoji_id"] = emoji, emoji or None
        if closed is not None and int(closed) != t["closed"]:
            change["closed"], new["closed"] = closed, int(closed)
        if hidden is not None and int(hidden) != t["hidden"]:
            change["hidden"], new["hidden"] = hidden, int(hidden)
        if not change:
            return err(400, "TOPIC_NOT_MODIFIED")
        _exec("INSERT OR REPLACE INTO forum_topics (chat_id, id, title, icon_color, icon_emoji_id, closed, hidden, pinned, "
              "pin_order, creator_id, date) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (chat["id"], new["id"], new["title"], new["icon_color"], new["icon_emoji_id"], new["closed"], new["hidden"],
               new["pinned"], new["pin_order"], new["creator_id"], new["date"]))
        svc = mx._add_service(me["id"], None, chat["id"], "topic_edit", change, reply_to=t["id"])
        discussion_mod.set_reply(svc["id"], t["id"], t["id"])
        svc = db.get_message(svc["id"])
        return TL.from_dict(await mx._sync(client, me, "chat", chat, [mx._new_msg_update(me, "chat", chat, svc)]))

    def _all_topics(chat_id: int) -> list[dict]:
        rows = {r["id"]: dict(r) for r in _q("SELECT * FROM forum_topics WHERE chat_id=?", (chat_id,)).fetchall()}
        if GENERAL_ID not in rows:
            rows[GENERAL_ID] = _topic_row(chat_id, GENERAL_ID)
        return list(rows.values())

    @add("messages.getForumTopics")
    async def get_forum_topics(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer)
        if e:
            return e
        topics = _all_topics(chat["id"])
        qs = (g(o, "q", "") or "").strip().lower()
        if qs:
            topics = [t for t in topics if qs in t["title"].lower()]
        if not _admin_right(chat, me["id"], "manage_topics"):
            topics = [t for t in topics if not t["hidden"]]
        tops = {t["id"]: _topic_top_message(chat["id"], t["id"]) for t in topics}
        topics.sort(key=lambda t: (0 if t["pinned"] else 1, t["pin_order"] if t["pinned"] else 0, -tops[t["id"]]))
        total = len(topics)
        off_topic, off_id = g(o, "offset_topic", 0), g(o, "offset_id", 0)
        if off_topic or off_id:
            # continue after the topic the client already has (unpinned topics are ordered by top message)
            if off_topic and off_topic in tops:
                cut = tops[off_topic]
            else:
                cut = off_id
            topics = [t for t in topics if not t["pinned"] and tops[t["id"]] < cut]
        limit = max(1, min(g(o, "limit", 20) or 20, 100))
        return _topics_pack(me, chat, topics[:limit], total)

    @add("messages.getForumTopicsByID")
    async def get_forum_topics_by_id(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        chat, e = forum_peer(me, request.obj.peer)
        if e:
            return e
        out = []
        for tid in list(request.obj.topics)[:100]:
            t = _topic_row(chat["id"], tid)
            out.append(t if t is not None else tid)
        return _topics_pack(me, chat, out, len(out))

    @add("messages.updatePinnedForumTopic")
    async def update_pinned_forum_topic(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer, "manage_topics")
        if e:
            return e
        t = _topic_row(chat["id"], o.topic_id)
        if t is None:
            return err(400, "TOPIC_ID_INVALID")
        pinned = bool(_bool(o.pinned))
        if bool(t["pinned"]) == pinned:
            return _empty_updates()
        pos = 0
        if pinned:
            n = _q("SELECT COUNT(*) FROM forum_topics WHERE chat_id=? AND pinned=1", (chat["id"],)).fetchone()[0]
            if n >= MAX_PINNED_TOPICS:
                return err(400, "PINNED_TOPICS_TOO_MUCH")
            pos = _q("SELECT COALESCE(MAX(pin_order),0)+1 FROM forum_topics WHERE chat_id=? AND pinned=1", (chat["id"],)).fetchone()[0]
        _exec("INSERT OR REPLACE INTO forum_topics (chat_id, id, title, icon_color, icon_emoji_id, closed, hidden, pinned, "
              "pin_order, creator_id, date) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (chat["id"], t["id"], t["title"], t["icon_color"], t["icon_emoji_id"], t["closed"], t["hidden"],
               int(pinned), pos, t["creator_id"], t["date"]))
        upd = TL.from_dict({"_": "updatePinnedForumTopic", "pinned": pinned, "peer": _peer_tl("chat", chat),
                            "topic_id": t["id"]})
        return TL.from_dict(await mx._sync(client, me, "chat", chat, [upd]))

    @add("messages.reorderPinnedForumTopics")
    async def reorder_pinned_forum_topics(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer, "manage_topics")
        if e:
            return e
        order = list(dict.fromkeys(o.order))
        if len(order) > MAX_PINNED_TOPICS:
            return err(400, "PINNED_TOPICS_TOO_MUCH")
        for tid in order:
            if _topic_row(chat["id"], tid) is None:
                return err(400, "TOPIC_ID_INVALID")
        if g(o, "force", False):
            _exec("UPDATE forum_topics SET pinned=0, pin_order=0 WHERE chat_id=? AND id NOT IN (%s)" %
                  (",".join("?" * len(order)) or "-1"), (chat["id"], *order))
        for pos, tid in enumerate(order, 1):
            t = _topic_row(chat["id"], tid)
            _exec("INSERT OR REPLACE INTO forum_topics (chat_id, id, title, icon_color, icon_emoji_id, closed, hidden, pinned, "
                  "pin_order, creator_id, date) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (chat["id"], t["id"], t["title"], t["icon_color"], t["icon_emoji_id"], t["closed"], t["hidden"],
                   1, pos, t["creator_id"], t["date"]))
        cur_order = [r[0] for r in _q("SELECT id FROM forum_topics WHERE chat_id=? AND pinned=1 ORDER BY pin_order",
                                      (chat["id"],)).fetchall()]
        upd = TL.from_dict({"_": "updatePinnedForumTopics", "peer": _peer_tl("chat", chat), "order": cur_order})
        return TL.from_dict(await mx._sync(client, me, "chat", chat, [upd]))

    @add("messages.deleteTopicHistory")
    async def delete_topic_history(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        chat, e = forum_peer(me, o.peer)
        if e:
            return e
        tid = o.top_msg_id
        t = _topic_row(chat["id"], tid)
        if t is None or tid == GENERAL_ID:
            return err(400, "TOPIC_ID_INVALID")
        if not (_admin_right(chat, me["id"], "delete_messages") or
                (t["creator_id"] == me["id"] and not _q(
                    "SELECT 1 FROM messages WHERE to_chat_id=? AND reply_to_top_id=? AND from_user_id != ? LIMIT 1",
                    (chat["id"], tid, me["id"])).fetchone())):
            return err(403, "CHAT_ADMIN_REQUIRED")
        ids = [r[0] for r in _q("SELECT id FROM messages WHERE to_chat_id=? AND (id=? OR reply_to_top_id=?) ORDER BY id",
                                (chat["id"], tid, tid)).fetchall()]
        actor = chat["creator_id"] if not _is_admin(chat, me["id"]) else me["id"]
        deleted = [d["id"] for d in db.delete_messages(actor, ids)]
        for i in deleted:  # fwd/pin/fact-check rows of the removed messages
            _exec("DELETE FROM msg_pins WHERE msg_id=?", (i,))
            _exec("DELETE FROM fact_checks WHERE msg_id=?", (i,))
        _exec("DELETE FROM forum_topics WHERE chat_id=? AND id=?", (chat["id"], tid))
        if not deleted:
            return {"_": "messages.affectedHistory", "pts": chat.get("pts", 1) or 1, "pts_count": 0, "offset": 0}
        pts = db.bump_chat_pts(chat["id"], len(deleted))
        upd = TL.from_dict({"_": "updateDeleteChannelMessages", "channel_id": chat["id"], "messages": deleted,
                            "pts": pts, "pts_count": len(deleted)})
        await mx._sync(client, me, "chat", chat, [upd])
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": len(deleted), "offset": 0}

    # ================= small ones =================

    @add("messages.reportMessagesDelivery")
    async def report_messages_delivery(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        for mid in list(request.obj.id)[:200]:
            row = db.get_message(mid)
            if mx._row_in_peer(me, kind, target, row):
                _exec("INSERT OR REPLACE INTO delivery_reports (user_id, msg_id, push, date) VALUES (?,?,?,?)",
                      (me["id"], mid, 1 if g(request.obj, "push", False) else 0, _now()))
        return _ok()

    @add("messages.togglePeerTranslations")
    async def toggle_peer_translations(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if g(request.obj, "disabled", False):
            _exec("INSERT OR IGNORE INTO peer_translations_off (user_id, peer_kind, peer_id) VALUES (?,?,?)",
                  (me["id"], kind, target["id"]))
        else:
            _exec("DELETE FROM peer_translations_off WHERE user_id=? AND peer_kind=? AND peer_id=?",
                  (me["id"], kind, target["id"]))
        return _ok()

    @add("messages.toggleDialogFilterTags")
    async def toggle_dialog_filter_tags(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        _exec("INSERT OR REPLACE INTO msg_more_user_flags (user_id, filter_tags) VALUES (?,?)",
              (me["id"], 1 if _bool(request.obj.enabled) else 0))
        return _ok()

    def _filters_factory(orig):
        async def get_dialog_filters(client, request, session_id):
            res = await orig(client, request, session_id)
            me = current_user(client)
            if me is None or res is None:
                return res
            r = _q("SELECT filter_tags FROM msg_more_user_flags WHERE user_id=?", (me["id"],)).fetchone()
            enabled = bool(r and r[0])
            try:
                if isinstance(res, dict):
                    res["tags_enabled"] = enabled
                else:
                    res.tags_enabled = enabled
            except Exception:
                logger.exception("tags_enabled")
            return res
        return get_dialog_filters

    if pilt.handlers.get("messages.getDialogFilters"):
        replace("messages.getDialogFilters", _filters_factory)

    @add("messages.saveDefaultSendAs")
    async def save_default_send_as(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind != "chat" or not db.is_chat_member(target["id"], me["id"]):
            return err(400, "PEER_ID_INVALID")
        import velkryn.methods.messages.send_as as send_as
        try:
            as_id = send_as.resolve_target(me, target, request.obj.send_as)
        except ValueError as ex:
            return err(400, str(ex))
        _exec("INSERT OR REPLACE INTO default_send_as (user_id, peer_kind, peer_id, send_as_id) VALUES (?,?,?,?)",
              (me["id"], "chat", target["id"], as_id or me["id"]))
        return _ok()

    @add("messages.getRecentLocations")
    async def get_recent_locations(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        limit = max(1, min(request.obj.limit or 20, 100))
        if kind == "user":
            cond, params = ("to_chat_id IS NULL AND ((from_user_id=? AND to_user_id=?) OR (from_user_id=? AND to_user_id=?))",
                            (me["id"], target["id"], target["id"], me["id"]))
        else:
            if not db.is_chat_member(target["id"], me["id"]):
                return err(400, "PEER_ID_INVALID")
            cond, params = "to_chat_id=?", (target["id"],)
        rows = [dict(r) for r in _q(
            f"SELECT * FROM messages WHERE {cond} AND media_kind IN ('geo','geolive','geo_live','venue') "
            "ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()]
        rows = [r for r in rows if mx.can_see(me, r)]
        h = _tg_hash([r["id"] for r in rows])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.messagesNotModified", "count": len(rows)}
        return mx._pack(me, rows, slice_count=len(rows))

    @add("messages.deletePhoneCallHistory")
    async def delete_phone_call_history(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        pts = db.get_user_pts(me["id"])
        # this server has no calls: only service rows some other tool may have written are removed
        ids = [r[0] for r in _q("SELECT id FROM messages WHERE action_type LIKE 'phone\\_call%' ESCAPE '\\' AND "
                                "to_chat_id IS NULL AND (from_user_id=? OR to_user_id=?) ORDER BY id LIMIT 100",
                                (me["id"], me["id"])).fetchall()]
        deleted = [d["id"] for d in db.delete_messages(me["id"], ids)] if g(request.obj, "revoke", False) and ids else []
        return {"_": "messages.affectedFoundMessages", "pts": pts, "pts_count": len(deleted), "offset": 0,
                "messages": deleted}

    @add("messages.getEmojiGameInfo")
    async def get_emoji_game_info(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        return {"_": "messages.emojiGameUnavailable"}

    @add("messages.requestUrlAuth")
    async def request_url_auth(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        import velkryn.methods.messages.url_auth as url_auth
        return url_auth.request(_H, me, request.obj, client)

    @add("messages.acceptUrlAuth")
    async def accept_url_auth(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        import velkryn.methods.messages.url_auth as url_auth
        return url_auth.accept(_H, me, request.obj)

    @add("messages.getSponsoredMessages")
    async def get_sponsored_messages(client, request, session_id):
        """Operator ads (velkryn/methods/db/sponsored_db.py) for a channel; none for anything else."""
        me, e = need_user(client)
        if e:
            return e
        import velkryn.methods.db.sponsored_db as sdb_
        kind, target, e = peer_or_err(me, request.obj.peer)
        if e:
            return e
        if kind != "chat" or target.get("kind") != "broadcast":
            return {"_": "messages.sponsoredMessagesEmpty"}
        rows = sdb_.messages_for(-target["id"])
        if not rows:
            return {"_": "messages.sponsoredMessagesEmpty"}
        msgs = []
        for r in rows:
            d = {"_": "sponsoredMessage", "random_id": sdb_.random_id("s", r["id"]), "url": r["url"], "title": r["title"],
                 "message": r["message"], "button_text": r["button_text"], "recommended": bool(r["recommended"])}
            if r["sponsor_info"]:
                d["sponsor_info"] = r["sponsor_info"]
            if r["additional_info"]:
                d["additional_info"] = r["additional_info"]
            msgs.append(TL.from_dict(d))
        return {"_": "messages.sponsoredMessages", "posts_between": 5, "messages": msgs, "chats": [], "users": []}

    @add("messages.viewSponsoredMessage")
    async def view_sponsored_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        import velkryn.methods.db.sponsored_db as sdb_
        rid = sdb_.parse_random_id(request.obj.random_id)
        if rid is None or not sdb_.bump("views", rid):
            return err(400, "RANDOM_ID_INVALID")
        return _ok()

    @add("messages.clickSponsoredMessage")
    async def click_sponsored_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        import velkryn.methods.db.sponsored_db as sdb_
        rid = sdb_.parse_random_id(request.obj.random_id)
        if rid is None or not sdb_.bump("clicks", rid):
            return err(400, "RANDOM_ID_INVALID")
        return _ok()

    # ================= background delivery =================
    try:
        asyncio.get_running_loop().create_task(_background(pilt))
    except RuntimeError:  # no running loop (imported from a script): run_due()/sweep_ttl() can be called by hand
        pass


_ORIG_SEND = None
