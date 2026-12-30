"""TL layer 233 (schema: tools/resources/layer233.tl, delta over 232; full official schema: api_layer_233.tl).

Changed (base):
  channels.toggleForum(sidebar)       new id; stores forum tabs / sidebar layout (chats.forum_tabs / forum_sidebar), shown in channel.forum_tabs / forum_sidebar
  channel.forum_sidebar, user.bot_forum_sidebar   new optional flags (same constructor id)
  updates.getDifference               same id, nothing to do

New - all REAL (no stubs):
  Bot widgets (a small HTML mini-app inside a message):
    inputMediaWidget / inputMediaWidgetId  -> media_kind "widget" (messages.sendMedia / sendMultiMedia / inline results posted as the user);
        messageMediaWidget carries the HTML as `payload`, size, public_data(+hash), chat_data, widget_id (shared widgets), is_copy, can_query.
        A *shared* widget is stored once (table widgets); every message that shows it is a copy (inputMediaWidgetId + its own chat_data).
    inputBotInlineMessageWidget / WidgetId, botInlineMessageWidget   inline results that post a widget.
    messages.getBotWidgetQueryAnswer / setBotWidgetQueryAnswer   the widget asks its bot (data / sign data / sent transaction, optionally with the
        user's wallet card): the bot gets updateBotWidgetQuery / updateInlineBotWidgetQuery / updateBotWidgetCopyQuery and answers.
    messages.editMessageWidgetData / editInlineBotMessageWidgetData   the bot changes public_data / chat_data of one message -> updateMessageWidgetData.
    messages.editWidgetData / getWidgetPublicData   public data shared by all copies of a widget (hash + refresh period).
  messages.transcribeAudioFile / getTranscriptionLangs, updateTranscribedAudioFile   speech-to-text of an uploaded file (same pluggable engine
        as messages.transcribeAudio); a slow engine answers `pending` first and the text arrives as updateTranscribedAudioFile.
  updateEditForumTopic   pushed to the members of a forum after messages.editForumTopic.
Env: VELKRYN_WIDGET_MAX_HTML (bytes, 262144), VELKRYN_WIDGET_PERIOD (public data refresh seconds, 300), VELKRYN_TRANSCRIBE_LANGS (comma list).
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import secrets
import time
from types import SimpleNamespace

import velkryn.db as db
from velkryn.tl import TL
from velkryn.utils.lane import wait_external

MAX_HTML = int(os.environ.get("VELKRYN_WIDGET_MAX_HTML", "262144"))
MAX_DATA = 65536            # public_data / chat_data / query result
MAX_QUERY = 4096
DEF_PERIOD = int(os.environ.get("VELKRYN_WIDGET_PERIOD", "300"))
MAX_AUDIO = 20 * 1024 * 1024
MAX_SHARED_PER_BOT = int(os.environ.get("VELKRYN_WIDGET_MAX_SHARED", "1000"))
MAX_PENDING_QUERIES = 20     # simultaneous unanswered widget queries per user
MAX_TRANSCRIPTIONS = 4       # simultaneous transcription jobs per process
LANGS = [x for x in os.environ.get("VELKRYN_TRANSCRIBE_LANGS", "en,ru,es,de,fr,it,pt,uk,tr,ar,zh,ja,ko,hi,nl,pl").split(",") if x]
PENDING_AFTER = 5.0         # seconds before a transcription is answered as `pending`

VIA_BOT: contextvars.ContextVar = contextvars.ContextVar("velkryn_widget_via_bot", default=None)
_TRANSCRIBING = [0]
_WQ: dict[int, dict] = {}   # query_id -> {"bot", "user", "fut"}


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _g(o, k, d=None):
    v = o.get(k, d) if isinstance(o, dict) else getattr(o, k, d)
    return d if v is None else v


def _hash(data: str | None) -> int:
    return int.from_bytes(hashlib.sha256((data or "").encode()).digest()[:8], "big", signed=True)


def _rid() -> int:
    return secrets.randbits(62) | 1


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS widgets (id INTEGER PRIMARY KEY, owner_id INTEGER NOT NULL, html TEXT NOT NULL, width INTEGER NOT NULL,
            height INTEGER NOT NULL, allow_queries INTEGER NOT NULL DEFAULT 0, shared INTEGER NOT NULL DEFAULT 0, public_data TEXT,
            period INTEGER NOT NULL DEFAULT 300, created INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_widgets_owner ON widgets(owner_id);
    """)
    for alt in ("ALTER TABLE chats ADD COLUMN forum_tabs INTEGER NOT NULL DEFAULT 0", "ALTER TABLE chats ADD COLUMN forum_sidebar INTEGER NOT NULL DEFAULT 0"):
        try:
            conn.execute(alt)
        except Exception:
            pass
    conn.commit()


