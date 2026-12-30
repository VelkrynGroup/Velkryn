"""Storage for the contacts system (everything under `contacts.*`).

Tables (all created idempotently by `init_tables`, called from db.init_db):

  contacts          the address book: one row per (owner, contact) with the
                    name the owner saved the person under, the phone they
                    saved, an optional note (TextWithEntities as JSON) and
                    `share_phone` (contacts.addContact add_phone_privacy_exception:
                    the owner lets this contact see the owner's phone)
  saved_contacts    phonebook entries imported with contacts.importContacts
                    whose phone has no account (yet) - contacts.getSaved /
                    resetSaved. They are promoted into `contacts`
                    automatically once somebody registers that phone.
  close_friends     contacts.editCloseFriends
  blocked_stories   "hide my stories from" list (contacts.block/unblock/
                    getBlocked/setBlocked with my_stories_from=true)
  top_peers         per (owner, category, peer) rating with exponential decay
                    (contacts.getTopPeers / resetTopPeerRating)
  contact_tokens    contacts.exportContactToken / importContactToken
  located           contacts.getLocated (people nearby)
  users (+columns)  top_peers_disabled, last_seen
  contacts_meta     one-off migration markers
"""
from __future__ import annotations

import json
import math
import secrets
import time

import velkryn.db as db

MASK64 = (1 << 64) - 1
# Telegram's default `rating_e_decay` (seconds) for top peers.
TOP_PEER_DECAY = 241920
TOKEN_TTL = 3600
MAX_CONTACTS = 20000

