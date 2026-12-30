"""Send-time limits that used to be stored but never enforced: slowmode and join_to_send.

Installed like premium_gate: the guard wraps the first handler of every send method (not a separate chain entry, because
other modules call ``handlers[name][0]`` directly).

* slowmode: a non-admin member of a group with ``slowmode_seconds`` > 0 gets ``SLOWMODE_WAIT_<n>`` (420) when the previous
  message of theirs in that chat is younger than the interval.
* join_to_send: a non-member who is let into a discussion group only to comment is refused with
  ``CHAT_GUEST_SEND_FORBIDDEN`` when the group has ``join_to_send`` on.
"""
from __future__ import annotations

import time

from loguru import logger

import velkryn.db as db

METHODS = ("messages.sendMessage", "messages.sendMedia", "messages.sendMultiMedia",
           "messages.forwardMessages", "messages.sendInlineBotResult")


def _peer_of(obj):
    return getattr(obj, "peer", None) or getattr(obj, "to_peer", None)


ANTISPAM_BURST = (5, 10)        # more than 5 messages in 10 seconds
ANTISPAM_REPEAT = (3, 60)       # the same text more than 3 times in 60 seconds


def _antispam(me: dict, target: dict, obj) -> dict | None:
    """Megagroups with antispam on: flood (burst of messages) and repeated identical text from non-admins."""
    conn = db.get_conn()
    now = int(time.time())
    n, secs = ANTISPAM_BURST
    cnt = conn.execute("SELECT COUNT(*) FROM messages WHERE to_chat_id = ? AND from_user_id = ? AND date >= ?",
                       (target["id"], me["id"], now - secs)).fetchone()[0]
    if cnt >= n:
        return {"_": "rpc_error", "error_code": 420, "error_message": f"FLOOD_WAIT_{secs}"}
    text = (getattr(obj, "message", None) or "").strip()
    if text:
        n, secs = ANTISPAM_REPEAT
        cnt = conn.execute("SELECT COUNT(*) FROM messages WHERE to_chat_id = ? AND from_user_id = ? AND date >= ? "
                           "AND text = ?", (target["id"], me["id"], now - secs, text)).fetchone()[0]
        if cnt >= n:
            return {"_": "rpc_error", "error_code": 420, "error_message": f"FLOOD_WAIT_{secs}"}
    return None


def _is_voice_media(media) -> bool:
    """A voice note or a round video message (what the "Voice messages" privacy key covers)."""
    kind = getattr(media, "_", "")
    if kind == "inputMediaUploadedDocument":
        attrs = list(getattr(media, "attributes", None) or [])
    elif kind == "inputMediaDocument":
        info = db.get_media_file(getattr(getattr(media, "id", None), "id", 0))
        return any(a.get("voice") if a.get("_") == "documentAttributeAudio" else a.get("round_message")
                   for a in (info or {}).get("attributes") or [])
    else:
        return False
    for a in attrs:
        name = getattr(a, "_", "")
        if name == "documentAttributeAudio" and getattr(a, "voice", False):
            return True
        if name == "documentAttributeVideo" and getattr(a, "round_message", False):
            return True
    return False


def _voice_forbidden(me: dict, kind: str, target: dict, obj) -> dict | None:
    if kind != "user" or not target or target["id"] == me["id"]:
        return None
    media = getattr(obj, "media", None)
    items = [getattr(m, "media", None) for m in (getattr(obj, "multi_media", None) or [])]
    if not any(m is not None and _is_voice_media(m) for m in [media, *items]):
        return None
    if db.check_privacy(target["id"], "VoiceMessages", me["id"]):
        return None
    return {"_": "rpc_error", "error_code": 403, "error_message": "VOICE_MESSAGES_FORBIDDEN"}


def check(me: dict, kind: str, target: dict, obj=None) -> dict | None:
    """Error dict if `me` may not send to this chat right now, else None."""
    bad = _voice_forbidden(me, kind, target, obj)
    if bad is not None:
        return bad
    if kind != "chat" or not target:
        return None
    if target.get("creator_id") == me["id"] or db.is_chat_admin(target["id"], me["id"]):
        return None
    if target.get("antispam") and target.get("kind") == "megagroup":
        bad = _antispam(me, target, obj)
        if bad is not None:
            return bad
    if target.get("join_to_send") and not db.is_chat_member(target["id"], me["id"]):
        return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_GUEST_SEND_FORBIDDEN"}
    secs = int(target.get("slowmode_seconds") or 0)
    if secs > 0:
        row = db.get_conn().execute(
            "SELECT MAX(date) FROM messages WHERE to_chat_id = ? AND from_user_id = ? "
            "AND (action_type IS NULL OR action_type = '')", (target["id"], me["id"])).fetchone()
        last = row[0] if row and row[0] else 0
        wait = last + secs - int(time.time())
        if wait > 0:
            return {"_": "rpc_error", "error_code": 420, "error_message": f"SLOWMODE_WAIT_{wait}"}
    return None


def install(pilt, current_user, resolve_input_peer) -> None:
    import velkryn.methods.messages.send_as as send_as

    def make(orig):
        async def limited(client, request, session_id):
            as_chat = 0
            try:
                me = current_user(client)
                peer = _peer_of(request.obj)
                if me is not None and peer is not None:
                    resolved = resolve_input_peer(peer, me)
                    if resolved is not None:
                        err = check(me, *resolved, obj=request.obj)
                        if err is not None:
                            return err
                        if resolved[0] == "chat":
                            try:
                                as_chat = send_as.resolve_target(me, resolved[1], getattr(request.obj, "send_as", None))
                            except ValueError as ex:
                                return {"_": "rpc_error", "error_code": 400, "error_message": str(ex)}
            except Exception:
                logger.exception("send limits check failed")
            token = db.SEND_AS.set(as_chat or None)
            try:
                return await orig(client, request, session_id)
            finally:
                db.SEND_AS.reset(token)
        limited.__wrapped__ = orig
        return limited

    n = 0
    for name in METHODS:
        chain = pilt.handlers.get(name)
        if chain:
            chain[0] = make(chain[0])
            n += 1
    logger.info("Send limits installed for {n} methods", n=n)
