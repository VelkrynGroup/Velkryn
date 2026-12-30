"""
import warnings

from importlib import import_module

MAP = {}

for module in ["api_tl", "map"]:
    try:
        module = import_module(module, "velkryn.tl.generated")
        MAP |= module.MAP
    except ImportError:
        warnings.warn(f"Couldn't import {module}.py")


if not MAP:
    warnings.warn("Empty MAP")
    raise ImportError("Empty MAP")
"""

from velkryn.tl.types import (
    VECTOR_CID,
    BOOL_TRUE,
    BOOL_FALSE,
    MSG_CONTAINER_CID,
    RPC_RESULT_CID,
    RPC_ERROR_CID,
    Int32,
    Int64,
    TLType,
    FlagsOf,
    Bit,
)

from .api_tl import MAP as API_MAP, LAYER
from .mtproto_tl import MAP as MTPROTO_MAP


MAP = API_MAP | MTPROTO_MAP

# hardcoded types
MAP |= {
    VECTOR_CID: {
        "_": "vector",
        "params": {
            "data": list[TLType, "RAW"],
        },
        "is": "Vector",
    },
    BOOL_TRUE: {
        "_": "boolTrue",
        "is": "Bool",
    },
    BOOL_FALSE: {
        "_": "boolFalse",
        "is": "Bool",
    },
    MSG_CONTAINER_CID: {
        "_": "msg_container",
        "params": {
            "messages": list[bytes, "RAW"],
        },
        "is": "MessageContainer",
    },
    RPC_RESULT_CID: {
        "_": "rpc_result",
        "params": {
            "req_msg_id": Int64,
            "result": TLType,
        },
        "is": "RpcResult",
    },
    RPC_ERROR_CID: {
        "_": "rpc_error",
        "params": {
            "error_code": Int32,
            "error_message": str,
        },
        "is": "RpcError",
    },
}

# TODO: multiple layers support
# special cased constructors
MAP |= {
    0x2619A90E: {
        "_": "messages.getStickerSet_71",
        "params": {
            "stickerset": TLType,
        },
        "ret": "messages.StickerSet",
    },
    0xB60A24A6: {
        "_": "messages.stickerSet_71",
        "params": {
            "set": TLType,  # StickerSet_71
            "packs": list["StickerPack"],
            "documents": list["Document_71"],
        },
        "is": "messages.StickerSet_71",
    },
    0xCD303B41: {
        "_": "stickerSet_71",
        "params": {
            "flags": Int32,
            "installed": FlagsOf("flags", 0, Bit),
            "archived": FlagsOf("flags", 1, Bit),
            "official": FlagsOf("flags", 2, Bit),
            "masks": FlagsOf("flags", 3, Bit),
            "id": Int64,
            "access_hash": Int64,
            "title": str,
            "short_name": str,
            "count": int,
            "hash": int,
        },
        "is": "StickerSet_71",
    },
    # old account.installTheme (Layer ~119..): flags, dark, format, theme - the current one also has base_theme
    # and a different field order.  Android still sends it, e.g. with flags=0 to drop the installed theme.
    0x7AE43737: {
        "_": "account.installTheme_legacy",
        "params": {
            "flags": Int32,
            "dark": FlagsOf("flags", 0, Bit),
            "format": FlagsOf("flags", 1, str),
            "theme": FlagsOf("flags", 2, TLType),
        },
        "ret": bool,
    },
    # old messages.uploadMedia (no flags / business_connection_id), still sent
    # by some clients (e.g. when pre-uploading stickers/documents)
    0x519BC2B1: {
        "_": "messages.uploadMedia_legacy",
        "params": {
            "peer": TLType,
            "media": TLType,
        },
        "ret": "MessageMedia",
    },
    0x800FD57D: {
        "_": "langpack.getLanguages_72",
        "ret": list["LangPackLanguage_72"],
    },
    0x117698F1: {
        "_": "langPackLanguage_72",
        "params": {
            "name": str,
            "native_name": str,
            "lang_code": str,
        },
        "is": "LangPackLanguage_72",
    },
}