TOP_CATEGORIES = (
    "correspondents",
    "bots_pm",
    "bots_inline",
    "phone_calls",
    "forward_users",
    "forward_chats",
    "groups",
    "channels",
    "bots_app",
    "bots_guest_chat",   # layer 225: bots the user summoned with an @mention in a group they are not a member of
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def normalize_phone(phone) -> str:
    """Digits only: '+49 (151) 234-5678' -> '491512345678'."""
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


def telegram_hash(ids) -> int:
    """The 64-bit rolling hash Telegram clients use for `hash` parameters
    (getContacts, getTopPeers, ...), returned as a *signed* long."""
    h = 0
    for i in ids:
        h ^= h >> 21
        h ^= (h << 35) & MASK64
        h ^= h >> 4
        h = (h + (int(i) & MASK64)) & MASK64
    return h - (1 << 64) if h >= (1 << 63) else h


def _user_phone_sql() -> str:
    return "REPLACE(REPLACE(REPLACE(REPLACE(phone,'+',''),' ',''),'-',''),'(','')"


def find_user_by_phone(phone) -> dict | None:
    digits = normalize_phone(phone)
    if not digits:
        return None
    conn = db.get_conn()
    row = conn.execute(
        f"SELECT * FROM users WHERE REPLACE({_user_phone_sql()},')','') = ? LIMIT 1", (digits,)
    ).fetchone()
    if row is None:                                   # a collectible +888 number assigned to an account (display only)
        return db.get_user_by_assigned_number(digits)
    return db._row_to_user(row)


def init_tables(conn) -> None:
    db._ensure_columns(
        conn,
        "users",
        {
            "top_peers_disabled": "INTEGER NOT NULL DEFAULT 0",
            "last_seen": "INTEGER",
            # account.updateStatus(offline=true): the user asked to be shown as offline
            # even while a session is connected / active (cleared by offline=false).
            "presence_offline": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS contacts (
            owner_id    INTEGER NOT NULL,
            contact_id  INTEGER NOT NULL,
            first_name  TEXT NOT NULL DEFAULT '',
            last_name   TEXT NOT NULL DEFAULT '',
            phone       TEXT NOT NULL DEFAULT '',
            note        TEXT,
            share_phone INTEGER NOT NULL DEFAULT 0,
            date        INTEGER NOT NULL,
            PRIMARY KEY (owner_id, contact_id)
        );
        CREATE INDEX IF NOT EXISTS idx_contacts_contact ON contacts(contact_id);

        CREATE TABLE IF NOT EXISTS saved_contacts (
            owner_id    INTEGER NOT NULL,
            phone       TEXT NOT NULL,
            first_name  TEXT NOT NULL DEFAULT '',
            last_name   TEXT NOT NULL DEFAULT '',
            note        TEXT,
            date        INTEGER NOT NULL,
            PRIMARY KEY (owner_id, phone)
        );

        CREATE TABLE IF NOT EXISTS close_friends (
            owner_id  INTEGER NOT NULL,
            user_id   INTEGER NOT NULL,
            PRIMARY KEY (owner_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS blocked_stories (
            user_id  INTEGER NOT NULL,
            peer_id  INTEGER NOT NULL,
            date     INTEGER NOT NULL,
            PRIMARY KEY (user_id, peer_id)
        );

        CREATE TABLE IF NOT EXISTS top_peers (
            owner_id   INTEGER NOT NULL,
            category   TEXT NOT NULL,
            peer_kind  TEXT NOT NULL,
            peer_id    INTEGER NOT NULL,
            rating     REAL NOT NULL DEFAULT 0,
            date       INTEGER NOT NULL,
            PRIMARY KEY (owner_id, category, peer_kind, peer_id)
        );

        CREATE TABLE IF NOT EXISTS contact_tokens (
            token    TEXT PRIMARY KEY,
            user_id  INTEGER NOT NULL,
            expires  INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS located (
            user_id  INTEGER PRIMARY KEY,
            lat      REAL NOT NULL,
            lon      REAL NOT NULL,
            expires  INTEGER NOT NULL,
            date     INTEGER NOT NULL
        );

        -- contacts the owner deleted by hand: never auto-added again from dialogs
        CREATE TABLE IF NOT EXISTS contacts_dismissed (
            owner_id    INTEGER NOT NULL,
            contact_id  INTEGER NOT NULL,
            PRIMARY KEY (owner_id, contact_id)
        );

        CREATE TABLE IF NOT EXISTS contacts_meta (
            key    TEXT PRIMARY KEY,
            value  TEXT
        );
        """
    )
    _migrate_dialog_partners(conn)


def _migrate_dialog_partners(conn) -> None:
    """Before this module existed `contacts.getContacts` listed everybody the
    user had a private conversation with, and the "contacts" privacy rules
    used the same definition. Seed those people into the real address book
    once, so nobody's existing contact list or privacy audience shrinks."""
    row = conn.execute("SELECT 1 FROM contacts_meta WHERE key = 'seeded_from_dialogs'").fetchone()
    if row is not None:
        return
    now = int(time.time())
    conn.execute(
        """
        INSERT OR IGNORE INTO contacts (owner_id, contact_id, first_name, last_name, phone, date)
        SELECT p.owner_id, p.peer_id, COALESCE(u.first_name, ''), COALESCE(u.last_name, ''),
               COALESCE(u.phone, ''), ?
        FROM (
            SELECT from_user_id AS owner_id, to_user_id AS peer_id FROM messages
            WHERE to_user_id IS NOT NULL
            UNION
            SELECT to_user_id AS owner_id, from_user_id AS peer_id FROM messages
            WHERE to_user_id IS NOT NULL
        ) AS p
        JOIN users u ON u.id = p.peer_id
        WHERE p.owner_id != p.peer_id
        """,
        (now,),
    )
    conn.execute("INSERT OR REPLACE INTO contacts_meta (key, value) VALUES ('seeded_from_dialogs', '1')")


# ---------------------------------------------------------------------------
# address book
# ---------------------------------------------------------------------------

def seed_dialog_partners(owner_id: int) -> list[int]:
    """Everyone the owner has a private conversation with is in their
    contact list (that is what the Contacts screen always showed here), unless
    the owner deleted that contact by hand. Returns newly added ids."""
    conn = db.get_conn()
    rows = conn.execute(
        """
        SELECT u.id, u.first_name, u.last_name, u.phone FROM users u
        WHERE u.id != ?
          AND u.id IN (
              SELECT to_user_id FROM messages WHERE from_user_id = ? AND to_user_id IS NOT NULL
              UNION
              SELECT from_user_id FROM messages WHERE to_user_id = ?
          )
          AND u.id NOT IN (SELECT contact_id FROM contacts WHERE owner_id = ?)
          AND u.id NOT IN (SELECT contact_id FROM contacts_dismissed WHERE owner_id = ?)
        """,
        (owner_id, owner_id, owner_id, owner_id, owner_id),
    ).fetchall()
    now = int(time.time())
    for r in rows:
        conn.execute(
            "INSERT OR IGNORE INTO contacts (owner_id, contact_id, first_name, last_name, phone, date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (owner_id, r["id"], r["first_name"] or "", r["last_name"] or "", r["phone"] or "", now),
        )
    if rows:
        conn.commit()
    return [r["id"] for r in rows]


def get_contact(owner_id: int, contact_id: int) -> dict | None:
    row = db.get_conn().execute(
        "SELECT * FROM contacts WHERE owner_id = ? AND contact_id = ?", (owner_id, contact_id)
    ).fetchone()
    return dict(row) if row is not None else None


def is_contact(owner_id: int, contact_id: int) -> bool:
    return get_contact(owner_id, contact_id) is not None


def is_mutual(a_id: int, b_id: int) -> bool:
    return is_contact(a_id, b_id) and is_contact(b_id, a_id)


def count_contacts(owner_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM contacts WHERE owner_id = ?", (owner_id,)
    ).fetchone()["c"]


def list_contacts(owner_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM contacts WHERE owner_id = ? ORDER BY contact_id", (owner_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def contact_ids(owner_id: int) -> list[int]:
    return [r["contact_id"] for r in list_contacts(owner_id)]


def contact_of_ids(user_id: int) -> list[int]:
    """Everyone who has `user_id` in their address book."""
    rows = db.get_conn().execute(
        "SELECT owner_id FROM contacts WHERE contact_id = ?", (user_id,)
    ).fetchall()
    return [r["owner_id"] for r in rows]


def contacts_hash(owner_id: int) -> int:
    return telegram_hash(contact_ids(owner_id))


def upsert_contact(
    owner_id: int,
    contact_id: int,
    first_name: str,
    last_name: str,
    phone: str,
    note: dict | None = None,
    share_phone: bool | None = None,
    keep_note: bool = False,
) -> dict:
    """Insert or update an address-book entry.

    `note` is the TextWithEntities as {"text", "entities"} (None clears it
    unless `keep_note`); `share_phone` None leaves the stored flag untouched."""
    conn = db.get_conn()
    old = get_contact(owner_id, contact_id)
    note_json = json.dumps(note, ensure_ascii=False) if note else None
    if old is not None and keep_note:
        note_json = old["note"]
    share = int(bool(share_phone)) if share_phone is not None else (old["share_phone"] if old else 0)
    conn.execute(
        """
        INSERT INTO contacts (owner_id, contact_id, first_name, last_name, phone, note, share_phone, date)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (owner_id, contact_id) DO UPDATE SET
            first_name = excluded.first_name,
            last_name = excluded.last_name,
            phone = excluded.phone,
            note = excluded.note,
            share_phone = excluded.share_phone
        """,
        (owner_id, contact_id, first_name, last_name, phone, note_json, share,
         old["date"] if old else int(time.time())),
    )
    conn.execute("DELETE FROM contacts_dismissed WHERE owner_id = ? AND contact_id = ?", (owner_id, contact_id))
    # A phonebook entry for this number is now a real contact.
    digits = normalize_phone(phone)
    if digits:
        conn.execute("DELETE FROM saved_contacts WHERE owner_id = ? AND phone = ?", (owner_id, digits))
    conn.commit()
    return get_contact(owner_id, contact_id)


def set_note(owner_id: int, contact_id: int, note: dict | None) -> bool:
    conn = db.get_conn()
    if get_contact(owner_id, contact_id) is None:
        return False
    conn.execute(
        "UPDATE contacts SET note = ? WHERE owner_id = ? AND contact_id = ?",
        (json.dumps(note, ensure_ascii=False) if note else None, owner_id, contact_id),
    )
    conn.commit()
    return True


def parse_note(row: dict | None) -> dict | None:
    if not row or not row.get("note"):
        return None
    try:
        return json.loads(row["note"])
    except (TypeError, ValueError):
        return None


def delete_contacts(owner_id: int, contact_ids_: list[int]) -> list[int]:
    """Remove address-book entries (and the close-friend flag with them).
    Returns the ids that were really in the book."""
    conn = db.get_conn()
    removed = []
    for cid in contact_ids_:
        cur = conn.execute(
            "DELETE FROM contacts WHERE owner_id = ? AND contact_id = ?", (owner_id, cid)
        )
        if cur.rowcount:
            removed.append(cid)
        conn.execute("DELETE FROM close_friends WHERE owner_id = ? AND user_id = ?", (owner_id, cid))
        conn.execute(
            "INSERT OR IGNORE INTO contacts_dismissed (owner_id, contact_id) VALUES (?, ?)", (owner_id, cid)
        )
    conn.commit()
    return removed


def phone_visible_via_exception(owner_id: int, viewer_id: int) -> bool:
    """owner added viewer with add_phone_privacy_exception."""
    mine = get_contact(owner_id, viewer_id)
    return bool(mine and mine["share_phone"])


# ---------------------------------------------------------------------------
# phonebook entries without an account
# ---------------------------------------------------------------------------

def save_phonebook(owner_id: int, phone: str, first_name: str, last_name: str, note: dict | None) -> None:
    digits = normalize_phone(phone)
    if not digits:
        return
    conn = db.get_conn()
    conn.execute(
        """
        INSERT INTO saved_contacts (owner_id, phone, first_name, last_name, note, date)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (owner_id, phone) DO UPDATE SET
            first_name = excluded.first_name, last_name = excluded.last_name,
            note = excluded.note
        """,
        (owner_id, digits, first_name, last_name,
         json.dumps(note, ensure_ascii=False) if note else None, int(time.time())),
    )
    conn.commit()


def list_saved(owner_id: int) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT * FROM saved_contacts WHERE owner_id = ? ORDER BY date, phone", (owner_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def reset_saved(owner_id: int) -> int:
    conn = db.get_conn()
    cur = conn.execute("DELETE FROM saved_contacts WHERE owner_id = ?", (owner_id,))
    conn.commit()
    return cur.rowcount


def delete_saved_phones(owner_id: int, phones: list[str]) -> int:
    conn = db.get_conn()
    n = 0
    for p in phones:
        digits = normalize_phone(p)
        if digits:
            n += conn.execute(
                "DELETE FROM saved_contacts WHERE owner_id = ? AND phone = ?", (owner_id, digits)
            ).rowcount
    conn.commit()
    return n


def promote_saved(owner_id: int) -> list[int]:
    """Turn phonebook entries whose phone has since registered into real
    contacts. Returns the ids of newly added contacts."""
    added = []
    for s in list_saved(owner_id):
        u = find_user_by_phone(s["phone"])
        if u is None or u["id"] == owner_id:
            continue
        note = None
        if s.get("note"):
            try:
                note = json.loads(s["note"])
            except (TypeError, ValueError):
                note = None
        upsert_contact(owner_id, u["id"], s["first_name"], s["last_name"], s["phone"], note)
        added.append(u["id"])
    return added


# ---------------------------------------------------------------------------
# close friends
# ---------------------------------------------------------------------------

def get_close_friends(owner_id: int) -> list[int]:
    rows = db.get_conn().execute(
        "SELECT user_id FROM close_friends WHERE owner_id = ? ORDER BY user_id", (owner_id,)
    ).fetchall()
    return [r["user_id"] for r in rows]


def is_close_friend(owner_id: int, user_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM close_friends WHERE owner_id = ? AND user_id = ?", (owner_id, user_id)
    ).fetchone() is not None


def set_close_friends(owner_id: int, user_ids: list[int]) -> tuple[set[int], set[int]]:
    """Replace the list. Returns (added, removed)."""
    conn = db.get_conn()
    old = set(get_close_friends(owner_id))
    new = {int(u) for u in user_ids if int(u) != owner_id}
    conn.execute("DELETE FROM close_friends WHERE owner_id = ?", (owner_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO close_friends (owner_id, user_id) VALUES (?, ?)",
        [(owner_id, u) for u in sorted(new)],
    )
    conn.commit()
    return new - old, old - new


# ---------------------------------------------------------------------------
# "hide my stories from" list
# ---------------------------------------------------------------------------

def block_stories(user_id: int, peer_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO blocked_stories (user_id, peer_id, date) VALUES (?, ?, ?)",
        (user_id, peer_id, int(time.time())),
    )
    conn.commit()


def unblock_stories(user_id: int, peer_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM blocked_stories WHERE user_id = ? AND peer_id = ?", (user_id, peer_id))
    conn.commit()


def is_stories_blocked(user_id: int, peer_id: int) -> bool:
    return db.get_conn().execute(
        "SELECT 1 FROM blocked_stories WHERE user_id = ? AND peer_id = ?", (user_id, peer_id)
    ).fetchone() is not None


def list_blocked_stories(user_id: int, offset: int = 0, limit: int = 100) -> list[dict]:
    rows = db.get_conn().execute(
        "SELECT peer_id, date FROM blocked_stories WHERE user_id = ? ORDER BY date DESC, peer_id LIMIT ? OFFSET ?",
        (user_id, limit, offset),
    ).fetchall()
    return [dict(r) for r in rows]


def count_blocked_stories(user_id: int) -> int:
    return db.get_conn().execute(
        "SELECT COUNT(*) AS c FROM blocked_stories WHERE user_id = ?", (user_id,)
    ).fetchone()["c"]


# ---------------------------------------------------------------------------
# top peers
# ---------------------------------------------------------------------------

def top_peers_enabled(user_id: int) -> bool:
    row = db.get_conn().execute(
        "SELECT top_peers_disabled FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    return not (row is not None and row["top_peers_disabled"])


def set_top_peers_enabled(user_id: int, enabled: bool) -> None:
    conn = db.get_conn()
    conn.execute("UPDATE users SET top_peers_disabled = ? WHERE id = ?", (0 if enabled else 1, user_id))
    if not enabled:
        conn.execute("DELETE FROM top_peers WHERE owner_id = ?", (user_id,))
    conn.commit()


def bump_top_peer(owner_id: int, category: str, peer_kind: str, peer_id: int, now: int | None = None) -> None:
    """Register one more interaction: rating = rating * e^(-dt/decay) + 1."""
    if category not in TOP_CATEGORIES or not top_peers_enabled(owner_id):
        return
    now = now or int(time.time())
    conn = db.get_conn()
    row = conn.execute(
        "SELECT rating, date FROM top_peers WHERE owner_id = ? AND category = ? AND peer_kind = ? AND peer_id = ?",
        (owner_id, category, peer_kind, peer_id),
    ).fetchone()
    rating = 1.0
    if row is not None:
        rating = row["rating"] * math.exp(-max(0, now - row["date"]) / TOP_PEER_DECAY) + 1.0
    conn.execute(
        """
        INSERT INTO top_peers (owner_id, category, peer_kind, peer_id, rating, date)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (owner_id, category, peer_kind, peer_id) DO UPDATE SET
            rating = excluded.rating, date = excluded.date
        """,
        (owner_id, category, peer_kind, peer_id, rating, now),
    )
    conn.commit()


def list_top_peers(owner_id: int, category: str, offset: int = 0, limit: int = 100) -> tuple[int, list[dict]]:
    """(total, [{peer_kind, peer_id, rating}]) sorted by decayed rating."""
    now = int(time.time())
    rows = db.get_conn().execute(
        "SELECT peer_kind, peer_id, rating, date FROM top_peers WHERE owner_id = ? AND category = ?",
        (owner_id, category),
    ).fetchall()
    items = []
    for r in rows:
        decayed = r["rating"] * math.exp(-max(0, now - r["date"]) / TOP_PEER_DECAY)
        items.append({"peer_kind": r["peer_kind"], "peer_id": r["peer_id"], "rating": decayed})
    items.sort(key=lambda x: (-x["rating"], x["peer_id"]))
    return len(items), items[offset: offset + limit]


def reset_top_peer(owner_id: int, category: str, peer_kind: str, peer_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM top_peers WHERE owner_id = ? AND category = ? AND peer_kind = ? AND peer_id = ?",
        (owner_id, category, peer_kind, peer_id),
    )
    conn.commit()


def delete_top_peer_everywhere(owner_id: int, peer_kind: str, peer_id: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "DELETE FROM top_peers WHERE owner_id = ? AND peer_kind = ? AND peer_id = ?",
        (owner_id, peer_kind, peer_id),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# contact tokens (t.me/contact/<token>)
# ---------------------------------------------------------------------------

def create_contact_token(user_id: int) -> tuple[str, int]:
    conn = db.get_conn()
    now = int(time.time())
    conn.execute("DELETE FROM contact_tokens WHERE expires < ?", (now,))
    conn.execute("DELETE FROM contact_tokens WHERE user_id = ?", (user_id,))
    token = secrets.token_urlsafe(18)
    expires = now + TOKEN_TTL
    conn.execute(
        "INSERT INTO contact_tokens (token, user_id, expires) VALUES (?, ?, ?)", (token, user_id, expires)
    )
    conn.commit()
    return token, expires


def resolve_contact_token(token: str) -> int | None:
    row = db.get_conn().execute(
        "SELECT user_id, expires FROM contact_tokens WHERE token = ?", (token or "",)
    ).fetchone()
    if row is None or row["expires"] < int(time.time()):
        return None
    return row["user_id"]


# ---------------------------------------------------------------------------
# people nearby
# ---------------------------------------------------------------------------

def set_located(user_id: int, lat: float, lon: float, expires: int) -> None:
    conn = db.get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO located (user_id, lat, lon, expires, date) VALUES (?, ?, ?, ?, ?)",
        (user_id, lat, lon, expires, int(time.time())),
    )
    conn.commit()


def clear_located(user_id: int) -> None:
    conn = db.get_conn()
    conn.execute("DELETE FROM located WHERE user_id = ?", (user_id,))
    conn.commit()


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return int(2 * r * math.asin(min(1.0, math.sqrt(a))))


def nearby(user_id: int, lat: float, lon: float, radius_m: int = 100_000, limit: int = 100) -> list[dict]:
    now = int(time.time())
    conn = db.get_conn()
    conn.execute("DELETE FROM located WHERE expires < ?", (now,))
    conn.commit()
    rows = conn.execute("SELECT * FROM located WHERE user_id != ?", (user_id,)).fetchall()
    out = []
    for r in rows:
        d = haversine_m(lat, lon, r["lat"], r["lon"])
        if d <= radius_m:
            out.append({"user_id": r["user_id"], "distance": d, "expires": r["expires"]})
    out.sort(key=lambda x: (x["distance"], x["user_id"]))
    return out[:limit]


# ---------------------------------------------------------------------------
# presence
# ---------------------------------------------------------------------------

def touch_last_seen(user_id: int, now: int | None = None) -> None:
    conn = db.get_conn()
    conn.execute("UPDATE users SET last_seen = ? WHERE id = ?", (now or int(time.time()), user_id))
    conn.commit()


def set_presence_offline(user_id: int, offline: bool, now: int | None = None) -> None:
    """Record account.updateStatus. Going offline freezes `last_seen` at `now`
    (that is the "was online" time others see); going online clears the flag."""
    conn = db.get_conn()
    conn.execute("UPDATE users SET presence_offline = ?, last_seen = ? WHERE id = ?",
                 (1 if offline else 0, now or int(time.time()), user_id))
    conn.commit()


def is_presence_offline(user_id: int) -> bool:
    row = db.get_conn().execute("SELECT presence_offline FROM users WHERE id = ?", (user_id,)).fetchone()
    return bool(row is not None and row["presence_offline"])


def get_last_seen(user_id: int) -> int | None:
    row = db.get_conn().execute("SELECT last_seen FROM users WHERE id = ?", (user_id,)).fetchone()
    return row["last_seen"] if row is not None else None


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

def _like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_users_global(q: str, exclude_id: int, limit: int = 20) -> list[dict]:
    """Public search: users whose @username starts with q."""
    q = q.lstrip("@")
    if not q:
        return []
    rows = db.get_conn().execute(
        "SELECT * FROM users WHERE username IS NOT NULL AND username LIKE ? ESCAPE '\\' COLLATE NOCASE "
        "AND id != ? ORDER BY username COLLATE NOCASE LIMIT ?",
        (_like(q) + "%", exclude_id, limit),
    ).fetchall()
    return [db._row_to_user(r) for r in rows]


def search_public_chats(q: str, limit: int = 20) -> list[dict]:
    q = q.lstrip("@")
    if not q:
        return []
    rows = db.get_conn().execute(
        "SELECT * FROM chats WHERE username IS NOT NULL AND username LIKE ? ESCAPE '\\' COLLATE NOCASE "
        "ORDER BY username COLLATE NOCASE LIMIT ?",
        (_like(q) + "%", limit),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# auto-add on first conversation
# ---------------------------------------------------------------------------

def auto_add_on_first_message(sender_id: int, recipient_id: int) -> bool:
    """When two people exchange their very first message, add each of them to
    the other's address book (under their profile name) so the new dialog
    shows up in the contacts list. Later deletions stay deleted because this
    only fires while there is no history between the pair. Returns True if
    anything was added."""
    if sender_id == recipient_id:
        return False
    conn = db.get_conn()
    row = conn.execute(
        "SELECT 1 FROM messages WHERE (from_user_id = ? AND to_user_id = ?) "
        "OR (from_user_id = ? AND to_user_id = ?) LIMIT 1",
        (sender_id, recipient_id, recipient_id, sender_id),
    ).fetchone()
    if row is not None:
        return False
    added = False
    for owner, other in ((sender_id, recipient_id), (recipient_id, sender_id)):
        if get_contact(owner, other) is None:
            u = db.get_user(other)
            if u is not None:
                upsert_contact(owner, other, u["first_name"], u["last_name"], u["phone"])
                added = True
    return added
