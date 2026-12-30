"""Layer 228 communities.* - real implementation (no stubs).

A community is a row in `chats` with kind='community' (no chat_participants rows: it has no own dialog/members).
  admin            = the creator of the community
  membership       = creator, or member of at least one linked chat
  links            = table community_peers (status 'linked' | 'pending'; visible = shown in the community)
  pending requests = a channel/supergroup admin asked to join; the community admin approves / rejects
  collapsed        = per-user flag (community_collapsed)
  bans             = community_bans; a banned user is removed from every linked chat (chat_bans, view_messages)
"""
from __future__ import annotations

import json
import time

import velkryn.access_hash as ah_mod
import velkryn.db as db
from velkryn.tl import TL

KINDS = ("megagroup", "broadcast")
MAX_TITLE = 128
MAX_ABOUT = 255
_ready = False


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _ensure():
    global _ready
    if _ready:
        return
    c = db.get_conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS community_meta (
            community_id INTEGER PRIMARY KEY, about TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS community_peers (
            community_id INTEGER NOT NULL, peer_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'linked', visible INTEGER NOT NULL DEFAULT 1,
            can_view_history INTEGER NOT NULL DEFAULT 1, requested_by INTEGER NOT NULL, date INTEGER NOT NULL,
            seq INTEGER PRIMARY KEY AUTOINCREMENT, UNIQUE (community_id, peer_id));
        CREATE INDEX IF NOT EXISTS idx_community_peers_peer ON community_peers (peer_id);
        CREATE TABLE IF NOT EXISTS community_collapsed (
            community_id INTEGER NOT NULL, user_id INTEGER NOT NULL, PRIMARY KEY (community_id, user_id));
        CREATE TABLE IF NOT EXISTS community_bans (
            community_id INTEGER NOT NULL, user_id INTEGER NOT NULL, banned_by INTEGER NOT NULL, date INTEGER NOT NULL,
            PRIMARY KEY (community_id, user_id));
    """)
    c.commit()
    _ready = True


# ------------------------------------------------------------------ lookups
def get_community(cid):
    _ensure()
    row = db.get_chat(int(cid))
    return row if row is not None and row.get("kind") == "community" else None


def resolve_community(inp, me):
    """InputChannel -> community row (access_hash checked per viewer) or None."""
    if inp is None or getattr(inp, "_", "") != "inputChannel":
        return None
    comm = get_community(inp.channel_id)
    if comm is None or not ah_mod.check(ah_mod.CHANNEL, comm["id"], inp.access_hash, me["id"]):
        return None
    return comm


def is_admin(comm, uid):
    return comm["creator_id"] == uid


def is_banned(cid, uid):
    return db.get_conn().execute("SELECT 1 FROM community_bans WHERE community_id=? AND user_id=?", (cid, uid)).fetchone() is not None


def linked_ids(cid, status="linked"):
    return [r["peer_id"] for r in db.get_conn().execute(
        "SELECT peer_id FROM community_peers WHERE community_id=? AND status=? ORDER BY seq", (cid, status))]


def is_member(comm, uid):
    if comm["creator_id"] == uid:
        return True
    if is_banned(comm["id"], uid):
        return False
    return any(db.is_chat_member(p, uid) for p in linked_ids(comm["id"]))


def _peer_admin(chat, uid):
    return chat["creator_id"] == uid or db.is_chat_admin(chat["id"], uid)


def link_of(peer_id):
    _ensure()
    r = db.get_conn().execute("SELECT * FROM community_peers WHERE peer_id=? ORDER BY (status='linked') DESC LIMIT 1", (peer_id,)).fetchone()
    return dict(r) if r else None


def linked_community_for(chat_id, viewer_id):
    """Value of channel.linked_community_id for this viewer (None when not linked / not visible to them)."""
    try:
        r = db.get_conn().execute("SELECT * FROM community_peers WHERE peer_id=? AND status='linked'", (chat_id,)).fetchone()
    except Exception:
        return None
    if r is None:
        return None
    comm = db.get_chat(r["community_id"])
    if comm is None:
        return None
    if r["visible"] or is_admin(comm, viewer_id) or db.is_chat_member(chat_id, viewer_id):
        return r["community_id"]
    return None


# ------------------------------------------------------------------ TL
def community_tl(comm, me_id):
    creator = comm["creator_id"] == me_id
    d = {"_": "community", "creator": creator, "left": not is_member(comm, me_id), "min": False,
         "collapsed_in_dialogs": db.get_conn().execute(
             "SELECT 1 FROM community_collapsed WHERE community_id=? AND user_id=?", (comm["id"], me_id)).fetchone() is not None,
         "id": comm["id"], "access_hash": ah_mod.channel(comm["id"], me_id), "title": comm["title"],
         "photo": TL.from_dict({"_": "chatPhotoEmpty"}), "date": comm["date"]}
    if creator:
        d["admin_rights"] = TL.from_dict({"_": "chatAdminRights", **{f: True for f in db.ADMIN_RIGHT_FIELDS}})
    return TL.from_dict(d)


def _forbidden(comm, me_id):
    return TL.from_dict({"_": "communityForbidden", "id": comm["id"], "access_hash": ah_mod.channel(comm["id"], me_id),
                         "title": comm["title"]})


# ------------------------------------------------------------------ registration
def register(pilt, helpers) -> None:
    _ensure()
    cu = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message
    to_chan = helpers.to_tl_channel
    c = db.get_conn()

    def me_or_none(client):
        return cu(client)

    def channels_tl(ids, me_id):
        out = []
        for i in ids:
            ch = db.get_chat(i)
            if ch is not None and ch["kind"] in KINDS:
                out.append(TL.from_dict(to_chan(ch, me_id)))
        return out

    def users_for(ids, me):
        ids = sorted({int(i) for i in ids if i})
        return helpers.users_tl_for_ids(ids, me) if ids else []

    def updates(upds, users, chats):
        return TL.from_dict(helpers.build_updates(upds, users, chats, int(time.time())))

    def chan_update(cid):
        return TL.from_dict({"_": "updateChannel", "channel_id": cid})

    async def notify(client, uids, chat_ids):
        """updateChannel for the changed chats to everyone concerned (their linked_community_id changed)."""
        for uid in {u for u in uids if u}:
            try:
                u = db.get_user(uid)
                chats = channels_tl(chat_ids, uid)
                env = updates([chan_update(i) for i in chat_ids], [], chats)
                await client.server.push_to_users({uid}, env, exclude_client=None)
            except Exception:
                pass

    def need_comm(me, inp):
        comm = resolve_community(inp, me)
        if comm is None:
            return None, _err(400, "CHANNEL_INVALID")
        return comm, None

    def need_admin(me, inp):
        comm, e = need_comm(me, inp)
        if e:
            return None, e
        if not is_admin(comm, me["id"]):
            return None, _err(400, "CHAT_ADMIN_REQUIRED")
        return comm, None

    def peer_channel(me, peer):
        r = helpers.resolve_input_peer(peer, me, allow_private=True)
        if r is None or r[0] != "chat" or r[1]["kind"] not in KINDS:
            return None
        return r[1]

    # ---------------------------------------------------------------- create
    @on("communities.create")
    async def community_create(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        title = (o.title or "").strip()
        if not title: return _err(400, "TITLE_EMPTY")
        if len(title) > MAX_TITLE: return _err(400, "TITLE_TOO_LONG")
        about = (getattr(o, "about", None) or "").strip()
        if len(about) > MAX_ABOUT: return _err(400, "CHAT_ABOUT_TOO_LONG")
        ch = peer_channel(me, o.peer)
        if ch is None: return _err(400, "PEER_ID_INVALID")
        if not _peer_admin(ch, me["id"]): return _err(400, "CHAT_ADMIN_REQUIRED")
        if link_of(ch["id"]) is not None: return _err(400, "PEER_ALREADY_IN_COMMUNITY")
        now = int(time.time())
        cid = db._next_global_id(c)
        c.execute("INSERT INTO chats (id, title, creator_id, version, date, kind, access_hash, about) VALUES (?,?,?,1,?,'community',?,?)",
                  (cid, title, me["id"], now, 0, about))
        c.execute("INSERT INTO community_meta (community_id, about) VALUES (?,?)", (cid, about))
        c.execute("INSERT INTO community_peers (community_id, peer_id, status, visible, requested_by, date) VALUES (?,?,'linked',?,?,?)",
                  (cid, ch["id"], 0 if getattr(o, "hidden", False) else 1, me["id"], now))  # layer 229: hidden = link not shown in the community
        c.commit()
        comm = get_community(cid)
        chats = [community_tl(comm, me["id"])] + channels_tl([ch["id"]], me["id"])
        return updates([chan_update(ch["id"])], users_for([me["id"]], me), chats)

    # ---------------------------------------------------------------- link / unlink / visibility
    @on("communities.togglePeerLink")
    async def community_toggle_peer_link(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_comm(me, o.community)
        if e: return e
        visible, hidden, deleted = (bool(getattr(o, k, False)) for k in ("visible", "hidden", "deleted"))
        if visible + hidden + deleted != 1: return _err(400, "FLAGS_INVALID")
        ch = peer_channel(me, o.peer)
        if ch is None: return _err(400, "PEER_ID_INVALID")
        cadm, padm = is_admin(comm, me["id"]), _peer_admin(ch, me["id"])
        row = c.execute("SELECT * FROM community_peers WHERE community_id=? AND peer_id=?", (comm["id"], ch["id"])).fetchone()
        if deleted:
            if row is None: return _err(400, "PEER_ID_INVALID")
            if not (cadm or padm): return _err(400, "CHAT_ADMIN_REQUIRED")
            c.execute("DELETE FROM community_peers WHERE community_id=? AND peer_id=?", (comm["id"], ch["id"])); c.commit()
        elif row is not None:
            if not (cadm or padm): return _err(400, "CHAT_ADMIN_REQUIRED")
            c.execute("UPDATE community_peers SET visible=? WHERE community_id=? AND peer_id=?", (1 if visible else 0, comm["id"], ch["id"])); c.commit()
        else:
            if not padm: return _err(400, "CHAT_ADMIN_REQUIRED")  # only the admin of the chat can offer it
            if is_banned(comm["id"], me["id"]): return _err(400, "USER_BANNED_IN_CHANNEL")
            if link_of(ch["id"]) is not None: return _err(400, "PEER_ALREADY_IN_COMMUNITY")
            status = "linked" if cadm else "pending"  # the community admin links his own chats at once
            c.execute("INSERT INTO community_peers (community_id, peer_id, status, visible, requested_by, date) VALUES (?,?,?,?,?,?)",
                      (comm["id"], ch["id"], status, 1 if visible else 0, me["id"], int(time.time()))); c.commit()
        await notify(client, {comm["creator_id"], ch["creator_id"], me["id"]}, [ch["id"]])
        return {"_": "boolTrue"}

    @on("communities.getJoinedCommunities")
    async def community_joined(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        out = []
        for r in c.execute("SELECT id FROM chats WHERE kind='community' ORDER BY id").fetchall():
            comm = get_community(r["id"])
            if comm is not None and is_member(comm, me["id"]):
                out.append(community_tl(comm, me["id"]))
        return {"_": "messages.chats", "chats": out}

    @on("communities.toggleCommunityCollapsedInDialogs")
    async def community_collapse(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_comm(me, o.community)
        if e: return e
        if not is_member(comm, me["id"]): return _err(400, "CHANNEL_PRIVATE")
        if getattr(o, "collapsed", False):
            c.execute("INSERT OR IGNORE INTO community_collapsed (community_id, user_id) VALUES (?,?)", (comm["id"], me["id"]))
        else:
            c.execute("DELETE FROM community_collapsed WHERE community_id=? AND user_id=?", (comm["id"], me["id"]))
        c.commit()
        return updates([], users_for([me["id"]], me), [community_tl(comm, me["id"])])

    # ---------------------------------------------------------------- link requests
    @on("communities.getPeerLinkRequests")
    async def community_requests(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_admin(me, o.community)
        if e: return e
        try:
            off = int(o.offset) if o.offset else 0
        except ValueError:
            return _err(400, "OFFSET_INVALID")
        limit = max(1, min(int(o.limit or 50), 100))
        total = c.execute("SELECT COUNT(*) n FROM community_peers WHERE community_id=? AND status='pending'", (comm["id"],)).fetchone()["n"]
        rows = c.execute("SELECT * FROM community_peers WHERE community_id=? AND status='pending' AND seq>? ORDER BY seq LIMIT ?",
                         (comm["id"], off, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        reqs = [TL.from_dict({"_": "communityPeerRequest", "visible": bool(r["visible"]),
                              "peer": {"_": "peerChannel", "channel_id": r["peer_id"]},
                              "requested_by": r["requested_by"], "date": r["date"]}) for r in rows]
        d = {"_": "communities.peerLinkRequests", "total_count": total, "requests": reqs,
             "chats": channels_tl([r["peer_id"] for r in rows], me["id"]),
             "users": users_for([r["requested_by"] for r in rows], me)}
        if more and rows:
            d["next_offset"] = str(rows[-1]["seq"])
        return d

    async def resolve_requests(client, me, comm, rows, reject):
        ids = [r["peer_id"] for r in rows]
        for r in rows:
            if reject:
                c.execute("DELETE FROM community_peers WHERE community_id=? AND peer_id=?", (comm["id"], r["peer_id"]))
            else:
                c.execute("UPDATE community_peers SET status='linked' WHERE community_id=? AND peer_id=?", (comm["id"], r["peer_id"]))
        c.commit()
        await notify(client, {comm["creator_id"], *[r["requested_by"] for r in rows]}, ids)

    @on("communities.togglePeerLinkRequestApproval")
    async def community_approve(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_admin(me, o.community)
        if e: return e
        ch = peer_channel(me, o.peer)
        if ch is None: return _err(400, "PEER_ID_INVALID")
        row = c.execute("SELECT * FROM community_peers WHERE community_id=? AND peer_id=? AND status='pending'", (comm["id"], ch["id"])).fetchone()
        if row is None: return _err(400, "PEER_ID_INVALID")
        await resolve_requests(client, me, comm, [row], bool(getattr(o, "reject", False)))
        return {"_": "boolTrue"}

    @on("communities.toggleAllPeerLinkRequestApproval")
    async def community_approve_all(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_admin(me, o.community)
        if e: return e
        rows = c.execute("SELECT * FROM community_peers WHERE community_id=? AND status='pending'", (comm["id"],)).fetchall()
        if rows:
            await resolve_requests(client, me, comm, rows, bool(getattr(o, "reject", False)))
        return {"_": "boolTrue"}

    # ---------------------------------------------------------------- bans
    @on("communities.toggleParticipantBanned")
    async def community_ban(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_admin(me, o.community)
        if e: return e
        r = helpers.resolve_input_peer(o.participant, me)
        if r is None or r[0] != "user": return _err(400, "PARTICIPANT_ID_INVALID")
        uid = r[1]["id"]
        if uid == comm["creator_id"]: return _err(400, "USER_ADMIN_INVALID")
        chat_ids = linked_ids(comm["id"])
        if getattr(o, "unban", False):
            c.execute("DELETE FROM community_bans WHERE community_id=? AND user_id=?", (comm["id"], uid))
            for cid in chat_ids:  # lift the bans this community put on the user
                b = db.get_chat_ban(cid, uid)
                if b is not None and b.get("kicked_by") == comm["creator_id"]:
                    c.execute("DELETE FROM chat_bans WHERE chat_id=? AND user_id=?", (cid, uid))
            c.commit()
            return {"_": "boolTrue"}
        c.execute("INSERT OR REPLACE INTO community_bans (community_id, user_id, banned_by, date) VALUES (?,?,?,?)",
                  (comm["id"], uid, me["id"], int(time.time())))
        for cid in chat_ids:
            ch = db.get_chat(cid)
            if ch is None or ch["creator_id"] == uid: continue
            rights = {"view_messages": True, "send_messages": True, "send_media": True, "send_stickers": True,
                      "send_gifs": True, "send_games": True, "send_inline": True, "embed_links": True, "send_polls": True,
                      "change_info": True, "invite_users": True, "pin_messages": True}
            db.set_chat_ban(cid, uid, rights, 0, comm["creator_id"])
            c.execute("DELETE FROM chat_participants WHERE chat_id=? AND user_id=?", (cid, uid))
        c.commit()
        await notify(client, {uid, me["id"]}, chat_ids)
        return {"_": "boolTrue"}

    @on("communities.getParticipantJoinedChats")
    async def community_joined_chats(client, request, session_id):
        me = me_or_none(client)
        if me is None: return unauth
        o = request.obj
        comm, e = need_admin(me, o.community)
        if e: return e
        r = helpers.resolve_input_peer(o.participant, me)
        if r is None or r[0] != "user": return _err(400, "PARTICIPANT_ID_INVALID")
        uid = r[1]["id"]
        created, joined = [], []
        for cid in linked_ids(comm["id"]):
            ch = db.get_chat(cid)
            if ch is None: continue
            if ch["creator_id"] == uid: created.append(cid)
            elif db.is_chat_member(cid, uid): joined.append(cid)
        return {"_": "communities.participantJoinedChats", "creator_chat_ids": created, "joined_chat_ids": joined,
                "chats": channels_tl(created + joined, me["id"]), "users": users_for([uid], me)}
