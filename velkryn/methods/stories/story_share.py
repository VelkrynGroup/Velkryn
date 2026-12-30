"""Forwarding of stories.

* repost: ``stories.sendStory(fwd_from_id, fwd_from_story, fwd_modified)`` makes a new story that carries a
  ``storyFwdHeader`` (columns ``fwd_peer_id`` / ``fwd_story_id`` / ``fwd_modified`` of ``stories``).  The header always points
  at the ORIGINAL story (a repost of a repost keeps the first author).  For a user the link to the author is shown only to
  viewers allowed by the author's "Forwards" privacy rule, the others get ``from_name``.
* share to a chat: ``messages.sendMedia(inputMediaStory)`` stores ``{"t": "story", "peer", "id"}`` and renders
  ``messageMediaStory`` (the story itself is attached only for viewers who may still see it).
* what may be forwarded: own stories, channel stories and public ("everyone") stories; never ``noforwards`` stories of
  somebody else; expired (not pinned) and invisible stories are ``STORY_ID_INVALID``.
* counters: ``storyViews.forwards_count`` = reposts + messages with the story; ``stats.getStoryPublicForwards`` lists the
  public ones (reposts on public profiles, copies in public channels / supergroups).
"""
from __future__ import annotations

import json
import time

import velkryn.db as db
from velkryn.tl import TL

_H = None

PUBLIC_FORWARDS_CAP = 1000


