"""Birthday + Chat Settings: RPC layer.

  birthday   account.updateBirthday / contacts.getBirthdays /
             users.suggestBirthday (+ userFull.birthday, privacy key Birthday)
  colors     account.updateColor / help.getPeerColors / getPeerProfileColors
             (+ user.color / user.profile_color)
  themes     account.getChatThemes / getUniqueGiftChatThemes /
             messages.setChatTheme (+ userFull.theme / chatFull.theme_emoticon)
  wallpapers account.getWallPapers / getWallPaper / getMultiWallPapers /
             uploadWallPaper / saveWallPaper / installWallPaper /
             resetWallPapers / messages.setChatWallPaper
             (+ userFull.wallpaper / channelFull.wallpaper, updatePeerWallpaper)
  cloud      account.createTheme / updateTheme / getTheme / getThemes /
  themes     saveTheme / installTheme

Storage: velkryn/methods/db/chat_settings_db.py. Helpers that live in __main__'s closure
are injected by `register`.
"""
from __future__ import annotations

import json
import re
import time

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.chat_settings_db as cdb
import velkryn.methods.db.contacts_db as kdb
from velkryn.tl import TL
import velkryn.methods.premium.premium as premium

_H = None
OK = {"_": "boolTrue"}


def err(code: int, message: str) -> dict:
    return {"_": "rpc_error", "error_code": code, "error_message": message}


def g(obj, name, default=None):
    try:
        v = getattr(obj, name)
    except AttributeError:
        return default
    return default if v is None else v


def deep_tl(x):
    if isinstance(x, dict) and "_" in x:
        return TL.from_dict({k: deep_tl(v) for k, v in x.items()})
    if isinstance(x, list):
        return [deep_tl(i) for i in x]
    return x


def _flag(v):
    """True-flags must be None (not False) when unset."""
    return True if v else None


# ---------------------------------------------------------------------------
# built-in chat themes (account.getChatThemes). Each entry:
# emoticon, title, day (accent, out_accent, [msg colors], [wallpaper colors]),
#                  night (accent, out_accent, [msg colors], [wallpaper colors])
# ---------------------------------------------------------------------------
CHAT_THEMES = [
    ("🏠", "House",   (0x3E88F7, 0x3E88F7, [0xE1FFC7], [0xDBDDBB, 0x6BA587, 0xD5D88D, 0x88B884]),
                      (0x5288C1, 0x5288C1, [0x2B5278], [0x1B2836, 0x0E1621]), ),
    ("🐥", "Chick",   (0xE0A400, 0xE0A400, [0xFFF1B0], [0xFFF3BF, 0xFFD43B]),
                      (0xE2B53E, 0xE2B53E, [0x6B5A1E], [0x2A2410, 0x15120A])),
    ("⛄", "Snowman", (0x2A9EF1, 0x2A9EF1, [0xCDE9FF], [0xE8F4FF, 0xA5D8FF]),
                      (0x4DABF7, 0x4DABF7, [0x23506E], [0x0F2233, 0x08121C])),
    ("💎", "Diamond", (0x00A3B4, 0x00A3B4, [0xBDF3F7], [0xD0F4F7, 0x66D9E8]),
                      (0x22B8CF, 0x22B8CF, [0x1B5D66], [0x0A2A30, 0x051619])),
    ("👨‍🏫", "Teacher", (0x2F7D32, 0x2F7D32, [0xC8E6C9], [0xE2F0D9, 0x8BC34A]),
                      (0x66BB6A, 0x66BB6A, [0x2E5B31], [0x12251A, 0x09140E])),
    ("🌷", "Tulip",   (0xD6336C, 0xD6336C, [0xFFD6E5], [0xFFE3EC, 0xFFB6C1]),
                      (0xF06595, 0xF06595, [0x6B2A44], [0x2E1220, 0x170911])),
    ("💜", "Heart",   (0x7950F2, 0x7950F2, [0xE5DBFF], [0xEDE7FF, 0xB197FC]),
                      (0x9775FA, 0x9775FA, [0x45337A], [0x1E1536, 0x0E0A1B])),
    ("🎄", "Tree",    (0x2B8A3E, 0xC92A2A, [0xD3F9D8], [0xE6F7E9, 0xC92A2A]),
                      (0x51CF66, 0xFA5252, [0x2B5A36], [0x10281A, 0x2B0F10])),
    ("🎮", "Gamepad", (0x5F3DC4, 0x5F3DC4, [0xD0BFFF], [0xDCD3FF, 0x748FFC]),
                      (0x845EF7, 0x845EF7, [0x3B2C7A], [0x15112E, 0x0A0818])),
    ("🌌", "Galaxy",  (0x4263EB, 0x4263EB, [0xBAC8FF], [0xD0D9FF, 0x5C7CFA]),
                      (0x748FFC, 0x748FFC, [0x2B3A7A], [0x0B1030, 0x04061A])),
    ("🐻", "Bear",    (0x9C6B3C, 0x9C6B3C, [0xF3DFC8], [0xF5E9DA, 0xD2A679]),
                      (0xC08B54, 0xC08B54, [0x5B4128], [0x261B10, 0x130D07])),
    ("🍀", "Clover",  (0x37B24D, 0x37B24D, [0xD8F5A2], [0xE9FAC8, 0x94D82D]),
                      (0x69DB7C, 0x69DB7C, [0x356B1E], [0x14260B, 0x0A1306])),
]
CHAT_THEME_EMOTICONS = [t[0] for t in CHAT_THEMES]


def _wp_settings_for_colors(colors: list[int], rotation: int = 45) -> dict:
    s = {"background_color": colors[0]}
    if len(colors) > 1:
        s["second_background_color"] = colors[1]
        s["rotation"] = rotation
    if len(colors) > 2:
        s["third_background_color"] = colors[2]
    if len(colors) > 3:
        s["fourth_background_color"] = colors[3]
    return s


# ---------------------------------------------------------------------------
# TL builders
# ---------------------------------------------------------------------------

def settings_to_dict(s) -> dict | None:
    if s is None:
        return None
    d = {}
    for k in ("background_color", "second_background_color", "third_background_color",
              "fourth_background_color", "intensity", "rotation", "emoticon"):
        v = g(s, k)
        if v is not None:
            d[k] = v
    for k in ("blur", "motion"):
        if g(s, k):
            d[k] = True
    return d


