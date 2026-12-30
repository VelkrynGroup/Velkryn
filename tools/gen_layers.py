"""Generate velkryn/tl/generated/layer<N>_tl.py (N = 224, 225, 227, 228, 229, 231, 232, 233 upward; 222, 221, 220, 219, 218, 217, 216, 215, 214 downward)
from tools/resources/layer<N>.tl.

    $ python3 tools/gen_layers.py          # (re)write the generated module
    $ python3 tools/gen_layers.py --check  # exit 1 if the generated module is out of date

Why a separate overlay instead of replacing api.tl:
  * api.tl / api_tl.py are the schema velkryn has been serving to layer-223 clients (and to connections
    whose layer is unknown). They stay untouched, so nothing that works today changes.
  * layer224.tl lists only what is NEW or CHANGED in layer 224. Each entry is registered in MAP under its
    real constructor id:
      - a constructor/method whose name already exists in api.tl gets the registered name "<name>_L224"
        (and "canonical": "<name>") - TL.decode renames it back to "<name>" so handlers keep working, and
        TL.encode picks it when the connection speaks layer >= 224;
      - a brand-new name (e.g. messages.addPollAnswer) is registered as is.

Pure stdlib (no black / jinja2 / network), unlike tools/gen_tl.py. Run it from any directory.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESOURCES = ROOT / "resources"
GENERATED = ROOT.parent / "velkryn" / "tl" / "generated"
# Overlays, oldest first. Each layerN.tl is a delta over api.tl + all earlier overlays.
LAYERS = (224, 225, 227, 228, 229, 231, 232, 233)
# Downward overlays: older layers than the classic (223) schema. layerN.tl = the entries of api_layer_N.tl whose constructor id
# differs from api.tl (written by hand-run script, see CHANGES_RU.md); every one of them is a variant of a classic name.
DOWN_LAYERS = (222, 221, 220, 219, 218, 217, 216, 215, 214)

# Full schemas of the downward layers (api_layer_N.tl) live in tl_schemas/ (older checkouts kept them next to tools/).
SCHEMA_DIRS = (ROOT.parent / "tl_schemas", ROOT.parent)


def schema_path(layer: int) -> Path:
    for d in SCHEMA_DIRS:
        p = d / f"api_layer_{layer}.tl"
        if p.exists():
            return p
    return SCHEMA_DIRS[0] / f"api_layer_{layer}.tl"


def recon_names(layer: int) -> set[tuple[str, str]] | set[str]:
    """Names of a downward layer whose full schema is not shipped (214, 216), rebuilt from its generated overlay:
    classic names minus NEWER_NAMES plus the names the overlay registers under their own name (removed from classic)."""
    import ast
    text = (GENERATED / f"layer{layer}_tl.py").read_text(encoding="utf-8")
    newer = set(ast.literal_eval(re.search(r"^NEWER_NAMES = (\[.*\])$", text, re.M)[1]))
    own = {m[1] for m in re.finditer(r'^        "_": "([^"]+)",\n(?!        "canonical")', text, re.M)}
    return ({n for _, n in base_names(RESOURCES / "api.tl")} - newer) | own


TYPES_MAP = {
    "#": "Int32", "int": "Int32", "long": "Int64", "double": "float",
    "int128": "Int128", "int256": "Int256", "bool": "bool", "true": "Bit",
    "string": "str", "bytes": "bytes",
}

LINE_RE = re.compile(r"^(?P<name>\S+?)#(?P<cid>[0-9a-fA-F]+)\s*(?P<params>.*?)\s*=\s*(?P<ret>[^\s;]+)\s*;?\s*$")


def parse(path: Path) -> list[dict]:
    out, switch = [], "types"
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("---functions---"):
            switch = "functions"
            continue
        if line.startswith("---types---"):
            switch = "types"
            continue
        if not line or line.startswith("//"):
            continue
        m = LINE_RE.match(line)
        if not m:
            raise SystemExit(f"{path.name}: cannot parse line: {line[:100]}")
        fields = []
        for tok in m["params"].split():
            name, _, typ = tok.partition(":")
            if not typ:
                raise SystemExit(f"{path.name}: bad parameter {tok!r} in {m['name']}")
            fields.append((name, typ))
        out.append({"switch": switch, "name": m["name"], "cid": int(m["cid"], 16), "params": fields, "ret": m["ret"]})
    return out


def typeinfo(typ: str) -> dict:
    """Same mapping as tools/gen_tl.py:typeinfo (kept in sync on purpose)."""
    if typ.lower() in TYPES_MAP:
        return {"optional": False, "typ": TYPES_MAP[typ.lower()]}
    if typ == "X" or typ.startswith("!"):
        return {"optional": False, "typ": "TLType"}
    if typ.lower().startswith("vector"):
        inner = re.match(r"vector\s*<?(?P<typ>[\w\.]+)>?", typ, re.IGNORECASE)
        info = typeinfo(inner.group("typ"))
        elem = repr(info["original"]) if "original" in info else info["typ"]
        return {"optional": False, "typ": f"list[{elem}]"}
    if "?" in typ:
        field_bit, rest = typ.split("?", 1)
        field, bit = field_bit.split(".", 1)
        return {"optional": True, "field": field, "bit": int(bit), "typ": typeinfo(rest)["typ"]}
    return {"optional": False, "typ": "TLType", "original": typ}


def overlay_names(path: Path) -> set[tuple[str, str]]:
    return {(e["switch"], e["name"]) for e in parse(path)}


def base_names(path: Path) -> set[tuple[str, str]]:
    """(switch, name) of everything declared in api.tl. Lenient on purpose: api.tl also holds special lines
    (vector#1cb5c415 {t:Type} # [ t ] = Vector t;) that the strict overlay parser would reject."""
    names, switch = set(), "types"
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if line.startswith("---functions---"):
            switch = "functions"
        elif line.startswith("---types---"):
            switch = "types"
        else:
            m = re.match(r"^(\S+?)#[0-9a-fA-F]+(?:\s|$)", line)
            if m:
                names.add((switch, m.group(1)))
    return names


def render(LAYER: int) -> str:
    SUFFIX = f"_L{LAYER}"
    # (switch, name) that already exist in the schema served to older layers: api.tl + every earlier overlay.
    base = base_names(RESOURCES / "api.tl")
    for earlier in LAYERS:
        if earlier < LAYER:
            base |= overlay_names(RESOURCES / f"layer{earlier}.tl")
    entries = parse(RESOURCES / f"layer{LAYER}.tl")
    seen_cids: set[int] = set()
    lines: list[str] = []
    variants: dict[str, str] = {}
    new_names: list[str] = []
    for e in entries:
        if e["cid"] in seen_cids:
            raise SystemExit(f"duplicate constructor id {e['cid']:08x} ({e['name']})")
        seen_cids.add(e["cid"])
        is_variant = (e["switch"], e["name"]) in base
        reg = e["name"] + SUFFIX if is_variant else e["name"]
        if is_variant:
            variants[e["name"]] = reg
        else:
            new_names.append(e["name"])
        lines.append(f"    0x{e['cid']:08x}: {{")
        lines.append(f'        "_": "{reg}",')
        if is_variant:
            lines.append(f'        "canonical": "{e["name"]}",')
        lines.append(f'        "layer": {LAYER},')
        if e["params"]:
            lines.append('        "params": {')
            for name, typ in e["params"]:
                info = typeinfo(typ)
                comment = ""
                if info["optional"]:
                    value = f'FlagsOf("{info["field"]}", {info["bit"]}, {info["typ"]})'
                else:
                    value = info["typ"]
                    if "original" in info:
                        comment = f"  # {info['original']}"
                lines.append(f'            "{name}": {value},{comment}')
            lines.append("        },")
        rinfo = typeinfo(e["ret"])
        ret = rinfo["typ"] if "original" not in rinfo else repr(e["ret"])
        if e["ret"] == "X" or e["ret"].startswith("!"):
            ret = "TLType"
        key = "ret" if e["switch"] == "functions" else "is"
        lines.append(f'        "{key}": {ret},')
        lines.append("    },")
    body = "\n".join(lines)
    return f'''r"""
Autogenerated by tools/gen_layers.py from tools/resources/layer{LAYER}.tl - do not edit by hand.

Layer {LAYER} overlay on top of the schema in api_tl.py (see tools/gen_layers.py for how it is used).
"""

from velkryn.tl.types import (
    TLType,
    Int32,
    Int64,
    Int128,
    Int256,
    FlagsOf,
    Bit,
)

LAYER: int = {LAYER}

MAP = {{
{body}
}}

# canonical name (as in api_tl.py) -> name registered for layer {LAYER}
VARIANTS = {repr(variants)}

# names that do not exist at all in the layer-223 schema
NEW_NAMES = {repr(new_names)}
'''


def _names_of(path: Path) -> set[tuple[str, str]]:
    return base_names(path)


def render_down(LAYER: int) -> str:
    """Overlay for a layer OLDER than the classic schema (222, 221): variants only (<name>_L<LAYER>, canonical = <name>)."""
    SUFFIX = f"_L{LAYER}"
    entries = parse(RESOURCES / f"layer{LAYER}.tl")
    lines: list[str] = []
    variants: dict[str, str] = {}
    classic_names = base_names(RESOURCES / "api.tl")
    for e in entries:
        removed = (e["switch"], e["name"]) not in classic_names  # gone from the classic schema (e.g. channels.getForumTopics): own name
        reg = e["name"] if removed else e["name"] + SUFFIX
        if not removed:
            variants[e["name"]] = reg
        lines.append(f"    0x{e['cid']:08x}: {{")
        lines.append(f'        "_": "{reg}",')
        if not removed:
            lines.append(f'        "canonical": "{e["name"]}",')
        lines.append(f'        "layer": {LAYER},')
        if e["params"]:
            lines.append('        "params": {')
            for name, typ in e["params"]:
                info = typeinfo(typ)
                comment = ""
                if info["optional"]:
                    value = f'FlagsOf("{info["field"]}", {info["bit"]}, {info["typ"]})'
                else:
                    value = info["typ"]
                    if "original" in info:
                        comment = f"  # {info['original']}"
                lines.append(f'            "{name}": {value},{comment}')
            lines.append("        },")
        rinfo = typeinfo(e["ret"])
        ret = rinfo["typ"] if "original" not in rinfo else repr(e["ret"])
        key = "ret" if e["switch"] == "functions" else "is"
        lines.append(f'        "{key}": {ret},')
        lines.append("    },")
    body = "\n".join(lines)
    full = _names_of(schema_path(LAYER))
    classic = _names_of(RESOURCES / "api.tl")
    new_names, newer = [], []
    if LAYER == 222:  # new in 222 = not in 221; newer = in the classic (223) schema only
        new_names = sorted({n for _, n in full - _names_of(schema_path(221))})
        newer = sorted({n for _, n in classic - full})
    elif LAYER == 220:  # new in 220 (217..220) = not in 216; newer = everything the classic schema has on top of 220
        new_names = sorted({n for _, n in full - _names_of(schema_path(216))})
        newer = sorted({n for _, n in classic - full})
    elif LAYER == 216:  # new in 216 (215..216) = not in 214
        new_names = sorted({n for _, n in full - _names_of(schema_path(214))})
        newer = sorted({n for _, n in classic - full})
    elif LAYER == 214:
        newer = sorted({n for _, n in classic - full})
    elif LAYER in (215, 217, 218, 219):  # each of these lists only what it added on top of the next older layer
        fn = {n for _, n in full}
        prev = {215: lambda: recon_names(214), 217: lambda: recon_names(216),
                218: lambda: {n for _, n in _names_of(schema_path(217))}, 219: lambda: {n for _, n in _names_of(schema_path(218))}}[LAYER]()
        new_names = sorted(fn - prev)
        newer = sorted({n for _, n in classic} - fn)
    extra = f"\n# names of the classic (223) schema that layer {LAYER} does not have\nNEWER_NAMES = {newer!r}\n" if newer else ""
    return f'''r"""
Autogenerated by tools/gen_layers.py from tools/resources/layer{LAYER}.tl - do not edit by hand.

Layer {LAYER} DOWNWARD overlay: how constructors looked in layer {LAYER} (see velkryn/tl/layers.py). Entries whose constructor id is
already registered in the classic schema (api_tl.py) are only aliased (see tl/generated/__init__.py), the others are added to MAP.
"""

from velkryn.tl.types import (
    TLType,
    Int32,
    Int64,
    Int128,
    Int256,
    FlagsOf,
    Bit,
)

LAYER: int = {LAYER}

MAP = {{
{body}
}}

# canonical name (as in api_tl.py) -> name registered for layer {LAYER}
VARIANTS = {variants!r}

# names that exist in layer {LAYER} but not in the next older one
NEW_NAMES = {new_names!r}
{extra}'''


def main() -> int:
    check = "--check" in sys.argv[1:]
    rc = 0
    for layer in LAYERS + DOWN_LAYERS:
        out = GENERATED / f"layer{layer}_tl.py"
        if layer in DOWN_LAYERS:
            needed = [schema_path(layer)] + ([schema_path(221)] if layer == 222 else []) + ([schema_path(216)] if layer == 220 else []) + ([schema_path(214)] if layer == 216 else []) + ([schema_path(217)] if layer == 218 else []) + ([schema_path(218)] if layer == 219 else [])
            if not all(x.exists() for x in needed):
                print(f"layer {layer}: source schema missing, keeping {out.name} as is")
                continue
        text = render_down(layer) if layer in DOWN_LAYERS else render(layer)
        if check:
            if not out.exists() or out.read_text(encoding="utf-8") != text:
                print(f"{out} is out of date: run python3 tools/gen_layers.py")
                rc = 1
            else:
                print(f"layer {layer} overlay is up to date")
            continue
        out.write_text(text, encoding="utf-8")
        print(f"wrote {out} ({text.count(chr(10))} lines)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
