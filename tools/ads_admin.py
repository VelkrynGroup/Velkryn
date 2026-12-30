"""Manage sponsored content (ads): messages in channels and sponsored peers (channels / bots / users) in search.

Sponsored messages (shown at the bottom of broadcast channels, messages.getSponsoredMessages):
  python3 tools/ads_admin.py add "Title" "Text" https://example.org                 # in EVERY broadcast channel
  python3 tools/ads_admin.py add "Title" "Text" https://example.org -c @news -c 123 # only in these channels
  python3 tools/ads_admin.py add ... --button "Install" --recommended --sponsor-info "Paid by ACME" \\
                                     --info "Extra text" --expires 7d               # 90m / 12h / 7d / 2026-12-31
  python3 tools/ads_admin.py list [--all]          # --all also shows disabled / expired ads
  python3 tools/ads_admin.py show <id>
  python3 tools/ads_admin.py edit <id> [--title T] [--text T] [--url U] [--button B] [--recommended|--no-recommended]
                                       [--sponsor-info S] [--info I] [--expires 7d|never] [-c CH | --all-channels]
  python3 tools/ads_admin.py disable|enable <id>   # hide / show again without deleting
  python3 tools/ads_admin.py remove <id> [<id> ...]
  python3 tools/ads_admin.py purge-expired
  python3 tools/ads_admin.py stats                 # views, clicks, CTR per ad
  python3 tools/ads_admin.py reset-stats <id>

Sponsored peers (channels, bots or users promoted in the global search, contacts.getSponsoredPeers):
  python3 tools/ads_admin.py peer-add @some_bot [--keyword game] [--sponsor-info S] [--info I]   # no keyword = every search
  python3 tools/ads_admin.py peer-list [--all]
  python3 tools/ads_admin.py peer-disable|peer-enable <id>
  python3 tools/ads_admin.py peer-remove <id> [<id> ...]

  python3 tools/ads_admin.py clear [--messages] [--peers] --yes     # delete everything of that kind (both by default)

Options for every command: --db PATH (default data/velkryn.db). The running server reads ads from the database on every
request, so nothing has to be restarted.
"""
import argparse
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.db.sponsored_db as sdb

LIMITS = {"title": 128, "text": 1024, "url": 1024, "button": 64, "sponsor_info": 256, "info": 256}


def die(msg):
    sys.exit(f"error: {msg}")


def parse_expires(v: str) -> int:
    """'never' -> 0, '90m' / '12h' / '7d' from now, or an ISO date(time) -> unix time."""
    v = (v or "").strip().lower()
    if v in ("", "never", "0"):
        return 0
    m = re.fullmatch(r"(\d+)\s*([mhdw])", v)
    if m:
        return int(time.time()) + int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
    try:
        return int(datetime.fromisoformat(v).timestamp())
    except ValueError:
        die(f"bad --expires {v!r} (use 90m / 12h / 7d / 2w / 2026-12-31 / never)")


def check_len(**fields):
    for k, v in fields.items():
        if v is not None and len(v) > LIMITS[k]:
            die(f"{k} is too long ({len(v)} > {LIMITS[k]})")


def find_chat(ref: str):
    chat = db.get_chat(int(ref)) if ref.lstrip("-").isdigit() else None
    if chat is None:
        chat = db.get_chat_by_username(ref.lstrip("@"))
    if chat is None or chat["kind"] not in ("broadcast", "megagroup"):
        die(f"no such channel: {ref}")
    if chat["kind"] != "broadcast":
        print(f"warning: {ref} is a supergroup - ads are only shown in broadcast channels", file=sys.stderr)
    return chat


def find_peer(ref: str) -> int:
    """User / bot / channel reference -> peer_id as stored (user id, or -channel id)."""
    ref = ref.strip()
    if ref.lstrip("-").isdigit():
        n = int(ref)
        if n < 0:                                   # -id = channel, as stored in sponsored_peers
            if db.get_chat(-n) is None:
                die(f"no such channel: {ref}")
            return n
        if db.get_user(n) is None:
            die(f"no such user / bot: {ref}")
        return n
    u = db.get_user_by_username(ref.lstrip("@"))
    if u is not None:
        return u["id"]
    c = db.get_chat_by_username(ref.lstrip("@"))
    if c is not None:
        return -c["id"]
    die(f"nothing is called {ref}")


def peer_label(pid: int) -> str:
    if pid == 0:
        return "every channel"
    if pid > 0:
        u = db.get_user(pid)
        n = (u or {}).get("username") if u else None
        return ("bot " if u and u.get("bot") else "user ") + (f"@{n}" if n else str(pid))
    c = db.get_chat(-pid)
    return f"channel {'@' + c['username'] if c and c.get('username') else -pid}"


def fmt_time(ts: int) -> str:
    return "never" if not ts else datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def status(r) -> str:
    if not r["active"]:
        return "disabled"
    if r["expires"] and r["expires"] <= time.time():
        return "expired"
    return "live"


