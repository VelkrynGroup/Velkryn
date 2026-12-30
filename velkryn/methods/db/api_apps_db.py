"""API applications (api_id / api_hash) - what my.telegram.org -> "API development tools" hands out.

Every third-party client has to be registered; auth.sendCode / exportLoginToken / importBotAuthorization /
importWebTokenAuthorization / initPasskeyLogin then verify the (api_id, api_hash) pair, exactly like the real service
(API_ID_INVALID for an unknown id or a wrong hash, API_ID_PUBLISHED_FLOOD for a banned app).

Checking mode (stored in the DB, env VELKRYN_API_CHECK overrides it):
  off     nothing is checked (the old "I trust you, client" behaviour)
  warn    unregistered / wrong credentials are accepted but logged   <- default, safe for migration
  strict  unregistered / wrong credentials are rejected
Trusted api_ids (the official clients and anything listed with ``api_admin.py trust``) skip the hash check, because
their hashes are baked into builds we do not control.  Manage everything with ``tools/api_admin.py``.
"""
from __future__ import annotations

import hmac
import os
import secrets
import time

import velkryn.db as db

MODES = ("off", "warn", "strict")
DEFAULT_MODE = "warn"
# official clients (the same ids db.OFFICIAL_API_IDS marks as official) + other well-known official ones
BUILTIN_TRUSTED = {2040, 2496, 6, 21724, 4, 8, 2834, 1025907}


def init_tables() -> None:
    c = db.get_conn()
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS api_apps (
            api_id INTEGER PRIMARY KEY, api_hash TEXT NOT NULL, owner_id INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL DEFAULT '', short_name TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '',
            platform TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            banned INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, last_used INTEGER NOT NULL DEFAULT 0,
            uses INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS api_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    c.commit()


def _setting(key: str, default: str = "") -> str:
    init_tables()
    r = db.get_conn().execute("SELECT value FROM api_settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def _set(key: str, value: str) -> None:
    init_tables()
    c = db.get_conn()
    c.execute("INSERT INTO api_settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, value))
    c.commit()


def get_mode() -> str:
    m = os.environ.get("VELKRYN_API_CHECK", "").strip().lower() or _setting("mode", DEFAULT_MODE)
    return m if m in MODES else DEFAULT_MODE


def set_mode(mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    _set("mode", mode)


def trusted_ids() -> set[int]:
    ids = set(BUILTIN_TRUSTED)
    for part in (_setting("trusted") + "," + os.environ.get("VELKRYN_API_TRUSTED_IDS", "")).split(","):
        if part.strip().isdigit():
            ids.add(int(part))
    return ids


def set_trusted(api_id: int, on: bool) -> None:
    extra = {int(x) for x in _setting("trusted").split(",") if x.strip().isdigit()}
    (extra.add if on else extra.discard)(api_id)
    _set("trusted", ",".join(str(i) for i in sorted(extra)))


# ------------------------------------------------------------------ apps

def _new_hash() -> str:
    return secrets.token_hex(16)


def create_app(owner_id: int = 0, title: str = "", short_name: str = "", url: str = "", platform: str = "",
               description: str = "", api_id: int | None = None) -> dict:
    init_tables()
    c = db.get_conn()
    if api_id is None:
        while True:                                          # 8-digit ids, like the real ones
            api_id = secrets.randbelow(90_000_000) + 10_000_000
            if c.execute("SELECT 1 FROM api_apps WHERE api_id=?", (api_id,)).fetchone() is None:
                break
    elif c.execute("SELECT 1 FROM api_apps WHERE api_id=?", (api_id,)).fetchone() is not None:
        raise ValueError(f"api_id {api_id} already exists")
    c.execute("INSERT INTO api_apps (api_id, api_hash, owner_id, title, short_name, url, platform, description, created) "
              "VALUES (?,?,?,?,?,?,?,?,?)",
              (api_id, _new_hash(), owner_id, title, short_name, url, platform, description, int(time.time())))
    c.commit()
    return get_app(api_id)


def get_app(api_id: int):
    init_tables()
    return db.get_conn().execute("SELECT * FROM api_apps WHERE api_id=?", (api_id,)).fetchone()


def list_apps(owner_id: int | None = None) -> list:
    init_tables()
    if owner_id is None:
        return db.get_conn().execute("SELECT * FROM api_apps ORDER BY api_id").fetchall()
    return db.get_conn().execute("SELECT * FROM api_apps WHERE owner_id=? ORDER BY api_id", (owner_id,)).fetchall()


def update_app(api_id: int, **fields) -> bool:
    cols = {"title", "short_name", "url", "platform", "description", "owner_id", "banned"}
    sets = [k for k in fields if k in cols]
    if not sets:
        return False
    c = db.get_conn()
    cur = c.execute(f"UPDATE api_apps SET {', '.join(k + '=?' for k in sets)} WHERE api_id=?",
                    (*[fields[k] for k in sets], api_id))
    c.commit()
    return cur.rowcount > 0


def reset_hash(api_id: int) -> str | None:
    if get_app(api_id) is None:
        return None
    h = _new_hash()
    c = db.get_conn()
    c.execute("UPDATE api_apps SET api_hash=? WHERE api_id=?", (h, api_id))
    c.commit()
    return h


def delete_app(api_id: int) -> bool:
    init_tables()
    c = db.get_conn()
    cur = c.execute("DELETE FROM api_apps WHERE api_id=?", (api_id,))
    c.commit()
    return cur.rowcount > 0


# ------------------------------------------------------------------ the check

def check(api_id, api_hash) -> str | None:
    """None = allowed, otherwise the RPC error message to answer with (already adjusted for the current mode)."""
    mode = get_mode()
    if mode == "off":
        return None
    problem = None
    app = get_app(int(api_id or 0)) if api_id else None
    if app is not None and app["banned"]:
        problem = "API_ID_PUBLISHED_FLOOD"
    elif app is not None:
        if not hmac.compare_digest(str(api_hash or ""), app["api_hash"]):
            problem = None if int(api_id) in trusted_ids() else "API_ID_INVALID"
    elif int(api_id or 0) not in trusted_ids():
        problem = "API_ID_INVALID"
    if app is not None and problem is None:
        c = db.get_conn()
        c.execute("UPDATE api_apps SET uses=uses+1, last_used=? WHERE api_id=?", (int(time.time()), app["api_id"]))
        c.commit()
    if problem and mode == "warn":
        from loguru import logger
        logger.warning("api check ({}): api_id={} would be rejected with {} (VELKRYN_API_CHECK=strict enforces it)",
                       mode, api_id, problem)
        return None
    return problem
