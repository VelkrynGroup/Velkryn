"""Marketplace (Fragment site) administration: list usernames and +888 numbers for sale, moderate ads.

Usernames:
  python3 tools/fragment_admin.py username-add <name> <stars> [--force]      # list one username (refuses taken names unless --force)
  python3 tools/fragment_admin.py username-import <file> <stars>             # one name per line, or "name stars"; '#' comments
  python3 tools/fragment_admin.py username-price <name> <stars>
  python3 tools/fragment_admin.py username-remove <name>                     # only while it is on sale
  python3 tools/fragment_admin.py username-list [--status sale|sold|taken]
Anonymous numbers (+888 xxxx xxxx):
  python3 tools/fragment_admin.py number-add <888xxxxxxxx> <stars>
  python3 tools/fragment_admin.py number-gen <count> <stars> [--vanity]      # random free numbers (--vanity: only pretty ones)
  python3 tools/fragment_admin.py number-price <number> <stars>
  python3 tools/fragment_admin.py number-remove <number>                     # only while it is on sale
  python3 tools/fragment_admin.py number-list [--status sale|sold]
Ads (only needed with VELKRYN_FRAGMENT_ADS_MODERATION=1):
  python3 tools/fragment_admin.py ads-list [--status pending|active|stopped|expired|rejected]
  python3 tools/fragment_admin.py ads-approve <id>
  python3 tools/fragment_admin.py ads-reject <id>                            # the Stars are returned to the advertiser
  python3 tools/fragment_admin.py stats
  python3 tools/fragment_admin.py demo                                       # fill the shop with sample usernames and numbers
The running server reads everything from the database, so nothing has to be restarted.
"""
import argparse
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.payments.payments as pay
from velkryn.web import fragment as fr

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
NUM_RE = re.compile(r"^888\d{8}$")


def die(msg):
    sys.exit(f"error: {msg}")


def norm_number(raw):
    d = re.sub(r"[\s\-+()]", "", raw)
    if not NUM_RE.match(d):
        die(f"bad number {raw!r}: anonymous numbers are 11 digits starting with 888")
    return d


def add_username(name, stars, force=False):
    name = name.lstrip("@")
    if not NAME_RE.match(name):
        die(f"bad username {name!r} (letter first, 4-32 letters / digits / underscores)")
    if stars <= 0:
        die("price must be positive")
    c = db.get_conn()
    if c.execute("SELECT 1 FROM fr_usernames WHERE username=?", (name,)).fetchone():
        die(f"@{name} is already listed")
    if not force and (db.get_user_by_username(name) or db.get_chat_by_username(name)):
        die(f"@{name} is used by a regular account (use --force to list it anyway)")
    c.execute("INSERT INTO fr_usernames (username, price, status, listed) VALUES (?,?, 'sale', ?)", (name, stars, fr.now()))
    c.commit()


