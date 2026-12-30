"""TL layer 228 (schema: tools/resources/layer228.tl, delta over 227; full official schema: api_layer_228.tl).

Changed (same handlers as before, adapted in tl/layers.py):
  account.toggleWebBrowserSettingsException   returns Updates (layers.adapt_result wraps the old Bool result)
  messages.searchGlobal                       +community (ignored: communities are stubs)
  messages.chatInviteJoinResultWebView        bot_id / webview:WebViewResult / users (layers._adapt_228)
  draftMessage.rich_message                   now the parsed RichMessage (layers._adapt_228)
  inputRichMessageHTML / Markdown             photos / documents / users -> files:InputRichFile (rich_message.parse_input)
  pageBlockOrderedList / pageListOrderedItem* +start / type / value / reversed, channel +linked_community_id,
  botCommand +ephemeral                       optional fields, passed through (layers.EXTRA_FIELDS)

Layer 229 (layer229.py + in-place here): ephemeral.sendMessage (+welcome / anchor / invert_media / noforwards, optional peer, rich message),
ephemeral.deleteMessage (optional peer), ephemeralMessage 229 fields, updateEphemeralBotCallbackQuery for 229 bots.

New - REAL (13 of 13):
  messages.getRichMessage / translateRichMessage / composeRichMessageWithAI   (rich messages by id, text nodes translated / proofread)
  ephemeral.sendMessage / deleteMessage / reportMessage   (table ephemeral_messages; updateNewEphemeralMessage /
                                                          updateDeleteEphemeralMessages pushed to the receiver)
communities.* (9 methods, methods/messages/communities.py) and ephemeral.getCallbackAnswer - all real, no stubs left.
"""
from __future__ import annotations

import time
import json
from velkryn.utils.lane import wait_external

import velkryn.methods.messages.rich_message as rich_mod
from velkryn.methods.auth import auth as auth_mod
import velkryn.methods.messages.communities as comm_mod
from velkryn.tl import TL


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _empty_updates():
    return {"_": "updates", "updates": [], "users": [], "chats": [], "date": int(time.time()), "seq": 0}


def _safe_markup(rm):
    """Bot-supplied reply markup of an ephemeral message: bounded + sanitized like every other bot markup."""
    import velkryn.methods.messages.messages_final as msf
    n = msf.normalize_markup(rm)
    return (n if n is not None else rm)._get_recursive_dict()


def _rich_of(inp):
    try:
        return rich_mod.input_to_rich_tl(inp)
    except Exception:
        return None


