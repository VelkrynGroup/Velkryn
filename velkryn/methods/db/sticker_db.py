"""Sticker system: storage layer (sqlite).

Everything sticker-related that lives in the database - sticker sets and
their items, per-user installed sets / recent / faved stickers, saved GIFs,
featured sets, "stickers attached to a photo/video" - plus the pure helpers
around it (Telegram's list-hash algorithm, emoji splitting, sticker file
sniffing/validation, DocumentAttribute normalisation).

The sticker *files* themselves are ordinary rows of `media_files` (kind
'document', see db.add_media_file): a sticker is just a document whose
attributes carry `documentAttributeSticker` (or `documentAttributeCustomEmoji`
for custom-emoji packs). A sticker set is a named, ordered list of such
documents. The RPC layer is in `velkryn/methods/messages/stickers.py`.

Model (mirrors real Telegram):
  * sticker_sets        one row per set; `kind` = 'stickers' | 'masks' | 'emojis'
  * sticker_set_items   ordered members (a document belongs to at most ONE set)
  * user_sticker_sets   a user's installed sets: order (position) + archived flag
  * recent_stickers / faved_stickers / saved_gifs   per-user lists
  * featured_read       featured sets the user already saw (-> `unread`)
  * media_attached_stickers   stickers attached to a photo/video upload
"""
from __future__ import annotations

import json
import secrets
import re
import time
import unicodedata
import zlib

import velkryn.db as db

KIND_STICKERS = "stickers"
KIND_MASKS = "masks"
KIND_EMOJIS = "emojis"
KINDS = (KIND_STICKERS, KIND_MASKS, KIND_EMOJIS)

# Limits (same numbers real Telegram enforces / advertises in help.getConfig).
MAX_STICKERS_PER_SET = 120
MAX_EMOJIS_PER_SET = 200
MAX_INSTALLED_SETS = 200
MAX_RECENT_STICKERS = 200
MAX_FAVED_STICKERS = 5
MAX_SAVED_GIFS = 100
MAX_SET_TITLE = 64
MAX_SHORT_NAME = 64

STICKER_MIMES = ("image/webp", "image/png", "application/x-tgsticker", "video/webm")
_MAX_FILE_SIZE = {
    "image/webp": 512 * 1024,
    "image/png": 512 * 1024,
    "application/x-tgsticker": 64 * 1024,
    "video/webm": 256 * 1024,
}
_EXT = {
    "image/webp": "webp",
    "image/png": "png",
    "application/x-tgsticker": "tgs",
    "video/webm": "webm",
}


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    """Create the sticker tables (idempotent) - called from db.init_db()."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sticker_sets (
            id                 INTEGER PRIMARY KEY,
            access_hash        INTEGER NOT NULL,
            short_name         TEXT NOT NULL UNIQUE COLLATE NOCASE,
            title              TEXT NOT NULL,
            owner_id           INTEGER,
            kind               TEXT NOT NULL DEFAULT 'stickers',
            official           INTEGER NOT NULL DEFAULT 0,
            featured           INTEGER NOT NULL DEFAULT 0,
            featured_pos       INTEGER NOT NULL DEFAULT 0,
            text_color         INTEGER NOT NULL DEFAULT 0,
            thumb_document_id  INTEGER,
            version            INTEGER NOT NULL DEFAULT 1,
            date               INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sticker_set_items (
            set_id       INTEGER NOT NULL,
            document_id  INTEGER NOT NULL,
            position     INTEGER NOT NULL,
            emoji        TEXT NOT NULL DEFAULT '',
            keywords     TEXT NOT NULL DEFAULT '',
            mask_coords  TEXT,
            PRIMARY KEY (set_id, document_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_sticker_items_doc
            ON sticker_set_items(document_id);
        CREATE INDEX IF NOT EXISTS idx_sticker_items_set
            ON sticker_set_items(set_id, position);
        CREATE INDEX IF NOT EXISTS idx_sticker_sets_owner
            ON sticker_sets(owner_id);

        CREATE TABLE IF NOT EXISTS system_sticker_sets (
            key     TEXT PRIMARY KEY,
            set_id  INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_sticker_sets (
            user_id         INTEGER NOT NULL,
            set_id          INTEGER NOT NULL,
            position        INTEGER NOT NULL DEFAULT 0,
            installed_date  INTEGER NOT NULL,
            archived        INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (user_id, set_id)
        );
        CREATE INDEX IF NOT EXISTS idx_user_sticker_sets_set
            ON user_sticker_sets(set_id);

        CREATE TABLE IF NOT EXISTS recent_stickers (
            user_id      INTEGER NOT NULL,
            document_id  INTEGER NOT NULL,
            attached     INTEGER NOT NULL DEFAULT 0,
            date         INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id, attached)
        );
        CREATE TABLE IF NOT EXISTS faved_stickers (
            user_id      INTEGER NOT NULL,
            document_id  INTEGER NOT NULL,
            date         INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id)
        );
        CREATE TABLE IF NOT EXISTS saved_gifs (
            user_id      INTEGER NOT NULL,
            document_id  INTEGER NOT NULL,
            date         INTEGER NOT NULL,
            PRIMARY KEY (user_id, document_id)
        );
        CREATE TABLE IF NOT EXISTS featured_read (
            user_id  INTEGER NOT NULL,
            set_id   INTEGER NOT NULL,
            PRIMARY KEY (user_id, set_id)
        );
        CREATE TABLE IF NOT EXISTS media_attached_stickers (
            media_id     INTEGER NOT NULL,
            document_id  INTEGER NOT NULL,
            position     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (media_id, document_id)
        );
        """
    )
    # A group/supergroup can pick a sticker set (channels.setStickers) and a
    # custom-emoji set (channels.setEmojiStickers) for its members.
    db._ensure_columns(
        conn,
        "chats",
        {
            "stickerset_id": "INTEGER",
            "emoji_stickerset_id": "INTEGER",
        },
    )
    conn.commit()


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------

def calc_hash(ids) -> int:
    """Telegram's list hash (the `hash:long` of getAllStickers,
    getRecentStickers, getFavedStickers, ...): a 64-bit xorshift-style
    accumulator over the element ids, returned as a signed int64."""
    mask = (1 << 64) - 1
    h = 0
    for i in ids:
        h ^= h >> 21
        h ^= (h << 35) & mask
        h ^= h >> 4
        h = (h + int(i)) & mask
    return h - (1 << 64) if h >= (1 << 63) else h


def set_hash(row: dict) -> int:
    """The int32 `stickerSet.hash` - changes whenever the set changes."""
    return zlib.crc32(f"{row['id']}:{row['version']}".encode()) & 0x7FFFFFFF


