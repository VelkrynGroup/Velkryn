"""Paid media: photos / videos that are blurred until a user pays Stars for them.

Sending   messages.sendMedia with inputMediaPaidMedia(stars_amount, extended_media = 1..10 photos / videos, payload).
          Allowed in channels you administer (the Stars go to the channel's balance, account -channel_id) and for bots
          in any chat they can write to (the Stars go to the bot).  Users cannot sell paid media in chats.
          Forwarding such a message is refused (CHAT_FORWARDS_RESTRICTED): the copy would show the media for free.
Viewing   every render of the message (history, search, pushes: sync_updates calls ``personalize``) shows
          messageMediaPaidMedia with messageExtendedMedia for the sender, the channel's admins and buyers, and with
          messageExtendedMediaPreview (size, duration, a blurred stripped thumbnail) for everybody else.
Buying    payments.getPaymentForm(inputInvoiceMessage(peer, msg_id)) -> paymentFormStars, payments.sendStarsForm:
          the buyer is debited, the seller credited (no commission), the purchase is stored (``paid_media_purchases``),
          the buyer gets updateMessageExtendedMedia, a bot seller gets updateBotPurchasedPaidMedia(user_id, payload).
          Ledger rows (kinds paid_media / paid_media_in) carry msg_id, extended_media and the payload.
messages.getExtendedMedia(peer, ids) re-sends the current view of the messages as updateMessageExtendedMedia.
Limits: VELKRYN_PAID_MEDIA_MAX_STARS (10000), up to 10 items.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
from io import BytesIO
from types import SimpleNamespace

from loguru import logger

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.payments.payments as pay
import velkryn.methods.messages.messages_ext as mx

err, g, _now, _q, _exec = pay.err, pay.g, pay._now, pay._q, pay._exec
MAX_ITEMS = 10
MIN_STARS = 1
MAX_STARS = int(os.environ.get("VELKRYN_PAID_MEDIA_MAX_STARS", "10000"))
MAX_PAYLOAD = 128
THUMB_SIDE = 40

_H = None
_PILT = None


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS paid_media_purchases (
            msg_id INTEGER NOT NULL, user_id INTEGER NOT NULL, date INTEGER NOT NULL, stars INTEGER NOT NULL,
            tx_id TEXT, PRIMARY KEY (msg_id, user_id));
    """)
    conn.commit()


# ------------------------------------------------------------------ message side
def media_of(row: dict):
    try:
        m = json.loads(row["media"]) if row and row.get("media") else None
    except (TypeError, ValueError):
        return None
    return m if isinstance(m, dict) and m.get("t") == "paid_media" else None


def seller_account(row: dict) -> int:
    """Whose Stars balance gets the money: the channel (-id) or the sender."""
    if row.get("to_chat_id"):
        c = db.get_chat(row["to_chat_id"])
        if c is not None and c["kind"] == "broadcast":
            return -c["id"]
    return row["from_user_id"]


def owns(row: dict, uid) -> bool:
    if uid is None or uid == row["from_user_id"]:
        return True
    cid = row.get("to_chat_id")
    if cid:
        c = db.get_chat(cid)
        if c is not None and (c["creator_id"] == uid or db.is_chat_admin(cid, uid)):
            return True
    return False


def has_paid(msg_id: int, uid) -> bool:
    return uid is not None and _q("SELECT 1 FROM paid_media_purchases WHERE msg_id=? AND user_id=?", (msg_id, uid)).fetchone() is not None


def revealed(row: dict, viewer_id) -> bool:
    return owns(row, viewer_id) or has_paid(row["id"], viewer_id)


def stripped_thumb(data: bytes):
    """Tiny blurred JPEG in Telegram's 'stripped' form (3 header bytes + the scan) or None."""
    try:
        from PIL import Image, ImageFilter
        im = Image.open(BytesIO(data))
        if im.width * im.height > 40_000_000:
            return None
        im.draft("RGB", (THUMB_SIDE * 4, THUMB_SIDE * 4))
        im = im.convert("RGB")
        im.thumbnail((THUMB_SIDE, THUMB_SIDE))
        im = im.filter(ImageFilter.GaussianBlur(1.2))
        w, h = im.size
        buf = BytesIO()
        im.save(buf, "JPEG", quality=50, optimize=False, progressive=False, subsampling=2)
        raw = buf.getvalue()
        i = raw.index(b"\xff\xda")
        scan = raw[i + 2 + int.from_bytes(raw[i + 2:i + 4], "big"):]
        if scan.endswith(b"\xff\xd9"):
            scan = scan[:-2]
        return bytes([1, h, w]) + scan
    except Exception:
        logger.exception("paid media thumbnail")
        return None