def widget_row(wid):
    r = db.get_conn().execute("SELECT * FROM widgets WHERE id=?", (wid,)).fetchone()
    return dict(r) if r else None


def _ok_text(s, limit=MAX_DATA):
    return s is None or (isinstance(s, str) and len(s.encode()) <= limit)


def create_widget(owner_id, o):
    """New widgets row; returns its id or None when the bot hit its shared-widget quota.
    A private widget with identical content is reused (a bot re-sending the same HTML must not grow the table)."""
    conn = db.get_conn()
    shared = int(bool(_g(o, "shared_widget", False)))
    if shared:
        if conn.execute("SELECT COUNT(*) FROM widgets WHERE owner_id=? AND shared=1", (owner_id,)).fetchone()[0] >= MAX_SHARED_PER_BOT:
            return None
    else:
        r = conn.execute("SELECT id FROM widgets WHERE owner_id=? AND shared=0 AND width=? AND height=? AND allow_queries=? AND html=? LIMIT 1",
                         (owner_id, o.width, o.height, int(bool(_g(o, "allow_queries", False))), o.html)).fetchone()
        if r:
            return r[0]
    cur = conn.execute("INSERT INTO widgets (id, owner_id, html, width, height, allow_queries, shared, public_data, period, created) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (_rid(), owner_id, o.html, o.width, o.height, int(bool(_g(o, "allow_queries", False))), int(bool(_g(o, "shared_widget", False))),
                        _g(o, "public_data", None), DEF_PERIOD, int(time.time())))
    conn.commit()
    return conn.execute("SELECT id FROM widgets WHERE rowid=?", (cur.lastrowid,)).fetchone()[0]


def resolve_media(media, me):
    """inputMediaWidget / inputMediaWidgetId -> (media dict, 'widget', None) | (None, None, rpc_error)."""
    via = VIA_BOT.get()
    if not me.get("bot") and via is None:
        return None, None, _err(400, "WIDGET_FORBIDDEN")
    owner = me["id"] if me.get("bot") else via
    t = media._
    if t == "inputMediaWidget":
        if not isinstance(media.html, str) or not media.html or len(media.html.encode()) > MAX_HTML:
            return None, None, _err(400, "WIDGET_HTML_INVALID")
        if not (1 <= int(media.width) <= 4096 and 1 <= int(media.height) <= 4096):
            return None, None, _err(400, "WIDGET_SIZE_INVALID")
        if not _ok_text(_g(media, "public_data")) or not _ok_text(_g(media, "chat_data")):
            return None, None, _err(400, "WIDGET_DATA_INVALID")
        wid = create_widget(owner, media)
        if wid is None:
            return None, None, _err(400, "WIDGET_LIMIT_EXCEEDED")
        md = {"t": "widget", "wid": wid, "copy": False}
        if not _g(media, "shared_widget", False) and _g(media, "public_data", None) is not None:
            md["public_data"] = media.public_data      # a private widget keeps its data on the message
        if _g(media, "chat_data", None) is not None:
            md["chat_data"] = media.chat_data
        return md, "widget", None
    w = widget_row(media.widget_id)
    if w is None or not w["shared"] or w["owner_id"] != owner:     # only the owning bot (or the user posting its inline result) may use the id
        return None, None, _err(400, "WIDGET_ID_INVALID")
    if not _ok_text(_g(media, "chat_data")):
        return None, None, _err(400, "WIDGET_DATA_INVALID")
    md = {"t": "widget", "wid": w["id"], "copy": True}
    if _g(media, "chat_data", None) is not None:
        md["chat_data"] = media.chat_data
    return md, "widget", None


