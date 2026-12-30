"""1:1 voice and video calls: the private-call phone.* methods (no group / conference calls).

  handshake   phone.requestCall, phone.receivedCall, phone.acceptCall, phone.confirmCall, phone.discardCall
  signalling  phone.sendSignalingData
  misc        phone.getCallConfig, phone.setCallRating, phone.saveCallDebug, phone.saveCallLog

How a call goes (flow from https://core.telegram.org/api/end-to-end/voice-calls; the DH key is agreed between the
two clients - the server only relays g_a_hash / g_b / g_a and never sees the key):

  caller  requestCall(g_a_hash)            -> phoneCallWaiting          callee <- updatePhoneCall(phoneCallRequested)  (all devices)
  callee  receivedCall                     -> true                      caller <- updatePhoneCall(phoneCallWaiting+receive_date)  ("ringing")
  callee  acceptCall(g_b)                  -> phoneCallWaiting          caller <- updatePhoneCall(phoneCallAccepted(g_b))
                                                                        callee's OTHER devices <- updatePhoneCall(phoneCallDiscarded)
  caller  confirmCall(g_a, fingerprint)    -> phoneCall(connections)    callee <- updatePhoneCall(phoneCall(g_a, connections))
  either  discardCall(reason, duration)    -> updates                   other  <- updatePhoneCall(phoneCallDiscarded)

From acceptCall on, only the device that accepted (callee) / that placed the call (caller) may drive the call:
discardCall, confirmCall and sendSignalingData from another device of the same account get CALL_PEER_INVALID.

Video calls are the same handshake with the ``video`` flag (carried through every phoneCall* constructor and the
service message); the media itself is handled by the clients' library, the server only relays packets.  Video needs a
WebRTC-based library (tgcalls >= 2.7.7); the audio-only libtgvoip ("2.4.4") cannot show video, so ``negotiate`` never
picks it for a video call when both sides have something better, and the answer always carries ONE library version
(clients take the first entry of ``protocol.library_versions``).

``phoneCall.connections`` offers two ways to carry the media:
  * ``phoneConnection``        - the UDP reflector below (libtgvoip framing, peer_tag), and
  * ``phoneConnectionWebrtc``  - a standard STUN/TURN server (``velkryn/methods/phone/turn.py``, port ``VELKRYN_CALLS_TURN_PORT``,
    default 3478/udp) with per-call, per-participant credentials; this is what WebRTC-based libraries use, and it is
    what makes peer-to-peer work through NAT (STUN) and gives video a relay when it does not (TURN).
  It was verified against libwebrtc itself (headless Chromium, relay-only ICE, live video) -
  see ``tools/tests/test_turn_webrtc_chromium.py``.

Media (libtgvoip / tgcalls) goes either peer-to-peer or through a reflector.  ``CallRelay`` is a small UDP reflector;
the connection put into ``phoneCall.connections`` points to it (``VELKRYN_PUBLIC_IP`` : ``VELKRYN_CALLS_UDP_PORT``,
default 4440):

  * every packet starts with the 16-byte ``peer_tag``.  The first 12 bytes identify the call (tgcalls replaces the
    last 4 bytes with a per-client random tag, libtgvoip sends the tag unchanged), so packets are routed by
    ``tag[:12]``: the relay remembers the sender's address per call and forwards every packet to the others;
  * reflector ping = tag + 0xFFFFFFFF x3 + 0xFFFFFFFE + int64 id.  The answer is
    tag + 0xFFFFFFFF x3 + udpReflector.selfInfo (0xC01572C7: date:int, query_id:long (echo), my_ip:int128, my_port:int);
  * unknown tags are dropped, so only calls this server created can use the relay; packets are size-limited and
    each call has a packet-rate budget.
The reflector part was written from the published client sources/constants, it has NOT been run against a real
Telegram client - see CHANGES_RU.md.

Every finished call leaves a ``messageActionPhoneCall`` service message in the private chat (missed / declined /
cancelled / duration), exactly like in the official apps.

Call states: requested (callee not yet notified) -> ringing (receivedCall) -> accepted -> active (confirmCall)
-> discarded.  Ringing / unconfirmed calls are dropped by a server timer (``RING_TIMEOUT`` / ``CONFIRM_TIMEOUT``);
a sweeper (also run at start-up) finishes calls that outlived their timers, e.g. across a server restart.
A client that reconnects while its call is ringing gets the pending updatePhoneCall through updates.getDifference.

Group / conference calls: see groupcalls.py.  Not done: TCP / TLS transports of the reflector and of TURN.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import struct
import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.phone.turn as turn_mod
from velkryn.tl import TL

_H = None
_PILT = None
_PUBLIC_IP = "127.0.0.1"

RING_TIMEOUT = 60         # seconds a call may stay requested/ringing before it is dropped as "missed"
CONFIRM_TIMEOUT = 45      # seconds between acceptCall and confirmCall
MAX_CALL_AGE = 6 * 3600   # an "active" call older than that is treated as dead (client crashed)
SWEEP_INTERVAL = 15       # seconds between sweeps of expired calls
UDP_PORT = int(os.getenv("VELKRYN_CALLS_UDP_PORT", "4440"))
SIGNALING_MAX = 64 * 1024
MAX_LIBRARY_VERSIONS = 32
CALL_FLOOD_LIMIT = 8      # requestCall per user ...
CALL_FLOOD_WINDOW = 60    # ... per this many seconds -> FLOOD_WAIT_x
# Library versions the server prefers when both sides offer them (the reflector below implements the libtgvoip
# framing).  Used only if the two sides share at least one of them; comma separated, empty = no preference.
PREFER_VERSIONS = [v.strip() for v in os.getenv("VELKRYN_CALLS_PREFER_VERSIONS", "2.4.4,2.7.7").split(",")
                   if v.strip()]
# Same for VIDEO calls, among the video-capable versions only; empty (default) = the newest common one.
PREFER_VIDEO_VERSIONS = [v.strip() for v in os.getenv("VELKRYN_CALLS_PREFER_VIDEO_VERSIONS", "").split(",")
                         if v.strip()]
VIDEO_MIN_VERSION = (2, 7, 7)   # first WebRTC-based tgcalls; libtgvoip 2.4.x is audio only
TURN_PORT = int(os.getenv("VELKRYN_CALLS_TURN_PORT", "3478"))   # 0 = no STUN/TURN
SIGNAL_RATE = 200         # updatePhoneCallSignalingData per second per call ...
SIGNAL_BURST = 400        # ... (tgcalls sends bursts of small messages while negotiating video)

REASONS = {
    "missed": "phoneCallDiscardReasonMissed",
    "disconnect": "phoneCallDiscardReasonDisconnect",
    "hangup": "phoneCallDiscardReasonHangup",
    "busy": "phoneCallDiscardReasonBusy",
}
_REASON_BY_TL = {v: k for k, v in REASONS.items()}

_P = None  # DH prime, resolved lazily
_FLOOD: dict[int, list] = {}   # user id -> recent requestCall timestamps
_SIGNAL: dict[int, list] = {}  # call id -> [tokens, last refill] for sendSignalingData
_TURN = None                   # turn_mod.TurnServer once started
_TURN_AUTH = None
_TURN_PORT_ADV = TURN_PORT     # port put into phoneConnectionWebrtc (the real one if bound to an ephemeral port)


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


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

MAX_CALL_DEBUG = 256 * 1024
MAX_CALL_LOG = 8 * 1024 * 1024


def _ensure_call_logs() -> None:
    conn = db.get_conn()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS call_debug (id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, debug TEXT NOT NULL, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS call_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, call_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '', data BLOB NOT NULL, date INTEGER NOT NULL);
        """
    )


