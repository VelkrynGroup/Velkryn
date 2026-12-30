"""System bots answer commands:  DISABLE_HR=1 python3 tools/tests/test_system_bots_smoke.py

Typed command, /start via messages.startBot, reply carries a real pts and is journaled for getDifference."""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile, time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_GEO_NETS"] = "203.0.113.0/24=DE,10.0.0.0/8=RU"
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "system_bots_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.db.contacts_db as kdb
import velkryn.methods.db.sticker_db as sdb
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
    def __init__(self, server, key, ip="127.0.0.1"):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = (ip, 1234)
        self.got = []
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): self.got.append(payload)
    def inner(self, kind):
        return [p.update for p in self.got if getattr(p, "_", "") == "updateShort" and p.update._ == kind]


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
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    db.bind_session("1", alice["id"])
    ca = Conn(pilt, 1); pilt.clients.setdefault("1", set()).add(ca)
    bf = db.get_user(93372553)
    peer = {"_": "inputPeerUser", "user_id": bf["id"], "access_hash": bf["access_hash"]}
    def replies():
        return [dict(x) for x in db.get_conn().execute(
            "SELECT id, text FROM messages WHERE from_user_id=? AND to_user_id=? ORDER BY id", (bf["id"], alice["id"]))]
    r = await call(ca, "messages.sendMessage", peer=peer, message="/help", random_id=11)
    check("sendMessage /help accepted", getattr(r, "_", "") == "updateShortSentMessage")
    await asyncio.sleep(0.8)
    check("BotFather answered /help", len(replies()) == 1 and "/newbot" in replies()[0]["text"])
    pushed = [u for p in ca.got if getattr(p, "_", "") == "updates" for u in p.updates if u._ == "updateNewMessage"]
    check("reply pushed with a real pts (not 0)", bool(pushed) and all(u.pts > 0 for u in pushed))
    ev = db.get_conn().execute("SELECT message_id FROM user_pts_events WHERE user_id=? AND message_id=?",
                               (alice["id"], replies()[0]["id"])).fetchone()
    check("reply journaled for getDifference", ev is not None)
    r = await call(ca, "messages.startBot", bot={"_": "inputUser", "user_id": bf["id"], "access_hash": bf["access_hash"]},
                   peer=peer, random_id=12, start_param="")
    check("startBot returns updates (not 'Not implemented')", getattr(r, "_", "") == "updates")
    await asyncio.sleep(0.8)
    check("BotFather answered /start", len(replies()) == 2)
    tg = db.get_user(777000)
    r = await call(ca, "messages.sendMessage", peer={"_": "inputPeerUser", "user_id": tg["id"], "access_hash": tg["access_hash"]},
                   message="hi", random_id=13)
    check("writing to 'Telegram' is forbidden", getattr(r, "error_message", "") == "CHAT_WRITE_FORBIDDEN")
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
