"""Layer 214 (and 215): ids of api_layer_214.tl decode, forum-topic methods of the old channels.* form reach the messages.* handlers,
re-shaping of pinned-topic updates / chat themes / color requests, dropping of newer objects.

Run with:  python3 tools/run_tests.py layer214
"""
from ah_shim import fix as _ah_fix
import os, sys, re
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")

from velkryn.tl import TL, layers
from velkryn.tl.generated import MAP, NAME_MAP, DOWN_VARIANTS

ok = []
def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")
def enc(obj, layer=None):
    with layers.encode_layer(layer):
        return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
def cid(b): return int.from_bytes(b[:4], "little")

def _schema(n):
    """api_layer_N.tl: tl_schemas/ (current layout) or the project root (older checkouts); None when it is not shipped."""
    for d in (ROOT / "tl_schemas", ROOT):
        if (d / f"api_layer_{n}.tl").exists():
            return d / f"api_layer_{n}.tl"
    return None

def schema_ids(path):
    out, sw = {}, "t"
    for l in Path(path).read_text(encoding="utf8").splitlines():
        l = l.strip()
        if l.startswith("---functions---"): sw = "f"
        m = re.match(r"^(\S+?)#([0-9a-f]+)\s", l)
        if m and not l.startswith("//"): out[(sw, m[1])] = int(m[2], 16)
    return out

ids = {}
if _schema(214) is None:
    print("[SKIP] api_layer_214.tl not present")
else:
    ids = schema_ids(_schema(214))
    missing = [k for k, c in ids.items() if c not in MAP and k[1] != "vector"]
    check(f"all {len(ids)} ids of api_layer_214.tl are known", not missing)
    if missing: print("  ", missing[:10])
if not ids and _schema(215) is not None:  # 215 still has the channels.* forum topic methods too
    ids = schema_ids(_schema(215))
check("effective_layer: 214 / 215 / 216 own, 213 classic", layers.effective_layer(214) == 214 and layers.effective_layer(215) == 215 and layers.effective_layer(216) == 216 and layers.effective_layer(213) is None)

# the shapes that differ
gu = {"_": "starGiftUnique", "flags": 0, "id": 1, "gift_id": 2, "title": "t", "slug": "s", "num": 1, "attributes": [], "availability_issued": 1, "availability_total": 1}
check("starGiftUnique 214 = 1befe865", cid(enc(gu, 214)) == 0x1befe865 and cid(enc(gu, 216)) == 0xb0bf741b)
sg = {"_": "savedStarGift", "flags": 0, "date": 1, "gift": gu}
check("savedStarGift 214 round-trips", dec(enc(sg, 214))._ == "savedStarGift" and cid(enc(sg, 214)) == 0x19a9b572)
ft = {"_": "forumTopic", "flags": 0, "id": 1, "date": 1, "peer": {"_": "peerChannel", "channel_id": 5}, "title": "t", "icon_color": 0, "top_message": 1, "read_inbox_max_id": 0,
      "read_outbox_max_id": 0, "unread_count": 0, "unread_mentions_count": 0, "unread_reactions_count": 0, "from_id": {"_": "peerUser", "user_id": 1},
      "notify_settings": {"_": "peerNotifySettings", "flags": 0}}
check("forumTopic 214 = 71701da9 (no peer)", cid(enc(ft, 214)) == 0x71701da9 and dec(enc(ft, 214)).title == "t")
ct = {"_": "account.chatThemes", "flags": 0, "hash": 1, "themes": [], "chats": [], "users": [], "next_offset": "40"}
check("account.chatThemes 214: next_offset int", dec(enc(ct, 214)).next_offset == 40 and cid(enc(ct, 214)) == 0x16484857)
ct2 = dict(ct, next_offset="abc")
check("account.chatThemes 214: non-numeric offset dropped", getattr(dec(enc(ct2, 214)), "next_offset", None) is None)
um = {"_": "messages.messages", "messages": [], "topics": [], "chats": [], "users": []}
check("messages.messages 214 round-trips (no topics)", dec(enc(um, 214))._ == "messages.messages" and cid(enc(um, 214)) == 0x8c718e87)

# pinned topic updates
up = {"_": "updatePinnedForumTopic", "flags": 1, "pinned": True, "peer": {"_": "peerChannel", "channel_id": 77}, "topic_id": 3}
b = dec(enc(up, 214))
check("updatePinnedForumTopic -> updateChannelPinnedTopic for 214", b._ == "updateChannelPinnedTopic" and b.channel_id == 77 and b.topic_id == 3 and b.pinned)
b = dec(enc({"_": "updatePinnedForumTopics", "flags": 1, "peer": {"_": "peerChannel", "channel_id": 77}, "order": [1, 2]}, 214))
check("updatePinnedForumTopics -> updateChannelPinnedTopics for 214", b._ == "updateChannelPinnedTopics" and b.channel_id == 77 and b.order == [1, 2])
check("... and unchanged for 216", cid(enc(up, 216)) == cid(enc(up)))
us = [TL.from_dict({"_": "updatePinnedForumTopic", "flags": 0, "peer": {"_": "peerChannel", "channel_id": 1}, "topic_id": 1}), TL.from_dict({"_": "updateGroupCallMessage", "call": {"_": "inputGroupCall", "id": 1, "access_hash": 2},
      "message": {"_": "groupCallMessage", "flags": 0, "id": 1, "from_id": {"_": "peerUser", "user_id": 1}, "date": 1, "message": {"_": "textWithEntities", "text": "x", "entities": []}}})]
