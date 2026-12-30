import argparse
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from loguru import logger
from telethon import TelegramClient
from telethon.tl.functions.account import GetChatThemesRequest
from telethon.tl.types import Theme, ThemeSettings, WallPaper
from telethon.tl.types.account import Themes

from utils import download_document, ensure_logged_in, tl_to_dict


class ArgsNamespace(SimpleNamespace):
    api_id: int
    api_hash: str
    data_dir: Path


async def extract_chat_themes(client: TelegramClient, out_dir: Path) -> None:
    themes: Themes = await client(GetChatThemesRequest(hash=0))
    logger.info(f"Got {len(themes.themes)} themes")
    for idx, theme in enumerate(cast(list[Theme], themes.themes)):
        logger.info(f'Downloading theme "{theme.title}"')
        for settings_idx, settings in enumerate(cast(list[ThemeSettings], theme.settings)):
            if settings.wallpaper is not None:
                # suffix: a theme can have several ThemeSettings (day/night
                # variants) that would otherwise collide onto the same path.
                await download_document(
                    client, idx, cast(WallPaper, settings.wallpaper).document, out_dir,
                    suffix=f"_{settings_idx}",
                )

        with open(out_dir / f"{idx}.json", "w") as f:
            json.dump(tl_to_dict(theme), f, indent=4, ensure_ascii=False)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", required=True, type=int, help="Telegram api id")
    parser.add_argument("--api-hash", required=True, type=str, help="Telegram api hash")
    parser.add_argument("--data-dir", type=Path,
                        help="Path to data directory to where chat themes will be download",
                        default=Path("./data").resolve())
    args = parser.parse_args(namespace=ArgsNamespace())

    out_dir = args.data_dir / "chat_themes"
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
        await extract_chat_themes(client, out_dir)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())