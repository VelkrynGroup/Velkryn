"""Layers 222 and 221 (older than the classic 223 schema): per-connection encoding of constructors that changed, decoding of their
ids, dropping of newer-only objects.

Run with:  python3 tools/run_tests.py layer222
"""
from ah_shim import fix as _ah_fix
import os, sys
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
def cid(b): return int.from_bytes(b[:4], "little")

def schema_ids(path):
    import re
    out = {}
    sw = "t"
    for l in Path(path).read_text(encoding="utf8").splitlines():
        l = l.strip()
        if l.startswith("---functions---"): sw = "f"
        m = re.match(r"^(\S+?)#([0-9a-f]+)\s", l)
        if m and not l.startswith("//"): out[(sw, m[1])] = int(m[2], 16)
    return out

# 1. every definition of api_layer_222.tl / api_layer_221.tl is decodable (its id is registered) with the right shape
for n in (222, 221):
    if not (ROOT / f"api_layer_{n}.tl").exists():  # not shipped in every checkout
        print(f"[SKIP] api_layer_{n}.tl not present")
        continue
    ids = schema_ids(ROOT / f"api_layer_{n}.tl")
    missing = [k for k, c in ids.items() if c not in MAP]
    check(f"layer {n}: all {len(ids)} constructor ids of api_layer_{n}.tl are known", not missing)
    if missing: print("   ", missing[:10])

# 2. effective layer
check("effective_layer: 221/222 own, 223 classic", layers.effective_layer(221) == 221 and layers.effective_layer(222) == 222 and layers.effective_layer(223) is None)

# 3. encode: chatParticipant (rank added in 223)
cp = {"_": "chatParticipant", "user_id": 1, "inviter_id": 2, "date": 3, "rank": "boss"}
check("chatParticipant: 223 -> 38e79fde (rank), 222 / 221 -> c02d4007", cid(enc(cp)) == 0x38e79fde and cid(enc(cp, 223)) == 0x38e79fde and cid(enc(cp, 222)) == 0xc02d4007 and cid(enc(cp, 221)) == 0xc02d4007)
b = enc(cp, 222)
back = TL.decode(BytesIO(b))
check("chatParticipant 222 round-trips (canonical name, no rank)", back._ == "chatParticipant" and back.user_id == 1 and back.date == 3)

# 4. keyboard buttons: style appears in 222, not in 221
kb = {"_": "keyboardButtonUrl", "text": "t", "url": "https://x"}
check("keyboardButtonUrl: 222 = classic d80c25ec, 221 = 258aff05", cid(enc(kb, 222)) == 0xd80c25ec and cid(enc(kb, 221)) == 0x258aff05)
back = TL.decode(BytesIO(enc(kb, 221)))
check("221 button decodes with style=None for handlers", back._ == "keyboardButtonUrl" and back.text == "t" and getattr(back, "style", 0) is None)

# 5. gift attributes: rarity -> rarity_permille for 221
doc = {"_": "documentEmpty", "id": 1}
rar = {"_": "starGiftAttributeRarity", "permille": 25}
m = {"_": "starGiftAttributeModel", "flags": 0, "name": "m", "document": doc, "rarity": rar}
check("starGiftAttributeModel: 222 keeps rarity object, 221 -> rarity_permille variant", cid(enc(m, 222)) == cid(enc(m, 224)) and cid(enc(m, 221)) == 0x39d99013)
back = TL.decode(BytesIO(enc(m, 221)))
check("221 model carries rarity_permille=25", back.rarity_permille == 25)
bd = {"_": "starGiftAttributeBackdrop", "name": "b", "backdrop_id": 1, "center_color": 0, "edge_color": 0, "pattern_color": 0, "text_color": 0, "rarity": {"_": "starGiftAttributeRarityLegendary"}}
check("backdrop with named rarity encodes for 221", cid(enc(bd, 221)) == 0xd93d859c)

# 6. newer-only objects
check("messageActionChangeCreator -> messageActionEmpty for 221", cid(enc({"_": "messageActionChangeCreator", "new_creator_id": 5}, 221)) == cid(enc({"_": "messageActionEmpty"})))
check("messageActionChangeCreator stays for 222", cid(enc({"_": "messageActionChangeCreator", "new_creator_id": 5}, 222)) == 0xe188503b)
upd = [TL.from_dict({"_": "updateStarGiftCraftFail"}), TL.from_dict({"_": "updateChatParticipantRank", "chat_id": 1, "user_id": 2, "rank": "x", "version": 1})]
check("updates_for_layer: 221 drops both, 222 drops rank only, 223 keeps both",
      len(layers.updates_for_layer(upd, 221)) == 0 and len(layers.updates_for_layer(upd, 222)) == 1 and len(layers.updates_for_layer(upd, 223)) == 2)

# 7. decoding of 222-style request ids still works and hits the canonical name
for c, name in ((0xd33c8902, "channels.editAdmin"), (0x25939651, "updates.getDifference"), (0x9a98ad68, "channels.editAdmin")):
    check(f"id {c:08x} -> {name}", (MAP[c].get("canonical") or MAP[c]["_"]) == name)

# 8. nothing changed for classic / newer connections
check("classic and 224 unaffected", cid(enc(kb)) == cid(enc(kb, 223)) and cid(enc(cp, 224)) == 0x38e79fde)
check("214..222 have their own overlays, older than 214 stays classic", layers.effective_layer(220) == 220 and layers.effective_layer(216) == 216 and layers.effective_layer(215) == 215 and layers.effective_layer(217) == 217 and layers.effective_layer(219) == 219 and layers.effective_layer(213) is None)

# 9. nested gift objects and markups round-trip for every layer
_rar = {"_": "starGiftAttributeRarity", "permille": 30}
_doc = {"_": "documentEmpty", "id": 1}
_attrs = [
    {"_": "starGiftAttributeModel", "flags": 0, "name": "m", "document": _doc, "rarity": _rar},
    {"_": "starGiftAttributePattern", "name": "p", "document": _doc, "rarity": _rar},
    {"_": "starGiftAttributeBackdrop", "name": "b", "backdrop_id": 1, "center_color": 1, "edge_color": 1, "pattern_color": 1, "text_color": 1, "rarity": {"_": "starGiftAttributeRarityRare"}},
    {"_": "starGiftAttributeOriginalDetails", "flags": 0, "recipient_id": {"_": "peerUser", "user_id": 1}, "date": 1},
]
_gu = {"_": "starGiftUnique", "flags": 0, "id": 1, "gift_id": 2, "title": "t", "slug": "s", "num": 1, "attributes": _attrs, "availability_issued": 1, "availability_total": 1}
_mk = {"_": "replyInlineMarkup", "rows": [{"_": "keyboardButtonRow", "buttons": [
    {"_": "keyboardButtonCallback", "flags": 0, "style": {"_": "keyboardButtonStyle", "flags": 1}, "text": "t", "data": b"d"},
    {"_": "keyboardButtonUrl", "text": "u", "url": "x"}]}]}
for _l in (221, 222, 223):
    for _o in ({"_": "savedStarGift", "flags": 0, "date": 1, "gift": _gu}, {"_": "messageActionStarGiftUnique", "flags": 0, "gift": _gu}, _mk):
        try:
            TL.decode(BytesIO(enc(_o, _l))); _r = True
        except Exception as _e:
            print("   ", _e); _r = False
        check(f"layer {_l}: {_o['_']} with nested objects round-trips", _r)

print(f"\n{sum(ok)}/{len(ok)} passed")
sys.exit(0 if all(ok) else 1)
