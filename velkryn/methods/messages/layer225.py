"""Methods that first appear in TL layer 225 (schema: tools/resources/layer225.tl, delta over 224).

Changed in 225 and served by the existing handlers (the decoder renames the "_L225" variant back to the canonical name):
  messages.composeMessageWithAI   ``change_tone`` (string) became ``tone`` (InputAiComposeTone); layer224.py reads both
  messages.toggleNoForwards       +request_msg_id, messages.requestUrlAuth +in_app_origin, acceptUrlAuth +match_code,
                                  updates.getDifference (new id), poll +subscribers_only/countries_iso2,
                                  channelParticipantBanned +rank, message +from_rank/guestchat_via_from (optional fields)
  channels.editCreator / getFutureCreatorAfterLeave were REMOVED from the 225 schema; the handlers stay for <= 224 clients.

New in 225 (this module) - everything is implemented, no stubs are left:
  aicompose.*                       custom AI tones (SQLite: ai_tones / ai_tone_saved); create/update/save/delete/get/getTones
                                    push updateAiComposeTones to the owner's other sessions. getToneExample runs the tone over
                                    a sample sentence (built-in engine or VELKRYN_COMPOSE_CMD for custom tones; cached).
  messages.editChatCreator / getFutureChatCreatorAfterLeave
                                    channels delegate to channels.*; basic groups: SRP-checked ownership transfer (the old
                                    owner stays admin), future owner = longest-serving admin, else member.
  bots.getAccessSettings / editAccessSettings
                                    who may use a bot (table bot_access); owner (or manager bot) only. Enforced for guest-chat
                                    mentions (restricted bot: only the owner and add_users can summon it).
  messages.declineUrlAuth / checkUrlAuthMatchCode
                                    see url_auth.py (pending request + match code; decline forgets the grant)
  messages.setBotGuestChatResult    guest mode: a message in a group that @mentions a bot which is NOT a member creates a query
                                    (table bot_guest_queries) and pushes updateBotGuestChatQuery to the bot; the bot answers with
                                    a result (text, photo, document, geo, venue, contact, game; keyboard kept) that is posted to the chat as a reply from the bot. Returns the
                                    InputBotInlineMessageID64 (the bot can edit it later). VELKRYN_GUEST_CHAT=0 turns it off.
  messages.deleteParticipantReactions / deleteParticipantReaction
                                    admins (delete_messages) remove a member's reactions from a chat / one message;
                                    updateMessageReactions goes to everybody
  messages.getPersonalChannelHistory
                                    history of the user's personal (profile) channel
  stats.getPollStats                votes over time from poll_votes (hourly for young polls, else daily)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time

import velkryn.db as db
from velkryn.tl import TL

MAX_TONE_TITLE = 64
MAX_TONE_PROMPT = 2000
MAX_TONES_PER_USER = 100
_EXAMPLES = ["hey, can u send me the report when ur done? thx",
             "i cant make it tonight, sorry. lets move the meeting to tomorrow?",
             "thanks for the help yesterday, it was really useful and i learned a lot"]
GUEST_TTL = 600


def _tl_deep(v):
    """dict tree with "_" keys -> TL objects (TL.from_dict does not convert nested dicts)."""
    if isinstance(v, dict) and "_" in v:
        return TL.from_dict({k: _tl_deep(x) for k, x in v.items()})
    if isinstance(v, list):
        return [_tl_deep(x) for x in v]
    return v


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _tone_row_dict(r) -> dict:
    return {"id": r[0], "access_hash": r[1], "owner_id": r[2], "slug": r[3], "title": r[4], "emoji_id": r[5],
            "prompt": r[6], "display_author": bool(r[7]), "installs": r[8]}


_COLS = "id, access_hash, owner_id, slug, title, emoji_id, prompt, display_author, installs"


def tone_name_for_input(tone_tl) -> tuple[str | None, str | None]:
    """InputAiComposeTone -> (builtin_tone_name | None, error | None); custom tones resolve to their title."""
    if tone_tl is None:
        return None, None
    kind = getattr(tone_tl, "_", "")
    if kind == "inputAiComposeToneDefault":
        return (getattr(tone_tl, "tone", None) or None), None
    row = _find_tone(tone_tl)
    if row is None:
        return None, "TONE_INVALID"
    return row["title"], None


def _find_tone(tone_tl):
    c = db.get_conn()
    kind = getattr(tone_tl, "_", "")
    if kind == "inputAiComposeToneID":
        r = c.execute(f"SELECT {_COLS} FROM ai_tones WHERE id=?", (tone_tl.id,)).fetchone()
        if r is None or r[1] != tone_tl.access_hash:
            return None
        return _tone_row_dict(r)
    if kind == "inputAiComposeToneSlug":
        r = c.execute(f"SELECT {_COLS} FROM ai_tones WHERE slug=?", (tone_tl.slug,)).fetchone()
        return _tone_row_dict(r) if r else None
    return None


def register(pilt, helpers) -> None:
    on = pilt.on_message
    cu = helpers.current_user

    c = db.get_conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS ai_tones (
            id INTEGER PRIMARY KEY AUTOINCREMENT, access_hash INTEGER NOT NULL, owner_id INTEGER NOT NULL,
            slug TEXT NOT NULL UNIQUE, title TEXT NOT NULL, emoji_id INTEGER NOT NULL DEFAULT 0,
            prompt TEXT NOT NULL, display_author INTEGER NOT NULL DEFAULT 0, installs INTEGER NOT NULL DEFAULT 0,
            date INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS ai_tone_saved (
            user_id INTEGER NOT NULL, tone_id INTEGER NOT NULL, date INTEGER NOT NULL,
            PRIMARY KEY (user_id, tone_id));
        CREATE TABLE IF NOT EXISTS ai_tone_examples (key TEXT PRIMARY KEY, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS bot_guest_queries (
            query_id INTEGER PRIMARY KEY, bot_id INTEGER NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            msg_id INTEGER NOT NULL, date INTEGER NOT NULL, answered INTEGER NOT NULL DEFAULT 0,
            UNIQUE (bot_id, msg_id));
        CREATE TABLE IF NOT EXISTS guest_via (msg_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS bot_access (
            bot_id INTEGER PRIMARY KEY, restricted INTEGER NOT NULL DEFAULT 0, add_users TEXT NOT NULL DEFAULT '');
    """)
    c.commit()

    def need(client):
        me = cu(client)
        return me, (None if me else helpers.AUTH_KEY_UNREGISTERED)

    def tone_tl(t: dict, viewer_id: int) -> TL:
        mine = t["owner_id"] == viewer_id
        d = {"_": "aiComposeTone", "creator": mine, "id": t["id"], "access_hash": t["access_hash"],
             "slug": t["slug"], "title": t["title"], "installs_count": t["installs"]}
        if t["emoji_id"]:
            d["emoji_id"] = t["emoji_id"]
        if mine:
            d["prompt"] = t["prompt"]
        if mine or t["display_author"]:
            d["author_id"] = t["owner_id"]
        return TL.from_dict(d)

    def users_for(tones: list[dict], me: dict) -> list:
        ids = sorted({t["owner_id"] for t in tones if t["owner_id"] == me["id"] or t["display_author"]})
        return list(helpers.users_tl_for_ids(ids, me)) if ids else []

    def my_tones(me: dict) -> list[dict]:
        rows = c.execute(
            f"SELECT {_COLS} FROM ai_tones WHERE owner_id=? OR id IN (SELECT tone_id FROM ai_tone_saved WHERE user_id=?) "
            "ORDER BY id", (me["id"], me["id"])).fetchall()
        return [_tone_row_dict(r) for r in rows]

    def tones_hash(tones: list[dict], viewer_id: int | None = None) -> int:
        h = hashlib.sha256()
        for t in tones:
            pr = t["prompt"] if t["owner_id"] == viewer_id else ""
            h.update(f"{t['id']}:{t['title']}:{t['emoji_id']}:{pr}:{t['installs']}:{t['display_author']};".encode())
        return int.from_bytes(h.digest()[:8], "little", signed=True)

    async def notify_tones(client, user_id: int) -> None:
        env = TL.from_dict({"_": "updates", "updates": [TL.from_dict({"_": "updateAiComposeTones"})],
                            "users": [], "chats": [], "date": int(time.time()), "seq": 0})
        try:
            await client.server.push_to_users({user_id}, env, exclude_client=client)
        except Exception:
            pass

    # ------------------------------------------------------------------ aicompose.*

    @on("aicompose.createTone")
    async def create_tone(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        title, prompt = (o.title or "").strip(), (o.prompt or "").strip()
        if not title or len(title) > MAX_TONE_TITLE:
            return _err(400, "TONE_TITLE_INVALID")
        if not prompt or len(prompt) > MAX_TONE_PROMPT:
            return _err(400, "TONE_PROMPT_INVALID")
        n = c.execute("SELECT COUNT(*) FROM ai_tones WHERE owner_id=?", (me["id"],)).fetchone()[0]
        if n >= MAX_TONES_PER_USER:
            return _err(400, "TONES_TOO_MUCH")
        slug = secrets.token_urlsafe(9)
        ah = secrets.randbits(63)
        cur = c.execute(
            "INSERT INTO ai_tones (access_hash, owner_id, slug, title, emoji_id, prompt, display_author, installs, date) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ah, me["id"], slug, title, int(o.emoji_id or 0), prompt, 1 if o.display_author else 0, 1, int(time.time())))
        c.execute("INSERT OR IGNORE INTO ai_tone_saved (user_id, tone_id, date) VALUES (?,?,?)",
                  (me["id"], cur.lastrowid, int(time.time())))
        c.commit()
        row = c.execute(f"SELECT {_COLS} FROM ai_tones WHERE id=?", (cur.lastrowid,)).fetchone()
        await notify_tones(client, me["id"])
        return tone_tl(_tone_row_dict(row), me["id"])

    @on("aicompose.updateTone")
    async def update_tone(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        t = _find_tone(o.tone)
        if t is None or t["owner_id"] != me["id"]:
            return _err(400, "TONE_INVALID")
        sets, args = [], []
        if o.display_author is not None:
            sets.append("display_author=?")
            args.append(1 if getattr(o.display_author, "_", None) == "boolTrue" or o.display_author is True else 0)
        if o.emoji_id is not None:
            sets.append("emoji_id=?")
            args.append(int(o.emoji_id))
        if o.title is not None:
            title = o.title.strip()
            if not title or len(title) > MAX_TONE_TITLE:
                return _err(400, "TONE_TITLE_INVALID")
            sets.append("title=?")
            args.append(title)
        if o.prompt is not None:
            prompt = o.prompt.strip()
            if not prompt or len(prompt) > MAX_TONE_PROMPT:
                return _err(400, "TONE_PROMPT_INVALID")
            sets.append("prompt=?")
            args.append(prompt)
        if not sets:
            return _err(400, "TONE_NOT_MODIFIED")
        c.execute(f"UPDATE ai_tones SET {', '.join(sets)} WHERE id=?", (*args, t["id"]))
        c.commit()
        row = c.execute(f"SELECT {_COLS} FROM ai_tones WHERE id=?", (t["id"],)).fetchone()
        await notify_tones(client, me["id"])
        return tone_tl(_tone_row_dict(row), me["id"])

    @on("aicompose.saveTone")
    async def save_tone(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        t = _find_tone(o.tone)
        if t is None:
            return _err(400, "TONE_INVALID")
        if getattr(o.unsave, "_", None) == "boolTrue" or o.unsave is True:
            if t["owner_id"] == me["id"]:
                return _err(400, "TONE_INVALID")  # the owner removes a tone with aicompose.deleteTone
            cur = c.execute("DELETE FROM ai_tone_saved WHERE user_id=? AND tone_id=?", (me["id"], t["id"]))
            if cur.rowcount:
                c.execute("UPDATE ai_tones SET installs = MAX(installs - 1, 0) WHERE id=?", (t["id"],))
        else:
            if c.execute("SELECT COUNT(*) FROM ai_tone_saved WHERE user_id=?", (me["id"],)).fetchone()[0] >= 100:
                return _err(400, "TONES_TOO_MUCH")
            cur = c.execute("INSERT OR IGNORE INTO ai_tone_saved (user_id, tone_id, date) VALUES (?,?,?)",
                            (me["id"], t["id"], int(time.time())))
            if cur.rowcount:
                c.execute("UPDATE ai_tones SET installs = installs + 1 WHERE id=?", (t["id"],))
        c.commit()
        await notify_tones(client, me["id"])
        return {"_": "boolTrue"}

    @on("aicompose.deleteTone")
    async def delete_tone(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        t = _find_tone(request.obj.tone)
        if t is None or t["owner_id"] != me["id"]:
            return _err(400, "TONE_INVALID")
        c.execute("DELETE FROM ai_tone_saved WHERE tone_id=?", (t["id"],))
        c.execute("DELETE FROM ai_tones WHERE id=?", (t["id"],))
        c.commit()
        await notify_tones(client, me["id"])
        return {"_": "boolTrue"}

    @on("aicompose.getTone")
    async def get_tone(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        t = _find_tone(request.obj.tone)
        if t is None:
            return _err(400, "TONE_INVALID")
        return {"_": "aicompose.tones", "hash": 0, "tones": [tone_tl(t, me["id"])], "users": users_for([t], me)}

    @on("aicompose.getTones")
    async def get_tones(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        tones = my_tones(me)
        h = tones_hash(tones, me["id"])
        if request.obj.hash and request.obj.hash == h:
            return {"_": "aicompose.tonesNotModified"}
        return {"_": "aicompose.tones", "hash": h, "tones": [tone_tl(t, me["id"]) for t in tones],
                "users": users_for(tones, me)}

    @on("aicompose.getToneExample")
    async def get_tone_example(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        name, terr = tone_name_for_input(o.tone)
        if terr or not name:
            return _err(400, "TONE_INVALID")
        import velkryn.methods.messages.textai as textai
        if getattr(o.tone, "_", "") == "inputAiComposeToneDefault" and not textai.tone_supported(name):
            return _err(400, "TONE_INVALID")
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"tonex:{me['id']}", 30, 60):
            return _err(420, "FLOOD_WAIT_30")
        num = int(o.num or 0)
        if num < 0 or num >= len(_EXAMPLES):
            return _err(400, "TONE_EXAMPLE_INVALID")
        src = _EXAMPLES[num]
        prompt = ""
        if getattr(o.tone, "_", "") != "inputAiComposeToneDefault":
            prompt = (_find_tone(o.tone) or {}).get("prompt", "")
        key = hashlib.sha256(f"{name}\0{prompt}\0{num}".encode()).hexdigest()[:32]
        r = c.execute("SELECT result FROM ai_tone_examples WHERE key=?", (key,)).fetchone()
        if r is not None:
            out = r[0]
        else:
            try:
                out = await textai.apply_tone(src, name)
            except Exception:
                return _err(500, "COMPOSE_FAILED")
            c.execute("INSERT OR REPLACE INTO ai_tone_examples (key, result) VALUES (?,?)", (key, out))
            c.commit()
        mk = lambda s_: TL.from_dict({"_": "textWithEntities", "text": s_, "entities": []})  # noqa: E731
        return {"_": "aiComposeToneExample", "from": mk(src), "to": mk(out)}

    # ------------------------------------------------------------------ chat creator transfer

    def _as_input_channel(peer):
        if getattr(peer, "_", "") != "inputPeerChannel":
            return None
        return TL.from_dict({"_": "inputChannel", "channel_id": peer.channel_id, "access_hash": peer.access_hash})

    class _Req:
        def __init__(self, **kw):
            self.obj = type("O", (), kw)()

    async def _delegate(name, client, session_id, **kw):
        handlers = pilt.handlers.get(name) or []
        if not handlers:
            return _err(500, "METHOD_NOT_IMPLEMENTED")
        return await handlers[0](client, _Req(**kw), session_id)

    def _basic_group(me, peer):
        """The basic (non-channel) group behind an inputPeerChat the caller belongs to, else None."""
        if getattr(peer, "_", "") != "inputPeerChat":
            return None
        chat = db.get_chat(peer.chat_id)
        if chat is None or chat["kind"] in ("megagroup", "broadcast") or chat.get("migrated_to_id"):
            return None
        return chat if db.is_chat_member(chat["id"], me["id"]) else None

    @on("messages.editChatCreator")
    async def edit_chat_creator(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        ch = _as_input_channel(o.peer)
        if ch is not None:
            return await _delegate("channels.editCreator", client, session_id,
                                   channel=ch, user_id=o.user_id, password=o.password)
        chat = _basic_group(me, o.peer)
        if chat is None:
            return _err(400, "PEER_ID_INVALID")
        if chat["creator_id"] != me["id"]:
            return _err(403, "CHAT_ADMIN_REQUIRED")
        target = helpers.resolve_input_user(o.user_id, me)
        if target is None or target["id"] == me["id"] or target.get("bot"):
            return _err(400, "USER_ID_INVALID")
        if not db.is_chat_member(chat["id"], target["id"]):
            return _err(400, "USER_NOT_PARTICIPANT")
        if db.get_password_row(me["id"]) is None:
            return _err(400, "PASSWORD_MISSING")
        auth_key_id = str(client.auth_data.auth_key_id)
        ok, perr = helpers.verify_password_proof(auth_key_id, me["id"], o.password)
        if not ok:
            return perr
        db.clear_srp_challenge(auth_key_id)
        from velkryn.methods.db import channels_db as chdb
        chat = chdb.transfer_ownership(chat["id"], target["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        upds = [
            TL.from_dict({"_": "updateChatParticipantAdmin", "chat_id": chat["id"], "user_id": me["id"],
                          "is_admin": True, "version": chat["version"]}),
            TL.from_dict({"_": "updateChatParticipants",
                          "participants": TL.from_dict(helpers.to_tl_chat_participants(chat["id"], chat["version"]))}),
        ]
        d = await helpers.sync_updates(client, upds, helpers.users_tl_for_ids(member_ids, me),
                                       [TL.from_dict(helpers.to_tl_chat(chat, me["id"]))], int(time.time()))
        return TL.from_dict(d)

    @on("messages.getFutureChatCreatorAfterLeave")
    async def get_future_chat_creator(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        ch = _as_input_channel(request.obj.peer)
        if ch is not None:
            return await _delegate("channels.getFutureCreatorAfterLeave", client, session_id, channel=ch)
        chat = _basic_group(me, request.obj.peer)
        if chat is None:
            return _err(400, "PEER_ID_INVALID")
        if chat["creator_id"] != me["id"]:
            return _err(403, "CHAT_ADMIN_REQUIRED")
        from velkryn.methods.db import channels_db as chdb
        nxt = chdb.future_creator(chat["id"])
        if nxt is None:
            return _err(400, "USERS_TOO_FEW")
        return helpers.users_tl_for_ids([nxt["id"]], me)[0]

    # ------------------------------------------------------------------ bots.*AccessSettings

    def _bot_manageable(bot: dict | None, me: dict) -> bool:
        if bot is None or not bot.get("bot"):
            return False
        import velkryn.methods.bots.bots as bots_mod
        owner = bots_mod.get_bot_owner(bot["id"])
        if owner == me["id"]:
            return True
        r = c.execute("SELECT manager_id FROM managed_bots WHERE bot_id=?", (bot["id"],)).fetchone()
        return bool(r and r[0] == me["id"])

    @on("bots.getAccessSettings")
    async def get_access_settings(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        bot = helpers.resolve_input_user(request.obj.bot, me)
        if not _bot_manageable(bot, me):
            return _err(400, "BOT_INVALID")
        r = c.execute("SELECT restricted, add_users FROM bot_access WHERE bot_id=?", (bot["id"],)).fetchone()
        restricted = bool(r and r[0])
        ids = [int(x) for x in (r[1] if r else "").split(",") if x]
        d = {"_": "bots.accessSettings", "restricted": restricted}
        if ids:
            d["add_users"] = list(helpers.users_tl_for_ids(ids, me))
        return d

    @on("bots.editAccessSettings")
    async def edit_access_settings(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        bot = helpers.resolve_input_user(o.bot, me)
        if not _bot_manageable(bot, me):
            return _err(400, "BOT_INVALID")
        ids: list[int] = []
        if len(o.add_users or []) > 100:
            return _err(400, "USERS_TOO_MUCH")
        for inp in (o.add_users or []):
            u = helpers.resolve_input_user(inp, me)
            if u is None:
                return _err(400, "USER_ID_INVALID")
            if u["id"] not in ids:
                ids.append(u["id"])
        c.execute("INSERT OR REPLACE INTO bot_access (bot_id, restricted, add_users) VALUES (?,?,?)",
                  (bot["id"], 1 if o.restricted else 0, ",".join(map(str, ids))))
        c.commit()
        return {"_": "boolTrue"}

    # ------------------------------------------------------------------ url auth

    @on("messages.declineUrlAuth")
    async def decline_url_auth(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.messages.url_auth as ua
        if not ua.decline(me["id"], request.obj.url):
            return _err(400, "URL_INVALID")
        return {"_": "boolTrue"}

    @on("messages.checkUrlAuthMatchCode")
    async def check_url_auth_match_code(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        import velkryn.methods.messages.url_auth as ua
        from velkryn.methods.auth import auth as _auth
        if _auth.rate_blocked(f"uamc:{me['id']}:{ua.domain_of(request.obj.url or '')}", 5, 600):
            return _err(420, "FLOOD_WAIT_600")
        ok = ua.check_match_code(me["id"], request.obj.url, request.obj.match_code)
        if not ok:
            _auth.rate_hit(f"uamc:{me['id']}:{ua.domain_of(request.obj.url or '')}", 5, 600)
        return {"_": "boolTrue"} if ok else {"_": "boolFalse"}

    # ------------------------------------------------------------------ guest chat (bots answering @mentions)

    _MENTION = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{3,31})")

    def _guest_on() -> bool:
        return os.environ.get("VELKRYN_GUEST_CHAT", "1") != "0"

    def _guest_allowed(bot: dict, user: dict) -> bool:
        r = c.execute("SELECT restricted, add_users FROM bot_access WHERE bot_id=?", (bot["id"],)).fetchone()
        if not r or not r[0]:
            return True
        import velkryn.methods.bots.bots as bots_mod
        if bots_mod.get_bot_owner(bot["id"]) == user["id"]:
            return True
        return str(user["id"]) in (r[1] or "").split(",")

    async def guest_scan(client, me: dict, request, row: dict, target: dict) -> None:
        """A freshly sent group message: summon every mentioned bot that is not a member (guest mode)."""
        if not _guest_on() or me.get("bot") or target["kind"] == "broadcast" or target.get("monoforum_of"):
            return
        import velkryn.methods.messages.messages_ext as _mx
        if _mx.noforwards(target["id"]):  # groups with content protection are excluded from guest mode
            return
        text = row.get("text") or ""
        names = []
        for m in _MENTION.finditer(text):
            n = m.group(1).lower()
            if n not in names:
                names.append(n)
        for n in names[:3]:
            bot = db.get_user_by_username(n)
            if (bot is None or not bot.get("bot") or bot.get("deleted") or db.is_chat_member(target["id"], bot["id"])
                    or not _guest_allowed(bot, me) or not db.get_sessions_for_user(bot["id"])):
                continue
            qid = secrets.randbits(62) | 1
            try:
                import velkryn.methods.db.contacts_db as _kdb
                _kdb.bump_top_peer(me["id"], "bots_guest_chat", "user", bot["id"])
            except Exception:
                pass
            try:
                c.execute("INSERT INTO bot_guest_queries (query_id, bot_id, user_id, chat_id, msg_id, date) VALUES (?,?,?,?,?,?)",
                          (qid, bot["id"], me["id"], target["id"], row["id"], int(time.time())))
                c.commit()
            except Exception:
                continue  # already summoned for this message
            refs, cur, seen = [], row, {row["id"]}
            while cur.get("reply_to_msg_id") and len(refs) < 3:
                cur = db.get_message(cur["reply_to_msg_id"])
                if cur is None or cur["id"] in seen or cur.get("to_chat_id") != target["id"]:
                    break
                seen.add(cur["id"])
                refs.append(cur)
            d = {"_": "updateBotGuestChatQuery", "query_id": qid,
                 "message": helpers.row_to_tl_message(row, bot["id"]), "qts": db.bump_global_qts()}
            if refs:
                d["reference_messages"] = [helpers.row_to_tl_message(x, bot["id"]) for x in refs]
            uids = {me["id"], *(x["from_user_id"] for x in refs), bot["id"]}
            users = helpers.users_tl_for_ids(uids, bot)
            env = TL.from_dict(helpers.build_updates([TL.from_dict(d)], users,
                                                     [TL.from_dict(helpers.chat_or_channel_tl(target, bot["id"]))],
                                                     int(time.time())))
            try:
                await client.server.push_to_users({bot["id"]}, env)
            except Exception:
                pass

    def _install_guest_hook() -> None:
        chain = pilt.handlers.get("messages.sendMessage")
        if not chain or getattr(chain[0], "_guest_hooked", False):
            return
        orig = chain[0]

        async def hooked(client, request, session_id):
            out = await orig(client, request, session_id)
            try:
                if getattr(out, "_", None) != "rpc_error" and not (isinstance(out, dict) and out.get("_") == "rpc_error"):
                    me = cu(client)
                    resolved = helpers.resolve_input_peer(request.obj.peer, me) if me else None
                    if resolved and resolved[0] == "chat":
                        row = db.find_message_by_random_id(me["id"], request.obj.random_id)
                        if row is not None and row.get("to_chat_id") == resolved[1]["id"]:
                            await guest_scan(client, me, request, row, resolved[1])
            except Exception:
                from loguru import logger
                logger.exception("guest chat scan")
            return out

        hooked.__wrapped__ = orig
        hooked._guest_hooked = True
        chain[0] = hooked

    _install_guest_hook()

    @on("messages.setBotGuestChatResult")
    async def set_bot_guest_chat_result(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not me.get("bot"):
            return _err(400, "BOT_METHOD_INVALID")
        o = request.obj
        q = c.execute("SELECT bot_id, user_id, chat_id, msg_id, date, answered FROM bot_guest_queries WHERE query_id=?",
                      (o.query_id,)).fetchone()
        if q is None or q[0] != me["id"] or q[5] or q[4] + GUEST_TTL < int(time.time()):
            return _err(400, "QUERY_ID_INVALID")
        import velkryn.methods.messages.messages_extra as mse
        res = o.result
        ec = mse._validate_result(res, me["id"])
        if ec:
            return _err(400, ec)
        import velkryn.methods.messages.messages_final as msf
        d_ = mse._d
        sm = res.send_message
        t = getattr(sm, "_", "")
        ents = mse._plain(sm.entities) if getattr(sm, "entities", None) else None
        media_in = None
        text = getattr(sm, "message", None) or ""
        if res._ == "inputBotInlineResultGame":
            media_in = {"_": "inputMediaGame", "id": {"_": "inputGameShortName", "bot_id": {
                "_": "inputUser", "user_id": me["id"], "access_hash": me["access_hash"]}, "short_name": res.short_name}}
            text = ""
        elif t == "inputBotInlineMessageText":
            pass
        elif t == "inputBotInlineMessageMediaWebPage":
            text = ((sm.message + "\n") if sm.message else "") + sm.url
            ents = None
        elif t == "inputBotInlineMessageMediaAuto":
            if res._ == "inputBotInlineResultPhoto":
                media_in = {"_": "inputMediaPhoto", "id": {"_": "inputPhoto", "id": res.photo.id,
                                                          "access_hash": res.photo.access_hash, "file_reference": b""}}
            elif res._ == "inputBotInlineResultDocument":
                media_in = {"_": "inputMediaDocument", "id": {"_": "inputDocument", "id": res.document.id,
                                                             "access_hash": res.document.access_hash, "file_reference": b""}}
            else:
                text = sm.message or getattr(res, "title", None) or getattr(res, "url", None) or ""
                ents = ents if sm.message else None
        elif t == "inputBotInlineMessageMediaGeo":
            media_in = {"_": "inputMediaGeoPoint", "geo_point": d_(sm.geo_point)}
        elif t == "inputBotInlineMessageMediaVenue":
            media_in = {"_": "inputMediaVenue", "geo_point": d_(sm.geo_point), "title": sm.title, "address": sm.address,
                        "provider": sm.provider, "venue_id": sm.venue_id, "venue_type": sm.venue_type}
        elif t == "inputBotInlineMessageMediaContact":
            media_in = {"_": "inputMediaContact", "phone_number": sm.phone_number, "first_name": sm.first_name,
                        "last_name": sm.last_name, "vcard": sm.vcard}
        else:
            return _err(400, "RESULT_TYPE_INVALID")
        media_dict = media_kind = None
        if media_in is not None:
            tok = msf._GAME_CTX.set(True)
            try:
                media_dict, media_kind, merr = helpers.resolve_input_media(_tl_deep(media_in), me)
            finally:
                msf._GAME_CTX.reset(tok)
            if merr:
                return merr
            if media_kind != "game":
                ents = ents if text else None
        if media_dict is None and not text:
            return _err(400, "MESSAGE_EMPTY")
        if len(text) > (1024 if media_dict is not None else 4096):
            return _err(400, "MESSAGE_TOO_LONG")
        markup = msf.normalize_markup(sm.reply_markup) if getattr(sm, "reply_markup", None) is not None else None
        chat = db.get_chat(q[2])
        orig = db.get_message(q[3])
        if chat is None or orig is None or chat.get("migrated_to_id"):
            return _err(400, "QUERY_ID_INVALID")
        if db.get_chat_ban(chat["id"], me["id"]) is not None or not db.is_chat_member(chat["id"], q[1]):
            return _err(400, "QUERY_ID_INVALID")
        if not c.execute("UPDATE bot_guest_queries SET answered=1 WHERE query_id=? AND answered=0", (o.query_id,)).rowcount:
            return _err(400, "QUERY_ID_INVALID")
        c.commit()
        saved = db.send_chat_message(me["id"], chat["id"], text, entities=ents, media=media_dict,
                                     media_kind=media_kind, random_id=secrets.randbits(62))
        if markup is not None:
            msf._markup_set(saved["id"], markup)
        import velkryn.methods.messages.discussion as disc
        disc.set_reply(saved["id"], orig["id"], orig.get("reply_to_top_id") or None)
        c.execute("INSERT OR REPLACE INTO guest_via (msg_id, user_id) VALUES (?,?)", (saved["id"], orig["from_user_id"]))
        c.execute("INSERT OR IGNORE INTO inline_messages (msg_id, bot_id, owner_id, access_hash, created) VALUES (?,?,?,?,?)",
                  (saved["id"], me["id"], me["id"], secrets.randbits(62) | 1, int(time.time())))
        c.commit()
        row = db.get_message(saved["id"])
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        if chat["kind"] in ("megagroup", "broadcast"):
            pts = db.bump_chat_pts(chat["id"])
            upd = TL.from_dict({"_": "updateNewChannelMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                                "pts": pts, "pts_count": 1})
        else:
            upd = TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                                "pts": saved["id"], "pts_count": 1})
        chat_tl = TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"]))
        await helpers.sync_updates(client, [upd], helpers.users_tl_for_ids([*member_ids, me["id"]], me), [chat_tl],
                                   saved["date"])
        return msf.inline_msg_id(saved["id"])

    # ------------------------------------------------------------------ reactions of a participant

    def _can_moderate(chat: dict, me_id: int, victim_id: int) -> bool:
        """Creator, or an admin with delete_messages; nobody touches the creator; only the creator touches admins."""
        if chat["creator_id"] == me_id:
            return True
        if not db.is_chat_admin(chat["id"], me_id):
            return False
        rights = db.get_participant_admin_rights(chat["id"], me_id) or {}
        if not rights.get("delete_messages", True):
            return False
        return victim_id != chat["creator_id"] and not db.is_chat_admin(chat["id"], victim_id)

    def _participant(me, peer):
        r = helpers.resolve_input_peer(peer, me)
        if r is None or r[0] != "user":
            return None
        return r[1]

    async def _push_reactions(client, me, chat, msg_ids: list[int]) -> None:
        import velkryn.methods.messages.reactions as rx
        rows = [r for r in (db.get_message(i) for i in msg_ids) if r is not None]
        if not rows:
            return
        date = int(time.time())
        for p in db.get_chat_participants(chat["id"]):
            viewer = db.get_user(p["user_id"])
            if viewer is None:
                continue
            upds = [rx._update_for(r, viewer["id"]) for r in rows]
            ids = {viewer["id"], *(r["from_user_id"] for r in rows)}
            env = TL.from_dict(helpers.build_updates(
                upds, helpers.users_tl_for_ids(ids, viewer),
                [TL.from_dict(helpers.chat_or_channel_tl(chat, viewer["id"]))], date))
            await client.server.push_to_users({viewer["id"]}, env, exclude_client=client)

    @on("messages.deleteParticipantReactions")
    async def delete_participant_reactions(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        r = helpers.resolve_input_peer(o.peer, me)
        if r is None or r[0] != "chat":
            return _err(400, "PEER_ID_INVALID")
        chat = r[1]
        victim = _participant(me, o.participant)
        if victim is None:
            return _err(400, "PARTICIPANT_ID_INVALID")
        if not _can_moderate(chat, me["id"], victim["id"]):
            return _err(403, "CHAT_ADMIN_REQUIRED")
        ids = [x[0] for x in c.execute(
            "SELECT DISTINCT mr.msg_id FROM message_reactions mr JOIN messages m ON m.id = mr.msg_id "
            "WHERE m.to_chat_id = ? AND mr.user_id = ? LIMIT 1000", (chat["id"], victim["id"])).fetchall()]
        if ids:
            c.executemany("DELETE FROM message_reactions WHERE msg_id=? AND user_id=?", [(i, victim["id"]) for i in ids])
            c.commit()
            await _push_reactions(client, me, chat, ids)
        return {"_": "boolTrue"}

    @on("messages.deleteParticipantReaction")
    async def delete_participant_reaction(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        import velkryn.methods.messages.reactions as rx
        kind, target, row, err = rx.locate(me, o.peer, o.msg_id)
        if err:
            return err
        if kind != "chat":
            return _err(400, "PEER_ID_INVALID")
        victim = _participant(me, o.participant)
        if victim is None:
            return _err(400, "PARTICIPANT_ID_INVALID")
        if not _can_moderate(target, me["id"], victim["id"]):
            return _err(403, "CHAT_ADMIN_REQUIRED")
        c.execute("DELETE FROM message_reactions WHERE msg_id=? AND user_id=?", (row["id"], victim["id"]))
        c.commit()
        return await rx.broadcast(client, me, kind, target, row)

    # ------------------------------------------------------------------ personal channel history

    def _page_hash(rows: list[dict]) -> int:
        h = 0
        m = (1 << 64) - 1
        for r in rows:
            for v in (r["id"], r.get("edit_date") or r["date"]):
                h ^= h >> 21
                h ^= (h << 35) & m
                h ^= h >> 4
                h = (h + v) & m
        return h - (1 << 64) if h >= 1 << 63 else h

    @on("messages.getPersonalChannelHistory")
    async def get_personal_channel_history(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        user = helpers.resolve_input_user(o.user_id, me)
        if user is None:
            return _err(400, "USER_ID_INVALID")
        import velkryn.methods.users.profile as prof
        chan = prof.personal_channel_row(user["id"])
        if chan is None:
            return {"_": "messages.messages", "messages": [], "topics": [], "chats": [], "users": []}
        limit = max(1, min(int(o.limit or 50), 100))
        rows = db.get_chat_history(chan["id"], limit=limit, min_id=o.min_id or 0, max_id=o.max_id or 0)
        total = c.execute("SELECT COUNT(*) FROM messages WHERE to_chat_id=? AND (action_type IS NULL OR action_type='')",
                          (chan["id"],)).fetchone()[0]
        if o.hash and o.hash == _page_hash(rows):
            return {"_": "messages.messagesNotModified", "count": total}
        msgs = [helpers.row_to_tl_message(r, me["id"]) for r in rows]
        return {"_": "messages.channelMessages", "pts": chan.get("pts") or 0, "count": total, "messages": msgs,
                "topics": [], "chats": [TL.from_dict(helpers.chat_or_channel_tl(chan, me["id"]))],
                "users": helpers.users_tl_for_ids({me["id"], *(r["from_user_id"] for r in rows)}, me)}

    # ------------------------------------------------------------------ poll statistics

    @on("stats.getPollStats")
    async def get_poll_stats(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        import velkryn.methods.messages.reactions as rx
        import velkryn.methods.messages.polls as polls
        import velkryn.methods.stats.stats_boosts as sb
        kind, target, row, err = rx.locate(me, o.peer, o.msg_id)
        if err:
            return err
        poll = polls.poll_of_row(row)
        if poll is None:
            return _err(400, "MESSAGE_ID_INVALID")
        allowed = poll["creator_id"] == me["id"] or (
            kind == "chat" and (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])))
        if not allowed:
            return _err(403, "BROADCAST_FORBIDDEN" if kind == "chat" and target["kind"] == "broadcast" else "CHAT_ADMIN_REQUIRED")
        dates = [x[0] for x in c.execute("SELECT date FROM poll_votes WHERE poll_id=?", (poll["poll_id"],)).fetchall()]
        if not dates:
            return {"_": "stats.pollStats", "votes_graph": TL.from_dict(
                {"_": "statsGraphError", "error": "Not enough data to display"})}
        now = int(time.time())
        start = min(min(dates), poll["date"])
        step = 3600 if now - start <= 3 * 86400 else 86400
        first = max(start - start % step, now - now % step - 59 * step)
        xs = list(range(first, now - now % step + 1, step))
        counts = [0] * len(xs)
        for d in dates:
            i = (d - d % step - first) // step
            if 0 <= i < len(xs):
                counts[i] += 1
        return {"_": "stats.pollStats", "votes_graph": TL.from_dict(sb.graph_tl({"Votes": counts}, xs, "bar"))}
