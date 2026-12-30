"""TL layer 232: overlay integrity + real handlers (no-paid tokens, share themes, gift <-> NFT, wallet card). Run: python3 tools/run_tests.py layer232"""
import asyncio
import json
import re
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from velkryn.tl import TL  # noqa: E402
from velkryn.tl.generated import LAYER_VARIANTS, LAYER_NEW_NAMES  # noqa: E402
from velkryn.tl.layers import effective_layer  # noqa: E402

fails = []


def check(name, ok):
    print(f"[{'OK  ' if ok else 'FAIL'}] {name}")
    if not ok:
        fails.append(name)


tl = (ROOT / "tools/resources/layer232.tl").read_text(encoding="utf-8")
names = [m.group(1) for m in (re.match(r"^(\S+?)#", l) for l in tl.splitlines()) if m]
reg = set(LAYER_NEW_NAMES[232]) | set(LAYER_VARIANTS[232])
check("layer232.tl has 31 definitions, all registered", len(names) == 31 and all(n in reg for n in names))
check("effective_layer(232)==232", effective_layer(232) == 232 and effective_layer(240) == 233)

import velkryn.db as db  # noqa: E402
db.DB_PATH = Path(tempfile.gettempdir()) / "velkryn_layer232_smoke_test.sqlite3"
db.DB_PATH.unlink(missing_ok=True)
import velkryn.methods.messages.layer231 as l231  # noqa: E402
import velkryn.methods.messages.layer232 as l232  # noqa: E402

c = db.get_conn()
c.executescript("""
CREATE TABLE IF NOT EXISTS saved_gifts (id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL, from_id INTEGER, date INTEGER NOT NULL,
  gift TEXT NOT NULL, gift_id INTEGER NOT NULL DEFAULT 0, is_unique INTEGER NOT NULL DEFAULT 0, slug TEXT, message TEXT, name_hidden INTEGER NOT NULL DEFAULT 0,
  unsaved INTEGER NOT NULL DEFAULT 0, convert_stars INTEGER NOT NULL DEFAULT 0, upgrade_stars INTEGER NOT NULL DEFAULT 0, can_upgrade INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0, pin_order INTEGER NOT NULL DEFAULT 0, resell_stars INTEGER NOT NULL DEFAULT 0, limited INTEGER NOT NULL DEFAULT 0, msg_id INTEGER);
CREATE TABLE IF NOT EXISTS gift_collection_items (owner_id INTEGER NOT NULL, collection_id INTEGER NOT NULL, gift_row INTEGER NOT NULL, pos INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS no_paid_exceptions (owner_id INTEGER NOT NULL, parent_id INTEGER NOT NULL DEFAULT 0, user_id INTEGER NOT NULL, PRIMARY KEY (owner_id, parent_id, user_id));
""")
H = {}
CHAINS = {}
N = lambda **kw: types.SimpleNamespace(**kw)
pilt = types.SimpleNamespace(on_message=lambda n: (lambda f: CHAINS.setdefault(n, []).append(f) or f), handlers=CHAINS)
USERS = {7: {"id": 7, "username": "alice"}, 8: {"id": 8, "username": "bob"}}
cur = {"id": 7}
helpers = types.SimpleNamespace(
    current_user=lambda cl: USERS[cur["id"]], AUTH_KEY_UNREGISTERED="unauth",
    resolve_input_user=lambda inp, me: USERS.get(getattr(inp, "user_id", None)),
    resolve_input_peer=lambda p, me, allow_private=False: ("user", USERS[getattr(p, "user_id", me["id"])]),
    users_tl_for_ids=lambda ids, me: [], resolve_input_channel=lambda *a: None)
l231.register(pilt, helpers)
CHAINS["users.getFullUser"] = [lambda client, request, sid: asyncio.sleep(0, N(full_user=N(id=7)))]     # stand-in for the real handler
l232.register(pilt, helpers)
call = lambda n, **kw: asyncio.run(CHAINS[n][0](None, types.SimpleNamespace(obj=N(**kw)), 0))

