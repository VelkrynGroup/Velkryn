"""TL layer 229 (schema: tools/resources/layer229.tl, delta over 228; full official schema: api_layer_229.tl).

Changed - implemented fully (same handlers, adapted):
  messages.forwardMessages(from_ephemeral)       forwards ephemeral messages (this module wraps the final handler)
  communities.create(hidden)                     communities.py
  ephemeral.sendMessage                          layer228.py: +welcome / anchor / invert_media / noforwards, optional peer, rich_message
  ephemeral.deleteMessage                        layer228.py: optional peer
  messages.composeRichMessageWithAI              new constructor id, optional `text`
  messages.chatInviteJoinResultWebView           query_id only; the URL is served by messages.requestChatJoinWebView (here, real)
  ephemeralMessage                               welcome_template / invert_media / noforwards / rich_message / chat_instance / anchor_msg_id
  keyboardButton* -> keyboardButton{type} / replyInlineMarkup -> keyboardInlineButton{type}   converted in tl/layers.py (encode + decode)
  user.linked_community_id, chatFull/channelFull.has_welcome_messages, chatAdminRights.manage_welcome_messages,
  replyKeyboardMarkup.force_reply, pageBlockTable.compact, pageBlockBlockquote.collapsed, draft actions can_stop/keep_on_stop,
  messageActionStarGiftUnique.name_hidden/message, inputInvoiceStarGiftResale.show_name/message   fields (pass-through)

New - REAL (earlier stubs): ephemeral.editMessage / getWelcomeMessages / deleteWelcomeMessage / deleteAllWelcomeMessages (layer228.py),
  auth.initFirebasePnvLogin / finishFirebasePnvLogin / firebasePnvSignUp (HS256 token signed with VELKRYN_FIREBASE_PNV_SECRET; disabled without it)
  (new types - textButton, pageBlockButtonRow, pageBlockDocument, sendMessageStopDraftAction, updateBotStarsSubscription,
   messageActionChatJoinedViaCommunity, ... - are registered for encoding / decoding only)
"""
from __future__ import annotations

import base64
import dataclasses
import json
import os
import time

import velkryn.db as db
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _empty_updates():
    return {"_": "updates", "updates": [], "users": [], "chats": [], "date": int(time.time()), "seq": 0}


def _jload(s_):
    return json.loads(s_, object_hook=lambda d: base64.b64decode(d["__b"]) if set(d) == {"__b"} else d)


def _peer_key(kind, target, me_id):
    if kind == "chat":
        return f"c:{target['id']}"
    a, b = sorted((int(me_id), int(target["id"])))
    return f"p:{a}:{b}"


def _with_obj(request, obj):
    """A copy of the request (CoreMessage is a frozen dataclass) that carries another TL object."""
    if dataclasses.is_dataclass(request):
        return dataclasses.replace(request, obj=obj)
    import copy
    req = copy.copy(request)
    req.obj = obj
    return req


def _merge_results(results):
    first = results[0]
    for other in results[1:]:
        for attr in ("updates", "users", "chats"):
            lst = getattr(first, attr, None)
            if isinstance(lst, list):
                lst.extend(x for x in (getattr(other, attr, None) or []))
    return first


