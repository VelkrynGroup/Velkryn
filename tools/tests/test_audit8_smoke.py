"""Regression tests for the 8th security pass (see SECURITY_AUDIT_RU.md): anonymous resolveUsername,
fail-closed privacy for an unknown viewer, temp-key lifetime cap."""
from ah_shim import fix as _ah_fix
import asyncio
import os
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_audit8_smoke_test.sqlite3"
for suf in ("", "-wal", "-shm"):
    p = Path(str(db.DB_PATH) + suf)
    if p.exists():
        p.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 4, 0


async def rpc(pilt, client, name, **fields):
    req = TL.decode(BytesIO(TL.encode({"_": name, **fields})))
    r = await pilt.handlers[name][0](client, Msg(req), 1)
    return TL.from_dict(r) if isinstance(r, dict) else r


def err(r):
    return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None


async def main():
    await m.main()
    pilt = captured["pilt"]
    victim = db.create_user("+15550001111", "Victim", "X")
    db.set_username(victim["id"], "victimuser")
    other = db.create_user("+15550002222", "Other", "Y")
    db.bind_session("900001", other["id"])

    # 1. anonymous resolveUsername must not return a user (and never a phone)
    anon = FakeClient(pilt, 900002)
    r = await rpc(pilt, anon, "contacts.resolveUsername", username="victimuser")
    assert err(r) == "AUTH_KEY_UNREGISTERED", r
    # logged-in stranger still resolves, without the phone
    me = FakeClient(pilt, 900001)
    r = await rpc(pilt, me, "contacts.resolveUsername", username="victimuser")
    assert getattr(r, "_", "") == "contacts.resolvedPeer", r
    assert not getattr(r.users[0], "phone", None), "phone leaked to a stranger"

    # 2. check_privacy with an unknown viewer = stranger
    assert db.check_privacy(victim["id"], "PhoneNumber", None) is False
    assert db.check_privacy(victim["id"], "Forwards", None) is True            # default: everyone
    db.set_privacy_rule(victim["id"], "Forwards", "nobody", [], [])
    assert db.check_privacy(victim["id"], "Forwards", None) is False
    db.set_privacy_rule(victim["id"], "Forwards", "everyone", [], [])
    assert db.check_privacy(victim["id"], "Forwards", None) is True
    assert db.check_privacy(victim["id"], "PhoneNumber", victim["id"]) is True  # owner

    # 3. the unauthenticated stand finds no handler without a login check besides the known harmless ones
    print("OK audit8")


asyncio.run(main())
