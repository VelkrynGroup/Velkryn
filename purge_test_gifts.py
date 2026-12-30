#!/usr/bin/env python3
"""Удаляет из БД тестовые (сгенерированные) подарки.

Тестовые = подарки каталога по умолчанию (gkey не начинается с "tg"; настоящие импортированные имеют gkey "tg...").
Удаляется: сам подарок, его модели (star_gift_attrs), выданные экземпляры (saved_gifts, в т.ч. уникальные),
их коллекции/офферы/аукционы/продажи/формы. Сервис-сообщения и история Stars-транзакций не трогаются.
Перед удалением делается бэкап БД. Ставит data/no_default_gifts, чтобы сервер не пересеял каталог при старте.

  python3 purge_test_gifts.py            # удалить
  python3 purge_test_gifts.py --dry-run  # только показать
  python3 purge_test_gifts.py --db путь/к/velkryn.db
"""
import argparse, shutil, sqlite3, sys, time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=str(Path(__file__).resolve().parent / "data" / "velkryn.db"))
ap.add_argument("--dry-run", action="store_true")
a = ap.parse_args()
db = Path(a.db)
if not db.exists():
    sys.exit(f"БД не найдена: {db}")

conn = sqlite3.connect(db)
have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
if "star_gifts" not in have:
    sys.exit("В БД нет таблицы star_gifts (сервер ещё ни разу не запускался на этой БД?)")

ids = [r[0] for r in conn.execute("SELECT id FROM star_gifts WHERE gkey IS NULL OR gkey NOT LIKE 'tg%'")]
if not ids:
    print("Тестовых подарков нет.")
    sys.exit(0)
q = ",".join("?" * len(ids))


def count(table, col):
    return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} IN ({q})", ids).fetchone()[0] if table in have else 0


saved = [r[0] for r in conn.execute(f"SELECT id FROM saved_gifts WHERE gift_id IN ({q})", ids)] if "saved_gifts" in have else []
sq = ",".join("?" * len(saved))
print(f"Тестовых подарков в каталоге: {len(ids)}")
print(f"  выданных экземпляров (saved_gifts): {len(saved)}")
for t, c in (("star_gift_attrs", "gift_id"), ("gift_sales", "gift_id"), ("gift_offers", "gift_id"),
             ("gift_auctions", "gift_id"), ("gift_auction_bids", "gift_id"), ("gift_auction_awards", "gift_id")):
    print(f"  {t}: {count(t, c)}")
if a.dry_run:
    sys.exit(0)

bak = db.with_name(f"{db.stem}.bak-{time.strftime('%Y%m%d-%H%M%S')}{db.suffix}")
shutil.copy2(db, bak)
print(f"Бэкап: {bak}")

with conn:
    if saved:
        if "gift_collection_items" in have:
            conn.execute(f"DELETE FROM gift_collection_items WHERE gift_row IN ({sq})", saved)
        if "gift_offers" in have:
            conn.execute(f"DELETE FROM gift_offers WHERE saved_id IN ({sq})", saved)
        if "gift_deposits" in have:
            conn.execute(f"DELETE FROM gift_deposits WHERE gift_row IN ({sq})", saved)
        conn.execute(f"DELETE FROM saved_gifts WHERE id IN ({sq})", saved)
    for t in ("star_gift_attrs", "gift_sales", "gift_offers", "gift_auctions", "gift_auction_bids", "gift_auction_awards"):
        if t in have:
            conn.execute(f"DELETE FROM {t} WHERE gift_id IN ({q})", ids)
    conn.execute(f"DELETE FROM star_gifts WHERE id IN ({q})", ids)

marker = db.parent / "no_default_gifts"
marker.write_text("seed_catalogue() skips the generated default gifts while this file exists\n")
print(f"Готово. Удалено подарков: {len(ids)}. Маркер: {marker}")
print("Перезапусти сервер (клиенты подтянут каталог заново).")