# ---- no-paid tokens
t1 = call("contacts.exportNoPaidMessagesToken")
t2 = call("contacts.exportNoPaidMessagesToken")
check("export: permanent token is stable", t1["token"] == t2["token"] and "/nopaid/" in t1["url"])
check("revoke gives a new token", call("contacts.exportNoPaidMessagesToken", revoke=True)["token"] != t1["token"])
tmp = call("contacts.exportNoPaidMessagesToken", temporary=True)
check("temporary token has expires", tmp.get("expires", 0) > 0)
cur["id"] = 8
check("import: wrong token rejected", call("contacts.importNoPaidMessagesToken", user_id=N(user_id=7), token="zz")["error_message"] == "TOKEN_INVALID")
cur["id"] = 7
good = call("contacts.exportNoPaidMessagesToken")["token"]
cur["id"] = 8
r = call("contacts.importNoPaidMessagesToken", user_id=N(user_id=7), token=good)
check("import: exception added", c.execute("SELECT 1 FROM no_paid_exceptions WHERE owner_id=7 AND user_id=8").fetchone() is not None or r.get("_") == "rpc_error" and False)
cur["id"] = 7

# ---- share themes
bd = call("messages.getShareThemeBackdrops", hash=0)
check("backdrops list", bd["_"] == "shareThemeBackdrops" and len(bd["backdrops"]) >= 8)
check("backdrops notModified", call("messages.getShareThemeBackdrops", hash=bd["hash"])["_"] == "shareThemeBackdropsNotModified")
selfp = N(_="inputPeerSelf")
check("set emoji theme", call("messages.setShareTheme", peer=selfp, theme=N(_="shareThemeEmojiBackdrop", backdrop_id=3, emojis=[N(_="reactionEmoji", emoticon="🔥")]))["_"] == "boolTrue")
check("theme row stored", c.execute("SELECT backdrop_id FROM share_themes WHERE peer_id=7").fetchone()[0] == 3)
check("bad backdrop rejected", call("messages.setShareTheme", peer=selfp, theme=N(_="shareThemeEmojiBackdrop", backdrop_id=999, emojis=[]))["error_message"] == "BACKDROP_INVALID")
st = l232  # noqa
check("default clears theme", call("messages.setShareTheme", peer=selfp, theme=N(_="shareThemeDefault"))["_"] == "boolTrue"
      and c.execute("SELECT 1 FROM share_themes").fetchone() is None)

