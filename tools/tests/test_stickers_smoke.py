"""Smoke test for the sticker system (stickers.*, messages.*Sticker*, ...).

Drives the real handler functions with requests that are first *serialized
and parsed again* through the TL codec (so the fields look exactly like they
do when a real client sends them) and round-trips every response through the
codec too (so a response that doesn't match the schema fails here instead of
crashing a client). Uses its own throwaway sqlite database and never binds a
socket.

Run with:  DISABLE_HR=1 python3 tools/test_stickers_smoke.py
"""
import velkryn.access_hash as _AH
from ah_shim import fix as _ah_fix
import asyncio
import gzip
import os
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_stickers_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.db.sticker_db as sdb
from velkryn.tl import TL


class FakeClient:
    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


# --- tiny fake sticker files -------------------------------------------------

def fake_webp(w=512, h=512, pad=200):
    bits = (w - 1) | ((h - 1) << 14)
    body = b"VP8L" + (5 + pad).to_bytes(4, "little") + b"\x2f" + bits.to_bytes(4, "little") + b"\x00" * pad
    return b"RIFF" + (4 + len(body)).to_bytes(4, "little") + b"WEBP" + body


def fake_tgs():
    return gzip.compress(b'{"v":"5.5.2","fr":60,"w":512,"h":512,"layers":[]}')


def fake_webm():
    return b"\x1a\x45\xdf\xa3" + b"\x00" * 300


