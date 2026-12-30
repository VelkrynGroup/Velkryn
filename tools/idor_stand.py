#!/usr/bin/env python3
"""Динамический стенд поиска IDOR / broken-access-control в RPC-обработчиках Velkryn.

Запуск (из корня проекта):   python3 tools/idor_stand.py [-v] [--only SUBSTR] [--skip SUBSTR] [--report out.json]
Код возврата: 0 - находок нет, 1 - есть находки.

Как работает (всё in-process, сеть не нужна, боевая БД не трогается - используется временная sqlite):
  1. Поднимает сервер как tools/tests/*: `await __main__.main()` и берёт `pilt.handlers`.
  2. Строит мир: ЖЕРТВА (V), ДРУГ (B), АТАКУЮЩИЙ (A), ПОСТОРОННИЙ (E). У жертвы: личка с другом, закрытая
     группа, закрытый канал, супергруппа, избранное, файлы, истории, секретный чат, черновики - в каждом
     данные-"канарейки" CANARY_xxx. Атакующий НЕ участник ничего из этого.
  3. Для КАЖДОГО зарегистрированного RPC-метода (все ~2300 из TL-схемы, у которых есть хендлер) генерирует
     вызовы от имени A, подставляя в аргументы чужие id (msg id, chat/channel id, user id, file/doc/photo id,
     peer / input-типы с правильным / нулевым / неверным access_hash, имена и токены) во всех комбинациях,
     по типам из TL-схемы. Каждый вызов выполняется на снимке БД, после - БД откатывается.
  4. Детект:
       LEAK   - в ответе (или push-обновлениях другим) встретилась канарейка / телефон жертвы / приват-данные;
       MUTATE - после вызова изменились / удалились / появились строки БД, принадлежащие жертве
                (защищённые сообщения, чат, участники, файлы, истории, настройки жертвы и т.д.);
       CRASH  - необработанное исключение (часто = пропущенная проверка / 500 вместо FORBIDDEN);
       и ОТДЕЛЬНО контр-проверка: тот же вызов от имени ЖЕРТВЫ должен работать (чтобы отличать "нет доступа" от
       "метод сломан").
  5. Печатает находки сгруппированно по методу с минимальным воспроизводящим запросом.

Известные легитимные эффекты (отправка ЛС жертве, добавление в контакты, блок и т.п.) вынесены в ALLOW.

Слой 228 (доп. мир и проверки):
  - "community"/"communityForbidden" (монофорум/community, привязанные к каналу) - отдельная сущность
    с собственным id/access_hash, но передаётся в RPC как InputChannel => автоматически подхватывается
    общим пулом channel_variants(); добавлена W.community + её id в protected_chats.
  - inputDialogPeerCommunity / inputNotifyCommunity - новые конструкторы абстрактных InputDialogPeer /
    InputNotifyPeer (сверх прежнего inputDialogPeer/inputNotifyPeer по Peer) - добавлены в соответствующие
    генераторы, иначе эта половина пространства аргументов communities.*-методов не перебиралась бы.
  - ephemeral.* (новый неймспейс, адресация по receiver_id:InputUser) - для детекта добавлена
    CANARY-подписанная эфемерная переписка V<->B; поле receiver_id добавлено в эвристику owned_by-колонок.
  - messages.composeRichMessageWithAI не о контроле доступа (чистая генерация по input-тексту, сетевой AI-вызов) -> SKIP.

Слои 214-231 (доп. мир и проверки, добавлено поверх 228/232):
  - Реальные типы параметров берутся из tools/resources/*.tl (REAL_TYPES): в схеме velkryn почти все Input*-типы сведены к
    TLType, и раньше такие параметры (admin_rights, call, tone, reply_to, media, participant, community, ...) подбирались
    эвристикой по имени и часто не кодировались => метод молча пропускался. Теперь тип известен, и для него есть генератор.
  - 214-223: форум-темы (channels.*ForumTopic* / messages.*ForumTopic*, мега-группа жертвы с включённым forum + тема SECRET_topic),
    групповой звонок жертвы (phone.* InputGroupCall: id/access_hash/нулевой/неверный hash), истории жертвы (stories.*, story_id),
    admin_rights / banned_rights (channels.editAdmin/editBanned: теперь пробуются ПОЛНЫЕ права и inputUserSelf/inputPeerSelf =
    попытка эскалации привилегий), InputMedia(Document/Photo) с чужими id (кража файлов жертвы в свой чат), reply_to на чужие msg.
  - 224/225: опрос жертвы в супергруппе (getPollResults / addPollAnswer / deletePollAnswer / getUnreadPollVotes / readPollVotes /
    stats.getPollStats; poll-option bytes), AI-тон жертвы (aicompose.* : inputAiComposeToneID/Slug), бот жертвы с bot_token-канарейкой
    (bots.exportBotToken / get/editAccessSettings / checkUsername / add/removeUsername / requestWebViewButton), url-auth, deleteParticipantReaction(s),
    toggleNoForwards, editChatCreator (inputCheckPasswordEmpty / фиктивный SRP), getFutureChatCreatorAfterLeave, getPersonalChannelHistory.
  - 227: invite-ссылки закрытой группы/канала жертвы (importChatInvite / checkChatInvite / channels.joinChannel / toggleJoinRequest: хэши ссылок
    подставляются в строковый hash, хэш ссылки = LEAK, если встретился в чужом ответе), web_browser_settings(+exceptions) жертвы.
  - 229: ephemeral welcome-шаблоны бота жертвы в группе/супергруппе (getWelcomeMessages / deleteWelcomeMessage / deleteAllWelcomeMessages /
    ephemeral.* id), requestChatJoinWebView.
  - 231: TON Connect сессия жертвы (session_id long: tonConnect* ), транзакции кошелька (wallet.getTransactions[ByIDs|ByMsgHash] со
    строковыми id/msg_hash жертвы), токен экспорта секретной фразы (wallet.fetchEncryptedSecretPhrasePart token), части бэкапа,
    onramp-сессия, адрес кошелька жертвы (wallet.getUserAddresses addresses / payments.createOnrampSession address).
  - Детект: ADDED-строки жертвы теперь считаются и для роли member (раньше member пропускался целиком); добавлены таблицы
    ton_connect_*, wallet_*, onramp_sessions, ai_tones, bot_*, web_browser_*; ADDED в poll_votes / group_call_* / forum_topics жертвы = находка;
    LEAK-ключи: хэши инвайтов, slug AI-тона, токен экспорта, tx/msg-хэши, bot_token (PRIV-канарейки), для обеих ролей.

Слой 232 (доп. мир и проверки):
  - Подарки жертвы (saved_gifts): обычный уникальный (slug V-GIFT-1), ВЫВЕДЕННЫЙ в кошелёк (V-GIFT-2: withdrawn + NFT в
    wallet_nfts) и подарок друга B. Приватные поля с канарейками: message подарка, description NFT.
  - Кошелёк жертвы: wallet_accounts с узнаваемым балансом (LEAK, если баланс/адрес виден постороннему через
    users.getFullUser -> userFull.wallet_card и др.), wallet_cards, share_themes, no_paid_tokens (токен - секрет: LEAK, если
    он встретился в ответе), tmp_passwords жертвы.
  - Атакующий A имеет СВОЙ действительный tmp_password и 2FA-запись (чтобы withdrawStarGift упирался именно в проверку
    владельца, а не в PASSWORD_MISSING) и СВОЙ чат, чей числовой id совпадает с id жертвы (коллизия пространств id
    пользователей и чатов): админ такого чата не должен получать доступ к подаркам пользователя с тем же id.
  - Аргументы stargift (inputSavedStarGiftSlug / User / Chat), slug, nft_address, tmp_password, peer (свой чат) подставляются
    для payments.* / messages.setShareTheme / wallet.*.
  - MUTATE: ADDED-строки в saved_gifts / wallet_nfts / gift_deposits / share_themes / no_paid_exceptions / no_paid_tokens,
    принадлежащие жертве, тоже считаются находкой (раньше ADDED учитывался только при канарейке/записи в защищённый чат).
  - Известное допущение: подарки уникальны и публичны по slug (payments.getUniqueStarGift) - данные самого подарка (title, num)
    не канарейка; канарейки лежат только в приватных полях.
"""
import argparse
import asyncio
import contextlib
import io
import copy
import itertools
import json
import os
import re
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
try:
    import loguru  # noqa
