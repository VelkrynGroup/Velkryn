import asyncio
import copy
import os
import ipaddress
from io import BytesIO
import json
import re
import urllib.parse
import sys
import time
from os import getenv
from pathlib import Path
from types import SimpleNamespace

import uvloop
from loguru import logger

from secrets import token_bytes as random_bytes, randbits as random_bits
from secrets import randbelow as _randbelow

from velkryn.server import Client, CoreMessage, Server
from velkryn.tl import TL
from velkryn.types import Keys
from velkryn.utils import gen_keys, get_public_key_fingerprint
from velkryn.utils.srp import (
    DEFAULT_G as SRP_G,
    DEFAULT_P as SRP_P,
    p_bytes as srp_p_bytes,
    new_server_challenge as srp_new_server_challenge,
    verify_client_proof as srp_verify_client_proof,
)
import velkryn.db as db
import velkryn.access_hash as ah_mod
import velkryn.methods.db.sticker_db as sticker_db
import velkryn.methods.db.auth_db as auth_db
import velkryn.methods.messages.link_preview as link_preview
from velkryn.methods.auth import auth as auth_mod
from velkryn.utils import messaging
from velkryn.methods.messages import stickers as stickers_mod
from velkryn.methods.account import account_biz as account_biz_mod
from velkryn.methods.account import account_ext as account_ext_mod
from velkryn.methods.account import chat_settings as chat_settings_mod
from velkryn.methods.help import help_ext as help_ext_mod
from velkryn.methods.contacts import contacts as contacts_mod
from velkryn.methods.channels import channels as channels_mod
import velkryn.methods.db.channels_db as chdb
import velkryn.methods.messages.discussion as discussion_mod
import velkryn.methods.payments.paid_media as paid_media_mod
import velkryn.methods.messages.monoforum as monoforum_mod
import velkryn.methods.messages.reactions as reactions_mod
import velkryn.methods.messages.polls as polls_mod
import velkryn.methods.messages.layer224 as layer224_mod
import velkryn.methods.messages.layer225 as layer225_mod
import velkryn.methods.messages.layer225_more as layer225_more_mod
import velkryn.methods.messages.layer227 as layer227_mod
import velkryn.methods.messages.layer228 as layer228_mod
import velkryn.methods.messages.layer229 as layer229_mod
import velkryn.methods.messages.layer231 as layer231_mod
import velkryn.methods.messages.layer232 as layer232_mod
import velkryn.methods.messages.layer233 as layer233_mod
import velkryn.methods.messages.rich_message as rich_mod
import velkryn.methods.chatlists.chatlists as chatlists_mod
import velkryn.methods.stats.stats_boosts as stats_boosts_mod
import velkryn.methods.stories.story_share as story_share_mod
from velkryn.methods.users import profile as profile_mod
from velkryn.methods.core import core_api as core_mod
from velkryn.methods.messages import messages_ext as mx
from velkryn.methods.messages import messages_more as msm
from velkryn.methods.messages import messages_extra as mse
from velkryn.methods.messages import messages_final as msf
from velkryn.methods.bots import bots as bots_mod
from velkryn.methods.payments import payments as payments_mod
from velkryn.methods.premium import premium as premium_mod
from velkryn.methods.messages import secret_chats as secret_chats_mod
from velkryn.methods.phone import calls as calls_mod
from velkryn.methods.phone import groupcalls as groupcalls_mod
from velkryn.methods.upload import upload_api as upload_mod

root = Path(__file__).parent.parent.resolve(strict=True)
data = root / "data"
data.mkdir(parents=True, exist_ok=True)

secrets = data / "secrets"
secrets.mkdir(parents=True, exist_ok=True)

privkey = secrets / "privkey.asc"
pubkey = secrets / "pubkey.asc"

# The IP address handed to clients in help.getConfig's dc_options - this is
# NOT the bind address (that's Server.HOST/"0.0.0.0", see server.py), it's
# the address a client should *reconnect to* for that DC. Telegram clients
# open a separate connection to this address for file transfers (media DC
# connections used by upload.getFile/upload.saveFilePart, incl. every
# avatar/profile-photo/chat-photo download) - they don't reuse the primary
# connection's socket for that. Left hardcoded to 127.0.0.1 before, this
# address was only ever reachable when the client happened to run on the
# exact same machine as the server: text/messages still worked fine (they
# ride the client's already-open primary connection), but every avatar and
# file download silently failed for anyone running the client from another
# device on the network, or against a server that isn't literally
# localhost - which looks exactly like "avatars just don't show up".
# Set VELKRYN_PUBLIC_IP to the server's real, externally-reachable address
# when deploying anywhere other than "client and server on one machine".
import velkryn.methods.upload.cdn as cdn_mod
PUBLIC_IP = getenv("VELKRYN_PUBLIC_IP", "127.0.0.1")


def _is_loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return False


if not _is_loopback(PUBLIC_IP):
    # Deployed for other machines: make the dev defaults impossible to miss.
    if not messaging.strict():
        logger.warning(
            "SECURITY: debug login code is ON (11111 / VELKRYN_LOGIN_CODE) - anyone who knows a phone number can log in. "
            "Set VELKRYN_STRICT_MESSAGING=1 (+ Twilio / SMTP settings) for random codes sent by SMS / e-mail."
        )
    if getenv("VELKRYN_STARS_STORE_TRUST", "0") != "0":
        logger.warning(
            "SECURITY: VELKRYN_STARS_STORE_TRUST is ON - any client can mint Stars / Premium with a fake store receipt."
        )
    if getenv("VELKRYN_STORE_VERIFY", "basic") in ("basic", "trust"):
        logger.warning(
            "SECURITY: store receipts are not verified with Google/Apple (VELKRYN_STORE_VERIFY=basic) - "
            "do not sell anything real on this server."
        )


# Hot reload re-executes edited files inside the live server: fine on a dev machine, not on a shared server.
# On a non-loopback deployment it is OFF unless you ask for it with FORCE_HR=1.
if not _is_loopback(PUBLIC_IP) and not getenv("FORCE_HR"):
    os.environ.setdefault("DISABLE_HR", "1")

if not getenv("DISABLE_HR"):
    # Hot code reloading
    import jurigged

    def log(s: jurigged.live.WatchOperation):
        if hasattr(s, "filename") and "unknown" not in s.filename:
            file = Path(s.filename)
            print("Reloaded", file.relative_to(root))

    jurigged.watch("velkryn/**/*.py", logger=log)


def _table_exists(name: str) -> bool:
    return db.get_conn().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _configure_logging() -> None:
    """loguru's default sink prints everything from DEBUG up. At DEBUG every handler registration, every
    received/sent packet and every push is written to the terminal, which is slow by itself (a Windows console in
    particular) and drowns the real messages. INFO by default; VELKRYN_LOG_LEVEL=DEBUG (and VELKRYN_TRACE=1 for the
    per-packet trace) bring the detail back."""
    try:
        logger.remove()
        logger.add(sys.stderr, level=os.getenv("VELKRYN_LOG_LEVEL", "INFO").upper())
    except Exception:
        pass


async def main():
    _configure_logging()
    db.init_db()
    messaging.warn_if_unusable()
    db._ensure_columns(db.get_conn(), "stories", {"media_areas": "TEXT"})

    if not (pubkey.exists() and privkey.exists()):
        keys: Keys = gen_keys()
        privkey.parent.mkdir(parents=True, exist_ok=True)
        _fd = os.open(privkey, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(_fd, "w") as priv, pubkey.open("w+") as pub:
            priv.write(keys.private_key)
            pub.write(keys.public_key)
        try:
            privkey.chmod(0o600)
        except OSError:
            pass

    private_key = privkey.read_text()
    public_key = pubkey.read_text()

    fp = get_public_key_fingerprint(public_key, signed=True)
    logger.info(
        "Pubkey fingerprint: {fp:x} ({no_sign})",
        fp=fp,
        no_sign=fp.to_bytes(8, "big", signed=True).hex(),
    )

    pilt = Server(
        server_keys=Keys(
            private_key=private_key,
            public_key=public_key,
        )
    )

    @pilt.on_message("msgs_ack")
    async def msgs_ack(client: Client, request: CoreMessage, session_id: int):
        logger.debug("msgs_ack {ids}", ids=getattr(request.obj, "msg_ids", None))
        return False

    @pilt.on_message("invokeWithLayer")
    async def invoke_with_layer(client: Client, request: CoreMessage, session_id: int):
        # Remember which TL layer this connection speaks: layer 223+ changed
        # several constructor ids (e.g. channels.editAdmin), and a few
        # server->client updates only exist from 223 on (see push_to_users).
        try:
            client.layer = int(request.obj.layer)
            client.server.remember_layer(client.auth_data.auth_key_id, client.layer)
        except Exception:
            pass
        return await client.propagate(
            CoreMessage(
                obj=request.obj.query,
                message_id=request.message_id,
                seq_no=request.seq_no,
            ),
            session_id,
            just_return=True,
        )

    @pilt.on_message("invokeAfterMsg")
    async def invoke_after_msg(client: Client, request: CoreMessage, session_id: int):
        return await client.propagate(
            CoreMessage(
                obj=request.obj.query,
                message_id=request.message_id,
                seq_no=request.seq_no,
            ),
            session_id,
            just_return=True,
        )

    @pilt.on_message("invokeWithoutUpdates")
    async def invoke_without_updates(
        client: Client, request: CoreMessage, session_id: int
    ):
        # This socket asked not to receive updates (Server.push_to_users
        # skips it); the session's other sockets are unaffected.
        client.no_updates = True
        return await client.propagate(
            CoreMessage(
                obj=request.obj.query,
                message_id=request.message_id,
                seq_no=request.seq_no,
            ),
            session_id,
            just_return=True,
        )

    @pilt.on_message("initConnection")
    async def init_connection(client: Client, request: CoreMessage, session_id: int):
        # hmm yes yes, I trust you client
        # the api id is always correct, it has always been!

        print("initConnection with Api ID:", request.obj.api_id)

        # Record this connection's device info so account.getAuthorizations
        # (the "active sessions" menu) has something real to show, instead
        # of a single hardcoded fake entry. Harmless to do before login -
        # it just updates whatever `sessions` row already exists for this
        # auth_key_id (or creates a bare one), same as set_pending_code.
        if client.auth_data is not None and getattr(client.auth_data, "auth_key_id", None):
            peerinfo = client.peerinfo
            ip = peerinfo[0] if isinstance(peerinfo, (tuple, list)) and peerinfo else ""
            db.touch_session_client_info(
                str(client.auth_data.auth_key_id),
                api_id=request.obj.api_id or 0,
                device_model=request.obj.device_model or "",
                system_version=request.obj.system_version or "",
                app_version=request.obj.app_version or "",
                ip=ip,
            )

        return await client.propagate(
            CoreMessage(
                obj=request.obj.query,
                message_id=request.message_id,
                seq_no=request.seq_no,
            ),
            session_id,
            just_return=True,
        )

    @pilt.on_message("help.getConfig")
    async def get_config(client: Client, request: CoreMessage, session_id: int):
        return {
            "_": "config",
            **reactions_mod.config_extras(current_user(client)),
            "date": int(time.time()),
            "expires": int(time.time() + 60 * 10),
            "test_mode": False,
            "this_dc": 2,
            "dc_options": [
                TL.from_dict(
                    {
                        "_": "dcOption",
                        "this_port_only": True,
                        "id": 2,
                        "ip_address": PUBLIC_IP,
                        "port": pilt.port,
                    },
                ),
                *([TL.from_dict(_cdn_opt)] if (_cdn_opt := cdn_mod.dc_option_tl(PUBLIC_IP, pilt.port)) else []),
            ],
            "dc_txt_domain_name": "aa",
            "chat_size_max": 200,
            "megagroup_size_max": 200000,
            "forwarded_count_max": 100,
            "online_update_period_ms": 30_000,
            "offline_blur_timeout_ms": 30_000,
            "offline_idle_timeout_ms": 30_000,
            "online_cloud_timeout_ms": 30_000,
            "notify_cloud_delay_ms": 60_000,
            "notify_default_delay_ms": 10_000,
            "push_chat_period_ms": 1_000,
            "push_chat_limit": 1,
            "saved_gifs_limit": premium_mod.limit((current_user(client) or {}).get("id"), "saved_gifs"),
            "edit_time_limit": 48 * 60 * 60,
            "revoke_time_limit": int(2**31 - 1),
            "revoke_pm_time_limit": int(2**31 - 1),
            "rating_e_decay": 2,
            "stickers_recent_limit": sticker_db.MAX_RECENT_STICKERS,
            "stickers_faved_limit": premium_mod.limit((current_user(client) or {}).get("id"), "stickers_faved"),
            "channels_read_media_period": 24 * 60 * 60,
            "pinned_dialogs_count_max": premium_mod.limit((current_user(client) or {}).get("id"), "dialogs_pinned"),
            "pinned_infolder_count_max": 200,
            "call_receive_timeout_ms": 20_000,
            "call_ring_timeout_ms": 20_000,
            "call_connect_timeout_ms": 20_000,
            "call_packet_timeout_ms": 5_000,
            "me_url_prefix": "https://🐳.me/",
            "caption_length_max": premium_mod.limit((current_user(client) or {}).get("id"), "caption_length"),
            "message_length_max": 4096,
            "webfile_dc_id": 2,
        }

    def to_tl_user(u: dict, self_flag: bool = False, viewer_id: int | None = None) -> dict:
        """Build a TL 'user' dict from a velkryn.db user row.

        `viewer_id` is the id of whoever is about to receive this object -
        pass it (the requester's own id, from the handler's `me`) whenever
        there's a single unambiguous recipient, so account.setPrivacy's
        PhoneNumber/ProfilePhoto rules actually hide those fields from
        people they're not shared with. Left as None (the default) for the
        handful of call sites that broadcast one built object to many
        different peers at once (there's no single `viewer_id` to check
        against there), which keeps their previous unfiltered behaviour."""
        show_phone = self_flag or db.check_privacy(u["id"], "PhoneNumber", viewer_id)
        show_photo = self_flag or db.check_privacy(u["id"], "ProfilePhoto", viewer_id)
        photo = None
        if u["photo_id"] and show_photo:
            photo = {
                "_": "userProfilePhoto",
                "has_video": db.photo_video_size(u["photo_id"]) > 0,
                "photo_id": u["photo_id"],
                "dc_id": 2,
            }
        # A photo the viewer set for this contact (photos.uploadContactProfilePhoto)
        # replaces whatever the user shows publicly - privacy included.
        if not self_flag:
            personal = profile_mod.personal_photo_overlay(viewer_id, u["id"])
            if personal is not None:
                photo = personal
        # Without `stories_max_id`, the client has no way to know this user
        # currently has an active story - the actual story data (visible via
        # users.getFullUser's userFull.stories/stories.getPeerStories) was
        # always there and viewable/editable, but the profile header never
        # drew the "has stories" ring around the avatar because this flag
        # was never set on the plain `user` object returned everywhere else
        # (dialogs, contacts, message senders, search results, ...).
        active_stories = db.get_active_stories(u["id"])
        stories_max_id = max((s["story_id"] for s in active_stories), default=None)
        result = {
            "_": "user",
            "self": self_flag,
            "contact": False,
            "mutual_contact": False,
            "deleted": False,
            "bot": bool(u.get("bot")),
            "verified": bool(u.get("verified")),
            "restricted": False,
            "min": False,
            "support": bool(u.get("support")),
            "scam": False,
            "apply_min_photo": False,
            "fake": False,
            "bot_attach_menu": False,
            "premium": premium_mod.is_premium(u["id"]),
            "attach_menu_enabled": False,
            "id": u["id"],
            "access_hash": ah_mod.user(u["id"], u["id"] if self_flag else viewer_id),
            "first_name": u["first_name"],
            "last_name": u["last_name"] or None,
            "username": u["username"],
            "phone": db.display_phone(u) if (show_phone and not u.get("bot")) else None,
            "photo": TL.from_dict(photo) if photo else None,
            "lang_code": "en",
            "bot_info_version": 1 if u.get("bot") else None,
            "stories_max_id": (
                TL.from_dict({"_": "recentStory", "max_id": stories_max_id})
                if stories_max_id is not None else None
            ),
            **chat_settings_mod.user_color_fields(u),
            **account_ext_mod.user_fields(u),
        }
        # per-viewer: contact flags, the name/phone the viewer saved, status
        result.update(contacts_mod.user_overlay(u, viewer_id))
        # paid messages: what THIS viewer must pay per message.  Clients rebuild their idea of the price from every
        # `user` object they receive (dialogs, updates, search...), so a plain `user` without the field resets it to
        # "free" and the client then sends without allow_paid_stars.
        if viewer_id and not self_flag and viewer_id != u["id"]:
            try:
                from velkryn.methods.messages import paid_messages as _pm
                _req = _pm.required_for(viewer_id, u["id"])
                if _req:
                    result["send_paid_messages_stars"] = _req
            except Exception:
                logger.exception("paid messages price in user failed")
        return result

    def photo_tl_dict(photo_id: int, size: int) -> dict:
        """Build a TL 'photo' dict for a profile/chat avatar. Shared by
        every handler that hands a photo back to the client (getFullUser,
        photos.getUserPhotos, photos.uploadProfilePhoto,
        photos.updateProfilePhoto, channelFull.chat_photo, the
        messageActionChatEditPhoto service action, ...) so they all agree
        on one shape instead of six slightly-different copies drifting out
        of sync."""
        # animated avatar (system bots, e.g. PremiumBot): the mp4 is the photo's "u" video size
        video_sizes = None
        vsize = db.photo_video_size(photo_id)
        if vsize:
            video_sizes = [TL.from_dict({"_": "videoSize", "type": "u", "w": 480, "h": 480, "size": vsize,
                                         "video_start_ts": 0.0})]
        return {
            "_": "photo",
            "has_stickers": False,
            "id": photo_id,
            "access_hash": ah_mod.make(ah_mod.PHOTO, photo_id),
            "file_reference": b"",
            "date": int(time.time()),
            "sizes": [
                TL.from_dict({"_": "photoSize", "type": "x", "w": 512, "h": 512, "size": size})
            ],
            "video_sizes": video_sizes,
            "dc_id": 2,
        }

    # --- message media (messages.sendMedia / sendMultiMedia / uploadMedia) --
    # Everything below builds/consumes the small JSON descriptor stored in
    # db.messages.media (see the schema comment on that column in db.py):
    # a photo/document just references a db.media_files row by id, the rest
    # (geo/venue/contact/dice) is small enough to store inline. This keeps
    # row_to_tl_message (below) able to rebuild the exact MessageMedia a
    # client sent, for every peer kind (private/group/channel) alike,
    # without duplicating that logic per handler.

    def _image_dimensions(data: bytes) -> tuple[int, int]:
        """Best-effort width/height sniff for JPEG/PNG/WEBP/GIF, with no
        extra dependency (Pillow etc. isn't assumed to be installed).
        Returns (0, 0) if the format isn't recognized or is malformed -
        real Telegram clients treat a 0x0 photoSize as "unknown", not an
        error, so this degrades gracefully instead of failing the send."""
        try:
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                return (
                    int.from_bytes(data[16:20], "big"),
                    int.from_bytes(data[20:24], "big"),
                )
            if data.startswith(b"\xff\xd8\xff"):
                i, n = 2, len(data)
                while i + 9 < n:
                    if data[i] != 0xFF:
                        i += 1
                        continue
                    marker = data[i + 1]
                    if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD9:
                        i += 2
                        continue
                    seg_len = int.from_bytes(data[i + 2 : i + 4], "big")
                    if marker in (
                        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
                    ):
                        return (
                            int.from_bytes(data[i + 7 : i + 9], "big"),
                            int.from_bytes(data[i + 5 : i + 7], "big"),
                        )
                    i += 2 + seg_len
                return (0, 0)
            if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
                if data[12:16] == b"VP8 ":
                    return (
                        int.from_bytes(data[26:28], "little") & 0x3FFF,
                        int.from_bytes(data[28:30], "little") & 0x3FFF,
                    )
                if data[12:16] == b"VP8L":
                    bits = int.from_bytes(data[21:25], "little")
                    return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
                if data[12:16] == b"VP8X":
                    return (
                        int.from_bytes(data[24:27], "little") + 1,
                        int.from_bytes(data[27:30], "little") + 1,
                    )
                return (0, 0)
            if data.startswith((b"GIF87a", b"GIF89a")):
                return (
                    int.from_bytes(data[6:8], "little"),
                    int.from_bytes(data[8:10], "little"),
                )
        except Exception:
            pass
        return (0, 0)

    def _document_kind_and_size(attrs: list[dict]) -> tuple[str, int, int]:
        """Coarse media_kind ('video'/'round'/'voice'/'audio'/'gif'/
        'sticker'/'document') plus w/h, derived from a document's
        DocumentAttribute list - mirrors how a real Telegram client
        itself decides how to render an incoming document."""
        kind, w, h = "document", 0, 0
        for a in attrs:
            t = a.get("_")
            if t == "documentAttributeVideo":
                kind = "round" if a.get("round_message") else "video"
                w, h = a.get("w") or 0, a.get("h") or 0
            elif t == "documentAttributeAudio" and kind == "document":
                kind = "voice" if a.get("voice") else "audio"
            elif t == "documentAttributeAnimated" and kind == "document":
                kind = "gif"
            elif t == "documentAttributeSticker" and kind == "document":
                kind = "sticker"
            elif t == "documentAttributeImageSize" and not w and not h:
                w, h = a.get("w") or 0, a.get("h") or 0
        return kind, w, h

    def _attached_sticker_ids(media) -> list[int]:
        """Ids of the stickers a client attached to an uploaded photo/video
        (InputMediaUploaded{Photo,Document}.stickers)."""
        out = []
        for d in getattr(media, "stickers", None) or []:
            if getattr(d, "_", None) == "inputDocument":
                out.append(d.id)
        return out

    def _document_file_name(attrs: list[dict]) -> str | None:
        for a in attrs:
            if a.get("_") == "documentAttributeFilename":
                return a.get("file_name")
        return None

    def media_photo_tl(info: dict) -> TL:
        """Full Photo TL for a message photo (messageMediaPhoto /
        messages.uploadMedia), built from a db.media_files row. Only one
        real size is kept (same "single size, no server-side resizing"
        simplification photo_tl_dict/story_media_tl already make above -
        see their comments), so `thumb_size` in upload.getFile is ignored
        the same way it already is for avatars/stories."""
        return TL.from_dict(
            {
                "_": "photo",
                "has_stickers": bool(sticker_db.attached_sticker_ids(info["id"])),
                "id": info["id"],
                "access_hash": ah_mod.make(ah_mod.PHOTO, info["id"]),
                "file_reference": b"",
                "date": info["date"],
                "sizes": [
                    TL.from_dict(
                        {
                            "_": "photoSize",
                            "type": "y",
                            "w": info.get("w") or 0,
                            "h": info.get("h") or 0,
                            "size": info.get("size") or 0,
                        }
                    )
                ],
                "video_sizes": None,
                "dc_id": 2,
            }
        )

    def media_document_tl(info: dict) -> TL:
        """Full Document TL for a message document/video/voice/gif/audio,
        built from a db.media_files row."""
        thumbs = None
        if info.get("has_thumb"):
            thumbs = [
                TL.from_dict(
                    {
                        "_": "photoSize",
                        "type": "m",
                        "w": info.get("thumb_w") or 0,
                        "h": info.get("thumb_h") or 0,
                        "size": info.get("thumb_size") or 0,
                    }
                )
            ]
        _mime = info.get("mime_type") or ""
        if thumbs is None and _mime in ("application/x-tgsticker", "video/webm") and (
            sticker_db.is_sticker_document(info)
        ):
            # Android treats an animated sticker WITHOUT thumbs as a plain file (0.tgs)
            thumbs = [TL.from_dict({"_": "photoSize", "type": "m", "w": 512, "h": 512,
                                    "size": info.get("thumb_size") or 1})]
        attrs = [
            stickers_mod.deep_tl(a)
            for a in (sticker_db.resolve_document_attributes(info["id"], info.get("attributes"), info.get("mime_type"), info.get("w") or 0, info.get("h") or 0) or [])
        ]
        if not attrs:
            # A Document with zero attributes renders as an unlabeled blob
            # in every real client - documentAttributeFilename is the
            # universal fallback every document should carry at least one
            # of.
            attrs = [
                TL.from_dict(
                    {"_": "documentAttributeFilename", "file_name": info.get("file_name") or "file"}
                )
            ]
        return TL.from_dict(
            {
                "_": "document",
                "id": info["id"],
                "access_hash": ah_mod.make(ah_mod.DOCUMENT, info["id"]),
                "file_reference": b"",
                "date": info["date"],
                "mime_type": info["mime_type"],
                "size": info["size"],
                "thumbs": thumbs,
                "video_thumbs": None,
                "dc_id": 2,
                "attributes": attrs,
            }
        )

    # Media kinds added by other modules (giveaways, paid media): input constructor -> resolver, and renderers of the
    # stored descriptors.  A resolver is fn(media, me) -> (media dict, media_kind, rpc error); a renderer is
    # fn(media dict, row, viewer_id) -> MessageMedia TL or None.
    MEDIA_RESOLVERS: dict = {}
    MEDIA_RENDERERS: list = []

    def build_message_media_tl(row: dict, viewer_id: int | None = None) -> TL | None:
        """MessageMedia for a db.messages row - or None for a plain text
        message. `row['media']` is the JSON descriptor written by
        resolve_input_media below; `row['media_kind']` (also written then)
        picks video/round/voice apart for messageMediaDocument's flags,
        which the descriptor alone doesn't carry."""
        if viewer_id is not None:
            with ah_mod.as_viewer(viewer_id):
                return _build_message_media_tl(row, viewer_id)
        return _build_message_media_tl(row, viewer_id)

    def _build_message_media_tl(row: dict, viewer_id: int | None = None) -> TL | None:
        raw = row.get("media") if isinstance(row, dict) else None
        if not raw:
            return None
        try:
            media = json.loads(raw)
        except (TypeError, ValueError):
            return None
        t = media.get("t")
        if t == "photo":
            info = db.get_media_file(media["id"])
            if info is None:
                return TL.from_dict({"_": "messageMediaUnsupported"})
            tl = TL.from_dict(
                {
                    "_": "messageMediaPhoto",
                    "spoiler": bool(media.get("spoiler")),
                    "photo": media_photo_tl(info),
                    "ttl_seconds": media.get("ttl"),
                }
            )
            if media.get("live"):  # layer 224 live photo (a 223 client just sees the still photo)
                vinfo = db.get_media_file(media["live"])
                if vinfo is not None:
                    tl.live_photo = True
                    tl.video = media_document_tl(vinfo)
            return tl
        if t == "document":
            info = db.get_media_file(media["id"])
            if info is None:
                return TL.from_dict({"_": "messageMediaUnsupported"})
            kind = row.get("media_kind") or "document"
            return TL.from_dict(
                {
                    "_": "messageMediaDocument",
                    "nopremium": False,
                    "spoiler": bool(media.get("spoiler")),
                    "video": kind == "video",
                    "round": kind == "round",
                    "voice": kind == "voice",
                    "document": media_document_tl(info),
                    "alt_documents": None,
                    "video_cover": None,
                    "video_timestamp": None,
                    "ttl_seconds": media.get("ttl"),
                }
            )
        if t == "geo":
            return TL.from_dict(
                {
                    "_": "messageMediaGeo",
                    "geo": TL.from_dict(
                        {
                            "_": "geoPoint",
                            "long": media.get("long", 0.0),
                            "lat": media.get("lat", 0.0),
                            "access_hash": 0,
                            "accuracy_radius": media.get("acc"),
                        }
                    ),
                }
            )
        if t == "venue":
            return TL.from_dict(
                {
                    "_": "messageMediaVenue",
                    "geo": TL.from_dict(
                        {
                            "_": "geoPoint",
                            "long": media.get("long", 0.0),
                            "lat": media.get("lat", 0.0),
                            "access_hash": 0,
                            "accuracy_radius": None,
                        }
                    ),
                    "title": media.get("title", ""),
                    "address": media.get("address", ""),
                    "provider": media.get("provider", ""),
                    "venue_id": media.get("venue_id", ""),
                    "venue_type": media.get("venue_type", ""),
                }
            )
        if t == "contact":
            return TL.from_dict(
                {
                    "_": "messageMediaContact",
                    "phone_number": media.get("phone", ""),
                    "first_name": media.get("first_name", ""),
                    "last_name": media.get("last_name", ""),
                    "vcard": media.get("vcard", ""),
                    "user_id": media.get("user_id") or 0,
                }
            )
        if t == "poll":
            return polls_mod.media_tl(media["poll_id"], viewer_id)
        if t == "dice":
            # stored game messages from before the sets existed: without >= 2 frames the client crashes (loop on start)
            try:
                _ds = sticker_db.dice_ready_set(media.get("emoticon") or "\U0001F3B2")
                if _ds is None:
                    return TL.from_dict({"_": "messageMediaUnsupported"})
            except Exception:
                return TL.from_dict({"_": "messageMediaUnsupported"})
            return TL.from_dict(
                {
                    "_": "messageMediaDice",
                    "value": media.get("value", 0),
                    "emoticon": media.get("emoticon") or "🎲",
                }
            )
        for _render in MEDIA_RENDERERS:
            ext = _render(media, row, viewer_id)
            if ext is not None:
                return ext
        ext = msf.media_tl(media, row, viewer_id)
        if ext is not None:
            return ext
        return TL.from_dict({"_": "messageMediaUnsupported"})

    def _live_video_id(media, me) -> tuple[int | None, dict | None]:
        """Layer 224 live photo: the paired video of inputMediaUploadedPhoto / inputMediaPhoto (an InputDocument)."""
        if not getattr(media, "live_photo", False):
            return None, None
        v = getattr(media, "video", None)
        if v is None or v._ != "inputDocument":
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
        info = db.get_media_file(v.id)
        if info is None or info["kind"] != "document" or not ah_mod.check(
                ah_mod.DOCUMENT, v.id, getattr(v, "access_hash", 0), me["id"]):
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
        return info["id"], None

    def resolve_input_media(media: TL | None, me: dict) -> tuple[dict | None, str | None, dict | None]:
        res = _resolve_input_media(media, me)
        if res[0] is not None and res[0].get("t") == "photo":
            live_id, live_err = _live_video_id(media, me)
            if live_err:
                return None, None, live_err
            if live_id:
                res[0]["live"] = live_id
        return res

    def _resolve_input_media(media: TL | None, me: dict) -> tuple[dict | None, str | None, dict | None]:
        """InputMedia (messages.sendMedia/sendMultiMedia) -> (media_dict
        for db.send_message/send_chat_message, media_kind, error_rpc).
        Exactly one of (media_dict, error_rpc) is non-None on return.

        Only the variants that can actually be stored/served by this
        project are accepted (a plain photo or document upload/reuse, geo,
        venue, contact, dice) - everything else (polls, games, invoices,
        live location, paid media, webpage previews, forwarding another
        server's story as media, ...) isn't modeled anywhere else in this
        codebase either, so honestly returning MEDIA_INVALID beats
        accepting it and producing a message that can never render or
        download correctly (same trade-off messages.search/getSearchCounters
        already make for unsupported search filters).
        """
        if media is None:
            return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_INVALID"}
        t = media._

        if t == "inputMediaUploadedPhoto":
            if media.file is None:
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_FILE_MISSING"}
            data = db.assemble_file(media.file.id)
            if not data or not looks_like_image(data):
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_INVALID_DIMENSIONS"}
            w, h = _image_dimensions(data)
            info = db.add_media_file("photo", me["id"], "image/jpeg", data, w=w, h=h)
            sticker_db.set_attached_stickers(info["id"], _attached_sticker_ids(media))
            return (
                {
                    "t": "photo", "id": info["id"],
                    "spoiler": bool(getattr(media, "spoiler", False)),
                    "ttl": getattr(media, "ttl_seconds", None),
                },
                "photo",
                None,
            )

        if t == "inputMediaPhoto":
            inp = media.id
            if inp is None or inp._ != "inputPhoto":
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_ID_INVALID"}
            info = db.get_media_file(inp.id)
            if info is None or info["kind"] != "photo" or not ah_mod.check(ah_mod.PHOTO, inp.id, getattr(inp, "access_hash", 0), me["id"]):
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_ID_INVALID"}
            return (
                {
                    "t": "photo", "id": info["id"],
                    "spoiler": bool(getattr(media, "spoiler", False)),
                    "ttl": getattr(media, "ttl_seconds", None),
                },
                "photo",
                None,
            )

        if t == "inputMediaUploadedDocument":
            if media.file is None:
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "FILE_PARTS_INVALID"}
            data = db.assemble_file(media.file.id)
            if not data:
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "FILE_PARTS_INVALID"}
            attrs_plain = entities_to_plain(media.attributes) or []
            attached_ids = _attached_sticker_ids(media)
            if attached_ids and not any(a.get("_") == "documentAttributeHasStickers" for a in attrs_plain):
                attrs_plain = attrs_plain + [{"_": "documentAttributeHasStickers"}]
            kind, w, h = _document_kind_and_size(attrs_plain)
            file_name = _document_file_name(attrs_plain)
            thumb_data = None
            thumb_w = thumb_h = 0
            if getattr(media, "thumb", None) is not None:
                thumb_data = db.assemble_file(media.thumb.id)
                if thumb_data:
                    thumb_w, thumb_h = _image_dimensions(thumb_data)
            info = db.add_media_file(
                "document", me["id"], media.mime_type or "application/octet-stream", data,
                w=w, h=h, file_name=file_name, attributes=attrs_plain,
                thumb=thumb_data, thumb_w=thumb_w, thumb_h=thumb_h,
            )
            if attached_ids:
                sticker_db.set_attached_stickers(info["id"], attached_ids)
            return (
                {
                    "t": "document", "id": info["id"],
                    "spoiler": bool(getattr(media, "spoiler", False)),
                    "ttl": getattr(media, "ttl_seconds", None),
                },
                kind,
                None,
            )

        if t == "inputMediaDocument":
            inp = media.id
            if inp is None or inp._ != "inputDocument":
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
            info = db.get_media_file(inp.id)
            if info is None or info["kind"] != "document" or not ah_mod.check(ah_mod.DOCUMENT, inp.id, getattr(inp, "access_hash", 0), me["id"]):
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
            if sticker_db.is_dice_document(info["id"]):
                # a frame of an emoji game (football goal, 6 on the die, ...) must not be sendable as a sticker:
                # the outcome is rolled by the server (inputMediaDice)
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
            kind, _w, _h = _document_kind_and_size(info.get("attributes") or [])
            return (
                {
                    "t": "document", "id": info["id"],
                    "spoiler": bool(getattr(media, "spoiler", False)),
                    "ttl": getattr(media, "ttl_seconds", None),
                },
                kind,
                None,
            )

        if t == "inputMediaGeoPoint":
            gp = media.geo_point
            if gp is None or gp._ != "inputGeoPoint":
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "GEO_POINT_INVALID"}
            return (
                {"t": "geo", "lat": gp.lat, "long": gp.long, "acc": getattr(gp, "accuracy_radius", None)},
                "geo",
                None,
            )

        if t == "inputMediaContact":
            return (
                {
                    "t": "contact",
                    "phone": media.phone_number, "first_name": media.first_name,
                    "last_name": media.last_name, "vcard": media.vcard,
                },
                "contact",
                None,
            )

        if t == "inputMediaVenue":
            gp = media.geo_point
            if gp is None or gp._ != "inputGeoPoint":
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "GEO_POINT_INVALID"}
            return (
                {
                    "t": "venue", "lat": gp.lat, "long": gp.long, "title": media.title,
                    "address": media.address, "provider": media.provider,
                    "venue_id": media.venue_id, "venue_type": media.venue_type,
                },
                "venue",
                None,
            )

        if t == "inputMediaDice":
            import random as _random
            _emo = (media.emoticon or "").replace("\ufe0f", "")
            # outcome range per game, exactly like Telegram: slot machine 1-64, football/basketball 1-5, others 1-6
            _hi = {"\U0001F3B0": 64, "\u26bd": 5, "\U0001F3C0": 5}.get(_emo, 6)
            if _emo not in ("\U0001F3B2", "\U0001F3AF", "\U0001F3C0", "\u26bd", "\U0001F3B3", "\U0001F3B0"):
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "EMOTICON_INVALID"}
            _dset = sticker_db.dice_ready_set(media.emoticon or "")
            _n = sticker_db.dice_frame_count(_dset["id"]) if _dset is not None else 0
            if _dset is None:
                # no frames for this game on the server: a dice message would crash the clients
                return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "EMOTICON_INVALID"}
            _hi = max(1, min(_hi, _n - 1))
            _val = _random.randint(1, _hi)
            logger.info("DICE roll: emoticon={e!r} value={v} (max {h}) set={s} frames={n}", e=media.emoticon, v=_val, h=_hi,
                        s=(_dset or {}).get("short_name"),
                        n=_n)
            return (
                {"t": "dice", "emoticon": media.emoticon, "value": _val},
                "dice",
                None,
            )

        if t == "inputMediaPoll":
            return polls_mod.create_from_input(media, me)

        if t in ("inputMediaTodo", "inputMediaGame"):
            return msf.resolve_media(media, me)

        if t == "inputMediaEmpty":
            return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_EMPTY"}

        if t in MEDIA_RESOLVERS:
            return MEDIA_RESOLVERS[t](media, me)

        return None, None, {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_INVALID"}

    def user_update_envelope(subject: dict, viewer_id: int, extra_updates=()) -> TL:
        """`updateUser` for `subject` carrying the user object exactly as
        `viewer_id` must see it (contact / mutual flags, the name they saved,
        privacy-filtered phone / photo, status). Building it per viewer is
        the point: one shared object built without a viewer overwrote the
        recipient's cached copy with contact=False and the global name, which
        is what made contacts "disappear" until the next login."""
        return TL.from_dict(
            build_updates(
                [TL.from_dict({"_": "updateUser", "user_id": subject["id"]}), *extra_updates],
                [TL.from_dict(to_tl_user(subject, self_flag=(viewer_id == subject["id"]), viewer_id=viewer_id))],
                [],
                int(time.time()),
            )
        )

    async def push_user_changed(client: Client, subject: dict, viewer_ids=None, include_own: bool = True) -> None:
        """Push a fresh view of `subject` to `viewer_ids` (default: everyone
        who knows them: DM partners, group co-members, address book both
        ways) and, with `include_own`, to the subject's other sessions.
        The connection that made the request is skipped - it gets the data
        as its RPC result."""
        subject = db.get_user(subject["id"]) or subject
        ids = set(db.get_known_peer_user_ids(subject["id"])) if viewer_ids is None else set(viewer_ids)
        if include_own:
            ids.add(subject["id"])
        for vid in ids:
            try:
                await client.server.push_to_users(
                    {vid}, user_update_envelope(subject, vid),
                    exclude_client=client, exclude_same_session=True,
                )
            except Exception:
                logger.exception("push_user_changed failed for viewer {vid}", vid=vid)

    async def notify_profile_changed(client: Client, me: dict) -> None:
        """Tell everyone who knows `me` - and `me`'s own other devices - about
        a changed avatar / name / username / privacy, so nobody keeps a stale
        cached copy until they happen to re-fetch it (or log in again)."""
        await push_user_changed(client, me)

    # --- stories helpers -------------------------------------------------
    # See the module-level comment above db.can_view_story for the privacy
    # model. Photo-only (see the comment on upload.getFile below for why
    # video/document stories aren't supported).

    def parse_story_privacy(rules: list | None, me: dict) -> tuple[str, list[int]]:
        """InputPrivacyRule list (stories.sendStory/editStory) -> our
        (privacy_type, ids) pair. Only the *last* ALLOW-ish rule sets the
        base audience (a client normally only ever sends one), and any
        ...DisallowUsers rule on top of it becomes the exception list -
        exactly what every real client actually sends (one base rule plus
        optional per-user exceptions)."""
        ptype = "everyone"
        allowed_ids: list[int] = []
        excluded_ids: list[int] = []
        for rule in rules or []:
            name = getattr(rule, "_", None)
            if name == "inputPrivacyValueAllowAll":
                ptype = "everyone"
            elif name == "inputPrivacyValueAllowContacts":
                ptype = "contacts"
            elif name == "inputPrivacyValueAllowCloseFriends":
                ptype = "close_friends"
            elif name == "inputPrivacyValueDisallowAll":
                ptype = "nobody"
            elif name == "inputPrivacyValueAllowUsers":
                ptype = "selected"
                allowed_ids = [
                    u["id"] for u in (resolve_input_user(iu, me) for iu in rule.users) if u
                ]
            elif name == "inputPrivacyValueDisallowUsers":
                excluded_ids = [
                    u["id"] for u in (resolve_input_user(iu, me) for iu in rule.users) if u
                ]
        return ptype, (allowed_ids if ptype == "selected" else excluded_ids)

    # --- account privacy (account.getPrivacy/setPrivacy, contacts.block/
    # unblock/getBlocked) ---------------------------------------------------
    # Same "one base rule + AllowUsers/DisallowUsers exceptions" shape as
    # parse_story_privacy/story_privacy_tl above, generalized to keep both
    # exception lists at once (a real client can combine them, e.g.
    # "My contacts, except Bob" *and* "Also share with Alice" together).

    def privacy_key_name(key: TL) -> str:
        """InputPrivacyKey -> our storage key: the constructor name with
        the "inputPrivacyKey" prefix stripped (e.g. "PhoneNumber"). Kept
        generic instead of an enum so any key a client sends - including
        ones added to Telegram after this file was written - round-trips
        through account.getPrivacy/setPrivacy even if we don't have any
        specific enforcement for it."""
        name = getattr(key, "_", "") or ""
        prefix = "inputPrivacyKey"
        return name[len(prefix):] if name.startswith(prefix) else name

    def parse_privacy_rules(rules: list | None, me: dict) -> dict:
        """InputPrivacyRule list -> canonical rule set (db.privacy_canon): nothing is collapsed - close friends,
        premium, bots and chat participants are kept as they are."""
        canon = db.privacy_canon(None)
        canon["allow_all"] = False
        flag_of = {
            "inputPrivacyValueAllowAll": "allow_all", "inputPrivacyValueAllowContacts": "allow_contacts",
            "inputPrivacyValueAllowCloseFriends": "allow_close_friends", "inputPrivacyValueAllowPremium": "allow_premium",
            "inputPrivacyValueAllowBots": "allow_bots", "inputPrivacyValueDisallowAll": "disallow_all",
            "inputPrivacyValueDisallowContacts": "disallow_contacts", "inputPrivacyValueDisallowBots": "disallow_bots",
        }
        for rule in rules or []:
            name = getattr(rule, "_", None)
            if name in flag_of:
                canon[flag_of[name]] = True
            elif name in ("inputPrivacyValueAllowUsers", "inputPrivacyValueDisallowUsers"):
                key = "allow_users" if name.startswith("inputPrivacyValueAllow") else "disallow_users"
                ids = [u["id"] for u in (resolve_input_user(iu, me) for iu in rule.users) if u]
                canon[key] = [i for i in dict.fromkeys(ids) if i != me["id"]]
            elif name in ("inputPrivacyValueAllowChatParticipants", "inputPrivacyValueDisallowChatParticipants"):
                key = "allow_chats" if name.startswith("inputPrivacyValueAllow") else "disallow_chats"
                canon[key] = [c for c in dict.fromkeys(int(x) for x in rule.chats)
                              if (db.get_chat(c) or db.get_chat(-c)) is not None]
        # an exact contradiction: "all" and "nobody" together - the stricter one wins
        if canon["disallow_all"]:
            canon["allow_all"] = False
        if not any(canon[f] for f in ("allow_all", "allow_contacts", "allow_close_friends", "allow_premium",
                                      "disallow_all")) and not canon["disallow_contacts"]:
            canon["allow_all"] = True  # only exceptions were sent
        return canon

    def privacy_rule_tl(rule: dict | None) -> list[TL]:
        """The reverse of parse_privacy_rules, for account.getPrivacy/setPrivacy's `rules` field. `rule` is a
        db.get_privacy_rule() row, or None for a key nobody has ever configured (everyone)."""
        c = db.privacy_canon(rule)
        out = []
        for key, name in (("allow_users", "AllowUsers"), ("disallow_users", "DisallowUsers")):
            if c[key]:
                out.append(TL.from_dict({"_": "privacyValue" + name, "users": c[key]}))
        for key, name in (("allow_chats", "AllowChatParticipants"), ("disallow_chats", "DisallowChatParticipants")):
            if c[key]:
                out.append(TL.from_dict({"_": "privacyValue" + name, "chats": c[key]}))
        for key, name in (("allow_close_friends", "AllowCloseFriends"), ("allow_contacts", "AllowContacts"),
                          ("allow_premium", "AllowPremium"), ("allow_bots", "AllowBots"),
                          ("disallow_contacts", "DisallowContacts"), ("disallow_bots", "DisallowBots"),
                          ("allow_all", "AllowAll"), ("disallow_all", "DisallowAll")):
            if c[key]:
                out.append(TL.from_dict({"_": "privacyValue" + name}))
        return out or [TL.from_dict({"_": "privacyValueDisallowAll"})]

    def privacy_rule_referenced_users_tl(rule: dict | None, me: dict) -> list[TL]:
        """Every user referenced by an AllowUsers/DisallowUsers exception on `rule`, as TL user objects - the
        client doesn't need a separate users.getUsers round-trip to render the exception list."""
        c = db.privacy_canon(rule)
        out = []
        for uid in dict.fromkeys(c["allow_users"] + c["disallow_users"]):
            u = db.get_user(uid)
            if u is not None:
                out.append(TL.from_dict(to_tl_user(u, self_flag=(uid == me["id"]), viewer_id=me["id"])))
        return out

    def privacy_rule_referenced_chats_tl(rule: dict | None, me: dict) -> list[TL]:
        """Chats / channels of the AllowChatParticipants / DisallowChatParticipants rules."""
        c = db.privacy_canon(rule)
        out = []
        for cid in dict.fromkeys(c["allow_chats"] + c["disallow_chats"]):
            ch = db.get_chat(cid) or db.get_chat(-cid)
            if ch is None:
                continue
            is_channel = ch["kind"] in ("megagroup", "broadcast")
            out.append(TL.from_dict(to_tl_channel(ch, me["id"]) if is_channel else to_tl_chat(ch, me["id"])))
        return out

    def global_privacy_settings_tl(settings: dict) -> TL:
        return TL.from_dict({"_": "globalPrivacySettings", **settings})

    def reaction_from_tl(reaction: TL | None) -> tuple[bool, dict | None]:
        """A client-sent Reaction -> (supported, json):
        - reactionEmpty / None -> (True, None) - "no reaction" / "remove
          my reaction".
        - reactionEmoji / reactionCustomEmoji -> (True, {small dict}),
          always built with the same key order so it round-trips through
          a plain TEXT equality filter in db.py (see
          get_story_reactions_list's `reaction` param).
        - reactionPaid -> (False, None): paid reactions spend Telegram
          Stars, which this project has no balance/ledger for at all, so
          there's no honest way to charge for one - see stories.sendReaction."""
        if reaction is None or reaction._ == "reactionEmpty":
            return True, None
        if reaction._ == "reactionEmoji":
            return True, {"type": "emoji", "emoticon": reaction.emoticon}
        if reaction._ == "reactionCustomEmoji":
            return True, {"type": "custom", "document_id": reaction.document_id}
        return False, None

    def reaction_json_to_tl(reaction: dict | None) -> TL:
        """The reverse of reaction_from_tl, for handing a stored reaction
        back to a client."""
        if reaction is None:
            return TL.from_dict({"_": "reactionEmpty"})
        if reaction["type"] == "custom":
            return TL.from_dict({"_": "reactionCustomEmoji", "document_id": reaction["document_id"]})
        return TL.from_dict({"_": "reactionEmoji", "emoticon": reaction["emoticon"]})

    def story_privacy_tl(story: dict) -> list[TL]:
        """The reverse of parse_story_privacy, for storyItem.privacy -
        only ever sent back to the story's own owner (see story_item_tl)."""
        ptype = story["privacy_type"]
        ids = json.loads(story["privacy_user_ids"]) if story.get("privacy_user_ids") else []
        if ptype == "selected":
            return [TL.from_dict({"_": "privacyValueAllowUsers", "users": ids})]
        if ptype == "nobody":
            return [TL.from_dict({"_": "privacyValueDisallowAll"})]
        if ptype == "contacts":
            rules = [TL.from_dict({"_": "privacyValueAllowContacts"})]
        elif ptype == "close_friends":
            rules = [TL.from_dict({"_": "privacyValueAllowCloseFriends"})]
        else:
            rules = [TL.from_dict({"_": "privacyValueAllowAll"})]
        if ids:
            rules.append(TL.from_dict({"_": "privacyValueDisallowUsers", "users": ids}))
        return rules

    def story_media_tl(media: dict) -> TL:
        """A storyItem's `media` (MessageMedia) - a plain photo, built the
        same way photo_tl_dict does for avatars."""
        photo = TL.from_dict(
            {
                "_": "photo",
                "has_stickers": False,
                "id": media["id"],
                "access_hash": ah_mod.make(ah_mod.PHOTO, media["id"]),
                "file_reference": b"",
                "date": media["date"],
                "sizes": [
                    TL.from_dict(
                        {
                            "_": "photoSize",
                            "type": "y",
                            "w": media["w"],
                            "h": media["h"],
                            "size": len(media["data"]),
                        }
                    )
                ],
                "video_sizes": None,
                "dc_id": 2,
            }
        )
        return TL.from_dict({"_": "messageMediaPhoto", "spoiler": False, "photo": photo, "ttl_seconds": None})

    _areas_ready = [False]

    def ensure_story_areas() -> None:
        if not _areas_ready[0]:
            db._ensure_columns(db.get_conn(), "stories", {"media_areas": "TEXT", "music_doc_id": "INTEGER"})
            _areas_ready[0] = True

    STORY_AREA_TYPES = ("mediaAreaGeoPoint", "mediaAreaVenue", "mediaAreaSuggestedReaction", "mediaAreaChannelPost",
                        "mediaAreaUrl", "mediaAreaWeather", "mediaAreaStarGift")

    def areas_to_json(areas) -> str | None:
        """MediaArea list of sendStory / editStory -> JSON text (None if there are none). Input* variants that
        need a resolved venue are skipped."""
        out = []
        for a in areas or []:
            if getattr(a, "_", "") in STORY_AREA_TYPES:
                out.append(a._get_recursive_dict())
        return json.dumps(out) if out else None

    def areas_from_row(story: dict):
        raw = story.get("media_areas")
        if not raw:
            return None
        try:
            return [TL.from_dict(d) for d in json.loads(raw)] or None
        except (ValueError, TypeError):
            return None

    def area_geo(d: dict):
        geo = d.get("geo")
        return (geo["lat"], geo["long"]) if isinstance(geo, dict) and "lat" in geo else None

    def area_matches(story: dict, want: dict) -> bool:
        """Does the story carry a venue / place equal or close (<= 200 m) to ``want`` (a MediaArea dict)?"""
        import math
        try:
            have = json.loads(story.get("media_areas") or "[]")
        except ValueError:
            return False
        w_geo = area_geo(want)
        for d in have:
            if want.get("_") == "mediaAreaVenue" and d.get("_") == "mediaAreaVenue" and want.get("venue_id") \
                    and d.get("venue_id") == want["venue_id"] and d.get("provider") == want.get("provider"):
                return True
            g2 = area_geo(d)
            if w_geo and g2:
                la1, lo1, la2, lo2 = map(math.radians, (w_geo[0], w_geo[1], g2[0], g2[1]))
                h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
                if 12742000 * math.asin(math.sqrt(h)) <= 200:
                    return True
        return False

    def story_music_id(inp, me) -> tuple[int | None, dict | None]:
        """Layer 224 story music: an InputDocument that must be an audio document the caller may use."""
        if inp is None or getattr(inp, "_", "") != "inputDocument":
            return None, None if inp is None else {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
        info = db.get_media_file(inp.id)
        if info is None or info["kind"] != "document" or not ah_mod.check(
                ah_mod.DOCUMENT, inp.id, getattr(inp, "access_hash", 0), me["id"]):
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
        if not any(a.get("_") == "documentAttributeAudio" for a in (info.get("attributes") or [])):
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "DOCUMENT_INVALID"}
        return info["id"], None

    def story_item_tl(
        story: dict, for_owner: bool, viewer_id: int | None = None, force_pinned: bool = False
    ) -> TL:
        """A storyItem, either as seen by its own owner (full privacy
        details + view stats) or as seen by anyone else (public shape) -
        the same object is reused for every non-owner viewer, since none
        of the owner-only fields depend on which particular viewer is
        looking at it.

        `viewer_id`, when known, fills in `sent_reaction` (that viewer's
        own reaction, if any - see stories.sendReaction). It's optional
        and defaults to None (same as before this field existed) because
        a handful of call sites build one shared storyItem that's pushed
        to a whole audience of different viewers at once (see
        story_audience) - there's no single "the" viewer to fill it in
        for there, so those keep leaving it blank rather than guessing."""
        media = db.get_story_media(story["media_id"])
        live_media = None
        if story.get("live_call_id"):
            lc = groupcalls_mod._call(story["live_call_id"])
            if lc is not None and lc["state"] != "discarded":
                live_media = TL.from_dict({
                    "_": "messageMediaVideoStream", "rtmp_stream": bool(lc["rtmp_stream"]),
                    "call": groupcalls_mod.input_call_tl(lc)})
        ptype = story["privacy_type"]
        views = None
        albums = None
        if for_owner:
            albums = db.get_story_albums(story["peer_id"], story["story_id"]) or None
            count = db.get_story_view_count(story["peer_id"], story["story_id"])
            recent = db.get_story_viewers(story["peer_id"], story["story_id"], 0, 3)
            reaction_counts = db.get_story_reaction_counts(story["peer_id"], story["story_id"])
            reactions_total = sum(c for _, c in reaction_counts)
            views = TL.from_dict(
                {
                    "_": "storyViews",
                    "has_viewers": count > 0,
                    "views_count": count,
                    "forwards_count": story_share_mod.forwards_count(story["peer_id"], story["story_id"]) or None,
                    "reactions": (
                        [
                            TL.from_dict(
                                {
                                    "_": "reactionCount",
                                    "chosen_order": None,
                                    "reaction": reaction_json_to_tl(r),
                                    "count": c,
                                }
                            )
                            for r, c in reaction_counts
                        ]
                        or None
                    ),
                    "reactions_count": reactions_total or None,
                    "recent_viewers": [v["viewer_id"] for v in recent] or None,
                }
            )
        sent_reaction = None
        if viewer_id is not None:
            reaction = db.get_story_reaction(story["peer_id"], story["story_id"], viewer_id)
            if reaction is not None:
                sent_reaction = reaction_json_to_tl(reaction)
        item = TL.from_dict(
            {
                "_": "storyItem",
                "pinned": bool(story["pinned"]) or force_pinned,
                "public": ptype == "everyone",
                "close_friends": ptype == "close_friends",
                # Never `min`: that flag marks a partial storyItem the client
                # must merge with a cached full one; with none cached the
                # item is dropped, so pinned stories never showed up in the
                # profile list for other viewers (only via the avatar ring).
                "min": False,
                "noforwards": bool(story["noforwards"]),
                "edited": bool(story["edited"]),
                "contacts": ptype == "contacts",
                "selected_contacts": ptype == "selected",
                "out": for_owner,
                "id": story["story_id"],
                "date": story["date"],
                "from_id": None,
                "fwd_from": story_share_mod.fwd_header_tl(story, viewer_id),
                "expire_date": story["expire_date"],
                "caption": story["caption"] or None,
                "entities": entities_from_row(story),
                "media": live_media or (story_media_tl(media) if media else TL.from_dict({"_": "messageMediaEmpty"})),
                "media_areas": areas_from_row(story),
                "privacy": story_privacy_tl(story) if for_owner else None,
                "views": views,
                "sent_reaction": sent_reaction,
                "albums": albums,
            }
        )
        if story.get("music_doc_id"):  # layer 224: music attached to the story
            vinfo = db.get_media_file(story["music_doc_id"])
            if vinfo is not None:
                item.music = media_document_tl(vinfo)
        return item

    def story_album_tl(album: dict) -> TL:
        """StoryAlbum for a db.story_albums row. `icon_photo` has no
        dedicated param on stories.createAlbum/updateAlbum - real Telegram
        derives it from the album's contents - so it's just the first
        story's photo here, recomputed each time rather than stored."""
        story_ids = db.get_album_story_ids(album["peer_id"], album["album_id"])
        icon_photo = None
        if story_ids:
            by_id = db.get_stories_by_ids(album["peer_id"], story_ids)
            first = next((by_id[sid] for sid in story_ids if not by_id[sid]["deleted"]), None)
            media = db.get_story_media(first["media_id"]) if first else None
            if media:
                icon_photo = story_media_tl(media).photo
        return TL.from_dict(
            {
                "_": "storyAlbum",
                "album_id": album["album_id"],
                "title": album["title"],
                "icon_photo": icon_photo,
                "icon_video": None,
            }
        )

    def story_audience(story: dict) -> set[int]:
        """Every other user (besides the owner) who should get a live
        updateStory push for `story` right now - anyone who knows the
        owner at all (DM partners, group co-members, address book both ways,
        close friends - see db.get_known_peer_user_ids) plus the explicitly
        selected users, AND who passes the story's own privacy check."""
        owner_id = story["peer_id"]
        if owner_id < 0:
            # channel story: every member of the channel
            return {
                p["user_id"] for p in db.get_chat_participants(-owner_id)
                if db.can_view_story(story, p["user_id"])
            }
        candidates = set(db.get_known_peer_user_ids(owner_id))
        if story["privacy_type"] == "everyone":
            # public story: getAllStories offers it to any account
            candidates |= db.get_users_with_sessions()
        if story.get("privacy_user_ids"):
            try:
                candidates |= {int(x) for x in json.loads(story["privacy_user_ids"])}
            except (TypeError, ValueError):
                pass
        candidates.discard(owner_id)
        return {uid for uid in candidates if db.can_view_story(story, uid)}

    def story_update_envelope(owner_id: int, viewer_id: int, items: list) -> TL:
        """`updates` with one updateStory per item (a story row, or a bare
        int meaning "this story id is gone"), as `viewer_id` sees them. The
        owner's own sessions get the full owner shape (views, privacy),
        everybody else the public one with their own reaction filled in."""
        is_owner = story_is_owner(owner_id, viewer_id)
        updates = []
        for it in items:
            if isinstance(it, int):
                item = TL.from_dict({"_": "storyItemDeleted", "id": it})
            else:
                item = story_item_tl(it, for_owner=is_owner, viewer_id=viewer_id)
            updates.append(
                TL.from_dict(
                    {"_": "updateStory", "peer": story_peer_tl(owner_id), "story": item}
                )
            )
        users, chats = story_owner_objs(owner_id, viewer_id)
        return TL.from_dict(build_updates(updates, users, chats, int(time.time())))

    async def push_story_items(client: Client, owner_id: int, per_viewer: dict) -> None:
        """`per_viewer`: viewer_id -> list of items (see story_update_envelope).
        Put the story owner in it too: that is what delivers the change to
        the owner's *other* sessions (the requesting connection is skipped,
        it already has the RPC result), so a second device updates its
        profile / story list live."""
        for vid, items in per_viewer.items():
            if not items:
                continue
            try:
                await client.server.push_to_users(
                    {vid}, story_update_envelope(owner_id, vid, items),
                    exclude_client=client, exclude_same_session=True,
                )
            except Exception:
                logger.exception("story push failed for viewer {vid}", vid=vid)

    async def sync_story_visibility(client: Client, owner: dict, viewer_ids) -> None:
        """The owner's address book / close friends / block lists changed:
        tell each affected viewer, right now, which of the owner's active
        stories they can see (updateStory) and which they no longer can
        (storyItemDeleted), instead of waiting for them to log in again."""
        active = db.get_active_stories(owner["id"])
        if not active:
            return
        per_viewer = {}
        for vid in set(viewer_ids):
            if vid == owner["id"]:
                continue
            per_viewer[vid] = [
                st if db.can_view_story(st, vid) else st["story_id"] for st in active
            ]
        await push_story_items(client, owner["id"], per_viewer)

    def story_can_manage_channel(ch: dict, uid: int) -> bool:
        """Creator, or admin with the post_stories right (None = full rights)."""
        if ch["creator_id"] == uid:
            return True
        if not db.is_chat_admin(ch["id"], uid):
            return False
        rights = db.get_participant_admin_rights(ch["id"], uid)
        return rights is None or bool(rights.get("post_stories"))

    def story_target(me: dict, peer, manage: bool = False):
        """Resolve the peer of a stories.* call. Personal stories are keyed by
        the user id, channel stories by -channel_id (never collides with a
        user). Returns ((key, owner_row, is_channel), None) or (None, rpc_error)."""
        resolved = resolve_input_peer(peer, me)
        if resolved is None:
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        if resolved[0] == "user":
            if manage and resolved[1]["id"] != me["id"]:
                return None, {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
            return (resolved[1]["id"], resolved[1], False), None
        ch = resolved[1]
        if ch["kind"] not in ("broadcast", "megagroup"):
            return None, {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        if manage and not story_can_manage_channel(ch, me["id"]):
            return None, {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}
        return (-ch["id"], ch, True), None

    def story_is_owner(key: int, viewer_id: int) -> bool:
        if key > 0:
            return key == viewer_id
        ch = db.get_chat(-key)
        return bool(ch and story_can_manage_channel(ch, viewer_id))

    def story_admin_ids(key: int) -> set:
        """Users who see a story key as their own: the user themselves, or the channel's creator / admins with the
        post_stories right (they get the viewers, reactions and notifications of the channel's stories)."""
        if key > 0:
            return {key}
        ch = db.get_chat(-key)
        if not ch:
            return set()
        rows = db.get_conn().execute(
            "SELECT user_id FROM chat_participants WHERE chat_id = ? AND (is_creator = 1 OR is_admin = 1)", (ch["id"],)
        ).fetchall()
        return {r["user_id"] for r in rows if story_can_manage_channel(ch, r["user_id"])}

    def story_peer_tl(key: int) -> TL:
        if key < 0:
            return TL.from_dict({"_": "peerChannel", "channel_id": -key})
        return TL.from_dict({"_": "peerUser", "user_id": key})

    def story_owner_objs(key: int, viewer_id: int):
        """(users, chats) lists describing the owner of a story key and the authors of the originals its stories repost."""
        users, chats = [], []
        for pk in dict.fromkeys([key, *story_share_mod.source_peer_keys(key)]):
            if pk < 0:
                ch = db.get_chat(-pk)
                if ch:
                    chats.append(TL.from_dict(to_tl_channel(ch, viewer_id)))
            else:
                owner = db.get_user(pk)
                if owner is not None:
                    users.append(TL.from_dict(to_tl_user(owner, self_flag=(pk == viewer_id), viewer_id=viewer_id)))
        return users, chats

    def peer_stories_tl(peer_id: int, viewer_id: int) -> TL | None:
        """PeerStories for `peer_id`'s currently-active stories as seen by
        `viewer_id`, or None if there's nothing visible to show (used by
        getFullUser and stories.getPeerStories)."""
        stories = [
            s for s in db.get_active_stories(peer_id) if db.can_view_story(s, viewer_id)
        ]
        if not stories:
            return None
        max_read = db.get_story_read_max(viewer_id, peer_id) or None
        return TL.from_dict(
            {
                "_": "peerStories",
                "peer": story_peer_tl(peer_id),
                "max_read_id": max_read,
                "stories": [
                    story_item_tl(s, for_owner=story_is_owner(peer_id, viewer_id), viewer_id=viewer_id) for s in stories
                ],
            }
        )

    def current_user(client: Client) -> dict | None:
        """The account this connection's auth_key is bound to, or None if
        this client hasn't completed auth.signIn/auth.signUp yet."""
        key = str(client.auth_data.auth_key_id)
        user = db.get_session_user(key)
        if user is None:
            # A temporary auth key (auth.bindTempAuthKey) acts as whoever
            # its permanent key is signed in as, until it expires.
            perm = auth_db.get_perm_for_temp(key)
            if perm is not None:
                user = db.get_session_user(perm)
        if user is not None:
            ah_mod.set_viewer(user["id"])
            contacts_mod.touch(user["id"])
        return user

    AUTH_KEY_UNREGISTERED = {
        "_": "rpc_error",
        "error_code": 401,
        "error_message": "AUTH_KEY_UNREGISTERED",
    }

    def resolve_input_user(inp: TL, me: dict) -> dict | None:
        """Resolve an InputUser (self / by id) to a velkryn.db user row."""
        if inp is None:
            return None
        if inp._ == "inputUserSelf":
            return me
        if inp._ == "inputUser":
            return _checked_user(inp.user_id, getattr(inp, "access_hash", 0), me)
        return None

    def _checked_user(user_id, access_hash, me: dict) -> dict | None:
        """db user row, but only if the caller proves they may address it:
        correct access_hash, or an existing relation (contact / DM / common chat).
        Blocks id enumeration with a zero or guessed hash."""
        u = db.get_user(user_id)
        if u is None:
            return None
        if u["id"] == me["id"]:
            return u
        if ah_mod.check(ah_mod.USER, u["id"], access_hash, me["id"]):
            return u
        # No / zero hash from a client that already has a legitimate relation (contact, DM, common chat) is
        # tolerated; a NON-ZERO WRONG hash (guessed, or another viewer's) is always rejected like real Telegram.
        if db.viewer_knows_user(me["id"], u["id"]):
            return u  # already related; hash may be stale / issued in another viewer's push context
        return None

    def chat_visible_to(chat: dict, uid: int) -> bool:
        """Members always; outsiders only see public channels/groups (with a
        username), companions of such, or the hidden monoforum."""
        if db.is_chat_member(chat["id"], uid):
            return True
        if chat.get("monoforum_of") or chat.get("username"):
            return True
        lc = chat.get("linked_chat_id")
        if lc:
            other = db.get_chat(lc)
            if other is not None and other.get("username"):
                return True
        return False

    def can_invite_to(chat: dict, uid: int) -> bool:
        if chdb.can(chat, uid, "invite_users"):
            return True
        if db.is_chat_admin(chat["id"], uid):
            return False  # admin without the invite_users right
        if chat["kind"] == "broadcast" or not db.is_chat_member(chat["id"], uid):
            return False
        dbr = chat.get("default_banned_rights") or {}
        if dbr.get("invite_users"):
            return False
        ban = db.get_chat_ban(chat["id"], uid)
        if ban is not None and ban["rights"].get("invite_users"):
            return False
        return True

    def resolve_input_peer_user(peer: TL, me: dict) -> dict | None:
        """Same as resolve_input_user, but for the InputPeer variants used
        by the messages.* methods (inputPeerSelf / inputPeerUser)."""
        if peer is None:
            return None
        if peer._ == "inputPeerSelf":
            return me
        if peer._ == "inputPeerUser":
            return _checked_user(peer.user_id, getattr(peer, "access_hash", 0), me)
        return None

    def resolve_input_peer(peer: TL, me: dict, allow_private: bool = False) -> tuple[str, dict] | None:
        """Like resolve_input_peer_user, but also understands inputPeerChat
        (basic group chats) and inputPeerChannel (channels/supergroups -
        validated by access_hash same as a real server would). Both kinds
        of group peer are returned under the "chat" bucket, since they're
        both just rows in db.chats and every messages.* handler already
        treats them the same way; look at target["kind"] to tell them
        apart when building the TL response. Returns ("chat", <db chat
        row>), ("user", <db user row>), or None if unresolvable."""
        if peer is None:
            return None
        if peer._ == "inputPeerChat":
            chat = db.get_chat(peer.chat_id)
            if chat is not None and not allow_private and not chat_visible_to(chat, me["id"]):
                return None
            return ("chat", chat) if chat is not None else None
        if peer._ == "inputPeerChannel":
            chat = db.get_chat(peer.channel_id)
            if chat is None or chat["kind"] not in ("megagroup", "broadcast"):
                return None
            # The hidden direct-messages companion (monoforum) is trusted by id:
            # access is decided by monoforum.is_admin()/can_write(), and a client
            # often holds a stale hash for it (it is re-created / re-issued when
            # the DB or the channel's Direct switch changes) - rejecting that made
            # the owner unable to open the inbox (PEER_ID_INVALID).
            if (
                not ah_mod.check(ah_mod.CHANNEL, chat["id"], peer.access_hash, me["id"])
                and not chat.get("monoforum_of")
            ):
                return None
            if not allow_private and not chat_visible_to(chat, me["id"]):
                return None
            return ("chat", chat)
        user = resolve_input_peer_user(peer, me)
        return ("user", user) if user is not None else None

    def to_tl_chat(c: dict, me_id: int) -> dict:
        """Build a TL 'chat' dict from a velkryn.db chat row (as returned
        by db.get_chat/create_chat/etc - includes participants_count)."""
        photo = (
            {"_": "chatPhoto", "has_video": False, "photo_id": c["photo_id"], "dc_id": 2}
            if c.get("photo_id")
            else {"_": "chatPhotoEmpty"}
        )
        is_creator = c["creator_id"] == me_id
        my_rights = db.get_participant_admin_rights(c["id"], me_id)
        default_banned = c.get("default_banned_rights")
        # A basic group that was converted to a supergroup (messages.migrateChat)
        # stays around, deactivated, pointing at its replacement.
        migrated_to = db.get_chat(c["migrated_to_id"]) if c.get("migrated_to_id") else None
        return {
            "_": "chat",
            "creator": is_creator,
            "left": not db.is_chat_member(c["id"], me_id),
            "deactivated": migrated_to is not None,
            "call_active": groupcalls_mod.chat_call_flags(c["id"])[0],
            "call_not_empty": groupcalls_mod.chat_call_flags(c["id"])[1],
            "noforwards": False,
            "id": c["id"],
            "title": c["title"],
            "photo": TL.from_dict(photo),
            "participants_count": c["participants_count"],
            "date": c["date"],
            "version": c["version"],
            "migrated_to": (
                TL.from_dict(
                    {"_": "inputChannel", "channel_id": migrated_to["id"], "access_hash": ah_mod.channel(migrated_to["id"], me_id)}
                )
                if migrated_to is not None else None
            ),
            "admin_rights": (
                TL.from_dict(all_admin_rights()) if is_creator
                else (
                    TL.from_dict({**{f: my_rights.get(f, False) for f in db.ADMIN_RIGHT_FIELDS}, "_": "chatAdminRights"})
                    if my_rights is not None else None
                )
            ),
            # ALWAYS present for a group, even when nothing is restricted (an
            # all-false rights object). Official clients treat a missing
            # default_banned_rights as "members may not do anything", so a
            # plain member saw "The admins of this group have restricted you
            # from writing here" (only the creator/admins could write).
            "default_banned_rights": chat_banned_rights_tl(default_banned or {}, 0),
        }

    def to_tl_chat_participants(chat_id: int, version: int) -> dict:
        items = []
        for p in db.get_chat_participants(chat_id):
            if p["is_creator"]:
                items.append(TL.from_dict({"_": "chatParticipantCreator", "user_id": p["user_id"], "rank": p.get("rank") or None}))
            elif p["is_admin"]:
                items.append(
                    TL.from_dict(
                        {
                            "_": "chatParticipantAdmin",
                            "user_id": p["user_id"],
                            "inviter_id": p["inviter_id"],
                            "date": p["date"],
                            "rank": p.get("rank") or None,
                        }
                    )
                )
            else:
                items.append(
                    TL.from_dict(
                        {
                            "_": "chatParticipant",
                            "user_id": p["user_id"],
                            "inviter_id": p["inviter_id"],
                            "date": p["date"],
                            "rank": p.get("rank") or None,
                        }
                    )
                )
        return {"_": "chatParticipants", "chat_id": chat_id, "participants": items, "version": version}

    # --- channels / supergroups ------------------------------------------
    #
    # Channels and supergroups are stored as `chats` rows with
    # kind='broadcast'/'megagroup' (see db.py) so all the machinery above
    # (participants, history, service messages, dialogs) is shared with
    # basic groups. What's different is only the TL shape of the peer
    # itself (`channel` instead of `chat`, `peerChannel` instead of
    # `peerChat`) and the fact that channels are addressed by
    # (id, access_hash) rather than just id.

    def all_admin_rights() -> dict:
        """A ChatAdminRights with (almost) every permission granted - used
        as the display fallback for the channel creator (who has
        implicit full rights that were never explicitly stored) and for
        any legacy participant row promoted before this project stored a
        real rights matrix (see db.set_participant_admin_rights). Regular
        promoted admins show their actual stored rights instead - see
        admin_rights_tl() below."""
        return {
            "_": "chatAdminRights",
            "change_info": True,
            "post_messages": True,
            "edit_messages": True,
            "delete_messages": True,
            "ban_users": True,
            "invite_users": True,
            "pin_messages": True,
            "add_admins": False,
            "anonymous": False,
            "manage_call": True,
            "other": True,
            "manage_topics": True,
            "post_stories": True,
            "edit_stories": True,
            "delete_stories": True,
            "manage_direct_messages": True,
            "manage_ranks": True,
        }

    BANNED_RIGHT_FIELDS = (
        "view_messages", "send_messages", "send_media", "send_stickers", "send_gifs",
        "send_games", "send_inline", "embed_links", "send_polls", "change_info",
        "invite_users", "pin_messages", "manage_topics", "send_photos", "send_videos",
        "send_roundvideos", "send_audios", "send_voices", "send_docs", "send_plain",
        "edit_rank", "send_reactions",  # layer 223 / 225
    )

    def chat_banned_rights_dict(rights: TL) -> dict:
        """A ChatBannedRights TL object -> plain dict of just the flags
        (drops until_date, which is stored/passed separately)."""
        return {f: bool(getattr(rights, f, False)) for f in BANNED_RIGHT_FIELDS}

    def chat_banned_rights_tl(rights: dict, until_date: int) -> TL:
        return TL.from_dict({**{f: rights.get(f, False) for f in BANNED_RIGHT_FIELDS}, "_": "chatBannedRights", "until_date": until_date})

    def to_tl_banned_participant(ban: dict, me_id: int) -> dict:
        return {
            "_": "channelParticipantBanned",
            "left": not db.is_chat_member(ban["chat_id"], ban["user_id"]),
            "peer": TL.from_dict({"_": "peerUser", "user_id": ban["user_id"]}),
            "kicked_by": ban["kicked_by"],
            "date": ban["date"],
            "banned_rights": chat_banned_rights_tl(ban["rights"], ban["until_date"]),
            "rank": _participant_rank(ban["chat_id"], ban["user_id"]),  # layer 225 (ignored by older layers)
        }

    def _participant_rank(chat_id: int, user_id: int):
        r = db.get_conn().execute(
            "SELECT rank FROM chat_participants WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)).fetchone()
        return (r[0] or None) if r else None

    def to_tl_channel(c: dict, me_id: int) -> dict:
        """Build a TL 'channel' dict from a velkryn.db chat row whose
        kind is 'megagroup' or 'broadcast' (as returned by db.get_chat/
        db.create_channel/etc - includes participants_count)."""
        photo = (
            {"_": "chatPhoto", "has_video": False, "photo_id": c["photo_id"], "dc_id": 2}
            if c.get("photo_id")
            else {"_": "chatPhotoEmpty"}
        )
        is_creator = c["creator_id"] == me_id
        is_member = db.is_chat_member(c["id"], me_id)
        my_rights = db.get_participant_admin_rights(c["id"], me_id) if is_member else None
        is_admin = is_creator or my_rights is not None
        my_ban = db.get_chat_ban(c["id"], me_id)
        default_banned = c.get("default_banned_rights")
        d = {
            "_": "channel",
            "creator": is_creator,
            "left": not is_member,
            "broadcast": c["kind"] == "broadcast",
            "verified": False,
            "megagroup": c["kind"] == "megagroup",
            "restricted": False,
            "signatures": bool(c.get("signatures_enabled")),
            "min": False,
            "scam": False,
            "has_link": False,
            "has_geo": False,
            "slowmode_enabled": bool(c.get("slowmode_seconds")),
            "call_active": groupcalls_mod.chat_call_flags(c["id"])[0],
            "call_not_empty": groupcalls_mod.chat_call_flags(c["id"])[1],
            "fake": False,
            "gigagroup": bool(c.get("gigagroup")),
            "noforwards": False,
            "join_to_send": False,
            "join_request": False,
            "forum": bool(c.get("forum")),
            "stories_hidden": bool(db.is_peer_stories_hidden(me_id, -c["id"])),
            "stories_hidden_min": False,
            "stories_unavailable": c["kind"] not in ("broadcast", "megagroup"),
            "signature_profiles": bool(c.get("signature_profiles_enabled")),
            "autotranslation": bool(c.get("autotranslation")),
            "broadcast_messages_allowed": False,
            "monoforum": False,
            "forum_tabs": bool(c.get("forum_tabs")),
            "forum_sidebar": bool(c.get("forum_sidebar")),
            "id": c["id"],
            "access_hash": ah_mod.channel(c["id"], me_id),
            "title": c["title"],
            "username": c.get("username"),
            "photo": TL.from_dict(photo),
            "date": c["date"],
            "restriction_reason": None,
            "admin_rights": (
                TL.from_dict(all_admin_rights()) if is_creator
                else (
                    TL.from_dict({**{f: my_rights.get(f, False) for f in db.ADMIN_RIGHT_FIELDS}, "_": "chatAdminRights"})
                    if my_rights is not None else None
                )
            ),
            "banned_rights": chat_banned_rights_tl(my_ban["rights"], my_ban["until_date"]) if my_ban is not None else None,
            # Same as for basic groups: a supergroup always carries its default
            # rights (all-false = no restriction), otherwise clients lock the
            # input field for ordinary members. Broadcast channels have no
            # member-level rights.
            "default_banned_rights": (
                chat_banned_rights_tl(default_banned or {}, 0)
                if (default_banned or c["kind"] != "broadcast") else None
            ),
            "participants_count": c.get("participants_count"),
            "usernames": None,
            "stories_max_id": (
                TL.from_dict({"_": "recentStory", "max_id": _mx})
                if c["kind"] == "broadcast"
                and (_mx := max((st["story_id"] for st in db.get_active_stories(-c["id"])), default=None)) is not None
                else None
            ),
            "color": None,
            "profile_color": None,
            "emoji_status": None,
            "level": None,
            "subscription_until_date": None,
            "bot_verification_icon": bots_mod.verification_icon("chat", c["id"]),
            "send_paid_messages_stars": None,
            "linked_monoforum_id": None,
        }
        d.update(channels_mod.channel_extras(c))
        _lc = layer228_mod.comm_mod.linked_community_for(c["id"], me_id)
        if _lc is not None:
            d["linked_community_id"] = _lc  # layer 228
        return monoforum_mod.adjust_channel_tl(c, me_id, d)

    def to_tl_channel_full(c: dict, me_id: int, notify_settings: TL) -> dict:
        participants = db.get_chat_participants(c["id"])
        admins_count = sum(1 for p in participants if p["is_creator"] or p["is_admin"])
        last = db.get_chat_history(c["id"], limit=1)
        last_id = last[0]["id"] if last else 0
        is_admin_viewer = c["creator_id"] == me_id or db.is_chat_admin(c["id"], me_id)
        active_invite = db.get_or_create_permanent_invite(c["id"], c["creator_id"]) if is_admin_viewer else None
        exported_invite = (
            TL.from_dict(
                {
                    "_": "chatInviteExported",
                    "revoked": False,
                    "permanent": True,
                    "link": f"https://t.me/joinchat/{active_invite['hash']}",
                    "admin_id": active_invite["creator_id"],
                    "date": active_invite["created_at"],
                    "usage": active_invite["usage"],
                }
            )
            if active_invite is not None
            else None
        )
        banned_count = len(db.get_banned_participants(c["id"]))
        d = {
            "_": "channelFull",
            "can_view_participants": True,
            "can_set_username": True,
            "can_set_stickers": bool(
                c.get("kind") == "megagroup"
                and (
                    c["creator_id"] == me_id
                    or (
                        db.is_chat_admin(c["id"], me_id)
                        and (db.get_participant_admin_rights(c["id"], me_id) or {}).get("change_info", True)
                    )
                )
            ),
            "hidden_prehistory": False,
            "can_set_location": False,
            "has_scheduled": msm.has_scheduled(me_id, "chat", c["id"]),
            "can_view_stats": False,
            "blocked": False,
            "can_delete_channel": c["creator_id"] == me_id,
            "antispam": bool(c.get("antispam")),
            "participants_hidden": False,
            "translations_disabled": msm.translations_disabled(me_id, "chat", c["id"]),
            "stories_pinned_available": c["kind"] in ("broadcast", "megagroup") and any(
                db.can_view_story(r, me_id) for r in db.get_profile_stories(-c["id"], 0, 0)
            ),
            "view_forum_as_messages": False,
            "restricted_sponsored": False,
            "can_view_revenue": False,
            "paid_media_allowed": False,
            "can_view_stars_revenue": False,
            "paid_reactions_available": bool(c.get("paid_reactions")),
            "stargifts_available": False,
            "paid_messages_available": False,
            "id": c["id"],
            "about": c.get("about") or "",
            "participants_count": len(participants),
            "admins_count": admins_count,
            "kicked_count": banned_count,
            "banned_count": banned_count,
            "online_count": None,
            "read_inbox_max_id": last_id,
            "read_outbox_max_id": last_id,
            "unread_count": 0,
            "chat_photo": (
                TL.from_dict(photo_tl_dict(c["photo_id"], len(c.get("photo") or b"")))
                if c.get("photo_id") else TL.from_dict({"_": "photoEmpty", "id": 0})
            ),
            "notify_settings": notify_settings,
            "exported_invite": exported_invite,
            "bot_info": bots_mod.chat_bot_infos(c["id"], me_id),
            "migrated_from_chat_id": c.get("migrated_from_id"),
            "migrated_from_max_id": (
                (db.get_chat_history(c["migrated_from_id"], limit=1) or [{"id": 0}])[0]["id"]
                if c.get("migrated_from_id") else None
            ),
            "pinned_msg_id": mx.pinned_id("chat", c["id"], me_id),
            "stickerset": stickers_mod.group_set_tl(c.get("stickerset_id"), me_id),
            "emojiset": stickers_mod.group_set_tl(c.get("emoji_stickerset_id"), me_id),
            "available_min_id": None,
            "folder_id": None,
            "linked_chat_id": None,
            "location": None,
            "slowmode_seconds": None,
            "slowmode_next_send_date": None,
            "stats_dc": None,
            "pts": c.get("pts", 1),
            "call": groupcalls_mod.chat_input_call(c["id"]),
            "ttl_period": msm.ttl_for(me_id, "chat", c["id"]),
            "pending_suggestions": None,
            "groupcall_default_join_as": (lambda j: TL.from_dict(j) if j else None)(groupcalls_mod.default_join_as(me_id, c["id"])),
            "theme_emoticon": chat_settings_mod.chat_theme_emoticon(c["id"]),
            "wallpaper": chat_settings_mod.channel_wallpaper(c["id"], me_id),
            "requests_pending": None,
            "recent_requesters": None,
            "default_send_as": (lambda d: TL.from_dict({"_": "peerChannel", "channel_id": d})
                                if d and d != me_id else None)(__import__("velkryn.methods.messages.send_as", fromlist=["x"]).get_default(me_id, c["id"])),
            **reactions_mod.full_extras(c),
            "stories": peer_stories_tl(-c["id"], me_id) if c["kind"] in ("broadcast", "megagroup") else None,
            "boosts_applied": None,
            "boosts_unrestrict": None,
            "bot_verification": bots_mod.verification_tl("chat", c["id"]),
            "stargifts_count": None,
            "send_paid_messages_stars": None,
            "main_tab": None,
        }
        d.update(channels_mod.channel_full_extras(c, me_id))
        return d

    def admin_rights_tl(p: dict) -> TL:
        """The stored per-participant ChatAdminRights, falling back to
        every permission granted only if nothing specific was ever
        recorded (e.g. rows created before this project modeled a rights
        matrix, or the channel creator's implicit full rights)."""
        rights = p.get("admin_rights")
        if not rights:
            return TL.from_dict(all_admin_rights())
        return TL.from_dict({**{f: rights.get(f, False) for f in db.ADMIN_RIGHT_FIELDS}, "_": "chatAdminRights"})

    def to_tl_channel_participant(p: dict, me_id: int) -> dict:
        if p["is_creator"]:
            return {
                "_": "channelParticipantCreator",
                "user_id": p["user_id"],
                "admin_rights": admin_rights_tl(p),
                "rank": p.get("rank") or None,
            }
        if p["is_admin"]:
            return {
                "_": "channelParticipantAdmin",
                "can_edit": p["user_id"] == me_id,
                "self": p["user_id"] == me_id,
                "user_id": p["user_id"],
                "inviter_id": p["inviter_id"] if p["user_id"] == me_id else None,
                "promoted_by": p["inviter_id"],
                "date": p["date"],
                "admin_rights": admin_rights_tl(p),
                "rank": p.get("rank") or None,
            }
        if p["user_id"] == me_id:
            return {
                "_": "channelParticipantSelf",
                "via_request": False,
                "user_id": p["user_id"],
                "inviter_id": p["inviter_id"],
                "date": p["date"],
                "subscription_until_date": None,
                "rank": p.get("rank") or None,
            }
        return {
            "_": "channelParticipant",
            "user_id": p["user_id"],
            "date": p["date"],
            "subscription_until_date": None,
            "rank": p.get("rank") or None,
        }

    def chat_or_channel_tl(chat: dict, me_id: int) -> dict:
        """Dispatch to the right TL shape for a `chats` row - a real
        'chat' for basic groups, a 'channel' for megagroups/broadcasts."""
        d = to_tl_channel(chat, me_id) if chat["kind"] in ("megagroup", "broadcast") else to_tl_chat(chat, me_id)
        if mx.noforwards(chat["id"]):
            d["noforwards"] = True
        return d

    def peer_dict_for_chat(chat: dict) -> dict:
        if chat["kind"] in ("megagroup", "broadcast"):
            return {"_": "peerChannel", "channel_id": chat["id"]}
        return {"_": "peerChat", "chat_id": chat["id"]}

    def resolve_input_channel(inp: TL, me: dict) -> dict | None:
        """Resolve an InputChannel (channel_id + access_hash) to a
        velkryn.db chat row, used by the channels.* methods directly
        (as opposed to the InputPeer variant used by messages.*)."""
        if inp is None or inp._ != "inputChannel":
            return None
        chat = db.get_chat(inp.channel_id)
        if chat is None or chat["kind"] not in ("megagroup", "broadcast"):
            return None
        if (
            not ah_mod.check(ah_mod.CHANNEL, chat["id"], inp.access_hash, me["id"])
            and not chat.get("monoforum_of")  # see resolve_input_peer
        ):
            return None
        if not chat_visible_to(chat, me["id"]):
            return None
        return chat

    def looks_like_image(data: bytes) -> bool:
        """Cheap signature sniff so an upload that isn't actually a still
        image (a video file, a half-sent/corrupted upload, ...) gets a
        clear PHOTO_INVALID_DIMENSIONS instead of being stored and handed
        back to every viewer as a "photo" that then fails to decode -
        which looks exactly like the intermittent "sometimes it's a video,
        sometimes nothing shows" symptom from the client side. Doesn't
        need to be a full image parser, just needs to catch "this clearly
        isn't a photo" - actual dimension/corruption validation is still
        the client encoder's job, same as real Telegram.
        """
        return (
            data.startswith(b"\xff\xd8\xff")  # JPEG
            or data.startswith(b"\x89PNG\r\n\x1a\n")  # PNG
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")  # WEBP
            or data.startswith((b"GIF87a", b"GIF89a"))  # GIF
        )

    def apply_input_chat_photo(chat: dict, photo: TL | None, me: dict) -> dict | None:
        """Shared InputChatPhoto handling for messages.editChatPhoto and
        channels.editPhoto: applies the change to `chat` (basic group or
        channel/megagroup alike - both just rows in db.chats) and returns
        the action_data to log as a "chat_edit_photo" service message, or
        None if `photo` isn't something that can be applied (the caller
        turns that into PHOTO_FILE_MISSING).

        Understands:
          - inputChatPhotoEmpty: remove the current photo.
          - inputChatUploadedPhoto: a freshly uploaded file (the normal
            "pick a new photo" flow).
          - inputChatPhoto: reuse one of the *caller's own* previously
            uploaded profile photos (e.g. picking one from their existing
            avatar history instead of uploading a new file).
        """
        import random

        if photo is None:
            return None

        if photo._ == "inputChatPhotoEmpty":
            db.edit_chat_photo(chat["id"], None, None)
            return {"photo_id": None}

        if photo._ == "inputChatUploadedPhoto" and photo.file is not None:
            data = db.assemble_file(photo.file.id)
            if not data or not looks_like_image(data):
                return None
            photo_id = 10 ** 9 + _randbelow(10 ** 9 + 1)
            db.edit_chat_photo(chat["id"], photo_id, data)
            return {"photo_id": photo_id, "size": len(data)}

        if photo._ == "inputChatPhoto" and photo.id is not None and photo.id._ == "inputPhoto":
            existing = db.get_user_photo_by_id(photo.id.id)
            if existing is None or existing["user_id"] != me["id"]:
                return None
            db.edit_chat_photo(chat["id"], existing["id"], existing["data"])
            return {"photo_id": existing["id"], "size": len(existing["data"] or b"")}

        return None

    def users_tl_for_ids(user_ids, me: dict) -> list:
        """TL 'user' objects for a set of user ids, self-flag included, no
        duplicates - used to fill in the `users` list alongside chats."""
        seen: set[int] = set()
        out = []
        for uid in user_ids:
            if uid in seen:
                continue
            seen.add(uid)
            u = db.get_user(uid)
            if u is not None:
                out.append(
                    TL.from_dict(to_tl_user(u, self_flag=(u["id"] == me["id"]), viewer_id=me["id"]))
                )
        return out

    def entities_to_plain(entities) -> list | None:
        """TL MessageEntity list (as sent by messages.sendMessage) -> a
        plain JSON-serializable list of dicts, for db.send_message/
        send_chat_message to persist. Every MessageEntity constructor
        (bold/italic/url/mention/textUrl/mentionName/...) only has flat
        int/str/bool fields, so recursing via _get_recursive_dict() is
        enough - no nested TL objects to worry about."""
        if not entities:
            return None
        plain = [e._get_recursive_dict() if isinstance(e, TL) else e for e in entities]
        # layer 225 messageEntityFormattedDate: the timestamp must be a sane unix time, the display flags are kept as sent
        return [e for e in plain if e.get("_") != "messageEntityFormattedDate" or 0 < int(e.get("date") or 0) < 2 ** 32] or None

    # "@username" -> messageEntityMention. Real Telegram apps compute and
    # send this themselves as part of `entities`, but plenty of send paths
    # (bots, minimal/older clients, this project's own test scripts) post
    # plain text with no entities at all - without a server-side fallback,
    # such an @mention rendered as inert text instead of a clickable link
    # once the message came back from history/updates, even though the
    # exact same text typed on an official client worked fine.
    _MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{3,31})\b")

    def with_auto_mention_entities(text: str | None, entities) -> list | None:
        """entities_to_plain(entities), plus a messageEntityMention for
        every @username in `text` not already covered by a client-supplied
        entity (so we never double-tag or fight a textUrl/code span the
        client deliberately put there)."""
        plain = entities_to_plain(entities) or []
        if not text:
            return plain or None
        covered = [(e.get("offset", 0), e.get("offset", 0) + e.get("length", 0)) for e in plain]
        for m in _MENTION_RE.finditer(text):
            start, end = m.start(), m.end()
            if any(start < c_end and end > c_start for c_start, c_end in covered):
                continue
            plain.append({"_": "messageEntityMention", "offset": start, "length": end - start})
        return plain or None

    def entities_from_plain(entities: list | None) -> list | None:
        """Plain dict list (as produced by entities_to_plain) -> a list of
        real TL MessageEntity objects, for embedding directly into a TL
        constructor that's about to be encoded (e.g. updateShortMessage) -
        as opposed to entities_from_row(), which additionally does the
        JSON decode for a value pulled out of the database."""
        if not entities:
            return None
        return [TL.from_dict(e) for e in entities] or None

    def entities_from_row(row: dict) -> list | None:
        """The inverse of entities_to_plain(): rebuild the TL entity list
        stored (as JSON) on a db.messages row, or None if the message has
        none. This is what makes @mentions/links/formatting still show up
        as clickable/styled after the chat is reopened and history is
        re-fetched from the server, instead of just plain text."""
        raw = row.get("entities")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return [TL.from_dict(e) for e in data] or None

    def build_message_action(row: dict) -> TL | None:
        """The MessageAction for a service-message row (chat created, title
        changed, member added/removed), or None for a regular message."""
        if not row.get("action_type"):
            return None
        data = json.loads(row["action_data"] or "{}")
        action_type = row["action_type"]
        if action_type == "chat_create":
            return TL.from_dict(
                {"_": "messageActionChatCreate", "title": data.get("title", ""), "users": data.get("users", [])}
            )
        if action_type == "channel_create":
            # Channels/supergroups need their own action - messageActionChatCreate
            # is the basic-group one and renders as "group created" on Android
            # even for a broadcast channel or megagroup.
            return TL.from_dict({"_": "messageActionChannelCreate", "title": data.get("title", "")})
        if action_type == "chat_migrate_to":
            return TL.from_dict({"_": "messageActionChatMigrateTo", "channel_id": data.get("channel_id")})
        if action_type == "channel_migrate_from":
            return TL.from_dict(
                {"_": "messageActionChannelMigrateFrom", "title": data.get("title", ""), "chat_id": data.get("chat_id")}
            )
        if action_type == "chat_add_user":
            return TL.from_dict({"_": "messageActionChatAddUser", "users": data.get("users", [])})
        if action_type == "chat_delete_user":
            return TL.from_dict({"_": "messageActionChatDeleteUser", "user_id": data.get("user_id")})
        if action_type == "chat_edit_title":
            return TL.from_dict({"_": "messageActionChatEditTitle", "title": data.get("title", "")})
        if action_type == "chat_edit_photo":
            photo_id = data.get("photo_id")
            if not photo_id:
                return TL.from_dict({"_": "messageActionChatDeletePhoto"})
            return TL.from_dict(
                {
                    "_": "messageActionChatEditPhoto",
                    "photo": TL.from_dict(photo_tl_dict(photo_id, data.get("size", 0))),
                }
            )
        custom = polls_mod.action_tl(action_type, data)
        if custom is None:
            custom = chat_settings_mod.action_tl(action_type, data)
        if custom is None:
            custom = calls_mod.action_tl(action_type, data)
        if custom is None:
            custom = groupcalls_mod.action_tl(action_type, data)
        if custom is None:
            custom = profile_mod.action_tl(action_type, data)
        if custom is None:
            custom = mx.action_tl(action_type, data)
        if custom is not None:
            return custom
        return TL.from_dict({"_": "messageActionEmpty"})

    def row_to_tl_message(row: dict, me_id: int) -> TL:
        """Build a TL 'message'/'messageService' dict from a db.messages
        row, for either a private chat, a basic group, or a channel."""
        with ah_mod.as_viewer(me_id):
            return _row_to_tl_message(row, me_id)

    def _row_to_tl_message(row: dict, me_id: int) -> TL:
        is_broadcast = False
        if row.get("to_chat_id"):
            chat = db.get_chat(row["to_chat_id"])
            peer_id = TL.from_dict(
                peer_dict_for_chat(chat) if chat is not None
                else {"_": "peerChat", "chat_id": row["to_chat_id"]}
            )
            # Broadcast channels post as the channel itself, not as
            # whoever pressed send - Telegram clients decide this purely
            # from the `post` flag on the message (not from `out`), so
            # without it a channel post renders fine the instant it comes
            # in as a live update, then flips to a normal "outgoing"
            # right-aligned bubble the moment the client re-fetches it
            # via getHistory/getChannelDifference and parses that flag
            # properly. Megagroups (supergroups) are NOT broadcast - they
            # behave like ordinary groups, own messages included.
            is_broadcast = chat is not None and chat["kind"] == "broadcast"
        else:
            other_id = row["to_user_id"] if row["from_user_id"] == me_id else row["from_user_id"]
            peer_id = TL.from_dict({"_": "peerUser", "user_id": other_id})

        action = build_message_action(row)
        if action is not None:
            action = msf.personalize_action(row, action, me_id)
            service = {
                "_": "messageService",
                "out": row["from_user_id"] == me_id,
                "post": is_broadcast,
                "id": row["id"],
                "from_id": TL.from_dict({"_": "peerUser", "user_id": row["from_user_id"]}),
                "peer_id": peer_id,
                "date": row["date"],
                "action": action,
            }
            if row.get("reply_to_msg_id"):
                # "X pinned a message" / screenshot notices point at their message
                service["reply_to"] = TL.from_dict(
                    {"_": "messageReplyHeader", "reply_to_msg_id": row["reply_to_msg_id"]}
                )
            return TL.from_dict(service)

        message_dict = {
            "_": "message",
            "out": row["from_user_id"] == me_id,
            "post": is_broadcast,
            "id": row["id"],
            "from_id": TL.from_dict({"_": "peerChannel", "channel_id": row["send_as_chat_id"]}
                                    if row.get("send_as_chat_id") else {"_": "peerUser", "user_id": row["from_user_id"]}),
            "peer_id": peer_id,
            "date": row["date"],
            "message": row["text"],
            "media": build_message_media_tl(row, me_id),
            "entities": entities_from_row(row),
            "edit_date": row.get("edit_date"),
            "media_unread": channels_mod.media_unread(row, me_id),
        }
        # reply header, channel-post copies in discussion groups (fwd_from /
        # from_id = the channel) and the comments counter of channel posts.
        message_dict.update(discussion_mod.message_extras(row, me_id))
        message_dict.update(monoforum_mod.message_extras(row, me_id))
        message_dict.update(reactions_mod.message_extras(row, me_id))
        message_dict.update(mx.message_extras(row, me_id))
        _rich = rich_mod.rich_tl(row["id"])   # layer 227 rich_message (older clients ignore the field)
        if _rich is not None:
            message_dict["rich_message"] = _rich
        return TL.from_dict(message_dict)

    def build_updates(update_list: list, users: list, chats: list, date: int) -> dict:
        return {
            "_": "updates",
            "updates": update_list,
            "users": users,
            "chats": chats,
            "date": date,
            "seq": 0,
        }

    def _personalize_out_flags(node, viewer_id: int) -> None:
        """Walk a TL object tree (in place) and recompute the 'out' flag
        of every embedded 'message'/'messageService' relative to
        `viewer_id`, instead of whatever it was baked as for whoever
        triggered the action.

        sync_updates() below builds one 'updates' envelope per mutating
        action (join/leave/kick/create/etc.) with row_to_tl_message(row,
        me["id"]) - `me` being the *actor*, not the recipient - and then
        (before this fix) fanned out that exact same object to every
        other member the change concerns. 'out' literally means "sent by
        the viewer", so baking it once for the actor and reusing it for
        everyone else meant every recipient saw out=True regardless of
        who actually did it - which is why e.g. someone else joining a
        channel rendered as "You joined this channel" for every existing
        member, not just the person who joined.
        """
        if isinstance(node, TL):
            if getattr(node, "_", None) == "message":
                paid_media_mod.personalize(node, viewer_id)   # paid media: blurred unless this viewer may see it
            if getattr(node, "_", None) in ("message", "messageService"):
                from_id = getattr(node, "from_id", None)
                if from_id is not None and getattr(from_id, "_", None) == "peerUser":
                    node.out = from_id.user_id == viewer_id
                else:
                    # direct-messages (monoforum) answers of channel admins
                    monoforum_mod.personalize_out(node, viewer_id)
            for value in list(node.__dict__.values()):
                _personalize_out_flags(value, viewer_id)
        elif isinstance(node, list):
            for item in node:
                _personalize_out_flags(item, viewer_id)

    def _personalize_peers(envelope, viewer_id: int) -> None:
        """Rebuild the `chats` and `users` of an updates envelope for one
        recipient. Handlers build them once, from the ACTOR's point of view
        (to_tl_chat(chat, actor_id) -> creator=True + full admin_rights;
        to_tl_user(self_flag=...)), and sync_updates used to push that same
        object to everybody. So a user added to a group received the group
        as if they were its creator/owner (and their own user entry without
        `self`), which the client then cached - it showed up as bogus
        owner/ban states and "can't write" errors for the invited member."""
        viewer = db.get_user(viewer_id)
        if viewer is None:
            return
        chats = getattr(envelope, "chats", None)
        if isinstance(chats, list):
            rebuilt = []
            for c in chats:
                row = db.get_chat(c.id) if getattr(c, "_", None) in ("chat", "channel") else None
                rebuilt.append(TL.from_dict(chat_or_channel_tl(row, viewer_id)) if row is not None else c)
            envelope.chats = rebuilt
        users = getattr(envelope, "users", None)
        if isinstance(users, list) and users:
            ids = [u.id for u in users if getattr(u, "id", None) is not None]
            fresh = {getattr(u, "id", None): u for u in users_tl_for_ids(ids, viewer)}
            envelope.users = [fresh.get(getattr(u, "id", None), u) for u in users]

    def _is_common_box_update(u) -> bool:
        """True for updates that live in the per-user "common" pts space
        (updateNewMessage/updateDeleteMessages/updateReadHistoryInbox/...),
        False for channel updates, which have their own per-channel pts."""
        name = getattr(u, "_", "") or ""
        if "Channel" in name:
            return False
        return (getattr(u, "pts_count", 0) or 0) > 0 and hasattr(u, "pts")

    def _assign_common_pts(update_list, uid: int) -> None:
        for u in update_list:
            if _is_common_box_update(u):
                msg = getattr(u, "message", None)
                mid = getattr(msg, "id", None) if getattr(u, "_", "") == "updateNewMessage" else None
                u.pts = db.alloc_user_pts(uid, u.pts_count, message_id=mid)
                if mid is None:
                    try:
                        db.set_pts_event_payload(uid, u.pts, TL.encode(u))
                    except Exception:
                        pass  # stays undescribed -> getDifference snapshot fallback

    async def sync_updates(
        client: Client, update_list: list, users: list, chats: list, date: int
    ) -> dict:
        """build_updates(), plus the part that was completely missing
        before: actually delivering the result to everyone else it
        concerns. Every mutating channels.*/messages.* handler used to
        build this same 'updates' envelope and return it only as the RPC
        *result* of the call - which only the connection that made the
        request ever sees. That meant a second device logged into the
        same account (or literally any other member of the chat/channel)
        never learned about the change until they happened to re-fetch
        that chat/channel some other way.

        This pushes the envelope, via Server.push_to_users, to every
        *other* currently-connected session of every user mentioned in
        `users` - i.e. everyone this update is actually relevant to
        (every handler already builds that list as "the members/
        participants affected by this change"). The connection that made
        the request is excluded since it already gets this exact object
        back as its RPC result.

        Each recipient gets their own copy with _personalize_out_flags()
        applied - see that function's docstring for why sending the
        literal same object to everyone was wrong.
        """
        _actor_for_chats = current_user(client)
        if _actor_for_chats is not None:
            chats = discussion_mod.with_referenced_channels(
                chats, [getattr(u, "message", None) for u in update_list if getattr(u, "message", None) is not None],
                _actor_for_chats["id"],
            )
        d = build_updates(update_list, users, chats, date)
        if update_list:
            user_ids = {getattr(u, "id", None) for u in users}
            user_ids.discard(None)
            actor = current_user(client)
            actor_id = actor["id"] if actor is not None else None
            if actor_id is not None:
                user_ids.add(actor_id)
            for uid in user_ids:
                envelope = TL.from_dict(copy.deepcopy(d))
                _personalize_out_flags(envelope, uid)
                _personalize_peers(envelope, uid)
                # Every user has their OWN pts sequence - see
                # db.get_user_pts. Number this copy for this recipient.
                _assign_common_pts(envelope.updates, uid)
                if uid == actor_id:
                    # The actor's requesting connection gets `d` as the RPC
                    # result and their other devices get `envelope` - both
                    # describe the very same event, so they must carry the
                    # very same pts (one allocation, copied over).
                    for src, dst in zip(envelope.updates, update_list):
                        if _is_common_box_update(dst):
                            dst.pts = src.pts
                # A deletion this recipient's session missed live (offline
                # for a moment, a dropped push, ...) must still be
                # replayable from updates.getDifference/getChannelDifference
                # once they're back - see the deleted_message_events table
                # comment in db.init_db. Log it here, against the exact pts
                # this recipient's copy of the update carries, rather than
                # in every individual deleteMessages/deleteChannelMessages
                # handler, so no future caller of sync_updates can forget to.
                for u in envelope.updates:
                    name = getattr(u, "_", None)
                    if name == "updateDeleteMessages":
                        db.log_deleted_message_event(
                            uid, list(getattr(u, "messages", []) or []), u.pts, date
                        )
                    elif name == "updateDeleteChannelMessages":
                        db.log_deleted_message_event(
                            uid,
                            list(getattr(u, "messages", []) or []),
                            u.pts,
                            date,
                            channel_id=getattr(u, "channel_id", None),
                        )
                # exclude_same_session: the app keeps several sockets on one
                # auth_key. A sibling socket of the requester must not get the
                # envelope as an unsolicited push - it would reach the client
                # BEFORE this call's rpc_result, and the client (gift purchase,
                # story upload, ...) then waits forever for its own answer.
                await client.server.push_to_users(
                    {uid}, envelope, exclude_client=client, exclude_same_session=True
                )
        return d

    def username_format_error(username: str) -> dict | None:
        """Mirrors the client-side username rules real Telegram (and the
        Telethon regex in utils.VALID_USERNAME_RE) enforce: 5-32 chars,
        starts with a letter, only letters/digits/underscore, no "__", and
        can't end with "_". Without this check the server would happily
        accept e.g. a 2-character username, which the client then can't
        ever actually resolve (it rejects short usernames locally before
        even asking the server) - so this saves that confusing dead end.
        """
        import re

        if not username:
            return None  # empty username = "remove my username", always fine
        if not re.match(r"^[A-Za-z](?:(?!__)\w){3,30}[A-Za-z0-9]$", username):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USERNAME_INVALID",
            }
        return None

    @pilt.on_message("auth.signIn")
    async def sign_in(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        session = db.get_session(auth_key_id)

        if (
            session is None
            or session["phone_code_hash"] != request.obj.phone_code_hash
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_CODE_EXPIRED",
            }

        import hmac as _hmac
        try:
            sent_at = session["code_sent_at"]
        except (IndexError, KeyError):
            sent_at = None
        if sent_at and time.time() - float(sent_at) > 300:
            db.clear_pending_code(auth_key_id)
            return {"_": "rpc_error", "error_code": 400, "error_message": "PHONE_CODE_EXPIRED"}
        _pdigits = re.sub(r"\D", "", session["pending_phone"] or "")
        if auth_mod.rate_blocked(f"si:ph:{_pdigits}", 10, 3600):
            return {"_": "rpc_error", "error_code": 420, "error_message": "FLOOD_WAIT_300"}
        ev = getattr(request.obj, "email_verification", None)
        if ev is not None and getattr(ev, "_", "") != "emailVerificationCode":
            return {"_": "rpc_error", "error_code": 400, "error_message": "EMAIL_TOKEN_INVALID"}   # Google / Apple sign-in tokens
        _given = str((getattr(ev, "code", None) if ev is not None else None) or request.obj.phone_code or "").strip()
        if not _hmac.compare_digest(str(session["code"] or "").encode(), _given.encode()):
            auth_mod.rate_hit(f"si:ph:{_pdigits}", 10, 3600)
            if not auth_mod.rate_hit(f"si:code:{auth_key_id}:{session['phone_code_hash']}", 5, 3600):
                db.clear_pending_code(auth_key_id)          # 5 wrong guesses burn this code
                return {"_": "rpc_error", "error_code": 400, "error_message": "PHONE_CODE_EXPIRED"}
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_CODE_INVALID",
            }

        phone = session["pending_phone"]
        acc = db.get_user_by_phone(phone)
        if acc is None:
            # Real Telegram would return auth.authorizationSignUpRequired
            # here and expect a follow-up auth.signUp call. To keep the
            # login flow usable with stock Telethon scripts (whose default
            # start()/sign_in() helpers don't always drive that follow-up
            # call automatically), a correct code for an unknown phone
            # number just creates the account on the spot instead.
            acc = db.create_user(phone, first_name="New User")
            auth_mod.attach_pending_email(phone, acc["id"])

        db.clear_pending_code(auth_key_id)

        if db.get_password_row(acc["id"]) is not None:
            # This account has a cloud password set - the code alone isn't
            # enough. Remember which account is waiting on the follow-up
            # auth.checkPassword (matched by this same connection's
            # auth_key_id) instead of binding the session yet.
            db.set_pending_password(auth_key_id, acc["id"])
            return {
                "_": "rpc_error",
                "error_code": 401,
                "error_message": "SESSION_PASSWORD_NEEDED",
            }

        db.bind_session(auth_key_id, acc["id"])

        return {
            "_": "auth.authorization",
            "setup_password_required": False,
            "user": TL.from_dict(to_tl_user(acc, self_flag=True, viewer_id=acc["id"])),
        }

    @pilt.on_message("auth.checkPassword")
    async def check_password(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        session = db.get_session(auth_key_id)
        pending_user_id = (
            session["pending_password_user_id"] if session is not None else None
        )
        if pending_user_id is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PASSWORD_HASH_INVALID",
            }

        ok, err = _verify_password_proof(auth_key_id, pending_user_id, request.obj.password)
        if not ok:
            return err

        acc = db.get_user(pending_user_id)
        db.bind_session(auth_key_id, pending_user_id)
        db.clear_pending_password(auth_key_id)
        db.clear_srp_challenge(auth_key_id)

        return {
            "_": "auth.authorization",
            "setup_password_required": False,
            "user": TL.from_dict(to_tl_user(acc, self_flag=True, viewer_id=acc["id"])),
        }

    @pilt.on_message("auth.cancelCode")
    async def cancel_code(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        session = db.get_session(auth_key_id)

        if (
            session is None
            or session["phone_code_hash"] != request.obj.phone_code_hash
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_CODE_EXPIRED",
            }

        db.clear_pending_code(auth_key_id)

        return {"_": "boolTrue"}

    @pilt.on_message("auth.signUp")
    async def sign_up(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        session = db.get_session(auth_key_id)

        if (
            session is None
            or session["phone_code_hash"] != request.obj.phone_code_hash
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_CODE_EXPIRED",
            }

        if messaging.strict():       # signUp does not carry the code, so only signIn (which checks it) may create accounts
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_CODE_INVALID",
            }

        phone = session["pending_phone"]
        if db.get_user_by_phone(phone) is not None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHONE_NUMBER_OCCUPIED",
            }

        acc = db.create_user(
            phone,
            first_name=request.obj.first_name or "New User",
            last_name=request.obj.last_name or "",
        )
        db.bind_session(auth_key_id, acc["id"])

        return {
            "_": "auth.authorization",
            "setup_password_required": False,
            "user": TL.from_dict(to_tl_user(acc, self_flag=True, viewer_id=acc["id"])),
        }

    @pilt.on_message("updates.getState")
    async def get_state(client: Client, request: CoreMessage, session_id: int):
        # Report the real current pts/qts/seq so a client that seeds its local state from this call gets an
        # accurate baseline (handlers reuse message row ids as pts, see build_updates() callers throughout
        # this file).
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        # Per-user pts (NOT the global max message id): the client checks
        # `its_pts + pts_count == update.pts` for every update it receives,
        # so this has to be the number the NEXT update for this user is
        # counted from. See db.get_user_pts.
        pts = db.get_user_pts(me["id"])
        # unread_count is backed by the per-user read_state watermark (see
        # db.mark_history_read/get_unread_count, populated by messages.readHistory/channels.readHistory).
        unread_count = db.get_total_unread_count(me["id"])
        return {
            "_": "updates.state",
            "pts": pts,
            "qts": secret_chats_mod.current_qts(me["id"]),
            "date": int(time.time()),
            "seq": 0,
            "unread_count": unread_count,
        }

    @pilt.on_message("updates.getDifference")
    async def get_difference(client: Client, request: CoreMessage, session_id: int):
        # A client that sees a gap between its local pts and the pts of an update (handlers like
        # messages.createChat return a message row id as pts) calls this method to catch up before applying
        # it. No per-event update history is logged to replay exactly what changed, so - same trade-off as
        # updates.getChannelDifference above - hand back a full current snapshot (all chats/dialogs/last
        # messages) whenever there's a gap. That's enough for a client to reconcile its local state.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        # pts/qts/date are unsigned counters on the wire; a negative one is a
        # corrupted client state. (pts == 0 is legal here: a freshly
        # registered account's baseline from updates.getState is 0.)
        if (request.obj.pts or 0) < 0 or (getattr(request.obj, "qts", 0) or 0) < 0:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PERSISTENT_TIMESTAMP_INVALID"}
        if (getattr(request.obj, "date", 0) or 0) < 0:
            return {"_": "rpc_error", "error_code": 400, "error_message": "DATE_EMPTY"}

        current_pts = db.get_user_pts(me["id"])
        enc_pending = secret_chats_mod.pending_for(me["id"], getattr(request.obj, "qts", 0) or 0)
        enc_messages = [m for m, _q in enc_pending]
        enc_events = secret_chats_mod.chat_updates_since(me["id"], getattr(request.obj, "date", 0) or 0)
        enc_events = enc_events + calls_mod.pending_updates(me["id"])  # a call that is ringing right now
        if request.obj.pts == current_pts:
            if enc_messages or enc_events:
                # nothing new in the pts stream, but secret-chat traffic is waiting (qts stream)
                return {
                    "_": "updates.difference",
                    "new_messages": [],
                    "new_encrypted_messages": enc_messages,
                    "other_updates": enc_events,
                    "chats": [],
                    "users": users_tl_for_ids(
                        sorted(secret_chats_mod.difference_users(me["id"], enc_pending, enc_events)), me
                    ),
                    "state": TL.from_dict(
                        {
                            "_": "updates.state",
                            "pts": current_pts,
                            "qts": secret_chats_mod.current_qts(me["id"]),
                            "date": int(time.time()),
                            "seq": 0,
                            "unread_count": db.get_total_unread_count(me["id"]),
                        }
                    ),
                }
            return {
                "_": "updates.differenceEmpty",
                "date": int(time.time()),
                "seq": 0,
            }

        # Exact replay from the per-user pts journal (db.user_pts_events):
        # every missed message / read receipt / deletion, optionally paged
        # by pts_limit (-> updates.differenceSlice). A client AHEAD of the
        # server, or a gap containing an undescribed event, falls through
        # to the snapshot below.
        if request.obj.pts < current_pts:
            events = db.get_pts_events(me["id"], request.obj.pts)
            expect = request.obj.pts
            replayable = bool(events)
            for ev in events:
                if ev["pts"] != expect + ev["pts_count"] or (ev["message_id"] is None and ev["payload"] is None):
                    replayable = False
                    break
                expect = ev["pts"]
            if replayable and expect == current_pts:
                limit = getattr(request.obj, "pts_limit", None) or 0
                taken, total = [], 0
                for ev in events:
                    if limit and taken and total + ev["pts_count"] > limit:
                        break
                    taken.append(ev)
                    total += ev["pts_count"]
                    if limit and total >= limit:
                        break
                is_last = len(taken) == len(events)
                r_messages, r_updates, r_users, r_chats = [], [], [], []
                user_ids, chat_ids = [], set()
                for ev in taken:
                    if ev["message_id"] is not None:
                        row = db.get_message(ev["message_id"])
                        if row is None:
                            continue  # deleted since; its deletion event replays too
                        # don't resurrect dialogs the user deleted / left / cleared
                        if db.message_hidden_for_user(me["id"], row):
                            continue
                        r_messages.append(row_to_tl_message(row, me["id"]))
                        user_ids += [row.get("from_user_id"), row.get("to_user_id")]
                        if row.get("to_chat_id"):
                            chat_ids.add(row["to_chat_id"])
                    else:
                        try:
                            r_updates.append(TL.decode(BytesIO(ev["payload"])))
                        except Exception:
                            logger.warning("getDifference: undecodable pts event {} -> skipped", ev["pts"])
                for cid in sorted(chat_ids):
                    chat = db.get_chat(cid)
                    if chat is not None:
                        r_chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
                        user_ids += [pp["user_id"] for pp in db.get_chat_participants(cid)]
                user_ids = [u for u in dict.fromkeys(user_ids) if u]
                r_users = users_tl_for_ids(user_ids, me)
                state_pts = current_pts if is_last else taken[-1]["pts"]
                state = TL.from_dict(
                    {
                        "_": "updates.state",
                        "pts": state_pts,
                        "qts": secret_chats_mod.current_qts(me["id"]),
                        "date": int(time.time()),
                        "seq": 0,
                        "unread_count": db.get_total_unread_count(me["id"]),
                    }
                )
                body = {
                    "new_messages": r_messages,
                    "new_encrypted_messages": enc_messages,
                    "other_updates": r_updates + enc_events,
                    "chats": r_chats,
                    "users": r_users + [u for u in users_tl_for_ids(sorted(
                        secret_chats_mod.difference_users(me["id"], enc_pending, enc_events)
                        - {x.id for x in r_users}), me)],
                }
                if is_last:
                    return {"_": "updates.difference", **body, "state": state}
                return {"_": "updates.differenceSlice", **body, "intermediate_state": state}

        new_messages = []
        other_updates = []
        chats = []
        users = []
        seen_user_ids = set()

        # Replay every message deletion this user's session missed between
        # its old pts and now - see the deleted_message_events table
        # comment in db.init_db and sync_updates' logging of it. Without
        # this, a deletion that happened while this session had a pts gap
        # was simply never told to the client: the row really is gone
        # server-side, but nothing here said so, so the client kept
        # showing it forever ("deleted for me, not for them").
        # channel_id defaults to None, which scopes this to the common
        # per-user pts space (see get_deleted_message_events) - channel
        # deletions live in each channel's own pts space and are replayed
        # by updates.getChannelDifference instead.
        deleted_ids = [ev["message_id"] for ev in db.get_deleted_message_events(
            me["id"], request.obj.pts, current_pts
        )]
        if deleted_ids:
            other_updates.append(
                TL.from_dict(
                    {
                        "_": "updateDeleteMessages",
                        "messages": deleted_ids,
                        "pts": current_pts,
                        "pts_count": 0,
                    }
                )
            )

        for row in db.get_dialogs(me["id"]):
            peer_user = db.get_user(row["peer_id"])
            if peer_user is None:
                continue
            last = db.get_history(me["id"], peer_user["id"], limit=1)
            if last:
                new_messages.append(row_to_tl_message(last[0], me["id"]))
            if peer_user["id"] not in seen_user_ids:
                seen_user_ids.add(peer_user["id"])
                users.append(TL.from_dict(to_tl_user(peer_user, self_flag=(peer_user["id"] == me["id"]), viewer_id=me["id"])))

        for row in db.get_user_chats(me["id"]):
            chat = db.get_chat(row["chat_id"])
            if chat is None:
                continue
            last = db.get_chat_history(chat["id"], limit=1)
            if last:
                new_messages.append(row_to_tl_message(last[0], me["id"]))
            chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
            if chat["kind"] == "group":
                other_updates.append(
                    TL.from_dict(
                        {
                            "_": "updateChatParticipants",
                            "participants": TL.from_dict(
                                to_tl_chat_participants(chat["id"], chat["version"])
                            ),
                        }
                    )
                )
            member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
            new_member_ids = [uid for uid in member_ids if uid not in seen_user_ids]
            seen_user_ids.update(new_member_ids)
            users.extend(users_tl_for_ids(new_member_ids, me))

        return {
            "_": "updates.difference",
            "new_messages": new_messages,
            "new_encrypted_messages": enc_messages,
            "other_updates": other_updates + enc_events,
            "chats": chats,
            "users": users + users_tl_for_ids(sorted(
                secret_chats_mod.difference_users(me["id"], enc_pending, enc_events)
                - {x.id for x in users}), me),
            "state": TL.from_dict(
                {
                    "_": "updates.state",
                    "pts": current_pts,
                    "qts": secret_chats_mod.current_qts(me["id"]),
                    "date": int(time.time()),
                    "seq": 0,
                    "unread_count": db.get_total_unread_count(me["id"]),
                }
            ),
        }

    @pilt.on_message("users.getFullUser")
    async def get_full_user(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        target = resolve_input_user(request.obj.id, me)
        if target is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_ID_INVALID",
            }

        is_self = target["id"] == me["id"]
        show_about = is_self or db.check_privacy(target["id"], "About", me["id"])
        show_photo = is_self or db.check_privacy(target["id"], "ProfilePhoto", me["id"])

        profile_photo = None
        if target["photo_id"] and show_photo:
            profile_photo = TL.from_dict(
                photo_tl_dict(target["photo_id"], len(target["photo"] or b""))
            )

        return {
            "_": "users.userFull",
            "full_user": TL.from_dict(
                {
                    "_": "userFull",
                    # Whether *we* (me) have blocked this user - not the
                    # other way around, same meaning real Telegram gives it.
                    "blocked": db.is_blocked(me["id"], target["id"]),
                    **layer225_more_mod.userfull_flags(me["id"], target["id"]),  # content protection (private chat)
                    # 1:1 audio and video calls (velkryn/methods/phone/calls.py, velkryn/methods/phone/turn.py)
                    "phone_calls_available": not target.get("bot") and target["id"] != me["id"],
                    "phone_calls_private": not db.check_privacy(target["id"], "PhoneCall", me["id"]),
                    "can_pin_message": True,
                    "has_scheduled": msm.has_scheduled(me["id"], "user", target["id"]),
                    "translations_disabled": msm.translations_disabled(me["id"], "user", target["id"]),
                    "ttl_period": msm.ttl_for(me["id"], "user", target["id"]),
                    "video_calls_available": not target.get("bot") and target["id"] != me["id"],
                    "stargifts_count": payments_mod.shown_gifts_count(target["id"]) or None,
                    "display_gifts_button": not target.get("bot"),
                    "voice_messages_forbidden": not db.check_privacy(
                        target["id"], "VoiceMessages", me["id"]
                    ),
                    "id": target["id"],
                    "about": (target["about"] or None) if show_about else None,
                    "settings": TL.from_dict(contacts_mod.peer_settings_dict(me, target)),
                    "profile_photo": profile_photo,
                    "notify_settings": account_ext_mod.notify_tl(
                        me["id"], "peer", "user", target["id"]
                    ),
                    "common_chats_count": mx.common_count(me, target),
                    # The client decides whether to even show the profile's
                    # "Posts" (pinned/saved stories) row from this flag
                    # alone - it doesn't render it just because
                    # stories.getPinnedStories would return something. Left
                    # unset (always False/absent), a user's pinned stories
                    # stayed invisible on their profile even though the
                    # active-story ring (stories_max_id/peer_stories_tl
                    # above) still worked, since that's driven by a
                    # different flag.
                    "stories_pinned_available": any(
                        target["id"] == me["id"] or db.can_view_story(r, me["id"])
                        for r in db.get_profile_stories(target["id"], 0, 0)
                    ),
                    "stories": peer_stories_tl(target["id"], me["id"]),
                    # birthday, chat theme, chat wallpaper (per viewer)
                    **chat_settings_mod.full_user_extras(me, target),
                    **contacts_mod.full_user_extras(me, target),
                    # personal photo the viewer set for this contact
                    **profile_mod.full_user_extras(me, target),
                    **account_ext_mod.full_user_extras(me, target),
                    **account_biz_mod.full_user_extras(me, target),
                    **bots_mod.full_user_extras(me, target),
                }
            ),
            # the personal channel must come along as a chat object
            "chats": [
                TL.from_dict(to_tl_channel(pc, me["id"]))
                for pc in [profile_mod.personal_channel_row(target["id"])]
                if pc is not None
            ],
            "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))],
        }

    @pilt.on_message("users.getUsers")
    async def get_users(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        result: list[TL] = []
        for inp in request.obj.id:
            target = resolve_input_user(inp, me)
            if target is None:
                result.append(TL.from_dict({"_": "userEmpty", "id": 0}))
            else:
                result.append(
                    TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))
                )

        return {
            "_": "vector",
            "data": result,
        }

    @pilt.on_message("stories.getAllStories")
    async def get_all_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        # `state`/`next` page through changes since a previous call in
        # real Telegram; this project doesn't keep a change log for
        # stories (same simplification as messages.getDialogFilters
        # etc.) so every call just returns the current full snapshot -
        # correct, just not incremental.
        # The client asks for TWO different lists with this one method:
        #   hidden=False - the main row above the chat list (everybody the
        #                  viewer has NOT hidden, their own story first);
        #   hidden=True  - only the senders the viewer moved to the
        #                  "hidden stories" folder (togglePeerStoriesHidden).
        want_hidden = bool(getattr(request.obj, "hidden", False))
        want_next = bool(getattr(request.obj, "next", False))
        owner_ids: list[int] = []
        if not want_next:  # the snapshot is never paged: a "next" page is empty
            owner_ids = [
                uid
                for uid in db.get_peers_with_stories_for_viewer(me["id"])
                if uid != me["id"] and db.is_peer_stories_hidden(me["id"], uid) == want_hidden
            ]
            # The viewer's own active stories always show first in the main
            # row, like the real "My Story" entry, and never in the hidden one.
            if not want_hidden and db.get_active_stories(me["id"]):
                owner_ids = [me["id"]] + owner_ids

        logger.info(
            "stories.getAllStories viewer={v} hidden={h} next={n}: owners={o}",
            v=me["id"], h=want_hidden, n=want_next, o=owner_ids,
        )
        peer_stories = []
        users_seen: dict[int, dict] = {}
        chats_seen: dict[int, TL] = {}
        for owner_id in owner_ids:
            if owner_id < 0:
                # channel stories only for members of that channel
                if not db.is_chat_member(-owner_id, me["id"]):
                    continue
            ps = peer_stories_tl(owner_id, me["id"])
            if ps is None:
                continue
            peer_stories.append(ps)
            if owner_id < 0:
                _ch = db.get_chat(-owner_id)
                if _ch is not None:
                    chats_seen[owner_id] = TL.from_dict(to_tl_channel(_ch, me["id"]))
                continue
            owner = db.get_user(owner_id)
            if owner is not None:
                users_seen[owner_id] = owner

        return {
            "_": "stories.allStories",
            "has_more": False,
            "count": len(peer_stories),
            "state": str(int(time.time())),
            "peer_stories": peer_stories,
            "chats": list(chats_seen.values()),
            "users": [
                TL.from_dict(to_tl_user(u, self_flag=(uid == me["id"]), viewer_id=me["id"]))
                for uid, u in users_seen.items()
            ],
            "stealth_mode": {
                "_": "storiesStealthMode",
                "active_until_date": None,
                "cooldown_until_date": None,
            },
        }

    @pilt.on_message("stories.sendStory")
    async def send_story(client: Client, request: CoreMessage, session_id: int):
        import random

        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt
        if story_remaining(me, request.obj) <= 0:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORIES_TOO_MUCH"}

        media = request.obj.media
        repost = None   # (origin peer key, origin story id, origin was modified), media_id of the source
        src_media_id = None
        fwd_peer = getattr(request.obj, "fwd_from_id", None)
        if fwd_peer is not None:
            fwd_tgt, ferr = story_target(me, fwd_peer)
            if ferr is not None:
                return ferr
            src_key = fwd_tgt[0]
            src_story = db.get_story(src_key, getattr(request.obj, "fwd_from_story", 0) or 0)
            ferr = story_share_mod.check_source(me["id"], src_key, src_story)
            if ferr is not None:
                return ferr
            repost = story_share_mod.origin_of(src_key, src_story)
            src_media_id = src_story["media_id"]
        modified = bool(getattr(request.obj, "fwd_modified", False))
        if repost is not None and not (media is not None and media._ == "inputMediaUploadedPhoto" and media.file is not None):
            media = None        # an unmodified repost reuses the source photo
        elif media is None or media._ != "inputMediaUploadedPhoto" or media.file is None:
            # Video stories (inputMediaUploadedDocument) aren't supported -
            # this server has no document/DC file pipeline at all (see
            # upload.getFile below: only photo locations are handled), so
            # silently accepting one here would just produce a story whose
            # media can never be downloaded.
            return {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_INVALID"}

        if media is not None:
            data = db.assemble_file(media.file.id)
            if not data or not looks_like_image(data):
                return {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_INVALID_DIMENSIONS"}
            modified = modified or repost is not None
        music_id, music_err = story_music_id(getattr(request.obj, "music", None), me)
        if music_err:
            return music_err
        ensure_story_areas()

        if media is None:
            media_id = src_media_id
        else:
            media_id = 2 * 10 ** 9 + 1 + _randbelow(10 ** 9)
            db.add_story_media(media_id, data, 720, 1280)

        ptype, ids = parse_story_privacy(request.obj.privacy_rules, me)
        story = db.create_story(
            key,
            media_id,
            request.obj.caption or "",
            with_auto_mention_entities(request.obj.caption, request.obj.entities),
            ptype,
            ids,
            bool(request.obj.pinned),
            bool(request.obj.noforwards),
            request.obj.period or 86400,
        )
        ensure_story_areas()
        if repost is not None:
            story_share_mod.set_repost(key, story["story_id"], repost, modified)
            story = db.get_story(key, story["story_id"])
        if music_id:
            db.get_conn().execute("UPDATE stories SET music_doc_id = ? WHERE peer_id = ? AND story_id = ?",
                                  (music_id, key, story["story_id"]))
            db.get_conn().commit()
            story = db.get_story(key, story["story_id"])
        _aj = areas_to_json(getattr(request.obj, "media_areas", None))
        if _aj:
            db.get_conn().execute("UPDATE stories SET media_areas = ? WHERE peer_id = ? AND story_id = ?",
                                  (_aj, key, story["story_id"]))
            db.get_conn().commit()
            story = db.get_story(key, story["story_id"])

        update_list = [
            TL.from_dict(
                {"_": "updateStoryID", "id": story["story_id"], "random_id": request.obj.random_id}
            ),
            TL.from_dict(
                {
                    "_": "updateStory",
                    "peer": story_peer_tl(key),
                    "story": story_item_tl(story, for_owner=True, viewer_id=me["id"]),
                }
            ),
        ]
        envelope = TL.from_dict(
            build_updates(update_list, *story_owner_objs(key, me["id"]), story["date"])
        )

        await push_story_items(
            client, key, {**{uid: [story] for uid in story_audience(story)}, me["id"]: [story]}
        )

        return envelope

    @pilt.on_message("stories.editStory")
    async def edit_story(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt

        story = db.get_story(key, request.obj.id)
        if story is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        media_id = None
        if request.obj.media is not None:
            media = request.obj.media
            if media._ != "inputMediaUploadedPhoto" or media.file is None:
                return {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_INVALID"}
            data = db.assemble_file(media.file.id)
            if not data or not looks_like_image(data):
                return {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_INVALID_DIMENSIONS"}
            import random

            media_id = 2 * 10 ** 9 + 1 + _randbelow(10 ** 9)
            db.add_story_media(media_id, data, 720, 1280)

        ptype = ids = None
        if request.obj.privacy_rules is not None:
            ptype, ids = parse_story_privacy(request.obj.privacy_rules, me)

        audience_before = story_audience(story)
        entities_set = request.obj.caption is not None
        story = db.edit_story(
            key,
            request.obj.id,
            media_id=media_id,
            caption=request.obj.caption,
            entities=with_auto_mention_entities(request.obj.caption, request.obj.entities) if entities_set else None,
            entities_set=entities_set,
            privacy_type=ptype,
            privacy_user_ids=ids,
        )
        if story is not None and getattr(request.obj, "music", None) is not None:
            m_id, m_err = story_music_id(request.obj.music, me)
            if m_err:
                return m_err
            ensure_story_areas()
            db.get_conn().execute("UPDATE stories SET music_doc_id = ? WHERE peer_id = ? AND story_id = ?",
                                  (m_id, key, request.obj.id))
            db.get_conn().commit()
            story = db.get_story(key, request.obj.id)
        if story is not None and getattr(request.obj, "media_areas", None) is not None:
            ensure_story_areas()
            db.get_conn().execute("UPDATE stories SET media_areas = ? WHERE peer_id = ? AND story_id = ?",
                                  (areas_to_json(request.obj.media_areas), key, request.obj.id))
            db.get_conn().commit()
            story = db.get_story(key, request.obj.id)

        update = TL.from_dict(
            {
                "_": "updateStory",
                "peer": story_peer_tl(key),
                "story": story_item_tl(story, for_owner=True, viewer_id=me["id"]),
            }
        )
        envelope = TL.from_dict(
            build_updates([update], *story_owner_objs(key, me["id"]), int(time.time()))
        )

        audience = story_audience(story)
        per_viewer = {uid: [story] for uid in audience}
        # Someone who lost access because the privacy changed must drop it.
        for uid in audience_before - audience:
            per_viewer[uid] = [story["story_id"]]
        await push_story_items(client, key, {**per_viewer, me["id"]: [story]})

        return envelope

    @pilt.on_message("stories.deleteStories")
    async def delete_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt

        # Work out who could still see each story *before* deleting it, so
        # we know who to notify.
        existing = db.get_stories_by_ids(key, list(request.obj.id))
        audiences: dict[int, list[int]] = {}
        for story_id, story in existing.items():
            if not story["deleted"]:
                for uid in story_audience(story):
                    audiences.setdefault(uid, []).append(story_id)

        deleted_ids = db.delete_stories(key, list(request.obj.id))

        per_viewer = {uid: list(ids) for uid, ids in audiences.items()}
        if deleted_ids:
            per_viewer[me["id"]] = list(deleted_ids)  # own other sessions
        await push_story_items(client, key, per_viewer)

        return {"_": "vector", "data": deleted_ids}

    @pilt.on_message("stories.togglePinned")
    async def toggle_pinned_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt

        updated = db.toggle_pinned_stories(key, list(request.obj.id), bool(request.obj.pinned))
        # The profile's story list lives off updateStory: send every changed
        # story (new `pinned` flag) to the owner's other sessions and to
        # everyone who can see it. A story that already expired and just got
        # unpinned disappears from the profile for the others.
        now_ts = int(time.time())
        per_viewer: dict[int, list] = {}
        for sid in updated:
            st = db.get_story(key, sid)
            if st is None:
                continue
            gone = (not st["pinned"]) and st["expire_date"] <= now_ts
            for uid in story_audience(st):
                per_viewer.setdefault(uid, []).append(sid if gone else st)
            per_viewer.setdefault(me["id"], []).append(st)
        await push_story_items(client, key, per_viewer)
        return {"_": "vector", "data": updated}

    @pilt.on_message("stories.getPinnedStories")
    async def get_pinned_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        is_owner = story_is_owner(key, me["id"])

        def _can_see(r: dict) -> bool:
            return is_owner or db.can_view_story(r, me["id"])

        # Visibility is applied to the *whole* list first and only then
        # paged: filtering an already-cut page (the old way) returned short
        # or empty pages whenever someone's stories were hidden from this
        # viewer, and the client kept asking for the next one.
        everything = [r for r in db.get_profile_stories(key, 0, 0) if _can_see(r)]
        # the client sends offset_id=-1 for "start from the newest": anything <= 0 means no offset
        offset_id = max(int(request.obj.offset_id or 0), 0)
        limit = max(1, min(int(request.obj.limit or 20), 100))
        page = [r for r in everything if not offset_id or r["story_id"] < offset_id][:limit]
        shown_ids = {r["story_id"] for r in everything}
        pinned_to_top = [i for i in db.get_pinned_to_top(key) if i in shown_ids] or None
        logger.info(
            "stories.getPinnedStories viewer={v} owner={o}: {n} on profile, page of {p} (offset_id={off})",
            v=me["id"], o=key, n=len(everything), p=len(page), off=offset_id,
        )

        return {
            "_": "stories.stories",
            "count": max(len(everything), len(page)),
            # Everything in this answer is, by definition, shown on the profile:
            # an active story that was not pinned is reported as pinned too, or
            # the client's "Posts" grid drops it as "not a profile post".
            "stories": [
                story_item_tl(r, for_owner=is_owner, viewer_id=me["id"], force_pinned=True) for r in page
            ],
            "pinned_to_top": pinned_to_top,
            "chats": story_owner_objs(key, me["id"])[1],
            "users": story_owner_objs(key, me["id"])[0],
        }

    @pilt.on_message("stories.getStoriesArchive")
    async def get_stories_archive(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt

        rows = db.get_stories_archive(key, max(int(request.obj.offset_id or 0), 0), request.obj.limit or 20)
        return {
            "_": "stories.stories",
            "count": max(len(db.get_stories_archive(key, 0, 10 ** 6)), len(rows)),
            "stories": [story_item_tl(r, for_owner=True, viewer_id=me["id"]) for r in rows],
            "pinned_to_top": db.get_pinned_to_top(key) or None,
            "chats": story_owner_objs(key, me["id"])[1],
            "users": story_owner_objs(key, me["id"])[0],
        }

    @pilt.on_message("stories.getStoriesByID")
    async def get_stories_by_id(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt
        is_owner = story_is_owner(key, me["id"])

        by_id = db.get_stories_by_ids(key, list(request.obj.id))
        result = []
        for story_id in request.obj.id:
            story = by_id.get(story_id)
            if story is None or story["deleted"] or not (is_owner or db.can_view_story(story, me["id"])):
                result.append(TL.from_dict({"_": "storyItemDeleted", "id": story_id}))
            else:
                result.append(story_item_tl(story, for_owner=is_owner, viewer_id=me["id"]))

        return {
            "_": "stories.stories",
            "count": len(result),
            "stories": result,
            "pinned_to_top": None,
            "chats": story_owner_objs(key, me["id"])[1],
            "users": story_owner_objs(key, me["id"])[0],
        }

    @pilt.on_message("stories.getAlbums")
    async def get_albums(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        albums = db.get_albums(key)
        if not story_is_owner(key, me["id"]):
            # Albums are shown on anyone's profile (the album chips next to "Posts"). A viewer only gets albums
            # holding something he can see.
            def _has_visible(a: dict) -> bool:
                by_id = db.get_stories_by_ids(key, db.get_album_story_ids(key, a["album_id"]))
                return any(not r["deleted"] and db.can_view_story(r, me["id"]) for r in by_id.values())

            albums = [a for a in albums if _has_visible(a)]
        # `hash` lets the client skip re-downloading albums it already has: a checksum of the album ids + titles.
        import zlib
        ahash = zlib.crc32(json.dumps([[a["album_id"], a.get("title")] for a in albums]).encode()) & 0x7FFFFFFF
        if albums and request.obj.hash and request.obj.hash == ahash:
            return {"_": "stories.albumsNotModified"}
        return {
            "_": "stories.albums",
            "hash": ahash,
            "albums": [story_album_tl(a) for a in albums],
        }

    @pilt.on_message("stories.getAlbumStories")
    async def get_album_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt
        is_owner = story_is_owner(key, me["id"])

        if db.get_album(key, request.obj.album_id) is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ALBUM_INVALID"}

        rows = db.get_album_stories(
            key, request.obj.album_id, request.obj.offset or 0, request.obj.limit or 20
        )
        visible = [
            r for r in rows if not r["deleted"] and (is_owner or db.can_view_story(r, me["id"]))
        ]

        return {
            "_": "stories.stories",
            "count": len(visible),
            "stories": [story_item_tl(r, for_owner=is_owner, viewer_id=me["id"]) for r in visible],
            "pinned_to_top": None,
            "chats": story_owner_objs(key, me["id"])[1],
            "users": story_owner_objs(key, me["id"])[0],
        }

    @pilt.on_message("stories.createAlbum")
    async def create_album(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key = tgt[0]

        album = db.create_album(key, request.obj.title, list(request.obj.stories or []))
        return story_album_tl(album)

    @pilt.on_message("stories.updateAlbum")
    async def update_album(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key = tgt[0]

        album = db.update_album(
            key,
            request.obj.album_id,
            title=request.obj.title,
            delete_story_ids=list(request.obj.delete_stories or []),
            add_story_ids=list(request.obj.add_stories or []),
            order=list(request.obj.order or []),
        )
        if album is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ALBUM_INVALID"}
        return story_album_tl(album)

    @pilt.on_message("stories.reorderAlbums")
    async def reorder_albums(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key = tgt[0]

        db.reorder_albums(key, list(request.obj.order or []))
        return {"_": "boolTrue"}

    @pilt.on_message("stories.deleteAlbum")
    async def delete_album(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key = tgt[0]

        if not db.delete_album(key, request.obj.album_id):
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ALBUM_INVALID"}
        return {"_": "boolTrue"}

    @pilt.on_message("stories.toggleAllStoriesHidden")
    async def toggle_all_stories_hidden(client: Client, request: CoreMessage, session_id: int):
        """Moves the stories of every non-contact into / out of the "archived" folder at once."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        import velkryn.methods.db.contacts_db as contacts_db
        hidden = bool(request.obj.hidden)
        for pid in db.get_peers_with_stories_for_viewer(me["id"]):
            if pid == me["id"] or pid < 0 or contacts_db.is_contact(me["id"], pid):
                continue
            db.set_peer_stories_hidden(me["id"], pid, hidden)
        return {"_": "boolTrue"}

    @pilt.on_message("stories.readStories")
    async def read_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        max_id = request.obj.max_id or 0
        db.mark_stories_read(me["id"], key, max_id)

        read_ids = [
            s["story_id"] for s in db.get_active_stories(key) if s["story_id"] <= max_id
        ]

        # Sync the read watermark to the reader's other devices.
        update = TL.from_dict(
            {
                "_": "updateReadStories",
                "peer": story_peer_tl(key),
                "max_id": max_id,
            }
        )
        envelope = TL.from_dict(build_updates([update], [], [], int(time.time())))
        await client.server.push_to_users({me["id"]}, envelope, exclude_client=client)

        return {"_": "vector", "data": read_ids}

    @pilt.on_message("stories.incrementStoryViews")
    async def increment_story_views(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        for story_id in request.obj.id:
            story = db.get_story(key, story_id)
            if (story is not None and db.can_view_story(story, me["id"]) and me["id"] != key
                    and not stealth_active(me["id"])):
                db.record_story_view(key, story_id, me["id"])

        return {"_": "boolTrue"}

    @pilt.on_message("stories.getStoryViewsList")
    async def get_story_views_list(client: Client, request: CoreMessage, session_id: int):
        """Who viewed a story (and with which reaction).  Personal stories: the owner; channel stories: the channel's
        creator / admins with post_stories.  Supports the request's ``q`` (name / username search), ``just_contacts``
        and ``reactions_first``."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        o = request.obj
        tgt, terr = story_target(me, o.peer)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt
        if not story_is_owner(key, me["id"]):
            # Only the story's own owner (or the channel's admins) can see who viewed it.
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}

        story = db.get_story(key, o.id)
        if story is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        try:
            offset = int(o.offset) if o.offset else 0
        except (TypeError, ValueError):
            offset = 0
        limit = max(1, min(int(o.limit or 20), 100))
        q = (getattr(o, "q", None) or "").strip().lower().lstrip("@")
        just_contacts = bool(getattr(o, "just_contacts", False))
        reactions_first = bool(getattr(o, "reactions_first", False))
        total_all = db.get_story_view_count(key, o.id)

        def reaction_of(uid):
            return db.get_story_reaction(key, o.id, uid)

        if q or just_contacts or reactions_first:
            import velkryn.methods.db.contacts_db as contacts_db
            rows = db.get_story_viewers(key, o.id, 0, max(total_all, 1))
            kept = []
            for v in rows:
                u = db.get_user(v["viewer_id"])
                if u is None:
                    continue
                if just_contacts and not contacts_db.is_contact(me["id"], u["id"]):
                    continue
                if q:
                    hay = " ".join(str(u.get(f) or "") for f in ("first_name", "last_name", "username")).lower()
                    if q not in hay:
                        continue
                kept.append((v, u, reaction_of(u["id"])))
            if reactions_first:
                kept.sort(key=lambda t: t[2] is None)          # stable: newest first inside each group
            total = len(kept)
            kept = kept[offset:offset + limit]
            viewers = [t[0] for t in kept]
            users = [t[1] for t in kept]
            viewer_reactions = {t[1]["id"]: t[2] for t in kept}
        else:
            viewers = db.get_story_viewers(key, o.id, offset, limit)
            total = total_all
            users = [db.get_user(v["viewer_id"]) for v in viewers]
            users = [u for u in users if u is not None]
            viewer_reactions = {v["viewer_id"]: reaction_of(v["viewer_id"]) for v in viewers}

        next_offset = str(offset + len(viewers)) if offset + len(viewers) < total else None

        return {
            "_": "stories.storyViewsList",
            "count": total,
            "views_count": total_all,
            "forwards_count": story_share_mod.forwards_count(key, o.id),
            "reactions_count": db.get_story_reaction_total(key, o.id),
            "views": [
                TL.from_dict(
                    {
                        "_": "storyView",
                        "blocked": False,
                        "blocked_my_stories_from": False,
                        "user_id": v["viewer_id"],
                        "date": v["date"],
                        "reaction": (
                            reaction_json_to_tl(viewer_reactions[v["viewer_id"]])
                            if viewer_reactions.get(v["viewer_id"]) is not None
                            else None
                        ),
                    }
                )
                for v in viewers
                if v["viewer_id"] in viewer_reactions
            ],
            "chats": [],
            "users": [TL.from_dict(to_tl_user(u, self_flag=False, viewer_id=me["id"])) for u in users],
            "next_offset": next_offset,
        }

    @pilt.on_message("stories.getStoriesViews")
    async def get_stories_views(client: Client, request: CoreMessage, session_id: int):
        """View / reaction counters of the stories of ``peer`` (a user or a channel).  The viewer list preview
        (recent_viewers) is only for the owner / the channel's admins; everybody else gets the public counters."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt
        is_owner = story_is_owner(key, me["id"])

        views, users = [], {}
        for story_id in request.obj.id:
            story = db.get_story(key, story_id)
            if story is not None and not is_owner and not db.can_view_story(story, me["id"]):
                story = None
            count = db.get_story_view_count(key, story_id) if story else 0
            recent = db.get_story_viewers(key, story_id, 0, 3) if (story and is_owner) else []
            reaction_counts = db.get_story_reaction_counts(key, story_id) if story else []
            reactions_total = sum(c for _, c in reaction_counts)
            for v in recent:
                u = db.get_user(v["viewer_id"])
                if u is not None:
                    users[u["id"]] = u
            views.append(
                TL.from_dict(
                    {
                        "_": "storyViews",
                        "has_viewers": count > 0,
                        "views_count": count,
                        "forwards_count": (story_share_mod.forwards_count(key, story_id) or None) if is_owner else None,
                        "reactions": (
                            [
                                TL.from_dict(
                                    {
                                        "_": "reactionCount",
                                        "chosen_order": None,
                                        "reaction": reaction_json_to_tl(r),
                                        "count": c,
                                    }
                                )
                                for r, c in reaction_counts
                            ]
                            or None
                        ),
                        "reactions_count": reactions_total or None,
                        "recent_viewers": [v["viewer_id"] for v in recent] or None,
                    }
                )
            )

        return {
            "_": "stories.storyViews",
            "views": views,
            "users": [TL.from_dict(to_tl_user(u, self_flag=False, viewer_id=me["id"])) for u in users.values()],
        }

    @pilt.on_message("stories.exportStoryLink")
    async def export_story_link(client: Client, request: CoreMessage, session_id: int):
        """t.me link of a story of a user or a channel.  The link only points at the story: who may open it is still
        decided by the story's privacy.  A story the caller cannot see (or that does not exist) is STORY_ID_INVALID."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, is_chan = tgt

        story = db.get_story(key, request.obj.id)
        if story is None or (not story_is_owner(key, me["id"]) and not db.can_view_story(story, me["id"])):
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        handle = owner.get("username")
        if handle:
            link = f"https://t.me/{handle}/s/{request.obj.id}"
        elif is_chan:
            link = f"https://t.me/c/{owner['id']}/s/{request.obj.id}"        # private channel: the id link
        else:
            link = f"https://t.me/id{owner['id']}/s/{request.obj.id}"        # no username: id form (as before)
        return {"_": "exportedStoryLink", "link": link}

    @pilt.on_message("stories.report")
    async def report_story(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        o = request.obj
        tgt, terr = story_target(me, o.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt
        if story_is_owner(key, me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        by_id = db.get_stories_by_ids(key, list(o.id or []))
        ids = [i for i in (o.id or [])
               if (st := by_id.get(i)) is not None and not st["deleted"] and db.can_view_story(st, me["id"])]
        if not ids:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}
        option = bytes(getattr(o, "option", b"") or b"")
        message = (getattr(o, "message", "") or "")[:500]
        options = (("Spam", b"spam"), ("Violence", b"violence"), ("Pornography", b"porn"),
                   ("Child abuse", b"child_abuse"), ("Illegal goods", b"illegal"), ("Other", b"other"))
        if not option:
            return TL.from_dict({
                "_": "reportResultChooseOption", "title": "Why are you reporting this story?",
                "options": [TL.from_dict({"_": "messageReportOption", "text": t, "option": b}) for t, b in options]})
        if option not in {b for _, b in options}:
            return {"_": "rpc_error", "error_code": 400, "error_message": "OPTION_INVALID"}
        if option == b"other" and not message:
            return TL.from_dict({"_": "reportResultAddComment", "optional": False, "option": option})
        conn = db.get_conn()
        conn.execute(
            "CREATE TABLE IF NOT EXISTS story_reports (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, "
            "peer_id INTEGER NOT NULL, story_ids TEXT NOT NULL, option TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', "
            "date INTEGER NOT NULL)")
        conn.execute(
            "INSERT INTO story_reports (user_id, peer_id, story_ids, option, message, date) VALUES (?,?,?,?,?,?)",
            (me["id"], key, json.dumps(ids), option.decode(), message, int(time.time())))
        conn.commit()
        return {"_": "reportResultReported"}

    STEALTH_PAST = 5 * 60       # seconds of already-made views that get hidden too
    STEALTH_FUTURE = 25 * 60
    STEALTH_COOLDOWN = 3600

    def stealth_state(user_id: int) -> dict:
        return account_ext_mod.kv_get(user_id, "stories_stealth", {}) or {}

    def stealth_active(user_id: int) -> bool:
        return stealth_state(user_id).get("until", 0) > time.time()

    def stealth_tl(user_id: int):
        st = stealth_state(user_id)
        d = {"_": "storiesStealthMode"}
        if st.get("until", 0) > time.time():
            d["active_until_date"] = st["until"]
        if st.get("cooldown", 0) > time.time():
            d["cooldown_until_date"] = st["cooldown"]
        return TL.from_dict(d)

    @pilt.on_message("stories.activateStealthMode")
    async def activate_stealth_mode(client: Client, request: CoreMessage, session_id: int):
        """Stealth: for the next 25 minutes the viewer's story views are not recorded (the owner sees nothing), and
        views made during the last 5 minutes are withdrawn. A 1 hour cooldown follows."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        now = int(time.time())
        st = stealth_state(me["id"])
        if st.get("cooldown", 0) > now:
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORIES_STEALTH_COOLDOWN"}
        if getattr(request.obj, "past", False):
            conn = db.get_conn()
            for r in conn.execute("SELECT peer_id, story_id FROM story_views WHERE viewer_id=? AND date>=?",
                                  (me["id"], now - STEALTH_PAST)).fetchall():
                conn.execute("DELETE FROM story_views WHERE peer_id=? AND story_id=? AND viewer_id=?",
                             (r["peer_id"], r["story_id"], me["id"]))
                conn.execute("UPDATE stories SET views_count = MAX(0, views_count - 1) WHERE peer_id=? AND story_id=?",
                             (r["peer_id"], r["story_id"]))
            conn.commit()
        if getattr(request.obj, "future", False):
            st = {"until": now + STEALTH_FUTURE, "cooldown": now + STEALTH_COOLDOWN}
            account_ext_mod.kv_set(me["id"], "stories_stealth", st)
        update = TL.from_dict({"_": "updateStoriesStealthMode", "stealth_mode": stealth_tl(me["id"])})
        return TL.from_dict(build_updates([update], [], [], now))

    @pilt.on_message("stories.getPeerStories")
    async def get_peer_stories(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        stories = peer_stories_tl(key, me["id"])
        if stories is None:
            stories = TL.from_dict(
                {
                    "_": "peerStories",
                    "peer": story_peer_tl(key),
                    "max_read_id": db.get_story_read_max(me["id"], key) or None,
                    "stories": [],
                }
            )

        return {
            "_": "stories.peerStories",
            "stories": stories,
            "chats": story_owner_objs(key, me["id"])[1],
            "users": story_owner_objs(key, me["id"])[0],
        }

    @pilt.on_message("stories.getAllReadPeerStories")
    async def get_all_read_peer_stories(client: Client, request: CoreMessage, session_id: int):
        """The viewer's read watermarks, as one updateReadStories per peer."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        rows = db.get_conn().execute(
            "SELECT peer_id, max_id FROM story_read_state WHERE user_id = ? AND max_id > 0", (me["id"],)).fetchall()
        updates = [TL.from_dict({"_": "updateReadStories", "peer": story_peer_tl(r["peer_id"]), "max_id": r["max_id"]})
                   for r in rows]
        return TL.from_dict(build_updates(updates, [], [], int(time.time())))

    @pilt.on_message("stories.getPeerMaxIDs")
    async def get_peer_max_ids(client: Client, request: CoreMessage, session_id: int):
        """For every requested peer: the newest active story the viewer can see (RecentStory), empty if none."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        out = []
        for inp in request.obj.id or []:
            tgt, terr = story_target(me, inp)
            if terr is not None:
                return terr
            key = tgt[0]
            ids = [s["story_id"] for s in db.get_active_stories(key) if db.can_view_story(s, me["id"])]
            out.append(TL.from_dict({"_": "recentStory", "max_id": max(ids)}) if ids
                       else TL.from_dict({"_": "recentStory"}))
        return {"_": "vector", "data": out}

    @pilt.on_message("stories.togglePeerStoriesHidden")
    async def toggle_peer_stories_hidden(client: Client, request: CoreMessage, session_id: int):
        """Move the stories of a user / channel to (or back from) the hidden list.  The ``stories_hidden`` flag lives
        on the user / channel object: it is refreshed on my other devices."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, is_chan = tgt

        db.set_peer_stories_hidden(me["id"], key, bool(request.obj.hidden))
        if is_chan:
            ch = db.get_chat(owner["id"]) or owner
            env = build_updates([TL.from_dict({"_": "updateChannel", "channel_id": ch["id"]})], [],
                                [TL.from_dict(to_tl_channel(ch, me["id"]))], int(time.time()))
            await client.server.push_to_users({me["id"]}, TL.from_dict(env), exclude_client=client,
                                              exclude_same_session=True)
        else:
            await push_user_changed(client, owner, viewer_ids={me["id"]}, include_own=False)
        return {"_": "boolTrue"}

    STORY_LIMIT_FREE, STORY_LIMIT_PREMIUM, STORY_LIMIT_CHANNEL = 3, 100, 10

    def story_remaining(me: dict, obj) -> int:
        """How many more stories may be active right now: 3 for a plain user, 100 with Premium, 10 per channel / group."""
        peer = getattr(obj, "peer", None)
        key, limit = me["id"], None
        if peer is not None:
            tgt, terr = story_target(me, peer, manage=True)
            if terr is None:
                key = tgt[0]
        if key < 0:
            limit = STORY_LIMIT_CHANNEL
        else:
            from velkryn.methods.premium import premium as _prem
            limit = STORY_LIMIT_PREMIUM if _prem.is_premium(me["id"]) else STORY_LIMIT_FREE
        used = db.get_conn().execute(
            "SELECT COUNT(*) FROM stories WHERE peer_id = ? AND deleted = 0 AND expire_date > ?",
            (key, int(time.time()))).fetchone()[0]
        return max(0, limit - used)

    @pilt.on_message("stories.canSendStory")
    async def can_send_story(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        # channel peers: only creator / admins with post_stories may post
        if getattr(request.obj, "peer", None) is not None:
            _tgt, terr = story_target(me, request.obj.peer, manage=True)
            if terr is not None:
                return terr
        return {"_": "stories.canSendStoryCount", "count_remains": story_remaining(me, request.obj)}

    @pilt.on_message("stories.getChatsToSend")
    async def get_chats_to_send(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chats = db.get_channels_for_posting_stories(me["id"])
        return {
            "_": "messages.chats",
            "chats": [TL.from_dict(to_tl_channel(c, me["id"])) for c in chats],
        }

    @pilt.on_message("stories.togglePinnedToTop")
    async def toggle_pinned_to_top(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt

        ids = list(request.obj.id)
        if len(ids) > 3:
            # Real Telegram caps the "always show these first" selection
            # at 3 stories.
            return {"_": "rpc_error", "error_code": 400, "error_message": "PINNED_TOO_MUCH"}

        existing = db.get_stories_by_ids(key, ids)
        for story_id in ids:
            story = existing.get(story_id)
            if story is None or story["deleted"] or not story["pinned"]:
                # Only stories already kept on the profile (pinned=1, via
                # stories.togglePinned) can be promoted to the top row.
                return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        db.set_pinned_to_top(key, ids)
        return {"_": "boolTrue"}

    @pilt.on_message("stories.getStoryReactionsList")
    async def get_story_reactions_list(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, _is_chan = tgt

        story = db.get_story(key, request.obj.id)
        if story is None or not db.can_view_story(story, me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        reaction_filter = None
        if request.obj.reaction is not None:
            ok, reaction_filter = reaction_from_tl(request.obj.reaction)
            if not ok:
                return {"_": "rpc_error", "error_code": 400, "error_message": "REACTION_INVALID"}

        try:
            offset = int(request.obj.offset) if request.obj.offset else 0
        except (TypeError, ValueError):
            offset = 0
        limit = request.obj.limit or 20

        rows = db.get_story_reactions_list(key, request.obj.id, offset, limit, reaction_filter)
        total = db.get_story_reaction_total(key, request.obj.id, reaction_filter)
        # forwards_first (forward-sourced reactions surfaced first) has
        # nothing to sort by - this project doesn't model story forwards
        # at all, so every reaction is a "direct" one and the flag is a
        # no-op here.

        user_ids = {r["user_id"] for r in rows}
        users = {uid: db.get_user(uid) for uid in user_ids}
        users = {uid: u for uid, u in users.items() if u is not None}

        next_offset = str(offset + len(rows)) if offset + len(rows) < total else None

        return {
            "_": "stories.storyReactionsList",
            "count": total,
            "reactions": [
                TL.from_dict(
                    {
                        "_": "storyReaction",
                        "peer_id": TL.from_dict({"_": "peerUser", "user_id": r["user_id"]}),
                        "date": r["date"],
                        "reaction": reaction_json_to_tl(json.loads(r["reaction"])),
                    }
                )
                for r in rows
                if r["user_id"] in users
            ],
            "chats": [],
            "users": [
                TL.from_dict(to_tl_user(u, self_flag=(uid == me["id"]), viewer_id=me["id"]))
                for uid, u in users.items()
            ],
            "next_offset": next_offset,
        }

    @pilt.on_message("stories.searchPosts")
    async def search_posts(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        ensure_story_areas()
        area = request.obj.area._get_recursive_dict() if request.obj.area is not None else None

        peer_id = None
        if request.obj.peer is not None:
            resolved = resolve_input_peer(request.obj.peer, me)
            if resolved is None or resolved[0] != "user":
                return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
            peer_id = resolved[1]["id"]

        hashtag = (request.obj.hashtag or "").lstrip("#") or None
        limit = request.obj.limit or 20

        if area is not None:
            rows = [r for r in db.search_stories(hashtag, peer_id, request.obj.offset or "", 500) if area_matches(r, area)]
        else:
            rows = db.search_stories(hashtag, peer_id, request.obj.offset or "", limit + 1)
        visible = [r for r in rows if db.can_view_story(r, me["id"])][:limit]
        has_more = len(rows) > limit

        next_offset = None
        if has_more and visible:
            last = visible[-1]
            next_offset = "{}:{}:{}".format(last["date"], last["peer_id"], last["story_id"])

        owner_ids = {r["peer_id"] for r in visible}
        owners = {uid: db.get_user(uid) for uid in owner_ids}
        owners = {uid: u for uid, u in owners.items() if u is not None}

        return {
            "_": "stories.foundStories",
            "count": len(visible),
            "stories": [
                TL.from_dict(
                    {
                        "_": "foundStory",
                        "peer": TL.from_dict({"_": "peerUser", "user_id": r["peer_id"]}),
                        "story": story_item_tl(
                            r, for_owner=(r["peer_id"] == me["id"]), viewer_id=me["id"]
                        ),
                    }
                )
                for r in visible
                if r["peer_id"] in owners
            ],
            "next_offset": next_offset,
            "chats": [],
            "users": [
                TL.from_dict(to_tl_user(u, self_flag=(uid == me["id"]), viewer_id=me["id"]))
                for uid, u in owners.items()
            ],
        }

    @pilt.on_message("stories.sendReaction")
    async def send_story_reaction(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        tgt, terr = story_target(me, request.obj.peer)
        if terr is not None:
            return terr
        key, owner, is_chan = tgt

        story = db.get_story(key, request.obj.story_id)
        if story is None or not db.can_view_story(story, me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "STORY_ID_INVALID"}

        ok, reaction_json = reaction_from_tl(request.obj.reaction)
        if not ok:
            # reactionPaid needs a Telegram Stars balance/ledger, which
            # this project doesn't model - see reaction_from_tl.
            return {"_": "rpc_error", "error_code": 400, "error_message": "REACTION_INVALID"}
        # add_to_recent: remember it in the "recent reactions" row of the picker
        # (the same list messages.getRecentReactions serves).
        if reaction_json is not None and getattr(request.obj, "add_to_recent", False):
            reactions_mod.add_recent(me["id"], [reaction_json])

        db.set_story_reaction(key, request.obj.story_id, me["id"], reaction_json)
        reaction_tl = reaction_json_to_tl(reaction_json)
        now = int(time.time())

        self_update = TL.from_dict(
            {
                "_": "updateSentStoryReaction",
                "peer": story_peer_tl(key),
                "story_id": request.obj.story_id,
                "reaction": reaction_tl,
            }
        )
        _own_users, own_chats = story_owner_objs(key, me["id"])
        envelope = TL.from_dict(
            build_updates([self_update], [TL.from_dict(to_tl_user(me, self_flag=True))], own_chats, now)
        )

        # the owner (or, for a channel story, its admins) learns who reacted
        notify = story_admin_ids(key) - {me["id"]}
        if notify:
            owner_update = TL.from_dict(
                {
                    "_": "updateNewStoryReaction",
                    "story_id": request.obj.story_id,
                    "peer": TL.from_dict({"_": "peerUser", "user_id": me["id"]}),
                    "reaction": reaction_tl,
                }
            )
            owner_envelope = TL.from_dict(
                build_updates(
                    [owner_update], [TL.from_dict(to_tl_user(me, self_flag=False, viewer_id=(next(iter(notify)) if len(notify) == 1 else None)))], [], now
                )
            )
            await client.server.push_to_users(notify, owner_envelope, exclude_client=client)

        return envelope

    @pilt.on_message("stories.startLive")
    async def start_live_story(client: Client, request: CoreMessage, session_id: int):
        """A live story: an ordinary story whose media is ``messageMediaVideoStream`` backed by a group call.
        ``rtmp_stream``: the video comes from an RTMP publisher (key from phone.getGroupCallStreamRtmpUrl with
        live_story=true, ingest in velkryn/methods/phone/rtmp.py); otherwise the owner's app joins the call and streams over WebRTC."""
        o = request.obj
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        tgt, terr = story_target(me, o.peer, manage=True)
        if terr is not None:
            return terr
        key, _owner_row, _is_chan = tgt
        caption = o.caption or ""
        if len(caption) > 2048:
            return {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_CAPTION_TOO_LONG"}
        rtmp = bool(getattr(o, "rtmp_stream", False))
        if getattr(o, "send_paid_messages_stars", None):
            return {"_": "rpc_error", "error_code": 400, "error_message": "STARS_INVALID"}

        old = groupcalls_mod.live_call_by_random(me["id"], o.random_id)
        if old is not None:                                   # retried request
            story = db.get_story(old["story_peer"], old["story_id"], include_deleted=True)
            if story is not None and not story["deleted"]:
                upd = [TL.from_dict({"_": "updateStoryID", "id": story["story_id"], "random_id": o.random_id}),
                       TL.from_dict({"_": "updateStory", "peer": story_peer_tl(key),
                                     "story": story_item_tl(story, for_owner=True, viewer_id=me["id"])})]
                return TL.from_dict(build_updates(upd, *story_owner_objs(key, me["id"]), story["date"]))
        if groupcalls_mod.live_call_of_peer(key) is not None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "GROUPCALL_ALREADY_STARTED"}

        ptype, ids = parse_story_privacy(o.privacy_rules, me)
        story = db.create_story(key, 0, caption, with_auto_mention_entities(caption, o.entities), ptype, ids,
                                bool(o.pinned), bool(o.noforwards), 86400)
        me_enabled = True if getattr(o, "messages_enabled", None) is None else bool(o.messages_enabled)
        call = groupcalls_mod.create_live_call(me["id"], key, story["story_id"], o.random_id, rtmp,
                                               messages_enabled=me_enabled)
        db.get_conn().execute("UPDATE stories SET live_call_id = ? WHERE peer_id = ? AND story_id = ?",
                              (call["id"], key, story["story_id"]))
        db.get_conn().commit()
        story = db.get_story(key, story["story_id"])

        update_list = [
            TL.from_dict({"_": "updateStoryID", "id": story["story_id"], "random_id": o.random_id}),
            TL.from_dict({"_": "updateStory", "peer": story_peer_tl(key),
                          "story": story_item_tl(story, for_owner=True, viewer_id=me["id"])}),
        ]
        envelope = TL.from_dict(build_updates(update_list, *story_owner_objs(key, me["id"]), story["date"]))
        await push_story_items(client, key, {**{uid: [story] for uid in story_audience(story)}, me["id"]: [story]})
        return envelope

    async def live_story_ended(call: dict) -> None:
        """The call of a live story is over: delete the story and tell everybody who could see it."""
        key, sid = call["story_peer"], call["story_id"]
        story = db.get_story(key, sid)
        if story is None:
            return
        audience_ids = story_audience(story) | {call["creator_id"]}
        db.delete_stories(key, [sid])
        for vid in audience_ids:
            try:
                await pilt.push_to_users({vid}, story_update_envelope(key, vid, [sid]))
            except Exception:
                logger.exception("live story end push failed for viewer {vid}", vid=vid)

    def live_story_can_view(key: int, sid: int, uid: int) -> bool:
        story = db.get_story(key, sid)
        return story is not None and db.can_view_story(story, uid)

    def live_story_audience(key: int, sid: int) -> set[int]:
        story = db.get_story(key, sid)
        return set(story_audience(story)) if story is not None else set()

    def live_story_target(me: dict, peer):
        tgt, terr = story_target(me, peer, manage=True)
        return (None, terr) if terr is not None else (tgt[0], None)

    groupcalls_mod.set_story_hooks(audience=live_story_audience, can_view=live_story_can_view,
                                   ended=live_story_ended, target=live_story_target)

    @pilt.on_message("help.getNearestDc")
    async def get_nearest_dc(client: Client, request: CoreMessage, session_id: int):
        """Country of the caller and the DC closest to it. This server is a single DC, so the DC is
        always this one; the country comes from the caller's address matched against
        VELKRYN_GEO_NETS ("203.0.113.0/24=DE,10.0.0.0/8=RU"), else VELKRYN_COUNTRY (default "US")."""
        country = getenv("VELKRYN_COUNTRY", "US").upper()
        try:
            addr = ipaddress.ip_address((getattr(client, "peerinfo", None) or ("",))[0])
            for item in filter(None, (x.strip() for x in getenv("VELKRYN_GEO_NETS", "").split(","))):
                net, _, cc = item.partition("=")
                if cc and addr in ipaddress.ip_network(net.strip(), strict=False):
                    country = cc.strip().upper()
                    break
        except ValueError:
            pass
        return {
            "_": "nearestDc",
            "country": country,
            "this_dc": 2,
            "nearest_dc": 2,
        }

    @pilt.on_message("help.getAppConfig")
    async def get_app_config(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        vals = premium_mod.app_config_values(me["id"] if me else None)
        vals["premium"] = bool(me and premium_mod.is_premium(me["id"]))

        def jv(v):
            if isinstance(v, bool):
                return TL.from_dict({"_": "jsonBool", "value": v})
            if isinstance(v, (int, float)):
                return TL.from_dict({"_": "jsonNumber", "value": float(v)})
            if isinstance(v, (list, tuple)):
                return TL.from_dict({"_": "jsonArray", "value": [jv(x) for x in v]})
            if isinstance(v, dict):
                return TL.from_dict({"_": "jsonObject", "value": [
                    TL.from_dict({"_": "jsonObjectValue", "key": str(k), "value": jv(x)}) for k, x in v.items()]})
            return TL.from_dict({"_": "jsonString", "value": str(v)})

        # help.getAppConfig returns help.AppConfig (help.appConfig#dd18782e hash+config, or
        # help.appConfigNotModified), NOT a bare jsonObject.  A bare jsonObject can't be parsed by
        # current clients, so they silently drop the whole config - that is what hid the gift shop
        # (stars_gifts_enabled / stargifts_blocked / ... never reached the app).
        import zlib
        cfg_hash = zlib.crc32(
            json.dumps(sorted((k, repr(v)) for k, v in vals.items())).encode("utf-8")
        ) & 0x7FFFFFFF
        logger.info("app_config: user={u} client_layer={l} hash_in={hi} hash={h} stars_gifts_enabled={e} stargifts_blocked={b}",
                    u=me["id"] if me else None, l=getattr(client, "layer", None), hi=getattr(request.obj, "hash", 0),
                    h=cfg_hash, e=vals.get("stars_gifts_enabled"), b=vals.get("stargifts_blocked"))
        if getattr(request.obj, "hash", 0) == cfg_hash:
            return {"_": "help.appConfigNotModified"}
        return {
            "_": "help.appConfig",
            "hash": cfg_hash,
            "config": TL.from_dict({
                "_": "jsonObject",
                "value": [TL.from_dict({"_": "jsonObjectValue", "key": k, "value": jv(v)}) for k, v in vals.items()],
            }),
        }

    @pilt.on_message("langpack.getLanguages_72")
    async def get_languages_72(client: Client, request: CoreMessage, session_id: int):
        langs = profile_mod.pdb.list_languages(getattr(request.obj, "lang_pack", "") or "")
        return {"_": "vector", "data": [
            TL.from_dict({"_": "langPackLanguage_72", "name": l["name"], "native_name": l["native_name"],
                          "lang_code": l["lang_code"]}) for l in langs]}

    @pilt.on_message("langpack.getLanguages")
    async def get_languages(client: Client, request: CoreMessage, session_id: int):
        langs = profile_mod.pdb.list_languages(getattr(request.obj, "lang_pack", "") or "")
        return {"_": "vector", "data": [profile_mod.lang_pack_language_tl(l) for l in langs]}

    @pilt.on_message("help.getCountriesList")
    async def get_countries_list(client: Client, request: CoreMessage, session_id: int):
        from velkryn.methods.payments import countries as countries_mod
        if request.obj.hash and request.obj.hash == countries_mod.HASH:
            return {"_": "help.countriesListNotModified"}
        return {"_": "help.countriesList", "countries": countries_mod.countries_tl(TL), "hash": countries_mod.HASH}

    @pilt.on_message("messages.setTyping")
    async def set_typing(client: Client, request: CoreMessage, session_id: int):
        """Relay a "typing / recording / uploading..." action to the other side
        of the conversation (DM partner, or the other members of a group /
        supergroup). Nothing is stored: like on Telegram it is a short-lived
        `updateShort` that the client shows for a few seconds."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        def _e(code, msg):
            return {"_": "rpc_error", "error_code": code, "error_message": msg}

        o = request.obj
        resolved = resolve_input_peer(o.peer, me)
        if resolved is None:
            return _e(400, "PEER_ID_INVALID")
        kind, target = resolved
        action = o.action
        if action is None:
            return _e(400, "ACTION_INVALID")
        now = int(time.time())
        top_msg_id = getattr(o, "top_msg_id", None) or None
        me_peer = TL.from_dict({"_": "peerUser", "user_id": me["id"]})
        if kind == "user":
            if target["id"] == me["id"] or target.get("deleted"):
                return {"_": "boolTrue"}
            if db.is_blocked(target["id"], me["id"]):
                return _e(403, "USER_IS_BLOCKED")
            upd = {"_": "updateUserTyping", "flags": 0, "user_id": me["id"], "action": action}
            if top_msg_id:
                upd.update(flags=1, top_msg_id=top_msg_id)
            recipients = {target["id"]}
        else:
            if target.get("migrated_to_id") or not db.is_chat_member(target["id"], me["id"]):
                return _e(400, "PEER_ID_INVALID")
            if not mx._is_admin(target, me["id"]):
                if target["kind"] == "broadcast" or (target.get("default_banned_rights") or {}).get("send_messages"):
                    return _e(403, "CHAT_WRITE_FORBIDDEN")
                ban = db.get_chat_ban(target["id"], me["id"])
                if ban is not None and ban["rights"].get("send_messages"):
                    return _e(403, "CHAT_WRITE_FORBIDDEN")
            if target["kind"] == "broadcast":
                return {"_": "boolTrue"}      # nobody sees typing in a broadcast channel
            if target["kind"] == "megagroup":
                upd = {"_": "updateChannelUserTyping", "flags": 0, "channel_id": target["id"],
                       "from_id": me_peer, "action": action}
                if top_msg_id:
                    upd.update(flags=1, top_msg_id=top_msg_id)
            else:
                upd = {"_": "updateChatUserTyping", "chat_id": target["id"], "from_id": me_peer, "action": action}
            recipients = {p["user_id"] for p in db.get_chat_participants(target["id"])}
            recipients.discard(me["id"])
            # Telegram stops relaying typing in huge groups; do the same instead of fanning out to thousands.
            if len(recipients) > 200:
                return {"_": "boolTrue"}
        try:
            await client.server.push_to_users(
                recipients, TL.from_dict({"_": "updateShort", "update": TL.from_dict(upd), "date": now}),
                exclude_client=client,
            )
        except Exception:
            logger.exception("setTyping push failed")
        return {"_": "boolTrue"}

    @pilt.on_message("messages.getPeerSettings")
    async def get_peer_settings(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        kind, target = resolved
        settings = contacts_mod.peer_settings_dict(me, target) if kind == "user" else {"_": "peerSettings"}
        return {
            "_": "messages.peerSettings",
            "settings": TL.from_dict(settings),
            "chats": [],
            "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))]
            if kind == "user" else [],
        }

    @pilt.on_message("messages.getScheduledHistory")
    async def get_scheduled_history(
        client: Client, request: CoreMessage, session_id: int
    ):
        return {
            "_": "messages.messages",
            "topics": [],
            "messages": [],
            "chats": [],
            "users": [],
        }

    @pilt.on_message("messages.getPeerDialogs")
    async def get_peer_dialogs(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        dialogs = []
        messages = []
        users = []
        chats = []
        seen_user_ids = set()
        seen_chat_ids = set()

        for input_dialog_peer in request.obj.peers:
            peer = getattr(input_dialog_peer, "peer", input_dialog_peer)
            resolved = resolve_input_peer(peer, me)
            if resolved is None:
                continue
            kind, target = resolved

            if kind == "chat" and not db.is_chat_member(target["id"], me["id"]):
                continue

            if kind == "chat":
                history = db.get_chat_history(target["id"], limit=1)
                peer_tl = peer_dict_for_chat(target)
            else:
                history = db.get_history(me["id"], target["id"], limit=1)
                peer_tl = {"_": "peerUser", "user_id": target["id"]}
            top_message_id = history[0]["id"] if history else 0
            read_kind = "chat" if kind == "chat" else "user"
            read_max_id = db.get_effective_read_max_id(me["id"], read_kind, target["id"])
            unread_count = db.get_unread_count(me["id"], read_kind, target["id"])

            dialogs.append(
                TL.from_dict(
                    {
                        "_": "dialog",
                        "peer": TL.from_dict(peer_tl),
                        "top_message": top_message_id,
                        "read_inbox_max_id": read_max_id,
                        "read_outbox_max_id": top_message_id,
                        "unread_count": unread_count,
                        "unread_mentions_count": 0,
                        "unread_reactions_count": reactions_mod.unread_count(me["id"], read_kind, target["id"]),
                        "unread_poll_votes_count": polls_mod.unread_count(me["id"], read_kind, target["id"]),
                        **mx.dialog_extras(me["id"], read_kind, target["id"]),
                        "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", read_kind, target["id"]),
                    }
                )
            )
            for row in history:
                messages.append(row_to_tl_message(row, me["id"]))

            if kind == "chat":
                if target["id"] not in seen_chat_ids:
                    seen_chat_ids.add(target["id"])
                    chats.append(TL.from_dict(chat_or_channel_tl(target, me["id"])))
                    member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
                    new_member_ids = [uid for uid in member_ids if uid not in seen_user_ids]
                    seen_user_ids.update(new_member_ids)
                    users.extend(users_tl_for_ids(new_member_ids, me))
            elif target["id"] not in seen_user_ids:
                seen_user_ids.add(target["id"])
                users.append(TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"])))

        return {
            "_": "messages.peerDialogs",
            "dialogs": dialogs,
            "messages": messages,
            "chats": chats,
            "users": users,
            "state": await get_state(client, request, session_id),
        }

    @pilt.on_message("messages.getHistory")
    async def get_history(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {
                "_": "messages.messages",
                "topics": [],
                "messages": [],
                "chats": [],
                "users": [],
            }
        kind, target = resolved

        limit = request.obj.limit or 100
        offset_id = request.obj.offset_id or 0
        add_offset = request.obj.add_offset or 0
        min_id = request.obj.min_id or 0
        max_id = request.obj.max_id or 0

        if kind == "chat" and monoforum_mod.is_monoforum(target):
            # channel direct messages: a subscriber sees only their own thread
            if not monoforum_mod.can_see(target, me["id"]):
                return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_PRIVATE"}
            if monoforum_mod.is_admin(target, me["id"]):
                rows = db.get_chat_history(
                    target["id"], limit=limit, offset_id=offset_id,
                    add_offset=add_offset, min_id=min_id, max_id=max_id,
                )
            else:
                rows = monoforum_mod.thread_rows(
                    target, me["id"], limit=limit, offset_id=offset_id,
                    add_offset=add_offset, min_id=min_id, max_id=max_id,
                )
            chats = [TL.from_dict(chat_or_channel_tl(target, me["id"]))]
            _mono_channel = monoforum_mod.channel_of(target)
            if _mono_channel is not None:
                chats.append(TL.from_dict(to_tl_channel(_mono_channel, me["id"])))
            users = users_tl_for_ids({me["id"], *(r["from_user_id"] for r in rows)}, me)
        elif kind == "chat":
            rows = db.get_chat_history(
                target["id"], limit=limit, offset_id=offset_id,
                add_offset=add_offset, min_id=min_id, max_id=max_id,
            )
            chats = [TL.from_dict(chat_or_channel_tl(target, me["id"]))]
            users = users_tl_for_ids(
                (p["user_id"] for p in db.get_chat_participants(target["id"])), me
            )
        else:
            rows = db.get_history(
                me["id"], target["id"], limit=limit, offset_id=offset_id,
                add_offset=add_offset, min_id=min_id, max_id=max_id,
            )
            chats = []
            users = [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))]

        messages = [row_to_tl_message(row, me["id"]) for row in rows]
        chats = discussion_mod.with_referenced_channels(chats, messages, me["id"])

        return {
            "_": "messages.messages",
            "topics": [],
            "messages": messages,
            "chats": chats,
            "users": users,
        }

    @pilt.on_message("account.updateStatus")
    async def update_status(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        flag = request.obj.offline
        offline = flag is True or getattr(flag, "_", None) == "boolTrue"
        await contacts_mod.set_presence(client, me, offline)
        return {"_": "boolTrue"}

    @pilt.on_message("messages.sendMessage")
    async def send_message(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        kind, target = resolved
        if kind == "user" and target["id"] != me["id"] and db.is_blocked(target["id"], me["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "USER_IS_BLOCKED"}
        contacts_mod.bump_for_message(
            me["id"], kind, target["id"], target.get("kind") if kind == "chat" else None
        )

        reply_id, reply_top, reply_error = discussion_mod.resolve_reply(
            request.obj.reply_to, kind, target, me["id"]
        )
        if reply_error is not None:
            return reply_error

        if kind == "chat" and target.get("monoforum_of"):
            # channel direct messages ("Директ"), see velkryn/methods/messages/monoforum.py
            return await monoforum_mod.send(
                client, target, request.obj.message,
                with_auto_mention_entities(request.obj.message, request.obj.entities),
                None, None, request.obj.reply_to, request.obj.random_id,
            )

        # A retried sendMessage (lost answer, reconnect mid-request) carries
        # the same random_id: acknowledge the original instead of posting
        # the text a second time.
        dup = db.find_message_by_random_id(me["id"], request.obj.random_id)
        if dup is not None and dup["id"] > 0:
            if kind == "chat" and dup.get("to_chat_id") == target["id"] and db.is_chat_member(target["id"], me["id"]):
                dup_updates = await sync_updates(
                    client,
                    [TL.from_dict({"_": "updateMessageID", "id": dup["id"], "random_id": request.obj.random_id})],
                    users_tl_for_ids([me["id"]], me),
                    [TL.from_dict(chat_or_channel_tl(target, me["id"]))],
                    dup["date"],
                )
                return TL.from_dict(dup_updates)
            if kind == "user" and dup.get("to_user_id") == target["id"] and not dup.get("to_chat_id"):
                return {
                    "_": "updateShortSentMessage",
                    "out": True,
                    "id": dup["id"],
                    "pts": db.get_user_pts(me["id"]),
                    "pts_count": 0,
                    "date": dup["date"],
                }

        if kind == "chat":
            if (
                not db.is_chat_member(target["id"], me["id"])
                and not discussion_mod.try_comment_join(target, me["id"])
            ) or target.get("migrated_to_id"):
                return {
                    "_": "rpc_error",
                    "error_code": 400,
                    "error_message": "PEER_ID_INVALID",
                }
            is_target_admin = target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])
            if target["kind"] == "broadcast" and not is_target_admin:
                return {
                    "_": "rpc_error",
                    "error_code": 403,
                    "error_message": "CHAT_WRITE_FORBIDDEN",
                }
            # Enforce "only admins can post" for a converted gigagroup (or
            # any chat/channel with send_messages restricted via
            # messages.editChatDefaultBannedRights) - admins bypass
            # default_banned_rights, same as real Telegram. Non-admins
            # also can't write if they're personally muted
            # (channels.editBanned's send_messages restriction).
            if not is_target_admin:
                default_banned = target.get("default_banned_rights") or {}
                if default_banned.get("send_messages"):
                    return {
                        "_": "rpc_error",
                        "error_code": 403,
                        "error_message": "CHAT_WRITE_FORBIDDEN",
                    }
                personal_ban = db.get_chat_ban(target["id"], me["id"])
                if personal_ban is not None and personal_ban["rights"].get("send_messages"):
                    return {
                        "_": "rpc_error",
                        "error_code": 403,
                        "error_message": "CHAT_WRITE_FORBIDDEN",
                    }

            saved = db.send_chat_message(
                me["id"], target["id"], request.obj.message,
                entities=with_auto_mention_entities(request.obj.message, request.obj.entities),
                random_id=request.obj.random_id,
            )
            discussion_mod.set_reply(saved["id"], reply_id, reply_top)

            if target["kind"] in ("megagroup", "broadcast"):
                # Channels/supergroups have their own pts space, separate
                # from the private-chat/basic-group one.
                pts = db.bump_chat_pts(target["id"])
                row = db.get_chat_history(target["id"], limit=1)[0]
                # `users` must include the sender (like every other channel
                # handler already does) - leaving it empty meant the client
                # had no User object to resolve from_id/out against, so the
                # message it had just sent rendered as if it came from some
                # other subscriber until the channel was reopened and the
                # user cache got repopulated some other way.
                member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
                updates = await sync_updates(client, 
                    [
                        TL.from_dict(
                            {
                                "_": "updateNewChannelMessage",
                                "message": row_to_tl_message(row, me["id"]),
                                "pts": pts,
                                "pts_count": 1,
                            }
                        ),
                    ],
                    users_tl_for_ids(member_ids, me),
                    [TL.from_dict(to_tl_channel(target, me["id"]))],
                    saved["date"],
                )
                updates["updates"].insert(
                    0,
                    TL.from_dict({"_": "updateMessageID", "id": saved["id"], "random_id": request.obj.random_id}),
                )
                if target["kind"] == "broadcast":
                    await discussion_mod.mirror_post(client, target, saved["id"])
                elif reply_id:
                    await discussion_mod.notify_comment(client, db.get_message(saved["id"]))
                return TL.from_dict(updates)

            # Basic (non-channel) group chat. updateShortSentMessage is only
            # valid for messages sent to a private peerUser - for a chat
            # peer the client expects a full Updates envelope containing an
            # updateNewMessage (with the chat + participants attached),
            # same shape as createChat/addChatUser/deleteChatUser already
            # return. Returning updateShortSentMessage here was the actual
            # cause of "can't send/do anything in the group": clients
            # reject or silently drop that constructor for a chat peer.
            row = db.get_chat_history(target["id"], limit=1)[0]
            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
            updates = await sync_updates(client, 
                [
                    TL.from_dict(
                        {
                            "_": "updateNewMessage",
                            "message": row_to_tl_message(row, me["id"]),
                            "pts": saved["id"],
                            "pts_count": 1,
                        }
                    ),
                ],
                users_tl_for_ids(member_ids, me),
                [TL.from_dict(to_tl_chat(target, me["id"]))],
                saved["date"],
            )
            updates["updates"].insert(
                0,
                TL.from_dict({"_": "updateMessageID", "id": saved["id"], "random_id": request.obj.random_id}),
            )
            return TL.from_dict(updates)
        else:
            plain_entities = with_auto_mention_entities(request.obj.message, request.obj.entities)
            saved = db.send_message(
                me["id"], target["id"], request.obj.message, entities=plain_entities,
                random_id=request.obj.random_id,
            )
            discussion_mod.set_reply(saved["id"], reply_id, reply_top)
            # updateShortSentMessage below is only ever delivered back to
            # the sender as this RPC's *result* - it was never pushed to
            # anyone, so the recipient (and the sender's other devices)
            # never found out a message had arrived except by manually
            # reopening the chat. A private message needs its own push
            # (an updateShortMessage to the recipient's other sessions,
            # since they have no `chats`/full `users` list to attach - and
            # an updateNewMessage-shaped envelope back to the sender's
            # *other* devices, which need the full message/out=true shape
            # updateShortMessage doesn't carry).
            message_tl_for = lambda viewer_id: row_to_tl_message(
                {
                    "id": saved["id"],
                    "from_user_id": me["id"],
                    "to_user_id": target["id"],
                    "text": request.obj.message,
                    "action_type": None,
                    "action_data": None,
                    "entities": json.dumps(plain_entities) if plain_entities else None,
                    "reply_to_msg_id": reply_id,
                    "reply_to_top_id": reply_top,
                    "date": saved["date"],
                },
                viewer_id,
            )
            # Every user has their own pts counter (db.get_user_pts): one
            # event for the sender, one for the recipient.
            sender_pts = db.alloc_user_pts(me["id"], 1, message_id=saved["id"])
            logger.info(
                "sendMessage: saved id={id} sender_pts={pts} from={f} to={t} max_id_in_db={m} db={p}",
                id=saved["id"], pts=sender_pts, f=me["id"], t=target["id"],
                m=db.get_max_message_id(), p=db.DB_PATH,
            )

            if target["id"] != me["id"]:
                recipient_pts = db.alloc_user_pts(target["id"], 1, message_id=saved["id"])
                # A full `updates` envelope with both users attached instead
                # of updateShortMessage: the short form can only be applied
                # if the recipient's client already knows the sender - for
                # an account that has never seen this user (the usual case
                # for a fresh second account) the client discards it and
                # asks getDifference instead.
                recipient_update = TL.from_dict(
                    build_updates(
                        [
                            TL.from_dict(
                                {
                                    "_": "updateNewMessage",
                                    "message": message_tl_for(target["id"]),
                                    "pts": recipient_pts,
                                    "pts_count": 1,
                                }
                            ),
                        ],
                        users_tl_for_ids([me["id"], target["id"]], target),
                        [],
                        saved["date"],
                    )
                )
                await client.server.push_to_users({target["id"]}, recipient_update, exclude_client=client)

            # The sender's other devices need out=True and the full
            # message shape.
            sender_update = TL.from_dict(
                build_updates(
                    [
                        TL.from_dict(
                            {
                                "_": "updateNewMessage",
                                "message": message_tl_for(me["id"]),
                                "pts": sender_pts,
                                "pts_count": 1,
                            }
                        ),
                    ],
                    users_tl_for_ids([me["id"], target["id"]], me),
                    [],
                    saved["date"],
                )
            )
            await client.server.push_to_users({me["id"]}, sender_update, exclude_client=client)

        return {
            "_": "updateShortSentMessage",
            "out": True,
            "id": saved["id"],
            "pts": sender_pts,
            "pts_count": 1,
            "date": saved["date"],
        }

    @pilt.on_message("messages.sendMedia")
    async def send_media(client: Client, request: CoreMessage, session_id: int):
        """Photo/document/geo/venue/contact/dice attachments - the
        counterpart of messages.sendMessage above, which only ever sends
        plain text. Mirrors that handler's peer resolution, permission
        checks, and per-peer-kind Updates shape line for line (channel /
        basic group / private all need the exact same three shapes a text
        message does - see the comments on each branch above), the only
        difference being the extra InputMedia resolution step and that the
        stored row carries `media`/`media_kind` so row_to_tl_message can
        rebuild the real MessageMedia instead of leaving it empty.
        """
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        kind, target = resolved
        if kind == "user" and target["id"] != me["id"] and db.is_blocked(target["id"], me["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "USER_IS_BLOCKED"}
        contacts_mod.bump_for_message(
            me["id"], kind, target["id"], target.get("kind") if kind == "chat" else None
        )

        reply_id, reply_top, reply_error = discussion_mod.resolve_reply(
            request.obj.reply_to, kind, target, me["id"]
        )
        if reply_error is not None:
            return reply_error

        # Dedup FIRST, before resolving the media: a retried sendMedia
        # (lost response, client reconnects and resends the identical
        # request) must short-circuit before ever touching the uploaded
        # file parts, since resolve_input_media consumes them destructively
        # (db.assemble_file deletes them once assembled). Resolving the
        # media again on a retry would fail with PHOTO_INVALID_DIMENSIONS /
        # FILE_PARTS_INVALID for a request that, from the client's point of
        # view, already succeeded once.
        existing = db.find_message_by_random_id(me["id"], request.obj.random_id)
        if existing is not None:
            media_dict, media_kind = None, None
        else:
            media_dict, media_kind, media_error = resolve_input_media(request.obj.media, me)
            if media_error is not None:
                return media_error

        # Which banned right this attachment falls under: a sticker needs
        # send_stickers, a GIF send_gifs, anything else send_media.
        media_right = {"sticker": "send_stickers", "gif": "send_gifs", "poll": "send_polls"}.get(media_kind or "", "send_media")
        if media_kind == "poll" and existing is None and kind == "chat" and target["kind"] == "broadcast":
            polls_mod.make_anonymous(media_dict["poll_id"])  # channel polls are always anonymous
        if media_kind == "sticker" and existing is None:
            try:
                _dbg = build_message_media_tl({"media": json.dumps(media_dict), "media_kind": media_kind}, me["id"])
                logger.info(f"STICKER-SEND document: {_dbg.document!r}")
            except Exception:
                logger.exception("STICKER-SEND debug failed")
            # update_stickersets_order: move the used set to the top of the
            # sender's list (and tell their other sessions).
            await stickers_mod.on_sticker_sent(
                client, me, media_dict, bool(getattr(request.obj, "update_stickersets_order", False))
            )

        caption = request.obj.message or ""
        plain_entities = with_auto_mention_entities(caption, request.obj.entities)

        if kind == "chat" and target.get("monoforum_of"):
            return await monoforum_mod.send(
                client, target, caption, plain_entities, media_dict, media_kind,
                request.obj.reply_to, request.obj.random_id,
            )

        if kind == "chat":
            if (
                not db.is_chat_member(target["id"], me["id"])
                and not discussion_mod.try_comment_join(target, me["id"])
            ) or target.get("migrated_to_id"):
                return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
            is_target_admin = target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])
            if target["kind"] == "broadcast" and not is_target_admin:
                return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}
            if not is_target_admin:
                default_banned = target.get("default_banned_rights") or {}
                if default_banned.get("send_messages") or default_banned.get(media_right):
                    return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_SEND_STICKERS_FORBIDDEN" if media_right == "send_stickers" else "CHAT_WRITE_FORBIDDEN"}
                personal_ban = db.get_chat_ban(target["id"], me["id"])
                if personal_ban is not None and (
                    personal_ban["rights"].get("send_messages") or personal_ban["rights"].get(media_right)
                ):
                    return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}

            saved = existing or db.send_chat_message(
                me["id"], target["id"], caption, entities=plain_entities,
                media=media_dict, media_kind=media_kind, random_id=request.obj.random_id,
            )
            if existing is None:
                discussion_mod.set_reply(saved["id"], reply_id, reply_top)

            if target["kind"] in ("megagroup", "broadcast"):
                pts = db.bump_chat_pts(target["id"]) if existing is None else db.get_chat(target["id"])["pts"]
                row = db.get_message(saved["id"])
                member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
                updates = await sync_updates(
                    client,
                    [
                        TL.from_dict(
                            {
                                "_": "updateNewChannelMessage",
                                "message": row_to_tl_message(row, me["id"]),
                                "pts": pts,
                                "pts_count": 1 if existing is None else 0,
                            }
                        ),
                    ],
                    users_tl_for_ids(member_ids, me),
                    [TL.from_dict(to_tl_channel(target, me["id"]))],
                    saved["date"],
                )
                updates["updates"].insert(
                    0,
                    TL.from_dict({"_": "updateMessageID", "id": saved["id"], "random_id": request.obj.random_id}),
                )
                if existing is None:
                    if target["kind"] == "broadcast":
                        await discussion_mod.mirror_post(client, target, saved["id"])
                    elif reply_id:
                        await discussion_mod.notify_comment(client, db.get_message(saved["id"]))
                return TL.from_dict(updates)

            row = db.get_message(saved["id"])
            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
            updates = await sync_updates(
                client,
                [
                    TL.from_dict(
                        {
                            "_": "updateNewMessage",
                            "message": row_to_tl_message(row, me["id"]),
                            "pts": saved["id"],
                            "pts_count": 1 if existing is None else 0,
                        }
                    ),
                ],
                users_tl_for_ids(member_ids, me),
                [TL.from_dict(to_tl_chat(target, me["id"]))],
                saved["date"],
            )
            updates["updates"].insert(
                0,
                TL.from_dict({"_": "updateMessageID", "id": saved["id"], "random_id": request.obj.random_id}),
            )
            return TL.from_dict(updates)

        # Private message.
        saved = existing or db.send_message(
            me["id"], target["id"], caption, entities=plain_entities,
            media=media_dict, media_kind=media_kind, random_id=request.obj.random_id,
        )
        if existing is None:
            discussion_mod.set_reply(saved["id"], reply_id, reply_top)
        row_for_media = existing or {
            "media": json.dumps(media_dict) if media_dict else None,
            "media_kind": media_kind,
        }
        message_tl_for = lambda viewer_id: row_to_tl_message(
            {
                "id": saved["id"],
                "from_user_id": me["id"],
                "to_user_id": target["id"],
                "text": caption,
                "action_type": None,
                "action_data": None,
                "entities": json.dumps(plain_entities) if plain_entities else None,
                "media": row_for_media.get("media"),
                "media_kind": row_for_media.get("media_kind"),
                "reply_to_msg_id": reply_id,
                "reply_to_top_id": reply_top,
                "date": saved["date"],
            },
            viewer_id,
        )
        media_tl = build_message_media_tl(row_for_media)

        if existing is None:
            sender_pts = db.alloc_user_pts(me["id"], 1, message_id=saved["id"])
            if target["id"] != me["id"]:
                recipient_pts = db.alloc_user_pts(target["id"], 1, message_id=saved["id"])
                recipient_update = TL.from_dict(
                    build_updates(
                        [
                            TL.from_dict(
                                {
                                    "_": "updateNewMessage",
                                    "message": message_tl_for(target["id"]),
                                    "pts": recipient_pts,
                                    "pts_count": 1,
                                }
                            ),
                        ],
                        users_tl_for_ids([me["id"], target["id"]], target),
                        [],
                        saved["date"],
                    )
                )
                await client.server.push_to_users({target["id"]}, recipient_update, exclude_client=client)

            sender_update = TL.from_dict(
                build_updates(
                    [
                        TL.from_dict(
                            {
                                "_": "updateNewMessage",
                                "message": message_tl_for(me["id"]),
                                "pts": sender_pts,
                                "pts_count": 1,
                            }
                        ),
                    ],
                    users_tl_for_ids([me["id"], target["id"]], me),
                    [],
                    saved["date"],
                )
            )
            await client.server.push_to_users({me["id"]}, sender_update, exclude_client=client)
        else:
            sender_pts = db.get_user_pts(me["id"])

        return {
            "_": "updateShortSentMessage",
            "out": True,
            "id": saved["id"],
            "pts": sender_pts,
            "pts_count": 1,
            "date": saved["date"],
            "media": media_tl,
            "entities": entities_from_plain(plain_entities),
        }

    @pilt.on_message("messages.uploadMedia_legacy")
    @pilt.on_message("messages.uploadMedia")
    async def upload_media(client: Client, request: CoreMessage, session_id: int):
        """Resolve an InputMedia into a MessageMedia without posting a
        message - used by clients to pre-upload an attachment (e.g. while
        the caption is still being typed) before the actual sendMedia."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        media_dict, media_kind, media_error = resolve_input_media(request.obj.media, me)
        if media_error is not None:
            return media_error

        return build_message_media_tl({"media": json.dumps(media_dict), "media_kind": media_kind})

    @pilt.on_message("messages.sendMultiMedia")
    async def send_multi_media(client: Client, request: CoreMessage, session_id: int):
        """An album: several InputSingleMedia items posted as one group
        (grouped_id), each keeping its own caption/entities/random_id -
        same peer/permission rules as messages.sendMedia, applied once for
        the whole batch, then one message row per item."""
        import random as _random

        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        kind, target = resolved

        items = request.obj.multi_media or []
        if not items:
            return {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_EMPTY"}

        resolved_items = []
        for item in items:
            media_dict, media_kind, media_error = resolve_input_media(item.media, me)
            if media_error is not None:
                return media_error
            if media_kind in ("sticker", "poll", "todo", "game"):
                return {"_": "rpc_error", "error_code": 400, "error_message": "MEDIA_INVALID"}
            item_text = item.message or ""
            resolved_items.append(
                (media_dict, media_kind, item_text, with_auto_mention_entities(item_text, item.entities), item.random_id)
            )

        grouped_id = _random.randint(1, 2 ** 62)

        reply_id, reply_top, reply_error = discussion_mod.resolve_reply(
            request.obj.reply_to, kind, target, me["id"]
        )
        if reply_error is not None:
            return reply_error

        if kind == "chat":
            if (
                not db.is_chat_member(target["id"], me["id"])
                and not discussion_mod.try_comment_join(target, me["id"])
            ) or target.get("migrated_to_id"):
                return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
            is_target_admin = target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])
            if target["kind"] == "broadcast" and not is_target_admin:
                return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}
            if not is_target_admin:
                default_banned = target.get("default_banned_rights") or {}
                if default_banned.get("send_messages") or default_banned.get("send_media"):
                    return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}
                personal_ban = db.get_chat_ban(target["id"], me["id"])
                if personal_ban is not None and (
                    personal_ban["rights"].get("send_messages") or personal_ban["rights"].get("send_media")
                ):
                    return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}

            saved_rows = []
            for media_dict, media_kind, text, entities, random_id in resolved_items:
                saved = db.send_chat_message(
                    me["id"], target["id"], text, entities=entities,
                    media=media_dict, media_kind=media_kind,
                    grouped_id=grouped_id, random_id=random_id,
                )
                discussion_mod.set_reply(saved["id"], reply_id, reply_top)
                saved_rows.append(db.get_message(saved["id"]))

            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
            users = users_tl_for_ids(member_ids, me)
            is_channel = target["kind"] in ("megagroup", "broadcast")
            update_list = []
            for row in saved_rows:
                if is_channel:
                    pts = db.bump_chat_pts(target["id"])
                    update_list.append(
                        TL.from_dict(
                            {
                                "_": "updateNewChannelMessage",
                                "message": row_to_tl_message(row, me["id"]),
                                "pts": pts,
                                "pts_count": 1,
                            }
                        )
                    )
                else:
                    update_list.append(
                        TL.from_dict(
                            {
                                "_": "updateNewMessage",
                                "message": row_to_tl_message(row, me["id"]),
                                "pts": row["id"],
                                "pts_count": 1,
                            }
                        )
                    )
            chats = [
                TL.from_dict(
                    to_tl_channel(target, me["id"]) if is_channel else to_tl_chat(target, me["id"])
                )
            ]
            updates = await sync_updates(client, update_list, users, chats, saved_rows[-1]["date"])
            for idx, (_item, row) in enumerate(zip(resolved_items, saved_rows)):
                updates["updates"].insert(
                    idx,
                    TL.from_dict({"_": "updateMessageID", "id": row["id"], "random_id": _item[4]}),
                )
            if target["kind"] == "broadcast":
                for row in saved_rows:
                    await discussion_mod.mirror_post(client, target, row["id"])
            elif is_channel and reply_id:
                await discussion_mod.notify_comment(client, saved_rows[-1])
            return TL.from_dict(updates)

        # Private album.
        saved_rows = []
        for media_dict, media_kind, text, entities, random_id in resolved_items:
            saved = db.send_message(
                me["id"], target["id"], text, entities=entities,
                media=media_dict, media_kind=media_kind,
                grouped_id=grouped_id, random_id=random_id,
            )
            discussion_mod.set_reply(saved["id"], reply_id, reply_top)
            saved_rows.append(db.get_message(saved["id"]))

        sender_updates = []
        recipient_updates = []
        for row in saved_rows:
            sender_pts = db.alloc_user_pts(me["id"], 1, message_id=row["id"])
            sender_updates.append(
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(row, me["id"]),
                        "pts": sender_pts,
                        "pts_count": 1,
                    }
                )
            )
            if target["id"] != me["id"]:
                recipient_pts = db.alloc_user_pts(target["id"], 1, message_id=row["id"])
                recipient_updates.append(
                    TL.from_dict(
                        {
                            "_": "updateNewMessage",
                            "message": row_to_tl_message(row, me["id"]),
                            "pts": recipient_pts,
                            "pts_count": 1,
                        }
                    )
                )

        date = saved_rows[-1]["date"]
        if recipient_updates:
            recipient_envelope = TL.from_dict(
                build_updates(recipient_updates, users_tl_for_ids([me["id"], target["id"]], target), [], date)
            )
            _personalize_out_flags(recipient_envelope, target["id"])
            await client.server.push_to_users({target["id"]}, recipient_envelope, exclude_client=client)

        sender_envelope = TL.from_dict(
            build_updates(sender_updates, users_tl_for_ids([me["id"], target["id"]], me), [], date)
        )
        await client.server.push_to_users({me["id"]}, sender_envelope, exclude_client=client)

        return TL.from_dict(build_updates(sender_updates, users_tl_for_ids([me["id"], target["id"]], me), [], date))

    @pilt.on_message("messages.readHistory")
    async def read_history(client: Client, request: CoreMessage, session_id: int):
        # Persists a real per-user read watermark (db.read_state) and pushes updateReadHistoryInbox to this
        # account's other sessions, the same way sync_updates() pushes to other users for everything else.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {"_": "messages.affectedMessages", "pts": db.get_user_pts(me["id"]), "pts_count": 0}
        kind, target = resolved
        peer_kind = "chat" if kind == "chat" else "user"
        peer_key_id = target["id"]

        if kind == "chat":
            latest = db.get_chat_history(target["id"], limit=1)
        else:
            latest = db.get_history(me["id"], target["id"], limit=1)
        top_id = latest[0]["id"] if latest else 0
        effective_max = request.obj.max_id or top_id

        before = db.get_unread_count(me["id"], peer_kind, peer_key_id)
        db.mark_history_read(me["id"], peer_kind, peer_key_id, effective_max)
        after = db.get_unread_count(me["id"], peer_kind, peer_key_id)
        # One event in this user's own pts sequence if anything changed.
        pts_count = 1 if before > after else 0
        pts = db.alloc_user_pts(me["id"], 1) if pts_count else db.get_user_pts(me["id"])
        if pts_count:
            peer_dict = (
                peer_dict_for_chat(target) if kind == "chat"
                else {"_": "peerUser", "user_id": target["id"]}
            )
            update = TL.from_dict(
                {
                    "_": "updateReadHistoryInbox",
                    "peer": TL.from_dict(peer_dict),
                    "max_id": effective_max,
                    "still_unread_count": after,
                    "pts": pts,
                    "pts_count": pts_count,
                }
            )
            try:
                db.set_pts_event_payload(me["id"], pts, TL.encode(update))
            except Exception:
                pass
            envelope = TL.from_dict(build_updates([update], [], [], int(time.time())))
            await client.server.push_to_users({me["id"]}, envelope, exclude_client=client)
            # Tell the other side of a private chat their messages were read
            # (journaled, so a client that missed the push gets it from
            # updates.getDifference).
            if kind != "chat" and target["id"] != me["id"]:
                out_pts = db.alloc_user_pts(target["id"], 1)
                out_update = TL.from_dict(
                    {
                        "_": "updateReadHistoryOutbox",
                        "peer": TL.from_dict({"_": "peerUser", "user_id": me["id"]}),
                        "max_id": effective_max,
                        "pts": out_pts,
                        "pts_count": 1,
                    }
                )
                try:
                    db.set_pts_event_payload(target["id"], out_pts, TL.encode(out_update))
                except Exception:
                    pass
                out_env = TL.from_dict(
                    build_updates([out_update], users_tl_for_ids([me["id"]], target), [], int(time.time()))
                )
                await client.server.push_to_users({target["id"]}, out_env, exclude_client=client)

        return {
            "_": "messages.affectedMessages",
            "pts": pts,
            "pts_count": pts_count,
        }

    @pilt.on_message("messages.getWebPage")
    async def get_web_page(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        page = await link_preview.get_preview(request.obj.url)
        if page is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "WEBPAGE_NOT_FOUND"}
        if request.obj.hash and request.obj.hash == page["hash"]:
            return {"_": "messages.webPage", "webpage": TL.from_dict({"_": "webPageNotModified"}), "chats": [], "users": []}
        return {"_": "messages.webPage", "webpage": TL.from_dict(page), "chats": [], "users": []}

    @pilt.on_message("photos.getUserPhotos")
    async def get_user_photos(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        target = resolve_input_user(request.obj.user_id, me)
        if target is None:
            return {
                "_": "photos.photos",
                "photos": [],
                "users": [TL.from_dict(to_tl_user(me, self_flag=True))],
            }

        rows = db.get_user_photos(
            target["id"],
            offset=request.obj.offset or 0,
            max_id=request.obj.max_id or 0,
            limit=request.obj.limit or 20,
        )
        photos = [
            TL.from_dict(photo_tl_dict(row["id"], len(row["data"] or b""))) for row in rows
        ]
        return {
            "_": "photos.photos",
            "photos": photos,
            "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))],
        }

    async def _first_video_frame(video: bytes) -> bytes | None:
        """JPEG of the first frame of an mp4 through ffmpeg (None when ffmpeg is missing or fails)."""
        import shutil, tempfile
        if shutil.which("ffmpeg") is None:
            return None
        if len(video) > 32 * 1024 * 1024:
            return None
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d) / "in.mp4", Path(d) / "out.jpg"
            src.write_bytes(video)
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-protocol_whitelist", "file", "-f", "mp4", "-i", str(src),
                "-frames:v", "1", "-vf", "scale=512:512:force_original_aspect_ratio=increase,crop=512:512",
                str(dst), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.wait(), 20)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
                return None
            return dst.read_bytes() if dst.exists() else None

    @pilt.on_message("photos.uploadProfilePhoto")
    async def upload_profile_photo(client: Client, request: CoreMessage, session_id: int):
        import random

        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        video = None
        vin = getattr(request.obj, "video", None)
        if vin is not None:
            # animated avatar: an mp4 (<= 10 MB) next to the still frame in `file`; without a frame one is cut with ffmpeg
            video = db.assemble_file(vin.id)
            if not video or len(video) > 10 * 1024 * 1024 or video[4:8] != b"ftyp":
                return {"_": "rpc_error", "error_code": 400, "error_message": "VIDEO_FILE_INVALID"}

        data = None
        if request.obj.file is not None:
            data = db.assemble_file(request.obj.file.id)
        elif video is not None:
            data = await _first_video_frame(video)
        if not data:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_FILE_MISSING",
            }
        if not looks_like_image(data):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_INVALID_DIMENSIONS",
            }
        photo_id = 10 ** 9 + _randbelow(10 ** 9 + 1)
        me = db.add_user_photo(me["id"], photo_id, data)
        if video is not None:
            db.set_photo_video(photo_id, video)

        photo = TL.from_dict(photo_tl_dict(photo_id, len(data)))
        await notify_profile_changed(client, me)
        return {
            "_": "photos.photo",
            "photo": photo,
            "users": [TL.from_dict(to_tl_user(me, self_flag=True))],
        }

    @pilt.on_message("photos.updateProfilePhoto")
    async def update_profile_photo(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        inp = request.obj.id
        if inp is None or inp._ != "inputPhoto":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_ID_INVALID",
            }

        if not ah_mod.check(ah_mod.PHOTO, inp.id, getattr(inp, "access_hash", 0), me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "PHOTO_ID_INVALID"}
        updated = db.set_current_user_photo(me["id"], inp.id)
        if updated is None:
            # a photo someone suggested to me (messageActionSuggestProfilePhoto)
            updated = profile_mod.claim_suggested_photo(me["id"], inp.id)
        if updated is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_ID_INVALID",
            }
        me = updated
        await notify_profile_changed(client, me)

        return {
            "_": "photos.photo",
            "photo": TL.from_dict(photo_tl_dict(me["photo_id"], len(me["photo"] or b""))),
            "users": [TL.from_dict(to_tl_user(me, self_flag=True))],
        }

    @pilt.on_message("photos.deletePhotos")
    async def delete_photos(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        deleted_ids = []
        for inp in request.obj.id or []:
            if inp is None or inp._ != "inputPhoto":
                continue
            if db.delete_user_photo(me["id"], inp.id):
                deleted_ids.append(inp.id)

        if deleted_ids:
            me = db.get_user(me["id"])
            await notify_profile_changed(client, me)

        return {"_": "vector", "data": deleted_ids}

    def resolve_avatar_bytes(loc: TL, me: dict) -> bytes | None:
        """Find the raw bytes for a photo/avatar download, understanding
        both ways a real client asks for one:

          - inputPhotoFileLocation: used when a client already has a full
            `Photo` object in hand (e.g. from photos.getUserPhotos or the
            photos.photo returned right after uploading) and references it
            directly by photo id.
          - inputPeerPhotoFileLocation: used for the *compact* avatar
            reference embedded in every User/Chat/Channel object
            (`user.photo` -> userProfilePhoto, `chat.photo` -> chatPhoto)
            - which is how avatars are actually fetched almost everywhere
            in the app: dialog list, chat header, member lists, contacts,
            message sender avatars. This was never handled at all before -
            every one of those places would get LOCATION_INVALID and simply
            fail to show anything, while the one path that happened to use
            inputPhotoFileLocation (the full-screen profile-photo viewer)
            worked - hence avatars appearing to work "sometimes" depending
            on which UI element asked for them.

        Either way we only keep a single current photo per chat/channel
        (and a full history per user via user_photos), so the `big` flag
        on inputPeerPhotoFileLocation doesn't select a different asset the
        way it would against a real two-size avatar - the same bytes are
        served for both the small and the big request.
        """
        if loc._ == "inputPhotoFileLocation":
            photo_row = db.get_user_photo_by_id(loc.id)
            if photo_row is not None:
                return photo_row["data"]
            chat_owner = db.get_chat_by_photo_id(loc.id)
            if chat_owner is not None:
                return chat_owner["photo"]
            # a contact photo this viewer set / sent / was sent
            contact_bytes = profile_mod.contact_photo_bytes(loc.id, me["id"])
            if contact_bytes is not None:
                return contact_bytes
            # Story photos live in their own table (story_media) - a
            # storyItem's `media` references one of these ids the same
            # way a message photo would (see story_media_tl above).
            story_media = db.get_story_media(loc.id)
            return story_media["data"] if story_media is not None else None

        if loc._ == "inputPeerPhotoFileLocation":
            resolved = resolve_input_peer(loc.peer, me)
            if resolved is None:
                return None
            kind, target = resolved
            if kind == "user":
                photo_row = db.get_user_photo_by_id(loc.photo_id)
                if photo_row is None or photo_row["user_id"] != target["id"]:
                    # not one of the user's own avatars: maybe the personal
                    # photo `me` set for them
                    return profile_mod.contact_photo_bytes(loc.photo_id, me["id"])
                return photo_row["data"]
            else:
                if target["photo_id"] != loc.photo_id:
                    # We only ever keep the *current* chat/channel photo's
                    # bytes around (no history table for those, unlike
                    # users) - an id for a since-replaced photo can't be
                    # served anymore.
                    return None
                return target["photo"]

        return None

    def resolve_message_file_bytes(loc: TL, me: dict) -> tuple[bytes | None, str | None]:
        """Bytes + mime_type for a photo/document attached to a *message*
        (messages.sendMedia/sendMultiMedia), as opposed to an avatar/chat-
        photo/story handled by resolve_avatar_bytes above - these live in
        db.media_files, a separate table, since unlike avatars/story media
        a document has no fixed "owner" row to attach a single current
        photo/data BLOB to. Returns (None, None) if not found.

        `inputDocumentFileLocation.thumb_size` (non-empty when a client
        wants the small preview instead of the full file, e.g. showing a
        video's thumbnail before the video itself is downloaded) is
        honoured by serving the stored thumbnail blob instead - same
        "single stored size, thumb_size is otherwise ignored" trade-off
        resolve_avatar_bytes already documents for avatars.
        """
        def _hash_ok(info) -> bool:
            import hmac as _hmac
            kind = ah_mod.PHOTO if loc._ == "inputPhotoFileLocation" else ah_mod.DOCUMENT
            return ah_mod.check(kind, info["id"], getattr(loc, "access_hash", 0), me["id"])

        if loc._ == "inputPhotoFileLocation":
            info = db.get_media_file(loc.id)
            if info is None or info["kind"] != "photo" or not _hash_ok(info):
                return None, None
            return db.get_media_data(loc.id), info["mime_type"]

        if loc._ == "inputDocumentFileLocation":
            info = db.get_media_file(loc.id)
            if info is None or info["kind"] != "document" or not _hash_ok(info):
                return None, None
            thumb_size = getattr(loc, "thumb_size", "") or ""
            if thumb_size:
                data = db.get_media_data(loc.id, thumb=True)
                if data:
                    return data, "image/jpeg"
                if (info["mime_type"] or "").startswith("image/") or info["mime_type"] in (
                        "application/x-tgwallpattern", "application/x-tgsticker"):
                    # Static stickers / wallpapers carry no separate preview: the file itself serves as its
                    # own thumbnail (answering "not found" left chat-theme wallpapers loading forever).
                    return db.get_media_data(loc.id), info["mime_type"]
                return None, None
            return db.get_media_data(loc.id), info["mime_type"]

        if loc._ == "inputStickerSetThumb":
            # Icon of a sticker set (stickerSet.thumbs / thumb_version):
            # its explicit thumbnail document, else the first sticker.
            row = stickers_mod.resolve_set(loc.stickerset)
            if row is None or row.get("virtual"):
                return None, None
            doc_id = sticker_db.thumb_document_id_for(row)
            info = db.get_media_file(doc_id) if doc_id else None
            if info is None:
                return None, None
            return db.get_media_data(doc_id), info["mime_type"]

        return None, None

    def storage_file_type_tl(mime_type: str | None) -> TL:
        """The storage.FileType upload.getFile must report alongside a
        chunk's bytes, derived from the stored mime_type. Clients use this
        (not the file extension) to decide how to decode/preview what they
        just downloaded - reporting storage.fileJpeg for e.g. an MP4 (the
        previous blanket default, back from when only JPEG avatars existed)
        made every non-photo attachment fail to open correctly."""
        mapping = {
            "image/jpeg": "storage.fileJpeg",
            "image/jpg": "storage.fileJpeg",
            "image/png": "storage.filePng",
            "image/gif": "storage.fileGif",
            "image/webp": "storage.fileWebp",
            "application/pdf": "storage.filePdf",
            "audio/mpeg": "storage.fileMp3",
            "audio/mp3": "storage.fileMp3",
            "video/quicktime": "storage.fileMov",
            "video/mp4": "storage.fileMp4",
            # stickers: animated (gzip'd Lottie) and video stickers
            "application/x-tgsticker": "storage.fileUnknown",
            "video/webm": "storage.fileUnknown",
        }
        return TL.from_dict({"_": mapping.get(mime_type or "", "storage.fileJpeg")})

    def locate_file(loc: TL, me: dict) -> tuple[bytes | None, str | None]:
        """Bytes (+ mime_type when known) behind an InputFileLocation, or
        (None, None). Used by upload.getFile / upload.getFileHashes
        (upload_api.py).

        inputDocumentFileLocation only ever means "a message attachment"
        (documents/videos/voice notes/gifs never back an avatar); the other
        two locations mean "an avatar/chat-photo/story" first and only fall
        back to message media for a photo id resolve_avatar_bytes doesn't
        recognize - this is what makes an inline photo message (sent via
        messages.sendMedia) downloadable through the exact same
        inputPhotoFileLocation a client already uses for avatars."""
        mime_type: str | None = None
        if loc._ == "inputPhotoFileLocation" and (getattr(loc, "thumb_size", "") or "") in ("u", "v"):
            video = db.get_photo_video(loc.id)
            if video is not None:
                return video, "video/mp4"
        if loc._ == "inputEncryptedFileLocation":
            import velkryn.methods.messages.secret_chats as _sc
            return _sc.file_bytes_for(me, loc.id, loc.access_hash), "application/octet-stream"
        if loc._ == "inputSecureFileLocation":
            return account_biz_mod.secure_file_bytes(me["id"], loc.id, loc.access_hash), "application/octet-stream"
        if loc._ in ("inputDocumentFileLocation", "inputStickerSetThumb"):
            file_bytes, mime_type = resolve_message_file_bytes(loc, me)
        else:
            file_bytes = resolve_avatar_bytes(loc, me)
            if file_bytes is None and loc._ == "inputPhotoFileLocation":
                file_bytes, mime_type = resolve_message_file_bytes(loc, me)
        return file_bytes, mime_type

    @pilt.on_message("account.updateProfile")
    async def update_profile(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        if request.obj.about is not None and len(request.obj.about) > premium_mod.limit(me["id"], "about_length"):
            return {"_": "rpc_error", "error_code": 400, "error_message": "ABOUT_TOO_LONG"}
        me = db.update_profile(
            me["id"],
            first_name=request.obj.first_name,
            last_name=request.obj.last_name,
            about=request.obj.about,
        )
        await notify_profile_changed(client, me)
        return TL.from_dict(to_tl_user(me, self_flag=True))

    @pilt.on_message("messages.getDialogs")
    async def get_dialogs(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        dialogs = []
        messages = []
        users = []
        chats = []
        seen_user_ids = set()

        want_folder = int(getattr(request.obj, "folder_id", None) or 0)
        folder_of = lambda kind, pid: chatlists_mod.get_peer_folder(me["id"], kind, pid)

        for row in db.get_dialogs(me["id"]):
            peer_user = db.get_user(row["peer_id"])
            if peer_user is None:
                continue
            if folder_of("user", peer_user["id"]) != want_folder:
                continue

            dialogs.append(
                TL.from_dict(
                    {
                        "_": "dialog",
                        **({"folder_id": want_folder} if want_folder else {}),
                        "pinned": db.is_dialog_pinned(me["id"], "user", peer_user["id"]),
                        "peer": TL.from_dict({"_": "peerUser", "user_id": peer_user["id"]}),
                        "top_message": row["last_message_id"],
                        "read_inbox_max_id": db.get_effective_read_max_id(me["id"], "user", peer_user["id"]),
                        "read_outbox_max_id": row["last_message_id"],
                        "unread_count": db.get_unread_count(me["id"], "user", peer_user["id"]),
                        "unread_mentions_count": 0,
                        "unread_reactions_count": reactions_mod.unread_count(me["id"], "user", peer_user["id"]),
                        "unread_poll_votes_count": polls_mod.unread_count(me["id"], "user", peer_user["id"]),
                        **mx.dialog_extras(me["id"], "user", peer_user["id"]),
                        "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", "user", peer_user["id"]),
                    }
                )
            )
            last = db.get_history(me["id"], peer_user["id"], limit=1)
            if last:
                messages.append(row_to_tl_message(last[0], me["id"]))
            if peer_user["id"] not in seen_user_ids:
                seen_user_ids.add(peer_user["id"])
                users.append(TL.from_dict(to_tl_user(peer_user, self_flag=(peer_user["id"] == me["id"]), viewer_id=me["id"])))

        for row in db.get_user_chats(me["id"]):
            chat = db.get_chat(row["chat_id"])
            if chat is None:
                continue
            if folder_of("chat", chat["id"]) != want_folder:
                continue

            dialogs.append(
                TL.from_dict(
                    {
                        "_": "dialog",
                        **({"folder_id": want_folder} if want_folder else {}),
                        "pinned": db.is_dialog_pinned(me["id"], "chat", chat["id"]),
                        "peer": TL.from_dict(peer_dict_for_chat(chat)),
                        "top_message": row["last_message_id"],
                        "read_inbox_max_id": db.get_effective_read_max_id(me["id"], "chat", chat["id"]),
                        "read_outbox_max_id": row["last_message_id"],
                        "unread_count": db.get_unread_count(me["id"], "chat", chat["id"]),
                        "unread_mentions_count": 0,
                        "unread_reactions_count": reactions_mod.unread_count(me["id"], "chat", chat["id"]),
                        "unread_poll_votes_count": polls_mod.unread_count(me["id"], "chat", chat["id"]),
                        **mx.dialog_extras(me["id"], "chat", chat["id"]),
                        "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", "chat", chat["id"]),
                    }
                )
            )
            last = db.get_chat_history(chat["id"], limit=1)
            if last:
                messages.append(row_to_tl_message(last[0], me["id"]))
            chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
            member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
            new_member_ids = [uid for uid in member_ids if uid not in seen_user_ids]
            seen_user_ids.update(new_member_ids)
            users.extend(users_tl_for_ids(new_member_ids, me))

        return {
            "_": "messages.dialogs",
            "dialogs": dialogs,
            "messages": messages,
            "chats": chats,
            "users": users,
        }

    @pilt.on_message("messages.getAttachMenuBots")
    async def get_attach_menu_bots(
        client: Client, request: CoreMessage, session_id: int
    ):
        return {
            "_": "attachMenuBots",
            "hash": 0,
            "bots": [],
            "users": [],
        }


    @pilt.on_message("messages.toggleDialogPin")
    async def toggle_dialog_pin(client: Client, request: CoreMessage, session_id: int):
        # Doubles as "favorites"/pinned chats (together with getPinnedDialogs/reorderPinnedDialogs below): the
        # pinned state is persisted.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        peer_wrapper = request.obj.peer
        if peer_wrapper is None or peer_wrapper._ != "inputDialogPeer":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        resolved = resolve_input_peer(peer_wrapper.peer, me)
        if resolved is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        kind, target = resolved
        if request.obj.pinned and not db.is_dialog_pinned(me["id"], kind, target["id"]):
            if len(db.get_pinned_peers(me["id"])) >= premium_mod.limit(me["id"], "dialogs_pinned"):
                return {"_": "rpc_error", "error_code": 400, "error_message": "PINNED_DIALOGS_TOO_MUCH"}
        db.set_dialog_pinned(me["id"], kind, target["id"], bool(request.obj.pinned))
        return {"_": "boolTrue"}

    @pilt.on_message("messages.getPinnedDialogs")
    async def get_pinned_dialogs(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        dialogs = []
        messages = []
        chats = []
        users = []
        seen_user_ids = set()

        for pin in db.get_pinned_peers(me["id"]):
            if pin["peer_kind"] == "user":
                peer_user = db.get_user(pin["peer_id"])
                if peer_user is None:
                    continue
                dialogs.append(
                    TL.from_dict(
                        {
                            "_": "dialog",
                            "pinned": True,
                            "peer": TL.from_dict({"_": "peerUser", "user_id": peer_user["id"]}),
                            "top_message": (db.get_history(me["id"], peer_user["id"], limit=1) or [{"id": 0}])[0]["id"],
                            "read_inbox_max_id": db.get_effective_read_max_id(me["id"], "user", peer_user["id"]),
                            "read_outbox_max_id": 0,
                            "unread_count": db.get_unread_count(me["id"], "user", peer_user["id"]),
                            "unread_mentions_count": 0,
                            "unread_reactions_count": reactions_mod.unread_count(me["id"], "user", peer_user["id"]),
                            "unread_poll_votes_count": polls_mod.unread_count(me["id"], "user", peer_user["id"]),
                            **mx.dialog_extras(me["id"], "user", peer_user["id"]),
                            "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", "user", peer_user["id"]),
                        }
                    )
                )
                last = db.get_history(me["id"], peer_user["id"], limit=1)
                if last:
                    messages.append(row_to_tl_message(last[0], me["id"]))
                if peer_user["id"] not in seen_user_ids:
                    seen_user_ids.add(peer_user["id"])
                    users.append(TL.from_dict(to_tl_user(peer_user, self_flag=(peer_user["id"] == me["id"]), viewer_id=me["id"])))
            else:
                chat = db.get_chat(pin["peer_id"])
                if chat is None or not db.is_chat_member(chat["id"], me["id"]):
                    continue
                last = db.get_chat_history(chat["id"], limit=1)
                top_id = last[0]["id"] if last else 0
                dialogs.append(
                    TL.from_dict(
                        {
                            "_": "dialog",
                            "pinned": True,
                            "peer": TL.from_dict(peer_dict_for_chat(chat)),
                            "top_message": top_id,
                            "read_inbox_max_id": db.get_effective_read_max_id(me["id"], "chat", chat["id"]),
                            "read_outbox_max_id": top_id,
                            "unread_count": db.get_unread_count(me["id"], "chat", chat["id"]),
                            "unread_mentions_count": 0,
                            "unread_reactions_count": reactions_mod.unread_count(me["id"], "chat", chat["id"]),
                            "unread_poll_votes_count": polls_mod.unread_count(me["id"], "chat", chat["id"]),
                            **mx.dialog_extras(me["id"], "chat", chat["id"]),
                            "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", "chat", chat["id"]),
                        }
                    )
                )
                if last:
                    messages.append(row_to_tl_message(last[0], me["id"]))
                chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
                member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
                new_ids = [uid for uid in member_ids if uid not in seen_user_ids]
                seen_user_ids.update(new_ids)
                users.extend(users_tl_for_ids(new_ids, me))

        return {
            "_": "messages.peerDialogs",
            "dialogs": dialogs,
            "messages": messages,
            "chats": chats,
            "users": users,
            "state": await get_state(client, request, session_id),
        }

    @pilt.on_message("messages.reorderPinnedDialogs")
    async def reorder_pinned_dialogs(
        client: Client, request: CoreMessage, session_id: int
    ):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        ordered: list[tuple[str, int]] = []
        for peer_wrapper in request.obj.order:
            if peer_wrapper is None or peer_wrapper._ != "inputDialogPeer":
                continue
            resolved = resolve_input_peer(peer_wrapper.peer, me)
            if resolved is None:
                continue
            kind, target = resolved
            ordered.append((kind, target["id"]))

        db.reorder_pinned_dialogs(me["id"], ordered)
        return {"_": "boolTrue"}

    @pilt.on_message("help.getPromoData")
    async def get_promo_data(client: Client, request: CoreMessage, session_id: int):
        """Pending suggestions come from VELKRYN_PENDING_SUGGESTIONS (comma separated, e.g. "VALIDATE_PHONE_NUMBER");
        the ones the user dismissed (help.dismissSuggestion) are reported as dismissed."""
        expires = int(time.time() + 9000)
        pending = [x.strip() for x in getenv("VELKRYN_PENDING_SUGGESTIONS", "").split(",") if x.strip()]
        me = current_user(client)
        if me is None or not pending:
            return {"_": "help.promoDataEmpty", "expires": expires}
        rows = db.get_conn().execute("SELECT DISTINCT suggestion FROM help_dismissed WHERE user_id = ?",
                                     (me["id"],)).fetchall() if _table_exists("help_dismissed") else []
        dismissed = [r[0] for r in rows if r[0] != "__promo__"]
        return {"_": "help.promoData", "expires": expires,
                "pending_suggestions": [x for x in pending if x not in dismissed],
                "dismissed_suggestions": [x for x in dismissed if x in pending], "chats": [], "users": []}

    @pilt.on_message("help.getPremiumPromo")
    async def get_premium_promo(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        until = premium_mod.until_of(me["id"]) if me else 0
        active = until > time.time()
        if active:
            status = "Your Premium subscription is active until " + time.strftime("%Y-%m-%d", time.gmtime(until)) + "."
        else:
            status = "Subscribe to Telegram Premium to unlock exclusive features."
        return {
            "_": "help.premiumPromo",
            "status_text": status,
            "status_entities": [],
            "video_sections": [],
            "videos": [],
            "period_options": [
                TL.from_dict(
                    {
                        "_": "premiumSubscriptionOption",
                        "current": bool(active and months == 1),
                        "months": months,
                        "currency": "USD",
                        "amount": cents,
                        "bot_url": "https://t.me/PremiumBot",
                        "store_product": _product,
                    }
                )
                for months, cents, _product in premium_mod.PERIODS
            ],
            "users": [],
        }

    @pilt.on_message("account.getGlobalPrivacySettings")
    async def get_global_privacy_settings(
        client: Client, request: CoreMessage, session_id: int
    ):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        return global_privacy_settings_tl(db.get_global_privacy_settings(me["id"]))

    @pilt.on_message("account.setGlobalPrivacySettings")
    async def set_global_privacy_settings(
        client: Client, request: CoreMessage, session_id: int
    ):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        settings = request.obj.settings
        updated = db.set_global_privacy_settings(
            me["id"],
            archive_and_mute_new_noncontact_peers=getattr(
                settings, "archive_and_mute_new_noncontact_peers", None
            ),
            keep_archived_unmuted=getattr(settings, "keep_archived_unmuted", None),
            keep_archived_folders=getattr(settings, "keep_archived_folders", None),
            hide_read_marks=getattr(settings, "hide_read_marks", None),
            new_noncontact_peers_require_premium=getattr(
                settings, "new_noncontact_peers_require_premium", None
            ),
        )
        return global_privacy_settings_tl(updated)

    def _fresh_password_algo() -> TL:
        return TL.from_dict(
            {
                "_": "passwordKdfAlgoSHA256SHA256PBKDF2HMACSHA512iter100000SHA256ModPow",
                "salt1": random_bytes(16),
                "salt2": random_bytes(16),
                "g": SRP_G,
                "p": srp_p_bytes(),
            }
        )

    def _password_login_target(client: Client) -> int | None:
        """Whose cloud password account.getPassword/auth.checkPassword
        should challenge: the already-logged-in user, or (mid-login) the
        account a correct phone code was just entered for but which is
        still waiting on auth.checkPassword - see auth.signIn below."""
        me = current_user(client)
        if me is not None:
            return me["id"]
        session = db.get_session(str(client.auth_data.auth_key_id))
        if session is not None and session["pending_password_user_id"] is not None:
            return session["pending_password_user_id"]
        return None

    def _verify_password_proof(
        auth_key_id: str, user_id: int, password: TL | None
    ) -> tuple[bool, dict | None]:
        """Shared by auth.checkPassword, account.updatePasswordSettings and
        account.getPasswordSettings: check an InputCheckPasswordSRP (or, if
        the account has no password yet, an inputCheckPasswordEmpty)
        against `user_id`'s stored password. Returns (ok, rpc_error|None)."""
        pw = db.get_password_row(user_id)
        if pw is not None and auth_mod.rate_blocked(f"pw:u:{user_id}", 8, 900):
            return False, {"_": "rpc_error", "error_code": 420, "error_message": "FLOOD_WAIT_300"}
        if pw is None:
            if password is not None and password._ == "inputCheckPasswordEmpty":
                return True, None
            return False, {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PASSWORD_HASH_INVALID",
            }

        if password is None or password._ != "inputCheckPasswordSRP":
            return False, {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PASSWORD_HASH_INVALID",
            }

        challenge = db.get_srp_challenge(auth_key_id)
        if (
            challenge is None
            or challenge["user_id"] != user_id
            or challenge["srp_id"] != password.srp_id
        ):
            return False, {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "SRP_ID_INVALID",
            }

        ok = srp_verify_client_proof(
            pw["g"],
            int.from_bytes(pw["p"], "big"),
            pw["salt1"],
            pw["salt2"],
            int.from_bytes(pw["verifier"], "big"),
            challenge["b"],
            password.A,
            password.M1,
        )
        if not ok:
            auth_mod.rate_hit(f"pw:u:{user_id}", 8, 900)
            return False, {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PASSWORD_HASH_INVALID",
            }
        return True, None

    @pilt.on_message("account.getPassword")
    async def get_password(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        target_user_id = _password_login_target(client)
        pw = db.get_password_row(target_user_id)
        _me = current_user(client)
        _lep = None
        if _me is not None:       # the login e-mail is only shown to the logged-in owner
            _em = account_ext_mod.kv_get(_me["id"], "login_email")
            _lep = auth_mod.mask_email(_em) if _em else None

        if pw is None:
            # No password set (or an anonymous/pre-login connection) - hand
            # back a fresh template the client can use if/when it sets one
            # via account.updatePasswordSettings.
            out = {
                "_": "account.password",
                "has_password": False,
                "new_algo": _fresh_password_algo(),
                "new_secure_algo": TL.from_dict(
                    {"_": "securePasswordKdfAlgoSHA512", "salt": random_bytes(16)}
                ),
                "secure_random": random_bytes(32),
            }
            if _lep:
                out["login_email_pattern"] = _lep
            return out

        g = pw["g"]
        p = int.from_bytes(pw["p"], "big")
        verifier = int.from_bytes(pw["verifier"], "big")
        b, B = srp_new_server_challenge(g, p, verifier)
        srp_id = random_bits(62)
        db.store_srp_challenge(auth_key_id, srp_id, target_user_id, b)

        result = {
            "_": "account.password",
            "has_password": True,
            "current_algo": TL.from_dict(
                {
                    "_": "passwordKdfAlgoSHA256SHA256PBKDF2HMACSHA512iter100000SHA256ModPow",
                    "salt1": pw["salt1"],
                    "salt2": pw["salt2"],
                    "g": g,
                    "p": pw["p"],
                }
            ),
            "srp_B": B.to_bytes(256, "big"),
            "srp_id": srp_id,
            "new_algo": _fresh_password_algo(),
            "new_secure_algo": TL.from_dict(
                {"_": "securePasswordKdfAlgoSHA512", "salt": random_bytes(16)}
            ),
            "secure_random": random_bytes(32),
        }
        if pw["hint"]:
            result["hint"] = pw["hint"]
        if _lep:
            result["login_email_pattern"] = _lep
        pending = account_ext_mod.pending_reset_date(target_user_id)
        if pending:
            result["pending_reset_date"] = pending
        return result

    @pilt.on_message("account.getPasswordSettings")
    async def get_password_settings(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        ok, err = _verify_password_proof(
            str(client.auth_data.auth_key_id), me["id"], request.obj.password
        )
        if not ok:
            return err

        pw = db.get_password_row(me["id"])
        result = {"_": "account.passwordSettings"}
        if pw is not None and pw["email"]:
            result["email"] = pw["email"]
        return result

    @pilt.on_message("account.updatePasswordSettings")
    async def update_password_settings(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        auth_key_id = str(client.auth_data.auth_key_id)

        ok, err = _verify_password_proof(auth_key_id, me["id"], request.obj.password)
        if not ok:
            return err

        new_settings = request.obj.new_settings
        new_algo = getattr(new_settings, "new_algo", None)
        new_password_hash = getattr(new_settings, "new_password_hash", None)

        if new_algo is not None and new_password_hash:
            db.set_password(
                me["id"],
                salt1=new_algo.salt1,
                salt2=new_algo.salt2,
                g=new_algo.g,
                p=new_algo.p,
                verifier=new_password_hash,
                hint=getattr(new_settings, "hint", None),
                email=getattr(new_settings, "email", None),
            )
        else:
            # No new_algo/new_password_hash in the request = "remove my
            # password", same as real Telegram's account.
            # updatePasswordSettings semantics.
            db.clear_password(me["id"])

        db.clear_srp_challenge(auth_key_id)
        return {"_": "boolTrue"}

    @pilt.on_message("account.getPrivacy")
    async def get_privacy(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        key_name = privacy_key_name(request.obj.key)
        rule = db.get_privacy_rule(me["id"], key_name)
        if rule is None and key_name == "PhoneNumber":
            rule = {"rule_type": "contacts"}  # Telegram's default for the phone number is "My contacts"
        return {
            "_": "account.privacyRules",
            "rules": privacy_rule_tl(rule),
            "chats": privacy_rule_referenced_chats_tl(rule, me),
            "users": privacy_rule_referenced_users_tl(rule, me),
        }

    @pilt.on_message("account.setPrivacy")
    async def set_privacy(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        key_name = privacy_key_name(request.obj.key)
        canon = parse_privacy_rules(request.obj.rules, me)
        rule = db.set_privacy_rule(me["id"], key_name, "", [], [], rules=canon)
        # Phone / photo / last-seen visibility changed for other people: they
        # (and my other devices) need a fresh, privacy-filtered user object.
        await notify_profile_changed(client, me)
        return {
            "_": "account.privacyRules",
            "rules": privacy_rule_tl(rule),
            "chats": privacy_rule_referenced_chats_tl(rule, me),
            "users": privacy_rule_referenced_users_tl(rule, me),
        }





    def _authorization_tl(row, current_auth_key_id: str) -> TL:
        return TL.from_dict(
            {
                "_": "authorization",
                "current": row["auth_key_id"] == current_auth_key_id,
                "official_app": bool(row["official_app"]),
                "encrypted_requests_disabled": bool(row["encrypted_requests_disabled"]),
                "call_requests_disabled": bool(row["call_requests_disabled"]),
                "hash": row["session_hash"] or 0,
                "device_model": row["device_model"] or "Unknown device",
                "platform": row["platform"] or "Other",
                "system_version": row["system_version"] or "",
                "api_id": row["api_id"] or 0,
                "app_name": "",
                "app_version": row["app_version"] or "",
                "date_created": row["date_created"] or int(time.time()),
                "date_active": row["date_active"] or int(time.time()),
                "ip": row["ip"] or "",
                "country": "",
                "region": "",
            }
        )

    @pilt.on_message("account.getAuthorizations")
    async def get_authorizations(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        auth_key_id = str(client.auth_data.auth_key_id)
        rows = db.get_full_sessions_for_user(me["id"])
        return {
            "_": "account.authorizations",
            "authorization_ttl_days": db.get_authorization_ttl_days(me["id"]),
            "authorizations": [_authorization_tl(row, auth_key_id) for row in rows],
        }

    @pilt.on_message("account.resetAuthorization")
    async def reset_authorization(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        auth_key_id = str(client.auth_data.auth_key_id)

        row = db.get_session_by_hash(me["id"], request.obj.hash)
        if row is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "HASH_INVALID"}
        if row["auth_key_id"] == auth_key_id:
            # Real Telegram rejects terminating the session making the
            # request - use auth.logOut for that instead.
            return {"_": "rpc_error", "error_code": 400, "error_message": "SESSION_REVOKE_FORBIDDEN"}

        db.delete_session(row["auth_key_id"])
        return {"_": "boolTrue"}

    @pilt.on_message("auth.resetAuthorizations")
    async def reset_authorizations(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        db.delete_other_sessions(me["id"], str(client.auth_data.auth_key_id))
        return {"_": "boolTrue"}

    @pilt.on_message("account.changeAuthorizationSettings")
    async def change_authorization_settings(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        ok = db.set_session_authorization_settings(
            me["id"],
            request.obj.hash,
            encrypted_requests_disabled=getattr(request.obj, "encrypted_requests_disabled", None),
            call_requests_disabled=getattr(request.obj, "call_requests_disabled", None),
        )
        if not ok:
            return {"_": "rpc_error", "error_code": 400, "error_message": "HASH_INVALID"}
        return {"_": "boolTrue"}

    @pilt.on_message("account.setAuthorizationTTL")
    async def set_authorization_ttl(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        db.set_authorization_ttl_days(me["id"], request.obj.authorization_ttl_days)
        return {"_": "boolTrue"}

    @pilt.on_message("auth.logOut")
    async def log_out(client: Client, request: CoreMessage, session_id: int):
        auth_key_id = str(client.auth_data.auth_key_id)
        db.delete_session(auth_key_id)
        return {"_": "auth.loggedOut"}

    @pilt.on_message("messages.getDefaultHistoryTTL")
    async def get_default_history_ttl(
        client: Client, request: CoreMessage, session_id: int
    ):
        return {
            "_": "defaultHistoryTTL",
            "period": 0,
        }

    @pilt.on_message("messages.getSearchResultsPositions")
    async def get_search_results_positions(
        client: Client, request: CoreMessage, session_id: int
    ):
        """Where each match of a filter sits in the peer's result list (newest first).
        `offset` of a position is the number of matches newer than it, which is what the
        client's scroll bar / calendar jump uses to place a message without loading it."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        o = request.obj
        resolved = resolve_input_peer(o.peer, me)
        if resolved is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        kind, target = resolved
        empty = {"_": "messages.searchResultsPositions", "count": 0, "positions": []}
        if getattr(o.filter, "_", None) == "inputMessagesFilterPinned":
            ids = mx._pin_rows(me, kind, target)
            rows = [r for r in (db.get_message(i) for i in ids) if r is not None]
        else:
            criteria = _search_criteria_for_filter(o.filter, "", me)
            if criteria is None:
                return empty
            query, media_kinds = criteria
            rows = db.search_messages(
                me["id"], kind, target["id"], query=query, limit=100000, media_kinds=media_kinds,
            )
        rows = sorted(rows, key=lambda r: r["id"], reverse=True)
        positions = [
            {"_": "searchResultPosition", "msg_id": r["id"], "date": r["date"], "offset": i}
            for i, r in enumerate(rows)
            if not (o.offset_id and r["id"] >= o.offset_id)
        ]
        limit = max(1, min(o.limit or 100, 100))
        return {
            "_": "messages.searchResultsPositions",
            "count": len(rows),
            "positions": [TL.from_dict(p) for p in positions[:limit]],
        }

    def _empty_messages() -> dict:
        return {
            "_": "messages.messages",
            "topics": [],
            "messages": [],
            "chats": [],
            "users": [],
        }

    # Which stored media_kind value(s) satisfy each MessagesFilter that maps onto a kind of attachment
    # (messages.sendMedia stores photos/documents/geo/venue/contact/dice - see
    # resolve_input_media/build_message_media_tl above).
    _FILTER_MEDIA_KINDS: dict[str, tuple[str, ...]] = {
        "inputMessagesFilterPhotos": ("photo",),
        "inputMessagesFilterVideo": ("video",),
        "inputMessagesFilterPhotoVideo": ("photo", "video"),
        "inputMessagesFilterDocument": ("document",),
        "inputMessagesFilterGif": ("gif",),
        "inputMessagesFilterVoice": ("voice",),
        "inputMessagesFilterMusic": ("audio",),
        "inputMessagesFilterRoundVoice": ("voice", "round"),
        "inputMessagesFilterRoundVideo": ("round",),
        "inputMessagesFilterContacts": ("contact",),
        "inputMessagesFilterGeo": ("geo", "venue"),
        "inputMessagesFilterPoll": ("poll",),   # layer 224
    }

    def _search_criteria_for_filter(
        filt: TL, requested_q: str, me: dict
    ) -> tuple[str, tuple[str, ...] | None] | None:
        """(query, media_kinds) for a MessagesFilter, or None if this
        filter can never match anything here. inputMessagesFilterEmpty is
        a normal text search; inputMessagesFilterMyMentions approximates
        "messages mentioning me" as "messages containing my @username"
        (the closest thing to check without a real per-message
        entities/mentions table); the filters in _FILTER_MEDIA_KINDS match
        by stored media_kind instead of text. Anything else (URL, chat
        photos, phone calls, pinned - none of which this project models
        distinctly from a regular message/photo) honestly matches nothing,
        which beats claiming an arbitrary message is e.g. a phone call.
        """
        if filt._ == "inputMessagesFilterEmpty":
            return requested_q or "", None
        if filt._ == "inputMessagesFilterMyMentions":
            username = me.get("username")
            return (f"@{username}", None) if username else None
        media_kinds = _FILTER_MEDIA_KINDS.get(filt._)
        if media_kinds is not None:
            return "", media_kinds
        return None

    def _resolve_from_id(peer: TL | None, me: dict) -> int | None:
        if peer is None:
            return None
        resolved = resolve_input_peer(peer, me)
        if resolved is None or resolved[0] != "user":
            return None
        return resolved[1]["id"]

    def _phone_calls_search(me: dict, obj) -> dict:
        """messages.search with inputMessagesFilterPhoneCalls (the "Recent calls" list of the apps): the
        messageActionPhoneCall service messages of the user's private chats, newest first.  The ``video`` flag of
        every entry comes from the stored call, so tapping an entry redials with the same kind (video / audio)."""
        sql = ("SELECT * FROM messages WHERE action_type = 'phone_call' AND to_chat_id IS NULL "
               "AND (from_user_id = ? OR to_user_id = ?)")
        params: list = [me["id"], me["id"]]
        resolved = resolve_input_peer(obj.peer, me) if getattr(obj.peer, "_", "") != "inputPeerEmpty" else None
        if resolved is not None and resolved[0] == "user":
            sql += " AND (from_user_id = ? OR to_user_id = ?)"
            params += [resolved[1]["id"], resolved[1]["id"]]
        if getattr(obj.filter, "missed", False):
            sql += " AND (action_data LIKE '%\"missed\"%' OR action_data LIKE '%\"busy\"%')"
        if obj.offset_id:
            sql += " AND id < ?"
            params.append(obj.offset_id)
        if getattr(obj, "min_id", 0):
            sql += " AND id > ?"
            params.append(obj.min_id)
        if getattr(obj, "max_id", 0):
            sql += " AND id < ?"
            params.append(obj.max_id)
        count = db.get_conn().execute(sql.replace("SELECT *", "SELECT COUNT(*)", 1), params).fetchone()[0]
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(min(max(obj.limit or 100, 1), 200))
        rows = [dict(r) for r in db.get_conn().execute(sql, params).fetchall()]
        user_ids = {me["id"]}
        for r in rows:
            user_ids.update(u for u in (r["from_user_id"], r["to_user_id"]) if u)
        return {
            "_": "messages.messagesSlice",
            "count": count,
            "messages": [row_to_tl_message(r, me["id"]) for r in rows],
            "topics": [],
            "chats": [],
            "users": users_tl_for_ids(user_ids, me),
        }

    @pilt.on_message("messages.search")
    async def messages_search(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        if getattr(request.obj.filter, "_", None) == "inputMessagesFilterPhoneCalls":
            return _phone_calls_search(me, request.obj)

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return _empty_messages()
        kind, target = resolved
        if getattr(request.obj.filter, "_", None) == "inputMessagesFilterPinned":
            return mx.pinned_search(me, kind, target, request.obj)

        criteria = _search_criteria_for_filter(request.obj.filter, request.obj.q, me)
        if criteria is None:
            return _empty_messages()
        query, media_kinds = criteria

        from_id = _resolve_from_id(request.obj.from_id, me)
        limit = request.obj.limit or 100

        rows = db.search_messages(
            me["id"], kind, target["id"],
            query=query,
            from_id=from_id,
            min_date=request.obj.min_date or 0,
            max_date=request.obj.max_date or 0,
            offset_id=request.obj.offset_id or 0,
            add_offset=request.obj.add_offset or 0,
            limit=limit,
            min_id=request.obj.min_id or 0,
            max_id=request.obj.max_id or 0,
            media_kinds=media_kinds,
        )
        total = db.count_search_messages(
            me["id"], kind, target["id"], query=query, from_id=from_id, media_kinds=media_kinds,
        )
        messages = [row_to_tl_message(r, me["id"]) for r in rows]

        if kind == "chat":
            chats = [TL.from_dict(chat_or_channel_tl(target, me["id"]))]
            users = users_tl_for_ids(
                (p["user_id"] for p in db.get_chat_participants(target["id"])), me
            )
        else:
            chats = []
            users = [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))]

        return {
            "_": "messages.messagesSlice",
            "count": total,
            "messages": messages,
            "topics": [],
            "chats": chats,
            "users": users,
        }

    @pilt.on_message("messages.getSearchCounters")
    async def get_search_counters(
        client: Client, request: CoreMessage, session_id: int
    ):
        me = current_user(client)
        resolved = resolve_input_peer(request.obj.peer, me) if me is not None else None

        counters = []
        for flt in request.obj.filters:
            count = 0
            if resolved is not None:
                kind, target = resolved
                criteria = _search_criteria_for_filter(flt, "", me)
                if criteria is not None:
                    query, media_kinds = criteria
                    count = db.count_search_messages(
                        me["id"], kind, target["id"], query=query, media_kinds=media_kinds,
                    )
            counters.append(
                TL.from_dict(
                    {
                        "_": "messages.searchCounter",
                        "filter": flt,
                        "count": count,
                    }
                )
            )
        return {
            "_": "vector",
            "data": counters,
        }


    # ------------------------------------------------------------------
    # media-related messages.*: editMessage (text / caption / media),
    # getMessageEditData, getDocumentByHash, getWebPagePreview,
    # getExtendedMedia, searchSentMedia, getSplitRanges, uploadEncryptedFile,
    # getEmojiURL and the emoji group lists.
    # ------------------------------------------------------------------

    def _rpc_err(code: int, message: str) -> dict:
        return {"_": "rpc_error", "error_code": code, "error_message": message}

    def _locate_own_message(me: dict, peer, msg_id: int):
        """(kind, target, row, None) for a message of `peer` the caller can
        see, else (None, None, None, rpc_error)."""
        resolved = resolve_input_peer(peer, me)
        if resolved is None:
            return None, None, None, _rpc_err(400, "PEER_ID_INVALID")
        kind, target = resolved
        row = db.get_message(msg_id) if msg_id else None
        if row is None or row.get("action_type"):
            return None, None, None, _rpc_err(400, "MESSAGE_ID_INVALID")
        if kind == "user":
            if row.get("to_chat_id") is not None or {row["from_user_id"], row.get("to_user_id")} != {me["id"], target["id"]}:
                return None, None, None, _rpc_err(400, "MESSAGE_ID_INVALID")
        else:
            if row.get("to_chat_id") != target["id"] or not db.is_chat_member(target["id"], me["id"]):
                return None, None, None, _rpc_err(400, "MESSAGE_ID_INVALID")
        return kind, target, row, None

    async def edit_message_generic(client: Client, me: dict, o):
        """messages.editMessage for text, caption and media (the poll-stop
        edit lives in polls.py and hands everything else over to this)."""
        kind, target, row, e = _locate_own_message(me, o.peer, o.id)
        if e is not None:
            return e
        is_channel = kind == "chat" and target["kind"] in ("megagroup", "broadcast")
        is_admin = kind == "chat" and (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"]))
        if row["from_user_id"] != me["id"] and not (is_admin and target["kind"] == "broadcast"):
            return _rpc_err(403, "MESSAGE_AUTHOR_REQUIRED")
        if row.get("media_kind") == "todo":
            return _rpc_err(400, "MESSAGE_EDIT_UNSUPPORTED")
        if row.get("media_kind") in ("dice", "poll", "sticker") and getattr(o, "media", None) is None and getattr(o, "message", None) is None:
            return _rpc_err(400, "MESSAGE_EDIT_UNSUPPORTED")

        old_media = json.loads(row["media"]) if row.get("media") else None
        old_kind = row.get("media_kind") if old_media else None
        old_entities = json.loads(row["entities"]) if row.get("entities") else None

        new_text = row["text"] or ""
        new_entities = old_entities
        if getattr(o, "message", None) is not None:
            new_text = o.message
            new_entities = with_auto_mention_entities(new_text, getattr(o, "entities", None))
        elif getattr(o, "entities", None) is not None:
            new_entities = with_auto_mention_entities(new_text, o.entities)

        new_media, new_kind, media_changed = old_media, old_kind, False
        in_media = getattr(o, "media", None)
        if in_media is not None and in_media._ != "inputMediaEmpty":
            if old_media is None:
                return _rpc_err(400, "MEDIA_PREV_INVALID")
            if old_kind in ("dice", "poll", "sticker", "todo", "game"):
                return _rpc_err(400, "MESSAGE_EDIT_UNSUPPORTED")
            media_dict, media_kind, media_error = resolve_input_media(in_media, me)
            if media_error is not None:
                return media_error
            if media_kind in ("sticker", "poll", "dice", "todo", "game"):
                return _rpc_err(400, "MEDIA_NEW_INVALID")
            new_media, new_kind = media_dict, media_kind
            media_changed = new_media != old_media

        if new_media is None and not new_text:
            return _rpc_err(400, "MESSAGE_EMPTY")
        if len(new_text) > (premium_mod.limit(me["id"], "caption_length") if new_media else 4096):
            return _rpc_err(400, "MESSAGE_TOO_LONG" if not new_media else "MEDIA_CAPTION_TOO_LONG")
        if new_text == (row["text"] or "") and json.dumps(new_entities) == json.dumps(old_entities) and not media_changed:
            return _rpc_err(400, "MESSAGE_NOT_MODIFIED")

        now = int(time.time())
        row = db.edit_message_row(row["id"], new_text, new_entities, new_media, new_kind, now)

        if kind == "chat":
            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
            users = users_tl_for_ids(member_ids, me)
            chats = [TL.from_dict(to_tl_channel(target, me["id"]) if is_channel else to_tl_chat(target, me["id"]))]
        else:
            users = users_tl_for_ids([me["id"], target["id"]], me)
            chats = []
        if is_channel:
            update = TL.from_dict({
                "_": "updateEditChannelMessage",
                "message": row_to_tl_message(row, me["id"]),
                "pts": db.bump_chat_pts(target["id"]),
                "pts_count": 1,
            })
        else:
            update = TL.from_dict({
                "_": "updateEditMessage",
                "message": row_to_tl_message(row, me["id"]),
                "pts": 0,
                "pts_count": 1,
            })
        updates = await sync_updates(client, [update], users, chats, now)
        return TL.from_dict(updates)

    polls_mod.EDIT_FALLBACK = edit_message_generic
    polls_mod.RESOLVE_MEDIA = resolve_input_media
    polls_mod.RENDER_MEDIA = lambda d, kind, viewer: build_message_media_tl(
        {"media": json.dumps(d), "media_kind": kind}, viewer)

    @pilt.on_message("messages.getMessageEditData")
    async def get_message_edit_data(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        kind, target, row, e = _locate_own_message(me, request.obj.peer, request.obj.id)
        if e is not None:
            return e
        is_admin = kind == "chat" and (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"]))
        if row["from_user_id"] != me["id"] and not (is_admin and target["kind"] == "broadcast"):
            return _rpc_err(403, "MESSAGE_AUTHOR_REQUIRED")
        # caption=True: the message carries media whose caption can be edited
        return {"_": "messages.messageEditData", "caption": bool(row.get("media"))}

    @pilt.on_message("messages.getDocumentByHash")
    async def get_document_by_hash(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        info = db.find_document_by_hash(
            bytes(request.obj.sha256), int(request.obj.size), request.obj.mime_type or ""
        )
        if info is None:
            return {"_": "documentEmpty", "id": 0}
        return media_document_tl(info)

    @pilt.on_message("messages.getWebPagePreview")
    async def get_web_page_preview(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        # Rich previews need the server to fetch the page: see link_preview.py (VELKRYN_LINK_PREVIEWS=1).
        page = await link_preview.get_preview(
            link_preview.first_url(request.obj.message or "", getattr(request.obj, "entities", None) or ()))
        media = (TL.from_dict({"_": "messageMediaWebPage", "webpage": TL.from_dict(page)}) if page is not None
                 else TL.from_dict({"_": "messageMediaEmpty"}))
        return {"_": "messages.webPagePreview", "media": media, "chats": [], "users": []}

    @pilt.on_message("messages.searchSentMedia")
    async def search_sent_media(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        criteria = _search_criteria_for_filter(request.obj.filter, request.obj.q or "", me)
        if criteria is None:
            return _empty_messages()
        query, media_kinds = criteria
        rows = db.search_sent_media(me["id"], query, media_kinds, request.obj.limit or 50)
        user_ids = {me["id"]}
        chats = []
        seen_chats = set()
        for r in rows:
            if r.get("to_user_id"):
                user_ids.add(r["to_user_id"])
            cid = r.get("to_chat_id")
            if cid and cid not in seen_chats:
                seen_chats.add(cid)
                chat = db.get_chat(cid)
                if chat is not None:
                    chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
        return {
            "_": "messages.messages",
            "messages": [row_to_tl_message(r, me["id"]) for r in rows],
            "topics": [],
            "chats": chats,
            "users": users_tl_for_ids(user_ids, me),
        }

    @pilt.on_message("messages.getSplitRanges")
    async def get_split_ranges(client: Client, request: CoreMessage, session_id: int):
        """Id ranges that cut the account's whole message history into chunks of at most
        SPLIT_RANGE_SIZE messages (used by data export to fetch history in parallel)."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        SPLIT_RANGE_SIZE = 1000
        rows = db.get_conn().execute(
            "SELECT id FROM messages WHERE to_user_id = ? OR from_user_id = ? "
            "OR to_chat_id IN (SELECT chat_id FROM chat_participants WHERE user_id = ?) ORDER BY id",
            (me["id"], me["id"], me["id"]),
        ).fetchall()
        ids = [r[0] for r in rows]
        ranges = [
            TL.from_dict({"_": "messageRange", "min_id": ids[i], "max_id": ids[min(i + SPLIT_RANGE_SIZE, len(ids)) - 1]})
            for i in range(0, len(ids), SPLIT_RANGE_SIZE)
        ]
        return {"_": "vector", "data": ranges}

    @pilt.on_message("messages.getEmojiURL")
    async def get_emoji_url(client: Client, request: CoreMessage, session_id: int):
        # Telegram returns a short-lived login URL of its translation platform; this server has none, so the
        # operator can point it at theirs (VELKRYN_EMOJI_TRANSLATE_URL, "{lang}" is replaced by the language).
        lang = urllib.parse.quote(request.obj.lang_code or "en", safe="")
        tpl = getenv("VELKRYN_EMOJI_TRANSLATE_URL", "https://t.me/setlanguage/{lang}")
        return {"_": "emojiURL", "url": tpl.replace("{lang}", lang)}

    _EMOJI_GROUPS_RPC_TO_KEY = {
        "messages.getEmojiGroups": "groups",
        "messages.getEmojiStatusGroups": "status_groups",
        "messages.getEmojiProfilePhotoGroups": "profile_photo_groups",
        "messages.getEmojiStickerGroups": "sticker_groups",
    }
    _emoji_groups_cache: dict | None = None
    _emoji_groups_cache_path = Path(__file__).resolve().parent.parent / "data" / "emoji_groups_processed.json"

    def _load_emoji_groups() -> dict:
        # Populated by `python3 tools/import_downloaded_assets.py` (or
        # `--only emoji_groups`) from whatever download_emoji_groups.py
        # fetched from real Telegram. Falls back to empty lists (the old
        # hardcoded behaviour) when nothing has been imported yet, so the
        # server still runs fine without it.
        nonlocal _emoji_groups_cache
        if _emoji_groups_cache is None:
            try:
                _emoji_groups_cache = json.loads(_emoji_groups_cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _emoji_groups_cache = {}
        return _emoji_groups_cache

    @pilt.on_message("messages.getEmojiGroups")
    @pilt.on_message("messages.getEmojiStatusGroups")
    @pilt.on_message("messages.getEmojiProfilePhotoGroups")
    @pilt.on_message("messages.getEmojiStickerGroups")
    async def get_emoji_groups(client: Client, request: CoreMessage, session_id: int):
        key = _EMOJI_GROUPS_RPC_TO_KEY.get(request.obj._, "groups")
        groups = _load_emoji_groups().get(key, [])
        import zlib
        h = zlib.crc32(json.dumps(groups, sort_keys=True, default=str).encode()) & 0x7FFFFFFF if groups else 0
        if h and request.obj.hash == h:
            return {"_": "messages.emojiGroupsNotModified"}
        return {"_": "messages.emojiGroups", "hash": h, "groups": groups}

    @pilt.on_message("help.getInviteText")
    async def get_invite_text(client: Client, request: CoreMessage, session_id: int):
        return {
            "_": "help.inviteText",
            "message": getenv("VELKRYN_INVITE_TEXT", "Hey, I'm using Telegram. Join me: https://t.me/"),
        }

    @pilt.on_message("help.saveAppLog")
    async def save_app_log(client: Client, request: CoreMessage, session_id: int):
        """Client analytics events: kept (newest 1000 per user) so an operator can look at them."""
        me = current_user(client)
        conn = db.get_conn()
        conn.execute("CREATE TABLE IF NOT EXISTS app_log_events (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                     "user_id INTEGER, time REAL, type TEXT, data TEXT, date INTEGER NOT NULL)")
        now = int(time.time())
        for ev in (request.obj.events or [])[:100]:
            data = getattr(ev, "data", None)
            conn.execute("INSERT INTO app_log_events (user_id, time, type, data, date) VALUES (?,?,?,?,?)",
                         (me["id"] if me else None, getattr(ev, "time", None), str(getattr(ev, "type", ""))[:100],
                          json.dumps(getattr(data, "__dict__", None) or str(data), default=str)[:2000], now))
        if me:
            conn.execute("DELETE FROM app_log_events WHERE user_id = ? AND id NOT IN "
                         "(SELECT id FROM app_log_events WHERE user_id = ? ORDER BY id DESC LIMIT 1000)",
                         (me["id"], me["id"]))
        conn.commit()
        return {"_": "boolTrue"}


    @pilt.on_message("messages.getAllDrafts")
    async def get_all_drafts(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        return mx.all_drafts(me)


    @pilt.on_message("messages.searchGlobal")
    async def search_global(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        query = request.obj.q or ""
        if not query:
            return _empty_messages()

        only_chat_ids = None
        only_user_ids = None
        if request.obj.users_only:
            only_chat_ids, only_user_ids = set(), {
                row["peer_id"] for row in db.get_dialogs(me["id"])
            }
        elif request.obj.groups_only or request.obj.broadcasts_only:
            want_kinds = set()
            if request.obj.groups_only:
                want_kinds |= {"group", "megagroup"}
            if request.obj.broadcasts_only:
                want_kinds.add("broadcast")
            only_chat_ids, only_user_ids = set(), set()
            for row in db.get_user_chats(me["id"]):
                chat = db.get_chat(row["chat_id"])
                if chat is not None and chat["kind"] in want_kinds:
                    only_chat_ids.add(chat["id"])

        _limit = max(1, min(request.obj.limit or 100, 100))
        rows, _total = db.search_messages_global(
            me["id"],
            query,
            limit=_limit,
            only_chat_ids=only_chat_ids,
            only_user_ids=only_user_ids,
            offset_rate=request.obj.offset_rate or 0,
            offset_id=request.obj.offset_id or 0,
            min_date=request.obj.min_date or 0,
            max_date=request.obj.max_date or 0,
            with_total=True,
        )

        messages = []
        chats = []
        users = []
        seen_chat_ids = set()
        seen_user_ids = set()
        for row in rows:
            messages.append(row_to_tl_message(row, me["id"]))
            if row.get("to_chat_id"):
                if row["to_chat_id"] not in seen_chat_ids:
                    seen_chat_ids.add(row["to_chat_id"])
                    chat = db.get_chat(row["to_chat_id"])
                    if chat is not None:
                        chats.append(TL.from_dict(chat_or_channel_tl(chat, me["id"])))
            else:
                other_id = (
                    row["to_user_id"] if row["from_user_id"] == me["id"] else row["from_user_id"]
                )
                if other_id not in seen_user_ids:
                    seen_user_ids.add(other_id)
                    other = db.get_user(other_id)
                    if other is not None:
                        users.append(TL.from_dict(to_tl_user(other, self_flag=(other["id"] == me["id"]), viewer_id=me["id"])))

        _slice = {
            "_": "messages.messagesSlice",
            "count": _total,
            "messages": messages,
            "topics": [],
            "chats": chats,
            "users": users,
        }
        if rows and len(rows) == _limit:
            # more results may follow: the client pages with (offset_rate, offset_peer, offset_id)
            # of the last message of this page
            _slice["next_rate"] = rows[-1]["date"]
        return _slice

    @pilt.on_message("account.checkUsername")
    async def check_username(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        err = username_format_error(request.obj.username)
        if err:
            return err

        if db.username_taken(request.obj.username, exclude_user_id=me["id"]) or db.chat_username_taken(
            request.obj.username
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USERNAME_OCCUPIED",
            }
        return {"_": "boolTrue"}

    @pilt.on_message("account.updateUsername")
    async def update_username(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        err = username_format_error(request.obj.username)
        if err:
            return err

        if db.username_taken(request.obj.username, exclude_user_id=me["id"]) or db.chat_username_taken(
            request.obj.username
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USERNAME_OCCUPIED",
            }

        me = db.set_username(me["id"], request.obj.username)
        await notify_profile_changed(client, me)
        return TL.from_dict(to_tl_user(me, self_flag=True))

    @pilt.on_message("langpack.getLangPack")
    async def get_lang_pack(client: Client, request: CoreMessage, session_id: int):
        # the full pack == the difference since version 0 (same language
        # files as langpack.getDifference/getLanguage, see profile_db.py)
        return profile_mod.lang_difference(
            request.obj.lang_pack or "", request.obj.lang_code or "", 0
        )

    @pilt.on_message("langpack.getStrings")
    async def get_strings(client: Client, request: CoreMessage, session_id: int):
        lang = profile_mod.pdb.load_language(request.obj.lang_pack or "", request.obj.lang_code or "")
        strings = (lang or {}).get("strings", {})
        out = []
        for key in request.obj.keys:
            if key in strings:
                out.append(profile_mod.lang_string_tl(key, strings[key]))
            else:
                out.append(TL.from_dict({"_": "langPackStringDeleted", "key": key}))
        return {"_": "vector", "data": out}

    @pilt.on_message("channels.getAdminedPublicChannels")
    async def get_admined_public_channels(
        client: Client, request: CoreMessage, session_id: int
    ):
        me = current_user(client)
        if me is None:
            return {"_": "messages.chats", "chats": []}

        chats = db.get_admined_public_channels(me["id"])
        if getattr(request.obj, "for_personal", False):
            # channels that can be put on the profile: broadcast channels only
            chats = [c for c in chats if c["kind"] == "broadcast"]
        return {
            "_": "messages.chats",
            "chats": [TL.from_dict(to_tl_channel(c, me["id"])) for c in chats],
        }

    @pilt.on_message("channels.getLeftChannels")
    async def get_left_channels(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        # channels the user left (recorded by leaveChannel / banned-and-removed
        # members are not included), most recently left first, 100 per page
        chats = chdb.get_left_channels(me["id"])
        offset = max(0, int(request.obj.offset or 0))
        page = chats[offset:offset + 100]
        tl = [TL.from_dict(to_tl_channel(c, me["id"])) for c in page]
        if len(chats) > offset + len(page) or offset:
            return {"_": "messages.chatsSlice", "count": len(chats), "chats": tl}
        return {"_": "messages.chats", "chats": tl}

    @pilt.on_message("channels.createChannel")
    async def create_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        if premium_mod.channels_full(me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNELS_TOO_MUCH"}
        megagroup = bool(getattr(request.obj, "megagroup", False))
        chat = db.create_channel(me["id"], request.obj.title, request.obj.about or "", megagroup=megagroup)
        # primary invite link, like real Telegram (clients read it right after creation)
        db.get_or_create_permanent_invite(chat["id"], me["id"])
        service = db.add_chat_service_message(
            me["id"], chat["id"], "channel_create", {"title": request.obj.title}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids([me["id"]], me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.joinChannel")
    async def join_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        if db.is_chat_member(chat["id"], me["id"]):
            updates = await sync_updates(client, 
                [], [], [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time())
            )
            return TL.from_dict(updates)

        if chdb.is_kicked(chat["id"], me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_BANNED_IN_CHANNEL"}
        if premium_mod.channels_full(me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNELS_TOO_MUCH"}
        if chat.get("join_request"):
            # approval needed: park the request (messages.hideChatJoinRequest)
            if chdb.add_join_request(chat["id"], me["id"]):
                await channels_mod.notify_pending_requests(client, chat)
                _wv = await channels_mod.guard_submit(client, chat, me, wait_web_view=(client.layer or 0) >= 227)
                if _wv:
                    return _wv
            return {"_": "rpc_error", "error_code": 400, "error_message": "INVITE_REQUEST_SENT"}

        chat = db.add_chat_user(chat["id"], me["id"], me["id"])
        chdb.clear_left(me["id"], chat["id"])
        chdb.log_participant_join(chat["id"], me["id"])
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_add_user", {"users": [me["id"]]}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.leaveChannel")
    async def leave_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        if not db.is_chat_member(chat["id"], me["id"]):
            updates = await sync_updates(client, 
                [], [], [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time())
            )
            return TL.from_dict(updates)

        if chat["creator_id"] == me["id"]:
            # the owner leaves: ownership passes to the longest-serving admin
            # (else member) - see channels.getFutureCreatorAfterLeave
            heir = chdb.future_creator(chat["id"])
            if heir is not None:
                before = chdb.snapshot_participant(chat["id"], heir["id"])
                chat = chdb.transfer_ownership(chat["id"], heir["id"])
                chdb.log_participant_change(
                    chat["id"], me["id"], before, chdb.snapshot_participant(chat["id"], heir["id"]), "admin"
                )
        chat = db.remove_chat_user(chat["id"], me["id"])
        chdb.record_left(me["id"], chat["id"])
        chdb.log_participant_leave(chat["id"], me["id"])
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_delete_user", {"user_id": me["id"]}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids([*member_ids, me["id"]], me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.inviteToChannel")
    async def invite_to_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None or not db.is_chat_member(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if not can_invite_to(chat, me["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        invited_ids = []
        missing_invitees = []
        for inp in request.obj.users:
            u = resolve_input_user(inp, me)
            if u is None:
                uid = getattr(inp, "user_id", None)
                if uid is not None:
                    missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": uid}))
                continue
            if not db.is_chat_member(chat["id"], u["id"]):
                if not db.can_invite_user(me["id"], u["id"]):      # "Who can add me to groups"
                    missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": u["id"]}))
                    continue
                if premium_mod.channels_full(u["id"]):      # invitee is at the joined-channels cap
                    missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": u["id"]}))
                    continue
                db.add_chat_user(chat["id"], u["id"], me["id"])
                chdb.clear_left(u["id"], chat["id"])
                chdb.log_participant_invite(chat["id"], me["id"], u["id"])
                invited_ids.append(u["id"])

        if invited_ids:
            service = db.add_chat_service_message(
                me["id"], chat["id"], "chat_add_user", {"users": invited_ids}
            )
            service_row = db.get_chat_history(chat["id"], limit=1)[0]
            pts = db.bump_chat_pts(chat["id"])
            update_list = [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ]
            date = service["date"]
        else:
            update_list = []
            date = int(time.time())

        chat = db.get_chat(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        updates = await sync_updates(client, 
            update_list,
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            date,
        )
        return {
            "_": "messages.invitedUsers",
            "updates": TL.from_dict(updates),
            "missing_invitees": missing_invitees,
        }

    @pilt.on_message("channels.editTitle")
    async def edit_channel_title(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        old_title = chat["title"]
        chat = db.edit_chat_title(chat["id"], request.obj.title)
        chdb.log_info_change(chat["id"], me["id"], "ChangeTitle", old_title, request.obj.title)
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_edit_title", {"title": request.obj.title}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.editPhoto")
    async def edit_channel_photo(client: Client, request: CoreMessage, session_id: int):
        import random

        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        old_photo = (chat.get("photo_id"), len(chat.get("photo") or b""))
        action_data = apply_input_chat_photo(chat, request.obj.photo, me)
        if action_data is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_FILE_MISSING",
            }
        chat = db.get_chat(chat["id"])
        chdb.log_event(
            chat["id"], me["id"], "info", "ChangePhoto",
            {"prev": old_photo[0], "prev_size": old_photo[1],
             "new": action_data.get("photo_id"), "new_size": action_data.get("size", 0)},
        )
        service = db.add_chat_service_message(me["id"], chat["id"], "chat_edit_photo", action_data)
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.editAdmin")
    async def edit_channel_admin(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        target = resolve_input_user(request.obj.user_id, me)
        if target is None or not db.is_chat_member(chat["id"], target["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_NOT_PARTICIPANT",
            }
        if target["id"] == chat["creator_id"]:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        # Full ChatAdminRights matrix, not just an is-admin/is-not flag -
        # every individual permission the client sent is preserved and
        # shown back verbatim (channelParticipantAdmin.admin_rights),
        # instead of every admin silently getting every permission
        # regardless of what was actually granted.
        rights_tl = request.obj.admin_rights
        rights = (
            {f: bool(getattr(rights_tl, f, False)) for f in db.ADMIN_RIGHT_FIELDS}
            if rights_tl is not None
            else None
        )
        has_any_right = rights is not None and any(rights.values())
        # Only the creator can hand out add_admins ("add new admins") -
        # mirrors real Telegram, which reserves that one permission for
        # the channel owner even among full admins.
        if has_any_right and rights.get("add_admins") and chat["creator_id"] != me["id"]:
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        old_row = next(
            (p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"]),
            {"user_id": target["id"], "is_creator": False, "is_admin": False,
             "inviter_id": me["id"], "date": int(time.time())},
        )
        prev_participant = to_tl_channel_participant(old_row, me["id"])
        # Layer 223 made `rank` optional (flags.0?string): flag not set means
        # "leave the rank unchanged". Layer 222 clients always send a string
        # (empty = no rank), which keeps its old meaning.
        rank_raw = getattr(request.obj, "rank", None)
        if rank_raw is not None:
            rank_error = validate_rank(rank_raw)
            if rank_error is not None:
                return rank_error
        snap_before = chdb.snapshot_participant(chat["id"], target["id"])
        db.set_participant_admin_rights(
            chat["id"], target["id"], rights if has_any_right else None,
            rank=db.KEEP_RANK if rank_raw is None else (rank_raw or None),
        )
        chdb.log_participant_change(
            chat["id"], me["id"], snap_before, chdb.snapshot_participant(chat["id"], target["id"]), "admin"
        )
        chat = db.get_chat(chat["id"])
        new_row = next(p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"])
        new_participant = to_tl_channel_participant(new_row, me["id"])

        updates = await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateChannelParticipant",
                        "channel_id": chat["id"],
                        "date": int(time.time()),
                        "actor_id": me["id"],
                        "user_id": target["id"],
                        "prev_participant": TL.from_dict(prev_participant),
                        "new_participant": TL.from_dict(new_participant),
                        "qts": db.bump_global_qts(),
                    }
                ),
            ],
            users_tl_for_ids([target["id"], me["id"]], me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.editBanned")
    async def edit_channel_banned(client: Client, request: CoreMessage, session_id: int):
        # Restrict/kick/unban a member of a channel or supergroup ("Remove from group", "Restrict" and the
        # per-permission toggles in a member's admin sheet).
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        target = resolve_input_peer_user(request.obj.participant, me)
        if target is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_ID_INVALID",
            }
        if target["id"] == chat["creator_id"]:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        was_member = db.is_chat_member(chat["id"], target["id"])
        old_row = next(
            (p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"]),
            None,
        )
        old_ban = db.get_chat_ban(chat["id"], target["id"])
        # a restricted member is a channelParticipantBanned(left=False), so a
        # ban wins over plain membership
        if old_ban is not None:
            prev_participant = to_tl_banned_participant(old_ban, me["id"])
        elif old_row is not None:
            prev_participant = to_tl_channel_participant(old_row, me["id"])
        else:
            prev_participant = {
                "_": "channelParticipant", "user_id": target["id"], "date": int(time.time()),
                "subscription_until_date": None,
            }

        rights_tl = request.obj.banned_rights
        rights = chat_banned_rights_dict(rights_tl) if rights_tl is not None else {}
        until_date = getattr(rights_tl, "until_date", 0) if rights_tl is not None else 0

        snap_before = chdb.snapshot_participant(chat["id"], target["id"])
        if any(rights.values()):
            db.set_chat_ban(chat["id"], target["id"], rights, until_date, me["id"])
        else:
            # An all-False ChatBannedRights is how clients express "lift
            # every restriction" (unban / unrestrict).
            db.clear_chat_ban(chat["id"], target["id"])
            # Note: unbanning someone who'd been fully kicked (view_messages
            # was set) does NOT re-add them as a member, same as real
            # Telegram - they're just no longer blocked from rejoining.

        chat = db.get_chat(chat["id"])
        chdb.log_participant_change(
            chat["id"], me["id"], snap_before, chdb.snapshot_participant(chat["id"], target["id"]), "ban"
        )
        new_ban = db.get_chat_ban(chat["id"], target["id"])
        new_row = next((p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"]), None)
        if new_ban is not None:
            new_participant = to_tl_banned_participant(new_ban, me["id"])
        elif new_row is not None:
            new_participant = to_tl_channel_participant(new_row, me["id"])
        else:
            new_participant = {"_": "channelParticipantLeft", "peer": TL.from_dict({"_": "peerUser", "user_id": target["id"]})}

        updates = await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateChannelParticipant",
                        "channel_id": chat["id"],
                        "date": int(time.time()),
                        "actor_id": me["id"],
                        "user_id": target["id"],
                        "prev_participant": TL.from_dict(prev_participant),
                        "new_participant": TL.from_dict(new_participant),
                        "qts": db.bump_global_qts(),
                    }
                ),
            ],
            users_tl_for_ids([target["id"], me["id"]], me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.checkUsername")
    async def check_channel_username(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        err = username_format_error(request.obj.username)
        if err:
            return err

        chat = resolve_input_channel(request.obj.channel, me)
        exclude_id = chat["id"] if chat is not None else None
        if db.username_taken(request.obj.username) or db.chat_username_taken(
            request.obj.username, exclude_chat_id=exclude_id
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USERNAME_OCCUPIED",
            }
        return {"_": "boolTrue"}

    @pilt.on_message("channels.updateUsername")
    async def update_channel_username(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        err = username_format_error(request.obj.username)
        if err:
            return err

        if request.obj.username and (
            db.username_taken(request.obj.username)
            or db.chat_username_taken(request.obj.username, exclude_chat_id=chat["id"])
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USERNAME_OCCUPIED",
            }

        if request.obj.username and not chat.get("username") and premium_mod.public_full(me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNELS_ADMIN_PUBLIC_TOO_MUCH"}
        before = chat
        db.set_chat_username(chat["id"], request.obj.username or None)
        chdb.on_editable_username_changed(chat["id"], request.obj.username or None)
        after = db.get_chat(chat["id"])
        if chdb.active_usernames(before) != chdb.active_usernames(after):
            chdb.log_info_change(chat["id"], me["id"], "ChangeUsername",
                                 before.get("username") or "", after.get("username") or "")
        return {"_": "boolTrue"}

    @pilt.on_message("channels.getChannels")
    async def get_channels(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chats = []
        for inp in request.obj.id:
            chat = resolve_input_channel(inp, me)
            if chat is not None:
                chats.append(TL.from_dict(to_tl_channel(chat, me["id"])))
        return {"_": "messages.chats", "chats": chats}

    @pilt.on_message("channels.getFullChannel")
    async def get_full_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        notify_settings = account_ext_mod.notify_tl(me["id"], "peer", "chat", chat["id"])
        full_channel = TL.from_dict(to_tl_channel_full(chat, me["id"], notify_settings))

        return {
            "_": "messages.chatFull",
            "full_chat": full_channel,
            "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
            "users": users_tl_for_ids(member_ids, me),
        }

    @pilt.on_message("channels.getParticipants")
    async def get_channel_participants(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        if chat.get("participants_hidden") and not chdb.can(chat, me["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        rows = db.get_chat_participants(chat["id"])
        filt = request.obj.filter
        if filt is not None and filt._ == "channelParticipantsAdmins":
            rows = [p for p in rows if p["is_creator"] or p["is_admin"]]

        if filt is not None and filt._ in ("channelParticipantsBanned", "channelParticipantsKicked"):
            # These two list *banned/restricted* users, tracked separately from chat_participants (a fully-banned
            # user isn't a member any more).
            bans = db.get_banned_participants(chat["id"])
            offset = request.obj.offset or 0
            limit = request.obj.limit or 100
            page = bans[offset:offset + limit]
            return {
                "_": "channels.channelParticipants",
                "count": len(bans),
                "participants": [TL.from_dict(to_tl_banned_participant(b, me["id"])) for b in page],
                "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
                "users": users_tl_for_ids((b["user_id"] for b in page), me),
            }

        offset = request.obj.offset or 0
        limit = request.obj.limit or 100
        page = rows[offset:offset + limit]

        return {
            "_": "channels.channelParticipants",
            "count": len(rows),
            "participants": [TL.from_dict(to_tl_channel_participant(p, me["id"])) for p in page],
            "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
            "users": users_tl_for_ids((p["user_id"] for p in page), me),
        }

    @pilt.on_message("channels.getParticipant")
    async def get_channel_participant(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        target = resolve_input_peer_user(request.obj.participant, me)
        if target is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_ID_INVALID",
            }

        # restricted members are reported as channelParticipantBanned even
        # while they are still in the channel
        early_ban = db.get_chat_ban(chat["id"], target["id"])
        if early_ban is not None:
            return {
                "_": "channels.channelParticipant",
                "participant": TL.from_dict(to_tl_banned_participant(early_ban, me["id"])),
                "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
                "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))],
            }
        row = next(
            (p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"]),
            None,
        )
        if row is None:
            ban = db.get_chat_ban(chat["id"], target["id"])
            if ban is not None:
                return {
                    "_": "channels.channelParticipant",
                    "participant": TL.from_dict(to_tl_banned_participant(ban, me["id"])),
                    "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
                    "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))],
                }
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_NOT_PARTICIPANT",
            }

        return {
            "_": "channels.channelParticipant",
            "participant": TL.from_dict(to_tl_channel_participant(row, me["id"])),
            "chats": [TL.from_dict(to_tl_channel(chat, me["id"]))],
            "users": [TL.from_dict(to_tl_user(target, self_flag=(target["id"] == me["id"]), viewer_id=me["id"]))],
        }

    @pilt.on_message("channels.deleteChannel")
    async def delete_channel(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if chat["creator_id"] != me["id"]:
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        users = users_tl_for_ids(member_ids, me)
        channel_id = chat["id"]
        ch_title = chat.get("title") or ""
        ch_hash = chat.get("access_hash") or 0
        ch_mega = chat.get("kind") == "megagroup"
        db.delete_chat(chat["id"])

        # Best-effort notice to every other member's other devices that
        # this channel is gone - there's no dedicated "channel deleted"
        # update in the schema, but a plain updateChannel(channel_id)
        # prompts a well-behaved client to refresh that peer, discover it
        # now 400s with CHANNEL_INVALID, and drop it locally instead of
        # only finding out the next time it happens to reopen the app.
        updates = await sync_updates(
            client,
            [TL.from_dict({"_": "updateChannel", "channel_id": channel_id})],
            users,
            [TL.from_dict({"_": "channelForbidden", "id": channel_id, "access_hash": ch_hash,
                           "title": ch_title, "megagroup": ch_mega, "broadcast": not ch_mega})],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.readHistory")
    async def channel_read_history(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is not None and monoforum_mod.is_monoforum(chat):
            # direct-messages companion has no participant rows
            if not monoforum_mod.can_see(chat, me["id"]):
                return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_INVALID"}
            if not monoforum_mod.is_admin(chat, me["id"]):
                latest = monoforum_mod.thread_rows(chat, me["id"], limit=1)
                monoforum_mod.mark_user_read(
                    chat["id"], me["id"], request.obj.max_id or (latest[0]["id"] if latest else 0)
                )
            return {"_": "boolTrue"}
        if chat is None or not db.is_chat_member(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }

        latest = db.get_chat_history(chat["id"], limit=1)
        top_id = latest[0]["id"] if latest else 0
        effective_max = request.obj.max_id or top_id

        before = db.get_unread_count(me["id"], "chat", chat["id"])
        db.mark_history_read(me["id"], "chat", chat["id"], effective_max)
        after = db.get_unread_count(me["id"], "chat", chat["id"])

        if before != after:
            update = TL.from_dict(
                {
                    "_": "updateReadChannelInbox",
                    "channel_id": chat["id"],
                    "max_id": effective_max,
                    "still_unread_count": after,
                    "pts": chat["pts"],
                }
            )
            envelope = TL.from_dict(build_updates([update], [], [], int(time.time())))
            await client.server.push_to_users({me["id"]}, envelope, exclude_client=client)

        return {"_": "boolTrue"}

    @pilt.on_message("channels.toggleSignatures")
    async def toggle_signatures(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None or not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        # schema: flags.0 signatures_enabled, flags.1 profiles_enabled (profiles only make sense with signatures)
        sig = bool(getattr(request.obj, "signatures_enabled", False))
        prof = bool(getattr(request.obj, "profiles_enabled", False)) and sig
        old = chat
        chat = db.set_chat_flags(chat["id"], signatures_enabled=int(sig), signature_profiles_enabled=int(prof))
        if bool(old.get("signatures_enabled")) != sig:
            chdb.log_event(chat["id"], me["id"], "settings", "ToggleSignatures", {"new": sig})
        if bool(old.get("signature_profiles_enabled")) != prof:
            chdb.log_event(chat["id"], me["id"], "settings", "ToggleSignatureProfiles", {"new": prof})
        updates = await sync_updates(
            client, [], [], [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time())
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.toggleForum")
    async def toggle_forum(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None or not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        chat = db.set_chat_flags(chat["id"], forum=1 if request.obj.enabled else 0)
        chdb.log_event(chat["id"], me["id"], "forums", "ToggleForum", {"new": bool(request.obj.enabled)})
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        updates = await sync_updates(
            client, [], users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.togglePreHistoryHidden")
    async def toggle_prehistory_hidden(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None or not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        chat = db.set_chat_flags(chat["id"], hidden_prehistory=1 if request.obj.enabled else 0)
        chdb.log_event(chat["id"], me["id"], "settings", "TogglePreHistoryHidden", {"new": bool(request.obj.enabled)})
        updates = await sync_updates(
            client, [], [], [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time())
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.toggleSlowMode")
    async def toggle_slow_mode(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None or not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        old_slowmode = chat.get("slowmode_seconds") or 0
        chat = db.set_chat_flags(chat["id"], slowmode_seconds=int(request.obj.seconds or 0))
        chdb.log_event(chat["id"], me["id"], "settings", "ToggleSlowMode",
                       {"prev": old_slowmode, "new": int(request.obj.seconds or 0)})
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        updates = await sync_updates(
            client, [], users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))], int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("channels.convertToGigagroup")
    async def convert_to_gigagroup(client: Client, request: CoreMessage, session_id: int):
        # Turns a megagroup (supergroup) into a "broadcast group" - only
        # admins can post from here on, but (unlike a real broadcast
        # channel) posts still show as normal member messages, not
        # channel posts, and the member cap is effectively unlimited.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHANNEL_INVALID",
            }
        if chat["kind"] != "megagroup":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_NOT_MODIFIED",
            }
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        chat = db.convert_to_gigagroup(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        updates = await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateChatDefaultBannedRights",
                        "peer": TL.from_dict(peer_dict_for_chat(chat)),
                        "default_banned_rights": chat_banned_rights_tl(chat["default_banned_rights"], 0),
                        "version": chat["version"],
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(chat, me["id"]))],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("updates.getChannelDifference")
    async def get_channel_difference(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        if (request.obj.pts or 0) < 0:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PERSISTENT_TIMESTAMP_INVALID"}
        if request.obj.channel is None or request.obj.channel._ != "inputChannel":
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_INVALID"}
        chat = resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_INVALID"}
        # A private channel's history is for its members only (a public one
        # can be followed without joining, like on real Telegram).
        _mono_ok = monoforum_mod.is_monoforum(chat) and monoforum_mod.can_see(chat, me["id"])
        if not _mono_ok and not chat.get("username") and not any(
            p["user_id"] == me["id"] for p in db.get_chat_participants(chat["id"])
        ):
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_PRIVATE"}

        current_pts = chat["pts"]
        client_pts = request.obj.pts or 0
        if client_pts >= current_pts:
            return {
                "_": "updates.channelDifferenceEmpty",
                "final": True,
                "pts": current_pts,
                "timeout": None,
            }

        # Exact replay from the per-channel pts journal (db.channel_pts_events,
        # filled by db.journal_channel_updates from everything the server sends):
        # every new / edited message, deletion and pin between the client's pts
        # and now, in order, paged by `limit` (final=False -> client asks again).
        # A gap (event never journaled, client pts not on an event boundary,
        # forum/monoforum views) falls through to the snapshot below.
        if not _mono_ok:
            _events = db.get_channel_pts_events(chat["id"], client_pts)
            _expect, _chain = client_pts, bool(_events)
            for _ev in _events:
                if _ev["pts"] - _ev["pts_count"] != _expect or _ev["payload"] is None:
                    _chain = False
                    break
                _expect = _ev["pts"]
            if _chain and _expect == current_pts:
                _limit = max(1, min(request.obj.limit or 100, 500))
                _taken = _events[:_limit]
                _final = len(_taken) == len(_events)
                _new_msgs, _other, _uids = [], [], {me["id"]}
                for _ev in _taken:
                    if _ev["kind"] in ("new", "edit"):
                        _row = db.get_message(_ev["message_id"]) if _ev["message_id"] else None
                        if _row is None:
                            continue  # gone since; its deletion event replays too
                        _tlm = row_to_tl_message(_row, me["id"])
                        _uids.add(_row.get("from_user_id"))
                        if _ev["kind"] == "new":
                            _new_msgs.append(_tlm)
                        else:
                            _other.append(TL.from_dict({
                                "_": "updateEditChannelMessage", "message": _tlm,
                                "pts": _ev["pts"], "pts_count": _ev["pts_count"]}))
                    else:
                        try:
                            _other.append(TL.decode(BytesIO(_ev["payload"])))
                        except Exception:
                            logger.warning("getChannelDifference: undecodable event pts={}", _ev["pts"])
                _uids.update(p["user_id"] for p in db.get_chat_participants(chat["id"])[:300])
                _uids.discard(None)
                return {
                    "_": "updates.channelDifference",
                    "final": _final,
                    "pts": _taken[-1]["pts"],
                    "timeout": None,
                    "new_messages": _new_msgs,
                    "other_updates": _other,
                    "chats": discussion_mod.with_referenced_channels(
                        [TL.from_dict(to_tl_channel(chat, me["id"]))], _new_msgs, me["id"]
                    ),
                    "users": users_tl_for_ids(sorted(_uids), me),
                }

        # Our pts is a simple per-channel event counter, not tied 1:1 to
        # message ids the way real Telegram's is - so rather than try to
        # slice "messages since pts N" precisely, just hand back recent
        # history. Good enough for a client to catch up and re-sync.
        diff_limit = max(1, min(request.obj.limit or 100, 500))
        if _mono_ok and not monoforum_mod.is_admin(chat, me["id"]):
            rows = monoforum_mod.thread_rows(chat, me["id"], limit=diff_limit)
            member_ids = list({me["id"], *(r["from_user_id"] for r in rows)})
        else:
            rows = db.get_chat_history(chat["id"], limit=diff_limit)
            member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
            if _mono_ok:
                member_ids = list({me["id"], *member_ids, *(r["from_user_id"] for r in rows)})

        # A message deleted between client_pts and now is simply absent from `rows` above (it's a hard delete)
        # - `new_messages` only ever tells the client what to add, never what to remove, so a client that
        # already cached the message would keep showing it forever. Replay it explicitly, as
        # updates.getDifference does - see get_deleted_message_events.
        other_updates = []
        deleted_ids = [
            ev["message_id"]
            for ev in db.get_deleted_message_events(
                me["id"], client_pts, current_pts, channel_id=chat["id"]
            )
        ]
        if deleted_ids:
            other_updates.append(
                TL.from_dict(
                    {
                        "_": "updateDeleteChannelMessages",
                        "channel_id": chat["id"],
                        "messages": deleted_ids,
                        "pts": current_pts,
                        "pts_count": 0,
                    }
                )
            )

        _diff_messages = [row_to_tl_message(r, me["id"]) for r in rows]
        return {
            "_": "updates.channelDifference",
            "final": True,
            "pts": current_pts,
            "timeout": None,
            "new_messages": _diff_messages,
            "other_updates": other_updates,
            "chats": discussion_mod.with_referenced_channels(
                [TL.from_dict(to_tl_channel(chat, me["id"]))], _diff_messages, me["id"]
            ),
            "users": users_tl_for_ids(member_ids, me),
        }

    # --- basic group chats ------------------------------------------------

    @pilt.on_message("messages.createChat")
    async def create_chat(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        member_ids: list[int] = []
        missing_invitees = []
        for inp in request.obj.users:
            u = resolve_input_user(inp, me)
            if u is None:
                uid = getattr(inp, "user_id", None)
                if uid is not None:
                    missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": uid}))
                continue
            if u["id"] != me["id"] and u["id"] not in member_ids:
                if not db.can_invite_user(me["id"], u["id"]):      # "Who can add me to groups"
                    missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": u["id"]}))
                    continue
                member_ids.append(u["id"])

        chat = db.create_chat(me["id"], request.obj.title, member_ids)
        all_ids = [me["id"], *member_ids]
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_create", {"title": request.obj.title, "users": all_ids}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": service["id"],
                        "pts_count": 1,
                    }
                ),
                TL.from_dict(
                    {
                        "_": "updateChatParticipants",
                        "participants": TL.from_dict(to_tl_chat_participants(chat["id"], chat["version"])),
                    }
                ),
            ],
            users_tl_for_ids(all_ids, me),
            [TL.from_dict(to_tl_chat(chat, me["id"]))],
            service["date"],
        )

        return {
            "_": "messages.invitedUsers",
            "updates": TL.from_dict(updates),
            "missing_invitees": missing_invitees,
        }

    @pilt.on_message("messages.addChatUser")
    async def add_chat_user(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if (
            chat is None or chat["kind"] in ("megagroup", "broadcast")
            or not db.is_chat_member(chat["id"], me["id"]) or chat.get("migrated_to_id")
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }
        if not can_invite_to(chat, me["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        target = resolve_input_user(request.obj.user_id, me)
        missing_invitees = []
        if target is None:
            uid = getattr(request.obj.user_id, "user_id", None)
            if uid is not None:
                missing_invitees.append(TL.from_dict({"_": "missingInvitee", "user_id": uid}))
            chat = db.get_chat(chat["id"])
        elif db.is_chat_member(chat["id"], target["id"]):
            chat = db.get_chat(chat["id"])
        elif not db.can_invite_user(me["id"], target["id"]):
            return {"_": "rpc_error", "error_code": 403, "error_message": "USER_PRIVACY_RESTRICTED"}
        else:
            chat = db.add_chat_user(chat["id"], target["id"], me["id"])
            service = db.add_chat_service_message(
                me["id"], chat["id"], "chat_add_user", {"users": [target["id"]]}
            )
            service_row = db.get_chat_history(chat["id"], limit=1)[0]
            update_list = [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": service["id"],
                        "pts_count": 1,
                    }
                ),
                TL.from_dict(
                    {
                        "_": "updateChatParticipants",
                        "participants": TL.from_dict(to_tl_chat_participants(chat["id"], chat["version"])),
                    }
                ),
            ]
            member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
            updates = await sync_updates(client, 
                update_list,
                users_tl_for_ids(member_ids, me),
                [TL.from_dict(to_tl_chat(chat, me["id"]))],
                service["date"],
            )
            return {
                "_": "messages.invitedUsers",
                "updates": TL.from_dict(updates),
                "missing_invitees": missing_invitees,
            }

        updates = await sync_updates(client, [], [], [TL.from_dict(to_tl_chat(chat, me["id"]))], int(time.time()))
        return {
            "_": "messages.invitedUsers",
            "updates": TL.from_dict(updates),
            "missing_invitees": missing_invitees,
        }

    @pilt.on_message("messages.deleteChatUser")
    async def delete_chat_user(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if (
            chat is None or chat["kind"] in ("megagroup", "broadcast")
            or not db.is_chat_member(chat["id"], me["id"])
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }

        target = resolve_input_user(request.obj.user_id, me)
        if target is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_ID_INVALID",
            }
        if not db.is_chat_member(chat["id"], target["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_NOT_PARTICIPANT"}
        if target["id"] != me["id"]:
            # only the creator / an admin may remove somebody else; nobody removes the creator;
            # admins can't remove other admins (only the creator can)
            if target["id"] == chat["creator_id"] or not db.is_chat_admin(chat["id"], me["id"]):
                return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}
            if db.is_chat_admin(chat["id"], target["id"]) and chat["creator_id"] != me["id"]:
                return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        chat = db.remove_chat_user(chat["id"], target["id"])
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_delete_user", {"user_id": target["id"]}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": service["id"],
                        "pts_count": 1,
                    }
                ),
                TL.from_dict(
                    {
                        "_": "updateChatParticipants",
                        "participants": TL.from_dict(to_tl_chat_participants(chat["id"], chat["version"])),
                    }
                ),
            ],
            users_tl_for_ids([*member_ids, target["id"]], me),
            [TL.from_dict(to_tl_chat(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.deleteChat")
    async def delete_chat_basic(client: Client, request: CoreMessage, session_id: int):
        # Basic groups (kind="group") have no equivalent of
        # channels.deleteChannel - clients call messages.deleteChat to drop
        # a basic group out of their own dialog list.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if (
            chat is None
            or chat["kind"] in ("megagroup", "broadcast")
            or (not db.is_chat_member(chat["id"], me["id"]) and chat["creator_id"] != me["id"])
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }

        # the client first leaves (deleteChatUser) and then calls deleteChat, so the creator
        # may already be gone from chat_participants here - still delete the group for all
        if chat["creator_id"] == me["id"] and chat["kind"] == "group":
            # "Delete group for all members": the owner's deleteChat removes the group
            # for everybody (others' deleteChat only drops their own membership).
            return await _delete_group_for_all(client, me, chat)
        db.remove_chat_user(chat["id"], me["id"])
        return {"_": "boolTrue"}

    async def _delete_group_for_all(client, me, chat):
        chat_id = chat["id"]
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat_id)]
        users = users_tl_for_ids(member_ids, me)
        title = chat.get("title") or ""
        db.delete_chat(chat_id)
        forbidden = TL.from_dict({"_": "chatForbidden", "id": chat_id, "title": title})
        await sync_updates(
            client,
            [TL.from_dict({"_": "updateChat", "chat_id": chat_id})],
            users, [forbidden], int(time.time()),
        )
        return {"_": "boolTrue"}

    @pilt.on_message("messages.deleteHistory")
    async def delete_history(client: Client, request: CoreMessage, session_id: int):
        # Android calls this (not messages.deleteChat/deleteChatUser, which are for leaving a group) for a plain
        # swipe-to-delete on the chat list.
        #
        # `messages` is one shared row per message (not one copy per
        # recipient), so we can't just DELETE rows here without also
        # wiping the conversation for every other participant. Instead we
        # record a per-viewer "cleared up to" watermark (dialog_state) and
        # filter on it in get_dialogs/get_user_chats - same end result for
        # the caller (chat drops out of their own list, permanently, until
        # new activity happens - which matches real Telegram) without
        # touching anyone else's copy.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        kind, target = resolved

        if (
            kind == "chat" and target["kind"] == "group" and getattr(request.obj, "revoke", False)
            and target["creator_id"] == me["id"] and db.is_chat_member(target["id"], me["id"])
        ):
            await _delete_group_for_all(client, me, target)
            return {"_": "messages.affectedHistory", "pts": db.get_user_pts(me["id"]), "pts_count": 0, "offset": 0}

        up_to_id = request.obj.max_id if request.obj.max_id > 0 else db.get_max_message_id()
        db.clear_dialog_history(me["id"], kind, target["id"], up_to_id)

        return {
            "_": "messages.affectedHistory",
            "pts": db.get_user_pts(me["id"]),
            "pts_count": 0,
            "offset": 0,
        }

    @pilt.on_message("messages.deleteMessages")
    async def delete_messages(client: Client, request: CoreMessage, session_id: int):
        # See db.delete_messages for how this differs from deleteHistory (a per-viewer watermark, since
        # `messages` is a shared row) - an explicit per-id delete removes
        # the row for real.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        deleted_rows = db.delete_messages(me["id"], list(request.obj.id or []))
        deleted_ids = [row["id"] for row in deleted_rows]
        if not deleted_ids:
            return {"_": "messages.affectedMessages", "pts": db.get_user_pts(me["id"]), "pts_count": 0}

        # updateDeleteMessages carries no peer/chat of its own - work out
        # everyone who could have had any of these messages (every private
        # chat partner, every member of every basic group/channel a
        # deleted message belonged to) and push the same id list to them.
        affected_user_ids: set[int] = set()
        for row in deleted_rows:
            if row["to_chat_id"] is not None:
                chat = db.get_chat(row["to_chat_id"])
                if chat is not None:
                    affected_user_ids.update(p["user_id"] for p in db.get_chat_participants(chat["id"]))
            else:
                affected_user_ids.add(row["from_user_id"])
                if row["to_user_id"] is not None:
                    affected_user_ids.add(row["to_user_id"])
        affected_user_ids.discard(me["id"])

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateDeleteMessages",
                        "messages": deleted_ids,
                        "pts": me["id"],  # placeholder - sync_updates allocates the real per-recipient pts
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(list(affected_user_ids), me),
            [],
            int(time.time()),
        )
        my_pts = updates["updates"][0].pts if updates.get("updates") else db.get_user_pts(me["id"])
        return {"_": "messages.affectedMessages", "pts": my_pts, "pts_count": 1}

    @pilt.on_message("channels.deleteMessages")
    async def delete_channel_messages(client: Client, request: CoreMessage, session_id: int):
        # Like messages.deleteMessages above, but for channel/supergroup messages, which live in their own pts
        # space (see to_tl_channel_full's `pts`) and need updateDeleteChannelMessages (channel-scoped) instead
        # of the common-box updateDeleteMessages.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        channel = resolve_input_channel(request.obj.channel, me)
        if channel is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_INVALID"}

        requested_ids = list(request.obj.id or [])
        # Only ever touch messages that actually belong to this channel -
        # a client passing an id from some other chat should not be able
        # to reach across and delete it via the wrong RPC.
        own_ids = [
            mid for mid in requested_ids
            if (row := db.get_message(mid)) is not None and row["to_chat_id"] == channel["id"]
        ]
        deleted_rows = db.delete_messages(me["id"], own_ids)
        chdb.log_deleted_messages(
            channel["id"], me["id"], [r for r in deleted_rows if r["from_user_id"] != me["id"]]
        )
        deleted_ids = [row["id"] for row in deleted_rows]
        if not deleted_ids:
            return {"_": "messages.affectedMessages", "pts": channel.get("pts", 1), "pts_count": 0}

        pts = db.bump_chat_pts(channel["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(channel["id"])]
        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateDeleteChannelMessages",
                        "channel_id": channel["id"],
                        "messages": deleted_ids,
                        "pts": pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_channel(channel, me["id"]))],
            int(time.time()),
        )
        if channel["kind"] == "broadcast":
            await discussion_mod.purge_copies(client, deleted_ids)
        return {"_": "messages.affectedMessages", "pts": pts, "pts_count": 1}

    @pilt.on_message("messages.editChatTitle")
    async def edit_chat_title(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if (
            chat is None or chat["kind"] in ("megagroup", "broadcast")
            or not db.is_chat_member(chat["id"], me["id"])
        ):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }
        if not db.is_chat_admin(chat["id"], me["id"]):
            _dbr = chat.get("default_banned_rights") or {}
            if "change_info" not in _dbr or _dbr.get("change_info"):
                return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        chat = db.edit_chat_title(chat["id"], request.obj.title)
        service = db.add_chat_service_message(
            me["id"], chat["id"], "chat_edit_title", {"title": request.obj.title}
        )
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": service["id"],
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_chat(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.editChatPhoto")
    async def edit_chat_photo(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if chat is None or not db.is_chat_member(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }

        action_data = apply_input_chat_photo(chat, request.obj.photo, me)
        if action_data is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PHOTO_FILE_MISSING",
            }
        chat = db.get_chat(chat["id"])
        service = db.add_chat_service_message(me["id"], chat["id"], "chat_edit_photo", action_data)
        service_row = db.get_chat_history(chat["id"], limit=1)[0]
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(client, 
            [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(service_row, me["id"]),
                        "pts": service["id"],
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_chat(chat, me["id"]))],
            service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.editChatAdmin")
    async def edit_chat_admin(client: Client, request: CoreMessage, session_id: int):
        # Basic (non-channel) group equivalent of channels.editAdmin ("make X an admin" in a plain group's member list).
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if chat is None or chat["kind"] in ("megagroup", "broadcast") or chat.get("migrated_to_id"):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }
        if chat["creator_id"] != me["id"]:
            # Real Telegram: only the creator can promote/demote admins in
            # a basic (non-upgraded) group.
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        target = resolve_input_user(request.obj.user_id, me)
        if target is None or not db.is_chat_member(chat["id"], target["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "USER_NOT_PARTICIPANT",
            }
        if target["id"] == chat["creator_id"]:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        # Basic (non-upgraded) groups only ever expose a plain is-admin
        # flag in the real API (unlike channels.editAdmin's full
        # ChatAdminRights) - but we still record every permission
        # internally when promoting, so a group later upgraded to a
        # supergroup (messages.migrateChat) would carry
        # sensible rights over, and so getFullChat's participant list can
        # show something better than a bare flag.
        db.set_participant_admin_rights(
            chat["id"], target["id"],
            {f: True for f in db.ADMIN_RIGHT_FIELDS} if request.obj.is_admin else None,
        )
        chat = db.get_chat(chat["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        # Promoting/demoting an admin in a basic group is announced to everyone, including the caller's own
        # other devices.
        await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateChatParticipantAdmin",
                        "chat_id": chat["id"],
                        "user_id": target["id"],
                        "is_admin": bool(request.obj.is_admin),
                        "version": chat["version"],
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_chat(chat, me["id"]))],
            int(time.time()),
        )
        return {"_": "boolTrue"}

    def validate_rank(rank: str) -> dict | None:
        """Tag (rank) rules from the layer 223 docs: max 16 chars, no emoji."""
        if len(rank) > 16:
            return {"_": "rpc_error", "error_code": 400, "error_message": "ADMIN_RANK_INVALID"}
        for ch in rank:
            cp = ord(ch)
            if (
                0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2300 <= cp <= 0x23FF
                or 0x2B00 <= cp <= 0x2BFF or cp in (0x200D, 0xFE0F, 0x20E3, 0x00A9, 0x00AE)
            ):
                return {"_": "rpc_error", "error_code": 400, "error_message": "ADMIN_RANK_EMOJI_NOT_ALLOWED"}
        return None

    @pilt.on_message("messages.editChatParticipantRank")
    async def edit_chat_participant_rank(client: Client, request: CoreMessage, session_id: int):
        # Layer 223 "member tags": edit the tag shown next to a member's name
        # in a basic group or supergroup. Admins with manage_ranks (and the
        # creator) may edit anyone's tag; everybody else only their own, and
        # only if neither the chat's default rights nor their personal
        # restrictions forbid edit_rank.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None or resolved[0] != "chat" or resolved[1]["kind"] == "broadcast":
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        chat = resolved[1]
        if not db.is_chat_member(chat["id"], me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_NOT_PARTICIPANT"}

        target = resolve_input_peer_user(request.obj.participant, me)
        if target is None or not db.is_chat_member(chat["id"], target["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "USER_NOT_PARTICIPANT"}

        rank = (request.obj.rank or "").strip()
        rank_error = validate_rank(rank)
        if rank_error is not None:
            return rank_error

        is_creator = chat["creator_id"] == me["id"]
        my_rights = db.get_participant_admin_rights(chat["id"], me["id"]) or {}
        can_manage_all = is_creator or bool(my_rights.get("manage_ranks"))
        if not can_manage_all:
            forbidden = {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}
            if target["id"] != me["id"]:
                return forbidden
            default_banned = chat.get("default_banned_rights") or {}
            my_ban = db.get_chat_ban(chat["id"], me["id"])
            if default_banned.get("edit_rank") or (my_ban is not None and my_ban["rights"].get("edit_rank")):
                return forbidden
        if target["id"] == chat["creator_id"] and not is_creator:
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        prev_row = next(p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"])
        db.set_participant_rank(chat["id"], target["id"], rank)
        if chat["kind"] == "megagroup":  # layer 225: "Recent actions" shows tag changes
            try:
                chdb.log_event(chat["id"], me["id"], "edit_rank", "ParticipantEditRank",
                                      {"target": target["id"], "prev": prev_row.get("rank") or "", "new": rank},
                                      search=rank)
            except Exception:
                logger.exception("admin log: edit rank")
        chat = db.get_chat(chat["id"])
        new_row = next(p for p in db.get_chat_participants(chat["id"]) if p["user_id"] == target["id"])

        if chat["kind"] == "group":
            update_list = [
                TL.from_dict(
                    {
                        "_": "updateChatParticipantRank",
                        "chat_id": chat["id"],
                        "user_id": target["id"],
                        "rank": rank,
                        "version": chat["version"],
                    }
                )
            ]
        else:
            # Supergroups: the tag travels in the participant object (since
            # layer 223 every channelParticipant* constructor can hold it,
            # not just the admin ones).
            update_list = [
                TL.from_dict(
                    {
                        "_": "updateChannelParticipant",
                        "channel_id": chat["id"],
                        "date": int(time.time()),
                        "actor_id": me["id"],
                        "user_id": target["id"],
                        "prev_participant": TL.from_dict(to_tl_channel_participant(prev_row, me["id"])),
                        "new_participant": TL.from_dict(to_tl_channel_participant(new_row, me["id"])),
                        "qts": db.bump_global_qts(),
                    }
                )
            ]

        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        updates = await sync_updates(
            client,
            update_list,
            users_tl_for_ids(member_ids if chat["kind"] == "group" else [target["id"], me["id"]], me),
            [TL.from_dict(chat_or_channel_tl(chat, me["id"]))],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.migrateChat")
    async def migrate_chat(client: Client, request: CoreMessage, session_id: int):
        # "Convert to supergroup". The official clients call this whenever an
        # action needs a supergroup - notably adding an admin to a basic group
        # (Android's setUserAdminRole/convertToMegaGroup), after which they
        # continue with channels.editAdmin on the NEW channel taken from the
        # `chats` of this answer.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        old = db.get_chat(request.obj.chat_id)
        if old is None or old["kind"] != "group" or not db.is_chat_member(old["id"], me["id"]):
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHAT_ID_INVALID"}
        if old.get("migrated_to_id"):
            # Already converted (e.g. a retry): hand back the existing supergroup.
            new = db.get_chat(old["migrated_to_id"])
            return TL.from_dict(
                build_updates(
                    [],
                    users_tl_for_ids([p["user_id"] for p in db.get_chat_participants(new["id"])], me),
                    [TL.from_dict(to_tl_chat(old, me["id"])), TL.from_dict(to_tl_channel(new, me["id"]))],
                    int(time.time()),
                )
            )
        if old["creator_id"] != me["id"]:
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_ADMIN_REQUIRED"}

        new = db.migrate_chat_to_megagroup(old["id"])
        if new is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "CHAT_ID_INVALID"}
        old = db.get_chat(old["id"])

        old_service = db.add_chat_service_message(me["id"], old["id"], "chat_migrate_to", {"channel_id": new["id"]})
        old_row = db.get_chat_history(old["id"], limit=1)[0]
        new_service = db.add_chat_service_message(
            me["id"], new["id"], "channel_migrate_from", {"title": new["title"], "chat_id": old["id"]}
        )
        new_row = db.get_chat_history(new["id"], limit=1)[0]
        new_pts = db.bump_chat_pts(new["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(new["id"])]

        updates = await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateNewMessage",
                        "message": row_to_tl_message(old_row, me["id"]),
                        "pts": old_service["id"],
                        "pts_count": 1,
                    }
                ),
                TL.from_dict({"_": "updateChannel", "channel_id": new["id"]}),
                TL.from_dict(
                    {
                        "_": "updateNewChannelMessage",
                        "message": row_to_tl_message(new_row, me["id"]),
                        "pts": new_pts,
                        "pts_count": 1,
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(to_tl_chat(old, me["id"])), TL.from_dict(to_tl_channel(new, me["id"]))],
            new_service["date"],
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.editChatAbout")
    async def edit_chat_about(client: Client, request: CoreMessage, session_id: int):
        # Shared by basic groups and channels/supergroups alike (single method keyed by InputPeer).
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None or resolved[0] != "chat":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        chat = resolved[1]
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        about = request.obj.about or ""
        if len(about) > 255:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "ABOUT_TOO_LONG",
            }
        old_about = chat.get("about") or ""
        db.set_chat_about(chat["id"], about)
        if chat["kind"] in ("megagroup", "broadcast") and old_about != about:
            chdb.log_info_change(chat["id"], me["id"], "ChangeAbout", old_about, about)
        return {"_": "boolTrue"}

    @pilt.on_message("messages.editChatDefaultBannedRights")
    async def edit_chat_default_banned_rights(client: Client, request: CoreMessage, session_id: int):
        # The restrictions applied to every non-admin member at once ("What can members of this group do" in
        # group/channel permissions). Shared by basic groups and channels/supergroups alike (single method
        # keyed by InputPeer), same as messages.editChatAbout above.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None or resolved[0] != "chat":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        chat = resolved[1]
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        rights_tl = request.obj.banned_rights
        if rights_tl is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_NOT_MODIFIED",
            }
        rights = chat_banned_rights_dict(rights_tl)
        old_rights = chat.get("default_banned_rights")
        chat = db.set_chat_default_banned_rights(chat["id"], rights)
        if chat["kind"] in ("megagroup", "broadcast"):
            chdb.log_event(chat["id"], me["id"], "settings", "DefaultBannedRights",
                           {"prev": old_rights or {}, "new": rights})
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

        updates = await sync_updates(
            client,
            [
                TL.from_dict(
                    {
                        "_": "updateChatDefaultBannedRights",
                        "peer": TL.from_dict(peer_dict_for_chat(chat)),
                        "default_banned_rights": chat_banned_rights_tl(rights, 0),
                        "version": chat["version"],
                    }
                ),
            ],
            users_tl_for_ids(member_ids, me),
            [TL.from_dict(chat_or_channel_tl(chat, me["id"]))],
            int(time.time()),
        )
        return TL.from_dict(updates)

    @pilt.on_message("messages.exportChatInvite")
    async def export_chat_invite(client: Client, request: CoreMessage, session_id: int):
        # Group/channel settings' "Invite Link". This project models a single reusable link per chat rather
        # than the full multi-link admin UI.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None or resolved[0] != "chat":
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "PEER_ID_INVALID",
            }
        chat = resolved[1]
        if chat["creator_id"] != me["id"] and not db.is_chat_admin(chat["id"], me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 403,
                "error_message": "CHAT_ADMIN_REQUIRED",
            }

        if any(getattr(request.obj, f, None) for f in
               ("legacy_revoke_permanent", "expire_date", "usage_limit", "request_needed", "title")):
            return mx.export_invite(chat, me, request.obj)

        invite = db.get_or_create_permanent_invite(chat["id"], me["id"])
        return {
            "_": "chatInviteExported",
            "revoked": False,
            "permanent": True,
            "link": f"https://t.me/joinchat/{invite['hash']}",
            "admin_id": invite["creator_id"],
            "date": invite["created_at"],
            "usage": invite["usage"],
        }

    @pilt.on_message("messages.checkChatInvite")
    async def check_chat_invite(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        invite = db.get_invite_by_hash(request.obj.hash)
        if invite is None or mx.invite_error(invite):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "INVITE_HASH_EXPIRED",
            }
        chat = db.get_chat(invite["chat_id"])
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "INVITE_HASH_EXPIRED",
            }

        if db.is_chat_member(chat["id"], me["id"]):
            return {
                "_": "chatInviteAlready",
                "chat": TL.from_dict(chat_or_channel_tl(chat, me["id"])),
            }

        is_channel = chat["kind"] in ("megagroup", "broadcast")
        photo = (
            {"_": "chatPhoto", "has_video": False, "photo_id": chat["photo_id"], "dc_id": 2}
            if chat.get("photo_id")
            else {"_": "photoEmpty", "id": 0}
        )
        return {
            "_": "chatInvite",
            "channel": is_channel,
            "broadcast": chat["kind"] == "broadcast",
            "public": bool(chat.get("username")),
            "megagroup": chat["kind"] == "megagroup",
            "title": chat["title"],
            "about": chat.get("about") or None,
            "photo": TL.from_dict(photo),
            "participants_count": chat["participants_count"],
            "participants": None,
            "color": 0,
        }

    @pilt.on_message("messages.importChatInvite")
    async def import_chat_invite(client: Client, request: CoreMessage, session_id: int):
        # Joining via a t.me/joinchat/... link (as opposed to channels.joinChannel, which only covers already-
        # known public @usernames).
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        invite = db.get_invite_by_hash(request.obj.hash)
        _inv_err = mx.invite_error(invite) if invite is not None else "INVITE_HASH_EXPIRED"
        if _inv_err:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": _inv_err,
            }
        chat = db.get_chat(invite["chat_id"])
        if chat is None:
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "INVITE_HASH_EXPIRED",
            }

        if not db.is_chat_member(chat["id"], me["id"]):
            if chdb.is_kicked(chat["id"], me["id"]):
                return {"_": "rpc_error", "error_code": 400, "error_message": "USER_BANNED_IN_CHANNEL"}
            if invite.get("request_needed"):
                if chdb.add_join_request(chat["id"], me["id"]):
                    chdb.record_importer(chat["id"], me["id"], invite["hash"], joined=False)
                    _wv = await channels_mod.guard_submit(client, chat, me, wait_web_view=(client.layer or 0) >= 227)
                    if _wv:
                        return _wv
                return {"_": "rpc_error", "error_code": 400, "error_message": "INVITE_REQUEST_SENT"}
            if chat["kind"] in ("megagroup", "broadcast") and premium_mod.channels_full(me["id"]):
                return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNELS_TOO_MUCH"}
            chat = db.add_chat_user(chat["id"], me["id"], invite["creator_id"])
            chdb.clear_left(me["id"], chat["id"])
            db.use_chat_invite(invite["hash"])
            chdb.record_importer(chat["id"], me["id"], invite["hash"], joined=True)
            if chat["kind"] in ("megagroup", "broadcast"):
                chdb.log_event(
                    chat["id"], me["id"], "join", "ParticipantJoinByInvite",
                    {"invite": {"link": f"https://t.me/joinchat/{invite['hash']}", "admin_id": invite["creator_id"],
                                "date": invite["created_at"], "usage": invite["usage"]}},
                    chdb._user_search_text(me["id"]),
                )
            service = db.add_chat_service_message(
                me["id"], chat["id"], "chat_add_user", {"users": [me["id"]]}
            )
            service_row = db.get_chat_history(chat["id"], limit=1)[0]
            member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]

            is_channel = chat["kind"] in ("megagroup", "broadcast")
            if is_channel:
                pts = db.bump_chat_pts(chat["id"])
                update = {
                    "_": "updateNewChannelMessage",
                    "message": row_to_tl_message(service_row, me["id"]),
                    "pts": pts,
                    "pts_count": 1,
                }
                update_list = [TL.from_dict(update)]
            else:
                update_list = [
                    TL.from_dict(
                        {
                            "_": "updateNewMessage",
                            "message": row_to_tl_message(service_row, me["id"]),
                            "pts": service["id"],
                            "pts_count": 1,
                        }
                    ),
                    TL.from_dict(
                        {
                            "_": "updateChatParticipants",
                            "participants": TL.from_dict(
                                to_tl_chat_participants(chat["id"], chat["version"])
                            ),
                        }
                    ),
                ]

            updates = await sync_updates(client, 
                update_list,
                users_tl_for_ids(member_ids, me),
                [TL.from_dict(chat_or_channel_tl(chat, me["id"]))],
                service["date"],
            )
            return TL.from_dict(updates)

        updates = await sync_updates(client, [], [], [TL.from_dict(chat_or_channel_tl(chat, me["id"]))], int(time.time()))
        return TL.from_dict(updates)

    @pilt.on_message("messages.getFullChat")
    async def get_full_chat(client: Client, request: CoreMessage, session_id: int):
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED

        chat = db.get_chat(request.obj.chat_id)
        if chat is None or not chat_visible_to(chat, me["id"]):
            return {
                "_": "rpc_error",
                "error_code": 400,
                "error_message": "CHAT_ID_INVALID",
            }

        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        # Only show the invite link to admins/the creator, same as real
        # Telegram (regular members' getFullChat gets exported_invite=None).
        active_invite = (
            db.get_or_create_permanent_invite(chat["id"], chat["creator_id"])
            if chat["creator_id"] == me["id"] or db.is_chat_admin(chat["id"], me["id"])
            else None
        )

        full_chat = TL.from_dict(
            {
                "_": "chatFull",
                "can_set_username": False,
                "has_scheduled": msm.has_scheduled(me["id"], "chat", chat["id"]),
                "translations_disabled": msm.translations_disabled(me["id"], "chat", chat["id"]),
                "id": chat["id"],
                "about": chat.get("about") or "",
                "participants": TL.from_dict(to_tl_chat_participants(chat["id"], chat["version"])),
                "chat_photo": (
                    TL.from_dict(photo_tl_dict(chat["photo_id"], len(chat.get("photo") or b"")))
                    if chat.get("photo_id") else None
                ),
                "notify_settings": account_ext_mod.notify_tl(me["id"], "peer", "chat", chat["id"]),
                "exported_invite": TL.from_dict(
                    {
                        "_": "chatInviteExported",
                        "revoked": False,
                        "permanent": True,
                        "link": f"https://t.me/joinchat/{active_invite['hash']}",
                        "admin_id": active_invite["creator_id"],
                        "date": active_invite["created_at"],
                        "usage": active_invite["usage"],
                    }
                ) if active_invite is not None else None,
                "bot_info": bots_mod.chat_bot_infos(chat["id"], me["id"]) or None,
                "pinned_msg_id": mx.pinned_id("chat", chat["id"], me["id"]),
                "folder_id": None,
                "call": groupcalls_mod.chat_input_call(chat["id"]),
                "ttl_period": msm.ttl_for(me["id"], "chat", chat["id"]),
                "groupcall_default_join_as": (lambda j: TL.from_dict(j) if j else None)(groupcalls_mod.default_join_as(me["id"], chat["id"])),
                "theme_emoticon": chat_settings_mod.chat_theme_emoticon(chat["id"]),
                "requests_pending": None,
                "recent_requesters": None,
                **reactions_mod.full_extras(chat),
            }
        )

        return {
            "_": "messages.chatFull",
            "full_chat": full_chat,
            "chats": [TL.from_dict(to_tl_chat(chat, me["id"]))],
            "users": users_tl_for_ids(member_ids, me),
        }

    @pilt.on_message("payments.getStarsStatus")
    async def get_stars_status(client: Client, request: CoreMessage, session_id: int):
        # No Stars/TON economy on this server: every account has a zero
        # balance and no transactions - enough for the wallet screen to open.
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        # баланс чужого аккаунта не отдаём: peer - это сам пользователь, его бот или канал, где он админ
        acct = payments_mod.account_for(me, getattr(request.obj, "peer", None))
        if acct is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        balance = (
            {"_": "starsTonAmount", "amount": 0}
            if getattr(request.obj, "ton", False)
            else {"_": "starsAmount", "amount": payments_mod.balance_of(acct["id"]), "nanos": 0}
        )
        return {
            "_": "payments.starsStatus",
            "balance": TL.from_dict(balance),
            "chats": [],
            "users": [],
        }

    @pilt.on_message("messages.getAvailableEffects")
    async def get_available_effects(client: Client, request: CoreMessage, session_id: int):
        """Message effects from the operator-managed catalogue (velkryn/methods/db/effects_db.py)."""
        if current_user(client) is None:
            return AUTH_KEY_UNREGISTERED
        import velkryn.methods.db.effects_db as effects_db
        rows = effects_db.list_effects()
        h = effects_db.effects_hash(rows)
        if rows and request.obj.hash and request.obj.hash == h:
            return {"_": "messages.availableEffectsNotModified"}
        docs, seen = [], set()
        effects = []
        for r in rows:
            d = {"_": "availableEffect", "premium_required": bool(r["premium"]), "id": r["id"],
                 "emoticon": r["emoticon"], "effect_sticker_id": r["effect_sticker_id"]}
            if r["static_icon_id"]:
                d["static_icon_id"] = r["static_icon_id"]
            if r["effect_animation_id"]:
                d["effect_animation_id"] = r["effect_animation_id"]
            effects.append(TL.from_dict(d))
            for did in (r["effect_sticker_id"], r["static_icon_id"], r["effect_animation_id"]):
                if did and did not in seen:
                    seen.add(did)
                    info = db.get_media_file(did)
                    if info is not None:
                        docs.append(media_document_tl(info))
        return {"_": "messages.availableEffects", "hash": h, "effects": effects, "documents": docs}

    @pilt.on_message("messages.getOnlines")
    async def get_onlines(client: Client, request: CoreMessage, session_id: int):
        """Members of a group/channel that currently hold a live connection."""
        me = current_user(client)
        if me is None:
            return AUTH_KEY_UNREGISTERED
        resolved = resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return {"_": "rpc_error", "error_code": 400, "error_message": "PEER_ID_INVALID"}
        kind, target = resolved
        if kind == "chat":
            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
        else:
            member_ids = [me["id"], target["id"]]
        online = 0
        for uid in member_ids:
            if any(client.server.clients.get(k) for k in db.get_sessions_for_user(uid)):
                online += 1
        return {"_": "chatOnlines", "onlines": online}

    core_mod.register(pilt)

    auth_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            to_tl_user=to_tl_user,
            authorization_tl=_authorization_tl,
        ),
    )

    upload_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            locate_file=locate_file,
            storage_file_type_tl=storage_file_type_tl,
        ),
    )

    stickers_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            media_document_tl=media_document_tl,
            resolve_input_channel=resolve_input_channel,
            resolve_input_user=resolve_input_user,
            sync_updates=sync_updates,
            to_tl_channel=to_tl_channel,
            users_tl_for_ids=users_tl_for_ids,
        ),
    )

    chat_settings_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            media_document_tl=media_document_tl,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
            sync_updates=sync_updates,
            build_updates=build_updates,
            row_to_tl_message=row_to_tl_message,
            to_tl_user=to_tl_user,
            to_tl_chat=to_tl_chat,
            to_tl_channel=to_tl_channel,
            peer_dict_for_chat=peer_dict_for_chat,
            image_dimensions=_image_dimensions,
            users_tl_for_ids=users_tl_for_ids,
            push_user_changed=push_user_changed,
        ),
    )

    # Chat themes from data/chat_themes (see tools/download/chat_themes.py): import them when none are imported yet or
    # the ones imported lack wallpaper previews (clients drop such themes).
    from velkryn.methods.account import chat_theme_import
    chat_theme_import.ensure_chat_themes(data)

    from velkryn.methods.messages import dice_sets
    dice_sets.ensure_dice_sets(data)

    contacts_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            to_tl_user=to_tl_user,
            to_tl_channel=to_tl_channel,
            chat_or_channel_tl=chat_or_channel_tl,
            peer_dict_for_chat=peer_dict_for_chat,
            resolve_input_peer=resolve_input_peer,
            sync_updates=sync_updates,
            build_updates=build_updates,
            push_user_changed=push_user_changed,
            sync_story_visibility=sync_story_visibility,
            live_clients=lambda auth_key_id: pilt.clients.get(auth_key_id),
        ),
    )

    channels_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_channel=resolve_input_channel,
            resolve_input_peer=resolve_input_peer,
            resolve_input_peer_user=resolve_input_peer_user,
            resolve_input_user=resolve_input_user,
            sync_updates=sync_updates,
            build_updates=build_updates,
            row_to_tl_message=row_to_tl_message,
            to_tl_user=to_tl_user,
            to_tl_channel=to_tl_channel,
            to_tl_channel_participant=to_tl_channel_participant,
            chat_banned_rights_tl=chat_banned_rights_tl,
            users_tl_for_ids=users_tl_for_ids,
            photo_tl_dict=photo_tl_dict,
            verify_password_proof=_verify_password_proof,
        ),
    )

    discussion_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_peer=resolve_input_peer,
            row_to_tl_message=row_to_tl_message,
            to_tl_channel=to_tl_channel,
            users_tl_for_ids=users_tl_for_ids,
            sync_updates=sync_updates,
        ),
    )

    monoforum_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_peer=resolve_input_peer,
            resolve_input_peer_user=resolve_input_peer_user,
            row_to_tl_message=row_to_tl_message,
            to_tl_channel=to_tl_channel,
            users_tl_for_ids=users_tl_for_ids,
            sync_updates=sync_updates,
        ),
    )

    _rx_helpers = SimpleNamespace(
        current_user=current_user,
        AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
        resolve_input_peer=resolve_input_peer,
        users_tl_for_ids=users_tl_for_ids,
        chat_or_channel_tl=chat_or_channel_tl,
        peer_dict_for_chat=peer_dict_for_chat,
        build_updates=build_updates,
        sync_updates=sync_updates,
        media_document_tl=media_document_tl,
        row_to_tl_message=row_to_tl_message,
    )
    reactions_mod.register(pilt, _rx_helpers)
    polls_mod.register(pilt, _rx_helpers)
    layer224_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            username_format_error=username_format_error,
            to_tl_user=to_tl_user,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
        ),
    )  # TL layer 224 methods (managed bots, AI compose, poll metrics, ...)
    layer225_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
            users_tl_for_ids=users_tl_for_ids,
            sync_updates=sync_updates,
            build_updates=build_updates,
            row_to_tl_message=row_to_tl_message,
            chat_or_channel_tl=chat_or_channel_tl,
            to_tl_chat=to_tl_chat,
            to_tl_chat_participants=to_tl_chat_participants,
            verify_password_proof=_verify_password_proof,
            resolve_input_media=resolve_input_media,
        ),
    )  # TL layer 225 methods (custom AI tones, chat creator transfer, bot access settings, guest chat, poll stats, ...)
    layer225_more_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_peer=resolve_input_peer,
            users_tl_for_ids=users_tl_for_ids,
            build_updates=build_updates,
            row_to_tl_message=row_to_tl_message,
        ),
    )  # layer 224/225 behaviour: noforwards (incl. private requests), from_rank, guest via, managed-bot events

    help_ext_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            to_tl_user=to_tl_user,
            users_tl_for_ids=users_tl_for_ids,
            chat_or_channel_tl=chat_or_channel_tl,
        ),
    )

    account_ext_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_peer=resolve_input_peer,
            peer_dict_for_chat=peer_dict_for_chat,
            chat_or_channel_tl=chat_or_channel_tl,
            users_tl_for_ids=users_tl_for_ids,
            to_tl_user=to_tl_user,
            push_user_changed=push_user_changed,
            media_document_tl=media_document_tl,
            verify_password_proof=_verify_password_proof,
        ),
    )

    account_biz_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
            users_tl_for_ids=users_tl_for_ids,
            to_tl_user=to_tl_user,
            push_user_changed=push_user_changed,
            media_document_tl=media_document_tl,
        ),
    )

    profile_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            to_tl_user=to_tl_user,
            photo_tl_dict=photo_tl_dict,
            looks_like_image=looks_like_image,
            media_document_tl=media_document_tl,
            row_to_tl_message=row_to_tl_message,
            build_updates=build_updates,
            users_tl_for_ids=users_tl_for_ids,
            resolve_input_channel=resolve_input_channel,
            push_user_changed=push_user_changed,
        ),
    )

    _folder_helpers = SimpleNamespace(
        current_user=current_user,
        AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
        resolve_input_peer=resolve_input_peer,
        resolve_input_channel=resolve_input_channel,
        resolve_input_user=resolve_input_user,
        peer_dict_for_chat=peer_dict_for_chat,
        chat_or_channel_tl=chat_or_channel_tl,
        users_tl_for_ids=users_tl_for_ids,
        sync_updates=sync_updates,
        row_to_tl_message=row_to_tl_message,
    )
    _mx_helpers = SimpleNamespace(
        current_user=current_user,
        AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
        resolve_input_peer=resolve_input_peer,
        peer_dict_for_chat=peer_dict_for_chat,
        chat_or_channel_tl=chat_or_channel_tl,
        users_tl_for_ids=users_tl_for_ids,
        row_to_tl_message=row_to_tl_message,
        build_updates=build_updates,
        sync_updates=sync_updates,
        with_auto_mention_entities=with_auto_mention_entities,
        search_criteria=_search_criteria_for_filter,
        resolve_input_user=resolve_input_user,
        resolve_input_media=resolve_input_media,
        build_message_media_tl=build_message_media_tl,
        assign_common_pts=_assign_common_pts,
    )
    mx.register(pilt, _mx_helpers)
    msm.register(pilt, _mx_helpers)  # scheduled, TTL, quick replies, fact checks, forum topics, ...
    mse.register(pilt, _mx_helpers)  # saved-dialog pins, bots/inline/callbacks, web views, history import, ...
    secret_chats_mod.register(pilt, _mx_helpers)  # secret chats
    calls_mod.register(pilt, _mx_helpers, public_ip=PUBLIC_IP)  # 1:1 audio/video calls (+ UDP reflector, STUN/TURN)
    groupcalls_mod.register(pilt, _mx_helpers, public_ip=PUBLIC_IP)  # group calls, voice chats, conference calls
    msf.register(pilt, _mx_helpers)  # games, todo lists, suggested posts, remaining web-view / payment hooks, ...
    bots_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
            resolve_input_media=resolve_input_media,
            build_message_media_tl=build_message_media_tl,
            users_tl_for_ids=users_tl_for_ids,
            build_updates=build_updates,
            push_user_changed=push_user_changed,
        ),
    )  # bots.*: commands, menu, info, usernames, previews, custom requests, star-ref, verification, ...
    import velkryn.methods.bots.system_accounts as system_accounts
    system_accounts.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            resolve_input_peer=resolve_input_peer,
            row_to_tl_message=row_to_tl_message,
            users_tl_for_ids=users_tl_for_ids,
            build_updates=build_updates,
        ),
    )  # system accounts: Telegram (777000, +42777), BotFather, PremiumBot, stickers, SpamBot
    payments_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user,
            AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
            resolve_input_user=resolve_input_user,
            resolve_input_peer=resolve_input_peer,
            users_tl_for_ids=users_tl_for_ids,
            document_tl=media_document_tl,
            row_to_tl_message=row_to_tl_message,
            sync_updates=sync_updates,
            build_updates=build_updates,
            peer_dict_for_chat=peer_dict_for_chat,
            chat_or_channel_tl=chat_or_channel_tl,
            resolve_input_media=resolve_input_media,
            build_message_media_tl=build_message_media_tl,
            media_resolvers=MEDIA_RESOLVERS,
            media_renderers=MEDIA_RENDERERS,
        ),
    )  # payments.*: Stars ledger, gift shop and gifts, options, saved info, cards, star-ref lists
    chatlists_mod.register(pilt, _folder_helpers)
    stats_boosts_mod.register(pilt, _folder_helpers)
    story_share_mod.register(
        pilt,
        SimpleNamespace(
            current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED, story_target=story_target,
            story_is_owner=story_is_owner, story_peer_tl=story_peer_tl, story_item_tl=story_item_tl,
            story_owner_objs=story_owner_objs, build_updates=build_updates,
            row_to_tl_message=row_to_tl_message, users_tl_for_ids=users_tl_for_ids,
            chat_or_channel_tl=chat_or_channel_tl, media_resolvers=MEDIA_RESOLVERS, media_renderers=MEDIA_RENDERERS,
        ),
    )  # forwarding of stories: reposts (storyFwdHeader), messageMediaStory, forward counters, public forwards
    pilt.install_giveaway_boost_wraps()  # giveaway / gift boosts in premium.getBoostsStatus / getBoostsList
    from velkryn.methods.premium import premium_gate
    premium_gate.install(pilt, current_user)  # Premium-only methods answer PREMIUM_ACCOUNT_REQUIRED for everyone else
    from velkryn.methods.messages import send_limits
    send_limits.install(pilt, current_user, resolve_input_peer)  # slowmode / join_to_send are enforced on send
    from velkryn.methods.messages import paid_messages
    paid_messages.install(pilt, current_user, resolve_input_peer)  # paid messages to users: price, charge, revenue, refund
    layer227_mod.register(
        pilt,
        SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
                        resolve_input_peer=resolve_input_peer, build_updates=build_updates, photo_tl_dict=photo_tl_dict,
                        media_document_tl=media_document_tl, media_photo_tl=media_photo_tl,
                        row_to_tl_message=row_to_tl_message, users_tl_for_ids=users_tl_for_ids),
    )  # TL layer 227: web browser settings + rich_message (registered last: wraps the final send/edit/draft handlers)
    layer228_mod.register(pilt, SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
                                               resolve_input_peer=resolve_input_peer, build_updates=build_updates,
                                               row_to_tl_message=row_to_tl_message, users_tl_for_ids=users_tl_for_ids,
                                               to_tl_chat=to_tl_chat, to_tl_channel=to_tl_channel))  # TL layer 228: communities + ephemeral
    layer229_mod.register(pilt, SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED,
                                               resolve_input_peer=resolve_input_peer, build_updates=build_updates,
                                               users_tl_for_ids=users_tl_for_ids, to_tl_user=to_tl_user))  # TL layer 229: forward from ephemeral, join web view, stubs
    layer231_mod.register(pilt, SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED, users_tl_for_ids=users_tl_for_ids, resolve_input_user=resolve_input_user, verify_password_proof=_verify_password_proof))  # TL layer 231: wallet / toncenter / onramp
    layer232_mod.register(pilt, SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED, resolve_input_peer=resolve_input_peer, resolve_input_user=resolve_input_user, users_tl_for_ids=users_tl_for_ids))  # TL layer 232: share themes, no-paid-messages tokens, gift <-> NFT, wallet card

    layer233_mod.register(pilt, SimpleNamespace(current_user=current_user, AUTH_KEY_UNREGISTERED=AUTH_KEY_UNREGISTERED, resolve_input_peer=resolve_input_peer, resolve_input_channel=resolve_input_channel, build_updates=build_updates, media_resolvers=MEDIA_RESOLVERS, media_renderers=MEDIA_RENDERERS))  # TL layer 233: bot widgets, file transcription, forum topic updates
    from velkryn.web import portal as web_portal
    web_portal.install(pilt, push_user_changed, PUBLIC_IP)  # the web portal (my.telegram.org analogue): API apps, delete account
    from velkryn.web import fragment as web_fragment
    web_fragment.install(pilt)  # the marketplace site (Fragment analogue): usernames, +888 numbers, gifts, Premium, ads - paid in Stars
    logger.success("Running on {host}:{port}", host=pilt.HOST, port=pilt.PORT)
    def _wrap_channel_private(fn):
        async def wrapped(client, request, session_id):
            res = await fn(client, request, session_id)
            try:
                msg = res.get("error_message") if isinstance(res, dict) else getattr(res, "error_message", None)
                if msg == "CHANNEL_INVALID":
                    obj = request.obj
                    for attr in ("channel", "peer"):
                        inp = getattr(obj, attr, None)
                        cid = getattr(inp, "channel_id", None)
                        if cid is None:
                            continue
                        ch = db.get_chat(cid)
                        me = current_user(client)
                        if (
                            ch is not None and me is not None and ch["kind"] in ("megagroup", "broadcast")
                            and ah_mod.check(ah_mod.CHANNEL, ch["id"], getattr(inp, "access_hash", None), me["id"])
                            and not chat_visible_to(ch, me["id"])
                        ):
                            return {"_": "rpc_error", "error_code": 400, "error_message": "CHANNEL_PRIVATE"}
            except Exception:
                logger.exception("CHANNEL_PRIVATE mapping failed")
            return res
        return wrapped

    for _name, _fns in list(pilt.handlers.items()):
        if _fns and (_name.startswith("channels.") or _name.startswith("updates.")):
            _fns[0] = _wrap_channel_private(_fns[0])

    try:
        db.apply_perf_indexes()  # tables created lazily by handler modules
    except Exception:
        logger.exception("apply_perf_indexes failed")
    await pilt.serve()


if __name__ == "__main__":
    try:
        uvloop.install()
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
