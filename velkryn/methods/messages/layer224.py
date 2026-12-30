"""Methods that first appear in TL layer 224 (the poll ones live in polls.py).

  messages.reportReadMetrics                       stored per (user, peer, message, view), newest 5000 per user; reportMusicListen -> music_listens
  messages.getUnreadPollVotes / readPollVotes      in polls.py (table poll_unread_votes)
  messages.composeMessageWithAI                    NO model here: returns the text unchanged (no diff). Plug a real
                                                   one in with ``AI_COMPOSER = callable(obj) -> (text_tl, diff_tl|None)``
  bots.checkUsername                               same rules as account.checkUsername
  bots.createBot / exportBotToken                  managed bots: the caller becomes the owner of a new bot; the token
                                                   can be exported/revoked by the owner or by the manager bot
  bots.requestWebViewButton / getRequestedWebViewButton
                                                   a manager bot prepares a peer-request button for a Mini App
                                                   (kept in memory for 10 minutes)

composeMessageWithAI / tone                       textai.py: rule-based proofread / emojify / tone (formal, casual, friendly, short) +
                                                   translation + a DiffInsert/Replace/Delete diff; a real model plugs in through
                                                   VELKRYN_COMPOSE_CMD or textai.COMPOSER
Stories music, live photos, poll media, unread poll votes, "option added" service message, Mini App
sendBotRequestedPeer without msg_id: implemented in __main__.py / polls.py / messages_final.py.
"""
from __future__ import annotations

import secrets
import time

import velkryn.db as db
from velkryn.tl import TL
import velkryn.methods.messages.textai as textai

