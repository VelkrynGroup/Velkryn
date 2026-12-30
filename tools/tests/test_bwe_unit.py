"""Unit test: downlink bandwidth estimation (velkryn/methods/phone/bwe.py), the layer allocation, H.264 / VP9 / unknown-codec switching in
simulcast.py and the default height of sfu.py.

Run with:  python3 tools/tests/test_bwe_unit.py
"""
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.bwe as bwe
import velkryn.methods.phone.sfu as sfu
import velkryn.methods.phone.simulcast as sim

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


# ---- transport-cc feedback: what Sfu.twcc_feedback builds, bwe.parse_twcc reads ----
srv = sfu.Sfu("127.0.0.1", port=0)


ARR = {100: 5_000_000, 101: 5_020_000, 103: 5_100_000, 104: 5_190_000}


class F:
    tw_arr = dict(ARR)                                       # (twcc_feedback consumes it)
    tw_hi, tw_base, tw_fb, tw_media = 104, 100, 7, 3000


rows = bwe.parse_twcc(srv.twcc_feedback(F))
check("parse_twcc: 5 statuses, 102 lost, arrivals recovered (250 us resolution)",
      [r[0] for r in rows] == [100, 101, 102, 103, 104] and rows[2][1] is None
      and all(abs(rows[i][1] - ARR[n]) <= 250 * 2 for i, n in ((0, 100), (1, 101), (3, 103))) and rows[4][1] is not None)
big = SimpleNamespace(tw_arr={7: 1_000_000, 8: 1_000_000 + 400_000, 9: 1_000_000 + 400_100}, tw_hi=9, tw_base=7, tw_fb=0, tw_media=1)
r = bwe.parse_twcc(srv.twcc_feedback(big))
check("parse_twcc: a large delta (400 ms) uses the 2-byte form and is read back", abs((r[1][1] - r[0][1]) - 400_000) <= 250)
check("parse_twcc ignores other packets", bwe.parse_twcc(b"\x81\xcd\0\3" + b"\0" * 12) == [])

# ---- the estimator on a bottleneck link ----


def simulate(capacity, seconds, start, send_limit=None):
    est = bwe.Estimator(start)
    free = 0.0
    history = []
    t = 0.0
    while t < seconds:
        rate = min(est.estimate, send_limit or 1e12)
        n = max(1, int(rate * 0.1 / 8 / 1200))
        rows_ = []
        for i in range(n):
            ts = t + 0.1 * i / n
            start_tx = max(free, ts)
            if start_tx - ts > 0.25:                              # the queue is full: dropped
                rows_.append((ts, 1200, None))
                continue
            free = start_tx + 1200 * 8 / capacity
            rows_.append((ts, 1200, int((free + 0.02) * 1e6)))
        t += 0.1
        est.on_feedback(rows_, t)
        history.append(est.estimate)
    return est, history


est, hist = simulate(1_000_000, 60, 2_000_000)
tail = hist[300:]
check("1 Mbit/s link: the estimate settles around the capacity (0.6 .. 1.3 x), never collapses",
      0.6e6 <= sum(tail) / len(tail) <= 1.3e6 and min(tail) > 0.3e6)
est, hist = simulate(5_000_000, 60, 300_000)
check("5 Mbit/s link, start 300 kbit/s: the estimate grows towards the capacity", hist[-1] > 2_000_000)
est, hist = simulate(10_000_000, 30, 300_000, send_limit=300_000)
check("application-limited (sends 300 kbit/s only): the estimate does not run away (<= 1.5 x delivery + 100 kbit/s)",
      hist[-1] <= 1.5 * 300_000 * 1.1 + 100_000 + 5_000)
e = bwe.Estimator()
for k in range(5):
    e.on_feedback([(0.1 * i, 1200, None if i % 2 else int((5 + 0.1 * i) * 1e6)) for i in range(10)], 1.0 + k)
check("50 % loss: estimate halves down, floors at the minimum", e.state == "loss" and e.estimate < bwe.START_BPS / 4
      and e.estimate >= bwe.MIN_BPS)

# ---- allocation between the simulcast videos of one receiver ----
rates = {"a": [100e3, 500e3, 1.5e6], "b": [100e3, 500e3, 1.5e6]}
want = {"a": 2, "b": 2}
prio = lambda k: k != "b"                                          # b is on stage
a1 = bwe.allocate(10e6, want, rates, {}, prio)
a2 = bwe.allocate(2.0e6, want, rates, {}, prio)
a3 = bwe.allocate(150e3, want, rates, {}, prio)
a4 = bwe.allocate(10e6, {"a": 2, "b": None}, rates, {}, prio)
check("allocation: plenty -> everybody gets what they want; scarce -> the on-stage video first; nothing fits -> lowest layer",
      a1 == {"a": 2, "b": 2} and a2 == {"a": 0, "b": 2} and a3 == {"a": 0, "b": 0} and a4 == {"a": 2})
cur = bwe.allocate(1.5e6 + 100e3, {"a": 2}, {"a": rates["a"]}, {"a": 2}, prio)
new = bwe.allocate(1.5e6 + 100e3, {"a": 2}, {"a": rates["a"]}, {"a": 1}, prio)
check("hysteresis: a layer that fits only barely is kept but not newly taken",
      cur == {"a": 2} and new == {"a": 1})

# ---- codecs ----