def normalize_emoji(s: str) -> str:
    """Strip variation selectors so \u2764 and \u2764\ufe0f compare equal."""
    return (s or "").replace("\ufe0f", "").replace("\ufe0e", "").strip()


def split_emojis(s: str) -> list[str]:
    """Split a string of emoji into individual emoji (approximate grapheme
    clustering: ZWJ sequences, skin tones, variation selectors, keycaps,
    flags and tag sequences stay together)."""
    out: list[str] = []
    cur = ""
    i = 0
    chars = list(s or "")
    n = len(chars)
    while i < n:
        c = chars[i]
        o = ord(c)
        if c.isspace() or c == ",":
            if cur:
                out.append(cur)
                cur = ""
            i += 1
            continue
        # regional indicator pair = flag
        if 0x1F1E6 <= o <= 0x1F1FF and i + 1 < n and 0x1F1E6 <= ord(chars[i + 1]) <= 0x1F1FF:
            if cur:
                out.append(cur)
            cur = c + chars[i + 1]
            i += 2
            continue
        joiner_or_modifier = (
            o in (0xFE0F, 0xFE0E, 0x200D, 0x20E3)
            or 0x1F3FB <= o <= 0x1F3FF
            or 0xE0020 <= o <= 0xE007F
        )
        if joiner_or_modifier and cur:
            cur += c
            i += 1
            # after a ZWJ the next char belongs to the same emoji
            if o == 0x200D and i < n:
                cur += chars[i]
                i += 1
            continue
        if cur:
            out.append(cur)
        cur = c
        i += 1
    if cur:
        out.append(cur)
    return out


def looks_like_emoji(s: str) -> bool:
    s = (s or "").strip()
    return bool(s) and not s.isascii() and len(s) <= 64


def valid_short_name(name: str) -> bool:
    """Telegram's rule: 1-64 chars, latin letters/digits/underscore, starts
    with a letter, no double underscore, doesn't end with an underscore."""
    if not name or len(name) > MAX_SHORT_NAME:
        return False
    if not (name[0].isascii() and name[0].isalpha()):
        return False
    if any(not (c.isascii() and (c.isalnum() or c == "_")) for c in name):
        return False
    if "__" in name or name.endswith("_"):
        return False
    return True


def suggest_short_name(title: str) -> str:
    base = unicodedata.normalize("NFKD", title or "")
    base = "".join(c if (c.isascii() and c.isalnum()) else "_" for c in base)
    while "__" in base:
        base = base.replace("__", "_")
    base = base.strip("_")
    if not base or not base[0].isalpha():
        base = "pack_" + base if base else "pack"
    base = base[:MAX_SHORT_NAME - 6].rstrip("_") or "pack"
    candidate = base
    n = 1
    while get_set_by_short_name(candidate) is not None:
        n += 1
        candidate = f"{base}_{n}"
    return candidate


def sniff_sticker_mime(data: bytes, declared: str | None = None) -> str | None:
    """Real mime of a sticker file judged by its magic bytes (the declared
    one is only trusted when it agrees). None = not a sticker format."""
    head = data[:16]
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if head[:2] == b"\x1f\x8b":
        return "application/x-tgsticker"  # gzip-compressed Lottie
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    return None


def image_dimensions(data: bytes) -> tuple[int, int]:
    """(w, h) of a PNG / WEBP / GIF / JPEG, (0, 0) if unknown."""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8 ":
                return (
                    int.from_bytes(data[26:28], "little") & 0x3FFF,
                    int.from_bytes(data[28:30], "little") & 0x3FFF,
                )
            if kind == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if kind == b"VP8X":
                return (
                    int.from_bytes(data[24:27], "little") + 1,
                    int.from_bytes(data[27:30], "little") + 1,
                )
        if data.startswith((b"GIF87a", b"GIF89a")):
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    except Exception:
        pass
    return 0, 0


def input_set_dict(row: dict) -> dict:
    return {"_": "inputStickerSetID", "id": row["id"], "access_hash": row["access_hash"]}


def sticker_attributes(
    base_attrs: list[dict] | None,
    set_row: dict,
    emoji: str,
    mask_coords: dict | None,
    mime: str,
    w: int,
    h: int,
) -> list[dict]:
    """Full DocumentAttribute list (plain dicts) for a document that is a
    member of `set_row`: whatever the uploader sent, minus any stale
    sticker/custom-emoji attribute, plus a fresh one pointing at the set,
    plus the size/filename/video attributes real clients expect."""
    keep = [
        a for a in (base_attrs or [])
        if a.get("_") not in ("documentAttributeSticker", "documentAttributeCustomEmoji")
    ]
    names = {a.get("_") for a in keep}
    default_side = 100 if set_row["kind"] == KIND_EMOJIS else 512
    if mime == "video/webm":
        if "documentAttributeVideo" not in names:
            keep.append({
                "_": "documentAttributeVideo", "round_message": False,
                "supports_streaming": False, "nosound": True,
                "duration": 3.0, "w": w or default_side, "h": h or default_side,
            })
    elif "documentAttributeImageSize" not in names:
        keep.append({
            "_": "documentAttributeImageSize",
            "w": w or default_side, "h": h or default_side,
        })
    if "documentAttributeFilename" not in names:
        keep.append({"_": "documentAttributeFilename", "file_name": f"sticker.{_EXT.get(mime, 'bin')}"})
    if set_row["kind"] == KIND_EMOJIS:
        keep.append({
            "_": "documentAttributeCustomEmoji", "free": True,
            "text_color": bool(set_row.get("text_color")),
            "alt": emoji or "\u2b50", "stickerset": input_set_dict(set_row),
        })
    else:
        sticker = {
            "_": "documentAttributeSticker",
            "mask": set_row["kind"] == KIND_MASKS,
            "alt": emoji or "",
            "stickerset": (
                {"_": "inputStickerSetEmpty"} if set_row["id"] in system_set_ids() else input_set_dict(set_row)
            ),
            "mask_coords": None,
        }
        if set_row["kind"] == KIND_MASKS and mask_coords:
            sticker["mask_coords"] = {"_": "maskCoords", **mask_coords}
        keep.append(sticker)
    # real Telegram order: ImageSize/Video, Sticker/CustomEmoji, Filename last
    order = {"documentAttributeImageSize": 0, "documentAttributeVideo": 0,
             "documentAttributeSticker": 1, "documentAttributeCustomEmoji": 1}
    keep.sort(key=lambda a: order.get(a.get("_"), 2))
    return keep


def find_sticker_attr(attrs: list[dict] | None) -> dict | None:
    for a in attrs or []:
        if a.get("_") in ("documentAttributeSticker", "documentAttributeCustomEmoji"):
            return a
    return None