def _item_info(it: dict):
    inner = it["media"]
    return db.get_media_file(inner["id"]) if inner.get("id") else None


def _preview(it: dict) -> TL:
    info = _item_info(it)
    d = {"_": "messageExtendedMediaPreview"}
    if info is not None:
        w, h = info.get("w") or 0, info.get("h") or 0
        if w and h:
            d["w"], d["h"] = w, h
        if it["kind"] == "video":
            dur = 0
            for a in info.get("attributes") or []:
                if a.get("_") == "documentAttributeVideo":
                    dur = int(a.get("duration") or 0)
            d["video_duration"] = dur
        src = db.get_media_data(info["id"], thumb=True) if it["kind"] == "video" else db.get_media_data(info["id"])
        st = stripped_thumb(src) if src else None
        if st:
            d["thumb"] = TL.from_dict({"_": "photoStrippedSize", "type": "i", "bytes": st})
    return TL.from_dict(d)


def _full(it: dict, viewer_id) -> TL:
    inner_row = {"media": json.dumps(it["media"]), "media_kind": it["kind"]}
    return TL.from_dict({"_": "messageExtendedMedia", "media": _H.build_message_media_tl(inner_row, viewer_id)})


def media_tl(media: dict, row: dict, viewer_id):
    if media.get("t") != "paid_media":
        return None
    show = row.get("id") is None or revealed(row, viewer_id)
    items = [_full(it, viewer_id) if show else _preview(it) for it in media["items"]]
    return TL.from_dict({"_": "messageMediaPaidMedia", "stars_amount": media["stars"], "extended_media": items})


def personalize(msg, viewer_id: int) -> None:
    """In place: a message TL of an updates envelope built for the sender -> what ``viewer_id`` may see."""
    media = getattr(msg, "media", None)
    if getattr(media, "_", "") != "messageMediaPaidMedia" or not getattr(msg, "id", None):
        return
    row = db.get_message(msg.id)
    m = media_of(row) if row else None
    if m is None:
        return
    msg.media = media_tl(m, row, viewer_id)


def tx_extra(r, meta: dict) -> dict:
    """starsTransaction fields of paid-media ledger rows (called from gifts.tx_extra)."""
    out = {}
    if r["kind"] not in ("paid_media", "paid_media_in"):
        return out
    row = db.get_message(meta.get("msg_id") or 0)
    if row is None:
        return out
    out["msg_id"] = row["id"]
    m = media_of(row)
    if m is not None:
        uid = r["user_id"]
        out["extended_media"] = [_H.build_message_media_tl({"media": json.dumps(it["media"]), "media_kind": it["kind"]}, uid)
                                 for it in m["items"]]
        if m.get("payload") and r["kind"] == "paid_media":
            out["bot_payload"] = m["payload"].encode()
    return out


# ------------------------------------------------------------------ sending
def resolve(media, me: dict):
    """inputMediaPaidMedia -> (media dict, media_kind, rpc error)."""
    def bad(m, code=400):
        return None, None, err(code, m)
    stars = int(g(media, "stars_amount", 0))
    if not MIN_STARS <= stars <= MAX_STARS:
        return bad("STARS_INVALID")
    inner = list(g(media, "extended_media", None) or [])
    if not inner or len(inner) > MAX_ITEMS:
        return bad("MEDIA_INVALID")
    payload = g(media, "payload", None)
    if payload is not None and len(payload.encode() if isinstance(payload, str) else payload) > MAX_PAYLOAD:
        return bad("PAYLOAD_INVALID")
    items = []
    for im in inner:
        if getattr(im, "_", "") not in ("inputMediaUploadedPhoto", "inputMediaPhoto", "inputMediaUploadedDocument",
                                       "inputMediaDocument"):
            return bad("MEDIA_INVALID")
        d, kind, e = _H.resolve_input_media(im, me)
        if e is not None:
            return None, None, e
        if kind not in ("photo", "video"):
            return bad("MEDIA_INVALID")
        d = dict(d)
        d["ttl"] = None
        items.append({"media": d, "kind": kind})
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "replace")
    return {"t": "paid_media", "stars": stars, "payload": payload, "items": items}, "paid_media", None


def peer_error(me: dict, request):
    """Where paid media may be posted (checked before the media is consumed)."""
    r = _H.resolve_input_peer(request.obj.peer, me)
    if r is None:
        return err(400, "PEER_ID_INVALID")
    kind, target = r
    if kind == "chat":
        if target["kind"] == "broadcast":
            if not (target["creator_id"] == me["id"] or db.is_chat_admin(target["id"], me["id"])):
                return err(403, "CHAT_WRITE_FORBIDDEN")
            return None
        return None if me.get("bot") else err(400, "PEER_ID_INVALID")
    return None if me.get("bot") else err(400, "PEER_ID_INVALID")


