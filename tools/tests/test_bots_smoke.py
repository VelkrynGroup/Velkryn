"""Smoke test for bots.py: all 30 bots.* methods and the hooks they add (userFull.bot_info, usernames, verification...).

Drives the real handler functions with requests that are serialised and parsed again through the TL codec.

Run with:  DISABLE_HR=1 python3 tools/tests/test_bots_smoke.py
"""
import velkryn.access_hash as _AH
from ah_shim import fix as _ah_fix
import asyncio
import json
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

import velkryn.db as db

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_bots_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
import velkryn.methods.db.auth_db as adb
import velkryn.methods.bots.bots as bots
import velkryn.methods.messages.messages_extra as mse
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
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


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        TL.encode(payload)    # everything pushed live must be serialisable
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    bot, _tok = adb.create_bot("Helper", "helper_bot", owner_id=alice["id"])
    bot2, _tok2 = adb.create_bot("Other", "other_bot")
    bot3, _tok3 = adb.create_bot("Third", "third_bot")
    for i, u in enumerate((alice, bob, carol, bot, bot2, bot3), 1):
        db.bind_session(str(i), u["id"])
    import velkryn.methods.premium.premium as _prem; _prem.grant(alice["id"], 30)  # emoji status is Premium-only
    ca, cb, cc, cbot, cbot2, cbot3 = (FakeClient(pilt, i) for i in range(1, 7))
    rnd = iter(range(1000, 10 ** 6))

    async def call(c, name, /, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)):
            TL.encode(res)
        if getattr(res, "_", "") == "vector":
            return list(res.data)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def A(o, name, default=None):
        try:
            v = getattr(o, name)
            return default if v is None else v
        except AttributeError:
            return default

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def is_false(r):
        return r is False or getattr(r, "_", "") == "boolFalse"

    def iu(u):
        return {"_": "inputUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def ip(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    def cmd(name, desc="d"):
        return {"_": "botCommand", "command": name, "description": desc}

    def scope(name, **kw):
        return {"_": "botCommandScope" + name, **kw}

    def data_json(obj):
        return {"_": "dataJSON", "data": obj if isinstance(obj, str) else json.dumps(obj)}

    def pushed_updates(uid, typ):
        out = []
        for i, payload in pushed:
            if i == uid:
                payload = TL.decode(BytesIO(TL.encode(payload)))
                for u in (A(payload, "updates", None) or [A(payload, "update")]):
                    if u is not None and u._ == typ:
                        out.append(u)
        return out

    seen_marks = {}

    async def wait_push(uid, typ, tries=300):
        for _ in range(tries):
            r = pushed_updates(uid, typ)
            if len(r) > seen_marks.get((uid, typ), 0):
                seen_marks[(uid, typ)] = len(r)
                return r[seen_marks[(uid, typ)] - 1]
            await asyncio.sleep(0.01)
        raise AssertionError(f"no {typ} pushed")

    async def full(c, u):
        r = await call(c, "users.getFullUser", id=iu(u))
        return r.full_user, r.users[0]

    bots.BOT_TIMEOUT = 2

    # ---------------------------------------------------------------- the whole group is registered
    tl_methods = sorted(k for k in pilt.handlers if k.startswith("bots."))
    wanted = sorted("bots." + n for n in (
        "sendCustomRequest answerWebhookJSONQuery setBotCommands resetBotCommands getBotCommands setBotMenuButton "
        "getBotMenuButton setBotBroadcastDefaultAdminRights setBotGroupDefaultAdminRights setBotInfo getBotInfo "
        "reorderUsernames toggleUsername canSendMessage allowSendMessage invokeWebViewCustomMethod getPopularAppBots "
        "addPreviewMedia editPreviewMedia deletePreviewMedia reorderPreviewMedias getPreviewInfo getPreviewMedias "
        "updateUserEmojiStatus toggleUserEmojiStatusPermission checkDownloadFileParams getAdminedBots "
        "updateStarRefProgram setCustomVerification getBotRecommendations").split())
    # + the layer-224 managed-bot methods (velkryn/methods/messages/layer224.py)
    wanted = sorted(wanted + ["bots." + n for n in (
        "checkUsername createBot exportBotToken requestWebViewButton getRequestedWebViewButton").split()])
    # + the layer-225 access-settings methods (velkryn/methods/messages/layer225.py)
    wanted = sorted(wanted + ["bots." + n for n in ("getAccessSettings editAccessSettings").split()])
    # + the layer-227 stub (velkryn/methods/messages/layer227.py)
    wanted = sorted(wanted + ["bots.setJoinChatResults"])
    # + the layer-231 stubs (velkryn/methods/messages/layer231.py)
    wanted = sorted(wanted + ["bots.addUsername", "bots.removeUsername"])
    check("all 30 bots.* methods (+5 of layer 224, +2 of layer 225, +1 of layer 227, +2 of layer 231) are registered", tl_methods == wanted and len(wanted) == 40)

    # ---------------------------------------------------------------- commands
    r = await call(ca, "bots.setBotCommands", scope=scope("Default"), lang_code="", commands=[cmd("start")])
    check("setBotCommands: users cannot", err_of(r) == "USER_BOT_REQUIRED")
    r = await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="", commands=[cmd("start", "Begin"), cmd("help", "Help me")])
    check("setBotCommands default", is_true(r))
    r = await call(cbot, "bots.getBotCommands", scope=scope("Default"), lang_code="")
    check("getBotCommands returns them", [c.command for c in r] == ["start", "help"] and r[0].description == "Begin")
    check("setBotCommands: bad command", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="", commands=[cmd("Bad-Name")])) == "BOT_COMMAND_INVALID")
    check("setBotCommands: duplicate", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="", commands=[cmd("a"), cmd("a")])) == "BOT_COMMAND_INVALID")
    check("setBotCommands: empty description", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="", commands=[cmd("a", "")])) == "BOT_COMMAND_DESCRIPTION_INVALID")
    check("setBotCommands: too many", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="",
                                                        commands=[cmd(f"c{i}") for i in range(101)])) == "COMMANDS_TOO_MUCH")
    check("setBotCommands: bad lang", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="english", commands=[cmd("a")])) == "LANG_CODE_INVALID")
    check("failed calls changed nothing", len(await call(cbot, "bots.getBotCommands", scope=scope("Default"), lang_code="")) == 2)

    # alice talks to the bot, so she is a "known" viewer; per-scope commands
    await call(ca, "messages.sendMessage", peer=ip(bot), message="hi", random_id=next(rnd))
    fu, tu = await full(ca, bot)
    check("userFull.bot_info: default commands", fu.bot_info is not None and [c.command for c in fu.bot_info.commands] == ["start", "help"])
    check("user.bot_info_version", tu.bot and tu.bot_info_version is not None)
    pushed.clear()
    seen_marks.clear()
    await call(cbot, "bots.setBotCommands", scope=scope("Users"), lang_code="", commands=[cmd("private", "Only in DMs")])
    fu, _ = await full(ca, bot)
    check("users scope beats default in a private chat", [c.command for c in fu.bot_info.commands] == ["private"])
    up = await wait_push(alice["id"], "updateBotCommands")
    check("updateBotCommands pushed to the user", up.bot_id == bot["id"] and [c.command for c in up.commands] == ["private"])
    await call(cbot, "bots.setBotCommands", scope=scope("PeerUser", peer=ip(alice), user_id=iu(alice)), lang_code="", commands=[cmd("vip")])
    fu, _ = await full(ca, bot)
    check("peer+user scope beats users scope", [c.command for c in fu.bot_info.commands] == ["vip"])
    fu_b, _ = await full(cb, bot)
    check("other users do not see the peer+user commands", [c.command for c in fu_b.bot_info.commands] == ["private"])
    await call(cbot, "bots.setBotCommands", scope=scope("Default"), lang_code="de", commands=[cmd("anfang", "Los")])
    r = await call(cbot, "bots.getBotCommands", scope=scope("Default"), lang_code="de")
    check("commands are stored per language", [c.command for c in r] == ["anfang"])
    check("getBotCommands exact scope only", [c.command for c in await call(cbot, "bots.getBotCommands", scope=scope("Chats"), lang_code="")] == [])
    check("resetBotCommands", is_true(await call(cbot, "bots.resetBotCommands", scope=scope("PeerUser", peer=ip(alice), user_id=iu(alice)), lang_code="")))
    fu, _ = await full(ca, bot)
    check("after reset the broader scope applies again", [c.command for c in fu.bot_info.commands] == ["private"])
    check("setBotCommands with [] deletes", is_true(await call(cbot, "bots.setBotCommands", scope=scope("Users"), lang_code="", commands=[]))
          and [c.command for c in (await full(ca, bot))[0].bot_info.commands] == ["start", "help"])
    check("scope Peer: stranger peer rejected", err_of(await call(cbot, "bots.setBotCommands", scope=scope("Peer", peer={"_": "inputPeerChat", "chat_id": 999999}), lang_code="", commands=[cmd("x")])) == "PEER_ID_INVALID")

    # group scopes
    chat = db.create_chat(alice["id"], "Team", [bob["id"], bot["id"]])
    cpeer = {"_": "inputPeerChat", "chat_id": chat["id"]}
    await call(cbot, "bots.setBotCommands", scope=scope("Chats"), lang_code="", commands=[cmd("group")])
    await call(cbot, "bots.setBotCommands", scope=scope("ChatAdmins"), lang_code="", commands=[cmd("admin")])
    ci_a = (await call(ca, "messages.getFullChat", chat_id=chat["id"])).full_chat
    ci_b = (await call(cb, "messages.getFullChat", chat_id=chat["id"])).full_chat
    check("chatFull.bot_info lists the bot's commands (admin vs member)",
          ci_a.bot_info and [c.command for c in ci_a.bot_info[0].commands] == ["admin"]
          and ci_b.bot_info and [c.command for c in ci_b.bot_info[0].commands] == ["group"])
    await call(cbot, "bots.setBotCommands", scope=scope("Peer", peer=cpeer), lang_code="", commands=[cmd("thischat")])
    ci_b = (await call(cb, "messages.getFullChat", chat_id=chat["id"])).full_chat
    check("peer scope in a group", [c.command for c in ci_b.bot_info[0].commands] == ["thischat"])
    await wait_push(bob["id"], "updateBotCommands")
    check("get/reset on a group scope", len(await call(cbot, "bots.getBotCommands", scope=scope("Peer", peer=cpeer), lang_code="")) == 1
          and is_true(await call(cbot, "bots.resetBotCommands", scope=scope("Peer", peer=cpeer), lang_code="")))

    # ---------------------------------------------------------------- menu button
    check("getBotMenuButton default", (await call(cbot, "bots.getBotMenuButton", user_id={"_": "inputUserEmpty"}))._ == "botMenuButtonDefault")
    check("setBotMenuButton: users cannot", err_of(await call(ca, "bots.setBotMenuButton", user_id={"_": "inputUserEmpty"}, button={"_": "botMenuButtonCommands"})) == "USER_BOT_REQUIRED")
    check("setBotMenuButton: http url rejected", err_of(await call(cbot, "bots.setBotMenuButton", user_id={"_": "inputUserEmpty"}, button={"_": "botMenuButton", "text": "Open", "url": "http://x.example"})) == "URL_INVALID")
    check("setBotMenuButton: empty text rejected", err_of(await call(cbot, "bots.setBotMenuButton", user_id={"_": "inputUserEmpty"}, button={"_": "botMenuButton", "text": "", "url": "https://x.example"})) == "BUTTON_TEXT_INVALID")
    check("setBotMenuButton for everybody", is_true(await call(cbot, "bots.setBotMenuButton", user_id={"_": "inputUserEmpty"}, button={"_": "botMenuButtonCommands"})))
    check("getBotMenuButton: commands", (await call(cbot, "bots.getBotMenuButton", user_id={"_": "inputUserEmpty"}))._ == "botMenuButtonCommands")
    check("getBotMenuButton: inherits default for a user", (await call(cbot, "bots.getBotMenuButton", user_id=iu(alice)))._ == "botMenuButtonCommands")
    pushed.clear()
    seen_marks.clear()
    check("setBotMenuButton for one user", is_true(await call(cbot, "bots.setBotMenuButton", user_id=iu(alice), button={"_": "botMenuButton", "text": "Open", "url": "https://app.example.org/x"})))
    mb = await call(cbot, "bots.getBotMenuButton", user_id=iu(alice))
    check("user-specific button", mb._ == "botMenuButton" and mb.text == "Open" and mb.url == "https://app.example.org/x")
    up = await wait_push(alice["id"], "updateBotMenuButton")
    check("updateBotMenuButton pushed", up.bot_id == bot["id"] and up.button._ == "botMenuButton")
    fu, _ = await full(ca, bot)
    fu_b, _ = await full(cb, bot)
    check("userFull.bot_info.menu_button per viewer", fu.bot_info.menu_button._ == "botMenuButton" and fu_b.bot_info.menu_button._ == "botMenuButtonCommands")
    check("setBotMenuButton: unknown user", err_of(await call(cbot, "bots.setBotMenuButton", user_id={"_": "inputUser", "user_id": 987654, "access_hash": 1}, button={"_": "botMenuButtonCommands"})) == "USER_ID_INVALID")
    await call(cbot, "bots.setBotMenuButton", user_id=iu(alice), button={"_": "botMenuButtonDefault"})
    check("per-user Default clears the override", (await call(cbot, "bots.getBotMenuButton", user_id=iu(alice)))._ == "botMenuButtonCommands")

    # ---------------------------------------------------------------- default admin rights
    gr = {"_": "chatAdminRights", "delete_messages": True, "ban_users": True}
    br = {"_": "chatAdminRights", "post_messages": True, "edit_messages": True}
    check("setBotGroupDefaultAdminRights", is_true(await call(cbot, "bots.setBotGroupDefaultAdminRights", admin_rights=gr)))
    check("setBotBroadcastDefaultAdminRights", is_true(await call(cbot, "bots.setBotBroadcastDefaultAdminRights", admin_rights=br)))
    check("admin rights: users cannot", err_of(await call(ca, "bots.setBotGroupDefaultAdminRights", admin_rights=gr)) == "USER_BOT_REQUIRED")
    fu, _ = await full(cb, bot)
    check("userFull carries the default admin rights", fu.bot_group_admin_rights.delete_messages and fu.bot_group_admin_rights.ban_users
          and not fu.bot_group_admin_rights.post_messages and fu.bot_broadcast_admin_rights.post_messages)

    # ---------------------------------------------------------------- setBotInfo / getBotInfo
    r = await call(cbot, "bots.getBotInfo", lang_code="")
    check("getBotInfo (bot itself)", r._ == "bots.botInfo" and r.name == "Helper")
    pushed.clear()
    check("setBotInfo (bot itself)", is_true(await call(cbot, "bots.setBotInfo", lang_code="", name="Helper Pro", about="I help", description="Long description")))
    check("profile change pushed as updateUser to people who know the bot", len(pushed_updates(bob["id"], "updateUser")) >= 1
          and len(pushed_updates(alice["id"], "updateUser")) >= 1)
    r = await call(ca, "bots.getBotInfo", bot=iu(bot), lang_code="")
    check("getBotInfo (owner)", r.name == "Helper Pro" and r.about == "I help" and r.description == "Long description")
    fu, tu = await full(cb, bot)
    check("setBotInfo changed the account", tu.first_name == "Helper Pro" and fu.about == "I help" and fu.bot_info.description == "Long description")
    check("setBotInfo (owner, other language)", is_true(await call(ca, "bots.setBotInfo", bot=iu(bot), lang_code="ru", name="Помощник", about="Помогаю", description="Описание")))
    r = await call(cbot, "bots.getBotInfo", lang_code="ru")
    check("per-language texts", r.name == "Помощник" and r.about == "Помогаю" and r.description == "Описание")
    check("language does not leak into the default", (await call(cbot, "bots.getBotInfo", lang_code="")).name == "Helper Pro")
    check("setBotInfo: partial update", is_true(await call(cbot, "bots.setBotInfo", lang_code="", about="Just about"))
          and (await call(cbot, "bots.getBotInfo", lang_code="")).description == "Long description")
    check("setBotInfo: about too long", err_of(await call(cbot, "bots.setBotInfo", lang_code="", about="x" * 121)) == "ABOUT_TOO_LONG")
    check("setBotInfo: description too long", err_of(await call(cbot, "bots.setBotInfo", lang_code="", description="x" * 513)) == "DESCRIPTION_TOO_LONG")
    check("setBotInfo: empty default name", err_of(await call(cbot, "bots.setBotInfo", lang_code="", name="  ")) == "FIRSTNAME_INVALID")
    check("setBotInfo: bad lang", err_of(await call(cbot, "bots.setBotInfo", lang_code="xyz", about="a")) == "LANG_CODE_INVALID")
    check("setBotInfo: not the owner", err_of(await call(cb, "bots.setBotInfo", bot=iu(bot), lang_code="", about="hack")) == "BOT_INVALID")
    check("setBotInfo: another bot", err_of(await call(cbot, "bots.setBotInfo", bot=iu(bot2), lang_code="", about="hack")) == "BOT_INVALID")
    check("setBotInfo: user without bot param", err_of(await call(ca, "bots.setBotInfo", lang_code="", about="x")) == "USER_BOT_REQUIRED")
    check("getBotInfo: not a bot", err_of(await call(ca, "bots.getBotInfo", bot=iu(bob), lang_code="")) == "BOT_INVALID")

    # ---------------------------------------------------------------- usernames
    bots.add_bot_username(bot["id"], "helper_extra")
    bots.add_bot_username(bot["id"], "helper_spare", active=False)
    fu, tu = await full(cb, bot)
    names = [(u.username, u.active, u.editable) for u in tu.usernames]
    check("user.usernames: main + collectibles (active first)", names == [("helper_bot", True, True), ("helper_extra", True, False), ("helper_spare", False, False)])
    rp = await call(cb, "contacts.resolveUsername", username="helper_extra")
    check("contacts.resolveUsername finds the bot by a collectible username", rp.peer.user_id == bot["id"])
    check("inactive username does not resolve", err_of(await call(cb, "contacts.resolveUsername", username="helper_spare")) == "USERNAME_NOT_OCCUPIED")
    check("toggleUsername: activate", is_true(await call(cbot, "bots.toggleUsername", bot=iu(bot), username="helper_spare", active=True)))
    check("toggleUsername: not modified", err_of(await call(cbot, "bots.toggleUsername", bot=iu(bot), username="helper_spare", active=True)) == "USERNAME_NOT_MODIFIED")
    check("toggleUsername: unknown", err_of(await call(cbot, "bots.toggleUsername", bot=iu(bot), username="nope_name", active=True)) == "USERNAME_INVALID")
    check("toggleUsername: main cannot be disabled", err_of(await call(cbot, "bots.toggleUsername", bot=iu(bot), username="helper_bot", active=False)) == "USERNAME_INVALID")
    check("toggleUsername: owner may toggle", is_true(await call(ca, "bots.toggleUsername", bot=iu(bot), username="helper_spare", active=False)))
    check("reorderUsernames: bad set", err_of(await call(cbot, "bots.reorderUsernames", bot=iu(bot), order=["helper_bot"])) == "USERNAME_INVALID")
    check("reorderUsernames", is_true(await call(cbot, "bots.reorderUsernames", bot=iu(bot), order=["helper_extra", "helper_bot"])))
    _, tu = await full(cb, bot)
    check("new order is visible", [u.username for u in tu.usernames if u.active] == ["helper_extra", "helper_bot"])
    check("toggleUsername: stranger", err_of(await call(cb, "bots.toggleUsername", bot=iu(bot), username="helper_extra", active=False)) == "BOT_INVALID")

    # ---------------------------------------------------------------- previews
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
    photo1 = db.add_media_file("photo", alice["id"], "image/jpeg", png, w=10, h=10)
    photo2 = db.add_media_file("photo", alice["id"], "image/jpeg", png, w=20, h=20)
    video = db.add_media_file("document", alice["id"], "video/mp4", b"\0" * 32, w=10, h=10,
                              attributes=[{"_": "documentAttributeVideo", "duration": 3.0, "w": 10, "h": 10}])
    doc = db.add_media_file("document", alice["id"], "application/pdf", b"%PDF", attributes=[])

    def mphoto(p):
        return {"_": "inputMediaPhoto", "id": {"_": "inputPhoto", "id": p["id"], "access_hash": p["access_hash"], "file_reference": b""}}

    def mdoc(d):
        return {"_": "inputMediaDocument", "id": {"_": "inputDocument", "id": d["id"], "access_hash": d["access_hash"], "file_reference": b""}}

    r = await call(cbot, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo1))
    check("addPreviewMedia (photo)", r._ == "botPreviewMedia" and r.media._ == "messageMediaPhoto")
    r = await call(ca, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mdoc(video))
    check("addPreviewMedia (video, owner)", r._ == "botPreviewMedia" and r.media._ == "messageMediaDocument" and r.media.video)
    check("addPreviewMedia: plain document rejected", err_of(await call(cbot, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mdoc(doc))) == "MEDIA_INVALID")
    check("addPreviewMedia: stranger", err_of(await call(cb, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo2))) == "BOT_INVALID")
    r = await call(cbot, "bots.addPreviewMedia", bot=iu(bot), lang_code="ru", media=mphoto(photo2))
    check("addPreviewMedia (other language)", r._ == "botPreviewMedia")
    info = await call(cbot, "bots.getPreviewInfo", bot=iu(bot), lang_code="")
    check("getPreviewInfo", info._ == "bots.previewInfo" and len(info.media) == 2 and sorted(info.lang_codes) == ["", "ru"])
    check("getPreviewInfo (ru)", len((await call(cbot, "bots.getPreviewInfo", bot=iu(bot), lang_code="ru")).media) == 1)
    r = await call(cb, "bots.getPreviewMedias", bot=iu(bot))
    check("getPreviewMedias (any user)", isinstance(r, list) and len(r) == 2 and r[0].media._ == "messageMediaPhoto")
    check("getPreviewMedias: not a bot", err_of(await call(cb, "bots.getPreviewMedias", bot=iu(alice))) == "BOT_INVALID")
    fu, _ = await full(cb, bot)
    check("botInfo.has_preview_medias", fu.bot_info.has_preview_medias)
    check("reorderPreviewMedias", is_true(await call(cbot, "bots.reorderPreviewMedias", bot=iu(bot), lang_code="", order=[mdoc(video), mphoto(photo1)])))
    r = await call(cb, "bots.getPreviewMedias", bot=iu(bot))
    check("new preview order", r[0].media._ == "messageMediaDocument" and r[1].media._ == "messageMediaPhoto")
    check("reorderPreviewMedias: incomplete order", err_of(await call(cbot, "bots.reorderPreviewMedias", bot=iu(bot), lang_code="", order=[mphoto(photo1)])) == "MEDIA_INVALID")
    r = await call(cbot, "bots.editPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo1), new_media=mphoto(photo2))
    check("editPreviewMedia", r._ == "botPreviewMedia" and r.media.photo.id == photo2["id"])
    check("editPreviewMedia: unknown old media", err_of(await call(cbot, "bots.editPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo1), new_media=mphoto(photo2))) == "MEDIA_INVALID")
    check("editPreviewMedia: bad new media", err_of(await call(cbot, "bots.editPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo2), new_media=mdoc(doc))) == "MEDIA_NEW_INVALID")
    check("deletePreviewMedia: unknown", err_of(await call(cbot, "bots.deletePreviewMedia", bot=iu(bot), lang_code="", media=[mphoto(photo1)])) == "MEDIA_INVALID")
    check("deletePreviewMedia", is_true(await call(cbot, "bots.deletePreviewMedia", bot=iu(bot), lang_code="", media=[mdoc(video)]))
          and len(await call(cb, "bots.getPreviewMedias", bot=iu(bot))) == 1)
    for i in range(11):
        p = db.add_media_file("photo", alice["id"], "image/jpeg", png + bytes([i]), w=5, h=5)
        await call(cbot, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(p))
    check("addPreviewMedia: limit of 12", err_of(await call(cbot, "bots.addPreviewMedia", bot=iu(bot), lang_code="", media=mphoto(photo1))) == "PREVIEWS_TOO_MUCH")

    # ---------------------------------------------------------------- canSendMessage / allowSendMessage
    check("canSendMessage: bots cannot call", err_of(await call(cbot, "bots.canSendMessage", bot=iu(bot))) == "USER_BOT_INVALID")
    check("canSendMessage: not a bot", err_of(await call(ca, "bots.canSendMessage", bot=iu(bob))) == "BOT_INVALID")
    check("canSendMessage: stranger -> false", is_false(await call(cc, "bots.canSendMessage", bot=iu(bot))))
    check("canSendMessage: started the bot -> true", is_true(await call(ca, "bots.canSendMessage", bot=iu(bot))))
    pushed.clear()
    seen_marks.clear()
    r = await call(cc, "bots.allowSendMessage", bot=iu(bot))
    svc = [u for u in A(r, "updates", []) if u._ == "updateNewMessage"]
    check("allowSendMessage: service message", len(svc) == 1 and svc[0].message.action._ == "messageActionBotAllowed" and svc[0].message.action.from_request)
    check("canSendMessage after allow -> true", is_true(await call(cc, "bots.canSendMessage", bot=iu(bot))))
    r = await call(cc, "bots.allowSendMessage", bot=iu(bot))
    check("allowSendMessage twice: no second service message", not [u for u in A(r, "updates", []) if u._ == "updateNewMessage"])
    db.block_user(bob["id"], bot["id"])
    check("canSendMessage: user blocked the bot -> false", is_false(await call(cb, "bots.canSendMessage", bot=iu(bot))))
    check("allowSendMessage: user blocked the bot", err_of(await call(cb, "bots.allowSendMessage", bot=iu(bot))) == "USER_IS_BLOCKED")
    db.unblock_user(bob["id"], bot["id"])
    check("allowSendMessage: bots cannot call", err_of(await call(cbot, "bots.allowSendMessage", bot=iu(bot))) == "USER_BOT_INVALID")

    # ---------------------------------------------------------------- custom requests
    bots.register_custom_method("test.sum", lambda ctx, p: {"sum": sum(p["a"]), "bot": ctx["bot"]["id"], "user": (ctx["user"] or {}).get("id")})

    async def aslow(ctx, p):
        await asyncio.sleep(0)
        return [1, 2, 3]

    bots.register_custom_method("test.async", aslow)
    r = await call(cbot, "bots.sendCustomRequest", custom_method="test.sum", params=data_json({"a": [1, 2, 3]}))
    check("sendCustomRequest runs a server method", r._ == "dataJSON" and json.loads(r.data) == {"sum": 6, "bot": bot["id"], "user": None})
    r = await call(cbot, "bots.sendCustomRequest", custom_method="test.async", params=data_json({}))
    check("sendCustomRequest: async method", json.loads(r.data) == [1, 2, 3])
    r = await call(cbot, "bots.sendCustomRequest", custom_method="velkryn.ping", params=data_json({}))
    check("built-in velkryn.ping", json.loads(r.data)["ok"] is True)
    check("sendCustomRequest: unknown method", err_of(await call(cbot, "bots.sendCustomRequest", custom_method="nope", params=data_json({}))) == "METHOD_INVALID")
    check("sendCustomRequest: bad method name", err_of(await call(cbot, "bots.sendCustomRequest", custom_method="a b", params=data_json({}))) == "METHOD_INVALID")
    check("sendCustomRequest: bad json", err_of(await call(cbot, "bots.sendCustomRequest", custom_method="test.sum", params=data_json("{not json"))) == "DATA_JSON_INVALID")
    check("sendCustomRequest: users cannot", err_of(await call(ca, "bots.sendCustomRequest", custom_method="test.sum", params=data_json({}))) == "USER_BOT_REQUIRED")
    r = await call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bot), custom_method="test.sum", params=data_json({"a": [4, 5]}))
    check("invokeWebViewCustomMethod: server method with the user in ctx", json.loads(r.data) == {"sum": 9, "bot": bot["id"], "user": alice["id"]})
    check("invokeWebViewCustomMethod: bad json", err_of(await call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bot), custom_method="x", params=data_json("nope"))) == "DATA_JSON_INVALID")
    check("invokeWebViewCustomMethod: not a bot", err_of(await call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bob), custom_method="x", params=data_json({}))) == "BOT_INVALID")
    check("invokeWebViewCustomMethod: bots cannot call", err_of(await call(cbot, "bots.invokeWebViewCustomMethod", bot=iu(bot), custom_method="x", params=data_json({}))) == "USER_BOT_INVALID")

    pushed.clear()
    seen_marks.clear()
    task = asyncio.ensure_future(call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bot), custom_method="shop.getCart", params=data_json({"cart": 7})))
    q = await wait_push(bot["id"], "updateBotWebhookJSONQuery")
    body = json.loads(q.data.data)
    check("bot gets the query as updateBotWebhookJSONQuery", body == {"method": "shop.getCart", "params": {"cart": 7}, "user_id": alice["id"]} and q.timeout >= 1)
    check("answerWebhookJSONQuery: another bot cannot answer", err_of(await call(cbot2, "bots.answerWebhookJSONQuery", query_id=q.query_id, data=data_json({}))) == "QUERY_ID_INVALID")
    check("answerWebhookJSONQuery: users cannot", err_of(await call(ca, "bots.answerWebhookJSONQuery", query_id=q.query_id, data=data_json({}))) == "USER_BOT_REQUIRED")
    check("answerWebhookJSONQuery: bad json", err_of(await call(cbot, "bots.answerWebhookJSONQuery", query_id=q.query_id, data=data_json("{"))) == "DATA_JSON_INVALID")
    check("answerWebhookJSONQuery", is_true(await call(cbot, "bots.answerWebhookJSONQuery", query_id=q.query_id, data=data_json({"items": 3}))))
    r = await asyncio.wait_for(task, 3)
    check("the web app gets the bot's answer", r._ == "dataJSON" and json.loads(r.data) == {"items": 3})
    check("answerWebhookJSONQuery: answered once only", err_of(await call(cbot, "bots.answerWebhookJSONQuery", query_id=q.query_id, data=data_json({}))) == "QUERY_ID_INVALID")
    check("answerWebhookJSONQuery: unknown id", err_of(await call(cbot, "bots.answerWebhookJSONQuery", query_id=12345, data=data_json({}))) == "QUERY_ID_INVALID")
    r = await call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bot), custom_method="shop.slow", params=data_json({}))
    check("no answer -> BOT_RESPONSE_TIMEOUT", err_of(r) == "BOT_RESPONSE_TIMEOUT")
    db.get_conn().execute("DELETE FROM sessions WHERE user_id = ?", (bot3["id"],))
    db.get_conn().commit()
    check("offline bot -> BOT_RESPONSE_TIMEOUT", err_of(await call(ca, "bots.invokeWebViewCustomMethod", bot=iu(bot3), custom_method="x", params=data_json({}))) == "BOT_RESPONSE_TIMEOUT")
    db.bind_session("6", bot3["id"])
    check("no leaked pending queries", not bots._WEBHOOK_PENDING)

    # ---------------------------------------------------------------- mini apps
    mse.register_web_app(bot["id"], "https://app.example.org/shop", "Shop")
    mse.register_web_app(bot2["id"], "https://other.example.org/app", "Other")
    db.get_conn().execute("INSERT INTO bot_app_allowed (user_id, bot_id, write_allowed, date) VALUES (?,?,?,?)", (alice["id"], bot2["id"], 0, int(time.time())))
    db.get_conn().execute("INSERT INTO bot_app_allowed (user_id, bot_id, write_allowed, date) VALUES (?,?,?,?)", (bob["id"], bot2["id"], 0, int(time.time())))
    db.get_conn().execute("INSERT INTO bot_app_allowed (user_id, bot_id, write_allowed, date) VALUES (?,?,?,?)", (bob["id"], bot["id"], 0, int(time.time())))
    db.get_conn().commit()
    r = await call(cc, "bots.getPopularAppBots", offset="", limit=10)
    check("getPopularAppBots: ranked by users", r._ == "bots.popularAppBots" and [u.id for u in r.users] == [bot2["id"], bot["id"]] and A(r, "next_offset") is None)
    r = await call(cc, "bots.getPopularAppBots", offset="", limit=1)
    check("getPopularAppBots: paging", [u.id for u in r.users] == [bot2["id"]] and r.next_offset == "1")
    r = await call(cc, "bots.getPopularAppBots", offset=r.next_offset, limit=1)
    check("getPopularAppBots: second page", [u.id for u in r.users] == [bot["id"]] and A(r, "next_offset") is None)
    check("getPopularAppBots: bad offset", err_of(await call(cc, "bots.getPopularAppBots", offset="abc", limit=1)) == "OFFSET_INVALID")
    _, tu = await full(cc, bot)
    check("user.bot_has_main_app", tu.bot_has_main_app)
    check("checkDownloadFileParams: app host", is_true(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot), file_name="a.pdf", url="https://app.example.org/files/a.pdf")))
    check("checkDownloadFileParams: subdomain", is_true(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot), file_name="a.pdf", url="https://cdn.app.example.org/a.pdf")))
    check("checkDownloadFileParams: foreign host", is_false(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot), file_name="a.pdf", url="https://evil.example.net/a.pdf")))
    check("checkDownloadFileParams: http", is_false(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot), file_name="a.pdf", url="http://app.example.org/a.pdf")))
    check("checkDownloadFileParams: path in the file name", is_false(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot), file_name="../a.pdf", url="https://app.example.org/a.pdf")))
    check("checkDownloadFileParams: bot without apps", is_false(await call(ca, "bots.checkDownloadFileParams", bot=iu(bot3), file_name="a.pdf", url="https://app.example.org/a.pdf")))
    check("checkDownloadFileParams: not a bot", err_of(await call(ca, "bots.checkDownloadFileParams", bot=iu(bob), file_name="a", url="https://x.example")) == "BOT_INVALID")

    # ---------------------------------------------------------------- emoji status
    es = {"_": "emojiStatus", "document_id": 5368324170671202286}
    check("updateUserEmojiStatus: no permission", err_of(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status=es)) == "USER_PERMISSION_DENIED")
    check("updateUserEmojiStatus: users cannot", err_of(await call(ca, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status=es)) == "USER_BOT_REQUIRED")
    check("toggleUserEmojiStatusPermission: bots cannot", err_of(await call(cbot, "bots.toggleUserEmojiStatusPermission", bot=iu(bot), enabled=True)) == "USER_BOT_INVALID")
    check("toggleUserEmojiStatusPermission: not a bot", err_of(await call(ca, "bots.toggleUserEmojiStatusPermission", bot=iu(bob), enabled=True)) == "BOT_INVALID")
    check("toggleUserEmojiStatusPermission: allow", is_true(await call(ca, "bots.toggleUserEmojiStatusPermission", bot=iu(bot), enabled=True)))
    fu, _ = await full(ca, bot)
    check("userFull.bot_can_manage_emoji_status", fu.bot_can_manage_emoji_status)
    fu_b, _ = await full(cb, bot)
    check("... only for the user who allowed it", not A(fu_b, "bot_can_manage_emoji_status", False))
    pushed.clear()
    seen_marks.clear()
    check("updateUserEmojiStatus", is_true(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status=es)))
    _, tu = await full(cb, alice)
    check("emoji status is set on the user", tu.emoji_status._ == "emojiStatus" and tu.emoji_status.document_id == es["document_id"])
    up = await wait_push(alice["id"], "updateUserEmojiStatus")
    check("updateUserEmojiStatus pushed", up.user_id == alice["id"] and up.emoji_status._ == "emojiStatus")
    check("updateUserEmojiStatus: past 'until'", err_of(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status={"_": "emojiStatus", "document_id": 1, "until": 10})) == "EMOJI_STATUS_INVALID")
    check("updateUserEmojiStatus: collectible rejected", err_of(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status={"_": "emojiStatusCollectible", "collectible_id": 1, "document_id": 1, "title": "t", "slug": "s", "pattern_document_id": 1, "center_color": 0, "edge_color": 0, "pattern_color": 0, "text_color": 0})) == "EMOJI_STATUS_INVALID")
    check("updateUserEmojiStatus: clear", is_true(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status={"_": "emojiStatusEmpty"}))
          and A((await full(cb, alice))[1], "emoji_status") is None)
    check("updateUserEmojiStatus: unknown user", err_of(await call(cbot, "bots.updateUserEmojiStatus", user_id={"_": "inputUser", "user_id": 999999, "access_hash": 1}, emoji_status=es)) == "USER_ID_INVALID")
    check("toggleUserEmojiStatusPermission: revoke", is_true(await call(ca, "bots.toggleUserEmojiStatusPermission", bot=iu(bot), enabled=False))
          and err_of(await call(cbot, "bots.updateUserEmojiStatus", user_id=iu(alice), emoji_status=es)) == "USER_PERMISSION_DENIED")

    # ---------------------------------------------------------------- admined bots / star ref / verification / recommendations
    r = await call(ca, "bots.getAdminedBots")
    check("getAdminedBots", isinstance(r, list) and [u.id for u in r] == [bot["id"]] and r[0].bot)
    check("getAdminedBots: none for others", await call(cb, "bots.getAdminedBots") == [])
    check("getAdminedBots: bots cannot call", err_of(await call(cbot, "bots.getAdminedBots")) == "USER_BOT_INVALID")
    bots.set_bot_owner(bot2["id"], alice["id"])
    check("set_bot_owner is visible in getAdminedBots", [u.id for u in await call(ca, "bots.getAdminedBots")] == [bot["id"], bot2["id"]])

    check("updateStarRefProgram: bad permille", err_of(await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=901)) == "STARREF_PERMILLE_INVALID")
    check("updateStarRefProgram: bad duration", err_of(await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=100, duration_months=37)) == "STARREF_EXPIRE_INVALID")
    check("updateStarRefProgram: stranger", err_of(await call(cb, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=100)) == "BOT_INVALID")
    r = await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=150, duration_months=12)
    check("updateStarRefProgram: start", r._ == "starRefProgram" and r.bot_id == bot["id"] and r.commission_permille == 150 and r.duration_months == 12 and A(r, "end_date") is None)
    fu, _ = await full(cb, bot)
    check("userFull.starref_program", fu.starref_program.commission_permille == 150)
    r = await call(cbot, "bots.updateStarRefProgram", bot={"_": "inputUserSelf"}, commission_permille=200)
    check("updateStarRefProgram: update (bot itself)", r.commission_permille == 200 and A(r, "duration_months") is None)
    r = await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=0)
    check("updateStarRefProgram: end -> awaiting", r.end_date > time.time() + 23 * 3600)
    check("updateStarRefProgram: awaiting end", err_of(await call(ca, "bots.updateStarRefProgram", bot=iu(bot), commission_permille=100)) == "STARREF_AWAITING_END")
    check("updateStarRefProgram: no program, 0 -> empty", (await call(cbot2, "bots.updateStarRefProgram", bot=iu(bot2), commission_permille=0)).commission_permille == 0)

    check("setCustomVerification: not a verifier", err_of(await call(cbot, "bots.setCustomVerification", enabled=True, peer=ip(bob))) == "USER_PERMISSION_DENIED")
    bots.set_bot_verifier(bot["id"], 5222444124698853913, "Helper Inc", can_modify_custom_description=False, custom_description="Verified by Helper")
    check("setBotInfo exposes verifier settings", (await full(cb, bot))[0].bot_info.verifier_settings.company == "Helper Inc")
    check("setCustomVerification: user", is_true(await call(cbot, "bots.setCustomVerification", enabled=True, peer=ip(bob))))
    fu, tu = await full(ca, bob)
    check("userFull.bot_verification + user.bot_verification_icon", fu.bot_verification.bot_id == bot["id"] and fu.bot_verification.icon == 5222444124698853913
          and fu.bot_verification.description == "Verified by Helper" and tu.bot_verification_icon == 5222444124698853913)
    check("setCustomVerification: custom description not allowed", err_of(await call(cbot, "bots.setCustomVerification", enabled=True, peer=ip(bob), custom_description="mine")) == "USER_PERMISSION_DENIED")
    bots.set_bot_verifier(bot["id"], 5222444124698853913, "Helper Inc", can_modify_custom_description=True)
    check("setCustomVerification: custom description too long", err_of(await call(cbot, "bots.setCustomVerification", enabled=True, peer=ip(bob), custom_description="x" * 71)) == "DESCRIPTION_TOO_LONG")
    check("setCustomVerification: custom description", is_true(await call(ca, "bots.setCustomVerification", bot=iu(bot), enabled=True, peer=ip(bob), custom_description="Real person"))
          and (await full(ca, bob))[0].bot_verification.description == "Real person")
    ch = (await call(ca, "channels.createChannel", broadcast=True, title="News", about="")).chats[0]
    cip = {"_": "inputPeerChannel", "channel_id": ch.id, "access_hash": _AH.channel(ch.id, bot["id"])}
    # a bot may only verify peers it can see: a private channel it is not in is not visible, so make it public
    db.get_conn().execute("UPDATE chats SET username = ? WHERE id = ?", (f"pubtest{ch.id}", ch.id)); db.get_conn().commit()
    check("setCustomVerification: channel", is_true(await call(cbot, "bots.setCustomVerification", enabled=True, peer=cip)))
    cf = (await call(ca, "channels.getFullChannel", channel={"_": "inputChannel", "channel_id": ch.id, "access_hash": ch.access_hash}))
    check("channelFull.bot_verification + channel.bot_verification_icon", cf.full_chat.bot_verification.bot_id == bot["id"] and cf.chats[0].bot_verification_icon == 5222444124698853913)
    check("setCustomVerification: bad peer", err_of(await call(cbot, "bots.setCustomVerification", enabled=True, peer={"_": "inputPeerChat", "chat_id": 987654})) == "PEER_ID_INVALID")
    check("setCustomVerification: remove", is_true(await call(cbot, "bots.setCustomVerification", peer=ip(bob)))
          and A((await full(ca, bob))[0], "bot_verification") is None)

    # recommendations: users who talk to bot also talk to bot2
    for u, c in ((alice, ca), (bob, cb), (carol, cc)):
        await call(c, "messages.sendMessage", peer=ip(bot), message="x", random_id=next(rnd))
    for u, c in ((alice, ca), (bob, cb)):
        await call(c, "messages.sendMessage", peer=ip(bot2), message="x", random_id=next(rnd))
    await call(cc, "messages.sendMessage", peer=ip(bot3), message="x", random_id=next(rnd))
    r = await call(ca, "bots.getBotRecommendations", bot=iu(bot))
    check("getBotRecommendations: ranked by shared users", r._ == "users.users" and [u.id for u in r.users] == [bot2["id"], bot3["id"]])
    check("getBotRecommendations: not a bot", err_of(await call(ca, "bots.getBotRecommendations", bot=iu(bob))) == "BOT_INVALID")
    r = await call(ca, "bots.getBotRecommendations", bot=iu(bot3))
    check("getBotRecommendations: symmetric (bot3's only fan also uses bot)", [u.id for u in r.users] == [bot["id"]])

    # ---------------------------------------------------------------- unauthenticated
    anon = FakeClient(pilt, "nobody")
    probes = {
        "bots.getAdminedBots": {}, "bots.canSendMessage": {"bot": iu(bot)}, "bots.getPopularAppBots": {"offset": "", "limit": 1},
        "bots.setBotCommands": {"scope": scope("Default"), "lang_code": "", "commands": []},
        "bots.getBotInfo": {"lang_code": ""}, "bots.sendCustomRequest": {"custom_method": "x", "params": data_json({})},
        "bots.getPreviewMedias": {"bot": iu(bot)}, "bots.getBotRecommendations": {"bot": iu(bot)},
    }
    codes = {n: getattr(await call(anon, n, **f), "error_code", None) for n, f in probes.items()}
    check("unauthenticated clients get 401", all(c == 401 for c in codes.values()))

    print(f"\n{sum(ok)}/{len(ok)} checks passed")
    if not all(ok):
        sys.exit(1)


asyncio.run(run())
