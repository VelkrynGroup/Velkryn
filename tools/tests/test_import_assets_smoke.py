"""import_downloaded_assets.py: chat themes.  DISABLE_HR=1 python3 tools/tests/test_import_assets_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, importlib.util, json, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_NO_THEME_AUTOIMPORT"] = "1"
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "import_assets_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf

spec = importlib.util.spec_from_file_location("import_downloaded_assets", ROOT / "tools" / "import_downloaded_assets.py")
ida = importlib.util.module_from_spec(spec); spec.loader.exec_module(ida)


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o


class Conn:
    def __init__(self, server, key):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 1)
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): pass


class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


def theme_json(title, emoticon, with_file):
    wp = ({"_": "WallPaper", "id": 5, "pattern": False, "dark": False, "slug": "s",
           "document": {"_": "Document", "attributes": [{"_": "DocumentAttributeImageSize", "w": 1440, "h": 2960}]},
           "settings": {"_": "WallPaperSettings", "blur": True, "background_color": 0x112233, "intensity": 40}}
          if with_file else
          {"_": "WallPaperNoFile", "id": 0, "settings": {"_": "WallPaperSettings", "background_color": 0x445566,
                                                          "second_background_color": 0x778899, "rotation": 45}})
    st = lambda base, acc: {"_": "ThemeSettings", "base_theme": {"_": base}, "accent_color": acc, "outbox_accent_color": acc + 1,
                            "message_colors": [0xAAAAAA], "wallpaper": dict(wp, dark=base == "BaseThemeNight") if with_file else wp}
    return {"_": "Theme", "id": 1, "title": title, "emoticon": emoticon, "slug": "x",
            "settings": [st("BaseThemeDay", 0x3366CC), st("BaseThemeNight", 0x6699FF)]}


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = None
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        return TL.from_dict(res) if isinstance(res, dict) else res
    err_of = lambda r: getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    a = db.create_user(phone="+10000000031", first_name="A", last_name="")
    b = db.create_user(phone="+10000000032", first_name="B", last_name="")
    db.bind_session("1", a["id"]); ca = Conn(pilt, 1); pilt.clients.setdefault("1", set()).add(ca)
    ib = {"_": "inputPeerUser", "user_id": b["id"], "access_hash": b["access_hash"]}

    r0 = await call(ca, "account.getChatThemes", hash=0)
    check("before import: the 12 built-in themes", len(r0.themes) == 12)

    d = Path(tempfile.mkdtemp())
    td = d / "chat_themes"; td.mkdir()
    (td / "0.json").write_text(json.dumps(theme_json("Ice", "\U0001F9CA", True)))
    (td / "0_0.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    (td / "0_1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)      # same bytes as the day file, like the real themes
    from PIL import Image as _Im
    _Im.new("RGB", (155, 320), (10, 20, 30)).save(td / "0_0.thumb.jpg", "JPEG")      # a rendered preview next to the file
    (td / "1.json").write_text(json.dumps(theme_json("Sun", "☀️", False)))
    (td / "2.json").write_text(json.dumps({"_": "Theme", "title": "NoEmoji", "settings": []}))
    ida.import_chat_themes(d)

    r = await call(ca, "account.getChatThemes", hash=0)
    check("after import: only the imported themes are offered", len(r.themes) == 2 and [t.emoticon for t in r.themes] == ["\U0001F9CA", "☀️"])
    check("theme has day + night settings with the right base", [s.base_theme._ for s in r.themes[0].settings] == ["baseThemeDay", "baseThemeNight"])
    check("accent colors imported", r.themes[0].settings[0].accent_color == 0x3366CC and r.themes[0].settings[1].accent_color == 0x6699FF)
    wp = r.themes[0].settings[0].wallpaper
    check("file wallpaper imported as wallPaper with a document", wp._ == "wallPaper" and wp.document.id and wp.settings.blur)
    check("wallpaper document carries a JPEG preview (Android drops themes without one)",
          wp.document.thumbs and wp.document.thumbs[0]._ == "photoSize" and wp.document.thumbs[0].type == "m"
          and (wp.document.thumbs[0].w, wp.document.thumbs[0].h) == (155, 320) and wp.document.thumbs[0].size > 0)
    check("wallpaper document carries ImageSize + file name",
          [a._ for a in wp.document.attributes] == ["documentAttributeImageSize", "documentAttributeFilename"]
          and (wp.document.attributes[0].w, wp.document.attributes[0].h) == (1440, 2960))
    check("dark flag: day variant light, night variant dark", not getattr(r.themes[0].settings[0].wallpaper, "dark", False) and getattr(r.themes[0].settings[1].wallpaper, "dark", False))
    check("day and night share one stored file", wp.document.id == r.themes[0].settings[1].wallpaper.document.id)
    loc = {"_": "inputDocumentFileLocation", "id": wp.document.id, "access_hash": wp.document.access_hash, "file_reference": b"", "thumb_size": "m"}
    fr = await call(ca, "upload.getFile", location=loc, offset=0, limit=1048576)
    check("preview is served as JPEG for thumb_size=m", getattr(fr, "_", "") == "upload.file" and bytes(fr.bytes)[:2] == b"\xff\xd8")
    fr = await call(ca, "upload.getFile", location=dict(loc, thumb_size=""), offset=0, limit=1048576)
    check("the wallpaper file itself is served for the full download", getattr(fr, "_", "") == "upload.file" and bytes(fr.bytes)[:4] == b"\x89PNG")
    wp2 = r.themes[1].settings[0].wallpaper
    check("colour wallpaper imported as wallPaperNoFile", wp2._ == "wallPaperNoFile" and wp2.settings.background_color == 0x445566 and wp2.settings.rotation == 45)
    check("same hash -> NotModified", (await call(ca, "account.getChatThemes", hash=r.hash))._ == "account.themesNotModified")
    check("old hash is no longer valid", (await call(ca, "account.getChatThemes", hash=r0.hash))._ == "account.themes")
    check("setChatTheme accepts an imported emoticon", err_of(await call(ca, "messages.setChatTheme", peer=ib, theme={"_": "inputChatTheme", "emoticon": "\U0001F9CA"})) is None)
    check("setChatTheme refuses a built-in emoticon that is no longer offered",
          err_of(await call(ca, "messages.setChatTheme", peer=ib, theme={"_": "inputChatTheme", "emoticon": "\U0001F3E0"})) == "THEME_INVALID")
    n_files = db.get_conn().execute("SELECT COUNT(*) FROM media_files").fetchone()[0]
    before = await call(ca, "account.getChatThemes", hash=0)
    ida.import_chat_themes(d)
    after = await call(ca, "account.getChatThemes", hash=before.hash)
    check("re-import keeps wallpaper / document ids and the list hash (client caches stay valid)",
          after._ == "account.themesNotModified")
    again = await call(ca, "account.getChatThemes", hash=0)
    check("same document ids after re-import",
          [s.wallpaper.document.id for t in before.themes for s in t.settings if s.wallpaper._ == "wallPaper"]
          == [s.wallpaper.document.id for t in again.themes for s in t.settings if s.wallpaper._ == "wallPaper"])
    # a client that cached the wallpaper slug of an older import still resolves it after a re-import
    old_wp = db.get_conn().execute("SELECT id, slug FROM wallpapers WHERE creator_id = 0 LIMIT 1").fetchone()
    db.get_conn().execute("UPDATE wallpapers SET slug = 'OldRandomSlug1' WHERE id = ?", (old_wp["id"],))
    db.get_conn().execute("UPDATE imported_chat_themes SET settings = REPLACE(settings, ?, ?)",
                          (old_wp["slug"], "OldRandomSlug1"))
    ida.import_chat_themes(d)
    r_ = await call(ca, "account.getWallPaper", wallpaper={"_": "inputWallPaperSlug", "slug": "OldRandomSlug1"})
    check("slug cached before a re-import still resolves (no WALLPAPER_INVALID)", r_._ == "wallPaper")
    ida.import_chat_themes(d)
    check("re-import is idempotent", len((await call(ca, "account.getChatThemes", hash=0)).themes) == 2)
    check("re-import does not pile up old wallpaper files", db.get_conn().execute("SELECT COUNT(*) FROM media_files").fetchone()[0] == n_files)

    # --- system sticker sets (animated emoji / dice) must reach clients, not an empty placeholder ---
    from PIL import Image
    sd = d / "stickersets"
    import gzip
    _lottie = gzip.compress(json.dumps({"v": "5.5.2", "fr": 60, "ip": 0, "op": 60, "w": 512, "h": 512, "layers": [{"ty": 4}]}).encode())
    for dirname, short in (("animated_emoji", "AnimatedEmojies"), ("dice_football1", "DiceFootball"), ("dice_football2", "DiceFootball")):
        (sd / dirname).mkdir(parents=True, exist_ok=True)
        n_docs = 1 if dirname == "animated_emoji" else 6        # a game set needs every outcome frame (football: 6) as a tgs Lottie
        for i in range(n_docs):
            if dirname == "animated_emoji":
                Image.new("RGBA", (512, 512), (255, 0, 0, 255)).save(sd / dirname / f"{i}.webp")
            else:
                (sd / dirname / f"{i}.tgs").write_bytes(_lottie)
        (sd / dirname / "set.json").write_text(json.dumps({"set": {"title": short, "short_name": short},
            "documents": [{"attributes": [{"_": "documentAttributeSticker", "alt": "\U0001F44D"}]} for _ in range(n_docs)]}))
    ida.import_stickersets(d)
    ida.import_stickersets(d)   # re-run keeps the mapping
    r = await call(ca, "messages.getStickerSet", stickerset={"_": "inputStickerSetAnimatedEmoji"}, hash=0)
    check("getStickerSet(inputStickerSetAnimatedEmoji) returns the imported documents", r._ == "messages.stickerSet" and len(r.documents) == 1 and r.set.short_name == "AnimatedEmojies")
    check("animated emoji pack carries the emoticon", r.packs and r.packs[0].emoticon == "\U0001F44D")
    r = await call(ca, "messages.getStickerSet", stickerset={"_": "inputStickerSetDice", "emoticon": "\u26bd\ufe0f"}, hash=0)
    check("dice (with FE0F) resolves to the imported set", r._ == "messages.stickerSet" and len(r.documents) == 6)
    r = await call(ca, "messages.getStickerSet", stickerset={"_": "inputStickerSetEmojiGenericAnimations"}, hash=0)
    check("not imported system set still answers with an empty placeholder", r._ == "messages.stickerSet" and len(r.documents) == 0)
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
