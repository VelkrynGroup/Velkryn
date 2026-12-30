"""Regression test: updates pushed to OTHER members of a group must describe
the group/users from the RECIPIENT's point of view (creator flag, admin
rights, `self`), not from the point of view of whoever triggered them.

Run with:  DISABLE_HR=1 python3 tools/test_group_personalize_smoke.py
"""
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_group_personalize_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            fill(v)
    elif isinstance(o, list):
        for v in o:
            fill(v)
    return o


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    db.bind_session("1", alice["id"])
    db.bind_session("2", bob["id"])
    ca, cb = FakeClient(pilt, 1), FakeClient(pilt, 2)

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        return TL.from_dict(res) if isinstance(res, dict) else res

    def chat_for(uid):
        return [c for i, p in pushed if i == uid for c in p.chats if c._ == "chat"][-1]

    def users_for(uid):
        return {u.id: u for i, p in pushed if i == uid for u in p.users}

    r = await call(ca, "messages.createChat", title="G",
                   users=[{"_": "inputUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}])
    cid = r.updates.chats[0].id
    check("createChat: owner's own result says creator", r.updates.chats[0].creator is True)
    c = chat_for(bob["id"])
    check("createChat: the invited member does NOT receive the group as creator", c.creator is False)
    check("createChat: ...nor with admin rights", getattr(c, "admin_rights", None) is None)
    check("createChat: invited member is not 'left'", c.left is False)
    dbr = getattr(c, "default_banned_rights", None)
    check("group always carries default_banned_rights (all-false) - else clients lock the input field",
          dbr is not None and not dbr.send_messages and not dbr.send_plain)
    check("createChat: member's own user entry has self=True", users_for(bob["id"])[bob["id"]].self is True)
    check("createChat: owner's entry is not self for the member", users_for(bob["id"])[alice["id"]].self is False)
    check("createChat: the owner's other devices still see creator", chat_for(alice["id"]).creator is True)

    pushed.clear()
    peer = {"_": "inputPeerChat", "chat_id": cid}
    r = await call(ca, "messages.sendMessage", peer=peer, message="hi", random_id=1, no_webpage=False)
    check("owner's message: member still not creator", chat_for(bob["id"]).creator is False)
    pushed.clear()
    r = await call(cb, "messages.sendMessage", peer=peer, message="hello", random_id=2, no_webpage=False)
    check("member can write", r._ == "updates")
    check("member's message: owner still creator with admin rights",
          chat_for(alice["id"]).creator is True and getattr(chat_for(alice["id"]), "admin_rights", None) is not None)

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    return all(ok)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
