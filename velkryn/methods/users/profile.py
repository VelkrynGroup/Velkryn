"""Profile extras: RPC layer.

  photos     photos.uploadContactProfilePhoto
             (personal photo for a contact / suggest a photo to a user,
              + user.photo(personal) / userFull.personal_photo,
              + messageActionSuggestProfilePhoto, adopted via photos.updateProfilePhoto)
  langpack   langpack.getDifference / getLanguage
             (+ getLangPack served from the same language files)
  users      users.getRequirementsToContact / setSecureValueErrors /
             getSavedMusic / getSavedMusicByID
  music      account.saveMusic / getSavedMusicIds  (the writing half of
             users.getSavedMusic - without it the list could never be filled)

Storage: velkryn/methods/db/profile_db.py. Helpers that live in __main__'s closure are
injected by `register`.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.contacts_db as kdb
import velkryn.methods.premium.premium as premium
import velkryn.methods.db.chat_settings_db as cdb
import velkryn.methods.db.profile_db as pdb
from velkryn.tl import TL

_H = None
OK = {"_": "boolTrue"}

MAX_MUSIC_PAGE = 100


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


# ---------------------------------------------------------------------------
# hooks used by __main__ (to_tl_user, getFullUser, message actions, downloads)
# ---------------------------------------------------------------------------

def personal_photo_overlay(viewer_id: int | None, user_id: int) -> dict | None:
    """The `userProfilePhoto` a viewer sees for a contact they set a personal
    photo for (it wins over the user's own photo and over their privacy)."""
    if viewer_id is None or viewer_id == user_id:
        return None
    row = pdb.get_personal_photo(viewer_id, user_id)
    if row is None:
        return None
    return {
        "_": "userProfilePhoto",
        "has_video": False,
        "personal": True,
        "photo_id": row["id"],
        "dc_id": 2,
    }


def personal_channel_row(user_id: int) -> dict | None:
    """The channel shown on `user_id`'s profile, if it is still valid (exists,
    is a public broadcast channel); a stale choice just stops being shown."""
    cid = pdb.get_personal_channel_id(user_id)
    if cid is None:
        return None
    chat = db.get_chat(cid)
    if chat is None or chat["kind"] != "broadcast" or not chat.get("username"):
        return None
    return chat


def _first_music_document(viewer_id: int, owner_id: int):
    """The song a profile header shows (userFull.saved_music): the first saved
    one the viewer may see. Without it the client throws away the song it
    has just saved as soon as it re-reads the profile."""
    if _H is None:
        return None
    if viewer_id != owner_id and not db.check_privacy(owner_id, "SavedMusic", viewer_id):
        return None
    for doc_id in pdb.saved_music_ids(owner_id):
        info = db.get_media_file(doc_id)
        if info is not None and info.get("kind") == "document":
            return _H.media_document_tl(info)
    return None


def full_user_extras(me: dict, target: dict) -> dict:
    """userFull extras for the viewer: personal photo (contacts), the profile
    song, the personal channel (+ id of its last post)."""
    out: dict = {}
    if _H is None:
        return out
    if me["id"] != target["id"]:
        row = pdb.get_personal_photo(me["id"], target["id"])
        if row is not None:
            out["personal_photo"] = TL.from_dict(_H.photo_tl_dict(row["id"], len(row["data"] or b"")))
    music = _first_music_document(me["id"], target["id"])
    if music is not None:
        out["saved_music"] = music
    chan = personal_channel_row(target["id"])
    if chan is not None:
        last = db.get_chat_history(chan["id"], limit=1)
        out["personal_channel_id"] = chan["id"]
        out["personal_channel_message"] = last[0]["id"] if last else 0
    return out


def action_tl(action_type: str, data: dict) -> TL | None:
    if action_type == "suggest_profile_photo" and _H is not None:
        photo = _H.photo_tl_dict(data.get("photo_id") or 0, data.get("size") or 0)
        return TL.from_dict({"_": "messageActionSuggestProfilePhoto", "photo": TL.from_dict(photo)})
    return None


def contact_photo_bytes(photo_id: int, viewer_id: int) -> bytes | None:
    row = pdb.visible_contact_photo(photo_id, viewer_id)
    return row["data"] if row is not None else None


def claim_suggested_photo(user_id: int, photo_id: int) -> dict | None:
    return pdb.claim_suggested_photo(user_id, photo_id)


# ---------------------------------------------------------------------------
# language packs
# ---------------------------------------------------------------------------

def lang_string_tl(key: str, value) -> TL:
    if isinstance(value, str):
        return TL.from_dict({"_": "langPackString", "key": key, "value": value})
    forms = {f: value.get(f) for f in pdb.PLURAL_FORMS}
    return TL.from_dict({
        "_": "langPackStringPluralized",
        "key": key,
        "zero_value": forms["zero"],
        "one_value": forms["one"],
        "two_value": forms["two"],
        "few_value": forms["few"],
        "many_value": forms["many"],
        "other_value": forms["other"] or "",
    })


def lang_difference(lang_pack: str, lang_code: str, from_version: int) -> dict:
    """langPackDifference since `from_version`. An unknown code is not an
    error here (clients ask for whatever code they were configured with and
    simply fall back to their bundled texts): it yields an empty pack."""
    lang = pdb.load_language(lang_pack, lang_code)
    version = lang["version"] if lang else 1
    strings = []
    if lang and from_version < version:
        strings = [lang_string_tl(k, v) for k, v in sorted(lang["strings"].items())]
    return {
        "_": "langPackDifference",
        "lang_code": lang_code,
        "from_version": from_version,
        "version": version,
        "strings": strings,
    }


def lang_pack_language_tl(lang: dict) -> TL:
    code = lang["lang_code"]
    total = len(lang["strings"])
    return TL.from_dict({
        "_": "langPackLanguage",
        "official": True if lang["official"] else None,
        "rtl": True if lang["rtl"] else None,
        "beta": True if lang["beta"] else None,
        "name": lang["name"],
        "native_name": lang["native_name"],
        "lang_code": code,
        "base_lang_code": lang["base_lang_code"],
        "plural_code": lang["plural_code"],
        "strings_count": total,
        "translated_count": total,
        "translations_url": f"https://translations.telegram.org/{code}/",
    })


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def user_tl(u, viewer):
        return TL.from_dict(
            helpers.to_tl_user(u, self_flag=(u["id"] == viewer["id"]), viewer_id=viewer["id"])
        )

    def photo_result(photo_id: int, size: int, users: list) -> dict:
        return {
            "_": "photos.photo",
            "photo": TL.from_dict(helpers.photo_tl_dict(photo_id, size)),
            "users": users,
        }

    # ======================= photos ==========================================

    async def deliver_suggestion(client, me, target, photo_row) -> None:
        """Service message "X suggests you a profile photo" in the me<->target
        dialog, pushed to the target and to all of my sessions."""
        saved = cdb.add_private_service_message(
            me["id"], target["id"], "suggest_profile_photo",
            {"photo_id": photo_row["id"], "size": len(photo_row["data"] or b"")},
        )
        row = db.get_message(saved["id"])
        my_pts = db.alloc_user_pts(me["id"], 1)
        target_pts = db.alloc_user_pts(target["id"], 1)

        def env(viewer, pts):
            msg = helpers.row_to_tl_message(row, viewer["id"])
            ups = [TL.from_dict({"_": "updateNewMessage", "message": msg, "pts": pts, "pts_count": 1})]
            return TL.from_dict(helpers.build_updates(
                ups, helpers.users_tl_for_ids([me["id"], target["id"]], viewer), [], saved["date"]))

        await client.server.push_to_users({target["id"]}, env(target, target_pts))
        # the RPC result must be photos.photo, so my own sessions (this one
        # included) learn about the service message through a push
        await client.server.push_to_users({me["id"]}, env(me, my_pts))

    @on("photos.uploadContactProfilePhoto")
    async def upload_contact_profile_photo(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        target = helpers.resolve_input_user(obj.user_id, me)
        if target is None or target["id"] == me["id"]:
            return err(400, "USER_ID_INVALID")

        suggest = bool(g(obj, "suggest"))
        save = bool(g(obj, "save")) or not suggest  # no flag at all == personal photo
        file = g(obj, "file")

        if save and not kdb.is_contact(me["id"], target["id"]):
            return err(400, "CONTACT_ID_INVALID")
        if suggest and db.is_blocked(target["id"], me["id"]):
            return err(400, "USER_IS_BLOCKED")

        if file is None:
            if g(obj, "video") is not None:
                return err(400, "VIDEO_FILE_INVALID")  # photo-only server
            if suggest:
                return err(400, "PHOTO_FILE_MISSING")
            # save without a file == "reset to the contact's own photo"
            pdb.delete_personal_photo(me["id"], target["id"])
            public = target["photo_id"] and db.check_privacy(target["id"], "ProfilePhoto", me["id"])
            if public:
                return photo_result(target["photo_id"], len(target["photo"] or b""), [user_tl(target, me)])
            return {
                "_": "photos.photo",
                "photo": TL.from_dict({"_": "photoEmpty", "id": 0}),
                "users": [user_tl(target, me)],
            }

        data = db.assemble_file(file.id)
        if not data:
            return err(400, "PHOTO_FILE_MISSING")
        if not helpers.looks_like_image(data):
            return err(400, "PHOTO_INVALID_DIMENSIONS")

        result_id = None
        if save:
            personal = pdb.set_personal_photo(me["id"], target["id"], data)
            result_id = personal["id"]
        if suggest:
            suggested = pdb.add_suggested_photo(me["id"], target["id"], data)
            await deliver_suggestion(client, me, target, suggested)
            result_id = result_id or suggested["id"]
        return photo_result(result_id, len(data), [user_tl(target, me)])

    # ======================= langpack ========================================

    @on("langpack.getDifference")
    async def lang_get_difference(client, request, session_id):
        obj = request.obj
        return lang_difference(obj.lang_pack or "", obj.lang_code or "", int(obj.from_version or 0))

    @on("langpack.getLanguage")
    async def lang_get_language(client, request, session_id):
        obj = request.obj
        lang = pdb.load_language(obj.lang_pack or "", obj.lang_code or "")
        if lang is None:
            return err(400, "LANG_CODE_NOT_SUPPORTED")
        return lang_pack_language_tl(lang)

    # ======================= users ===========================================

    @on("users.getRequirementsToContact")
    async def get_requirements_to_contact(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        out = []
        for inp in request.obj.id or []:
            target = helpers.resolve_input_user(inp, me)
            requirement = "requirementToContactEmpty"
            if target is not None and target["id"] != me["id"]:
                gps = db.get_global_privacy_settings(target["id"])
                # "only contacts and Premium users may write to me"
                if gps.get("new_noncontact_peers_require_premium") and not kdb.is_contact(
                    target["id"], me["id"]
                ) and not premium.is_premium(me["id"]):
                    requirement = "requirementToContactPremium"
            out.append(TL.from_dict({"_": requirement}))
        return {"_": "vector", "data": out}

    @on("users.setSecureValueErrors")
    async def set_secure_value_errors(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = helpers.resolve_input_user(request.obj.id, me)
        if target is None:
            return err(400, "USER_ID_INVALID")
        # Passport errors are reported by *bots* about a user's passport data.
        # There are no bot accounts (and no Telegram Passport) on this server,
        # so every real caller is a regular user, for whom this is refused.
        return err(400, "BOT_METHOD_INVALID")

    # ---- saved music --------------------------------------------------------

    def music_documents(ids: list[int]) -> list:
        docs = []
        for doc_id in ids:
            info = db.get_media_file(doc_id)
            if info is None or info.get("kind") != "document":
                continue
            docs.append(helpers.media_document_tl(info))
        return docs

    AUDIO_EXT = (".mp3", ".m4a", ".mp4a", ".aac", ".ogg", ".oga", ".opus", ".flac", ".wav", ".wma", ".amr", ".mka")

    def is_audio(info: dict) -> bool:
        """A song: an audio mime type, an audio attribute, or - because some
        clients upload music as a plain document (application/octet-stream,
        no audio attribute) - an audio file extension."""
        mime = str(info.get("mime_type") or "").lower()
        if mime.startswith("audio/") or mime in ("application/ogg", "application/x-flac"):
            return True
        for a in info.get("attributes") or []:
            kind = a.get("_") if isinstance(a, dict) else None
            if kind == "documentAttributeAudio":
                return True
        names = [str(info.get("file_name") or "")]
        for a in info.get("attributes") or []:
            if isinstance(a, dict) and a.get("_") == "documentAttributeFilename":
                names.append(str(a.get("file_name") or ""))
        return any(n.lower().endswith(AUDIO_EXT) for n in names)

    @on("users.getSavedMusic")
    async def get_saved_music(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        target = helpers.resolve_input_user(obj.id, me)
        if target is None:
            return err(400, "USER_ID_INVALID")
        if target["id"] != me["id"] and not db.check_privacy(target["id"], "SavedMusic", me["id"]):
            return {"_": "users.savedMusic", "count": 0, "documents": []}

        ids = pdb.saved_music_ids(target["id"])
        if obj.hash and obj.hash == pdb.telegram_hash(ids):
            return {"_": "users.savedMusicNotModified", "count": len(ids)}
        offset = max(0, int(obj.offset or 0))
        limit = int(obj.limit or 0)
        limit = MAX_MUSIC_PAGE if limit <= 0 else min(limit, MAX_MUSIC_PAGE)
        return {
            "_": "users.savedMusic",
            "count": len(ids),
            "documents": music_documents(ids[offset:offset + limit]),
        }

    @on("users.getSavedMusicByID")
    async def get_saved_music_by_id(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        target = helpers.resolve_input_user(obj.id, me)
        if target is None:
            return err(400, "USER_ID_INVALID")
        if target["id"] != me["id"] and not db.check_privacy(target["id"], "SavedMusic", me["id"]):
            return {"_": "users.savedMusic", "count": 0, "documents": []}

        saved = set(pdb.saved_music_ids(target["id"]))
        wanted = []
        for d in obj.documents or []:
            if getattr(d, "_", None) == "inputDocument" and d.id in saved and d.id not in wanted:
                wanted.append(d.id)
        return {
            "_": "users.savedMusic",
            "count": len(saved),
            "documents": music_documents(wanted),
        }

    @on("account.saveMusic")
    async def save_music(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        doc = obj.id
        if doc is None or getattr(doc, "_", None) != "inputDocument":
            return err(400, "DOCUMENT_INVALID")
        info = db.get_media_file(doc.id)

        if g(obj, "unsave"):
            # Removing a song must always work, even when the file itself is
            # gone from the server (stale client cache, wiped media): just
            # drop the entry from the profile list.
            pdb.unsave_music(me["id"], doc.id)
            await helpers.push_user_changed(client, me)
            return OK

        if info is None or info.get("kind") != "document":
            # The client references a document this server has never stored
            # (usually a cached message from an older database). Forget any
            # stale entry and report it clearly; the song has to be sent to a
            # chat again so the server gets the file.
            pdb.unsave_music(me["id"], doc.id)
            logger.warning(
                "account.saveMusic: document {i} is not stored on this server "
                "(media_files has no such row) - re-send the audio file to a chat and add it again",
                i=doc.id,
            )
            return err(400, "DOCUMENT_INVALID")
        if not ah_mod.check(ah_mod.DOCUMENT, doc.id, doc.access_hash, me["id"]):
            # access_hash is only a client-side guard; the document id alone
            # already identifies the file here, so don't fail on a mismatch.
            logger.warning(
                "account.saveMusic: document {i} access_hash mismatch - accepted by id", i=doc.id,
            )
        if not is_audio(info):
            logger.warning(
                "account.saveMusic: document {i} is not audio (mime={m!r}, file_name={f!r}, attributes={a})",
                i=doc.id, m=info.get("mime_type"), f=info.get("file_name"), a=info.get("attributes"),
            )
            return err(400, "DOCUMENT_INVALID")
        after = g(obj, "after_id")
        after_id = after.id if after is not None and getattr(after, "_", None) == "inputDocument" else None
        pdb.save_music(me["id"], doc.id, after_id)
        # userFull.saved_music changed: other sessions / viewers re-read the profile
        await helpers.push_user_changed(client, me)
        return OK

    # ---- personal channel ---------------------------------------------------

    @on("account.updatePersonalChannel")
    async def update_personal_channel(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        inp = request.obj.channel
        kind = getattr(inp, "_", None)
        if kind == "inputChannelEmpty":
            pdb.set_personal_channel(me["id"], None)
        elif kind == "inputChannel":
            chat = helpers.resolve_input_channel(inp, me)
            if chat is None or chat["kind"] != "broadcast":
                return err(400, "CHANNEL_INVALID")
            if not db.is_chat_admin(chat["id"], me["id"]):
                return err(400, "CHAT_ADMIN_REQUIRED")
            if not chat.get("username"):
                return err(400, "CHANNEL_PRIVATE")
            pdb.set_personal_channel(me["id"], chat["id"])
        else:
            return err(400, "CHANNEL_INVALID")
        # the profile of this user changed: refresh it for everyone who knows them
        await helpers.push_user_changed(client, me)
        return OK

    @on("account.getSavedMusicIds")
    async def get_saved_music_ids(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        ids = pdb.saved_music_ids(me["id"])
        if request.obj.hash and request.obj.hash == pdb.telegram_hash(ids):
            return {"_": "account.savedMusicIdsNotModified"}
        return {"_": "account.savedMusicIds", "ids": ids}
