"""Map images for upload.getWebFile (inputWebFileGeoPointLocation).

With VELKRYN_MAP_TILE_URL (a slippy-map template such as https://tile.example.org/{z}/{x}/{y}.png) the tiles are fetched
(blocking: call render() from a thread), stitched and a pin is drawn in the middle.  Without it, or when a tile cannot be
fetched, an offline map is drawn: a tile grid labelled z/x/y with the pin at the requested point.
"""
from __future__ import annotations

import io
import math
import os
import urllib.request
from collections import OrderedDict

from PIL import Image, ImageDraw

TILE = 256
_tiles: "OrderedDict[tuple, Image.Image]" = OrderedDict()
_maps: "OrderedDict[tuple, bytes]" = OrderedDict()


def tiles_configured() -> bool:
    return bool(os.environ.get("VELKRYN_MAP_TILE_URL"))


def _world(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    lat = max(-85.0511, min(85.0511, lat))
    n = 2 ** zoom * TILE
    return (lon + 180.0) / 360.0 * n, (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n


def _tile(z: int, x: int, y: int) -> Image.Image | None:
    key = (z, x, y)
    if key in _tiles:
        _tiles.move_to_end(key)
        return _tiles[key]
    tpl = os.environ.get("VELKRYN_MAP_TILE_URL", "")
    if not tpl or not tpl.startswith(("http://", "https://")):
        return None
    try:
        req = urllib.request.Request(tpl.format(z=z, x=x, y=y), headers={"User-Agent": "velkryn-map/1.0"})
        with urllib.request.urlopen(req, timeout=4) as r:
            im = Image.open(io.BytesIO(r.read(2_000_000))).convert("RGB")
    except Exception:
        return None
    _tiles[key] = im
    while len(_tiles) > 256:
        _tiles.popitem(last=False)
    return im


def _pin(d: ImageDraw.ImageDraw, cx: int, cy: int, s: int) -> None:
    r = 7 * s
    d.polygon([(cx - r, cy - 2 * r), (cx + r, cy - 2 * r), (cx, cy)], fill=(214, 48, 49))
    d.ellipse([cx - r, cy - 3 * r, cx + r, cy - r], fill=(214, 48, 49), outline=(255, 255, 255), width=max(1, s))
    d.ellipse([cx - r // 3, cy - 2 * r - r // 3, cx + r // 3, cy - 2 * r + r // 3], fill=(255, 255, 255))


def render(lat: float, lon: float, w: int, h: int, zoom: int, scale: int, fetch: bool = False) -> bytes:
    """PNG of the w x h (points) area around (lat, lon); the picture is w*scale x h*scale pixels."""
    key = (round(lat, 5), round(lon, 5), w, h, zoom, scale, bool(fetch and tiles_configured()))
    if key in _maps:
        _maps.move_to_end(key)
        return _maps[key]
    W, H, ts = w * scale, h * scale, TILE * scale
    cx, cy = _world(lat, lon, zoom)
    left, top = cx - w / 2, cy - h / 2                     # world pixels at scale 1
    im = Image.new("RGB", (W, H), (232, 228, 216))
    d = ImageDraw.Draw(im)
    n = 2 ** zoom
    for tx in range(int(left // TILE), int((left + w) // TILE) + 1):
        for ty in range(int(top // TILE), int((top + h) // TILE) + 1):
            if not 0 <= ty < n:
                continue
            px, py = round((tx * TILE - left) * scale), round((ty * TILE - top) * scale)
            t = _tile(zoom, tx % n, ty) if fetch else None
            if t is not None:
                im.paste(t.resize((ts, ts)), (px, py))
            else:
                d.rectangle([px, py, px + ts, py + ts], outline=(200, 195, 180), width=max(1, scale))
                d.text((px + 6 * scale, py + 6 * scale), f"{zoom}/{tx % n}/{ty}", fill=(150, 145, 130))
    _pin(d, W // 2, H // 2, scale)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    data = out.getvalue()
    _maps[key] = data
    while len(_maps) > 128:
        _maps.popitem(last=False)
    return data
