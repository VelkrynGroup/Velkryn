"""api_id / api_hash registry: DISABLE_HR=1 python3 tools/tests/test_api_apps_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, subprocess, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ.setdefault("VELKRYN_SENDCODE_PER_PHONE", "1000")   # this test sends many codes to one number
os.environ.pop("VELKRYN_API_CHECK", None)
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "api_apps_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.db.api_apps_db as apps
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o


class Conn:
    def __init__(self, server, key):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 1)
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): pass


class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = None
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        return TL.from_dict(res) if isinstance(res, dict) else res
    def err_of(r): return r.error_message if getattr(r, "_", "") == "rpc_error" else None
    send = lambda c, i, h: call(c, "auth.sendCode", phone_number="+10000000051", api_id=i, api_hash=h,
                                settings={"_": "codeSettings"})

    owner = db.create_user(phone="+10000000050", first_name="Dev", last_name="")
    app = apps.create_app(owner["id"], "My client", "mycli", platform="android")
    check("create_app: 8-digit api_id, 32-hex api_hash", 10_000_000 <= app["api_id"] <= 99_999_999 and len(app["api_hash"]) == 32)
    anon = [Conn(pilt, 200 + i) for i in range(6)]

    check("default mode is warn", apps.get_mode() == "warn")
    check("warn: unknown app still gets a code", (await send(anon[0], 123, "x"))._ == "auth.sentCode")
    apps.set_mode("strict")
    check("strict: good credentials", (await send(anon[1], app["api_id"], app["api_hash"]))._ == "auth.sentCode")
    check("strict: wrong hash", err_of(await send(anon[2], app["api_id"], "0" * 32)) == "API_ID_INVALID")
    check("strict: unknown api_id", err_of(await send(anon[2], 123, "x")) == "API_ID_INVALID")
    check("strict: api_id 0", err_of(await send(anon[2], 0, "")) == "API_ID_INVALID")
    check("strict: trusted official id needs no hash", (await send(anon[3], 2040, "whatever"))._ == "auth.sentCode")
    apps.set_trusted(777, True)
    check("strict: custom trusted id", (await send(anon[3], 777, ""))._ == "auth.sentCode")
    apps.set_trusted(777, False)
    check("strict: untrusted again", err_of(await send(anon[3], 777, "")) == "API_ID_INVALID")
    check("uses counted", apps.get_app(app["api_id"])["uses"] == 1)
    apps.update_app(app["api_id"], banned=1)
    check("banned app", err_of(await send(anon[2], app["api_id"], app["api_hash"])) == "API_ID_PUBLISHED_FLOOD")
    apps.update_app(app["api_id"], banned=0)
    old = app["api_hash"]; new = apps.reset_hash(app["api_id"])
    check("reset-hash: old hash dead, new one works", err_of(await send(anon[2], app["api_id"], old)) == "API_ID_INVALID"
          and (await send(anon[2], app["api_id"], new))._ == "auth.sentCode")

    # the other credential-taking methods
    check("exportLoginToken bad", err_of(await call(anon[4], "auth.exportLoginToken", api_id=5, api_hash="x", except_ids=[])) == "API_ID_INVALID")
    check("exportLoginToken good", (await call(anon[4], "auth.exportLoginToken", api_id=app["api_id"], api_hash=new, except_ids=[]))._ == "auth.loginToken")
    check("importBotAuthorization bad", err_of(await call(anon[5], "auth.importBotAuthorization", flags=0, api_id=5, api_hash="x", bot_auth_token="1:a")) == "API_ID_INVALID")
    check("importBotAuthorization good creds reach the token check", err_of(await call(anon[5], "auth.importBotAuthorization", flags=0, api_id=app["api_id"], api_hash=new, bot_auth_token="1:a")) == "ACCESS_TOKEN_INVALID")
    check("importWebTokenAuthorization bad", err_of(await call(anon[5], "auth.importWebTokenAuthorization", api_id=5, api_hash="x", web_auth_token="t")) == "API_ID_INVALID")
    check("initPasskeyLogin bad", err_of(await call(anon[5], "auth.initPasskeyLogin", api_id=5, api_hash="x")) == "API_ID_INVALID")

    # off / env override
    apps.set_mode("off")
    check("off: anything goes", (await send(anon[2], 5, "x"))._ == "auth.sentCode")
    os.environ["VELKRYN_API_CHECK"] = "strict"
    check("env VELKRYN_API_CHECK overrides the stored mode", err_of(await send(anon[2], 5, "x")) == "API_ID_INVALID")
    os.environ.pop("VELKRYN_API_CHECK")
    apps.set_mode("warn")

    # CLI against a copy of this database
    db.get_conn().commit()
    cli_db = str(db.DB_PATH) + ".cli"
    if os.path.exists(cli_db): os.remove(cli_db)
    db.get_conn().execute("VACUUM INTO ?", (cli_db,))      # WAL-safe copy
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / "tools" / "stubs"), os.environ.get("PYTHONPATH", "")]) if not __import__("importlib.util").util.find_spec("loguru") else os.environ.get("PYTHONPATH", ""))
    def cli(*args):
        r = subprocess.run([sys.executable, "tools/api_admin.py", "--db", cli_db, *args], capture_output=True, text=True, env=env)
        return r.returncode, r.stdout + r.stderr
    rc, out = cli("create", "Tool app", "--short", "tool", "--owner", str(owner["id"]), "--api-id", "4242")
    check("CLI create", rc == 0 and "api_id:   4242" in out and "api_hash: " in out)
    rc, out = cli("create", "Dup", "--api-id", "4242")
    check("CLI create duplicate id refused", rc != 0 and "already exists" in out)
    rc, out = cli("create", "Bad owner", "--owner", "nobody")
    check("CLI unknown owner refused", rc != 0)
    check("CLI list", "4242" in cli("list")[1] and "mode: warn" in cli("list")[1])
    rc, out = cli("mode", "strict"); check("CLI mode", "mode: strict" in out)
    check("CLI ban", "banned" in cli("ban", "4242")[1] and "BANNED" in cli("list")[1])
    check("CLI delete needs --yes", cli("delete", "4242")[0] != 0 and cli("delete", "4242", "--yes")[0] == 0)
    check("CLI show unknown", cli("show", "999")[0] != 0)
    check("CLI usage", cli("usage")[0] == 0)
    os.remove(cli_db)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)

asyncio.run(run())
