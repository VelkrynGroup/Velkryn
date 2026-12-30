"""Smoke test for birthday + Chat Settings (themes, wallpapers, colors).

Drives the real handler functions with requests that are first *serialized
and parsed again* through the TL codec (so the fields look exactly like they
do when a real client sends them) and round-trips every response through the
codec too (so a response that doesn't match the schema fails here instead of
crashing a client). Uses its own throwaway sqlite database and never binds a
socket.

Run with:  DISABLE_HR=1 python3 tools/test_chat_settings_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
import gzip
import os
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_NO_THEME_AUTOIMPORT"] = "1"

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_chat_settings_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
from velkryn.tl import TL


class FakeClient:
    def __init__(self, server, auth_key_id):
        self.server = server
        self.layer = 999
        self.auth_data = SimpleNamespace(auth_key_id=auth_key_id)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj, message_id=1):
        self.obj = obj
        self.message_id = message_id


async def run():
    await m.main()
    pilt = captured["pilt"]

    pushed = []

    async def fake_push(user_ids, payload, exclude_client=None, **kw):
        pushed.append((set(user_ids), payload, exclude_client))

    pilt.push_to_users = fake_push

    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    def roundtrip(result):
        """Serialize a handler result and parse it back - proves it's valid TL."""
        if isinstance(result, dict):
            result = TL.from_dict(result)
        return TL.decode(BytesIO(TL.encode(result)))

    from velkryn.tl.generated import NAME_MAP
    from velkryn.tl.types import FlagsOf

    def fill(o):
        """Give every dict its `flags` words (the codec wants them present)."""
        if isinstance(o, dict) and "_" in o:
            for f, t in NAME_MAP[o["_"]].get("params", {}).items():
                if isinstance(t, FlagsOf):
                    o.setdefault(t.param, 0)
            for v in o.values():
                fill(v)
        elif isinstance(o, list):
            for v in o:
                fill(v)
        return o

    async def call(client, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, client)))))
        res = await pilt.handlers[name][0](client, Msg(req), 1)
        assert res is not None, f"{name}: no result"
        if isinstance(res, dict) and res.get("_") == "rpc_error":
            return TL.from_dict(res)
        return roundtrip(res)

    def is_err(res, message):
        return res._ == "rpc_error" and res.error_message == message

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="A")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="B")
    db.bind_session("111", alice["id"])
    db.bind_session("222", bob["id"])
    ca = FakeClient(pilt, 111)
    cb = FakeClient(pilt, 222)
    db.send_message(from_user_id=alice["id"], to_user_id=bob["id"], text="hi")
    bob_in = {"_": "inputPeerUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}
    alice_in = {"_": "inputPeerUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    iu_alice = {"_": "inputUser", "user_id": alice["id"], "access_hash": alice["access_hash"]}
    iu_bob = {"_": "inputUser", "user_id": bob["id"], "access_hash": bob["access_hash"]}

    async def full(client, iu):
        r = await call(client, "users.getFullUser", id=iu)
        return r.full_user

    def has(o, a):
        return getattr(o, a, None) is not None

    # ---- birthday
    for bad in ({"day": 31, "month": 2}, {"day": 0, "month": 1}, {"day": 1, "month": 13},
                {"day": 29, "month": 2, "year": 2023}, {"day": 1, "month": 1, "year": 1800}):
        r = await call(ca, "account.updateBirthday", birthday={"_": "birthday", **bad})
        check(f"bad birthday {bad}", is_err(r, "BIRTHDAY_INVALID"))
    pushed.clear()
    r = await call(ca, "account.updateBirthday", birthday={"_": "birthday", "day": 29, "month": 2, "year": 2000})
    check("set birthday", r._ == "boolTrue")
    check("updateUser pushed", any(getattr(u, "_", "") == "updateUser" for _, p, _ in pushed for u in p.updates))
    f = await full(cb, iu_alice)
    check("bob sees alice birthday", has(f, "birthday") and f.birthday.day == 29 and f.birthday.year == 2000)
    await call(ca, "account.setPrivacy", key={"_": "inputPrivacyKeyBirthday"},
               rules=[{"_": "inputPrivacyValueDisallowAll"}])
    f = await full(cb, iu_alice)
    check("privacy hides birthday", not has(f, "birthday"))
    f = await full(ca, {"_": "inputUserSelf"})
    check("owner always sees own birthday", has(f, "birthday"))
    r = await call(ca, "account.updateBirthday")
    check("clear birthday", r._ == "boolTrue")
    f = await full(ca, {"_": "inputUserSelf"})
    check("birthday cleared", not has(f, "birthday"))
    r = await call(cb, "users.suggestBirthday", id=iu_alice, birthday={"_": "birthday", "day": 5, "month": 6})
    check("suggestBirthday ok", r._ == "updates" and r.updates[0].message.action._ == "messageActionSuggestBirthday")
    r = await call(ca, "contacts.getBirthdays")
    check("getBirthdays valid", r._ == "contacts.contactBirthdays")

    # ---- peer colors
    r = await call(ca, "account.updateColor", color={"_": "peerColor", "color": 99})
    check("bad color", is_err(r, "COLOR_INVALID"))
    r = await call(ca, "account.updateColor", color={"_": "peerColor", "color": 5, "background_emoji_id": 123})
    check("background emoji needs Premium", getattr(r, "error_message", None) == "PREMIUM_ACCOUNT_REQUIRED")
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)
    r = await call(ca, "account.updateColor", color={"_": "peerColor", "color": 5, "background_emoji_id": 123})
    check("set name color", r._ == "boolTrue")
    r = await call(ca, "account.updateColor", for_profile=True, color={"_": "peerColor", "color": 8})
    check("set profile color", r._ == "boolTrue")
    r = await call(cb, "users.getUsers", id=[iu_alice])
    u = r[0] if isinstance(r, list) else r.data[0] if hasattr(r, "data") else r
    check("user.color visible", u.color.color == 5 and u.color.background_emoji_id == 123 and u.profile_color.color == 8)
    r = await call(ca, "help.getPeerColors", hash=0)
    check("peerColors", r._ == "help.peerColors" and len(r.colors) == 21)
    r2 = await call(ca, "help.getPeerColors", hash=r.hash)
    check("peerColors not modified", r2._ == "help.peerColorsNotModified")
    r = await call(ca, "help.getPeerProfileColors", hash=0)
    check("profileColors", r._ == "help.peerColors" and r.colors[0].colors._ == "help.peerColorProfileSet")
    r = await call(ca, "account.updateColor")
    f = await call(cb, "users.getUsers", id=[iu_alice])

    # ---- chat themes
    r = await call(ca, "account.getChatThemes", hash=0)
    check("getChatThemes", r._ == "account.themes" and len(r.themes) == 12 and r.themes[0].emoticon and len(r.themes[0].settings) == 2)
    r2 = await call(ca, "account.getChatThemes", hash=r.hash)
    check("chatThemes not modified", r2._ == "account.themesNotModified")
    r = await call(ca, "account.getUniqueGiftChatThemes", offset="", limit=10, hash=0)
    check("unique gift themes", r._ == "account.chatThemes")
    r = await call(ca, "messages.setChatTheme", peer=bob_in, theme={"_": "inputChatTheme", "emoticon": "x"})
    check("bad theme", is_err(r, "THEME_INVALID"))
    pushed.clear()
    r = await call(ca, "messages.setChatTheme", peer=bob_in, theme={"_": "inputChatTheme", "emoticon": "\U0001f3e0"})
    check("setChatTheme service msg", r._ == "updates" and r.updates[0].message.action._ == "messageActionSetChatTheme")
    check("partner got push", any(uids == {bob["id"]} for uids, _, _ in pushed))
    fa, fb = await full(ca, iu_bob), await full(cb, iu_alice)
    check("theme visible on both sides", fa.theme.emoticon == "\U0001f3e0" and fb.theme.emoticon == "\U0001f3e0")
    h = await call(cb, "messages.getHistory", peer=alice_in, offset_id=0, offset_date=0, add_offset=0,
                   limit=10, max_id=0, min_id=0, hash=0)
    check("history has theme action", any(getattr(m, "action", None) is not None and m.action._ == "messageActionSetChatTheme" for m in h.messages))
    r = await call(ca, "messages.setChatTheme", peer=bob_in, theme={"_": "inputChatTheme", "emoticon": "\U0001f3e0"})
    check("same theme -> no-op", r._ == "updates" and not r.updates)
    r = await call(ca, "messages.setChatTheme", peer=bob_in, theme={"_": "inputChatThemeEmpty"})
    fa = await full(ca, iu_bob)
    check("theme reset", not has(fa, "theme"))
    r = await call(ca, "messages.setChatTheme", peer={"_": "inputPeerSelf"}, theme={"_": "inputChatThemeEmpty"})
    check("self theme rejected", is_err(r, "PEER_ID_INVALID"))

    # group theme
    chat = await call(ca, "messages.createChat", users=[iu_bob], title="G")
    cid = chat.updates.chats[0].id
    chat_in = {"_": "inputPeerChat", "chat_id": cid}
    r = await call(ca, "messages.setChatTheme", peer=chat_in, theme={"_": "inputChatTheme", "emoticon": "\U0001f33a"})
    check("group bad theme", is_err(r, "THEME_INVALID"))
    r = await call(ca, "messages.setChatTheme", peer=chat_in, theme={"_": "inputChatTheme", "emoticon": "\U0001f337"})
    check("group theme set", r._ == "updates")
    fc = await call(cb, "messages.getFullChat", chat_id=cid)
    check("chatFull.theme_emoticon", fc.full_chat.theme_emoticon == "\U0001f337")

    # ---- wallpapers
    r = await call(ca, "account.getWallPapers", hash=0)
    check("getWallPapers", r._ == "account.wallPapers" and len(r.wallpapers) == 12 and r.wallpapers[0]._ == "wallPaperNoFile")
    r2 = await call(ca, "account.getWallPapers", hash=r.hash)
    check("wallpapers not modified", r2._ == "account.wallPapersNotModified")
    wp0 = r.wallpapers[0]
    r = await call(ca, "account.getWallPaper", wallpaper={"_": "inputWallPaperNoFile", "id": 1001})
    check("getWallPaper builtin", r.id == 1001)
    r = await call(ca, "account.getWallPaper", wallpaper={"_": "inputWallPaperSlug", "slug": "ff0000-0000ff"})
    check("slug color wallpaper", r._ == "wallPaperNoFile" and r.settings.background_color == 0xFF0000)
    r = await call(ca, "account.getWallPaper", wallpaper={"_": "inputWallPaperSlug", "slug": "nope"})
    check("bad slug", is_err(r, "WALLPAPER_INVALID"))

    png = b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + (800).to_bytes(4, "big") + (600).to_bytes(4, "big") + b"\x00" * 200
    db.save_file_part(5001, 0, png)
    r = await call(ca, "account.uploadWallPaper", file={"_": "inputFile", "id": 5001, "parts": 1, "name": "w.png", "md5_checksum": ""},
                   mime_type="image/png", settings={"_": "wallPaperSettings", "blur": True})
    check("uploadWallPaper", r._ == "wallPaper" and r.creator and r.document.size == len(png) and r.settings.blur)
    up = r
    r = await call(ca, "account.uploadWallPaper", file={"_": "inputFile", "id": 5002, "parts": 1, "name": "w", "md5_checksum": ""},
                   mime_type="text/plain", settings={"_": "wallPaperSettings"})
    check("bad mime", is_err(r, "WALLPAPER_MIME_INVALID"))
    inp_up = {"_": "inputWallPaper", "id": up.id, "access_hash": up.access_hash}
    r = await call(cb, "account.getWallPaper", wallpaper=inp_up)
    check("other user sees uploaded wp (not creator)", r._ == "wallPaper" and not r.creator)
    r = await call(ca, "account.getWallPapers", hash=0)
    check("uploaded wp listed", len(r.wallpapers) == 13)
    r = await call(ca, "account.saveWallPaper", wallpaper=inp_up, unsave=True, settings={"_": "wallPaperSettings"})
    r = await call(ca, "account.getWallPapers", hash=0)
    check("unsave removes", len(r.wallpapers) == 12)
    r = await call(ca, "account.installWallPaper", wallpaper=inp_up, settings={"_": "wallPaperSettings"})
    check("install", r._ == "boolTrue")
    r = await call(ca, "account.resetWallPapers")
    check("reset", r._ == "boolTrue")
    r = await call(ca, "account.getMultiWallPapers", wallpapers=[{"_": "inputWallPaperNoFile", "id": 1002}, inp_up])
    check("multi", len(r) == 2 if isinstance(r, list) else len(r.data) == 2)

    # chat wallpaper: only for me
    pushed.clear()
    setwp = lambda c, **kw: call(c, "messages.setChatWallPaper", peer=kw.pop("peer"), **kw)
    r = await setwp(ca, peer=bob_in, wallpaper={"_": "inputWallPaperNoFile", "id": 1003},
                    settings={"_": "wallPaperSettings", "blur": True})
    check("wp for me: updatePeerWallpaper", r._ == "updates" and r.updates[0]._ == "updatePeerWallpaper" and r.updates[0].wallpaper_overridden)
    fa, fb = await full(ca, iu_bob), await full(cb, iu_alice)
    check("alice sees wp, bob does not", has(fa, "wallpaper") and fa.wallpaper.id == 1003 and not has(fb, "wallpaper"))
    r = await setwp(ca, peer=bob_in, wallpaper=inp_up, settings={"_": "wallPaperSettings"}, for_both=True)
    check("for_both service msg", r._ == "updates" and r.updates[0].message.action._ == "messageActionSetChatWallPaper" and r.updates[0].message.action.for_both)
    msg_id = r.updates[0].message.id
    fb = await full(cb, iu_alice)
    check("bob got wp (not overridden)", has(fb, "wallpaper") and fb.wallpaper.id == up.id and not getattr(fb, "wallpaper_overridden", False))
    check("bob pushed updatePeerWallpaper", any(uids == {bob["id"]} and any(getattr(u, "_", "") == "updatePeerWallpaper" for u in p.updates) for uids, p, _ in pushed))
    r = await setwp(cb, peer=alice_in, id=msg_id, settings={"_": "wallPaperSettings"})
    fb = await full(cb, iu_alice)
    check("bob applies wp from message id", fb.wallpaper.id == up.id and fb.wallpaper_overridden)
    r = await setwp(cb, peer=alice_in, id=99999)
    check("bad message id", is_err(r, "MESSAGE_ID_INVALID"))
    r = await setwp(cb, peer=alice_in, revert=True)
    fb = await full(cb, iu_alice)
    check("revert removes", not has(fb, "wallpaper"))
    r = await setwp(ca, peer=bob_in)
    fa = await full(ca, iu_bob)
    check("remove wp", not has(fa, "wallpaper"))
    r = await setwp(ca, peer=bob_in, wallpaper={"_": "inputWallPaperNoFile", "id": 0},
                    settings={"_": "wallPaperSettings"})
    check("custom nofile needs colors", is_err(r, "WALLPAPER_INVALID"))
    r = await setwp(ca, peer=bob_in, wallpaper={"_": "inputWallPaperNoFile", "id": 0},
                    settings={"_": "wallPaperSettings", "background_color": 0x123456, "second_background_color": 0x654321, "rotation": 90})
    check("custom gradient", r._ == "updates" and r.updates[0].wallpaper.settings.second_background_color == 0x654321)
    r = await setwp(ca, peer=chat_in, wallpaper={"_": "inputWallPaperNoFile", "id": 1001})
    check("basic group wp rejected", is_err(r, "PEER_ID_INVALID"))

    # channel wallpaper + theme
    ch = await call(ca, "channels.createChannel", megagroup=True, title="C", about="")
    chid = ch.chats[0].id
    ch_in = {"_": "inputPeerChannel", "channel_id": chid, "access_hash": ch.chats[0].access_hash}
    r = await setwp(ca, peer=ch_in, wallpaper={"_": "inputWallPaperNoFile", "id": 1004})
    check("channel wp", r._ == "updates" and any(getattr(u, "_", "") == "updateNewChannelMessage" for u in r.updates))
    cf = await call(ca, "channels.getFullChannel", channel={"_": "inputChannel", "channel_id": chid, "access_hash": ch.chats[0].access_hash})
    check("channelFull.wallpaper", cf.full_chat.wallpaper.id == 1004)
    r = await call(ca, "messages.setChatTheme", peer=ch_in, theme={"_": "inputChatTheme", "emoticon": "\U0001f3e0"})
    cf = await call(ca, "channels.getFullChannel", channel={"_": "inputChannel", "channel_id": chid, "access_hash": ch.chats[0].access_hash})
    check("channelFull.theme_emoticon", cf.full_chat.theme_emoticon == "\U0001f3e0")

    # ---- cloud themes
    st = [{"_": "inputThemeSettings", "base_theme": {"_": "baseThemeNight"}, "accent_color": 0x5288C1,
           "message_colors": [0x2B5278, 0x1B3A5A], "outbox_accent_color": 0x5288C1,
           "wallpaper": {"_": "inputWallPaperNoFile", "id": 1008}, "wallpaper_settings": {"_": "wallPaperSettings", "blur": True}}]
    r = await call(ca, "account.createTheme", slug="my_theme", title="Mine", settings=st)
    check("createTheme", r._ == "theme" and r.creator and r.settings[0].accent_color == 0x5288C1)
    th = r
    inp_th = {"_": "inputTheme", "id": th.id, "access_hash": th.access_hash}
    r = await call(ca, "account.createTheme", slug="my_theme", title="Dup", settings=st)
    check("dup slug", is_err(r, "THEME_SLUG_INVALID"))
    r = await call(ca, "account.createTheme", slug="x y", title="Dup", settings=st)
    check("bad slug", is_err(r, "THEME_SLUG_INVALID"))
    r = await call(ca, "account.createTheme", slug="empty", title="E")
    check("theme needs content", is_err(r, "THEME_FILE_INVALID"))
    r = await call(cb, "account.getTheme", format="android", theme={"_": "inputThemeSlug", "slug": "my_theme"})
    check("getTheme by slug", r._ == "theme" and not r.creator)
    r = await call(cb, "account.updateTheme", format="android", theme=inp_th, title="Hack")
    check("non-owner update", is_err(r, "THEME_INVALID"))
    r = await call(ca, "account.updateTheme", format="android", theme=inp_th, title="Renamed")
    check("owner update", r.title == "Renamed")
    r = await call(cb, "account.saveTheme", theme=inp_th, unsave=False)
    r = await call(cb, "account.installTheme", dark=True, theme=inp_th, format="android")
    r = await call(cb, "account.getThemes", format="android", hash=0)
    own = [t for t in r.themes if not t.default]
    check("getThemes", len(own) == 1 and own[0].installs_count == 1)
    check("getThemes also carries the default accent themes with settings (Android Color theme row)",
          len(r.themes) - len(own) == 12 and all(t.default and t.settings for t in r.themes if t.default))
    r2 = await call(cb, "account.getThemes", format="android", hash=r.hash)
    check("themes not modified", r2._ == "account.themesNotModified")
    r = await call(cb, "account.installTheme", dark=True)
    dth = {"_": "inputTheme", "id": 8000, "access_hash": 0}
    r = await call(cb, "account.saveTheme", theme=dth, unsave=False)
    check("saveTheme on a default theme (id 8000) is accepted", not is_err(r, "THEME_INVALID"))
    r = await call(cb, "account.installTheme", dark=True, theme=dth, format="android")
    check("installTheme on a default theme is accepted", not is_err(r, "THEME_INVALID"))
    r = await call(cb, "account.getTheme", format="android", theme=dth)
    check("getTheme on a default theme returns it", r._ == "theme" and r.default and r.id == 8000)
    r = await call(cb, "account.installTheme_legacy")
    check("legacy installTheme (flags=0) is accepted", getattr(r, "_", "") in ("boolTrue", "bool") or r is True)
    r = await call(cb, "account.installWallPaper", wallpaper={"_": "inputWallPaperSlug", "slug": "fqv01SQemVIBAAAApND8LDRUhRU"},
                   settings={"_": "wallPaperSettings"})
    check("Android's default wallpaper slug is accepted", not is_err(r, "WALLPAPER_INVALID"))
    r = await call(cb, "account.saveTheme", theme=inp_th, unsave=True)
    r = await call(cb, "account.getThemes", format="android", hash=0)
    check("unsave theme", len([t for t in r.themes if not t.default]) == 0)

    # dialogs still render with service messages
    r = await call(cb, "messages.getDialogs", offset_date=0, offset_id=0, offset_peer={"_": "inputPeerEmpty"}, limit=20, hash=0)
    check("getDialogs ok", r._ in ("messages.dialogs", "messages.dialogsSlice"))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    sys.exit(0 if all(ok) else 1)


asyncio.run(run())
