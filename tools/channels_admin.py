"""Manage collectible (extra) usernames of channels / supergroups.

  python3 tools/channels_admin.py list-usernames <channel_id|username>
  python3 tools/channels_admin.py assign-username <channel_id|username> <new_username> [--inactive]
  python3 tools/channels_admin.py remove-username <channel_id|username> <username>

Collectible usernames are what the real service sells on Fragment. Here the
operator assigns them; the channel owner then switches them on/off and
reorders them with channels.toggleUsername / reorderUsernames.
"""
import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.db.channels_db as chdb


def find_channel(ref: str):
    chat = None
    if ref.lstrip("-").isdigit():
        chat = db.get_chat(int(ref))
    if chat is None:
        chat = db.get_chat_by_username(ref.lstrip("@"))
    if chat is None or chat["kind"] not in ("megagroup", "broadcast"):
        sys.exit("error: no such channel")
    return chat


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    l = sub.add_parser("list-usernames"); l.add_argument("channel")
    a_ = sub.add_parser("assign-username"); a_.add_argument("channel"); a_.add_argument("username")
    a_.add_argument("--inactive", action="store_true")
    r = sub.add_parser("remove-username"); r.add_argument("channel"); r.add_argument("username")
    a = ap.parse_args()

    db.init_db()
    chat = find_channel(a.channel)
    if a.cmd == "list-usernames":
        rows = chdb.get_usernames(chat["id"])
        if not rows:
            print(f"@{chat['username']}" if chat.get("username") else "(no usernames)")
        for u in rows:
            print(f"@{u['username']}\t{'editable' if u['editable'] else 'collectible'}\t"
                  f"{'active' if u['active'] else 'inactive'}")
    elif a.cmd == "assign-username":
        name = a.username.lstrip("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]", name):
            sys.exit("error: invalid username")
        try:
            chdb.add_collectible_username(chat["id"], name, active=not a.inactive)
        except ValueError as e:
            sys.exit(f"error: {e}")
        print(f"@{name} assigned to channel {chat['id']}")
    elif a.cmd == "remove-username":
        chdb.remove_collectible_username(chat["id"], a.username.lstrip("@"))
        print("removed")


if __name__ == "__main__":
    main()
