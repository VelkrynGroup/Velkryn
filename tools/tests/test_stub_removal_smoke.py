"""Smoke test for handlers that used to be stubs:  DISABLE_HR=1 python3 tools/tests/test_stub_removal_smoke.py

setTyping, updateStatus, uploadEncryptedFile, getSplitRanges, getSearchResultsPositions, getSuggestedDialogFilters,
stories.report, help.getRecentMeUrls, payments.getStarsGiveawayOptions, messages.getEmojiKeywordsLanguages,
help.getNearestDc, account.getDefaultEmojiStatuses."""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile, time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_GEO_NETS"] = "203.0.113.0/24=DE,10.0.0.0/8=RU"
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_stub_removal_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.db.contacts_db as kdb
import velkryn.methods.db.sticker_db as sdb
from velkryn.tl import TL
from velkryn.tl.generated import NAME_MAP
from velkryn.tl.types import FlagsOf


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf): o.setdefault(t.param, 0)
        for v in o.values(): fill(v)
    elif isinstance(o, list):
        for v in o: fill(v)
    return o


class Conn:
    def __init__(self, server, key, ip="127.0.0.1"):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = (ip, 1234)
        self.got = []
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): self.got.append(payload)
    def inner(self, kind):
        return [p.update for p in self.got if getattr(p, "_", "") == "updateShort" and p.update._ == kind]


class Msg:
    def __init__(self, obj): self.obj, self.message_id, self.seq_no = obj, 1, 0


