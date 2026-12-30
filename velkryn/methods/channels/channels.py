"""channels.*: RPC layer for the methods beyond basic create/join/leave.

  messages     getMessages / deleteHistory / deleteParticipantHistory /
               readMessageContents / exportMessageLink / getMessageAuthor /
               reportSpam / reportAntiSpamFalsePositive
  admin log    getAdminLog (fed by channels_db.log_event, which the
               channel handlers in __main__ call on every admin action)
  settings     toggleAntiSpam / toggleJoinToSend / toggleJoinRequest /
               toggleParticipantsHidden / toggleAutotranslation /
               toggleViewForumAsMessages / restrictSponsoredMessages /
               setBoostsToUnblockRestrictions / updatePaidMessagesPrice /
               updateColor / updateEmojiStatus / setMainProfileTab /
               editLocation
  usernames    toggleUsername / reorderUsernames / deactivateAllUsernames
  ownership    editCreator / getFutureCreatorAfterLeave
  discussion   setDiscussionGroup / getGroupsForDiscussion
  lists        getInactiveChannels / getChannelRecommendations / getSendAs
  search       searchPosts / checkSearchPostsFlood

Also the join-request half that toggleJoinRequest needs to be usable:
messages.hideChatJoinRequest / hideAllChatJoinRequests / getChatInviteImporters.

Storage: velkryn/methods/db/channels_db.py. Helpers that live in __main__'s closure are
injected by `register`. The module-level builders (channel_extras,
channel_full_extras) are used by __main__'s to_tl_channel / to_tl_channel_full.
"""
from __future__ import annotations

import asyncio
from velkryn.utils.lane import wait_external
import re
import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.channels_db as chdb
import velkryn.methods.messages.monoforum as monoforum_mod
import velkryn.methods.messages.reactions as reactions_mod
import velkryn.methods.account.chat_settings as chat_settings_mod
import velkryn.methods.db.chat_settings_db as settings_db
from velkryn.tl import TL

_H = None  # helpers injected by register()
OK = {"_": "boolTrue"}

MAX_IDS = 200
TAB_TL = {t: "profileTab" + t.capitalize() for t in chdb.PROFILE_TABS}
TAB_NAME = {v: k for k, v in TAB_TL.items()}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


# --------------------------------------------------------------------------
# TL builders shared with __main__
# --------------------------------------------------------------------------

def emoji_status_tl(spec: dict | None) -> TL | None:
    if not spec:
        return None
    until = spec.get("until")
    if until and until <= int(time.time()):
        return None  # expired
    if spec.get("collectible_id"):
        import velkryn.methods.payments.gift_looks as gl
        row = gl.gift_row(spec["collectible_id"], spec.get("owner"))
        return gl.status_tl(row, until) if row is not None else None   # gift gone -> status vanishes
    return TL.from_dict({"_": "emojiStatus", "document_id": spec["document_id"], "until": until or None})


def location_tl(loc: dict | None) -> TL | None:
    if not loc:
        return None
    return TL.from_dict({
        "_": "channelLocation",
        "geo_point": TL.from_dict({"_": "geoPoint", "long": loc["long"], "lat": loc["lat"],
                                   "access_hash": 0, "accuracy_radius": None}),
        "address": loc["address"],
    })


def profile_tab_tl(name: str | None) -> TL | None:
    return TL.from_dict({"_": TAB_TL[name]}) if name in TAB_TL else None


def usernames_tl(c: dict) -> list | None:
    """channel.usernames: only present when the channel owns collectible
    usernames besides its one editable @username."""
    rows = chdb.get_usernames(c["id"])
    if not any(not r["editable"] for r in rows):
        return None
    return [TL.from_dict({"_": "username", "editable": bool(r["editable"]),
                          "active": bool(r["active"]), "username": r["username"]}) for r in rows]


def channel_extras(c: dict) -> dict:
    """Extra/overriding keys for to_tl_channel."""
    return {
        "join_to_send": bool(c.get("join_to_send")),
        "join_request": bool(c.get("join_request")),
        "has_link": bool(c.get("linked_chat_id")),
        "has_geo": chdb.get_location(c) is not None,
        "autotranslation": bool(c.get("autotranslation")),
        "broadcast_messages_allowed": bool(c.get("broadcast_messages_allowed")),
        "usernames": usernames_tl(c),
        "color": chat_settings_mod.peer_color_tl(c.get("color_id"), c.get("color_emoji_id")),
        "profile_color": chat_settings_mod.peer_color_tl(c.get("profile_color_id"), c.get("profile_color_emoji_id")),
        "emoji_status": emoji_status_tl(chdb.get_emoji_status(c)),
        "send_paid_messages_stars": c.get("paid_messages_stars") or None,
        "linked_monoforum_id": (c.get("linked_monoforum_id") or None) if c.get("broadcast_messages_allowed") else None,
    }


def channel_accepts_gifts(c: dict) -> bool:
    """Can this chat receive Star Gifts? Only broadcast channels (not their direct-messages companion)."""
    return bool(c.get("kind") == "broadcast" and not c.get("monoforum_of") and not c.get("stargifts_disabled"))


def _channel_gifts_count(c: dict) -> int:
    try:
        import velkryn.methods.payments.payments as _pay
        return _pay.shown_gifts_count(-c["id"])
    except Exception:
        return 0


def channel_full_extras(c: dict, me_id: int) -> dict:
    """Extra/overriding keys for to_tl_channel_full, from the viewer's side."""
    is_admin = chdb.can(c, me_id)
    pending = chdb.count_join_requests(c["id"]) if chdb.can(c, me_id, "invite_users") else 0
    min_id = chdb.get_available_min_id(c["id"], me_id)
    price = c.get("paid_messages_stars") or 0
    if c.get("monoforum_of"):
        # the companion (channel direct messages): the price is the parent's, per viewer (admins / exceptions: free)
        import velkryn.methods.messages.monoforum as _mono
        price = _mono.paid_price_for(c, me_id)
    return {
        "hidden_prehistory": bool(c.get("hidden_prehistory")),
        "can_view_participants": (not c.get("participants_hidden")) or is_admin,
        "can_set_location": c["kind"] == "megagroup" and c["creator_id"] == me_id,
        "antispam": bool(c.get("antispam")),
        "participants_hidden": bool(c.get("participants_hidden")),
        "view_forum_as_messages": chdb.get_view_forum_as_messages(c["id"], me_id),
        "restricted_sponsored": bool(c.get("restricted_sponsored")),
        "paid_messages_available": bool(price),
        # channel gifts ("This channel can't receive any star gifts" in the client = this flag is off): there is no
        # TL method to toggle it, so broadcast channels accept gifts unless the operator set chats.stargifts_disabled
        "stargifts_available": channel_accepts_gifts(c),
        "stargifts_count": (_channel_gifts_count(c) or None) if channel_accepts_gifts(c) else None,
        "slowmode_seconds": c.get("slowmode_seconds") or None,
        "linked_chat_id": c.get("linked_chat_id") or None,
        "location": location_tl(chdb.get_location(c)),
        "boosts_unrestrict": c.get("boosts_unrestrict") or None,
        "main_tab": profile_tab_tl(c.get("main_tab")),
        "send_paid_messages_stars": price or None,
        "available_min_id": min_id or None,
        "requests_pending": pending or None,
        "recent_requesters": chdb.pending_requesters(c["id"]) if pending else None,
        "guard_bot_id": (c.get("guard_bot_id") or None) if c.get("join_request") else None,
    }


