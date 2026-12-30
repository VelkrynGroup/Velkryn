"""TL layer 227 (schema: tools/resources/layer227.tl, delta over 225; full official schema: layer_227.tl).

Everything new in 227 is implemented, no stubs are left:

  account.getWebBrowserSettings / updateWebBrowserSettings / toggleWebBrowserSettingsException /
  deleteWebBrowserSettingsExceptions
        per-user "open links in the external browser / show close button" switches + per-domain exceptions
        (tables web_browser_settings / web_browser_exceptions); the settings hash makes getWebBrowserSettings answer
        account.webBrowserSettingsNotModified; every change is pushed to the user's other sessions as
        updateWebBrowserSettings / updateWebBrowserException.
  account.confirmBotConnection
        see account_biz.py: a newly connected business bot is "unconfirmed" until the user confirms it (updateNewBotConnection
        goes to the user's other sessions; connectedBot carries device / date / location).
  bots.setJoinChatResults, channels.toggleJoinRequest(guard_bot, apply_to_invites)
        see channels.py: the guard bot gets updateBotChatInviteRequester(query_id) for each join request and answers with
        approved / declined / queued / webView.
  messages.sendMessage / editMessage / editInlineBotMessage / saveDraft  +rich_message
        InputRichMessage (blocks, HTML or Markdown; see rich_message.py) is parsed to a RichMessage, stored in message_rich and
        sent back in message.rich_message to 227 clients; the message text/entities are the plain-text rendering (what older
        clients, search and notifications see). Drafts keep the input form (draft_rich) and return it in draftMessage.rich_message.
  contacts.search +broadcasts / +bots, importChatInvite / joinChannel -> messages.ChatInviteJoinResult (tl/layers.py:adapt_result),
  user +bot_guard, channelFull +guard_bot_id, connectedBot +device/date/location, updateBotChatInviteRequester +query_id.
"""
from __future__ import annotations

import hashlib
import json
import time
from urllib.parse import urlparse

from loguru import logger

import velkryn.db as db
import velkryn.methods.messages.rich_message as rich_mod
from velkryn.tl import TL


def _q(sql, args=()):
    return db.get_conn().execute(sql, args)


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _is_err(res) -> bool:
    return (res.get("_") if isinstance(res, dict) else getattr(res, "_", "")) == "rpc_error"


def _bool(v):
    if v is None: return None
    if isinstance(v, bool): return v
    return getattr(v, "_", "") == "boolTrue"


def _domain(url: str):
    u = (url or "").strip()
    if not u or len(u) > 2048: return None
    if "://" not in u: u = "https://" + u
    try:
        host = (urlparse(u).hostname or "").lower()
    except ValueError:
        return None
    if not host or "." not in host and host != "localhost": return None
    return host[4:] if host.startswith("www.") else host


