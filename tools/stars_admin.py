"""Stars and gift shop administration.

  python3 tools/stars_admin.py balance <phone|user_id|@username>
  python3 tools/stars_admin.py credit <user> <stars>
  python3 tools/stars_admin.py list-gifts
  python3 tools/stars_admin.py add-gift "Title" <stars> [--emoji E] [--shape star5|star8|heart|diamond|hexagon|circle|square]
                               [--color #RRGGBB] [--upgrade-stars N] [--supply N] [--premium-only]
  python3 tools/stars_admin.py restock <gift_id> <count>
  python3 tools/stars_admin.py give-gift <user> <gift_id> [--from <user>] [--message TEXT]
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.payments.payments as pay
import velkryn.methods.payments.gifts as gifts


def find_user(ref):
    u = db.get_user(int(ref)) if ref.isdigit() and len(ref) < 12 else None
    u = u or db.get_user_by_phone(ref) or db.get_user_by_username(ref.lstrip("@"))
    if not u:
        sys.exit(f"error: no such user {ref}")
    return u


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("balance").add_argument("user")
    c = sub.add_parser("credit"); c.add_argument("user"); c.add_argument("stars", type=int)
    sub.add_parser("list-gifts")
    a = sub.add_parser("add-gift"); a.add_argument("title"); a.add_argument("stars", type=int)
    a.add_argument("--emoji", default="\U0001F381"); a.add_argument("--shape", default="star5")
    a.add_argument("--color", default="#FFC83D"); a.add_argument("--upgrade-stars", type=int, default=0)
    a.add_argument("--supply", type=int, default=0); a.add_argument("--premium-only", action="store_true")
    r = sub.add_parser("restock"); r.add_argument("gift_id", type=int); r.add_argument("count", type=int)
    gv = sub.add_parser("give-gift"); gv.add_argument("user"); gv.add_argument("gift_id", type=int)
    gv.add_argument("--from", dest="frm"); gv.add_argument("--message")
    args = ap.parse_args()
    db.init_db()
    if args.cmd == "balance":
        u = find_user(args.user); print(f"{u['id']}: {pay.balance_of(u['id'])} Stars")
    elif args.cmd == "credit":
        u = find_user(args.user); pay.credit_stars(u["id"], args.stars, "Operator credit")
        print(f"{u['id']}: {pay.balance_of(u['id'])} Stars")
    elif args.cmd == "list-gifts":
        gifts.seed_catalogue()
        for g in db.get_conn().execute("SELECT * FROM star_gifts ORDER BY sort"):
            lim = f" {g['remains']}/{g['total']}" if g["total"] else ""
            print(f"{g['id']}  {g['title']:<14} {g['stars']:>5}★  upgrade {g['upgrade_stars']}{lim}{' SOLD OUT' if g['sold_out'] else ''}")
    elif args.cmd == "add-gift":
        print("gift id", gifts.add_gift(args.title, args.stars, emoji=args.emoji, shape=args.shape, color=args.color,
                                         upgrade_stars=args.upgrade_stars, supply=args.supply,
                                         require_premium=args.premium_only))
    elif args.cmd == "restock":
        gifts.restock_gift(args.gift_id, args.count)
    elif args.cmd == "give-gift":
        u = find_user(args.user)
        print("saved gift", gifts.give_gift(u["id"], args.gift_id, find_user(args.frm)["id"] if args.frm else None, args.message))


if __name__ == "__main__":
    main()