def settings_tl(d: dict | None) -> TL | None:
    if d is None:
        return None
    d = dict(d)
    # second_background_color and rotation share one flag bit in the schema,
    # so either both are sent or neither.
    if d.get("second_background_color") is not None or d.get("rotation") is not None:
        if d.get("second_background_color") is None:
            d["second_background_color"] = d.get("background_color", 0)
        if d.get("rotation") is None:
            d["rotation"] = 0
    return TL.from_dict({
        "_": "wallPaperSettings",
        "blur": _flag(d.get("blur")),
        "motion": _flag(d.get("motion")),
        "background_color": d.get("background_color"),
        "second_background_color": d.get("second_background_color"),
        "third_background_color": d.get("third_background_color"),
        "fourth_background_color": d.get("fourth_background_color"),
        "intensity": d.get("intensity"),
        "rotation": d.get("rotation"),
        "emoticon": d.get("emoticon"),
    })


def wallpaper_tl(desc: dict, viewer_id: int | None = None) -> TL | None:
    """WallPaper TL from a stored descriptor:
    {"t": "nofile", "id": N, "settings": {...}} or {"t": "file", "wp_id": N, ...}"""
    settings = desc.get("settings")
    if desc.get("t") == "nofile":
        b = cdb.BUILTIN_BY_ID.get(desc.get("id"))
        if settings is None and b is not None:
            settings = _wp_settings_for_colors(b[2], b[3])
        return TL.from_dict({
            "_": "wallPaperNoFile",
            "id": desc.get("id", 0),
            "default": None,
            "dark": _flag(b[1] if b else desc.get("dark")),
            "settings": settings_tl(settings),
        })
    wp = cdb.get_wallpaper(desc.get("wp_id", 0))
    if wp is None:
        return None
    info = db.get_media_file(wp["media_id"])
    if info is None:
        return None
    return TL.from_dict({
        "_": "wallPaper",
        "id": wp["id"],
        "creator": _flag(viewer_id is not None and viewer_id == wp["creator_id"]),
        "default": None,
        "pattern": _flag(wp["pattern"]),
        "dark": _flag(wp["dark"]),
        "access_hash": wp["access_hash"],
        "slug": wp["slug"],
        "document": _H.media_document_tl(info),
        "settings": settings_tl(settings),
    })


def builtin_desc(b) -> dict:
    return {"t": "nofile", "id": b[0], "settings": _wp_settings_for_colors(b[2], b[3])}


def theme_settings_tl(s: dict, viewer_id: int | None = None) -> TL:
    base = {"classic": "baseThemeClassic", "day": "baseThemeDay", "night": "baseThemeNight",
            "tinted": "baseThemeTinted", "arctic": "baseThemeArctic"}.get(s.get("base", "day"), "baseThemeDay")
    wp = wallpaper_tl(s["wallpaper"], viewer_id) if s.get("wallpaper") else None
    return TL.from_dict({
        "_": "themeSettings",
        "message_colors_animated": _flag(s.get("animated")),
        "base_theme": TL.from_dict({"_": base}),
        "accent_color": s["accent_color"],
        "outbox_accent_color": s.get("outbox_accent_color"),
        "message_colors": s.get("message_colors") or None,
        "wallpaper": wp,
    })


def chat_theme_catalogue() -> list[dict]:
    """Chat themes offered to clients: the ones imported from a real Telegram (tools/import_downloaded_assets.py
    --only chat_themes) when there are any, otherwise the built-in set.  [{"emoticon", "title", "settings": [...]}]"""
    imported = cdb.imported_chat_themes()
    if imported:
        return imported
    out = []
    for emo, title, day, night in CHAT_THEMES:
        sets = []
        for base, (accent, out_accent, msgs, wp) in (("day", day), ("night", night)):
            sets.append({"base": base, "accent_color": accent, "outbox_accent_color": out_accent,
                         "message_colors": msgs,
                         "wallpaper": {"t": "nofile", "id": 0, "settings": _wp_settings_for_colors(wp, 45)}})
        out.append({"emoticon": emo, "title": title, "settings": sets})
    return out


THEMES_HASH_REV = 3   # bump to make every client re-download the theme lists once


def catalogue_hash(cat: list[dict], base_id: int) -> int:
    """Hash of everything a client caches from the theme lists: the colours AND the wallpaper / document ids, their
    sizes and previews.  The old hash only counted emoticons and the length of the settings JSON, so after a re-import
    (new wallpaper ids, old documents deleted) it often stayed the same: the server answered "not modified" and the
    client kept a list pointing at documents that no longer existed (upload.getFile -> LOCATION_INVALID, no cards)."""
    import hashlib
    h = hashlib.sha256(f"rev{THEMES_HASH_REV}|{base_id}|{len(cat)}".encode())
    for t in cat:
        h.update(json.dumps(t, sort_keys=True, default=str).encode())
        for st in t.get("settings") or []:
            d = st.get("wallpaper") or {}
            if d.get("t") != "file":
                continue
            wp = cdb.get_wallpaper(d.get("wp_id", 0))
            info = db.get_media_file(wp["media_id"]) if wp else None
            h.update(repr((d.get("wp_id"), wp and (wp["access_hash"], wp["slug"], wp["dark"]),
                           info and (info["id"], info["access_hash"], info["size"], info["has_thumb"],
                                     info.get("thumb_size"), info.get("thumb_w"), info.get("thumb_h")))).encode())
    return int.from_bytes(h.digest()[:8], "big") & 0x7FFFFFFF


def theme_catalogue_problems(cat: list[dict]) -> list[str]:
    """Wallpaper documents of the catalogue that are missing or have no preview (what makes clients drop the theme)."""
    out = []
    for t in cat:
        for i, st in enumerate(t.get("settings") or []):
            d = st.get("wallpaper") or {}
            if d.get("t") != "file":
                continue
            wp = cdb.get_wallpaper(d.get("wp_id", 0))
            info = db.get_media_file(wp["media_id"]) if wp else None
            if wp is None or info is None:
                out.append(f"{t['emoticon']} settings[{i}]: wallpaper/document row is missing")
            elif not info.get("has_thumb"):
                out.append(f"{t['emoticon']} settings[{i}]: document {info['id']} has no preview")
            elif not db.get_media_data(info["id"]):
                out.append(f"{t['emoticon']} settings[{i}]: document {info['id']} has no data")
    return out


def chat_theme_emoticons() -> list[str]:
    return [t["emoticon"] for t in chat_theme_catalogue()]