def effective_public(media: dict, w: dict):
    return media["public_data"] if media.get("public_data") is not None else w.get("public_data")


def media_tl(media, row, viewer_id):
    if media.get("t") != "widget":
        return None
    w = widget_row(media.get("wid"))
    if w is None:
        return TL.from_dict({"_": "messageMediaUnsupported"})
    d = {"_": "messageMediaWidget", "is_copy": bool(media.get("copy")), "can_query": bool(w["allow_queries"]),
         "background_query": bool(w["allow_queries"] and w["shared"]), "width": w["width"], "height": w["height"],
         "payload": w["html"].encode()}
    pub = effective_public(media, w)
    if pub is not None:
        d["public_data"], d["public_data_hash"] = pub, _hash(pub)
    if media.get("chat_data") is not None:
        d["chat_data"] = media["chat_data"]
    if w["shared"]:
        d["widget_id"] = w["id"]
    return TL.from_dict(d)


def inline_message_tl(m, mse):
    """inputBotInlineMessageWidget / WidgetId -> botInlineMessageWidget (what clients see in messages.botResults)."""
    base = {"_": "botInlineMessageWidget", "invert_media": bool(_g(m, "invert_media", False)), "message": m.message,
            **mse._entities(m), **mse._markup(_g(m, "reply_markup"))}
    if m._ == "inputBotInlineMessageWidget":
        base.update({"width": m.width, "height": m.height, "payload": m.html.encode()})
        pub = _g(m, "public_data")
    else:
        w = widget_row(m.widget_id) or {}
        base.update({"width": w.get("width", 0), "height": w.get("height", 0), "payload": (w.get("html") or "").encode(), "widget_id": m.widget_id})
        pub = w.get("public_data")
    if pub is not None:
        base.update({"public_data": pub, "public_data_hash": _hash(pub)})
    if _g(m, "chat_data") is not None:
        base["chat_data"] = m.chat_data
    return TL.from_dict(base)


def validate_inline(m, bot_id):
    """Error string or None for an inputBotInlineMessageWidget / WidgetId a bot offers as an inline result."""
    if m._ == "inputBotInlineMessageWidget":
        if not isinstance(m.html, str) or not m.html or len(m.html.encode()) > MAX_HTML:
            return "WIDGET_HTML_INVALID"
        if not (1 <= int(m.width) <= 4096 and 1 <= int(m.height) <= 4096):
            return "WIDGET_SIZE_INVALID"
    else:
        w = widget_row(m.widget_id)
        if w is None or not w["shared"] or w["owner_id"] != bot_id:
            return "WIDGET_ID_INVALID"
    if not _ok_text(_g(m, "public_data")) or not _ok_text(_g(m, "chat_data")):
        return "WIDGET_DATA_INVALID"
    return None


def inline_as_media(m):
    """The inputMedia* (as dict) that posts an inline widget result."""
    if m._ == "inputBotInlineMessageWidget":
        out = {"_": "inputMediaWidget", "allow_queries": bool(_g(m, "allow_queries", False)), "shared_widget": bool(_g(m, "shared_widget", False)),
               "width": m.width, "height": m.height, "html": m.html}
        for k in ("public_data", "chat_data"):
            if _g(m, k) is not None:
                out[k] = getattr(m, k)
        return out
    out = {"_": "inputMediaWidgetId", "widget_id": m.widget_id}
    if _g(m, "chat_data") is not None:
        out["chat_data"] = m.chat_data
    return out


