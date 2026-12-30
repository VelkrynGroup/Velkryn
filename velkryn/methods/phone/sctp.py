"""A small SCTP endpoint for WebRTC data channels (RFC 4960 subset, RFC 3758 FORWARD-TSN, RFC 6525 stream reset
responses, RFC 8261 DTLS encapsulation) - no third-party library, no sockets: the owner feeds it datagrams that came out
of the DTLS session (``feed``) and gets datagrams to put into DTLS (``send`` callback); timers run from ``tick``.

What tgcalls does (``SctpDataChannelProviderInterfaceImpl``): after the DTLS handshake it starts WebRTC's SCTP transport
on ports 5000/5000 and uses ONE data channel with a fixed stream id (negotiated out of band: no DCEP OPEN is sent).
Both sides call "connect", so we accept three ways of coming up:

  * the peer sends INIT first          -> INIT-ACK with a signed state cookie, COOKIE-ECHO -> COOKIE-ACK (stateless
                                          until the cookie comes back, RFC 4960 5.1);
  * nobody sends anything for a while  -> we send INIT ourselves (``start`` + ``tick``);
  * INITs cross (both are in COOKIE-WAIT) -> RFC 4960 5.2.1: the INIT-ACK reuses OUR initiate tag / initial TSN, so
                                          whichever COOKIE-ECHO / COOKIE-ACK arrives first completes the association.

Implemented: INIT / INIT-ACK / COOKIE-ECHO / COOKIE-ACK, DATA with fragmentation and reassembly, ordered and unordered
delivery, SACK with gap blocks, T1 / T3-rtx timers with exponential back-off, fast retransmit (3 misses), a fixed
congestion window, HEARTBEAT, SHUTDOWN sequence, ABORT, FORWARD-TSN (receive side), RE-CONFIG outgoing-SSN-reset
(receive side, answers the peer's request so a closed channel does not hang), CRC32c.
Not implemented: multi-homing, partial reliability on the send side (everything we send is reliable), ECN, AUTH.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
import time
from collections import deque
from typing import Callable

# chunk types
DATA, INIT, INIT_ACK, SACK, HEARTBEAT, HEARTBEAT_ACK, ABORT, SHUTDOWN, SHUTDOWN_ACK, ERROR, COOKIE_ECHO, COOKIE_ACK = range(12)
SHUTDOWN_COMPLETE, RECONFIG, FORWARD_TSN = 14, 130, 192
# data channel payload protocol identifiers (RFC 8831)
PPID_DCEP, PPID_STRING, PPID_BINARY, PPID_STRING_EMPTY, PPID_BINARY_EMPTY = 50, 51, 53, 56, 57

DEFAULT_PORT = 5000
MAX_PACKET = 1100                 # SCTP packet that still fits one DTLS record in a 1200-byte datagram
CHUNK_PAYLOAD = MAX_PACKET - 12 - 16 - 8
A_RWND = 262144
CWND = 48 * 1024
RTO_INIT, RTO_MIN, RTO_MAX = 1.0, 0.2, 10.0
MAX_RETRANS = 10
T1_TRIES = 8
MAX_STREAMS = 1024
MAX_REASSEMBLY = 1 << 20          # bytes buffered for incomplete / out-of-order messages
M32 = 0xFFFFFFFF


def _table() -> list[int]:
    out = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        out.append(c)
    return out


_CRC = _table()


def crc32c(data: bytes) -> int:
    c = M32
    t = _CRC
    for b in data:
        c = t[(c ^ b) & 0xFF] ^ (c >> 8)
    return c ^ M32


def _pad(n: int) -> int:
    return (-n) & 3


def chunk(ctype: int, flags: int, value: bytes = b"") -> bytes:
    n = 4 + len(value)
    return struct.pack(">BBH", ctype, flags, n) + value + b"\0" * _pad(n)


def param(ptype: int, value: bytes = b"") -> bytes:
    n = 4 + len(value)
    return struct.pack(">HH", ptype, n) + value + b"\0" * _pad(n)


def parse_chunks(body: bytes):
    """-> [(type, flags, value)]; stops at the first malformed chunk."""
    out, i = [], 0
    while i + 4 <= len(body):
        t, f, n = struct.unpack_from(">BBH", body, i)
        if n < 4 or i + n > len(body):
            break
        out.append((t, f, body[i + 4:i + n]))
        i += n + _pad(n)
    return out


def parse_params(body: bytes):
    out, i = [], 0
    while i + 4 <= len(body):
        t, n = struct.unpack_from(">HH", body, i)
        if n < 4 or i + n > len(body):
            break
        out.append((t, body[i + 4:i + n]))
        i += n + _pad(n)
    return out


def build_packet(src: int, dst: int, vtag: int, chunks: list[bytes]) -> bytes:
    raw = struct.pack(">HHII", src, dst, vtag, 0) + b"".join(chunks)
    return raw[:8] + struct.pack("<I", crc32c(raw)) + raw[12:]


def parse_packet(data: bytes):
    """-> (src port, dst port, vtag, [chunks]) or None when too short / checksum mismatch."""
    if len(data) < 16:
        return None
    sent, = struct.unpack_from("<I", data, 8)
    if crc32c(data[:8] + b"\0\0\0\0" + data[12:]) != sent:
        return None
    src, dst, vtag = struct.unpack_from(">HHI", data, 0)
    return src, dst, vtag, parse_chunks(data[12:])


def _unwrap(v: int, ref: int) -> int:
    """32-bit serial number ``v`` as the integer closest to ``ref`` (an unwrapped counter)."""
    return ref + (((v - ref) + 0x80000000) & M32) - 0x80000000


class _Out:
    """One DATA chunk in flight."""
    __slots__ = ("value", "flags", "sent", "first_sent", "tries", "acked", "miss", "size")

    def __init__(self, flags: int, value: bytes, now: float):
        self.flags, self.value, self.sent, self.first_sent = flags, value, now, now
        self.tries, self.acked, self.miss, self.size = 1, False, 0, len(value) - 12


class Sctp:
    """One SCTP association.

    ``send(datagram)``      called for every SCTP packet to transmit (they go into the DTLS session);
    ``on_message(sid, ppid, data)``  a complete user message arrived;
    ``on_state(state)``     'established' / 'closed'."""

    def __init__(self, send: Callable[[bytes], None], on_message: Callable[[int, int, bytes], None],
                 on_state: Callable[[str], None] | None = None, local_port: int = DEFAULT_PORT,
                 remote_port: int = DEFAULT_PORT, now: Callable[[], float] = time.monotonic):
        self._send, self.on_message, self.on_state, self._now = send, on_message, on_state, now
        self.local_port, self.remote_port = local_port, remote_port
        self.state = "closed"
        self.local_tag = int.from_bytes(os.urandom(4), "big") or 1
        self.local_tsn = int.from_bytes(os.urandom(4), "big")
        self.secret = os.urandom(16)
        self.peer_tag = 0
        self.peer_rwnd = A_RWND
        self.peer_fwd_tsn = False
        self.peer_streams = MAX_STREAMS
        self.start_at: float | None = None
        self.t1_deadline = 0.0
        self.t1_tries = 0
        self.t1_packet: bytes | None = None
        # receive side (TSNs are unwrapped integers)
        self.cum: int | None = None
        self.rcv: set[int] = set()
        self.frags: dict[int, tuple] = {}
        self.dups: list[int] = []
        self.frag_bytes = 0
        self.expect_ssn: dict[int, int] = {}
        self.ordered_done: dict[int, dict[int, tuple]] = {}
        self.sack_due = False
        self.reconfig_seq: int | None = None
        self.reconfig_resp: bytes | None = None
        # send side
        self.next_tsn = self.local_tsn
        self.ssn: dict[int, int] = {}
        self.queue: deque = deque()                  # (flags, sid, ssn, ppid, data)
        self.inflight: dict[int, _Out] = {}
        self.cum_acked = self.local_tsn - 1
        self.rto = RTO_INIT
        self.srtt: float | None = None
        self.rttvar = 0.0
        self.t3_deadline = 0.0
        self.t3_tries = 0
        # statistics
        self.stats = {"tx_msgs": 0, "rx_msgs": 0, "retransmits": 0, "rx_dups": 0}

    # ------------------------------------------------------------------ lifecycle
    @property
    def established(self) -> bool:
        return self.state == "established"

    def start(self, delay: float = 0.0):
        """Become the active side after ``delay`` seconds, unless the peer's INIT gets here first."""
        if self.state == "closed" and self.start_at is None:
            self.start_at = self._now() + delay

    def _set_state(self, st: str):
        if st != self.state:
            self.state = st
            if self.on_state:
                self.on_state(st)

    def _tx(self, chunks: list[bytes], vtag: int | None = None):
        self._send(build_packet(self.local_port, self.remote_port, self.peer_tag if vtag is None else vtag, chunks))

    def _init_value(self) -> bytes:
        return struct.pack(">IIHHI", self.local_tag, A_RWND, MAX_STREAMS, MAX_STREAMS, self.local_tsn & M32) \
            + param(0xC000) + param(0x8008, bytes([FORWARD_TSN, RECONFIG]))

    def _send_init(self):
        self.t1_packet = build_packet(self.local_port, self.remote_port, 0, [chunk(INIT, 0, self._init_value())])
        self._set_state("cookie-wait")
        self._arm_t1()
        self._send(self.t1_packet)

    def _arm_t1(self):
        self.t1_tries = 0
        self.t1_deadline = self._now() + RTO_INIT

    def abort(self):
        if self.state != "closed" and self.peer_tag:
            self._tx([chunk(ABORT, 0)])
        self._reset_assoc()
        self._set_state("closed")

    def shutdown(self):
        if self.state == "established":
            self._tx([chunk(SHUTDOWN, 0, struct.pack(">I", (self.cum or 0) & M32))])
            self._set_state("shutdown-sent")

    def _reset_assoc(self):
        self.queue.clear()
        self.inflight.clear()
        self.frags.clear()
        self.rcv.clear()
        self.frag_bytes = 0
        self.t1_packet = None
        self.start_at = None

    # ------------------------------------------------------------------ timers
    def tick(self, now: float | None = None):
        now = self._now() if now is None else now
        if self.state == "closed" and self.start_at is not None and now >= self.start_at:
            self.start_at = None
            self._send_init()
        elif self.state in ("cookie-wait", "cookie-echoed") and self.t1_packet and now >= self.t1_deadline:
            self.t1_tries += 1
            if self.t1_tries > T1_TRIES:
                self._reset_assoc()
                self._set_state("closed")
                return
            self.t1_deadline = now + min(RTO_INIT * 2 ** self.t1_tries, 8.0)
            self._send(self.t1_packet)
        if self.inflight and now >= self.t3_deadline and self.state in ("established", "shutdown-sent"):
            self.t3_tries += 1
            if self.t3_tries > MAX_RETRANS:
                self.abort()
                return
            self.rto = min(self.rto * 2, RTO_MAX)
            self._retransmit(now, fast=False)
            self.t3_deadline = now + self.rto

    # ------------------------------------------------------------------ receive
    def feed(self, data: bytes):
        p = parse_packet(data)
        if p is None:
            return
        src, dst, vtag, chunks = p
        if dst != self.local_port:
            return
        got_data = False
        for ctype, flags, val in chunks:
            if ctype == INIT:
                self.remote_port = src
                self._on_init(val)
                return                                  # INIT is never bundled
            if ctype == SHUTDOWN_COMPLETE and flags & 1 and vtag == self.peer_tag:
                self._reset_assoc()
                self._set_state("closed")
                continue
            if vtag != self.local_tag:
                return
            if ctype == INIT_ACK:
                self._on_init_ack(val)
            elif ctype == COOKIE_ECHO:
                self._on_cookie_echo(val, src)
            elif ctype == COOKIE_ACK:
                if self.state == "cookie-echoed":
                    self.t1_packet = None
                    self._established()
            elif ctype == DATA:
                if self.state in ("established", "shutdown-sent", "shutdown-pending"):
                    got_data |= self._on_data(flags, val)
            elif ctype == SACK:
                self._on_sack(val)
            elif ctype == HEARTBEAT:
                self._tx([chunk(HEARTBEAT_ACK, 0, val)])
            elif ctype == FORWARD_TSN:
                self._on_forward_tsn(val)
                got_data = True
            elif ctype == RECONFIG:
                self._on_reconfig(val)
            elif ctype == ABORT:
                self._reset_assoc()
                self._set_state("closed")
                return
            elif ctype == SHUTDOWN:
                self._tx([chunk(SHUTDOWN_ACK, 0)])
                self._set_state("shutdown-ack-sent")
            elif ctype == SHUTDOWN_ACK:
                self._tx([chunk(SHUTDOWN_COMPLETE, 0)])
                self._reset_assoc()
                self._set_state("closed")
                return
        if got_data or self.sack_due:
            self._send_sack()
        self._flush()

    # -- association set-up
    def _cookie(self, tag: int, tsn: int, rwnd: int, streams: int, fwd: bool) -> bytes:
        body = struct.pack(">IIIHB", tag, tsn, rwnd, streams, 1 if fwd else 0) + os.urandom(4)
        return body + hmac.new(self.secret, body, hashlib.sha1).digest()[:16]

    def _on_init(self, val: bytes):
        if len(val) < 16:
            return
        tag, rwnd, _os, mis, tsn = struct.unpack_from(">IIHHI", val, 0)
        if tag == 0 or rwnd < 1500:
            self._tx([chunk(ABORT, 0)], vtag=tag)
            return
        fwd = False
        for t, v in parse_params(val[16:]):
            if t == 0xC000 or (t == 0x8008 and FORWARD_TSN in v):
                fwd = True
        cookie = self._cookie(tag, tsn, rwnd, min(mis, MAX_STREAMS) or MAX_STREAMS, fwd)
        ack = self._init_value() + param(7, cookie)
        self._send(build_packet(self.local_port, self.remote_port, tag, [chunk(INIT_ACK, 0, ack)]))

    def _on_init_ack(self, val: bytes):
        if self.state != "cookie-wait" or len(val) < 16:
            return
        tag, rwnd, _os, mis, tsn = struct.unpack_from(">IIHHI", val, 0)
        cookie, fwd = None, False
        for t, v in parse_params(val[16:]):
            if t == 7:
                cookie = v
            elif t == 0xC000 or (t == 0x8008 and FORWARD_TSN in v):
                fwd = True
        if cookie is None or tag == 0:
            return
        self._adopt(tag, tsn, rwnd, mis, fwd)
        self.t1_packet = build_packet(self.local_port, self.remote_port, tag, [chunk(COOKIE_ECHO, 0, cookie)])
        self._set_state("cookie-echoed")
        self._arm_t1()
        self._send(self.t1_packet)

    def _adopt(self, tag: int, tsn: int, rwnd: int, streams: int, fwd: bool):
        self.peer_tag, self.peer_rwnd, self.peer_fwd_tsn = tag, rwnd, fwd
        self.peer_streams = min(streams, MAX_STREAMS) or MAX_STREAMS
        self.cum = tsn - 1
        self.rcv.clear()
        self.expect_ssn.clear()
        self.ordered_done.clear()

    def _on_cookie_echo(self, val: bytes, src: int):
        n = struct.calcsize(">IIIHB") + 4
        if len(val) < n + 16:
            return
        body, mac = val[:n], val[n:n + 16]
        if not hmac.compare_digest(hmac.new(self.secret, body, hashlib.sha1).digest()[:16], mac):
            return
        tag, tsn, rwnd, streams, fwd = struct.unpack_from(">IIIHB", body, 0)
        if self.state == "established" and tag == self.peer_tag:
            self._tx([chunk(COOKIE_ACK, 0)])                     # a repeated echo: the ACK got lost
            return
        if self.state == "established":                           # the peer restarted: start over
            self._reset_assoc()
            self.next_tsn, self.cum_acked = self.local_tsn, self.local_tsn - 1
        self.remote_port = src
        self._adopt(tag, tsn, rwnd, streams, bool(fwd))
        self.t1_packet = None
        self._tx([chunk(COOKIE_ACK, 0)])
        self._established()

    def _established(self):
        self._set_state("established")
        self._flush()

    # -- data
    def _on_data(self, flags: int, val: bytes) -> bool:
        if len(val) < 12 or self.cum is None:
            return False
        tsn, sid, ssn, ppid = struct.unpack_from(">IHHI", val, 0)
        u = _unwrap(tsn, self.cum)
        payload = val[12:]
        if u <= self.cum or u in self.rcv or u in self.frags:
            self.dups.append(tsn)
            self.stats["rx_dups"] += 1
            self.sack_due = True
            return True
        if u - self.cum > 8192 or self.frag_bytes + len(payload) > MAX_REASSEMBLY:
            return False                                         # no buffer space: leave it to the peer to resend
        self.rcv.add(u)
        self.frags[u] = (flags, sid, ssn, ppid, payload)
        self.frag_bytes += len(payload)
        while self.cum + 1 in self.rcv:
            self.cum += 1
            self.rcv.discard(self.cum)
        self._reassemble()
        return True

    def _reassemble(self):
        for t in sorted(self.frags):
            f = self.frags.get(t)
            if f is None or not f[0] & 0x02:                    # not the first fragment of a message
                continue
            parts, k = [], t
            while k in self.frags:
                parts.append(self.frags[k])
                if self.frags[k][0] & 0x01:
                    break
                k += 1
            else:
                continue
            for j in range(t, t + len(parts)):
                self.frag_bytes -= len(self.frags.pop(j)[4])
            flags, sid, ssn, ppid, _ = parts[0]
            data = b"".join(p[4] for p in parts)
            if flags & 0x04:                                     # unordered
                self._deliver(sid, ppid, data)
            else:
                self.ordered_done.setdefault(sid, {})[ssn] = (ppid, data)
                self._deliver_ordered(sid)

    def _deliver_ordered(self, sid: int):
        want = self.expect_ssn.get(sid, 0)
        q = self.ordered_done.get(sid, {})
        while want in q:
            ppid, data = q.pop(want)
            want = (want + 1) & 0xFFFF
            self.expect_ssn[sid] = want
            self._deliver(sid, ppid, data)

    def _deliver(self, sid: int, ppid: int, data: bytes):
        if ppid in (PPID_STRING_EMPTY, PPID_BINARY_EMPTY):
            data = b""
        self.stats["rx_msgs"] += 1
        try:
            self.on_message(sid, ppid, data)
        except Exception:
            pass

    def _on_forward_tsn(self, val: bytes):
        if len(val) < 4 or self.cum is None:
            return
        new = _unwrap(struct.unpack_from(">I", val, 0)[0], self.cum)
        if new > self.cum:
            self.cum = new
            self.rcv = {t for t in self.rcv if t > new}
            while self.cum + 1 in self.rcv:
                self.cum += 1
                self.rcv.discard(self.cum)
            for t in [t for t in self.frags if t <= self.cum]:       # whatever is left below it is abandoned
                self.frag_bytes -= len(self.frags.pop(t)[4])
        for i in range(4, len(val) - 3, 4):
            sid, ssn = struct.unpack_from(">HH", val, i)
            self.expect_ssn[sid] = max_ssn(self.expect_ssn.get(sid, 0), (ssn + 1) & 0xFFFF)
            self._deliver_ordered(sid)
        self.sack_due = True

    def _send_sack(self):
        if self.cum is None:
            return
        gaps, run, last = [], None, None
        for t in sorted(self.rcv):
            off = t - self.cum
            if off >= 0xFFFF:
                break
            if run is not None and off == last + 1:
                last = off
                run[1] = off
            else:
                run = [off, off]
                gaps.append(run)
                last = off
        gaps = gaps[:64]
        dups, self.dups = self.dups[:16], []
        free = max(0, A_RWND - self.frag_bytes)
        val = struct.pack(">IIHH", self.cum & M32, free, len(gaps), len(dups))
        val += b"".join(struct.pack(">HH", a, b) for a, b in gaps) + b"".join(struct.pack(">I", d) for d in dups)
        self._tx([chunk(SACK, 0, val)])
        self.sack_due = False

    # -- reconfig (RFC 6525): the peer closes channels by resetting its outgoing streams
    def _on_reconfig(self, val: bytes):
        out = b""
        for t, v in parse_params(val):
            if t == 13 and len(v) >= 12:                         # outgoing SSN reset request
                seq, _resp, last = struct.unpack_from(">III", v, 0)
                if seq == self.reconfig_seq and self.reconfig_resp is not None:
                    out += self.reconfig_resp
                    continue
                if self.cum is not None and _unwrap(last, self.cum) > self.cum:
                    result = 6                                    # in progress: data before ``last`` still missing
                else:
                    sids = [struct.unpack_from(">H", v, i)[0] for i in range(12, len(v) - 1, 2)] \
                        or list(self.expect_ssn)
                    for sid in sids:
                        self.expect_ssn[sid] = 0
                    result = 1
                resp = param(16, struct.pack(">II", seq, result))
                if result == 1:
                    self.reconfig_seq, self.reconfig_resp = seq, resp
                out += resp
            elif t in (14, 15):                                   # incoming reset / add streams: not supported
                if len(v) >= 4:
                    out += param(16, struct.pack(">II", struct.unpack_from(">I", v, 0)[0], 2))
        if out:
            self._tx([chunk(RECONFIG, 0, out)])

    # ------------------------------------------------------------------ send
    def send(self, sid: int, ppid: int, data: bytes, ordered: bool = True) -> bool:
        """Queue one user message (reliable).  False when the association is not usable."""
        if self.state in ("closed", "shutdown-sent", "shutdown-ack-sent") or sid >= 0xFFFF:
            return False
        if not data:
            data = b"\0"
            ppid = PPID_STRING_EMPTY if ppid in (PPID_STRING, PPID_STRING_EMPTY) else PPID_BINARY_EMPTY
        ssn = 0
        if ordered:
            ssn = self.ssn.get(sid, 0)
            self.ssn[sid] = (ssn + 1) & 0xFFFF
        parts = [data[i:i + CHUNK_PAYLOAD] for i in range(0, len(data), CHUNK_PAYLOAD)]
        for i, part in enumerate(parts):
            fl = (0x02 if i == 0 else 0) | (0x01 if i == len(parts) - 1 else 0) | (0 if ordered else 0x04)
            self.queue.append((fl, sid, ssn, ppid, part))
        self.stats["tx_msgs"] += 1
        self._flush()
        return True

    def _flush(self):
        if self.state not in ("established", "shutdown-pending"):
            return
        now = self._now()
        while self.queue:
            busy = sum(o.size for o in self.inflight.values() if not o.acked)
            if busy >= CWND or (self.peer_rwnd <= 0 and self.inflight):       # congestion / receiver window
                break
            chunks, size = [], 12
            while self.queue:
                fl, sid, ssn, ppid, part = self.queue[0]
                need = 16 + len(part) + _pad(16 + len(part))
                if chunks and size + need > MAX_PACKET:
                    break
                self.queue.popleft()
                tsn = self.next_tsn
                self.next_tsn += 1
                value = struct.pack(">IHHI", tsn & M32, sid, ssn, ppid) + part
                self.inflight[tsn] = _Out(fl, value, now)
                chunks.append(chunk(DATA, fl, value))
                size += need
            if self.t3_deadline == 0.0:
                self.t3_deadline = now + self.rto
            self._tx(chunks)

    def _retransmit(self, now: float, fast: bool):
        chunks, size = [], 12
        for tsn in sorted(self.inflight):
            o = self.inflight[tsn]
            if o.acked or (fast and o.miss < 3):
                continue
            if size + len(o.value) + 4 > MAX_PACKET:
                break
            o.sent, o.tries, o.miss = now, o.tries + 1, 0 if not fast else -1000
            chunks.append(chunk(DATA, o.flags, o.value))
            size += len(o.value) + 4 + _pad(len(o.value))
        if chunks:
            self.stats["retransmits"] += len(chunks)
            self._tx(chunks)

    def _on_sack(self, val: bytes):
        if len(val) < 12:
            return
        cum, rwnd, ngap, ndup = struct.unpack_from(">IIHH", val, 0)
        cum_u = _unwrap(cum, self.cum_acked)
        if cum_u < self.cum_acked:
            return
        now = self._now()
        progress = cum_u > self.cum_acked
        for tsn in [t for t in self.inflight if t <= cum_u]:
            o = self.inflight.pop(tsn)
            if o.tries == 1:
                self._rtt(now - o.first_sent)
        self.cum_acked = cum_u
        highest = cum_u
        for i in range(ngap):
            if 12 + 4 * i + 4 > len(val):
                break
            a, b = struct.unpack_from(">HH", val, 12 + 4 * i)
            for tsn in range(cum_u + a, cum_u + b + 1):
                o = self.inflight.get(tsn)
                if o is not None and not o.acked:
                    o.acked = True
                    progress = True
                    if o.tries == 1:
                        self._rtt(now - o.first_sent)
            highest = max(highest, cum_u + b)
        in_flight = sum(o.size for o in self.inflight.values() if not o.acked)
        self.peer_rwnd = max(0, rwnd - in_flight)
        fast = False
        for tsn, o in self.inflight.items():                    # fast retransmit: three SACKs report a hole under it
            if not o.acked and tsn < highest:
                o.miss += 1
                fast |= o.miss == 3
        if fast:
            self._retransmit(now, fast=True)
        if progress:
            self.t3_tries = 0
        if not self.inflight:
            self.t3_deadline = 0.0
            if self.state == "shutdown-pending":
                self._tx([chunk(SHUTDOWN, 0, struct.pack(">I", (self.cum or 0) & M32))])
        elif progress:
            self.t3_deadline = now + self.rto
        self._flush()

    def _rtt(self, r: float):
        if r < 0:
            return
        if self.srtt is None:
            self.srtt, self.rttvar = r, r / 2
        else:
            self.rttvar = 0.75 * self.rttvar + 0.25 * abs(self.srtt - r)
            self.srtt = 0.875 * self.srtt + 0.125 * r
        self.rto = min(RTO_MAX, max(RTO_MIN, self.srtt + 4 * self.rttvar))


def max_ssn(a: int, b: int) -> int:
    """The later of two 16-bit stream sequence numbers (serial arithmetic)."""
    return b if ((b - a) & 0xFFFF) < 0x8000 else a


# ---------------------------------------------------------------------- data channel establishment (RFC 8832)
DCEP_OPEN, DCEP_ACK = 0x03, 0x02


def parse_dcep_open(data: bytes) -> dict | None:
    if len(data) < 12 or data[0] != DCEP_OPEN:
        return None
    ctype, prio, rel, ll, pl = struct.unpack_from(">BHIHH", data, 1)
    if len(data) < 12 + ll + pl:
        return None
    return {"type": ctype, "priority": prio, "reliability": rel, "unordered": bool(ctype & 0x80),
            "label": data[12:12 + ll].decode("utf8", "replace"),
            "protocol": data[12 + ll:12 + ll + pl].decode("utf8", "replace")}
