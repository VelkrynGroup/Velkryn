"""The last 17 messages.* methods (secret chats are in secret_chats.py) plus the plumbing they need.

  inline messages   editInlineBotMessage
  games             setGameScore, setInlineGameScore, getGameHighScores, getInlineGameHighScores
  payments (bots)   setBotShippingResults, setBotPrecheckoutResults
  web views         sendWebViewResultMessage, sendWebViewData, sendBotRequestedPeer,
                    getBotApp, requestAppWebView, requestMainWebView
  todo lists        toggleTodoCompleted, appendTodoList
  suggested posts   toggleSuggestedPostApproval
  summaries         summarizeText

Plumbing (all of it is wired in by ``register``; __main__ only has four one-line hooks):

* new message media kinds ``todo`` (inputMediaTodo -> messageMediaToDo) and ``game`` (inputMediaGame ->
  messageMediaGame); a game message shows a "Play" button unless the bot attached its own keyboard;
* reply markups of bot messages are stored (table ``msg_markup``) and returned in ``message.reply_markup``;
  ``messages.editMessage`` can change / drop them;
* messages a user posted through a bot (inline results, web-view results) are remembered in ``inline_messages``
  so the bot can edit them (``InputBotInlineMessageID64``) and set game scores for them; they carry ``via_bot_id``;
* ``suggested_post`` on messages written to a channel's direct-messages thread (monoforum) is stored and
  approved / rejected with toggleSuggestedPostApproval; approved posts are published by a background task;
* service messages: game score, todo completions / new tasks, web-view data, requested peers, bot allowed,
  suggested-post approval / success.

Admin / tool side (there is no BotFather here): ``register_game``, ``register_bot_app``
(+ ``messages_extra.register_web_app`` for the main mini app).

Payments: there is no payments.* flow in this project yet, so the two answer methods work against a
rendezvous that such a flow can use: ``await request_shipping(...)`` / ``await request_precheckout(...)`` push
updateBotShippingQuery / updateBotPrecheckoutQuery to the bot and return what the bot answered.

Summaries: ``SUMMARIZER`` (callable) or ``VELKRYN_SUMMARIZE_CMD`` can replace the built-in extractive summariser.
"""
from __future__ import annotations

import asyncio
from velkryn.utils.lane import wait_external
import contextvars
import json
import math
import os
import re
import secrets
import time
import zlib
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.messages.messages_ext as mx
import velkryn.methods.messages.messages_more as mm
import velkryn.methods.messages.monoforum as mono
import velkryn.methods.db.channels_db as chdb

_H = None
_PILT = None
_orig_extras = None
_orig_action = None

DC_ID = 2
BOT_TIMEOUT = float(os.environ.get("VELKRYN_BOT_TIMEOUT", "10"))
SWEEP_SECONDS = float(os.environ.get("VELKRYN_MSG_SWEEP_SECONDS", "3"))
MAX_TODO_TITLE = 32
MAX_TODO_ITEM = 64
MAX_TODO_ITEMS = 30
MAX_SHIPPING_OPTIONS = 10
MAX_WEBVIEW_DATA = 4096
MAX_BUTTON_TEXT = 64
MAX_REJECT_COMMENT = 128
MAX_SCHEDULE_AHEAD = 366 * 86400
SCORE_NEIGHBOURS = 2
SCORE_TOP = 3
SUMMARY_MIN_CHARS = int(os.environ.get("VELKRYN_SUMMARY_MIN_CHARS", "400"))
START_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{0,64}$")

SUMMARIZER = None   # callable(text, lang | None) -> str (may be async)

err = mm.err
g = mm.g
_now = mm._now
_q = mm._q
_exec = mm._exec
_ok = mm._ok
_bool = mm._bool
_make_req = mm._make_req
_plain = mm._plain
_tg_hash = mm._tg_hash


def _d(o):
    return o._get_recursive_dict() if isinstance(o, TL) else o


def _rid() -> int:
    return secrets.randbits(62) | 1


