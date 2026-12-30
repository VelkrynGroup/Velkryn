"""Load the reaction picker catalogue (messages.getAvailableReactions).

The server ships no reaction animations, so the operator supplies them:

  python3 tools/reactions_admin.py add 👍 "Thumbs Up" --static s.webp --appear a.tgs --select sel.tgs \
          --activate act.tgs --effect eff.tgs [--around ar.tgs --center c.webp] [--premium] [--inactive] [--pos N]
  python3 tools/reactions_admin.py list
  python3 tools/reactions_admin.py remove 👍

Files: .tgs (animated sticker) or .webp/.png (static). While the catalogue is
empty the server accepts any emoji reaction and the picker is empty.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db


def store(path):
    if not path:
        return None
    p = Path(path)
    data = p.read_bytes()
    ext = p.suffix.lower()
    mime = {".tgs": "application/x-tgsticker", ".webp": "image/webp", ".png": "image/png"}.get(ext, "application/octet-stream")
    attrs = [{"_": "documentAttributeFilename", "file_name": p.name}]
    return db.add_media_file("document", None, mime, data, file_name=p.name, attributes=attrs)["id"]


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("emoji"); a.add_argument("title")
    for f in ("static", "appear", "select", "activate", "effect", "around", "center"):
        a.add_argument("--" + f, required=f in ("static", "appear", "select", "activate", "effect"))
    a.add_argument("--premium", action="store_true"); a.add_argument("--inactive", action="store_true")
    a.add_argument("--pos", type=int, default=0)
    sub.add_parser("list")
    r = sub.add_parser("remove"); r.add_argument("emoji")
    args = ap.parse_args()
    db.init_db()
    conn = db.get_conn()
    if args.cmd == "add":
        conn.execute(
            "INSERT OR REPLACE INTO available_reactions (emoticon, title, pos, premium, inactive, static_icon, appear, "
            "select_anim, activate, effect, around, center) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (args.emoji, args.title, args.pos, int(args.premium), int(args.inactive), store(args.static),
             store(args.appear), store(args.select), store(args.activate), store(args.effect),
             store(args.around), store(args.center)))
        conn.commit()
        print("ok")
    elif args.cmd == "list":
        for row in conn.execute("SELECT emoticon, title, pos, premium, inactive FROM available_reactions ORDER BY pos, rowid"):
            print(dict(row))
    else:
        conn.execute("DELETE FROM available_reactions WHERE emoticon = ?", (args.emoji,))
        conn.commit()
        print("removed")


if __name__ == "__main__":
    main()
