"""System accounts, like the ones of the real Telegram:

  777000       "Telegram" (service notifications, phone +42777, verified, official avatar) - login codes arrive here
  93372553     @BotFather    - /newbot, /mybots, /token, /revoke
  5314653481   @PremiumBot   - /start, /status, /redeem <gift code>
  429000       @stickers     - /start, /mypacks
  178220800    @SpamBot      - /start

Login codes: the fixed debug code (11111, or VELKRYN_LOGIN_CODE); in strict messaging mode (VELKRYN_STRICT_MESSAGING=1) codes go out by SMS / e-mail instead and this chat is not used.  When the client asks for the code "in the app" it is
sent as a message from "Telegram" (777000) to the account the phone number belongs to; when it asks for SMS / a call
nothing is done.  Nobody can log in as a system account (+42777 is refused by auth.sendCode).
Users cannot write to "Telegram"; the bots answer commands through a wrapper around messages.sendMessage
(messages.startBot goes through it too).
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

from loguru import logger

import velkryn.db as db
from velkryn.tl import TL

TELEGRAM_ID = 777000
BOTFATHER_ID = 93372553
PREMIUM_BOT_ID = 5314653481
STICKERS_ID = 429000
SPAMBOT_ID = 178220800
AVATAR_PHOTO_ID = 7_770_000_000_001
AVATAR_PATH = Path(__file__).resolve().parents[2] / "assets" / "system_avatar.jpg"
ASSETS = AVATAR_PATH.parent
# account id -> (still image, optional mp4 for an animated avatar, photo id).  The photo id is what clients cache by:
# when a picture is replaced, give it a NEW id (the old row stays in the photo history, the new one becomes current).
AVATARS = {
    TELEGRAM_ID: ("system_avatar.jpg", None, AVATAR_PHOTO_ID),
    BOTFATHER_ID: ("avatar_botfather.jpg", None, 7_770_000_000_011),
    PREMIUM_BOT_ID: ("avatar_premium.jpg", "avatar_premium.mp4", 7_770_000_000_012),   # animated
    STICKERS_ID: ("avatar_stickers.jpg", None, 7_770_000_000_013),
}

ACCOUNTS = [
    {"id": TELEGRAM_ID, "phone": "42777", "first_name": "Telegram", "username": None, "bot": 0, "support": 1,
     "about": "Official notifications and login codes.", "avatar": True, "commands": []},
    {"id": BOTFATHER_ID, "phone": f"bot{BOTFATHER_ID}", "first_name": "BotFather", "username": "BotFather", "bot": 1,
     "about": "BotFather is the one bot to rule them all. Use it to create new bot accounts and manage your existing bots.",
     "description": "BotFather is the one bot to rule them all. Use it to create new bot accounts and manage your existing bots.",
     "commands": [("newbot", "create a new bot"), ("mybots", "list your bots"), ("token", "show a bot's token"),
                  ("revoke", "revoke a bot's token"), ("cancel", "cancel the current operation"), ("help", "show help")]},
    {"id": PREMIUM_BOT_ID, "phone": f"bot{PREMIUM_BOT_ID}", "first_name": "Premium Bot", "username": "PremiumBot", "bot": 1,
     "about": "Manage your Telegram Premium subscription.",
     "description": "This bot shows your Telegram Premium status and redeems Premium gift codes.",
     "commands": [("start", "show Premium plans"), ("status", "your Premium status"),
                  ("redeem", "redeem a Premium gift code"), ("help", "show help")]},
    {"id": STICKERS_ID, "phone": f"bot{STICKERS_ID}", "first_name": "Stickers", "username": "stickers", "bot": 1,
     "about": "Create and manage sticker sets.",
     "description": "Use this bot to see and manage your sticker sets.",
     "commands": [("mypacks", "list your sticker sets"), ("delpack", "delete a sticker set"), ("help", "show help")]},
    {"id": SPAMBOT_ID, "phone": f"bot{SPAMBOT_ID}", "first_name": "Spam Info Bot", "username": "SpamBot", "bot": 1,
     "about": "Check whether your account has limitations.",
     "description": "Check whether your account is limited and find out why.",
     "commands": [("start", "check my account")]},
]
for _a in ACCOUNTS:
    _a.setdefault("support", 0)
BY_ID = {a["id"]: a for a in ACCOUNTS}
NOREPLY_TEXT = ("Login code: {code}. Do not give this code to anyone, even if they say they are from Telegram!\n\n"
                "❗️This code can be used to log in to your Telegram account. We never ask it for anything else.\n\n"
                "If you didn't request this code by trying to log in on another device, simply ignore this message.")

_H = None
_PILT = None


# ------------------------------------------------------------------ accounts
def is_system(user_id) -> bool:
    return user_id in BY_ID


def is_system_phone(phone: str | None) -> bool:
    digits = re.sub(r"\D", "", phone or "")
    return digits == "42777" or digits == "777000"


def ensure_accounts() -> None:
    """Create / refresh the system accounts (idempotent). Must run after db.init_db()."""
    conn = db.get_conn()
    db._ensure_columns(conn, "users", {"verified": "INTEGER NOT NULL DEFAULT 0", "support": "INTEGER NOT NULL DEFAULT 0",
                                       "system": "INTEGER NOT NULL DEFAULT 0"})
    conn.execute("CREATE TABLE IF NOT EXISTS system_bot_state (user_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, "
                 "state TEXT NOT NULL, data TEXT, PRIMARY KEY (user_id, bot_id))")
    conn.commit()
    import velkryn.methods.db.auth_db as adb          # makes sure the bot columns exist
    try:
        adb.init_tables(conn)
    except Exception:
        pass
    import secrets
    for a in ACCOUNTS:
        row = conn.execute("SELECT id FROM users WHERE id = ?", (a["id"],)).fetchone()
        if row is None:
            if a["username"] and db.username_taken(a["username"]):
                logger.warning("system account {u}: username already taken, skipped", u=a["username"])
                continue
            conn.execute("INSERT INTO users (id, phone, first_name, last_name, username, about, access_hash, created_at, "
                         "bot, verified, support, system) VALUES (?,?,?,?,?,?,?,?,?,1,?,1)",
                         (a["id"], a["phone"], a["first_name"], "", a["username"], a["about"], secrets.randbits(62),
                          int(time.time()), a["bot"], a["support"]))
        else:
            conn.execute("UPDATE users SET first_name=?, about=?, bot=?, verified=1, support=?, system=1 WHERE id=?",
                         (a["first_name"], a["about"], a["bot"], a["support"], a["id"]))
        if a["commands"]:
            conn.execute("INSERT OR REPLACE INTO bot_commands (bot_id, scope, peer_id, user_id, lang, commands) "
                         "VALUES (?, 'default', 0, 0, '', ?)",
                         (a["id"], json.dumps([{"command": c, "description": d} for c, d in a["commands"]])))
        if a.get("description"):
            conn.execute("INSERT OR REPLACE INTO bot_info_texts (bot_id, lang, name, about, description) VALUES (?, '', ?, ?, ?)",
                         (a["id"], a["first_name"], a["about"], a["description"]))
    conn.commit()
    apply_avatars()


def apply_avatars() -> None:
    """Give the system accounts their avatars (idempotent; runs on every start)."""
    for uid, (still, video, pid) in AVATARS.items():
        still_path = ASSETS / still
        if not still_path.exists():
            logger.warning("system avatar {f} is missing", f=still)
            continue
        user = db.get_user(uid)
        if user is None:
            continue
        try:
            if user.get("photo_id") != pid:
                if db.get_user_photo_by_id(pid) is None:
                    db.add_user_photo(uid, pid, still_path.read_bytes())
                else:
                    db.set_current_user_photo(uid, pid)
            if video is not None and (ASSETS / video).exists():
                data = (ASSETS / video).read_bytes()
                if db.get_photo_video(pid) != data:
                    db.set_photo_video(pid, data)
        except Exception:
            logger.exception("system avatar for {u}", u=uid)


# ------------------------------------------------------------------ delivering messages
async def send_text(to_user_id: int, from_id: int, text: str, entities: list | None = None) -> None:
    """A message from a system account to a user, pushed to all of the user's sessions."""
    user = db.get_user(to_user_id)
    if user is None or _H is None:
        return
    m = db.send_message(from_id, to_user_id, text, entities)
    row = db.get_message(m["id"])
    # A real pts is required: with pts=0 the client treats the update as already applied and drops it, and
    # getDifference could never replay it either (nothing was journaled).  Same as the regular private-message path.
    pts = db.alloc_user_pts(to_user_id, 1, message_id=m["id"])
    ups = [TL.from_dict({"_": "updateNewMessage", "message": _H.row_to_tl_message(row, to_user_id),
                         "pts": pts, "pts_count": 1})]
    env = TL.from_dict(_H.build_updates(ups, _H.users_tl_for_ids({from_id, to_user_id}, user), [], int(time.time())))
    try:
        await _PILT.push_to_users({to_user_id}, env)
    except Exception:
        logger.exception("system message push")


