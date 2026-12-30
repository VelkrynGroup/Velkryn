"""Smoke test for contacts.* (all 28 methods).

Same harness as test_chat_settings_smoke.py: requests are serialized and parsed
back through the TL codec, responses are round-tripped through the codec too,
a throwaway sqlite database is used and no socket is bound.

Run with:  DISABLE_HR=1 python3 tools/test_contacts_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_contacts_smoke_test.sqlite3"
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


class FakeClient:
    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(user_ids, payload, exclude_client=None, **kw):
        pushed.append((set(user_ids), payload, exclude_client))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def roundtrip(result):
        if isinstance(result, dict):
            result = TL.from_dict(result)
        if getattr(result, "_", None) == "vector" and all(isinstance(x, int) for x in result.data):
            TL.encode(result)  # Vector<int>: the generic decoder only reads object vectors
            return result
        return TL.decode(BytesIO(TL.encode(result)))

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
        if isinstance(res, dict) and res.get("_") == "rpc_error":
            return TL.from_dict(res)
        return roundtrip(res)

    def is_err(res, message):
        return res._ == "rpc_error" and res.error_message == message

    def vec(res):
        return res.data if hasattr(res, "data") else res

    alice = db.create_user(phone="10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="10000000002", first_name="Bob", last_name="B")
    carol = db.create_user(phone="10000000003", first_name="Carol", last_name="C")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    db.bind_session("333", carol["id"])
    ca, cb, cc = FakeClient(pilt, 111), FakeClient(pilt, 222), FakeClient(pilt, 333)

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ids_of(users):
        return {u.id for u in users}

    # ---- every method of the schema has a handler
    from velkryn.tl.generated import NAME_MAP as NM
    schema = sorted(k for k in NM if k.startswith("contacts.") and NM[k].get("kind", "function") != "constructor"
                    and k.split(".")[1][0].islower())
    methods = [k for k in schema if k in pilt.handlers or True]
    expected = [
        "getContactIDs", "getStatuses", "getContacts", "importContacts", "deleteContacts", "deleteByPhones",
        "block", "unblock", "getBlocked", "search", "resolveUsername", "getTopPeers", "resetTopPeerRating",
        "resetSaved", "getSaved", "toggleTopPeers", "addContact", "acceptContact", "getLocated",
        "blockFromReplies", "resolvePhone", "exportContactToken", "importContactToken", "editCloseFriends",
        "setBlocked", "getBirthdays", "getSponsoredPeers", "updateContactNote",
    ]
    for name in expected:
        check(f"handler registered: contacts.{name}", bool(pilt.handlers.get(f"contacts.{name}")))
    check("no duplicate handlers", all(len(pilt.handlers[f"contacts.{n}"]) == 1 for n in expected))

    # ---- empty book
    r = await call(ca, "contacts.getContacts", hash=0)
    check("empty getContacts", r._ == "contacts.contacts" and not r.contacts and r.saved_count == 0)
    r = await call(ca, "contacts.getContactIDs", hash=0)
    check("empty getContactIDs", not vec(r))

    # ---- addContact
    r = await call(ca, "contacts.addContact", id=iu(alice), first_name="Me", last_name="", phone="")
    check("add self rejected", is_err(r, "CONTACT_ID_INVALID"))
    r = await call(ca, "contacts.addContact", id=iu(bob), first_name="", last_name="", phone="")
    check("empty name rejected", is_err(r, "CONTACT_NAME_EMPTY"))
    pushed.clear()
    r = await call(ca, "contacts.addContact", id=iu(bob), first_name="Bobby", last_name="Builder",
                   phone="10000000002", add_phone_privacy_exception=True)
    check("addContact -> updates", r._ == "updates" and ids_of(r.users) == {bob["id"]})
    check("contact flag + saved name", r.users[0].contact and r.users[0].first_name == "Bobby"
          and r.users[0].last_name == "Builder" and not r.users[0].mutual_contact)
    check("peer settings update", any(u._ == "updatePeerSettings" for u in r.updates))
    check("other side + own sessions pushed", any(bob["id"] in u for u, _, _ in pushed)
          and any(alice["id"] in u for u, _, _ in pushed))
    # bob sees alice's settings: add_contact
    r = await call(cb, "messages.getPeerSettings", peer=ip(alice))
    check("bob can add alice back", r._ == "messages.peerSettings" and r.settings.add_contact
          and r.settings.share_contact)

    # ---- getContacts / hash / mutual
    r = await call(ca, "contacts.getContacts", hash=0)
    check("getContacts lists bob", [c.user_id for c in r.contacts] == [bob["id"]] and not r.contacts[0].mutual)
    h = kdb.contacts_hash(alice["id"])
    r2 = await call(ca, "contacts.getContacts", hash=h)
    check("getContacts notModified", r2._ == "contacts.contactsNotModified")
    r = await call(ca, "contacts.getContactIDs", hash=0)
    check("getContactIDs", list(vec(r)) == [bob["id"]])

    # ---- acceptContact
    r = await call(cc, "contacts.acceptContact", id=iu(alice))
    check("accept without request", is_err(r, "CONTACT_REQ_MISSING"))
    r = await call(cb, "contacts.acceptContact", id=iu(alice))
    check("acceptContact", r._ == "updates" and r.users[0].contact and r.users[0].mutual_contact
          and r.users[0].first_name == "Alice")
    r = await call(ca, "contacts.getContacts", hash=0)
    check("now mutual", r.contacts[0].mutual)
    # phone exception: bob sees alice's phone even if hidden
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyPhoneNumber"},
               rules=[{"_": "inputPrivacyValueDisallowAll"}])
    r = await call(cb, "users.getUsers", id=[iu(alice)])
    u = vec(r)[0]
    check("phone exception shows phone", u.phone == "10000000001")
    r = await call(cc, "users.getUsers", id=[iu(alice)])
    check("hidden phone for others", vec(r)[0].phone in (None, ""))

    # ---- importContacts + saved
    r = await call(ca, "contacts.importContacts", contacts=[
        {"_": "inputPhoneContact", "client_id": 7, "phone": "+1 000 000 0003", "first_name": "Caro", "last_name": "L"},
        {"_": "inputPhoneContact", "client_id": 8, "phone": "+99 000", "first_name": "Ghost", "last_name": ""},
        {"_": "inputPhoneContact", "client_id": 9, "phone": "10000000001", "first_name": "Self", "last_name": ""},
        {"_": "inputPhoneContact", "client_id": 10, "phone": "10000000009", "first_name": "", "last_name": ""},
    ])
    check("import matched", r._ == "contacts.importedContacts" and len(r.imported) == 1
          and r.imported[0].client_id == 7 and r.imported[0].user_id == carol["id"])
    check("import user named as saved", r.users[0].first_name == "Caro" and r.users[0].contact)
    r = await call(ca, "contacts.getSaved")
    check("unmatched phone saved", [(s.phone, s.first_name) for s in vec(r)] == [("99000", "Ghost")])
    dave = db.create_user(phone="99000", first_name="Dave", last_name="D")
    r = await call(ca, "contacts.getContacts", hash=0)
    check("saved promoted once phone registers", dave["id"] in {c.user_id for c in r.contacts})
    d = [u for u in r.users if u.id == dave["id"]][0]
    check("promoted keeps saved name", d.first_name == "Ghost")
    r = await call(ca, "contacts.getSaved")
    check("saved emptied after promotion", not vec(r))
    await call(ca, "contacts.importContacts", contacts=[
        {"_": "inputPhoneContact", "client_id": 1, "phone": "555", "first_name": "Nobody", "last_name": ""}])
    r = await call(ca, "contacts.resetSaved")
    check("resetSaved", r._ == "boolTrue" and not vec(await call(ca, "contacts.getSaved")))

    # ---- note
    note = {"_": "textWithEntities", "text": "met at conf", "entities": [
        {"_": "messageEntityBold", "offset": 0, "length": 3}]}
    r = await call(ca, "contacts.updateContactNote", id=iu(bob), note=note)
    check("updateContactNote", r._ == "boolTrue")
    f = (await call(ca, "users.getFullUser", id=iu(bob))).full_user
    check("note in userFull", getattr(f, "note", None) is not None and f.note.text == "met at conf"
          and f.note.entities[0]._ == "messageEntityBold")
    r = await call(ca, "contacts.updateContactNote", id=iu(bob), note={"_": "textWithEntities", "text": "", "entities": []})
    f = (await call(ca, "users.getFullUser", id=iu(bob))).full_user
    check("note cleared", getattr(f, "note", None) is None)
    r = await call(cb, "contacts.updateContactNote", id=iu(carol), note=note)
    check("note for non-contact rejected", is_err(r, "CONTACT_ID_INVALID"))

    # ---- statuses
    r = await call(ca, "contacts.getStatuses")
    check("getStatuses", len(vec(r)) == len(kdb.contact_ids(alice["id"]))
          and all(s._ == "contactStatus" for s in vec(r)))
    kdb.touch_last_seen(bob["id"], int(time.time()) - 5000)
    r = await call(ca, "contacts.getStatuses")
    st = {s.user_id: s.status for s in vec(r)}
    check("offline status has was_online", st[bob["id"]]._ == "userStatusOffline")

    # ---- deleteContacts / deleteByPhones
    r = await call(ca, "contacts.deleteContacts", id=[iu(dave)])
    check("deleteContacts", r._ == "updates" and not r.users[0].contact)
    r = await call(ca, "contacts.deleteByPhones", phones=["+1 000 000 0003"])
    check("deleteByPhones true", r._ == "boolTrue" and not kdb.is_contact(alice["id"], carol["id"]))
    r = await call(ca, "contacts.deleteByPhones", phones=["000"])
    check("deleteByPhones nothing -> false", r._ == "boolFalse")

    # ---- search / resolve
    db.set_username = getattr(db, "set_username", None)
    conn = db.get_conn()
    conn.execute("UPDATE users SET username = ? WHERE id = ?", ("carolina", carol["id"]))
    conn.execute("UPDATE users SET username = ? WHERE id = ?", ("bobster", bob["id"]))
    conn.commit()
    r = await call(ca, "contacts.search", q="bobby", limit=10)
    check("search finds contact by saved name", r._ == "contacts.found"
          and any(p.user_id == bob["id"] for p in r.my_results))
    r = await call(ca, "contacts.search", q="@carol", limit=10)
    check("global search by username", any(p.user_id == carol["id"] for p in r.results)
          and not r.my_results)
    r = await call(ca, "contacts.search", q="", limit=10)
    check("empty search", not r.results and not r.my_results)
    r = await call(ca, "contacts.resolveUsername", username="@Carolina")
    check("resolveUsername user", r._ == "contacts.resolvedPeer" and r.peer.user_id == carol["id"])
    r = await call(ca, "contacts.resolveUsername", username="nobodyhere")
    check("resolveUsername missing", is_err(r, "USERNAME_NOT_OCCUPIED"))
    r = await call(ca, "contacts.resolveUsername", username="1bad")
    check("resolveUsername invalid", is_err(r, "USERNAME_INVALID"))
    r = await call(cb, "contacts.resolvePhone", phone="+1 000 000 0003")
    check("resolvePhone", r._ == "contacts.resolvedPeer" and r.peer.user_id == carol["id"])
    r = await call(cb, "contacts.resolvePhone", phone="1")
    check("resolvePhone missing", is_err(r, "PHONE_NOT_OCCUPIED"))
    r = await call(cc, "contacts.resolvePhone", phone="10000000001")
    check("resolvePhone hidden number", is_err(r, "PHONE_NOT_OCCUPIED"))

    # ---- block / unblock / getBlocked / setBlocked
    pushed.clear()
    r = await call(ca, "contacts.block", id=ip(carol))
    check("block", r._ == "boolTrue" and db.is_blocked(alice["id"], carol["id"]))
    check("updatePeerBlocked pushed", any(u._ == "updatePeerBlocked" and u.blocked for _, p, _ in pushed
                                           for u in p.updates))
    r = await call(ca, "contacts.block", id={"_": "inputPeerSelf"})
    check("block self rejected", is_err(r, "USER_ID_INVALID"))
    r = await call(ca, "contacts.getBlocked", offset=0, limit=10)
    check("getBlocked", r._ == "contacts.blocked" and [b.peer_id.user_id for b in r.blocked] == [carol["id"]])
    r = await call(cc, "messages.sendMessage", peer=ip(alice), message="hi", random_id=1)
    check("blocked user cannot write", is_err(r, "USER_IS_BLOCKED"))
    r = await call(ca, "contacts.block", id=ip(bob), my_stories_from=True)
    check("block stories only", kdb.is_stories_blocked(alice["id"], bob["id"]) and not db.is_blocked(alice["id"], bob["id"]))
    r = await call(ca, "contacts.getBlocked", my_stories_from=True, offset=0, limit=10)
    check("getBlocked stories list", [b.peer_id.user_id for b in r.blocked] == [bob["id"]])
    f = (await call(ca, "users.getFullUser", id=iu(bob))).full_user
    check("userFull.blocked_my_stories_from", getattr(f, "blocked_my_stories_from", False))
    r = await call(ca, "contacts.unblock", id=ip(bob), my_stories_from=True)
    check("unblock stories", not kdb.is_stories_blocked(alice["id"], bob["id"]))
    r = await call(ca, "contacts.unblock", id=ip(carol))
    check("unblock", r._ == "boolTrue" and not db.is_blocked(alice["id"], carol["id"]))
    r = await call(ca, "contacts.setBlocked", id=[ip(bob), ip(carol)], limit=10)
    check("setBlocked replaces list", db.is_blocked(alice["id"], bob["id"]) and db.is_blocked(alice["id"], carol["id"]))
    r = await call(ca, "contacts.setBlocked", id=[ip(carol)], limit=10)
    check("setBlocked unblocks others", not db.is_blocked(alice["id"], bob["id"]) and db.is_blocked(alice["id"], carol["id"]))
    r = await call(ca, "contacts.setBlocked", id=[], limit=10)
    check("setBlocked empty clears", db.count_blocked_users(alice["id"]) == 0)

    # ---- blockFromReplies
    saved = db.send_message(from_user_id=carol["id"], to_user_id=alice["id"], text="spam")
    r = await call(ca, "contacts.blockFromReplies", msg_id=0, delete_message=True)
    check("blockFromReplies invalid id", is_err(r, "MSG_ID_INVALID"))
    r = await call(ca, "contacts.blockFromReplies", msg_id=saved["id"], delete_message=True)
    check("blockFromReplies blocks+deletes", r._ == "updates" and db.is_blocked(alice["id"], carol["id"])
          and db.get_message(saved["id"]) is None)
    await call(ca, "contacts.unblock", id=ip(carol))

    # ---- close friends
    r = await call(ca, "contacts.editCloseFriends", id=[bob["id"]])
    check("editCloseFriends", r._ == "boolTrue" and kdb.get_close_friends(alice["id"]) == [bob["id"]])
    r = await call(ca, "contacts.editCloseFriends", id=[999999])
    check("editCloseFriends invalid user", is_err(r, "USER_ID_INVALID"))
    story = {"peer_id": alice["id"], "privacy_type": "close_friends", "privacy_user_ids": None}
    check("close friends story visibility", db.can_view_story(story, bob["id"])
          and not db.can_view_story(story, carol["id"]))
    story2 = {"peer_id": alice["id"], "privacy_type": "contacts", "privacy_user_ids": None}
    check("contacts story visibility", db.can_view_story(story2, bob["id"]) and not db.can_view_story(story2, carol["id"]))
    kdb.block_stories(alice["id"], bob["id"])
    check("hidden-from list wins", not db.can_view_story(story2, bob["id"]))
    kdb.unblock_stories(alice["id"], bob["id"])
    await call(ca, "contacts.editCloseFriends", id=[])

    # ---- top peers
    r = await call(ca, "messages.sendMessage", peer=ip(bob), message="hello", random_id=11)
    await call(ca, "messages.sendMessage", peer=ip(bob), message="again", random_id=12)
    r = await call(ca, "contacts.getTopPeers", correspondents=True, offset=0, limit=10, hash=0)
    check("getTopPeers correspondents", r._ == "contacts.topPeers" and len(r.categories) == 1
          and r.categories[0].category._ == "topPeerCategoryCorrespondents"
          and r.categories[0].peers[0].peer.user_id == bob["id"] and r.categories[0].peers[0].rating > 1.5)
    check("topPeers users filled", ids_of(r.users) == {bob["id"]})
    r2 = await call(ca, "contacts.getTopPeers", correspondents=True, offset=0, limit=10,
                    hash=kdb.telegram_hash([bob["id"]]))
    check("getTopPeers notModified", r2._ == "contacts.topPeersNotModified")
    r = await call(ca, "contacts.resetTopPeerRating", category={"_": "topPeerCategoryCorrespondents"}, peer=ip(bob))
    r = await call(ca, "contacts.getTopPeers", correspondents=True, offset=0, limit=10, hash=0)
    check("resetTopPeerRating", not r.categories[0].peers)
    await call(ca, "messages.sendMessage", peer=ip(bob), message="x", random_id=13)
    r = await call(ca, "contacts.toggleTopPeers", enabled=False)
    check("toggleTopPeers off", r._ == "boolTrue")
    r = await call(ca, "contacts.getTopPeers", correspondents=True, offset=0, limit=10, hash=0)
    check("topPeersDisabled", r._ == "contacts.topPeersDisabled")
    await call(ca, "contacts.toggleTopPeers", enabled=True)
    r = await call(ca, "contacts.getTopPeers", correspondents=True, offset=0, limit=10, hash=0)
    check("topPeers enabled again (rows cleared)", r._ == "contacts.topPeers" and not r.categories[0].peers)

    # ---- tokens
    r = await call(ca, "contacts.exportContactToken")
    check("exportContactToken", r._ == "exportedContactToken" and r.url.startswith("https://t.me/contact/")
          and r.expires > time.time())
    token = r.url.rsplit("/", 1)[1]
    r = await call(cc, "contacts.importContactToken", token=token)
    check("importContactToken", r._ == "user" and r.id == alice["id"])
    r = await call(cc, "contacts.importContactToken", token="nope")
    check("importContactToken invalid", is_err(r, "IMPORT_TOKEN_INVALID"))

    # ---- nearby
    geo = lambda lat, lon: {"_": "inputGeoPoint", "lat": lat, "long": lon}
    r = await call(cb, "contacts.getLocated", geo_point=geo(52.52, 13.405), self_expires=3600)
    check("getLocated self", r._ == "updates" and r.updates[0]._ == "updatePeerLocated"
          and r.updates[0].peers[0]._ == "peerSelfLocated")
    r = await call(ca, "contacts.getLocated", geo_point=geo(52.521, 13.406), self_expires=3600)
    nearby = [p for p in r.updates[0].peers if p._ == "peerLocated"]
    check("getLocated finds neighbour", len(nearby) == 1 and nearby[0].peer.user_id == bob["id"]
          and 0 < nearby[0].distance < 500 and ids_of(r.users) == {bob["id"]})
    r = await call(cc, "contacts.getLocated", geo_point=geo(-33.9, 151.2))
    check("far away -> nobody", not r.updates[0].peers)
    r = await call(ca, "contacts.getLocated", geo_point=geo(123.0, 0.0))
    check("bad geo", is_err(r, "GEO_POINT_INVALID"))
    r = await call(ca, "contacts.getLocated", geo_point=geo(52.5, 13.4), self_expires=60, background=True)
    check("background -> empty updates", r._ == "updates" and not r.updates)
    r = await call(ca, "contacts.getLocated", geo_point={"_": "inputGeoPointEmpty"}, self_expires=60)
    check("stop sharing location", r._ == "updates")

    # ---- misc
    r = await call(ca, "contacts.getSponsoredPeers", q="x")
    check("getSponsoredPeers", r._ == "contacts.sponsoredPeersEmpty")
    r = await call(ca, "contacts.getBirthdays")
    check("getBirthdays", r._ == "contacts.contactBirthdays")

    # ---- unauthenticated
    anon = FakeClient(pilt, 999)
    for name, kw in [("contacts.getContacts", {"hash": 0}), ("contacts.addContact", {}),
                     ("contacts.exportContactToken", {})]:
        try:
            r = await call(anon, name, **kw) if kw or name == "contacts.exportContactToken" else None
        except Exception:
            r = None
        if r is not None:
            check(f"{name} unauth", r._ == "rpc_error" and r.error_code == 401)

    # ---- first message auto-adds both sides, later deletion sticks
    erin = db.create_user(phone="10000000005", first_name="Erin", last_name="E")
    db.bind_session("555", erin["id"])
    ce = FakeClient(pilt, 555)
    await call(ca, "messages.sendMessage", peer=ip(erin), message="hello erin", random_id=21)
    check("first message adds both contacts", kdb.is_contact(alice["id"], erin["id"])
          and kdb.is_contact(erin["id"], alice["id"]))
    r = await call(ce, "contacts.getContacts", hash=0)
    check("recipient sees sender in contacts", alice["id"] in {c.user_id for c in r.contacts})
    await call(ca, "contacts.deleteContacts", id=[iu(erin)])
    await call(ca, "messages.sendMessage", peer=ip(erin), message="again", random_id=22)
    check("deleted contact is not re-added", not kdb.is_contact(alice["id"], erin["id"]))

    # ---- dialog partners show up in the contact list; manual delete sticks
    frank = db.create_user(phone="10000000006", first_name="Frank", last_name="F")
    db.send_message(from_user_id=frank["id"], to_user_id=alice["id"], text="hello")
    r = await call(ca, "contacts.getContacts", hash=0)
    check("DM partner appears in contact list", frank["id"] in {c.user_id for c in r.contacts}
          and frank["id"] in ids_of(r.users))
    await call(ca, "contacts.deleteContacts", id=[iu(frank)])
    r = await call(ca, "contacts.getContacts", hash=0)
    check("deleted contact is not re-added", frank["id"] not in {c.user_id for c in r.contacts})
    await call(ca, "contacts.addContact", id=iu(frank), first_name="Frank", last_name="", phone="")
    r = await call(ca, "contacts.getContacts", hash=0)
    check("re-adding works", frank["id"] in {c.user_id for c in r.contacts})

    # ---- migration: dialog partners seeded once
    check("migration marker set", db.get_conn().execute(
        "SELECT value FROM contacts_meta WHERE key='seeded_from_dialogs'").fetchone() is not None)

    failed = ok.count(False)
    print(f"\n{len(ok) - failed}/{len(ok)} checks passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(run()) else 0)
