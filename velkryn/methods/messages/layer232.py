"""TL layer 232 (schema: tools/resources/layer232.tl, delta over 231; full official schema: api_layer_232.tl).

Changed (base) - implemented, same handlers:
  payments.getStarGiftWithdrawalUrl(tmp_password)   payments_final.py (new id; `password` SRP -> `tmp_password`, the handler never used it)
  channel.pinned_msg_id, messageReplyHeader.quote_rich, inputReplyToMessage.quote_rich   optional fields (new ids; not set)
  channelFull.share_theme / userFull.share_theme / userFull.wallet_card   filled by wrappers of channels.getFullChannel / users.getFullUser
  wallet.nftItem.gift                                filled by wallet.getNfts for NFTs that came from a Telegram gift
  updates.getDifference                              already present (same id), nothing to do

New - all REAL (no stubs):
  contacts.exportNoPaidMessagesToken / importNoPaidMessagesToken   token (permanent or temporary) that lets its user write to the owner for
      free: importing adds a no_paid_exceptions row and a messageActionNoPaidMessagesTokenUsed service message (table no_paid_tokens).
  messages.setShareTheme / getShareThemeBackdrops   profile "share card" theme of self / of a channel (default, emoji + backdrop,
      or a unique gift); backdrops list is built in (table share_themes).
  payments.withdrawStarGift / depositStarGift / displayStarGift / deleteStarGift   custodial model: withdrawing (needs 2FA + a tmp_password issued by
      account.getTmpPassword, stored in tmp_passwords) turns a unique gift into an NFT in the user's internal TON wallet (wallet_nfts.gift_row,
      saved_gifts.withdrawn - it cannot be sent / sold / listed meanwhile). depositStarGift returns a real TEP-62 transfer body (BOC) + the TON amount
      to attach; the gift comes back only when the client submits the signed wallet message that sends it to the deposit address (toncenter
      sendBoc / sendBocReturnHash / v3 message, intercepted in toncenter.performApiRequest: signature, valid_until, replay, balance are checked).
      display re-shows it on a profile, delete burns it.
  wallet.setCardStickers   stickers + background NFT of the user's wallet card (table wallet_cards); shown in userFull.wallet_card.
Env: VELKRYN_GIFT_DEPOSIT_ADDRESS (deposit account, default derived), VELKRYN_GIFT_DEPOSIT_FEE (nanoTON attached to the NFT transfer, default 50000000).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import zlib

import velkryn.db as db
from velkryn import wallet_core as wc
from velkryn.tl import TL


def _err(code, msg):
    return {"_": "rpc_error", "error_code": code, "error_message": msg}


def _k(row, key, default=None):
    try:
        v = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if v is None else v


# id, name, center, edge, pattern, text (RGB ints)
_BACKDROPS = [
    (1, "Ocean", 0x2E7DD1, 0x0B2E6B, 0x8CC4FF, 0xFFFFFF), (2, "Sunset", 0xFF9A5A, 0xB5390F, 0xFFD2A8, 0xFFFFFF),
    (3, "Forest", 0x4CAF6A, 0x14502B, 0xA6E3B8, 0xFFFFFF), (4, "Grape", 0xA855D6, 0x4A1275, 0xD9A6F5, 0xFFFFFF),
    (5, "Rose", 0xF06A8D, 0x8A1740, 0xFFB3C8, 0xFFFFFF), (6, "Graphite", 0x5B6470, 0x1D2229, 0xA4ACB8, 0xFFFFFF),
    (7, "Sand", 0xE3C58C, 0x8C6A2C, 0xFFF0CF, 0x3A2A08), (8, "Mint", 0x5CD6C0, 0x0F6B5D, 0xB8F5E9, 0x06332C),
    (9, "Crimson", 0xE0413A, 0x6E0F0B, 0xFFA9A3, 0xFFFFFF), (10, "Midnight", 0x3B3F9E, 0x0E0F3A, 0x9EA2FF, 0xFFFFFF),
    (11, "Lemon", 0xF5D93B, 0x9A7F00, 0xFFF5A8, 0x3A3000), (12, "Ice", 0xC9E8F7, 0x5E8FA8, 0xFFFFFF, 0x0C2A3A),
]
_BACKDROP_IDS = {b[0] for b in _BACKDROPS}
_BACKDROPS_HASH = zlib.crc32(json.dumps(_BACKDROPS).encode()) & 0x7FFFFFFF


CARD_TL = None                                                   # set by register(): card_tl(uid, viewer) - used by layer 233 widget queries


def register(pilt, helpers) -> None:
    unauth = helpers.AUTH_KEY_UNREGISTERED
    on = pilt.on_message
    cu = helpers.current_user
    conn = db.get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS no_paid_tokens (token TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
            expires INTEGER NOT NULL DEFAULT 0, permanent INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_no_paid_tokens_owner ON no_paid_tokens(owner_id);
        CREATE TABLE IF NOT EXISTS share_themes (peer_kind TEXT NOT NULL, peer_id INTEGER NOT NULL, kind TEXT NOT NULL,
            backdrop_id INTEGER, emojis TEXT, gift_row INTEGER, PRIMARY KEY (peer_kind, peer_id));
        CREATE TABLE IF NOT EXISTS wallet_cards (user_id INTEGER PRIMARY KEY, bg_nft TEXT, stickers TEXT NOT NULL DEFAULT '[]');
    """)
    for alt in ("ALTER TABLE saved_gifts ADD COLUMN withdrawn TEXT", "ALTER TABLE wallet_nfts ADD COLUMN gift_row INTEGER"):
        try:
            conn.execute(alt)
        except Exception:
            pass                                                 # column already there (or table not created yet - layer231 creates wallet_nfts)
    conn.commit()

    def _is_bot(me):
        return bool(_k(me, "bot", 0))

    def _with_client(name, allow_bot=False):
        def deco(fn):
            @on(name)
            async def handler(client, request, session_id):
                me = cu(client)
                if me is None:
                    return unauth
                if _is_bot(me) and not allow_bot:
                    return _err(400, "BOT_METHOD_INVALID")
                r = fn(me, request.obj, client)
                if hasattr(r, "__await__"):
                    r = await r
                return r
            return handler
        return deco

    OK = {"_": "boolTrue"}
    now = lambda: int(time.time())

    # ------------------------------------------------------------------ gifts helpers
    def _gift_mod():
        import velkryn.methods.payments.gifts as g
        return g

    def _chat_admin(chat_id, uid):
        try:
            return db.is_chat_admin(chat_id, uid)
        except Exception:
            return False

    def _owner_ok(row, me):
        if row["owner_id"] == me["id"]:
            return True
        try:
            import velkryn.methods.bots.bots as bots
            if bots.get_bot_owner(row["owner_id"]) == me["id"]:
                return True
        except Exception:
            pass
        # users and chats have separate id spaces: if a user with this id exists, the row is a user's gift and a chat admin
        # with the same numeric chat id must NOT gain access to it
        try:
            if db.get_user(row["owner_id"]) is not None:
                return False
        except Exception:
            return False
        c = db.get_chat(row["owner_id"]) if hasattr(db, "get_chat") else None
        return bool(c) and (c.get("creator_id") == me["id"] or _chat_admin(c["id"], me["id"]))

    def _saved_row(me, isg):
        t = getattr(isg, "_", "")
        row = None
        if t == "inputSavedStarGiftUser":
            row = (conn.execute("SELECT * FROM saved_gifts WHERE msg_id=? AND owner_id=?", (isg.msg_id, me["id"])).fetchone()
                   or conn.execute("SELECT * FROM saved_gifts WHERE msg_id IS NULL AND id=? AND owner_id=?", (isg.msg_id, me["id"])).fetchone())
        elif t == "inputSavedStarGiftChat":
            r = helpers.resolve_input_peer(isg.peer, me)
            if r is None:
                return None
            row = conn.execute("SELECT * FROM saved_gifts WHERE id=? AND owner_id=?", (isg.saved_id, r[1]["id"])).fetchone()
        elif t == "inputSavedStarGiftSlug":
            row = conn.execute("SELECT * FROM saved_gifts WHERE slug=?", (isg.slug,)).fetchone()
        if row is None or not _owner_ok(row, me):
            return None
        return row

    def _wallet(uid):
        return conn.execute("SELECT * FROM wallet_accounts WHERE user_id=?", (uid,)).fetchone()

    def _nft_address(slug):
        return wc.friendly_encode(0, hashlib.sha256(b"velkryn-gift-nft:" + str(slug).encode()).digest())

    # ------------------------------------------------------------------ contacts: no-paid-messages tokens
    def _token_url(me, token):
        return f"{os.environ.get('VELKRYN_TME', 'https://t.me').rstrip('/')}/nopaid/{token}"     # same shape as t.me/contact/<token>

    @_with_client("contacts.exportNoPaidMessagesToken")
    def export_token(me, o, client):
        revoke, temporary = bool(getattr(o, "revoke", None)), bool(getattr(o, "temporary", None))
        conn.execute("DELETE FROM no_paid_tokens WHERE owner_id=? AND expires>0 AND expires<?", (me["id"], now()))
        if temporary:
            if conn.execute("SELECT COUNT(*) FROM no_paid_tokens WHERE owner_id=? AND permanent=0", (me["id"],)).fetchone()[0] >= 20:
                return _err(400, "TOKENS_TOO_MUCH")
            token, expires = os.urandom(12).hex(), now() + int(os.environ.get("VELKRYN_NOPAID_TTL", "86400"))
            conn.execute("INSERT INTO no_paid_tokens (token, owner_id, expires, permanent, created) VALUES (?,?,?,0,?)",
                         (token, me["id"], expires, now()))
            conn.commit()
            return {"_": "exportedNoPaidMessagesToken", "token": token, "url": _token_url(me, token), "expires": expires}
        if revoke:
            conn.execute("DELETE FROM no_paid_tokens WHERE owner_id=? AND permanent=1", (me["id"],))
        r = conn.execute("SELECT token FROM no_paid_tokens WHERE owner_id=? AND permanent=1", (me["id"],)).fetchone()
        token = r["token"] if r else os.urandom(12).hex()
        if not r:
            conn.execute("INSERT INTO no_paid_tokens (token, owner_id, expires, permanent, created) VALUES (?,?,0,1,?)",
                         (token, me["id"], now()))
        conn.commit()
        return {"_": "exportedNoPaidMessagesToken", "token": token, "url": _token_url(me, token)}

    @_with_client("contacts.importNoPaidMessagesToken")
    async def import_token(me, o, client):
        target = helpers.resolve_input_user(o.user_id, me)
        if target is None:
            return _err(400, "USER_ID_INVALID")
        if target["id"] == me["id"] or _is_bot(target):
            return _err(400, "USER_ID_INVALID")
        token = str(o.token or "")
        r = conn.execute("SELECT * FROM no_paid_tokens WHERE token=? AND owner_id=?", (token, target["id"])).fetchone()
        if r is None or (r["expires"] and r["expires"] < now()):
            return _err(400, "TOKEN_INVALID")
        cur = conn.execute("INSERT OR IGNORE INTO no_paid_exceptions (owner_id, parent_id, user_id) VALUES (?,0,?)",
                           (target["id"], me["id"]))
        if r["expires"]:
            conn.execute("DELETE FROM no_paid_tokens WHERE token=?", (token,))      # temporary tokens are one-shot
        conn.commit()
        if cur.rowcount:
            try:
                import velkryn.methods.messages.messages_ext as mx
                svc = mx._add_service(me["id"], target["id"], None, "no_paid_token_used", {})
                await mx._sync(client, me, "user", target, [mx._new_msg_update(me, "user", target, svc)])
            except Exception:
                pass
        users = list(helpers.users_tl_for_ids([target["id"]], me))
        for u in users:
            if getattr(u, "id", None) == target["id"]:
                u.send_paid_messages_stars = None
                return u
        return users[0] if users else _err(400, "USER_ID_INVALID")

    # ------------------------------------------------------------------ share themes
    def _peer_key(me, peer):
        """InputPeer -> (kind, id, error): self or a channel the caller administers."""
        if getattr(peer, "_", "") == "inputPeerSelf":
            return "user", me["id"], None
        r = helpers.resolve_input_peer(peer, me)
        if r is None:
            return None, None, _err(400, "PEER_ID_INVALID")
        if r[0] == "user":
            return ("user", me["id"], None) if r[1]["id"] == me["id"] else (None, None, _err(400, "PEER_ID_INVALID"))
        c = r[1]
        if c.get("creator_id") != me["id"] and not _chat_admin(c["id"], me["id"]):
            return None, None, _err(403, "CHAT_ADMIN_REQUIRED")
        return "chat", c["id"], None

    @_with_client("messages.setShareTheme")
    def set_share_theme(me, o, client):
        kind, pid, e = _peer_key(me, o.peer)
        if e:
            return e
        t, name = o.theme, getattr(o.theme, "_", "")
        if name == "shareThemeDefault":
            conn.execute("DELETE FROM share_themes WHERE peer_kind=? AND peer_id=?", (kind, pid))
        elif name == "shareThemeEmojiBackdrop":
            bid = getattr(t, "backdrop_id", None)
            if bid is not None and bid not in _BACKDROP_IDS:
                return _err(400, "BACKDROP_INVALID")
            emojis = []
            for r in (getattr(t, "emojis", None) or [])[:10]:
                if getattr(r, "_", "") == "reactionEmoji":
                    if not isinstance(r.emoticon, str) or not 0 < len(r.emoticon) <= 32:
                        return _err(400, "REACTION_INVALID")
                    emojis.append({"e": r.emoticon})
                elif getattr(r, "_", "") == "reactionCustomEmoji":
                    emojis.append({"d": int(r.document_id)})
                else:
                    return _err(400, "REACTION_INVALID")
            conn.execute("INSERT OR REPLACE INTO share_themes (peer_kind, peer_id, kind, backdrop_id, emojis, gift_row) VALUES (?,?,?,?,?,NULL)",
                         (kind, pid, "emoji", bid, json.dumps(emojis)))
        elif name == "inputShareThemeGift":
            row = _saved_row(me, t.stargift)
            if row is None:
                return _err(400, "SAVED_ID_INVALID")
            if not row["is_unique"]:
                return _err(400, "STARGIFT_NOT_UNIQUE")
            if row["owner_id"] != pid:
                return _err(400, "SAVED_ID_INVALID")
            conn.execute("INSERT OR REPLACE INTO share_themes (peer_kind, peer_id, kind, backdrop_id, emojis, gift_row) VALUES (?,?,?,NULL,NULL,?)",
                         (kind, pid, "gift", row["id"]))
        else:
            return _err(400, "THEME_INVALID")
        conn.commit()
        return OK

    @on("messages.getShareThemeBackdrops")
    async def get_backdrops(client, request, session_id):
        if cu(client) is None:
            return unauth
        if getattr(request.obj, "hash", 0) == _BACKDROPS_HASH:
            return {"_": "shareThemeBackdropsNotModified"}
        return {"_": "shareThemeBackdrops", "hash": _BACKDROPS_HASH, "backdrops": [
            {"_": "shareThemeBackdropOption", "backdrop_id": b[0], "name": b[1], "center_color": b[2], "edge_color": b[3],
             "pattern_color": b[4], "text_color": b[5]} for b in _BACKDROPS]}

    def share_theme_tl(kind, pid):
        r = conn.execute("SELECT * FROM share_themes WHERE peer_kind=? AND peer_id=?", (kind, pid)).fetchone()
        if r is None:
            return None
        if r["kind"] == "gift":
            g = conn.execute("SELECT * FROM saved_gifts WHERE id=?", (r["gift_row"],)).fetchone()
            if g is None or g["owner_id"] != pid:        # the gift changed hands (or was never the peer's): do not show it
                return None
            return TL.from_dict({"_": "shareThemeGift", "stargift": _gift_mod().gift_tl_for_row(g)})
        d = {"_": "shareThemeEmojiBackdrop"}
        if r["backdrop_id"] is not None:
            d["backdrop_id"] = r["backdrop_id"]
        em = json.loads(r["emojis"] or "[]")
        if em:
            d["emojis"] = [TL.from_dict({"_": "reactionEmoji", "emoticon": x["e"]} if "e" in x
                                         else {"_": "reactionCustomEmoji", "document_id": x["d"]}) for x in em]
        return TL.from_dict(d)

    # ------------------------------------------------------------------ wallet NFTs / card
    def nft_item_tl(r):
        it = {"_": "wallet.nftItem", "address": r["address"], "owner_address": r["owner_address"], "index": r["idx"]}
        for src, dst in (("collection_address", "collection_address"), ("name", "name"), ("description", "description")):
            if r[src]:
                it[dst] = r[src]
        if r["image_url"]:
            it["image"] = {"_": "webDocumentNoProxy", "url": r["image_url"], "size": 0, "mime_type": "image/png", "attributes": []}
        gr = _k(r, "gift_row")
        if gr:
            g = conn.execute("SELECT * FROM saved_gifts WHERE id=?", (gr,)).fetchone()
            if g is not None:
                try:
                    it["gift"] = _gift_mod().gift_tl_for_row(g)
                except Exception:
                    pass
        return TL.from_dict(it)

    def card_tl(uid, viewer=None):
        """viewer=None / == uid: the owner. Anybody else sees a card only if the owner published one (setCardStickers) and never its balance."""
        acc, c = _wallet(uid), conn.execute("SELECT * FROM wallet_cards WHERE user_id=?", (uid,)).fetchone()
        if acc is None:
            return None
        own = viewer is None or viewer == uid
        if not own and c is None:
            return None
        d = {"_": "wallet.card", "address": acc["address"], "balance": int(acc["balance"] or 0) if own else 0}
        stickers = []
        if c is not None:
            for s in json.loads(c["stickers"] or "[]"):
                n = conn.execute("SELECT * FROM wallet_nfts WHERE user_id=? AND address=?", (uid, s["nft"])).fetchone()
                if n is not None:
                    stickers.append(TL.from_dict({"_": "wallet.cardSticker", "coordinates": TL.from_dict(dict(s["c"], _="mediaAreaCoordinates")),
                                                  "nft": nft_item_tl(n)}))
            if stickers:
                d["stickers"] = stickers
            if c["bg_nft"]:
                n = conn.execute("SELECT * FROM wallet_nfts WHERE user_id=? AND address=?", (uid, c["bg_nft"])).fetchone()
                if n is not None:
                    d["bg_nft_item"] = nft_item_tl(n)
        return TL.from_dict(d)

    global CARD_TL
    CARD_TL = card_tl

    @_with_client("wallet.setCardStickers")
    def set_card_stickers(me, o, client):
        if _wallet(me["id"]) is None:
            return _err(400, "WALLET_NOT_FOUND")
        items = list(o.stickers or [])
        if len(items) > 20:
            return _err(400, "STICKERS_TOO_MUCH")
        out = []
        for s in items:
            if not conn.execute("SELECT 1 FROM wallet_nfts WHERE user_id=? AND address=?", (me["id"], s.nft_address)).fetchone():
                return _err(400, "NFT_ADDRESS_INVALID")
            c = s.coordinates
            for k in ("x", "y", "w", "h", "rotation", "radius"):
                v = getattr(c, k, None)
                if v is not None and (not isinstance(v, (int, float)) or v != v or abs(v) > 1e6):
                    return _err(400, "COORDINATES_INVALID")
            out.append({"nft": s.nft_address, "c": {k: getattr(c, k) for k in ("x", "y", "w", "h", "rotation") if getattr(c, k, None) is not None}
                        | ({"radius": c.radius} if getattr(c, "radius", None) is not None else {})})
        bg = getattr(o, "bg_nft_address", None)
        if bg and not conn.execute("SELECT 1 FROM wallet_nfts WHERE user_id=? AND address=?", (me["id"], bg)).fetchone():
            return _err(400, "NFT_ADDRESS_INVALID")
        conn.execute("INSERT OR REPLACE INTO wallet_cards (user_id, bg_nft, stickers) VALUES (?,?,?)", (me["id"], bg or None, json.dumps(out)))
        conn.commit()
        return card_tl(me["id"])

    # ------------------------------------------------------------------ star gifts <-> TON NFTs
    conn.execute("CREATE TABLE IF NOT EXISTS tmp_passwords (user_id INTEGER NOT NULL, token BLOB NOT NULL, valid_until INTEGER NOT NULL, PRIMARY KEY (user_id, token))")

    def _tmp_password_error(me, o):
        """Withdrawal needs 2FA and a live tmp_password issued to this user by account.getTmpPassword."""
        try:
            has_2fa = db.get_password_row(me["id"]) is not None
        except Exception:
            has_2fa = False
        if not has_2fa:
            return _err(400, "PASSWORD_MISSING")
        tok = bytes(getattr(o, "tmp_password", b"") or b"")
        if not conn.execute("SELECT 1 FROM tmp_passwords WHERE user_id=? AND token=? AND valid_until>=?", (me["id"], tok, now())).fetchone():
            return _err(400, "TMP_PASSWORD_INVALID")
        return None

    @_with_client("payments.withdrawStarGift")
    def withdraw(me, o, client):
        row = _saved_row(me, o.stargift)
        if row is None:
            return _err(400, "SAVED_ID_INVALID")
        if not row["is_unique"]:
            return _err(400, "STARGIFT_NOT_UNIQUE")
        if _k(row, "withdrawn"):
            return _err(400, "STARGIFT_ALREADY_WITHDRAWN")
        if row["owner_id"] != me["id"]:
            return _err(400, "SAVED_ID_INVALID")
        e = _tmp_password_error(me, o)
        if e:
            return e
        acc = _wallet(me["id"])
        if acc is None:
            return _err(400, "WALLET_NOT_FOUND")
        ct = _k(row, "can_transfer_at", 0)
        if ct and ct > now():                                    # the transfer cooldown applies to leaving for the wallet too
            return _err(400, "STARGIFT_TRANSFER_TOO_EARLY_%d" % (ct - now()))
        g = json.loads(row["gift"])
        slug = row["slug"] or str(g.get("slug") or row["id"])
        addr = _nft_address(slug)
        title = g.get("title") or "Gift"
        num = g.get("num") or 0
        conn.execute("INSERT OR REPLACE INTO wallet_nfts (user_id, address, collection_address, owner_address, idx, name, description, image_url, attributes, gift_row) "
                     "VALUES (?,?,?,?,?,?,?,NULL,NULL,?)",
                     (me["id"], addr, wc.friendly_encode(0, hashlib.sha256(b"velkryn-gift-collection:" + str(g.get("gift_id") or row["gift_id"]).encode()).digest()),
                      acc["address"], str(num), f"{title} #{num}", "Telegram gift", row["id"]))
        keep = bool(getattr(o, "keep_on_profile", None))
        conn.execute("UPDATE saved_gifts SET withdrawn=?, unsaved=?, resell_stars=0, pinned=CASE WHEN ? THEN pinned ELSE 0 END WHERE id=?",
                     (addr, 0 if keep else 1, int(keep), row["id"]))
        conn.execute("DELETE FROM tmp_passwords WHERE user_id=? AND token=?", (me["id"], bytes(o.tmp_password)))   # one withdrawal per password
        try:                                                     # offers made for it can no longer be accepted: give the money back
            import velkryn.methods.payments.gift_market as gm
            for off in conn.execute("SELECT * FROM gift_offers WHERE saved_id=? AND status='pending'", (row["id"],)).fetchall():
                gm._refund_offer(off, "declined")
        except Exception:
            pass
        conn.commit()
        return OK

    conn.execute("CREATE TABLE IF NOT EXISTS gift_deposits (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, nft_address TEXT NOT NULL, gift_row INTEGER NOT NULL, "
                 "peer_id INTEGER NOT NULL, hide_sender INTEGER NOT NULL DEFAULT 0, amount INTEGER NOT NULL, expires INTEGER NOT NULL)")
    DEPOSIT_TTL = 3600

    def _deposit_hash():
        a = os.environ.get("VELKRYN_GIFT_DEPOSIT_ADDRESS")
        return (wc.addr_hash(a) if a else None) or hashlib.sha256(b"velkryn-gift-deposit").digest()

    def _deposit_fee():
        return int(os.environ.get("VELKRYN_GIFT_DEPOSIT_FEE", "50000000"))

    @_with_client("payments.depositStarGift")
    def deposit(me, o, client):
        peer = getattr(o, "peer", None)
        kind, pid, e = _peer_key(me, peer) if peer is not None else ("user", me["id"], None)
        if e:
            return e
        row = conn.execute("SELECT * FROM saved_gifts WHERE slug=?", (str(o.slug or ""),)).fetchone()
        nft = conn.execute("SELECT * FROM wallet_nfts WHERE user_id=? AND gift_row=?", (me["id"], row["id"])).fetchone() if row else None
        acc = _wallet(me["id"])
        if row is None or nft is None or acc is None:
            return _err(400, "SLUG_INVALID")
        if row["owner_id"] != me["id"] or _k(row, "withdrawn") != nft["address"]:
            return _err(400, "SLUG_INVALID")
        token = os.urandom(16)
        fee = _deposit_fee()
        conn.execute("DELETE FROM gift_deposits WHERE expires<? OR (user_id=? AND gift_row=?)", (now(), me["id"], row["id"]))
        conn.execute("INSERT INTO gift_deposits (token, user_id, nft_address, gift_row, peer_id, hide_sender, amount, expires) VALUES (?,?,?,?,?,?,?,?)",
                     (token.hex(), me["id"], nft["address"], row["id"], pid, 1 if getattr(o, "hide_sender", None) else 0, fee, now() + DEPOSIT_TTL))
        conn.commit()
        body = wc.nft_transfer_body(int.from_bytes(token[:8], "big"), _deposit_hash(), wc.addr_hash(acc["address"]), 1, token)
        return {"_": "payments.starGiftDepositPayload", "nft_address": nft["address"], "payload": wc.serialize_boc(body), "amount": fee}

    def _finish_deposit(d):
        """The signed transfer arrived: the NFT leaves the wallet and the gift returns to the account / channel."""
        row = conn.execute("SELECT * FROM saved_gifts WHERE id=?", (d["gift_row"],)).fetchone()
        if row is not None and (row["owner_id"] != d["user_id"] or _k(row, "withdrawn") != d["nft_address"]):
            row = None                                           # the gift is not (any more) this user's withdrawn gift: never resurrect it
        conn.execute("DELETE FROM wallet_nfts WHERE user_id=? AND address=?", (d["user_id"], d["nft_address"]))
        conn.execute("UPDATE wallet_cards SET bg_nft=NULL WHERE user_id=? AND bg_nft=?", (d["user_id"], d["nft_address"]))
        if row is not None:
            conn.execute("UPDATE saved_gifts SET withdrawn=NULL, owner_id=?, name_hidden=? WHERE id=?",
                         (d["peer_id"], 1 if d["hide_sender"] else _k(row, "name_hidden", 0), row["id"]))
            if d["peer_id"] != d["user_id"]:
                conn.execute("DELETE FROM share_themes WHERE kind='gift' AND gift_row=?", (row["id"],))
        conn.execute("DELETE FROM gift_deposits WHERE token=?", (d["token"],))

    def process_deposit_boc(me, raw):
        """Signed wallet external message (BOC). -> body_hash hex when it completed a pending gift deposit, None when it is not one
        (the caller forwards it), or an rpc_error dict when it is a deposit but invalid."""
        if not raw.startswith(wc.BOC_MAGIC):
            return None
        try:
            t = wc.decode_wallet_transfer(raw)
        except Exception:
            return None
        hit = None
        for m in t["messages"]:
            tr = wc.parse_nft_transfer(m["body"])
            if tr is None or tr["new_owner"] is None or tr["new_owner"][1] != _deposit_hash():
                continue
            for d in conn.execute("SELECT * FROM gift_deposits WHERE user_id=? AND expires>=?", (me["id"], now())).fetchall():
                if bytes.fromhex(d["token"]) in tr["forward_payload"] and wc.addr_hash(d["nft_address"]) == m["dest_hash"]:
                    hit = (d, m)
        if hit is None:
            return None
        d, m = hit
        acc = _wallet(me["id"])
        if acc is None:
            return _err(400, "WALLET_NOT_FOUND")
        if t["valid_until"] < now():
            return _err(400, "TRANSFER_EXPIRED")
        if acc["key_client"] and not wc.ed25519_verify(bytes(acc["public_key"]), t["signature"], t["signed_hash"]):
            return _err(400, "TRANSFER_SIGNATURE_INVALID")
        if m["value"] < d["amount"]:
            return _err(400, "TRANSFER_AMOUNT_INVALID")
        if len(t["messages"]) != 1:
            return _err(400, "TRANSFER_DATA_INVALID")
        if conn.execute("SELECT 1 FROM wallet_seen_msgs WHERE user_id=? AND body_hash=?", (me["id"], t["body_hash"])).fetchone():
            return _err(400, "TRANSFER_DUPLICATE")
        if not conn.execute("UPDATE wallet_accounts SET balance=balance-? WHERE user_id=? AND balance>=?", (m["value"], me["id"], m["value"])).rowcount:
            return _err(400, "WALLET_BALANCE_TOO_LOW")
        conn.execute("INSERT INTO wallet_seen_msgs (user_id, body_hash) VALUES (?,?)", (me["id"], t["body_hash"]))
        conn.execute("INSERT OR IGNORE INTO wallet_transactions (user_id, id, amount, fee, date, incoming, peer_address, comment, tx_hash, msg_hash, peer_user_id, gasless) "
                     "VALUES (?,?,?,?,?,0,?,?,?,?,NULL,0)", (me["id"], "g" + d["token"][:16], m["value"], 0, now(), d["nft_address"], "gift deposit",
                                                             os.urandom(32).hex(), t["body_hash"]))
        _finish_deposit(d)
        conn.commit()
        return t["body_hash"]

    def wrap_toncenter(orig):
        async def tc(client, request, session_id):
            me = cu(client)
            o = request.obj
            ep = (getattr(o, "endpoint", "") or "").strip()
            if me is not None and getattr(o, "post", False) and ep.rsplit("/", 1)[-1] in ("sendBoc", "sendBocReturnHash", "message") and getattr(o, "payload", None):
                try:
                    import base64
                    raw = base64.b64decode(json.loads(o.payload)["boc"])
                except Exception:
                    raw = b""
                r = process_deposit_boc(me, raw) if raw else None
                if isinstance(r, dict):
                    return r
                if r is not None:
                    last = ep.rsplit("/", 1)[-1]
                    if last == "message":
                        data = {"message_hash": r, "message_hash_norm": r}
                    elif last == "sendBocReturnHash":
                        data = {"ok": True, "result": {"@type": "raw.extMessageInfo", "hash": base64.b64encode(bytes.fromhex(r)).decode()}}
                    else:
                        data = {"ok": True, "result": {"@type": "ok"}}
                    return {"_": "toncenter.apiResponse", "response": {"_": "dataJSON", "data": json.dumps(data)}}
            return await orig(client, request, session_id)
        return tc

    @_with_client("payments.displayStarGift")
    def display(me, o, client):
        row = conn.execute("SELECT * FROM saved_gifts WHERE slug=?", (str(o.slug or ""),)).fetchone()
        if row is None or not _owner_ok(row, me):
            return _err(400, "SLUG_INVALID")
        peer = getattr(o, "peer", None)
        if peer is not None:
            kind, pid, e = _peer_key(me, peer)
            if e:
                return e
            if row["owner_id"] != pid and not (kind == "user" and _k(row, "withdrawn")):
                return _err(400, "PEER_ID_INVALID")
        conn.execute("UPDATE saved_gifts SET unsaved=0 WHERE id=?", (row["id"],))
        conn.commit()
        return OK

    @_with_client("payments.deleteStarGift")
    def delete(me, o, client):
        row = _saved_row(me, o.stargift)
        if row is None:
            return _err(400, "SAVED_ID_INVALID")
        conn.execute("DELETE FROM wallet_nfts WHERE gift_row=?", (row["id"],))
        conn.execute("DELETE FROM gift_collection_items WHERE gift_row=?", (row["id"],))
        conn.execute("DELETE FROM share_themes WHERE kind='gift' AND gift_row=?", (row["id"],))
        conn.execute("DELETE FROM gift_deposits WHERE gift_row=?", (row["id"],))
        try:
            import velkryn.methods.payments.gift_market as gm
            for off in conn.execute("SELECT * FROM gift_offers WHERE saved_id=? AND status='pending'", (row["id"],)).fetchall():
                gm._refund_offer(off, "declined")
        except Exception:
            pass
        conn.execute("DELETE FROM saved_gifts WHERE id=?", (row["id"],))
        conn.commit()
        return OK

    # ------------------------------------------------------------------ full user / full channel: share_theme, wallet_card
    def wrap_full_user(orig):
        async def full(client, request, session_id):
            res = await orig(client, request, session_id)
            if res is None or (res.get("_") if isinstance(res, dict) else getattr(res, "_", None)) == "rpc_error":
                return res
            res = TL.from_dict(res) if isinstance(res, dict) else res
            fu = getattr(res, "full_user", None)
            if fu is not None:
                try:
                    viewer = cu(client)
                    st, wc_ = share_theme_tl("user", fu.id), card_tl(fu.id, viewer["id"] if viewer else -1)
                    if st is not None:
                        fu.share_theme = st
                    if wc_ is not None:
                        fu.wallet_card = wc_
                except Exception:
                    pass
            return res
        return full

    def wrap_full_channel(orig):
        async def full(client, request, session_id):
            res = await orig(client, request, session_id)
            if res is None or (res.get("_") if isinstance(res, dict) else getattr(res, "_", None)) == "rpc_error":
                return res
            res = TL.from_dict(res) if isinstance(res, dict) else res
            fc = getattr(res, "full_chat", None)
            if fc is not None:
                try:
                    st = share_theme_tl("chat", fc.id)
                    if st is not None:
                        fc.share_theme = st
                except Exception:
                    pass
            return res
        return full

    for name, mk in (("users.getFullUser", wrap_full_user), ("channels.getFullChannel", wrap_full_channel),
                     ("toncenter.performApiRequest", wrap_toncenter)):
        chain = pilt.handlers.get(name) if hasattr(pilt, "handlers") else None
        if chain:
            chain[0] = mk(chain[0])