AI_COMPOSER = None  # optional override: callable(request) -> (result TextWithEntities, diff TextWithEntities | None)
MAX_COMPOSE_LEN = 4096
_BUTTONS: dict[str, tuple[float, int, int, object]] = {}  # req_id -> (expires, bot_id, user_id, button)
_BUTTON_TTL = 600


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def register(pilt, helpers) -> None:
    on = pilt.on_message
    cu = helpers.current_user

    def need(client):
        me = cu(client)
        return me, (None if me else helpers.AUTH_KEY_UNREGISTERED)

    db.get_conn().execute("CREATE TABLE IF NOT EXISTS read_metrics (user_id INTEGER NOT NULL, peer TEXT, msg_id INTEGER, "
                          "data TEXT, date INTEGER NOT NULL)")
    db.get_conn().commit()

    @on("messages.reportReadMetrics")
    async def report_read_metrics(client, request, session_id):
        """Per-message reading metrics (time in view, how much of the message was visible, ...). Kept per
        (user, peer, message, view) - a repeated report for the same view replaces the old numbers - and the
        newest 5000 rows per user are retained."""
        me, e = need(client)
        if e:
            return e
        import json
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None:
            return _err(400, "PEER_ID_INVALID")
        metrics = list(getattr(o, "metrics", None) or [])
        if not metrics:
            return _err(400, "METRICS_EMPTY")
        if len(metrics) > 100:
            return _err(400, "METRICS_TOO_MUCH")
        peer_key = f"{r[0]}:{r[1]['id']}"
        now = int(time.time())
        rows = []
        for m in metrics:
            vals = {k: int(getattr(m, k, 0) or 0) for k in (
                "time_in_view_ms", "active_time_in_view_ms", "height_to_viewport_ratio_permille",
                "seen_range_ratio_permille")}
            mid = int(getattr(m, "msg_id", 0) or 0)
            vid = int(getattr(m, "view_id", 0) or 0)
            if mid <= 0 or mid > 2**31 - 1 or not (0 <= vid < 2**62) or any(v < 0 or v > 2**31 - 1 for v in vals.values()) \
                    or vals["seen_range_ratio_permille"] > 1000:
                return _err(400, "METRICS_INVALID")
            rows.append((mid, int(getattr(m, "view_id", 0) or 0), vals))
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"rm:{me['id']}", 120, 60):
            return _err(420, "FLOOD_WAIT_30")
        c = db.get_conn()
        for mid, view_id, vals in rows:
            data = json.dumps({"view_id": view_id, **vals})
            c.execute("DELETE FROM read_metrics WHERE user_id=? AND peer=? AND msg_id=? AND data LIKE ?",
                      (me["id"], peer_key, mid, f'{{"view_id": {view_id},%'))
            c.execute("INSERT INTO read_metrics (user_id, peer, msg_id, data, date) VALUES (?,?,?,?,?)",
                      (me["id"], peer_key, mid, data, now))
        c.execute("DELETE FROM read_metrics WHERE user_id=? AND rowid NOT IN (SELECT rowid FROM read_metrics WHERE user_id=? "
                  "ORDER BY rowid DESC LIMIT 5000)", (me["id"], me["id"]))
        c.commit()
        return {"_": "boolTrue"}

    db.get_conn().execute("CREATE TABLE IF NOT EXISTS music_listens (user_id INTEGER NOT NULL, doc_id INTEGER NOT NULL, "
                          "seconds INTEGER NOT NULL DEFAULT 0, listens INTEGER NOT NULL DEFAULT 0, last_date INTEGER, "
                          "PRIMARY KEY (user_id, doc_id))")
    db.get_conn().commit()

    @on("messages.reportMusicListen")
    async def report_music_listen(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        info = db.get_media_file(o.id.id) if getattr(o.id, "id", None) else None
        import velkryn.access_hash as _ah
        if info is None or info["kind"] != "document" or not _ah.check(_ah.DOCUMENT, info["id"], getattr(o.id, "access_hash", 0), me["id"]):
            return _err(400, "DOCUMENT_INVALID")
        secs = max(0, min(int(o.listened_duration or 0), 86400))
        db.get_conn().execute(
            "INSERT INTO music_listens (user_id, doc_id, seconds, listens, last_date) VALUES (?,?,?,1,?) "
            "ON CONFLICT(user_id, doc_id) DO UPDATE SET seconds = seconds + ?, listens = listens + 1, last_date = ?",
            (me["id"], info["id"], secs, int(time.time()), secs, int(time.time())))
        db.get_conn().commit()
        return {"_": "boolTrue"}

    @on("messages.composeMessageWithAI")
    async def compose_with_ai(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        src = getattr(o.text, "text", "") or ""
        if not src.strip():
            return _err(400, "INPUT_TEXT_EMPTY")
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"ai:{me['id']}", 30, 60):
            return _err(420, "FLOOD_WAIT_30")
        if len(src) > MAX_COMPOSE_LEN:
            return _err(400, "INPUT_TEXT_TOO_LONG")
        proof = bool(getattr(o, "proofread", False))
        emoji = bool(getattr(o, "emojify", False))
        lang = getattr(o, "translate_to_lang", None) or None
        tone = getattr(o, "change_tone", None) or None  # layer 224: string
        if tone is None and getattr(o, "tone", None) is not None:  # layer 225: InputAiComposeTone
            import velkryn.methods.messages.layer225 as l225
            tone, terr = l225.tone_name_for_input(o.tone)
            if terr:
                return _err(400, terr)
        if not (proof or emoji or lang or tone):
            return _err(400, "INPUT_TEXT_EMPTY")
        import velkryn.methods.messages.messages_extra as mse
        if lang and not mse.LANG_RE.match(lang):
            return _err(400, "TO_LANG_INVALID")
        if tone and not textai.tone_supported(tone) and not (
                getattr(o, "tone", None) is not None and o.tone._ != "inputAiComposeToneDefault"):
            return _err(400, "TONE_INVALID")  # (a custom 225 tone is handed to the external engine as-is)
        if AI_COMPOSER is not None:  # legacy hook: callable(obj) -> (text_tl, diff_tl | None)
            text, diff = AI_COMPOSER(o)
            return {"_": "messages.composedMessageWithAI", "result_text": text, "diff_text": diff}
        try:
            out = await textai.compose(src, proof=proof, emoji=emoji, lang=lang, change_tone=tone)
        except RuntimeError:
            return _err(400, "TRANSLATION_UNAVAILABLE")
        except Exception:
            return _err(500, "COMPOSE_FAILED")
        result = TL.from_dict({"_": "textWithEntities", "text": out, "entities": []})
        diff = None
        if out != src:
            dt, dents = textai.diff_entities(src, out)
            diff = TL.from_dict({"_": "textWithEntities", "text": dt,
                                 "entities": [TL.from_dict(x) for x in dents]})
        return {"_": "messages.composedMessageWithAI", "result_text": result, "diff_text": diff}

    @on("bots.checkUsername")
    async def check_username(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        u = request.obj.username
        bad = helpers.username_format_error(u)
        if bad:
            return bad
        if db.username_taken(u) or db.chat_username_taken(u):
            return _err(400, "USERNAME_OCCUPIED")
        return {"_": "boolTrue"}

    def _manager_ok(bot_id: int, caller: dict) -> bool:
        import velkryn.methods.bots.bots as bots_mod
        owner = bots_mod.get_bot_owner(bot_id)
        return owner == caller["id"] or (caller.get("bot") and owner is not None and _manager_of(bot_id) == caller["id"])

    def _manager_of(bot_id: int):
        r = db.get_conn().execute("SELECT manager_id FROM managed_bots WHERE bot_id=?", (bot_id,)).fetchone()
        return r[0] if r else None

    db.get_conn().execute("CREATE TABLE IF NOT EXISTS managed_bots (bot_id INTEGER PRIMARY KEY, manager_id INTEGER NOT NULL)")
    db.get_conn().commit()

    @on("bots.createBot")
    async def create_bot(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        if me.get("bot"):
            return _err(400, "USER_BOT_INVALID")
        mgr = helpers.resolve_input_user(o.manager_id, me)
        if mgr is None or not mgr.get("bot"):
            return _err(400, "BOT_INVALID")
        name = (o.name or "").strip()
        if not name or len(name) > 64:
            return _err(400, "BOT_NAME_INVALID")
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"mkbot:{me['id']}", 10, 3600):
            return _err(420, "FLOOD_WAIT_3600")
        try:
            too_many = db.get_conn().execute("SELECT COUNT(*) FROM bot_owners WHERE owner_id=?", (me["id"],)).fetchone()[0] >= 20
        except Exception:
            too_many = False
        if too_many:
            return _err(400, "BOTS_TOO_MUCH")
        bad = helpers.username_format_error(o.username)
        if bad:
            return bad
        if db.username_taken(o.username) or db.chat_username_taken(o.username):
            return _err(400, "USERNAME_OCCUPIED")
        import velkryn.methods.db.auth_db as auth_db
        try:
            bot, _tok = auth_db.create_bot(name, o.username, owner_id=me["id"])
        except ValueError:
            return _err(400, "USERNAME_OCCUPIED")
        db.get_conn().execute("INSERT OR REPLACE INTO managed_bots (bot_id, manager_id) VALUES (?, ?)", (bot["id"], mgr["id"]))
        db.get_conn().commit()
        return helpers.to_tl_user(bot, viewer_id=me["id"])

    @on("bots.exportBotToken")
    async def export_bot_token(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        bot = helpers.resolve_input_user(request.obj.bot, me)
        if bot is None or not bot.get("bot") or not _manager_ok(bot["id"], me):
            return _err(400, "BOT_INVALID")
        if request.obj.revoke:
            import velkryn.methods.db.auth_db as auth_db
            token = auth_db.revoke_bot_token(bot["id"])
        else:
            token = db.get_user(bot["id"])["bot_token"]
        return {"_": "bots.exportedBotToken", "token": token}

    @on("bots.requestWebViewButton")
    async def request_web_view_button(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not me.get("bot"):
            return _err(400, "BOT_INVALID")
        user = helpers.resolve_input_user(request.obj.user_id, me)
        if user is None:
            return _err(400, "USER_ID_INVALID")
        now = time.time()
        for k in [k for k, v in _BUTTONS.items() if v[0] < now]:
            del _BUTTONS[k]
        if sum(1 for v in _BUTTONS.values() if v[1] == me["id"]) >= 200 or len(_BUTTONS) > 50000:
            return _err(420, "FLOOD_WAIT_60")
        rid = secrets.token_urlsafe(12)
        _BUTTONS[rid] = (now + _BUTTON_TTL, me["id"], user["id"], request.obj.button)
        return {"_": "bots.requestedButton", "webapp_req_id": rid}

    @on("bots.getRequestedWebViewButton")
    async def get_requested_web_view_button(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        item = _BUTTONS.get(request.obj.webapp_req_id)
        if item is None or item[0] < time.time() or item[2] != me["id"]:
            return _err(400, "WEBAPP_REQ_ID_INVALID")
        return item[3]
