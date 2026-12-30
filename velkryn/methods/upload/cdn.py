"""CDN support (upload.getCdnFile / reuploadCdnFile / getCdnFileHashes, upload.fileCdnRedirect, help.getCdnConfig,
the ``cdn`` dcOption in help.getConfig).

The whole protocol is implemented, but it is OFF by default: with no configuration help.getCdnConfig has no keys,
help.getConfig has no CDN dcOption and upload.getFile never answers fileCdnRedirect, so clients simply see a server
without a CDN.  To turn it on, set env vars (or put the same keys, lower-case, in ``data/cdn.json``):

  VELKRYN_CDN=1               enable
  VELKRYN_CDN_DC_ID=201       id of the CDN DC (default 201)
  VELKRYN_CDN_HOST=...        address of the CDN DC given to clients (default VELKRYN_PUBLIC_IP)
  VELKRYN_CDN_PORT=...        its port (default: the server's own port - this process answers CDN connections too)
  VELKRYN_CDN_PUBKEY=path     PEM public key clients use for the CDN DC handshake
                               (default data/secrets/pubkey.asc, i.e. this server's own key)
  VELKRYN_CDN_MIN_SIZE=0      only files at least this big (bytes) are redirected
  VELKRYN_CDN_CACHE_MB=512    size of the CDN cache; the oldest files are evicted (clients then use reupload)
  VELKRYN_CDN_TTL=86400       lifetime of a file_token, seconds

A file is redirected only when the client says ``cdn_supported`` and it is a public kind of file (documents, photos,
avatars, sticker thumbs) - never secret-chat, Passport or live-stream data.

Data goes to the client AES-256-CTR encrypted with a per-token key / iv; the counter is the iv with its last 4 bytes
replaced by (offset / 16) big-endian; hashes (128 KiB SHA-256 blocks) are of the plain data, as the real thing does.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from io import BytesIO
from pathlib import Path

import tgcrypto

import velkryn.db as db
from velkryn.tl import TL

KIB = 1024
HASH_BLOCK = 128 * KIB
CDN_LOCATIONS = ("inputDocumentFileLocation", "inputPhotoFileLocation", "inputPeerPhotoFileLocation",
                 "inputStickerSetThumb")
_ROOT = Path(__file__).resolve().parents[3]      # project root (contains data/)


def _cfg_file() -> dict:
    p = _ROOT / "data" / "cdn.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError):
        return {}


def _opt(name: str, default=None):
    v = os.environ.get("VELKRYN_CDN_" + name.upper()) if name else os.environ.get("VELKRYN_CDN")
    if v not in (None, ""):
        return v
    f = _cfg_file()
    v = f.get(name.lower() if name else "enabled")
    return default if v is None else v


def enabled() -> bool:
    return str(_opt("", False)).strip().lower() in ("1", "true", "yes", "on")


def dc_id() -> int:
    return int(_opt("dc_id", 201))


def public_key_pem() -> str | None:
    p = Path(str(_opt("pubkey", _ROOT / "data" / "secrets" / "pubkey.asc")))
    try:
        return p.read_text()
    except OSError:
        return None


def cdn_config_tl() -> dict:
    """help.getCdnConfig: empty (no CDN) unless enabled."""
    if not enabled():
        return {"_": "cdnConfig", "public_keys": []}
    pem = public_key_pem()
    if not pem:
        return {"_": "cdnConfig", "public_keys": []}
    return {"_": "cdnConfig", "public_keys": [TL.from_dict({"_": "cdnPublicKey", "dc_id": dc_id(), "public_key": pem})]}


def dc_option_tl(default_host: str, default_port: int) -> dict | None:
    """The ``cdn`` dcOption for help.getConfig, or None when the CDN is off."""
    if not enabled() or not public_key_pem():
        return None
    return {"_": "dcOption", "cdn": True, "id": dc_id(), "ip_address": str(_opt("host", default_host)),
            "port": int(_opt("port", default_port))}


# ---------------------------------------------------------------- storage

def _conn():
    c = db.get_conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS cdn_blobs (sha TEXT PRIMARY KEY, data BLOB NOT NULL, mime TEXT,
            size INTEGER NOT NULL, used INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS cdn_tokens (token BLOB PRIMARY KEY, sha TEXT NOT NULL, enc_key BLOB NOT NULL,
            enc_iv BLOB NOT NULL, user_id INTEGER NOT NULL, source BLOB, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS cdn_requests (request_token BLOB PRIMARY KEY, token BLOB NOT NULL,
            expires INTEGER NOT NULL);
        """
    )
    return c


def _evict(c) -> None:
    now = int(time.time())
    c.execute("DELETE FROM cdn_tokens WHERE expires < ?", (now,))
    c.execute("DELETE FROM cdn_requests WHERE expires < ?", (now,))
    c.execute("DELETE FROM cdn_blobs WHERE sha NOT IN (SELECT sha FROM cdn_tokens)")
    cap = int(float(_opt("cache_mb", 512)) * 1024 * 1024)
    total = c.execute("SELECT COALESCE(SUM(size),0) FROM cdn_blobs").fetchone()[0]
    if total > cap:                                    # oldest first; tokens stay and ask for a reupload
        for r in c.execute("SELECT sha, size FROM cdn_blobs ORDER BY used").fetchall():
            if total <= cap:
                break
            c.execute("DELETE FROM cdn_blobs WHERE sha=?", (r["sha"],))
            total -= r["size"]


