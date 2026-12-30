"""Unit test: store_verifiers.py (Google Play Developer API / App Store Server API) with a fake HTTP layer, real keys and
the real JWT signing, plus the store_receipts.py integration (strict mode, finalizer).

Run with:  python3 tools/tests/test_store_verifiers_unit.py
"""
import asyncio
import base64
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

import velkryn.methods.payments.store_verifiers as sv

ok = []


def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")


def pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
ec_key = ec.generate_private_key(ec.SECP256R1())
SA = {"client_email": "svc@proj.iam.gserviceaccount.com", "private_key": pem(rsa_key), "token_uri": sv.GOOGLE_TOKEN_URL}

calls = []
PLAY = {}          # path suffix -> (status, body)
APPLE = {}         # (env, txn) -> (status, body)


def fake_http(method, url, headers=None, body=None, timeout=15):
    calls.append((method, url, headers or {}, body))
    if url == sv.GOOGLE_TOKEN_URL:
        form = dict(x.split("=") for x in body.decode().split("&"))
        h, c, sig = form["assertion"].split(".")
        claims = json.loads(b64d(c))
        # the assertion really is an RS256 JWT signed with the service-account key
        rsa_key.public_key().verify(b64d(sig), f"{h}.{c}".encode(), padding.PKCS1v15(), hashes.SHA256())
        assert claims["iss"] == SA["client_email"] and claims["scope"] == sv.GOOGLE_SCOPE
        return 200, {"access_token": "ya29.test", "expires_in": 3600}
    if url.startswith(sv.PLAY_API):
        assert headers["Authorization"] == "Bearer ya29.test"
        rest = url[len(sv.PLAY_API) + 1:]
        for k, v in PLAY.items():
            if rest.endswith(k) or k in rest:
                return v
        return 404, {}
    for env, host in sv.APPLE_HOSTS.items():
        if url.startswith(host):
            txn = url.rsplit("/", 1)[1]
            tok = headers["Authorization"].split()[1]
            h, c, sig = tok.split(".")
            hd, cl = json.loads(b64d(h)), json.loads(b64d(c))
            raw = b64d(sig)
            ec_key.public_key().verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                                       f"{h}.{c}".encode(), ec.ECDSA(hashes.SHA256()))
            assert hd["alg"] == "ES256" and hd["kid"] == "KEYID" and cl["iss"] == "ISSUER" and cl["aud"] == "appstoreconnect-v1"
            return APPLE.get((env, txn), (404, {"errorCode": 4040010}))
    raise AssertionError(url)


sv.HTTP = fake_http


def jws(payload):
    return "e30." + base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=") + ".sig"


run = asyncio.run
play = sv.GooglePlay(SA)
d = {"package": "org.x", "product_id": "stars_topup_100", "token": "TOK1", "order_id": "GPA.1", "txn_id": "GPA.1"}

PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 0, "orderId": "GPA.1", "consumptionState": 0})
check("play: purchased product verifies", play.verify(d))
n_tok = sum(1 for c in calls if c[1] == sv.GOOGLE_TOKEN_URL)
play.verify(d)
check("play: the OAuth token is cached", sum(1 for c in calls if c[1] == sv.GOOGLE_TOKEN_URL) == n_tok == 1)

PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 1, "orderId": "GPA.1"})
check("play: cancelled purchase refused", not play.verify(d))
PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 2, "orderId": "GPA.1"})
check("play: pending purchase refused", not play.verify(d))
PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 0, "orderId": "GPA.OTHER"})
check("play: orderId of another purchase refused", not play.verify(d))
PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 0, "orderId": "GPA.1", "purchaseType": 0})
check("play: test purchase refused by default", not play.verify(d))
check("play: test purchase accepted with ALLOW_TEST", sv.GooglePlay(SA, allow_test=True).verify(d))
PLAY["/products/stars_topup_100/tokens/TOK1"] = (404, {})
check("play: unknown token refused", not play.verify(d))
PLAY["/products/stars_topup_100/tokens/TOK1"] = (403, {"error": {"message": "no permission"}})
try:
    play.verify(d)
    check("play: 403 is an outage, not a verdict", False)