# Layer 224 / 225 / 227 overlays (tools/gen_layers.py -> layer224_tl.py, layer225_tl.py; selection logic in
# velkryn/tl/layers.py). Constructor ids never collide between layers, so every overlay can live in the same MAP:
# decoding needs no layer, and a method/constructor that already exists in an older layer is registered as
# "<name>_L224" / "<name>_L225" (renamed back to "<name>" by TL.decode). Nothing in api_tl.py is touched.
from .layer224_tl import MAP as _L224_MAP, VARIANTS as _L224_VARIANTS, NEW_NAMES as _L224_NEW_NAMES
from .layer225_tl import MAP as _L225_MAP, VARIANTS as _L225_VARIANTS, NEW_NAMES as _L225_NEW_NAMES
from .layer227_tl import MAP as _L227_MAP, VARIANTS as _L227_VARIANTS, NEW_NAMES as _L227_NEW_NAMES
from .layer228_tl import MAP as _L228_MAP, VARIANTS as _L228_VARIANTS, NEW_NAMES as _L228_NEW_NAMES
from .layer229_tl import MAP as _L229_MAP, VARIANTS as _L229_VARIANTS, NEW_NAMES as _L229_NEW_NAMES
from .layer231_tl import MAP as _L231_MAP, VARIANTS as _L231_VARIANTS, NEW_NAMES as _L231_NEW_NAMES
from .layer232_tl import MAP as _L232_MAP, VARIANTS as _L232_VARIANTS, NEW_NAMES as _L232_NEW_NAMES
from .layer233_tl import MAP as _L233_MAP, VARIANTS as _L233_VARIANTS, NEW_NAMES as _L233_NEW_NAMES

for _label, _overlay in (("224", _L224_MAP), ("225", _L225_MAP), ("227", _L227_MAP), ("228", _L228_MAP), ("229", _L229_MAP), ("231", _L231_MAP), ("232", _L232_MAP), ("233", _L233_MAP)):
    _clash = set(MAP) & set(_overlay)
    if _clash:
        raise ImportError(
            f"layer {_label} overlay clashes with the schema below it: " + ", ".join(f"{cid:08x}" for cid in sorted(_clash))
        )
    MAP |= _overlay
LAYER_VARIANTS: dict[int, dict[str, str]] = {224: _L224_VARIANTS, 225: _L225_VARIANTS, 227: _L227_VARIANTS, 228: _L228_VARIANTS, 229: _L229_VARIANTS, 231: _L231_VARIANTS, 232: _L232_VARIANTS, 233: _L233_VARIANTS}
LAYER_NEW_NAMES: dict[int, frozenset[str]] = {224: frozenset(_L224_NEW_NAMES), 225: frozenset(_L225_NEW_NAMES), 227: frozenset(_L227_NEW_NAMES), 228: frozenset(_L228_NEW_NAMES), 229: frozenset(_L229_NEW_NAMES), 231: frozenset(_L231_NEW_NAMES), 232: frozenset(_L232_NEW_NAMES), 233: frozenset(_L233_NEW_NAMES)}

