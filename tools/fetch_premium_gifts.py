"""Download the official "Premium Gifts" sticker set (the animations of the Gift Premium sheet / gift messages)
from real Telegram and import it straight into velkryn's database - one command, no separate steps.

Usage (from the project root; stop the server first or let it run - SQLite handles it, but restart afterwards):

    python3 tools/fetch_premium_gifts.py --api-id 12345 --api-hash abcdef...

Login is by QR code on the first run (Settings -> Devices -> Link Desktop Device); the session is cached in
data/secrets. Files are kept in data/stickersets/premium_gifts/, so a re-run only downloads what is missing.
Options:  --data-dir PATH   (default ./data)      --force   re-import even if the set is already in the DB
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "download"))

from loguru import logger
from telethon.tl.types import InputStickerSetPremiumGifts

import velkryn.db as db
import velkryn.methods.db.sticker_db as sdb
from import_downloaded_assets import import_stickersets
from stickerset import download_stickerset
from utils import ClientCachedMediaSessions, ensure_logged_in

SET_DIR_NAME = "premium_gifts"      # key in import_downloaded_assets.SYSTEM_SET_KEYS -> inputStickerSetPremiumGifts


async def download(api_id: int, api_hash: str, data_dir: Path) -> Path:
    out_dir = data_dir / "stickersets" / SET_DIR_NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "stickersets" / ".gitignore").write_text("*\n")
    client = ClientCachedMediaSessions(name="telegram", api_id=api_id, api_hash=api_hash,
                                       workdir=str(data_dir / "secrets"))
    await client.connect()
    try:
        await ensure_logged_in(client)
        await download_stickerset(client, out_dir, InputStickerSetPremiumGifts(), SET_DIR_NAME)
    finally:
        await client.disconnect()
    return out_dir


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api-id", required=True, type=int)
    ap.add_argument("--api-hash", required=True)
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--force", action="store_true", help="delete the already imported set and import it again")
    args = ap.parse_args()
    data_dir = args.data_dir.resolve()

    out_dir = asyncio.run(download(args.api_id, args.api_hash, data_dir))
    if not (out_dir / "set.json").exists():
        logger.error("Download incomplete (no set.json) - run the script again")
        sys.exit(1)

    db.init_db()
    if args.force:
        row = sdb.get_system_set("inputStickerSetPremiumGifts")
        if row is not None and row["owner_id"] is None:
            sdb.delete_set(row["id"])
            logger.info(f"Deleted old import {row['short_name']!r}")
    import_stickersets(data_dir, only={SET_DIR_NAME})

    row = sdb.get_system_set("inputStickerSetPremiumGifts")
    if row is None:
        logger.error("The set was NOT imported - see the messages above")
        sys.exit(1)
    logger.success(f"Done: {row['short_name']!r}, {sdb.set_count(row['id'])} stickers. Restart the server.")


if __name__ == "__main__":
    main()
