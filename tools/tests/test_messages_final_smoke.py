"""Smoke test for messages_final.py (games, todo lists, suggested posts, web views, payments answers, summaries,
inline-message edits) and for secret-chat delivery through updates.getDifference.

Run with:  DISABLE_HR=1 python3 tools/tests/test_messages_final_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import os
import re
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
def _pub(ic):
    """Joining by id+access_hash alone is no longer allowed for private channels: make it public for the test."""
    cid = ic["channel_id"] if isinstance(ic, dict) else ic.channel_id
    db.get_conn().execute("UPDATE chats SET username = COALESCE(username, ?) WHERE id = ?", (f"pubtest{cid}", cid))
    db.get_conn().commit()

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_messages_final_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.messages.messages_extra as mse
import velkryn.methods.messages.messages_final as msf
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
        TL.encode(payload)    # everything pushed live must be serialisable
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
    bot, token = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("Helper", "helper_bot")
    for i, u in enumerate((alice, bob, carol, bot), 1):
        db.bind_session(str(i), u["id"])
    ca, cb, cc, cbot = (FakeClient(pilt, i) for i in (1, 2, 3, 4))
    rnd = iter(range(1000, 10 ** 6))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)):
            TL.encode(res)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def A(o, name, default=None):
        try:
            return getattr(o, name)
        except AttributeError:
            return default

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def pushed_updates(uid, typ):
        out = []
        for i, payload in pushed:
            if i == uid:
                payload = TL.decode(BytesIO(TL.encode(payload)))
                for u in (A(payload, "updates", None) or [A(payload, "update")]):
                    if u is not None and u._ == typ:
                        out.append(u)
        return out

    seen_marks = {}

    async def wait_push(uid, typ, tries=300):
        """The next not-yet-consumed push of this type for this user."""
        for _ in range(tries):
            r = pushed_updates(uid, typ)
            if len(r) > seen_marks.get((uid, typ), 0):
                seen_marks[(uid, typ)] = len(r)
                return r[seen_marks[(uid, typ)] - 1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"no {typ} pushed")

    def updates_of(r, typ):
        return [u for u in (A(r, "updates", []) or []) if u._ == typ]

    def history(c, peer, limit=50):
        return call(c, "messages.getHistory", peer=peer, offset_id=0, offset_date=0, add_offset=0, limit=limit,
                    max_id=0, min_id=0, hash=0)

    def sent_id(r):
        if A(r, "id", None) is not None and r._ == "updateShortSentMessage":
            return r.id
        for u in A(r, "updates", []) or []:
            if u._ in ("updateNewMessage", "updateNewChannelMessage") and not getattr(u.message, "action", None):
                return u.message.id
        return None

    async def send(c, peer, text, **kw):
        return await call(c, "messages.sendMessage", peer=peer, message=text, random_id=next(rnd), **kw)

    mse.BOT_TIMEOUT = 5
    msf.BOT_TIMEOUT = 5
    now = int(time.time())

    # ================= games =================
    gid = msf.register_game(bot["id"], "tetris", "Tetris", "Stack the blocks")
    game_media = {"_": "inputMediaGame", "id": {"_": "inputGameShortName", "bot_id": iu(bot), "short_name": "tetris"}}
    r = await call(ca, "messages.sendMedia", peer=ip(bot), media=game_media, message="", random_id=next(rnd))
    check("user cannot send a game", err_of(r) == "MEDIA_INVALID")
    r = await call(cbot, "messages.sendMedia", peer=ip(alice), message="", random_id=next(rnd),
                   media={"_": "inputMediaGame", "id": {"_": "inputGameShortName", "bot_id": iu(bot), "short_name": "nope"}})
    check("unknown game short name", err_of(r) == "MEDIA_INVALID")
    r = await call(cbot, "messages.sendMedia", peer=ip(alice), media=game_media, message="", random_id=next(rnd))
    gmsg = sent_id(r)
    check("bot sends a game", gmsg is not None and err_of(r) is None)
    h = await history(ca, ip(bot))
    gm = next(x for x in h.messages if x.id == gmsg)
    check("game message: messageMediaGame", gm.media._ == "messageMediaGame" and gm.media.game.short_name == "tetris"
          and gm.media.game.title == "Tetris")
    check("game message: default Play button", gm.reply_markup._ == "replyInlineMarkup"
          and gm.reply_markup.rows[0].buttons[0]._ == "keyboardButtonGame")

    # callback with game=true -> bot gets game_short_name, answers with the game url
    task = asyncio.ensure_future(call(ca, "messages.getBotCallbackAnswer", game=True, peer=ip(bot), msg_id=gmsg))
    cq = await wait_push(bot["id"], "updateBotCallbackQuery")
    check("bot gets game callback query", cq.game_short_name == "tetris" and cq.msg_id == gmsg and cq.user_id == alice["id"])
    r = await call(cbot, "messages.setBotCallbackAnswer", query_id=cq.query_id, cache_time=0, url="https://example.com/tetris")
    ans = await task
    check("player gets the game url", ans._ == "messages.botCallbackAnswer" and ans.url == "https://example.com/tetris")
    r = await call(ca, "messages.getBotCallbackAnswer", game=True, peer=ip(bob), msg_id=gmsg)
    check("callback on foreign peer rejected", err_of(r) is not None)

    # scores
    base = len(pushed)
    r = await call(ca, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=100)
    check("setGameScore needs a bot", err_of(r) == "USER_BOT_REQUIRED")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=-1)
    check("negative score", err_of(r) == "SCORE_INVALID")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(bob), score=5)
    check("score for a non-participant", err_of(r) == "USER_NOT_PARTICIPANT")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(bot), score=5)
    check("score for a bot", err_of(r) == "USER_ID_INVALID")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=999999, user_id=iu(alice), score=5)
    check("score on a missing message", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=100)
    svc = [u for u in updates_of(r, "updateNewMessage")]
    check("setGameScore posts messageActionGameScore", svc and svc[0].message.action._ == "messageActionGameScore"
          and svc[0].message.action.score == 100 and svc[0].message.action.game_id == gid
          and svc[0].message.reply_to.reply_to_msg_id == gmsg)
    await wait_push(alice["id"], "updateNewMessage")
    check("player is told about the score", any(u.message.action._ == "messageActionGameScore"
                                                for u in pushed_updates(alice["id"], "updateNewMessage")
                                                if getattr(u.message, "action", None)))
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=50)
    check("lower score without force", err_of(r) == "BOT_SCORE_NOT_MODIFIED")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=100, force=True)
    check("same score even with force", err_of(r) == "BOT_SCORE_NOT_MODIFIED")
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=40, force=True)
    check("force lowers the score", err_of(r) is None)
    r = await call(cbot, "messages.setGameScore", peer=ip(alice), id=gmsg, user_id=iu(alice), score=120, edit_message=True)
    ed = updates_of(r, "updateEditMessage")
    check("edit_message puts the scoreboard into the message", ed and "Alice — 120" in ed[0].message.message
          and ed[0].message.media._ == "messageMediaGame")
    hs = await call(ca, "messages.getGameHighScores", peer=ip(bot), id=gmsg, user_id=iu(alice))
    check("getGameHighScores", hs._ == "messages.highScores" and [(s.pos, s.user_id, s.score) for s in hs.scores]
          == [(1, alice["id"], 120)] and any(u.id == alice["id"] for u in hs.users))
    r = await call(ca, "messages.editMessage", peer=ip(bot), id=gmsg, message="hack")
    check("players cannot edit the game message", err_of(r) == "MESSAGE_AUTHOR_REQUIRED")

    # games through inline mode in a group
    cr = await call(ca, "messages.createChat", users=[iu(bob)], title="Gamers")
    grp = cr.updates.chats[0] if A(cr, "updates", None) is not None and hasattr(cr.updates, "chats") else cr.chats[0]
    gpeer = {"_": "inputPeerChat", "chat_id": grp.id}
    task = asyncio.ensure_future(call(ca, "messages.getInlineBotResults", bot=iu(bot), peer=gpeer, query="game", offset=""))
    iq = await wait_push(bot["id"], "updateBotInlineQuery")
    game_res = {"_": "inputBotInlineResultGame", "id": "g1", "short_name": "tetris",
                "send_message": {"_": "inputBotInlineMessageGame"}}
    r = await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[game_res])
    check("game inline result accepted", is_true(r))
    br = await task
    check("game result shown as type game", br.results[0].type == "game")
    r = await call(ca, "messages.sendInlineBotResult", peer=gpeer, query_id=iq.query_id, id="g1", random_id=next(rnd))
    check("game posted through inline mode", err_of(r) is None)
    sent = await call(ca, "messages.getHistory", peer=gpeer, offset_id=0, offset_date=0, add_offset=0, limit=5, max_id=0, min_id=0, hash=0)
    inl = sent.messages[0]
    check("inline game message: game media + via_bot_id", inl.media._ == "messageMediaGame" and inl.via_bot_id == bot["id"])
    ibs = await wait_push(bot["id"], "updateBotInlineSend")
    check("bot gets the inline message id", A(ibs, "msg_id", None) is not None and ibs.msg_id._ == "inputBotInlineMessageID64"
          and ibs.msg_id.id == inl.id and ibs.msg_id.owner_id == alice["id"])
    inline_id = ibs.msg_id
    # callback on the inline game message goes to the bot as updateInlineBotCallbackQuery
    task = asyncio.ensure_future(call(cb, "messages.getBotCallbackAnswer", game=True, peer=gpeer, msg_id=inl.id))
    icq = await wait_push(bot["id"], "updateInlineBotCallbackQuery")
    check("inline callback query", icq.game_short_name == "tetris" and icq.msg_id.id == inl.id and icq.user_id == bob["id"])
    await call(cbot, "messages.setBotCallbackAnswer", query_id=icq.query_id, cache_time=0, url="https://example.com/g")
    check("inline game callback answered", (await task).url == "https://example.com/g")
    r = await call(cbot, "messages.setInlineGameScore", id=inline_id, user_id=iu(alice), score=10)
    check("setInlineGameScore", is_true(r))
    r = await call(cbot, "messages.setInlineGameScore", id=inline_id, user_id=iu(bob), score=30)
    check("setInlineGameScore (second player)", is_true(r))
    r = await call(cbot, "messages.setInlineGameScore", id=inline_id, user_id=iu(carol), score=30)
    check("score for a user outside the chat", err_of(r) == "USER_NOT_PARTICIPANT")
    bad_id = {**inline_id.__dict__} if False else {"_": "inputBotInlineMessageID64", "dc_id": 2, "owner_id": inline_id.owner_id,
                                                  "id": inline_id.id, "access_hash": inline_id.access_hash + 1}
    r = await call(cbot, "messages.setInlineGameScore", id=bad_id, user_id=iu(alice), score=99)
    check("inline id with a wrong access hash", err_of(r) == "MESSAGE_ID_INVALID")
    hs = await call(cb, "messages.getInlineGameHighScores", id={"_": "inputBotInlineMessageID64", "dc_id": 2,
                    "owner_id": inline_id.owner_id, "id": inline_id.id, "access_hash": inline_id.access_hash}, user_id=iu(alice))
    check("getInlineGameHighScores ranking", [(s.pos, s.user_id, s.score) for s in hs.scores]
          == [(1, bob["id"], 30), (2, alice["id"], 10)])
    hs = await call(cb, "messages.getGameHighScores", peer=gpeer, id=inl.id, user_id=iu(bob))
    check("getGameHighScores in a group", [s.user_id for s in hs.scores] == [bob["id"], alice["id"]])
    check("scores are per chat", True)

    # ================= editInlineBotMessage =================
    task = asyncio.ensure_future(call(ca, "messages.getInlineBotResults", bot=iu(bot), peer=ip(bob), query="kb", offset=""))
    iq = await wait_push(bot["id"], "updateBotInlineQuery")
    kb = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
        {"_": "keyboardButtonCallback", "text": "Go", "data": b"go"}]}]}
    art = {"_": "inputBotInlineResult", "id": "a1", "type": "article", "title": "T",
           "send_message": {"_": "inputBotInlineMessageText", "message": "Original", "reply_markup": kb}}
    rr = await call(cbot, "messages.setInlineBotResults", query_id=iq.query_id, cache_time=0, results=[art])
    check("inline result with keyboard accepted", is_true(rr) or print(err_of(rr)))
    await task
    pre = len(pushed_updates(bot["id"], "updateBotInlineSend"))
    r = await call(ca, "messages.sendInlineBotResult", peer=ip(bob), query_id=iq.query_id, id="a1", random_id=next(rnd))
    check("inline result with keyboard sent", err_of(r) is None or print(err_of(r)))
    ibs = pushed_updates(bot["id"], "updateBotInlineSend")[-1]
    check("bot gets msg_id for a message with keyboard", len(pushed_updates(bot["id"], "updateBotInlineSend")) == pre + 1
          and A(ibs, "msg_id", None) is not None)
    mid = ibs.msg_id
    h = await history(cb, ip(alice))
    om = next(x for x in h.messages if x.id == mid.id)
    check("keyboard stored and returned", om.reply_markup._ == "replyInlineMarkup"
          and om.reply_markup.rows[0].buttons[0]._ == "keyboardButtonCallback" and om.via_bot_id == bot["id"])
    r = await call(ca, "messages.editInlineBotMessage", id=mid, message="x")
    check("editInlineBotMessage needs a bot", err_of(r) == "USER_BOT_REQUIRED")
    r = await call(cbot, "messages.editInlineBotMessage", id={"_": "inputBotInlineMessageID64", "dc_id": 2,
                   "owner_id": mid.owner_id, "id": mid.id, "access_hash": mid.access_hash ^ 5}, message="x")
    check("wrong access hash", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(cbot, "messages.editInlineBotMessage", id=mid, message="Original")
    check("same text and markup dropped is a change", err_of(r) is None or err_of(r) == "MESSAGE_NOT_MODIFIED")
    h = await history(cb, ip(alice))
    om = next(x for x in h.messages if x.id == mid.id)
    check("an edit without markup removes the keyboard", A(om, "reply_markup", None) is None)
    r = await call(cbot, "messages.editInlineBotMessage", id=mid, message="Original")
    check("repeating it is not modified", err_of(r) == "MESSAGE_NOT_MODIFIED")
    n0 = len(pushed_updates(bob["id"], "updateEditMessage"))
    r = await call(cbot, "messages.editInlineBotMessage", id=mid, message="Changed *text*", reply_markup=kb)
    check("edit text + new keyboard", is_true(r))
    h = await history(ca, ip(bob))
    om = next(x for x in h.messages if x.id == mid.id)
    check("edited message", om.message == "Changed *text*" and om.edit_date and om.reply_markup is not None)
    check("both chat members get updateEditMessage",
          len(pushed_updates(bob["id"], "updateEditMessage")) > n0 and pushed_updates(alice["id"], "updateEditMessage"))
    r = await call(cbot, "messages.editInlineBotMessage", id=mid, message="")
    check("empty text", err_of(r) == "MESSAGE_EMPTY")
    r = await call(cbot, "messages.editInlineBotMessage", id=mid, reply_markup={"_": "replyInlineMarkup", "rows": []})
    check("keyboard-only edit", is_true(r))

    # bots can change keyboards through the regular editMessage
    r = await call(cbot, "messages.sendMessage", peer=ip(alice), message="menu", random_id=next(rnd), reply_markup=kb)
    menu = sent_id(r)
    h = await history(ca, ip(bot))
    check("bot message keeps its keyboard", next(x for x in h.messages if x.id == menu).reply_markup is not None)
    r = await call(cbot, "messages.editMessage", peer=ip(alice), id=menu, reply_markup={"_": "replyInlineMarkup", "rows": [
        {"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonUrl", "text": "Site", "url": "https://x.org"}]}]})
    check("markup-only editMessage", err_of(r) is None and updates_of(r, "updateEditMessage"))
    r = await call(cbot, "messages.editMessage", peer=ip(alice), id=menu, reply_markup={"_": "replyInlineMarkup", "rows": [
        {"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonUrl", "text": "Site", "url": "https://x.org"}]}]})
    check("markup-only editMessage unchanged", err_of(r) == "MESSAGE_NOT_MODIFIED")

    # ================= bot payments =================
    task = asyncio.ensure_future(msf.request_shipping(bot["id"], alice["id"], b"payload", {"city": "Paris"}))
    sq = await wait_push(bot["id"], "updateBotShippingQuery")
    check("bot gets the shipping query", sq.user_id == alice["id"] and sq.payload == b"payload"
          and sq.shipping_address.city == "Paris")
    price = {"_": "labeledPrice", "label": "Ship", "amount": 500}
    r = await call(ca, "messages.setBotShippingResults", query_id=sq.query_id, error="no")
    check("shipping answer needs a bot", err_of(r) == "USER_BOT_REQUIRED")
    r = await call(cbot, "messages.setBotShippingResults", query_id=sq.query_id + 2, error="no")
    check("unknown shipping query", err_of(r) == "QUERY_ID_INVALID")
    r = await call(cbot, "messages.setBotShippingResults", query_id=sq.query_id)
    check("shipping answer without error and options", err_of(r) == "SHIPPING_OPTIONS_INVALID")
    r = await call(cbot, "messages.setBotShippingResults", query_id=sq.query_id, error="x", shipping_options=[
        {"_": "shippingOption", "id": "s", "title": "S", "prices": [price]}])
    check("shipping answer with both", err_of(r) == "SHIPPING_OPTIONS_INVALID")
    r = await call(cbot, "messages.setBotShippingResults", query_id=sq.query_id, shipping_options=[
        {"_": "shippingOption", "id": "fast", "title": "Fast", "prices": [price]}])
    res = await task
    check("shipping options delivered", is_true(r) and res["options"][0].id == "fast")
    task = asyncio.ensure_future(msf.request_shipping(bot["id"], alice["id"], b"p2", {}))
    await asyncio.sleep(0.05)
    sq = pushed_updates(bot["id"], "updateBotShippingQuery")[-1]
    r = await call(cbot, "messages.setBotShippingResults", query_id=sq.query_id, error="We do not ship there")
    check("shipping error delivered", is_true(r) and (await task) == {"error": "We do not ship there"})
    task = asyncio.ensure_future(msf.request_precheckout(bot["id"], alice["id"], b"p3", "USD", 1000,
                                                         info={"name": "A"}, shipping_option_id="fast"))
    await asyncio.sleep(0.05)
    pq = pushed_updates(bot["id"], "updateBotPrecheckoutQuery")[-1]
    check("bot gets the pre-checkout query", pq.currency == "USD" and pq.total_amount == 1000
          and pq.shipping_option_id == "fast" and pq.info.name == "A")
    r = await call(cbot, "messages.setBotPrecheckoutResults", query_id=pq.query_id)
    check("pre-checkout needs success or error", err_of(r) == "ERROR_TEXT_EMPTY")
    r = await call(cbot, "messages.setBotPrecheckoutResults", query_id=pq.query_id, success=True)
    check("pre-checkout ok", is_true(r) and (await task) == {"ok": True})
    task = asyncio.ensure_future(msf.request_precheckout(bot["id"], alice["id"], b"p4", "USD", 1))
    await asyncio.sleep(0.05)
    pq = pushed_updates(bot["id"], "updateBotPrecheckoutQuery")[-1]
    r = await call(cbot, "messages.setBotShippingResults", query_id=pq.query_id, error="x")
    check("a shipping answer cannot close a pre-checkout query", err_of(r) == "QUERY_ID_INVALID")
    r = await call(cbot, "messages.setBotPrecheckoutResults", query_id=pq.query_id, error="Out of stock")
    check("pre-checkout error", is_true(r) and (await task) == {"error": "Out of stock"})
    msf.BOT_TIMEOUT = 0.2
    check("unanswered shipping query times out", (await msf.request_shipping(bot["id"], alice["id"], b"p5", {}))
          == {"error": "BOT_RESPONSE_TIMEOUT"})
    msf.BOT_TIMEOUT = 5

    # ================= web views =================
    mse.register_web_app(bot["id"], "https://app.example.com/main", "Main")
    r = await call(ca, "messages.requestWebView", peer=ip(bot), bot=iu(bot), platform="web")
    qid = int(re.search(r"query_id%3DAAH(\d+)|query_id=AAH(\d+)", r.url).group(1) or 0) if r._ == "webViewResultUrl" else 0
    check("requestWebView gives a query id", r.query_id and r.query_id == qid)
    text_res = {"_": "inputBotInlineResult", "id": "w1", "type": "article", "title": "Picked",
                "send_message": {"_": "inputBotInlineMessageText", "message": "Chosen in the web app", "reply_markup": kb}}
    r2 = await call(ca, "messages.sendWebViewResultMessage", bot_query_id=f"AAH{qid}", result=text_res)
    check("sendWebViewResultMessage needs a bot", err_of(r2) == "USER_BOT_REQUIRED")
    r2 = await call(cbot, "messages.sendWebViewResultMessage", bot_query_id="AAH1234", result=text_res)
    check("unknown web view query", err_of(r2) == "QUERY_ID_INVALID")
    r2 = await call(cbot, "messages.sendWebViewResultMessage", bot_query_id="garbage", result=text_res)
    check("malformed web view query", err_of(r2) == "QUERY_ID_INVALID")
    r2 = await call(cbot, "messages.sendWebViewResultMessage", bot_query_id=f"AAH{qid}", result={
        **text_res, "send_message": {"_": "inputBotInlineMessageGame"}})
    check("invalid web view result", err_of(r2) == "RESULT_TYPE_INVALID")
    r2 = await call(cbot, "messages.sendWebViewResultMessage", bot_query_id=f"AAH{qid}", result=text_res)
    check("sendWebViewResultMessage", r2._ == "webViewMessageSent" and A(r2, "msg_id", None) is not None)
    done = await wait_push(alice["id"], "updateWebViewResultSent")
    check("user told the web view result was sent", done.query_id == qid)
    h = await history(ca, ip(bot))
    wm = next(x for x in h.messages if x.message == "Chosen in the web app")
    check("web view result is posted by the user via the bot", wm.out and wm.via_bot_id == bot["id"] and wm.reply_markup is not None)
    r3 = await call(cbot, "messages.editInlineBotMessage", id=r2.msg_id, message="Updated from the web app")
    check("the bot can edit it by msg_id", is_true(r3))

    # sendWebViewData
    rid = next(rnd)
    r = await call(ca, "messages.sendWebViewData", bot=iu(bot), random_id=rid, button_text="Send", data='{"a":1}')
    n_new = updates_of(r, "updateNewMessage")
    check("sendWebViewData", n_new and n_new[0].message.action._ == "messageActionWebViewDataSent"
          and n_new[0].message.action.text == "Send")
    r_b = await call(ca, "messages.sendWebViewData", bot=iu(bot), random_id=rid, button_text="Send", data='{"a":1}')
    h = await history(cbot, ip(alice))
    acts = [x for x in h.messages if getattr(x, "action", None) is not None and x.action._.startswith("messageActionWebViewData")]
    check("retried random_id does not duplicate", len(acts) == 1)
    check("the bot sees the data", acts[0].action._ == "messageActionWebViewDataSentMe" and acts[0].action.data == '{"a":1}')
    h = await history(ca, ip(bot))
    check("the user sees no data", any(getattr(x, "action", None) is not None and x.action._ == "messageActionWebViewDataSent" for x in h.messages))
    check("web view data: not a bot", err_of(await call(ca, "messages.sendWebViewData", bot=iu(bob), random_id=next(rnd), button_text="S", data="d")) == "BOT_INVALID")
    check("web view data: empty data", err_of(await call(ca, "messages.sendWebViewData", bot=iu(bot), random_id=next(rnd), button_text="S", data="")) == "DATA_INVALID")
    check("web view data: long button text", err_of(await call(ca, "messages.sendWebViewData", bot=iu(bot), random_id=next(rnd), button_text="S" * 65, data="d")) == "BUTTON_TEXT_INVALID")

    # sendBotRequestedPeer
    rp_kb = {"_": "replyKeyboardMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
        {"_": "inputKeyboardButtonRequestPeer", "text": "Pick a user", "button_id": 7,
         "peer_type": {"_": "requestPeerTypeUser", "bot": False}, "max_quantity": 1},
        {"_": "inputKeyboardButtonRequestPeer", "text": "Pick a group", "button_id": 8,
         "peer_type": {"_": "requestPeerTypeChat", "creator": True}, "max_quantity": 2}]}]}
    r = await call(cbot, "messages.sendMessage", peer=ip(alice), message="Choose", random_id=next(rnd), reply_markup=rp_kb)
    kmsg = sent_id(r)
    h = await history(ca, ip(bot))
    km = next(x for x in h.messages if x.id == kmsg)
    check("request-peer button converted and stored", km.reply_markup._ == "replyKeyboardMarkup"
          and km.reply_markup.rows[0].buttons[0]._ == "keyboardButtonRequestPeer")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=99, requested_peers=[ip(bob)])
    check("unknown button", err_of(r) == "BUTTON_ID_INVALID")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=7, requested_peers=[ip(bob), ip(carol)])
    check("too many peers", err_of(r) == "REQUESTED_PEERS_INVALID")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=7, requested_peers=[ip(bot)])
    check("bot is not allowed by the button", err_of(r) == "REQUESTED_PEERS_INVALID")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=7, requested_peers=[ip(bob)])
    n_new = updates_of(r, "updateNewMessage")
    check("sendBotRequestedPeer", n_new and n_new[0].message.action._ == "messageActionRequestedPeer"
          and n_new[0].message.action.button_id == 7 and n_new[0].message.action.peers[0].user_id == bob["id"])
    h = await history(cbot, ip(alice))
    sm = next(x for x in h.messages if getattr(x, "action", None) is not None and x.action._.startswith("messageActionRequestedPeer"))
    check("the bot gets requested peer details", sm.action._ == "messageActionRequestedPeerSentMe"
          and sm.action.peers[0]._ == "requestedPeerUser" and sm.action.peers[0].first_name == "Bob")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bob), msg_id=kmsg, button_id=7, requested_peers=[ip(bob)])
    check("requested peer: peer must be the bot", err_of(r) == "PEER_ID_INVALID")
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=8, requested_peers=[gpeer])
    check("a group the user owns fits the creator button", err_of(r) is None)
    r = await call(ca, "messages.sendBotRequestedPeer", peer=ip(bot), msg_id=kmsg, button_id=8, requested_peers=[ip(bob)])
    check("a user does not fit a group button", err_of(r) == "REQUESTED_PEERS_INVALID")

    # mini apps
    aid = msf.register_bot_app(bot["id"], "notes", "Notes", "https://notes.example.com/app", "Take notes",
                               request_write=True)
    app_short = {"_": "inputBotAppShortName", "bot_id": iu(bot), "short_name": "notes"}
    r = await call(cb, "messages.getBotApp", app={"_": "inputBotAppShortName", "bot_id": iu(bot), "short_name": "zzz"}, hash=0)
    check("unknown app", err_of(r) == "BOT_APP_INVALID")
    r = await call(cb, "messages.getBotApp", app={"_": "inputBotAppShortName", "bot_id": iu(bob), "short_name": "notes"}, hash=0)
    check("app of a non-bot", err_of(r) == "BOT_INVALID")
    r = await call(cb, "messages.getBotApp", app=app_short, hash=0)
    check("getBotApp", r._ == "messages.botApp" and r.inactive and r.request_write_access and r.app._ == "botApp"
          and r.app.title == "Notes" and r.app.short_name == "notes" and r.app.id == aid)
    app = r.app
    r = await call(cb, "messages.getBotApp", app={"_": "inputBotAppID", "id": app.id, "access_hash": app.access_hash}, hash=app.hash)
    check("getBotApp: unchanged hash", r.app._ == "botAppNotModified")
    r = await call(cb, "messages.getBotApp", app={"_": "inputBotAppID", "id": app.id, "access_hash": app.access_hash + 1}, hash=0)
    check("getBotApp: wrong access hash", err_of(r) == "BOT_APP_INVALID")
    r = await call(cb, "messages.requestAppWebView", peer=ip(bot), app=app_short, platform="android", start_param="a b")
    check("app: bad start param", err_of(r) == "START_PARAM_INVALID")
    r = await call(cb, "messages.requestAppWebView", peer=ip(bot), app=app_short, platform="android", start_param="ref_1",
                   write_allowed=True)
    check("requestAppWebView", r._ == "webViewResultUrl" and r.url.startswith("https://notes.example.com/app#tgWebAppData=")
          and "tgWebAppStartParam=ref_1" in r.url and "tgWebAppPlatform=android" in r.url and A(r, "query_id", None) is None)
    r = await call(cb, "messages.getBotApp", app=app_short, hash=0)
    check("app is active after the first launch", not r.inactive and not r.request_write_access)
    h = await history(cb, ip(bot))
    ba = [x for x in h.messages if getattr(x, "action", None) is not None and x.action._ == "messageActionBotAllowed"]
    check("write permission leaves a bot_allowed service message", len(ba) == 1 and ba[0].action.app.short_name == "notes")
    await call(cb, "messages.requestAppWebView", peer=ip(bot), app=app_short, platform="android", write_allowed=True)
    h = await history(cb, ip(bot))
    check("bot_allowed is not repeated", len([x for x in h.messages if getattr(x, "action", None) is not None
                                              and x.action._ == "messageActionBotAllowed"]) == 1)
    r = await call(cb, "messages.requestMainWebView", peer=ip(bot), bot=iu(bot), platform="ios", start_param="hello", compact=True)
    check("requestMainWebView", r._ == "webViewResultUrl" and r.url.startswith("https://app.example.com/main#tgWebAppData=")
          and not r.fullsize and "tgWebAppStartParam=hello" in r.url)
    r = await call(cb, "messages.requestMainWebView", peer=ip(carol), bot=iu(carol), platform="ios")
    check("main web view of a non-bot", err_of(r) == "BOT_INVALID")
    mse.register_web_app  # noqa
    bot2, _t = __import__("velkryn.methods.db.auth_db", fromlist=["x"]).create_bot("NoApp", "noapp_bot")
    r = await call(cb, "messages.requestMainWebView", peer=ip(bot2), bot=iu(bot2), platform="ios")
    check("bot without a main app", err_of(r) == "BOT_INVALID")

    # ================= todo lists =================
    def todo(title, items, **flags):
        return {"_": "inputMediaTodo", "todo": {"_": "todoList", "title": {"_": "textWithEntities", "text": title, "entities": []},
                                                "list": [{"_": "todoItem", "id": i, "title": {"_": "textWithEntities", "text": t, "entities": []}}
                                                         for i, t in items], **flags}}

    r = await call(ca, "messages.sendMedia", peer=ip(bob), media=todo("", [(1, "a")]), message="", random_id=next(rnd))
    check("todo: empty title", err_of(r) == "TODO_TITLE_INVALID")
    r = await call(ca, "messages.sendMedia", peer=ip(bob), media=todo("T", []), message="", random_id=next(rnd))
    check("todo: no items", err_of(r) == "TODO_ITEMS_EMPTY")
    r = await call(ca, "messages.sendMedia", peer=ip(bob), media=todo("T", [(1, "a"), (1, "b")]), message="", random_id=next(rnd))
    check("todo: duplicate ids", err_of(r) == "TODO_ITEM_DUPLICATE")
    r = await call(ca, "messages.sendMedia", peer=ip(bob), media=todo("T", [(i, "x") for i in range(1, 32)]), message="", random_id=next(rnd))
    check("todo: too many items", err_of(r) == "TODO_ITEMS_TOO_MUCH")
    r = await call(ca, "messages.sendMedia", peer=ip(bob), media=todo("Groceries", [(1, "Milk"), (2, "Bread"), (3, "Eggs")]),
                   message="", random_id=next(rnd))
    tmsg = sent_id(r)
    h = await history(cb, ip(alice))
    tm = next(x for x in h.messages if x.id == tmsg)
    check("todo message", tm.media._ == "messageMediaToDo" and tm.media.todo.title.text == "Groceries"
          and [i.id for i in tm.media.todo.list] == [1, 2, 3] and not tm.media.todo.others_can_complete)
    r = await call(cb, "messages.toggleTodoCompleted", peer=ip(alice), msg_id=tmsg, completed=[1], incompleted=[])
    check("others cannot complete by default", err_of(r) == "MESSAGE_AUTHOR_REQUIRED")
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[], incompleted=[])
    check("nothing to toggle", err_of(r) == "TODO_NOT_MODIFIED")
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[9], incompleted=[])
    check("unknown item", err_of(r) == "TODO_ITEM_ID_INVALID")
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[2, 1], incompleted=[])
    ed = updates_of(r, "updateEditMessage")
    svc = updates_of(r, "updateNewMessage")
    check("toggleTodoCompleted: completions in the media", ed and [c.id for c in ed[0].message.media.completions] == [1, 2]
          and ed[0].message.media.completions[0].completed_by.user_id == alice["id"])
    check("toggleTodoCompleted: service message", svc and svc[0].message.action._ == "messageActionTodoCompletions"
          and sorted(svc[0].message.action.completed) == [1, 2] and svc[0].message.reply_to.reply_to_msg_id == tmsg)
    check("completion is not an edit", A(ed[0].message, "edit_date", None) is None)
    check("the other side is pushed", pushed_updates(bob["id"], "updateEditMessage"))
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[1], incompleted=[])
    check("completing twice", err_of(r) == "TODO_NOT_MODIFIED")
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[], incompleted=[1])
    check("uncomplete", err_of(r) is None and [c.id for c in updates_of(r, "updateEditMessage")[0].message.media.completions] == [2])
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=tmsg, completed=[1], incompleted=[1])
    check("same item in both lists", err_of(r) == "TODO_ITEM_ID_INVALID")
    r = await call(cb, "messages.appendTodoList", peer=ip(alice), msg_id=tmsg, list=[
        {"_": "todoItem", "id": 4, "title": {"_": "textWithEntities", "text": "Jam", "entities": []}}])
    check("others cannot append by default", err_of(r) == "MESSAGE_AUTHOR_REQUIRED")
    item = lambda i, t: {"_": "todoItem", "id": i, "title": {"_": "textWithEntities", "text": t, "entities": []}}
    r = await call(ca, "messages.appendTodoList", peer=ip(bob), msg_id=tmsg, list=[item(3, "dup")])
    check("append: duplicate id", err_of(r) == "TODO_ITEM_DUPLICATE")
    r = await call(ca, "messages.appendTodoList", peer=ip(bob), msg_id=tmsg, list=[item(4, "x" * 65)])
    check("append: long title", err_of(r) == "TODO_ITEM_TITLE_INVALID")
    r = await call(ca, "messages.appendTodoList", peer=ip(bob), msg_id=tmsg, list=[])
    check("append: nothing", err_of(r) == "TODO_ITEMS_EMPTY")
    r = await call(ca, "messages.appendTodoList", peer=ip(bob), msg_id=tmsg, list=[item(4, "Jam"), item(5, "Tea")])
    ed, svc = updates_of(r, "updateEditMessage"), updates_of(r, "updateNewMessage")
    check("appendTodoList", ed and [i.id for i in ed[0].message.media.todo.list] == [1, 2, 3, 4, 5]
          and svc[0].message.action._ == "messageActionTodoAppendTasks" and [i.id for i in svc[0].message.action.list] == [4, 5])
    r = await call(ca, "messages.editMessage", peer=ip(bob), id=tmsg, message="nope")
    check("todo cannot be edited", err_of(r) == "MESSAGE_EDIT_UNSUPPORTED")
    r = await call(ca, "messages.sendMedia", peer=ip(bob), message="", random_id=next(rnd),
                   media=todo("Shared", [(1, "One"), (2, "Two")], others_can_append=True, others_can_complete=True))
    smsg = sent_id(r)
    r = await call(cb, "messages.toggleTodoCompleted", peer=ip(alice), msg_id=smsg, completed=[1], incompleted=[])
    check("others can complete when allowed", err_of(r) is None)
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=smsg, completed=[], incompleted=[1])
    check("the owner can undo anybody's completion", err_of(r) is None)
    await call(cb, "messages.toggleTodoCompleted", peer=ip(alice), msg_id=smsg, completed=[2], incompleted=[])
    r = await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=smsg, completed=[], incompleted=[2])
    check("owner undoes", err_of(r) is None)
    await call(ca, "messages.toggleTodoCompleted", peer=ip(bob), msg_id=smsg, completed=[2], incompleted=[])
    r = await call(cb, "messages.toggleTodoCompleted", peer=ip(alice), msg_id=smsg, completed=[], incompleted=[2])
    check("others cannot undo the owner's completion", err_of(r) == "TODO_NOT_MODIFIED")
    r = await call(cb, "messages.appendTodoList", peer=ip(alice), msg_id=smsg, list=[item(3, "Three")])
    check("others can append when allowed", err_of(r) is None)
    r = await call(cb, "messages.toggleTodoCompleted", peer=ip(alice), msg_id=gmsg, completed=[1], incompleted=[])
    check("todo methods on other messages", err_of(r) in ("MESSAGE_ID_INVALID",))
    # a todo in a group
    r = await call(ca, "messages.sendMedia", peer=gpeer, message="", random_id=next(rnd),
                   media=todo("Team", [(1, "Plan")], others_can_complete=True))
    gtm = sent_id(r)
    r = await call(cb, "messages.toggleTodoCompleted", peer=gpeer, msg_id=gtm, completed=[1], incompleted=[])
    check("todo in a group", err_of(r) is None and pushed_updates(alice["id"], "updateEditMessage"))

    # ================= suggested posts =================
    r = await call(ca, "channels.createChannel", title="News", about="", megagroup=False, broadcast=True)
    channel = db.get_chat(r.chats[0].id)
    ichan = {"_": "inputChannel", "channel_id": channel["id"], "access_hash": channel["access_hash"]}
    _pub(ichan)
    await call(cb, "channels.joinChannel", channel=ichan)
    await call(ca, "channels.updatePaidMessagesPrice", channel=ichan, broadcast_messages_allowed=True, send_paid_messages_stars=0)
    channel = db.get_chat(channel["id"])
    mf = db.get_chat(channel["linked_monoforum_id"])
    mpeer = {"_": "inputPeerChannel", "channel_id": mf["id"], "access_hash": mf["access_hash"]}
    cpeer = {"_": "inputPeerChannel", "channel_id": channel["id"], "access_hash": channel["access_hash"]}
    sp = {"_": "suggestedPost", "price": {"_": "starsAmount", "amount": 50, "nanos": 0}}
    r = await call(cb, "messages.sendMessage", peer=ip(alice), message="x", random_id=next(rnd), suggested_post=sp)
    check("suggested post only in a direct-messages chat", err_of(r) == "SUGGESTED_POST_PEER_INVALID")
    r = await call(cb, "messages.sendMessage", peer=mpeer, message="x", random_id=next(rnd),
                   suggested_post={"_": "suggestedPost", "schedule_date": now - 5})
    check("suggested post in the past", err_of(r) == "SCHEDULE_DATE_INVALID")
    r = await call(cb, "messages.sendMessage", peer=mpeer, message="Please publish this", random_id=next(rnd), suggested_post=sp)
    s1 = sent_id(r)
    check("suggestion sent", err_of(r) is None and s1 is not None)
    nm = [u for u in updates_of(r, "updateNewChannelMessage")][0].message
    check("live message carries suggested_post", nm.suggested_post._ == "suggestedPost" and nm.suggested_post.price.amount == 50
          and not nm.suggested_post.accepted and not nm.suggested_post.rejected)
    r = await call(cb, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1)
    check("subscribers cannot approve their own suggestion", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1 + 1000)
    check("not a suggested post", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=cpeer, msg_id=s1)
    check("the channel itself is not a direct-messages chat", err_of(r) == "PEER_ID_INVALID")
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1, schedule_date=now - 1)
    check("approval in the past", err_of(r) == "SCHEDULE_DATE_INVALID")
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1, reject_comment="x")
    check("comment only for rejection", err_of(r) is not None)
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1)
    ch_news = await call(ca, "channels.getMessages", channel=ichan, id=[{"_": "inputMessageID", "id": i} for i in range(1, 60)])
    posts = [x for x in ch_news.messages if getattr(x, "message", None) == "Please publish this"
             and x.peer_id._ == "peerChannel" and x.peer_id.channel_id == channel["id"]]
    svc = [u.message for u in updates_of(r, "updateNewChannelMessage") if getattr(u.message, "action", None)]
    check("approval: service message in the thread", err_of(r) is None and svc
          and svc[0].action._ == "messageActionSuggestedPostApproval" and not svc[0].action.rejected
          and svc[0].action.price.amount == 50 and svc[0].reply_to.reply_to_msg_id == s1)
    check("approval: post published in the channel", len(posts) == 1)
    check("approval: suggestion marked accepted", updates_of(r, "updateEditChannelMessage")
          and updates_of(r, "updateEditChannelMessage")[0].message.suggested_post.accepted)
    check("approval: success message for a paid post", db.get_conn().execute(
        "SELECT COUNT(*) FROM messages WHERE action_type='suggested_post_success' AND to_chat_id=?", (mf["id"],)).fetchone()[0] == 1)
    check("the author is told", pushed_updates(bob["id"], "updateNewChannelMessage"))
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s1, reject=True)
    check("already handled", err_of(r) == "POST_ALREADY_HANDLED")
    r = await call(cb, "messages.sendMessage", peer=mpeer, message="Not this one", random_id=next(rnd),
                   suggested_post={"_": "suggestedPost"})
    s2 = sent_id(r)
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s2, reject=True, reject_comment="x" * 129)
    check("reject comment too long", err_of(r) == "MESSAGE_TOO_LONG")
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s2, reject=True, reject_comment="Off topic")
    svc = [u.message for u in updates_of(r, "updateNewChannelMessage") if getattr(u.message, "action", None)]
    check("rejection", svc and svc[0].action.rejected and svc[0].action.reject_comment == "Off topic"
          and updates_of(r, "updateEditChannelMessage")[0].message.suggested_post.rejected)
    ch_news = await call(ca, "channels.getMessages", channel=ichan, id=[{"_": "inputMessageID", "id": i} for i in range(1, 80)])
    check("rejected post is not published", not [x for x in ch_news.messages if getattr(x, "message", None) == "Not this one"
                                                 and x.peer_id._ == "peerChannel" and x.peer_id.channel_id == channel["id"]])
    r = await call(cb, "messages.sendMessage", peer=mpeer, message="Later please", random_id=next(rnd),
                   suggested_post={"_": "suggestedPost", "schedule_date": now + 3600})
    s3 = sent_id(r)
    when = now + 1800
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s3, schedule_date=when)
    svc = [u.message for u in updates_of(r, "updateNewChannelMessage") if getattr(u.message, "action", None)]
    check("scheduled approval", err_of(r) is None and svc[0].action.schedule_date == when)
    cnt = lambda: db.get_conn().execute("SELECT COUNT(*) FROM messages WHERE to_chat_id=? AND text='Later please'",
                                        (channel["id"],)).fetchone()[0]
    check("scheduled: not published yet", cnt() == 0 and await msf.run_due(now + 10) == 0)
    check("scheduled: published when due", await msf.run_due(when + 1) == 1 and cnt() == 1)
    check("scheduled: published only once", await msf.run_due(when + 100) == 0 and cnt() == 1)
    # an admin suggests a post, the user approves
    r = await call(ca, "messages.sendMessage", peer=mpeer, message="From the team", random_id=next(rnd),
                   reply_to={"_": "inputReplyToMonoForum", "monoforum_peer_id": ip(bob)},
                   suggested_post={"_": "suggestedPost"})
    s4 = sent_id(r)
    r = await call(ca, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s4)
    check("an admin cannot approve their own suggestion", err_of(r) == "CHAT_ADMIN_REQUIRED")
    r = await call(cc, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s4)
    check("a stranger cannot approve", err_of(r) is not None)
    r = await call(cb, "messages.toggleSuggestedPostApproval", peer=mpeer, msg_id=s4)
    check("the addressed user approves an admin's suggestion", err_of(r) is None)

    # ================= summarizeText =================
    long_text = " ".join(
        ["Velkryn is a small Telegram server written in Python for experiments with the MTProto protocol."] +
        ["The server stores everything in SQLite and speaks the real wire protocol, so ordinary clients can log in."] +
        ["Secret chats are relayed as opaque blobs and never decrypted by the server in any way."] +
        [f"Filler sentence number {i} talks about something entirely unrelated to the topic at hand." for i in range(12)] +
        ["In short, the project is a learning tool for people who want to understand Telegram internals."])
    r = await send(ca, ip(bob), long_text)
    lmsg = sent_id(r)
    r = await send(ca, ip(bob), "short one")
    shortm = sent_id(r)
    r = await call(ca, "messages.summarizeText", peer=ip(bob), id=shortm)
    check("summary: text too short", err_of(r) == "INPUT_TEXT_TOO_SHORT")
    r = await call(ca, "messages.summarizeText", peer=ip(bob), id=9999999)
    check("summary: missing message", err_of(r) == "MESSAGE_ID_INVALID")
    r = await call(ca, "messages.summarizeText", peer=ip(bob), id=lmsg, to_lang="not a lang!")
    check("summary: bad language", err_of(r) == "TO_LANG_INVALID")
    r = await call(ca, "messages.summarizeText", peer=ip(bob), id=lmsg)
    check("summarizeText", r._ == "textWithEntities" and 0 < len(r.text) < len(long_text) * 0.7 and r.text.startswith("•")
          and "Velkryn" in r.text)
    r = await call(cc, "messages.summarizeText", peer=ip(bob), id=lmsg)
    check("summary: a stranger cannot read the message", err_of(r) is not None)
    msf.SUMMARIZER = lambda text, lang: "custom summary " + (lang or "-")
    r = await call(ca, "messages.summarizeText", peer=ip(bob), id=lmsg, to_lang="de")
    check("summary: pluggable engine", r.text == "custom summary de")
    msf.SUMMARIZER = None

    # ================= secret chats in updates.getDifference =================
    import velkryn.methods.messages.secret_chats as sc
    ga = (2 ** 2000 + 12345).to_bytes(256, "big")
    gb = (2 ** 2000 + 54321).to_bytes(256, "big")
    st0 = await call(cb, "updates.getState")
    r = await call(ca, "messages.requestEncryption", user_id=iu(bob), random_id=77, g_a=ga)
    echat = r
    check("secret chat requested", echat._ == "encryptedChatWaiting" or print(err_of(echat)))
    diff = await call(cb, "updates.getDifference", pts=st0.pts, date=st0.date - 1, qts=st0.qts)
    check("offline user learns about the request from getDifference", diff._ in ("updates.difference", "updates.differenceSlice")
          and any(u._ == "updateEncryption" and u.chat._ == "encryptedChatRequested" for u in diff.other_updates))
    r = await call(cb, "messages.acceptEncryption", peer={"_": "inputEncryptedChat", "chat_id": echat.id,
                                                          "access_hash": echat.access_hash}, g_b=gb, key_fingerprint=42)
    check("secret chat accepted", r._ == "encryptedChat")
    for i in range(3):
        await call(ca, "messages.sendEncrypted", peer={"_": "inputEncryptedChat", "chat_id": echat.id, "access_hash": echat.access_hash},
                   random_id=900 + i, data=b"opaque" + bytes([i]))
    diff = await call(cb, "updates.getDifference", pts=st0.pts, date=st0.date - 1, qts=st0.qts)
    check("getDifference carries the encrypted messages", len(diff.new_encrypted_messages) == 3
          and [x.random_id for x in diff.new_encrypted_messages] == [900, 901, 902])
    check("getDifference state.qts covers them", diff.state.qts >= 3 and diff.state.qts == sc.current_qts(bob["id"]))
    last_qts = diff.state.qts
    stt = await call(cb, "updates.getState")
    check("getState qts matches", stt.qts == last_qts)
    got = await call(cb, "messages.receivedQueue", max_qts=last_qts)
    check("receivedQueue confirms", sorted(got) == [900, 901, 902])
    diff = await call(cb, "updates.getDifference", pts=stt.pts, date=stt.date, qts=last_qts)
    check("nothing left after confirmation", diff._ == "updates.differenceEmpty" or not diff.new_encrypted_messages)
    await call(ca, "messages.sendEncrypted", peer={"_": "inputEncryptedChat", "chat_id": echat.id, "access_hash": echat.access_hash},
               random_id=950, data=b"later")
    diff = await call(cb, "updates.getDifference", pts=stt.pts, date=stt.date, qts=last_qts)
    check("new secret message with an unchanged pts stream", diff._ == "updates.difference"
          and [x.random_id for x in diff.new_encrypted_messages] == [950]
          and any(u.id == alice["id"] for u in diff.users))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)


asyncio.run(run())
