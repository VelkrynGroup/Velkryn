"""Smoke test: request lane release, push ordering/grace, same-session push exclusion, cheap logging.

Run with:  DISABLE_HR=1 python3 tools/run_tests.py perf_lane
"""
import asyncio, os, sys, tempfile, time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_perf_lane_smoke.sqlite3"
for suf in ("", "-wal", "-shm"):
    p = Path(str(db.DB_PATH) + suf)
    if p.exists():
        p.unlink()
import velkryn.server as server_mod
from velkryn.utils.lane import wait_external

ok = fail = 0
def check(name, cond):
    global ok, fail
    print(("   [OK  ] " if cond else "   [FAIL] ") + name)
    ok += bool(cond); fail += (not cond)


class Conn:
    def __init__(self, server, key, delay=0.0):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.got, self.delay = [], delay
    async def send(self, payload, session_id=0):
        if self.delay:
            await asyncio.sleep(self.delay)
        self.got.append(payload)


async def run():
    srv = server_mod.Server.__new__(server_mod.Server)
    srv.clients, srv._push_tasks = {}, set()
    srv.PUSH_GRACE = 0.5
    db.init_db()
    u = db.create_user(phone="+10000000001", first_name="A", last_name="")
    db.bind_session("1", u["id"])
    main, sibling = Conn(srv, 1), Conn(srv, 1)
    srv.clients["1"] = {main, sibling}

    # 1. requester excluded -> its sibling socket (same auth key) is excluded too by default
    await srv.push_to_users({u["id"]}, SimpleNamespace(_="updateShort"), exclude_client=main)
    check("sibling socket of the requester gets no unsolicited push", not sibling.got and not main.got)
    await srv.push_to_users({u["id"]}, SimpleNamespace(_="updateShort"), exclude_client=main, exclude_same_session=False)
    check("exclude_same_session=False still reaches the sibling", len(sibling.got) == 1)
    sibling.got.clear()
    await srv.push_to_users({u["id"]}, SimpleNamespace(_="updateShort"))
    check("no exclude_client -> everybody", len(sibling.got) == 1 and len(main.got) == 1)

    # 2. order per connection is kept, even if the first send is slower
    slow = Conn(srv, 1, delay=0.05)
    srv.clients["1"] = {slow}
    for i in range(3):
        await srv.push_to_users({u["id"]}, SimpleNamespace(_="u%d" % i))
    await asyncio.sleep(0.3)
    check("pushes to one connection keep their order", [p._ for p in slow.got] == ["u0", "u1", "u2"])

    # 3. a wedged socket delays the pusher by PUSH_GRACE at most (was 5 s)
    wedged = Conn(srv, 1, delay=3)
    srv.clients["1"] = {wedged}
    t = time.perf_counter()
    await srv.push_to_users({u["id"]}, SimpleNamespace(_="x"))
    dt = time.perf_counter() - t
    check("wedged socket does not stall the pusher (%.2fs)" % dt, dt < 1.5)
    for tk in list(srv._push_tasks):
        tk.cancel()

    # 4. lane release: a handler waiting for a bot does not block the next request
    cl = server_mod.Client.__new__(server_mod.Client)
    cl._detached = set()
    order = []
    fut = asyncio.get_running_loop().create_future()
    async def handle(core, sid):
        if core == "slow":
            order.append("slow-start")
            await wait_external(fut, 5)
            order.append("slow-end")
        else:
            order.append(core)
    cl.handle_encrypted_message = handle
    t = time.perf_counter()
    await cl._dispatch("slow", 1)
    check("dispatch returns as soon as the handler waits for the bot (%.2fs)" % (time.perf_counter() - t),
          time.perf_counter() - t < 1 and order == ["slow-start"])
    await cl._dispatch("next", 1)
    check("next request served while the bot is still thinking", order == ["slow-start", "next"])
    fut.set_result(1)
    await asyncio.sleep(0.05)
    check("detached handler finishes when the bot answers", order[-1] == "slow-end" and not cl._detached)

    # 5. a normal handler stays inline (exceptions propagate exactly as before)
    async def boom(core, sid):
        raise ValueError("x")
    cl.handle_encrypted_message = boom
    try:
        await cl._dispatch("a", 1); raised = False
    except ValueError:
        raised = True
    check("inline handler errors propagate", raised)

    print(f"   {ok}/{ok + fail} passed")
    sys.exit(1 if fail else 0)

asyncio.run(run())
