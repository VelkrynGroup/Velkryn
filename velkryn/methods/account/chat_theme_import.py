"""Chat themes downloaded by tools/download/chat_themes.py (account.getChatThemes of the real Telegram) ->
imported_chat_themes (emoticon, title, day / night settings, wallpaper files).

Lives in the server package (not in tools/) so that the server can import the bundled themes by itself on start
(`ensure_chat_themes`), and tools/import_downloaded_assets.py just calls `import_chat_themes`.

What a client needs from every theme wallpaper, apart from the file itself - this is what the old importer left out and
why Android showed only its two local cards (home + palette) and none of the server themes:

  * `document.thumbs`   - a small JPEG preview (type "m").  Android builds the chat-theme cards from these previews; with
                          a wallpaper document without `thumbs` the whole list is dropped on the client.
  * `documentAttributeImageSize` - w/h of the pattern (real Telegram sends it for `application/x-tgwallpattern`).
  * `wallPaper.dark`    - set for the night variant.

Previews come from `<idx>_<n>.thumb.jpg` next to `<idx>_<n>.tgv` (tools/make_theme_thumbs.py renders them); when a file
is missing a plain gradient JPEG is generated from the wallpaper colours (needs Pillow), so a theme never goes out without one.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path

from loguru import logger

import velkryn.db as db
import velkryn.methods.db.chat_settings_db as cdb

BASE_THEMES = {"BaseThemeClassic": "classic", "BaseThemeDay": "day", "BaseThemeNight": "night",
               "BaseThemeTinted": "tinted", "BaseThemeArctic": "arctic"}
WALLPAPER_SETTINGS_FIELDS = ("background_color", "second_background_color", "third_background_color",
                             "fourth_background_color", "intensity", "rotation", "emoticon")
MIME_BY_EXT = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
               "svg": "image/svg+xml", "tgv": "application/x-tgwallpattern", "bin": "application/octet-stream"}
THUMB_SIZE = (155, 320)


def _det_id(*parts: str) -> int:
    """Stable 62-bit id from content: re-importing the same theme files gives the same ids.  Random ids on every import
    orphaned the ones a client had already cached (the list stayed "not modified" while the old documents were gone)."""
    h = hashlib.sha256("|".join(parts).encode()).digest()
    return int.from_bytes(h[:8], "big") % (2 ** 62 - 2 ** 40) + 2 ** 40


def _find(out_dir: Path, idx, suffix: str) -> Path | None:
    matches = sorted(p for p in out_dir.glob(f"{idx}{suffix}.*") if not p.name.endswith(".thumb.jpg"))
    return matches[0] if matches else None


def _wallpaper_settings(ws: dict | None) -> dict | None:
    if not ws:
        return None
    out = {k: ws[k] for k in WALLPAPER_SETTINGS_FIELDS if ws.get(k) is not None}
    for k in ("blur", "motion"):
        if ws.get(k):
            out[k] = True
    return out or None


def _gradient_thumb(settings: dict | None) -> tuple[bytes, int, int] | None:
    """Fallback preview: the wallpaper's colours as a vertical gradient (JPEG).  None without Pillow."""
    try:
        from PIL import Image
    except Exception:
        return None
    s = settings or {}
    cols = [s.get(k) for k in ("background_color", "second_background_color", "third_background_color",
                               "fourth_background_color") if s.get(k) is not None] or [0x808080]
    rgb = [((c >> 16) & 255, (c >> 8) & 255, c & 255) for c in cols]
    w, h = THUMB_SIZE
    im = Image.new("RGB", (w, h))
    px = im.load()
    for y in range(h):
        t = y / max(h - 1, 1) * (len(rgb) - 1)
        i = min(int(t), len(rgb) - 2) if len(rgb) > 1 else 0
        f = t - i if len(rgb) > 1 else 0
        a, b = rgb[i], rgb[min(i + 1, len(rgb) - 1)]
        c = tuple(int(a[k] + (b[k] - a[k]) * f) for k in range(3))
        for x in range(w):
            px[x, y] = c
    out = io.BytesIO()
    im.save(out, "JPEG", quality=80)
    return out.getvalue(), w, h