# Downward overlays (layers 222 / 221, older than the classic schema): how a constructor looked back then. Variants whose id the
# classic schema already knows (it carries both the 222 and 223 forms of chatParticipant*, channelParticipant*, ...) are only
# aliased under "<name>_L222" / "<name>_L221"; the rest are added to MAP. Decoding needs nothing more (ids never collide).
from .layer222_tl import MAP as _L222_MAP, VARIANTS as _L222_VARIANTS, NEW_NAMES as _L222_NEW_NAMES, NEWER_NAMES as _L222_NEWER_NAMES
from .layer221_tl import MAP as _L221_MAP, VARIANTS as _L221_VARIANTS, NEW_NAMES as _L221_NEW_NAMES
# 220 / 216: the same kind of overlay (every entry = a constructor whose id differs from the classic schema)
from .layer220_tl import MAP as _L220_MAP, VARIANTS as _L220_VARIANTS, NEW_NAMES as _L220_NEW_NAMES, NEWER_NAMES as _L220_NEWER_NAMES
from .layer216_tl import MAP as _L216_MAP, VARIANTS as _L216_VARIANTS, NEW_NAMES as _L216_NEW_NAMES
from .layer214_tl import MAP as _L214_MAP, VARIANTS as _L214_VARIANTS
# 219 / 218 / 217 / 215: own overlays too (generated from tl_schemas/api_layer_N.tl); each lists every constructor whose id differs from the classic one
from .layer219_tl import MAP as _L219_MAP, VARIANTS as _L219_VARIANTS, NEW_NAMES as _L219_NEW_NAMES
from .layer218_tl import MAP as _L218_MAP, VARIANTS as _L218_VARIANTS, NEW_NAMES as _L218_NEW_NAMES
from .layer217_tl import MAP as _L217_MAP, VARIANTS as _L217_VARIANTS, NEW_NAMES as _L217_NEW_NAMES
from .layer215_tl import MAP as _L215_MAP, VARIANTS as _L215_VARIANTS, NEW_NAMES as _L215_NEW_NAMES

_ALIASES: list[tuple[str, int]] = []
# oldest first: a constructor id shared by several layers is registered with the OLDEST of them (its "layer" is what the id proves a
# client speaks - see Client._layer_hint - so it must be a lower bound, never an overestimate); the newer ones are aliased
for _overlay in (_L214_MAP, _L215_MAP, _L216_MAP, _L217_MAP, _L218_MAP, _L219_MAP, _L220_MAP, _L221_MAP, _L222_MAP):
    for _cid, _ref in _overlay.items():
        if _cid in MAP:
            _ALIASES.append((_ref["_"], _cid))
        else:
            MAP[_cid] = _ref
DOWN_VARIANTS: dict[int, dict[str, str]] = {
    222: _L222_VARIANTS, 221: _L221_VARIANTS, 220: _L220_VARIANTS, 219: _L219_VARIANTS, 218: _L218_VARIANTS, 217: _L217_VARIANTS,
    216: _L216_VARIANTS, 215: _L215_VARIANTS, 214: _L214_VARIANTS,
}
# first layer a name exists in, for names newer than the oldest served layer (221): 222 = craft gifts, button styles, ...; 223 = rank
# 221 = what the classic schema has on top of 220 minus what 222 / 223 added; 220 = what 217..220 added on top of 216
# (disjoint: every name is listed under the first layer it exists in)
_N215 = frozenset(_L215_NEW_NAMES)
_N217, _N218, _N219 = frozenset(_L217_NEW_NAMES), frozenset(_L218_NEW_NAMES), frozenset(_L219_NEW_NAMES)
OLD_NEW_NAMES: dict[int, frozenset[str]] = {
    215: _N215,
    # (the two pinned-topic updates exist in 214 as updateChannelPinnedTopic(s); layers.py re-shapes them)
    216: frozenset(_L216_NEW_NAMES) - _N215 - {"updatePinnedForumTopic", "updatePinnedForumTopics"},
    217: _N217,
    218: _N218,
    219: _N219,
    220: frozenset(_L220_NEW_NAMES) - _N217 - _N218 - _N219,
    221: frozenset(_L220_NEWER_NAMES) - frozenset(_L222_NEW_NAMES) - frozenset(_L222_NEWER_NAMES),
    222: frozenset(_L222_NEW_NAMES),
    223: frozenset(_L222_NEWER_NAMES),
}

NAME_MAP: dict[int, dict] = {
    ref["_"]: {
        "cid": cid,
        **ref,
    }
    for cid, ref in MAP.items()
}

for _name, _cid in _ALIASES:
    NAME_MAP[_name] = {**NAME_MAP.get(MAP[_cid]["_"], {}), **MAP[_cid], "cid": _cid, "_": _name}

__all__ = ["MAP", "NAME_MAP", "LAYER", "LAYER_VARIANTS", "LAYER_NEW_NAMES", "DOWN_VARIANTS", "OLD_NEW_NAMES"]