# ---- gift <-> NFT + wallet card
import base64  # noqa: E402
import hashlib  # noqa: E402
c.execute("CREATE TABLE IF NOT EXISTS user_passwords (user_id INTEGER PRIMARY KEY)")
c.execute("INSERT INTO saved_gifts (owner_id, date, gift, gift_id, is_unique, slug) VALUES (7, 1, ?, 5, 1, 'Cat-1')", (json.dumps({"title": "Cat", "num": 1, "gift_id": 5}),))
c.execute("INSERT INTO wallet_accounts (user_id, address, public_key, balance) VALUES (7, ?, ?, 1000000000)", (l231.wc.friendly_encode(0, b"\1" * 32), b"\1" * 32))
c.commit()
isg = N(_="inputSavedStarGiftSlug", slug="Cat-1")
wd = lambda tok: call("payments.withdrawStarGift", stargift=isg, tmp_password=tok, keep_on_profile=False)
check("withdraw needs 2FA", wd(b"x" * 32)["error_message"] == "PASSWORD_MISSING")
c.execute("INSERT INTO user_passwords (user_id) VALUES (7)")
check("withdraw rejects an unknown tmp_password", wd(b"x" * 32)["error_message"] == "TMP_PASSWORD_INVALID")
good_tmp = b"t" * 32
c.execute("INSERT INTO tmp_passwords (user_id, token, valid_until) VALUES (7, ?, ?)", (good_tmp, 2**31 - 1))
c.execute("INSERT INTO tmp_passwords (user_id, token, valid_until) VALUES (7, ?, 1)", (b"e" * 32,))
check("expired tmp_password rejected", wd(b"e" * 32)["error_message"] == "TMP_PASSWORD_INVALID")
check("withdraw", wd(good_tmp)["_"] == "boolTrue")
nft = c.execute("SELECT * FROM wallet_nfts WHERE user_id=7").fetchone()
check("NFT created from the gift", nft is not None and nft["gift_row"] == 1 and c.execute("SELECT withdrawn, unsaved FROM saved_gifts").fetchone()[0] == nft["address"])
check("second withdraw rejected", wd(good_tmp)["error_message"] == "STARGIFT_ALREADY_WITHDRAWN")
cs = call("wallet.setCardStickers", stickers=[N(nft_address=nft["address"], coordinates=N(x=1.0, y=2.0, w=3.0, h=4.0, rotation=0.0, radius=None))], bg_nft_address=nft["address"])
check("setCardStickers returns card with stickers", getattr(cs, "_", cs.get("_") if isinstance(cs, dict) else None) == "wallet.card")
check("setCardStickers rejects foreign NFT", call("payments.displayStarGift", slug="nope")["error_message"] == "SLUG_INVALID"
      and call("wallet.setCardStickers", stickers=[N(nft_address="nope", coordinates=N(x=1.0, y=2.0, w=3.0, h=4.0, rotation=0.0, radius=None))])["error_message"] == "NFT_ADDRESS_INVALID")
check("display re-shows the gift", call("payments.displayStarGift", slug="Cat-1")["_"] == "boolTrue" and c.execute("SELECT unsaved FROM saved_gifts").fetchone()[0] == 0)

# deposit: payload is a real TEP-62 transfer body; the gift returns only after the signed message reaches toncenter.sendBoc
dp = call("payments.depositStarGift", slug="Cat-1", hide_sender=True)
wcore = l231.wc
body = wcore.parse_boc(dp["payload"])
tr = wcore.parse_nft_transfer(body)
check("deposit payload is an NFT transfer body to the deposit address", dp["_"] == "payments.starGiftDepositPayload" and dp["nft_address"] == nft["address"]
      and tr is not None and tr["new_owner"][1] == hashlib.sha256(b"velkryn-gift-deposit").digest())
check("gift is still withdrawn before the transfer is sent", c.execute("SELECT withdrawn FROM saved_gifts").fetchone()[0] is not None)


