"""Media plane of group calls: a small SFU (selective forwarding unit) without third-party WebRTC libraries.

What a tgcalls / WebRTC client expects after ``phone.joinGroupCall`` (the answer goes out as
``updateGroupCallConnection``, built by ``Sfu.join``):

  1. ICE      the client (tgcalls ``GroupNetworkManager``) is ICE-*controlled* and treats us as a FULL agent: it sends STUN
              binding requests (USERNAME ``<our ufrag>:<its ufrag>``, MESSAGE-INTEGRITY with our password) and we answer
              them; in addition WE send our own check (USERNAME ``<its ufrag>:<our ufrag>``, MESSAGE-INTEGRITY with the
              password from its join parameters, ICE-CONTROLLING + USE-CANDIDATE) - without that nomination the client
              never selects the pair and stays on "Connecting...";
  2. DTLS     tgcalls is always the DTLS *server* (``SetDtlsRole(SSL_SERVER)``, whatever ``setup`` its join payload
              declares), so once our check was acknowledged WE start a DTLS 1.2 handshake as
              client, present a self-signed certificate (the SHA-256 fingerprint is in the answer) and check the server
              certificate against the fingerprint from the join parameters.  DTLS is OpenSSL's (``libssl`` through
              ctypes, memory BIOs, no extra packages);
  3. SRTP     keys are exported from the DTLS session (RFC 5764).  tgcalls switches ``SRTP_AES128_CM_SHA1_80`` OFF and
              accepts only the GCM suites, so we offer ``SRTP_AEAD_AES_128_GCM`` first (RFC 7714; checked byte-for-byte
              against libsrtp2) and keep ``SRTP_AES128_CM_SHA1_80`` (RFC 3711) as a fallback for other clients.  The RTP
              packets of every participant are decrypted, checked against the SSRCs the participant announced (audio
              ``ssrc`` and the ``ssrc-groups`` of video), and re-encrypted for every other participant of the call.
              Keyframe requests (PLI / FIR) of a receiver are forwarded to the sender of that video; admin-muted
              participants' audio is dropped.

The join answer must be parseable by ``GroupJoinResponsePayload::parse``: every candidate / fingerprint field is a JSON
*string* (``generation`` and ``component`` included) - a single number there makes the client drop the whole answer.

Video quality: every sender gets transport-wide-cc feedback every 100 ms (the send-side bandwidth estimator of tgcalls /
WebRTC runs on it) and an RTCP REMB (``VELKRYN_GROUPCALL_VIDEO_BITRATE``, 2.5 Mbit/s) once a second - without it a WebRTC
sender stays on its start bitrate (blurry ~160p); lost packets are repaired both ways: receivers' NACKs are answered from a per-SSRC
packet cache, holes in a sender's uplink are NACKed back to it (it answers over RTX, which is forwarded as any other SSRC).

SCTP data channel (``velkryn/methods/phone/sctp.py``): once DTLS is up an SCTP association (ports 5000/5000, RFC 8261) runs inside it.
The client's JSON messages drive the simulcast selection (``ReceiverVideoConstraints``: per-endpoint ``maxHeight`` /
``minHeight`` / default / on-stage endpoints); the SFU tells every simulcast sender how tall a picture anybody wants from it
(``SenderVideoConstraints`` ``idealHeight``) so unused layers are switched off, and announces the loudest speaker
(``DominantSpeakerEndpointChangeEvent``).  DCEP (RFC 8832) is answered if a client opens its channel in-band.

Simulcast (``velkryn/methods/phone/simulcast.py``): a sender announcing a ``SIM`` ssrc-group is not forwarded layer by layer; every
receiver gets ONE continuous stream (base SSRC, continuous sequence numbers / RTP timestamps / VP8 PictureID), the layer
being chosen per receiver from its constraints, the layers that really send and the loss it reports, and switched only on
a keyframe.  NACKs are answered through the sequence-number mapping, the RTX stream of a layer is unwrapped on the way in.

RTCP reports (``velkryn/methods/phone/rtcp.py``): a sender's SR is stored (NTP <-> RTP mapping) and forwarded to the receivers rewritten
for the stream they get (SSRC / timestamp offset / packet and octet counts of the forwarded stream, one CNAME per
participant so audio and video stay lip-synced); the SFU answers every sender with its own RR (loss, jitter, LSR / DLSR -> the
sender's RTT), parses the receivers' RRs (loss -> simulcast layer cap, RTT through the LSR of the forwarded SR).

Downlink (``velkryn/methods/phone/bwe.py``): every packet to a receiver gets the SFU's own per-receiver transport-wide sequence number; the
receiver's transport-cc feedback gives delivery rate, loss and delay gradient -> an AIMD estimate (``Sfu.stats()`` shows it),
which is shared between the simulcast videos it gets (on-stage first, one layer step at a time, with upgrade hysteresis) on top
of the constraints and the RR loss cap.  Without constraints a receiver gets 720p of one video, 360p of up to four, 180p of
more (``VELKRYN_GROUPCALL_DEFAULT_HEIGHT`` fixes a height).  Simulcast knows VP8, VP9 (PictureID / TL0PICIDX rewritten), H.264
(switch at SPS / IDR) and H.265 (VPS / SPS / PPS / IRAP); the codec comes from the join payload's ``payload-types``; any other codec switches at a frame boundary
after 1.5 s of waiting.

Transports: UDP over IPv4 and IPv6 (a second socket on ``::``, v6-only; the candidate needs ``VELKRYN_PUBLIC_IP6`` - or a v6
``VELKRYN_PUBLIC_IP``) and ICE-TCP (RFC 6544, passive candidates, RFC 4571 framing: a 2-byte length before every STUN / DTLS /
SRTP packet) on ``VELKRYN_GROUPCALL_TCP_PORT`` (default: the UDP port number, ``0`` = no TCP) for clients behind firewalls that
only let TCP through.  Everything above the socket (ICE, DTLS, SCTP, SRTP) is the same for all of them; a pair is chosen like
any other (a client that nominates a TCP pair keeps it).  A TCP connection must say STUN with a known ufrag within 10 s, idles
out after 60 s, at most 16 per address, and a receiver whose TCP send buffer is full simply loses media packets.

Not done: RTP header extension rewriting other than the transport-wide-cc number, TLS-wrapped ICE-TCP (ssltcp / pseudo-TLS).

It was written from the RFCs and the public tgcalls sources, and tested against itself, the RFC 3711 key-derivation
vectors and libsrtp2 (``tools/tests/test_sfu_smoke.py``) - NOT against a running Telegram client.
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import hashlib
import hmac
import json
import os
import secrets
import struct
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from loguru import logger

import velkryn.methods.phone.bwe as bwe
import velkryn.methods.phone.rtcp as rtcp
import velkryn.methods.phone.sctp as sctp_mod
import velkryn.methods.phone.simulcast as sim
import velkryn.methods.phone.turn as stun

UDP_PORT = int(os.getenv("VELKRYN_GROUPCALL_UDP_PORT", "4441"))    # 0 = no media plane
_TCP_ENV = os.getenv("VELKRYN_GROUPCALL_TCP_PORT")                  # unset: same number as UDP, 0 = no ICE-TCP
IPV6 = os.getenv("VELKRYN_GROUPCALL_IPV6", "1") != "0"
PUBLIC_IP6 = os.getenv("VELKRYN_PUBLIC_IP6", "")
TCP_IDLE = 60.0                # seconds without a byte before an ICE-TCP connection is dropped
TCP_FIRST = 10.0               # ... and the time a new one has to prove itself (STUN with a known ufrag)
TCP_MAX_PER_IP = 16
TCP_MAX_TOTAL = 2048
TCP_MAX_BUFFER = 1 << 20       # bytes queued for one TCP receiver before media packets for it are dropped
MTU = 1200
MAX_PACKET = 1500
HANDSHAKE_TIMEOUT = 30
SESSION_IDLE = 120
PACKET_RATE = 3000
PACKET_BURST = 6000
# tgcalls only accepts GCM (GroupNetworkManager::getDefaulCryptoOptions); SHA1_80 stays as a fallback for other clients
SRTP_PROFILE = b"SRTP_AEAD_AES_128_GCM:SRTP_AES128_CM_SHA1_80"
TAG_LEN = 10
GCM_TAG_LEN = 16
# What we tell every video sender it may send (RTCP REMB).  An SFU has no congestion estimate of its own; without any
# feedback a WebRTC sender stays on its start bitrate, i.e. a blurry ~160p picture.
VIDEO_BITRATE = int(os.getenv("VELKRYN_GROUPCALL_VIDEO_BITRATE", "2500000"))
REMB_INTERVAL = 1.0
TWCC_INTERVAL = 0.1            # transport-wide congestion control feedback period
TWCC_EXT_ID = 3                # RTP header extension id we assign to transport-wide-cc in the join answer
TWCC_URI = "http://www.ietf.org/id/draft-holmer-rmcat-transport-wide-cc-extensions-01"
CACHE_PACKETS = 768           # per video SSRC: what a NACK from a receiver can still be answered with
NACK_MAX_GAP = 128            # largest hole in a sender's sequence numbers that we ask it to resend
# Picture height per video until the client sent constraints: 0 = by the number of videos in the call (1: 720, up to 4: 360,
# more: 180 - what a grid shows); a number fixes it.
DEFAULT_MAX_HEIGHT = int(os.getenv("VELKRYN_GROUPCALL_DEFAULT_HEIGHT", "0"))
DOMINANT_SPEAKER = os.getenv("VELKRYN_GROUPCALL_DOMINANT", "1") != "0"
AUDIO_LEVEL_EXT_ID = 1
ABS_SEND_EXT_ID = 2            # abs-send-time (the SFU writes its own send time for every receiver)
ORIENTATION_EXT_ID = 13        # urn:3gpp:video-orientation (a property of the sender's picture: passed on as it is)
ABS_SEND_URI = "http://www.webrtc.org/experiments/rtp-hdrext/abs-send-time"
# The header extensions of the join answer.  Anything else a sender puts into its RTP header (mid, rid, repaired-rid, playout
# delay ...) refers to the sender's own state and would mean something else to a receiver: it is removed.  The AV1 Dependency
# Descriptor is kept: its frame number is rewritten on layer switches (simulcast.py).  abs-send-time and transport-wide-cc
# are guaranteed on every forwarded packet (the SFU fills them per receiver).
DD_EXT_ID = sim.DD_EXT_ID      # AV1 Dependency Descriptor (frame number rewritten per receiver on layer switches)
DEPENDENCY_DESCRIPTOR = os.getenv("VELKRYN_GROUPCALL_DD", "1") != "0"
SFU_EXTS = frozenset({AUDIO_LEVEL_EXT_ID, ABS_SEND_EXT_ID, TWCC_EXT_ID, ORIENTATION_EXT_ID}
                     | ({DD_EXT_ID} if DEPENDENCY_DESCRIPTOR else set()))
ENSURED_EXTS = {ABS_SEND_EXT_ID: 3, TWCC_EXT_ID: 2}
SSLTCP = os.getenv("VELKRYN_GROUPCALL_SSLTCP", "1") != "0"   # announce the ssltcp candidates (the listener always understands it)
# libwebrtc's "pseudo-TLS" (AsyncSSLSocket): a fixed 72-byte SSLv2-style ClientHello, answered with a fixed 79-byte ServerHello;
# afterwards the same RFC 4571 framing as plain ICE-TCP.  No encryption (DTLS-SRTP inside is the security); it only lets the
# connection pass for TLS through proxies and firewalls that inspect the first bytes.
SSL_CLIENT_HELLO = bytes([
    0x80, 0x46, 0x01, 0x03, 0x01, 0x00, 0x2d, 0x00, 0x00, 0x00, 0x10,
    0x01, 0x00, 0x80, 0x03, 0x00, 0x80, 0x07, 0x00, 0xc0, 0x06, 0x00, 0x40, 0x02, 0x00, 0x80, 0x04, 0x00, 0x80,
    0x00, 0x00, 0x04, 0x00, 0xfe, 0xff, 0x00, 0x00, 0x0a, 0x00, 0xfe, 0xfe, 0x00, 0x00, 0x09, 0x00, 0x00, 0x64,
    0x00, 0x00, 0x62, 0x00, 0x00, 0x03, 0x00, 0x00, 0x06,
    0x1f, 0x17, 0x0c, 0xa6, 0x2f, 0x00, 0x78, 0xfc, 0x46, 0x55, 0x2e, 0xb1, 0x83, 0x39, 0xf1, 0xea])
SSL_SERVER_HELLO = bytes([
    0x16, 0x03, 0x01, 0x00, 0x4a, 0x02, 0x00, 0x00, 0x46, 0x03, 0x01,
    0x42, 0x85, 0x45, 0xa7, 0x27, 0xa9, 0x5d, 0xa0, 0xb3, 0xc5, 0xe7, 0x53, 0xda, 0x48, 0x2b, 0x3f,
    0xc6, 0x5a, 0xca, 0x89, 0xc1, 0x58, 0x52, 0xa1, 0x78, 0x3c, 0x5b, 0x17, 0x46, 0x00, 0x85, 0x3f,
    0x20,
    0x0e, 0xd3, 0x06, 0x72, 0x5b, 0x5b, 0x1b, 0x5f, 0x15, 0xac, 0x13, 0xf9, 0x88, 0x53, 0x9d, 0x9b,
    0xe8, 0x3d, 0x7b, 0x0c, 0x30, 0x32, 0x6e, 0x38, 0x4d, 0xa2, 0x75, 0x57, 0x41, 0x6c, 0x34, 0x5c,
    0x00, 0x04, 0x00])
RTX_PT = {101: 100}                # RTX payload type -> the payload type it repeats (as in the join answer)
RR_INTERVAL = 1.0
SENDER_CONSTRAINT_EVERY = 1.0
A_PRIORITY, A_USE_CANDIDATE, A_ICE_CONTROLLED, A_ICE_CONTROLLING = 0x0024, 0x0025, 0x8029, 0x802A


# --------------------------------------------------------------------------
# SRTP (RFC 3711), AES_CM_128_HMAC_SHA1_80
# --------------------------------------------------------------------------

def _aes_ctr(key: bytes, iv: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor().update(data)


def kdf(master_key: bytes, master_salt: bytes, label: int, n: int) -> bytes:
    """Session key derivation with key_derivation_rate = 0 (RFC 3711, 4.3)."""
    x = int.from_bytes(master_salt, "big") ^ (label << 48)
    return _aes_ctr(master_key, (x << 16).to_bytes(16, "big"), b"\0" * n)


rtp_ext_pos = sim.ext_pos


def rtp_ext(pkt: bytes, ext_id: int) -> bytes | None:
    """Payload of one RTP header extension element."""
    pos = rtp_ext_pos(pkt, ext_id)
    return None if pos is None else pkt[pos[0]:pos[0] + pos[1]]


def normalize_ext(pkt: bytes) -> bytes | None:
    """The packet with a header extension block that means the same to every receiver (RFC 8285 one-byte form): only the
    elements of SFU_EXTS survive, abs-send-time and transport-wide-cc are there (zero placeholders when the sender did not
    send them), sorted by id.  An untouched packet is returned as it is.  None: the extension block is malformed."""
    if len(pkt) < 12:
        return None
    h = 12 + 4 * (pkt[0] & 0x0F)
    elems, i, prof = [], 0, 0xBEDE
    if pkt[0] & 0x10:
        if len(pkt) < h + 4:
            return None
        prof, words = struct.unpack_from(">HH", pkt, h)
        end = h + 4 + 4 * words
        if end > len(pkt):
            return None
        body = pkt[h + 4:end]
        if prof == 0xBEDE:
            while i < len(body):
                b = body[i]
                if b == 0:
                    i += 1
                    continue
                eid, ln = b >> 4, (b & 0x0F) + 1
                if eid == 15:
                    break
                if i + 1 + ln > len(body):
                    return None
                elems.append((eid, body[i + 1:i + 1 + ln]))
                i += 1 + ln
        elif prof & 0xFFF0 == 0x1000:
            while i + 2 <= len(body):
                eid = body[i]
                if eid == 0:
                    i += 1
                    continue
                ln = body[i + 1]
                if i + 2 + ln > len(body):
                    return None
                elems.append((eid, body[i + 2:i + 2 + ln]))
                i += 2 + ln
        # (an extension block of any other profile, RFC 3550 5.3.1, is of no use to anybody: dropped)
        tail = pkt[end:]
    else:
        tail = pkt[h:]
    kept: dict[int, bytes] = {}
    for eid, data in elems:
        if eid in SFU_EXTS and eid not in kept and 0 < len(data) <= 255:
            kept[eid] = data
    for eid, ln in ENSURED_EXTS.items():
        if len(kept.get(eid, b"")) != ln:
            kept[eid] = b"\0" * ln
    if prof == 0xBEDE and pkt[0] & 0x10 and len(kept) == len(elems) and all(e in kept and kept[e] == d for e, d in elems) \
            and [e for e, _ in elems] == sorted(kept):
        return pkt                                            # already what we would build
    two = any(len(d) > 16 for d in kept.values())              # (a dependency descriptor with a structure: two-byte form)
    if two:
        body = b"".join(bytes([eid, len(kept[eid])]) + kept[eid] for eid in sorted(kept))
    else:
        body = b"".join(bytes([(eid << 4) | (len(kept[eid]) - 1)]) + kept[eid] for eid in sorted(kept))
    body += b"\0" * (-len(body) % 4)
    return bytes([pkt[0] | 0x10]) + pkt[1:h] + struct.pack(">HH", 0x1000 if two else 0xBEDE, len(body) // 4) + body + tail


def rtp_header_len(p: bytes) -> int | None:
    if len(p) < 12 or p[0] >> 6 != 2:
        return None
    n = 12 + 4 * (p[0] & 0x0F)
    if p[0] & 0x10:
        if len(p) < n + 4:
            return None
        n += 4 + 4 * struct.unpack_from(">H", p, n + 2)[0]
    return n if n <= len(p) else None


class SrtpContext:
    """One direction of one SRTP/SRTCP session.

    ``gcm=False``: AES_CM_128_HMAC_SHA1_80 (RFC 3711).  ``gcm=True``: AEAD_AES_128_GCM (RFC 7714) - the only suite
    tgcalls accepts (it switches SHA1_80 off in ``GroupNetworkManager::getDefaulCryptoOptions``)."""

    def __init__(self, master_key: bytes, master_salt: bytes, gcm: bool = False):
        self.gcm = gcm
        salt = master_salt + b"\0\0" if gcm else master_salt       # 96-bit GCM salt is used as a left-aligned 112-bit one
        sl = 12 if gcm else 14
        self.k_e = kdf(master_key, salt, 0x00, 16)
        self.k_a = None if gcm else kdf(master_key, salt, 0x01, 20)
        self.k_s = kdf(master_key, salt, 0x02, sl)
        self.c_e = kdf(master_key, salt, 0x03, 16)
        self.c_a = None if gcm else kdf(master_key, salt, 0x04, 20)
        self.c_s = kdf(master_key, salt, 0x05, sl)
        if gcm:
            self._gcm_rtp, self._gcm_rtcp = AESGCM(self.k_e), AESGCM(self.c_e)
        self.tag_len = GCM_TAG_LEN if gcm else TAG_LEN
        self.rx: dict[int, list] = {}          # ssrc -> [roc, highest seq]
        self.srtcp_index = 0

    def _iv(self, salt: bytes, ssrc: int, index: int) -> bytes:
        return ((int.from_bytes(salt, "big") << 16) ^ (ssrc << 64) ^ (index << 16)).to_bytes(16, "big")

    def _giv(self, salt: bytes, ssrc: int, index: int) -> bytes:
        """RFC 7714 IV: salt XOR (0x0000 || SSRC || ROC||SEQ  (RTP)  /  0x0000 || SSRC || 0x0000 || SRTCP index (RTCP))."""
        return (int.from_bytes(salt, "big") ^ (ssrc << 48) ^ index).to_bytes(12, "big")

    # ----- RTP -----
    def protect(self, pkt: bytes, roc: int) -> bytes | None:
        h = rtp_header_len(pkt)
        if h is None:
            return None
        seq, = struct.unpack_from(">H", pkt, 2)
        ssrc, = struct.unpack_from(">I", pkt, 8)
        if self.gcm:
            return pkt[:h] + self._gcm_rtp.encrypt(self._giv(self.k_s, ssrc, (roc << 16) | seq), pkt[h:], pkt[:h])
        enc = pkt[:h] + _aes_ctr(self.k_e, self._iv(self.k_s, ssrc, (roc << 16) | seq), pkt[h:])
        return enc + hmac.new(self.k_a, enc + struct.pack(">I", roc), hashlib.sha1).digest()[:TAG_LEN]

    def unprotect(self, pkt: bytes):
        """-> (plain RTP packet, roc) or None (bad / not RTP / forged)."""
        tl = self.tag_len
        if len(pkt) < 12 + tl:
            return None
        h = rtp_header_len(pkt if self.gcm else pkt[:-tl])
        if h is None:
            return None
        seq, = struct.unpack_from(">H", pkt, 2)
        ssrc, = struct.unpack_from(">I", pkt, 8)
        st = self.rx.get(ssrc)
        if st is None:
            roc = 0
        else:
            roc, s_l = st
            if s_l < 32768:
                if seq - s_l > 32768:
                    roc = max(0, roc - 1)
            elif s_l - 32768 > seq:
                roc += 1
        if self.gcm:
            try:
                plain = pkt[:h] + self._gcm_rtp.decrypt(self._giv(self.k_s, ssrc, (roc << 16) | seq), pkt[h:], pkt[:h])
            except InvalidTag:
                return None
        else:
            body, tag = pkt[:-tl], pkt[-tl:]
            want = hmac.new(self.k_a, body + struct.pack(">I", roc), hashlib.sha1).digest()[:TAG_LEN]
            if not hmac.compare_digest(want, tag):
                return None
            plain = body[:h] + _aes_ctr(self.k_e, self._iv(self.k_s, ssrc, (roc << 16) | seq), body[h:])
        if st is None:
            self.rx[ssrc] = [roc, seq]
        elif roc > st[0] or (roc == st[0] and seq > st[1]):
            self.rx[ssrc] = [roc, seq]
        return plain, roc

    # ----- RTCP -----
    def protect_rtcp(self, pkt: bytes) -> bytes:
        ssrc, = struct.unpack_from(">I", pkt, 4)
        self.srtcp_index = (self.srtcp_index + 1) & 0x7FFFFFFF
        trailer = struct.pack(">I", 0x80000000 | self.srtcp_index)
        if self.gcm:      # header | ciphertext | tag | E+index ; AAD = header || E+index
            return pkt[:8] + self._gcm_rtcp.encrypt(self._giv(self.c_s, ssrc, self.srtcp_index), pkt[8:],
                                                    pkt[:8] + trailer) + trailer
        enc = pkt[:8] + _aes_ctr(self.c_e, self._iv(self.c_s, ssrc, self.srtcp_index), pkt[8:]) + trailer
        return enc + hmac.new(self.c_a, enc, hashlib.sha1).digest()[:TAG_LEN]

    def unprotect_rtcp(self, pkt: bytes) -> bytes | None:
        if self.gcm:
            if len(pkt) < 8 + GCM_TAG_LEN + 4:
                return None
            trailer, = struct.unpack(">I", pkt[-4:])
            index, ssrc = trailer & 0x7FFFFFFF, struct.unpack_from(">I", pkt, 4)[0]
            iv = self._giv(self.c_s, ssrc, index)
            try:
                if trailer >> 31:
                    return pkt[:8] + self._gcm_rtcp.decrypt(iv, pkt[8:-4], pkt[:8] + pkt[-4:])
                self._gcm_rtcp.decrypt(iv, pkt[-4 - GCM_TAG_LEN:-4], pkt[:-4 - GCM_TAG_LEN] + pkt[-4:])
                return pkt[:-4 - GCM_TAG_LEN]
            except InvalidTag:
                return None
        if len(pkt) < 8 + 4 + TAG_LEN:
            return None
        body, tag = pkt[:-TAG_LEN], pkt[-TAG_LEN:]
        if not hmac.compare_digest(hmac.new(self.c_a, body, hashlib.sha1).digest()[:TAG_LEN], tag):
            return None
        word, = struct.unpack(">I", body[-4:])
        index, payload = word & 0x7FFFFFFF, body[8:-4]
        ssrc, = struct.unpack_from(">I", body, 4)
        if word >> 31:
            payload = _aes_ctr(self.c_e, self._iv(self.c_s, ssrc, index), payload)
        return body[:8] + payload


# --------------------------------------------------------------------------
# DTLS through libssl (memory BIOs)
# --------------------------------------------------------------------------

_P = ctypes.c_void_p
_ssl = _crypto = None
_VERIFY_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
_accept_any = _VERIFY_CB(lambda ok, ctx: 1)       # the certificate is checked against the fingerprint instead


def _libs():
    global _ssl, _crypto
    if _ssl is None:
        s = ctypes.util.find_library("ssl") or "libssl.so.3"
        c = ctypes.util.find_library("crypto") or "libcrypto.so.3"
        _ssl, _crypto = ctypes.CDLL(s), ctypes.CDLL(c)

        def sig(lib, name, res, *args):
            f = getattr(lib, name)
            f.restype, f.argtypes = res, list(args)
        I, L = ctypes.c_int, ctypes.c_long
        sig(_ssl, "DTLS_client_method", _P)
        sig(_ssl, "DTLS_server_method", _P)
        sig(_ssl, "SSL_CTX_new", _P, _P)
        sig(_ssl, "SSL_CTX_free", None, _P)
        sig(_ssl, "SSL_CTX_ctrl", L, _P, I, L, _P)
        sig(_ssl, "SSL_CTX_use_certificate_ASN1", I, _P, I, ctypes.c_char_p)
        sig(_ssl, "SSL_CTX_use_PrivateKey_ASN1", I, I, _P, ctypes.c_char_p, L)
        sig(_ssl, "SSL_CTX_set_tlsext_use_srtp", I, _P, ctypes.c_char_p)
        sig(_ssl, "SSL_CTX_set_verify", None, _P, I, _VERIFY_CB)
        sig(_ssl, "SSL_new", _P, _P)
        sig(_ssl, "SSL_free", None, _P)
        sig(_ssl, "SSL_set_bio", None, _P, _P, _P)
        sig(_ssl, "SSL_set_options", ctypes.c_uint64, _P, ctypes.c_uint64)
        sig(_ssl, "SSL_set_connect_state", None, _P)
        sig(_ssl, "SSL_set_accept_state", None, _P)
        sig(_ssl, "SSL_do_handshake", I, _P)
        sig(_ssl, "SSL_get_error", I, _P, I)
        sig(_ssl, "SSL_read", I, _P, ctypes.c_char_p, I)
        sig(_ssl, "SSL_write", I, _P, ctypes.c_char_p, I)
        sig(_ssl, "SSL_ctrl", L, _P, I, L, _P)
        sig(_ssl, "SSL_is_init_finished", I, _P)
        sig(_ssl, "SSL_get1_peer_certificate", _P, _P)
        sig(_ssl, "SSL_export_keying_material", I, _P, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
            ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t, I)
        sig(_ssl, "SSL_shutdown", I, _P)
        sig(_ssl, "SSL_get_selected_srtp_profile", _P, _P)
        sig(_crypto, "BIO_s_mem", _P)
        sig(_crypto, "BIO_new", _P, _P)
        sig(_crypto, "BIO_write", I, _P, ctypes.c_char_p, I)
        sig(_crypto, "BIO_read", I, _P, ctypes.c_char_p, I)
        sig(_crypto, "BIO_ctrl", L, _P, I, L, _P)
        sig(_crypto, "i2d_X509", I, _P, ctypes.POINTER(ctypes.c_char_p))
        sig(_crypto, "X509_free", None, _P)
    return _ssl, _crypto


_CTRL_SET_MTU, _CTRL_SET_MIN, _CTRL_SET_MAX, _CTRL_HANDLE_TIMEOUT = 17, 123, 124, 74
_CTRL_OPTIONS = 32
_DTLS12 = 0xFEFD
_SSL_ERR_WANT_READ, _SSL_ERR_WANT_WRITE = 2, 3
_EVP_PKEY_EC = 408
_CTX_CACHE: dict = {}
_CERT: tuple | None = None


def make_certificate() -> tuple[bytes, bytes, str]:
    """Self-signed ECDSA P-256 certificate -> (cert DER, private key DER, 'AA:BB:..' SHA-256 fingerprint)."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "velkryn-sfu")])
    now = time.time()
    import datetime as dt
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(dt.datetime.fromtimestamp(now - 3600, dt.timezone.utc))
            .not_valid_after(dt.datetime.fromtimestamp(now + 3650 * 86400, dt.timezone.utc))
            .sign(key, hashes.SHA256()))
    der = cert.public_bytes(serialization.Encoding.DER)
    kder = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption())
    return der, kder, fingerprint_of(der)


