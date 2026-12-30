"""Push notifications for offline users (the other half of account.registerDevice).

push_to_users() calls `schedule(user_id, payload)` for every recipient that has no live connection. We look at the
registered device_tokens of that user, build a notification from new-message updates and hand it to the provider that
matches the token type:

    token_type 1  APNs   HTTP/2 through `curl` (no h2 in the image). VELKRYN_APNS_KEY_FILE (.p8), VELKRYN_APNS_KEY_ID,
                         VELKRYN_APNS_TEAM_ID, VELKRYN_APNS_TOPIC (bundle id); VELKRYN_APNS_HOST overrides the host.
    token_type 2  FCM    HTTP v1. VELKRYN_FCM_SERVICE_ACCOUNT = path to the service-account json.
    anything else, or any type when VELKRYN_PUSH_WEBHOOK is set: the notification is POSTed there as json, so an
    external gateway (UnifiedPush, web push, ...) can deliver it.

A device that registered a `secret` gets the Telegram "encrypted push" payload (`p` = base64url of
auth_key_id(8) | msg_key(16) | AES-IGE(len(4) | json | padding), the secret acting as the auth key); the others get a
plain notification. Nothing is configured -> nothing is sent (logged at debug level). Tokens the providers report as
dead are deleted. Everything here is best effort and never raises into the caller.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import tempfile
import time

from loguru import logger

import velkryn.db as db

_tasks: set = set()
_fcm_token: dict = {"value": None, "exp": 0.0}
_apns_jwt: dict = {"value": None, "exp": 0.0}

APNS_TYPES = (1,)
FCM_TYPES = (2,)


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


def configured() -> bool:
    return bool(_env("VELKRYN_PUSH_WEBHOOK") or _env("VELKRYN_FCM_SERVICE_ACCOUNT")
                or (_env("VELKRYN_APNS_KEY_FILE") and _env("VELKRYN_APNS_KEY_ID")
                    and _env("VELKRYN_APNS_TEAM_ID") and _env("VELKRYN_APNS_TOPIC")))


# ----------------------------------------------------------------------------- building the notification

def _peer_id(peer) -> int:
    for f in ("user_id", "chat_id", "channel_id"):
        v = getattr(peer, f, None)
        if v:
            return int(v)
    return 0


def _messages_of(payload) -> list:
    """The new (non-service) messages carried by an Updates-like payload."""
    out = []
    items = list(getattr(payload, "updates", None) or [])
    single = getattr(payload, "update", None)
    if single is not None:
        items.append(single)
    for u in items:
        if getattr(u, "_", "") in ("updateNewMessage", "updateNewChannelMessage"):
            m = getattr(u, "message", None)
            if m is not None and getattr(m, "_", "") == "message":
                out.append(m)
    return out


def _is_muted(user_id: int, kind: str, chat_id: int, chat_kind: str) -> bool:
    try:
        from velkryn.methods.account.account_ext import get_notify
        now = time.time()
        own = get_notify(user_id, "peer", kind, chat_id, 0)
        scope = "users" if kind == "user" else ("broadcasts" if chat_kind == "broadcast" else "chats")
        for data in (own, get_notify(user_id, scope)):
            if data and data.get("mute_until") and data["mute_until"] > now:
                return True
            if own is data and data and data.get("silent"):
                return True
        return False
    except Exception:
        return False


def _device_locked(user_id: int) -> bool:
    """True once `period` seconds have passed since the client reported (account.updateDeviceLocked) that it was locked."""
    try:
        row = db.get_conn().execute("SELECT value FROM account_kv WHERE user_id = ? AND key = 'device_locked'",
                                    (user_id,)).fetchone()
        rec = json.loads(row["value"]) if row else None
        return bool(rec) and time.time() >= int(rec["at"]) + int(rec["period"])
    except Exception:
        return False


def build(user_id: int, payload) -> list[dict]:
    """One notification dict per new message the user should hear about."""
    notes = []
    for m in _messages_of(payload):
        sender = int(_peer_id(getattr(m, "from_id", None)) or 0)
        peer = getattr(m, "peer_id", None)
        pid = _peer_id(peer)
        if sender == user_id or not pid:
            continue
        ptype = getattr(peer, "_", "")
        text = (getattr(m, "message", "") or "").strip()
        if not text and getattr(m, "media", None) is not None:
            text = "\U0001f4ce"
        if getattr(m, "silent", False):
            continue
        if ptype == "peerUser":
            kind, chat_id, chat_kind = "user", sender or pid, ""
        else:
            kind, chat_id = "chat", pid
            chat = db.get_chat(pid) or {}
            chat_kind = chat.get("kind", "")
        if _is_muted(user_id, kind, chat_id, chat_kind):
            continue
        u = db.get_user(sender) if sender else None
        sname = " ".join(x for x in ((u or {}).get("first_name"), (u or {}).get("last_name")) if x) or "Telegram"
        title = sname
        if kind == "chat":
            title = (db.get_chat(pid) or {}).get("title") or sname
        body = text if kind == "user" or not text else f"{sname}: {text}"
        custom = {"msg_id": str(m.id)}
        custom["from_id" if kind == "user" else ("channel_id" if ptype == "peerChannel" else "chat_id")] = str(chat_id)
        loc_key = "MESSAGE_TEXT" if kind == "user" else ("CHANNEL_MESSAGE_TEXT" if chat_kind == "broadcast" else "CHAT_MESSAGE_TEXT")
        if _device_locked(user_id):      # account.updateDeviceLocked: the device has been locked long enough, hide the text
            body, text = "You have a new message", ""
            loc_key = loc_key.replace("_TEXT", "_NOTEXT")
        notes.append({"user_id": user_id, "title": title, "body": body[:512], "loc_key": loc_key,
                      "loc_args": [sname, text[:512]] if kind == "user" else [sname, title, text[:512]],
                      "custom": custom, "date": int(time.time())})
    return notes


def encrypt_payload(secret: bytes, note: dict) -> str:
    """Telegram encrypted push: the device secret is used as an MTProto 2.0 auth key."""
    import tgcrypto
    from velkryn.utils.utils import kdf
    if len(secret) < 128:
        raise ValueError("device secret too short")
    body = json.dumps({"loc_key": note["loc_key"], "loc_args": note["loc_args"], "custom": note["custom"],
                       "msg_id": note["custom"].get("msg_id"), "date": note["date"]},
                      ensure_ascii=False, separators=(",", ":")).encode()
    data = len(body).to_bytes(4, "little") + body
    data += os.urandom(-(len(data) + 12) % 16 + 12)
    msg_key = hashlib.sha256(secret[88 + 8:88 + 8 + 32] + data).digest()[8:24]
    aes_key, aes_iv = kdf(secret, msg_key, False)
    auth_key_id = hashlib.sha1(secret).digest()[-8:]
    blob = auth_key_id + msg_key + tgcrypto.ige256_encrypt(data, aes_key, aes_iv)
    return base64.urlsafe_b64encode(blob).decode().rstrip("=")


# ----------------------------------------------------------------------------- providers

def _apns_token() -> str | None:
    if _apns_jwt["value"] and _apns_jwt["exp"] > time.time():
        return _apns_jwt["value"]
    import jwt
    with open(_env("VELKRYN_APNS_KEY_FILE"), "rb") as f:
        key = f.read()
    now = int(time.time())
    tok = jwt.encode({"iss": _env("VELKRYN_APNS_TEAM_ID"), "iat": now}, key, algorithm="ES256",
                     headers={"kid": _env("VELKRYN_APNS_KEY_ID")})
    _apns_jwt.update(value=tok, exp=time.time() + 40 * 60)            # APNs wants a token refreshed within the hour
    return tok


def _send_apns(dev: dict, note: dict) -> str:
    """-> 'ok' | 'dead' | 'error'"""
    aps = {"alert": {"title": note["title"], "body": note["body"]}, "sound": "default", "mutable-content": 1}
    body = {"aps": aps, "custom": note["custom"]}
    if dev.get("secret") and len(dev["secret"]) >= 128:
        body["p"] = encrypt_payload(bytes(dev["secret"]), note)
    host = _env("VELKRYN_APNS_HOST", "api.sandbox.push.apple.com" if dev.get("sandbox") else "api.push.apple.com")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
        json.dump(body, tf, ensure_ascii=False)
        path = tf.name
    try:
        r = subprocess.run(
            ["curl", "-sS", "--http2", "-m", "10", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST",
             "-H", f"authorization: bearer {_apns_token()}", "-H", f"apns-topic: {_env('VELKRYN_APNS_TOPIC')}",
             "-H", "apns-push-type: alert", "-H", "apns-priority: 10", "--data-binary", f"@{path}",
             f"https://{host}/3/device/{dev['token']}"],
            capture_output=True, text=True, timeout=15)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    code = (r.stdout or "").strip()
    if code == "200":
        return "ok"
    if code in ("400", "410"):
        return "dead"
    logger.warning("APNs push failed: http {} {}", code, (r.stderr or "").strip()[:200])
    return "error"


def _fcm_access_token(sa: dict) -> str:
    if _fcm_token["value"] and _fcm_token["exp"] > time.time() + 60:
        return _fcm_token["value"]
    import jwt
    import requests
    now = int(time.time())
    assertion = jwt.encode({"iss": sa["client_email"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
                            "aud": sa.get("token_uri", "https://oauth2.googleapis.com/token"), "iat": now, "exp": now + 3600},
                           sa["private_key"], algorithm="RS256")
    r = requests.post(sa.get("token_uri", "https://oauth2.googleapis.com/token"),
                      data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}, timeout=10)
    r.raise_for_status()
    j = r.json()
    _fcm_token.update(value=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
    return j["access_token"]


def _send_fcm(dev: dict, note: dict) -> str:
    import requests
    with open(_env("VELKRYN_FCM_SERVICE_ACCOUNT")) as f:
        sa = json.load(f)
    if dev.get("secret") and len(dev["secret"]) >= 128:
        data = {"p": encrypt_payload(bytes(dev["secret"]), note)}
    else:
        data = {"title": note["title"], "body": note["body"], "loc_key": note["loc_key"],
                "custom": json.dumps(note["custom"])}
    r = requests.post(f"https://fcm.googleapis.com/v1/projects/{sa['project_id']}/messages:send",
                      headers={"Authorization": f"Bearer {_fcm_access_token(sa)}"}, timeout=10,
                      json={"message": {"token": dev["token"], "data": data, "android": {"priority": "HIGH"}}})
    if r.status_code == 200:
        return "ok"
    if r.status_code in (404,) or "UNREGISTERED" in r.text:
        return "dead"
    logger.warning("FCM push failed: http {} {}", r.status_code, r.text[:200])
    return "error"


def _send_webhook(dev: dict, note: dict) -> str:
    import requests
    r = requests.post(_env("VELKRYN_PUSH_WEBHOOK"), timeout=10, json={
        "token_type": dev["token_type"], "token": dev["token"], "sandbox": bool(dev.get("sandbox")),
        "notification": note, "encrypted": encrypt_payload(bytes(dev["secret"]), note) if dev.get("secret") else None})
    return "ok" if r.status_code < 300 else "error"


def _deliver_sync(devices: list[dict], notes: list[dict]) -> list[tuple]:
    """Runs in a worker thread (no sqlite here). -> the (token_type, token) pairs the providers reported dead."""
    dead = []
    for dev in devices:
        for note in notes:
            try:
                if _env("VELKRYN_PUSH_WEBHOOK") and dev["token_type"] not in APNS_TYPES + FCM_TYPES:
                    res = _send_webhook(dev, note)
                elif dev["token_type"] in APNS_TYPES and _env("VELKRYN_APNS_KEY_FILE"):
                    res = _send_apns(dev, note)
                elif dev["token_type"] in FCM_TYPES and _env("VELKRYN_FCM_SERVICE_ACCOUNT"):
                    res = _send_fcm(dev, note)
                elif _env("VELKRYN_PUSH_WEBHOOK"):
                    res = _send_webhook(dev, note)
                else:
                    continue
            except Exception as e:                       # never let a provider failure escape
                logger.warning("push to a device of user {} failed: {}", dev["user_id"], e)
                continue
            if res == "dead":
                dead.append((dev["token_type"], dev["token"]))
                break
    return dead


async def _run(user_id: int, payload) -> None:
    try:
        notes = build(user_id, payload)
        if not notes:
            return
        conn = db.get_conn()
        devices = [dict(r) for r in conn.execute("SELECT * FROM device_tokens WHERE user_id = ?", (user_id,)).fetchall()]
        dead = await asyncio.to_thread(_deliver_sync, devices, notes)
        for tt, tok in dead:
            conn.execute("DELETE FROM device_tokens WHERE user_id = ? AND token_type = ? AND token = ?", (user_id, tt, tok))
        if dead:
            conn.commit()
    except Exception:
        logger.exception("push notification failed")


def schedule(user_id: int, payload) -> None:
    """Fire and forget: called for a recipient that has no live connection."""
    if not configured():
        return
    try:
        row = db.get_conn().execute("SELECT 1 FROM device_tokens WHERE user_id = ? LIMIT 1", (user_id,)).fetchone()
        if row is None:
            return
        t = asyncio.get_running_loop().create_task(_run(user_id, payload))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
    except Exception:
        logger.exception("push schedule failed")