def get_ad(i: int):
    r = db.get_conn().execute("SELECT * FROM sponsored_messages WHERE id=?", (i,)).fetchone()
    if r is None:
        die(f"no ad #{i}")
    return r


def print_ad(r, full=False):
    ctr = f"{100 * r['clicks'] / r['views']:.1f}%" if r["views"] else "-"
    print(f"#{r['id']:<4} {status(r):<8} {peer_label(r['peer_id']):<28} {r['title']!r}  views={r['views']} clicks={r['clicks']} ctr={ctr}  expires={fmt_time(r['expires'])}")
    if full:
        for k in ("message", "url", "button_text", "recommended", "sponsor_info", "additional_info"):
            print(f"      {k}: {r[k]}")
        print(f"      created: {fmt_time(r['date'])}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", help="path to the sqlite database (default data/velkryn.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def ad_opts(p, adding):
        p.add_argument("-c", "--channel", action="append", default=[], metavar="CHANNEL",
                       help="channel id or @username (repeatable); default: every broadcast channel" if adding else
                            "move the ad to this channel (one only)")
        if not adding:
            p.add_argument("--all-channels", action="store_true", help="show in every broadcast channel")
        p.add_argument("--button", default=None if not adding else "Open", help="button text")
        p.add_argument("--recommended", action="store_true", default=None if not adding else False)
        if not adding:
            p.add_argument("--no-recommended", action="store_true")
        p.add_argument("--sponsor-info", default=None)
        p.add_argument("--info", default=None, help="additional info shown to the user")
        p.add_argument("--expires", default=None if not adding else "never", help="90m / 12h / 7d / 2026-12-31 / never")

    p = sub.add_parser("add"); p.add_argument("title"); p.add_argument("text"); p.add_argument("url"); ad_opts(p, True)
    p = sub.add_parser("edit"); p.add_argument("id", type=int)
    p.add_argument("--title"); p.add_argument("--text"); p.add_argument("--url"); ad_opts(p, False)
    p = sub.add_parser("list"); p.add_argument("--all", action="store_true")
    p = sub.add_parser("show"); p.add_argument("id", type=int)
    for n in ("enable", "disable", "reset-stats"):
        p = sub.add_parser(n); p.add_argument("id", type=int)
    p = sub.add_parser("remove"); p.add_argument("ids", type=int, nargs="+")
    sub.add_parser("purge-expired")
    sub.add_parser("stats")
    p = sub.add_parser("peer-add"); p.add_argument("peer", help="@username / id of a bot, user or channel")
    p.add_argument("--keyword", default="", help="show only for searches containing this word (default: all searches)")
    p.add_argument("--sponsor-info"); p.add_argument("--info")
    p = sub.add_parser("peer-list"); p.add_argument("--all", action="store_true")
    for n in ("peer-enable", "peer-disable"):
        p = sub.add_parser(n); p.add_argument("id", type=int)
    p = sub.add_parser("peer-remove"); p.add_argument("ids", type=int, nargs="+")
    p = sub.add_parser("clear"); p.add_argument("--messages", action="store_true"); p.add_argument("--peers", action="store_true")
    p.add_argument("--yes", action="store_true")
    a = ap.parse_args()

    if a.db:
        db.DB_PATH = Path(a.db)
        if not db.DB_PATH.exists():
            die(f"no such database: {a.db}")
    db.init_db()
    sdb.init_tables()
    c = db.get_conn()

    if a.cmd == "add":
        check_len(title=a.title, text=a.text, url=a.url, button=a.button, sponsor_info=a.sponsor_info, info=a.info)
        if not re.match(r"(https?|tg)://", a.url):
            die("url must start with http://, https:// or tg://")
        if not a.title.strip() or not a.text.strip():
            die("title and text must not be empty")
        exp = parse_expires(a.expires)
        targets = [-find_chat(ch)["id"] for ch in a.channel] or [0]
        for pid in targets:
            i = sdb.add_message(a.title, a.text, a.url, button_text=a.button, peer_id=pid, recommended=bool(a.recommended),
                                sponsor_info=a.sponsor_info, additional_info=a.info, expires=exp)
            print(f"ad #{i} created -> {peer_label(pid)}")
    elif a.cmd == "edit":
        get_ad(a.id)
        check_len(title=a.title, text=a.text, url=a.url, button=a.button, sponsor_info=a.sponsor_info, info=a.info)
        sets, vals = [], []
        for col, v in (("title", a.title), ("message", a.text), ("url", a.url), ("button_text", a.button),
                       ("sponsor_info", a.sponsor_info), ("additional_info", a.info)):
            if v is not None:
                sets.append(f"{col}=?"); vals.append(v)
        if a.recommended or a.no_recommended:
            sets.append("recommended=?"); vals.append(1 if a.recommended else 0)
        if a.expires is not None:
            sets.append("expires=?"); vals.append(parse_expires(a.expires))
        if a.all_channels and a.channel:
            die("use either --all-channels or -c")
        if a.all_channels:
            sets.append("peer_id=0")
        elif a.channel:
            if len(a.channel) > 1:
                die("edit moves an ad to one channel; add copies with `add -c ...`")
            sets.append("peer_id=?"); vals.append(-find_chat(a.channel[0])["id"])
        if not sets:
            die("nothing to change")
        c.execute(f"UPDATE sponsored_messages SET {', '.join(sets)} WHERE id=?", (*vals, a.id)); c.commit()
        print_ad(get_ad(a.id), full=True)
    elif a.cmd == "list":
        rows = c.execute("SELECT * FROM sponsored_messages ORDER BY id").fetchall()
        rows = [r for r in rows if a.all or status(r) == "live"]
        for r in rows:
            print_ad(r)
        if not rows:
            print("(no ads)" if a.all else "(no live ads; use --all)")
    elif a.cmd == "show":
        print_ad(get_ad(a.id), full=True)
    elif a.cmd in ("enable", "disable"):
        get_ad(a.id)
        c.execute("UPDATE sponsored_messages SET active=? WHERE id=?", (1 if a.cmd == "enable" else 0, a.id)); c.commit()
        print_ad(get_ad(a.id))
    elif a.cmd == "remove":
        for i in a.ids:
            get_ad(i)                                # all ids must exist before anything is deleted
        for i in a.ids:
            c.execute("DELETE FROM sponsored_messages WHERE id=?", (i,))
            print(f"ad #{i} removed")
        c.commit()
    elif a.cmd == "purge-expired":
        n = c.execute("DELETE FROM sponsored_messages WHERE expires>0 AND expires<=?", (int(time.time()),)).rowcount
        c.commit(); print(f"{n} expired ad(s) removed")
    elif a.cmd == "stats":
        rows = c.execute("SELECT * FROM sponsored_messages ORDER BY views DESC, id").fetchall()
        for r in rows:
            print_ad(r)
        print(f"total: {len(rows)} ads, {sum(r['views'] for r in rows)} views, {sum(r['clicks'] for r in rows)} clicks")
    elif a.cmd == "reset-stats":
        get_ad(a.id)
        c.execute("UPDATE sponsored_messages SET views=0, clicks=0 WHERE id=?", (a.id,)); c.commit()
        print(f"stats of ad #{a.id} reset")
    elif a.cmd == "peer-add":
        check_len(sponsor_info=a.sponsor_info, info=a.info)
        pid = find_peer(a.peer)
        i = sdb.add_peer(pid, sponsor_info=a.sponsor_info, additional_info=a.info, keyword=a.keyword)
        print(f"sponsored peer #{i}: {peer_label(pid)}" + (f" for searches containing {a.keyword.lower()!r}" if a.keyword else " for every search"))
    elif a.cmd == "peer-list":
        rows = c.execute("SELECT * FROM sponsored_peers ORDER BY id").fetchall()
        rows = [r for r in rows if a.all or r["active"]]
        for r in rows:
            print(f"#{r['id']:<4} {'live' if r['active'] else 'disabled':<8} {peer_label(r['peer_id']):<28} keyword={r['keyword'] or '*'}"
                  + (f"  info={r['sponsor_info']!r}" if r["sponsor_info"] else ""))
        if not rows:
            print("(no sponsored peers)" if a.all else "(no live sponsored peers; use --all)")
    elif a.cmd in ("peer-enable", "peer-disable"):
        if c.execute("UPDATE sponsored_peers SET active=? WHERE id=?", (1 if a.cmd == "peer-enable" else 0, a.id)).rowcount == 0:
            die(f"no sponsored peer #{a.id}")
        c.commit(); print(f"sponsored peer #{a.id} {'enabled' if a.cmd == 'peer-enable' else 'disabled'}")
    elif a.cmd == "peer-remove":
        for i in a.ids:
            if c.execute("SELECT 1 FROM sponsored_peers WHERE id=?", (i,)).fetchone() is None:
                die(f"no sponsored peer #{i}")
        for i in a.ids:
            c.execute("DELETE FROM sponsored_peers WHERE id=?", (i,))
            print(f"sponsored peer #{i} removed")
        c.commit()
    elif a.cmd == "clear":
        if not a.yes:
            die("this deletes ads for good; add --yes")
        both = not (a.messages or a.peers)
        if a.messages or both:
            print(f"{c.execute('DELETE FROM sponsored_messages').rowcount} ad(s) deleted")
        if a.peers or both:
            print(f"{c.execute('DELETE FROM sponsored_peers').rowcount} sponsored peer(s) deleted")
        c.commit()


if __name__ == "__main__":
    main()
