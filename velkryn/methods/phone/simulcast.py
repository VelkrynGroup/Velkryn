"""Simulcast layer selection for the SFU.

A WebRTC sender with simulcast (tgcalls: 3 layers, SSRC group ``SIM`` + one ``FID`` (RTX) group per layer) sends the same
picture at several resolutions on several SSRCs.  A receiver wants exactly ONE of them, chosen by what it asked for
(``ReceiverVideoConstraints`` over the SCTP data channel, ``sfu.py``), by how many layers the sender really sends and by how
lossy its downlink is (RTCP RR).  From the receiver's point of view the picture must remain ONE continuous stream, so a
``Forwarder`` (one per receiver and sender) rewrites what it forwards:

  * SSRC            -> always the base SSRC (first source of the SIM group);
  * sequence number -> continuous across layer switches (extended 32-bit counter, so SRTP roll-over stays consistent);
  * RTP timestamp   -> continuous; the gap at a switch comes from the NTP / RTP mapping of the senders' SRs (arrival times
                      when no SR was seen yet);
  * VP8 PictureID / TL0PICIDX -> continuous (the layers are independent encoders with independent counters; a jump would
                      make the receiver's frame-reference tracking drop the frames);
  * AV1 Dependency Descriptor frame number (RTP header extension, 16 bit) -> continuous, for every codec that sends one.
                      Its template ids and frame diffs are relative to the stream's own structure, which a keyframe carries,
                      so only the frame number needs the offset.

A switch happens ONLY on a keyframe of the new layer (VP8: S=1, partition 0, P bit 0; AV1: N bit or a Dependency Descriptor
that carries the template structure), the old layer keeps flowing until
it arrives; the SFU asks the sender for it (PLI).  Retransmissions are answered from the sender's packet cache through
``Forwarder.source_of`` (out sequence number -> layer SSRC + original sequence number).
"""
from __future__ import annotations

import struct

import bisect
from collections import OrderedDict

from velkryn.methods.phone import svc
from velkryn.methods.phone.bwe import nominal_bps

M32 = 0xFFFFFFFF
DEFAULT_CODECS = {100: "vp8"}               # what the join answer of sfu.py offers: payload type -> codec
KNOWN_CODECS = ("vp8", "vp9", "h264", "h265", "av1")
DD_EXT_ID = 12                              # RTP header extension id of the AV1 Dependency Descriptor in the join answer
DD_URI = "https://aomediacodec.github.io/av1-rtp-spec/#dependency-descriptor-rtp-header-extension"
UPSWITCH_WAIT = 1.0                         # a step up inside a stream that finds no switch point this long asks for a keyframe
FALLBACK_WAIT = 1.5                         # other codecs: a layer is switched to at a frame boundary after this long
LAYER_ACTIVE_TIMEOUT = 2.0                  # a layer that sent nothing for this long is not selected
KEYFRAME_RETRY = 0.7                        # seconds between PLIs for a pending layer switch
# heights of the layers by their number (WebRTC halves the resolution per layer: 720 / 360 / 180)
HEIGHTS = {1: [720], 2: [360, 720], 3: [180, 360, 720], 4: [90, 180, 360, 720]}


def layer_heights(n: int) -> list[int]:
    if n in HEIGHTS:
        return HEIGHTS[n]
    return [max(1, 720 >> (n - 1 - i)) for i in range(n)]


def pick_layer(heights: list[int], max_h: int) -> int:
    """The highest layer that fits ``max_h``; when even the lowest does not, the lowest."""
    best = 0
    for i, h in enumerate(heights):
        if h <= max_h:
            best = i
    return best


def ext_pos(pkt: bytes, ext_id: int) -> tuple[int, int] | None:
    """(offset, length) of the payload of one RTP header extension element (RFC 8285 one- and two-byte forms)."""
    if len(pkt) < 16 or not pkt[0] & 0x10:
        return None
    n = 12 + 4 * (pkt[0] & 0x0F)
    if len(pkt) < n + 4:
        return None
    prof, words = struct.unpack_from(">HH", pkt, n)
    start = n + 4
    body, i = pkt[start:start + 4 * words], 0
    if prof == 0xBEDE:
        while i < len(body):
            b = body[i]
            if b == 0:
                i += 1
                continue
            eid, ln = b >> 4, (b & 0x0F) + 1
            if eid == 15:
                break
            if eid == ext_id:
                return start + i + 1, ln
            i += 1 + ln
    elif prof & 0xFFF0 == 0x1000:
        while i + 2 <= len(body):
            eid = body[i]
            if eid == 0:
                i += 1
                continue
            ln = body[i + 1]
            if eid == ext_id:
                return start + i + 2, ln
            i += 2 + ln
    return None