# ------------------------------------------------------------------ buying
def _message_for(me, inv):
    r = _H.resolve_input_peer(inv.peer, me)
    if r is None:
        return None, "PEER_ID_INVALID"
    kind, target = r
    row = db.get_message(inv.msg_id)
    if row is None or media_of(row) is None:
        return None, "MESSAGE_ID_INVALID"
    if kind == "chat":
        if row.get("to_chat_id") != target["id"] or not db.is_chat_member(target["id"], me["id"]):
            return None, "MESSAGE_ID_INVALID"
    else:
        peer = target["id"]
        if row.get("to_chat_id") or {row["from_user_id"], row["to_user_id"]} != {me["id"], peer}:
            return None, "MESSAGE_ID_INVALID"
    return row, None


def _extended_update(row: dict, uid: int) -> TL:
    m = media_of(row)
    peer = (_H.peer_dict_for_chat(db.get_chat(row["to_chat_id"])) if row.get("to_chat_id")
            else {"_": "peerUser", "user_id": row["to_user_id"] if row["from_user_id"] == uid else row["from_user_id"]})
    return TL.from_dict({"_": "updateMessageExtendedMedia", "peer": TL.from_dict(peer), "msg_id": row["id"],
                         "extended_media": media_tl(m, row, uid).extended_media})


async def purchase(client, me, row: dict):
    """Debit the buyer, credit the seller, record it.  -> Updates for the buyer."""
    m = media_of(row)
    price = m["stars"]
    if revealed(row, me["id"]):
        raise ValueError("ALREADY_PURCHASED")
    if pay.balance_of(me["id"]) < price:
        raise ValueError("BALANCE_TOO_LOW")
    seller = seller_account(row)
    chan = row.get("to_chat_id") if seller < 0 else None
    meta = {"msg_id": row["id"]}
    if chan:
        meta["peer_channel"] = chan
    cid = secrets.token_hex(12)
    pay._add(me["id"], -price, "paid_media", 0 if chan else seller, "Paid media", meta=json.dumps(meta), tx_id=cid)
    pay._add(seller, price, "paid_media_in", me["id"], "Paid media",
             meta=json.dumps({"msg_id": row["id"]}), tx_id=cid + "i")
    _exec("INSERT INTO paid_media_purchases (msg_id, user_id, date, stars, tx_id) VALUES (?,?,?,?,?)",
          (row["id"], me["id"], _now(), price, cid))
    ups = [_extended_update(row, me["id"])]
    chat = db.get_chat(row["to_chat_id"]) if row.get("to_chat_id") else None
    users = _H.users_tl_for_ids({me["id"], row["from_user_id"]}, me)
    chats = [TL.from_dict(_H.chat_or_channel_tl(chat, me["id"]))] if chat else []
    env = TL.from_dict(_H.build_updates(ups, users, chats, _now()))
    sender = db.get_user(row["from_user_id"])
    if sender is not None and sender.get("bot"):
        try:
            qts = db.bump_global_qts()
            bup = TL.from_dict({"_": "updateBotPurchasedPaidMedia", "user_id": me["id"],
                                "payload": (m.get("payload") or ""), "qts": qts})
            await _PILT.push_to_users({sender["id"]}, TL.from_dict(
                _H.build_updates([bup], _H.users_tl_for_ids({me["id"], sender["id"]}, sender), [], _now())))
        except Exception:
            logger.exception("updateBotPurchasedPaidMedia")
    return env


