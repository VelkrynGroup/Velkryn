"""Folders: dialog filters, shared folders (chatlists.*) and archive (folders.*).

  dialog filters  messages.getDialogFilters / updateDialogFilter /
                  updateDialogFiltersOrder   (the stub in __main__ is gone)
  chatlists       exportChatlistInvite / deleteExportedInvite /
                  editExportedInvite / getExportedInvites /
                  checkChatlistInvite / joinChatlistInvite /
                  getChatlistUpdates / joinChatlistUpdates /
                  hideChatlistUpdates / getLeaveChatlistSuggestions /
                  leaveChatlist
  folders         folders.editPeerFolders (0 = main list, 1 = archive)

Storage (created by init_tables()):
  dialog_filters   (user_id, id, position, data)   data = JSON of the TL filter
                   (flags stripped, False/None dropped), peers stay InputPeer
  chatlist_invites (slug, owner_id, filter_id, title, peers, date, revoked)
  chatlist_joined  (user_id, filter_id, slug, owner_id, known)
                   known = every peer the invite had offered when the user
                   joined / hid updates; peers of the invite not in `known`
                   are the "updates" of getChatlistUpdates
  peer_folders     (user_id, peer_kind, peer_id, folder_id)

Peers are kept as [kind, id] pairs, kind in {"user", "chat"} (both groups and
channels are rows of `chats`, same convention as the rest of the server).

Limits (same numbers as Telegram for non-premium accounts): 10 folders,
3 invite links per shared folder... raised to 100 here since the server has
no premium tiers; 200 chats per folder.
"""
from __future__ import annotations
import velkryn.access_hash as ah_mod

import json
import secrets
import time

import velkryn.db as db
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium

_H = None
OK = {"_": "boolTrue"}
MAX_FILTERS = 10
MAX_INVITES = 100
MAX_PEERS = 200
URL_PREFIX = "https://t.me/addlist/"


def deep(o):
    """Turn nested {"_": ...} dicts into TL objects (TL.from_dict only handles
    the top level, so flags of nested constructors would be missing)."""
    if isinstance(o, dict) and "_" in o:
        return TL.from_dict({k: deep(v) for k, v in o.items()})
    if isinstance(o, list):
        return [deep(v) for v in o]
    return o


def wrap_on(pilt):
    """pilt.on_message that runs every result through deep()."""
    def on(name):
        def deco(fn):
            async def wrapper(client, request, session_id):
                return deep(await fn(client, request, session_id))
            wrapper.__name__ = fn.__name__
            pilt.on_message(name)(wrapper)
            return fn
        return deco
    return on


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def _now() -> int:
    return int(time.time())


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------

