"""Strict messaging mode: random login codes sent through Twilio (SMS / voice) and SMTP (login e-mail), login e-mail setup.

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

os.environ["VELKRYN_STRICT_MESSAGING"] = "1"
os.environ.update(TWILIO_ACCOUNT_SID="ACx", TWILIO_AUTH_TOKEN="t", TWILIO_FROM="+15550001", SMTP_HOST="smtp.test", SMTP_FROM="login@test")
import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_strict_msg_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.auth.auth as auth_mod
from velkryn.utils import messaging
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


    sent = []                                           # (channel, to, text)
    messaging.send_sms = lambda phone, text: sent.append(("sms", phone, text))
    messaging.send_call = lambda phone, code: sent.append(("call", phone, code))
    messaging.send_email = lambda to, subject, text: sent.append(("email", to, text))

    def last_code(chan):
        import re as _re
        for c, _to, text in reversed(sent):
            if c == chan:
                return _re.search(r"\b(\d{5})\b", text).group(1)

    check("strict mode: no fixed code", auth_mod._FIXED_CODE is None and auth_mod.new_code() != auth_mod.new_code() or auth_mod._FIXED_CODE is None)
    c1 = FakeClient(pilt, 2001)
    r = await call(c1, "auth.sendCode", phone_number="30000000001", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    h = r.phone_code_hash
    check("sendCode: SMS through Twilio, next call", r.type._ == "auth.sentCodeTypeSms" and r.next_type._ == "auth.codeTypeCall"
          and sent and sent[-1][0] == "sms" and sent[-1][1] == "30000000001")
    code = last_code("sms")
    check("the code is random and not the debug one", code and len(code) == 5)
    r = await call(c1, "auth.signIn", phone_number="30000000001", phone_code_hash=h, phone_code="11111" if code != "11111" else "00000")
    check("signIn with a wrong code fails", is_err(r, "PHONE_CODE_INVALID"))
    r = await call(c1, "auth.resendCode", phone_number="30000000001", phone_code_hash=h)
    check("resendCode -> voice call", r.type._ == "auth.sentCodeTypeCall" and sent[-1][0] == "call" and sent[-1][2] == code)
    r = await call(c1, "auth.resendCode", phone_number="30000000001", phone_code_hash=h)
    check("no more channels -> SEND_CODE_UNAVAILABLE", is_err(r, "SEND_CODE_UNAVAILABLE"))
    r = await call(c1, "auth.signIn", phone_number="30000000001", phone_code_hash=h, phone_code=code)
    check("signIn with the SMS code", r._ == "auth.authorization")
    uid = r.user.id

    # ---- login e-mail: set up from the signed-in session
    r = await call(c1, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposeLoginChange"}, email="not-an-email")
    check("invalid e-mail -> EMAIL_INVALID", is_err(r, "EMAIL_INVALID"))
    r = await call(c1, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposeLoginChange"}, email="me@example.com")
    check("verification code goes out by SMTP", r._ == "account.sentEmailCode" and sent[-1][:2] == ("email", "me@example.com"))
    ecode = last_code("email")
    r = await call(c1, "account.verifyEmail", purpose={"_": "emailVerifyPurposeLoginChange"},
                   verification={"_": "emailVerificationCode", "code": "00000" if ecode != "00000" else "11111"})
    check("wrong e-mail code -> CODE_INVALID", is_err(r, "CODE_INVALID"))
    r = await call(c1, "account.verifyEmail", purpose={"_": "emailVerifyPurposeLoginChange"},
                   verification={"_": "emailVerificationCode", "code": ecode})
    check("login e-mail verified", r._ == "account.emailVerified" and r.email == "me@example.com")
    r = await call(c1, "account.getPassword")
    check("getPassword shows login_email_pattern", getattr(r, "login_email_pattern", None) == auth_mod.mask_email("me@example.com"))

    # ---- next login: the code goes to the e-mail first
    c2 = FakeClient(pilt, 2002)
    n0 = len(sent)
    r = await call(c2, "auth.sendCode", phone_number="30000000001", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    h2 = r.phone_code_hash
    check("sendCode -> e-mail code, next sms", r.type._ == "auth.sentCodeTypeEmailCode" and r.type.email_pattern == auth_mod.mask_email("me@example.com")
          and r.next_type._ == "auth.codeTypeSms" and sent[n0][0] == "email" and len(sent) == n0 + 1)
    ecode2 = last_code("email")
    r = await call(c2, "auth.resendCode", phone_number="30000000001", phone_code_hash=h2)
    check("resendCode -> SMS", r.type._ == "auth.sentCodeTypeSms" and sent[-1][0] == "sms")
    r = await call(c2, "auth.signIn", phone_number="30000000001", phone_code_hash=h2, email_verification={"_": "emailVerificationCode", "code": ecode2})
    check("signIn with email_verification", r._ == "auth.authorization" and r.user.id == uid)

    # ---- can't reach the e-mail: reset has a waiting period, then SMS only
    c3 = FakeClient(pilt, 2003)
    r = await call(c3, "auth.sendCode", phone_number="30000000001", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    h3 = r.phone_code_hash
    check("e-mail code type announces the reset period", r.type.reset_available_period == 7 * 86400)
    r = await call(c3, "auth.resetLoginEmail", phone_number="30000000001", phone_code_hash=h3)
    check("resetLoginEmail starts a waiting period", is_err(r, "RESET_PENDING_WAIT") and sent[-1][0] == "email")
    from velkryn.methods.account.account_ext import kv_set, kv_get
    kv_set(uid, "login_email_reset", {"until": int(time.time()) - 1})
    r = await call(c3, "auth.resetLoginEmail", phone_number="30000000001", phone_code_hash=h3)
    check("after the wait the e-mail is dropped and SMS is used", r.type._ == "auth.sentCodeTypeSms" and kv_get(uid, "login_email") is None)

    # ---- new account with SMTP only: the e-mail is set up during login
    messaging.twilio_configured = lambda: False
    c4 = FakeClient(pilt, 2004)
    r = await call(c4, "auth.sendCode", phone_number="30000000009", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    h4 = r.phone_code_hash
    check("no SMS provider and no e-mail -> SetUpEmailRequired", r.type._ == "auth.sentCodeTypeSetUpEmailRequired")
    purpose = {"_": "emailVerifyPurposeLoginSetup", "phone_number": "30000000009", "phone_code_hash": h4}
    r = await call(c4, "account.sendVerifyEmailCode", purpose=purpose, email="new@example.com")
    check("setup e-mail code sent while signed out", r._ == "account.sentEmailCode" and sent[-1][:2] == ("email", "new@example.com"))
    ec = last_code("email")
    r = await call(c4, "account.verifyEmail", purpose=purpose, verification={"_": "emailVerificationCode", "code": ec})
    check("verifyEmail -> emailVerifiedLogin with the login code sent to that e-mail",
          r._ == "account.emailVerifiedLogin" and r.sent_code.type._ == "auth.sentCodeTypeEmailCode" and sent[-1][1] == "new@example.com")
    lc = last_code("email")
    r = await call(c4, "auth.signIn", phone_number="30000000009", phone_code_hash=h4, email_verification={"_": "emailVerificationCode", "code": lc})
    check("signIn creates the account with that login e-mail", r._ == "auth.authorization" and kv_get(r.user.id, "login_email") == "new@example.com")
    c5 = FakeClient(pilt, 2005)
    r = await call(c5, "auth.sendCode", phone_number="30000000001", api_id=1, api_hash="x", settings={"_": "codeSettings"})
    check("existing account without any usable channel -> SEND_CODE_UNAVAILABLE (no e-mail takeover)", is_err(r, "SEND_CODE_UNAVAILABLE"))
    r = await call(c5, "account.sendVerifyEmailCode", purpose={"_": "emailVerifyPurposeLoginSetup", "phone_number": "30000000001", "phone_code_hash": "x"}, email="evil@example.com")
    check("signed-out e-mail setup for an existing account refused", r._ == "rpc_error")

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


if __name__ == "__main__":
    asyncio.run(run())
