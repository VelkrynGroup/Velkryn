"""Smoke test: simulcast layer selection, SCTP data channel and SR / RR in sfu.py, against fake tgcalls clients.

S sends simulcast video (SIM 3000/3002/3004, RTX 3001/3003/3005, VP8) + audio; R1 / R2 receive.
Run with:  python3 tools/tests/test_sfu_simulcast_smoke.py
"""
import asyncio
import json
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.rtcp as rtcp
import velkryn.methods.phone.sctp as sctp
import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.simulcast as sim
import velkryn.methods.phone.turn as stun

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


# ---------------------------------------------------------------- units: rtcp / vp8 / forwarder
def unit_tests():
    st = rtcp.RxStats(90000)
    for seq in (1, 2, 4, 5):                                   # 3 never arrives
        st.update(seq, 0, seq * 3000, seq * 0.033)
    b = rtcp.parse_blocks(st.block(77, 1.0), 0, 1)[0]
    check("RxStats: 1 of 5 lost -> fraction 51/256, cumulative 1, highest 5", b["ssrc"] == 77 and b["lost"] == 1
          and b["ext_seq"] == 5 and b["fraction"] == (1 << 8) // 5)
    st.on_sr(0x1234, 0x56789ABC, 1.0)
    b = rtcp.parse_blocks(st.block(77, 1.5), 0, 1)[0]
    check("RxStats: LSR = middle 32 NTP bits, DLSR in 1/65536 s", b["lsr"] == 0x12345678 and abs(b["dlsr"] - 32768) < 4)
    sr = rtcp.build_sr(9, 10, 20, 30, 40, 50, "x@y")
    parts = rtcp.split(sr)
    p = rtcp.parse_sr(parts[0][2])
    check("SR + SDES round trip", [x[0] for x in parts] == [200, 202] and p["rtp_ts"] == 30 and p["packets"] == 40
          and p["octets"] == 50 and rtcp.parse_sdes(parts[1][2]) == {9: "x@y"})
    rr = rtcp.parse_rr(rtcp.build_rr([rtcp.build_block(5, 12, -3, 70000, 9, 1, 2)]))
    check("RR round trip incl. negative cumulative loss", rr["blocks"][0]["lost"] == -3 and rr["blocks"][0]["fraction"] == 12
          and rr["blocks"][0]["ext_seq"] == 70000)
    check("RTT from LSR / DLSR", abs(rtcp.rtt_from_block({"lsr": 5, "dlsr": 6554}, {5: 10.0}, 10.3) - 0.2) < 0.01)

    def vp8(ssrc, seq, ts, pid, tl0, key, start=True, filler=b"x"):
        d = bytes([0x80 | (0x10 if start else 0), 0xC0, 0x80 | (pid >> 8), pid & 0xFF, tl0])
        return struct.pack(">BBHII", 0x80, 100, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + d + bytes([0 if key else 1]) + filler

    h = sim.vp8_parse(vp8(1, 1, 1, 300, 7, True), 12)
    check("VP8 descriptor: keyframe start, 15-bit PictureID, TL0PICIDX",
          h["key"] and h["pic"][2] == 300 and h["pic"][1] == 2 and h["tl0"][1] == 7
          and not sim.vp8_parse(vp8(1, 1, 1, 300, 7, False), 12)["key"]
          and not sim.vp8_parse(vp8(1, 1, 1, 300, 7, True, start=False), 12)["key"])
    src = sim.Source([10, 20, 30])
    f = sim.Forwarder(src)
    f.set_target(0)
    check("nothing is forwarded before a keyframe of the wanted layer",
          f.process(0, vp8(10, 100, 9000, 5, 1, False), 100, 1.0) is None
          and f.process(1, vp8(20, 500, 9000, 50, 1, True), 500, 1.0) is None)
    out = []
    for i, (key, seq) in enumerate(((True, 100), (False, 101), (False, 102))):
        out.append(f.process(0, vp8(10, seq, 9000 + 3000 * i, 5 + i, 1, key), seq, 1.0 + i * 0.033))
    f.set_target(2)
    src.sr[0], src.sr[2] = (1000.0, 9000), (1000.0, 70000)
    sw = [f.process(2, vp8(30, 800, 70000 + 3000 * 3, 900, 4, False), 800, 1.1),            # delta of the new layer
          f.process(0, vp8(10, 103, 9000 + 9000, 8, 1, False), 103, 1.1),                    # old layer goes on
          f.process(2, vp8(30, 801, 70000 + 9000, 901, 4, True), 801, 1.12),                 # keyframe: switch
          f.process(2, vp8(30, 802, 70000 + 12000, 902, 4, False), 802, 1.15),
          f.process(0, vp8(10, 104, 9000 + 12000, 9, 1, False), 104, 1.16)]                   # old layer is dropped now
    check("switch only on the keyframe; old layer flows until then, then is dropped",
          sw[0] is None and sw[1] is not None and sw[2] is not None and sw[3] is not None and sw[4] is None)
    seqs = [struct.unpack_from(">H", x[0], 2)[0] for x in out + sw[1:4]]
    pids = [sim.vp8_parse(x[0], 12)["pic"][2] for x in out + sw[1:4]]
    tss = [struct.unpack_from(">I", x[0], 4)[0] for x in out + sw[1:4]]
    check("rewritten stream: base SSRC, sequence numbers +1 across the switch",
          all(struct.unpack_from(">I", x[0], 8)[0] == 10 for x in out + sw[1:4]) and seqs == list(range(100, 106)))
    check("rewritten stream: PictureID +1 across the switch", pids == [5, 6, 7, 8, 9, 10])
    check("rewritten stream: RTP timestamps strictly increasing, gap follows the SR time base",
          all(b > a for a, b in zip(tss, tss[1:])) and tss[4] - tss[3] == 1 and tss[5] - tss[4] == 3000)
    src_of = f.source_of(104)
    check("NACK mapping: out seq -> layer and original sequence number", src_of[0] == 2 and src_of[1] == 801
          and f.source_of(101)[:2] == (0, 101))
    f.set_target(None)
    check("pause stops forwarding and the resume needs a new keyframe", f.cur is None
          and (f.set_target(2) or f.process(2, vp8(30, 803, 1, 903, 4, False), 803, 2.0) is None))
    for _ in range(2):
        f.on_loss(120)
    check("loss reports lower the layer cap, quiet reports raise it again", f.cap == 1
          and (all(f.on_loss(0) is None for _ in range(8)) and f.cap == 2))
    check("pick_layer", sim.pick_layer([180, 360, 720], 720) == 2 and sim.pick_layer([180, 360, 720], 400) == 1
          and sim.pick_layer([180, 360, 720], 100) == 0)
    c = sfu.Constraints()
    c.update({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 0},
              "constraints": {"e1": {"minHeight": 0, "maxHeight": 360}}, "onStageEndpoints": ["e2"]})
    check("ReceiverVideoConstraints parsed", c.received and c.default == (0, 0) and c.per == {"e1": (0, 360)}
          and c.on_stage == {"e2"})


# ---------------------------------------------------------------- fake clients
TW = [1000]


def vp8_rtp(ssrc, seq, ts, pid, tl0, key, start, marker, tag, pt=100):
    """VP8 packet with a transport-wide-cc header extension (the sender's own number: the SFU rewrites it per receiver)."""
    d = bytes([0x80 | (0x10 if start else 0), 0xC0, 0x80 | (pid >> 8), pid & 0xFF, tl0])
    TW[0] += 1
    ext = struct.pack(">HH", 0xBEDE, 1) + bytes([(sfu.TWCC_EXT_ID << 4) | 1, (TW[0] >> 8) & 0xFF, TW[0] & 0xFF, 0])
    return struct.pack(">BBHII", 0x90, (0x80 if marker else 0) | pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) \
        + ext + d + bytes([0 if key else 1]) + tag


class Peer(asyncio.DatagramProtocol):
    def __init__(self, name, ssrc, groups=(), endpoint=None):
        self.name, self.ssrc, self.groups, self.endpoint = name, ssrc, list(groups), endpoint
        self.cert = sfu.make_certificate()
        self.ufrag, self.pwd = f"{name}u", f"{name}-password-123456"
        self.q = asyncio.Queue()
        self.dtls = self.out = self.inn = self.transport = self.srv_addr = None
        self.rtp, self.rtcp, self.msgs, self.dcep = [], [], [], []
        self.sctp = sctp.Sctp(lambda d: self.dtls.write(d) if self.dtls else None, self._on_msg)

    def _on_msg(self, sid, ppid, data):
        if ppid == sctp.PPID_DCEP:
            self.dcep.append((sid, data))
        elif ppid in (51, 56):
            self.msgs.append((sid, json.loads(data.decode())))

    def connection_made(self, t):
        self.transport = t

    def datagram_received(self, data, addr):
        b = data[0]
        if b < 4:
            self.q.put_nowait(data)
        elif 20 <= b <= 63:
            if self.dtls is not None:
                self.dtls.feed(data)
        elif self.inn is not None:
            if 192 <= data[1] <= 223:
                plain = self.inn.unprotect_rtcp(data)
                if plain is not None:
                    self.rtcp.append(plain)
            else:
                r = self.inn.unprotect(data)
                if r is not None:
                    self.rtp.append(r[0])

    def params(self):
        d = {"ufrag": self.ufrag, "pwd": self.pwd, "ssrc": self.ssrc,
             "fingerprints": [{"hash": "sha-256", "setup": "passive", "fingerprint": self.cert[2]}]}
        if self.groups:
            d["ssrc-groups"] = self.groups
        if self.endpoint:
            d["endpoint"] = self.endpoint
        return d

    def send_rtp(self, pkt):
        self.transport.sendto(self.out.protect(pkt, 0), self.srv_addr)

    def send_rtcp(self, pkt):
        self.transport.sendto(self.out.protect_rtcp(pkt), self.srv_addr)

    def jsend(self, obj, sid=0):
        self.sctp.send(sid, 51, json.dumps(obj).encode())

    def rtcp_of(self, pt, fmt=None):
        return [p for p in self.rtcp if p[1] == pt and (fmt is None or (p[0] & 0x1F) == fmt)]

    def media(self, ssrc=None):
        out = []
        for p in self.rtp:
            if (p[1] & 0x7F) in (100, 101) and (ssrc is None or struct.unpack_from(">I", p, 8)[0] == ssrc):
                out.append(p)
        return out


async def bring_up(server, call, peer, addr):
    ans = await server.join(call, {"user_id": peer.ssrc, "source": peer.ssrc}, peer.params())
    tr = peer.srv = ans["transport"]
    peer.srv_addr = addr
    peer.dtls = sfu.Dtls(True, peer.cert, tr["fingerprints"][0]["fingerprint"],
                         lambda d: peer.transport.sendto(d, addr),
                         lambda out, inn: (setattr(peer, "out", out), setattr(peer, "inn", inn)),
                         on_data=peer.sctp.feed)
    req = stun.build(stun.BINDING_REQ, os.urandom(12), [(stun.A_USERNAME, f"{tr['ufrag']}:{peer.ufrag}".encode())],
                     key=tr["pwd"].encode())
    peer.transport.sendto(req, addr)
    chk = None
    for _ in range(60):
        chk = await peer.q.get()
        m = stun.parse(chk)
        if m and m[0] == stun.BINDING_REQ:
            peer.transport.sendto(stun.build(stun.BINDING_OK, m[1], [], key=peer.pwd.encode()), addr)
            break
    for _ in range(100):
        if peer.out and any(s.srtp_out for s in server.by_ufrag.values() if s.user_id == peer.ssrc):
            break
        await asyncio.sleep(0.05)
    return peer.out is not None


async def until(cond, timeout=4.0, step=0.05):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if cond():
            return True
        await asyncio.sleep(step)
    return bool(cond())


def info(pkt):
    h = sim.vp8_parse(pkt, sim.header_len(pkt))
    return (struct.unpack_from(">H", pkt, 2)[0], struct.unpack_from(">I", pkt, 4)[0], h["pic"][2], h["key"], pkt[-2:])


async def main():
    server = sfu.Sfu("127.0.0.1", port=0)
    await server.start("127.0.0.1")
    call = {"id": 9}
    addr = ("127.0.0.1", server.port)
    LAY, RTX = [3000, 3002, 3004], [3001, 3003, 3005]
    groups = [{"semantics": "SIM", "sources": LAY}] + [{"semantics": "FID", "sources": [a, b]} for a, b in zip(LAY, RTX)]
    S = Peer("s", 5000, groups, endpoint="ep-S")
    R1, R2 = Peer("r1", 2000), Peer("r2", 2100)
    loop = asyncio.get_running_loop()
    for p in (S, R1, R2):
        await loop.create_datagram_endpoint(lambda p=p: p, local_addr=("127.0.0.1", 0))

    async def ticker():
        while True:
            for p in (S, R1, R2):
                p.sctp.tick()
            await asyncio.sleep(0.05)
    tk = asyncio.ensure_future(ticker())

    ans = None
    check("simulcast sender joins, DTLS-SRTP up", await bring_up(server, call, S, addr))
    ss = next(x for x in server.by_ufrag.values() if x.user_id == 5000)
    check("SIM group recognised: 3 layers, base = first source, RTX map", ss.sim is not None and ss.sim.ssrcs == LAY
          and ss.sim.base == 3000 and ss.rtx_of == dict(zip(RTX, LAY)) and ss.endpoint == "ep-S")
    check("receivers join", await bring_up(server, call, R1, addr) and await bring_up(server, call, R2, addr))

    # ---- SCTP: the server opens the association (nobody else did), data channel messages flow ----
    S.sctp.start(0.0)                                        # S behaves like a client that connects itself ...
    R1.sctp.start(5.0)                                       # ... R1 / R2 wait for the server's INIT
    R2.sctp.start(5.0)
    check("SCTP association established with all three clients (client-initiated and server-initiated)",
          await until(lambda: all(x.sctp.established for x in (S, R1, R2))
                      and all(x.sctp is not None and x.sctp.established for x in server.by_ufrag.values())))
    S.sctp.send(2, sctp.PPID_DCEP, struct.pack(">BBHIHH", 3, 0, 0, 0, 4, 0) + b"data")
    check("DCEP OPEN is acknowledged (DATA_CHANNEL_ACK on the same stream)",
          await until(lambda: S.dcep == [(2, b"\x02")]))
    check("SenderVideoConstraints reaches the sender; after the DCEP OPEN it is sent on the stream the client opened",
          await until(lambda: any(m.get("colibriClass") == "SenderVideoConstraints" for _, m in S.msgs)))

    # ---- the sender: 3 layers, keyframes every 10 frames and on PLI, optional dropped packet ----
    state = {"frame": 0, "pli": set(), "drop": None, "run": True, "sent": {}}
    seqs = {0: 100, 1: 500, 2: 900}

    async def sender():
        while state["run"]:
            f = state["frame"]
            for pli in S.rtcp_of(206, 1):
                m = struct.unpack_from(">I", pli, 8)[0]
                if m in LAY:
                    state["pli"].add(LAY.index(m))
            S.rtcp.clear() if len(S.rtcp) > 400 else None
            for li, ssrc in enumerate(LAY):
                key = f % 10 == 0 or li in state["pli"]
                tag = b"p" * (100, 500, 1100)[li] + b"%d%d" % (li, f % 10)       # bigger layers cost more bit rate
                for part in range(2):                         # two packets per frame
                    seq = seqs[li]
                    seqs[li] += 1
                    pkt = vp8_rtp(ssrc, seq, 1000 * (li + 1) + 3000 * f, 10 * (li + 1) ** 3 + f, 5 + li, key, part == 0, part == 1, tag)
                    state["sent"][(ssrc, seq)] = pkt
                    if state["drop"] == (li, seq):
                        state["drop"] = None
                        state["dropped"] = (ssrc, seq)
                        continue
                    S.send_rtp(pkt)
            state["pli"].clear()
            state["frame"] += 1
            await asyncio.sleep(0.033)
    st = asyncio.ensure_future(sender())
    S.rtcp.clear()

    # ---- R1 wants 720p, R2 wants 180p ----
    R1.jsend({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 0},
              "constraints": {"ep-S": {"minHeight": 0, "maxHeight": 720}}})
    R2.jsend({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 180}})
    await asyncio.sleep(2.0)
    m1, m2 = R1.media(), R2.media()
    check("both receivers get ONE stream under the base SSRC",
          len(m1) > 20 and len(m2) > 20 and {struct.unpack_from(">I", p, 8)[0] for p in m1 + m2} == {3000})
    check("R1 gets the 720p layer, R2 the 180p layer (payload tags)", {info(p)[4][:1] for p in m1[-20:]} == {b"2"}
          and {info(p)[4][:1] for p in m2[-20:]} == {b"0"})
    check("first forwarded packet is a keyframe", info(m1[0])[3] and info(m2[0])[3])
    sq = [info(p)[0] for p in m1]
    check("R1: sequence numbers are contiguous", all(((b - a) & 0xFFFF) == 1 for a, b in zip(sq, sq[1:])))
    ideal = [m["videoConstraints"]["idealHeight"] for _, m in S.msgs if m.get("colibriClass") == "SenderVideoConstraints"]
    check("sender is told the tallest picture anybody wants (720)", ideal and ideal[-1] == 720)

    # ---- R2 asks for more: a switch on a keyframe, the stream stays continuous ----
    n_before = len(R2.media())
    R2.jsend({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 720}})
    await asyncio.sleep(1.5)
    m2 = R2.media()
    tags = [info(p)[4][:1] for p in m2]
    first2 = next((i for i, t in enumerate(tags) if t == b"2"), None)
    check("R2 switched from layer 0 to layer 2", first2 is not None and tags[:first2] and set(tags[:first2]) == {b"0"}
          and set(tags[first2:]) == {b"2"})
    sq = [info(p)[0] for p in m2]
    pid = [info(p)[2] for p in m2]
    ts = [info(p)[1] for p in m2]
    check("R2: sequence numbers contiguous across the switch", all(((b - a) & 0xFFFF) == 1 for a, b in zip(sq, sq[1:])))
    check("R2: PictureID never goes backwards / jumps across the switch",
          all(((b - a) & 0x7FFF) in (0, 1) for a, b in zip(pid, pid[1:])))
    check("R2: RTP timestamps never go backwards across the switch",
          all(((b - a) & 0xFFFFFFFF) < 0x80000000 for a, b in zip(ts, ts[1:])))
    check("the switch packet is a keyframe", info(m2[first2])[3])

    # ---- sender reports are forwarded, rewritten for the stream the receiver gets ----
    R1.rtcp.clear(); R2.rtcp.clear()
    msw, lsw = rtcp.ntp_now()
    sr_ts = 1000 * 3 + 3000 * (state["frame"] - 1)                # the RTP time of the newest layer-2 frame
    S.send_rtcp(rtcp.build_sr(3004, msw, lsw, sr_ts, 50, 5000))
    S.send_rtcp(rtcp.build_sr(3000, msw, lsw, 123000, 40, 4000))
    S.send_rtcp(rtcp.build_sr(5000, msw, lsw, 960000, 400, 40000))        # audio
    await until(lambda: len(R1.rtcp_of(200)) >= 2, 2)
    srs = [rtcp.parse_sr(rtcp.split(p)[0][2]) for p in R1.rtcp_of(200)]
    check("R1 gets the SR of the layer it receives (rewritten to the base SSRC, own counts) and the audio SR, not the other layers'",
          sorted(x["ssrc"] for x in srs) == [3000, 5000]
          and all(x["ntp_msw"] == msw for x in srs))
    v = next(x for x in srs if x["ssrc"] == 3000)
    last = [p for p in R1.media() if info(p)[4][:1] == b"2"][-1]
    d = (struct.unpack_from(">I", last, 4)[0] - v["rtp_ts"]) & 0xFFFFFFFF
    check("forwarded SR: RTP timestamp is in the time base of the forwarded media (within a few frames of it)",
          d < 3000 * 12 or d > 0xFFFFFFFF - 3000 * 3)
    check("forwarded SR: packet / octet counts are those of the forwarded stream, not the sender's",
          v["packets"] != 50 and v["packets"] > 20)
    cn = [rtcp.parse_sdes(sub) for p in R1.rtcp_of(200) for pt, _, sub in rtcp.split(p) if pt == 202]
    check("forwarded SR carries one stable CNAME per participant (lip sync)", cn and all(set(c.values()) == {"5000@velkryn"} for c in cn))

    # ---- the SFU's own receiver reports to the sender ----
    ok_rr = await until(lambda: any(rtcp.parse_rr(p)["blocks"] for p in S.rtcp_of(201)), 2.5)
    blocks = {b["ssrc"]: b for p in S.rtcp_of(201) for b in rtcp.parse_rr(p)["blocks"]}
    check("SFU sends the sender RR blocks for every SSRC it received (media layers + audio)", ok_rr and
          {3000, 3002, 3004} <= set(blocks) and all(b["ext_seq"] > 0 for b in blocks.values()))
    def echoed():
        return any(b["lsr"] == rtcp.ntp_mid(msw, lsw) and b["dlsr"] < 65536 * 3
                   for p in S.rtcp_of(201) for b in rtcp.parse_rr(p)["blocks"])
    check("RR echoes the SR: LSR = middle NTP bits, DLSR small", await until(echoed, 2.5))

    # ---- R1 reports: RTT from LSR / DLSR of the forwarded SR, loss lowers the layer ----
    mid = rtcp.ntp_mid(msw, lsw)
    R1.send_rtcp(rtcp.build_rr([rtcp.build_block(3000, 0, 0, 5000, 10, mid, 0)], 2000))
    s1 = next(x for x in server.by_ufrag.values() if x.user_id == 2000)
    check("receiver's RR -> RTT is measured (seconds, plausible)", await until(lambda: 3000 in s1.rtt) and 0 <= s1.rtt[3000] < 5)
    for _ in range(2):
        R1.send_rtcp(rtcp.build_rr([rtcp.build_block(3000, 120, 50, 5000, 10, 0, 0)], 2000))
        await asyncio.sleep(0.05)
    fw = s1.fwds[ss]
    check("two lossy RRs (47 %) lower the layer cap of that receiver", await until(lambda: fw.cap == 1))
    check("... and R1 is moved to layer 1 on a keyframe", await until(lambda: {info(p)[4][:1] for p in R1.media()[-6:]} == {b"1"}, 3))
    for _ in range(8):
        R1.send_rtcp(rtcp.build_rr([rtcp.build_block(3000, 0, 50, 6000, 10, 0, 0)], 2000))
        await asyncio.sleep(0.02)
    check("eight clean RRs raise it back; R1 returns to layer 2", await until(lambda: fw.cap == 2 and {info(p)[4][:1] for p in R1.media()[-6:]} == {b"2"}, 3))
    stats = next(r for r in server.stats() if r["user"] == 2000)
    check("stats(): RTT and layers visible", 3000 in stats["rtt_ms"] and stats["layers"]["ep-S"]["cap"] == 2)

    # ---- NACK from a receiver: answered through the sequence mapping ----
    got = R1.media()
    target = info(got[-5])
    R1.rtp.clear()
    R1.send_rtcp(struct.pack(">BBHIIHH", 0x81, 205, 3, 2000, 3000, target[0], 0))
    check("NACK for the forwarded stream is answered (same sequence number, rewritten, original payload)",
          await until(lambda: any(info(p)[0] == target[0] for p in R1.media()), 2)
          and info(next(p for p in R1.media() if info(p)[0] == target[0]))[4] == target[4])

    # ---- hole in the sender's uplink: NACK to the sender, RTX is unwrapped and forwarded ----
    S.rtcp.clear()
    R1.rtp.clear()
    state["drop"] = (2, seqs[2] + 3)
    await until(lambda: "dropped" in state, 2)
    ds, dseq = state["dropped"]
    check("a hole in layer 2's uplink is NACKed to the sender (media SSRC of the layer)",
          await until(lambda: any(struct.unpack_from(">I", p, 8)[0] == ds and struct.unpack_from(">H", p, 12)[0] == dseq
                                  for p in S.rtcp_of(205, 1)), 2))
    orig = state["sent"][(ds, dseq)]
    h = sim.header_len(orig)
    rtxpkt = struct.pack(">BBHII", 0x80, 101, 60000, 5, RTX[2]) + struct.pack(">H", dseq) + orig[h:]
    S.send_rtp(rtxpkt)
    await asyncio.sleep(0.5)
    tg = orig[-2:]
    sqs = [info(p)[0] for p in R1.media()]
    us = sorted(set(sqs))
    check("RTX of the layer is unwrapped: R1 gets the missing packet as media (PT 100), no hole left",
          any(info(p)[4] == tg and p[1] & 0x7F == 100 for p in R1.media()) and len(us) > 20
          and all(b - a == 1 for a, b in zip(us, us[1:])))

    # ---- pause: an explicit maxHeight 0 for the endpoint ----
    R2.jsend({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 720},
              "constraints": {"ep-S": {"maxHeight": 0}}})
    await asyncio.sleep(0.5)
    R2.rtp.clear()
    await asyncio.sleep(0.6)
    check("explicit maxHeight 0 pauses the video of that endpoint", not R2.media())
    R2.jsend({"colibriClass": "ReceiverVideoConstraints", "defaultConstraints": {"maxHeight": 360}})
    check("lifting the pause resumes on a keyframe, layer 1 (360p)",
          await until(lambda: R2.media() and info(R2.media()[0])[3] and {info(p)[4][:1] for p in R2.media()[-4:]} == {b"1"}, 3))

    # ---- demand drops when the biggest consumer leaves ----
    await server.leave(call, {"user_id": 2000})
    check("R1 leaves: sender is told 360 is enough now (on the stream its DCEP OPEN used)",
          await until(lambda: [m["videoConstraints"]["idealHeight"] for _, m in S.msgs
                               if m.get("colibriClass") == "SenderVideoConstraints"][-1:] == [360], 3.5)
          and [sid for sid, m in S.msgs if m.get("colibriClass") == "SenderVideoConstraints"][-1] == 2)

    # ---- downlink bandwidth: the SFU's own transport-wide numbers, the receiver's transport-cc feedback ----
    s2 = next(x for x in server.by_ufrag.values() if x.user_id == 2100)
    await until(lambda: len(R2.media()) >= 12, 6)
    got = [p for p in R2.media()][-8:]
    nums = [struct.unpack_from(">H", sfu.rtp_ext(p, sfu.TWCC_EXT_ID))[0] for p in got]
    check("packets to a receiver carry the SFU's own consecutive transport-wide numbers (not the sender's 1000+)",
          len(nums) == 8 and sum(((b - a) & 0xFFFF) == 1 for a, b in zip(nums, nums[1:])) >= 6)
    S.msgs.clear()
    for k in range(6):                                       # feedback: arrival spacing 50 ms for packets sent ~1 ms apart
        got = R2.media()[-8:]
        nums = [struct.unpack_from(">H", sfu.rtp_ext(p, sfu.TWCC_EXT_ID))[0] for p in got]

        class F:                                              # (a fake session: Sfu.twcc_feedback builds the packet)
            tw_arr = {n: 1_000_000 + 50_000 * i + 400_000 * k for i, n in enumerate(nums)}
            tw_hi, tw_base, tw_fb, tw_media = max(nums), min(nums), k, 3000
        R2.send_rtcp(server.twcc_feedback(F))
        await asyncio.sleep(0.4)
    check("feedback with growing delay drives the downlink estimate down", await until(lambda: s2.bwe.estimate < 400_000, 3)
          and s2.bwe.feedbacks >= 3)
    check("... and the allocation keeps R2 on the lowest layer although it asked for 360p",
          await until(lambda: s2.alloc.get(ss) == 0 and {info(p)[4][:1] for p in R2.media()[-4:]} == {b"0"}, 4))
    check("sender is told the lowest layer is enough (what the downlink can take)",
          await until(lambda: [m["videoConstraints"]["idealHeight"] for _, m in S.msgs
                               if m.get("colibriClass") == "SenderVideoConstraints"][-1:] == [180], 3.5))
    check("stats(): downlink estimate, state and allocation visible",
          next(r for r in server.stats() if r["user"] == 2100)["downlink"]["estimate_kbps"] < 400
          and next(r for r in server.stats() if r["user"] == 2100)["layers"]["ep-S"]["alloc"] == 0)

    # ---- dominant speaker (audio-level extension) ----
    for i in range(12):
        ext = struct.pack(">HH", 0xBEDE, 1) + bytes([(1 << 4) | 0, 0x80 | 10, 0, 0])
        S.send_rtp(struct.pack(">BBHII", 0x90, 111, 200 + i, 160 * i, 5000) + ext + b"opus")
        await asyncio.sleep(0.03)
    check("loudest speaker announced over the data channel (DominantSpeakerEndpointChangeEvent)",
          await until(lambda: any(m.get("colibriClass") == "DominantSpeakerEndpointChangeEvent"
                                  and m.get("dominantSpeakerEndpoint") == "ep-S" for _, m in R2.msgs), 2))

    # ---- hygiene ----
    check("garbage JSON / non-JSON messages on the channel do not break the session", (R2.sctp.send(0, 51, b"{nope") or True)
          and (R2.sctp.send(0, 51, b"[1,2]") or True) and (await asyncio.sleep(0.3) or True)
          and all(x.ready for x in server.by_ufrag.values()))
    state["run"] = False
    await st
    tk.cancel()
    server.close()


unit_tests()
asyncio.run(main())
print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