def register(pilt, helpers) -> None:
    cu = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message

    # ----------------------------- rich message (real) ----------------------------------
    import json
    import velkryn.db as db
    import velkryn.methods.messages.messages_extra as mse
    import velkryn.methods.messages.textai as textai

    def peer_row(me, peer, mid):
        """(row, chats, error) - message `mid` that really belongs to the dialog with `peer`."""
        r = helpers.resolve_input_peer(peer, me)
        if r is None: return None, [], _err(400, "PEER_ID_INVALID")
        kind, target = r
        row = db.get_message(int(mid))
        if row is None: return None, [], _err(400, "MESSAGE_ID_INVALID")
        if kind == "chat":
            ok = row.get("to_chat_id") == target["id"]
            chats = [TL.from_dict(helpers.to_tl_chat(target, me["id"]))]
        else:
            ids = {row.get("from_user_id"), row.get("to_user_id")}
            ok = not row.get("to_chat_id") and ids == {me["id"], target["id"]} or (
                not row.get("to_chat_id") and me["id"] == target["id"] and ids <= {me["id"]})
            chats = []
        if not ok or row.get("deleted"): return None, [], _err(400, "MESSAGE_ID_INVALID")
        return row, chats, None

    def to_rich_tl(d):
        d = dict(d)
        ids = d.pop("_photo_ids", None) or []
        doc_ids = d.pop("_doc_ids", None) or []
        d["photos"] = [x for x in (rich_mod._photo(i) for i in ids) if x is not None]
        d["documents"] = [x for x in (rich_mod._document(i) for i in doc_ids) if x is not None]
        return rich_mod.deep(d)

    async def map_text(node, fn):
        """Apply async fn(str) -> str to every textPlain leaf of a stored rich dict (in place)."""
        if isinstance(node, dict):
            if node.get("_") == "textPlain" and isinstance(node.get("text"), str) and node["text"].strip():
                node["text"] = await fn(node["text"])
            for v in list(node.values()): await map_text(v, fn)
        elif isinstance(node, list):
            for v in node: await map_text(v, fn)

    @on("messages.getRichMessage")
    async def get_rich_message(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        row, chats, e = peer_row(me, request.obj.peer, request.obj.id)
        if e: return e
        msg = helpers.row_to_tl_message(row, me["id"])
        uids = {me["id"], row.get("from_user_id"), row.get("to_user_id")} - {None}
        return {"_": "messages.messages", "messages": [msg], "topics": [], "chats": chats,
                "users": helpers.users_tl_for_ids(sorted(uids), me)}

    @on("messages.translateRichMessage")
    async def translate_rich_message(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        if not auth_mod.rate_hit(f"ai:{me['id']}", 30, 60): return _err(420, "FLOOD_WAIT_30")
        lang = o.to_lang or ""
        if not mse.LANG_RE.match(lang): return _err(400, "TO_LANG_INVALID")
        tone = getattr(o, "tone", None) or None
        if tone and not textai.tone_supported(tone): return _err(400, "TONE_INVALID")
        rich = []
        if getattr(o, "peer", None) is not None and getattr(o, "id", None):
            if len(o.id) > mse.MAX_TRANSLATE_ITEMS: return _err(400, "MSG_ID_INVALID")
            for mid in o.id:
                row, _c, e = peer_row(me, o.peer, mid)
                if e: return e
                d = rich_mod.get_rich(row["id"])
                if d is None:  # a plain message: translate its text as one paragraph
                    d = {"_": "richMessage", "blocks": [{"_": "pageBlockParagraph", "text": {"_": "textPlain", "text": row.get("text") or ""}}],
                         "photos": [], "documents": []}
                rich.append(d)
        elif getattr(o, "text", None):
            if len(o.text) > mse.MAX_TRANSLATE_ITEMS: return _err(400, "INPUT_TEXT_TOO_LONG")
            for t in o.text:
                try: rich.append(rich_mod.parse_input(t)[0])
                except rich_mod.RichError as ex: return _err(400, str(ex))
        if not rich: return _err(400, "INPUT_TEXT_EMPTY")
        async def tr(text):
            if len(text) > mse.MAX_TRANSLATE_LEN: raise ValueError("INPUT_TEXT_TOO_LONG")
            r = await mse._translate(text, lang)
            if r is None: raise RuntimeError("TRANSLATION_UNAVAILABLE")
            return await textai.apply_tone(r, tone) if tone else r
        try:
            for d in rich: await map_text(d, tr)
        except ValueError as ex: return _err(400, str(ex))
        except RuntimeError: return _err(400, "TRANSLATION_UNAVAILABLE")
        except Exception: return _err(500, "TRANSLATION_FAILED")
        return {"_": "messages.translatedRichMessage", "result": [to_rich_tl(d) for d in rich]}

    @on("messages.composeRichMessageWithAI")
    async def compose_rich_message(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        if not auth_mod.rate_hit(f"ai:{me['id']}", 30, 60): return _err(420, "FLOOD_WAIT_30")
        proof, emoji = bool(getattr(o, "proofread", False)), bool(getattr(o, "emojify", False))
        lang = getattr(o, "translate_to_lang", None) or None
        tone = None
        if getattr(o, "tone", None) is not None:
            import velkryn.methods.messages.layer225 as l225
            tone, terr = l225.tone_name_for_input(o.tone)
            if terr: return _err(400, terr)
        if not (proof or emoji or lang or tone): return _err(400, "INPUT_TEXT_EMPTY")
        if getattr(o, "text", None) is None: return _err(400, "INPUT_TEXT_EMPTY")  # layer 229: `text` is optional
        if lang and not mse.LANG_RE.match(lang): return _err(400, "TO_LANG_INVALID")
        try: d = rich_mod.parse_input(o.text)[0]
        except rich_mod.RichError as ex: return _err(400, str(ex))
        async def cp(text):
            return await textai.compose(text, proof=proof, emoji=emoji, lang=lang, change_tone=tone)
        try: await map_text(d, cp)
        except RuntimeError: return _err(400, "TRANSLATION_UNAVAILABLE")
        except Exception: return _err(500, "COMPOSE_FAILED")
        return {"_": "messages.composedRichMessageWithAI", "result": to_rich_tl(d)}

    # ----------------------------- communities (real: methods/messages/communities.py) ---------
    comm_mod.register(pilt, helpers)

    # ----------------------------- ephemeral messages --------------------------------
    # A bot sends a message that only ONE user (receiver_id) sees in a chat; it is kept in ephemeral_messages and is
    # never part of the history. Real: sendMessage / deleteMessage / reportMessage. getCallbackAnswer: bot callback round-trip.
    c = db.get_conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS ephemeral_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, peer TEXT NOT NULL, bot_id INTEGER NOT NULL, receiver_id INTEGER NOT NULL,
            text TEXT NOT NULL, entities TEXT, reply_markup TEXT, reply_to INTEGER, date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS ephemeral_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            option BLOB, message TEXT, date INTEGER NOT NULL);
    """)
    c.commit()
    # layer 229: welcome templates, anchors, noforwards, invert_media, rich messages
    for col, ddl in (("welcome", "INTEGER DEFAULT 0"), ("anchor_msg_id", "INTEGER"), ("noforwards", "INTEGER DEFAULT 0"),
                     ("invert_media", "INTEGER DEFAULT 0"), ("rich", "TEXT")):
        try:
            c.execute(f"ALTER TABLE ephemeral_messages ADD COLUMN {col} {ddl}")
        except Exception:
            pass
    c.commit()

    import base64

    def jdump(x):  # bytes (callback data, etc.) survive the JSON round-trip as {"__b": base64}
        return json.dumps(x, default=lambda b: {"__b": base64.b64encode(bytes(b)).decode()} if isinstance(b, (bytes, bytearray)) else str(b))

    def jload(s_):
        return json.loads(s_, object_hook=lambda d: base64.b64decode(d["__b"]) if set(d) == {"__b"} else d)

    def peer_key(kind, target, me_id):
        if kind == "chat": return f"c:{target['id']}"
        a, b = sorted((int(me_id), int(target["id"])))  # a private chat is the same dialog from both sides
        return f"p:{a}:{b}"

    def eph_tl(row, viewer_id, peer_obj):
        d = {"_": "ephemeralMessage", "out": viewer_id == row["bot_id"], "id": row["id"],
             "from_id": {"_": "peerUser", "user_id": row["bot_id"]}, "peer_id": peer_obj,
             "receiver_id": row["receiver_id"], "date": row["date"], "message": row["text"]}
        if row["entities"]: d["entities"] = [TL.from_dict(x) for x in jload(row["entities"])]
        if row["reply_markup"]: d["reply_markup"] = TL.from_dict(jload(row["reply_markup"]))
        if row["reply_to"]: d["reply_to"] = TL.from_dict({"_": "messageReplyHeader", "reply_to_ephemeral": True,
                                                         "reply_to_msg_id": row["reply_to"]})
        # layer 229 fields (passed through layers.EXTRA_FIELDS, ignored by older layers)
        if row.get("welcome"): d["welcome_template"] = True
        if row.get("invert_media"): d["invert_media"] = True
        if row.get("noforwards"): d["noforwards"] = True
        if row.get("anchor_msg_id"): d["anchor_msg_id"] = int(row["anchor_msg_id"])
        if row.get("rich"):
            try: d["rich_message"] = to_rich_tl(json.loads(row["rich"]))
            except Exception: pass
        d["chat_instance"] = chat_instance(row)
        return TL.from_dict(d)

    def bot_layer(server, bot_id):
        """Highest TL layer announced by a live connection of the bot (0 when none is known)."""
        best = 0
        try:
            for key in db.get_sessions_for_user(bot_id):
                for cl in (server.clients.get(key) or []):
                    best = max(best, int(getattr(cl, "layer", None) or 0))
        except Exception:
            pass
        return best

    def chat_instance(row):
        import hashlib
        return int.from_bytes(hashlib.sha256(f"eph:{row['peer']}".encode()).digest()[:8], "big", signed=True)

    def peer_obj_for(me_id, kind, target):
        if kind == "chat":
            return {"_": "peerChannel", "channel_id": target["id"]} if target["kind"] in ("megagroup", "broadcast") \
                else {"_": "peerChat", "chat_id": target["id"]}
        return {"_": "peerUser", "user_id": target["id"]}

    async def eph_push(client, uid, update):
        env = TL.from_dict(helpers.build_updates([update], [], [], int(time.time())))
        try: await client.server.push_to_users({uid}, env, exclude_client=None)
        except Exception: pass

    def recv_id(inp):
        if getattr(inp, "_", "") == "inputUser": return int(inp.user_id)
        return None

    @on("ephemeral.sendMessage")
    async def eph_send(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        if not me.get("bot"): return _err(400, "BOT_METHOD_INVALID")
        o = request.obj
        welcome = bool(getattr(o, "welcome", False))
        rid = recv_id(o.receiver_id)
        if rid is None and welcome: rid = 0  # a welcome template has no particular receiver
        if rid is None or (rid and db.get_user(rid) is None): return _err(400, "USER_ID_INVALID")
        if welcome: rid = 0  # a welcome template is public (the same for everybody); never bound to one user
        if getattr(o, "peer", None) is None:  # layer 229: `peer` is optional - the private chat between the bot and the receiver
            if not rid: return _err(400, "PEER_ID_INVALID")
            r = ("user", db.get_user(rid))
        else:
            r = helpers.resolve_input_peer(o.peer, me)
        if r is None: return _err(400, "PEER_ID_INVALID")
        kind, target = r
        if not welcome:
            if kind == "user":
                if int(target["id"]) != rid or target.get("bot"): return _err(400, "PEER_ID_INVALID")
                if db.is_blocked(rid, me["id"]): return _err(403, "USER_IS_BLOCKED")
            else:
                if not (db.is_chat_member(target["id"], me["id"]) and db.is_chat_member(target["id"], rid)):
                    return _err(400, "USER_NOT_PARTICIPANT")
        elif kind == "user" and int(target["id"]) == me["id"]:
            pass
        if not auth_mod.rate_hit(f"eph:send:{me['id']}", 600, 60): return _err(420, "FLOOD_WAIT_30")
        c.execute("DELETE FROM ephemeral_messages WHERE welcome=0 AND date<?", (int(time.time()) - 86400,))
        if welcome:
            if c.execute("SELECT COUNT(*) FROM ephemeral_messages WHERE welcome=1 AND bot_id=?", (me["id"],)).fetchone()[0] >= 10:
                return _err(400, "WELCOME_MESSAGES_TOO_MUCH")
        elif c.execute("SELECT COUNT(*) FROM ephemeral_messages WHERE bot_id=? AND receiver_id=?", (me["id"], rid)).fetchone()[0] >= 200:
            return _err(400, "EPHEMERAL_MESSAGES_TOO_MUCH")
        text, ents = o.message or "", [e._get_recursive_dict() for e in (getattr(o, "entities", None) or [])]
        rich_json = None
        if getattr(o, "rich_message", None) is not None:
            try: _rd, text, ents = rich_mod.parse_input(o.rich_message)
            except rich_mod.RichError as ex: return _err(400, str(ex))
            try: rich_json = json.dumps(_rd)
            except Exception: rich_json = None
        if not text.strip(): return _err(400, "MESSAGE_EMPTY")
        if len(text) > 4096: return _err(400, "MESSAGE_TOO_LONG")
        rm = getattr(o, "reply_markup", None)
        reply_to = None
        if getattr(o, "reply_to", None) is not None:  # inputReplyToEphemeralMessage.id (228) / inputReplyToMessage.reply_to_msg_id (229 anchors)
            rv = getattr(o.reply_to, "id", None) or getattr(o.reply_to, "reply_to_msg_id", None)
            reply_to = int(rv) if rv else None
        anchor = bool(getattr(o, "anchor", False))
        if anchor and reply_to is None: return _err(400, "REPLY_TO_INVALID")  # layer 229: anchored to the message it replies to
        now = int(time.time())
        cur = c.execute("INSERT INTO ephemeral_messages (peer, bot_id, receiver_id, text, entities, reply_markup, reply_to, date, "
                        "welcome, anchor_msg_id, noforwards, invert_media, rich) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (peer_key(kind, target, me["id"]), me["id"], rid, text, jdump(ents) if ents else None,
                         jdump(_safe_markup(rm)) if rm is not None else None, reply_to, now,
                         1 if welcome else 0, reply_to if anchor else None, 1 if getattr(o, "noforwards", False) else 0,
                         1 if getattr(o, "invert_media", False) else 0, rich_json))
        c.commit()
        row = dict(c.execute("SELECT * FROM ephemeral_messages WHERE id=?", (cur.lastrowid,)).fetchone())
        # the receiver sees the chat from his side: a private chat with the bot is addressed by the bot
        recv_peer = {"_": "peerUser", "user_id": me["id"]} if kind == "user" else peer_obj_for(rid, kind, target)
        if rid and not welcome:  # welcome templates are shown when a user opens the chat, not pushed
            await eph_push(client, rid, TL.from_dict({"_": "updateNewEphemeralMessage", "message": eph_tl(row, rid, recv_peer)}))
        users = helpers.users_tl_for_ids([me["id"]] + ([rid] if rid else []), me)
        upd = TL.from_dict({"_": "updateNewEphemeralMessage", "message": eph_tl(row, me["id"], peer_obj_for(me["id"], kind, target))})
        return TL.from_dict(helpers.build_updates([upd], users, [], now))

    @on("ephemeral.deleteMessage")
    async def eph_delete(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        if getattr(o, "peer", None) is None:  # layer 229: `peer` is optional - found by id and receiver
            row = c.execute("SELECT * FROM ephemeral_messages WHERE id=?", (int(o.id),)).fetchone()
            if row is None: return _err(400, "MESSAGE_ID_INVALID")
            kind, target = "user", db.get_user(row["bot_id"] if me["id"] == row["receiver_id"] else row["receiver_id"]) or {"id": row["bot_id"]}
            if row["peer"].startswith("c:"):
                ch = db.get_chat(int(row["peer"][2:])) if hasattr(db, "get_chat") else None
                if ch is not None: kind, target = "chat", ch
        else:
            r = helpers.resolve_input_peer(o.peer, me)
            if r is None: return _err(400, "PEER_ID_INVALID")
            kind, target = r
            row = c.execute("SELECT * FROM ephemeral_messages WHERE id=? AND peer=?", (int(o.id), peer_key(kind, target, me["id"]))).fetchone()
        rid = recv_id(o.receiver_id)
        if row is None or (rid != row["receiver_id"] and not row["welcome"]) or me["id"] not in (row["bot_id"], row["receiver_id"]):
            return _err(400, "MESSAGE_ID_INVALID")
        c.execute("DELETE FROM ephemeral_messages WHERE id=?", (row["id"],)); c.commit()
        for uid in {row["bot_id"], row["receiver_id"]}:
            pk = {"_": "peerUser", "user_id": row["bot_id"] if uid == row["receiver_id"] else row["receiver_id"]} \
                if kind == "user" else peer_obj_for(uid, kind, target)
            if uid and uid != me["id"]:
                await eph_push(client, uid, TL.from_dict({"_": "updateDeleteEphemeralMessages", "peer": pk, "ids": [row["id"]]}))
        return {"_": "boolTrue"}

    def locate(me, o):
        """(row, kind, target) of the ephemeral message addressed by an edit/delete request (peer is optional since layer 229)."""
        if getattr(o, "peer", None) is None:
            row = c.execute("SELECT * FROM ephemeral_messages WHERE id=?", (int(o.id),)).fetchone()
            if row is None: return None
            kind, target = "user", db.get_user(row["bot_id"] if me["id"] == row["receiver_id"] else row["receiver_id"]) or {"id": row["bot_id"]}
            return row, kind, target
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None: return None
        kind, target = r
        row = c.execute("SELECT * FROM ephemeral_messages WHERE id=? AND peer=?", (int(o.id), peer_key(kind, target, me["id"]))).fetchone()
        return (row, kind, target) if row is not None else None

    @on("ephemeral.editMessage")
    async def eph_edit(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        if not me.get("bot"): return _err(400, "BOT_METHOD_INVALID")
        o = request.obj
        found = locate(me, o)
        if found is None: return _err(400, "MESSAGE_ID_INVALID")
        row, kind, target = found
        rid = recv_id(o.receiver_id)
        if row["bot_id"] != me["id"] or (rid != row["receiver_id"] and not row["welcome"]):
            return _err(400, "MESSAGE_ID_INVALID")
        text, ents, rich_json = row["text"], row["entities"], row["rich"]
        if getattr(o, "rich_message", None) is not None:
            try: _rd, text, ents_l = rich_mod.parse_input(o.rich_message)
            except rich_mod.RichError as ex: return _err(400, str(ex))
            ents = jdump(ents_l) if ents_l else None
            try: rich_json = json.dumps(_rd)
            except Exception: rich_json = None
        elif getattr(o, "message", None) is not None:
            text = o.message
            ents_l = [e._get_recursive_dict() for e in (getattr(o, "entities", None) or [])]
            ents, rich_json = (jdump(ents_l) if ents_l else None), None
        if not (text or "").strip(): return _err(400, "MESSAGE_EMPTY")
        if len(text) > 4096: return _err(400, "MESSAGE_TOO_LONG")
        rm = getattr(o, "reply_markup", None)
        markup = jdump(_safe_markup(rm)) if rm is not None else row["reply_markup"]
        inv = 1 if getattr(o, "invert_media", False) else 0
        if (text, ents, markup, rich_json, inv) == (row["text"], row["entities"], row["reply_markup"], row["rich"], row["invert_media"] or 0):
            return _err(400, "MESSAGE_NOT_MODIFIED")
        c.execute("UPDATE ephemeral_messages SET text=?, entities=?, reply_markup=?, rich=?, invert_media=? WHERE id=?",
                  (text, ents, markup, rich_json, inv, row["id"])); c.commit()
        row = dict(c.execute("SELECT * FROM ephemeral_messages WHERE id=?", (row["id"],)).fetchone())
        now = int(time.time())
        if row["receiver_id"] and not row["welcome"]:
            recv_peer = {"_": "peerUser", "user_id": me["id"]} if kind == "user" else peer_obj_for(row["receiver_id"], kind, target)
            await eph_push(client, row["receiver_id"], TL.from_dict({"_": "updateEditEphemeralMessage",
                                                                    "message": eph_tl(row, row["receiver_id"], recv_peer)}))
        users = helpers.users_tl_for_ids([me["id"]] + ([row["receiver_id"]] if row["receiver_id"] else []), me)
        upd = TL.from_dict({"_": "updateEditEphemeralMessage", "message": eph_tl(row, me["id"], peer_obj_for(me["id"], kind, target))})
        return TL.from_dict(helpers.build_updates([upd], users, [], now))

    def welcome_owner(me, peer):
        """The bot whose welcome templates are meant: the peer when it is a bot, otherwise the calling bot."""
        r = helpers.resolve_input_peer(peer, me)
        if r is None: return None
        kind, target = r
        return int(target["id"]) if kind == "user" and target.get("bot") else (me["id"] if me.get("bot") else None)

    @on("ephemeral.getWelcomeMessages")
    async def eph_get_welcome(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        bot_id = welcome_owner(me, o.peer)
        if bot_id is None: return _err(400, "PEER_ID_INVALID")
        rows = [dict(r) for r in c.execute("SELECT * FROM ephemeral_messages WHERE welcome=1 AND bot_id=? ORDER BY id", (bot_id,)).fetchall()]
        import hashlib
        h = int.from_bytes(hashlib.sha256(json.dumps([[r["id"], r["text"], r["entities"], r["reply_markup"], r["rich"], r["invert_media"]]
                                                       for r in rows]).encode()).digest()[:8], "big", signed=True) if rows else 0
        if h and int(o.hash or 0) == h: return {"_": "ephemeral.welcomeMessagesNotModified"}
        pk = {"_": "peerUser", "user_id": bot_id}
        return TL.from_dict({"_": "ephemeral.welcomeMessages", "hash": h, "messages": [eph_tl(r, me["id"], pk) for r in rows]})

    @on("ephemeral.deleteWelcomeMessage")
    async def eph_del_welcome(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        if not me.get("bot"): return _err(400, "BOT_METHOD_INVALID")
        o = request.obj
        if helpers.resolve_input_peer(o.peer, me) is None: return _err(400, "PEER_ID_INVALID")
        cur = c.execute("DELETE FROM ephemeral_messages WHERE id=? AND bot_id=? AND welcome=1", (int(o.id), me["id"])); c.commit()
        if cur.rowcount == 0: return _err(400, "MESSAGE_ID_INVALID")
        return {"_": "boolTrue"}

    @on("ephemeral.deleteAllWelcomeMessages")
    async def eph_del_all_welcome(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        if not me.get("bot"): return _err(400, "BOT_METHOD_INVALID")
        if helpers.resolve_input_peer(request.obj.peer, me) is None: return _err(400, "PEER_ID_INVALID")
        c.execute("DELETE FROM ephemeral_messages WHERE bot_id=? AND welcome=1", (me["id"],)); c.commit()
        return {"_": "boolTrue"}

    @on("ephemeral.reportMessage")
    async def eph_report(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None: return _err(400, "PEER_ID_INVALID")
        kind, target = r
        row = c.execute("SELECT * FROM ephemeral_messages WHERE id=? AND peer=? AND receiver_id=?",
                        (int(o.id), peer_key(kind, target, me["id"]), me["id"])).fetchone()
        if row is None: return _err(400, "MESSAGE_ID_INVALID")
        if len((o.message or "")) > 512: return _err(400, "MESSAGE_TOO_LONG")
        if len(bytes(o.option or b"")) > 256: return _err(400, "OPTION_INVALID")
        if c.execute("SELECT 1 FROM ephemeral_reports WHERE message_id=? AND user_id=?", (row["id"], me["id"])).fetchone() is not None:
            return {"_": "reportResultReported"}  # already reported by this user
        if not auth_mod.rate_hit(f"eph:report:{me['id']}", 30, 3600): return _err(420, "FLOOD_WAIT_300")
        c.execute("INSERT INTO ephemeral_reports (message_id, user_id, option, message, date) VALUES (?,?,?,?,?)",
                  (row["id"], me["id"], bytes(o.option or b""), o.message or "", int(time.time()))); c.commit()
        return {"_": "reportResultReported"}

    @on("ephemeral.getCallbackAnswer")
    async def eph_callback_answer(client, request, session_id):
        """The receiver presses a button of an ephemeral message: the bot gets updateBotCallbackQuery (msg_id = ephemeral
        id) and answers with the usual messages.setBotCallbackAnswer."""
        import asyncio, hashlib
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None: return _err(400, "PEER_ID_INVALID")
        kind, target = r
        row = c.execute("SELECT * FROM ephemeral_messages WHERE id=? AND peer=?", (int(o.id), peer_key(kind, target, me["id"]))).fetchone()
        if row is None or row["receiver_id"] != me["id"] or not row["reply_markup"]:
            return _err(400, "MESSAGE_ID_INVALID")
        data = bytes(getattr(o, "data", None) or b"")
        if len(data) > mse.MAX_CB_DATA: return _err(400, "DATA_INVALID")
        if not auth_mod.rate_hit(f"eph:cb:{me['id']}", 30, 10): return _err(420, "FLOOD_WAIT_10")
        bot = db.get_user(row["bot_id"])
        if not mse._is_bot(bot) or bot["id"] == me["id"] or not mse._has_sessions(bot["id"]):
            return _err(400, "BOT_RESPONSE_TIMEOUT")
        qid = mse._rid()
        fut = asyncio.get_running_loop().create_future()
        mse._CB_PENDING[qid] = {"bot": bot["id"], "user": me["id"], "fut": fut}
        peer = {"_": "peerUser", "user_id": me["id"]} if kind == "user" else peer_obj_for(me["id"], kind, target)
        inst = int.from_bytes(hashlib.sha256(f"eph:{row['peer']}".encode()).digest()[:8], "big", signed=True)
        upd = TL.from_dict({"_": "updateBotCallbackQuery", "query_id": qid, "user_id": me["id"], "peer": peer, "msg_id": row["id"],
                            "chat_instance": inst, "data": data or None})
        if bot_layer(client.server, bot["id"]) >= 229:  # layer 229: a dedicated update that carries the ephemeral message
            upd = TL.from_dict({"_": "updateEphemeralBotCallbackQuery", "query_id": qid, "user_id": me["id"], "peer": peer,
                                "msg_id": row["id"], "data": data or b"", "chat_instance": inst,
                                "message": eph_tl(row, row["bot_id"], peer_obj_for(row["bot_id"], kind, target)
                                                  if kind != "user" else {"_": "peerUser", "user_id": me["id"]})})
        try:
            await mse._push_to(bot["id"], me, [upd])
            ans = await wait_external(fut, mse.BOT_TIMEOUT)
        except asyncio.TimeoutError:
            return _err(400, "BOT_RESPONSE_TIMEOUT")
        finally:
            mse._CB_PENDING.pop(qid, None)
        out = {"_": "messages.botCallbackAnswer", "alert": ans["alert"], "has_url": bool(ans["url"]), "native_ui": False,
               "cache_time": ans["cache_time"]}
        if ans["message"] is not None: out["message"] = ans["message"]
        if ans["url"]: out["url"] = ans["url"]
        return out
