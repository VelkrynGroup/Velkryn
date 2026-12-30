"""The TL schema velkryn serves (api_tl + layer224/225/227/228/229/231/232 overlays) must equal the official api_layer_233.tl:
every constructor/function id is known and has exactly the official field list (names, order)."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
from velkryn.tl.generated import api_tl, layer224_tl, layer225_tl, layer227_tl, layer228_tl, layer229_tl, layer231_tl, layer232_tl, layer233_tl  # noqa: E402

LINE = re.compile(r"^(?P<name>\S+?)#(?P<cid>[0-9a-fA-F]+)\s*(?P<params>.*?)\s*=\s*(?P<ret>[^\s;]+)\s*;?\s*$")
known: dict[int, list[list[str]]] = {}
for mod in (api_tl, layer224_tl, layer225_tl, layer227_tl, layer228_tl, layer229_tl, layer231_tl, layer232_tl, layer233_tl):
    for cid, d in mod.MAP.items():
        known.setdefault(cid, []).append(list(d.get("params", {}).keys()))

OFFICIAL = ROOT / "api_layer_233.tl"
if not OFFICIAL.exists():
    # the official schema file is not shipped in the archive: put it next to velkryn/ to enable this check
    print("[SKIP] api_layer_233.tl not found - official schema comparison skipped")
    sys.exit(0)

bad, n = [], 0
for raw in OFFICIAL.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if not line or line.startswith("//") or line.startswith("---"):
        continue
    m = LINE.match(line)
    if not m or m["name"] in ("vector", "boolTrue", "boolFalse"):
        continue
    n += 1
    want = [t.partition(":")[0] for t in m["params"].split() if not t.startswith("{")]
    if want not in known.get(int(m["cid"], 16), []):
        bad.append(m["name"])
print(f"[{'OK  ' if not bad else 'FAIL'}] {n} official layer-233 definitions match the served schema" + (f": {bad[:10]}" if bad else ""))
sys.exit(1 if bad else 0)
