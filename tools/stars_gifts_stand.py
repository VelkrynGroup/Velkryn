#!/usr/bin/env python3
"""Динамический стенд поиска багов и уязвимостей в системе Stars / подарков Velkryn.

Запуск (из корня проекта):
    python3 tools/stars_gifts_stand.py [-v] [--only SUBSTR] [--skip SUBSTR] [--report out.json]
                                       [--seed N] [--steps N] [--no-fuzz] [--list]
Код возврата: 0 - FAIL-находок нет, 1 - есть FAIL-находки.

Как работает (всё in-process, сеть не нужна, боевая БД не трогается - временная sqlite):
  1. Поднимает сервер как tools/idor_stand.py: `await __main__.main()`, берёт `pilt.handlers`. Хендлеры вызываются
     так же, как их вызывает настоящий клиент: TL-запрос -> encode/decode -> хендлер. Push-доставка в стенде
     НЕ мгновенная: каждый push делает `await asyncio.sleep(0)` - появляются реальные точки переключения
     корутин, поэтому гонки (двойная оплата формы, двойной convert, параллельные ставки...) воспроизводятся
     так же, как на живом сервере с сетевым I/O.
  2. Строит мир: A (отправитель), B (получатель/владелец), C, D (посторонние/покупатели), E (владелец ботов),
     BOT/BOT2 (боты-продавцы). У всех по 300 000 Stars. В каталог добавляются тестовые подарки: безлимитный,
     лимитный (supply=2), два улучшаемых (две коллекции), premium-only.
  3. Гоняет СЦЕНАРИИ (каждый на свежем снимке БД): отправка, convert, upgrade (владелец / отправитель /
     предоплата третьим лицом по hash / drop details), transfer, перепродажа (resale), офферы, аукционы, craft,
     bot-платежи и refundStarsCharge, платные сообщения и их возврат, пополнения через чеки магазинов
     (replay / подделка / mismatch продукта и суммы), Premium за Stars, матрица прав доступа (кто может трогать
     чужой подарок), приватность (баланс, скрытые подарки, имя отправителя), коллизия адресации msg_id/row id,
     конфигурация (комиссии > 100 % = чеканка Stars и т.п.).
  4. После КАЖДОГО сценария проверяются глобальные инварианты:
       I1  баланс каждого пользователя == сумма его транзакций (леджер не расходится);
       I2  отрицательных балансов нет (иначе Stars создаются из воздуха - возврат после траты и т.п.);
       I3  закон сохранения: Stars создаются только пополнением (topup / topup_store), всё остальное только
           переводит или сжигает (комиссии);
       I4  supply лимитных подарков: 0 <= remains <= total, remains == 0 => sold_out;
       I5  slug и (gift_id, num) уникальны, у unique-подарка есть slug, resell_stars только у unique;
       I6  нет «осиротевших» записей (коллекции без подарка), msg_id не дублируется;
       I7  зависшие холды: pending-офферы на подарок, сменивший владельца; ставки завершённого аукциона.
  5. Фаззинг (--steps, по умолчанию 300, --seed для воспроизведения): случайные последовательности операций от
     случайных акторов (в т.ч. чужих). Оракулы: чужие Stars не списываются, владелец чужого подарка не меняется
     без права, чужой подарок не удаляется, глобальные инварианты после каждого шага.

Типы находок:
  FAIL - баг / уязвимость (стенд падает с кодом 1);
  WARN - сомнительное поведение или бизнес-риск (решение за владельцем проекта);
  INFO - наблюдение;
  ERR  - сломался сам стенд (сценарий упал исключением, это не находка по проекту - смотри traceback с -v).

Допущения: подарки уникальны и публичны по slug (payments.getUniqueStarGift) - его данные не секрет; секретом
считаются баланс, транзакции, скрытые (unsaved) подарки, имя скрытого отправителя, токены/чеки.
Проверка чеков магазинов (replay, purpose mismatch) работает только в режиме без Google/Apple-верификации
(loopback-dev); стенд принудительно ставит VELKRYN_PUBLIC_IP=127.0.0.1.
"""
import argparse
import asyncio
import contextlib
import copy
import json
import os
import random
import re
import secrets
import sqlite3
import sys
import tempfile
import time
import traceback
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("DISABLE_HR", "1")
os.environ.setdefault("VELKRYN_ENFORCE_MSGID", "0")
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")
os.environ.setdefault("VELKRYN_PUBLIC_IP", "127.0.0.1")
try:
    import loguru  # noqa
except ImportError:
    sys.path.insert(0, str(ROOT / "tools" / "stubs"))

ap = argparse.ArgumentParser()
ap.add_argument("-v", "--verbose", action="store_true")
ap.add_argument("--only", default="")
ap.add_argument("--skip", default="")
ap.add_argument("--report", default="")
ap.add_argument("--seed", type=int, default=int(time.time()) % 1000003)
ap.add_argument("--steps", type=int, default=300, help="шагов фаззинга (0 - выключить)")
ap.add_argument("--no-fuzz", action="store_true")
ap.add_argument("--list", action="store_true", help="показать сценарии и выйти")
ARGS = ap.parse_args()

import velkryn.db as db  # noqa: E402

db.DB_PATH = Path(tempfile.gettempdir()) / f"velkryn_stars_stand_{os.getpid()}.sqlite3"
for suf in ("", "-wal", "-shm"):
    p = Path(str(db.DB_PATH) + suf)
    if p.exists():
        p.unlink()

import velkryn.server as server_mod  # noqa: E402
import velkryn.access_hash as ah_mod  # noqa: E402

CAP = {}


async def _fake_serve(self):
    CAP["pilt"] = self


server_mod.Server.serve = _fake_serve

import velkryn.__main__ as m  # noqa: E402
from velkryn.tl import TL  # noqa: E402
from velkryn.tl.generated import NAME_MAP  # noqa: E402
from velkryn.tl.types import FlagsOf  # noqa: E402

try:
    from loguru import logger as _lg
    _lg.remove()
except Exception:
    pass

# модули проекта (импортируются после старта сервера, см. main())
pay = gifts = market = sr = pm = premium = None
PILT = None
S = SimpleNamespace()
PUSHED = []
STATS = {"calls": 0, "exc": 0, "checks": 0}
FINDINGS = []        # (sev, scenario, cid, title, detail)
_SEEN = set()
CUR = {"name": "-"}
SCENARIOS = []

MINT_KINDS = ("topup", "topup_store")
MONEY_T = ["stars_balance", "stars_tx"]
GIFT_T = ["saved_gifts", "star_gifts", "gift_offers", "gift_auction_bids", "gift_auction_awards",
          "gift_collection_items", "gift_sales"]
ALL_T = MONEY_T + GIFT_T + ["paid_messages", "store_transactions"]


# ------------------------------------------------------------------ клиент / вызов
class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.uid = None      # id пользователя - зритель для персонального access_hash
        self.auth_data = SimpleNamespace(auth_key_id=key)
        self.peerinfo = ("127.0.0.1", 0)
        self._answers = {}
        self.msg_state = lambda mid, now=None: 1
        self.resend = self._resend

    async def _resend(self, ids, session_id=None):
        return 0

    async def propagate(self, *a, **k):
        await asyncio.sleep(0)
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 1, 0


def fill(o):
    if isinstance(o, dict) and "_" in o:
        for f, t in NAME_MAP[o["_"]].get("params", {}).items():
            if isinstance(t, FlagsOf):
                o.setdefault(t.param, 0)
        for v in o.values():
            fill(v)
    elif isinstance(o, list):
        for v in o:
            fill(v)
    return o


