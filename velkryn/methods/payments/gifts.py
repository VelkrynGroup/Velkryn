"""Star Gifts and Stars economy: the real logic behind payments.* gifts.

  catalogue    payments.getStarGifts (real list, hash / NotModified), checkCanSendGift; gifts are rows of
               ``star_gifts`` (limited ones have a supply that runs out); stickers are generated Lottie (.tgs)
               documents, so a fresh server shows a full shop.  ``add_gift`` / ``restock_gift`` for the operator.
  sending      getPaymentForm + sendStarsForm / sendPaymentForm with inputInvoiceStarGift: checks (premium-only,
               blocked, sold out, balance), debits the sender, takes one from the supply, puts the gift into the
               recipient's collection and posts a ``messageActionStarGift`` in their chat (live updates to both).
  recipient    saveStarGift / convertStarGift (Stars back, 90-day window) / upgradeStarGift
  upgrade      limited gifts become unique ``starGiftUnique`` (model + pattern + backdrop drawn by rarity, number,
               slug); paid at sending (include_upgrade), later by the owner (inputInvoiceStarGiftUpgrade /
               upgradeStarGift) or by the original sender (inputInvoiceStarGiftPrepaidUpgrade);
               inputInvoiceStarGiftDropOriginalDetails removes the "original details" attribute.
  unique       transferStarGift / inputInvoiceStarGiftTransfer (fee), updateStarGiftPrice (resale listing),
               inputInvoiceStarGiftResale (buyer pays, seller gets the share, ownership moves),
               getResaleStarGifts (filters / sorting / counters), getUniqueStarGiftValueInfo (from real sales)
  stars        inputInvoicePremiumGiftStars (Premium for a friend), Stars top-up and Stars gifts through the store
               purchase API (assignAppStoreTransaction / assignPlayMarketTransaction, receipt trusted like the
               Premium purchase; VELKRYN_STARS_STORE_TRUST=0 turns it off), ledger rows with gift / resale /
               premium metadata so the wallet history shows what each Star went to.

Operator API: ``add_gift``, ``restock_gift``, ``set_gift_sold_out``, ``give_gift`` (no payment), ``credit_stars`` in
payments.py.  Channel gifts: broadcast channels accept them (channelFull.stargifts_available). Not done: auctions, offers, crafting, Fragment / TON withdrawal.
"""
from __future__ import annotations

import gzip
import json
import math
import os
import random
import re
import secrets
import time
import zlib

from velkryn.tl import TL
import velkryn.db as db
import velkryn.methods.premium.premium as premium
import velkryn.methods.payments.payments as pay

err, g, _now, _q, _exec, _ok = pay.err, pay.g, pay._now, pay._q, pay._exec, pay._ok
from loguru import logger

_H = None
_DOC = None          # helpers.document_tl

DAY = 86400
CONVERT_WINDOW = int(os.environ.get("VELKRYN_GIFT_CONVERT_DAYS", "90")) * DAY   # 0 = no limit
TRANSFER_STARS = int(os.environ.get("VELKRYN_GIFT_TRANSFER_STARS", "25"))
TRANSFER_COOLDOWN = int(os.environ.get("VELKRYN_GIFT_TRANSFER_COOLDOWN", "0"))   # seconds after upgrade / transfer
RESELL_COOLDOWN = int(os.environ.get("VELKRYN_GIFT_RESELL_COOLDOWN", "0"))
SELLER_PERMILLE = int(os.environ.get("VELKRYN_GIFT_SELLER_PERMILLE", "800"))     # seller's part of a resale
CONVERT_PERMILLE = 850                       # Stars returned when a gift is converted
RESELL_MIN = 125
DROP_DETAILS_STARS = 50
MAX_MESSAGE = 255
STORE_TRUST = os.environ.get("VELKRYN_STARS_STORE_TRUST", "1" if os.environ.get("VELKRYN_PUBLIC_IP", "127.0.0.1") in ("127.0.0.1", "::1", "localhost") else "0") != "0"
PREMIUM_STARS = {3: 1000, 6: 1500, 12: 2500}   # Premium for a friend, paid in Stars
MAX_TOPUP = 1_000_000

ID_BASE = 5_170_000_000_000

# key, title, emoji, shape, colour, stars, upgrade_stars, supply (0 = unlimited)
DEFAULT_GIFTS = [
    ("heart", "Heart", "\U0001F49D", "heart", "#E8406A", 15, 0, 0),
    ("teddy", "Teddy Bear", "\U0001F9F8", "circle", "#B0764A", 15, 0, 0),
    ("rose", "Rose", "\U0001F339", "star8", "#D9244B", 25, 0, 0),
    ("present", "Present", "\U0001F381", "square", "#3F8EF5", 25, 0, 0),
    ("cake", "Cake", "\U0001F382", "hexagon", "#F58EB2", 50, 0, 0),
    ("flowers", "Bouquet", "\U0001F490", "star5", "#6BC25B", 50, 0, 0),
    ("rocket", "Rocket", "\U0001F680", "diamond", "#7A5CF0", 50, 0, 0),
    ("champagne", "Champagne", "\U0001F37E", "star5", "#F2C94C", 50, 0, 0),
    ("trophy", "Trophy", "\U0001F3C6", "hexagon", "#E0A526", 100, 0, 0),
    ("ring", "Ring", "\U0001F48D", "circle", "#4FC3D9", 100, 0, 0),
    ("diamond", "Diamond", "\U0001F48E", "diamond", "#29B6F6", 100, 0, 0),
    ("luckystar", "Lucky Star", "\U0001F31F", "star5", "#FFC83D", 250, 300, 5000),
    ("icecrown", "Ice Crown", "\U0001F451", "hexagon", "#7FD6F7", 500, 400, 2500),
    ("lantern", "Fire Lantern", "\U0001F3EE", "star8", "#F2542D", 1000, 500, 1000),
    ("goldenheart", "Golden Heart", "\U0001F49B", "heart", "#E9B824", 2000, 750, 500),
]
MODEL_VARIANTS = (("Classic", 0.0, 300), ("Frost", 0.5, 250), ("Ember", -0.35, 200),
                  ("Jade", 0.25, 150), ("Royal", -0.15, 70), ("Phantom", -0.55, 30))
PATTERNS = (("Dots", "circle", 300), ("Rays", "star8", 250), ("Clover", "star5", 200),
            ("Prism", "diamond", 150), ("Orbit", "hexagon", 100))
BACKDROPS = (("Amber", 0xE9B824, 0xB07A12, 300), ("Cobalt", 0x3F7FD9, 0x1B3F8A, 300), ("Jade", 0x3FB68B, 0x17614A, 250),
             ("Rose", 0xE86A92, 0x9C2954, 250), ("Slate", 0x7C8A99, 0x3A4553, 200), ("Violet", 0x9A6AE0, 0x522A99, 150),
             ("Crimson", 0xD9304B, 0x7A1226, 100), ("Mint", 0x8FE3C5, 0x2E8F78, 80), ("Onyx", 0x2A2F3A, 0x0B0D12, 50),
             ("Gold", 0xF5D76E, 0xA8800F, 30), ("Aurora", 0x59E0D0, 0x3A5BD6, 20), ("Nebula", 0xB07CF0, 0x1A1A5E, 10))


class GiftError(Exception):
    """Raised by the engine; ``str(e)`` is the RPC error message."""