def vanity(d):
    t = d[3:]
    return len(set(t)) <= 3 or t[:4] == t[4:] or t == t[::-1] or re.search(r"(\d)\1{3}", t) is not None


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("username-add"); a.add_argument("name"); a.add_argument("stars", type=int); a.add_argument("--force", action="store_true")
    a = sub.add_parser("username-import"); a.add_argument("file"); a.add_argument("stars", type=int)
    a = sub.add_parser("username-price"); a.add_argument("name"); a.add_argument("stars", type=int)
    a = sub.add_parser("username-remove"); a.add_argument("name")
    a = sub.add_parser("username-list"); a.add_argument("--status")
    a = sub.add_parser("number-add"); a.add_argument("number"); a.add_argument("stars", type=int)
    a = sub.add_parser("number-gen"); a.add_argument("count", type=int); a.add_argument("stars", type=int); a.add_argument("--vanity", action="store_true")
    a = sub.add_parser("number-price"); a.add_argument("number"); a.add_argument("stars", type=int)
    a = sub.add_parser("number-remove"); a.add_argument("number")
    a = sub.add_parser("number-list"); a.add_argument("--status")
    a = sub.add_parser("ads-list"); a.add_argument("--status")
    a = sub.add_parser("ads-approve"); a.add_argument("id", type=int)
    a = sub.add_parser("ads-reject"); a.add_argument("id", type=int)
    sub.add_parser("stats")
    sub.add_parser("demo")
    args = ap.parse_args()
    db.init_db()
    fr.init_tables()
    c = db.get_conn()

    if args.cmd == "username-add":
        add_username(args.name, args.stars, args.force); print(f"listed @{args.name.lstrip('@')} for {args.stars} Stars")
    elif args.cmd == "username-import":
        n = 0
        for line in Path(args.file).read_text(encoding="utf8").splitlines():
            line = line.split("#")[0].strip()
            if not line:
                continue
            parts = line.split()
            try:
                add_username(parts[0], int(parts[1]) if len(parts) > 1 else args.stars); n += 1
            except SystemExit as e:
                print(e, file=sys.stderr)
        print(f"listed {n} usernames")
    elif args.cmd == "username-price":
        cur = c.execute("UPDATE fr_usernames SET price=? WHERE username=? AND status='sale'", (args.stars, args.name.lstrip("@")))
        c.commit()
        print("ok" if cur.rowcount else "not on sale")
    elif args.cmd == "username-remove":
        cur = c.execute("DELETE FROM fr_usernames WHERE username=? AND status IN ('sale','taken')", (args.name.lstrip("@"),))
        c.commit()
        print("removed" if cur.rowcount else "not found or already sold")
    elif args.cmd == "username-list":
        q = "SELECT * FROM fr_usernames" + (" WHERE status=?" if args.status else "") + " ORDER BY listed DESC"
        for r in c.execute(q, (args.status,) if args.status else ()):
            who = f"  owner {r['owner_id']}" if r["owner_id"] else ""
            print(f"@{r['username']:<32} {r['price']:>8}\u2605  {r['status']}{who}")
    elif args.cmd == "number-add":
        d = norm_number(args.number)
        if args.stars <= 0:
            die("price must be positive")
        if c.execute("SELECT 1 FROM fr_numbers WHERE number=?", (d,)).fetchone():
            die("already listed")
        c.execute("INSERT INTO fr_numbers (number, price, status, listed) VALUES (?,?, 'sale', ?)", (d, args.stars, fr.now())); c.commit()
        print(f"listed {fr.fmt_number(d)} for {args.stars} Stars")
    elif args.cmd == "number-gen":
        n, tries = 0, 0
        while n < args.count and tries < args.count * 2000:
            tries += 1
            d = "888" + "".join(random.choice("0123456789") for _ in range(8))
            if args.vanity and not vanity(d):
                continue
            if c.execute("SELECT 1 FROM fr_numbers WHERE number=?", (d,)).fetchone() or db.get_user_by_phone("+" + d) or db.get_user_by_phone(d):
                continue
            c.execute("INSERT INTO fr_numbers (number, price, status, listed) VALUES (?,?, 'sale', ?)", (d, args.stars, fr.now())); n += 1
        c.commit()
        print(f"listed {n} numbers")
    elif args.cmd == "number-price":
        cur = c.execute("UPDATE fr_numbers SET price=? WHERE number=? AND status='sale'", (args.stars, norm_number(args.number))); c.commit()
        print("ok" if cur.rowcount else "not on sale")
    elif args.cmd == "number-remove":
        cur = c.execute("DELETE FROM fr_numbers WHERE number=? AND status='sale'", (norm_number(args.number),)); c.commit()
        print("removed" if cur.rowcount else "not found or already sold")
    elif args.cmd == "number-list":
        q = "SELECT * FROM fr_numbers" + (" WHERE status=?" if args.status else "") + " ORDER BY listed DESC"
        for r in c.execute(q, (args.status,) if args.status else ()):
            who = f"  owner {r['owner_id']}" if r["owner_id"] else ""
            print(f"{fr.fmt_number(r['number']):<18} {r['price']:>8}\u2605  {r['status']}{who}")
    elif args.cmd == "ads-list":
        q = "SELECT * FROM fr_ads" + (" WHERE status=?" if args.status else "") + " ORDER BY id DESC LIMIT 100"
        for r in c.execute(q, (args.status,) if args.status else ()):
            print(f"#{r['id']:<4} {r['status']:<9} user {r['user_id']:<8} {r['kind']:<8} {r['stars']:>6}\u2605 {r['days']}d  {r['audience']}  {r['title']!r}")
            if r["text"]:
                print(f"       {r['text']!r} -> {r['url']}")
    elif args.cmd == "ads-approve":
        a = c.execute("SELECT * FROM fr_ads WHERE id=? AND status='pending'", (args.id,)).fetchone()
        if not a:
            die("no such pending ad")
        c.execute("UPDATE " + ("sponsored_messages" if a["kind"] == "message" else "sponsored_peers") + " SET active=1 WHERE id=?", (a["sponsored_id"],))
        c.execute("UPDATE fr_ads SET status='active' WHERE id=?", (a["id"],)); c.commit()
        print("approved")
    elif args.cmd == "ads-reject":
        a = c.execute("SELECT * FROM fr_ads WHERE id=? AND status IN ('pending','active')", (args.id,)).fetchone()
        if not a:
            die("no such ad")
        fr.stop_ad(a, "rejected")
        pay._add(a["user_id"], a["stars"], "fragment_refund", 0, "Ad refund: " + a["title"], "Rejected by a moderator",
                 meta=json.dumps({"fragment": "ads_refund"}))
        print(f"rejected, {a['stars']} Stars returned to user {a['user_id']}")
    elif args.cmd == "demo":
        sample = {"gold": 90000, "alpha": 60000, "crypto": 45000, "casino": 30000, "shadow": 12000, "neon": 8000, "pixel": 5000,
                  "wolf": 25000, "queen": 15000, "ghost": 9000, "matrix": 7000, "lemon": 2500, "panda": 2000, "rocket": 4000,
                  "vip_club": 3500, "green": 6000, "dark": 20000, "cyber": 11000, "nova": 10000, "king": 70000}
        n = 0
        for name, price in sample.items():
            try:
                add_username(name, price); n += 1
            except SystemExit as e:
                print(e, file=sys.stderr)
        m = 0
        for d, price in (("88800000001", 90000), ("88877777777", 60000), ("88812341234", 20000), ("88899999999", 45000)):
            if not c.execute("SELECT 1 FROM fr_numbers WHERE number=?", (d,)).fetchone():
                c.execute("INSERT INTO fr_numbers (number, price, status, listed) VALUES (?,?, 'sale', ?)", (d, price, fr.now())); m += 1
        c.commit()
        left = 20 - 4
        k = 0
        while k < left:
            d = "888" + "".join(random.choice("0123456789") for _ in range(8))
            if c.execute("SELECT 1 FROM fr_numbers WHERE number=?", (d,)).fetchone() or db.get_user_by_phone("+" + d) or db.get_user_by_phone(d):
                continue
            c.execute("INSERT INTO fr_numbers (number, price, status, listed) VALUES (?,?, 'sale', ?)", (d, random.choice((1500, 2500, 4000, 6500)), fr.now())); k += 1
        c.commit()
        print(f"listed {n} usernames and {m + k} numbers")
    elif args.cmd == "stats":
        one = lambda q: c.execute(q).fetchone()[0]
        print(f"usernames: {one('SELECT COUNT(*) FROM fr_usernames WHERE status=\"sale\"')} on sale, "
              f"{one('SELECT COUNT(*) FROM fr_usernames WHERE status=\"sold\"')} sold "
              f"({one('SELECT COALESCE(SUM(price),0) FROM fr_usernames WHERE status=\"sold\"')} Stars)")
        print(f"numbers:   {one('SELECT COUNT(*) FROM fr_numbers WHERE status=\"sale\"')} on sale, "
              f"{one('SELECT COUNT(*) FROM fr_numbers WHERE status=\"sold\"')} sold "
              f"({one('SELECT COALESCE(SUM(price),0) FROM fr_numbers WHERE status=\"sold\"')} Stars)")
        print(f"ads:       {one('SELECT COUNT(*) FROM fr_ads WHERE status=\"active\"')} active, "
              f"{one('SELECT COUNT(*) FROM fr_ads WHERE status=\"pending\"')} pending "
              f"({one('SELECT COALESCE(SUM(stars),0) FROM fr_ads WHERE status IN (\"active\",\"expired\",\"stopped\")')} Stars)")


if __name__ == "__main__":
    main()