# --------------------------------------------------------------------------
# sets
# --------------------------------------------------------------------------

def _row(r) -> dict | None:
    return dict(r) if r is not None else None


def get_set_by_id(set_id: int) -> dict | None:
    return _row(db.get_conn().execute("SELECT * FROM sticker_sets WHERE id = ?", (set_id,)).fetchone())


def set_system_set(key: str, set_id: int) -> None:
    """Remember which imported set answers a built-in InputStickerSet constructor
    (inputStickerSetAnimatedEmoji, inputStickerSetDice:<emoji>, ...)."""
    conn = db.get_conn()
    conn.execute("INSERT INTO system_sticker_sets (key, set_id) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET set_id = excluded.set_id", (key, set_id))
    conn.commit()


def get_system_set(key: str) -> dict | None:
    try:
        r = db.get_conn().execute(
            "SELECT s.* FROM system_sticker_sets m JOIN sticker_sets s ON s.id = m.set_id WHERE m.key = ?",
            (key,)).fetchone()
    except Exception:       # table not created yet (old database)
        return None
    return _row(r)


def get_set_by_short_name(short_name: str) -> dict | None:
    return _row(db.get_conn().execute(
        "SELECT * FROM sticker_sets WHERE short_name = ? COLLATE NOCASE", (short_name or "",)
    ).fetchone())


def set_count(set_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM sticker_set_items WHERE set_id = ?", (set_id,)
    ).fetchone()["c"]


def dice_frame_problem(info: dict) -> str | None:
    """None if the document is a usable game frame, else why not.  The Android client does NOT validate frames: it
    un-gzips a file only when mime_type is exactly application/x-tgsticker, then hands the text straight to the native
    rlottie parser - a wrong mime, a truncated gzip or a non-Lottie payload crashes the app natively (no Java log)."""
    import gzip, json
    if (info.get("mime_type") or "") != "application/x-tgsticker":
        return f"mime {info.get('mime_type')!r} (need application/x-tgsticker)"
    data = db.get_media_data(info["id"])
    if not data:
        return "empty file"
    if len(data) != (info.get("size") or 0):
        return f"size in db {info.get('size')} != real {len(data)}"
    try:
        doc = json.loads(gzip.decompress(data))
    except Exception as e:
        return f"not a gzip-ed JSON: {e}"
    if not isinstance(doc, dict) or not doc.get("layers") or not all(k in doc for k in ("ip", "op", "fr", "w", "h")):
        return "gzip-ed JSON is not a Lottie animation"
    return None


def dice_frame_count(set_id: int) -> int:
    """Frames of a game set that REALLY reach the client: items whose document exists in the media store as a document
    (messages.getStickerSet drops the rest).  The client indexes the frames by the outcome value, so counting rows of
    sticker_set_items alone (set_count) lets a short / broken set through and the Android client crashes."""
    n = 0
    try:
        for it in get_items(set_id):
            info = db.get_media_file(it["document_id"])
            if info is not None and info.get("kind") == "document" and dice_frame_problem(info) is None:
                n += 1
    except Exception:
        return 0
    return n


