"""Unit test: scalable video - the complete Dependency Descriptor parser (svc.py) and the layer forwarding of simulcast.py
(temporal / spatial layers inside one stream: frames dropped, no holes in sequence numbers, PictureIDs and frame numbers).

Run with:  python3 tools/tests/test_svc_unit.py
"""
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.methods.phone.simulcast as sim
import velkryn.methods.phone.svc as svc

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


class W:
    """Bit writer: builds descriptors the way the AV1 RTP spec writes them."""

    def __init__(self):
        self.bits = []

    def f(self, n, v):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ns(self, n, v):
        if n <= 1:
            return
        w = n.bit_length()
        m = (1 << w) - n
        if v < m:
            self.f(w - 1, v)
        else:
            t = v + m
            self.f(w - 1, t >> 1)
            self.f(1, t & 1)

    def bytes(self):
        b = self.bits + [0] * (-len(self.bits) % 8)
        return bytes(int("".join(map(str, b[i:i + 8])), 2) for i in range(0, len(b), 8))


def structure(templates, dts, dti, fdiffs=None, chains=None, res=None, offset=0):
    """templates: [(sid, tid)] in order; dti[t][dt]."""
    w = W()
    w.f(6, offset)
    w.f(5, dts - 1)
    for i, (s, t) in enumerate(templates):
        if i == len(templates) - 1:
            idc = 3
        else:
            ns_, nt = templates[i + 1]
            idc = 0 if (ns_, nt) == (s, t) else 1 if (ns_, nt) == (s, t + 1) else 2
        w.f(2, idc)
    for row in dti:
        for v in row:
            w.f(2, v)
    for t in range(len(templates)):
        for fd in (fdiffs[t] if fdiffs else []):
            w.f(1, 1)
            w.f(4, fd - 1)
        w.f(1, 0)
    cnt = len(chains[0]) if chains else 0
    w.ns(dts + 1, cnt)
    if cnt:
        for dt in range(dts):
            w.ns(cnt, 0)
        for row in chains:
            for v in row:
                w.f(4, v)
    if res:
        w.f(1, 1)
        for (wd, ht) in res:
            w.f(16, wd - 1)
            w.f(16, ht - 1)
    else:
        w.f(1, 0)
    return w


def dd(sof, eof, tmpl, fn, struct_w=None, active=None, dts=0, custom=None):
    w = W()
    w.f(1, sof)
    w.f(1, eof)
    w.f(6, tmpl)
    w.f(16, fn)
    if struct_w is not None or active is not None or custom is not None:
        w.f(1, 1 if struct_w is not None else 0)
        w.f(1, 1 if active is not None else 0)
        w.f(1, 1 if custom is not None else 0)
        w.f(2, 0)
        if struct_w is not None:
            w.bits += struct_w.bits
        if active is not None:
            w.f(dts, active)
        if custom is not None:
            for v in custom:
                w.f(2, v)
    return w.bytes()


# L1T3: templates 0 key T0, 1 T0, 2 T1, 3 T2; decode targets dt0 = T0, dt1 = T0+T1, dt2 = all
L1T3 = dict(templates=[(0, 0), (0, 0), (0, 1), (0, 2)], dts=3,
            dti=[[3, 3, 3], [3, 3, 3], [0, 2, 1], [0, 0, 2]], fdiffs=[[], [4], [2], [1]],
            chains=[[0], [4], [2], [1]])
# L2T1: S0 key, S0, S1 key, S1;  dt0 = S0, dt1 = S0 + S1;  render resolutions
L2T1 = dict(templates=[(0, 0), (0, 0), (1, 0), (1, 0)], dts=2, dti=[[3, 3], [3, 3], [0, 3], [0, 3]],
            fdiffs=[[], [1], [1], [1]], res=[(320, 180), (640, 360)])

