"""Unit test for velkryn/methods/phone/sctp.py: two associations wired together in memory (no sockets, virtual clock).

Run with:  python3 tools/tests/test_sctp_unit.py
"""
import random
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.sctp as sctp

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


class Net:
    """Two endpoints, a lossy wire and a virtual clock."""

    def __init__(self, loss=0.0, seed=1, reorder=False):
        self.t = 0.0
        self.rnd = random.Random(seed)
        self.q = {"a": [], "b": []}
        self.got = {"a": [], "b": []}
        self.states = {"a": [], "b": []}
        self.loss, self.reorder = loss, reorder
        self.ep = {n: self._mk(n, "b" if n == "a" else "a") for n in "ab"}
        self.a, self.b = self.ep["a"], self.ep["b"]

    def _mk(self, me, other):
        def send(d):
            if self.rnd.random() >= self.loss:
                self.q[other].append(d)
                if self.reorder and len(self.q[other]) > 1 and self.rnd.random() < 0.3:
                    self.q[other].reverse()
        return sctp.Sctp(send, lambda sid, ppid, data: self.got[me].append((sid, ppid, data)),
                         lambda st: self.states[me].append(st), now=lambda: self.t)

    def run(self, seconds, dt=0.05):
        for _ in range(int(seconds / dt)):
            self.t += dt
            for x in self.ep.values():
                x.tick()
            for n, x in self.ep.items():
                while self.q[n]:
                    x.feed(self.q[n].pop(0))


# ---- CRC32c (RFC 3720 / iSCSI test vectors) ----
check("CRC32c test vectors", sctp.crc32c(b"\0" * 32) == 0x8A9136AA and sctp.crc32c(b"123456789") == 0xE3069283)
pk = sctp.build_packet(5000, 5000, 0x11223344, [sctp.chunk(sctp.HEARTBEAT, 0, b"abcde")])
check("packet round trip, checksum verified", sctp.parse_packet(pk) is not None
      and sctp.parse_packet(pk)[3] == [(sctp.HEARTBEAT, 0, b"abcde")])
bad = bytearray(pk)
bad[-1] ^= 1
check("corrupted packet rejected", sctp.parse_packet(bytes(bad)) is None)

# ---- handshake: only A starts; B answers statelessly with a cookie ----
n = Net()
n.a.start(0)
n.run(1)
check("active/passive handshake -> both established", n.a.established and n.b.established
      and n.states["a"] == ["cookie-wait", "cookie-echoed", "established"] and n.states["b"] == ["established"])
n.a.send(0, sctp.PPID_STRING, b"hello")
n.b.send(0, sctp.PPID_STRING, b"world")
n.run(0.5)
check("messages both ways", n.got["b"] == [(0, 51, b"hello")] and n.got["a"] == [(0, 51, b"world")])

# ---- crossing INITs (tgcalls and the SFU both connect) ----
n = Net()
n.a.start(0)
n.b.start(0)
n.run(1)
check("both sides INIT at the same time -> one working association", n.a.established and n.b.established)
n.a.send(1, sctp.PPID_BINARY, bytes(range(256)) * 20)
n.b.send(2, sctp.PPID_STRING, b"")
n.run(1)
check("fragmentation (5120 bytes in 1 message) and reassembly", n.got["b"] == [(1, 53, bytes(range(256)) * 20)])
check("empty message travels as PPID 56 with one zero byte and arrives empty", n.got["a"] == [(2, 56, b"")])

# ---- ordering ----
n = Net(reorder=True, seed=3)
n.a.start(0)
n.run(1)
msgs = [b"m%03d" % i for i in range(60)]
for m in msgs:
    n.a.send(0, 51, m)
n.run(3)
check("ordered delivery under packet reordering", [d for _, _, d in n.got["b"]] == msgs)
n.a.send(5, 51, b"u1", ordered=False)
n.run(0.3)
check("unordered message delivered", (5, 51, b"u1") in n.got["b"])

