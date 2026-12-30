"""Storage for the "profile extras": personal/suggested contact photos,
saved profile music and language-pack files.

Tables (created idempotently by `init_tables`, called from db.init_db):

  contact_photos  photos.uploadContactProfilePhoto. One row per photo:
                    kind='personal'   owner_id set it for target_id and only
                                      owner_id ever sees it (one per pair)
                    kind='suggested'  owner_id suggested it to target_id
                                      (shown in a messageActionSuggestProfilePhoto
                                      service message; target may adopt it)
  saved_music     the songs on a user's profile (account.saveMusic,
                  users.getSavedMusic): user_id, document id, position

Language packs are plain JSON files, no table (see `load_language`).
"""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path

import velkryn.db as db

KIND_PERSONAL = "personal"
KIND_SUGGESTED = "suggested"

MASK64 = 0xFFFFFFFFFFFFFFFF


def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS contact_photos (
            id        INTEGER PRIMARY KEY,
            owner_id  INTEGER NOT NULL,
            target_id INTEGER NOT NULL,
            kind      TEXT NOT NULL,
            data      BLOB NOT NULL,
            date      INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_contact_photos_personal
            ON contact_photos(owner_id, target_id) WHERE kind = 'personal';
        CREATE INDEX IF NOT EXISTS idx_contact_photos_target
            ON contact_photos(target_id, kind);

        CREATE TABLE IF NOT EXISTS saved_music (
            user_id     INTEGER NOT NULL,
            document_id INTEGER NOT NULL,
            position    INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id)
        );

        CREATE TABLE IF NOT EXISTS personal_channel (
            user_id    INTEGER PRIMARY KEY,
            channel_id INTEGER NOT NULL
        );
        """
    )


# ---------------------------------------------------------------------------
# photo ids
# ---------------------------------------------------------------------------

def new_photo_id() -> int:
    """A fresh photo id that collides with neither avatars nor contact photos
    nor uploaded media (all of them are looked up by bare id)."""
    conn = db.get_conn()
    for _ in range(20):
        pid = secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
        if conn.execute("SELECT 1 FROM user_photos WHERE id = ?", (pid,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM contact_photos WHERE id = ?", (pid,)).fetchone():
            continue
        if conn.execute("SELECT 1 FROM media_files WHERE id = ?", (pid,)).fetchone():
            continue
        return pid
    raise RuntimeError("could not allocate a photo id")


# ---------------------------------------------------------------------------
# personal photos
# ---------------------------------------------------------------------------

def get_personal_photo(owner_id: int, target_id: int) -> dict | None:
    row = db.get_conn().execute(
        "SELECT * FROM contact_photos WHERE owner_id = ? AND target_id = ? AND kind = 'personal'",
        (owner_id, target_id),
    ).fetchone()
    return dict(row) if row is not None else None


def set_personal_photo(owner_id: int, target_id: int, data: bytes) -> dict:
    """Replace (or create) the photo `owner_id` shows for `target_id`."""
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM contact_photos WHERE owner_id = ? AND target_id = ? AND kind = 'personal'",
        (owner_id, target_id),
    )
    pid = new_photo_id()
    conn.execute(
        "INSERT INTO contact_photos (id, owner_id, target_id, kind, data, date) "
        "VALUES (?, ?, ?, 'personal', ?, ?)",
        (pid, owner_id, target_id, data, int(time.time())),
    )
    conn.commit()
    return get_contact_photo(pid)


def delete_personal_photo(owner_id: int, target_id: int) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "DELETE FROM contact_photos WHERE owner_id = ? AND target_id = ? AND kind = 'personal'",
        (owner_id, target_id),
    )
    conn.commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------------------
# suggested photos
# ---------------------------------------------------------------------------

def add_suggested_photo(owner_id: int, target_id: int, data: bytes) -> dict:
    conn = db.get_conn()
    pid = new_photo_id()
    conn.execute(
        "INSERT INTO contact_photos (id, owner_id, target_id, kind, data, date) "
        "VALUES (?, ?, ?, 'suggested', ?, ?)",
        (pid, owner_id, target_id, data, int(time.time())),
    )
    conn.commit()
    return get_contact_photo(pid)


def get_contact_photo(photo_id: int) -> dict | None:
    row = db.get_conn().execute("SELECT * FROM contact_photos WHERE id = ?", (photo_id,)).fetchone()
    return dict(row) if row is not None else None


def visible_contact_photo(photo_id: int, viewer_id: int) -> dict | None:
    """A contact photo `viewer_id` may download: their own personal photo, or
    a suggestion they sent / received. Nobody else's."""
    row = get_contact_photo(photo_id)
    if row is None:
        return None
    if row["kind"] == KIND_PERSONAL:
        return row if row["owner_id"] == viewer_id else None
    return row if viewer_id in (row["owner_id"], row["target_id"]) else None