async def deliver_login_code(phone: str, code: str, attempt: int) -> None:
    """In-app delivery only (attempt 0). SMS / call deliveries (attempt >= 1) do nothing."""
    if attempt != 0:
        return
    user = db.get_user_by_phone(phone) or db.get_user_by_phone(phone.lstrip("+")) or db.get_user_by_phone("+" + phone.lstrip("+"))
    if user is None or is_system(user["id"]):
        return
    await send_text(user["id"], TELEGRAM_ID, NOREPLY_TEXT.format(code=code))


# ------------------------------------------------------------------ bot replies
def _state(uid, bot_id):
    r = db.get_conn().execute("SELECT state, data FROM system_bot_state WHERE user_id=? AND bot_id=?", (uid, bot_id)).fetchone()
    return (r["state"], json.loads(r["data"] or "{}")) if r else (None, {})


def _set_state(uid, bot_id, state, data=None):
    conn = db.get_conn()
    if state is None:
        conn.execute("DELETE FROM system_bot_state WHERE user_id=? AND bot_id=?", (uid, bot_id))
    else:
        conn.execute("INSERT OR REPLACE INTO system_bot_state VALUES (?,?,?,?)", (uid, bot_id, state, json.dumps(data or {})))
    conn.commit()


def _owned_bots(uid):
    return [dict(r) for r in db.get_conn().execute(
        "SELECT u.* FROM users u JOIN bot_owners o ON o.bot_id = u.id WHERE o.owner_id = ? AND u.system = 0 ORDER BY u.id",
        (uid,))]