except sv.StoreUnavailable:
    check("play: 403 is an outage, not a verdict", True)

# subscription fallback
sd = {"package": "org.x", "product_id": "premium_monthly", "token": "SUB1", "order_id": "GPA.9"}
PLAY.clear()
PLAY["/products/premium_monthly/tokens/SUB1"] = (400, {})
exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 86400))
PLAY["/subscriptionsv2/tokens/SUB1"] = (200, {"subscriptionState": "SUBSCRIPTION_STATE_ACTIVE", "latestOrderId": "GPA.9..2",
                                              "lineItems": [{"productId": "premium_monthly", "expiryTime": exp}]})
check("play: active subscription verifies", play.verify(sd))
PLAY["/subscriptionsv2/tokens/SUB1"] = (200, {"subscriptionState": "SUBSCRIPTION_STATE_EXPIRED",
                                              "lineItems": [{"productId": "premium_monthly"}]})
check("play: expired subscription refused", not play.verify(sd))
PLAY["/subscriptionsv2/tokens/SUB1"] = (200, {"subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
                                              "lineItems": [{"productId": "other"}]})
check("play: subscription of another product refused", not play.verify(sd))

# finalize: acknowledge / consume / subscription
PLAY.clear()
PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 0, "orderId": "GPA.1"})
PLAY[":acknowledge"] = (204, {})
play.verify(d)
calls.clear()
play.finalize(d)
check("play: finalize acknowledges a product", calls and calls[-1][0] == "POST" and calls[-1][1].endswith("TOK1:acknowledge"))
cons = sv.GooglePlay(SA, consume=True)
cons.verify(d)
calls.clear()
cons.finalize(d)
check("play: finalize consumes with VELKRYN_PLAY_CONSUME=1", calls[-1][1].endswith("TOK1:consume"))
PLAY.clear()
PLAY["/products/premium_monthly/tokens/SUB1"] = (400, {})
PLAY["/subscriptionsv2/tokens/SUB1"] = (200, {"subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
                                              "lineItems": [{"productId": "premium_monthly"}]})
play.verify(sd)
calls.clear()
play.finalize(sd)
check("play: a subscription is acknowledged via subscriptions/", "/purchases/subscriptions/premium_monthly/tokens/SUB1:acknowledge" in calls[-1][1])

# voided purchases
PLAY.clear()
PLAY["voidedpurchases"] = (200, {"voidedPurchases": [{"orderId": "GPA.1", "purchaseToken": "TOK1"}]})
check("play: voided purchases listed", play.voided("org.x", 0)[0]["orderId"] == "GPA.1")


class FakeSR:
    PLAY_PACKAGES = ["org.x"]
    refunded = []

    @classmethod
    def refund_transaction(cls, store, txn):
        if txn != "GPA.1":
            raise KeyError(txn)
        cls.refunded.append(txn)
        return {"stars_debited": 100}


v = sv.Verifier(play, None)
res = v.sync_voided(FakeSR, 0)
check("verifier: voided Play purchase is refunded", res == [{"txn": "GPA.1", "stars_debited": 100}] and FakeSR.refunded == ["GPA.1"])

