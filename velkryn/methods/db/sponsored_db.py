"""Operator-managed sponsored content (SQLite): sponsored messages shown in channels and sponsored peers in search.

    sponsored_db.add_message("Title", "Text", "https://example.org", button_text="Open", peer_id=0)   # 0 = every channel
    sponsored_db.add_peer(peer_id=<user id or -channel id>, sponsor_info="Sponsored")
Views / clicks are counted per ad (``sponsored_messages.views`` / ``clicks``).
"""
from __future__ import annotations

import time

import velkryn.db as db


def init_tables() -> None:
    conn = db.get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sponsored_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, message TEXT NOT NULL, url TEXT NOT NULL,
            button_text TEXT NOT NULL DEFAULT 'Open', peer_id INTEGER NOT NULL DEFAULT 0, recommended INTEGER NOT NULL DEFAULT 0,
            sponsor_info TEXT, additional_info TEXT, active INTEGER NOT NULL DEFAULT 1, expires INTEGER NOT NULL DEFAULT 0,
            views INTEGER NOT NULL DEFAULT 0, clicks INTEGER NOT NULL DEFAULT 0, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sponsored_peers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, peer_id INTEGER NOT NULL, sponsor_info TEXT, additional_info TEXT,
            keyword TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1);
    """)
    conn.commit()


def add_message(title: str, message: str, url: str, *, button_text: str = "Open", peer_id: int = 0,
                recommended: bool = False, sponsor_info: str | None = None, additional_info: str | None = None,
                expires: int = 0) -> int:
    init_tables()
    conn = db.get_conn()
    cur = conn.execute(
        "INSERT INTO sponsored_messages (title, message, url, button_text, peer_id, recommended, sponsor_info, "
        "additional_info, expires, date) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (title, message, url, button_text, peer_id, int(recommended), sponsor_info, additional_info, expires, int(time.time())))
    conn.commit()
    return cur.lastrowid


def add_peer(peer_id: int, *, sponsor_info: str | None = None, additional_info: str | None = None,
             keyword: str = "") -> int:
    init_tables()
    conn = db.get_conn()
    cur = conn.execute("INSERT INTO sponsored_peers (peer_id, sponsor_info, additional_info, keyword) VALUES (?,?,?,?)",
                       (peer_id, sponsor_info, additional_info, keyword.lower()))
    conn.commit()
    return cur.lastrowid


def messages_for(peer_id: int) -> list:
    init_tables()
    return db.get_conn().execute(
        "SELECT * FROM sponsored_messages WHERE active=1 AND (peer_id=0 OR peer_id=?) AND (expires=0 OR expires>?) "
        "ORDER BY id", (peer_id, int(time.time()))).fetchall()


def peers_for(query: str) -> list:
    init_tables()
    q = (query or "").strip().lower()
    return db.get_conn().execute(
        "SELECT * FROM sponsored_peers WHERE active=1 AND (keyword='' OR ? LIKE '%' || keyword || '%') ORDER BY id",
        (q,)).fetchall()


def random_id(kind: str, row_id: int) -> bytes:
    return f"{kind}{row_id}".encode()


def parse_random_id(rid: bytes) -> int | None:
    s = bytes(rid or b"").decode("ascii", "ignore")
    return int(s[1:]) if s[:1] == "s" and s[1:].isdigit() else None


def bump(column: str, row_id: int) -> bool:
    if column not in ("views", "clicks"):
        raise ValueError(column)
    init_tables()
    conn = db.get_conn()
    cur = conn.execute(f"UPDATE sponsored_messages SET {column}={column}+1 WHERE id=?", (row_id,))
    conn.commit()
    return cur.rowcount > 0
