import argparse
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from loguru import logger
from telethon import TelegramClient
from telethon.tl.functions.messages import (
    GetEmojiGroupsRequest,
    GetEmojiProfilePhotoGroupsRequest,
    GetEmojiStatusGroupsRequest,
)

try:
    from telethon.tl.functions.messages import GetEmojiStickerGroupsRequest
    _HAS_STICKER_GROUPS = True
except ImportError:  # старый Telethon без messages.getEmojiStickerGroups
    GetEmojiStickerGroupsRequest = None  # type: ignore[assignment]
    _HAS_STICKER_GROUPS = False

from utils import ensure_logged_in, tl_to_dict


GROUPS = []
if _HAS_STICKER_GROUPS:
    GROUPS.append(("sticker_groups", GetEmojiStickerGroupsRequest(hash=0)))
GROUPS.extend([
    ("groups", GetEmojiGroupsRequest(hash=0)),
    ("status_groups", GetEmojiStatusGroupsRequest(hash=0)),
    ("profile_photo_groups", GetEmojiProfilePhotoGroupsRequest(hash=0)),
])


class ArgsNamespace(SimpleNamespace):
    api_id: int
    api_hash: str
    data_dir: Path


async def extract_emoji_groups(client: TelegramClient, out_dir: Path) -> None:
    for name, req in GROUPS:
        groups = await client(req)
        logger.success(f"Got emoji group {name!r}")
        with open(out_dir / f"{name}.json", "w") as f:
            json.dump(tl_to_dict(groups), f, indent=4, ensure_ascii=False)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", required=True, type=int, help="Telegram api id")
    parser.add_argument("--api-hash", required=True, type=str, help="Telegram api hash")
    parser.add_argument("--data-dir", type=Path,
                        help="Path to data directory to where emoji groups will be download",
                        default=Path("./data").resolve())
    args = parser.parse_args(namespace=ArgsNamespace())

    out_dir = args.data_dir / "emoji_groups"
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(out_dir / ".gitignore", "w") as f:
        f.write("*\n")

    secrets_dir = args.data_dir / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    session_path = str(secrets_dir / "telegram")

    client = TelegramClient(session_path, args.api_id, args.api_hash)
    await client.connect()
    try:
        await ensure_logged_in(client)
        await extract_emoji_groups(client, out_dir)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())