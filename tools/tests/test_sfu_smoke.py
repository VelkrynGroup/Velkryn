"""Smoke test for sfu.py: ICE-lite STUN, DTLS-SRTP (OpenSSL via ctypes), SRTP and RTP forwarding between participants.

The fake clients play the part of tgcalls: DTLS *server* (``setup: passive``), own certificate, STUN checks.
Run with:  python3 tools/tests/test_sfu_smoke.py
"""
import asyncio
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.turn as stun

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


class Peer(asyncio.DatagramProtocol):
    def __init__(self, name, ssrc, video=()):
        self.name, self.ssrc, self.video = name, ssrc, list(video)
        self.cert = sfu.make_certificate()
        self.ufrag, self.pwd = f"{name}u", f"{name}-password-123456"
        self.q = asyncio.Queue()
        self.dtls = None
        self.out = self.inn = None
        self.srv_addr = None
        self.transport = None

    def connection_made(self, t):
        self.transport = t

    def datagram_received(self, data, addr):
        b = data[0]
        if b < 4:
            self.q.put_nowait(("stun", data))
        elif 20 <= b <= 63:
            if self.dtls is not None:
                self.dtls.feed(data)
        else:
            self.q.put_nowait(("srtp", data))

    def params(self):
        d = {"ufrag": self.ufrag, "pwd": self.pwd, "ssrc": self.ssrc,
             "fingerprints": [{"hash": "sha-256", "setup": "passive", "fingerprint": self.cert[2]}]}
        if self.video:
            d["ssrc-groups"] = [{"semantics": "FID", "sources": self.video}]
        return d

    async def get(self, kind, timeout=3):
        end = asyncio.get_event_loop().time() + timeout
        while True:
            left = end - asyncio.get_event_loop().time()
            if left <= 0:
                return None
            try:
                k, d = await asyncio.wait_for(self.q.get(), left)
            except asyncio.TimeoutError:
                return None
            if k == kind:
                return d


async def rtcp_of(peer, pt, fmt, timeout=1.5):
    """The next RTCP packet of this type (payload type + FMT/RC) that the SFU sent to ``peer``; other packets are skipped."""
    end = asyncio.get_event_loop().time() + timeout
    while True:
        left = end - asyncio.get_event_loop().time()
        d = await peer.get("srtp", max(0.01, left)) if left > 0 else None
        if d is None:
            return None
        if d[1] < 192:
            continue
        plain = peer.inn.unprotect_rtcp(d)
        if plain is not None and plain[1] == pt and (plain[0] & 0x1F) == fmt:
            return plain


def rtp(ssrc, seq, payload, pt=111, ts=0):
    return struct.pack(">BBHII", 0x80, pt, seq & 0xFFFF, ts, ssrc) + payload


async def connect(server, call, peer, answer_fp_ok=True):
    ans = await server.join(call, {"user_id": peer.ssrc, "source": peer.ssrc}, peer.params())
    tr = ans["transport"]
    peer.srv = tr
    peer.srv_addr = ("127.0.0.1", int(tr["candidates"][0]["port"]))
    await asyncio.get_running_loop().create_datagram_endpoint(lambda: peer, local_addr=("127.0.0.1", 0)) \
        if peer.transport is None else None
    return ans


async def ice_and_dtls(peer, server_fp=None):
    tr = peer.srv
    tid = os.urandom(12)
    req = stun.build(stun.BINDING_REQ, tid, [(stun.A_USERNAME, f"{tr['ufrag']}:{peer.ufrag}".encode())],
                     key=tr["pwd"].encode())
    peer.dtls = sfu.Dtls(True, peer.cert, server_fp or tr["fingerprints"][0]["fingerprint"],
                         lambda d: peer.transport.sendto(d, peer.srv_addr),
                         lambda out, inn: (setattr(peer, "out", out), setattr(peer, "inn", inn)))
    peer.transport.sendto(req, peer.srv_addr)
    resp = await peer.get("stun")
    return tid, resp