def _find_owned(uid, name):
    name = (name or "").strip().lstrip("@").lower()
    for b in _owned_bots(uid):
        if (b["username"] or "").lower() == name:
            return b
    return None


def _cmd(text):
    t = (text or "").strip()
    if not t.startswith("/"):
        return None, t
    head, _, rest = t.partition(" ")
    return head[1:].split("@")[0].lower(), rest.strip()


def botfather(user, text):
    import velkryn.methods.db.auth_db as adb
    cmd, arg = _cmd(text)
    state, data = _state(user["id"], BOTFATHER_ID)
    if cmd == "cancel":
        _set_state(user["id"], BOTFATHER_ID, None)
        return "The command has been cancelled. Anything else I can do for you?\n\nSend /help for a list of commands."
    if cmd in ("start", "help"):
        return ("I can help you create and manage Telegram bots.\n\nYou can control me by sending these commands:\n\n"
                "/newbot - create a new bot\n/mybots - list your bots\n/token - get a bot's token (/token @username)\n"
                "/revoke - revoke the token of a bot (/revoke @username)\n/cancel - cancel the current operation")
    if cmd == "newbot":
        _set_state(user["id"], BOTFATHER_ID, "name")
        return "Alright, a new bot. How are we going to call it? Please choose a name for your bot."
    if cmd == "mybots":
        bots = _owned_bots(user["id"])
        if not bots:
            return "You have currently no bots. Use /newbot to create one."
        return "Choose a bot from the list below:\n\n" + "\n".join("@" + (b["username"] or str(b["id"])) for b in bots)
    if cmd in ("token", "revoke"):
        b = _find_owned(user["id"], arg)
        if b is None:
            return f"Usage: /{cmd} @username - the bot must be one of yours (see /mybots)."
        tok = adb.revoke_bot_token(b["id"]) if cmd == "revoke" else b.get("bot_token")
        head = "Token for the bot has been revoked. New token is:" if cmd == "revoke" else f"Token for @{b['username']}:"
        return f"{head}\n\n{tok}"
    if state == "name":
        name = (text or "").strip()
        if not name or len(name) > 64 or name.startswith("/"):
            return "Sorry, this name is not valid. Please choose a name for your bot (up to 64 characters)."
        _set_state(user["id"], BOTFATHER_ID, "username", {"name": name})
        return ("Good. Now let's choose a username for your bot. It must end in `bot`. "
                "Like this, for example: TetrisBot or tetris_bot.")
    if state == "username":
        uname = (text or "").strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", uname) or not uname.lower().endswith("bot"):
            return "Sorry, this username is invalid. It must be 5-32 characters, use latin letters, digits and _, and end in `bot`."
        if db.username_taken(uname):
            return "Sorry, this username is already taken. Please try something different."
        try:
            bot, token = adb.create_bot(data["name"], uname, user["id"])
        except ValueError:
            return "Sorry, this username is already taken. Please try something different."
        _set_state(user["id"], BOTFATHER_ID, None)
        return (f"Done! Congratulations on your new bot. You will find it at t.me/{bot['username']}.\n\n"
                f"Use this token to access the HTTP API:\n{token}\n\nKeep your token secure and store it safely, "
                "it can be used by anyone to control your bot.")
    return "I don't understand. Send /help to see what I can do."


