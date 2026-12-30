"""Shows what the server has for every emoji game: set, frames (position, emoji, mime, size).
    python3 tools/dice_check.py"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import velkryn.db as db
import velkryn.methods.db.sticker_db as sdb

db.init_db()
for emo in sdb.DICE_EMOJIS:
    row = sdb.get_dice_set(emo)
    print(f"\n{emo}: ", "NO SET" if row is None else f"{row['short_name']!r} id={row['id']}")
    if row is None:
        continue
    for it in sdb.get_items(row["id"]):
        m = db.get_media_file(it["document_id"]) or {}
        bad = sdb.dice_frame_problem(m) if m else "document missing"
        print(f"   #{it['position']} emoji={it['emoji']!r} mime={m.get('mime_type')} size={m.get('size')} "
              + ("OK" if bad is None else f"BAD: {bad}"))
    print(f"   usable frames: {sdb.dice_frame_count(row['id'])} / need {sdb.dice_min_frames(emo)}")
