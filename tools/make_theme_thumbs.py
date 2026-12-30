"""Render the preview JPEGs (<idx>_<n>.thumb.jpg, ~155x320) of the wallpaper patterns in data/chat_themes.

Android shows a chat theme only when its wallpaper document carries a preview (`document.thumbs`), and the importer
(velkryn/methods/account/chat_theme_import.py) takes it from <idx>_<n>.thumb.jpg next to <idx>_<n>.tgv.  Without these
files the importer falls back to a plain colour gradient, so running this is optional but gives the real doodle pattern.

    python3 tools/make_theme_thumbs.py [data/chat_themes]

Needs `rsvg-convert` (librsvg) and Pillow.
"""
import gzip
import io
import subprocess
import sys
from pathlib import Path

from PIL import Image

W, H = 155, 320


def main() -> None:
    d = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "data" / "chat_themes"
    for f in sorted(d.glob("*_*.tgv")):
        p = subprocess.run(["rsvg-convert", "-w", str(W), "-h", str(H), "--keep-aspect-ratio", "-f", "png"],
                           input=gzip.decompress(f.read_bytes()), capture_output=True)
        if p.returncode:
            print(f"{f.name}: rsvg-convert failed: {p.stderr[:200]!r}")
            continue
        im = Image.open(io.BytesIO(p.stdout)).convert("RGBA")
        bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg.alpha_composite(im)
        out = io.BytesIO()
        bg.convert("RGB").save(out, "JPEG", quality=80, optimize=True)
        (d / (f.stem + ".thumb.jpg")).write_bytes(out.getvalue())
        print(f"{f.name}: {im.size[0]}x{im.size[1]}, {len(out.getvalue())} bytes")


if __name__ == "__main__":
    main()
