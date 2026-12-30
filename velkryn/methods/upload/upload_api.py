"""upload.* RPC layer.

  upload.saveFilePart / saveBigFilePart   validated chunk storage
  upload.getFile                          chunked download (all location kinds
                                          __main__ can resolve)
  upload.getFileHashes                    SHA-256 per 128 KiB block
  upload.getWebFile                       files published with
                                          upload_db.add_web_file, album art of
                                          an audio document (embedded ID3 cover
                                          or stored thumbnail)
  upload.getCdnFile / reuploadCdnFile / getCdnFileHashes
                                          full CDN (see methods/upload/cdn.py);
                                          off by default - then every token is
                                          invalid (FILE_TOKEN_INVALID)

Storage: velkryn/methods/db/upload_db.py (+ the existing file_parts / media_files tables).
Helpers living in __main__'s closure (current_user, locate_file, ...) are
injected by `register`.
"""
from __future__ import annotations

import asyncio
import hashlib
import time

from loguru import logger

from velkryn.tl import TL
import velkryn.methods.premium.premium as premium
import velkryn.db as db
import velkryn.methods.db.upload_db as udb
import velkryn.methods.upload.maprender as maprender
import velkryn.methods.upload.cdn as cdn

KIB = 1024
MIB = 1024 * KIB

PART_SIZE_MAX = 512 * KIB           # largest legal chunk
MAX_SMALL_PARTS = 3000              # upload.saveFilePart: file_part in [0, 3000)
MAX_BIG_PARTS = 8000                # upload.saveBigFilePart: 8000 * 512 KiB = 4 GiB
GET_FILE_LIMIT_MAX = MIB            # upload.getFile / getWebFile: limit <= 1 MiB
HASH_BLOCK = 128 * KIB              # FileHash block size
MAX_HASHES_PER_CALL = 4096

# InputFileLocation kinds upload.getFile can serve.
SUPPORTED_FILE_LOCATIONS = (
    "inputPhotoFileLocation",
    "inputPeerPhotoFileLocation",
    "inputDocumentFileLocation",
    "inputStickerSetThumb",
    "inputSecureFileLocation",      # Telegram Passport files (owner only)
    "inputEncryptedFileLocation",   # files of secret chats (participants only)
)

# upload.getFile only (no hashes): one-second segments of a live stream (RTMP calls / live stories)
GET_FILE_LOCATIONS = SUPPORTED_FILE_LOCATIONS + ("inputGroupCallStream",)

_OK = {"_": "boolTrue"}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def _int(obj, name: str, default: int = 0) -> int:
    value = getattr(obj, name, None)
    return default if value is None else int(value)


# ---------------------------------------------------------------------------
# pure helpers (unit-testable)
# ---------------------------------------------------------------------------

def check_part(file_part: int, data: bytes, total_parts: int | None, max_big: int = MAX_BIG_PARTS) -> str | None:
    """Validate one uploaded chunk; returns an RPC error message or None.
    `total_parts` is None for upload.saveFilePart (size of the file unknown)."""
    big = total_parts is not None
    if file_part < 0 or file_part >= (MAX_BIG_PARTS if big else MAX_SMALL_PARTS):
        return "FILE_PART_INVALID"
    if big:
        if total_parts < 1 or total_parts > max_big:
            return "FILE_PARTS_INVALID"
        if file_part >= total_parts:
            return "FILE_PART_INVALID"
    if not data:
        return "FILE_PART_EMPTY"
    if len(data) > PART_SIZE_MAX:
        return "FILE_PART_TOO_BIG"
    # Every part but the last must have a size that divides 512 KiB and is a
    # multiple of 1 KiB. For a big file the last part is known.
    if big and file_part != total_parts - 1:
        if len(data) % KIB or PART_SIZE_MAX % len(data):
            return "FILE_PART_SIZE_INVALID"
    return None


def check_range(offset: int, limit: int, limit_max: int = GET_FILE_LIMIT_MAX) -> str | None:
    if offset < 0:
        return "OFFSET_INVALID"
    if limit <= 0 or limit > limit_max:
        return "LIMIT_INVALID"
    return None


def file_hashes(data: bytes, offset: int) -> list[dict]:
    """FileHash dicts (SHA-256 per 128 KiB block) for `data` from `offset`."""
    out = []
    pos = offset
    while pos < len(data) and len(out) < MAX_HASHES_PER_CALL:
        chunk = data[pos : pos + HASH_BLOCK]
        out.append(
            {
                "_": "fileHash",
                "offset": pos,
                "limit": len(chunk),
                "hash": hashlib.sha256(chunk).digest(),
            }
        )
        pos += HASH_BLOCK
    return out