def plain_hashes(data: bytes, offset: int) -> list[dict]:
    out = []
    for off in range(max(offset, 0) - max(offset, 0) % HASH_BLOCK, len(data), HASH_BLOCK):
        if off < offset:
            continue
        out.append({"_": "fileHash", "offset": off, "limit": min(HASH_BLOCK, len(data) - off),
                    "hash": hashlib.sha256(data[off:off + HASH_BLOCK]).digest()})
    return out


def want_redirect(loc, size: int, cdn_supported) -> bool:
    return bool(enabled() and cdn_supported and loc is not None and loc._ in CDN_LOCATIONS
                and size >= int(_opt("min_size", 0)) and public_key_pem())


def make_redirect(user_id: int, loc, data: bytes, mime: str | None) -> dict:
    """Store ``data`` in the CDN cache and build upload.fileCdnRedirect for it."""
    c = _conn()
    _evict(c)
    sha = hashlib.sha256(data).hexdigest()
    now = int(time.time())
    c.execute("INSERT INTO cdn_blobs (sha, data, mime, size, used) VALUES (?,?,?,?,?) "
              "ON CONFLICT(sha) DO UPDATE SET used=excluded.used", (sha, data, mime or "", len(data), now))
    token, key, iv = secrets.token_bytes(32), secrets.token_bytes(32), secrets.token_bytes(16)
    c.execute("INSERT INTO cdn_tokens (token, sha, enc_key, enc_iv, user_id, source, expires) VALUES (?,?,?,?,?,?,?)",
              (token, sha, key, iv, user_id, TL.encode(loc), now + int(_opt("ttl", 86400))))
    c.commit()
    return {"_": "upload.fileCdnRedirect", "dc_id": dc_id(), "file_token": token, "encryption_key": key,
            "encryption_iv": iv, "file_hashes": [TL.from_dict(h) for h in plain_hashes(data, 0)]}


def _token_row(c, token: bytes):
    r = c.execute("SELECT * FROM cdn_tokens WHERE token=?", (bytes(token or b""),)).fetchone()
    if r is None or r["expires"] < int(time.time()):
        return None
    return r


def _blob(c, sha: str):
    r = c.execute("SELECT data FROM cdn_blobs WHERE sha=?", (sha,)).fetchone()
    if r is not None:
        c.execute("UPDATE cdn_blobs SET used=? WHERE sha=?", (int(time.time()), sha))
    return None if r is None else bytes(r["data"])


def encrypt_chunk(chunk: bytes, key: bytes, iv: bytes, offset: int) -> bytes:
    ctr = bytearray(bytes(iv)[:12] + (offset // 16).to_bytes(4, "big"))
    return tgcrypto.ctr256_encrypt(chunk, bytes(key), ctr, bytearray(1))


def get_cdn_file(request) -> dict:
    """upload.getCdnFile (runs on the CDN DC connection - no user)."""
    if not enabled():
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    c = _conn()
    row = _token_row(c, request.obj.file_token)
    if row is None:
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    data = _blob(c, row["sha"])
    if data is None:                                    # evicted: the client asks the main DC to reupload
        rt = secrets.token_bytes(16)
        c.execute("INSERT INTO cdn_requests (request_token, token, expires) VALUES (?,?,?)",
                  (rt, row["token"], int(time.time()) + 600))
        c.commit()
        return {"_": "upload.cdnFileReuploadNeeded", "request_token": rt}
    off, lim = int(request.obj.offset), int(request.obj.limit)
    c.commit()
    return {"_": "upload.cdnFile", "bytes": encrypt_chunk(data[off:off + lim], row["enc_key"], row["enc_iv"], off)}


def reupload(user_id: int, request, locate) -> dict:
    """upload.reuploadCdnFile (main DC, authorized): put an evicted file back, answer its hashes.
    ``locate(loc, me)`` is helpers.locate_file."""
    if not enabled():
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    c = _conn()
    row = _token_row(c, request.obj.file_token)
    if row is None:
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    req = c.execute("SELECT * FROM cdn_requests WHERE request_token=? AND token=?",
                    (bytes(request.obj.request_token or b""), row["token"])).fetchone()
    if req is None or req["expires"] < int(time.time()):
        return {"_": "rpc_error", "error_code": 400, "error_message": "REQUEST_TOKEN_INVALID"}
    data = _blob(c, row["sha"])
    if data is None:
        me = db.get_user(row["user_id"])
        loc = TL.decode(BytesIO(bytes(row["source"]))) if row["source"] else None
        data, mime = locate(loc, me) if (loc is not None and me is not None) else (None, None)
        if not data or hashlib.sha256(data).hexdigest() != row["sha"]:
            return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
        c.execute("INSERT OR REPLACE INTO cdn_blobs (sha, data, mime, size, used) VALUES (?,?,?,?,?)",
                  (row["sha"], data, mime or "", len(data), int(time.time())))
        _evict(c)
    c.execute("DELETE FROM cdn_requests WHERE request_token=?", (req["request_token"],))
    c.commit()
    return {"_": "vector", "data": [TL.from_dict(h) for h in plain_hashes(data, 0)]}


def get_cdn_file_hashes(request) -> dict:
    """upload.getCdnFileHashes."""
    if not enabled():
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    c = _conn()
    row = _token_row(c, request.obj.file_token)
    if row is None:
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_TOKEN_INVALID"}
    data = _blob(c, row["sha"])
    if data is None:
        return {"_": "rpc_error", "error_code": 400, "error_message": "FILE_REUPLOAD_NEEDED"}
    return {"_": "vector", "data": [TL.from_dict(h) for h in plain_hashes(data, int(request.obj.offset))][:4096]}
