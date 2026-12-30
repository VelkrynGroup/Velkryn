"""Test helper: tests build input peers from DB rows (the stored, legacy hash). A real client only ever quotes
the per-viewer hash the server issued to it, so rewrite the legacy hash into the caller's per-viewer one."""
import velkryn.db as db
import velkryn.access_hash as ah


def _viewer(client):
    try:
        u = db.get_session_user(str(client.auth_data.auth_key_id))
        return u["id"] if u else None
    except Exception:
        return None


def fix(o, client):
    v = _viewer(client)
    if v is None:
        return o
    return _walk(o, v)


def _walk(o, v):
    if isinstance(o, list):
        return [_walk(x, v) for x in o]
    if not isinstance(o, dict):
        return o
    o = {k: _walk(x, v) for k, x in o.items()}
    t, h = o.get("_"), o.get("access_hash")
    if not h or not isinstance(h, int):
        return o
    try:
        if t in ("inputUser", "inputPeerUser"):
            u = db.get_user(o["user_id"])
            if u and u["access_hash"] == h:
                o["access_hash"] = ah.user(u["id"], v)
        elif t in ("inputChannel", "inputPeerChannel"):
            c = db.get_chat(o["channel_id"])
            if c and c["access_hash"] == h:
                o["access_hash"] = ah.channel(c["id"], v)
        elif t in ("inputPhoto", "inputPhotoFileLocation", "inputDocument", "inputDocumentFileLocation"):
            i = db.get_media_file(o["id"])
            if i and i["access_hash"] == h:
                o["access_hash"] = ah.make(ah.PHOTO if "Photo" in t else ah.DOCUMENT, i["id"], v)
    except Exception:
        pass
    return o


def fix_msg(msg, client):
    """For tests that call handlers directly with SimpleNamespace requests: re-issue peer hashes for the caller."""
    v = _viewer(client)
    if v is None:
        return msg
    obj = getattr(msg, "obj", msg)
    for k, val in list(vars(obj).items()) if hasattr(obj, "__dict__") else []:
        t = getattr(val, "_", None)
        try:
            if t in ("inputUser", "inputPeerUser"):
                setattr(obj, k, type(val).from_dict({**_todict(val), "access_hash": ah.user(val.user_id, v)}) if hasattr(type(val), "from_dict") else val)
            elif t in ("inputChannel", "inputPeerChannel"):
                setattr(obj, k, type(val).from_dict({**_todict(val), "access_hash": ah.channel(val.channel_id, v)}) if hasattr(type(val), "from_dict") else val)
        except Exception:
            pass
    return msg


def _todict(val):
    return {k: getattr(val, k) for k in ("_", "user_id", "channel_id") if hasattr(val, k)}
