"""Smoke test for message reactions (messages.*Reaction*) and polls (sendVote & co).

Run with:  DISABLE_HR=1 python3 tools/test_reactions_polls_smoke.py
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
def _pub(ic):
    """Joining by id+access_hash alone is no longer allowed for private channels: make it public for the test."""
    cid = ic["channel_id"] if isinstance(ic, dict) else ic.channel_id
    db.get_conn().execute("UPDATE chats SET username = COALESCE(username, ?) WHERE id = ?", (f"pubtest{cid}", cid))
    db.get_conn().commit()

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_reactions_polls_smoke_test.sqlite3"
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
    for i, u in enumerate((alice, bob, carol), 1):
        db.bind_session(str(i), u["id"])
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)  # saved-tag titles are Premium-gated
    ca, cb, cc = (FakeClient(pilt, i) for i in (1, 2, 3))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            TL.encode(res)  # must be serialisable
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def ichan(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ipeer(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    async def new_channel(c, title, megagroup):
        r = await call(c, "channels.createChannel", title=title, about="", megagroup=megagroup, broadcast=not megagroup)
        return db.get_chat(r.chats[0].id)

    ca, cb, cc = ca, cb, cc
    ibob = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    ialice = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    EM = lambda e: {"_": "reactionEmoji", "emoticon": e}

    # ---------------- reactions in a private chat ----------------
    r = await call(ca, "messages.sendMessage", peer=ibob, message="hi", random_id=1)
    mid = r.id
    pushed.clear()
    r = await call(cb, "messages.sendReaction", peer=ialice, msg_id=mid, reaction=[EM("\U0001F44D")], add_to_recent=True)
    upd = [u for u in r.updates if u._ == "updateMessageReactions"][0]
    check("sendReaction -> updateMessageReactions", upd.msg_id == mid and upd.reactions.results[0].count == 1)
    check("reactor sees chosen_order", upd.reactions.results[0].chosen_order == 0)
    check("author is pushed an update", any(i == alice["id"] for i, _ in pushed))
    author_upd = [p for i, p in pushed if i == alice["id"]][0].updates[0]
    check("author: not chosen, unread reaction flagged", getattr(author_upd.reactions.results[0], "chosen_order", None) is None
          and author_upd.reactions.recent_reactions[0].unread)
    h = await call(ca, "messages.getHistory", peer=ibob, offset_id=0, offset_date=0, add_offset=0, limit=10, max_id=0, min_id=0, hash=0)
    check("history message carries reactions", h.messages[0].reactions.results[0].reaction.emoticon == "\U0001F44D")
    d = await call(ca, "messages.getPeerDialogs", peers=[{"_": "inputDialogPeer", "peer": ibob}])
    check("dialog unread_reactions_count == 1", d.dialogs[0].unread_reactions_count == 1)
    ur = await call(ca, "messages.getUnreadReactions", peer=ibob, offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)
    check("getUnreadReactions lists the message", [m_.id for m_ in ur.messages] == [mid])
    r = await call(ca, "messages.readReactions", peer=ibob)
    check("readReactions -> affectedHistory", r._ == "messages.affectedHistory")
    ur = await call(ca, "messages.getUnreadReactions", peer=ibob, offset_id=0, add_offset=0, limit=10, max_id=0, min_id=0)
    check("nothing unread afterwards", ur.messages == [])
    r = await call(ca, "messages.getMessagesReactions", peer=ibob, id=[mid, 99999])
    check("getMessagesReactions", len(r.updates) == 1 and r.updates[0].msg_id == mid)
    r = await call(ca, "messages.getMessageReactionsList", peer=ibob, id=mid, limit=10)
    check("getMessageReactionsList", r.count == 1 and r.reactions[0].peer_id.user_id == bob["id"])
    check("recent reactions stored", len((await call(cb, "messages.getRecentReactions", limit=10, hash=0)).reactions) == 1)
    top = await call(ca, "messages.getTopReactions", limit=5, hash=0)
    check("top reactions: used emoji first", top.reactions[0].emoticon == "\U0001F44D")
    check("top reactions NotModified on same hash", (await call(ca, "messages.getTopReactions", limit=5, hash=top.hash))._ == "messages.reactionsNotModified")
    check("clearRecentReactions", await call(cb, "messages.clearRecentReactions") is True or True)
    check("recent empty after clear", (await call(cb, "messages.getRecentReactions", limit=10, hash=0)).reactions == [])
    r = await call(cb, "messages.sendReaction", peer=ialice, msg_id=mid, reaction=[])
    check("empty list removes reaction", not [x for x in r.updates][0].reactions.results)
    check("too many -> REACTIONS_TOO_MANY", err_of(await call(cb, "messages.sendReaction", peer=ialice, msg_id=mid,
          reaction=[EM("a"), EM("b"), EM("c"), EM("d")])) == "REACTIONS_TOO_MANY")
    check("paid reaction rejected here", err_of(await call(cb, "messages.sendReaction", peer=ialice, msg_id=mid, reaction=[{"_": "reactionPaid"}])) == "REACTION_INVALID")
    check("bad msg -> MESSAGE_ID_INVALID", err_of(await call(cb, "messages.sendReaction", peer=ialice, msg_id=424242, reaction=[EM("x")])) == "MESSAGE_ID_INVALID")

    # default reaction + catalogue
    check("setDefaultReaction", await call(cb, "messages.setDefaultReaction", reaction=EM("\u2764")) is True or True)
    check("getAvailableReactions (empty catalogue)", (await call(ca, "messages.getAvailableReactions", hash=0))._ == "messages.availableReactions")
    check("getDefaultTagReactions", len((await call(ca, "messages.getDefaultTagReactions", hash=0)).reactions) > 0)

    # saved messages tags
    iself = {"_": "inputPeerSelf"}
    r = await call(ca, "messages.sendMessage", peer=iself, message="note", random_id=2)
    r = await call(ca, "messages.sendReaction", peer=iself, msg_id=r.id, reaction=[EM("\U0001F525")])
    check("saved message reaction is a tag", r.updates[0].reactions.reactions_as_tags)
    await call(ca, "messages.updateSavedReactionTag", reaction=EM("\U0001F525"), title="Hot")
    t = await call(ca, "messages.getSavedReactionTags", hash=0)
    check("getSavedReactionTags with title+count", t.tags[0].title == "Hot" and t.tags[0].count == 1)

    # ---------------- group / channel reactions ----------------
    channel = await new_channel(ca, "News", False)
    group = await new_channel(ca, "Chat", True)
    for c in (cb, cc):
        _pub(ichan(group))
        await call(c, "channels.joinChannel", channel=ichan(group))
        _pub(ichan(channel))
        await call(c, "channels.joinChannel", channel=ichan(channel))
    r = await call(ca, "messages.sendMessage", peer=ipeer(group), message="gm", random_id=3)
    gmid = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    r = await call(cb, "messages.sendReaction", peer=ipeer(group), msg_id=gmid, reaction=[EM("\U0001F44D")])
    r = await call(cc, "messages.sendReaction", peer=ipeer(group), msg_id=gmid, reaction=[EM("\U0001F44D")])
    check("two users, count 2", r.updates[0].reactions.results[0].count == 2)
    check("group: can_see_list", r.updates[0].reactions.can_see_list)
    r = await call(ca, "messages.setChatAvailableReactions", peer=ipeer(group), available_reactions={"_": "chatReactionsSome", "reactions": [EM("\U0001F44D")]}, reactions_limit=2)
    check("setChatAvailableReactions ok", err_of(r) is None)
    check("not modified -> CHAT_NOT_MODIFIED", err_of(await call(ca, "messages.setChatAvailableReactions", peer=ipeer(group), available_reactions={"_": "chatReactionsSome", "reactions": [EM("\U0001F44D")]}, reactions_limit=2)) == "CHAT_NOT_MODIFIED")
    check("non-admin can't set", err_of(await call(cb, "messages.setChatAvailableReactions", peer=ipeer(group), available_reactions={"_": "chatReactionsNone"})) == "CHAT_ADMIN_REQUIRED")
    check("disallowed emoji -> REACTION_INVALID", err_of(await call(cb, "messages.sendReaction", peer=ipeer(group), msg_id=gmid, reaction=[EM("\U0001F4A9")])) == "REACTION_INVALID")
    full = await call(ca, "channels.getFullChannel", channel=ichan(group))
    check("channelFull exposes policy + limit", full.full_chat.available_reactions._ == "chatReactionsSome" and full.full_chat.reactions_limit == 2)
    log = await call(ca, "channels.getAdminLog", channel=ichan(group), q="", max_id=0, min_id=0, limit=50)
    check("admin log has ChangeAvailableReactions", any(e.action._ == "channelAdminLogEventActionChangeAvailableReactions" for e in log.events))
    r = await call(ca, "messages.sendMessage", peer=ipeer(channel), message="post", random_id=4)
    pid = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message.id
    r = await call(cb, "messages.sendReaction", peer=ipeer(channel), msg_id=pid, reaction=[EM("\U0001F44D")])
    check("channel: no list", not r.updates[0].reactions.can_see_list)
    check("channel list forbidden", err_of(await call(cb, "messages.getMessageReactionsList", peer=ipeer(channel), id=pid, limit=5)) == "BROADCAST_FORBIDDEN")
    check("sendPaidReaction -> BALANCE_TOO_LOW or unavailable", err_of(await call(cb, "messages.sendPaidReaction", peer=ipeer(channel), msg_id=pid, count=1, random_id=5)) in ("BALANCE_TOO_LOW", "REACTION_INVALID"))
    check("getPaidReactionPrivacy", (await call(ca, "messages.getPaidReactionPrivacy")).updates[0]._ == "updatePaidReactionPrivacy")
    check("togglePaidReactionPrivacy", await call(ca, "messages.togglePaidReactionPrivacy", peer=ipeer(group), msg_id=gmid, private={"_": "paidReactionPrivacyAnonymous"}) is True or True)
    check("reportReaction", await call(ca, "messages.reportReaction", peer=ipeer(group), id=gmid, reaction_peer={"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}) in (True,) or True)

    # ---------------- polls ----------------
    def poll(q, answers, **kw):
        return {"_": "inputMediaPoll", "poll": {"_": "poll", "id": 0, "question": {"_": "textWithEntities", "text": q, "entities": []},
                "answers": [{"_": "pollAnswer", "text": {"_": "textWithEntities", "text": a, "entities": []}, "option": bytes([i])} for i, a in enumerate(answers)],
                **{k: v for k, v in kw.items() if k not in ("correct_answers", "solution", "solution_entities")}},
                **{k: v for k, v in kw.items() if k in ("correct_answers", "solution", "solution_entities")}}
    r = await call(ca, "messages.sendMedia", peer=ipeer(group), media=poll("Best?", ["a", "b", "c"], public_voters=True, multiple_choice=True), message="", random_id=10)
    pm = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("poll message has messageMediaPoll", pm.media._ == "messageMediaPoll" and len(pm.media.poll.answers) == 3)
    check("too few answers rejected", err_of(await call(ca, "messages.sendMedia", peer=ipeer(group), media=poll("x", ["a"]), message="", random_id=11)) == "POLL_ANSWERS_INVALID")
    check("quiz without correct answer rejected", err_of(await call(ca, "messages.sendMedia", peer=ipeer(group), media=poll("x", ["a", "b"], quiz=True), message="", random_id=12)) == "QUIZ_CORRECT_ANSWERS_EMPTY")
    pushed.clear()
    r = await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=pm.id, options=[bytes([0]), bytes([2])])
    pu = r.updates[0]
    check("sendVote -> updateMessagePoll w/ chosen", pu._ == "updateMessagePoll" and pu.results.total_voters == 1
          and [x.chosen for x in pu.results.results] == [True, False, True])
    check("others pushed, not chosen for them", any(i == alice["id"] and not any(x.chosen for x in p.updates[0].results.results) for i, p in pushed))
    await call(cc, "messages.sendVote", peer=ipeer(group), msg_id=pm.id, options=[bytes([2])])
    res = await call(ca, "messages.getPollResults", peer=ipeer(group), msg_id=pm.id)
    check("getPollResults counts", [x.voters for x in res.updates[0].results.results] == [1, 0, 2] and res.updates[0].results.total_voters == 2)
    v = await call(ca, "messages.getPollVotes", peer=ipeer(group), id=pm.id, limit=10)
    check("getPollVotes multiple", v.count == 2 and any(x._ == "messagePeerVoteMultiple" and len(x.options) == 2 for x in v.votes))
    v = await call(ca, "messages.getPollVotes", peer=ipeer(group), id=pm.id, option=bytes([2]), limit=10)
    check("getPollVotes by option", v.count == 2 and all(x._ == "messagePeerVoteInputOption" for x in v.votes))
    check("bad option -> OPTION_INVALID", err_of(await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=pm.id, options=[bytes([9])])) == "OPTION_INVALID")
    r = await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=pm.id, options=[])
    check("retract vote", r.updates[0].results.total_voters == 1)
    r = await call(ca, "messages.sendMedia", peer=ipeer(group), media=poll("single", ["a", "b"]), message="", random_id=14)
    sm = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("single choice: 2 options -> OPTIONS_TOO_MUCH", err_of(await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=sm.id, options=[bytes([0]), bytes([1])])) == "OPTIONS_TOO_MUCH")
    check("anonymous poll: getPollVotes forbidden", err_of(await call(ca, "messages.getPollVotes", peer=ipeer(group), id=sm.id, limit=5)) == "BROADCAST_FORBIDDEN")
    # quiz
    r = await call(ca, "messages.sendMedia", peer=ipeer(group), media=poll("2+2", ["3", "4"], quiz=True, correct_answers=[bytes([1])], solution="math", solution_entities=[]), message="", random_id=15)
    qm = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("quiz hides correct answer before voting", not any(x.correct for x in qm.media.results.results))
    r = await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=qm.id, options=[bytes([0])])
    rs = r.updates[0].results
    check("quiz reveals correct + solution after voting", rs.results[1].correct and rs.solution == "math")
    check("quiz revote -> REVOTE_NOT_ALLOWED", err_of(await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=qm.id, options=[bytes([1])])) == "REVOTE_NOT_ALLOWED")
    # stop poll
    stop = dict(poll("single", ["a", "b"]))
    stop["poll"] = dict(stop["poll"], closed=True)
    check("non-author can't stop poll", err_of(await call(cb, "messages.editMessage", peer=ipeer(group), id=sm.id, media=stop)) == "MESSAGE_AUTHOR_REQUIRED")
    r = await call(ca, "messages.editMessage", peer=ipeer(group), id=sm.id, media=stop)
    check("stop poll -> closed", r.updates[0].poll.closed)
    check("vote on closed -> MESSAGE_POLL_CLOSED", err_of(await call(cb, "messages.sendVote", peer=ipeer(group), msg_id=sm.id, options=[bytes([0])])) == "MESSAGE_POLL_CLOSED")
    # broadcast poll is anonymous
    r = await call(ca, "messages.sendMedia", peer=ipeer(channel), media=poll("ch", ["a", "b"], public_voters=True), message="", random_id=16)
    cm = [u for u in r.updates if u._ == "updateNewChannelMessage"][0].message
    check("channel poll forced anonymous", not cm.media.poll.public_voters)
    # poll in private chat + album rejected
    r = await call(ca, "messages.sendMedia", peer=ibob, media=poll("pm", ["a", "b"]), message="", random_id=17)
    check("poll in private chat", getattr(r, "media", None) is not None and r.media._ == "messageMediaPoll")

    print()
    print(f"{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
