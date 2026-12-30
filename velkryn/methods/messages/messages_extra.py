"""Yet more messages.* methods (27): pinned saved dialogs, bots (callback / inline / start), web views,
attach-menu bots, transcription / translation, chat-history import, custom-emoji search, DH config.

  saved dialogs   getPinnedSavedDialogs, toggleSavedDialogPin, reorderPinnedSavedDialogs
  bots            startBot, getBotCallbackAnswer, setBotCallbackAnswer,
                  getInlineBotResults, setInlineBotResults, sendInlineBotResult,
                  savePreparedInlineMessage, getPreparedInlineMessage
  web views       toggleBotInAttachMenu, getAttachMenuBot, requestSimpleWebView, requestWebView, prolongWebView
  text / audio    transcribeAudio, rateTranscribedAudio, translateText      (engines are pluggable, see below)
  history import  checkHistoryImport, checkHistoryImportPeer, initHistoryImport, uploadImportedMedia,
                  startHistoryImport
  misc            searchCustomEmoji, reportSponsoredMessage, getDhConfig

Bots are normal accounts (users.bot=1) logged in with a token.  Callback queries / inline queries are pushed to
the bot as updateBotCallbackQuery / updateBotInlineQuery; the asking client waits (VELKRYN_BOT_TIMEOUT seconds,
default 10) for setBotCallbackAnswer / setInlineBotResults, otherwise BOT_RESPONSE_TIMEOUT.

Engines: ``TRANSCRIBER`` / ``TRANSLATOR`` are module attributes that can be replaced by a callable, or driven by
the env vars VELKRYN_TRANSCRIBE_CMD (audio on stdin, text on stdout; env VELKRYN_MIME) and
VELKRYN_TRANSLATE_CMD (text on stdin, translation on stdout; env VELKRYN_TO_LANG).  Without an engine both
methods answer 500 *_UNAVAILABLE.

Mini apps: a bot has an attach-menu entry / main web app only after ``register_web_app(bot_id, url, ...)``
(admin/tool side, there is no BotFather here).  initData is signed like the real thing (HMAC-SHA256 with the bot token).

Handlers are appended to the existing chain; getAttachMenuBots (older stub) is replaced in place.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

import asyncio
from velkryn.utils.lane import wait_external
import sys
import base64
import calendar
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import time
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import quote

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.messages.messages_ext as mx
import velkryn.methods.messages.messages_more as mm
from velkryn.utils.gen_primes import CURRENT_DH_PRIME

_H = None
_PILT = None

BOT_TIMEOUT = float(os.environ.get("VELKRYN_BOT_TIMEOUT", "10"))
MAX_PINNED_SAVED = 5
DH_G = 3
DH_VERSION = 1
MAX_INLINE_RESULTS = 50
MAX_CB_DATA = 64
MAX_IMPORT_MESSAGES = 20000
MAX_IMPORT_BYTES = 64 * 1024 * 1024
IMPORT_CHUNK = 100
PREPARED_TTL = 3600
WEBVIEW_TTL = 600
START_PARAM_RE = re.compile(r"^[A-Za-z0-9_-]{0,64}$")
LANG_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})?$")
MAX_TRANSLATE_LEN = 4096
MAX_TRANSLATE_ITEMS = 20

EXPORT = None        # helpers shared with messages_final (set by register)
TRANSCRIBER = None   # callable(bytes, mime) -> str (may be async)
TRANSLATOR = None    # callable(str, to_lang) -> str (may be async)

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
        CREATE TABLE IF NOT EXISTS saved_dialog_pins (
            user_id   INTEGER NOT NULL,
            peer_id   INTEGER NOT NULL,
            pos       INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_id)
        );
        CREATE TABLE IF NOT EXISTS inline_queries (
            query_id      INTEGER PRIMARY KEY,
            bot_id        INTEGER NOT NULL,
            user_id       INTEGER NOT NULL,
            peer_kind     TEXT,
            peer_id       INTEGER,
            query         TEXT NOT NULL DEFAULT '',
            offset        TEXT NOT NULL DEFAULT '',
            answered      INTEGER NOT NULL DEFAULT 0,
            gallery       INTEGER NOT NULL DEFAULT 0,
            private       INTEGER NOT NULL DEFAULT 0,
            cache_time    INTEGER NOT NULL DEFAULT 300,
            next_offset   TEXT,
            switch_pm     TEXT,
            switch_web    TEXT,
            results       TEXT NOT NULL DEFAULT '[]',
            created       INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_inline_queries_lookup ON inline_queries(bot_id, query, offset, answered);
        CREATE TABLE IF NOT EXISTS prepared_inline (
            id        TEXT PRIMARY KEY,
            bot_id    INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            result    TEXT NOT NULL,
            peer_types TEXT NOT NULL DEFAULT '[]',
            expires   INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS web_apps (
            bot_id      INTEGER PRIMARY KEY,
            url         TEXT NOT NULL,
            short_name  TEXT NOT NULL,
            attach_menu INTEGER NOT NULL DEFAULT 1,
            request_write INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS attach_menu_enabled (
            user_id       INTEGER NOT NULL,
            bot_id        INTEGER NOT NULL,
            write_allowed INTEGER NOT NULL DEFAULT 0,
            date          INTEGER NOT NULL,
            PRIMARY KEY (user_id, bot_id)
        );
        CREATE TABLE IF NOT EXISTS web_view_sessions (
            query_id  INTEGER PRIMARY KEY,
            user_id   INTEGER NOT NULL,
            bot_id    INTEGER NOT NULL,
            peer_kind TEXT NOT NULL,
            peer_id   INTEGER NOT NULL,
            expires   INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transcriptions (
            msg_id           INTEGER PRIMARY KEY,
            transcription_id INTEGER NOT NULL,
            text             TEXT NOT NULL,
            date             INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transcription_ratings (
            user_id          INTEGER NOT NULL,
            transcription_id INTEGER NOT NULL,
            good             INTEGER NOT NULL,
            date             INTEGER NOT NULL,
            PRIMARY KEY (user_id, transcription_id)
        );
        CREATE TABLE IF NOT EXISTS history_imports (
            id          INTEGER PRIMARY KEY,
            user_id     INTEGER NOT NULL,
            peer_kind   TEXT NOT NULL,
            peer_id     INTEGER NOT NULL,
            text        TEXT NOT NULL,
            media_count INTEGER NOT NULL DEFAULT 0,
            started     INTEGER NOT NULL DEFAULT 0,
            created     INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS history_import_media (
            import_id  INTEGER NOT NULL,
            file_name  TEXT NOT NULL,
            media      TEXT NOT NULL,
            media_kind TEXT,
            PRIMARY KEY (import_id, file_name)
        );
        CREATE TABLE IF NOT EXISTS sponsored_reports (
            user_id INTEGER NOT NULL,
            random_id BLOB NOT NULL,
            option    BLOB,
            date      INTEGER NOT NULL
        );
        """
    )
    conn.commit()


def register_web_app(bot_id: int, url: str, short_name: str | None = None, attach_menu: bool = True,
                     request_write: bool = False) -> None:
    """Give a bot a mini app (main web app + optional attach-menu entry). For admin tools / tests."""
    bot = db.get_user(bot_id)
    if bot is None or not bot.get("bot"):
        raise ValueError("not a bot")
    _exec("INSERT OR REPLACE INTO web_apps (bot_id, url, short_name, attach_menu, request_write) VALUES (?,?,?,?,?)",
          (bot_id, url, short_name or bot["first_name"], 1 if attach_menu else 0, 1 if request_write else 0))


# --------------------------------------------------------------------------
# in-memory rendezvous (bot answers)
# --------------------------------------------------------------------------

_CB_PENDING: dict[int, dict] = {}
_CB_CACHE: dict[tuple, tuple[float, dict]] = {}
_INLINE_WAIT: dict[int, asyncio.Future] = {}


def _is_bot(u) -> bool:
    return bool(u) and bool(u.get("bot")) and not u.get("deleted")


