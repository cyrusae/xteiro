"""Title-card covers for e-ink.

The X4 shows covers small (the home card is ~160x240 px) and in grayscale, so a
cover has to work as a glance target: a pattern band you can recognise at
thumbnail size, and a big title.

  * pattern family (stripes, dots, rings, waves, grid, chevrons, ...) and its
    parameters (angle, density, phase, weight) come from the item key, so
    neighbouring papers look different even within one collection
  * the collection name is printed on a tab over the pattern
  * pure black/white shapes (no gray gradients): crisp after the panel's
    dithering, and they survive thumbnail scaling

Deterministic: same item + collection -> same cover, so rebuilds don't churn.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 600, 900  # 2:3, what the firmware's cover slots use
BAND = 0.42  # share of height taken by the pattern
FAMILIES = ["stripes", "dots", "rings", "waves", "grid", "chevrons", "triangles", "bars"]

FONT_CANDIDATES = [
    os.environ.get("XTEIRO_COVER_FONT", ""),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",  # Debian/Ubuntu: fonts-dejavu-core
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Avenir Next.ttc",
    "/System/Library/Fonts/Helvetica.ttc",
]


def _font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    for p in FONT_CANDIDATES:
        if p and Path(p).exists():
            try:
                # .ttc: index 1 is usually a bold face (Avenir Next: Bold; Helvetica: Bold)
                idx = 1 if bold and p.endswith(".ttc") else 0
                return ImageFont.truetype(p, size, index=idx)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _rng(seed: str):
    """Deterministic stream of floats in [0, 1) from a string."""
    n = 0
    while True:
        h = hashlib.sha256(f"{seed}:{n}".encode()).digest()
        for i in range(0, 32, 4):
            yield int.from_bytes(h[i:i + 4], "big") / 2**32
        n += 1


def family_for(key: str) -> str:
    return FAMILIES[int(hashlib.sha256(key.encode()).hexdigest(), 16) % len(FAMILIES)]


def _pattern(d: ImageDraw.ImageDraw, family: str, box: tuple[int, int, int, int], r) -> None:
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    step = int(28 + next(r) * 34)
    weight = max(3, int(step * (0.25 + next(r) * 0.3)))
    if family == "stripes":
        ang = math.radians(15 + next(r) * 150)
        dx, dy = math.cos(ang), math.sin(ang)
        span = int(math.hypot(w, h))
        for k in range(-span, span, step):
            cx, cy = x0 + w / 2 + k * -dy, y0 + h / 2 + k * dx
            d.line([(cx - dx * span, cy - dy * span), (cx + dx * span, cy + dy * span)], fill=0, width=weight)
    elif family == "dots":
        off = next(r) * step
        rad = weight * 0.8
        for j, y in enumerate(range(y0 - step, y1 + step, step)):
            for x in range(x0 - step, x1 + step, step):
                xx = x + (step / 2 if j % 2 else 0) + off
                d.ellipse([xx - rad, y - rad, xx + rad, y + rad], fill=0)
    elif family == "rings":
        cx, cy = x0 + next(r) * w, y0 + next(r) * h
        for rad in range(step // 2, int(math.hypot(w, h)) + step, step):
            d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], outline=0, width=weight)
    elif family == "waves":
        amp, per, ph = step * (0.3 + next(r) * 0.5), 80 + next(r) * 160, next(r) * 6.28
        for y in range(y0 - step, y1 + step, step):
            pts = [(x, y + amp * math.sin(x / per * 6.28 + ph + y / 97)) for x in range(x0, x1 + 8, 8)]
            d.line(pts, fill=0, width=weight)
    elif family == "grid":
        ox, oy = next(r) * step, next(r) * step
        for x in range(int(x0 - step + ox), x1 + step, step):
            d.line([(x, y0), (x, y1)], fill=0, width=weight // 2 + 1)
        for y in range(int(y0 - step + oy), y1 + step, step):
            d.line([(x0, y), (x1, y)], fill=0, width=weight // 2 + 1)
        # a few filled cells, chosen by the key, so grids differ at a glance
        for _ in range(4 + int(next(r) * 8)):
            cx = x0 + int(next(r) * (w // step)) * step + ox
            cy = y0 + int(next(r) * (h // step)) * step + oy
            d.rectangle([cx, cy, cx + step, cy + step], fill=0)
    elif family == "chevrons":
        hgt = step * (0.5 + next(r))
        for y in range(y0 - step * 2, y1 + step, step):
            pts = []
            for i, x in enumerate(range(x0 - step, x1 + step * 2, step)):
                pts.append((x, y + (hgt if i % 2 else 0)))
            d.line(pts, fill=0, width=weight, joint="curve")
    elif family == "triangles":
        for j, y in enumerate(range(y0, y1 + step, step)):
            for i, x in enumerate(range(x0 - step, x1 + step, step)):
                if next(r) < 0.45:
                    flip = (i + j) % 2
                    pts = [(x, y + step), (x + step, y + step), (x + step / 2, y)] if flip else \
                          [(x, y), (x + step, y), (x + step / 2, y + step)]
                    d.polygon(pts, fill=0)
    else:  # bars: barcode-ish vertical bars of varied width
        x = x0
        while x < x1:
            bw = int(4 + next(r) * step * 0.6)
            if next(r) < 0.55:
                d.rectangle([x, y0, x + bw, y1], fill=0)
            x += bw + int(3 + next(r) * 10)


def _wrap(d: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if d.textlength(t, font=font) <= width or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        while lines[-1] and d.textlength(lines[-1] + "…", font=font) > width:
            lines[-1] = lines[-1][:-1]
        lines[-1] = lines[-1].rstrip(" ,:;") + "…"
    return lines


def render(key: str, title: str, creators: list[str], year: str = "", venue: str = "",
           collection: str | None = None) -> bytes:
    img = Image.new("L", (W, H), 255)
    r = _rng(key)
    band = int(H * BAND)
    pat = Image.new("L", (W, band), 255)  # drawn separately so shapes can't bleed onto the text
    _pattern(ImageDraw.Draw(pat), family_for(key), (0, 0, W, band), r)
    img.paste(pat, (0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([0, band, W, band + 10], fill=0)
    if collection:
        fc = _font(28)
        label = _wrap(d, collection.replace("_", " "), fc, W - 120, 1)[0]
        tw = d.textlength(label, font=fc)
        d.rectangle([24, band - 58, 24 + tw + 32, band], fill=255)
        d.rectangle([24, band - 58, 24 + tw + 32, band], outline=0, width=4)
        d.text((40, band - 50), label, font=fc, fill=0)

    pad = 40
    foot_top = H - pad - 2 * 36 - 24  # room reserved for a 2-line footer
    main, sub = title, ""
    if ":" in title and len(title) > 40:
        main, sub = (x.strip() for x in title.split(":", 1))
    avail = foot_top - (band + 36)
    for size in (72, 64, 56, 50, 44, 40, 36, 32):  # largest title that fits
        f, fs = _font(size), _font(max(24, int(size * 0.5)), bold=False)
        lines = _wrap(d, main, f, W - 2 * pad, 8)
        slines = _wrap(d, sub, fs, W - 2 * pad, 3) if sub else []
        need = len(lines) * size * 1.12 + (len(slines) * fs.size * 1.25 + 12 if slines else 0)
        if need <= avail and not lines[-1].endswith("…"):
            break
    y = band + 36
    for ln in lines:
        d.text((pad, y), ln, font=f, fill=0)
        y += int(size * 1.12)
    y += 12
    for ln in slines:
        d.text((pad, y), ln, font=fs, fill=0)
        y += int(fs.size * 1.25)

    # Footer: first author (et al.), year · venue
    who = creators[0].split()[-1] if creators else ""
    who = f"{who} et al." if len(creators) > 2 else " & ".join(c.split()[-1] for c in creators)
    foot = " · ".join(x for x in (who, year[:4], venue) if x)
    ff = _font(30, bold=False)
    lines = _wrap(d, foot, ff, W - 2 * pad, 2)
    fy = H - pad - len(lines) * 36
    d.line([(pad, fy - 16), (W - pad, fy - 16)], fill=0, width=3)
    for ln in lines:
        d.text((pad, fy), ln, font=ff, fill=0)
        fy += 36

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
