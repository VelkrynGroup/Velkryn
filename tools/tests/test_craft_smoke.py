"""Gift crafting:  DISABLE_HR=1 python3 tools/tests/test_craft_smoke.py"""
from ah_shim import fix as _ah_fix
import asyncio, os, sys, tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT)); os.chdir(ROOT); os.environ.setdefault("DISABLE_HR", "1")
os.environ["VELKRYN_CRAFT_CHANCE_PER_GIFT"] = "1"
import velkryn.db as db
db.DB_PATH = Path(tempfile.gettempdir()) / "craft_smoke_test.sqlite3"
if db.DB_PATH.exists():
    db.DB_PATH.unlink()
import velkryn.server as server_mod
captured = {}
async def fake_serve(self): captured["pilt"] = self
server_mod.Server.serve = fake_serve
import velkryn.__main__ as m
import velkryn.methods.payments.gifts as gifts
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
    def __init__(self, server, key):
        self.server, self.layer, self.session_id = server, 999, key
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 1)
    async def propagate(self, *a, **k): return None
    async def send(self, payload, session_id=0): pass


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
        for h in pilt.handlers[name]:
            res = await h(c, Msg(req), 1)
            if res is not None: break
        return TL.from_dict(res) if isinstance(res, dict) else res
    err_of = lambda r: getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None
    a = db.create_user(phone="+10000000021", first_name="A", last_name="")
    db.bind_session("1", a["id"]); ca = Conn(pilt, 1); pilt.clients.setdefault("1", set()).add(ca)
    gid = gifts.add_gift("Craftable", 10, upgrade_stars=5, supply=50)
    rows = []
    import velkryn.methods.payments.payments as pay
    pay._add(a["id"], 1000, "topup", 0, None)
    for _ in range(3):
        rid = gifts.give_gift(a["id"], gid)
        r = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()
        rows.append(gifts.upgrade_gift(r, a["id"]))
    for r in rows:
        db.get_conn().execute("UPDATE saved_gifts SET can_transfer_at=0 WHERE id=?", (r["id"],))
    db.get_conn().commit()
    sg = lambda r: {"_": "inputSavedStarGiftUser", "msg_id": r["msg_id"] or r["id"]}
    lst = await call(ca, "payments.getCraftStarGifts", gift_id=gid, offset="", limit=10)
    check("craft list shows 3 unique gifts of the collection", lst.count == 3 and len(lst.gifts) == 3)
    check("craft list for another collection is empty", (await call(ca, "payments.getCraftStarGifts", gift_id=gid + 99, offset="", limit=10)).count == 0)
    t = await call(ca, "account.getUniqueGiftChatThemes", offset="", limit=10, hash=0)
    check("getUniqueGiftChatThemes lists owned unique gifts", getattr(t, "_", "") == "account.chatThemes" and len(t.themes) == 3
          and t.themes[0]._ == "chatThemeUniqueGift" and len(t.themes[0].theme_settings) == 2)
    check("getUniqueGiftChatThemes NotModified on same hash", (await call(ca, "account.getUniqueGiftChatThemes", offset="", limit=10, hash=t.hash))._ == "account.chatThemesNotModified")
    b = db.create_user(phone="+10000000022", first_name="B", last_name="")
    ib = {"_": "inputPeerUser", "user_id": b["id"], "access_hash": b["access_hash"]}
    r = await call(ca, "messages.setChatTheme", peer=ib, theme={"_": "inputChatThemeUniqueGift", "slug": rows[0]["slug"]})
    check("setChatTheme with an owned unique gift", err_of(r) is None)
    check("setChatTheme with a foreign slug is THEME_INVALID", err_of(await call(ca, "messages.setChatTheme", peer=ib, theme={"_": "inputChatThemeUniqueGift", "slug": "nope-1"})) == "THEME_INVALID")
    # wear a gift / use it as a profile cover
    import json as _j
    uid0 = _j.loads(rows[0]["gift"])["uid"]
    check("starGiftUnique carries peer_color + theme_available", lst.gifts[0].gift.peer_color._ == "peerColorCollectible" and lst.gifts[0].gift.theme_available)
    # profile-cover picker (peer_color_available): only collectibles, never plain gifts
    plain = gifts.give_gift(a["id"], gid)
    pc_list = await call(ca, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=50, peer_color_available=True)
    all_list = await call(ca, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=50)
    check("getSavedStarGifts(peer_color_available): only unique gifts with peer_color",
          pc_list.count == 3 and all(x.gift._ == "starGiftUnique" and x.gift.peer_color._ == "peerColorCollectible" for x in pc_list.gifts))
    only_unique = await call(ca, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=15, exclude_unlimited=True,
                             exclude_upgradable=True, exclude_unupgradable=True, peer_color_available=True)
    check("client request (exclude_upgradable + exclude_unupgradable + peer_color_available) returns the collectibles",
          only_unique.count == 3 and all(x.gift._ == "starGiftUnique" for x in only_unique.gifts))
    only_unique2 = await call(ca, "payments.getSavedStarGifts", peer={"_": "inputPeerSelf"}, offset="", limit=15, exclude_unlimited=True,
                              exclude_upgradable=True, exclude_unupgradable=True)
    check("both exclude flags without peer_color_available: collectibles only", only_unique2.count == 3)
    check("getSavedStarGifts without the flag still lists the plain gift", all_list.count == 4)
    uq = [g for g in all_list.gifts if g.gift._ == "starGiftUnique"]
    check("Craft menu: savedStarGift.can_craft_at set on unique gifts", uq and all(getattr(g, "can_craft_at", 0) for g in uq))
    check("Craft menu: starGiftUnique.craft_chance_permille set", uq and all(getattr(g.gift, "craft_chance_permille", 0) > 0 for g in uq))
    check("Craft menu: plain gifts carry no craft fields", all(not getattr(g, "can_craft_at", 0) for g in all_list.gifts if g.gift._ != "starGiftUnique"))
    db.get_conn().execute("DELETE FROM saved_gifts WHERE id=?", (plain,)); db.get_conn().commit()
    # a ready-made unique gift (grant_saved_gift) gets peer_color too
    import velkryn.methods.payments.gift_looks as gl
    u0 = _j.loads(rows[0]["gift"])
    ids = [db.get_conn().execute("SELECT doc_id, colors FROM star_gift_attrs WHERE id=?", (u0[k],)).fetchone() for k in ("model", "pattern", "backdrop")]
    bc = _j.loads(ids[2]["colors"])
    raw = {"_": "starGiftUnique", "id": 777001, "gift_id": gid, "title": "Raw", "slug": "raw-777", "num": 77, "availability_issued": 1,
           "availability_total": 1, "attributes": [
               {"_": "starGiftAttributeModel", "name": "m", "document": {"id": ids[0]["doc_id"]}, "rarity": {"_": "starGiftAttributeRarity", "permille": 10}},
               {"_": "starGiftAttributePattern", "name": "p", "document": {"id": ids[1]["doc_id"]}, "rarity": {"_": "starGiftAttributeRarity", "permille": 10}},
               {"_": "starGiftAttributeBackdrop", "name": "b", "backdrop_id": 1, "center_color": bc[0], "edge_color": bc[1], "pattern_color": bc[2], "text_color": bc[3], "rarity": {"_": "starGiftAttributeRarity", "permille": 10}}]}
    import velkryn.methods.payments.payments_ext as pext
    rrid = pext.grant_saved_gift(a["id"], raw)
    rrow = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rrid,)).fetchone()
    rtl = gifts.gift_tl_for_row(rrow)
    check("granted unique gift: peer_color + theme_available are built from its attributes",
          getattr(rtl, "peer_color", None) is not None and rtl.peer_color.collectible_id == 777001 and rtl.theme_available)
    check("granted unique gift can be found by collectible id", gl.gift_row(777001, a["id"]) is not None)
    db.get_conn().execute("DELETE FROM saved_gifts WHERE id=?", (rrid,)); db.get_conn().commit()
    check("wear: foreign collectible -> EMOJI_STATUS_INVALID", err_of(await call(ca, "account.updateEmojiStatus", emoji_status={"_": "inputEmojiStatusCollectible", "collectible_id": 12345})) == "EMOJI_STATUS_INVALID")
    r = await call(ca, "account.updateEmojiStatus", emoji_status={"_": "inputEmojiStatusCollectible", "collectible_id": uid0})
    check("wear: own gift accepted", err_of(r) is None and getattr(r, "_", "") == "boolTrue")
    u = (await call(ca, "users.getUsers", id=[{"_": "inputUserSelf"}])).data[0]
    check("wear: user.emoji_status is emojiStatusCollectible (survives reload: stored in DB)", u.emoji_status._ == "emojiStatusCollectible" and u.emoji_status.collectible_id == uid0 and u.emoji_status.slug == rows[0]["slug"])
    cs = await call(ca, "account.getCollectibleEmojiStatuses", hash=0)
    check("getCollectibleEmojiStatuses lists owned gifts", len(cs.statuses) == 3 and cs.statuses[0]._ == "emojiStatusCollectible")
    r = await call(ca, "account.updateColor", for_profile=True, color={"_": "inputPeerColorCollectible", "collectible_id": uid0})
    check("profile cover: own gift accepted", getattr(r, "_", "") == "boolTrue")
    u = (await call(ca, "users.getUsers", id=[{"_": "inputUserSelf"}])).data[0]
    check("profile cover: user.profile_color is peerColorCollectible", u.profile_color._ == "peerColorCollectible" and u.profile_color.collectible_id == uid0)
    check("profile cover: foreign gift -> COLLECTIBLE_INVALID", err_of(await call(ca, "account.updateColor", for_profile=True, color={"_": "inputPeerColorCollectible", "collectible_id": 999})) == "COLLECTIBLE_INVALID")
    await call(ca, "account.updateEmojiStatus", emoji_status={"_": "emojiStatusEmpty"})
    u = (await call(ca, "users.getUsers", id=[{"_": "inputUserSelf"}])).data[0]
    check("wear: removing the status clears it", getattr(u, "emoji_status", None) is None)
    await call(ca, "account.updateEmojiStatus", emoji_status={"_": "inputEmojiStatusCollectible", "collectible_id": uid0})
    check("no gifts: STARGIFT_CRAFT_INVALID", err_of(await call(ca, "payments.craftStarGift", stargift=[])) == "STARGIFT_CRAFT_INVALID")
    check("5 gifts: STARGIFT_CRAFT_INVALID", err_of(await call(ca, "payments.craftStarGift", stargift=[sg(rows[0])] * 5)) == "STARGIFT_CRAFT_INVALID")
    db.get_conn().execute("UPDATE saved_gifts SET resell_stars=200 WHERE id=?", (rows[2]["id"],)); db.get_conn().commit()
    check("listed gift refused", err_of(await call(ca, "payments.craftStarGift", stargift=[sg(rows[0]), sg(rows[2])])) == "STARGIFT_RESELL_LISTED")
    db.get_conn().execute("UPDATE saved_gifts SET resell_stars=0 WHERE id=?", (rows[2]["id"],)); db.get_conn().commit()
    r = await call(ca, "payments.craftStarGift", stargift=[sg(rows[0]), sg(rows[1])])
    check("craft succeeds (chance 100%)", err_of(r) is None)
    left = db.get_conn().execute("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND gift_id=?", (a["id"], gid)).fetchone()[0]
    check("2 burnt, 1 crafted: 3 -> 2 gifts", left == 2)
    check("burnt gift is gone", db.get_conn().execute("SELECT 1 FROM saved_gifts WHERE id=?", (rows[0]["id"],)).fetchone() is None)
    new = db.get_conn().execute("SELECT * FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND id NOT IN (?,?,?)", (a["id"], rows[0]["id"], rows[1]["id"], rows[2]["id"])).fetchone()
    check("new gift has its own slug and number", new is not None and new["slug"] and new["num"] > 3)
    # a single gift is a valid craft (official API: 1 to 4 gifts)
    gifts.CRAFT_CHANCE_PER_GIFT = 0.0
    r = await call(ca, "payments.craftStarGift", stargift=[sg(db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rows[2]["id"],)).fetchone())])
    check("one gift is accepted (burnt, chance 0 -> fail update)", err_of(r) is None and any(getattr(u, "_", "") == "updateStarGiftCraftFail" for u in (getattr(r, "updates", None) or [])))
    rid = gifts.give_gift(a["id"], gid); rr = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()
    rr = gifts.upgrade_gift(rr, a["id"]); db.get_conn().execute("UPDATE saved_gifts SET can_transfer_at=0 WHERE id=?", (rr["id"],)); db.get_conn().commit()
    rr = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rr["id"],)).fetchone()
    r = await call(ca, "payments.craftStarGift", stargift=[sg(new), sg(rr)])
    left = db.get_conn().execute("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND gift_id=?", (a["id"], gid)).fetchone()[0]
    check("failed craft burns the gifts, gives nothing", err_of(r) is None and left == 0)
    # --- mixed collections + what the client sees (service message craft=True / updateStarGiftCraftFail)
    gid2 = gifts.add_gift("Craftable2", 10, upgrade_stars=5, supply=50)
    mixed = []
    for g_ in (gid, gid2, gid, gid2):
        rid = gifts.give_gift(a["id"], g_)
        r = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()
        mixed.append(gifts.upgrade_gift(r, a["id"]))
    def names(r):
        d = r if isinstance(r, dict) else r.to_dict() if hasattr(r, "to_dict") else {}
        return _j.dumps(d, default=str)
    gifts.CRAFT_CHANCE_PER_GIFT = 1.0
    r = await call(ca, "payments.craftStarGift", stargift=[sg(x) for x in mixed])
    check("mixed collections accepted", err_of(r) is None)
    nm = db.get_conn().execute("SELECT * FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND gift_id IN (?,?)", (a["id"], gid, gid2)).fetchall()
    check("mixed craft: 4 burnt, 1 new unique gift", len(nm) == 1 and nm[0]["gift_id"] in (gid, gid2))
    ups = getattr(r, "updates", None) or []
    msgs = [u for u in ups if getattr(u, "_", "") == "updateNewMessage"]
    check("success: updates carry the new gift message with craft=True",
          msgs and msgs[0].message.action._ == "messageActionStarGiftUnique" and msgs[0].message.action.craft)
    gifts.CRAFT_CHANCE_PER_GIFT = 0.0
    again = []
    for g_ in (gid, gid2):
        rid = gifts.give_gift(a["id"], g_)
        rr = db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()
        again.append(gifts.upgrade_gift(rr, a["id"]))
    r = await call(ca, "payments.craftStarGift", stargift=[sg(x) for x in again])
    ups = getattr(r, "updates", None) or []
    check("failure: updates carry updateStarGiftCraftFail", any(getattr(u, "_", "") == "updateStarGiftCraftFail" for u in ups))
    # --- ready-made unique gifts whose collection is not in star_gifts (grant_saved_gift) must not fail with STARGIFT_CRAFT_INVALID
    gifts.CRAFT_CHANCE_PER_GIFT = 1.0
    rids = []
    for k in range(2):
        rawg = {"_": "starGiftUnique", "id": 880000 + k, "gift_id": 999999, "title": "Orphan", "slug": f"orphan-{k + 1}", "num": k + 1,
                "availability_issued": 2, "availability_total": 2, "attributes": []}
        rids.append(pext.grant_saved_gift(a["id"], rawg))
    db.get_conn().execute("UPDATE saved_gifts SET can_transfer_at=0 WHERE id IN (?,?)", tuple(rids)); db.get_conn().commit()
    rrows = [db.get_conn().execute("SELECT * FROM saved_gifts WHERE id=?", (i,)).fetchone() for i in rids]
    r = await call(ca, "payments.craftStarGift", stargift=[sg(x) for x in rrows])
    check("craft of gifts without a star_gifts row works", err_of(r) is None)
    left = db.get_conn().execute("SELECT * FROM saved_gifts WHERE owner_id=? AND gift_id=999999", (a["id"],)).fetchall()
    check("... 2 burnt, 1 crafted with a fresh slug", len(left) == 1 and left[0]["slug"] not in ("orphan-1", "orphan-2"))
    print(f"{sum(ok)}/{len(ok)} passed"); sys.exit(0 if all(ok) else 1)
asyncio.run(run())