def claim_suggested_photo(user_id: int, photo_id: int) -> dict | None:
    """The target of a suggestion adopts it as their own current avatar
    (photos.updateProfilePhoto with the photo from the service message).
    Returns the updated user row, or None if `photo_id` isn't a photo that was
    suggested to `user_id`."""
    row = get_contact_photo(photo_id)
    if row is None or row["kind"] != KIND_SUGGESTED or row["target_id"] != user_id:
        return None
    if db.get_user_photo_by_id(photo_id) is None:
        return db.add_user_photo(user_id, photo_id, row["data"])
    return db.set_current_user_photo(user_id, photo_id)


def forget_user(user_id: int) -> None:
    """Drop everything a deleted/reset account left behind."""
    conn = db.get_conn()
    conn.execute("DELETE FROM contact_photos WHERE owner_id = ? OR target_id = ?", (user_id, user_id))
    conn.execute("DELETE FROM saved_music WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM personal_channel WHERE user_id = ?", (user_id,))
    conn.commit()


# ---------------------------------------------------------------------------
# personal channel (account.updatePersonalChannel)
# ---------------------------------------------------------------------------

def get_personal_channel_id(user_id: int) -> int | None:
    row = db.get_conn().execute(
        "SELECT channel_id FROM personal_channel WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row["channel_id"] if row is not None else None


def set_personal_channel(user_id: int, channel_id: int | None) -> None:
    conn = db.get_conn()
    if channel_id is None:
        conn.execute("DELETE FROM personal_channel WHERE user_id = ?", (user_id,))
    else:
        conn.execute(
            "INSERT INTO personal_channel (user_id, channel_id) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET channel_id = excluded.channel_id",
            (user_id, channel_id),
        )
    conn.commit()


# ---------------------------------------------------------------------------
# saved music
# ---------------------------------------------------------------------------

def saved_music_ids(user_id: int) -> list[int]:
    rows = db.get_conn().execute(
        "SELECT document_id FROM saved_music WHERE user_id = ? ORDER BY position ASC, document_id ASC",
        (user_id,),
    ).fetchall()
    return [r["document_id"] for r in rows]


def _write_order(user_id: int, ids: list[int]) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM saved_music WHERE user_id = ?", (user_id,))
    conn.executemany(
        "INSERT INTO saved_music (user_id, document_id, position) VALUES (?, ?, ?)",
        [(user_id, doc_id, pos) for pos, doc_id in enumerate(ids)],
    )
    conn.commit()


def save_music(user_id: int, document_id: int, after_id: int | None = None) -> None:
    """Put a song on the profile. New songs go to the top; with `after_id` the
    song is (re)placed right after that one. Saving a song that is already
    there just moves it."""
    ids = [i for i in saved_music_ids(user_id) if i != document_id]
    if after_id is not None and after_id in ids:
        ids.insert(ids.index(after_id) + 1, document_id)
    else:
        ids.insert(0, document_id)
    _write_order(user_id, ids)


def unsave_music(user_id: int, document_id: int) -> bool:
    ids = saved_music_ids(user_id)
    if document_id not in ids:
        return False
    ids.remove(document_id)
    _write_order(user_id, ids)
    return True


def telegram_hash(ids) -> int:
    """Telegram's rolling 64-bit list hash, as a signed long."""
    h = 0
    for i in ids:
        h ^= h >> 21
        h ^= (h << 35) & MASK64
        h ^= h >> 4
        h = (h + (int(i) & MASK64)) & MASK64
    return h - (1 << 64) if h >= (1 << 63) else h


# ---------------------------------------------------------------------------
# language packs
# ---------------------------------------------------------------------------
#
# A language is a JSON file  <data>/langpacks/<lang_code>.json  (optionally
# <data>/langpacks/<lang_pack>/<lang_code>.json to override it for one app):
#
#   {"version": 3, "name": "Russian", "native_name": "Русский",
#    "plural_code": "ru", "rtl": false, "beta": false, "official": false,
#    "base_lang_code": "en",
#    "strings": {"key": "value",
#                "plural_key": {"one": "...", "few": "...", "many": "...", "other": "..."}}}
#
# Without any file the built-in languages below are served with no strings,
# which every client handles by falling back to its own bundled texts.

BUILTIN_LANGUAGES = {
    "grz": {"name": "Gramz", "native_name": "Le Gramz", "plural_code": "en"},
    "en": {"name": "English", "native_name": "English", "plural_code": "en", "official": True},
}

PLURAL_FORMS = ("zero", "one", "two", "few", "many", "other")


def lang_dir() -> Path:
    return db.DB_PATH.parent / "langpacks"


def _safe_part(s: str) -> str | None:
    s = (s or "").strip()
    if not s or len(s) > 32:
        return None
    if not all(c.isalnum() or c in "-_" for c in s):
        return None
    return s


def _read_json(path: Path) -> dict | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def list_languages(lang_pack: str) -> list[dict]:
    """Every language available for a pack: the built-in ones plus <langpacks>/[<pack>/]<code>.json files."""
    codes = list(BUILTIN_LANGUAGES)
    pack = _safe_part(lang_pack)
    dirs = [lang_dir()] + ([lang_dir() / pack] if pack else [])
    for d in dirs:
        try:
            codes += [f.stem for f in sorted(d.glob("*.json"))]
        except OSError:
            pass
    out, seen = [], set()
    for c in codes:
        if c in seen:
            continue
        seen.add(c)
        lang = load_language(lang_pack, c)
        if lang is not None:
            out.append(lang)
    return out


def load_language(lang_pack: str, lang_code: str) -> dict | None:
    """Normalized language description, or None if the code is unknown.

    {"lang_code", "name", "native_name", "plural_code", "official", "rtl",
     "beta", "base_lang_code", "version", "strings": {key: str | {form: str}}}
    """
    code = _safe_part(lang_code)
    if code is None:
        return None
    pack = _safe_part(lang_pack)
    raw = None
    candidates = []
    if pack:
        candidates.append(lang_dir() / pack / f"{code}.json")
    candidates.append(lang_dir() / f"{code}.json")
    for path in candidates:
        raw = _read_json(path)
        if raw is not None:
            break
    builtin = BUILTIN_LANGUAGES.get(code)
    if raw is None and builtin is None:
        return None
    raw = raw or {}
    base = builtin or {}
    strings = {}
    for key, value in (raw.get("strings") or {}).items():
        if isinstance(value, str):
            strings[str(key)] = value
        elif isinstance(value, dict) and isinstance(value.get("other"), str):
            strings[str(key)] = {
                form: str(value[form]) for form in PLURAL_FORMS if isinstance(value.get(form), str)
            }
    try:
        version = max(1, int(raw.get("version", 1)))
    except (TypeError, ValueError):
        version = 1
    return {
        "lang_code": code,
        "name": str(raw.get("name") or base.get("name") or code),
        "native_name": str(raw.get("native_name") or base.get("native_name") or code),
        "plural_code": str(raw.get("plural_code") or base.get("plural_code") or "en"),
        "official": bool(raw.get("official", base.get("official", False))),
        "rtl": bool(raw.get("rtl", False)),
        "beta": bool(raw.get("beta", False)),
        "base_lang_code": (str(raw["base_lang_code"]) if raw.get("base_lang_code") else None),
        "version": version,
        "strings": strings,
    }