def _push_to(user_id: int, me: dict, ups: list):
    users = _H.users_tl_for_ids({me["id"], user_id}, me)
    env = TL.from_dict(_H.build_updates(ups, users, [], _now()))
    return _PILT.push_to_users({user_id}, env)


def _has_sessions(user_id: int) -> bool:
    try:
        return bool(db.get_sessions_for_user(user_id))
    except Exception:
        return False


# --------------------------------------------------------------------------
# inline results <-> TL
# --------------------------------------------------------------------------

_SUPPORTED_SEND = {"inputBotInlineMessageText", "inputBotInlineMessageMediaAuto", "inputBotInlineMessageMediaGeo",
                   "inputBotInlineMessageMediaVenue", "inputBotInlineMessageMediaContact",
                   "inputBotInlineMessageMediaWebPage", "inputBotInlineMessageGame",
                   "inputBotInlineMessageWidget", "inputBotInlineMessageWidgetId"}   # the last two: layer 233 widgets (layer233.py)


def _enc(o) -> str:
    return base64.b64encode(TL.encode(o)).decode()


def _dec(s: str):
    return TL.decode(BytesIO(base64.b64decode(s)))


def _web_doc(d):
    if d is None:
        return None
    return TL.from_dict({"_": "webDocumentNoProxy", "url": d.url, "size": d.size or 0,
                         "mime_type": d.mime_type or "", "attributes": [TL.from_dict(_d(a)) for a in (d.attributes or [])]})


def _geo_tl(gp):
    if getattr(gp, "_", "") != "inputGeoPoint":
        return {"_": "geoPointEmpty"}
    out = {"_": "geoPoint", "long": gp.long, "lat": gp.lat, "access_hash": 0}
    r = g(gp, "accuracy_radius", None)
    if r is not None:
        out["accuracy_radius"] = r
    return out


def _markup(m):
    return {"reply_markup": TL.from_dict(_d(m))} if m is not None else {}


def _entities(m):
    return {"entities": [TL.from_dict(_d(e)) for e in m.entities]} if g(m, "entities", None) else {}


def _bot_message_tl(m):
    t = m._
    rm = _markup(g(m, "reply_markup", None))
    if t == "inputBotInlineMessageText":
        return TL.from_dict({"_": "botInlineMessageText", "no_webpage": bool(g(m, "no_webpage", False)),
                             "invert_media": bool(g(m, "invert_media", False)), "message": m.message,
                             **_entities(m), **rm})
    if t == "inputBotInlineMessageMediaAuto":
        return TL.from_dict({"_": "botInlineMessageMediaAuto", "invert_media": bool(g(m, "invert_media", False)),
                             "message": m.message, **_entities(m), **rm})
    if t == "inputBotInlineMessageMediaGeo":
        out = {"_": "botInlineMessageMediaGeo", "geo": TL.from_dict(_geo_tl(m.geo_point)), **rm}
        for k in ("heading", "period", "proximity_notification_radius"):
            if g(m, k, None) is not None:
                out[k] = getattr(m, k)
        return TL.from_dict(out)
    if t == "inputBotInlineMessageMediaVenue":
        return TL.from_dict({"_": "botInlineMessageMediaVenue", "geo": TL.from_dict(_geo_tl(m.geo_point)),
                             "title": m.title, "address": m.address, "provider": m.provider, "venue_id": m.venue_id,
                             "venue_type": m.venue_type, **rm})
    if t == "inputBotInlineMessageMediaContact":
        return TL.from_dict({"_": "botInlineMessageMediaContact", "phone_number": m.phone_number,
                             "first_name": m.first_name, "last_name": m.last_name, "vcard": m.vcard, **rm})
    if t == "inputBotInlineMessageMediaWebPage":
        return TL.from_dict({"_": "botInlineMessageMediaWebPage", "invert_media": bool(g(m, "invert_media", False)),
                             "force_large_media": bool(g(m, "force_large_media", False)),
                             "force_small_media": bool(g(m, "force_small_media", False)), "manual": True, "safe": True,
                             "message": m.message, "url": m.url, **_entities(m), **rm})
    if t == "inputBotInlineMessageGame":
        return TL.from_dict({"_": "botInlineMessageMediaAuto", "message": "", **rm})
    if t in ("inputBotInlineMessageWidget", "inputBotInlineMessageWidgetId"):
        import velkryn.methods.messages.layer233 as l233
        return l233.inline_message_tl(m, sys.modules[__name__])
    raise ValueError(t)


def _result_tl(res):
    """InputBotInlineResult -> BotInlineResult (what clients get in messages.botResults)."""
    t = res._
    msg = _bot_message_tl(res.send_message)
    if t == "inputBotInlineResultGame":
        return TL.from_dict({"_": "botInlineResult", "id": res.id, "type": "game", "title": res.short_name,
                             "send_message": msg})
    if t == "inputBotInlineResult":
        out = {"_": "botInlineResult", "id": res.id, "type": res.type, "send_message": msg}
        for k in ("title", "description", "url"):
            if g(res, k, None) is not None:
                out[k] = getattr(res, k)
        if g(res, "thumb", None) is not None:
            out["thumb"] = _web_doc(res.thumb)
        if g(res, "content", None) is not None:
            out["content"] = _web_doc(res.content)
        return TL.from_dict(out)
    out = {"_": "botInlineMediaResult", "id": res.id, "type": res.type, "send_message": msg}
    if t == "inputBotInlineResultPhoto":
        media = _H.build_message_media_tl({"media": json.dumps({"t": "photo", "id": res.photo.id}), "media_kind": "photo"})
        out["photo"] = media.photo
    else:
        media = _H.build_message_media_tl({"media": json.dumps({"t": "document", "id": res.document.id}),
                                           "media_kind": "document"})
        out["document"] = media.document
        for k in ("title", "description"):
            if g(res, k, None) is not None:
                out[k] = getattr(res, k)
    return TL.from_dict(out)


def _validate_result(res, bot_id=None):
    """Returns an RPC error string or None."""
    t = getattr(res, "_", "")
    if t == "inputBotInlineResultGame":
        import velkryn.methods.messages.messages_final as msf
        if getattr(res.send_message, "_", "") != "inputBotInlineMessageGame":
            return "RESULT_TYPE_INVALID"
        if not res.id or len(res.id.encode()) > 64:
            return "RESULT_ID_INVALID"
        if bot_id is None or msf.game_by_short(bot_id, res.short_name) is None:
            return "GAME_INVALID"
        return None
    if t not in ("inputBotInlineResult", "inputBotInlineResultPhoto", "inputBotInlineResultDocument"):
        return "RESULT_TYPE_INVALID"
    if getattr(res.send_message, "_", "") not in _SUPPORTED_SEND - {"inputBotInlineMessageGame"}:
        return "RESULT_TYPE_INVALID"
    if res.send_message._ in ("inputBotInlineMessageWidget", "inputBotInlineMessageWidgetId"):
        import velkryn.methods.messages.layer233 as l233
        ec = l233.validate_inline(res.send_message, bot_id)
        if ec:
            return ec
    if not res.id or len(res.id.encode()) > 64:
        return "RESULT_ID_INVALID"
    if not res.type:
        return "RESULT_TYPE_INVALID"
    if t == "inputBotInlineResultPhoto":
        info = db.get_media_file(res.photo.id)
        if info is None or info["kind"] != "photo":
            return "PHOTO_INVALID"
    if t == "inputBotInlineResultDocument":
        info = db.get_media_file(res.document.id)
        if info is None or info["kind"] != "document":
            return "DOCUMENT_INVALID"
    return None


def _peer_type_of(bot_id: int, kind, target):
    if kind is None:
        return None
    if kind == "user":
        if target["id"] == bot_id:
            return "inlineQueryPeerTypeSameBotPM"
        return "inlineQueryPeerTypeBotPM" if target.get("bot") else "inlineQueryPeerTypePM"
    return {"group": "inlineQueryPeerTypeChat", "megagroup": "inlineQueryPeerTypeMegagroup",
            "broadcast": "inlineQueryPeerTypeBroadcast"}.get(target["kind"], "inlineQueryPeerTypeChat")