def media_unread(row: dict, viewer_id: int) -> bool:
    """Is this a voice / round-video post of someone else in a channel that the
    viewer has not played yet (message.media_unread)?"""
    return bool(
        row.get("to_chat_id") and row.get("media_kind") in ("voice", "round")
        and row["from_user_id"] != viewer_id and not chdb.is_content_read(viewer_id, row["id"])
    )


async def notify_pending_requests(client, chat: dict) -> None:
    """Tell every admin who can handle join requests how many are waiting."""
    if _H is None:
        return
    pending = chdb.count_join_requests(chat["id"])
    admins = {p["user_id"] for p in db.get_chat_participants(chat["id"])
              if chdb.can(chat, p["user_id"], "invite_users")}
    if not admins:
        return
    upd = TL.from_dict({
        "_": "updatePendingJoinRequests", "peer": TL.from_dict({"_": "peerChannel", "channel_id": chat["id"]}),
        "requests_pending": pending, "recent_requesters": chdb.pending_requesters(chat["id"]),
    })
    env = TL.from_dict(_H.build_updates([upd], [], [], int(time.time())))
    try:
        await client.server.push_to_users(admins, env, exclude_client=None)
    except Exception:
        logger.exception("pending join requests push failed")


# query_id -> Future resolved by bots.setJoinChatResults; lets joinChannel / importChatInvite answer a 227 client with a
# synchronous messages.chatInviteJoinResultWebView when the guard bot replies with a web view while the call is waiting.
GUARD_WAITERS: dict = {}
GUARD_URLS: dict = {}  # query_id -> web view URL the guard bot answered with (served by messages.requestChatJoinWebView, layer 229)
GUARD_WAIT_SECONDS = 3.0