def header_len(p: bytes) -> int | None:
    if len(p) < 12 or p[0] >> 6 != 2:
        return None
    n = 12 + 4 * (p[0] & 0x0F)
    if p[0] & 0x10:
        if len(p) < n + 4:
            return None
        n += 4 + 4 * struct.unpack_from(">H", p, n + 2)[0]
    return n if n <= len(p) else None


def vp8_parse(pkt: bytes, hl: int) -> dict | None:
    """The VP8 payload descriptor of an RTP packet (RFC 7741): where the PictureID / TL0PICIDX live, whether this packet
    starts a keyframe."""
    p = pkt[hl:]
    if not p:
        return None
    b0 = p[0]
    start = bool(b0 & 0x10) and (b0 & 0x07) == 0
    i = 1
    pic = tl0 = None
    tid, sync = 0, False
    if b0 & 0x80:
        if len(p) < 2:
            return None
        x = p[1]
        i = 2
        if x & 0x80:
            if len(p) <= i:
                return None
            if p[i] & 0x80:
                if len(p) <= i + 1:
                    return None
                pic = (hl + i, 2, ((p[i] & 0x7F) << 8) | p[i + 1])
                i += 2
            else:
                pic = (hl + i, 1, p[i] & 0x7F)
                i += 1
        if x & 0x40:
            if len(p) <= i:
                return None
            tl0 = (hl + i, p[i])
            i += 1
        if x & 0x30:
            if len(p) > i and x & 0x20:                          # T: TID (2 bits), Y (layer sync), KEYIDX
                tid, sync = p[i] >> 6, bool(p[i] & 0x20)
            i += 1
    if len(p) <= i:
        return {"key": False, "pic": pic, "tl0": tl0, "start": start, "tid": tid, "sync": sync}
    return {"key": start and not p[i] & 1, "pic": pic, "tl0": tl0, "start": start, "tid": tid, "sync": sync}


def vp9_parse(pkt: bytes, hl: int) -> dict | None:
    """VP9 payload descriptor (draft-ietf-payload-vp9): keyframe start = beginning of a frame (B), not inter-picture
    predicted (P = 0), lowest spatial layer; PictureID / TL0PICIDX positions for the rewrite."""
    p = pkt[hl:]
    if len(p) < 2:
        return None
    b0 = p[0]
    I, P, L, F, B = b0 & 0x80, b0 & 0x40, b0 & 0x20, b0 & 0x10, b0 & 0x08
    i = 1
    pic = tl0 = None
    sid = tid = 0
    up = False
    if I:
        if len(p) <= i:
            return None
        if p[i] & 0x80:
            if len(p) <= i + 1:
                return None
            pic = (hl + i, 2, ((p[i] & 0x7F) << 8) | p[i + 1])
            i += 2
        else:
            pic = (hl + i, 1, p[i] & 0x7F)
            i += 1
    if L:
        if len(p) <= i:
            return None
        sid, tid, up = (p[i] >> 1) & 7, p[i] >> 5, bool(p[i] & 0x10)
        i += 1
        if not F:
            if len(p) <= i:
                return None
            tl0 = (hl + i, p[i])
            i += 1
    return {"key": bool(B) and not P and sid == 0, "pic": pic, "tl0": tl0, "start": bool(B), "sid": sid, "tid": tid,
            "up": up, "pred": bool(P)}


def h264_parse(pkt: bytes, hl: int) -> dict | None:
    """H.264 (RFC 6184): a layer may be switched to at an SPS / IDR (single NAL, STAP-A containing one, or the start of
    an FU-A of an IDR).  Nothing to rewrite (no picture ids)."""
    p = pkt[hl:]
    if not p:
        return None
    t = p[0] & 0x1F
    key = t in (5, 7)
    if t == 24:                                              # STAP-A: NAL units with 16-bit sizes
        i = 1
        while i + 3 <= len(p):
            n = struct.unpack_from(">H", p, i)[0]
            if i + 2 < len(p) and p[i + 2] & 0x1F in (5, 7):
                key = True
            i += 2 + n
    elif t == 28:                                            # FU-A: only the start fragment of an IDR
        key = len(p) > 1 and bool(p[1] & 0x80) and (p[1] & 0x1F) == 5
    return {"key": key, "pic": None, "tl0": None}


