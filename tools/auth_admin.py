"""Manage the accounts that have no phone-code login in a Velkryn database.

  python3 tools/auth_admin.py create-bot "Display name" username
  python3 tools/auth_admin.py list-bots
  python3 tools/auth_admin.py revoke-bot <bot_id|username>     # new token, old one stops working
  python3 tools/auth_admin.py web-token <phone|user_id> [--ttl SECONDS]
  python3 tools/auth_admin.py list-passkeys <phone|user_id>

create-bot prints the bot token ("<id>:<secret>") a client passes to
auth.importBotAuthorization. web-token prints a single-use token for
auth.importWebTokenAuthorization (default lifetime one hour).
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.db.auth_db as adb


def find_user(ref: str):
    if ref.isdigit() and len(ref) < 12:
        u = db.get_user(int(ref))
        if u:
            return u
    return db.get_user_by_phone(ref) or db.get_user_by_username(ref.lstrip("@"))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-bot"); c.add_argument("name"); c.add_argument("username")
    c.add_argument("--owner", help="user (id / phone / @username) who will manage the bot through bots.*")
    so = sub.add_parser("set-bot-owner"); so.add_argument("bot"); so.add_argument("owner", help="user, or '-' to clear")
    au = sub.add_parser("add-bot-username"); au.add_argument("bot"); au.add_argument("username")
    au.add_argument("--inactive", action="store_true")
    vf = sub.add_parser("set-bot-verifier"); vf.add_argument("bot"); vf.add_argument("icon", type=int, help="custom emoji document id")
    vf.add_argument("company"); vf.add_argument("--can-modify-description", action="store_true")
    vf.add_argument("--description")
    sub.add_parser("list-bots")
    r = sub.add_parser("revoke-bot"); r.add_argument("bot")
    w = sub.add_parser("web-token"); w.add_argument("user"); w.add_argument("--ttl", type=int, default=adb.WEB_TOKEN_TTL)
    p = sub.add_parser("list-passkeys"); p.add_argument("user")
    a = ap.parse_args()

    db.init_db()
    if a.cmd == "create-bot":
        owner = None
        if a.owner:
            owner = find_user(a.owner)
            if not owner:
                sys.exit("error: no such owner")
        try:
            bot, token = adb.create_bot(a.name, a.username, owner["id"] if owner else None)
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(f"bot @{bot['username']} (id {bot['id']})\ntoken: {token}")
    elif a.cmd in ("set-bot-owner", "add-bot-username", "set-bot-verifier"):
        import velkryn.methods.bots.bots as bots_mod
        bot = find_user(a.bot)
        if not bot or not bot.get("bot"):
            sys.exit("error: no such bot")
        try:
            if a.cmd == "set-bot-owner":
                owner = None if a.owner == "-" else find_user(a.owner)
                if a.owner != "-" and not owner:
                    sys.exit("error: no such user")
                bots_mod.set_bot_owner(bot["id"], owner["id"] if owner else None)
            elif a.cmd == "add-bot-username":
                bots_mod.add_bot_username(bot["id"], a.username, active=not a.inactive)
            else:
                bots_mod.set_bot_verifier(bot["id"], a.icon, a.company, a.can_modify_description, a.description)
        except ValueError as e:
            sys.exit(f"error: {e}")
        print("ok")
    elif a.cmd == "list-bots":
        for b in adb.list_bots():
            print(f"{b['id']}\t@{b['username']}\t{b['first_name']}\t{b['bot_token']}")
    elif a.cmd == "revoke-bot":
        bot = find_user(a.bot)
        if not bot or not bot.get("bot"):
            sys.exit("error: no such bot")
        print(f"new token for @{bot['username']}: {adb.revoke_bot_token(bot['id'])}")
    elif a.cmd == "web-token":
        user = find_user(a.user)
        if not user:
            sys.exit("error: no such user")
        print(adb.new_web_token(user["id"], a.ttl))
    elif a.cmd == "list-passkeys":
        user = find_user(a.user)
        if not user:
            sys.exit("error: no such user")
        for k in adb.list_passkeys(user["id"]):
            print(f"{k['credential_id']}\t{k['name']}\tsign_count={k['sign_count']}")


if __name__ == "__main__":
    main()