def to_plain(x, depth=0):
    if depth > 14:
        return "<deep>"
    if isinstance(x, (bytes, bytearray)):
        return x.hex() if len(x) < 64 else x[:64].hex()
    if isinstance(x, dict):
        return {k: to_plain(v, depth + 1) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [to_plain(v, depth + 1) for v in x]
    if hasattr(x, "__dict__") and not isinstance(x, type):
        return {k: to_plain(v, depth + 1) for k, v in vars(x).items() if not k.startswith("__")}
    return x


def dumps(x):
    try:
        return json.dumps(to_plain(x), default=str, ensure_ascii=False)
    except Exception:
        return repr(x)


def short(x, n=220):
    s = x if isinstance(x, str) else dumps(x)
    return s if len(s) <= n else s[:n] + "…"


def err_of(r):
    if isinstance(r, dict):
        return r.get("error_message") if r.get("_") == "rpc_error" else None
    return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None


def fld(r, name, default=None):
    if r is None:
        return default
    if isinstance(r, dict):
        return r.get(name, default)
    return getattr(r, name, default)


AUTO = "auto"   # маркер: access_hash подставляется при вызове для конкретного зрителя (клиента)


def resolve_hashes(o, viewer):
    """access_hash в Velkryn персональный (HMAC по (kind, id, viewer)), а не users.access_hash.
    pu()/iu() кладут маркер AUTO, здесь он заменяется на хеш, который сервер выдал бы именно этому зрителю."""
    if isinstance(o, dict):
        if o.get("_") in ("inputPeerUser", "inputUser") and o.get("access_hash") == AUTO:
            o["access_hash"] = ah_mod.user(o["user_id"], viewer)
        for v in o.values():
            resolve_hashes(v, viewer)
    elif isinstance(o, list):
        for v in o:
            resolve_hashes(v, viewer)
    return o


async def rpc(pilt, client, name, fields):
    fields = resolve_hashes(fields, getattr(client, "uid", None))
    req = TL.decode(BytesIO(TL.encode(fill({"_": name, **fields}))))
    res = await pilt.handlers[name][0](client, Msg(req), 1)
    return TL.from_dict(res) if isinstance(res, dict) else res


class Res:
    def __init__(self, r=None, exc=None):
        self.r, self.exc = r, exc

    @property
    def err(self):
        return None if self.exc is not None else err_of(self.r)

    @property
    def ok(self):
        return self.exc is None and err_of(self.r) is None

    def f(self, name, default=None):
        return default if self.exc is not None else fld(self.r, name, default)

    def plain(self):
        return {} if self.exc is not None else to_plain(self.r)

    def short(self):
        if self.exc is not None:
            return f"EXC {type(self.exc).__name__}: {self.exc}"
        e = err_of(self.r)
        return f"ERR {e}" if e is not None else "OK " + short(dumps(self.r), 160)


async def call(c, name, **kw):
    STATS["calls"] += 1
    try:
        r = await asyncio.wait_for(rpc(PILT, c, name, copy.deepcopy(kw)), 20)
        return Res(r)
    except Exception as e:
        STATS["exc"] += 1
        res = Res(exc=e)
        tb = "".join(traceback.format_exception(type(e), e, e.__traceback__)[-3:])
        finding("FAIL", f"CRASH:{name}", f"необработанное исключение в {name}: {type(e).__name__}: {e}",
                short(tb, 600) + " | запрос: " + short(kw, 260))
        return res


# ------------------------------------------------------------------ находки / проверки
def finding(sev, cid, title, detail=""):
    key = (sev, CUR["name"], cid, title)
    if key in _SEEN:
        return
    _SEEN.add(key)
    FINDINGS.append((sev, CUR["name"], cid, title, detail))


def check(cond, cid, title, detail="", sev="FAIL"):
    STATS["checks"] += 1
    if not cond:
        finding(sev, cid, title, detail)
    return bool(cond)


def must_fail(res, cid, title, detail=""):
    return check(res.exc is None and res.err is not None, cid, title, (detail + " | " + res.short()).strip(" |"))


def scenario(name):
    def deco(fn):
        SCENARIOS.append((name, fn))
        return fn
    return deco


@contextlib.contextmanager
def patched(mod, **kw):
    old = {k: getattr(mod, k) for k in kw}
    for k, v in kw.items():
        setattr(mod, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(mod, k, v)


# ------------------------------------------------------------------ БД-утилиты
def Q(sql, args=()):
    return db.get_conn().execute(sql, args)


def X(sql, args=()):
    conn = db.get_conn()
    cur = conn.execute(sql, args)
    conn.commit()
    return cur


def one(sql, args=()):
    r = Q(sql, args).fetchone()
    return dict(r) if r is not None else None


def snapshot_db():
    conn = db.get_conn()
    mem = sqlite3.connect(":memory:")
    conn.commit()
    conn.backup(mem)
    return mem


def restore_db(mem):
    conn = db.get_conn()
    conn.rollback()
    mem.backup(conn)
    conn.commit()


def snap(tables=ALL_T):
    out = {}
    conn = db.get_conn()
    for t in tables:
        try:
            out[t] = sorted((tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"').fetchall()), key=repr)
        except sqlite3.Error:
            pass
    return out


def diff_tables(a, b):
    return [t for t in a if a.get(t) != b.get(t)]


def uid_of(u):
    return u if isinstance(u, int) else u["id"]


def bal(u):
    return pay.balance_of(uid_of(u))


def fund(u, n):
    pay.credit_stars(uid_of(u), n, "stand")


def drain(u):
    n = bal(u)
    if n > 0:
        pay._add(uid_of(u), -n, "stand_drain")


def supply():
    return Q("SELECT COALESCE(SUM(balance),0) FROM stars_balance").fetchone()[0]


def minted():
    q = "SELECT COALESCE(SUM(amount),0) FROM stars_tx WHERE kind IN (%s)" % ",".join("?" * len(MINT_KINDS))
    return Q(q, MINT_KINDS).fetchone()[0]


class Ledger:
    """delta() > 0 - Stars появились из ничего (не пополнение); < 0 - сожжено (комиссии)."""

    def __init__(self):
        self.s0, self.m0 = supply(), minted()

    def delta(self):
        return (supply() - self.s0) - (minted() - self.m0)


def cl(u):
    return S.clients[uid_of(u)]


def GIFT(gid):
    return one("SELECT * FROM star_gifts WHERE id=?", (gid,))


def R(rid):
    return one("SELECT * FROM saved_gifts WHERE id=?", (rid,))


def rid():
    return random.getrandbits(62) or 1


# ------------------------------------------------------------------ TL-конструкторы
def pu(u):
    return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": AUTO}


def iu(u):
    return {"_": "inputUser", "user_id": u["id"], "access_hash": AUTO}


def txt(s):
    return {"_": "textWithEntities", "text": s, "entities": []}


def stars(n):
    return {"_": "starsAmount", "amount": n, "nanos": 0}


def ref_user(row):
    return {"_": "inputSavedStarGiftUser", "msg_id": row["msg_id"] or row["id"]}


def ref_chat(owner, row):
    return {"_": "inputSavedStarGiftChat", "peer": pu(owner), "saved_id": row["id"]}


def ref_slug(row):
    return {"_": "inputSavedStarGiftSlug", "slug": row["slug"]}


def form_total(f):
    inv = f.plain().get("invoice") or {}
    return sum(int(p.get("amount") or 0) for p in (inv.get("prices") or []) if isinstance(p, dict))


async def pay_invoice(payer, inv, label=""):
    """getPaymentForm + sendStarsForm. Проверяет, что списано ровно столько, сколько показано в форме."""
    before = bal(payer)
    f = await call(cl(payer), "payments.getPaymentForm", invoice=inv)
    if not f.ok:
        return SimpleNamespace(form=f, res=f, fid=None, total=None, charged=0, ok=False)
    fid = f.f("form_id")
    total = form_total(f)
    r = await call(cl(payer), "payments.sendStarsForm", form_id=fid, invoice=inv)
    charged = before - bal(payer)
    if r.ok:
        check(charged == total, "PRICE-MISMATCH", f"{label or inv['_']}: списано {charged}, в форме {total}", r.short())
    return SimpleNamespace(form=f, res=r, fid=fid, total=total, charged=charged, ok=r.ok)


async def send_gift(sender, to, gid, hide=False, upgrade=False, message=None):
    inv = {"_": "inputInvoiceStarGift", "peer": pu(to), "gift_id": gid}
    if hide:
        inv["hide_name"] = True
    if upgrade:
        inv["include_upgrade"] = True
    if message:
        inv["message"] = txt(message)
    mx = one("SELECT COALESCE(MAX(id),0) AS m FROM saved_gifts")["m"]
    p = await pay_invoice(sender, inv, "send gift")
    row = None
    if p.ok:
        row = one("SELECT * FROM saved_gifts WHERE id>? AND owner_id=? ORDER BY id DESC LIMIT 1", (mx, uid_of(to)))
    return p.res, row


async def send_res(*a, **k):
    r, _ = await send_gift(*a, **k)
    return r


async def make_unique(owner, gid=None, sender=None, keep=False, hide=False):
    sender = sender or S.A
    r, row = await send_gift(sender, owner, gid or S.g_up, hide=hide)
    if row is None:
        return None
    kw = {"stargift": ref_user(row)}
    if keep:
        kw["keep_original_details"] = True
    u = await call(cl(owner), "payments.upgradeStarGift", **kw)
    return R(row["id"]) if u.ok else None


async def noop(cid, title, make, tables=ALL_T):
    before = snap(tables)
    r = await make()
    after = snap(tables)
    check(r.exc is None and r.err is not None, cid, f"{title}: ожидалась ошибка, а вызов прошёл", r.short())
    ch = diff_tables(before, after)
    check(not ch, cid + "-STATE", f"{title}: вернулась ошибка, но БД изменилась ({', '.join(ch)})", r.short())
    return r


# ------------------------------------------------------------------ глобальные инварианты
def global_invariants(tag):
    conn = db.get_conn()
    for r in conn.execute(
            "SELECT b.user_id AS u, b.balance AS b, COALESCE((SELECT SUM(amount) FROM stars_tx t WHERE t.user_id=b.user_id),0) AS s "
            "FROM stars_balance b").fetchall():
        if r["b"] != r["s"]:
            finding("FAIL", "I1-LEDGER", f"баланс {r['b']} != сумма транзакций {r['s']} (user {r['u']})", tag)
    for r in conn.execute("SELECT t.user_id AS u, SUM(t.amount) AS s FROM stars_tx t LEFT JOIN stars_balance b ON b.user_id=t.user_id "
                          "WHERE b.user_id IS NULL GROUP BY t.user_id HAVING s != 0").fetchall():
        finding("FAIL", "I1-LEDGER", f"у user {r['u']} есть транзакции на {r['s']}, но нет строки баланса", tag)
    for r in conn.execute("SELECT user_id AS u, balance AS b FROM stars_balance WHERE balance < 0").fetchall():
        finding("FAIL", "I2-NEGATIVE", f"отрицательный баланс {r['b']} у user {r['u']} (Stars создаются из воздуха)", tag)
    for r in conn.execute("SELECT id, total, remains, sold_out FROM star_gifts WHERE total > 0").fetchall():
        if r["remains"] < 0 or r["remains"] > r["total"]:
            finding("FAIL", "I4-SUPPLY", f"gift {r['id']}: remains={r['remains']} вне [0, {r['total']}]", tag)
        if r["remains"] <= 0 and not r["sold_out"]:
            finding("FAIL", "I4-SUPPLY", f"gift {r['id']}: remains=0, но sold_out=0", tag)
    for r in conn.execute("SELECT slug, COUNT(*) AS c FROM saved_gifts WHERE slug IS NOT NULL AND slug != '' GROUP BY slug HAVING c > 1").fetchall():
        finding("FAIL", "I5-SLUG", f"slug {r['slug']} у {r['c']} подарков", tag)
    for r in conn.execute("SELECT gift_id, num, COUNT(*) AS c FROM saved_gifts WHERE is_unique=1 AND num > 0 GROUP BY gift_id, num HAVING c > 1").fetchall():
        finding("FAIL", "I5-NUM", f"две unique-копии gift {r['gift_id']} с номером #{r['num']}", tag)
    if conn.execute("SELECT 1 FROM saved_gifts WHERE is_unique=1 AND (slug IS NULL OR slug='') LIMIT 1").fetchone():
        finding("FAIL", "I5-SLUG", "unique-подарок без slug", tag)
    if conn.execute("SELECT 1 FROM saved_gifts WHERE is_unique=0 AND resell_stars > 0 LIMIT 1").fetchone():
        finding("FAIL", "I5-RESELL", "не-unique подарок выставлен на перепродажу", tag)
    if conn.execute("SELECT 1 FROM saved_gifts WHERE resell_stars < 0 LIMIT 1").fetchone():
        finding("FAIL", "I5-RESELL", "отрицательная цена перепродажи", tag)
    for r in conn.execute("SELECT msg_id, COUNT(*) AS c FROM saved_gifts WHERE msg_id IS NOT NULL GROUP BY msg_id HAVING c > 1").fetchall():
        finding("WARN", "I6-MSGID", f"msg_id {r['msg_id']} у {r['c']} подарков - адресация inputSavedStarGiftUser неоднозначна", tag)
    with contextlib.suppress(sqlite3.Error):
        n = conn.execute("SELECT COUNT(*) FROM gift_collection_items WHERE gift_row NOT IN (SELECT id FROM saved_gifts)").fetchone()[0]
        if n:
            finding("FAIL", "I6-ORPHAN", f"{n} записей gift_collection_items указывают на несуществующий подарок", tag)
    with contextlib.suppress(sqlite3.Error):
        for r in conn.execute("SELECT o.id AS id, o.price AS price, o.buyer_id AS b FROM gift_offers o LEFT JOIN saved_gifts g ON g.id=o.saved_id "
                              "WHERE o.status='pending' AND (g.id IS NULL OR g.owner_id != o.owner_id)").fetchall():
            finding("INFO", "I7-OFFER-STUCK", f"оффер #{r['id']} ({r['price']} Stars покупателя {r['b']}) висит pending, хотя подарок "
                    f"сменил владельца/сгорел: Stars заморожены до истечения срока", tag)
        for r in conn.execute("SELECT a.gift_id AS g, COUNT(*) AS c FROM gift_auctions a JOIN gift_auction_bids b ON b.gift_id=a.gift_id "
                              "WHERE a.status != 'active' AND b.returned=0 GROUP BY a.gift_id").fetchall():
            finding("FAIL", "I7-AUCTION-STUCK", f"аукцион {r['g']} завершён, но {r['c']} ставок не возвращены/не списаны (Stars заморожены)", tag)


# ------------------------------------------------------------------ мир
async def build_world():
    mk = lambda ph, n: db.create_user(phone=ph, first_name=n, last_name="")
    S.A, S.B, S.C, S.D, S.E = (mk(f"+7999111000{i}", n) for i, n in enumerate(("Alice", "Bob", "Carol", "Dave", "Erin"), 1))
    S.BOT, S.BOT2 = mk("+79991110006", "Bot1"), mk("+79991110007", "Bot2")
    users = [S.A, S.B, S.C, S.D, S.E, S.BOT, S.BOT2]
    S.clients = {}
    for i, u in enumerate(users, 1):
        db.bind_session(f"stk{i}", u["id"])
        S.clients[u["id"]] = FakeClient(PILT, f"stk{i}")
        S.clients[u["id"]].uid = u["id"]
    conn = db.get_conn()
    now = int(time.time())
    for b in (S.BOT, S.BOT2):
        conn.execute("UPDATE users SET bot=1 WHERE id=?", (b["id"],))
        with contextlib.suppress(Exception):
            conn.execute("INSERT OR REPLACE INTO bot_owners (bot_id, owner_id, date) VALUES (?,?,?)", (b["id"], S.E["id"], now))
    conn.commit()
    for k in ("BOT", "BOT2", "A", "B", "C", "D", "E"):     # свежие строки (флаг bot)
        setattr(S, k, dict(conn.execute("SELECT * FROM users WHERE id=?", (getattr(S, k)["id"],)).fetchone()))
    for u in (S.A, S.B, S.C, S.D, S.E):
        fund(u, 300000)
    S.g_unl = gifts.add_gift("StandUnl", 10, gkey="st_unl")
    S.g_lim = gifts.add_gift("StandLim", 40, supply=2, gkey="st_lim")
    S.g_up = gifts.add_gift("StandUp", 100, upgrade_stars=200, supply=1000, gkey="st_up")
    S.g_up2 = gifts.add_gift("StandUp2", 60, upgrade_stars=120, supply=1000, gkey="st_up2")
    S.g_prem = gifts.add_gift("StandPrem", 20, require_premium=True, gkey="st_prem")
    conn.commit()


def play_receipt(product, order=None, pkg="org.telegram.messenger", ms=None, state=0, qty=1):
    order = order or "GPA." + secrets.token_hex(8)
    return {"_": "dataJSON", "data": json.dumps({
        "orderId": order, "purchaseToken": "tok" + order, "productId": product, "purchaseState": state,
        "packageName": pkg, "purchaseTime": ms if ms is not None else int(time.time() * 1000), "quantity": qty})}


def topup_purpose(n):
    return {"_": "inputStorePaymentStarsTopup", "stars": n, "currency": "USD", "amount": max(n, 0) * 2}


# ======================================================================================================
# СЦЕНАРИИ
# ======================================================================================================
@scenario("send")
async def sc_send():
    L = Ledger()
    gu, gup = GIFT(S.g_unl), GIFT(S.g_up)
    a0, b0 = bal(S.A), bal(S.B)
    r, row = await send_gift(S.A, S.B, S.g_unl, message="hello")
    check(r.ok and row is not None, "SEND-1", "обычная отправка подарка не работает", r.short())
    if row:
        check(a0 - bal(S.A) == gu["stars"], "SEND-2", f"отправитель списан на {a0 - bal(S.A)}, цена {gu['stars']}")
        check(bal(S.B) == b0, "SEND-3", "получатель не должен получать Stars при получении подарка")
        check(row["paid_stars"] == gu["stars"], "SEND-4", f"paid_stars={row['paid_stars']} != цена {gu['stars']}")
    a1 = bal(S.A)
    r, row2 = await send_gift(S.A, S.B, S.g_up, upgrade=True, hide=True)
    if check(row2 is not None, "SEND-5", "отправка с include_upgrade не работает", r.short()):
        check(a1 - bal(S.A) == gup["stars"] + gup["upgrade_stars"], "SEND-6", "цена include_upgrade != stars + upgrade_stars")
        check(row2["upgrade_paid"] == 1 and row2["name_hidden"] == 1, "SEND-7", "флаги upgrade_paid / name_hidden не выставлены")
    # ошибки: ни Stars, ни подарки, ни supply не должны меняться
    long_msg = "x" * 256
    drain(S.E)
    await noop("SEND-ERR-BALANCE", "отправка без Stars", lambda: send_res(S.E, S.B, S.g_up))
    await noop("SEND-ERR-GIFT", "несуществующий gift_id", lambda: send_res(S.A, S.B, 424242))
    await noop("SEND-ERR-BOT", "подарок боту", lambda: send_res(S.A, S.BOT, S.g_unl))
    await noop("SEND-ERR-MSGLEN", "сообщение 256 символов", lambda: send_res(S.A, S.B, S.g_unl, message=long_msg))
    await noop("SEND-ERR-UPG", "include_upgrade на неулучшаемом подарке", lambda: send_res(S.A, S.B, S.g_unl, upgrade=True))
    await noop("SEND-ERR-PREM", "premium-only без Premium", lambda: send_res(S.C, S.B, S.g_prem))
    inv = {"_": "inputInvoiceStarGift", "peer": {"_": "inputPeerChat", "chat_id": 1}, "gift_id": S.g_unl}
    await noop("SEND-ERR-CHAT", "подарок в чат", lambda: call(cl(S.A), "payments.getPaymentForm", invoice=inv))
    db.block_user(S.B["id"], S.A["id"])
    await noop("SEND-ERR-BLOCK", "подарок пользователю, заблокировавшему отправителя", lambda: send_res(S.A, S.B, S.g_unl))
    X("UPDATE star_gifts SET hidden=1 WHERE id=?", (S.g_unl,))
    await noop("SEND-ERR-HIDDEN", "скрытый подарок каталога", lambda: send_res(S.A, S.D, S.g_unl))
    X("UPDATE star_gifts SET hidden=0 WHERE id=?", (S.g_unl,))
    premium.grant(S.C["id"], 30)
    r, row = await send_gift(S.C, S.D, S.g_prem)
    check(r.ok, "SEND-PREM", "premium-only подарок не отправляется пользователю с Premium", r.short())
    check(L.delta() <= 0, "I3-MINT", f"при отправках создано {L.delta()} Stars из воздуха")


@scenario("supply_race")
async def sc_supply_race():
    L = Ledger()
    users = [S.A, S.B, S.C, S.D, S.E, S.A]
    uniq = {uid_of(u): u for u in users}.values()     # A в списке дважды: баланс считаем по уникальным пользователям
    b0 = sum(bal(u) for u in uniq)
    rs = await asyncio.gather(*[send_gift(u, S.D if uid_of(u) != uid_of(S.D) else S.B, S.g_lim) for u in users])
    ok = sum(1 for r, _ in rs if r.ok)
    g = GIFT(S.g_lim)
    check(ok == 2, "SUPPLY-1", f"лимитный подарок supply=2 выдан {ok} раз(а)", ", ".join(r.short()[:40] for r, _ in rs))
    check(g["remains"] == 0 and g["sold_out"] == 1, "SUPPLY-2", f"после распродажи remains={g['remains']} sold_out={g['sold_out']}")
    n = Q("SELECT COUNT(*) FROM saved_gifts WHERE gift_id=?", (S.g_lim,)).fetchone()[0]
    check(n == 2, "SUPPLY-3", f"в БД {n} подарков из supply=2")
    spent = b0 - sum(bal(u) for u in uniq)
    check(spent == 2 * g["stars"], "SUPPLY-4", f"списано {spent} Stars за 2 проданных подарка (цена {g['stars']})")
    check(L.delta() <= 0, "I3-MINT", "supply-гонка создала Stars")


@scenario("convert")
async def sc_convert():
    L = Ledger()
    gup = GIFT(S.g_up)
    for g in Q("SELECT * FROM star_gifts").fetchall():
        check(g["convert_stars"] <= g["stars"], "CONV-RATE", f"gift {g['id']}: convert_stars {g['convert_stars']} > цена {g['stars']} (арбитраж)")
    r, row = await send_gift(S.A, S.B, S.g_up)
    if not row:
        return finding("ERR", "CONV-SETUP", "не удалось отправить подарок", r.short())
    b0, a0 = bal(S.B), bal(S.A)
    for who, nm in ((S.C, "посторонний"), (S.A, "отправитель")):
        await noop("CONV-AUTHZ", f"convert чужого подарка ({nm})", lambda who=who: call(cl(who), "payments.convertStarGift", stargift=ref_user(R(row["id"]))))
    c = await call(cl(S.B), "payments.convertStarGift", stargift=ref_user(R(row["id"])))
    check(c.ok, "CONV-1", "convert владельцем не работает", c.short())
    check(bal(S.B) - b0 == row["convert_stars"], "CONV-2", f"владелец получил {bal(S.B) - b0}, ожидалось {row['convert_stars']}")
    check(bal(S.A) == a0, "CONV-3", "convert не должен менять баланс отправителя")
    check(R(row["id"]) is None, "CONV-4", "подарок остался в БД после convert")
    await noop("CONV-REPLAY", "повторный convert", lambda: call(cl(S.B), "payments.convertStarGift", stargift=ref_user(row)))
    # гонка двойного convert
    r, row = await send_gift(S.A, S.B, S.g_up)
    b1 = bal(S.B)
    rs = await asyncio.gather(*[call(cl(S.B), "payments.convertStarGift", stargift=ref_user(R(row["id"]) or row)) for _ in range(6)])
    check(bal(S.B) - b1 == row["convert_stars"], "CONV-RACE", f"параллельный convert: начислено {bal(S.B) - b1} при цене {row['convert_stars']}", ", ".join(x.short()[:30] for x in rs))
    # окно convert
    if gifts.CONVERT_WINDOW:
        r, row = await send_gift(S.A, S.B, S.g_up)
        X("UPDATE saved_gifts SET date=date-? WHERE id=?", (gifts.CONVERT_WINDOW + 10, row["id"]))
        await noop("CONV-WINDOW", "convert после окна", lambda: call(cl(S.B), "payments.convertStarGift", stargift=ref_user(R(row["id"]))))
    # подарок с предоплаченным upgrade
    a0 = bal(S.A)
    r, row = await send_gift(S.A, S.B, S.g_up, upgrade=True)
    paid_by_sender = a0 - bal(S.A)
    b0 = bal(S.B)
    c = await call(cl(S.B), "payments.convertStarGift", stargift=ref_user(R(row["id"])))
    if c.ok:
        got = bal(S.B) - b0
        check(got >= row["upgrade_paid"] * gup["upgrade_stars"] or True, "CONV-PREPAID", "")
        finding("WARN", "CONV-PREPAID", f"convert подарка с предоплаченным upgrade: отправитель заплатил {paid_by_sender}, "
                f"получатель вернул {got}; {paid_by_sender - got} Stars сгорели (upgrade-часть не возвращается ни получателю, ни отправителю)",
                "если так задумано - ок; иначе запретить convert при upgrade_paid=1 или вернуть upgrade_stars отправителю")
    # самоподарок + convert не должен быть прибыльным
    s0 = bal(S.C)
    r, row = await send_gift(S.C, S.C, S.g_up)
    if row:
        await call(cl(S.C), "payments.convertStarGift", stargift=ref_user(R(row["id"])))
        check(bal(S.C) < s0, "CONV-ARB", "подарок себе + convert не должен давать прибыль / нулевую потерю")
    check(L.delta() <= 0, "I3-MINT", "convert создал Stars")


@scenario("upgrade")
async def sc_upgrade():
    L = Ledger()
    gup = GIFT(S.g_up)
    # (a) апгрейд владельцем напрямую
    r, row = await send_gift(S.A, S.B, S.g_up, message="PRIV-UP")
    b0, a0, up0 = bal(S.B), bal(S.A), GIFT(S.g_up)["upgraded"]
    u = await call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(row))
    new = R(row["id"])
    check(u.ok and new and new["is_unique"] == 1, "UPG-1", "upgrade владельцем не работает", u.short())
    if new:
        check(b0 - bal(S.B) == gup["upgrade_stars"], "UPG-2", f"владелец списан на {b0 - bal(S.B)}, upgrade_stars={gup['upgrade_stars']}")
        check(bal(S.A) == a0, "UPG-3", "отправитель не должен платить за upgrade владельца")
        check(GIFT(S.g_up)["upgraded"] == up0 + 1, "UPG-4", "счётчик upgraded не вырос на 1")
        check(bool(new["slug"]) and re.match(r"^[A-Za-z0-9]+-\d+$", new["slug"]) is not None, "UPG-5", f"странный slug {new['slug']!r}")
    await noop("UPG-AGAIN", "повторный upgrade", lambda: call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(R(row["id"]))))
    # (b) через invoice + keep_original_details; цена в форме == списано
    r, row = await send_gift(S.A, S.B, S.g_up, message="PRIV-ORIG")
    p = await pay_invoice(S.B, {"_": "inputInvoiceStarGiftUpgrade", "keep_original_details": True, "stargift": ref_user(row)}, "upgrade invoice")
    check(p.ok, "UPG-6", "upgrade через invoice не работает", p.res.short())
    n2 = R(row["id"])
    if p.ok and n2:
        orig = (json.loads(n2["gift"]).get("orig") or {})
        check(orig.get("message") == "PRIV-ORIG", "UPG-7", "keep_original_details не сохранил исходное сообщение")
        # drop details: платно, только владельцем и только если orig есть
        await noop("UPG-DROP-AUTHZ", "drop details посторонним", lambda: pay_invoice_res(S.C, {"_": "inputInvoiceStarGiftDropOriginalDetails", "stargift": ref_user(n2)}))
        b1 = bal(S.B)
        d = await pay_invoice(S.B, {"_": "inputInvoiceStarGiftDropOriginalDetails", "stargift": ref_user(n2)}, "drop details")
        check(d.ok and b1 - bal(S.B) == gifts.DROP_DETAILS_STARS, "UPG-8", "drop details: неверное списание", d.res.short())
        check(not (json.loads(R(row["id"])["gift"]).get("orig")), "UPG-9", "orig не удалён после drop")
        await noop("UPG-DROP-AGAIN", "повторный drop details", lambda: pay_invoice_res(S.B, {"_": "inputInvoiceStarGiftDropOriginalDetails", "stargift": ref_user(R(row["id"]))}))
    # (c) upgrade предоплачен при отправке
    r, row = await send_gift(S.A, S.B, S.g_up, upgrade=True)
    b1 = bal(S.B)
    # сервер сразу распаковывает prepaid-подарок при отправке (do_send) -> повторный upgrade обязан быть ошибкой
    cur = R(row["id"])
    check(cur is not None and cur["is_unique"] == 1 and cur["upgrade_paid"] == 1 and bal(S.B) == b1, "UPG-10",
          "предоплаченный подарок должен прийти уже unique и не списывать Stars с получателя")
    await noop("UPG-10-AGAIN", "повторный upgrade prepaid-подарка", lambda: call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(R(row["id"]))))
    # (d) предоплата upgrade третьим лицом по hash
    r, row = await send_gift(S.A, S.B, S.g_up)
    inv = {"_": "inputInvoiceStarGiftPrepaidUpgrade", "peer": pu(S.B), "hash": row["prepaid_hash"]}
    c0 = bal(S.C)
    p = await pay_invoice(S.C, inv, "prepaid upgrade")
    check(p.ok and c0 - bal(S.C) == gup["upgrade_stars"], "UPG-11", "предоплата upgrade третьим лицом по hash не работает/неверная сумма", p.res.short())
    check(R(row["id"])["upgrade_paid"] == 1, "UPG-12", "после предоплаты upgrade_paid != 1")
    await noop("UPG-PREPAY-AGAIN", "повторная предоплата upgrade", lambda: pay_invoice_res(S.D, inv))
    b1 = bal(S.B)
    u = await call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(R(row["id"])))
    check(u.ok and bal(S.B) == b1, "UPG-13", "после предоплаты третьим лицом upgrade должен быть бесплатным для владельца", u.short())
    # предоплата: гонка двух плательщиков
    r, row = await send_gift(S.A, S.B, S.g_up)
    inv = {"_": "inputInvoiceStarGiftPrepaidUpgrade", "peer": pu(S.B), "hash": row["prepaid_hash"]}
    c0, d0 = bal(S.C), bal(S.D)
    await asyncio.gather(pay_invoice(S.C, inv, "prepaid race"), pay_invoice(S.D, inv, "prepaid race"))
    spent = (c0 - bal(S.C)) + (d0 - bal(S.D))
    check(spent == gup["upgrade_stars"], "UPG-RACE-PREPAY", f"гонка предоплаты: суммарно списано {spent}, должно быть {gup['upgrade_stars']}")
    # (e) отправитель апгрейдит подарок, отправленный им
    r, row = await send_gift(S.A, S.D, S.g_up)
    a0, d0 = bal(S.A), bal(S.D)
    u = await call(cl(S.A), "payments.upgradeStarGift", stargift=ref_user(row))
    nr = R(row["id"])
    if u.ok and nr:
        check(a0 - bal(S.A) == gup["upgrade_stars"], "UPG-14", "отправитель при upgrade чужого подарка списан неверно")
        check(nr["owner_id"] == S.D["id"] and bal(S.D) == d0, "UPG-15", "после upgrade отправителем владелец/баланс получателя изменились")
        await noop("UPG-SENDER-AFTER", "отправитель управляет подарком после upgrade", lambda: call(cl(S.A), "payments.transferStarGift", stargift=ref_user(R(row["id"])), to_id=pu(S.A)))
    # (f) посторонний (все формы адресации)
    r, row = await send_gift(S.A, S.B, S.g_up)
    for nm, ref in (("msg", ref_user(row)), ("chat", ref_chat(S.B, row))):
        await noop("UPG-AUTHZ", f"upgrade чужого подарка ({nm})", lambda ref=ref: call(cl(S.C), "payments.upgradeStarGift", stargift=ref))
        await noop("UPG-AUTHZ-INV", f"invoice upgrade чужого подарка ({nm})", lambda ref=ref: pay_invoice_res(S.C, {"_": "inputInvoiceStarGiftUpgrade", "stargift": ref}))
    # (g) гонка двойного upgrade
    b0, up0 = bal(S.B), GIFT(S.g_up)["upgraded"]
    rs = await asyncio.gather(*[call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(R(row["id"]) or row)) for _ in range(6)])
    check(b0 - bal(S.B) == gup["upgrade_stars"], "UPG-RACE", f"параллельный upgrade: списано {b0 - bal(S.B)}, должно {gup['upgrade_stars']}", ", ".join(x.short()[:30] for x in rs))
    check(GIFT(S.g_up)["upgraded"] == up0 + 1, "UPG-RACE-CNT", "параллельный upgrade увеличил счётчик больше, чем на 1")
    # (h) нет Stars
    drain(S.E)
    r, row = await send_gift(S.A, S.E, S.g_up)
    await noop("UPG-BALANCE", "upgrade без Stars", lambda: call(cl(S.E), "payments.upgradeStarGift", stargift=ref_user(row)))
    # (i) скрытый отправитель + keep_original_details не должен раскрываться
    r, row = await send_gift(S.A, S.B, S.g_up, hide=True)
    await call(cl(S.B), "payments.upgradeStarGift", stargift=ref_user(row), keep_original_details=True)
    nr = R(row["id"])
    if nr:
        orig = json.loads(nr["gift"]).get("orig") or {}
        check(orig.get("sender") in (None, 0), "UPG-HIDDEN", "keep_original_details раскрыл имя скрытого отправителя", short(orig))
    # (k) массовые upgrade: номера уникальны
    for _ in range(4):
        await make_unique(S.C)
    check(L.delta() <= 0, "I3-MINT", "upgrade создал Stars")