def h265_parse(pkt: bytes, hl: int) -> dict | None:
    """H.265 (RFC 7798): a layer may be switched to at a VPS / SPS / PPS or an IRAP picture (BLA, IDR, CRA: NAL types 16..21),
    alone, inside an aggregation packet (48) or at the start of a fragmentation unit (49).  No picture ids to rewrite."""
    p = pkt[hl:]
    if len(p) < 3:
        return None

    def switchable(t: int) -> bool:
        return 16 <= t <= 21 or t in (32, 33, 34)
    t = (p[0] >> 1) & 0x3F
    key = switchable(t)
    if t == 48:                                              # aggregation packet: 16-bit sizes
        i = 2
        while i + 3 <= len(p):
            n = struct.unpack_from(">H", p, i)[0]
            if switchable((p[i + 2] >> 1) & 0x3F):
                key = True
            i += 2 + n
    elif t == 49:                                            # FU: only the start fragment of an IRAP picture
        key = bool(p[2] & 0x80) and 16 <= (p[2] & 0x3F) <= 21
    return {"key": key, "pic": None, "tl0": None}


def av1_parse(pkt: bytes, hl: int) -> dict | None:
    """AV1 (RTP payload spec): the aggregation header (Z Y W W N - - -) has N set on the first packet of a coded video
    sequence, i.e. of a keyframe that starts it; that packet begins an OBU (Z clear).  Nothing to rewrite here."""
    if len(pkt) <= hl:
        return None
    h = pkt[hl]
    return {"key": bool(h & 0x08) and not h & 0x80, "pic": None, "tl0": None}


def dd_parse(pkt: bytes) -> dict | None:
    """The mandatory part of an AV1 Dependency Descriptor: start / end of frame, template id, 16-bit frame number; ``key``:
    first packet of a frame that carries a template dependency structure (a new coded video sequence = a keyframe)."""
    pos = ext_pos(pkt, DD_EXT_ID)
    if pos is None or pos[1] < 3:
        return None
    off, ln = pos
    b0 = pkt[off]
    return {"off": off, "len": ln, "fn": (pkt[off + 1] << 8) | pkt[off + 2],
            "key": bool(b0 & 0x80) and ln > 3 and bool(pkt[off + 3] & 0x80)}


def describe(pkt: bytes, hl: int, codec: str | None) -> dict | None:
    if codec == "vp8":
        d = vp8_parse(pkt, hl)
    elif codec == "vp9":
        d = vp9_parse(pkt, hl)
    elif codec == "h264":
        d = h264_parse(pkt, hl)
    elif codec == "h265":
        d = h265_parse(pkt, hl)
    elif codec == "av1":
        d = av1_parse(pkt, hl)
    else:
        d = None
    dd = dd_parse(pkt)                                       # (any codec may carry a descriptor)
    if dd is not None:
        if d is None:
            d = {"key": False, "pic": None, "tl0": None}
        d["dd"] = dd
        if codec == "av1" and dd["key"]:
            d["key"] = True
    return d



class _Stream:
    """What is known about the frames of one RTP stream (SSRC)."""

    __slots__ = ("struct", "frames", "max_sid", "max_tid")

    def __init__(self):
        self.struct: svc.Structure | None = None            # the last Dependency Descriptor structure the stream attached
        self.frames: OrderedDict[int, tuple] = OrderedDict()  # frame number -> (sid, tid, dtis) of recent frames
        self.max_sid = self.max_tid = 0                     # highest layers seen in payload descriptors (no structure)


