"""Per-viewer access_hash, like real Telegram.

An access_hash is NOT a property of the object any more.  It is a keyed MAC over
(kind, object id, viewer user id) computed with a secret known only to the server:

    access_hash = HMAC-SHA256(server_secret, kind | object_id | viewer_id)[:8]  (positive 63-bit)

so the hash a user sees for a peer/photo/document is useless to anybody else
(another viewer gets a different value for the same object) and cannot be guessed
without the secret.  Nothing is stored: hashes are recomputed on issue and on check.

The "viewer" is passed explicitly, or - when omitted - taken from a context variable
that ``current_user()`` sets for every RPC call (see ``set_viewer``/``as_viewer``).

Secret: env VELKRYN_AH_SECRET (hex/any string) or data/secrets/access_hash.key
(created on first start, mode 0600).  Rotating the secret invalidates every hash
clients hold (they re-fetch them via normal getDialogs/resolveUsername etc.).
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import os
import secrets as _secrets
from pathlib import Path

_viewer: contextvars.ContextVar[int | None] = contextvars.ContextVar("ah_viewer", default=None)
_secret: bytes | None = None

# kinds
USER = "user"
CHANNEL = "channel"
PHOTO = "photo"
DOCUMENT = "document"
GROUPCALL = "groupcall"
STICKERSET = "stickerset"
ENCFILE = "encfile"
SECUREFILE = "securefile"
WALLPAPER = "wallpaper"
THEME = "theme"
GAME = "game"
BOTAPP = "botapp"
WEBFILE = "webfile"
ENCCHAT = "encchat"


def _key_path() -> Path:
    here = Path(__file__).resolve().parent.parent
    return here / "data" / "secrets" / "access_hash.key"


def _load_secret() -> bytes:
    global _secret
    if _secret is not None:
        return _secret
    env = os.environ.get("VELKRYN_AH_SECRET")
    if env:
        _secret = hashlib.sha256(env.encode()).digest()
        return _secret
    p = _key_path()
    try:
        _secret = bytes.fromhex(p.read_text().strip())
        if len(_secret) >= 32:
            return _secret
    except Exception:
        pass
    _secret = _secrets.token_bytes(32)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(_secret.hex())
    except Exception:
        pass  # in-memory only: hashes reset on restart
    return _secret


# --- viewer context ---------------------------------------------------------

def set_viewer(user_id: int | None) -> None:
    _viewer.set(user_id)


def get_viewer() -> int | None:
    return _viewer.get()


@contextlib.contextmanager
def as_viewer(user_id: int | None):
    """Issue hashes for `user_id` inside the block (used when building objects for somebody else's push)."""
    if user_id is None:
        yield
        return
    tok = _viewer.set(user_id)
    try:
        yield
    finally:
        _viewer.reset(tok)


# --- core -------------------------------------------------------------------

def make(kind: str, obj_id: int, viewer_id: int | None = None) -> int:
    """The access_hash `viewer_id` must quote for object (kind, obj_id)."""
    if viewer_id is None:
        viewer_id = _viewer.get()
    v = int(viewer_id or 0)
    msg = f"{kind}|{int(obj_id)}|{v}".encode()
    d = hmac.new(_load_secret(), msg, hashlib.sha256).digest()
    return int.from_bytes(d[:8], "little") & 0x7FFFFFFFFFFFFFFF


def check(kind: str, obj_id: int, given, viewer_id: int | None = None) -> bool:
    """Constant-time check of a hash quoted by a client. 0/None/garbage never pass."""
    try:
        g = int(given)
    except (TypeError, ValueError):
        return False
    if g == 0:
        return False
    want = make(kind, obj_id, viewer_id)
    return hmac.compare_digest(want.to_bytes(8, "little"), (g & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "little")) \
        and g == want


def user(uid: int, viewer_id: int | None = None) -> int:
    return make(USER, uid, viewer_id)


def channel(cid: int, viewer_id: int | None = None) -> int:
    return make(CHANNEL, cid, viewer_id)
