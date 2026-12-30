"""Load sticker packs into a Velkryn database (the server has no bots, so
this is how content gets in without a client calling stickers.createStickerSet).

  python3 tools/stickers_admin.py import <dir> <short_name> "<Title>" [--kind stickers|masks|emojis] [--emoji 😀] [--featured] [--official]
  python3 tools/stickers_admin.py list
  python3 tools/stickers_admin.py feature <short_name> [--off]
  python3 tools/stickers_admin.py delete <short_name>

<dir> holds .webp/.png (static), .tgs (animated) or .webm (video) files. The
emoji of a file comes from its name: "1F600.webp" or "😀_smile.webp" (leading
emoji / hex codepoints joined with "-"), else from --emoji.
"""
import argparse, re, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import velkryn.db as db
import velkryn.methods.db.sticker_db as sdb


def emoji_from_name(name, default):
    stem = Path(name).stem
    m = re.match(r"^((?:[0-9A-Fa-f]{4,6})(?:-[0-9A-Fa-f]{4,6})*)(?:_.*)?$", stem)
    if m:
        try:
            return "".join(chr(int(h, 16)) for h in m.group(1).split("-"))
        except ValueError:
            pass
    first = stem.split("_")[0]
    if sdb.looks_like_emoji(first):
        return first
    return default


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("import"); i.add_argument("dir"); i.add_argument("short_name"); i.add_argument("title")
    i.add_argument("--kind", default="stickers", choices=sdb.KINDS); i.add_argument("--emoji", default="\U0001f642")
    i.add_argument("--featured", action="store_true"); i.add_argument("--official", action="store_true")
    sub.add_parser("list")
    f = sub.add_parser("feature"); f.add_argument("short_name"); f.add_argument("--off", action="store_true")
    d = sub.add_parser("delete"); d.add_argument("short_name")
    a = ap.parse_args()
    db.init_db()
    if a.cmd == "import":
        files = []
        for p in sorted(Path(a.dir).iterdir()):
            if p.suffix.lower() in (".webp", ".png", ".tgs", ".webm"):
                files.append({"data": p.read_bytes(), "name": p.name, "emoji": emoji_from_name(p.name, a.emoji)})
        row = sdb.import_pack(a.title, a.short_name, files, kind=a.kind, official=a.official, featured=a.featured)
        print(f"created {row['short_name']!r} ({len(files)} files), id={row['id']}")
    elif a.cmd == "list":
        for r in db.get_conn().execute("SELECT id, short_name, title, kind, official, featured FROM sticker_sets ORDER BY id"):
            print(dict(r), "count=", sdb.set_count(r["id"]))
    else:
        row = sdb.get_set_by_short_name(a.short_name)
        if row is None:
            sys.exit("no such set")
        if a.cmd == "feature":
            sdb.set_featured(row["id"], not a.off); print("ok")
        else:
            sdb.delete_set(row["id"]); print("deleted")


if __name__ == "__main__":
    main()