class Source:
    """Per sender: its streams (one per simulcast layer, or one) and the LAYERS a receiver can choose from - every operating
    point of every stream, lowest quality first (a plain simulcast stream is one layer; a stream with temporal / spatial
    scalability is several, see ``svc.py``)."""

    def __init__(self, ssrcs: list[int], rtx: dict[int, int] | None = None, codecs: dict[int, str] | None = None):
        self.codecs = dict(DEFAULT_CODECS if codecs is None else codecs)
        self.frame_start: dict[int, bool] = {}              # stream -> the packet being processed starts a frame
        self._marker: dict[int, bool] = {}
        self.ssrcs = list(ssrcs)
        self.base = self.ssrcs[0]
        self.rtx = rtx or {}
        self.index = {s: i for i, s in enumerate(self.ssrcs)}
        self.sr: dict[int, tuple[float, int]] = {}          # stream -> (ntp seconds, rtp timestamp) of the last SR
        self.seen: dict[int, float] = {}                    # stream -> arrival time of the last packet
        self.bytes: dict[int, int] = {}
        self.rate: dict[int, float] = {}                    # stream -> bits per second (smoothed)
        self._rate_t: dict[int, float] = {}
        self.pli_at: dict[int, float] = {}
        self.streams = [_Stream() for _ in self.ssrcs]
        self.lbytes: dict[int, int] = {}                    # layer -> bytes of the frames it takes in this window
        self.lrate: dict[int, float] = {}
        self._memo: tuple | None = None
        self.layers: list[svc.Layer] = []
        self.heights: list[int] = []
        self._rebuild()

    # ----- layers -----
    @property
    def count(self) -> int:
        return len(self.layers)

    def ssrc_of(self, layer: int) -> int:
        return self.ssrcs[self.layers[min(layer, len(self.layers) - 1)].stream]

    def _rebuild(self):
        n = len(self.ssrcs)
        base = layer_heights(n)
        layers: list[svc.Layer] = []
        for p in range(n):
            st = self.streams[p]
            pts: list[tuple[int, int, int | None]] = []
            if st.struct is not None:
                tg = st.struct.targets()
                if len(tg) > 1:
                    pts = list(tg)
            elif st.max_sid or st.max_tid:
                pts = [(s_, t_, None) for s_ in range(st.max_sid + 1) for t_ in range(st.max_tid + 1)]
            if not pts:
                layers.append(svc.Layer(p, height=base[p]))
                continue
            spatial = 1 + max(s_ for s_, _, _ in pts)
            res = st.struct.resolutions if st.struct is not None else []
            for s_, t_, dt in pts:
                h = res[s_][1] if s_ < len(res) else max(1, base[p] >> (spatial - 1 - s_))
                layers.append(svc.Layer(p, s_, t_, dt, h))
        for i, l in enumerate(layers):
            l.index = i
        self.layers, self.heights = layers, [l.height for l in layers]
        self.lbytes.clear()
        self.lrate.clear()

    def layer_rate(self, idx: int, now: float) -> float:
        """Bit/s of a layer: measured while its stream sends, else a nominal figure for its height."""
        l = self.layers[min(idx, len(self.layers) - 1)]
        if now - self.seen.get(l.stream, -1e9) < LAYER_ACTIVE_TIMEOUT:
            r = self.rate.get(l.stream, 0.0) if l.whole else self.lrate.get(l.index, 0.0)
            if r > 0:
                return r
        return float(nominal_bps(l.height))

    # ----- what a packet says -----
    def parsed(self, idx: int, pkt: bytes) -> tuple[int | None, str | None, dict | None, svc.Frame | None]:
        """(RTP header length, codec, payload descriptor info, frame) of a packet of stream ``idx`` (memoised for the packet
        being forwarded: every receiver's forwarder asks for the same one)."""
        m = self._memo
        if m is not None and m[0] is pkt and m[1] == idx:
            return m[2]
        hl = header_len(pkt)
        if hl is None:
            return None, None, None, None
        codec = self.codecs.get(pkt[1] & 0x7F)
        d = describe(pkt, hl, codec)
        fr = self._frame(idx, pkt, codec, d)
        res = (hl, codec, d, fr)
        self._memo = (pkt, idx, res)
        return res

    def _frame(self, idx: int, pkt: bytes, codec: str | None, d: dict | None) -> svc.Frame:
        fr = svc.Frame()
        st = self.streams[idx]
        if d is not None:
            fr.key = bool(d["key"])
            if d.get("pic") is not None:
                fr.pid = d["pic"][2]
            if codec == "vp8":
                fr.sid, fr.tid, fr.start = 0, d.get("tid", 0), bool(d.get("start"))
                fr.up_t = bool(d.get("sync")) or fr.key
            elif codec == "vp9":
                fr.sid, fr.tid, fr.start = d.get("sid", 0), d.get("tid", 0), bool(d.get("start"))
                fr.up_t = bool(d.get("up")) or fr.key
                fr.up_s = not d.get("pred") or fr.key
            dd = d.get("dd")
            if dd is not None:
                try:
                    x = svc.parse_dd(pkt[dd["off"]:dd["off"] + dd["len"]], st.struct)
                except svc.DdError:
                    x = None
                if x is not None:
                    fr.dd, fr.fn, fr.start = x, x.fn, x.sof
                    if x.structure is not None:
                        if st.struct is None or st.struct.key != x.structure.key:
                            st.struct = x.structure
                            st.frames.clear()
                            self._rebuild()
                        fr.key = fr.key or x.sof
                    sid, tid, dtis = x.sid, x.tid, x.dtis
                    if x.extended and dtis is not None:
                        st.frames[x.fn] = (sid, tid, dtis)
                        if len(st.frames) > 512:
                            st.frames.popitem(last=False)
                    elif x.fn in st.frames:
                        sid, tid, dtis = st.frames[x.fn]
                    if sid is not None:
                        fr.sid, fr.tid, fr.dtis = sid, tid, dtis
            if fr.sid is not None and st.struct is None and (fr.sid > st.max_sid or fr.tid > st.max_tid):
                st.max_sid, st.max_tid = max(st.max_sid, fr.sid), max(st.max_tid, fr.tid or 0)
                self._rebuild()
        return fr

    def note_packet(self, idx: int, size: int, now: float, pkt: bytes | None = None):
        self.seen[idx] = now
        fr = None
        if pkt is not None:                                  # does THIS packet start a frame (the previous one had the marker)?
            self.frame_start[idx] = self._marker.get(idx, True)
            self._marker[idx] = bool(pkt[1] & 0x80)
            fr = self.parsed(idx, pkt)[3]
        t0 = self._rate_t.setdefault(idx, now)
        self.bytes[idx] = self.bytes.get(idx, 0) + size
        if fr is not None:
            for l in self.layers:
                if l.stream == idx and not l.whole and l.takes(fr):
                    self.lbytes[l.index] = self.lbytes.get(l.index, 0) + size
        if now - t0 >= 1.0:
            self.rate[idx] = 0.5 * self.rate.get(idx, 0.0) + 0.5 * 8 * self.bytes[idx] / (now - t0)
            for l in self.layers:
                if l.stream == idx and not l.whole:
                    self.lrate[l.index] = 0.5 * self.lrate.get(l.index, 0.0) + 0.5 * 8 * self.lbytes.get(l.index, 0) / (now - t0)
                    self.lbytes[l.index] = 0
            self.bytes[idx], self._rate_t[idx] = 0, now

    def active(self, now: float) -> list[int]:
        """The layers whose stream sent something recently."""
        return [l.index for l in self.layers if now - self.seen.get(l.stream, -1e9) < LAYER_ACTIVE_TIMEOUT]

    def want_pli(self, idx: int, now: float) -> bool:
        """May a keyframe of stream ``idx`` be asked for now (throttled)?"""
        if now - self.pli_at.get(idx, -1e9) >= KEYFRAME_RETRY:
            self.pli_at[idx] = now
            return True
        return False


