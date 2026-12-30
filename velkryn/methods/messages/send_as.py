"""Send as another identity in a supergroup.

Identities offered by channels.getSendAs for a megagroup ``G`` (the account itself is always first):
  * ``G`` itself  - "anonymous admin": the creator, or an admin with the ``anonymous`` right;
  * the broadcast channel linked to ``G`` as its discussion group, when the account created / administers it.
A message sent as one of them is stored with ``messages.send_as_chat_id`` (the real author stays in ``from_user_id`` for
permissions, deletion, slowmode) and is shown with ``from_id = peerChannel``.  ``messages.saveDefaultSendAs`` is honoured
(sends without an explicit ``send_as`` use it).
"""
from __future__ import annotations

import velkryn.db as db

TABLE = "default_send_as"


def _is_admin_of(chat: dict, uid: int, need_anonymous: bool = False) -> bool:
    if chat.get("creator_id") == uid:
        return True
    rights = db.get_participant_admin_rights(chat["id"], uid)
    if rights is None:
        return False
    return bool(rights.get("anonymous")) if need_anonymous else True


def identities(me: dict, chat: dict) -> list[int]:
    """Chat ids the account may send as in `chat` (not counting itself)."""
    out: list[int] = []
    if chat.get("kind") != "megagroup":
        return out
    if _is_admin_of(chat, me["id"], need_anonymous=True):
        out.append(chat["id"])
    lid = chat.get("linked_chat_id")
    if lid:
        linked = db.get_chat(lid)
        if linked is not None and linked.get("kind") == "broadcast" and _is_admin_of(linked, me["id"]):
            out.append(linked["id"])
    return out


def get_default(me_id: int, chat_id: int):
    r = db.get_conn().execute(f"SELECT send_as_id FROM {TABLE} WHERE user_id=? AND peer_kind='chat' AND peer_id=?",
                              (me_id, chat_id)).fetchone()
    return r[0] if r else None


def resolve_target(me: dict, chat: dict, send_as):
    """InputPeer / None -> chat id to send as, 0 for the account itself; raises ValueError for a forbidden identity."""
    if send_as is None:
        d = get_default(me["id"], chat["id"])
        return d if d and d in identities(me, chat) else 0
    t = getattr(send_as, "_", "")
    if t == "inputPeerSelf" or (t == "inputPeerUser" and send_as.user_id == me["id"]):
        return 0
    if t == "inputPeerChannel" and send_as.channel_id in identities(me, chat):
        return send_as.channel_id
    raise ValueError("SEND_AS_PEER_INVALID")
