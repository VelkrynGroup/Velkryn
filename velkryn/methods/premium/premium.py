"""Telegram Premium: a per-account subscription with an expiry date (table ``premium_subs``).

There is no real money on this server, so pressing "Subscribe" (store purchase of ``inputStorePaymentPremiumSubscription``),
gifting Premium or applying a gift code simply extends the subscription.  ``is_premium`` feeds the ``premium`` flag of
every ``user`` object, the ``help.getPremiumPromo`` screen and the "who may write to me" check.
"""
from __future__ import annotations

import time

import velkryn.db as db

DAY = 86400
# months -> (price in cents, store product id) shown in help.getPremiumPromo
PERIODS = ((1, 499, "telegram.premium.monthly"), (6, 2499, "telegram.premium.semiannual"),
           (12, 3999, "telegram.premium.annual"))


# key -> (default, premium).  Used by help.getConfig / help.getAppConfig (what the client shows) and by the handlers
# that enforce them.
LIMITS = {
    "dialogs_pinned": (5, 10),
    "dialog_filters": (10, 20),
    "stickers_faved": (5, 10),
    "saved_gifs": (100, 200),
    "about_length": (70, 140),
    "caption_length": (1024, 2048),
    "upload_max_fileparts": (4000, 8000),      # x 512 KiB: 2 GB / 4 GB
    "reactions_user_max": (1, 3),
    "channels": (500, 1000),                   # joined channels / supergroups
    "channels_public": (10, 20),               # public channels / supergroups the user owns
    "dialog_filters_chats": (100, 200),        # chats per folder
}


def channels_joined(uid: int) -> int:
    r = _conn().execute(
        "SELECT COUNT(*) FROM chat_participants p JOIN chats c ON c.id = p.chat_id "
        "WHERE p.user_id = ? AND c.kind IN ('broadcast', 'megagroup')", (uid,)).fetchone()
    return int(r[0])


def channels_public_owned(uid: int) -> int:
    r = _conn().execute(
        "SELECT COUNT(*) FROM chats WHERE creator_id = ? AND kind IN ('broadcast', 'megagroup') "
        "AND username IS NOT NULL AND username != ''", (uid,)).fetchone()
    return int(r[0])


def channels_full(uid: int) -> bool:
    return channels_joined(uid) >= limit(uid, "channels")


def public_full(uid: int) -> bool:
    return channels_public_owned(uid) >= limit(uid, "channels_public")


def limit(uid, key: str) -> int:
    d, p = LIMITS[key]
    return p if is_premium(uid) else d


def app_config_values(uid) -> dict:
    """help.getAppConfig entries: `<key>_limit_default` / `<key>_limit_premium`."""
    out = {}
    for k, (d, p) in LIMITS.items():
        # real app_config names: reactions_user_max_default, upload_max_fileparts_default, <key>_limit_default
        suffix = "" if k.endswith(("_max", "_fileparts")) else "_limit"
        out[f"{k}{suffix}_default"] = d
        out[f"{k}{suffix}_premium"] = p
    out["premium_purchase_blocked"] = False
    # Stars and gifts (without these the clients hide / disable the gift shop and the Stars screens)
    out.update({"stars_gifts_enabled": True, "stargifts_blocked": False, "stars_purchase_blocked": False,
                "stargifts_message_length_max": 255, "stargifts_convert_period_max": 7776000,
                "stargifts_pinned_to_top_limit": 6, "stars_paid_messages_available": True,
                "stars_usd_sell_rate_x1000": 1300.0, "stars_usd_withdraw_rate_x1000": 1300.0,
                "stars_subscription_amount_max": 10000, "stars_suggested_post_amount_max": 100000,
                "stargifts_collections_limit": 15, "stargifts_collection_gifts_limit": 1000})
    # Passkeys: the client shows "Passkeys" in Settings > Privacy and Security ONLY if settings_display_passkeys is
    # true (the official default is false); passkeys_account_passkeys_max is the per-account limit (default 5).
    # The server side (account.initPasskeyRegistration / registerPasskey / getPasskeys / deletePasskey and
    # auth.initPasskeyLogin / finishPasskeyLogin) lives in methods/auth/auth.py.  VELKRYN_PASSKEYS_UI=0 hides it.
    import os as _os
    out["settings_display_passkeys"] = _os.getenv("VELKRYN_PASSKEYS_UI", "1") != "0"
    out["passkeys_account_passkeys_max"] = 5
    out["no_forwards_request_expire_period"] = 3 * 86400  # content-protection requests (layer 225)
    # Emoji games: the CLIENT decides from these keys whether a message that is just one of these emoji goes out as
    # inputMediaDice (animated game, outcome rolled by the server) or as plain text (a static emoji). Without them
    # a lone football / dice was sent as text.  value / frame_start drive the "win" confetti effect.
    # Only games whose sticker set (>= 2 frames) is really on the server are advertised: for a game without frames the
    # client would send inputMediaDice, load an empty inputStickerSetDice and crash indexing the frame by `value`.
    # emojies_send_dice_success: value = winning outcome, frame_start = frame where the win effect starts.
    try:
        import velkryn.methods.db.sticker_db as _sdb
        _have = []
        for _e in ("\U0001F3B2", "\U0001F3AF", "\U0001F3C0", "\u26bd", "\u26bd\ufe0f", "\U0001F3B3", "\U0001F3B0"):
            if _sdb.dice_ready_set(_e) is not None:
                _have.append(_e)
    except Exception:
        _have = []
    _cfg = {"\U0001F3B2": (6, 62), "\U0001F3AF": (6, 62), "\U0001F3C0": (5, 110), "\u26bd": (5, 110),
            "\u26bd\ufe0f": (5, 110), "\U0001F3B0": (64, 110), "\U0001F3B3": (6, 110)}
    out["emojies_send_dice"] = _have
    out["emojies_send_dice_success"] = {
        _e: {"value": float(_cfg[_e][0]), "frame_start": float(_cfg[_e][1])}
        for _e in _have if _e != "\U0001F3B2"}   # the plain die has no win effect (like the official config)
    out["premium_bot_username"] = "PremiumBot"
    out["premium_invoice_slug"] = ""
    return out


def init_tables(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS premium_subs (user_id INTEGER PRIMARY KEY, until INTEGER NOT NULL);
    """)
    conn.commit()


def _conn():
    return db.get_conn()


def until_of(uid: int) -> int:
    r = _conn().execute("SELECT until FROM premium_subs WHERE user_id=?", (uid,)).fetchone()
    return int(r[0]) if r else 0


def is_premium(uid) -> bool:
    try:
        return bool(uid) and until_of(int(uid)) > time.time()
    except Exception:
        return False


def grant(uid: int, days: int) -> int:
    """Extend (or start) Premium by ``days``; returns the new expiry timestamp."""
    if days <= 0 or db.get_user(uid) is None:
        raise ValueError("bad days / user")
    now = int(time.time())
    new = max(until_of(uid), now) + days * DAY
    c = _conn()
    c.execute("INSERT INTO premium_subs (user_id, until) VALUES (?,?) "
              "ON CONFLICT(user_id) DO UPDATE SET until=excluded.until", (uid, new))
    c.commit()
    return new


def revoke(uid: int) -> None:
    c = _conn()
    c.execute("DELETE FROM premium_subs WHERE user_id=?", (uid,))
    c.commit()


def months_to_days(months: int) -> int:
    return 30 * months if months < 12 else 365 * (months // 12) + 30 * (months % 12)