class _Epoch:
    """A stretch of one stream forwarded with fixed offsets.  Inside it frames / packets the receiver does not get are
    REMOVED from the numbering (sorted lists of the dropped input values), so the receiver sees no holes: it would take
    them for loss and ask for a keyframe."""

    __slots__ = ("start_out", "layer", "off_seq", "off_ts", "off_pid", "off_tl0", "off_fn", "sdrop", "pdrop", "fdrop",
                 "s_max", "p_max", "f_max", "p_last", "f_last", "p_mod")

    def __init__(self, start_out, layer, off_seq, off_ts, off_pid, off_tl0, off_fn=0):
        self.start_out, self.layer, self.off_seq, self.off_ts, self.off_pid, self.off_tl0, self.off_fn = \
            start_out, layer, off_seq, off_ts, off_pid, off_tl0, off_fn
        self.sdrop: list[int] = []                          # input sequence numbers (extended) not forwarded
        self.pdrop: list[int] = []                          # input PictureIDs (unwrapped) of frames not forwarded
        self.fdrop: list[int] = []                          # input descriptor frame numbers (unwrapped)
        self.s_max = -1                                     # highest input sequence number FORWARDED
        self.p_max = self.f_max = None                      # highest frame id forwarded (unwrapped)
        self.p_last = self.f_last = None                    # last unwrapped value seen (the reference of the unwrapping)
        self.p_mod = 0x8000

    def out_seq(self, ext_in: int) -> int:
        return ext_in + self.off_seq - bisect.bisect_left(self.sdrop, ext_in)

    def in_seq(self, out: int) -> int:
        x = out - self.off_seq
        for d in self.sdrop:
            if d <= x:
                x += 1
            else:
                break
        return x

    def drop_seq(self, ext_in: int) -> bool:
        """Remember a packet that is not forwarded; False when it is LATE (a higher one was forwarded already): its slot
        in the output exists and has to be filled (padding) instead."""
        if ext_in <= self.s_max:
            return False
        i = bisect.bisect_left(self.sdrop, ext_in)
        if i == len(self.sdrop) or self.sdrop[i] != ext_in:
            self.sdrop.insert(i, ext_in)
            if len(self.sdrop) > 4096:                      # old drops only matter to packets nobody can ask for any more
                del self.sdrop[:2048]
                self.off_seq -= 2048
        return True