def _jpeg_size(data: bytes) -> tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return THUMB_SIZE


def _doc_image_size(wp: dict) -> tuple[int, int]:
    for a in ((wp.get("document") or {}).get("attributes") or []):
        if (a.get("_") or "").lower() == "documentattributeimagesize":
            return int(a.get("w") or 0), int(a.get("h") or 0)
    return 0, 0


def _wallpaper_descriptor(wp: dict | None, file: Path | None, cache: dict | None = None,
                          owner: str = "") -> dict | None:
    """Downloaded WallPaper / WallPaperNoFile -> the descriptor chat_settings.wallpaper_tl understands."""
    if not wp:
        return None
    settings = _wallpaper_settings(wp.get("settings"))
    if wp.get("_") == "WallPaperNoFile" or file is None:
        if file is None and wp.get("_") == "WallPaper":
            logger.warning("theme wallpaper file is missing - the theme keeps only its colours")
        return {"t": "nofile", "id": 0, "settings": settings or {"background_color": 0}}
    cache = cache if cache is not None else {}
    ext = file.suffix.lower().lstrip(".")
    mime = MIME_BY_EXT.get(ext, "application/octet-stream")
    if wp.get("pattern") and ext == "svg":
        mime = "application/x-tgwallpattern"
    # the day and the night variant usually share one file: store it (and its preview) once
    raw = file.read_bytes()
    tf = file.with_name(file.stem + ".thumb.jpg")
    thumb_raw = tf.read_bytes() if tf.exists() else b""
    key = hashlib.sha1(raw).hexdigest()          # day and night share the file; the first variant's preview is used
    media_id, ident = cache.get(key, (None, None))
    if media_id is None:
        ident = hashlib.sha1(raw + b"|" + thumb_raw).hexdigest()     # the id changes when the preview file changes
        w, h = _doc_image_size(wp)
        attrs = []
        if w and h:
            attrs.append({"_": "documentAttributeImageSize", "w": w, "h": h})
        attrs.append({"_": "documentAttributeFilename", "file_name": file.name})
        thumb = thumb_w = thumb_h = None
        if thumb_raw:
            thumb = thumb_raw
            thumb_w, thumb_h = _jpeg_size(thumb)
        else:
            g = _gradient_thumb(settings)
            if g:
                thumb, thumb_w, thumb_h = g
            else:
                logger.warning(f"{file.name}: no preview (<name>.thumb.jpg missing, Pillow not installed) - Android will "
                               f"not show this theme")
        media = db.add_media_file("document", None, mime, raw, w=w, h=h, file_name=file.name,
                                  attributes=attrs, thumb=thumb, thumb_w=thumb_w or 0, thumb_h=thumb_h or 0,
                                  fixed_id=_det_id("media", ident),
                                  fixed_access_hash=_det_id("media-hash", ident))
        media_id = media["id"]
        cache[key] = (media_id, ident)
    wp_key = f"{owner}|{ident}|{int(bool(wp.get('dark')))}"
    slug = hashlib.sha256(("wp-slug|" + wp_key).encode()).hexdigest()[:12]
    row = cdb.create_wallpaper(0, media_id, bool(wp.get("pattern")), settings, dark=bool(wp.get("dark")),
                               fixed=(_det_id("wp", wp_key), _det_id("wp-hash", wp_key), slug))
    return {"t": "file", "wp_id": row["id"], "settings": settings}