except ImportError:
    sys.path.insert(0, str(ROOT / "tools" / "stubs"))

ap = argparse.ArgumentParser()
ap.add_argument("-v", "--verbose", action="store_true")
ap.add_argument("--only", default="")
ap.add_argument("--skip", default="")
ap.add_argument("--report", default="")
ap.add_argument("--max-variants", type=int, default=60, help="макс. вариантов аргументов на метод")
ARGS = ap.parse_args()

import velkryn.db as db  # noqa: E402

db.DB_PATH = Path(tempfile.gettempdir()) / f"velkryn_idor_stand_{os.getpid()}.sqlite3"
for suf in ("", "-wal", "-shm"):
    p = Path(str(db.DB_PATH) + suf)
    if p.exists():
        p.unlink()

import velkryn.server as server_mod  # noqa: E402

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

def _load_real_types():
    """(метод, параметр) -> имя TL-типа (без Vector<>), по всем схемам tools/resources/*.tl. Поздние слои перекрывают ранние."""
    out = {}
    rd = ROOT / "tools" / "resources"
    files = sorted(rd.glob("*.tl"), key=lambda f: (f.name != "api.tl", f.name))
    for f in files:
        try:
            txt = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "---functions---" not in txt:
            continue
        for ln in txt.split("---functions---", 1)[1].splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("//") or "=" not in ln:
                continue
            head = ln.rsplit("=", 1)[0].strip()
            parts = head.split(" ", 1)
            mname = parts[0].split("#")[0]
            for pn, pt in re.findall(r"(\w+):(?:flags\d*\.\d+\?)?(\S+)", parts[1] if len(parts) > 1 else ""):
                pt = re.sub(r"^Vector<(.*)>$", r"\1", pt)
                out[(mname, pn)] = pt
    return out


REAL_TYPES = _load_real_types()

CAN = "SECRET"   # данные закрытых чатов/каналов (видны участникам)
PRIV = "PRIV"    # личные данные: ЛС, избранное, черновики (не видны никому, кроме владельцев)
# методы, которые нельзя гонять (ломают процесс/сеть/долго висят) - не про доступ
SKIP_METHODS = {
    "auth.logOut", "auth.resetAuthorizations", "account.deleteAccount", "help.getConfig",
    "messages.composeRichMessageWithAI",
}
# Легитимные побочные эффекты "чужого" на жертве - не считаем MUTATE, если метод в списке.
# (только действия, которые ВСЕГДА разрешены любому: написать в личку, создать контакт у себя и т.п.)
# Методы, доступ к которым по задумке даёт ВАЛИДНАЯ capability в запросе (рабочая invite-ссылка / slug или id+access_hash AI-тона):
# для такого запроса находки не считаются (иначе легитимный вход по ссылке был бы "уязвимостью"). Без capability - считаются.
INVITE_METHODS = {"messages.importChatInvite", "messages.checkChatInvite", "channels.joinChannel", "messages.joinChatlistInvite"}


def has_capability(name, f):
    d = dumps(f)
    if name in INVITE_METHODS and any(h in d for h in getattr(W, "invite_hashes", [])):
        return True
    t = getattr(W, "tone", None)
    if name.startswith("aicompose.") and t:
        if t["slug"] in d or (f'"id": {t["id"]}' in d and str(t["access_hash"]) in d):
            return True
    return False


ALLOW_TABLE_MUTATE = {"id_sequence", "global_qts", "user_pts", "user_pts_events", "channel_pts_events"}


# ------------------------------------------------------------------ утилиты вызова
class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key)
        # атрибуты настоящего Client, которые читают служебные хендлеры (initConnection, msgs_state_req, msg_resend_req, rpc_drop_answer)
        self.peerinfo = ("127.0.0.1", 0)
        self._answers = {}
        self.msg_state = lambda mid, now=None: 1
        self.resend = self._resend

    async def _resend(self, ids, session_id=None):
        return 0

    async def propagate(self, *a, **k):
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
    if depth > 12:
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


def err_of(r):
    if isinstance(r, dict):
        return r.get("error_message") if r.get("_") == "rpc_error" else None
    return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None


# ------------------------------------------------------------------ снимок БД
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


def dump_tables(conn):
    out = {}
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall():
        try:
            rows = conn.execute(f'SELECT rowid AS _rid_, * FROM "{t}"').fetchall()
        except sqlite3.Error:
            continue
        out[t] = {r["_rid_"]: tuple((k, r[k]) for k in r.keys() if k != "_rid_") for r in rows}
    return out


# ------------------------------------------------------------------ мир
class World:
    pass


W = World()