def fingerprint_of(der: bytes) -> str:
    return ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())


def _ctx(server: bool, cert: tuple[bytes, bytes, str]):
    key = (server, cert[2])
    if key in _CTX_CACHE:
        return _CTX_CACHE[key]
    ssl, _ = _libs()
    ctx = ssl.SSL_CTX_new(ssl.DTLS_server_method() if server else ssl.DTLS_client_method())
    if not ctx:
        raise RuntimeError("SSL_CTX_new failed")
    ssl.SSL_CTX_ctrl(ctx, _CTRL_SET_MIN, _DTLS12, None)
    ssl.SSL_CTX_ctrl(ctx, _CTRL_SET_MAX, _DTLS12, None)
    if ssl.SSL_CTX_use_certificate_ASN1(ctx, len(cert[0]), cert[0]) != 1 or \
            ssl.SSL_CTX_use_PrivateKey_ASN1(_EVP_PKEY_EC, ctx, cert[1], len(cert[1])) != 1:
        raise RuntimeError("loading the DTLS certificate failed")
    if ssl.SSL_CTX_set_tlsext_use_srtp(ctx, SRTP_PROFILE) != 0:
        raise RuntimeError("SRTP profile rejected")
    ssl.SSL_CTX_set_verify(ctx, 3 if server else 1, _accept_any)       # PEER (+FAIL_IF_NO_PEER_CERT for the server)
    _CTX_CACHE[key] = ctx
    return ctx


