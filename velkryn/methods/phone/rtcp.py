"""RTCP sender / receiver reports (RFC 3550) for the SFU: parsing, building, and the receiver-side statistics an RR is
made of (loss fraction, cumulative loss, extended highest sequence number, interarrival jitter, LSR / DLSR).

The SFU does what an RTP mixer-less translator does (RFC 7667 3.7): it terminates the report loop on both legs.
  * sender -> SFU:  the sender's SR (NTP <-> RTP time, packet / octet counts) is stored; the SFU answers it with its own RR
                    (``RxStats`` of every SSRC it receives), so the sender learns loss, jitter and round-trip time;
  * SFU -> receivers: the sender's SR is forwarded, rewritten for the stream the receiver actually gets (SSRC, RTP
                    timestamp offset and packet / octet counts of the forwarded stream) - receivers need it for lip sync;
  * receiver -> SFU: its RR is parsed (loss, jitter, RTT through LSR / DLSR of the forwarded SR) and drives layer selection.
"""
from __future__ import annotations

import struct
import time

NTP_UNIX_DELTA = 2208988800
SR, RR, SDES, BYE = 200, 201, 202, 203
SFU_SSRC = 1                                   # the SSRC the SFU uses as the sender of its own RTCP (already used by feedback)
M32 = 0xFFFFFFFF


def ntp_now(t: float | None = None) -> tuple[int, int]:
    t = (time.time() if t is None else t) + NTP_UNIX_DELTA
    sec = int(t)
    return sec & M32, int((t - sec) * (1 << 32)) & M32


def ntp_mid(msw: int, lsw: int) -> int:
    """The middle 32 bits of an NTP timestamp (what LSR carries)."""
    return ((msw & 0xFFFF) << 16) | (lsw >> 16)


def ntp_seconds(msw: int, lsw: int) -> float:
    return msw + lsw / (1 << 32)


def split(pkt: bytes):
    """A compound RTCP packet -> [(packet type, count / fmt, whole sub-packet)]; stops at the first malformed one."""
    out, i = [], 0
    while i + 4 <= len(pkt):
        if pkt[i] >> 6 != 2:
            break
        ln = 4 * (struct.unpack_from(">H", pkt, i + 2)[0] + 1)
        if i + ln > len(pkt):
            break
        out.append((pkt[i + 1], pkt[i] & 0x1F, pkt[i:i + ln]))
        i += ln
    return out


def parse_blocks(p: bytes, off: int, count: int) -> list[dict]:
    out = []
    for k in range(count):
        o = off + 24 * k
        if o + 24 > len(p):
            break
        ssrc, fl, ext, jit, lsr, dlsr = struct.unpack_from(">IIIIII", p, o)
        lost = fl & 0xFFFFFF
        if lost & 0x800000:
            lost -= 1 << 24
        out.append({"ssrc": ssrc, "fraction": fl >> 24, "lost": lost, "ext_seq": ext, "jitter": jit,
                    "lsr": lsr, "dlsr": dlsr})
    return out


def parse_sr(p: bytes) -> dict | None:
    """A whole SR sub-packet -> sender info + report blocks."""
    if len(p) < 28 or p[1] != SR:
        return None
    ssrc, msw, lsw, ts, pkts, octets = struct.unpack_from(">IIIIII", p, 4)
    return {"ssrc": ssrc, "ntp_msw": msw, "ntp_lsw": lsw, "rtp_ts": ts, "packets": pkts, "octets": octets,
            "blocks": parse_blocks(p, 28, p[0] & 0x1F)}


def parse_rr(p: bytes) -> dict | None:
    if len(p) < 8 or p[1] != RR:
        return None
    return {"ssrc": struct.unpack_from(">I", p, 4)[0], "blocks": parse_blocks(p, 8, p[0] & 0x1F)}


def parse_sdes(p: bytes) -> dict[int, str]:
    """-> {ssrc: CNAME}"""
    out, i = {}, 4
    for _ in range(p[0] & 0x1F):
        if i + 4 > len(p):
            break
        ssrc, = struct.unpack_from(">I", p, i)
        i += 4
        while i + 2 <= len(p) and p[i] != 0:
            t, n = p[i], p[i + 1]
            if t == 1:
                out[ssrc] = p[i + 2:i + 2 + n].decode("utf8", "replace")
            i += 2 + n
        i += 1
        i += (-i) & 3
    return out


