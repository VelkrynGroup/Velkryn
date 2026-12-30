"""Storage for the stateful `auth.*` methods (see velkryn/methods/auth/auth.py).

  login tokens     QR login: auth.exportLoginToken / acceptLoginToken / importLoginToken
  export tokens    auth.exportAuthorization -> auth.importAuthorization
  recovery codes   auth.requestPasswordRecovery / checkRecoveryPassword / recoverPassword
  temp auth keys   auth.bindTempAuthKey / auth.dropTempAuthKeys
  bots             users.bot / users.bot_token (auth.importBotAuthorization)
  web tokens       auth.importWebTokenAuthorization
  passkeys         auth.initPasskeyLogin / finishPasskeyLogin (+ account.*Passkey*)
  code attempts    auth.resendCode / resetLoginEmail / checkPaidAuth

Everything lives in the same sqlite file as the rest of the project;
`init_tables` is called from db.init_db() and is a no-op on an upgraded DB.
"""
from __future__ import annotations

import secrets
import time
from typing import Optional

import velkryn.db as db

LOGIN_TOKEN_TTL = 30            # seconds a QR token stays valid
EXPORT_AUTH_TTL = 600           # auth.exportAuthorization bytes
RECOVERY_TTL = 600              # emailed recovery code
RECOVERY_MAX_ATTEMPTS = 5
WEB_TOKEN_TTL = 3600
CHALLENGE_TTL = 300             # passkey challenge