# ---- parser ----
raw = dd(1, 1, 0, 1000, structure(**L1T3))
d = svc.parse_dd(raw, None)
st = d.structure
check("parse_dd: mandatory fields, attached structure (3 targets, 4 templates, 1 chain), template of the frame",
      d.sof and d.eof and d.fn == 1000 and d.template_id == 0 and st is not None and st.dt_cnt == 3 and len(st.sid) == 4
      and st.chain_cnt == 1 and d.sid == 0 and d.tid == 0 and d.dtis == [3, 3, 3] and d.extended)
check("structure.targets(): one operating point per decode target, lowest first", st.targets() == [(0, 0, 0), (0, 1, 1), (0, 2, 2)])
check("template fdiffs and chain fdiffs read", st.fdiffs == [[], [4], [2], [1]] and st.tmpl_chain == [[0], [4], [2], [1]])
d2 = svc.parse_dd(dd(1, 1, 2, 1001), st)
check("a descriptor of 3 bytes takes its layers and decode target indications from the template",
      d2.sid == 0 and d2.tid == 1 and d2.dtis == [0, 2, 1] and d2.structure is None and d2.length == 3)
d3 = svc.parse_dd(dd(1, 1, 3, 1002, custom=[2, 0, 1]), st)
check("custom decode target indications override the template's", d3.dtis == [2, 0, 1] and d3.tid == 2)
d4 = svc.parse_dd(dd(1, 1, 1, 1003, active=0b011, dts=3), st)
check("active decode targets bitmask", d4.active == 0b011 and d4.dtis == [3, 3, 3])
check("a descriptor without a known structure still gives its frame number (no layers)",
      svc.parse_dd(dd(0, 1, 5, 7), None).fn == 7 and svc.parse_dd(dd(0, 1, 5, 7), None).dtis is None)
try:
    svc.parse_dd(raw[:6], None)
    bad = False
except svc.DdError:
    bad = True
check("a truncated structure is an error, not a guess", bad)
st2 = svc.parse_dd(dd(1, 1, 0, 5, structure(**L2T1)), None).structure
check("render resolutions and spatial layers of L2T1", st2.resolutions == [(320, 180), (640, 360)] and st2.max_sid == 1
      and st2.targets() == [(0, 0, 0), (1, 0, 1)])
check("template ids are relative to template_id_offset (offset 5: id 7 = template 2)",
      svc.parse_dd(dd(1, 1, 7, 1, structure(**dict(L1T3, offset=5))), None).tid == 1)
w = W()
for n in (2, 3, 5, 6, 7, 9):
    for v in range(n):
        w.ns(n, v)
r = svc._Bits(w.bytes())
vals = [r.ns(n) for n in (2, 3, 5, 6, 7, 9) for _ in range(n)]
check("ns(n) (non-symmetric code) round trip", vals == [v for n in (2, 3, 5, 6, 7, 9) for v in range(n)])


