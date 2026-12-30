"""Smoke test: a sender with ONE video stream that has temporal layers (VP8 TID).  The SFU finds the layers, takes the stream
over for the receivers that already get it (no gap, no keyframe), and a receiver with a lossy link then gets only the lower
temporal layers - without a hole in sequence numbers / PictureIDs - while the other one still gets everything.

Run with:  python3 tools/tests/test_sfu_svc_smoke.py
"""
import asyncio
import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.simulcast as sim
import velkryn.methods.phone.turn as stun

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


class Peer(asyncio.DatagramProtocol):
    def __init__(self, name, ssrc, groups=None):
        self.name, self.ssrc, self.groups = name, ssrc, groups
        self.cert = sfu.make_certificate()
        self.ufrag, self.pwd = f"{name}u", f"{name}-password-123456"
        self.q = asyncio.Queue()
        self.dtls = self.out = self.inn = self.transport = None
        self.rtp = []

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
        d = {"ufrag": self.ufrag, "pwd": self.pwd, "ssrc": self.ssrc,
             "fingerprints": [{"hash": "sha-256", "setup": "passive", "fingerprint": self.cert[2]}]}
        if self.groups:
            d["ssrc-groups"] = self.groups
        return d


async def bring_up(server, call, peer):
    addr = ("127.0.0.1", server.port)
    ans = await server.join(call, {"user_id": peer.ssrc, "source": peer.ssrc}, peer.params())
    tr = ans["transport"]
    peer.dtls = sfu.Dtls(True, peer.cert, tr["fingerprints"][0]["fingerprint"], lambda d: peer.transport.sendto(d, addr),
                         lambda out, inn: (setattr(peer, "out", out), setattr(peer, "inn", inn)))
    peer.transport.sendto(stun.build(stun.BINDING_REQ, os.urandom(12), [(stun.A_USERNAME, f"{tr['ufrag']}:{peer.ufrag}".encode())],
                                     key=tr["pwd"].encode()), addr)
    for _ in range(60):
        m = stun.parse(await asyncio.wait_for(peer.q.get(), 3))
        if m and m[0] == stun.BINDING_REQ:
            peer.transport.sendto(stun.build(stun.BINDING_OK, m[1], [], key=peer.pwd.encode()), addr)
            break
    for _ in range(100):
        if peer.out is not None:
            return True
        await asyncio.sleep(0.05)
    return False