# --------------------------------------------------------------------------
# audio / translation engines
# --------------------------------------------------------------------------

_SECRET_ENV = ("KEY", "SECRET", "TOKEN", "PASSWORD", "_SA_JSON", "CREDENTIAL")


def _run_cmd(cmd: str, data: bytes, env_extra: dict) -> str:
    import shlex
    env = {k: v for k, v in os.environ.items() if not any(w in k.upper() for w in _SECRET_ENV)}
    p = subprocess.run(shlex.split(cmd), shell=False, input=data, capture_output=True, timeout=60,
                       env={**env, **env_extra})
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode("utf-8", "replace")[:200])
    return p.stdout.decode("utf-8", "replace").strip()


async def _transcribe(data: bytes, mime: str):
    if TRANSCRIBER is not None:
        r = TRANSCRIBER(data, mime)
        return await r if asyncio.iscoroutine(r) else r
    cmd = os.environ.get("VELKRYN_TRANSCRIBE_CMD")
    if cmd:
        return await asyncio.get_running_loop().run_in_executor(None, _run_cmd, cmd, data, {"VELKRYN_MIME": mime})
    return None


async def _translate(text: str, lang: str):
    if TRANSLATOR is not None:
        r = TRANSLATOR(text, lang)
        return await r if asyncio.iscoroutine(r) else r
    cmd = os.environ.get("VELKRYN_TRANSLATE_CMD")
    if cmd:
        return await asyncio.get_running_loop().run_in_executor(
            None, _run_cmd, cmd, text.encode(), {"VELKRYN_TO_LANG": lang})
    return None


# --------------------------------------------------------------------------
# chat-history import parsing
# --------------------------------------------------------------------------

_LINE_RE = re.compile(
    r"^‎?\[?(\d{1,4})[./-](\d{1,2})[./-](\d{1,4}),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([AaPp]\.?[Mm]\.?)?\]?"
    r"\s*(?:[-–—]\s*)?(.*)$")
_GROUP_TITLE_RE = re.compile(r"created group [“\"«](.+?)[”\"»]")


