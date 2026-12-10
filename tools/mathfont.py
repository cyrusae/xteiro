"""Build a CrossNext reading-font family that covers the math/Greek a paper needs.

CrossNext draws book text in one reader family with no per-glyph fallback, so
whatever the base font lacks shows as a replacement box. This takes any base
family, reports its gaps, fills them from STIX (converted to TrueType outlines;
FreeInkFont can't parse CFF), and writes a renamed family folder for /fonts/.

Usage:
  uv run --with fonttools python tools/mathfont.py --name "Julia Math" \\
      --regular R.ttf [--bold B.ttf] [--italic I.ttf] [--bold-italic BI.ttf] \\
      [--stix-dir /System/Library/Fonts/Supplemental] [--check provenance.json ...] [--out out/fonts]

  --check takes cache/<key>/provenance.json files and reports which of their
  characters the base font lacks (before filling). A missing style file is left
  out; the reader synthesizes bold/oblique from Regular.
Base fonts may be .ttf or .otf (CFF outlines are converted to TrueType).
Only use fonts whose license allows modification (e.g. SIL OFL); output is renamed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont, newTable

STIX = {"Regular": "STIXGeneral", "Bold": "STIXGeneralBol", "Italic": "STIXGeneralItalic",
        "BoldItalic": "STIXGeneralBolIta"}
RANGES = [
    (0x0370, 0x03FF),  # Greek
    (0x2016, 0x2016), (0x2032, 0x2037),  # ‖ primes
    (0x20D0, 0x20F0),  # combining marks for symbols (vector arrow U+20D7)
    (0x2100, 0x214F),  # letterlike (ℓ ℝ ℕ …)
    (0x2190, 0x21FF), (0x2200, 0x22FF), (0x2300, 0x23FF),
    (0x25A0, 0x25FF),  # geometric shapes (◦ □)
    (0x27C0, 0x27EF), (0x2980, 0x29FF), (0x2A00, 0x2AFF),
    (0x1D400, 0x1D7FF),  # math alphanumerics
]
PROBE = "αβγδεθλμπσΣΔΩ∈∉∗∪∩≈≠≤≥⊤⊥⟨⟩ℓ′″◦→←↦∀∃∇∂∞∑∏√∫⊗⊕‖ℝ𝐰𝑥⃗"


def _draw_tt(glyphset, name, scale: float, cubic: bool):
    pen = TTGlyphPen(None)
    target = Cu2QuPen(pen, max_err=1.0, reverse_direction=True) if cubic else pen
    glyphset[name].draw(TransformPen(target, (scale, 0, 0, scale, 0, 0)) if scale != 1 else target)
    return pen.glyph()


def to_truetype(font: TTFont) -> TTFont:
    """Convert a CFF-flavoured OpenType font to glyf outlines in place."""
    if "glyf" in font:
        return font
    gs = font.getGlyphSet()
    order = font.getGlyphOrder()
    glyf = newTable("glyf")
    glyf.glyphOrder = order
    glyf.glyphs = {n: _draw_tt(gs, n, 1, True) for n in order}
    font["glyf"] = glyf
    font["loca"] = newTable("loca")
    font["head"].glyphDataFormat = 0
    maxp = newTable("maxp")
    maxp.tableVersion = 0x00010000
    for attr in ("maxTwilightPoints", "maxStorage", "maxFunctionDefs", "maxInstructionDefs",
                 "maxStackElements", "maxSizeOfInstructions", "maxComponentElements"):
        setattr(maxp, attr, 0)
    maxp.maxZones = 1
    maxp.numGlyphs = len(order)
    font["maxp"] = maxp
    for t in ("CFF ", "CFF2", "VORG"):
        if t in font:
            del font[t]
    font.sfntVersion = "\x00\x01\x00\x00"
    if "post" in font:
        font["post"].formatType = 2.0
        font["post"].extraNames = []
        font["post"].mapping = {}
        font["post"].glyphOrder = order
    return font


def fill(base: TTFont, donors: list[TTFont]) -> int:
    added: dict[int, str] = {}
    glyf, hmtx = base["glyf"], base["hmtx"]
    for donor in donors:
        bcmap, dcmap = {**base.getBestCmap(), **added}, donor.getBestCmap()
        scale = base["head"].unitsPerEm / donor["head"].unitsPerEm
        dgs = donor.getGlyphSet()
        cubic = "glyf" not in donor
        for lo, hi in RANGES:
            for cp in range(lo, hi + 1):
                if cp in bcmap or cp not in dcmap:
                    continue
                name = f"fill_{cp:05X}"
                g = _draw_tt(dgs, dcmap[cp], scale, cubic)
                glyf[name] = g
                g.recalcBounds(glyf)
                hmtx[name] = (round(donor["hmtx"][dcmap[cp]][0] * scale), getattr(g, "xMin", 0))
                added[cp] = name
                bcmap[cp] = name
    base.setGlyphOrder(glyf.glyphOrder)
    base["maxp"].numGlyphs = len(glyf.glyphOrder)
    tables = [t for t in base["cmap"].tables if t.isUnicode()]
    for t in tables:
        if t.format == 4:
            t.cmap.update({k: v for k, v in added.items() if k <= 0xFFFF})
        elif t.format == 12:
            t.cmap.update(added)
    if any(k > 0xFFFF for k in added) and not any(t.format == 12 for t in tables):
        from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
        t = CmapSubtable.newSubtable(12)
        t.platformID, t.platEncID, t.language = 3, 10, 0
        t.cmap = {**base.getBestCmap(), **added}
        base["cmap"].tables.append(t)
    return len(added)


KEEP = [(0x0020, 0x02FF), (0x0300, 0x036F), (0x0400, 0x04FF), (0x1E00, 0x1EFF), (0x2000, 0x20CF),
        (0xFB00, 0xFB06), (0xFFFD, 0xFFFD)] + RANGES


def subset(font: TTFont) -> None:
    from fontTools import subset as ftsubset

    opts = ftsubset.Options()
    # Default layout features only (kern, liga, mark, ccmp, …). "*" keeps every stylistic set and
    # character variant, and their GSUB closure drags in nearly all glyphs: Iosevka-based families
    # stayed at ~20k glyphs / 2.7 MB per style, and four such styles overran the X4 Pro's 8 MB PSRAM
    # (italic rendered blank). Default features: ~4.8k glyphs / ~570 KB, same cmap coverage.
    opts.name_IDs = ["*"]
    opts.notdef_outline = True
    opts.glyph_names = False
    opts.hinting = False  # no autohinter/bytecode use on device; drops size further
    sub = ftsubset.Subsetter(opts)
    sub.populate(unicodes=[c for lo, hi in KEEP for c in range(lo, hi + 1)])
    sub.subset(font)


def rename(font: TTFont, family: str, style: str) -> None:
    sub = {"BoldItalic": "Bold Italic"}.get(style, style)
    ps = family.replace(" ", "") + "-" + style
    keep = {0, 7, 8, 9, 11, 12, 13, 14}  # copyright, trademark, vendor, designer, urls, license
    font["name"].names = [r for r in font["name"].names if r.nameID in keep]
    for nid, s in {1: family, 2: sub, 3: f"xteiro:{ps}", 4: f"{family} {sub}".replace(" Regular", ""),
                   6: ps, 16: family, 17: sub}.items():
        font["name"].setName(s, nid, 3, 1, 0x409)


def missing(cmap: dict, chars: set[str]) -> str:
    return "".join(sorted(c for c in chars if not c.isspace() and ord(c) not in cmap))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="output family name, e.g. 'Julia Math'")
    ap.add_argument("--regular", type=Path, required=True)
    ap.add_argument("--bold", type=Path)
    ap.add_argument("--italic", type=Path)
    ap.add_argument("--bold-italic", type=Path)
    ap.add_argument("--stix-dir", type=Path, default=Path("/System/Library/Fonts/Supplemental"))
    ap.add_argument("--check", type=Path, nargs="*", default=[])
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "out" / "fonts")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--no-subset", action="store_true",
                    help="keep every glyph (default: subset to Latin/Greek/Cyrillic/punctuation/math, "
                         "which makes big fonts like Iosevka ~10x smaller and faster to stream from SD)")
    a = ap.parse_args()

    need = set(PROBE)
    for p in a.check:
        for ch in json.loads(p.read_text())["chapters"]:
            for b in ch["blocks"]:
                need |= set(b.get("text", ""))

    files = {"Regular": a.regular, "Bold": a.bold, "Italic": a.italic, "BoldItalic": a.bold_italic}
    stix_reg = TTFont(a.stix_dir / f"{STIX['Regular']}.otf")
    for style, path in files.items():
        if path is None:
            print(f"{style:10} (absent: reader synthesizes it from Regular)")
            continue
        base = TTFont(path)
        before = missing(base.getBestCmap(), need)
        print(f"{style:10} {path.name}: {len(base.getBestCmap())} chars; lacks {len(before)}: {before}")
        if a.report_only:
            continue
        to_truetype(base)
        donors = [TTFont(a.stix_dir / f"{STIX[style]}.otf")] + ([stix_reg] if style != "Regular" else [])
        n = fill(base, donors)
        if not a.no_subset:
            subset(base)
        rename(base, a.name, style)
        out = a.out / a.name / f"{a.name.replace(' ', '')}-{style}.ttf"
        out.parent.mkdir(parents=True, exist_ok=True)
        base.save(out)
        print(f"{'':10} +{n} glyphs from STIX -> {out}; still lacks: {missing(base.getBestCmap(), need) or 'nothing'}")


if __name__ == "__main__":
    main()