def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    init_tables(db.get_conn())
    helpers.media_resolvers["inputMediaPaidMedia"] = resolve
    helpers.media_renderers.append(media_tl)

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    # ---- sending: peer rule before the media is consumed, forwards refused
    def wrap_send(orig):
        async def handler(client, request, session_id):
            me = helpers.current_user(client)
            if me is not None and getattr(request.obj.media, "_", "") == "inputMediaPaidMedia":
                e = peer_error(me, request)
                if e is not None:
                    return e
            return await orig(client, request, session_id)
        return handler

    def wrap_forward(orig):
        async def handler(client, request, session_id):
            for mid in request.obj.id:
                row = db.get_message(mid)
                if row is not None and media_of(row) is not None:
                    return err(400, "CHAT_FORWARDS_RESTRICTED")
            return await orig(client, request, session_id)
        return handler

    for name, fn in (("messages.sendMedia", wrap_send), ("messages.forwardMessages", wrap_forward)):
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = fn(chain[0])

    # ---- messages.getExtendedMedia
    async def get_extended_media(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        r = helpers.resolve_input_peer(request.obj.peer, me)
        if r is None:
            return err(400, "PEER_ID_INVALID")
        ups = []
        for mid in request.obj.id:
            row = db.get_message(mid)
            if row is None or media_of(row) is None:
                continue
            if r[0] == "chat" and row.get("to_chat_id") != r[1]["id"]:
                continue
            if r[0] == "user" and (row.get("to_chat_id") or {row["from_user_id"], row["to_user_id"]} != {me["id"], r[1]["id"]}):
                continue
            ups.append(_extended_update(row, me["id"]))
        chat = r[1] if r[0] == "chat" else None
        return TL.from_dict(helpers.build_updates(ups, helpers.users_tl_for_ids({me["id"]}, me),
                                                  [TL.from_dict(helpers.chat_or_channel_tl(chat, me["id"]))] if chat else [],
                                                  _now()))

    chain = pilt.handlers.get("messages.getExtendedMedia")
    if chain:
        chain[0] = get_extended_media
    else:
        pilt.on_message("messages.getExtendedMedia")(get_extended_media)

    # ---- payment forms (inputInvoiceMessage)
    inv = pilt.gift_invoice_handlers
    prev = {n: inv.get(n) for n in ("payments.getPaymentForm", "payments.validateRequestedInfo", "payments.sendStarsForm",
                                    "payments.sendPaymentForm")}

    def chain_to(name, fn):
        async def h(client, request, session_id):
            r = await fn(client, request, session_id)
            if r is not None:
                return r
            return await prev[name](client, request, session_id) if prev[name] else None
        inv[name] = h

    def is_mine(o):
        return getattr(o.invoice, "_", "") == "inputInvoiceMessage"

    async def get_form(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        if not is_mine(request.obj):
            return None
        row, bad = _message_for(me, request.obj.invoice)
        if bad:
            return err(400, bad)
        m = media_of(row)
        if revealed(row, me["id"]):
            return err(400, "ALREADY_PURCHASED" if row["from_user_id"] != me["id"] else "MEDIA_INVALID")
        fid = secrets.randbits(63) or 1
        _exec("INSERT INTO store_forms (form_id, user_id, spec, date) VALUES (?,?,?,?)",
              (fid, me["id"], json.dumps({"kind": "paid_media", "msg_id": row["id"], "total": m["stars"]}), _now()))
        sender = row["from_user_id"]
        return {"_": "payments.paymentFormStars", "form_id": fid, "bot_id": sender, "title": "Paid media",
                "description": f"Unlock {len(m['items'])} item(s)", "invoice": TL.from_dict({
                    "_": "invoice", "currency": "XTR", "flags": 0,
                    "prices": [TL.from_dict({"_": "labeledPrice", "label": "Paid media", "amount": m["stars"]})]}),
                "users": helpers.users_tl_for_ids([sender], me)}

    async def validate(client, request, session_id):
        if not is_mine(request.obj):
            return None
        me, e = need(client)
        if e:
            return e
        row, bad = _message_for(me, request.obj.invoice)
        return err(400, bad) if bad else {"_": "payments.validatedRequestedInfo"}

    async def pay_form(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        if not is_mine(o):
            return None
        f = _q("SELECT * FROM store_forms WHERE form_id=? AND user_id=?", (o.form_id, me["id"])).fetchone()
        if f is None:
            return err(400, "FORM_ID_INVALID")
        if f["paid"]:
            return err(400, "FORM_ALREADY_PAID")
        spec = json.loads(f["spec"])
        row, bad = _message_for(me, o.invoice)
        if bad:
            return err(400, bad)
        if spec.get("kind") != "paid_media" or spec["msg_id"] != row["id"]:
            return err(400, "FORM_ID_INVALID")
        cr = g(o, "credentials", None)
        if cr is not None and getattr(cr, "_", "") != "inputPaymentCredentialsStars":
            return err(400, "PAYMENT_PROVIDER_INVALID")
        if media_of(row)["stars"] != spec["total"]:
            return err(400, "FORM_ID_INVALID")           # the price was changed after the form was shown
        try:
            env = await purchase(client, me, row)
        except ValueError as ex:
            return err(400, str(ex))
        _exec("UPDATE store_forms SET paid=1 WHERE form_id=?", (o.form_id,))
        return {"_": "payments.paymentResult", "updates": env}

    chain_to("payments.getPaymentForm", get_form)
    chain_to("payments.validateRequestedInfo", validate)
    chain_to("payments.sendStarsForm", pay_form)
    chain_to("payments.sendPaymentForm", pay_form)