def parse_history(text: str):
    """WhatsApp-style export -> (messages [{date, sender, text}], senders in order, group title | None).
    Lines that do not start with a date continue the previous message; system lines (no 'Name: ') are skipped
    (only used to find the group title).  Times are taken as UTC."""
    raw = []
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _LINE_RE.match(line)
        if m:
            raw.append((m, [m.group(8)]))
        elif raw:
            raw[-1][1].append(line)
    if not raw:
        return [], [], None
    year_first = any(int(m.group(1)) > 31 for m, _ in raw)
    first_gt12 = any(12 < int(m.group(1)) <= 31 for m, _ in raw)
    second_gt12 = any(int(m.group(2)) > 12 for m, _ in raw)
    mdy = (not year_first) and (not first_gt12) and second_gt12
    msgs, senders, title = [], [], None
    for m, body in raw:
        a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year_first:
            y, mo, d = a, b, c
        else:
            y = c
            d, mo = (b, a) if mdy else (a, b)
        if y < 100:
            y += 2000
        hh, mi, ss = int(m.group(4)), int(m.group(5)), int(m.group(6) or 0)
        ap = (m.group(7) or "").lower().replace(".", "")
        if ap == "pm" and hh < 12:
            hh += 12
        elif ap == "am" and hh == 12:
            hh = 0
        try:
            ts = calendar.timegm((y, mo, d, hh, mi, ss, 0, 0, 0))
            time.gmtime(ts)
        except (ValueError, OverflowError, OSError):
            continue
        content = "\n".join(body)
        if ": " in content.split("\n", 1)[0]:
            sender, _, msg = content.partition(": ")
            sender = sender.strip()
            if not sender or len(sender) > 80:
                continue
            if sender not in senders:
                senders.append(sender)
            msgs.append({"date": ts, "sender": sender, "text": msg.strip("‎\n ")})
        else:
            tm = _GROUP_TITLE_RE.search(content)
            if tm and title is None:
                title = tm.group(1)
    return msgs, senders, title


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    current_user = helpers.current_user
    resolve_peer = helpers.resolve_input_peer
    add = pilt.on_message

    def need_user(client):
        me = current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def peer_or_err(me, peer):
        r = resolve_peer(peer, me)
        if r is None:
            return None, None, err(400, "PEER_ID_INVALID")
        kind, target = r
        if kind == "chat" and (target.get("monoforum_of") or not db.is_chat_member(target["id"], me["id"])):
            return None, None, err(400, "PEER_ID_INVALID")
        return kind, target, None

    def bot_or_err(me, inp):
        r = helpers.resolve_input_user(inp, me)
        if not _is_bot(r):
            return None, err(400, "BOT_INVALID")
        return r, None

    def input_peer_dict(me, kind, target) -> dict:
        if kind == "user":
            if target["id"] == me["id"]:
                return {"_": "inputPeerSelf"}
            return {"_": "inputPeerUser", "user_id": target["id"], "access_hash": ah_mod.user(target["id"], me["id"])}
        if target["kind"] in mx.CHANNEL_KINDS:
            return {"_": "inputPeerChannel", "channel_id": target["id"], "access_hash": ah_mod.channel(target["id"], me["id"])}
        return {"_": "inputPeerChat", "chat_id": target["id"]}

    def sent_to_updates(me, kind, target, res, rid):
        """sendMessage / sendMedia result -> full Updates (updateShortSentMessage is expanded)."""
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if getattr(res, "_", "") != "updateShortSentMessage":
            return res
        row = db.get_message(res.id)
        ups = [TL.from_dict({"_": "updateMessageID", "id": res.id, "random_id": rid}),
               TL.from_dict({"_": "updateNewMessage", "message": _H.row_to_tl_message(row, me["id"]),
                             "pts": res.pts, "pts_count": 1})]
        uids = {me["id"], target["id"]} if kind == "user" else {me["id"]}
        return TL.from_dict(_H.build_updates(ups, _H.users_tl_for_ids(uids, me), [], _now()))

    # ================= pinned saved dialogs =================

    def saved_peer_id(me, dp):
        """InputDialogPeer -> user id usable as a saved-dialog peer."""
        if getattr(dp, "_", "") != "inputDialogPeer":
            return None
        r = resolve_peer(dp.peer, me)
        if r is None or r[0] != "user":
            return None
        return r[1]["id"]

    def pinned_saved(uid):
        return [r[0] for r in _q("SELECT peer_id FROM saved_dialog_pins WHERE user_id=? ORDER BY pos", (uid,)).fetchall()]

    def last_saved_message(me_id, peer_id):
        """Top message of a saved dialog.  Messages saved from elsewhere are not attributed to their source on this
        server, so only the account's own notes dialog (peer == self) has history."""
        if peer_id != me_id:
            return None
        r = _q("SELECT * FROM messages WHERE from_user_id=? AND to_user_id=? AND to_chat_id IS NULL "
               "ORDER BY id DESC LIMIT 1", (me_id, me_id)).fetchone()
        return dict(r) if r else None

    async def push_saved_pins(client, me):
        order = [{"_": "dialogPeer", "peer": {"_": "peerUser", "user_id": p}} for p in pinned_saved(me["id"])]
        try:
            await mm._push_me(client, me, [TL.from_dict({"_": "updatePinnedSavedDialogs", "order": order or None})])
        except Exception:
            logger.exception("updatePinnedSavedDialogs")

    @add("messages.getPinnedSavedDialogs")
    async def get_pinned_saved_dialogs(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        dialogs, rows, uids = [], [], {me["id"]}
        for pid in pinned_saved(me["id"]):
            row = last_saved_message(me["id"], pid)
            if row is None or not mx.can_see(me, row):
                continue
            rows.append(row)
            uids.add(pid)
            dialogs.append(TL.from_dict({"_": "savedDialog", "pinned": True,
                                         "peer": {"_": "peerUser", "user_id": pid}, "top_message": row["id"]}))
        return {"_": "messages.savedDialogs", "dialogs": dialogs,
                "messages": [_H.row_to_tl_message(r, me["id"]) for r in rows], "chats": [],
                "users": _H.users_tl_for_ids(uids, me)}

    @add("messages.toggleSavedDialogPin")
    async def toggle_saved_dialog_pin(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        pid = saved_peer_id(me, request.obj.peer)
        if pid is None:
            return err(400, "PEER_ID_INVALID")
        cur = pinned_saved(me["id"])
        if g(request.obj, "pinned", False):
            if pid in cur:
                return _ok()
            if len(cur) >= MAX_PINNED_SAVED:
                return err(400, "PINNED_DIALOGS_TOO_MUCH")
            _exec("INSERT INTO saved_dialog_pins (user_id, peer_id, pos) VALUES (?,?,?)", (me["id"], pid, len(cur)))
        else:
            _exec("DELETE FROM saved_dialog_pins WHERE user_id=? AND peer_id=?", (me["id"], pid))
            for i, p in enumerate(pinned_saved(me["id"])):
                _exec("UPDATE saved_dialog_pins SET pos=? WHERE user_id=? AND peer_id=?", (i, me["id"], p))
        await push_saved_pins(client, me)
        return _ok()

    @add("messages.reorderPinnedSavedDialogs")
    async def reorder_pinned_saved_dialogs(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        order = []
        for dp in request.obj.order or []:
            pid = saved_peer_id(me, dp)
            if pid is None:
                return err(400, "PEER_ID_INVALID")
            if pid not in order:
                order.append(pid)
        cur = pinned_saved(me["id"])
        if any(p not in cur for p in order):
            return err(400, "PEER_ID_INVALID")
        if not g(request.obj, "force", False):
            order += [p for p in cur if p not in order]
        _exec("DELETE FROM saved_dialog_pins WHERE user_id=?", (me["id"],))
        for i, p in enumerate(order):
            _exec("INSERT INTO saved_dialog_pins (user_id, peer_id, pos) VALUES (?,?,?)", (me["id"], p, i))
        await push_saved_pins(client, me)
        return _ok()

    # ================= startBot =================

    @add("messages.startBot")
    async def start_bot(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        param = o.start_param or ""
        if not START_PARAM_RE.match(param):
            return err(400, "START_PARAM_INVALID")
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        if kind == "user":
            if target["id"] != bot["id"]:
                return err(400, "PEER_ID_INVALID")
            cmd = "/start"
        else:                                     # /startgroup: the bot has to be in the group already
            if not param:
                return err(400, "START_PARAM_EMPTY")
            if not db.is_chat_member(target["id"], bot["id"]):
                return err(400, "USER_NOT_PARTICIPANT")
            cmd = "/start@" + (bot.get("username") or "")
        text = cmd + (" " + param if param else "")
        req = _make_req("messages.sendMessage", peer=input_peer_dict(me, kind, target), message=text,
                        random_id=o.random_id, entities=[{"_": "messageEntityBotCommand", "offset": 0, "length": len(cmd)}])
        res = await pilt.handlers["messages.sendMessage"][0](client, SimpleNamespace(obj=req, message_id=1, seq_no=0), session_id)
        return sent_to_updates(me, kind, target, res, o.random_id)

    # ================= callback queries =================

    def chat_instance(kind, target) -> int:
        h = hashlib.sha256(f"{kind}:{target['id']}".encode()).digest()
        return int.from_bytes(h[:8], "big", signed=True)

    @add("messages.getBotCallbackAnswer")
    async def get_bot_callback_answer(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        row = db.get_message(o.msg_id)
        if not mx._row_in_peer(me, kind, target, row) or not mx.can_see(me, row):
            return err(400, "MESSAGE_ID_INVALID")
        import velkryn.methods.messages.messages_final as msf
        bot, inline_id, game_short = msf.callback_target(row)
        is_game = bool(g(o, "game", False))
        if is_game and not game_short:
            return err(400, "BOT_GAMES_DISABLED")
        data = bytes(g(o, "data", b"") or b"")
        if len(data) > MAX_CB_DATA:
            return err(400, "DATA_INVALID")
        if not _is_bot(bot) or bot["id"] == me["id"] or not _has_sessions(bot["id"]):
            return err(400, "BOT_RESPONSE_TIMEOUT")
        ck = (bot["id"], me["id"], kind, target["id"], o.msg_id, data, is_game)
        hit = _CB_CACHE.get(ck)
        if hit and hit[0] > time.time():
            return dict(hit[1])
        qid = _rid()
        fut = asyncio.get_running_loop().create_future()
        _CB_PENDING[qid] = {"bot": bot["id"], "user": me["id"], "fut": fut}
        peer = {"_": "peerUser", "user_id": me["id"]} if kind == "user" else mm._peer_dict(kind, target["id"])
        fields = {"query_id": qid, "user_id": me["id"], "chat_instance": chat_instance(kind, target),
                  "data": None if is_game else (data or None)}
        if is_game:
            fields["game_short_name"] = game_short
        if inline_id is not None:      # sent through the bot: the bot addresses it by inline message id
            fields.update({"_": "updateInlineBotCallbackQuery", "msg_id": inline_id})
        else:
            fields.update({"_": "updateBotCallbackQuery", "peer": peer, "msg_id": o.msg_id})
        upd = TL.from_dict(fields)
        try:
            await _push_to(bot["id"], me, [upd])
            ans = await wait_external(fut, BOT_TIMEOUT)
        except asyncio.TimeoutError:
            return err(400, "BOT_RESPONSE_TIMEOUT")
        finally:
            _CB_PENDING.pop(qid, None)
        out = {"_": "messages.botCallbackAnswer", "alert": ans["alert"], "has_url": bool(ans["url"]),
               "native_ui": False, "cache_time": ans["cache_time"]}
        if ans["message"] is not None:
            out["message"] = ans["message"]
        if ans["url"]:
            out["url"] = ans["url"]
        if ans["cache_time"] > 0:
            _CB_CACHE[ck] = (time.time() + ans["cache_time"], out)
        return out

    @add("messages.setBotCallbackAnswer")
    async def set_bot_callback_answer(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        if not me.get("bot"):
            return err(400, "BOT_INVALID")
        p = _CB_PENDING.get(o.query_id)
        if p is None or p["bot"] != me["id"] or p["fut"].done():
            return err(400, "QUERY_ID_INVALID")
        msg = g(o, "message", None)
        if msg is not None and len(msg) > 200:
            return err(400, "MESSAGE_TOO_LONG")
        url = g(o, "url", None)
        if url is not None and not re.match(r"^(https?://|tg://|t\.me/)", url):
            return err(400, "URL_INVALID")
        p["fut"].set_result({"alert": bool(g(o, "alert", False)), "message": msg, "url": url,
                             "cache_time": max(0, min(o.cache_time or 0, 86400))})
        return _ok()

    # ================= inline queries =================

    def bot_results_tl(me, bot, row):
        out = {"_": "messages.botResults", "gallery": bool(row["gallery"]), "query_id": row["query_id"],
               "results": [_result_tl(_dec(s)) for s in json.loads(row["results"])], "cache_time": row["cache_time"],
               "users": _H.users_tl_for_ids({bot["id"], me["id"]}, me)}
        if row["next_offset"]:
            out["next_offset"] = row["next_offset"]
        if row["switch_pm"]:
            t, p = json.loads(row["switch_pm"])
            out["switch_pm"] = TL.from_dict({"_": "inlineBotSwitchPM", "text": t, "start_param": p})
        if row["switch_web"]:
            t, u = json.loads(row["switch_web"])
            out["switch_webview"] = TL.from_dict({"_": "inlineBotWebView", "text": t, "url": u})
        return out

    @add("messages.getInlineBotResults")
    async def get_inline_bot_results(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        query, offset = o.query or "", o.offset or ""
        if len(offset) > 64:
            return err(400, "OFFSET_INVALID")
        if len(query) > 512:
            return err(400, "QUERY_TOO_LONG")
        kind = target = None
        if getattr(o.peer, "_", "") != "inputPeerEmpty":
            kind, target, e = peer_or_err(me, o.peer)
            if e:
                return e
        row = _q("SELECT * FROM inline_queries WHERE bot_id=? AND query=? AND offset=? AND answered=1 "
                 "AND (private=0 OR user_id=?) AND cache_time>0 AND created+cache_time>? ORDER BY created DESC LIMIT 1",
                 (bot["id"], query, offset, me["id"], _now())).fetchone()
        if row is None:
            if not _has_sessions(bot["id"]):
                return err(400, "BOT_RESPONSE_TIMEOUT")
            qid = _rid()
            _exec("INSERT INTO inline_queries (query_id, bot_id, user_id, peer_kind, peer_id, query, offset, created) "
                  "VALUES (?,?,?,?,?,?,?,?)", (qid, bot["id"], me["id"], kind, target["id"] if target else None,
                                               query, offset, _now()))
            fut = asyncio.get_running_loop().create_future()
            _INLINE_WAIT[qid] = fut
            fields = {"_": "updateBotInlineQuery", "query_id": qid, "user_id": me["id"], "query": query, "offset": offset}
            pt = _peer_type_of(bot["id"], kind, target)
            if pt:
                fields["peer_type"] = {"_": pt}
            if getattr(g(o, "geo_point", None), "_", "") == "inputGeoPoint":
                fields["geo"] = _geo_tl(o.geo_point)
            try:
                await _push_to(bot["id"], me, [TL.from_dict(fields)])
                await wait_external(fut, BOT_TIMEOUT)
            except asyncio.TimeoutError:
                _exec("DELETE FROM inline_queries WHERE query_id=? AND answered=0", (qid,))
                return err(400, "BOT_RESPONSE_TIMEOUT")
            finally:
                _INLINE_WAIT.pop(qid, None)
            row = _q("SELECT * FROM inline_queries WHERE query_id=?", (qid,)).fetchone()
        return bot_results_tl(me, bot, dict(row))

    @add("messages.setInlineBotResults")
    async def set_inline_bot_results(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        if not me.get("bot"):
            return err(400, "BOT_INVALID")
        row = _q("SELECT * FROM inline_queries WHERE query_id=?", (o.query_id,)).fetchone()
        if row is None or row["bot_id"] != me["id"] or row["answered"]:
            return err(400, "QUERY_ID_INVALID")
        results = list(o.results or [])
        if len(results) > MAX_INLINE_RESULTS:
            return err(400, "RESULTS_TOO_MUCH")
        seen = set()
        for r in results:
            ec = _validate_result(r, me["id"])
            if ec:
                return err(400, ec)
            if r.id in seen:
                return err(400, "RESULT_ID_DUPLICATE")
            seen.add(r.id)
        spm = g(o, "switch_pm", None)
        if spm is not None and (not spm.text or len(spm.text) > 64 or not spm.start_param
                                or not START_PARAM_RE.match(spm.start_param)):
            return err(400, "START_PARAM_INVALID")
        sw = g(o, "switch_webview", None)
        if sw is not None and (not sw.text or not str(sw.url).startswith("https://")):
            return err(400, "URL_INVALID")
        nxt = g(o, "next_offset", None)
        if nxt is not None and len(nxt) > 64:
            return err(400, "NEXT_OFFSET_INVALID")
        _exec("UPDATE inline_queries SET answered=1, gallery=?, private=?, cache_time=?, next_offset=?, switch_pm=?, "
              "switch_web=?, results=? WHERE query_id=?",
              (1 if g(o, "gallery", False) else 0, 1 if g(o, "private", False) else 0, max(0, o.cache_time or 0), nxt,
               json.dumps([spm.text, spm.start_param]) if spm else None, json.dumps([sw.text, sw.url]) if sw else None,
               json.dumps([_enc(r) for r in results]), o.query_id))
        fut = _INLINE_WAIT.get(o.query_id)
        if fut is not None and not fut.done():
            fut.set_result(True)
        return _ok()

    def find_result(query_row, rid):
        for s in json.loads(query_row["results"]):
            r = _dec(s)
            if r.id == rid:
                return r
        return None

    def post_as_user(res, bot=None):
        """(method, fields) that posts a chosen inline result as the user, or (None, None)."""
        sm, t = res.send_message, res.send_message._
        if res._ == "inputBotInlineResultGame":
            if bot is None:
                return None, None
            return "messages.sendMedia", {"media": {"_": "inputMediaGame", "id": {
                "_": "inputGameShortName", "bot_id": {"_": "inputUser", "user_id": bot["id"],
                                                      "access_hash": ah_mod.user(bot["id"])},
                "short_name": res.short_name}}, "message": ""}
        ent = _plain(sm.entities) if g(sm, "entities", None) else None
        if t in ("inputBotInlineMessageText", "inputBotInlineMessageMediaWebPage"):
            text = sm.message
            if t == "inputBotInlineMessageMediaWebPage" and sm.url not in (text or ""):
                text, ent = ((text + "\n") if text else "") + sm.url, None
            return "messages.sendMessage", {"message": text, "entities": ent}
        if t == "inputBotInlineMessageMediaAuto":
            if res._ == "inputBotInlineResultPhoto":
                media = {"_": "inputMediaPhoto", "id": {"_": "inputPhoto", "id": res.photo.id,
                                                       "access_hash": res.photo.access_hash, "file_reference": b""}}
            elif res._ == "inputBotInlineResultDocument":
                media = {"_": "inputMediaDocument", "id": {"_": "inputDocument", "id": res.document.id,
                                                          "access_hash": res.document.access_hash, "file_reference": b""}}
            else:
                text = sm.message or g(res, "title", None) or g(res, "url", None) or ""
                return "messages.sendMessage", {"message": text, "entities": ent if sm.message else None}
            return "messages.sendMedia", {"media": media, "message": sm.message or "", "entities": ent}
        if t in ("inputBotInlineMessageWidget", "inputBotInlineMessageWidgetId"):
            import velkryn.methods.messages.layer233 as l233
            return "messages.sendMedia", {"media": l233.inline_as_media(sm), "message": sm.message or "", "entities": ent,
                                          **({"invert_media": True} if g(sm, "invert_media", False) else {})}
        if t == "inputBotInlineMessageMediaGeo":
            return "messages.sendMedia", {"media": {"_": "inputMediaGeoPoint", "geo_point": _d(sm.geo_point)}, "message": ""}
        if t == "inputBotInlineMessageMediaVenue":
            return "messages.sendMedia", {"media": {"_": "inputMediaVenue", "geo_point": _d(sm.geo_point), "title": sm.title,
                                                    "address": sm.address, "provider": sm.provider,
                                                    "venue_id": sm.venue_id, "venue_type": sm.venue_type}, "message": ""}
        if t == "inputBotInlineMessageMediaContact":
            return "messages.sendMedia", {"media": {"_": "inputMediaContact", "phone_number": sm.phone_number,
                                                    "first_name": sm.first_name, "last_name": sm.last_name,
                                                    "vcard": sm.vcard}, "message": ""}
        return None, None

    @add("messages.sendInlineBotResult")
    async def send_inline_bot_result(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        q = _q("SELECT * FROM inline_queries WHERE query_id=?", (o.query_id,)).fetchone()
        if q is None or not q["answered"] or q["user_id"] != me["id"]:
            return err(400, "QUERY_ID_EMPTY")
        res = find_result(q, o.id)
        if res is None:
            return err(400, "RESULT_ID_INVALID")
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        method, fields = post_as_user(res, db.get_user(q["bot_id"]))
        if method is None:
            return err(400, "RESULT_TYPE_INVALID")
        extra = {k: True for k in ("silent", "background", "clear_draft") if g(o, k, False)}
        for k in ("reply_to", "schedule_date", "send_as", "quick_reply_shortcut"):
            if g(o, k, None) is not None:
                extra[k] = _d(getattr(o, k))
        req = _make_req(method, peer=input_peer_dict(me, kind, target), random_id=o.random_id, **fields, **extra)
        import velkryn.methods.messages.messages_final as msf
        smsg = res.send_message
        mk = msf.normalize_markup(smsg.reply_markup) if g(smsg, "reply_markup", None) is not None else None
        with msf.pending(me["id"], o.random_id, markup=mk, via_bot=q["bot_id"],
                         allow_game=res._ == "inputBotInlineResultGame"):
            out = await pilt.handlers[method][0](client, SimpleNamespace(obj=req, message_id=1, seq_no=0), session_id)
        if getattr(TL.from_dict(out) if isinstance(out, dict) else out, "_", "") == "rpc_error":
            return out
        try:   # the bot learns which result was chosen
            send = {"_": "updateBotInlineSend", "user_id": me["id"], "query": q["query"], "id": o.id}
            mid = msf.inline_msg_id_from_result(out)
            if mid is not None:
                send["msg_id"] = mid
            await _push_to(q["bot_id"], me, [TL.from_dict(send)])
        except Exception:
            logger.exception("updateBotInlineSend")
        return sent_to_updates(me, kind, target, out, o.random_id)

    # ================= prepared inline messages =================

    @add("messages.savePreparedInlineMessage")
    async def save_prepared_inline_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        if not me.get("bot"):
            return err(400, "BOT_INVALID")
        r = helpers.resolve_input_user(o.user_id, me)
        if r is None or r.get("bot") or r.get("deleted"):
            return err(400, "USER_ID_INVALID")
        ec = _validate_result(o.result, me["id"])
        if ec:
            return err(400, ec)
        pid = secrets.token_urlsafe(12)
        exp = _now() + PREPARED_TTL
        _exec("INSERT INTO prepared_inline (id, bot_id, user_id, result, peer_types, expires) VALUES (?,?,?,?,?,?)",
              (pid, me["id"], r["id"], _enc(o.result), json.dumps([t._ for t in (g(o, "peer_types", None) or [])]), exp))
        return {"_": "messages.botPreparedInlineMessage", "id": pid, "expire_date": exp}

    @add("messages.getPreparedInlineMessage")
    async def get_prepared_inline_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        bot, e = bot_or_err(me, request.obj.bot)
        if e:
            return e
        row = _q("SELECT * FROM prepared_inline WHERE id=? AND bot_id=? AND user_id=? AND expires>?",
                 (request.obj.id, bot["id"], me["id"], _now())).fetchone()
        if row is None:
            return err(400, "MESSAGE_ID_INVALID")
        res = _dec(row["result"])
        qid = _rid()   # lets the client post it with messages.sendInlineBotResult
        _exec("INSERT INTO inline_queries (query_id, bot_id, user_id, query, answered, cache_time, results, created) "
              "VALUES (?,?,?,?,1,0,?,?)", (qid, bot["id"], me["id"], "", json.dumps([_enc(res)]), _now()))
        return {"_": "messages.preparedInlineMessage", "query_id": qid, "result": _result_tl(res),
                "peer_types": [TL.from_dict({"_": t}) for t in json.loads(row["peer_types"])], "cache_time": 0,
                "users": _H.users_tl_for_ids({bot["id"], me["id"]}, me)}

    # ================= attach menu / web views =================

    def web_app(bot_id):
        r = _q("SELECT * FROM web_apps WHERE bot_id=?", (bot_id,)).fetchone()
        return dict(r) if r else None

    def attach_bot_tl(me, bot, wa):
        en = _q("SELECT 1 FROM attach_menu_enabled WHERE user_id=? AND bot_id=?", (me["id"], bot["id"])).fetchone()
        return TL.from_dict({
            "_": "attachMenuBot", "inactive": en is None, "has_settings": False,
            "request_write_access": bool(wa["request_write"]), "show_in_attach_menu": bool(wa["attach_menu"]),
            "show_in_side_menu": False, "side_menu_disclaimer_needed": False, "bot_id": bot["id"],
            "short_name": wa["short_name"], "icons": [],
            "peer_types": [TL.from_dict({"_": f"attachMenuPeerType{n}"}) for n in
                           ("SameBotPM", "BotPM", "PM", "Chat", "Broadcast")]})

    @add("messages.getAttachMenuBot")
    async def get_attach_menu_bot(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        bot, e = bot_or_err(me, request.obj.bot)
        if e:
            return e
        wa = web_app(bot["id"])
        if wa is None or not wa["attach_menu"]:
            return err(400, "BOT_INVALID")
        return {"_": "attachMenuBotsBot", "bot": attach_bot_tl(me, bot, wa),
                "users": _H.users_tl_for_ids({bot["id"], me["id"]}, me)}

    @add("messages.toggleBotInAttachMenu")
    async def toggle_bot_in_attach_menu(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        wa = web_app(bot["id"])
        if wa is None or not wa["attach_menu"]:
            return err(400, "BOT_INVALID")
        if _bool(o.enabled):
            _exec("INSERT OR REPLACE INTO attach_menu_enabled (user_id, bot_id, write_allowed, date) VALUES (?,?,?,?)",
                  (me["id"], bot["id"], 1 if g(o, "write_allowed", False) else 0, _now()))
        else:
            _exec("DELETE FROM attach_menu_enabled WHERE user_id=? AND bot_id=?", (me["id"], bot["id"]))
        try:
            await mm._push_me(client, me, [TL.from_dict({"_": "updateAttachMenuBots"})])
        except Exception:
            logger.exception("updateAttachMenuBots")
        return _ok()

    def init_data(bot, me, query_id=None, start_param=None) -> str:
        """Signed Telegram.WebApp.initData (HMAC-SHA256 keyed with the bot token)."""
        user = {"id": me["id"], "first_name": me.get("first_name") or "", "last_name": me.get("last_name") or "",
                "language_code": "en", "allows_write_to_pm": True}
        if me.get("username"):
            user["username"] = me["username"]
        fields = {"auth_date": str(_now()), "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False)}
        if query_id:
            fields["query_id"] = f"AAH{query_id}"
        if start_param:
            fields["start_param"] = start_param
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.new(b"WebAppData", (bot.get("bot_token") or "").encode(), hashlib.sha256).digest()
        fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return "&".join(f"{k}={quote(v, safe='')}" for k, v in fields.items())

    def web_url(base, bot, me, platform, theme, query_id=None, start_param=None) -> str:
        frag = {"tgWebAppData": init_data(bot, me, query_id, start_param), "tgWebAppVersion": "9.1",
                "tgWebAppPlatform": platform or "web"}
        if theme is not None and g(theme, "data", None):
            frag["tgWebAppThemeParams"] = theme.data
        if start_param:
            frag["tgWebAppStartParam"] = start_param
        return base.split("#", 1)[0] + "#" + "&".join(f"{k}={quote(v, safe='')}" for k, v in frag.items())

    def check_url(url):
        return bool(url) and len(url) <= 2048 and re.match(r"^https://[^\s/]+", url) is not None

    def web_view_target(bot, o):
        url = g(o, "url", None)
        if url is None:
            wa = web_app(bot["id"])
            if wa is None:
                return None, err(400, "BOT_INVALID")
            url = wa["url"]
        if not check_url(url):
            return None, err(400, "URL_INVALID")
        start = g(o, "start_param", None)
        if start is not None and not START_PARAM_RE.match(start):
            return None, err(400, "START_PARAM_INVALID")
        return url, None

    @add("messages.requestSimpleWebView")
    async def request_simple_web_view(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        url, e = web_view_target(bot, o)
        if e:
            return e
        return {"_": "webViewResultUrl", "fullsize": not g(o, "compact", False),
                "fullscreen": bool(g(o, "fullscreen", False)),
                "url": web_url(url, bot, me, o.platform, g(o, "theme_params", None), None, g(o, "start_param", None))}

    @add("messages.requestWebView")
    async def request_web_view(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        url, e = web_view_target(bot, o)
        if e:
            return e
        qid = _rid()
        _exec("INSERT INTO web_view_sessions (query_id, user_id, bot_id, peer_kind, peer_id, expires) VALUES (?,?,?,?,?,?)",
              (qid, me["id"], bot["id"], kind, target["id"], _now() + WEBVIEW_TTL))
        return {"_": "webViewResultUrl", "query_id": qid, "fullsize": not g(o, "compact", False),
                "fullscreen": bool(g(o, "fullscreen", False)),
                "url": web_url(url, bot, me, o.platform, g(o, "theme_params", None), qid, g(o, "start_param", None))}

    @add("messages.prolongWebView")
    async def prolong_web_view(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        bot, e = bot_or_err(me, o.bot)
        if e:
            return e
        kind, target, e = peer_or_err(me, o.peer)
        if e:
            return e
        row = _q("SELECT 1 FROM web_view_sessions WHERE query_id=? AND user_id=? AND bot_id=? AND peer_kind=? "
                 "AND peer_id=? AND expires>?", (o.query_id, me["id"], bot["id"], kind, target["id"], _now())).fetchone()
        if row is None:
            return err(400, "QUERY_ID_INVALID")
        _exec("UPDATE web_view_sessions SET expires=? WHERE query_id=?", (_now() + WEBVIEW_TTL, o.query_id))
        return _ok()

    # ================= transcription / translation =================

    def message_in_peer(me, peer, msg_id):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, e
        row = db.get_message(msg_id)
        if not mx._row_in_peer(me, kind, target, row) or not mx.can_see(me, row):
            return None, err(400, "MSG_ID_INVALID")
        return row, None

    @add("messages.transcribeAudio")
    async def transcribe_audio(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        row, e = message_in_peer(me, request.obj.peer, request.obj.msg_id)
        if e:
            return e
        if row.get("media_kind") not in ("voice", "round") or not row.get("media"):
            return err(400, "MSG_ID_INVALID")
        cached = _q("SELECT * FROM transcriptions WHERE msg_id=?", (row["id"],)).fetchone()
        if cached:
            return {"_": "messages.transcribedAudio", "transcription_id": cached["transcription_id"], "text": cached["text"]}
        mid = json.loads(row["media"]).get("id")
        blob = _q("SELECT data, mime_type FROM media_files WHERE id=?", (mid,)).fetchone()
        if blob is None:
            return err(400, "MSG_ID_INVALID")
        try:
            text = await _transcribe(bytes(blob["data"]), blob["mime_type"] or "audio/ogg")
        except Exception:
            logger.exception("transcribe")
            return err(500, "TRANSCRIPTION_FAILED")
        if text is None:
            return err(500, "TRANSCRIPTION_UNAVAILABLE")
        tid = _rid()
        _exec("INSERT OR REPLACE INTO transcriptions (msg_id, transcription_id, text, date) VALUES (?,?,?,?)",
              (row["id"], tid, text, _now()))
        return {"_": "messages.transcribedAudio", "transcription_id": tid, "text": text}

    @add("messages.rateTranscribedAudio")
    async def rate_transcribed_audio(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        row, e = message_in_peer(me, o.peer, o.msg_id)
        if e:
            return e
        if _q("SELECT 1 FROM transcriptions WHERE msg_id=? AND transcription_id=?",
              (row["id"], o.transcription_id)).fetchone() is None:
            return err(400, "TRANSCRIPTION_ID_INVALID")
        _exec("INSERT OR REPLACE INTO transcription_ratings (user_id, transcription_id, good, date) VALUES (?,?,?,?)",
              (me["id"], o.transcription_id, 1 if _bool(o.good) else 0, _now()))
        return _ok()

    @add("messages.translateText")
    async def translate_text(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        lang = o.to_lang or ""
        if not LANG_RE.match(lang):
            return err(400, "TO_LANG_INVALID")
        tone_name = g(o, "tone", None)
        if tone_name:
            import velkryn.methods.messages.textai as textai
            if not textai.tone_supported(tone_name):
                return err(400, "TONE_INVALID")
        texts = []
        if g(o, "peer", None) is not None and g(o, "id", None):
            if len(o.id) > MAX_TRANSLATE_ITEMS:
                return err(400, "MSG_ID_INVALID")
            for mid in o.id:
                row, e = message_in_peer(me, o.peer, mid)
                if e:
                    return e
                texts.append(row["text"] or "")
        elif g(o, "text", None):
            if len(o.text) > MAX_TRANSLATE_ITEMS:
                return err(400, "INPUT_TEXT_TOO_LONG")
            texts = [t.text for t in o.text]
        if not texts or any(not t.strip() for t in texts):
            return err(400, "INPUT_TEXT_EMPTY")
        if any(len(t) > MAX_TRANSLATE_LEN for t in texts):
            return err(400, "INPUT_TEXT_TOO_LONG")
        out = []
        for t in texts:
            try:
                r = await _translate(t, lang)
            except Exception:
                logger.exception("translate")
                return err(500, "TRANSLATION_FAILED")
            if r is None:
                return err(400, "TRANSLATION_UNAVAILABLE")
            if tone_name:
                r = await textai.apply_tone(r, tone_name)
            out.append(TL.from_dict({"_": "textWithEntities", "text": r, "entities": []}))
        return {"_": "messages.translateResult", "result": out}

    # ================= chat-history import =================

    def import_peer(me, peer):
        kind, target, e = peer_or_err(me, peer)
        if e:
            return None, None, e
        if kind == "user":
            if target["id"] == me["id"] or target.get("bot") or target.get("deleted"):
                return None, None, err(400, "PEER_ID_INVALID")
        else:
            if not mm._is_admin(target, me["id"]):
                return None, None, err(403, "CHAT_ADMIN_REQUIRED")
        return kind, target, None

    def _import_done_update(me, kind, target):
        action = TL.from_dict({"_": "sendMessageHistoryImportAction", "progress": 100})
        if kind == "user":
            upd = {"_": "updateUserTyping", "flags": 0, "user_id": target["id"], "action": action}
        else:
            from_id = TL.from_dict({"_": "peerUser", "user_id": me["id"]})
            if mx._is_channel(kind, target):
                upd = {"_": "updateChannelUserTyping", "flags": 0, "channel_id": target["id"],
                       "from_id": from_id, "action": action}
            else:
                upd = {"_": "updateChatUserTyping", "chat_id": target["id"], "from_id": from_id, "action": action}
        return TL.from_dict({"_": "updateShort", "update": TL.from_dict(upd), "date": _now()})

    @add("messages.checkHistoryImport")
    async def check_history_import(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        head = request.obj.import_head or ""
        if len(head) > 100_000:
            return err(400, "IMPORT_FILE_INVALID")
        msgs, senders, title = parse_history(head)
        if not msgs:
            return err(400, "IMPORT_FILE_INVALID")
        if len(senders) > 2 or title:
            out = {"_": "messages.historyImportParsed", "group": True}
            if title:
                out["title"] = title
            return out
        return {"_": "messages.historyImportParsed", "pm": True}

    @add("messages.checkHistoryImportPeer")
    async def check_history_import_peer(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        kind, target, e = import_peer(me, request.obj.peer)
        if e:
            return e
        name = (target.get("first_name") or "").strip() if kind == "user" else target.get("title", "")
        return {"_": "messages.checkedHistoryImportPeer",
                "confirm_text": f"Import messages into {name}? The original dates will be kept."}

    @add("messages.initHistoryImport")
    async def init_history_import(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = import_peer(me, o.peer)
        if e:
            return e
        if o.media_count is None or not 0 <= o.media_count <= 10000:
            return err(400, "IMPORT_FILE_INVALID")
        data = db.assemble_file(o.file.id) if getattr(o, "file", None) is not None else b""
        if not data or len(data) > MAX_IMPORT_BYTES:
            return err(400, "IMPORT_FILE_INVALID")
        text = data.decode("utf-8-sig", "replace")
        msgs, _, _ = parse_history(text)
        if not msgs or len(msgs) > MAX_IMPORT_MESSAGES:
            return err(400, "IMPORT_FILE_INVALID")
        iid = _rid()
        _exec("INSERT INTO history_imports (id, user_id, peer_kind, peer_id, text, media_count, created) VALUES (?,?,?,?,?,?,?)",
              (iid, me["id"], kind, target["id"], text, o.media_count, _now()))
        return {"_": "messages.historyImport", "id": iid}

    def get_import(me, kind, target, iid):
        r = _q("SELECT * FROM history_imports WHERE id=? AND user_id=? AND peer_kind=? AND peer_id=? AND started=0",
               (iid, me["id"], kind, target["id"])).fetchone()
        return dict(r) if r else None

    @add("messages.uploadImportedMedia")
    async def upload_imported_media(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = import_peer(me, o.peer)
        if e:
            return e
        imp = get_import(me, kind, target, o.import_id)
        if imp is None:
            return err(400, "IMPORT_ID_INVALID")
        name = (o.file_name or "").strip()
        if not name or len(name) > 255:
            return err(400, "IMPORT_FILE_INVALID")
        if getattr(o.media, "_", "") not in ("inputMediaUploadedPhoto", "inputMediaUploadedDocument"):
            return err(400, "MEDIA_INVALID")
        n = _q("SELECT COUNT(*) FROM history_import_media WHERE import_id=? AND file_name!=?", (imp["id"], name)).fetchone()[0]
        if n >= imp["media_count"]:
            return err(400, "IMPORT_FILE_INVALID")
        mdict, mkind, er = helpers.resolve_input_media(o.media, me)
        if er is not None:
            return er
        _exec("INSERT OR REPLACE INTO history_import_media (import_id, file_name, media, media_kind) VALUES (?,?,?,?)",
              (imp["id"], name, json.dumps(mdict), mkind))
        return _H.build_message_media_tl({"media": json.dumps(mdict), "media_kind": mkind})

    @add("messages.startHistoryImport")
    async def start_history_import(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        kind, target, e = import_peer(me, o.peer)
        if e:
            return e
        imp = get_import(me, kind, target, o.import_id)
        if imp is None:
            return err(400, "IMPORT_ID_INVALID")
        if _exec("UPDATE history_imports SET started=1 WHERE id=? AND started=0", (imp["id"],)).rowcount == 0:
            return err(400, "IMPORT_ID_INVALID")
        msgs, _, _ = parse_history(imp["text"])
        files = {r["file_name"]: (json.loads(r["media"]), r["media_kind"]) for r in
                 _q("SELECT * FROM history_import_media WHERE import_id=?", (imp["id"],)).fetchall()}
        now = _now()
        rows = []
        # imported messages are posted by the importer with "Name: " in front (no per-author fwd headers here);
        # the original date is kept
        for m in sorted(msgs, key=lambda x: x["date"]):
            text, media, mkind = m["text"], None, None
            for fname, (md, mk) in files.items():
                if fname in text:
                    media, mkind = md, mk
                    text = re.sub(r"[<(‎]*(?:attached:|file attached)[>)]*", "", text.replace(fname, "")).strip()
                    break
            if not text and media is None:
                continue
            body = f"{m['sender']}: {text}" if text else f"{m['sender']}:"
            if kind == "user":
                r = db.send_message(me["id"], target["id"], body, media=media, media_kind=mkind)
            else:
                r = db.send_chat_message(me["id"], target["id"], body, media=media, media_kind=mkind)
            _exec("UPDATE messages SET date=? WHERE id=?", (min(max(m["date"], 1), now), r["id"]))
            rows.append(db.get_message(r["id"]))
        _exec("DELETE FROM history_imports WHERE id=?", (imp["id"],))
        _exec("DELETE FROM history_import_media WHERE import_id=?", (imp["id"],))
        for i in range(0, len(rows), IMPORT_CHUNK):
            try:
                env = await mx._sync(client, me, kind, target,
                                     [mx._new_msg_update(me, kind, target, r) for r in rows[i:i + IMPORT_CHUNK]])
                # _sync pushes to every OTHER connection; the requesting one only ever
                # gets what the RPC returns, and startHistoryImport returns just `true`.
                # So the importer's own client never saw the messages - deliver them here.
                await client.send(TL.from_dict(env), session_id)
            except Exception:
                logger.exception("history import sync")
        # Real Telegram reports import progress as a "typing" action
        # (sendMessageHistoryImportAction, 0..100) and clients keep the dialog in the
        # "Uploading..." state until they see progress=100. We import synchronously, so
        # finish immediately. Sent to all the importer's sessions, the requester included.
        try:
            await _PILT.push_to_users({me["id"]}, _import_done_update(me, kind, target))
        except Exception:
            logger.exception("history import progress")
        return _ok()

    # ================= misc =================

    @add("messages.searchCustomEmoji")
    async def search_custom_emoji(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        emo = (request.obj.emoticon or "").strip()
        ids = []
        if emo and len(emo) <= 64:
            like = "%" + emo.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            ids = [r[0] for r in _q(
                "SELECT i.document_id FROM sticker_set_items i JOIN sticker_sets s ON s.id=i.set_id "
                "WHERE s.kind='emojis' AND (i.emoji=? OR LOWER(i.keywords) LIKE ? ESCAPE '\\') "
                "ORDER BY s.id, i.position LIMIT 200", (emo, like)).fetchall()]
        h = _tg_hash(ids)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "emojiListNotModified"}
        return {"_": "emojiList", "hash": h, "document_id": ids}

    @add("messages.reportSponsoredMessage")
    async def report_sponsored_message(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        rid = bytes(o.random_id or b"")
        if not rid or len(rid) > 64:
            return err(400, "RANDOM_ID_INVALID")
        # sponsored messages are never served here: just record the report
        _exec("INSERT INTO sponsored_reports (user_id, random_id, option, date) VALUES (?,?,?,?)",
              (me["id"], rid, bytes(o.option or b""), _now()))
        return {"_": "channels.sponsoredMessageReportResultReported"}

    @add("messages.getDhConfig")
    async def get_dh_config(client, request, session_id):
        me, e = need_user(client)
        if e:
            return e
        o = request.obj
        n = o.random_length or 0
        if not 0 <= n <= 1024:
            return err(400, "RANDOM_LENGTH_INVALID")
        rnd = secrets.token_bytes(n)
        if o.version == DH_VERSION:
            return {"_": "messages.dhConfigNotModified", "random": rnd}
        return {"_": "messages.dhConfig", "g": DH_G, "p": CURRENT_DH_PRIME.to_bytes(256, "big"),
                "version": DH_VERSION, "random": rnd}

    global EXPORT
    EXPORT = SimpleNamespace(post_as_user=post_as_user, input_peer_dict=input_peer_dict,
                             sent_to_updates=sent_to_updates, web_url=web_url, check_url=check_url)

    # getAttachMenuBots: lists the bots the user enabled
    chain = pilt.handlers.get("messages.getAttachMenuBots")
    if chain:
        async def get_attach_menu_bots(client, request, session_id):
            me, e = need_user(client)
            if e:
                return e
            bots, users = [], {me["id"]}
            for r in _q("SELECT bot_id FROM attach_menu_enabled WHERE user_id=? ORDER BY date", (me["id"],)).fetchall():
                bot, wa = db.get_user(r[0]), web_app(r[0])
                if bot and wa and wa["attach_menu"]:
                    bots.append(attach_bot_tl(me, bot, wa))
                    users.add(bot["id"])
            h = _tg_hash([b.bot_id for b in bots])
            if request.obj.hash and request.obj.hash == h:
                return {"_": "attachMenuBotsNotModified"}
            return {"_": "attachMenuBots", "hash": h, "bots": bots, "users": _H.users_tl_for_ids(users, me)}
        chain[0] = get_attach_menu_bots
