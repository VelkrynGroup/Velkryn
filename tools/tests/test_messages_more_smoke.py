"""Smoke test for messages_more.py (scheduled, auto-delete, quick replies, fact checks, forum topics, misc).

Run with:  DISABLE_HR=1 python3 tools/test_messages_more_smoke.py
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

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_messages_more_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.messages.messages_more as msm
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
    for i, u in enumerate((alice, bob, carol), 1):
        db.bind_session(str(i), u["id"])
        import velkryn.methods.premium.premium as _prem; _prem.grant(u["id"], 30)  # quick replies are Premium-gated
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if isinstance(res, list):
            for item in res:
                TL.encode(item)
        elif res is not None and not isinstance(res, bool):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def A(o, name, default=None):
        """Optional TL fields are simply absent when unset."""
        try:
            return getattr(o, name)
        except AttributeError:
            return default

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ichat(chat):
        return {"_": "inputPeerChat", "chat_id": chat["id"]}

    def ichan(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ich(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def iuser(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    HIST = dict(offset_id=0, offset_date=0, add_offset=0, limit=50, max_id=0, min_id=0, hash=0)
    now = int(time.time())

    # ---------------- plain send still works ----------------
    r = await call(ca, "messages.sendMessage", peer=ip(bob), message="plain", random_id=1)
    check("plain sendMessage still works", r._ == "updateShortSentMessage")

    # ---------------- scheduled messages ----------------
    r = await call(ca, "messages.sendMessage", peer=ip(bob), message="later", random_id=2, schedule_date=now + 3600)
    names = [u._ for u in r.updates]
    check("schedule -> updateMessageID + updateNewScheduledMessage", names == ["updateMessageID", "updateNewScheduledMessage"])
    s1 = r.updates[1].message
    check("scheduled message carries schedule date and text", s1.date == now + 3600 and s1.message == "later")
    check("scheduled message is not in the real history",
          not [x for x in (await call(cb, "messages.getHistory", peer=ip(alice), **HIST)).messages if A(x, "message") == "later"])
    h = await call(ca, "messages.getScheduledHistory", peer=ip(bob), hash=0)
    check("getScheduledHistory lists it", [x.id for x in h.messages] == [s1.id])
    h = await call(ca, "messages.getScheduledMessages", peer=ip(bob), id=[s1.id, 999])
    check("getScheduledMessages by id", [x.id for x in h.messages] == [s1.id])
    h = await call(cb, "messages.getScheduledHistory", peer=ip(alice), hash=0)
    check("scheduled messages are private to the sender", h.messages == [])
    full = await call(ca, "users.getFullUser", id=iuser(bob))
    check("userFull.has_scheduled", A(full.full_user, "has_scheduled"))
    check("past schedule date rejected", err_of(await call(ca, "messages.sendMessage", peer=ip(bob), message="x", random_id=3, schedule_date=now - 5)) == "SCHEDULE_DATE_INVALID")
    check("too far schedule date rejected", err_of(await call(ca, "messages.sendMessage", peer=ip(bob), message="x", random_id=4, schedule_date=now + 400 * 86400)) == "SCHEDULE_DATE_TOO_LATE")
    check("empty scheduled message rejected", err_of(await call(ca, "messages.sendMessage", peer=ip(bob), message="", random_id=5, schedule_date=now + 600)) == "MESSAGE_EMPTY")
    r = await call(ca, "messages.sendMessage", peer=ip(bob), message="later", random_id=2, schedule_date=now + 3600)
    check("retry with same random_id is not duplicated", len((await call(ca, "messages.getScheduledHistory", peer=ip(bob), hash=0)).messages) == 1)

    pushed.clear()
    r = await call(ca, "messages.deleteScheduledMessages", peer=ip(bob), id=[s1.id])
    check("deleteScheduledMessages", r.updates[0]._ == "updateDeleteScheduledMessages" and r.updates[0].messages == [s1.id])
    check("scheduled list empty after delete", (await call(ca, "messages.getScheduledHistory", peer=ip(bob), hash=0)).messages == [])
    check("has_scheduled cleared", not A((await call(ca, "users.getFullUser", id=iuser(bob))).full_user, "has_scheduled"))

    # due delivery
    r = await call(ca, "messages.sendMessage", peer=ip(bob), message="due soon", random_id=6, schedule_date=now + 60,
                   entities=[{"_": "messageEntityBold", "offset": 0, "length": 3}])
    sid = r.updates[1].message.id
    check("entities kept on scheduled message", A(r.updates[1].message, "entities") and r.updates[1].message.entities[0]._ == "messageEntityBold")
    pushed.clear()
    check("not delivered before its time", await msm.run_due() == 0)
    db.get_conn().execute("UPDATE sched_msgs SET schedule_date=? WHERE id=?", (int(time.time()) - 1, sid))
    db.get_conn().commit()
    check("run_due delivers", await msm.run_due() == 1)
    hist = await call(cb, "messages.getHistory", peer=ip(alice), **HIST)
    delivered = [x for x in hist.messages if A(x, "message") == "due soon"]
    check("delivered message is in the history", len(delivered) == 1 and A(delivered[0], "entities"))
    check("scheduled row is gone", (await call(ca, "messages.getScheduledHistory", peer=ip(bob), hash=0)).messages == [])
    dels = [p for uid, p in pushed if uid == alice["id"] and any(getattr(u, "_", "") == "updateDeleteScheduledMessages" for u in getattr(p, "updates", []))]
    check("sender is told about delivery (sent_messages)", dels and A([u for u in dels[0].updates if u._ == "updateDeleteScheduledMessages"][0], "sent_messages") == [delivered[0].id])
    check("recipient got the message pushed", any(uid == bob["id"] for uid, _ in pushed))

    # sendScheduledMessages (send now) + group
    r = await call(ca, "messages.createChat", users=[iuser(bob), iuser(carol)], title="grp")
    grp = db.get_chat((r.updates.chats if hasattr(r, "updates") and hasattr(r.updates, "chats") else r.chats)[0].id)
    r = await call(ca, "messages.sendMessage", peer=ichat(grp), message="group later", random_id=7, schedule_date=now + 900)
    gid = r.updates[1].message.id
    r = await call(ca, "messages.sendScheduledMessages", peer=ichat(grp), id=[gid])
    upd = [u for u in r.updates if u._ == "updateDeleteScheduledMessages"][0]
    check("sendScheduledMessages -> delete update with sent id", upd.messages == [gid] and len(A(upd, "sent_messages", [])) == 1)
    gh = await call(cb, "messages.getHistory", peer=ichat(grp), **HIST)
    check("group message delivered now", any(A(x, "message") == "group later" for x in gh.messages))
    check("sendScheduledMessages with unknown ids", err_of(await call(ca, "messages.sendScheduledMessages", peer=ichat(grp), id=[4242])) == "MESSAGE_ID_INVALID")
    cm = await call(ca, "channels.createChannel", megagroup=True, title="Mega", about="")
    M = db.get_chat(cm.chats[0].id)
    await call(ca, "channels.inviteToChannel", channel=ich(M), users=[iuser(bob), iuser(carol)])
    r = await call(cb, "messages.sendMessage", peer=ichan(M), message="mega later", random_id=8, schedule_date=now + 900)
    mid = r.updates[1].message.id
    db.get_conn().execute("UPDATE sched_msgs SET schedule_date=? WHERE id=?", (int(time.time()) - 1, mid))
    db.get_conn().commit()
    await msm.run_due()
    mh = await call(ca, "messages.getHistory", peer=ichan(M), **HIST)
    check("scheduled message delivered into a supergroup", any(A(x, "message") == "mega later" for x in mh.messages))
    check("bob cannot schedule into a broadcast channel",
          err_of(await call(cb, "messages.sendMessage", peer=ichan(db.get_chat((await call(ca, "channels.createChannel", broadcast=True, title="B", about="")).chats[0].id)), message="x", random_id=9, schedule_date=now + 900)) in ("CHAT_WRITE_FORBIDDEN", "PEER_ID_INVALID"))

    # ---------------- auto-delete timers ----------------
    check("default history ttl starts at 0", (await call(ca, "messages.getDefaultHistoryTTL")).period == 0)
    check("setDefaultHistoryTTL", is_true(await call(ca, "messages.setDefaultHistoryTTL", period=86400)))
    check("getDefaultHistoryTTL returns it", (await call(ca, "messages.getDefaultHistoryTTL")).period == 86400)
    check("bad ttl rejected", err_of(await call(ca, "messages.setDefaultHistoryTTL", period=-5)) == "TTL_PERIOD_INVALID")
    r = await call(ca, "messages.setHistoryTTL", peer=ip(bob), period=3600)
    svc = [u for u in r.updates if u._ == "updateNewMessage"][0].message
    check("setHistoryTTL -> service message", svc.action._ == "messageActionSetMessagesTTL" and svc.action.period == 3600)
    check("userFull.ttl_period (both sides)", (await call(ca, "users.getFullUser", id=iuser(bob))).full_user.ttl_period == 3600
          and (await call(cb, "users.getFullUser", id=iuser(alice))).full_user.ttl_period == 3600)
    check("setHistoryTTL same value is a no-op", (await call(ca, "messages.setHistoryTTL", peer=ip(bob), period=3600)).updates == [])
    old = db.send_message(alice["id"], bob["id"], "old one", entities=None)
    db.get_conn().execute("UPDATE messages SET date=? WHERE id=?", (int(time.time()) - 7200, old["id"]))
    db.get_conn().commit()
    pushed.clear()
    check("sweeper deletes expired messages", await msm.sweep_ttl() >= 1 and db.get_message(old["id"]) is None)
    check("sweeper tells the peers", any(uid == bob["id"] for uid, _ in pushed))
    r = await call(ca, "messages.setHistoryTTL", peer=ip(bob), period=0)
    check("ttl can be disabled", A((await call(ca, "users.getFullUser", id=iuser(bob))).full_user, "ttl_period") in (None, 0))
    check("non-admin cannot set group ttl", err_of(await call(cb, "messages.setHistoryTTL", peer=ichan(M), period=3600)) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "messages.setHistoryTTL", peer=ichan(M), period=7200)
    check("admin sets supergroup ttl", any(u._ == "updateNewChannelMessage" for u in r.updates))

    # ---------------- quick replies ----------------
    check("checkQuickReplyShortcut free", is_true(await call(ca, "messages.checkQuickReplyShortcut", shortcut="hello")))
    check("checkQuickReplyShortcut invalid", not is_true(await call(ca, "messages.checkQuickReplyShortcut", shortcut="bad name!")))
    me_self = {"_": "inputPeerSelf"}
    r = await call(ca, "messages.sendMessage", peer=me_self, message="Hello! How can I help?", random_id=21,
                   quick_reply_shortcut={"_": "inputQuickReplyShortcut", "shortcut": "hello"})
    names = [u._ for u in r.updates]
    check("quick reply stored -> new shortcut + message", names == ["updateMessageID", "updateNewQuickReply", "updateQuickReplyMessage"])
    qid = [u for u in r.updates if u._ == "updateNewQuickReply"][0].quick_reply.shortcut_id
    qm1 = [u for u in r.updates if u._ == "updateQuickReplyMessage"][0].message
    check("quick reply message has shortcut id", qm1.quick_reply_shortcut_id == qid)
    r = await call(ca, "messages.sendMessage", peer=me_self, message="Second line", random_id=22,
                   quick_reply_shortcut={"_": "inputQuickReplyShortcutId", "shortcut_id": qid})
    qm2 = [u for u in r.updates if u._ == "updateQuickReplyMessage"][0].message
    check("second message goes into same shortcut", "updateNewQuickReply" not in [u._ for u in r.updates])
    check("checkQuickReplyShortcut taken", not is_true(await call(ca, "messages.checkQuickReplyShortcut", shortcut="hello")))
    r = await call(ca, "messages.getQuickReplies", hash=0)
    check("getQuickReplies", r._ == "messages.quickReplies" and r.quick_replies[0].count == 2 and r.quick_replies[0].top_message == qm2.id and r.messages[0].id == qm2.id)
    r2 = await call(ca, "messages.getQuickReplies", hash=msm._qr_hash(alice["id"]) if hasattr(msm, "_qr_hash") else 0)
    r = await call(ca, "messages.sendMessage", peer=me_self, message="x", random_id=23,
                   quick_reply_shortcut={"_": "inputQuickReplyShortcut", "shortcut": "away"})
    qid2 = [u for u in r.updates if u._ == "updateNewQuickReply"][0].quick_reply.shortcut_id
    check("bad shortcut name rejected", err_of(await call(ca, "messages.sendMessage", peer=me_self, message="x", random_id=24, quick_reply_shortcut={"_": "inputQuickReplyShortcut", "shortcut": "no spaces"})) == "SHORTCUT_INVALID")
    check("unknown shortcut id rejected", err_of(await call(ca, "messages.sendMessage", peer=me_self, message="x", random_id=25, quick_reply_shortcut={"_": "inputQuickReplyShortcutId", "shortcut_id": 9999})) == "SHORTCUT_INVALID")
    check("reorderQuickReplies", is_true(await call(ca, "messages.reorderQuickReplies", order=[qid2, qid])))
    r = await call(ca, "messages.getQuickReplies", hash=0)
    check("order applied", [q.shortcut_id for q in r.quick_replies] == [qid2, qid])
    check("editQuickReplyShortcut", is_true(await call(ca, "messages.editQuickReplyShortcut", shortcut_id=qid2, shortcut="away2")))
    check("rename to existing name fails", err_of(await call(ca, "messages.editQuickReplyShortcut", shortcut_id=qid2, shortcut="hello")) == "SHORTCUT_OCCUPIED")
    r = await call(ca, "messages.getQuickReplyMessages", shortcut_id=qid, hash=0)
    check("getQuickReplyMessages", [x.id for x in r.messages] == [qm1.id, qm2.id])
    r = await call(ca, "messages.getQuickReplyMessages", shortcut_id=qid, id=[qm2.id], hash=0)
    check("getQuickReplyMessages by id", [x.id for x in r.messages] == [qm2.id])
    check("foreign user cannot read shortcut", err_of(await call(cb, "messages.getQuickReplyMessages", shortcut_id=qid, hash=0)) == "SHORTCUT_INVALID")
    r = await call(ca, "messages.sendQuickReplyMessages", peer=ip(bob), shortcut_id=qid, id=[qm1.id, qm2.id], random_id=[31, 32])
    check("sendQuickReplyMessages returns ids + new messages",
          [u._ for u in r.updates].count("updateMessageID") == 2 and [u._ for u in r.updates].count("updateNewMessage") == 2)
    bh = await call(cb, "messages.getHistory", peer=ip(alice), **HIST)
    check("bob received both template messages", {"Hello! How can I help?", "Second line"} <= {A(x, "message") for x in bh.messages})
    r = await call(ca, "messages.sendQuickReplyMessages", peer=ichat(grp), shortcut_id=qid, id=[qm1.id], random_id=[33])
    check("sendQuickReplyMessages into a group", any(u._ == "updateNewMessage" for u in r.updates))
    check("sendQuickReplyMessages bad id", err_of(await call(ca, "messages.sendQuickReplyMessages", peer=ip(bob), shortcut_id=qid, id=[77777], random_id=[34])) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.deleteQuickReplyMessages", shortcut_id=qid, id=[qm1.id])
    check("deleteQuickReplyMessages", r.updates[0]._ == "updateDeleteQuickReplyMessages" and len(r.updates) == 1)
    r = await call(ca, "messages.deleteQuickReplyMessages", shortcut_id=qid, id=[qm2.id])
    check("last message removes the shortcut", [u._ for u in r.updates] == ["updateDeleteQuickReplyMessages", "updateDeleteQuickReply"])
    check("deleteQuickReplyShortcut", is_true(await call(ca, "messages.deleteQuickReplyShortcut", shortcut_id=qid2)))
    check("deleted shortcut is invalid", err_of(await call(ca, "messages.deleteQuickReplyShortcut", shortcut_id=qid2)) == "SHORTCUT_INVALID")
    check("getQuickReplies empty", (await call(ca, "messages.getQuickReplies", hash=0)).quick_replies == [])

    # ---------------- fact checks ----------------
    post = await call(ca, "messages.sendMessage", peer=ichan(M), message="claim: the earth is flat", random_id=41)
    pid = [u for u in post.updates if u._ == "updateNewChannelMessage"][0].message.id
    fc_text = {"_": "textWithEntities", "text": "This claim is false.", "entities": []}
    check("only admins fact-check by default", err_of(await call(cb, "messages.editFactCheck", peer=ichan(M), msg_id=pid, text=fc_text)) == "USER_PERMISSION_DENIED")
    r = await call(ca, "messages.editFactCheck", peer=ichan(M), msg_id=pid, text=fc_text)
    edit = [u for u in r.updates if u._ == "updateEditChannelMessage"]
    check("editFactCheck -> updateEditChannelMessage with factcheck", edit and edit[0].message.factcheck.text.text == "This claim is false.")
    r = await call(cb, "messages.getFactCheck", peer=ichan(M), msg_id=[pid, 999999])
    check("getFactCheck returns text / empty", r.data[0].text.text == "This claim is false." and r.data[0].hash != 0 and r.data[1].hash == 0)
    mh = await call(cb, "messages.getHistory", peer=ichan(M), **HIST)
    check("history shows the fact check", A([x for x in mh.messages if x.id == pid][0], "factcheck") is not None)
    check("empty fact check rejected", err_of(await call(ca, "messages.editFactCheck", peer=ichan(M), msg_id=pid, text={"_": "textWithEntities", "text": " ", "entities": []})) == "MESSAGE_EMPTY")
    check("fact check of unknown message", err_of(await call(ca, "messages.editFactCheck", peer=ichan(M), msg_id=424242, text=fc_text)) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.deleteFactCheck", peer=ichan(M), msg_id=pid)
    check("deleteFactCheck", any(u._ == "updateEditChannelMessage" for u in r.updates))
    check("deleteFactCheck twice is a no-op", (await call(ca, "messages.deleteFactCheck", peer=ichan(M), msg_id=pid)).updates == [])
    mh = await call(cb, "messages.getHistory", peer=ichan(M), **HIST)
    check("fact check gone from history", A([x for x in mh.messages if x.id == pid][0], "factcheck") is None)

    # ---------------- forum topics ----------------
    check("topics need a forum", err_of(await call(ca, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=0, offset_topic=0, limit=20)) == "CHANNEL_FORUM_MISSING")
    await call(ca, "channels.toggleForum", channel=ich(M), enabled=True, tabs=False)
    r = await call(ca, "messages.createForumTopic", peer=ichan(M), title="Releases", random_id=51, icon_color=0x6FB9F0)
    ups = [u._ for u in r.updates]
    check("createForumTopic -> id mapping + service message", ups[0] == "updateMessageID" and "updateNewChannelMessage" in ups)
    smsg = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    T1 = smsg.id
    check("service message is a topic-create action", smsg.action._ == "messageActionTopicCreate" and smsg.action.title == "Releases")
    r = await call(cb, "messages.createForumTopic", peer=ichan(M), title="Bob's ideas", random_id=52)
    T2 = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    check("members can create topics", T2 != T1)
    check("empty title rejected", err_of(await call(ca, "messages.createForumTopic", peer=ichan(M), title="  ", random_id=53)) == "TOPIC_TITLE_EMPTY")
    # a message inside topic T1
    r = await call(ca, "messages.sendMessage", peer=ichan(M), message="v2 is out", random_id=54,
                   reply_to={"_": "inputReplyToMessage", "reply_to_msg_id": T1, "top_msg_id": T1})
    inmsg = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    ft = await call(ca, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=0, offset_topic=0, limit=20)
    by = {t.id: t for t in ft.topics}
    check("getForumTopics lists General + both topics", set(by) == {1, T1, T2} and ft.count == 3)
    check("topic top_message follows its messages", by[T1].top_message == inmsg.id and by[T2].top_message == T2)
    check("topic flags", not A(by[T2], "my") and A(by[T1], "my") and by[T1].title == "Releases")
    check("topics ordered by top message", [t.id for t in ft.topics][:2] == [T1, T2] and ft.topics[-1].id == 1)
    check("top messages included", {x.id for x in ft.messages} >= {inmsg.id, T2})
    check("getForumTopics search", [t.id for t in (await call(ca, "messages.getForumTopics", peer=ichan(M), q="idea", offset_date=0, offset_id=0, offset_topic=0, limit=20)).topics] == [T2])
    pg = await call(ca, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=inmsg.id, offset_topic=T1, limit=1)
    check("pagination continues after offset_topic", [t.id for t in pg.topics] == [T2])
    r = await call(ca, "messages.getForumTopicsByID", peer=ichan(M), topics=[T1, 999999])
    check("getForumTopicsByID (+deleted marker)", r.topics[0].id == T1 and r.topics[1]._ == "forumTopicDeleted")
    r = await call(ca, "messages.editForumTopic", peer=ichan(M), topic_id=T1, title="Releases 2", closed=True)
    sv = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("editForumTopic -> topic-edit service message", sv.action._ == "messageActionTopicEdit" and sv.action.title == "Releases 2" and sv.action._ == "messageActionTopicEdit")
    t1 = (await call(ca, "messages.getForumTopicsByID", peer=ichan(M), topics=[T1])).topics[0]
    check("edit applied", t1.title == "Releases 2" and A(t1, "closed"))
    check("edit without changes", err_of(await call(ca, "messages.editForumTopic", peer=ichan(M), topic_id=T1, title="Releases 2")) == "TOPIC_NOT_MODIFIED")
    check("others cannot edit my topic", err_of(await call(cc, "messages.editForumTopic", peer=ichan(M), topic_id=T1, title="hax")) == "CHAT_ADMIN_REQUIRED")
    check("unknown topic", err_of(await call(ca, "messages.editForumTopic", peer=ichan(M), topic_id=31337, title="x")) == "TOPIC_ID_INVALID")
    r = await call(ca, "messages.editForumTopic", peer=ichan(M), topic_id=1, hidden=True)
    check("General can be hidden", A((await call(ca, "messages.getForumTopicsByID", peer=ichan(M), topics=[1])).topics[0], "hidden"))
    check("hidden General is not listed for members", 1 not in [t.id for t in (await call(cb, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=0, offset_topic=0, limit=20)).topics])
    r = await call(ca, "messages.updatePinnedForumTopic", peer=ichan(M), topic_id=T2, pinned=True)
    check("pin topic", r.updates[0]._ == "updatePinnedForumTopic" and A(r.updates[0], "pinned") and r.updates[0].topic_id == T2)
    ft = await call(ca, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=0, offset_topic=0, limit=20)
    check("pinned topic comes first", ft.topics[0].id == T2 and A(ft.topics[0], "pinned"))
    check("pin twice is a no-op", (await call(ca, "messages.updatePinnedForumTopic", peer=ichan(M), topic_id=T2, pinned=True)).updates == [])
    r = await call(ca, "messages.updatePinnedForumTopic", peer=ichan(M), topic_id=T1, pinned=True)
    r = await call(ca, "messages.reorderPinnedForumTopics", peer=ichan(M), order=[T1, T2])
    check("reorderPinnedForumTopics", r.updates[0]._ == "updatePinnedForumTopics" and r.updates[0].order == [T1, T2])
    ft = await call(ca, "messages.getForumTopics", peer=ichan(M), offset_date=0, offset_id=0, offset_topic=0, limit=20)
    check("pinned order applied", [t.id for t in ft.topics][:2] == [T1, T2])
    check("reorder with unknown topic", err_of(await call(ca, "messages.reorderPinnedForumTopics", peer=ichan(M), order=[T1, 31337])) == "TOPIC_ID_INVALID")
    check("non-admin cannot pin", err_of(await call(cb, "messages.updatePinnedForumTopic", peer=ichan(M), topic_id=T1, pinned=False)) == "CHAT_ADMIN_REQUIRED")
    pushed.clear()
    r = await call(ca, "messages.deleteTopicHistory", peer=ichan(M), top_msg_id=T1)
    check("deleteTopicHistory counts messages (topic msg + post + edit service)", r._ == "messages.affectedHistory" and r.pts_count >= 2)
    check("topic messages are gone", db.get_message(inmsg.id) is None and db.get_message(T1) is None)
    check("topic is gone", (await call(ca, "messages.getForumTopicsByID", peer=ichan(M), topics=[T1])).topics[0]._ == "forumTopicDeleted")
    check("members were notified", any(uid == bob["id"] for uid, _ in pushed))
    check("General history cannot be deleted this way", err_of(await call(ca, "messages.deleteTopicHistory", peer=ichan(M), top_msg_id=1)) == "TOPIC_ID_INVALID")
    check("non-admin cannot clear a foreign topic", err_of(await call(cc, "messages.deleteTopicHistory", peer=ichan(M), top_msg_id=T2)) == "CHAT_ADMIN_REQUIRED")

    # ---------------- misc ----------------
    check("reportMessagesDelivery", is_true(await call(ca, "messages.reportMessagesDelivery", peer=ip(bob), id=[delivered[0].id], push=True)))
    check("togglePeerTranslations on", is_true(await call(ca, "messages.togglePeerTranslations", peer=ip(bob), disabled=True)))
    check("userFull.translations_disabled", A((await call(ca, "users.getFullUser", id=iuser(bob))).full_user, "translations_disabled"))
    check("togglePeerTranslations off", is_true(await call(ca, "messages.togglePeerTranslations", peer=ip(bob), disabled=False)))
    check("translations flag cleared", not A((await call(ca, "users.getFullUser", id=iuser(bob))).full_user, "translations_disabled"))
    check("toggleDialogFilterTags", is_true(await call(ca, "messages.toggleDialogFilterTags", enabled=True)))
    df = await call(ca, "messages.getDialogFilters")
    check("getDialogFilters reports tags_enabled", A(df, "tags_enabled") is True)
    check("saveDefaultSendAs (self)", is_true(await call(ca, "messages.saveDefaultSendAs", peer=ichan(M), send_as={"_": "inputPeerSelf"})))
    check("saveDefaultSendAs (foreign) rejected", err_of(await call(ca, "messages.saveDefaultSendAs", peer=ichan(M), send_as=ip(bob))) == "SEND_AS_PEER_INVALID")
    geo = {"_": "inputMediaGeoPoint", "geo_point": {"_": "inputGeoPoint", "lat": 52.5, "long": 13.4}}
    await call(ca, "messages.sendMedia", peer=ip(bob), media=geo, message="", random_id=61)
    r = await call(ca, "messages.getRecentLocations", peer=ip(bob), limit=10, hash=0)
    check("getRecentLocations finds geo messages", len(r.messages) == 1 and r.messages[0].media._ == "messageMediaGeo")
    r = await call(ca, "messages.deletePhoneCallHistory", revoke=True)
    check("deletePhoneCallHistory (no calls)", r._ == "messages.affectedFoundMessages" and r.messages == [])
    check("getEmojiGameInfo", (await call(ca, "messages.getEmojiGameInfo"))._ == "messages.emojiGameUnavailable")
    check("requestUrlAuth", (await call(ca, "messages.requestUrlAuth", url="https://example.org"))._ == "urlAuthResultDefault")
    check("acceptUrlAuth", (await call(ca, "messages.acceptUrlAuth", url="https://example.org"))._ == "urlAuthResultDefault")
    check("getSponsoredMessages", (await call(ca, "messages.getSponsoredMessages", peer=ichan(M)))._ == "messages.sponsoredMessagesEmpty")
    import velkryn.methods.db.sponsored_db as _sdb
    _sdb.init_tables()
    cb_ = await call(ca, "channels.createChannel", broadcast=True, title="News", about="")   # ads only run in broadcast channels
    BC = db.get_chat(cb_.chats[0].id)
    _sdb.add_message("Ad title", "Ad text", "https://example.org", peer_id=-BC["id"])
    sp = await call(ca, "messages.getSponsoredMessages", peer=ichan(BC))
    check("getSponsoredMessages returns operator ads", sp._ == "messages.sponsoredMessages" and len(sp.messages) == 1)
    rid = sp.messages[0].random_id
    check("viewSponsoredMessage", is_true(await call(ca, "messages.viewSponsoredMessage", random_id=rid)))
    check("clickSponsoredMessage", is_true(await call(ca, "messages.clickSponsoredMessage", random_id=rid)))
    check("viewSponsoredMessage unknown random_id", err_of(await call(ca, "messages.viewSponsoredMessage", random_id=b"abc")) == "RANDOM_ID_INVALID")
    check("clickSponsoredMessage unknown random_id", err_of(await call(ca, "messages.clickSponsoredMessage", random_id=b"abc")) == "RANDOM_ID_INVALID")

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
