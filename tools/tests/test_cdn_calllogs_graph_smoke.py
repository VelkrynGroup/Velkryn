"""CDN (off by default / on via env), stats.loadAsyncGraph, phone.saveCallDebug / saveCallLog:
DISABLE_HR=1 python3 tools/tests/test_cdn_calllogs_graph_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, hashlib, json, os, sys, tempfile, time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ.pop("VELKRYN_CDN", None)
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "cdn_calllogs_graph_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.upload.cdn as cdn
import velkryn.methods.stats.stats_boosts as sb
import tgcrypto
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


def decrypt(chunk, key, iv, offset):
    ctr = bytearray(bytes(iv)[:12] + (offset // 16).to_bytes(4, "big"))
    return tgcrypto.ctr256_decrypt(chunk, bytes(key), ctr, bytearray(1))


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
    vec = lambda r: r.data if getattr(r, "_", "") == "vector" else r
    def err_of(r): return r.error_message if getattr(r, "_", "") == "rpc_error" else None

    a = db.create_user(phone="+10000000041", first_name="Ann", last_name="")
    b = db.create_user(phone="+10000000042", first_name="Bob", last_name="")
    c3 = db.create_user(phone="+10000000043", first_name="Cid", last_name="")
    for i, u in enumerate((a, b, c3), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc = Conn(pilt, 1), Conn(pilt, 2), Conn(pilt, 3)
    anon = Conn(pilt, 99)                                   # CDN DC connection: no user bound

    # ------------------------------------------------ CDN off by default
    cfg = await call(ca, "help.getCdnConfig")
    check("CDN off: getCdnConfig has no keys", cfg._ == "cdnConfig" and cfg.public_keys == [])
    check("CDN off: no cdn dcOption", cdn.dc_option_tl("1.2.3.4", 10443) is None)
    check("CDN off: getCdnFile -> FILE_TOKEN_INVALID", err_of(await call(anon, "upload.getCdnFile", file_token=b"x" * 32, offset=0, limit=4096)) == "FILE_TOKEN_INVALID")
    data = os.urandom(300 * 1024 + 123)
    doc = db.add_media_file("document", a["id"], "application/octet-stream", data, file_name="x.bin")
    loc = {"_": "inputDocumentFileLocation", "id": doc["id"], "access_hash": doc["access_hash"], "file_reference": b"", "thumb_size": ""}
    r = await call(ca, "upload.getFile", location=loc, offset=0, limit=4096, cdn_supported=True)
    check("CDN off: getFile serves bytes even for cdn_supported", r._ == "upload.file")

    # ------------------------------------------------ CDN on
    os.environ["VELKRYN_CDN"] = "1"
    os.environ["VELKRYN_CDN_DC_ID"] = "202"
    cfg = await call(ca, "help.getCdnConfig")
    check("CDN on: getCdnConfig has the key for the CDN dc", len(cfg.public_keys) == 1 and cfg.public_keys[0].dc_id == 202
          and "PUBLIC KEY" in cfg.public_keys[0].public_key)
    opt = cdn.dc_option_tl("1.2.3.4", 10443)
    check("CDN on: cdn dcOption", opt and opt["cdn"] is True and opt["id"] == 202 and opt["port"] == 10443)
    r = await call(ca, "upload.getFile", location=loc, offset=0, limit=4096)
    check("CDN on: no redirect unless cdn_supported", r._ == "upload.file")
    r = await call(ca, "upload.getFile", location=loc, offset=0, limit=4096, cdn_supported=True)
    check("CDN on: fileCdnRedirect", r._ == "upload.fileCdnRedirect" and r.dc_id == 202 and len(r.file_token) == 32
          and len(r.encryption_key) == 32 and len(r.encryption_iv) == 16)
    want = [hashlib.sha256(data[o:o + 131072]).digest() for o in range(0, len(data), 131072)]
    check("redirect carries SHA-256 hashes of the plain data", [bytes(h.hash) for h in r.file_hashes] == want
          and [h.offset for h in r.file_hashes] == list(range(0, len(data), 131072)))
    tok, key, iv = r.file_token, r.encryption_key, r.encryption_iv
    # unauthenticated CDN connection reads the file chunk by chunk and decrypts it
    got = b""
    for off in range(0, len(data), 65536):
        c = await call(anon, "upload.getCdnFile", file_token=tok, offset=off, limit=65536)
        check(f"getCdnFile @{off}", c._ == "upload.cdnFile") if off == 0 else None
        got += decrypt(c.bytes, key, iv, off)
    check("decrypted CDN stream equals the file", got == data)
    check("unaligned offset rejected", err_of(await call(anon, "upload.getCdnFile", file_token=tok, offset=100, limit=4096)) == "OFFSET_INVALID")
    check("unknown token", err_of(await call(anon, "upload.getCdnFile", file_token=b"z" * 32, offset=0, limit=4096)) == "FILE_TOKEN_INVALID")
    hs = await call(anon, "upload.getCdnFileHashes", file_token=tok, offset=131072)
    check("getCdnFileHashes from offset", [bytes(h.hash) for h in vec(hs)] == want[1:])

    # evict the cached bytes -> reupload dance
    db.get_conn().execute("DELETE FROM cdn_blobs"); db.get_conn().commit()
    c = await call(anon, "upload.getCdnFile", file_token=tok, offset=0, limit=4096)
    check("evicted -> cdnFileReuploadNeeded", c._ == "upload.cdnFileReuploadNeeded" and len(c.request_token) == 16)
    check("reupload needs auth", err_of(await call(anon, "upload.reuploadCdnFile", file_token=tok, request_token=c.request_token)) == "AUTH_KEY_UNREGISTERED")
    check("reupload bad request_token", err_of(await call(ca, "upload.reuploadCdnFile", file_token=tok, request_token=b"q" * 16)) == "REQUEST_TOKEN_INVALID")
    hs = await call(ca, "upload.reuploadCdnFile", file_token=tok, request_token=c.request_token)
    check("reupload returns hashes", [bytes(h.hash) for h in vec(hs)] == want)
    c = await call(anon, "upload.getCdnFile", file_token=tok, offset=0, limit=4096)
    check("served again after reupload", c._ == "upload.cdnFile" and decrypt(c.bytes, key, iv, 0) == data[:4096])
    # expired token
    db.get_conn().execute("UPDATE cdn_tokens SET expires = 1"); db.get_conn().commit()
    check("expired token", err_of(await call(anon, "upload.getCdnFile", file_token=tok, offset=0, limit=4096)) == "FILE_TOKEN_INVALID")
    os.environ.pop("VELKRYN_CDN"); os.environ.pop("VELKRYN_CDN_DC_ID")

    # ------------------------------------------------ stats.loadAsyncGraph
    check("bad token", (await call(ca, "stats.loadAsyncGraph", token="nope"))._ == "statsGraphError")
    zoom = {"1000": sb.graph_json({"y0": [1, 2]}, [10, 20])}
    g = sb.async_graph_put(a["id"], {"y0": [5, 6, 7]}, [1, 2, 3], zoom=zoom)
    check("async_graph_put -> statsGraphAsync", g["_"] == "statsGraphAsync" and g["token"])
    r = await call(ca, "stats.loadAsyncGraph", token=g["token"])
    check("loadAsyncGraph returns the graph", r._ == "statsGraph" and json.loads(r.json.data)["columns"][0][0] == "x")
    check("graph carries a zoom_token", bool(getattr(r, "zoom_token", None)))
    r = await call(ca, "stats.loadAsyncGraph", token=r.zoom_token, x=1000)
    check("zoomed graph by x", r._ == "statsGraph" and json.loads(r.json.data)["columns"][1][1:] == [1, 2])
    r = await call(ca, "stats.loadAsyncGraph", token=g["token"], x=555)
    check("zoom without data -> statsGraphError", r._ == "statsGraphError")
    check("foreign token is invalid", (await call(cb, "stats.loadAsyncGraph", token=g["token"]))._ == "statsGraphError")
    db.get_conn().execute("UPDATE stats_async_graphs SET expires = 1"); db.get_conn().commit()
    check("expired graph token", (await call(ca, "stats.loadAsyncGraph", token=g["token"]))._ == "statsGraphError")

    # ------------------------------------------------ phone.saveCallDebug / saveCallLog
    now = int(time.time())
    db.get_conn().execute(
        "INSERT INTO phone_calls (id, access_hash, admin_id, participant_id, random_id, g_a_hash, protocol_a, peer_tag, state, date) "
        "VALUES (7, 555, ?, ?, 1, x'00', '{}', x'00', 'active', ?)", (a["id"], b["id"], now))
    db.get_conn().commit()
    pc = {"_": "inputPhoneCall", "id": 7, "access_hash": 555}
    check("saveCallDebug ok", (await call(ca, "phone.saveCallDebug", peer=pc, debug={"_": "dataJSON", "data": '{"rtt": 40}'}))._ == "boolTrue")
    check("saveCallDebug not JSON", err_of(await call(ca, "phone.saveCallDebug", peer=pc, debug={"_": "dataJSON", "data": "{nope"})) == "DATA_JSON_INVALID")
    check("saveCallDebug too long", err_of(await call(ca, "phone.saveCallDebug", peer=pc, debug={"_": "dataJSON", "data": '"' + "a" * (300 * 1024) + '"'})) == "DATA_TOO_LONG")
    check("saveCallDebug foreign user", err_of(await call(cc, "phone.saveCallDebug", peer=pc, debug={"_": "dataJSON", "data": "{}"})) == "CALL_PEER_INVALID")
    check("saveCallDebug wrong hash", err_of(await call(ca, "phone.saveCallDebug", peer={"_": "inputPhoneCall", "id": 7, "access_hash": 1}, debug={"_": "dataJSON", "data": "{}"})) == "CALL_PEER_INVALID")
    check("debug row stored", db.get_conn().execute("SELECT COUNT(*) FROM call_debug WHERE call_id=7 AND user_id=?", (a["id"],)).fetchone()[0] == 1)
    log = os.urandom(5000)
    for i in range(2):
        db.get_conn().execute("INSERT INTO file_parts (file_id, part, data) VALUES (4242, ?, ?)", (i, log[i * 2500:(i + 1) * 2500]))
    db.get_conn().commit()
    f = {"_": "inputFile", "id": 4242, "parts": 2, "name": "call.log", "md5_checksum": ""}
    check("saveCallLog ok", (await call(cb, "phone.saveCallLog", peer=pc, file=f))._ == "boolTrue")
    row = db.get_conn().execute("SELECT * FROM call_logs WHERE call_id=7").fetchone()
    check("log stored whole", row and bytes(row["data"]) == log and row["name"] == "call.log" and row["user_id"] == b["id"])
    check("upload parts cleaned up", db.get_conn().execute("SELECT COUNT(*) FROM file_parts WHERE file_id=4242").fetchone()[0] == 0)
    check("saveCallLog again: parts gone", err_of(await call(cb, "phone.saveCallLog", peer=pc, file=f)) == "FILE_PARTS_INVALID")
    db.get_conn().execute("INSERT INTO file_parts (file_id, part, data) VALUES (4243, 0, ?)", (b"x",)); db.get_conn().commit()
    check("saveCallLog parts mismatch", err_of(await call(ca, "phone.saveCallLog", peer=pc, file={"_": "inputFile", "id": 4243, "parts": 2, "name": "l", "md5_checksum": ""})) == "FILE_PARTS_INVALID")
    check("saveCallLog foreign user", err_of(await call(cc, "phone.saveCallLog", peer=pc, file=f)) == "CALL_PEER_INVALID")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)

asyncio.run(run())