def rtp(pt, payload, ssrc=10, seq=1, ts=1000, marker=0):
    return struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | pt, seq & 0xFFFF, ts, ssrc) + payload


check("H.264: IDR single NAL, SPS, STAP-A with IDR, FU-A start of IDR are switch points; P slice / FU-A middle are not",
      all(sim.h264_parse(rtp(96, p), 12)["key"] for p in (bytes([0x65, 1]), bytes([0x67, 1]),
                                                           bytes([24, 0, 2, 0x67, 1, 0, 2, 0x65, 1]), bytes([28, 0x85, 1])))
      and not any(sim.h264_parse(rtp(96, p), 12)["key"] for p in (bytes([0x41, 1]), bytes([28, 0x05, 1]), bytes([28, 0x45, 1]))))
vp9 = lambda b0, *rest: rtp(98, bytes([b0]) + bytes(rest))
d = sim.vp9_parse(vp9(0x80 | 0x08, 0x80 | 0x01, 0x2C, 1, 2, 3), 12)               # I, B ; 15-bit PictureID 0x12C
check("VP9: picture id (15-bit) and keyframe start (B set, P clear)", d["key"] and d["pic"][2] == 300 and d["pic"][1] == 2)
d = sim.vp9_parse(vp9(0x80 | 0x40 | 0x08, 0x05, 9), 12)
check("VP9: inter-picture predicted (P) is not a keyframe; 7-bit PictureID", not d["key"] and d["pic"][2] == 5 and d["pic"][1] == 1)
d = sim.vp9_parse(vp9(0x80 | 0x20 | 0x08, 0x05, 0x02, 7, 1), 12)                  # I, L (sid 1, not flexible: TL0PICIDX follows)
check("VP9: an upper spatial layer is no switch point; TL0PICIDX located", not d["key"] and d["tl0"][1] == 7)


def stream(codec, pt):
    src = sim.Source([10, 20], codecs={pt: codec})
    f = sim.Forwarder(src)
    f.set_target(0)
    return src, f


src, f = stream("h264", 96)
check("H.264 forwarder: starts only at an IDR/SPS, then forwards with continuous numbers",
      f.process(0, rtp(96, bytes([0x41, 1]), seq=5), 5, 1.0) is None
      and f.process(0, rtp(96, bytes([0x67, 1]), seq=6), 6, 1.0) is not None
      and struct.unpack_from(">H", f.process(0, rtp(96, bytes([0x41, 1]), seq=7), 7, 1.1)[0], 2)[0] == 7)
f.set_target(1)
sw1 = f.process(1, rtp(96, bytes([0x41, 1]), ssrc=20, seq=500, ts=9), 500, 1.2)
sw2 = f.process(1, rtp(96, bytes([0x65, 1]), ssrc=20, seq=501, ts=9 + 3000), 501, 1.25)
check("H.264 forwarder: layer switch on the IDR, base SSRC, sequence +1", sw1 is None and sw2 is not None
      and struct.unpack_from(">H", sw2[0], 2)[0] == 8 and struct.unpack_from(">I", sw2[0], 8)[0] == 10)
src, f = stream("vp9", 98)
v9 = lambda seq, pid, b: rtp(98, bytes([0x80 | b, 0x80 | (pid >> 8), pid & 0xFF]) + b"x", seq=seq)
f.process(0, v9(1, 300, 0x08), 1, 1.0)
f.set_target(1)
src.codecs[98] = "vp9"
out = f.process(1, rtp(98, bytes([0x88, 0x80 | 0x07, 0x00]) + b"y", ssrc=20, seq=900), 900, 1.1)
d = sim.vp9_parse(out[0], 12) if out else None
check("VP9 forwarder: PictureID continues across the layer switch (301 after 300)", d is not None and d["pic"][2] == 301)
src, f = stream(None, 97)
src.codecs = {}
pkt = lambda seq, now_marker: rtp(97, b"zz", seq=seq, marker=now_marker)
src.note_packet(0, 14, 1.0, pkt(1, 1))
r0 = f.process(0, pkt(1, 1), 1, 1.0)
src.note_packet(0, 14, 1.2, pkt(2, 0))
r1 = f.process(0, pkt(2, 0), 2, 1.2)
src.note_packet(0, 14, 2.6, pkt(3, 1))
r2 = f.process(0, pkt(3, 1), 3, 2.6)
src.note_packet(0, 14, 2.7, pkt(4, 0))
r3 = f.process(0, pkt(4, 0), 4, 2.7)
check("unknown codec: waits for the fallback time, then switches at a frame boundary (the previous packet had the marker)",
      r0 is None and r1 is None and r2 is None and r3 is not None)

# ---- default height without constraints ----
s_ = sfu.Sfu("127.0.0.1", port=0)
me = SimpleNamespace(user_id=1, call_id=5)


def room(n):
    s_.by_call[5] = [me, *[SimpleNamespace(user_id=10 + i, video_ssrcs={1}, video_seen=100.0) for i in range(n)]]
    return s_._default_height(me, 101.0)


check("default height by the number of videos: 1 -> 720, 2..4 -> 360, more -> 180", [room(1), room(3), room(4), room(5)]
      == [720, 360, 360, 180])
s_.by_call[5] = [me, SimpleNamespace(user_id=11, video_ssrcs={1}, video_seen=10.0)]
check("a video that stopped does not count", s_._default_height(me, 101.0) == 720)

print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