def get_items(set_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM sticker_set_items WHERE set_id = ? ORDER BY position ASC, document_id ASC",
        (set_id,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["mask_coords"] = json.loads(d["mask_coords"]) if d["mask_coords"] else None
        out.append(d)
    return out


def get_item(document_id: int) -> dict | None:
    r = db.get_conn().execute(
        "SELECT * FROM sticker_set_items WHERE document_id = ?", (document_id,)
    ).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["mask_coords"] = json.loads(d["mask_coords"]) if d["mask_coords"] else None
    return d


def get_set_for_document(document_id: int) -> dict | None:
    r = db.get_conn().execute(
        "SELECT s.* FROM sticker_sets s JOIN sticker_set_items i ON i.set_id = s.id "
        "WHERE i.document_id = ?", (document_id,)
    ).fetchone()
    return _row(r)


def _touch(set_id: int) -> None:
    db.get_conn().execute("UPDATE sticker_sets SET version = version + 1 WHERE id = ?", (set_id,))


def _renumber_items(set_id: int) -> None:
    conn = db.get_conn()
    ids = [r["document_id"] for r in conn.execute(
        "SELECT document_id FROM sticker_set_items WHERE set_id = ? ORDER BY position ASC, document_id ASC",
        (set_id,),
    )]
    for pos, doc_id in enumerate(ids):
        conn.execute(
            "UPDATE sticker_set_items SET position = ? WHERE set_id = ? AND document_id = ?",
            (pos, set_id, doc_id),
        )


def _apply_document_attributes(set_row: dict, item: dict) -> None:
    """(Re)write the stored DocumentAttribute list of a set member so that
    it points at its set - see sticker_attributes()."""
    info = db.get_media_file(item["document_id"])
    if info is None:
        return
    w, h = info.get("w") or 0, info.get("h") or 0
    # `emoji` may hold several emoji (all the aliases of a sticker, e.g. animated emoji); the attribute's alt is ONE
    _alt = (split_emojis(item.get("emoji") or "") or [""])[0]
    attrs = sticker_attributes(
        info.get("attributes"), set_row, _alt,
        item.get("mask_coords"), info["mime_type"], w, h,
    )
    conn = db.get_conn()
    conn.execute(
        "UPDATE media_files SET attributes = ?, w = ?, h = ? WHERE id = ?",
        (json.dumps(attrs), max(w, 0) or (100 if set_row["kind"] == KIND_EMOJIS else 512),
         max(h, 0) or (100 if set_row["kind"] == KIND_EMOJIS else 512), item["document_id"]),
    )


def resolve_document_attributes(
    document_id: int, attrs: list[dict] | None, mime: str | None = None, w: int = 0, h: int = 0,
) -> list[dict] | None:
    """Attributes to report for a document: if it currently belongs to a
    set, the sticker attribute always reflects the set as it is *now*
    (rename, re-emoji, new access hash...). Membership in a set decides - NOT
    the stored attributes: files imported from disk (tools/import_downloaded_assets.py)
    only carry a filename attribute and used to reach clients as plain files.
    Documents that no longer belong to a set (removed / set deleted) keep
    whatever was stored - exactly like real Telegram, where old stickers in
    chat history keep pointing at a set that can't be opened any more."""
    item = get_item(document_id)
    if item is None:
        return attrs
    set_row = get_set_by_id(item["set_id"])
    if set_row is None:
        return attrs
    if mime is None:
        for a in attrs or []:
            if a.get("_") == "documentAttributeVideo":
                mime = "video/webm"
    return sticker_attributes(
        attrs, set_row, item.get("emoji") or "", item.get("mask_coords"),
        mime or "image/webp", w, h,
    )


def is_sticker_document(info: dict | None) -> bool:
    """True for a real sticker / custom emoji document (member of a set or carrying a sticker attribute)."""
    if not info:
        return False
    return find_sticker_attr(info.get("attributes")) is not None or get_item(info["id"]) is not None


_SYS_CACHE: dict = {"t": 0.0, "ids": set()}
_DICE_NAME_RE = re.compile(r"dice|football|soccer|basketball|bowling|slot|dart|target", re.I)


def system_set_ids() -> set[int]:
    """Ids of the built-in / game sets (dice frames, animated emoji, ...). Clients load them
    BY NAME (inputStickerSetDice etc.); they must never show up in search / suggestions /
    the user's own lists, and their stickers must not open as a regular pack.
    Two imported sets can share one system key (football1/football2), so besides the
    registered keys every official set and every set named like a dice game is hidden."""
    now = time.time()
    if now - _SYS_CACHE["t"] < 3:
        return _SYS_CACHE["ids"]
    out: set[int] = set()
    try:
        conn = db.get_conn()
        out |= {r["set_id"] for r in conn.execute("SELECT set_id FROM system_sticker_sets")}
        for r in conn.execute("SELECT id, official, owner_id, short_name, title FROM sticker_sets"):
            if r["official"] or (
                r["owner_id"] is None and _DICE_NAME_RE.search(f"{r['short_name']} {r['title']}")
            ):
                out.add(r["id"])
    except Exception:
        pass
    _SYS_CACHE.update(t=now, ids=out)
    return out


DICE_EMOJIS = ("\U0001F3B2", "\U0001F3AF", "\U0001F3C0", "\u26bd", "\U0001F3B3", "\U0001F3B0")
# emoji -> words that identify its downloaded set by name (used when the key was never registered)
_DICE_HINTS = {
    "\U0001F3B2": ("dice_die", "die", "dice"),
    "\U0001F3AF": ("target", "dart"),
    "\U0001F3C0": ("basketball",),
    "\u26bd": ("football", "soccer"),
    "\U0001F3B3": ("bowling",),
    "\U0001F3B0": ("slot",),
}
_DICE_CACHE: dict = {"t": 0.0, "ids": set()}


def dice_key(emoticon: str) -> str:
    return "inputStickerSetDice:" + (emoticon or "")


def dice_set_ids() -> set[int]:
    """Ids of the sets that hold the frames of the emoji games (dice, darts, football, ...).
    Their stickers are outcomes of a game: they may only be shown inside a messageMediaDice
    (the client loads them by inputStickerSetDice), never offered / sent as ordinary stickers."""
    now = time.time()
    if now - _DICE_CACHE["t"] < 3:
        return _DICE_CACHE["ids"]
    out: set[int] = set()
    try:
        conn = db.get_conn()
        out |= {r["set_id"] for r in conn.execute(
            "SELECT set_id FROM system_sticker_sets WHERE key LIKE 'inputStickerSetDice:%'")}
        for r in conn.execute("SELECT id, owner_id, short_name, title FROM sticker_sets WHERE owner_id IS NULL"):
            if _DICE_NAME_RE.search(f"{r['short_name']} {r['title']}"):
                out.add(r["id"])
    except Exception:
        pass
    _DICE_CACHE.update(t=now, ids=out)
    return out


def is_dice_document(document_id: int) -> bool:
    """True if the document is a frame of an emoji game (see dice_set_ids)."""
    try:
        r = db.get_conn().execute(
            "SELECT set_id FROM sticker_set_items WHERE document_id = ?", (document_id,)).fetchone()
    except Exception:
        return False
    return r is not None and r["set_id"] in dice_set_ids()


# Minimum frames the Android client indexes per game (frame 0 = idle, then one per outcome; the slot machine reads
# frames up to index 20 WITHOUT a bounds check -> IndexOutOfBounds = silent app crash on a short set).
_DICE_MIN_FRAMES = {
    "\U0001F3B2": 7, "\U0001F3AF": 7, "\U0001F3B3": 7,
    "\U0001F3C0": 6, "\u26bd": 6, "\U0001F3B0": 21,
}


def dice_min_frames(emoticon: str) -> int:
    return _DICE_MIN_FRAMES.get(normalize_emoji(emoticon or ""), 7)


def dice_ready_set(emoticon: str) -> dict | None:
    """The set of an emoji game ONLY if it is complete enough for the clients, else None."""
    row = get_dice_set(emoticon)
    if row is None or dice_frame_count(row["id"]) < dice_min_frames(emoticon):
        return None
    return row


def get_dice_set(emoticon: str) -> dict | None:
    """Set of an emoji game: the exact spelling first (with / without U+FE0F - football1 / football2 are two
    different sets), then the other spellings, then a set found by its name (and remembered)."""
    base = normalize_emoji(emoticon)
    for key in (emoticon, base, base + "\ufe0f"):
        row = get_system_set(dice_key(key))
        if row is not None:
            return row
    hints = _DICE_HINTS.get(base)
    if not hints:
        return None
    try:
        rows = [dict(r) for r in db.get_conn().execute(
            "SELECT * FROM sticker_sets WHERE owner_id IS NULL ORDER BY id ASC")]
    except Exception:
        return None
    def _only_this_emoji(r) -> bool:
        its = get_items(r["id"])
        return len(its) >= 2 and all(normalize_emoji(i["emoji"]) == base for i in its)
    found = [r for r in rows if any(h in f"{r['short_name']} {r['title']}".lower() for h in hints)
             and _only_this_emoji(r)]
    if not found:
        return None
    row = found[-1] if (emoticon.endswith("\ufe0f") and len(found) > 1) else found[0]
    set_system_set(dice_key(base), row["id"])
    _DICE_CACHE["t"] = 0.0
    _SYS_CACHE["t"] = 0.0
    return row


def create_set(
    owner_id: int | None,
    title: str,
    short_name: str,
    kind: str,
    items: list[dict],
    thumb_document_id: int | None = None,
    text_color: bool = False,
    official: bool = False,
    featured: bool = False,
) -> dict:
    """Create a set from `items` = [{document_id, emoji, keywords, mask_coords}].
    Validation is the caller's job (RPC layer / importer)."""
    conn = db.get_conn()
    now = int(time.time())
    for _ in range(10):
        set_id = secrets.randbelow(2 ** 62 - 2 ** 40) + 2 ** 40
        access_hash = secrets.randbits(62)
        try:
            conn.execute(
                "INSERT INTO sticker_sets (id, access_hash, short_name, title, owner_id, kind, "
                "official, featured, featured_pos, text_color, thumb_document_id, version, date) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    set_id, access_hash, short_name, title, owner_id, kind,
                    int(official), int(featured), now if featured else 0,
                    int(text_color), thumb_document_id, now,
                ),
            )
            break
        except db.sqlite3.IntegrityError:
            if get_set_by_short_name(short_name) is not None:
                raise
            continue
    else:
        raise RuntimeError("could not allocate a sticker set id")
    row = get_set_by_id(set_id)
    for pos, it in enumerate(items):
        _insert_item(row, it, pos)
    conn.commit()
    return get_set_by_id(set_id)


def _insert_item(set_row: dict, it: dict, position: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO sticker_set_items (set_id, document_id, position, emoji, keywords, mask_coords) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            set_row["id"], it["document_id"], position, it.get("emoji") or "",
            it.get("keywords") or "",
            json.dumps(it["mask_coords"]) if it.get("mask_coords") else None,
        ),
    )
    _apply_document_attributes(set_row, {**it, "mask_coords": it.get("mask_coords")})


