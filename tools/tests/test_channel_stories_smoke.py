"""Smoke test: stories of channels (stored under -channel_id) - viewers list, counters, reactions, hidden flag, export link
and albums, all of which used to answer PEER_ID_INVALID for a channel peer.

Run with:  python3 tools/tests/test_channel_stories_smoke.py
"""
import velkryn.access_hash as _AH
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_channel_stories_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve
import velkryn.__main__ as m


class FakeClient:
    def __init__(self, server, key):
        self.server = server
        self.layer = 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj = obj
        self.message_id = 1


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(peer_ids, envelope, exclude_client=None, **kw):
        pushed.append((set(peer_ids), envelope))

    pilt.push_to_users = fake_push
    from ah_shim import fix_msg as _fm
    h = lambda n: (lambda c, m, *a: pilt.handlers[n][0](c, _fm(m, c), *a))
    from velkryn.tl.tl import TL
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def err(r):
        return r.get("error_message") if isinstance(r, dict) else None

    admin = db.create_user(phone="+10000000011", first_name="Admin")
    ann = db.create_user(phone="+10000000012", first_name="Ann")
    bob = db.create_user(phone="+10000000013", first_name="Bob")
    for k, u in ((1, admin), (2, ann), (3, bob)):
        db.bind_session(str(k), u["id"])
    ca, cn, cb = FakeClient(pilt, 1), FakeClient(pilt, 2), FakeClient(pilt, 3)
    import velkryn.methods.db.contacts_db as cdb
    cdb.upsert_contact(admin["id"], ann["id"], "Ann", "", ann["phone"])

    ch = db.create_channel(admin["id"], "News", "", megagroup=False)
    db.add_chat_user(ch["id"], ann["id"], admin["id"])
    db.add_chat_user(ch["id"], bob["id"], admin["id"])
    peer = TL.from_dict({"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": _AH.channel(ch["id"], admin["id"])})
    fid = 616161
    db.save_file_part(fid, 0, b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9")
    r = await h("stories.sendStory")(ca, Msg(SimpleNamespace(
        peer=peer, media=SimpleNamespace(_="inputMediaUploadedPhoto", file=SimpleNamespace(id=fid)), caption="c", entities=None,
        privacy_rules=[TL.from_dict({"_": "inputPrivacyValueAllowAll"})], random_id=5, period=86400, pinned=True,
        noforwards=False)), 1)
    sid = next(u.id for u in r.updates if u._ == "updateStoryID")

    # members view it
    for c in (cn, cb):
        await h("stories.incrementStoryViews")(c, Msg(SimpleNamespace(peer=peer, id=[sid])), 1)

    # ---- reactions (a member reacts; the admin is notified)
    pushed.clear()
    r = await h("stories.sendReaction")(cn, Msg(SimpleNamespace(
        peer=peer, story_id=sid, reaction=TL.from_dict({"_": "reactionEmoji", "emoticon": "\U0001F44D"}),
        add_to_recent=False)), 1)
    check("sendReaction on a channel story answers updateSentStoryReaction with the channel peer",
          getattr(r, "_", None) == "updates" and r.updates[0]._ == "updateSentStoryReaction"
          and r.updates[0].peer._ == "peerChannel" and any(c.id == ch["id"] for c in r.chats))
    check("the channel's admin got updateNewStoryReaction", any(
        admin["id"] in ids and any(getattr(u, "_", "") == "updateNewStoryReaction" for u in env.updates)
        for ids, env in pushed))
    check("the reaction is stored under the channel key", db.get_story_reaction(-ch["id"], sid, ann["id"]) is not None)
    r = await h("stories.sendReaction")(cn, Msg(SimpleNamespace(
        peer=peer, story_id=999, reaction=TL.from_dict({"_": "reactionEmoji", "emoticon": "x"}), add_to_recent=False)), 1)
    check("sendReaction on an unknown channel story -> STORY_ID_INVALID", err(r) == "STORY_ID_INVALID")

    # ---- viewers list
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=20)), 1)
    check("getStoryViewsList: the channel admin sees both viewers",
          r["count"] == 2 and sorted(v.user_id for v in r["views"]) == sorted([ann["id"], bob["id"]]))
    check("getStoryViewsList: viewer's reaction is attached",
          any(v.user_id == ann["id"] and v.reaction is not None for v in r["views"]))
    r = await h("stories.getStoryViewsList")(cn, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=20)), 1)
    check("getStoryViewsList: a plain member cannot", err(r) == "PEER_ID_INVALID")
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=1)), 1)
    check("getStoryViewsList: paging gives next_offset", len(r["views"]) == 1 and r["next_offset"] == "1")
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=20, q="bo")), 1)
    check("getStoryViewsList: q filters by name", [v.user_id for v in r["views"]] == [bob["id"]] and r["count"] == 1)
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=20, just_contacts=True)), 1)
    check("getStoryViewsList: just_contacts keeps only contacts", [v.user_id for v in r["views"]] == [ann["id"]])
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=sid, offset="", limit=20, reactions_first=True)), 1)
    check("getStoryViewsList: reactions_first puts the reacted viewer first", r["views"][0].user_id == ann["id"])
    r = await h("stories.getStoryViewsList")(ca, Msg(SimpleNamespace(peer=peer, id=404, offset="", limit=20)), 1)
    check("getStoryViewsList: unknown story -> STORY_ID_INVALID", err(r) == "STORY_ID_INVALID")

    # ---- counters
    r = await h("stories.getStoriesViews")(ca, Msg(SimpleNamespace(peer=peer, id=[sid])), 1)
    v = r["views"][0]
    check("getStoriesViews: admin gets counters + recent viewers",
          v.views_count == 2 and v.reactions_count == 1 and len(v.recent_viewers) == 2 and len(r["users"]) == 2)
    r = await h("stories.getStoriesViews")(cb, Msg(SimpleNamespace(peer=peer, id=[sid])), 1)
    v = r["views"][0]
    check("getStoriesViews: a member gets counters but no viewer list",
          v.views_count == 2 and not getattr(v, "recent_viewers", None) and r["users"] == [])

    # ---- reactions list (channel key)
    r = await h("stories.getStoryReactionsList")(ca, Msg(SimpleNamespace(
        peer=peer, id=sid, offset="", limit=20, reaction=None, forwards_first=False)), 1)
    check("getStoryReactionsList works for a channel story", r["count"] == 1 and len(r["reactions"]) == 1)

    # ---- export link
    r = await h("stories.exportStoryLink")(ca, Msg(SimpleNamespace(peer=peer, id=sid)), 1)
    check("exportStoryLink: private channel -> t.me/c/<id>/s/<story>", r["link"] == f"https://t.me/c/{ch['id']}/s/{sid}")
    db.get_conn().execute("UPDATE chats SET username = ? WHERE id = ?", ("newsch", ch["id"]))
    db.get_conn().commit()
    r = await h("stories.exportStoryLink")(cb, Msg(SimpleNamespace(peer=peer, id=sid)), 1)
    check("exportStoryLink: public channel, any member -> t.me/<username>/s/<story>", r["link"] == f"https://t.me/newsch/s/{sid}")
    r = await h("stories.exportStoryLink")(cb, Msg(SimpleNamespace(peer=peer, id=777)), 1)
    check("exportStoryLink: unknown story -> STORY_ID_INVALID", err(r) == "STORY_ID_INVALID")

    # ---- hidden
    pushed.clear()
    r = await h("stories.togglePeerStoriesHidden")(cb, Msg(SimpleNamespace(peer=peer, hidden=True)), 1)
    check("togglePeerStoriesHidden on a channel", getattr(r, "_", r) in ("boolTrue",) or r == {"_": "boolTrue"})
    check("hidden flag is stored under the channel key", db.is_peer_stories_hidden(bob["id"], -ch["id"]))
    check("my other devices were told (updateChannel)", any(
        bob["id"] in ids and any(getattr(u, "_", "") == "updateChannel" for u in env.updates) for ids, env in pushed))
    ctl = m.to_tl_channel if hasattr(m, "to_tl_channel") else None
    cf = await h("channels.getFullChannel")(cb, Msg(SimpleNamespace(
        channel=TL.from_dict({"_": "inputChannel", "channel_id": ch["id"], "access_hash": _AH.channel(ch["id"], admin["id"])}))), 1)
    mine = next(c for c in cf.chats if c.id == ch["id"])
    check("the channel object carries stories_hidden for bob", bool(getattr(mine, "stories_hidden", False)))
    cf = await h("channels.getFullChannel")(cn, Msg(SimpleNamespace(
        channel=TL.from_dict({"_": "inputChannel", "channel_id": ch["id"], "access_hash": _AH.channel(ch["id"], admin["id"])}))), 1)
    other = next(c for c in cf.chats if c.id == ch["id"])
    check("... and not for ann", not getattr(other, "stories_hidden", False))
    r = await h("stories.togglePeerStoriesHidden")(cb, Msg(SimpleNamespace(peer=peer, hidden=False)), 1)
    check("togglePeerStoriesHidden unhides", not db.is_peer_stories_hidden(bob["id"], -ch["id"]))

    # ---- albums
    r = await h("stories.createAlbum")(cn, Msg(SimpleNamespace(peer=peer, title="X", stories=[sid])), 1)
    check("createAlbum: a plain member cannot", err(r) == "CHAT_ADMIN_REQUIRED")
    r = await h("stories.createAlbum")(ca, Msg(SimpleNamespace(peer=peer, title="Best", stories=[sid])), 1)
    aid = getattr(r, "album_id", None)
    check("createAlbum on a channel", aid is not None and r.title == "Best")
    r = await h("stories.getAlbums")(cb, Msg(SimpleNamespace(peer=peer, hash=0)), 1)
    check("getAlbums: a member sees the album with a visible story", r["_"] == "stories.albums" and len(r["albums"]) == 1)
    r = await h("stories.getAlbumStories")(cb, Msg(SimpleNamespace(peer=peer, album_id=aid, offset=0, limit=20)), 1)
    check("getAlbumStories: stories + the channel in chats", len(r["stories"]) == 1 and any(c.id == ch["id"] for c in r["chats"]))
    r = await h("stories.updateAlbum")(ca, Msg(SimpleNamespace(
        peer=peer, album_id=aid, title="Renamed", delete_stories=None, add_stories=None, order=None)), 1)
    check("updateAlbum on a channel", getattr(r, "title", None) == "Renamed")
    r = await h("stories.reorderAlbums")(ca, Msg(SimpleNamespace(peer=peer, order=[aid])), 1)
    check("reorderAlbums on a channel", r == {"_": "boolTrue"} or getattr(r, "_", "") == "boolTrue")
    r = await h("stories.deleteAlbum")(cn, Msg(SimpleNamespace(peer=peer, album_id=aid)), 1)
    check("deleteAlbum: a plain member cannot", err(r) == "CHAT_ADMIN_REQUIRED")
    r = await h("stories.deleteAlbum")(ca, Msg(SimpleNamespace(peer=peer, album_id=aid)), 1)
    check("deleteAlbum on a channel", r == {"_": "boolTrue"} or getattr(r, "_", "") == "boolTrue")
    check("channel albums are separate from the admin's own", db.get_albums(admin["id"]) == [])

    # ---- personal stories still work the same way
    pid = 717171
    db.save_file_part(pid, 0, b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9")
    r = await h("stories.sendStory")(ca, Msg(SimpleNamespace(
        peer=TL.from_dict({"_": "inputPeerSelf"}), media=SimpleNamespace(_="inputMediaUploadedPhoto", file=SimpleNamespace(id=pid)),
        caption="mine", entities=None, privacy_rules=[TL.from_dict({"_": "inputPrivacyValueAllowAll"})], random_id=6,
        period=86400, pinned=False, noforwards=False)), 1)
    psid = next(u.id for u in r.updates if u._ == "updateStoryID")
    adm_peer = TL.from_dict({"_": "inputPeerUser", "user_id": admin["id"], "access_hash": 0})
    await h("stories.incrementStoryViews")(cn, Msg(SimpleNamespace(peer=adm_peer, id=[psid])), 1)
    r = await h("stories.getStoriesViews")(ca, Msg(SimpleNamespace(peer=TL.from_dict({"_": "inputPeerSelf"}), id=[psid])), 1)
    check("personal getStoriesViews still counts", r["views"][0].views_count == 1)
    r = await h("stories.getStoriesViews")(cn, Msg(SimpleNamespace(peer=adm_peer, id=[psid])), 1)
    check("... and a viewer asking about someone else's story gets that story's counter, not his own",
          r["views"][0].views_count == 1 and not getattr(r["views"][0], "recent_viewers", None))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)


asyncio.run(run())
