"""Smoke test for the stories/posts feature (stories.* handlers).

Exercises the full lifecycle against the real handler functions and a
throwaway sqlite database: post a photo story, have a contact view it,
check privacy rules, edit/pin/archive/delete it, and download its photo
back through upload.getFile. Doesn't touch any real data - uses its own
temp database and never binds a socket.

Run with:  python3 tools/test_stories_smoke.py
"""
import velkryn.access_hash as _AH
import sys
import os
import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# Use an isolated sqlite db for the test so we don't touch any real data.
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_stories_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}

async def fake_serve(self):
    captured["pilt"] = self
    # don't actually bind a socket / block forever

server_mod.Server.serve = fake_serve

import velkryn.__main__ as m

class FakeClient:
    def __init__(self, server):
        self.server = server
        self.layer = 999
        self.pushed = []

    async def propagate(self, *a, **k):
        return None


class FakeCoreMessage:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


async def run():
    await m.main()
    pilt = captured["pilt"]

    pushed_updates = []

    async def fake_push_to_users(peer_ids, envelope, exclude_client=None, **kw):
        pushed_updates.append((set(peer_ids), envelope))

    pilt.push_to_users = fake_push_to_users

    from ah_shim import fix_msg as _fm
    def h(name):
        return lambda c, m, *a: pilt.handlers[name][0](c, _fm(m, c), *a)

    # --- create two users directly via db, like registration would ---
    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="B")
    print("Created users:", alice["id"], bob["id"])

    db.bind_session(str(111), alice["id"])
    db.bind_session(str(222), bob["id"])

    client_alice = FakeClient(pilt)
    client_alice.auth_data = SimpleNamespace(auth_key_id=111)
    client_bob = FakeClient(pilt)
    client_bob.auth_data = SimpleNamespace(auth_key_id=222)

    # --- alice has a "known peer" relationship with bob (a DM) and bob is in
    # her address book (contacts-only stories need a real contact). ---
    db.send_message(from_user_id=alice["id"], to_user_id=bob["id"], text="hi bob")
    import velkryn.methods.db.contacts_db as _kdb
    _kdb.upsert_contact(alice["id"], bob["id"], bob["first_name"], bob["last_name"], bob["phone"])

    ok = []
    def check(label, cond):
        status = "OK  " if cond else "FAIL"
        ok.append(cond)
        print(f"[{status}] {label}")

    # --- upload a fake "photo" for the story ---
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"  # minimal JPEG magic bytes
    file_id = 424242
    db.save_file_part(file_id, 0, fake_jpeg)

    from velkryn.tl.tl import TL

    send_req = FakeCoreMessage(SimpleNamespace(
        peer=TL.from_dict({"_": "inputPeerSelf"}),
        media=SimpleNamespace(_="inputMediaUploadedPhoto", file=SimpleNamespace(id=file_id)),
        caption="my first story!",
        entities=None,
        privacy_rules=[TL.from_dict({"_": "inputPrivacyValueAllowAll"})],
        random_id=999,
        period=86400,
        pinned=False,
        noforwards=False,
    ))
    result = await h("stories.sendStory")(client_alice, send_req, 1)
    check("sendStory returns Updates envelope", result._ == "updates")
    story_id = None
    for u in result.updates:
        if u._ == "updateStoryID":
            story_id = u.id
    check("got a story id back", story_id == 1)
    check("pushed live update to bob (known peer, privacy=everyone)",
          any(bob["id"] in ids for ids, _ in pushed_updates))
    check("pushed the same story to the owner's other sessions",
          any(alice["id"] in ids for ids, _ in pushed_updates))

    # --- bob fetches alice's active stories ---
    gp_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": 0})))
    peer_stories_resp = await h("stories.getPeerStories")(client_bob, gp_req, 1)
    check("bob sees alice's story", len(peer_stories_resp["stories"].stories) == 1)
    fetched = peer_stories_resp["stories"].stories[0]
    check("story caption correct", fetched.caption == "my first story!")
    check("non-owner story is not 'out'", fetched.out is False)

    # --- bob views it ---
    inc_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": 0}), id=[story_id]))
    await h("stories.incrementStoryViews")(client_bob, inc_req, 1)
    view_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=story_id, offset="", limit=20))
    views_resp = await h("stories.getStoryViewsList")(client_alice, view_req, 1)
    check("view was recorded", views_resp["count"] == 1 and views_resp["views"][0].user_id == bob["id"])

    # --- read state ---
    read_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": 0}), max_id=story_id))
    read_resp = await h("stories.readStories")(client_bob, read_req, 1)
    check("readStories returns story id", read_resp["data"] == [story_id])

    # --- privacy: a random stranger (no relationship) shouldn't see it if privacy=contacts ---
    carol = db.create_user(phone="+10000000003", first_name="Carol")
    db.bind_session(str(333), carol["id"])
    client_carol = FakeClient(pilt)
    client_carol.auth_data = SimpleNamespace(auth_key_id=333)

    send_req2 = FakeCoreMessage(SimpleNamespace(
        peer=TL.from_dict({"_": "inputPeerSelf"}),
        media=SimpleNamespace(_="inputMediaUploadedPhoto", file=SimpleNamespace(id=file_id + 1)),
        caption="contacts only",
        entities=None,
        privacy_rules=[TL.from_dict({"_": "inputPrivacyValueAllowContacts"})],
        random_id=1000,
        period=86400,
        pinned=False,
        noforwards=False,
    ))
    db.save_file_part(file_id + 1, 0, fake_jpeg)
    await h("stories.sendStory")(client_alice, send_req2, 2)

    gp_req_carol = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": _AH.user(alice["id"], carol["id"])})))
    carol_view = await h("stories.getPeerStories")(client_carol, gp_req_carol, 1)
    check("stranger carol cannot see contacts-only story", len(carol_view["stories"].stories) == 1)  # only the "everyone" one, not "contacts only"

    # --- editStory ---
    edit_req = FakeCoreMessage(SimpleNamespace(
        id=story_id, peer=TL.from_dict({"_": "inputPeerSelf"}),
        media=None, caption="edited caption!", entities=None, privacy_rules=None,
    ))
    edit_resp = await h("stories.editStory")(client_alice, edit_req, 1)
    check("editStory updates caption", edit_resp.updates[0].story.caption == "edited caption!")

    # --- pin & archive ---
    pin_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=[story_id], pinned=True))
    pin_resp = await h("stories.togglePinned")(client_alice, pin_req, 1)
    check("togglePinned works", pin_resp["data"] == [story_id])

    archive_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), offset_id=0, limit=20))
    archive_resp = await h("stories.getStoriesArchive")(client_alice, archive_req, 1)
    check("archive has both stories", archive_resp["count"] == 2)

    pinned_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), offset_id=0, limit=20))
    pinned_resp = await h("stories.getPinnedStories")(client_alice, pinned_req, 1)
    # The profile list ("Posts") shows pinned stories AND still-active unpinned ones.
    check("posts list (owner): pinned + active unpinned", pinned_resp["count"] == 2 and len(pinned_resp["stories"]) == 2)

    peer_alice = TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]})
    bob_posts = await h("stories.getPinnedStories")(
        client_bob, FakeCoreMessage(SimpleNamespace(peer=peer_alice, offset_id=0, limit=20)), 1)
    check("posts list (contact bob) shows both stories", sorted(x.id for x in bob_posts["stories"]) == [1, 2])
    carol_posts = await h("stories.getPinnedStories")(
        client_carol, FakeCoreMessage(SimpleNamespace(peer=peer_alice, offset_id=0, limit=20)), 1)
    check("posts list (stranger carol) hides the contacts-only story, count matches",
          [x.id for x in carol_posts["stories"]] == [1] and carol_posts["count"] == 1)
    paged = await h("stories.getPinnedStories")(
        client_bob, FakeCoreMessage(SimpleNamespace(peer=peer_alice, offset_id=0, limit=1)), 1)
    check("posts list paging: first page 1 item, count=2", len(paged["stories"]) == 1 and paged["count"] == 2)
    paged2 = await h("stories.getPinnedStories")(
        client_bob, FakeCoreMessage(SimpleNamespace(peer=peer_alice, offset_id=paged["stories"][0].id, limit=1)), 1)
    check("posts list paging: second page continues", len(paged2["stories"]) == 1 and paged2["stories"][0].id != paged["stories"][0].id)

    # getAlbums must work for somebody else's profile too
    alb = await h("stories.getAlbums")(client_bob, FakeCoreMessage(SimpleNamespace(peer=peer_alice, hash=0)), 1)
    check("getAlbums works for another user's profile", alb["_"] == "stories.albums")
    full_b = await h("users.getFullUser")(client_bob, FakeCoreMessage(SimpleNamespace(id=TL.from_dict({"_": "inputUser", "user_id": alice["id"], "access_hash": 0}))), 1)
    check("stories_pinned_available is set for the viewer", (getattr(full_b, "full_user", None) or full_b["full_user"]).stories_pinned_available is True)

    # --- delete ---
    del_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=[story_id]))
    del_resp = await h("stories.deleteStories")(client_alice, del_req, 1)
    check("deleteStories returns deleted id", del_resp["data"] == [story_id])

    by_id_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=[story_id]))
    by_id_resp = await h("stories.getStoriesByID")(client_alice, by_id_req, 1)
    check("deleted story reported as storyItemDeleted", by_id_resp["stories"][0]._ == "storyItemDeleted")

    # --- userFull.stories field ---
    gfu_req = FakeCoreMessage(SimpleNamespace(id=TL.from_dict({"_": "inputUser", "user_id": alice["id"], "access_hash": 0})))
    full = await h("users.getFullUser")(client_bob, gfu_req, 1)
    check("getFullUser.stories reflects remaining active story", (getattr(full, "full_user", None) or full["full_user"]).stories is not None)

    # --- getAllStories (the "who has stories right now" feed) ---
    # alice still has the second (contacts-only) story active.
    all_req = FakeCoreMessage(SimpleNamespace(state=None))
    alice_all = await h("stories.getAllStories")(client_alice, all_req, 1)
    check("getAllStories shows alice's own active story to herself",
          len(alice_all["peer_stories"]) == 1 and alice_all["peer_stories"][0].peer.user_id == alice["id"])

    carol_all = await h("stories.getAllStories")(client_carol, all_req, 1)
    check("getAllStories shows nothing to unrelated carol", len(carol_all["peer_stories"]) == 0)

    bob_all = await h("stories.getAllStories")(client_bob, all_req, 1)
    check("getAllStories shows alice to bob (contact)", len(bob_all["peer_stories"]) == 1)

    # The client asks twice: the main row (hidden=False) and the "hidden
    # stories" folder (hidden=True). The own story must stay in the main row
    # and never be filed into the hidden one.
    hid_req = FakeCoreMessage(SimpleNamespace(state=None, hidden=True, next=False))
    alice_hid = await h("stories.getAllStories")(client_alice, hid_req, 1)
    check("hidden=True does NOT list the owner's own story", len(alice_hid["peer_stories"]) == 0)
    bob_hid = await h("stories.getAllStories")(client_bob, hid_req, 1)
    check("hidden=True lists nothing while nobody is hidden", len(bob_hid["peer_stories"]) == 0)
    main_req = FakeCoreMessage(SimpleNamespace(state=None, hidden=False, next=False))
    alice_main = await h("stories.getAllStories")(client_alice, main_req, 1)
    check("hidden=False keeps the owner's own story first",
          len(alice_main["peer_stories"]) == 1 and alice_main["peer_stories"][0].peer.user_id == alice["id"])
    next_req = FakeCoreMessage(SimpleNamespace(state=None, hidden=False, next=True))
    alice_next = await h("stories.getAllStories")(client_alice, next_req, 1)
    check("next=True page is empty (no duplicate entries)", len(alice_next["peer_stories"]) == 0)
    db.set_peer_stories_hidden(bob["id"], alice["id"], True)
    check("bob hid alice: gone from main row",
          len((await h("stories.getAllStories")(client_bob, main_req, 1))["peer_stories"]) == 0)
    check("bob hid alice: present in hidden folder",
          len((await h("stories.getAllStories")(client_bob, hid_req, 1))["peer_stories"]) == 1)
    db.set_peer_stories_hidden(bob["id"], alice["id"], False)

    # The Android client asks for the first page with offset_id=-1 ("newest").
    pin_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), offset_id=-1, limit=9))
    pin_resp = await h("stories.getPinnedStories")(client_alice, pin_req, 1)
    check("getPinnedStories with offset_id=-1 returns the first page", len(pin_resp["stories"]) >= 1)
    arc_resp = await h("stories.getStoriesArchive")(client_alice, pin_req, 1)
    check("getStoriesArchive with offset_id=-1 returns the first page", len(arc_resp["stories"]) >= 1)

    # --- download the story photo via upload.getFile ---
    story2_id = 2
    dl_req = FakeCoreMessage(SimpleNamespace(
        location=TL.from_dict({
            "_": "inputPhotoFileLocation",
            "id": (await h("stories.getStoriesByID")(
                client_alice,
                FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=[story2_id])),
                1,
            ))["stories"][0].media.photo.id,
            "access_hash": 0,
            "file_reference": b"",
            "thumb_size": "",
        }),
        offset=0,
        limit=1024 * 1024,
    ))
    dl_resp = await h("upload.getFile")(client_bob, dl_req, 1)
    check("story photo downloads back to the exact uploaded bytes", dl_resp["bytes"] == fake_jpeg)

    # --- misc single-shot handlers ---
    export_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=story2_id))
    export_resp = await h("stories.exportStoryLink")(client_alice, export_req, 1)
    check("exportStoryLink returns a t.me link", export_resp["link"].startswith("https://t.me/"))

    can_send_resp = await h("stories.canSendStory")(client_alice, FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}))), 1)
    check("canSendStory responds", can_send_resp["_"] == "stories.canSendStoryCount")

    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)  # stealth mode is Premium-only
    stealth_resp = await h("stories.activateStealthMode")(client_alice, FakeCoreMessage(SimpleNamespace(past=True, future=True)), 1)
    check("activateStealthMode returns an Updates envelope", (stealth_resp["_"] if isinstance(stealth_resp, dict) else stealth_resp._) == "updates")

    hide_req = FakeCoreMessage(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerUser", "user_id": alice["id"], "access_hash": 0}), hidden=True))
    hide_resp = await h("stories.togglePeerStoriesHidden")(client_bob, hide_req, 1)
    check("togglePeerStoriesHidden acknowledges", hide_resp["_"] == "boolTrue")
    check("hidden flag persisted", db.is_peer_stories_hidden(bob["id"], alice["id"]) is True)

    # ===== channel stories (stored under -channel_id) =====
    ch = db.create_channel(alice["id"], "News", "", megagroup=False)
    db.add_chat_user(ch["id"], bob["id"], alice["id"])
    ch_peer = TL.from_dict({"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]})
    ch_file = 515151
    db.save_file_part(ch_file, 0, fake_jpeg)
    pushed_updates.clear()

    def ch_send(rid):
        return FakeCoreMessage(SimpleNamespace(
            peer=ch_peer,
            media=SimpleNamespace(_="inputMediaUploadedPhoto", file=SimpleNamespace(id=ch_file)),
            caption="channel story", entities=None,
            privacy_rules=[TL.from_dict({"_": "inputPrivacyValueAllowAll"})],
            random_id=rid, period=86400, pinned=True, noforwards=False,
        ))

    r = await h("stories.sendStory")(client_alice, ch_send(777), 1)
    check("channel sendStory by creator returns updates", getattr(r, "_", None) == "updates")
    ch_story_id = next((u.id for u in r.updates if u._ == "updateStoryID"), None)
    check("channel story got id 1", ch_story_id == 1)
    check("updateStory peer is the channel", any(u._ == "updateStory" and u.peer._ == "peerChannel" and u.peer.channel_id == ch["id"] for u in r.updates))
    check("channel carried in chats of the answer", any(c.id == ch["id"] for c in r.chats))
    check("member bob was pushed the channel story", any(bob["id"] in ids for ids, _ in pushed_updates))

    r = await h("stories.sendStory")(client_bob, ch_send(778), 1)
    check("non-admin member can't post channel story", r.get("error_message") == "CHAT_ADMIN_REQUIRED")
    r = await h("stories.canSendStory")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer)), 1)
    check("canSendStory denies non-admin", r.get("error_message") == "CHAT_ADMIN_REQUIRED")
    r = await h("stories.canSendStory")(client_alice, FakeCoreMessage(SimpleNamespace(peer=ch_peer)), 1)
    check("canSendStory allows creator", r["_"] == "stories.canSendStoryCount")

    r = await h("stories.getPeerStories")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer)), 1)
    check("member sees channel story", len(r["stories"].stories) == 1 and r["stories"].peer._ == "peerChannel")
    check("member's copy isn't 'out'", r["stories"].stories[0].out is False)
    check("peerStories answer carries the channel", any(c.id == ch["id"] for c in r["chats"]))
    r = await h("stories.getPeerStories")(client_alice, FakeCoreMessage(SimpleNamespace(peer=ch_peer)), 1)
    check("admin's copy is 'out'", r["stories"].stories[0].out is True)

    r = await h("stories.getPinnedStories")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer, offset_id=0, limit=20)), 1)
    check("channel pinned stories listed", len(r["stories"]) == 1)
    r = await h("stories.getStoriesByID")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer, id=[ch_story_id])), 1)
    check("channel getStoriesByID", r["stories"][0]._ == "storyItem")
    r = await h("stories.getStoriesArchive")(client_alice, FakeCoreMessage(SimpleNamespace(peer=ch_peer, offset_id=0, limit=20)), 1)
    check("channel archive for admin", len(r["stories"]) == 1)
    r = await h("stories.getStoriesArchive")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer, offset_id=0, limit=20)), 1)
    check("channel archive denied for member", r.get("error_message") == "CHAT_ADMIN_REQUIRED")

    r = await h("stories.getAllStories")(client_bob, FakeCoreMessage(SimpleNamespace(hidden=False, next=False)), 1)
    check("getAllStories lists channel stories for members", any(ps.peer._ == "peerChannel" for ps in r["peer_stories"]) and any(c.id == ch["id"] for c in r["chats"]))
    r = await h("stories.getAllStories")(client_carol, FakeCoreMessage(SimpleNamespace(hidden=False, next=False)), 1)
    check("getAllStories hides channel stories from non-members", not any(ps.peer._ == "peerChannel" for ps in r["peer_stories"]))

    cf = await h("channels.getFullChannel")(client_bob, FakeCoreMessage(SimpleNamespace(channel=TL.from_dict({"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}))), 1)
    check("channelFull.stories set", cf.full_chat.stories is not None)

    r = await h("stories.readStories")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer, max_id=ch_story_id)), 1)
    check("readStories on a channel", r["data"] == [ch_story_id])

    r = await h("stories.editStory")(client_alice, FakeCoreMessage(SimpleNamespace(
        peer=ch_peer, id=ch_story_id, media=None, caption="edited", entities=None, privacy_rules=None, media_areas=None)), 1)
    check("channel editStory", getattr(r, "_", None) == "updates")
    r = await h("stories.deleteStories")(client_bob, FakeCoreMessage(SimpleNamespace(peer=ch_peer, id=[ch_story_id])), 1)
    check("non-admin can't delete channel story", r.get("error_message") == "CHAT_ADMIN_REQUIRED")
    r = await h("stories.deleteStories")(client_alice, FakeCoreMessage(SimpleNamespace(peer=ch_peer, id=[ch_story_id])), 1)
    check("channel deleteStories", r["data"] == [ch_story_id])

    # a story key never collides with a user's own stories
    check("user stories untouched by channel ones", db.get_story(alice["id"], 1, include_deleted=True) is not None)

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)

asyncio.run(run())
