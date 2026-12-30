import argparse
import asyncio
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from loguru import logger
from telethon import TelegramClient
from telethon.tl.functions.messages import GetAvailableReactionsRequest

from utils import download_document, ensure_logged_in, tl_to_dict


class ArgsNamespace(SimpleNamespace):
    api_id: int
    api_hash: str
    data_dir: Path


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", required=True, type=int)
    parser.add_argument("--api-hash", required=True, type=str)
    parser.add_argument("--data-dir", type=Path, default=Path("./data").resolve())
    args = parser.parse_args(namespace=ArgsNamespace())

    reactions_dir = args.data_dir / "reactions"
    if reactions_dir.exists():
        shutil.rmtree(reactions_dir)
    reactions_dir.mkdir(parents=True, exist_ok=True)

    with open(reactions_dir / ".gitignore", "w") as f:
        f.write("*\n")

    secrets_dir = args.data_dir / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    session_path = str(secrets_dir / "telegram")

    # ВАЖНО: не `async with` — он вызывает start(), который спрашивает телефон/код.
    client = TelegramClient(session_path, args.api_id, args.api_hash)
    await client.connect()
    try:
        await ensure_logged_in(client)  # ← QR-вход, если сессии ещё нет

        result = await client(GetAvailableReactionsRequest(hash=0))
        reactions = result.reactions
        logger.info(f"Got {len(reactions)} reactions")

        for idx, reaction in enumerate(reactions):
            logger.info(f'Downloading reaction "{reaction.title}" ("{reaction.reaction}")')
            for field, sticker in (
                    ("static", reaction.static_icon), ("appear", reaction.appear_animation),
                    ("select", reaction.select_animation), ("center", reaction.center_icon),
                    ("activate", reaction.activate_animation), ("effect", reaction.effect_animation),
                    ("around", reaction.around_animation),
            ):
                if sticker is None:
                    continue
                await download_document(client, idx, sticker, reactions_dir, suffix=f"_{field}")

            with open(reactions_dir / f"{idx}.json", "w") as f:
                reaction_json = tl_to_dict(reaction)
                reaction_json["_index"] = idx
                json.dump(reaction_json, f, indent=4, ensure_ascii=False)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
