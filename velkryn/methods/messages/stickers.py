"""Sticker system: RPC layer.

Registers every sticker-related method on the server (see `register`):

  reading    messages.getAllStickers / getMaskStickers / getEmojiStickers /
             getStickerSet / getStickers / searchStickers / getMyStickers /
             getCustomEmojiDocuments / getAttachedStickers
  my sets    messages.installStickerSet / uninstallStickerSet /
             toggleStickerSets / reorderStickerSets / getArchivedStickers
  lists      messages.getRecentStickers / saveRecentSticker /
             clearRecentStickers / getFavedStickers / faveSticker /
             getSavedGifs / saveGif
  featured   messages.getFeaturedStickers / getFeaturedEmojiStickers /
             getOldFeaturedStickers / readFeaturedStickers /
             searchStickerSets / searchEmojiStickerSets
  authoring  stickers.createStickerSet / addStickerToSet /
             removeStickerFromSet / changeStickerPosition / changeSticker /
             replaceSticker / renameStickerSet / setStickerSetThumb /
             deleteStickerSet / checkShortName / suggestShortName
  groups     channels.setStickers / channels.setEmojiStickers

Storage is in `velkryn/methods/db/sticker_db.py`. Sending a sticker is the ordinary
messages.sendMedia with an inputMediaDocument (see __main__.send_media);
`on_sticker_sent` is the small hook it calls.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

import time
import zlib

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.sticker_db as sdb
import velkryn.methods.db.channels_db as chdb
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium

_H = None  # helpers injected by register()

OK = {"_": "boolTrue"}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


# --------------------------------------------------------------------------
# TL builders
# --------------------------------------------------------------------------

def deep_tl(x):
    """Recursively turn {"_": ...} dicts (and lists of them) into TL objects
    - TL.from_dict only converts the top level."""
    if isinstance(x, dict) and "_" in x:
        return TL.from_dict({k: deep_tl(v) for k, v in x.items()})
    if isinstance(x, list):
        return [deep_tl(i) for i in x]
    return x


_VIRTUAL_SETS = {
    # constructor name -> (short_name, title)
    "inputStickerSetAnimatedEmoji": ("AnimatedEmojies", "Animated Emojis"),
    "inputStickerSetAnimatedEmojiAnimations": ("EmojiAnimations", "Emoji Animations"),
    "inputStickerSetPremiumGifts": ("PremiumGifts", "Premium Gifts"),
    "inputStickerSetEmojiGenericAnimations": ("EmojiGenericAnimations", "Generic Animations"),
    "inputStickerSetEmojiDefaultStatuses": ("StatusEmojiDefault", "Default Statuses"),
    "inputStickerSetEmojiDefaultTopicIcons": ("StatusEmojiTopics", "Topic Icons"),
    "inputStickerSetEmojiChannelDefaultStatuses": ("StatusEmojiChannelDefault", "Channel Statuses"),
    "inputStickerSetTonGifts": ("TonGifts", "TON Gifts"),
    "inputStickerSetDice": ("Dice", "Dice"),
}


def _virtual_row(ctor: str, emoticon: str = "") -> dict:
    short, title = _VIRTUAL_SETS[ctor]
    if ctor == "inputStickerSetDice":
        short, title = f"Dice{zlib.crc32(emoticon.encode()):08x}", f"Dice {emoticon}"
    sid = 1_000_000_000_000 + zlib.crc32(short.encode())
    emojis = ctor in (
        "inputStickerSetEmojiDefaultStatuses", "inputStickerSetEmojiDefaultTopicIcons",
        "inputStickerSetEmojiChannelDefaultStatuses",
    )
    return {
        "id": sid, "access_hash": ah_mod.make(ah_mod.STICKERSET, sid, 0), "short_name": short, "title": title, "owner_id": None,
        "kind": sdb.KIND_EMOJIS if emojis else sdb.KIND_STICKERS, "official": 1, "featured": 0,
        "featured_pos": 0, "text_color": 0, "thumb_document_id": None, "version": 1, "date": 0,
        "virtual": True,
    }


# short_name -> (title, is_emoji_set): official sets clients look up by name
_BUILTIN_SHORT_NAMES = {
    "RestrictedEmoji": ("Restricted Emoji", True),
    "AnimatedEmojies": ("Animated Emojis", False),
    "EmojiAnimations": ("Emoji Animations", False),
    "EmojiGenericAnimations": ("Generic Animations", False),
    "PremiumGifts": ("Premium Gifts", False),
    "StatusEmojiDefault": ("Default Statuses", True),
    "StatusEmojiTopics": ("Topic Icons", True),
    "StatusEmojiChannelDefault": ("Channel Statuses", True),
    "TonGifts": ("TON Gifts", False),
    "EmojiStatuses": ("Emoji Statuses", True),
    "StaticEmoji": ("Static Emoji", True),
}


def _builtin_row(short: str) -> dict:
    title, emojis = _BUILTIN_SHORT_NAMES[short]
    sid = 1_000_000_000_000 + zlib.crc32(short.encode())
    return {
        "id": sid, "access_hash": ah_mod.make(ah_mod.STICKERSET, sid, 0), "short_name": short, "title": title, "owner_id": None,
        "kind": sdb.KIND_EMOJIS if emojis else sdb.KIND_STICKERS, "official": 1, "featured": 0,
        "featured_pos": 0, "text_color": 0, "thumb_document_id": None, "version": 1, "date": 0,
        "virtual": True,
    }


def _virtual_by_id(set_id: int, access_hash: int) -> dict | None:
    """Rebuild the virtual official set whose synthetic id is `set_id` (None if there is no such set)."""
    cands = [_virtual_row(c) for c in _VIRTUAL_SETS if c != "inputStickerSetDice"]
    cands += [_builtin_row(n) for n in _BUILTIN_SHORT_NAMES]
    for row in cands:
        if row["id"] == set_id:
            return row if row["access_hash"] == access_hash else None
    return None


def resolve_set(inp) -> dict | None:
    """InputStickerSet -> sticker_sets row (or a virtual empty official set
    for the built-in animated-emoji/dice/... sets clients ask for at
    startup, which this server has no content for)."""
    if inp is None:
        return None
    t = inp._
    if t == "inputStickerSetID":
        row = sdb.get_set_by_id(inp.id)
        if row is None:
            # Virtual official sets (PremiumGifts, AnimatedEmojies, ...) are sent to the client with a synthetic
            # id/access_hash that is NOT stored in the DB. The client re-requests them by ID (e.g. the Premium-for-a-friend
            # screen); answering STICKERSET_INVALID made it retry in an endless loop (getStickerSet spam).
            return _virtual_by_id(inp.id, inp.access_hash)
        if row["access_hash"] != inp.access_hash:
            return None
        return row
    if t == "inputStickerSetShortName":
        row = sdb.get_set_by_short_name(inp.short_name)
        if row is None and inp.short_name in _BUILTIN_SHORT_NAMES:
            # Official Telegram sets the client requests BY NAME at startup
            # and when drawing a profile. Answering STICKERSET_INVALID made
            # the client retry in an endless loop (hundreds of requests per
            # second) which starved every other request, e.g. the profile's
            # "Posts" list never loaded. An empty official set ends the loop.
            return _builtin_row(inp.short_name)
        return row
    if t in _VIRTUAL_SETS:
        emo = (getattr(inp, "emoticon", "") or "").replace("\ufe0f", "").replace("\ufe0e", "")
        # a set imported by tools/import_downloaded_assets.py wins over the empty placeholder
        if t == "inputStickerSetDice":
            real = sdb.dice_ready_set(getattr(inp, "emoticon", "") or "")
            if real is None:
                # an empty placeholder makes the client crash (frame index = dice value): answer STICKERSET_INVALID
                return None
        else:
            real = sdb.get_system_set(t)
        if real is not None:
            return real
        return _virtual_row(t, getattr(inp, "emoticon", "") or "")
    return None


def _thumbs_fields(row: dict) -> dict:
    thumb_doc = None if row.get("virtual") else row.get("thumb_document_id")
    if not thumb_doc:
        return {"thumbs": None, "thumb_dc_id": None, "thumb_version": None, "thumb_document_id": None}
    info = db.get_media_file(thumb_doc)
    if info is None:
        return {"thumbs": None, "thumb_dc_id": None, "thumb_version": None, "thumb_document_id": None}
    return {
        "thumbs": [TL.from_dict({
            "_": "photoSize", "type": "a", "w": info.get("w") or 100,
            "h": info.get("h") or 100, "size": info.get("size") or 0,
        })],
        "thumb_dc_id": 2,
        "thumb_version": row["version"],
        "thumb_document_id": thumb_doc,
    }


def set_tl(row: dict, user_id: int | None) -> TL:
    """stickerSet for `row` as seen by `user_id` (installed_date/archived/
    creator are per viewer)."""
    us = None if (row.get("virtual") or user_id is None) else sdb.get_user_set(user_id, row["id"])
    count = 0 if row.get("virtual") else sdb.set_count(row["id"])
    d = {
        "_": "stickerSet",
        "archived": bool(us and us["archived"]),
        "official": bool(row["official"]),
        "masks": row["kind"] == sdb.KIND_MASKS,
        "emojis": row["kind"] == sdb.KIND_EMOJIS,
        "text_color": bool(row.get("text_color")),
        "channel_emoji_status": False,
        "creator": bool(user_id is not None and row.get("owner_id") == user_id),
        "installed_date": us["installed_date"] if us else None,
        "id": row["id"],
        "access_hash": row["access_hash"],
        "title": row["title"],
        "short_name": row["short_name"],
        "count": count,
        "hash": sdb.set_hash(row),
    }
    d.update(_thumbs_fields(row))
    return TL.from_dict(d)


def _doc_tl(info: dict) -> TL:
    return _H.media_document_tl(info)


def _docs_tl(ids: list[int]) -> list[TL]:
    out = []
    for i in ids:
        info = db.get_media_file(i)
        if info is not None and info["kind"] == "document":
            out.append(_doc_tl(info))
    return out


def _doc_emoji(info: dict) -> str:
    """Emoji of a sticker document: from its set membership, else from the stored attribute."""
    it = sdb.get_item(info["id"])
    if it is not None and it.get("emoji"):
        return (sdb.split_emojis(it["emoji"]) or [it["emoji"]])[0]
    return (sdb.find_sticker_attr(info.get("attributes")) or {}).get("alt", "")


def _packs_tl(items: list[dict], with_variants: bool = False) -> list[TL]:
    packs = sdb.packs_for_items(items)
    if with_variants:
        # animated emoji: clients match the typed emoji against pack.emoticon, with or
        # without the variation selector (U+FE0F) - offer both spellings
        seen = {e for e, _ in packs}
        extra = []
        for e, ids in packs:
            for v in (sdb.normalize_emoji(e), sdb.normalize_emoji(e) + "\ufe0f"):
                if v and v not in seen:
                    seen.add(v)
                    extra.append((v, ids))
        packs = packs + extra
    return [
        TL.from_dict({"_": "stickerPack", "emoticon": e, "documents": ids})
        for e, ids in packs
    ]


def _keywords_tl(items: list[dict]) -> list[TL]:
    out = []
    for it in items:
        kws = [k.strip() for k in (it.get("keywords") or "").split(",") if k.strip()]
        if kws:
            out.append(TL.from_dict({"_": "stickerKeyword", "document_id": it["document_id"], "keyword": kws}))
    return out


def full_set_tl(row: dict, user_id: int | None) -> TL:
    """messages.stickerSet: the set + its packs, keywords and documents."""
    items = [] if row.get("virtual") else sdb.get_items(row["id"])
    docs = [] if row.get("virtual") else _docs_tl([i["document_id"] for i in items])
    present = {d.id for d in docs}
    items = [i for i in items if i["document_id"] in present]
    return TL.from_dict({
        "_": "messages.stickerSet",
        "set": set_tl(row, user_id),
        "packs": _packs_tl(items, with_variants=row["id"] in sdb.system_set_ids()),
        "keywords": _keywords_tl(items),
        "documents": docs,
    })


def covered_tl(row: dict, user_id: int | None, multi: bool = False) -> TL:
    ids = [] if row.get("virtual") else sdb.cover_document_ids(row["id"], 5 if multi else 1)
    docs = _docs_tl(ids)
    s = set_tl(row, user_id)
    if not docs:
        return TL.from_dict({"_": "stickerSetNoCovered", "set": s})
    if multi:
        return TL.from_dict({"_": "stickerSetMultiCovered", "set": s, "covers": docs})
    return TL.from_dict({"_": "stickerSetCovered", "set": s, "cover": docs[0]})


def group_set_tl(set_id: int | None, viewer_id: int | None):
    """StickerSet for channelFull.stickerset / .emojiset, or None."""
    if not set_id:
        return None
    row = sdb.get_set_by_id(set_id)
    return set_tl(row, viewer_id) if row is not None else None


# --------------------------------------------------------------------------
# pushing live updates
# --------------------------------------------------------------------------

async def push(client, user_ids, updates: list, include_self: bool = False) -> None:
    """Deliver plain (non-pts) updates to every live session of `user_ids`."""
    user_ids = {u for u in user_ids if u is not None}
    if not user_ids or not updates:
        return
    env = TL.from_dict({
        "_": "updates",
        "updates": [deep_tl(u) if isinstance(u, dict) else u for u in updates],
        "users": [], "chats": [], "date": int(time.time()), "seq": 0,
    })
    try:
        await client.server.push_to_users(user_ids, env, exclude_client=None if include_self else client)
    except Exception:
        logger.exception("sticker push failed")


def _kind_flags(kind: str) -> dict:
    return {"masks": kind == sdb.KIND_MASKS, "emojis": kind == sdb.KIND_EMOJIS}


# --------------------------------------------------------------------------
# validation of sticker documents
# --------------------------------------------------------------------------

def _parse_mask_coords(mc) -> dict | None:
    if mc is None:
        return None
    return {"n": mc.n, "x": mc.x, "y": mc.y, "zoom": mc.zoom}


def prepare_item(me: dict, set_kind: str, item_tl, taken: set[int], allow_owned_elsewhere: bool = False):
    """Validate an InputStickerSetItem. Returns (item dict, None) or
    (None, rpc_error)."""
    doc = item_tl.document
    if doc is None or doc._ != "inputDocument":
        return None, err(400, "STICKER_INVALID")
    info = db.get_media_file(doc.id)
    if info is None or info["kind"] != "document":
        return None, err(400, "STICKER_INVALID")
    if doc.id in taken or (sdb.get_item(doc.id) is not None and not allow_owned_elsewhere):
        return None, err(400, "STICKER_INVALID")
    if info["owner_id"] is not None and info["owner_id"] != me["id"]:
        return None, err(400, "STICKER_INVALID")
    data = db.get_media_data(doc.id)
    mime = sdb.sniff_sticker_mime(data or b"", info["mime_type"])
    if mime is None or len(data) > sdb._MAX_FILE_SIZE[mime]:
        return None, err(400, "STICKER_FILE_INVALID")
    if mime.startswith("image/"):
        w, h = info.get("w") or 0, info.get("h") or 0
        if not (w and h):
            w, h = sdb.image_dimensions(data)
        if max(w, h) > 512:
            return None, err(400, "STICKER_PNG_DIMENSIONS")
        if w and h and (w != info.get("w") or h != info.get("h")):
            db.get_conn().execute("UPDATE media_files SET w = ?, h = ? WHERE id = ?", (w, h, doc.id))
    if mime != info["mime_type"]:
        db.get_conn().execute("UPDATE media_files SET mime_type = ? WHERE id = ?", (mime, doc.id))
    db.get_conn().commit()
    emoji = (item_tl.emoji or "").strip()
    if not sdb.looks_like_emoji(emoji):
        return None, err(400, "STICKER_EMOJI_INVALID")
    keywords = (getattr(item_tl, "keywords", None) or "")[:64]
    mask = _parse_mask_coords(getattr(item_tl, "mask_coords", None)) if set_kind == sdb.KIND_MASKS else None
    return {"document_id": doc.id, "emoji": emoji, "keywords": keywords, "mask_coords": mask}, None


def _sticker_doc_info(inp):
    """InputDocument -> media_files info row of a real sticker doc, or None."""
    if inp is None or inp._ != "inputDocument":
        return None
    info = db.get_media_file(inp.id)
    if info is None or info["kind"] != "document":
        return None
    if not sdb.is_sticker_document(info):
        return None
    if sdb.is_dice_document(info["id"]):     # a game frame is not a sticker: never recent / faved / sendable
        return None
    return info


async def on_sticker_sent(client, me: dict, media_dict: dict | None, update_order: bool) -> None:
    """Hook for messages.sendMedia when a sticker was sent: move its set to
    the top of the sender's list when the client asked us to
    (update_stickersets_order) and tell their other sessions."""
    if not update_order or not media_dict or media_dict.get("t") != "document":
        return
    row = sdb.get_set_for_document(media_dict["id"])
    if row is None or row["kind"] != sdb.KIND_STICKERS:
        return
    if sdb.move_set_to_top(me["id"], row):
        order = [s["id"] for s in sdb.user_sets(me["id"], row["kind"])]
        await push(client, [me["id"]], [{"_": "updateStickerSetsOrder", "masks": False, "emojis": False, "order": order}])


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    """Attach every sticker RPC to `pilt`. `helpers` provides what lives in
    __main__'s closure: current_user, AUTH_KEY_UNREGISTERED,
    media_document_tl, resolve_input_channel, sync_updates, to_tl_channel,
    users_tl_for_ids."""
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def owned_set(inp, me):
        """(row, None) for a set the caller owns, else (None, error)."""
        row = resolve_set(inp)
        if row is None or row.get("virtual") or row["owner_id"] != me["id"]:
            return None, err(400, "STICKERSET_INVALID")
        return row, None

    async def notify_set_changed(client, row: dict, me: dict) -> None:
        """A set's content changed: everyone who has it installed (and the
        editor's own sessions) reload their lists; groups using it refresh."""
        users = set(sdb.installer_ids(row["id"])) | {me["id"]}
        await push(client, users, [{"_": "updateStickerSets", **_kind_flags(row["kind"])}], include_self=True)

    # ---- lists of installed sets -----------------------------------------

    async def all_sets(client, request, kind):
        me = current_user(client)
        if me is None:
            return unauth
        sets = sdb.user_sets(me["id"], kind)
        h = sdb.calc_hash([sdb.set_hash(s) for s in sets])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.allStickersNotModified"}
        return {"_": "messages.allStickers", "hash": h, "sets": [set_tl(s, me["id"]) for s in sets]}

    @on("messages.getAllStickers")
    async def get_all_stickers(client, request, session_id):
        return await all_sets(client, request, sdb.KIND_STICKERS)

    @on("messages.getMaskStickers")
    async def get_mask_stickers(client, request, session_id):
        return await all_sets(client, request, sdb.KIND_MASKS)

    @on("messages.getEmojiStickers")
    async def get_emoji_stickers(client, request, session_id):
        return await all_sets(client, request, sdb.KIND_EMOJIS)

    # ---- one set ----------------------------------------------------------

    @on("messages.getStickerSet")
    async def get_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row = resolve_set(request.obj.stickerset)
        if row is None:
            return err(400, "STICKERSET_INVALID")
        if request.obj.hash and request.obj.hash == sdb.set_hash(row):
            return {"_": "messages.stickerSetNotModified"}
        if request.obj._ == "messages.getStickerSet" and getattr(request.obj.stickerset, "_", "") == "inputStickerSetDice":
            full = full_set_tl(row, me["id"])
            logger.info("DICE set requested: emoticon={e!r} -> {s!r}, {n} documents", e=request.obj.stickerset.emoticon,
                        s=row.get("short_name"), n=len(full.documents))
            return full
        return full_set_tl(row, me["id"])

    @on("messages.getStickerSet_71")
    async def get_sticker_set_71(client, request, session_id):
        """Layer-71 constructor of getStickerSet (no hash): same lookup, always the full set."""
        me = current_user(client)
        if me is None:
            return unauth
        row = resolve_set(request.obj.stickerset)
        if row is None:
            return err(406, "STICKERSET_INVALID")
        return full_set_tl(row, me["id"])

    # ---- stickers by emoji / search ---------------------------------------

    @on("messages.getStickers")
    async def get_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        ids = sdb.user_docs_for_emoji(me["id"], request.obj.emoticon or "")
        h = sdb.calc_hash(ids)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.stickersNotModified"}
        return {"_": "messages.stickers", "hash": h, "stickers": _docs_tl(ids)}

    @on("messages.searchStickers")
    async def search_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        kind = sdb.KIND_EMOJIS if getattr(o, "emojis", False) else sdb.KIND_STICKERS
        offset = max(o.offset or 0, 0)
        limit = min(max(o.limit or 50, 1), 100)
        ids, nxt = sdb.search_sticker_docs(kind, o.emoticon or None, o.q or None, offset, limit)
        h = sdb.calc_hash(ids + [offset, limit])
        if o.hash and o.hash == h:
            return {"_": "messages.foundStickersNotModified", "next_offset": nxt}
        return {"_": "messages.foundStickers", "next_offset": nxt, "hash": h, "stickers": _docs_tl(ids)}

    async def found_sets(client, request, kind):
        me = current_user(client)
        if me is None:
            return unauth
        rows = sdb.search_sets(kind, request.obj.q or "", bool(getattr(request.obj, "exclude_featured", False)))
        h = sdb.calc_hash([sdb.set_hash(r) for r in rows])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.foundStickerSetsNotModified"}
        return {"_": "messages.foundStickerSets", "hash": h, "sets": [covered_tl(r, me["id"]) for r in rows]}

    @on("messages.searchStickerSets")
    async def search_sticker_sets(client, request, session_id):
        return await found_sets(client, request, sdb.KIND_STICKERS)

    @on("messages.searchEmojiStickerSets")
    async def search_emoji_sticker_sets(client, request, session_id):
        return await found_sets(client, request, sdb.KIND_EMOJIS)

    @on("messages.getMyStickers")
    async def get_my_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        rows = sdb.sets_owned_by(me["id"])
        total = len(rows)
        if request.obj.offset_id:
            rows = [r for r in rows if r["id"] < request.obj.offset_id]
        limit = min(max(request.obj.limit or 100, 1), 100)
        return {"_": "messages.myStickers", "count": total, "sets": [covered_tl(r, me["id"]) for r in rows[:limit]]}

    @on("messages.getCustomEmojiDocuments")
    async def get_custom_emoji_documents(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        out = []
        for did in request.obj.document_id:
            info = db.get_media_file(did)
            if info is not None and info["kind"] == "document":
                out.append(_doc_tl(info))
            else:
                out.append(TL.from_dict({"_": "documentEmpty", "id": did}))
        return {"_": "vector", "data": out}

    @on("messages.getAttachedStickers")
    async def get_attached_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        m = request.obj.media
        if m._ not in ("inputStickeredMediaPhoto", "inputStickeredMediaDocument"):
            return err(400, "MEDIA_INVALID")
        mid = m.id.id if m.id is not None else None
        info = db.get_media_file(mid) if mid else None
        if info is None:
            return err(400, "MEDIA_INVALID")
        seen, rows = set(), []
        for did in sdb.attached_sticker_ids(mid):
            r = sdb.get_set_for_document(did)
            if r is not None and r["id"] not in seen and r["id"] not in sdb.dice_set_ids():
                seen.add(r["id"])
                rows.append(r)
        return {"_": "vector", "data": [covered_tl(r, me["id"]) for r in rows]}

    # ---- install / uninstall / order / archive ------------------------------

    @on("messages.installStickerSet")
    async def install_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row = resolve_set(request.obj.stickerset)
        if row is None or row.get("virtual") or row["id"] in sdb.dice_set_ids():
            return err(400, "STICKERSET_INVALID")     # emoji-game frames are not an installable pack
        archived = bool(request.obj.archived)
        newly, pushed = sdb.install_set(me["id"], row, archived=archived)
        if newly and not archived:
            await push(client, [me["id"]], [{"_": "updateNewStickerSet", "stickerset": full_set_tl(row, me["id"])}])
        if pushed:
            return {
                "_": "messages.stickerSetInstallResultArchive",
                "sets": [covered_tl(r, me["id"]) for r in pushed],
            }
        return {"_": "messages.stickerSetInstallResultSuccess"}

    @on("messages.uninstallStickerSet")
    async def uninstall_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row = resolve_set(request.obj.stickerset)
        if row is None or row.get("virtual"):
            return err(400, "STICKERSET_INVALID")
        if sdb.uninstall_set(me["id"], row["id"]):
            await push(client, [me["id"]], [{"_": "updateStickerSets", **_kind_flags(row["kind"])}])
        return OK

    @on("messages.toggleStickerSets")
    async def toggle_sticker_sets(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        uninstall, archive, unarchive = (bool(getattr(o, n, False)) for n in ("uninstall", "archive", "unarchive"))
        if not (uninstall or archive or unarchive):
            return OK
        kinds = set()
        for inp in o.stickersets:
            row = resolve_set(inp)
            if row is None or row.get("virtual"):
                return err(400, "STICKERSET_INVALID")
            if uninstall:
                changed = sdb.uninstall_set(me["id"], row["id"])
            elif archive:
                changed = sdb.archive_set(me["id"], row["id"], True)
            else:
                changed = sdb.archive_set(me["id"], row["id"], False)
            if changed:
                kinds.add(row["kind"])
        await push(client, [me["id"]], [{"_": "updateStickerSets", **_kind_flags(k)} for k in kinds])
        return OK

    @on("messages.reorderStickerSets")
    async def reorder_sticker_sets(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        kind = sdb.KIND_MASKS if getattr(o, "masks", False) else sdb.KIND_EMOJIS if getattr(o, "emojis", False) else sdb.KIND_STICKERS
        sdb.reorder_sets(me["id"], kind, list(o.order))
        order = [s["id"] for s in sdb.user_sets(me["id"], kind)]
        await push(client, [me["id"]], [{"_": "updateStickerSetsOrder", **_kind_flags(kind), "order": order}])
        return OK

    @on("messages.getArchivedStickers")
    async def get_archived_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        kind = sdb.KIND_MASKS if getattr(o, "masks", False) else sdb.KIND_EMOJIS if getattr(o, "emojis", False) else sdb.KIND_STICKERS
        total, rows = sdb.archived_sets_page(me["id"], kind, o.offset_id or 0, min(max(o.limit or 100, 1), 100))
        return {"_": "messages.archivedStickers", "count": total, "sets": [covered_tl(r, me["id"]) for r in rows]}

    # ---- recent / faved / saved gifs ---------------------------------------

    def recent_response(me, attached, hash_):
        rows = sdb.recent_list(me["id"], attached)
        docs, dates, items = [], [], []
        for r in rows:
            info = db.get_media_file(r["document_id"])
            if info is None or sdb.is_dice_document(info["id"]):
                continue
            docs.append(info)
            dates.append(r["date"])
            items.append({"document_id": info["id"], "emoji": _doc_emoji(info)})
        h = sdb.calc_hash([d["id"] for d in docs])
        if hash_ and hash_ == h:
            return {"_": "messages.recentStickersNotModified"}
        return {
            "_": "messages.recentStickers", "hash": h, "packs": _packs_tl(items),
            "stickers": [_doc_tl(d) for d in docs], "dates": dates,
        }

    @on("messages.getRecentStickers")
    async def get_recent_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return recent_response(me, bool(getattr(request.obj, "attached", False)), request.obj.hash)

    @on("messages.saveRecentSticker")
    async def save_recent_sticker(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info = _sticker_doc_info(request.obj.id)
        attached = bool(getattr(request.obj, "attached", False))
        if info is None:
            return err(400, "STICKER_ID_INVALID")
        if request.obj.unsave:
            sdb.remove_recent(me["id"], info["id"], attached)
        else:
            sdb.add_recent(me["id"], info["id"], attached)
        await push(client, [me["id"]], [{"_": "updateRecentStickers"}])
        return OK

    @on("messages.clearRecentStickers")
    async def clear_recent_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        sdb.clear_recent(me["id"], bool(getattr(request.obj, "attached", False)))
        await push(client, [me["id"]], [{"_": "updateRecentStickers"}])
        return OK

    @on("messages.getFavedStickers")
    async def get_faved_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        docs = [i for i in (db.get_media_file(d) for d in sdb.faved_list(me["id"]))
                if i is not None and not sdb.is_dice_document(i["id"])]
        h = sdb.calc_hash([d["id"] for d in docs])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.favedStickersNotModified"}
        items = [
            {"document_id": d["id"], "emoji": _doc_emoji(d)}
            for d in docs
        ]
        return {"_": "messages.favedStickers", "hash": h, "packs": _packs_tl(items), "stickers": [_doc_tl(d) for d in docs]}

    @on("messages.faveSticker")
    async def fave_sticker(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info = _sticker_doc_info(request.obj.id)
        if info is None:
            return err(400, "STICKER_ID_INVALID")
        if request.obj.unfave:
            sdb.remove_faved(me["id"], info["id"])
        else:
            if not sdb.is_faved(me["id"], info["id"]) and len(sdb.faved_list(me["id"])) >= premium.limit(me["id"], "stickers_faved"):
                return err(400, "STICKERS_TOO_MUCH")
            sdb.add_faved(me["id"], info["id"])
        await push(client, [me["id"]], [{"_": "updateFavedStickers"}])
        return OK

    @on("messages.getSavedGifs")
    async def get_saved_gifs(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        docs = [i for i in (db.get_media_file(d) for d in sdb.saved_gifs_list(me["id"])) if i is not None]
        h = sdb.calc_hash([d["id"] for d in docs])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "messages.savedGifsNotModified"}
        return {"_": "messages.savedGifs", "hash": h, "gifs": [_doc_tl(d) for d in docs]}

    @on("messages.saveGif")
    async def save_gif(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        inp = request.obj.id
        info = db.get_media_file(inp.id) if inp is not None and inp._ == "inputDocument" else None
        if info is None or info["kind"] != "document":
            return err(400, "GIF_ID_INVALID")
        if request.obj.unsave:
            sdb.remove_saved_gif(me["id"], info["id"])
        else:
            sdb.add_saved_gif(me["id"], info["id"])
        await push(client, [me["id"]], [{"_": "updateSavedGifs"}])
        return OK

    # ---- featured ----------------------------------------------------------

    def featured_response(me, kind, hash_, offset=0, limit=100):
        rows = sdb.featured_sets(kind)
        unread = sdb.unread_featured_ids(me["id"], kind)
        h = sdb.calc_hash([sdb.set_hash(r) for r in rows] + unread)
        if hash_ and hash_ == h:
            return {"_": "messages.featuredStickersNotModified", "count": len(rows)}
        page = rows[offset:offset + limit]
        return {
            "_": "messages.featuredStickers", "premium": False, "hash": h, "count": len(rows),
            "sets": [covered_tl(r, me["id"], multi=True) for r in page],
            "unread": [i for i in unread if i in {r["id"] for r in page}],
        }

    @on("messages.getFeaturedStickers")
    async def get_featured_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return featured_response(me, sdb.KIND_STICKERS, request.obj.hash)

    @on("messages.getFeaturedEmojiStickers")
    async def get_featured_emoji_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return featured_response(me, sdb.KIND_EMOJIS, request.obj.hash)

    @on("messages.getOldFeaturedStickers")
    async def get_old_featured_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        return featured_response(me, sdb.KIND_STICKERS, 0, max(o.offset or 0, 0), min(max(o.limit or 100, 1), 100))

    @on("messages.readFeaturedStickers")
    async def read_featured_stickers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        sdb.mark_featured_read(me["id"], list(request.obj.id))
        await push(client, [me["id"]], [{"_": "updateReadFeaturedStickers"}])
        return OK

    # ---- authoring: stickers.* ---------------------------------------------

    @on("stickers.checkShortName")
    async def check_short_name(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        if not sdb.valid_short_name(request.obj.short_name):
            return err(400, "SHORT_NAME_INVALID")
        if sdb.get_set_by_short_name(request.obj.short_name) is not None:
            return err(400, "SHORT_NAME_OCCUPIED")
        return OK

    @on("stickers.suggestShortName")
    async def suggest_short_name(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        title = (request.obj.title or "").strip()
        if not title:
            return err(400, "TITLE_INVALID")
        return {"_": "stickers.suggestedShortName", "short_name": sdb.suggest_short_name(title)}

    @on("stickers.createStickerSet")
    async def create_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        o = request.obj
        owner = helpers.resolve_input_user(o.user_id, me)
        if owner is None:
            return err(400, "USER_ID_INVALID")
        if owner["id"] != me["id"]:
            # Real Telegram only lets a *bot* create sets for another user;
            # this server has no bots, so a user may only create their own.
            return err(400, "USER_ID_INVALID")
        title = (o.title or "").strip()
        if not title or len(title) > sdb.MAX_SET_TITLE:
            return err(400, "PACK_TITLE_INVALID")
        if not sdb.valid_short_name(o.short_name):
            return err(400, "SHORT_NAME_INVALID")
        if sdb.get_set_by_short_name(o.short_name) is not None:
            return err(400, "SHORT_NAME_OCCUPIED")
        kind = sdb.KIND_MASKS if getattr(o, "masks", False) else sdb.KIND_EMOJIS if getattr(o, "emojis", False) else sdb.KIND_STICKERS
        if not o.stickers:
            return err(400, "STICKERS_EMPTY")
        limit = sdb.MAX_EMOJIS_PER_SET if kind == sdb.KIND_EMOJIS else sdb.MAX_STICKERS_PER_SET
        if len(o.stickers) > limit:
            return err(400, "STICKERS_TOO_MUCH")
        items, taken = [], set()
        for it in o.stickers:
            item, e = prepare_item(me, kind, it, taken)
            if e is not None:
                return e
            taken.add(item["document_id"])
            items.append(item)
        thumb_id = None
        thumb = getattr(o, "thumb", None)
        if thumb is not None:
            tinfo = db.get_media_file(thumb.id) if thumb._ == "inputDocument" else None
            if tinfo is None or tinfo["kind"] != "document":
                return err(400, "STICKER_INVALID")
            thumb_id = tinfo["id"]
        row = sdb.create_set(
            me["id"], title, o.short_name, kind, items, thumb_document_id=thumb_id,
            text_color=bool(getattr(o, "text_color", False)),
        )
        sdb.install_set(me["id"], row)
        await push(client, [me["id"]], [{"_": "updateNewStickerSet", "stickerset": full_set_tl(row, me["id"])}])
        return full_set_tl(row, me["id"])

    @on("stickers.addStickerToSet")
    async def add_sticker_to_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row, e = owned_set(request.obj.stickerset, me)
        if e:
            return e
        limit = sdb.MAX_EMOJIS_PER_SET if row["kind"] == sdb.KIND_EMOJIS else sdb.MAX_STICKERS_PER_SET
        if sdb.set_count(row["id"]) >= limit:
            return err(400, "STICKERS_TOO_MUCH")
        item, e = prepare_item(me, row["kind"], request.obj.sticker, set())
        if e:
            return e
        row = sdb.add_item(row["id"], item)
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    def sticker_and_set(inp, me):
        info = _sticker_doc_info(inp)
        if info is None:
            return None, None, err(400, "STICKER_INVALID")
        row = sdb.get_set_for_document(info["id"])
        if row is None or row["owner_id"] != me["id"]:
            return None, None, err(400, "STICKER_INVALID")
        return info, row, None

    @on("stickers.removeStickerFromSet")
    async def remove_sticker_from_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info, row, e = sticker_and_set(request.obj.sticker, me)
        if e:
            return e
        if sdb.set_count(row["id"]) <= 1:
            # An empty set is useless and can't be rendered; delete the set
            # (stickers.deleteStickerSet) instead of removing its last sticker.
            return err(400, "STICKERS_EMPTY")
        row = sdb.remove_item(info["id"])
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.changeStickerPosition")
    async def change_sticker_position(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info, row, e = sticker_and_set(request.obj.sticker, me)
        if e:
            return e
        row = sdb.move_item(info["id"], max(request.obj.position, 0))
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.changeSticker")
    async def change_sticker(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info, row, e = sticker_and_set(request.obj.sticker, me)
        if e:
            return e
        o = request.obj
        emoji = getattr(o, "emoji", None)
        if emoji is not None:
            emoji = emoji.strip()
            if not sdb.looks_like_emoji(emoji):
                return err(400, "STICKER_EMOJI_INVALID")
        keywords = getattr(o, "keywords", None)
        if keywords is not None:
            keywords = keywords[:64]
        mc = getattr(o, "mask_coords", None)
        row = sdb.update_item(
            info["id"], emoji=emoji, keywords=keywords,
            mask_coords=_parse_mask_coords(mc) if (mc is not None and row["kind"] == sdb.KIND_MASKS) else "__keep__",
        )
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.replaceSticker")
    async def replace_sticker(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        info, row, e = sticker_and_set(request.obj.sticker, me)
        if e:
            return e
        item, e = prepare_item(me, row["kind"], request.obj.new_sticker, set())
        if e:
            return e
        row = sdb.replace_item(info["id"], item)
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.renameStickerSet")
    async def rename_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row, e = owned_set(request.obj.stickerset, me)
        if e:
            return e
        title = (request.obj.title or "").strip()
        if not title or len(title) > sdb.MAX_SET_TITLE:
            return err(400, "PACK_TITLE_INVALID")
        row = sdb.rename_set(row["id"], title)
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.setStickerSetThumb")
    async def set_sticker_set_thumb(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row, e = owned_set(request.obj.stickerset, me)
        if e:
            return e
        o = request.obj
        thumb_id = None
        if getattr(o, "thumb_document_id", None):
            item = sdb.get_item(o.thumb_document_id)
            if item is None or item["set_id"] != row["id"]:
                return err(400, "STICKER_INVALID")
            thumb_id = o.thumb_document_id
        elif getattr(o, "thumb", None) is not None:
            tinfo = db.get_media_file(o.thumb.id) if o.thumb._ == "inputDocument" else None
            if tinfo is None or tinfo["kind"] != "document":
                return err(400, "STICKER_INVALID")
            thumb_id = tinfo["id"]
        else:
            return err(400, "STICKER_INVALID")
        row = sdb.set_thumb(row["id"], thumb_id)
        await notify_set_changed(client, row, me)
        return full_set_tl(row, me["id"])

    @on("stickers.deleteStickerSet")
    async def delete_sticker_set(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row, e = owned_set(request.obj.stickerset, me)
        if e:
            return e
        using = sdb.chats_using_set(row["id"])
        installers = sdb.delete_set(row["id"])
        await push(client, set(installers) | {me["id"]}, [{"_": "updateStickerSets", **_kind_flags(row["kind"])}], include_self=True)
        for cid in using:
            chat = db.get_chat(cid)
            if chat is not None:
                member_ids = [p["user_id"] for p in db.get_chat_participants(cid)]
                await push(client, member_ids, [{"_": "updateChannel", "channel_id": cid}], include_self=True)
        return OK

    # ---- emoji keywords (emoji suggestions while typing) -------------------

    def keywords_difference(lang_code: str, from_version: int) -> dict:
        idx = sdb.keyword_index()
        version = 1 + (sdb.calc_hash(
            [zlib.crc32(f"{k}:{''.join(v)}".encode()) for k, v in sorted(idx.items())]
        ) & 0x7FFFFFFF if idx else 0)
        keywords = []
        if from_version < version:
            keywords = [
                TL.from_dict({"_": "emojiKeyword", "keyword": k, "emoticons": v})
                for k, v in sorted(idx.items())
            ]
        return {
            "_": "emojiKeywordsDifference", "lang_code": lang_code,
            "from_version": from_version if keywords else version, "version": version,
            "keywords": keywords,
        }

    @on("messages.getEmojiKeywordsLanguages")
    async def get_emoji_keywords_languages(client, request, session_id):
        """Languages the server can serve emoji keywords for. The keyword index is built from the
        sticker keywords authors set and is the same for every language, so every requested
        language is answered while keywords exist, and none while the index is empty."""
        if current_user(client) is None:
            return unauth
        if not sdb.keyword_index():
            return {"_": "vector", "data": []}
        langs = list(dict.fromkeys(c for c in (request.obj.lang_codes or []) if c))
        return {"_": "vector", "data": [TL.from_dict({"_": "emojiLanguage", "lang_code": c}) for c in langs]}

    @on("messages.getEmojiKeywords")
    async def get_emoji_keywords(client, request, session_id):
        if current_user(client) is None:
            return unauth
        return keywords_difference(request.obj.lang_code or "", 0)

    @on("messages.getEmojiKeywordsDifference")
    async def get_emoji_keywords_difference(client, request, session_id):
        if current_user(client) is None:
            return unauth
        return keywords_difference(request.obj.lang_code or "", request.obj.from_version or 0)

    # ---- group / supergroup sticker set ----------------------------------

    async def set_group_stickers(client, request, emoji: bool):
        me = current_user(client)
        if me is None:
            return unauth
        chat = helpers.resolve_input_channel(request.obj.channel, me)
        if chat is None:
            return err(400, "CHANNEL_INVALID")
        if chat["kind"] != "megagroup":
            return err(400, "MEGAGROUP_REQUIRED")
        rights = db.get_participant_admin_rights(chat["id"], me["id"])
        is_creator = chat["creator_id"] == me["id"]
        if not is_creator and not (db.is_chat_admin(chat["id"], me["id"]) and (rights is None or rights.get("change_info"))):
            return err(400, "CHAT_ADMIN_REQUIRED")
        inp = request.obj.stickerset
        if inp is not None and inp._ == "inputStickerSetEmpty":
            new_id = None
        else:
            row = resolve_set(inp)
            if row is None or row.get("virtual"):
                return err(400, "STICKERSET_INVALID")
            if (row["kind"] == sdb.KIND_EMOJIS) != emoji:
                return err(400, "STICKERSET_INVALID")
            new_id = row["id"]
        current = chat.get("emoji_stickerset_id" if emoji else "stickerset_id")
        if current == new_id:
            return err(400, "CHAT_NOT_MODIFIED")
        def _ref(set_id):
            row_ = sdb.get_set_by_id(set_id) if set_id else None
            return {"id": row_["id"], "access_hash": row_.get("access_hash") or 0} if row_ else None

        prev_ref = _ref(current)
        chat = sdb.set_chat_stickerset(chat["id"], new_id, emoji=emoji)
        chdb.log_event(
            chat["id"], me["id"], "settings",
            "ChangeEmojiStickerSet" if emoji else "ChangeStickerSet",
            {"prev": prev_ref, "new": _ref(new_id)},
        )
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        await helpers.sync_updates(
            client,
            [TL.from_dict({"_": "updateChannel", "channel_id": chat["id"]})],
            helpers.users_tl_for_ids(member_ids, me),
            [TL.from_dict(helpers.to_tl_channel(chat, me["id"]))],
            int(time.time()),
        )
        return OK

    @on("channels.setStickers")
    async def channels_set_stickers(client, request, session_id):
        return await set_group_stickers(client, request, emoji=False)

    @on("channels.setEmojiStickers")
    async def channels_set_emoji_stickers(client, request, session_id):
        return await set_group_stickers(client, request, emoji=True)