def add_item(set_id: int, it: dict, position: int | None = None) -> dict:
    conn = db.get_conn()
    set_row = get_set_by_id(set_id)
    n = set_count(set_id)
    pos = n if position is None else max(0, min(position, n))
    conn.execute(
        "UPDATE sticker_set_items SET position = position + 1 WHERE set_id = ? AND position >= ?",
        (set_id, pos),
    )
    _insert_item(set_row, it, pos)
    _renumber_items(set_id)
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def remove_item(document_id: int) -> dict | None:
    """Remove a sticker from its set (the document itself stays - messages
    that already contain it keep working). Returns the updated set."""
    item = get_item(document_id)
    if item is None:
        return None
    conn = db.get_conn()
    conn.execute("DELETE FROM sticker_set_items WHERE document_id = ?", (document_id,))
    conn.execute(
        "UPDATE sticker_sets SET thumb_document_id = NULL WHERE id = ? AND thumb_document_id = ?",
        (item["set_id"], document_id),
    )
    _renumber_items(item["set_id"])
    _touch(item["set_id"])
    conn.commit()
    return get_set_by_id(item["set_id"])


def move_item(document_id: int, position: int) -> dict | None:
    item = get_item(document_id)
    if item is None:
        return None
    conn = db.get_conn()
    set_id = item["set_id"]
    ids = [r["document_id"] for r in conn.execute(
        "SELECT document_id FROM sticker_set_items WHERE set_id = ? ORDER BY position ASC, document_id ASC",
        (set_id,),
    )]
    ids.remove(document_id)
    ids.insert(max(0, min(position, len(ids))), document_id)
    for pos, d in enumerate(ids):
        conn.execute(
            "UPDATE sticker_set_items SET position = ? WHERE set_id = ? AND document_id = ?",
            (pos, set_id, d),
        )
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def update_item(document_id: int, emoji=None, keywords=None, mask_coords="__keep__") -> dict | None:
    item = get_item(document_id)
    if item is None:
        return None
    conn = db.get_conn()
    if emoji is not None:
        item["emoji"] = emoji
    if keywords is not None:
        item["keywords"] = keywords
    if mask_coords != "__keep__":
        item["mask_coords"] = mask_coords
    conn.execute(
        "UPDATE sticker_set_items SET emoji = ?, keywords = ?, mask_coords = ? "
        "WHERE document_id = ?",
        (
            item["emoji"], item["keywords"],
            json.dumps(item["mask_coords"]) if item["mask_coords"] else None, document_id,
        ),
    )
    set_row = get_set_by_id(item["set_id"])
    _apply_document_attributes(set_row, item)
    _touch(item["set_id"])
    conn.commit()
    return get_set_by_id(item["set_id"])


def replace_item(old_document_id: int, new_item: dict) -> dict | None:
    old = get_item(old_document_id)
    if old is None:
        return None
    conn = db.get_conn()
    set_id = old["set_id"]
    conn.execute("DELETE FROM sticker_set_items WHERE document_id = ?", (old_document_id,))
    conn.execute(
        "UPDATE sticker_sets SET thumb_document_id = NULL WHERE id = ? AND thumb_document_id = ?",
        (set_id, old_document_id),
    )
    set_row = get_set_by_id(set_id)
    _insert_item(set_row, new_item, old["position"])
    _renumber_items(set_id)
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def rename_set(set_id: int, title: str) -> dict:
    conn = db.get_conn()
    conn.execute("UPDATE sticker_sets SET title = ? WHERE id = ?", (title, set_id))
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def set_thumb(set_id: int, thumb_document_id: int | None) -> dict:
    conn = db.get_conn()
    conn.execute(
        "UPDATE sticker_sets SET thumb_document_id = ? WHERE id = ?", (thumb_document_id, set_id)
    )
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def set_featured(set_id: int, featured: bool) -> dict:
    conn = db.get_conn()
    conn.execute(
        "UPDATE sticker_sets SET featured = ?, featured_pos = ? WHERE id = ?",
        (int(featured), int(time.time()) if featured else 0, set_id),
    )
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def set_official(set_id: int, official: bool) -> dict:
    conn = db.get_conn()
    conn.execute("UPDATE sticker_sets SET official = ? WHERE id = ?", (int(official), set_id))
    _touch(set_id)
    conn.commit()
    return get_set_by_id(set_id)


def delete_set(set_id: int) -> list[int]:
    """Delete a set. Returns the ids of users who had it installed (so the
    RPC layer can tell their other sessions). Member documents stay in
    media_files: they may still be referenced by messages."""
    conn = db.get_conn()
    installers = installer_ids(set_id)
    conn.execute("DELETE FROM sticker_set_items WHERE set_id = ?", (set_id,))
    conn.execute("DELETE FROM user_sticker_sets WHERE set_id = ?", (set_id,))
    conn.execute("DELETE FROM featured_read WHERE set_id = ?", (set_id,))
    conn.execute(
        "UPDATE chats SET stickerset_id = NULL, version = version + 1 WHERE stickerset_id = ?", (set_id,)
    )
    conn.execute(
        "UPDATE chats SET emoji_stickerset_id = NULL, version = version + 1 WHERE emoji_stickerset_id = ?",
        (set_id,),
    )
    conn.execute("DELETE FROM sticker_sets WHERE id = ?", (set_id,))
    conn.commit()
    return installers


def installer_ids(set_id: int) -> list[int]:
    return [r["user_id"] for r in db.get_conn().execute(
        "SELECT user_id FROM user_sticker_sets WHERE set_id = ?", (set_id,)
    )]


def chats_using_set(set_id: int) -> list[int]:
    return [r["id"] for r in db.get_conn().execute(
        "SELECT id FROM chats WHERE stickerset_id = ? OR emoji_stickerset_id = ?", (set_id, set_id)
    )]


