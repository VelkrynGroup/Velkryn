"""Unit test: AV1 + Dependency Descriptor in the simulcast forwarder, and the header-extension block of sfu.normalize_ext
(two-byte form for long elements).

Run with:  python3 tools/tests/test_dd_unit.py
"""
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.simulcast as sim

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


def dd(sof, tmpl, fn, structure=False, pad=0):
    b = bytes([(0x80 if sof else 0) | 0x40 | tmpl]) + struct.pack(">H", fn)
    if structure:
        b += bytes([0x80]) + b"\x11" * (20 + pad)             # a descriptor with a template structure: longer than 16 bytes
    return b


def pkt(seq, ssrc, ts, agg, d, pt=45, marker=0):
    """RTP with an AV1 payload (aggregation header + data) and a Dependency Descriptor in the two-byte extension form."""
    body = bytes([sim.DD_EXT_ID, len(d)]) + d
    body += b"\0" * (-len(body) % 4)
    return (struct.pack(">BBHII", 0x90, (0x80 if marker else 0) | pt, seq, ts, ssrc) + struct.pack(">HH", 0x1000, len(body) // 4)
            + body + bytes([agg]) + b"obu")


N, W1 = 0x08, 0x10                                             # aggregation header: N bit; one OBU element


def fn_of(p):
    pos = sim.ext_pos(p, sim.DD_EXT_ID)
    return struct.unpack_from(">H", p, pos[0] + 1)[0]


# ---- parsing ----
k = pkt(1, 10, 1000, N | W1, dd(True, 0, 4000, structure=True))
d = sim.describe(k, sim.header_len(k), "av1")
check("dd_parse: frame number, key flag (structure present on a first packet); AV1 N bit makes it a switch point",
      d["dd"]["fn"] == 4000 and d["dd"]["key"] and d["key"] and d["dd"]["len"] == 24)
p2 = pkt(2, 10, 1000, W1, dd(True, 3, 4001))
d = sim.describe(p2, sim.header_len(p2), "av1")
check("a delta frame is no switch point (no N bit, no structure)", d is not None and not d["key"] and d["dd"]["fn"] == 4001)
p3 = pkt(3, 10, 1000, N | W1, dd(True, 0, 1))
check("AV1 without a structure in the descriptor: the N bit alone is enough",
      sim.describe(p3, sim.header_len(p3), "av1")["key"])
p4 = pkt(4, 10, 1000, N | 0x80 | W1, dd(True, 0, 1))
check("a continuation fragment (Z set) is no switch point", not sim.describe(p4, sim.header_len(p4), "av1")["key"])
check("a packet without any descriptor still describes as AV1", sim.describe(struct.pack(">BBHII", 0x80, 45, 1, 1, 10) + bytes([N, 1]),
                                                                                12, "av1")["key"])

# ---- the forwarder: continuous frame numbers across a layer switch ----
src = sim.Source([10, 20], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(0)
check("AV1: a delta packet cannot start the stream", f.process(0, pkt(1, 10, 1000, W1, dd(True, 3, 4001)), 1, 1.0) is None)
o1 = f.process(0, pkt(2, 10, 1000, N | W1, dd(True, 0, 4002, structure=True)), 2, 1.0)
o2 = f.process(0, pkt(3, 10, 4000, W1, dd(True, 1, 4003)), 3, 1.1)
check("first layer: frame numbers pass unchanged (offset 0), SSRC is the base", o1 is not None and fn_of(o1[0]) == 4002
      and fn_of(o2[0]) == 4003)
f.set_target(1)
nk = f.process(1, pkt(900, 20, 777, W1, dd(True, 1, 31000)), 900, 1.2)
sw = f.process(1, pkt(901, 20, 777 + 3000, N | W1, dd(True, 0, 31001, structure=True)), 901, 1.25)
check("layer switch only on the keyframe; its frame number continues (4004 after 4003), structure intact",
      nk is None and sw is not None and fn_of(sw[0]) == 4004 and sim.dd_parse(sw[0])["key"] and sim.dd_parse(sw[0])["len"] == 24)
a = f.process(1, pkt(902, 20, 777 + 6000, W1, dd(True, 1, 31002)), 902, 1.3)
b2 = f.process(1, pkt(903, 20, 777 + 6000, W1, dd(False, 1, 31002)), 903, 1.3)
check("later frames keep the offset; packets of one frame share one number", fn_of(a[0]) == 4005 and fn_of(b2[0]) == 4005)
w = f.process(0, pkt(4, 10, 7000, W1, dd(True, 1, 4004)), 4, 1.3)
check("the old layer is not forwarded any more", w is None)
# wrap-around of the 16-bit frame number
f.set_target(0)
f.process(0, pkt(10, 10, 9000, N | W1, dd(True, 0, 100, structure=True)), 10, 1.4)
back = f.process(0, pkt(11, 10, 9100, W1, dd(True, 1, 101)), 11, 1.4)
check("switch back to the first layer: numbers continue from the last forwarded one (4006, 4007)", fn_of(back[0]) == 4007)
# retransmission of a packet of the first epoch gets the first epoch's offset, of the second epoch the second's
src_ = f.source_of(struct.unpack_from(">H", sw[0], 2)[0])
rs = f.resend(src_[2], pkt(901, 20, 777 + 3000, N | W1, dd(True, 0, 31001, structure=True)), src_[1], 2.0)
check("NACK resend uses the epoch of the packet (frame number 4004 again)", src_[0] == 1 and rs is not None and fn_of(rs[0]) == 4004)

src = sim.Source([10, 20], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(0)
f.process(0, pkt(1, 10, 1, N | W1, dd(True, 0, 65534, structure=True)), 1, 1.0)
f.set_target(1)
f.process(1, pkt(5, 20, 1, N | W1, dd(True, 0, 10, structure=True)), 5, 1.1)
x = f.process(1, pkt(6, 20, 1, W1, dd(True, 1, 11)), 6, 1.2)
check("16-bit wrap of the frame number (65534, then 65535, 0)", fn_of(x[0]) == 0)

# ---- unknown codec with a descriptor still gets the frame number rewritten (time fallback decides the switch) ----
src = sim.Source([10, 20], codecs={})
f = sim.Forwarder(src)
f.set_target(0)
check("unknown codec: descriptor present does not make a packet a switch point", sim.describe(k, sim.header_len(k), None)["key"] is False)

# ---- header extension block ----
base = struct.pack(">BBHII", 0x80, 111, 1, 1, 5)


def two_byte(elems, cc_pad=b""):
    body = b"".join(bytes([e, len(v)]) + v for e, v in elems)
    body += b"\0" * (-len(body) % 4)
    return struct.pack(">BBHII", 0x90 | (len(cc_pad) // 4), 111, 1, 1, 5) + cc_pad + struct.pack(">HH", 0x1000, len(body) // 4) + body + b"zz"


long_dd = bytes(range(30))
n = sfu.normalize_ext(two_byte([(1, b"\x85"), (5, b"mid"), (sfu.DD_EXT_ID, long_dd)]))
check("normalize_ext: a 30-byte descriptor survives (two-byte form), the foreign element is dropped, abs-send-time and twcc added",
      n is not None and struct.unpack_from(">H", n, 12)[0] == 0x1000 and sfu.rtp_ext(n, sfu.DD_EXT_ID) == long_dd
      and sfu.rtp_ext(n, 1) == b"\x85" and sfu.rtp_ext(n, 5) is None and sfu.rtp_ext(n, sfu.ABS_SEND_EXT_ID) is not None
      and sfu.rtp_ext(n, sfu.TWCC_EXT_ID) is not None and n.endswith(b"zz"))
check("normalize_ext: idempotent for the two-byte form too", sfu.normalize_ext(n) == n)
n = sfu.normalize_ext(two_byte([(sfu.DD_EXT_ID, bytes([0x80, 0, 1]))], cc_pad=b"\xaa\xbb\xcc\xdd"))
check("normalize_ext: a short descriptor goes into the one-byte form; the CSRC list is intact",
      struct.unpack_from(">H", n, 16)[0] == 0xBEDE and sfu.rtp_ext(n, sfu.DD_EXT_ID) == bytes([0x80, 0, 1]) and n[12:16] == b"\xaa\xbb\xcc\xdd")
check("normalize_ext: an element longer than the block says is refused",
      sfu.normalize_ext(struct.pack(">BBHII", 0x90, 111, 1, 1, 5) + struct.pack(">HH", 0x1000, 1) + bytes([sfu.DD_EXT_ID, 200, 1, 2])) is None)

# ---- answer and payload types ----
ans = sfu.Sfu("127.0.0.1", port=0).answer(sfu.Session(1, 1, False, {"ufrag": "u", "pwd": "p" * 22, "ssrc": 1,
                                                                    "fingerprints": [{"hash": "sha-256", "setup": "active", "fingerprint": "AA"}]}, 1))
check("the join answer announces the Dependency Descriptor for video (not audio)",
      {"id": sim.DD_EXT_ID, "uri": sim.DD_URI} in ans["video"]["rtp-hdrexts"]
      and all(h["uri"] != sim.DD_URI for h in ans["audio"]["rtp-hdrexts"]))
check("payload types 'AV1' / 'AV1X' are understood as av1", sfu.payload_codecs({"payload-types": [
    {"id": 45, "name": "AV1"}, {"id": 46, "name": "AV1X"}]}) == {100: "vp8", 45: "av1", 46: "av1"})

print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
