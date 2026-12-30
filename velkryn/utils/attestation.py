"""Device / captcha attestation for invokeWithGooglePlayIntegrity, invokeWithApnsSecret, invokeWithReCaptcha.

Each check is enforced as soon as its configuration is present and passes the query through untouched otherwise
(so a deployment without Google credentials behaves as before):

  Play Integrity  VELKRYN_PLAY_PACKAGES (comma separated package names) + VELKRYN_PLAY_SERVICE_ACCOUNT (json path of a
                  service account allowed to call playintegrity.decodeIntegrityToken). The token is decoded by Google; the
                  nonce, package, age (10 min), PLAY_RECOGNIZED app and MEETS_DEVICE_INTEGRITY device verdicts are checked.
  APNs secret     VELKRYN_APNS_SECRET_KEY. The secret pushed to the device for a nonce is hex(HMAC-SHA256(key, nonce))
                  (`apns_secret_for(nonce)`); the client sends it back and it has to match.
  reCAPTCHA       VELKRYN_RECAPTCHA_SECRET (+ optional VELKRYN_RECAPTCHA_MIN_SCORE, default 0.5 when a score is returned).

verify_* return None when the call may go on, or an error string for rpc_error 400.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time

from loguru import logger

_gtok: dict = {}


def _env(n: str) -> str:
    return os.environ.get(n, "") or ""


def apns_secret_for(nonce: str) -> str:
    return hmac.new(_env("VELKRYN_APNS_SECRET_KEY").encode(), nonce.encode(), hashlib.sha256).hexdigest()


def verify_apns(nonce: str, secret: str) -> str | None:
    if not _env("VELKRYN_APNS_SECRET_KEY"):
        return None
    if not nonce or not secret or not hmac.compare_digest(apns_secret_for(nonce), secret.strip().lower()):
        return "APNS_SECRET_INVALID"
    return None


def _google_token(sa_path: str, scope: str) -> str:
    import jwt
    import requests
    c = _gtok.get(scope)
    if c and c[1] > time.time() + 60:
        return c[0]
    with open(sa_path) as f:
        sa = json.load(f)
    uri = sa.get("token_uri", "https://oauth2.googleapis.com/token")
    now = int(time.time())
    assertion = jwt.encode({"iss": sa["client_email"], "scope": scope, "aud": uri, "iat": now, "exp": now + 3600},
                           sa["private_key"], algorithm="RS256")
    r = requests.post(uri, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                      timeout=10)
    r.raise_for_status()
    j = r.json()
    _gtok[scope] = (j["access_token"], time.time() + int(j.get("expires_in", 3600)))
    return j["access_token"]


def _nonce_forms(nonce: str) -> set[str]:
    out = {nonce}
    try:
        out.add(base64.urlsafe_b64encode(nonce.encode()).decode().rstrip("="))
        out.add(base64.b64encode(nonce.encode()).decode().rstrip("="))
    except Exception:
        pass
    return out


def verify_play_integrity_sync(nonce: str, token: str) -> str | None:
    packages = [p.strip() for p in _env("VELKRYN_PLAY_PACKAGES").split(",") if p.strip()]
    sa = _env("VELKRYN_PLAY_SERVICE_ACCOUNT")
    if not packages or not sa:
        return None
    if not token:
        return "INTEGRITY_TOKEN_INVALID"
    import requests
    try:
        at = _google_token(sa, "https://www.googleapis.com/auth/playintegrity")
        r = requests.post(f"https://playintegrity.googleapis.com/v1/{packages[0]}:decodeIntegrityToken",
                          headers={"Authorization": f"Bearer {at}"}, json={"integrity_token": token}, timeout=10)
        if r.status_code != 200:
            logger.warning("Play Integrity decode failed: {} {}", r.status_code, r.text[:200])
            return "INTEGRITY_TOKEN_INVALID"
        p = r.json().get("tokenPayloadExternal", {})
    except Exception as e:
        logger.warning("Play Integrity check failed: {}", e)
        return "INTEGRITY_CHECK_UNAVAILABLE"
    req = p.get("requestDetails", {})
    if req.get("requestPackageName") not in packages:
        return "INTEGRITY_PACKAGE_INVALID"
    if req.get("nonce") not in _nonce_forms(nonce):
        return "INTEGRITY_NONCE_INVALID"
    ts = int(req.get("timestampMillis", 0) or 0) / 1000
    if abs(time.time() - ts) > 600:
        return "INTEGRITY_TOKEN_EXPIRED"
    if p.get("appIntegrity", {}).get("appRecognitionVerdict") != "PLAY_RECOGNIZED":
        return "INTEGRITY_APP_UNRECOGNIZED"
    if "MEETS_DEVICE_INTEGRITY" not in p.get("deviceIntegrity", {}).get("deviceRecognitionVerdict", []):
        return "INTEGRITY_DEVICE_INVALID"
    return None


def verify_recaptcha_sync(token: str) -> str | None:
    secret = _env("VELKRYN_RECAPTCHA_SECRET")
    if not secret:
        return None
    if not token:
        return "RECAPTCHA_INVALID"
    import requests
    try:
        j = requests.post("https://www.google.com/recaptcha/api/siteverify",
                          data={"secret": secret, "response": token}, timeout=10).json()
    except Exception as e:
        logger.warning("reCAPTCHA check failed: {}", e)
        return "RECAPTCHA_CHECK_UNAVAILABLE"
    if not j.get("success"):
        return "RECAPTCHA_INVALID"
    if "score" in j and float(j["score"]) < float(_env("VELKRYN_RECAPTCHA_MIN_SCORE") or 0.5):
        return "RECAPTCHA_INVALID"
    return None
