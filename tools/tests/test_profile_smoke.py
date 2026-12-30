"""Smoke test for photos.uploadContactProfilePhoto, langpack.getDifference /
getLanguage (+ getLangPack), users.getRequirementsToContact / setSecureValueErrors /
getSavedMusic / getSavedMusicByID and account.saveMusic / getSavedMusicIds.

Same harness as test_contacts_smoke.py: requests are serialized and parsed back
through the TL codec, responses are round-tripped through the codec too, a
throwaway sqlite database is used and no socket is bound.

Run with:  DISABLE_HR=1 python3 tools/test_profile_smoke.py
"""
import sys as _s, pathlib as _p; _s.path.insert(0, str(_p.Path(__file__).resolve().parent)); _s.path.insert(0, str(_p.Path(__file__).resolve().parent.parent.parent))
from ah_shim import fix as _ah_fix
import asyncio
import json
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_profile_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.db.profile_db as pdb
from velkryn.tl import TL

LANG_DIR = Path(tempfile.mkdtemp(prefix="velkryn_langpacks_"))
pdb.lang_dir = lambda: LANG_DIR

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe1" + b"\x01" * 120 + b"\xff\xd9"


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
        if isinstance(result, dict):
            result = TL.from_dict(result)
        if getattr(result, "_", None) == "vector" and all(isinstance(x, int) for x in result.data):
            TL.encode(result)
            return result
        return TL.decode(BytesIO(TL.encode(result)))

    from velkryn.tl.generated import NAME_MAP
    from velkryn.tl.types import FlagsOf

    def fill(o):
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

    def vec(res):
        return res.data if hasattr(res, "data") else res

    alice = db.create_user(phone="10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="10000000002", first_name="Bob", last_name="B")
    carol = db.create_user(phone="10000000003", first_name="Carol", last_name="C")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    db.bind_session("333", carol["id"])
    ca, cb, cc = FakeClient(pilt, 111), FakeClient(pilt, 222), FakeClient(pilt, 333)
    anon = FakeClient(pilt, 999)

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    next_file = [7000]

    def upload(data):
        next_file[0] += 1
        db.save_file_part(next_file[0], 0, data)
        return {"_": "inputFile", "id": next_file[0], "parts": 1, "name": "p.jpg", "md5_checksum": ""}

    def user_in(res, uid):
        return next(u for u in res.users if u.id == uid)

    def personal_count(owner, target):
        return db.get_conn().execute(
            "SELECT COUNT(*) c FROM contact_photos WHERE owner_id=? AND target_id=? AND kind='personal'",
            (owner, target)).fetchone()["c"]

    # ---- every method has exactly one handler
    expected = [
        "photos.uploadContactProfilePhoto", "langpack.getDifference", "langpack.getLanguage",
        "users.getRequirementsToContact", "users.setSecureValueErrors", "users.getSavedMusic",
        "users.getSavedMusicByID", "account.saveMusic", "account.getSavedMusicIds",
        "account.updatePersonalChannel",
    ]
    for name in expected:
        check(f"one handler: {name}", len(pilt.handlers.get(name) or []) == 1)

    # ==================== photos.uploadContactProfilePhoto ====================
    r = await call(anon, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG), save=True)
    check("unauth", r._ == "rpc_error" and r.error_code == 401)
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id={"_": "inputUserSelf"}, file=upload(JPEG), save=True)
    check("self -> USER_ID_INVALID", is_err(r, "USER_ID_INVALID"))
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG), save=True)
    check("not a contact -> CONTACT_ID_INVALID", is_err(r, "CONTACT_ID_INVALID"))

    await call(ca, "contacts.addContact", id=iu(bob), first_name="Bobby", last_name="", phone="")
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(b"not an image at all"), save=True)
    check("not an image -> PHOTO_INVALID_DIMENSIONS", is_err(r, "PHOTO_INVALID_DIMENSIONS"))
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob),
                   file={"_": "inputFile", "id": 424242, "parts": 1, "name": "x", "md5_checksum": ""}, save=True)
    check("unknown upload -> PHOTO_FILE_MISSING", is_err(r, "PHOTO_FILE_MISSING"))
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), video=upload(JPEG), save=True)
    check("video only -> VIDEO_FILE_INVALID", is_err(r, "VIDEO_FILE_INVALID"))

    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG), save=True)
    check("save: photos.photo", r._ == "photos.photo" and r.photo._ == "photo")
    pid1 = r.photo.id
    bob_for_alice = user_in(r, bob["id"])
    check("user.photo is personal", bob_for_alice.photo is not None and bob_for_alice.photo._ == "userProfilePhoto"
          and bob_for_alice.photo.personal and bob_for_alice.photo.photo_id == pid1)

    r = await call(ca, "users.getFullUser", id=iu(bob))
    check("getFullUser(alice->bob): personal_photo", r.full_user.personal_photo is not None
          and r.full_user.personal_photo.id == pid1)
    r = await call(cc, "users.getFullUser", id=iu(bob))
    check("getFullUser(carol->bob): no personal_photo", r.full_user.personal_photo is None)
    r = await call(cb, "users.getFullUser", id=iu(bob))
    check("getFullUser(bob->bob): no personal_photo", r.full_user.personal_photo is None)
    r = await call(ca, "users.getUsers", id=[iu(bob)])
    check("getUsers(alice) personal", vec(r)[0].photo is not None and vec(r)[0].photo.personal)
    r = await call(cc, "users.getUsers", id=[iu(bob)])
    check("getUsers(carol) not personal", vec(r)[0].photo is None)

    loc = {"_": "inputPhotoFileLocation", "id": pid1, "access_hash": pid1, "file_reference": b"", "thumb_size": ""}
    r = await call(ca, "upload.getFile", location=loc, offset=0, limit=4096)
    check("alice downloads personal photo (photo location)", r._ == "upload.file" and bytes(r.bytes) == JPEG)
    r = await call(ca, "upload.getFile", location={"_": "inputPeerPhotoFileLocation", "peer": ip(bob), "photo_id": pid1},
                   offset=0, limit=4096)
    check("alice downloads personal photo (peer location)", r._ == "upload.file" and bytes(r.bytes) == JPEG)
    r = await call(cc, "upload.getFile", location=loc, offset=0, limit=4096)
    check("carol can NOT download it", r._ != "upload.file")
    r = await call(cb, "upload.getFile", location=loc, offset=0, limit=4096)
    check("bob can NOT download it", r._ != "upload.file")

    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG2), save=True)
    pid2 = r.photo.id
    check("replace: new id, one row left", pid2 != pid1 and personal_count(alice["id"], bob["id"]) == 1
          and pdb.get_contact_photo(pid1) is None)
    r = await call(ca, "upload.getFile", location=dict(loc, id=pid2, access_hash=pid2), offset=0, limit=4096)
    check("replaced photo bytes", r._ == "upload.file" and bytes(r.bytes) == JPEG2)

    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), save=True)
    check("reset (save, no file) -> photoEmpty", r._ == "photos.photo" and r.photo._ == "photoEmpty")
    check("reset removed personal photo", personal_count(alice["id"], bob["id"]) == 0)
    r = await call(ca, "users.getUsers", id=[iu(bob)])
    check("after reset getUsers has no photo", vec(r)[0].photo is None)

    # bob has a real public avatar: reset hands it back
    db.add_user_photo(bob["id"], 555001, JPEG2)
    await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG), save=True)
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), save=True)
    check("reset returns contact's own photo", r.photo._ == "photo" and r.photo.id == 555001)
    r = await call(ca, "users.getUsers", id=[iu(bob)])
    check("after reset the public photo shows (not personal)", vec(r)[0].photo.photo_id == 555001 and not vec(r)[0].photo.personal)

    # no flag at all == personal photo
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG))
    check("no flags == save", r._ == "photos.photo" and personal_count(alice["id"], bob["id"]) == 1)

    # ---- suggest
    n_push = len(pushed)
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG2), suggest=True)
    check("suggest: photos.photo", r._ == "photos.photo" and r.photo._ == "photo")
    sid = r.photo.id
    check("suggest does not touch personal photo", personal_count(alice["id"], bob["id"]) == 1)
    check("suggest pushed to bob and to alice's sessions",
          any(u == {bob["id"]} for u, _, _ in pushed[n_push:]) and any(u == {alice["id"]} for u, _, _ in pushed[n_push:]))
    r = await call(cb, "messages.getHistory", peer=ip(alice), offset_id=0, offset_date=0, add_offset=0,
                   limit=10, max_id=0, min_id=0, hash=0)
    acts = [x for x in r.messages if getattr(x, "action", None) is not None
            and x.action._ == "messageActionSuggestProfilePhoto"]
    check("bob's history has the suggestion service message", len(acts) == 1 and acts[0].action.photo.id == sid)
    r = await call(cb, "upload.getFile", location=dict(loc, id=sid, access_hash=sid), offset=0, limit=4096)
    check("bob downloads the suggested photo", r._ == "upload.file" and bytes(r.bytes) == JPEG2)
    r = await call(cc, "upload.getFile", location=dict(loc, id=sid, access_hash=sid), offset=0, limit=4096)
    check("carol can NOT download the suggested photo", r._ != "upload.file")

    inp = {"_": "inputPhoto", "id": sid, "access_hash": sid, "file_reference": b""}
    r = await call(cc, "photos.updateProfilePhoto", id=inp)
    check("carol can't adopt a photo suggested to bob", is_err(r, "PHOTO_ID_INVALID"))
    r = await call(ca, "photos.updateProfilePhoto", id=inp)
    check("the suggester can't 'adopt' it either", is_err(r, "PHOTO_ID_INVALID"))
    r = await call(cb, "photos.updateProfilePhoto", id={**inp, "access_hash": __import__("velkryn.access_hash", fromlist=["x"]).make("photo", sid, bob["id"])})
    check("bob adopts the suggested photo", r._ == "photos.photo" and r.photo.id == sid)
    check("bob's avatar is now the suggested photo", db.get_user(bob["id"])["photo_id"] == sid)
    r = await call(cb, "photos.getUserPhotos", user_id={"_": "inputUserSelf"}, offset=0, max_id=0, limit=10)
    check("it is in bob's photo history", sid in [p.id for p in r.photos])

    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), suggest=True)
    check("suggest without file -> PHOTO_FILE_MISSING", is_err(r, "PHOTO_FILE_MISSING"))
    db.block_user(bob["id"], alice["id"])
    r = await call(ca, "photos.uploadContactProfilePhoto", user_id=iu(bob), file=upload(JPEG), suggest=True)
    check("blocked by target -> USER_IS_BLOCKED", is_err(r, "USER_IS_BLOCKED"))
    db.get_conn().execute("DELETE FROM blocked_users")
    db.get_conn().commit()

    # ==================== langpack ====================
    r = await call(ca, "langpack.getDifference", lang_pack="android", lang_code="xx", from_version=0)
    check("unknown code -> empty difference, code echoed",
          r._ == "langPackDifference" and r.lang_code == "xx" and not r.strings and r.version == 1)

    (LANG_DIR / "ru.json").write_text(json.dumps({
        "version": 3, "name": "Russian", "native_name": "Русский", "plural_code": "ru",
        "strings": {
            "hello": "Привет",
            "msgs": {"one": "{0} сообщение", "few": "{0} сообщения", "many": "{0} сообщений", "other": "{0} сообщения"},
        }}), encoding="utf-8")
    (LANG_DIR / "android").mkdir()
    (LANG_DIR / "android" / "ru.json").write_text(json.dumps({
        "version": 5, "name": "Russian (android)", "strings": {"hello": "Здравствуйте"}}), encoding="utf-8")

    r = await call(ca, "langpack.getDifference", lang_pack="tdesktop", lang_code="ru", from_version=0)
    check("difference from 0: all strings + version", r.version == 3 and r.from_version == 0 and len(r.strings) == 2)
    kinds = {s.key: s._ for s in r.strings}
    check("plain and pluralized strings", kinds == {"hello": "langPackString", "msgs": "langPackStringPluralized"})
    plural = next(s for s in r.strings if s.key == "msgs")
    check("plural forms", plural.one_value == "{0} сообщение" and plural.many_value == "{0} сообщений"
          and plural.other_value == "{0} сообщения" and plural.zero_value is None)
    r = await call(ca, "langpack.getDifference", lang_pack="tdesktop", lang_code="ru", from_version=1)
    check("difference from older version has strings", len(r.strings) == 2 and r.from_version == 1)
    r = await call(ca, "langpack.getDifference", lang_pack="tdesktop", lang_code="ru", from_version=3)
    check("difference from current version is empty", not r.strings and r.version == 3 and r.from_version == 3)
    r = await call(ca, "langpack.getDifference", lang_pack="android", lang_code="ru", from_version=0)
    check("per-pack override wins", r.version == 5 and r.strings[0].value == "Здравствуйте")

    r = await call(ca, "langpack.getLangPack", lang_pack="tdesktop", lang_code="ru")
    check("getLangPack serves the same language", r.lang_code == "ru" and r.from_version == 0
          and r.version == 3 and len(r.strings) == 2)
    r = await call(ca, "langpack.getLangPack", lang_pack="", lang_code="qq")
    check("getLangPack unknown code stays empty", not r.strings and r.lang_code == "qq")

    r = await call(ca, "langpack.getLanguage", lang_pack="tdesktop", lang_code="ru")
    check("getLanguage ru", r._ == "langPackLanguage" and r.name == "Russian" and r.native_name == "Русский"
          and r.plural_code == "ru" and r.strings_count == 2 and r.translated_count == 2)
    r = await call(ca, "langpack.getLanguage", lang_pack="", lang_code="en")
    check("getLanguage en (built-in)", r.name == "English" and r.official)
    r = await call(ca, "langpack.getLanguage", lang_pack="", lang_code="grz")
    check("getLanguage grz (the language getLanguages lists)", r.native_name == "Le Gramz")
    r = await call(ca, "langpack.getLanguage", lang_pack="", lang_code="zz")
    check("getLanguage unknown -> LANG_CODE_NOT_SUPPORTED", is_err(r, "LANG_CODE_NOT_SUPPORTED"))
    r = await call(ca, "langpack.getLanguage", lang_pack="", lang_code="../etc/passwd")
    check("getLanguage path traversal rejected", is_err(r, "LANG_CODE_NOT_SUPPORTED"))
    r = await call(ca, "langpack.getDifference", lang_pack="../x", lang_code="../ru", from_version=0)
    check("getDifference path traversal -> empty", not r.strings)

    # ==================== users.getRequirementsToContact ====================
    r = await call(ca, "users.getRequirementsToContact", id=[iu(bob), iu(carol), {"_": "inputUserSelf"}])
    check("no restriction -> Empty x3", [x._ for x in vec(r)] == ["requirementToContactEmpty"] * 3)
    db.set_global_privacy_settings(bob["id"], new_noncontact_peers_require_premium=True)
    r = await call(ca, "users.getRequirementsToContact", id=[iu(bob), iu(carol), {"_": "inputUserSelf"}])
    check("bob requires premium from non-contacts; order kept",
          [x._ for x in vec(r)] == ["requirementToContactPremium", "requirementToContactEmpty", "requirementToContactEmpty"])
    await call(cb, "contacts.addContact", id=iu(alice), first_name="Alice", last_name="", phone="")
    r = await call(ca, "users.getRequirementsToContact", id=[iu(bob)])
    check("bob's contact is exempt", vec(r)[0]._ == "requirementToContactEmpty")
    r = await call(ca, "users.getRequirementsToContact", id=[iu(bob), {"_": "inputUser", "user_id": 99999999, "access_hash": 1}])
    check("unknown user -> Empty (list stays aligned)", len(vec(r)) == 2 and vec(r)[1]._ == "requirementToContactEmpty")
    r = await call(anon, "users.getRequirementsToContact", id=[iu(bob)])
    check("getRequirementsToContact unauth", r._ == "rpc_error" and r.error_code == 401)

    # ==================== users.setSecureValueErrors ====================
    r = await call(ca, "users.setSecureValueErrors", id=iu(bob), errors=[])
    check("setSecureValueErrors as regular user -> BOT_METHOD_INVALID", is_err(r, "BOT_METHOD_INVALID"))
    r = await call(ca, "users.setSecureValueErrors", id={"_": "inputUser", "user_id": 99999999, "access_hash": 1}, errors=[])
    check("setSecureValueErrors unknown user -> USER_ID_INVALID", is_err(r, "USER_ID_INVALID"))
    r = await call(anon, "users.setSecureValueErrors", id=iu(bob), errors=[])
    check("setSecureValueErrors unauth", r._ == "rpc_error" and r.error_code == 401)

    # ==================== saved music ====================
    def song(title):
        return db.add_media_file(
            "document", alice["id"], "audio/mpeg", b"ID3" + title.encode() * 20, file_name=f"{title}.mp3",
            attributes=[{"_": "documentAttributeAudio", "duration": 30, "title": title}])

    def indoc(info, **kw):
        return {"_": "inputDocument", "id": info["id"], "access_hash": kw.get("access_hash", info["access_hash"]),
                "file_reference": b""}

    s1, s2, s3 = song("one"), song("two"), song("three")
    pdf = db.add_media_file("document", alice["id"], "application/pdf", b"%PDF" + b"x" * 50, file_name="a.pdf")

    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=0)
    check("empty music list", r._ == "users.savedMusic" and r.count == 0 and not r.documents)
    r = await call(ca, "account.getSavedMusicIds", hash=0)
    check("empty getSavedMusicIds", r._ == "account.savedMusicIds" and not list(r.ids))

    r = await call(ca, "account.saveMusic", id=indoc(pdf))
    check("non-audio -> DOCUMENT_INVALID", is_err(r, "DOCUMENT_INVALID"))
    odd = db.add_media_file("document", alice["id"], "application/octet-stream", b"ID3" + b"z" * 40, file_name="track.MP3")
    r = await call(ca, "account.saveMusic", id=indoc(odd))
    check("mp3 uploaded as octet-stream (by extension) is accepted", r._ == "boolTrue")
    r = await call(ca, "account.saveMusic", id=indoc(odd), unsave=True)
    r = await call(ca, "account.saveMusic", id=indoc(s1, access_hash=1))
    check("access_hash mismatch does not block saving (the id identifies the document)", r._ == "boolTrue")
    r = await call(ca, "account.saveMusic", id={"_": "inputDocument", "id": 31337, "access_hash": 1, "file_reference": b""})
    check("unknown document -> DOCUMENT_INVALID", is_err(r, "DOCUMENT_INVALID"))
    r = await call(ca, "account.saveMusic", id={"_": "inputDocumentEmpty"})
    check("inputDocumentEmpty -> DOCUMENT_INVALID", is_err(r, "DOCUMENT_INVALID"))

    for s in (s1, s2, s3):
        r = await call(ca, "account.saveMusic", id=indoc(s))
        check(f"saveMusic {s['file_name']}", r._ == "boolTrue")
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=0)
    check("newest first", [d.id for d in r.documents] == [s3["id"], s2["id"], s1["id"]] and r.count == 3)
    check("document attributes survive", r.documents[0]._ == "document"
          and any(a._ == "documentAttributeAudio" for a in r.documents[0].attributes))

    r = await call(ca, "account.saveMusic", id=indoc(s3), after_id=indoc(s1))
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=0)
    check("after_id repositions", [d.id for d in r.documents] == [s2["id"], s1["id"], s3["id"]])
    r = await call(ca, "account.saveMusic", id=indoc(s1))
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=0)
    check("re-saving moves to the top, no duplicates", [d.id for d in r.documents] == [s1["id"], s2["id"], s3["id"]])

    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=1, limit=1, hash=0)
    check("paging offset/limit", [d.id for d in r.documents] == [s2["id"]] and r.count == 3)

    ids = pdb.saved_music_ids(alice["id"])
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=pdb.telegram_hash(ids))
    check("matching hash -> NotModified", r._ == "users.savedMusicNotModified" and r.count == 3)
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=12345)
    check("stale hash -> full list", r._ == "users.savedMusic" and len(r.documents) == 3)

    r = await call(cb, "users.getSavedMusic", id=iu(alice), offset=0, limit=10, hash=0)
    check("others see my music", r.count == 3)
    r = await call(cb, "users.getSavedMusicByID", id=iu(alice), documents=[indoc(s3), indoc(s1), indoc(pdf)])
    check("getSavedMusicByID keeps request order, skips unsaved",
          [d.id for d in r.documents] == [s3["id"], s1["id"]] and r.count == 3)
    r = await call(cb, "users.getSavedMusicByID", id=iu(alice),
                   documents=[{"_": "inputDocumentEmpty"}, indoc(s2), indoc(s2)])
    check("getSavedMusicByID ignores empties/duplicates", [d.id for d in r.documents] == [s2["id"]])

    db.set_privacy_rule(alice["id"], "SavedMusic", "nobody", [], [])
    r = await call(cb, "users.getSavedMusic", id=iu(alice), offset=0, limit=10, hash=0)
    check("privacy: SavedMusic=nobody hides the list", r.count == 0 and not r.documents)
    r = await call(cb, "users.getSavedMusicByID", id=iu(alice), documents=[indoc(s1)])
    check("privacy hides getSavedMusicByID too", r.count == 0 and not r.documents)
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUserSelf"}, offset=0, limit=10, hash=0)
    check("owner still sees own list", r.count == 3)

    r = await call(ca, "account.getSavedMusicIds", hash=0)
    check("getSavedMusicIds", r._ == "account.savedMusicIds" and list(r.ids) == [s1["id"], s2["id"], s3["id"]])
    r = await call(ca, "account.getSavedMusicIds", hash=pdb.telegram_hash(pdb.saved_music_ids(alice["id"])))
    check("getSavedMusicIds NotModified", r._ == "account.savedMusicIdsNotModified")

    r = await call(ca, "account.saveMusic", id=indoc(s2), unsave=True)
    check("unsave", r._ == "boolTrue" and pdb.saved_music_ids(alice["id"]) == [s1["id"], s3["id"]])
    r = await call(ca, "account.saveMusic", id=indoc(s2), unsave=True)
    check("unsave twice is fine", r._ == "boolTrue")
    r = await call(anon, "users.getSavedMusic", id=iu(alice), offset=0, limit=1, hash=0)
    check("getSavedMusic unauth", r._ == "rpc_error" and r.error_code == 401)
    r = await call(ca, "users.getSavedMusic", id={"_": "inputUser", "user_id": 99999999, "access_hash": 1},
                   offset=0, limit=1, hash=0)
    check("getSavedMusic unknown user -> USER_ID_INVALID", is_err(r, "USER_ID_INVALID"))

    # ---- userFull carries the profile song
    r = await call(ca, "users.getFullUser", id={"_": "inputUserSelf"})
    check("getFullUser.saved_music = first saved song",
          getattr(r.full_user, "saved_music", None) is not None and r.full_user.saved_music.id == s1["id"])
    r = await call(cb, "users.getFullUser", id=iu(alice))
    check("privacy still hides saved_music from others", getattr(r.full_user, "saved_music", None) is None)
    db.set_privacy_rule(alice["id"], "SavedMusic", "everyone", [], [])
    r = await call(cb, "users.getFullUser", id=iu(alice))
    check("others see saved_music when allowed", getattr(r.full_user, "saved_music", None) is not None)

    # ==================== account.updatePersonalChannel ====================
    chan = db.create_channel(alice["id"], "Alice news", "", megagroup=False)
    post = db.send_chat_message(alice["id"], chan["id"], "hello")

    def ich(c):
        return {"_": "inputChannel", "channel_id": c["id"], "access_hash": c["access_hash"]}

    r = await call(ca, "account.updatePersonalChannel", channel=ich(chan))
    check("private channel -> CHANNEL_PRIVATE", is_err(r, "CHANNEL_PRIVATE"))
    db.set_chat_username(chan["id"], "alicenews")
    chan = db.get_chat(chan["id"])
    r = await call(cb, "account.updatePersonalChannel", channel=ich(chan))
    check("non-admin -> CHAT_ADMIN_REQUIRED", is_err(r, "CHAT_ADMIN_REQUIRED"))
    r = await call(ca, "account.updatePersonalChannel", channel={"_": "inputChannel", "channel_id": 99999999, "access_hash": 1})
    check("unknown channel -> CHANNEL_INVALID", is_err(r, "CHANNEL_INVALID"))
    r = await call(anon, "account.updatePersonalChannel", channel=ich(chan))
    check("updatePersonalChannel unauth", r._ == "rpc_error" and r.error_code == 401)
    r = await call(ca, "account.updatePersonalChannel", channel=ich(chan))
    check("updatePersonalChannel ok", r._ == "boolTrue" and pdb.get_personal_channel_id(alice["id"]) == chan["id"])
    for who, cl in (("self", ca), ("other", cb)):
        r = await call(cl, "users.getFullUser", id=iu(alice) if who == "other" else {"_": "inputUserSelf"})
        check(f"getFullUser.personal_channel_id ({who})", r.full_user.personal_channel_id == chan["id"])
        check(f"getFullUser.personal_channel_message = last post ({who})", r.full_user.personal_channel_message > 0)
        check(f"getFullUser returns the channel object ({who})",
              any(getattr(c, "id", None) == chan["id"] for c in r.chats))
    r = await call(ca, "account.updatePersonalChannel", channel={"_": "inputChannelEmpty"})
    r = await call(ca, "users.getFullUser", id={"_": "inputUserSelf"})
    check("inputChannelEmpty removes it", r._ == "users.userFull" and getattr(r.full_user, "personal_channel_id", None) is None)

    failed = ok.count(False)
    print(f"\n{len(ok) - failed}/{len(ok)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(run()) else 0)
