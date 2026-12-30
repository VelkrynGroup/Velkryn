"""Smoke test: new_session_created is sent once per unseen session_id (per auth key), before the request runs.

Run with:  DISABLE_HR=1 python3 tools/run_tests.py new_session
"""
import asyncio, os, sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_DEDUP_MSGID"] = "0"
import velkryn.server as server_mod

ok = fail = 0
def check(name, cond):
    global ok, fail
    print(("   [OK  ] " if cond else "   [FAIL] ") + name)
    ok += bool(cond); fail += (not cond)


async def run():
    srv = server_mod.Server.__new__(server_mod.Server)
    srv.sessions, srv.key_layers, srv.default_layer = {}, {}, 0
    srv.dedup_enabled = lambda: False
    srv.layer_for_key = lambda k: 1
    srv.remember_layer = lambda *a: None
    srv.salt_for = lambda *a, **k: 777
    async def reg(c): pass
    srv.register_client = reg
    cl = server_mod.Client.__new__(server_mod.Client)
    cl.server, cl.layer = srv, 1
    cl.auth_data = SimpleNamespace(auth_key_id=5)
    sent = []
    async def send(obj, sid, originating_request=None): sent.append((obj, sid))
    async def propagate(*a, **k): return None
    cl.send, cl.propagate = send, propagate
    cl._layer_hint = lambda o: 0
    cl.track_incoming = lambda m: []
    cl.update_incoming_content_related_msgs = lambda *a: 0
    cl.mark_processed = lambda t: None
    msg = lambda mid: SimpleNamespace(message_id=mid, seq_no=1, obj=SimpleNamespace(_="ping"))
    await cl.handle_encrypted_message(msg(100), 42)
    check("first message of a session -> new_session_created", len(sent) == 1 and sent[0][0]._ == "new_session_created")
    o = sent[0][0]
    check("fields: first_msg_id/unique_id/salt", (o.first_msg_id, o.unique_id, o.server_salt) == (100, 42, 777))
    await cl.handle_encrypted_message(msg(104), 42)
    check("same session again -> nothing", len(sent) == 1)
    await cl.handle_encrypted_message(msg(108), 43)
    check("another session -> one more", len(sent) == 2)

asyncio.run(run())
print(f"{ok} ok, {fail} fail")
sys.exit(1 if fail else 0)
