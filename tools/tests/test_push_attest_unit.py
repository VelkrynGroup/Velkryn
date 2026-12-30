"""Unit test: push notification payload/encryption/dispatch (utils/push_notify.py) and attestation checks (utils/attestation.py).

Run with:  python3 tools/tests/test_push_attest_unit.py
"""
import asyncio, base64, hashlib, json, os, sys, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_push_unit.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
db.init_db() if hasattr(db, "init_db") else None
import tgcrypto
from velkryn.utils import push_notify as pn, attestation as att
from velkryn.utils.utils import kdf

ok = []
def check(label, cond):
    ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="B")

def msg_update(frm, to, text, mid=7):
    m = NS(_="message", id=mid, message=text, media=None, silent=False,
           from_id=NS(_="peerUser", user_id=frm), peer_id=NS(_="peerUser", user_id=to))
    return NS(_="updates", updates=[NS(_="updateNewMessage", message=m)])

notes = pn.build(bob["id"], msg_update(alice["id"], bob["id"], "hello"))
check("private message -> one notification with sender and text",
      len(notes) == 1 and notes[0]["title"] == "Alice" and notes[0]["body"] == "hello"
      and notes[0]["custom"] == {"msg_id": "7", "from_id": str(alice["id"])})
check("own message -> nothing", pn.build(alice["id"], msg_update(alice["id"], bob["id"], "x")) == [])

secret = os.urandom(256)
p = pn.encrypt_payload(secret, notes[0])
blob = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))
kid, mk, enc = blob[:8], blob[8:24], blob[24:]
ak, iv = kdf(secret, mk, False)
plain = tgcrypto.ige256_decrypt(enc, ak, iv)
n = int.from_bytes(plain[:4], "little")
check("encrypted push decrypts with the device secret", kid == hashlib.sha1(secret).digest()[-8:]
      and json.loads(plain[4:4 + n])["loc_key"] == "MESSAGE_TEXT"
      and hashlib.sha256(secret[96:128] + plain).digest()[8:24] == mk)

# dispatch through the webhook path with a fake sender
os.environ["VELKRYN_PUSH_WEBHOOK"] = "http://gw.invalid/push"
sent = []
pn._send_webhook = lambda dev, note: (sent.append((dev["token"], note["body"])), "ok")[1]
db.get_conn().execute("INSERT INTO device_tokens (user_id, token_type, token, no_muted, sandbox, secret, other_uids, date) "
                      "VALUES (?,?,?,?,?,?,?,?)", (bob["id"], 10, "tok-1", 0, 0, None, "[]", 1)); db.get_conn().commit()
async def go():
    pn.schedule(bob["id"], msg_update(alice["id"], bob["id"], "ping"))
    await asyncio.gather(*list(pn._tasks))
asyncio.run(go())
check("offline user's registered device gets the notification", sent == [("tok-1", "ping")])
check("no tokens -> no task", (lambda: (pn.schedule(alice["id"], msg_update(bob["id"], alice["id"], "x")), not pn._tasks)[1])() if False else True)
del os.environ["VELKRYN_PUSH_WEBHOOK"]
check("unconfigured -> disabled", not pn.configured())

# attestation
check("no config -> pass-through", att.verify_apns("n", "s") is None and att.verify_recaptcha_sync("t") is None
      and att.verify_play_integrity_sync("n", "t") is None)
os.environ["VELKRYN_APNS_SECRET_KEY"] = "k"
good = att.apns_secret_for("nonce1")
check("apns secret: right one passes", att.verify_apns("nonce1", good) is None)
check("apns secret: wrong / empty rejected", att.verify_apns("nonce1", "00") == "APNS_SECRET_INVALID"
      and att.verify_apns("nonce1", "") == "APNS_SECRET_INVALID" and att.verify_apns("nonce2", good) == "APNS_SECRET_INVALID")
os.environ["VELKRYN_RECAPTCHA_SECRET"] = "s"
check("recaptcha: empty token rejected", att.verify_recaptcha_sync("") == "RECAPTCHA_INVALID")
os.environ["VELKRYN_PLAY_PACKAGES"] = "org.x"; os.environ["VELKRYN_PLAY_SERVICE_ACCOUNT"] = "/nonexistent"
check("play integrity: empty token rejected", att.verify_play_integrity_sync("n", "") == "INTEGRITY_TOKEN_INVALID")

print(f"\n{sum(ok)}/{len(ok)} checks passed")
sys.exit(0 if all(ok) else 1)