def build_sdes(ssrc: int, cname: str) -> bytes:
    item = cname.encode("utf8")[:255]
    body = struct.pack(">I", ssrc) + bytes([1, len(item)]) + item + b"\0"
    body += b"\0" * ((-len(body)) & 3)
    return struct.pack(">BBH", 0x81, SDES, len(body) // 4) + body


def build_sr(ssrc: int, msw: int, lsw: int, rtp_ts: int, packets: int, octets: int, cname: str | None = None) -> bytes:
    sr = struct.pack(">BBHIIIIII", 0x80, SR, 6, ssrc, msw, lsw, rtp_ts & M32, packets & M32, octets & M32)
    return sr + (build_sdes(ssrc, cname) if cname else b"")


def build_block(ssrc: int, fraction: int, lost: int, ext_seq: int, jitter: int, lsr: int, dlsr: int) -> bytes:
    lost = max(-0x800000, min(0x7FFFFF, lost)) & 0xFFFFFF
    return struct.pack(">IIIIII", ssrc, (fraction & 0xFF) << 24 | lost, ext_seq & M32, jitter & M32, lsr & M32, dlsr & M32)


def build_rr(blocks: list[bytes], sender_ssrc: int = SFU_SSRC) -> bytes:
    blocks = blocks[:31]
    return struct.pack(">BBHI", 0x80 | len(blocks), RR, 1 + 6 * len(blocks), sender_ssrc) + b"".join(blocks)


class RxStats:
    """Reception statistics of one incoming SSRC (RFC 3550 A.1, A.3, A.8)."""

    def __init__(self, clock_rate: int):
        self.clock = clock_rate
        self.base: int | None = None
        self.max_ext = 0
        self.received = 0
        self.expected_prior = 0
        self.received_prior = 0
        self.jitter = 0.0
        self.last_transit: int | None = None
        self.lsr = 0
        self.sr_at = 0.0

    def update(self, seq: int, roc: int, ts: int, now: float):
        ext = (roc << 16) | seq
        if self.base is None:
            self.base = self.max_ext = ext
        elif ext > self.max_ext:
            self.max_ext = ext
        self.received += 1
        transit = (int(now * self.clock) - ts) & M32
        if self.last_transit is not None:
            d = ((transit - self.last_transit + 0x80000000) & M32) - 0x80000000
            self.jitter += (abs(d) - self.jitter) / 16.0
        self.last_transit = transit

    def on_sr(self, msw: int, lsw: int, now: float):
        self.lsr, self.sr_at = ntp_mid(msw, lsw), now

    @property
    def expected(self) -> int:
        return 0 if self.base is None else self.max_ext - self.base + 1

    def block(self, ssrc: int, now: float) -> bytes | None:
        if self.base is None:
            return None
        expected = self.expected
        lost = expected - self.received
        exp_int, rec_int = expected - self.expected_prior, self.received - self.received_prior
        self.expected_prior, self.received_prior = expected, self.received
        lost_int = exp_int - rec_int
        frac = 0 if exp_int <= 0 or lost_int <= 0 else min(255, (lost_int << 8) // exp_int)
        dlsr = int((now - self.sr_at) * 65536) & M32 if self.sr_at else 0
        return build_block(ssrc, frac, lost, self.max_ext, int(self.jitter), self.lsr, dlsr)


def rtt_from_block(block: dict, sent: dict[int, float], now: float) -> float | None:
    """Round-trip time (seconds) from a report block that echoes the middle NTP bits of an SR we sent (RFC 3550 6.4.1).
    ``sent`` maps ntp_mid -> monotonic send time."""
    t = sent.get(block["lsr"]) if block["lsr"] else None
    if t is None:
        return None
    rtt = now - t - block["dlsr"] / 65536.0
    return rtt if 0 <= rtt < 30 else None