def our_certificate() -> tuple[bytes, bytes, str]:
    global _CERT
    if _CERT is None:
        _CERT = make_certificate()
    return _CERT


class Dtls:
    """One DTLS 1.2 endpoint driven by datagrams.  ``send(bytes)`` is called for every datagram to transmit;
    ``on_keys(SrtpContext out, SrtpContext in)`` once the handshake finished and the peer certificate matched."""

    def __init__(self, server: bool, cert, peer_fingerprint: str | None, send, on_keys=None, on_data=None):
        ssl, crypto = _libs()
        self.ssl_lib, self.crypto = ssl, crypto
        self.server, self.send, self.on_keys, self.on_data = server, send, on_keys, on_data
        self.peer_fp = peer_fingerprint.upper() if peer_fingerprint else None
        self.ssl = ssl.SSL_new(_ctx(server, cert))
        self.rbio, self.wbio = crypto.BIO_new(crypto.BIO_s_mem()), crypto.BIO_new(crypto.BIO_s_mem())
        ssl.SSL_set_bio(self.ssl, self.rbio, self.wbio)             # the SSL object owns both BIOs now
        ssl.SSL_ctrl(self.ssl, _CTRL_SET_MTU, MTU, None)
        ssl.SSL_set_options(self.ssl, 0x1000)                         # SSL_OP_NO_QUERY_MTU: a memory BIO has no MTU
        (ssl.SSL_set_accept_state if server else ssl.SSL_set_connect_state)(self.ssl)
        self.done = False
        self.failed = False
        self.keyed = False
        self.profile = None
        self.started = time.monotonic()

    def start(self):
        self._pump()

    def feed(self, data: bytes):
        if self.failed or self.ssl is None:
            return
        self.crypto.BIO_write(self.rbio, data, len(data))
        self._pump()

    def timeout(self):
        if self.ssl is not None and not self.done:
            self.ssl_lib.SSL_ctrl(self.ssl, _CTRL_HANDLE_TIMEOUT, 0, None)
            self._flush()

    def _flush(self):
        pending = self.crypto.BIO_ctrl(self.wbio, 10, 0, None)       # BIO_CTRL_PENDING
        if pending <= 0:
            return
        buf = ctypes.create_string_buffer(pending)
        n = self.crypto.BIO_read(self.wbio, buf, pending)
        data = buf.raw[:max(n, 0)]
        # split into DTLS records (13-byte header, length in the last two bytes) and pack them into datagrams
        out, cur, i = [], b"", 0
        while i + 13 <= len(data):
            rl = 13 + struct.unpack_from(">H", data, i + 11)[0]
            rec = data[i:i + rl]
            if cur and len(cur) + len(rec) > MTU:
                out.append(cur)
                cur = b""
            cur += rec
            i += rl
        if cur:
            out.append(cur)
        for d in out:
            self.send(d)

    def _pump(self):
        ssl = self.ssl_lib
        if self.ssl is None:
            return
        if not self.done:
            r = ssl.SSL_do_handshake(self.ssl)
            if r == 1:
                self.done = True
            else:
                err = ssl.SSL_get_error(self.ssl, r)
                if err not in (_SSL_ERR_WANT_READ, _SSL_ERR_WANT_WRITE):
                    self.failed = True
        else:
            self._read_app()
        self._flush()
        if self.done and not self.keyed and not self.failed:
            self._derive()
            if self.keyed:
                self._read_app()                                      # data that came in the same flight as the Finished
                self._flush()

    def _read_app(self):
        """Application data (the SCTP packets of the data channel) -> ``on_data``; alerts / close_notify end here too."""
        ssl = self.ssl_lib
        buf = ctypes.create_string_buffer(4096)
        while self.ssl is not None and not self.failed:
            r = ssl.SSL_read(self.ssl, buf, 4096)
            if r > 0:
                if self.on_data is not None:
                    try:
                        self.on_data(buf.raw[:r])
                    except Exception:
                        logger.exception("sfu: DTLS application data")
                continue
            if ssl.SSL_get_error(self.ssl, r) not in (_SSL_ERR_WANT_READ, _SSL_ERR_WANT_WRITE):
                self.failed = True
            break

    def write(self, data: bytes) -> bool:
        """Send application data (one datagram) through the established session."""
        if self.ssl is None or not self.done or self.failed or not data:
            return False
        r = self.ssl_lib.SSL_write(self.ssl, data, len(data))
        self._flush()
        return r > 0

    def _derive(self):
        ssl, crypto = self.ssl_lib, self.crypto
        x = ssl.SSL_get1_peer_certificate(self.ssl)
        if not x:
            self.failed = True
            return
        try:
            p = ctypes.c_char_p()
            n = crypto.i2d_X509(x, ctypes.byref(p))
            der = ctypes.string_at(p, n)
        finally:
            crypto.X509_free(x)
        if self.peer_fp and fingerprint_of(der) != self.peer_fp:
            logger.warning("sfu: DTLS peer certificate does not match the announced fingerprint")
            self.failed = True
            return
        prof = ssl.SSL_get_selected_srtp_profile(self.ssl)
        name = ctypes.cast(prof, ctypes.POINTER(ctypes.c_char_p))[0] if prof else None
        if name not in (b"SRTP_AEAD_AES_128_GCM", b"SRTP_AES128_CM_SHA1_80"):
            logger.warning("sfu: no usable SRTP profile negotiated ({n})", n=name)
            self.failed = True
            return
        gcm = name == b"SRTP_AEAD_AES_128_GCM"
        klen, slen = (16, 12) if gcm else (16, 14)
        total = 2 * (klen + slen)
        out = ctypes.create_string_buffer(total)
        label = b"EXTRACTOR-dtls_srtp"
        if ssl.SSL_export_keying_material(self.ssl, out, total, label, len(label), None, 0, 0) != 1:
            self.failed = True
            return
        k = out.raw                                                   # client key | server key | client salt | server salt
        ck, sk = k[:klen], k[klen:2 * klen]
        cs, ss = k[2 * klen:2 * klen + slen], k[2 * klen + slen:]
        # client-write keys protect what the DTLS client sends
        mine, theirs = ((sk, ss), (ck, cs)) if self.server else ((ck, cs), (sk, ss))
        self.keyed = True
        self.profile = name.decode()
        if self.on_keys:
            self.on_keys(SrtpContext(*mine, gcm=gcm), SrtpContext(*theirs, gcm=gcm))

    def close(self):
        if self.ssl is not None:
            self.ssl_lib.SSL_free(self.ssl)        # frees both BIOs too
            self.ssl = None


