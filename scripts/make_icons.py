"""Genererar app-ikonerna för den installerbara sajten (PWA) i web/icons/. Körs för hand vid behov:

    python scripts/make_icons.py

Ikonerna committas (statiska filer) - GitHub Actions behöver alltså inte Pillow eller typsnitt.
Motiv: mörk bakgrund (sajtens --bg), grön rundad ruta med "BM" i sajtens accentfärg.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parents[1] / "web" / "icons"
BG, ACCENT, TEXT = (10, 14, 19), (53, 208, 138), (5, 19, 11)
FONT_CANDIDATES = ("C:/Windows/Fonts/arialbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def make(size: int, maskable: bool) -> Image.Image:
    img = Image.new("RGB", (size, size), BG)
    d = ImageDraw.Draw(img)
    # maskable: allt viktigt inom den centrala "säkra zonen" (80 %), annars kan systemet klippa bort det
    pad = int(size * (0.2 if maskable else 0.1))
    d.rounded_rectangle((pad, pad, size - pad, size - pad), radius=int(size * 0.16), fill=ACCENT)
    font = _font(int(size * (0.30 if maskable else 0.36)))
    box = d.textbbox((0, 0), "BM", font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    d.text(((size - w) / 2 - box[0], (size - h) / 2 - box[1]), "BM", font=font, fill=TEXT)
    return img


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, size, maskable in (("icon-192.png", 192, False), ("icon-512.png", 512, False),
                                 ("maskable-512.png", 512, True), ("apple-touch-icon.png", 180, False),
                                 ("favicon-32.png", 32, False)):
        make(size, maskable).save(OUT / name, optimize=True)
        print("skrev", OUT / name)


if __name__ == "__main__":
    main()
