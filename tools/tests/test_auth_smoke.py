"""Smoke test for auth.* (all 26 methods) and the account.*Passkey* methods.

Same harness as test_contacts_smoke.py: requests are serialized and parsed
back through the TL codec, responses are round-tripped through the codec too,
a throwaway sqlite database is used and no socket is bound.

Run with:  DISABLE_HR=1 python3 tools/test_auth_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
os.environ.setdefault("VELKRYN_ENFORCE_MSGID", "0")
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")  # hand-built frames carry salt 0
import base64
import hashlib
import json
import os
import struct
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_auth_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.auth.auth as auth_mod
import velkryn.methods.db.auth_db as adb
from velkryn.tl import TL
from velkryn.utils import kdf


class FakeClient:
    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.session_id = 1
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)
        self.sent = []

    async def send(self, payload, session_id):
        self.sent.append(payload)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def cbor(v):
    """Tiny CBOR encoder for the test's attestation objects / COSE keys."""
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        if n < 256:
            return bytes([major << 5 | 24, n])
        if n < 65536:
            return bytes([major << 5 | 25]) + n.to_bytes(2, "big")
        return bytes([major << 5 | 26]) + n.to_bytes(4, "big")

    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        return head(3, len(v.encode())) + v.encode()
    if isinstance(v, dict):
        return head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in v.items())
    raise TypeError(v)


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def roundtrip(result):
        if isinstance(result, dict):
            result = TL.from_dict(result)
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

    async def call(client, name, _msg_id=1, _session=1, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, client)))))
        res = await pilt.handlers[name][0](client, Msg(req, _msg_id), _session)
        assert res is not None, f"{name}: no result"
        if isinstance(res, dict) and res.get("_") == "rpc_error":
            return TL.from_dict(res)
        return roundtrip(res)

    def is_err(res, message):
        return res._ == "rpc_error" and res.error_message == message

    def is_true(res):
        return res._ == "boolTrue"

    # ---- every method of the schema has a handler
    schema = sorted(
        k for k in NAME_MAP
        if k.startswith("auth.") and NAME_MAP[k].get("kind", "function") != "constructor"
        and k.split(".")[1][0].islower()
    )
    expected = [
        "sendCode", "signUp", "signIn", "logOut", "resetAuthorizations", "exportAuthorization",
        "importAuthorization", "bindTempAuthKey", "importBotAuthorization", "checkPassword",
        "requestPasswordRecovery", "recoverPassword", "resendCode", "cancelCode", "dropTempAuthKeys",
        "exportLoginToken", "importLoginToken", "acceptLoginToken", "checkRecoveryPassword",
        "importWebTokenAuthorization", "requestFirebaseSms", "resetLoginEmail", "reportMissingCode",
        "checkPaidAuth", "initPasskeyLogin", "finishPasskeyLogin",
    ]
    check("26 auth methods expected", len(expected) == 26)
    check("every expected method is in the schema", all(f"auth.{e}" in schema for e in expected))
    check("every auth.* method has a handler", all(f"auth.{e}" in pilt.handlers for e in expected))

    alice = db.create_user(phone="20000000001", first_name="Alice")
    bob = db.create_user(phone="20000000002", first_name="Bob")
    db.bind_session("111", alice["id"])
    ca = FakeClient(pilt, 111)

    def fresh(n):
        return FakeClient(pilt, n)

    # ---- sendCode / resendCode / signIn
    c1 = fresh(1001)
    r = await call(c1, "auth.sendCode", phone_number="bad", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    check("sendCode: invalid phone -> PHONE_NUMBER_INVALID", is_err(r, "PHONE_NUMBER_INVALID"))
    r = await call(c1, "auth.sendCode", phone_number="20000000003", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    h = r.phone_code_hash
    check("sendCode: type app, next_type sms", r._ == "auth.sentCode" and r.type._ == "auth.sentCodeTypeApp" and r.next_type._ == "auth.codeTypeSms")
    r = await call(c1, "auth.resendCode", phone_number="20000000003", phone_code_hash="nope")
    check("resendCode: wrong hash -> PHONE_CODE_EXPIRED", is_err(r, "PHONE_CODE_EXPIRED"))
    r = await call(c1, "auth.resendCode", phone_number="20000000003", phone_code_hash=h)
    check("resendCode #1: sms, next call", r.type._ == "auth.sentCodeTypeSms" and r.next_type._ == "auth.codeTypeCall" and r.phone_code_hash == h)
    r = await call(c1, "auth.resendCode", phone_number="20000000003", phone_code_hash=h)
    check("resendCode #2: call, no next", r.type._ == "auth.sentCodeTypeCall" and getattr(r, "next_type", None) is None)
    r = await call(c1, "auth.resendCode", phone_number="20000000003", phone_code_hash=h)
    check("resendCode #3 -> SEND_CODE_UNAVAILABLE", is_err(r, "SEND_CODE_UNAVAILABLE"))
    r = await call(c1, "auth.resetLoginEmail", phone_number="20000000003", phone_code_hash=h)
    check("resetLoginEmail -> sentCode via sms", r._ == "auth.sentCode" and r.type._ == "auth.sentCodeTypeSms")
    r = await call(c1, "auth.checkPaidAuth", phone_number="20000000003", phone_code_hash=h, form_id=5)
    check("checkPaidAuth -> sentCode", r._ == "auth.sentCode")
    r = await call(c1, "auth.requestFirebaseSms", phone_number="20000000003", phone_code_hash=h)
    check("requestFirebaseSms -> true", is_true(r))
    r = await call(c1, "auth.requestFirebaseSms", phone_number="20000000003", phone_code_hash="zzz")
    check("requestFirebaseSms: wrong hash -> PHONE_CODE_EXPIRED", is_err(r, "PHONE_CODE_EXPIRED"))
    r = await call(c1, "auth.reportMissingCode", phone_number="20000000003", phone_code_hash=h, mnc="262")
    check("reportMissingCode -> true", is_true(r))
    r = await call(c1, "auth.signIn", phone_number="20000000003", phone_code_hash=h, phone_code=auth_mod.LOGIN_CODE)
    check("signIn after resends still works", r._ == "auth.authorization")

    # ---- exportAuthorization / importAuthorization
    r = await call(fresh(1002), "auth.exportAuthorization", dc_id=2)
    check("exportAuthorization: unauthorized -> AUTH_KEY_UNREGISTERED", is_err(r, "AUTH_KEY_UNREGISTERED"))
    r = await call(ca, "auth.exportAuthorization", dc_id=4)
    check("exportAuthorization: other DC -> DC_ID_INVALID", is_err(r, "DC_ID_INVALID"))
    exp = await call(ca, "auth.exportAuthorization", dc_id=2)
    check("exportAuthorization -> id + bytes", exp._ == "auth.exportedAuthorization" and exp.id == alice["id"] and len(exp.bytes) > 16)
    c2 = fresh(1003)
    r = await call(c2, "auth.importAuthorization", id=alice["id"], bytes=b"wrong")
    check("importAuthorization: bad bytes -> AUTH_BYTES_INVALID", is_err(r, "AUTH_BYTES_INVALID"))
    r = await call(c2, "auth.importAuthorization", id=alice["id"], bytes=exp.bytes)
    check("importAuthorization signs the connection in", r._ == "auth.authorization" and db.get_session_user("1003")["id"] == alice["id"])
    r = await call(fresh(1004), "auth.importAuthorization", id=alice["id"], bytes=exp.bytes)
    check("importAuthorization: bytes are single use", is_err(r, "AUTH_BYTES_INVALID"))

    # ---- bots
    bot, token = adb.create_bot("Helper", "helper_bot")
    c3 = fresh(1005)
    r = await call(c3, "auth.importBotAuthorization", flags=0, api_id=1, api_hash="x", bot_auth_token="1:bad")
    check("importBotAuthorization: bad token -> ACCESS_TOKEN_INVALID", is_err(r, "ACCESS_TOKEN_INVALID"))
    r = await call(c3, "auth.importBotAuthorization", flags=0, api_id=1, api_hash="x", bot_auth_token=token)
    check("importBotAuthorization -> bot user without phone", r._ == "auth.authorization" and r.user.bot and not getattr(r.user, "phone", None))

    # ---- web token
    wt = adb.new_web_token(alice["id"])
    c4 = fresh(1006)
    r = await call(c4, "auth.importWebTokenAuthorization", api_id=1, api_hash="x", web_auth_token="nope")
    check("importWebToken: bad token -> AUTH_TOKEN_INVALID", is_err(r, "AUTH_TOKEN_INVALID"))
    r = await call(c4, "auth.importWebTokenAuthorization", api_id=1, api_hash="x", web_auth_token=wt)
    check("importWebToken -> authorization", r._ == "auth.authorization" and r.user.id == alice["id"])
    r = await call(fresh(1007), "auth.importWebTokenAuthorization", api_id=1, api_hash="x", web_auth_token=wt)
    check("importWebToken: single use", is_err(r, "AUTH_TOKEN_INVALID"))

    # ---- QR login
    qr = fresh(2001)
    pilt.clients["2001"] = {qr}
    t1 = await call(qr, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    check("exportLoginToken -> loginToken with a real expiry", t1._ == "auth.loginToken" and t1.expires > time.time() and len(t1.token) == 32)
    t2 = await call(qr, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    check("exportLoginToken: a new call rotates the token", t2.token != t1.token)
    r = await call(ca, "auth.acceptLoginToken", token=t1.token)
    check("acceptLoginToken: superseded token -> AUTH_TOKEN_INVALID", is_err(r, "AUTH_TOKEN_INVALID"))
    r = await call(fresh(2002), "auth.acceptLoginToken", token=t2.token)
    check("acceptLoginToken: unauthorized scanner -> AUTH_KEY_UNREGISTERED", is_err(r, "AUTH_KEY_UNREGISTERED"))
    r = await call(ca, "auth.importLoginToken", token=t2.token)
    check("importLoginToken: not accepted yet -> same loginToken", r._ == "auth.loginToken" and r.token == t2.token)
    r = await call(ca, "auth.acceptLoginToken", token=t2.token)
    check("acceptLoginToken -> Authorization of the new device", r._ == "authorization")
    check("acceptLoginToken pushes updateLoginToken to the QR device",
          any(getattr(p, "_", "") == "updateShort" and p.update._ == "updateLoginToken" for p in qr.sent))
    r = await call(ca, "auth.acceptLoginToken", token=t2.token)
    check("acceptLoginToken twice -> AUTH_TOKEN_ALREADY_ACCEPTED", is_err(r, "AUTH_TOKEN_ALREADY_ACCEPTED"))
    r = await call(qr, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    check("exportLoginToken after accept -> loginTokenSuccess", r._ == "auth.loginTokenSuccess" and r.authorization.user.id == alice["id"])
    check("the QR device is now signed in", db.get_session_user("2001")["id"] == alice["id"])
    r = await call(fresh(2003), "auth.importLoginToken", token=t2.token)
    check("importLoginToken: consumed token -> AUTH_TOKEN_ALREADY_ACCEPTED", is_err(r, "AUTH_TOKEN_ALREADY_ACCEPTED"))
    r = await call(fresh(2003), "auth.importLoginToken", token=b"x" * 32)
    check("importLoginToken: unknown -> AUTH_TOKEN_INVALID", is_err(r, "AUTH_TOKEN_INVALID"))
    # migration path: accepted token redeemed from a different connection
    qr2 = fresh(2004)
    t3 = await call(qr2, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    await call(ca, "auth.acceptLoginToken", token=t3.token)
    r = await call(fresh(2005), "auth.importLoginToken", token=t3.token)
    check("importLoginToken: accepted token signs another connection in", r._ == "auth.loginTokenSuccess" and db.get_session_user("2005")["id"] == alice["id"])
    # expiry
    qr3 = fresh(2006)
    t4 = await call(qr3, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    db.get_conn().execute("UPDATE login_tokens SET expires_at = ? WHERE token = ?", (int(time.time()) - 5, t4.token))
    db.get_conn().commit()
    r = await call(ca, "auth.acceptLoginToken", token=t4.token)
    check("acceptLoginToken: expired -> AUTH_TOKEN_EXPIRED", is_err(r, "AUTH_TOKEN_EXPIRED"))
    r = await call(fresh(2007), "auth.importLoginToken", token=t4.token)
    check("importLoginToken: expired -> AUTH_TOKEN_EXPIRED", is_err(r, "AUTH_TOKEN_EXPIRED"))
    # QR login for an account with a cloud password
    from velkryn.utils.srp import DEFAULT_G, p_bytes
    db.set_password(bob["id"], b"s1" * 8, b"s2" * 8, DEFAULT_G, p_bytes(), b"\x01" * 256, "hint", "bob.smith@example.com")
    db.bind_session("222", bob["id"])
    cb = FakeClient(pilt, 222)
    qr4 = fresh(2008)
    t5 = await call(qr4, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    await call(cb, "auth.acceptLoginToken", token=t5.token)
    r = await call(qr4, "auth.exportLoginToken", api_id=1, api_hash="x", except_ids=[])
    check("QR login of a 2FA account -> SESSION_PASSWORD_NEEDED", is_err(r, "SESSION_PASSWORD_NEEDED"))
    check("... and the session waits on checkPassword", db.get_session("2008")["pending_password_user_id"] == bob["id"])

    # ---- password recovery (qr4 is now mid-login for bob)
    r = await call(fresh(3001), "auth.requestPasswordRecovery")
    check("requestPasswordRecovery: nobody -> PASSWORD_RECOVERY_NA", is_err(r, "PASSWORD_RECOVERY_NA"))
    r = await call(qr4, "auth.checkRecoveryPassword", code="123456")
    check("checkRecoveryPassword before request -> PASSWORD_RECOVERY_NA", is_err(r, "PASSWORD_RECOVERY_NA"))
    r = await call(qr4, "auth.requestPasswordRecovery")
    check("requestPasswordRecovery -> masked e-mail", r._ == "auth.passwordRecovery" and r.email_pattern == "b***h@e***.com")
    code = db.get_conn().execute("SELECT code FROM password_recovery WHERE user_id = ?", (bob["id"],)).fetchone()["code"]
    r = await call(qr4, "auth.checkRecoveryPassword", code="")
    check("checkRecoveryPassword: empty -> CODE_EMPTY", is_err(r, "CODE_EMPTY"))
    r = await call(qr4, "auth.checkRecoveryPassword", code="000000" if code != "000000" else "111111")
    check("checkRecoveryPassword: wrong -> CODE_INVALID", is_err(r, "CODE_INVALID"))
    r = await call(qr4, "auth.checkRecoveryPassword", code=code)
    check("checkRecoveryPassword: right -> true", is_true(r))
    new_settings = {
        "_": "account.passwordInputSettings",
        "new_algo": {"_": "passwordKdfAlgoSHA256SHA256PBKDF2HMACSHA512iter100000SHA256ModPow",
                     "salt1": b"n1" * 8, "salt2": b"n2" * 8, "g": DEFAULT_G, "p": p_bytes()},
        "new_password_hash": b"\x02" * 256,
        "hint": "new hint",
        "email": "bob.smith@example.com",
    }
    r = await call(qr4, "auth.recoverPassword", code=code, new_settings=new_settings)
    check("recoverPassword with new settings -> authorization", r._ == "auth.authorization" and r.user.id == bob["id"])
    pw = db.get_password_row(bob["id"])
    check("... password replaced, session bound, recovery code spent",
          bytes(pw["verifier"]) == b"\x02" * 256 and db.get_session_user("2008")["id"] == bob["id"]
          and db.get_session("2008")["pending_password_user_id"] is None)
    r = await call(qr4, "auth.checkRecoveryPassword", code=code)
    check("recovery code is single use", is_err(r, "PASSWORD_RECOVERY_NA"))
    # no new_settings = remove the password; expiry; attempts
    await call(qr4, "auth.requestPasswordRecovery")
    code = db.get_conn().execute("SELECT code FROM password_recovery WHERE user_id = ?", (bob["id"],)).fetchone()["code"]
    db.get_conn().execute("UPDATE password_recovery SET expires_at = ? WHERE user_id = ?", (int(time.time()) - 1, bob["id"]))
    db.get_conn().commit()
    r = await call(qr4, "auth.recoverPassword", code=code)
    check("recoverPassword: expired -> PASSWORD_RECOVERY_EXPIRED", is_err(r, "PASSWORD_RECOVERY_EXPIRED"))
    await call(qr4, "auth.requestPasswordRecovery")
    wrong = "999999"
    for _ in range(auth_mod.adb.RECOVERY_MAX_ATTEMPTS):
        await call(qr4, "auth.checkRecoveryPassword", code=wrong)
    code = db.get_conn().execute("SELECT code FROM password_recovery WHERE user_id = ?", (bob["id"],)).fetchone()["code"]
    r = await call(qr4, "auth.checkRecoveryPassword", code=code)
    check("recovery code dies after too many wrong attempts", r._ == "rpc_error")
    await call(qr4, "auth.requestPasswordRecovery")
    code = db.get_conn().execute("SELECT code FROM password_recovery WHERE user_id = ?", (bob["id"],)).fetchone()["code"]
    r = await call(qr4, "auth.recoverPassword", code=code)
    check("recoverPassword without new settings removes the password", r._ == "auth.authorization" and db.get_password_row(bob["id"]) is None)
    r = await call(qr4, "auth.requestPasswordRecovery")
    check("requestPasswordRecovery without a password/e-mail -> PASSWORD_RECOVERY_NA", is_err(r, "PASSWORD_RECOVERY_NA"))

    # ---- temp auth keys
    async def who(client):
        """Which user this connection acts as (via auth.exportAuthorization)."""
        r = await call(client, "auth.exportAuthorization", dc_id=2)
        return None if r._ == "rpc_error" else r.id

    perm_key = os.urandom(256)
    perm_id = int.from_bytes(hashlib.sha1(perm_key).digest()[-8:], "little")
    db.save_auth_key(str(perm_id), perm_key)
    db.bind_session(str(perm_id), alice["id"])
    temp_id = 4242
    ct = FakeClient(pilt, temp_id)
    check("a fresh temp key is anonymous", await who(ct) is None)
    import tgcrypto

    def encrypted_bind(nonce, temp_session, expires, msg_id, temp_key_id=temp_id):
        inner = struct.pack("<Iqqqqi", 0x75A3F765, nonce, temp_key_id, perm_id - (1 << 64) if perm_id >= 1 << 63 else perm_id, temp_session, expires)
        plain = os.urandom(8) + os.urandom(8) + struct.pack("<qiI", msg_id, 0, len(inner)) + inner
        plain += os.urandom(-len(plain) % 16 + 16)
        msg_key = hashlib.sha256(perm_key[88:120] + plain).digest()[8:24]
        k, iv = kdf(perm_key, msg_key, True)
        return perm_id.to_bytes(8, "little") + msg_key + tgcrypto.ige256_encrypt(plain, k, iv)

    signed_perm = perm_id - (1 << 64) if perm_id >= 1 << 63 else perm_id
    exp_at = int(time.time()) + 3600
    r = await call(ct, "auth.bindTempAuthKey", _msg_id=77, _session=9, perm_auth_key_id=signed_perm, nonce=5,
                   expires_at=exp_at, encrypted_message=encrypted_bind(6, 9, exp_at, 77))
    check("bindTempAuthKey: wrong nonce -> ENCRYPTED_MESSAGE_INVALID", is_err(r, "ENCRYPTED_MESSAGE_INVALID"))
    r = await call(ct, "auth.bindTempAuthKey", _msg_id=77, _session=9, perm_auth_key_id=signed_perm, nonce=5,
                   expires_at=exp_at, encrypted_message=os.urandom(64))
    check("bindTempAuthKey: garbage -> ENCRYPTED_MESSAGE_INVALID", is_err(r, "ENCRYPTED_MESSAGE_INVALID"))
    r = await call(ct, "auth.bindTempAuthKey", _msg_id=77, _session=9, perm_auth_key_id=signed_perm, nonce=5,
                   expires_at=exp_at, encrypted_message=encrypted_bind(5, 9, exp_at, 77))
    check("bindTempAuthKey -> true", is_true(r))
    check("the temp key now acts as the permanent key's user", await who(ct) == alice["id"])
    check("pushes to the user reach the temp key too", str(temp_id) in db.get_sessions_for_user(alice["id"]))
    r = await call(ct, "auth.bindTempAuthKey", _msg_id=77, _session=9, perm_auth_key_id=signed_perm, nonce=5,
                   expires_at=exp_at, encrypted_message=encrypted_bind(5, 9, exp_at, 77))
    check("bindTempAuthKey is idempotent for the same permanent key", is_true(r))
    perm2_key = os.urandom(256)
    perm2_id = int.from_bytes(hashlib.sha1(perm2_key).digest()[-8:], "little")
    db.save_auth_key(str(perm2_id), perm2_key)
    check("bindTempAuthKey: binding to itself -> TEMP_AUTH_KEY_EMPTY",
          is_err(await call(FakeClient(pilt, perm_id), "auth.bindTempAuthKey", perm_auth_key_id=signed_perm, nonce=1,
                            expires_at=exp_at, encrypted_message=b"x" * 48), "TEMP_AUTH_KEY_EMPTY"))
    # expired binding no longer authorizes
    db.get_conn().execute("UPDATE temp_auth_keys SET expires_at = ? WHERE temp_auth_key_id = ?", (int(time.time()) - 1, str(temp_id)))
    db.get_conn().commit()
    check("an expired temp key is anonymous again", await who(ct) is None)
    db.get_conn().execute("UPDATE temp_auth_keys SET expires_at = ? WHERE temp_auth_key_id = ?", (exp_at, str(temp_id)))
    db.get_conn().commit()
    r = await call(FakeClient(pilt, perm_id), "auth.dropTempAuthKeys", except_auth_keys=[temp_id])
    check("dropTempAuthKeys keeps the excepted key", is_true(r) and adb.get_perm_for_temp(str(temp_id)) == str(perm_id))
    r = await call(FakeClient(pilt, perm_id), "auth.dropTempAuthKeys", except_auth_keys=[])
    check("dropTempAuthKeys drops the rest", is_true(r) and adb.get_perm_for_temp(str(temp_id)) is None and await who(ct) is None)

    # ---- passkeys
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    priv = ec.generate_private_key(ec.SECP256R1())
    nums = priv.public_key().public_numbers()
    cose = cbor({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
    cred_id = os.urandom(32)
    rp_hash = hashlib.sha256(auth_mod.RP_ID.encode()).digest()

    r = await call(fresh(5001), "account.initPasskeyRegistration")
    check("initPasskeyRegistration: unauthorized -> AUTH_KEY_UNREGISTERED", is_err(r, "AUTH_KEY_UNREGISTERED"))
    r = await call(ca, "account.initPasskeyRegistration")
    opts = json.loads(r.options.data)["publicKey"]
    check("passkey options are wrapped in a single \"publicKey\" key (what the Android client parses)", list(json.loads(r.options.data)) == ["publicKey"])
    check("initPasskeyRegistration -> WebAuthn creation options", r._ == "account.passkeyRegistrationOptions" and opts["rp"]["id"] == auth_mod.RP_ID and opts["challenge"])

    def reg_credential(challenge_b64, cdtype="webauthn.create", cid=cred_id):
        auth_data = rp_hash + bytes([0x45]) + (0).to_bytes(4, "big") + b"\x00" * 16 + len(cid).to_bytes(2, "big") + cid + cose
        return {
            "_": "inputPasskeyCredentialPublicKey", "id": b64u(cid), "raw_id": b64u(cid),
            "response": {
                "_": "inputPasskeyResponseRegister",
                "client_data": {"_": "dataJSON", "data": json.dumps({"type": cdtype, "challenge": challenge_b64, "origin": "https://x"})},
                "attestation_data": cbor({"fmt": "none", "attStmt": {}, "authData": auth_data}),
            },
        }

    r = await call(ca, "account.registerPasskey", credential=reg_credential(b64u(b"wrong")))
    check("registerPasskey: wrong challenge -> PASSKEY_REGISTRATION_INVALID", is_err(r, "PASSKEY_REGISTRATION_INVALID"))
    r = await call(ca, "account.initPasskeyRegistration")
    opts = json.loads(r.options.data)["publicKey"]
    r = await call(ca, "account.registerPasskey", credential=reg_credential(opts["challenge"]))
    check("registerPasskey -> passkey", r._ == "passkey" and r.id == b64u(cred_id))
    r = await call(ca, "account.getPasskeys")
    check("getPasskeys lists it", len(r.passkeys) == 1 and r.passkeys[0].id == b64u(cred_id))

    def login_credential(challenge_b64, sign_count=1, key=priv, handle=None):
        cd = json.dumps({"type": "webauthn.get", "challenge": challenge_b64, "origin": "https://x"})
        auth_data = rp_hash + bytes([0x05]) + sign_count.to_bytes(4, "big")
        sig = key.sign(auth_data + hashlib.sha256(cd.encode()).digest(), ec.ECDSA(hashes.SHA256()))
        return {
            "_": "inputPasskeyCredentialPublicKey", "id": b64u(cred_id), "raw_id": b64u(cred_id),
            "response": {
                "_": "inputPasskeyResponseLogin",
                "client_data": {"_": "dataJSON", "data": cd},
                "authenticator_data": auth_data, "signature": sig,
                "user_handle": handle if handle is not None else b64u(f"2:{alice['id']}".encode()),
            },
        }

    pk_client = fresh(5002)
    r = await call(pk_client, "auth.initPasskeyLogin", api_id=1, api_hash="x")
    lopts = json.loads(r.options.data)["publicKey"]
    check("initPasskeyLogin -> WebAuthn request options", r._ == "auth.passkeyLoginOptions" and lopts["rpId"] == auth_mod.RP_ID)
    other = ec.generate_private_key(ec.SECP256R1())
    r = await call(pk_client, "auth.finishPasskeyLogin", credential=login_credential(lopts["challenge"], key=other))
    check("finishPasskeyLogin: wrong signature -> PASSKEY_CREDENTIAL_INVALID", is_err(r, "PASSKEY_CREDENTIAL_INVALID"))
    r = await call(pk_client, "auth.finishPasskeyLogin", credential=login_credential(lopts["challenge"]))
    check("finishPasskeyLogin: challenge is single use", is_err(r, "PASSKEY_CREDENTIAL_INVALID"))
    r = await call(pk_client, "auth.initPasskeyLogin", api_id=1, api_hash="x")
    lopts = json.loads(r.options.data)["publicKey"]
    r = await call(pk_client, "auth.finishPasskeyLogin", credential=login_credential(b64u(b"nope")))
    check("finishPasskeyLogin: wrong challenge -> PASSKEY_CREDENTIAL_INVALID", is_err(r, "PASSKEY_CREDENTIAL_INVALID"))
    r = await call(pk_client, "auth.initPasskeyLogin", api_id=1, api_hash="x")
    lopts = json.loads(r.options.data)["publicKey"]
    r = await call(pk_client, "auth.finishPasskeyLogin", credential=login_credential(lopts["challenge"], handle=b64u(b"2:999")))
    check("finishPasskeyLogin: wrong user handle -> PASSKEY_CREDENTIAL_INVALID", is_err(r, "PASSKEY_CREDENTIAL_INVALID"))
    r = await call(pk_client, "auth.initPasskeyLogin", api_id=1, api_hash="x")
    lopts = json.loads(r.options.data)["publicKey"]
    r = await call(pk_client, "auth.finishPasskeyLogin", credential=login_credential(lopts["challenge"]))
    check("finishPasskeyLogin -> authorization", r._ == "auth.authorization" and r.user.id == alice["id"] and db.get_session_user("5002")["id"] == alice["id"])
    # DC-migration style: challenge issued to one key, finished by another connection
    c_a, c_b = fresh(5003), fresh(5004)
    r = await call(c_a, "auth.initPasskeyLogin", api_id=1, api_hash="x")
    lopts = json.loads(r.options.data)["publicKey"]
    r = await call(c_b, "auth.finishPasskeyLogin", from_dc_id=2, from_auth_key_id=5003, credential=login_credential(lopts["challenge"], sign_count=2))
    check("finishPasskeyLogin honours from_auth_key_id", r._ == "auth.authorization")
    r = await call(fresh(5005), "auth.initPasskeyLogin", api_id=1, api_hash="x")
    r = await call(fresh(5006), "auth.finishPasskeyLogin", credential={"_": "inputPasskeyCredentialFirebasePNV", "pnv_token": "t"})
    check("finishPasskeyLogin: Firebase PNV is rejected", is_err(r, "PASSKEY_CREDENTIAL_INVALID"))
    r = await call(ca, "account.deletePasskey", id="nope")
    check("deletePasskey: unknown -> PASSKEY_ID_INVALID", is_err(r, "PASSKEY_ID_INVALID"))
    r = await call(ca, "account.deletePasskey", id=b64u(cred_id))
    check("deletePasskey -> true", is_true(r) and not adb.list_passkeys(alice["id"]))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


if __name__ == "__main__":
    asyncio.run(run())
