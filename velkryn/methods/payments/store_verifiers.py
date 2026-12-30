"""Real receipt verifiers for ``VELKRYN_STORE_VERIFY=strict``: Google Play Developer API and App Store Server API.

Why this exists.  A Play purchase token or an App Store receipt is only a claim by the client.  The one party that can say
"this purchase really happened" is the store, so every server that sells through the stores (Telegram's included) asks the
store: Google's ``purchases.products.get`` / ``purchases.subscriptionsv2.get`` and Apple's ``/inApps/v1/transactions/{id}``.
This module does exactly that.  The only thing it cannot bring is YOUR credentials - they are tied to your Play Console /
App Store Connect account and are configured with the environment below.

Configuration (environment)
  Google Play   VELKRYN_GOOGLE_SA_FILE   path to the service-account JSON key        (or VELKRYN_GOOGLE_SA_JSON = the JSON)
                  The service account must be invited in Play Console (Users and permissions) with the permissions
                  "View financial data" and "Manage orders and subscriptions"; the Google Play Android Developer API has to
                  be enabled in the Google Cloud project of the key.
                VELKRYN_PLAY_PACKAGES    the applicationId(s) of YOUR build of the client (shared with store_receipts.py)
                VELKRYN_PLAY_CONSUME=1   consume (instead of acknowledge) a verified product on the server; the Telegram
                                          client consumes by itself, so the default is only to acknowledge (an unacknowledged
                                          purchase is refunded by Google after 3 days)
                VELKRYN_PLAY_VOIDED_INTERVAL=<seconds>   poll voided (refunded / charged-back) purchases and call
                                          store_receipts.refund_transaction for them (0 / unset = off; 600 is sensible)
  App Store     VELKRYN_APPLE_KEY_FILE   the In-App Purchase key ``SubscriptionKey_XXXX.p8``  (or VELKRYN_APPLE_KEY = PEM)
                VELKRYN_APPLE_KEY_ID     the key id            VELKRYN_APPLE_ISSUER_ID   the issuer id (App Store Connect
                                          -> Users and Access -> Integrations -> In-App Purchase)
                VELKRYN_APPSTORE_BUNDLES your bundle id(s) (shared with store_receipts.py)
                VELKRYN_APPLE_ENV        production | sandbox | auto (default: production, then sandbox on "not found")
  both          VELKRYN_STORE_ALLOW_TEST=1   accept test purchases (Play license testers, App Store sandbox / TestFlight)

When at least one of the two is configured and VELKRYN_STORE_VERIFY is not set, the mode becomes ``strict`` automatically.

What is checked
  Google product        HTTP 200 from Google, ``purchaseState`` == 0 (purchased: not pending / cancelled), the ``orderId``
                        matches the one the client sent, not a test purchase unless allowed.
  Google subscription   (when the product id is not a one-time product) ``subscriptionState`` ACTIVE / IN_GRACE_PERIOD /
                        a cancelled one that has not expired yet, the product is in ``lineItems``, ``latestOrderId`` matches.
  Apple                 Apple returns the transaction by id (so it exists); its ``productId`` and ``bundleId`` match what
                        the client sent and the allowed bundles, it is not revoked (refunded), a subscription has not
                        expired, a sandbox one only with VELKRYN_STORE_ALLOW_TEST.
  Authenticity comes from the TLS connection to Google / Apple, never from what the client sent.

Everything blocking runs in a thread (``asyncio.to_thread``); the module needs only ``cryptography`` and the stdlib.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from loguru import logger

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
PLAY_API = "https://androidpublisher.googleapis.com/androidpublisher/v3/applications"
APPLE_HOSTS = {"production": "https://api.storekit.itunes.apple.com",
               "sandbox": "https://api.storekit-sandbox.itunes.apple.com"}
HTTP_TIMEOUT = 15

_SUB_OK = {"SUBSCRIPTION_STATE_ACTIVE", "SUBSCRIPTION_STATE_IN_GRACE_PERIOD", "SUBSCRIPTION_STATE_CANCELED"}


class StoreUnavailable(Exception):
    """The store answered with something that is neither "valid" nor "invalid" (credentials, quota, 5xx, network)."""


# ------------------------------------------------------------------ http / jwt helpers
def _http(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
          timeout: int = HTTP_TIMEOUT) -> tuple[int, dict]:
    """-> (status, parsed JSON body or {}).  Replaced in the unit test."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise StoreUnavailable(f"network: {e}") from e
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    return status, data if isinstance(data, dict) else {}


