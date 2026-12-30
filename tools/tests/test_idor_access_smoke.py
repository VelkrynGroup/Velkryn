"""Regression test for the IDOR / access-control fixes (see SECURITY_AUDIT_RU.md, 'IDOR').
Run with:  DISABLE_HR=1 python3 tools/tests/test_idor_access_smoke.py"""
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_idor_access_smoke_test.sqlite3"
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

    async def fake_push(ids, payload, exclude_client=None, **kw):
        return None

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    owner = db.create_user(phone="+10000000001", first_name="Owner", last_name="")
    member = db.create_user(phone="+10000000002", first_name="Member", last_name="")
    stranger = db.create_user(phone="+10000000003", first_name="Stranger", last_name="")
    for i, u in enumerate((owner, member, stranger), 1):
        db.bind_session(str(i), u["id"])
    co, cm, cs = (FakeClient(pilt, str(i)) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        return TL.from_dict(res) if isinstance(res, dict) else res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def iu(u, h=None):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"] if h is None else h}

    def ipu(u, h=None):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"] if h is None else h}

    # ---- phone number is hidden from non-contacts by default
    r = await call(cs, "users.getUsers", id=[iu(owner)])
    check("getUsers: phone hidden from a stranger", getattr(r.data[0], "phone", None) is None)
    check("getUsers: zero/forged access_hash of an unrelated user -> userEmpty",
          all(getattr(u, "_", "") == "userEmpty" for u in (await call(cs, "users.getUsers", id=[iu(owner, 0), iu(owner, 12345)])).data))

    # ---- private channel + group
    r = await call(co, "channels.createChannel", title="SECRET_chan", about="SECRET_about", megagroup=False, broadcast=True)
    ch = db.get_chat(r.chats[0].id)
    ich = {"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}
    check("private channel: outsider getFullChannel -> CHANNEL_PRIVATE", err_of(await call(cs, "channels.getFullChannel", channel=ich)) == "CHANNEL_PRIVATE")
    check("private channel: outsider getChannels returns nothing", len((await call(cs, "channels.getChannels", id=[ich])).chats) == 0)
    check("private channel: outsider cannot join with id+hash", err_of(await call(cs, "channels.joinChannel", channel=ich)) is not None
          and not db.is_chat_member(ch["id"], stranger["id"]))
    await call(co, "channels.inviteToChannel", channel=ich, users=[iu(member)])
    check("private channel: owner invites a member", db.is_chat_member(ch["id"], member["id"]))
    check("channel: ordinary member cannot invite", err_of(await call(cm, "channels.inviteToChannel", channel=ich, users=[iu(stranger)])) == "CHAT_ADMIN_REQUIRED"
          and not db.is_chat_member(ch["id"], stranger["id"]))
    check("channel: member can read it", err_of(await call(cm, "channels.getFullChannel", channel=ich)) is None)
    check("channel: basic-group API on a channel id is refused",
          err_of(await call(cm, "messages.editChatTitle", chat_id=ch["id"], title="x")) == "CHAT_ID_INVALID"
          and err_of(await call(cm, "messages.deleteChatUser", chat_id=ch["id"], user_id=iu(owner), revoke_history=True)) == "CHAT_ID_INVALID")

    # ---- basic group
    r = await call(co, "messages.createChat", users=[iu(member)], title="SECRET_group")
    gid = db.get_conn().execute("SELECT id FROM chats WHERE kind='group' ORDER BY id DESC LIMIT 1").fetchone()["id"]
    check("group: outsider getFullChat -> CHAT_ID_INVALID", err_of(await call(cs, "messages.getFullChat", chat_id=gid)) == "CHAT_ID_INVALID")
    check("group: member cannot rename", err_of(await call(cm, "messages.editChatTitle", chat_id=gid, title="PROBE")) == "CHAT_ADMIN_REQUIRED"
          and db.get_chat(gid)["title"] == "SECRET_group")
    check("group: member cannot kick the creator",
          err_of(await call(cm, "messages.deleteChatUser", chat_id=gid, user_id=iu(owner), revoke_history=True)) == "CHAT_ADMIN_REQUIRED"
          and db.is_chat_member(gid, owner["id"]))
    check("group: outsider cannot add users", err_of(await call(cs, "messages.addChatUser", chat_id=gid, user_id=iu(stranger), fwd_limit=0)) == "CHAT_ID_INVALID")
    check("group: member can leave by themselves",
          err_of(await call(cm, "messages.deleteChatUser", chat_id=gid, user_id=iu(member), revoke_history=False)) is None
          and not db.is_chat_member(gid, member["id"]))
    check("group: creator can remove others",
          err_of(await call(co, "messages.addChatUser", chat_id=gid, user_id=iu(member), fwd_limit=0)) is None
          and err_of(await call(co, "messages.deleteChatUser", chat_id=gid, user_id=iu(member), revoke_history=False)) is None)

    # ---- a public channel stays reachable by everyone
    db.get_conn().execute("UPDATE chats SET username = 'pubchan' WHERE id = ?", (ch["id"],))
    db.get_conn().commit()
    check("public channel: outsider can read the channel", err_of(await call(cs, "channels.getFullChannel", channel=ich)) is None)
    check("public channel: outsider can join", err_of(await call(cs, "channels.joinChannel", channel=ich)) is None
          and db.is_chat_member(ch["id"], stranger["id"]))

    # ---- addressing a user: valid hash or an existing relation
    check("known user (shared channel) resolves without a hash",
          getattr(await call(cs, "users.getUsers", id=[iu(owner, 0)]), "data")[0]._ == "user")

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