async def main():
    server = sfu.Sfu("127.0.0.1", is_muted=lambda cid, uid: uid in muted, port=0)
    muted = set()
    await server.start("127.0.0.1")
    call = {"id": 7}
    A, B = Peer("a", 1000, [1001, 1002]), Peer("b", 2000)
    for p in (A, B):
        await asyncio.get_running_loop().create_datagram_endpoint(lambda p=p: p, local_addr=("127.0.0.1", 0))

    # ---- answer shape ----
    ans = await server.join(call, {"user_id": 1000, "source": 1000}, A.params())
    A.srv = ans["transport"]
    A.srv_addr = ("127.0.0.1", server.port)
    check("answer: transport with ufrag/pwd/fingerprint(setup=active)/udp candidate",
          ans["transport"]["ufrag"] and ans["transport"]["pwd"] and ans["transport"]["fingerprints"][0]["setup"] == "active"
          and ans["transport"]["candidates"][0]["protocol"] == "udp" and int(ans["transport"]["candidates"][0]["port"]) == server.port)
    check("answer: opus + VP8/rtx payload types", ans["audio"]["payload-types"][0]["name"] == "opus"
          and [x["name"] for x in ans["video"]["payload-types"]] == ["VP8", "rtx"])
    check("fingerprint format", len(ans["transport"]["fingerprints"][0]["fingerprint"].split(":")) == 32)
    # tgcalls (GroupJoinPayloadInternal::parseTransportDescription) rejects the WHOLE answer unless these are strings
    c0 = ans["transport"]["candidates"][0]
    check("answer: every candidate field tgcalls parses with parseString is a JSON string",
          all(isinstance(c0[k], str) for k in ("port", "protocol", "network", "generation", "id", "component",
                                               "foundation", "priority", "ip", "type"))
          and all(isinstance(f[k], str) for f in ans["transport"]["fingerprints"] for k in ("hash", "setup", "fingerprint")))

    # ---- ICE-lite ----
    bad = stun.build(stun.BINDING_REQ, os.urandom(12), [(stun.A_USERNAME, f"{A.srv['ufrag']}:{A.ufrag}".encode())], key=b"wrong")
    A.transport.sendto(bad, A.srv_addr)
    check("STUN with a wrong integrity key is ignored", await A.get("stun", 0.4) is None and not server.by_addr)
    tid, resp = await ice_and_dtls(A)
    m = stun.parse(resp)
    xa = stun.parse_xor_addr(next(v for t, v, _ in m[2] if t == stun.A_XOR_MAPPED), m[1])
    check("binding success with MESSAGE-INTEGRITY + correct XOR-MAPPED-ADDRESS",
          m[0] == stun.BINDING_OK and stun.integrity_ok(resp, m[2], A.srv["pwd"].encode()) and xa == A.transport.get_extra_info("sockname"))

    # ---- nomination: tgcalls is ICE-CONTROLLED and waits for USE-CANDIDATE from us ----
    chk = await A.get("stun", 2)
    cm = stun.parse(chk) if chk else None
    check("SFU sends its own check: USERNAME <client ufrag>:<our ufrag>, USE-CANDIDATE, ICE-CONTROLLING, integrity with the client pwd",
          cm is not None and cm[0] == stun.BINDING_REQ and stun.integrity_ok(chk, cm[2], A.pwd.encode())
          and any(t == sfu.A_USE_CANDIDATE for t, _, _ in cm[2]) and any(t == sfu.A_ICE_CONTROLLING for t, _, _ in cm[2])
          and next(v for t, v, _ in cm[2] if t == stun.A_USERNAME).decode() == f"{A.ufrag}:{A.srv['ufrag']}")
    if cm:
        A.transport.sendto(stun.build(stun.BINDING_OK, cm[1], [], key=A.pwd.encode()), A.srv_addr)

    # ---- DTLS-SRTP ----
    for _ in range(100):
        if A.out and any(s.srtp_out for s in server.by_ufrag.values()):
            break
        await asyncio.sleep(0.05)
    sa = next(iter(server.by_ufrag.values()))
    check("DTLS handshake done on both sides, keys exported", A.out is not None and sa.srtp_out is not None)
    check("DTLS-SRTP negotiated AEAD_AES_128_GCM (the only suite tgcalls offers)",
          sa.dtls.profile == "SRTP_AEAD_AES_128_GCM" and sa.srtp_out.gcm and A.inn.gcm)
    check("SFU-side keys mirror the client's (server write = client read)",
          A.inn.k_e == sa.srtp_out.k_e and A.out.k_e == sa.srtp_in.k_e)

    # B joins
    ans = await server.join(call, {"user_id": 2000, "source": 2000}, B.params())
    B.srv = ans["transport"]
    B.srv_addr = A.srv_addr
    await ice_and_dtls(B)
    for _ in range(100):
        if B.out and sum(1 for s in server.by_ufrag.values() if s.srtp_out) == 2:
            break
        await asyncio.sleep(0.05)
    check("second participant connected", B.out is not None and sum(1 for s in server.by_ufrag.values() if s.srtp_out) == 2)
    # the new receiver asks sender A (video) for a keyframe
    plain = await rtcp_of(A, 206, 1)
    check("new receiver triggers a PLI to the video sender", plain is not None and struct.unpack_from(">I", plain, 8)[0] == 1001)
    plain = await rtcp_of(A, 206, 15)
    check("video sender is told how much it may send (REMB: 'REMB', SSRC list, bitrate)",
          plain is not None and plain[12:16] == b"REMB" and plain[16] == 1 and struct.unpack_from(">I", plain, 20)[0] == 1001
          and abs((((plain[17] & 3) << 16 | plain[18] << 8 | plain[19]) << (plain[17] >> 2)) - sfu.VIDEO_BITRATE) < sfu.VIDEO_BITRATE // 100)
    check("video answer announces goog-remb / nack / pli in tgcalls' type+subtype form",
          {(f["type"], f.get("subtype")) for f in ans["video"]["payload-types"][0]["rtcp-fbs"]}
          >= {("goog-remb", None), ("nack", None), ("nack", "pli"), ("ccm", "fir")})

    # ---- forwarding ----
    A.transport.sendto(A.out.protect(rtp(1000, 10, b"hello-audio"), 0), A.srv_addr)
    d = await B.get("srtp")
    r = B.inn.unprotect(d) if d else None
    check("A's audio reaches B, decrypted payload intact", r is not None and r[0][sfu.rtp_header_len(r[0]):] == b"hello-audio")
    got_back = False
    while True:                                  # (the second PLI of B's join is still queued: only RTP counts)
        d = await A.get("srtp", 0.3)
        if d is None:
            break
        got_back |= d[1] < 192 and A.inn.unprotect(d) is not None
    check("sender does not get its own RTP back", not got_back)

    A.transport.sendto(A.out.protect(rtp(999, 11, b"spoofed"), 0), A.srv_addr)
    check("packet with an SSRC the participant did not announce is dropped", await B.get("srtp", 0.4) is None)

    forged = bytearray(A.out.protect(rtp(1000, 12, b"x"), 0)); forged[-1] ^= 1
    A.transport.sendto(bytes(forged), A.srv_addr)
    check("bad SRTP auth tag is dropped", await B.get("srtp", 0.4) is None)

    A.transport.sendto(A.out.protect(rtp(1001, 13, b"v" * 300, pt=100), 0), A.srv_addr)
    d = await B.get("srtp")
    check("video SSRC forwarded", d is not None and (lambda q: q[sfu.rtp_header_len(q):])(B.inn.unprotect(d)[0]) == b"v" * 300)

    # ROC rollover is followed (and the receiver's view stays consistent)
    seen = []
    for seq in (65534, 65535, 0, 1):
        A.transport.sendto(A.out.protect(rtp(1000, seq, b"s%d" % seq), 0 if seq > 60000 else 1), A.srv_addr)
        d = await B.get("srtp")
        r = B.inn.unprotect(d) if d else None
        seen.append(r[0][sfu.rtp_header_len(r[0]):] if r else None)
    check("sequence-number wrap (ROC) handled", seen == [b"s65534", b"s65535", b"s0", b"s1"])

    # admin mute drops audio
    muted.add(1000)
    server.by_ufrag[sa.ufrag].muted_check = 0
    A.transport.sendto(A.out.protect(rtp(1000, 20, b"muted"), 1), A.srv_addr)
    check("audio of a muted participant is dropped", await B.get("srtp", 0.4) is None)
    muted.clear()

    # keyframe request from B is forwarded to A
    sb = [s for s in server.by_ufrag.values() if s.user_id == 2000][0]
    B.transport.sendto(B.out.protect_rtcp(struct.pack(">BBHII", 0x81, 206, 2, 2000, 1001)), B.srv_addr)
    plain = await rtcp_of(A, 206, 1)
    check("PLI from a receiver is forwarded to the video sender", plain is not None and struct.unpack_from(">I", plain, 8)[0] == 1001)

    # receiver B lost packet 15 of A's video: the SFU resends it from its cache
    for seq in (14, 15, 16):
        A.transport.sendto(A.out.protect(rtp(1001, seq, b"frame%d" % seq, pt=100), 0), A.srv_addr)
    for _ in range(3):
        await B.get("srtp")
    B.transport.sendto(B.out.protect_rtcp(struct.pack(">BBHIIHH", 0x81, 205, 3, 2000, 1001, 15, 0)), B.srv_addr)
    d = await B.get("srtp", 1)
    r = B.inn.unprotect(d) if d and d[1] < 192 else None
    check("NACK from a receiver is answered from the packet cache", r is not None and r[0][sfu.rtp_header_len(r[0]):] == b"frame15"
          and struct.unpack_from(">H", r[0], 2)[0] == 15)
    # ... and a hole in A's own uplink (17-19 never arrive) is NACKed back to A
    A.transport.sendto(A.out.protect(rtp(1001, 20, b"frame20", pt=100), 0), A.srv_addr)
    nack = await rtcp_of(A, 205, 1)
    check("hole in the sender's uplink -> NACK to the sender (PID 17, BLP 0b11)",
          nack is not None and struct.unpack_from(">I", nack, 8)[0] == 1001 and struct.unpack_from(">HH", nack, 12) == (17, 3))
    A.transport.sendto(A.out.protect(rtp(1001, 18, b"late", pt=100), 0), A.srv_addr)   # a retransmission is no new hole
    check("retransmissions do not trigger more NACKs", await rtcp_of(A, 205, 1, 0.4) is None)

    # ---- transport-wide congestion control: the sender's bandwidth estimator lives on this feedback ----
    check("answer negotiates transport-wide-cc (header extension + rtcp-fb) for audio and video",
          all({"uri": sfu.TWCC_URI, "id": sfu.TWCC_EXT_ID} in ans[k]["rtp-hdrexts"] for k in ("audio", "video"))
          and {"type": "transport-cc"} in ans["video"]["payload-types"][0]["rtcp-fbs"]
          and {"type": "transport-cc"} in ans["audio"]["payload-types"][0]["rtcp-fbs"])
    while await A.get("srtp", 0.05):                              # drop queued RTCP of the earlier sections
        pass

    def rtp_tw(ssrc, seq, tw, payload=b"tw", pt=100):
        return struct.pack(">BBHII", 0x90, pt, seq, 0, ssrc) + struct.pack(">HH", 0xBEDE, 1) \
            + bytes([(sfu.TWCC_EXT_ID << 4) | 1, tw >> 8, tw & 0xFF, 0]) + payload

    for seq, tw in ((21, 100), (22, 101), (23, 103)):             # transport seq 102 never arrives
        A.transport.sendto(A.out.protect(rtp_tw(1001, seq, tw), 0), A.srv_addr)
        await asyncio.sleep(0.02)
    fb = await rtcp_of(A, 205, 15, 2)
    check("transport-wide-cc feedback arrives", fb is not None and struct.unpack_from(">I", fb, 8)[0] == 1001)
    if fb is not None:
        base, cnt = struct.unpack_from(">HH", fb, 12)
        nchunks = (cnt + 6) // 7
        syms = []
        for k in range(nchunks):
            c, = struct.unpack_from(">H", fb, 20 + 2 * k)
            syms += [(c >> (12 - 2 * j)) & 3 for j in range(7)]
        syms = syms[:cnt]
        off, deltas = 20 + 2 * nchunks, []
        for sym in syms:
            if sym == 1:
                deltas.append(fb[off]); off += 1
            elif sym == 2:
                deltas.append(struct.unpack_from(">h", fb, off)[0]); off += 2
        check("feedback: base 100, 4 packets, 102 reported lost", base == 100 and cnt == 4 and syms == [1, 1, 0, 1])
        check("feedback: receive deltas follow the real 20 ms spacing (80 x 250 us)",
              len(deltas) == 3 and all(40 <= d <= 160 for d in deltas[1:]))
        check("feedback: well-formed RTCP length", 4 * (struct.unpack_from(">H", fb, 2)[0] + 1) == len(fb) and len(fb) % 4 == 0)
    A.transport.sendto(A.out.protect(rtp_tw(1001, 24, 104), 0), A.srv_addr)
    fb2 = await rtcp_of(A, 205, 15, 2)
    check("next feedback starts after the reported range (base 104, count 1)",
          fb2 is not None and struct.unpack_from(">HH", fb2, 12) == (104, 1) and fb2[19] == (fb[19] + 1) % 256 if fb is not None and fb2 else False)

    # ---- leave / wrong fingerprint ----
    await server.leave(call, {"user_id": 2000})
    check("leave removes the session", not any(s.user_id == 2000 for s in server.by_ufrag.values()))
    C = Peer("c", 3000)
    await asyncio.get_running_loop().create_datagram_endpoint(lambda: C, local_addr=("127.0.0.1", 0))
    ans = await server.join(call, {"user_id": 3000, "source": 3000},
                            {**C.params(), "fingerprints": [{"hash": "sha-256", "fingerprint": "00:" * 31 + "00"}]})
    C.srv, C.srv_addr = ans["transport"], A.srv_addr
    await ice_and_dtls(C)
    for _ in range(60):
        if not any(s.user_id == 3000 for s in server.by_ufrag.values()):
            break
        await asyncio.sleep(0.05)
    check("peer certificate that does not match the announced fingerprint -> session dropped",
          not any(s.user_id == 3000 for s in server.by_ufrag.values()))

    # rejoin replaces the session
    n = len(server.by_ufrag)
    await server.join(call, {"user_id": 1000, "source": 1000}, A.params())
    check("re-join replaces the old session", len(server.by_ufrag) == n)

    server.close()
    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(main())
