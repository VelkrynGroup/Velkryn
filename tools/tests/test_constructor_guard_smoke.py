"""A TL object of the wrong constructor in a generic Input* parameter must give CONSTRUCTOR_INVALID, not INTERNAL_SERVER_ERROR.
Run: python3 tools/run_tests.py constructor_guard"""
import asyncio
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from velkryn.server import _guard_constructor, _wrong_constructor  # noqa: E402
from velkryn.tl import TL  # noqa: E402

fails = []


def check(n, ok):
    print(f"[{'OK  ' if ok else 'FAIL'}] {n}")
    if not ok:
        fails.append(n)


peer = type("inputPeerUser", (TL,), {})()


async def bad(client, request, sid):
    return request.obj.ttl.days           # ttl is really an inputPeerUser


async def real_bug(client, request, sid):
    return None.foo                        # a genuine bug must still surface


async def fine(client, request, sid):
    return {"_": "boolTrue"}


req = types.SimpleNamespace(obj=types.SimpleNamespace(_="x", ttl=peer))
r = asyncio.run(_guard_constructor(bad)(None, req, 0))
check("wrong constructor -> CONSTRUCTOR_INVALID", r["error_message"] == "CONSTRUCTOR_INVALID" and r["error_code"] == 400)
try:
    asyncio.run(_guard_constructor(real_bug)(None, req, 0))
    check("genuine AttributeError is not masked", False)
except AttributeError:
    check("genuine AttributeError is not masked", True)
check("normal handler untouched", asyncio.run(_guard_constructor(fine)(None, req, 0)) == {"_": "boolTrue"})
check("non-TL object not matched", not _wrong_constructor(AttributeError("'Foo' object has no attribute 'x'")))
print("FAILED" if fails else "ALL OK")
sys.exit(1 if fails else 0)