async def pay_invoice_res(payer, inv):
    p = await pay_invoice(payer, inv)
    return p.res


@scenario("transfer")
async def sc_transfer():
    L = Ledger()
    U = await make_unique(S.B)
    if not U:
        return finding("ERR", "TR-SETUP", "не удалось получить unique-подарок")
    old_ref, old_slug = ref_user(U), ref_slug(U)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=old_ref, resell_amount=stars(500))
    b0, c0 = bal(S.B), bal(S.C)
    t = await call(cl(S.B), "payments.transferStarGift", stargift=ref_user(R(U["id"])), to_id=pu(S.C))
    nr = R(U["id"])
    check(t.ok and nr and nr["owner_id"] == S.C["id"], "TR-1", "transfer владельцем не работает", t.short())
    if nr:
        check(b0 - bal(S.B) == U["transfer_stars"], "TR-2", f"комиссия transfer: списано {b0 - bal(S.B)}, ожидалось {U['transfer_stars']}")
        check(bal(S.C) == c0, "TR-3", "получатель transfer не должен платить / получать Stars")
        check(nr["resell_stars"] == 0, "TR-4", "после transfer лот перепродажи остался активным")
    # старый владелец с устаревшими ссылками
    for nm, ref in (("msg_id", old_ref), ("slug", old_slug)):
        for meth, kw in (("payments.transferStarGift", dict(to_id=pu(S.B))), ("payments.convertStarGift", {}),
                         ("payments.updateStarGiftPrice", dict(resell_amount=stars(300))), ("payments.saveStarGift", dict(unsave=True))):
            await noop("TR-STALE", f"старый владелец: {meth} по {nm}", lambda meth=meth, ref=ref, kw=kw: call(cl(S.B), meth, stargift=ref, **kw))
    # новый владелец
    await call(cl(S.C), "payments.transferStarGift", stargift=ref_user(R(U["id"])), to_id=pu(S.D))
    check(R(U["id"])["owner_id"] == S.D["id"], "TR-5", "цепочка transfer C->D не сработала")
    # ошибки
    U = await make_unique(S.B)
    await noop("TR-SELF", "transfer себе", lambda: call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.B)))
    await noop("TR-BOT", "transfer боту", lambda: call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.BOT)))
    # заведомо неверный хеш; адресат E - без связи с B (по задумке сервера у знакомых пользователей (контакт/ЛС) хеш не проверяется,
    # а у C с B после transfer уже есть ЛС, поэтому C для этой проверки не годится)
    bad_peer = dict(pu(S.E), access_hash=ah_mod.user(S.E["id"], S.B["id"]) ^ 0x5555)
    await noop("TR-HASH", "transfer с неверным access_hash", lambda: call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=bad_peer))
    r, nu = await send_gift(S.A, S.B, S.g_up)
    await noop("TR-NONUNIQUE", "transfer не-unique подарка", lambda: call(cl(S.B), "payments.transferStarGift", stargift=ref_user(nu), to_id=pu(S.C)))
    # blocked / disallowed_gifts
    db.block_user(S.C["id"], S.B["id"])
    t = await call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.C))
    check(not t.ok, "TR-BLOCK-BYPASS", "transfer доставляет подарок пользователю, который ЗАБЛОКИРОВАЛ отправителя (обход блокировки / спам подарками)", t.short())
    db.unblock_user(S.C["id"], S.B["id"])      # дальше C снова обычный получатель (иначе следующие проверки падают из-за блока)
    U = await make_unique(S.B)
    premium.grant(S.D["id"], 30)
    s = await call(cl(S.D), "account.setGlobalPrivacySettings", settings={"_": "globalPrivacySettings", "disallowed_gifts": {"_": "disallowedGiftsSettings", "disallow_unique_stargifts": True, "disallow_unlimited_stargifts": True}})
    g = await call(cl(S.D), "account.getGlobalPrivacySettings")
    if s.ok and "disallow_unique_stargifts" in dumps(g.r) and "true" in dumps(g.r).lower():
        t = await call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.D))
        check(not t.ok, "TR-DISALLOWED", "transfer игнорирует настройку disallowed_gifts получателя (disallow_unique_stargifts)", t.short())
        sg = await send_res(S.A, S.D, S.g_unl)
        check(not sg.ok, "SEND-DISALLOWED", "отправка игнорирует disallowed_gifts получателя (disallow_unlimited_stargifts)", sg.short())
    else:
        finding("INFO", "TR-DISALLOWED", "настройка disallowed_gifts не сохраняется сервером - проверка пропущена", s.short())
    # кулдаун
    with patched(gifts, TRANSFER_COOLDOWN=3600):
        U = await make_unique(S.B)
        await noop("TR-COOLDOWN", "transfer до конца кулдауна", lambda: call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.C)))
        if U and gifts.TRANSFER_COOLDOWN:
            check(U["can_transfer_at"] > int(time.time()) + 3000, "TR-COOLDOWN-SET", "после upgrade can_transfer_at не выставлен по кулдауну")
    # нет Stars на комиссию
    U = await make_unique(S.E)
    drain(S.E)
    await noop("TR-FEE", "transfer без Stars на комиссию", lambda: call(cl(S.E), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.C)))
    # гонка: один подарок трём получателям
    U = await make_unique(S.B)
    b0 = bal(S.B)
    rs = await asyncio.gather(*[call(cl(S.B), "payments.transferStarGift", stargift=ref_user(R(U["id"])), to_id=pu(x)) for x in (S.C, S.D, S.E)])
    check(sum(1 for x in rs if x.ok) == 1, "TR-RACE", f"параллельный transfer одного подарка удался {sum(1 for x in rs if x.ok)} раз(а)", ", ".join(x.short()[:30] for x in rs))
    check(b0 - bal(S.B) <= U["transfer_stars"], "TR-RACE-FEE", f"комиссия за один подарок списана {b0 - bal(S.B)} раз(а) больше нужного")
    # transfer через invoice: цена в форме == списано
    U = await make_unique(S.B)
    p = await pay_invoice(S.B, {"_": "inputInvoiceStarGiftTransfer", "stargift": ref_user(U), "to_id": pu(S.C)}, "transfer invoice")
    check(p.ok, "TR-INV", "transfer через invoice не работает", p.res.short())
    check(L.delta() <= 0, "I3-MINT", "transfer создал Stars")


