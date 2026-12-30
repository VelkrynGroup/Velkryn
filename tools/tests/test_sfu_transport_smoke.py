"""Smoke test: the SFU over UDP/IPv4, UDP/IPv6 and ICE-TCP (RFC 6544 + RFC 4571 framing), side by side in one call.

A talks UDP over IPv4, B talks ICE-TCP, C talks UDP over IPv6 (skipped when the machine has no ::1); audio and the SCTP data
channel flow between all of them.  Also the TCP safeguards: junk, oversize frames, silent connections, per-address limit,
cleanup when a connection closes.
Run with:  python3 tools/tests/test_sfu_transport_smoke.py
"""
import asyncio
import json
import os
import socket
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.sctp as sctp
import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.simulcast as sim
import velkryn.methods.phone.turn as stun

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


class TcpShim:
    def __init__(self, writer):
        self.w = writer

    def sendto(self, data, addr):
        self.w.write(struct.pack(">H", len(data)) + data)


async def tcp_reader(peer, reader, addr):
    try:
        while True:
            n, = struct.unpack(">H", await reader.readexactly(2))
            peer.datagram_received(await reader.readexactly(n), addr)
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
        pass


class Peer(asyncio.DatagramProtocol):
    def __init__(self, name, ssrc):
        self.name, self.ssrc = name, ssrc
        self.cert = sfu.make_certificate()
        self.ufrag, self.pwd = f"{name}u", f"{name}-password-123456"
        self.q = asyncio.Queue()
        self.dtls = self.out = self.inn = self.transport = None
        self.rtp, self.msgs = [], []
        self.sctp = sctp.Sctp(lambda d: self.dtls.write(d) if self.dtls else None, self._on_msg)

    def _on_msg(self, sid, ppid, data):
        if ppid in (51, 56):
            self.msgs.append(json.loads(data.decode()))

    def connection_made(self, t):
        self.transport = t

    def datagram_received(self, data, addr):
        b = data[0]
        if b < 4:
            self.q.put_nowait(data)
        elif 20 <= b <= 63:
            if self.dtls is not None:
                self.dtls.feed(data)
        elif self.inn is not None and not 192 <= data[1] <= 223:
            r = self.inn.unprotect(data)
            if r is not None:
                self.rtp.append(r[0])

    def params(self):
        return {"ufrag": self.ufrag, "pwd": self.pwd, "ssrc": self.ssrc,
                "fingerprints": [{"hash": "sha-256", "setup": "passive", "fingerprint": self.cert[2]}]}


async def bring_up(server, call, peer, addr):
    ans = await server.join(call, {"user_id": peer.ssrc, "source": peer.ssrc}, peer.params())
    tr = ans["transport"]
    peer.dtls = sfu.Dtls(True, peer.cert, tr["fingerprints"][0]["fingerprint"], lambda d: peer.transport.sendto(d, addr),
                         lambda out, inn: (setattr(peer, "out", out), setattr(peer, "inn", inn)), on_data=peer.sctp.feed)
    peer.transport.sendto(stun.build(stun.BINDING_REQ, os.urandom(12), [(stun.A_USERNAME, f"{tr['ufrag']}:{peer.ufrag}".encode())],
                                     key=tr["pwd"].encode()), addr)
    for _ in range(60):
        m = stun.parse(await asyncio.wait_for(peer.q.get(), 3))
        if m and m[0] == stun.BINDING_REQ:
            peer.transport.sendto(stun.build(stun.BINDING_OK, m[1], [], key=peer.pwd.encode()), addr)
            break
    for _ in range(100):
        if peer.out is not None:
            return ans
        await asyncio.sleep(0.05)
    return None