def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS phone_calls (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            access_hash     INTEGER NOT NULL,
            admin_id        INTEGER NOT NULL,
            participant_id  INTEGER NOT NULL,
            random_id       INTEGER NOT NULL,
            g_a_hash        BLOB NOT NULL,
            g_a             BLOB,
            g_b             BLOB,
            key_fingerprint INTEGER,
            protocol_a      TEXT NOT NULL,
            protocol_b      TEXT,
            protocol        TEXT,
            peer_tag        BLOB NOT NULL,
            p2p_allowed     INTEGER NOT NULL DEFAULT 1,
            state           TEXT NOT NULL DEFAULT 'requested',
            date            INTEGER NOT NULL,
            receive_date    INTEGER,
            start_date      INTEGER,
            end_date        INTEGER,
            reason          TEXT,
            duration        INTEGER,
            discarded_by    INTEGER,
            rating          INTEGER,
            rating_comment  TEXT,
            video           INTEGER NOT NULL DEFAULT 0,
            admin_key       TEXT,
            part_key        TEXT,
            UNIQUE (admin_id, random_id)
        );
        CREATE INDEX IF NOT EXISTS idx_phone_calls_admin ON phone_calls(admin_id, state);
        CREATE INDEX IF NOT EXISTS idx_phone_calls_part ON phone_calls(participant_id, state);
        CREATE TABLE IF NOT EXISTS calls_meta (key TEXT PRIMARY KEY, value BLOB NOT NULL);
        """
    )
    have = {r[1] for r in conn.execute("PRAGMA table_info(phone_calls)").fetchall()}
    for col, ddl in (("video", "INTEGER NOT NULL DEFAULT 0"), ("admin_key", "TEXT"), ("part_key", "TEXT")):
        if col not in have:                      # databases created before video / device binding existed
            conn.execute(f"ALTER TABLE phone_calls ADD COLUMN {col} {ddl}")
    try:                                         # old call-history entries of video calls: add the missing flag
        conn.execute(
            "UPDATE messages SET action_data = json_set(COALESCE(NULLIF(action_data,''),'{}'), '$.video', json('true')) "
            "WHERE action_type='phone_call' AND COALESCE(json_extract(action_data,'$.video'),0)=0 "
            "AND json_extract(action_data,'$.call_id') IN (SELECT id FROM phone_calls WHERE video=1)")
    except Exception:
        pass                                     # messages table not there yet (tests) / no JSON1
    conn.commit()


def _turn_secret() -> bytes:
    """Server secret the TURN credentials are derived from; kept in the database so that calls survive a restart."""
    env = os.getenv("VELKRYN_CALLS_TURN_SECRET")
    if env:
        return env.encode()
    r = _q("SELECT value FROM calls_meta WHERE key='turn_secret'").fetchone()
    if r is not None:
        return bytes(r[0])
    secret = secrets.token_bytes(32)
    _exec("INSERT OR IGNORE INTO calls_meta (key, value) VALUES ('turn_secret', ?)", (secret,))
    return bytes(_q("SELECT value FROM calls_meta WHERE key='turn_secret'").fetchone()[0])


def _turn_live(call_id: int, user_id: int) -> bool:
    c = _call(call_id)
    return c is not None and c["state"] == "active" and user_id in (c["admin_id"], c["participant_id"])


def _call(call_id):
    r = _q("SELECT * FROM phone_calls WHERE id=?", (call_id,)).fetchone()
    return dict(r) if r else None


def _other(c: dict, uid: int) -> int:
    return c["participant_id"] if uid == c["admin_id"] else c["admin_id"]


def _live_calls(user_id: int) -> list[dict]:
    """Calls of `user_id` that are not finished (and not obviously dead)."""
    now = _now()
    rows = [dict(r) for r in _q(
        "SELECT * FROM phone_calls WHERE (admin_id=? OR participant_id=?) AND state != 'discarded'",
        (user_id, user_id)).fetchall()]
    live = []
    for c in rows:
        limit = MAX_CALL_AGE if c["state"] == "active" else RING_TIMEOUT + CONFIRM_TIMEOUT + 30
        if now - (c["start_date"] or c["date"]) > limit:
            continue
        live.append(c)
    return live


# --------------------------------------------------------------------------
# protocol negotiation
# --------------------------------------------------------------------------

def _protocol_dict(p) -> dict | None:
    if p is None or getattr(p, "_", "") != "phoneCallProtocol":
        return None
    d = {
        "udp_p2p": bool(g(p, "udp_p2p", False)),
        "udp_reflector": bool(g(p, "udp_reflector", False)),
        "min_layer": int(g(p, "min_layer", 0)),
        "max_layer": int(g(p, "max_layer", 0)),
        "library_versions": [str(v)[:32] for v in (g(p, "library_versions", []) or [])][:MAX_LIBRARY_VERSIONS],
    }
    if d["min_layer"] < 0 or d["max_layer"] < d["min_layer"]:
        return None
    return d


def _protocol_tl(d: dict) -> TL:
    return TL.from_dict({"_": "phoneCallProtocol", **d})


def _vkey(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return ()


def video_capable(v: str) -> bool:
    """Can library version `v` carry video?  libtgvoip ("2.4.x") cannot, the WebRTC-based tgcalls (>= 2.7.7) can."""
    k = _vkey(v)
    return bool(k) and k >= VIDEO_MIN_VERSION


def pick_version(common: list[str], video: bool = False) -> str:
    """The single library version both sides will run.

    A video-capable (WebRTC-based) version is picked whenever one is common - for AUDIO calls too.  A call that
    starts as audio-only must still be able to turn the camera on (and show the other side's camera) later, and
    that is only possible if the negotiated library is video-capable from the start: libtgvoip (2.4.x) cannot
    switch to video mid-call, so the camera button stayed dead and the peer's video was never displayed.
    """
    pool = list(common)
    prefer = PREFER_VERSIONS
    capable = [v for v in pool if video_capable(v)]
    if capable:                                  # otherwise: audio-only fallback, the peer cannot do video
        pool, prefer = capable, PREFER_VIDEO_VERSIONS
    for v in prefer:
        if v in pool:
            return v
    return max(pool, key=lambda v: (_vkey(v), v))


def negotiate(a: dict, b: dict, video: bool = False) -> dict | None:
    """What both sides can do: the overlap of the layer ranges and ONE common library version (clients run the
    first entry of ``library_versions``, so offering a list would let each side pick differently).  A video call
    never gets the audio-only libtgvoip when a video-capable version is common.  None if nothing is common."""
    lo, hi = max(a["min_layer"], b["min_layer"]), min(a["max_layer"], b["max_layer"])
    if lo > hi:
        return None
    common = [v for v in a["library_versions"] if v in b["library_versions"]]
    if not common:
        return None
    return {"udp_p2p": a["udp_p2p"] and b["udp_p2p"], "udp_reflector": a["udp_reflector"] or b["udp_reflector"],
            "min_layer": lo, "max_layer": hi, "library_versions": [pick_version(common, video)]}


def _dh_ok(x: bytes) -> bool:
    global _P
    if _P is None:
        from velkryn.utils.gen_primes import CURRENT_DH_PRIME
        _P = CURRENT_DH_PRIME
    if not x or len(x) != 256:
        return False
    v = int.from_bytes(x, "big")
    lo = 1 << (2048 - 64)
    return 1 < v < _P - 1 and lo <= v <= _P - lo


def _privacy_ok(owner_id: int, key: str, viewer_id: int) -> bool:
    try:
        return db.check_privacy(owner_id, key, viewer_id)
    except Exception:
        return True


# --------------------------------------------------------------------------
# TL builders
# --------------------------------------------------------------------------

def _reason_tl(reason: str | None):
    name = REASONS.get(reason or "")
    return TL.from_dict({"_": name}) if name else None


def uses_webrtc(c: dict) -> bool:
    """Does the negotiated library run on WebRTC (and so on STUN/TURN)?  libtgvoip does not."""
    try:
        versions = json.loads(c["protocol"] or c["protocol_b"] or c["protocol_a"])["library_versions"]
    except (TypeError, ValueError, KeyError):
        return False
    return any(video_capable(v) for v in versions)


def connections_tl(c: dict, viewer_id: int | None = None) -> list:
    """How the media can travel: this server's UDP reflector, plus - for WebRTC-based libraries - its STUN/TURN
    server with credentials that are valid for ``viewer_id`` in this call only."""
    out = [TL.from_dict({"_": "phoneConnection", "id": 1, "ip": _PUBLIC_IP, "ipv6": "", "port": UDP_PORT,
                         "peer_tag": bytes(c["peer_tag"])})]
    if _TURN is not None and _TURN_AUTH is not None and viewer_id is not None and uses_webrtc(c):
        user, password = _TURN_AUTH.issue(c["id"], viewer_id)
        out.append(TL.from_dict({"_": "phoneConnectionWebrtc", "turn": True, "stun": True, "id": 2,
                                 "ip": _PUBLIC_IP, "ipv6": "", "port": _TURN_PORT_ADV,
                                 "username": user, "password": password}))
    return out


def call_tl(c: dict, viewer_id: int) -> TL:
    """PhoneCall as ``viewer_id`` must see it."""
    st = c["state"]
    video = {"video": True} if c.get("video") else {}
    if st == "discarded":
        d = {"_": "phoneCallDiscarded", "id": c["id"], **video}
        r = _reason_tl(c["reason"])
        if r is not None:
            d["reason"] = r
        if c["duration"]:
            d["duration"] = c["duration"]
            d["need_rating"] = True
        return TL.from_dict(d)
    base = {"id": c["id"], "access_hash": c["access_hash"], "date": c["date"],
            "admin_id": c["admin_id"], "participant_id": c["participant_id"], **video}
    proto = json.loads(c["protocol"] or c["protocol_b"] or c["protocol_a"])
    if st in ("requested", "ringing"):
        if viewer_id == c["admin_id"]:
            d = {"_": "phoneCallWaiting", **base, "protocol": _protocol_tl(json.loads(c["protocol_a"]))}
            if c["receive_date"]:
                d["receive_date"] = c["receive_date"]
            return TL.from_dict(d)
        return TL.from_dict({"_": "phoneCallRequested", **base, "g_a_hash": bytes(c["g_a_hash"]),
                             "protocol": _protocol_tl(json.loads(c["protocol_a"]))})
    if st == "accepted":
        if viewer_id == c["admin_id"]:
            return TL.from_dict({"_": "phoneCallAccepted", **base, "g_b": bytes(c["g_b"]),
                                 "protocol": _protocol_tl(json.loads(c["protocol_b"]))})
        return TL.from_dict({"_": "phoneCallWaiting", **base, "protocol": _protocol_tl(json.loads(c["protocol_b"]))})
    # active: the caller gets g_b, the callee gets g_a
    half = c["g_b"] if viewer_id == c["admin_id"] else c["g_a"]
    d = {"_": "phoneCall", **base, "g_a_or_b": bytes(half), "key_fingerprint": c["key_fingerprint"],
         "protocol": _protocol_tl(proto), "connections": connections_tl(c, viewer_id),
         "start_date": c["start_date"] or c["date"]}
    if c["p2p_allowed"]:
        d["p2p_allowed"] = True
    return TL.from_dict(d)


def discarded_elsewhere_tl(c: dict) -> TL:
    """What the callee's other devices get once one device has accepted: the call is gone for them."""
    d = {"_": "phoneCallDiscarded", "id": c["id"]}
    if c.get("video"):
        d["video"] = True
    return TL.from_dict(d)


def pending_updates(user_id: int) -> list:
    """updatePhoneCall objects an (re)connecting client must still see: an incoming call that is ringing, and an
    outgoing call whose callee has accepted but that the caller has not confirmed yet.  Goes into
    updates.getDifference other_updates."""
    now = _now()
    out = []
    for r in _q("SELECT * FROM phone_calls WHERE state IN ('requested','ringing','accepted') AND "
                "(participant_id=? OR admin_id=?) ORDER BY id", (user_id, user_id)).fetchall():
        c = dict(r)
        if c["state"] in ("requested", "ringing"):
            if c["participant_id"] == user_id and now - c["date"] <= RING_TIMEOUT:
                out.append(TL.from_dict({"_": "updatePhoneCall", "phone_call": call_tl(c, user_id)}))
        elif c["admin_id"] == user_id and now - c["date"] <= RING_TIMEOUT + CONFIRM_TIMEOUT:
            out.append(TL.from_dict({"_": "updatePhoneCall", "phone_call": call_tl(c, user_id)}))
    return out


def action_tl(action_type: str, data: dict):
    """messageActionPhoneCall for db.messages service rows (hooked into build_message_action)."""
    if action_type != "phone_call":
        return None
    d = {"_": "messageActionPhoneCall", "call_id": data.get("call_id", 0)}
    # "Recent calls" redials with the kind recorded here, so the flag must be right: the stored call is the source
    # of truth (service messages written before the flag was stored carry no "video" key).
    video = bool(data.get("video"))
    if not video and data.get("call_id"):
        try:
            r = _q("SELECT video FROM phone_calls WHERE id=?", (data["call_id"],)).fetchone()
            video = bool(r and r[0])
        except Exception:
            pass
    if video:
        d["video"] = True
    r = _reason_tl(data.get("reason"))
    if r is not None:
        d["reason"] = r
    if data.get("duration"):
        d["duration"] = data["duration"]
    return TL.from_dict(d)


# --------------------------------------------------------------------------
# UDP reflector
# --------------------------------------------------------------------------

_TAGS: dict[bytes, int] = {}      # peer_tag[:TAG_KEY_LEN] -> call id, for every unfinished call

TAG_LEN = 16
TAG_KEY_LEN = 12                  # tgcalls replaces the last 4 tag bytes with a per-client random value
MAX_PACKET = 2048
MAX_ADDRS_PER_CALL = 4
PACKET_RATE = 1500                # packets per second per call (video included)
PACKET_BURST = 3000
TLID_SELF_INFO = 0xC01572C7       # udpReflector.selfInfo date:int query_id:long my_ip:int128 my_port:int
_SPECIAL = b"\xff" * 12            # after the tag: 0xFFFFFFFF x3 marks a packet addressed to the reflector itself
_PING_MARK = b"\xfe\xff\xff\xff"   # 0xFFFFFFFE: ping (followed by an int64 id)


def _tag_key(tag: bytes) -> bytes:
    return bytes(tag[:TAG_KEY_LEN])


def _ip16(host: str) -> bytes:
    import ipaddress
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return b"\x00" * 16
    if ip.version == 4:
        return b"\x00" * 10 + b"\xff\xff" + ip.packed
    return ip.packed


def self_info_packet(tag: bytes, query: bytes, addr, now: int | None = None) -> bytes:
    """Reflector answer to a ping: the sender's address as the reflector sees it."""
    return (bytes(tag[:TAG_LEN]) + _SPECIAL + struct.pack("<I", TLID_SELF_INFO)
            + struct.pack("<i", now if now is not None else _now()) + bytes(query[:8]).ljust(8, b"\x00")
            + _ip16(addr[0]) + struct.pack("<i", addr[1]))


class CallRelay(asyncio.DatagramProtocol):
    """Tiny reflector: packets are routed by the 16-byte peer tag they start with."""

    IDLE = 90

    def __init__(self):
        self.transport = None
        self.peers: dict[bytes, dict] = {}     # tag key -> {addr: last_seen}
        self.budget: dict[bytes, list] = {}    # tag key -> [tokens, last refill]

    def connection_made(self, transport):
        self.transport = transport

    def _allow(self, key: bytes, now: float) -> bool:
        b = self.budget.setdefault(key, [PACKET_BURST, now])
        b[0] = min(PACKET_BURST, b[0] + (now - b[1]) * PACKET_RATE)
        b[1] = now
        if b[0] < 1:
            return False
        b[0] -= 1
        return True

    def datagram_received(self, data: bytes, addr):
        if len(data) < TAG_LEN or len(data) > MAX_PACKET:
            return
        key = _tag_key(data[:TAG_LEN])
        if key not in _TAGS:
            return
        now = time.monotonic()
        if not self._allow(key, now):
            return
        group = self.peers.setdefault(key, {})
        group[addr] = now
        for a in [a for a, t in group.items() if now - t > self.IDLE]:
            del group[a]
        while len(group) > MAX_ADDRS_PER_CALL:       # an address that keeps changing must not grow the group
            del group[min(group, key=group.get)]
        if data[TAG_LEN:TAG_LEN + 12] == _SPECIAL:   # addressed to the reflector, never forwarded
            if data[TAG_LEN + 12:TAG_LEN + 16] == _PING_MARK and len(data) >= TAG_LEN + 24:
                self.transport.sendto(self_info_packet(data[:TAG_LEN], data[TAG_LEN + 16:TAG_LEN + 24], addr), addr)
            return
        for other in list(group):
            if other != addr:
                self.transport.sendto(data, other)

    def forget(self, tag: bytes):
        key = _tag_key(tag)
        self.peers.pop(key, None)
        self.budget.pop(key, None)


_RELAY: CallRelay | None = None


async def start_relay(port: int | None = None, host: str = "0.0.0.0") -> CallRelay | None:
    global _RELAY
    try:
        loop = asyncio.get_running_loop()
        _, proto = await loop.create_datagram_endpoint(CallRelay, local_addr=(host, UDP_PORT if port is None else port))
        _RELAY = proto
        logger.success("Call relay (UDP) on {host}:{port}", host=host, port=UDP_PORT if port is None else port)
        return proto
    except Exception:
        logger.exception("call relay failed to start - calls will only work peer-to-peer")
        return None


async def start_turn(port: int | None = None, host: str = "0.0.0.0"):
    """Start the STUN/TURN server (velkryn/methods/phone/turn.py).  port=None: VELKRYN_CALLS_TURN_PORT (0 there = disabled);
    an explicit port (0 = any free one) is used as is."""
    global _TURN, _TURN_AUTH, _TURN_PORT_ADV
    p = TURN_PORT if port is None else port
    if port is None and not p:
        return None
    try:
        auth = turn_mod.Auth(_turn_secret(), _turn_live)
        srv = turn_mod.TurnServer(_PUBLIC_IP, auth)
        await asyncio.get_running_loop().create_datagram_endpoint(lambda: srv, local_addr=(host, p))
        _TURN, _TURN_AUTH = srv, auth
        _TURN_PORT_ADV = srv.transport.get_extra_info("sockname")[1]
        # the same server over TCP (turn:...?transport=tcp) and, if a certificate is configured, TLS (turns:)
        try:
            tp = await srv.start_tcp(host, _TURN_PORT_ADV, label="tcp")
            logger.success("Call STUN/TURN (TCP) on {host}:{port}", host=host, port=tp)
            cert, key = os.getenv("VELKRYN_CALLS_TURN_TLS_CERT"), os.getenv("VELKRYN_CALLS_TURN_TLS_KEY")
            tls_port = int(os.getenv("VELKRYN_CALLS_TURN_TLS_PORT", "0") or 0)
            if cert and key and tls_port:
                import ssl
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(cert, key)
                await srv.start_tcp(host, tls_port, ssl_ctx=ctx, label="tls")
                logger.success("Call STUN/TURN (TLS) on {host}:{port}", host=host, port=tls_port)
        except Exception:
            logger.exception("TURN over TCP/TLS failed to start - UDP still works")
        logger.success("Call STUN/TURN (UDP) on {host}:{port}, relay ports {lo}-{hi}", host=host, port=_TURN_PORT_ADV,
                       lo=srv.ports[0], hi=srv.ports[1])
        return srv
    except Exception:
        logger.exception("STUN/TURN failed to start - WebRTC-based calls will only use the reflector")
        return None


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

_TASKS: list = []     # strong references to background tasks (sweeper, relay)
_SWEEP = None         # set by register(): coroutine function that finishes expired calls


def _skey(client) -> str:
    """Stable id of the device behind a connection: the permanent auth key (a temp key resolves to its parent)."""
    import velkryn.methods.db.auth_db as auth_db
    k = str(client.auth_data.auth_key_id)
    try:
        return auth_db.get_perm_for_temp(k) or k
    except Exception:
        return k


def _flood_wait(uid: int) -> int:
    """0 if `uid` may place another call, else the number of seconds to wait."""
    now = time.time()
    recent = [t for t in _FLOOD.get(uid, []) if now - t < CALL_FLOOD_WINDOW]
    if len(recent) >= CALL_FLOOD_LIMIT:
        _FLOOD[uid] = recent
        return max(1, int(CALL_FLOOD_WINDOW - (now - recent[0])) + 1)
    recent.append(now)
    _FLOOD[uid] = recent
    return 0


def _normalise_reason(c: dict, reason: str, by_uid: int | None) -> str:
    """Before the call connected, the app's wording of a hang-up is replaced by what the other side's history
    must say: a caller who gives up -> missed; a callee who hangs up -> declined (busy)."""
    if reason not in REASONS:
        reason = "hangup"
    if c["state"] in ("requested", "ringing") and by_uid is not None:
        if by_uid == c["admin_id"]:
            return "missed"
        return "busy"
    return reason


def register(pilt, helpers, public_ip: str = "127.0.0.1", start_udp: bool = True) -> None:
    global _H, _PILT, _PUBLIC_IP
    _H, _PILT, _PUBLIC_IP = helpers, pilt, public_ip
    if public_ip in ("127.0.0.1", "localhost", "::1"):
        logger.warning("calls: VELKRYN_PUBLIC_IP is {ip} - call media can only reach clients on this machine; set it "
                       "to the server's real address (and open {u}/udp, {t}/udp and the TURN relay range)",
                       ip=public_ip, u=UDP_PORT, t=TURN_PORT)
    add = pilt.on_message

    for r in _q("SELECT id, peer_tag FROM phone_calls WHERE state != 'discarded'").fetchall():
        _TAGS[_tag_key(bytes(r["peer_tag"]))] = r["id"]

    def need_user(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def get_call(me, inp):
        """InputPhoneCall -> (call row, error)."""
        if getattr(inp, "_", "") != "inputPhoneCall":
            return None, err(400, "CALL_PEER_INVALID")
        c = _call(inp.id)
        if c is None or me["id"] not in (c["admin_id"], c["participant_id"]) or c["access_hash"] != inp.access_hash:
            return None, err(400, "CALL_PEER_INVALID")
        return c, None

    def driver_ok(c: dict, me: dict, client) -> bool:
        """Once a call is accepted only the device that placed it / accepted it may drive it."""
        if c["state"] in ("accepted", "active"):
            want = c["admin_key"] if me["id"] == c["admin_id"] else c["part_key"]
            return want is None or want == _skey(client)
        return True

    async def push(uid: int, updates: list, exclude=None, **kw):
        me = db.get_user(uid)
        if me is None:
            return
        users = helpers.users_tl_for_ids({uid}, me)
        env = TL.from_dict(helpers.build_updates(updates, users, [], _now()))
        try:
            await _PILT.push_to_users({uid}, env, exclude_client=exclude, **kw)
        except Exception:
            logger.exception("calls push")

    async def push_call(c: dict, uid: int, exclude=None):
        await push(uid, [TL.from_dict({"_": "updatePhoneCall", "phone_call": call_tl(c, uid)})], exclude)

    def result_call(c: dict, me: dict) -> TL:
        other = db.get_user(_other(c, me["id"]))
        users = helpers.users_tl_for_ids({me["id"], other["id"]} if other else {me["id"]}, me)
        return TL.from_dict({"_": "phone.phoneCall", "phone_call": call_tl(c, me["id"]), "users": users})

    # ---------- finishing a call ----------

    async def finish(c: dict, reason: str, by_uid: int | None, duration: int | None = None, actor_client=None):
        """Mark the call discarded, log the service message, notify both sides.

        Returns the ``updates`` envelope for ``by_uid`` (the RPC result of discardCall), or None if the call
        had already been finished.
        """
        reason = _normalise_reason(c, reason, by_uid)
        now = _now()
        started = c["start_date"] if c["state"] == "active" else None
        if started:
            elapsed = max(0, now - started)
            # the apps count from "connected", so they never exceed what the server saw; never trust more
            duration = elapsed if duration is None else max(0, min(int(duration), elapsed + 1))
        else:
            duration = 0
        cur = _exec("UPDATE phone_calls SET state='discarded', reason=?, duration=?, end_date=?, discarded_by=? "
                    "WHERE id=? AND state != 'discarded'", (reason, duration, now, by_uid, c["id"]))
        if cur.rowcount == 0:
            return None
        c = _call(c["id"])
        _TAGS.pop(_tag_key(bytes(c["peer_tag"])), None)
        if _RELAY is not None:
            _RELAY.forget(bytes(c["peer_tag"]))
        if _TURN is not None:
            _TURN.drop_call(c["id"])
        _SIGNAL.pop(c["id"], None)
        # service message in the private chat, sent "by" the caller
        data = {"call_id": c["id"], "reason": reason}
        if duration:
            data["duration"] = duration
        if c["video"]:
            data["video"] = True
        conn = db.get_conn()
        mcur = conn.execute(
            "INSERT INTO messages (from_user_id, to_user_id, to_chat_id, text, action_type, action_data, date) "
            "VALUES (?,?,?,?,?,?,?)", (c["admin_id"], c["participant_id"], None, "", "phone_call",
                                       json.dumps(data), now))
        conn.commit()
        row = db.get_message(mcur.lastrowid)
        mine = None
        for uid in (c["admin_id"], c["participant_id"]):
            viewer = db.get_user(uid)
            if viewer is None:
                continue
            msg_upd = TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, uid),
                                    "pts": 0, "pts_count": 1})
            helpers.assign_common_pts([msg_upd], uid)
            call_upd = TL.from_dict({"_": "updatePhoneCall", "phone_call": call_tl(c, uid)})
            users = helpers.users_tl_for_ids({c["admin_id"], c["participant_id"]}, viewer)
            env = TL.from_dict(helpers.build_updates([call_upd, msg_upd], users, [], now))
            try:
                if uid == by_uid and actor_client is not None:
                    mine = env
                    await _PILT.push_to_users({uid}, env, exclude_client=actor_client)
                else:
                    await _PILT.push_to_users({uid}, env)
            except Exception:
                logger.exception("calls push")
        return mine

    async def sweep():
        """Finish calls that outlived their timers (also after a server restart, when the timers are gone)."""
        now = _now()
        for r in _q("SELECT * FROM phone_calls WHERE state != 'discarded'").fetchall():
            c = dict(r)
            if c["state"] in ("requested", "ringing") and now - c["date"] > RING_TIMEOUT:
                await finish(c, "missed", None)
            elif c["state"] == "accepted" and now - c["date"] > RING_TIMEOUT + CONFIRM_TIMEOUT:
                await finish(c, "disconnect", None)
            elif c["state"] == "active" and now - (c["start_date"] or c["date"]) > MAX_CALL_AGE:
                await finish(c, "disconnect", None)

    async def sweeper():
        while True:
            try:
                await sweep()
                if _TURN is not None:
                    _TURN.sweep()
            except Exception:
                logger.exception("call sweep")
            await asyncio.sleep(SWEEP_INTERVAL)

    def schedule_timeout(call_id: int, state_expected: tuple, after: int, reason: str):
        async def _t():
            await asyncio.sleep(after)
            c = _call(call_id)
            if c is not None and c["state"] in state_expected:
                logger.info("call {id} timed out in state {st}", id=call_id, st=c["state"])
                await finish(c, reason, None)
        try:
            _TASKS.append(asyncio.get_running_loop().create_task(_t()))
        except RuntimeError:
            pass

    global _SWEEP
    _SWEEP = sweep
    try:
        loop = asyncio.get_running_loop()
        _TASKS.append(loop.create_task(sweeper()))
        if start_udp:
            _TASKS.append(loop.create_task(start_relay()))
            _TASKS.append(loop.create_task(start_turn()))
    except RuntimeError:
        pass  # no loop yet (tests): the caller starts the relay itself if it wants one

    # ================= config =================

    @add("phone.getCallConfig")
    async def get_call_config(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        # libtgvoip keys; VELKRYN_CALL_CONFIG (a JSON object) overrides / extends them
        cfg = {"audio_frame_size": 60, "jitter_min_delay_20": 6, "jitter_min_delay_40": 4, "jitter_min_delay_60": 2,
               "jitter_max_delay_20": 25, "jitter_max_delay_40": 15, "jitter_max_delay_60": 10,
               "jitter_max_slots_20": 50, "jitter_max_slots_40": 30, "jitter_max_slots_60": 20,
               "jitter_losses_to_reset": 20, "jitter_resync_threshold": 1.0, "audio_congestion_window": 1024,
               "audio_max_bitrate": 20000, "audio_max_bitrate_edge": 16000, "audio_max_bitrate_gprs": 8000,
               "audio_max_bitrate_saving": 8000, "audio_init_bitrate": 16000, "audio_init_bitrate_edge": 8000,
               "audio_init_bitrate_gprs": 8000, "audio_init_bitrate_saving": 8000, "audio_bitrate_step_incr": 1000,
               "audio_bitrate_step_decr": 1000, "use_system_ns": True, "use_system_aec": True, "force_tcp": False,
               "relay_switch_threshold": 0.8, "p2p_to_relay_switch_threshold": 0.6, "relay_to_p2p_switch_threshold": 0.8,
               "reconnecting_state_timeout": 2.0, "rate_flags": 0, "rate_min_rtt": 0.6, "rate_min_send_loss": 0.2,
               "packet_loss_for_extra_ec": 0.02, "call_connect_timeout": 30, "call_packet_timeout": 10}
        try:
            extra = json.loads(os.environ.get("VELKRYN_CALL_CONFIG", "") or "{}")
            if isinstance(extra, dict):
                cfg.update(extra)
        except ValueError:
            pass
        return TL.from_dict({"_": "dataJSON", "data": json.dumps(cfg)})

    # ================= handshake =================

    @add("phone.requestCall")
    async def request_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        peer = helpers.resolve_input_user(o.user_id, me)
        if peer is None or peer["id"] == me["id"] or peer.get("bot") or peer.get("deleted"):
            return err(400, "USER_ID_INVALID")
        proto = _protocol_dict(o.protocol)
        if proto is None or not proto["library_versions"] or not (proto["udp_p2p"] or proto["udp_reflector"]):
            return err(400, "CALL_PROTOCOL_FLAGS_INVALID")
        old = _q("SELECT * FROM phone_calls WHERE admin_id=? AND random_id=?", (me["id"], o.random_id)).fetchone()
        if old is not None:                                      # retried request
            if old["participant_id"] != peer["id"]:
                return err(400, "RANDOM_ID_DUPLICATE")
            return result_call(dict(old), me)
        g_a_hash = bytes(o.g_a_hash or b"")
        if len(g_a_hash) != 32:
            return err(400, "DH_G_A_INVALID")
        if db.is_blocked(peer["id"], me["id"]):
            return err(400, "USER_IS_BLOCKED")
        if not _privacy_ok(peer["id"], "PhoneCall", me["id"]):
            return err(403, "USER_PRIVACY_RESTRICTED")
        wait = _flood_wait(me["id"])
        if wait:
            return err(420, f"FLOOD_WAIT_{wait}")

        # a new call of mine ends my own stale ones (e.g. the app crashed mid-call)
        for stale in _live_calls(me["id"]):
            await finish(stale, "disconnect", me["id"])

        p2p = _privacy_ok(peer["id"], "PhoneP2P", me["id"]) and _privacy_ok(me["id"], "PhoneP2P", peer["id"])
        tag = secrets.token_bytes(16)
        busy = bool(_live_calls(peer["id"]))
        cur = _exec(
            "INSERT INTO phone_calls (access_hash, admin_id, participant_id, random_id, g_a_hash, protocol_a, "
            "peer_tag, p2p_allowed, state, date, video, admin_key) VALUES (?,?,?,?,?,?,?,?, 'requested', ?, ?, ?)",
            (_rand63(), me["id"], peer["id"], o.random_id, g_a_hash, json.dumps(proto), tag, 1 if p2p else 0,
             _now(), 1 if g(o, "video", False) else 0, _skey(client)))
        c = _call(cur.lastrowid)
        if busy:
            await finish(c, "busy", peer["id"])
            return result_call(_call(c["id"]), me)
        _TAGS[_tag_key(tag)] = c["id"]
        await push_call(c, peer["id"])
        schedule_timeout(c["id"], ("requested", "ringing"), RING_TIMEOUT, "missed")
        return result_call(c, me)

    @add("phone.receivedCall")
    async def received_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = get_call(me, request.obj.peer)
        if e:
            return e
        if c["participant_id"] != me["id"]:
            return err(400, "CALL_PEER_INVALID")
        if c["state"] == "discarded":
            return err(400, "CALL_ALREADY_DECLINED")
        if c["state"] == "requested":
            _exec("UPDATE phone_calls SET state='ringing', receive_date=? WHERE id=? AND state='requested'",
                  (_now(), c["id"]))
            c = _call(c["id"])
            await push_call(c, c["admin_id"])
        return _ok()

    @add("phone.acceptCall")
    async def accept_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_call(me, o.peer)
        if e:
            return e
        if c["participant_id"] != me["id"]:
            return err(400, "CALL_PEER_INVALID")
        if c["state"] == "discarded":
            return err(400, "CALL_ALREADY_DECLINED")
        if c["state"] in ("accepted", "active"):
            return err(400, "CALL_ALREADY_ACCEPTED")
        if not _dh_ok(bytes(o.g_b or b"")):
            return err(400, "DH_G_B_INVALID")
        proto_b = _protocol_dict(o.protocol)
        if proto_b is None:
            return err(400, "CALL_PROTOCOL_FLAGS_INVALID")
        agreed = negotiate(json.loads(c["protocol_a"]), proto_b, bool(c["video"]))
        if agreed is None:
            return err(400, "CALL_PROTOCOL_LAYER_INVALID")
        cur = _exec("UPDATE phone_calls SET state='accepted', g_b=?, protocol_b=?, protocol=?, part_key=? "
                    "WHERE id=? AND state IN ('requested','ringing')",
                    (bytes(o.g_b), json.dumps(agreed), json.dumps(agreed), _skey(client), c["id"]))
        if cur.rowcount == 0:                                    # another device of the callee was faster
            return err(400, "CALL_ALREADY_ACCEPTED")
        c = _call(c["id"])
        await push_call(c, c["admin_id"])
        # the callee's other devices stop ringing (never the accepting device's own connections)
        await push(me["id"], [TL.from_dict({"_": "updatePhoneCall", "phone_call": discarded_elsewhere_tl(c)})],
                   exclude=client, exclude_same_session=True)
        schedule_timeout(c["id"], ("accepted",), CONFIRM_TIMEOUT, "disconnect")
        return result_call(c, me)

    @add("phone.confirmCall")
    async def confirm_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_call(me, o.peer)
        if e:
            return e
        if c["admin_id"] != me["id"]:
            return err(400, "CALL_PEER_INVALID")
        if c["state"] == "discarded":
            return err(400, "CALL_ALREADY_DECLINED")
        if not driver_ok(c, me, client):
            return err(400, "CALL_PEER_INVALID")
        if c["state"] == "active":
            return result_call(c, me)                               # retry
        if c["state"] != "accepted":
            return err(400, "CALL_PEER_INVALID")
        g_a = bytes(o.g_a or b"")
        if not _dh_ok(g_a) or hashlib.sha256(g_a).digest() != bytes(c["g_a_hash"]):
            return err(400, "DH_G_A_INVALID")
        proto = _protocol_dict(o.protocol)
        agreed = negotiate(proto, json.loads(c["protocol_b"]), bool(c["video"])) if proto else None
        if agreed is None:
            return err(400, "CALL_PROTOCOL_LAYER_INVALID")
        p2p = 1 if (c["p2p_allowed"] and agreed["udp_p2p"]) else 0
        _exec("UPDATE phone_calls SET state='active', g_a=?, key_fingerprint=?, protocol=?, start_date=?, "
              "p2p_allowed=? WHERE id=? AND state='accepted'",
              (g_a, o.key_fingerprint, json.dumps(agreed), _now(), p2p, c["id"]))
        c = _call(c["id"])
        await push_call(c, c["participant_id"])
        return result_call(c, me)

    @add("phone.discardCall")
    async def discard_call(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_call(me, o.peer)
        if e:
            return e
        if c["state"] == "discarded":
            return err(400, "CALL_ALREADY_DECLINED")
        if not driver_ok(c, me, client):
            return err(400, "CALL_PEER_INVALID")
        reason = _REASON_BY_TL.get(getattr(o.reason, "_", ""), "hangup")
        duration = g(o, "duration", None)
        env = await finish(c, reason, me["id"], duration if (duration or 0) > 0 else None, actor_client=client)
        if env is None:                                             # lost the race with a timeout
            return err(400, "CALL_ALREADY_DECLINED")
        return env

    # ================= signalling / misc =================

    @add("phone.sendSignalingData")
    async def send_signaling_data(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_call(me, o.peer)
        if e:
            return e
        if c["state"] == "discarded":
            return err(400, "CALL_ALREADY_DECLINED")
        # No device binding here (unlike confirm/discard): turning the camera on mid-call is negotiated purely
        # through this method, and a device-key mismatch would silently kill it for one side.  Both parties are
        # already authenticated by access_hash + membership in get_call().
        data = bytes(o.data or b"")
        if not data or len(data) > SIGNALING_MAX:
            return err(400, "DATA_INVALID")
        now = time.monotonic()
        bucket = _SIGNAL.setdefault(c["id"], [SIGNAL_BURST, now])
        bucket[0] = min(SIGNAL_BURST, bucket[0] + (now - bucket[1]) * SIGNAL_RATE)
        bucket[1] = now
        if bucket[0] < 1:
            return err(420, "FLOOD_WAIT_1")
        bucket[0] -= 1
        to = _other(c, me["id"])
        await push(to, [TL.from_dict({"_": "updatePhoneCallSignalingData", "phone_call_id": c["id"],
                                      "data": data})])
        return _ok()

    @add("phone.setCallRating")
    async def set_call_rating(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        c, e = get_call(me, o.peer)
        if e:
            return e
        if o.rating is None or not 1 <= o.rating <= 5:
            return err(400, "RATING_INVALID")
        _exec("UPDATE phone_calls SET rating=?, rating_comment=? WHERE id=?", (o.rating, (o.comment or "")[:1024], c["id"]))
        return TL.from_dict(helpers.build_updates([], [], [], _now()))

    @add("phone.saveCallDebug")
    async def save_call_debug(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = get_call(me, request.obj.peer)
        if e:
            return e
        data = getattr(request.obj.debug, "data", None)
        if not isinstance(data, str) or not data:
            return err(400, "DATA_JSON_INVALID")
        if len(data) > MAX_CALL_DEBUG:
            return err(400, "DATA_TOO_LONG")
        try:
            json.loads(data)
        except ValueError:
            return err(400, "DATA_JSON_INVALID")
        _ensure_call_logs()
        _exec("INSERT INTO call_debug (call_id, user_id, debug, date) VALUES (?,?,?,?)",
              (c["id"], me["id"], data, _now()))
        return _ok()

    @add("phone.saveCallLog")
    async def save_call_log(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        c, e = get_call(me, request.obj.peer)
        if e:
            return e
        f = request.obj.file
        fid = getattr(f, "id", None)
        if fid is None:
            return err(400, "FILE_PARTS_INVALID")
        rows = _q("SELECT part, data FROM file_parts WHERE file_id=? ORDER BY part", (fid,)).fetchall()
        parts = getattr(f, "parts", None)
        if not rows or (parts and len(rows) != parts) or [r["part"] for r in rows] != list(range(len(rows))):
            return err(400, "FILE_PARTS_INVALID")
        blob = b"".join(bytes(r["data"]) for r in rows)
        if len(blob) > MAX_CALL_LOG:
            return err(400, "FILE_TOO_BIG")
        _ensure_call_logs()
        _exec("INSERT INTO call_logs (call_id, user_id, name, data, date) VALUES (?,?,?,?,?)",
              (c["id"], me["id"], (getattr(f, "name", "") or "")[:128], blob, _now()))
        _exec("DELETE FROM file_parts WHERE file_id=?", (fid,))
        _exec("DELETE FROM file_part_meta WHERE file_id=?", (fid,))
        return _ok()