HTTP = _http


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt(header: dict, claims: dict, sign) -> str:
    head = _b64u(json.dumps(header, separators=(",", ":")).encode())
    body = _b64u(json.dumps(claims, separators=(",", ":")).encode())
    sig = sign(f"{head}.{body}".encode())
    return f"{head}.{body}.{_b64u(sig)}"


def _load_key(pem: str | bytes):
    from cryptography.hazmat.primitives import serialization
    if isinstance(pem, str):
        pem = pem.encode()
    return serialization.load_pem_private_key(pem, password=None)


# ------------------------------------------------------------------ Google Play
class GooglePlay:
    def __init__(self, service_account: dict, consume: bool = False, allow_test: bool = False):
        for k in ("client_email", "private_key"):
            if not service_account.get(k):
                raise ValueError(f"service account JSON has no {k}")
        self.email = service_account["client_email"]
        self.token_uri = service_account.get("token_uri") or GOOGLE_TOKEN_URL
        self._key = _load_key(service_account["private_key"])
        self.consume = consume
        self.allow_test = allow_test
        self._tok = ("", 0.0)
        self._lock = threading.Lock()
        self._kind: dict[str, str] = {}       # purchase token -> "product" | "sub" (for finalize)

    # -- OAuth2 (service account -> access token)
    def access_token(self) -> str:
        with self._lock:
            tok, exp = self._tok
            if tok and exp - 60 > time.time():
                return tok
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding
            now = int(time.time())
            assertion = _jwt({"alg": "RS256", "typ": "JWT"},
                             {"iss": self.email, "scope": GOOGLE_SCOPE, "aud": self.token_uri, "iat": now, "exp": now + 3600},
                             lambda data: self._key.sign(data, padding.PKCS1v15(), hashes.SHA256()))
            form = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                           "assertion": assertion}).encode()
            status, data = HTTP("POST", self.token_uri, {"Content-Type": "application/x-www-form-urlencoded"}, form)
            if status != 200 or not data.get("access_token"):
                raise StoreUnavailable(f"google oauth: {status} {data.get('error')} {data.get('error_description')}")
            self._tok = (data["access_token"], time.time() + int(data.get("expires_in") or 3600))
            return self._tok[0]

    def _call(self, method: str, path: str, body: bytes | None = None) -> tuple[int, dict]:
        for attempt in (0, 1):
            h = {"Authorization": "Bearer " + self.access_token(), "Accept": "application/json"}
            if body is not None:
                h["Content-Type"] = "application/json"
            status, data = HTTP(method, f"{PLAY_API}/{path}", h, body)
            if status == 401 and attempt == 0:
                self._tok = ("", 0.0)         # the token was revoked / expired early: fetch a new one once
                continue
            return status, data
        raise StoreUnavailable("google: unauthorized")

    @staticmethod
    def _q(s: str) -> str:
        return urllib.parse.quote(str(s), safe="")

    # -- verification
    def verify(self, d: dict) -> bool:
        pkg, pid, token = d.get("package") or "", d.get("product_id") or "", d.get("token") or ""
        if not (pkg and pid and token):
            return False
        path = f"{self._q(pkg)}/purchases/products/{self._q(pid)}/tokens/{self._q(token)}"
        status, p = self._call("GET", path)
        if status == 200:
            return self._check_product(d, p, token)
        if status in (400, 404, 410):
            # not a one-time product (or an unknown token): a subscription purchase is looked up by token alone
            return self._verify_sub(d, pkg, pid, token)
        raise StoreUnavailable(f"google products.get: {status} {p.get('error', {}).get('message', '')}")

    def _check_product(self, d: dict, p: dict, token: str) -> bool:
        if int(p.get("purchaseState", 0)) != 0:
            logger.info("play verify: purchaseState={s}", s=p.get("purchaseState"))
            return False
        if p.get("purchaseType") == 0 and not self.allow_test:
            logger.info("play verify: test purchase refused (VELKRYN_STORE_ALLOW_TEST=1 allows it)")
            return False
        if d.get("order_id") and p.get("orderId") and d["order_id"] != p["orderId"]:
            logger.info("play verify: orderId mismatch")
            return False
        self._kind[token] = "product"
        return True

    def _verify_sub(self, d: dict, pkg: str, pid: str, token: str) -> bool:
        status, p = self._call("GET", f"{self._q(pkg)}/purchases/subscriptionsv2/tokens/{self._q(token)}")
        if status in (400, 404, 410):
            return False
        if status != 200:
            raise StoreUnavailable(f"google subscriptionsv2.get: {status} {p.get('error', {}).get('message', '')}")
        state = p.get("subscriptionState")
        items = p.get("lineItems") or []
        item = next((i for i in items if i.get("productId") == pid), None)
        if item is None:
            return False
        if state not in _SUB_OK:
            return False
        if state == "SUBSCRIPTION_STATE_CANCELED":
            exp = item.get("expiryTime")
            if not exp or _iso_s(exp) <= time.time():
                return False
        if "testPurchase" in p and not self.allow_test:
            return False
        order = d.get("order_id") or ""
        if order and p.get("latestOrderId") and not str(p["latestOrderId"]).startswith(order.split("..")[0]):
            return False
        self._kind[token] = "sub"
        return True

    # -- after the purchase was given to the user
    def finalize(self, d: dict) -> None:
        pkg, pid, token = d.get("package") or "", d.get("product_id") or "", d.get("token") or ""
        if not (pkg and pid and token):
            return
        kind = self._kind.pop(token, "product")
        if kind == "sub":
            path = f"{self._q(pkg)}/purchases/subscriptions/{self._q(pid)}/tokens/{self._q(token)}:acknowledge"
        else:
            verb = "consume" if self.consume else "acknowledge"
            path = f"{self._q(pkg)}/purchases/products/{self._q(pid)}/tokens/{self._q(token)}:{verb}"
        status, p = self._call("POST", path, b"{}")
        if status not in (200, 204):
            # 400 = already acknowledged / consumed (the client does it too): not an error
            logger.info("play finalize {s}: {m}", s=status, m=p.get("error", {}).get("message", ""))

    # -- refunds
    def voided(self, package: str, since_ms: int) -> list[dict]:
        out, page = [], ""
        while True:
            q = f"startTime={int(since_ms)}&type=1&maxResults=1000" + (f"&token={self._q(page)}" if page else "")
            status, p = self._call("GET", f"{self._q(package)}/purchases/voidedpurchases?{q}")
            if status != 200:
                raise StoreUnavailable(f"google voidedpurchases: {status}")
            out += p.get("voidedPurchases") or []
            page = (p.get("tokenPagination") or {}).get("nextPageToken") or ""
            if not page:
                return out


