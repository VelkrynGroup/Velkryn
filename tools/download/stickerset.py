import argparse
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from loguru import logger
from telethon import TelegramClient
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import (
    Document,
    InputStickerSetAnimatedEmoji,
    InputStickerSetAnimatedEmojiAnimations,
    InputStickerSetDice,
    InputStickerSetEmojiDefaultStatuses,
    InputStickerSetEmojiDefaultTopicIcons,
    InputStickerSetEmojiGenericAnimations,
    InputStickerSetID,
    InputStickerSetPremiumGifts,
    InputStickerSetShortName,
)
from telethon.tl.types.messages import StickerSet as MessagesStickerSet

from utils import ClientCachedMediaSessions, download_document, ensure_logged_in, tl_to_dict


InputStickerSet = (InputStickerSetID | InputStickerSetAnimatedEmoji | InputStickerSetDice
                   | InputStickerSetAnimatedEmojiAnimations | InputStickerSetEmojiGenericAnimations
                   | InputStickerSetEmojiDefaultStatuses | InputStickerSetEmojiDefaultTopicIcons
                   | InputStickerSetPremiumGifts | InputStickerSetShortName)


to_download = [
    ("animated_emoji", InputStickerSetAnimatedEmoji()),
    ("dice_basketball", InputStickerSetDice(emoticon="\U0001F3C0")),
    ("dice_die", InputStickerSetDice(emoticon="\U0001F3B2")),
    ("dice_target", InputStickerSetDice(emoticon="\U0001F3AF")),
    ("dice_football1", InputStickerSetDice(emoticon="\u26bd")),
    ("dice_football2", InputStickerSetDice(emoticon="\u26bd\ufe0f")),
    ("dice_slotmachine", InputStickerSetDice(emoticon="\U0001F3B0")),
    ("dice_bowling", InputStickerSetDice(emoticon="\U0001F3B3")),
    ("emoji_animations", InputStickerSetAnimatedEmojiAnimations()),
    ("generic_animations", InputStickerSetEmojiGenericAnimations()),
    ("user_statuses", InputStickerSetEmojiDefaultStatuses()),
    ("topic_icons", InputStickerSetEmojiDefaultTopicIcons()),
    ("emoji_categories", InputStickerSetShortName(short_name="EmojiCategories")),
    ("restricted_emoji", InputStickerSetShortName(short_name="RestrictedEmoji")),
    ("premium_gifts", InputStickerSetPremiumGifts()),
]


class ArgsNamespace(SimpleNamespace):
    api_id: int
    api_hash: str
    data_dir: Path
    clean: bool


async def download_stickerset(
    client: TelegramClient, out_dir: Path, stickerset: InputStickerSet, set_type: str,
) -> None:
    info_file = out_dir / "set.json"

    def _have_all(n: int) -> bool:
        return all(any(out_dir.glob(f"{i}.*")) for i in range(n))

    existing_hash = 0
    if info_file.exists():
        with open(info_file) as f:
            set_info = json.load(f)
        existing_hash = set_info["set"]["hash"]
        # "up to date" only when EVERY file is really on disk (an earlier run may have lost some downloads)
        if not _have_all(len(set_info.get("documents", []))):
            existing_hash = 0

    sticker_set: MessagesStickerSet = await client(
        GetStickerSetRequest(stickerset=stickerset, hash=0),
    )

    if existing_hash == sticker_set.set.hash:
        logger.success(f"Stickerset {set_type!r} is already up-to-date")
        return

    docs = cast(list[Document], sticker_set.documents)
    logger.success(f"Got {len(docs)} stickers for stickerset {set_type!r}")
    failed = []
    for idx, doc in enumerate(docs):
        for old in out_dir.glob(f"{idx}.*"):     # a stale file of an older version would win in the importer
            old.unlink()
        path = None
        for attempt in range(3):
            logger.info(f"Downloading sticker {doc.id} (#{idx}, try {attempt + 1})")
            path = await download_document(client, idx, doc, out_dir)
            if path is not None:
                break
            await asyncio.sleep(1 + attempt)
        if path is None:
            failed.append(idx)

    if failed:
        # no set.json = the next run starts over instead of calling the set "up-to-date"
        logger.error(f"Stickerset {set_type!r}: {len(failed)} of {len(docs)} files failed (#{failed[:20]}) - "
                     f"set.json NOT written, run the script again")
        if info_file.exists():
            info_file.unlink()
        return

    with open(info_file, "w") as f:
        json.dump(tl_to_dict(sticker_set), f, indent=4, ensure_ascii=False)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", required=True, type=int, help="Telegram api id")
    parser.add_argument("--api-hash", required=True, type=str, help="Telegram api hash")
    parser.add_argument("--clean", action="store_true", help="Clean target directory before downloading")
    parser.add_argument("--data-dir", type=Path,
                        help="Path to data directory to where stickersets will be download",
                        default=Path("./data").resolve())
    args = parser.parse_args(namespace=ArgsNamespace())

    out_dir = args.data_dir / "stickersets"
    if args.clean and out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(out_dir / ".gitignore", "w") as f:
        f.write("*\n")

    client = ClientCachedMediaSessions(
        name="telegram", api_id=args.api_id, api_hash=args.api_hash,
        workdir=str(args.data_dir / "secrets"),
    )
    await client.connect()
    try:
        await ensure_logged_in(client)
        for set_type, input_set in to_download:
            set_out_dir = out_dir / set_type
            set_out_dir.mkdir(parents=True, exist_ok=True)
            await download_stickerset(client, set_out_dir, input_set, set_type)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())