def init_tables(conn) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS dialog_filters (
            user_id   INTEGER NOT NULL,
            id        INTEGER NOT NULL,
            position  INTEGER NOT NULL DEFAULT 0,
            data      TEXT NOT NULL,
            PRIMARY KEY (user_id, id)
        );

        CREATE TABLE IF NOT EXISTS chatlist_invites (
            slug       TEXT PRIMARY KEY,
            owner_id   INTEGER NOT NULL,
            filter_id  INTEGER NOT NULL,
            title      TEXT NOT NULL DEFAULT '',
            peers      TEXT NOT NULL DEFAULT '[]',
            date       INTEGER NOT NULL,
            revoked    INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_chatlist_invites_owner
            ON chatlist_invites(owner_id, filter_id);

        CREATE TABLE IF NOT EXISTS chatlist_joined (
            user_id    INTEGER NOT NULL,
            filter_id  INTEGER NOT NULL,
            slug       TEXT NOT NULL,
            owner_id   INTEGER NOT NULL,
            known      TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (user_id, filter_id)
        );

        CREATE TABLE IF NOT EXISTS peer_folders (
            user_id    INTEGER NOT NULL,
            peer_kind  TEXT NOT NULL,
            peer_id    INTEGER NOT NULL,
            folder_id  INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_kind, peer_id)
        );
        """
    )


# --------------------------------------------------------------------------
# storage helpers
# --------------------------------------------------------------------------

def _clean(v):
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()
                if k != "flags" and x is not None and x is not False}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    return v


def tl_to_stored(obj) -> dict:
    return _clean(obj._get_recursive_dict())


def list_filters(user_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT id, data FROM dialog_filters WHERE user_id = ? ORDER BY position, id", (user_id,)
    ).fetchall()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        d["id"] = r["id"]
        out.append(d)
    return out


def get_filter(user_id: int, filter_id: int) -> dict | None:
    r = db.get_conn().execute(
        "SELECT data FROM dialog_filters WHERE user_id = ? AND id = ?", (user_id, filter_id)
    ).fetchone()
    if r is None:
        return None
    d = json.loads(r["data"])
    d["id"] = filter_id
    return d


def save_filter(user_id: int, filter_id: int, data: dict, position: int | None = None) -> None:
    conn = db.get_conn()
    data = dict(data)
    data["id"] = filter_id
    old = conn.execute(
        "SELECT position FROM dialog_filters WHERE user_id = ? AND id = ?", (user_id, filter_id)
    ).fetchone()
    if position is None:
        if old is not None:
            position = old["position"]
        else:
            row = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM dialog_filters WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            position = row["p"]
    conn.execute(
        "INSERT INTO dialog_filters (user_id, id, position, data) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, id) DO UPDATE SET data = excluded.data, position = excluded.position",
        (user_id, filter_id, position, json.dumps(data)),
    )
    conn.commit()


def delete_filter(user_id: int, filter_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM dialog_filters WHERE user_id = ? AND id = ?", (user_id, filter_id))
    conn.execute("DELETE FROM chatlist_joined WHERE user_id = ? AND filter_id = ?", (user_id, filter_id))
    conn.execute(
        "UPDATE chatlist_invites SET revoked = 1 WHERE owner_id = ? AND filter_id = ?",
        (user_id, filter_id),
    )
    conn.commit()


def next_filter_id(user_id: int) -> int:
    used = {f["id"] for f in list_filters(user_id)}
    i = 2
    while i in used:
        i += 1
    return i


def peers_of_input_list(items) -> list[list]:
    """[kind, id] pairs from stored/incoming InputPeer-ish dicts (or TL)."""
    out = []
    for p in items or []:
        name = p.get("_") if isinstance(p, dict) else getattr(p, "_", None)

        def f(n):
            return p.get(n) if isinstance(p, dict) else getattr(p, n, None)

        if name == "inputPeerUser":
            out.append(["user", f("user_id")])
        elif name == "inputPeerChat":
            out.append(["chat", f("chat_id")])
        elif name == "inputPeerChannel":
            out.append(["chat", f("channel_id")])
    return out


def filter_peer_keys(data: dict) -> set[tuple]:
    keys = set()
    for k in ("include_peers", "pinned_peers"):
        for kind, pid in peers_of_input_list(data.get(k)):
            keys.add((kind, pid))
    return keys


def _peer_key(p) -> tuple | None:
    keys = peers_of_input_list([p])
    return tuple(keys[0]) if keys else None


def _peer_alive(user_id: int, key: tuple) -> bool:
    """A folder keeps a user while the account exists, a group / channel while the owner of the folder is in it."""
    kind, pid = key
    if kind == "user":
        return db.get_user(pid) is not None
    return db.get_chat(pid) is not None and db.is_chat_member(pid, user_id)


def prune_filter(user_id: int, flt: dict) -> bool:
    """Drop from `flt` (in place) the chats the user has left / was removed from and deleted accounts; True if changed."""
    changed = False
    for field in ("include_peers", "pinned_peers", "exclude_peers"):
        items = flt.get(field) or []
        kept = [p for p in items if (k := _peer_key(p)) is not None and (field == "exclude_peers" or _peer_alive(user_id, k))]
        if len(kept) != len(items):
            flt[field] = kept
            changed = True
    return changed


def filter_is_empty(data: dict) -> bool:
    """A folder needs at least one criterion: a category flag (regular folders only) or a chat."""
    if data.get("include_peers") or data.get("pinned_peers"):
        return False
    return data.get("_") == "dialogFilterChatlist" or not any(
        data.get(k) for k in ("contacts", "non_contacts", "groups", "broadcasts", "bots"))


def title_text(data: dict) -> str:
    t = data.get("title")
    if isinstance(t, dict):
        return t.get("text") or ""
    return t or ""


def get_invite(slug: str) -> dict | None:
    r = db.get_conn().execute("SELECT * FROM chatlist_invites WHERE slug = ?", (slug,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["peers"] = json.loads(d["peers"])
    return d


def invites_of(user_id: int, filter_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT slug FROM chatlist_invites WHERE owner_id = ? AND filter_id = ? AND revoked = 0 "
        "ORDER BY date DESC",
        (user_id, filter_id),
    ).fetchall()
    return [get_invite(r["slug"]) for r in rows]


def get_joined(user_id: int, filter_id: int) -> dict | None:
    r = db.get_conn().execute(
        "SELECT * FROM chatlist_joined WHERE user_id = ? AND filter_id = ?", (user_id, filter_id)
    ).fetchone()
    if r is None:
        return None
    d = dict(r)
    d["known"] = [tuple(x) for x in json.loads(d["known"])]
    return d


def set_joined(user_id: int, filter_id: int, slug: str, owner_id: int, known) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO chatlist_joined (user_id, filter_id, slug, owner_id, known) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id, filter_id) DO UPDATE SET known = excluded.known",
        (user_id, filter_id, slug, owner_id, json.dumps([list(k) for k in known])),
    )
    conn.commit()


def is_member(kind: str, pid: int, user_id: int) -> bool:
    if kind == "user":
        return True
    return db.is_chat_member(pid, user_id)


def set_peer_folder(user_id: int, kind: str, pid: int, folder_id: int) -> None:
    conn = db.get_conn()
    if folder_id == 0:
        conn.execute(
            "DELETE FROM peer_folders WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
            (user_id, kind, pid),
        )
    else:
        conn.execute(
            "INSERT INTO peer_folders (user_id, peer_kind, peer_id, folder_id) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id, peer_kind, peer_id) DO UPDATE SET folder_id = excluded.folder_id",
            (user_id, kind, pid, folder_id),
        )
    conn.commit()


def get_peer_folder(user_id: int, kind: str, pid: int) -> int:
    r = db.get_conn().execute(
        "SELECT folder_id FROM peer_folders WHERE user_id = ? AND peer_kind = ? AND peer_id = ?",
        (user_id, kind, pid),
    ).fetchone()
    return r["folder_id"] if r is not None else 0


# --------------------------------------------------------------------------
# TL builders (need helpers, so they live behind _H)
# --------------------------------------------------------------------------

def peer_tl(kind: str, pid: int) -> dict | None:
    if kind == "user":
        return {"_": "peerUser", "user_id": pid}
    chat = db.get_chat(pid)
    return _H.peer_dict_for_chat(chat) if chat is not None else None


def input_peer_tl(kind: str, pid: int) -> dict | None:
    if kind == "user":
        u = db.get_user(pid)
        return None if u is None else {"_": "inputPeerUser", "user_id": pid, "access_hash": ah_mod.user(pid)}
    chat = db.get_chat(pid)
    if chat is None:
        return None
    if chat["kind"] in ("megagroup", "broadcast"):
        return {"_": "inputPeerChannel", "channel_id": pid, "access_hash": ah_mod.channel(pid)}
    return {"_": "inputPeerChat", "chat_id": pid}


def filter_tl(data: dict) -> dict:
    d = dict(data)
    d.setdefault("_", "dialogFilter")
    return d


def chats_users_for(me: dict, keys) -> tuple[list, list]:
    chats, uids, seen = [], [me["id"]], set()
    for kind, pid in keys:
        if kind == "user":
            uids.append(pid)
            continue
        if pid in seen:
            continue
        seen.add(pid)
        c = db.get_chat(pid)
        if c is not None:
            chats.append(_H.chat_or_channel_tl(c, me["id"]))
    return chats, _H.users_tl_for_ids(uids, me)


def invite_tl(inv: dict) -> dict:
    peers = [p for p in (peer_tl(k, i) for k, i in inv["peers"]) if p is not None]
    return {
        "_": "exportedChatlistInvite",
        "flags": 0,
        "title": inv["title"],
        "url": URL_PREFIX + inv["slug"],
        "peers": peers,
    }


def resolve_peers(me: dict, items, allow_private: bool = False) -> tuple[list[tuple], dict | None]:
    keys, seen = [], set()
    for p in items or []:
        res = _H.resolve_input_peer(p, me, allow_private=allow_private)
        if res is None:
            return [], err(400, "PEER_ID_INVALID")
        kind, row = res
        k = ("user" if kind == "user" else "chat", row["id"])
        if k not in seen:
            seen.add(k)
            keys.append(k)
    return keys, None


def can_share(me: dict, kind: str, pid: int) -> bool:
    if kind == "user":
        return False
    chat = db.get_chat(pid)
    if chat is None or not db.is_chat_member(pid, me["id"]):
        return False
    return bool(chat.get("username")) or db.is_chat_admin(pid, me["id"])


def join_peer(me: dict, kind: str, pid: int, inviter_id: int) -> bool:
    if kind != "chat":
        return False
    chat = db.get_chat(pid)
    if chat is None:
        return False
    if db.is_chat_member(pid, me["id"]):
        return True
    ban = db.get_chat_ban(pid, me["id"])
    if ban is not None and (ban.get("rights") or {}).get("view_messages"):
        return False
    if chat.get("join_request"):
        return False
    db.add_chat_user(pid, me["id"], inviter_id)
    return True


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = wrap_on(pilt)
    current_user = helpers.current_user

    def filter_id_of(chatlist) -> int | None:
        if chatlist is None or getattr(chatlist, "_", None) != "inputChatlistDialogFilter":
            return None
        return chatlist.filter_id

    def own_chatlist(me: dict, chatlist):
        """(filter_data, error) for an InputChatlist that must be a chatlist
        filter of this user."""
        fid = filter_id_of(chatlist)
        data = get_filter(me["id"], fid) if fid is not None else None
        if data is None:
            return None, err(400, "FILTER_ID_INVALID")
        if data.get("_") != "dialogFilterChatlist":
            return None, err(400, "FILTER_NOT_SUPPORTED")
        return data, None

    async def push_filter(client, me: dict, fid: int, data: dict | None, extra_chats=None, extra_users=None):
        upd = {"_": "updateDialogFilter", "id": fid}
        if data is not None:
            upd["filter"] = filter_tl(data)
        users = helpers.users_tl_for_ids([me["id"]], me)
        return await helpers.sync_updates(client, [upd], users, list(extra_chats or []), _now())

    # ---- dialog filters ---------------------------------------------------

    @on("messages.getDialogFilters")
    async def get_dialog_filters(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        filters = list_filters(me["id"])
        for f in filters:       # chats the user has left / was removed from drop out of the folders
            if prune_filter(me["id"], f):
                save_filter(me["id"], f["id"], f)
        out = [{"_": "dialogFilterDefault"}] if filters else []
        out += [filter_tl(f) for f in filters]
        return {"_": "messages.dialogFilters", "tags_enabled": True, "filters": out}

    # Folder presets offered in "Create new folder" (Telegram suggests these until the user has them).
    SUGGESTED_FILTERS = (
        ("Unread", "All unread chats", {"exclude_read": True, "exclude_muted": True}, "\U0001F4AC"),
        ("Personal", "Chats with people", {"contacts": True, "non_contacts": True}, "\U0001F464"),
        ("Groups", "All groups", {"groups": True}, "\U0001F465"),
        ("Channels", "All channels", {"broadcasts": True}, "\U0001F4E2"),
        ("Bots", "All bots", {"bots": True}, "\U0001F916"),
    )
    _FLAG_KEYS = ("contacts", "non_contacts", "groups", "broadcasts", "bots",
                  "exclude_muted", "exclude_read", "exclude_archived")

    @on("messages.getSuggestedDialogFilters")
    async def get_suggested_dialog_filters(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        existing = list_filters(me["id"])
        have = {tuple(bool(f.get(k)) for k in _FLAG_KEYS) for f in existing if f.get("_", "dialogFilter") == "dialogFilter"}
        out = []
        for title, description, flags, emoticon in SUGGESTED_FILTERS:
            sig = tuple(bool(flags.get(k)) for k in _FLAG_KEYS)
            if sig in have or len(existing) + len(out) >= MAX_FILTERS:
                continue
            flt = {"_": "dialogFilter", "id": 2 + len(out) + max([f.get("id", 1) for f in existing] or [1]),
                   "title": TL.from_dict({"_": "textWithEntities", "text": title, "entities": []}),
                   "emoticon": emoticon, "pinned_peers": [], "include_peers": [], "exclude_peers": [], **flags}
            out.append(TL.from_dict({"_": "dialogFilterSuggested", "filter": TL.from_dict(flt),
                                     "description": description}))
        return {"_": "vector", "data": out}

    @on("messages.updateDialogFilter")
    async def update_dialog_filter(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        fid = request.obj.id
        flt = getattr(request.obj, "filter", None)
        if fid is None or fid < 2 or fid > 255:
            return err(400, "FILTER_ID_INVALID")
        if flt is None:
            if get_filter(me["id"], fid) is None:
                return err(400, "FILTER_ID_INVALID")
            delete_filter(me["id"], fid)
            await push_filter(client, me, fid, None)
            return OK
        name = getattr(flt, "_", None)
        if name == "dialogFilterDefault":
            return err(400, "FILTER_ID_INVALID")
        data = tl_to_stored(flt)
        if not title_text(data).strip():
            return err(400, "FILTER_TITLE_EMPTY")
        # peers are re-resolved: invalid ones are refused, duplicates dropped, access hashes rebuilt by the server
        for field in ("include_peers", "pinned_peers", "exclude_peers"):
            keys, error = resolve_peers(me, getattr(flt, field, None) or [])
            if error is not None:
                return error
            data[field] = [input_peer_tl(k, i) for k, i in keys]
        if name == "dialogFilterChatlist":
            data.pop("exclude_peers", None)
        if filter_is_empty(data):
            return err(400, "FILTER_INCLUDE_EMPTY")
        old = get_filter(me["id"], fid)
        if old is None and len(list_filters(me["id"])) >= premium.limit(me["id"], "dialog_filters"):
            return err(400, "FILTERS_TOO_MUCH")
        if old is not None and old.get("_") != name:
            return err(400, "FILTER_NOT_SUPPORTED")
        if len(data.get("include_peers", [])) + len(data.get("pinned_peers", [])) > premium.limit(me["id"], "dialog_filters_chats"):
            return err(400, "PEERS_LIST_EMPTY")
        if name == "dialogFilterChatlist" and old is not None and old.get("has_my_invites"):
            data["has_my_invites"] = True
        save_filter(me["id"], fid, data)
        await push_filter(client, me, fid, data)
        return OK

    @on("messages.updateDialogFiltersOrder")
    async def update_dialog_filters_order(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        order = [i for i in (request.obj.order or []) if i != 0]
        known = {f["id"] for f in list_filters(me["id"])}
        if not set(order) <= known:
            return err(400, "FILTER_ID_INVALID")
        conn = db.get_conn()
        pos = 0
        for fid in order:
            conn.execute(
                "UPDATE dialog_filters SET position = ? WHERE user_id = ? AND id = ?",
                (pos, me["id"], fid),
            )
            pos += 1
        for fid in sorted(known - set(order)):
            conn.execute(
                "UPDATE dialog_filters SET position = ? WHERE user_id = ? AND id = ?",
                (pos, me["id"], fid),
            )
            pos += 1
        conn.commit()
        users = helpers.users_tl_for_ids([me["id"]], me)
        await helpers.sync_updates(
            client, [{"_": "updateDialogFilterOrder", "order": order}], users, [], _now()
        )
        return OK

    # ---- chatlists --------------------------------------------------------

    @on("chatlists.exportChatlistInvite")
    async def export_chatlist_invite(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        title = (request.obj.title or "").strip()
        keys, error = resolve_peers(me, request.obj.peers)
        if error is not None:
            return error
        if not keys:
            return err(400, "PEERS_LIST_EMPTY")
        if len(keys) > MAX_PEERS:
            return err(400, "INVITE_PEERS_TOO_MUCH")
        if len(invites_of(me["id"], data["id"])) >= MAX_INVITES:
            return err(400, "INVITES_TOO_MUCH")
        for kind, pid in keys:
            if not can_share(me, kind, pid):
                return err(400, "INVITE_PEERS_TOO_MUCH" if kind == "user" else "CHAT_ADMIN_REQUIRED")
        slug = secrets.token_urlsafe(12)
        db.get_conn().execute(
            "INSERT INTO chatlist_invites (slug, owner_id, filter_id, title, peers, date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (slug, me["id"], data["id"], title or title_text(data), json.dumps([list(k) for k in keys]), _now()),
        )
        db.get_conn().commit()
        if not data.get("has_my_invites"):
            data["has_my_invites"] = True
            save_filter(me["id"], data["id"], data)
            await push_filter(client, me, data["id"], data)
        return {
            "_": "chatlists.exportedChatlistInvite",
            "filter": filter_tl(data),
            "invite": invite_tl(get_invite(slug)),
        }

    @on("chatlists.deleteExportedInvite")
    async def delete_exported_invite(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        inv = get_invite(request.obj.slug or "")
        if inv is None or inv["owner_id"] != me["id"] or inv["filter_id"] != data["id"] or inv["revoked"]:
            return err(400, "INVITE_SLUG_EXPIRED")
        db.get_conn().execute("DELETE FROM chatlist_invites WHERE slug = ?", (inv["slug"],))
        db.get_conn().commit()
        if not invites_of(me["id"], data["id"]) and data.get("has_my_invites"):
            data.pop("has_my_invites", None)
            save_filter(me["id"], data["id"], data)
            await push_filter(client, me, data["id"], data)
        return OK

    @on("chatlists.editExportedInvite")
    async def edit_exported_invite(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        inv = get_invite(request.obj.slug or "")
        if inv is None or inv["owner_id"] != me["id"] or inv["filter_id"] != data["id"] or inv["revoked"]:
            return err(400, "INVITE_SLUG_EXPIRED")
        title = getattr(request.obj, "title", None)
        peers = getattr(request.obj, "peers", None)
        if title is not None:
            inv["title"] = title.strip()
        if peers is not None:
            keys, error = resolve_peers(me, peers)
            if error is not None:
                return error
            if not keys:
                return err(400, "PEERS_LIST_EMPTY")
            for kind, pid in keys:
                if not can_share(me, kind, pid):
                    return err(400, "CHAT_ADMIN_REQUIRED")
            inv["peers"] = [list(k) for k in keys]
        db.get_conn().execute(
            "UPDATE chatlist_invites SET title = ?, peers = ? WHERE slug = ?",
            (inv["title"], json.dumps(inv["peers"]), inv["slug"]),
        )
        db.get_conn().commit()
        return invite_tl(get_invite(inv["slug"]))

    @on("chatlists.getExportedInvites")
    async def get_exported_invites(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        invs = invites_of(me["id"], data["id"])
        keys = [tuple(k) for i in invs for k in i["peers"]]
        chats, users = chats_users_for(me, keys)
        return {
            "_": "chatlists.exportedInvites",
            "invites": [invite_tl(i) for i in invs],
            "chats": chats,
            "users": users,
        }

    @on("chatlists.checkChatlistInvite")
    async def check_chatlist_invite(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        slug = request.obj.slug or ""
        if not slug:
            return err(400, "INVITE_SLUG_EMPTY")
        inv = get_invite(slug)
        if inv is None or inv["revoked"]:
            return err(400, "INVITE_SLUG_EXPIRED")
        keys = [tuple(k) for k in inv["peers"]]
        chats, users = chats_users_for(me, keys + [("user", inv["owner_id"])])
        joined_id = None
        if inv["owner_id"] == me["id"]:
            joined_id = inv["filter_id"]
        else:
            row = db.get_conn().execute(
                "SELECT filter_id FROM chatlist_joined WHERE user_id = ? AND slug = ?", (me["id"], slug)
            ).fetchone()
            if row is not None and get_filter(me["id"], row["filter_id"]) is not None:
                joined_id = row["filter_id"]
        if joined_id is not None:
            already = [k for k in keys if is_member(k[0], k[1], me["id"])]
            missing = [k for k in keys if k not in already]
            return {
                "_": "chatlists.chatlistInviteAlready",
                "filter_id": joined_id,
                "missing_peers": [peer_tl(*k) for k in missing],
                "already_peers": [peer_tl(*k) for k in already],
                "chats": chats,
                "users": users,
            }
        owner_filter = get_filter(inv["owner_id"], inv["filter_id"]) or {}
        title = inv["title"] or title_text(owner_filter) or "Folder"
        return {
            "_": "chatlists.chatlistInvite",
            "title": {"_": "textWithEntities", "text": title, "entities": []},
            "emoticon": owner_filter.get("emoticon"),
            "peers": [peer_tl(*k) for k in keys],
            "chats": chats,
            "users": users,
        }

    @on("chatlists.joinChatlistInvite")
    async def join_chatlist_invite(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        inv = get_invite(request.obj.slug or "")
        if inv is None or inv["revoked"]:
            return err(400, "INVITE_SLUG_EXPIRED")
        if inv["owner_id"] == me["id"]:
            return err(400, "USER_ALREADY_PARTICIPANT")
        row = db.get_conn().execute(
            "SELECT filter_id FROM chatlist_joined WHERE user_id = ? AND slug = ?", (me["id"], inv["slug"])
        ).fetchone()
        if row is not None and get_filter(me["id"], row["filter_id"]) is not None:
            return err(400, "USER_ALREADY_PARTICIPANT")
        keys, error = resolve_peers(me, request.obj.peers, allow_private=True)  # checked against the invite below
        if error is not None:
            return error
        offered = {tuple(k) for k in inv["peers"]}
        if any(k not in offered for k in keys):
            return err(400, "PEER_ID_INVALID")
        already = [tuple(k) for k in inv["peers"] if is_member(k[0], k[1], me["id"])]
        if not keys and not already:
            return err(400, "PEERS_LIST_EMPTY")
        if len(list_filters(me["id"])) >= premium.limit(me["id"], "dialog_filters"):
            return err(400, "FILTERS_TOO_MUCH")
        joined = [k for k in keys if join_peer(me, k[0], k[1], inv["owner_id"])]
        include = list(dict.fromkeys(already + joined))
        owner_filter = get_filter(inv["owner_id"], inv["filter_id"]) or {}
        fid = next_filter_id(me["id"])
        data = {
            "_": "dialogFilterChatlist",
            "id": fid,
            "title": {"_": "textWithEntities", "text": inv["title"] or title_text(owner_filter) or "Folder",
                      "entities": []},
            "pinned_peers": [],
            "include_peers": [p for p in (input_peer_tl(*k) for k in include) if p is not None],
        }
        if owner_filter.get("emoticon"):
            data["emoticon"] = owner_filter["emoticon"]
        save_filter(me["id"], fid, data)
        set_joined(me["id"], fid, inv["slug"], inv["owner_id"], [tuple(k) for k in inv["peers"]])
        chats, users = chats_users_for(me, include)
        return await push_filter(client, me, fid, data, chats, users)

    def pending_updates(me: dict, fid: int):
        j = get_joined(me["id"], fid)
        if j is None:
            return None, []
        inv = get_invite(j["slug"])
        if inv is None or inv["revoked"]:
            return j, []
        known = set(j["known"])
        return j, [tuple(k) for k in inv["peers"]
                   if tuple(k) not in known and not is_member(k[0], k[1], me["id"])]

    @on("chatlists.getChatlistUpdates")
    async def get_chatlist_updates(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        _, missing = pending_updates(me, data["id"])
        chats, users = chats_users_for(me, missing)
        return {
            "_": "chatlists.chatlistUpdates",
            "missing_peers": [peer_tl(*k) for k in missing],
            "chats": chats,
            "users": users,
        }

    @on("chatlists.joinChatlistUpdates")
    async def join_chatlist_updates(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        j, missing = pending_updates(me, data["id"])
        if j is None:
            return err(400, "FILTER_ID_INVALID")
        keys, error = resolve_peers(me, request.obj.peers, allow_private=True)  # checked against `missing` below
        if error is not None:
            return error
        if any(k not in missing for k in keys):
            return err(400, "PEER_ID_INVALID")
        added = [k for k in keys if join_peer(me, k[0], k[1], j["owner_id"])]
        have = filter_peer_keys(data)
        for k in added:
            if k not in have:
                ip = input_peer_tl(*k)
                if ip is not None:
                    data.setdefault("include_peers", []).append(ip)
        save_filter(me["id"], data["id"], data)
        inv = get_invite(j["slug"])
        known = set(j["known"]) | {tuple(k) for k in (inv["peers"] if inv else [])}
        set_joined(me["id"], data["id"], j["slug"], j["owner_id"], known)
        chats, users = chats_users_for(me, added)
        return await push_filter(client, me, data["id"], data, chats, users)

    @on("chatlists.hideChatlistUpdates")
    async def hide_chatlist_updates(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        j = get_joined(me["id"], data["id"])
        if j is not None:
            inv = get_invite(j["slug"])
            known = set(j["known"]) | {tuple(k) for k in (inv["peers"] if inv else [])}
            set_joined(me["id"], data["id"], j["slug"], j["owner_id"], known)
        return OK

    def leave_candidates(me: dict, data: dict) -> list[tuple]:
        j = get_joined(me["id"], data["id"])
        if j is None:
            return []
        known = set(j["known"])
        out = []
        for k in filter_peer_keys(data):
            if k[0] != "chat" or k not in known:
                continue
            chat = db.get_chat(k[1])
            if chat is None or not db.is_chat_member(k[1], me["id"]):
                continue
            if chat.get("creator_id") == me["id"]:
                continue
            out.append(k)
        return sorted(out)

    @on("chatlists.getLeaveChatlistSuggestions")
    async def get_leave_chatlist_suggestions(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        return {"_": "vector", "data": [peer_tl(*k) for k in leave_candidates(me, data)]}

    @on("chatlists.leaveChatlist")
    async def leave_chatlist(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        data, error = own_chatlist(me, request.obj.chatlist)
        if error is not None:
            return error
        keys, error = resolve_peers(me, request.obj.peers)
        if error is not None:
            return error
        allowed = set(leave_candidates(me, data))
        if any(k not in allowed for k in keys):
            return err(400, "PEER_ID_INVALID")
        for kind, pid in keys:
            db.remove_chat_user(pid, me["id"])
        delete_filter(me["id"], data["id"])
        chats, users = chats_users_for(me, keys)
        return await push_filter(client, me, data["id"], None, chats, users)

    # ---- folders ----------------------------------------------------------

    @on("folders.editPeerFolders")
    async def edit_peer_folders(client, request, session_id):
        me = current_user(client)
        if me is None:
            return helpers.AUTH_KEY_UNREGISTERED
        items = list(request.obj.folder_peers or [])
        resolved = []
        for fp in items:
            if fp.folder_id not in (0, 1):
                return err(400, "FOLDER_ID_INVALID")
            res = helpers.resolve_input_peer(fp.peer, me)
            if res is None:
                return err(400, "PEER_ID_INVALID")
            kind, row = res
            resolved.append(("user" if kind == "user" else "chat", row, fp.folder_id))
        folder_peers, chats, uids = [], [], [me["id"]]
        for kind, row, folder_id in resolved:
            set_peer_folder(me["id"], kind, row["id"], folder_id)
            if kind == "user":
                uids.append(row["id"])
                peer = {"_": "peerUser", "user_id": row["id"]}
            else:
                chats.append(helpers.chat_or_channel_tl(row, me["id"]))
                peer = helpers.peer_dict_for_chat(row)
            folder_peers.append({"_": "folderPeer", "peer": peer, "folder_id": folder_id})
        if not folder_peers:
            return {"_": "updates", "updates": [], "users": [], "chats": [], "date": _now(), "seq": 0}
        users = helpers.users_tl_for_ids(uids, me)
        upd = {"_": "updateFolderPeers", "folder_peers": folder_peers, "pts": 0, "pts_count": 0}
        return await helpers.sync_updates(client, [upd], users, chats, _now())
