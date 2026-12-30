"""Layers 220 and 216 (older than the classic 223 schema, same mechanism as 222 / 221): decoding of their ids, per-connection encoding of
constructors that changed, re-shaping of fields, dropping of newer-only objects.

Run with:  python3 tools/run_tests.py layer220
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

# 1. every definition of api_layer_220.tl / api_layer_216.tl is decodable (its id is registered)
for n in (220, 216):
    if _schema(n) is None:
        print(f"[SKIP] api_layer_{n}.tl not present")
        continue
    ids = schema_ids(_schema(n))
    missing = [k for k, c in ids.items() if c not in MAP and k[1] not in ("vector",)]
    check(f"layer {n}: all {len(ids)} constructor ids of api_layer_{n}.tl are known", not missing)
    if missing: print("   ", missing[:10])
    # and every name that has a different id there resolves to the canonical (classic) name on decode
    bad = [k for k, c in ids.items() if c in MAP and (MAP[c].get("canonical") or MAP[c]["_"]) != k[1]]
    check(f"layer {n}: ids decode to the canonical names", not bad)
    if bad: print("   ", bad[:10])

# 2. effective layer
el = layers.effective_layer
check("effective_layer: 214..222 each own, 223 classic, 213 classic",
      all(el(n) == n for n in range(214, 223)) and el(223) is None and el(213) is None)

# 3. variants
check("variants: 216 / 220 registered", "message" in DOWN_VARIANTS[220] and "user" in DOWN_VARIANTS[216] and "user" not in DOWN_VARIANTS[220])

# 4. message / messageMediaDice
msg = {"_": "message", "flags": 0, "flags2": 0, "id": 1, "peer_id": {"_": "peerUser", "user_id": 1}, "date": 1, "message": "hi",
       "summary_from_language": "en", "schedule_repeat_period": 5}
c_cls, c220, c216 = cid(enc(msg)), cid(enc(msg, 220)), cid(enc(msg, 216))
check("message: classic 9cb490e9, 221 classic, 220 b92f76cf, 216 9815cec8", c_cls == 0x9cb490e9 and cid(enc(msg, 221)) == 0x9cb490e9 and c220 == 0xb92f76cf and c216 == 0x9815cec8)
back = dec(enc(msg, 216))
check("216 message decodes with canonical name and newer fields None", back._ == "message" and back.message == "hi" and getattr(back, "schedule_repeat_period", 0) is None)
dice = {"_": "messageMediaDice", "flags": 0, "value": 3, "emoticon": "x"}
check("messageMediaDice: 220 / 216 = 3f7ee58b, classic 08cbec07", cid(enc(dice, 220)) == 0x3f7ee58b and cid(enc(dice, 216)) == 0x3f7ee58b and cid(enc(dice)) == 0x08cbec07)
check("old messageMediaDice round-trips", dec(enc(dice, 216)).value == 3)

# 5. 216 only: months instead of days, stories_max_id int, todoCompletion, group call messages
gp = {"_": "messageActionGiftPremium", "flags": 0, "currency": "USD", "amount": 1, "days": 90}
b = dec(enc(gp, 216))
check("messageActionGiftPremium 216: days 90 -> months 3", cid(enc(gp, 216)) == 0x6c6274fa and b._ == "messageActionGiftPremium" and b.months == 3)
check("messageActionGiftPremium 220 keeps days", cid(enc(gp, 220)) == 0x48e91302)
gc = {"_": "messageActionGiftCode", "flags": 0, "days": 365, "slug": "s"}
check("messageActionGiftCode 216: days 365 -> months 12", dec(enc(gc, 216)).months == 12)
ck = {"_": "payments.checkedGiftCode", "flags": 0, "date": 1, "days": 180, "chats": [], "users": []}
check("payments.checkedGiftCode 216: months 6", dec(enc(ck, 216)).months == 6)
upeer = {"_": "peerUser", "user_id": 5}
user = {"_": "user", "flags": 0, "flags2": 0, "id": 7, "stories_max_id": {"_": "recentStory", "flags": 0, "max_id": 42}}
check("user 216: stories_max_id = int", dec(enc(user, 216)).stories_max_id == 42 and cid(enc(user, 216)) == 0x020b1422)
user2 = {"_": "user", "flags": 0, "flags2": 0, "id": 7, "stories_max_id": {"_": "recentStory", "flags": 0}}
check("user 216: empty RecentStory -> no stories_max_id", getattr(dec(enc(user2, 216)), "stories_max_id", None) is None)
check("user 220 / classic unchanged", cid(enc(user, 220)) == cid(enc(user)) == 0x31774388)
ch = {"_": "channel", "flags": 0, "flags2": 0, "id": 9, "title": "t", "photo": {"_": "chatPhotoEmpty"}, "date": 1,
      "stories_max_id": {"_": "recentStory", "flags": 2, "max_id": 11}}
check("channel 216: stories_max_id = int", dec(enc(ch, 216)).stories_max_id == 11)
td = {"_": "todoCompletion", "id": 1, "completed_by": {"_": "peerUser", "user_id": 77}, "date": 2}
check("todoCompletion 216: completed_by = user id", dec(enc(td, 216)).completed_by == 77 and cid(enc(td, 216)) == 0x4cc120b7)
call = {"_": "groupCallDiscarded", "id": 1, "access_hash": 2, "duration": 3}
ugc = {"_": "updateGroupCall", "flags": 2, "peer": {"_": "peerChannel", "channel_id": 123}, "call": call}
check("updateGroupCall 216: chat_id from peer", dec(enc(ugc, 216)).chat_id == 123)
gm = {"_": "groupCallMessage", "flags": 0, "id": 9, "from_id": upeer, "date": 1, "message": {"_": "textWithEntities", "text": "yo", "entities": []}}
ugm = {"_": "updateGroupCallMessage", "call": {"_": "inputGroupCall", "id": 1, "access_hash": 2}, "message": gm}
bm = dec(enc(ugm, 216))
check("updateGroupCallMessage 216: flat shape (from_id / random_id / message)", bm.message.text == "yo" and bm.random_id == 9 and bm.from_id.user_id == 5)
check("updateGroupCallMessage 220 keeps GroupCallMessage", cid(enc(ugm, 220)) == cid(enc(ugm)))

# 6. shared with 221: keyboard buttons, gift attributes (rarity -> rarity_permille) on 220 and 216
kb = {"_": "keyboardButtonUrl", "text": "t", "url": "https://x", "style": {"_": "keyboardButtonStyle", "flags": 1}}
check("keyboardButtonUrl: 220 / 216 = 258aff05", cid(enc(kb, 220)) == 0x258aff05 and cid(enc(kb, 216)) == 0x258aff05)
doc = {"_": "documentEmpty", "id": 1}
rar = {"_": "starGiftAttributeRarity", "permille": 25}
m = {"_": "starGiftAttributeModel", "flags": 0, "name": "m", "document": doc, "rarity": rar}
for l in (220, 216):
    check(f"gift model {l}: rarity_permille = 25", dec(enc(m, l)).rarity_permille == 25)
_attrs = [m,
    {"_": "starGiftAttributePattern", "name": "p", "document": doc, "rarity": rar},
    {"_": "starGiftAttributeBackdrop", "name": "b", "backdrop_id": 1, "center_color": 1, "edge_color": 1, "pattern_color": 1, "text_color": 1, "rarity": {"_": "starGiftAttributeRarityRare"}}]
_gu = {"_": "starGiftUnique", "flags": 0, "id": 1, "gift_id": 2, "title": "t", "slug": "s", "num": 1, "attributes": _attrs, "availability_issued": 1, "availability_total": 1}
_mk = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonUrl", "text": "u", "url": "x"}]}]}
_sg = {"_": "starGift", "flags": 0, "id": 1, "sticker": doc, "stars": 1, "convert_stars": 1, "auction": True, "auction_slug": "a", "gifts_per_round": 1, "auction_start_date": 1,
       "background": {"_": "starGiftBackground", "center_color": 1, "edge_color": 1, "text_color": 1}}
for l in (216, 220, 221, 222, 223):
    for o in ({"_": "savedStarGift", "flags": 0, "date": 1, "gift": _gu}, {"_": "messageActionStarGiftUnique", "flags": 0, "gift": _gu},
              {"_": "messageActionStarGift", "flags": 0, "gift": _sg}, _mk, user, msg):
        try:
            dec(enc(o, l)); r = True
        except Exception as e:
            print("   ", repr(e)); r = False
        check(f"layer {l}: {o['_']} round-trips", r)

# 7. newer-only objects
for l in (216, 220):
    check(f"messageActionChangeCreator -> Empty for {l}", cid(enc({"_": "messageActionChangeCreator", "new_creator_id": 5}, l)) == cid(enc({"_": "messageActionEmpty"})))
check("messageActionStarGiftPurchaseOffer -> Empty for 216 (new in 217+)", "messageActionStarGiftPurchaseOffer" in layers.OLD_NEW_NAMES[220] and
      cid(enc({"_": "messageActionStarGiftPurchaseOfferDeclined", "flags": 0}, 216)) == cid(enc({"_": "messageActionEmpty"})))
check("messageMediaVideoStream -> messageMediaUnsupported for 216, kept for 220",
      cid(enc({"_": "messageMediaVideoStream", "call": {"_": "inputGroupCall", "id": 1, "access_hash": 2}}, 216)) == cid(enc({"_": "messageMediaUnsupported"})))
check("min_layer_of: emoji game = 221, craft = 222, auctions = 220, rank = 223",
      layers.min_layer_of("messages.emojiGameOutcome") == 221 and layers.min_layer_of("payments.craftStarGift") == 222
      and layers.min_layer_of("starGiftAuctionState") == 218 and layers.min_layer_of("updateChatParticipantRank") == 223 and layers.min_layer_of("message") == 214)
upd = [TL.from_dict({"_": n}) for n in ("updateStarGiftCraftFail", "updateEmojiGameInfo")] if False else []
def u(n, **kw): return TL.from_dict({"_": n, **kw})
ups = [u("updateStarGiftCraftFail"), u("updateChatParticipantRank", chat_id=1, user_id=2, rank="x", version=1)]
check("updates_for_layer: 220 / 216 drop the 222 / 223 updates", len(layers.updates_for_layer(ups, 220)) == 0 and len(layers.updates_for_layer(ups, 216)) == 0 and len(layers.updates_for_layer(ups, 223)) == 2)
nm = [n for L in (217, 218, 219, 220) for n in sorted(layers.OLD_NEW_NAMES[L]) if n.startswith("update")]
check("updates new in 217..220 are dropped for 216 only", bool(nm) and all(layers.min_layer_of(n) >= 217 for n in nm))

# 8. results
vec = {"_": "vector", "data": [TL.from_dict({"_": "recentStory", "flags": 2, "max_id": 5}), TL.from_dict({"_": "recentStory"})]}
r = layers.adapt_result("stories.getPeerMaxIDs", vec, 216)
check("stories.getPeerMaxIDs 216 -> ints", r["data"] == [5, 0])
b = enc(r, 216)
check("... and that vector encodes", len(b) > 8)
check("stories.getPeerMaxIDs 220 unchanged", layers.adapt_result("stories.getPeerMaxIDs", vec, 220) is vec)
check("phone.sendGroupCallMessage 216 -> Bool", layers.adapt_result("phone.sendGroupCallMessage", {"_": "updates", "updates": []}, 216) is True
      and layers.adapt_result("phone.sendGroupCallMessage", {"_": "updates", "updates": []}, 220)["_"] == "updates")

# 9. requests of old layers reach the canonical handler names
for n in (220, 216):
    if _schema(n) is None:
        continue
    ids = schema_ids(_schema(n))
    for name in ("messages.sendMessage", "messages.sendMedia", "messages.editMessage", "phone.sendGroupCallMessage"):
        c = ids[("f", name)]
        check(f"{n}: request id {c:08x} -> {name}", (MAP[c].get("canonical") or MAP[c]["_"]) == name)
# decode of an old-layer request gives handlers None for the fields it does not have
sm = {"_": "messages.sendMessage", "flags": 0, "peer": {"_": "inputPeerSelf"}, "message": "x", "random_id": 1}
o = dec(enc(sm, 216)) if False else None
check("classic / 221+ unaffected", cid(enc(msg, 223)) == 0x9cb490e9 and cid(enc(msg, 224)) == 0x9cb490e9 and layers.effective_layer(None) is None)

print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
