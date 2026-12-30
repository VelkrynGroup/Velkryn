"""STUN + TURN server (RFC 5389 / RFC 5766, UDP) for 1:1 voice and video calls.

Why it exists.  Telegram's video-capable call libraries (tgcalls >= 2.7.7, i.e. everything except the audio-only
libtgvoip "2.4.4") are built on WebRTC.  Besides the libtgvoip-style reflector (``phoneConnection``, see
``calls.CallRelay``) the server hands them ``phoneConnectionWebrtc`` entries: a STUN server (to learn the public
address and make peer-to-peer work through NAT) and a TURN server (a relay when peer-to-peer is impossible).  This
module is that server; it speaks the standard protocol, so the stock libwebrtc ICE agent inside the clients talks to
it unchanged.

What is implemented
  * STUN Binding (XOR-MAPPED-ADDRESS), FINGERPRINT.
  * TURN over UDP: Allocate, Refresh (lifetime 0 = delete), CreatePermission, ChannelBind, Send / Data indications and
    ChannelData in both directions, long-term credentials (MD5 key, HMAC-SHA1 MESSAGE-INTEGRITY, stale-nonce 438),
    retransmission-safe Allocate (same transaction id -> same answer), 401 / 400 / 420 / 437 / 440 / 441 / 442 /
    486 / 508 errors.
  * Credentials are per call and per participant (``Auth``): the user name is ``<call_id>:<user_id>``, the password is
    an HMAC of it under a server secret, and they are valid only while the call is live.  Allocations of a call are
    closed when the call ends.
  * Relayed addresses come from ``VELKRYN_CALLS_TURN_PORTS`` (default 49152-50175/udp - open that range).  Two
    allocations of this server talk to each other directly (no hairpin through the public address needed).
  * Abuse limits: peers in loopback / private / link-local / multicast ranges are refused unless this server itself
    runs on such an address (LAN / development) or ``VELKRYN_CALLS_TURN_ALLOW_PRIVATE=1``; per-user allocation
    quota, packet-size limit, per-allocation packet-rate budget, rate limit for unauthenticated requests.

Also implemented: the client <-> server leg over TCP (and TLS, ``turns:``) per RFC 5766 section 2.1 / RFC 4571 style
framing: the same port number as UDP (``VELKRYN_CALLS_TURN_PORT``, default 3478/tcp), and ``VELKRYN_CALLS_TURN_TLS_PORT``
(+ ``VELKRYN_CALLS_TURN_TLS_CERT`` / ``_KEY``) for TLS.  The relayed leg towards peers is always UDP, which is what
WebRTC asks for (REQUESTED-TRANSPORT = UDP) - it is what firewalls that only let TCP/443 through need.

Also implemented: EVEN-PORT / RESERVATION-TOKEN (RFC 5766 6.2: an even relay port, optionally reserving the next one for
30 s) and IPv6 relaying (RFC 6156, REQUESTED-ADDRESS-FAMILY = IPv6): enabled by ``VELKRYN_CALLS_TURN_PUBLIC_IP6`` (the
server's public IPv6 address; relay sockets bind to ``VELKRYN_CALLS_TURN_BIND6``, default ::); without it an IPv6
request gets 440.  Peers of the other address family are refused with 443.

Not implemented: TCP *allocations* (RFC 6062: relaying TCP to peers; WebRTC never asks for them).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import os
import secrets
import struct
import time
import zlib
from typing import Callable

from loguru import logger

MAGIC = 0x2112A442
MAGIC_B = struct.pack(">I", MAGIC)
FP_XOR = 0x5354554E

# message types
BINDING_REQ, BINDING_OK, BINDING_ERR = 0x0001, 0x0101, 0x0111
ALLOCATE_REQ, ALLOCATE_OK, ALLOCATE_ERR = 0x0003, 0x0103, 0x0113
REFRESH_REQ, REFRESH_OK, REFRESH_ERR = 0x0004, 0x0104, 0x0114
SEND_IND, DATA_IND = 0x0016, 0x0017
PERMISSION_REQ, PERMISSION_OK, PERMISSION_ERR = 0x0008, 0x0108, 0x0118
CHANNEL_REQ, CHANNEL_OK, CHANNEL_ERR = 0x0009, 0x0109, 0x0119

# attributes
A_MAPPED, A_USERNAME, A_MI, A_ERROR, A_UNKNOWN = 0x0001, 0x0006, 0x0008, 0x0009, 0x000A
A_REALM, A_NONCE, A_XOR_MAPPED = 0x0014, 0x0015, 0x0020
A_CHANNEL, A_LIFETIME, A_XOR_PEER, A_DATA = 0x000C, 0x000D, 0x0012, 0x0013
A_XOR_RELAYED, A_FAMILY, A_EVEN_PORT, A_TRANSPORT = 0x0016, 0x0017, 0x0018, 0x0019
A_DONT_FRAGMENT, A_RESERVATION = 0x001A, 0x0022
A_SOFTWARE, A_FINGERPRINT = 0x8022, 0x8028

REALM = os.getenv("VELKRYN_CALLS_TURN_REALM", "velkryn")
DEFAULT_LIFETIME = 600
MAX_LIFETIME = 3600
PERMISSION_LIFETIME = 300
CHANNEL_LIFETIME = 600
NONCE_LIFETIME = 3600
MAX_ALLOCS_PER_USER = 4
MAX_PAYLOAD = 2048           # relayed datagram size limit
PACKET_RATE = 3000           # relayed packets / second / allocation (video included)
PACKET_BURST = 6000
UNAUTH_RATE = 10             # unauthenticated requests / second / source ip
UNAUTH_BURST = 40

_KNOWN = {
    BINDING_REQ: {A_SOFTWARE, A_FINGERPRINT},
    ALLOCATE_REQ: {A_USERNAME, A_REALM, A_NONCE, A_MI, A_TRANSPORT, A_LIFETIME, A_FAMILY, A_EVEN_PORT, A_RESERVATION,
                   A_SOFTWARE, A_FINGERPRINT},
    REFRESH_REQ: {A_USERNAME, A_REALM, A_NONCE, A_MI, A_LIFETIME, A_SOFTWARE, A_FINGERPRINT},
    PERMISSION_REQ: {A_USERNAME, A_REALM, A_NONCE, A_MI, A_XOR_PEER, A_SOFTWARE, A_FINGERPRINT},
    CHANNEL_REQ: {A_USERNAME, A_REALM, A_NONCE, A_MI, A_CHANNEL, A_XOR_PEER, A_SOFTWARE, A_FINGERPRINT},
}


def _ports_from_env() -> tuple[int, int]:
    raw = os.getenv("VELKRYN_CALLS_TURN_PORTS", "49152-50175")
    try:
        lo, hi = (int(x) for x in raw.split("-", 1))
        if 1024 <= lo <= hi <= 65535:
            return lo, hi
    except ValueError:
        pass
    logger.warning("bad VELKRYN_CALLS_TURN_PORTS={raw!r}, using 49152-50175", raw=raw)
    return 49152, 50175


# --------------------------------------------------------------------------
# wire format
# --------------------------------------------------------------------------

def _pad(n: int) -> int:
    return (4 - n % 4) % 4


def _attr(t: int, v: bytes) -> bytes:
    return struct.pack(">HH", t, len(v)) + v + b"\0" * _pad(len(v))


def parse(data: bytes):
    """STUN message -> (type, transaction id, [(attr type, value, offset of the attr header)]) or None."""
    if len(data) < 20 or data[0] & 0xC0:
        return None
    mtype, ln = struct.unpack_from(">HH", data, 0)
    if ln % 4 or len(data) != 20 + ln or data[4:8] != MAGIC_B:
        return None
    attrs, i = [], 20
    while i < len(data):
        if i + 4 > len(data):
            return None
        t, l = struct.unpack_from(">HH", data, i)
        if i + 4 + l > len(data):
            return None
        attrs.append((t, data[i + 4:i + 4 + l], i))
        i += 4 + l + _pad(l)
    if i != len(data):
        return None
    return mtype, bytes(data[8:20]), attrs


def build(mtype: int, tid: bytes, attrs, key: bytes | None = None, fingerprint: bool = True) -> bytes:
    body = b"".join(_attr(t, v) for t, v in attrs)
    if key is not None:
        hdr = struct.pack(">HH", mtype, len(body) + 24) + MAGIC_B + tid
        body += _attr(A_MI, hmac.new(key, hdr + body, hashlib.sha1).digest())
    if fingerprint:
        hdr = struct.pack(">HH", mtype, len(body) + 8) + MAGIC_B + tid
        body += _attr(A_FINGERPRINT, struct.pack(">I", (zlib.crc32(hdr + body) ^ FP_XOR) & 0xFFFFFFFF))
    return struct.pack(">HH", mtype, len(body)) + MAGIC_B + tid + body


def integrity_ok(data: bytes, attrs, key: bytes) -> bool:
    for t, v, off in attrs:
        if t == A_MI:
            if len(v) != 20:
                return False
            hdr = data[:2] + struct.pack(">H", off + 24 - 20) + data[4:off]
            return hmac.compare_digest(hmac.new(key, hdr, hashlib.sha1).digest(), v)
    return False


def fingerprint_ok(data: bytes, attrs) -> bool:
    for t, v, off in attrs:
        if t == A_FINGERPRINT:
            return len(v) == 4 and struct.unpack(">I", v)[0] == (zlib.crc32(data[:off]) ^ FP_XOR) & 0xFFFFFFFF
    return True


def xor_addr(ip: str, port: int, tid: bytes) -> bytes:
    a = ipaddress.ip_address(ip)
    if a.version == 4:
        return struct.pack(">BBH", 0, 1, port ^ (MAGIC >> 16)) + bytes(x ^ y for x, y in zip(a.packed, MAGIC_B))
    mask = MAGIC_B + tid
    return struct.pack(">BBH", 0, 2, port ^ (MAGIC >> 16)) + bytes(x ^ y for x, y in zip(a.packed, mask))


def parse_xor_addr(v: bytes, tid: bytes):
    if len(v) < 8:
        return None
    fam, port = v[1], struct.unpack(">H", v[2:4])[0] ^ (MAGIC >> 16)
    if fam == 1 and len(v) == 8:
        return str(ipaddress.IPv4Address(bytes(x ^ y for x, y in zip(v[4:8], MAGIC_B)))), port
    if fam == 2 and len(v) == 20:
        return str(ipaddress.IPv6Address(bytes(x ^ y for x, y in zip(v[4:20], MAGIC_B + tid)))), port
    return None


def error_attr(code: int, reason: str = "") -> tuple[int, bytes]:
    return A_ERROR, struct.pack(">HBB", 0, code // 100, code % 100) + reason.encode()


# --------------------------------------------------------------------------
# credentials
# --------------------------------------------------------------------------

class Auth:
    """Per-call TURN credentials: nothing is stored, everything is derived from the server secret.

    ``is_live(call_id, user_id)`` says whether the call is still running and the user takes part in it.
    """

    def __init__(self, secret: bytes, is_live: Callable[[int, int], bool]):
        self.secret = secret
        self.is_live = is_live

    def _password(self, username: str) -> str:
        return base64.b64encode(hmac.new(self.secret, username.encode(), hashlib.sha1).digest()).decode()

    def issue(self, call_id: int, user_id: int) -> tuple[str, str]:
        username = f"{call_id}:{user_id}"
        return username, self._password(username)

    def lookup(self, username: str):
        """username -> (password, call_id, user_id) if it is one of ours and the call is live, else None."""
        try:
            cid_s, uid_s = username.split(":")
            cid, uid = int(cid_s), int(uid_s)
        except ValueError:
            return None
        if f"{cid}:{uid}" != username or not self.is_live(cid, uid):
            return None
        return self._password(username), cid, uid

    # nonces are stateless: <time hex><hmac(time)>; stale after NONCE_LIFETIME
    def nonce(self) -> str:
        ts = f"{int(time.time()):x}"
        return ts + hmac.new(self.secret, b"nonce" + ts.encode(), hashlib.sha1).hexdigest()[:24]

    def nonce_state(self, nonce: str) -> str:
        ts, mac = nonce[:-24], nonce[-24:]
        try:
            good = hmac.compare_digest(hmac.new(self.secret, b"nonce" + ts.encode(), hashlib.sha1).hexdigest()[:24], mac)
            age = time.time() - int(ts, 16)
        except ValueError:
            return "bad"
        if not good:
            return "bad"
        return "ok" if age <= NONCE_LIFETIME else "stale"


def long_term_key(username: str, password: str) -> bytes:
    return hashlib.md5(f"{username}:{REALM}:{password}".encode()).digest()


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------

class _Bucket:
    __slots__ = ("tokens", "stamp", "rate", "burst")

    def __init__(self, rate: float, burst: float):
        self.tokens, self.stamp, self.rate, self.burst = burst, time.monotonic(), rate, burst

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
        self.stamp = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


class _Alloc:
    def __init__(self, client, username, call_id, user_id, port, transport, expires, tid):
        self.client, self.username, self.call_id, self.user_id = client, username, call_id, user_id
        self.port, self.transport, self.expires, self.tid = port, transport, expires, tid
        self.perms: dict[str, float] = {}                 # peer ip -> expiry (monotonic)
        self.chan_peer: dict[int, tuple[tuple, float]] = {}   # channel -> (peer addr, expiry)
        self.peer_chan: dict[tuple, int] = {}
        self.bucket = _Bucket(PACKET_RATE, PACKET_BURST)
        self.reply: bytes | None = None                    # cached Allocate success (retransmissions)
        self.closed = False
        self.v6 = False


class _Relay(asyncio.DatagramProtocol):
    def __init__(self, server: "TurnServer", alloc_ref: list):
        self.server, self.ref = server, alloc_ref

    def datagram_received(self, data, addr):
        if self.ref:
            self.server._from_peer(self.ref[0], data, addr[:2])

    def error_received(self, exc):      # ICMP errors of the peer are of no interest
        pass


class TurnServer(asyncio.DatagramProtocol):
    def __init__(self, public_ip: str, auth: Auth, ports: tuple[int, int] | None = None, bind_host: str = "0.0.0.0"):
        self.public_ip = public_ip
        self.auth = auth
        self.ports = ports or _ports_from_env()
        self.bind_host = bind_host
        self.transport = None
        self.tcp_servers: list = []
        self.tcp_clients: dict[tuple, asyncio.StreamWriter] = {}   # (ip, port, "tcp"|"tls") -> connection
        self.allocs: dict[tuple, _Alloc] = {}             # client 5-tuple -> allocation
        self.by_port: dict[int, _Alloc] = {}              # relay port -> allocation
        self.creating: set[tuple] = set()
        self.reservations: dict[bytes, dict] = {}        # RESERVATION-TOKEN -> {transport, port, ref, user, v6, expires}
        self.reserved_ports: set[int] = set()
        self.unauth: dict[str, _Bucket] = {}
        self._tasks: set = set()
        try:
            ip = ipaddress.ip_address(public_ip)
            self._lan = ip.is_private or ip.is_loopback or ip.is_link_local
        except ValueError:
            self._lan = False
        self._allow_private = self._lan or os.getenv("VELKRYN_CALLS_TURN_ALLOW_PRIVATE") == "1"
        self.public_ip6 = ""
        raw6 = os.getenv("VELKRYN_CALLS_TURN_PUBLIC_IP6", "").strip()
        if raw6:
            try:
                if ipaddress.ip_address(raw6).version == 6:
                    self.public_ip6 = raw6
            except ValueError:
                pass
        self.bind_host6 = os.getenv("VELKRYN_CALLS_TURN_BIND6", "::")

    # ----- plumbing -----

    def connection_made(self, transport):
        self.transport = transport

    def error_received(self, exc):
        pass

    def _send(self, data: bytes, addr):
        if len(addr) == 3:                      # client connected over TCP / TLS
            w = self.tcp_clients.get(addr)
            if w is not None and not w.is_closing():
                if data[0] & 0xC0 == 0x40 and len(data) % 4:
                    data += b"\0" * (4 - len(data) % 4)     # ChannelData is padded to 4 bytes on stream transports
                w.write(data)
            return
        if self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(data, addr)

    # ----- TCP / TLS transport (client <-> server leg) -----

    TCP_IDLE = 600          # seconds without a byte before a connection is dropped
    TCP_MAX_CONN_PER_IP = 16

    async def start_tcp(self, host: str, port: int, ssl_ctx=None, label: str = "tcp"):
        """Listen for TURN/STUN over a stream transport on `port`. Returns the bound port."""
        srv = await asyncio.start_server(lambda r, w: self._tcp_conn(r, w, label), host, port, ssl=ssl_ctx)
        self.tcp_servers.append(srv)
        return srv.sockets[0].getsockname()[1]

    async def _tcp_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, label: str):
        peer = writer.get_extra_info("peername") or ("0.0.0.0", 0)
        addr = (peer[0], peer[1], label)
        if sum(1 for a in self.tcp_clients if a[0] == peer[0]) >= self.TCP_MAX_CONN_PER_IP:
            writer.close()
            return
        self.tcp_clients[addr] = writer
        try:
            while True:
                head = await asyncio.wait_for(reader.readexactly(4), self.TCP_IDLE)
                length = struct.unpack(">H", head[2:4])[0]
                kind = head[0] & 0xC0
                if length > 2 * MAX_PAYLOAD:               # nothing legitimate is this large: not a TURN client
                    break
                if kind == 0x40 and head[0] > 0x4F:        # channel numbers are 0x4000-0x4FFF
                    break
                if kind == 0x00:                          # STUN message: 20-byte header + attributes
                    body = await asyncio.wait_for(reader.readexactly(16 + length), self.TCP_IDLE)
                    data = head + body
                    if length % 4:                        # attributes are 4-byte aligned: not a STUN stream
                        break
                elif kind == 0x40:                        # ChannelData: 4-byte header + data padded to 4
                    pad = (4 - length % 4) % 4
                    body = await asyncio.wait_for(reader.readexactly(length + pad), self.TCP_IDLE)
                    data = head + body[:length]
                else:
                    break                                  # not TURN
                self.datagram_received(data, addr)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            pass
        except Exception:
            logger.exception("turn: tcp connection {a}", a=addr)
        finally:
            self.tcp_clients.pop(addr, None)
            for a in [a for a in self.allocs.values() if a.client == addr]:
                self._close(a)                             # the control connection is gone: free the relay
            try:
                writer.close()
            except Exception:
                pass

    def _spawn(self, coro):
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def _peer_allowed(self, ip: str, port: int, v6: bool = False) -> bool:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if a.version != (6 if v6 else 4) or a.is_multicast or a.is_unspecified or a.is_reserved:
            return False
        if ip == self.public_ip or (self.public_ip6 and ip == self.public_ip6):
            return True
        if a.is_loopback or a.is_private or a.is_link_local:
            return self._allow_private
        return True

    def _unauth_ok(self, ip: str) -> bool:
        b = self.unauth.get(ip)
        if b is None:
            if len(self.unauth) > 20000:
                self.unauth.clear()
            b = self.unauth[ip] = _Bucket(UNAUTH_RATE, UNAUTH_BURST)
        return b.take()

    def _err(self, mtype_err: int, tid: bytes, addr, code: int, reason: str, extra=(), key: bytes | None = None):
        self._send(build(mtype_err, tid, [error_attr(code, reason), *extra], key=key), addr)

    # ----- datagrams from clients -----

    def datagram_received(self, data: bytes, addr):
        try:
            if len(data) < 4:
                return
            if data[0] & 0xC0 == 0x40:
                self._channel_data(data, addr)
                return
            msg = parse(data)
            if msg is None or not fingerprint_ok(data, msg[2]):
                return
            mtype, tid, attrs = msg
            if mtype == BINDING_REQ:
                if self._unauth_ok(addr[0]):
                    self._send(build(BINDING_OK, tid, [(A_XOR_MAPPED, xor_addr(addr[0], addr[1], tid))]), addr)
            elif mtype == SEND_IND:
                self._send_indication(data, tid, attrs, addr)
            elif mtype in (ALLOCATE_REQ, REFRESH_REQ, PERMISSION_REQ, CHANNEL_REQ):
                self._request(mtype, data, tid, attrs, addr)
            # everything else (responses, unknown methods) is ignored
        except Exception:
            logger.exception("turn: datagram from {a}", a=addr)

    def _request(self, mtype: int, data: bytes, tid: bytes, attrs, addr):
        err_type = mtype | 0x0110
        first = {}
        for t, v, _ in attrs:
            first.setdefault(t, v)
        # ---- authentication (RFC 5389 10.2.2) ----
        if A_MI not in first:
            if self._unauth_ok(addr[0]):
                self._err(err_type, tid, addr, 401, "Unauthorized",
                          [(A_REALM, REALM.encode()), (A_NONCE, self.auth.nonce().encode())])
            return
        if A_USERNAME not in first or A_REALM not in first or A_NONCE not in first:
            self._err(err_type, tid, addr, 400, "Bad Request")
            return
        nonce = first[A_NONCE].decode("utf-8", "replace")
        state = self.auth.nonce_state(nonce)
        fresh = [(A_REALM, REALM.encode()), (A_NONCE, self.auth.nonce().encode())]
        if state == "stale":
            self._err(err_type, tid, addr, 438, "Stale Nonce", fresh)
            return
        username = first[A_USERNAME].decode("utf-8", "replace")
        who = self.auth.lookup(username) if state == "ok" else None
        if who is None:
            if self._unauth_ok(addr[0]):
                self._err(err_type, tid, addr, 401, "Unauthorized", fresh)
            return
        password, call_id, user_id = who
        key = long_term_key(username, password)
        if not integrity_ok(data, attrs, key):
            if self._unauth_ok(addr[0]):
                self._err(err_type, tid, addr, 401, "Unauthorized", fresh)
            return
        # ---- comprehension-required attributes we do not understand ----
        unknown = sorted({t for t, _, _ in attrs if t < 0x8000 and t not in _KNOWN[mtype]})
        if unknown:
            self._err(err_type, tid, addr, 420, "Unknown Attribute",
                      [(A_UNKNOWN, b"".join(struct.pack(">H", t) for t in unknown))], key)
            return
        if mtype == ALLOCATE_REQ:
            self._allocate(tid, attrs, first, addr, key, username, call_id, user_id)
            return
        alloc = self.allocs.get(addr)
        if alloc is None or alloc.closed:
            self._err(err_type, tid, addr, 437, "Allocation Mismatch", key=key)
            return
        if alloc.username != username:
            self._err(err_type, tid, addr, 441, "Wrong Credentials", key=key)
            return
        if mtype == REFRESH_REQ:
            self._refresh(tid, first, alloc, addr, key)
        elif mtype == PERMISSION_REQ:
            self._permission(tid, attrs, alloc, addr, key)
        else:
            self._channel_bind(tid, attrs, first, alloc, addr, key)

    # ----- Allocate -----

    def _allocate(self, tid, attrs, first, addr, key, username, call_id, user_id):
        existing = self.allocs.get(addr)
        if existing is not None and not existing.closed:
            if existing.tid == tid and existing.reply is not None:        # retransmission
                self._send(existing.reply, addr)
            else:
                self._err(ALLOCATE_ERR, tid, addr, 437, "Allocation Mismatch", key=key)
            return
        if addr in self.creating:
            return                                                         # the first try is still in progress
        tr = first.get(A_TRANSPORT)
        if tr is None or len(tr) != 4:
            self._err(ALLOCATE_ERR, tid, addr, 400, "Bad Request", key=key)
            return
        if tr[0] != 17:
            self._err(ALLOCATE_ERR, tid, addr, 442, "Unsupported Transport Protocol", key=key)
            return
        fam = first.get(A_FAMILY)
        v6 = False
        if fam is not None:
            if len(fam) != 4 or fam[0] not in (1, 2) or (fam[0] == 2 and not self.public_ip6):
                self._err(ALLOCATE_ERR, tid, addr, 440, "Address Family not Supported", key=key)
                return
            v6 = fam[0] == 2
        even, token = first.get(A_EVEN_PORT), first.get(A_RESERVATION)
        if (even is not None and len(even) != 4) or (token is not None and (len(token) != 8 or even is not None)):
            self._err(ALLOCATE_ERR, tid, addr, 400, "Bad Request", key=key)
            return
        if sum(1 for a in self.allocs.values() if a.username == username) >= MAX_ALLOCS_PER_USER:
            self._err(ALLOCATE_ERR, tid, addr, 486, "Allocation Quota Reached", key=key)
            return
        res = None
        if token is not None:
            self._expire_reservations()
            res = self.reservations.get(bytes(token))
            if res is None or res["user"] != username or (fam is not None and res["v6"] != v6):
                self._err(ALLOCATE_ERR, tid, addr, 508, "Insufficient Capacity", key=key)
                return
            del self.reservations[bytes(token)]
            self.reserved_ports.discard(res["port"])
        lifetime = DEFAULT_LIFETIME
        if A_LIFETIME in first and len(first[A_LIFETIME]) == 4:
            lifetime = max(1, min(struct.unpack(">I", first[A_LIFETIME])[0], MAX_LIFETIME))
        self.creating.add(addr)
        self._spawn(self._allocate_async(tid, addr, key, username, call_id, user_id, lifetime, v6=v6,
                                         want_even=even is not None, reserve=bool(even and even[0] & 0x80), res=res))

    def _expire_reservations(self):
        now = time.monotonic()
        for tok in [t for t, r in self.reservations.items() if r["expires"] <= now]:
            r = self.reservations.pop(tok)
            self.reserved_ports.discard(r["port"])
            try:
                r["transport"].close()
            except Exception:
                pass

    async def _allocate_async(self, tid, addr, key, username, call_id, user_id, lifetime,
                              v6=False, want_even=False, reserve=False, res=None):
        try:
            loop = asyncio.get_running_loop()
            ref: list = []
            lo, hi = self.ports
            transport, port = None, None
            new_token = None
            host = self.bind_host6 if v6 else self.bind_host
            if res is not None:                       # RESERVATION-TOKEN: the port set aside earlier
                transport, port, ref, v6 = res["transport"], res["port"], res["ref"], res["v6"]
            else:
                for _ in range(64):
                    p = secrets.randbelow(hi - lo + 1) + lo
                    if want_even:
                        p -= p % 2
                        if p < lo:
                            p += 2
                        if p + 1 > hi or p + 1 in self.by_port or p + 1 in self.reserved_ports:
                            continue
                    if p in self.by_port or p in self.reserved_ports:
                        continue
                    try:
                        transport, _ = await loop.create_datagram_endpoint(
                            lambda: _Relay(self, ref), local_addr=(host, p))
                    except OSError:
                        transport = None
                        continue
                    if reserve:                       # hold p+1 for a later Allocate with the token
                        rref: list = []
                        try:
                            rt, _ = await loop.create_datagram_endpoint(
                                lambda: _Relay(self, rref), local_addr=(host, p + 1))
                        except OSError:
                            transport.close()
                            transport = None
                            continue
                        new_token = secrets.token_bytes(8)
                        self.reservations[new_token] = {"transport": rt, "port": p + 1, "ref": rref, "user": username,
                                                        "v6": v6, "expires": time.monotonic() + 30}
                        self.reserved_ports.add(p + 1)
                    port = p
                    break
            if transport is None:
                self._err(ALLOCATE_ERR, tid, addr, 508, "Insufficient Capacity", key=key)
                return
            alloc = _Alloc(addr, username, call_id, user_id, port, transport, time.monotonic() + lifetime, tid)
            alloc.v6 = v6
            ref.append(alloc)
            self.allocs[addr] = alloc
            self.by_port[port] = alloc
            attrs = [
                (A_XOR_RELAYED, xor_addr(self.public_ip6 if v6 else self.public_ip, port, tid)),
                (A_XOR_MAPPED, xor_addr(addr[0], addr[1], tid)),
                (A_LIFETIME, struct.pack(">I", lifetime)),
            ]
            if new_token is not None:
                attrs.append((A_RESERVATION, new_token))
            alloc.reply = build(ALLOCATE_OK, tid, attrs, key=key)
            self._send(alloc.reply, addr)
            logger.info("turn: allocation {a} -> :{p}{v} call {c} user {u}", a=addr, p=port, v=" (ipv6)" if v6 else "",
                        c=call_id, u=user_id)
        except Exception:
            logger.exception("turn allocate")
        finally:
            self.creating.discard(addr)

    def _close(self, alloc: _Alloc):
        if alloc.closed:
            return
        alloc.closed = True
        if self.allocs.get(alloc.client) is alloc:
            del self.allocs[alloc.client]
        if self.by_port.get(alloc.port) is alloc:
            del self.by_port[alloc.port]
        try:
            alloc.transport.close()
        except Exception:
            pass

    def drop_call(self, call_id: int):
        """The call is over: free its relay ports."""
        for a in [a for a in self.allocs.values() if a.call_id == call_id]:
            self._close(a)

    def sweep(self):
        now = time.monotonic()
        self._expire_reservations()
        for a in list(self.allocs.values()):
            if a.expires <= now:
                self._close(a)
                continue
            a.perms = {ip: t for ip, t in a.perms.items() if t > now}
            for ch in [c for c, (_, t) in a.chan_peer.items() if t <= now]:
                peer = a.chan_peer.pop(ch)[0]
                a.peer_chan.pop(peer, None)
        for ip in [ip for ip, b in self.unauth.items() if b.tokens >= b.burst]:
            del self.unauth[ip]

    def close(self):
        for a in list(self.allocs.values()):
            self._close(a)
        for r in list(self.reservations.values()):
            try:
                r["transport"].close()
            except Exception:
                pass
        self.reservations.clear()
        self.reserved_ports.clear()
        if self.transport is not None:
            self.transport.close()
        for srv in self.tcp_servers:
            srv.close()
        for w in list(self.tcp_clients.values()):
            try:
                w.close()
            except Exception:
                pass

    # ----- Refresh / CreatePermission / ChannelBind -----

    def _refresh(self, tid, first, alloc: _Alloc, addr, key):
        want = DEFAULT_LIFETIME
        if A_LIFETIME in first:
            if len(first[A_LIFETIME]) != 4:
                self._err(REFRESH_ERR, tid, addr, 400, "Bad Request", key=key)
                return
            want = struct.unpack(">I", first[A_LIFETIME])[0]
        if want == 0:
            self._send(build(REFRESH_OK, tid, [(A_LIFETIME, struct.pack(">I", 0))], key=key), addr)
            self._close(alloc)
            return
        want = min(want, MAX_LIFETIME)
        alloc.expires = time.monotonic() + want
        self._send(build(REFRESH_OK, tid, [(A_LIFETIME, struct.pack(">I", want))], key=key), addr)

    def _peers(self, attrs, tid):
        out = []
        for t, v, _ in attrs:
            if t == A_XOR_PEER:
                p = parse_xor_addr(v, tid)
                if p is None:
                    return None
                out.append(p)
        return out

    def _permission(self, tid, attrs, alloc: _Alloc, addr, key):
        peers = self._peers(attrs, tid)
        if not peers:
            self._err(PERMISSION_ERR, tid, addr, 400, "Bad Request", key=key)
            return
        if any((ipaddress.ip_address(ip).version == 6) != alloc.v6 for ip, _ in peers):
            self._err(PERMISSION_ERR, tid, addr, 443, "Peer Address Family Mismatch", key=key)
            return
        if any(not self._peer_allowed(ip, port, alloc.v6) for ip, port in peers):
            self._err(PERMISSION_ERR, tid, addr, 403, "Forbidden", key=key)
            return
        exp = time.monotonic() + PERMISSION_LIFETIME
        for ip, _ in peers:
            alloc.perms[ip] = exp
        self._send(build(PERMISSION_OK, tid, [], key=key), addr)

    def _channel_bind(self, tid, attrs, first, alloc: _Alloc, addr, key):
        ch = first.get(A_CHANNEL)
        peers = self._peers(attrs, tid)
        if ch is None or len(ch) != 4 or not peers or len(peers) != 1:
            self._err(CHANNEL_ERR, tid, addr, 400, "Bad Request", key=key)
            return
        num = struct.unpack(">H", ch[:2])[0]
        peer = peers[0]
        if not 0x4000 <= num <= 0x7FFE:
            self._err(CHANNEL_ERR, tid, addr, 400, "Bad Request", key=key)
            return
        if (ipaddress.ip_address(peer[0]).version == 6) != alloc.v6:
            self._err(CHANNEL_ERR, tid, addr, 443, "Peer Address Family Mismatch", key=key)
            return
        if not self._peer_allowed(peer[0], peer[1], alloc.v6):
            self._err(CHANNEL_ERR, tid, addr, 403, "Forbidden", key=key)
            return
        now = time.monotonic()
        cur = alloc.chan_peer.get(num)
        if cur is not None and cur[1] > now and cur[0] != peer:
            self._err(CHANNEL_ERR, tid, addr, 400, "Channel Already Bound", key=key)
            return
        other = alloc.peer_chan.get(peer)
        if other is not None and other != num and alloc.chan_peer.get(other, (None, 0))[1] > now:
            self._err(CHANNEL_ERR, tid, addr, 400, "Peer Already Bound", key=key)
            return
        alloc.chan_peer[num] = (peer, now + CHANNEL_LIFETIME)
        alloc.peer_chan[peer] = num
        alloc.perms[peer[0]] = now + PERMISSION_LIFETIME
        self._send(build(CHANNEL_OK, tid, [], key=key), addr)

    # ----- data: client -> peer -----

    def _send_indication(self, data, tid, attrs, addr):
        alloc = self.allocs.get(addr)
        if alloc is None or alloc.closed:
            return
        peer = payload = None
        for t, v, _ in attrs:
            if t == A_XOR_PEER and peer is None:
                peer = parse_xor_addr(v, tid)
            elif t == A_DATA and payload is None:
                payload = v
        if peer is None or payload is None:
            return
        self._to_peer(alloc, peer, payload)

    def _channel_data(self, data: bytes, addr):
        alloc = self.allocs.get(addr)
        if alloc is None or alloc.closed or len(data) < 4:
            return
        num, ln = struct.unpack(">HH", data[:4])
        if len(data) - 4 < ln:
            return
        ent = alloc.chan_peer.get(num)
        if ent is None or ent[1] <= time.monotonic():
            return
        self._to_peer(alloc, ent[0], data[4:4 + ln])

    def _to_peer(self, alloc: _Alloc, peer, payload: bytes):
        now = time.monotonic()
        if alloc.expires <= now or len(payload) > MAX_PAYLOAD:
            return
        if alloc.perms.get(peer[0], 0) <= now or not alloc.bucket.take():
            return
        own_ip = self.public_ip6 if alloc.v6 else self.public_ip
        if peer[0] == own_ip and peer[1] in self.by_port and self.by_port[peer[1]].v6 == alloc.v6:   # relay to relay: no hairpin
            target = self.by_port[peer[1]]
            self._from_peer(target, payload, (own_ip, alloc.port))
            return
        if not self._peer_allowed(peer[0], peer[1], alloc.v6):
            return
        try:
            alloc.transport.sendto(payload, peer)
        except Exception:
            pass

    # ----- data: peer -> client -----

    def _from_peer(self, alloc: _Alloc, data: bytes, src):
        now = time.monotonic()
        if alloc.closed or alloc.expires <= now or len(data) > MAX_PAYLOAD:
            return
        if alloc.perms.get(src[0], 0) <= now or not alloc.bucket.take():
            return
        ch = alloc.peer_chan.get((src[0], src[1]))
        if ch is not None and alloc.chan_peer.get(ch, (None, 0))[1] > now:
            self._send(struct.pack(">HH", ch, len(data)) + data, alloc.client)
            return
        tid = secrets.token_bytes(12)
        self._send(build(DATA_IND, tid, [(A_XOR_PEER, xor_addr(src[0], src[1], tid)), (A_DATA, data)],
                         fingerprint=False), alloc.client)