def err(code: int, msg: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def init_tables(conn) -> None:
    db._ensure_columns(conn, "stories", {"fwd_peer_id": "INTEGER", "fwd_story_id": "INTEGER", "fwd_modified": "INTEGER"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stories_fwd ON stories(fwd_peer_id, fwd_story_id)")
    conn.commit()


def _alive(story: dict | None) -> bool:
    return bool(story) and not story["deleted"] and (story["pinned"] or story["expire_date"] > time.time())


def check_source(me_id: int, key: int, story: dict | None) -> dict | None:
    """rpc error if `me_id` may not forward `story` (kept under `key`), else None."""
    is_owner = _H.story_is_owner(key, me_id)
    if not _alive(story) or not (is_owner or db.can_view_story(story, me_id)):
        return err(400, "STORY_ID_INVALID")
    if is_owner:
        return None
    if story["noforwards"] or (key > 0 and story["privacy_type"] != "everyone"):
        return err(403, "CHAT_FORWARDS_RESTRICTED")
    return None


def origin_of(key: int, story: dict) -> tuple[int, int, bool]:
    """(peer key, story id, modified) a repost of `story` has to point at: the original, not the intermediate."""
    if story.get("fwd_peer_id"):
        return story["fwd_peer_id"], story["fwd_story_id"], bool(story.get("fwd_modified"))
    return key, story["story_id"], False


def set_repost(key: int, story_id: int, origin: tuple[int, int, bool], modified: bool) -> None:
    conn = db.get_conn()
    conn.execute("UPDATE stories SET fwd_peer_id = ?, fwd_story_id = ?, fwd_modified = ? WHERE peer_id = ? AND story_id = ?",
                 (origin[0], origin[1], int(modified or origin[2]), key, story_id))
    conn.commit()


def fwd_header_tl(story: dict, viewer_id: int | None) -> TL | None:
    src = story.get("fwd_peer_id")
    if not src:
        return None
    d: dict = {"_": "storyFwdHeader", "modified": bool(story.get("fwd_modified"))}
    if src < 0:
        d.update({"from": TL.from_dict({"_": "peerChannel", "channel_id": -src}), "story_id": story["fwd_story_id"]})
    elif viewer_id is not None and db.check_privacy(src, "Forwards", viewer_id):
        d.update({"from": TL.from_dict({"_": "peerUser", "user_id": src}), "story_id": story["fwd_story_id"]})
    else:
        u = db.get_user(src) or {}
        d["from_name"] = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
    return TL.from_dict(d)


def source_peer_keys(key: int) -> list[int]:
    """Authors of the originals that stories of `key` repost (so their user / channel objects can be sent along)."""
    rows = db.get_conn().execute("SELECT DISTINCT fwd_peer_id FROM stories WHERE peer_id = ? AND fwd_peer_id IS NOT NULL "
                                 "AND deleted = 0 LIMIT 100", (key,)).fetchall()
    return [r[0] for r in rows]


def forwards_count(key: int, story_id: int) -> int:
    conn = db.get_conn()
    n = conn.execute("SELECT COUNT(*) FROM stories WHERE fwd_peer_id = ? AND fwd_story_id = ? AND deleted = 0",
                     (key, story_id)).fetchone()[0]
    n += conn.execute("SELECT COUNT(*) FROM messages WHERE media_kind = 'story' "
                      "AND json_extract(media, '$.peer') = ? AND json_extract(media, '$.id') = ?",
                      (key, story_id)).fetchone()[0]
    return n


# ---- message media ---------------------------------------------------------

def resolve_media(media, me: dict):
    """inputMediaStory -> ({"t": "story", ...}, "story", None)."""
    tgt, e = _H.story_target(me, media.peer)
    if e is not None:
        return None, None, e
    key = tgt[0]
    e = check_source(me["id"], key, db.get_story(key, media.id))
    if e is not None:
        from loguru import logger
        logger.warning("sendMedia(inputMediaStory) peer={k} story={s}: {m}", k=key, s=media.id, m=e["error_message"])
        return None, None, e
    return {"t": "story", "peer": key, "id": media.id}, "story", None


def media_tl(media: dict, row: dict, viewer_id):
    if media.get("t") != "story":
        return None
    key, sid = media["peer"], media["id"]
    d = {"_": "messageMediaStory", "peer": _H.story_peer_tl(key), "id": sid}
    story = db.get_story(key, sid)
    if viewer_id is not None and _alive(story) and (_H.story_is_owner(key, viewer_id) or db.can_view_story(story, viewer_id)):
        d["story"] = _H.story_item_tl(story, for_owner=_H.story_is_owner(key, viewer_id), viewer_id=viewer_id)
    return TL.from_dict(d)


# ---- public forwards ---------------------------------------------------------

def public_forwards(key: int, story_id: int) -> list[tuple[int, str, tuple]]:
    """[(date, kind, ref)] newest first.  kind 'story': ref = (peer key, story id); kind 'msg': ref = (message id,)."""
    conn = db.get_conn()
    out: list = []
    now = int(time.time())
    for r in conn.execute("SELECT peer_id, story_id, date, privacy_type, pinned, expire_date FROM stories "
                          "WHERE fwd_peer_id = ? AND fwd_story_id = ? AND deleted = 0", (key, story_id)).fetchall():
        if r["pinned"] or r["expire_date"] > now:
            if r["peer_id"] < 0:
                ch = db.get_chat(-r["peer_id"])
                public = bool(ch and ch.get("username"))
            else:
                public = r["privacy_type"] == "everyone"
            if public:
                out.append((r["date"], "story", (r["peer_id"], r["story_id"])))
    for r in conn.execute("SELECT m.id, m.date FROM messages m JOIN chats c ON c.id = m.to_chat_id "
                          "WHERE m.media_kind = 'story' AND json_extract(m.media, '$.peer') = ? "
                          "AND json_extract(m.media, '$.id') = ? AND c.username IS NOT NULL AND c.username != ''",
                          (key, story_id)).fetchall():
        out.append((r["date"], "msg", (r["id"],)))
    out.sort(key=lambda x: x[0], reverse=True)
    return out[:PUBLIC_FORWARDS_CAP]


def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    init_tables(db.get_conn())
    helpers.media_resolvers["inputMediaStory"] = resolve_media
    helpers.media_renderers.append(media_tl)

    # A story shared into a chat must be answered with the FULL Updates (updateMessageID + updateNewMessage carrying the
    # messageMediaStory with the story itself) and with the story author's user / channel object. A private chat otherwise
    # gets updateShortSentMessage (no message body, no author) and the client never confirms the bubble: it stays on the
    # red "!" until restart.
    def _expand_story(client, request, res):
        media = getattr(request.obj, "media", None)
        if getattr(media, "_", "") != "inputMediaStory" or res is None:
            return res
        try:
            me = helpers.current_user(client)
            r = TL.from_dict(res) if isinstance(res, dict) else res
            kind = getattr(r, "_", "")
            if me is None or kind == "rpc_error":
                return res
            tgt, e = helpers.story_target(me, media.peer)
            if e is not None:
                return res
            owners_u, owners_c = helpers.story_owner_objs(tgt[0], me["id"])
            if kind == "updateShortSentMessage":
                row = db.get_message(r.id)
                if row is None:
                    return res
                uids = {me["id"]}
                for k in ("from_user_id", "to_user_id"):
                    if row.get(k):
                        uids.add(int(row[k]))
                ups = [TL.from_dict({"_": "updateMessageID", "id": r.id, "random_id": getattr(request.obj, "random_id", 0)}),
                       TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, me["id"]),
                                     "pts": r.pts, "pts_count": r.pts_count})]
                users = list(helpers.users_tl_for_ids(uids, me))
                have = {getattr(u, "id", None) for u in users}
                users += [u for u in owners_u if getattr(u, "id", None) not in have]
                return TL.from_dict(helpers.build_updates(ups, users, list(owners_c), r.date))
            if kind in ("updates", "updatesCombined"):
                have_u = {getattr(u, "id", None) for u in r.users}
                have_c = {getattr(c, "id", None) for c in r.chats}
                r.users.extend(u for u in owners_u if getattr(u, "id", None) not in have_u)
                r.chats.extend(c for c in owners_c if getattr(c, "id", None) not in have_c)
            return r
        except Exception:
            from loguru import logger
            logger.exception("sendMedia(inputMediaStory): could not expand the answer")
            return res

    pilt.result_filters["messages.sendMedia"].insert(0, _expand_story)

    async def story_public_forwards(client, request, session_id):
        me = helpers.current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        tgt, e = helpers.story_target(me, request.obj.peer)
        if e is not None:
            return e
        key = tgt[0]
        if not helpers.story_is_owner(key, me["id"]):
            return err(400, "CHAT_ADMIN_REQUIRED")
        if db.get_story(key, request.obj.id) is None:
            return err(400, "STORY_ID_INVALID")
        try:
            start = int(request.obj.offset) if request.obj.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        limit = max(1, min(int(request.obj.limit or 50), 100))
        items = public_forwards(key, request.obj.id)
        page = items[start:start + limit]
        forwards, user_ids, chats, seen_chats = [], {me["id"]}, [], set()

        def add_chat(c):
            if c is not None and c["id"] not in seen_chats:
                seen_chats.add(c["id"])
                chats.append(helpers.chat_or_channel_tl(c, me["id"]))

        for _date, kind, ref in page:
            if kind == "story":
                pkey, sid = ref
                story = db.get_story(pkey, sid)
                if story is None:
                    continue
                forwards.append(TL.from_dict({"_": "publicForwardStory", "peer": helpers.story_peer_tl(pkey),
                                              "story": helpers.story_item_tl(story, for_owner=False, viewer_id=me["id"])}))
                if pkey < 0:
                    add_chat(db.get_chat(-pkey))
                else:
                    user_ids.add(pkey)
            else:
                row = db.get_message(ref[0])
                if row is None:
                    continue
                forwards.append(TL.from_dict({"_": "publicForwardMessage",
                                              "message": helpers.row_to_tl_message(row, me["id"])}))
                user_ids.add(row["from_user_id"])
                add_chat(db.get_chat(row["to_chat_id"]))
        out = {"_": "stats.publicForwards", "count": len(items), "forwards": forwards, "chats": chats,
               "users": helpers.users_tl_for_ids(sorted(user_ids), me)}
        if start + limit < len(items):
            out["next_offset"] = str(start + limit)
        return out

    chain = pilt.handlers.get("stats.getStoryPublicForwards")
    if chain:
        chain[0] = story_public_forwards
    else:
        pilt.handlers["stats.getStoryPublicForwards"] = [story_public_forwards]
