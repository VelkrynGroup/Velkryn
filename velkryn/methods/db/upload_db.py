"""Storage for the upload.* layer (sqlite).

  file_parts      chunks written by upload.saveFilePart / saveBigFilePart
                  (table owned by db.py; gets a `created_at` column here)
  file_part_meta  per uploaded file_id: declared total part count and
                  whether it is a "big" file - lets us reject a file whose
                  parts disagree about its size (FILE_PARTS_INVALID)
  web_files       files served by upload.getWebFile (url -> bytes). Fill with
                  add_web_file() (e.g. from an admin script).

Parts that were never assembled into a media object (an abandoned upload)
are purged after STALE_PART_AGE seconds.
"""
from __future__ import annotations

import os
import secrets
import time

import velkryn.db as db

STALE_PART_AGE = 24 * 3600
_PURGE_EVERY = 200  # saves between purge runs

_saves_since_purge = 0


def init_tables(conn) -> None:
    """Create the tables / columns (idempotent) - called from db.init_db()."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS file_part_meta (
            file_id      INTEGER PRIMARY KEY,
            total_parts  INTEGER NOT NULL DEFAULT 0,
            big          INTEGER NOT NULL DEFAULT 0,
            created_at   INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS web_files (
            url          TEXT PRIMARY KEY,
            access_hash  INTEGER NOT NULL,
            mime_type    TEXT NOT NULL,
            data         BLOB NOT NULL,
            created_at   INTEGER NOT NULL
        );
        """
    )
    db._ensure_columns(conn, "file_parts", {"created_at": "INTEGER NOT NULL DEFAULT 0"})
    db._ensure_columns(conn, "file_part_meta", {"owner_id": "INTEGER NOT NULL DEFAULT 0"})
    purge_stale_parts(conn)
    conn.commit()


def purge_stale_parts(conn=None, max_age: int = STALE_PART_AGE) -> int:
    """Drop parts of uploads nobody finished. Parts written before the
    `created_at` column existed (0) count as freshly seen on first purge."""
    conn = conn or db.get_conn()
    now = int(time.time())
    conn.execute("UPDATE file_parts SET created_at = ? WHERE created_at = 0", (now,))
    cutoff = now - max_age
    cur = conn.execute("DELETE FROM file_parts WHERE created_at < ?", (cutoff,))
    conn.execute(
        "DELETE FROM file_part_meta WHERE created_at < ? "
        "AND file_id NOT IN (SELECT DISTINCT file_id FROM file_parts)",
        (cutoff,),
    )
    conn.commit()
    return cur.rowcount


MAX_PENDING_UPLOADS = 256       # unfinished uploads one account may have at the same time (VELKRYN_MAX_PENDING_UPLOADS)


def save_part(file_id: int, part: int, data: bytes, total_parts: int, big: bool, owner_id: int = 0) -> bool:
    """Store one chunk. Returns False if `total_parts` contradicts what an
    earlier part of the same file_id declared, if the upload belongs to
    another account, or if the account has too many unfinished uploads
    (the caller answers FILE_PARTS_INVALID).

    SECURITY: the first chunk of a file_id records its owner; chunks of the same file_id from anybody else are refused,
    so one user cannot overwrite / append to another user's upload that is still in flight.  `owner_id=0` keeps the old
    anonymous behaviour for internal callers."""
    global _saves_since_purge
    conn = db.get_conn()
    now = int(time.time())
    meta = conn.execute(
        "SELECT total_parts, big, owner_id FROM file_part_meta WHERE file_id = ?", (file_id,)
    ).fetchone()
    if meta is not None and owner_id and meta["owner_id"] and meta["owner_id"] != owner_id:
        return False                                    # somebody else's upload
    if meta is None:
        if owner_id:
            try:
                cap = int(os.environ.get("VELKRYN_MAX_PENDING_UPLOADS", MAX_PENDING_UPLOADS))
            except ValueError:
                cap = MAX_PENDING_UPLOADS
            if cap > 0 and conn.execute("SELECT COUNT(*) FROM file_part_meta WHERE owner_id = ?", (owner_id,)).fetchone()[0] >= cap:
                return False
        conn.execute(
            "INSERT INTO file_part_meta (file_id, total_parts, big, created_at, owner_id) VALUES (?, ?, ?, ?, ?)",
            (file_id, total_parts, int(big), now, owner_id),
        )
    else:
        if big and meta["big"] and meta["total_parts"] and total_parts != meta["total_parts"]:
            return False
        if big and not meta["big"]:
            conn.execute(
                "UPDATE file_part_meta SET total_parts = ?, big = 1 WHERE file_id = ?",
                (total_parts, file_id),
            )
        if owner_id and not meta["owner_id"]:
            conn.execute("UPDATE file_part_meta SET owner_id = ? WHERE file_id = ?", (owner_id, file_id))
    conn.execute(
        "INSERT INTO file_parts (file_id, part, data, created_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(file_id, part) DO UPDATE SET data = excluded.data, created_at = excluded.created_at",
        (file_id, part, data, now),
    )
    conn.commit()
    _saves_since_purge += 1
    if _saves_since_purge >= _PURGE_EVERY:
        _saves_since_purge = 0
        purge_stale_parts(conn)
    return True


# --- web files ---------------------------------------------------------------

def add_web_file(url: str, mime_type: str, data: bytes) -> int:
    """Publish `data` under `url` for upload.getWebFile. Returns the
    access_hash a client must quote (put it in the WebDocument you send)."""
    conn = db.get_conn()
    row = conn.execute("SELECT access_hash FROM web_files WHERE url = ?", (url,)).fetchone()
    access_hash = row["access_hash"] if row else secrets.randbits(62)
    conn.execute(
        "INSERT INTO web_files (url, access_hash, mime_type, data, created_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(url) DO UPDATE SET mime_type = excluded.mime_type, data = excluded.data",
        (url, access_hash, mime_type, data, int(time.time())),
    )
    conn.commit()
    return access_hash


def get_web_file(url: str):
    row = db.get_conn().execute(
        "SELECT url, access_hash, mime_type, data, created_at FROM web_files WHERE url = ?", (url,)
    ).fetchone()
    return dict(row) if row else None