async def run():
    await m.main()
    pilt = captured["pilt"]

    pushed = []

    async def fake_push(user_ids, payload, exclude_client=None, **kw):
        pushed.append((set(user_ids), payload, exclude_client))

    pilt.push_to_users = fake_push

    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def roundtrip(result):
        """Serialize a handler result and parse it back - proves it's valid TL."""
        if isinstance(result, dict):
            result = TL.from_dict(result)
        return TL.decode(BytesIO(TL.encode(result)))

    from velkryn.tl.generated import NAME_MAP
    from velkryn.tl.types import FlagsOf

    def fill(o):
        """Give every dict its `flags` words (the codec wants them present)."""
        if isinstance(o, dict) and "_" in o:
            for f, t in NAME_MAP[o["_"]].get("params", {}).items():
                if isinstance(t, FlagsOf):
                    o.setdefault(t.param, 0)
            for v in o.values():
                fill(v)
        elif isinstance(o, list):
            for v in o:
                fill(v)
        return o

    async def call(client, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, client)))))
        res = await pilt.handlers[name][0](client, Msg(req), 1)
        assert res is not None, f"{name}: no result"
        if isinstance(res, dict) and res.get("_") == "rpc_error":
            return TL.from_dict(res)
        return roundtrip(res)

    def is_err(res, message):
        return res._ == "rpc_error" and res.error_message == message

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="B")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    ca = FakeClient(pilt, 111)
    cb = FakeClient(pilt, 222)
    db.send_message(from_user_id=alice["id"], to_user_id=bob["id"], text="hi")

    file_counter = [1000]

    async def upload_doc(client, data, mime, attrs=None, stickers=None):
        """saveFilePart-equivalent + messages.uploadMedia -> InputDocument dict."""
        file_counter[0] += 1
        fid = file_counter[0]
        db.save_file_part(fid, 0, data)
        res = await call(
            client, "messages.uploadMedia",
            peer={"_": "inputPeerSelf"},
            media={
                "_": "inputMediaUploadedDocument",
                "file": {"_": "inputFile", "id": fid, "parts": 1, "name": "s", "md5_checksum": ""},
                "mime_type": mime,
                "attributes": attrs or [{"_": "documentAttributeFilename", "file_name": "s"}],
                **({"stickers": stickers} if stickers else {}),
            },
        )
        assert res._ == "messageMediaDocument", res
        d = res.document
        return {"_": "inputDocument", "id": d.id, "access_hash": d.access_hash, "file_reference": b""}

    def item(doc, emoji, keywords=None):
        d = {"_": "inputStickerSetItem", "document": doc, "emoji": emoji}
        if keywords:
            d["keywords"] = keywords
        return d

    # ---------------------------------------------------------------- create
    d1 = await upload_doc(ca, fake_webp(), "image/webp")
    d2 = await upload_doc(ca, fake_webp(), "image/webp")
    d3 = await upload_doc(ca, fake_webp(), "image/webp")

    res = await call(ca, "stickers.checkShortName", short_name="bad name")
    check("checkShortName rejects spaces", is_err(res, "SHORT_NAME_INVALID"))
    res = await call(ca, "stickers.checkShortName", short_name="cats")
    check("checkShortName accepts a free name", res._ == "boolTrue")
    res = await call(ca, "stickers.suggestShortName", title="My Cool Cats!")
    check("suggestShortName slugifies", res._ == "stickers.suggestedShortName" and res.short_name == "My_Cool_Cats")

    create = lambda **kw: call(
        ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Cats",
        short_name="cats", stickers=[item(d1, "\U0001f431", "cat,kitty"), item(d2, "\U0001f63a")], **kw
    )
    res = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Cats",
                     short_name="cats", stickers=[])
    check("create with no stickers -> STICKERS_EMPTY", is_err(res, "STICKERS_EMPTY"))
    res = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Cats",
                     short_name="cats", stickers=[item(d1, "abc")])
    check("non-emoji -> STICKER_EMOJI_INVALID", is_err(res, "STICKER_EMOJI_INVALID"))
    junk = await upload_doc(ca, b"not a sticker at all" * 5, "application/octet-stream")
    res = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Cats",
                     short_name="cats", stickers=[item(junk, "\U0001f431")])
    check("junk file -> STICKER_FILE_INVALID", is_err(res, "STICKER_FILE_INVALID"))
    big = await upload_doc(ca, fake_webp(1024, 1024), "image/webp")
    res = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Cats",
                     short_name="cats", stickers=[item(big, "\U0001f431")])
    check("1024px sticker -> STICKER_PNG_DIMENSIONS", is_err(res, "STICKER_PNG_DIMENSIONS"))
    res = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUser", "user_id": bob["id"], "access_hash": 0},
                     title="Cats", short_name="cats", stickers=[item(d1, "\U0001f431")])
    check("can't create a set for someone else", is_err(res, "USER_ID_INVALID"))

    pushed.clear()
    res = await create()
    check("createStickerSet returns messages.stickerSet", res._ == "messages.stickerSet")
    check("set has 2 documents / count 2", len(res.documents) == 2 and res.set.count == 2)
    check("creator flag + installed for creator", res.set.creator and res.set.installed_date)
    set_id, set_hash_ = res.set.id, res.set.access_hash
    sticker_attr = [a for a in res.documents[0].attributes if a._ == "documentAttributeSticker"]
    check("document carries sticker attr pointing at the set",
          len(sticker_attr) == 1 and sticker_attr[0].stickerset.id == set_id and sticker_attr[0].alt == "\U0001f431")
    check("packs map emoji -> documents", {p.emoticon for p in res.packs} == {"\U0001f431", "\U0001f63a"})
    check("keywords returned", len(res.keywords) == 1 and res.keywords[0].keyword == ["cat", "kitty"])
    check("updateNewStickerSet pushed to creator's other sessions",
          any(alice["id"] in p[0] and p[1].updates[0]._ == "updateNewStickerSet" for p in pushed))

    res = await call(ca, "stickers.checkShortName", short_name="CATS")
    check("short names are case-insensitively unique", is_err(res, "SHORT_NAME_OCCUPIED"))

    # ------------------------------------------------------- reading / install
    res = await call(ca, "messages.getAllStickers", hash=0)
    check("alice sees her set in getAllStickers", res._ == "messages.allStickers" and [s.id for s in res.sets] == [set_id])
    h = res.hash
    res = await call(ca, "messages.getAllStickers", hash=h)
    check("getAllStickers with current hash -> NotModified", res._ == "messages.allStickersNotModified")
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("bob has none installed", res._ == "messages.allStickers" and res.sets == [])

    res = await call(cb, "messages.getStickerSet", stickerset={"_": "inputStickerSetShortName", "short_name": "Cats"}, hash=0)
    check("getStickerSet by short name (any user)", res._ == "messages.stickerSet" and len(res.documents) == 2)
    check("not installed for bob", not res.set.installed_date and not res.set.creator)
    res2 = await call(cb, "messages.getStickerSet",
                      stickerset={"_": "inputStickerSetID", "id": set_id, "access_hash": set_hash_}, hash=res.set.hash)
    check("getStickerSet with current hash -> NotModified", res2._ == "messages.stickerSetNotModified")
    res2 = await call(cb, "messages.getStickerSet",
                      stickerset={"_": "inputStickerSetID", "id": set_id, "access_hash": 1}, hash=0)
    check("wrong access_hash -> STICKERSET_INVALID", is_err(res2, "STICKERSET_INVALID"))
    res2 = await call(cb, "messages.getStickerSet", stickerset={"_": "inputStickerSetShortName", "short_name": "nope"}, hash=0)
    check("unknown short name -> STICKERSET_INVALID", is_err(res2, "STICKERSET_INVALID"))
    res2 = await call(cb, "messages.getStickerSet", stickerset={"_": "inputStickerSetShortName", "short_name": "RestrictedEmoji"}, hash=0)
    check("RestrictedEmoji (asked by name at startup) answers with an empty official set, no retry storm",
          res2._ == "messages.stickerSet" and res2.set.official and res2.documents == [])
    res2 = await call(cb, "messages.getStickerSet", stickerset={"_": "inputStickerSetAnimatedEmoji"}, hash=0)
    check("built-in animated emoji set answers (empty)", res2._ == "messages.stickerSet" and res2.set.official and res2.documents == [])

    pushed.clear()
    inp_set = {"_": "inputStickerSetID", "id": set_id, "access_hash": set_hash_}
    res = await call(cb, "messages.installStickerSet", stickerset=inp_set, archived=False)
    check("installStickerSet -> Success", res._ == "messages.stickerSetInstallResultSuccess")
    check("updateNewStickerSet pushed to bob's other sessions",
          any(bob["id"] in p[0] and p[1].updates[0]._ == "updateNewStickerSet" for p in pushed))
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("bob sees it installed now", [s.id for s in res.sets] == [set_id] and res.sets[0].installed_date)

    # --------------------------------------------------------- by emoji / search
    res = await call(cb, "messages.getStickers", emoticon="\U0001f431\ufe0f", hash=0)
    check("getStickers by emoji (variation selector ignored)", res._ == "messages.stickers" and len(res.stickers) == 1)
    res = await call(cb, "messages.searchStickers", q="kitty", emoticon="", lang_code=[], offset=0, limit=10, hash=0)
    check("searchStickers by keyword", res._ == "messages.foundStickers" and len(res.stickers) == 1)
    res = await call(cb, "messages.searchStickerSets", q="cat", hash=0)
    check("searchStickerSets by title", res._ == "messages.foundStickerSets" and len(res.sets) == 1)

    # ------------------------------------------------------------- sending one
    sticker_doc = res_doc = None
    full = await call(cb, "messages.getStickerSet", stickerset=inp_set, hash=0)
    doc0 = full.documents[0]
    in_doc = {"_": "inputDocument", "id": doc0.id, "access_hash": doc0.access_hash, "file_reference": b""}
    pushed.clear()
    res = await call(
        cb, "messages.sendMedia", peer={"_": "inputPeerUser", "user_id": alice["id"], "access_hash": 0},
        media={"_": "inputMediaDocument", "id": in_doc}, message="", random_id=777, update_stickersets_order=True,
    )
    check("sendMedia with a sticker document works", res._ in ("updates", "updateShortSentMessage"))
    row = db.find_message_by_random_id(bob["id"], 777)
    check("message stored with media_kind sticker", row is not None and row["media_kind"] == "sticker")
    if res._ == "updates":
        msg = [u.message for u in res.updates if u._ == "updateNewMessage"][0]
        check("message media is a sticker document",
              msg.media._ == "messageMediaDocument"
              and any(a._ == "documentAttributeSticker" for a in msg.media.document.attributes))

    # ------------------------------------------------------- recent / faved
    res = await call(cb, "messages.saveRecentSticker", id=in_doc, unsave=False)
    check("saveRecentSticker", res._ == "boolTrue")
    res = await call(cb, "messages.getRecentStickers", hash=0)
    check("getRecentStickers returns it", res._ == "messages.recentStickers" and [d.id for d in res.stickers] == [doc0.id]
          and len(res.dates) == 1 and res.packs and res.packs[0].emoticon)
    res2 = await call(cb, "messages.getRecentStickers", hash=res.hash)
    check("recent NotModified on same hash", res2._ == "messages.recentStickersNotModified")
    res = await call(cb, "messages.saveRecentSticker", id={"_": "inputDocument", "id": 5, "access_hash": 0, "file_reference": b""}, unsave=False)
    check("saveRecentSticker with junk id -> STICKER_ID_INVALID", is_err(res, "STICKER_ID_INVALID"))
    res = await call(cb, "messages.clearRecentStickers")
    res = await call(cb, "messages.getRecentStickers", hash=0)
    check("clearRecentStickers empties it", res.stickers == [])

    res = await call(cb, "messages.faveSticker", id=in_doc, unfave=False)
    res = await call(cb, "messages.getFavedStickers", hash=0)
    check("faveSticker/getFavedStickers", res._ == "messages.favedStickers" and [d.id for d in res.stickers] == [doc0.id])
    res = await call(cb, "messages.faveSticker", id=in_doc, unfave=True)
    res = await call(cb, "messages.getFavedStickers", hash=0)
    check("unfave removes it", res.stickers == [])

    # faved limit
    many = []
    for i in range(sdb.MAX_FAVED_STICKERS + 1):
        many.append(await upload_doc(cb, fake_webp(), "image/webp"))
    bobset = await call(cb, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Bob pack",
                        short_name="bobpack", stickers=[item(x, "\U0001f600") for x in many])
    check("bob created his own set with 6 stickers", bobset._ == "messages.stickerSet" and bobset.set.count == 6)
    last = None
    for d in bobset.documents:
        r = await call(cb, "messages.faveSticker", id={"_": "inputDocument", "id": d.id, "access_hash": d.access_hash, "file_reference": b""}, unfave=False)
        last = r
    check("faving past the limit -> STICKERS_TOO_MUCH", is_err(last, "STICKERS_TOO_MUCH"))

    # --------------------------------------------------------- order / archive
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("newest install is on top", [s.id for s in res.sets][0] == bobset.set.id)
    pushed.clear()
    res = await call(cb, "messages.reorderStickerSets", order=[set_id, bobset.set.id])
    check("reorderStickerSets", res._ == "boolTrue")
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("order applied", [s.id for s in res.sets] == [set_id, bobset.set.id])
    check("updateStickerSetsOrder pushed",
          any(p[1].updates[0]._ == "updateStickerSetsOrder" and p[1].updates[0].order == [set_id, bobset.set.id] for p in pushed))

    res = await call(cb, "messages.toggleStickerSets", archive=True, stickersets=[inp_set])
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("archived set leaves the active list", [s.id for s in res.sets] == [bobset.set.id])
    res = await call(cb, "messages.getArchivedStickers", offset_id=0, limit=10)
    check("getArchivedStickers lists it", res._ == "messages.archivedStickers" and res.count == 1 and res.sets[0].set.id == set_id)
    res = await call(cb, "messages.toggleStickerSets", unarchive=True, stickersets=[inp_set])
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("unarchive brings it back", set_id in [s.id for s in res.sets])
    res = await call(cb, "messages.uninstallStickerSet", stickerset=inp_set)
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("uninstallStickerSet removes it", [s.id for s in res.sets] == [bobset.set.id])
    res = await call(cb, "messages.installStickerSet", stickerset=inp_set, archived=False)

    # -------------------------------------------------------------- featured
    res = await call(cb, "messages.getFeaturedStickers", hash=0)
    check("no featured sets by default", res._ == "messages.featuredStickers" and res.count == 0)
    sdb.set_featured(bobset.set.id, True)
    res = await call(ca, "messages.getFeaturedStickers", hash=0)
    check("featured set listed (multi covered) with unread", res.count == 1 and res.sets[0]._ == "stickerSetMultiCovered"
          and res.unread == [bobset.set.id])
    res = await call(ca, "messages.readFeaturedStickers", id=[bobset.set.id])
    res = await call(ca, "messages.getFeaturedStickers", hash=0)
    check("readFeaturedStickers clears unread", res.unread == [])
    res = await call(ca, "messages.getOldFeaturedStickers", offset=0, limit=10, hash=0)
    check("getOldFeaturedStickers", res._ == "messages.featuredStickers" and res.count == 1)

    # ------------------------------------------------- editing (alice's set)
    d4 = await upload_doc(ca, fake_tgs(), "application/x-tgsticker")
    pushed.clear()
    res = await call(ca, "stickers.addStickerToSet", stickerset=inp_set, sticker=item(d4, "\U0001f408"))
    check("addStickerToSet", res._ == "messages.stickerSet" and res.set.count == 3)
    check("installers told to reload (bob and alice)", any({alice["id"], bob["id"]} <= p[0] and p[1].updates[0]._ == "updateStickerSets" for p in pushed))
    res2 = await call(cb, "stickers.addStickerToSet", stickerset=inp_set, sticker=item(await upload_doc(cb, fake_webp(), "image/webp"), "\U0001f600"))
    check("non-owner can't edit the set", is_err(res2, "STICKERSET_INVALID"))
    res2 = await call(ca, "stickers.addStickerToSet", stickerset=inp_set, sticker=item(d4, "\U0001f408"))
    check("a document can't be in a set twice", is_err(res2, "STICKER_INVALID"))

    tgs_doc = [d for d in res.documents if d.mime_type == "application/x-tgsticker"][0]
    in_tgs = {"_": "inputDocument", "id": tgs_doc.id, "access_hash": tgs_doc.access_hash, "file_reference": b""}
    res = await call(ca, "stickers.changeStickerPosition", sticker=in_tgs, position=0)
    check("changeStickerPosition", res.documents[0].id == tgs_doc.id)
    res = await call(ca, "stickers.changeSticker", sticker=in_tgs, emoji="\U0001f981", keywords="lion")
    lion = [a for a in [d for d in res.documents if d.id == tgs_doc.id][0].attributes if a._ == "documentAttributeSticker"][0]
    check("changeSticker updates alt + keywords", lion.alt == "\U0001f981" and res.keywords[0].keyword == ["lion"])
    res = await call(ca, "stickers.renameStickerSet", stickerset=inp_set, title="Big Cats")
    check("renameStickerSet", res.set.title == "Big Cats")
    res = await call(ca, "stickers.setStickerSetThumb", stickerset=inp_set, thumb_document_id=tgs_doc.id)
    check("setStickerSetThumb (from a member)", res.set.thumb_document_id == tgs_doc.id and res.set.thumbs)
    d5 = await upload_doc(ca, fake_webp(), "image/webp")
    res = await call(ca, "stickers.replaceSticker", sticker=in_tgs, new_sticker=item(d5, "\U0001f405"))
    check("replaceSticker swaps at same position", res.documents[0].id != tgs_doc.id and res.set.count == 3
          and res.set.thumb_document_id is None)
    victim = res.documents[-1]
    res = await call(ca, "stickers.removeStickerFromSet", sticker={"_": "inputDocument", "id": victim.id, "access_hash": victim.access_hash, "file_reference": b""})
    check("removeStickerFromSet", res.set.count == 2 and victim.id not in [d.id for d in res.documents])

    # ------------------------------------------------------------- file access
    res = await call(cb, "upload.getFile", location={"_": "inputDocumentFileLocation", "id": doc0.id, "access_hash": doc0.access_hash,
                                                    "file_reference": b"", "thumb_size": ""}, offset=0, limit=1024 * 1024, precise=False, cdn_supported=False)
    check("upload.getFile serves the sticker", res._ == "upload.file" and res.bytes == fake_webp() or (res._ == "upload.file" and len(res.bytes) > 100))
    res = await call(cb, "upload.getFile", location={"_": "inputDocumentFileLocation", "id": doc0.id, "access_hash": doc0.access_hash,
                                                    "file_reference": b"", "thumb_size": "m"}, offset=0, limit=1024 * 1024, precise=False, cdn_supported=False)
    check("thumb_size request for a static sticker falls back to the image", res._ == "upload.file")
    res = await call(cb, "upload.getFile", location={"_": "inputStickerSetThumb", "stickerset": inp_set, "thumb_version": 1},
                     offset=0, limit=1024 * 1024, precise=False, cdn_supported=False)
    check("upload.getFile serves the set thumb (first sticker)", res._ == "upload.file" and len(res.bytes) > 0)

    # ------------------------------------------------- custom emoji / attached / gifs
    e1 = await upload_doc(ca, fake_webp(100, 100), "image/webp")
    emoset = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Emo", short_name="emo_pack",
                        emojis=True, stickers=[item(e1, "\U0001f31f")])
    check("custom emoji set created", emoset._ == "messages.stickerSet" and emoset.set.emojis
          and any(a._ == "documentAttributeCustomEmoji" for a in emoset.documents[0].attributes))
    res = await call(ca, "messages.getEmojiStickers", hash=0)
    check("getEmojiStickers lists emoji sets only", [s.id for s in res.sets] == [emoset.set.id])
    res = await call(ca, "messages.getAllStickers", hash=0)
    check("...and getAllStickers doesn't", emoset.set.id not in [s.id for s in res.sets])
    res = await call(ca, "messages.getCustomEmojiDocuments", document_id=[emoset.documents[0].id, 12345])
    check("getCustomEmojiDocuments (known + unknown)", res._ == "vector" and res.data[0]._ == "document" and res.data[1]._ == "documentEmpty")

    sticker_in = [{"_": "inputDocument", "id": doc0.id, "access_hash": doc0.access_hash, "file_reference": b""}]
    file_counter[0] += 1
    db.save_file_part(file_counter[0], 0, b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"\xff\xd9")
    up = await call(ca, "messages.uploadMedia", peer={"_": "inputPeerSelf"},
                    media={"_": "inputMediaUploadedPhoto", "file": {"_": "inputFile", "id": file_counter[0], "parts": 1, "name": "p", "md5_checksum": ""},
                           "stickers": sticker_in})
    check("photo uploaded with attached stickers has_stickers", up._ == "messageMediaPhoto" and up.photo.has_stickers)
    res = await call(ca, "messages.getAttachedStickers", media={"_": "inputStickeredMediaPhoto",
                     "id": {"_": "inputPhoto", "id": up.photo.id, "access_hash": up.photo.access_hash, "file_reference": b""}})
    check("getAttachedStickers returns the sticker's set", res._ == "vector" and len(res.data) == 1)

    gif = await upload_doc(ca, b"GIF89a" + b"\x00" * 50, "video/mp4", attrs=[{"_": "documentAttributeAnimated"}])
    res = await call(ca, "messages.saveGif", id=gif, unsave=False)
    res = await call(ca, "messages.getSavedGifs", hash=0)
    check("saveGif/getSavedGifs", res._ == "messages.savedGifs" and len(res.gifs) == 1)
    res2 = await call(ca, "messages.getSavedGifs", hash=res.hash)
    check("savedGifs NotModified", res2._ == "messages.savedGifsNotModified")

    # ------------------------------------------------------------- my stickers
    res = await call(ca, "messages.getMyStickers", offset_id=0, limit=10)
    check("getMyStickers lists sets I created", res._ == "messages.myStickers" and res.count == 2)

    # ---------------------------------------------------------------- deletion
    pushed.clear()
    res = await call(cb, "stickers.deleteStickerSet", stickerset=inp_set)
    check("non-owner can't delete", is_err(res, "STICKERSET_INVALID"))
    res = await call(ca, "stickers.deleteStickerSet", stickerset=inp_set)
    check("deleteStickerSet", res._ == "boolTrue")
    check("installers told", any(bob["id"] in p[0] and p[1].updates[0]._ == "updateStickerSets" for p in pushed))
    res = await call(cb, "messages.getAllStickers", hash=0)
    check("bob no longer has it", set_id not in [s.id for s in res.sets])
    res = await call(cb, "messages.getStickerSet", stickerset=inp_set, hash=0)
    check("getStickerSet -> STICKERSET_INVALID after deletion", is_err(res, "STICKERSET_INVALID"))
    hist = db.get_message(row["id"]) if row else None
    from velkryn.__main__ import main as _  # noqa: F401  (keep import style parity)
    check("sticker in old message history still downloadable",
          db.get_media_file(doc0.id) is not None and db.get_media_data(doc0.id))

    # ------------------------------------------------- emoji keywords & misc
    res = await call(ca, "messages.getEmojiKeywords", lang_code="ru-RU")
    check("getEmojiKeywords answers (empty when no keywords)", res._ == "emojiKeywordsDifference" and res.keywords == [])
    kd = await upload_doc(ca, fake_webp(), "image/webp")
    await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Kw", short_name="kw_pack",
               stickers=[item(kd, "\U0001f436", "dog, puppy")])
    res = await call(ca, "messages.getEmojiKeywords", lang_code="en")
    kws = {k.keyword: k.emoticons for k in res.keywords}
    check("getEmojiKeywords serves sticker keywords", kws.get("dog") == ["\U0001f436"] and kws.get("puppy") == ["\U0001f436"])
    res2 = await call(ca, "messages.getEmojiKeywordsDifference", lang_code="en", from_version=res.version)
    check("Difference with current version is empty", res2.keywords == [] and res2.version == res.version)
    res = await call(ca, "payments.getStarsStatus", ton=True, peer={"_": "inputPeerSelf"})
    check("getStarsStatus (TON) zero balance", res._ == "payments.starsStatus" and res.balance._ == "starsTonAmount")
    res = await call(ca, "payments.getStarsStatus", peer={"_": "inputPeerSelf"})
    check("getStarsStatus (Stars) zero balance", res.balance._ == "starsAmount" and res.balance.amount == 0)
    res = await call(ca, "messages.getAvailableEffects", hash=0)
    check("getAvailableEffects empty", res._ == "messages.availableEffects" and res.effects == [])
    res = await call(ca, "messages.getMessagesReactions", peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": 0}, id=[1, 2])
    check("getMessagesReactions -> empty Updates", res._ == "updates" and res.updates == [])
    pilt.clients["111"] = [ca]
    ochat = db.create_channel(alice["id"], "Online test", megagroup=True)
    db.add_chat_user(ochat["id"], bob["id"], alice["id"])
    ochat = db.get_chat(ochat["id"])
    res = await call(ca, "messages.getOnlines", peer={"_": "inputPeerChannel", "channel_id": ochat["id"], "access_hash": ochat["access_hash"] or 0})
    check("getOnlines counts live members (only alice connected)", res._ == "chatOnlines" and res.onlines == 1)

    # ------------------------------------------------- group sticker set + bans
    try:
        chat = db.create_channel(alice["id"], "Group", megagroup=True)
        db.add_chat_user(chat["id"], bob["id"], alice["id"])
        chat = db.get_chat(chat["id"])
    except Exception as e:  # signature differs between versions - report, don't hide
        chat = None
        print("   (group part skipped: couldn't create chat:", e, ")")
    if chat is not None:
        gs = await call(ca, "stickers.createStickerSet", user_id={"_": "inputUserSelf"}, title="Group pack",
                        short_name="group_pack", stickers=[item(await upload_doc(ca, fake_webp(), "image/webp"), "\U0001f44d")])
        chan = {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"] or 0}
        res = await call(cb, "channels.setStickers", channel=chan,
                         stickerset={"_": "inputStickerSetID", "id": gs.set.id, "access_hash": gs.set.access_hash})
        check("member can't set group stickers", is_err(res, "CHAT_ADMIN_REQUIRED"))
        res = await call(ca, "channels.setStickers", channel=chan,
                         stickerset={"_": "inputStickerSetID", "id": gs.set.id, "access_hash": gs.set.access_hash})
        check("admin sets group stickers", res._ == "boolTrue")
        full = await call(cb, "channels.getFullChannel", channel=chan)
        check("channelFull.stickerset reflects it", full.full_chat.stickerset is not None and full.full_chat.stickerset.id == gs.set.id)
        res = await call(ca, "channels.setStickers", channel=chan, stickerset={"_": "inputStickerSetEmpty"})
        check("clearing works", res._ == "boolTrue")
        db.set_chat_default_banned_rights(chat["id"], {"send_stickers": True})
        gdoc = gs.documents[0]
        res = await call(cb, "messages.sendMedia", peer={"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"] or 0},
                         media={"_": "inputMediaDocument", "id": {"_": "inputDocument", "id": gdoc.id, "access_hash": db.get_media_file(gdoc.id)["access_hash"], "file_reference": b""}},
                         message="", random_id=888)
        check("send_stickers ban blocks stickers", is_err(res, "CHAT_SEND_STICKERS_FORBIDDEN"))

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(run())