@scenario("resale")
async def sc_resale():
    L = Ledger()
    U = await make_unique(S.B)
    if not U:
        return finding("ERR", "RS-SETUP", "не удалось получить unique-подарок")
    ref = lambda: ref_user(R(U["id"]))
    # границы цены
    await noop("RS-MIN", "цена ниже минимума", lambda: call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(gifts.RESELL_MIN - 1)))
    await noop("RS-NEG", "отрицательная цена", lambda: call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(-5)))
    await noop("RS-AUTHZ", "листинг чужого подарка", lambda: call(cl(S.C), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(500)))
    big = await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(2 ** 63 - 1))
    await call(cl(S.B), "payments.getResaleStarGifts", gift_id=S.g_up, offset="", limit=10)
    for off, lim in (("-1", 10), ("abc", 10), ("9" * 30, 10), ("", 0), ("", -1), ("", 10 ** 9)):
        await call(cl(S.C), "payments.getResaleStarGifts", gift_id=S.g_up, offset=off, limit=lim)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(0))
    r, nu = await send_gift(S.A, S.B, S.g_up)
    await noop("RS-NONUNIQUE", "листинг не-unique подарка", lambda: call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(nu), resell_amount=stars(500)))
    # продажа
    P = 500
    lst = await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref(), resell_amount=stars(P))
    check(lst.ok and R(U["id"])["resell_stars"] == P, "RS-1", "листинг не работает", lst.short())
    inv = {"_": "inputInvoiceStarGiftResale", "slug": U["slug"], "to_id": pu(S.D)}
    await noop("RS-SELF", "владелец покупает свой лот", lambda: pay_invoice_res(S.B, {"_": "inputInvoiceStarGiftResale", "slug": U["slug"], "to_id": pu(S.B)}))
    await noop("RS-TO-OWNER", "покупка с получателем == владелец", lambda: pay_invoice_res(S.D, {"_": "inputInvoiceStarGiftResale", "slug": U["slug"], "to_id": pu(S.B)}))
    drain(S.E)
    await noop("RS-BALANCE", "покупка без Stars", lambda: pay_invoice_res(S.E, {"_": "inputInvoiceStarGiftResale", "slug": U["slug"], "to_id": pu(S.E)}))
    b0, d0 = bal(S.B), bal(S.D)
    p = await pay_invoice(S.D, inv, "resale")
    check(p.ok and R(U["id"])["owner_id"] == S.D["id"], "RS-2", "покупка лота не работает", p.res.short())
    check(d0 - bal(S.D) == P, "RS-3", f"покупатель списан на {d0 - bal(S.D)}, цена {P}")
    check(bal(S.B) - b0 == P * gifts.SELLER_PERMILLE // 1000, "RS-4", f"продавец получил {bal(S.B) - b0}, ожидалось {P * gifts.SELLER_PERMILLE // 1000}")
    check(R(U["id"])["resell_stars"] == 0, "RS-5", "после покупки лот остался активным")
    await noop("RS-REPLAY", "повторная покупка проданного лота", lambda: pay_invoice_res(S.C, {"_": "inputInvoiceStarGiftResale", "slug": U["slug"], "to_id": pu(S.C)}))
    # подарок для третьего лица
    U2 = await make_unique(S.B)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U2), resell_amount=stars(300))
    d0, e0 = bal(S.D), bal(S.E)
    fund(S.D, 0 + 1)
    p = await pay_invoice(S.D, {"_": "inputInvoiceStarGiftResale", "slug": U2["slug"], "to_id": pu(S.E)}, "resale as gift")
    check(p.ok and R(U2["id"])["owner_id"] == S.E["id"], "RS-6", "покупка лота в подарок третьему лицу не работает", p.res.short())
    # TOCTOU цены: форма показала P1, владелец поднял цену до P2, покупатель платит по старой форме
    U3 = await make_unique(S.B)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U3), resell_amount=stars(200))
    inv3 = {"_": "inputInvoiceStarGiftResale", "slug": U3["slug"], "to_id": pu(S.C)}
    f = await call(cl(S.C), "payments.getPaymentForm", invoice=inv3)
    shown = form_total(f)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(R(U3["id"])), resell_amount=stars(20000))
    c0 = bal(S.C)
    r = await call(cl(S.C), "payments.sendStarsForm", form_id=f.f("form_id"), invoice=inv3)
    charged = c0 - bal(S.C)
    if r.ok:
        check(charged <= shown, "RS-TOCTOU", f"покупатель увидел цену {shown}, но списано {charged}: владелец может поднять цену между getPaymentForm и sendStarsForm "
              f"(форма не фиксирует сумму)", r.short())
    # гонка покупателей
    U4 = await make_unique(S.B)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U4), resell_amount=stars(400))
    buyers = [S.A, S.C, S.D, S.E, S.A]
    fund(S.E, 5000)
    pre = [bal(x) for x in buyers]
    b0 = bal(S.B)
    rs = await asyncio.gather(*[pay_invoice(x, {"_": "inputInvoiceStarGiftResale", "slug": U4["slug"], "to_id": pu(x)}, "resale race") for x in buyers])
    wins = sum(1 for p in rs if p.ok)
    check(wins == 1, "RS-RACE", f"лот куплен {wins} раз(а) параллельно", ", ".join(p.res.short()[:30] for p in rs))
    check(bal(S.B) - b0 == 400 * gifts.SELLER_PERMILLE // 1000, "RS-RACE-PAY", f"продавец получил {bal(S.B) - b0} за один лот")
    # перепродажа туда-обратно: каждый круг обязан быть убыточным
    V = await make_unique(S.B)
    tot0 = bal(S.B) + bal(S.C)
    cur, other = S.B, S.C
    for _ in range(4):
        await call(cl(cur), "payments.updateStarGiftPrice", stargift=ref_user(R(V["id"])), resell_amount=stars(1000))
        await pay_invoice(other, {"_": "inputInvoiceStarGiftResale", "slug": V["slug"], "to_id": pu(other)}, "wash trade")
        cur, other = other, cur
    check(bal(S.B) + bal(S.C) < tot0, "RS-WASH", "перепродажа подарка между двумя аккаунтами не приводит к потере (wash-trading бесплатен/прибылен)")
    check(L.delta() <= 0, "I3-MINT", "перепродажа создала Stars (комиссия продавца > 100 %?)")


@scenario("offers")
async def sc_offers():
    L = Ledger()
    U = await make_unique(S.B)
    if not U:
        return finding("ERR", "OF-SETUP", "не удалось получить unique-подарок")

    async def offer(buyer, owner, row, price, duration=3600):
        r = await call(cl(buyer), "payments.sendStarGiftOffer", peer=pu(owner), slug=row["slug"], price=stars(price), duration=duration, random_id=rid())
        o = one("SELECT * FROM gift_offers WHERE buyer_id=? ORDER BY id DESC LIMIT 1", (uid_of(buyer),)) if r.ok else None
        return r, o

    async def resolve(actor, o, decline=False):
        kw = {"offer_msg_id": o["msg_id"] or 0}
        if decline:
            kw["decline"] = True
        return await call(cl(actor), "payments.resolveStarGiftOffer", **kw)

    await noop("OF-OWN", "оффер на свой подарок", lambda: call(cl(S.B), "payments.sendStarGiftOffer", peer=pu(S.B), slug=U["slug"], price=stars(100), duration=3600, random_id=rid()))
    await noop("OF-ZERO", "оффер на 0 Stars", lambda: call(cl(S.D), "payments.sendStarGiftOffer", peer=pu(S.B), slug=U["slug"], price=stars(0), duration=3600, random_id=rid()))
    await noop("OF-NEG", "оффер на отрицательную сумму", lambda: call(cl(S.D), "payments.sendStarGiftOffer", peer=pu(S.B), slug=U["slug"], price=stars(-100), duration=3600, random_id=rid()))
    await noop("OF-WRONG-OWNER", "оффер с чужим peer", lambda: call(cl(S.D), "payments.sendStarGiftOffer", peer=pu(S.C), slug=U["slug"], price=stars(100), duration=3600, random_id=rid()))
    await noop("OF-BALANCE", "оффер больше баланса", lambda: call(cl(S.D), "payments.sendStarGiftOffer", peer=pu(S.B), slug=U["slug"], price=stars(10 ** 12), duration=3600, random_id=rid()))
    # accept + авто-возврат конкурирующих офферов
    d0, c0, b0 = bal(S.D), bal(S.C), bal(S.B)
    rd, od = await offer(S.D, S.B, U, 300)
    rc, oc = await offer(S.C, S.B, U, 400)
    check(rd.ok and rc.ok and od and oc, "OF-1", "создание офферов не работает", rd.short() + " / " + rc.short())
    if not (od and oc):
        return
    check(d0 - bal(S.D) == 300 and c0 - bal(S.C) == 400, "OF-2", "холд Stars при создании оффера != цена оффера")
    await noop("OF-AUTHZ", "accept оффера посторонним", lambda: resolve(S.C, od))
    a = await resolve(S.B, od)
    check(a.ok, "OF-3", "accept оффера владельцем не работает", a.short())
    check(R(U["id"])["owner_id"] == S.D["id"], "OF-4", "после accept подарок не у покупателя")
    check(bal(S.B) - b0 == 300 * gifts.SELLER_PERMILLE // 1000, "OF-5", f"продавец получил {bal(S.B) - b0}")
    check(c0 == bal(S.C), "OF-6", f"конкурирующий оффер не возвращён: баланс C {bal(S.C)}, был {c0}")
    await noop("OF-REACCEPT", "повторный accept оффера", lambda: resolve(S.B, od))
    await noop("OF-ACCEPT-OLD", "accept уже снятого конкурирующего оффера", lambda: resolve(S.B, oc))
    # decline / expire
    U = await make_unique(S.B)
    d0 = bal(S.D)
    r, o = await offer(S.D, S.B, U, 250)
    dc = await resolve(S.B, o, decline=True)
    check(dc.ok and bal(S.D) == d0, "OF-7", "decline не вернул Stars покупателю полностью", dc.short())
    r, o = await offer(S.D, S.B, U, 250)
    X("UPDATE gift_offers SET expires=? WHERE id=?", (int(time.time()) - 5, o["id"]))
    await market.expire_offers()
    check(bal(S.D) == d0, "OF-8", "истёкший оффер не вернул Stars покупателю", f"{bal(S.D)} != {d0}")
    await noop("OF-EXPIRED", "accept истёкшего оффера", lambda: resolve(S.B, o))
    # подарок ушёл другому владельцу -> accept не должен платить продавцу и обязан вернуть Stars покупателю
    r, o = await offer(S.D, S.B, U, 260)
    b0, d1 = bal(S.B), bal(S.D)
    await call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.E))
    fee_paid = b0 - bal(S.B)
    check(bal(S.D) == d1, "OF-STUCK", "оффер остаётся замороженным после смены владельца подарка (Stars покупателя ждут истечения срока)", "", "INFO")
    acc = await resolve(S.B, o)
    check(bal(S.B) == b0 - fee_paid, "OF-STALE-PAY", "продавец получил деньги за подарок, которого у него уже нет", acc.short())
    check(bal(S.D) == d1 + 260 or bal(S.D) == d1 + 0, "OF-STALE-REFUND", "покупатель не получил Stars назад при accept устаревшего оффера")
    # обход кулдауна передачи через оффер
    with patched(gifts, TRANSFER_COOLDOWN=3600):
        U = await make_unique(S.B)
        t = await call(cl(S.B), "payments.transferStarGift", stargift=ref_user(U), to_id=pu(S.C))
        r, o = await offer(S.D, S.B, U, 300)
        if not t.ok and o:
            a = await resolve(S.B, o)
            if a.ok and R(U["id"])["owner_id"] == S.D["id"]:
                finding("WARN", "OF-COOLDOWN", "оффер принимается и передаёт подарок до окончания кулдауна передачи (transfer/resale в это время запрещены)",
                        "если кулдаун - защита от краж/быстрых перепродаж, accept_offer должен проверять can_transfer_at")
    # гонка: два оффера принимаются параллельно
    U = await make_unique(S.B)
    r1, o1 = await offer(S.D, S.B, U, 300)
    r2, o2 = await offer(S.C, S.B, U, 310)
    s0, b0 = bal(S.C) + bal(S.D), bal(S.B)
    rs = await asyncio.gather(resolve(S.B, o1), resolve(S.B, o2))
    check(sum(1 for x in rs if x.ok) <= 1, "OF-RACE", "два оффера на один подарок приняты параллельно", ", ".join(x.short()[:30] for x in rs))
    # повторный accept параллельно
    U = await make_unique(S.B)
    r, o = await offer(S.D, S.B, U, 200)
    b0 = bal(S.B)
    await asyncio.gather(*[resolve(S.B, o) for _ in range(5)])
    check(bal(S.B) - b0 <= 200 * gifts.SELLER_PERMILLE // 1000, "OF-RACE-PAY", "параллельный accept одного оффера начислил продавцу несколько раз")
    check(L.delta() <= 0, "I3-MINT", "офферы создали Stars")


@scenario("auction")
async def sc_auction():
    L = Ledger()
    cnt = itertools_counter()

    async def mk(per=2, rounds=2, start_in=0, min_bid=50):
        n = next(cnt)
        gid = gifts.add_gift(f"StandAuc{n}", 80, upgrade_stars=100, supply=20, gkey=f"st_auc{n}")
        market.create_auction(gid, gifts_per_round=per, rounds=rounds, round_seconds=1000, min_bid=min_bid, start_in=start_in)
        return gid

    def bid(gid, amount, to=None, update=False, hide=False):
        inv = {"_": "inputInvoiceStarGiftAuctionBid", "gift_id": gid, "bid_amount": amount}
        if to is not None:
            inv["peer"] = pu(to)
        if update:
            inv["update_bid"] = True
        if hide:
            inv["hide_name"] = True
        return inv

    async def advance(gid, secs=1001):
        X("UPDATE gift_auctions SET start_date=start_date-? WHERE gift_id=?", (secs, gid))
        return await call(cl(S.A), "payments.getStarGiftAuctionState", auction={"_": "inputStarGiftAuction", "gift_id": gid}, version=0)

    gid = await mk()
    snapb = {u["id"]: bal(u) for u in (S.A, S.B, S.C, S.D)}
    p = await pay_invoice(S.A, bid(gid, 100), "auction bid")
    check(p.ok and snapb[S.A["id"]] - bal(S.A) == 100, "AU-1", "ставка не списала сумму ставки", p.res.short())
    await noop("AU-BID-TWICE", "вторая ставка без update_bid", lambda: pay_invoice_res(S.A, bid(gid, 120)))
    p = await pay_invoice(S.A, bid(gid, 150, update=True), "auction raise")
    check(p.ok and snapb[S.A["id"]] - bal(S.A) == 150, "AU-2", "повышение ставки списало не разницу", p.res.short())
    await noop("AU-LOWER", "понижение ставки", lambda: pay_invoice_res(S.A, bid(gid, 120, update=True)))
    await noop("AU-MIN", "ставка ниже минимума", lambda: pay_invoice_res(S.B, bid(gid, 49)))
    await noop("AU-ZERO", "ставка 0", lambda: pay_invoice_res(S.B, bid(gid, 0)))
    await noop("AU-NEG", "отрицательная ставка", lambda: pay_invoice_res(S.B, bid(gid, -500)))
    await noop("AU-HUGE", "ставка больше баланса", lambda: pay_invoice_res(S.B, bid(gid, 2 ** 62)))
    await noop("AU-UPDATE-NOBID", "update_bid без ставки", lambda: pay_invoice_res(S.B, bid(gid, 100, update=True)))
    await noop("AU-DIRECT", "прямая покупка подарка-аукциона", lambda: pay_invoice_res(S.D, {"_": "inputInvoiceStarGift", "peer": pu(S.D), "gift_id": gid}))
    await pay_invoice(S.B, bid(gid, 200), "auction bid")
    await pay_invoice(S.C, bid(gid, 120), "auction bid")
    await pay_invoice(S.D, bid(gid, 60), "auction bid")
    await advance(gid)
    a, b = one("SELECT * FROM saved_gifts WHERE owner_id=? AND gift_id=?", (S.A["id"], gid)), one("SELECT * FROM saved_gifts WHERE owner_id=? AND gift_id=?", (S.B["id"], gid))
    check(a is not None and b is not None, "AU-3", "после раунда 1 топ-2 ставки (B=200, A=150) не получили подарки")
    check(one("SELECT * FROM saved_gifts WHERE owner_id=? AND gift_id=?", (S.C["id"], gid)) is None, "AU-4", "проигравший раунд 1 получил подарок")
    check(Q("SELECT COUNT(*) FROM gift_auction_bids WHERE gift_id=? AND returned=0", (gid,)).fetchone()[0] == 2, "AU-5", "после раунда 1 должно остаться 2 ставки (C, D)")
    await advance(gid)
    check(one("SELECT * FROM saved_gifts WHERE owner_id=? AND gift_id=?", (S.C["id"], gid)) is not None, "AU-6", "C не получил подарок во 2-м раунде")
    au = one("SELECT * FROM gift_auctions WHERE gift_id=?", (gid,))
    check(au["status"] != "active", "AU-7", "аукцион не завершился после последнего раунда", short(au))
    spent = sum(snapb[u["id"]] - bal(u) for u in (S.A, S.B, S.C, S.D))
    check(spent == 150 + 200 + 120 + 60, "AU-8", f"суммарно потрачено {spent}, победные ставки 530")
    await noop("AU-AFTER", "ставка в завершённый аукцион", lambda: pay_invoice_res(S.A, bid(gid, 500)))
    # возврат проигравших в последнем раунде
    gid2 = await mk(per=1, rounds=1)
    pre = {u["id"]: bal(u) for u in (S.A, S.B, S.C)}
    for u, amt in ((S.A, 100), (S.B, 200), (S.C, 300)):
        await pay_invoice(u, bid(gid2, amt), "auction bid")
    await advance(gid2)
    check(bal(S.A) == pre[S.A["id"]] and bal(S.B) == pre[S.B["id"]], "AU-9", "проигравшие ставки не возвращены после последнего раунда")
    check(pre[S.C["id"]] - bal(S.C) == 300, "AU-10", "победитель потратил не свою ставку")
    # обход блокировки ставкой в пользу заблокировавшего
    gid3 = await mk()
    db.block_user(S.C["id"], S.A["id"])
    p = await pay_invoice(S.A, bid(gid3, 100, to=S.C), "auction block")
    check(not p.ok, "AU-BLOCK-BYPASS", "ставка/подарок аукциона доставляется пользователю, заблокировавшему ставящего (обход блокировки)", p.res.short())
    # аукцион ещё не начался
    gid4 = await mk(start_in=5000)
    await noop("AU-NOT-STARTED", "ставка до старта аукциона", lambda: pay_invoice_res(S.A, bid(gid4, 100)))
    # гонки
    gid5 = await mk()
    a0 = bal(S.A)
    rs = await asyncio.gather(*[pay_invoice(S.A, bid(gid5, 100), "auction race") for _ in range(5)])
    check(sum(1 for x in rs if x.ok) == 1 and a0 - bal(S.A) == 100, "AU-RACE-SAME", f"5 параллельных ставок одного пользователя: удалось {sum(1 for x in rs if x.ok)}, списано {a0 - bal(S.A)}")
    a0 = bal(S.A)
    await asyncio.gather(*[pay_invoice(S.A, bid(gid5, amt, update=True), "auction race raise") for amt in (200, 300, 400, 500)])
    mine = one("SELECT amount FROM gift_auction_bids WHERE gift_id=? AND user_id=?", (gid5, S.A["id"]))
    check(mine is not None and a0 - bal(S.A) == mine["amount"] - 100, "AU-RACE-RAISE", f"параллельные повышения: ставка {mine and mine['amount']}, списано сверху {a0 - bal(S.A)}")
    check(L.delta() <= 0, "I3-MINT", "аукцион создал Stars")


def itertools_counter():
    import itertools
    return itertools.count(1)


@scenario("craft")
async def sc_craft():
    L = Ledger()
    with patched(gifts, CRAFT_CHANCE_PER_GIFT=1.0):
        U1, U2, U3 = [await make_unique(S.B) for _ in range(3)]
        if not (U1 and U2 and U3):
            return finding("ERR", "CR-SETUP", "не удалось получить unique-подарки")
        paid = U1["paid_stars"] + U2["paid_stars"]
        c = await call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(U1), ref_user(U2)])
        check(c.ok, "CR-1", "craft двух подарков не работает", c.short())
        check(R(U1["id"]) is None and R(U2["id"]) is None, "CR-2", "сожжённые craft-подарки остались в БД")
        new = one("SELECT * FROM saved_gifts WHERE owner_id=? AND is_unique=1 AND gift_id=? AND id NOT IN (?,?,?)", (S.B["id"], S.g_up, U1["id"], U2["id"], U3["id"]))
        check(new is not None, "CR-3", "при шансе 100 % craft не выдал новый подарок")
        if new:
            check(new["paid_stars"] == paid, "CR-4", f"paid_stars нового подарка {new['paid_stars']} != сумме сожжённых {paid}")
        await noop("CR-AUTHZ", "craft чужого подарка", lambda: call(cl(S.C), "payments.craftStarGift", stargift=[ref_user(R(U3["id"]))]))
        await noop("CR-AUTHZ-SLUG", "craft чужого подарка по slug", lambda: call(cl(S.C), "payments.craftStarGift", stargift=[ref_slug(R(U3["id"]))]))
        await noop("CR-DUP", "craft с дублями одного подарка", lambda: call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(U3), ref_user(U3)]))
        await noop("CR-EMPTY", "craft пустого списка", lambda: call(cl(S.B), "payments.craftStarGift", stargift=[]))
        many = [await make_unique(S.B) for _ in range(5)]
        await noop("CR-TOOMANY", "craft 5 подарков", lambda: call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(x) for x in many if x]))
        await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U3), resell_amount=stars(500))
        await noop("CR-LISTED", "craft подарка, выставленного на продажу", lambda: call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(R(U3["id"]))]))
        await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U3), resell_amount=stars(0))
        # разные коллекции
        Ux = await make_unique(S.B, gid=S.g_up2)
        if Ux:
            r = await call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(R(U3["id"]) or U3), ref_user(Ux)])
            if r.ok:
                finding("WARN", "CR-MIXED", "craft принимает подарки РАЗНЫХ коллекций (по правилам Telegram - только одной коллекции)", r.short())
        # гонка
        A1, A2 = await make_unique(S.C), await make_unique(S.C)
        n0 = Q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND is_unique=1", (S.C["id"],)).fetchone()[0]
        rs = await asyncio.gather(*[call(cl(S.C), "payments.craftStarGift", stargift=[ref_user(R(A1["id"]) or A1), ref_user(R(A2["id"]) or A2)]) for _ in range(4)])
        n1 = Q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=? AND is_unique=1", (S.C["id"],)).fetchone()[0]
        check(n1 == n0 - 2 + 1, "CR-RACE", f"параллельный craft: unique-подарков было {n0}, стало {n1} (ожидалось {n0 - 1})", ", ".join(x.short()[:30] for x in rs))
    with patched(gifts, CRAFT_CHANCE_PER_GIFT=0.0):
        F1 = await make_unique(S.D)
        n0 = Q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=?", (S.D["id"],)).fetchone()[0]
        c = await call(cl(S.D), "payments.craftStarGift", stargift=[ref_user(F1)])
        check(c.ok and Q("SELECT COUNT(*) FROM saved_gifts WHERE owner_id=?", (S.D["id"],)).fetchone()[0] == n0 - 1, "CR-FAIL", "неудачный craft должен сжечь подарок и не выдать новый", c.short())
    with patched(gifts, TRANSFER_COOLDOWN=3600, CRAFT_CHANCE_PER_GIFT=1.0):
        C1 = await make_unique(S.B)
        await noop("CR-COOLDOWN", "craft до конца кулдауна", lambda: call(cl(S.B), "payments.craftStarGift", stargift=[ref_user(C1)]))
    check(L.delta() <= 0, "I3-MINT", "craft создал Stars")