def documents_in_set(set_id: int) -> list[dict]:
    """media_files info rows of the set's members, in set order."""
    out = []
    for it in get_items(set_id):
        info = db.get_media_file(it["document_id"])
        if info is not None:
            out.append(info)
    return out


def cover_document_ids(set_id: int, limit: int = 5) -> list[int]:
    return [r["document_id"] for r in db.get_conn().execute(
        "SELECT document_id FROM sticker_set_items WHERE set_id = ? ORDER BY position ASC LIMIT ?",
        (set_id, limit),
    )]


def thumb_document_id_for(set_row: dict) -> int | None:
    """Document whose bytes serve as the set's icon: the explicit one, else
    the first sticker (what every client falls back to too)."""
    if set_row.get("thumb_document_id"):
        return set_row["thumb_document_id"]
    ids = cover_document_ids(set_row["id"], 1)
    return ids[0] if ids else None


def packs_for_items(items: list[dict]) -> list[tuple[str, list[int]]]:
    """[(emoji, [document ids])] preserving first-seen order - the
    StickerPack list of messages.stickerSet."""
    order: list[str] = []
    mapping: dict[str, list[int]] = {}
    for it in items:
        for e in split_emojis(it.get("emoji") or ""):
            if e not in mapping:
                mapping[e] = []
                order.append(e)
            if it["document_id"] not in mapping[e]:
                mapping[e].append(it["document_id"])
    return [(e, mapping[e]) for e in order]


# --------------------------------------------------------------------------
# user's installed sets
# --------------------------------------------------------------------------

def get_user_set(user_id: int, set_id: int) -> dict | None:
    return _row(db.get_conn().execute(
        "SELECT * FROM user_sticker_sets WHERE user_id = ? AND set_id = ?", (user_id, set_id)
    ).fetchone())


def user_sets(user_id: int, kind: str, archived: bool = False) -> list[dict]:
    """A user's sets of one kind in the user's own order; each row is the
    sticker_sets row plus installed_date/archived/position."""
    rows = db.get_conn().execute(
        "SELECT s.*, u.position AS position, u.installed_date AS installed_date, "
        "u.archived AS archived FROM user_sticker_sets u "
        "JOIN sticker_sets s ON s.id = u.set_id "
        "WHERE u.user_id = ? AND s.kind = ? AND u.archived = ? "
        "ORDER BY u.position ASC, u.installed_date DESC",
        (user_id, kind, int(archived)),
    ).fetchall()
    if kind != KIND_EMOJIS:
        hidden = system_set_ids()
        rows = [r for r in rows if r["id"] not in hidden]
    return [dict(r) for r in rows]


def _renumber_user_sets(user_id: int, kind: str) -> None:
    conn = db.get_conn()
    ids = [r["set_id"] for r in conn.execute(
        "SELECT u.set_id FROM user_sticker_sets u JOIN sticker_sets s ON s.id = u.set_id "
        "WHERE u.user_id = ? AND s.kind = ? ORDER BY u.position ASC, u.installed_date DESC",
        (user_id, kind),
    )]
    for pos, sid in enumerate(ids):
        conn.execute(
            "UPDATE user_sticker_sets SET position = ? WHERE user_id = ? AND set_id = ?",
            (pos, user_id, sid),
        )


def install_set(user_id: int, set_row: dict, archived: bool = False) -> tuple[bool, list[dict]]:
    """Install `set_row` for the user at the top of their list (or, with
    archived=True, straight into the archive). Returns (newly_installed,
    sets pushed into the archive because the installed-sets limit was hit)."""
    conn = db.get_conn()
    now = int(time.time())
    existing = get_user_set(user_id, set_row["id"])
    if existing is not None and not existing["archived"] and not archived:
        return False, []  # already installed and active: keep the user's order
    newly = existing is None or (bool(existing["archived"]) and not archived)
    if existing is None:
        conn.execute(
            "INSERT INTO user_sticker_sets (user_id, set_id, position, installed_date, archived) "
            "VALUES (?, ?, -1, ?, ?)", (user_id, set_row["id"], now, int(archived)),
        )
    else:
        conn.execute(
            "UPDATE user_sticker_sets SET archived = ?, position = -1 WHERE user_id = ? AND set_id = ?",
            (int(archived), user_id, set_row["id"]),
        )
    _renumber_user_sets(user_id, set_row["kind"])
    pushed: list[dict] = []
    if not archived:
        active = user_sets(user_id, set_row["kind"], archived=False)
        for extra in active[MAX_INSTALLED_SETS:]:
            conn.execute(
                "UPDATE user_sticker_sets SET archived = 1 WHERE user_id = ? AND set_id = ?",
                (user_id, extra["id"]),
            )
            pushed.append(extra)
    conn.commit()
    return newly, pushed


def uninstall_set(user_id: int, set_id: int) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "DELETE FROM user_sticker_sets WHERE user_id = ? AND set_id = ?", (user_id, set_id)
    )
    conn.commit()
    return cur.rowcount > 0


def archive_set(user_id: int, set_id: int, archived: bool) -> bool:
    conn = db.get_conn()
    cur = conn.execute(
        "UPDATE user_sticker_sets SET archived = ? WHERE user_id = ? AND set_id = ?",
        (int(archived), user_id, set_id),
    )
    if archived is False and cur.rowcount:
        conn.execute(
            "UPDATE user_sticker_sets SET position = -1 WHERE user_id = ? AND set_id = ?",
            (user_id, set_id),
        )
        s = get_set_by_id(set_id)
        if s:
            _renumber_user_sets(user_id, s["kind"])
    conn.commit()
    return cur.rowcount > 0


def move_set_to_top(user_id: int, set_row: dict) -> bool:
    us = get_user_set(user_id, set_row["id"])
    if us is None or us["archived"]:
        return False
    first = user_sets(user_id, set_row["kind"])
    if first and first[0]["id"] == set_row["id"]:
        return False
    conn = db.get_conn()
    conn.execute(
        "UPDATE user_sticker_sets SET position = -1 WHERE user_id = ? AND set_id = ?",
        (user_id, set_row["id"]),
    )
    _renumber_user_sets(user_id, set_row["kind"])
    conn.commit()
    return True


def reorder_sets(user_id: int, kind: str, order: list[int]) -> None:
    """Put the given (installed, non-archived) set ids first, in that order;
    everything else keeps its relative order after them."""
    conn = db.get_conn()
    current = [s["id"] for s in user_sets(user_id, kind)]
    wanted = [i for i in dict.fromkeys(order) if i in current]
    final = wanted + [i for i in current if i not in wanted]
    for pos, sid in enumerate(final):
        conn.execute(
            "UPDATE user_sticker_sets SET position = ? WHERE user_id = ? AND set_id = ?",
            (pos, user_id, sid),
        )
    conn.commit()


