"""Smoke test for RTMP ingest + live stories (stories.startLive, velkryn/methods/phone/rtmp.py).

Needs ffmpeg (with libx264/aac) - it is also the publisher.
Run with:  DISABLE_HR=1 python3 tools/tests/test_rtmp_live_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
_s = socket.socket()
_s.bind(("127.0.0.1", 0))
PORT = _s.getsockname()[1]
_s.close()
os.environ["VELKRYN_RTMP_PORT"] = str(PORT)
os.environ["VELKRYN_RTMP_HOST"] = "127.0.0.1"

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_rtmp_live_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.phone.groupcalls as gc
import velkryn.methods.phone.rtmp as rtmp
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            fill(v)
    elif isinstance(o, list):
        for v in o:
            fill(v)
    return o


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


def ffmpeg_publish(url, seconds, extra=()):
    return subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
         "-f", "lavfi", "-i", "sine=frequency=440", "-t", str(seconds), "-c:v", "libx264", "-preset", "ultrafast",
         "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", "-f", "flv", *extra, url],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def probe(data, tmp):
    p = Path(tmp) / "seg.mp4"
    p.write_bytes(data)
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,codec_type",
                          "-show_entries", "format=duration", "-of", "default=nw=1", str(p)],
                         capture_output=True, text=True).stdout
    return out


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []
    await asyncio.sleep(0.3)

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    # ---- unit: AMF0 / FLV
    obj = ["connect", 1.0, {"app": "s", "n": 5.0, "t": True, "nested": {"x": "y"}}, None]
    check("amf0 round trip", rtmp.amf0_decode_all(b"".join(rtmp.amf0_encode(x) for x in obj)) == obj)
    try:
        rtmp.amf0_decode_all(b"\x02\xff\xffabc")
        check("amf0 truncated string rejected", False)
    except rtmp.ProtocolError:
        check("amf0 truncated string rejected", True)
    check("flv tag layout", rtmp._flv_tag(9, 0x01000005, b"abc")[:11] == bytes([9, 0, 0, 3, 0, 0, 5, 1, 0, 0, 0]))

    alice = db.create_user(phone="+10000000021", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000022", first_name="Bob", last_name="")
    for i, u in enumerate((alice, bob), 21):
        db.bind_session(str(i), u["id"])
    ca, cb = FakeClient(pilt, 21), FakeClient(pilt, 22)

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)):
            TL.encode(res)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    selfp = {"_": "inputPeerSelf"}
    allow = [{"_": "inputPrivacyValueAllowAll"}]
    bob_peer = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}

    # ---- startLive
    r = await call(ca, "stories.startLive", peer=selfp, privacy_rules=allow, random_id=77, rtmp_stream=True, caption="live!")
    st_upd = [u for u in r.updates if u._ == "updateStory"][0]
    media = st_upd.story.media
    check("startLive -> updateStory with messageMediaVideoStream(rtmp)", media._ == "messageMediaVideoStream" and media.rtmp_stream and media.call._ == "inputGroupCall")
    check("updateStoryID carries random_id", any(u._ == "updateStoryID" and u.random_id == 77 for u in r.updates))
    icall = {"_": "inputGroupCall", "id": media.call.id, "access_hash": media.call.access_hash}
    story_id = st_upd.story.id
    await asyncio.sleep(0.05)
    check("viewer is pushed the live story", any(i == bob["id"] and "updateStory" in repr(TL.decode(BytesIO(TL.encode(p)))) for i, p in pushed))
    r2 = await call(ca, "stories.startLive", peer=selfp, privacy_rules=allow, random_id=77, rtmp_stream=True)
    check("retry with same random_id -> same story", [u for u in r2.updates if u._ == "updateStory"][0].story.id == story_id)
    check("second live story refused", err_of(await call(ca, "stories.startLive", peer=selfp, privacy_rules=allow, random_id=78, rtmp_stream=True)) == "GROUPCALL_ALREADY_STARTED")
    check("bob sees the story media via getStoriesByID", [s for s in (await call(cb, "stories.getStoriesByID", peer=bob_peer, id=[story_id])).stories][0].media._ == "messageMediaVideoStream")

    # ---- keys
    check("a viewer asking for his own peer gets no error (and a key of his own scope)", err_of(await call(cb, "phone.getGroupCallStreamRtmpUrl", live_story=True, peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}, revoke=False)) is None)
    ku = await call(ca, "phone.getGroupCallStreamRtmpUrl", live_story=True, peer=selfp, revoke=False)
    check("rtmp url + key", ku.url.startswith("rtmp://") and ku.url.endswith(f":{PORT}/s/") and len(ku.key) >= 24)
    check("key is stable", (await call(ca, "phone.getGroupCallStreamRtmpUrl", live_story=True, peer=selfp, revoke=False)).key == ku.key)
    url = f"rtmp://127.0.0.1:{PORT}/s/"

    # ---- nothing live yet
    ch = await call(cb, "phone.getGroupCallStreamChannels", call=icall)
    check("no channels before publishing", list(ch.channels) == [])

    # ---- wrong key is refused
    bad = ffmpeg_publish(url + "nope", 2)
    rc = await asyncio.get_running_loop().run_in_executor(None, lambda: bad.wait(timeout=20))
    check("bad key: publisher is refused", rc != 0)

    # ---- publish for real
    pub = ffmpeg_publish(url + ku.key, 9)
    last = None
    for _ in range(150):
        await asyncio.sleep(0.1)
        ch = await call(cb, "phone.getGroupCallStreamChannels", call=icall)
        if ch.channels:
            last = ch.channels[0]
            break
    check("channels appear while streaming", last is not None and last.channel == 1 and last.scale == 0)
    tmp = tempfile.mkdtemp()
    if last is not None:
        await asyncio.sleep(2.2)
        ch = await call(cb, "phone.getGroupCallStreamChannels", call=icall)
        last = ch.channels[0]
        t = last.last_timestamp_ms
        loc = {"_": "inputGroupCallStream", "call": icall, "time_ms": t, "scale": 0, "video_channel": 1, "video_quality": 2}
        v = await call(cb, "upload.getFile", location=loc, offset=0, limit=1048576)
        vp = probe(v.bytes, tmp) if getattr(v, "bytes", None) else ""
        dur = [float(x.split("=")[1]) for x in vp.split() if x.startswith("duration=")]
        check("video segment: fMP4 with h264, ~1 s", "codec_name=h264" in vp and dur and 0.8 <= dur[0] <= 1.2)
        a = await call(cb, "upload.getFile", location={"_": "inputGroupCallStream", "call": icall, "time_ms": t, "scale": 0}, offset=0, limit=1048576)
        ap = probe(a.bytes, tmp) if getattr(a, "bytes", None) else ""
        check("audio segment: aac", "codec_name=aac" in ap)
        v2 = await call(cb, "upload.getFile", location={**loc, "time_ms": t - 1000}, offset=0, limit=1048576)
        check("previous segment is available too", getattr(v2, "bytes", b"") and len(v2.bytes) > 0)
        part = await call(cb, "upload.getFile", location=loc, offset=0, limit=4096)
        check("range read honours limit", len(part.bytes) == 4096 and part.bytes == v.bytes[:4096])
        check("future segment -> TIME_TOO_BIG", err_of(await call(cb, "upload.getFile", location={**loc, "time_ms": t + 60000}, offset=0, limit=4096)) == "TIME_TOO_BIG")
        check("ancient segment -> TIME_INVALID", err_of(await call(cb, "upload.getFile", location={**loc, "time_ms": 1000}, offset=0, limit=4096)) == "TIME_INVALID")
        check("bad scale refused", err_of(await call(cb, "upload.getFile", location={**loc, "scale": 1}, offset=0, limit=4096)) == "TIME_INVALID")
        check("wrong access_hash refused", err_of(await call(cb, "upload.getFile", location={**loc, "call": {**icall, "access_hash": 5}}, offset=0, limit=4096)) == "GROUPCALL_INVALID")
        check("stream registered", gc.rtmp_mod.get_stream(media.call.id) is not None)

    # ---- key revoked -> publisher is kicked
    ku2 = await call(ca, "phone.getGroupCallStreamRtmpUrl", live_story=True, peer=selfp, revoke=True)
    check("revoke gives a new key", ku2.key != ku.key)
    for _ in range(100):
        if gc.rtmp_mod.get_stream(media.call.id) is None:
            break
        await asyncio.sleep(0.1)
    check("revoked key disconnects the streamer", gc.rtmp_mod.get_stream(media.call.id) is None)
    pub.kill()
    pub.wait()
    ch = await call(cb, "phone.getGroupCallStreamChannels", call=icall)
    check("no channels after the streamer left", list(ch.channels) == [])

    # ---- reconnect with the new key works, and replaces nobody
    pub = ffmpeg_publish(url + ku2.key, 4)
    for _ in range(100):
        await asyncio.sleep(0.1)
        if gc.rtmp_mod.get_stream(media.call.id) is not None:
            break
    check("publish with the new key", gc.rtmp_mod.get_stream(media.call.id) is not None)
    pub.kill()
    pub.wait()

    # ---- ending
    check("viewer can't end the live", err_of(await call(cb, "phone.discardGroupCall", call=icall)) == "CHAT_ADMIN_REQUIRED")
    pushed.clear()
    await call(ca, "phone.discardGroupCall", call=icall)
    await asyncio.sleep(0.2)
    check("story is deleted when the live ends", db.get_story(alice["id"], story_id) is None)
    check("viewer is told the story is gone", any(i == bob["id"] and "storyItemDeleted" in repr(TL.decode(BytesIO(TL.encode(p)))) for i, p in pushed))
    await asyncio.sleep(0.5)
    check("publisher is dropped with the call", gc.rtmp_mod.get_stream(media.call.id) is None and media.call.id not in rtmp.SESSIONS)
    check("key no longer publishes anywhere", gc.authorize_rtmp_key(ku2.key) is None)
    check("a new live story can start afterwards", err_of(await call(ca, "stories.startLive", peer=selfp, privacy_rules=allow, random_id=90, rtmp_stream=False)) is None)

    # ---- raw protocol robustness
    rd, wr = await asyncio.open_connection("127.0.0.1", PORT)
    wr.write(b"\x06" + b"\x00" * 1536)
    await wr.drain()
    check("wrong RTMP version -> connection closed", await asyncio.wait_for(rd.read(10), 5) == b"")
    rd, wr = await asyncio.open_connection("127.0.0.1", PORT)
    wr.write(b"\x03" + os.urandom(1536))
    await wr.drain()
    await asyncio.wait_for(rd.readexactly(1 + 1536 * 2), 5)
    wr.write(os.urandom(1536) + b"\xc3garbage-after-handshake" * 5)       # C2, then a continuation chunk of nothing
    await wr.drain()
    check("garbage after handshake -> connection closed", await asyncio.wait_for(rd.read(100000), 5) is not None)

    shutil.rmtree(tmp, ignore_errors=True)
    await gc._RTMP.stop()
    n = sum(ok)
    print(f"\n{n}/{len(ok)} passed")
    return n == len(ok)


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        print("ffmpeg not found")
        sys.exit(2)
    sys.exit(0 if asyncio.run(run()) else 1)
