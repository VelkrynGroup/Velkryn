"""Authorization: RPC layer. Every `auth.*` method of the schema (26).

  phone login      sendCode resendCode cancelCode signIn signUp checkPassword
                   requestFirebaseSms reportMissingCode resetLoginEmail checkPaidAuth
  logout           logOut resetAuthorizations
  QR login         exportLoginToken importLoginToken acceptLoginToken
  2FA recovery     requestPasswordRecovery checkRecoveryPassword recoverPassword
  other DCs/bots   exportAuthorization importAuthorization importBotAuthorization
                   importWebTokenAuthorization
  temp auth keys   bindTempAuthKey dropTempAuthKeys
  passkeys         initPasskeyLogin finishPasskeyLogin
                   (+ the account.* side they need: initPasskeyRegistration,
                   registerPasskey, getPasskeys, deletePasskey)

signIn / signUp / checkPassword / cancelCode / logOut / resetAuthorizations
still live in __main__.py (they share its closure helpers); everything else is
here. Storage: velkryn/methods/db/auth_db.py. Helpers from __main__ are injected by
`register`.

Codes: by default the fixed debug code 11111 (VELKRYN_LOGIN_CODE overrides it), delivered as a chat message from the
"Telegram" service account.  With VELKRYN_STRICT_MESSAGING=1 the codes are random and go out through Twilio (SMS, voice)
and SMTP (login e-mail, 2FA recovery e-mail), see velkryn/utils/messaging.py; they are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import secrets
import struct
import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.api_apps_db as apps
import velkryn.methods.db.auth_db as adb
from velkryn.tl import TL
from velkryn.utils import kdf
from velkryn.utils import messaging

THIS_DC = 2
def _public_ip_is_loopback() -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(os.getenv("VELKRYN_PUBLIC_IP", "127.0.0.1")).is_loopback
    except ValueError:
        return False


# Default: the debug code 11111 (VELKRYN_LOGIN_CODE overrides it).  Strict messaging mode: random codes, no fixed one.
_FIXED_CODE = None if messaging.strict() else (os.getenv("VELKRYN_LOGIN_CODE") or "11111")
LOGIN_CODE = _FIXED_CODE or ""     # kept for backwards compatibility; use new_code() for real codes


def new_code() -> str:
    """A fresh login / verification code: the fixed debug code, or a random one in strict messaging mode."""
    return _FIXED_CODE or f"{secrets.randbelow(10 ** 5):05d}"


def _dev_log(msg: str, **kw) -> None:
    """Debug output of codes - only outside strict messaging mode (there a code must never reach the log)."""
    if not messaging.strict():
        logger.success(msg, **kw)


# --- tiny in-memory sliding-window rate limiter (per process) ---
_RATE: dict[str, list[float]] = {}


def rate_hit(key: str, limit: int, window: float) -> bool:
    """Count one hit; False when more than `limit` hits happened in the last `window` seconds."""
    now = time.time()
    lst = [t for t in _RATE.get(key, ()) if t > now - window]
    if len(lst) >= limit:
        _RATE[key] = lst
        return False
    lst.append(now)
    _RATE[key] = lst
    if len(_RATE) > 20000:                       # bound memory
        for k in [k for k, v in _RATE.items() if not v or v[-1] < now - 3600]:
            _RATE.pop(k, None)
    return True


def rate_blocked(key: str, limit: int, window: float) -> bool:
    now = time.time()
    return len([t for t in _RATE.get(key, ()) if t > now - window]) >= limit
CODE_TIMEOUT = 120
MAX_CODE_ATTEMPT = 2          # 0 = app, 1 = sms, 2 = call
ACCEPTED_TOKEN_GRACE = 120    # seconds an accepted QR token stays redeemable
RP_ID = os.getenv("VELKRYN_RP_ID", "localhost")
RP_NAME = os.getenv("VELKRYN_RP_NAME", "Velkryn")

_U64 = 0xFFFFFFFFFFFFFFFF
OK = {"_": "boolTrue"}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _digits(phone: str | None) -> str:
    return re.sub(r"[\s\-()+]", "", phone or "")


def valid_phone(phone: str | None) -> bool:
    d = _digits(phone)
    return d.isdigit() and 5 <= len(d) <= 15


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if len(local) > 2:
        local = local[0] + "***" + local[-1]
    else:
        local = local[:1] + "***"
    dom, _, tld = domain.rpartition(".")
    domain = (dom[:1] + "***." + tld) if dom else domain
    return f"{local}@{domain}"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(s: str) -> bytes:
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _fragment_url() -> str:
    return os.getenv("VELKRYN_FRAGMENT_URL", "http://127.0.0.1:" + os.getenv("VELKRYN_FRAGMENT_PORT", "8082")) + "/account"


def sent_code_dict(code_hash: str, attempt: int, length: int, anon: bool = False) -> dict:
    """auth.sentCode for the n-th delivery: app -> sms -> call (+888 anonymous numbers: the code is read on the site)."""
    if anon:
        return {
            "_": "auth.sentCode",
            "type": TL.from_dict({"_": "auth.sentCodeTypeFragmentSms", "url": _fragment_url(), "length": length}),
            "phone_code_hash": code_hash,
            "timeout": CODE_TIMEOUT,
        }
    if attempt <= 0:
        typ, nxt = {"_": "auth.sentCodeTypeApp", "length": length}, "auth.codeTypeSms"
    elif attempt == 1:
        typ, nxt = {"_": "auth.sentCodeTypeSms", "length": length}, "auth.codeTypeCall"
    else:
        typ, nxt = {"_": "auth.sentCodeTypeCall", "length": length}, None
    out = {
        "_": "auth.sentCode",
        "type": TL.from_dict(typ),
        "phone_code_hash": code_hash,
        "timeout": CODE_TIMEOUT,
    }
    if nxt:
        out["next_type"] = TL.from_dict({"_": nxt})
    return out


# ---- login e-mail + code dispatch -------------------------------------------------

LOGIN_EMAIL_RESET_DAYS = int(os.getenv("VELKRYN_LOGIN_EMAIL_RESET_DAYS", "7"))
# phone digits -> {"email", "code", "ts", "verified"}: an e-mail being set up while logging in (before the session is signed in)
PENDING_LOGIN_EMAIL: dict[str, dict] = {}
PENDING_EMAIL_TTL = 3600


def _kv_read(user_id: int, key: str):
    row = db.get_conn().execute("SELECT value FROM account_kv WHERE user_id = ? AND key = ?", (user_id, key)).fetchone()
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


def _kv_write(user_id: int, key: str, value) -> None:
    conn = db.get_conn()
    conn.execute("INSERT INTO account_kv (user_id, key, value) VALUES (?, ?, ?) "
                 "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value", (user_id, key, json.dumps(value)))
    conn.commit()


def _kv_drop(user_id: int, key: str) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM account_kv WHERE user_id = ? AND key = ?", (user_id, key))
    conn.commit()


def user_by_phone(phone: str) -> dict | None:
    return (db.get_user_by_phone(phone) or db.get_user_by_phone(phone.lstrip("+"))
            or db.get_user_by_phone("+" + phone.lstrip("+")))


def pending_email(phone: str) -> dict | None:
    rec = PENDING_LOGIN_EMAIL.get(_digits(phone))
    if rec and time.time() - rec["ts"] > PENDING_EMAIL_TTL:
        PENDING_LOGIN_EMAIL.pop(_digits(phone), None)
        return None
    return rec


def login_email_for(phone: str) -> str | None:
    """The verified login e-mail of the account behind `phone` (or one just set up in this login attempt)."""
    rec = pending_email(phone)
    if rec and rec.get("verified"):
        return rec["email"]
    u = user_by_phone(phone)
    return _kv_read(u["id"], "login_email") if u else None


def attach_pending_email(phone: str, user_id: int) -> None:
    """A login e-mail set up before the account existed is bound to it once the account is created."""
    rec = pending_email(phone)
    if rec and rec.get("verified"):
        _kv_write(user_id, "login_email", rec["email"])
    PENDING_LOGIN_EMAIL.pop(_digits(phone), None)


def strict_channels(phone: str) -> list[str]:
    ch = []
    if messaging.smtp_configured() and login_email_for(phone):
        ch.append("email")
    if messaging.twilio_configured():
        ch += ["sms", "call"]
    return ch


def max_attempt(phone: str) -> int:
    return max(0, len(strict_channels(phone)) - 1) if messaging.strict() else MAX_CODE_ATTEMPT


def _reset_period() -> int:
    return max(0, LOGIN_EMAIL_RESET_DAYS) * 86400


async def dispatch_login_code(phone: str, code_hash: str, code: str, attempt: int) -> dict:
    """Deliver the login code for the n-th time and describe it to the client (auth.sentCode, or an rpc_error)."""
    if not messaging.strict():
        if attempt == 0:                      # "in the app": a chat message from the service account (777000)
            import velkryn.methods.bots.system_accounts as sysacc
            await sysacc.deliver_login_code(phone, code, 0)
        _dev_log("Login code for {phone}: {code}", phone=phone, code=code)
        return sent_code_dict(code_hash, attempt, len(code))
    ch = strict_channels(phone)
    if not ch:
        if messaging.smtp_configured() and user_by_phone(phone) is None:   # new account: set up a login e-mail first
            # (an existing account without e-mail and without SMS cannot prove the phone number: no code, no takeover)
            return {"_": "auth.sentCode", "type": TL.from_dict({"_": "auth.sentCodeTypeSetUpEmailRequired"}),
                    "phone_code_hash": code_hash, "timeout": CODE_TIMEOUT}
        return err(400, "SEND_CODE_UNAVAILABLE")
    i = min(attempt, len(ch) - 1)
    kind = ch[i]
    nxt = ch[i + 1] if i + 1 < len(ch) else None
    sms_text, subject, body = messaging.code_texts(code)
    email = None
    try:
        if kind == "email":
            email = login_email_for(phone)
            await messaging.asend_email(email, subject, body)
        elif kind == "sms":
            await messaging.asend_sms(_digits(phone), sms_text)
        else:
            await messaging.asend_call(_digits(phone), code)
    except messaging.MessagingError as e:
        logger.error("login code delivery by {k} to {p} failed: {e}", k=kind, p=phone, e=e)
        return err(400, "SMS_CODE_CREATE_FAILED")
    if kind == "email":
        typ = {"_": "auth.sentCodeTypeEmailCode", "email_pattern": mask_email(email), "length": len(code)}
        if _reset_period():
            typ["reset_available_period"] = _reset_period()
            u = user_by_phone(phone)
            rst = _kv_read(u["id"], "login_email_reset") if u else None
            if rst:
                typ["reset_pending_date"] = int(rst["until"])
    else:
        typ = {"_": "auth.sentCodeTypeSms" if kind == "sms" else "auth.sentCodeTypeCall", "length": len(code)}
    out = {"_": "auth.sentCode", "type": TL.from_dict(typ), "phone_code_hash": code_hash, "timeout": CODE_TIMEOUT}
    if nxt in ("sms", "call"):
        out["next_type"] = TL.from_dict({"_": "auth.codeTypeSms" if nxt == "sms" else "auth.codeTypeCall"})
    return out


# ---- AES-IGE (tgcrypto when available, pure `cryptography` otherwise) -----------

def _ige_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    try:
        import tgcrypto

        return tgcrypto.ige256_decrypt(data, key, iv)
    except ImportError:
        pass
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    iv_c, iv_p = iv[:16], iv[16:]
    out = bytearray()
    for i in range(0, len(data), 16):
        block = data[i : i + 16]
        x = bytes(a ^ b for a, b in zip(block, iv_p))
        p = bytes(a ^ b for a, b in zip(dec.update(x), iv_c))
        out += p
        iv_c, iv_p = block, p
    return bytes(out)


def _kdf_v1(auth_key: bytes, msg_key: bytes, x: int = 0) -> tuple[bytes, bytes]:
    """MTProto 1.0 (SHA1) key derivation; x = 0 for client -> server."""
    sha1 = lambda b: hashlib.sha1(b).digest()
    a = sha1(msg_key + auth_key[x : x + 32])
    b = sha1(auth_key[32 + x : 48 + x] + msg_key + auth_key[48 + x : 64 + x])
    c = sha1(auth_key[64 + x : 96 + x] + msg_key)
    d = sha1(msg_key + auth_key[96 + x : 128 + x])
    return a[0:8] + b[8:20] + c[4:16], a[8:20] + b[0:8] + c[16:20] + d[0:8]


def decrypt_bind_message(perm_key: bytes, enc: bytes) -> bytes | None:
    """Decrypt the `encrypted_message` of auth.bindTempAuthKey: a client->server
    packet encrypted with the *permanent* key. Official Android/tdesktop use the
    old MTProto 1.0 scheme (SHA1, padding to 16) for it, other clients may use
    2.0 (SHA256) - both are accepted.
    Returns the plaintext (salt|session|msg_id|seq|len|data|padding) or None."""
    if len(enc) < 8 + 16 + 32 or (len(enc) - 24) % 16:
        return None
    perm_id = int.from_bytes(hashlib.sha1(perm_key).digest()[-8:], "little")
    if int.from_bytes(enc[:8], "little") != perm_id:
        return None
    msg_key, body = enc[8:24], enc[24:]

    # MTProto 2.0
    aes_key, aes_iv = kdf(perm_key, msg_key, True)
    plain = _ige_decrypt(body, aes_key, aes_iv)
    if hashlib.sha256(perm_key[88 : 88 + 32] + plain).digest()[8:24] == msg_key:
        return plain

    # MTProto 1.0: msg_key = SHA1(salt..data, without padding)[4:20]
    aes_key, aes_iv = _kdf_v1(perm_key, msg_key)
    plain = _ige_decrypt(body, aes_key, aes_iv)
    if len(plain) >= 32:
        length = int.from_bytes(plain[28:32], "little")
        if 32 + length <= len(plain) and hashlib.sha1(plain[: 32 + length]).digest()[4:20] == msg_key:
            return plain
    return None


# ---- minimal CBOR + COSE (passkeys) --------------------------------------------------

def cbor_decode(data: bytes, off: int = 0):
    """Tiny CBOR reader: ints, bytes, text, arrays, maps, bool/null. Returns
    (value, next_offset). Enough for WebAuthn attestation objects / COSE keys."""
    ib = data[off]
    major, info = ib >> 5, ib & 0x1F
    off += 1
    if info < 24:
        val = info
    elif info == 24:
        val, off = data[off], off + 1
    elif info == 25:
        val, off = int.from_bytes(data[off : off + 2], "big"), off + 2
    elif info == 26:
        val, off = int.from_bytes(data[off : off + 4], "big"), off + 4
    elif info == 27:
        val, off = int.from_bytes(data[off : off + 8], "big"), off + 8
    else:
        raise ValueError("unsupported CBOR additional info")
    if major == 0:
        return val, off
    if major == 1:
        return -1 - val, off
    if major == 2:
        return bytes(data[off : off + val]), off + val
    if major == 3:
        return data[off : off + val].decode(), off + val
    if major == 4:
        arr = []
        for _ in range(val):
            item, off = cbor_decode(data, off)
            arr.append(item)
        return arr, off
    if major == 5:
        mp = {}
        for _ in range(val):
            k, off = cbor_decode(data, off)
            v, off = cbor_decode(data, off)
            mp[k] = v
        return mp, off
    if major == 7:
        return {20: False, 21: True, 22: None}.get(info), off
    raise ValueError("unsupported CBOR major type")


def _public_key_from_cose(cose_bytes: bytes):
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

    cose, _ = cbor_decode(cose_bytes)
    kty = cose.get(1)
    if kty == 2 and cose.get(-1) == 1:  # EC2 / P-256 (ES256)
        nums = ec.EllipticCurvePublicNumbers(
            int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-3], "big"), ec.SECP256R1()
        )
        return "ec", nums.public_key()
    if kty == 1 and cose.get(-1) == 6:  # OKP / Ed25519 (EdDSA)
        return "ed", ed25519.Ed25519PublicKey.from_public_bytes(cose[-2])
    if kty == 3:  # RSA (RS256)
        nums = rsa.RSAPublicNumbers(int.from_bytes(cose[-2], "big"), int.from_bytes(cose[-1], "big"))
        return "rsa", nums.public_key()
    raise ValueError("unsupported COSE key")


def _verify_signature(cose_bytes: bytes, signature: bytes, signed: bytes) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding

    kind, key = _public_key_from_cose(cose_bytes)
    try:
        if kind == "ec":
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        elif kind == "ed":
            key.verify(signature, signed)
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
        return True
    except InvalidSignature:
        return False


def _client_data(resp_client_data, expected_type: str, challenge: bytes) -> bool:
    """clientDataJSON: right ceremony type and *our* challenge."""
    raw = g(resp_client_data, "data", "")
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode()
    try:
        cd = json.loads(raw)
        return cd.get("type") == expected_type and b64u_decode(cd.get("challenge", "")) == challenge
    except Exception:
        return False


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def key_of(client) -> str:
        return str(client.auth_data.auth_key_id)

    def authorization(acc: dict) -> dict:
        return {
            "_": "auth.authorization",
            "setup_password_required": False,
            "user": TL.from_dict(helpers.to_tl_user(acc, self_flag=True, viewer_id=acc["id"])),
        }

    def finish_login(auth_key_id: str, acc: dict) -> dict:
        """Bind this connection to `acc`, unless the account has a cloud
        password - then it must follow up with auth.checkPassword."""
        if not acc.get("bot") and db.get_password_row(acc["id"]) is not None:
            db.set_pending_password(auth_key_id, acc["id"])
            return err(401, "SESSION_PASSWORD_NEEDED")
        db.bind_session(auth_key_id, acc["id"])
        return authorization(acc)

    def login_target(client) -> int | None:
        """Whose cloud password a recovery request is about: the logged-in
        user, or the account waiting on auth.checkPassword."""
        me = current_user(client)
        if me is not None:
            return me["id"]
        session = db.get_session(key_of(client))
        if session is not None and session["pending_password_user_id"] is not None:
            return session["pending_password_user_id"]
        return None

    def pending_code_session(client, phone, code_hash):
        """-> (session row, None) or (None, rpc_error) for the code-flow methods."""
        if not valid_phone(phone):
            return None, err(400, "PHONE_NUMBER_INVALID")
        session = db.get_session(key_of(client))
        if session is None or not session["phone_code_hash"] or session["phone_code_hash"] != code_hash:
            return None, err(400, "PHONE_CODE_EXPIRED")
        if _digits(session["pending_phone"]) != _digits(phone):
            return None, err(400, "PHONE_NUMBER_INVALID")
        return session, None

    async def push_raw(auth_key_id: str, payload) -> None:
        for target in list(pilt.clients.get(auth_key_id) or ()):
            try:
                await asyncio.wait_for(
                    target.send(payload, getattr(target, "session_id", 0)), timeout=5
                )
            except Exception:
                logger.exception("push to auth_key_id={k} failed", k=auth_key_id)

    # ----------------------------------------------------------------- codes

    @on("auth.sendCode")
    async def send_code(client, request, session_id):
        from secrets import token_hex

        phone = request.obj.phone_number
        if not valid_phone(phone):
            return err(400, "PHONE_NUMBER_INVALID")
        bad = apps.check(g(request.obj, "api_id", 0), g(request.obj, "api_hash", ""))
        if bad:
            return err(400, bad)
        import velkryn.methods.bots.system_accounts as sysacc
        if sysacc.is_system_phone(phone):                     # +42777 is the "Telegram" service account
            return err(400, "PHONE_NUMBER_INVALID")
        digits = _digits(phone)
        key = key_of(client)
        if (not rate_hit(f"sc:ph:{digits}", int(os.getenv("VELKRYN_SENDCODE_PER_PHONE", "5")), 600)
                or not rate_hit(f"sc:key:{key}", int(os.getenv("VELKRYN_SENDCODE_PER_KEY", "10")), 600)):
            return err(420, "FLOOD_WAIT_60")          # stops code-spam into a victim's chat
        anon = None
        _fragment = None
        if digits.startswith("888"):                          # +888 anonymous numbers sold on the marketplace (web/fragment.py)
            try:
                from velkryn.web import fragment as _fragment
                anon = _fragment.anon_state(digits)
            except Exception:
                logger.exception("anon number state failed for {d}", d=digits)
                anon = None
        if anon is False:                                     # listed but nobody has bought it yet
            return err(400, "PHONE_NUMBER_INVALID")
        code = new_code()
        phone_code_hash = token_hex(8)
        db.set_pending_code(key, phone, phone_code_hash, code)
        adb.set_code_attempt(key, 0)
        return await dispatch_login_code(phone, phone_code_hash, code, 0)

    @on("auth.resendCode")
    async def resend_code(client, request, session_id):
        o = request.obj
        session, e = pending_code_session(client, o.phone_number, o.phone_code_hash)
        if e:
            return e
        key = key_of(client)
        if not rate_hit(f"rc:key:{key}", 6, 600):
            return err(420, "FLOOD_WAIT_60")
        attempt = adb.get_code_attempt(key) + 1
        if attempt > max_attempt(session["pending_phone"]):
            return err(400, "SEND_CODE_UNAVAILABLE")
        adb.set_code_attempt(key, attempt)
        return await dispatch_login_code(session["pending_phone"], session["phone_code_hash"], session["code"], attempt)

    @on("auth.resetLoginEmail")
    async def reset_login_email(client, request, session_id):
        """The user cannot reach the login e-mail: it is dropped and the code goes out by SMS/call instead.  In strict mode
        this has a waiting period (VELKRYN_LOGIN_EMAIL_RESET_DAYS) so that someone who only knows the phone number cannot
        strip the e-mail protection at once; the e-mail owner is told about it."""
        o = request.obj
        session, e = pending_code_session(client, o.phone_number, o.phone_code_hash)
        if e:
            return e
        phone = session["pending_phone"]
        u = user_by_phone(phone)
        email = login_email_for(phone)
        if messaging.strict() and email and u:
            now = int(time.time())
            rst = _kv_read(u["id"], "login_email_reset")
            if rst is None and _reset_period():
                rst = {"until": now + _reset_period()}
                _kv_write(u["id"], "login_email_reset", rst)
                if messaging.smtp_configured():
                    try:
                        await messaging.asend_email(
                            email, "Login e-mail reset requested",
                            "Someone asked to remove this e-mail from the login of an account. It will be removed at "
                            + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(rst["until"]))
                            + ". If this was not you, sign in and nothing will change after you cancel the request.\n")
                    except messaging.MessagingError as ex:
                        logger.error("reset notice to {e} failed: {x}", e=email, x=ex)
            if rst is not None and now < rst["until"]:
                return err(400, "RESET_PENDING_WAIT")
            _kv_drop(u["id"], "login_email_reset")
        if u:
            _kv_drop(u["id"], "login_email")
        PENDING_LOGIN_EMAIL.pop(_digits(phone), None)
        attempt = 0 if messaging.strict() else 1          # strict: the e-mail channel is gone, SMS is the first one now
        adb.set_code_attempt(key_of(client), attempt)
        return await dispatch_login_code(phone, session["phone_code_hash"], session["code"], attempt)

    @on("auth.checkPaidAuth")
    async def check_paid_auth(client, request, session_id):
        # auth.sentCodePaymentRequired is never issued by this server, so
        # there is nothing to pay: confirm and deliver the code by SMS.
        o = request.obj
        session, e = pending_code_session(client, o.phone_number, o.phone_code_hash)
        if e:
            return e
        adb.set_code_attempt(key_of(client), max(1, adb.get_code_attempt(key_of(client))))
        return await dispatch_login_code(session["pending_phone"], session["phone_code_hash"], session["code"],
                                         0 if messaging.strict() else 1)

    @on("auth.requestFirebaseSms")
    async def request_firebase_sms(client, request, session_id):
        o = request.obj
        session, e = pending_code_session(client, o.phone_number, o.phone_code_hash)
        if e:
            return e
        # No Firebase gateway: the code goes out by the usual channels (SMS through Twilio in strict mode).
        await dispatch_login_code(session["pending_phone"], session["phone_code_hash"], session["code"],
                                  max(1, adb.get_code_attempt(key_of(client))))
        return OK

    @on("auth.reportMissingCode")
    async def report_missing_code(client, request, session_id):
        o = request.obj
        session, e = pending_code_session(client, o.phone_number, o.phone_code_hash)
        if e:
            return e
        logger.warning(
            "Client reports the login code for {phone} never arrived (mnc={mnc!r})",
            phone=session["pending_phone"],
            mnc=g(o, "mnc", ""),
        )
        return OK

    # -------------------------------------------------------- authorization

    @on("auth.exportAuthorization")
    async def export_authorization(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        if request.obj.dc_id != THIS_DC:
            return err(400, "DC_ID_INVALID")
        return {
            "_": "auth.exportedAuthorization",
            "id": me["id"],
            "bytes": adb.new_export_token(me["id"]),
        }

    @on("auth.importAuthorization")
    async def import_authorization(client, request, session_id):
        o = request.obj
        acc = db.get_user(o.id)
        if acc is None:
            return err(400, "USER_ID_INVALID")
        if not adb.use_export_token(o.id, o.bytes):
            return err(400, "AUTH_BYTES_INVALID")
        db.bind_session(key_of(client), acc["id"])
        return authorization(acc)

    @on("auth.importBotAuthorization")
    async def import_bot_authorization(client, request, session_id):
        o = request.obj
        if not g(o, "api_id", 0):
            return err(400, "API_ID_INVALID")
        bad = apps.check(o.api_id, g(o, "api_hash", ""))
        if bad:
            return err(400, bad)
        token = g(o, "bot_auth_token", "")
        bot = adb.get_bot_by_token(token) if ":" in token else None
        if bot is None:
            return err(400, "ACCESS_TOKEN_INVALID")
        db.bind_session(key_of(client), bot["id"])
        return authorization(bot)

    @on("auth.importWebTokenAuthorization")
    async def import_web_token_authorization(client, request, session_id):
        o = request.obj
        if not g(o, "api_id", 0):
            return err(400, "API_ID_INVALID")
        bad = apps.check(o.api_id, g(o, "api_hash", ""))
        if bad:
            return err(400, bad)
        uid = adb.use_web_token(g(o, "web_auth_token", ""))
        acc = db.get_user(uid) if uid is not None else None
        if acc is None:
            return err(400, "AUTH_TOKEN_INVALID")
        return finish_login(key_of(client), acc)

    # ------------------------------------------------------------- QR login

    @on("auth.exportLoginToken")
    async def export_login_token(client, request, session_id):
        key = key_of(client)
        me = current_user(client)
        if me is not None:
            return {
                "_": "auth.loginTokenSuccess",
                "authorization": TL.from_dict(authorization(me)),
            }
        bad = apps.check(g(request.obj, "api_id", 0), g(request.obj, "api_hash", ""))
        if bad:
            return err(400, bad)
        accepted = adb.get_accepted_token_for_key(key)
        if accepted is not None and accepted["accepted_at"] + ACCEPTED_TOKEN_GRACE >= time.time():
            acc = db.get_user(accepted["accepted_user_id"])
            adb.consume_login_token(accepted["token"])
            if acc is not None:
                res = finish_login(key, acc)
                if res["_"] == "rpc_error":
                    return res  # SESSION_PASSWORD_NEEDED -> checkPassword -> call again
                return {"_": "auth.loginTokenSuccess", "authorization": TL.from_dict(res)}
        token, expires = adb.new_login_token(key)
        return {"_": "auth.loginToken", "expires": expires, "token": token}

    @on("auth.importLoginToken")
    async def import_login_token(client, request, session_id):
        row = adb.get_login_token(request.obj.token)
        if row is None:
            return err(400, "AUTH_TOKEN_INVALID")
        if row["consumed"]:
            return err(400, "AUTH_TOKEN_ALREADY_ACCEPTED")
        now = time.time()
        if row["accepted_user_id"] is None:
            if row["expires_at"] < now:
                return err(400, "AUTH_TOKEN_EXPIRED")
            return {"_": "auth.loginToken", "expires": row["expires_at"], "token": bytes(row["token"])}
        if row["accepted_at"] + ACCEPTED_TOKEN_GRACE < now:
            return err(400, "AUTH_TOKEN_EXPIRED")
        acc = db.get_user(row["accepted_user_id"])
        if acc is None:
            return err(400, "AUTH_TOKEN_INVALID")
        adb.consume_login_token(row["token"])
        res = finish_login(key_of(client), acc)
        if res["_"] == "rpc_error":
            return res
        return {"_": "auth.loginTokenSuccess", "authorization": TL.from_dict(res)}

    @on("auth.acceptLoginToken")
    async def accept_login_token(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        row = adb.get_login_token(request.obj.token)
        if row is None or row["auth_key_id"] == key_of(client):
            return err(400, "AUTH_TOKEN_INVALID")
        if row["accepted_user_id"] is not None or row["consumed"]:
            return err(400, "AUTH_TOKEN_ALREADY_ACCEPTED")
        if row["expires_at"] < time.time():
            return err(400, "AUTH_TOKEN_EXPIRED")
        adb.accept_login_token(row["token"], me["id"])
        # Wake the device showing the QR code: it re-calls exportLoginToken.
        await push_raw(
            row["auth_key_id"],
            TL.from_dict(
                {
                    "_": "updateShort",
                    "update": TL.from_dict({"_": "updateLoginToken"}),
                    "date": int(time.time()),
                }
            ),
        )
        sess = db.get_session(row["auth_key_id"])
        if sess is None:
            sess = {
                "auth_key_id": row["auth_key_id"], "official_app": 0,
                "encrypted_requests_disabled": 0, "call_requests_disabled": 0,
                "session_hash": 0, "device_model": "", "platform": "", "system_version": "",
                "api_id": 0, "app_version": "", "date_created": None, "date_active": None, "ip": "",
            }
        return helpers.authorization_tl(sess, key_of(client))

    # ------------------------------------------------------ 2FA recovery

    @on("auth.requestPasswordRecovery")
    async def request_password_recovery(client, request, session_id):
        uid = login_target(client)
        pw = db.get_password_row(uid)
        if pw is None or not pw["email"]:
            return err(400, "PASSWORD_RECOVERY_NA")
        if not rate_hit(f"recreq:{uid}", 5, 3600):
            return err(420, "FLOOD_WAIT_300")
        code = adb.new_recovery_code(uid)
        if messaging.strict():
            try:
                await messaging.asend_email(pw["email"], "Password recovery code",
                                            f"Your password recovery code: {code}\n\nIf you did not request it, ignore this message.\n")
            except messaging.MessagingError as ex:
                logger.error("recovery e-mail to {e} failed: {x}", e=pw["email"], x=ex)
                return err(400, "SEND_CODE_UNAVAILABLE")
        else:
            logger.success("Password recovery code for user {uid} -> {email}: {code}", uid=uid, email=pw["email"], code=code)
        return {"_": "auth.passwordRecovery", "email_pattern": mask_email(pw["email"])}

    def _recovery_check(client, code):
        uid = login_target(client)
        if uid is None or db.get_password_row(uid) is None:
            return None, err(400, "PASSWORD_RECOVERY_NA")
        if not code or not str(code).strip():
            return None, err(400, "CODE_EMPTY")
        status = adb.check_recovery_code(uid, code)
        if status == "none":
            return None, err(400, "PASSWORD_RECOVERY_NA")
        if status == "expired":
            return None, err(400, "PASSWORD_RECOVERY_EXPIRED")
        if status == "invalid":
            return None, err(400, "CODE_INVALID")
        return uid, None

    @on("auth.checkRecoveryPassword")
    async def check_recovery_password(client, request, session_id):
        uid, e = _recovery_check(client, request.obj.code)
        return e if e else OK

    @on("auth.recoverPassword")
    async def recover_password(client, request, session_id):
        uid, e = _recovery_check(client, request.obj.code)
        if e:
            return e
        ns = g(request.obj, "new_settings")
        new_algo = g(ns, "new_algo")
        new_hash = g(ns, "new_password_hash")
        if new_algo is not None and new_hash:
            db.set_password(
                uid,
                salt1=new_algo.salt1,
                salt2=new_algo.salt2,
                g=new_algo.g,
                p=new_algo.p,
                verifier=new_hash,
                hint=g(ns, "hint"),
                email=g(ns, "email"),
            )
        else:
            db.clear_password(uid)  # no new settings = "remove my password"
        adb.clear_recovery_code(uid)
        key = key_of(client)
        db.clear_pending_password(key)
        db.clear_srp_challenge(key)
        db.bind_session(key, uid)
        return authorization(db.get_user(uid))

    # --------------------------------------------------------- temp auth keys

    _MAX_TEMP_KEY_LIFETIME = int(os.getenv("VELKRYN_MAX_TEMP_KEY_LIFETIME", str(7 * 86400)))

    @on("auth.bindTempAuthKey")
    async def bind_temp_auth_key(client, request, session_id):
        o = request.obj
        temp_str = key_of(client)
        perm_str = adb.key_str(o.perm_auth_key_id)
        if perm_str == temp_str:
            return err(400, "TEMP_AUTH_KEY_EMPTY")
        perm_key = db.load_auth_key(perm_str)
        if perm_key is None:
            logger.warning("bindTempAuthKey: permanent key {p} is unknown to the server", p=perm_str)
            return err(400, "ENCRYPTED_MESSAGE_INVALID")
        plain = decrypt_bind_message(bytes(perm_key), bytes(o.encrypted_message))
        if plain is None or len(plain) < 32 + 40:
            logger.warning(
                "bindTempAuthKey: cannot decrypt encrypted_message with perm key {p} "
                "(enc len {n}, plain {pl})", p=perm_str, n=len(bytes(o.encrypted_message)),
                pl=None if plain is None else len(plain),
            )
            return err(400, "ENCRYPTED_MESSAGE_INVALID")
        _salt, _sess, msg_id, _seq, length = struct.unpack("<8s8sqiI", plain[:32])[0:5]
        data = plain[32 : 32 + length]
        if length < 40 or len(data) < 40:
            logger.warning("bindTempAuthKey: inner message too short ({l})", l=length)
            return err(400, "ENCRYPTED_MESSAGE_INVALID")
        ctor, nonce, temp_id, perm_id, temp_session, expires_inner = struct.unpack("<Iqqqqi", data[:40])
        # Hard checks: it really is bind_auth_key_inner for exactly these keys.
        hard = {
            "ctor": ctor == 0x75A3F765,
            "nonce": (nonce & _U64) == (o.nonce & _U64),
            "temp_auth_key_id": (temp_id & _U64) == int(temp_str),
            "perm_auth_key_id": (perm_id & _U64) == int(perm_str),
        }
        # Soft checks: clients differ in how they fill these in; they add
        # nothing on a private server, so only log a mismatch.
        soft = {
            "temp_session_id": (temp_session & _U64) == (session_id & _U64),
            "expires_at": expires_inner == o.expires_at,
            "msg_id": (msg_id & _U64) == (request.message_id & _U64),
        }
        bad = [k for k, ok in hard.items() if not ok]
        if bad:
            logger.warning("bindTempAuthKey: mismatching fields {b}", b=bad)
            return err(400, "ENCRYPTED_MESSAGE_INVALID")
        bad_soft = [k for k, ok in soft.items() if not ok]
        if bad_soft:
            logger.info("bindTempAuthKey: ignoring soft mismatch {b}", b=bad_soft)
        if o.expires_at <= time.time():
            logger.warning("bindTempAuthKey: already expired ({e})", e=o.expires_at)
            return err(400, "ENCRYPTED_MESSAGE_INVALID")
        expires = o.expires_at
        if expires_inner > time.time():
            expires = min(expires, expires_inner)
        expires = min(expires, int(time.time()) + _MAX_TEMP_KEY_LIFETIME)
        if adb.bind_temp_key(temp_str, perm_str, expires) == "already_bound":
            return err(400, "TEMP_AUTH_KEY_ALREADY_BOUND")
        logger.info("temp auth key {t} bound to {p} until {e}", t=temp_str, p=perm_str, e=expires)
        return OK

    @on("auth.dropTempAuthKeys")
    async def drop_temp_auth_keys(client, request, session_id):
        cur = key_of(client)
        perm = adb.get_perm_for_temp(cur) or cur
        keep = {adb.key_str(k) for k in (g(request.obj, "except_auth_keys", []) or [])}
        for temp in adb.temp_keys_for_perm(perm, include_expired=True):
            if temp in keep:
                continue
            adb.drop_temp_key(temp)
            db.delete_auth_key(temp)
            db.delete_session(temp)
            pilt.auth_keys.pop(int(temp), None)
        return OK

    # ---------------------------------------------------------------- passkeys

    def _login_options(challenge: bytes) -> dict:
        return {
            "challenge": b64u(challenge),
            "timeout": 60000,
            "rpId": RP_ID,
            "userVerification": "preferred",
            "allowCredentials": [],
        }

    @on("auth.initPasskeyLogin")
    async def init_passkey_login(client, request, session_id):
        if not g(request.obj, "api_id", 0):
            return err(400, "API_ID_INVALID")
        bad = apps.check(request.obj.api_id, g(request.obj, "api_hash", ""))
        if bad:
            return err(400, bad)
        challenge = secrets.token_bytes(32)
        adb.set_challenge(key_of(client), "login", challenge)
        return {
            "_": "auth.passkeyLoginOptions",
            "options": TL.from_dict(
                # the client expects the WebAuthn options under a single "publicKey" key (core.telegram.org/api/passkeys)
                {"_": "dataJSON", "data": json.dumps({"publicKey": _login_options(challenge)})}
            ),
        }

    @on("auth.finishPasskeyLogin")
    async def finish_passkey_login(client, request, session_id):
        o = request.obj
        bad = err(400, "PASSKEY_CREDENTIAL_INVALID")
        cred = o.credential
        if cred._ != "inputPasskeyCredentialPublicKey":
            return bad  # Firebase PNV tokens can't be verified without Google
        resp = cred.response
        if resp._ != "inputPasskeyResponseLogin":
            return bad
        challenge_key = adb.key_str(o.from_auth_key_id) if g(o, "from_auth_key_id") else key_of(client)
        ch = adb.pop_challenge(challenge_key, "login")
        if ch is None or not _client_data(resp.client_data, "webauthn.get", bytes(ch["challenge"])):
            return bad
        pk = adb.get_passkey(cred.id)
        if pk is None:
            return bad
        auth_data = bytes(resp.authenticator_data)
        if len(auth_data) < 37 or auth_data[:32] != hashlib.sha256(RP_ID.encode()).digest():
            return bad
        if not auth_data[32] & 0x01:  # user present
            return bad
        sign_count = int.from_bytes(auth_data[33:37], "big")
        if sign_count and pk["sign_count"] and sign_count <= pk["sign_count"]:
            return bad  # authenticator counter went backwards: cloned key
        handle = g(resp, "user_handle", "")
        if handle:
            try:
                if b64u_decode(handle).decode() != f"{THIS_DC}:{pk['user_id']}":
                    return bad
            except Exception:
                return bad
        raw_cd = g(resp.client_data, "data", "")
        raw_cd = raw_cd if isinstance(raw_cd, (bytes, bytearray)) else raw_cd.encode()
        signed = auth_data + hashlib.sha256(bytes(raw_cd)).digest()
        try:
            valid = _verify_signature(bytes(pk["public_key"]), bytes(resp.signature), signed)
        except Exception:
            valid = False
        if not valid:
            return bad
        acc = db.get_user(pk["user_id"])
        if acc is None:
            return bad
        adb.touch_passkey(pk["credential_id"], sign_count)
        # A passkey is a strong (user-verifying) factor: no cloud password on top.
        db.bind_session(key_of(client), acc["id"])
        return authorization(acc)

    # ---- account.* side of passkeys (needed to have any credential to log in with)

    @on("account.initPasskeyRegistration")
    async def init_passkey_registration(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        challenge = secrets.token_bytes(32)
        adb.set_challenge(key_of(client), "register", challenge, me["id"])
        options = {
            "rp": {"id": RP_ID, "name": RP_NAME},
            "user": {
                "id": b64u(f"{THIS_DC}:{me['id']}".encode()),
                "name": me.get("username") or me["phone"],
                "displayName": me["first_name"] or me["phone"],
            },
            "challenge": b64u(challenge),
            "pubKeyCredParams": [
                {"type": "public-key", "alg": -7},
                {"type": "public-key", "alg": -8},
                {"type": "public-key", "alg": -257},
            ],
            "timeout": 60000,
            "attestation": "none",
            "excludeCredentials": [
                {"type": "public-key", "id": p["credential_id"]} for p in adb.list_passkeys(me["id"])
            ],
            "authenticatorSelection": {
                "residentKey": "required",
                "requireResidentKey": True,
                "userVerification": "preferred",
            },
        }
        return {
            "_": "account.passkeyRegistrationOptions",
            "options": TL.from_dict({"_": "dataJSON", "data": json.dumps({"publicKey": options})}),
        }

    def passkey_tl(p: dict) -> TL:
        d = {"_": "passkey", "id": p["credential_id"], "name": p["name"] or "Passkey", "date": p["created_at"]}
        if p["last_used_at"]:
            d["last_usage_date"] = p["last_used_at"]
        return TL.from_dict(d)

    @on("account.registerPasskey")
    async def register_passkey(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        bad = err(400, "PASSKEY_REGISTRATION_INVALID")
        cred = request.obj.credential
        if cred._ != "inputPasskeyCredentialPublicKey" or cred.response._ != "inputPasskeyResponseRegister":
            return bad
        resp = cred.response
        ch = adb.pop_challenge(key_of(client), "register")
        if ch is None or ch["user_id"] != me["id"]:
            return bad
        if not _client_data(resp.client_data, "webauthn.create", bytes(ch["challenge"])):
            return bad
        try:
            att, _ = cbor_decode(bytes(resp.attestation_data))
            auth_data = att["authData"]
            if auth_data[:32] != hashlib.sha256(RP_ID.encode()).digest():
                return bad
            flags = auth_data[32]
            if not flags & 0x01 or not flags & 0x40:  # user present + attested credential data
                return bad
            cred_len = int.from_bytes(auth_data[53:55], "big")
            cred_id = auth_data[55 : 55 + cred_len]
            _, end = cbor_decode(auth_data, 55 + cred_len)
            cose = auth_data[55 + cred_len : end]
            _public_key_from_cose(cose)  # must be a key we can verify with
        except Exception:
            return bad
        if b64u(cred_id) != cred.id.rstrip("="):
            return bad
        if adb.get_passkey(cred.id) is not None or len(adb.list_passkeys(me["id"])) >= 5:   # passkeys_account_passkeys_max
            return bad
        return passkey_tl(adb.add_passkey(me["id"], cred.id, cose))

    @on("account.getPasskeys")
    async def get_passkeys(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return {
            "_": "account.passkeys",
            "passkeys": [passkey_tl(p) for p in adb.list_passkeys(me["id"])],
        }

    @on("account.deletePasskey")
    async def delete_passkey(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return OK if adb.delete_passkey(me["id"], request.obj.id) else err(400, "PASSKEY_ID_INVALID")
