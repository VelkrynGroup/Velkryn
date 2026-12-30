"""Collectible looks: a unique gift worn as the emoji status ("Wear") or used as a name / profile cover colour.

* ``account.updateEmojiStatus(inputEmojiStatusCollectible)``  -> users.emoji_status_collectible (+ until)
* ``account.updateColor(inputPeerColorCollectible)``          -> users.color_collectible / profile_color_collectible
* ``user.emoji_status`` / ``color`` / ``profile_color`` are rendered as ``emojiStatusCollectible`` / ``peerColorCollectible``
  built from the gift's model, pattern and backdrop; they vanish by themselves when the gift is no longer the user's
  (transferred, sold, burnt) or the status ``until`` has passed.
* ``starGiftUnique.peer_color`` (what the client checks for "gifts you can use as profile covers") comes from ``peer_color_tl``.
"""
from __future__ import annotations

import json
import time

import velkryn.db as db
from velkryn.tl import TL

COLUMNS = {"emoji_status_collectible": "INTEGER", "color_collectible": "INTEGER", "profile_color_collectible": "INTEGER"}


def gift_row(collectible_id: int, owner_id: int | None = None):
    """Unique saved gift whose starGiftUnique id is `collectible_id` (owned by `owner_id` when given)."""
    # shop-made rows keep ``uid`` in their JSON; rows put there by grant_saved_gift keep a ready starGiftUnique (``id``)
    sql = ("SELECT * FROM saved_gifts WHERE is_unique=1 AND (json_extract(gift, '$.uid') = ? OR "
           "(json_extract(gift, '$._') = 'starGiftUnique' AND json_extract(gift, '$.id') = ?))")
    par = [collectible_id, collectible_id]
    if owner_id is not None:
        sql += " AND owner_id = ?"
        par.append(owner_id)
    return db.get_conn().execute(sql + " LIMIT 1", par).fetchone()


def owned_rows(owner_id: int) -> list:
    return db.get_conn().execute("SELECT * FROM saved_gifts WHERE is_unique=1 AND owner_id=? ORDER BY date DESC, id DESC",
                                 (owner_id,)).fetchall()


def _g(o, k, default=None):
    if isinstance(o, dict):
        return o.get(k, default)
    return getattr(o, k, default)


def _look_from_tl(u: dict) -> dict | None:
    """Same as ``look`` for a ready-made starGiftUnique TL dict (rows from ``grant_saved_gift``)."""
    model = pattern = back = None
    for a in _g(u, "attributes", []) or []:
        t = _g(a, "_", "")
        if t == "starGiftAttributeModel" and model is None:
            model = a
        elif t == "starGiftAttributePattern" and pattern is None:
            pattern = a
        elif t == "starGiftAttributeBackdrop" and back is None:
            back = a
    if model is None or pattern is None or back is None:
        return None
    mdoc, pdoc = _g(_g(model, "document"), "id"), _g(_g(pattern, "document"), "id")
    if mdoc is None or pdoc is None:
        return None
    return {"id": _g(u, "id"), "title": _g(u, "title", ""), "slug": _g(u, "slug", ""), "model_doc": mdoc,
            "pattern_doc": pdoc, "center": _g(back, "center_color"), "edge": _g(back, "edge_color"),
            "pattern_color": _g(back, "pattern_color"), "text": _g(back, "text_color")}


def look(row) -> dict | None:
    """Model / pattern documents, backdrop colours and naming of a unique gift row."""
    try:
        u = json.loads(row["gift"])
        if u.get("_"):
            return _look_from_tl(u)
        import velkryn.methods.payments.gifts as gifts
        uid = u.get("uid") or 0
        model = gifts.attr_row(u.get("model"), "model", u.get("gift_id"), uid)
        pattern = gifts.attr_row(u.get("pattern"), "pattern", u.get("gift_id"), uid)
        back = gifts.attr_row(u.get("backdrop"), "backdrop", u.get("gift_id"), uid)
        if model is None or pattern is None or back is None:
            return None
        model, pattern, back = (model["doc_id"],), (pattern["doc_id"],), (back["colors"],)
        c = json.loads(back[0])
        return {"id": u.get("uid") or 0, "title": u["title"], "slug": u["slug"], "model_doc": model[0], "pattern_doc": pattern[0],
                "center": c[0], "edge": c[1], "pattern_color": c[2], "text": c[3]}
    except Exception:
        return None


def peer_color_tl(row) -> TL | None:
    """peerColorCollectible of a unique gift (also the ``peer_color`` of starGiftUnique)."""
    lk = look(row)
    if lk is None:
        return None
    return TL.from_dict({"_": "peerColorCollectible", "collectible_id": lk["id"], "gift_emoji_id": lk["model_doc"],
                         "background_emoji_id": lk["pattern_doc"], "accent_color": lk["edge"],
                         "colors": [lk["center"], lk["edge"]], "dark_accent_color": lk["center"],
                         "dark_colors": [lk["edge"], lk["center"]]})


def status_tl(row, until=None) -> TL | None:
    lk = look(row)
    if lk is None:
        return None
    d = {"_": "emojiStatusCollectible", "collectible_id": lk["id"], "document_id": lk["model_doc"], "title": lk["title"],
         "slug": lk["slug"], "pattern_document_id": lk["pattern_doc"], "center_color": lk["center"],
         "edge_color": lk["edge"], "pattern_color": lk["pattern_color"], "text_color": lk["text"]}
    if until:
        d["until"] = until
    return TL.from_dict(d)


def user_status(u: dict) -> TL | None:
    cid = u.get("emoji_status_collectible")
    if not cid:
        return None
    until = u.get("emoji_status_until")
    if until and until <= time.time():
        return None
    row = gift_row(cid, u["id"])
    return status_tl(row, until) if row is not None else None


def user_color(u: dict, profile: bool) -> TL | None:
    cid = u.get("profile_color_collectible" if profile else "color_collectible")
    if not cid:
        return None
    row = gift_row(cid, u["id"])
    return peer_color_tl(row) if row is not None else None


def set_status(user_id: int, collectible_id: int | None, until: int | None) -> None:
    conn = db.get_conn()
    conn.execute("UPDATE users SET emoji_status_collectible = ?, emoji_status_doc = NULL, emoji_status_until = ? WHERE id = ?",
                 (collectible_id, until, user_id))
    conn.commit()


def set_color(user_id: int, profile: bool, collectible_id: int | None) -> None:
    col = "profile_color_collectible" if profile else "color_collectible"
    conn = db.get_conn()
    conn.execute(f"UPDATE users SET {col} = ? WHERE id = ?", (collectible_id, user_id))
    if collectible_id:       # a collectible replaces the plain colour
        plain = ("profile_color_id = NULL, profile_color_emoji_id = NULL" if profile else "color_id = NULL, color_emoji_id = NULL")
        conn.execute(f"UPDATE users SET {plain} WHERE id = ?", (user_id,))
    conn.commit()