# ---- loss: retransmission ----
okloss = []
for seed in range(4):
    n = Net(loss=0.25, seed=seed)
    n.a.start(0)
    n.b.start(0.3)
    n.run(40)
    big = [bytes([i]) * random.Random(i).randint(1, 2500) for i in range(30)]
    for m in big:
        n.a.send(0, 53, m)
    n.run(400)
    okloss.append(n.a.established and [d for _, _, d in n.got["b"]] == big and n.a.stats["retransmits"] > 0)
check("25 % packet loss: every message arrives, in order, exactly once (4 seeds)", all(okloss))

# ---- SACK / duplicates ----
n = Net()
n.a.start(0)
n.run(1)
n.a.send(0, 51, b"once")
n.run(0.3)
pkt = n.q["b"][:] if n.q["b"] else None
first = sctp.build_packet(5000, 5000, n.b.local_tag, [sctp.chunk(sctp.DATA, 3, struct.pack(">IHHI", n.b.cum, 0, 1, 51) + b"dup")])
n.b.feed(first)
n.b.feed(first)
check("a duplicate TSN is not delivered twice", sum(1 for x in n.got["b"] if x[2] == b"dup") <= 1)

# ---- heartbeat, bad cookie, abort ----
n = Net()
n.a.start(0)
n.run(1)
hb = sctp.build_packet(5000, 5000, n.a.local_tag, [sctp.chunk(sctp.HEARTBEAT, 0, struct.pack(">HH", 1, 8) + b"\1\2\3\4")])
n.a.feed(hb)
resp = sctp.parse_packet(n.q["b"].pop()) if n.q["b"] else None
check("HEARTBEAT is answered with HEARTBEAT-ACK echoing the info", resp is not None
      and resp[3][0][0] == sctp.HEARTBEAT_ACK and resp[3][0][2] == struct.pack(">HH", 1, 8) + b"\1\2\3\4")
n = Net()
forged = sctp.build_packet(5000, 5000, n.b.local_tag, [sctp.chunk(sctp.COOKIE_ECHO, 0, b"\0" * 40)])
n.b.feed(forged)
check("forged state cookie is ignored", n.b.state == "closed")
n = Net()
n.a.start(0)
n.run(1)
n.a.abort()
n.run(0.2)
check("ABORT closes the peer too", n.a.state == "closed" and n.b.state == "closed")

# ---- FORWARD-TSN: the peer gave up on a message ----
n = Net()
n.a.start(0)
n.run(1)
b = n.b
nxt = b.cum + 1
late = sctp.build_packet(5000, 5000, b.local_tag, [sctp.chunk(sctp.DATA, 3, struct.pack(">IHHI", (nxt + 1) & 0xFFFFFFFF, 0, 1, 51) + b"after")])
b.feed(late)
check("a message behind a hole is held back (ordered)", not any(x[2] == b"after" for x in n.got["b"]))
fw = sctp.build_packet(5000, 5000, b.local_tag, [sctp.chunk(sctp.FORWARD_TSN, 0, struct.pack(">IHH", nxt, 0, 0))])
b.feed(fw)
check("FORWARD-TSN skips the abandoned message and releases the next one", any(x[2] == b"after" for x in n.got["b"]))

# ---- RE-CONFIG: the peer resets its outgoing stream (channel close) ----
n = Net()
n.a.start(0)
n.run(1)
req = sctp.param(13, struct.pack(">IIIH", 7, 0, (n.a.next_tsn - 1) & 0xFFFFFFFF, 0) + b"\0\0")
n.b.feed(sctp.build_packet(5000, 5000, n.b.local_tag, [sctp.chunk(sctp.RECONFIG, 0, req)]))
resp = sctp.parse_packet(n.q["a"].pop()) if n.q["a"] else None
body = resp[3][0][2] if resp and resp[3] and resp[3][0][0] == sctp.RECONFIG else b""
check("RE-CONFIG outgoing SSN reset request is answered 'performed'", struct.unpack_from(">HH", body, 0)[0] == 16
      and struct.unpack_from(">II", body, 4) == (7, 1))

# ---- DCEP parsing ----
open_msg = struct.pack(">BBHIHH", 3, 0, 0, 0, 5, 0) + b"hello"
check("DCEP OPEN parsed", sctp.parse_dcep_open(open_msg)["label"] == "hello" and sctp.parse_dcep_open(b"\x02") is None)

print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
