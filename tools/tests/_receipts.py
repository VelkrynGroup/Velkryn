"""Builders of realistic store receipts for the smoke tests: Google Play purchase JSON and an App Store app receipt
(PKCS#7-shaped BER with the receipt attribute set, unsigned)."""
import itertools, json, time
from datetime import datetime, timezone

_n = itertools.count(1)
PLAY_PKG = "org.telegram.messenger"
APP_BUNDLE = "ph.telegra.Telegraph"


def play(product, order=None, state=0, pkg=PLAY_PKG, ms=None, token=None, extra=None):
    """-> DataJSON dict for payments.assignPlayMarketTransaction."""
    k = next(_n)
    o = {"orderId": order or f"GPA.3300-0000-0000-{k:05d}", "packageName": pkg, "productId": product,
         "purchaseTime": ms if ms is not None else int(time.time() * 1000), "purchaseState": state,
         "purchaseToken": token or f"tok{k}" * 8, "quantity": 1, "acknowledged": False}
    o.update(extra or {})
    return {"_": "dataJSON", "data": json.dumps(o)}


def _len(n):
    if n < 0x80:
        return bytes([n])
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(b)]) + b


def _tlv(tag, body):
    return bytes([tag]) + _len(len(body)) + body


def _int(v):
    b = v.to_bytes(max(1, (v.bit_length() + 8) // 8), "big", signed=True)
    return _tlv(0x02, b)


def _attr(t, value_der):
    return _tlv(0x30, _int(t) + _int(1) + _tlv(0x04, value_der))


def _iso(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def app(*purchases, bundle=APP_BUNDLE):
    """purchases: (product_id, transaction_id[, purchase_ms[, cancelled]]) -> receipt bytes."""
    recs = b""
    for p in purchases:
        pid, txn = p[0], p[1]
        ms = p[2] if len(p) > 2 and p[2] is not None else int(time.time() * 1000)
        inner = (_attr(1701, _int(1)) + _attr(1702, _tlv(0x0c, pid.encode())) + _attr(1703, _tlv(0x0c, txn.encode())) +
                 _attr(1704, _tlv(0x16, _iso(ms).encode())) + _attr(1705, _tlv(0x0c, txn.encode())))
        if len(p) > 3 and p[3]:
            inner += _attr(1712, _tlv(0x16, _iso(ms).encode()))
        recs += _attr(17, _tlv(0x31, inner))
    payload = _tlv(0x31, _attr(2, _tlv(0x0c, bundle.encode())) + _attr(3, _tlv(0x0c, b"10.0")) + recs)
    signed = _tlv(0x30, _int(1) + _tlv(0x31, b"") + _tlv(0x30, _tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x01") +
                                                       _tlv(0xA0, _tlv(0x04, payload))))
    return _tlv(0x30, _tlv(0x06, b"\x2a\x86\x48\x86\xf7\x0d\x01\x07\x02") + _tlv(0xA0, signed))
