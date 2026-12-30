"""Scalable video (SVC, temporal layers) for the SFU: what a frame belongs to and which frames a receiver may be given.

One RTP stream can carry several quality levels at once - spatial layers (VP9 / AV1 SVC) and temporal layers (VP8, VP9, AV1).
The sender describes every frame in the codec's payload descriptor (VP8, VP9) or in the AV1 Dependency Descriptor (RTP header
extension, any codec).  This module reads those descriptions; ``simulcast.py`` uses them to forward a *subset* of the frames
of one stream so that a receiver with a slow link gets a lighter picture without any re-encoding.

  * ``Structure`` / ``parse_dd``: the complete Dependency Descriptor (AV1 RTP spec, appendix A.8): the template dependency
    structure (templates: spatial / temporal ids, decode target indications, frame diffs, chains, render resolutions), the
    active decode targets and the per-frame customizations.
  * ``Layer``: one operating point = what a receiver can ask for (a decode target of a structure, or "spatial <= s,
    temporal <= t" for the codecs without one).  ``Layer.takes(frame)`` says whether a frame belongs to it.
  * ``frame_info``: one packet -> ``Frame`` (spatial id, temporal id, start of frame, whether the frame is a place where a
    receiver can start / move up, decode target indications).
"""
from __future__ import annotations

import struct

DTI_NOT_PRESENT, DTI_DISCARDABLE, DTI_SWITCH, DTI_REQUIRED = 0, 1, 2, 3


class DdError(ValueError):
    pass


class _Bits:
    def __init__(self, data: bytes, pos: int = 0):
        self.d, self.pos = data, pos

    def left(self) -> int:
        return len(self.d) * 8 - self.pos

    def f(self, n: int) -> int:
        if n < 0 or n > self.left():
            raise DdError("truncated")
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.d[self.pos >> 3] >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ns(self, n: int) -> int:
        """Non-symmetric unsigned encoding of a value in 0 .. n-1 (AV1 spec 4.10.10)."""
        if n <= 1:
            return 0
        w, x = 0, n
        while x:
            x >>= 1
            w += 1
        m = (1 << w) - n
        v = self.f(w - 1)
        if v < m:
            return v
        return (v << 1) - m + self.f(1)


class Structure:
    """A template dependency structure (the receiver's reference for every template id until a new structure arrives)."""

    __slots__ = ("offset", "dt_cnt", "sid", "tid", "dti", "fdiffs", "chain_cnt", "dt_chain", "tmpl_chain", "resolutions",
                 "max_sid", "key")

    def __init__(self):
        self.offset = 0
        self.dt_cnt = 1
        self.sid: list[int] = []
        self.tid: list[int] = []
        self.dti: list[list[int]] = []
        self.fdiffs: list[list[int]] = []
        self.chain_cnt = 0
        self.dt_chain: list[int] = []
        self.tmpl_chain: list[list[int]] = []
        self.resolutions: list[tuple[int, int]] = []
        self.max_sid = 0
        self.key = b""                                            # the raw bytes (same structure <=> same bytes)

    def template(self, template_id: int) -> int | None:
        i = (template_id + 64 - self.offset) % 64
        return i if i < len(self.sid) else None

    def targets(self) -> list[tuple[int, int, int]]:
        """(spatial id, temporal id, decode target) of every decode target: the highest layer its frames reach, lowest
        quality first.  Targets that reach the same (spatial, temporal) pair are one operating point."""
        out: dict[tuple[int, int], int] = {}
        for dt in range(self.dt_cnt):
            ts = [t for t in range(len(self.sid)) if self.dti[t][dt] != DTI_NOT_PRESENT]
            sid = max((self.sid[t] for t in ts), default=0)
            tid = max((self.tid[t] for t in ts), default=0)
            out.setdefault((sid, tid), dt)
        return sorted((s, t, dt) for (s, t), dt in out.items())


def _parse_structure(r: _Bits) -> Structure:
    st = Structure()
    st.offset = r.f(6)
    st.dt_cnt = r.f(5) + 1
    sid = tid = 0
    while True:                                                   # template_layers()
        st.sid.append(sid)
        st.tid.append(tid)
        st.max_sid = max(st.max_sid, sid)
        idc = r.f(2)
        if idc == 1:
            tid += 1
        elif idc == 2:
            tid, sid = 0, sid + 1
        elif idc == 3:
            break
        if len(st.sid) > 64:
            raise DdError("too many templates")
    n = len(st.sid)
    st.dti = [[r.f(2) for _ in range(st.dt_cnt)] for _ in range(n)]
    for _ in range(n):                                            # template_fdiffs()
        fd = []
        while r.f(1):
            fd.append(r.f(4) + 1)
        st.fdiffs.append(fd)
    st.chain_cnt = r.ns(st.dt_cnt + 1)                            # template_chains()
    if st.chain_cnt:
        st.dt_chain = [r.ns(st.chain_cnt) for _ in range(st.dt_cnt)]
        st.tmpl_chain = [[r.f(4) for _ in range(st.chain_cnt)] for _ in range(n)]
    else:
        st.tmpl_chain = [[] for _ in range(n)]
    if r.f(1):                                                    # render_resolutions()
        st.resolutions = [(r.f(16) + 1, r.f(16) + 1) for _ in range(st.max_sid + 1)]
    return st