def _drop_old_rows(emoticon: str) -> dict[int, tuple[str, int]]:
    """A re-import replaces the theme; its previous wallpaper rows and files would only pile up."""
    conn = db.get_conn()
    row = conn.execute("SELECT settings FROM imported_chat_themes WHERE emoticon=?", (emoticon,)).fetchone()
    old: dict[int, tuple[str, int]] = {}
    if row is None:
        return old
    try:
        for si, s in enumerate(json.loads(row["settings"])):
            d = s.get("wallpaper") or {}
            if d.get("t") != "file":
                continue
            wp = cdb.get_wallpaper(d.get("wp_id", 0))
            if wp is None or wp["creator_id"] != 0:
                continue
            old[si] = (wp["slug"], wp["id"])
            conn.execute("DELETE FROM wallpapers WHERE id=?", (wp["id"],))
            if not conn.execute("SELECT 1 FROM wallpapers WHERE media_id=?", (wp["media_id"],)).fetchone():
                conn.execute("DELETE FROM media_files WHERE id=?", (wp["media_id"],))
        conn.commit()
    except Exception as e:                      # cleanup is best-effort, never a reason to fail the import
        logger.warning(f"chat theme cleanup for {emoticon!r} failed: {e}")
    return old


def import_chat_themes(data_dir: Path) -> tuple[int, int]:
    """Import <data_dir>/chat_themes/*.json (+ wallpaper files).  Once any theme is imported the server offers these
    instead of its 12 built-in ones.  Re-running replaces the themes with the same emoticon.  -> (imported, skipped)"""
    tdir = data_dir / "chat_themes"
    if not tdir.exists():
        logger.warning(f"{tdir} doesn't exist - run tools/download/chat_themes.py first. Skipping.")
        return 0, 0
    conn = db.get_conn()
    cdb.init_tables(conn)
    imported = skipped = 0
    cache: dict = {}
    for json_path in sorted(tdir.glob("*.json"), key=lambda p: (not p.stem.isdigit(), int(p.stem) if p.stem.isdigit() else 0)):
        if not json_path.stem.isdigit():
            continue
        info = json.loads(json_path.read_text(encoding="utf-8"))
        idx = int(json_path.stem)
        emoticon = info.get("emoticon")
        if not emoticon:
            logger.warning(f"{json_path.name}: no emoticon (not a chat theme?), skipping")
            skipped += 1
            continue
        old_rows = _drop_old_rows(emoticon)
        settings = []
        for si, st in enumerate(info.get("settings") or []):
            if st.get("accent_color") is None:
                continue
            wp = st.get("wallpaper")
            file = None
            if wp and wp.get("_") == "WallPaper":
                file = _find(tdir, idx, f"_{si}")
            settings.append({
                "base": BASE_THEMES.get((st.get("base_theme") or {}).get("_"), "day"),
                "accent_color": st["accent_color"],
                "outbox_accent_color": st.get("outbox_accent_color"),
                "message_colors": st.get("message_colors") or [],
                "animated": bool(st.get("message_colors_animated")),
                "wallpaper": _wallpaper_descriptor(wp, file, cache, owner=f"{emoticon}:{si}"),
            })
        if not settings:
            logger.warning(f"{emoticon!r}: no usable settings, skipping")
            skipped += 1
            continue
        for si_, (old_slug, old_id) in old_rows.items():
            new = (settings[si_].get("wallpaper") if si_ < len(settings) else None)
            new = new if new and new.get("t") == "file" else next(
                (x["wallpaper"] for x in settings if x.get("wallpaper") and x["wallpaper"].get("t") == "file"), None)
            nw = cdb.get_wallpaper(new["wp_id"]) if new else None
            if nw and old_slug != nw["slug"]:
                cdb.add_wallpaper_alias(old_slug, old_id, new["wp_id"])
        cdb.upsert_imported_chat_theme(emoticon, info.get("title") or emoticon, idx, settings)
        imported += 1
    logger.success(f"Chat themes: imported {imported}, skipped {skipped}")
    return imported, skipped


def _needs_import() -> bool:
    """True when no theme is imported yet, or an imported one has a wallpaper without a preview (an import made by the
    old importer - clients drop such themes)."""
    themes = cdb.imported_chat_themes()
    if not themes:
        return True
    for t in themes:
        for s in t["settings"]:
            d = s.get("wallpaper") or {}
            if d.get("t") != "file":
                continue
            wp = cdb.get_wallpaper(d.get("wp_id", 0))
            info = db.get_media_file(wp["media_id"]) if wp else None
            if info is None or not info.get("has_thumb"):
                return True
            if not re.fullmatch(r"[0-9a-f]{12}", wp["slug"] or ""):
                return True          # imported before ids became content-based: re-import once (see _det_id)
    return False