# --------------------------------------------------------------------------
# tables
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS msg_markup (
            msg_id INTEGER PRIMARY KEY,
            markup BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS inline_messages (
            msg_id      INTEGER PRIMARY KEY,
            bot_id      INTEGER NOT NULL,
            owner_id    INTEGER NOT NULL,
            access_hash INTEGER NOT NULL,
            created     INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS games (
            id          INTEGER PRIMARY KEY,
            bot_id      INTEGER NOT NULL,
            short_name  TEXT NOT NULL,
            title       TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            photo_id    INTEGER,
            document_id INTEGER,
            access_hash INTEGER NOT NULL,
            UNIQUE (bot_id, short_name)
        );
        CREATE TABLE IF NOT EXISTS game_scores (
            game_id INTEGER NOT NULL,
            kind    TEXT NOT NULL,
            a       INTEGER NOT NULL,
            b       INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            score   INTEGER NOT NULL,
            date    INTEGER NOT NULL,
            PRIMARY KEY (game_id, kind, a, b, user_id)
        );
        CREATE TABLE IF NOT EXISTS bot_apps (
            id            INTEGER PRIMARY KEY,
            bot_id        INTEGER NOT NULL,
            short_name    TEXT NOT NULL,
            title         TEXT NOT NULL,
            description   TEXT NOT NULL DEFAULT '',
            photo_id      INTEGER,
            document_id   INTEGER,
            access_hash   INTEGER NOT NULL,
            url           TEXT NOT NULL,
            request_write INTEGER NOT NULL DEFAULT 0,
            UNIQUE (bot_id, short_name)
        );
        CREATE TABLE IF NOT EXISTS bot_app_allowed (
            user_id       INTEGER NOT NULL,
            bot_id        INTEGER NOT NULL,
            write_allowed INTEGER NOT NULL DEFAULT 0,
            date          INTEGER NOT NULL,
            PRIMARY KEY (user_id, bot_id)
        );
        CREATE TABLE IF NOT EXISTS suggested_posts (
            msg_id         INTEGER PRIMARY KEY,
            chat_id        INTEGER NOT NULL,
            from_user_id   INTEGER NOT NULL,
            thread_user_id INTEGER NOT NULL,
            price_amount   INTEGER,
            price_nanos    INTEGER NOT NULL DEFAULT 0,
            schedule_date  INTEGER,
            state          TEXT NOT NULL DEFAULT 'pending',
            publish_at     INTEGER,
            published_id   INTEGER,
            decided_by     INTEGER,
            date           INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_suggested_due ON suggested_posts(state, publish_at);
        """
    )
    conn.commit()


def register_game(bot_id: int, short_name: str, title: str, description: str = "", photo_id: int | None = None,
                  document_id: int | None = None) -> int:
    """Define a game for a bot (admin / tool side). Returns the game id."""
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot"):
        raise ValueError("not a bot")
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]{2,63}$", short_name or ""):
        raise ValueError("bad short name")
    old = _q("SELECT id FROM games WHERE bot_id=? AND short_name=?", (bot_id, short_name)).fetchone()
    gid = old[0] if old else _rid()
    _exec("INSERT INTO games (id, bot_id, short_name, title, description, photo_id, document_id, access_hash) "
          "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, "
          "description=excluded.description, photo_id=excluded.photo_id, document_id=excluded.document_id",
          (gid, bot_id, short_name, title, description, photo_id, document_id, _rid()))
    return gid


def register_bot_app(bot_id: int, short_name: str, title: str, url: str, description: str = "",
                     photo_id: int | None = None, document_id: int | None = None, request_write: bool = False) -> int:
    """Define a direct-link mini app (t.me/bot/short_name) for a bot. Returns the app id."""
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot"):
        raise ValueError("not a bot")
    if not re.match(r"^[A-Za-z][A-Za-z0-9_]{2,63}$", short_name or ""):
        raise ValueError("bad short name")
    if not str(url).startswith("https://"):
        raise ValueError("url must be https")
    old = _q("SELECT id FROM bot_apps WHERE bot_id=? AND short_name=?", (bot_id, short_name)).fetchone()
    aid = old[0] if old else _rid()
    _exec("INSERT INTO bot_apps (id, bot_id, short_name, title, description, photo_id, document_id, access_hash, url, "
          "request_write) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, "
          "description=excluded.description, photo_id=excluded.photo_id, document_id=excluded.document_id, "
          "url=excluded.url, request_write=excluded.request_write",
          (aid, bot_id, short_name, title, description, photo_id, document_id, _rid(), url, 1 if request_write else 0))
    return aid


# --------------------------------------------------------------------------
# small TL helpers
# --------------------------------------------------------------------------

def _text_tl(t: dict) -> TL:
    return TL.from_dict({"_": "textWithEntities", "text": t.get("text", ""),
                         "entities": mm._entities_tl(t.get("entities")) or []})


def _text_from_tl(t) -> dict:
    return {"text": t.text, "entities": _plain(g(t, "entities", None) or [])}


def _photo_tl(pid):
    if pid:
        m = _H.build_message_media_tl({"media": json.dumps({"t": "photo", "id": pid}), "media_kind": "photo"})
        if getattr(m, "_", "") == "messageMediaPhoto":
            return m.photo
    return TL.from_dict({"_": "photoEmpty", "id": 0})


def _doc_tl(did):
    if not did:
        return None
    m = _H.build_message_media_tl({"media": json.dumps({"t": "document", "id": did}), "media_kind": "document"})
    return m.document if getattr(m, "_", "") == "messageMediaDocument" else None


def _game_row(gid: int):
    r = _q("SELECT * FROM games WHERE id=?", (gid,)).fetchone()
    return dict(r) if r else None


def game_by_short(bot_id: int, short_name: str):
    r = _q("SELECT * FROM games WHERE bot_id=? AND short_name=?", (bot_id, short_name)).fetchone()
    return dict(r) if r else None


def _game_tl(gm: dict) -> TL:
    d = {"_": "game", "id": gm["id"], "access_hash": gm["access_hash"], "short_name": gm["short_name"],
         "title": gm["title"], "description": gm["description"], "photo": _photo_tl(gm["photo_id"])}
    doc = _doc_tl(gm["document_id"])
    if doc is not None:
        d["document"] = doc
    return TL.from_dict(d)


def _todo_tl(m: dict) -> TL:
    return TL.from_dict({
        "_": "todoList", "others_can_append": bool(m.get("others_can_append")),
        "others_can_complete": bool(m.get("others_can_complete")), "title": _text_tl(m["title"]),
        "list": [TL.from_dict({"_": "todoItem", "id": i["id"], "title": _text_tl(i)}) for i in m["items"]]})


def _todo_media_tl(m: dict) -> TL:
    comps = [TL.from_dict({"_": "todoCompletion", "id": c["id"],
                           "completed_by": TL.from_dict({"_": "peerUser", "user_id": c["by"]}), "date": c["date"]})
             for c in m.get("completions", [])]
    d = {"_": "messageMediaToDo", "todo": _todo_tl(m)}
    if comps:
        d["completions"] = comps
    return TL.from_dict(d)


def _app_row(aid: int):
    r = _q("SELECT * FROM bot_apps WHERE id=?", (aid,)).fetchone()
    return dict(r) if r else None


def _app_hash(a: dict) -> int:
    return _tg_hash([a["id"], zlib.crc32((a["title"] + "\0" + a["description"] + "\0" + a["url"]).encode()),
                     a["photo_id"] or 0, a["document_id"] or 0])


def _app_tl(a: dict) -> TL:
    d = {"_": "botApp", "id": a["id"], "access_hash": a["access_hash"], "short_name": a["short_name"],
         "title": a["title"], "description": a["description"], "photo": _photo_tl(a["photo_id"]), "hash": _app_hash(a)}
    doc = _doc_tl(a["document_id"])
    if doc is not None:
        d["document"] = doc
    return TL.from_dict(d)


# --------------------------------------------------------------------------
# new media kinds (hooks for __main__.resolve_input_media / build_message_media_tl)
# --------------------------------------------------------------------------

_GAME_CTX: contextvars.ContextVar = contextvars.ContextVar("msf_game_ctx", default=False)


def _merr(m):
    return None, None, err(400, m)


def resolve_media(media, me: dict):
    """inputMediaTodo / inputMediaGame -> (media dict, media_kind, error)."""
    t = media._
    if t == "inputMediaTodo":
        todo = media.todo
        title = _text_from_tl(todo.title)
        if not title["text"].strip() or len(title["text"]) > MAX_TODO_TITLE:
            return _merr("TODO_TITLE_INVALID")
        items = list(todo.list or [])
        if not items:
            return _merr("TODO_ITEMS_EMPTY")
        if len(items) > MAX_TODO_ITEMS:
            return _merr("TODO_ITEMS_TOO_MUCH")
        seen, out = set(), []
        for it in items:
            x = _text_from_tl(it.title)
            if not x["text"].strip() or len(x["text"]) > MAX_TODO_ITEM:
                return _merr("TODO_ITEM_TITLE_INVALID")
            if it.id <= 0 or it.id in seen:
                return _merr("TODO_ITEM_DUPLICATE")
            seen.add(it.id)
            out.append({"id": it.id, **x})
        return ({"t": "todo", "title": title, "items": out, "completions": [],
                 "others_can_append": bool(g(todo, "others_can_append", False)),
                 "others_can_complete": bool(g(todo, "others_can_complete", False))}, "todo", None)
    if t == "inputMediaGame":
        gm = _resolve_game(me, media.id)
        if gm is None:
            return _merr("MEDIA_INVALID")
        if not (me.get("bot") and me["id"] == gm["bot_id"]) and not _GAME_CTX.get():
            return _merr("MEDIA_INVALID")   # only the game's bot (or a user posting its inline result) may send it
        return {"t": "game", "id": gm["id"]}, "game", None
    return _merr("MEDIA_INVALID")


def _resolve_game(me, inp):
    t = getattr(inp, "_", "")
    if t == "inputGameID":
        r = _q("SELECT * FROM games WHERE id=? AND access_hash=?", (inp.id, inp.access_hash)).fetchone()
        return dict(r) if r else None
    if t == "inputGameShortName":
        bot = _H.resolve_input_user(inp.bot_id, me)
        if bot is None or not bot.get("bot"):
            return None
        return game_by_short(bot["id"], inp.short_name)
    return None


def media_tl(media: dict, row: dict, viewer_id):
    """messageMedia for the media kinds defined here (None for anything else)."""
    t = media.get("t")
    if t == "todo":
        return _todo_media_tl(media)
    if t == "game":
        gm = _game_row(media.get("id"))
        if gm is None:
            return TL.from_dict({"_": "messageMediaUnsupported"})
        return TL.from_dict({"_": "messageMediaGame", "game": _game_tl(gm)})
    return None


# --------------------------------------------------------------------------
# reply markups, via-bot bookkeeping, suggested posts: stored when a message is first rendered
# --------------------------------------------------------------------------

_PEND: contextvars.ContextVar = contextvars.ContextVar("msf_pending", default=None)


def _norm_button(b):
    """Input* keyboard buttons (what bots send) -> the KeyboardButton clients receive."""
    t = getattr(b, "_", "")
    d = _d(b)
    if t == "inputKeyboardButtonUrlAuth":
        out = {"_": "keyboardButtonUrlAuth", "text": b.text, "url": b.url, "button_id": 0}
        if g(b, "fwd_text", None):
            out["fwd_text"] = b.fwd_text
        return out
    if t == "inputKeyboardButtonUserProfile":
        return {"_": "keyboardButtonUserProfile", "text": b.text, "user_id": b.user_id.user_id}
    if t == "inputKeyboardButtonRequestPeer":
        return {"_": "keyboardButtonRequestPeer", "text": b.text, "button_id": b.button_id,
                "peer_type": d["peer_type"], "max_quantity": b.max_quantity}
    return d


MAX_MARKUP_ROWS = 100
MAX_MARKUP_ROW_BUTTONS = 8
MAX_MARKUP_BUTTONS = 100
_SAFE_URL = re.compile(r"^(https?://|tg://|ton://|mailto:|tel:)", re.I)


def _button_ok(b) -> bool:
    """False for a button that must not be stored: oversized text / callback data, or an executable URL scheme."""
    g_ = (lambda k: b.get(k)) if isinstance(b, dict) else (lambda k: getattr(b, k, None))
    if len(str(g_("text") or "")) > 256:
        return False
    data = g_("data")
    if data is not None and len(bytes(data)) > 64:
        return False
    for k in ("url", "fwd_text"):
        v = g_(k)
        if v is not None and len(str(v)) > 2048:
            return False
    u = g_("url")
    if u and not _SAFE_URL.match(str(u).strip()):
        return False
    return True


def normalize_markup(mk):
    """ReplyMarkup as sent by a bot -> storable TL (None for empty / unsupported markups)."""
    t = getattr(mk, "_", "")
    if t in ("replyKeyboardHide", "replyKeyboardForceReply"):
        return TL.from_dict(_d(mk))
    if t not in ("replyInlineMarkup", "replyKeyboardMarkup"):
        return None
    d = _d(mk)
    rows_in = list(mk.rows or [])[:MAX_MARKUP_ROWS]
    d["rows"] = []
    total = 0
    for r in rows_in:
        btns = []
        for b in list(r.buttons or [])[:MAX_MARKUP_ROW_BUTTONS]:
            if total >= MAX_MARKUP_BUTTONS:
                break
            nb = _norm_button(b)
            if not _button_ok(nb):
                continue
            btns.append(nb)
            total += 1
        if btns:
            d["rows"].append({"_": "keyboardButtonRow", "buttons": btns})
    n = 0
    for row in d["rows"]:                       # url-auth buttons need distinct ids (messages.requestUrlAuth finds them by id)
        for b in row["buttons"]:
            if isinstance(b, dict) and b.get("_") == "keyboardButtonUrlAuth":
                n += 1
                b["button_id"] = n
    return TL.from_dict(d)


def _markup_get(msg_id: int):
    r = _q("SELECT markup FROM msg_markup WHERE msg_id=?", (msg_id,)).fetchone()
    if r is None:
        return None
    try:
        return TL.decode(__import__("io").BytesIO(bytes(r[0])))
    except Exception:
        return None


def _markup_set(msg_id: int, mk) -> None:
    if mk is None:
        _exec("DELETE FROM msg_markup WHERE msg_id=?", (msg_id,))
    else:
        # stored in the newest schema so that layer 224/225-only constructors survive; rendering re-encodes per client
        import velkryn.tl.layers as _tl_layers
        with _tl_layers.encode_layer(_tl_layers.STORAGE_LAYER):
            blob = TL.encode(mk)
        _exec("INSERT OR REPLACE INTO msg_markup (msg_id, markup) VALUES (?,?)", (msg_id, blob))


def _inline_row(msg_id: int):
    r = _q("SELECT * FROM inline_messages WHERE msg_id=?", (msg_id,)).fetchone()
    return dict(r) if r else None


def _sp_row(msg_id: int):
    r = _q("SELECT * FROM suggested_posts WHERE msg_id=?", (msg_id,)).fetchone()
    return dict(r) if r else None


@contextmanager
def pending(uid: int, random_id: int, markup=None, suggested=None, via_bot=None, allow_game=False):
    """While active, the first rendering of the message (uid, random_id) stores its markup / suggested-post data
    / via-bot link (the live push is built before the sending handler returns)."""
    tok = _PEND.set({"uid": uid, "rid": random_id, "markup": markup, "suggested": suggested, "via_bot": via_bot})
    tok2 = _GAME_CTX.set(True) if allow_game else None
    try:
        yield
    finally:
        _PEND.reset(tok)
        if tok2 is not None:
            _GAME_CTX.reset(tok2)


def _persist_row(row: dict, p: dict) -> bool:
    """Store markup / via-bot link / suggested-post data of a freshly sent message. True if anything was new."""
    mid = row["id"]
    new = False
    if p["markup"] is not None and _q("SELECT 1 FROM msg_markup WHERE msg_id=?", (mid,)).fetchone() is None:
        _markup_set(mid, p["markup"])
        new = True
    if p["via_bot"] and _inline_row(mid) is None:
        _exec("INSERT OR IGNORE INTO inline_messages (msg_id, bot_id, owner_id, access_hash, created) VALUES (?,?,?,?,?)",
              (mid, p["via_bot"], p["uid"], _rid(), _now()))
        new = True
    sg = p["suggested"]
    if sg is not None and _sp_row(mid) is None and row.get("saved_peer_user") and row.get("to_chat_id"):
        _exec("INSERT OR IGNORE INTO suggested_posts (msg_id, chat_id, from_user_id, thread_user_id, price_amount, "
              "price_nanos, schedule_date, date) VALUES (?,?,?,?,?,?,?,?)",
              (mid, row["to_chat_id"], row["from_user_id"], row["saved_peer_user"], sg.get("amount"),
               sg.get("nanos", 0), sg.get("schedule_date"), _now()))
        new = True
    return new


def _persist_pending(row: dict) -> None:
    p = _PEND.get()
    if not p or row.get("action_type") or row["from_user_id"] != p["uid"] or not p["rid"] \
            or row.get("random_id") != p["rid"]:
        return
    _persist_row(row, p)


def _sent_message_ids(res) -> list[int]:
    r = TL.from_dict(res) if isinstance(res, dict) else res
    if getattr(r, "_", "") == "updateShortSentMessage":
        return [r.id]
    out = []
    for u in getattr(r, "updates", None) or []:
        m = getattr(u, "message", None)
        if getattr(u, "_", "") in ("updateNewMessage", "updateNewChannelMessage") and m is not None \
                and getattr(m, "_", "") == "message":
            out.append(m.id)
    return out


def _play_markup(row: dict):
    try:
        m = json.loads(row["media"])
        gm = _game_row(m["id"])
    except Exception:
        return None
    if gm is None:
        return None
    return TL.from_dict({"_": "replyInlineMarkup", "rows": [TL.from_dict({
        "_": "keyboardButtonRow",
        "buttons": [TL.from_dict({"_": "keyboardButtonGame", "text": "Play " + gm["title"]})]})]})


def _stars(amount, nanos=0):
    return TL.from_dict({"_": "starsAmount", "amount": amount, "nanos": nanos})


def _sp_tl(sp: dict) -> TL:
    d = {"_": "suggestedPost", "accepted": sp["state"] in ("accepted", "published"),
         "rejected": sp["state"] == "rejected"}
    if sp["price_amount"] is not None:
        d["price"] = _stars(sp["price_amount"], sp["price_nanos"])
    if sp["schedule_date"]:
        d["schedule_date"] = sp["schedule_date"]
    return TL.from_dict(d)


def _extras(row: dict, viewer_id: int) -> dict:
    ex = _orig_extras(row, viewer_id) if _orig_extras else {}
    try:
        if row.get("action_type"):
            return ex
        _persist_pending(row)
        mid = row["id"]
        mk = _markup_get(mid)
        if mk is None and row.get("media_kind") == "game":
            mk = _play_markup(row)
        if mk is not None:
            ex["reply_markup"] = mk
        il = _inline_row(mid)
        if il is not None:
            ex["via_bot_id"] = il["bot_id"]
        sp = _sp_row(mid)
        if sp is not None:
            ex["suggested_post"] = _sp_tl(sp)
        import velkryn.methods.messages.paid_messages as _pm
        ex.update(_pm.message_extras(row, viewer_id))
    except Exception:
        logger.exception("messages_final.extras")
    return ex


# --------------------------------------------------------------------------
# service-message actions
# --------------------------------------------------------------------------

def _action(action_type: str, data: dict):
    if action_type == "game_score":
        return TL.from_dict({"_": "messageActionGameScore", "game_id": data["game_id"], "score": data["score"]})
    if action_type == "todo_completions":
        return TL.from_dict({"_": "messageActionTodoCompletions", "completed": data.get("completed", []),
                             "incompleted": data.get("incompleted", [])})
    if action_type == "todo_append":
        return TL.from_dict({"_": "messageActionTodoAppendTasks", "list": [
            TL.from_dict({"_": "todoItem", "id": i["id"], "title": _text_tl(i)}) for i in data.get("items", [])]})
    if action_type == "web_view_data":
        return TL.from_dict({"_": "messageActionWebViewDataSent", "text": data.get("text", "")})
    if action_type == "requested_peer":
        return TL.from_dict({"_": "messageActionRequestedPeer", "button_id": data["button_id"],
                             "peers": [TL.from_dict(_peer_ref(p)) for p in data["peers"]]})
    if action_type == "bot_allowed":
        d = {"_": "messageActionBotAllowed", "from_request": bool(data.get("from_request"))}
        a = _app_row(data.get("app_id") or 0)
        if a is not None:
            d["app"] = _app_tl(a)
        elif data.get("domain"):
            d["domain"] = data["domain"]
        return TL.from_dict(d)
    if action_type == "suggested_post_approval":
        d = {"_": "messageActionSuggestedPostApproval", "rejected": bool(data.get("rejected")),
             "balance_too_low": False}
        if data.get("reject_comment"):
            d["reject_comment"] = data["reject_comment"]
        if data.get("schedule_date"):
            d["schedule_date"] = data["schedule_date"]
        if data.get("price_amount") is not None:
            d["price"] = _stars(data["price_amount"], data.get("price_nanos", 0))
        return TL.from_dict(d)
    if action_type == "suggested_post_success":
        return TL.from_dict({"_": "messageActionSuggestedPostSuccess",
                             "price": _stars(data.get("price_amount") or 0, data.get("price_nanos", 0))})
    if action_type == "paid_messages_refunded":
        return TL.from_dict({"_": "messageActionPaidMessagesRefunded", "count": int(data.get("count") or 0),
                             "stars": int(data.get("stars") or 0)})
    if action_type == "no_paid_token_used":
        return TL.from_dict({"_": "messageActionNoPaidMessagesTokenUsed"})
    if action_type == "paid_messages_price":
        d = {"_": "messageActionPaidMessagesPrice", "stars": int(data.get("stars") or 0)}
        if data.get("broadcast_messages_allowed"):
            d["broadcast_messages_allowed"] = True
        return TL.from_dict(d)
    return _orig_action(action_type, data) if _orig_action else None


def _peer_ref(p: dict) -> dict:
    if p["kind"] == "user":
        return {"_": "peerUser", "user_id": p["id"]}
    chat = db.get_chat(p["id"])
    return _H.peer_dict_for_chat(chat) if chat is not None else {"_": "peerChat", "chat_id": p["id"]}


def _requested_peer_tl(p: dict) -> TL:
    if p["kind"] == "user":
        d = {"_": "requestedPeerUser", "user_id": p["id"]}
        if p.get("first_name") is not None:
            d["first_name"], d["last_name"] = p["first_name"], p.get("last_name") or ""
        if p.get("username"):
            d["username"] = p["username"]
        return TL.from_dict(d)
    chat = db.get_chat(p["id"])
    broadcast_like = chat is not None and chat["kind"] in mx.CHANNEL_KINDS
    d = {"_": "requestedPeerChannel" if broadcast_like else "requestedPeerChat",
         "channel_id" if broadcast_like else "chat_id": p["id"]}
    if p.get("title") is not None:
        d["title"] = p["title"]
    if broadcast_like and p.get("username"):
        d["username"] = p["username"]
    return TL.from_dict(d)


def personalize_action(row: dict, action, viewer_id: int):
    """Hook for __main__.row_to_tl_message: the bot sees the *Me variants of web-view data / requested peers."""
    try:
        at = row.get("action_type")
        if at not in ("web_view_data", "requested_peer"):
            return action
        data = json.loads(row["action_data"] or "{}")
        if viewer_id != data.get("bot_id"):
            return action
        if at == "web_view_data":
            return TL.from_dict({"_": "messageActionWebViewDataSentMe", "text": data.get("text", ""),
                                 "data": data.get("data", "")})
        return TL.from_dict({"_": "messageActionRequestedPeerSentMe", "button_id": data["button_id"],
                             "peers": [_requested_peer_tl(p) for p in data["peers"]]})
    except Exception:
        logger.exception("messages_final.personalize_action")
        return action


# --------------------------------------------------------------------------
# helpers shared with messages_extra (callbacks / inline results)
# --------------------------------------------------------------------------

def _inline_id(il: dict) -> TL:
    return TL.from_dict({"_": "inputBotInlineMessageID64", "dc_id": DC_ID, "owner_id": il["owner_id"],
                         "id": il["msg_id"], "access_hash": il["access_hash"]})


def inline_msg_id(msg_id: int):
    """InputBotInlineMessageID64 of a message posted through a bot (None for other messages)."""
    il = _inline_row(msg_id)
    return _inline_id(il) if il else None


def inline_msg_id_from_result(res):
    """InputBotInlineMessageID64 for the message a send* result created, if it was posted through a bot and has a
    keyboard (like Telegram, bots only get msg_id for such messages)."""
    for mid in _sent_message_ids(res):
        il = _inline_row(mid)
        row = db.get_message(mid)
        if il is not None and row is not None and (_markup_get(mid) is not None or row.get("media_kind") == "game"):
            return _inline_id(il)
    return None


def callback_target(row: dict):
    """(bot row | None, InputBotInlineMessageID64 | None, game_short_name | None) for a callback query on `row`."""
    il = _inline_row(row["id"])
    bot = db.get_user(il["bot_id"]) if il else db.get_user(row["from_user_id"])
    short = None
    if row.get("media_kind") == "game" and row.get("media"):
        gm = _game_row(json.loads(row["media"]).get("id"))
        short = gm["short_name"] if gm else None
    return bot, (_inline_id(il) if il else None), short


def _parse_inline_id(inp):
    """InputBotInlineMessageID(64) -> (msg_id, access_hash) | None."""
    t = getattr(inp, "_", "")
    if t == "inputBotInlineMessageID64":
        return inp.id, inp.access_hash
    if t == "inputBotInlineMessageID":
        return inp.id, inp.access_hash
    return None


def _inline_target(me, inp):
    """Resolve an inline message id for bot `me` -> (row, inline row, error)."""
    p = _parse_inline_id(inp)
    if p is None:
        return None, None, err(400, "MESSAGE_ID_INVALID")
    il = _inline_row(p[0])
    if il is None or il["access_hash"] != p[1] or (me is not None and me.get("bot") and il["bot_id"] != me["id"]):
        return None, None, err(400, "MESSAGE_ID_INVALID")
    row = db.get_message(il["msg_id"])
    if row is None:
        return None, None, err(400, "MESSAGE_ID_INVALID")
    return row, il, None


# --------------------------------------------------------------------------
# row <-> peer helpers
# --------------------------------------------------------------------------

def _participants(row: dict) -> list[int]:
    if row.get("to_chat_id"):
        return [p["user_id"] for p in db.get_chat_participants(row["to_chat_id"])]
    return [row["from_user_id"], row["to_user_id"]]


def _peer_for(row: dict, viewer_id: int):
    """(kind, target) of the chat `row` lives in, as seen by `viewer_id`."""
    if row.get("to_chat_id"):
        return "chat", db.get_chat(row["to_chat_id"])
    other = row["to_user_id"] if row["from_user_id"] == viewer_id else row["from_user_id"]
    return "user", db.get_user(other)


def _user_client(uid: int):
    return mm._client_for(uid) or mm._system_client()


def _edit_update(row: dict, viewer_id: int) -> TL:
    msg = _H.row_to_tl_message(row, viewer_id)
    chat = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
    if chat is not None and chat["kind"] in mx.CHANNEL_KINDS:
        return TL.from_dict({"_": "updateEditChannelMessage", "message": msg,
                             "pts": db.bump_chat_pts(chat["id"]), "pts_count": 1})
    return TL.from_dict({"_": "updateEditMessage", "message": msg, "pts": 0, "pts_count": 1})


async def _fanout(client, viewer: dict, row: dict, ups: list):
    kind, target = _peer_for(row, viewer["id"])
    return await mx._sync(client, viewer, kind, target, ups)


def _visible_in_peer(me, kind, target, row) -> bool:
    return mx._row_in_peer(me, kind, target, row) and mx.can_see(me, row)


# --------------------------------------------------------------------------
# bot payments rendezvous
# --------------------------------------------------------------------------

_PAY_PENDING: dict[int, dict] = {}


async def _pay_query(bot_id: int, user_id: int, kind: str, update_fields: dict):
    bot, user = db.get_user(bot_id), db.get_user(user_id)
    if bot is None or not bot.get("bot") or user is None:
        return {"error": "BOT_INVALID"}
    qid = _rid()
    fut = asyncio.get_running_loop().create_future()
    _PAY_PENDING[qid] = {"bot": bot_id, "user": user_id, "kind": kind, "fut": fut}
    upd = TL.from_dict({"_": "updateBotShippingQuery" if kind == "shipping" else "updateBotPrecheckoutQuery",
                        "query_id": qid, "user_id": user_id, **update_fields})
    try:
        env = TL.from_dict(_H.build_updates([upd], _H.users_tl_for_ids({bot_id, user_id}, bot), [], _now()))
        await _PILT.push_to_users({bot_id}, env)
        return await wait_external(fut, BOT_TIMEOUT)
    except asyncio.TimeoutError:
        return {"error": "BOT_RESPONSE_TIMEOUT"}
    finally:
        _PAY_PENDING.pop(qid, None)


async def request_shipping(bot_id: int, user_id: int, payload: bytes, address: dict) -> dict:
    """Ask the bot for shipping options. -> {"options": [ShippingOption TL ...]} or {"error": text}."""
    return await _pay_query(bot_id, user_id, "shipping", {
        "payload": payload, "shipping_address": TL.from_dict({"_": "postAddress", "street_line1": "", "street_line2": "",
                                                              "city": "", "state": "", "country_iso2": "",
                                                              "post_code": "", **address})})


async def request_precheckout(bot_id: int, user_id: int, payload: bytes, currency: str, total_amount: int,
                              info: dict | None = None, shipping_option_id: str | None = None) -> dict:
    """Pre-checkout confirmation. -> {"ok": True} or {"error": text}."""
    f = {"payload": payload, "currency": currency, "total_amount": total_amount}
    if info:
        f["info"] = TL.from_dict({"_": "paymentRequestedInfo", **info})
    if shipping_option_id:
        f["shipping_option_id"] = shipping_option_id
    return await _pay_query(bot_id, user_id, "precheckout", f)


# --------------------------------------------------------------------------
# summaries
# --------------------------------------------------------------------------

_SENT_RE = re.compile(r"(?<=[.!?…。！？])\s+|\n+")
_WORD_RE = re.compile(r"\w+", re.UNICODE)


def summarize_extractive(text: str, max_sentences: int = 5) -> str:
    """Frequency-based extractive summary: the highest scoring sentences, kept in their original order."""
    sents = [s.strip() for s in _SENT_RE.split(text) if s and len(s.strip()) > 2]
    if len(sents) <= 2:
        return text.strip()
    docs = [[w.lower() for w in _WORD_RE.findall(s)] for s in sents]
    df = Counter(w for d in docs for w in set(d))
    n = len(sents)
    tf = Counter(w for d in docs for w in d if len(w) > 2)
    # words present in nearly every sentence carry no information; rare words in one sentence are noise
    weight = {w: c * math.log(1 + n / df[w]) for w, c in tf.items() if df[w] < max(3, 0.6 * n)}
    scores = []
    for i, d in enumerate(docs):
        if not d:
            scores.append(0.0)
            continue
        s = sum(weight.get(w, 0.0) for w in set(d)) / math.sqrt(len(d))
        if i == 0:
            s *= 1.25
        scores.append(s)
    k = max(2, min(max_sentences, round(n * 0.25)))
    chosen = sorted(sorted(range(n), key=lambda i: -scores[i])[:k])
    out = [sents[i] for i in chosen]
    while len(" ".join(out)) > 0.6 * len(text) and len(out) > 2:
        out.pop()
    return "\n".join("• " + s for s in out)


async def _summarize(text: str, lang):
    if SUMMARIZER is not None:
        r = SUMMARIZER(text, lang)
        return await r if asyncio.iscoroutine(r) else r
    cmd = os.environ.get("VELKRYN_SUMMARIZE_CMD")
    if cmd:
        import velkryn.methods.messages.messages_extra as mse
        return await asyncio.get_running_loop().run_in_executor(
            None, mse._run_cmd, cmd, text.encode(), {"VELKRYN_TO_LANG": lang or ""})
    return summarize_extractive(text)


# --------------------------------------------------------------------------
# suggested posts: publishing
# --------------------------------------------------------------------------

async def _publish_post(sp: dict, poster_id: int) -> int | None:
    """Copy an approved suggested post into the channel. Returns the new message id."""
    mf = db.get_chat(sp["chat_id"])
    ch = mono.channel_of(mf) if mf else None
    src = db.get_message(sp["msg_id"])
    if ch is None or src is None:
        return None
    saved = db.send_chat_message(poster_id, ch["id"], src["text"] or "",
                                 entities=json.loads(src["entities"]) if src.get("entities") else None,
                                 media=json.loads(src["media"]) if src.get("media") else None,
                                 media_kind=src.get("media_kind"))
    row = db.get_message(saved["id"])
    poster = db.get_user(poster_id)
    upd = TL.from_dict({"_": "updateNewChannelMessage", "message": _H.row_to_tl_message(row, poster_id),
                        "pts": db.bump_chat_pts(ch["id"]), "pts_count": 1})
    users = _H.users_tl_for_ids({p["user_id"] for p in db.get_chat_participants(ch["id"])} | {poster_id}, poster)
    try:
        await _H.sync_updates(mm._system_client(), [upd], users,
                              [TL.from_dict(_H.chat_or_channel_tl(ch, poster_id))], saved["date"])
    except Exception:
        logger.exception("suggested post: push failed")
    _exec("UPDATE suggested_posts SET state='published', published_id=? WHERE msg_id=?", (saved["id"], sp["msg_id"]))
    if sp["price_amount"]:
        await _post_in_thread(mf, sp["thread_user_id"], poster_id, "suggested_post_success",
                              {"price_amount": sp["price_amount"], "price_nanos": sp["price_nanos"]}, sp["msg_id"])
    return saved["id"]


async def _post_in_thread(mf: dict, thread_user: int, actor_id: int, action_type: str, data: dict, reply_to: int,
                          client=None, extra_updates=()):
    """Service message in a monoforum thread; returns the update dict of the fan-out."""
    svc = mx._add_service(actor_id, None, mf["id"], action_type, data, reply_to=reply_to)
    mono.set_thread(svc["id"], thread_user, reply_to)
    svc = db.get_message(svc["id"])
    actor = db.get_user(actor_id)
    ups = [TL.from_dict({"_": "updateNewChannelMessage", "message": _H.row_to_tl_message(svc, actor_id),
                         "pts": db.bump_chat_pts(mf["id"]), "pts_count": 1}), *extra_updates]
    ch = mono.channel_of(mf)
    users = _H.users_tl_for_ids(mono._member_ids_for(mf, thread_user, actor_id), actor)
    chats = [TL.from_dict(_H.chat_or_channel_tl(mf, actor_id)), TL.from_dict(_H.chat_or_channel_tl(ch, actor_id))]
    return await _H.sync_updates(client or mm._system_client(), ups, users, chats, _now())


async def run_due(now: int | None = None) -> int:
    """Publish approved suggested posts whose time has come. Returns how many were published."""
    now = now or _now()
    n = 0
    for r in _q("SELECT * FROM suggested_posts WHERE state='accepted' AND publish_at<=? ORDER BY publish_at",
                (now,)).fetchall():
        sp = dict(r)
        if _exec("UPDATE suggested_posts SET state='publishing' WHERE msg_id=? AND state='accepted'",
                 (sp["msg_id"],)).rowcount == 0:
            continue
        try:
            if await _publish_post(sp, sp["decided_by"]) is not None:
                n += 1
        except Exception:
            logger.exception("suggested post publish")
            _exec("UPDATE suggested_posts SET state='accepted' WHERE msg_id=? AND state='publishing'", (sp["msg_id"],))
    return n


async def _background(pilt):
    while True:
        await asyncio.sleep(SWEEP_SECONDS)
        try:
            await run_due()
        except Exception:
            logger.exception("messages_final background")


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H, _PILT, _orig_extras, _orig_action
    _H, _PILT = helpers, pilt
    import velkryn.methods.messages.messages_extra as mse
    current_user = helpers.current_user
    resolve_peer = helpers.resolve_input_peer
    add = pilt.on_message

    if not getattr(mx.message_extras, "_msf_wrapped", False):
        _orig_extras, _orig_action = mx.message_extras, mx.action_tl
        _extras._msf_wrapped = True
        mx.message_extras, mx.action_tl = _extras, _action

    def need_user(client):
        me = current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def need_bot(client):
        me, e = need_user(client)
        if e:
            return None, e
        if not me.get("bot"):
            return None, err(400, "USER_BOT_REQUIRED")
        return me, None

    def peer_or_err(me, peer):
        r = resolve_peer(peer, me)
        if r is None:
            return None, None, err(400, "PEER_ID_INVALID")
        kind, target = r
        if kind == "chat" and (target.get("monoforum_of") or not db.is_chat_member(target["id"], me["id"])):
            return None, None, err(400, "PEER_ID_INVALID")
        return kind, target, None

    def message_in_peer(me, peer, msg_id):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, None, None, e
        row = db.get_message(msg_id) if msg_id else None
        if not _visible_in_peer(me, kind, target, row):
            return None, None, None, err(400, "MESSAGE_ID_INVALID")
        return kind, target, row, None

    # ================= hooks around sendMessage / sendMedia / editMessage =================

    def wrap_send(orig):
        async def handler(client, request, session_id):
            me = current_user(client)
            o = request.obj
            markup = suggested = None
            if me is not None:
                if me.get("bot") and g(o, "reply_markup", None) is not None:
                    markup = normalize_markup(o.reply_markup)
                sp = g(o, "suggested_post", None)
                if sp is not None:
                    r = resolve_peer(o.peer, me)
                    if r is None or r[0] != "chat" or not mono.is_monoforum(r[1]):
                        return err(400, "SUGGESTED_POST_PEER_INVALID")
                    sd = g(sp, "schedule_date", None)
                    if sd is not None and not _now() < sd <= _now() + MAX_SCHEDULE_AHEAD:
                        return err(400, "SCHEDULE_DATE_INVALID")
                    pr = g(sp, "price", None)
                    if pr is not None and (pr.amount < 0 or not 0 <= pr.nanos < 10 ** 9):
                        return err(400, "STARS_AMOUNT_INVALID")
                    suggested = {"amount": pr.amount if pr is not None else None,
                                 "nanos": pr.nanos if pr is not None else 0, "schedule_date": sd}
            if markup is None and suggested is None:
                res = await orig(client, request, session_id)
                p = _PEND.get()            # an outer context (inline / web-view result posting)
            else:
                with pending(me["id"], o.random_id, markup=markup, suggested=suggested):
                    res = await orig(client, request, session_id)
                    p = _PEND.get()
                    await finalize(client, me, res, p)
                return res
            if me is not None and p and p["uid"] == me["id"]:
                await finalize(client, me, res, p)
            return res
        return handler

    async def finalize(client, me, res, p):
        """Store what the live render could not (private chats are pushed as short updates, with no render)."""
        try:
            if getattr(TL.from_dict(res) if isinstance(res, dict) else res, "_", "") == "rpc_error":
                return
            for mid in _sent_message_ids(res):
                row = db.get_message(mid)
                if row is None or row["from_user_id"] != me["id"] or row.get("to_chat_id"):
                    continue
                if _persist_row(row, p):     # private chat: tell both sides about the extras
                    await _fanout(_user_client(me["id"]), me, row, [_edit_update(row, me["id"])])
        except Exception:
            logger.exception("messages_final.finalize")

    for name in ("messages.sendMessage", "messages.sendMedia"):
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = wrap_send(chain[0])

    def wrap_edit(orig):
        async def handler(client, request, session_id):
            me = current_user(client)
            o = request.obj
            if me is None or not me.get("bot") or g(o, "reply_markup", None) is None:
                return await orig(client, request, session_id)
            kind, target, row, e = message_in_peer_bot(me, o.peer, o.id)
            if e:
                return await orig(client, request, session_id)
            if row["from_user_id"] != me["id"]:
                return await orig(client, request, session_id)
            old = _markup_get(row["id"])
            new = normalize_markup(o.reply_markup)
            if new is not None and getattr(new, "_", "") in ("replyKeyboardHide", "replyKeyboardForceReply"):
                new = None   # these only matter when a message is sent
            changed = (TL.encode(new) if new is not None else None) != (TL.encode(old) if old is not None else None)
            if changed:
                _markup_set(row["id"], new)
            has_content = any(g(o, k, None) is not None for k in ("message", "media", "entities"))
            if has_content:
                res = await orig(client, request, session_id)
                r = TL.from_dict(res) if isinstance(res, dict) else res
                if getattr(r, "_", "") == "rpc_error":
                    if r.error_message == "MESSAGE_NOT_MODIFIED" and changed:
                        return await edit_push(client, me, row["id"])
                    if changed:
                        _markup_set(row["id"], old)
                return res
            if not changed:
                return err(400, "MESSAGE_NOT_MODIFIED")
            return await edit_push(client, me, row["id"])
        return handler

    def message_in_peer_bot(me, peer, msg_id):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, None, None, e
        row = db.get_message(msg_id) if msg_id else None
        if not mx._row_in_peer(me, kind, target, row):
            return None, None, None, err(400, "MESSAGE_ID_INVALID")
        return kind, target, row, None

    async def edit_push(client, me, msg_id):
        now = _now()
        _exec("UPDATE messages SET edit_date=? WHERE id=?", (now, msg_id))
        row = db.get_message(msg_id)
        return TL.from_dict(await _fanout(client, me, row, [_edit_update(row, me["id"])]))

    chain = pilt.handlers.get("messages.editMessage")
    if chain:
        chain[0] = wrap_edit(chain[0])

    # ================= editInlineBotMessage =================

    @add("messages.editInlineBotMessage")
    async def edit_inline_bot_message(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        row, il, e = _inline_target(me, o.id)
        if e:
            return e
        if row.get("action_type"):
            return err(400, "MESSAGE_ID_INVALID")
        old_media = json.loads(row["media"]) if row.get("media") else None
        old_kind = row.get("media_kind") if old_media else None
        old_entities = json.loads(row["entities"]) if row.get("entities") else None
        text, ents = row["text"] or "", old_entities
        if g(o, "message", None) is not None:
            text = o.message
            ents = _H.with_auto_mention_entities(text, g(o, "entities", None))
        elif g(o, "entities", None) is not None:
            ents = _H.with_auto_mention_entities(text, o.entities)
        new_media, new_kind, media_changed = old_media, old_kind, False
        inm = g(o, "media", None)
        if inm is not None and inm._ != "inputMediaEmpty":
            if old_media is None or old_kind in ("poll", "sticker", "dice", "todo", "game"):
                return err(400, "MESSAGE_EDIT_UNSUPPORTED")
            md, mk, er = _H.resolve_input_media(inm, me)
            if er is not None:
                return er
            if mk in ("sticker", "poll", "dice", "todo", "game"):
                return err(400, "MEDIA_NEW_INVALID")
            new_media, new_kind, media_changed = md, mk, md != old_media
        if new_media is None and not text:
            return err(400, "MESSAGE_EMPTY")
        if len(text) > (__import__("velkryn.methods.premium.premium", fromlist=["x"]).limit(me["id"], "caption_length") if new_media else 4096):
            return err(400, "MESSAGE_TOO_LONG" if not new_media else "MEDIA_CAPTION_TOO_LONG")
        old_mk = _markup_get(row["id"])
        mk_changed = False
        new_mk = old_mk
        if g(o, "reply_markup", None) is not None:
            new_mk = normalize_markup(o.reply_markup)
            if getattr(new_mk, "_", "") in ("replyKeyboardHide", "replyKeyboardForceReply"):
                new_mk = None
            mk_changed = (TL.encode(new_mk) if new_mk is not None else None) != (TL.encode(old_mk) if old_mk is not None else None)
        elif g(o, "message", None) is not None or inm is not None:
            new_mk, mk_changed = None, old_mk is not None     # like Telegram: an edit without markup drops it
        if text == (row["text"] or "") and json.dumps(ents) == json.dumps(old_entities) and not media_changed \
                and not mk_changed:
            return err(400, "MESSAGE_NOT_MODIFIED")
        now = _now()
        if mk_changed:
            _markup_set(row["id"], new_mk)
        if text != (row["text"] or "") or json.dumps(ents) != json.dumps(old_entities) or media_changed:
            row = db.edit_message_row(row["id"], text, ents, new_media, new_kind, now)
        else:
            _exec("UPDATE messages SET edit_date=? WHERE id=?", (now, row["id"]))
            row = db.get_message(row["id"])
        owner = db.get_user(il["owner_id"]) or db.get_user(row["from_user_id"])
        await _fanout(mm._system_client(), owner, row, [_edit_update(row, owner["id"])])
        return _ok()

    # ================= games =================

    def game_of(row):
        if row is None or row.get("media_kind") != "game" or not row.get("media"):
            return None
        return _game_row(json.loads(row["media"]).get("id"))

    def scope_of(row):
        if row.get("to_chat_id"):
            return "chat", row["to_chat_id"], 0
        a, b = sorted((row["from_user_id"], row["to_user_id"]))
        return "user", a, b

    def scoreboard(gm, row):
        k, a, b = scope_of(row)
        rows = _q("SELECT user_id, score FROM game_scores WHERE game_id=? AND kind=? AND a=? AND b=? "
                  "ORDER BY score DESC, date ASC, user_id ASC", (gm["id"], k, a, b)).fetchall()
        return [(i + 1, r[0], r[1]) for i, r in enumerate(rows)]

    def board_text(gm, rows):
        lines = []
        for pos, uid, sc in rows[:10]:
            u = db.get_user(uid) or {}
            name = ((u.get("first_name") or "") + " " + (u.get("last_name") or "")).strip() or str(uid)
            lines.append(f"{pos}. {name} — {sc}")
        return "\n".join(lines)

    async def apply_score(bot, row, user_id, score, force, edit_message):
        gm = game_of(row)
        if gm is None or gm["bot_id"] != bot["id"]:
            return err(400, "MESSAGE_ID_INVALID")
        user = db.get_user(user_id)
        if user is None or user.get("bot") or user.get("deleted"):
            return err(400, "USER_ID_INVALID")
        if user_id not in _participants(row):
            return err(400, "USER_NOT_PARTICIPANT")
        if score is None or score < 0:
            return err(400, "SCORE_INVALID")
        k, a, b = scope_of(row)
        cur = _q("SELECT score FROM game_scores WHERE game_id=? AND kind=? AND a=? AND b=? AND user_id=?",
                 (gm["id"], k, a, b, user_id)).fetchone()
        if cur is not None and (score == cur[0] or (score < cur[0] and not force)):
            return err(400, "BOT_SCORE_NOT_MODIFIED")
        _exec("INSERT OR REPLACE INTO game_scores (game_id, kind, a, b, user_id, score, date) VALUES (?,?,?,?,?,?,?)",
              (gm["id"], k, a, b, user_id, score, _now()))
        if row.get("to_chat_id"):
            svc = mx._add_service(user_id, None, row["to_chat_id"], "game_score",
                                  {"game_id": gm["id"], "score": score}, reply_to=row["id"])
        else:
            other = row["to_user_id"] if row["from_user_id"] == user_id else row["from_user_id"]
            svc = mx._add_service(user_id, other, None, "game_score", {"game_id": gm["id"], "score": score},
                                  reply_to=row["id"])
        kind, target = _peer_for(row, user_id)
        ups = [mx._new_msg_update(user, kind, target, svc)]
        if edit_message:
            text = board_text(gm, scoreboard(gm, row))
            now = _now()
            row = db.edit_message_row(row["id"], text, None, json.loads(row["media"]), "game", now)
            ups.append(_edit_update(row, user_id))
        return await _fanout(mm._system_client(), user, row, ups)

    @add("messages.setGameScore")
    async def set_game_score(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        kind, target, row, e = message_in_peer_bot(me, o.peer, o.id)
        if e:
            return e
        if row["from_user_id"] != me["id"]:
            return err(400, "MESSAGE_ID_INVALID")
        u = helpers.resolve_input_user(o.user_id, me)
        if u is None:
            return err(400, "USER_ID_INVALID")
        res = await apply_score(me, row, u["id"], o.score, bool(g(o, "force", False)), bool(g(o, "edit_message", False)))
        return res if isinstance(res, dict) and res.get("_") == "rpc_error" else TL.from_dict(res)

    @add("messages.setInlineGameScore")
    async def set_inline_game_score(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        row, il, e = _inline_target(me, o.id)
        if e:
            return e
        u = helpers.resolve_input_user(o.user_id, me)
        if u is None:
            return err(400, "USER_ID_INVALID")
        res = await apply_score(me, row, u["id"], o.score, bool(g(o, "force", False)), bool(g(o, "edit_message", False)))
        if isinstance(res, dict) and res.get("_") == "rpc_error":
            return res
        return _ok()

    def high_scores(me, row, user_id):
        gm = game_of(row)
        if gm is None:
            return err(400, "MESSAGE_ID_INVALID")
        u = helpers.resolve_input_user(user_id, me)
        if u is None:
            return err(400, "USER_ID_INVALID")
        board = scoreboard(gm, row)
        mine = next((p for p, uid, _s in board if uid == u["id"]), None)
        want = set(range(1, SCORE_TOP + 1))
        if mine is not None:
            want |= set(range(mine - SCORE_NEIGHBOURS, mine + SCORE_NEIGHBOURS + 1))
        picked = [(p, uid, s) for p, uid, s in board if p in want]
        uids = {uid for _p, uid, _s in picked} | {me["id"]}
        return {"_": "messages.highScores",
                "scores": [TL.from_dict({"_": "highScore", "pos": p, "user_id": uid, "score": s}) for p, uid, s in picked],
                "users": _H.users_tl_for_ids(uids, me)}

    @add("messages.getGameHighScores")
    async def get_game_high_scores(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        if me.get("bot"):
            kind, target, row, e = message_in_peer_bot(me, o.peer, o.id)
        else:
            kind, target, row, e = message_in_peer(me, o.peer, o.id)
        if e:
            return e
        return high_scores(me, row, o.user_id)

    @add("messages.getInlineGameHighScores")
    async def get_inline_game_high_scores(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        row, il, e = _inline_target(me, request.obj.id)
        if e:
            return e
        if not me.get("bot") and not mx.can_see(me, row):
            return err(400, "MESSAGE_ID_INVALID")
        return high_scores(me, row, request.obj.user_id)

    # ================= bot payment answers =================

    @add("messages.setBotShippingResults")
    async def set_bot_shipping_results(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        p = _PAY_PENDING.get(o.query_id)
        if p is None or p["bot"] != me["id"] or p["kind"] != "shipping" or p["fut"].done():
            return err(400, "QUERY_ID_INVALID")
        error, opts = g(o, "error", None), list(g(o, "shipping_options", None) or [])
        if error is not None:
            if not error.strip() or len(error) > 200:
                return err(400, "ERROR_TEXT_EMPTY" if not error.strip() else "ERROR_TEXT_TOO_LONG")
            if opts:
                return err(400, "SHIPPING_OPTIONS_INVALID")
            p["fut"].set_result({"error": error})
            return _ok()
        if not opts or len(opts) > MAX_SHIPPING_OPTIONS:
            return err(400, "SHIPPING_OPTIONS_INVALID")
        ids = set()
        for opt in opts:
            if not opt.id or len(opt.id.encode()) > 32 or opt.id in ids or not opt.title or not opt.prices:
                return err(400, "SHIPPING_OPTIONS_INVALID")
            ids.add(opt.id)
        p["fut"].set_result({"options": [TL.from_dict(_d(x)) for x in opts]})
        return _ok()

    @add("messages.setBotPrecheckoutResults")
    async def set_bot_precheckout_results(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        p = _PAY_PENDING.get(o.query_id)
        if p is None or p["bot"] != me["id"] or p["kind"] != "precheckout" or p["fut"].done():
            return err(400, "QUERY_ID_INVALID")
        ok, error = bool(g(o, "success", False)), g(o, "error", None)
        if ok == (error is not None):
            return err(400, "ERROR_TEXT_EMPTY")    # exactly one of success / error
        if error is not None and (not error.strip() or len(error) > 200):
            return err(400, "ERROR_TEXT_EMPTY" if not error.strip() else "ERROR_TEXT_TOO_LONG")
        p["fut"].set_result({"ok": True} if ok else {"error": error})
        return _ok()

    # ================= web views =================

    def web_view_session(me, qid):
        r = _q("SELECT * FROM web_view_sessions WHERE query_id=? AND bot_id=? AND expires>?",
               (qid, me["id"], _now())).fetchone()
        return dict(r) if r else None

    @add("messages.sendWebViewResultMessage")
    async def send_web_view_result_message(client, request, session_id):
        me, e = need_bot(client)
        if e:
            return e
        o = request.obj
        m = re.match(r"^AAH(\d+)$", o.bot_query_id or "")
        s = web_view_session(me, int(m.group(1))) if m else None
        if s is None:
            return err(400, "QUERY_ID_INVALID")
        ec = mse._validate_result(o.result, me["id"])
        if ec:
            return err(400, ec)
        user = db.get_user(s["user_id"])
        target = db.get_user(s["peer_id"]) if s["peer_kind"] == "user" else db.get_chat(s["peer_id"])
        if user is None or target is None:
            return err(400, "QUERY_ID_INVALID")
        method, fields = mse.EXPORT.post_as_user(o.result, me)
        if method is None:
            return err(400, "RESULT_TYPE_INVALID")
        uclient = mm._client_for(user["id"])
        if uclient is None:
            return err(400, "QUERY_ID_INVALID")
        rid = _rid()
        req = _make_req(method, peer=mse.EXPORT.input_peer_dict(user, s["peer_kind"], target), random_id=rid, **fields)
        sm = o.result.send_message
        mk = normalize_markup(sm.reply_markup) if g(sm, "reply_markup", None) is not None else None
        with pending(user["id"], rid, markup=mk, via_bot=me["id"], allow_game=o.result._ == "inputBotInlineResultGame"):
            out = await pilt.handlers[method][0](uclient, SimpleNamespace(obj=req, message_id=1, seq_no=0), session_id)
        if getattr(TL.from_dict(out) if isinstance(out, dict) else out, "_", "") == "rpc_error":
            return out
        ups = []
        if getattr(TL.from_dict(out) if isinstance(out, dict) else out, "_", "") == "updateShortSentMessage":
            full = mse.EXPORT.sent_to_updates(user, s["peer_kind"], target, out, rid)
            ups = list(full.updates)
        ups.append(TL.from_dict({"_": "updateWebViewResultSent", "query_id": s["query_id"]}))
        try:
            await mm._push_me(uclient, user, ups, extra_users=({target["id"]} if s["peer_kind"] == "user" else ()))
        except Exception:
            logger.exception("updateWebViewResultSent")
        d = {"_": "webViewMessageSent"}
        mid = inline_msg_id_from_result(out)
        if mid is not None:
            d["msg_id"] = mid
        return d

    @add("messages.sendWebViewData")
    async def send_web_view_data(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot = helpers.resolve_input_user(o.bot, me)
        if bot is None or not bot.get("bot") or bot.get("deleted") or bot["id"] == me["id"] or me.get("bot"):
            return err(400, "BOT_INVALID")
        if not o.button_text or len(o.button_text) > MAX_BUTTON_TEXT:
            return err(400, "BUTTON_TEXT_INVALID")
        if not o.data or len(o.data.encode()) > MAX_WEBVIEW_DATA:
            return err(400, "DATA_INVALID")
        if db.is_blocked(bot["id"], me["id"]):
            return err(403, "USER_IS_BLOCKED")
        old = db.find_message_by_random_id(me["id"], o.random_id)
        if old is not None:
            return TL.from_dict(await _fanout_quiet(me, old))
        svc = mx._add_service(me["id"], bot["id"], None, "web_view_data",
                              {"text": o.button_text, "data": o.data, "bot_id": bot["id"]})
        _exec("UPDATE messages SET random_id=? WHERE id=?", (o.random_id, svc["id"]))
        row = db.get_message(svc["id"])
        return TL.from_dict(await mx._sync(client, me, "user", bot, [mx._new_msg_update(me, "user", bot, row)]))

    async def _fanout_quiet(me, row):
        """Result of a retried request: the already stored message, nothing is pushed again."""
        kind, target = _peer_for(row, me["id"])
        return _H.build_updates([mx._new_msg_update(me, kind, target, row)],
                                _H.users_tl_for_ids({me["id"], target["id"]} if kind == "user" else {me["id"]}, me),
                                [], _now())

    def button_in_markup(mk, button_id):
        for r in getattr(mk, "rows", None) or []:
            for b in r.buttons:
                if getattr(b, "_", "") == "keyboardButtonRequestPeer" and b.button_id == button_id:
                    return b
        return None

    def peer_matches(me, b, kind, target, via_bot_id=None):
        """Does the chosen peer fit the button's RequestPeerType?"""
        pt = b.peer_type
        t = pt._
        if t == "requestPeerTypeCreateBot":  # layer 224: the user created a bot through the requesting (manager) bot
            if kind != "user" or not target.get("bot"):
                return False
            import velkryn.methods.bots.bots as _bots
            if _bots.get_bot_owner(target["id"]) != me["id"]:
                return False
            if g(pt, "bot_managed", False):
                r = _q("SELECT manager_id FROM managed_bots WHERE bot_id=?", (target["id"],)).fetchone()
                return bool(r and via_bot_id is not None and r[0] == via_bot_id)
            return True
        if t == "requestPeerTypeUser":
            if kind != "user" or target.get("deleted"):
                return False
            if g(pt, "bot", None) is not None and bool(target.get("bot")) != _bool(pt.bot):
                return False
            return True
        if kind != "chat":
            return False
        if t == "requestPeerTypeChat":
            if target["kind"] not in ("group", "megagroup"):
                return False
            if g(pt, "forum", None) is not None and bool(target.get("forum")) != _bool(pt.forum):
                return False
        elif target["kind"] != "broadcast":
            return False
        if g(pt, "creator", False) and target["creator_id"] != me["id"]:
            return False
        if g(pt, "has_username", None) is not None and bool(target.get("username")) != _bool(pt.has_username):
            return False
        return True

    @add("messages.sendBotRequestedPeer")
    async def send_bot_requested_peer(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        if kind != "user" or not target.get("bot") or target["id"] == me["id"]:
            return err(400, "PEER_ID_INVALID")
        row = None
        req_id = getattr(o, "webapp_req_id", None)
        if o.msg_id:
            row = db.get_message(o.msg_id)
            if not mx._row_in_peer(me, kind, target, row) or not mx.can_see(me, row):
                return err(400, "MESSAGE_ID_INVALID")
            mk = _markup_get(row["id"])
            b = button_in_markup(mk, o.button_id) if mk is not None else None
        elif req_id:
            # layer 224 Mini App: the button was prepared by the bot with bots.requestWebViewButton
            import time as _time
            import velkryn.methods.messages.layer224 as l224
            item = l224._BUTTONS.get(req_id)
            if item is None or item[0] < _time.time() or item[1] != target["id"] or item[2] != me["id"]:
                return err(400, "WEBAPP_REQ_ID_INVALID")
            b = item[3] if getattr(item[3], "button_id", None) == o.button_id else None
        else:
            return err(400, "MESSAGE_ID_INVALID")
        if b is None:
            return err(400, "BUTTON_ID_INVALID")
        reqs = list(o.requested_peers or [])
        if not reqs or len(reqs) > (b.max_quantity or 1):
            return err(400, "REQUESTED_PEERS_INVALID" if reqs else "REQUESTED_PEERS_EMPTY")
        out, seen = [], set()
        for ip in reqs:
            r = resolve_peer(ip, me)
            if r is None:
                return err(400, "PEER_ID_INVALID")
            pk, pt = r
            if pk == "chat" and (pt.get("monoforum_of") or not db.is_chat_member(pt["id"], me["id"])):
                return err(400, "PEER_ID_INVALID")
            if (pk, pt["id"]) in seen or not peer_matches(me, b, pk, pt, target["id"]):
                return err(400, "REQUESTED_PEERS_INVALID")
            seen.add((pk, pt["id"]))
            item = {"kind": pk, "id": pt["id"]}
            if pk == "user":
                item.update(first_name=pt.get("first_name") or "", last_name=pt.get("last_name") or "",
                            username=pt.get("username"))
            else:
                item.update(title=pt.get("title"), username=pt.get("username"))
            out.append(item)
        if b.peer_type._ == "requestPeerTypeCreateBot":
            # layer 224: the user finished creating a managed bot -> messageActionManagedBotCreated (user -> manager bot)
            svc = mx._add_service(me["id"], target["id"], None, "managed_bot_created",
                                  {"bot_id": out[0]["id"]}, reply_to=row["id"] if row else None)
        else:
            svc = mx._add_service(me["id"], target["id"], None, "requested_peer",
                                  {"button_id": o.button_id, "peers": out, "bot_id": target["id"]},
                                  reply_to=row["id"] if row else None)
        row = db.get_message(svc["id"])
        return TL.from_dict(await mx._sync(client, me, "user", target, [mx._new_msg_update(me, "user", target, row)]))

    # ---- mini apps ----

    def resolve_app(me, inp):
        t = getattr(inp, "_", "")
        if t == "inputBotAppID":
            r = _q("SELECT * FROM bot_apps WHERE id=? AND access_hash=?", (inp.id, inp.access_hash)).fetchone()
        elif t == "inputBotAppShortName":
            bot = helpers.resolve_input_user(inp.bot_id, me)
            if bot is None or not bot.get("bot"):
                return None, err(400, "BOT_INVALID")
            r = _q("SELECT * FROM bot_apps WHERE bot_id=? AND short_name=?", (bot["id"], inp.short_name)).fetchone()
        else:
            r = None
        if r is None:
            return None, err(400, "BOT_APP_INVALID")
        return dict(r), None

    def app_allowed(uid, bot_id):
        r = _q("SELECT write_allowed FROM bot_app_allowed WHERE user_id=? AND bot_id=?", (uid, bot_id)).fetchone()
        return None if r is None else bool(r[0])

    @add("messages.getBotApp")
    async def get_bot_app(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        a, e = resolve_app(me, request.obj.app)
        if e:
            return e
        out = {"_": "messages.botApp", "inactive": app_allowed(me["id"], a["bot_id"]) is None,
               "request_write_access": bool(a["request_write"]) and not app_allowed(me["id"], a["bot_id"]),
               "has_settings": False,
               "app": TL.from_dict({"_": "botAppNotModified"}) if request.obj.hash and request.obj.hash == _app_hash(a)
               else _app_tl(a)}
        return out

    @add("messages.requestAppWebView")
    async def request_app_web_view(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        a, e = resolve_app(me, o.app)
        if e:
            return e
        bot = db.get_user(a["bot_id"])
        if bot is None or not bot.get("bot") or bot.get("deleted"):
            return err(400, "BOT_INVALID")
        if resolve_peer(o.peer, me) is None:
            return err(400, "PEER_ID_INVALID")
        start = g(o, "start_param", None)
        if start is not None and not START_PARAM_RE.match(start):
            return err(400, "START_PARAM_INVALID")
        if not mse.EXPORT.check_url(a["url"]):
            return err(400, "URL_INVALID")
        prev = app_allowed(me["id"], bot["id"])
        write = bool(g(o, "write_allowed", False))
        _exec("INSERT INTO bot_app_allowed (user_id, bot_id, write_allowed, date) VALUES (?,?,?,?) "
              "ON CONFLICT(user_id, bot_id) DO UPDATE SET write_allowed = MAX(write_allowed, excluded.write_allowed)",
              (me["id"], bot["id"], 1 if write else 0, _now()))
        if write and not prev:
            row = mx._add_service(me["id"], bot["id"], None, "bot_allowed", {"app_id": a["id"]})
            row = db.get_message(row["id"])
            try:
                await mx._sync(_user_client(me["id"]), me, "user", bot, [mx._new_msg_update(me, "user", bot, row)])
            except Exception:
                logger.exception("bot_allowed service message")
        return {"_": "webViewResultUrl", "fullsize": not g(o, "compact", False),
                "fullscreen": bool(g(o, "fullscreen", False)),
                "url": mse.EXPORT.web_url(a["url"], bot, me, o.platform, g(o, "theme_params", None), None, start)}

    @add("messages.requestMainWebView")
    async def request_main_web_view(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot = helpers.resolve_input_user(o.bot, me)
        if bot is None or not bot.get("bot") or bot.get("deleted"):
            return err(400, "BOT_INVALID")
        if resolve_peer(o.peer, me) is None:
            return err(400, "PEER_ID_INVALID")
        wa = _q("SELECT * FROM web_apps WHERE bot_id=?", (bot["id"],)).fetchone()
        if wa is None:
            return err(400, "BOT_INVALID")
        start = g(o, "start_param", None)
        if start is not None and not START_PARAM_RE.match(start):
            return err(400, "START_PARAM_INVALID")
        if not mse.EXPORT.check_url(wa["url"]):
            return err(400, "URL_INVALID")
        return {"_": "webViewResultUrl", "fullsize": not g(o, "compact", False),
                "fullscreen": bool(g(o, "fullscreen", False)),
                "url": mse.EXPORT.web_url(wa["url"], bot, me, o.platform, g(o, "theme_params", None), None, start)}

    # ================= todo lists =================

    def todo_message(me, peer, msg_id):
        kind, target, row, e = message_in_peer(me, peer, msg_id)
        if e:
            return None, None, None, None, e
        if row.get("media_kind") != "todo" or not row.get("media"):
            return None, None, None, None, err(400, "MESSAGE_ID_INVALID")
        if kind == "chat" and target["kind"] == "broadcast":
            return None, None, None, None, err(400, "MESSAGE_ID_INVALID")
        return kind, target, row, json.loads(row["media"]), None

    def store_todo(row, media):
        _exec("UPDATE messages SET media=? WHERE id=?", (json.dumps(media), row["id"]))
        return db.get_message(row["id"])

    def todo_service(me, kind, target, row, action_type, data):
        if kind == "chat":
            svc = mx._add_service(me["id"], None, target["id"], action_type, data, reply_to=row["id"])
        else:
            svc = mx._add_service(me["id"], target["id"], None, action_type, data, reply_to=row["id"])
        return db.get_message(svc["id"])

    @add("messages.toggleTodoCompleted")
    async def toggle_todo_completed(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, row, m, e = todo_message(me, o.peer, o.msg_id)
        if e:
            return e
        done, undone = list(o.completed or []), list(o.incompleted or [])
        if not done and not undone:
            return err(400, "TODO_NOT_MODIFIED")
        if set(done) & set(undone):
            return err(400, "TODO_ITEM_ID_INVALID")
        ids = {i["id"] for i in m["items"]}
        if any(i not in ids for i in done + undone):
            return err(400, "TODO_ITEM_ID_INVALID")
        is_owner = row["from_user_id"] == me["id"]
        if not is_owner and not m.get("others_can_complete"):
            return err(403, "MESSAGE_AUTHOR_REQUIRED")
        comps = {c["id"]: c for c in m.get("completions", [])}
        did, undid = [], []
        for i in done:
            if i not in comps:
                comps[i] = {"id": i, "by": me["id"], "date": _now()}
                did.append(i)
        for i in undone:
            c = comps.get(i)
            if c is not None and (c["by"] == me["id"] or is_owner):
                del comps[i]
                undid.append(i)
        if not did and not undid:
            return err(400, "TODO_NOT_MODIFIED")
        order = {i["id"]: n for n, i in enumerate(m["items"])}
        m["completions"] = sorted(comps.values(), key=lambda c: order[c["id"]])
        row = store_todo(row, m)
        svc = todo_service(me, kind, target, row, "todo_completions", {"completed": did, "incompleted": undid})
        ups = [_edit_update(row, me["id"]), mx._new_msg_update(me, kind, target, svc)]
        return TL.from_dict(await mx._sync(client, me, kind, target, ups))

    @add("messages.appendTodoList")
    async def append_todo_list(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, row, m, e = todo_message(me, o.peer, o.msg_id)
        if e:
            return e
        if row["from_user_id"] != me["id"] and not m.get("others_can_append"):
            return err(403, "MESSAGE_AUTHOR_REQUIRED")
        new = list(o.list or [])
        if not new:
            return err(400, "TODO_ITEMS_EMPTY")
        if len(m["items"]) + len(new) > MAX_TODO_ITEMS:
            return err(400, "TODO_ITEMS_TOO_MUCH")
        ids = {i["id"] for i in m["items"]}
        add_items = []
        for it in new:
            x = _text_from_tl(it.title)
            if not x["text"].strip() or len(x["text"]) > MAX_TODO_ITEM:
                return err(400, "TODO_ITEM_TITLE_INVALID")
            if it.id <= 0 or it.id in ids:
                return err(400, "TODO_ITEM_DUPLICATE")
            ids.add(it.id)
            add_items.append({"id": it.id, **x})
        m["items"] += add_items
        row = store_todo(row, m)
        svc = todo_service(me, kind, target, row, "todo_append", {"items": add_items})
        ups = [_edit_update(row, me["id"]), mx._new_msg_update(me, kind, target, svc)]
        return TL.from_dict(await mx._sync(client, me, kind, target, ups))

    # ================= suggested posts =================

    @add("messages.toggleSuggestedPostApproval")
    async def toggle_suggested_post_approval(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        r = resolve_peer(o.peer, me)
        if r is None or r[0] != "chat" or not mono.is_monoforum(r[1]):
            return err(400, "PEER_ID_INVALID")
        mf = r[1]
        sp = _sp_row(o.msg_id) if o.msg_id else None
        row = db.get_message(o.msg_id) if sp else None
        if sp is None or row is None or row.get("to_chat_id") != mf["id"]:
            return err(400, "MESSAGE_ID_INVALID")
        suggested_by_user = sp["from_user_id"] == sp["thread_user_id"]
        if suggested_by_user:
            if not mono.is_admin(mf, me["id"]):
                return err(403, "CHAT_ADMIN_REQUIRED")
        elif me["id"] != sp["thread_user_id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        if sp["state"] != "pending":
            return err(400, "POST_ALREADY_HANDLED")
        reject = bool(g(o, "reject", False))
        comment = g(o, "reject_comment", None)
        sd = g(o, "schedule_date", None)
        if reject:
            if comment is not None and len(comment) > MAX_REJECT_COMMENT:
                return err(400, "MESSAGE_TOO_LONG")
            if sd is not None:
                return err(400, "SCHEDULE_DATE_INVALID")
        else:
            if comment is not None:
                return err(400, "MESSAGE_TOO_LONG" if len(comment) > MAX_REJECT_COMMENT else "REJECT_COMMENT_INVALID")
            if sd is not None and not _now() < sd <= _now() + MAX_SCHEDULE_AHEAD:
                return err(400, "SCHEDULE_DATE_INVALID")
        data = {"rejected": reject, "price_amount": sp["price_amount"], "price_nanos": sp["price_nanos"]}
        if reject and comment:
            data["reject_comment"] = comment
        when = None
        if not reject:
            when = sd or sp["schedule_date"]
            if when is not None and when <= _now():
                when = None
            if when:
                data["schedule_date"] = when
        ch = mono.channel_of(mf)
        poster = me["id"] if chdb.can(ch, me["id"], "post_messages") else ch["creator_id"]
        new_state = "rejected" if reject else "accepted"
        _exec("UPDATE suggested_posts SET state=?, publish_at=?, decided_by=? WHERE msg_id=?",
              (new_state, when or _now(), poster, sp["msg_id"]))
        row = db.get_message(row["id"])
        edit = _edit_update(row, me["id"])
        res = await _post_in_thread(mf, sp["thread_user_id"], me["id"], "suggested_post_approval", data, row["id"],
                                    client=client, extra_updates=[edit])
        if not reject and not when:
            sp2 = _sp_row(sp["msg_id"])
            _exec("UPDATE suggested_posts SET state='publishing' WHERE msg_id=? AND state='accepted'", (sp["msg_id"],))
            await _publish_post(sp2, poster)
        return TL.from_dict(res)

    # ================= summarizeText =================

    @add("messages.summarizeText")
    async def summarize_text(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, row, e = message_in_peer(me, o.peer, o.id)
        if e:
            return e
        lang = g(o, "to_lang", None)
        if lang is not None and not mse.LANG_RE.match(lang):
            return err(400, "TO_LANG_INVALID")
        tone_name = getattr(o, "tone", None)
        if tone_name:
            import velkryn.methods.messages.textai as textai
            if not textai.tone_supported(tone_name):
                return err(400, "TONE_INVALID")
        text = (row.get("text") or "").strip()
        if row.get("action_type") or not text:
            return err(400, "MESSAGE_ID_INVALID")
        if len(text) < SUMMARY_MIN_CHARS:
            return err(400, "INPUT_TEXT_TOO_SHORT")
        try:
            summary = await _summarize(text, lang)
        except Exception:
            logger.exception("summarize")
            return err(500, "SUMMARIZATION_FAILED")
        if not summary:
            return err(500, "SUMMARIZATION_FAILED")
        if lang:
            try:
                tr = await mse._translate(summary, lang)
            except Exception:
                tr = None
            summary = tr or summary
        if tone_name:
            summary = await textai.apply_tone(summary, tone_name)
        return TL.from_dict({"_": "textWithEntities", "text": summary, "entities": []})

    # ================= background =================
    try:
        asyncio.get_running_loop().create_task(_background(pilt))
    except RuntimeError:
        pass