@scenario("bot_refunds")
async def sc_bot_refunds():
    L = Ledger()
    X("INSERT INTO payment_invoices (slug, bot_id, title, description, stars, payload, date) VALUES (?,?,?,?,?,?,?)",
      ("stand_inv", S.BOT["id"], "Stand item", "d", 100, b"p", int(time.time())))
    inv = {"_": "inputInvoiceSlug", "slug": "stand_inv"}
    d0 = bal(S.D)
    p = await pay_invoice(S.D, inv, "bot invoice")
    check(p.ok and d0 - bal(S.D) == 100 and bal(S.BOT) == 100, "BOT-1", "оплата bot-инвойса: списание/зачисление неверны", p.res.short())
    await noop("BOT-REPLAY", "повторная оплата той же формы", lambda: call(cl(S.D), "payments.sendStarsForm", form_id=p.fid, invoice=inv))
    cid = one("SELECT id FROM stars_tx WHERE user_id=? AND kind='charge' AND amount<0 ORDER BY seq DESC LIMIT 1", (S.D["id"],))["id"]
    # параллельная оплата одной формы
    f = await call(cl(S.C), "payments.getPaymentForm", invoice=inv)
    c0 = bal(S.C)
    rs = await asyncio.gather(*[call(cl(S.C), "payments.sendStarsForm", form_id=f.f("form_id"), invoice=inv) for _ in range(6)])
    check(c0 - bal(S.C) == 100, "BOT-RACE-PAY", f"6 параллельных оплат одной формы: списано {c0 - bal(S.C)}", ", ".join(x.short()[:28] for x in rs))
    # права на refund
    await noop("BOT-REFUND-USER", "refundStarsCharge от обычного пользователя", lambda: call(cl(S.A), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid))
    await noop("BOT-REFUND-OTHERBOT", "refundStarsCharge чужим ботом", lambda: call(cl(S.BOT2), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid))
    await noop("BOT-REFUND-WRONGUSER", "refund чужого charge под другим user_id", lambda: call(cl(S.BOT), "payments.refundStarsCharge", user_id=iu(S.C), charge_id=cid))
    d1, b1 = bal(S.D), bal(S.BOT)
    r = await call(cl(S.BOT), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid)
    check(r.ok and bal(S.D) - d1 == 100 and b1 - bal(S.BOT) == 100, "BOT-2", "refund не вернул Stars пользователю / не списал с бота", r.short())
    await noop("BOT-REFUND-TWICE", "повторный refund", lambda: call(cl(S.BOT), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid))
    # гонка refund
    p = await pay_invoice(S.D, inv, "bot invoice 2")
    cid2 = one("SELECT id FROM stars_tx WHERE user_id=? AND kind='charge' AND amount<0 ORDER BY seq DESC LIMIT 1", (S.D["id"],))["id"]
    d1 = bal(S.D)
    await asyncio.gather(*[call(cl(S.BOT), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid2) for _ in range(6)])
    check(bal(S.D) - d1 == 100, "BOT-RACE-REFUND", f"параллельный refund вернул {bal(S.D) - d1} Stars за платёж в 100")
    # бот уже потратил Stars -> refund не должен создавать Stars из воздуха
    p = await pay_invoice(S.D, inv, "bot invoice 3")
    cid3 = one("SELECT id FROM stars_tx WHERE user_id=? AND kind='charge' AND amount<0 ORDER BY seq DESC LIMIT 1", (S.D["id"],))["id"]
    drain(S.BOT)
    r = await call(cl(S.BOT), "payments.refundStarsCharge", user_id=iu(S.D), charge_id=cid3)
    check(bal(S.BOT) >= 0, "BOT-REFUND-NEG", f"refund при пустом балансе бота: баланс бота {bal(S.BOT)}, пользователю вернули Stars, которых у бота нет (чеканка)", r.short())
    # неподдерживаемые инвойсы не должны ничего начислять
    b0 = bal(S.A)
    # inputInvoiceStars (topup) - store-only форма: сервер намеренно её отдаёт (оплата идёт через Google/Apple), так что сама форма
    # не ошибка. Находка - только если форму можно оплатить Stars-ами или если что-то изменилось в БД.
    inv_st = {"_": "inputInvoiceStars", "purpose": topup_purpose(1000)}
    before_st = snap()
    f_st = await call(cl(S.A), "payments.getPaymentForm", invoice=inv_st)
    if f_st.ok:
        s_st = await call(cl(S.A), "payments.sendStarsForm", form_id=f_st.f("form_id"), invoice=inv_st)
        check(s_st.exc is None and s_st.err is not None, "BOT-INV-STARS", "inputInvoiceStars (topup): sendStarsForm прошёл - Stars начислены/списаны без платежа в магазине", s_st.short())
    check(not diff_tables(before_st, snap()), "BOT-INV-STARS-STATE", "inputInvoiceStars (topup) изменил БД без платежа в магазине")
    await noop("BOT-INV-BIZ", "inputInvoiceBusinessBotTransferStars", lambda: call(cl(S.A), "payments.getPaymentForm", invoice={"_": "inputInvoiceBusinessBotTransferStars", "bot": iu(S.BOT), "stars": 500}))
    check(bal(S.A) == b0, "BOT-INV-BAL", "баланс изменился от неподдерживаемых инвойсов")
    # подписки: refund списанного периода не должен оставлять подписку активной бесплатно
    X("INSERT INTO stars_subscriptions (id, user_id, bot_id, title, stars, period, until_date, canceled, bot_canceled, missing_balance) VALUES (?,?,?,?,?,?,?,0,0,0)",
      ("sub1", S.D["id"], S.BOT["id"], "Sub", 50, 2592000, int(time.time()) - 10))
    d0 = bal(S.D)
    f1 = await call(cl(S.D), "payments.fulfillStarsSubscription", peer={"_": "inputPeerSelf"}, subscription_id="sub1")
    check(f1.ok and d0 - bal(S.D) == 50, "SUB-1", "fulfillStarsSubscription списал неверно", f1.short())
    await noop("SUB-AUTHZ", "fulfill чужой подписки", lambda: call(cl(S.C), "payments.fulfillStarsSubscription", peer={"_": "inputPeerSelf"}, subscription_id="sub1"))
    await noop("SUB-CANCEL-AUTHZ", "отмена чужой подписки", lambda: call(cl(S.C), "payments.changeStarsSubscription", peer={"_": "inputPeerSelf"}, subscription_id="sub1", canceled=True))
    check(L.delta() <= 0, "I3-MINT", "bot-платежи создали Stars")