async def until(cond, timeout=4.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return bool(cond())


def have_v6():
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.bind(("::1", 0))
        s.close()
        return True
    except OSError:
        return False


async def closed_by_server(reader, timeout=2.0):
    try:
        return await asyncio.wait_for(reader.read(1), timeout) == b""
    except (asyncio.TimeoutError, ConnectionError):
        return False


async def main():
    V6 = have_v6()
    sfu.TCP_FIRST = 0.6
    server = sfu.Sfu("127.0.0.1", port=0, public_ip6="::1" if V6 else "")
    await server.start("127.0.0.1")
    call = {"id": 4}
    loop = asyncio.get_running_loop()
    tcp_port = server.tcp_port_bound

    cands = server.candidates()
    kinds = {(c["protocol"], ":" in c["ip"], c.get("tcptype")) for c in cands}
    check("candidates: UDP v4 and ICE-TCP passive v4 are announced (ids unique, tcp ones have a lower priority)",
          ("udp", False, None) in kinds and ("tcp", False, "passive") in kinds and len({c["id"] for c in cands}) == len(cands)
          and max(int(c["priority"]) for c in cands if c["protocol"] == "tcp") < min(int(c["priority"]) for c in cands if c["protocol"] == "udp")
          and all(int(c["port"]) == (tcp_port if c["protocol"] == "tcp" else server.port) for c in cands))
    check("ssltcp candidates are announced next to the plain TCP ones (same port, lower priority)",
          {(c["protocol"], int(c["port"])) for c in cands} >= {("ssltcp", tcp_port), ("tcp", tcp_port)}
          and max(int(c["priority"]) for c in cands if c["protocol"] == "ssltcp") < min(int(c["priority"]) for c in cands if c["protocol"] == "tcp"))
    check("a TCP listener is up on the UDP port number (or the fallback it announced)", tcp_port and server.tcp_servers)
    if V6:
        check("candidates: UDP v6 and ICE-TCP passive v6 are announced", ("udp", True, None) in kinds and ("tcp", True, "passive") in kinds
              and server.mux.udp6 is not None)

    # ---- A: UDP/IPv4 ----
    A = Peer("a", 7000)
    await loop.create_datagram_endpoint(lambda: A, local_addr=("127.0.0.1", 0))
    check("UDP/IPv4: ICE + DTLS-SRTP", await bring_up(server, call, A, ("127.0.0.1", server.port)) is not None)

    # ---- B: ICE-TCP ----
    B = Peer("b", 7100)
    reader, writer = await asyncio.open_connection("127.0.0.1", tcp_port)
    B.transport = TcpShim(writer)
    rd = asyncio.ensure_future(tcp_reader(B, reader, ("127.0.0.1", tcp_port)))
    check("ICE-TCP: framed STUN, DTLS and SRTP through one connection", await bring_up(server, call, B, ("127.0.0.1", tcp_port)) is not None)
    sb = next(s for s in server.by_ufrag.values() if s.user_id == 7100)
    check("the session's pair is the TCP one (3-tuple address)", len(sb.addr) == 3 and sb.addr[2] == "tcp" and sb.ready)

    # ---- C: UDP/IPv6 ----
    C = None
    if V6:
        C = Peer("c", 7200)
        await loop.create_datagram_endpoint(lambda: C, local_addr=("::1", 0), family=socket.AF_INET6)
        check("UDP/IPv6: ICE + DTLS-SRTP", await bring_up(server, call, C, ("::1", server.port)) is not None)
        sc = next(s for s in server.by_ufrag.values() if s.user_id == 7200)
        check("the session's pair is the IPv6 one", ":" in sc.addr[0] and len(sc.addr) == 2)

    # ---- media and data channel across all transports ----
    peers = [p for p in (A, B, C) if p is not None]

    def audio(p, seq):
        return struct.pack(">BBHII", 0x80, 111, seq, 960 * seq, p.ssrc) + b"opus" + bytes([seq & 255])
    for seq in range(1, 6):
        for p in peers:
            p.transport.sendto(p.out.protect(audio(p, seq), 0), ("127.0.0.1", server.port) if p is A else
                               ("127.0.0.1", tcp_port) if p is B else ("::1", server.port))
        await asyncio.sleep(0.05)
    check("audio of everybody reaches everybody else, whatever the transport (SSRC, payload intact)",
          await until(lambda: all({struct.unpack_from(">I", x, 8)[0] for x in p.rtp} == {q.ssrc for q in peers if q is not p}
                                  for p in peers)))
    A.sctp.start(0.0)
    B.sctp.start(5.0)
    check("SCTP data channel up with every client (inside DTLS inside the TCP framing too)",
          await until(lambda: A.sctp.established and B.sctp.established and all(s.sctp is not None and s.sctp.established
                                                                               for s in server.by_ufrag.values())))
    B.sctp.send(0, 51, json.dumps({"colibriClass": "ping"}).encode())
    check("a data channel message over ICE-TCP gets its answer", await until(lambda: {"colibriClass": "pong"} in B.msgs))

    # ---- D: ssltcp (libwebrtc pseudo-TLS hello, then the same frames) ----
    D = Peer("d", 7300)
    rdd, wd = await asyncio.open_connection("127.0.0.1", tcp_port)
    wd.write(sfu.SSL_CLIENT_HELLO)
    await wd.drain()
    got_hello = await asyncio.wait_for(rdd.readexactly(len(sfu.SSL_SERVER_HELLO)), 3)
    check("ssltcp: the fixed ClientHello is answered with the fixed ServerHello (79 bytes)",
          len(sfu.SSL_CLIENT_HELLO) == 72 and len(sfu.SSL_SERVER_HELLO) == 79 and got_hello == sfu.SSL_SERVER_HELLO)
    D.transport = TcpShim(wd)
    rdd_task = asyncio.ensure_future(tcp_reader(D, rdd, ("127.0.0.1", tcp_port)))
    check("ssltcp: ICE + DTLS-SRTP after the hello", await bring_up(server, call, D, ("127.0.0.1", tcp_port)) is not None)
    for seq in range(1, 4):
        D.transport.sendto(D.out.protect(audio(D, seq), 0), ("127.0.0.1", tcp_port))
        A.transport.sendto(A.out.protect(audio(A, 20 + seq), 0), ("127.0.0.1", server.port))
        await asyncio.sleep(0.05)
    check("ssltcp: audio from the ssltcp client reaches the UDP client (and the other way round)",
          await until(lambda: any(struct.unpack_from(">I", x, 8)[0] == D.ssrc for x in A.rtp))
          and await until(lambda: any(struct.unpack_from(">I", x, 8)[0] == A.ssrc for x in D.rtp)))
    rdd_task.cancel()
    wd.close()
    r4, w4 = await asyncio.open_connection("127.0.0.1", tcp_port)
    w4.write(sfu.SSL_CLIENT_HELLO[:-1] + b"\x00")                      # a hello with one wrong byte
    await w4.drain()
    check("ssltcp: a hello that differs from the fixed one closes the connection (no answer)", await closed_by_server(r4))
    r5, w5 = await asyncio.open_connection("127.0.0.1", tcp_port)
    w5.write(sfu.SSL_CLIENT_HELLO[:30])                                 # a hello that never completes
    await w5.drain()
    check("ssltcp: a half hello is dropped at the first-packet deadline", await closed_by_server(r5, 3.0))

    # ---- RTP header extensions: what a receiver gets ----
    def ext_pkt(seq, elems, two=False, cc=0):
        body = b""
        for eid, data in elems:
            body += (bytes([eid, len(data)]) if two else bytes([(eid << 4) | (len(data) - 1)])) + data
        body += b"\0" * (-len(body) % 4)
        head = struct.pack(">BBHII", 0x80 | (0x10 if elems else 0) | cc, 111, seq, 960 * seq, A.ssrc) + b"\xaa\xbb\xcc\xdd" * cc
        if elems:
            head += struct.pack(">HH", 0x1000 if two else 0xBEDE, len(body) // 4) + body
        return head + b"opus!"
    mon0 = int(__import__("time").monotonic() * 262144) & 0xFFFFFF
    SEND = [(1, b"\x85"), (5, b"ab"), (2, b"\x11\x22\x33")]            # audio level, a foreign element (mid), a sender's abs-send-time
    for pk in (ext_pkt(10, SEND), ext_pkt(11, []), ext_pkt(12, [(1, b"\x07"), (9, b"xyz"), (3, b"\x00\x00")], two=True),
               ext_pkt(13, SEND, cc=2)):
        A.transport.sendto(A.out.protect(pk, 0), ("127.0.0.1", server.port))
        await asyncio.sleep(0.05)
    await until(lambda: sum(1 for x in B.rtp if struct.unpack_from(">H", x, 2)[0] in (10, 11, 12, 13)
                            and struct.unpack_from(">I", x, 8)[0] == A.ssrc) >= 4)
    gb = {struct.unpack_from(">H", x, 2)[0]: x for x in B.rtp if struct.unpack_from(">I", x, 8)[0] == A.ssrc}

    def idset(x):
        h = sfu.rtp_header_len(x)
        return {e for e in range(1, 15) if sfu.rtp_ext(x, e) is not None}, x[h:]
    ids10, pl10 = idset(gb[10])
    check("extensions: the foreign element is removed, audio level kept, abs-send-time and transport-cc present",
          ids10 == {1, 2, 3} and sfu.rtp_ext(gb[10], 1) == b"\x85" and pl10 == b"opus!")
    ab = int.from_bytes(sfu.rtp_ext(gb[10], 2), "big")
    check("extensions: abs-send-time is the SFU's clock, not the sender's value",
          ab != 0x112233 and (ab - mon0) % (1 << 24) < 262144 * 5)
    ids11, pl11 = idset(gb[11])
    check("extensions: a packet without any extension gets abs-send-time and transport-cc; payload intact",
          ids11 == {2, 3} and pl11 == b"opus!")
    tws = [struct.unpack(">H", sfu.rtp_ext(gb[k], 3))[0] for k in (10, 11, 12, 13)]
    check("extensions: the transport-cc number is the SFU's own counter for this receiver (strictly increasing)",
          all(b > a for a, b in zip(tws, tws[1:])) and tws[1] - tws[0] >= 1)
    ids12, pl12 = idset(gb[12])
    check("extensions: a two-byte-form sender block is rewritten as one-byte form, unknown element dropped",
          ids12 == {1, 2, 3} and sfu.rtp_ext(gb[12], 1) == b"\x07" and pl12 == b"opus!"
          and struct.unpack_from(">H", gb[12], 12)[0] == 0xBEDE)
    check("extensions: CSRC list survives the rewrite", gb[13][12:20] == b"\xaa\xbb\xcc\xdd" * 2 and idset(gb[13])[0] == {1, 2, 3}
          and idset(gb[13])[1] == b"opus!")

    # ---- a lost TCP connection ----
    writer.close()
    rd.cancel()
    check("closing the TCP connection frees the pair (no stale address)",
          await until(lambda: sb.addr is None and not any(len(a) == 3 for a in server.by_addr) and not server.mux.tcp))

    # ---- safeguards ----
    r1, w1 = await asyncio.open_connection("127.0.0.1", tcp_port)
    w1.write(struct.pack(">H", 8) + b"\x80GARBAGE")                       # RTP-looking junk before any STUN
    await w1.drain()
    check("a connection that starts with something else than STUN is closed", await closed_by_server(r1))
    r2, w2 = await asyncio.open_connection("127.0.0.1", tcp_port)
    w2.write(struct.pack(">H", 0xFFFF))
    await w2.drain()
    check("an oversize frame closes the connection", await closed_by_server(r2))
    r3, w3 = await asyncio.open_connection("127.0.0.1", tcp_port)
    check("a silent connection is dropped after the first-packet deadline", await closed_by_server(r3, 3.0))
    conns = [await asyncio.open_connection("127.0.0.1", tcp_port) for _ in range(sfu.TCP_MAX_PER_IP + 2)]
    check("at most TCP_MAX_PER_IP connections per address (the excess is closed at once)",
          await closed_by_server(conns[-1][0], 0.4) and await closed_by_server(conns[-2][0], 0.4)
          and not conns[0][1].is_closing())
    for r, w in conns:
        w.close()

    # ---- H.265 ----
    def h265(*b):
        return struct.pack(">BBHII", 0x80, 98, 1, 1, 1) + bytes(b) + b"zz"
    nal = lambda t: bytes([t << 1, 1])
    ap = nal(48) + struct.pack(">H", 3) + nal(34) + b"x" + struct.pack(">H", 3) + nal(1) + b"y"
    fu = lambda start, t: nal(49) + bytes([(0x80 if start else 0) | t])
    check("H.265: IRAP / VPS / SPS / PPS and an AP containing one are switch points; slices and FU middles are not",
          all(sim.h265_parse(h265(*x), 12)["key"] for x in (nal(19), nal(21), nal(32), nal(33), nal(34), ap, fu(True, 19)))
          and not any(sim.h265_parse(h265(*x), 12)["key"] for x in (nal(1), nal(0), fu(False, 19), fu(True, 1))))
    src = sim.Source([10, 20], codecs={98: "h265"})
    f = sim.Forwarder(src)
    f.set_target(0)
    pk = lambda seq, ssrc, *b: struct.pack(">BBHII", 0x80, 98, seq, 9000 + seq, ssrc) + bytes(b)
    check("H.265 forwarder: starts at an IRAP, switches layers at the next one, base SSRC and continuous sequence numbers",
          f.process(0, pk(1, 10, *nal(1), 1), 1, 1.0) is None and f.process(0, pk(2, 10, *nal(19), 1), 2, 1.0) is not None
          and (f.set_target(1) or True) and f.process(1, pk(50, 20, *nal(1), 1), 50, 1.1) is None
          and struct.unpack_from(">H", f.process(1, pk(51, 20, *nal(19), 1), 51, 1.2)[0], 2)[0] == 3)
    check("payload type name 'HEVC' / 'H265' is understood", sfu.payload_codecs({"payload-types": [
        {"id": 96, "name": "H265"}, {"id": 97, "name": "HEVC"}]}) == {100: "vp8", 96: "h265", 97: "h265"})

    # ---- normalize_ext on its own ----
    base = struct.pack(">BBHII", 0x80, 111, 1, 1, 5)
    full = sfu.normalize_ext(base + b"zz")
    check("normalize_ext: idempotent, and an already normal packet comes back unchanged",
          sfu.normalize_ext(full) == full and sfu.normalize_ext(full) is full)
    bad = struct.pack(">BBHII", 0x90, 111, 1, 1, 5) + struct.pack(">HH", 0xBEDE, 9) + b"\x10\x85\0\0"
    check("normalize_ext: a block longer than the packet / an element running past it is refused (None)",
          sfu.normalize_ext(bad) is None and sfu.normalize_ext(b"\x80\x6f") is None
          and sfu.normalize_ext(struct.pack(">BBHII", 0x90, 111, 1, 1, 5) + struct.pack(">HH", 0xBEDE, 1) + b"\x1f\x01\x02\x03") is None)
    odd = struct.pack(">BBHII", 0x90, 111, 1, 1, 5) + struct.pack(">HH", 0x1234, 1) + b"\1\2\3\4" + b"pay"
    n = sfu.normalize_ext(odd)
    check("normalize_ext: a non-RFC 8285 extension block is dropped and replaced", n is not None and n.endswith(b"pay")
          and sfu.rtp_ext(n, 2) is not None and sfu.rtp_ext(n, 3) is not None)

    server.close()


asyncio.run(main())
print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
