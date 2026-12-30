"""Smoke test for the account.* group (account_ext.py).

Drives the real handler functions with requests that are first *serialized
and parsed again* through the TL codec (so the fields look exactly like they
do when a real client sends them) and round-trips every response through the
codec too (so a response that doesn't match the schema fails here instead of
crashing a client). Uses its own throwaway sqlite database and never binds a
socket.

Run with:  DISABLE_HR=1 python3 tools/test_chat_settings_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import gzip
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_account_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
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
        self.seq_no = 0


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
    carol = db.create_user(phone="+10000000003", first_name="Carol")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    db.bind_session("333", carol["id"])
    ca, cb, cc = FakeClient(pilt, 111), FakeClient(pilt, 222), FakeClient(pilt, 333)
    db.send_message(from_user_id=alice["id"], to_user_id=bob["id"], text="hi")
    bob_in = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    alice_in = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    sett = lambda **k: {"_": "inputPeerNotifySettings", **k}

    # ---- notify settings
    r = await call(ca, "account.getNotifySettings", peer={"_": "inputNotifyPeer", "peer": bob_in})
    check("default notify", r._ == "peerNotifySettings" and r.silent is False)
    pushed.clear()
    r = await call(ca, "account.updateNotifySettings", peer={"_": "inputNotifyPeer", "peer": bob_in},
                   settings=sett(mute_until=2147483647, show_previews=False, sound={"_": "notificationSoundNone"}))
    check("update notify", r._ == "boolTrue")
    check("notify pushed", any(getattr(u, "_", "") == "updateNotifySettings" for _, p, _ in pushed for u in p.updates))
    r = await call(ca, "account.getNotifySettings", peer={"_": "inputNotifyPeer", "peer": bob_in})
    check("notify stored", r.mute_until == 2147483647 and r.show_previews is False and r.ios_sound._ == "notificationSoundNone")
    r = await call(ca, "messages.getDialogs", offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=20, hash=0)
    check("dialog carries mute", r.dialogs[0].notify_settings.mute_until == 2147483647)
    r = await call(ca, "account.updateNotifySettings", peer={"_": "inputNotifyUsers"}, settings=sett(silent=True))
    r = await call(ca, "account.getNotifySettings", peer={"_": "inputNotifyUsers"})
    check("scope users", r.silent is True)
    r = await call(ca, "account.getNotifyExceptions")
    check("exceptions", len(r.updates) == 1 and r.updates[0].peer._ == "notifyPeer" and len(r.users) == 1)
    r = await call(ca, "account.getNotifyExceptions", compare_sound=True, peer={"_": "inputNotifyPeer", "peer": bob_in})
    check("exceptions filtered", len(r.updates) == 1)
    r = await call(ca, "account.updateNotifySettings", peer={"_": "inputNotifyPeer", "peer": {"_": "inputPeerUser", "user_id": 999999, "access_hash": 1}}, settings=sett())
    check("bad peer", is_err(r, "PEER_ID_INVALID"))
    r = await call(ca, "account.resetNotifySettings")
    r = await call(ca, "account.getNotifyExceptions")
    check("reset", r._ == "updates" and not r.updates)
    r = await call(ca, "account.setReactionsNotifySettings", settings={"_": "reactionsNotifySettings", "messages_notify_from": {"_": "reactionNotificationsFromAll"}, "sound": {"_": "notificationSoundDefault"}, "show_previews": False})
    r = await call(ca, "account.getReactionsNotifySettings")
    check("reactions notify", r.messages_notify_from._ == "reactionNotificationsFromAll" and r.show_previews is False)

    # ---- devices / flags
    r = await call(ca, "account.registerDevice", token_type=2, token="abc", app_sandbox=False, secret=b"", other_uids=[])
    check("registerDevice", r._ == "boolTrue")
    r = await call(ca, "account.unregisterDevice", token_type=2, token="abc", other_uids=[])
    check("unregisterDevice", r._ == "boolTrue" and not db.get_conn().execute("SELECT 1 FROM device_tokens").fetchall())
    r = await call(ca, "account.setContactSignUpNotification", silent=True)
    r = await call(ca, "account.getContactSignUpNotification")
    check("signup silent", r._ == "boolTrue")
    r = await call(ca, "account.setContentSettings", sensitive_enabled=True)
    r = await call(ca, "account.getContentSettings")
    check("content settings", r.sensitive_enabled is True)
    r = await call(ca, "account.toggleSponsoredMessages", enabled=False)
    r = await call(ca, "account.setMainProfileTab", tab={"_": "profileTabMedia"})
    r = await call(ca, "users.getFullUser", id={"_": "inputUserSelf"})
    check("main tab in fullUser", r.full_user.main_tab._ == "profileTabMedia" and not getattr(r.full_user, "sponsored_enabled", None))
    r = await call(ca, "account.updateDeviceLocked", period=60)
    check("deviceLocked", r._ == "boolTrue")

    # ---- TTL
    r = await call(ca, "account.getAccountTTL")
    check("default ttl", r.days == 180)
    r = await call(ca, "account.setAccountTTL", ttl={"_": "accountDaysTTL", "days": 0})
    check("bad ttl", is_err(r, "TTL_DAYS_INVALID"))
    r = await call(ca, "account.setAccountTTL", ttl={"_": "accountDaysTTL", "days": 365})
    r = await call(ca, "account.getAccountTTL")
    check("ttl stored", r.days == 365)

    # ---- change phone
    r = await call(ca, "account.sendChangePhoneCode", phone_number="+10000000002", settings={"_": "codeSettings"})
    check("phone occupied", is_err(r, "PHONE_NUMBER_OCCUPIED"))
    r = await call(ca, "account.sendChangePhoneCode", phone_number="abc", settings={"_": "codeSettings"})
    check("phone invalid", is_err(r, "PHONE_NUMBER_INVALID"))
    r = await call(ca, "account.sendChangePhoneCode", phone_number="+10000000009", settings={"_": "codeSettings"})
    check("sent code", r._ == "auth.sentCode")
    h = r.phone_code_hash
    r = await call(ca, "account.changePhone", phone_number="+10000000009", phone_code_hash="zzz", phone_code="11111")
    check("expired hash", is_err(r, "PHONE_CODE_EXPIRED"))
    r = await call(ca, "account.changePhone", phone_number="+10000000009", phone_code_hash=h, phone_code="00000")
    check("wrong code", is_err(r, "PHONE_CODE_INVALID"))
    pushed.clear()
    r = await call(ca, "account.changePhone", phone_number="+10000000009", phone_code_hash=h, phone_code="11111")
    check("changePhone", r._ == "user" and r.phone == "+10000000009" and db.get_user(alice["id"])["phone"] == "+10000000009")
    check("phone change pushed", any(getattr(u, "_", "") == "updateUser" for _, p, _ in pushed for u in p.updates))
    r = await call(ca, "account.changePhone", phone_number="+10000000009", phone_code_hash=h, phone_code="11111")
    check("code single use", is_err(r, "PHONE_CODE_EXPIRED"))
    r = await call(ca, "account.sendConfirmPhoneCode", hash="xx", settings={"_": "codeSettings"})
    r = await call(ca, "account.confirmPhone", phone_code_hash=r.phone_code_hash, phone_code="11111")
    check("confirmPhone", r._ == "boolTrue")
    r = await call(ca, "account.sendVerifyPhoneCode", phone_number="+10000000001", settings={"_": "codeSettings"})
    r = await call(ca, "account.verifyPhone", phone_number="+10000000001", phone_code_hash=r.phone_code_hash, phone_code="11111")
    check("verifyPhone", r._ == "boolTrue")

    # ---- e-mail
    r = await call(ca, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposePassport"}, email="nope")
    check("bad email", is_err(r, "EMAIL_INVALID"))
    r = await call(ca, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposePassport"}, email="a@b.com")
    check("email code sent", r._ == "account.sentEmailCode" and r.length == 5)
    r = await call(ca, "account.verifyEmail", purpose={"_": "emailVerifyPurposePassport"}, verification={"_": "emailVerificationCode", "code": "1"})
    check("email wrong", is_err(r, "CODE_INVALID"))
    r = await call(ca, "account.verifyEmail", purpose={"_": "emailVerifyPurposePassport"}, verification={"_": "emailVerificationCode", "code": "11111"})
    check("email ok", r._ == "account.emailVerified" and r.email == "a@b.com")

    # ---- password reset / 2FA e-mail / tmp password
    r = await call(cb, "account.resetPassword")
    check("reset w/o password", is_err(r, "PASSWORD_EMPTY"))
    r = await call(cb, "account.getTmpPassword", password={"_": "inputCheckPasswordEmpty"}, period=60)
    check("tmp disabled", is_err(r, "TMP_PASSWORD_DISABLED"))
    db.set_password(bob["id"], b"s1" * 8, b"s2" * 8, 3, b"\x01" * 256, b"\x02" * 256, "hint", "bob@mail.com")
    r = await call(cb, "account.resetPassword")
    check("reset requested", r._ == "account.resetPasswordRequestedWait" and r.until_date > time.time())
    r = await call(cb, "account.getPassword")
    check("pending_reset_date", r.pending_reset_date > time.time())
    r = await call(cb, "account.declinePasswordReset")
    check("decline reset", r._ == "boolTrue")
    r = await call(cb, "account.declinePasswordReset")
    check("decline again", is_err(r, "RESET_REQUEST_MISSING"))
    r = await call(cb, "account.confirmPasswordEmail", code="11111")
    check("confirm w/o pending", is_err(r, "EMAIL_HASH_EXPIRED"))
    r = await call(cb, "account.resendPasswordEmail")
    r = await call(cb, "account.confirmPasswordEmail", code="22222")
    check("confirm wrong", is_err(r, "CODE_INVALID"))
    r = await call(cb, "account.confirmPasswordEmail", code="11111")
    check("confirm ok", r._ == "boolTrue")
    r = await call(cb, "account.cancelPasswordEmail")
    # elapsed reset wait clears the password
    await call(cb, "account.resetPassword")
    import velkryn.methods.account.account_ext as ax
    ax.kv_set(bob["id"], "pw_reset", {"until": int(time.time()) - 1})
    r = await call(cb, "account.resetPassword")
    check("reset ok after wait", r._ == "account.resetPasswordOk" and db.get_password_row(bob["id"]) is None)

    # ---- web sessions / takeout
    ax.add_web_authorization(alice["id"], bob["id"], "example.org", "Chrome", "Linux", "1.2.3.4", "XX")
    r = await call(ca, "account.getWebAuthorizations")
    check("web auth list", len(r.authorizations) == 1 and r.authorizations[0].domain == "example.org" and len(r.users) == 1)
    r2 = await call(ca, "account.resetWebAuthorization", hash=12345)
    check("web auth bad hash", is_err(r2, "HASH_INVALID"))
    r2 = await call(ca, "account.resetWebAuthorization", hash=r.authorizations[0].hash)
    check("web auth reset", r2._ == "boolTrue")
    ax.add_web_authorization(alice["id"], bob["id"], "a.org")
    r = await call(ca, "account.resetWebAuthorizations")
    r = await call(ca, "account.getWebAuthorizations")
    check("web auth reset all", not r.authorizations)
    r = await call(ca, "account.finishTakeoutSession", success=True)
    check("finish w/o takeout", is_err(r, "TAKEOUT_REQUIRED"))
    r = await call(ca, "account.initTakeoutSession", contacts=True)
    tid = r.id
    check("takeout", r._ == "account.takeout" and tid)
    async def fwd(msg, sid, just_return=False):
        return {"_": "boolTrue"}

    ca.propagate = fwd
    r = await call(ca, "invokeWithTakeout", takeout_id=tid, query={"_": "account.getAccountTTL"})
    check("invokeWithTakeout forwards", r._ == "boolTrue")
    r = await call(ca, "invokeWithTakeout", takeout_id=tid + 1, query={"_": "account.getAccountTTL"})
    check("takeout invalid", is_err(r, "TAKEOUT_INVALID"))
    r = await call(ca, "account.finishTakeoutSession", success=True)
    check("finish takeout", r._ == "boolTrue")

    # ---- emoji statuses / usernames
    r = await call(ca, "account.updateEmojiStatus", emoji_status={"_": "emojiStatus", "document_id": 5555, "until": int(time.time()) + 1000})
    check("emoji status needs Premium", getattr(r, "error_message", None) == "PREMIUM_ACCOUNT_REQUIRED")
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)
    r = await call(ca, "account.updateEmojiStatus", emoji_status={"_": "emojiStatus", "document_id": 5555, "until": int(time.time()) + 1000})
    check("set emoji status", r._ == "boolTrue")
    r = await call(cb, "users.getUsers", id=[{"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}])
    check("status visible to others", r[0].emoji_status._ == "emojiStatus" and r[0].emoji_status.document_id == 5555) if isinstance(r, list) else check("status visible to others", r.data[0].emoji_status.document_id == 5555)
    r = await call(ca, "account.getRecentEmojiStatuses", hash=0)
    check("recent statuses", r._ == "account.emojiStatuses" and len(r.statuses) == 1)
    r2 = await call(ca, "account.getRecentEmojiStatuses", hash=r.hash)
    check("recent not modified", r2._ == "account.emojiStatusesNotModified")
    r = await call(ca, "account.clearRecentEmojiStatuses")
    r = await call(ca, "account.updateEmojiStatus", emoji_status={"_": "emojiStatusEmpty"})
    check("clear status", db.get_user(alice["id"])["emoji_status_doc"] is None)
    r = await call(ca, "account.updateEmojiStatus", emoji_status={"_": "emojiStatus", "document_id": 1, "until": 5})
    check("expired status rejected", is_err(r, "EMOJI_STATUS_INVALID"))
    r = await call(ca, "account.getCollectibleEmojiStatuses", hash=0)
    check("collectibles empty", r._ == "account.emojiStatuses" and not r.statuses)
    r = await call(ca, "account.getDefaultGroupPhotoEmojis", hash=0)
    check("group emojis", r._ == "emojiList")
    await call(ca, "account.updateUsername", username="alice_test")
    r = await call(ca, "account.toggleUsername", username="alice_test", active=True)
    check("toggle username (the editable main @username cannot be switched)", is_err(r, "USERNAME_INVALID"))
    r = await call(ca, "account.toggleUsername", username="nobody", active=True)
    check("toggle foreign username", is_err(r, "USERNAME_INVALID"))
    r = await call(ca, "account.reorderUsernames", order=["alice_test"])
    check("reorder ok", r._ == "boolTrue")
    r = await call(ca, "account.reorderUsernames", order=["x"])
    check("reorder bad", is_err(r, "USERNAME_INVALID"))
    r = await call(ca, "users.getFullUser", id={"_": "inputUserSelf"})
    check("usernames in user", r.users[0].usernames and r.users[0].usernames[0].username == "alice_test")

    # ---- auto download / auto save
    r = await call(ca, "account.getAutoDownloadSettings")
    check("autodl defaults", r.low.photo_size_max > 0 and r.high.disabled is not True)
    r = await call(ca, "account.saveAutoDownloadSettings", low=True, settings={"_": "autoDownloadSettings", "disabled": True, "photo_size_max": 5, "video_size_max": 6, "file_size_max": 7, "video_upload_maxbitrate": 8, "small_queue_active_operations_max": 1, "large_queue_active_operations_max": 1})
    r = await call(ca, "account.getAutoDownloadSettings")
    check("autodl saved", r.low.disabled and r.low.photo_size_max == 5 and r.medium.photo_size_max != 5)
    r = await call(ca, "account.saveAutoSaveSettings", users=True, settings={"_": "autoSaveSettings", "photos": True, "videos": True, "video_max_size": 1000})
    r = await call(ca, "account.saveAutoSaveSettings", peer=bob_in, settings={"_": "autoSaveSettings", "photos": True})
    r = await call(ca, "account.getAutoSaveSettings")
    check("autosave", r.users_settings.photos and r.users_settings.video_max_size == 1000 and not r.chats_settings.photos
          and len(r.exceptions) == 1 and r.exceptions[0].peer.user_id == bob["id"] and len(r.users) == 1)
    r = await call(ca, "account.deleteAutoSaveExceptions")
    r = await call(ca, "account.getAutoSaveSettings")
    check("autosave exceptions cleared", not r.exceptions)

    # ---- ringtones / theme upload
    r = await call(ca, "account.uploadRingtone", file={"_": "inputFile", "id": 1, "parts": 1, "name": "x", "md5_checksum": ""}, file_name="a.mp3", mime_type="text/plain")
    check("ringtone mime", is_err(r, "RINGTONE_MIME_INVALID"))
    r = await call(ca, "account.uploadRingtone", file={"_": "inputFile", "id": 4242, "parts": 1, "name": "x", "md5_checksum": ""}, file_name="a.mp3", mime_type="audio/mpeg")
    check("ringtone empty file", is_err(r, "RINGTONE_FILE_INVALID"))
    info = db.add_media_file("document", alice["id"], "audio/mpeg", b"ID3" * 100, file_name="r.mp3")
    inp_doc = {"_": "inputDocument", "id": info["id"], "access_hash": info["access_hash"], "file_reference": b""}
    r = await call(ca, "account.saveRingtone", id=inp_doc, unsave=False)
    check("saveRingtone", r._ == "account.savedRingtone")
    r = await call(ca, "account.getSavedRingtones", hash=0)
    check("saved ringtones", len(r.ringtones) == 1 and r.ringtones[0].id == info["id"])
    r2 = await call(ca, "account.getSavedRingtones", hash=r.hash)
    check("ringtones not modified", r2._ == "account.savedRingtonesNotModified")
    r = await call(ca, "account.saveRingtone", id={"_": "inputDocument", "id": 77, "access_hash": 1, "file_reference": b""}, unsave=False)
    check("unknown ringtone", is_err(r, "RINGTONE_INVALID"))
    r = await call(ca, "account.saveRingtone", id=inp_doc, unsave=True)
    r = await call(ca, "account.getSavedRingtones", hash=0)
    check("unsave ringtone", not r.ringtones)

    # ---- reports
    ph = {"_": "inputPhoto", "id": 9, "access_hash": 1, "file_reference": b""}
    r = await call(ca, "account.reportPeer", peer=bob_in, reason={"_": "inputReportReasonSpam"}, message="spam")
    check("reportPeer", r._ == "boolTrue")
    r = await call(ca, "account.reportPeer", peer={"_": "inputPeerSelf"}, reason={"_": "inputReportReasonSpam"}, message="")
    check("report self", is_err(r, "PEER_ID_INVALID"))
    r = await call(ca, "account.reportProfilePhoto", peer=bob_in, photo_id=ph, reason={"_": "inputReportReasonOther"}, message="x")
    check("reportProfilePhoto", r._ == "boolTrue")
    check("reports stored", db.get_conn().execute("SELECT COUNT(*) c FROM peer_reports").fetchone()["c"] == 2)

    # ---- passport stubs / misc
    r = await call(ca, "account.getAllSecureValues")
    check("secure values empty", getattr(r, "data", r) == [] or list(r) == [])
    r = await call(ca, "account.invalidateSignInCodes", codes=["1"])
    check("invalidateSignInCodes", r._ == "boolTrue")
    import velkryn.db as _db
    _db.get_conn().execute("INSERT INTO account_kv (user_id, key, value) VALUES (?, 'code:test', ?)", (alice["id"], '{"code": "77777"}'))
    r = await call(ca, "account.invalidateSignInCodes", codes=["77777"])
    check("invalidateSignInCodes drops the matching code", r._ == "boolTrue" and _db.get_conn().execute(
        "SELECT 1 FROM account_kv WHERE user_id = ? AND key = 'code:test'", (alice["id"],)).fetchone() is None)

    # ---- deleteAccount (with and without 2FA)
    db.set_password(carol["id"], b"s1" * 8, b"s2" * 8, 3, b"\x01" * 256, b"\x02" * 256, None, None)
    r = await call(cc, "account.deleteAccount", reason="bye")
    check("delete needs password", is_err(r, "PASSWORD_HASH_INVALID") and db.get_user(carol["id"])["deleted"] == 0)
    r = await call(cb, "account.sendChangePhoneCode", phone_number="+10000000009", settings={"_": "codeSettings"})
    check("old number now taken", is_err(r, "PHONE_NUMBER_OCCUPIED"))
    pushed.clear()
    r = await call(cb, "account.deleteAccount", reason="bye")
    check("deleteAccount", r._ == "boolTrue")
    gone = db.get_user(bob["id"])
    check("account wiped", gone["deleted"] == 1 and gone["username"] is None and gone["first_name"] == "" and gone["phone"] != "+10000000002")
    check("session dropped", db.get_session_user("222") is None)
    check("deletion pushed to peers", any(alice["id"] in ids for ids, _, _ in pushed))
    r = await call(cb, "account.getAccountTTL")
    check("deleted can't call", r._ == "rpc_error")
    r = await call(ca, "users.getUsers", id=[bob_in | {"_": "inputUser"}] if False else [{"_": "inputUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}])
    u = r[0] if isinstance(r, list) else r.data[0]
    check("others see deleted user", u.deleted is True and not u.first_name and not u.phone)
    check("phone reusable", db.get_user_by_phone("+10000000002") is None)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
