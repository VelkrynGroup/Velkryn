"""Smoke test: changes must reach other people / other sessions LIVE.

Regression test for "some updates only show up after re-login" (story list on
the profile, contacts, profile changes...). Uses the REAL Server.push_to_users
with recording fake connections, so what is checked is what a client would
actually receive on its socket.

Run with:  DISABLE_HR=1 python3 tools/test_live_push_smoke.py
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_live_push_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.db.contacts_db as kdb
from velkryn.tl import TL


class Conn:
    """A live connection: records everything the server pushes to it."""

    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.session_id = auth_key_id
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)
        self.got = []

    async def propagate(self, *a, **k):
        return None

    async def send(self, payload, session_id=0):
        self.got.append(payload)

    def updates(self, kind=None):
        out = []
        for p in self.got:
            for u in getattr(p, "updates", None) or []:
                if kind is None or u._ == kind:
                    out.append((u, p))
        return out

    def clear(self):
        self.got.clear()


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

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

    async def call(client, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, client)))))
        res = await pilt.handlers[name][0](client, Msg(req), 1)
        assert res is not None, f"{name}: no result"
        return res

    def attach(conn):
        pilt.clients.setdefault(str(conn.auth_data.auth_key_id), set()).add(conn)
        return conn

    alice = db.create_user(phone="10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="10000000002", first_name="Bob", last_name="B")
    carol = db.create_user(phone="10000000003", first_name="Carol", last_name="C")
    db.bind_session("111", alice["id"])
    db.bind_session("112", alice["id"])  # alice's second device
    db.bind_session("222", bob["id"])
    db.bind_session("333", carol["id"])
    a1 = attach(Conn(pilt, 111))
    a2 = attach(Conn(pilt, 112))
    b1 = attach(Conn(pilt, 222))
    c1 = attach(Conn(pilt, 333))
    a1b = attach(Conn(pilt, 111))  # another socket of alice's FIRST session (apps keep several)
    allc = (a1, a1b, a2, b1, c1)

    def clear_all():
        for c in allc:
            c.clear()

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    # Alice and Bob have NEVER exchanged a message and share no group: the only
    # link between them is the address book. This is exactly the case that used
    # to get no live pushes at all.
    check("no DM / group between alice and bob", bob["id"] not in db.get_known_peer_user_ids(alice["id"]))

    # ---------------------------------------------------------------- contacts
    await call(a1, "contacts.addContact", id=iu(bob), first_name="Bobby", last_name="", phone="",
               add_phone_privacy_exception=False)
    check("known peers include address-book contacts (both directions)",
          bob["id"] in db.get_known_peer_user_ids(alice["id"])
          and alice["id"] in db.get_known_peer_user_ids(bob["id"]))
    check("addContact: bob (the other side) got a live update about alice", len(b1.updates("updateUser")) >= 1)
    check("addContact: alice's other device got the new contact live",
          any(u.user_id == bob["id"] for u, _ in a2.updates("updateUser")))
    users = [x for _, p in a2.updates("updateUser") for x in p.users if x.id == bob["id"]]
    check("... as a contact, under the name alice saved",
          users and users[-1].contact is True and users[-1].first_name == "Bobby")

    # bob saves alice under his own name; alice later edits her profile
    await call(b1, "contacts.addContact", id=iu(alice), first_name="Ally", last_name="", phone="",
               add_phone_privacy_exception=False)
    check("addContact back: alice got a live update (mutual contact)",
          any(x.id == bob["id"] and x.mutual_contact for _, p in a1.updates("updateUser") for x in p.users))
    clear_all()

    # ---------------------------------------------------------------- profile
    await call(a1, "account.updateProfile", first_name="Alice2", last_name="A", about="hello")
    got = [x for _, p in b1.updates("updateUser") for x in p.users if x.id == alice["id"]]
    check("updateProfile: bob (contact, never DMed) got it live", len(got) == 1)
    check("... his copy keeps contact=True / mutual and HIS saved name (not wiped)",
          got and got[0].contact is True and got[0].mutual_contact is True and got[0].first_name == "Ally")
    check("updateProfile: alice's second device got it live",
          any(x.id == alice["id"] and x.first_name == "Alice2" for _, p in a2.updates("updateUser") for x in p.users))
    check("updateProfile: the requesting connection is not pushed a duplicate", not a1.updates("updateUser"))
    check("updateProfile: unrelated carol got nothing", not c1.got)

    await call(a1, "account.setPrivacy", key={"_": "inputPrivacyKeyPhoneNumber"},
               rules=[{"_": "inputPrivacyValueAllowContacts"}, {"_": "inputPrivacyValueDisallowAll"}])
    clear_all()
    await call(a1, "account.updateUsername", username="alice_user")
    got = [x for _, p in b1.updates("updateUser") for x in p.users if x.id == alice["id"]]
    check("updateUsername: bob got the new username live", got and got[0].username == "alice_user")
    check("... and, as a contact, still sees the phone", got and got[0].phone)
    clear_all()

    # ---------------------------------------------------------------- stories
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"
    db.save_file_part(777001, 0, fake_jpeg)
    db.save_file_part(777002, 0, fake_jpeg)
    db.save_file_part(777003, 0, fake_jpeg)
    db.save_file_part(777004, 0, fake_jpeg)

    async def send_story(file_id, privacy, pinned=False, rid=1):
        return await call(
            a1, "stories.sendStory", peer={"_": "inputPeerSelf"},
            media={"_": "inputMediaUploadedPhoto", "file": {"_": "inputFile", "id": file_id, "parts": 1,
                                                            "name": "s.jpg", "md5_checksum": ""}},
            caption="hi", privacy_rules=[{"_": privacy}], random_id=rid, period=86400,
            pinned=pinned, noforwards=False)

    res = await send_story(777001, "inputPrivacyValueAllowAll", pinned=True, rid=11)
    sid = next(u.id for u in res.updates if u._ == "updateStoryID")
    check("sendStory: bob (address-book contact only) got the story live",
          any(u.peer.user_id == alice["id"] for u, _ in b1.updates("updateStory")))
    check("sendStory: alice's other device got it live (owner shape, pinned)",
          any(u.story.out and u.story.pinned for u, _ in a2.updates("updateStory")))
    check("sendStory: requesting connection not pushed", not a1.got)
    check("sendStory: sibling socket of the requesting session not pushed (would arrive before the RPC result)",
          not a1b.got)
    users = [x for _, p in b1.updates("updateStory") for x in p.users if x.id == alice["id"]]
    check("sendStory: owner object in bob's push keeps contact flag",
          users and users[0].contact is True and users[0].stories_max_id.max_id == sid)
    clear_all()

    await call(a1, "stories.togglePinned", peer={"_": "inputPeerSelf"}, id=[sid], pinned=False)
    check("togglePinned: other device got the changed story (pinned=False)",
          any(not u.story.pinned for u, _ in a2.updates("updateStory")))
    check("togglePinned: bob got the changed story too", len(b1.updates("updateStory")) == 1)
    clear_all()
    await call(a1, "stories.togglePinned", peer={"_": "inputPeerSelf"}, id=[sid], pinned=True)
    check("togglePinned back: other device sees pinned=True",
          any(u.story.pinned for u, _ in a2.updates("updateStory")))
    clear_all()

    await call(a1, "stories.editStory", peer={"_": "inputPeerSelf"}, id=sid, caption="edited", entities=[])
    check("editStory: other device updated live",
          any(u.story.caption == "edited" for u, _ in a2.updates("updateStory")))
    check("editStory: bob updated live", any(u.story.caption == "edited" for u, _ in b1.updates("updateStory")))
    clear_all()

    res = await send_story(777002, "inputPrivacyValueAllowContacts", rid=12)
    sid2 = next(u.id for u in res.updates if u._ == "updateStoryID")
    check("contacts-only story reached bob (alice's contact)", len(b1.updates("updateStory")) == 1)
    check("... but not carol", not c1.updates("updateStory"))
    clear_all()
    await call(a1, "contacts.addContact", id=iu(carol), first_name="Carol", last_name="", phone="",
               add_phone_privacy_exception=False)
    check("adding carol as a contact delivers alice's contacts-only story to her live",
          any(u.story.id == sid2 and u.story._ == "storyItem" for u, _ in c1.updates("updateStory")))
    clear_all()
    await call(a1, "contacts.deleteContacts", id=[iu(carol)])
    check("deleting carol removes that story from her live",
          any(u.story.id == sid2 and u.story._ == "storyItemDeleted" for u, _ in c1.updates("updateStory")))
    clear_all()

    res = await send_story(777003, "inputPrivacyValueAllowCloseFriends", rid=13)
    sid3 = next(u.id for u in res.updates if u._ == "updateStoryID")
    check("close-friends story not delivered to non-friend bob",
          not [1 for u, _ in b1.updates("updateStory") if u.story._ == "storyItem" and u.story.id == sid3])
    clear_all()
    await call(a1, "contacts.editCloseFriends", id=[bob["id"]])
    check("editCloseFriends: bob gets the close-friends story live",
          any(u.story.id == sid3 and u.story._ == "storyItem" for u, _ in b1.updates("updateStory")))
    check("editCloseFriends: alice's other device learns bob is a close friend",
          any(x.id == bob["id"] and x.close_friend for _, p in a2.updates("updateUser") for x in p.users))
    clear_all()

    await call(a1, "contacts.block", id=ip(bob), my_stories_from=True)
    check("hiding stories from bob removes them from his client live",
          any(u.story._ == "storyItemDeleted" for u, _ in b1.updates("updateStory")))
    clear_all()
    await call(a1, "contacts.unblock", id=ip(bob), my_stories_from=True)
    check("unhiding brings them back live",
          any(u.story._ == "storyItem" for u, _ in b1.updates("updateStory")))
    clear_all()

    await call(a1, "stories.deleteStories", peer={"_": "inputPeerSelf"}, id=[sid])
    check("deleteStories: bob notified", any(u.story._ == "storyItemDeleted" and u.story.id == sid
                                              for u, _ in b1.updates("updateStory")))
    check("deleteStories: alice's other device notified", any(u.story._ == "storyItemDeleted" and u.story.id == sid
                                                              for u, _ in a2.updates("updateStory")))
    clear_all()

    # a stranger (no DM, no contact, no group) must also see a PUBLIC story and its deletion live
    res = await send_story(777004, "inputPrivacyValueAllowAll", rid=14)
    sid4 = next(u.id for u in res.updates if u._ == "updateStoryID")
    check("public story reaches a complete stranger live",
          any(u.story.id == sid4 and u.story._ == "storyItem" for u, _ in c1.updates("updateStory")))
    clear_all()
    await call(a1, "stories.deleteStories", peer={"_": "inputPeerSelf"}, id=[sid4])
    check("deleting it removes it from the stranger live",
          any(u.story.id == sid4 and u.story._ == "storyItemDeleted" for u, _ in c1.updates("updateStory")))
    check("delete: sibling socket of the requester not pushed", not a1b.got)
    clear_all()

    await call(a1, "contacts.deleteContacts", id=[iu(bob)])
    check("deleteContacts: bob learns alice no longer has him (updateUser)",
          any(x.id == alice["id"] and x.mutual_contact is False for _, p in b1.updates("updateUser") for x in p.users))
    check("deleteContacts: alice's other device updated",
          any(x.id == bob["id"] and x.contact is False for _, p in a2.updates("updateUser") for x in p.users))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)


asyncio.run(run())