# ------------------------------------------------------------------ schema
def _add_col(conn, table, col, ddl):
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS star_gifts (
            id INTEGER PRIMARY KEY, gkey TEXT UNIQUE, title TEXT NOT NULL, emoji TEXT NOT NULL DEFAULT '',
            stars INTEGER NOT NULL, convert_stars INTEGER NOT NULL, upgrade_stars INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0, remains INTEGER NOT NULL DEFAULT 0, sold_out INTEGER NOT NULL DEFAULT 0,
            require_premium INTEGER NOT NULL DEFAULT 0, birthday INTEGER NOT NULL DEFAULT 0,
            sticker_id INTEGER, shape TEXT NOT NULL DEFAULT 'star5', color TEXT NOT NULL DEFAULT '#FFC83D',
            first_sale_date INTEGER, last_sale_date INTEGER, upgraded INTEGER NOT NULL DEFAULT 0,
            sort INTEGER NOT NULL DEFAULT 0, hidden INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS star_gift_attrs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, gift_id INTEGER NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL,
            doc_id INTEGER, backdrop_id INTEGER, rarity INTEGER NOT NULL, colors TEXT);
        CREATE INDEX IF NOT EXISTS idx_gift_attrs ON star_gift_attrs(gift_id, kind);
        CREATE TABLE IF NOT EXISTS gift_forms (
            form_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, spec TEXT NOT NULL, date INTEGER NOT NULL,
            paid INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS gift_sales (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, gift_id INTEGER NOT NULL, slug TEXT NOT NULL, stars INTEGER NOT NULL,
            date INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_gift_sales ON gift_sales(gift_id, seq);
    """)
    _add_col(conn, "stars_tx", "meta", "TEXT")
    for col, ddl in (("msg_id", "INTEGER"), ("upgrade_paid", "INTEGER NOT NULL DEFAULT 0"), ("prepaid_hash", "TEXT"),
                     ("transfer_stars", "INTEGER NOT NULL DEFAULT 0"), ("num", "INTEGER NOT NULL DEFAULT 0"),
                     ("can_transfer_at", "INTEGER NOT NULL DEFAULT 0"), ("can_resell_at", "INTEGER NOT NULL DEFAULT 0"),
                     ("paid_stars", "INTEGER NOT NULL DEFAULT 0"), ("prepaid_by", "INTEGER")):
        _add_col(conn, "saved_gifts", col, ddl)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_saved_gifts_msg ON saved_gifts(msg_id)")
    conn.commit()


# ------------------------------------------------------------------ generated Lottie stickers
def _hex(c: str):
    c = c.lstrip("#")
    return [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]


def _shift(rgb, k):
    """k > 0 lighter, k < 0 darker."""
    return [min(1.0, max(0.0, v + (1 - v) * k)) if k > 0 else max(0.0, v * (1 + k)) for v in rgb]


def _points(shape: str, r: float):
    pts = []
    if shape == "heart":
        for i in range(40):
            t = 2 * math.pi * i / 40
            pts.append((r * 0.058 * 16 * math.sin(t) ** 3,
                        -r * 0.058 * (13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))))
        return pts
    spec = {"star5": (5, 0.46), "star8": (8, 0.62), "diamond": (4, 0.55), "hexagon": (6, 0.9), "circle": (32, 1.0),
            "square": (4, 0.99)}.get(shape, (5, 0.46))
    n, inner = spec
    if shape == "square":
        return [(r * 0.8, -r * 0.8), (r * 0.8, r * 0.8), (-r * 0.8, r * 0.8), (-r * 0.8, -r * 0.8)]
    for i in range(n * 2):
        a = math.pi * i / n - math.pi / 2
        rad = r if i % 2 == 0 else r * inner
        if shape in ("hexagon", "circle"):
            rad = r if i % 2 == 0 else r * 0.999
        pts.append((rad * math.cos(a), rad * math.sin(a)))
    return pts


def _poly_layer(ind, shape, r, rgb, spin):
    pts = _points(shape, r)
    zero = [[0, 0]] * len(pts)
    rot = {"a": 0, "k": 0}
    if spin:
        rot = {"a": 1, "k": [{"t": 0, "s": [-6], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}},
                             {"t": 90, "s": [6], "i": {"x": [0.5], "y": [1]}, "o": {"x": [0.5], "y": [0]}},
                             {"t": 180, "s": [-6]}]}
    return {"ddd": 0, "ind": ind, "ty": 4, "nm": f"l{ind}", "sr": 1,
            "ks": {"o": {"a": 0, "k": 100}, "r": rot, "p": {"a": 0, "k": [256, 256, 0]},
                   "a": {"a": 0, "k": [0, 0, 0]}, "s": {"a": 0, "k": [100, 100, 100]}},
            "ao": 0, "shapes": [{"ty": "gr", "it": [
                {"ty": "sh", "ks": {"a": 0, "k": {"i": zero, "o": zero, "v": [[x, y] for x, y in pts], "c": True}}},
                {"ty": "fl", "c": {"a": 0, "k": rgb + [1]}, "o": {"a": 0, "k": 100}, "r": 1},
                {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
                 "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}}]}],
            "ip": 0, "op": 180, "st": 0, "bm": 0}


def make_tgs(shape: str, color: str, accent_shift: float = 0.0, small: bool = False) -> bytes:
    """A small animated sticker (gzipped Lottie, 512x512, 3 s) in the gift's colour."""
    base = _shift(_hex(color), accent_shift) if accent_shift else _hex(color)
    size = 70 if small else 190
    layers = [_poly_layer(1, shape, size, base, not small)]
    if not small:
        layers.insert(0, _poly_layer(2, shape, size * 0.55, _shift(base, 0.55), True))
    doc = {"v": "5.5.2", "fr": 60, "ip": 0, "op": 180, "w": 512, "h": 512, "nm": shape, "ddd": 0, "assets": [],
           "layers": layers}
    return gzip.compress(json.dumps(doc, separators=(",", ":")).encode(), mtime=0)


def _store_sticker(emoji: str, shape: str, color: str, shift: float = 0.0, small: bool = False) -> int:
    info = db.add_media_file(
        "document", None, "application/x-tgsticker", make_tgs(shape, color, shift, small), w=512, h=512,
        file_name="sticker.tgs",
        attributes=[{"_": "documentAttributeImageSize", "w": 512, "h": 512},
                    {"_": "documentAttributeSticker", "mask": False, "alt": emoji or "⭐",
                     "stickerset": {"_": "inputStickerSetEmpty"}, "mask_coords": None},
                    {"_": "documentAttributeFilename", "file_name": "sticker.tgs"}])
    return info["id"]


# ------------------------------------------------------------------ catalogue (operator API)
def add_gift(title: str, stars: int, *, emoji: str = "\U0001F381", shape: str = "star5", color: str = "#FFC83D",
             upgrade_stars: int = 0, supply: int = 0, require_premium: bool = False, birthday: bool = False,
             gkey: str | None = None) -> int:
    """Put a gift into the shop. ``supply`` > 0 makes it limited. Gifts with ``upgrade_stars`` can become unique."""
    if stars <= 0 or upgrade_stars < 0 or supply < 0 or not title:
        raise ValueError("bad gift")
    conn = db.get_conn()
    gid = (conn.execute("SELECT COALESCE(MAX(id), ?) FROM star_gifts", (ID_BASE,)).fetchone()[0]) + 1
    sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM star_gifts").fetchone()[0]
    sticker = _store_sticker(emoji, shape, color)
    conn.execute(
        "INSERT INTO star_gifts (id, gkey, title, emoji, stars, convert_stars, upgrade_stars, total, remains, "
        "require_premium, birthday, sticker_id, shape, color, sort) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (gid, gkey or f"g{gid}", title, emoji, stars, int(stars * CONVERT_PERMILLE // 1000), upgrade_stars, supply, supply,
         1 if require_premium else 0, 1 if birthday else 0, sticker, shape, color, sort))
    conn.commit()
    if upgrade_stars:
        _make_attrs(gid, shape, color)
    return gid


def restock_gift(gift_id: int, supply: int) -> None:
    """Add ``supply`` units to a limited gift (clears sold-out)."""
    if supply <= 0 or _gift(gift_id) is None or not _gift(gift_id)["total"]:
        raise ValueError("not a limited gift")
    _exec("UPDATE star_gifts SET total=total+?, remains=remains+?, sold_out=0 WHERE id=?", (supply, supply, gift_id))


def set_gift_sold_out(gift_id: int, sold_out: bool = True) -> None:
    _exec("UPDATE star_gifts SET sold_out=? WHERE id=?", (1 if sold_out else 0, gift_id))


def _remap_issued(old_rows, kind: str) -> None:
    """After attributes were re-created under new ids, point already issued unique gifts at the new row with the
    same name (rows whose name no longer exists are left alone - ``attr_row`` substitutes them at render time)."""
    if not old_rows:
        return
    conn = db.get_conn()
    new_by_name = {}
    for nr in conn.execute("SELECT id, gift_id, name FROM star_gift_attrs WHERE kind=?", (kind,)).fetchall():
        new_by_name.setdefault((nr["gift_id"], nr["name"]), nr["id"])
    old = {o["id"]: (o["gift_id"], o["name"]) for o in old_rows}
    for r in conn.execute("SELECT id, gift FROM saved_gifts WHERE is_unique=1").fetchall():
        try:
            u = json.loads(r["gift"])
        except Exception:
            continue
        oid = u.get(kind)
        if oid in old and conn.execute("SELECT 1 FROM star_gift_attrs WHERE id=?", (oid,)).fetchone() is None:
            nid = new_by_name.get(old[oid])
            if nid is not None:
                u[kind] = nid
                conn.execute("UPDATE saved_gifts SET gift=? WHERE id=?", (json.dumps(u), r["id"]))
    conn.commit()


def import_real_attrs(gid: int, models: list, patterns: list) -> None:
    """Real (downloaded) upgrade models / patterns for one gift. ``models`` / ``patterns``: [(name, doc_id, rarity)].
    Replaces whatever attributes of these kinds the gift had (generated ones included)."""
    conn = db.get_conn()
    old_rows = {k: conn.execute("SELECT id, gift_id, name FROM star_gift_attrs WHERE gift_id=? AND kind=?",
                                (gid, k)).fetchall() for k in ("model", "pattern")}
    conn.execute("DELETE FROM star_gift_attrs WHERE gift_id=? AND kind IN ('model','pattern')", (gid,))
    for kind, rows in (("model", models), ("pattern", patterns)):
        for name, doc, rarity in rows:
            conn.execute("INSERT INTO star_gift_attrs (gift_id, kind, name, doc_id, rarity) VALUES (?,?,?,?,?)",
                         (gid, kind, name, doc, max(1, int(rarity))))
    conn.commit()
    for k, o in old_rows.items():
        _remap_issued(o, k)


def import_real_backdrops(backdrops: list) -> None:
    """Real backdrops (dicts as saved by tools/download/gifts.py); replaces the shared (generated) ones."""
    conn = db.get_conn()
    old_rows = conn.execute("SELECT id, gift_id, name FROM star_gift_attrs WHERE gift_id=0 AND kind='backdrop'").fetchall()
    conn.execute("DELETE FROM star_gift_attrs WHERE gift_id=0 AND kind='backdrop'")
    for b in backdrops:
        conn.execute("INSERT INTO star_gift_attrs (gift_id, kind, name, backdrop_id, rarity, colors) VALUES (0,?,?,?,?,?)",
                     ("backdrop", b["name"], b["backdrop_id"], max(1, int(b.get("rarity") or 1)),
                      json.dumps([b["center_color"], b["edge_color"], b["pattern_color"], b["text_color"]])))
    conn.commit()
    _remap_issued(old_rows, "backdrop")


def _has_real_backdrops() -> bool:
    return db.get_conn().execute("SELECT 1 FROM star_gift_attrs WHERE kind='backdrop' AND gift_id=0 AND name NOT IN "
                                 "(%s) LIMIT 1" % ",".join("?" * len(BACKDROPS)), [b[0] for b in BACKDROPS]).fetchone() is not None


def _make_attrs(gid: int, shape: str, color: str) -> None:
    conn = db.get_conn()
    if _has_real_backdrops():          # downloaded real attributes are in use: never mix generated ones in
        return
    for name, shift, rarity in MODEL_VARIANTS:
        doc = _store_sticker("", shape, color, shift)
        conn.execute("INSERT INTO star_gift_attrs (gift_id, kind, name, doc_id, rarity) VALUES (?,?,?,?,?)",
                     (gid, "model", name, doc, rarity))
    if conn.execute("SELECT 1 FROM star_gift_attrs WHERE kind='pattern' LIMIT 1").fetchone() is None:
        for name, shape2, rarity in PATTERNS:
            doc = _store_sticker("", shape2, "#FFFFFF", 0.0, small=True)
            conn.execute("INSERT INTO star_gift_attrs (gift_id, kind, name, doc_id, rarity) VALUES (0,?,?,?,?)",
                         ("pattern", name, doc, rarity))
        for i, (name, centre, edge, rarity) in enumerate(BACKDROPS, 1):
            conn.execute("INSERT INTO star_gift_attrs (gift_id, kind, name, backdrop_id, rarity, colors) "
                         "VALUES (0,?,?,?,?,?)",
                         ("backdrop", name, i, rarity, json.dumps([centre, edge, 0xFFFFFF if i % 3 else 0xE0E0E0, 0xFFFFFF])))
    conn.commit()


def seed_catalogue() -> None:
    """Fill an empty shop with the default gifts (idempotent: gifts are matched by key)."""
    have = {r[0] for r in _q("SELECT gkey FROM star_gifts").fetchall()}
    if any(k and k.startswith("tg") for k in have):      # real gifts were imported: no generated defaults
        return
    for key, title, emoji, shape, color, stars, upg, supply in DEFAULT_GIFTS:
        if key not in have:
            add_gift(title, stars, emoji=emoji, shape=shape, color=color, upgrade_stars=upg, supply=supply, gkey=key)


def _gift(gid):
    return _q("SELECT * FROM star_gifts WHERE id=?", (gid,)).fetchone()


# ------------------------------------------------------------------ TL builders
def _deep(x):
    if isinstance(x, dict) and "_" in x:
        return TL.from_dict({k: _deep(v) for k, v in x.items()})
    if isinstance(x, list):
        return [_deep(i) for i in x]
    return x


def _doc(doc_id):
    info = db.get_media_file(doc_id) if doc_id else None
    if info is None:
        raise GiftError("STARGIFT_INVALID")
    return _DOC(info)


def _peer(uid):
    """peerUser, or peerChannel for a channel's account (negative id: -channel_id)."""
    if uid < 0:
        return TL.from_dict({"_": "peerChannel", "channel_id": -uid})
    return TL.from_dict({"_": "peerUser", "user_id": uid})


def administered_channels(uid: int) -> list:
    """Ids of the broadcast channels the user owns / administers (their gifts live under owner_id = -channel_id)."""
    try:
        return [r[0] for r in _q(
            "SELECT c.id FROM chats c JOIN chat_participants p ON p.chat_id=c.id "
            "WHERE c.kind='broadcast' AND p.user_id=? AND (p.is_creator=1 OR p.is_admin=1)", (uid,)).fetchall()]
    except Exception:
        return []


def channel_recipient(to_id: int) -> dict:
    """A broadcast channel as a gift recipient (to_id = -channel_id); raises if it cannot receive gifts."""
    ch = db.get_chat(-to_id)
    if ch is None or ch.get("kind") != "broadcast" or ch.get("monoforum_of") or ch.get("stargifts_disabled"):
        raise GiftError("PEER_ID_INVALID")
    return {"id": to_id, "bot": 0, "deleted": 0, "channel": True}


def dest_id(r):
    """resolve_input_peer result -> recipient account id (user id, or -channel_id for a broadcast channel), else None."""
    if r is None:
        return None
    if r[0] == "user":
        return r[1]["id"]
    if r[0] == "chat" and r[1].get("kind") == "broadcast":
        return -r[1]["id"]
    return None


def _stars_amount(v):
    return TL.from_dict({"_": "starsAmount", "amount": int(v), "nanos": 0})


def _rarity(permille):
    return TL.from_dict({"_": "starGiftAttributeRarity", "permille": int(permille)})


def _resale_stats(gid):
    r = _q("SELECT COUNT(*), MIN(resell_stars) FROM saved_gifts WHERE is_unique=1 AND resell_stars>0 AND gift_id=? "
           "AND unsaved=0", (gid,)).fetchone()
    return (r[0] or 0), (r[1] or 0)


def gift_tl(r) -> TL:
    """starGift for a catalogue row."""
    d = {"_": "starGift", "id": r["id"], "sticker": _doc(r["sticker_id"]), "stars": r["stars"],
         "convert_stars": r["convert_stars"], "limited": bool(r["total"]), "sold_out": bool(r["sold_out"]),
         "birthday": bool(r["birthday"]), "require_premium": bool(r["require_premium"]), "title": r["title"]}
    if r["total"]:
        d["availability_remains"], d["availability_total"] = r["remains"], r["total"]
    # first/last_sale_date share flag bit 1 with sold_out in the schema: writing them for a gift that is NOT sold out
    # sets that bit on the wire and the client reads the gift as sold out (the dates only exist for sold-out gifts).
    if r["sold_out"]:        # sold_out gifts must carry both dates, otherwise the client's parse of the flag-1 group shifts
        first = r["first_sale_date"] or _now()
        d["first_sale_date"], d["last_sale_date"] = first, r["last_sale_date"] or first
    if r["upgrade_stars"]:
        d["peer_color_available"] = True      # collectibles of this type carry a palette usable as profile cover / name colour
        d["upgrade_stars"] = r["upgrade_stars"]
        d["upgrade_variants"] = _q("SELECT COUNT(*) FROM star_gift_attrs WHERE gift_id=? AND kind='model'",
                                   (r["id"],)).fetchone()[0]
    from velkryn.methods.payments import gift_market
    d.update(gift_market.auction_fields(r["id"]))
    n, floor = _resale_stats(r["id"])
    if n:
        d["availability_resale"], d["resell_min_stars"] = n, floor
    return TL.from_dict(d)


def attr_row(attr_id, kind: str, gift_id: int | None = None, uid: int = 0):
    """star_gift_attrs row by id. If the row is gone (the attribute catalogue was re-imported with
    ``import_real_attrs`` / ``import_real_backdrops``, which re-create rows under new ids) fall back to a
    stable substitute of the same kind, so an already issued unique gift keeps rendering instead of crashing."""
    r = _q("SELECT * FROM star_gift_attrs WHERE id=?", (attr_id,)).fetchone() if attr_id is not None else None
    if r is not None:
        return r
    if kind == "backdrop":
        rows = _q("SELECT * FROM star_gift_attrs WHERE kind='backdrop' ORDER BY id").fetchall()
    else:
        rows = _q("SELECT * FROM star_gift_attrs WHERE kind=? AND gift_id=? ORDER BY id", (kind, gift_id or 0)).fetchall()
        if not rows:
            rows = _q("SELECT * FROM star_gift_attrs WHERE kind=? AND gift_id=0 ORDER BY id", (kind,)).fetchall()
        if not rows:
            rows = _q("SELECT * FROM star_gift_attrs WHERE kind=? ORDER BY id", (kind,)).fetchall()
    return rows[uid % len(rows)] if rows else None


def _attr_tl(row) -> TL:
    k = row["kind"]
    if k == "backdrop":
        c = json.loads(row["colors"])
        return TL.from_dict({"_": "starGiftAttributeBackdrop", "name": row["name"], "backdrop_id": row["backdrop_id"],
                             "center_color": c[0], "edge_color": c[1], "pattern_color": c[2], "text_color": c[3],
                             "rarity": _rarity(row["rarity"])})
    cls = "starGiftAttributeModel" if k == "model" else "starGiftAttributePattern"
    return TL.from_dict({"_": cls, "name": row["name"], "document": _doc(row["doc_id"]), "rarity": _rarity(row["rarity"])})


def unique_tl(r) -> TL:
    """starGiftUnique for a saved_gifts row that is unique."""
    u = json.loads(r["gift"])
    base = _gift(u["gift_id"])
    attrs = []
    for k in ("model", "pattern", "backdrop"):
        ar = attr_row(u.get(k), k, u.get("gift_id"), u.get("uid") or 0)
        if ar is not None:
            attrs.append(_attr_tl(ar))
    o = u.get("orig")
    if o:
        od = {"_": "starGiftAttributeOriginalDetails", "recipient_id": _peer(o["recipient"]), "date": o["date"]}
        if o.get("sender"):
            od["sender_id"] = _peer(o["sender"])
        if o.get("message"):
            od["message"] = TL.from_dict({"_": "textWithEntities", "text": o["message"], "entities": []})
        attrs.append(TL.from_dict(od))
    issued = base["upgraded"] if base else u["num"]
    d = {"_": "starGiftUnique", "id": u.get("uid") or r["id"], "gift_id": u["gift_id"], "title": u["title"], "slug": u["slug"],
         "num": u["num"], "attributes": attrs, "availability_issued": issued,
         "availability_total": max(base["total"] if base else 0, issued), "owner_id": _peer(r["owner_id"])}
    if r["resell_stars"] > 0:
        d["resell_amount"] = [_stars_amount(r["resell_stars"])]
    import velkryn.methods.payments.gift_looks as gl
    pc = gl.peer_color_tl(r)
    if pc is not None:
        d["peer_color"] = pc                 # "can be used as a profile cover"
        d["theme_available"] = True          # ... and as a chat theme
    d["craft_chance_permille"] = craft_chance_permille()   # without it the client hides "Craft"
    return TL.from_dict(d)


def gift_tl_for_row(r) -> TL:
    """starGift / starGiftUnique of a saved_gifts row (rows put there by ``grant_saved_gift`` keep their own TL)."""
    u = json.loads(r["gift"])
    if u.get("_"):
        if u["_"] == "starGiftUnique" and not u.get("peer_color"):
            # a ready-made unique gift: add what the client needs to offer it as a profile cover / chat theme
            import velkryn.methods.payments.gift_looks as gl
            pc = gl.peer_color_tl(r)
            if pc is not None:
                u = dict(u, peer_color=pc, theme_available=True)
        if u["_"] == "starGiftUnique" and not u.get("craft_chance_permille"):
            u = dict(u, craft_chance_permille=craft_chance_permille())
        return _deep(u)
    return unique_tl(r) if r["is_unique"] else gift_tl(_gift(u["gift_id"]))


def _tx_meta_gift(meta: dict):
    if meta.get("slug"):
        r = _q("SELECT * FROM saved_gifts WHERE slug=?", (meta["slug"],)).fetchone()
        return gift_tl_for_row(r) if r is not None else None
    if meta.get("gift_id"):
        r = _gift(meta["gift_id"])
        return gift_tl(r) if r is not None else None
    return None


def tx_extra(r) -> dict:
    """Extra starsTransaction fields from the ledger row's kind / meta (used by payments._tx_tl)."""
    out: dict = {}
    k = r["kind"]
    try:
        meta = json.loads(r["meta"]) if r["meta"] else {}
    except (TypeError, ValueError, IndexError):
        meta = {}
    if k in ("gift_sent", "gift_convert", "gift_received"):
        out["gift"] = True
    elif k in ("paid_reaction", "paid_reaction_income"):
        out["reaction"] = True
    elif k in ("gift_upgrade",):
        out["stargift_upgrade"] = True
    elif k in ("gift_prepaid_upgrade",):
        out["stargift_prepaid_upgrade"] = True
    elif k in ("gift_resale_buy", "gift_resale_sell"):
        out["stargift_resale"] = True
    elif k == "gift_drop_details":
        out["stargift_drop_original_details"] = True
    if meta.get("peer_channel"):
        out["peer"] = TL.from_dict({"_": "starsTransactionPeer", "peer": TL.from_dict(
            {"_": "peerChannel", "channel_id": meta["peer_channel"]})})
    if meta.get("giveaway_post_id"):
        out["giveaway_post_id"] = meta["giveaway_post_id"]
    if k in ("paid_media", "paid_media_in"):
        import velkryn.methods.payments.paid_media as paid_media
        out.update(paid_media.tx_extra(r, meta))
    if k == "premium_gift" and meta.get("months"):
        out["premium_gift_months"] = meta["months"]
    if meta.get("gift_id") or meta.get("slug"):
        try:
            sg = _tx_meta_gift(meta)
            if sg is not None:
                out["stargift"] = sg
        except GiftError:
            pass
    return out


# ------------------------------------------------------------------ service-message actions
def _text(t, ent=None):
    return TL.from_dict({"_": "textWithEntities", "text": t, "entities": [_deep(e) for e in (ent or [])]})


def action_tl(action_type: str, data: dict):
    """MessageAction for the service messages written here (hooked into messages_ext.action_tl)."""
    try:
        if action_type == "star_gift":
            return _action_star_gift(data)
        if action_type == "star_gift_unique":
            return _action_unique(data)
        if action_type in ("gift_offer", "gift_offer_declined"):
            from velkryn.methods.payments import gift_market
            return gift_market.offer_action_tl(action_type, data)
        if action_type == "gift_premium":
            d = {"_": "messageActionGiftPremium", "currency": "XTR", "amount": data["stars"], "days": data["days"]}
            if data.get("message"):
                d["message"] = _text(data["message"])
            return TL.from_dict(d)
        if action_type == "gift_stars":
            return TL.from_dict({"_": "messageActionGiftStars", "currency": data.get("currency", "USD"),
                                 "amount": data.get("amount", 0), "stars": data["stars"],
                                 "transaction_id": data.get("tx_id", "")})
    except Exception:
        import logging
        logging.getLogger(__name__).exception("gifts.action_tl")
        return TL.from_dict({"_": "messageActionEmpty"})
    return None


def _action_star_gift(d):
    row = _q("SELECT * FROM saved_gifts WHERE id=?", (d["row"],)).fetchone()
    gift = gift_tl(_gift(d["gift_id"]))
    out = {"_": "messageActionStarGift", "gift": gift, "name_hidden": bool(d.get("name_hidden")),
           "converted": bool(d.get("converted")), "upgraded": bool(d.get("upgraded")),
           "refunded": False, "prepaid_upgrade": bool(d.get("prepaid_upgrade")),
           "saved": bool(row is not None and not row["unsaved"] and not d.get("converted")),
           "can_upgrade": bool(row is not None and row["can_upgrade"] and not d.get("upgraded") and not d.get("converted")),
           "from_id": _peer(d["from"])}          # user gifts are addressed by message id, not by saved id
    if d.get("message"):
        out["message"] = _text(d["message"], d.get("entities"))
    if d.get("convert_stars"):
        out["convert_stars"] = d["convert_stars"]
    if d.get("upgrade_stars") and not d.get("upgraded"):
        out["upgrade_stars"] = d["upgrade_stars"]
    if d.get("upgrade_msg_id"):
        out["upgrade_msg_id"] = d["upgrade_msg_id"]
    if d.get("prepaid_hash") and not d.get("upgraded") and not d.get("prepaid_upgrade"):
        out["prepaid_upgrade_hash"] = d["prepaid_hash"]
    return TL.from_dict(out)


def _action_unique(d):
    row = _q("SELECT * FROM saved_gifts WHERE id=?", (d["row"],)).fetchone()
    if row is None or not row["is_unique"]:
        raise GiftError("STARGIFT_NOT_FOUND")
    out = {"_": "messageActionStarGiftUnique", "upgrade": bool(d.get("upgrade")), "transferred": bool(d.get("transferred")),
           "saved": not row["unsaved"], "prepaid_upgrade": bool(d.get("prepaid_upgrade")), "gift": gift_tl_for_row(row),
           "craft": bool(d.get("craft"))}
    if d.get("from"):
        out["from_id"] = _peer(d["from"])
    if d.get("transfer_stars"):
        out["transfer_stars"] = d["transfer_stars"]
    if d.get("resale"):
        out["resale_amount"] = _stars_amount(d["resale"])
    if row["can_transfer_at"] > _now():
        out["can_transfer_at"] = row["can_transfer_at"]
    if row["can_resell_at"] > _now():
        out["can_resell_at"] = row["can_resell_at"]
    out["can_craft_at"] = can_craft_at(row)
    return TL.from_dict(out)


# ------------------------------------------------------------------ engine (no network, raises GiftError)
def _checks_recipient(sender: dict, to: dict):
    if to is None or to.get("deleted"):
        raise GiftError("USER_ID_INVALID")
    if to.get("bot"):
        raise GiftError("PEER_ID_INVALID")
    if sender["id"] != to["id"] and db.is_blocked(to["id"], sender["id"]):
        raise GiftError("USER_IS_BLOCKED")


def can_send(sender: dict, to: dict | None, gift_id: int) -> str | None:
    """None if the gift can be sent, else the RPC error."""
    r = _gift(gift_id)
    if r is None or r["hidden"]:
        return "STARGIFT_INVALID"
    from velkryn.methods.payments import gift_market
    if gift_market.is_auction(gift_id):
        return "STARGIFT_INVALID"                      # auction gifts are only won by bidding
    if r["sold_out"] or (r["total"] and r["remains"] <= 0):
        return "STARGIFT_USAGE_LIMITED"
    if r["require_premium"] and not premium.is_premium(sender["id"]):
        return "PREMIUM_ACCOUNT_REQUIRED"
    if to is not None:
        try:
            _checks_recipient(sender, to)
        except GiftError as e:
            return str(e)
    return None


def send_gift(sender: dict, to: dict, gift_id: int, *, hide_name=False, include_upgrade=False, message=None,
              entities=None) -> dict:
    """Debit the sender, take one unit of the supply, store the gift for ``to``. Returns the saved_gifts row."""
    e = can_send(sender, to, gift_id)
    if e:
        raise GiftError(e)
    r = _gift(gift_id)
    message = (message or "").strip() or None
    if message and len(message) > MAX_MESSAGE:
        raise GiftError("MESSAGE_TOO_LONG")
    if include_upgrade and not r["upgrade_stars"]:
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    price = r["stars"] + (r["upgrade_stars"] if include_upgrade else 0)
    if pay.balance_of(sender["id"]) < price:
        raise GiftError("BALANCE_TOO_LOW")
    if r["total"]:
        cur = _exec("UPDATE star_gifts SET remains=remains-1, sold_out=CASE WHEN remains-1<=0 THEN 1 ELSE sold_out END, "
                    "first_sale_date=COALESCE(first_sale_date, ?), last_sale_date=? WHERE id=? AND remains>0 AND sold_out=0",
                    (_now(), _now(), gift_id))
        if cur.rowcount != 1:
            raise GiftError("STARGIFT_USAGE_LIMITED")
    else:
        _exec("UPDATE star_gifts SET first_sale_date=COALESCE(first_sale_date, ?), last_sale_date=? WHERE id=?",
              (_now(), _now(), gift_id))
    meta = json.dumps({"gift_id": gift_id})
    pay._add(sender["id"], -r["stars"], "gift_sent", to["id"], r["title"], None, meta=meta)
    if include_upgrade:
        pay._add(sender["id"], -r["upgrade_stars"], "gift_prepaid_upgrade", to["id"], r["title"], None, meta=meta)
    cur = _exec(
        "INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, message, name_hidden, convert_stars, "
        "upgrade_stars, can_upgrade, limited, upgrade_paid, prepaid_hash, paid_stars) VALUES (?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)",
        (to["id"], sender["id"], _now(), json.dumps({"gift_id": gift_id}), gift_id, message, 1 if hide_name else 0,
         r["convert_stars"], r["upgrade_stars"], 1 if r["upgrade_stars"] else 0, 1 if r["total"] else 0,
         1 if include_upgrade else 0, secrets.token_urlsafe(9) if r["upgrade_stars"] else None, price))
    row = _q("SELECT * FROM saved_gifts WHERE id=?", (cur.lastrowid,)).fetchone()
    return row


def _saved(rid):
    return _q("SELECT * FROM saved_gifts WHERE id=?", (rid,)).fetchone()


def convert_gift(row) -> int:
    if row["is_unique"] or row["convert_stars"] <= 0:
        raise GiftError("STARGIFT_CONVERT_UNAVAILABLE")
    if CONVERT_WINDOW and _now() - row["date"] > CONVERT_WINDOW:
        raise GiftError("STARGIFT_CONVERT_TOO_OLD")
    pay._add(row["owner_id"], row["convert_stars"], "gift_convert", row["from_id"] or 0, "Gift conversion",
             meta=json.dumps({"gift_id": row["gift_id"]}))
    _exec("DELETE FROM saved_gifts WHERE id=?", (row["id"],))
    _exec("DELETE FROM gift_collection_items WHERE gift_row=?", (row["id"],))
    return row["convert_stars"]


def _weighted(rows):
    return random.choices(rows, weights=[max(1, r["rarity"]) for r in rows], k=1)[0]


def upgrade_gift(row, payer_id: int, keep_details: bool = False) -> dict:
    """Turn a limited gift into a unique one. Charges ``payer_id`` unless the upgrade was prepaid."""
    if row["is_unique"] or not row["can_upgrade"]:
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    base = _gift(row["gift_id"])
    if base is None:                                  # a gift put there by grant_saved_gift, not from the shop
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    cost = 0 if row["upgrade_paid"] else row["upgrade_stars"]
    if cost and pay.balance_of(payer_id) < cost:
        raise GiftError("BALANCE_TOO_LOW")
    models = _q("SELECT * FROM star_gift_attrs WHERE gift_id=? AND kind='model'", (base["id"],)).fetchall()
    pats = (_q("SELECT * FROM star_gift_attrs WHERE kind='pattern' AND gift_id=?", (base["id"],)).fetchall()
            or _q("SELECT * FROM star_gift_attrs WHERE kind='pattern' AND gift_id=0").fetchall())
    backs = _q("SELECT * FROM star_gift_attrs WHERE kind='backdrop'").fetchall()
    if not (models and pats and backs):
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    if cost:
        pay._add(payer_id, -cost, "gift_upgrade", row["owner_id"], base["title"],
                 meta=json.dumps({"gift_id": base["id"]}))
    _exec("UPDATE star_gifts SET upgraded=upgraded+1 WHERE id=?", (base["id"],))
    num = _gift(base["id"])["upgraded"]
    slug = f"{re.sub(r'[^A-Za-z0-9]', '', base['title'])}-{num}"
    u = {"gift_id": base["id"], "uid": secrets.randbits(62) or 1, "title": base["title"], "num": num, "slug": slug,
         "model": _weighted(models)["id"], "pattern": _weighted(pats)["id"], "backdrop": _weighted(backs)["id"]}
    if keep_details:
        u["orig"] = {"sender": None if row["name_hidden"] else row["from_id"], "recipient": row["owner_id"],
                     "date": row["date"], "message": row["message"]}
    now = _now()
    _exec("UPDATE saved_gifts SET gift=?, is_unique=1, slug=?, convert_stars=0, upgrade_stars=0, can_upgrade=0, limited=1, "
          "num=?, transfer_stars=?, can_transfer_at=?, can_resell_at=?, resell_stars=0 WHERE id=?",
          (json.dumps(u), slug, num, TRANSFER_STARS, now + TRANSFER_COOLDOWN, now + RESELL_COOLDOWN, row["id"]))
    _exec("INSERT INTO gift_sales (gift_id, slug, stars, date) VALUES (?,?,?,?)",
          (base["id"], slug, row["paid_stars"] + cost, now))
    return _saved(row["id"])



DO_CRAFT = None      # set by register(): async (client, me, rows) -> updates
CRAFT_MIN, CRAFT_MAX = 1, 4      # official docs: "1 to 4 owned collectible gifts of the same type"
CRAFT_CHANCE_PER_GIFT = float(os.environ.get("VELKRYN_CRAFT_CHANCE_PER_GIFT", "0.25"))   # n gifts -> n * 25 %


def craft_chance_permille() -> int:
    """starGiftUnique.craft_chance_permille: chance (in 1/1000) one gift contributes to a craft; the client shows
    the "Craft" button only for unique gifts that carry this field."""
    return max(1, min(1000, int(round(CRAFT_CHANCE_PER_GIFT * 1000))))


def can_craft_at(row) -> int:
    """savedStarGift.can_craft_at: unix time from which the gift can be burnt (craft_gifts refuses it before
    can_transfer_at). A time in the past means "now"; the client shows a countdown for a future one."""
    return int(max(row["can_transfer_at"] or 0, row["date"] or 0, 1))


def craftable_rows(owner_id: int, gift_id: int) -> list:
    """Unique gifts of one collection the owner may burn: not listed for resale."""
    return _q("SELECT * FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND gift_id=? AND resell_stars=0 "
              "ORDER BY date DESC, id DESC", (owner_id, gift_id)).fetchall()


def craft_gifts(owner_id: int, rows: list):
    """Burn 1-4 unique gifts of one collection; with chance n * 25 % get one new unique gift of that collection whose model /
    pattern / backdrop are inherited from the burnt ones. Returns the new saved_gifts row, or None when the craft failed."""
    if not (CRAFT_MIN <= len(rows) <= CRAFT_MAX):
        raise GiftError("STARGIFT_CRAFT_INVALID")
    if len({r["id"] for r in rows}) != len(rows) or any(r["owner_id"] != owner_id for r in rows):
        raise GiftError("SAVED_ID_INVALID")
    if any(not r["is_unique"] for r in rows):
        raise GiftError("STARGIFT_NOT_UNIQUE")
    if any(r["resell_stars"] > 0 for r in rows):
        raise GiftError("STARGIFT_RESELL_LISTED")
    # the result belongs to the collection of the FIRST gift (the official API reuses the first gift's id). Gifts that
    # were granted ready-made (grant_saved_gift) may have no row in star_gifts, so the collection is taken from the
    # gift's own JSON in that case instead of failing with STARGIFT_CRAFT_INVALID.
    gid = rows[0]["gift_id"]
    base = _gift(gid)
    if base is None:
        first = json.loads(rows[0]["gift"])
        base = {"id": gid, "title": first.get("title") or "Gift", "upgraded": None}
    now = _now()
    if any(r["can_transfer_at"] > now for r in rows):
        raise GiftError("STARGIFT_TRANSFER_TOO_EARLY_%d" % (max(r["can_transfer_at"] for r in rows) - now))
    parts = [json.loads(r["gift"]) for r in rows]
    same = [p for p, r in zip(parts, rows) if r["gift_id"] == gid]      # model / pattern are per collection
    success = random.random() < min(1.0, CRAFT_CHANCE_PER_GIFT * len(rows))
    paid = sum(r["paid_stars"] for r in rows)
    for r in rows:
        _exec("DELETE FROM gift_collection_items WHERE gift_row=?", (r["id"],))
        _exec("DELETE FROM saved_gifts WHERE id=?", (r["id"],))
    if not success:
        return None
    if _gift(gid) is not None:
        _exec("UPDATE star_gifts SET upgraded=upgraded+1 WHERE id=?", (gid,))
        num = _gift(gid)["upgraded"]
    else:
        num = (_q("SELECT COALESCE(MAX(num),0) FROM saved_gifts WHERE gift_id=? AND is_unique=1", (gid,)).fetchone()[0] or 0) + 1
    title = re.sub(r'[^A-Za-z0-9]', '', base['title']) or "Gift"
    slug = f"{title}-{num}"
    while _q("SELECT 1 FROM saved_gifts WHERE slug=?", (slug,)).fetchone():      # never collide with a granted gift
        num += 1
        slug = f"{title}-{num}"
    plain = [p for p in same if not p.get("_")]                 # rows built by upgrade_gift keep attribute ids
    raws = [p for p in same if p.get("_")]                      # ready-made gifts (grant_saved_gift) keep their own TL
    if plain:
        u = {"gift_id": gid, "uid": secrets.randbits(62) or 1, "title": base["title"], "num": num, "slug": slug,
             "model": random.choice(plain).get("model"), "pattern": random.choice(plain).get("pattern"),
             "backdrop": random.choice([p for p in parts if not p.get("_")]).get("backdrop")}
    else:
        u = {k: v for k, v in random.choice(raws).items() if k not in ("owner_id", "peer_color", "theme_available", "resell_amount")}
        u.update({"id": secrets.randbits(62) or 1, "num": num, "slug": slug, "gift_id": gid})
    cur = _exec("INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, message, name_hidden, convert_stars, "
                "upgrade_stars, can_upgrade, limited, slug, num, transfer_stars, can_transfer_at, can_resell_at, paid_stars) "
                "VALUES (?,?,?,?,?,1,NULL,0,0,0,0,1,?,?,?,?,?,?)",
                (owner_id, None, now, json.dumps(u), gid, slug, num, TRANSFER_STARS, now + TRANSFER_COOLDOWN,
                 now + RESELL_COOLDOWN, paid))
    _exec("INSERT INTO gift_sales (gift_id, slug, stars, date) VALUES (?,?,?,?)", (gid, slug, paid, now))
    return _q("SELECT * FROM saved_gifts WHERE slug=?", (slug,)).fetchone()


def drop_original_details(row, payer_id: int) -> None:
    if not row["is_unique"]:
        raise GiftError("STARGIFT_NOT_UNIQUE")
    u = json.loads(row["gift"])
    if not u.get("orig"):
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    if pay.balance_of(payer_id) < DROP_DETAILS_STARS:
        raise GiftError("BALANCE_TOO_LOW")
    pay._add(payer_id, -DROP_DETAILS_STARS, "gift_drop_details", 0, u["title"], meta=json.dumps({"slug": row["slug"]}))
    u.pop("orig", None)
    _exec("UPDATE saved_gifts SET gift=? WHERE id=?", (json.dumps(u), row["id"]))


def prepay_upgrade(row, payer: dict) -> None:
    """The original sender pays the upgrade of a gift they gave (inputInvoiceStarGiftPrepaidUpgrade)."""
    if row["is_unique"] or not row["can_upgrade"] or row["upgrade_paid"]:
        raise GiftError("STARGIFT_UPGRADE_UNAVAILABLE")
    if pay.balance_of(payer["id"]) < row["upgrade_stars"]:
        raise GiftError("BALANCE_TOO_LOW")
    pay._add(payer["id"], -row["upgrade_stars"], "gift_prepaid_upgrade", row["owner_id"], None,
             meta=json.dumps({"gift_id": row["gift_id"]}))
    _exec("UPDATE saved_gifts SET upgrade_paid=1, prepaid_by=?, paid_stars=paid_stars+? WHERE id=?",
          (payer["id"], row["upgrade_stars"], row["id"]))


def _unique_for_move(row, to_id):
    if not row["is_unique"]:
        raise GiftError("STARGIFT_NOT_UNIQUE")
    if to_id < 0:                                       # to a channel's profile
        if to_id == row["owner_id"]:
            raise GiftError("PEER_ID_INVALID")
        return channel_recipient(to_id)
    to = db.get_user(to_id)
    if to is None or to.get("bot") or to.get("deleted") or to_id == row["owner_id"]:
        raise GiftError("USER_ID_INVALID")
    if db.is_blocked(to_id, row["owner_id"]):          # нельзя «подбросить» подарок тому, кто заблокировал отправителя
        raise GiftError("USER_IS_BLOCKED")
    return to


def transfer_gift(row, payer_id: int, to_id: int) -> None:
    if "withdrawn" in row.keys() and row["withdrawn"]:
        raise GiftError("STARGIFT_WITHDRAWN")
    to = _unique_for_move(row, to_id)
    if row["can_transfer_at"] > _now():
        raise GiftError("STARGIFT_TRANSFER_TOO_EARLY_%d" % (row["can_transfer_at"] - _now()))
    fee = row["transfer_stars"]
    if fee and pay.balance_of(payer_id) < fee:
        raise GiftError("BALANCE_TOO_LOW")
    if fee:
        pay._add(payer_id, -fee, "gift_transfer", to_id, None, meta=json.dumps({"slug": row["slug"]}))
    _move(row, to, 0)


def _move(row, to, price):
    try:
        cur = _q("SELECT withdrawn FROM saved_gifts WHERE id=?", (row["id"],)).fetchone()   # layer 232: fresh state, not the caller's copy
    except Exception:
        cur = {"withdrawn": None}                                                             # column absent (layer 232 not registered)
    if cur is None or cur["withdrawn"]:
        raise GiftError("STARGIFT_WITHDRAWN")
    _exec("DELETE FROM gift_collection_items WHERE gift_row=?", (row["id"],))
    now = _now()
    _exec("UPDATE saved_gifts SET owner_id=?, from_id=?, resell_stars=0, pinned=0, pin_order=0, unsaved=0, name_hidden=0, "
          "can_transfer_at=?, can_resell_at=?, date=?, msg_id=NULL WHERE id=?",
          (to["id"], row["owner_id"], now + TRANSFER_COOLDOWN, now + RESELL_COOLDOWN, now, row["id"]))


def set_price(row, stars: int) -> None:
    if not row["is_unique"]:
        raise GiftError("STARGIFT_NOT_UNIQUE")
    if "withdrawn" in row.keys() and row["withdrawn"]:
        raise GiftError("STARGIFT_WITHDRAWN")
    if stars < 0 or 0 < stars < RESELL_MIN:
        raise GiftError("STARGIFT_RESELL_AMOUNT_INVALID")
    if stars and row["can_resell_at"] > _now():
        raise GiftError("STARGIFT_RESELL_TOO_EARLY_%d" % (row["can_resell_at"] - _now()))
    _exec("UPDATE saved_gifts SET resell_stars=? WHERE id=?", (stars, row["id"]))


def buy_resale(buyer: dict, slug: str, to_id: int):
    """Returns (row_before, seller_id, price, recipient)."""
    row = _q("SELECT * FROM saved_gifts WHERE slug=? AND is_unique=1", (slug,)).fetchone()
    if row is None:
        raise GiftError("STARGIFT_SLUG_INVALID")
    if row["resell_stars"] <= 0 or ("withdrawn" in row.keys() and row["withdrawn"]):
        raise GiftError("STARGIFT_SLUG_INVALID")
    to = channel_recipient(to_id) if to_id < 0 else db.get_user(to_id)
    if to is None or to.get("bot"):
        raise GiftError("USER_ID_INVALID")
    if row["owner_id"] == buyer["id"] or row["owner_id"] == to_id:
        raise GiftError("USER_ID_INVALID")
    if to_id > 0 and to_id != buyer["id"] and db.is_blocked(to_id, buyer["id"]):
        raise GiftError("USER_IS_BLOCKED")
    price = row["resell_stars"]
    if pay.balance_of(buyer["id"]) < price:
        raise GiftError("BALANCE_TOO_LOW")
    seller = row["owner_id"]
    meta = json.dumps({"slug": slug})
    pay._add(buyer["id"], -price, "gift_resale_buy", seller, row["slug"], meta=meta)
    pay._add(seller, price * SELLER_PERMILLE // 1000, "gift_resale_sell", buyer["id"], row["slug"], meta=meta)
    _exec("INSERT INTO gift_sales (gift_id, slug, stars, date) VALUES (?,?,?,?)", (row["gift_id"], slug, price, _now()))
    _move(row, to, price)
    return row, seller, price, to


def gift_premium_for_stars(sender: dict, to: dict, months: int, message=None) -> int:
    if months not in PREMIUM_STARS:
        raise GiftError("MONTHS_INVALID")
    if to is None or to.get("bot") or to.get("deleted"):
        raise GiftError("USER_ID_INVALID")
    if sender["id"] != to["id"] and db.is_blocked(to["id"], sender["id"]):
        raise GiftError("USER_IS_BLOCKED")
    stars = PREMIUM_STARS[months]
    if pay.balance_of(sender["id"]) < stars:
        raise GiftError("BALANCE_TOO_LOW")
    pay._add(sender["id"], -stars, "premium_gift", to["id"], "Premium", meta=json.dumps({"months": months}))
    premium.grant(to["id"], premium.months_to_days(months))
    return stars


def store_topup(user_id: int, stars: int, store: str = "app", txn: str | None = None) -> str:
    if not 0 < stars <= MAX_TOPUP:
        raise GiftError("AMOUNT_INVALID")
    return pay._add(user_id, stars, "topup_store", 0, "Stars top-up", meta=json.dumps({"store": store, "txn": txn}))


def give_gift(owner_id: int, gift_id: int, from_id: int | None = None, message: str | None = None,
              hide_name: bool = False, upgrade_paid: bool = False) -> int:
    """Operator API: put a catalogue gift into an account without payment or a chat message. Returns the row id."""
    r = _gift(gift_id)
    if r is None or db.get_user(owner_id) is None:
        raise ValueError("bad gift / owner")
    cur = _exec(
        "INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, message, name_hidden, convert_stars, "
        "upgrade_stars, can_upgrade, limited, upgrade_paid, prepaid_hash, paid_stars) VALUES (?,?,?,?,?,0,?,?,?,?,?,?,?,?,?)",
        (owner_id, from_id, _now(), json.dumps({"gift_id": gift_id}), gift_id, message, 1 if hide_name else 0,
         r["convert_stars"], r["upgrade_stars"], 1 if r["upgrade_stars"] else 0, 1 if r["total"] else 0,
         1 if upgrade_paid else 0, secrets.token_urlsafe(9) if r["upgrade_stars"] else None, r["stars"]))
    return cur.lastrowid


# ------------------------------------------------------------------ resale list helpers
def attr_filters(raw) -> dict:
    f = {"model": set(), "pattern": set(), "backdrop": set()}
    for a in raw or []:
        t = getattr(a, "_", "")
        if t == "starGiftAttributeIdModel":
            f["model"].add(a.document_id)
        elif t == "starGiftAttributeIdPattern":
            f["pattern"].add(a.document_id)
        elif t == "starGiftAttributeIdBackdrop":
            f["backdrop"].add(a.backdrop_id)
    return f


def _row_attr_keys(r):
    u = json.loads(r["gift"])
    if "model" not in u:                       # a unique gift put there as a ready TL (grant_saved_gift)
        return None, None, None
    uid = u.get("uid") or 0
    m = attr_row(u.get("model"), "model", u.get("gift_id"), uid)
    p = attr_row(u.get("pattern"), "pattern", u.get("gift_id"), uid)
    b = attr_row(u.get("backdrop"), "backdrop", u.get("gift_id"), uid)
    return (m["doc_id"] if m else None, p["doc_id"] if p else None, b["backdrop_id"] if b else None)


def matches(r, f) -> bool:
    m, p, b = _row_attr_keys(r)
    return ((not f["model"] or m in f["model"]) and (not f["pattern"] or p in f["pattern"])
            and (not f["backdrop"] or b in f["backdrop"]))


def catalogue_hash(rows) -> int:
    s = "|".join(f"{r['id']},{r['stars']},{r['remains']},{r['sold_out']},{r['upgrade_stars']}" for r in rows)
    return zlib.crc32(s.encode()) - (1 << 31)


# ------------------------------------------------------------------ handlers
def register(pilt, helpers) -> None:
    global _H, _DOC
    _H = helpers
    _DOC = helpers.document_tl
    add = pilt.on_message
    try:
        seed_catalogue()
    except Exception:
        import logging
        logging.getLogger(__name__).exception("gift catalogue seeding failed")
    import velkryn.methods.messages.messages_ext as mx

    def need(client):
        me = helpers.current_user(client)
        return me, (helpers.AUTH_KEY_UNREGISTERED if me is None else None)

    def owned_ids(me) -> set:
        import velkryn.methods.bots.bots as bots
        ids = {me["id"]}
        for r in _q("SELECT id FROM users WHERE bot=1").fetchall():
            if bots.get_bot_owner(r[0]) == me["id"]:
                ids.add(r[0])
        ids.update(-c for c in administered_channels(me["id"]))      # gifts of the channels I administer
        return ids

    def resolve(me, isg, allow_sender=False):
        """InputSavedStarGift -> saved_gifts row of ``me`` (or of a bot ``me`` owns). With ``allow_sender`` the gift's
        SENDER may also resolve a not yet upgraded gift he gave to somebody else (to upgrade it for the recipient)."""
        t = getattr(isg, "_", "")
        row = None
        if t == "inputSavedStarGiftUser":
            cands = (list(_q("SELECT * FROM saved_gifts WHERE msg_id=?", (isg.msg_id,)).fetchall())
                     + list(_q("SELECT * FROM saved_gifts WHERE msg_id IS NULL AND id=?", (isg.msg_id,)).fetchall()))
            _own = owned_ids(me)
            row = next((c_ for c_ in cands if c_["owner_id"] in _own), None)
            if row is None and allow_sender:
                row = next((c_ for c_ in cands if not c_["is_unique"] and c_["from_id"] in _own), None)
            if row is None and cands:
                row = cands[0]
        elif t == "inputSavedStarGiftChat":
            oid = dest_id(helpers.resolve_input_peer(isg.peer, me))
            if oid is not None:
                row = _q("SELECT * FROM saved_gifts WHERE id=? AND owner_id=?", (isg.saved_id, oid)).fetchone()
        elif t == "inputSavedStarGiftSlug":
            row = _q("SELECT * FROM saved_gifts WHERE slug=?", (isg.slug,)).fetchone()
        if row is None:
            logger.debug("saved gift not found for {}", getattr(isg, "_", "?"))
            return None
        if "withdrawn" in row.keys() and row["withdrawn"]:      # layer 232: it is an NFT in the TON wallet now
            return None
        if row["owner_id"] not in owned_ids(me):
            if allow_sender and not row["is_unique"] and row["from_id"] in owned_ids(me):
                return row
            logger.debug("saved gift {} is owned by {}, not by user {}", row["id"], row["owner_id"], me["id"])
            return None
        return row

    # ---- chat plumbing
    async def post(client, actor, a: int, b: int, from_id: int, action_type: str, data: dict, after=None):
        """Service message in the chat between users a and b; pushed to both. Returns (updates dict, message row).
        ``after(row)`` may return more updates (e.g. the edit of the gift message this one follows up)."""
        other = b if from_id == a else a
        row = mx._add_service(from_id, other, None, action_type, data)
        ups = [TL.from_dict({"_": "updateNewMessage", "message": helpers.row_to_tl_message(row, actor["id"]),
                             "pts": 0, "pts_count": 1})]
        if after is not None:
            ups += [u for u in after(row) if u is not None]
        users = helpers.users_tl_for_ids({actor["id"], a, b}, actor)
        return await helpers.sync_updates(client, ups, users, [], _now()), row

    def edit_update(actor, msg_id, **changes):
        """Rewrite a gift message's action data and return an updateEditMessage for it."""
        row = db.get_message(msg_id)
        if row is None:
            return None
        d = json.loads(row["action_data"] or "{}")
        d.update(changes)
        db.get_conn().execute("UPDATE messages SET action_data=? WHERE id=?", (json.dumps(d), msg_id))
        db.get_conn().commit()
        row = db.get_message(msg_id)
        return TL.from_dict({"_": "updateEditMessage", "message": helpers.row_to_tl_message(row, actor["id"]),
                             "pts": 0, "pts_count": 1})

    def gift_msg_data(row):
        return {"row": row["id"], "gift_id": row["gift_id"], "from": row["from_id"], "to": row["owner_id"],
                "name_hidden": bool(row["name_hidden"]), "message": row["message"], "convert_stars": row["convert_stars"],
                "upgrade_stars": row["upgrade_stars"], "prepaid_upgrade": bool(row["upgrade_paid"]),
                "prepaid_hash": row["prepaid_hash"]}

    async def do_send(client, me, spec):
        if spec["to"] < 0:      # gift to a channel: kept on the channel's profile, no chat message
            to = {"id": spec["to"], "bot": 0, "deleted": 0}
            row = send_gift(me, to, spec["gift_id"], hide_name=spec.get("hide_name"), include_upgrade=False,
                            message=spec.get("message"), entities=spec.get("entities"))
            return {"_": "updates", "updates": [], "users": [], "chats": [], "date": _now(), "seq": 0}
        to = db.get_user(spec["to"])
        row = send_gift(me, to, spec["gift_id"], hide_name=spec.get("hide_name"), include_upgrade=spec.get("include_upgrade"),
                        message=spec.get("message"), entities=spec.get("entities"))
        d = gift_msg_data(row)
        d["entities"] = spec.get("entities") or []
        res, msg = await post(client, me, me["id"], to["id"], me["id"], "star_gift", d)
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], row["id"]))
        if spec.get("include_upgrade"):                  # send && upgrade: unpack the prepaid gift right away
            try:
                return await do_upgrade(client, me, _saved(row["id"]), False)
            except GiftError:
                logger.exception("auto-upgrade after send failed")
        return res

    async def unique_msg(client, me, row, from_peer, to_id, **data):
        """messageActionStarGiftUnique in the chat of from_peer and to_id; the gift's message id moves there."""
        base = {"row": row["id"], "from": from_peer}
        base.update(data)
        res, msg = await post(client, me, from_peer, to_id, from_peer if data.get("transferred") else me["id"],
                              "star_gift_unique", base)
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], row["id"]))
        return res

    async def do_upgrade(client, me, row, keep):
        old_msg, sender_id, owner_id = row["msg_id"], row["from_id"], row["owner_id"]
        new = upgrade_gift(row, me["id"], keep)          # charges me (the sender pays when upgrading someone else's gift)
        if owner_id not in owned_ids(me):                # sender upgraded the gift he gave: the chat is with the recipient
            other = owner_id
        else:
            other = sender_id if sender_id and sender_id != me["id"] else me["id"]
        res, msg = await post(
            client, me, me["id"], other, me["id"], "star_gift_unique",
            {"row": new["id"], "from": sender_id or me["id"], "upgrade": True, "prepaid_upgrade": bool(row["upgrade_paid"])},
            after=(lambda m: [edit_update(me, old_msg, upgraded=True, upgrade_msg_id=m["id"])]) if old_msg else None)
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], new["id"]))
        return res

    async def do_craft(client, me, rows):
        """payments.craftStarGift: success -> a service message with the new gift (messageActionStarGiftUnique.craft),
        failure -> updateStarGiftCraftFail (the client otherwise waits for one of them)."""
        new = craft_gifts(me["id"], rows)
        if new is None:
            users = helpers.users_tl_for_ids({me["id"]}, me)
            return await helpers.sync_updates(client, [TL.from_dict({"_": "updateStarGiftCraftFail"})], users, [], _now())
        res, msg = await post(client, me, me["id"], me["id"], me["id"], "star_gift_unique",
                              {"row": new["id"], "from": me["id"], "craft": True})
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], new["id"]))
        return res

    global DO_CRAFT
    DO_CRAFT = do_craft

    async def do_transfer(client, me, row, to_id):
        old_owner = row["owner_id"]
        transfer_gift(row, me["id"], to_id)
        new = _saved(row["id"])
        if to_id < 0 or old_owner < 0:                  # a channel is on one side: gifts of channels have no chat message
            return mx._empty_updates()
        return await unique_msg(client, me, new, old_owner, to_id, transferred=True, transfer_stars=row["transfer_stars"])

    async def do_resale(client, me, slug, to_id):
        row, seller, price, to = buy_resale(me, slug, to_id)
        new = _saved(row["id"])
        if to["id"] < 0 or seller < 0:
            return mx._empty_updates()
        res, msg = await post(client, me, seller, to["id"], seller, "star_gift_unique",
                              {"row": new["id"], "from": seller, "transferred": True, "resale": price})
        _exec("UPDATE saved_gifts SET msg_id=? WHERE id=?", (msg["id"], row["id"]))
        return res

    async def do_premium(client, me, spec):
        tos = [db.get_user(i) for i in spec["tos"]]
        if spec["months"] not in PREMIUM_STARS:
            raise GiftError("MONTHS_INVALID")
        # всё или ничего: сначала проверяем КАЖДОГО получателя, и только потом списываем Stars и выдаём Premium
        for to in tos:
            if to is None or to.get("bot") or to.get("deleted"):
                raise GiftError("USER_ID_INVALID")
            if me["id"] != to["id"] and db.is_blocked(to["id"], me["id"]):
                raise GiftError("USER_IS_BLOCKED")
        total = PREMIUM_STARS.get(spec["months"], 0) * len(tos)
        if pay.balance_of(me["id"]) < total:
            raise GiftError("BALANCE_TOO_LOW")
        res = None
        for to in tos:
            stars = gift_premium_for_stars(me, to, spec["months"], spec.get("message"))
            res, _ = await post(client, me, me["id"], to["id"], me["id"], "gift_premium",
                                {"stars": stars, "days": premium.months_to_days(spec["months"]),
                                 "message": spec.get("message")})
            try:
                users = helpers.users_tl_for_ids([to["id"]], to)
                await client.server.push_to_users({to["id"]}, TL.from_dict({
                    "_": "updates", "updates": [TL.from_dict({"_": "updateUser", "user_id": to["id"]})], "users": users,
                    "chats": [], "date": _now(), "seq": 0}), exclude_client=None, exclude_same_session=False)
            except Exception:
                pass
        return res

    async def do_prepaid(client, me, row):
        owner, old_msg = row["owner_id"], row["msg_id"]
        prepay_upgrade(row, me)
        eu = edit_update(me, old_msg, prepaid_upgrade=True) if old_msg else None
        users = helpers.users_tl_for_ids({me["id"], owner}, me)
        return await helpers.sync_updates(client, [eu] if eu is not None else [], users, [], _now())

    async def do_drop(client, me, row):
        drop_original_details(row, me["id"])
        return mx._empty_updates()

    # ---- invoices (payments_final's handlers of the same methods ask these first; None = not a gift invoice)
    invoice_handlers = {}
    pilt.gift_invoice_handlers = invoice_handlers

    def invoice_handler(name):
        def deco(fn):
            invoice_handlers[name] = fn
            return fn
        return deco

    def invoice_spec(me, inv):
        """InputInvoice -> (spec dict, [(label, stars)]) or (None, rpc error name) / (None, None) for other kinds."""
        t = getattr(inv, "_", "")
        if t == "inputInvoiceStarGift":
            _pt = getattr(inv.peer, "_", None)
            r = helpers.resolve_input_peer(inv.peer, me)
            if r is None and _pt in ("inputPeerChannel", "inputPeerChat"):
                # a gift to a channel needs no membership / public username (the client may hold a channel it can open)
                r = helpers.resolve_input_peer(inv.peer, me, allow_private=True)
            if r is None or (r[0] != "user" and not (r[0] == "chat" and r[1].get("kind") == "broadcast")):
                logger.warning("gifts: inputInvoiceStarGift peer rejected: me={m} peer={p} resolved={r} kind={k}", m=me["id"], p=_pt,
                               r=None if r is None else r[0], k=None if r is None else r[1].get("kind"))
                return None, "PEER_ID_INVALID"
            if r[0] == "chat":
                import velkryn.methods.channels.channels as _chs
                if not _chs.channel_accepts_gifts(r[1]):
                    logger.warning("gifts: channel {c} does not accept gifts (kind={k} monoforum_of={mf} disabled={d})",
                                   c=r[1]["id"], k=r[1].get("kind"), mf=r[1].get("monoforum_of"), d=r[1].get("stargifts_disabled"))
                    return None, "PEER_ID_INVALID"
            to = r[1] if r[0] == "user" else {"id": -r[1]["id"], "bot": 0, "deleted": 0}
            e = can_send(me, to, inv.gift_id)
            if e:
                return None, e
            gr = _gift(inv.gift_id)
            inc = bool(g(inv, "include_upgrade", False))
            if inc and not gr["upgrade_stars"]:
                return None, "STARGIFT_UPGRADE_UNAVAILABLE"
            msg = g(inv, "message", None)
            spec = {"kind": "gift", "to": to["id"], "gift_id": gr["id"], "hide_name": bool(g(inv, "hide_name", False)),
                    "include_upgrade": inc, "message": getattr(msg, "text", None) if msg is not None else None,
                    "entities": [e2._get_recursive_dict() for e2 in (getattr(msg, "entities", None) or [])]}
            prices = [("Gift", gr["stars"])] + ([("Upgrade", gr["upgrade_stars"])] if inc else [])
            return spec, prices
        if t in ("inputInvoiceStarGiftUpgrade", "inputInvoiceStarGiftDropOriginalDetails"):
            row = resolve(me, inv.stargift, allow_sender=(t == "inputInvoiceStarGiftUpgrade"))
            if row is None:
                return None, "SAVED_ID_INVALID"
            if t == "inputInvoiceStarGiftUpgrade":
                if row["is_unique"] or not row["can_upgrade"]:
                    return None, "STARGIFT_UPGRADE_UNAVAILABLE"
                cost = 0 if row["upgrade_paid"] else row["upgrade_stars"]
                return {"kind": "upgrade", "row": row["id"], "keep": bool(g(inv, "keep_original_details", False))}, \
                    [("Upgrade", cost)]
            if not row["is_unique"]:
                return None, "STARGIFT_NOT_UNIQUE"
            return {"kind": "drop", "row": row["id"]}, [("Drop original details", DROP_DETAILS_STARS)]
        if t == "inputInvoiceStarGiftTransfer":
            row = resolve(me, inv.stargift)
            if row is None:
                return None, "SAVED_ID_INVALID"
            to_id = dest_id(helpers.resolve_input_peer(inv.to_id, me))
            if to_id is None:
                logger.warning("gifts: transfer peer rejected: me={m} peer={p}", m=me["id"], p=getattr(inv.to_id, "_", None))
                return None, "PEER_ID_INVALID"
            try:
                _unique_for_move(row, to_id)
            except GiftError as e:
                return None, str(e)
            return {"kind": "transfer", "row": row["id"], "to": to_id}, [("Transfer", row["transfer_stars"])]
        if t == "inputInvoiceStarGiftResale":
            to_id = dest_id(helpers.resolve_input_peer(inv.to_id, me))
            if to_id is None:
                return None, "PEER_ID_INVALID"
            if to_id < 0:
                try:
                    channel_recipient(to_id)
                except GiftError as e:
                    return None, str(e)
            row = _q("SELECT * FROM saved_gifts WHERE slug=? AND is_unique=1 AND resell_stars>0", (inv.slug,)).fetchone()
            if row is None:
                return None, "STARGIFT_SLUG_INVALID"
            return {"kind": "resale", "slug": inv.slug, "to": to_id}, [(inv.slug, row["resell_stars"])]
        if t == "inputInvoiceStarGiftAuctionBid":
            from velkryn.methods.payments import gift_market
            return gift_market.bid_spec(helpers, me, inv)
        if t == "inputInvoiceStarGiftPrepaidUpgrade":
            row = _q("SELECT * FROM saved_gifts WHERE prepaid_hash=? AND is_unique=0", (inv.hash,)).fetchone()
            if row is None or row["upgrade_paid"]:
                return None, "STARGIFT_UPGRADE_UNAVAILABLE"
            return {"kind": "prepaid", "row": row["id"]}, [("Upgrade", row["upgrade_stars"])]
        if t == "inputInvoicePremiumGiftCode":
            # the Gift Premium sheet of the apps: paid in Stars here (no cards / store billing on this server)
            pu = inv.purpose
            users = [helpers.resolve_input_user(x, me) for x in (g(pu, "users", None) or [])]
            if not users or any(u is None for u in users):
                return None, "USER_ID_INVALID"
            months = inv.option.months
            if months not in PREMIUM_STARS:
                return None, "MONTHS_INVALID"
            msg = g(pu, "message", None)
            return {"kind": "premium", "tos": [u["id"] for u in users], "months": months,
                    "message": getattr(msg, "text", None) if msg is not None else None}, \
                [("Premium", PREMIUM_STARS[months] * len(users))]
        if t == "inputInvoicePremiumGiftStars":
            u = helpers.resolve_input_user(inv.user_id, me)
            if u is None:
                return None, "USER_ID_INVALID"
            if inv.months not in PREMIUM_STARS:
                return None, "MONTHS_INVALID"
            msg = g(inv, "message", None)
            return {"kind": "premium", "tos": [u["id"]], "months": inv.months,
                    "message": getattr(msg, "text", None) if msg is not None else None}, \
                [("Premium", PREMIUM_STARS[inv.months])]
        return None, None

    def form_tl(prices):
        return TL.from_dict({"_": "invoice", "currency": "XTR", "flags": 0, "prices": [
            TL.from_dict({"_": "labeledPrice", "label": lbl, "amount": int(a)}) for lbl, a in prices]})

    @invoice_handler("payments.getPaymentForm")
    async def get_payment_form(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        spec, prices = invoice_spec(me, request.obj.invoice)
        logger.info("gifts: getPaymentForm user={u} invoice={t} -> {r}", u=me["id"], t=getattr(request.obj.invoice, "_", "?"),
                    r=(spec or {}).get("kind") or prices)
        if spec is None:
            return err(400, prices) if prices else None        # other invoice kinds: payments_final
        fid = secrets.randbits(63) or 1
        spec["total"] = sum(a for _, a in prices)
        _exec("INSERT INTO gift_forms (form_id, user_id, spec, date) VALUES (?,?,?,?)", (fid, me["id"], json.dumps(spec), _now()))
        if spec.get("kind") == "premium":
            # Premium for a friend (inputInvoicePremiumGiftStars/Code): the apps show it as an ordinary Stars payment
            # (title + recipient), not as a star-gift form - paymentFormStarGift left the confirm sheet unopened.
            to_ids = list(spec.get("tos") or [])
            months = int(spec.get("months") or 0)
            return {"_": "payments.paymentFormStars", "form_id": fid, "bot_id": to_ids[0] if to_ids else me["id"],
                    "title": "Telegram Premium", "description": f"Gift Premium for {months} months",
                    "invoice": form_tl(prices), "users": helpers.users_tl_for_ids(to_ids, me)}
        return {"_": "payments.paymentFormStarGift", "form_id": fid, "invoice": form_tl(prices)}

    @invoice_handler("payments.validateRequestedInfo")
    async def validate_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        spec, prices = invoice_spec(me, request.obj.invoice)
        if spec is None:
            return err(400, prices) if prices else None
        return {"_": "payments.validatedRequestedInfo"}

    async def pay_gift_form(client, request):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        f = _q("SELECT * FROM gift_forms WHERE form_id=? AND user_id=?", (o.form_id, me["id"])).fetchone()
        if f is None:
            return None                                          # not a gift form: payments_final
        if f["paid"]:
            return err(400, "FORM_ALREADY_PAID")
        spec, prices = invoice_spec(me, o.invoice)
        if spec is None:
            return err(400, prices or "INVOICE_INVALID")
        stored = json.loads(f["spec"])
        if {k: v for k, v in stored.items() if k != "total"} != spec:
            return err(400, "FORM_ID_INVALID")                  # the invoice differs from the form that was shown
        if sum(int(a) for _, a in prices) != int(stored.get("total", -1)):
            return err(400, "FORM_PRICE_CHANGED")               # цена изменилась после показа формы (владелец поднял цену лота и т.п.)
        kind = spec["kind"]
        try:
            if kind == "gift":
                res = await do_send(client, me, spec)
            elif kind == "upgrade":
                res = await do_upgrade(client, me, _saved(spec["row"]), spec["keep"])
            elif kind == "drop":
                res = await do_drop(client, me, _saved(spec["row"]))
            elif kind == "transfer":
                res = await do_transfer(client, me, _saved(spec["row"]), spec["to"])
            elif kind == "resale":
                res = await do_resale(client, me, spec["slug"], spec["to"])
            elif kind == "prepaid":
                res = await do_prepaid(client, me, _saved(spec["row"]))
            elif kind == "auction_bid":
                from velkryn.methods.payments import gift_market
                res = await gift_market.do_bid(helpers, me, spec)
            else:
                res = await do_premium(client, me, spec)
        except GiftError as ge:
            return err(400, str(ge))
        _exec("UPDATE gift_forms SET paid=1 WHERE form_id=?", (o.form_id,))
        return {"_": "payments.paymentResult", "updates": TL.from_dict(res) if isinstance(res, dict) else res}

    @invoice_handler("payments.sendStarsForm")
    async def send_stars_form(client, request, session_id):
        return await pay_gift_form(client, request)

    @invoice_handler("payments.sendPaymentForm")
    async def send_payment_form(client, request, session_id):
        cr = g(request.obj, "credentials", None)
        if cr is not None and getattr(cr, "_", "") != "inputPaymentCredentialsStars":
            f = _q("SELECT 1 FROM gift_forms WHERE form_id=?", (request.obj.form_id,)).fetchone()
            if f is not None:
                return err(400, "PAYMENT_PROVIDER_INVALID")
        return await pay_gift_form(client, request)

    # ---- catalogue
    def shop_rows():
        return _q("SELECT * FROM star_gifts WHERE hidden=0 ORDER BY sort, id").fetchall()

    @add("payments.getStarGifts")
    async def get_star_gifts(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        rows = shop_rows()
        h = catalogue_hash(rows)
        logger.info("gifts: getStarGifts user={u} client_layer={l} hash_in={hi} -> {n} gifts hash={h}",
                    u=me["id"], l=getattr(client, "layer", None), hi=request.obj.hash, n=len(rows), h=h)
        if request.obj.hash and request.obj.hash == h:
            return {"_": "payments.starGiftsNotModified"}
        return {"_": "payments.starGifts", "hash": h, "gifts": [gift_tl(r) for r in rows], "chats": [], "users": []}

    @add("payments.checkCanSendGift")
    async def check_can_send(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        er = can_send(me, None, request.obj.gift_id)
        if er in (None, "PREMIUM_ACCOUNT_REQUIRED"):
            if er:
                return {"_": "payments.checkCanSendGiftResultFail", "reason": _text("This gift requires Telegram Premium.")}
            return {"_": "payments.checkCanSendGiftResultOk"}
        if er == "STARGIFT_USAGE_LIMITED":
            return {"_": "payments.checkCanSendGiftResultFail", "reason": _text("This gift is sold out.")}
        return err(400, er)

    # ---- recipient actions
    @add("payments.convertStarGift")
    async def convert(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = resolve(me, request.obj.stargift)
        if row is None:
            return err(400, "STARGIFT_NOT_FOUND")
        old_msg = row["msg_id"]
        try:
            convert_gift(row)
        except GiftError as ge:
            return err(400, str(ge))
        if old_msg:
            eu = edit_update(me, old_msg, converted=True)
            if eu is not None:
                other = row["from_id"] or me["id"]
                await helpers.sync_updates(client, [eu], helpers.users_tl_for_ids({me["id"], other}, me), [], _now())
        return _ok()

    @add("payments.upgradeStarGift")
    async def upgrade(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = resolve(me, request.obj.stargift, allow_sender=True)
        if row is None:
            return err(400, "SAVED_ID_INVALID")
        try:
            return await do_upgrade(client, me, row, bool(g(request.obj, "keep_original_details", False)))
        except GiftError as ge:
            return err(400, str(ge))

    @add("payments.transferStarGift")
    async def transfer(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = resolve(me, request.obj.stargift)
        if row is None:
            return err(400, "SAVED_ID_INVALID")
        to_id = dest_id(helpers.resolve_input_peer(request.obj.to_id, me))
        if to_id is None:
            return err(400, "PEER_ID_INVALID")
        try:
            return await do_transfer(client, me, row, to_id)
        except GiftError as ge:
            return err(400, str(ge))

    @add("payments.updateStarGiftPrice")
    async def update_price(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = resolve(me, request.obj.stargift)
        if row is None:
            return err(400, "SAVED_ID_INVALID")
        amt = request.obj.resell_amount
        stars = getattr(amt, "amount", 0) if getattr(amt, "_", "") == "starsAmount" else 0
        try:
            set_price(row, stars)
        except GiftError as ge:
            return err(400, str(ge))
        return mx._empty_updates()

    # ---- unique gifts: look-ups
    @add("payments.getUniqueStarGift")
    async def get_unique(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = _q("SELECT * FROM saved_gifts WHERE is_unique=1 AND slug=?", (request.obj.slug,)).fetchone()
        if row is None:
            return err(400, "STARGIFT_SLUG_INVALID")
        return {"_": "payments.uniqueStarGift", "gift": gift_tl_for_row(row), "chats": [],
                "users": helpers.users_tl_for_ids(sorted(i for i in {row["owner_id"], me["id"]} if i > 0), me)}

    @add("payments.getResaleStarGifts")
    async def get_resale(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        o = request.obj
        try:
            off = int(o.offset) if o.offset else 0
        except ValueError:
            return err(400, "OFFSET_INVALID")
        lim = max(1, min(g(o, "limit", 0) or 50, 100))
        order = ("resell_stars ASC, id ASC" if g(o, "sort_by_price", False) else
                 "num ASC, id ASC" if g(o, "sort_by_num", False) else "date DESC, id DESC")
        rows = _q("SELECT * FROM saved_gifts WHERE is_unique=1 AND resell_stars>0 AND gift_id=? AND unsaved=0 ORDER BY "
                  + order, (o.gift_id,)).fetchall()
        flt = attr_filters(g(o, "attributes", None))
        counters = {}
        for r in rows:
            m, p, b = _row_attr_keys(r)
            if m is None:
                continue
            for kind, key in (("model", m), ("pattern", p), ("backdrop", b)):
                counters[(kind, key)] = counters.get((kind, key), 0) + 1
        rows = [r for r in rows if matches(r, flt)]
        page = rows[off:off + lim]
        d = {"_": "payments.resaleStarGifts", "count": len(rows), "gifts": [gift_tl_for_row(r) for r in page], "chats": [],
             "users": helpers.users_tl_for_ids(sorted(i for i in ({r["owner_id"] for r in page} | {me["id"]}) if i > 0), me)}
        if off + lim < len(rows):
            d["next_offset"] = str(off + lim)
        if off == 0:
            attrs = _q("SELECT * FROM star_gift_attrs WHERE gift_id=? OR gift_id=0 ORDER BY id",
                       (o.gift_id,)).fetchall()
            ah = zlib.crc32(",".join(str(a["id"]) for a in attrs).encode())
            if not g(o, "attributes_hash", 0) or o.attributes_hash != ah:
                d["attributes"] = [_attr_tl(a) for a in attrs]
                d["attributes_hash"] = ah
            cs = []
            for (kind, key), n in sorted(counters.items()):
                aid = ({"_": "starGiftAttributeIdModel", "document_id": key} if kind == "model" else
                       {"_": "starGiftAttributeIdPattern", "document_id": key} if kind == "pattern" else
                       {"_": "starGiftAttributeIdBackdrop", "backdrop_id": key})
                cs.append(TL.from_dict({"_": "starGiftAttributeCounter", "attribute": TL.from_dict(aid), "count": n}))
            d["counters"] = cs
        return d

    @add("payments.getUniqueStarGiftValueInfo")
    async def value_info(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        row = _q("SELECT * FROM saved_gifts WHERE slug=? AND is_unique=1", (request.obj.slug,)).fetchone()
        if row is None:
            return err(400, "STARGIFT_SLUG_INVALID")
        gid = row["gift_id"]
        sales = _q("SELECT * FROM gift_sales WHERE gift_id=? ORDER BY seq", (gid,)).fetchall()
        first = _q("SELECT * FROM gift_sales WHERE slug=? ORDER BY seq LIMIT 1", (row["slug"],)).fetchone()
        n, floor = _resale_stats(gid)
        recent = [s["stars"] for s in sales[-10:]]
        avg = int(sum(recent) / len(recent)) if recent else 0
        value = int((floor or avg) * 1.3)                      # USD cents, ~1.3 cents per Star
        d = {"_": "payments.uniqueStarGiftValueInfo", "currency": "USD", "value": value,
             "initial_sale_date": first["date"] if first else row["date"],
             "initial_sale_stars": first["stars"] if first else 0,
             "initial_sale_price": int((first["stars"] if first else 0) * 1.3)}
        if sales:
            d["last_sale_date"], d["last_sale_price"] = sales[-1]["date"], sales[-1]["stars"]
        if n:
            d["floor_price"], d["listed_count"] = int(floor), n
        if avg:
            d["average_price"] = avg
        return d

    # ---- upgrade info
    @add("payments.getStarGiftUpgradePreview")
    async def upgrade_preview(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        gr = _gift(request.obj.gift_id)
        if gr is None or not gr["upgrade_stars"]:
            return err(400, "STARGIFT_INVALID")
        sample = []
        for kind, n in (("model", 3), ("pattern", 3), ("backdrop", 3)):
            rows = _q("SELECT * FROM star_gift_attrs WHERE kind=? AND (gift_id=? OR gift_id=0) ORDER BY rarity DESC LIMIT ?",
                      (kind, gr["id"], n)).fetchall()
            sample += [_attr_tl(r) for r in rows]
        now = _now()
        return {"_": "payments.starGiftUpgradePreview", "sample_attributes": sample, "next_prices": [],
                "prices": [TL.from_dict({"_": "starGiftUpgradePrice", "date": now, "upgrade_stars": gr["upgrade_stars"]})]}

    @add("payments.getStarGiftUpgradeAttributes")
    async def upgrade_attributes(client, request, session_id):
        me, e = need(client)
        if e:
            return e
        gr = _gift(request.obj.gift_id)
        if gr is None or not gr["upgrade_stars"]:
            return err(400, "STARGIFT_INVALID")
        rows = _q("SELECT * FROM star_gift_attrs WHERE gift_id=? OR gift_id=0 ORDER BY id",
                  (gr["id"],)).fetchall()
        return {"_": "payments.starGiftUpgradeAttributes", "attributes": [_attr_tl(r) for r in rows]}

    # ---- Stars: top-up and Stars gifts through the store API
    async def store_stars(client, request, receipt_data, store="app", txn=None):
        """Hook for payments_final.store_purchase: Stars top-up / Stars gift. None = not a Stars purchase."""
        me, e = need(client)
        if e:
            return e
        p = request.obj.purpose
        t = getattr(p, "_", "")
        if t not in ("inputStorePaymentStarsTopup", "inputStorePaymentStarsGift"):
            return None
        if not receipt_data:
            return err(400, "RECEIPT_EMPTY")
        if not STORE_TRUST:
            return err(400, "PURPOSE_INVALID")            # receipts cannot be verified; the operator credits Stars
        stars = int(p.stars)
        try:
            if t == "inputStorePaymentStarsTopup":
                store_topup(me["id"], stars, store, txn)
                return mx._empty_updates()
            u = helpers.resolve_input_user(p.user_id, me)
            if u is None or u.get("bot"):
                return err(400, "USER_ID_INVALID")
            tx = store_topup(u["id"], stars, store, txn)
            res, _ = await post(client, me, me["id"], u["id"], me["id"], "gift_stars",
                                {"stars": stars, "currency": p.currency, "amount": p.amount, "tx_id": tx})
            return res
        except GiftError as ge:
            return err(400, str(ge))

    pilt.stars_store_purchase = store_stars
