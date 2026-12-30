"""Load whatever the tools/download/*.py scripts (reactions, stickerset, emoji_groups, gifts, chat_themes) saved into data/ into velkryn's actual database
and asset cache, so clients see something other than empty lists.

Downloading alone is NOT enough: velkryn.methods.messages.reactions.catalogue() only reads
from the `available_reactions` table (normally populated one entry at a
time via `tools/reactions_admin.py add ...`), sticker packs only come from
`velkryn.methods.db.sticker_db` (normally populated via `tools/stickers_admin.py
import ...`), and the `messages.getEmojiGroups` family of RPCs used to
always answer with a hardcoded empty list regardless of what was
downloaded (see the patch to velkryn/__main__.py that ships alongside
this script). This tool does, in bulk and automatically, what those admin
tools would otherwise have you do by hand per item.

Imports: reactions, stickersets, gifts (incl. upgrade models / patterns / backdrops), chat_themes, emoji_groups.

Usage (run from the project root, after running the scripts from tools/download/ with your own
--api-id/--api-hash):

    python3 tools/import_downloaded_assets.py
    python3 tools/import_downloaded_assets.py --only reactions
    python3 tools/import_downloaded_assets.py --data-dir /path/to/data

Safe to re-run: reactions are upserted by emoticon, stickersets already
imported are skipped (not re-imported - velkryn has no "update set"
primitive), and the emoji-groups cache file is simply rewritten.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import velkryn.db as db
import velkryn.methods.db.sticker_db as sdb
from loguru import logger

# System sticker sets that are really custom-emoji sets (status/topic/category
# icons, restricted-content placeholders) rather than regular stickers.
EMOJI_KIND_SET_TYPES = {"user_statuses", "topic_icons", "emoji_categories", "restricted_emoji"}

REQUIRED_REACTION_FIELDS = ("static", "appear", "select", "activate", "effect")
OPTIONAL_REACTION_FIELDS = ("around", "center")


def _find(out_dir: Path, idx, suffix: str) -> Path | None:
    matches = sorted(out_dir.glob(f"{idx}{suffix}.*"))
    return matches[0] if matches else None


def _store_media(path: Path) -> int | None:
    if path is None:
        return None
    data = path.read_bytes()
    ext = path.suffix.lower().lstrip(".")
    mime = {
        "tgs": "application/x-tgsticker", "webp": "image/webp", "png": "image/png",
        "webm": "video/webm", "mp4": "video/mp4", "jpg": "image/jpeg",
    }.get(ext, "application/octet-stream")
    attrs = [{"_": "documentAttributeFilename", "file_name": path.name}]
    return db.add_media_file("document", None, mime, data, file_name=path.name, attributes=attrs)["id"]


def import_reactions(data_dir: Path) -> None:
    reactions_dir = data_dir / "reactions"
    if not reactions_dir.exists():
        logger.warning(f"{reactions_dir} doesn't exist - run download_reactions.py first. Skipping.")
        return

    conn = db.get_conn()
    imported = skipped = 0
    for json_path in sorted(reactions_dir.glob("*.json")):
        info = json.loads(json_path.read_text(encoding="utf-8"))
        idx = info.get("_index", json_path.stem)
        emoticon = info.get("reaction")
        title = info.get("title") or emoticon
        if not emoticon:
            logger.warning(f"{json_path.name}: no 'reaction' emoticon field, skipping")
            skipped += 1
            continue

        ids = {}
        missing = []
        for field in REQUIRED_REACTION_FIELDS + OPTIONAL_REACTION_FIELDS:
            path = _find(reactions_dir, idx, f"_{field}")
            media_id = _store_media(path)
            ids[field] = media_id
            if field in REQUIRED_REACTION_FIELDS and media_id is None:
                missing.append(field)

        if missing:
            logger.warning(f"{emoticon!r} ({title!r}): missing required file(s) {missing} - skipping")
            skipped += 1
            continue

        conn.execute(
            "INSERT OR REPLACE INTO available_reactions (emoticon, title, pos, premium, inactive, "
            "static_icon, appear, select_anim, activate, effect, around, center) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                emoticon, title, int(idx) if str(idx).isdigit() else 0,
                int(bool(info.get("premium"))), int(bool(info.get("inactive"))),
                ids["static"], ids["appear"], ids["select"], ids["activate"], ids["effect"],
                ids["around"], ids["center"],
            ),
        )
        imported += 1
    conn.commit()
    logger.success(f"Reactions: imported {imported}, skipped {skipped}")


# downloaded dir -> built-in InputStickerSet constructor the clients ask for (see messages/stickers.py resolve_set)
SYSTEM_SET_KEYS = {
    "animated_emoji": "inputStickerSetAnimatedEmoji",
    "emoji_animations": "inputStickerSetAnimatedEmojiAnimations",
    "generic_animations": "inputStickerSetEmojiGenericAnimations",
    "premium_gifts": "inputStickerSetPremiumGifts",
    "user_statuses": "inputStickerSetEmojiDefaultStatuses",
    "topic_icons": "inputStickerSetEmojiDefaultTopicIcons",
    "dice_basketball": "inputStickerSetDice:\U0001F3C0",
    "dice_die": "inputStickerSetDice:\U0001F3B2",
    "dice_target": "inputStickerSetDice:\U0001F3AF",
    "dice_football1": "inputStickerSetDice:\u26bd",
    "dice_football2": "inputStickerSetDice:\u26bd\ufe0f",
    "dice_slotmachine": "inputStickerSetDice:\U0001F3B0",
    "dice_bowling": "inputStickerSetDice:\U0001F3B3",
}


def _doc_emojis(set_info: dict) -> dict:
    """document id -> every emoji the real set assigns to it (messages.stickerSet.packs); one sticker is usually
    offered for several emoji (animated emoji: all skin-tone / alias variants)."""
    out: dict = {}
    for pack in set_info.get("packs", []) or []:
        emo = pack.get("emoticon") or ""
        for did in pack.get("documents", []) or []:
            lst = out.setdefault(did, [])
            if emo and emo not in lst:
                lst.append(emo)
    return out


def import_stickersets(data_dir: Path, only: "set[str] | None" = None) -> None:
    """Downloaded sets (tools/download/stickerset.py) -> sticker_sets.
    * every file of the set is imported - the size caps of USER sets do not apply and one odd file no longer drops the
      whole set (strict=False);
    * the order of the frames is kept (the clients index game / animated-emoji frames by position), a set with
      missing files is reported; an incomplete game (dice) set is NOT imported at all;
    * an already imported set that has fewer stickers than were downloaded (earlier partial import) is rebuilt."""
    stickersets_dir = data_dir / "stickersets"
    if not stickersets_dir.exists():
        logger.warning(f"{stickersets_dir} doesn't exist - run download_system_stickerset.py first. Skipping.")
        return

    imported = skipped = rebuilt = 0
    for set_dir in sorted(p for p in stickersets_dir.iterdir() if p.is_dir()):
        if only is not None and set_dir.name not in only:
            continue
        info_file = set_dir / "set.json"
        if not info_file.exists():
            continue
        set_info = json.loads(info_file.read_text(encoding="utf-8"))
        set_meta = set_info.get("set", {})
        title = set_meta.get("title") or set_dir.name
        short_name = set_meta.get("short_name") or set_dir.name
        docs = set_info.get("documents", []) or []
        emojis_of = _doc_emojis(set_info)

        files, missing = [], []
        for i, doc in enumerate(docs):
            path = _find(set_dir, i, "")
            if path is None:
                missing.append(i)
                continue
            emo = emojis_of.get(doc.get("id")) or []
            if not emo:
                for attr in doc.get("attributes", []):
                    if attr.get("_") in ("documentAttributeSticker", "documentAttributeCustomEmoji") and attr.get("alt"):
                        emo = [attr["alt"]]
                        break
            files.append({"data": path.read_bytes(), "name": path.name, "emoji": "".join(emo) or "\U0001f642"})

        is_dice = set_dir.name.startswith("dice_")
        if missing:
            logger.warning(f"{short_name!r}: {len(missing)} of {len(docs)} files were not downloaded (#{missing[:12]}) - "
                           f"re-run tools/download/stickerset.py")
            if is_dice:
                logger.error(f"{short_name!r}: a game set must be complete (frame index = outcome) - NOT imported")
                skipped += 1
                continue

        existing = sdb.get_set_by_short_name(short_name)
        if existing is not None:
            if sdb.set_count(existing["id"]) >= len(files) and (not is_dice or not any(
                    sdb.dice_frame_problem(db.get_media_file(it["document_id"]) or {"id": 0})
                    for it in sdb.get_items(existing["id"]))):
                if set_dir.name in SYSTEM_SET_KEYS:
                    sdb.set_system_set(SYSTEM_SET_KEYS[set_dir.name], existing["id"])
                logger.info(f"{short_name!r} already imported ({sdb.set_count(existing['id'])} stickers), skipping")
                skipped += 1
                continue
            if existing["owner_id"] is not None:
                logger.warning(f"{short_name!r} belongs to a user - not touching it")
                skipped += 1
                continue
            logger.warning(f"{short_name!r}: imported earlier with {sdb.set_count(existing['id'])} of {len(files)} "
                           f"stickers (or with broken frames) - rebuilding")
            sdb.delete_set(existing["id"])
            rebuilt += 1

        if not files:
            logger.warning(f"{short_name!r}: no downloaded sticker files found, skipping")
            skipped += 1
            continue

        kind = sdb.KIND_EMOJIS if set_dir.name in EMOJI_KIND_SET_TYPES else sdb.KIND_STICKERS
        try:
            row = sdb.import_pack(title, short_name, files, kind=kind, official=True, featured=False,
                                  text_color=bool(set_meta.get("text_color")), strict=False)
        except ValueError as e:
            logger.warning(f"{short_name!r}: {e}")
            skipped += 1
            continue
        if set_dir.name in SYSTEM_SET_KEYS:
            sdb.set_system_set(SYSTEM_SET_KEYS[set_dir.name], row["id"])
        logger.success(f"Imported {short_name!r} ({len(files)}/{len(docs)} files, kind={kind}), id={row['id']}")
        imported += 1
    logger.success(f"Stickersets: imported {imported}, rebuilt {rebuilt}, skipped {skipped}")


def import_emoji_groups(data_dir: Path) -> None:
    groups_dir = data_dir / "emoji_groups"
    if not groups_dir.exists():
        logger.warning(f"{groups_dir} doesn't exist - run download_emoji_groups.py first. Skipping.")
        return

    out = {}
    name_map = {
        "groups": "groups",
        "status_groups": "status_groups",
        "profile_photo_groups": "profile_photo_groups",
        "sticker_groups": "sticker_groups",
    }
    for src_name, out_key in name_map.items():
        path = groups_dir / f"{src_name}.json"
        if not path.exists():
            out[out_key] = []
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        out[out_key] = payload.get("groups", [])

    dest = data_dir / "emoji_groups_processed.json"
    dest.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    counts = {k: len(v) for k, v in out.items()}
    logger.success(f"Emoji groups written to {dest} ({counts})")


def _gift_doc(path: Path, alt: str = "") -> int:
    ext = path.suffix.lower().lstrip(".")
    mime = {"tgs": "application/x-tgsticker", "webp": "image/webp", "webm": "video/webm"}.get(ext, "application/octet-stream")
    return db.add_media_file(
        "document", None, mime, path.read_bytes(), w=512, h=512, file_name=path.name,
        attributes=[{"_": "documentAttributeImageSize", "w": 512, "h": 512},
                    {"_": "documentAttributeSticker", "mask": False, "alt": alt or "\u2B50",
                     "stickerset": {"_": "inputStickerSetEmpty"}, "mask_coords": None},
                    {"_": "documentAttributeFilename", "file_name": path.name}])["id"]


def import_gifts(data_dir: Path) -> None:
    """Gifts downloaded by tools/download/gifts.py -> star_gifts (matched by gkey ``tg<real id>``, safe to re-run).
    Limited gifts keep their real total, but remains = total (this server has its own sales).
    Upgrade models / patterns / backdrops are the REAL downloaded ones; nothing is generated."""
    import velkryn.methods.payments.gifts as gifts
    gdir = data_dir / "gifts"
    if not gdir.exists():
        logger.warning(f"{gdir} doesn't exist - run tools/download/gifts.py first. Skipping.")
        return
    conn = db.get_conn()
    gifts.init_tables(conn)
    bpath = gdir / "backdrops.json"
    if bpath.exists():
        backs = json.loads(bpath.read_text(encoding="utf-8"))
        if backs:
            gifts.import_real_backdrops(backs)
            logger.info(f"Gifts: {len(backs)} real backdrops")
    imported = skipped = attrs_done = 0
    for json_path in sorted(gdir.glob("*.json"), key=lambda p: (not p.stem.isdigit(), int(p.stem) if p.stem.isdigit() else 0)):
        if not json_path.stem.isdigit():
            continue
        info = json.loads(json_path.read_text(encoding="utf-8"))
        idx = info["_index"]
        gkey = f"tg{info['id']}"
        row = conn.execute("SELECT id FROM star_gifts WHERE gkey=?", (gkey,)).fetchone()
        alt = info.get("alt") or "\U0001F381"
        if row:
            gid = row[0]
            skipped += 1
        else:
            path = _find(gdir, idx, "_sticker")
            if path is None:
                logger.warning(f"{json_path.name}: sticker file missing, skipping")
                skipped += 1
                continue
            sticker = _gift_doc(path, alt)
            gid = conn.execute("SELECT COALESCE(MAX(id), ?) FROM star_gifts", (gifts.ID_BASE,)).fetchone()[0] + 1
            sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM star_gifts").fetchone()[0]
            total = int(info.get("availability_total") or 0) if info.get("limited") else 0
            stars = int(info["stars"])
            conn.execute(
                "INSERT INTO star_gifts (id, gkey, title, emoji, stars, convert_stars, upgrade_stars, total, remains, "
                "require_premium, birthday, sticker_id, sort) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (gid, gkey, info.get("title") or alt, alt, stars,
                 int(info.get("convert_stars") or stars * gifts.CONVERT_PERMILLE // 1000),
                 int(info.get("upgrade_stars") or 0), total, total,
                 int(info.get("require_premium", False)), int(info.get("birthday", False)), sticker, sort))
            conn.commit()
            imported += 1
            skipped -= 0
        up = info.get("upgrade") or {}
        models = [(m["name"], _gift_doc(gdir / m["file"]), m["rarity"]) for m in up.get("models", []) if (gdir / m["file"]).exists()]
        pats = [(m["name"], _gift_doc(gdir / m["file"]), m["rarity"]) for m in up.get("patterns", []) if (gdir / m["file"]).exists()]
        have = conn.execute("SELECT COUNT(*) FROM star_gift_attrs WHERE gift_id=? AND kind='model'", (gid,)).fetchone()[0]
        have_p = conn.execute("SELECT COUNT(*) FROM star_gift_attrs WHERE gift_id=? AND kind='pattern'", (gid,)).fetchone()[0]
        if models and (not row or have != len(models) or have_p != len(pats)):
            gifts.import_real_attrs(gid, models, pats)
            attrs_done += 1
    logger.success(f"Gifts: imported {imported}, existing {skipped}, upgrade attributes set for {attrs_done}")


def import_chat_themes(data_dir: Path) -> None:
    """Chat themes downloaded by tools/download/chat_themes.py -> imported_chat_themes (emoticon, title, day / night
    settings, wallpaper files with previews).  The work is done in velkryn/methods/account/chat_theme_import.py (the
    server runs it too on start when themes are missing).  Re-running replaces the themes with the same emoticon."""
    from velkryn.methods.account import chat_theme_import
    chat_theme_import.import_chat_themes(data_dir)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--only", choices=["reactions", "stickersets", "emoji_groups", "gifts", "chat_themes"], default=None)
    args = ap.parse_args()

    db.init_db()

    if args.only in (None, "reactions"):
        import_reactions(args.data_dir)
    if args.only in (None, "stickersets"):
        import_stickersets(args.data_dir)
    if args.only in (None, "gifts"):
        import_gifts(args.data_dir)
    if args.only in (None, "chat_themes"):
        import_chat_themes(args.data_dir)
    if args.only in (None, "emoji_groups"):
        import_emoji_groups(args.data_dir)


if __name__ == "__main__":
    main()