def _iso_s(s: str) -> float:
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


# ------------------------------------------------------------------ App Store
class AppStore:
    def __init__(self, key_pem: str | bytes, key_id: str, issuer_id: str, bundle_id: str = "",
                 env: str = "production", allow_test: bool = False):
        if not (key_id and issuer_id):
            raise ValueError("VELKRYN_APPLE_KEY_ID and VELKRYN_APPLE_ISSUER_ID are required")
        self._key = _load_key(key_pem)
        self.key_id, self.issuer_id, self.bundle_id = key_id, issuer_id, bundle_id
        self.env = env if env in ("production", "sandbox", "auto") else "production"
        self.allow_test = allow_test
        self._tok = ("", 0.0)
        self._lock = threading.Lock()

    def _bearer(self) -> str:
        with self._lock:
            tok, exp = self._tok
            if tok and exp - 60 > time.time():
                return tok
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec
            from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
            now = int(time.time())
            claims = {"iss": self.issuer_id, "iat": now, "exp": now + 1500, "aud": "appstoreconnect-v1"}
            if self.bundle_id:
                claims["bid"] = self.bundle_id

            def sign(data: bytes) -> bytes:
                r, s = decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
                return r.to_bytes(32, "big") + s.to_bytes(32, "big")     # JWS wants raw r||s, not DER

            self._tok = (_jwt({"alg": "ES256", "kid": self.key_id, "typ": "JWT"}, claims, sign), time.time() + 1500)
            return self._tok[0]

    def _fetch(self, host: str, txn: str) -> tuple[int, dict]:
        return HTTP("GET", f"{host}/inApps/v1/transactions/{urllib.parse.quote(txn, safe='')}",
                    {"Authorization": "Bearer " + self._bearer(), "Accept": "application/json"})

    def transaction(self, txn: str) -> dict | None:
        """Apple's signedTransactionInfo payload of the transaction, None if Apple does not know it."""
        order = {"production": ["production"], "sandbox": ["sandbox"], "auto": ["production", "sandbox"]}[self.env]
        if self.env == "production" and self.allow_test:
            order = ["production", "sandbox"]       # a sandbox / TestFlight purchase is "not found" in production
        for env in order:
            status, data = self._fetch(APPLE_HOSTS[env], txn)
            if status == 200 and data.get("signedTransactionInfo"):
                return _jws_payload(data["signedTransactionInfo"])
            if status in (400, 404):
                continue
            raise StoreUnavailable(f"app store transactions: {status} {data.get('errorMessage', '')}")
        return None

    def verify(self, d: dict) -> bool:
        txn, pid = d.get("txn_id") or "", d.get("product_id") or ""
        if not (txn and pid):
            return False
        t = self.transaction(txn)
        if t is None:
            logger.info("app store verify: unknown transaction")
            return False
        if str(t.get("transactionId")) != txn or t.get("productId") != pid:
            return False
        if d.get("package") and t.get("bundleId") and t["bundleId"] != d["package"]:
            return False
        if t.get("revocationDate"):
            return False
        if t.get("environment") == "Sandbox" and not self.allow_test:
            logger.info("app store verify: sandbox purchase refused (VELKRYN_STORE_ALLOW_TEST=1 allows it)")
            return False
        exp = t.get("expiresDate")
        if exp and int(exp) / 1000 < time.time():
            return False
        return True