def premium_bot(user, text):
    import velkryn.methods.premium.premium as premium
    import velkryn.methods.payments.payments as pay
    cmd, arg = _cmd(text)
    until = premium.until_of(user["id"])
    active = until > time.time()
    status = ("Your Telegram Premium is active until " + time.strftime("%Y-%m-%d", time.gmtime(until)) + ".") if active \
        else "You don't have Telegram Premium."
    if cmd == "status":
        return status
    if cmd == "redeem":
        if not arg:
            return "Send /redeem <code> with a Premium gift code (or the t.me/giftcode/ link)."
        slug = arg.rstrip("/").split("/")[-1]
        row = db.get_conn().execute("SELECT * FROM gift_codes WHERE slug=?", (slug,)).fetchone()
        if row is None:
            return "This gift code is invalid."
        if row["used_by"]:
            return "This gift code has already been used."
        premium.grant(user["id"], row["days"])
        db.get_conn().execute("UPDATE gift_codes SET used_by=?, used_date=? WHERE slug=?", (user["id"], int(time.time()), slug))
        db.get_conn().commit()
        return f"Done! Telegram Premium was added to your account for {row['days']} days."
    if cmd in ("start", "help", None):
        plans = "\n".join(f"• {m} month{'s' if m > 1 else ''}: ${c / 100:.2f}" for m, c, _ in premium.PERIODS)
        return (f"{status}\n\nPlans:\n{plans}\n\nSubscribe in the app: Settings → Telegram Premium, or pay with Stars. "
                "Commands: /status, /redeem <code>.")
    return "Send /help to see what I can do."


def stickers_bot(user, text):
    import velkryn.methods.db.sticker_db as sdb
    cmd, arg = _cmd(text)
    if cmd == "mypacks":
        rows = db.get_conn().execute("SELECT * FROM sticker_sets WHERE owner_id=? ORDER BY id", (user["id"],)).fetchall()
        if not rows:
            return "You have no sticker sets yet. Create one from the sticker panel of the app."
        return "Your sticker sets:\n\n" + "\n".join(f"{r['title']} - t.me/addstickers/{r['short_name']}" for r in rows)
    if cmd == "delpack":
        short = arg.rstrip("/").split("/")[-1]
        row = sdb.get_set_by_short_name(short) if short else None
        if row is None or row["owner_id"] != user["id"]:
            return "Usage: /delpack <short name> - the set must be yours (see /mypacks)."
        sdb.delete_set(row["id"])
        return f"Sticker set {row['title']} was deleted."
    return ("Hi! I help with sticker sets.\n\n/mypacks - list your sticker sets\n/delpack - delete one of your sets\n\n"
            "New sets are created from the sticker panel of the app.")


def spam_bot(user, text):
    return "Good news, no limits are currently applied to your account. You're free as a bird!"


REPLIES = {BOTFATHER_ID: botfather, PREMIUM_BOT_ID: premium_bot, STICKERS_ID: stickers_bot, SPAMBOT_ID: spam_bot}


async def bot_reply(bot_id: int, user: dict, text: str) -> None:
    fn = REPLIES.get(bot_id)
    if fn is None:
        return
    try:
        out = fn(user, text)
    except Exception:
        logger.exception("system bot {b}", b=bot_id)
        out = "Something went wrong. Please try again later."
    if out:
        await asyncio.sleep(0.3)
        await send_text(user["id"], bot_id, out)


# ------------------------------------------------------------------ wiring
def register(pilt, helpers) -> None:
    global _H, _PILT
    _H, _PILT = helpers, pilt
    ensure_accounts()
    chain = pilt.handlers.get("messages.sendMessage")
    if not chain:
        return
    orig = chain[0]

    async def send_message(client, request, session_id):
        o = request.obj
        me = helpers.current_user(client)
        target = None
        if me is not None and getattr(o, "peer", None) is not None:
            r = helpers.resolve_input_peer(o.peer, me)
            if r is not None and r[0] == "user" and is_system(r[1]["id"]):
                target = r[1]
        if target is not None and target["id"] == TELEGRAM_ID:
            return {"_": "rpc_error", "error_code": 403, "error_message": "CHAT_WRITE_FORBIDDEN"}
        res = await orig(client, request, session_id)
        if target is not None and not (isinstance(res, dict) and res.get("_") == "rpc_error"):
            asyncio.get_running_loop().create_task(bot_reply(target["id"], me, getattr(o, "message", "") or ""))
        return res

    chain[0] = send_message
