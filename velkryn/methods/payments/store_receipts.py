"""Store receipts: Google Play and App Store purchases (an app marketplace, not a bank).

Where they come in
  payments.assignPlayMarketTransaction   receipt = DataJSON with the Play ``Purchase`` JSON
  payments.assignAppStoreTransaction     receipt = bytes: the App Store app receipt (PKCS#7 / BER), its base64, a
                                         StoreKit 2 transaction (JWS) or a JSON receipt
  payments.sendPaymentForm               credentials inputPaymentCredentialsGooglePay / ...ApplePay are NOT bank-wallet
                                         tokens here: ``payment_token`` / ``payment_data`` carry the same Play / App
                                         Store receipt and are fulfilled exactly like the two methods above

What is checked (``VELKRYN_STORE_VERIFY``, default ``basic``)
  basic   the receipt must parse and say what was bought: Play ``orderId`` / ``purchaseToken`` / ``productId`` /
          ``purchaseState`` (pending and cancelled purchases are refused) / ``packageName`` / ``purchaseTime``; App Store
          in-app records (product id, transaction id, quantity, purchase and cancellation dates) and bundle id.  The
          package / bundle must be one of ``VELKRYN_PLAY_PACKAGES`` / ``VELKRYN_APPSTORE_BUNDLES`` (``*`` = any), the
          purchase must not be from the future nor older than ``VELKRYN_STORE_MAX_AGE_DAYS`` (7, ``0`` = no limit).
  strict  as basic, and the store itself must confirm it.  The real verifier is velkryn/methods/payments/store_verifiers.py (Google Play
          Developer API + App Store Server API); it is installed automatically when VELKRYN_GOOGLE_SA_FILE and / or
          VELKRYN_APPLE_KEY_FILE are set (and then strict is the default), see its docstring.  A custom one:
          ``store_receipts.set_verifier(fn)``, ``fn(store, parsed_receipt) -> bool`` (sync or async).  Without any verifier
          every receipt is refused (RECEIPT_UNVERIFIED).
  trust   any non-empty receipt is accepted; one that does not parse gets a transaction id from its hash (the old
          behaviour: for clients that send opaque test tokens).
Neither basic nor trust checks signatures: an App Store receipt's PKCS#7 signature and a Play purchase token cannot be
verified without Apple / Google, so for real money use ``strict``.

Replay protection: every transaction id (Play ``orderId`` / token, App Store ``transaction_id``) is fulfilled once
(table ``store_transactions``).  Sending the same receipt again for the same account is answered with success and nothing
happens (clients re-send unfinished purchases after a restart); another account gets RECEIPT_ALREADY_USED.  An App Store
receipt holds all purchases of the device: the unused one matching the purpose is taken.

Products: the options of payments.get*Options carry ``store_product`` ids (switch off with VELKRYN_STORE_PRODUCTS=0):
``stars_topup_<stars>``, ``stars_gift_<stars>``, ``stars_giveaway_<stars>``, ``premium_gc_<months>m_<users>u``.  A receipt
for a known product must match its purpose; unknown product ids pass unless VELKRYN_STORE_PRODUCTS_STRICT=1.  Premium
length comes from the product (``premium_gc``, or ``annual`` / ``6m`` ... in the old product names).

Purposes: Stars top-up / gift (gifts.store_stars), Premium subscription / gift, Premium gift codes
(giveaways.send_gift_codes), Premium and Stars giveaways (giveaways.launch).  inputStorePaymentAuthCode is refused
(PURPOSE_INVALID): login codes are not sold here.
Operator API: ``list_transactions``, ``refund_transaction`` (reverses Stars / Premium of a refunded purchase).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import inspect
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.premium.premium as premium
import velkryn.methods.payments.payments as pay

err, g, _now, _q, _exec = pay.err, pay.g, pay._now, pay._q, pay._exec

MODE = os.environ.get("VELKRYN_STORE_VERIFY", "basic").strip().lower()


def _local_dev() -> bool:
    import ipaddress
    try:
        return ipaddress.ip_address(os.environ.get("VELKRYN_PUBLIC_IP", "127.0.0.1")).is_loopback
    except ValueError:
        return False


ALLOW_UNVERIFIED = _local_dev() or os.environ.get("VELKRYN_STORE_ALLOW_UNVERIFIED", "") == "1"
PRODUCTS_ENABLED = os.environ.get("VELKRYN_STORE_PRODUCTS", "1") != "0"
PRODUCTS_STRICT = os.environ.get("VELKRYN_STORE_PRODUCTS_STRICT", "0") == "1"
MAX_AGE_DAYS = int(os.environ.get("VELKRYN_STORE_MAX_AGE_DAYS", "7"))
FUTURE_SLACK = 86400
PLAY_PACKAGES = [x.strip() for x in os.environ.get(
    "VELKRYN_PLAY_PACKAGES", "org.telegram.messenger,org.telegram.messenger.web,org.telegram.messenger.beta,"
                              "org.telegram.plus,org.thunderdog.challegram").split(",") if x.strip()]
APPSTORE_BUNDLES = [x.strip() for x in os.environ.get(
    "VELKRYN_APPSTORE_BUNDLES", "ph.telegra.Telegraph,org.telegram.TelegramEnterprise,"
                                 "ph.telegra.Telegraph.Beta,org.telegram.Telegram-iOS").split(",") if x.strip()]
MAX_RECEIPT = 256 * 1024

PURPOSES = {"inputStorePaymentPremiumSubscription", "inputStorePaymentGiftPremium", "inputStorePaymentPremiumGiftCode",
            "inputStorePaymentPremiumGiveaway", "inputStorePaymentStarsTopup", "inputStorePaymentStarsGift",
            "inputStorePaymentStarsGiveaway"}
STORE_NAME = {"play": "Google Play", "app": "App Store"}

VERIFIER = None
FINALIZER = None


def set_verifier(fn) -> None:
    """``fn(store, parsed_receipt_dict) -> bool`` (sync or async).  Used by VELKRYN_STORE_VERIFY=strict.
    The real one (Google Play Developer API / App Store Server API) is velkryn/methods/payments/store_verifiers.py, installed
    automatically from VELKRYN_GOOGLE_SA_FILE / VELKRYN_APPLE_KEY_FILE."""
    global VERIFIER
    VERIFIER = fn


def set_finalizer(fn) -> None:
    """``fn(store, parsed_receipt_dict)`` (sync or async), called after the purchase was given to the user
    (Google Play: acknowledge / consume).  Its failure never undoes the purchase."""
    global FINALIZER
    FINALIZER = fn


class ReceiptError(Exception):
    """The message is the RPC error name."""


@dataclass
class Receipt:
    store: str                      # "play" | "app"
    txn_id: str
    product_id: str = ""
    quantity: int = 1
    purchase_ms: int = 0
    package: str = ""               # Play packageName / App Store bundle id
    token: str = ""
    order_id: str = ""
    raw_hash: str = ""
    opaque: bool = False            # trust mode: could not be parsed
    candidates: list = field(default_factory=list)   # App Store: all usable in-app records
    parsed: dict = field(default_factory=dict)


# ------------------------------------------------------------------ products
_RX_TOPUP = re.compile(r"^stars_topup_(\d+)$")
_RX_GIFT = re.compile(r"^stars_gift_(\d+)$")
_RX_GIVEAWAY = re.compile(r"^stars_giveaway_(\d+)$")
_RX_GC = re.compile(r"^premium_gc_(\d+)m_(\d+)u$")


def topup_product(stars: int) -> str | None:
    return f"stars_topup_{int(stars)}" if PRODUCTS_ENABLED else None


def gift_product(stars: int) -> str | None:
    return f"stars_gift_{int(stars)}" if PRODUCTS_ENABLED else None


def giveaway_product(stars: int) -> str | None:
    return f"stars_giveaway_{int(stars)}" if PRODUCTS_ENABLED else None


def gift_code_product(months: int, users: int) -> str | None:
    return f"premium_gc_{int(months)}m_{int(users)}u" if PRODUCTS_ENABLED else None


def parse_product(pid: str):
    """-> (family, numbers) for a product id of this server, (None, ()) for any other."""
    for fam, rx in (("topup", _RX_TOPUP), ("gift", _RX_GIFT), ("giveaway", _RX_GIVEAWAY), ("gc", _RX_GC)):
        m = rx.match(pid or "")
        if m:
            return fam, tuple(int(x) for x in m.groups())
    return None, ()


def _months_from_name(text: str) -> int:
    import velkryn.methods.payments.payments_final as pf
    return pf.months_from_receipt(text)


# ------------------------------------------------------------------ DER / BER (App Store receipt)
def _parse_ber(b: bytes):
    """BER with (possibly nested) indefinite lengths -> [(tag, value | children)]."""
    def one(p, depth):
        if depth > 14:
            raise ValueError("too deep")
        tag = b[p]
        p += 1
        if tag & 0x1F == 0x1F:
            while b[p] & 0x80:
                p += 1
            p += 1
        ln = b[p]
        p += 1
        constructed = bool(tag & 0x20)
        if ln == 0x80:
            if not constructed:
                raise ValueError("bad indefinite")
            kids = []
            while b[p:p + 2] != b"\x00\x00":
                node, p = one(p, depth + 1)
                kids.append(node)
            return (tag, kids), p + 2
        if ln & 0x80:
            n = ln & 0x7F
            if n > 4:
                raise ValueError("bad length")
            ln = int.from_bytes(b[p:p + n], "big")
            p += n
        if p + ln > len(b):
            raise ValueError("truncated")
        if constructed:
            kids, q = [], p
            while q < p + ln:
                node, q = one(q, depth + 1)
                kids.append(node)
            return (tag, kids), p + ln
        return (tag, b[p:p + ln]), p + ln

    nodes, p = [], 0
    while p < len(b):
        node, p = one(p, 0)
        nodes.append(node)
    return nodes


def _octets(node) -> bytes | None:
    tag, val = node
    if tag == 0x04:
        return val
    if tag == 0x24:
        return b"".join(x for x in (_octets(c) for c in val) if x)
    return None


def _int(val: bytes) -> int:
    return int.from_bytes(val, "big", signed=True) if val else 0


def _attr_list(content: bytes):
    """SET OF ReceiptAttribute {type INTEGER, version INTEGER, value OCTET STRING} -> [(type, value)] or None."""
    try:
        top = _parse_ber(content)
    except (ValueError, IndexError):
        return None
    if len(top) != 1 or top[0][0] != 0x31 or not isinstance(top[0][1], list):
        return None
    out = []
    for seq in top[0][1]:
        if seq[0] != 0x30 or not isinstance(seq[1], list) or len(seq[1]) != 3:
            return None
        t, v, val = seq[1]
        if t[0] != 0x02 or v[0] != 0x02:
            return None
        raw = _octets(val)
        if raw is None:
            return None
        out.append((_int(t[1]), raw))
    return out


def _inner_text(raw: bytes) -> str:
    try:
        n = _parse_ber(raw)
        if n and isinstance(n[0][1], (bytes, bytearray)):
            return bytes(n[0][1]).decode("utf-8", "replace")
    except (ValueError, IndexError):
        pass
    return raw.decode("utf-8", "replace")


def _inner_int(raw: bytes) -> int:
    try:
        n = _parse_ber(raw)
        if n and n[0][0] == 0x02:
            return _int(n[0][1])
    except (ValueError, IndexError):
        pass
    return 0


def _iso_ms(s: str) -> int:
    s = (s or "").strip()
    if not s:
        return 0
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp() * 1000)


def _find_payload(nodes):
    """DFS for the OCTET STRING that holds the receipt attribute set."""
    for node in nodes:
        raw = _octets(node)
        if raw is not None:
            attrs = _attr_list(raw)
            if attrs is not None and attrs:
                return attrs
        if isinstance(node[1], list):
            r = _find_payload(node[1])
            if r is not None:
                return r
    return None


def parse_app_receipt_der(data: bytes) -> dict:
    """App Store app receipt (PKCS#7 signedData) -> {"bundle_id", "in_app": [records]}.  The signature is not checked."""
    try:
        nodes = _parse_ber(data)
    except (ValueError, IndexError) as e:
        raise ReceiptError("RECEIPT_INVALID") from e
    attrs = _find_payload(nodes)
    if attrs is None:
        raise ReceiptError("RECEIPT_INVALID")
    out = {"bundle_id": "", "in_app": []}
    for typ, raw in attrs:
        if typ == 2:
            out["bundle_id"] = _inner_text(raw)
        elif typ == 17:
            sub = _attr_list(raw)
            if sub is None:
                continue
            rec = {}
            for t, v in sub:
                if t == 1701:
                    rec["quantity"] = _inner_int(v)
                elif t == 1702:
                    rec["product_id"] = _inner_text(v)
                elif t == 1703:
                    rec["transaction_id"] = _inner_text(v)
                elif t == 1704:
                    rec["purchase_ms"] = _iso_ms(_inner_text(v))
                elif t == 1705:
                    rec["original_transaction_id"] = _inner_text(v)
                elif t == 1708:
                    rec["expires_ms"] = _iso_ms(_inner_text(v))
                elif t == 1712:
                    rec["cancelled_ms"] = _iso_ms(_inner_text(v))
            if rec.get("transaction_id") and rec.get("product_id"):
                out["in_app"].append(rec)
    return out


# ------------------------------------------------------------------ parsing of the two stores
def _b64_try(data: bytes) -> bytes | None:
    s = re.sub(rb"\s+", b"", data)
    if not s or not re.fullmatch(rb"[A-Za-z0-9+/_\-]+=*", s):
        return None
    s = s.rstrip(b"=")
    s += b"=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s) if (b"-" in s or b"_" in s) else base64.b64decode(s)
    except (binascii.Error, ValueError):
        return None


def _jws_payload(text: str) -> dict | None:
    parts = text.strip().split(".")
    if len(parts) != 3:
        return None
    raw = _b64_try(parts[1].encode())
    try:
        obj = json.loads(raw) if raw else None
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _records_from_json(obj) -> tuple[str, list]:
    """JSON forms of an App Store receipt -> (bundle id, in-app records)."""
    bundle = ""
    recs = []

    def rec_of(d):
        r = {"product_id": str(d.get("productId") or d.get("product_id") or ""),
             "transaction_id": str(d.get("transactionId") or d.get("transaction_id") or ""),
             "original_transaction_id": str(d.get("originalTransactionId") or d.get("original_transaction_id") or ""),
             "quantity": int(d.get("quantity") or 1)}
        pm = d.get("purchaseDate") or d.get("purchase_date_ms") or d.get("purchase_ms")
        if pm:
            try:
                r["purchase_ms"] = int(pm)
            except (TypeError, ValueError):
                r["purchase_ms"] = _iso_ms(str(pm))
        cm = d.get("revocationDate") or d.get("cancellation_date_ms")
        if cm:
            try:
                r["cancelled_ms"] = int(cm)
            except (TypeError, ValueError):
                r["cancelled_ms"] = 1
        return r

    if isinstance(obj, dict):
        bundle = str(obj.get("bundleId") or obj.get("bundle_id") or "")
        inner = obj.get("receipt") if isinstance(obj.get("receipt"), dict) else None
        if inner:
            bundle = bundle or str(inner.get("bundle_id") or "")
            lst = list(inner.get("in_app") or [])
        else:
            lst = []
        lst += list(obj.get("latest_receipt_info") or []) + list(obj.get("in_app") or [])
        if not lst and (obj.get("transactionId") or obj.get("transaction_id")):
            lst = [obj]
        recs = [rec_of(d) for d in lst if isinstance(d, dict)]
    elif isinstance(obj, list):
        recs = [rec_of(d) for d in obj if isinstance(d, dict)]
    return bundle, [r for r in recs if r["transaction_id"] and r["product_id"]]


def parse_app_store(raw: bytes, trust: bool) -> Receipt:
    if not raw:
        raise ReceiptError("RECEIPT_EMPTY")
    if len(raw) > MAX_RECEIPT:
        raise ReceiptError("RECEIPT_INVALID")
    raw = bytes(raw)
    h = hashlib.sha256(raw).hexdigest()
    parsed = None
    bundle, recs = "", []
    body = raw.strip()
    try:
        if body[:1] == b"\x30":
            parsed = parse_app_receipt_der(body)
            bundle, recs = parsed["bundle_id"], parsed["in_app"]
        elif body[:1] in (b"{", b"["):
            bundle, recs = _records_from_json(json.loads(body))
        elif body.count(b".") == 2 and re.fullmatch(rb"[A-Za-z0-9_\-.=]+", body):
            obj = _jws_payload(body.decode())
            if obj is None:
                raise ReceiptError("RECEIPT_INVALID")
            bundle, recs = _records_from_json(obj)
        else:
            dec = _b64_try(body)
            if dec and dec[:1] in (b"\x30", b"{", b"["):
                return parse_app_store(dec, trust)
            raise ReceiptError("RECEIPT_INVALID")
    except ReceiptError:
        if trust:
            return Receipt("app", "h-" + h[:40], raw_hash=h, opaque=True)
        raise
    except (ValueError, IndexError, TypeError):
        if trust:
            return Receipt("app", "h-" + h[:40], raw_hash=h, opaque=True)
        raise ReceiptError("RECEIPT_INVALID")
    if not recs:
        if trust:
            return Receipt("app", "h-" + h[:40], raw_hash=h, opaque=True)
        raise ReceiptError("RECEIPT_INVALID")
    recs = [r for r in recs if not r.get("cancelled_ms")]
    if not recs:
        raise ReceiptError("RECEIPT_CANCELLED")
    recs.sort(key=lambda r: r.get("purchase_ms", 0), reverse=True)
    top = recs[0]
    return Receipt("app", top["transaction_id"], top["product_id"], max(1, int(top.get("quantity") or 1)),
                   int(top.get("purchase_ms") or 0), bundle, raw_hash=h, candidates=recs,
                   parsed={"bundle_id": bundle, "in_app": recs})


def parse_play(data, trust: bool) -> Receipt:
    text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else (data or "")
    text = text.strip()
    if not text:
        raise ReceiptError("RECEIPT_EMPTY")
    if len(text) > MAX_RECEIPT:
        raise ReceiptError("RECEIPT_INVALID")
    h = hashlib.sha256(text.encode()).hexdigest()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            for k in ("purchase", "receipt", "originalJson", "data"):
                if isinstance(obj.get(k), (dict, str)) and not obj.get("purchaseToken") and not obj.get("productId"):
                    inner = obj[k]
                    obj = json.loads(inner) if isinstance(inner, str) else inner
                    break
        if not isinstance(obj, dict):
            raise ValueError("not an object")
    except ValueError:
        if trust:
            return Receipt("play", "h-" + h[:40], raw_hash=h, opaque=True)
        raise ReceiptError("RECEIPT_INVALID")
    pid = obj.get("productId") or ((obj.get("productIds") or [None])[0]) or ""
    token = str(obj.get("purchaseToken") or "")
    order = str(obj.get("orderId") or "")
    if not (token or order) or not pid:
        if trust:
            return Receipt("play", "h-" + h[:40], str(pid), raw_hash=h, opaque=True)
        raise ReceiptError("RECEIPT_INVALID")
    state = obj.get("purchaseState", 0)
    if state in (1, "CANCELED", "CANCELLED"):
        raise ReceiptError("RECEIPT_CANCELLED")
    if state in (2, "PENDING"):
        raise ReceiptError("RECEIPT_PENDING")
    try:
        qty = max(1, int(obj.get("quantity") or 1))
        ms = int(obj.get("purchaseTime") or 0)
    except (TypeError, ValueError):
        raise ReceiptError("RECEIPT_INVALID")
    txn = order or "t-" + hashlib.sha256(token.encode()).hexdigest()[:40]
    return Receipt("play", txn, str(pid), qty, ms, str(obj.get("packageName") or ""), token, order, h, parsed=obj)


def _check_common(rc: Receipt) -> None:
    if rc.opaque:
        return
    allowed = PLAY_PACKAGES if rc.store == "play" else APPSTORE_BUNDLES
    if "*" not in allowed and rc.package and rc.package not in allowed:
        raise ReceiptError("RECEIPT_INVALID")
    if "*" not in allowed and not rc.package and MODE != "trust":
        raise ReceiptError("RECEIPT_INVALID")
    if rc.purchase_ms:
        now_ms = _now() * 1000
        if rc.purchase_ms > now_ms + FUTURE_SLACK * 1000:
            raise ReceiptError("RECEIPT_INVALID")
        if MAX_AGE_DAYS and rc.purchase_ms < now_ms - MAX_AGE_DAYS * 86400 * 1000:
            raise ReceiptError("RECEIPT_EXPIRED")


def parse_receipt(store: str, data) -> Receipt:
    trust = MODE == "trust"
    rc = parse_play(data, trust) if store == "play" else parse_app_store(data, trust)
    _check_common(rc)
    return rc


# ------------------------------------------------------------------ table
def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS store_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, store TEXT NOT NULL, txn_id TEXT NOT NULL, product_id TEXT,
            user_id INTEGER NOT NULL, purpose TEXT NOT NULL, quantity INTEGER NOT NULL DEFAULT 1, purchase_ms INTEGER,
            date INTEGER NOT NULL, currency TEXT, amount INTEGER, receipt_hash TEXT, package TEXT,
            status TEXT NOT NULL DEFAULT 'pending', verified INTEGER NOT NULL DEFAULT 0, ref TEXT, refunded_date INTEGER,
            UNIQUE (store, txn_id));
        CREATE INDEX IF NOT EXISTS idx_store_txn_user ON store_transactions(user_id, id);
    """)
    conn.commit()


def list_transactions(user_id: int | None = None, limit: int = 50) -> list[dict]:
    if user_id is None:
        rows = _q("SELECT * FROM store_transactions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    else:
        rows = _q("SELECT * FROM store_transactions WHERE user_id=? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
    return [dict(r) for r in rows]


def refund_transaction(store: str, txn_id: str) -> dict:
    """The store refunded / revoked a purchase (Play voided purchase, App Store REFUND): take back what it gave.
    Stars of a top-up are debited (down to a zero balance), Premium is revoked, an active giveaway paid with it is
    cancelled (giveaways.cancel).  Returns the summary dict; raises KeyError for an unknown transaction."""
    row = _q("SELECT * FROM store_transactions WHERE store=? AND txn_id=?", (store, txn_id)).fetchone()
    if row is None:
        raise KeyError(txn_id)
    if row["status"] == "refunded":
        return {"already": True}
    ref = json.loads(row["ref"] or "{}")
    done = {}
    stars = int(ref.get("stars") or 0)
    holder = int(ref.get("stars_to") or row["user_id"])
    if stars:
        take = min(stars, pay.balance_of(holder))
        if take:
            pay._add(holder, -take, "topup_store", 0, "Refund", is_refund=True,
                     meta=json.dumps({"store": store, "txn": txn_id}))
        done["stars_debited"] = take
    if ref.get("premium_to"):
        premium.revoke(int(ref["premium_to"]))
        done["premium_revoked"] = int(ref["premium_to"])
    if ref.get("giveaway"):
        import velkryn.methods.payments.giveaways as gw
        done["giveaway"] = gw.cancel(int(ref["giveaway"]))
    _exec("UPDATE store_transactions SET status='refunded', refunded_date=? WHERE id=?", (_now(), row["id"]))
    return done


# ------------------------------------------------------------------ the assign flow
def _expected(purpose):
    t = getattr(purpose, "_", "")
    if t == "inputStorePaymentStarsTopup":
        return "topup", (int(purpose.stars),)
    if t == "inputStorePaymentStarsGift":
        return "gift", (int(purpose.stars),)
    if t == "inputStorePaymentStarsGiveaway":
        return "giveaway", (int(purpose.stars),)
    return None, ()


def _check_product(rc: Receipt, purpose) -> None:
    if rc.opaque or not PRODUCTS_ENABLED:
        return
    fam, nums = parse_product(rc.product_id)
    t = getattr(purpose, "_", "")
    if fam is None:
        if PRODUCTS_STRICT:
            raise ReceiptError("PURPOSE_INVALID")
        return
    want_fam, want_nums = _expected(purpose)
    if t in ("inputStorePaymentPremiumGiftCode", "inputStorePaymentPremiumGiveaway"):
        if fam != "gc":
            raise ReceiptError("PURPOSE_INVALID")
        if t == "inputStorePaymentPremiumGiftCode" and nums[1] != len(g(purpose, "users", None) or []):
            raise ReceiptError("PURPOSE_INVALID")
        return
    if want_fam is None or fam != want_fam or nums != want_nums:
        raise ReceiptError("PURPOSE_INVALID")


def _pick_app_record(rc: Receipt, purpose, me_id: int) -> Receipt:
    """An App Store receipt lists every purchase: take the newest unused record that fits the purpose."""
    if not rc.candidates:
        return rc
    fam, nums = _expected(purpose)
    t = getattr(purpose, "_", "")
    fit, mine = [], []
    for r in rc.candidates:
        f2, n2 = parse_product(r["product_id"]) if PRODUCTS_ENABLED else (None, ())
        if f2 is not None:
            if t in ("inputStorePaymentPremiumGiftCode", "inputStorePaymentPremiumGiveaway"):
                if f2 != "gc":
                    continue
            elif fam is not None and (f2 != fam or n2 != nums):
                continue
            elif fam is None and f2 is not None:
                continue
        used = _q("SELECT user_id FROM store_transactions WHERE store='app' AND txn_id=?", (r["transaction_id"],)).fetchone()
        if used is None:
            fit.append(r)
        elif used["user_id"] == me_id:
            mine.append(r)
    pick = (fit or mine or [None])[0]
    if pick is None:
        raise ReceiptError("RECEIPT_ALREADY_USED")
    return Receipt("app", pick["transaction_id"], pick["product_id"], max(1, int(pick.get("quantity") or 1)),
                   int(pick.get("purchase_ms") or 0), rc.package, raw_hash=rc.raw_hash, parsed=rc.parsed)


def _receipt_dict(rc: Receipt) -> dict:
    return {**rc.parsed, "txn_id": rc.txn_id, "product_id": rc.product_id, "package": rc.package, "token": rc.token,
            "order_id": rc.order_id, "quantity": rc.quantity, "purchase_ms": rc.purchase_ms}


async def _finalize(rc: Receipt) -> None:
    if FINALIZER is None:
        return
    try:
        r = FINALIZER(rc.store, _receipt_dict(rc))
        if inspect.isawaitable(r):
            await r
    except Exception:
        logger.exception("store receipt finalizer")


async def _verified(rc: Receipt) -> bool:
    if MODE != "strict":
        if not ALLOW_UNVERIFIED:
            raise ReceiptError("RECEIPT_UNVERIFIED")
        return False
    if VERIFIER is None:
        raise ReceiptError("RECEIPT_UNVERIFIED")
    try:
        r = VERIFIER(rc.store, _receipt_dict(rc))
        if inspect.isawaitable(r):
            r = await r
    except Exception:
        logger.exception("store receipt verifier")
        raise ReceiptError("RECEIPT_UNVERIFIED")
    if not r:
        raise ReceiptError("RECEIPT_UNVERIFIED")
    return True


def register(pilt, helpers) -> None:
    import velkryn.methods.payments.store_verifiers as store_verifiers
    import sys
    store_verifiers.autoconfigure(sys.modules[__name__])
    import velkryn.methods.messages.messages_ext as mx
    import velkryn.methods.payments.giveaways as gw

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    async def fulfil(client, me, request, purpose, rc: Receipt, store: str):
        try:
            return await fulfil_inner(client, me, request, purpose, rc, store)
        except gw.GiveawayError as ex:
            raise ReceiptError(str(ex))

    async def fulfil_inner(client, me, request, purpose, rc: Receipt, store: str):
        """Give what the purpose says.  -> (Updates, ref dict) or raises ReceiptError."""
        t = purpose._
        ref: dict = {}
        if t in ("inputStorePaymentStarsTopup", "inputStorePaymentStarsGift"):
            stars = int(purpose.stars)
            if stars <= 0 or stars > 10_000_000:
                raise ReceiptError("PURPOSE_INVALID")
            res = await pilt.stars_store_purchase(client, request, rc.txn_id, store=store, txn=rc.txn_id)
            if getattr(res, "_", "") == "rpc_error" or (isinstance(res, dict) and res.get("_") == "rpc_error"):
                raise ReceiptError(res.get("error_message") if isinstance(res, dict) else res.error_message)
            if t == "inputStorePaymentStarsTopup":
                ref = {"stars": stars, "stars_to": me["id"]}
            else:
                u = helpers.resolve_input_user(purpose.user_id, me)
                ref = {"stars": stars, "stars_to": u["id"] if u else me["id"]}
            return res, ref
        if t in ("inputStorePaymentPremiumSubscription", "inputStorePaymentGiftPremium"):
            months = _months_from_name(rc.product_id or rc.txn_id)
            fam, nums = parse_product(rc.product_id)
            if fam == "gc":
                months = nums[0]
            res = await pilt.premium_store_purchase(client, request, rc.product_id or rc.txn_id)
            if res is None:
                raise ReceiptError("PURPOSE_INVALID")
            if isinstance(res, dict) and res.get("_") == "rpc_error":
                raise ReceiptError(res["error_message"])
            to = me["id"]
            if t == "inputStorePaymentGiftPremium":
                u = helpers.resolve_input_user(purpose.user_id, me)
                to = u["id"] if u else me["id"]
            return res, {"premium_to": to, "months": months}
        if t == "inputStorePaymentPremiumGiftCode":
            fam, nums = parse_product(rc.product_id)
            months = nums[0] if fam == "gc" else _months_from_name(rc.product_id)
            res, codes = await gw.send_gift_codes(client, me, purpose, months, source=f"store:{store}")
            return res, {"codes": codes, "months": months}
        if t in ("inputStorePaymentPremiumGiveaway", "inputStorePaymentStarsGiveaway"):
            if t == "inputStorePaymentPremiumGiveaway":
                fam, nums = parse_product(rc.product_id)
                if fam != "gc":
                    raise ReceiptError("PURPOSE_INVALID")
                spec = gw.spec_from_purpose(me, purpose, months=nums[0], quantity=nums[1])
            else:
                spec = gw.spec_from_purpose(me, purpose)
            res, gid = await gw.launch(client, me, spec, source=f"store:{store}")
            return res, {"giveaway": gid}
        raise ReceiptError("PURPOSE_INVALID")

    async def assign(client, request, store: str, data):
        me, e = need(client)
        if e:
            return e
        purpose = request.obj.purpose
        if getattr(purpose, "_", "") not in PURPOSES:
            return err(400, "PURPOSE_INVALID")
        try:
            rc = parse_receipt(store, data)
            rc = _pick_app_record(rc, purpose, me["id"]) if store == "app" else rc
            _check_product(rc, purpose)
            verified = await _verified(rc)
        except ReceiptError as ex:
            logger.info("store receipt refused ({s}) user={u}: {e}", s=store, u=me["id"], e=str(ex))
            return err(400, str(ex))
        except Exception:
            logger.exception("store receipt")
            return err(400, "RECEIPT_INVALID")
        pname = purpose._
        try:
            _exec("INSERT INTO store_transactions (store, txn_id, product_id, user_id, purpose, quantity, purchase_ms, date, "
                  "currency, amount, receipt_hash, package, status, verified) VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?)",
                  (store, rc.txn_id, rc.product_id, me["id"], pname, rc.quantity, rc.purchase_ms, _now(),
                   g(purpose, "currency", None), g(purpose, "amount", None), rc.raw_hash, rc.package, 1 if verified else 0))
        except sqlite3.IntegrityError:
            old = _q("SELECT * FROM store_transactions WHERE store=? AND txn_id=?", (store, rc.txn_id)).fetchone()
            if old is not None and old["user_id"] == me["id"] and old["status"] == "done" and old["purpose"] == pname:
                return mx._empty_updates()                     # a restored / re-sent purchase: already fulfilled
            return err(400, "RECEIPT_ALREADY_USED")
        try:
            res, ref = await fulfil(client, me, request, purpose, rc, store)
        except ReceiptError as ex:
            _exec("DELETE FROM store_transactions WHERE store=? AND txn_id=? AND status='pending'", (store, rc.txn_id))
            return err(400, str(ex))
        except Exception:
            logger.exception("store fulfilment")
            _exec("DELETE FROM store_transactions WHERE store=? AND txn_id=? AND status='pending'", (store, rc.txn_id))
            return err(500, "INTERNAL")
        _exec("UPDATE store_transactions SET status='done', ref=? WHERE store=? AND txn_id=?",
              (json.dumps(ref), store, rc.txn_id))
        logger.info("store purchase: {s} {t} user={u} product={p}", s=store, t=pname, u=me["id"], p=rc.product_id)
        if verified:
            await _finalize(rc)
        return res

    pilt.store_assign = assign

    # Google Pay / Apple Pay credentials of payments.sendPaymentForm: receipts of the two stores, not bank tokens
    def credentials_receipt(cr):
        t = getattr(cr, "_", "")
        if t == "inputPaymentCredentialsGooglePay":
            return "play", getattr(cr.payment_token, "data", "")
        if t == "inputPaymentCredentialsApplePay":
            d = getattr(cr.payment_data, "data", "")
            return "app", d.encode() if isinstance(d, str) else d
        return None, None

    pilt.store_credentials_receipt = credentials_receipt