def _jws_payload(jws: str) -> dict | None:
    parts = jws.split(".")
    if len(parts) != 3:
        return None
    try:
        raw = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


# ------------------------------------------------------------------ glue to store_receipts.py
class Verifier:
    """``set_verifier(Verifier(...))`` / ``set_finalizer(v.finalize)``: both take (store, dict), sync or async."""

    def __init__(self, play: GooglePlay | None = None, app: AppStore | None = None):
        self.play, self.app = play, app
        self._poller = None

    async def __call__(self, store: str, d: dict) -> bool:
        backend = self.play if store == "play" else self.app
        if backend is None:
            logger.warning("no {s} credentials configured: the receipt is refused", s=store)
            return False
        ok = await asyncio.to_thread(backend.verify, d)
        if store == "play" and self.play is not None:
            self._start_poller()
        return ok

    async def finalize(self, store: str, d: dict) -> None:
        if store == "play" and self.play is not None:
            await asyncio.to_thread(self.play.finalize, d)

    # -- refunds of Play purchases
    def sync_voided(self, sr, since_ms: int | None = None) -> list[dict]:
        """Refund (store_receipts.refund_transaction) everything Google voided since ``since_ms`` (default: 30 days)."""
        if self.play is None:
            return []
        since = since_ms if since_ms is not None else int((time.time() - 30 * 86400) * 1000)
        done = []
        for pkg in [p for p in sr.PLAY_PACKAGES if p != "*"]:
            try:
                rows = self.play.voided(pkg, since)
            except StoreUnavailable as e:
                logger.warning("voided purchases of {p}: {e}", p=pkg, e=e)
                continue
            for v in rows:
                for key in (v.get("orderId"), "t-" + _sha40(v.get("purchaseToken") or "")):
                    if not key or key == "t-" + _sha40(""):
                        continue
                    try:
                        res = sr.refund_transaction("play", key)
                    except KeyError:
                        continue
                    if not res.get("already"):
                        logger.info("play purchase {k} voided: {r}", k=key, r=res)
                        done.append({"txn": key, **res})
        return done

    def _start_poller(self) -> None:
        iv = int(os.environ.get("VELKRYN_PLAY_VOIDED_INTERVAL", "0") or 0)
        if iv <= 0 or self._poller is not None:
            return
        import velkryn.methods.payments.store_receipts as sr

        async def loop():
            while True:
                await asyncio.sleep(iv)
                try:
                    await asyncio.to_thread(self.sync_voided, sr, int((time.time() - 3 * 86400) * 1000))
                except Exception:
                    logger.exception("voided purchases poll")

        self._poller = asyncio.get_running_loop().create_task(loop())