def register(pilt, helpers) -> None:
    cu = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message
    conn = db.get_conn()

    # ---------------------------------------------------------------- forwardMessages(from_ephemeral)
    send_params = set(NAME_MAP["messages.sendMessage"].get("params", {}))
    carry = ("silent", "background", "noforwards", "allow_paid_floodskip", "top_msg_id", "reply_to", "schedule_date",
             "schedule_repeat_period", "send_as", "quick_reply_shortcut", "effect", "allow_paid_stars", "suggested_post")

    def wrap_forward(orig):
        async def handler(client, request, session_id):
            o = request.obj
            if not getattr(o, "from_ephemeral", False):
                return await orig(client, request, session_id)
            me = cu(client)
            if me is None:
                return unauth
            r = helpers.resolve_input_peer(o.from_peer, me)
            if r is None:
                return _err(400, "PEER_ID_INVALID")
            kind, target = r
            ids, rnd = list(o.id or []), list(o.random_id or [])
            if not ids or len(ids) != len(rnd) or len(ids) > 100:
                return _err(400, "MESSAGE_ID_INVALID")
            rows = []
            for mid in ids:
                row = conn.execute("SELECT * FROM ephemeral_messages WHERE id=? AND peer=?",
                                   (int(mid), _peer_key(kind, target, me["id"]))).fetchone()
                if row is None or me["id"] not in (row["receiver_id"], row["bot_id"]):
                    return _err(400, "MESSAGE_ID_INVALID")
                if row["noforwards"]:
                    return _err(400, "CHAT_FORWARDS_RESTRICTED")
                rows.append(dict(row))
            send_chain = pilt.handlers.get("messages.sendMessage")
            if not send_chain:
                return _err(500, "INTERNAL")
            results = []
            for row, rid in zip(rows, rnd):
                d = {"_": "messages.sendMessage", "peer": o.to_peer, "message": row["text"], "random_id": int(rid)}
                if row.get("entities"):
                    d["entities"] = [TL.from_dict(x) for x in _jload(row["entities"])]
                for k in carry:
                    v = getattr(o, k, None)
                    if k in send_params and v is not None and v is not False:
                        d[k] = v
                msg_obj = TL.from_dict(d)
                for k in send_params:  # handlers read optional fields as plain attributes
                    if not hasattr(msg_obj, k):
                        setattr(msg_obj, k, None)
                req = _with_obj(request, msg_obj)
                res = await send_chain[0](client, req, session_id)
                if isinstance(res, dict) and res.get("_") == "rpc_error":
                    return res
                results.append(res)
            return _merge_results(results) if results else _empty_updates()
        return handler

    chain = pilt.handlers.get("messages.forwardMessages")
    if chain:
        chain[0] = wrap_forward(chain[0])

    # ---------------------------------------------------------------- messages.requestChatJoinWebView (real)
    import velkryn.methods.channels.channels as chmod

    @on("messages.requestChatJoinWebView")
    async def request_chat_join_web_view(client, request, session_id):
        me = cu(client)
        if me is None:
            return unauth
        o = request.obj
        q = conn.execute("SELECT * FROM join_guard_queries WHERE query_id=? AND user_id=?", (int(o.query_id), me["id"])).fetchone()
        url = chmod.GUARD_URLS.get(int(o.query_id)) if q is not None else None
        if not url:
            return _err(400, "QUERY_ID_INVALID")
        return {"_": "webViewResultUrl", "flags": 0, "url": url, "fullsize": True, "query_id": int(o.query_id)}

    # ---------------------------------------------------------------- auth: Firebase phone number verification (PNV)
    # The Google token is a JWT: header.payload.signature (HS256). Google's own signing keys cannot be fetched offline, so the
    # token is accepted only when it is signed with VELKRYN_FIREBASE_PNV_SECRET (shared with whatever issues the tokens);
    # without the secret the login is refused (a forgeable token would be an account takeover).
    import hashlib
    import hmac
    PENDING: dict = {}      # auth_key_id -> {"nonce", "api_id", "t"} (init) / {"phone"} (sign-up pending)

    def b64d(s):
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

    @on("auth.initFirebasePnvLogin")
    async def firebase_init(client, request, session_id):
        o = request.obj
        if not o.api_hash or not o.api_id:
            return _err(400, "API_ID_INVALID")
        nonce = os.urandom(16).hex()
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"fbinit:{client.auth_data.auth_key_id}", 10, 600):
            return _err(420, "FLOOD_WAIT_600")
        if len(PENDING) > 5000:
            for k in [k for k, v in PENDING.items() if time.time() - v["t"] > 600] or [next(iter(PENDING))]:
                PENDING.pop(k, None)
        PENDING[str(client.auth_data.auth_key_id)] = {"nonce": nonce, "t": time.time()}
        return {"_": "auth.firebasePnvIntent", "nonce": nonce, "digital_credential_payload": ""}

    def authorization(client, acc):
        key = str(client.auth_data.auth_key_id)
        if db.get_password_row(acc["id"]) is not None:
            db.set_pending_password(key, acc["id"])
            return _err(401, "SESSION_PASSWORD_NEEDED")
        db.bind_session(key, acc["id"])
        return {"_": "auth.authorization", "setup_password_required": False,
                "user": TL.from_dict(helpers.to_tl_user(acc, self_flag=True, viewer_id=acc["id"]))}

    @on("auth.finishFirebasePnvLogin")
    async def firebase_finish(client, request, session_id):
        key = str(client.auth_data.auth_key_id)
        secret = os.environ.get("VELKRYN_FIREBASE_PNV_SECRET", "")
        st = PENDING.get(key)
        if not secret:
            return _err(400, "FIREBASE_PNV_DISABLED")
        from velkryn.methods.auth import auth as _auth
        if not _auth.rate_hit(f"fbfin:{key}", 10, 600):
            return _err(420, "FLOOD_WAIT_600")
        if st is None or "nonce" not in st or time.time() - st["t"] > 600:
            return _err(400, "FIREBASE_NONCE_INVALID")
        try:
            h, p, s = str(request.obj.google_token).split(".")
            want = hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(want, b64d(s)):
                return _err(400, "FIREBASE_TOKEN_INVALID")
            claims = json.loads(b64d(p))
        except Exception:
            return _err(400, "FIREBASE_TOKEN_INVALID")
        if claims.get("exp") and float(claims["exp"]) < time.time():
            return _err(400, "FIREBASE_TOKEN_EXPIRED")
        if claims.get("nonce") != st["nonce"]:
            return _err(400, "FIREBASE_NONCE_INVALID")
        phone = "".join(ch for ch in str(claims.get("phone_number") or claims.get("sub") or "") if ch.isdigit())
        if not phone:
            return _err(400, "FIREBASE_TOKEN_INVALID")
        PENDING.pop(key, None)
        acc = db.get_user_by_phone(phone) or db.get_user_by_phone("+" + phone)
        if acc is None:
            PENDING[key] = {"phone": phone, "t": time.time()}
            return {"_": "auth.authorizationSignUpRequired"}
        return authorization(client, acc)

    @on("auth.firebasePnvSignUp")
    async def firebase_sign_up(client, request, session_id):
        key = str(client.auth_data.auth_key_id)
        st = PENDING.get(key)
        if st is None or "phone" not in st or time.time() - st["t"] > 600:
            return _err(400, "PHONE_CODE_EXPIRED")
        if db.get_user_by_phone(st["phone"]) is not None or db.get_user_by_phone("+" + st["phone"]) is not None:
            return _err(400, "PHONE_NUMBER_OCCUPIED")
        acc = db.create_user("+" + st["phone"], first_name=request.obj.first_name or "New User", last_name=request.obj.last_name or "")
        PENDING.pop(key, None)
        return authorization(client, acc)