# --------------------------------------------------------------------------
# the SFU
# --------------------------------------------------------------------------

def _u32(v: int) -> int:
    return int(v) & 0xFFFFFFFF


def parse_fingerprints(params: dict) -> str | None:
    for f in params.get("fingerprints") or []:
        if isinstance(f, dict) and str(f.get("hash", "")).lower() == "sha-256" and f.get("fingerprint"):
            return str(f["fingerprint"]).upper()
    return None


def video_groups(params: dict) -> list:
    """The video ``ssrc-groups`` of a join payload.  tgcalls puts them next to ``ssrc`` at the top level; some clients
    nest them in a ``video`` object (``ssrc-groups`` / ``ssrc_groups`` / ``source_groups``) - accept both."""
    out = []
    nested = params.get("video")
    for holder in (params, nested if isinstance(nested, dict) else {}):
        for key in ("ssrc-groups", "ssrc_groups", "source_groups"):
            v = holder.get(key)
            if isinstance(v, list):
                out += [x for x in v if isinstance(x, dict)]
    return out


def collect_ssrcs(params: dict) -> set[int]:
    out = set()
    try:
        if params.get("ssrc") is not None:
            out.add(_u32(params["ssrc"]))
        for g in video_groups(params):
            for s in g.get("sources") or []:
                out.add(_u32(s))
    except (TypeError, ValueError, AttributeError):
        pass
    return out


def ssrc_known(o, s) -> bool:
    """Has receiver ``o`` been getting the (not yet layered) stream of ``s``?"""
    return s.sim is not None and s.sim.base in o.out_state


def payload_codecs(params: dict) -> dict[int, str]:
    """payload type -> codec for the video the client declares (``payload-types`` at the top level or in ``video``); the
    VP8 of our own answer is always known."""
    out = dict(sim.DEFAULT_CODECS)
    nested = params.get("video") if isinstance(params.get("video"), dict) else {}
    for holder in (params, nested):
        for pt in holder.get("payload-types") or []:
            try:
                name = str(pt.get("name", "")).lower().replace(".", "")
                name = {"hevc": "h265", "av1x": "av1"}.get(name, name)
                if name in sim.KNOWN_CODECS:
                    out[int(pt["id"])] = name
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    return out


def endpoint_of(params: dict, source: int) -> str:
    """The video endpoint id of a join payload - the same rule ``groupcalls._video_from_params`` announces it by."""
    nested = params.get("video") if isinstance(params.get("video"), dict) else {}
    return str(params.get("endpoint") or nested.get("endpoint") or f"v{source:08x}")[:64]


def _constraint(v) -> tuple[int, int | None] | None:
    """``{"minHeight": .., "maxHeight": ..}`` of a ReceiverVideoConstraints entry -> (min, max or None = unlimited)."""
    if not isinstance(v, dict):
        return None
    def num(*keys):
        for k in keys:
            try:
                if v.get(k) is not None:
                    return max(0, int(float(v[k])))
            except (TypeError, ValueError):
                pass
        return None
    mx = num("maxHeight", "maxFrameHeight", "idealHeight")
    mn = num("minHeight") or 0
    return mn, mx


class Constraints:
    """What a receiver asked for over the data channel (ReceiverVideoConstraints)."""

    def __init__(self):
        self.received = False
        self.default: tuple[int, int | None] | None = None
        self.per: dict[str, tuple[int, int | None]] = {}
        self.on_stage: set[str] = set()

    def update(self, msg: dict):
        self.received = True
        if "defaultConstraints" in msg or "constraints" in msg:
            self.default = _constraint(msg.get("defaultConstraints"))
            per = msg.get("constraints")
            self.per = {str(k): c for k, v in (per.items() if isinstance(per, dict) else ()) if (c := _constraint(v))}
        elif "maxFrameHeight" in msg:                                   # the old single-value form
            self.default = _constraint(msg)
        stage = msg.get("onStageEndpoints")
        self.on_stage = {str(x) for x in stage} if isinstance(stage, list) else set()


class Session:
    def __init__(self, call_id: int, user_id: int, presentation: bool, params: dict, source: int):
        self.call_id, self.user_id, self.presentation = call_id, user_id, presentation
        self.endpoint = endpoint_of(params, source)
        self.ufrag = secrets.token_hex(4)
        self.pwd = secrets.token_urlsafe(18)
        self.remote_ufrag = str(params.get("ufrag") or "")
        self.remote_pwd = str(params.get("pwd") or "")
        self.peer_controlling = False            # the client announced ICE-CONTROLLING: then it nominates, not we
        self.first_check = 0.0                   # when its first STUN request arrived
        self.check_tid = None                    # our own (nominating) connectivity check in flight
        self.check_sent = 0.0
        self.acked = False                       # the client answered our check
        self.peer_fp = parse_fingerprints(params)
        self.ssrcs = collect_ssrcs(params)
        self.audio_ssrc = None if presentation else _u32(source)
        rtx = set()
        for g in video_groups(params):
            srcs = [_u32(x) for x in (g.get("sources") or [])]
            if str(g.get("semantics", "")).upper() == "FID" and len(srcs) >= 2:
                rtx.add(srcs[1])
        self.video_ssrcs = self.ssrcs - rtx - {self.audio_ssrc}   # media SSRCs of the video (RTX ones excluded)
        self.codecs = payload_codecs(params)
        self.fid: dict[int, int] = {}                             # media ssrc -> its RTX ssrc
        for g in video_groups(params):
            hs = [_u32(x) for x in (g.get("sources") or [])]
            if str(g.get("semantics", "")).upper() == "FID" and len(hs) >= 2:
                self.fid[hs[0]] = hs[1]
        self.sim: sim.Source | None = None                        # simulcast: the SIM group (lowest layer first)
        self.svc_probe: sim.Source | None = None                  # a single video stream: watched for temporal / spatial layers
        self.svc = False                                          # ... and found to have them (self.sim is then that stream)
        self.rtx_of: dict[int, int] = {}                          # RTX ssrc -> media ssrc (simulcast senders only)
        for g in video_groups(params):
            srcs = [_u32(x) for x in (g.get("sources") or [])]
            if str(g.get("semantics", "")).upper() == "SIM" and len(srcs) >= 2 and self.sim is None:
                fid = {}
                for h in video_groups(params):
                    hs = [_u32(x) for x in (h.get("sources") or [])]
                    if str(h.get("semantics", "")).upper() == "FID" and len(hs) >= 2 and hs[0] in srcs:
                        fid[hs[0]] = hs[1]
                self.sim = sim.Source(srcs, fid, payload_codecs(params))
                self.rtx_of = {r: m for m, r in fid.items()}
        self.cache: dict[int, dict[int, tuple[bytes, int]]] = {}  # media ssrc -> {seq: (plain rtp, roc)}
        self.max_seq: dict[int, int] = {}                         # media ssrc -> highest sequence number seen
        self.max_ext: dict[int, int] = {}                         # media ssrc -> highest extended sequence number
        self.fwds: dict[Session, sim.Forwarder] = {}              # sender -> what WE (as receiver) get of its simulcast video
        self.constraints = Constraints()
        self.sent_ideal = 0                                       # SenderVideoConstraints idealHeight last sent to us
        self.sent_ideal_at = 0.0
        self.rx_stats: dict[int, rtcp.RxStats] = {}               # ssrc -> reception statistics (for our RR)
        self.sr_sent: dict[int, dict[int, float]] = {}            # our forwarded stream ssrc -> {ntp_mid: send time}
        self.rr_in: dict[int, dict] = {}                          # ssrc -> last report block this receiver sent about it
        self.rtt: dict[int, float] = {}                           # ssrc -> round-trip time (s) SFU <-> this receiver
        self.bwe = bwe.Estimator()                                # downlink estimate (transport-cc feedback of this receiver)
        self.tw_next = 0                                          # next transport-wide seq of OUR stream to this receiver
        self.tw_hist: dict[int, tuple[float, int]] = {}           # tw seq -> (send time, bytes)
        self.alloc: dict[Session, int] = {}                       # simulcast sender -> layer the bandwidth allows
        self.vrate = 0.0                                          # bit/s of this sender's (non-simulcast) video
        self.vbytes, self.vrate_t, self.video_seen = 0, 0.0, 0.0
        self.sctp: sctp_mod.Sctp | None = None
        self.dc_out = 0                                           # SCTP stream the data channel lives on
        self.dc_pending: list[bytes] = []
        self.dc_label = ""
        self.level = 0.0                                          # smoothed audio loudness (higher = louder)
        self.voice_at = 0.0
        self.last_nack = 0.0
        self.tw_arr: dict[int, int] = {}          # unwrapped transport-wide seq -> arrival time (microseconds)
        self.tw_hi: int | None = None             # highest unwrapped transport-wide seq seen
        self.tw_base: int | None = None           # first seq the next feedback packet starts with
        self.tw_fb = 0                            # feedback packet counter
        self.tw_media = 0                         # media SSRC to put into the feedback header
        self.addr = None
        self.addrs: set = set()                  # every source address that passed STUN auth (several networks)
        self.addr_seen = 0.0                     # last packet from the chosen address
        self.dtls: Dtls | None = None
        self.srtp_out: SrtpContext | None = None
        self.srtp_in: SrtpContext | None = None
        self.out_state: dict[int, int] = {}      # media ssrc -> ROC offset of the first packet we forwarded to this peer
        self.last = time.monotonic()
        self.bucket = [PACKET_BURST, time.monotonic()]
        self.muted = False
        self.muted_check = 0.0
        self.task = None

    @property
    def ready(self) -> bool:
        return self.addr is not None and self.srtp_out is not None


class _Udp6(asyncio.DatagramProtocol):
    """The IPv6 UDP socket: same handling as IPv4, the address is kept as (ip, port)."""

    def __init__(self, sfu: "Sfu"):
        self.sfu, self.transport = sfu, None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.sfu.datagram_received(data, (addr[0], addr[1]))


class _Mux:
    """``Sfu.transport``: ``sendto(data, addr)`` goes out of the socket the address belongs to - UDP4, UDP6 or the TCP
    connection of a 3-tuple ``(ip, port, "tcp")`` (framed, RFC 4571)."""

    def __init__(self):
        self.udp4 = self.udp6 = None
        self.tcp: dict[tuple, asyncio.StreamWriter] = {}

    def sendto(self, data: bytes, addr):
        if len(addr) == 3:
            w = self.tcp.get(addr)
            if w is None or w.is_closing() or w.transport.get_write_buffer_size() > TCP_MAX_BUFFER:
                return
            w.write(struct.pack(">H", len(data)) + data)
            return
        t = self.udp6 if ":" in addr[0] else self.udp4
        if t is not None:
            t.sendto(data, addr)

    def get_extra_info(self, name, default=None):
        return self.udp4.get_extra_info(name, default) if self.udp4 is not None else default

    def close(self):
        for t in (self.udp4, self.udp6):
            if t is not None:
                t.close()
        for w in list(self.tcp.values()):
            w.close()
        self.tcp.clear()
        self.udp4 = self.udp6 = None