def _sha40(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:40]


def from_env(env=None) -> Verifier | None:
    """Build the verifier from the environment, None when neither store is configured."""
    e = env if env is not None else os.environ
    allow_test = e.get("VELKRYN_STORE_ALLOW_TEST", "0") == "1"
    play = app = None
    sa = e.get("VELKRYN_GOOGLE_SA_JSON", "")
    if not sa and e.get("VELKRYN_GOOGLE_SA_FILE"):
        with open(e["VELKRYN_GOOGLE_SA_FILE"], encoding="utf-8") as f:
            sa = f.read()
    if sa:
        play = GooglePlay(json.loads(sa), consume=e.get("VELKRYN_PLAY_CONSUME", "0") == "1", allow_test=allow_test)
    key = e.get("VELKRYN_APPLE_KEY", "")
    if not key and e.get("VELKRYN_APPLE_KEY_FILE"):
        with open(e["VELKRYN_APPLE_KEY_FILE"], encoding="utf-8") as f:
            key = f.read()
    if key:
        bundles = [x.strip() for x in e.get("VELKRYN_APPSTORE_BUNDLES", "").split(",") if x.strip() and x.strip() != "*"]
        app = AppStore(key, e.get("VELKRYN_APPLE_KEY_ID", ""), e.get("VELKRYN_APPLE_ISSUER_ID", ""),
                       bundles[0] if bundles else "", e.get("VELKRYN_APPLE_ENV", "production"), allow_test)
    return Verifier(play, app) if (play or app) else None


def autoconfigure(sr) -> None:
    """Called from store_receipts.register(): install the verifier + finalizer when credentials are configured."""
    try:
        v = from_env()
    except Exception as ex:
        logger.error("store verifier configuration is invalid: {e}", e=ex)
        return
    if v is None:
        if sr.MODE == "strict":
            logger.warning("VELKRYN_STORE_VERIFY=strict but no store credentials are configured (VELKRYN_GOOGLE_SA_FILE / "
                           "VELKRYN_APPLE_KEY_FILE): every purchase will be refused with RECEIPT_UNVERIFIED")
        return
    sr.set_verifier(v)
    sr.set_finalizer(v.finalize)
    if "VELKRYN_STORE_VERIFY" not in os.environ:
        sr.MODE = "strict"
    logger.info("store receipts: {m} mode, Google Play {p}, App Store {a}", m=sr.MODE,
                p="on" if v.play else "off", a="on" if v.app else "off")