# ---- the forwarder, AV1 + descriptor ----
def rtp(seq, ssrc, ts, payload, ext=None, pt=45, marker=0):
    if ext is None:
        return struct.pack(">BBHII", 0x80, (0x80 if marker else 0) | pt, seq, ts, ssrc) + payload
    body = bytes([sim.DD_EXT_ID, len(ext)]) + ext
    body += b"\0" * (-len(body) % 4)
    return (struct.pack(">BBHII", 0x90, (0x80 if marker else 0) | pt, seq, ts, ssrc) + struct.pack(">HH", 0x1000, len(body) // 4)
            + body + payload)


def av1_frame(seq, fn, tmpl, key=False, ts=None, **kw):
    ext = dd(1, 1, tmpl, fn, structure(**L1T3) if key else None, **kw)
    return rtp(seq, 10, ts or 90000 + fn * 3000, bytes([0x18 if key else 0x10]) + b"obu", ext, marker=1)


def parse_out(p):
    hl = sim.header_len(p)
    return struct.unpack_from(">H", p, 2)[0], p[hl:], sim.dd_parse(p)


src = sim.Source([10], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(2)
now = 1.0
outs = []
seq = 1
pattern = [1, 3, 2, 3]                                          # T0 T2 T1 T2
frames = [("key", 0, 1000)] + [("d", pattern[i % 4], 1001 + i) for i in range(12)]
for kind, t, fn in frames:
    p = av1_frame(seq, fn, 0 if kind == "key" else t, key=kind == "key")
    src.note_packet(0, len(p), now, p)
    outs.append(f.process(0, p, seq, now))
    seq += 1
    now += 0.033
check("L1T3: the first layer count is 3 (decode targets), the keyframe starts the stream", src.count == 3 and outs[0] is not None
      and all(o is not None for o in outs))
# target T0+T1: the T2 frames (template 3) are removed
f.set_target(1)
outs, fns, sqs = [], [], []
for i in range(16):
    t = pattern[i % 4]
    fn = 1013 + i
    p = av1_frame(seq, fn, t)
    src.note_packet(0, len(p), now, p)
    o = f.process(0, p, seq, now)
    seq += 1
    now += 0.033
    if o is not None:
        sqs.append(struct.unpack_from(">H", o[0], 2)[0])
        fns.append(sim.dd_parse(o[0])["fn"])
    outs.append((t, o))
check("target T0+T1: the T2 frames are not forwarded, T0 and T1 are", all((o is None) == (t == 3) for t, o in outs[1:])
      or all((o is None) == (t == 3) for t, o in outs[3:]))
check("... and the receiver sees NO hole: sequence numbers and frame numbers continue by 1",
      all(b - a == 1 for a, b in zip(sqs, sqs[1:])) and all(b - a == 1 for a, b in zip(fns, fns[1:])) and len(sqs) >= 7)
f.set_target(0)
got = []
for i in range(8):
    t = pattern[i % 4]
    p = av1_frame(seq, 1100 + i, t)
    src.note_packet(0, len(p), now, p)
    o = f.process(0, p, seq, now)
    seq += 1
    now += 0.033
    got.append((t, o is not None))
check("target T0: only the base layer frames pass (the step down takes effect at once, at a frame boundary)",
      all(ok_ == (t == 1) for t, ok_ in got[2:]))
f.set_target(2)
res = []
for i in range(8):
    t = pattern[i % 4]
    p = av1_frame(seq, 1200 + i, t)
    src.note_packet(0, len(p), now, p)
    o = f.process(0, p, seq, now)
    seq += 1
    now += 0.033
    res.append((t, o is not None))
check("target T2 again: the step up waits for a frame that is a switch point for it (a T2 frame, DTI 'switch')",
      res[:2] == [(1, True), (3, True)] or (res[0][1] is True and res[1] == (3, True)))
check("... then everything passes", all(ok_ for _, ok_ in res[2:]))

# a step up with no switch point: keyframe wanted after UPSWITCH_WAIT
src = sim.Source([10], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(0)
seq, now = 1, 1.0
for i in range(3):
    p = av1_frame(seq, 2000 + i, 0 if i == 0 else 1, key=i == 0)
    src.note_packet(0, len(p), now, p)
    f.process(0, p, seq, now)
    seq, now = seq + 1, now + 0.033
f.set_target(2)
for i in range(3):
    p = av1_frame(seq, 2010 + i, 1)
    src.note_packet(0, len(p), now, p)
    f.process(0, p, seq, now)
    seq, now = seq + 1, now + 0.033
check("a step up that finds no switch point asks for a keyframe of the stream after the wait",
      f.need_keyframe(now) is None and f.need_keyframe(now + sim.UPSWITCH_WAIT + 0.1) == 0)
p = av1_frame(seq, 2020, 0, key=True)
src.note_packet(0, len(p), now, p)
check("... a keyframe is a switch point", f.process(0, p, seq, now) is not None and f.point.tid == 2 and f.need_keyframe(now + 5) is None)

# a late packet of a dropped frame: its slot is filled with padding
src = sim.Source([10], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(1)
seq, now = 1, 1.0
pk = {}
for n, (fn, t, key) in enumerate([(3000, 0, True), (3001, 1, False), (3002, 3, False), (3003, 1, False)], start=1):
    pk[n] = av1_frame(n, fn, t, key=key)
    src.note_packet(0, len(pk[n]), now, pk[n])
src2 = sim.Source([10], codecs={45: "av1"})
o1 = f.process(0, pk[1], 1, 1.0)
o2 = f.process(0, pk[2], 2, 1.0)
o4 = f.process(0, pk[4], 4, 1.1)                                 # (3 is late)
src.note_packet(0, len(pk[3]), 1.2, pk[3])
o3 = f.process(0, pk[3], 3, 1.2)
check("L1T3 target T0+T1 with a late T2 packet: output numbers 1 2 4, then the late one fills slot 3",
      o1 is not None and o2 is not None and o4 is not None and o3 is not None
      and [struct.unpack_from(">H", x[0], 2)[0] for x in (o1, o2, o4, o3)] == [1, 2, 4, 3])
check("... the padding packet has the P bit, no marker and only padding bytes", o3[0][0] & 0x20 and not o3[0][1] & 0x80
      and len(o3[0]) == sim.header_len(pk[3]) + 4)
# the NACK path: a packet that was dropped by the drop list maps back to its input number
e = f.epochs[-1]
check("source_of: output numbers map back to the input numbers across removed packets", f.source_of(4)[1] == 4 and f.source_of(2)[1] == 2)
f2 = sim.Forwarder(src)
f2.set_target(0)
for n in (1, 2, 3, 4):
    f2.process(0, pk[n], n, 1.0)
check("target T0 only: input 1, 2 and 4 are base-layer frames, 3 is T2 -> output 1 2 3, and NACK for output 3 resends input 4",
      f2.packets == 3 and f2.source_of(3)[1] == 4 and f2.source_of(2)[1] == 2)

# ---- ROC: a receiver starts counting at ROC 0 ----
src = sim.Source([10], codecs={45: "av1"})
f = sim.Forwarder(src)
f.set_target(0)
p = av1_frame(5, 4000, 0, key=True)
o = f.process(0, p, (3 << 16) | 5, 1.0)
o2 = f.process(0, av1_frame(6, 4001, 1), (3 << 16) | 6, 1.0)
check("the first packet of a receiver that joined late (sender ROC 3) goes out with ROC 0 and the same sequence number",
      o[1] >> 16 == 0 and o[1] & 0xFFFF == 5 and o2[1] == 6 and f.source_of(6)[1] == (3 << 16) | 6)

# ---- VP8 with temporal layers ----
def vp8(seq, pid, tid, tl0, key=False, sync=False, ssrc=20, ts=None):
    desc = bytes([0x90, 0xE0, 0x80 | (pid >> 8), pid & 0xFF, tl0, (tid << 6) | (0x20 if sync else 0)])
    return rtp(seq, ssrc, ts or 9000 + pid * 3000, desc + (b"\x00" if key else b"\x01") + b"data", pt=100, marker=1)


def vp8_out(p):
    d = sim.vp8_parse(p, sim.header_len(p))
    return struct.unpack_from(">H", p, 2)[0], d["pic"][2], d["tl0"][1], d["tid"]


src = sim.Source([20], codecs={100: "vp8"})
f = sim.Forwarder(src)
f.set_target(0)
seq, now, tl0 = 1, 1.0, 0
res = []
pat = [0, 2, 1, 2]
for i in range(24):
    t = pat[i % 4]
    if t == 0:
        tl0 += 1
    p = vp8(seq, 100 + i, t, tl0, key=i == 0, sync=t > 0)
    src.note_packet(0, len(p), now, p)
    if i == 5:
        f.set_target(1)                                          # T0+T1 (layers: (0,0) (0,1) (0,2))
    o = f.process(0, p, seq, now)
    res.append((i, t, o))
    seq, now = seq + 1, now + 0.033
sent = [vp8_out(o[0]) for i, t, o in res if o is not None]
check("VP8 temporal layers are found (layers T0 / T0+T1 / all); the stream starts at its keyframe", src.count == 3 and res[0][2] is not None)
check("VP8 target T0+T1: T2 frames are dropped; PictureID and sequence numbers continue by 1 (no hole), TL0PICIDX untouched",
      all(b[1] - a[1] == 1 and b[0] - a[0] == 1 for a, b in zip(sent[:-1], sent[1:]))
      and all(o is None for i, t, o in res if t == 2 and i >= 8) and all(o is not None for i, t, o in res if t < 2 and i >= 8))
tl = [x[2] for x in sent]
check("... TL0PICIDX keeps its own numbering (T0 frames only)", all(b - a in (0, 1) for a, b in zip(tl, tl[1:])))
f.set_target(2)
res2 = []
for i in range(24, 40):
    t = pat[i % 4]
    if t == 0:
        tl0 += 1
    p = vp8(seq, 100 + i, t, tl0, sync=t == 2)                   # only T2 frames are sync points for T2
    src.note_packet(0, len(p), now, p)
    res2.append((t, f.process(0, p, seq, now)))
    seq, now = seq + 1, now + 0.033
check("VP8 step up to T2 at a frame with the layer-sync bit; afterwards T2 frames flow, numbering still continuous",
      all(o is not None for t, o in res2[4:]) and len({vp8_out(o[0])[1] for t, o in res2 if o is not None}) == sum(1 for t, o in res2 if o is not None)
      and (lambda ps: all(b - a == 1 for a, b in zip(ps, ps[1:])))([vp8_out(o[0])[1] for t, o in res2 if o is not None]))

# ---- VP9 spatial layers ----
def vp9(seq, pid, sid, tid=0, key=False, ssrc=30):
    b0 = 0x80 | 0x20 | 0x08 | 0x04 | (0 if key else 0x40)       # I L B E (+ P when predicted)
    if sid > 0:
        b0 = (b0 & ~0x40) | 0x40 if not key else b0
    desc = bytes([b0, 0x80 | (pid >> 8), pid & 0xFF, (tid << 5) | (sid << 1) | (1 if sid else 0), 1])
    return rtp(seq, ssrc, 9000 + pid * 3000, desc + b"vp9", pt=98, marker=1 if sid == 1 else 0)


src = sim.Source([30], codecs={98: "vp9"})
f = sim.Forwarder(src)
f.set_target(0)
seq, now = 1, 1.0
res = []
for pid in range(1, 13):
    for sid in (0, 1):
        p = vp9(seq, pid, sid, key=pid == 1 and sid == 0)
        src.note_packet(0, len(p), now, p)
        res.append((pid, sid, f.process(0, p, seq, now)))
        seq += 1
        now += 0.01
check("VP9 spatial layers are found: S0 and S0+S1, heights 360 / 720", src.count == 2 and src.heights == [360, 720])
out = [o for _, sid, o in res if o is not None]
check("VP9 target S0: the S1 frames are dropped, sequence numbers continue by 1", all(sid == 0 for _, sid, o in res if o is not None)
      and (lambda sq: all(b - a == 1 for a, b in zip(sq, sq[1:])))([struct.unpack_from(">H", o[0], 2)[0] for o in out]) and len(out) == 12)
f.set_target(1)
for pid in range(13, 16):
    for sid in (0, 1):
        p = vp9(seq, pid, sid)
        src.note_packet(0, len(p), now, p)
        o = f.process(0, p, seq, now)
        res.append((pid, sid, o))
        seq += 1
check("VP9 a step up in space needs a frame that does not predict from earlier pictures: none yet -> still S0 only",
      all(sid == 0 for pid, sid, o in res[-6:] if o is not None) and f.point.sid == 0)

# ---- a stream without any layering is ONE layer and everything passes ----
src = sim.Source([20], codecs={100: "vp8"})
f = sim.Forwarder(src)
f.set_target(0)
n_out = 0
for i in range(10):
    p = vp8(i + 1, 50 + i, 0, 1 + i, key=i == 0)
    src.note_packet(0, len(p), 1.0 + i * 0.03, p)
    n_out += f.process(0, p, i + 1, 1.0 + i * 0.03) is not None
check("no layers in the descriptors -> one layer, every frame is forwarded", src.count == 1 and n_out == 10)

print()
print(f"{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
