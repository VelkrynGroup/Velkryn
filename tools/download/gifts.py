"""Скачивает каталог подарков (payments.getStarGifts) с настоящего Telegram своим аккаунтом.

Сохраняет в <data-dir>/gifts/: <idx>.json (параметры подарка) и <idx>_sticker.<ext> (анимация).
Дальше: python3 tools/import_downloaded_assets.py --only gifts

Запуск (из корня проекта, api_id/api_hash со своего my.telegram.org; сессия общая с другими скриптами):
    python3 tools/download/gifts.py --api-id 123 --api-hash abc
Качает: стикер каждого подарка + ВСЕ модели / узоры / фоны для апгрейда (payments.getStarGiftUpgradeAttributes,
фолбэк - getStarGiftUpgradePreview). Раскладка в <data-dir>/gifts/:
    <idx>.json                 - параметры подарка (+ "upgrade": {models, patterns, backdrops} с именами/редкостью)
    <idx>_sticker.<ext>        - анимация подарка
    <idx>_model<N>.<ext>       - модель N для апгрейда;  <idx>_pattern<N>.<ext> - узор N
    backdrops.json             - все фоны (backdrop_id, цвета, редкость), общие для всех подарков
Файлы уже скачанные при прошлом запуске не качаются повторно (докачка), каталог не стирается.
Уникальные подарки пропускаются.
"""
import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from loguru import logger
from telethon import TelegramClient
from telethon.tl.functions.payments import GetStarGiftsRequest

from utils import download_document, ensure_logged_in, _ext_for

try:  # зависит от версии Telethon
    from telethon.tl.functions.payments import GetStarGiftUpgradeAttributesRequest
except ImportError:  # pragma: no cover
    GetStarGiftUpgradeAttributesRequest = None
try:
    from telethon.tl.functions.payments import GetStarGiftUpgradePreviewRequest
except ImportError:  # pragma: no cover
    GetStarGiftUpgradePreviewRequest = None

RARITY_TIERS = {"StarGiftAttributeRarityUncommon": 50, "StarGiftAttributeRarityRare": 20,
                "StarGiftAttributeRarityEpic": 10, "StarGiftAttributeRarityLegendary": 5}


def rarity_permille(r) -> int:
    if r is None:
        return 100
    pm = getattr(r, "permille", None)
    if pm is not None:
        return int(pm)
    return RARITY_TIERS.get(r.__class__.__name__, 100)


async def fetch_attributes(client, gift_id: int) -> list:
    """Все атрибуты апгрейда подарка (модели/узоры/фоны). Пусто, если Telegram не отдал."""
    for req_cls, field in ((GetStarGiftUpgradeAttributesRequest, "attributes"),
                           (GetStarGiftUpgradePreviewRequest, "sample_attributes")):
        if req_cls is None:
            continue
        for attempt in range(3):
            try:
                res = await client(req_cls(gift_id=gift_id))
                return list(getattr(res, field, None) or [])
            except Exception as exc:  # FloodWait и т.п.
                wait = getattr(exc, "seconds", None)
                if wait:
                    logger.warning(f"flood wait {wait}s")
                    await asyncio.sleep(min(int(wait) + 1, 120))
                    continue
                logger.warning(f"gift {gift_id}: {req_cls.__name__} failed: {exc}")
                break
    return []


async def save_doc(client, idx, doc, out_dir: Path, suffix: str):
    """Качает документ, если файла ещё нет."""
    if doc is None:
        return None
    ext = _ext_for(doc)
    ready = out_dir / f"{idx}{suffix}.{ext}"
    if ready.exists() and ready.stat().st_size:
        return ready
    return await download_document(client, idx, doc, out_dir, suffix)


class ArgsNamespace(SimpleNamespace):
    api_id: int
    api_hash: str
    data_dir: Path


async def download_upgrade(client, idx: int, gift_id: int, out_dir: Path, backdrops: dict) -> dict:
    models, patterns = [], []
    for a in await fetch_attributes(client, gift_id):
        kind = a.__class__.__name__
        if kind == "StarGiftAttributeModel":
            n = len(models)
            path = await save_doc(client, idx, a.document, out_dir, f"_model{n}")
            if path:
                models.append({"n": n, "name": a.name, "rarity": rarity_permille(a.rarity), "file": path.name})
        elif kind == "StarGiftAttributePattern":
            n = len(patterns)
            path = await save_doc(client, idx, a.document, out_dir, f"_pattern{n}")
            if path:
                patterns.append({"n": n, "name": a.name, "rarity": rarity_permille(a.rarity), "file": path.name})
        elif kind == "StarGiftAttributeBackdrop":
            backdrops[a.backdrop_id] = {
                "backdrop_id": a.backdrop_id, "name": a.name, "center_color": a.center_color,
                "edge_color": a.edge_color, "pattern_color": a.pattern_color, "text_color": a.text_color,
                "rarity": rarity_permille(a.rarity)}
    logger.info(f"gift {gift_id}: {len(models)} models, {len(patterns)} patterns")
    return {"models": models, "patterns": patterns}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api-id", required=True, type=int)
    parser.add_argument("--api-hash", required=True, type=str)
    parser.add_argument("--data-dir", type=Path, default=Path("./data").resolve())
    args = parser.parse_args(namespace=ArgsNamespace())

    out_dir = args.data_dir / "gifts"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / ".gitignore").write_text("*\n")

    secrets_dir = args.data_dir / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)

    client = TelegramClient(str(secrets_dir / "telegram"), args.api_id, args.api_hash)
    await client.connect()
    try:
        await ensure_logged_in(client)
        result = await client(GetStarGiftsRequest(hash=0))
        gifts = [g for g in result.gifts if g.__class__.__name__ == "StarGift" and True]
        logger.info(f"Got {len(gifts)} gifts ({len(result.gifts)} total in the answer)")
        backdrops: dict = {}
        for idx, g in enumerate(gifts):
            path = await save_doc(client, idx, g.sticker, out_dir, "_sticker")
            if path is None:
                logger.warning(f"gift {g.id}: sticker not downloaded, skipping")
                continue
            info = {
                "_index": idx, "id": g.id, "title": getattr(g, "title", None), "stars": g.stars,
                "convert_stars": g.convert_stars, "upgrade_stars": getattr(g, "upgrade_stars", None),
                "limited": bool(getattr(g, "limited", False)), "sold_out": bool(getattr(g, "sold_out", False)),
                "availability_total": getattr(g, "availability_total", None),
                "availability_remains": getattr(g, "availability_remains", None),
                "require_premium": bool(getattr(g, "require_premium", False)),
                "birthday": bool(getattr(g, "birthday", False)),
                "alt": next((a.alt for a in (g.sticker.attributes or []) if hasattr(a, "alt")), None),
            }
            if info["upgrade_stars"]:
                info["upgrade"] = await download_upgrade(client, idx, g.id, out_dir, backdrops)
            (out_dir / f"{idx}.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        (out_dir / "backdrops.json").write_text(
            json.dumps(sorted(backdrops.values(), key=lambda b: b["backdrop_id"]), ensure_ascii=False, indent=2),
            encoding="utf-8")
        logger.success(f"Saved to {out_dir} ({len(backdrops)} backdrops)")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
