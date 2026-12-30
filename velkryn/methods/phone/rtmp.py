"""RTMP ingest for live streams (channel RTMP group calls and live stories).

A streamer (OBS, ffmpeg, ...) publishes to ``rtmp://<host>:<VELKRYN_RTMP_PORT>/s/<key>``; the key comes from
``phone.getGroupCallStreamRtmpUrl``.  The server speaks just enough RTMP (simple handshake, chunk stream, AMF0
``connect / releaseStream / FCPublish / createStream / publish``) to receive FLV audio/video, pipes it into ffmpeg and
cuts it into independent 1-second fragmented-MP4 segments, which viewers fetch with ``upload.getFile`` +
``inputGroupCallStream`` (``time_ms`` = segment start, ``scale`` = 0).  Video and audio are separate channels
(video: ``video_channel`` set, audio: no channel).

Segments are re-encoded (H.264 ultrafast/zerolatency, AAC) so that every segment is exactly one second long whatever the
streamer's keyframe interval is.  ``VELKRYN_RTMP_VIDEO_COPY=1`` copies the video instead (cheap, but the streamer must
use a 1 s keyframe interval).  ffmpeg must be installed; without it publishing is refused.

Environment: VELKRYN_RTMP_PORT (1935, 0 = off), VELKRYN_RTMP_HOST (0.0.0.0), VELKRYN_RTMP_MAX_CONNECTIONS (32),
VELKRYN_RTMP_VIDEO_BITRATE (2500k), VELKRYN_RTMP_TMP (temp dir for segments), VELKRYN_FFMPEG (binary).
"""
from __future__ import annotations

import asyncio
import os
import shutil
import struct
import tempfile
import time
from collections import deque

from loguru import logger

HANDSHAKE_TIMEOUT = 10
IDLE_TIMEOUT = 30
MAX_MESSAGE = 8 * 1024 * 1024
MAX_CHUNK_SIZE = 1 << 20
OUT_CHUNK_SIZE = 4096
MAX_CONNECTIONS = int(os.getenv("VELKRYN_RTMP_MAX_CONNECTIONS", "32"))
SEGMENT_KEEP = 30
FAIL_LIMIT = 10          # bad keys per IP per minute
START_WAIT = 1.5         # seconds to wait for the second (audio/video) track before starting ffmpeg


class ProtocolError(Exception):
    pass


# ---------------------------------------------------------------- AMF0

def amf0_encode(v) -> bytes:
    if v is None:
        return b"\x05"
    if isinstance(v, bool):
        return b"\x01" + (b"\x01" if v else b"\x00")
    if isinstance(v, (int, float)):
        return b"\x00" + struct.pack(">d", float(v))
    if isinstance(v, str):
        b = v.encode("utf-8")
        return b"\x02" + struct.pack(">H", len(b)) + b
    if isinstance(v, dict):
        out = b"\x03"
        for k, x in v.items():
            kb = k.encode("utf-8")
            out += struct.pack(">H", len(kb)) + kb + amf0_encode(x)
        return out + b"\x00\x00\x09"
    raise TypeError(type(v))


def _amf0_value(b: bytes, i: int, depth: int = 0):
    if depth > 8 or i >= len(b):
        raise ProtocolError("amf0")
    t = b[i]
    i += 1
    try:
        if t == 0:
            return struct.unpack_from(">d", b, i)[0], i + 8
        if t == 1:
            return b[i] != 0, i + 1
        if t == 2:
            n = struct.unpack_from(">H", b, i)[0]
            i += 2
            if i + n > len(b):
                raise ProtocolError("amf0 string")
            return b[i:i + n].decode("utf-8", "replace"), i + n
        if t in (3, 8):
            if t == 8:
                i += 4
            d = {}
            while True:
                n = struct.unpack_from(">H", b, i)[0]
                i += 2
                if n == 0:
                    if i >= len(b) or b[i] != 9:
                        raise ProtocolError("amf0 object end")
                    return d, i + 1
                if i + n > len(b):
                    raise ProtocolError("amf0 key")
                k = b[i:i + n].decode("utf-8", "replace")
                d[k], i = _amf0_value(b, i + n, depth + 1)
        if t in (5, 6):
            return None, i
        if t == 10:
            n = struct.unpack_from(">I", b, i)[0]
            i += 4
            if n > len(b):
                raise ProtocolError("amf0 array")
            arr = []
            for _ in range(n):
                x, i = _amf0_value(b, i, depth + 1)
                arr.append(x)
            return arr, i
        if t == 11:
            return struct.unpack_from(">d", b, i)[0], i + 10
        if t == 12:
            n = struct.unpack_from(">I", b, i)[0]
            i += 4
            if i + n > len(b):
                raise ProtocolError("amf0 long string")
            return b[i:i + n].decode("utf-8", "replace"), i + n
    except struct.error:
        raise ProtocolError("amf0 truncated")
    raise ProtocolError(f"amf0 type {t}")