def _syncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _skip_terminated(buf: bytes, pos: int, encoding: int) -> int:
    """Index right after a NUL-terminated string in the given ID3 text
    encoding (0/3: 1-byte terminator, 1/2: 2-byte, 2-aligned)."""
    if encoding in (0, 3):
        end = buf.find(b"\x00", pos)
        return len(buf) if end < 0 else end + 1
    while pos + 1 < len(buf):
        if buf[pos] == 0 and buf[pos + 1] == 0:
            return pos + 2
        pos += 2
    return len(buf)


def id3_cover(data: bytes) -> tuple[bytes, str] | None:
    """Embedded cover art of an MP3 (ID3v2.2/2.3/2.4 APIC/PIC frame) as
    (image bytes, mime type), or None."""
    if len(data) < 10 or data[:3] != b"ID3":
        return None
    version = data[3]
    if version not in (2, 3, 4):
        return None
    flags = data[5]
    size = _syncsafe(data[6:10])
    body = data[10 : 10 + size]
    pos = 0
    if version >= 3 and flags & 0x40:  # extended header
        if len(body) < 4:
            return None
        ext = _syncsafe(body[:4]) if version == 4 else int.from_bytes(body[:4], "big") + 4
        pos = ext
    head = 6 if version == 2 else 10
    while pos + head <= len(body):
        frame_id = body[pos : pos + (3 if version == 2 else 4)]
        if not frame_id.strip(b"\x00"):
            break  # padding
        if version == 2:
            fsize = int.from_bytes(body[pos + 3 : pos + 6], "big")
        elif version == 3:
            fsize = int.from_bytes(body[pos + 4 : pos + 8], "big")
        else:
            fsize = _syncsafe(body[pos + 4 : pos + 8])
        content = body[pos + head : pos + head + fsize]
        pos += head + fsize
        if frame_id not in (b"APIC", b"PIC"):
            continue
        if len(content) < 4:
            continue
        encoding = content[0]
        if frame_id == b"PIC":
            fmt = content[1:4].decode("latin-1").lower()
            mime = "image/png" if fmt == "png" else "image/jpeg"
            p = 4
        else:
            end = content.find(b"\x00", 1)
            if end < 0:
                continue
            mime = content[1:end].decode("latin-1").lower() or "image/jpeg"
            if mime == "image/jpg":
                mime = "image/jpeg"
            p = end + 1
        p += 1  # picture type
        p = _skip_terminated(content, p, encoding)
        image = content[p:]
        if image:
            return image, mime
    return None


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    # ------------------------------------------------------------- uploads

    @on("upload.saveFilePart")
    async def save_file_part(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        data = bytes(o.bytes or b"")
        problem = check_part(_int(o, "file_part"), data, None)
        if problem:
            return err(400, problem)
        if not udb.save_part(o.file_id, o.file_part, data, 0, big=False, owner_id=me["id"]):
            return err(400, "FILE_PART_INVALID")
        return _OK

    @on("upload.saveBigFilePart")
    async def save_big_file_part(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        data = bytes(o.bytes or b"")
        total = _int(o, "file_total_parts")
        problem = check_part(_int(o, "file_part"), data, total, premium.limit(me["id"], "upload_max_fileparts"))
        if problem:
            return err(400, problem)
        if not udb.save_part(o.file_id, o.file_part, data, total, big=True, owner_id=me["id"]):
            return err(400, "FILE_PARTS_INVALID")
        return _OK

    # ----------------------------------------------------------- downloads

    def not_found():
        return err(400, "LOCATION_INVALID")

    @on("upload.getFile")
    async def get_file(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        loc = o.location
        if loc is None or loc._ not in GET_FILE_LOCATIONS:
            return not_found()
        offset, limit = _int(o, "offset"), _int(o, "limit")
        problem = check_range(offset, limit)
        if problem:
            return err(400, problem)

        if loc._ == "inputGroupCallStream":
            from velkryn.methods.phone import groupcalls
            seg, seg_err = groupcalls.stream_part(me, loc)
            if seg is None:
                return err(400 if seg_err != "GROUPCALL_FORBIDDEN" else 403, seg_err)
            return {"_": "upload.file", "type": helpers.storage_file_type_tl("video/mp4"),
                    "mtime": int(time.time()), "bytes": seg[offset : offset + limit]}

        file_bytes, mime_type = helpers.locate_file(loc, me)
        if not file_bytes:
            if loc._ == "inputDocumentFileLocation":
                # a client asking for a document that is gone is almost always working from a cached list
                # (chat themes, stickers) made before the document was re-imported
                logger.warning(f"[files] getFile: document {getattr(loc, 'id', None)} "
                               f"thumb_size={getattr(loc, 'thumb_size', '')!r} not found")
            return not_found()

        if cdn.want_redirect(loc, len(file_bytes), getattr(o, "cdn_supported", False)):
            return cdn.make_redirect(me["id"], loc, file_bytes, mime_type)

        # Clients page through a file with growing `offset` until a reply is
        # shorter than `limit`; past the end the answer is simply empty.
        chunk = file_bytes[offset : offset + limit]
        return {
            "_": "upload.file",
            "type": helpers.storage_file_type_tl(mime_type),
            "mtime": int(time.time()),
            "bytes": chunk,
        }

    @on("upload.getFileHashes")
    async def get_file_hashes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        loc = o.location
        if loc is None or loc._ not in SUPPORTED_FILE_LOCATIONS:
            return not_found()
        offset = _int(o, "offset")
        if offset < 0:
            return err(400, "OFFSET_INVALID")
        file_bytes, _mime = helpers.locate_file(loc, me)
        if not file_bytes:
            return not_found()
        return {
            "_": "vector",
            "data": [TL.from_dict(h) for h in file_hashes(file_bytes, offset)],
        }

    # ------------------------------------------------------------ web files

    def web_file_source(loc, me) -> tuple[bytes, str] | dict:
        """(bytes, mime) behind an InputWebFileLocation, or an rpc_error."""
        if loc._ == "inputWebFileLocation":
            row = udb.get_web_file(loc.url or "")
            if row is None:
                return err(400, "WEBFILE_NOT_AVAILABLE")
            if row["access_hash"] != loc.access_hash:
                return not_found()
            return row["data"], row["mime_type"]

        if loc._ == "inputWebFileGeoPointLocation":
            gp = loc.geo_point
            if (
                gp is None
                or gp._ != "inputGeoPoint"
                or not (-90 <= gp.lat <= 90 and -180 <= gp.long <= 180)
                or not (16 <= loc.w <= 1024 and 16 <= loc.h <= 1024)
                or not (13 <= loc.zoom <= 20)
                or not (1 <= loc.scale <= 3)
            ):
                return not_found()
            return maprender.render(gp.lat, gp.long, loc.w, loc.h, loc.zoom, loc.scale), "image/png"

        if loc._ == "inputWebFileAudioAlbumThumbLocation":
            doc = getattr(loc, "document", None)
            if doc is None or doc._ != "inputDocument":
                return err(400, "WEBFILE_NOT_AVAILABLE")
            info = db.get_media_file(doc.id)
            if info is None or info["kind"] != "document":
                return not_found()
            data = db.get_media_data(doc.id)
            cover = id3_cover(data) if data else None
            if cover is not None:
                return cover
            thumb = db.get_media_data(doc.id, thumb=True)
            if thumb:
                return thumb, "image/jpeg"
            return err(400, "WEBFILE_NOT_AVAILABLE")

        return not_found()

    @on("upload.getWebFile")
    async def get_web_file(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        if o.location is None:
            return not_found()
        problem = check_range(_int(o, "offset"), _int(o, "limit"))
        if problem:
            return err(400, problem)
        source = web_file_source(o.location, me)
        loc = o.location
        if loc._ == "inputWebFileGeoPointLocation" and not isinstance(source, dict) and maprender.tiles_configured():
            gp = loc.geo_point      # real tiles: fetched in a thread (blocking network); the offline map above is the fallback
            data = await asyncio.to_thread(maprender.render, gp.lat, gp.long, loc.w, loc.h, loc.zoom, loc.scale, True)
            source = (data, "image/png")
        if isinstance(source, dict):
            return source
        data, mime = source
        offset, limit = _int(o, "offset"), _int(o, "limit")
        return {
            "_": "upload.webFile",
            "size": len(data),
            "mime_type": mime,
            "file_type": helpers.storage_file_type_tl(mime),
            "mtime": int(time.time()),
            "bytes": data[offset : offset + limit],
        }

    # ------------------------------------------------------------------ CDN

    @on("upload.getCdnFile")
    async def get_cdn_file(client, request, session_id):
        problem = check_range(_int(request.obj, "offset"), _int(request.obj, "limit"))
        if problem:
            return err(400, problem)
        if _int(request.obj, "offset") % 4096:
            return err(400, "OFFSET_INVALID")
        return cdn.get_cdn_file(request)

    @on("upload.reuploadCdnFile")
    async def reupload_cdn_file(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return cdn.reupload(me["id"], request, helpers.locate_file)

    @on("upload.getCdnFileHashes")
    async def get_cdn_file_hashes(client, request, session_id):
        if _int(request.obj, "offset") < 0:
            return err(400, "OFFSET_INVALID")
        return cdn.get_cdn_file_hashes(request)