class Sfu(asyncio.DatagramProtocol):
    """UDP / TCP endpoint + media backend for groupcalls.set_media_backend()."""

    def __init__(self, public_ip: str, is_muted=None, port: int | None = None, on_datachannel=None,
                 public_ip6: str | None = None, tcp_port: int | None = None):
        self.public_ip = public_ip
        self.public_ip6 = PUBLIC_IP6 if public_ip6 is None else public_ip6
        self.tcp_port = (int(_TCP_ENV) if _TCP_ENV not in (None, "") else None) if tcp_port is None else tcp_port
        self.mux = _Mux()
        self.tcp_servers: list = []
        self.tcp_port_bound: int | None = None
        self._strikes: dict[tuple, int] = {}
        self.on_datachannel = on_datachannel      # (session, parsed JSON message) for messages the SFU itself does not handle
        self.dominant: dict[int, Session] = {}   # call id -> current dominant speaker
        self.port = UDP_PORT if port is None else port
        self.transport = None                      # the _Mux once started
        self.by_ufrag: dict[str, Session] = {}
        self.by_addr: dict[tuple, Session] = {}
        self.by_call: dict[int, set[Session]] = {}
        self.is_muted = is_muted            # (call_id, user_id) -> bool
        self.cert = our_certificate()
        self._starting = None

    # ----- lifecycle -----
    async def start(self, host: str = "0.0.0.0"):
        if self.transport is not None:
            return
        if self._starting is None:
            async def go():
                loop = asyncio.get_running_loop()
                await loop.create_datagram_endpoint(lambda: self, local_addr=(host, self.port))
                self.port = self.mux.udp4.get_extra_info("sockname")[1]
                if IPV6 and ":" not in host:
                    await self._start_v6(loop)
                tcp = self.port if self.tcp_port is None else self.tcp_port
                if tcp:
                    await self._start_tcp(host, tcp)
                self.transport = self.mux
                self._remb_task = asyncio.ensure_future(self._remb_loop())
                logger.success("Group call SFU on {h}:{p}/udp{v6}{tcp}", h=host, p=self.port,
                               v6=" + IPv6" if self.mux.udp6 else "",
                               tcp=f" + {self.tcp_port_bound}/tcp" if self.tcp_servers else "")
            self._starting = asyncio.ensure_future(go())
        await self._starting

    def connection_made(self, transport):
        self.mux.udp4 = transport

    async def _start_v6(self, loop):
        import socket
        try:
            sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.setblocking(False)
            sock.bind(("::", self.port))
            _, proto = await loop.create_datagram_endpoint(lambda: _Udp6(self), sock=sock)
            self.mux.udp6 = proto.transport
        except OSError as e:
            logger.debug("sfu: no IPv6 UDP socket ({e})", e=e)

    async def _start_tcp(self, host: str, port: int):
        for h in ([host] if ":" in host else [host, "::"] if IPV6 else [host]):
            try:
                srv = await asyncio.start_server(self._tcp_conn, h, port if self.tcp_port_bound is None else self.tcp_port_bound)
            except OSError as e:
                if self.tcp_port_bound is None and port:
                    try:                                       # the number is taken: any port will do, the answer says which
                        srv = await asyncio.start_server(self._tcp_conn, h, 0)
                    except OSError:
                        logger.warning("sfu: no ICE-TCP listener on {h}:{p} ({e})", h=h, p=port, e=e)
                        continue
                else:
                    logger.debug("sfu: no ICE-TCP listener on {h} ({e})", h=h, e=e)
                    continue
            self.tcp_servers.append(srv)
            if self.tcp_port_bound is None:
                self.tcp_port_bound = srv.sockets[0].getsockname()[1]

    async def _tcp_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        """One ICE-TCP connection: RFC 4571 frames (2-byte length + packet), each handled like a datagram."""
        peer = writer.get_extra_info("peername")
        ip = peer[0]
        addr = (ip, peer[1], "tcp")
        if len(self.mux.tcp) >= TCP_MAX_TOTAL or sum(1 for a in self.mux.tcp if a[0] == ip) >= TCP_MAX_PER_IP:
            writer.close()
            return
        self.mux.tcp[addr] = writer
        try:
            nodelay = writer.get_extra_info("socket")
            if nodelay is not None:
                import socket
                nodelay.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        try:
            first = True
            while True:
                head = await asyncio.wait_for(reader.readexactly(2), TCP_IDLE if addr in self.by_addr else TCP_FIRST)
                if first and head == SSL_CLIENT_HELLO[:2]:       # pseudo-TLS (ssltcp): fixed hello, fixed answer, then frames
                    rest = await asyncio.wait_for(reader.readexactly(len(SSL_CLIENT_HELLO) - 2), TCP_FIRST)
                    if head + rest != SSL_CLIENT_HELLO:
                        break
                    writer.write(SSL_SERVER_HELLO)
                    first = False
                    continue
                first = False
                n, = struct.unpack(">H", head)
                if n == 0 or n > MAX_PACKET:
                    break
                body = await asyncio.wait_for(reader.readexactly(n), TCP_FIRST)
                self.datagram_received(body, addr)
                if addr not in self.by_addr:                        # not (yet) a known ICE peer: only STUN may come
                    if body[0] >= 4 or self.tcp_strikes(addr) >= 3:
                        break
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("sfu: tcp connection {a}", a=addr)
        finally:
            self._tcp_closed(addr)
            writer.close()

    def tcp_strikes(self, addr) -> int:
        self._strikes[addr] = self._strikes.get(addr, 0) + 1
        return self._strikes[addr]

    def _tcp_closed(self, addr):
        self.mux.tcp.pop(addr, None)
        self._strikes.pop(addr, None)
        s = self.by_addr.pop(addr, None)
        if s is not None:
            s.addrs.discard(addr)
            if s.addr == addr:                                    # the pair is gone: the next ICE check chooses again
                s.addr, s.acked = None, False

    def close(self):
        t = getattr(self, "_remb_task", None)
        if t is not None:
            t.cancel()
        for s in list(self.by_ufrag.values()):
            self._drop(s)
        for srv in self.tcp_servers:
            srv.close()
        self.tcp_servers.clear()
        self.mux.close()
        self.transport = None

    # ----- backend interface (groupcalls.set_media_backend) -----
    async def join(self, call: dict, participant: dict, params: dict, presentation: bool = False) -> dict:
        await self.start()
        for old in [s for s in self.by_call.get(call["id"], ()) if s.user_id == participant["user_id"]
                    and s.presentation == presentation]:
            self._drop(old)
        s = Session(call["id"], participant["user_id"], presentation, params, participant["source"])
        self.by_ufrag[s.ufrag] = s
        self.by_call.setdefault(call["id"], set()).add(s)
        return self.answer(s)

    async def leave(self, call: dict, participant: dict):
        only_pres = bool(participant.get("_presentation"))
        for s in list(self.by_call.get(call["id"], ())):
            if s.user_id == participant["user_id"] and (not only_pres or s.presentation):
                self._drop(s)

    def candidates(self) -> list[dict]:
        """What the client may connect to: UDP (v4 / v6) and ICE-TCP passive (RFC 6544), best first."""
        out = []
        v4 = self.public_ip if self.public_ip and ":" not in self.public_ip else None
        v6 = self.public_ip6 or (self.public_ip if self.public_ip and ":" in self.public_ip else None)
        tcp = self.tcp_port_bound if self.tcp_servers else None

        def add(ip, proto, port, fid, prio, net, tcptype=None):
            c = {"generation": "0", "component": "1", "protocol": proto, "port": str(port), "ip": ip, "foundation": fid,
                 "id": "velkryn" if fid == "1" else f"velkryn-{fid}", "priority": str(prio), "type": "host", "network": net}
            if tcptype:
                c["tcptype"] = c["tcpType"] = tcptype
            out.append(c)
        if v4:
            add(v4, "udp", self.port, "1", 2130706431, "1")
        if v6 and (self.mux.udp6 is not None or not v4):
            add(v6, "udp", self.port, "2", 2130706175, "2")
        if tcp:
            if v4:
                add(v4, "tcp", tcp, "3", 1694498815, "1", "passive")
            if v6:
                add(v6, "tcp", tcp, "4", 1694498559, "2", "passive")
            if SSLTCP:                                           # same listener: the first bytes tell plain from pseudo-TLS
                if v4:
                    add(v4, "ssltcp", tcp, "5", 1677721855, "1", "passive")
                if v6:
                    add(v6, "ssltcp", tcp, "6", 1677721599, "2", "passive")
        return out

    def answer(self, s: Session) -> dict:
        return {
            "transport": {
                "ufrag": s.ufrag, "pwd": s.pwd,
                "fingerprints": [{"hash": "sha-256", "setup": "active", "fingerprint": self.cert[2]}],
                "candidates": self.candidates(),
            },
            "audio": {
                "payload-types": [{"id": 111, "name": "opus", "clockrate": 48000, "channels": 2,
                                   "parameters": {"minptime": "10", "useinbandfec": "1"}, "rtcp-fbs": [{"type": "transport-cc"}]}],
                "rtp-hdrexts": [{"id": AUDIO_LEVEL_EXT_ID, "uri": "urn:ietf:params:rtp-hdrext:ssrc-audio-level"},
                                {"id": ABS_SEND_EXT_ID, "uri": ABS_SEND_URI},
                                {"id": TWCC_EXT_ID, "uri": TWCC_URI}],
            },
            "video": {
                "payload-types": [
                    {"id": 100, "name": "VP8", "clockrate": 90000, "parameters": {},
                     "rtcp-fbs": [{"type": "transport-cc"}, {"type": "goog-remb"}, {"type": "ccm", "subtype": "fir"}, {"type": "nack"},
                                  {"type": "nack", "subtype": "pli"}]},
                    {"id": 101, "name": "rtx", "clockrate": 90000, "parameters": {"apt": "100"}, "rtcp-fbs": []},
                ],
                "rtp-hdrexts": [{"id": ABS_SEND_EXT_ID, "uri": ABS_SEND_URI},
                                {"id": TWCC_EXT_ID, "uri": TWCC_URI},
                                {"id": ORIENTATION_EXT_ID, "uri": "urn:3gpp:video-orientation"}]
                               + ([{"id": DD_EXT_ID, "uri": sim.DD_URI}] if DEPENDENCY_DESCRIPTOR else []),
            },
        }

    def _drop(self, s: Session):
        self.by_ufrag.pop(s.ufrag, None)
        for a in list(s.addrs):
            if self.by_addr.get(a) is s:
                del self.by_addr[a]
        grp = self.by_call.get(s.call_id)
        if grp is not None:
            grp.discard(s)
            if not grp:
                del self.by_call[s.call_id]
        if s.task is not None:
            s.task.cancel()
        for o in self.by_call.get(s.call_id, ()):
            o.fwds.pop(s, None)
        if self.dominant.get(s.call_id) is s:
            del self.dominant[s.call_id]
        s.sctp = None
        if s.dtls is not None:
            s.dtls.close()
            s.dtls = None

    # ----- datagrams -----
    def datagram_received(self, data: bytes, addr):
        if not data or len(data) > MAX_PACKET:
            return
        b = data[0]
        try:
            if b < 4:
                self._stun(data, addr)
            elif 20 <= b <= 63:
                s = self.by_addr.get(addr)
                if s is not None and s.dtls is not None:
                    s.last = time.monotonic()
                    if s.addr == addr:
                        s.addr_seen = s.last
                    s.dtls.feed(data)
                    self._after_dtls(s)
            elif 128 <= b <= 191:
                s = self.by_addr.get(addr)
                if s is not None and s.srtp_in is not None:
                    if s.addr == addr:
                        s.addr_seen = time.monotonic()
                    self._media(s, data)
        except Exception:
            logger.exception("sfu datagram")

    def _stun(self, data: bytes, addr):
        m = stun.parse(data)
        if m is None or not stun.fingerprint_ok(data, m[2]):
            return
        if m[0] == stun.BINDING_OK:                          # the client answered our nominating check
            s = self.by_addr.get(addr)
            if s is not None and s.check_tid == m[1]:
                s.acked, s.check_tid = True, None
                s.last = s.addr_seen = time.monotonic()
                s.addr = addr                       # nominated: this pair answered, stay on it
                self._start_dtls(s)
            return
        if m[0] != stun.BINDING_REQ:
            return
        _, tid, attrs = m
        user = next((v for t, v, _ in attrs if t == stun.A_USERNAME), b"").decode("utf8", "replace")
        s = self.by_ufrag.get(user.split(":", 1)[0])
        if s is None or not stun.integrity_ok(data, attrs, s.pwd.encode()):
            return
        now = time.monotonic()
        s.last = now
        s.peer_controlling = any(t == A_ICE_CONTROLLING for t, _, _ in attrs)
        # a phone checks from several local addresses at once: remember all of them, but once one pair is nominated
        # (it answered our check) do not hop between them; move only when the chosen one has gone quiet
        self.by_addr[addr] = s
        s.addrs.add(addr)
        if s.addr is None or (s.addr != addr and (not s.acked or now - s.addr_seen > 5)):
            s.addr = addr
            s.acked = False
        if s.addr == addr:
            s.addr_seen = now
        self.transport.sendto(stun.build(stun.BINDING_OK, tid, [(stun.A_XOR_MAPPED, stun.xor_addr(addr[0], addr[1], tid))],
                                         key=s.pwd.encode()), addr)
        if not s.first_check:
            s.first_check = now
        # tgcalls is ICE-CONTROLLED (GroupNetworkManager::resetDtlsSrtpTransport) and treats us as a full agent, so it
        # waits for a nomination: send our own check with USE-CANDIDATE (a pure ICE-lite answer is never enough).
        if not s.acked and not s.peer_controlling and s.remote_pwd and now - s.check_sent > 0.2:
            self._send_check(s)
        if s.dtls is None and s.task is None:
            s.task = asyncio.ensure_future(self._dtls_timer(s))

    def _send_check(self, s: Session):
        s.check_tid, s.check_sent = os.urandom(12), time.monotonic()
        attrs = [(stun.A_USERNAME, f"{s.remote_ufrag}:{s.ufrag}".encode()),
                 (A_ICE_CONTROLLING, os.urandom(8)),
                 (A_PRIORITY, struct.pack(">I", 1862270975)),
                 (A_USE_CANDIDATE, b"")]
        self.transport.sendto(stun.build(stun.BINDING_REQ, s.check_tid, attrs, key=s.remote_pwd.encode()), s.addr)

    def _start_dtls(self, s: Session):
        """ICE reached us: now the DTLS handshake (we are the DTLS client - tgcalls is always the DTLS server)."""
        if s.dtls is not None or s.addr is None:
            return
        s.dtls = Dtls(False, self.cert, s.peer_fp, lambda d, s=s: self._send_to(s, d),
                      lambda out, inn, s=s: self._keys(s, out, inn),
                      on_data=lambda d, s=s: s.sctp.feed(d) if s.sctp is not None else None)
        s.dtls.start()

    def _send_to(self, s: Session, data: bytes):
        if self.transport is not None and s.addr is not None:
            self.transport.sendto(data, s.addr)

    def _keys(self, s: Session, out: SrtpContext, inn: SrtpContext):
        s.srtp_out, s.srtp_in = out, inn
        logger.info("sfu: DTLS-SRTP up for call {c} user {u}{p}", c=s.call_id, u=s.user_id,
                    p=" (presentation)" if s.presentation else "")
        # the SCTP data channel rides inside the DTLS session: wait a moment for the client's INIT, else open it ourselves
        s.sctp = sctp_mod.Sctp(lambda d, s=s: s.dtls.write(d) if s.dtls is not None else None,
                               lambda sid, ppid, data, s=s: self._dc_message(s, sid, ppid, data),
                               lambda st, s=s: self._sctp_state(s, st))
        s.sctp.start(0.5)
        # a new receiver needs keyframes of everybody's video (simulcast senders: of the layer it is going to get)
        for other in self.by_call.get(s.call_id, ()):
            if other is not s and other.user_id != s.user_id and other.sim is None:
                for ssrc in other.video_ssrcs:
                    self._request_keyframe(other, ssrc)
        self._send_remb(s)
        self._update_selection(s.call_id, time.monotonic())

    def _after_dtls(self, s: Session):
        if s.dtls is not None and s.dtls.failed:
            logger.warning("sfu: DTLS failed for call {c} user {u}", c=s.call_id, u=s.user_id)
            self._drop(s)

    async def _dtls_timer(self, s: Session):
        """Starts DTLS once the client acknowledged our check (its DtlsTransport drops a ClientHello that arrives before
        its ICE connection is writable), or after a short grace period for clients that never answer; then drives the
        handshake retransmissions."""
        try:
            while s.dtls is None:
                if s.addr is None:
                    return
                if s.acked or time.monotonic() - s.first_check > 0.6:
                    self._start_dtls(s)
                    break
                if not s.acked and not s.peer_controlling and s.remote_pwd and time.monotonic() - s.check_sent > 0.5:
                    self._send_check(s)
                await asyncio.sleep(0.05)
            while s.dtls is not None and not s.dtls.done and not s.dtls.failed:
                if time.monotonic() - s.dtls.started > HANDSHAKE_TIMEOUT:
                    logger.warning("sfu: DTLS handshake timed out (call {c} user {u})", c=s.call_id, u=s.user_id)
                    self._drop(s)
                    return
                await asyncio.sleep(0.25)
                if s.dtls is not None:
                    s.dtls.timeout()
        except asyncio.CancelledError:
            pass

    # ----- media -----
    def _allow(self, s: Session) -> bool:
        now = time.monotonic()
        b = s.bucket
        b[0] = min(PACKET_BURST, b[0] + (now - b[1]) * PACKET_RATE)
        b[1] = now
        if b[0] < 1:
            return False
        b[0] -= 1
        return True

    def _media(self, s: Session, data: bytes):
        now = s.last = time.monotonic()
        if not self._allow(s):
            return
        if 192 <= data[1] <= 223:                                # RTCP (RFC 5761 demux)
            plain = s.srtp_in.unprotect_rtcp(data)
            if plain is not None:
                self._rtcp(s, plain)
            return
        r = s.srtp_in.unprotect(data)
        if r is None:
            return
        pkt, roc = r
        ssrc, = struct.unpack_from(">I", pkt, 8)
        self._twcc_note(s, pkt, ssrc)
        if ssrc not in s.ssrcs:                                  # only what the participant announced
            return
        pkt = normalize_ext(pkt)                                 # (the sender's own twcc / audio level were read above)
        if pkt is None:
            return
        seq, ts = struct.unpack_from(">H", pkt, 2)[0], struct.unpack_from(">I", pkt, 4)[0]
        st = s.rx_stats.get(ssrc)
        if st is None:
            st = s.rx_stats[ssrc] = rtcp.RxStats(48000 if ssrc == s.audio_ssrc else 90000)
        st.update(seq, roc, ts, now)
        if ssrc == s.audio_ssrc:
            self._audio_level(s, pkt, now)
        if ssrc == s.audio_ssrc and self.is_muted is not None:
            if now - s.muted_check > 1:
                s.muted, s.muted_check = bool(self.is_muted(s.call_id, s.user_id)), now
            if s.muted:
                return
        if ssrc in s.rtx_of:                                     # simulcast: a retransmission of a layer -> the original
            un = self._unrtx(s, pkt, ssrc)
            if un is None:
                return
            pkt, roc = un
            ssrc = s.rtx_of[ssrc]
            seq = struct.unpack_from(">H", pkt, 2)[0]
        if ssrc in s.video_ssrcs:
            self._track_video(s, ssrc, seq, roc, pkt)
            s.video_seen = now
            if s.sim is None:
                self._svc_probe(s, ssrc, pkt, now)
            if s.sim is None:                                    # (simulcast layers keep their own rates)
                s.vbytes += len(pkt)
                if not s.vrate_t:
                    s.vrate_t = now
                elif now - s.vrate_t >= 1.0:
                    s.vrate = 0.5 * s.vrate + 0.5 * 8 * s.vbytes / (now - s.vrate_t)
                    s.vbytes, s.vrate_t = 0, now
        if s.sim is not None and ssrc in s.sim.index:
            self._forward_sim(s, ssrc, seq, roc, pkt, now)
            return
        for o in tuple(self.by_call.get(s.call_id, ())):
            if o.user_id == s.user_id or not o.ready:
                continue
            base = o.out_state.setdefault(ssrc, roc)             # the receiver starts counting at ROC 0
            self._send_media(o, pkt, max(0, roc - base), now)

    def _svc_probe(self, s: Session, ssrc: int, pkt: bytes, now: float):
        """A sender with ONE video stream may still send scalable video (temporal layers, spatial layers, an AV1 dependency
        structure).  The stream is watched; once it shows more than one layer it is handed to the layer machinery of
        simulcast.py, which then forwards each receiver only the frames of the layer it should get.  Receivers that are
        getting the stream take it over seamlessly (same numbering, no keyframe)."""
        if len(s.video_ssrcs) != 1 or ssrc not in s.video_ssrcs:
            return
        if s.svc_probe is None:
            s.svc_probe = sim.Source([ssrc], s.fid, s.codecs)
        s.svc_probe.note_packet(0, len(pkt), now, pkt)
        if s.svc_probe.count > 1:
            s.sim, s.svc = s.svc_probe, True
            s.rtx_of = {r: m for m, r in s.fid.items()}
            for o in tuple(self.by_call.get(s.call_id, ())):
                if o.user_id != s.user_id and o.ready:
                    o.fwds.pop(s, None)                           # (forwarders are made on demand, adopting the stream)

    def _send_media(self, o: Session, pkt: bytes, roc: int, now: float):
        """RTP to a receiver.  Its transport-wide-cc extension is rewritten with the SFU's own per-receiver counter (the
        sender's number belongs to the sender's transport) so the receiver's feedback measures THIS leg."""
        pos, ab = rtp_ext_pos(pkt, TWCC_EXT_ID), rtp_ext_pos(pkt, ABS_SEND_EXT_ID)
        if ab is not None and ab[1] >= 3:                        # the sender's clock means nothing to the receiver: ours
            b = bytearray(pkt)
            b[ab[0]:ab[0] + 3] = (int(now * 262144) & 0xFFFFFF).to_bytes(3, "big")
            pkt = bytes(b)
        if pos is not None and pos[1] >= 2:
            seq = o.tw_next
            o.tw_next += 1
            b = bytearray(pkt)
            struct.pack_into(">H", b, pos[0], seq & 0xFFFF)
            pkt = bytes(b)
            o.tw_hist[seq] = (now, len(pkt))
            if len(o.tw_hist) > 8192:
                for k in sorted(o.tw_hist)[:2048]:
                    del o.tw_hist[k]
        out = o.srtp_out.protect(pkt, roc)
        if out is not None:
            self.transport.sendto(out, o.addr)

    def _on_twcc(self, s: Session, fb: bytes, now: float):
        """The receiver's transport-wide-cc feedback about what WE sent it -> bandwidth estimate."""
        latest, rows = s.tw_next - 1, []
        for seq16, arr in bwe.parse_twcc(fb):
            ext = latest - ((latest - seq16) & 0xFFFF)
            h = s.tw_hist.pop(ext, None)
            if h is not None:
                rows.append((ext, h[0], h[1], arr))
        rows.sort()
        s.bwe.on_feedback([(t, size, arr) for _, t, size, arr in rows], now)

    # ----- simulcast -----
    @staticmethod
    def _unrtx(s: Session, pkt: bytes, rtx_ssrc: int):
        """RFC 4588: the payload of an RTX packet starts with the original sequence number -> the original packet."""
        h = rtp_header_len(pkt)
        media = s.rtx_of.get(rtx_ssrc)
        me = s.max_ext.get(media)
        if h is None or media is None or me is None or len(pkt) < h + 2:
            return None
        osn, = struct.unpack_from(">H", pkt, h)
        ext = me - ((me - osn) & 0xFFFF)
        if ext < 0:
            return None
        b = bytearray(pkt[:h] + pkt[h + 2:])
        b[1] = (b[1] & 0x80) | RTX_PT.get(b[1] & 0x7F, b[1] & 0x7F)
        struct.pack_into(">H", b, 2, osn)
        struct.pack_into(">I", b, 8, media)
        return bytes(b), ext >> 16

    def _forward_sim(self, s: Session, ssrc: int, seq: int, roc: int, pkt: bytes, now: float):
        idx = s.sim.index[ssrc]
        s.sim.note_packet(idx, len(pkt), now, pkt)
        ext = (roc << 16) | seq
        for o in tuple(self.by_call.get(s.call_id, ())):
            if o.user_id == s.user_id or not o.ready:
                continue
            fwd = self._fwd(o, s, now)
            res = fwd.process(idx, pkt, ext, now)
            if res is not None:
                self._send_media(o, res[0], res[1] >> 16, now)

    def _fwd(self, o: Session, s: Session, now: float) -> sim.Forwarder:
        fwd = o.fwds.get(s)
        if fwd is None:
            adopt = s.svc and ssrc_known(o, s)
            fwd = o.fwds[s] = sim.Forwarder(s.sim, adopt=adopt,
                                            roc_base=(lambda r, o=o, s=s: o.out_state.setdefault(s.sim.base, r)) if s.svc else None)
            fwd.set_target(self._gate(s, self._desired(o, s, fwd, now), now))
        return fwd

    def _default_height(self, o: Session, now: float) -> int:
        """What a receiver without constraints gets of each video: by how many videos it has to show (a grid)."""
        if DEFAULT_MAX_HEIGHT:
            return DEFAULT_MAX_HEIGHT
        n = sum(1 for x in self.by_call.get(o.call_id, ()) if x.user_id != o.user_id and x.video_ssrcs
                and now - x.video_seen < 3.0)
        return 720 if n <= 1 else 360 if n <= 4 else 180

    def _desired(self, o: Session, s: Session, fwd: sim.Forwarder | None, now: float | None = None,
                 alloc: bool = True) -> int | None:
        """The layer receiver ``o`` WANTS of sender ``s`` (None: nothing) - constraints, its downlink (loss reports and, with
        ``alloc``, the bandwidth estimate shared among its senders), whatever the sender is really sending."""
        now = time.monotonic() if now is None else now
        c, top = o.constraints, s.sim.count - 1
        if not c.received:
            idx = sim.pick_layer(s.sim.heights, self._default_height(o, now))
        else:
            v = c.per.get(s.endpoint)
            if v is None and s.endpoint in c.on_stage:
                idx = top
            else:
                explicit = v is not None
                if v is None:
                    v = c.default
                mx = None if v is None else v[1]
                if mx == 0 and explicit:
                    return None                                  # asked for nothing from this endpoint
                idx = top if mx is None else (0 if mx == 0 else sim.pick_layer(s.sim.heights, mx))
        if fwd is not None:
            idx = min(idx, fwd.cap)
        if alloc and s in o.alloc:
            idx = min(idx, o.alloc[s])
        return idx

    def _allocate(self, o: Session, sessions, now: float):
        """Share the receiver's estimated downlink between the simulcast videos it gets: audio and non-simulcast video
        first (fixed cost), then layers, one step at a time, on-stage endpoints first."""
        others = [x for x in sessions if x.user_id != o.user_id]
        senders = [x for x in others if x.sim is not None]
        fixed = bwe.AUDIO_BPS * sum(1 for x in others if x.audio_ssrc is not None) \
            + sum(x.vrate for x in others if x.sim is None and x.video_ssrcs)
        # (a client that never sends transport-cc feedback is not limited by a guess: constraints and RR loss decide)
        budget = float("inf") if o.bwe.feedbacks == 0 else o.bwe.estimate * bwe.HEADROOM - fixed
        wants = {x: self._desired(o, x, o.fwds.get(x), now, alloc=False) for x in senders}
        rates = {x: [x.sim.layer_rate(i, now) for i in range(x.sim.count)] for x in senders}
        current = {x: o.fwds[x].target for x in senders if x in o.fwds}
        o.alloc = bwe.allocate(budget, wants, rates, current, lambda x: x.endpoint not in o.constraints.on_stage)

    @staticmethod
    def _gate(s: Session, desired: int | None, now: float) -> int | None:
        """Only layers the sender really sends: the best active one not above what is wanted."""
        if desired is None:
            return None
        act = s.sim.active(now)
        if not act:
            return desired
        below = [i for i in act if i <= desired]
        return max(below) if below else min(act)

    def _update_selection(self, call_id: int, now: float):
        """Re-evaluate who gets which layer, ask for keyframes of pending switches, tell the senders what to send."""
        sessions = tuple(self.by_call.get(call_id, ()))
        for o in sessions:
            if o.ready:
                self._allocate(o, sessions, now)
        for s in sessions:
            if s.sim is None:
                continue
            demand = None
            for o in sessions:
                if o.user_id == s.user_id or not o.ready:
                    continue
                fwd = self._fwd(o, s, now)
                want = self._desired(o, s, fwd, now)
                if want is not None:
                    demand = want if demand is None else max(demand, want)
                tgt = self._gate(s, want, now)
                if tgt != fwd.target:
                    fwd.set_target(tgt)
                layer = fwd.need_keyframe(now)
                if layer is not None:
                    self._request_keyframe(s, s.sim.ssrcs[layer])
            ideal = s.sim.heights[demand if demand is not None else 0]
            if ideal != s.sent_ideal and now - s.sent_ideal_at >= SENDER_CONSTRAINT_EVERY:
                if self._dc_send(s, {"colibriClass": "SenderVideoConstraints", "videoConstraints": {"idealHeight": ideal}},
                                 hold=False):
                    s.sent_ideal, s.sent_ideal_at = ideal, now

    # ----- RTCP -----
    def _rtcp(self, s: Session, pkt: bytes):
        now = time.monotonic()
        for pt, fmt, sub in rtcp.split(pkt):
            ln = len(sub)
            if pt == rtcp.SR:
                self._on_sr(s, sub, now)
            elif pt == rtcp.RR:
                rr = rtcp.parse_rr(sub)
                if rr is not None:
                    self._on_blocks(s, rr["blocks"], now)
            elif pt == 205 and fmt == 1 and ln >= 16:             # RTPFB generic NACK: answer from the packet cache
                self._answer_nack(s, sub)
            elif pt == 205 and fmt == 15:                        # transport-wide-cc feedback about OUR stream to ``s``
                self._on_twcc(s, sub, now)
            elif pt == 206 and ln >= 12:                         # PSFB: PLI (fmt 1) / FIR (fmt 4)
                media, = struct.unpack_from(">I", sub, 8)
                if fmt == 4 and ln >= 20:
                    media, = struct.unpack_from(">I", sub, 12)
                if fmt in (1, 4):
                    for o in self.by_call.get(s.call_id, ()):
                        if o is s or o.user_id == s.user_id or media not in o.ssrcs:
                            continue
                        if o.sim is None:
                            self._request_keyframe(o, media)
                        elif media == o.sim.base:                # the receiver means the forwarded stream
                            fwd = s.fwds.get(o)
                            layer = None if fwd is None else fwd.pli_stream()
                            if layer is not None and o.sim.want_pli(layer, now):
                                self._request_keyframe(o, o.sim.ssrcs[layer])

    def _on_sr(self, s: Session, sub: bytes, now: float):
        """A sender's report: remember the NTP <-> RTP mapping and hand it on to the receivers of that stream."""
        sr = rtcp.parse_sr(sub)
        if sr is None:
            return
        self._on_blocks(s, sr["blocks"], now)                     # (a participant that sends and receives)
        ssrc = sr["ssrc"]
        if ssrc not in s.ssrcs or ssrc in s.rtx_of:
            return
        st = s.rx_stats.get(ssrc)
        if st is not None:
            st.on_sr(sr["ntp_msw"], sr["ntp_lsw"], now)
        layer = s.sim.index.get(ssrc) if s.sim is not None else None
        if layer is not None:
            s.sim.sr[layer] = (rtcp.ntp_seconds(sr["ntp_msw"], sr["ntp_lsw"]), sr["rtp_ts"])
        if ssrc == s.audio_ssrc and s.muted:
            return
        cname = f"{s.user_id}{'-pres' if s.presentation else ''}@velkryn"
        mid = rtcp.ntp_mid(sr["ntp_msw"], sr["ntp_lsw"])
        for o in tuple(self.by_call.get(s.call_id, ())):
            if o.user_id == s.user_id or not o.ready:
                continue
            if layer is None:
                out_ssrc, ts, pkts, octets = ssrc, sr["rtp_ts"], sr["packets"], sr["octets"]
            else:
                info = o.fwds[s].sender_info(layer, sr["rtp_ts"]) if s in o.fwds else None
                if info is None:
                    continue
                out_ssrc, ts, pkts, octets = info
            pkt = rtcp.build_sr(out_ssrc, sr["ntp_msw"], sr["ntp_lsw"], ts, pkts, octets, cname)
            self.transport.sendto(o.srtp_out.protect_rtcp(pkt), o.addr)
            sent = o.sr_sent.setdefault(out_ssrc, {})
            sent[mid] = now
            if len(sent) > 32:
                del sent[next(iter(sent))]

    def _on_blocks(self, s: Session, blocks: list[dict], now: float):
        """Report blocks of a receiver about the streams it gets from us: RTT (LSR / DLSR) and loss."""
        for b in blocks:
            ssrc = b["ssrc"]
            s.rr_in[ssrc] = {**b, "at": now}
            rtt = rtcp.rtt_from_block(b, s.sr_sent.get(ssrc, {}), now)
            if rtt is not None:
                s.rtt[ssrc] = rtt
            for o in self.by_call.get(s.call_id, ()):
                if o.sim is not None and o.sim.base == ssrc and o.user_id != s.user_id and o in s.fwds:
                    s.fwds[o].on_loss(b["fraction"])

    def _send_reports(self, s: Session, now: float):
        """Our own RR to a sender: what we received of every SSRC it sends (it computes loss, jitter and RTT from it)."""
        blocks = [b for ssrc, st in s.rx_stats.items() if (b := st.block(ssrc, now)) is not None]
        if blocks and s.ready:
            self.transport.sendto(s.srtp_out.protect_rtcp(rtcp.build_rr(blocks)), s.addr)

    def _track_video(self, s: Session, ssrc: int, seq: int, roc: int, pkt: bytes):
        """Keep recent video packets (receivers' NACKs are answered from here) and ask the sender to resend what
        never reached us (the uplink is lossy too)."""
        c = s.cache.setdefault(ssrc, {})
        c[seq] = (pkt, roc)
        if len(c) > CACHE_PACKETS:
            for k in list(c)[:len(c) - CACHE_PACKETS]:
                del c[k]
        prev = s.max_seq.get(ssrc)
        if prev is None:
            s.max_seq[ssrc] = seq
            s.max_ext[ssrc] = (roc << 16) | seq
            return
        ahead = (seq - prev) & 0xFFFF
        if ahead == 0 or ahead >= 0x8000:                        # duplicate / late (a retransmission): nothing to do
            return
        s.max_seq[ssrc] = seq
        s.max_ext[ssrc] = max(s.max_ext.get(ssrc, 0), (roc << 16) | seq)
        if 1 < ahead <= NACK_MAX_GAP:
            missing = [(prev + k) & 0xFFFF for k in range(1, ahead)]
            self._send_nack(s, ssrc, missing)

    def _send_nack(self, s: Session, media_ssrc: int, seqs: list[int]):
        if not s.ready or not seqs:
            return
        fci, i = b"", 0
        while i < len(seqs):                                     # PID + 16-bit bitmask of the following packets
            pid, blp, j = seqs[i], 0, i + 1
            while j < len(seqs) and 0 < ((seqs[j] - pid) & 0xFFFF) <= 16:
                blp |= 1 << (((seqs[j] - pid) & 0xFFFF) - 1)
                j += 1
            fci += struct.pack(">HH", pid, blp)
            i = j
        pkt = struct.pack(">BBHII", 0x81, 205, 2 + len(fci) // 4, 1, media_ssrc) + fci
        self.transport.sendto(s.srtp_out.protect_rtcp(pkt), s.addr)

    def _answer_nack(self, s: Session, rtcp_pkt: bytes):
        """``s`` (a receiver) lost packets of somebody's video: resend them from the cache of the sender."""
        media, = struct.unpack_from(">I", rtcp_pkt, 8)
        owner = next((o for o in self.by_call.get(s.call_id, ()) if o is not s and o.user_id != s.user_id
                      and media in o.video_ssrcs), None)
        if owner is None or not s.ready:
            return
        fwd = s.fwds.get(owner) if owner.sim is not None else None
        if owner.sim is not None and (fwd is None or media != owner.sim.base):
            return
        cache, base = owner.cache.get(media), s.out_state.get(media)
        if fwd is None and (not cache or base is None):
            return
        sent, now = 0, time.monotonic()
        for off in range(12, len(rtcp_pkt) - 3, 4):
            pid, blp = struct.unpack_from(">HH", rtcp_pkt, off)
            for k in range(17):
                if k and not blp & (1 << (k - 1)):
                    continue
                seq = (pid + k) & 0xFFFF
                if fwd is not None:                              # simulcast: out sequence number -> layer + original
                    src = fwd.source_of(seq)
                    if src is None:
                        continue
                    layer, ext_in, epoch = src
                    hit = owner.cache.get(owner.sim.ssrcs[layer], {}).get(ext_in & 0xFFFF)
                    res = fwd.resend(epoch, hit[0], ext_in, now) if hit is not None and hit[1] == ext_in >> 16 else None
                    if res is not None:
                        self._send_media(s, res[0], res[1] >> 16, now)
                        sent += 1
                else:
                    hit = cache.get(seq)
                    if hit is not None:
                        self._send_media(s, hit[0], max(0, hit[1] - base), now)
                        sent += 1
                if sent >= 64:
                    return

    @staticmethod
    def remb_packet(bitrate: int, ssrcs) -> bytes:
        """RTCP REMB (draft-alvestrand-rmcat-remb): tells the sender how much it may send."""
        exp, mant = 0, int(bitrate)
        while mant >= (1 << 18):
            mant >>= 1
            exp += 1
        ssrcs = list(ssrcs)[:16]
        body = struct.pack(">BBHII4s", 0x8F, 206, 4 + len(ssrcs), 1, 0, b"REMB")
        body += bytes([len(ssrcs), (exp << 2) | (mant >> 16), (mant >> 8) & 0xFF, mant & 0xFF])
        return body + b"".join(struct.pack(">I", x) for x in ssrcs)

    def _send_remb(self, s: Session):
        if s.ready and s.video_ssrcs and self.transport is not None:
            self.transport.sendto(s.srtp_out.protect_rtcp(self.remb_packet(VIDEO_BITRATE, sorted(s.video_ssrcs))), s.addr)

    # ----- transport-wide congestion control (draft-holmer-rmcat-transport-wide-cc-extensions-01) -----
    def _twcc_note(self, s: Session, pkt: bytes, ssrc: int):
        """Remember when a packet with a transport-wide sequence number arrived: the sender's bandwidth estimator is
        driven by our feedback (without it WebRTC never leaves its start bitrate / lowest simulcast layer)."""
        e = rtp_ext(pkt, TWCC_EXT_ID)
        if e is None or len(e) < 2:
            return
        seq, = struct.unpack_from(">H", e, 0)
        if s.tw_hi is None:
            u = s.tw_hi = s.tw_base = seq
        else:
            d = (seq - s.tw_hi) & 0xFFFF
            u = s.tw_hi + d if d < 0x8000 else s.tw_hi - (0x10000 - d)
            if u > s.tw_hi:
                s.tw_hi = u
        if u < s.tw_base:                                        # older than what was already reported
            return
        s.tw_arr[u] = int(time.monotonic() * 1_000_000)
        if ssrc in s.video_ssrcs or not s.tw_media:
            s.tw_media = ssrc

    def twcc_feedback(self, s: Session) -> bytes | None:
        """Build the next RTCP transport-wide-cc feedback packet for ``s`` (None: nothing new)."""
        if not s.tw_arr or s.tw_hi is None:
            return None
        hi, base = s.tw_hi, s.tw_base
        if hi - base + 1 > 8192:                                 # a huge hole: report only the recent part
            base = hi - 8191
        count = hi - base + 1
        got = [(u, s.tw_arr[u]) for u in range(base, hi + 1) if u in s.tw_arr]
        if not got:
            s.tw_arr.clear()
            s.tw_base = hi + 1
            return None
        ref = (got[0][1] // 64000) & 0xFFFFFF                    # reference time: multiples of 64 ms
        cur = ((got[0][1] // 64000)) * 64000
        syms, deltas = [], b""
        arrived = dict(got)
        for u in range(base, hi + 1):
            t = arrived.get(u)
            if t is None:
                syms.append(0)
                continue
            d = max(-32768, min(32767, round((t - cur) / 250)))  # 250 microsecond ticks
            cur += d * 250
            if 0 <= d <= 255:
                syms.append(1)
                deltas += bytes([d])
            else:
                syms.append(2)
                deltas += struct.pack(">h", d)
        chunks = b""
        for i in range(0, count, 7):                             # status vector chunks, 2-bit symbols
            c = 0xC000
            for j, sym in enumerate(syms[i:i + 7]):
                c |= sym << (12 - 2 * j)
            chunks += struct.pack(">H", c)
        body = struct.pack(">HHI", base & 0xFFFF, count, (ref << 8) | (s.tw_fb & 0xFF)) + chunks + deltas
        pad = (-(20 + len(body) - 8)) % 4
        first = 0x8F
        if pad:
            first |= 0x20
            body += b"\0" * (pad - 1) + bytes([pad])
        total = 12 + len(body)
        pkt = struct.pack(">BBHII", first, 205, total // 4 - 1, 1, s.tw_media) + body
        s.tw_fb = (s.tw_fb + 1) & 0xFF
        s.tw_base = hi + 1
        s.tw_arr.clear()
        return pkt

    async def _remb_loop(self):
        """The 100 ms clock: transport-wide-cc feedback to every sender, simulcast selection, SCTP timers, the dominant
        speaker; once a second REMB and our receiver reports."""
        n = 0
        every = lambda interval: n % max(1, round(interval / TWCC_INTERVAL)) == 0
        try:
            while True:
                await asyncio.sleep(TWCC_INTERVAL)
                n += 1
                now = time.monotonic()
                for s in tuple(self.by_ufrag.values()):
                    try:
                        if s.ready:
                            fb = self.twcc_feedback(s)
                            if fb is not None:
                                self.transport.sendto(s.srtp_out.protect_rtcp(fb), s.addr)
                            if every(REMB_INTERVAL):
                                self._send_remb(s)
                            if every(RR_INTERVAL):
                                self._send_reports(s, now)
                        if s.sctp is not None:
                            s.sctp.tick()
                    except Exception:
                        logger.exception("sfu feedback")
                for call_id in tuple(self.by_call):
                    try:
                        self._update_selection(call_id, now)
                        if DOMINANT_SPEAKER:
                            self._dominant_speaker(call_id, now)
                    except Exception:
                        logger.exception("sfu selection")
        except asyncio.CancelledError:
            pass

    # ----- SCTP data channel -----
    def _sctp_state(self, s: Session, state: str):
        if state == "established":
            logger.info("sfu: SCTP data channel up for call {c} user {u}", c=s.call_id, u=s.user_id)
            pending, s.dc_pending = s.dc_pending, []
            for raw in pending:
                self._dc_write(s, raw)
            s.sent_ideal_at = 0.0                      # (re)send what the sender is to produce
            s.sent_ideal = 0
            dom = self.dominant.get(s.call_id)
            if dom is not None:
                self._dc_send(s, self._dominant_msg(dom))
        elif state == "closed" and s.sctp is not None and s.dtls is not None and not s.dtls.failed:
            s.sctp = None                              # the peer closed the association; a new one is not started

    def _dc_write(self, s: Session, raw: bytes) -> bool:
        return s.sctp is not None and s.sctp.send(s.dc_out, sctp_mod.PPID_STRING, raw)

    def _dc_send(self, s: Session, obj: dict, hold: bool = True) -> bool:
        """JSON message to the client's data channel.  Until the association is up it is held back (``hold``) or dropped;
        the result says whether it went out."""
        raw = json.dumps(obj, separators=(",", ":")).encode()
        if s.sctp is not None and s.sctp.established:
            return self._dc_write(s, raw)
        if hold and len(s.dc_pending) < 32:
            s.dc_pending.append(raw)
        return False

    def _dc_message(self, s: Session, sid: int, ppid: int, data: bytes):
        if ppid == sctp_mod.PPID_DCEP:                       # DATA_CHANNEL_OPEN: the client opened the channel in-band
            if data[:1] == bytes([sctp_mod.DCEP_OPEN]):
                info = sctp_mod.parse_dcep_open(data)
                s.dc_out, s.dc_label = sid, (info or {}).get("label", "")
                if s.sctp is not None:
                    s.sctp.send(sid, sctp_mod.PPID_DCEP, bytes([sctp_mod.DCEP_ACK]))
            return
        if ppid not in (sctp_mod.PPID_STRING, sctp_mod.PPID_STRING_EMPTY):
            return
        s.dc_out = sid                                        # answer where the client listens
        try:
            msg = json.loads(data.decode("utf8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(msg, dict):
            return
        cls = msg.get("colibriClass")
        if cls in ("ReceiverVideoConstraints", "ReceiverVideoConstraint"):
            s.constraints.update(msg)
            self._update_selection(s.call_id, time.monotonic())
        elif cls == "ping":
            self._dc_send(s, {"colibriClass": "pong"})
        elif self.on_datachannel is not None:
            try:
                self.on_datachannel(s, msg)
            except Exception:
                logger.exception("sfu data channel hook")

    # ----- dominant speaker -----
    def _audio_level(self, s: Session, pkt: bytes, now: float):
        e = rtp_ext(pkt, AUDIO_LEVEL_EXT_ID)
        if not e:
            return
        v, level = bool(e[0] & 0x80), e[0] & 0x7F                 # RFC 6464: level is -dBov, 127 = silence
        if v or level < 45:
            s.voice_at = now
        s.level = 0.7 * s.level + 0.3 * (127 - level)

    @staticmethod
    def _dominant_msg(s: Session) -> dict:
        return {"colibriClass": "DominantSpeakerEndpointChangeEvent", "dominantSpeakerEndpoint": s.endpoint}

    def _dominant_speaker(self, call_id: int, now: float):
        talking = [s for s in self.by_call.get(call_id, ()) if not s.presentation and not s.muted and now - s.voice_at < 0.5]
        if not talking:
            return
        best = max(talking, key=lambda x: x.level)
        cur = self.dominant.get(call_id)
        if cur is best or (cur is not None and cur in talking and best.level < cur.level + 8):
            return
        self.dominant[call_id] = best
        msg = self._dominant_msg(best)
        for o in self.by_call.get(call_id, ()):
            if o.sctp is not None and o.sctp.established:
                self._dc_send(o, msg)

    # ----- diagnostics -----
    def stats(self, call_id: int | None = None) -> list[dict]:
        """One row per session: what the receiver reports, which simulcast layers it gets, SCTP state."""
        out = []
        for s in self.by_ufrag.values():
            if call_id is not None and s.call_id != call_id:
                continue
            out.append({
                "call": s.call_id, "user": s.user_id, "presentation": s.presentation, "endpoint": s.endpoint,
                "ready": s.ready, "dtls": s.dtls.profile if s.dtls is not None else None,
                "sctp": s.sctp.state if s.sctp is not None else None,
                "rtt_ms": {k: round(v * 1000, 1) for k, v in s.rtt.items()},
                "reports": {k: {"loss": v["fraction"] / 256, "jitter": v["jitter"], "lost": v["lost"]}
                            for k, v in s.rr_in.items()},
                "layers": {o.endpoint: {"cur": f.cur, "target": f.target, "cap": f.cap, "switches": f.switches,
                                        "point": None if f.point is None else [f.point.sid, f.point.tid],
                                        "alloc": s.alloc.get(o)} for o, f in s.fwds.items()},
                "downlink": {"estimate_kbps": round(s.bwe.estimate / 1000), "acked_kbps": round(s.bwe.acked_rate / 1000),
                             "loss": round(s.bwe.loss, 3), "state": s.bwe.state, "feedbacks": s.bwe.feedbacks},
            })
        return out

    def _request_keyframe(self, o: Session, media_ssrc: int):
        if not o.ready or o.srtp_out is None:
            return
        pli = struct.pack(">BBHII", 0x81, 206, 2, 1, media_ssrc)
        self.transport.sendto(o.srtp_out.protect_rtcp(pli), o.addr)

    def sweep(self):
        now = time.monotonic()
        for s in [s for s in self.by_ufrag.values() if now - s.last > SESSION_IDLE]:
            self._drop(s)