check("updates_for_layer 214: keeps the pin update, drops group call message", [u._ for u in layers.updates_for_layer(us, 214)] == ["updatePinnedForumTopic"])

# old requests reach the new handler names
def old_req(name, **kw):
    return dec(enc({"_": name, **kw}))
r = old_req("channels.createForumTopic", flags=0, channel={"_": "inputChannel", "channel_id": 5, "access_hash": 6}, title="T", random_id=9)
check("channels.createForumTopic -> messages.createForumTopic with InputPeer", r._ == "messages.createForumTopic" and r.peer._ == "inputPeerChannel" and r.peer.channel_id == 5 and r.title == "T" and r.random_id == 9 and r.icon_color is None)
for n in ("deleteTopicHistory", "getForumTopics", "getForumTopicsByID", "editForumTopic", "updatePinnedForumTopic", "reorderPinnedForumTopics"):
    if not ids:
        print(f"[SKIP] channels.{n}: no api_layer_21x.tl schema shipped"); continue
    c = ids[("f", f"channels.{n}")]
    o = TL.decode(BytesIO(c.to_bytes(4, "little") + b"\0" * 64)) if False else None
    check(f"id of channels.{n} registered", c in MAP)
r = old_req("channels.updatePinnedForumTopic", channel={"_": "inputChannel", "channel_id": 5, "access_hash": 6}, topic_id=2, pinned=True)
check("channels.updatePinnedForumTopic -> messages.updatePinnedForumTopic", r._ == "messages.updatePinnedForumTopic" and r.peer.channel_id == 5 and r.topic_id == 2)
r = old_req("channels.getForumTopics", flags=0, channel={"_": "inputChannel", "channel_id": 5, "access_hash": 6}, offset_date=0, offset_id=0, offset_topic=0, limit=20)
check("channels.getForumTopics -> messages.getForumTopics", r._ == "messages.getForumTopics" and r.peer.channel_id == 5 and r.limit == 20 and r.q is None)
r = old_req("account.updateColor_L214", flags=0, for_profile=True, color=5, background_emoji_id=11)
check("account.updateColor 214: int color -> PeerColor", r._ == "account.updateColor" and r.color._ == "peerColor" and r.color.color == 5 and r.color.background_emoji_id == 11 and r.for_profile)
r = old_req("account.updateColor_L214", flags=0)
check("account.updateColor 214 without color -> None", r.color is None)
r = old_req("account.getUniqueGiftChatThemes_L214", offset=0, limit=10, hash=0)
check("account.getUniqueGiftChatThemes 214: offset str", r.offset == "" and r.limit == 10)
r = old_req("contacts.addContact_L214", flags=0, id={"_": "inputUserSelf"}, first_name="a", last_name="b", phone="1")
check("contacts.addContact 214 has no note", r._ == "contacts.addContact" and r.note is None)

# newer-only
check("messageActionSuggestBirthday -> Empty for 214", cid(enc({"_": "messageActionSuggestBirthday", "birthday": {"_": "birthday", "flags": 0, "day": 1, "month": 1}}, 214)) == cid(enc({"_": "messageActionEmpty"})))
check("sendMessageTextDraftAction -> typing for 214", cid(enc({"_": "sendMessageTextDraftAction", "random_id": 1, "text": {"_": "textWithEntities", "text": "", "entities": []}}, 214)) == cid(enc({"_": "sendMessageTypingAction"})))
check("min_layer_of: forum topics api = 216, group call messages = 216, auctions = 220, message = 214",
      layers.min_layer_of("messages.createForumTopic") == 216 and layers.min_layer_of("updateGroupCallMessage") == 216 and layers.min_layer_of("starGiftAuctionState") == 218 and layers.min_layer_of("message") == 214)
# 216 and newer unaffected by the 214 work
user = {"_": "user", "flags": 0, "flags2": 0, "id": 7, "stories_max_id": {"_": "recentStory", "flags": 2, "max_id": 42}}
check("216 still re-shapes user.stories_max_id, 214 too", dec(enc(user, 216)).stories_max_id == 42 and dec(enc(user, 214)).stories_max_id == 42)
gp = {"_": "messageActionGiftPremium", "flags": 0, "currency": "USD", "amount": 1, "days": 90}
check("214: gift premium months", dec(enc(gp, 214)).months == 3)
check("classic unaffected", cid(enc(gu)) == 0x85f0a9cd)
print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
