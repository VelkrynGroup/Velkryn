"""Storage for birthdays, peer colors and everything under "Chat Settings":
chat themes, chat wallpapers (per chat / saved / uploaded) and cloud themes.

Tables (all created idempotently by `init_tables`, called from db.init_db):

  users (+columns)   birthday_day/month/year, color_id/color_emoji_id,
                     profile_color_id/profile_color_emoji_id
  chat_themes        the *shared* emoticon theme of a chat: one row per
                     private dialog (scope='user', a=min(uid), b=max(uid))
                     or per group/channel (scope='chat', a=chat_id, b=0)
  chat_wallpapers    one row per (viewer, peer): the wallpaper that viewer
                     sees in that chat (JSON descriptor) and whether they
                     set it themselves (`overridden`)
  wallpapers         uploaded wallpapers (file lives in media_files)
  saved_wallpapers   a user's saved/installed wallpapers
  themes/user_themes cloud themes (account.createTheme & friends)
"""
from __future__ import annotations

import json
import secrets
import time

import velkryn.db as db

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

# Built-in wallpapers, served as wallPaperNoFile (solid / gradient, no file).
# (id, dark, [colors 24-bit RGB], rotation)
BUILTIN_WALLPAPERS = [
    (1001, False, [0xDBDDBB, 0x6BA587, 0xD5D88D, 0x88B884], 45),
    (1002, False, [0xFFB6C1, 0xFFE4B5], 0),
    (1003, False, [0xA5D8FF, 0xD0EBFF], 45),
    (1004, False, [0xD3F9D8, 0x8CE99A], 90),
    (1005, False, [0xFFF3BF, 0xFFD43B], 135),
    (1006, False, [0xE5DBFF, 0xB197FC], 45),
    (1007, False, [0xF1F3F5], 0),
    (1008, True, [0x1A1B26, 0x2D3250], 45),
    (1009, True, [0x0F2027, 0x203A43, 0x2C5364], 90),
    (1010, True, [0x232526, 0x414345], 135),
    (1011, True, [0x16222A, 0x3A6073], 45),
    (1012, True, [0x000000], 0),
]
BUILTIN_BY_ID = {w[0]: w for w in BUILTIN_WALLPAPERS}

# help.getPeerColors / getPeerProfileColors palettes. Colors are 24-bit RGB.
# Name colors 0..6 are the fixed "classic" ones, 7..20 are the extended set.
PEER_COLOR_NAME_IDS = list(range(0, 21))
PEER_COLOR_PROFILE_IDS = list(range(0, 22))
_NAME_PALETTE = {
    0: [0xCC5049], 1: [0xD67722], 2: [0x955CDB], 3: [0x40A920], 4: [0x309EBA],
    5: [0x368AD1], 6: [0xC7508B],
    7: [0xE15052, 0xF9AE63], 8: [0xE0802B, 0xFAC534], 9: [0xA05FF3, 0xF48FFF],
    10: [0x27A910, 0xA7DC57], 11: [0x27ACCE, 0x82E8D6], 12: [0x3391D4, 0x7DD3F0],
    13: [0xDD4371, 0xFFBE9F], 14: [0x247BED, 0xF04856, 0xFFFFFF],
    15: [0xD67722, 0x1EA011, 0xFFFFFF], 16: [0x179E42, 0xE84A3F, 0xFFFFFF],
    17: [0x2894AF, 0x6FC456, 0xFFFFFF], 18: [0x0C9AB3, 0xFFAD95, 0xFFE6B5],
    19: [0x7757D6, 0xF79610, 0xFFDE8E], 20: [0x1585CF, 0xF2AB1D, 0xFFFFFF],
}
_PROFILE_PALETTE = {
    0: ([0xBA5650, 0xBA5650], [0xC9645E, 0xBA5650], [0xBA5650, 0xE86F67]),
    1: ([0xBB8B3F, 0xBB8B3F], [0xC99B4F, 0xBB8B3F], [0xBB8B3F, 0xE8A93B]),
    2: ([0x8E64B2, 0x8E64B2], [0x9E74C2, 0x8E64B2], [0x8E64B2, 0xB07FD8]),
    3: ([0x5FA14B, 0x5FA14B], [0x6FB15B, 0x5FA14B], [0x5FA14B, 0x7DCB68]),
    4: ([0x4D9DB3, 0x4D9DB3], [0x5DADC3, 0x4D9DB3], [0x4D9DB3, 0x6BC4DC]),
    5: ([0x5584BC, 0x5584BC], [0x6594CC, 0x5584BC], [0x5584BC, 0x74A9E6]),
    6: ([0xB86185, 0xB86185], [0xC87195, 0xB86185], [0xB86185, 0xE580AA]),
}