class Dd:
    """One parsed descriptor."""

    __slots__ = ("sof", "eof", "template_id", "fn", "structure", "active", "sid", "tid", "dtis", "length", "extended")

    def __init__(self):
        self.sof = self.eof = False
        self.template_id = self.fn = 0
        self.structure: Structure | None = None                   # a structure ATTACHED to this packet (a new one)
        self.active: int | None = None                            # active decode targets bitmask, when sent
        self.sid: int | None = None                               # of the frame (None: no structure known to read it)
        self.tid: int | None = None
        self.dtis: list[int] | None = None
        self.length = 0
        self.extended = False


def parse_dd(data: bytes, known: Structure | None) -> Dd:
    """The descriptor in ``data`` (the extension element), the structure being the last one the stream attached (None before
    the first).  Raises DdError when the bytes are not a valid descriptor.  The mandatory fields are always filled;
    ``sid`` / ``tid`` / ``dtis`` need a structure."""
    if len(data) < 3:
        raise DdError("short")
    d = Dd()
    d.length = len(data)
    d.sof, d.eof = bool(data[0] & 0x80), bool(data[0] & 0x40)
    d.template_id = data[0] & 0x3F
    d.fn = (data[1] << 8) | data[2]
    st = known
    custom_dtis = False
    if len(data) > 3:
        d.extended = True
        r = _Bits(data, 24)
        struct_present, active_present, custom_dtis = r.f(1), r.f(1), bool(r.f(1))
        r.f(2)                                                    # custom_fdiffs_flag, custom_chains_flag: not needed here
        if struct_present:
            start = r.pos
            st = d.structure = _parse_structure(r)
            end = r.pos
            st.key = _slice_bits(data, start, end)
        if active_present:
            if st is None:
                raise DdError("active decode targets without a structure")
            d.active = r.f(st.dt_cnt)
        if st is not None:
            i = st.template(d.template_id)
            if i is not None:
                d.sid, d.tid = st.sid[i], st.tid[i]
                d.dtis = [r.f(2) for _ in range(st.dt_cnt)] if custom_dtis else list(st.dti[i])
        return d
    if st is not None:
        i = st.template(d.template_id)
        if i is not None:
            d.sid, d.tid, d.dtis = st.sid[i], st.tid[i], list(st.dti[i])
    return d


def _slice_bits(data: bytes, start: int, end: int) -> bytes:
    n = end - start
    v = int.from_bytes(data, "big") >> (len(data) * 8 - end)
    return (v & ((1 << n) - 1)).to_bytes((n + 7) // 8, "big") + bytes([n & 7])


class Layer:
    """One operating point of a stream: the frames a receiver given this layer is sent."""

    __slots__ = ("stream", "sid", "tid", "dt", "height", "index", "whole")

    def __init__(self, stream: int, sid: int | None = None, tid: int | None = None, dt: int | None = None, height: int = 720):
        self.stream, self.sid, self.tid, self.dt, self.height = stream, sid, tid, dt, height
        self.whole = sid is None and dt is None                   # the whole stream: nothing is ever left out
        self.index = 0

    def takes(self, f: "Frame") -> bool:
        if self.whole:
            return True
        if self.dt is not None and f.dtis is not None:
            return self.dt < len(f.dtis) and f.dtis[self.dt] != DTI_NOT_PRESENT
        if f.sid is None and f.tid is None:                       # nothing known about the frame: do not lose it
            return True
        return (f.sid or 0) <= (self.sid or 0) and (f.tid or 0) <= (self.tid or 0)

    def reached_by(self, f: "Frame", cur: "Layer") -> bool:
        """May a receiver that gets ``cur`` start getting this (higher) layer at frame ``f``?"""
        if f.key:
            return True
        if self.dt is not None and f.dtis is not None and self.dt < len(f.dtis):
            return f.dtis[self.dt] == DTI_SWITCH and f.start
        # payload descriptors without decode targets: a temporal step up needs a sync frame of the new temporal layer; a
        # spatial step up needs a frame of that spatial layer that does not predict from an earlier picture
        up_s, up_t = (self.sid or 0) > (cur.sid or 0), (self.tid or 0) > (cur.tid or 0)
        if not f.start:
            return False
        if up_s and not f.up_s:
            return False
        if up_t and not f.up_t:
            return False
        return up_s or up_t


class Frame:
    """What one packet says about its frame."""

    __slots__ = ("sid", "tid", "start", "key", "dtis", "up_t", "up_s", "fn", "pid", "dd")

    def __init__(self):
        self.sid: int | None = None
        self.tid: int | None = None
        self.start = False
        self.key = False
        self.dtis: list[int] | None = None
        self.up_t = False                                         # a frame of its temporal layer a receiver may start at
        self.up_s = False
        self.fn: int | None = None                                # frame identity (Dependency Descriptor frame number)
        self.pid: int | None = None                               # ... or PictureID
        self.dd: Dd | None = None