def catalogue_chat_theme_tl(idx: int, t: dict, viewer_id: int | None = None) -> TL:
    return TL.from_dict({
        "_": "theme", "creator": None, "default": None, "for_chat": True, "id": 7000 + idx, "access_hash": 0,
        "slug": f"chats_{idx}", "title": t["title"], "document": None,
        "settings": [theme_settings_tl(s, viewer_id) for s in t["settings"]],
        "emoticon": t["emoticon"], "installs_count": None,
    })


def default_theme_tl(idx: int, t: dict, viewer_id: int | None = None) -> TL:
    """A `default` theme for account.getThemes: Android builds the accent cards of Settings -> Chat Settings ->
    Color theme from the `settings` of these (not from account.getChatThemes, which only feeds the chat-theme picker)."""
    return TL.from_dict({
        "_": "theme", "creator": None, "default": True, "for_chat": None, "id": 8000 + idx, "access_hash": 0,
        "slug": f"default_{idx}", "title": t["title"], "document": None,
        "settings": [theme_settings_tl(x, viewer_id) for x in t["settings"]],
        # the emoji under the card: Android draws the cards of this row as emoji themes (house / palette / ...) and
        # has nothing to put on a card of a theme without one
        "emoticon": t["emoticon"], "installs_count": None,
    })


def builtin_chat_theme_tl(idx: int) -> TL:
    emo, title, day, night = CHAT_THEMES[idx]
    def mk(base, spec):
        accent, out, msgs, wp = spec
        return {"base": base, "accent_color": accent, "outbox_accent_color": out,
                "message_colors": msgs,
                "wallpaper": {"t": "nofile", "id": 0, "settings": _wp_settings_for_colors(wp, 45)}}
    return TL.from_dict({
        "_": "theme",
        "creator": None,
        "default": None,
        "for_chat": True,
        "id": 7000 + idx,
        "access_hash": 0,
        "slug": f"chats_{idx}",
        "title": title,
        "document": None,
        "settings": [theme_settings_tl(mk("day", day)), theme_settings_tl(mk("night", night))],
        "emoticon": emo,
        "installs_count": None,
    })


def cloud_theme_tl(t: dict, viewer_id: int | None) -> TL:
    doc = None
    if t.get("document_id"):
        info = db.get_media_file(t["document_id"])
        if info is not None:
            doc = _H.media_document_tl(info)
    settings = [theme_settings_tl(s, viewer_id) for s in t["settings"]] if t.get("settings") else None
    return TL.from_dict({
        "_": "theme",
        "creator": _flag(viewer_id == t["creator_id"]),
        "default": None,
        "for_chat": None,
        "id": t["id"],
        "access_hash": t["access_hash"],
        "slug": t["slug"],
        "title": t["title"],
        "document": doc,
        "settings": settings,
        "emoticon": None,
        "installs_count": t.get("installs") or None,
    })


def birthday_tl(b: dict) -> TL:
    return TL.from_dict({"_": "birthday", "day": b["day"], "month": b["month"], "year": b.get("year")})


GIFT_THEME_PREFIX = "gift:"


def gift_theme_row(slug: str):
    """The unique saved gift behind a ``gift:<slug>`` theme, or None."""
    return db.get_conn().execute("SELECT * FROM saved_gifts WHERE is_unique=1 AND slug=?", (slug,)).fetchone()


def gift_theme_settings(row) -> list:
    """Day / night ThemeSettings drawn from the gift's backdrop colours (centre, edge, pattern, text)."""
    import json as _json
    import velkryn.methods.payments.gifts as gifts
    u = _json.loads(row["gift"])
    b = gifts.attr_row(u.get("backdrop"), "backdrop", u.get("gift_id"), u.get("uid") or 0)
    c = _json.loads(b["colors"]) if b and b["colors"] else [0x3E88F7, 0x2B5278, 0xFFFFFF, 0xFFFFFF]
    centre, edge, pattern = c[0], c[1], c[2]
    day = {"base": "day", "accent_color": edge, "outbox_accent_color": edge, "message_colors": [centre],
           "wallpaper": {"t": "nofile", "id": 0, "settings": _wp_settings_for_colors([centre, edge, pattern], 45)}}
    night = {"base": "night", "accent_color": centre, "outbox_accent_color": edge, "message_colors": [edge],
             "wallpaper": {"t": "nofile", "id": 0, "settings": _wp_settings_for_colors([edge, centre], 45)}}
    return [theme_settings_tl(day), theme_settings_tl(night)]


def chat_theme_tl(emoticon: str) -> TL:
    if emoticon.startswith(GIFT_THEME_PREFIX):
        row = gift_theme_row(emoticon[len(GIFT_THEME_PREFIX):])
        if row is not None:
            import velkryn.methods.payments.gifts as gifts
            return TL.from_dict({"_": "chatThemeUniqueGift", "gift": gifts.unique_tl(row),
                                 "theme_settings": gift_theme_settings(row)})
    return TL.from_dict({"_": "chatTheme", "emoticon": emoticon})


def peer_color_tl(color_id, emoji_id) -> TL | None:
    if color_id is None and emoji_id is None:
        return None
    return TL.from_dict({"_": "peerColor", "color": color_id, "background_emoji_id": emoji_id})


def user_color_fields(u: dict) -> dict:
    """Extra keys for to_tl_user. Profile colors, background emoji and name colors 7+ are Premium-only."""
    prem = premium.is_premium(u.get("id"))
    cid = u.get("color_id")
    if not prem and cid is not None and cid > 6:
        cid = None
    import velkryn.methods.payments.gift_looks as gl
    return {
        "color": gl.user_color(u, False) or peer_color_tl(cid, u.get("color_emoji_id") if prem else None),
        "profile_color": gl.user_color(u, True) or (
            peer_color_tl(u.get("profile_color_id"), u.get("profile_color_emoji_id")) if prem else None),
    }


# --- message actions (service messages) -----------------------------------

def action_tl(action_type: str, data: dict) -> TL | None:
    if action_type == "chat_set_theme":
        return TL.from_dict({"_": "messageActionSetChatTheme", "theme": chat_theme_tl(data.get("emoticon", ""))})
    if action_type == "chat_set_wallpaper":
        wp = wallpaper_tl(data.get("wallpaper") or {})
        if wp is None:
            return TL.from_dict({"_": "messageActionEmpty"})
        return TL.from_dict({
            "_": "messageActionSetChatWallPaper",
            "same": _flag(data.get("same")),
            "for_both": _flag(data.get("for_both")),
            "wallpaper": wp,
        })
    if action_type == "suggest_birthday":
        return TL.from_dict({"_": "messageActionSuggestBirthday", "birthday": birthday_tl(data)})
    return None


