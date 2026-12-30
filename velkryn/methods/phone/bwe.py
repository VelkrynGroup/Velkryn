"""Downlink bandwidth estimation for the SFU (SFU -> one receiver).

An SFU has to know how much a RECEIVER can take, otherwise it can only guess a simulcast layer.  Every media packet the SFU
sends to a receiver carries a transport-wide sequence number of the SFU's OWN per-receiver counter (the senders' numbers would
be meaningless to the receiver); the receiver reports arrival times back in RTCP transport-wide-cc feedback
(draft-holmer-rmcat-transport-wide-cc-extensions-01, the format ``Sfu.twcc_feedback`` builds in the other direction).  From
the feedback ``Estimator`` derives:

  * the delivery rate of the last half second,
  * the loss fraction,
  * a delay-gradient signal (the one-way delay grows when a queue builds up before the bottleneck: arrival spacing larger
    than sending spacing),

and runs a simple AIMD controller on them: decrease to 85 % of the delivery rate on over-use or by half the loss fraction on
heavy loss, hold for a second, then increase ~8 % per second but never beyond 1.5 x the delivery rate (+100 kbit/s) - an
application-limited sender (the SFU itself sends little when the layers are small) must not inflate the estimate.
``allocate`` shares that estimate between the senders a receiver subscribes to.
"""
from __future__ import annotations

import struct
from collections import deque

START_BPS = 2_000_000
MIN_BPS = 150_000
MAX_BPS = 12_000_000
AUDIO_BPS = 40_000                  # budget kept for each audio stream
HEADROOM = 0.9                      # fraction of the estimate video may use
UPGRADE_MARGIN = 0.85               # a layer is only raised when it fits with this margin (hysteresis)
NOMINAL_BPS = {90: 80_000, 180: 200_000, 360: 600_000, 720: 1_800_000, 1080: 3_500_000}


def nominal_bps(height: int) -> int:
    best = min(NOMINAL_BPS, key=lambda h: abs(h - height))
    return NOMINAL_BPS[best]


def parse_twcc(fb: bytes) -> list[tuple[int, int | None]]:
    """RTCP transport-wide-cc feedback (a whole RTPFB fmt 15 packet) -> [(sequence number, arrival in microseconds or None)]."""
    if len(fb) < 20 or fb[1] != 205 or fb[0] & 0x1F != 15:
        return []
    base, count, word = struct.unpack_from(">HHI", fb, 12)
    ref = word >> 8
    if ref & 0x800000:
        ref -= 1 << 24
    syms: list[int] = []
    i = 20
    while len(syms) < count and i + 2 <= len(fb):
        c, = struct.unpack_from(">H", fb, i)
        i += 2
        if not c & 0x8000:                                       # run length chunk
            syms += [(c >> 13) & 3] * (c & 0x1FFF)
        elif c & 0x4000:                                         # status vector, 2-bit symbols
            syms += [(c >> (12 - 2 * j)) & 3 for j in range(7)]
        else:                                                    # status vector, 1-bit symbols
            syms += [(c >> (13 - j)) & 1 for j in range(14)]
    syms = syms[:count]
    t = ref * 64000
    out = []
    for k, sym in enumerate(syms):
        seq = (base + k) & 0xFFFF
        if sym == 0:
            out.append((seq, None))
        elif sym == 1:
            if i + 1 > len(fb):
                break
            t += fb[i] * 250
            i += 1
            out.append((seq, t))
        elif sym == 2:
            if i + 2 > len(fb):
                break
            t += struct.unpack_from(">h", fb, i)[0] * 250
            i += 2
            out.append((seq, t))
        else:
            out.append((seq, None))
    return out


class Estimator:
    """AIMD bandwidth estimate fed by transport-wide-cc feedback of one receiver."""

    def __init__(self, start: int = START_BPS):
        self.estimate = float(start)
        self.acked_rate = 0.0
        self.loss = 0.0
        self.hold_until = 0.0
        self.last_update: float | None = None
        self.last_decrease = -1e9
        self.win: deque = deque()                 # (arrival seconds, bytes) of the last 0.5 s
        self.feedbacks = 0
        self.state = "normal"                     # normal / overuse / loss

    def on_feedback(self, rows: list[tuple[float, int, int | None]], now: float):
        """``rows``: [(send time (s), size (bytes), arrival (microseconds) or None)] in sequence order."""
        if not rows:
            return
        self.feedbacks += 1
        recv = [r for r in rows if r[2] is not None]
        lost = len(rows) - len(recv)
        self.loss = lost / len(rows)
        for _, size, arr in recv:
            self.win.append((arr / 1e6, size))
        if self.win:
            newest = self.win[-1][0]
            while self.win and newest - self.win[0][0] > 0.5:
                self.win.popleft()
            span = max(0.1, newest - self.win[0][0])
            self.acked_rate = 8 * sum(b for _, b in self.win) / span
        growth = 0.0
        if len(recv) >= 3:                                         # arrival spacing vs sending spacing
            growth = (recv[-1][2] - recv[0][2]) / 1e6 - (recv[-1][0] - recv[0][0])
        dt = 0.1 if self.last_update is None else min(1.0, max(0.0, now - self.last_update))
        self.last_update = now
        if len(rows) >= 5 and self.loss > 0.10:
            self.state = "loss"
            if now - self.last_decrease > 0.3:
                self.estimate *= 1 - 0.5 * self.loss
                self.last_decrease, self.hold_until = now, now + 1.0
        elif len(recv) >= 3 and growth > 0.010:
            self.state = "overuse"
            if now - self.last_decrease > 0.3:
                self.estimate = min(self.estimate * 0.95, 0.85 * self.acked_rate) if self.acked_rate else self.estimate * 0.85
                self.last_decrease, self.hold_until = now, now + 1.0
        else:
            self.state = "normal"
            if now >= self.hold_until:
                limit = 1.5 * self.acked_rate + 100_000 if self.acked_rate else self.estimate
                self.estimate = max(self.estimate, min(self.estimate * 1.08 ** dt, limit))
        self.estimate = max(float(MIN_BPS), min(float(MAX_BPS), self.estimate))


def allocate(budget: float, wants: dict, rates: dict, current: dict, priority) -> dict:
    """Share ``budget`` (bit/s) between simulcast senders.

    ``wants[k]``: highest layer receiver may get of sender ``k`` (None: nothing); ``rates[k][i]``: bit/s of layer i;
    ``current[k]``: layer it gets now (or None).  Every sender starts on layer 0, then single steps up go to the sender with
    the best ``priority(k)`` that still fits; a step above the current layer needs ``UPGRADE_MARGIN`` headroom."""
    idx = {k: 0 for k, w in wants.items() if w is not None}
    cost = sum(rates[k][0] for k in idx)
    while True:
        for k in sorted(idx, key=lambda k: (priority(k), idx[k])):
            i = idx[k]
            if i >= wants[k]:
                continue
            delta = rates[k][i + 1] - rates[k][i]
            cur = current.get(k)
            limit = budget if cur is not None and i + 1 <= cur else budget * UPGRADE_MARGIN
            if cost + delta <= limit:
                idx[k] += 1
                cost += delta
                break
        else:
            return idx
