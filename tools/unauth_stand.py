#!/usr/bin/env python3
"""Стенд «неавторизованный клиент»: вызывает КАЖДЫЙ зарегистрированный RPC-обработчик от имени соединения,
у которого есть auth key, но НЕТ входа в аккаунт (никакой сессии пользователя), и показывает методы,
которые не ответили 401 AUTH_KEY_UNREGISTERED (или другой ошибкой авторизации).

Запуск (из корня проекта):   python3 tools/unauth_stand.py [-v] [--only SUBSTR] [--report out.json]
Код возврата: 0 - все методы вне белого списка требуют авторизацию, 1 - есть методы, доступные без входа.

В центральном диспетчере (server.Client.propagate) проверки авторизации нет: её делает каждый обработчик сам
(`current_user(client)` -> AUTH_KEY_UNREGISTERED). Забытая проверка = метод доступен анонимам. Стенд ловит именно это.

Метод считается защищённым, если хотя бы один из вариантов аргументов дал ошибку авторизации: аргументы-объекты
(Input*) подставляются разных типов, чтобы разбор аргументов не случился раньше проверки авторизации.
Всё in-process, во временной sqlite, сеть не нужна.
"""
import argparse
import asyncio
import contextlib
import itertools
import json
import os
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DISABLE_HR", "1")
os.environ.setdefault("VELKRYN_ENFORCE_SALT", "0")
try:
    import loguru  # noqa
except ImportError:
    sys.path.insert(0, str(ROOT / "tools" / "stubs"))

ap = argparse.ArgumentParser()
ap.add_argument("-v", "--verbose", action="store_true")
ap.add_argument("--only", default="")
ap.add_argument("--report", default="")
ARGS = ap.parse_args()

import velkryn.db as db  # noqa: E402

db.DB_PATH = Path(tempfile.gettempdir()) / f"velkryn_unauth_stand_{os.getpid()}.sqlite3"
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

# Методы, которые по протоколу вызываются ДО входа в аккаунт (или служебные MTProto). Остальное обязано требовать вход.
PRE_AUTH = {
    # служебные MTProto
    "ping", "ping_delay_disconnect", "msgs_ack", "msgs_state_req", "msg_resend_req", "msgs_all_info", "rpc_drop_answer",
    "get_future_salts", "destroy_session", "destroy_auth_key", "http_wait", "invokeWithLayer", "invokeAfterMsg",
    "invokeAfterMsgs", "invokeWithoutUpdates", "invokeWithMessagesRange", "invokeWithTakeout", "invokeWithBusinessConnection",
    "invokeWithApnsSecret", "invokeWithGooglePlaySignIn", "invokeWithReCaptcha", "initConnection", "msg_container",
    "req_pq", "req_pq_multi", "req_DH_params", "set_client_DH_params",
    # вход
    "auth.sendCode", "auth.resendCode", "auth.cancelCode", "auth.signIn", "auth.signUp", "auth.importBotAuthorization",
    "auth.checkPassword", "auth.requestPasswordRecovery", "auth.recoverPassword", "auth.checkRecoveryPassword",
    "auth.exportLoginToken", "auth.importLoginToken", "auth.importWebTokenAuthorization", "auth.bindTempAuthKey",
    "auth.resetLoginEmail", "auth.reportMissingCode", "auth.checkPaidAuth", "auth.initPasskeyLogin",
    "auth.finishPasskeyLogin", "auth.importAuthorization", "auth.dropTempAuthKeys", "auth.requestFirebaseSms",
    "auth.verifyEmail", "auth.sendVerifyEmailCode",
    "account.getPassword", "account.sendVerifyEmailCode", "account.verifyEmail",
    # справочники, которые клиент читает до входа
    "help.getConfig", "help.getNearestDc", "help.getAppConfig", "help.getCdnConfig", "help.getCountriesList",
    "help.getTermsOfServiceUpdate", "help.getAppUpdate", "help.getInviteText", "help.getSupport", "help.getPassportConfig",
    "help.getDeepLinkInfo", "help.getPremiumPromo", "help.getTimezonesList", "help.getPeerColors", "help.getPeerProfileColors",
    "help.saveAppLog", "help.getSupportName", "help.test", "help.getRecentMeUrls", "help.getPromoData", "help.getAppConfig",
    "langpack.getLangPack", "langpack.getStrings", "langpack.getDifference", "langpack.getLanguages", "langpack.getLanguage",
    "users.getUsers", "users.getFullUser",       # разбираются отдельно (self-only без входа) - см. отчёт
    "upload.getCdnFile", "upload.getCdnFileHashes", "upload.reuploadCdnFile", "upload.getWebFile",
    "stats.getBroadcastRevenueWithdrawalUrl",
    "test.useConfigSimple", "test.parseInputAppEvent", "test.useError",
}
AUTH_ERRORS = ("AUTH_KEY_UNREGISTERED", "AUTH_KEY_INVALID", "SESSION_REVOKED", "SESSION_EXPIRED", "USER_DEACTIVATED",
               "AUTH_KEY_PERM_EMPTY", "SESSION_PASSWORD_NEEDED", "UNAUTHORIZED")