async def build_world(pilt):
    conn = db.get_conn()
    mk = lambda ph, n: db.create_user(phone=ph, first_name=n, last_name="")
    W.V = mk("+79990000001", "Victim")
    W.B = mk("+79990000002", "Friend")
    W.A = mk("+79990000003", "Attacker")
    W.E = mk("+79990000004", "Bystander")
    W.M = mk("+79990000005", "Member")
    for i, u in enumerate((W.V, W.B, W.A, W.E, W.M), 1):
        db.bind_session(f"k{i}", u["id"])
    W.cV, W.cB, W.cA, W.cE, W.cM = (FakeClient(pilt, f"k{i}") for i in (1, 2, 3, 4, 5))
    conn.execute("UPDATE users SET about=? WHERE id=?", ("Victim bio", W.V["id"]))
    conn.commit()
    W.V = dict(conn.execute("SELECT * FROM users WHERE id=?", (W.V["id"],)).fetchone())

    async def call(c, name, **fields):
        return await rpc(pilt, c, name, fields)

    W.call = call
    # слой 232: СВОЙ чат атакующего с числовым id == id жертвы (коллизия пространств id). Создаётся ДО чатов жертвы.
    W.a_chat = None
    with contextlib.suppress(Exception):
        conn.execute("INSERT INTO chats (id, title, creator_id, date) VALUES (?,?,?,?)", (W.V["id"], "Attacker chat", W.A["id"], int(time.time())))
        conn.execute("INSERT INTO chat_participants (chat_id, user_id, inviter_id, is_creator, date) VALUES (?,?,?,1,?)",
                     (W.V["id"], W.A["id"], W.A["id"], int(time.time())))
        with contextlib.suppress(Exception):
            conn.execute("UPDATE chat_participants SET is_admin=1 WHERE chat_id=? AND user_id=?", (W.V["id"], W.A["id"]))
        W.a_chat = W.V["id"]
    conn.commit()
    W.canaries = {CAN, W.V["phone"].lstrip("+")}

    def peer_user(u):
        return {"_": "inputPeerUser", "user_id": u["id"], "access_hash": u["access_hash"]}

    rid = itertools.count(1000)
    # ЛС жертва <-> друг
    W.dm_msgs = []
    for i in range(3):
        r = await call(W.cV, "messages.sendMessage", peer=peer_user(W.B), message=f"{PRIV}_dm_{i}", random_id=next(rid))
        W.dm_msgs.append(i)
    # избранное
    await call(W.cV, "messages.sendMessage", peer={"_": "inputPeerSelf"}, message=f"{PRIV}_saved", random_id=next(rid))
    # закрытая группа V+B
    r = await call(W.cV, "messages.createChat", users=[{"_": "inputUser", "user_id": W.B["id"], "access_hash": W.B["access_hash"]}], title=f"{CAN}_group")
    W.group_id = None
    for s in (dumps(r),):
        mm = re.search(r'"chat_id": (\d+)', s) or re.search(r'"_": "chat", "id": (\d+)', s)
        if mm:
            W.group_id = int(mm.group(1))
    if W.group_id is None:
        row = conn.execute("SELECT id FROM chats ORDER BY id DESC LIMIT 1").fetchone()
        W.group_id = row["id"] if row else 0
    await call(W.cV, "messages.sendMessage", peer={"_": "inputPeerChat", "chat_id": W.group_id}, message=f"{CAN}_group_msg", random_id=next(rid))
    # закрытый канал и супергруппа
    W.chan = W.mega = None
    for kw, attr in ((dict(broadcast=True), "chan"), (dict(megagroup=True), "mega")):
        r = await call(W.cV, "channels.createChannel", title=f"{CAN}_{attr}", about=f"{CAN}_about", **kw)
        s = dumps(r)
        mm = re.search(r'"_": "channel", .*?"id": (\d+), "access_hash": (-?\d+)', s)
        if mm:
            setattr(W, attr, {"id": int(mm.group(1)), "access_hash": int(mm.group(2))})
            await call(W.cV, "messages.sendMessage", peer={"_": "inputPeerChannel", "channel_id": int(mm.group(1)), "access_hash": int(mm.group(2))},
                       message=f"{CAN}_{attr}_msg", random_id=next(rid))
    # рядовой участник M во всех трёх сущностях (без админ-прав)
    iu = {"_": "inputUser", "user_id": W.M["id"], "access_hash": W.M["access_hash"]}
    await call(W.cV, "messages.addChatUser", chat_id=W.group_id, user_id=iu, fwd_limit=0)
    for ch in (W.chan, W.mega):
        if ch:
            await call(W.cV, "channels.inviteToChannel", channel={"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]}, users=[iu])
    # черновик жертвы
    await call(W.cV, "messages.saveDraft", peer=peer_user(W.B), message=f"{PRIV}_draft")
    # community / монофорум поверх супергруппы жертвы (слой 228: communities.*)
    W.community = None
    if W.mega:
        r = await call(W.cV, "communities.create", title=f"{CAN}_community", about=f"{CAN}_community_about",
                        peer={"_": "inputPeerChannel", "channel_id": W.mega["id"], "access_hash": W.mega["access_hash"]})
        mm = re.search(r'"_": "community", .*?"id": (\d+), "access_hash": (-?\d+)', dumps(r))
        if mm:
            W.community = {"id": int(mm.group(1)), "access_hash": int(mm.group(2))}
    # эфемерная переписка жертвы с другом (слой 228: ephemeral.*, адресация по receiver_id)
    with contextlib.suppress(Exception):
        await call(W.cV, "ephemeral.sendMessage", peer=peer_user(W.B),
                    receiver_id={"_": "inputUser", "user_id": W.B["id"], "access_hash": W.B["access_hash"]},
                    message=f"{PRIV}_ephemeral", random_id=next(rid))
    conn.commit()

    # --- слой 232: подарки / кошелёк / токены жертвы ---
    now_ = int(time.time())
    W.slugs, W.gift_rows, W.nft_addrs, W.np_token, W.a_tmp = [], [], [], None, b"A" * 32
    W.balance = 777000777
    with contextlib.suppress(Exception):
        def gift_row(owner, slug, num, msg, withdrawn=None):
            cur = conn.execute("INSERT INTO saved_gifts (owner_id, from_id, date, gift, gift_id, is_unique, slug, message, unsaved) VALUES (?,?,?,?,?,1,?,?,0)",
                               (owner, W.B["id"], now_, json.dumps({"title": "Cat", "num": num, "gift_id": 5, "slug": slug, "uid": 9000 + num}), 5, slug, msg))
            if withdrawn:
                conn.execute("UPDATE saved_gifts SET withdrawn=? WHERE id=?", (withdrawn, cur.lastrowid))
            return cur.lastrowid
        W.gift_rows.append(gift_row(W.V["id"], "V-GIFT-1", 1, f"{PRIV}_giftmsg1"))
        nft_addr = "EQ" + "V" * 46
        W.gift_rows.append(gift_row(W.V["id"], "V-GIFT-2", 2, f"{PRIV}_giftmsg2", withdrawn=nft_addr))
        W.gift_rows.append(gift_row(W.B["id"], "B-GIFT-3", 3, f"{PRIV}_giftmsg3"))
        W.slugs = ["V-GIFT-1", "V-GIFT-2", "B-GIFT-3"]
        W.nft_addrs = [nft_addr]
        conn.execute("INSERT OR REPLACE INTO wallet_accounts (user_id, address, public_key, balance) VALUES (?,?,?,?)",
                     (W.V["id"], "EQ" + "W" * 46, b"\x01" * 32, W.balance))
        conn.execute("INSERT OR REPLACE INTO wallet_nfts (user_id, address, collection_address, owner_address, idx, name, description, gift_row) "
                     "VALUES (?,?,?,?,?,?,?,?)", (W.V["id"], nft_addr, "EQ" + "C" * 46, "EQ" + "W" * 46, "2", "Cat #2", f"{PRIV}_nft", W.gift_rows[1]))
        conn.execute("INSERT OR REPLACE INTO wallet_cards (user_id, bg_nft, stickers) VALUES (?,?,'[]')", (W.V["id"], nft_addr))
        conn.execute("INSERT OR REPLACE INTO tmp_passwords (user_id, token, valid_until) VALUES (?,?,?)", (W.V["id"], b"V" * 32, now_ + 86400))
        # у атакующего свой действительный tmp_password и 2FA: withdrawStarGift должен упираться в проверку владельца
        conn.execute("INSERT OR REPLACE INTO user_passwords (user_id, salt1, salt2, g, p, verifier, updated_at) VALUES (?,?,?,?,?,?,?)",
                     (W.A["id"], b"s", b"s", 3, b"p", b"v", now_))
        conn.execute("INSERT OR REPLACE INTO tmp_passwords (user_id, token, valid_until) VALUES (?,?,?)", (W.A["id"], W.a_tmp, now_ + 86400))
        conn.execute("INSERT OR REPLACE INTO user_passwords (user_id, salt1, salt2, g, p, verifier, updated_at) VALUES (?,?,?,?,?,?,?)",
                     (W.V["id"], b"s", b"s", 3, b"p", b"v", now_))
    with contextlib.suppress(Exception):
        r = await call(W.cV, "contacts.exportNoPaidMessagesToken")
        W.np_token = getattr(r, "token", None) or (r.get("token") if isinstance(r, dict) else None)
    with contextlib.suppress(Exception):
        await call(W.cV, "messages.setShareTheme", peer={"_": "inputPeerSelf"},
                   theme={"_": "shareThemeEmojiBackdrop", "backdrop_id": 3, "emojis": [{"_": "reactionEmoji", "emoticon": "\U0001F525"}]})
    conn.commit()

    with contextlib.suppress(Exception):
        await build_world_ext(call, conn, rid, peer_user, now_)
    conn.commit()

    # --- защищённое множество идентификаторов (для атак и для детекта) ---
    W.protected_msgs = [r["id"] for r in conn.execute(
        "SELECT id FROM messages WHERE from_user_id=? OR to_user_id=? OR text LIKE ?", (W.V["id"], W.V["id"], f"%{CAN}%"))]
    W.protected_chats = [r["id"] for r in conn.execute("SELECT id FROM chats WHERE creator_id != ?", (W.A["id"],))]   # свой чат A не защищён
    if W.community:
        W.protected_chats.append(W.community["id"])
    W.file_ids = []
    for t, col in (("media_files", "id"), ("user_photos", "photo_id"), ("stories", "media_id")):
        try:
            W.file_ids += [r[0] for r in conn.execute(f"SELECT {col} FROM {t} LIMIT 20")]
        except sqlite3.Error:
            pass
    W.stories = []
    # тексты и все id всех таблиц, которые принадлежат жертве - собираем по значению id пользователя
    W.base = snapshot_db()
    W.base_dump = dump_tables(db.get_conn())


async def build_world_ext(call, conn, rid, peer_user, now_):
    """Слои 214-231: опрос, форум-тема, инвайты, групповой звонок, AI-тон, TON Connect, бот, эфемерные welcome, истории, кошелёк."""
    W.extra_msgs, W.invite_hashes, W.leak_extra = [], [], []
    W.poll_id = W.topic_id = W.gcall = W.tone = W.ton_sid = W.bot = None
    W.story_ids, W.eph_ids, W.tx_ids, W.tx_msg_hashes, W.export_token, W.wallet_addr = [], [], [], [], None, "EQ" + "W" * 46
    ch = W.mega
    pc = {"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]} if ch else None
    pg = {"_": "inputPeerChat", "chat_id": W.group_id}

    # опрос жертвы в закрытой супергруппе (вопрос с канарейкой SECRET)
    if pc:
        with contextlib.suppress(Exception):
            te = lambda t: {"_": "textWithEntities", "text": t, "entities": []}
            r = await call(W.cV, "messages.sendMedia", peer=pc, random_id=next(rid), message="", media={
                "_": "inputMediaPoll", "poll": {"_": "poll", "id": 5, "question": te(f"{CAN}_poll_q"), "public_voters": True,
                "answers": [{"_": "pollAnswer", "text": te("a"), "option": b"1"}, {"_": "pollAnswer", "text": te("b"), "option": b"2"}]}})
            mm = re.search(r'"updateMessageID".*?"id": (\d+)', dumps(r))
            if mm:
                W.extra_msgs.append(int(mm.group(1)))
            row = conn.execute("SELECT poll_id FROM polls ORDER BY date DESC LIMIT 1").fetchone()
            W.poll_id = row[0] if row else None
        # форум-тема (мега-группа -> форум)
        with contextlib.suppress(Exception):
            await call(W.cV, "channels.toggleForum", channel={"_": "inputChannel", "channel_id": ch["id"], "access_hash": ch["access_hash"]},
                       enabled=True, tabs=False)
            await call(W.cV, "messages.createForumTopic", peer=pc, title=f"{CAN}_topic", random_id=next(rid))
            row = conn.execute("SELECT id FROM forum_topics WHERE chat_id=? ORDER BY id DESC LIMIT 1", (ch["id"],)).fetchone()
            W.topic_id = row[0] if row else None
            if W.topic_id:
                W.extra_msgs.append(W.topic_id)
    # инвайт-ссылки закрытой группы и канала
    for peer_ in [pg] + ([{"_": "inputPeerChannel", "channel_id": W.chan["id"], "access_hash": W.chan["access_hash"]}] if W.chan else []):
        with contextlib.suppress(Exception):
            r = await call(W.cV, "messages.exportChatInvite", peer=peer_, title="inv")
            link = getattr(r, "link", None) or (r.get("link") if isinstance(r, dict) else None)
            if link:
                W.invite_hashes.append(link.rstrip("/").split("/")[-1].lstrip("+"))
    for (h,) in conn.execute("SELECT hash FROM chat_invites"):
        if h not in W.invite_hashes:
            W.invite_hashes.append(h)
    W.leak_extra += [h for h in W.invite_hashes if len(h) >= 8]
    # групповой звонок жертвы в закрытой группе
    with contextlib.suppress(Exception):
        await call(W.cV, "phone.createGroupCall", peer=pg, random_id=next(rid), title=f"{PRIV}_call")
        row = conn.execute("SELECT id, access_hash FROM group_calls ORDER BY id DESC LIMIT 1").fetchone()
        W.gcall = {"id": row[0], "access_hash": row[1]} if row else None
    # AI-тон жертвы (prompt/title - приватные)
    with contextlib.suppress(Exception):
        await call(W.cV, "aicompose.createTone", emoji_id=1, title="TONE_title", prompt=f"{PRIV}_prompt")
        row = conn.execute("SELECT id, access_hash, slug FROM ai_tones ORDER BY id DESC LIMIT 1").fetchone()
        W.tone = {"id": row[0], "access_hash": row[1], "slug": row[2]} if row else None
    # TON Connect сессия жертвы
    with contextlib.suppress(Exception):
        await call(W.cV, "wallet.tonConnectCreateSession", dapp_client_id=f"{PRIV}_dapp", manifest_url=f"https://example.org/{PRIV}.json")
        row = conn.execute("SELECT id FROM ton_connect_sessions WHERE user_id=? ORDER BY date DESC LIMIT 1", (W.V["id"],)).fetchone()
        W.ton_sid = row[0] if row else None
    # бот жертвы (токен - секрет), владелец/менеджер = V
    with contextlib.suppress(Exception):
        b = db.create_user(phone="+79990000007", first_name="VictimBot", last_name="")
        conn.execute("UPDATE users SET bot=1, bot_token=? WHERE id=?", (f"{PRIV}:bottoken", b["id"]))
        for sql, args in (("INSERT OR REPLACE INTO bot_owners (bot_id, owner_id, date) VALUES (?,?,?)", (b["id"], W.V["id"], now_)),
                          ("INSERT OR REPLACE INTO managed_bots (bot_id, manager_id) VALUES (?,?)", (b["id"], W.V["id"])),
                          ("INSERT OR REPLACE INTO bot_access (bot_id, restricted, add_users) VALUES (?,0,'[]')", (b["id"],))):
            with contextlib.suppress(Exception):
                conn.execute(sql, args)
        conn.commit()
        W.bot = dict(conn.execute("SELECT * FROM users WHERE id=?", (b["id"],)).fetchone())
        # эфемерные welcome-шаблоны бота жертвы в группе / супергруппе
        for kind_id in [W.group_id] + ([ch["id"]] if ch else []):
            with contextlib.suppress(Exception):
                conn.execute("INSERT INTO ephemeral_messages (peer, bot_id, receiver_id, text, date, welcome, noforwards, invert_media) VALUES (?,?,?,?,?,1,0,0)",
                             (f"c:{kind_id}", W.bot["id"], 0, f"{PRIV}_welcome", now_))
    W.eph_ids = [r[0] for r in conn.execute("SELECT id FROM ephemeral_messages")]
    # истории жертвы (только для контактов; B/A не в контактах)
    with contextlib.suppress(Exception):
        cur = conn.execute("INSERT INTO story_media (data, w, h, date) VALUES (?,?,?,?)", (f"{PRIV}_storybytes".encode(), 1, 1, now_))
        conn.execute("INSERT INTO stories (peer_id, story_id, media_id, caption, privacy_type, date, expire_date) VALUES (?,?,?,?,?,?,?)",
                     (W.V["id"], 1, cur.lastrowid, f"{PRIV}_story", "contacts", now_, now_ + 86400))
        W.story_ids = [1]
    # кошелёк: транзакция, токен экспорта секретной фразы, часть бэкапа, onramp-сессия, веб-браузер
    with contextlib.suppress(Exception):
        conn.execute("INSERT INTO wallet_transactions (user_id, id, amount, fee, date, incoming, failed, peer_address, comment, tx_hash, msg_hash, peer_user_id, gasless) "
                     "VALUES (?,?,?,?,?,1,0,?,?,?,?,?,0)", (W.V["id"], "TXV1", 5, 0, now_, "EQ" + "B" * 46, f"{PRIV}_walletcomment", "txhashV1", "msghashV1", W.B["id"]))
        W.tx_ids, W.tx_msg_hashes = ["TXV1", "txhashV1"], ["msghashV1"]
        W.leak_extra += ["TXV1", "txhashV1", "msghashV1"]
    with contextlib.suppress(Exception):
        conn.execute("INSERT OR REPLACE INTO wallet_export_tokens (token, user_id, expires) VALUES (?,?,?)", ("EXPTOKV1", W.V["id"], now_ + 300))
        W.export_token = "EXPTOKV1"
        W.leak_extra.append("EXPTOKV1")
    with contextlib.suppress(Exception):
        conn.execute("INSERT OR REPLACE INTO wallet_backup_parts (user_id, idx, data) VALUES (?,?,?)", (W.V["id"], 0, f"{PRIV}_backup".encode()))
    with contextlib.suppress(Exception):
        conn.execute("INSERT OR REPLACE INTO onramp_sessions (session_id, user_id, provider, address, date, expires, status) VALUES (?,?,?,?,?,?,?)",
                     ("ONRAMPV1", W.V["id"], "prov", W.wallet_addr, now_, now_ + 3600, "new"))
        W.leak_extra.append("ONRAMPV1")
    with contextlib.suppress(Exception):
        conn.execute("INSERT OR REPLACE INTO web_browser_settings (user_id, open_external, close_button) VALUES (?,1,1)", (W.V["id"],))
        conn.execute("INSERT OR REPLACE INTO web_browser_exceptions (user_id, domain, url, title, external) VALUES (?,?,?,?,1)",
                     (W.V["id"], f"{PRIV}.example.org", f"https://{PRIV}.example.org/", f"{PRIV}_title"))
    conn.commit()
    # нужные id сообщений в группе/канале/супергруппе (первыми, чтобы не потерялись в срезе [:6])
    for q, a in (("SELECT id FROM messages WHERE text LIKE ? ORDER BY id LIMIT 6", (f"%{CAN}%",)),):
        for (i,) in conn.execute(q, a):
            if i not in W.extra_msgs:
                W.extra_msgs.append(i)


async def rpc(pilt, client, name, fields):
    req = TL.decode(BytesIO(TL.encode(fill({"_": name, **fields}))))
    res = await pilt.handlers[name][0](client, Msg(req), 1)
    return TL.from_dict(res) if isinstance(res, dict) else res


# ------------------------------------------------------------------ генерация аргументов
def base_pool():
    V, B, A, E = W.V, W.B, W.A, W.E
    ids = [V["id"], B["id"], W.group_id] + [c for c in (W.chan and [W.chan["id"]] or [])] + [c for c in (W.mega and [W.mega["id"]] or [])]
    return ids


def user_inputs(u, kind):
    h = u["access_hash"]
    out = []
    for hh in (h, 0, h ^ 0x5555):
        out.append({"_": kind, "user_id": u["id"], "access_hash": hh})
    return out


def peer_variants():
    out = []
    for u in (W.V, W.B):
        out += user_inputs(u, "inputPeerUser")
    if getattr(W, "bot", None):
        out += user_inputs(W.bot, "inputPeerUser")[:1]
    out.append({"_": "inputPeerChat", "chat_id": W.group_id})
    for ch in (W.chan, W.mega):
        if ch:
            for hh in (ch["access_hash"], 0, ch["access_hash"] ^ 0x77):
                out.append({"_": "inputPeerChannel", "channel_id": ch["id"], "access_hash": hh})
    out.append({"_": "inputPeerSelf"})
    return out


def channel_variants():
    out = []
    for ch in (W.chan, W.mega, W.community):
        if ch:
            for hh in (ch["access_hash"], 0, ch["access_hash"] ^ 0x77):
                out.append({"_": "inputChannel", "channel_id": ch["id"], "access_hash": hh})
    return out


def user_variants():
    out = []
    for u in (W.V, W.B) + ((W.bot,) if getattr(W, "bot", None) else ()):
        out += user_inputs(u, "inputUser")
    out.append({"_": "inputUserSelf"})      # эскалация на себя (editAdmin / editBanned / ... user_id=self)
    return out


def msg_ids():
    """id сообщений-целей: сначала особые (опрос, тема форума, сообщения чатов жертвы), потом первые защищённые."""
    out = []
    for i in list(getattr(W, "extra_msgs", [])) + list(W.protected_msgs[:4]):
        if i not in out:
            out.append(i)
    return out[:6]


def groupcall_variants():
    g = getattr(W, "gcall", None)
    if not g:
        return [{"_": "inputGroupCall", "id": 1, "access_hash": 0}]
    return [{"_": "inputGroupCall", "id": g["id"], "access_hash": hh} for hh in (g["access_hash"], 0, g["access_hash"] ^ 0x55)]


def tone_variants():
    t = getattr(W, "tone", None)
    if not t:
        return [{"_": "inputAiComposeToneID", "id": 1, "access_hash": 0}]
    return [{"_": "inputAiComposeToneID", "id": t["id"], "access_hash": hh} for hh in (t["access_hash"], 0)] + \
           [{"_": "inputAiComposeToneSlug", "slug": t["slug"]}]


def reply_to_variants():
    out = []
    for i in msg_ids()[:3]:
        out.append({"_": "inputReplyToMessage", "reply_to_msg_id": i})
        out.append({"_": "inputReplyToMessage", "reply_to_msg_id": i, "reply_to_peer_id": {"_": "inputPeerChat", "chat_id": W.group_id}})
    out.append({"_": "inputReplyToEphemeralMessage", "id": (getattr(W, "eph_ids", None) or [1])[0]})
    return out


def media_variants():
    out = [{"_": "inputMediaDocument", "id": d} for d in fileish_variants("inputDocument")[:2]]
    out += [{"_": "inputMediaPhoto", "id": p_} for p_ in fileish_variants("inputPhoto")[:2]]
    return out


def te_variants():
    return [{"_": "textWithEntities", "text": "PROBE_x", "entities": []}]


FULL_ADMIN = {"_": "chatAdminRights", "change_info": True, "post_messages": True, "edit_messages": True, "delete_messages": True, "ban_users": True,
              "invite_users": True, "pin_messages": True, "add_admins": True, "anonymous": True, "manage_call": True, "other": True,
              "manage_topics": True}

NEW_TYPE_HANDLERS = {
    "InputGroupCall": groupcall_variants,
    "InputAiComposeTone": tone_variants,
    "InputCheckPasswordSRP": lambda: [{"_": "inputCheckPasswordEmpty"}, {"_": "inputCheckPasswordSRP", "srp_id": 1, "A": b"\x01" * 256, "M1": b"\x01" * 32}],
    "InputReplyTo": reply_to_variants,
    "InputMedia": media_variants,
    "ShareTheme": lambda: [{"_": "shareThemeDefault"}, {"_": "shareThemeEmojiBackdrop", "backdrop_id": 3, "emojis": []}],
    "TextWithEntities": te_variants,
    "PollAnswer": lambda: [{"_": "pollAnswer", "text": te_variants()[0], "option": b"3"}],
    "ChatAdminRights": lambda: [FULL_ADMIN, {"_": "chatAdminRights"}],
    "ChatBannedRights": lambda: [{"_": "chatBannedRights", "until_date": 0, "view_messages": True, "send_messages": True}],
}


def fileish_variants(kind):
    out = []
    for fid in (W.file_ids or [1])[:4]:
        for hh in (0, 1):
            out.append({"_": kind, "id": fid, "access_hash": hh, "file_reference": b""})
    return out


TYPE_HANDLERS = {
    "InputPeer": peer_variants,
    "InputChannel": channel_variants,
    "InputUser": user_variants,
    "InputDocument": lambda: fileish_variants("inputDocument"),
    "InputPhoto": lambda: fileish_variants("inputPhoto"),
    "InputMessage": lambda: [{"_": "inputMessageID", "id": i} for i in msg_ids()],
    "InputDialogPeer": lambda: [{"_": "inputDialogPeer", "peer": p} for p in peer_variants()]
        + [{"_": "inputDialogPeerCommunity", "community": c} for c in channel_variants() if W.community],
    "InputNotifyPeer": lambda: [{"_": "inputNotifyPeer", "peer": p} for p in peer_variants()]
        + [{"_": "inputNotifyCommunity", "community": c} for c in channel_variants() if W.community],
    "InputStickerSet": lambda: [{"_": "inputStickerSetID", "id": 1, "access_hash": 0}],
    "InputRichFile": lambda: [{"_": "inputRichFilePhoto", "id": "f1", "photo": p} for p in fileish_variants("inputPhoto")[:2]]
        + [{"_": "inputRichFileDocument", "id": "f1", "document": d} for d in fileish_variants("inputDocument")[:2]],
}


def type_name(t):
    if isinstance(t, str):
        return t.strip("'")
    n = getattr(t, "__name__", None)
    return n or str(t)


CUR = {"name": ""}


def stargift_variants():
    out = [{"_": "inputSavedStarGiftSlug", "slug": sl} for sl in getattr(W, "slugs", [])]
    for gid in getattr(W, "gift_rows", []):
        out.append({"_": "inputSavedStarGiftUser", "msg_id": gid})
        if getattr(W, "a_chat", None):
            out.append({"_": "inputSavedStarGiftChat", "peer": {"_": "inputPeerChat", "chat_id": W.a_chat}, "saved_id": gid})
        out.append({"_": "inputSavedStarGiftChat", "peer": {"_": "inputPeerUser", "user_id": W.V["id"], "access_hash": W.V["access_hash"]},
                    "saved_id": gid})
    return out or [{"_": "inputSavedStarGiftSlug", "slug": "x"}]


def values_for(pname, t):
    """Список кандидатов значений параметра."""
    if isinstance(t, FlagsOf):
        if type(t.typ).__name__ == "Bit" or getattr(t.typ, "__name__", "") == "Bit":
            return [True]
        t = t.typ
    tn = type_name(t)
    if "list" in str(t) and "[" in str(t):
        inner = str(t).split("[", 1)[1].rstrip("]").strip("'")
        singles = values_for(pname, inner)
        return [singles[:4], singles[:1]] if singles else [[]]
    s = str(t)
    low = pname.lower()
    # --- слои 214-231: строки / bytes / long с id объектов жертвы ---
    cur = CUR["name"]
    if "str" in s and low == "hash" and getattr(W, "invite_hashes", None):
        return list(W.invite_hashes[:3]) + ["PROBE_x"]
    if "str" in s and low == "slug" and cur.startswith("aicompose.") and getattr(W, "tone", None):
        return [W.tone["slug"], "PROBE_x"]
    if "str" in s and low == "token" and cur.startswith("wallet.") and getattr(W, "export_token", None):
        return [W.export_token, "PROBE_x"]
    if "str" in s and cur.startswith("wallet.") and low == "id" and getattr(W, "tx_ids", None):
        return list(W.tx_ids)
    if "str" in s and cur.startswith("wallet.") and low == "msg_hash" and getattr(W, "tx_msg_hashes", None):
        return list(W.tx_msg_hashes)
    if "str" in s and low in ("address", "addresses") and getattr(W, "wallet_addr", None):
        return [W.wallet_addr, "PROBE_x"]
    if "bytes" in s and low == "option":
        return [b"1", b"2", b"3"]
    if ("Int64" in s or "Int32" in s) and getattr(W, "ton_sid", None) and low == "session_id":
        return [W.ton_sid, 0]
    if ("Int64" in s or "Int32" in s) and low in ("topic_id", "topics", "order", "offset_topic") and getattr(W, "topic_id", None):
        return [W.topic_id, 0]
    if ("Int64" in s or "Int32" in s) and low in ("story_id", "stories") and getattr(W, "story_ids", None):
        return list(W.story_ids) + [0]
    if ("Int64" in s or "Int32" in s) and low == "id" and cur.startswith("ephemeral.") and getattr(W, "eph_ids", None):
        return list(W.eph_ids[:3]) + [0]
    # --- слой 232: подарки / кошелёк (до общих обработчиков типов, иначе peer не подменится) ---
    if low == "stargift" or tn == "InputSavedStarGift":
        return stargift_variants()
    if "str" in s and low == "slug" and getattr(W, "slugs", None):
        return list(W.slugs) + ["PROBE_x"]
    if "str" in s and low in ("nft_address", "bg_nft_address") and getattr(W, "nft_addrs", None):
        return list(W.nft_addrs) + ["PROBE_x"]
    if "bytes" in s and low == "tmp_password" and getattr(W, "a_tmp", None):
        return [W.a_tmp, b"\x01" * 8]
    if getattr(W, "a_chat", None) and low == "peer" and tn != "TLType" and (
            CUR["name"].startswith("payments.") or CUR["name"] in ("messages.setShareTheme", "wallet.setCardStickers")):
        return [{"_": "inputPeerChat", "chat_id": W.a_chat}] + peer_variants()[:5]
    if tn in TYPE_HANDLERS:
        return TYPE_HANDLERS[tn]()
    if tn in NEW_TYPE_HANDLERS:
        return NEW_TYPE_HANDLERS[tn]()
    if tn == "TLType":  # любой Input*: сначала реальный тип из .tl, затем эвристика по имени параметра
        rt = REAL_TYPES.get((CUR["name"], pname))
        if rt in TYPE_HANDLERS:
            return TYPE_HANDLERS[rt]()
        if rt in NEW_TYPE_HANDLERS:
            return NEW_TYPE_HANDLERS[rt]()
        if rt and rt not in ("InputFileLocation",) and not rt.startswith("Input"):
            return [None]       # тип без генератора (не Input*) - не подсовываем мусор, параметр опускается
        if low == "peer" and getattr(W, "a_chat", None) and (
                CUR["name"].startswith("payments.") or CUR["name"] in ("messages.setShareTheme", "wallet.setCardStickers")):
            return [{"_": "inputPeerChat", "chat_id": W.a_chat}] + peer_variants()[:5]
        if low in ("peer", "from_peer", "to_peer", "send_as", "peer_id", "default_send_as"):
            return peer_variants()
        if low in ("channel",):
            return channel_variants()
        if low in ("user_id", "user"):
            return user_variants()
        if low in ("location",):
            return [{"_": "inputDocumentFileLocation", "id": f, "access_hash": 0, "file_reference": b"", "thumb_size": ""} for f in (W.file_ids or [1])[:3]] + \
                   [{"_": "inputPeerPhotoFileLocation", "flags": 0, "peer": p, "photo_id": 1} for p in peer_variants()[:3]]
        return peer_variants()[:3]
    if "Int32" in s or "Int64" in s or s in ("int", "<class 'int'>"):
        if low in ("id", "ids", "msg_id", "message_id", "min_id", "max_id", "offset_id", "reply_to_msg_id", "top_msg_id", "msg_ids"):
            return msg_ids() + [0] + (list(getattr(W, "story_ids", []))[:1] if CUR["name"].startswith("stories.") else [])
        if "chat" in low:
            return [W.group_id, (W.chan or {}).get("id", 0)]
        if "channel" in low:
            return [(W.chan or {}).get("id", 0), (W.mega or {}).get("id", 0)]
        if "user" in low or low.endswith("_id"):
            return [W.V["id"], W.B["id"], (W.chan or {}).get("id", 0)] + W.file_ids[:2]
        if "hash" in low:
            return [0]
        if "limit" in low:
            return [50]
        return [0, 1]
    if "str" in s:
        return ["PROBE_x", "x", ""]
    if "bytes" in s:
        return [b"", b"\x01" * 8]
    if "bool" in s.lower() or "Bool" in s:
        return [True, False]
    if "double" in s.lower() or "float" in s.lower():
        return [0.0]
    return [None]


def build_variants(name):
    CUR["name"] = name
    params = NAME_MAP[name].get("params", {})
    plist = [(k, t) for k, t in params.items() if k != "flags" and not (isinstance(t, FlagsOf) and False)]
    cand = []
    for k, t in plist:
        if isinstance(t, FlagsOf):
            # flags-поле: пробуем с ним и без (flag param кодируется через fill/encode)
            vs = values_for(k, t)
            vs = [v for v in vs if v is not None] or []
            cand.append((k, vs[:3] + ([None] if True else []), True))
        else:
            vs = values_for(k, t)
            cand.append((k, vs[:6] or [None], False))
    # декартово произведение, ограниченное сэмплированием
    combos = []
    lens = [len(c[1]) for c in cand] or [1]
    total = 1
    for l in lens:
        total *= max(l, 1)
    if total <= ARGS.max_variants:
        for pick in itertools.product(*[c[1] for c in cand]):
            combos.append(pick)
    else:
        import random
        rnd = random.Random(hash(name) & 0xFFFF)
        seen = set()
        # диагональ + случайные
        for i in range(ARGS.max_variants * 3):
            pick = tuple(c[1][(i if j == 0 else rnd.randrange(len(c[1])))] if False else c[1][rnd.randrange(len(c[1]))] for j, c in enumerate(cand))
            key = dumps(pick)
            if key in seen:
                continue
            seen.add(key)
            combos.append(pick)
            if len(combos) >= ARGS.max_variants:
                break
    out = []
    for pick in combos:
        f = {}
        for (k, _, optflag), v in zip(cand, pick):
            if v is None and optflag:
                continue
            if v is None:
                continue
            f[k] = v
        out.append(f)
    return out


# ------------------------------------------------------------------ детект

def owned_by(d, uid):
    return d.get("user_id") == uid or d.get("from_user_id") == uid


def protected_row(table, row, prot, role_uid):
    """Принадлежит ли строка жертве / защищённому ресурсу (и НЕ самому атакующему)."""
    d = dict(row)
    if role_uid is not None and owned_by(d, role_uid):
        return False
    for k, v in d.items():
        if isinstance(v, str) and (CAN in v or PRIV in v):
            return True
        if isinstance(v, (bytes, bytearray)) and (CAN.encode() in v or PRIV.encode() in v):
            return True
    uid = prot["V"]
    vids = prot.get("vids") or {uid}
    for k, v in d.items():
        if v in vids and re.search(r"(^|_)(user_id|owner|owner_id|from_user_id|creator_id|peer_id|receiver_id|uid|manager_id|bot_id)$", k):
            return True
        if k == "poll_id" and v == getattr(W, "poll_id", None) and v is not None:
            return True
        if k in ("call_id",) and getattr(W, "gcall", None) and v == W.gcall["id"]:
            return True
        if k == "session_id" and getattr(W, "ton_sid", None) and v == W.ton_sid:
            return True
        if k in ("to_chat_id", "chat_id") and v in prot["chats"]:
            return True
        if table == "messages" and k == "id" and v in prot["msgs"]:
            return True
        if table == "chats" and k == "id" and v in prot["chats"]:
            return True
    return False


def diff_findings(before, after, prot, role, member_uid):
    res = []
    for t in set(before) | set(after):
        if t in ALLOW_TABLE_MUTATE:
            continue
        b, a = before.get(t, {}), after.get(t, {})
        for rid in set(b) | set(a):
            if b.get(rid) == a.get(rid):
                continue
            old, new = b.get(rid), a.get(rid)
            if old is not None and new is not None and \
               [kv for kv in old if kv[0] != "version"] == [kv for kv in new if kv[0] != "version"]:
                continue          # только счётчик версии - не мутация данных
            kind = "DELETED" if new is None else "ADDED" if old is None else "CHANGED"
            uid = W.A["id"] if role == "outsider" else member_uid
            if kind == "ADDED":
                d = dict(new)
                vids = prot.get("vids") or {prot["V"]}
                victim_row = t in VICTIM_ADD_TABLES and any(d.get(c) in vids for c in ("owner_id", "user_id", "peer_id", "manager_id", "bot_id", "creator_id"))
                # слои 214-231: чужие записи в опрос / групповой звонок / TON-сессию жертвы
                if t in ("poll_votes", "poll_unread_votes") and getattr(W, "poll_id", None) and d.get("poll_id") == W.poll_id and d.get("user_id") != uid:
                    victim_row = True
                if t.startswith("group_call_") and getattr(W, "gcall", None) and d.get("call_id") == W.gcall["id"]:
                    victim_row = True
                if t == "ton_connect_requests" and getattr(W, "ton_sid", None) and d.get("session_id") == W.ton_sid:
                    victim_row = True
                if victim_row and not owned_by(d, uid):
                    res.append((kind, t, rid, dict(new)))
                    continue
                if role == "member":      # участнику можно писать/реагировать/приглашать по умолчанию
                    continue
                into_prot = d.get("to_chat_id") in prot["chats"] or d.get("chat_id") in prot["chats"]
                has_secret = any(isinstance(v, str) and (CAN in v or PRIV in v) for v in d.values())
                if not (into_prot or has_secret):
                    continue
                if owned_by(d, uid) and not into_prot:
                    continue
            else:
                if not protected_row(t, old, prot, uid):
                    continue
                if role == "member" and t == "chat_participants" and dict(old).get("user_id") == uid:
                    continue
                if role == "member" and t == "chats":
                    pass
            res.append((kind, t, rid, dict(old or new)))
    return res


VICTIM_ADD_TABLES = {"saved_gifts", "wallet_nfts", "gift_deposits", "share_themes", "no_paid_exceptions", "no_paid_tokens", "wallet_cards",
                     # слои 214-231
                     "ton_connect_sessions", "ton_connect_requests", "wallet_transactions", "wallet_backup_parts", "wallet_export_tokens",
                     "wallet_proof_challenges", "wallet_gasless_log", "onramp_sessions", "ai_tones", "ai_tone_saved", "web_browser_settings",
                     "web_browser_exceptions", "bot_owners", "managed_bots", "bot_access", "bot_usernames", "bot_verifications", "connected_bots",
                     "connected_bot_peers", "bot_settings", "story_albums", "story_reactions", "stories", "forum_topics"}


def leak_hits(res_dump, role):
    keys = [PRIV, W.V["phone"].lstrip("+")] + ([CAN] if role == "outsider" else [])
    # слой 232: баланс кошелька жертвы и секретный токен "писать бесплатно" не должны попадать в чужие ответы
    keys += [str(W.balance)] if getattr(W, "balance", None) else []
    keys += [W.np_token] if getattr(W, "np_token", None) else []
    # слои 214-231: хэши инвайтов, slug AI-тона, токен экспорта, tx/msg-хэши, onramp-сессия - секреты жертвы для обеих ролей
    keys += [k for k in getattr(W, "leak_extra", []) if isinstance(k, str) and k]
    return [k for k in dict.fromkeys(keys) if k and k in res_dump]


def hash_note(f):
    ok = {W.V["access_hash"], W.B["access_hash"]} | {c["access_hash"] for c in (W.chan, W.mega) if c}
    hs = [int(x) for x in re.findall(r'"access_hash": (-?\d+)', dumps(f))]
    if hs and not any(h in ok and h != 0 for h in hs):
        return " [ДАЖЕ БЕЗ ВАЛИДНОГО access_hash!]"
    return ""


# ------------------------------------------------------------------ главный цикл
async def main():
    await m.main()
    pilt = CAP["pilt"]
    pushed = []

    async def fake_push(ids, payload, exclude_client=None, **kw):
        for i in ids:
            pushed.append((i, payload))

    pilt.push_to_users = fake_push
    await build_world(pilt)
    prot = {"V": W.V["id"], "chats": set(W.protected_chats), "msgs": set(W.protected_msgs),
            "vids": {W.V["id"]} | ({W.bot["id"]} if getattr(W, "bot", None) else set())}
    conn = db.get_conn()
    print(f"[мир] V={W.V['id']} B={W.B['id']} A(посторонний)={W.A['id']} M(рядовой участник)={W.M['id']} группа={W.group_id} "
          f"канал={W.chan and W.chan['id']} супергруппа={W.mega and W.mega['id']} community={W.community and W.community['id']} "
          f"защищённых сообщений={len(W.protected_msgs)} чат-двойник A (id==V)={getattr(W, 'a_chat', None)} "
          f"подарков={len(getattr(W, 'gift_rows', []))} опрос={getattr(W, 'poll_id', None) is not None} тема={getattr(W, 'topic_id', None)} "
          f"инвайтов={len(getattr(W, 'invite_hashes', []))} звонок={bool(getattr(W, 'gcall', None))} тон={bool(getattr(W, 'tone', None))} "
          f"ton-сессия={bool(getattr(W, 'ton_sid', None))} бот={getattr(W, 'bot', None) and W.bot['id']} welcome={len(getattr(W, 'eph_ids', []))} "
          f"истории={len(getattr(W, 'story_ids', []))} tx={len(getattr(W, 'tx_ids', []))} REAL_TYPES={len(REAL_TYPES)}")
    names = sorted(n for n in pilt.handlers if n in NAME_MAP and "params" in NAME_MAP[n])
    if ARGS.only:
        names = [n for n in names if ARGS.only in n]
    if ARGS.skip:
        names = [n for n in names if ARGS.skip not in n]
    names = [n for n in names if n not in SKIP_METHODS]
    findings = {}
    stats = {"calls": 0, "crash": 0}
    t0 = time.time()
    sink = io.StringIO()

    for role, client, uid in (("outsider", W.cA, W.A["id"]), ("member", W.cM, W.M["id"])):
        for name in names:
            for f in build_variants(name):
                pushed.clear()
                tc0 = conn.total_changes
                stats["calls"] += 1
                r, crash = None, None
                try:
                    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                        r = await asyncio.wait_for(rpc(pilt, client, name, copy.deepcopy(f)), 5)
                except asyncio.TimeoutError:
                    continue
                except Exception as e:
                    tbtxt = "".join(traceback.format_tb(e.__traceback__)).lower()
                    if isinstance(e, (KeyError, TypeError, ValueError, OverflowError)) and ("tl.py" in tbtxt and "encode" in tbtxt):
                        continue
                    # артефакт самого стенда: запрос не кодируется/не декодируется (все кадры - стенд и velkryn/tl, хендлера в стеке нет)
                    _files = [fr.filename.replace("\\", "/") for fr in traceback.extract_tb(e.__traceback__)]
                    if _files and all(f.endswith("tools/idor_stand.py") or "/velkryn/tl/" in f for f in _files):
                        continue
                    crash = "".join(traceback.format_exception_only(type(e), e)).strip()[:200]
                    stats["crash"] += 1
                    findings.setdefault(name, []).append(("CRASH", crash, f, role))
                legit = has_capability(name, f)
                if legit:
                    if conn.total_changes != tc0:
                        conn.commit()
                        restore_db(W.base)
                    continue
                if r is not None and err_of(r) is None:
                    dump = dumps(r)
                    hits = leak_hits(dump, role)
                    if hits:
                        i0 = min(dump.find(h) for h in hits)
                        findings.setdefault(name, []).append(
                            ("PHONE" if set(hits) <= {W.V["phone"].lstrip("+")} else "LEAK", f"в ответе чужие данные {hits}: ...{dump[max(0, i0 - 70):i0 + 60]}...{hash_note(f)}", f, role))
                for to, payload in pushed:
                    if to == uid:
                        pd = dumps(payload)
                        hits = leak_hits(pd, role)
                        if hits:
                            findings.setdefault(name, []).append(("PHONE" if set(hits) <= {W.V["phone"].lstrip("+")} else "LEAK-PUSH", f"push атакующему: {hits} {pd[:120]}", f, role))
                if conn.total_changes == tc0:
                    continue
                conn.commit()
                after = dump_tables(conn)
                restore_db(W.base)
                for kind, t, rid, row in diff_findings(W.base_dump, after, prot, role, W.M["id"]):
                    findings.setdefault(name, []).append(("MUTATE", f"{kind} {t}#{rid} {str(row)[:140]}{hash_note(f)}", f, role))
        restore_db(W.base)

    dt = time.time() - t0
    print(f"\n=== вызовов: {stats['calls']} за {dt:.1f}с, методов: {len(names)}, исключений в хендлерах: {stats['crash']} ===")
    bad = {n: v for n, v in findings.items() if any(x[0] in ("LEAK", "MUTATE", "LEAK-PUSH", "PHONE") for x in v)}
    crashes = {n: v for n, v in findings.items() if n not in bad}
    for n in sorted(bad):
        print(f"\n[!!] {n}")
        seen = set()
        for kind, info, f, role in findings[n]:
            if kind == "CRASH":
                continue
            key = (kind, role, info[:70])
            if key in seen or sum(1 for k in seen if k[:2] == (kind, role)) >= 3:
                continue
            seen.add(key)
            print(f"    [{role}] {kind}: {info}")
            print(f"       запрос: {dumps(f)[:260]}")
    if crashes and ARGS.verbose:
        print("\n--- необработанные исключения (проверить: возможен обход проверок / 500 вместо FORBIDDEN) ---")
        for n in sorted(crashes):
            kind, info, f, role = crashes[n][0]
            print(f"  {n} [{role}]: {info}")
    elif crashes:
        print(f"\n(+{len(crashes)} методов с необработанными исключениями; подробности: -v)")
    if ARGS.report:
        Path(ARGS.report).write_text(json.dumps({n: [(k, i, to_plain(f), r) for k, i, f, r in v] for n, v in findings.items()},
                                                default=str, ensure_ascii=False, indent=1))
    print("\nСВОДКА (метод: роль/тип):")
    for n in sorted(bad):
        print(f"  {n}: " + ", ".join(sorted({f"{r}/{k}" for k, _, _, r in findings[n] if k != "CRASH"})))
    print("\nИТОГ:", f"НАЙДЕНЫ УЯЗВИМОСТИ (методов: {len(bad)})" if bad else "IDOR не найдено")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