def archived_sets_page(user_id: int, kind: str, offset_id: int, limit: int) -> tuple[int, list[dict]]:
    rows = user_sets(user_id, kind, archived=True)
    total = len(rows)
    if offset_id:
        ids = [r["id"] for r in rows]
        if offset_id in ids:
            rows = rows[ids.index(offset_id) + 1:]
    return total, rows[:limit]


def user_docs_for_emoji(user_id: int, emoticon: str) -> list[int]:
    """Document ids of stickers in the user's installed (non-archived)
    sticker sets that are tagged with `emoticon`, in set order."""
    want = normalize_emoji(emoticon)
    out: list[int] = []
    for s in user_sets(user_id, KIND_STICKERS):
        for it in get_items(s["id"]):
            if any(normalize_emoji(e) == want for e in split_emojis(it["emoji"])):
                out.append(it["document_id"])
    return out


# --------------------------------------------------------------------------
# recent / faved / saved gifs
# --------------------------------------------------------------------------

def recent_list(user_id: int, attached: bool) -> list[dict]:
    return [dict(r) for r in db.get_conn().execute(
        "SELECT document_id, date FROM recent_stickers WHERE user_id = ? AND attached = ? "
        "ORDER BY date DESC, rowid DESC", (user_id, int(attached)),
    )]


def add_recent(user_id: int, document_id: int, attached: bool) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO recent_stickers (user_id, document_id, attached, date) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, document_id, attached) DO UPDATE SET date = excluded.date",
        (user_id, document_id, int(attached), int(time.time())),
    )
    old = conn.execute(
        "SELECT document_id FROM recent_stickers WHERE user_id = ? AND attached = ? "
        "ORDER BY date DESC, rowid DESC LIMIT -1 OFFSET ?", (user_id, int(attached), MAX_RECENT_STICKERS),
    ).fetchall()
    for r in old:
        conn.execute(
            "DELETE FROM recent_stickers WHERE user_id = ? AND document_id = ? AND attached = ?",
            (user_id, r["document_id"], int(attached)),
        )
    conn.commit()


def remove_recent(user_id: int, document_id: int, attached: bool) -> None:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM recent_stickers WHERE user_id = ? AND document_id = ? AND attached = ?",
        (user_id, document_id, int(attached)),
    )
    conn.commit()


def clear_recent(user_id: int, attached: bool) -> None:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM recent_stickers WHERE user_id = ? AND attached = ?", (user_id, int(attached))
    )
    conn.commit()


def faved_list(user_id: int) -> list[int]:
    return [r["document_id"] for r in db.get_conn().execute(
        "SELECT document_id FROM faved_stickers WHERE user_id = ? ORDER BY date DESC, rowid DESC",
        (user_id,),
    )]


def is_faved(user_id: int, document_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM faved_stickers WHERE user_id = ? AND document_id = ?", (user_id, document_id)
    ).fetchone() is not None


def add_faved(user_id: int, document_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO faved_stickers (user_id, document_id, date) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, document_id) DO UPDATE SET date = excluded.date",
        (user_id, document_id, int(time.time())),
    )
    conn.commit()


def remove_faved(user_id: int, document_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM faved_stickers WHERE user_id = ? AND document_id = ?", (user_id, document_id)
    )
    conn.commit()


def saved_gifs_list(user_id: int) -> list[int]:
    return [r["document_id"] for r in db.get_conn().execute(
        "SELECT document_id FROM saved_gifs WHERE user_id = ? ORDER BY date DESC, rowid DESC",
        (user_id,),
    )]


def add_saved_gif(user_id: int, document_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO saved_gifs (user_id, document_id, date) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, document_id) DO UPDATE SET date = excluded.date",
        (user_id, document_id, int(time.time())),
    )
    old = conn.execute(
        "SELECT document_id FROM saved_gifs WHERE user_id = ? ORDER BY date DESC, rowid DESC "
        "LIMIT -1 OFFSET ?", (user_id, __import__("velkryn.methods.premium.premium", fromlist=["x"]).limit(user_id, "saved_gifs")),
    ).fetchall()
    for r in old:
        conn.execute(
            "DELETE FROM saved_gifs WHERE user_id = ? AND document_id = ?", (user_id, r["document_id"])
        )
    conn.commit()


def remove_saved_gif(user_id: int, document_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM saved_gifs WHERE user_id = ? AND document_id = ?", (user_id, document_id))
    conn.commit()


# --------------------------------------------------------------------------
# featured / search / mine
# --------------------------------------------------------------------------

def featured_sets(kind: str) -> list[dict]:
    return [dict(r) for r in db.get_conn().execute(
        "SELECT * FROM sticker_sets WHERE featured = 1 AND kind = ? "
        "ORDER BY featured_pos DESC, id DESC", (kind,),
    )]


def unread_featured_ids(user_id: int, kind: str) -> list[int]:
    rows = db.get_conn().execute(
        "SELECT s.id FROM sticker_sets s WHERE s.featured = 1 AND s.kind = ? "
        "AND s.id NOT IN (SELECT set_id FROM featured_read WHERE user_id = ?) "
        "AND s.id NOT IN (SELECT set_id FROM user_sticker_sets WHERE user_id = ?) "
        "ORDER BY s.featured_pos DESC, s.id DESC", (kind, user_id, user_id),
    ).fetchall()
    return [r["id"] for r in rows]


def mark_featured_read(user_id: int, set_ids: list[int]) -> None:
    conn = db.get_conn()
    for sid in set_ids:
        conn.execute("INSERT OR IGNORE INTO featured_read (user_id, set_id) VALUES (?, ?)", (user_id, sid))
    conn.commit()


def _like(q: str) -> str:
    q = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{q}%"


def search_sets(kind: str, query: str, exclude_featured: bool = False, limit: int = 50) -> list[dict]:
    sql = (
        "SELECT * FROM sticker_sets WHERE kind = ? "
        "AND (title LIKE ? ESCAPE '\\' OR short_name LIKE ? ESCAPE '\\')"
    )
    args: list = [kind, _like(query), _like(query)]
    if exclude_featured:
        sql += " AND featured = 0"
    sql += " ORDER BY official DESC, featured DESC, id DESC LIMIT ?"
    args.append(limit)
    hidden = system_set_ids() if kind != KIND_EMOJIS else set()
    return [dict(r) for r in db.get_conn().execute(sql, args) if r["id"] not in hidden]


def search_sticker_docs(
    kind: str, emoticon: str | None, query: str | None, offset: int, limit: int
) -> tuple[list[int], int | None]:
    """Search individual stickers across ALL sets of `kind`: by emoji
    (`emoticon`) and/or by keyword/set-title text (`query`). Returns
    (document ids for this page, next_offset or None)."""
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT i.document_id, i.emoji, i.keywords, s.title, s.short_name, s.id AS set_id FROM sticker_set_items i "
        "JOIN sticker_sets s ON s.id = i.set_id WHERE s.kind = ? "
        "ORDER BY s.official DESC, s.id DESC, i.position ASC", (kind,),
    ).fetchall()
    want_emoji = normalize_emoji(emoticon) if emoticon else ""
    q = (query or "").strip().lower()
    hits: list[int] = []
    hidden = system_set_ids() if kind != KIND_EMOJIS else set()
    for r in rows:
        if r["set_id"] in hidden:
            continue
        ok = True
        if want_emoji:
            ok = any(normalize_emoji(e) == want_emoji for e in split_emojis(r["emoji"]))
        if ok and q:
            emoji_q = normalize_emoji(q)
            ok = (
                q in (r["keywords"] or "").lower()
                or q in (r["title"] or "").lower()
                or q in (r["short_name"] or "").lower()
                or (emoji_q != "" and any(normalize_emoji(e) == emoji_q for e in split_emojis(r["emoji"])))
            )
        if ok:
            hits.append(r["document_id"])
    page = hits[offset:offset + limit]
    nxt = offset + limit if offset + limit < len(hits) else None
    return page, nxt


