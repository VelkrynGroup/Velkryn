"""Manage API applications (api_id / api_hash) - the server-side "my.telegram.org".

  python3 tools/api_admin.py create "My client" --short mycli [--owner @user|ID] [--platform android] [--url URL] [--desc TEXT]
                                                  [--api-id N]     # new app: prints api_id and api_hash
  python3 tools/api_admin.py list [--owner @user|ID]
  python3 tools/api_admin.py show <api_id>         # details + how many sessions use it
  python3 tools/api_admin.py edit <api_id> [--title T] [--short S] [--url U] [--platform P] [--desc D] [--owner O]
  python3 tools/api_admin.py reset-hash <api_id>   # new api_hash, the old one stops working
  python3 tools/api_admin.py ban <api_id> | unban <api_id>     # banned -> API_ID_PUBLISHED_FLOOD
  python3 tools/api_admin.py delete <api_id> [--yes]
  python3 tools/api_admin.py trust <api_id> | untrust <api_id> # trusted ids skip the hash check (official clients are)
  python3 tools/api_admin.py mode [off|warn|strict]            # show / set how credentials are checked
  python3 tools/api_admin.py usage                             # api_ids seen in sessions, registered or not

Modes: off = nothing checked; warn (default) = bad credentials are only logged; strict = rejected with API_ID_INVALID.
Switch to strict once your clients have their api_id/api_hash. VELKRYN_API_CHECK=strict in the server's environment
overrides the stored mode.  Use --db PATH for another database.  No restart is needed.
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.db.api_apps_db as apps


def die(m):
    sys.exit(f"error: {m}")


def owner_id(ref) -> int:
    if ref in (None, ""):
        return 0
    if str(ref).isdigit():
        if db.get_user(int(ref)) is None:
            die(f"no such user: {ref}")
        return int(ref)
    u = db.get_user_by_username(str(ref).lstrip("@"))
    if u is None:
        die(f"no such user: {ref}")
    return u["id"]


def when(ts):
    return "never" if not ts else datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def row_line(r, trusted):
    flags = ("BANNED " if r["banned"] else "") + ("trusted " if r["api_id"] in trusted else "")
    return f"{r['api_id']:<10} {r['title'][:28]!r:<31} {r['short_name']:<14} owner={r['owner_id'] or '-':<8} uses={r['uses']:<6} {flags}".rstrip()


def need(api_id):
    r = apps.get_app(api_id)
    if r is None:
        die(f"no app with api_id {api_id}")
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create"); p.add_argument("title"); p.add_argument("--short", default=""); p.add_argument("--owner")
    p.add_argument("--platform", default=""); p.add_argument("--url", default=""); p.add_argument("--desc", default="")
    p.add_argument("--api-id", type=int)
    p = sub.add_parser("list"); p.add_argument("--owner")
    for n in ("show", "reset-hash", "ban", "unban", "trust", "untrust"):
        p = sub.add_parser(n); p.add_argument("api_id", type=int)
    p = sub.add_parser("edit"); p.add_argument("api_id", type=int)
    for k in ("title", "short", "url", "platform", "desc", "owner"):
        p.add_argument("--" + k)
    p = sub.add_parser("delete"); p.add_argument("api_id", type=int); p.add_argument("--yes", action="store_true")
    p = sub.add_parser("mode"); p.add_argument("value", nargs="?", choices=apps.MODES)
    sub.add_parser("usage")
    a = ap.parse_args()

    if a.db:
        db.DB_PATH = Path(a.db)
        if not db.DB_PATH.exists():
            die(f"no such database: {a.db}")
    db.init_db()
    apps.init_tables()
    trusted = apps.trusted_ids()

    if a.cmd == "create":
        if not a.title.strip():
            die("title must not be empty")
        try:
            r = apps.create_app(owner_id(a.owner), a.title, a.short, a.url, a.platform, a.desc, a.api_id)
        except ValueError as e:
            die(str(e))
        print(f"api_id:   {r['api_id']}\napi_hash: {r['api_hash']}")
    elif a.cmd == "list":
        rows = apps.list_apps(owner_id(a.owner) if a.owner else None)
        for r in rows:
            print(row_line(r, trusted))
        print(f"({len(rows)} app(s); mode: {apps.get_mode()})")
    elif a.cmd == "show":
        r = need(a.api_id)
        n = db.get_conn().execute("SELECT COUNT(*) FROM sessions WHERE api_id=?", (a.api_id,)).fetchone()[0]
        print(f"api_id:      {r['api_id']}\napi_hash:    {r['api_hash']}\ntitle:       {r['title']}\nshort name:  {r['short_name']}\n"
              f"platform:    {r['platform']}\nurl:         {r['url']}\ndescription: {r['description']}\n"
              f"owner:       {r['owner_id'] or '-'}\nstatus:      {'BANNED' if r['banned'] else 'active'}"
              f"{' (trusted: hash not checked)' if a.api_id in trusted else ''}\ncreated:     {when(r['created'])}\n"
              f"last used:   {when(r['last_used'])}\nlogins:      {r['uses']}\nsessions:    {n}")
    elif a.cmd == "edit":
        need(a.api_id)
        f = {k: v for k, v in (("title", a.title), ("short_name", a.short), ("url", a.url), ("platform", a.platform),
                               ("description", a.desc)) if v is not None}
        if a.owner is not None:
            f["owner_id"] = owner_id(a.owner)
        if not f:
            die("nothing to change")
        apps.update_app(a.api_id, **f)
        print(row_line(apps.get_app(a.api_id), trusted))
    elif a.cmd == "reset-hash":
        need(a.api_id)
        print(f"api_id:   {a.api_id}\napi_hash: {apps.reset_hash(a.api_id)}   (the old hash no longer works)")
    elif a.cmd in ("ban", "unban"):
        need(a.api_id); apps.update_app(a.api_id, banned=1 if a.cmd == "ban" else 0)
        print(f"api_id {a.api_id} {'banned' if a.cmd == 'ban' else 'unbanned'}")
    elif a.cmd in ("trust", "untrust"):
        apps.set_trusted(a.api_id, a.cmd == "trust")
        print(f"api_id {a.api_id}: {'trusted (hash not checked)' if a.cmd == 'trust' else 'no longer trusted'}"
              + ("  [still built-in trusted]" if a.cmd == "untrust" and a.api_id in apps.BUILTIN_TRUSTED else ""))
    elif a.cmd == "delete":
        need(a.api_id)
        if not a.yes:
            die("deleting an app breaks every client using it; add --yes")
        apps.delete_app(a.api_id); print(f"api_id {a.api_id} deleted")
    elif a.cmd == "mode":
        if a.value:
            apps.set_mode(a.value)
        print(f"mode: {apps.get_mode()}")
    elif a.cmd == "usage":
        reg = {r["api_id"] for r in apps.list_apps()}
        rows = db.get_conn().execute("SELECT api_id, COUNT(*) n, MAX(app_version) v FROM sessions GROUP BY api_id ORDER BY n DESC").fetchall()
        for r in rows:
            st = "registered" if r["api_id"] in reg else ("trusted" if r["api_id"] in trusted else "UNREGISTERED")
            print(f"{r['api_id']:<10} sessions={r['n']:<5} {st:<13} app_version={r['v']}")
        if not rows:
            print("(no sessions)")


if __name__ == "__main__":
    main()