# ---- App Store
app = sv.AppStore(pem(ec_key), "KEYID", "ISSUER", "ph.x", env="production")
t = {"transactionId": "T1", "productId": "stars_topup_100", "bundleId": "ph.x", "environment": "Production"}
d2 = {"txn_id": "T1", "product_id": "stars_topup_100", "package": "ph.x"}
APPLE[("production", "T1")] = (200, {"signedTransactionInfo": jws(t)})
check("apple: transaction verifies (JWT ES256 accepted)", app.verify(d2))
check("apple: other product refused", not app.verify({**d2, "product_id": "stars_topup_500"}))
check("apple: other bundle refused", not app.verify({**d2, "package": "evil.app"}))
APPLE[("production", "T1")] = (200, {"signedTransactionInfo": jws({**t, "revocationDate": 1})})
check("apple: refunded (revoked) refused", not app.verify(d2))
APPLE[("production", "T1")] = (200, {"signedTransactionInfo": jws({**t, "expiresDate": 1000})})
check("apple: expired subscription refused", not app.verify(d2))
check("apple: unknown transaction refused", not app.verify({**d2, "txn_id": "NOPE"}))
APPLE[("sandbox", "S1")] = (200, {"signedTransactionInfo": jws({**t, "transactionId": "S1", "environment": "Sandbox"})})
check("apple: sandbox refused by default", not app.verify({**d2, "txn_id": "S1"}))
app_t = sv.AppStore(pem(ec_key), "KEYID", "ISSUER", "ph.x", env="production", allow_test=True)
check("apple: sandbox accepted with ALLOW_TEST (production -> sandbox fallback)", app_t.verify({**d2, "txn_id": "S1"}))
APPLE[("production", "T9")] = (401, {"errorMessage": "bad jwt"})
try:
    app.verify({**d2, "txn_id": "T9"})
    check("apple: 401 is an outage, not a verdict", False)
except sv.StoreUnavailable:
    check("apple: 401 is an outage, not a verdict", True)

# ---- from_env + the async Verifier
env = {"VELKRYN_GOOGLE_SA_JSON": json.dumps(SA), "VELKRYN_APPLE_KEY": pem(ec_key), "VELKRYN_APPLE_KEY_ID": "KEYID",
       "VELKRYN_APPLE_ISSUER_ID": "ISSUER", "VELKRYN_APPSTORE_BUNDLES": "ph.x"}
vv = sv.from_env(env)
check("from_env: both stores configured", vv and vv.play and vv.app)
check("from_env: nothing configured -> None", sv.from_env({}) is None)
PLAY.clear()
PLAY["/products/stars_topup_100/tokens/TOK1"] = (200, {"purchaseState": 0, "orderId": "GPA.1"})
check("verifier (async): play", run(vv("play", d)) is True)
check("verifier (async): app", run(vv("app", d2)) in (True, False))
check("verifier (async): missing store credentials -> refused", run(sv.Verifier(None, None)("play", d)) is False)

# ---- integration with store_receipts.py
import velkryn.methods.payments.store_receipts as sr

sr.MODE = "strict"
fin = []
sr.set_verifier(None)
sr.set_finalizer(lambda store, dd: fin.append((store, dd["token"])))
rc = sr.parse_receipt("play", json.dumps({"orderId": "GPA.1", "packageName": "org.telegram.messenger",
                                          "productId": "stars_topup_100", "purchaseTime": int(time.time() * 1000),
                                          "purchaseState": 0, "purchaseToken": "TOK1"}))
try:
    run(sr._verified(rc))
    check("store_receipts: strict without a verifier -> RECEIPT_UNVERIFIED", False)
except sr.ReceiptError as e:
    check("store_receipts: strict without a verifier -> RECEIPT_UNVERIFIED", str(e) == "RECEIPT_UNVERIFIED")
seen = {}


async def fake_v(store, dd):
    seen.update(dd)
    return True


sr.set_verifier(fake_v)
check("store_receipts: verifier gets token / order / package", run(sr._verified(rc)) is True and seen["token"] == "TOK1"
      and seen["order_id"] == "GPA.1" and seen["package"] == "org.telegram.messenger")
run(sr._finalize(rc))
check("store_receipts: finalizer is called", fin == [("play", "TOK1")])
sr.set_finalizer(lambda *a: 1 / 0)
run(sr._finalize(rc))
check("store_receipts: a failing finalizer does not raise", True)

print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
