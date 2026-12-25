"""Text and smooth shapes for what Overshoulder paints on the person's screen: the badge and the marks."""

from __future__ import annotations

from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

FINE = 4


@lru_cache(maxsize=32)
def font(px: int, bold: bool) -> ImageFont.ImageFont:
    for name in (("seguisb.ttf", "segoeuib.ttf") if bold else ("segoeui.ttf",)) + ("arial.ttf",):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def smooth(img: Image.Image, colour: str, at: tuple[int, int], size: tuple[int, int], shape) -> None:
    """Paint a shape with smooth edges: it is drawn FINE times as large, and made smaller."""
    mask = Image.new("L", (size[0] * FINE, size[1] * FINE))
    shape(ImageDraw.Draw(mask))
    img.paste(colour, at, mask.resize(size, Image.LANCZOS))


def fit(face: ImageFont.ImageFont, text: str, room: int) -> str:
    """As much of a text as there is room for."""
    n = len(text)
    while n and face.getlength(short := text if n == len(text) else text[:n].rstrip() + "\u2026") > room:
        n -= 1
    return short if n else ""


def wrap(face: ImageFont.ImageFont, text: str, room: int) -> list[str]:
    """A text in lines that are no wider than room. A word that is, is parted."""
    lines = [""]
    for word in text.split():
        joined = f"{lines[-1]} {word}".strip()
        if face.getlength(joined) <= room:
            lines[-1] = joined
            continue
        if lines[-1]:
            lines.append("")
        for c in word:
            if lines[-1] and face.getlength(lines[-1] + c) > room:
                lines.append("")
            lines[-1] += c
    return lines
