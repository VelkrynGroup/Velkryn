"""Message effects (the animated "send with effect" picker): operator-managed catalogue in SQLite.

    effects_db.add_effect("🎉", effect_sticker_id=<media id>, effect_animation_id=<media id>, static_icon_id=<media id>)
"""
from __future__ import annotations

import zlib

import velkryn.db as db


def init_tables() -> None:
    conn = db.get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS message_effects (id INTEGER PRIMARY KEY, emoticon TEXT NOT NULL, "
                 "static_icon_id INTEGER, effect_sticker_id INTEGER NOT NULL, effect_animation_id INTEGER, "
                 "premium INTEGER NOT NULL DEFAULT 0, sort INTEGER NOT NULL DEFAULT 0)")
    conn.commit()


def add_effect(emoticon: str, effect_sticker_id: int, effect_animation_id: int | None = None,
               static_icon_id: int | None = None, premium: bool = False) -> int:
    init_tables()
    conn = db.get_conn()
    eid = conn.execute("SELECT COALESCE(MAX(id), 5000000000000000) + 1 FROM message_effects").fetchone()[0]
    sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM message_effects").fetchone()[0]
    conn.execute("INSERT INTO message_effects VALUES (?,?,?,?,?,?,?)",
                 (eid, emoticon, static_icon_id, effect_sticker_id, effect_animation_id, int(premium), sort))
    conn.commit()
    return eid


def list_effects() -> list:
    init_tables()
    return db.get_conn().execute("SELECT * FROM message_effects ORDER BY sort").fetchall()


def effects_hash(rows) -> int:
    return zlib.crc32(",".join(f"{r['id']}:{r['effect_sticker_id']}" for r in rows).encode()) & 0x7FFFFFFF
