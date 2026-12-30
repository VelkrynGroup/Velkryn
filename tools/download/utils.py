"""Shared helpers for the data-download scripts: download_reactions.py,
download_system_stickerset.py, download_chat_themes.py and
download_emoji_groups.py.

These scripts log into the REAL Telegram servers with Telethon (using your
own api_id/api_hash from https://my.telegram.org) to pull public catalogue
data - reaction animations, system sticker sets, chat-theme wallpapers -
that velkryn has no way to invent on its own.

`ensure_logged_in()` performs a QR-code login if the session isn't yet
authorized - Telegram no longer delivers login codes to third-party clients
over SMS, so QR is the only reliable flow.
"""
from __future__ import annotations

import asyncio
import base64
import getpass
import io
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.tl.tlobject import TLObject
from telethon.tl.types import Document

try:
    import qrcode
except ImportError:  # pragma: no cover
    qrcode = None


# Telegram doesn't always set a useful mime_type on these system documents
# (some arrive as application/octet-stream), so fall back to the file name's
# own extension when present, and finally to a generic blob extension.
_MIME_EXT = {
    "image/webp": "webp",
    "image/png": "png",
    "image/jpeg": "jpg",
    "application/x-tgsticker": "tgs",
    "video/webm": "webm",
    "video/mp4": "mp4",
    "application/x-tgwallpattern": "tgv",
}


def _ext_for(document: Document) -> str:
    for attr in (document.attributes or []):
        name = getattr(attr, "file_name", None)
        if name and "." in name:
            return name.rsplit(".", 1)[-1].lower()
    mime = getattr(document, "mime_type", None) or ""
    return _MIME_EXT.get(mime, "bin")


def tl_to_dict(obj: Any) -> Any:
    """Рекурсивно превращает TLObject в JSON-совместимый dict/list.

    Замена pyrogram.TLObject.default(): Telethon'овский .to_dict() оставляет
    bytes как есть и не добавляет поле ``_`` с именем типа, а нам это нужно.
    Дополнительно приводит datetime/date -> ISO-8601, чтобы json.dump не
    падал на полях вроде Theme.date / Document.date.
    """
    if isinstance(obj, TLObject):
        out = {"_": obj.__class__.__name__}
        for key, value in obj.__dict__.items():
            out[key] = tl_to_dict(value)
        return out
    if isinstance(obj, (bytes, bytearray)):
        return base64.b64encode(bytes(obj)).decode()
    if isinstance(obj, datetime):
        if obj.tzinfo is None:
            obj = obj.replace(tzinfo=timezone.utc)
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, (list, tuple)):
        return [tl_to_dict(item) for item in obj]
    if isinstance(obj, dict):
        return {k: tl_to_dict(v) for k, v in obj.items()}
    return obj


def _render_qr_terminal(url: str) -> None:
    """Render a QR code as ASCII blocks in the terminal."""
    if qrcode is None:
        print(url)
        return
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    # invert=True prints dark modules as blocks - much better contrast in
    # most terminals than the default (which assumes a white background).
    qr.print_ascii(invert=True)


async def ensure_logged_in(client: TelegramClient) -> None:
    """Make sure the Telethon client is authorized, doing QR login if needed.

    Telegram no longer sends login codes to third-party clients via SMS, so
    the QR flow is the only reliable option. After a successful scan the
    session file is saved by Telethon automatically, and subsequent runs
    skip this function entirely.
    """
    if await client.is_user_authorized():
        return

    qr_login = await client.qr_login()

    try:
        while True:
            print()
            print("=" * 56)
            print(" Отсканируйте QR-код в Telegram:")
            print("   Настройки → Устройства → Подключить устройство")
            print("=" * 56)
            print()
            _render_qr_terminal(qr_login.url)
            print()
            print("Ожидание сканирования… (Ctrl+C для отмены)")

            try:
                await qr_login.wait(timeout=25)
                break  # scanned & accepted
            except asyncio.TimeoutError:
                print("\n⏱ QR истёк, генерирую новый…")
                await qr_login.recreate()
    except SessionPasswordNeededError:
        password = getpass.getpass("\nОблачный пароль (2FA): ")
        await client.sign_in(password=password)

    if not await client.is_user_authorized():
        raise RuntimeError("Авторизация не завершена — QR так и не был подтверждён")

    logger.success("Вход выполнен, сессия сохранена")


async def download_document(
    client: TelegramClient,
    idx: int,
    document: Any,
    out_dir: Path,
    suffix: str = "",
) -> Optional[Path]:
    """Download one raw Document to ``<out_dir>/<idx><suffix>.<ext>``.

    ``suffix`` disambiguates several documents that share the same ``idx``
    (a reaction has up to 7 animations, all downloaded for the same index).
    """
    if document is None:
        return None
    if not isinstance(document, Document):
        logger.warning(f"Skipping non-document media #{idx}{suffix}: {document!r}")
        return None

    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{idx}{suffix}.{_ext_for(document)}"

    buf = io.BytesIO()
    try:
        await client.download_media(document, file=buf)
    except Exception as exc:
        logger.error(f"Failed to download document #{idx}{suffix} (id={document.id}): {exc}")
        return None

    raw = buf.getvalue()
    if not raw:
        logger.error(f"Empty payload for document #{idx}{suffix} (id={document.id})")
        return None

    dest.write_bytes(raw)
    logger.info(f"  -> saved {dest.name} ({len(raw)} bytes)")
    return dest


class ClientCachedMediaSessions(TelegramClient):
    """Pyrogram-совместимая обёртка над TelegramClient.

    Сохраняем старую сигнатуру ``name`` / ``workdir``, чтобы
    download_system_stickerset.py (и будущие скрипты) не приходилось править.
    Telethon сам пулит соединения на один инстанс клиента, так что паттерн
    "один клиент — много загрузок" продолжает работать как в Pyrogram-версии.
    """

    def __init__(self, name=None, api_id=None, api_hash=None, workdir=None,
                 session=None, **kwargs):
        if session is None:
            base = Path(workdir) if workdir else Path(".")
            base.mkdir(parents=True, exist_ok=True)
            session = str(base / f"{name or 'telegram'}.session")
        super().__init__(session, api_id, api_hash, **kwargs)