def _profile_set(i: int):
    if i in _PROFILE_PALETTE:
        return _PROFILE_PALETTE[i]
    base = _NAME_PALETTE.get(i % 21, [0x5584BC])
    c0 = base[0]
    return ([c0, base[-1]], [c0, base[-1]], [c0, base[-1]])


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------

def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "users",
        {
            "birthday_day": "INTEGER",
            "birthday_month": "INTEGER",
            "birthday_year": "INTEGER",
            "color_id": "INTEGER",
            "color_emoji_id": "INTEGER",
            "profile_color_id": "INTEGER",
            "profile_color_emoji_id": "INTEGER",
        },
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS chat_themes (
            scope     TEXT NOT NULL,
            a         INTEGER NOT NULL,
            b         INTEGER NOT NULL DEFAULT 0,
            emoticon  TEXT NOT NULL,
            PRIMARY KEY (scope, a, b)
        );
        CREATE TABLE IF NOT EXISTS chat_wallpapers (
            user_id     INTEGER NOT NULL,
            peer_kind   TEXT NOT NULL,
            peer_id     INTEGER NOT NULL,
            wallpaper   TEXT NOT NULL,
            overridden  INTEGER NOT NULL DEFAULT 0,
            date        INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        CREATE TABLE IF NOT EXISTS wallpapers (
            id          INTEGER PRIMARY KEY,
            access_hash INTEGER NOT NULL,
            slug        TEXT NOT NULL UNIQUE,
            media_id    INTEGER NOT NULL,
            creator_id  INTEGER NOT NULL,
            pattern     INTEGER NOT NULL DEFAULT 0,
            dark        INTEGER NOT NULL DEFAULT 0,
            settings    TEXT,
            date        INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS saved_wallpapers (
            user_id    INTEGER NOT NULL,
            wp_key     TEXT NOT NULL,
            settings   TEXT,
            installed  INTEGER NOT NULL DEFAULT 0,
            date       INTEGER NOT NULL,
            PRIMARY KEY (user_id, wp_key)
        );
        CREATE TABLE IF NOT EXISTS themes (
            id          INTEGER PRIMARY KEY,
            access_hash INTEGER NOT NULL,
            slug        TEXT NOT NULL UNIQUE,
            creator_id  INTEGER NOT NULL,
            title       TEXT NOT NULL,
            document_id INTEGER,
            settings    TEXT,
            installs    INTEGER NOT NULL DEFAULT 0,
            date        INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS wallpaper_aliases (
            old_slug  TEXT PRIMARY KEY,
            old_id    INTEGER,
            wp_id     INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS imported_chat_themes (
            emoticon  TEXT PRIMARY KEY,
            pos       INTEGER NOT NULL DEFAULT 0,
            title     TEXT NOT NULL,
            settings  TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_themes (
            user_id   INTEGER NOT NULL,
            theme_id  INTEGER NOT NULL,
            installed INTEGER NOT NULL DEFAULT 0,
            date      INTEGER NOT NULL,
            PRIMARY KEY (user_id, theme_id)
        );
        """
    )


# ---------------------------------------------------------------------------
# birthday
# ---------------------------------------------------------------------------

_DAYS_IN_MONTH = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]


def validate_birthday(day: int, month: int, year: int | None) -> bool:
    """Real Telegram accepts only a real calendar date (Feb 29 is fine
    without a year or in a leap year) and a sane year."""
    if not isinstance(day, int) or not isinstance(month, int):
        return False
    if not 1 <= month <= 12:
        return False
    if not 1 <= day <= _DAYS_IN_MONTH[month - 1]:
        return False
    if year is not None:
        if not 1900 <= year <= time.gmtime().tm_year:
            return False
        leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
        if month == 2 and day == 29 and not leap:
            return False
    return True


def set_birthday(user_id: int, day: int | None, month: int | None, year: int | None) -> dict:
    conn = db.get_conn()
    conn.execute(
        "UPDATE users SET birthday_day = ?, birthday_month = ?, birthday_year = ? WHERE id = ?",
        (day, month, year, user_id),
    )
    conn.commit()
    return db.get_user(user_id)


def add_private_service_message(from_id: int, to_id: int, action_type: str, data: dict) -> dict:
    conn = db.get_conn()
    date = int(time.time())
    cur = conn.execute(
        "INSERT INTO messages (from_user_id, to_user_id, text, action_type, action_data, date) "
        "VALUES (?, ?, '', ?, ?, ?)",
        (from_id, to_id, action_type, json.dumps(data), date),
    )
    conn.commit()
    return {"id": cur.lastrowid, "date": date}


def get_birthday(user: dict) -> dict | None:
    if not user or not user.get("birthday_day") or not user.get("birthday_month"):
        return None
    return {
        "day": user["birthday_day"],
        "month": user["birthday_month"],
        "year": user.get("birthday_year"),
    }


# ---------------------------------------------------------------------------
# peer colors
# ---------------------------------------------------------------------------

def set_peer_color(user_id: int, for_profile: bool, color_id: int | None, emoji_id: int | None) -> dict:
    conn = db.get_conn()
    conn.execute("UPDATE users SET %s = NULL WHERE id = ?" % ("profile_color_collectible" if for_profile else "color_collectible"),
                 (user_id,))
    if for_profile:
        conn.execute(
            "UPDATE users SET profile_color_id = ?, profile_color_emoji_id = ? WHERE id = ?",
            (color_id, emoji_id, user_id),
        )
    else:
        conn.execute(
            "UPDATE users SET color_id = ?, color_emoji_id = ? WHERE id = ?",
            (color_id, emoji_id, user_id),
        )
    conn.commit()
    return db.get_user(user_id)


def peer_color_options(profile: bool) -> list[dict]:
    """Option descriptors for help.getPeerColors / getPeerProfileColors."""
    out = []
    if not profile:
        for i in PEER_COLOR_NAME_IDS:
            colors = _NAME_PALETTE.get(i, [0x5584BC])
            out.append({"color_id": i, "colors": colors if i >= 7 else None})
    else:
        for i in PEER_COLOR_PROFILE_IDS:
            out.append({"color_id": i, "profile": _profile_set(i)})
    return out


# ---------------------------------------------------------------------------
# chat themes (shared by everyone in the chat)
# ---------------------------------------------------------------------------

def _theme_key(kind: str, me_id: int, peer_id: int) -> tuple[str, int, int]:
    if kind == "user":
        a, b = sorted((me_id, peer_id))
        return ("user", a, b)
    return ("chat", peer_id, 0)


def get_chat_theme(kind: str, me_id: int, peer_id: int) -> str | None:
    scope, a, b = _theme_key(kind, me_id, peer_id)
    row = db.get_conn().execute(
        "SELECT emoticon FROM chat_themes WHERE scope = ? AND a = ? AND b = ?", (scope, a, b)
    ).fetchone()
    return row["emoticon"] if row else None


def set_chat_theme(kind: str, me_id: int, peer_id: int, emoticon: str | None) -> None:
    scope, a, b = _theme_key(kind, me_id, peer_id)
    conn = db.get_conn()
    if emoticon:
        conn.execute(
            "INSERT INTO chat_themes (scope, a, b, emoticon) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(scope, a, b) DO UPDATE SET emoticon = excluded.emoticon",
            (scope, a, b, emoticon),
        )
    else:
        conn.execute("DELETE FROM chat_themes WHERE scope = ? AND a = ? AND b = ?", (scope, a, b))
    conn.commit()


# ---------------------------------------------------------------------------
# chat wallpapers (per viewer)
# ---------------------------------------------------------------------------

def get_chat_wallpaper(user_id: int, kind: str, peer_id: int) -> dict | None:
    row = db.get_conn().execute(
        "SELECT wallpaper, overridden FROM chat_wallpapers WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
        (user_id, kind, peer_id),
    ).fetchone()
    if not row:
        return None
    d = json.loads(row["wallpaper"])
    d["overridden"] = bool(row["overridden"])
    return d


def set_chat_wallpaper(user_id: int, kind: str, peer_id: int, wallpaper: dict | None, overridden: bool) -> None:
    conn = db.get_conn()
    if wallpaper is None:
        conn.execute(
            "DELETE FROM chat_wallpapers WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
            (user_id, kind, peer_id),
        )
    else:
        w = {k: v for k, v in wallpaper.items() if k != "overridden"}
        conn.execute(
            "INSERT INTO chat_wallpapers (user_id, peer_kind, peer_id, wallpaper, overridden, date) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, peer_kind, peer_id) DO UPDATE SET "
            "wallpaper = excluded.wallpaper, overridden = excluded.overridden, date = excluded.date",
            (user_id, kind, peer_id, json.dumps(w), 1 if overridden else 0, int(time.time())),
        )
    conn.commit()


def clear_chat_wallpapers_for_peer(kind: str, peer_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM chat_wallpapers WHERE peer_kind = ? AND peer_id = ?", (kind, peer_id))
    conn.commit()


# ---------------------------------------------------------------------------
# wallpapers: uploaded + saved
# ---------------------------------------------------------------------------

def create_wallpaper(creator_id: int, media_id: int, pattern: bool, settings: dict | None, dark: bool = False,
                     fixed: tuple[int, int, str] | None = None) -> dict:
    """``fixed`` = (id, access_hash, slug): imported (content-addressed) wallpapers keep the same ids on re-import."""
    conn = db.get_conn()
    if fixed is not None:
        conn.execute("DELETE FROM wallpapers WHERE id = ? OR slug = ?", (fixed[0], fixed[2]))
    for _ in range(10):
        wp_id = fixed[0] if fixed else secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
        slug = fixed[2] if fixed else secrets.token_urlsafe(9).replace("-", "a").replace("_", "b")
        access_hash = fixed[1] if fixed else secrets.randbits(62)
        try:
            conn.execute(
                "INSERT INTO wallpapers (id, access_hash, slug, media_id, creator_id, pattern, dark, settings, date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (wp_id, access_hash, slug, media_id, creator_id, 1 if pattern else 0, 1 if dark else 0,
                 json.dumps(settings) if settings else None, int(time.time())),
            )
            break
        except Exception:
            continue
    else:
        raise RuntimeError("could not allocate a wallpaper id")
    conn.commit()
    return get_wallpaper(wp_id)


def get_wallpaper(wp_id: int) -> dict | None:
    row = db.get_conn().execute("SELECT * FROM wallpapers WHERE id = ?", (wp_id,)).fetchone()
    return dict(row) if row else None


def get_wallpaper_by_slug(slug: str) -> dict | None:
    row = db.get_conn().execute("SELECT * FROM wallpapers WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        # a slug / id a client cached before the chat themes were re-imported
        try:
            row = db.get_conn().execute(
                "SELECT w.* FROM wallpapers w JOIN wallpaper_aliases a ON a.wp_id = w.id WHERE a.old_slug = ?",
                (slug,)).fetchone()
        except Exception:
            row = None
    return dict(row) if row else None


def get_wallpaper_by_old_id(old_id: int) -> dict | None:
    try:
        row = db.get_conn().execute(
            "SELECT w.* FROM wallpapers w JOIN wallpaper_aliases a ON a.wp_id = w.id WHERE a.old_id = ?",
            (old_id,)).fetchone()
    except Exception:
        return None
    return dict(row) if row else None


def add_wallpaper_alias(old_slug: str, old_id: int, wp_id: int) -> None:
    conn = db.get_conn()
    conn.execute("INSERT OR REPLACE INTO wallpaper_aliases (old_slug, old_id, wp_id) VALUES (?,?,?)",
                 (old_slug, old_id, wp_id))
    conn.commit()


def save_wallpaper(user_id: int, wp_key: str, settings: dict | None, installed: bool) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO saved_wallpapers (user_id, wp_key, settings, installed, date) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, wp_key) DO UPDATE SET settings = excluded.settings, "
        "installed = MAX(installed, excluded.installed), date = excluded.date",
        (user_id, wp_key, json.dumps(settings) if settings else None, 1 if installed else 0, int(time.time())),
    )
    if installed:
        conn.execute(
            "UPDATE saved_wallpapers SET installed = 0 WHERE user_id = ? AND wp_key != ?", (user_id, wp_key)
        )
    conn.commit()


def unsave_wallpaper(user_id: int, wp_key: str) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM saved_wallpapers WHERE user_id = ? AND wp_key = ?", (user_id, wp_key))
    conn.commit()


def reset_saved_wallpapers(user_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM saved_wallpapers WHERE user_id = ?", (user_id,))
    conn.commit()


def list_saved_wallpapers(user_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM saved_wallpapers WHERE user_id = ? ORDER BY date DESC", (user_id,)
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["settings"] = json.loads(d["settings"]) if d["settings"] else None
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# cloud themes
# ---------------------------------------------------------------------------

def create_theme(creator_id: int, slug: str | None, title: str, document_id: int | None,
                 settings: list | None) -> dict | None:
    conn = db.get_conn()
    slug = slug or secrets.token_urlsafe(8).replace("-", "a").replace("_", "b")
    for _ in range(10):
        th_id = secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
        try:
            conn.execute(
                "INSERT INTO themes (id, access_hash, slug, creator_id, title, document_id, settings, date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (th_id, secrets.randbits(62), slug, creator_id, title, document_id,
                 json.dumps(settings) if settings else None, int(time.time())),
            )
            break
        except Exception:
            if get_theme_by_slug(slug) is not None:
                return None
            continue
    else:
        return None
    conn.execute(
        "INSERT OR IGNORE INTO user_themes (user_id, theme_id, installed, date) VALUES (?, ?, 0, ?)",
        (creator_id, th_id, int(time.time())),
    )
    conn.commit()
    return get_theme(th_id)


def _theme_row(row) -> dict | None:
    if not row:
        return None
    d = dict(row)
    d["settings"] = json.loads(d["settings"]) if d["settings"] else None
    return d


def get_theme(th_id: int) -> dict | None:
    return _theme_row(db.get_conn().execute("SELECT * FROM themes WHERE id = ?", (th_id,)).fetchone())


def get_theme_by_slug(slug: str) -> dict | None:
    return _theme_row(db.get_conn().execute("SELECT * FROM themes WHERE slug = ?", (slug,)).fetchone())


def update_theme(th_id: int, slug: str | None, title: str | None, document_id: int | None,
                 settings: list | None, set_settings: bool) -> dict | None:
    conn = db.get_conn()
    if slug is not None:
        conn.execute("UPDATE themes SET slug = ? WHERE id = ?", (slug, th_id))
    if title is not None:
        conn.execute("UPDATE themes SET title = ? WHERE id = ?", (title, th_id))
    if document_id is not None:
        conn.execute("UPDATE themes SET document_id = ? WHERE id = ?", (document_id, th_id))
    if set_settings:
        conn.execute("UPDATE themes SET settings = ? WHERE id = ?", (json.dumps(settings), th_id))
    conn.commit()
    return get_theme(th_id)


def user_theme_link(user_id: int, th_id: int, installed: bool | None = None) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO user_themes (user_id, theme_id, installed, date) VALUES (?, ?, 0, ?)",
        (user_id, th_id, int(time.time())),
    )
    if installed is not None:
        if installed:
            conn.execute("UPDATE user_themes SET installed = 0 WHERE user_id = ?", (user_id,))
        conn.execute(
            "UPDATE user_themes SET installed = ? WHERE user_id = ? AND theme_id = ?",
            (1 if installed else 0, user_id, th_id),
        )
        conn.execute(
            "UPDATE themes SET installs = (SELECT COUNT(*) FROM user_themes WHERE theme_id = ? AND installed = 1) "
            "WHERE id = ?", (th_id, th_id),
        )
    conn.commit()


def user_theme_unlink(user_id: int, th_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM user_themes WHERE user_id = ? AND theme_id = ?", (user_id, th_id))
    conn.commit()


def list_user_themes(user_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT t.* FROM themes t JOIN user_themes u ON u.theme_id = t.id "
        "WHERE u.user_id = ? ORDER BY u.date DESC", (user_id,)
    ).fetchall()
    return [_theme_row(r) for r in rows]


def installed_theme_id(user_id: int) -> int | None:
    row = db.get_conn().execute(
        "SELECT theme_id FROM user_themes WHERE user_id = ? AND installed = 1", (user_id,)
    ).fetchone()
    return row["theme_id"] if row else None


# ---------------------------------------------------------------------------
# hashing (Telegram-style: fold ids into a 64-bit rolling value)
# ---------------------------------------------------------------------------

def calc_hash(ids: list[int]) -> int:
    h = 0
    for i in ids:
        h ^= (h >> 21)
        h ^= (h << 35) & 0xFFFFFFFFFFFFFFFF
        h ^= (h >> 4)
        h = (h + i) & 0xFFFFFFFFFFFFFFFF
    return h - (1 << 64) if h >= (1 << 63) else h


# ---------------------------------------------------------------------------
# chat themes imported from a real Telegram (tools/import_downloaded_assets.py --only chat_themes)
# ---------------------------------------------------------------------------

def upsert_imported_chat_theme(emoticon: str, title: str, pos: int, settings: list[dict]) -> None:
    """``settings``: [{"base", "accent_color", "outbox_accent_color", "message_colors", "animated",
    "wallpaper": <descriptor, see chat_settings.wallpaper_tl>}, ...] (usually a day and a night variant)."""
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO imported_chat_themes (emoticon, pos, title, settings) VALUES (?,?,?,?) "
        "ON CONFLICT(emoticon) DO UPDATE SET pos=excluded.pos, title=excluded.title, settings=excluded.settings",
        (emoticon, pos, title, json.dumps(settings)))
    conn.commit()


def imported_chat_themes() -> list[dict]:
    """Imported chat themes in the order of the real catalogue; [] when nothing was imported."""
    try:
        rows = db.get_conn().execute("SELECT * FROM imported_chat_themes ORDER BY pos, emoticon").fetchall()
    except Exception:          # table not created yet (old database before init_tables)
        return []
    return [{"emoticon": r["emoticon"], "pos": r["pos"], "title": r["title"], "settings": json.loads(r["settings"])}
            for r in rows]