def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "users",
        {
            "bot": "INTEGER NOT NULL DEFAULT 0",
            "bot_token": "TEXT",
        },
    )
    db._ensure_columns(
        conn,
        "sessions",
        {
            # How many times the login code was (re)sent for the current
            # phone_code_hash - drives the app -> sms -> call progression.
            "code_attempt": "INTEGER NOT NULL DEFAULT 0",
            "code_sent_at": "INTEGER",
        },
    )
    conn.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_bot_token
            ON users(bot_token) WHERE bot_token IS NOT NULL;

        CREATE TABLE IF NOT EXISTS login_tokens (
            token            BLOB PRIMARY KEY,
            auth_key_id      TEXT NOT NULL,
            expires_at       INTEGER NOT NULL,
            accepted_user_id INTEGER,
            accepted_at      INTEGER,
            consumed         INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_login_tokens_key ON login_tokens(auth_key_id);

        CREATE TABLE IF NOT EXISTS export_auth_tokens (
            token       BLOB PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            expires_at  INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS password_recovery (
            user_id     INTEGER PRIMARY KEY,
            code        TEXT NOT NULL,
            expires_at  INTEGER NOT NULL,
            attempts    INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS temp_auth_keys (
            temp_auth_key_id  TEXT PRIMARY KEY,
            perm_auth_key_id  TEXT NOT NULL,
            expires_at        INTEGER NOT NULL,
            bound_at          INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_temp_auth_keys_perm
            ON temp_auth_keys(perm_auth_key_id);

        CREATE TABLE IF NOT EXISTS web_auth_tokens (
            token       TEXT PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            expires_at  INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS passkeys (
            credential_id TEXT PRIMARY KEY,      -- base64url
            user_id       INTEGER NOT NULL,
            name          TEXT NOT NULL DEFAULT '',
            public_key    BLOB NOT NULL,         -- COSE_Key (CBOR)
            sign_count    INTEGER NOT NULL DEFAULT 0,
            created_at    INTEGER NOT NULL,
            last_used_at  INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);

        CREATE TABLE IF NOT EXISTS passkey_challenges (
            auth_key_id TEXT NOT NULL,
            purpose     TEXT NOT NULL,           -- 'login' | 'register'
            challenge   BLOB NOT NULL,
            user_id     INTEGER,
            created_at  INTEGER NOT NULL,
            PRIMARY KEY (auth_key_id, purpose)
        );
        """
    )


def _now() -> int:
    return int(time.time())


# --- auth key id helpers ----------------------------------------------------

def key_str(auth_key_id: int) -> str:
    """TL `long` fields are signed, db/server key ids are the unsigned value
    (see utils.read_int) - normalise before using one as a lookup key."""
    return str(int(auth_key_id) & 0xFFFFFFFFFFFFFFFF)


# --- code attempts (resendCode / resetLoginEmail / checkPaidAuth) --------------

def get_code_attempt(auth_key_id: str) -> int:
    row = db.get_conn().execute(
        "SELECT code_attempt FROM sessions WHERE auth_key_id = ?", (auth_key_id,)
    ).fetchone()
    return int(row["code_attempt"] or 0) if row else 0


def set_code_attempt(auth_key_id: str, attempt: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "UPDATE sessions SET code_attempt = ?, code_sent_at = ? WHERE auth_key_id = ?",
        (attempt, _now(), auth_key_id),
    )
    conn.commit()


# --- QR login tokens ------------------------------------------------------------

def new_login_token(auth_key_id: str) -> tuple[bytes, int]:
    """Drop this device's older not-yet-accepted tokens and mint a fresh one."""
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM login_tokens WHERE auth_key_id = ? AND accepted_user_id IS NULL",
        (auth_key_id,),
    )
    conn.execute("DELETE FROM login_tokens WHERE expires_at < ? AND consumed = 1", (_now() - 3600,))
    token = secrets.token_bytes(32)
    expires = _now() + LOGIN_TOKEN_TTL
    conn.execute(
        "INSERT INTO login_tokens (token, auth_key_id, expires_at) VALUES (?, ?, ?)",
        (token, auth_key_id, expires),
    )
    conn.commit()
    return token, expires


def get_login_token(token: bytes) -> Optional[dict]:
    row = db.get_conn().execute(
        "SELECT * FROM login_tokens WHERE token = ?", (bytes(token),)
    ).fetchone()
    return dict(row) if row else None


def get_accepted_token_for_key(auth_key_id: str) -> Optional[dict]:
    """An accepted, not yet consumed token minted by this device."""
    row = db.get_conn().execute(
        "SELECT * FROM login_tokens WHERE auth_key_id = ? AND accepted_user_id IS NOT NULL "
        "AND consumed = 0 ORDER BY accepted_at DESC LIMIT 1",
        (auth_key_id,),
    ).fetchone()
    return dict(row) if row else None


def accept_login_token(token: bytes, user_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "UPDATE login_tokens SET accepted_user_id = ?, accepted_at = ? WHERE token = ?",
        (user_id, _now(), bytes(token)),
    )
    conn.commit()


def consume_login_token(token: bytes) -> None:
    conn = db.get_conn()
    conn.execute("UPDATE login_tokens SET consumed = 1 WHERE token = ?", (bytes(token),))
    conn.commit()


def drop_login_tokens(auth_key_id: str) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM login_tokens WHERE auth_key_id = ?", (auth_key_id,))
    conn.commit()


# --- exportAuthorization / importAuthorization -----------------------------------------

def new_export_token(user_id: int) -> bytes:
    conn = db.get_conn()
    conn.execute("DELETE FROM export_auth_tokens WHERE expires_at < ?", (_now(),))
    token = secrets.token_bytes(64)
    conn.execute(
        "INSERT INTO export_auth_tokens (token, user_id, expires_at) VALUES (?, ?, ?)",
        (token, user_id, _now() + EXPORT_AUTH_TTL),
    )
    conn.commit()
    return token


def use_export_token(user_id: int, token: bytes) -> bool:
    """Single use: the row is deleted whether or not it was still valid."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT * FROM export_auth_tokens WHERE token = ?", (bytes(token),)
    ).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM export_auth_tokens WHERE token = ?", (bytes(token),))
    conn.commit()
    return row["user_id"] == user_id and row["expires_at"] >= _now()


# --- password recovery -----------------------------------------------------------------------

def new_recovery_code(user_id: int) -> str:
    code = f"{secrets.randbelow(1_000_000):06d}"
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO password_recovery (user_id, code, expires_at, attempts) VALUES (?, ?, ?, 0) "
        "ON CONFLICT(user_id) DO UPDATE SET code = excluded.code, "
        "expires_at = excluded.expires_at, attempts = 0",
        (user_id, code, _now() + RECOVERY_TTL),
    )
    conn.commit()
    return code


def check_recovery_code(user_id: int, code: str) -> str:
    """-> 'ok' | 'none' (nothing requested) | 'expired' | 'invalid'."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT * FROM password_recovery WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return "none"
    if row["expires_at"] < _now() or row["attempts"] >= RECOVERY_MAX_ATTEMPTS:
        clear_recovery_code(user_id)
        return "expired"
    if not secrets.compare_digest(str(row["code"]), str(code).strip()):
        conn.execute(
            "UPDATE password_recovery SET attempts = attempts + 1 WHERE user_id = ?", (user_id,)
        )
        conn.commit()
        return "invalid"
    return "ok"


def clear_recovery_code(user_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM password_recovery WHERE user_id = ?", (user_id,))
    conn.commit()


# --- temporary auth keys ------------------------------------------------------------------

def bind_temp_key(temp_id: str, perm_id: str, expires_at: int) -> Optional[str]:
    """Record temp -> perm. Returns None on success, 'already_bound' if the
    temp key is bound to a *different* permanent key."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT perm_auth_key_id FROM temp_auth_keys WHERE temp_auth_key_id = ?", (temp_id,)
    ).fetchone()
    if row is not None and row["perm_auth_key_id"] != perm_id:
        return "already_bound"
    conn.execute(
        "INSERT INTO temp_auth_keys (temp_auth_key_id, perm_auth_key_id, expires_at, bound_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(temp_auth_key_id) DO UPDATE SET "
        "expires_at = excluded.expires_at, bound_at = excluded.bound_at",
        (temp_id, perm_id, expires_at, _now()),
    )
    conn.commit()
    return None


def get_perm_for_temp(temp_id: str) -> Optional[str]:
    """The permanent key a still-valid temp key is bound to."""
    try:
        row = db.get_conn().execute(
            "SELECT perm_auth_key_id, expires_at FROM temp_auth_keys WHERE temp_auth_key_id = ?",
            (temp_id,),
        ).fetchone()
    except Exception:
        return None
    if row is None or row["expires_at"] < _now():
        return None
    return row["perm_auth_key_id"]


def temp_keys_for_perm(perm_id: str, include_expired: bool = False) -> list[str]:
    try:
        rows = db.get_conn().execute(
            "SELECT temp_auth_key_id, expires_at FROM temp_auth_keys WHERE perm_auth_key_id = ?",
            (perm_id,),
        ).fetchall()
    except Exception:
        return []
    now = _now()
    return [r["temp_auth_key_id"] for r in rows if include_expired or r["expires_at"] >= now]


def drop_temp_key(temp_id: str) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM temp_auth_keys WHERE temp_auth_key_id = ?", (temp_id,))
    conn.commit()


# --- bots --------------------------------------------------------------------------------------------

def create_bot(first_name: str, username: str, owner_id: Optional[int] = None) -> tuple[dict, str]:
    """Create a bot account, return (user row, token 'id:secret').
    `owner_id` (optional) makes that user the bot's owner: they can then manage it through bots.* (setBotInfo,
    previews, usernames, star-ref program, ...) and see it in bots.getAdminedBots."""
    conn = db.get_conn()
    username = username.lstrip("@")
    if db.username_taken(username):
        raise ValueError("username already taken")
    user_id = db._next_global_id(conn)
    token = f"{user_id}:{secrets.token_urlsafe(30)}"
    conn.execute(
        "INSERT INTO users (id, phone, first_name, last_name, username, access_hash, "
        "created_at, bot, bot_token) VALUES (?, ?, ?, '', ?, ?, ?, 1, ?)",
        (user_id, f"bot{user_id}", first_name, username, secrets.randbits(62), _now(), token),
    )
    conn.commit()
    if owner_id is not None:
        import velkryn.methods.bots.bots as bots_mod
        bots_mod.set_bot_owner(user_id, owner_id)
    return db.get_user(user_id), token


def get_bot_by_token(token: str) -> Optional[dict]:
    row = db.get_conn().execute(
        "SELECT * FROM users WHERE bot = 1 AND bot_token = ?", (token,)
    ).fetchone()
    return dict(row) if row else None


def revoke_bot_token(user_id: int) -> str:
    token = f"{user_id}:{secrets.token_urlsafe(30)}"
    conn = db.get_conn()
    conn.execute("UPDATE users SET bot_token = ? WHERE id = ? AND bot = 1", (token, user_id))
    conn.commit()
    return token


def list_bots() -> list[dict]:
    rows = db.get_conn().execute("SELECT * FROM users WHERE bot = 1 ORDER BY id").fetchall()
    return [dict(r) for r in rows]


# --- web tokens -----------------------------------------------------------------------------------

def new_web_token(user_id: int, ttl: int = WEB_TOKEN_TTL) -> str:
    token = f"{user_id}:{secrets.token_urlsafe(32)}"
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO web_auth_tokens (token, user_id, expires_at) VALUES (?, ?, ?)",
        (token, user_id, _now() + ttl),
    )
    conn.commit()
    return token


def use_web_token(token: str) -> Optional[int]:
    """Single use. -> user_id, or None if unknown/expired."""
    conn = db.get_conn()
    row = conn.execute("SELECT * FROM web_auth_tokens WHERE token = ?", (token,)).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM web_auth_tokens WHERE token = ?", (token,))
    conn.commit()
    return row["user_id"] if row["expires_at"] >= _now() else None


# --- passkeys --------------------------------------------------------------------------------------------

def set_challenge(auth_key_id: str, purpose: str, challenge: bytes, user_id: Optional[int] = None) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO passkey_challenges (auth_key_id, purpose, challenge, user_id, created_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(auth_key_id, purpose) DO UPDATE SET "
        "challenge = excluded.challenge, user_id = excluded.user_id, created_at = excluded.created_at",
        (auth_key_id, purpose, challenge, user_id, _now()),
    )
    conn.commit()


def pop_challenge(auth_key_id: str, purpose: str) -> Optional[dict]:
    """Challenges are single use: fetched and deleted in one go."""
    conn = db.get_conn()
    row = conn.execute(
        "SELECT * FROM passkey_challenges WHERE auth_key_id = ? AND purpose = ?",
        (auth_key_id, purpose),
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "DELETE FROM passkey_challenges WHERE auth_key_id = ? AND purpose = ?",
        (auth_key_id, purpose),
    )
    conn.commit()
    if row["created_at"] + CHALLENGE_TTL < _now():
        return None
    return dict(row)


def add_passkey(user_id: int, credential_id: str, public_key: bytes, name: str = "") -> dict:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO passkeys (credential_id, user_id, name, public_key, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (credential_id, user_id, name, bytes(public_key), _now()),
    )
    conn.commit()
    return get_passkey(credential_id)


def get_passkey(credential_id: str) -> Optional[dict]:
    row = db.get_conn().execute(
        "SELECT * FROM passkeys WHERE credential_id = ?", (credential_id,)
    ).fetchone()
    return dict(row) if row else None


def list_passkeys(user_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM passkeys WHERE user_id = ? ORDER BY created_at", (user_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_passkey(user_id: int, credential_id: str) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "DELETE FROM passkeys WHERE credential_id = ? AND user_id = ?", (credential_id, user_id)
    )
    conn.commit()
    return cur.rowcount > 0


def touch_passkey(credential_id: str, sign_count: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
        (sign_count, _now(), credential_id),
    )
    conn.commit()