def register(pilt, helpers) -> None:
    cu = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message
    c = db.get_conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS web_browser_settings (
            user_id INTEGER PRIMARY KEY, open_external INTEGER NOT NULL DEFAULT 0, close_button INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS web_browser_exceptions (
            user_id INTEGER NOT NULL, domain TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
            external INTEGER NOT NULL, PRIMARY KEY (user_id, domain));
    """)
    c.commit()
    rich_mod.init_tables()
    rich_mod.PHOTO_FN = getattr(helpers, "photo_tl_dict", None)
    rich_mod.PHOTO_TL = getattr(helpers, "media_photo_tl", None)
    rich_mod.DOCUMENT_TL = getattr(helpers, "media_document_tl", None)

    async def push(client, uid, upd, exclude=True):
        env = TL.from_dict(helpers.build_updates([upd], [], [], int(time.time())))
        try:
            await client.server.push_to_users({uid}, env, exclude_client=client if exclude else None)
        except Exception:
            logger.exception("layer 227 push failed")

    # ======================= web browser settings ============================
    def wb_state(uid):
        r = _q("SELECT open_external, close_button FROM web_browser_settings WHERE user_id=?", (uid,)).fetchone()
        s = (bool(r[0]), bool(r[1])) if r else (False, False)
        rows = _q("SELECT domain, url, title, external FROM web_browser_exceptions WHERE user_id=? ORDER BY domain", (uid,)).fetchall()
        return s, [tuple(x) for x in rows]

    def wb_hash(st) -> int:
        h = hashlib.sha256(json.dumps(st, sort_keys=True).encode()).digest()
        return int.from_bytes(h[:8], "big", signed=True)

    def exc_tl(r):
        return TL.from_dict({"_": "webDomainException", "domain": r[0], "url": r[1], "title": r[2]})

    def settings_tl(uid, hash_in=None):
        st = wb_state(uid)
        hv = wb_hash(st)
        if hash_in and hash_in == hv:
            return {"_": "account.webBrowserSettingsNotModified"}
        (ext, close), rows = st
        return {"_": "account.webBrowserSettings", "open_external_browser": ext, "display_close_button": close,
                "external_exceptions": [exc_tl(r) for r in rows if r[3]],
                "inapp_exceptions": [exc_tl(r) for r in rows if not r[3]], "hash": hv}

    @on("account.getWebBrowserSettings")
    async def get_web_browser_settings(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        return settings_tl(me["id"], request.obj.hash)

    @on("account.updateWebBrowserSettings")
    async def update_web_browser_settings(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        ext, close = bool(getattr(o, "open_external_browser", False)), bool(getattr(o, "display_close_button", False))
        c.execute("INSERT INTO web_browser_settings (user_id, open_external, close_button) VALUES (?,?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET open_external=excluded.open_external, close_button=excluded.close_button",
                  (me["id"], int(ext), int(close)))
        c.commit()
        await push(client, me["id"], TL.from_dict({"_": "updateWebBrowserSettings", "open_external_browser": ext,
                                                  "display_close_button": close}))
        return settings_tl(me["id"])

    @on("account.toggleWebBrowserSettingsException")
    async def toggle_web_browser_exception(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        o = request.obj
        dom = _domain(o.url)
        if dom is None: return _err(400, "URL_INVALID")
        delete = bool(getattr(o, "delete", False))
        ext = _bool(getattr(o, "open_external_browser", None))
        if delete:
            old = _q("SELECT domain, url, title, external FROM web_browser_exceptions WHERE user_id=? AND domain=?",
                     (me["id"], dom)).fetchone()
            if old is None: return {"_": "boolTrue"}
            c.execute("DELETE FROM web_browser_exceptions WHERE user_id=? AND domain=?", (me["id"], dom))
            row = tuple(old)
            ext = bool(row[3])
        else:
            if ext is None: return _err(400, "BOOL_INVALID")
            if _q("SELECT COUNT(*) FROM web_browser_exceptions WHERE user_id=?", (me["id"],)).fetchone()[0] >= 200 and \
                    _q("SELECT 1 FROM web_browser_exceptions WHERE user_id=? AND domain=?", (me["id"], dom)).fetchone() is None:
                return _err(400, "EXCEPTIONS_TOO_MUCH")
            row = (dom, (o.url if "://" in o.url else "https://" + o.url.strip())[:2048], dom, int(ext))
            c.execute("INSERT INTO web_browser_exceptions (user_id, domain, url, title, external) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(user_id, domain) DO UPDATE SET url=excluded.url, external=excluded.external",
                      (me["id"], *row))
            row = tuple(_q("SELECT domain, url, title, external FROM web_browser_exceptions WHERE user_id=? AND domain=?",
                           (me["id"], dom)).fetchone())
        c.commit()
        await push(client, me["id"], TL.from_dict({
            "_": "updateWebBrowserException", "delete": delete,
            "open_external_browser": bool(ext), "exception": exc_tl(row)}))
        return {"_": "boolTrue"}

    @on("account.deleteWebBrowserSettingsExceptions")
    async def delete_web_browser_exceptions(client, request, session_id):
        me = cu(client)
        if me is None: return unauth
        rows = _q("SELECT domain, url, title, external FROM web_browser_exceptions WHERE user_id=?", (me["id"],)).fetchall()
        c.execute("DELETE FROM web_browser_exceptions WHERE user_id=?", (me["id"],))
        c.commit()
        for r in rows:
            await push(client, me["id"], TL.from_dict({
                "_": "updateWebBrowserException", "delete": True,
                "open_external_browser": bool(r[3]), "exception": exc_tl(tuple(r))}))
        return settings_tl(me["id"])

    # ======================= rich_message ====================================
    def _hook(fn):
        def wrapper(*a, **k):
            r = fn(*a, **k)
            rich = rich_mod.PENDING.get()
            if rich is not None and r and r.get("id"):
                rich_mod.set_rich(r["id"], rich)
            return r
        wrapper._rich_hook = True
        return wrapper

    for nm in ("send_message", "send_chat_message"):
        if not getattr(getattr(db, nm), "_rich_hook", False):
            setattr(db, nm, _hook(getattr(db, nm)))

    def _prepare(o):
        """(rich, text, entities) or an rpc_error dict."""
        try:
            rich, text, ents = rich_mod.parse_input(o.rich_message)
        except rich_mod.RichError as e:
            return _err(400, e.msg)
        return rich, text, [TL.from_dict(e) for e in ents]

    def _apply(o, text, ents):
        o.message = text
        o.entities = ents or None
        o.rich_message = None

    def expand_sent(me, o, res):
        """A private-chat sendMessage answers updateShortSentMessage: only an id/pts/date, no message body and no
        rich_message, so a 227 client cannot build the confirmed message from it and the bubble stays on the clock
        until the chat is reopened. Answer the full Updates instead (the shape groups and channels already get):
        updateMessageID (random_id -> id) + updateNewMessage with the complete message."""
        try:
            r = TL.from_dict(res) if isinstance(res, dict) else res
            if getattr(r, "_", "") != "updateShortSentMessage" or me is None:
                return res
            row = db.get_message(r.id)
            if row is None:
                return res
            uids = {me["id"]}
            for k in ("from_user_id", "to_user_id"):
                if row.get(k):
                    uids.add(int(row[k]))
            ups = [TL.from_dict({"_": "updateMessageID", "id": r.id, "random_id": getattr(o, "random_id", 0)}),
                   TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                                 "pts": r.pts, "pts_count": r.pts_count})]
            return TL.from_dict(helpers.build_updates(ups, helpers.users_tl_for_ids(uids, me), [], r.date))
        except Exception:
            logger.exception("sendMessage: could not expand updateShortSentMessage")
            return res

    def wrap_send(first):
        async def wrapped(client, request, session_id):
            o = request.obj
            if getattr(o, "rich_message", None) is None:
                return await first(client, request, session_id)
            if cu(client) is None: return unauth
            if getattr(o, "message", None): return _err(400, "RICH_MESSAGE_CONFLICT")
            pr = _prepare(o)
            if isinstance(pr, dict): return pr
            rich, text, ents = pr
            _apply(o, text, ents)
            tok = rich_mod.PENDING.set(rich)
            try:
                return await first(client, request, session_id)
            finally:
                rich_mod.PENDING.reset(tok)
        return wrapped

    # applied by Client._run_handler to the answer that goes to the client; internal callers of the handler chain
    # still see updateShortSentMessage
    pilt.result_filters["messages.sendMessage"].append(
        lambda client, request, res: expand_sent(cu(client), request.obj, res))

    # A game emoji (dice, darts, ...) MUST be answered with the full Updates, like the official server does: Android's
    # updateMediaPaths() calls sentMessage.media for a messageMediaDice (it takes the server-rolled value from there),
    # and for updateShortSentMessage sentMessage is null -> NullPointerException -> the app dies right after the send
    # (and again on every start while the message is in the chat).
    def _expand_dice(client, request, res):
        if getattr(getattr(request.obj, "media", None), "_", "") not in ("inputMediaDice", "inputMediaStakeDice"):
            return res
        return expand_sent(cu(client), request.obj, res)

    pilt.result_filters["messages.sendMedia"].append(_expand_dice)

    def _may_edit(me, peer, mid) -> bool:
        r = helpers.resolve_input_peer(peer, me) if peer is not None else None
        row = db.get_message(int(mid))
        if r is None or row is None or row.get("deleted"): return False
        kind, target = r
        if kind == "chat":
            if row.get("to_chat_id") != target["id"]: return False
            return row.get("from_user_id") == me["id"] or target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])
        return (not row.get("to_chat_id") and row.get("from_user_id") == me["id"]
                and row.get("to_user_id") == target["id"]) or (target["id"] == me["id"] and row.get("from_user_id") == me["id"])

    def wrap_edit(first):
        async def wrapped(client, request, session_id):
            o = request.obj
            mid = getattr(o, "id", None)
            rm = getattr(o, "rich_message", None)
            if rm is None:
                res = await first(client, request, session_id)
                if not _is_err(res) and getattr(o, "message", None) is not None and mid and rich_mod.get_rich(mid):
                    rich_mod.set_rich(mid, None)   # edited to plain text: the rich form no longer matches
                return res
            me_ = cu(client)
            if me_ is None: return unauth
            if not mid or db.get_message(mid) is None: return _err(400, "MESSAGE_ID_INVALID")
            if not _may_edit(me_, o.peer, mid): return _err(400, "MESSAGE_ID_INVALID")
            pr = _prepare(o)
            if isinstance(pr, dict): return pr
            rich, text, ents = pr
            old = rich_mod.get_rich(mid)
            rich_mod.set_rich(mid, rich)
            _apply(o, text, ents)
            res = await first(client, request, session_id)
            if _is_err(res): rich_mod.set_rich(mid, old)
            return res
        return wrapped

    def wrap_inline(first):
        import velkryn.methods.messages.messages_final as mf

        async def wrapped(client, request, session_id):
            o = request.obj
            if getattr(o, "rich_message", None) is None:
                return await first(client, request, session_id)
            me = cu(client)
            if me is None: return unauth
            row, il, e = mf._inline_target(me, o.id)
            if e: return e
            pr = _prepare(o)
            if isinstance(pr, dict): return pr
            rich, text, ents = pr
            mid = row["id"]
            old = rich_mod.get_rich(mid)
            rich_mod.set_rich(mid, rich)
            _apply(o, text, ents)
            res = await first(client, request, session_id)
            if _is_err(res): rich_mod.set_rich(mid, old)
            return res
        return wrapped

    def wrap_draft(first):
        async def wrapped(client, request, session_id):
            o = request.obj
            me = cu(client)
            if me is None: return await first(client, request, session_id)
            res_peer = helpers.resolve_input_peer(o.peer, me)
            rm = getattr(o, "rich_message", None)
            if res_peer is None: return await first(client, request, session_id)
            key = (me["id"], res_peer[0], res_peer[1]["id"])
            if rm is None:
                c.execute("DELETE FROM draft_rich WHERE user_id=? AND peer_kind=? AND peer_id=?", key); c.commit()
                return await first(client, request, session_id)
            pr = _prepare(o)
            if isinstance(pr, dict): return pr
            _rich, text, ents = pr
            old = _q("SELECT data FROM draft_rich WHERE user_id=? AND peer_kind=? AND peer_id=?", key).fetchone()
            c.execute("INSERT OR REPLACE INTO draft_rich (user_id, peer_kind, peer_id, data) VALUES (?,?,?,?)",
                      (*key, json.dumps(rm._get_recursive_dict(), default=str)))
            c.commit()
            if not getattr(o, "message", None): o.message = text
            if not getattr(o, "entities", None): o.entities = ents or None
            o.rich_message = None
            res = await first(client, request, session_id)
            if _is_err(res):
                if old: c.execute("INSERT OR REPLACE INTO draft_rich VALUES (?,?,?,?)", (*key, old[0]))
                else: c.execute("DELETE FROM draft_rich WHERE user_id=? AND peer_kind=? AND peer_id=?", key)
                c.commit()
            return res
        return wrapped

    for name, wrap in (("messages.sendMessage", wrap_send), ("messages.editMessage", wrap_edit),
                       ("messages.editInlineBotMessage", wrap_inline), ("messages.saveDraft", wrap_draft)):
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = wrap(chain[0])

    import velkryn.methods.messages.messages_ext as mext
    if not getattr(mext._get_draft, "_rich", False):
        _gd, _dt = mext._get_draft, mext._draft_tl

        def get_draft(user_id, kind, peer_id):
            d = _gd(user_id, kind, peer_id)
            if d is not None:
                r = _q("SELECT data FROM draft_rich WHERE user_id=? AND peer_kind=? AND peer_id=?",
                       (user_id, kind, peer_id)).fetchone()
                if r: d["rich"] = r[0]
            return d

        def draft_tl(d):
            tl = _dt(d)
            if not d.get("rich") and d.get("peer_kind") is not None:
                r = _q("SELECT data FROM draft_rich WHERE user_id=? AND peer_kind=? AND peer_id=?",
                       (d["user_id"], d["peer_kind"], d["peer_id"])).fetchone()
                if r: d["rich"] = r[0]
            if d.get("rich"):
                try:
                    tl.rich_message = rich_mod.deep(json.loads(d["rich"]))
                except Exception:
                    logger.exception("draft rich_message")
            return tl
        get_draft._rich = True
        mext._get_draft, mext._draft_tl = get_draft, draft_tl
