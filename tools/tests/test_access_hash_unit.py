"""access_hash is per-viewer HMAC: different viewers/kinds/objects give different values; guessing fails."""
import os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
os.environ["VELKRYN_AH_SECRET"] = "test-secret"
import velkryn.access_hash as ah
ok = []
def check(l, c):
    ok.append(bool(c)); print(f"[{'OK  ' if c else 'FAIL'}] {l}")
a, b = ah.user(5, 1), ah.user(5, 2)
check("same object, different viewers -> different hash", a != b)
check("deterministic", a == ah.user(5, 1))
check("kind separated", ah.make("user", 5, 1) != ah.make("channel", 5, 1))
check("check ok for owner viewer", ah.check("user", 5, a, 1))
check("another viewer's hash rejected", not ah.check("user", 5, a, 2))
check("zero / None / garbage rejected", not any(ah.check("user", 5, x, 1) for x in (0, None, "x")))
check("63-bit positive", 0 < a < 2**63)
with ah.as_viewer(2):
    check("context viewer used", ah.user(5) == b)
print(f"{sum(ok)}/{len(ok)} checks passed"); sys.exit(0 if all(ok) else 1)
