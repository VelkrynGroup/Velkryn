"""Smoke test: full privacy model (close friends / premium / bots / chat participants, ChatInvite, VoiceMessages,
Forwards at display time, AddedByPhone, NoPaidMessages), forwarding of stories (repost header, sendMedia(inputMediaStory),
counters, public forwards) and chat folders (validation, pruning).

Run with:  DISABLE_HR=1 python3 tools/tests/test_privacy_story_fwd_folders_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import json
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_privacy_story_fwd_folders_smoke_test.sqlite3"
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

    names = ("Alice", "Bob", "Carol", "Dave")
    users = [db.create_user(phone=f"+1000000010{i}", first_name=n) for i, n in enumerate(names)]
    alice, bob, carol, dave = users
    for i, u in enumerate(users, 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc, cd = (FakeClient(pilt, i) for i in (1, 2, 3, 4))
    import velkryn.methods.db.contacts_db as kdb
    from velkryn.methods.messages import send_limits, paid_messages, messages_ext

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            TL.encode(res)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def iuser(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ipeer(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    # =============================== privacy =====================================
    a = alice["id"]
    kdb.upsert_contact(a, bob["id"], "Bob", "", bob["phone"])
    db.get_conn().execute("INSERT OR IGNORE INTO close_friends (owner_id, user_id) VALUES (?, ?)", (a, carol["id"]))
    db.get_conn().execute("INSERT OR REPLACE INTO premium_subs (user_id, until) VALUES (?, ?)", (dave["id"], int(time.time()) + 999))
    db.get_conn().commit()

    r = await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyAbout"}, rules=[
        {"_": "inputPrivacyValueAllowCloseFriends"}, {"_": "inputPrivacyValueAllowPremium"},
        {"_": "inputPrivacyValueDisallowAll"}])
    names_ = {x._ for x in r.rules}
    check("setPrivacy keeps close friends / premium / disallow-all apart",
          names_ == {"privacyValueAllowCloseFriends", "privacyValueAllowPremium", "privacyValueDisallowAll"})
    check("close friend passes", db.check_privacy(a, "About", carol["id"]))
    check("premium user passes", db.check_privacy(a, "About", dave["id"]))
    check("plain contact does not pass (close friends is not 'contacts')", not db.check_privacy(a, "About", bob["id"]))
    check("unknown viewer is a stranger", not db.check_privacy(a, "About", None))
    r = await call(ca, "account.getPrivacy", key={"_": "inputPrivacyKeyAbout"})
    check("getPrivacy round-trips", {x._ for x in r.rules} == names_)

    grp = db.create_chat(a, "Team", [bob["id"]])
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyProfilePhoto"}, rules=[
        {"_": "inputPrivacyValueAllowChatParticipants", "chats": [grp["id"]]}, {"_": "inputPrivacyValueDisallowAll"}])
    check("chat participants rule: member passes", db.check_privacy(a, "ProfilePhoto", bob["id"]))
    check("chat participants rule: non-member does not", not db.check_privacy(a, "ProfilePhoto", carol["id"]))
    r = await call(ca, "account.getPrivacy", key={"_": "inputPrivacyKeyProfilePhoto"})
    check("getPrivacy returns the referenced chat", [c.id for c in r.chats] == [grp["id"]])

    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyPhoneCall"}, rules=[
        {"_": "inputPrivacyValueAllowAll"}, {"_": "inputPrivacyValueDisallowContacts"}])
    check("everyone except contacts", db.check_privacy(a, "PhoneCall", carol["id"]) and not db.check_privacy(a, "PhoneCall", bob["id"]))
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyPhoneCall"}, rules=[
        {"_": "inputPrivacyValueAllowAll"}, {"_": "inputPrivacyValueDisallowUsers", "users": [iuser(carol)]}])
    check("disallow user beats allow all", not db.check_privacy(a, "PhoneCall", carol["id"]) and db.check_privacy(a, "PhoneCall", dave["id"]))
    db.block_user(a, dave["id"])
    check("a blocked user never passes", not db.check_privacy(a, "PhoneCall", dave["id"]))
    db.unblock_user(a, dave["id"])
    r = await call(ca, "account.getPrivacy", key={"_": "inputPrivacyKeyPhoneNumber"})
    check("unset phone number shows 'my contacts'", "privacyValueAllowContacts" in [x._ for x in r.rules])

    # ChatInvite
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyChatInvite"}, rules=[{"_": "inputPrivacyValueDisallowAll"}])
    r = await call(cb, "messages.createChat", users=[iuser(alice), iuser(carol)], title="X")
    check("createChat: restricted user is a missing invitee", [x.user_id for x in r.missing_invitees] == [a])
    g2 = db.create_chat(bob["id"], "G2", [])
    r = await call(cb, "messages.addChatUser", chat_id=g2["id"], user_id=iuser(alice), fwd_limit=10)
    check("addChatUser -> USER_PRIVACY_RESTRICTED", err_of(r) == "USER_PRIVACY_RESTRICTED")
    r = await call(cb, "messages.addChatUser", chat_id=g2["id"], user_id=iuser(carol), fwd_limit=10)
    check("addChatUser of an unrestricted user works", r._ == "messages.invitedUsers" and db.is_chat_member(g2["id"], carol["id"]))
    ch = db.create_channel(bob["id"], "Chan", "", megagroup=False)
    r = await call(cb, "channels.inviteToChannel", channel={"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]},
                   users=[iuser(alice)])
    check("inviteToChannel: restricted user is missing", [x.user_id for x in r.missing_invitees] == [a] and not db.is_chat_member(ch["id"], a))

    # VoiceMessages (restricting it needs Premium, as in Telegram)
    db.get_conn().execute("INSERT OR REPLACE INTO premium_subs (user_id, until) VALUES (?, ?)", (a, int(time.time()) + 999))
    db.get_conn().commit()
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyVoiceMessages"}, rules=[{"_": "inputPrivacyValueDisallowAll"}])
    voice = SimpleNamespace(media=SimpleNamespace(_="inputMediaUploadedDocument", attributes=[
        SimpleNamespace(_="documentAttributeAudio", voice=True)]), multi_media=None)
    plain = SimpleNamespace(media=SimpleNamespace(_="inputMediaUploadedDocument", attributes=[
        SimpleNamespace(_="documentAttributeAudio", voice=False)]), multi_media=None)
    check("voice note to a user who forbids it", (send_limits.check(bob, "user", alice, voice) or {}).get("error_message") == "VOICE_MESSAGES_FORBIDDEN")
    check("music file is not a voice note", send_limits.check(bob, "user", alice, plain) is None)
    check("allowed sender of voice notes", send_limits.check(alice, "user", alice, voice) is None)

    # Forwards: decided when the message is shown
    rr = await call(cb, "messages.sendMessage", peer=ipeer(alice), message="hello", random_id=11)
    mid = db.get_conn().execute("SELECT MAX(id) FROM messages").fetchone()[0]
    await call(cb, "messages.forwardMessages", from_peer=ipeer(alice), to_peer=ipeer(carol), id=[mid], random_id=[12])
    fwd_id = db.get_conn().execute("SELECT msg_id FROM msg_fwd ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    row = db.get_message(fwd_id)
    check("forward by bob keeps the link for everyone (default rule)",
          getattr(messages_ext.message_extras(row, carol["id"]).get("fwd_from"), "from_id", None) is not None)
    await call(cb, "account.setPrivacy", key={"_": "inputPrivacyKeyForwards"}, rules=[{"_": "inputPrivacyValueDisallowAll"}])
    hdr = messages_ext.message_extras(row, carol["id"])["fwd_from"]
    check("Forwards = nobody: viewers see only the name", getattr(hdr, "from_id", None) is None and hdr.from_name == "Bob")
    await call(cb, "account.setPrivacy", key={"_": "inputPrivacyKeyForwards"}, rules=[{"_": "inputPrivacyValueAllowAll"}])
    check("rule changed back: the link is shown again (decided at display)",
          getattr(messages_ext.message_extras(row, carol["id"])["fwd_from"], "from_id", None) is not None)

    # AddedByPhone
    check("resolvePhone works by default", (await call(cc, "contacts.resolvePhone", phone=bob["phone"]))._ == "contacts.resolvedPeer")
    await call(cb, "account.setPrivacy", key={"_": "inputPrivacyKeyAddedByPhone"}, rules=[{"_": "inputPrivacyValueDisallowAll"}])
    check("AddedByPhone = nobody hides the number from resolvePhone",
          err_of(await call(cc, "contacts.resolvePhone", phone=bob["phone"])) == "PHONE_NOT_OCCUPIED")

    # NoPaidMessages
    paid_messages.set_price(alice["id"], 5)
    check("paid DM costs stars", paid_messages.required_for(dave["id"], alice["id"]) == 5)
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyNoPaidMessages"}, rules=[
        {"_": "inputPrivacyValueAllowUsers", "users": [iuser(dave)]}, {"_": "inputPrivacyValueDisallowAll"}])
    check("NoPaidMessages allow list sends for free", paid_messages.required_for(dave["id"], alice["id"]) == 0)
    check("others still pay", paid_messages.required_for(carol["id"], alice["id"]) == 5)

    # ============================ story forwarding ================================
    import velkryn.methods.stories.story_share as ss

    def photo(fid):
        db.save_file_part(fid, 0, b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9")
        return {"_": "inputMediaUploadedPhoto", "file": {"_": "inputFile", "id": fid, "parts": 1, "name": "a.jpg", "md5_checksum": ""}}

    def story_args(**kw):
        d = dict(media=photo(kw.pop("fid")), caption="", privacy_rules=[{"_": "inputPrivacyValueAllowAll"}],
                 random_id=kw.pop("rid"), period=86400)
        d.update(kw)
        return d

    r = await call(ca, "stories.sendStory", peer={"_": "inputPeerSelf"}, **story_args(fid=7001, rid=1))
    s1 = next(u.id for u in r.updates if u._ == "updateStoryID")
    r = await call(ca, "stories.sendStory", peer={"_": "inputPeerSelf"}, **story_args(fid=7002, rid=2, noforwards=True))
    s_nofwd = next(u.id for u in r.updates if u._ == "updateStoryID")
    r = await call(ca, "stories.sendStory", peer={"_": "inputPeerSelf"},
                   **story_args(fid=7003, rid=3, privacy_rules=[{"_": "inputPrivacyValueAllowContacts"}]))
    s_contacts = next(u.id for u in r.updates if u._ == "updateStoryID")

    async def repost(c, story, rid, **kw):
        return await call(c, "stories.sendStory", peer={"_": "inputPeerSelf"}, fwd_from_id=ipeer(alice), fwd_from_story=story,
                          media={"_": "inputMediaEmpty"}, privacy_rules=[{"_": "inputPrivacyValueAllowAll"}], random_id=rid,
                          period=86400, **kw)

    r = await repost(cb, s1, 10)
    check("repost of a public story works", getattr(r, "_", "") == "updates")
    bstory = next(u.story for u in r.updates if u._ == "updateStory")
    fh = bstory.fwd_from
    check("repost carries storyFwdHeader (author + original id)",
          fh is not None and getattr(fh, 'from').user_id == a and fh.story_id == s1 and not fh.modified)
    src = db.get_story(a, s1)
    check("repost reuses the source photo", db.get_story(bob["id"], bstory.id)["media_id"] == src["media_id"])
    check("noforwards story cannot be reposted", err_of(await repost(cb, s_nofwd, 11)) == "CHAT_FORWARDS_RESTRICTED")
    check("contacts-only story cannot be reposted", err_of(await repost(cb, s_contacts, 12)) == "CHAT_FORWARDS_RESTRICTED")
    check("unknown story", err_of(await repost(cb, 999, 13)) == "STORY_ID_INVALID")
    r = await call(cc, "stories.sendStory", peer={"_": "inputPeerSelf"}, fwd_from_id=ipeer(bob), fwd_from_story=bstory.id,
                   media={"_": "inputMediaEmpty"}, privacy_rules=[{"_": "inputPrivacyValueAllowAll"}], random_id=14, period=86400)
    cstory = next(u.story for u in r.updates if u._ == "updateStory")
    check("repost of a repost points at the original", getattr(cstory.fwd_from, 'from').user_id == a and cstory.fwd_from.story_id == s1)
    r = await call(cc, "stories.sendStory", peer={"_": "inputPeerSelf"}, fwd_from_id=ipeer(alice), fwd_from_story=s1, fwd_modified=True,
                   **story_args(fid=7004, rid=15))
    mstory = next(u.story for u in r.updates if u._ == "updateStory")
    check("repost with a new photo is marked modified", mstory.fwd_from.modified)

    # author's "Forwards" rule is applied per viewer
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyForwards"}, rules=[
        {"_": "inputPrivacyValueAllowContacts"}, {"_": "inputPrivacyValueDisallowAll"}])
    r = await call(cd, "stories.getStoriesByID", peer=ipeer(bob), id=[bstory.id])
    h = r.stories[0].fwd_from
    check("hidden author: a stranger sees only the name", getattr(h, "from", None) is None and h.from_name == "Alice")
    kdb.upsert_contact(a, dave["id"], "Dave", "", dave["phone"])
    r = await call(cd, "stories.getStoriesByID", peer=ipeer(bob), id=[bstory.id])
    check("allowed viewer sees the author", getattr(r.stories[0].fwd_from, "from", None) is not None)
    check("the author's user object travels with the stories", any(u.id == a for u in r.users))

    # shared to a chat
    r = await call(cb, "messages.sendMedia", peer=ipeer(carol), media={"_": "inputMediaStory", "peer": ipeer(alice), "id": s1},
                   message="", random_id=21)
    check("sendMedia(inputMediaStory) works", getattr(r, "_", "") in ("updates", "updateShortSentMessage"))
    smid = db.get_conn().execute("SELECT MAX(id) FROM messages WHERE media_kind='story'").fetchone()[0]
    check("message stored as a story share", smid is not None)
    msg = m_row = db.get_message(smid)
    med = m.__dict__.get("_") if False else None
    r = await call(cc, "messages.getHistory", peer=ipeer(bob), offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    sm = next(x for x in r.messages if getattr(x, "id", 0) == smid)
    check("carol receives messageMediaStory with the story",
          sm.media._ == "messageMediaStory" and sm.media.id == s1 and sm.media.peer.user_id == a and sm.media.story is not None)
    check("noforwards story cannot be sent to a chat",
          err_of(await call(cb, "messages.sendMedia", peer=ipeer(carol), media={"_": "inputMediaStory", "peer": ipeer(alice), "id": s_nofwd},
                            message="", random_id=22)) == "CHAT_FORWARDS_RESTRICTED")
    check("own noforwards story can be shared by the owner",
          getattr(await call(ca, "messages.sendMedia", peer=ipeer(carol), media={"_": "inputMediaStory", "peer": {"_": "inputPeerSelf"}, "id": s_nofwd},
                             message="", random_id=23), "_", "") in ("updates", "updateShortSentMessage"))

    # counters and public forwards
    r = await call(ca, "stories.getStoriesByID", peer={"_": "inputPeerSelf"}, id=[s1])
    check("forwards_count = reposts + chat shares", r.stories[0].views.forwards_count == 4)
    r = await call(ca, "stats.getStoryPublicForwards", peer={"_": "inputPeerSelf"}, id=s1, offset="", limit=10)
    check("public forwards list the public reposts", r._ == "stats.publicForwards" and r.count == 3
          and all(f._ == "publicForwardStory" for f in r.forwards))
    check("only the owner sees public forwards", err_of(await call(cb, "stats.getStoryPublicForwards", peer=ipeer(alice), id=s1, offset="", limit=10)) == "CHAT_ADMIN_REQUIRED")

    # ================================ folders ====================================
    title = {"_": "textWithEntities", "text": "Work", "entities": []}
    flt = lambda **k: {"_": "dialogFilter", "id": 2, "title": title, "pinned_peers": [], "include_peers": [], "exclude_peers": [], **k}
    check("empty folder is refused", err_of(await call(ca, "messages.updateDialogFilter", id=2, filter=flt())) == "FILTER_INCLUDE_EMPTY")
    bad = {"_": "inputPeerChannel", "channel_id": 999999, "access_hash": 1}
    check("unknown peer is refused", err_of(await call(ca, "messages.updateDialogFilter", id=2, filter=flt(include_peers=[bad]))) == "PEER_ID_INVALID")
    check("category folder without chats is fine", is_true(await call(ca, "messages.updateDialogFilter", id=2, filter=flt(groups=True))))
    ach = db.create_channel(a, "AChan", "", megagroup=True)
    db.add_chat_user(ach["id"], bob["id"], a)
    pc = {"_": "inputPeerChannel", "channel_id": ach["id"], "access_hash": ach["access_hash"]}
    check("folder with a chat and a user, duplicates dropped",
          is_true(await call(ca, "messages.updateDialogFilter", id=3, filter=flt(id=3, include_peers=[pc, pc, ipeer(bob)]))))
    r = await call(ca, "messages.getDialogFilters")
    f3 = next(f for f in r.filters if getattr(f, "id", 0) == 3)
    check("stored once, with the server's hash", len(f3.include_peers) == 2)
    db.get_conn().execute("DELETE FROM chat_participants WHERE chat_id = ? AND user_id = ?", (ach["id"], a))
    db.get_conn().commit()
    r = await call(ca, "messages.getDialogFilters")
    f3 = next(f for f in r.filters if getattr(f, "id", 0) == 3)
    check("a chat the user left drops out of the folder", [p._ for p in f3.include_peers] == ["inputPeerUser"])
    r = await call(ca, "messages.updateDialogFilter", id=4, filter={"_": "dialogFilterChatlist", "id": 4, "title": title,
                   "pinned_peers": [], "include_peers": [ipeer(bob)]})
    check("chatlist folder", is_true(r))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    raise SystemExit(0 if all(ok) else 1)


asyncio.run(run())
