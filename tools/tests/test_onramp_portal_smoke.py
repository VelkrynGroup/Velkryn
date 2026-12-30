"""Onramp payment page + provider webhook of the web portal. Run: python3 tools/run_tests.py onramp_portal"""
import asyncio, hashlib, hmac, os, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db  # noqa: E402
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_onramp_portal_test.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
import types  # noqa: E402
import velkryn.methods.messages.layer231 as l231  # noqa: E402
from velkryn.web import portal  # noqa: E402
portal.init_tables()
fails = []
def check(n, ok):
    print(f"[{'OK  ' if ok else 'FAIL'}] {n}")
    if not ok: fails.append(n)
H = {}
l231.register(types.SimpleNamespace(on_message=lambda n: (lambda f: H.setdefault(n, f) or f)),
              types.SimpleNamespace(current_user=lambda c: {"id": 7}, AUTH_KEY_UNREGISTERED="u", users_tl_for_ids=lambda i, m: []))
call = lambda n, **kw: asyncio.run(H[n](None, types.SimpleNamespace(obj=types.SimpleNamespace(**kw)), 0))
os.environ["VELKRYN_ONRAMP"] = "1"; os.environ["VELKRYN_PORTAL_URL"] = "http://p.local"
st = call("wallet.replaceWallet", wallet=types.SimpleNamespace(_="inputWalletNew"), password=None)
s = call("payments.createOnrampSession", provider="velkryn", crypto_currency="TON", address=st["address"], base_currency="USD", base_amount="30")
sid = s["session_id"]
def req(method, path, query=None, form=None, headers=None):
    r = portal.Request(method, path, query or {}, headers or {}, b"", "1.2.3.4")
    r.form = form or {}
    return r
r = asyncio.run(portal.dispatch(req("GET", "/onramp", {"s": sid})))
check("page renders", r.status == 200 and b"Top up" in r.body and st["address"].encode() in r.body)
check("unknown session 404", asyncio.run(portal.dispatch(req("GET", "/onramp", {"s": "0" * 32}))).status == 404)
os.environ.pop("VELKRYN_ONRAMP_SECRET", None)
check("webhook without secret forbidden", asyncio.run(portal.dispatch(req("POST", "/onramp/webhook", form={"session_id": sid, "status": "paid", "sig": "x"}))).status == 403)
os.environ["VELKRYN_ONRAMP_SECRET"] = "sec"
check("webhook bad sig", asyncio.run(portal.dispatch(req("POST", "/onramp/webhook", form={"session_id": sid, "status": "paid", "sig": "x"}))).status == 403)
sig = hmac.new(b"sec", f"{sid}:paid".encode(), "sha256").hexdigest()
w = asyncio.run(portal.dispatch(req("POST", "/onramp/webhook", form={"session_id": sid, "status": "paid", "sig": sig})))
check("webhook credits", w.status == 200 and b'"ok"' in w.body and call("wallet.getState")["balance"] == int(round(30 * 0.98 / 3.0 * 1e9)))
w2 = asyncio.run(portal.dispatch(req("POST", "/onramp/webhook", form={"session_id": sid, "status": "paid", "sig": sig})))
check("webhook idempotent", b"already" in w2.body and call("wallet.getState")["balance"] == int(round(30 * 0.98 / 3.0 * 1e9)))
r = req("POST", "/onramp/pay", form={"s": sid})
check("pay form needs csrf", asyncio.run(portal.dispatch(r)).status == 403)
sys.exit(1 if fails else 0)