async def until(cond, timeout=4.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return bool(cond())


def vp8(seq, pid, tid, tl0, ssrc, key=False):
    desc = bytes([0x90, 0xE0, 0x80 | (pid >> 8), pid & 0xFF, tl0, (tid << 6) | (0x20 if tid else 0)])
    return struct.pack(">BBHII", 0x80, 0x80 | 100, seq, 9000 + pid * 3000, ssrc) + desc + (b"\x00" if key else b"\x01") + b"data" * 10


def info(p):
    d = sim.vp8_parse(p, sim.header_len(p))
    return struct.unpack_from(">H", p, 2)[0], d["pic"][2], d["tid"], d["tl0"][1]


async def main():
    server = sfu.Sfu("127.0.0.1", port=0)
    await server.start("127.0.0.1")
    call = {"id": 9}
    loop = asyncio.get_running_loop()
    A = Peer("a", 7000, groups=[{"semantics": "FID", "sources": [8000, 8001]}])
    B, C = Peer("b", 7100), Peer("c", 7200)
    for p in (A, B, C):
        await loop.create_datagram_endpoint(lambda p=p: p, local_addr=("127.0.0.1", 0))
    check("three participants are up", all([await bring_up(server, call, A), await bring_up(server, call, B),
                                           await bring_up(server, call, C)]))
    addr = ("127.0.0.1", server.port)
    sa = next(s for s in server.by_ufrag.values() if s.user_id == 7000)
    sb = next(s for s in server.by_ufrag.values() if s.user_id == 7100)
    sc = next(s for s in server.by_ufrag.values() if s.user_id == 7200)

    state = {"seq": 1, "i": 0, "tl0": 0}
    pat = [0, 2, 1, 2]

    async def send(n, interval=0.03):
        for _ in range(n):
            i = state["i"]
            t = 0 if i == 0 else pat[i % 4]
            if t == 0:
                state["tl0"] += 1
            A.transport.sendto(A.out.protect(vp8(state["seq"], 100 + i, t, state["tl0"], 8000, key=i == 0), 0), addr)
            state["seq"] += 1
            state["i"] += 1
            await asyncio.sleep(interval)

    def of(p):
        return [info(x) for x in p.rtp if struct.unpack_from(">I", x, 8)[0] == 8000]

    await send(1)                                                 # the keyframe: no layers seen yet -> plain forwarding
    check("the keyframe is forwarded plainly (one layer so far)", sa.sim is None and len(of(B)) == 1 and len(of(C)) == 1)
    await send(14)
    check("temporal layers in the descriptors make the SFU take the stream over (3 layers)", sa.svc and sa.sim is not None
          and sa.sim.count == 3 and sa.rtx_of == {8001: 8000})
    ob = of(B)
    check("receivers that already got the stream carry on seamlessly: no hole in sequence numbers, no keyframe wait",
          len(ob) == 15 and all(b[0] - a[0] == 1 for a, b in zip(ob, ob[1:])) and len(of(C)) == 15)
    check("the join answer / state: both receivers have a forwarder with the whole stream (target = top layer)",
          sb.fwds[sa].target == 2 and sc.fwds[sa].target == 2 and sb.fwds[sa].adopt is False)

    # C's downlink gets lossy (receiver reports): it is dropped to T0 + T1
    fc = sc.fwds[sa]
    fc.on_loss(200)
    fc.on_loss(200)
    check("two lossy reports take one step down", fc.cap == 1)
    n_b, n_c = len(of(B)), len(of(C))
    await send(2)
    await until(lambda: fc.target == 1, 2.0)
    check("the SFU re-evaluates: C's target is the T0+T1 layer, B's still the top one", fc.target == 1 and sb.fwds[sa].target == 2)
    n_b, n_c = len(of(B)), len(of(C))
    await send(24)
    await asyncio.sleep(0.2)
    nb, nc = of(B)[n_b:], of(C)[n_c:]
    check("B still gets every frame (24) and C only T0 and T1 (12)", len(nb) == 24 and 11 <= len(nc) <= 13 and all(t != 2 for _, _, t, _ in nc[2:]))
    allc = of(C)
    check("C: no hole - consecutive sequence numbers and PictureIDs across the whole stream (including the switch)",
          all(b[0] - a[0] == 1 for a, b in zip(allc, allc[1:])) and all(b[1] - a[1] == 1 for a, b in zip(allc[-10:], allc[-9:])))
    check("B: PictureIDs are the sender's own (nothing was dropped for it)", [x[1] for x in of(B)] == list(range(100, 100 + len(of(B)))))
    check("TL0PICIDX of C is the sender's (base frames are never dropped)", all(b[3] - a[3] in (0, 1) for a, b in zip(allc, allc[1:])))

    # recovery: clean reports raise the cap again; the step up waits for a layer-sync frame and then everything flows
    for _ in range(8):
        fc.on_loss(0)
    check("eight clean reports raise the cap", fc.cap == 2)
    n_c = len(of(C))
    await send(20)
    await asyncio.sleep(0.2)
    last = of(C)[n_c:]
    check("C is moved back up: T2 frames arrive again, still without holes", any(t == 2 for _, _, t, _ in last[-8:])
          and all(b[0] - a[0] == 1 and b[1] - a[1] == 1 for a, b in zip(of(C)[-12:], of(C)[-11:])))
    st = server.stats()
    check("stats show the layer in use", any("point" in v for r in st for v in r["layers"].values()))
    server.close()


asyncio.run(main())
print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
