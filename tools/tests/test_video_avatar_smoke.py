"""Video profile photo (photos.uploadProfilePhoto video=):  DISABLE_HR=1 python3 tools/tests/test_video_avatar_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "video_avatar_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o


class Conn:
    def __init__(self, server, key):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 1)
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): pass


class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = None
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        return TL.from_dict(res) if isinstance(res, dict) else res
    a = db.create_user(phone="+10000000041", first_name="V", last_name="")
    db.bind_session("1", a["id"]); ca = Conn(pilt, 1); pilt.clients.setdefault("1", set()).add(ca)
    mp4 = (ROOT / "tools/tests/_avatar_sample.mp4").read_bytes()
    db.save_file_part(777, 0, mp4)
    r = await call(ca, "photos.uploadProfilePhoto", video={"_": "inputFile", "id": 777, "parts": 1, "name": "v.mp4", "md5_checksum": ""})
    check("video-only upload gets a frame (ffmpeg) and succeeds", getattr(r, "_", "") == "photos.photo")
    pid = r.photo.id
    check("mp4 stored for the photo", db.get_photo_video(pid) == mp4)
    check("photo carries a video size", r.photo.video_sizes and r.photo.video_sizes[0].type == "u" and r.photo.video_sizes[0].size == len(mp4))
    check("user has_video", db.photo_video_size(pid) == len(mp4))
    db.save_file_part(778, 0, b"not a video at all")
    r = await call(ca, "photos.uploadProfilePhoto", video={"_": "inputFile", "id": 778, "parts": 1, "name": "v.mp4", "md5_checksum": ""})
    check("garbage video -> VIDEO_FILE_INVALID", getattr(r, "error_message", "") == "VIDEO_FILE_INVALID")
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
