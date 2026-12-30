"""Layers 215, 217, 218 and 219 (each with its own overlay, like 214 / 216 / 220 .. 222): decoding of their constructor ids, per-connection
encoding of the shapes that changed, 218's inputInvoiceStarGiftAuctionUpdateBid, newer-only objects, update filtering.

Run with:  python3 tools/run_tests.py layer215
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
from velkryn.tl.generated import MAP, NAME_MAP, DOWN_VARIANTS, OLD_NEW_NAMES

ok = []
def check(label, cond):
    ok.append(bool(cond))
    print(f"[{'OK  ' if cond else 'FAIL'}] {label}")

def enc(obj, layer=None):
    with layers.encode_layer(layer):
        return TL.encode(obj)
def dec(b): return TL.decode(BytesIO(b))
def cid(b): return int.from_bytes(b[:4], "little")
def u(n, **kw): return TL.from_dict({"_": n, **kw})

def schema_ids(path):
    out, sw = {}, "t"
    for l in Path(path).read_text(encoding="utf8").splitlines():
        l = l.strip()
        if l.startswith("---functions---"): sw = "f"
        m = re.match(r"^(\S+?)#([0-9a-f]+)\s", l)
        if m and not l.startswith("//"): out[(sw, m[1])] = int(m[2], 16)
    return out

def schema(n):
    for d in (ROOT / "tl_schemas", ROOT):
        if (d / f"api_layer_{n}.tl").exists():
            return d / f"api_layer_{n}.tl"
    return None

LAYERS = (215, 217, 218, 219)

# 1. every definition of api_layer_N.tl is decodable and resolves to the canonical (handler) name
for n in LAYERS:
    p = schema(n)
    if p is None:
        print(f"[SKIP] api_layer_{n}.tl not present"); continue
    ids = schema_ids(p)
    missing = [k for k, c in ids.items() if c not in MAP and k[1] != "vector"]
    check(f"layer {n}: all {len(ids)} constructor ids of api_layer_{n}.tl are known", not missing)
    if missing: print("   ", missing[:10])
    bad = [k for k, c in ids.items() if c in MAP and (MAP[c].get("canonical") or MAP[c]["_"]) != k[1]]
    check(f"layer {n}: ids decode to the canonical names", not bad)
    if bad: print("   ", bad[:10])

# 2. every layer 214..222 is served with its own schema
el = layers.effective_layer
check("effective_layer: 214..222 own, 223 classic, 213 classic, 224+ unchanged",
      all(el(n) == n for n in range(214, 223)) and el(223) is None and el(213) is None and el(224) == 224 and el(232) == 232 and el("217") == 217)
check("every layer has a variants table", all(n in DOWN_VARIANTS for n in range(214, 223)))
check("SUPPORTED_LAYERS lists 215 / 217 / 218 / 219", all(n in layers.SUPPORTED_LAYERS for n in LAYERS))

# 3. first layer of a name (disjoint sets, 215..219 + 220)
mol = layers.min_layer_of
check("min_layer_of: message 214, auth.checkPaidAuth 215, forum topics api 216, groupCallMessage / recentStory 217, auctions 218, passkeys 219",
      mol("message") == 214 and mol("auth.checkPaidAuth") == 215 and mol("messages.createForumTopic") == 216 and mol("groupCallMessage") == 217
      and mol("recentStory") == 217 and mol("starGiftAuctionState") == 218 and mol("payments.getStarGiftAuctionState") == 218
      and mol("inputInvoiceStarGiftAuctionUpdateBid") == 218 and mol("account.getPasskeys") == 219 and mol("passkey") == 219)
allsets = [OLD_NEW_NAMES[n] for n in sorted(OLD_NEW_NAMES)]
check("OLD_NEW_NAMES are pairwise disjoint", sum(len(s) for s in allsets) == len(frozenset().union(*allsets)))
check("min_layer_of: 220 / 221 / 222 / 223 names unchanged", mol("messages.emojiGameOutcome") == 221 and mol("payments.craftStarGift") == 222 and mol("updateChatParticipantRank") == 223)

# 4. shapes that changed in 217 / 218 / 219
doc = {"_": "documentEmpty", "id": 1}
sg = {"_": "starGift", "flags": 0, "id": 1, "sticker": doc, "stars": 1, "convert_stars": 1, "auction": True, "auction_slug": "a", "gifts_per_round": 1,
      "auction_start_date": 1, "background": {"_": "starGiftBackground", "center_color": 1, "edge_color": 1, "text_color": 1}}
check("starGift: 217 = 80ac53c3, 218 / 219 = 1b9a4d7f, classic = 313a9547",
      cid(enc(sg, 217)) == 0x80ac53c3 and cid(enc(sg, 218)) == 0x1b9a4d7f and cid(enc(sg, 219)) == 0x1b9a4d7f and cid(enc(sg)) == 0x313a9547)
check("starGift 218 round-trips as 'starGift', auction flag kept", dec(enc(sg, 218))._ == "starGift" and dec(enc(sg, 218)).auction is True)
msa = {"_": "messageActionStarGift", "flags": 0, "gift": sg}
check("messageActionStarGift: 217 = f24de7fa, 218 / 219 = db596550, classic = ea2c31d3",
      cid(enc(msa, 217)) == 0xf24de7fa and cid(enc(msa, 218)) == 0xdb596550 and cid(enc(msa, 219)) == 0xdb596550 and cid(enc(msa)) == 0xea2c31d3)
fw = {"_": "messages.forwardMessages", "flags": 0, "from_peer": {"_": "inputPeerSelf"}, "id": [1], "random_id": [2], "to_peer": {"_": "inputPeerSelf"}}
check("messages.forwardMessages: 217 / 218 = 41d41ade, 219 / classic = 13704a7c",
      cid(enc(fw, 217)) == 0x41d41ade and cid(enc(fw, 218)) == 0x41d41ade and cid(enc(fw, 219)) == 0x13704a7c and cid(enc(fw)) == 0x13704a7c)
b = dec(enc(fw, 218))
check("forwardMessages 218 decodes to the canonical name; the 223-only flag is False/None", b._ == "messages.forwardMessages" and not getattr(b, "from_ephemeral", None))

# 5. auction objects
bidl = {"_": "auctionBidLevel", "pos": 1, "amount": 100, "date": 5}
st = {"_": "starGiftAuctionState", "version": 3, "start_date": 1, "end_date": 2, "min_bid_amount": 50, "bid_levels": [bidl], "top_bidders": [7],
      "next_round_at": 9, "last_gift_num": 4, "gifts_left": 10, "current_round": 1, "total_rounds": 3,
      "rounds": [{"_": "starGiftAuctionRound", "num": 1, "duration": 60}]}
for l in (218, 219):
    c = cid(enc(st, l))
    b = dec(enc(st, l))
    check(f"starGiftAuctionState {l}: 5db04f4b, canonical name, no rounds / last_gift_num", c == 0x5db04f4b and b._ == "starGiftAuctionState" and b.version == 3
          and b.top_bidders == [7] and getattr(b, "rounds", None) is None and getattr(b, "last_gift_num", None) is None)
check("starGiftAuctionState classic keeps rounds", dec(enc(st)).rounds[0].num == 1)
fin = {"_": "starGiftAuctionStateFinished", "flags": 1, "start_date": 1, "end_date": 2, "average_price": 5, "listed_count": 3}
check("starGiftAuctionStateFinished 218: 7d967c3a", cid(enc(fin, 218)) == 0x7d967c3a and dec(enc(fin, 218)).average_price == 5)
acq = {"_": "starGiftAuctionAcquiredGift", "flags": 4, "peer": {"_": "peerUser", "user_id": 1}, "date": 1, "bid_amount": 2, "round": 1, "pos": 1, "gift_num": 8}
check("starGiftAuctionAcquiredGift 219: ab60e20b, gift_num dropped", cid(enc(acq, 219)) == 0xab60e20b and getattr(dec(enc(acq, 219)), "gift_num", None) is None)
wp = {"_": "webPageAttributeStarGiftAuction", "gift": sg, "end_date": 9}
for l in (218, 219):
    b = dec(enc(wp, l))
    check(f"webPageAttributeStarGiftAuction {l}: 034986ab, colours get defaults", cid(enc(wp, l)) == 0x034986ab and b._ == "webPageAttributeStarGiftAuction"
          and isinstance(b.center_color, int) and isinstance(b.edge_color, int) and isinstance(b.text_color, int) and b.end_date == 9)
check("webPageAttributeStarGiftAuction: 217 gets the harmless theme attribute, classic keeps it",
      cid(enc(wp, 217)) == cid(enc({"_": "webPageAttributeTheme"})) and cid(enc(wp)) == 0x01c641c2)
act = {"_": "starGiftActiveAuctionState", "gift": sg, "state": st, "user_state": {"_": "starGiftAuctionUserState", "flags": 0, "acquired_count": 0}}
aa = {"_": "payments.starGiftActiveAuctions", "auctions": [act], "users": [], "chats": []}
check("payments.starGiftActiveAuctions 218: 97f187d8 (no chats), round-trips", cid(enc(aa, 218)) == 0x97f187d8 and len(dec(enc(aa, 218)).auctions) == 1)
check("payments.starGiftActiveAuctions classic = aef6abbc", cid(enc(aa)) == 0xaef6abbc)

# 6. 218: inputInvoiceStarGiftAuctionUpdateBid reaches the handlers as inputInvoiceStarGiftAuctionBid{update_bid}
upd = {"_": "inputInvoiceStarGiftAuctionUpdateBid", "gift_id": 77, "bid_amount": 500}
b = dec(enc(upd, 218))
check("218 UpdateBid -> inputInvoiceStarGiftAuctionBid(update_bid=True, gift_id, bid_amount)",
      b._ == "inputInvoiceStarGiftAuctionBid" and b.update_bid is True and b.gift_id == 77 and b.bid_amount == 500 and b.peer is None and not b.hide_name)
bid = {"_": "inputInvoiceStarGiftAuctionBid", "flags": 0, "hide_name": True, "peer": {"_": "inputPeerSelf"}, "gift_id": 5, "bid_amount": 10}
b = dec(enc(bid, 218))
check("218 inputInvoiceStarGiftAuctionBid (77d28da6, peer required) decodes: update_bid False, peer kept",
      cid(enc(bid, 218)) == 0x77d28da6 and b._ == "inputInvoiceStarGiftAuctionBid" and not b.update_bid and b.peer._ == "inputPeerSelf" and b.hide_name is True)
b = dec(enc(dict(bid, update_bid=True, peer=None), 219))
check("219 inputInvoiceStarGiftAuctionBid (1ecafa10) with update_bid and no peer", cid(enc(bid, 219)) == 0x1ecafa10 and b.update_bid is True and b.peer is None)
inv = {"_": "payments.getPaymentForm", "flags": 0, "invoice": upd}
try:
    pf = dec(enc(inv, 218)); nested = pf.invoice._ == "inputInvoiceStarGiftAuctionBid" and pf.invoice.update_bid is True
except Exception as e:
    print("   ", repr(e)); nested = False
check("UpdateBid inside payments.getPaymentForm is normalized too (nested decode)", nested)

# 7. 215: months, int stories_max_id, channel forum topic methods / updates
gp = {"_": "messageActionGiftPremium", "flags": 0, "currency": "USD", "amount": 1, "days": 90}
check("messageActionGiftPremium 215: months 3; 217 keeps days", dec(enc(gp, 215)).months == 3 and cid(enc(gp, 217)) == cid(enc(gp)))
user = {"_": "user", "flags": 0, "flags2": 0, "id": 7, "stories_max_id": {"_": "recentStory", "flags": 2, "max_id": 42}}
check("user 215: stories_max_id = int; 217 / 218 / 219 keep RecentStory", dec(enc(user, 215)).stories_max_id == 42
      and all(cid(enc(user, l)) == cid(enc(user)) for l in (217, 218, 219)))
pin = {"_": "updatePinnedForumTopic", "flags": 0, "pinned": True, "peer": {"_": "peerChannel", "channel_id": 5}, "topic_id": 2}
b = dec(enc(pin, 215))
check("updatePinnedForumTopic 215 -> updateChannelPinnedTopic(channel_id, topic_id); 217 keeps it",
      cid(enc(pin, 215)) == NAME_MAP["updateChannelPinnedTopic"]["cid"] and b.channel_id == 5 and b.topic_id == 2 and cid(enc(pin, 217)) == cid(enc(pin)))
r = dec(enc({"_": "channels.createForumTopic", "flags": 0, "channel": {"_": "inputChannel", "channel_id": 5, "access_hash": 6}, "title": "T", "random_id": 9}, 215))
check("215 channels.createForumTopic -> messages.createForumTopic with InputPeer", r._ == "messages.createForumTopic" and r.peer._ == "inputPeerChannel" and r.peer.channel_id == 5 and r.title == "T")
r = dec(enc({"_": "account.updateColor", "flags": 4, "color": 3}, 215))
check("215 account.updateColor (int color) -> PeerColor", r._ == "account.updateColor" and r.color._ == "peerColor" and r.color.color == 3)
vec = {"_": "vector", "data": [TL.from_dict({"_": "recentStory", "flags": 2, "max_id": 5}), TL.from_dict({"_": "recentStory"})]}
check("stories.getPeerMaxIDs: 215 -> ints, 217 unchanged", layers.adapt_result("stories.getPeerMaxIDs", vec, 215)["data"] == [5, 0] and layers.adapt_result("stories.getPeerMaxIDs", vec, 217) is vec)

# 8. newer-only objects / updates
check("messageActionStarGiftPurchaseOffer -> Empty for 215 / 217 / 218 / 219 (223+)", all(
      cid(enc({"_": "messageActionStarGiftPurchaseOfferDeclined", "flags": 0}, l)) == cid(enc({"_": "messageActionEmpty"})) for l in LAYERS))
check("messageMediaVideoStream: Unsupported for 215, kept for 217+", cid(enc({"_": "messageMediaVideoStream", "flags": 0, "call": {"_": "inputGroupCall", "id": 1, "access_hash": 2}}, 215)) == cid(enc({"_": "messageMediaUnsupported"}))
      and cid(enc({"_": "messageMediaVideoStream", "flags": 0, "call": {"_": "inputGroupCall", "id": 1, "access_hash": 2}}, 217)) == NAME_MAP["messageMediaVideoStream"]["cid"])
aus = u("updateStarGiftAuctionState", gift_id=1, state=TL.from_dict(st))
check("updates_for_layer: auction update dropped for 215 / 217, kept for 218 / 219 / classic",
      [len(layers.updates_for_layer([aus], l)) for l in (215, 217, 218, 219, 223)] == [0, 0, 1, 1, 1])
check("updates_for_layer: updateDeleteGroupCallMessages dropped for 215 only (217+)",
      [len(layers.updates_for_layer([u("updateDeleteGroupCallMessages", call={"_": "inputGroupCall", "id": 1, "access_hash": 2}, messages=[1])], l)) for l in (215, 216, 217)] == [0, 0, 1])

# 9. objects round-trip on every layer
rar = {"_": "starGiftAttributeRarity", "permille": 30}
m = {"_": "starGiftAttributeModel", "flags": 0, "name": "m", "document": doc, "rarity": rar}
attrs = [m, {"_": "starGiftAttributePattern", "name": "p", "document": doc, "rarity": rar},
         {"_": "starGiftAttributeBackdrop", "name": "b", "backdrop_id": 1, "center_color": 1, "edge_color": 1, "pattern_color": 1, "text_color": 1, "rarity": {"_": "starGiftAttributeRarityRare"}}]
gu = {"_": "starGiftUnique", "flags": 0, "id": 1, "gift_id": 2, "title": "t", "slug": "s", "num": 1, "attributes": attrs, "availability_issued": 1, "availability_total": 1}
mk = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [{"_": "keyboardButtonUrl", "text": "u", "url": "x"}]}]}
msg = {"_": "message", "flags": 0, "flags2": 0, "id": 1, "peer_id": {"_": "peerUser", "user_id": 1}, "date": 1, "message": "hi"}
for l in LAYERS:
    for o in ({"_": "savedStarGift", "flags": 0, "date": 1, "gift": gu}, {"_": "messageActionStarGiftUnique", "flags": 0, "gift": gu}, msa, mk, user, msg,
              {"_": "urlAuthResultAccepted", "flags": 0}, wp, aa, st, upd, bid):
        try:
            dec(enc(o, l)); r = True
        except Exception as e:
            print("   ", repr(e)); r = False
        check(f"layer {l}: {o['_']} round-trips", r)
    check(f"layer {l}: gift attributes carry rarity_permille", dec(enc(m, l)).rarity_permille == 30)

# 10. classic and 224+ unaffected
check("classic / 224+ unaffected", cid(enc(msg, 223)) == 0x9cb490e9 and cid(enc(msg, 224)) == 0x9cb490e9 and cid(enc(sg, 223)) == 0x313a9547 and layers.effective_layer(None) is None)

print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