def _unwrap(last: int | None, val: int, mod: int) -> int:
    if last is None:
        return val
    half = mod >> 1
    return last + ((val - last + half) % mod) - half


def _frame_out(drops: list[int], off: int, ext: int, mask: int) -> int:
    return (ext + off - bisect.bisect_left(drops, ext)) & mask


class Forwarder:
    """What ONE receiver gets of ONE sender (simulcast streams and / or scalable layers)."""

    def __init__(self, src: Source, adopt: bool = False, roc_base=None):
        self.src = src
        self.cur: int | None = None             # STREAM being forwarded
        self.point: svc.Layer | None = None     # the layer applied to it
        self.target: int | None = None          # layer (index in src.layers) the receiver should get (None: nothing)
        self.steps = 0                          # how many layers below the top the receiver's downlink loss allows
        self.bad = self.good = 0
        self.epochs: list[_Epoch] = []
        self.adopt = adopt                      # take over a stream the receiver is already getting: no keyframe needed
        self.roc_base = roc_base                # ext -> ROC the receiver counts from (None: the first packet's)
        self.last_out = -1                      # highest forwarded extended sequence number (receiver's numbering)
        self.last_ts = 0
        self.last_in_ts = 0
        self.last_pid = 0
        self.last_tl0 = 0
        self.last_fn = 0
        self.last_emit = 0.0
        self.packets = 0
        self.octets = 0
        self.switches = 0
        self.pending_since: float | None = None

    # ----- control -----
    @property
    def cap(self) -> int:
        """Highest layer the receiver's downlink loss allows."""
        return max(0, self.src.count - 1 - self.steps)

    def want_layer(self) -> svc.Layer | None:
        if self.target is None or not self.src.layers:
            return None
        return self.src.layers[min(self.target, len(self.src.layers) - 1)]

    def set_target(self, idx: int | None):
        if idx != self.target:
            self.pending_since = None
        self.target = idx
        if idx is None:                          # paused: the next start is a fresh epoch (no sequence-number gap)
            self.cur = self.point = None

    def pli_stream(self) -> int | None:
        """The stream a PLI of the receiver is meant for."""
        if self.cur is not None:
            return self.cur
        w = self.want_layer()
        return None if w is None else w.stream

    def need_keyframe(self, now: float) -> int | None:
        """The stream whose keyframe a pending start / switch waits for (throttled), else None."""
        w = self.want_layer()
        if w is None:
            return None
        if w.stream != self.cur:
            return w.stream if self.src.want_pli(w.stream, now) else None
        if self.pending_since is not None and now - self.pending_since >= UPSWITCH_WAIT and self.src.want_pli(w.stream, now):
            return w.stream                      # a step up inside the stream found no switch point: a keyframe is one
        return None

    def on_loss(self, fraction: int):
        """Receiver report: ``fraction`` is the 8-bit loss fraction of the last interval."""
        if fraction > 26:                        # > 10 % lost
            self.bad, self.good = self.bad + 1, 0
        elif fraction < 5:
            self.good, self.bad = self.good + 1, 0
        else:
            self.bad = self.good = 0
        if self.bad >= 2 and self.cap > 0:
            self.steps, self.bad = self.steps + 1, 0
        elif self.good >= 8 and self.steps > 0:
            self.steps, self.good = self.steps - 1, 0

    # ----- forwarding -----
    def process(self, layer: int, pkt: bytes, ext_in: int, now: float) -> tuple[bytes, int] | None:
        """One packet of stream ``layer`` arrived -> the rewritten packet and its extended sequence number, or None
        (not for this receiver)."""
        want = self.want_layer()
        if want is None:
            return None
        hl, codec, d, fr = self.src.parsed(layer, pkt)
        if hl is None:
            return None
        if layer != self.cur:
            if layer != want.stream:
                return None
            if not self.adopt:
                if codec in KNOWN_CODECS:
                    if d is None or not d["key"]:             # a switch (or the start) needs a keyframe
                        return None
                elif not self._fallback_ok(layer, now):       # unknown codec: a frame boundary after a wait
                    return None
            self.adopt = False
            self._begin(layer, pkt, ext_in, now, d, want)
        else:
            e = self.epochs[-1]
            if e.out_seq(ext_in) < e.start_out:
                return None                                   # older than the first packet we forwarded of this stream
            if want.stream == layer:
                self._settle(want, fr, now)
        e = self.epochs[-1]
        take = self.point.takes(fr)
        return self._emit(e, pkt, hl, d, fr, ext_in, now, take, track=True)

    def _settle(self, want: svc.Layer, fr: svc.Frame, now: float):
        """Inside one stream: move to the wanted layer at a frame boundary - down at once, up at a switch point."""
        pt = self.point
        if pt is want or (pt.sid, pt.tid, pt.dt, pt.stream) == (want.sid, want.tid, want.dt, want.stream):
            self.point, self.pending_since = want, None
            return
        if not fr.start and not fr.key:
            return
        up = (want.sid or 0) > (pt.sid or 0) or (want.tid or 0) > (pt.tid or 0)
        if not up or want.reached_by(fr, pt):
            self.point, self.pending_since = want, None
        elif self.pending_since is None:
            self.pending_since = now

    def _fallback_ok(self, layer: int, now: float) -> bool:
        if self.pending_since is None:
            self.pending_since = now
            return False
        return now - self.pending_since >= FALLBACK_WAIT and self.src.frame_start.get(layer, True)

    def _begin(self, layer: int, pkt: bytes, ext_in: int, now: float, d: dict | None, want: svc.Layer):
        self.pending_since = None
        ts_in, = struct.unpack_from(">I", pkt, 4)
        if not self.epochs:                      # the receiver counts from ROC 0 (its SRTP context starts there)
            roc = ext_in >> 16 if self.roc_base is None else self.roc_base(ext_in >> 16)
            e = _Epoch(ext_in - (roc << 16), layer, -(roc << 16), 0, 0, 0)
        else:
            off_seq = self.last_out + 1 - ext_in
            e = _Epoch(self.last_out + 1, layer, off_seq, (self.last_ts + self._gap(layer, ts_in, now) - ts_in) & M32,
                       0, 0)
            if d is not None:
                if d["pic"] is not None:
                    e.off_pid = self.last_pid + 1 - d["pic"][2]
                if d["tl0"] is not None:
                    e.off_tl0 = self.last_tl0 + 1 - d["tl0"][1]
                if d.get("dd") is not None:
                    e.off_fn = (self.last_fn + 1 - d["dd"]["fn"]) & 0xFFFF
        self.epochs.append(e)
        if len(self.epochs) > 16:
            del self.epochs[0]
        self.cur, self.point = layer, want
        self.switches += 1

    def _gap(self, new: int, ts_in: int, now: float) -> int:
        """RTP ticks (90 kHz) between the last frame we forwarded and the frame that starts the new layer."""
        old = self.cur
        sr_old, sr_new = self.src.sr.get(old), self.src.sr.get(new)
        if sr_old is not None and sr_new is not None:
            t_old = sr_old[0] + (((self.last_in_ts - sr_old[1]) + 0x80000000 & M32) - 0x80000000) / 90000.0
            t_new = sr_new[0] + (((ts_in - sr_new[1]) + 0x80000000 & M32) - 0x80000000) / 90000.0
            gap = int(round((t_new - t_old) * 90000))
        else:
            gap = int((now - self.last_emit) * 90000)
        return max(1, min(gap, 90000 * 10))

    def _emit(self, e: _Epoch, pkt: bytes, hl: int, d: dict | None, fr: svc.Frame | None, ext_in: int, now: float,
              take: bool, track: bool):
        ts_in, = struct.unpack_from(">I", pkt, 4)
        pic, dd = (d.get("pic"), d.get("dd")) if d is not None else (None, None)
        # frame identities, unwrapped against the epoch's last value (a retransmission leaves the state alone)
        pe = fe = None
        if pic is not None:
            e.p_mod = 0x8000 if pic[1] == 2 else 0x80
            pe = _unwrap(e.p_last, pic[2], e.p_mod)
        if dd is not None:
            fe = _unwrap(e.f_last, dd["fn"], 0x10000)
        if not take:
            if track:
                if e.drop_seq(ext_in):
                    if pe is not None and (e.p_max is None or pe > e.p_max) and pe not in e.pdrop:
                        bisect.insort(e.pdrop, pe)
                        if len(e.pdrop) > 4096:
                            del e.pdrop[:2048]
                            e.off_pid -= 2048
                    if fe is not None and (e.f_max is None or fe > e.f_max) and fe not in e.fdrop:
                        bisect.insort(e.fdrop, fe)
                        if len(e.fdrop) > 4096:
                            del e.fdrop[:2048]
                            e.off_fn -= 2048
                    if pe is not None:
                        e.p_last = pe if e.p_last is None else max(e.p_last, pe)
                    if fe is not None:
                        e.f_last = fe if e.f_last is None else max(e.f_last, fe)
                    return None
                return self._padding(e, pkt, hl, ext_in, ts_in)      # late: its slot is already a hole -> fill it
            return None
        out_ext = e.out_seq(ext_in)
        if out_ext < 0:
            return None
        b = bytearray(pkt)
        struct.pack_into(">HI", b, 2, out_ext & 0xFFFF, (ts_in + e.off_ts) & M32)
        struct.pack_into(">I", b, 8, self.src.base)
        pid = tl0 = fn = None
        if pic is not None:
            off, size, val = pic
            pid = _frame_out(e.pdrop, e.off_pid, pe, e.p_mod - 1)
            if size == 2:
                b[off], b[off + 1] = 0x80 | (pid >> 8), pid & 0xFF
            else:
                b[off] = pid
        if d is not None and d.get("tl0") is not None:
            off, val = d["tl0"]
            tl0 = (val + e.off_tl0) & 0xFF
            b[off] = tl0
        if dd is not None:
            fn = _frame_out(e.fdrop, e.off_fn, fe, 0xFFFF)
            b[dd["off"] + 1], b[dd["off"] + 2] = fn >> 8, fn & 0xFF
        if track:
            e.s_max = max(e.s_max, ext_in)
            if pe is not None:
                e.p_max = pe if e.p_max is None else max(e.p_max, pe)
                e.p_last = pe if e.p_last is None else max(e.p_last, pe)
            if fe is not None:
                e.f_max = fe if e.f_max is None else max(e.f_max, fe)
                e.f_last = fe if e.f_last is None else max(e.f_last, fe)
            if out_ext > self.last_out:
                self.last_out = out_ext
                self.last_ts = (ts_in + e.off_ts) & M32
                self.last_in_ts = ts_in
                if pid is not None:
                    self.last_pid = pid
                if tl0 is not None:
                    self.last_tl0 = tl0
                if fn is not None:
                    self.last_fn = fn
            self.last_emit = now
            self.packets += 1
            self.octets += len(pkt) - hl
        return bytes(b), out_ext

    def _padding(self, e: _Epoch, pkt: bytes, hl: int, ext_in: int, ts_in: int):
        """An RTP packet that carries nothing (RFC 3550 padding only) in the slot of a packet this receiver does not get but
        whose number the receiver would otherwise wait for."""
        out_ext = e.out_seq(ext_in)
        if out_ext < 0:
            return None
        b = bytearray(pkt[:hl])
        b[0] |= 0x20
        b[1] &= 0x7F
        struct.pack_into(">HI", b, 2, out_ext & 0xFFFF, (ts_in + e.off_ts) & M32)
        struct.pack_into(">I", b, 8, self.src.base)
        return bytes(b) + b"\0\0\0\4", out_ext

    # ----- retransmissions -----
    def source_of(self, seq16: int) -> tuple[int, int, _Epoch] | None:
        """A receiver NACKed ``seq16`` of the forwarded stream -> (stream, extended sequence number at the sender, epoch)."""
        if self.last_out < 0 or not self.epochs:
            return None
        ext = self.last_out - ((self.last_out - seq16) & 0xFFFF)
        if self.last_out - ext > 0x7FFF or ext < self.epochs[0].start_out:
            return None
        e = self.epochs[0]
        for c in self.epochs:
            if c.start_out <= ext:
                e = c
        return e.layer, e.in_seq(ext), e

    def resend(self, e: _Epoch, pkt: bytes, ext_in: int, now: float) -> tuple[bytes, int] | None:
        hl = header_len(pkt)
        if hl is None:
            return None
        d = describe(pkt, hl, self.src.codecs.get(pkt[1] & 0x7F))
        return self._emit(e, pkt, hl, d, None, ext_in, now, True, track=False)

    # ----- sender reports -----
    def sender_info(self, layer: int, rtp_ts: int) -> tuple[int, int, int, int] | None:
        """For an SR of stream ``layer`` -> (SSRC, RTP timestamp, packet count, octet count) as the receiver should see them;
        None when this stream is not what the receiver gets."""
        if layer != self.cur or not self.epochs:
            return None
        return self.src.base, (rtp_ts + self.epochs[-1].off_ts) & M32, self.packets, self.octets
