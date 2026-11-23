"""Build a reading font family with math glyphs: Noto Serif + missing math from STIX.

CrossNext renders book text in one reader family and has no per-glyph fallback for
book text, so the family itself has to contain the math symbols. This keeps Noto
Serif's look for prose and borrows only the codepoints Noto lacks (operators, arrows,
angle brackets, combining vector arrow, math alphanumerics) from STIX.

FreeInkFont can't parse CFF (.otf) outlines, so STIX glyphs are converted to
quadratic TrueType outlines on the way in.

Usage:
  uv run --with fonttools python tools/mathfont.py <noto_dir> <stix_dir> <out_dir>
    noto_dir: NotoSerif-{Regular,Bold,Italic,BoldItalic}.ttf
    stix_dir: STIXGeneral{,Bol,Italic,BolIta}.otf (macOS: /System/Library/Fonts/Supplemental)
Writes <out_dir>/Noto Serif Math/NotoSerifMath-<Style>.ttf (copy the folder to /fonts/ on the SD card).
Both fonts are SIL OFL; the merged result is renamed as the OFL requires.
"""

from __future__ import annotations

import sys
from pathlib import Path

from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont

STYLES = {"Regular": "STIXGeneral", "Bold": "STIXGeneralBol", "Italic": "STIXGeneralItalic",
          "BoldItalic": "STIXGeneralBolIta"}
RANGES = [
    (0x0370, 0x03FF),  # Greek (Noto has it; kept for completeness)
    (0x2016, 0x2016), (0x2032, 0x2037),  # ‖ primes
    (0x20D0, 0x20F0),  # combining marks for symbols (vector arrow U+20D7)
    (0x2100, 0x214F),  # letterlike (ℓ ℝ ℕ …)
    (0x2190, 0x21FF), (0x2200, 0x22FF), (0x2300, 0x23FF),
    (0x25A0, 0x25FF),  # geometric shapes (◦ □)
    (0x27C0, 0x27EF), (0x2980, 0x29FF), (0x2A00, 0x2AFF),
    (0x1D400, 0x1D7FF),  # math alphanumerics
]
FAMILY = "Noto Serif Math"


def merge(noto_path: Path, stix_paths: list[Path], out_path: Path, style: str) -> int:
    base = TTFont(noto_path)
    added: dict[int, str] = {}
    for stix_path in stix_paths:  # style-matched donor first, then Regular for the rest
        _add_from(base, TTFont(stix_path), added)
    _finish(base, added, out_path, style)
    return len(added)


def _add_from(base: TTFont, donor: TTFont, added: dict[int, str]) -> None:
    bcmap, dcmap = {**base.getBestCmap(), **added}, donor.getBestCmap()
    scale = base["head"].unitsPerEm / donor["head"].unitsPerEm
    dgs = donor.getGlyphSet()
    glyf, hmtx = base["glyf"], base["hmtx"]
    for lo, hi in RANGES:
        for cp in range(lo, hi + 1):
            if cp in bcmap or cp not in dcmap:
                continue
            name = f"stix_{cp:05X}"
            pen = TTGlyphPen(None)
            dgs[dcmap[cp]].draw(TransformPen(Cu2QuPen(pen, max_err=1.0, reverse_direction=True), (scale, 0, 0, scale, 0, 0)))
            g = pen.glyph()
            glyf[name] = g
            g.recalcBounds(glyf)
            adv = round(donor["hmtx"][dcmap[cp]][0] * scale)
            hmtx[name] = (adv, getattr(g, "xMin", 0))
            added[cp] = name


def _finish(base: TTFont, added: dict[int, str], out_path: Path, style: str) -> None:
    order = base["glyf"].glyphOrder
    base.setGlyphOrder(order)
    for table in base["cmap"].tables:
        if table.isUnicode():
            if table.format == 4:
                table.cmap.update({k: v for k, v in added.items() if k <= 0xFFFF})
            elif table.format == 12:
                table.cmap.update(added)
    if not any(t.format == 12 for t in base["cmap"].tables) and any(k > 0xFFFF for k in added):
        from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
        t = CmapSubtable.newSubtable(12)
        t.platformID, t.platEncID, t.language = 3, 10, 0
        t.cmap = {**base.getBestCmap(), **added}
        base["cmap"].tables.append(t)
    base["maxp"].numGlyphs = len(order)
    # rename (OFL: modified fonts must not use the reserved name)
    full = f"{FAMILY} {style}" if style != "Regular" else FAMILY
    ps = f"NotoSerifMath-{style}"
    for rec in base["name"].names:
        if rec.nameID in (1, 16):
            rec.string = FAMILY
        elif rec.nameID == 4:
            rec.string = full
        elif rec.nameID == 6:
            rec.string = ps
        elif rec.nameID == 3:
            rec.string = f"xteiro:{ps}"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    base.save(out_path)


def main() -> None:
    noto, stix, out = map(Path, sys.argv[1:4])
    for style, stixname in STYLES.items():
        o = out / FAMILY / f"NotoSerifMath-{style}.ttf"
        donors = [stix / f"{stixname}.otf"] + ([stix / "STIXGeneral.otf"] if stixname != "STIXGeneral" else [])
        n = merge(noto / f"NotoSerif-{style}.ttf", donors, o, style)
        print(f"{o}: +{n} glyphs")


if __name__ == "__main__":
    main()
