"""Smoke test: chatlists.*, stats.*, smsjobs.*, premium.*, folders.*, fragment.*

Covers every method of those namespaces (+ messages.updateDialogFilter /
getDialogFilters / updateDialogFiltersOrder). Every response is TL-encoded.

Run with:  DISABLE_HR=1 python3 tools/test_chatlists_stats_smoke.py
"""
from ah_shim import fix as _ah_fix
import asyncio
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

import velkryn.db as db
def _pub(ic):
    """Joining by id+access_hash alone is no longer allowed for private channels: make it public for the test."""
    cid = ic["channel_id"] if isinstance(ic, dict) else ic.channel_id
    db.get_conn().execute("UPDATE chats SET username = COALESCE(username, ?) WHERE id = ?", (f"pubtest{cid}", cid))
    db.get_conn().commit()

db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_chatlists_stats_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()

import velkryn.server as server_mod

captured = {}


async def fake_serve(self):
    captured["pilt"] = self


server_mod.Server.serve = fake_serve

import velkryn.__main__ as m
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
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    ok = []

    def check(label, cond):
        ok.append(bool(cond))
        print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

    alice = db.create_user(phone="+10000000001", first_name="Alice", last_name="")
    bob = db.create_user(phone="+10000000002", first_name="Bob", last_name="")
    for i, u in enumerate((alice, bob), 1):
        db.bind_session(str(i), u["id"])
    ca, cb = (FakeClient(pilt, i) for i in (1, 2))

    async def call(c, name, **fields):
        req = TL.decode(BytesIO(TL.encode(fill(_ah_fix({"_": name, **fields}, c)))))
        res = await pilt.handlers[name][0](c, Msg(req), 1)
        res = TL.from_dict(res) if isinstance(res, dict) else res
        if res is not None and not isinstance(res, bool):
            TL.encode(res)
        return res

    def err_of(r):
        return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None

    def is_true(r):
        return r is True or getattr(r, "_", "") == "boolTrue"

    def ichan(chat):
        return {"_": "inputChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    def ipeer(chat):
        return {"_": "inputPeerChannel", "channel_id": chat["id"], "access_hash": chat["access_hash"]}

    async def new_channel(c, title, megagroup):
        r = await call(c, "channels.createChannel", title=title, about="", megagroup=megagroup, broadcast=not megagroup)
        return db.get_chat(r.chats[0].id)

    ch1 = await new_channel(ca, "One", False)
    ch2 = await new_channel(ca, "Two", False)
    ch3 = await new_channel(ca, "Three", False)
    mg = await new_channel(ca, "Group", True)
    cl = {"_": "inputChatlistDialogFilter", "filter_id": 2}
    title = {"_": "textWithEntities", "text": "Shared", "entities": []}

    # ---- dialog filters -----------------------------------------------------
    r = await call(ca, "messages.updateDialogFilter", id=2, filter={
        "_": "dialogFilterChatlist", "id": 2, "title": title, "pinned_peers": [], "include_peers": [ipeer(ch1)]})
    check("updateDialogFilter ok", is_true(r))
    r = await call(ca, "messages.getDialogFilters")
    check("getDialogFilters: default + chatlist", len(r.filters) == 2 and r.filters[1]._ == "dialogFilterChatlist")
    check("updateDialogFilter empty title", err_of(await call(ca, "messages.updateDialogFilter", id=3, filter={
        "_": "dialogFilter", "id": 3, "title": {"_": "textWithEntities", "text": " ", "entities": []},
        "pinned_peers": [], "include_peers": [], "exclude_peers": []})) == "FILTER_TITLE_EMPTY")
    await call(ca, "messages.updateDialogFilter", id=3, filter={
        "_": "dialogFilter", "id": 3, "title": title, "pinned_peers": [], "include_peers": [], "exclude_peers": [],
        "contacts": True})
    r = await call(ca, "messages.updateDialogFiltersOrder", order=[3, 2])
    check("updateDialogFiltersOrder", is_true(r) and [f["id"] for f in __import__("velkryn.methods.chatlists.chatlists", fromlist=["x"]).list_filters(alice["id"])] == [3, 2])
    await call(ca, "messages.updateDialogFiltersOrder", order=[2, 3])
    check("plain filter can't be exported", err_of(await call(ca, "chatlists.getExportedInvites", chatlist={"_": "inputChatlistDialogFilter", "filter_id": 3})) == "FILTER_NOT_SUPPORTED")
    check("unknown filter id", err_of(await call(ca, "chatlists.getExportedInvites", chatlist={"_": "inputChatlistDialogFilter", "filter_id": 99})) == "FILTER_ID_INVALID")

    # ---- chatlists ------------------------------------------------------------
    check("export: empty peers", err_of(await call(ca, "chatlists.exportChatlistInvite", chatlist=cl, title="x", peers=[])) == "PEERS_LIST_EMPTY")
    r = await call(ca, "chatlists.exportChatlistInvite", chatlist=cl, title="Invite", peers=[ipeer(ch1)])
    slug = r.invite.url.rsplit("/", 1)[1]
    check("exportChatlistInvite", r.invite.title == "Invite" and len(r.invite.peers) == 1 and r.filter.has_my_invites)
    r = await call(ca, "chatlists.getExportedInvites", chatlist=cl)
    check("getExportedInvites", len(r.invites) == 1 and len(r.chats) == 1)
    r = await call(ca, "chatlists.editExportedInvite", chatlist=cl, slug=slug, title="Renamed", peers=[ipeer(ch1), ipeer(ch2)])
    check("editExportedInvite", r.title == "Renamed" and len(r.peers) == 2)
    check("edit unknown slug", err_of(await call(ca, "chatlists.editExportedInvite", chatlist=cl, slug="nope", title="x")) == "INVITE_SLUG_EXPIRED")

    r = await call(cb, "chatlists.checkChatlistInvite", slug=slug)
    check("checkChatlistInvite (new)", r._ == "chatlists.chatlistInvite" and r.title.text == "Renamed" and len(r.peers) == 2)
    check("check bad slug", err_of(await call(cb, "chatlists.checkChatlistInvite", slug="nope")) == "INVITE_SLUG_EXPIRED")
    check("join: empty", err_of(await call(cb, "chatlists.joinChatlistInvite", slug=slug, peers=[])) == "PEERS_LIST_EMPTY")
    check("join: owner", err_of(await call(ca, "chatlists.joinChatlistInvite", slug=slug, peers=[ipeer(ch1)])) == "USER_ALREADY_PARTICIPANT")
    r = await call(cb, "chatlists.joinChatlistInvite", slug=slug, peers=[ipeer(ch1), ipeer(ch2)])
    check("joinChatlistInvite", any(u._ == "updateDialogFilter" and u.filter._ == "dialogFilterChatlist" for u in r.updates)
          and db.is_chat_member(ch1["id"], bob["id"]) and db.is_chat_member(ch2["id"], bob["id"]))
    bob_fid = [u for u in r.updates if u._ == "updateDialogFilter"][0].id
    bcl = {"_": "inputChatlistDialogFilter", "filter_id": bob_fid}
    r = await call(cb, "chatlists.checkChatlistInvite", slug=slug)
    check("checkChatlistInvite (already)", r._ == "chatlists.chatlistInviteAlready" and r.filter_id == bob_fid and not r.missing_peers and len(r.already_peers) == 2)

    await call(ca, "chatlists.editExportedInvite", chatlist=cl, slug=slug, peers=[ipeer(ch1), ipeer(ch2), ipeer(ch3)])
    r = await call(cb, "chatlists.getChatlistUpdates", chatlist=bcl)
    check("getChatlistUpdates: 1 new", len(r.missing_peers) == 1 and r.missing_peers[0].channel_id == ch3["id"])
    r = await call(cb, "chatlists.hideChatlistUpdates", chatlist=bcl)
    r2 = await call(cb, "chatlists.getChatlistUpdates", chatlist=bcl)
    check("hideChatlistUpdates", is_true(r) and not r2.missing_peers)
    await call(ca, "chatlists.editExportedInvite", chatlist=cl, slug=slug, peers=[ipeer(ch1), ipeer(ch2)])
    # new chat added later -> join via updates
    ch4 = await new_channel(ca, "Four", False)
    await call(ca, "chatlists.editExportedInvite", chatlist=cl, slug=slug, peers=[ipeer(ch1), ipeer(ch2), ipeer(ch4)])
    r = await call(cb, "chatlists.getChatlistUpdates", chatlist=bcl)
    check("new update appears", len(r.missing_peers) == 1)
    check("joinChatlistUpdates bad peer", err_of(await call(cb, "chatlists.joinChatlistUpdates", chatlist=bcl, peers=[ipeer(ch3)])) == "PEER_ID_INVALID")
    r = await call(cb, "chatlists.joinChatlistUpdates", chatlist=bcl, peers=[ipeer(ch4)])
    check("joinChatlistUpdates", db.is_chat_member(ch4["id"], bob["id"]) and any(u._ == "updateDialogFilter" for u in r.updates))
    r = await call(cb, "chatlists.getLeaveChatlistSuggestions", chatlist=bcl)
    ids = sorted(p.channel_id for p in r.data)
    check("getLeaveChatlistSuggestions", ids == sorted([ch1["id"], ch2["id"], ch4["id"]]))
    r = await call(cb, "chatlists.leaveChatlist", chatlist=bcl, peers=[ipeer(ch2)])
    check("leaveChatlist", not db.is_chat_member(ch2["id"], bob["id"]) and db.is_chat_member(ch1["id"], bob["id"])
          and any(u._ == "updateDialogFilter" and getattr(u, "filter", None) is None for u in r.updates)
          and err_of(await call(cb, "chatlists.getChatlistUpdates", chatlist=bcl)) == "FILTER_ID_INVALID")
    r = await call(ca, "chatlists.deleteExportedInvite", chatlist=cl, slug=slug)
    check("deleteExportedInvite", is_true(r) and not (await call(ca, "chatlists.getExportedInvites", chatlist=cl)).invites)
    check("delete again", err_of(await call(ca, "chatlists.deleteExportedInvite", chatlist=cl, slug=slug)) == "INVITE_SLUG_EXPIRED")

    # ---- folders ---------------------------------------------------------------
    r = await call(ca, "folders.editPeerFolders", folder_peers=[{"_": "inputFolderPeer", "peer": ipeer(ch1), "folder_id": 1}])
    import velkryn.methods.chatlists.chatlists as cl_mod
    check("editPeerFolders archive", any(u._ == "updateFolderPeers" for u in r.updates) and cl_mod.get_peer_folder(alice["id"], "chat", ch1["id"]) == 1)
    await call(ca, "folders.editPeerFolders", folder_peers=[{"_": "inputFolderPeer", "peer": ipeer(ch1), "folder_id": 0}])
    check("editPeerFolders unarchive", cl_mod.get_peer_folder(alice["id"], "chat", ch1["id"]) == 0)
    check("editPeerFolders bad folder", err_of(await call(ca, "folders.editPeerFolders", folder_peers=[{"_": "inputFolderPeer", "peer": ipeer(ch1), "folder_id": 5}])) == "FOLDER_ID_INVALID")

    # ---- stats -------------------------------------------------------------------
    _pub(ichan(ch3))
    await call(cb, "channels.joinChannel", channel=ichan(ch3))
    sent = await call(ca, "messages.sendMessage", peer=ipeer(ch3), message="hello", random_id=7)
    mid = [u for u in sent.updates if u._ == "updateNewChannelMessage"][0].message.id
    r = await call(ca, "stats.getBroadcastStats", channel=ichan(ch3))
    check("getBroadcastStats", r._ == "stats.broadcastStats" and r.followers.current == 2 and len(r.recent_posts_interactions) == 1)
    check("getBroadcastStats non-admin", err_of(await call(cb, "stats.getBroadcastStats", channel=ichan(ch3))) == "CHAT_ADMIN_REQUIRED")
    check("getBroadcastStats on megagroup", err_of(await call(ca, "stats.getBroadcastStats", channel=ichan(mg))) == "BROADCAST_REQUIRED")
    await call(ca, "messages.sendMessage", peer=ipeer(mg), message="hi", random_id=8)
    r = await call(ca, "stats.getMegagroupStats", channel=ichan(mg))
    check("getMegagroupStats", r._ == "stats.megagroupStats" and r.messages.current == 1 and r.top_posters[0].user_id == alice["id"])
    check("getMegagroupStats on channel", err_of(await call(ca, "stats.getMegagroupStats", channel=ichan(ch3))) == "MEGAGROUP_REQUIRED")
    r = await call(ca, "stats.getMessageStats", channel=ichan(ch3), msg_id=mid)
    check("getMessageStats", r._ == "stats.messageStats")
    # real counters: a view by bob, a forward-free post, a reaction
    await call(cb, "messages.getMessagesViews", peer=ipeer(ch3), id=[mid], increment=True)
    await call(cb, "messages.sendReaction", peer=ipeer(ch3), msg_id=mid, reaction=[{"_": "reactionEmoji", "emoticon": "\U0001F44D"}])
    r = await call(ca, "stats.getBroadcastStats", channel=ichan(ch3))
    rp = r.recent_posts_interactions[0]
    check("broadcast stats: real views and reactions per post", rp.views == 1 and rp.reactions == 1 and r.views_per_post.current == 1.0)
    r = await call(ca, "stats.getMessageStats", channel=ichan(ch3), msg_id=mid)
    import json as _j
    vg = _j.loads(r.views_graph.json.data)
    check("message stats: views graph counts the view", sum(vg["columns"][1][1:]) == 1)
    check("getMessageStats bad msg", err_of(await call(ca, "stats.getMessageStats", channel=ichan(ch3), msg_id=99999)) == "MESSAGE_ID_INVALID")
    r = await call(ca, "stats.getMessagePublicForwards", channel=ichan(ch3), msg_id=mid, offset="", limit=10)
    check("getMessagePublicForwards", r._ == "stats.publicForwards" and r.count == 0)
    me_peer = {"_": "inputPeerSelf"}
    check("getStoryStats bad id", err_of(await call(ca, "stats.getStoryStats", peer=me_peer, id=1)) == "STORY_ID_INVALID")
    check("getStoryPublicForwards bad id", err_of(await call(ca, "stats.getStoryPublicForwards", peer=me_peer, id=1, offset="", limit=5)) == "STORY_ID_INVALID")
    now = int(__import__("time").time())
    db.get_conn().execute(
        "INSERT INTO stories (peer_id, story_id, media_id, date, expire_date) VALUES (?, 1, 0, ?, ?)",
        (alice["id"], now, now + 86400))
    db.get_conn().commit()
    r = await call(ca, "stats.getStoryStats", peer=me_peer, id=1)
    check("getStoryStats", r._ == "stats.storyStats")
    r = await call(ca, "stats.getStoryPublicForwards", peer=me_peer, id=1, offset="", limit=5)
    check("getStoryPublicForwards", r._ == "stats.publicForwards")
    r = await call(ca, "stats.loadAsyncGraph", token="abc")
    check("loadAsyncGraph", r._ == "statsGraphError")

    # ---- premium / boosts ------------------------------------------------------------
    r = await call(cb, "premium.getMyBoosts")
    check("getMyBoosts: no slots without Premium", len(r.my_boosts) == 0 and not r.chats)
    check("applyBoost without Premium", err_of(await call(cb, "premium.applyBoost", peer=ipeer(ch3))) == "PREMIUM_ACCOUNT_REQUIRED")
    import velkryn.methods.premium.premium as _prem
    _prem.grant(bob["id"], 30)
    r = await call(cb, "premium.getMyBoosts")
    check("getMyBoosts: 4 slots with Premium", len(r.my_boosts) == 4 and not r.chats)
    r = await call(cb, "premium.applyBoost", peer=ipeer(ch3))
    check("applyBoost", len(r.chats) == 1 and sum(1 for b in r.my_boosts if getattr(b, "peer", None)) == 1)
    r = await call(cb, "premium.getBoostsStatus", peer=ipeer(ch3))
    check("getBoostsStatus", r.boosts == 1 and r.level == 1 and r.my_boost and r.my_boost_slots == [1] and r.next_level_boosts == 2)
    check("getBoostsList non-admin", err_of(await call(cb, "premium.getBoostsList", peer=ipeer(ch3), offset="", limit=10)) == "CHAT_ADMIN_REQUIRED")
    r = await call(ca, "premium.getBoostsList", peer=ipeer(ch3), offset="", limit=10)
    check("getBoostsList", r.count == 1 and r.boosts[0].user_id == bob["id"])
    r = await call(ca, "premium.getUserBoosts", peer=ipeer(ch3), user_id={"_": "inputUser", "user_id": bob["id"], "access_hash": bob["access_hash"]})
    check("getUserBoosts", r.count == 1)
    r = await call(cb, "premium.applyBoost", slots=[1], peer=ipeer(ch1))
    check("applyBoost move slot (cooldown set)", any(getattr(b, "cooldown_until_date", None) for b in r.my_boosts))
    check("applyBoost during cooldown", (err_of(await call(cb, "premium.applyBoost", slots=[1], peer=ipeer(ch3))) or "").startswith("FLOOD_WAIT"))

    # ---- smsjobs ----------------------------------------------------------------------------
    check("sms getStatus before join", err_of(await call(cb, "smsjobs.getStatus")) == "NOT_JOINED")
    r = await call(cb, "smsjobs.isEligibleToJoin")
    check("isEligibleToJoin", r._ == "smsjobs.eligibleToJoin")
    check("sms join", is_true(await call(cb, "smsjobs.join")))
    check("sms updateSettings", is_true(await call(cb, "smsjobs.updateSettings", allow_international=True)))
    r = await call(cb, "smsjobs.getStatus")
    check("sms getStatus", r._ == "smsjobs.status" and r.allow_international and r.total_sent == 0)
    check("getSmsJob unknown", err_of(await call(cb, "smsjobs.getSmsJob", job_id="j1")) == "SMSJOB_ID_INVALID")
    db.get_conn().execute("INSERT INTO sms_jobs (job_id, user_id, phone, text, date) VALUES ('j1', ?, '+100', 'code 1', 0)", (bob["id"],))
    db.get_conn().commit()
    r = await call(cb, "smsjobs.getSmsJob", job_id="j1")
    check("getSmsJob", r._ == "smsJob" and r.phone_number == "+100")
    check("finishJob", is_true(await call(cb, "smsjobs.finishJob", job_id="j1")) and (await call(cb, "smsjobs.getStatus")).total_sent == 1)
    check("finishJob twice", err_of(await call(cb, "smsjobs.finishJob", job_id="j1")) == "SMSJOB_ID_INVALID")
    check("sms leave", is_true(await call(cb, "smsjobs.leave")) and err_of(await call(cb, "smsjobs.getStatus")) == "NOT_JOINED")

    # ---- fragment ---------------------------------------------------------------------------------
    col = {"_": "inputCollectibleUsername", "username": "durov"}
    check("fragment not found", err_of(await call(ca, "fragment.getCollectibleInfo", collectible=col)) == "COLLECTIBLE_NOT_FOUND")
    db.get_conn().execute("INSERT INTO collectibles (kind, value, purchase_date, amount, crypto_amount) VALUES ('username', 'durov', 5, 100, 7)")
    db.get_conn().commit()
    r = await call(ca, "fragment.getCollectibleInfo", collectible=col)
    check("getCollectibleInfo", r._ == "fragment.collectibleInfo" and r.amount == 100 and r.url.endswith("/username/durov"))

    print(f"\n{sum(ok)}/{len(ok)} passed")
    raise SystemExit(0 if all(ok) else 1)


asyncio.run(run())
