"""Regression tests for the hardening pass:  DISABLE_HR=1 python3 tools/tests/test_hardening_smoke.py

* link_preview: the address that was validated is the address that is connected to (no DNS rebinding), IPv4-mapped / NAT64
  forms of private addresses are refused;
* Server: per-address connection cap, handshake rate limit (loopback exempt);
* upload: a file_id belongs to the account that wrote its first part, and an account has a bounded number of open uploads;
* handshake: the integrity checks are real exceptions, not ``assert`` (the file must not contain a handshake assert)."""
from ah_shim import fix as _ah_fix
import asyncio, os, re, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_hardening_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.methods.messages.link_preview as lp
import velkryn.methods.db.upload_db as udb
from velkryn.server import Server

ok = []


def check(name, cond):
    ok.append(bool(cond))
    print(("ok   " if cond else "FAIL ") + name, flush=True)


# ---------------------------------------------------------------- link_preview
check("public v4 allowed", lp._ip_is_public("8.8.8.8"))
check("loopback / private / link-local refused", not any(lp._ip_is_public(a) for a in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1")))
check("IPv4-mapped loopback refused", not lp._ip_is_public("::ffff:127.0.0.1") and not lp._ip_is_public("::ffff:10.1.2.3"))
check("NAT64-embedded loopback refused", not lp._ip_is_public("64:ff9b::7f00:1"))
check("garbage refused", not lp._ip_is_public("not-an-ip"))

seen_hosts = []


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        seen_hosts.append(self.headers.get("Host"))
        body = b"<html><head><title>T</title><meta property='og:description' content='D'></head></html>"
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_port
url = f"http://rebind.invalid:{port}/page"

# 1) a name that resolves to loopback is refused by the real policy
lp._resolve = lambda host, p: ["127.0.0.1"]
check("name -> loopback: blocked", lp._get(url, time.monotonic() + 5) is None)

# 2) with the policy relaxed for the test server, the connection goes to the PINNED address (the name never resolves
#    through DNS: ".invalid" cannot) and keeps the original Host header
real_public = lp._public_host
lp._public_host = lambda host: host == "127.0.0.1"
got = lp._get(url, time.monotonic() + 5)
check("connects to the validated address, not a second lookup", got is not None and got[0] == 200)
check("Host header keeps the original name", seen_hosts and seen_hosts[-1] == f"rebind.invalid:{port}")

# 3) if ANY resolved address is private the whole name is refused (answer set mixes public and private)
lp._resolve = lambda host, p: ["127.0.0.1", "127.0.0.2"]
check("one private address among several: blocked", lp._get(url, time.monotonic() + 5) is None)
lp._public_host = real_public
srv.shutdown()

# ---------------------------------------------------------------- Server limits
s = Server.__new__(Server)
s._conns_per_ip = {}
s._handshake_hits = {}
os.environ["VELKRYN_MAX_CONN_PER_IP"] = "3"
check("3 connections from one address fit", all(s._conn_acquire("203.0.113.7") for _ in range(3)))
check("the 4th is refused", not s._conn_acquire("203.0.113.7"))
check("another address is independent", s._conn_acquire("203.0.113.8"))
s._conn_release("203.0.113.7")
check("a released slot can be reused", s._conn_acquire("203.0.113.7"))
check("loopback is exempt", all(s._conn_acquire("127.0.0.1") for _ in range(10)))
os.environ["VELKRYN_HANDSHAKES_PER_IP_HOUR"] = "5"
check("handshake limit: 5 allowed", all(s.handshake_allowed("198.51.100.1") for _ in range(5)))
check("handshake limit: 6th refused", not s.handshake_allowed("198.51.100.1"))
check("handshake limit: loopback exempt", all(s.handshake_allowed("127.0.0.1") for _ in range(50)))

# ---------------------------------------------------------------- upload ownership
db.init_db()
check("owner writes its own part", udb.save_part(111, 0, b"a" * 1024, 0, big=False, owner_id=1))
check("another account cannot overwrite it", not udb.save_part(111, 0, b"evil", 0, big=False, owner_id=2))
check("another account cannot append to it", not udb.save_part(111, 1, b"evil", 0, big=False, owner_id=2))
check("the owner can continue", udb.save_part(111, 1, b"b" * 1024, 0, big=False, owner_id=1))
data = db.get_conn().execute("SELECT data FROM file_parts WHERE file_id=111 AND part=0").fetchone()["data"]
check("the data was not replaced", bytes(data) == b"a" * 1024)
os.environ["VELKRYN_MAX_PENDING_UPLOADS"] = "3"
check("up to the cap", all(udb.save_part(200 + i, 0, b"x", 0, big=False, owner_id=9) for i in range(3)))
check("beyond the cap: refused", not udb.save_part(300, 0, b"x", 0, big=False, owner_id=9))
check("parts of an open upload still accepted at the cap", udb.save_part(200, 1, b"x", 0, big=False, owner_id=9))
check("big upload: contradicting total_parts still refused", udb.save_part(400, 0, b"x" * 1024, 4, big=True, owner_id=5)
      and not udb.save_part(400, 1, b"x" * 1024, 5, big=True, owner_id=5))

# ---------------------------------------------------------------- no handshake asserts
src = (ROOT / "velkryn" / "server.py").read_text(encoding="utf8")
hs = src[src.index("async def handle_unencrypted_message"):src.index("async def handle_encrypted_message")]
check("handshake code has no `assert` statements", re.search(r"^\s*assert\b", hs, re.M) is None)

print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
