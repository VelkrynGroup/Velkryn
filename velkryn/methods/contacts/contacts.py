"""Contacts: RPC layer. Every `contacts.*` method of the schema.

  address book   getContacts getContactIDs getStatuses importContacts
                 deleteContacts deleteByPhones addContact acceptContact
                 updateContactNote getSaved resetSaved
  blocking       block unblock getBlocked setBlocked blockFromReplies
  lookup         search resolveUsername resolvePhone
  top peers      getTopPeers resetTopPeerRating toggleTopPeers
  sharing        exportContactToken importContactToken
  misc           editCloseFriends getLocated getSponsoredPeers
  (getBirthdays lives in chat_settings.py next to the birthday storage)

Storage: velkryn/methods/db/contacts_db.py. Helpers that live in __main__'s closure are
injected by `register`. `user_overlay` is what makes the user objects the
viewer receives carry `contact`/`mutual_contact`, the name the viewer saved,
the phone, and the online status.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

import re
import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.contacts_db as kdb
from velkryn.tl import TL

_H = None
OK = {"_": "boolTrue"}
NO = {"_": "boolFalse"}

ONLINE_WINDOW = 300          # seconds a session counts as "online" after activity
_seen_throttle: dict[int, int] = {}
_offline_cache: dict[int, bool] = {}   # user_id -> explicitly set offline via account.updateStatus
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{2,31}$")

_TOP_CATEGORY_CTOR = {
    "correspondents": "topPeerCategoryCorrespondents",
    "bots_pm": "topPeerCategoryBotsPM",
    "bots_inline": "topPeerCategoryBotsInline",
    "phone_calls": "topPeerCategoryPhoneCalls",
    "forward_users": "topPeerCategoryForwardUsers",
    "forward_chats": "topPeerCategoryForwardChats",
    "groups": "topPeerCategoryGroups",
    "channels": "topPeerCategoryChannels",
    "bots_app": "topPeerCategoryBotsApp",
    "bots_guest_chat": "topPeerCategoryBotsGuestChat",   # layer 225
}
_CTOR_TO_CATEGORY = {v: k for k, v in _TOP_CATEGORY_CTOR.items()}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


# ---------------------------------------------------------------------------
# presence
# ---------------------------------------------------------------------------

def touch(user_id: int) -> None:
    """Remember that `user_id` was active just now (throttled to 1 write/min)."""
    now = int(time.time())
    if now - _seen_throttle.get(user_id, 0) < 60:
        return
    _seen_throttle[user_id] = now
    try:
        # A user who chose to appear offline keeps the "last seen" they went offline with.
        if _is_offline(user_id):
            return
        kdb.touch_last_seen(user_id, now)
    except Exception:
        logger.exception("touch_last_seen failed")


def _is_offline(user_id: int) -> bool:
    v = _offline_cache.get(user_id)
    if v is None:
        v = _offline_cache[user_id] = kdb.is_presence_offline(user_id)
    return v


async def set_presence(client, me: dict, offline: bool) -> None:
    """account.updateStatus: remember the choice and tell everyone who can see `me`."""
    now = int(time.time())
    kdb.set_presence_offline(me["id"], offline, now)
    _offline_cache[me["id"]] = offline
    _seen_throttle[me["id"]] = now
    try:
        viewers = set(db.get_known_peer_user_ids(me["id"]))
    except Exception:
        logger.exception("presence: known peers lookup failed")
        return
    viewers.discard(me["id"])
    for vid in viewers:
        st = user_status_dict(me, vid)
        if st is None:
            continue
        upd = TL.from_dict({"_": "updateUserStatus", "user_id": me["id"], "status": TL.from_dict(st)})
        try:
            await client.server.push_to_users(
                {vid}, TL.from_dict({"_": "updateShort", "update": upd, "date": now}), exclude_client=client)
        except Exception:
            logger.exception("presence: push to {v} failed", v=vid)


def user_status_dict(u: dict, viewer_id: int | None, online_ids=None) -> dict | None:
    """UserStatus of `u` as `viewer_id` may see it, or None for no status."""
    if viewer_id is None or viewer_id == u["id"]:
        return None
    if not db.check_privacy(u["id"], "StatusTimestamp", viewer_id):
        return {"_": "userStatusRecently"}
    now = int(time.time())
    last = kdb.get_last_seen(u["id"])
    if _is_offline(u["id"]):
        return {"_": "userStatusOffline", "was_online": last or now}
    live = False
    if _H is not None:
        try:
            live = any(_H.live_clients(k) for k in db.get_sessions_for_user(u["id"]))
        except Exception:
            live = False
    if live:
        return {"_": "userStatusOnline", "expires": now + ONLINE_WINDOW}
    if not last:
        return {"_": "userStatusEmpty"}
    if now - last < ONLINE_WINDOW:
        return {"_": "userStatusOnline", "expires": last + ONLINE_WINDOW}
    return {"_": "userStatusOffline", "was_online": last}


def user_overlay(u: dict, viewer_id: int | None) -> dict:
    """Per-viewer fields for a `user` object (merged over to_tl_user's dict)."""
    if viewer_id is None or viewer_id == u["id"]:
        return {}
    out: dict = {}
    row = kdb.get_contact(viewer_id, u["id"])
    if row is not None:
        out["contact"] = True
        out["mutual_contact"] = kdb.is_contact(u["id"], viewer_id)
        out["first_name"] = row["first_name"] or u["first_name"]
        out["last_name"] = (row["last_name"] if row["first_name"] or row["last_name"] else u["last_name"]) or None
        # A contact whose phone the owner hides is still shown with the
        # number the viewer typed in themselves.
        if row["phone"] and not db.check_privacy(u["id"], "PhoneNumber", viewer_id):
            out["phone"] = kdb.normalize_phone(row["phone"])
    if kdb.phone_visible_via_exception(u["id"], viewer_id):
        out["phone"] = u["phone"]
    if kdb.is_close_friend(viewer_id, u["id"]):
        out["close_friend"] = True
    if db.is_peer_stories_hidden(viewer_id, u["id"]):
        out["stories_hidden"] = True
    st = user_status_dict(u, viewer_id)
    if st is not None:
        out["status"] = TL.from_dict(st)
    return out


def full_user_extras(me: dict, target: dict) -> dict:
    """Extra userFull fields: the contact note, close-friend flag, stories block."""
    out: dict = {}
    row = kdb.get_contact(me["id"], target["id"])
    note = kdb.parse_note(row)
    if note and note.get("text"):
        out["note"] = TL.from_dict({
            "_": "textWithEntities",
            "text": note["text"],
            "entities": [TL.from_dict(e) for e in note.get("entities") or []],
        })
    out["blocked_my_stories_from"] = kdb.is_stories_blocked(me["id"], target["id"]) or None
    return out


def peer_settings_dict(me: dict, target: dict) -> dict:
    """PeerSettings the viewer sees on the top bar of a private chat."""
    s = {"_": "peerSettings"}
    if target["id"] == me["id"]:
        return s
    from velkryn.methods.messages import messages_ext as _mx  # local: messages_ext imports this module
    if _mx.peer_bar_hidden(me["id"], "user", target["id"]):
        return s
    is_contact = kdb.is_contact(me["id"], target["id"])
    if not is_contact:
        s["add_contact"] = True
        s["block_contact"] = not db.is_blocked(me["id"], target["id"])
        theirs = kdb.get_contact(target["id"], me["id"])
        if theirs is not None and theirs["share_phone"]:
            s["share_contact"] = True
    return s


# ---------------------------------------------------------------------------
# top peers hook (called by message-sending handlers)
# ---------------------------------------------------------------------------

def bump_for_message(sender_id: int, peer_kind: str, peer_id: int, chat_kind: str | None = None) -> None:
    try:
        if peer_kind == "user":
            if peer_id != sender_id:
                kdb.auto_add_on_first_message(sender_id, peer_id)
                kdb.bump_top_peer(sender_id, "correspondents", "user", peer_id)
        elif chat_kind == "broadcast":
            kdb.bump_top_peer(sender_id, "channels", "chat", peer_id)
        else:
            kdb.bump_top_peer(sender_id, "groups", "chat", peer_id)
    except Exception:
        logger.exception("top peer bump failed")


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def utl(u, me):
        return TL.from_dict(helpers.to_tl_user(u, self_flag=(u["id"] == me["id"]), viewer_id=me["id"]))

    def users_tl(ids, me):
        out, seen = [], set()
        for uid in ids:
            if uid in seen:
                continue
            seen.add(uid)
            u = db.get_user(uid)
            if u is not None:
                out.append(utl(u, me))
        return out

    def peer_user(uid):
        return TL.from_dict({"_": "peerUser", "user_id": uid})

    def note_from_tl(n) -> dict | None:
        if n is None:
            return None
        text = g(n, "text", "") or ""
        if not text:
            return None
        ents = [e._get_recursive_dict() if isinstance(e, TL) else e for e in (g(n, "entities", []) or [])]
        return {"text": text, "entities": ents}

    def resolve_user_input(inp, me):
        """InputUser -> user row, validating access_hash like a real server."""
        if inp is None:
            return None
        if inp._ == "inputUserSelf":
            return me
        if inp._ == "inputUser":
            u = db.get_user(inp.user_id)
            if u is None:
                return None
            ah = g(inp, "access_hash", None)
            if u["id"] != me["id"] and not ah_mod.check(ah_mod.USER, u["id"], ah or 0, me["id"]) \
                    and not db.viewer_knows_user(me["id"], u["id"]):
                return None
            return u
        return None

    def resolve_peer_user(inp, me):
        if inp is None:
            return None
        if inp._ == "inputPeerSelf":
            return me
        if inp._ == "inputPeerUser":
            u = db.get_user(inp.user_id)
            if u is None:
                return None
            ah = g(inp, "access_hash", None)
            if u["id"] != me["id"] and not ah_mod.check(ah_mod.USER, u["id"], ah or 0, me["id"]) \
                    and not db.viewer_knows_user(me["id"], u["id"]):
                return None
            return u
        return None

    async def push(client, user_ids, updates, users=(), include_self=False):
        user_ids = {u for u in user_ids if u is not None}
        if not user_ids or not updates:
            return
        env = TL.from_dict({"_": "updates", "updates": updates, "users": list(users), "chats": [],
                            "date": int(time.time()), "seq": 0})
        try:
            await client.server.push_to_users(user_ids, env, exclude_client=None if include_self else client,
                                               exclude_same_session=not include_self)
        except Exception:
            logger.exception("contacts push failed")

    def contact_updates(me, targets):
        """Updates describing a changed address book entry for each target."""
        ups = []
        for t in targets:
            ups.append(TL.from_dict({"_": "updatePeerSettings", "peer": peer_user(t["id"]),
                                     "settings": TL.from_dict(peer_settings_dict(me, t))}))
        return ups

    async def announce_contacts(client, me, targets):
        """Return an `updates` envelope for the caller and push the same to
        the caller's other sessions."""
        users = [utl(t, me) for t in targets]
        ups = contact_updates(me, targets) + [
            TL.from_dict({"_": "updateUser", "user_id": t["id"]}) for t in targets
        ]
        env = {"_": "updates", "updates": ups, "users": users, "chats": [],
               "date": int(time.time()), "seq": 0}
        await push(client, {me["id"]}, ups, users)
        return env

    # ======================= address book ===================================

    @on("contacts.getContacts")
    async def get_contacts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        kdb.promote_saved(me["id"])
        kdb.seed_dialog_partners(me["id"])
        ids = kdb.contact_ids(me["id"])
        h = kdb.telegram_hash(ids)
        client_hash = g(request.obj, "hash", 0) or 0
        if client_hash and client_hash == h:
            return {"_": "contacts.contactsNotModified"}
        return {
            "_": "contacts.contacts",
            "contacts": [
                TL.from_dict({"_": "contact", "user_id": cid, "mutual": kdb.is_contact(cid, me["id"])})
                for cid in ids
            ],
            "saved_count": len(kdb.list_saved(me["id"])),
            "users": users_tl(ids, me),
        }

    @on("contacts.getContactIDs")
    async def get_contact_ids(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        kdb.promote_saved(me["id"])
        kdb.seed_dialog_partners(me["id"])
        return {"_": "vector", "data": kdb.contact_ids(me["id"])}

    @on("contacts.getStatuses")
    async def get_statuses(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        out = []
        kdb.seed_dialog_partners(me["id"])
        for cid in kdb.contact_ids(me["id"]):
            u = db.get_user(cid)
            if u is None:
                continue
            st = user_status_dict(u, me["id"]) or {"_": "userStatusEmpty"}
            out.append(TL.from_dict({"_": "contactStatus", "user_id": cid, "status": TL.from_dict(st)}))
        return {"_": "vector", "data": out}

    @on("contacts.importContacts")
    async def import_contacts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        items = list(g(request.obj, "contacts", []) or [])
        imported, users, touched, retry = [], [], [], []
        budget = kdb.MAX_CONTACTS - kdb.count_contacts(me["id"])
        for c in items:
            client_id = g(c, "client_id", 0)
            first = (g(c, "first_name", "") or "").strip()
            last = (g(c, "last_name", "") or "").strip()
            phone = g(c, "phone", "") or ""
            digits = kdb.normalize_phone(phone)
            if not digits or not (first or last):
                continue
            note = note_from_tl(g(c, "note", None))
            target = kdb.find_user_by_phone(digits)
            if target is not None and target["id"] != me["id"] and \
                    not db.check_privacy(target["id"], "AddedByPhone", me["id"]):
                target = None       # "Who can find me by my number": not matched, kept in the phonebook only
            if target is None:
                kdb.save_phonebook(me["id"], digits, first, last, note)
                continue
            if target["id"] == me["id"]:
                continue
            if not kdb.is_contact(me["id"], target["id"]):
                if budget <= 0:
                    retry.append(client_id)
                    continue
                budget -= 1
            kdb.upsert_contact(me["id"], target["id"], first, last, digits, note, keep_note=note is None)
            imported.append(TL.from_dict({"_": "importedContact", "user_id": target["id"], "client_id": client_id}))
            touched.append(target)
        users = [utl(t, me) for t in touched]
        if touched:
            await push(client, {me["id"]},
                       [TL.from_dict({"_": "updateUser", "user_id": t["id"]}) for t in touched], users)
            for t in touched:  # their view of me (mutual flag, my stories) changes too
                await helpers.push_user_changed(client, me, viewer_ids={t["id"]}, include_own=False)
                await helpers.sync_story_visibility(client, me, {t["id"]})
        return {
            "_": "contacts.importedContacts",
            "imported": imported,
            "popular_invites": [],
            "retry_contacts": retry,
            "users": users,
        }

    @on("contacts.addContact")
    async def add_contact(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = resolve_user_input(request.obj.id, me)
        if target is None or target["id"] == me["id"]:
            return err(400, "CONTACT_ID_INVALID")
        first = (g(request.obj, "first_name", "") or "").strip()
        last = (g(request.obj, "last_name", "") or "").strip()
        if not first and not last:
            return err(400, "CONTACT_NAME_EMPTY")
        if not kdb.is_contact(me["id"], target["id"]) and kdb.count_contacts(me["id"]) >= kdb.MAX_CONTACTS:
            return err(400, "CONTACTS_TOO_MANY")
        note_obj = g(request.obj, "note", None)
        phone = g(request.obj, "phone", "") or target["phone"]
        kdb.upsert_contact(
            me["id"], target["id"], first, last, phone,
            note_from_tl(note_obj), share_phone=bool(g(request.obj, "add_phone_privacy_exception", False)),
            keep_note=note_obj is None,
        )
        # The other side learns that my phone may be visible / they can add me back.
        theirs = TL.from_dict({"_": "updatePeerSettings", "peer": peer_user(me["id"]),
                               "settings": TL.from_dict(peer_settings_dict(target, me))})
        await push(client, {target["id"]}, [theirs, TL.from_dict({"_": "updateUser", "user_id": me["id"]})],
                   [TL.from_dict(helpers.to_tl_user(me, viewer_id=target["id"]))], include_self=True)
        # my "contacts"-only stories become visible to them
        await helpers.sync_story_visibility(client, me, {target["id"]})
        return await announce_contacts(client, me, [target])

    @on("contacts.acceptContact")
    async def accept_contact(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        other = resolve_user_input(request.obj.id, me)
        if other is None or other["id"] == me["id"]:
            return err(400, "CONTACT_ID_INVALID")
        theirs = kdb.get_contact(other["id"], me["id"])
        if theirs is None or not theirs["share_phone"]:
            return err(400, "CONTACT_REQ_MISSING")
        kdb.upsert_contact(me["id"], other["id"], other["first_name"], other["last_name"], other["phone"])
        await helpers.push_user_changed(client, me, viewer_ids={other["id"]}, include_own=False)
        await helpers.sync_story_visibility(client, me, {other["id"]})
        return await announce_contacts(client, me, [other])

    @on("contacts.deleteContacts")
    async def delete_contacts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        targets = []
        for inp in g(request.obj, "id", []) or []:
            t = resolve_user_input(inp, me)
            if t is None or t["id"] == me["id"]:
                return err(400, "CONTACT_ID_INVALID")
            targets.append(t)
        removed = set(kdb.delete_contacts(me["id"], [t["id"] for t in targets]))
        targets = [t for t in targets if t["id"] in removed]
        for t in targets:  # they no longer see me as a mutual contact / my contacts-only stories
            await helpers.push_user_changed(client, me, viewer_ids={t["id"]}, include_own=False)
            await helpers.sync_story_visibility(client, me, {t["id"]})
        return await announce_contacts(client, me, targets)

    @on("contacts.deleteByPhones")
    async def delete_by_phones(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        phones = list(g(request.obj, "phones", []) or [])
        ids = []
        for p in phones:
            u = kdb.find_user_by_phone(p)
            if u is not None:
                ids.append(u["id"])
        # also entries saved under a phone the user typed in themselves
        digits = {kdb.normalize_phone(p) for p in phones}
        for row in kdb.list_contacts(me["id"]):
            if kdb.normalize_phone(row["phone"]) in digits and row["contact_id"] not in ids:
                ids.append(row["contact_id"])
        removed = kdb.delete_contacts(me["id"], ids)
        saved = kdb.delete_saved_phones(me["id"], phones)
        if removed:
            users = users_tl(removed, me)
            await push(client, {me["id"]},
                       [TL.from_dict({"_": "updateUser", "user_id": i}) for i in removed], users)
            for i in removed:
                await helpers.push_user_changed(client, me, viewer_ids={i}, include_own=False)
                await helpers.sync_story_visibility(client, me, {i})
        return OK if (removed or saved) else NO

    @on("contacts.updateContactNote")
    async def update_contact_note(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = resolve_user_input(request.obj.id, me)
        if target is None or not kdb.is_contact(me["id"], target["id"]):
            return err(400, "CONTACT_ID_INVALID")
        kdb.set_note(me["id"], target["id"], note_from_tl(g(request.obj, "note", None)))
        await push(client, {me["id"]}, [TL.from_dict({"_": "updateUser", "user_id": target["id"]})],
                   [utl(target, me)])
        return OK

    @on("contacts.getSaved")
    async def get_saved(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        kdb.promote_saved(me["id"])
        return {
            "_": "vector",
            "data": [
                TL.from_dict({"_": "savedPhoneContact", "phone": s["phone"], "first_name": s["first_name"],
                              "last_name": s["last_name"], "date": s["date"]})
                for s in kdb.list_saved(me["id"])
            ],
        }

    @on("contacts.resetSaved")
    async def reset_saved(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        kdb.reset_saved(me["id"])
        return OK

    @on("contacts.editCloseFriends")
    async def edit_close_friends(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        ids = list(g(request.obj, "id", []) or [])
        for uid in ids:
            if db.get_user(uid) is None:
                return err(400, "USER_ID_INVALID")
        added, removed = kdb.set_close_friends(me["id"], ids)
        changed = added | removed
        # `close_friend` flag on those users for my other devices ...
        for uid in changed:
            u = db.get_user(uid)
            if u is not None:
                await helpers.push_user_changed(client, u, viewer_ids={me["id"]}, include_own=False)
        # ... and what they can see of my close-friends stories, right now
        await helpers.sync_story_visibility(client, me, changed)
        return OK

    # ======================= blocking =======================================

    def stories_only(request) -> bool:
        return bool(g(request.obj, "my_stories_from", False))

    def blocked_update(target_id: int, blocked: bool, stories: bool):
        fields = {"_": "updatePeerBlocked", "peer_id": peer_user(target_id)}
        if blocked:
            fields["blocked_my_stories_from" if stories else "blocked"] = True
        return TL.from_dict(fields)

    async def apply_block(client, me, target, block: bool, stories: bool):
        if stories:
            (kdb.block_stories if block else kdb.unblock_stories)(me["id"], target["id"])
        else:
            (db.block_user if block else db.unblock_user)(me["id"], target["id"])
            if block:
                kdb.unblock_stories(me["id"], target["id"])
        await push(client, {me["id"]}, [blocked_update(target["id"], block, stories)])
        # a blocked / hidden viewer loses my stories at once (and gets them back on unblock)
        await helpers.sync_story_visibility(client, me, {target["id"]})

    @on("contacts.block")
    async def block(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = resolve_peer_user(request.obj.id, me)
        if target is None or target["id"] == me["id"]:
            return err(400, "USER_ID_INVALID")
        await apply_block(client, me, target, True, stories_only(request))
        return OK

    @on("contacts.unblock")
    async def unblock(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = resolve_peer_user(request.obj.id, me)
        if target is None:
            return err(400, "USER_ID_INVALID")
        await apply_block(client, me, target, False, stories_only(request))
        return OK

    @on("contacts.getBlocked")
    async def get_blocked(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        offset = max(0, g(request.obj, "offset", 0) or 0)
        limit = g(request.obj, "limit", 100) or 100
        limit = max(1, min(limit, 200))
        if stories_only(request):
            rows = kdb.list_blocked_stories(me["id"], offset, limit)
            total = kdb.count_blocked_stories(me["id"])
        else:
            rows = db.get_blocked_users(me["id"], offset, limit)
            total = db.count_blocked_users(me["id"])
        blocked = [
            TL.from_dict({"_": "peerBlocked", "peer_id": peer_user(r["peer_id"]), "date": r["date"]})
            for r in rows
        ]
        users = users_tl([r["peer_id"] for r in rows], me)
        if offset + len(rows) >= total:
            return {"_": "contacts.blocked", "blocked": blocked, "chats": [], "users": users}
        return {"_": "contacts.blockedSlice", "count": total, "blocked": blocked, "chats": [], "users": users}

    @on("contacts.setBlocked")
    async def set_blocked(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        stories = stories_only(request)
        limit = g(request.obj, "limit", 0) or 0
        wanted = []
        for inp in g(request.obj, "id", []) or []:
            t = resolve_peer_user(inp, me)
            if t is None or t["id"] == me["id"]:
                return err(400, "USER_ID_INVALID")
            if t["id"] not in [w["id"] for w in wanted]:
                wanted.append(t)
        if limit > 0:
            wanted = wanted[:limit]
        want_ids = {t["id"] for t in wanted}
        current = (
            [r["peer_id"] for r in kdb.list_blocked_stories(me["id"], 0, 100000)] if stories
            else [r["peer_id"] for r in db.get_blocked_users(me["id"], 0, 100000)]
        )
        for pid in current:
            if pid not in want_ids:
                t = db.get_user(pid)
                if t is not None:
                    await apply_block(client, me, t, False, stories)
        for t in wanted:
            await apply_block(client, me, t, True, stories)
        return OK

    @on("contacts.blockFromReplies")
    async def block_from_replies(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        msg_id = g(request.obj, "msg_id", 0)
        row = db.get_message(msg_id) if msg_id else None
        if row is None:
            return err(400, "MSG_ID_INVALID")
        sender = db.get_user(row["from_user_id"])
        if sender is None or sender["id"] == me["id"]:
            return err(400, "MSG_ID_INVALID")
        await apply_block(client, me, sender, True, False)
        update_list, chats = [], []
        now = int(time.time())
        if g(request.obj, "delete_message", False):
            chat = db.get_chat(row["to_chat_id"]) if row["to_chat_id"] is not None else None
            deleted = db.delete_messages(me["id"], [msg_id])
            if deleted:
                if chat is not None and chat["kind"] in ("megagroup", "broadcast"):
                    pts = db.bump_chat_pts(chat["id"])
                    update_list.append(TL.from_dict({
                        "_": "updateDeleteChannelMessages", "channel_id": chat["id"],
                        "messages": [msg_id], "pts": pts, "pts_count": 1}))
                    chats = [TL.from_dict(helpers.to_tl_channel(chat, me["id"]))]
                else:
                    update_list.append(TL.from_dict({
                        "_": "updateDeleteMessages", "messages": [msg_id], "pts": 0, "pts_count": 1}))
        users = [utl(sender, me)]
        if update_list:
            return await helpers.sync_updates(client, update_list, users, chats, now)
        return helpers.build_updates([], users, chats, now)

    # ======================= lookup =========================================

    def clean_username(raw) -> str:
        return (raw or "").strip().lstrip("@")

    @on("contacts.resolveUsername")
    async def resolve_username(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        name = clean_username(g(request.obj, "username", ""))
        if not name or not _USERNAME_RE.match(name):
            return err(400, "USERNAME_INVALID")
        target = db.get_user_by_username(name)
        if target is None:
            from velkryn.methods.bots import bots as _bots
            target = _bots.user_by_extra_username(name)
        if target is not None:
            u = utl(target, me)
            return {"_": "contacts.resolvedPeer", "peer": peer_user(target["id"]), "chats": [], "users": [u]}
        chat = db.get_chat_by_username(name)
        if chat is not None:
            me_id = me["id"] if me is not None else 0
            return {
                "_": "contacts.resolvedPeer",
                "peer": TL.from_dict(helpers.peer_dict_for_chat(chat)),
                "chats": [TL.from_dict(helpers.chat_or_channel_tl(chat, me_id))],
                "users": [],
            }
        return err(400, "USERNAME_NOT_OCCUPIED")

    @on("contacts.resolvePhone")
    async def resolve_phone(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        phone = g(request.obj, "phone", "")
        if not kdb.normalize_phone(phone):
            return err(400, "PHONE_NOT_OCCUPIED")
        target = kdb.find_user_by_phone(phone)
        if target is None:
            return err(400, "PHONE_NOT_OCCUPIED")
        if target["id"] != me["id"]:
            # "find me by number" is open unless the owner set an explicit PhoneNumber rule
            # "find me by number" is open unless the owner set an explicit PhoneNumber rule; AddedByPhone can close it
            allowed = db.check_privacy(target["id"], "AddedByPhone", me["id"]) and (
                db.get_privacy_rule(target["id"], "PhoneNumber") is None
                or db.check_privacy(target["id"], "PhoneNumber", me["id"])
                or kdb.is_contact(me["id"], target["id"])
                or kdb.phone_visible_via_exception(target["id"], me["id"]))
            if not allowed:
                return err(400, "PHONE_NOT_OCCUPIED")
        return {"_": "contacts.resolvedPeer", "peer": peer_user(target["id"]), "chats": [],
                "users": [utl(target, me)]}

    @on("contacts.search")
    async def search(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        q = (g(request.obj, "q", "") or "").strip()
        limit = max(1, min(g(request.obj, "limit", 20) or 20, 100))
        empty = {"_": "contacts.found", "my_results": [], "results": [], "chats": [], "users": []}
        if not q:
            return empty
        needle = q.lstrip("@").lower()
        if not needle:
            return empty

        def user_matches(u, row):
            names = [u["first_name"], u["last_name"], u["username"] or ""]
            if row is not None:
                names += [row["first_name"], row["last_name"]]
            full = " ".join(n for n in names[:2] if n)
            hay = [n.lower() for n in names if n] + [full.lower()]
            return any(h.startswith(needle) or f" {needle}" in f" {h}" for h in hay)

        my_users, seen = [], set()
        kdb.seed_dialog_partners(me["id"])
        candidates = list(kdb.contact_ids(me["id"]))
        candidates += [r["peer_id"] for r in db.get_dialogs(me["id"])]
        for uid in candidates:
            if uid in seen or uid == me["id"]:
                continue
            seen.add(uid)
            u = db.get_user(uid)
            if u is not None and user_matches(u, kdb.get_contact(me["id"], uid)):
                my_users.append(u)
        my_users = my_users[:limit]

        my_chats = []
        for r in db.get_user_chats(me["id"]):
            c = db.get_chat(r["chat_id"])
            if c is None:
                continue
            if needle in (c["title"] or "").lower() or (c.get("username") and c["username"].lower().startswith(needle)):
                my_chats.append(c)
        my_chats = my_chats[:limit]

        results_users, results_chats = [], []
        if len(needle) >= 3:
            for u in kdb.search_users_global(needle, me["id"], limit):
                if u["id"] in seen or db.is_blocked(u["id"], me["id"]):
                    continue
                results_users.append(u)
            my_chat_ids = {c["id"] for c in my_chats}
            for c in kdb.search_public_chats(needle, limit):
                if c["id"] not in my_chat_ids:
                    results_chats.append(c)

        # layer 227: contacts.search got `broadcasts` (only channels) and `bots` (only bots) filters
        only_broadcasts = bool(g(request.obj, "broadcasts", False))
        only_bots = bool(g(request.obj, "bots", False))
        if only_broadcasts or only_bots:
            def _keep_user(u):
                return only_bots and bool(u.get("bot"))

            def _keep_chat(c):
                return only_broadcasts and c.get("kind") == "broadcast"

            my_users = [u for u in my_users if _keep_user(u)]
            results_users = [u for u in results_users if _keep_user(u)]
            my_chats = [c for c in my_chats if _keep_chat(c)]
            results_chats = [c for c in results_chats if _keep_chat(c)]

        users_out = users_tl([u["id"] for u in my_users + results_users], me)
        chats_out = [TL.from_dict(helpers.chat_or_channel_tl(c, me["id"])) for c in my_chats + results_chats]
        return {
            "_": "contacts.found",
            "my_results": [peer_user(u["id"]) for u in my_users]
                          + [TL.from_dict(helpers.peer_dict_for_chat(c)) for c in my_chats],
            "results": [peer_user(u["id"]) for u in results_users]
                       + [TL.from_dict(helpers.peer_dict_for_chat(c)) for c in results_chats],
            "chats": chats_out,
            "users": users_out,
        }

    # ======================= top peers ======================================

    def requested_categories(obj) -> list[str]:
        flags = [
            ("correspondents", "correspondents"), ("bots_pm", "bots_pm"), ("bots_inline", "bots_inline"),
            ("phone_calls", "phone_calls"), ("forward_users", "forward_users"),
            ("forward_chats", "forward_chats"), ("groups", "groups"), ("channels", "channels"),
            ("bots_app", "bots_app"), ("bots_guestchat", "bots_guest_chat"),  # layer 225: flags.17
        ]
        return [cat for attr, cat in flags if g(obj, attr, False)]

    def with_guest_chat(cats: list[str], client) -> list[str]:
        """topPeerCategoryBotsGuestChat exists from layer 225 only; the request asks for it with its own ``bots_guestchat`` flag."""
        if (getattr(client, "layer", None) or 0) < 225:
            return [c for c in cats if c != "bots_guest_chat"]
        return cats

    @on("contacts.getTopPeers")
    async def get_top_peers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        if not kdb.top_peers_enabled(me["id"]):
            return {"_": "contacts.topPeersDisabled"}
        offset = max(0, g(request.obj, "offset", 0) or 0)
        limit = max(1, min(g(request.obj, "limit", 50) or 50, 200))
        cats = with_guest_chat(requested_categories(request.obj), client)
        blocks, user_ids, chats = [], [], {}
        sig = []
        for cat in cats:
            total, items = kdb.list_top_peers(me["id"], cat, offset, limit)
            peers = []
            for it in items:
                if it["peer_kind"] == "user":
                    u = db.get_user(it["peer_id"])
                    if u is None or db.is_blocked(me["id"], u["id"]):
                        continue
                    user_ids.append(u["id"])
                    peers.append(TL.from_dict({"_": "topPeer", "peer": peer_user(u["id"]),
                                               "rating": float(it["rating"])}))
                    sig.append(u["id"])
                else:
                    c = db.get_chat(it["peer_id"])
                    if c is None:
                        continue
                    chats[c["id"]] = c
                    peers.append(TL.from_dict({"_": "topPeer", "peer": TL.from_dict(helpers.peer_dict_for_chat(c)),
                                               "rating": float(it["rating"])}))
                    sig.append(c["id"])
            blocks.append(TL.from_dict({
                "_": "topPeerCategoryPeers",
                "category": TL.from_dict({"_": _TOP_CATEGORY_CTOR[cat]}),
                "count": total,
                "peers": peers,
            }))
        h = kdb.telegram_hash(sig)
        client_hash = g(request.obj, "hash", 0) or 0
        if client_hash and client_hash == h:
            return {"_": "contacts.topPeersNotModified"}
        return {
            "_": "contacts.topPeers",
            "categories": blocks,
            "chats": [TL.from_dict(helpers.chat_or_channel_tl(c, me["id"])) for c in chats.values()],
            "users": users_tl(user_ids, me),
        }

    @on("contacts.resetTopPeerRating")
    async def reset_top_peer_rating(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        cat_obj = request.obj.category
        cat = _CTOR_TO_CATEGORY.get(getattr(cat_obj, "_", None))
        if cat is None:
            return OK
        resolved = helpers.resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        kdb.reset_top_peer(me["id"], cat, "user" if kind == "user" else "chat", target["id"])
        return OK

    @on("contacts.toggleTopPeers")
    async def toggle_top_peers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        enabled = getattr(request.obj.enabled, "_", None) == "boolTrue" or request.obj.enabled is True
        kdb.set_top_peers_enabled(me["id"], enabled)
        return OK

    # ======================= sharing ========================================

    @on("contacts.exportContactToken")
    async def export_contact_token(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        token, expires = kdb.create_contact_token(me["id"])
        return {"_": "exportedContactToken", "url": f"https://t.me/contact/{token}", "expires": expires}

    @on("contacts.importContactToken")
    async def import_contact_token(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        uid = kdb.resolve_contact_token(g(request.obj, "token", ""))
        target = db.get_user(uid) if uid else None
        if target is None:
            return err(400, "IMPORT_TOKEN_INVALID")
        return utl(target, me)

    # ======================= nearby / misc ==================================

    @on("contacts.getLocated")
    async def get_located(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        geo = request.obj.geo_point
        now = int(time.time())
        expires = g(request.obj, "self_expires", None)
        background = bool(g(request.obj, "background", False))
        if geo is None or geo._ == "inputGeoPointEmpty":
            if expires is None:
                return err(400, "GEO_POINT_INVALID")
            kdb.clear_located(me["id"])
            return helpers.build_updates([], [], [], now)
        lat, lon = float(geo.lat), float(geo.long)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return err(400, "GEO_POINT_INVALID")
        if expires is not None:
            if expires <= 0:
                return helpers.build_updates([], [], [], now)
            kdb.set_located(me["id"], lat, lon, now + min(expires, 0x7FFFFFFD - now))
        if background:
            return helpers.build_updates([], [], [], now)
        peers, ids = [], []
        if expires is not None:
            peers.append(TL.from_dict({"_": "peerSelfLocated", "expires": now + min(expires, 0x7FFFFFFD - now)}))
        for n in kdb.nearby(me["id"], lat, lon):
            u = db.get_user(n["user_id"])
            if u is None or db.is_blocked(u["id"], me["id"]):
                continue
            ids.append(u["id"])
            peers.append(TL.from_dict({"_": "peerLocated", "peer": peer_user(u["id"]),
                                       "expires": n["expires"], "distance": n["distance"]}))
        return helpers.build_updates(
            [TL.from_dict({"_": "updatePeerLocated", "peers": peers})], users_tl(ids, me), [], now)

    @on("contacts.getSponsoredPeers")
    async def get_sponsored_peers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        import velkryn.methods.db.sponsored_db as sdb_
        rows = sdb_.peers_for(request.obj.q or "")
        peers, users, chats = [], [], []
        for r in rows:
            pid = r["peer_id"]
            if pid > 0:
                u = db.get_user(pid)
                if u is None:
                    continue
                users.append(utl(u, me))
                peer = peer_user(pid)
            else:
                c = db.get_chat(-pid)
                if c is None:
                    continue
                chats.append(TL.from_dict(helpers.to_tl_channel(c, me["id"])))
                peer = TL.from_dict({"_": "peerChannel", "channel_id": -pid})
            d = {"_": "sponsoredPeer", "random_id": sdb_.random_id("p", r["id"]), "peer": peer}
            if r["sponsor_info"]:
                d["sponsor_info"] = r["sponsor_info"]
            if r["additional_info"]:
                d["additional_info"] = r["additional_info"]
            peers.append(TL.from_dict(d))
        if not peers:
            return {"_": "contacts.sponsoredPeersEmpty"}
        return {"_": "contacts.sponsoredPeers", "peers": peers, "chats": chats, "users": users}