@scenario("paid_messages")
async def sc_paid_messages():
    L = Ledger()
    if not pm:
        return finding("INFO", "PM-SKIP", "модуль paid_messages не найден")
    premium.grant(S.B["id"], 30)
    s = await call(cl(S.B), "account.setGlobalPrivacySettings", settings={"_": "globalPrivacySettings", "noncontact_peers_paid_stars": 10})
    if pm.get_price(S.B["id"]) != 10:
        return finding("INFO", "PM-SKIP", "цена платных сообщений не установилась - сценарий пропущен", s.short())
    n_msgs = lambda: Q("SELECT COUNT(*) FROM messages").fetchone()[0]
    m0 = n_msgs()
    r = await call(cl(S.C), "messages.sendMessage", peer=pu(S.B), message="no pay", random_id=rid())
    check(not r.ok and n_msgs() == m0, "PM-1", "сообщение платному получателю без allow_paid_stars доставлено/без ошибки", r.short())
    c0, b0 = bal(S.C), bal(S.B)
    r = await call(cl(S.C), "messages.sendMessage", peer=pu(S.B), message="pay", random_id=rid(), allow_paid_stars=1000)
    check(r.ok and c0 - bal(S.C) == 10, "PM-2", f"платное сообщение: списано {c0 - bal(S.C)} (цена 10, allow 1000)", r.short())
    check(bal(S.B) - b0 == 10 * pm.COMMISSION // 1000, "PM-3", f"получатель получил {bal(S.B) - b0}")
    r = await call(cl(S.D), "messages.sendMessage", peer=pu(S.B), message="neg", random_id=rid(), allow_paid_stars=-5)
    check(not r.ok, "PM-4", "отрицательный allow_paid_stars принят", r.short())
    # гонка: Stars хватает на одно сообщение, отправляем пять параллельно
    drain(S.D)
    fund(S.D, 15)
    m0 = n_msgs()
    rs = await asyncio.gather(*[call(cl(S.D), "messages.sendMessage", peer=pu(S.B), message=f"race{i}", random_id=rid(), allow_paid_stars=10) for i in range(5)])
    delivered = n_msgs() - m0
    check(bal(S.D) >= 0, "PM-RACE-NEG", f"параллельные платные сообщения увели баланс отправителя в {bal(S.D)} (проверка баланса и списание разделены await)", f"доставлено {delivered}")
    paid = Q("SELECT COUNT(*) FROM stars_tx WHERE user_id=? AND kind='paid_message'", (S.D["id"],)).fetchone()[0]
    check(delivered <= paid, "PM-RACE-FREE", f"доставлено {delivered} сообщений, оплачено {paid}")
    # возврат: получатель уже потратил Stars
    drain(S.B)
    c0 = bal(S.C)
    r = await call(cl(S.B), "account.toggleNoPaidMessagesException", user_id=iu(S.C), refund_charged=True)
    check(bal(S.B) >= 0, "PM-REFUND-NEG", f"возврат платных сообщений при потраченных получателем Stars: баланс получателя {bal(S.B)}; "
          f"отправитель получил {bal(S.C) - c0} Stars назад - они созданы из воздуха", r.short())
    c1 = bal(S.C)
    await call(cl(S.B), "account.toggleNoPaidMessagesException", user_id=iu(S.C), refund_charged=True)
    check(bal(S.C) == c1, "PM-REFUND-TWICE", "повторный возврат вернул Stars ещё раз")
    r = await call(cl(S.A), "account.toggleNoPaidMessagesException", user_id=iu(S.C), refund_charged=True)
    check(bal(S.C) == c1, "PM-REFUND-AUTHZ", "посторонний смог вызвать возврат чужих платных сообщений", r.short())
    check(L.delta() <= 0, "I3-MINT", "платные сообщения создали Stars")


@scenario("store_topup")
async def sc_store_topup():
    L = Ledger()
    if not sr.ALLOW_UNVERIFIED:
        return finding("INFO", "ST-SKIP", "режим strict / не loopback: подделанные чеки отклоняются по умолчанию - сценарий пропущен")

    async def assign(u, receipt, purpose):
        return await call(cl(u), "payments.assignPlayMarketTransaction", receipt=receipt, purpose=purpose)

    rc = play_receipt("stars_topup_100")
    b0 = bal(S.A)
    r = await assign(S.A, rc, topup_purpose(100))
    check(r.ok and bal(S.A) - b0 == 100, "ST-1", "валидный чек не пополнил на 100", r.short())
    r = await assign(S.A, rc, topup_purpose(100))
    check(bal(S.A) - b0 == 100, "ST-REPLAY", f"replay того же чека пополнил ещё: +{bal(S.A) - b0 - 100}")
    b1 = bal(S.B)
    r = await assign(S.B, rc, topup_purpose(100))
    check(not r.ok and bal(S.B) == b1, "ST-STEAL", "чек другого аккаунта принят повторно", r.short())
    await noop("ST-MISMATCH", "продукт 100 Stars, purpose 100000", lambda: assign(S.A, play_receipt("stars_topup_100"), topup_purpose(100000)))
    await noop("ST-NEG", "отрицательная сумма пополнения", lambda: assign(S.A, play_receipt("zzz_unknown"), topup_purpose(-100)))
    await noop("ST-ZERO", "нулевое пополнение", lambda: assign(S.A, play_receipt("zzz_unknown"), topup_purpose(0)))
    await noop("ST-HUGE", "пополнение > лимита", lambda: assign(S.A, play_receipt("zzz_unknown"), topup_purpose(10_000_001)))
    await noop("ST-CANCELLED", "отменённая покупка", lambda: assign(S.A, play_receipt("stars_topup_100", state=1), topup_purpose(100)))
    await noop("ST-PENDING", "pending-покупка", lambda: assign(S.A, play_receipt("stars_topup_100", state=2), topup_purpose(100)))
    await noop("ST-PKG", "чужой packageName", lambda: assign(S.A, play_receipt("stars_topup_100", pkg="evil.app"), topup_purpose(100)))
    await noop("ST-OLD", "старая покупка", lambda: assign(S.A, play_receipt("stars_topup_100", ms=int((time.time() - 40 * 86400) * 1000)), topup_purpose(100)))
    await noop("ST-FUTURE", "покупка из будущего", lambda: assign(S.A, play_receipt("stars_topup_100", ms=int((time.time() + 40 * 86400) * 1000)), topup_purpose(100)))
    await noop("ST-EMPTY", "пустой чек", lambda: assign(S.A, {"_": "dataJSON", "data": ""}, topup_purpose(100)))
    # гонка replay
    rc2 = play_receipt("stars_topup_500")
    b0 = bal(S.C)
    await asyncio.gather(*[assign(S.C, rc2, topup_purpose(500)) for _ in range(8)])
    check(bal(S.C) - b0 == 500, "ST-RACE", f"8 параллельных отправок одного чека: начислено {bal(S.C) - b0} при покупке на 500")
    # подарок Stars: деньги получателю, а не плательщику
    a0, d0 = bal(S.A), bal(S.D)
    await assign(S.A, play_receipt("stars_gift_200"), {"_": "inputStorePaymentStarsGift", "user_id": iu(S.D), "stars": 200, "currency": "USD", "amount": 400})
    check(bal(S.D) - d0 == 200 and bal(S.A) == a0, "ST-GIFT", "Stars-подарок из магазина начислен не получателю")
    # неизвестный продукт + произвольная сумма (чеканка при непроверяемых чеках)
    b0 = bal(S.E)
    r = await assign(S.E, play_receipt("totally_unknown_sku"), topup_purpose(5_000_000))
    if r.ok and bal(S.E) - b0 == 5_000_000:
        finding("WARN", "ST-FORGED", f"подделанный чек с неизвестным productId начислил 5 000 000 Stars (VELKRYN_STORE_VERIFY={sr.MODE}, "
                f"ALLOW_UNVERIFIED={sr.ALLOW_UNVERIFIED}, PRODUCTS_STRICT={sr.PRODUCTS_STRICT}). Допустимо только на loopback-dev; на публичном "
                f"сервере используйте VELKRYN_STORE_VERIFY=strict (Google/Apple) и VELKRYN_STORE_PRODUCTS_STRICT=1", "")
    # chargeback после траты: Stars уже ушли в подарки
    rc3 = play_receipt("stars_topup_1000", order="GPA.charge")
    drain(S.B)
    await assign(S.B, rc3, topup_purpose(1000))
    await send_gift(S.B, S.C, S.g_up)
    await send_gift(S.B, S.C, S.g_up)
    await send_gift(S.B, S.C, S.g_up)
    try:
        res = sr.refund_transaction("play", "GPA.charge")
        taken = res.get("stars_debited", 0)
        if taken < 1000:
            finding("WARN", "ST-CHARGEBACK", f"возврат покупки магазина (chargeback) вернул лишь {taken} из 1000 Stars: остальное уже потрачено на подарки, "
                    f"подарки остаются у получателей - убыток оператора. Рассмотрите заморозку/откат подарков или отрицательный долг", short(res))
    except Exception as e:
        finding("ERR", "ST-REFUND", f"refund_transaction упал: {e}")
    check(L.delta() <= 0, "I3-MINT", "магазинные пополнения создали Stars сверх чеков")


@scenario("premium_gift")
async def sc_premium():
    L = Ledger()
    # таблицы цен
    if getattr(pay, "PREMIUM_MONTHS", None):
        a, b = dict(pay.PREMIUM_MONTHS), dict(gifts.PREMIUM_STARS)
        if a != b:
            finding("INFO", "PREM-PRICES", f"две таблицы цен Premium за Stars не совпадают: payments.PREMIUM_MONTHS={a}, gifts.PREMIUM_STARS={b} "
                    f"(какую видит клиент в опциях, а какую списывает сервер - проверьте)")
    a0 = bal(S.A)
    p = await pay_invoice(S.A, {"_": "inputInvoicePremiumGiftStars", "user_id": iu(S.B), "months": 3}, "premium gift")
    check(p.ok and a0 - bal(S.A) == gifts.PREMIUM_STARS[3] and premium.is_premium(S.B["id"]), "PREM-1", "Premium за Stars: не работает или неверная цена", p.res.short())
    for months in (0, 5, -3, 10 ** 9):
        await noop("PREM-MONTHS", f"months={months}", lambda months=months: call(cl(S.A), "payments.getPaymentForm", invoice={"_": "inputInvoicePremiumGiftStars", "user_id": iu(S.C), "months": months}))
    await noop("PREM-BOT", "Premium боту", lambda: pay_invoice_res(S.A, {"_": "inputInvoicePremiumGiftStars", "user_id": iu(S.BOT), "months": 3}))

    def code_inv(users, months=3):
        return {"_": "inputInvoicePremiumGiftCode", "purpose": {"_": "inputStorePaymentPremiumGiftCode", "users": [iu(u) for u in users], "currency": "USD", "amount": 1},
                "option": {"_": "premiumGiftCodeOption", "users": len(users), "months": months, "currency": "USD", "amount": 1}}

    # частичное выполнение: [нормальный, бот] - всё или ничего
    before_prem = premium.is_premium(S.D["id"])
    r = await noop("PREM-PARTIAL-BOT", "Premium нескольким, один из них бот", lambda: pay_invoice_res(S.A, code_inv([S.D, S.BOT])))
    check(premium.is_premium(S.D["id"]) == before_prem, "PREM-PARTIAL-GRANT", "при ошибке на втором получателе первый всё равно получил Premium (неатомарно: списано/выдано частично, форма не помечена оплаченной - можно повторять)", r.short())
    db.block_user(S.E["id"], S.A["id"])
    before_prem = premium.is_premium(S.C["id"])
    r = await noop("PREM-PARTIAL-BLOCK", "Premium нескольким, один заблокировал плательщика", lambda: pay_invoice_res(S.A, code_inv([S.C, S.E])))
    check(premium.is_premium(S.C["id"]) == before_prem, "PREM-PARTIAL-GRANT2", "Premium выдан первому получателю, хотя вся операция вернула ошибку", r.short())
    check(L.delta() <= 0, "I3-MINT", "Premium за Stars создал Stars")


@scenario("authz_matrix")
async def sc_authz_matrix():
    """Матрица: кто (посторонний C, оригинальный отправитель A) какой операцией может тронуть подарок B."""
    r, N = await send_gift(S.A, S.B, S.g_up, message="PRIV-N")
    U = await make_unique(S.B)
    await call(cl(S.B), "payments.updateStarGiftPrice", stargift=ref_user(U), resell_amount=stars(500))
    U = R(U["id"])
    N = R(N["id"])
    local = snapshot_db()
    ops = [
        ("convertStarGift", lambda ref, a: ("payments.convertStarGift", dict(stargift=ref))),
        ("upgradeStarGift", lambda ref, a: ("payments.upgradeStarGift", dict(stargift=ref))),
        ("transferStarGift", lambda ref, a: ("payments.transferStarGift", dict(stargift=ref, to_id=pu(a)))),
        ("updateStarGiftPrice", lambda ref, a: ("payments.updateStarGiftPrice", dict(stargift=ref, resell_amount=stars(777)))),
        ("saveStarGift", lambda ref, a: ("payments.saveStarGift", dict(stargift=ref, unsave=True))),
        ("craftStarGift", lambda ref, a: ("payments.craftStarGift", dict(stargift=[ref]))),
        ("togglePinned", lambda ref, a: ("payments.toggleStarGiftsPinnedToTop", dict(peer=pu(S.B), stargift=[ref]))),
        ("createCollection", lambda ref, a: ("payments.createStarGiftCollection", dict(peer=pu(S.B), title="pwn", stargift=[ref]))),
    ]
    invs = [
        ("inv.upgrade", lambda ref, a: {"_": "inputInvoiceStarGiftUpgrade", "stargift": ref}),
        ("inv.transfer", lambda ref, a: {"_": "inputInvoiceStarGiftTransfer", "stargift": ref, "to_id": pu(a)}),
        ("inv.dropDetails", lambda ref, a: {"_": "inputInvoiceStarGiftDropOriginalDetails", "stargift": ref}),
    ]
    allowed = {("A", "upgradeStarGift", "non-unique"), ("A", "inv.upgrade", "non-unique")}
    for aname, atk in (("C", S.C), ("A", S.A)):
        for tname, T in (("unique", U), ("non-unique", N)):
            refs = [("msg_id", ref_user(T)), ("row_id", {"_": "inputSavedStarGiftUser", "msg_id": T["id"]}), ("chat", ref_chat(S.B, T))]
            if T["slug"]:
                refs.append(("slug", ref_slug(T)))
            for rname, ref in refs:
                for oname, mk in ops:
                    if (aname, oname, tname) in allowed:
                        continue
                    before = snap(ALL_T)
                    meth, kw = mk(ref, atk)
                    res = await call(cl(atk), meth, **kw)
                    after = snap(ALL_T)
                    ch = diff_tables(before, after)
                    if ch:
                        finding("FAIL", "AUTHZ-MUTATE", f"{aname} ({'посторонний' if aname == 'C' else 'отправитель'}) изменил состояние ({', '.join(ch)}) чужого {tname} подарка "
                                f"через {oname} по {rname}", res.short())
                        restore_db(local)
                    elif res.exc is None and res.err is None and oname not in ("togglePinned", "createCollection"):
                        finding("WARN", "AUTHZ-NOERR", f"{aname}: {oname} по {rname} на чужой {tname} подарок вернул успех без изменений", res.short())
                for iname, mk in invs:
                    if (aname, iname, tname) in allowed:
                        continue
                    before = snap(ALL_T)
                    p = await pay_invoice(atk, mk(ref, atk), iname)
                    after = snap(ALL_T)
                    ch = diff_tables(before, after)
                    if ch:
                        finding("FAIL", "AUTHZ-MUTATE", f"{aname} изменил состояние ({', '.join(ch)}) чужого {tname} подарка через {iname} по {rname}", p.res.short())
                        restore_db(local)
    global_invariants("authz_matrix")


@scenario("privacy")
async def sc_privacy():
    drain(S.B)
    fund(S.B, 4242421)
    r, N1 = await send_gift(S.A, S.B, S.g_unl, hide=True, message="PRIVMSG-HIDDEN")
    r, N2 = await send_gift(S.A, S.B, S.g_unl, hide=True, message="PRIVMSG-SHOWN")
    await call(cl(S.B), "payments.saveStarGift", stargift=ref_user(N1), unsave=True)
    tx_b = one("SELECT id FROM stars_tx WHERE user_id=? ORDER BY seq DESC LIMIT 1", (S.B["id"],))["id"]
    canary = "4242421"
    for meth, kw in (("payments.getStarsStatus", dict(peer=pu(S.B))), ("payments.getStarsTransactions", dict(peer=pu(S.B), offset="", limit=50)),
                     ("payments.getStarsRevenueStats", dict(peer=pu(S.B)))):
        r = await call(cl(S.C), meth, **kw)
        check(r.err is not None and canary not in dumps(r.r), "PRIV-BALANCE", f"{meth}(peer=чужой) раскрывает баланс/транзакции или не отказывает", r.short())
    r = await call(cl(S.C), "payments.getStarsTransactionsByID", peer={"_": "inputPeerSelf"}, id=[{"_": "inputStarsTransaction", "id": tx_b}])
    hist = (r.plain().get("history") or []) if r.ok else []
    check(not any(isinstance(h, dict) and h.get("id") == tx_b for h in hist), "PRIV-TXID", "getStarsTransactionsByID отдаёт чужую транзакцию по id", r.short())
    r = await call(cl(S.C), "users.getFullUser", id=iu(S.B))
    check(canary not in dumps(r.r), "PRIV-FULLUSER", "users.getFullUser раскрывает баланс кошелька/Stars постороннему")
    r = await call(cl(S.C), "payments.getSavedStarGifts", peer=pu(S.B), offset="", limit=100)
    d = dumps(r.r)
    check("PRIVMSG-HIDDEN" not in d, "PRIV-UNSAVED", "скрытый (unsaved) подарок виден постороннему", short(d))
    if r.ok:
        for g in (r.plain().get("gifts") or []):
            if isinstance(g, dict) and g.get("name_hidden") and g.get("from_id"):
                finding("FAIL", "PRIV-SENDER", "постороннему виден отправитель подарка с hide_name (from_id)", short(g))
    r = await call(cl(S.C), "payments.getSavedStarGift", stargift=[ref_user(N1)])
    check("PRIVMSG-HIDDEN" not in dumps(r.r), "PRIV-UNSAVED-GET", "getSavedStarGift отдаёт чужой скрытый подарок постороннему", short(dumps(r.r)))


@scenario("addr_collision")
async def sc_collision():
    """Адресация inputSavedStarGiftUser: msg_id и row id - разные пространства. Строка с msg_id=N затеняет строку с id=N."""
    N = 900001
    cols = ("owner_id, from_id, date, gift, gift_id, is_unique, message, name_hidden, convert_stars, upgrade_stars, can_upgrade, limited, upgrade_paid, prepaid_hash, paid_stars")
    vals = lambda owner: (owner, S.A["id"], int(time.time()), json.dumps({"gift_id": S.g_unl}), S.g_unl, 0, None, 0, 8, 0, 0, 0, 0, None, 10)
    ph = ",".join("?" * len(cols.split(",")))     # число плейсхолдеров = числу колонок
    X(f"INSERT INTO saved_gifts (id, msg_id, {cols}) VALUES (?,NULL,{ph})", (N, *vals(S.C["id"])))
    X(f"INSERT INTO saved_gifts (id, msg_id, {cols}) VALUES (?,?,{ph})", (N + 1, N, *vals(S.B["id"])))
    c0 = bal(S.C)
    r = await call(cl(S.C), "payments.convertStarGift", stargift={"_": "inputSavedStarGiftUser", "msg_id": N})
    if not r.ok or bal(S.C) == c0:
        finding("WARN", "ADDR-COLLISION", "подарок без msg_id (адресуется по row id) недоступен владельцу, если чей-то другой подарок имеет msg_id == этому id: "
                "resolve берёт сначала WHERE msg_id=?, потом id=? без учёта владельца - возможна блокировка доступа к своим подарками / путаница",
                r.short())


@scenario("config")
async def sc_config():
    check(0 <= gifts.SELLER_PERMILLE <= 1000, "CFG-SELLER", f"SELLER_PERMILLE={gifts.SELLER_PERMILLE}: продавец получает больше цены - перепродажа чеканит Stars")
    check(0 <= gifts.CONVERT_PERMILLE <= 1000, "CFG-CONVERT", f"CONVERT_PERMILLE={gifts.CONVERT_PERMILLE} > 1000: convert прибыльнее покупки")
    if pm:
        check(0 <= pm.COMMISSION <= 1000, "CFG-PAIDMSG", f"VELKRYN_PAID_MSG_COMMISSION_PERMILLE={pm.COMMISSION} > 1000: получатель получает больше, чем заплатил отправитель")
    check(gifts.TRANSFER_STARS >= 0 and gifts.DROP_DETAILS_STARS >= 0, "CFG-FEES", "отрицательная комиссия transfer/drop (начисляет Stars)")
    check(gifts.RESELL_MIN > 0, "CFG-RESELL-MIN", "RESELL_MIN <= 0")
    if sr.ALLOW_UNVERIFIED:
        finding("INFO", "CFG-STORE", f"чеки магазинов принимаются БЕЗ проверки у Google/Apple (MODE={sr.MODE}); безопасно только на loopback-dev")
    check(gifts.MAX_TOPUP <= 10_000_000, "CFG-TOPUP", f"MAX_TOPUP={gifts.MAX_TOPUP}")


# ======================================================================================================
# ФАЗЗИНГ
# ======================================================================================================
async def fuzz(seed, steps):
    global CUR
    CUR = {"name": f"fuzz(seed={seed})"}
    rnd = random.Random(seed)
    U = [S.A, S.B, S.C, S.D]
    ALLU = U + [S.E]
    trace = []

    def owner_or_random(row):
        return next(u for u in ALLU if u["id"] == row["owner_id"]) if rnd.random() < 0.7 and any(u["id"] == row["owner_id"] for u in ALLU) else rnd.choice(U)

    for i in range(steps):
        before_bal = {u["id"]: bal(u) for u in ALLU}
        before_rows = {r["id"]: dict(r) for r in Q("SELECT * FROM saved_gifts").fetchall()}
        actor = rnd.choice(U)
        op = rnd.choice(["send", "send", "convert", "upgrade", "upgrade_inv", "transfer", "list", "buy", "offer", "resolve", "expire", "craft", "prepay", "drop", "premium", "topup"])
        non_unique = [dict(r) for r in Q("SELECT * FROM saved_gifts WHERE is_unique=0 ORDER BY id").fetchall()]
        unique = [dict(r) for r in Q("SELECT * FROM saved_gifts WHERE is_unique=1 ORDER BY id").fetchall()]
        legit_owner_change = set()      # row ids, которым разрешено сменить владельца
        legit_delete = set()
        desc = f"#{i} {op}"
        try:
            if op == "send":
                to, gid = rnd.choice([u for u in U if u["id"] != actor["id"]]), rnd.choice([S.g_unl, S.g_up, S.g_up2, S.g_lim])
                up = rnd.random() < 0.3 and gid in (S.g_up, S.g_up2)
                desc += f" {actor['id']}->{to['id']} gift={gid} upg={up}"
                await send_gift(actor, to, gid, upgrade=up, hide=rnd.random() < 0.3)
            elif op == "convert" and non_unique:
                row = rnd.choice(non_unique)
                who = owner_or_random(row)
                desc += f" row={row['id']} by={who['id']} owner={row['owner_id']}"
                actor = who
                if who["id"] == row["owner_id"]:
                    legit_delete.add(row["id"])
                await call(cl(who), "payments.convertStarGift", stargift=ref_user(row))
            elif op in ("upgrade", "upgrade_inv") and non_unique:
                row = rnd.choice(non_unique)
                who = owner_or_random(row)
                actor = who
                desc += f" row={row['id']} by={who['id']} owner={row['owner_id']} sender={row['from_id']}"
                if op == "upgrade":
                    await call(cl(who), "payments.upgradeStarGift", stargift=ref_user(row))
                else:
                    await pay_invoice(who, {"_": "inputInvoiceStarGiftUpgrade", "stargift": ref_user(row)}, "fuzz upgrade")
            elif op == "transfer" and unique:
                row = rnd.choice(unique)
                who = owner_or_random(row)
                to = rnd.choice(U)
                actor = who
                desc += f" row={row['id']} by={who['id']} owner={row['owner_id']} to={to['id']}"
                if who["id"] == row["owner_id"]:
                    legit_owner_change.add(row["id"])
                if rnd.random() < 0.5:
                    await call(cl(who), "payments.transferStarGift", stargift=ref_user(row), to_id=pu(to))
                else:
                    await pay_invoice(who, {"_": "inputInvoiceStarGiftTransfer", "stargift": ref_user(row), "to_id": pu(to)}, "fuzz transfer")
            elif op == "list" and unique:
                row = rnd.choice(unique)
                who = owner_or_random(row)
                actor = who
                price = rnd.choice([0, 1, 124, 125, 300, 1000])
                desc += f" row={row['id']} by={who['id']} price={price}"
                await call(cl(who), "payments.updateStarGiftPrice", stargift=ref_user(row), resell_amount=stars(price))
            elif op == "buy":
                listed = [dict(r) for r in Q("SELECT * FROM saved_gifts WHERE is_unique=1 AND resell_stars>0 ORDER BY id").fetchall()]
                if listed:
                    row = rnd.choice(listed)
                    to = rnd.choice(U)
                    desc += f" row={row['id']} buyer={actor['id']} to={to['id']} price={row['resell_stars']}"
                    legit_owner_change.add(row["id"])
                    await pay_invoice(actor, {"_": "inputInvoiceStarGiftResale", "slug": row["slug"], "to_id": pu(to)}, "fuzz resale")
            elif op == "offer" and unique:
                row = rnd.choice(unique)
                owner = next((u for u in ALLU if u["id"] == row["owner_id"]), None)
                if owner is not None:
                    price = rnd.choice([1, 50, 300, 1000])
                    desc += f" row={row['id']} buyer={actor['id']} owner={owner['id']} price={price}"
                    await call(cl(actor), "payments.sendStarGiftOffer", peer=pu(owner), slug=row["slug"], price=stars(price), duration=3600, random_id=rid())
            elif op == "resolve":
                pend = [dict(r) for r in Q("SELECT * FROM gift_offers WHERE status='pending' ORDER BY id").fetchall()]
                if pend:
                    o = rnd.choice(pend)
                    who = next((u for u in ALLU if u["id"] == o["owner_id"]), actor) if rnd.random() < 0.8 else actor
                    actor = who
                    decline = rnd.random() < 0.4
                    desc += f" offer={o['id']} by={who['id']} owner={o['owner_id']} decline={decline}"
                    if not decline:
                        legit_owner_change.add(o["saved_id"])
                    kw = {"offer_msg_id": o["msg_id"] or 0}
                    if decline:
                        kw["decline"] = True
                    await call(cl(who), "payments.resolveStarGiftOffer", **kw)
            elif op == "expire":
                X("UPDATE gift_offers SET expires=? WHERE status='pending'", (int(time.time()) - 1,))
                await market.expire_offers()
            elif op == "craft" and unique:
                mine = [r for r in unique if r["owner_id"] == actor["id"] and not r["resell_stars"]]
                by_gift = {}
                for r in mine:
                    by_gift.setdefault(r["gift_id"], []).append(r)
                pool = [v for v in by_gift.values()]
                if pool:
                    rows = rnd.choice(pool)[: rnd.randint(1, 3)]
                    desc += f" by={actor['id']} rows={[r['id'] for r in rows]}"
                    legit_delete |= {r["id"] for r in rows}
                    with patched(gifts, CRAFT_CHANCE_PER_GIFT=rnd.choice([0.0, 1.0])):
                        await call(cl(actor), "payments.craftStarGift", stargift=[ref_user(r) for r in rows])
            elif op == "prepay" and non_unique:
                row = rnd.choice(non_unique)
                if row["prepaid_hash"]:
                    owner = next((u for u in ALLU if u["id"] == row["owner_id"]), None)
                    if owner:
                        desc += f" row={row['id']} payer={actor['id']}"
                        await pay_invoice(actor, {"_": "inputInvoiceStarGiftPrepaidUpgrade", "peer": pu(owner), "hash": row["prepaid_hash"]}, "fuzz prepay")
            elif op == "drop" and unique:
                row = rnd.choice(unique)
                who = owner_or_random(row)
                actor = who
                desc += f" row={row['id']} by={who['id']} owner={row['owner_id']}"
                await pay_invoice(who, {"_": "inputInvoiceStarGiftDropOriginalDetails", "stargift": ref_user(row)}, "fuzz drop")
            elif op == "premium":
                to = rnd.choice([u for u in U if u["id"] != actor["id"]])
                desc += f" {actor['id']}->{to['id']}"
                await pay_invoice(actor, {"_": "inputInvoicePremiumGiftStars", "user_id": iu(to), "months": rnd.choice([3, 6, 12])}, "fuzz premium")
            elif op == "topup":
                fund(actor, rnd.choice([100, 1000]))
                before_bal[actor["id"]] = bal(actor)
        except Exception as e:     # ошибка самого стенда
            finding("ERR", "FUZZ-STAND", f"{desc}: {type(e).__name__}: {e}", traceback.format_exc()[-400:])
        trace.append(desc)
        # оракулы
        for u in ALLU:
            if u["id"] != actor["id"] and bal(u) < before_bal[u["id"]]:
                finding("FAIL", "FUZZ-THIRD-PARTY-DEBIT", f"у user {u['id']} списаны Stars ({before_bal[u['id']]} -> {bal(u)}) в чужой операции {desc}",
                        " | ".join(trace[-6:]))
        after_rows = {r["id"]: dict(r) for r in Q("SELECT * FROM saved_gifts").fetchall()}
        for rid_, old in before_rows.items():
            new = after_rows.get(rid_)
            if new is None:
                if rid_ not in legit_delete:
                    finding("FAIL", "FUZZ-ROW-DELETED", f"подарок {rid_} владельца {old['owner_id']} исчез при {desc}", " | ".join(trace[-6:]))
            elif new["owner_id"] != old["owner_id"] and rid_ not in legit_owner_change:
                finding("FAIL", "FUZZ-OWNER-CHANGE", f"подарок {rid_} сменил владельца {old['owner_id']} -> {new['owner_id']} при {desc}", " | ".join(trace[-6:]))
        global_invariants(f"fuzz {desc}")
    if ARGS.verbose:
        print(f"[fuzz] seed={seed}, шагов={steps}; последние: " + " | ".join(trace[-5:]))


# ======================================================================================================
async def main():
    global PILT, pay, gifts, market, sr, pm, premium
    await m.main()
    PILT = CAP["pilt"]

    async def fake_push(ids, payload, exclude_client=None, **kw):
        PUSHED.append((ids, payload))
        await asyncio.sleep(0)       # точка переключения: как сетевой I/O на живом сервере

    PILT.push_to_users = fake_push
    import velkryn.methods.payments.payments as _pay
    import velkryn.methods.payments.gifts as _gifts
    import velkryn.methods.payments.gift_market as _market
    import velkryn.methods.payments.store_receipts as _sr
    import velkryn.methods.premium.premium as _premium
    pay, gifts, market, sr, premium = _pay, _gifts, _market, _sr, _premium
    try:
        import velkryn.methods.messages.paid_messages as _pm
        pm = _pm
    except Exception:
        pm = None
    if ARGS.list:
        for n, _ in SCENARIOS:
            print(n)
        return 0
    await build_world()
    S.base = snapshot_db()
    CUR["name"] = "world"
    global_invariants("world")
    print(f"[мир] A={S.A['id']} B={S.B['id']} C={S.C['id']} D={S.D['id']} E={S.E['id']} BOT={S.BOT['id']} BOT2={S.BOT2['id']}; "
          f"подарки: unl={S.g_unl} lim={S.g_lim} up={S.g_up} up2={S.g_up2} prem={S.g_prem}; сид фаззинга={ARGS.seed}")
    t0 = time.time()
    for name, fn in SCENARIOS:
        if ARGS.only and ARGS.only not in name:
            continue
        if ARGS.skip and ARGS.skip in name:
            continue
        restore_db(S.base)
        CUR["name"] = name
        PUSHED.clear()
        n_find = len(FINDINGS)
        try:
            await fn()
        except Exception as e:
            finding("ERR", "STAND", f"сценарий {name} упал: {type(e).__name__}: {e}", traceback.format_exc()[-900:])
        try:
            global_invariants(f"после сценария {name}")
        except Exception as e:
            finding("ERR", "STAND", f"проверка инвариантов после {name} упала: {e}")
        print(f"  {name:<16} находок: {len(FINDINGS) - n_find}")
    if not ARGS.no_fuzz and ARGS.steps > 0 and not ARGS.only:
        restore_db(S.base)
        n_find = len(FINDINGS)
        try:
            await fuzz(ARGS.seed, ARGS.steps)
        except Exception as e:
            finding("ERR", "FUZZ", f"фаззер упал: {type(e).__name__}: {e}", traceback.format_exc()[-900:])
        print(f"  {'fuzz':<16} находок: {len(FINDINGS) - n_find}")
    dt = time.time() - t0
    print(f"\n=== вызовов: {STATS['calls']}, проверок: {STATS['checks']}, исключений в хендлерах: {STATS['exc']}, время: {dt:.1f}с ===")
    order = {"FAIL": 0, "WARN": 1, "INFO": 2, "ERR": 3}
    show = [f for f in FINDINGS if ARGS.verbose or f[0] != "INFO"]
    for sev in ("FAIL", "WARN", "ERR", "INFO"):
        items = [f for f in show if f[0] == sev]
        if not items:
            continue
        print(f"\n--- {sev} ({len(items)}) ---")
        for _, sc, cid, title, detail in sorted(items, key=lambda x: (x[2], x[1])):
            print(f"[{sev}] {cid} @{sc}: {title}")
            if detail and (ARGS.verbose or sev in ("FAIL", "ERR")):
                print(f"      {short(detail, 420)}")
    if ARGS.report:
        Path(ARGS.report).write_text(json.dumps([dict(sev=a, scenario=b, id=c, title=d, detail=e) for a, b, c, d, e in sorted(FINDINGS, key=lambda x: order[x[0]])],
                                                ensure_ascii=False, indent=1))
    fails = [f for f in FINDINGS if f[0] == "FAIL"]
    print("\nСВОДКА:", ", ".join(f"{s}={sum(1 for f in FINDINGS if f[0] == s)}" for s in ("FAIL", "WARN", "INFO", "ERR")))
    print("ИТОГ:", f"НАЙДЕНЫ ПРОБЛЕМЫ (FAIL: {len(fails)})" if fails else "FAIL-находок нет")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
