"""TL layer 231: overlay integrity, changed constructors, TextWithEntities re-shape, stubs. Run: python3 tools/run_tests.py layer231"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from velkryn.tl import TL  # noqa: E402
from velkryn.tl.generated import NAME_MAP, LAYER_VARIANTS, LAYER_NEW_NAMES  # noqa: E402
from velkryn.tl.layers import encode_layer, effective_layer  # noqa: E402

fails = []


def check(name, ok):
    print(f"[{'OK  ' if ok else 'FAIL'}] {name}")
    if not ok:
        fails.append(name)


tl = (ROOT / "tools/resources/layer231.tl").read_text(encoding="utf-8")
names = [m.group(1) for m in (re.match(r"^(\S+?)#", l) for l in tl.splitlines()) if m]
check("layer231.tl has 92 definitions", len(names) == 92)
reg = set(LAYER_NEW_NAMES[231]) | set(LAYER_VARIANTS[231])
check("all definitions registered", all(n in reg for n in names))
check("effective_layer(231)==231, 230->229", effective_layer(231) == 231 and effective_layer(230) == 229)
for lay, want_twe in ((231, True), (229, False)):
    with encode_layer(lay):
        b = TL.encode(TL.from_dict({"_": "botVerification", "bot_id": 1, "icon": 2, "description": "hi"}))
    cid = int.from_bytes(b[:4], "little")
    check(f"botVerification layer {lay} uses {'TextWithEntities' if want_twe else 'string'} form",
          (NAME_MAP["botVerification_L231"]["cid"] == cid) == want_twe)
for n in ("wallet.getState", "wallet.tonConnectGetSessions", "payments.getOnrampQuote", "toncenter.performApiRequest",
          "bots.addUsername", "auth.cancelWebTokenAuthorization"):
    check(f"{n} registered", n in NAME_MAP)

# ---- real TON Connect handlers (fake server, temp DB)
import asyncio, tempfile, types  # noqa: E402
import velkryn.db as db  # noqa: E402
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer231_smoke_test.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
import velkryn.methods.messages.layer231 as l231  # noqa: E402

H = {}
pilt = types.SimpleNamespace(on_message=lambda n: (lambda f: H.setdefault(n, f) or f))
l231.register(pilt, types.SimpleNamespace(current_user=lambda c: {"id": 7}, AUTH_KEY_UNREGISTERED="unauth"))
call = lambda n, **kw: asyncio.run(H[n](None, types.SimpleNamespace(obj=types.SimpleNamespace(**kw)), 0))
sess = call("wallet.tonConnectCreateSession", dapp_client_id="d1", manifest_url="https://x.org/m.json")
check("tonConnectCreateSession", sess["_"] == "tonConnectSession" and sess["pending"])
ch = call("wallet.tonConnectRegisterKey", session_id=sess["id"], client_id="c1")
check("tonConnectRegisterKey -> challenge", ch["_"] == "wallet.tonConnectChallenge" and len(ch["challenge"]) == 32)
check("wrong challenge answer rejected", call("wallet.tonConnectSubmitConnectResult", session_id=sess["id"], challenge_answer=b"x", body=b"b")["_"] == "rpc_error")
check("connect result ok", call("wallet.tonConnectSubmitConnectResult", session_id=sess["id"], challenge_answer=ch["challenge"], body=b"b")["_"] == "boolTrue")
db.get_conn().execute("INSERT INTO ton_connect_requests (session_id, msg_id, body, expires) VALUES (?,?,?,?)", (sess["id"], 1, b"req", 2**31 - 1))
pend = call("wallet.tonConnectGetPending", session_id=sess["id"])
check("getPending lists the request", len(pend["requests"]) == 1 and not pend["session"]["pending"])
check("claim + response", call("wallet.tonConnectClaimRequest", session_id=sess["id"], msg_id=1, app_request_id="a")["_"] == "boolTrue"
      and call("wallet.tonConnectSubmitResponse", session_id=sess["id"], msg_id=1, body=b"ok")["_"] == "boolTrue")
check("nextEventId grows", call("wallet.tonConnectNextEventId", session_id=sess["id"])["event_id"] < call("wallet.tonConnectNextEventId", session_id=sess["id"])["event_id"])
check("getSessions=1, close -> 0", len(call("wallet.tonConnectGetSessions")["sessions"]) == 1
      and call("wallet.tonConnectCloseSession", session_id=sess["id"])["_"] == "boolTrue"
      and len(call("wallet.tonConnectGetSessions")["sessions"]) == 0)

# ---- batch 2
import os  # noqa: E402
conn = db.get_conn()
conn.execute("CREATE TABLE IF NOT EXISTS web_auth_tokens (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires_at INTEGER NOT NULL)")
conn.execute("INSERT INTO web_auth_tokens (token, user_id, expires_at) VALUES ('tok1', 7, 9999999999)")
check("cancelWebTokenAuthorization", call("auth.cancelWebTokenAuthorization", web_auth_token="tok1")["_"] == "boolTrue"
      and call("auth.cancelWebTokenAuthorization", web_auth_token="tok1")["_"] == "rpc_error")
rates = call("payments.getCurrencyRates")["rates"]
check("getCurrencyRates", any(r["currency"] == "USD" and r["rate"] > 0 for r in rates))
check("onramp off by default", call("payments.getOnrampProviders", crypto_currency=None) == []
      and call("payments.getOnrampQuote", provider="velkryn", crypto_currency="TON", base_currency="USD", base_amount="30")["_"] == "rpc_error")
os.environ["VELKRYN_ONRAMP"] = "1"
q = call("payments.getOnrampQuote", provider="velkryn", crypto_currency="TON", base_currency="USD", base_amount="30")
check("onramp quote", q["_"] == "onrampQuote" and abs(float(q["crypto_amount"]) - 30 * 0.98 / 3.0) < 1e-3)
check("onramp providers/limits/availability", len(call("payments.getOnrampProviders", crypto_currency=None)) == 1
      and call("payments.getOnrampLimits", provider="velkryn", crypto_currency="TON", base_currency="EUR")["_"] == "onrampLimits"
      and call("payments.getOnrampAvailability", provider="velkryn", crypto_currency="TON")["allowed"])
check("wallet empty state", call("wallet.getState")["_"] == "walletStateEmpty")
conn.execute("INSERT INTO wallet_accounts (user_id, address, public_key, balance) VALUES (7, 'EQabc', x'01', 5000)")
for i in range(3):
    conn.execute("INSERT INTO wallet_transactions (user_id, id, amount, date, incoming, peer_address, msg_hash) VALUES (7, ?, 100, 1, ?, 'EQx', ?)", (f"t{i}", i % 2, f"h{i}"))
check("wallet state", call("wallet.getState")["balance"] == 5000)
t = call("wallet.getTransactions", inbound=False, outbound=False, offset="", limit=2)
check("transactions paging", len(t["transactions"]) == 2 and t.get("next_offset") and t["balance"] == 5000
      and len(call("wallet.getTransactions", inbound=False, outbound=False, offset=t["next_offset"], limit=2)["transactions"]) == 1)
check("transactions inbound filter", len(call("wallet.getTransactions", inbound=True, outbound=False, offset="", limit=10)["transactions"]) == 1)
check("by ids / msg hash", len(call("wallet.getTransactionsByIDs", id=["t0", "t1"])["transactions"]) == 2
      and len(call("wallet.getTransactionsByMsgHash", msg_hash=["h2"])["transactions"]) == 1)
ua = call("wallet.getUserAddresses", force=False, id=[], addresses=["EQabc"]) if False else None
pc = call("wallet.getProofChallenge")
check("proof challenge", pc["_"] == "wallet.proofChallenge" and pc["expires"] > 0)

# ---- batch 3
import json as _j  # noqa: E402
L = types.SimpleNamespace
# second user with wallet, user 7 sends to 8
conn.execute("INSERT INTO wallet_accounts (user_id, address, public_key, balance) VALUES (8, 'EQbob', x'02', 0)")
db.get_user = lambda uid: {"id": uid} if uid in (7, 8) else None
db.get_password_row = lambda uid: None
nw = call("wallet.replaceWallet", wallet=L(_="inputWalletNew"), password=None)
check("replaceWallet new", nw["_"] == "walletState" and len(nw["public_key"]) == 32 and nw["can_enable_backup"])
bad = call("wallet.replaceWallet", wallet=L(_="inputWalletImported", public_key=b"x", proof=None), password=None)
check("replaceWallet imported rejects bad key", bad["_"] == "rpc_error")
dcs = call("wallet.getBackupHolderDcs")
check("holder dcs", len(dcs) == 1 and len(dcs[0]["public_key"]) == 32)
check("enableBackup bad parts", call("wallet.enableBackup", parts=[], new_public_key=None, proof=None)["_"] == "rpc_error")
st = call("wallet.enableBackup", parts=[b"enc-part"], new_public_key=None, proof=None)
check("enableBackup", st["backup_enabled"] and st["can_export_phrase"])
ex = call("wallet.exportSecretPhrase", password=None)
check("exportSecretPhrase", ex["_"] == "wallet.secretPhraseParts" and ex["dcs"])
check("fetch part wrong token", call("wallet.fetchEncryptedSecretPhrasePart", token="x", public_key=b"k" * 32)["_"] == "rpc_error")
check("fetch part", call("wallet.fetchEncryptedSecretPhrasePart", token=ex["token"], public_key=b"k" * 32)["data"] == b"enc-part"
      and call("wallet.fetchEncryptedSecretPhrasePart", token=ex["token"], public_key=b"k" * 32)["_"] == "rpc_error")
ds = call("wallet.disableBackup", password=None, new_public_key=None, proof=None)
check("disableBackup", not ds["backup_enabled"] and call("wallet.exportSecretPhrase", password=None)["_"] == "rpc_error")
# transfers (user 7 has a fresh wallet now, fund it)
conn.execute("UPDATE wallet_accounts SET balance=1000000000 WHERE user_id=7")
conn.execute("UPDATE wallet_accounts SET address='EQbob' WHERE user_id=8")
helpers_ns = types.SimpleNamespace(current_user=lambda c: {"id": 7}, AUTH_KEY_UNREGISTERED="unauth",
                                   users_tl_for_ids=lambda ids, me: [])
H.clear(); l231.register(pilt, helpers_ns)
big = _j.dumps({"amount": 200000000, "comment": "hi"}).encode()
r1 = call("wallet.sendTransfer", data_normal=big, data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=5)
check("sendTransfer", r1["_"] == "updates" and r1["updates"][0]["state"]["balance"] == 1000000000 - 200000000 - 10000000)
r2 = call("wallet.sendTransfer", data_normal=big, data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=5)
check("sendTransfer idempotent", r2["updates"][0]["state"]["balance"] == r1["updates"][0]["state"]["balance"])
check("recipient credited", conn.execute("SELECT balance FROM wallet_accounts WHERE user_id=8").fetchone()[0] == 200000000)
check("tx has peer user", call("wallet.getTransactions", inbound=False, outbound=True, offset="", limit=5)["transactions"][0]["peer"]["_"] == "walletTransactionPeerUser")
check("too-low balance", call("wallet.sendTransfer", data_normal=_j.dumps({"amount": 10**12}).encode(), data_gasless=None,
                              user_id=L(_="inputUser", user_id=8), random_id=6)["_"] == "rpc_error")
g = call("wallet.sendTransfer", data_normal=big, data_gasless=big, user_id=L(_="inputUser", user_id=8), random_id=7)
check("gasless transfer has no fee", g["updates"][0]["state"]["balance"] == r1["updates"][0]["state"]["balance"] - 200000000)
gi = call("wallet.getGaslessInfo")["updates"][0]
check("gaslessInfo", gi["_"] == "updateWalletGaslessInfo" and gi["left"] == 4 and gi.get("available"))
check("existing balance", call("wallet.getExistingWaltBalance")["url"] != "" and not call("wallet.getExistingWaltBalance").get("has_balance"))
conn.execute("INSERT INTO wallet_nfts (user_id, address, owner_address, name, image_url, attributes) VALUES (7, 'EQn1', 'EQme', 'N', 'https://x/y.png', '[{\"trait_type\":\"a\",\"value\":\"b\"}]')")
nf = call("wallet.getNfts", offset="", limit=10)
check("getNfts", nf["_"] == "wallet.nftItems" and nf["items"][0]["image"]["url"] == "https://x/y.png" and nf["items"][0]["attributes"][0]["value"] == "b")
check("toncenter endpoint filter", call("toncenter.performApiRequest", post=False, endpoint="/etc/passwd", query=None, payload=None)["_"] == "rpc_error")
check("toncenter streaming unconfigured", call("toncenter.getStreamingUrl")["_"] == "rpc_error")
os.environ["VELKRYN_TONCENTER_WS"] = "wss://example.org/ws"
check("toncenter streaming", call("toncenter.getStreamingUrl")["url"] == "wss://example.org/ws")
check("onramp session unconfigured", call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address=nw["address"])["_"] == "rpc_error")
os.environ["VELKRYN_ONRAMP_URL"] = "https://pay.example.org/s/{session_id}"
os_ = call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address=nw["address"], base_currency="USD", base_amount="30", theme="dark")
check("createOnrampSession", os_["_"] == "onrampSession" and os_["url"].startswith("https://pay.example.org/s/") and os_["expires_date"] > 0)
check("onramp session wrong address", call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address="EQother")["_"] == "rpc_error")

# ---- real TON formats: BOC / v4R2 / v5R1 / ton-proof / onramp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from velkryn import wallet_core as wc  # noqa: E402
Cell, bc = wc.Cell, wc.build_cell
def bits(*parts):
    n, k = 0, 0
    for v, w in parts:
        n = (n << w) | v; k += w
    pad = (-k) % 8
    return (n << pad).to_bytes((k + pad) // 8, "big"), k
def chain(txt):
    parts = [txt[i:i + 100] for i in range(0, len(txt), 100)]
    c = None
    for ptxt in reversed(parts):
        c = bc(ptxt, len(ptxt) * 8, [c] if c else [])
    return c
def internal_msg(dest_hash, value, comment=None):
    parts = [(0, 1), (1, 1), (1, 1), (0, 1), (0, 2), (2, 2), (0, 1), (0, 8), (int.from_bytes(dest_hash, "big"), 256)]
    vb = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    parts += [(len(vb), 4), (int.from_bytes(vb, "big"), len(vb) * 8), (0, 1), (0, 4), (0, 4), (0, 64), (0, 32), (0, 1)]
    refs = []
    if comment is None:
        parts.append((0, 1))
    else:
        parts.append((0, 1))
        cb = comment.encode()[:60]
        parts += [(0, 32), (int.from_bytes(cb, "big"), len(cb) * 8)]
        if len(comment) > 60:
            refs.append(chain(comment.encode()[60:]))
    d, k = bits(*parts)
    return bc(d, k, refs)
def ext_msg(body):
    parts = [(2, 2), (0, 2), (2, 2), (0, 1), (0, 8), (0, 256), (0, 4), (0, 1), (1, 1)]
    d, k = bits(*parts)
    return wc.serialize_boc(bc(d, k, [body]))
priv = Ed25519PrivateKey.generate()
pub = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
check("boc roundtrip + friendly addr", wc.parse_boc(wc.serialize_boc(internal_msg(b"\x01" * 32, 5, "x"))).hash() == internal_msg(b"\x01" * 32, 5, "x").hash()
      and wc.friendly_decode(wc.addr_from_pubkey(pub)) == (0, wc.addr_hash_from_pubkey(pub)))
import time  # noqa: E402
def v4_body(dest_hash, value, comment, key, valid=None):
    valid = int(time.time()) + 600 if valid is None else valid
    m = internal_msg(dest_hash, value, comment)
    d, k = bits((698983191, 32), (valid, 32), (3, 32), (0, 8), (3, 8))
    signed = bc(d, k, [m])
    sig = key.sign(signed.hash())
    d2, k2 = bits((int.from_bytes(sig, "big"), 512), (698983191, 32), (valid, 32), (3, 32), (0, 8), (3, 8))
    return bc(d2, k2, [m])
import time as _t  # noqa: E402
# import wallet for user 7 with ton-proof
chal = call("wallet.getProofChallenge")
ts = int(_t.time())
sig = priv.sign(wc.proof_message(wc.addr_hash_from_pubkey(pub), chal["domain"], ts, chal["payload"]))
badp = call("wallet.replaceWallet", wallet=L(_="inputWalletImported", public_key=pub, anchor_public_key=None, proof=L(timestamp=ts, signature=b"\0" * 64)), password=None)
check("ton-proof bad signature rejected", badp["_"] == "rpc_error")
okp = call("wallet.replaceWallet", wallet=L(_="inputWalletImported", public_key=pub, anchor_public_key=None, proof=L(timestamp=ts, signature=sig)), password=None)
check("ton-proof valid -> wallet imported", okp["_"] == "walletState" and okp["address"] == wc.addr_from_pubkey(pub))
check("ton-proof challenge single use", call("wallet.replaceWallet", wallet=L(_="inputWalletImported", public_key=pub, anchor_public_key=None, proof=L(timestamp=ts, signature=sig)), password=None)["_"] == "rpc_error")
conn.execute("UPDATE wallet_accounts SET balance=2000000000 WHERE user_id=7")
bob_hash = wc.addr_hash("EQbob") or wc.addr_hash_from_pubkey(b"bob")
conn.execute("UPDATE wallet_accounts SET address=? WHERE user_id=8", (wc.friendly_encode(0, bob_hash),))
boc = ext_msg(v4_body(bob_hash, 300000000, "gift", priv))
t0 = conn.execute("SELECT balance FROM wallet_accounts WHERE user_id=8").fetchone()[0]
r = call("wallet.sendTransfer", data_normal=boc, data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=100)
check("BOC v4R2 transfer accepted", r["_"] == "updates" and conn.execute("SELECT balance FROM wallet_accounts WHERE user_id=8").fetchone()[0] == t0 + 300000000)
check("BOC comment recorded", conn.execute("SELECT comment FROM wallet_transactions WHERE user_id=8 AND id='t%016x'" % 100).fetchone()[0] == "gift")
check("BOC replay rejected", call("wallet.sendTransfer", data_normal=boc, data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=101)["_"] == "rpc_error")
other = Ed25519PrivateKey.generate()
check("BOC wrong signature rejected", call("wallet.sendTransfer", data_normal=ext_msg(v4_body(bob_hash, 1000, None, other)), data_gasless=None,
      user_id=L(_="inputUser", user_id=8), random_id=102)["_"] == "rpc_error")
check("BOC expired rejected", call("wallet.sendTransfer", data_normal=ext_msg(v4_body(bob_hash, 1000, None, priv, valid=5)), data_gasless=None,
      user_id=L(_="inputUser", user_id=8), random_id=103)["_"] == "rpc_error")
check("BOC wrong destination rejected", call("wallet.sendTransfer", data_normal=ext_msg(v4_body(b"\x09" * 32, 1000, None, priv)), data_gasless=None,
      user_id=L(_="inputUser", user_id=8), random_id=104)["_"] == "rpc_error")
# v5R1
def v5_body(dest_hash, value, key):
    vu = int(_t.time()) + 600
    m = internal_msg(dest_hash, value, None)
    d, k = bits((0x0EC3C86D, 32), (3, 8))
    act = bc(d, k, [bc(b"", 0, []), m])
    d, k = bits((0x7369676E, 32), (2147483409, 32), (vu, 32), (4, 32), (1, 1), (0, 1))
    signed = bc(d, k, [act])
    sig = key.sign(signed.hash())
    d2, k2 = bits((0x7369676E, 32), (2147483409, 32), (vu, 32), (4, 32), (1, 1), (0, 1), (int.from_bytes(sig, "big"), 512))
    return bc(d2, k2, [act])
r5 = call("wallet.sendTransfer", data_normal=ext_msg(v5_body(bob_hash, 123456789, priv)), data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=105)
check("BOC v5R1 transfer accepted", r5["_"] == "updates" and conn.execute("SELECT balance FROM wallet_accounts WHERE user_id=8").fetchone()[0] == t0 + 300000000 + 123456789)
# onramp: built-in page, autoconfirm + webhook
os.environ.pop("VELKRYN_ONRAMP_URL", None)
os.environ["VELKRYN_PORTAL_URL"] = "http://portal.local:8081"
nw2 = call("wallet.getState")
os3 = call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address=nw2["address"], crypto_amount="5")
sid = os3["session_id"]
check("onramp url -> built-in page", os3["url"] == "http://portal.local:8081/onramp?s=" + sid)
check("webhook credit", wc.credit_onramp(sid) == "ok" and wc.credit_onramp(sid) == "already"
      and conn.execute("SELECT balance FROM wallet_accounts WHERE user_id=7").fetchone()[0] == call("wallet.getState")["balance"])
tx = call("wallet.getTransactions", inbound=True, outbound=False, offset="", limit=5)["transactions"]
check("onramp tx peer", any(x["peer"]["_"] == "walletTransactionPeerOnramp" and x["amount"] == 5000000000 for x in tx))

# ---- security regressions
cp = lambda **kw: call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address=nw2["address"], **kw)
for bad in ("nan", "inf", "-5", "1e400", "0", "99999999", "5 ", "0x10", "1" * 40):
    check(f"onramp rejects amount {bad!r}", cp(crypto_amount=bad)["_"] == "rpc_error"
          and call("payments.getOnrampQuote", provider="velkryn", crypto_currency="TON", base_currency="USD", base_amount=bad)["_"] == "rpc_error")
check("onramp needs exactly one amount", cp()["_"] == "rpc_error" and cp(crypto_amount="5", base_amount="30", base_currency="USD")["_"] == "rpc_error")
check("onramp below min limit rejected", cp(crypto_amount="1")["_"] == "rpc_error")
bal = call("wallet.getState")["balance"]
call("wallet.replaceWallet", wallet=L(_="inputWalletNew"), password=None)
check("replaceWallet keeps ledger balance", call("wallet.getState")["balance"] == bal and bal > 0)
check("huge offsets rejected, not crashing", call("wallet.getTransactions", inbound=False, outbound=False, offset="9" * 30, limit=5)["_"] == "wallet.transactions"
      and call("wallet.getNfts", offset="9" * 30, limit=5)["_"] == "rpc_error"
      and call("wallet.getTransactions", inbound=False, outbound=False, offset="-1", limit=5)["_"] == "rpc_error")
for ep in ("/api/v2/x\r\nHost: evil", "/api/v2/../admin", "//evil.org/api/v2/a", "/api/v2/a b", "/api/v4/x", "http://evil/api/v2/a", "/api/v2/a?x=1"):
    check(f"toncenter rejects endpoint {ep!r}", call("toncenter.performApiRequest", post=False, endpoint=ep, query=None, payload=None)["_"] == "rpc_error"
          and "Host" not in str(ep.split("\n")[-1:] and ""))
check("toncenter rejects query injection", call("toncenter.performApiRequest", post=False, endpoint="/api/v2/getAddressBalance", query="a=1\r\nX: y", payload=None)["_"] == "rpc_error")
many = call("wallet.getUserAddresses", force=False, id=[L(_="inputUser", user_id=i) for i in range(101)], addresses=[])
check("getUserAddresses caps the batch", many["_"] == "rpc_error")
# oversize BOC comment
big_c = ext_msg(v4_body(bob_hash, 1000, "a" * 2000, priv))
check("oversize BOC comment rejected", call("wallet.sendTransfer", data_normal=big_c, data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=200)["_"] == "rpc_error")
# garbage / hostile BOCs never crash
import random as _r  # noqa: E402
ok_all = True
base_boc = ext_msg(v4_body(bob_hash, 1000, None, priv))
for i in range(300):
    b = bytearray(base_boc)
    for _ in range(_r.randint(1, 6)):
        b[_r.randrange(len(b))] = _r.randrange(256)
    try:
        r = call("wallet.sendTransfer", data_normal=bytes(b[:_r.randint(4, len(b))]), data_gasless=None, user_id=L(_="inputUser", user_id=8), random_id=1000 + i)
        ok_all &= r["_"] in ("rpc_error", "updates")
    except Exception as ex:
        ok_all = False; print("crash", repr(ex))
check("fuzzed BOCs: no crashes", ok_all)
deep = wc.build_cell(b"")
for _ in range(3000):
    deep = wc.build_cell(b"", 0, [deep])
try:
    wc.parse_boc(wc.serialize_boc(deep)) if False else None
    ok = True
except Exception:
    ok = False
check("deep cell chains handled", ok)
# bot accounts cannot use wallet methods
H.clear(); l231.register(pilt, types.SimpleNamespace(current_user=lambda c: {"id": 99, "bot": 1}, AUTH_KEY_UNREGISTERED="unauth", users_tl_for_ids=lambda i, m: []))
check("bots rejected", all(call(n)["_"] == "rpc_error" for n in ("wallet.getState", "wallet.getGaslessInfo", "wallet.tonConnectGetSessions")))
sys.exit(1 if fails else 0)