async def guard_submit(client, chat: dict, user: dict, wait_web_view: bool = False):
    """Layer 227: a join request to a chat with a guard bot (channels.toggleJoinRequest guard_bot) creates a query and
    sends the bot updateBotChatInviteRequester(query_id); the bot answers with bots.setJoinChatResults."""
    bot_id = chat.get("guard_bot_id") or 0
    if _H is None or not bot_id or db.get_user(bot_id) is None:
        return None
    conn = db.get_conn()
    conn.execute("UPDATE join_guard_queries SET status='done' WHERE chat_id=? AND user_id=? AND status!='done'",
                 (chat["id"], user["id"]))
    cur = conn.execute("INSERT INTO join_guard_queries (chat_id, user_id, bot_id, date) VALUES (?,?,?,?)",
                       (chat["id"], user["id"], bot_id, int(time.time())))
    conn.commit()
    now = int(time.time())
    upd = TL.from_dict({
        "_": "updateBotChatInviteRequester", "peer": TL.from_dict({"_": "peerChannel", "channel_id": chat["id"]}),
        "date": now, "user_id": user["id"], "about": user.get("about") or user.get("bio") or "",
        "invite": TL.from_dict({"_": "chatInvitePublicJoinRequests"}), "qts": db.bump_global_qts(),
        "query_id": cur.lastrowid})
    env = TL.from_dict(_H.build_updates([upd], [TL.from_dict(_H.to_tl_user(user, viewer_id=bot_id))],
                                        [TL.from_dict(_H.to_tl_channel(chat, bot_id))], now))
    qid = cur.lastrowid
    fut = None
    if wait_web_view:
        fut = asyncio.get_running_loop().create_future()
        GUARD_WAITERS[qid] = fut
    try:
        await client.server.push_to_users({bot_id}, env, exclude_client=None)
    except Exception:
        logger.exception("guard bot push failed")
    if fut is None:
        return None
    try:
        res = await wait_external(fut, GUARD_WAIT_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        return None
    finally:
        GUARD_WAITERS.pop(qid, None)
    if not res or res.get("kind") != "joinChatBotResultWebView":
        return None
    bot = db.get_user(bot_id)
    return {"_": "messages.chatInviteJoinResultWebView", "bot_id": bot_id, "url": res["url"], "query_id": qid,
            "users": [TL.from_dict(_H.to_tl_user(bot, viewer_id=user["id"]))]}


# --------------------------------------------------------------------------
# registration
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def members_of(chat: dict) -> list[int]:
        return [p["user_id"] for p in db.get_chat_participants(chat["id"])]

    def channel_tl(chat: dict, me: dict) -> TL:
        return TL.from_dict(helpers.to_tl_channel(chat, me["id"]))

    def user_tl(u: dict, me: dict) -> TL:
        return TL.from_dict(helpers.to_tl_user(u, self_flag=(u["id"] == me["id"]), viewer_id=me["id"]))

    def load(client, inp, *, member=False, admin=False, right=None, creator=False,
             megagroup=False, broadcast=False):
        """Resolve the InputChannel and run the usual permission checks.
        Returns (me, chat, error); `error` is an rpc_error dict or None."""
        me = current_user(client)
        if me is None:
            return None, None, unauth
        chat = helpers.resolve_input_channel(inp, me)
        if chat is None:
            return me, None, err(400, "CHANNEL_INVALID")
        if megagroup and chat["kind"] != "megagroup":
            return me, chat, err(400, "MEGAGROUP_REQUIRED")
        if broadcast and chat["kind"] != "broadcast":
            return me, chat, err(400, "BROADCAST_REQUIRED")
        if creator and chat["creator_id"] != me["id"]:
            return me, chat, err(403, "CHAT_ADMIN_REQUIRED")
        if admin and not chdb.can(chat, me["id"], right):
            return me, chat, err(403, "CHAT_ADMIN_REQUIRED")
        if member and not db.is_chat_member(chat["id"], me["id"]):
            return me, chat, err(400, "CHANNEL_PRIVATE")
        return me, chat, None

    def readable(chat: dict, me: dict) -> bool:
        """Members may read; everybody may read a public channel."""
        return db.is_chat_member(chat["id"], me["id"]) or bool(chat.get("username"))

    async def announce(client, me, chat, extra=None):
        """updateChannel (+ `extra`) to every member; returns the Updates the
        caller gets back as the RPC result."""
        upd = [TL.from_dict({"_": "updateChannel", "channel_id": chat["id"]})] + list(extra or [])
        d = await helpers.sync_updates(
            client, upd, helpers.users_tl_for_ids(members_of(chat) + [me["id"]], me),
            [channel_tl(chat, me)], int(time.time()),
        )
        return TL.from_dict(d)

    def snapshot_tl(snap: dict, viewer_id: int) -> TL:
        k = snap.get("k")
        peer = TL.from_dict({"_": "peerUser", "user_id": snap["user_id"]})
        if k == "p":
            return TL.from_dict(helpers.to_tl_channel_participant(snap, viewer_id))
        if k == "b":
            return TL.from_dict({
                "_": "channelParticipantBanned", "left": bool(snap.get("left")), "peer": peer,
                "kicked_by": snap["kicked_by"], "date": snap["date"],
                "banned_rights": helpers.chat_banned_rights_tl(snap["rights"], snap["until_date"]),
                "rank": snap.get("rank") or None,
            })
        return TL.from_dict({"_": "channelParticipantLeft", "peer": peer})

    # ======================= messages ========================================

    @on("channels.getMessages")
    async def get_messages(client, request, session_id):
        me, chat, e = load(client, request.obj.channel)
        if e:
            return e
        if not readable(chat, me):
            return err(400, "CHANNEL_PRIVATE")
        inputs = list(request.obj.id or [])[:MAX_IDS]
        if not inputs:
            return err(400, "MESSAGE_IDS_EMPTY")
        # inputMessageID / inputMessageReplyTo (the message a given one replies to) / inputMessagePinned (the newest pin);
        # inputMessageCallbackQuery has no stored query and resolves to "no such message".
        import velkryn.methods.messages.messages_ext as _mx
        wanted = []
        for inp in inputs:
            if inp._ == "inputMessageID":
                wanted.append(inp.id)
            elif inp._ == "inputMessageReplyTo":
                src = chdb.get_channel_messages(chat["id"], [inp.id]).get(inp.id)
                wanted.append((src or {}).get("reply_to_msg_id") or 0)
            elif inp._ == "inputMessagePinned":
                wanted.append(_mx.pinned_id("chat", chat["id"], me["id"]) or 0)
            else:
                wanted.append(0)
        rows = chdb.get_channel_messages(chat["id"], [w for w in wanted if w])
        peer = {"_": "peerChannel", "channel_id": chat["id"]}
        messages = [
            helpers.row_to_tl_message(rows[w], me["id"]) if w in rows
            else TL.from_dict({"_": "messageEmpty", "id": w, "peer_id": TL.from_dict(peer)})
            for w in wanted
        ]
        return {
            "_": "messages.channelMessages", "pts": chat.get("pts", 1), "count": len(messages),
            "messages": messages, "topics": [], "chats": [channel_tl(chat, me)],
            "users": helpers.users_tl_for_ids((r["from_user_id"] for r in rows.values()), me),
        }

    @on("channels.deleteHistory")
    async def delete_history(client, request, session_id):
        for_everyone = bool(g(request.obj, "for_everyone", False))
        me, chat, e = load(client, request.obj.channel, member=True, creator=for_everyone)
        if e:
            return e
        max_id = int(g(request.obj, "max_id", 0) or 0)
        if for_everyone:
            rows = chdb.delete_chat_messages(chat["id"], max_id=max_id)
            if not rows:
                return TL.from_dict(helpers.build_updates([], [], [channel_tl(chat, me)], int(time.time())))
            pts = db.bump_chat_pts(chat["id"])
            upd = TL.from_dict({"_": "updateDeleteChannelMessages", "channel_id": chat["id"],
                                "messages": [r["id"] for r in rows], "pts": pts, "pts_count": 1})
            d = await helpers.sync_updates(
                client, [upd], helpers.users_tl_for_ids(members_of(chat), me),
                [channel_tl(chat, me)], int(time.time()))
            return TL.from_dict(d)
        # "for me": a per-viewer watermark, since the messages are shared rows
        latest = db.get_chat_history(chat["id"], limit=1)
        up_to = max_id or (latest[0]["id"] if latest else 0)
        db.clear_dialog_history(me["id"], "chat", chat["id"], up_to)
        upd = TL.from_dict({"_": "updateChannelAvailableMessages", "channel_id": chat["id"],
                            "available_min_id": up_to})
        d = await helpers.sync_updates(client, [upd], [user_tl(me, me)], [channel_tl(chat, me)], int(time.time()))
        return TL.from_dict(d)

    @on("channels.deleteParticipantHistory")
    async def delete_participant_history(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="delete_messages")
        if e:
            return e
        target = helpers.resolve_input_peer_user(request.obj.participant, me)
        if target is None:
            return err(400, "PARTICIPANT_ID_INVALID")
        if target["id"] == chat["creator_id"] and me["id"] != chat["creator_id"]:
            return err(403, "CHAT_ADMIN_REQUIRED")
        rows = chdb.delete_chat_messages(chat["id"], user_id=target["id"])
        if not rows:
            return {"_": "messages.affectedHistory", "pts": chat.get("pts", 1), "pts_count": 0, "offset": 0}
        chdb.log_deleted_messages(chat["id"], me["id"], rows)
        pts = db.bump_chat_pts(chat["id"])
        upd = TL.from_dict({"_": "updateDeleteChannelMessages", "channel_id": chat["id"],
                            "messages": [r["id"] for r in rows], "pts": pts, "pts_count": 1})
        await helpers.sync_updates(
            client, [upd], helpers.users_tl_for_ids(members_of(chat), me),
            [channel_tl(chat, me)], int(time.time()))
        return {"_": "messages.affectedHistory", "pts": pts, "pts_count": 1, "offset": 0}

    @on("channels.readMessageContents")
    async def read_message_contents(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, member=True)
        if e:
            return e
        ids = [i for i in list(request.obj.id or [])[:MAX_IDS]]
        if not ids:
            return err(400, "MESSAGE_IDS_EMPTY")
        found = sorted(chdb.get_channel_messages(chat["id"], ids))
        if found:
            chdb.mark_contents_read(me["id"], found)
            upd = TL.from_dict({"_": "updateChannelReadMessagesContents", "channel_id": chat["id"],
                                "messages": found})
            env = TL.from_dict(helpers.build_updates([upd], [], [], int(time.time())))
            await client.server.push_to_users({me["id"]}, env, exclude_client=client)
        return OK

    @on("channels.exportMessageLink")
    async def export_message_link(client, request, session_id):
        me, chat, e = load(client, request.obj.channel)
        if e:
            return e
        if not readable(chat, me):
            return err(400, "CHANNEL_PRIVATE")
        msg_id = int(request.obj.id or 0)
        row = chdb.get_channel_messages(chat["id"], [msg_id]).get(msg_id)
        if row is None:
            return err(400, "MESSAGE_ID_INVALID")
        username = chat.get("username")
        link = f"https://t.me/{username}/{msg_id}" if username else f"https://t.me/c/{chat['id']}/{msg_id}"
        query = []
        if g(request.obj, "thread", False):
            query.append(f"thread={msg_id}")
        if row.get("grouped_id") and not g(request.obj, "grouped", False):
            query.append("single")
        if query:
            link += "?" + "&".join(query)
        html = (
            f'<script async src="https://telegram.org/js/telegram-widget.js?22" '
            f'data-telegram-post="{username}/{msg_id}" data-width="100%"></script>'
            if username else ""
        )
        return {"_": "exportedMessageLink", "link": link, "html": html}

    @on("channels.getMessageAuthor")
    async def get_message_author(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True)
        if e:
            return e
        msg_id = int(request.obj.id or 0)
        row = chdb.get_channel_messages(chat["id"], [msg_id]).get(msg_id)
        if row is None:
            return err(400, "MESSAGE_ID_INVALID")
        author = db.get_user(row["from_user_id"])
        if author is None:
            return err(400, "USER_ID_INVALID")
        return user_tl(author, me)

    @on("channels.reportSpam")
    async def report_spam(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, megagroup=True)
        if e:
            return e
        target = helpers.resolve_input_peer_user(request.obj.participant, me)
        if target is None:
            return err(400, "PARTICIPANT_ID_INVALID")
        ids = list(request.obj.id or [])[:MAX_IDS]
        if not ids:
            return err(400, "MESSAGE_ID_INVALID")
        rows = chdb.get_channel_messages(chat["id"], ids)
        if any(i not in rows or rows[i]["from_user_id"] != target["id"] for i in ids):
            return err(400, "MESSAGE_ID_INVALID")
        chdb.add_report(chat["id"], me["id"], "spam", target["id"], ids)
        return OK

    @on("channels.reportAntiSpamFalsePositive")
    async def report_antispam_false_positive(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, megagroup=True)
        if e:
            return e
        msg_id = int(request.obj.msg_id or 0)
        row = chdb.get_channel_messages(chat["id"], [msg_id]).get(msg_id)
        if row is None:
            return err(400, "MESSAGE_ID_INVALID")
        chdb.add_report(chat["id"], me["id"], "antispam_false_positive", row["from_user_id"], [msg_id])
        return OK

    # ======================= boolean settings ================================

    async def toggle(client, request, column, *, megagroup=False, broadcast=False,
                     right="change_info", log=None):
        me, chat, e = load(client, request.obj.channel, admin=True, right=right,
                           megagroup=megagroup, broadcast=broadcast)
        if e:
            return e
        enabled = bool(request.obj.enabled)
        if bool(chat.get(column)) == enabled:
            return err(400, "CHAT_NOT_MODIFIED")
        chat = chdb.set_flags(chat["id"], **{column: 1 if enabled else 0})
        if log:
            chdb.log_event(chat["id"], me["id"], "settings", log, {"new": enabled})
        return await announce(client, me, chat)

    @on("channels.toggleAntiSpam")
    async def toggle_antispam(client, request, session_id):
        return await toggle(client, request, "antispam", megagroup=True, right="ban_users",
                            log="ToggleAntiSpam")

    @on("channels.toggleJoinToSend")
    async def toggle_join_to_send(client, request, session_id):
        return await toggle(client, request, "join_to_send", megagroup=True)

    @on("channels.toggleJoinRequest")
    async def toggle_join_request(client, request, session_id):
        o = request.obj
        me, chat, e = load(client, o.channel, admin=True, right="change_info")
        if e:
            return e
        enabled = bool(o.enabled)
        guard_inp = getattr(o, "guard_bot", None)
        guard_id = 0
        if guard_inp is not None:
            if not enabled:
                return err(400, "GUARD_BOT_INVALID")
            bot = helpers.resolve_input_user(guard_inp, me)
            if bot is None or not bot.get("bot"):
                return err(400, "BOT_INVALID")
            guard_id = bot["id"]
        apply_inv = bool(getattr(o, "apply_to_invites", False))
        changes = {}
        if bool(chat.get("join_request")) != enabled:
            changes["join_request"] = 1 if enabled else 0
        if (chat.get("guard_bot_id") or 0) != guard_id:
            changes["guard_bot_id"] = guard_id
        if apply_inv != bool(chat.get("guard_invites")) and (enabled or apply_inv):
            changes["guard_invites"] = 1 if (apply_inv and enabled) else 0
        if not changes and not apply_inv:
            return err(400, "CHAT_NOT_MODIFIED")
        if apply_inv:   # all existing invite links of the chat require approval too (or stop doing so)
            conn = db.get_conn()
            conn.execute("UPDATE chat_invites SET request_needed = ? WHERE chat_id = ? AND revoked = 0",
                         (1 if enabled else 0, chat["id"]))
            conn.commit()
        if not enabled:
            db.get_conn().execute("UPDATE join_guard_queries SET status='done' WHERE chat_id=? AND status!='done'", (chat["id"],))
            db.get_conn().commit()
            changes["guard_invites"] = 0
        if changes:
            chat = chdb.set_flags(chat["id"], **changes)
        return await announce(client, me, chat)

    @on("bots.setJoinChatResults")
    async def set_join_chat_results(client, request, session_id):
        bot = current_user(client)
        if bot is None:
            return unauth
        if not bot.get("bot"):
            return err(400, "BOT_METHOD_INVALID")
        o = request.obj
        conn = db.get_conn()
        q = conn.execute("SELECT * FROM join_guard_queries WHERE query_id = ? AND bot_id = ?", (o.query_id, bot["id"])).fetchone()
        if q is None or q["status"] == "done":
            return err(400, "QUERY_ID_INVALID")
        chat = db.get_chat(q["chat_id"])
        user = db.get_user(q["user_id"])
        if chat is None or user is None or not chdb.has_join_request(chat["id"], user["id"]):
            conn.execute("UPDATE join_guard_queries SET status='done' WHERE query_id=?", (q["query_id"],))
            conn.commit()
            return err(400, "QUERY_ID_INVALID")
        kind = getattr(o.result, "_", "")
        if kind not in ("joinChatBotResultApproved", "joinChatBotResultDeclined", "joinChatBotResultQueued",
                        "joinChatBotResultWebView"):
            return err(400, "RESULT_INVALID")
        if kind == "joinChatBotResultWebView":
            url = (o.result.url or "").strip()
            if not url.lower().startswith("https://") or len(url) > 2048:
                return err(400, "URL_INVALID")
        status = {"joinChatBotResultQueued": "queued", "joinChatBotResultWebView": "webview"}.get(kind, "done")
        conn.execute("UPDATE join_guard_queries SET status=? WHERE query_id=?", (status, q["query_id"]))
        conn.commit()
        decision = TL.from_dict({"_": "updateJoinChatWebViewDecision",
                                 "peer": TL.from_dict({"_": "peerChannel", "channel_id": chat["id"]}),
                                 "query_id": q["query_id"], "result": o.result})
        if kind == "joinChatBotResultApproved":
            if chdb.is_kicked(chat["id"], user["id"]):
                chdb.remove_join_request(chat["id"], user["id"])
            else:
                await process_requests(client, bot, chat, [user["id"]], True)
        elif kind == "joinChatBotResultDeclined":
            await process_requests(client, bot, chat, [user["id"]], False)
        if kind == "joinChatBotResultWebView":
            if len(GUARD_URLS) > 10000:
                GUARD_URLS.pop(next(iter(GUARD_URLS)), None)
            GUARD_URLS[q["query_id"]] = (getattr(o.result, "url", "") or "").strip()[:2048]
        waiter = GUARD_WAITERS.get(q["query_id"])
        if waiter is not None and not waiter.done():
            # the joining call is still waiting for the guard: it answers chatInviteJoinResultWebView itself
            waiter.set_result({"kind": kind, "url": (getattr(o.result, "url", "") or "").strip()})
        try:
            await client.server.push_to_users({user["id"]}, TL.from_dict(
                {"_": "updateShort", "update": decision, "date": int(time.time())}), exclude_client=None)
        except Exception:
            logger.exception("join decision push failed")
        return {"_": "boolTrue"}

    @on("channels.toggleParticipantsHidden")
    async def toggle_participants_hidden(client, request, session_id):
        return await toggle(client, request, "participants_hidden", megagroup=True)

    @on("channels.toggleAutotranslation")
    async def toggle_autotranslation(client, request, session_id):
        return await toggle(client, request, "autotranslation", broadcast=True,
                            log="ToggleAutotranslation")

    @on("channels.restrictSponsoredMessages")
    async def restrict_sponsored(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True, broadcast=True)
        if e:
            return e
        chat = chdb.set_flags(chat["id"], restricted_sponsored=1 if request.obj.restricted else 0)
        return await announce(client, me, chat)

    @on("channels.toggleViewForumAsMessages")
    async def toggle_view_forum_as_messages(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, member=True)
        if e:
            return e
        if not chat.get("forum"):
            return err(400, "CHANNEL_FORUM_MISSING")
        enabled = bool(request.obj.enabled)
        chdb.set_view_forum_as_messages(chat["id"], me["id"], enabled)
        upd = TL.from_dict({"_": "updateChannelViewForumAsMessages", "channel_id": chat["id"],
                            "enabled": enabled})
        # a per-viewer setting: only this user's other devices hear about it
        d = await helpers.sync_updates(client, [upd], [user_tl(me, me)], [], int(time.time()))
        return TL.from_dict(d)

    # ======================= value settings ==================================

    @on("channels.setBoostsToUnblockRestrictions")
    async def set_boosts_to_unblock(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="change_info", megagroup=True)
        if e:
            return e
        boosts = int(request.obj.boosts or 0)
        if not 0 <= boosts <= chdb.BOOSTS_UNRESTRICT_MAX:
            return err(400, "VALUE_INVALID")
        chat = chdb.set_flags(chat["id"], boosts_unrestrict=boosts)
        return await announce(client, me, chat)

    @on("channels.updatePaidMessagesPrice")
    async def update_paid_messages_price(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="change_info")
        if e:
            return e
        stars = int(request.obj.send_paid_messages_stars or 0)
        if not 0 <= stars <= chdb.PAID_MESSAGES_MAX_STARS:
            return err(400, "STARS_INVALID")
        fields = {"paid_messages_stars": stars}
        if chat["kind"] == "broadcast":
            # for channels the flag switches the direct-messages inbox on/off
            fields["broadcast_messages_allowed"] = 1 if g(request.obj, "broadcast_messages_allowed", False) else 0
        old = (int(chat.get("paid_messages_stars") or 0), bool(chat.get("broadcast_messages_allowed")))
        chat = chdb.set_flags(chat["id"], **fields)
        if chat["kind"] == "broadcast" and chat.get("broadcast_messages_allowed"):
            # "Direct messages": the companion chat the subscribers write to
            monoforum_mod.enable(chat)
            chat = db.get_chat(chat["id"])
        extra = []
        new = (int(chat.get("paid_messages_stars") or 0), bool(chat.get("broadcast_messages_allowed")))
        if new != old:
            # messageActionPaidMessagesPrice: the price (or the direct-messages switch) changed
            svc = db.add_chat_service_message(me["id"], chat["id"], "paid_messages_price",
                                              {"stars": new[0], "broadcast_messages_allowed": new[1]})
            extra.append(TL.from_dict({"_": "updateNewChannelMessage", "pts": db.bump_chat_pts(chat["id"]), "pts_count": 1,
                                       "message": helpers.row_to_tl_message(db.get_message(svc["id"]), me["id"])}))
        return await announce(client, me, chat, extra)

    @on("channels.setMainProfileTab")
    async def set_main_profile_tab(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="change_info")
        if e:
            return e
        tab = TAB_NAME.get(getattr(request.obj.tab, "_", None))
        if tab is None:
            return err(400, "TAB_INVALID")
        chat = chdb.set_flags(chat["id"], main_tab=tab)
        await announce(client, me, chat)
        return OK

    @on("channels.updateColor")
    async def update_color(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="change_info")
        if e:
            return e
        for_profile = bool(g(request.obj, "for_profile", False))
        color, emoji = g(request.obj, "color"), g(request.obj, "background_emoji_id")
        valid = settings_db.PEER_COLOR_PROFILE_IDS if for_profile else settings_db.PEER_COLOR_NAME_IDS
        if color is not None and color not in valid:
            return err(400, "COLOR_INVALID")
        if emoji is not None and emoji < 0:
            return err(400, "DOCUMENT_INVALID")
        prev = chdb.get_color(chat, for_profile)
        chat = chdb.set_color(chat["id"], for_profile, color, emoji)
        new = chdb.get_color(chat, for_profile)
        if prev != new:
            chdb.log_event(chat["id"], me["id"], "info",
                           "ChangeProfilePeerColor" if for_profile else "ChangePeerColor",
                           {"prev": prev, "new": new})
        return await announce(client, me, chat)

    @on("channels.updateEmojiStatus")
    async def update_emoji_status(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True, right="change_info")
        if e:
            return e
        status = request.obj.emoji_status
        kind = getattr(status, "_", None)
        collectible = None
        if kind == "emojiStatusEmpty":
            doc_id = until = None
        elif kind == "inputEmojiStatusCollectible":     # "Wear" a unique gift owned by the channel
            import velkryn.methods.payments.gift_looks as gl
            doc_id, until, collectible = None, g(status, "until"), status.collectible_id
            if until is not None and until <= int(time.time()):
                return err(400, "EMOJI_STATUS_INVALID")
            if gl.gift_row(collectible, -chat["id"]) is None:
                return err(400, "EMOJI_STATUS_INVALID")
        elif kind == "emojiStatus":
            doc_id, until = status.document_id, g(status, "until")
            if until is not None and until <= int(time.time()):
                return err(400, "EMOJI_STATUS_INVALID")
            if db.get_media_file(doc_id) is None:
                return err(400, "DOCUMENT_INVALID")
        else:
            return err(400, "EMOJI_STATUS_INVALID")
        prev = chdb.get_emoji_status(chat)
        chat = chdb.set_emoji_status(chat["id"], doc_id, until, collectible)
        new = chdb.get_emoji_status(chat)
        if prev != new:
            chdb.log_event(chat["id"], me["id"], "info", "ChangeEmojiStatus", {"prev": prev, "new": new})
        return await announce(client, me, chat)

    @on("channels.editLocation")
    async def edit_location(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True, megagroup=True)
        if e:
            return e
        geo, address = request.obj.geo_point, (request.obj.address or "").strip()
        prev = chdb.get_location(chat)
        if geo is None or geo._ == "inputGeoPointEmpty":
            new = None
        else:
            lat, lon = float(geo.lat), float(geo.long)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                return err(400, "GEO_POINT_INVALID")
            if not address or len(address) > 128:
                return err(400, "ADDRESS_INVALID")
            new = {"lat": lat, "long": lon, "address": address}
        if prev == new:
            return err(400, "CHAT_NOT_MODIFIED")
        lat, lon, addr = (new["lat"], new["long"], new["address"]) if new else (None, None, None)
        chat = chdb.set_location(chat["id"], lat, lon, addr)
        chdb.log_event(chat["id"], me["id"], "settings", "ChangeLocation", {"prev": prev, "new": new},
                       (new or prev or {}).get("address", ""))
        await announce(client, me, chat)
        return OK

    # ======================= usernames =======================================

    def _username_changed(chat_before, chat_after, me):
        prev, new = chdb.active_usernames(chat_before), chdb.active_usernames(chat_after)
        if prev != new:
            chdb.log_event(chat_after["id"], me["id"], "info", "ChangeUsernames",
                           {"prev": prev, "new": new}, " ".join(prev + new))

    @on("channels.toggleUsername")
    async def toggle_username(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True)
        if e:
            return e
        name, active = (request.obj.username or "").lstrip("@"), bool(request.obj.active)
        rows = chdb.get_usernames(chat["id"])
        row = next((r for r in rows if r["username"].lower() == name.lower()), None)
        editable = (row is not None and row["editable"]) or (
            row is None and chat.get("username") and chat["username"].lower() == name.lower())
        if row is None and not editable:
            return err(400, "USERNAME_INVALID")
        if editable:
            # the editable @username is changed with channels.updateUsername,
            # it can neither be switched off nor "switched on" again
            return err(400, "USERNAME_NOT_MODIFIED" if active else "USERNAME_INVALID")
        if bool(row["active"]) == active:
            return err(400, "USERNAME_NOT_MODIFIED")
        if active and sum(1 for r in rows if r["active"]) >= chdb.MAX_ACTIVE_USERNAMES:
            return err(400, "USERNAMES_ACTIVE_TOO_MUCH")
        after = chdb.toggle_username(chat["id"], row["username"], active)
        _username_changed(chat, after, me)
        await announce(client, me, after)
        return OK

    @on("channels.reorderUsernames")
    async def reorder_usernames(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True)
        if e:
            return e
        order = [o.lstrip("@") for o in (request.obj.order or [])]
        if len({o.lower() for o in order}) != len(order):
            return err(400, "ORDER_INVALID")
        known = {r["username"].lower() for r in chdb.get_usernames(chat["id"])}
        if chat.get("username"):
            known.add(chat["username"].lower())
        if any(o.lower() not in known for o in order):
            return err(400, "USERNAME_INVALID")
        after = chdb.reorder_usernames(chat["id"], order)
        _username_changed(chat, after, me)
        await announce(client, me, after)
        return OK

    @on("channels.deactivateAllUsernames")
    async def deactivate_all_usernames(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True)
        if e:
            return e
        if not any(r["active"] and not r["editable"] for r in chdb.get_usernames(chat["id"])):
            return err(400, "USERNAME_NOT_MODIFIED")
        after = chdb.deactivate_collectible_usernames(chat["id"])
        _username_changed(chat, after, me)
        await announce(client, me, after)
        return OK

    # ======================= ownership =======================================

    @on("channels.getFutureCreatorAfterLeave")
    async def get_future_creator(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True)
        if e:
            return e
        nxt = chdb.future_creator(chat["id"])
        if nxt is None:
            return err(400, "USERS_TOO_FEW")
        return user_tl(nxt, me)

    @on("channels.editCreator")
    async def edit_creator(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, creator=True)
        if e:
            return e
        target = helpers.resolve_input_user(request.obj.user_id, me)
        if target is None or target["id"] == me["id"] or target.get("bot"):
            return err(400, "USER_ID_INVALID")
        if not db.is_chat_member(chat["id"], target["id"]):
            return err(400, "USER_NOT_PARTICIPANT")
        if db.get_password_row(me["id"]) is None:
            return err(400, "PASSWORD_MISSING")
        auth_key_id = str(client.auth_data.auth_key_id)
        ok, perr = helpers.verify_password_proof(auth_key_id, me["id"], request.obj.password)
        if not ok:
            return perr
        db.clear_srp_challenge(auth_key_id)

        prev_new, prev_old = (chdb.snapshot_participant(chat["id"], target["id"]),
                              chdb.snapshot_participant(chat["id"], me["id"]))
        chat = chdb.transfer_ownership(chat["id"], target["id"])
        new_new, new_old = (chdb.snapshot_participant(chat["id"], target["id"]),
                            chdb.snapshot_participant(chat["id"], me["id"]))
        for prev, new in ((prev_new, new_new), (prev_old, new_old)):
            chdb.log_participant_change(chat["id"], me["id"], prev, new, "admin")
        now = int(time.time())
        upds = [
            TL.from_dict({
                "_": "updateChannelParticipant", "channel_id": chat["id"], "date": now,
                "actor_id": me["id"], "user_id": uid,
                "prev_participant": snapshot_tl(prev, me["id"]), "new_participant": snapshot_tl(new, me["id"]),
                "qts": db.bump_global_qts(),
            })
            for uid, prev, new in ((target["id"], prev_new, new_new), (me["id"], prev_old, new_old))
        ]
        d = await helpers.sync_updates(
            client, upds, helpers.users_tl_for_ids([target["id"], me["id"]], me), [channel_tl(chat, me)], now)
        return TL.from_dict(d)

    # ======================= discussion group ================================

    @on("channels.setDiscussionGroup")
    async def set_discussion_group(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        b_inp, g_inp = request.obj.broadcast, request.obj.group
        group = None
        if g_inp is not None and g_inp._ != "inputChannelEmpty":
            group = helpers.resolve_input_channel(g_inp, me)
            if group is None or group["kind"] != "megagroup":
                return err(400, "MEGAGROUP_ID_INVALID")
        if b_inp is not None and b_inp._ != "inputChannelEmpty":
            broadcast = helpers.resolve_input_channel(b_inp, me)
            if broadcast is None or broadcast["kind"] != "broadcast":
                return err(400, "BROADCAST_ID_INVALID")
        elif group is not None and group.get("linked_chat_id"):
            # unlinking from the group's side
            broadcast = db.get_chat(group["linked_chat_id"])
            group = None
        else:
            return err(400, "LINK_NOT_MODIFIED" if group is not None else "BROADCAST_ID_INVALID")

        if not chdb.can(broadcast, me["id"], "change_info"):
            return err(403, "CHAT_ADMIN_REQUIRED")
        if group is not None:
            if not chdb.can(group, me["id"], "change_info"):
                return err(403, "CHAT_ADMIN_REQUIRED")
            if group.get("hidden_prehistory"):
                return err(400, "MEGAGROUP_PREHISTORY_HIDDEN")
        old_link = broadcast.get("linked_chat_id") or 0
        if (group["id"] if group else 0) == old_link:
            return err(400, "LINK_NOT_MODIFIED")

        before = {broadcast["id"]: broadcast.get("linked_chat_id") or 0}
        if group is not None:
            before[group["id"]] = group.get("linked_chat_id") or 0
        if old_link:
            before.setdefault(old_link, broadcast["id"])
        touched = chdb.set_linked_chat(broadcast["id"], group["id"] if group else None)
        for c in touched:
            chdb.log_event(c["id"], me["id"], "settings", "ChangeLinkedChat",
                           {"prev": before.get(c["id"], 0), "new": c.get("linked_chat_id") or 0})
        for c in touched:
            await announce(client, me, c)
        return OK

    @on("channels.getGroupsForDiscussion")
    async def get_groups_for_discussion(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        return {"_": "messages.chats", "chats": [channel_tl(c, me) for c in chdb.groups_for_discussion(me["id"])]}

    # ======================= lists ===========================================

    @on("channels.getInactiveChannels")
    async def get_inactive_channels(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        found = chdb.get_inactive_channels(me["id"])
        return {"_": "messages.inactiveChats", "dates": [d for _, d in found],
                "chats": [channel_tl(c, me) for c, _ in found], "users": []}

    @on("channels.getChannelRecommendations")
    async def get_channel_recommendations(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        base = None
        inp = g(request.obj, "channel")
        if inp is not None:
            base = helpers.resolve_input_channel(inp, me)
            if base is None:
                return err(400, "CHANNEL_INVALID")
            if not readable(base, me):
                return err(400, "CHANNEL_PRIVATE")
        chats = chdb.recommend_channels(me["id"], base["id"] if base else None)
        return {"_": "messages.chats", "chats": [channel_tl(c, me) for c in chats]}

    @on("channels.getSendAs")
    async def get_send_as(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        resolved = helpers.resolve_input_peer(request.obj.peer, me)
        if resolved is None or resolved[0] != "chat" or resolved[1]["kind"] not in ("megagroup", "broadcast"):
            return err(400, "PEER_ID_INVALID")
        chat = resolved[1]
        if not readable(chat, me):
            return err(400, "CHANNEL_PRIVATE")
        import velkryn.methods.messages.send_as as send_as
        extra = [db.get_chat(cid) for cid in send_as.identities(me, chat)]
        peers = [{"_": "sendAsPeer", "peer": TL.from_dict({"_": "peerUser", "user_id": me["id"]})}] + [
            {"_": "sendAsPeer", "peer": TL.from_dict({"_": "peerChannel", "channel_id": c["id"]})} for c in extra]
        return {
            "_": "channels.sendAsPeers",
            "peers": [TL.from_dict(p) for p in peers],
            "chats": [channel_tl(c, me) for c in extra], "users": [user_tl(me, me)],
        }

    # ======================= search ==========================================

    def flood_tl(state: dict, *, remains=None) -> TL:
        return TL.from_dict({
            "_": "searchPostsFlood", "query_is_free": bool(state["query_is_free"]),
            "total_daily": state["total_daily"],
            "remains": state["remains"] if remains is None else remains,
            "wait_till": state["wait_till"], "stars_amount": state["stars_amount"],
        })

    @on("channels.checkSearchPostsFlood")
    async def check_search_posts_flood(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        key = chdb.search_query_key(g(request.obj, "query"), None)
        return flood_tl(chdb.search_posts_flood(me["id"], key))

    @on("channels.searchPosts")
    async def search_posts(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        hashtag = (g(request.obj, "hashtag", "") or "").strip().lstrip("#")
        query = (g(request.obj, "query", "") or "").strip()
        if hashtag and not re.fullmatch(r"\w+", hashtag):
            return err(400, "SEARCH_QUERY_EMPTY")
        if not hashtag and not query:
            return err(400, "SEARCH_QUERY_EMPTY")
        limit = max(1, min(int(request.obj.limit or 20), 100))
        offset_id = int(request.obj.offset_id or 0)
        key = chdb.search_query_key(query, hashtag)

        state = chdb.search_posts_flood(me["id"], key)
        paid = int(g(request.obj, "allow_paid_stars", 0) or 0) >= chdb.SEARCH_POSTS_STARS
        if not (state["query_is_free"] or state["remains"] > 0 or paid):
            # out of free searches: no results, just the flood info
            return {"_": "messages.messagesSlice", "count": 0, "messages": [], "topics": [],
                    "chats": [], "users": [], "search_flood": flood_tl(state)}
        if not state["query_is_free"]:
            if state["remains"] <= 0:                      # past the free daily quota: this search costs Stars
                import velkryn.methods.payments.payments as pay
                if pay.balance_of(me["id"]) < chdb.SEARCH_POSTS_STARS:
                    return err(400, "BALANCE_TOO_LOW")
                pay._add(me["id"], -chdb.SEARCH_POSTS_STARS, "search_posts", 0, None)
            chdb.log_search(me["id"], key)
            state = chdb.search_posts_flood(me["id"], key)

        rows, total = chdb.search_public_posts(query or None, hashtag or None, offset_id, limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        chats, seen = [], set()
        for r in rows:
            if r["to_chat_id"] not in seen:
                seen.add(r["to_chat_id"])
                chats.append(channel_tl(db.get_chat(r["to_chat_id"]), me))
        return {
            "_": "messages.messagesSlice", "count": total,
            "next_rate": rows[-1]["date"] if (rows and more) else None,
            "search_flood": flood_tl(state) if offset_id == 0 else None,
            "messages": [helpers.row_to_tl_message(r, me["id"]) for r in rows],
            "topics": [], "chats": chats,
            "users": helpers.users_tl_for_ids((r["from_user_id"] for r in rows), me),
        }

    # ======================= admin log =======================================

    def action_tl(ev: dict, viewer_id: int) -> TL:
        a, d = ev["action"], ev["data"]
        name = "channelAdminLogEventAction" + a
        peer_color = lambda v: chat_settings_mod.peer_color_tl((v or {}).get("color"), (v or {}).get("emoji")) \
            or TL.from_dict({"_": "peerColor", "color": None, "background_emoji_id": None})
        if a in ("ChangeTitle", "ChangeAbout", "ChangeUsername"):
            body = {"prev_value": d.get("prev") or "", "new_value": d.get("new") or ""}
        elif a == "ChangePhoto":
            def photo(pid, size):
                return TL.from_dict(helpers.photo_tl_dict(pid, size or 0) if pid else {"_": "photoEmpty", "id": 0})
            body = {"prev_photo": photo(d.get("prev"), d.get("prev_size")),
                    "new_photo": photo(d.get("new"), d.get("new_size"))}
        elif a in ("ToggleSignatures", "TogglePreHistoryHidden", "ToggleForum", "ToggleAntiSpam",
                   "ToggleAutotranslation", "ToggleSignatureProfiles", "ToggleInvites", "ToggleNoForwards"):
            body = {"new_value": bool(d.get("new"))}
        elif a == "ToggleSlowMode":
            body = {"prev_value": int(d.get("prev") or 0), "new_value": int(d.get("new") or 0)}
        elif a == "DeleteMessage":
            body = {"message": helpers.row_to_tl_message(d["row"], viewer_id)}
        elif a in ("ParticipantJoin", "ParticipantLeave"):
            body = {}
        elif a == "ParticipantInvite":
            body = {"participant": snapshot_tl(d["participant"], viewer_id)}
        elif a in ("ParticipantToggleBan", "ParticipantToggleAdmin"):
            body = {"prev_participant": snapshot_tl(d["prev"], viewer_id),
                    "new_participant": snapshot_tl(d["new"], viewer_id)}
        elif a == "ParticipantEditRank":  # layer 225: a member's tag changed
            body = {"user_id": int(d.get("target") or 0), "prev_rank": d.get("prev") or "", "new_rank": d.get("new") or ""}
        elif a in ("ParticipantJoinByInvite", "ParticipantJoinByRequest"):
            inv = d.get("invite") or {}
            invite = TL.from_dict({
                "_": "chatInviteExported", "revoked": False, "permanent": True,
                "link": inv.get("link", ""), "admin_id": inv.get("admin_id", ev["user_id"]),
                "date": inv.get("date", ev["date"]), "usage": inv.get("usage"),
            })
            body = {"invite": invite}
            if a == "ParticipantJoinByRequest":
                body["approved_by"] = d.get("approved_by", ev["user_id"])
        elif a == "DefaultBannedRights":
            body = {"prev_banned_rights": helpers.chat_banned_rights_tl(d.get("prev") or {}, 0),
                    "new_banned_rights": helpers.chat_banned_rights_tl(d.get("new") or {}, 0)}
        elif a in ("ChangeStickerSet", "ChangeEmojiStickerSet"):
            def sset(v):
                if not v:
                    return TL.from_dict({"_": "inputStickerSetEmpty"})
                return TL.from_dict({"_": "inputStickerSetID", "id": v["id"], "access_hash": v.get("access_hash", 0)})
            body = {"prev_stickerset": sset(d.get("prev")), "new_stickerset": sset(d.get("new"))}
        elif a == "ChangeLinkedChat":
            body = {"prev_value": int(d.get("prev") or 0), "new_value": int(d.get("new") or 0)}
        elif a == "ChangeLocation":
            empty = TL.from_dict({"_": "channelLocationEmpty"})
            body = {"prev_value": location_tl(d.get("prev")) or empty, "new_value": location_tl(d.get("new")) or empty}
        elif a == "ChangeUsernames":
            body = {"prev_value": list(d.get("prev") or []), "new_value": list(d.get("new") or [])}
        elif a in ("ChangePeerColor", "ChangeProfilePeerColor"):
            body = {"prev_value": peer_color(d.get("prev")), "new_value": peer_color(d.get("new"))}
        elif a == "ChangeAvailableReactions":
            body = {"prev_value": reactions_mod.chat_reactions_tl(d.get("prev")),
                    "new_value": reactions_mod.chat_reactions_tl(d.get("new"))}
        elif a == "ChangeEmojiStatus":
            empty = TL.from_dict({"_": "emojiStatusEmpty"})
            body = {"prev_value": emoji_status_tl(d.get("prev")) or empty,
                    "new_value": emoji_status_tl(d.get("new")) or empty}
        else:
            raise ValueError(f"unknown admin log action {a}")
        return TL.from_dict({"_": name, **body})

    def event_user_ids(ev: dict) -> set[int]:
        ids = {ev["user_id"]}
        d = ev["data"]
        for key in ("prev", "new", "participant"):
            s = d.get(key)
            if isinstance(s, dict) and "user_id" in s and "k" in s:
                ids.add(s["user_id"])
                ids.update(x for x in (s.get("inviter_id"), s.get("kicked_by")) if x)
        if isinstance(d.get("row"), dict):
            ids.add(d["row"]["from_user_id"])
        if d.get("approved_by"):
            ids.add(d["approved_by"])
        if ev.get("action") == "ParticipantEditRank" and d.get("target"):
            ids.add(int(d["target"]))
        return ids

    @on("channels.getAdminLog")
    async def get_admin_log(client, request, session_id):
        me, chat, e = load(client, request.obj.channel, admin=True)
        if e:
            return e
        flt = g(request.obj, "events_filter")
        categories = None
        if flt is not None:
            picked = {c for c in chdb.LOG_CATEGORIES if g(flt, c, False)}
            categories = picked or None  # a filter without any flag means "everything"
        admins = g(request.obj, "admins")
        admin_ids = None
        if admins is not None:
            admin_ids = {u["id"] for u in (helpers.resolve_input_user(i, me) for i in admins) if u}
        events = chdb.get_events(
            chat["id"], categories=categories, admin_ids=admin_ids, q=(request.obj.q or "").strip(),
            max_id=int(request.obj.max_id or 0), min_id=int(request.obj.min_id or 0),
            limit=int(request.obj.limit or chdb.ADMIN_LOG_LIMIT),
        )
        user_ids: set[int] = set()
        out = []
        for ev in events:
            if ev["action"] == "ParticipantEditRank" and (getattr(client, "layer", None) or 0) < 225:
                continue  # this action exists only from layer 225
            out.append(TL.from_dict({"_": "channelAdminLogEvent", "id": ev["id"], "date": ev["date"],
                                     "user_id": ev["user_id"], "action": action_tl(ev, me["id"])}))
            user_ids |= event_user_ids(ev)
        return {"_": "channels.adminLogResults", "events": out, "chats": [channel_tl(chat, me)],
                "users": helpers.users_tl_for_ids(sorted(user_ids), me)}

    # ======================= join requests ===================================

    async def admit(client, me, chat, user):
        """Approve one pending request: add the member + a service message."""
        chdb.remove_join_request(chat["id"], user["id"])
        chdb.mark_importer_joined(chat["id"], user["id"], me["id"])
        chdb.clear_left(user["id"], chat["id"])
        chat = db.add_chat_user(chat["id"], user["id"], me["id"])
        service = db.add_chat_service_message(user["id"], chat["id"], "chat_add_user", {"users": [user["id"]]})
        row = db.get_chat_history(chat["id"], limit=1)[0]
        pts = db.bump_chat_pts(chat["id"])
        invite = db.get_or_create_permanent_invite(chat["id"], chat["creator_id"])
        chdb.log_event(chat["id"], me["id"], "join", "ParticipantJoinByRequest", {
            "approved_by": me["id"],
            "invite": {"link": f"https://t.me/joinchat/{invite['hash']}", "admin_id": invite["creator_id"],
                       "date": invite["created_at"], "usage": invite["usage"]},
        }, chdb._user_search_text(user["id"]))
        upd = TL.from_dict({"_": "updateNewChannelMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                            "pts": pts, "pts_count": 1})
        return chat, upd, service["date"]

    async def process_requests(client, me, chat, user_ids: list[int], approved: bool):
        updates, date = [], int(time.time())
        for uid in user_ids:
            u = db.get_user(uid)
            if approved and u is not None and not chdb.is_kicked(chat["id"], uid):
                chat, upd, date = await admit(client, me, chat, u)
                updates.append(upd)
            else:
                chdb.remove_join_request(chat["id"], uid)
                chdb.forget_importer(chat["id"], uid)
            db.get_conn().execute("UPDATE join_guard_queries SET status='done' WHERE chat_id=? AND user_id=?", (chat["id"], uid))
        db.get_conn().commit()
        d = await helpers.sync_updates(
            client, updates, helpers.users_tl_for_ids(members_of(chat) + [me["id"]], me),
            [channel_tl(chat, me)], date)
        await notify_pending_requests(client, chat)
        return TL.from_dict(d)

    def peer_channel_for_requests(client, peer):
        me = current_user(client)
        if me is None:
            return None, None, unauth
        resolved = helpers.resolve_input_peer(peer, me)
        if resolved is None or resolved[0] != "chat" or resolved[1]["kind"] not in ("megagroup", "broadcast"):
            return me, None, err(400, "PEER_ID_INVALID")
        if not chdb.can(resolved[1], me["id"], "invite_users"):
            return me, None, err(403, "CHAT_ADMIN_REQUIRED")
        return me, resolved[1], None

    @on("messages.hideChatJoinRequest")
    async def hide_chat_join_request(client, request, session_id):
        me, chat, e = peer_channel_for_requests(client, request.obj.peer)
        if e:
            return e
        user = helpers.resolve_input_user(request.obj.user_id, me)
        if user is None or not chdb.has_join_request(chat["id"], user["id"]):
            return err(400, "HIDE_REQUESTER_MISSING")
        return await process_requests(client, me, chat, [user["id"]], bool(g(request.obj, "approved", False)))

    @on("messages.hideAllChatJoinRequests")
    async def hide_all_chat_join_requests(client, request, session_id):
        me, chat, e = peer_channel_for_requests(client, request.obj.peer)
        if e:
            return e
        ids = chdb.clear_join_requests(chat["id"])
        if not ids:
            return err(400, "HIDE_REQUESTER_MISSING")
        return await process_requests(client, me, chat, ids, bool(g(request.obj, "approved", False)))

    @on("messages.getChatInviteImporters")
    async def get_chat_invite_importers(client, request, session_id):
        me, chat, e = peer_channel_for_requests(client, request.obj.peer)
        if e:
            return e
        link = (g(request.obj, "link", "") or "").strip().rstrip("/").rsplit("/", 1)[-1].lstrip("+")
        off_user = helpers.resolve_input_user(request.obj.offset_user, me) if request.obj.offset_user else None
        off_uid = off_user["id"] if off_user else 0
        limit = max(1, min(int(request.obj.limit or 50), 100))
        q = g(request.obj, "q", "") or ""
        offset_date = int(request.obj.offset_date or 0)
        if not g(request.obj, "requested", False):
            # members who came in through an invite link (all links, or just the one asked for)
            rows = chdb.get_importers(chat["id"], link, offset_date=offset_date, offset_user=off_uid, limit=limit, q=q)
            importers = [TL.from_dict({"_": "chatInviteImporter", "user_id": r["user_id"], "date": r["date"],
                                       "requested": r["approved_by"] is not None,
                                       "approved_by": r["approved_by"], "about": None}) for r in rows]
            return {"_": "messages.chatInviteImporters", "count": chdb.count_importers(chat["id"], link),
                    "importers": importers, "users": helpers.users_tl_for_ids((r["user_id"] for r in rows), me)}
        rows = chdb.get_join_requests(chat["id"], offset_date=offset_date, offset_user=off_uid, limit=limit, q=q)
        pending = chdb.count_join_requests(chat["id"])
        if link:                                                  # only the requests that came through this link
            only = chdb.pending_link_users(chat["id"], link)
            rows = [r for r in rows if r["user_id"] in only]
            pending = len(only)
        importers = [TL.from_dict({"_": "chatInviteImporter", "requested": True, "user_id": r["user_id"],
                                   "date": r["date"], "about": None, "approved_by": None}) for r in rows]
        return {"_": "messages.chatInviteImporters", "count": pending,
                "importers": importers, "users": helpers.users_tl_for_ids((r["user_id"] for r in rows), me)}