def register(pilt, helpers) -> None:
    import velkryn.methods.messages.messages_extra as mse
    import velkryn.methods.messages.messages_final as msf
    import velkryn.methods.messages.messages_ext as mx
    import velkryn.methods.messages.layer232 as l232
    on, cu = pilt.on_message, helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    init_tables(db.get_conn())
    try:
        helpers.media_resolvers["inputMediaWidget"] = resolve_media
        helpers.media_resolvers["inputMediaWidgetId"] = resolve_media
        helpers.media_renderers.append(media_tl)
    except AttributeError:
        pass

    def need(client, bot=False):
        me = cu(client)
        if me is None:
            return None, unauth
        if bot and not me.get("bot"):
            return None, _err(400, "USER_BOT_REQUIRED")
        return me, None

    def widget_message(me, peer, msg_id):
        r = helpers.resolve_input_peer(peer, me)
        if r is None:
            return None, None, None, None, _err(400, "PEER_ID_INVALID")
        kind, target = r
        row = db.get_message(msg_id) if msg_id else None
        if not msf._visible_in_peer(me, kind, target, row) or row.get("media_kind") != "widget" or not row.get("media"):
            return None, None, None, None, _err(400, "MESSAGE_ID_INVALID")
        media = json.loads(row["media"])
        w = widget_row(media.get("wid"))
        if w is None:
            return None, None, None, None, _err(400, "WIDGET_ID_INVALID")
        return kind, target, row, (media, w), None

    # ------------------------------------------------------------------ widget queries
    @on("messages.getBotWidgetQueryAnswer")
    async def get_query_answer(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        kind, target, row, mw, e = widget_message(me, o.peer, o.msg_id)
        if e:
            return e
        media, w = mw
        data = o.data if isinstance(o.data, (bytes, bytearray)) else b""
        data = bytes(data)
        if len(data) > MAX_QUERY:
            return _err(400, "DATA_INVALID")
        if not w["allow_queries"]:
            return _err(400, "WIDGET_QUERY_FORBIDDEN")
        qt = o.query_type
        if qt._ not in ("widgetQueryTypeData", "widgetQueryTypeSignData", "widgetQueryTypeSentTransaction"):
            return _err(400, "QUERY_TYPE_INVALID")
        if qt._ == "widgetQueryTypeSignData" and not _ok_text(getattr(getattr(qt, "sign_data", None), "data", None), 8192):
            return _err(400, "DATA_INVALID")
        if sum(1 for p in _WQ.values() if p["user"] == me["id"]) >= MAX_PENDING_QUERIES:
            return _err(429, "FLOOD_WAIT_1")
        bot = db.get_user(w["owner_id"])
        if not mse._is_bot(bot) or bot["id"] == me["id"] or not mse._has_sessions(bot["id"]):
            return _err(400, "BOT_RESPONSE_TIMEOUT")
        qid = _rid()
        fut = asyncio.get_running_loop().create_future()
        _WQ[qid] = {"bot": bot["id"], "user": me["id"], "fut": fut}
        fields = {"query_id": qid, "query_type": qt, "user_id": me["id"], "data": data}
        with_wallet = qt._ == "widgetQueryTypeData" and bool(getattr(qt, "with_wallet", False))
        if with_wallet and l232.CARD_TL is not None:
            card = l232.CARD_TL(me["id"], me["id"])
            if card is not None:
                fields["wallet_card"] = card
        il = msf.inline_msg_id(row["id"])
        if w["shared"]:
            fields["widget_id"] = w["id"]
        if media.get("copy"):
            if not w["shared"]:
                _WQ.pop(qid, None)
                return _err(400, "WIDGET_ID_INVALID")
            fields.update({"_": "updateBotWidgetCopyQuery", "widget_id": w["id"]})
        else:
            chat_type = {"user": "private" if target["id"] != me["id"] else "sender"}.get(kind) or {"group": "group", "megagroup": "supergroup", "broadcast": "channel"}.get(target.get("kind"), "group")
            fields.update({"chat_instance": int.from_bytes(hashlib.sha256(f"{kind}:{target['id']}".encode()).digest()[:8], "big", signed=True),
                           "chat_type": chat_type})
            if il is not None:
                fields.update({"_": "updateInlineBotWidgetQuery", "inline_message_id": il})
            else:
                fields.update({"_": "updateBotWidgetQuery", "peer": {"_": "peerUser", "user_id": me["id"]} if kind == "user" else msf.mm._peer_dict(kind, target["id"]),
                               "msg_id": row["id"]})
        try:
            await mse._push_to(bot["id"], me, [TL.from_dict(fields)])
            ans = await wait_external(fut, mse.BOT_TIMEOUT)
        except asyncio.TimeoutError:
            return _err(400, "BOT_RESPONSE_TIMEOUT")
        finally:
            _WQ.pop(qid, None)
        out = {"_": "messages.botWidgetQueryAnswer"}
        if ans is not None:
            out["result"] = ans
        return out

    @on("messages.setBotWidgetQueryAnswer")
    async def set_query_answer(client, request, session_id):
        me, e = need(client, bot=True)
        if e:
            return e
        o = request.obj
        p = _WQ.get(o.query_id)
        if p is None or p["bot"] != me["id"] or p["fut"].done():
            return _err(400, "QUERY_ID_INVALID")
        res = _g(o, "result")
        if not _ok_text(res) or (res is not None and not isinstance(res, str)):
            return _err(400, "DATA_INVALID")
        p["fut"].set_result(res)
        return {"_": "boolTrue"}

    # ------------------------------------------------------------------ editing widget data
    def apply_edit(me, row, media, w, o):
        pub, chat = _g(o, "public_data"), _g(o, "chat_data")
        if pub is None and chat is None:
            return None, _err(400, "WIDGET_DATA_EMPTY")
        if not _ok_text(pub) or not _ok_text(chat):
            return None, _err(400, "WIDGET_DATA_INVALID")
        if w["owner_id"] != me["id"]:
            return None, _err(400, "WIDGET_FORBIDDEN")
        new = dict(media)
        if pub is not None:
            new["public_data"] = pub
        if chat is not None:
            new["chat_data"] = chat
        if new == media:
            return None, _err(400, "MESSAGE_NOT_MODIFIED")
        return new, None

    def data_update(row, new, w, viewer_id):
        pub = effective_public(new, w)
        d = {"_": "updateMessageWidgetData", "peer": mx_peer(row, viewer_id), "msg_id": row["id"], "pts": 0, "pts_count": 1}
        if pub is not None:
            d["public_data"], d["public_data_hash"] = pub, _hash(pub)
        if new.get("chat_data") is not None:
            d["chat_data"] = new["chat_data"]
        chat = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
        if chat is not None and chat["kind"] in mx.CHANNEL_KINDS:
            d["pts"] = db.bump_chat_pts(chat["id"])
        return TL.from_dict(d)

    def mx_peer(row, viewer_id):
        kind, target = msf._peer_for(row, viewer_id)
        return {"_": "peerUser", "user_id": target["id"]} if kind == "user" else msf.mm._peer_dict(kind, target["id"])

    async def store_and_push(me, row, new, w):
        row = db.edit_message_row(row["id"], row["text"] or "", json.loads(row["entities"]) if row.get("entities") else None, new, "widget", int(time.time()))
        owner = me
        return await msf._fanout(msf.mm._system_client(), owner, row, [data_update(row, new, w, owner["id"])])

    @on("messages.editMessageWidgetData")
    async def edit_message_widget_data(client, request, session_id):
        me, e = need(client, bot=True)
        if e:
            return e
        o = request.obj
        kind, target, row, mw, e = widget_message(me, o.peer, o.id)
        if e:
            return e
        new, e = apply_edit(me, row, mw[0], mw[1], o)
        if e:
            return e
        res = await store_and_push(me, row, new, mw[1])
        return TL.from_dict(res)

    @on("messages.editInlineBotMessageWidgetData")
    async def edit_inline_widget_data(client, request, session_id):
        me, e = need(client, bot=True)
        if e:
            return e
        o = request.obj
        row, il, e = msf._inline_target(me, o.id)
        if e:
            return e
        if row.get("media_kind") != "widget" or not row.get("media"):
            return _err(400, "MESSAGE_ID_INVALID")
        media = json.loads(row["media"])
        w = widget_row(media.get("wid"))
        if w is None:
            return _err(400, "WIDGET_ID_INVALID")
        new, e = apply_edit(me, row, media, w, o)
        if e:
            return e
        owner = db.get_user(il["owner_id"]) or db.get_user(row["from_user_id"])
        row = db.edit_message_row(row["id"], row["text"] or "", json.loads(row["entities"]) if row.get("entities") else None, new, "widget", int(time.time()))
        await msf._fanout(msf.mm._system_client(), owner, row, [data_update(row, new, w, owner["id"])])
        return {"_": "boolTrue"}

    @on("messages.editWidgetData")
    async def edit_widget_data(client, request, session_id):
        me, e = need(client, bot=True)
        if e:
            return e
        o = request.obj
        w = widget_row(o.widget_id)
        if w is None or w["owner_id"] != me["id"] or not w["shared"]:
            return _err(400, "WIDGET_ID_INVALID")
        if not _ok_text(o.public_data):
            return _err(400, "WIDGET_DATA_INVALID")
        period = max(1, min(int(_g(o, "cache_time", w["period"])), 86400))
        c = db.get_conn()
        c.execute("UPDATE widgets SET public_data=?, period=? WHERE id=?", (o.public_data, period, w["id"]))
        c.commit()
        return {"_": "boolTrue"}

    @on("messages.getWidgetPublicData")
    async def get_widget_public_data(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        kind, target, row, mw, e = widget_message(me, o.peer, o.msg_id)
        if e:
            return e
        media, w = mw
        pub = effective_public(media, w)
        if pub is None:
            return _err(400, "WIDGET_DATA_EMPTY")
        h = _hash(pub)
        if int(o.hash or 0) == h:
            return {"_": "messages.widgetPublicDataNotModified", "period": w["period"]}
        return {"_": "messages.widgetPublicData", "hash": h, "data": pub, "period": w["period"]}

    # ------------------------------------------------------------------ transcription of a file
    @on("messages.transcribeAudioFile")
    async def transcribe_audio_file(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        f = request.obj.file
        if getattr(f, "_", "") not in ("inputFile", "inputFileBig"):
            return _err(400, "FILE_INVALID")
        meta = db.get_conn().execute("SELECT owner_id FROM file_part_meta WHERE file_id=?", (f.id,)).fetchone()
        if meta is not None and meta["owner_id"] not in (None, 0, me["id"]):        # somebody else's upload
            return _err(400, "FILE_PARTS_INVALID")
        if _TRANSCRIBING[0] >= MAX_TRANSCRIPTIONS:
            return _err(429, "FLOOD_WAIT_5")
        data = db.assemble_file(f.id)
        if not data:
            return _err(400, "FILE_PARTS_INVALID")
        if len(data) > MAX_AUDIO:
            return _err(400, "FILE_TOO_BIG")
        name = (getattr(f, "name", "") or "").lower()
        mime = "audio/mpeg" if name.endswith(".mp3") else "audio/wav" if name.endswith(".wav") else "audio/mp4" if name.endswith((".m4a", ".mp4")) else "audio/ogg"
        if mse.TRANSCRIBER is None and not os.environ.get("VELKRYN_TRANSCRIBE_CMD"):
            return _err(500, "TRANSCRIPTION_UNAVAILABLE")
        tid = _rid()
        _TRANSCRIBING[0] += 1
        task = asyncio.ensure_future(mse._transcribe(data, mime))
        task.add_done_callback(lambda _t: _TRANSCRIBING.__setitem__(0, _TRANSCRIBING[0] - 1))
        done, _ = await asyncio.wait({task}, timeout=PENDING_AFTER)
        if task in done:
            try:
                text = task.result()
            except Exception:
                return _err(500, "TRANSCRIPTION_FAILED")
            if text is None:
                return _err(500, "TRANSCRIPTION_UNAVAILABLE")
            return {"_": "messages.transcribedAudio", "transcription_id": tid, "text": text}

        async def finish():
            try:
                text = await task
            except Exception:
                text = None
            upd = TL.from_dict({"_": "updateTranscribedAudioFile", "transcription_id": tid, "text": text or ""})
            await pilt.push_to_users({me["id"]}, TL.from_dict(helpers.build_updates([upd], [], [], int(time.time()))))
        asyncio.ensure_future(finish())
        return {"_": "messages.transcribedAudio", "pending": True, "transcription_id": tid, "text": ""}

    @on("messages.getTranscriptionLangs")
    async def get_transcription_langs(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        return {"_": "vector", "data": list(LANGS)}

    # ------------------------------------------------------------------ forums: toggleForum(tabs, sidebar), updateEditForumTopic
    chain = pilt.handlers.get("channels.toggleForum")
    if chain:
        orig_toggle = chain[0]

        async def toggle_forum(client, request, session_id):
            res = await orig_toggle(client, request, session_id)
            o = request.obj
            if getattr(res, "_", None) == "rpc_error" or (isinstance(res, dict) and res.get("_") == "rpc_error"):
                return res
            chat = helpers.resolve_input_channel(o.channel, cu(client)) if hasattr(helpers, "resolve_input_channel") else None
            if chat is not None:
                on_ = bool(getattr(o, "enabled", False))
                db.set_chat_flags(chat["id"], forum_tabs=int(on_ and bool(getattr(o, "tabs", False))), forum_sidebar=int(on_ and bool(getattr(o, "sidebar", False))))
            return res
        chain[0] = toggle_forum

    chain = pilt.handlers.get("messages.editForumTopic")
    if chain:
        orig_edit = chain[0]

        async def edit_forum_topic(client, request, session_id):
            res = await orig_edit(client, request, session_id)
            if getattr(res, "_", None) == "rpc_error" or (isinstance(res, dict) and res.get("_") == "rpc_error"):
                return res
            me, o = cu(client), request.obj
            r = helpers.resolve_input_peer(o.peer, me) if me else None
            if r is None:
                return res
            _kind, chat = r
            d = {"_": "updateEditForumTopic", "peer": {"_": "peerChannel", "channel_id": chat["id"]}, "topic_id": o.topic_id}
            if _g(o, "title") is not None:
                d["title"] = o.title.strip()
            if _g(o, "icon_emoji_id") is not None:
                d["icon_emoji_id"] = o.icon_emoji_id
            for k in ("closed", "hidden"):
                v = _g(o, k)
                if v is not None:
                    d[k] = bool(v) if not isinstance(v, dict) else v.get("_") == "boolTrue"
            ids = {p["user_id"] for p in db.get_chat_participants(chat["id"])}
            env = TL.from_dict(helpers.build_updates([TL.from_dict(d)], [], [], int(time.time())))
            await pilt.push_to_users(ids, env, exclude_client=client)
            return res
        chain[0] = edit_forum_topic

    # inline results posted as the user: allow the widget media for the bot that offered the result
    chain = pilt.handlers.get("messages.sendInlineBotResult")
    if chain:
        orig_send = chain[0]

        async def send_inline(client, request, session_id):
            tok = VIA_BOT.set(None)
            try:
                me = cu(client)
                q = db.get_conn().execute("SELECT bot_id FROM inline_queries WHERE query_id=? AND user_id=?", (request.obj.query_id, me["id"] if me else 0)).fetchone()
                VIA_BOT.set(q[0] if q else None)
                return await orig_send(client, request, session_id)
            finally:
                VIA_BOT.reset(tok)
        chain[0] = send_inline