def amf0_decode_all(b: bytes) -> list:
    out, i = [], 0
    while i < len(b):
        v, i = _amf0_value(b, i)
        out.append(v)
        if len(out) > 32:
            raise ProtocolError("amf0 too many values")
    return out


# ---------------------------------------------------------------- live stream (ffmpeg segmenter)

def _flv_tag(ttype: int, ts: int, data: bytes) -> bytes:
    ts &= 0xFFFFFFFF
    n = len(data)
    return (bytes([ttype]) + n.to_bytes(3, "big") + (ts & 0xFFFFFF).to_bytes(3, "big") + bytes([ts >> 24])
            + b"\x00\x00\x00" + data + (11 + n).to_bytes(4, "big"))


class StreamError(Exception):
    pass


class LiveStream:
    """One publisher's media: FLV in -> ffmpeg -> ring of 1 s segments per kind ("v" video, "a" audio)."""

    def __init__(self, call_id: int, ffmpeg: str | None = None):
        self.call_id = call_id
        self.ffmpeg = ffmpeg or os.getenv("VELKRYN_FFMPEG") or shutil.which("ffmpeg")
        self.pending: list[bytes] = []          # tags waiting for the start decision
        self.kinds: set[str] = set()
        self.first_tag_at: float | None = None
        self.proc = None
        self.workdir: str | None = None
        self.base_ms: int | None = None
        self.count = {"v": 0, "a": 0}           # segments produced per kind
        self.segs: dict[str, dict[int, bytes]] = {"v": {}, "a": {}}
        self._lines = {"v": 0, "a": 0}
        self._tasks: list[asyncio.Task] = []
        self.closed = False
        self.on_dead = None
        self.stderr_tail: deque[str] = deque(maxlen=20)

    # ---- feeding
    async def feed(self, mtype: int, ts: int, payload: bytes) -> None:
        if self.closed or not payload:
            return
        kind = {8: "a", 9: "v"}.get(mtype)
        tag = _flv_tag(mtype, ts, payload)
        if self.proc is None:
            if kind:
                self.kinds.add(kind)
            if self.first_tag_at is None:
                self.first_tag_at = time.monotonic()
            self.pending.append(tag)
            if sum(len(t) for t in self.pending) > 16 * 1024 * 1024:
                raise StreamError("too much data before the stream starts")
            if self.kinds and (len(self.kinds) == 2 or time.monotonic() - self.first_tag_at >= START_WAIT):
                await self._start()
            return
        try:
            self.proc.stdin.write(tag)
            await asyncio.wait_for(self.proc.stdin.drain(), 5)
        except (asyncio.TimeoutError, ConnectionError, BrokenPipeError, RuntimeError):
            raise StreamError("ffmpeg is not accepting data")

    async def _start(self) -> None:
        if not self.ffmpeg:
            raise StreamError("ffmpeg not found")
        self.workdir = tempfile.mkdtemp(prefix="velkryn_rtmp_", dir=os.getenv("VELKRYN_RTMP_TMP") or None)
        seg_opts = ["-f", "segment", "-segment_time", "1", "-segment_format", "mp4",
                    "-segment_format_options", "movflags=+frag_keyframe+empty_moov+default_base_moof",
                    "-reset_timestamps", "1", "-segment_list_type", "csv", "-segment_list_flags", "+live"]
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-probesize", "1000000",
               "-analyzeduration", "1000000", "-f", "flv", "-i", "pipe:0"]
        if "v" in self.kinds:
            vb = os.getenv("VELKRYN_RTMP_VIDEO_BITRATE", "2500k")
            if os.getenv("VELKRYN_RTMP_VIDEO_COPY") == "1":
                venc = ["-c:v", "copy"]
            else:
                venc = ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
                        "-maxrate", vb, "-bufsize", vb, "-sc_threshold", "0",
                        "-force_key_frames", "expr:gte(t,n_forced*1)"]
            cmd += ["-map", "0:v:0", "-an", *venc, *seg_opts, "-segment_list", "v.csv", "v%d.mp4"]
        if "a" in self.kinds:
            cmd += ["-map", "0:a:0", "-vn", "-c:a", "aac", "-b:a", "96k", *seg_opts, "-segment_list", "a.csv", "a%d.mp4"]
        self.proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=self.workdir, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        flags = (0x04 if "a" in self.kinds else 0) | (0x01 if "v" in self.kinds else 0)
        self.proc.stdin.write(b"FLV\x01" + bytes([flags]) + b"\x00\x00\x00\x09\x00\x00\x00\x00" + b"".join(self.pending))
        self.pending = []
        self._tasks = [asyncio.ensure_future(self._poll()), asyncio.ensure_future(self._stderr()),
                       asyncio.ensure_future(self._wait())]

    async def _stderr(self):
        try:
            while True:
                line = await self.proc.stderr.readline()
                if not line:
                    return
                self.stderr_tail.append(line.decode("utf-8", "replace").strip())
        except Exception:
            pass

    async def _wait(self):
        rc = await self.proc.wait()
        if not self.closed:
            logger.warning("rtmp call {c}: ffmpeg exited ({rc}): {e}", c=self.call_id, rc=rc,
                           e=" | ".join(list(self.stderr_tail)[-3:]))
            if self.on_dead:
                self.on_dead(self)

    async def _poll(self):
        while not self.closed:
            await asyncio.sleep(0.2)
            self._collect()

    def _collect(self) -> None:
        if not self.workdir:
            return
        for kind in ("v", "a"):
            if kind not in self.kinds:
                continue
            try:
                with open(os.path.join(self.workdir, f"{kind}.csv"), "rb") as f:
                    data = f.read()
            except FileNotFoundError:
                continue
            lines = data.split(b"\n")[:-1]                       # only complete lines
            while self._lines[kind] < len(lines):
                row = lines[self._lines[kind]].decode("utf-8", "replace").split(",")[0].strip()
                path = os.path.join(self.workdir, os.path.basename(row))
                try:
                    with open(path, "rb") as f:
                        blob = f.read()
                    os.unlink(path)
                except OSError:
                    break
                self._lines[kind] += 1
                if self.base_ms is None:
                    self.base_ms = (int(time.time() * 1000) // 1000) * 1000 - 1000
                idx = self.count[kind]
                self.segs[kind][idx] = blob
                self.count[kind] = idx + 1
                self.segs[kind].pop(idx - SEGMENT_KEEP, None)

    # ---- reading
    def channels(self) -> list[tuple[int, int]]:
        """[(channel, last_timestamp_ms)] of what can be fetched right now (video channel is 1)."""
        if self.base_ms is None or not self.count["v"]:
            return []
        return [(1, self.base_ms + 1000 * (self.count["v"] - 1))]

    def last_ms(self, kind: str) -> int | None:
        if self.base_ms is None or not self.count[kind]:
            return None
        return self.base_ms + 1000 * (self.count[kind] - 1)

    def get(self, kind: str, time_ms: int):
        """-> (bytes | None, 'ok' | 'future' | 'gone')."""
        if self.base_ms is None or kind not in self.kinds and not self.count[kind]:
            return None, "future"
        if time_ms == 0:
            idx = self.count[kind] - 1
        else:
            if time_ms < self.base_ms:
                return None, "gone"
            idx = (time_ms - self.base_ms) // 1000
        if idx >= self.count[kind]:
            return None, "future"
        blob = self.segs[kind].get(idx)
        return (blob, "ok") if blob is not None else (None, "gone")

    async def stop(self) -> None:
        if self.closed:
            return
        self.closed = True
        for t in self._tasks:
            t.cancel()
        if self.proc is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except Exception:
                try:
                    self.proc.kill()
                    await asyncio.wait_for(self.proc.wait(), 2)
                except Exception:
                    pass
        if self.workdir:
            shutil.rmtree(self.workdir, ignore_errors=True)
        self.segs = {"v": {}, "a": {}}


# ---------------------------------------------------------------- registry

STREAMS: dict[int, LiveStream] = {}          # call_id -> stream currently being ingested
SESSIONS: dict[int, "RtmpSession"] = {}      # call_id -> publisher connection


def get_stream(call_id: int) -> LiveStream | None:
    return STREAMS.get(call_id)


async def drop_call(call_id: int) -> None:
    """Disconnect the publisher of a call (call ended / key revoked)."""
    s = SESSIONS.get(call_id)
    if s is not None:
        s.kick()
    st = STREAMS.pop(call_id, None)
    if st is not None:
        await st.stop()


def drop_key(key: str) -> None:
    for s in list(SESSIONS.values()):
        if s.key == key:
            s.kick()


# ---------------------------------------------------------------- RTMP connection

class _CS:
    __slots__ = ("ts", "delta", "length", "type", "msid", "buf", "ext")

    def __init__(self):
        self.ts = self.delta = self.length = self.type = self.msid = 0
        self.buf = bytearray()
        self.ext = False


class RtmpSession:
    def __init__(self, server: "IngestServer", reader, writer):
        self.server, self.reader, self.writer = server, reader, writer
        self.peer = (writer.get_extra_info("peername") or ("?",))[0]
        self.in_chunk = 128
        self.out_chunk = 128
        self.cs: dict[int, _CS] = {}
        self.next_stream = 1
        self.msid = 0
        self.call: dict | None = None
        self.key: str | None = None
        self.stream: LiveStream | None = None
        self.app_ok = False
        self._kicked = False

    def kick(self):
        self._kicked = True
        try:
            self.writer.close()
        except Exception:
            pass

    # ---- output
    def send(self, csid: int, mtype: int, msid: int, payload: bytes, ts: int = 0):
        hdr = bytes([csid & 0x3F]) + min(ts, 0xFFFFFF).to_bytes(3, "big") + len(payload).to_bytes(3, "big") \
            + bytes([mtype]) + msid.to_bytes(4, "little")
        out = bytearray(hdr)
        for i in range(0, len(payload), self.out_chunk):
            if i:
                out.append(0xC0 | (csid & 0x3F))
            out += payload[i:i + self.out_chunk]
        self.writer.write(bytes(out))

    def control(self, mtype: int, payload: bytes):
        self.send(2, mtype, 0, payload)

    def result(self, txn: float, *vals):
        self.send(3, 20, 0, b"".join(amf0_encode(x) for x in ("_result", txn, *vals)))

    def status(self, level: str, code: str, desc: str, msid: int | None = None):
        info = {"level": level, "code": code, "description": desc}
        self.send(5, 20, self.msid if msid is None else msid,
                  b"".join(amf0_encode(x) for x in ("onStatus", 0.0, None, info)))

    # ---- input
    async def read(self, n: int, timeout: float = IDLE_TIMEOUT) -> bytes:
        try:
            return await asyncio.wait_for(self.reader.readexactly(n), timeout)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
            raise ProtocolError("closed")

    async def handshake(self):
        c0c1 = await self.read(1537, HANDSHAKE_TIMEOUT)
        if c0c1[0] != 3:
            raise ProtocolError("rtmp version")
        s1 = struct.pack(">II", int(time.time()) & 0xFFFFFFFF, 0) + os.urandom(1528)
        self.writer.write(b"\x03" + s1 + c0c1[1:])           # S0 S1 S2 (echo of C1)
        await self.writer.drain()
        await self.read(1536, HANDSHAKE_TIMEOUT)             # C2

    async def next_message(self):
        while True:
            b0 = (await self.read(1))[0]
            fmt, csid = b0 >> 6, b0 & 0x3F
            if csid == 0:
                csid = 64 + (await self.read(1))[0]
            elif csid == 1:
                x = await self.read(2)
                csid = 64 + x[0] + x[1] * 256
            st = self.cs.get(csid)
            if st is None:
                if fmt != 0 or len(self.cs) >= 256:
                    raise ProtocolError("chunk stream")
                st = self.cs[csid] = _CS()
            if fmt == 0:
                h = await self.read(11)
                ts = int.from_bytes(h[0:3], "big")
                st.length, st.type = int.from_bytes(h[3:6], "big"), h[6]
                st.msid = int.from_bytes(h[7:11], "little")
                st.ext = ts == 0xFFFFFF
                if st.ext:
                    ts = int.from_bytes(await self.read(4), "big")
                st.ts, st.delta = ts, 0
            elif fmt in (1, 2):
                h = await self.read(7 if fmt == 1 else 3)
                d = int.from_bytes(h[0:3], "big")
                if fmt == 1:
                    st.length, st.type = int.from_bytes(h[3:6], "big"), h[6]
                st.ext = d == 0xFFFFFF
                if st.ext:
                    d = int.from_bytes(await self.read(4), "big")
                st.delta = d
                if not st.buf:
                    st.ts = (st.ts + d) & 0xFFFFFFFF
            else:
                if st.ext:
                    await self.read(4)
                if not st.buf:
                    st.ts = (st.ts + st.delta) & 0xFFFFFFFF
            if st.length > MAX_MESSAGE:
                raise ProtocolError("message too large")
            take = min(self.in_chunk, st.length - len(st.buf))
            if take:
                st.buf += await self.read(take)
            if len(st.buf) >= st.length:
                payload, st.buf = bytes(st.buf), bytearray()
                return st.type, st.ts, st.msid, payload, csid
            # partial: continue reading chunks

    async def run(self):
        try:
            await self.handshake()
            while not self._kicked:
                mtype, ts, msid, payload, csid = await self.next_message()
                await self.dispatch(mtype, ts, msid, payload)
                if self.writer.transport.get_write_buffer_size() > 1 << 20:
                    await self.writer.drain()
        except ProtocolError as e:
            logger.debug("rtmp {p}: {e}", p=self.peer, e=e)
        except StreamError as e:
            logger.warning("rtmp {p}: stream error: {e}", p=self.peer, e=e)
        except Exception:
            logger.exception("rtmp {p}", p=self.peer)
        finally:
            await self.end_publish()
            try:
                self.writer.close()
            except Exception:
                pass

    async def dispatch(self, mtype: int, ts: int, msid: int, payload: bytes):
        if mtype in (8, 9):
            if self.stream is not None:
                await self.stream.feed(mtype, ts, payload)
        elif mtype == 1:
            if len(payload) < 4:
                raise ProtocolError("set chunk size")
            size = struct.unpack(">I", payload[:4])[0] & 0x7FFFFFFF
            if not 1 <= size <= MAX_CHUNK_SIZE:
                raise ProtocolError("bad chunk size")
            self.in_chunk = size
        elif mtype == 2 and len(payload) >= 4:
            st = self.cs.get(struct.unpack(">I", payload[:4])[0])
            if st is not None:
                st.buf = bytearray()
        elif mtype == 4 and len(payload) >= 6 and struct.unpack(">H", payload[:2])[0] == 6:
            self.control(4, struct.pack(">HI", 7, struct.unpack(">I", payload[2:6])[0]))      # ping -> pong
        elif mtype == 18:
            if self.stream is not None:
                pre = b"\x02\x00\x0d@setDataFrame"
                await self.stream.feed(18, ts, payload[len(pre):] if payload.startswith(pre) else payload)
        elif mtype in (20, 17):
            body = payload[1:] if mtype == 17 else payload
            await self.command(amf0_decode_all(body), msid)

    async def command(self, a: list, msid: int):
        if not a or not isinstance(a[0], str):
            return
        name = a[0]
        txn = a[1] if len(a) > 1 and isinstance(a[1], float) else 0.0
        if name == "connect":
            obj = a[2] if len(a) > 2 and isinstance(a[2], dict) else {}
            app = str(obj.get("app", "")).split("?")[0].strip("/")
            if app != "s":
                self.result(txn, {"level": "error", "code": "NetConnection.Connect.Rejected",
                                  "description": "unknown application"})
                await self.writer.drain()
                raise ProtocolError("bad app")
            self.app_ok = True
            self.control(5, struct.pack(">I", 2500000))
            self.control(6, struct.pack(">IB", 2500000, 2))
            self.control(4, struct.pack(">HI", 0, 0))
            self.control(1, struct.pack(">I", OUT_CHUNK_SIZE))
            self.out_chunk = OUT_CHUNK_SIZE
            self.result(txn, {"fmsVer": "FMS/3,0,1,123", "capabilities": 31.0},
                        {"level": "status", "code": "NetConnection.Connect.Success",
                         "description": "Connection succeeded.", "objectEncoding": 0.0})
        elif not self.app_ok:
            raise ProtocolError("command before connect")
        elif name in ("releaseStream", "FCPublish", "getStreamLength"):
            self.result(txn, None, None)
        elif name == "createStream":
            sid = self.next_stream
            self.next_stream += 1
            self.result(txn, None, float(sid))
        elif name == "publish":
            await self.publish(a, msid)
        elif name in ("deleteStream", "closeStream", "FCUnpublish"):
            await self.end_publish()
            if name == "FCUnpublish":
                self.status("status", "NetStream.Unpublish.Success", "Stream stopped.")
        elif name == "play":
            self.status("error", "NetStream.Play.Failed", "this server only ingests streams", msid)
            await self.writer.drain()
            raise ProtocolError("play")

    async def publish(self, a: list, msid: int):
        name = a[3] if len(a) > 3 and isinstance(a[3], str) else ""
        key = name.split("?")[0].strip("/")
        if self.stream is not None:
            self.status("error", "NetStream.Publish.BadConnection", "already publishing", msid)
            return
        call = self.server.authorize(key) if key and len(key) <= 256 else None
        if call is None:
            self.server.note_failure(self.peer)
            self.status("error", "NetStream.Publish.BadName", "invalid stream key", msid)
            await self.writer.drain()
            raise ProtocolError("bad key")
        if not (self.server.ffmpeg or shutil.which("ffmpeg")):
            logger.error("rtmp: ffmpeg is not installed, cannot ingest streams")
            self.status("error", "NetStream.Publish.Failed", "server cannot process streams", msid)
            await self.writer.drain()
            raise ProtocolError("no ffmpeg")
        old = SESSIONS.get(call["id"])
        if old is not None and old is not self:                    # the key holder reconnects: the old connection loses
            await drop_call(call["id"])
        self.call, self.key, self.msid = call, key, msid
        st = LiveStream(call["id"], self.server.ffmpeg)
        st.on_dead = lambda s: self.kick()
        self.stream = STREAMS[call["id"]] = st
        SESSIONS[call["id"]] = self
        self.control(4, struct.pack(">HI", 0, msid))
        self.status("status", "NetStream.Publish.Start", f"{name} is now published.", msid)
        logger.info("rtmp: call {c} is being published from {p}", c=call["id"], p=self.peer)
        if self.server.on_publish:
            self.server.on_publish(call["id"], True)

    async def end_publish(self):
        st, self.stream = self.stream, None
        if st is None:
            return
        cid = self.call["id"]
        if STREAMS.get(cid) is st:
            STREAMS.pop(cid, None)
        if SESSIONS.get(cid) is self:
            SESSIONS.pop(cid, None)
            if self.server.on_publish:
                self.server.on_publish(cid, False)
        await st.stop()
        logger.info("rtmp: call {c} publishing ended", c=cid)


class IngestServer:
    def __init__(self, host: str, port: int, authorize, on_publish=None, ffmpeg: str | None = None):
        self.host, self.port, self.authorize, self.on_publish, self.ffmpeg = host, port, authorize, on_publish, ffmpeg
        self.server = None
        self.conns = 0
        self.fails: dict[str, list[float]] = {}

    def note_failure(self, ip: str):
        now = time.time()
        lst = [t for t in self.fails.get(ip, []) if now - t < 60]
        lst.append(now)
        self.fails[ip] = lst
        if len(self.fails) > 2048:
            self.fails = {k: v for k, v in self.fails.items() if v and now - v[-1] < 60}

    def blocked(self, ip: str) -> bool:
        now = time.time()
        return len([t for t in self.fails.get(ip, []) if now - t < 60]) >= FAIL_LIMIT

    async def _handle(self, reader, writer):
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        if self.conns >= MAX_CONNECTIONS or self.blocked(ip):
            writer.close()
            return
        self.conns += 1
        try:
            await RtmpSession(self, reader, writer).run()
        finally:
            self.conns -= 1

    async def start(self):
        self.server = await asyncio.start_server(self._handle, self.host, self.port)
        sock = self.server.sockets[0].getsockname()
        self.port = sock[1]
        logger.info("RTMP ingest listening on {h}:{p}", h=sock[0], p=sock[1])

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        for cid in list(STREAMS):
            await drop_call(cid)