def _builtin_wallpaper(settings: dict, owner: str, dark: bool) -> dict:
    """A real wallpaper DOCUMENT (gradient JPEG + preview) for a built-in theme: Android drops the whole theme list when
    a theme's wallpaper has no document / `thumbs`, so the colour-only `wallPaperNoFile` of the built-in set showed
    nothing but the two local cards."""
    g = _gradient_thumb(settings)
    if g is None:
        return {"t": "nofile", "id": 0, "settings": settings}
    raw, w, h = g
    ident = hashlib.sha1(raw + owner.encode()).hexdigest()
    name = f"builtin_{hashlib.sha1(owner.encode()).hexdigest()[:8]}.jpg"
    media = db.add_media_file("document", None, "image/jpeg", raw, w=w, h=h, file_name=name,
                              attributes=[{"_": "documentAttributeImageSize", "w": w, "h": h},
                                          {"_": "documentAttributeFilename", "file_name": name}],
                              thumb=raw, thumb_w=w, thumb_h=h,
                              fixed_id=_det_id("media", ident), fixed_access_hash=_det_id("media-hash", ident))
    wp_key = f"{owner}|{ident}|{int(dark)}"
    slug = hashlib.sha256(("wp-slug|" + wp_key).encode()).hexdigest()[:12]
    row = cdb.create_wallpaper(0, media["id"], False, settings, dark=dark,
                               fixed=(_det_id("wp", wp_key), _det_id("wp-hash", wp_key), slug))
    return {"t": "file", "wp_id": row["id"], "settings": settings}


def import_builtin_chat_themes() -> int:
    """No data/chat_themes (real Telegram files): store the 12 built-in themes with real wallpaper documents."""
    from velkryn.methods.account.chat_settings import CHAT_THEMES, _wp_settings_for_colors
    cdb.init_tables(db.get_conn())
    n = 0
    for idx, (emo, title, day, night) in enumerate(CHAT_THEMES):
        sets = []
        for si, (base, (accent, out_accent, msgs, wp)) in enumerate((("day", day), ("night", night))):
            sets.append({"base": base, "accent_color": accent, "outbox_accent_color": out_accent,
                         "message_colors": msgs, "animated": False,
                         "wallpaper": _builtin_wallpaper(_wp_settings_for_colors(wp, 45), f"{emo}:{si}", base == "night")})
        cdb.upsert_imported_chat_theme(emo, title, idx, sets)
        n += 1
    logger.success(f"Built-in chat themes stored with wallpaper previews: {n}")
    return n


def ensure_chat_themes(data_dir: Path) -> None:
    """Server start: import the themes found in <data_dir>/chat_themes when nothing (usable) is imported yet; without
    that folder the built-in themes are stored with generated wallpaper previews (needs Pillow).
    VELKRYN_NO_THEME_AUTOIMPORT=1 switches this off (the smoke tests count on the built-in set)."""
    if os.environ.get("VELKRYN_NO_THEME_AUTOIMPORT") == "1":
        return
    try:
        cdb.init_tables(db.get_conn())
        has_files = (data_dir / "chat_themes").is_dir() and any((data_dir / "chat_themes").glob("*.json"))
        if has_files:
            if _needs_import():
                import_chat_themes(data_dir)
        elif _needs_import():          # nothing imported (or a broken import) and no files to import from
            import_builtin_chat_themes()
        from velkryn.methods.account.chat_settings import chat_theme_catalogue, theme_catalogue_problems, catalogue_hash
        cat = chat_theme_catalogue()
        problems = theme_catalogue_problems(cat)
        for p in problems:
            logger.error(f"[themes] {p}")
        logger.info(f"[themes] catalogue: {len(cat)} themes {[t['emoticon'] for t in cat]}, "
                    f"list hash {catalogue_hash(cat, 7000)}, {len(problems)} problem(s)")
    except Exception as e:                      # never keep the server from starting over decoration
        logger.warning(f"chat themes auto-import failed: {e}")