async def run():
    await m.main()
    pilt = captured["pilt"]
    ok = []
    def check(label, cond):
        ok.append(bool(cond)); print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
    async def call(c, name, **f):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **f}, c)))))
        res = None
        for h in pilt.handlers[name]:          # same chain walk as Client.propagate: first non-None answer wins
            res = await h(c, Msg(req), 1)
            if res is not None: break
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, (bool, list)): TL.encode(res)
        return list(res.data) if getattr(res, "_", "") == "vector" else res
    def err_of(r): return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    def T(r): return r is True or getattr(r, "_", "") == "boolTrue"

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    carol = db.create_user(phone="+10000000003", first_name="Carol", last_name="")
    db.update_user_username(bob["id"], "bob_user") if hasattr(db, "update_user_username") else None
    for i, u in ((1, alice), (2, bob), (3, carol)): db.bind_session(str(i), u["id"])
    ca, cb, cc = Conn(pilt, 1), Conn(pilt, 2, "203.0.113.5"), Conn(pilt, 3, "10.1.2.3")
    for c in (ca, cb, cc): pilt.clients.setdefault(str(c.auth_data.auth_key_id), set()).add(c)
    peer_of = lambda u: {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}
    typing = {"_": "sendMessageTypingAction"}

    # ---- messages.setTyping
    r = await call(ca, "messages.setTyping", peer=peer_of(bob), action=typing)
    check("setTyping DM: true", T(r))
    up = cb.inner("updateUserTyping")
    check("setTyping DM: bob gets updateUserTyping from alice", len(up) == 1 and up[0].user_id == alice["id"]
          and up[0].action._ == "sendMessageTypingAction")
    check("setTyping DM: sender gets nothing", not ca.got)
    cb.got.clear()
    check("setTyping to self: no push", T(await call(ca, "messages.setTyping", peer={"_": "inputPeerSelf"}, action=typing)) and not ca.got)
    chat = db.create_chat(alice["id"], "grp", [bob["id"], carol["id"]])
    cpeer = {"_": "inputPeerChat", "chat_id": chat["id"]}
    check("setTyping group: true", T(await call(ca, "messages.setTyping", peer=cpeer, action={"_": "sendMessageRecordAudioAction"})))
    check("setTyping group: bob and carol get updateChatUserTyping",
          len(cb.inner("updateChatUserTyping")) == 1 and len(cc.inner("updateChatUserTyping")) == 1
          and cb.inner("updateChatUserTyping")[0].from_id.user_id == alice["id"] and not ca.got)
    cb.got.clear(); cc.got.clear()
    dave = db.create_user(phone="+10000000004", first_name="Dave", last_name="")
    db.bind_session("4", dave["id"])
    check("setTyping group: non-member -> PEER_ID_INVALID",
          err_of(await call(Conn(pilt, 4), "messages.setTyping", peer=cpeer, action=typing)) == "PEER_ID_INVALID")
    db.block_user(bob["id"], alice["id"])
    check("setTyping DM: blocked -> USER_IS_BLOCKED", err_of(await call(ca, "messages.setTyping", peer=peer_of(bob), action=typing)) == "USER_IS_BLOCKED")
    check("setTyping unauthorized -> 401", err_of(await call(Conn(pilt, 99), "messages.setTyping", peer=peer_of(bob), action=typing)) == "AUTH_KEY_UNREGISTERED")

    # ---- account.updateStatus
    import velkryn.methods.contacts.contacts as cts
    db.send_message(alice["id"], carol["id"], "hi carol")        # alice and carol know each other
    st = cts.user_status_dict(alice, carol["id"])
    check("status before: online (connected)", st["_"] == "userStatusOnline")
    check("updateStatus(offline=true): true", T(await call(ca, "account.updateStatus", offline=True)))
    st = cts.user_status_dict(alice, carol["id"])
    check("status after offline=true: userStatusOffline", st["_"] == "userStatusOffline" and st["was_online"] > 0)
    pu = cc.inner("updateUserStatus")
    check("carol is pushed updateUserStatus(offline)", len(pu) == 1 and pu[0].user_id == alice["id"] and pu[0].status._ == "userStatusOffline")
    cts.touch(alice["id"]); cts._seen_throttle.clear(); cts.touch(alice["id"])
    check("activity while offline keeps 'last seen' frozen", cts.user_status_dict(alice, carol["id"])["_"] == "userStatusOffline")
    cc.got.clear()
    check("updateStatus(offline=false): true", T(await call(ca, "account.updateStatus", offline=False)))
    check("status after offline=false: online again", cts.user_status_dict(alice, carol["id"])["_"] == "userStatusOnline"
          and cc.inner("updateUserStatus") and cc.inner("updateUserStatus")[0].status._ == "userStatusOnline")

    # ---- messages.uploadEncryptedFile
    import velkryn.methods.messages.secret_chats as sc
    conn = db.get_conn()
    conn.execute("INSERT INTO encrypted_chats (id, access_hash, admin_id, participant_id, random_id, g_a, g_b, key_fingerprint, state, date) "
                 "VALUES (77, 555, ?, ?, 1, x'01', x'02', 9, 'active', ?)", (alice["id"], carol["id"], int(time.time())))
    conn.execute("INSERT INTO file_parts (file_id, part, data) VALUES (4242, 0, ?)", (b"E" * 100,))
    conn.commit()
    encpeer = {"_": "inputEncryptedChat", "chat_id": 77, "access_hash": 555}
    f = await call(ca, "messages.uploadEncryptedFile", peer=encpeer,
                   file={"_": "inputEncryptedFileUploaded", "id": 4242, "parts": 1, "md5_checksum": "", "key_fingerprint": 9})
    check("uploadEncryptedFile: encryptedFile with size/fingerprint", f._ == "encryptedFile" and f.size == 100 and f.key_fingerprint == 9)
    f2 = await call(ca, "messages.sendEncryptedFile", peer=encpeer, random_id=5, data=b"x" * 16,
                    file={"_": "inputEncryptedFile", "id": f.id, "access_hash": f.access_hash})
    check("the uploaded file can be sent by id afterwards", f2._ == "messages.sentEncryptedFile" and f2.file.id == f.id)
    check("uploadEncryptedFile: wrong chat hash -> CHAT_ID_INVALID",
          err_of(await call(ca, "messages.uploadEncryptedFile", peer={**encpeer, "access_hash": 1}, file={"_": "inputEncryptedFileEmpty"})) == "CHAT_ID_INVALID")

    # ---- search positions / split ranges
    ids = [db.send_message(alice["id"], bob["id"], f"needle {i}")["id"] for i in range(5)]
    ids_other = db.send_message(alice["id"], bob["id"], "other")["id"]
    ps = await call(ca, "messages.getSearchResultsPositions", peer=peer_of(bob), filter={"_": "inputMessagesFilterEmpty"}, offset_id=0, limit=100)
    check("positions: count + newest-first offsets", ps.count == 6 and [p.offset for p in ps.positions] == list(range(6))
          and ps.positions[0].msg_id == ids_other and ps.positions[-1].msg_id == ids[0])
    ps2 = await call(ca, "messages.getSearchResultsPositions", peer=peer_of(bob), filter={"_": "inputMessagesFilterEmpty"}, offset_id=ids[2], limit=2)
    check("positions: offset_id/limit window", [p.msg_id for p in ps2.positions] == [ids[1], ids[0]] and ps2.count == 6)
    ps3 = await call(ca, "messages.getSearchResultsPositions", peer=peer_of(bob), filter={"_": "inputMessagesFilterPhotos"}, offset_id=0, limit=10)
    check("positions: filter without matches -> empty", ps3.count == 0 and not ps3.positions)
    sr = await call(ca, "messages.getSplitRanges")
    mine = [r[0] for r in conn.execute("SELECT id FROM messages WHERE from_user_id=? OR to_user_id=? OR to_chat_id IN "
                                       "(SELECT chat_id FROM chat_participants WHERE user_id=?) ORDER BY id", (alice["id"],) * 3)]
    check("splitRanges: one range covering every visible message", len(sr) == 1 and sr[0].min_id == mine[0] and sr[0].max_id == mine[-1])
    check("splitRanges: nothing for an account without messages", await call(Conn(pilt, 4), "messages.getSplitRanges") == [])

    # ---- dialog filter suggestions
    sg = await call(ca, "messages.getSuggestedDialogFilters")
    titles = [s.filter.title.text for s in sg]
    check("suggested filters: presets offered", "Unread" in titles and "Groups" in titles and all(s.description for s in sg))
    await call(ca, "messages.updateDialogFilter", id=2, filter={"_": "dialogFilter", "id": 2, "groups": True,
               "title": {"_": "textWithEntities", "text": "G", "entities": []}, "pinned_peers": [], "include_peers": [], "exclude_peers": []})
    sg2 = await call(ca, "messages.getSuggestedDialogFilters")
    check("suggested filters: an existing equivalent folder is not suggested again",
          "Groups" not in [s.filter.title.text for s in sg2] and "Unread" in [s.filter.title.text for s in sg2])

    # ---- stories.report
    media_id = 1
    story = db.create_story(alice["id"], media_id, "cap", None, "everyone", None, False, False, 86400)
    rep = await call(cb, "stories.report", peer=peer_of(alice), id=[story["story_id"]], option=b"", message="")
    check("stories.report: no option -> choose-option list", rep._ == "reportResultChooseOption" and len(rep.options) >= 5)
    rep = await call(cb, "stories.report", peer=peer_of(alice), id=[story["story_id"]], option=b"other", message="")
    check("stories.report: 'other' needs a comment", rep._ == "reportResultAddComment")
    rep = await call(cb, "stories.report", peer=peer_of(alice), id=[story["story_id"]], option=b"spam", message="")
    n = conn.execute("SELECT COUNT(*) FROM story_reports WHERE user_id=? AND peer_id=?", (bob["id"], alice["id"])).fetchone()[0]
    check("stories.report: reported + stored", rep._ == "reportResultReported" and n == 1)
    check("stories.report: bad option", err_of(await call(cb, "stories.report", peer=peer_of(alice), id=[story["story_id"]], option=b"zzz", message="")) == "OPTION_INVALID")
    check("stories.report: unknown story", err_of(await call(cb, "stories.report", peer=peer_of(alice), id=[999], option=b"spam", message="")) == "STORY_ID_INVALID")
    check("stories.report: own story", err_of(await call(ca, "stories.report", peer={"_": "inputPeerSelf"}, id=[story["story_id"]], option=b"spam", message="")) == "PEER_ID_INVALID")

    # ---- help.getRecentMeUrls
    conn.execute("UPDATE users SET username='bob_user' WHERE id=?", (bob["id"],)); conn.commit()
    db.send_message(carol["id"], alice["id"], "see https://t.me/bob_user and t.me/joinchat/AAAA and t.me/nobody_here")
    ru = await call(ca, "help.getRecentMeUrls", referer="t.me/bob_user")
    kinds = [u._ for u in ru.urls]
    check("recentMeUrls: known user resolved, referer first, no duplicates",
          ru.urls[0]._ == "recentMeUrlUser" and ru.urls[0].user_id == bob["id"] and kinds.count("recentMeUrlUser") == 1
          and "recentMeUrlUnknown" in kinds and any(u.id == bob["id"] for u in ru.users))
    check("recentMeUrls: invite links are not treated as usernames", not any("joinchat" in u.url for u in ru.urls))

    # ---- payments.getStarsGiveawayOptions
    go = await call(ca, "payments.getStarsGiveawayOptions")
    check("giveaway options: tiers with winners", len(go) == 4 and go[0].stars == 1000 and go[0].winners
          and all(w.per_user_stars * w.users <= o.stars for o in go for w in o.winners) and sum(1 for o in go if o.default) == 1)

    # ---- emoji keyword languages
    check("emojiKeywordsLanguages: empty while no keywords", await call(ca, "messages.getEmojiKeywordsLanguages", lang_codes=["en", "ru"]) == [])
    conn.execute("INSERT INTO sticker_sets (id, access_hash, short_name, title, kind, date) VALUES (1, 1, 'pack', 'Pack', 'stickers', 0)")
    conn.execute("INSERT INTO sticker_set_items (set_id, document_id, position, emoji, keywords) VALUES (1, 10, 0, '\U0001F600', 'smile,happy')")
    conn.execute("INSERT INTO sticker_sets (id, access_hash, short_name, title, kind, date) VALUES (2, 2, 'emo', 'Emo', 'emojis', 0)")
    conn.execute("INSERT INTO sticker_set_items (set_id, document_id, position, emoji) VALUES (2, 501, 0, 'A'), (2, 502, 1, 'B')")
    conn.commit()
    el = await call(ca, "messages.getEmojiKeywordsLanguages", lang_codes=["en", "ru", "en"])
    check("emojiKeywordsLanguages: requested languages answered once", [x.lang_code for x in el] == ["en", "ru"])

    # ---- help.getNearestDc
    check("nearestDc: default country", (await call(ca, "help.getNearestDc")).country == "US")
    check("nearestDc: by client network (DE, RU)", (await call(cb, "help.getNearestDc")).country == "DE" and (await call(cc, "help.getNearestDc")).country == "RU")

    # ---- account.getDefaultEmojiStatuses
    ds = await call(ca, "account.getDefaultEmojiStatuses", hash=0)
    check("defaultEmojiStatuses: custom emoji of installed emoji sets", ds._ == "account.emojiStatuses" and [s.document_id for s in ds.statuses] == [501, 502])
    nm = await call(ca, "account.getDefaultEmojiStatuses", hash=ds.hash)
    check("defaultEmojiStatuses: hash match -> NotModified", nm._ == "account.emojiStatusesNotModified")

    print(f"\n{sum(ok)}/{len(ok)} passed")
    return all(ok)


sys.exit(0 if asyncio.run(run()) else 1)
