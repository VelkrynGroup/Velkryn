"""Group calls (voice chats, live streams, scheduled calls) and conference calls: the group part of ``phone.*``.

(1:1 calls live in ``calls.py``; both register on the same ``phone.*`` namespace, with no overlapping methods.)

  group calls   phone.createGroupCall, joinGroupCall, leaveGroupCall, discardGroupCall, getGroupCall,
                getGroupParticipants, checkGroupCall, editGroupCallParticipant, editGroupCallTitle,
                toggleGroupCallSettings, toggleGroupCallRecord, inviteToGroupCall, exportGroupCallInvite,
                getGroupCallJoinAs, saveDefaultGroupCallJoinAs, saveDefaultSendAs, toggleGroupCallStartSubscription,
                startScheduledGroupCall, joinGroupCallPresentation, leaveGroupCallPresentation
  live streams  getGroupCallStreamChannels, getGroupCallStreamRtmpUrl
  chat in call  sendGroupCallMessage, sendGroupCallEncryptedMessage, deleteGroupCallMessages,
                deleteGroupCallParticipantMessages, getGroupCallStars
  conferences   createConferenceCall, inviteConferenceCallParticipant, declineConferenceCallInvite,
                deleteConferenceCallParticipants, sendConferenceCallBroadcast, getGroupCallChainBlocks

Model
-----
* A *group call* belongs to a basic group / supergroup / channel (``chat_id``).  Members may join it, ``manage_call``
  admins (and the creator) create, edit and end it.  Joining as another peer (``join_as``: yourself or a channel you
  own) is supported.  A call may be *scheduled* (``schedule_date``) and started later, with subscribers.
* A *conference call* has no chat (``chat_id`` IS NULL).  It is created by anybody (``createConferenceCall``), reached
  by link (``https://t.me/call/<slug>`` -> ``inputGroupCallSlug``) or by an invitation: ``inviteConferenceCallParticipant``
  puts a ``messageActionConferenceCall`` into the private chat and the invitee joins with
  ``inputGroupCallInviteMessage``.  Conferences are end-to-end encrypted by the clients: the server only stores and
  relays the opaque blockchain *blocks* (``join`` / ``deleteConferenceCallParticipants`` -> sub-chain 0,
  ``sendConferenceCallBroadcast`` -> sub-chain 1, read back by ``getGroupCallChainBlocks``) and opaque encrypted
  messages.  It ends when the last participant leaves.
* ``version`` of a call grows with every change of the participant list; every ``updateGroupCallParticipants`` carries
  it so clients can detect a gap and refetch with ``getGroupParticipants``.
* Participants that stop talking to the server (crashed app) are dropped after ``PARTICIPANT_TIMEOUT`` seconds without
  any group-call request (the apps poll ``checkGroupCall``).

Media plane
-----------
``velkryn/methods/phone/sfu.py`` (ICE-lite + DTLS-SRTP + RTP forwarding, no third-party WebRTC library) is installed as the media
backend at start-up unless ``VELKRYN_GROUPCALL_UDP_PORT=0`` (default port 4441/udp - it must be reachable, and
``VELKRYN_PUBLIC_IP`` must be the server's real address).  ``joinGroupCall`` answers with ``updateGroupCallConnection``
built by the SFU.  The seam is ``set_media_backend(backend)`` - an object with
``async join(call, participant, params, presentation)`` returning the answer dict (sent as JSON) and
``async leave(call, participant)``.  Call recording keeps its state here but nothing is recorded.  RTMP ingest of live streams and live stories is
in ``velkryn/methods/phone/rtmp.py``.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import time

from loguru import logger

import velkryn.methods.db.channels_db as chdb
import velkryn.db as db
import velkryn.methods.phone.rtmp as rtmp_mod
import velkryn.methods.phone.sfu as sfu_mod
from velkryn.tl import TL

MAX_PAID_STARS = int(os.environ.get("VELKRYN_GROUPCALL_MAX_PAID_STARS", "10000"))
_H = None
_PILT = None
_PUBLIC_IP = "127.0.0.1"
_MEDIA = None
_SFU = None

PARTICIPANT_TIMEOUT = int(os.getenv("VELKRYN_GROUPCALL_PARTICIPANT_TIMEOUT", "600"))
SWEEP_INTERVAL = 30
MAX_PARTICIPANTS = int(os.getenv("VELKRYN_GROUPCALL_MAX_PARTICIPANTS", "10000"))
MAX_CONFERENCE_PARTICIPANTS = int(os.getenv("VELKRYN_CONFERENCE_MAX_PARTICIPANTS", "100"))
UNMUTED_VIDEO_LIMIT = 30
MAX_TITLE = 64
MAX_MESSAGE = 200
MAX_BLOCK = 1 << 20
MAX_ENCRYPTED = 64 * 1024
MESSAGE_RATE = 5          # group call chat messages per 5 seconds per user
PAGE_MAX = 100
RTMP_PORT = int(os.getenv("VELKRYN_RTMP_PORT", "1935"))
LIVE_IDLE_TIMEOUT = int(os.getenv("VELKRYN_LIVE_IDLE_TIMEOUT", "300"))   # live story without a streamer for this long ends
MIN_SCHEDULE_AHEAD = 10   # seconds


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


def g(o, name, default=None):
    v = getattr(o, name, None)
    return default if v is None else v


def _ok(v: bool = True) -> dict:
    return {"_": "boolTrue" if v else "boolFalse"}


def _rand63() -> int:
    return secrets.randbits(62) | 1


def _slug() -> str:
    return secrets.token_urlsafe(12)


# Live stories: the story machinery lives in __main__, it plugs in here (see set_story_hooks).
STORY_HOOKS: dict = {"audience": None, "can_view": None, "ended": None, "target": None}
_LIVE_IDLE: dict[int, float] = {}          # call_id -> when the call last had no streamer


def set_story_hooks(audience=None, can_view=None, ended=None, target=None) -> None:
    """audience(story_peer, story_id) -> set of user ids; can_view(story_peer, story_id, uid) -> bool;
    async ended(call) - the live story's call is over, remove the story;
    target(me, input_peer) -> (story peer key, None) | (None, rpc_error): who may stream into which peer."""
    STORY_HOOKS.update(audience=audience, can_view=can_view, ended=ended, target=target)


def is_story_call(c: dict) -> bool:
    return c.get("story_peer") is not None


def set_media_backend(backend) -> None:
    """Install the SFU (see module docstring)."""
    global _MEDIA
    _MEDIA = backend


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS group_calls (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            access_hash     INTEGER NOT NULL,
            chat_id         INTEGER,
            creator_id      INTEGER NOT NULL,
            random_id       INTEGER,
            title           TEXT,
            state           TEXT NOT NULL DEFAULT 'active',      -- scheduled | active | discarded
            date            INTEGER NOT NULL,
            start_date      INTEGER,
            end_date        INTEGER,
            schedule_date   INTEGER,
            join_muted      INTEGER NOT NULL DEFAULT 0,
            messages_enabled INTEGER NOT NULL DEFAULT 1,
            rtmp_stream     INTEGER NOT NULL DEFAULT 0,
            record_start_date INTEGER,
            record_video    INTEGER NOT NULL DEFAULT 0,
            record_title    TEXT,
            version         INTEGER NOT NULL DEFAULT 1,
            conference      INTEGER NOT NULL DEFAULT 0,
            can_start_video INTEGER NOT NULL DEFAULT 1,
            invite_hash     TEXT,        -- listen-only invite (chat calls) / the slug (conferences)
            speak_hash      TEXT,        -- invite that may unmute (chat calls)
            video           INTEGER NOT NULL DEFAULT 0,
            next_msg_id     INTEGER NOT NULL DEFAULT 1,
            UNIQUE (creator_id, random_id)
        );
        CREATE INDEX IF NOT EXISTS idx_group_calls_chat ON group_calls(chat_id, state);
        CREATE INDEX IF NOT EXISTS idx_group_calls_slug ON group_calls(invite_hash);

        CREATE TABLE IF NOT EXISTS group_call_participants (
            call_id         INTEGER NOT NULL,
            user_id         INTEGER NOT NULL,
            peer_type       TEXT NOT NULL DEFAULT 'user',        -- user | channel | chat  (join_as)
            peer_id         INTEGER NOT NULL,
            source          INTEGER NOT NULL,
            date            INTEGER NOT NULL,
            active_date     INTEGER,
            last_seen       INTEGER NOT NULL,
            muted           INTEGER NOT NULL DEFAULT 0,
            can_self_unmute INTEGER NOT NULL DEFAULT 1,
            volume          INTEGER,
            volume_by_admin INTEGER NOT NULL DEFAULT 0,
            about           TEXT,
            raise_hand_rating INTEGER,
            video           TEXT,
            presentation    TEXT,
            video_joined    INTEGER NOT NULL DEFAULT 0,
            left            INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (call_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gcp_call ON group_call_participants(call_id, left, date);
        CREATE INDEX IF NOT EXISTS idx_gcp_source ON group_call_participants(call_id, source);

        CREATE TABLE IF NOT EXISTS group_call_local (          -- "muted by me" / volume I set for somebody else
            call_id   INTEGER NOT NULL,
            viewer_id INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            muted     INTEGER NOT NULL DEFAULT 0,
            volume    INTEGER,
            PRIMARY KEY (call_id, viewer_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS group_call_subs (
            call_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (call_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS group_call_invites (        -- conference invitations (the message is in a private chat)
            call_id  INTEGER NOT NULL,
            user_id  INTEGER NOT NULL,                         -- invitee
            inviter_id INTEGER NOT NULL,
            msg_id   INTEGER,                                  -- messages.id of the invitee's service message
            state    TEXT NOT NULL DEFAULT 'pending',          -- pending | joined | declined
            video    INTEGER NOT NULL DEFAULT 0,
            date     INTEGER NOT NULL,
            PRIMARY KEY (call_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_gci_msg ON group_call_invites(msg_id);
        CREATE TABLE IF NOT EXISTS group_call_blocks (
            call_id INTEGER NOT NULL, sub_chain_id INTEGER NOT NULL, height INTEGER NOT NULL, block BLOB NOT NULL,
            PRIMARY KEY (call_id, sub_chain_id, height)
        );
        CREATE TABLE IF NOT EXISTS group_call_messages (
            call_id   INTEGER NOT NULL,
            id        INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            peer_type TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            random_id INTEGER,
            text      TEXT NOT NULL,
            entities  TEXT,
            from_admin INTEGER NOT NULL DEFAULT 0,
            date      INTEGER NOT NULL,
            PRIMARY KEY (call_id, id)
        );
        CREATE TABLE IF NOT EXISTS group_call_settings (       -- default join_as / send_as, RTMP keys
            user_id INTEGER NOT NULL, scope TEXT NOT NULL, ref INTEGER NOT NULL,
            peer_type TEXT, peer_id INTEGER, value TEXT,
            PRIMARY KEY (user_id, scope, ref)
        );
        CREATE INDEX IF NOT EXISTS idx_gcs_value ON group_call_settings(value);
        """
    )
    db._ensure_columns(conn, "group_calls", {"story_peer": "INTEGER", "story_id": "INTEGER"})
    db._ensure_columns(conn, "group_call_messages", {"paid_stars": "INTEGER NOT NULL DEFAULT 0"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_group_calls_story ON group_calls(story_peer, state)")
    conn.commit()


def _call(call_id):
    r = _q("SELECT * FROM group_calls WHERE id=?", (call_id,)).fetchone()
    return dict(r) if r else None


def _chat_call(chat_id: int):
    """The unfinished (active or scheduled) call of a chat, if any."""
    r = _q("SELECT * FROM group_calls WHERE chat_id=? AND state!='discarded' ORDER BY id DESC LIMIT 1",
           (chat_id,)).fetchone()
    return dict(r) if r else None


def _parts(call_id: int, include_left: bool = False) -> list[dict]:
    sql = "SELECT * FROM group_call_participants WHERE call_id=?" + ("" if include_left else " AND left=0")
    return [dict(r) for r in _q(sql + " ORDER BY date ASC, user_id ASC", (call_id,)).fetchall()]


def _part(call_id: int, user_id: int):
    r = _q("SELECT * FROM group_call_participants WHERE call_id=? AND user_id=?", (call_id, user_id)).fetchone()
    return dict(r) if r else None


def _count(call_id: int) -> int:
    return _q("SELECT COUNT(*) FROM group_call_participants WHERE call_id=? AND left=0", (call_id,)).fetchone()[0]


def _bump(call_id: int) -> int:
    _exec("UPDATE group_calls SET version=version+1 WHERE id=?", (call_id,))
    return _q("SELECT version FROM group_calls WHERE id=?", (call_id,)).fetchone()[0]


def chat_call_flags(chat_id: int) -> tuple[bool, bool]:
    """(call_active, call_not_empty) for the chat / channel TL objects."""
    c = _chat_call(chat_id)
    if c is None or c["state"] != "active":
        return False, False
    return True, _count(c["id"]) > 0


def chat_input_call(chat_id: int):
    """InputGroupCall for chatFull / channelFull ``call`` (None if the chat has no running call)."""
    c = _chat_call(chat_id)
    if c is None:
        return None
    return TL.from_dict({"_": "inputGroupCall", "id": c["id"], "access_hash": c["access_hash"]})


def default_join_as(user_id: int, chat_id: int):
    r = _q("SELECT peer_type, peer_id FROM group_call_settings WHERE user_id=? AND scope='join_as' AND ref=?",
           (user_id, chat_id)).fetchone()
    return _peer_dict(r["peer_type"], r["peer_id"]) if r else None


def _peer_dict(ptype: str, pid: int) -> dict:
    if ptype == "channel":
        return {"_": "peerChannel", "channel_id": pid}
    if ptype == "chat":
        return {"_": "peerChat", "chat_id": pid}
    return {"_": "peerUser", "user_id": pid}


def _json(s, default=None):
    try:
        return json.loads(s) if s else default
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# TL builders
# --------------------------------------------------------------------------

def input_call_tl(c: dict) -> TL:
    return TL.from_dict({"_": "inputGroupCall", "id": c["id"], "access_hash": c["access_hash"]})


def invite_link(c: dict, hash_: str | None = None) -> str | None:
    if c["conference"]:
        return f"https://t.me/call/{c['invite_hash']}" if c["invite_hash"] else None
    if not hash_:
        return None
    chat = db.get_chat(c["chat_id"]) if c["chat_id"] else None
    uname = (chat or {}).get("username")
    return f"https://t.me/{uname}?voicechat={hash_}" if uname else f"https://t.me/c/{c['chat_id']}?voicechat={hash_}"


def _video_tl(v: dict | None):
    if not v:
        return None
    d = {"_": "groupCallParticipantVideo", "endpoint": v.get("endpoint", ""),
         "source_groups": [TL.from_dict({"_": "groupCallParticipantVideoSourceGroup", "semantics": s.get("semantics", ""),
                                         "sources": [int(x) for x in s.get("sources", [])]})
                           for s in v.get("source_groups", [])]}
    if v.get("paused"):
        d["paused"] = True
    if v.get("audio_source"):
        d["audio_source"] = int(v["audio_source"])
    return TL.from_dict(d)


def participant_tl(p: dict, viewer_id: int, call: dict | None = None, left: bool | None = None) -> TL:
    local = _q("SELECT muted, volume FROM group_call_local WHERE call_id=? AND viewer_id=? AND user_id=?",
               (p["call_id"], viewer_id, p["user_id"])).fetchone()
    is_left = bool(p["left"]) if left is None else left
    d = {"_": "groupCallParticipant", "peer": TL.from_dict(_peer_dict(p["peer_type"], p["peer_id"])),
         "date": p["date"], "source": p["source"], "muted": bool(p["muted"]),
         "left": is_left, "can_self_unmute": bool(p["can_self_unmute"]),
         "self": p["user_id"] == viewer_id, "video_joined": bool(p["video_joined"])}
    if p.get("active_date"):
        d["active_date"] = p["active_date"]
    vol = p["volume"]
    if local is not None:
        if local["muted"]:
            d["muted_by_you"] = True
        if local["volume"] is not None and not (p["volume_by_admin"] and vol):
            vol = local["volume"]
    if vol:
        d["volume"] = vol
        if p["volume_by_admin"]:
            d["volume_by_admin"] = True
    if p.get("about"):
        d["about"] = p["about"]
    if p.get("raise_hand_rating") is not None:
        d["raise_hand_rating"] = p["raise_hand_rating"]
    v = _json(p.get("video"))
    if _video_active(v):
        d["video"] = _video_tl(v)
    pr = _json(p.get("presentation"))
    if pr:
        d["presentation"] = _video_tl(pr)
    return TL.from_dict(d)


def group_call_tl(c: dict, viewer_id: int) -> TL:
    if c["state"] == "discarded":
        return TL.from_dict({"_": "groupCallDiscarded", "id": c["id"], "access_hash": c["access_hash"],
                             "duration": max(0, (c["end_date"] or _now()) - (c["start_date"] or c["date"]))})
    admin = is_admin(c, viewer_id)
    d = {"_": "groupCall", "id": c["id"], "access_hash": c["access_hash"], "participants_count": _count(c["id"]),
         "unmuted_video_limit": UNMUTED_VIDEO_LIMIT, "version": c["version"], "join_date_asc": True,
         "join_muted": bool(c["join_muted"]), "can_change_join_muted": admin,
         "can_start_video": bool(c["can_start_video"]), "rtmp_stream": bool(c["rtmp_stream"]),
         "conference": bool(c["conference"]), "creator": c["creator_id"] == viewer_id,
         "messages_enabled": bool(c["messages_enabled"]), "can_change_messages_enabled": admin,
         "record_video_active": bool(c["record_start_date"] and c["record_video"])}
    if c["title"]:
        d["title"] = c["title"]
    if c["rtmp_stream"]:
        d["stream_dc_id"] = 2
    if c["record_start_date"]:
        d["record_start_date"] = c["record_start_date"]
    if c["state"] == "scheduled" and c["schedule_date"]:
        d["schedule_date"] = c["schedule_date"]
        d["schedule_start_subscribed"] = _q("SELECT 1 FROM group_call_subs WHERE call_id=? AND user_id=?",
                                            (c["id"], viewer_id)).fetchone() is not None
    if c["conference"] and c["invite_hash"]:
        d["invite_link"] = invite_link(c)
    return TL.from_dict(d)


def action_tl(action_type: str, data: dict):
    """Service messages written by this module (hooked into build_message_action)."""
    if action_type in ("group_call", "group_call_scheduled", "group_call_invite"):
        call = TL.from_dict({"_": "inputGroupCall", "id": data.get("call_id", 0), "access_hash": data.get("access_hash", 0)})
        if action_type == "group_call":
            d = {"_": "messageActionGroupCall", "call": call}
            if data.get("duration") is not None:
                d["duration"] = int(data["duration"])
            return TL.from_dict(d)
        if action_type == "group_call_scheduled":
            return TL.from_dict({"_": "messageActionGroupCallScheduled", "call": call,
                                 "schedule_date": data.get("schedule_date", 0)})
        return TL.from_dict({"_": "messageActionInviteToGroupCall", "call": call,
                             "users": [int(u) for u in data.get("users", [])]})
    if action_type == "conference_call":
        d = {"_": "messageActionConferenceCall", "call_id": data.get("call_id", 0)}
        for k in ("missed", "active", "video"):
            if data.get(k):
                d[k] = True
        if data.get("duration"):
            d["duration"] = int(data["duration"])
        others = data.get("other_participants")
        if others:
            d["other_participants"] = [TL.from_dict({"_": "peerUser", "user_id": int(u)}) for u in others]
        return TL.from_dict(d)
    return None


# --------------------------------------------------------------------------
# permissions
# --------------------------------------------------------------------------

def is_admin(c: dict, uid: int) -> bool:
    """May change the call's settings / end it / mute others: the creator, and for chat calls a ``manage_call`` admin."""
    if c["creator_id"] == uid:
        return True
    if c["chat_id"]:
        chat = db.get_chat(c["chat_id"])
        return chat is not None and chdb.can(chat, uid, "manage_call")
    return False


def story_call_viewer(c: dict, uid: int) -> bool:
    """May ``uid`` watch the live story of this call?"""
    if c["creator_id"] == uid:
        return True
    f = STORY_HOOKS["can_view"]
    return bool(f and f(c["story_peer"], c["story_id"], uid))


def _is_member(chat: dict, uid: int) -> bool:
    if not db.is_chat_member(chat["id"], uid):
        return False
    return not (chat["kind"] in ("megagroup", "broadcast") and chdb.is_kicked(chat["id"], uid))


def can_access(c: dict, uid: int) -> bool:
    if is_story_call(c):
        return story_call_viewer(c, uid)
    if c["chat_id"]:
        chat = db.get_chat(c["chat_id"])
        if chat is not None and _is_member(chat, uid):
            return True
        p = _part(c["id"], uid)                      # joined with an invite link
        return p is not None and not p["left"]
    if c["creator_id"] == uid:
        return True
    p = _part(c["id"], uid)
    if p is not None:
        return True
    return _q("SELECT 1 FROM group_call_invites WHERE call_id=? AND user_id=?", (c["id"], uid)).fetchone() is not None


def audience(c: dict) -> set[int]:
    """Everybody who must learn about call-level changes (updateGroupCall)."""
    ids = {p["user_id"] for p in _parts(c["id"])}
    if is_story_call(c):
        ids.add(c["creator_id"])
        f = STORY_HOOKS["audience"]
        if f:
            ids |= set(f(c["story_peer"], c["story_id"]))
    elif c["chat_id"]:
        ids |= {p["user_id"] for p in db.get_chat_participants(c["chat_id"])}
    else:
        ids.add(c["creator_id"])
        ids |= {r[0] for r in _q("SELECT user_id FROM group_call_invites WHERE call_id=? AND state='pending'",
                                 (c["id"],)).fetchall()}
    return ids


def _parse_params(data) -> dict | None:
    if not data:
        return {}
    try:
        v = json.loads(data)
    except (TypeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _video_from_params(params: dict, source: int, stopped: bool) -> dict | None:
    """Video description from a join payload.

    tgcalls puts the SSRCs of its (not yet started) camera into EVERY join payload; ``video_stopped`` only says that the
    camera is off right now, and it is started later with ``editGroupCallParticipant(video_stopped=false)``.  So with
    ``stopped`` the description is kept but marked ``inactive`` (hidden from other participants) instead of dropped -
    otherwise there would be nothing to start."""
    groups = []
    for s in sfu_mod.video_groups(params):
        try:
            srcs = [int(x) & 0xFFFFFFFF for x in (s.get("sources") or [])][:8]
        except (TypeError, ValueError):
            continue
        if srcs:
            groups.append({"semantics": str(s.get("semantics", "SIM"))[:16], "sources": srcs})
    if not groups:
        return None
    nested = params.get("video") if isinstance(params.get("video"), dict) else {}
    v = {"endpoint": str(params.get("endpoint") or nested.get("endpoint") or f"v{source:08x}")[:64],
         "source_groups": groups[:4], "audio_source": source}
    if stopped:
        v["inactive"] = True
    return v


def _video_active(v: dict | None) -> bool:
    return bool(v) and not v.get("inactive")


def _to_i32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v >= (1 << 31) else v


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

_TASKS: list = []
_MSG_FLOOD: dict[int, list] = {}


# --------------------------------------------------------------------------
# RTMP ingest / live streams
# --------------------------------------------------------------------------

_RTMP = None


def _rtmp_port() -> int:
    return (_RTMP.port if _RTMP is not None and _RTMP.port else RTMP_PORT) or 1935


def authorize_rtmp_key(key: str):
    """Stream key -> the active RTMP call it may publish into (or None)."""
    r = _q("SELECT user_id, scope, ref FROM group_call_settings WHERE scope IN ('rtmp_key', 'rtmp_key_story') "
           "AND value=?", (key,)).fetchone()
    if r is None:
        return None
    if r["scope"] == "rtmp_key_story":
        row = _q("SELECT * FROM group_calls WHERE story_peer=? AND state='active' AND rtmp_stream=1 AND creator_id=? "
                 "ORDER BY id DESC LIMIT 1", (r["ref"], r["user_id"])).fetchone()
        return dict(row) if row else None
    chat = db.get_chat(r["ref"])
    c = _chat_call(r["ref"])
    if chat is None or chat["creator_id"] != r["user_id"] or c is None or c["state"] != "active" or not c["rtmp_stream"]:
        return None
    return c


def create_live_call(creator_id: int, story_peer: int, story_id: int, random_id: int, rtmp: bool,
                     title: str | None = None, messages_enabled: bool = True) -> dict:
    """The group call behind a live story.  It belongs to no chat: who may watch is decided by the story's privacy."""
    now = _now()
    cur = _exec(
        "INSERT INTO group_calls (access_hash, chat_id, creator_id, random_id, title, state, date, start_date, "
        "rtmp_stream, join_muted, messages_enabled, story_peer, story_id) VALUES (?,NULL,?,?,?,'active',?,?,?,1,?,?,?)",
        (_rand63(), creator_id, random_id, title or None, now, now, 1 if rtmp else 0,
         1 if messages_enabled else 0, story_peer, story_id))
    return _call(cur.lastrowid)


def live_call_by_random(creator_id: int, random_id: int):
    r = _q("SELECT * FROM group_calls WHERE creator_id=? AND random_id=? AND story_peer IS NOT NULL",
           (creator_id, random_id)).fetchone()
    return dict(r) if r else None


def live_call_of_peer(story_peer: int):
    r = _q("SELECT * FROM group_calls WHERE story_peer=? AND state!='discarded' ORDER BY id DESC LIMIT 1",
           (story_peer,)).fetchone()
    return dict(r) if r else None


def stream_part(me: dict, loc):
    """upload.getFile with inputGroupCallStream -> (bytes, None) or (None, rpc error name)."""
    inp = loc.call
    c = _call(getattr(inp, "id", 0)) if getattr(inp, "_", "") == "inputGroupCall" else None
    if c is None or c["access_hash"] != inp.access_hash or c["state"] != "active" or not c["rtmp_stream"]:
        return None, "GROUPCALL_INVALID"
    if not can_access(c, me["id"]):
        return None, "GROUPCALL_FORBIDDEN"
    if loc.scale != 0:
        return None, "TIME_INVALID"
    st = rtmp_mod.get_stream(c["id"])
    if st is None:
        return None, "TIME_TOO_BIG"
    kind = "v" if g(loc, "video_channel", None) is not None else "a"
    if kind == "v" and loc.video_channel != 1:
        return None, "TIME_INVALID"
    blob, state = st.get(kind, int(loc.time_ms))
    if state == "ok":
        return blob, None
    return None, "TIME_TOO_BIG" if state == "future" else "TIME_INVALID"


def _on_publish(call_id: int, live: bool) -> None:
    if not live:
        _LIVE_IDLE.setdefault(call_id, _now())
    else:
        _LIVE_IDLE.pop(call_id, None)


def register(pilt, helpers, public_ip: str = "127.0.0.1") -> None:
    global _H, _PILT, _PUBLIC_IP
    _H, _PILT, _PUBLIC_IP = helpers, pilt, public_ip
    add = pilt.on_message

    global _SFU
    if _MEDIA is None and sfu_mod.UDP_PORT:
        _SFU = sfu_mod.Sfu(public_ip, lambda cid, uid: bool((_part(cid, uid) or {}).get("muted")))
        set_media_backend(_SFU)
        try:
            async def _start_sfu():
                try:
                    await _SFU.start()
                except Exception:
                    logger.exception("group call SFU failed to start")
            _TASKS.append(asyncio.get_running_loop().create_task(_start_sfu()))
        except RuntimeError:
            pass                                    # no loop yet (tests): the SFU starts on the first join
        if public_ip in ("127.0.0.1", "localhost", "::1"):
            logger.warning("group calls: VELKRYN_PUBLIC_IP is {ip} - media only reaches clients on this machine; "
                           "open {p}/udp and {p}/tcp (ICE-TCP; VELKRYN_GROUPCALL_TCP_PORT), IPv6: VELKRYN_PUBLIC_IP6", ip=public_ip, p=sfu_mod.UDP_PORT)

    global _RTMP
    if RTMP_PORT and _RTMP is None:
        _RTMP = rtmp_mod.IngestServer(os.getenv("VELKRYN_RTMP_HOST", "0.0.0.0"), RTMP_PORT, authorize_rtmp_key,
                                      _on_publish)

        async def _start_rtmp():
            try:
                await _RTMP.start()
            except Exception:
                logger.exception("RTMP ingest failed to start (port {p})", p=RTMP_PORT)
        try:
            _TASKS.append(asyncio.get_running_loop().create_task(_start_rtmp()))
        except RuntimeError:
            pass
        if public_ip in ("127.0.0.1", "localhost", "::1"):
            logger.warning("RTMP ingest: VELKRYN_PUBLIC_IP is {ip} - streamers can only publish from this machine; "
                           "open {p}/tcp", ip=public_ip, p=RTMP_PORT)

    def need_user(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    # ---------- plumbing ----------

    def chats_for(c: dict, viewer_id: int, parts: list[dict] | None = None) -> list:
        ids, out = [], []
        if c["chat_id"]:
            ids.append(c["chat_id"])
        for p in parts or []:
            if p["peer_type"] in ("channel", "chat"):
                ids.append(p["peer_id"])
        for cid in dict.fromkeys(ids):
            ch = db.get_chat(cid)
            if ch is not None:
                out.append(TL.from_dict(helpers.chat_or_channel_tl(ch, viewer_id)))
        return out

    def envelope(viewer: dict, updates: list, user_ids=(), chats=()) -> TL:
        users = helpers.users_tl_for_ids(set(user_ids) | {viewer["id"]}, viewer)
        return TL.from_dict(helpers.build_updates(updates, users, list(chats), _now()))

    async def push_env(uid: int, env: TL, exclude=None):
        try:
            await _PILT.push_to_users({uid}, env, exclude_client=exclude, exclude_same_session=exclude is not None)
        except Exception:
            logger.exception("groupcalls push")

    async def fanout(uids, build, exclude_client=None, exclude_uid=None):
        """``build(viewer) -> (updates, user_ids, chats)`` is called per recipient (updates differ per viewer)."""
        for uid in uids:
            viewer = db.get_user(uid)
            if viewer is None:
                continue
            ups, user_ids, chats = build(viewer)
            if not ups:
                continue
            ex = exclude_client if uid == exclude_uid else None
            await push_env(uid, envelope(viewer, ups, user_ids, chats), ex)

    def call_update(c: dict, viewer_id: int) -> TL:
        d = {"_": "updateGroupCall", "call": group_call_tl(c, viewer_id)}
        if c["chat_id"]:
            chat = db.get_chat(c["chat_id"])
            if chat is not None:
                d["peer"] = TL.from_dict(helpers.peer_dict_for_chat(chat))
        return TL.from_dict(d)

    def parts_update(c: dict, parts: list[dict], viewer_id: int, version: int | None = None, left=None) -> TL:
        return TL.from_dict({"_": "updateGroupCallParticipants", "call": input_call_tl(c),
                             "participants": [participant_tl(p, viewer_id, c, left) for p in parts],
                             "version": c["version"] if version is None else version})

    async def announce_call(c: dict, actor_client=None, actor_id=None, to=None):
        """updateGroupCall (+ the chat object, whose call_active flags changed) to everybody concerned."""
        def build(viewer):
            return [call_update(c, viewer["id"])], set(), chats_for(c, viewer["id"])
        await fanout(to if to is not None else audience(c), build, actor_client, actor_id)

    async def announce_parts(c: dict, parts: list[dict], actor_client=None, actor_id=None, left=None, version=None):
        uids = {p["user_id"] for p in _parts(c["id"])} | {p["user_id"] for p in parts}

        def build(viewer):
            return ([parts_update(c, parts, viewer["id"], version, left)],
                    {p["user_id"] for p in parts if p["peer_type"] == "user"}, chats_for(c, viewer["id"], parts))
        await fanout(uids, build, actor_client, actor_id)

    def result(viewer: dict, updates: list, c: dict | None = None, parts: list[dict] | None = None) -> TL:
        uids = {p["user_id"] for p in parts or [] if p["peer_type"] == "user"}
        chats = chats_for(c, viewer["id"], parts) if c is not None else []
        return envelope(viewer, updates, uids, chats)

    async def post_service(c_chat: dict, actor_id: int, action_type: str, data: dict, actor_client=None):
        """Service message in the chat (+ push to all members).  Returns the update for the actor's own result."""
        svc = db.add_chat_service_message(actor_id, c_chat["id"], action_type, data)
        row = db.get_message(svc["id"])
        is_ch = c_chat["kind"] in ("megagroup", "broadcast")
        pts = db.bump_chat_pts(c_chat["id"]) if is_ch else 0
        mine = None
        for p in db.get_chat_participants(c_chat["id"]):
            uid = p["user_id"]
            viewer = db.get_user(uid)
            if viewer is None:
                continue
            upd = TL.from_dict({"_": "updateNewChannelMessage" if is_ch else "updateNewMessage",
                                "message": helpers.row_to_tl_message(row, uid), "pts": pts, "pts_count": 1})
            if not is_ch:
                helpers.assign_common_pts([upd], uid)
            if uid == actor_id and actor_client is not None:
                mine = upd
                await push_env(uid, envelope(viewer, [upd], {actor_id}, [TL.from_dict(helpers.chat_or_channel_tl(c_chat, uid))]),
                               actor_client)
            else:
                await push_env(uid, envelope(viewer, [upd], {actor_id}, [TL.from_dict(helpers.chat_or_channel_tl(c_chat, uid))]))
        return mine

    # ---------- resolving ----------

    def resolve_call(me: dict, inp, *, joining: bool = False):
        """InputGroupCall -> (call row, error).  Slugs / invitation messages are access by themselves."""
        t = getattr(inp, "_", "")
        c = None
        if t == "inputGroupCall":
            c = _call(inp.id)
            if c is None or c["access_hash"] != inp.access_hash:
                return None, err(400, "GROUPCALL_INVALID")
        elif t == "inputGroupCallSlug":
            r = _q("SELECT * FROM group_calls WHERE conference=1 AND invite_hash=? AND state!='discarded'",
                   (inp.slug,)).fetchone()
            if r is None:
                return None, err(400, "GROUPCALL_INVALID")
            c = dict(r)
            if not joining:
                return None, err(400, "GROUPCALL_INVALID")
            _exec("INSERT OR IGNORE INTO group_call_invites (call_id, user_id, inviter_id, msg_id, state, video, date) "
                  "VALUES (?,?,?,NULL,'pending',0,?)", (c["id"], me["id"], c["creator_id"], _now()))
            return c, None
        elif t == "inputGroupCallInviteMessage":
            r = _q("SELECT call_id FROM group_call_invites WHERE msg_id=? AND user_id=?", (inp.msg_id, me["id"])).fetchone()
            c = _call(r[0]) if r else None
            if c is None:
                return None, err(400, "GROUPCALL_INVALID")
        else:
            return None, err(400, "GROUPCALL_INVALID")
        if c["state"] == "discarded":
            return c, err(400, "GROUPCALL_INVALID")
        if not can_access(c, me["id"]) and not (joining and c["chat_id"]):
            return None, err(403, "GROUPCALL_FORBIDDEN")           # (chat calls: join checks invite links itself)
        return c, None

    def touch(c: dict, uid: int):
        _exec("UPDATE group_call_participants SET last_seen=? WHERE call_id=? AND user_id=?", (_now(), c["id"], uid))

    def resolve_peer_ref(me: dict, inp) -> tuple[str, int] | None:
        """InputPeer of a participant / join_as -> (peer_type, peer_id)."""
        t = getattr(inp, "_", "")
        if t == "inputPeerSelf":
            return "user", me["id"]
        if t == "inputPeerUser":
            return "user", inp.user_id
        if t == "inputPeerChannel":
            return "channel", inp.channel_id
        if t == "inputPeerChat":
            return "chat", inp.chat_id
        return None

    def can_join_as(me: dict, ptype: str, pid: int) -> bool:
        if ptype == "user":
            return pid == me["id"]
        ch = db.get_chat(pid)
        return ch is not None and ch["kind"] in ("megagroup", "broadcast") and ch["creator_id"] == me["id"]

    def part_by_peer(c: dict, ptype: str, pid: int):
        r = _q("SELECT * FROM group_call_participants WHERE call_id=? AND peer_type=? AND peer_id=? AND left=0",
               (c["id"], ptype, pid)).fetchone()
        return dict(r) if r else None

    # ---------- leaving / ending ----------

    async def drop_participant(c: dict, p: dict, actor_client=None, actor_id=None, notify: bool = True):
        """Mark a participant as left, bump the version, tell everybody."""
        _exec("UPDATE group_call_participants SET left=1, raise_hand_rating=NULL WHERE call_id=? AND user_id=?",
              (c["id"], p["user_id"]))
        ver = _bump(c["id"])
        c = _call(c["id"])
        if _MEDIA is not None:
            try:
                await _MEDIA.leave(c, p)
            except Exception:
                logger.exception("media backend leave")
        gone = _part(c["id"], p["user_id"])
        if notify:
            await announce_parts(c, [gone], actor_client, actor_id, left=True, version=ver)
        if c["conference"] and c["state"] == "active" and _count(c["id"]) == 0:
            await end_call(c, by=None)
        elif c["chat_id"] and _count(c["id"]) == 0:
            await announce_call(c, to=None)       # call_not_empty flipped
        return c

    async def end_call(c: dict, by: int | None, actor_client=None):
        """Finish a call: everybody leaves, a service message with the duration is logged, everybody is told."""
        now = _now()
        cur = _exec("UPDATE group_calls SET state='discarded', end_date=? WHERE id=? AND state!='discarded'",
                    (now, c["id"]))
        if cur.rowcount == 0:
            return None
        was_started = c["state"] == "active"
        old_audience = audience(c)
        _LIVE_IDLE.pop(c["id"], None)
        await rtmp_mod.drop_call(c["id"])
        remaining = _parts(c["id"])
        _exec("UPDATE group_call_participants SET left=1 WHERE call_id=?", (c["id"],))
        c = _call(c["id"])
        if _MEDIA is not None:
            for p in remaining:
                try:
                    await _MEDIA.leave(c, p)
                except Exception:
                    logger.exception("media backend leave")
        if c["conference"]:
            await finish_conference_invites(c)
        mine = None
        if c["chat_id"] and was_started:
            chat = db.get_chat(c["chat_id"])
            if chat is not None:
                mine = await post_service(chat, by or c["creator_id"], "group_call",
                                          {"call_id": c["id"], "access_hash": c["access_hash"],
                                           "duration": max(0, now - (c["start_date"] or c["date"]))},
                                          actor_client if by else None)
        await announce_call(c, actor_client if by else None, by, to=old_audience | {p["user_id"] for p in remaining})
        if is_story_call(c) and STORY_HOOKS["ended"]:
            try:
                await STORY_HOOKS["ended"](c)
            except Exception:
                logger.exception("live story end hook")
        return mine

    async def finish_conference_invites(c: dict):
        """The invitation messages of an ended conference become "missed" / carry the duration."""
        dur = max(0, (c["end_date"] or _now()) - (c["start_date"] or c["date"]))
        for r in _q("SELECT * FROM group_call_invites WHERE call_id=?", (c["id"],)).fetchall():
            await update_invite_message(c, dict(r), joined=r["state"] == "joined", duration=dur if r["state"] == "joined" else 0)

    async def update_invite_message(c: dict, inv: dict, joined: bool, duration: int = 0, declined: bool = False):
        if not inv.get("msg_id"):
            return
        row = db.get_message(inv["msg_id"])
        if row is None:
            return
        data = _json(row.get("action_data"), {})
        data.update({"active": False, "missed": not joined and not declined})
        if duration:
            data["duration"] = duration
        _exec("UPDATE messages SET action_data=? WHERE id=?", (json.dumps(data), inv["msg_id"]))
        row = db.get_message(inv["msg_id"])
        for uid in (inv["user_id"], inv["inviter_id"]):
            viewer = db.get_user(uid)
            if viewer is None:
                continue
            upd = TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(row, uid),
                                "pts": 0, "pts_count": 1})
            helpers.assign_common_pts([upd], uid)
            await push_env(uid, envelope(viewer, [upd], {inv["user_id"], inv["inviter_id"]}))

    # ---------- sweeper ----------

    async def sweep():
        now = _now()
        for r in _q("SELECT p.*, c.id AS cid FROM group_call_participants p JOIN group_calls c ON c.id=p.call_id "
                    "WHERE p.left=0 AND c.state='active' AND p.last_seen < ?", (now - PARTICIPANT_TIMEOUT,)).fetchall():
            c = _call(r["cid"])
            if c is not None and c["state"] == "active":
                logger.info("group call {id}: dropping idle participant {u}", id=c["id"], u=r["user_id"])
                await drop_participant(c, dict(r))
        for r in _q("SELECT * FROM group_calls WHERE story_peer IS NOT NULL AND state='active'").fetchall():
            c = dict(r)
            streaming = c["id"] in rtmp_mod.SESSIONS if c["rtmp_stream"] else \
                (_part(c["id"], c["creator_id"]) or {}).get("left", 1) == 0
            if streaming:
                _LIVE_IDLE.pop(c["id"], None)
            else:
                since = _LIVE_IDLE.setdefault(c["id"], now)
                if now - since > LIVE_IDLE_TIMEOUT:
                    logger.info("live story call {id}: no streamer for {t}s, ending", id=c["id"], t=now - since)
                    await end_call(c, by=None)
        for r in _q("SELECT * FROM group_calls WHERE state='scheduled' AND schedule_date < ?",
                    (now - 24 * 3600,)).fetchall():      # a scheduled call nobody started for a day expires
            await end_call(dict(r), by=None)

    async def sweeper():
        while True:
            await asyncio.sleep(SWEEP_INTERVAL)
            try:
                await sweep()
                if _SFU is not None:
                    _SFU.sweep()
            except Exception:
                logger.exception("group call sweep")

    try:
        _TASKS.append(asyncio.get_running_loop().create_task(sweeper()))
    except RuntimeError:
        pass
    register.sweep = sweep

    # ====================== creating / starting / ending ======================

    @add("phone.createGroupCall")
    async def create_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        target = helpers.resolve_input_peer(o.peer, me)
        if target is None or target[0] != "chat":
            return err(400, "PEER_ID_INVALID")
        chat = target[1]
        if not _is_member(chat, me["id"]):
            return err(400, "CHAT_ID_INVALID" if chat["kind"] == "chat" else "CHANNEL_PRIVATE")
        if not chdb.can(chat, me["id"], "manage_call"):
            return err(403, "CHAT_ADMIN_REQUIRED")
        old = _q("SELECT * FROM group_calls WHERE creator_id=? AND random_id=?", (me["id"], o.random_id)).fetchone()
        if old is not None:                                             # retried request
            c = dict(old)
            return result(me, [call_update(c, me["id"])], c)
        if g(o, "rtmp_stream", False) and chat["creator_id"] != me["id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        if g(o, "rtmp_stream", False) and chat["kind"] == "chat":
            return err(400, "PEER_ID_INVALID")
        if _chat_call(chat["id"]) is not None:
            return err(400, "GROUPCALL_ALREADY_STARTED")
        title = (g(o, "title", "") or "")[:MAX_TITLE]
        sched = g(o, "schedule_date", None)
        now = _now()
        if sched is not None and sched < now + MIN_SCHEDULE_AHEAD:
            return err(400, "SCHEDULE_DATE_INVALID")
        cur = _exec(
            "INSERT INTO group_calls (access_hash, chat_id, creator_id, random_id, title, state, date, start_date, "
            "schedule_date, rtmp_stream, join_muted, messages_enabled, invite_hash, speak_hash) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,1,NULL,NULL)",
            (_rand63(), chat["id"], me["id"], o.random_id, title or None, "scheduled" if sched else "active", now,
             None if sched else now, sched, 1 if g(o, "rtmp_stream", False) else 0,
             1 if chat["kind"] == "broadcast" and not g(o, "rtmp_stream", False) else 0))
        c = _call(cur.lastrowid)
        if sched:
            mine = await post_service(chat, me["id"], "group_call_scheduled",
                                      {"call_id": c["id"], "access_hash": c["access_hash"], "schedule_date": sched}, client)
        else:
            mine = await post_service(chat, me["id"], "group_call",
                                      {"call_id": c["id"], "access_hash": c["access_hash"]}, client)
        await announce_call(c, client, me["id"])
        ups = [call_update(c, me["id"])] + ([mine] if mine is not None else [])
        return result(me, ups, c)

    @add("phone.startScheduledGroupCall")
    async def start_scheduled_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        if not is_admin(c, me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        if c["state"] != "scheduled":
            return err(400, "GROUPCALL_NOT_MODIFIED")
        now = _now()
        _exec("UPDATE group_calls SET state='active', start_date=?, schedule_date=NULL WHERE id=? AND state='scheduled'",
              (now, c["id"]))
        c = _call(c["id"])
        mine = None
        chat = db.get_chat(c["chat_id"]) if c["chat_id"] else None
        if chat is not None:
            mine = await post_service(chat, me["id"], "group_call", {"call_id": c["id"], "access_hash": c["access_hash"]},
                                      client)
        await announce_call(c, client, me["id"])
        _exec("DELETE FROM group_call_subs WHERE call_id=?", (c["id"],))
        return result(me, [call_update(c, me["id"])] + ([mine] if mine is not None else []), c)

    @add("phone.toggleGroupCallStartSubscription")
    async def toggle_start_subscription(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if c["state"] != "scheduled":
            return err(400, "GROUPCALL_NOT_MODIFIED")
        if bool(o.subscribed._ == "boolTrue" if hasattr(o.subscribed, "_") else o.subscribed):
            _exec("INSERT OR IGNORE INTO group_call_subs (call_id, user_id) VALUES (?,?)", (c["id"], me["id"]))
        else:
            _exec("DELETE FROM group_call_subs WHERE call_id=? AND user_id=?", (c["id"], me["id"]))
        return result(me, [call_update(c, me["id"])], c)

    @add("phone.discardGroupCall")
    async def discard_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        if not is_admin(c, me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        mine = await end_call(c, me["id"], client)
        c = _call(c["id"])
        return result(me, [call_update(c, me["id"])] + ([mine] if mine is not None else []), c)

    # ====================== join / leave ======================

    @add("phone.joinGroupCall")
    async def join_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call, joining=True)
        if e:
            return e
        if c["state"] == "discarded":
            return err(400, "GROUPCALL_INVALID")
        if c["state"] == "scheduled":
            return err(400, "GROUPCALL_INVALID")
        params = _parse_params(getattr(o.params, "data", None))
        if params is None:
            return err(400, "DATA_JSON_INVALID")
        invite_hash = g(o, "invite_hash", None)
        by_invite = None
        if c["chat_id"]:
            chat = db.get_chat(c["chat_id"])
            if not (chat and _is_member(chat, me["id"])):
                if invite_hash and invite_hash in (c["invite_hash"], c["speak_hash"]):
                    by_invite = "speak" if invite_hash == c["speak_hash"] else "listen"
                else:
                    return err(403, "GROUPCALL_FORBIDDEN")
            elif invite_hash and invite_hash in (c["invite_hash"], c["speak_hash"]):
                by_invite = "speak" if invite_hash == c["speak_hash"] else "listen"
        # who joins
        ptype, pid = "user", me["id"]
        if o.join_as is not None and getattr(o.join_as, "_", "") != "inputPeerEmpty":
            ref = resolve_peer_ref(me, o.join_as)
            if ref is None or not can_join_as(me, *ref):
                return err(400, "JOIN_AS_PEER_INVALID")
            ptype, pid = ref
        # the same peer may not be in the call through another account
        dup = part_by_peer(c, ptype, pid)
        if dup is not None and dup["user_id"] != me["id"]:
            return err(400, "JOIN_AS_PEER_INVALID")
        existing = _part(c["id"], me["id"])
        limit = MAX_CONFERENCE_PARTICIPANTS if c["conference"] else MAX_PARTICIPANTS
        if (existing is None or existing["left"]) and _count(c["id"]) >= limit:
            return err(400, "GROUPCALL_PARTICIPANTS_TOO_MUCH")
        block = None
        if c["conference"]:
            block = bytes(g(o, "block", b"") or b"")
            if not g(o, "public_key", None) or not block or len(block) > MAX_BLOCK:
                return err(400, "BLOCK_INVALID")
        is_adm = is_admin(c, me["id"])
        can_unmute = (not c["join_muted"]) or is_adm or by_invite == "speak"
        if by_invite == "listen":
            can_unmute = is_adm
        muted = bool(g(o, "muted", False)) or not can_unmute
        taken = {r[0] for r in _q("SELECT source FROM group_call_participants WHERE call_id=? AND left=0 AND user_id!=?",
                                  (c["id"], me["id"])).fetchall()}
        try:
            source = _to_i32(int(params.get("ssrc")))
        except (TypeError, ValueError):
            source = 0
        if not source or source in taken:
            source = _to_i32(secrets.randbits(32))
            while source in taken or source == 0:
                source = _to_i32(secrets.randbits(32))
        video = _video_from_params(params, source, bool(g(o, "video_stopped", False)))
        now = _now()
        about = (existing or {}).get("about")
        if existing is not None:                       # re-join (another device / reconnect): keep nothing of the old state
            _exec("DELETE FROM group_call_participants WHERE call_id=? AND user_id=?", (c["id"], me["id"]))
        _exec("INSERT INTO group_call_participants (call_id, user_id, peer_type, peer_id, source, date, active_date, "
              "last_seen, muted, can_self_unmute, about, video, video_joined) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (c["id"], me["id"], ptype, pid, source, now, now, now, 1 if muted else 0, 1 if can_unmute else 0, about,
               json.dumps(video) if video else None, 1 if _video_active(video) else 0))
        if c["conference"]:
            add_block(c["id"], 0, block)
            _exec("UPDATE group_call_invites SET state='joined' WHERE call_id=? AND user_id=?", (c["id"], me["id"]))
            if c["start_date"] is None or _count(c["id"]) == 1:
                _exec("UPDATE group_calls SET start_date=? WHERE id=? AND (start_date IS NULL OR start_date=date)",
                      (now, c["id"]))
        _bump(c["id"])
        c = _call(c["id"])
        me_part = _part(c["id"], me["id"])
        ups = [parts_update(c, [me_part], me["id"]), call_update(c, me["id"])]
        conn_upd = await media_join(c, me_part, params, False)
        if conn_upd is not None:
            ups.append(conn_upd)
        was_empty = _count(c["id"]) == 1
        await announce_parts(c, [me_part], client, me["id"])
        if c["chat_id"] and was_empty:
            await announce_call(c, client, me["id"])               # call_not_empty
        if c["conference"]:
            await push_blocks(c, 0, exclude_uid=me["id"], client=client)
        return result(me, ups, c, [me_part])

    async def media_join(c: dict, p: dict, params: dict, presentation: bool):
        if _MEDIA is None:
            return None
        try:
            answer = await _MEDIA.join(c, p, params, presentation)
        except Exception:
            logger.exception("media backend join")
            return None
        if answer is None:
            return None
        d = {"_": "updateGroupCallConnection", "params": TL.from_dict({"_": "dataJSON", "data": json.dumps(answer)})}
        if presentation:
            d["presentation"] = True
        return TL.from_dict(d)

    @add("phone.leaveGroupCall")
    async def leave_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        p = _part(c["id"], me["id"])
        if p is None or p["left"] or (o.source and _to_i32(o.source) != p["source"] and o.source != p["source"]):
            return result(me, [], c)                                  # already gone: idempotent
        c = await drop_participant(c, p, client, me["id"])
        gone = _part(c["id"], me["id"])
        return result(me, [parts_update(c, [gone], me["id"], left=True)], c, [gone])

    @add("phone.checkGroupCall")
    async def check_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        touch(c, me["id"])
        wanted = {_to_i32(int(s)) for s in (request.obj.sources or [])}
        have = {r[0] for r in _q("SELECT source FROM group_call_participants WHERE call_id=? AND left=0",
                                 (c["id"],)).fetchall()}
        return {"_": "vector", "data": sorted(wanted & have)}

    # ====================== reading ======================

    def page(c: dict, viewer: dict, offset: str, limit: int, ids=None, sources=None):
        limit = max(1, min(int(limit or 20), PAGE_MAX))
        rows = _parts(c["id"])
        if ids:
            keys = set()
            for i in ids:
                ref = resolve_peer_ref(viewer, i)
                if ref:
                    keys.add(ref)
            rows = [p for p in rows if (p["peer_type"], p["peer_id"]) in keys]
        if sources:
            srcs = {_to_i32(int(s)) for s in sources}
            rows = [p for p in rows if p["source"] in srcs]
        if ids or sources:
            return rows[:PAGE_MAX], ""
        try:
            start = max(0, int(offset or 0))
        except ValueError:
            start = 0
        chunk = rows[start:start + limit]
        nxt = str(start + limit) if start + limit < len(rows) else ""
        return chunk, nxt

    @add("phone.getGroupCall")
    async def get_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        touch(c, me["id"])
        rows, nxt = page(c, me, "", request.obj.limit or 20)
        users = {p["user_id"] for p in rows if p["peer_type"] == "user"}
        return TL.from_dict({"_": "phone.groupCall", "call": group_call_tl(c, me["id"]),
                             "participants": [participant_tl(p, me["id"], c) for p in rows],
                             "participants_next_offset": nxt, "chats": chats_for(c, me["id"], rows),
                             "users": helpers.users_tl_for_ids(users | {me["id"]}, me)})

    @add("phone.getGroupParticipants")
    async def get_group_participants(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        touch(c, me["id"])
        rows, nxt = page(c, me, o.offset, o.limit, o.ids, o.sources)
        users = {p["user_id"] for p in rows if p["peer_type"] == "user"}
        return TL.from_dict({"_": "phone.groupParticipants", "count": _count(c["id"]),
                             "participants": [participant_tl(p, me["id"], c) for p in rows],
                             "next_offset": nxt, "chats": chats_for(c, me["id"], rows),
                             "users": helpers.users_tl_for_ids(users | {me["id"]}, me), "version": c["version"]})

    @add("phone.getGroupCallJoinAs")
    async def get_group_call_join_as(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        target = helpers.resolve_input_peer(request.obj.peer, me)
        if target is None or target[0] != "chat":
            return err(400, "PEER_ID_INVALID")
        chat = target[1]
        if not _is_member(chat, me["id"]):
            return err(400, "CHAT_ID_INVALID")
        peers = [TL.from_dict({"_": "peerUser", "user_id": me["id"]})]
        chats = []
        owned = [dict(r) for r in _q("SELECT id FROM chats WHERE creator_id=? AND kind IN ('megagroup','broadcast') "
                                     "ORDER BY id LIMIT 100", (me["id"],)).fetchall()]
        for r in owned:
            ch = db.get_chat(r["id"])
            if ch is None or ch.get("monoforum_of"):
                continue
            peers.append(TL.from_dict({"_": "peerChannel", "channel_id": ch["id"]}))
            chats.append(TL.from_dict(helpers.chat_or_channel_tl(ch, me["id"])))
        if chat["kind"] in ("megagroup", "broadcast") and chat["creator_id"] != me["id"] and chdb.can(chat, me["id"]):
            peers.append(TL.from_dict({"_": "peerChannel", "channel_id": chat["id"]}))   # anonymous admin: as the group
            chats.append(TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"])))
        return TL.from_dict({"_": "phone.joinAsPeers", "peers": peers, "chats": chats,
                             "users": helpers.users_tl_for_ids({me["id"]}, me)})

    @add("phone.saveDefaultGroupCallJoinAs")
    async def save_default_join_as(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        target = helpers.resolve_input_peer(o.peer, me)
        if target is None or target[0] != "chat":
            return err(400, "PEER_ID_INVALID")
        ref = resolve_peer_ref(me, o.join_as)
        if ref is None or not can_join_as(me, *ref):
            return err(400, "JOIN_AS_PEER_INVALID")
        _exec("INSERT OR REPLACE INTO group_call_settings (user_id, scope, ref, peer_type, peer_id) VALUES (?, 'join_as', ?, ?, ?)",
              (me["id"], target[1]["id"], ref[0], ref[1]))
        return _ok()

    @add("phone.saveDefaultSendAs")
    async def save_default_send_as(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        ref = resolve_peer_ref(me, o.send_as)
        if ref is None or not can_join_as(me, *ref):
            return err(400, "SEND_AS_PEER_INVALID")
        _exec("INSERT OR REPLACE INTO group_call_settings (user_id, scope, ref, peer_type, peer_id) VALUES (?, 'send_as', ?, ?, ?)",
              (me["id"], c["id"], ref[0], ref[1]))
        return _ok()

    # ====================== settings ======================

    def _bool(v):
        return bool(v._ == "boolTrue") if hasattr(v, "_") else bool(v)

    @add("phone.toggleGroupCallSettings")
    async def toggle_group_call_settings(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not is_admin(c, me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        changed = False
        if o.join_muted is not None:
            _exec("UPDATE group_calls SET join_muted=? WHERE id=?", (1 if _bool(o.join_muted) else 0, c["id"]))
            changed = True
        if o.messages_enabled is not None:
            _exec("UPDATE group_calls SET messages_enabled=? WHERE id=?", (1 if _bool(o.messages_enabled) else 0, c["id"]))
            changed = True
        if g(o, "reset_invite_hash", False):
            if c["conference"]:
                _exec("UPDATE group_calls SET invite_hash=? WHERE id=?", (_slug(), c["id"]))
            else:
                _exec("UPDATE group_calls SET invite_hash=NULL, speak_hash=NULL WHERE id=?", (c["id"],))
            changed = True
        if not changed:
            return err(400, "GROUPCALL_NOT_MODIFIED")
        _bump(c["id"])
        c = _call(c["id"])
        await announce_call(c, client, me["id"])
        return result(me, [call_update(c, me["id"])], c)

    @add("phone.editGroupCallTitle")
    async def edit_group_call_title(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not is_admin(c, me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        title = (o.title or "")[:MAX_TITLE]
        if (c["title"] or "") == title:
            return err(400, "GROUPCALL_NOT_MODIFIED")
        _exec("UPDATE group_calls SET title=? WHERE id=?", (title or None, c["id"]))
        c = _call(c["id"])
        await announce_call(c, client, me["id"])
        return result(me, [call_update(c, me["id"])], c)

    @add("phone.toggleGroupCallRecord")
    async def toggle_group_call_record(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not is_admin(c, me["id"]) or c["conference"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        if c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        start = bool(g(o, "start", False))
        if start == bool(c["record_start_date"]):
            return err(400, "GROUPCALL_NOT_MODIFIED")
        if start:
            _exec("UPDATE group_calls SET record_start_date=?, record_video=?, record_title=? WHERE id=?",
                  (_now(), 1 if g(o, "video", False) else 0, (g(o, "title", "") or "")[:MAX_TITLE] or None, c["id"]))
        else:
            _exec("UPDATE group_calls SET record_start_date=NULL, record_video=0 WHERE id=?", (c["id"],))
        _bump(c["id"])
        c = _call(c["id"])
        await announce_call(c, client, me["id"])
        return result(me, [call_update(c, me["id"])], c)

    @add("phone.exportGroupCallInvite")
    async def export_group_call_invite(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if is_story_call(c):
            return err(400, "GROUPCALL_INVALID")
        if c["conference"]:
            if _part(c["id"], me["id"]) is None and c["creator_id"] != me["id"]:
                return err(403, "GROUPCALL_FORBIDDEN")
            if not c["invite_hash"]:
                _exec("UPDATE group_calls SET invite_hash=? WHERE id=?", (_slug(), c["id"]))
                c = _call(c["id"])
            return TL.from_dict({"_": "phone.exportedGroupCallInvite", "link": invite_link(c)})
        if not is_admin(c, me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        col = "speak_hash" if g(o, "can_self_unmute", False) else "invite_hash"
        if not c[col]:
            _exec(f"UPDATE group_calls SET {col}=? WHERE id=?", (_slug(), c["id"]))
            c = _call(c["id"])
        return TL.from_dict({"_": "phone.exportedGroupCallInvite", "link": invite_link(c, c[col])})

    # ====================== participants ======================

    @add("phone.editGroupCallParticipant")
    async def edit_group_call_participant(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        ref = resolve_peer_ref(me, o.participant)
        if ref is None:
            return err(400, "PARTICIPANT_ID_INVALID")
        p = part_by_peer(c, *ref)
        if p is None:
            return err(400, "PARTICIPANT_ID_INVALID")
        mine = p["user_id"] == me["id"]
        adm = is_admin(c, me["id"])
        touch(c, me["id"])
        sets, args = [], []
        changed_remote = False          # visible to everybody (vs. only my own local settings)
        local = {}
        now = _now()

        if o.muted is not None:
            m = _bool(o.muted)
            if mine:
                if not m and not p["can_self_unmute"]:
                    return err(403, "GROUPCALL_FORBIDDEN")
                sets += ["muted=?", "active_date=?"]
                args += [1 if m else 0, now]
                if not m:
                    sets.append("raise_hand_rating=NULL")
                changed_remote = True
            elif adm:
                sets += ["muted=?", "can_self_unmute=?"]
                args += [1 if m else 0, 0 if m else 1]
                if not m:
                    sets.append("raise_hand_rating=NULL")
                changed_remote = True
            else:
                local["muted"] = 1 if m else 0
        if o.volume is not None:
            vol = max(0, min(int(o.volume), 20000))
            if mine:
                local["volume"] = vol
            elif adm:
                sets += ["volume=?", "volume_by_admin=1"]
                args.append(vol or None)
                changed_remote = True
            else:
                local["volume"] = vol
        if o.raise_hand is not None:
            if mine:
                if _bool(o.raise_hand):
                    if not p["muted"] or p["can_self_unmute"]:
                        return err(400, "GROUPCALL_NOT_MODIFIED")
                    sets.append("raise_hand_rating=?")
                    args.append(now * 1000 + secrets.randbelow(1000))
                else:
                    sets.append("raise_hand_rating=NULL")
                changed_remote = True
            elif adm and not _bool(o.raise_hand):
                sets.append("raise_hand_rating=NULL")
                changed_remote = True
            else:
                return err(403, "GROUPCALL_FORBIDDEN")
        video = _json(p["video"])
        video_dirty = False
        if o.video_stopped is not None:
            if not mine and not adm:
                return err(403, "GROUPCALL_FORBIDDEN")
            if _bool(o.video_stopped):
                if video is not None and not video.get("inactive"):
                    video["inactive"] = True            # keep the announced SSRCs: the camera may be started again
                    video.pop("paused", None)
                    video_dirty = True
                sets.append("video_joined=0")
            else:
                # the SSRCs of the camera came with the join payload (kept as `inactive` while the camera was off)
                if not mine:
                    return err(403, "GROUPCALL_FORBIDDEN")
                if video is None:
                    return err(400, "GROUPCALL_NOT_MODIFIED")       # joined without any video parameters
                if not c["can_start_video"] and not adm:
                    return err(403, "GROUPCALL_FORBIDDEN")
                video.pop("inactive", None)
                video_dirty = True
                sets.append("video_joined=1")
            changed_remote = True
        if o.video_paused is not None and _video_active(video) and mine:
            video["paused"] = _bool(o.video_paused)
            video_dirty = True
            changed_remote = True
        if video_dirty:
            sets.append("video=?")
            args.append(json.dumps(video))
        if o.presentation_paused is not None and mine:
            pr = _json(p["presentation"])
            if pr:
                pr["paused"] = _bool(o.presentation_paused)
                sets.append("presentation=?")
                args.append(json.dumps(pr))
                changed_remote = True
        if local:
            _exec("INSERT OR IGNORE INTO group_call_local (call_id, viewer_id, user_id) VALUES (?,?,?)",
                  (c["id"], me["id"], p["user_id"]))
            for k, v in local.items():
                _exec(f"UPDATE group_call_local SET {k}=? WHERE call_id=? AND viewer_id=? AND user_id=?",
                      (v, c["id"], me["id"], p["user_id"]))
        if sets:
            _exec(f"UPDATE group_call_participants SET {', '.join(sets)} WHERE call_id=? AND user_id=?",
                  (*args, c["id"], p["user_id"]))
        if changed_remote:
            _bump(c["id"])
            c = _call(c["id"])
        p = _part(c["id"], p["user_id"])
        if changed_remote:
            await announce_parts(c, [p], client, me["id"])
        return result(me, [parts_update(c, [p], me["id"])], c, [p])

    @add("phone.joinGroupCallPresentation")
    async def join_group_call_presentation(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        p = _part(c["id"], me["id"])
        if p is None or p["left"]:
            return err(400, "GROUPCALL_JOIN_MISSING")
        params = _parse_params(getattr(o.params, "data", None))
        if params is None:
            return err(400, "DATA_JSON_INVALID")
        pres = _video_from_params(params, p["source"], False)
        if pres is None:
            return err(400, "DATA_JSON_INVALID")
        busy = _q("SELECT 1 FROM group_call_participants WHERE call_id=? AND left=0 AND presentation IS NOT NULL "
                  "AND user_id!=?", (c["id"], me["id"])).fetchone()
        if busy is not None:
            return err(403, "GROUPCALL_FORBIDDEN")
        _exec("UPDATE group_call_participants SET presentation=? WHERE call_id=? AND user_id=?",
              (json.dumps(pres), c["id"], me["id"]))
        _bump(c["id"])
        c = _call(c["id"])
        p = _part(c["id"], me["id"])
        ups = [parts_update(c, [p], me["id"])]
        conn_upd = await media_join(c, p, params, True)
        if conn_upd is not None:
            ups.append(conn_upd)
        await announce_parts(c, [p], client, me["id"])
        return result(me, ups, c, [p])

    @add("phone.leaveGroupCallPresentation")
    async def leave_group_call_presentation(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        p = _part(c["id"], me["id"])
        if p is None or p["left"] or not p["presentation"]:
            return result(me, [], c)
        _exec("UPDATE group_call_participants SET presentation=NULL WHERE call_id=? AND user_id=?", (c["id"], me["id"]))
        if _MEDIA is not None:
            try:
                await _MEDIA.leave(c, {**p, "_presentation": True})
            except Exception:
                logger.exception("media backend leave")
        _bump(c["id"])
        c = _call(c["id"])
        p = _part(c["id"], me["id"])
        await announce_parts(c, [p], client, me["id"])
        return result(me, [parts_update(c, [p], me["id"])], c, [p])

    @add("phone.inviteToGroupCall")
    async def invite_to_group_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        users = []
        for iu in o.users or []:
            u = helpers.resolve_input_user(iu, me)
            if u is not None and u["id"] != me["id"] and not u.get("bot") and not u.get("deleted"):
                users.append(u)
        if not users:
            return err(400, "USER_ID_INVALID")
        if c["conference"] or not c["chat_id"]:
            return err(400, "GROUPCALL_INVALID")      # conferences are joined by invitation messages, see below
        chat = db.get_chat(c["chat_id"])
        ok = [u for u in users if _is_member(chat, u["id"]) and not db.is_blocked(u["id"], me["id"])]
        if not ok:
            return err(400, "USER_NOT_PARTICIPANT")
        mine = await post_service(chat, me["id"], "group_call_invite",
                                  {"call_id": c["id"], "access_hash": c["access_hash"], "users": [u["id"] for u in ok]},
                                  client)
        return result(me, [mine] if mine is not None else [], c)

    # ====================== call chat (messages inside a call) ======================

    def sender_peer(me: dict, c: dict, send_as) -> tuple[str, int] | None:
        if send_as is None or getattr(send_as, "_", "") == "inputPeerEmpty":
            r = _q("SELECT peer_type, peer_id FROM group_call_settings WHERE user_id=? AND scope='send_as' AND ref=?",
                   (me["id"], c["id"])).fetchone()
            if r and can_join_as(me, r["peer_type"], r["peer_id"]):
                return r["peer_type"], r["peer_id"]
            p = _part(c["id"], me["id"])
            return (p["peer_type"], p["peer_id"]) if p else ("user", me["id"])
        ref = resolve_peer_ref(me, send_as)
        return ref if ref and can_join_as(me, *ref) else None

    def message_tl(m: dict) -> TL:
        d = {"_": "groupCallMessage", "id": m["id"], "from_id": TL.from_dict(_peer_dict(m["peer_type"], m["peer_id"])),
             "date": m["date"], "message": TL.from_dict({"_": "textWithEntities", "text": m["text"],
                                                          "entities": [TL.from_dict(x) for x in _json(m["entities"], [])]})}
        if m["from_admin"]:
            d["from_admin"] = True
        if m.get("paid_stars"):
            d["paid_message_stars"] = m["paid_stars"]
        return TL.from_dict(d)

    def stars_recipient(c: dict) -> int:
        """Stars account that receives paid call messages: the channel (-id) or the chat owner."""
        ch = db.get_chat(c["chat_id"]) if c.get("chat_id") else None
        if ch is not None and ch["kind"] == "broadcast":
            return -ch["id"]
        return (ch or {}).get("creator_id") or c["creator_id"]

    @add("phone.sendGroupCallMessage")
    async def send_group_call_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if c["state"] != "active" or c["conference"]:
            return err(400, "GROUPCALL_INVALID")
        if not c["messages_enabled"]:
            return err(403, "GROUPCALL_FORBIDDEN")
        paid = int(g(o, "allow_paid_stars", 0) or 0)
        if paid and not 1 <= paid <= MAX_PAID_STARS:
            return err(400, "STARS_INVALID")
        text = (getattr(o.message, "text", "") or "").strip()
        if not text or len(text) > MAX_MESSAGE:
            return err(400, "MESSAGE_EMPTY" if not text else "MESSAGE_TOO_LONG")
        ref = sender_peer(me, c, o.send_as)
        if ref is None:
            return err(400, "SEND_AS_PEER_INVALID")
        now = time.time()
        recent = [t for t in _MSG_FLOOD.get(me["id"], []) if now - t < 5]
        if len(recent) >= MESSAGE_RATE:
            _MSG_FLOOD[me["id"]] = recent
            return err(420, "FLOOD_WAIT_3")
        recent.append(now)
        _MSG_FLOOD[me["id"]] = recent
        dup = _q("SELECT * FROM group_call_messages WHERE call_id=? AND user_id=? AND random_id=?",
                 (c["id"], me["id"], o.random_id)).fetchone()
        if dup is not None:
            return result(me, [], c)
        if paid:
            import velkryn.methods.payments.payments as pay
            if pay.balance_of(me["id"]) < paid:
                return err(400, "BALANCE_TOO_LOW")
            dest = stars_recipient(c)
            cid = secrets.token_hex(12)
            pay._add(me["id"], -paid, "group_call_message", dest if dest > 0 else 0, "Live chat message",
                     meta=json.dumps({"call_id": c["id"]}), tx_id=cid)
            pay._add(dest, paid, "group_call_message_in", me["id"], "Live chat message",
                     meta=json.dumps({"call_id": c["id"]}), tx_id=cid + "i")
        mid = _q("SELECT next_msg_id FROM group_calls WHERE id=?", (c["id"],)).fetchone()[0]
        _exec("UPDATE group_calls SET next_msg_id=next_msg_id+1 WHERE id=?", (c["id"],))
        ents = [x._get_recursive_dict() if isinstance(x, TL) else x for x in (getattr(o.message, "entities", None) or [])]
        _exec("INSERT INTO group_call_messages (call_id, id, user_id, peer_type, peer_id, random_id, text, entities, "
              "from_admin, date, paid_stars) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (c["id"], mid, me["id"], ref[0], ref[1], o.random_id, text, json.dumps(ents),
               1 if is_admin(c, me["id"]) else 0, _now(), paid))
        m = dict(_q("SELECT * FROM group_call_messages WHERE call_id=? AND id=?", (c["id"], mid)).fetchone())
        touch(c, me["id"])

        def build(viewer):
            return ([TL.from_dict({"_": "updateGroupCallMessage", "call": input_call_tl(c), "message": message_tl(m)})],
                    {me["id"]}, [])
        await fanout({p["user_id"] for p in _parts(c["id"])} | {me["id"]}, build, client, me["id"])
        return result(me, [], c)

    @add("phone.sendGroupCallEncryptedMessage")
    async def send_group_call_encrypted_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        data = bytes(o.encrypted_message or b"")
        if not c["conference"] or c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        if not data or len(data) > MAX_ENCRYPTED:
            return err(400, "DATA_INVALID")
        p = _part(c["id"], me["id"])
        if p is None or p["left"]:
            return err(400, "GROUPCALL_JOIN_MISSING")
        touch(c, me["id"])

        def build(viewer):
            return ([TL.from_dict({"_": "updateGroupCallEncryptedMessage", "call": input_call_tl(c),
                                   "from_id": TL.from_dict({"_": "peerUser", "user_id": me["id"]}),
                                   "encrypted_message": data})], {me["id"]}, [])
        await fanout({x["user_id"] for x in _parts(c["id"])} - {me["id"]}, build)
        return _ok()

    async def delete_messages(c: dict, ids: list[int], me: dict, client):
        if not ids:
            return result(me, [], c)
        for i in ids:
            _exec("DELETE FROM group_call_messages WHERE call_id=? AND id=?", (c["id"], i))

        def build(viewer):
            return ([TL.from_dict({"_": "updateDeleteGroupCallMessages", "call": input_call_tl(c), "messages": ids})], set(), [])
        await fanout({p["user_id"] for p in _parts(c["id"])} | {me["id"]}, build, client, me["id"])
        return result(me, [TL.from_dict({"_": "updateDeleteGroupCallMessages", "call": input_call_tl(c), "messages": ids})], c)

    @add("phone.deleteGroupCallMessages")
    async def delete_group_call_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        adm = is_admin(c, me["id"])
        ids = []
        for i in list(o.messages or [])[:100]:
            r = _q("SELECT user_id FROM group_call_messages WHERE call_id=? AND id=?", (c["id"], i)).fetchone()
            if r is not None and (adm or r["user_id"] == me["id"]):
                ids.append(i)
        return await delete_messages(c, ids, me, client)

    @add("phone.deleteGroupCallParticipantMessages")
    async def delete_group_call_participant_messages(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        ref = resolve_peer_ref(me, o.participant)
        if ref is None:
            return err(400, "PARTICIPANT_ID_INVALID")
        if not is_admin(c, me["id"]) and not (ref[0] == "user" and ref[1] == me["id"]):
            return err(403, "CHAT_ADMIN_REQUIRED")
        ids = [r[0] for r in _q("SELECT id FROM group_call_messages WHERE call_id=? AND peer_type=? AND peer_id=?",
                                (c["id"], ref[0], ref[1])).fetchall()]
        return await delete_messages(c, ids, me, client)

    @add("phone.getGroupCallStars")
    async def get_group_call_stars(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        rows = _q("SELECT user_id, peer_type, peer_id, SUM(paid_stars) AS s FROM group_call_messages "
                  "WHERE call_id=? AND paid_stars>0 GROUP BY peer_type, peer_id ORDER BY s DESC", (c["id"],)).fetchall()
        total = sum(r["s"] for r in rows)
        donors, uids = [], {me["id"]}
        for i, r in enumerate(rows[:100]):
            d = {"_": "groupCallDonor", "stars": r["s"], "peer_id": TL.from_dict(_peer_dict(r["peer_type"], r["peer_id"]))}
            if i < 3:
                d["top"] = True
            if r["user_id"] == me["id"]:
                d["my"] = True
            donors.append(TL.from_dict(d))
            if r["peer_type"] == "user":
                uids.add(r["peer_id"])
        return TL.from_dict({"_": "phone.groupCallStars", "total_stars": total, "top_donors": donors,
                             "chats": chats_for(c, me["id"], []), "users": helpers.users_tl_for_ids(uids, me)})

    # ====================== live streams ======================

    @add("phone.getGroupCallStreamChannels")
    async def get_group_call_stream_channels(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = resolve_call(me, request.obj.call)
        if e:
            return e
        if not c["rtmp_stream"]:
            return err(400, "GROUPCALL_INVALID")
        st = rtmp_mod.get_stream(c["id"])
        chans = [TL.from_dict({"_": "groupCallStreamChannel", "channel": ch, "scale": 0, "last_timestamp_ms": ts})
                 for ch, ts in (st.channels() if st is not None else [])]
        return TL.from_dict({"_": "phone.groupCallStreamChannels", "channels": chans})

    @add("phone.getGroupCallStreamRtmpUrl")
    async def get_group_call_stream_rtmp_url(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        if g(o, "live_story", False):
            tgt, terr = STORY_HOOKS["target"](me, o.peer)
            if terr is not None:
                return terr
            scope, ref = "rtmp_key_story", tgt
        else:
            target = helpers.resolve_input_peer(o.peer, me)
            if target is None or target[0] != "chat" or target[1]["kind"] == "chat":
                return err(400, "PEER_ID_INVALID")
            chat = target[1]
            if chat["creator_id"] != me["id"]:
                return err(403, "CHAT_ADMIN_REQUIRED")
            scope, ref = "rtmp_key", chat["id"]
        r = _q("SELECT value FROM group_call_settings WHERE user_id=? AND scope=? AND ref=?",
               (me["id"], scope, ref)).fetchone()
        if r is None or _bool(o.revoke):
            key = secrets.token_urlsafe(24)
            _exec("INSERT OR REPLACE INTO group_call_settings (user_id, scope, ref, value) VALUES (?, ?, ?, ?)",
                  (me["id"], scope, ref, key))
            if r is not None:
                rtmp_mod.drop_key(r["value"])                       # the old key stops working at once
        else:
            key = r["value"]
        return TL.from_dict({"_": "phone.groupCallStreamRtmpUrl", "url": f"rtmp://{_PUBLIC_IP}:{_rtmp_port()}/s/", "key": key})

    # ====================== conferences ======================

    def add_block(call_id: int, sub: int, block: bytes) -> int:
        h = _q("SELECT COALESCE(MAX(height), -1) + 1 FROM group_call_blocks WHERE call_id=? AND sub_chain_id=?",
               (call_id, sub)).fetchone()[0]
        _exec("INSERT INTO group_call_blocks (call_id, sub_chain_id, height, block) VALUES (?,?,?,?)",
              (call_id, sub, h, block))
        return h

    def chain_update(c: dict, sub: int, blocks: list[bytes], next_offset: int) -> TL:
        return TL.from_dict({"_": "updateGroupCallChainBlocks", "call": input_call_tl(c), "sub_chain_id": sub,
                             "blocks": [bytes(b) for b in blocks], "next_offset": next_offset})

    async def push_blocks(c: dict, sub: int, exclude_uid: int | None = None, client=None, only_last: int = 1):
        """The newest block(s) of a sub-chain to every joined participant (except the one who produced it)."""
        rows = _q("SELECT height, block FROM group_call_blocks WHERE call_id=? AND sub_chain_id=? ORDER BY height DESC LIMIT ?",
                  (c["id"], sub, only_last)).fetchall()[::-1]
        if not rows:
            return
        blocks = [bytes(r["block"]) for r in rows]
        nxt = rows[-1]["height"] + 1

        def build(viewer):
            return [chain_update(c, sub, blocks, nxt)], set(), []
        await fanout({p["user_id"] for p in _parts(c["id"])} - ({exclude_uid} if exclude_uid else set()), build)

    def valid_block(b) -> bytes | None:
        b = bytes(b or b"")
        return b if 0 < len(b) <= MAX_BLOCK else None

    @add("phone.createConferenceCall")
    async def create_conference_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        old = _q("SELECT * FROM group_calls WHERE creator_id=? AND random_id=?", (me["id"], o.random_id)).fetchone()
        if old is not None:
            c = dict(old)
            return result(me, [call_update(c, me["id"])], c, _parts(c["id"]))
        join = bool(g(o, "join", False))
        params, block = {}, None
        if join:
            block = valid_block(o.block)
            if not g(o, "public_key", None) or block is None:
                return err(400, "BLOCK_INVALID")
            params = _parse_params(getattr(o.params, "data", None))
            if params is None:
                return err(400, "DATA_JSON_INVALID")
        now = _now()
        cur = _exec("INSERT INTO group_calls (access_hash, chat_id, creator_id, random_id, state, date, start_date, "
                    "conference, invite_hash, messages_enabled) VALUES (?, NULL, ?, ?, 'active', ?, ?, 1, ?, 0)",
                    (_rand63(), me["id"], o.random_id, now, now, _slug()))
        c = _call(cur.lastrowid)
        ups = [call_update(c, me["id"])]
        parts = []
        if join:
            source = _to_i32(int(params.get("ssrc") or 0)) or _to_i32(secrets.randbits(32))
            video = _video_from_params(params, source, bool(g(o, "video_stopped", False)))
            _exec("INSERT INTO group_call_participants (call_id, user_id, peer_type, peer_id, source, date, active_date, "
                  "last_seen, muted, can_self_unmute, video, video_joined) VALUES (?,?,?,?,?,?,?,?,?,1,?,?)",
                  (c["id"], me["id"], "user", me["id"], source, now, now, now, 1 if g(o, "muted", False) else 0,
                   json.dumps(video) if video else None, 1 if _video_active(video) else 0))
            add_block(c["id"], 0, block)
            _bump(c["id"])
            c = _call(c["id"])
            parts = [_part(c["id"], me["id"])]
            ups = [parts_update(c, parts, me["id"]), call_update(c, me["id"])]
            conn_upd = await media_join(c, parts[0], params, False)
            if conn_upd is not None:
                ups.append(conn_upd)
        return result(me, ups, c, parts)

    @add("phone.inviteConferenceCallParticipant")
    async def invite_conference_call_participant(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not c["conference"] or c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        p = _part(c["id"], me["id"])
        if p is None or p["left"]:
            return err(400, "GROUPCALL_JOIN_MISSING")
        u = helpers.resolve_input_user(o.user_id, me)
        if u is None or u["id"] == me["id"] or u.get("bot") or u.get("deleted"):
            return err(400, "USER_ID_INVALID")
        if db.is_blocked(u["id"], me["id"]):
            return err(400, "USER_IS_BLOCKED")
        try:
            allowed = db.check_privacy(u["id"], "PhoneCall", me["id"])
        except Exception:
            allowed = True
        if not allowed:
            return err(403, "USER_PRIVACY_RESTRICTED")
        up = _part(c["id"], u["id"])
        if up is not None and not up["left"]:
            return err(400, "USER_ALREADY_PARTICIPANT")
        now = _now()
        video = 1 if g(o, "video", False) else 0
        data = {"call_id": c["id"], "active": True, "video": bool(video)}
        conn = db.get_conn()
        mcur = conn.execute("INSERT INTO messages (from_user_id, to_user_id, to_chat_id, text, action_type, action_data, date) "
                            "VALUES (?,?,?,?,?,?,?)", (me["id"], u["id"], None, "", "conference_call", json.dumps(data), now))
        conn.commit()
        prev = _q("SELECT * FROM group_call_invites WHERE call_id=? AND user_id=?", (c["id"], u["id"])).fetchone()
        if prev is not None and prev["msg_id"] and prev["state"] != "declined":
            await update_invite_message(c, dict(prev), joined=prev["state"] == "joined")   # the older invitation is over
        _exec("INSERT OR REPLACE INTO group_call_invites (call_id, user_id, inviter_id, msg_id, state, video, date) "
              "VALUES (?,?,?,?, 'pending', ?, ?)", (c["id"], u["id"], me["id"], mcur.lastrowid, video, now))
        row = db.get_message(mcur.lastrowid)
        mine = None
        for uid in (me["id"], u["id"]):
            viewer = db.get_user(uid)
            upd = TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, uid),
                                "pts": 0, "pts_count": 1})
            helpers.assign_common_pts([upd], uid)
            env = envelope(viewer, [upd], {me["id"], u["id"]})
            if uid == me["id"]:
                mine = upd
                await push_env(uid, env, client)
            else:
                await push_env(uid, env)
        return result(me, [mine], c)

    @add("phone.declineConferenceCallInvite")
    async def decline_conference_call_invite(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        r = _q("SELECT * FROM group_call_invites WHERE msg_id=? AND user_id=?", (request.obj.msg_id, me["id"])).fetchone()
        if r is None:
            return err(400, "MSG_ID_INVALID")
        inv = dict(r)
        if inv["state"] != "pending":
            return err(400, "GROUPCALL_NOT_MODIFIED")
        c = _call(inv["call_id"])
        _exec("UPDATE group_call_invites SET state='declined' WHERE call_id=? AND user_id=?", (inv["call_id"], me["id"]))
        await update_invite_message(c, inv, joined=False, declined=True)
        row = db.get_message(inv["msg_id"])
        upd = TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                            "pts": 0, "pts_count": 1})
        helpers.assign_common_pts([upd], me["id"])
        return envelope(me, [upd], {inv["inviter_id"]})

    @add("phone.deleteConferenceCallParticipants")
    async def delete_conference_call_participants(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not c["conference"] or c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        block = valid_block(o.block)
        if block is None:
            return err(400, "BLOCK_INVALID")
        mine = _part(c["id"], me["id"])
        if mine is None or mine["left"]:
            return err(400, "GROUPCALL_JOIN_MISSING")
        ids = [int(i) for i in (o.ids or [])][:MAX_CONFERENCE_PARTICIPANTS]
        kick, only_left = bool(g(o, "kick", False)), bool(g(o, "only_left", False))
        if kick and c["creator_id"] != me["id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        targets = []
        for uid in ids:
            p = _part(c["id"], uid)
            if p is None:
                continue
            if only_left and not p["left"]:
                continue
            if not only_left and not kick and uid != me["id"]:
                continue                                  # without `kick` only oneself may be removed
            targets.append(p)
        if not targets:
            return err(400, "PARTICIPANT_ID_INVALID")
        for p in targets:
            _exec("UPDATE group_call_participants SET left=1 WHERE call_id=? AND user_id=?", (c["id"], p["user_id"]))
            if _MEDIA is not None:
                try:
                    await _MEDIA.leave(c, p)
                except Exception:
                    logger.exception("media backend leave")
        add_block(c["id"], 0, block)
        ver = _bump(c["id"])
        c = _call(c["id"])
        gone = [_part(c["id"], p["user_id"]) for p in targets]
        await announce_parts(c, gone, client, me["id"], left=True, version=ver)
        await push_blocks(c, 0, exclude_uid=me["id"])
        if _count(c["id"]) == 0:
            await end_call(c, by=None)
        c = _call(c["id"])
        return result(me, [parts_update(c, gone, me["id"], left=True)], c, gone)

    @add("phone.sendConferenceCallBroadcast")
    async def send_conference_call_broadcast(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not c["conference"] or c["state"] != "active":
            return err(400, "GROUPCALL_INVALID")
        block = valid_block(o.block)
        if block is None:
            return err(400, "BLOCK_INVALID")
        p = _part(c["id"], me["id"])
        if p is None or p["left"]:
            return err(400, "GROUPCALL_JOIN_MISSING")
        touch(c, me["id"])
        add_block(c["id"], 1, block)
        await push_blocks(c, 1, exclude_uid=me["id"])
        return result(me, [], c)

    @add("phone.getGroupCallChainBlocks")
    async def get_group_call_chain_blocks(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = resolve_call(me, o.call)
        if e:
            return e
        if not c["conference"]:
            return err(400, "GROUPCALL_INVALID")
        if o.sub_chain_id not in (0, 1):
            return err(400, "GROUPCALL_INVALID")
        offset = max(0, int(o.offset or 0))
        limit = max(1, min(int(o.limit or 100), 100))
        rows = _q("SELECT height, block FROM group_call_blocks WHERE call_id=? AND sub_chain_id=? AND height>=? "
                  "ORDER BY height LIMIT ?", (c["id"], o.sub_chain_id, offset, limit)).fetchall()
        nxt = rows[-1]["height"] + 1 if rows else offset
        return result(me, [chain_update(c, o.sub_chain_id, [bytes(r["block"]) for r in rows], nxt)], c)
