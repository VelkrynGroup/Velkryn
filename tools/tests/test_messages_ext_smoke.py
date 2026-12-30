"""Smoke test for the messages_ext.py methods (pins, forwards, drafts, mentions, invites, ...).

Run with:  DISABLE_HR=1 python3 tools/test_messages_ext_smoke.py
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_messages_ext_smoke_test.sqlite3"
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
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    db.set_username(bob["id"], "bobby") if hasattr(db, "set_username") else None
    for i, u in enumerate((alice, bob, carol), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if getattr(res, "_", None) == "vector":
            res = list(res.data)  # bare Vector<X> answers: iterate the items
        if isinstance(res, list):
            for item in res:
                TL.encode(item)
        elif res is not None and not isinstance(res, bool):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ichat(chat):
        return {"_": "inputPeerChat", "chat_id": chat["id"]}

    def ichan(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    HIST = dict(offset_id=0, offset_date=0, add_offset=0, limit=50, max_id=0, min_id=0, hash=0)

    # ---------------- DM basics ----------------
    r1 = await call(ca, "messages.sendMessage", peer=ip(bob), message="hello bob", random_id=11)
    r2 = await call(ca, "messages.sendMessage", peer=ip(bob), message="second", random_id=12)
    r3 = await call(cb, "messages.sendMessage", peer=ip(alice), message="hi alice", random_id=13)
    m1, m2, m3 = r1.id, r2.id, r3.id

    r = await call(ca, "messages.getMessages", id=[{"_": "inputMessageID", "id": m1}, {"_": "inputMessageID", "id": m3}, {"_": "inputMessageID", "id": 99999}])
    check("getMessages returns existing visible ids only", sorted(x.id for x in r.messages) == sorted([m1, m3]))
    sec = db.send_message(bob["id"], carol["id"], "secret", entities=None)
    r = await call(ca, "messages.getMessages", id=[{"_": "inputMessageID", "id": sec["id"]}])
    check("getMessages hides foreign DMs", r.messages == [])

    # ---------------- pins in DM ----------------
    pushed.clear()
    r = await call(ca, "messages.updatePinnedMessage", peer=ip(bob), id=m1)
    names = [u._ for u in r.updates]
    check("pin -> updatePinnedMessages + service message", "updatePinnedMessages" in names and "updateNewMessage" in names)
    svc = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("pin service message has action + reply", svc.action._ == "messageActionPinMessage" and svc.reply_to.reply_to_msg_id == m1)
    check("bob receives the pin", any(i == bob["id"] for i, _ in pushed))
    h = await call(cb, "messages.getHistory", peer=ip(alice), **HIST)
    check("history marks pinned message", [x for x in h.messages if x.id == m1][0].pinned)
    s = await call(cb, "messages.search", peer=ip(alice), q="", filter={"_": "inputMessagesFilterPinned"}, min_date=0, max_date=0,
                   offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    check("search with pinned filter", [x.id for x in s.messages] == [m1])
    r = await call(ca, "messages.updatePinnedMessage", peer=ip(bob), id=m1)
    check("pin again is a no-op", r.updates == [])
    r = await call(ca, "messages.updatePinnedMessage", peer=ip(bob), id=m2, pm_oneside=True)
    check("one-sided pin has no service message", [u._ for u in r.updates] == ["updatePinnedMessages"])
    s = await call(cb, "messages.search", peer=ip(alice), q="", filter={"_": "inputMessagesFilterPinned"}, min_date=0, max_date=0,
                   offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    check("one-sided pin invisible to peer", [x.id for x in s.messages] == [m1])
    r = await call(ca, "messages.unpinAllMessages", peer=ip(bob))
    check("unpinAll -> affectedHistory(count=2)", r._ == "messages.affectedHistory" and r.pts_count == 2)
    r = await call(ca, "messages.unpinAllMessages", peer=ip(bob))
    check("unpinAll when empty", r.pts_count == 0)
    r = await call(ca, "messages.updatePinnedMessage", peer=ip(bob), id=999999)
    check("pin unknown id", err_of(r) == "MESSAGE_ID_INVALID")

    # ---------------- forwards ----------------
    pushed.clear()
    r = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[m1, m2], random_id=[101, 102], to_peer=ip(carol))
    new = [u for u in r.updates if u._ == "updateNewMessage"]
    check("forward 2 messages to a DM", len(new) == 2 and [u._ for u in r.updates].count("updateMessageID") == 2)
    check("forwarded copy has fwd_from header", new[0].message.fwd_from.from_id.user_id == alice["id"] and new[0].message.message == "hello bob")
    check("carol is pushed", any(i == carol["id"] for i, _ in pushed))
    r2_ = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[m1, m2], random_id=[101, 102], to_peer=ip(carol))
    check("retry with same random_id: no duplicates", [u for u in r2_.updates if u._ == "updateNewMessage"] == [])
    r = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[m1], random_id=[103], to_peer=ip(carol), drop_author=True)
    new = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("drop_author: no header", getattr(new, "fwd_from", None) is None)
    r = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[sec["id"]], random_id=[104], to_peer=ip(carol))
    check("forward of foreign message rejected", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[m1, m2], random_id=[1], to_peer=ip(carol))
    check("random_id count mismatch", err_of(r) == "RANDOM_ID_INVALID")

    # ---------------- basic group ----------------
    r = await call(ca, "messages.createChat", users=[iu(bob), iu(carol)], title="grp")
    grp = db.get_chat(r.updates[0].message.peer_id.chat_id if hasattr(r, "updates") and getattr(r.updates[0], "message", None) else r.chats[0].id) \
        if False else db.get_chat(r.updates.chats[0].id if hasattr(r, "updates") and hasattr(r.updates, "chats") else r.chats[0].id)
    r = await call(ca, "messages.forwardMessages", from_peer=ip(bob), id=[m1], random_id=[201], to_peer=ichat(grp))
    check("forward into a basic group", any(u._ == "updateNewMessage" for u in r.updates))
    g1 = [u for u in r.updates if u._ == "updateNewMessage"][0].message.id
    r = await call(ca, "messages.sendMessage", peer=ichat(grp), message="hey @bobby look", random_id=202)
    gm = [u for u in r.updates if u._ == "updateNewMessage"][0].message.id
    gcount = lambda: 0
    r = await call(ca, "messages.updatePinnedMessage", peer=ichat(grp), id=gm)
    check("pin in basic group", any(u._ == "updatePinnedMessages" for u in r.updates))
    full = await call(cb, "messages.getFullChat", chat_id=grp["id"])
    check("chatFull.pinned_msg_id", full.full_chat.pinned_msg_id == gm)
    r = await call(ca, "messages.getChats", id=[grp["id"], 424242])
    check("getChats", [c.id for c in r.chats] == [grp["id"]])
    r = await call(cb, "messages.getCommonChats", user_id=iu(alice), max_id=0, limit=10)
    check("getCommonChats", [c.id for c in r.chats] == [grp["id"]])

    # ---------------- mentions ----------------
    r = await call(cb, "messages.getUnreadMentions", peer=ichat(grp), offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)
    check("getUnreadMentions finds @bobby", [x.id for x in r.messages] == [gm] and r.messages[0].mentioned)
    d = await call(cb, "messages.getPeerDialogs", peers=[{"_": "inputDialogPeer", "peer": ichat(grp)}])
    check("dialog.unread_mentions_count == 1", d.dialogs[0].unread_mentions_count == 1)
    r = await call(cb, "messages.readMentions", peer=ichat(grp))
    check("readMentions", r._ == "messages.affectedHistory")
    r = await call(cb, "messages.getUnreadMentions", peer=ichat(grp), offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)
    check("no unread mentions afterwards", r.messages == [])

    # ---------------- drafts ----------------
    pushed.clear()
    r = await call(ca, "messages.saveDraft", peer=ip(bob), message="draft text")
    check("saveDraft -> true, other devices notified", r is True or getattr(r, "_", "") == "boolTrue")
    check("draft pushed", any(i == alice["id"] and p.updates[0]._ == "updateDraftMessage" for i, p in pushed))
    d = await call(ca, "messages.getPeerDialogs", peers=[{"_": "inputDialogPeer", "peer": ip(bob)}])
    check("dialog carries draft", d.dialogs[0].draft.message == "draft text")
    r = await call(ca, "messages.getAllDrafts")
    check("getAllDrafts", len(r.updates) == 1 and r.updates[0].draft.message == "draft text")
    await call(ca, "messages.clearAllDrafts")
    r = await call(ca, "messages.getAllDrafts")
    check("clearAllDrafts", r.updates == [])

    # ---------------- unread marks ----------------
    await call(ca, "messages.markDialogUnread", unread=True, peer={"_": "inputDialogPeer", "peer": ip(bob)})
    r = await call(ca, "messages.getDialogUnreadMarks")
    check("getDialogUnreadMarks", [x.peer.user_id for x in r] == [bob["id"]])
    d = await call(ca, "messages.getPeerDialogs", peers=[{"_": "inputDialogPeer", "peer": ip(bob)}])
    check("dialog.unread_mark", d.dialogs[0].unread_mark)
    await call(ca, "messages.markDialogUnread", peer={"_": "inputDialogPeer", "peer": ip(bob)})
    r = await call(ca, "messages.getDialogUnreadMarks")
    check("unmark", list(r) == [])

    # ---------------- noforwards ----------------
    r = await call(cb, "messages.toggleNoForwards", peer=ichat(grp), enabled=True)
    check("only the creator toggles noforwards", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "messages.toggleNoForwards", peer=ichat(grp), enabled=True)
    check("toggleNoForwards", getattr(r, "_", "") == "updates")
    r = await call(cb, "messages.forwardMessages", from_peer=ichat(grp), id=[gm], random_id=[301], to_peer=ip(carol))
    check("forward from protected chat", err_of(r) == "CHAT_FORWARDS_RESTRICTED")
    h = await call(cb, "messages.getHistory", peer=ichat(grp), **HIST)
    check("messages carry noforwards", all(x.noforwards for x in h.messages if x._ == "message"))

    # ---------------- channel: views / forwards / pins ----------------
    r = await call(ca, "channels.createChannel", title="news", about="", broadcast=True)
    ch = db.get_chat(r.chats[0].id)
    r = await call(ca, "messages.sendMessage", peer=ichan(ch), message="post 1", random_id=401)
    post = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    r = await call(ca, "messages.getMessagesViews", peer=ichan(ch), id=[post], increment=True)
    check("getMessagesViews", r.views[0].views == 1)
    r = await call(ca, "messages.forwardMessages", from_peer=ichan(ch), id=[post], random_id=[402], to_peer=ip(bob))
    fwd = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("forward channel post: header points at channel", fwd.fwd_from.from_id.channel_id == ch["id"] and fwd.fwd_from.channel_post == post)
    r = await call(ca, "messages.getMessagesViews", peer=ichan(ch), id=[post], increment=False)
    check("forwards counter", r.views[0].forwards == 1)
    r = await call(ca, "messages.updatePinnedMessage", peer=ichan(ch), id=post)
    check("pin in channel -> updatePinnedChannelMessages", any(u._ == "updatePinnedChannelMessages" for u in r.updates))

    # ---------------- contents / receipts ----------------
    r = await call(cb, "messages.readMessageContents", id=[m1])
    check("readMessageContents", r._ == "messages.affectedMessages" and r.pts_count == 1)
    r = await call(ca, "messages.receivedMessages", max_id=10)
    check("receivedMessages", list(r) == [])

    # ---------------- read dates ----------------
    r = await call(ca, "messages.getOutboxReadDate", peer=ip(bob), msg_id=m1)
    check("outbox read date before reading", err_of(r) == "MESSAGE_NOT_READ_YET" or r._ == "outboxReadDate")
    db.mark_history_read(bob["id"], "user", alice["id"], m2)
    r = await call(ca, "messages.getOutboxReadDate", peer=ip(bob), msg_id=m1)
    check("getOutboxReadDate after reading", r._ == "outboxReadDate" and r.date > 0)
    r = await call(ca, "messages.getMessageReadParticipants", peer=ip(bob), msg_id=m1)
    check("getMessageReadParticipants (DM)", [x.user_id for x in r] == [bob["id"]])
    db.mark_history_read(carol["id"], "chat", grp["id"], gm)
    r = await call(ca, "messages.getMessageReadParticipants", peer=ichat(grp), msg_id=gm)
    check("getMessageReadParticipants (group)", [x.user_id for x in r] == [carol["id"]])

    # ---------------- reports / spam bar ----------------
    r = await call(cb, "messages.getPeerSettings", peer=ip(carol))
    check("settings bar shown for a stranger", r.settings.add_contact)
    await call(cb, "messages.hidePeerSettingsBar", peer=ip(carol))
    r = await call(cb, "messages.getPeerSettings", peer=ip(carol))
    check("hidePeerSettingsBar", not getattr(r.settings, "add_contact", False))
    r = await call(cb, "messages.reportSpam", peer=ip(alice))
    check("reportSpam", r is True or getattr(r, "_", "") == "boolTrue")
    r = await call(ca, "messages.report", peer=ip(bob), id=[m1], option=b"", message="")
    check("report step 1: choose option", r._ == "reportResultChooseOption" and len(r.options) >= 3)
    r = await call(ca, "messages.report", peer=ip(bob), id=[m1], option=b"other", message="")
    check("report step 2: other needs a comment", r._ == "reportResultAddComment")
    r = await call(ca, "messages.report", peer=ip(bob), id=[m1], option=b"other", message="rude")
    check("report step 3: reported", r._ == "reportResultReported")
    r = await call(ca, "messages.report", peer=ip(bob), id=[], option=b"", message="")
    check("report PEER step 1 (empty id): choose option", r._ == "reportResultChooseOption" and len(r.options) >= 3)
    r = await call(ca, "messages.report", peer=ip(bob), id=[], option=b"other", message="")
    check("report PEER step 2: other needs a comment", r._ == "reportResultAddComment")
    r = await call(ca, "messages.report", peer=ip(bob), id=[], option=b"spam", message="")
    check("report PEER step 3: reported, stored in peer_reports",
          r._ == "reportResultReported" and db.get_conn().execute("SELECT COUNT(*) FROM peer_reports WHERE user_id=? AND peer_id=? AND reason='spam'", (alice["id"], bob["id"])).fetchone()[0] >= 1)
    r = await call(ca, "messages.report", peer=ip(alice), id=[], option=b"spam", message="")
    check("report PEER: yourself -> PEER_ID_INVALID", getattr(r, "error_message", None) == "PEER_ID_INVALID")
    r = await call(ca, "messages.report", peer=ip(bob), id=[999999], option=b"spam", message="")
    check("report: unknown message id still -> MESSAGE_ID_INVALID", getattr(r, "error_message", None) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.report", peer=ip(bob), id=[m1], option=b"nope", message="")
    check("report invalid option", err_of(r) == "OPTION_INVALID")

    # ---------------- calendar / screenshot ----------------
    r = await call(ca, "messages.getSearchResultsCalendar", peer=ip(bob), filter={"_": "inputMessagesFilterEmpty"}, offset_id=0, offset_date=0)
    check("getSearchResultsCalendar", r.count >= 3 and len(r.periods) == 1 and r.periods[0].count >= 3)
    r = await call(ca, "messages.sendScreenshotNotification", peer=ip(bob), reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": m1}, random_id=501)
    svc = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("screenshot notification", svc.action._ == "messageActionScreenshotTaken")

    # ---------------- invite links ----------------
    r = await call(ca, "messages.exportChatInvite", peer=ichat(grp), title="friends", usage_limit=1)
    check("exportChatInvite with options creates a separate link", r.title == "friends" and r.usage_limit == 1 and not r.permanent)
    link = r.link
    perm = await call(ca, "messages.exportChatInvite", peer=ichat(grp))
    check("plain exportChatInvite still returns the permanent link", perm.permanent and perm.link != link)
    r = await call(ca, "messages.getExportedChatInvites", peer=ichat(grp), admin_id=iu(alice), limit=10)
    check("getExportedChatInvites lists both", r.count == 2)
    r = await call(ca, "messages.getExportedChatInvite", peer=ichat(grp), link=link)
    check("getExportedChatInvite", r.invite.link == link)
    r = await call(ca, "messages.editExportedChatInvite", peer=ichat(grp), link=link, title="renamed", usage_limit=5)
    check("editExportedChatInvite", r.invite.title == "renamed" and r.invite.usage_limit == 5)
    r = await call(ca, "messages.getAdminsWithInvites", peer=ichat(grp))
    check("getAdminsWithInvites", r.admins[0].admin_id == alice["id"] and r.admins[0].invites_count == 2)
    r = await call(ca, "messages.deleteExportedChatInvite", peer=ichat(grp), link=link)
    check("can't delete an active link", err_of(r) == "INVITE_REVOKED_MISSING")
    r = await call(ca, "messages.editExportedChatInvite", peer=ichat(grp), link=link, revoked=True)
    check("revoke", r.invite.revoked)
    r = await call(ca, "messages.getExportedChatInvites", peer=ichat(grp), admin_id=iu(alice), revoked=True, limit=10)
    check("revoked list", r.count == 1)
    r = await call(ca, "messages.deleteExportedChatInvite", peer=ichat(grp), link=link)
    check("delete revoked link", r is True or getattr(r, "_", "") == "boolTrue")
    r = await call(ca, "messages.editExportedChatInvite", peer=ichat(grp), link=perm.link, revoked=True)
    check("revoking the permanent link returns a replacement", r._ == "messages.exportedChatInviteReplaced" and r.new_invite.permanent and r.new_invite.link != perm.link)
    # usage limit on import
    lim = await call(ca, "messages.exportChatInvite", peer=ichat(grp), usage_limit=1)
    h = lim.link.rsplit("/", 1)[-1]
    dave = db.create_user(phone="+10000000004", first_name="Dave", last_name="")
    erin = db.create_user(phone="+10000000005", first_name="Erin", last_name="")
    for i, u in ((4, dave), (5, erin)):
        db.bind_session(str(i), u["id"])
    cd, ce = FakeClient(pilt, 4), FakeClient(pilt, 5)
    r = await call(cd, "messages.importChatInvite", hash=h)
    check("first import works", err_of(r) is None)
    r = await call(ce, "messages.importChatInvite", hash=h)
    check("usage_limit exhausted", err_of(r) == "USERS_TOO_MUCH")
    d_ = await call(ca, "messages.exportChatInvite", peer=ichat(grp), request_needed=True)
    r = await call(ce, "messages.importChatInvite", hash=d_.link.rsplit("/", 1)[-1])
    check("request_needed link", err_of(r) == "INVITE_REQUEST_SENT")

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
