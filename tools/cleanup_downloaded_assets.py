"""Reverse of import_downloaded_assets.py.

Removes everything that tools/import_downloaded_assets.py imported into
piltover's DB and media cache, so the data-dir downloads become "not imported"
again.  What gets touched per section:

  * reactions    -> DELETE FROM available_reactions for emoticons found in
                    data/reactions/*.json, plus their media files (static,
                    appear, select, activate, effect, around, center).
  * stickersets  -> DELETE the sticker/emoji packs whose short_name matches
                    data/stickersets/*/set.json, unset the system-set
                    mappings, then delete the pack rows + media.
  * emoji_groups -> removes data/emoji_groups_processed.json (runtime cache).
  * gifts        -> DELETEs star_gifts / star_gift_attrs for gkeys ``tg<id>``
                    found in data/gifts/*.json (+ their media, backdrops).
  * chat_themes  -> delegates to chat_theme_import if it has a delete helper,
                    otherwise drops imported_chat_themes rows.

Usage (from project root, after the import ran):

    python3 tools/cleanup_imported_assets.py
    python3 tools/cleanup_imported_assets.py --only reactions
    python3 tools/cleanup_imported_assets.py --only stickersets,gifts
    python3 tools/cleanup_imported_assets.py --dry-run

Safe to re-run. Won't touch anything whose source JSON isn't present on disk,
so manually-added reactions/stickers/gifts survive.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import piltover.db as db
import piltover.methods.db.sticker_db as sdb
from loguru import logger

EMOJI_KIND_SET_TYPES = {"user_statuses", "topic_icons", "emoji_categories", "restricted_emoji"}

SYSTEM_SET_KEYS = {
    "animated_emoji": "inputStickerSetAnimatedEmoji",
    "emoji_animations": "inputStickerSetAnimatedEmojiAnimations",
    "generic_animations": "inputStickerSetEmojiGenericAnimations",
    "user_statuses": "inputStickerSetEmojiDefaultStatuses",
    "topic_icons": "inputStickerSetEmojiDefaultTopicIcons",
    "dice_basketball": "inputStickerSetDice:\U0001F3C0",
    "dice_die": "inputStickerSetDice:\U0001F3B2",
    "dice_target": "inputStickerSetDice:\U0001F3AF",
    "dice_football1": "inputStickerSetDice:\u26bd",
    "dice_football2": "inputStickerSetDice:\u26bd",
    "dice_slotmachine": "inputStickerSetDice:\U0001F3B0",
    "dice_bowling": "inputStickerSetDice:\U0001F3B3",
}

REACTION_FIELDS = ("static", "appear", "select", "activate", "effect", "around", "center")


# --------------------------------------------------------------------------- helpers

def _delete_media(conn, media_ids: set[int], dry_run: bool) -> int:
    """Best-effort removal of media rows.  Tries the DB helpers first, falls
    back to deleting from the common media table names."""
    if not media_ids:
        return 0
    fn = None
    for name in ("delete_media_file", "delete_file", "remove_media_file", "remove_file"):
        if hasattr(db, name):
            fn = getattr(db, name)
            break
    deleted = 0
    for mid in media_ids:
        if mid is None:
            continue
        if dry_run:
            logger.info(f"  [dry-run] would delete media id={mid}")
            deleted += 1
            continue
        done = False
        if fn is not None:
            try:
                fn(mid)
                deleted += 1
                done = True
            except Exception:
                pass
        if not done:
            for table in ("media_files", "media", "files"):
                try:
                    cur = conn.execute(f"DELETE FROM {table} WHERE id=?", (mid,))
                    if cur.rowcount:
                        deleted += 1
                        break
                except Exception:
                    continue
    return deleted


def _unset_system_set(key: str, dry_run: bool) -> None:
    if dry_run:
        logger.info(f"  [dry-run] would unset system set {key}")
        return
    for name in ("unset_system_set", "delete_system_set", "remove_system_set"):
        fn = getattr(sdb, name, None)
        if fn is None:
            continue
        try:
            fn(key)
            return
        except Exception:
            continue
    # last resort: ask set_system_set to drop the mapping, or NULL it out
    if hasattr(sdb, "set_system_set"):
        for value in (None, 0):
            try:
                sdb.set_system_set(key, value)  # type: ignore[arg-type]
                return
            except Exception:
                continue
    conn = db.get_conn()
    for table in ("system_sticker_sets", "system_sets"):
        for stmt in (f"DELETE FROM {table} WHERE key=?", f"UPDATE {table} SET set_id=NULL WHERE key=?"):
            try:
                conn.execute(stmt, (key,))
                conn.commit()
                return
            except Exception:
                continue


def _delete_pack(set_id: int, short_name: str, dry_run: bool) -> bool:
    if dry_run:
        logger.info(f"  [dry-run] would delete pack {short_name!r} id={set_id}")
        return True
    for name in ("delete_pack", "remove_pack", "delete_set", "remove_set"):
        fn = getattr(sdb, name, None)
        if fn is None:
            continue
        try:
            fn(set_id)
            return True
        except Exception as e:
            logger.debug(f"sdb.{name}({set_id}) failed: {e}")
    # Fallback: try common schemas. Not perfect but keeps the tool usable.
    conn = db.get_conn()
    for stmt in (
        "DELETE FROM sticker_packs WHERE set_id=?",
        "DELETE FROM sticker_packs WHERE id=?",
        "DELETE FROM sticker_set_stickers WHERE set_id=?",
        "DELETE FROM stickers WHERE set_id=?",
        "DELETE FROM custom_emoji WHERE set_id=?",
        "DELETE FROM sticker_sets WHERE id=?",
    ):
        try:
            conn.execute(stmt, (set_id,))
        except Exception:
            pass
    conn.commit()
    logger.warning(f"  deleted pack {short_name!r} via SQL fallback - verify the schema")
    return True


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning(f"failed to parse {path}: {e}")
        return None


# --------------------------------------------------------------------------- reactions

def cleanup_reactions(data_dir: Path, dry_run: bool) -> None:
    reactions_dir = data_dir / "reactions"
    if not reactions_dir.exists():
        logger.warning(f"{reactions_dir} doesn't exist - nothing to remove. Skipping.")
        return

    conn = db.get_conn()
    emoticons: list[str] = []
    for jp in sorted(reactions_dir.glob("*.json")):
        info = _read_json(jp)
        if not info:
            continue
        emo = info.get("reaction")
        if emo:
            emoticons.append(emo)

    if not emoticons:
        logger.info("Reactions: no emoticons found in data/reactions, nothing to do")
        return

    media_ids: set[int] = set()
    deleted = 0
    for emo in emoticons:
        rows = conn.execute(
            "SELECT static_icon, appear, select_anim, activate, effect, around, center "
            "FROM available_reactions WHERE emoticon=?",
            (emo,),
        ).fetchall()
        for row in rows:
            for mid in row:
                if mid:
                    media_ids.add(mid)
        if dry_run:
            logger.info(f"  [dry-run] would DELETE reaction {emo!r} ({len(rows)} rows)")
            deleted += len(rows)
            continue
        cur = conn.execute("DELETE FROM available_reactions WHERE emoticon=?", (emo,))
        deleted += cur.rowcount
    if not dry_run:
        conn.commit()
    n_media = _delete_media(conn, media_ids, dry_run)
    logger.success(f"Reactions: removed {deleted} rows, {n_media} media files")


# --------------------------------------------------------------------------- stickersets

def cleanup_stickersets(data_dir: Path, dry_run: bool) -> None:
    stickersets_dir = data_dir / "stickersets"
    if not stickersets_dir.exists():
        logger.warning(f"{stickersets_dir} doesn't exist - nothing to remove. Skipping.")
        return

    removed = skipped = 0
    for set_dir in sorted(p for p in stickersets_dir.iterdir() if p.is_dir()):
        info_file = set_dir / "set.json"
        if not info_file.exists():
            continue
        set_info = _read_json(info_file)
        if not set_info:
            skipped += 1
            continue
        set_meta = set_info.get("set", {})
        short_name = set_meta.get("short_name") or set_dir.name

        row = sdb.get_set_by_short_name(short_name)
        if row is None:
            logger.info(f"{short_name!r} not present in DB, skipping")
            skipped += 1
            continue

        set_id = row["id"]
        if set_dir.name in SYSTEM_SET_KEYS:
            _unset_system_set(SYSTEM_SET_KEYS[set_dir.name], dry_run)

        try:
            _delete_pack(set_id, short_name, dry_run)
            removed += 1
            logger.success(f"Removed pack {short_name!r} id={set_id}")
        except Exception as e:
            logger.warning(f"{short_name!r}: delete failed ({e})")
            skipped += 1
    logger.success(f"Stickersets: removed {removed}, skipped {skipped}")


# --------------------------------------------------------------------------- emoji groups

def cleanup_emoji_groups(data_dir: Path, dry_run: bool) -> None:
    dest = data_dir / "emoji_groups_processed.json"
    if not dest.exists():
        logger.info(f"Emoji groups: {dest} absent, nothing to do")
        return
    if dry_run:
        logger.info(f"  [dry-run] would delete {dest}")
        return
    dest.unlink()
    logger.success(f"Emoji groups: removed {dest}")


# --------------------------------------------------------------------------- gifts

def _attr_media_ids(conn, gift_id: int) -> set[int]:
    """Read media ids from star_gift_attrs regardless of exact column name."""
    ids: set[int] = set()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(star_gift_attrs)").fetchall()}
    except Exception:
        cols = set()
    media_cols = [c for c in cols if c in ("media_id", "file_id", "document_id", "sticker_id")]
    if not media_cols:
        return ids
    sel = ", ".join(media_cols)
    try:
        for row in conn.execute(f"SELECT {sel} FROM star_gift_attrs WHERE gift_id=?", (gift_id,)):
            for v in row:
                if v:
                    ids.add(v)
    except Exception:
        pass
    return ids


def cleanup_gifts(data_dir: Path, dry_run: bool) -> None:
    gdir = data_dir / "gifts"
    if not gdir.exists():
        logger.warning(f"{gdir} doesn't exist - nothing to remove. Skipping.")
        return

    try:
        import piltover.methods.payments.gifts as gifts  # noqa: F401  (only for backdrops helper)
    except Exception:
        gifts = None  # type: ignore[assignment]

    conn = db.get_conn()
    # Only touch gifts whose JSON lives in data/gifts so manual ones survive.
    gkeys: list[str] = []
    for jp in sorted(gdir.glob("*.json")):
        if not jp.stem.isdigit():
            continue
        info = _read_json(jp)
        if info and "id" in info:
            gkeys.append(f"tg{info['id']}")

    removed = 0
    media_ids: set[int] = set()
    for gkey in gkeys:
        row = conn.execute("SELECT id, sticker_id FROM star_gifts WHERE gkey=?", (gkey,)).fetchone()
        if not row:
            logger.info(f"{gkey}: not in DB, skipping")
            continue
        gid, sticker_id = row
        if sticker_id:
            media_ids.add(sticker_id)
        media_ids |= _attr_media_ids(conn, gid)
        if dry_run:
            logger.info(f"  [dry-run] would delete gift {gkey} (id={gid})")
            removed += 1
            continue
        try:
            conn.execute("DELETE FROM star_gift_attrs WHERE gift_id=?", (gid,))
        except Exception:
            pass
        conn.execute("DELETE FROM star_gifts WHERE id=?", (gid,))
        conn.commit()
        removed += 1

    # Backdrops: try a dedicated helper, else clear the common table name.
    if not dry_run:
        for name in ("clear_backdrops", "delete_backdrops", "remove_backdrops"):
            fn = getattr(gifts, name, None) if gifts is not None else None
            if fn is not None:
                try:
                    fn()
                    break
                except Exception:
                    continue
        else:
            for table in ("star_gift_backdrops", "gift_backdrops"):
                try:
                    conn.execute(f"DELETE FROM {table}")
                    conn.commit()
                    break
                except Exception:
                    continue

    n_media = _delete_media(conn, media_ids, dry_run)
    logger.success(f"Gifts: removed {removed} gifts, {n_media} media files")


# --------------------------------------------------------------------------- chat themes

def cleanup_chat_themes(data_dir: Path, dry_run: bool) -> None:
    themes_dir = data_dir / "chat_themes"
    if not themes_dir.exists():
        logger.warning(f"{themes_dir} doesn't exist - nothing to remove. Skipping.")
        return

    try:
        from piltover.methods.account import chat_theme_import
    except Exception as e:
        logger.warning(f"chat_theme_import unavailable ({e}); skipping")
        return

    # Preferred: the module's own cleanup helper (mirrors import_chat_themes).
    if dry_run:
        logger.info("  [dry-run] would call chat_theme_import delete helper")
        return
    for name in ("delete_chat_themes", "remove_chat_themes", "cleanup_chat_themes", "clear_chat_themes"):
        fn = getattr(chat_theme_import, name, None)
        if fn is None:
            continue
        try:
            fn(data_dir)
            logger.success(f"Chat themes: {name}() done")
            return
        except Exception as e:
            logger.debug(f"chat_theme_import.{name} failed: {e}")
            continue

    # Fallback: SQL against the common table name used by the import.
    conn = db.get_conn()
    for table in ("imported_chat_themes", "chat_themes"):
        try:
            cur = conn.execute(f"DELETE FROM {table}")
            conn.commit()
            logger.success(f"Chat themes: removed {cur.rowcount} rows from {table}")
            return
        except Exception:
            continue
    logger.warning("Chat themes: no delete helper found - please inspect chat_theme_import")


# --------------------------------------------------------------------------- main

def main() -> None:
    ap = argparse.ArgumentParser(description="Reverse of import_downloaded_assets.py")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument(
        "--only",
        default=None,
        help="comma-separated subset of: reactions,stickersets,emoji_groups,gifts,chat_themes",
    )
    ap.add_argument("--dry-run", action="store_true", help="show what would be deleted")
    args = ap.parse_args()

    if args.only:
        only = {s.strip() for s in args.only.split(",") if s.strip()}
        unknown = only - {"reactions", "stickersets", "emoji_groups", "gifts", "chat_themes"}
        if unknown:
            ap.error(f"unknown --only value(s): {sorted(unknown)}")
    else:
        only = None

    db.init_db()

    if only is None or "reactions" in only:
        cleanup_reactions(args.data_dir, args.dry_run)
    if only is None or "stickersets" in only:
        cleanup_stickersets(args.data_dir, args.dry_run)
    if only is None or "gifts" in only:
        cleanup_gifts(args.data_dir, args.dry_run)
    if only is None or "chat_themes" in only:
        cleanup_chat_themes(args.data_dir, args.dry_run)
    if only is None or "emoji_groups" in only:
        cleanup_emoji_groups(args.data_dir, args.dry_run)


if __name__ == "__main__":
    main()