def sets_owned_by(user_id: int) -> list[dict]:
    return [dict(r) for r in db.get_conn().execute(
        "SELECT * FROM sticker_sets WHERE owner_id = ? ORDER BY id DESC", (user_id,)
    )]


def default_emoji_document_ids(limit: int = 100) -> list[int]:
    """Custom emoji (documents of the emoji sets installed on this server) offered by default,
    e.g. as emoji statuses; oldest set first, in the order the set lists them."""
    rows = db.get_conn().execute(
        "SELECT i.document_id FROM sticker_set_items i JOIN sticker_sets s ON s.id = i.set_id "
        "WHERE s.kind = ? ORDER BY s.id, i.position LIMIT ?", (KIND_EMOJIS, limit)).fetchall()
    return list(dict.fromkeys(r["document_id"] for r in rows))


def keyword_index() -> dict[str, list[str]]:
    """keyword -> [emoji] built from the sticker keywords authors set
    (stickers.createStickerSet/changeSticker `keywords`) - what
    messages.getEmojiKeywords serves for emoji suggestions while typing."""
    idx: dict[str, list[str]] = {}
    hidden = system_set_ids()
    rows = [r for r in db.get_conn().execute(
        "SELECT i.emoji, i.keywords, s.id AS set_id FROM sticker_set_items i JOIN sticker_sets s ON s.id = i.set_id "
        "WHERE s.kind = 'stickers' AND i.keywords != '' ORDER BY s.id, i.position"
    ).fetchall() if r["set_id"] not in hidden]
    for r in rows:
        emojis = split_emojis(r["emoji"])
        for kw in (k.strip().lower() for k in r["keywords"].split(",")):
            if not kw:
                continue
            lst = idx.setdefault(kw, [])
            for e in emojis:
                if e not in lst:
                    lst.append(e)
    return idx


# --------------------------------------------------------------------------
# stickers attached to photos / videos
# --------------------------------------------------------------------------

def set_attached_stickers(media_id: int, document_ids: list[int]) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM media_attached_stickers WHERE media_id = ?", (media_id,))
    for pos, d in enumerate(dict.fromkeys(document_ids)):
        conn.execute(
            "INSERT OR IGNORE INTO media_attached_stickers (media_id, document_id, position) VALUES (?, ?, ?)",
            (media_id, d, pos),
        )
    conn.commit()


def attached_sticker_ids(media_id: int) -> list[int]:
    return [r["document_id"] for r in db.get_conn().execute(
        "SELECT document_id FROM media_attached_stickers WHERE media_id = ? ORDER BY position ASC",
        (media_id,),
    )]


# --------------------------------------------------------------------------
# group / supergroup sticker sets
# --------------------------------------------------------------------------

def set_chat_stickerset(chat_id: int, set_id: int | None, emoji: bool = False) -> dict:
    return db.set_chat_flags(chat_id, **{("emoji_stickerset_id" if emoji else "stickerset_id"): set_id})


# --------------------------------------------------------------------------
# bulk import (admin tool / tests)
# --------------------------------------------------------------------------

def import_pack(
    title: str,
    short_name: str,
    files: list[dict],
    kind: str = KIND_STICKERS,
    owner_id: int | None = None,
    official: bool = False,
    featured: bool = False,
    text_color: bool = False,
    strict: bool = True,
) -> dict:
    """Create a set straight from raw files: files = [{data: bytes,
    emoji: str, keywords: str, name: str}]. Used by tools/stickers_admin.py -
    the only way to get content into a fresh server without a client that
    can call stickers.createStickerSet."""
    if not valid_short_name(short_name):
        raise ValueError(f"invalid short name {short_name!r}")
    if get_set_by_short_name(short_name) is not None:
        raise ValueError(f"short name {short_name!r} is already taken")
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}")
    items = []
    for f in files:
        data = f["data"]
        mime = sniff_sticker_mime(data)
        if mime is None and not strict:
            # official / downloaded sets: keep whatever the real server serves (mp4, jpeg, ...) instead of
            # throwing the WHOLE set away because of one file
            _nm = (f.get("name") or "").lower()
            mime = {"mp4": "video/mp4", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}.get(
                _nm.rsplit(".", 1)[-1], "application/octet-stream")
        if mime is None:
            raise ValueError(f"{f.get('name', '?')}: not a webp/png/tgs/webm sticker file")
        if strict and len(data) > _MAX_FILE_SIZE[mime]:
            # the size caps are the limits of USER sticker sets; official sets (animated emoji, dice frames, effects)
            # have bigger files
            raise ValueError(f"{f.get('name', '?')}: file too large for {mime}")
        w, h = image_dimensions(data) if mime.startswith("image/") else (512, 512)
        _ext = _EXT.get(mime) or (f.get("name") or "bin").rsplit(".", 1)[-1]
        info = db.add_media_file(
            "document", owner_id, mime, data, w=w, h=h,
            file_name=f.get("name") or f"sticker.{_ext}",
            attributes=[{"_": "documentAttributeFilename", "file_name": f.get("name") or f"sticker.{_ext}"}],
        )
        items.append({
            "document_id": info["id"],
            "emoji": f.get("emoji") or "\U0001f642",
            "keywords": f.get("keywords") or "",
        })
    if not items:
        raise ValueError("no stickers")
    return create_set(
        owner_id, title, short_name, kind, items,
        official=official, featured=featured, text_color=text_color,
    )