# --- userFull / chatFull / channelFull extras ------------------------------

def full_user_extras(me: dict, target: dict) -> dict:
    out = {}
    if db.check_privacy(target["id"], "Birthday", me["id"]):
        b = cdb.get_birthday(target)
        if b:
            out["birthday"] = birthday_tl(b)
    if target["id"] != me["id"]:
        emo = cdb.get_chat_theme("user", me["id"], target["id"])
        if emo:
            out["theme"] = chat_theme_tl(emo)
        w = cdb.get_chat_wallpaper(me["id"], "user", target["id"])
        if w:
            tl = wallpaper_tl(w, me["id"])
            if tl is not None:
                out["wallpaper"] = tl
                out["wallpaper_overridden"] = _flag(w.get("overridden"))
    return out


def chat_theme_emoticon(chat_id: int) -> str | None:
    return cdb.get_chat_theme("chat", 0, chat_id) or None


def channel_wallpaper(chat_id: int, viewer_id: int) -> TL | None:
    w = cdb.get_chat_wallpaper(0, "chat", chat_id)
    return wallpaper_tl(w, viewer_id) if w else None


# ---------------------------------------------------------------------------
# resolving InputWallPaper
# ---------------------------------------------------------------------------

_SLUG_COLOR = re.compile(r"^([0-9a-fA-F]{6})(?:-([0-9a-fA-F]{6}))?(?:-([0-9a-fA-F]{6}))?(?:-([0-9a-fA-F]{6}))?$")


ANDROID_DEFAULT_WALLPAPER_SLUG = "fqv01SQemVIBAAAApND8LDRUhRU"


def resolve_input_wallpaper(inp, settings: dict | None):
    """-> (descriptor, wp_key|None, error). `settings` (dict from the request)
    overrides the stored defaults."""
    if inp is None:
        return None, None, err(400, "WALLPAPER_INVALID")
    t = inp._
    if t == "inputWallPaper":
        wp = cdb.get_wallpaper(inp.id)
        if wp is None:
            wp = cdb.get_wallpaper_by_old_id(inp.id)          # id cached before a theme re-import
        elif wp["access_hash"] != inp.access_hash:
            wp = None
        if wp is None:
            logger.warning(f"[wallpaper] inputWallPaper id={inp.id} unknown -> WALLPAPER_INVALID")
            return None, None, err(400, "WALLPAPER_INVALID")
        return {"t": "file", "wp_id": wp["id"], "settings": settings}, f"f:{wp['id']}", None
    if t == "inputWallPaperSlug":
        wp = cdb.get_wallpaper_by_slug(inp.slug)
        if wp is not None:
            return {"t": "file", "wp_id": wp["id"], "settings": settings}, f"f:{wp['id']}", None
        m = _SLUG_COLOR.match(inp.slug or "")
        if m:
            colors = [int(c, 16) for c in m.groups() if c]
            return {"t": "nofile", "id": 0, "settings": settings or _wp_settings_for_colors(colors)}, None, None
        if inp.slug == ANDROID_DEFAULT_WALLPAPER_SLUG:
            # Android's built-in doodle wallpaper: after a theme change the client "installs" it by slug even though
            # the server never listed it.  Nothing to store - accept instead of failing the theme switch.
            return {"t": "nofile", "id": 0, "settings": settings or {"background_color": 0}}, None, None
        logger.warning(f"[wallpaper] inputWallPaperSlug {inp.slug!r} unknown -> WALLPAPER_INVALID")
        return None, None, err(400, "WALLPAPER_INVALID")
    if t == "inputWallPaperNoFile":
        if inp.id == 0:
            if not settings or settings.get("background_color") is None:
                return None, None, err(400, "WALLPAPER_INVALID")
            return {"t": "nofile", "id": 0, "settings": settings}, None, None
        b = cdb.BUILTIN_BY_ID.get(inp.id)
        if b is None:
            return None, None, err(400, "WALLPAPER_INVALID")
        return {"t": "nofile", "id": b[0], "settings": settings or _wp_settings_for_colors(b[2], b[3])}, f"n:{b[0]}", None
    return None, None, err(400, "WALLPAPER_INVALID")


def parse_input_theme_settings(items, me) -> tuple[list | None, dict | None]:
    out = []
    for it in items or []:
        base = (g(it, "base_theme") or None)
        base_name = {"baseThemeClassic": "classic", "baseThemeDay": "day", "baseThemeNight": "night",
                     "baseThemeTinted": "tinted", "baseThemeArctic": "arctic"}.get(getattr(base, "_", ""), "day")
        wp = None
        if g(it, "wallpaper") is not None:
            wp, _key, e = resolve_input_wallpaper(it.wallpaper, settings_to_dict(g(it, "wallpaper_settings")))
            if e is not None:
                return None, e
        out.append({
            "base": base_name,
            "accent_color": it.accent_color,
            "outbox_accent_color": g(it, "outbox_accent_color"),
            "message_colors": list(g(it, "message_colors", []) or []),
            "animated": bool(g(it, "message_colors_animated")),
            "wallpaper": wp,
        })
    return out, None


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------