class FakeClient:
    def __init__(self, server, key):
        self.server, self.layer = server, 999
        self.auth_data = SimpleNamespace(auth_key_id=key, auth_key=b"\x01" * 256)
        self.peerinfo = ("127.0.0.1", 0)
        self.peer_ip = "203.0.113.7"
        self._answers = {}
        self.no_updates = False
        self.session_id = 1
        self.msg_state = lambda mid, now=None: 1
        self.resend = self._resend

    async def _resend(self, ids, session_id=None):
        return 0

    async def propagate(self, *a, **k):
        return None


class Msg:
    def __init__(self, obj):
        self.obj, self.message_id, self.seq_no = obj, 4, 0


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


# Объекты разных абстрактных типов (то, что подставляется в параметр типа TLType)
OBJECTS = [
    {"_": "inputPeerSelf"}, {"_": "inputUserSelf"}, {"_": "inputPeerEmpty"}, {"_": "inputMediaEmpty"},
    {"_": "inputChannelEmpty"}, {"_": "inputUserEmpty"}, {"_": "inputDocumentEmpty"}, {"_": "inputPhotoEmpty"},
    {"_": "inputPrivacyKeyStatusTimestamp"}, {"_": "inputReportReasonSpam"}, {"_": "inputNotifyUsers"},
    {"_": "inputCheckPasswordEmpty"}, {"_": "inputStickerSetEmpty"}, {"_": "inputGeoPointEmpty"},
    {"_": "inputThemeSlug", "slug": "x"}, {"_": "inputWallPaperSlug", "slug": "x"},
]


def type_str(t):
    return str(t)


def default_for(t, variant):
    s = type_str(t)
    if isinstance(t, FlagsOf):
        return None
    if "list" in s:
        return []
    if "Int" in s or s in ("int", "<class 'int'>"):
        return 0
    if "str" in s:
        return ""
    if "bytes" in s:
        return b""
    if "bool" in s.lower():
        return False
    if "float" in s.lower() or "double" in s.lower():
        return 0.0
    if "TLType" in s:
        return OBJECTS[variant % len(OBJECTS)]
    return None


def variants_for(name):
    params = NAME_MAP[name].get("params", {})
    out = []
    for v in range(len(OBJECTS)):
        f = {}
        for k, t in params.items():
            if k == "flags" or isinstance(t, FlagsOf):
                continue
            d = default_for(t, v)
            if d is not None:
                f[k] = d
        out.append(f)
    uniq, seen = [], set()
    for f in out:
        key = json.dumps(f, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            uniq.append(f)
    return uniq


def err_of(r):
    if isinstance(r, dict):
        return r.get("error_message") if r.get("_") == "rpc_error" else None
    return getattr(r, "error_message", None) if getattr(r, "_", "") == "rpc_error" else None


def is_auth_error(r):
    e = err_of(r)
    code = r.get("error_code") if isinstance(r, dict) else getattr(r, "error_code", None)
    return bool(e) and (code == 401 or any(a in e for a in AUTH_ERRORS))


async def call(pilt, client, name, fields):
    req = TL.decode(BytesIO(TL.encode(fill({"_": name, **fields}))))
    return await asyncio.wait_for(pilt.handlers[name][0](client, Msg(req), 1), 8)


def brief(r):
    try:
        if isinstance(r, dict):
            return json.dumps(r, default=str, ensure_ascii=False)[:200]
        return repr(r)[:200]
    except Exception:
        return "<?>"


async def main():
    await m.main()
    pilt = CAP["pilt"]

    async def fake_push(ids, payload, exclude_client=None, **kw):
        return None

    pilt.push_to_users = fake_push
    client = FakeClient(pilt, 777000000000001)
    names = sorted(n for n in pilt.handlers if n in NAME_MAP)
    if ARGS.only:
        names = [n for n in names if ARGS.only in n]
    findings, protected, skipped = {}, 0, 0
    t0 = time.time()
    for name in names:
        if name in PRE_AUTH:
            skipped += 1
            continue
        results = []
        ok = False
        for f in variants_for(name):
            try:
                r = await call(pilt, client, name, f)
                results.append(("ret", brief(r), f))
                if is_auth_error(r):
                    ok = True
                    break
            except asyncio.TimeoutError:
                results.append(("timeout", "", f))
            except Exception as e:  # noqa: BLE001
                results.append(("exc", f"{type(e).__name__}: {e}"[:200], f))
        if ok:
            protected += 1
        else:
            findings[name] = results
    print(f"методов с хендлером: {len(names)}; белый список (до входа): {skipped}; защищены: {protected}; "
          f"БЕЗ проверки входа: {len(findings)}; {time.time() - t0:.0f} c")
    groups = {}
    for n, res in findings.items():
        kind = res[0][0] if res else "?"
        groups.setdefault(kind, []).append((n, res))
    for kind, lst in sorted(groups.items()):
        print(f"\n=== {kind}: {len(lst)} ===")
        for n, res in lst:
            first = res[0]
            print(f"  {n:55s} {first[1][:110]}")
    if ARGS.report:
        Path(ARGS.report).write_text(json.dumps(
            {n: [(k, s) for k, s, _ in res] for n, res in findings.items()}, ensure_ascii=False, indent=1), encoding="utf-8")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