def wallet_msg(dest_addr, value, body_cell, valid_until=2**31 - 1, seqno=1):
    """Signed-looking wallet v4R2 external message with one internal message (signature is not checked: key_client=0)."""
    def bits(v, n):
        return (v, n)
    # internal message: int_msg_info$0 ihr_disabled bounce bounced src(none) dest value ... body in a ref
    dh = wcore.addr_hash(dest_addr)
    parts = [(0, 1), (1, 1), (1, 1), (0, 1), (0, 2), ((0b10 << 265) | int.from_bytes(dh, "big"), 267)]
    gl = (value.bit_length() + 7) // 8
    parts += [(gl, 4), (value, gl * 8), (0, 1), (0, 4), (0, 4), (0, 64), (0, 32), (0, 1), (1, 1)]
    v, n = 0, 0
    for val, k in parts:
        v, n = (v << k) | val, n + k
    pad = (-n) % 8
    internal = wcore.Cell((v << pad).to_bytes((n + pad) // 8, "big"), n, [body_cell])
    payload = (b"\0" * 64) + (698983191).to_bytes(4, "big") + valid_until.to_bytes(4, "big") + seqno.to_bytes(4, "big") + b"\0" + b"\3"
    ext_body = wcore.Cell(payload, len(payload) * 8, [internal])
    ext = (0b10 << 0)  # ext_in_msg_info$10 src none(00) dest none(00) import_fee 0 (grams len 0000) no init(0) body in ref(1)
    ebits = [(0b10, 2), (0, 2), (0, 2), (0, 4), (0, 1), (1, 1)]
    v, n = 0, 0
    for val, k in ebits:
        v, n = (v << k) | val, n + k
    pad = (-n) % 8
    return wcore.serialize_boc(wcore.Cell((v << pad).to_bytes((n + pad) // 8, "big"), n, [ext_body]))


def send_boc(raw, ep="/api/v2/sendBoc"):
    return call("toncenter.performApiRequest", endpoint=ep, query="", post=True, payload=json.dumps({"boc": base64.b64encode(raw).decode()}))


try:
    wrong = wallet_msg(nft["address"], 10**8, wcore.nft_transfer_body(1, b"\2" * 32, None, 1, b"nope"))
    r = send_boc(wrong)
    check("a transfer that is not our deposit is not completed", c.execute("SELECT withdrawn FROM saved_gifts").fetchone()[0] is not None)
except Exception as ex:  # forwarded to the real toncenter, which is unreachable here
    check("a transfer that is not our deposit is forwarded, not completed", c.execute("SELECT withdrawn FROM saved_gifts").fetchone()[0] is not None)
good = wallet_msg(nft["address"], dp["amount"], body)
bal0 = c.execute("SELECT balance FROM wallet_accounts WHERE user_id=7").fetchone()[0]
r = send_boc(good, "/api/v2/sendBocReturnHash")
ok = isinstance(r, dict) and r.get("_") == "toncenter.apiResponse" or getattr(r, "_", "") == "toncenter.apiResponse"
check("signed deposit transfer accepted via sendBocReturnHash", ok)
check("gift is back, NFT gone, fee charged", c.execute("SELECT withdrawn, name_hidden FROM saved_gifts").fetchone()[:] == (None, 1)
      and c.execute("SELECT 1 FROM wallet_nfts").fetchone() is None
      and c.execute("SELECT balance FROM wallet_accounts WHERE user_id=7").fetchone()[0] == bal0 - dp["amount"])
bal1 = c.execute("SELECT balance FROM wallet_accounts WHERE user_id=7").fetchone()[0]
send_boc(good)
check("replaying the same message changes nothing", c.execute("SELECT balance FROM wallet_accounts WHERE user_id=7").fetchone()[0] == bal1)
check("delete burns the gift", call("payments.deleteStarGift", stargift=isg)["_"] == "boolTrue" and c.execute("SELECT 1 FROM saved_gifts").fetchone() is None)

# ---- regressions (security audit of layer 232)
import velkryn.methods.payments.gifts as gifts_mod  # noqa: E402
for alt in ("ALTER TABLE saved_gifts ADD COLUMN can_transfer_at INTEGER NOT NULL DEFAULT 0",):
    try:
        c.execute(alt)
    except Exception:
        pass
c.execute("INSERT INTO saved_gifts (owner_id, date, gift, gift_id, is_unique, slug) VALUES (7, 1, ?, 5, 1, 'Dog-2')", (json.dumps({"title": "Dog", "num": 2, "gift_id": 5}),))
c.commit()
isg2 = N(_="inputSavedStarGiftSlug", slug="Dog-2")
tmp2 = b"u" * 32
c.execute("INSERT OR REPLACE INTO tmp_passwords (user_id, token, valid_until) VALUES (7, ?, ?)", (tmp2, 2**31 - 1))
c.execute("UPDATE saved_gifts SET can_transfer_at=? WHERE slug='Dog-2'", (2**31 - 1,))
c.commit()
check("withdraw honours the transfer cooldown", call("payments.withdrawStarGift", stargift=isg2, tmp_password=tmp2)["error_message"].startswith("STARGIFT_TRANSFER_TOO_EARLY_"))
c.execute("UPDATE saved_gifts SET can_transfer_at=0 WHERE slug='Dog-2'")
c.commit()
check("withdraw with a live password", call("payments.withdrawStarGift", stargift=isg2, tmp_password=tmp2)["_"] == "boolTrue")
check("tmp_password is one-shot", c.execute("SELECT 1 FROM tmp_passwords WHERE token=?", (tmp2,)).fetchone() is None)
row2 = c.execute("SELECT * FROM saved_gifts WHERE slug='Dog-2'").fetchone()
for nm, fn in (("transfer", lambda: gifts_mod._move(row2, {"id": 8}, 0)), ("set_price", lambda: gifts_mod.set_price(row2, 1000)),
               ("transfer_gift", lambda: gifts_mod.transfer_gift(row2, 7, 8))):
    try:
        fn()
        check(f"withdrawn gift cannot be {nm}d/changed", False)
    except gifts_mod.GiftError as e:
        check(f"withdrawn gift is rejected by {nm}", str(e) == "STARGIFT_WITHDRAWN")
check("row still belongs to the withdrawer", c.execute("SELECT owner_id FROM saved_gifts WHERE slug='Dog-2'").fetchone()[0] == 7)

# deposit only for a gift that is really withdrawn
c.execute("INSERT INTO saved_gifts (owner_id, date, gift, gift_id, is_unique, slug) VALUES (7, 1, ?, 5, 1, 'Fox-3')", (json.dumps({"title": "Fox", "num": 3}),))
c.commit()
check("deposit of a gift that was never withdrawn is rejected", call("payments.depositStarGift", slug="Fox-3")["error_message"] == "SLUG_INVALID")

# a chat admin must not reach a USER's gift just because chat id == user id
import velkryn.db as _db  # noqa: E402
_orig_get_user, _orig_get_chat = _db.get_user, getattr(_db, "get_chat", None)
_db.get_user = lambda i: {"id": i} if i in (7, 8) else None
_db.get_chat = lambda i: {"id": i, "creator_id": 8} if i == 7 else None          # bob's chat has the same number as alice
cur["id"] = 8
check("chat id == user id does not grant access to the user's gift", call("payments.displayStarGift", slug="Fox-3")["error_message"] == "SLUG_INVALID"
      and call("payments.deleteStarGift", stargift=N(_="inputSavedStarGiftSlug", slug="Fox-3"))["error_message"] == "SAVED_ID_INVALID"
      and c.execute("SELECT 1 FROM saved_gifts WHERE slug='Fox-3'").fetchone() is not None)
# share theme with somebody else's gift is refused
check("share theme with a foreign gift refused", call("messages.setShareTheme", peer=N(_="inputPeerSelf"), theme=N(_="inputShareThemeGift", stargift=N(_="inputSavedStarGiftSlug", slug="Fox-3")))["error_message"] == "SAVED_ID_INVALID")
_db.get_user, _db.get_chat = _orig_get_user, _orig_get_chat
cur["id"] = 7

# temp tokens are capped
codes = [call("contacts.exportNoPaidMessagesToken", temporary=True) for _ in range(30)]
check("temporary tokens are capped", any(x.get("error_message") == "TOKENS_TOO_MUCH" for x in codes))

# wallet card: strangers never see the balance, and nothing at all unless the owner published a card
c.execute("DELETE FROM wallet_cards")
c.commit()
cur["id"] = 8
res = call("users.getFullUser")
check("stranger sees no wallet card of a user who has not published one", getattr(res.full_user, "wallet_card", None) is None)
c.execute("INSERT INTO wallet_cards (user_id, bg_nft, stickers) VALUES (7, NULL, '[]')")
c.commit()
res = call("users.getFullUser")
wcard = getattr(res.full_user, "wallet_card", None)
check("stranger sees a published card without balance", wcard is not None and getattr(wcard, "balance", 1) == 0)
cur["id"] = 7
res = call("users.getFullUser")
check("owner sees own balance", getattr(res.full_user, "wallet_card", None) is not None and res.full_user.wallet_card.balance > 0)
print("FAILED" if fails else "ALL OK")
sys.exit(1 if fails else 0)