def register(pilt, helpers) -> None:
    global _H
    _H = helpers
    on = pilt.on_message
    current_user = helpers.current_user
    unauth = helpers.AUTH_KEY_UNREGISTERED

    def to_user_tl(u, viewer):
        return TL.from_dict(helpers.to_tl_user(u, self_flag=(u["id"] == viewer["id"]), viewer_id=viewer["id"]))

    async def push(client, user_ids, updates, users=(), include_self=False):
        user_ids = {u for u in user_ids if u is not None}
        if not user_ids or not updates:
            return
        env = TL.from_dict({"_": "updates", "updates": updates, "users": list(users), "chats": [],
                            "date": int(time.time()), "seq": 0})
        try:
            await client.server.push_to_users(user_ids, env, exclude_client=None if include_self else client)
        except Exception:
            logger.exception("chat settings push failed")

    async def announce_user_changed(client, me: dict):
        """Tell the user's other sessions and everyone who knows them to
        reload this user (updateUser). Every recipient gets the user object
        as *they* must see it (contact flags, saved name, privacy)."""
        await helpers.push_user_changed(client, me)

    # ======================= birthday =======================================

    def parse_birthday(b):
        year = g(b, "year")
        day, month = g(b, "day"), g(b, "month")
        if not cdb.validate_birthday(day, month, year):
            return None
        return {"day": day, "month": month, "year": year}

    @on("account.updateBirthday")
    async def update_birthday(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        b = g(request.obj, "birthday")
        if b is None:
            me = cdb.set_birthday(me["id"], None, None, None)
        else:
            parsed = parse_birthday(b)
            if parsed is None:
                return err(400, "BIRTHDAY_INVALID")
            me = cdb.set_birthday(me["id"], parsed["day"], parsed["month"], parsed["year"])
        await announce_user_changed(client, me)
        return OK

    @on("contacts.getBirthdays")
    async def get_birthdays(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        now = time.gmtime()
        day_secs = 86400
        window = set()
        for off in (-1, 0, 1):
            t = time.gmtime(time.time() + off * day_secs)
            window.add((t.tm_mon, t.tm_mday))
        contacts, users = [], []
        for uid in sorted(set(db.get_known_peer_user_ids(me["id"])) | set(kdb.contact_ids(me["id"]))):
            u = db.get_user(uid)
            if u is None or uid == me["id"]:
                continue
            b = cdb.get_birthday(u)
            if not b or (b["month"], b["day"]) not in window:
                continue
            if not db.check_privacy(uid, "Birthday", me["id"]):
                continue
            contacts.append(TL.from_dict({"_": "contactBirthday", "contact_id": uid, "birthday": birthday_tl(b)}))
            users.append(to_user_tl(u, me))
        return {"_": "contacts.contactBirthdays", "contacts": contacts, "users": users}

    # ======================= service-message plumbing =======================

    async def post_private(client, me, partner, action_type, data, extra_me=(), extra_partner=()):
        """Add a service message to the me<->partner dialog and deliver it
        (RPC result for `me`, pushes for partner and `me`'s other sessions)."""
        saved = cdb.add_private_service_message(me["id"], partner["id"], action_type, data)
        row = db.get_message(saved["id"])
        my_pts = db.alloc_user_pts(me["id"], 1)
        partner_pts = db.alloc_user_pts(partner["id"], 1)

        def env(viewer, pts, extra):
            msg = helpers.row_to_tl_message(row, viewer["id"])
            ups = [TL.from_dict({"_": "updateNewMessage", "message": msg, "pts": pts, "pts_count": 1})]
            ups.extend(extra)
            return TL.from_dict(helpers.build_updates(
                ups, helpers.users_tl_for_ids([me["id"], partner["id"]], viewer), [], saved["date"]))

        mine = env(me, my_pts, list(extra_me))
        await client.server.push_to_users({partner["id"]}, env(partner, partner_pts, list(extra_partner)),
                                          exclude_client=client)
        await client.server.push_to_users({me["id"]}, env(me, my_pts, list(extra_me)), exclude_client=client)
        return mine

    async def post_group(client, me, chat, action_type, data, extra=()):
        saved = db.add_chat_service_message(me["id"], chat["id"], action_type, data)
        row = db.get_chat_history(chat["id"], limit=1)[0]
        member_ids = [p["user_id"] for p in db.get_chat_participants(chat["id"])]
        is_channel = chat["kind"] in ("megagroup", "broadcast")
        if is_channel:
            pts = db.bump_chat_pts(chat["id"])
            ups = [TL.from_dict({"_": "updateNewChannelMessage",
                                 "message": helpers.row_to_tl_message(row, me["id"]),
                                 "pts": pts, "pts_count": 1})]
            chat_tl = TL.from_dict(helpers.to_tl_channel(chat, me["id"]))
        else:
            ups = [TL.from_dict({"_": "updateNewMessage",
                                 "message": helpers.row_to_tl_message(row, me["id"]),
                                 "pts": saved["id"], "pts_count": 1})]
            chat_tl = TL.from_dict(helpers.to_tl_chat(chat, me["id"]))
        ups.extend(extra)
        updates = await helpers.sync_updates(
            client, ups, helpers.users_tl_for_ids(member_ids, me), [chat_tl], saved["date"])
        return TL.from_dict(updates)

    def can_edit_chat_look(chat, me) -> bool:
        if chat["creator_id"] == me["id"] or db.is_chat_admin(chat["id"], me["id"]):
            return True
        if chat["kind"] == "broadcast":
            return False
        banned = chat.get("default_banned_rights") or {}
        return not banned.get("change_info")

    def empty_updates():
        return TL.from_dict(helpers.build_updates([], [], [], int(time.time())))

    # ======================= suggest birthday ===============================

    @on("users.suggestBirthday")
    async def suggest_birthday(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        target = helpers.resolve_input_user(request.obj.id, me)
        if target is None or target["id"] == me["id"]:
            return err(400, "USER_ID_INVALID")
        parsed = parse_birthday(request.obj.birthday)
        if parsed is None:
            return err(400, "BIRTHDAY_INVALID")
        if cdb.get_birthday(target):
            return err(400, "USER_BIRTHDAY_ALREADY_SET")  # same wording clients treat as "can't suggest"
        return await post_private(client, me, target, "suggest_birthday", parsed)

    # ======================= peer colors ====================================

    @on("account.updateColor")
    async def update_color(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        for_profile = bool(g(request.obj, "for_profile"))
        col = g(request.obj, "color")
        color_id = emoji_id = None
        if col is not None and col._ == "inputPeerColorCollectible":
            import velkryn.methods.payments.gift_looks as gl
            if gl.gift_row(col.collectible_id, me["id"]) is None:       # a unique gift the user owns
                return err(400, "COLLECTIBLE_INVALID")
            gl.set_color(me["id"], for_profile, col.collectible_id)
            await announce_user_changed(client, db.get_user(me["id"]))
            return OK
        if col is not None:
            if col._ != "peerColor":
                return err(400, "COLOR_INVALID")
            color_id = g(col, "color")
            emoji_id = g(col, "background_emoji_id")
            valid = cdb.PEER_COLOR_PROFILE_IDS if for_profile else cdb.PEER_COLOR_NAME_IDS
            if color_id is not None and color_id not in valid:
                return err(400, "COLOR_INVALID")
            if emoji_id is not None and emoji_id < 0:
                return err(400, "DOCUMENT_INVALID")
            if (for_profile or emoji_id or (color_id is not None and color_id > 6)) and not premium.is_premium(me["id"]):
                return err(400, "PREMIUM_ACCOUNT_REQUIRED")      # profile colors / background emoji are Premium-only
        me = cdb.set_peer_color(me["id"], for_profile, color_id, emoji_id)
        await announce_user_changed(client, me)
        return OK

    def peer_colors(profile: bool, req_hash: int):
        opts = cdb.peer_color_options(profile)
        h = cdb.calc_hash([o["color_id"] + (1000 if profile else 0) for o in opts]) & 0x7FFFFFFF
        if req_hash and req_hash == h:
            return {"_": "help.peerColorsNotModified"}
        out = []
        for o in opts:
            if profile:
                pal, bg, story = o["profile"]
                colors = TL.from_dict({"_": "help.peerColorProfileSet", "palette_colors": pal,
                                       "bg_colors": bg, "story_colors": story})
            else:
                colors = (TL.from_dict({"_": "help.peerColorSet", "colors": o["colors"]})
                          if o.get("colors") else None)
            out.append(TL.from_dict({
                "_": "help.peerColorOption", "hidden": None, "color_id": o["color_id"],
                "colors": colors, "dark_colors": None,
                "channel_min_level": None, "group_min_level": None,
            }))
        return {"_": "help.peerColors", "hash": h, "colors": out}

    @on("help.getPeerColors")
    async def get_peer_colors(client, request, session_id):
        return peer_colors(False, request.obj.hash)

    @on("help.getPeerProfileColors")
    async def get_peer_profile_colors(client, request, session_id):
        return peer_colors(True, request.obj.hash)

    # ======================= chat themes ====================================

    @on("account.getChatThemes")
    async def get_chat_themes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        cat = chat_theme_catalogue()
        # the hash covers the emoticons too, so importing another set invalidates what clients cached
        h = catalogue_hash(cat, 7000)
        layer = getattr(client, "layer", None)
        for problem in theme_catalogue_problems(cat):
            logger.warning(f"[themes] {problem}")
        if request.obj.hash and request.obj.hash == h:
            logger.info(f"[themes] account.getChatThemes layer={layer} hash={request.obj.hash} -> NotModified")
            return {"_": "account.themesNotModified"}
        logger.info(f"[themes] account.getChatThemes layer={layer} hash={request.obj.hash} -> {len(cat)} themes "
                    f"{[t['emoticon'] for t in cat]}")
        return {"_": "account.themes", "hash": h,
                "themes": [catalogue_chat_theme_tl(i, t, me["id"]) for i, t in enumerate(cat)]}

    @on("account.getUniqueGiftChatThemes")
    async def get_unique_gift_chat_themes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        """Unique gifts the caller owns, as chat themes (the gift's backdrop colours)."""
        import velkryn.methods.payments.gifts as gifts
        o = request.obj
        if not (1 <= (o.limit or 0) <= 100):
            return err(400, "LIMIT_INVALID")
        try:
            off = max(int(o.offset or 0), 0)
        except ValueError:
            return err(400, "OFFSET_INVALID")
        rows = db.get_conn().execute(
            "SELECT * FROM saved_gifts WHERE owner_id=? AND is_unique=1 ORDER BY date DESC, id DESC", (me["id"],)).fetchall()
        h = cdb.calc_hash([r["id"] for r in rows])
        if o.hash and o.hash == h:
            return {"_": "account.chatThemesNotModified"}
        page = rows[off:off + o.limit]
        themes = [TL.from_dict({"_": "chatThemeUniqueGift", "gift": gifts.unique_tl(r),
                                "theme_settings": gift_theme_settings(r)}) for r in page]
        d = {"_": "account.chatThemes", "hash": h, "themes": themes, "chats": [], "users": []}
        if off + o.limit < len(rows):
            d["next_offset"] = str(off + o.limit)
        return d

    @on("messages.setChatTheme")
    async def set_chat_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        resolved = helpers.resolve_input_peer(request.obj.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        th = request.obj.theme
        emoticon = ""
        if th._ == "inputChatTheme":
            emoticon = th.emoticon
            if emoticon not in chat_theme_emoticons():
                return err(400, "THEME_INVALID")
        elif th._ == "inputChatThemeUniqueGift":
            row = gift_theme_row(th.slug)
            if row is None or row["owner_id"] != me["id"]:
                return err(400, "THEME_INVALID")
            emoticon = GIFT_THEME_PREFIX + th.slug
        elif th._ != "inputChatThemeEmpty":
            return err(400, "THEME_INVALID")

        if kind == "user":
            if target["id"] == me["id"]:
                return err(400, "PEER_ID_INVALID")
            if (cdb.get_chat_theme("user", me["id"], target["id"]) or "") == emoticon:
                return empty_updates()
            cdb.set_chat_theme("user", me["id"], target["id"], emoticon or None)
            return await post_private(client, me, target, "chat_set_theme", {"emoticon": emoticon})

        if not db.is_chat_member(target["id"], me["id"]) or target.get("migrated_to_id"):
            return err(400, "PEER_ID_INVALID")
        if not can_edit_chat_look(target, me):
            return err(403, "CHAT_ADMIN_REQUIRED")
        if (cdb.get_chat_theme("chat", 0, target["id"]) or "") == emoticon:
            return empty_updates()
        cdb.set_chat_theme("chat", 0, target["id"], emoticon or None)
        return await post_group(client, me, target, "chat_set_theme", {"emoticon": emoticon})

    # ======================= wallpapers =====================================

    def request_settings(obj) -> dict | None:
        return settings_to_dict(g(obj, "settings"))

    @on("account.getWallPapers")
    async def get_wallpapers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        items = [builtin_desc(b) for b in cdb.BUILTIN_WALLPAPERS]
        for s in cdb.list_saved_wallpapers(me["id"]):
            kind, _, ident = s["wp_key"].partition(":")
            if kind == "f":
                items.append({"t": "file", "wp_id": int(ident), "settings": s["settings"]})
        tls, ids = [], []
        for d in items:
            tl = wallpaper_tl(d, me["id"])
            if tl is not None:
                tls.append(tl)
                ids.append(tl.id)
        h = cdb.calc_hash(ids)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "account.wallPapersNotModified"}
        return {"_": "account.wallPapers", "hash": h, "wallpapers": tls}

    @on("account.getWallPaper")
    async def get_wallpaper(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        desc, _k, e = resolve_input_wallpaper(request.obj.wallpaper, None)
        if e is not None:
            return e
        tl = wallpaper_tl(desc, me["id"])
        return tl if tl is not None else err(400, "WALLPAPER_INVALID")

    @on("account.getMultiWallPapers")
    async def get_multi_wallpapers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        out = []
        for inp in request.obj.wallpapers:
            desc, _k, e = resolve_input_wallpaper(inp, None)
            if e is not None:
                return e
            tl = wallpaper_tl(desc, me["id"])
            if tl is None:
                return err(400, "WALLPAPER_INVALID")
            out.append(tl)
        return {"_": "vector", "data": out}

    @on("account.uploadWallPaper")
    async def upload_wallpaper(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        mime = request.obj.mime_type or ""
        if mime not in ("image/jpeg", "image/png", "image/webp", "application/x-tgwallpattern"):
            return err(400, "WALLPAPER_MIME_INVALID")
        data = db.assemble_file(request.obj.file.id)
        if not data:
            return err(400, "WALLPAPER_FILE_INVALID")
        if len(data) > 10 * 1024 * 1024:
            return err(400, "WALLPAPER_FILE_INVALID")
        settings = request_settings(request.obj)
        pattern = mime == "application/x-tgwallpattern"
        w, h = helpers.image_dimensions(data) if not pattern else (0, 0)
        ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}.get(mime, "tgv")
        attrs = [{"_": "documentAttributeFilename", "file_name": f"wallpaper.{ext}"}]
        if w and h:
            attrs.append({"_": "documentAttributeImageSize", "w": w, "h": h})
        info = db.add_media_file("document", me["id"], mime, data, w=w, h=h,
                                 file_name=f"wallpaper.{ext}", attributes=attrs)
        wp = cdb.create_wallpaper(me["id"], info["id"], pattern, settings)
        cdb.save_wallpaper(me["id"], f"f:{wp['id']}", settings, False)
        return wallpaper_tl({"t": "file", "wp_id": wp["id"], "settings": settings}, me["id"])

    @on("account.saveWallPaper")
    async def save_wallpaper(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        settings = request_settings(request.obj)
        _d, key, e = resolve_input_wallpaper(request.obj.wallpaper, settings)
        if e is not None:
            return e
        if key is not None:
            if request.obj.unsave:
                cdb.unsave_wallpaper(me["id"], key)
            else:
                cdb.save_wallpaper(me["id"], key, settings, False)
        return OK

    @on("account.installWallPaper")
    async def install_wallpaper(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        settings = request_settings(request.obj)
        _d, key, e = resolve_input_wallpaper(request.obj.wallpaper, settings)
        if e is not None:
            return e
        if key is not None:
            cdb.save_wallpaper(me["id"], key, settings, True)
        return OK

    @on("account.resetWallPapers")
    async def reset_wallpapers(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        cdb.reset_saved_wallpapers(me["id"])
        return OK

    def peer_update(peer_dict, wp_tl, overridden):
        return TL.from_dict({
            "_": "updatePeerWallpaper",
            "wallpaper_overridden": _flag(overridden),
            "peer": TL.from_dict(peer_dict),
            "wallpaper": wp_tl,
        })

    @on("messages.setChatWallPaper")
    async def set_chat_wallpaper(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        resolved = helpers.resolve_input_peer(obj.peer, me)
        if resolved is None:
            return err(400, "PEER_ID_INVALID")
        kind, target = resolved
        for_both = bool(g(obj, "for_both"))
        revert = bool(g(obj, "revert"))
        msg_id = g(obj, "id")

        # ---- figure out the new wallpaper descriptor (None = remove) ------
        desc = None
        if not revert:
            if msg_id is not None:
                row = db.get_message(msg_id)
                data = None
                if row and row.get("action_type") == "chat_set_wallpaper":
                    import json as _json
                    data = _json.loads(row["action_data"] or "{}").get("wallpaper")
                visible = row and (
                    me["id"] in (row.get("from_user_id"), row.get("to_user_id"))
                    or (row.get("to_chat_id") and db.is_chat_member(row["to_chat_id"], me["id"]))
                )
                if not data or not visible:
                    return err(400, "MESSAGE_ID_INVALID")
                desc = data
            elif g(obj, "wallpaper") is not None:
                desc, _k, e = resolve_input_wallpaper(obj.wallpaper, request_settings(obj))
                if e is not None:
                    return e
            # else: wallpaper omitted -> remove

        if kind == "user":
            if target["id"] == me["id"]:
                return err(400, "PEER_ID_INVALID")
            peer_me = {"_": "peerUser", "user_id": target["id"]}
            peer_partner = {"_": "peerUser", "user_id": me["id"]}
            if revert or desc is None:
                cdb.set_chat_wallpaper(me["id"], "user", target["id"], None, False)
                ups_me = [peer_update(peer_me, None, False)]
                if for_both and not revert:
                    cdb.set_chat_wallpaper(target["id"], "user", me["id"], None, False)
                    await push(client, {target["id"]}, [peer_update(peer_partner, None, False)])
                await push(client, {me["id"]}, ups_me)
                return TL.from_dict(helpers.build_updates(ups_me, [], [], int(time.time())))

            prev = cdb.get_chat_wallpaper(me["id"], "user", target["id"])
            same = bool(prev and {k: v for k, v in prev.items() if k != "overridden"} == desc)
            cdb.set_chat_wallpaper(me["id"], "user", target["id"], desc, True)
            ups_me = [peer_update(peer_me, wallpaper_tl(desc, me["id"]), True)]
            ups_partner = []
            if for_both:
                cdb.set_chat_wallpaper(target["id"], "user", me["id"], desc, False)
                ups_partner = [peer_update(peer_partner, wallpaper_tl(desc, target["id"]), False)]
                return await post_private(
                    client, me, target, "chat_set_wallpaper",
                    {"wallpaper": desc, "same": same, "for_both": True}, ups_me, ups_partner)
            # Only for me: no service message (the dialog log is shared with
            # the other side), just sync my sessions.
            await push(client, {me["id"]}, ups_me)
            return TL.from_dict(helpers.build_updates(ups_me, [], [], int(time.time())))

        # ---- groups / channels: wallpaper is shared by every member -------
        if target["kind"] == "group":
            return err(400, "PEER_ID_INVALID")  # basic groups have no wallpaper field in chatFull
        if not db.is_chat_member(target["id"], me["id"]) or target.get("migrated_to_id"):
            return err(400, "PEER_ID_INVALID")
        if not can_edit_chat_look(target, me):
            return err(403, "CHAT_ADMIN_REQUIRED")
        peer_dict = helpers.peer_dict_for_chat(target)
        if revert or desc is None:
            cdb.set_chat_wallpaper(0, "chat", target["id"], None, False)
            ups = [peer_update(peer_dict, None, False)]
            member_ids = [p["user_id"] for p in db.get_chat_participants(target["id"])]
            await push(client, set(member_ids), ups, include_self=False)
            return TL.from_dict(helpers.build_updates(ups, [], [], int(time.time())))
        prev = cdb.get_chat_wallpaper(0, "chat", target["id"])
        same = bool(prev and {k: v for k, v in prev.items() if k != "overridden"} == desc)
        cdb.set_chat_wallpaper(0, "chat", target["id"], desc, True)
        return await post_group(
            client, me, target, "chat_set_wallpaper", {"wallpaper": desc, "same": same, "for_both": True},
            [peer_update(peer_dict, wallpaper_tl(desc, me["id"]), False)])

    # ======================= cloud themes ===================================

    def default_theme_index(inp) -> int | None:
        """Index in the catalogue when `inp` points at one of the `default` themes account.getThemes hands out
        (id 8000+N / slug default_N), else None.  They are not stored rows: saving or installing them is a no-op."""
        if inp is None:
            return None
        n = len(chat_theme_catalogue())
        if inp._ == "inputTheme" and 8000 <= inp.id < 8000 + n:
            return inp.id - 8000
        if inp._ == "inputThemeSlug" and (inp.slug or "").startswith("default_"):
            tail = inp.slug[len("default_"):]
            if tail.isdigit() and int(tail) < n:
                return int(tail)
        return None

    def resolve_theme(inp):
        if inp is None:
            return None
        if inp._ == "inputTheme":
            t = cdb.get_theme(inp.id)
            return t if t is not None and t["access_hash"] == inp.access_hash else None
        if inp._ == "inputThemeSlug":
            return cdb.get_theme_by_slug(inp.slug)
        return None

    def resolve_document(inp):
        if inp is None or inp._ != "inputDocument":
            return None
        info = db.get_media_file(inp.id)
        return info if info is not None and info["kind"] == "document" else None

    _slug_re = re.compile(r"^[A-Za-z0-9_]{1,64}$")

    @on("account.createTheme")
    async def create_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        title = (obj.title or "").strip()
        if not title or len(title) > 128:
            return err(400, "THEME_TITLE_INVALID")
        if not _slug_re.match(obj.slug or "x"):
            return err(400, "THEME_SLUG_INVALID")
        doc = None
        if g(obj, "document") is not None:
            doc = resolve_document(obj.document)
            if doc is None:
                return err(400, "THEME_FILE_INVALID")
        settings = None
        if g(obj, "settings") is not None:
            settings, e = parse_input_theme_settings(obj.settings, me)
            if e is not None:
                return e
        if doc is None and not settings:
            return err(400, "THEME_FILE_INVALID")
        t = cdb.create_theme(me["id"], obj.slug or None, title, doc["id"] if doc else None, settings)
        if t is None:
            return err(400, "THEME_SLUG_INVALID")
        return cloud_theme_tl(t, me["id"])

    @on("account.updateTheme")
    async def update_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        obj = request.obj
        t = resolve_theme(obj.theme)
        if t is None or t["creator_id"] != me["id"]:
            return err(400, "THEME_INVALID")
        slug = g(obj, "slug")
        if slug is not None and not _slug_re.match(slug):
            return err(400, "THEME_SLUG_INVALID")
        if slug is not None and slug != t["slug"] and cdb.get_theme_by_slug(slug) is not None:
            return err(400, "THEME_SLUG_INVALID")
        title = g(obj, "title")
        if title is not None and not title.strip():
            return err(400, "THEME_TITLE_INVALID")
        doc = None
        if g(obj, "document") is not None:
            doc = resolve_document(obj.document)
            if doc is None:
                return err(400, "THEME_FILE_INVALID")
        settings, has_settings = None, g(obj, "settings") is not None
        if has_settings:
            settings, e = parse_input_theme_settings(obj.settings, me)
            if e is not None:
                return e
        t = cdb.update_theme(t["id"], slug, title, doc["id"] if doc else None, settings, has_settings)
        return cloud_theme_tl(t, me["id"])

    @on("account.getTheme")
    async def get_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        di = default_theme_index(request.obj.theme)
        if di is not None:
            return default_theme_tl(di, chat_theme_catalogue()[di], me["id"])
        t = resolve_theme(request.obj.theme)
        if t is None:
            return err(400, "THEME_FORMAT_INVALID" if not request.obj.format else "THEME_INVALID")
        return cloud_theme_tl(t, me["id"])

    @on("account.getThemes")
    async def get_themes(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        themes = cdb.list_user_themes(me["id"])
        cat = chat_theme_catalogue()
        h = (catalogue_hash(cat, 8000) ^ (cdb.calc_hash([t["id"] for t in themes] + [len(themes)]) & 0x7FFFFFFF)) \
            & 0x7FFFFFFF
        layer = getattr(client, "layer", None)
        logger.info(f"[themes] account.getThemes layer={layer} format={getattr(request.obj, 'format', None)} "
                    f"hash={request.obj.hash} -> {'NotModified' if request.obj.hash == h else str(len(cat)) + ' default + ' + str(len(themes)) + ' cloud'}")
        if request.obj.hash and request.obj.hash == h:
            return {"_": "account.themesNotModified"}
        out = [default_theme_tl(i, t, me["id"]) for i, t in enumerate(cat)]
        out += [cloud_theme_tl(t, me["id"]) for t in themes]
        return {"_": "account.themes", "hash": h, "themes": out}

    @on("account.saveTheme")
    async def save_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        if default_theme_index(request.obj.theme) is not None:
            return OK
        t = resolve_theme(request.obj.theme)
        if t is None:
            return err(400, "THEME_INVALID")
        if request.obj.unsave:
            cdb.user_theme_unlink(me["id"], t["id"])
        else:
            cdb.user_theme_link(me["id"], t["id"])
        return OK

    @on("account.installTheme_legacy")
    async def install_theme_legacy(client, request, session_id):
        return await install_theme(client, request, session_id)

    @on("account.installTheme")
    async def install_theme(client, request, session_id):
        me = current_user(client)
        if me is None:
            return unauth
        th = g(request.obj, "theme")
        if th is None:
            prev = cdb.installed_theme_id(me["id"])
            if prev is not None:
                cdb.user_theme_link(me["id"], prev, installed=False)
            return OK
        if default_theme_index(th) is not None:
            return OK
        t = resolve_theme(th)
        if t is None:
            return err(400, "THEME_INVALID")
        cdb.user_theme_link(me["id"], t["id"], installed=True)
        return OK
