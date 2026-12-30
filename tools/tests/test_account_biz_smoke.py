"""Smoke test for the account.* Passport / Business / paid messages (account_biz.py).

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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_account_biz_smoke_test.sqlite3"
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
    bot = db.create_user(phone="+10000000099", first_name="PassBot")
    db.get_conn().execute("UPDATE users SET bot = 1 WHERE id = ?", (bot["id"],))
    db.get_conn().commit()
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)  # Business features are Premium-gated
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    db.bind_session("333", bot["id"])
    ca, cb, cbot = FakeClient(pilt, 111), FakeClient(pilt, 222), FakeClient(pilt, 333)
    iu = lambda u: {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    ip = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    pem = "-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----"

    async def full(client, u):
        r = await call(client, "users.getFullUser", id=iu(u))
        return r.full_user

    # ================= Passport =================
    r = await call(ca, "account.getAllSecureValues")
    check("no values yet", list(getattr(r, "data", r)) == [])
    dat = {"_": "secureData", "data": b"enc" * 10, "data_hash": b"h" * 32, "secret": b"s" * 32}
    save = lambda **kw: call(ca, "account.saveSecureValue", secure_secret_id=777,
                             value={"_": "inputSecureValue", "type": {"_": "secureValueTypePersonalDetails"}, **kw})
    r = await save(data=dat)
    check("save needs password", is_err(r, "PASSWORD_REQUIRED"))
    db.set_password(alice["id"], b"s1" * 8, b"s2" * 8, 3, b"\x01" * 256, b"\x02" * 256, None, None)
    r = await call(ca, "account.saveSecureValue", secure_secret_id=0,
                   value={"_": "inputSecureValue", "type": {"_": "secureValueTypePersonalDetails"}, "data": dat})
    check("secret required", is_err(r, "SECURE_SECRET_REQUIRED"))
    r = await save()
    check("empty value", is_err(r, "SECURE_VALUE_EMPTY"))
    r = await save(data=dat)
    check("save personal details", r._ == "secureValue" and r.type._ == "secureValueTypePersonalDetails"
          and r.data.data_hash == b"h" * 32 and len(r.hash) == 32)
    h1 = r.hash
    # files
    db.save_file_part(5001, 0, b"FRONT-IMAGE-BYTES")
    db.save_file_part(5002, 0, b"SELFIE-IMAGE-BYTES")
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypePassport"}, "data": dat,
        "front_side": {"_": "inputSecureFileUploaded", "id": 5001, "parts": 1, "md5_checksum": "", "file_hash": b"f" * 32, "secret": b"k" * 32},
        "selfie": {"_": "inputSecureFileUploaded", "id": 5002, "parts": 1, "md5_checksum": "", "file_hash": b"g" * 32, "secret": b"k" * 32},
        "files": []})
    check("save passport with files", r._ == "secureValue" and r.front_side.size == len(b"FRONT-IMAGE-BYTES")
          and r.selfie is not None and r.files == [])
    fid, fah = r.front_side.id, r.front_side.access_hash
    r2 = await call(ca, "upload.getFile", location={"_": "inputSecureFileLocation", "id": fid, "access_hash": fah},
                    offset=0, limit=4096, precise=False, cdn_supported=False)
    check("download secure file", r2._ == "upload.file" and r2.bytes == b"FRONT-IMAGE-BYTES")
    r2 = await call(cb, "upload.getFile", location={"_": "inputSecureFileLocation", "id": fid, "access_hash": fah},
                    offset=0, limit=4096, precise=False, cdn_supported=False)
    check("others can't download secure file", r2._ == "rpc_error")
    # re-use existing file by id
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypeIdentityCard"}, "data": dat,
        "front_side": {"_": "inputSecureFile", "id": fid, "access_hash": fah}})
    check("reuse stored file", r._ == "secureValue" and r.front_side.id == fid)
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypeIdentityCard"}, "data": dat,
        "front_side": {"_": "inputSecureFile", "id": 1, "access_hash": 2}})
    check("unknown file", is_err(r, "SECURE_FILE_INVALID"))
    # plain phone / email need verification
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypePhone"}, "plain_data": {"_": "securePlainPhone", "phone": "+79990000001"}})
    check("phone needs verification", is_err(r, "PHONE_VERIFICATION_NEEDED"))
    s = await call(ca, "account.sendVerifyPhoneCode", phone_number="+79990000001", settings={"_": "codeSettings"})
    await call(ca, "account.verifyPhone", phone_number="+79990000001", phone_code_hash=s.phone_code_hash, phone_code="11111")
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypePhone"}, "plain_data": {"_": "securePlainPhone", "phone": "+79990000001"}})
    check("verified phone saved", r._ == "secureValue" and r.plain_data.phone == "+79990000001")
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypeEmail"}, "plain_data": {"_": "securePlainEmail", "email": "a@b.com"}})
    check("email needs verification", is_err(r, "EMAIL_VERIFICATION_NEEDED"))
    await call(ca, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposePassport"}, email="a@b.com")
    await call(ca, "account.verifyEmail", purpose={"_": "emailVerifyPurposePassport"}, verification={"_": "emailVerificationCode", "code": "11111"})
    r = await call(ca, "account.saveSecureValue", secure_secret_id=777, value={
        "_": "inputSecureValue", "type": {"_": "secureValueTypeEmail"}, "plain_data": {"_": "securePlainEmail", "email": "a@b.com"}})
    check("verified email saved", r._ == "secureValue" and r.plain_data.email == "a@b.com")
    r = await call(ca, "account.getAllSecureValues")
    vals = list(getattr(r, "data", r))
    check("getAll", len(vals) == 5)
    r = await call(ca, "account.getSecureValue", types=[{"_": "secureValueTypePassport"}, {"_": "secureValueTypeAddress"}])
    vals = list(getattr(r, "data", r))
    check("getSecureValue filters", len(vals) == 1 and vals[0].type._ == "secureValueTypePassport")
    r = await call(cb, "account.getAllSecureValues")
    check("values are private", list(getattr(r, "data", r)) == [])

    # authorization form
    scope = '{"v":1,"d":[{"type":"personal_details","selfie":true,"native_names":true},{"one_of":["passport","identity_card"]},"phone_number"]}'
    form = lambda c, **kw: call(c, "account.getAuthorizationForm", **{"bot_id": bot["id"], "scope": scope, "public_key": pem, **kw})
    r = await form(ca, public_key="")
    check("public key required", is_err(r, "PUBLIC_KEY_REQUIRED"))
    r = await form(ca, bot_id=bob["id"])
    check("bot invalid", is_err(r, "BOT_INVALID"))
    r = await form(ca, scope="")
    check("scope empty", is_err(r, "SCOPE_EMPTY"))
    r = await form(ca, scope="nonsense_type")
    check("scope invalid", is_err(r, "SCOPE_INVALID"))
    r = await form(ca)
    check("form", r._ == "account.authorizationForm" and len(r.required_types) == 3
          and r.required_types[0].selfie_required and r.required_types[0].native_names
          and r.required_types[1]._ == "secureRequiredTypeOneOf" and len(r.required_types[1].types) == 2
          and len(r.values) == 4 and r.users[0].id == bot["id"])
    r_legacy = await form(ca, scope="personal_details phone_number")
    check("legacy scope", r_legacy._ == "account.authorizationForm" and len(r_legacy.required_types) == 2)
    byt = {x.type._: x.hash for x in r.values}
    cred = {"_": "secureCredentialsEncrypted", "data": b"d" * 8, "hash": b"h" * 32, "secret": b"s" * 8}
    hs = lambda *ts: [{"_": "secureValueHash", "type": {"_": t}, "hash": byt.get(t, b"e" * 32)} for t in ts]
    acc = lambda c, hashes, credentials=cred, **kw: call(c, "account.acceptAuthorization", **{
        "bot_id": bot["id"], "scope": scope, "public_key": pem, "value_hashes": hashes, "credentials": credentials, **kw})
    r = await acc(ca, hs("secureValueTypePersonalDetails", "secureValueTypePassport"))
    check("missing required type", is_err(r, "SECURE_VALUE_EMPTY"))
    bad = hs("secureValueTypePersonalDetails", "secureValueTypePassport", "secureValueTypePhone")
    bad[0]["hash"] = b"x" * 32
    r = await acc(ca, bad)
    check("stale hash", is_err(r, "SECURE_VALUE_HASH_INVALID"))
    r = await acc(ca, hs("secureValueTypePersonalDetails", "secureValueTypePassport", "secureValueTypePhone"),
                  credentials={**cred, "data": b""})
    check("credentials invalid", is_err(r, "CREDENTIALS_INVALID"))
    r = await acc(ca, hs("secureValueTypeEmail"))
    check("type outside scope", is_err(r, "SECURE_VALUE_TYPE_INVALID"))
    r = await acc(ca, hs("secureValueTypePersonalDetails", "secureValueTypePassport", "secureValueTypePhone"))
    check("acceptAuthorization", r._ == "boolTrue"
          and db.get_conn().execute("SELECT COUNT(*) c FROM passport_grants").fetchone()["c"] == 1)
    # delete + garbage collection of files
    r = await call(ca, "account.deleteSecureValue", types=[{"_": "secureValueTypePassport"}, {"_": "secureValueTypeIdentityCard"}])
    check("deleteSecureValue", r._ == "boolTrue")
    r = await call(ca, "account.getAllSecureValues")
    check("deleted", len(list(getattr(r, "data", r))) == 3)
    check("files garbage-collected", db.get_conn().execute("SELECT COUNT(*) c FROM secure_files").fetchone()["c"] == 0)

    # ================= Business profile =================
    # work hours
    wh = lambda spans, tz="Europe/Moscow": {"_": "businessWorkHours", "timezone_id": tz,
        "weekly_open": [{"_": "businessWeeklyOpen", "start_minute": a, "end_minute": b} for a, b in spans]}
    r = await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([]))
    check("hours empty", is_err(r, "BUSINESS_WORK_HOURS_EMPTY"))
    r = await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([(600, 500)]))
    check("hours reversed", is_err(r, "BUSINESS_WORK_HOURS_PERIOD_INVALID"))
    r = await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([(0, 600), (500, 900)]))
    check("hours overlap", is_err(r, "BUSINESS_WORK_HOURS_PERIOD_INVALID"))
    r = await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([(0, 100)], tz="Nowhere/Land"))
    check("hours bad tz", is_err(r, "BUSINESS_WORK_HOURS_TIMEZONE_INVALID"))
    r = await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([(i * 1440, i * 1440 + 1440) for i in range(7)]))
    check("hours always open", r._ == "boolTrue")
    f = await full(cb, alice)
    check("hours visible to others, open_now", f.business_work_hours.timezone_id == "Europe/Moscow"
          and len(f.business_work_hours.weekly_open) == 7 and f.business_work_hours.open_now)
    import velkryn.methods.account.account_biz as bz
    check("is_open_now false outside", not bz.is_open_now({"timezone_id": "UTC", "weekly_open": [(0, 1)]}, now=1_800_000_000))
    r = await call(ca, "account.updateBusinessWorkHours")
    f = await full(cb, alice)
    check("hours cleared", getattr(f, "business_work_hours", None) is None)
    await call(ca, "account.updateBusinessWorkHours", business_work_hours=wh([(0, 600)]))

    # location
    geo = {"_": "inputGeoPoint", "lat": 55.75, "long": 37.61}
    r = await call(ca, "account.updateBusinessLocation", geo_point=geo)
    check("location needs address", is_err(r, "BUSINESS_ADDRESS_INVALID"))
    r = await call(ca, "account.updateBusinessLocation", geo_point=geo, address="Red Square 1")
    check("location set", r._ == "boolTrue")
    f = await full(cb, alice)
    check("location visible", f.business_location.address == "Red Square 1" and abs(f.business_location.geo_point.lat - 55.75) < 1e-9)
    r = await call(ca, "account.updateBusinessLocation", address="Only text")
    f = await full(cb, alice)
    check("address only", f.business_location.address == "Only text" and getattr(f.business_location, "geo_point", None) is None)

    # intro
    r = await call(ca, "account.updateBusinessIntro", intro={"_": "inputBusinessIntro", "title": "x" * 40, "description": "d"})
    check("intro title too long", is_err(r, "BUSINESS_INTRO_TITLE_TOO_LONG"))
    r = await call(ca, "account.updateBusinessIntro", intro={"_": "inputBusinessIntro", "title": "Shop", "description": "d" * 80})
    check("intro desc too long", is_err(r, "BUSINESS_INTRO_DESCRIPTION_TOO_LONG"))
    r = await call(ca, "account.updateBusinessIntro", intro={"_": "inputBusinessIntro", "title": "Shop", "description": "We sell", "sticker": {"_": "inputDocument", "id": 5, "access_hash": 1, "file_reference": b""}})
    check("intro bad sticker", is_err(r, "DOCUMENT_INVALID"))
    info = db.add_media_file("document", alice["id"], "application/x-tgsticker", b"STK", file_name="s.tgs")
    r = await call(ca, "account.updateBusinessIntro", intro={"_": "inputBusinessIntro", "title": "Shop", "description": "We sell",
                   "sticker": {"_": "inputDocument", "id": info["id"], "access_hash": info["access_hash"], "file_reference": b""}})
    f = await full(cb, alice)
    check("intro visible with sticker", f.business_intro.title == "Shop" and f.business_intro.sticker.id == info["id"])

    # greeting / away (owner-only)
    rec = lambda **kw: {"_": "inputBusinessRecipients", **kw}
    gm = lambda **kw: {"_": "inputBusinessGreetingMessage", "shortcut_id": 1, "no_activity_days": 7, "recipients": rec(contacts=True), **kw}
    r = await call(ca, "account.updateBusinessGreetingMessage", message=gm(shortcut_id=0))
    check("greeting shortcut", is_err(r, "SHORTCUT_INVALID"))
    r = await call(ca, "account.updateBusinessGreetingMessage", message=gm(no_activity_days=5))
    check("greeting days", is_err(r, "BUSINESS_GREETING_NO_ACTIVITY_DAYS_INVALID"))
    r = await call(ca, "account.updateBusinessGreetingMessage", message=gm(recipients=rec()))
    check("greeting recipients empty", is_err(r, "BUSINESS_RECIPIENTS_EMPTY"))
    r = await call(ca, "account.updateBusinessGreetingMessage", message=gm(recipients=rec(users=[iu(bob)], exclude_selected=True)))
    check("greeting set", r._ == "boolTrue")
    f = await full(ca, alice)
    check("greeting visible to owner", f.business_greeting_message.shortcut_id == 1
          and f.business_greeting_message.recipients.users == [bob["id"]] and f.business_greeting_message.recipients.exclude_selected)
    f = await full(cb, alice)
    check("greeting hidden from others", getattr(f, "business_greeting_message", None) is None)
    am = lambda sched, **kw: {"_": "inputBusinessAwayMessage", "shortcut_id": 2, "schedule": sched, "recipients": rec(non_contacts=True), **kw}
    r = await call(ca, "account.updateBusinessAwayMessage", message=am({"_": "businessAwayMessageScheduleCustom", "start_date": 200, "end_date": 100}))
    check("away bad schedule", is_err(r, "BUSINESS_AWAY_MESSAGE_SCHEDULE_INVALID"))
    r = await call(ca, "account.updateBusinessAwayMessage", message=am({"_": "businessAwayMessageScheduleOutsideWorkHours"}, offline_only=True))
    check("away outside hours", r._ == "boolTrue")
    f = await full(ca, alice)
    check("away visible to owner", f.business_away_message.offline_only and f.business_away_message.schedule._ == "businessAwayMessageScheduleOutsideWorkHours")
    await call(ca, "account.updateBusinessWorkHours")
    r = await call(ca, "account.updateBusinessAwayMessage", message=am({"_": "businessAwayMessageScheduleOutsideWorkHours"}))
    check("away needs work hours", is_err(r, "BUSINESS_WORK_HOURS_EMPTY"))
    r = await call(ca, "account.updateBusinessAwayMessage", message=am({"_": "businessAwayMessageScheduleAlways"}))
    r = await call(ca, "account.updateBusinessAwayMessage")
    r = await call(ca, "account.updateBusinessGreetingMessage")
    f = await full(ca, alice)
    check("greeting/away cleared", getattr(f, "business_greeting_message", None) is None and getattr(f, "business_away_message", None) is None)

    # ================= connected bots =================
    brec = lambda **kw: {"_": "inputBusinessBotRecipients", **kw}
    r = await call(ca, "account.getConnectedBots")
    check("no connected bots", r._ == "account.connectedBots" and not r.connected_bots)
    r = await call(ca, "account.updateConnectedBot", bot=iu(bob), recipients=brec(contacts=True), rights={"_": "businessBotRights", "reply": True})
    check("connect non-bot", is_err(r, "BOT_INVALID"))
    r = await call(ca, "account.updateConnectedBot", bot=iu(bot), recipients=brec(), rights={"_": "businessBotRights", "reply": True})
    check("connect empty recipients", is_err(r, "BUSINESS_RECIPIENTS_EMPTY"))
    pushed.clear()
    r = await call(ca, "account.updateConnectedBot", bot=iu(bot), recipients=brec(contacts=True, users=[iu(bob)], exclude_users=[]),
                   rights={"_": "businessBotRights", "reply": True, "read_messages": True})
    check("connect bot", r._ == "updates")
    check("bot told", any(bot["id"] in ids and any(getattr(u, "_", "") == "updateBotBusinessConnect" for u in p.updates) for ids, p, _ in pushed))
    r = await call(ca, "account.getConnectedBots")
    cb0 = r.connected_bots[0]
    check("getConnectedBots", cb0.bot_id == bot["id"] and cb0.rights.reply and cb0.rights.read_messages and not cb0.rights.edit_name
          and cb0.recipients.contacts and cb0.recipients.users == [bob["id"]] and r.users[0].id == bot["id"])
    cid = db.get_conn().execute("SELECT connection_id FROM connected_bots").fetchone()["connection_id"]
    r = await call(cb, "account.getBotBusinessConnection", connection_id=cid)
    check("non-bot can't read connection", is_err(r, "BOT_METHOD_INVALID"))
    r = await call(cbot, "account.getBotBusinessConnection", connection_id="nope")
    check("unknown connection", is_err(r, "CONNECTION_ID_INVALID"))
    r = await call(cbot, "account.getBotBusinessConnection", connection_id=cid)
    check("bot reads connection", r._ == "updates" and r.updates[0].connection.user_id == alice["id"]
          and r.updates[0].connection.rights.reply and r.users[0].id == alice["id"])
    r = await call(ca, "account.toggleConnectedBotPaused", peer=ip(bob), paused=True)
    check("pause for peer", r._ == "boolTrue" and db.get_conn().execute("SELECT paused FROM connected_bot_peers").fetchone()["paused"] == 1)
    r = await call(ca, "account.toggleConnectedBotPaused", peer=ip(bob), paused=False)
    check("unpause", db.get_conn().execute("SELECT paused FROM connected_bot_peers").fetchone()["paused"] == 0)
    r = await call(ca, "account.disablePeerConnectedBot", peer=ip(bob))
    check("disable for peer", r._ == "boolTrue" and db.get_conn().execute("SELECT disabled FROM connected_bot_peers").fetchone()["disabled"] == 1)
    r = await call(ca, "account.toggleConnectedBotPaused", peer={"_": "inputPeerSelf"}, paused=True)
    check("pause self invalid", is_err(r, "PEER_ID_INVALID"))
    r = await call(cb, "account.toggleConnectedBotPaused", peer=ip(alice), paused=True)
    check("no bot connected", is_err(r, "BOT_BUSINESS_MISSING"))
    pushed.clear()
    r = await call(ca, "account.updateConnectedBot", deleted=True, bot=iu(bot), recipients=brec(contacts=True))
    check("disconnect", r._ == "updates" and not db.get_conn().execute("SELECT * FROM connected_bots").fetchall()
          and any(getattr(u, "_", "") == "updateBotBusinessConnect" and u.connection.disabled for _, p, _ in pushed for u in p.updates))
    r = await call(ca, "account.updateConnectedBot", deleted=True, bot=iu(bot), recipients=brec(contacts=True))
    check("disconnect twice", is_err(r, "BOT_BUSINESS_MISSING"))

    # ================= business chat links =================
    cl = lambda **kw: {"_": "inputBusinessChatLink", "message": "Hi, I'm interested", **kw}
    r = await call(ca, "account.createBusinessChatLink", link=cl(message="  "))
    check("link message empty", is_err(r, "MESSAGE_EMPTY"))
    r = await call(ca, "account.createBusinessChatLink", link=cl(title="t" * 40))
    check("link title too long", is_err(r, "CHATLINK_TITLE_TOO_LONG"))
    ents = [{"_": "messageEntityBold", "offset": 0, "length": 2}]
    r = await call(ca, "account.createBusinessChatLink", link=cl(title="Promo", entities=ents))
    check("create link", r._ == "businessChatLink" and r.link.startswith("https://t.me/m/") and r.title == "Promo"
          and r.views == 0 and r.entities[0]._ == "messageEntityBold")
    slug = r.link.rsplit("/", 1)[-1]
    r = await call(cb, "account.resolveBusinessChatLink", slug=slug)
    check("resolve link", r._ == "account.resolvedBusinessChatLinks" and r.peer.user_id == alice["id"]
          and r.message == "Hi, I'm interested" and r.entities[0].length == 2 and r.users[0].id == alice["id"])
    r = await call(cb, "account.resolveBusinessChatLink", slug="zzzz")
    check("resolve unknown", is_err(r, "CHATLINK_SLUG_EXPIRED"))
    r = await call(ca, "account.resolveBusinessChatLink", slug=slug)
    r = await call(ca, "account.getBusinessChatLinks")
    check("views counted (owner excluded)", r._ == "account.businessChatLinks" and len(r.links) == 1 and r.links[0].views == 1)
    r = await call(cb, "account.editBusinessChatLink", slug=slug, link=cl())
    check("edit foreign link", is_err(r, "CHATLINK_SLUG_EXPIRED"))
    r = await call(ca, "account.editBusinessChatLink", slug="https://t.me/m/" + slug, link=cl(message="New text", title="Promo 2"))
    check("edit link", r.message == "New text" and r.title == "Promo 2" and r.views == 1 and getattr(r, "entities", None) is None)
    r = await call(cb, "account.deleteBusinessChatLink", slug=slug)
    check("delete foreign link", is_err(r, "CHATLINK_SLUG_EXPIRED"))
    r = await call(ca, "account.deleteBusinessChatLink", slug=slug)
    check("delete link", r._ == "boolTrue")
    r = await call(ca, "account.getBusinessChatLinks")
    check("links empty", not r.links)
    for i in range(100):
        r = await call(ca, "account.createBusinessChatLink", link=cl())
    r = await call(ca, "account.createBusinessChatLink", link=cl())
    check("links limit", is_err(r, "CHATLINKS_TOO_MUCH"))

    # ================= paid messages =================
    r = await call(ca, "account.getPaidMessagesRevenue", user_id=iu(bob))
    check("revenue zero", r._ == "account.paidMessagesRevenue" and r.stars_amount == 0)
    r = await call(ca, "account.getPaidMessagesRevenue", user_id={"_": "inputUser", "user_id": 99999, "access_hash": 1})
    check("revenue bad user", is_err(r, "USER_ID_INVALID"))
    r = await call(ca, "account.toggleNoPaidMessagesException", user_id=iu(bob))
    check("add exception", r._ == "boolTrue" and bz.has_no_paid_exception(alice["id"], bob["id"]))
    r = await call(ca, "account.toggleNoPaidMessagesException", user_id=iu(bob), require_payment=True)
    check("remove exception", r._ == "boolTrue" and not bz.has_no_paid_exception(alice["id"], bob["id"]))
    r = await call(ca, "account.toggleNoPaidMessagesException", user_id={"_": "inputUserSelf"})
    check("exception for self", is_err(r, "USER_ID_INVALID"))
    r = await call(ca, "account.toggleNoPaidMessagesException", user_id=iu(bob), parent_peer=ip(bob))
    check("parent must be channel", is_err(r, "PEER_ID_INVALID"))

    # ---- account deletion wipes the new data too
    await call(ca, "account.updateConnectedBot", bot=iu(bot), recipients=brec(contacts=True), rights={"_": "businessBotRights", "reply": True})
    await call(ca, "account.toggleNoPaidMessagesException", user_id=iu(bob))
    r = await call(ca, "account.deleteAccount", reason="bye", password={"_": "inputCheckPasswordEmpty"})
    check("delete needs 2FA proof", is_err(r, "PASSWORD_HASH_INVALID"))
    db.clear_password(alice["id"])
    r = await call(ca, "account.deleteAccount", reason="bye")
    check("deleteAccount", r._ == "boolTrue")
    left = {t: db.get_conn().execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"] for t in (
        "secure_values", "secure_files", "business_chat_links", "connected_bots", "connected_bot_peers", "no_paid_exceptions")}
    check("business/passport data wiped", not any(left.values()))
    r = await call(cb, "account.resolveBusinessChatLink", slug="whatever")
    check("links gone", is_err(r, "CHATLINK_SLUG_EXPIRED"))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
