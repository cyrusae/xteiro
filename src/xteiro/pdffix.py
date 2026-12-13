"""PDF text-layer repairs that happen before layout analysis.

1. Broken ToUnicode in TeX math fonts. Many TeX fonts (MathDesign, older
   AMS/CM builds) ship a ToUnicode CMap that maps each code to the code's own
   ASCII character ('2' for \\in, '9' for \\exists, 'h'/'i' for angle brackets)
   or to unrelated symbols, while the font's /Encoding /Differences carries the
   correct glyph names. For each font we derive code -> glyph name -> Unicode
   and, where it disagrees with the ToUnicode result, remap the extracted text.

2. Running heads, page numbers and watermarks: text in the top/bottom margin
   that repeats across pages (after normalising digits), or sits in a small-type
   band that recurs at the same height on many pages.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

import pymupdf
from fontTools.agl import toUnicode

# TeX / MathDesign glyph names the Adobe Glyph List doesn't know (or maps oddly).
TEX_NAMES = {
    "existential": "∃", "universal": "∀", "element": "∈", "notelement": "∉", "suchthat": "∋",
    "logicaland": "∧", "logicalor": "∨", "logicalnot": "¬", "angleleft": "⟨", "angleright": "⟩",
    "reflexsubset": "⊆", "reflexsuperset": "⊇", "propersubset": "⊂", "propersuperset": "⊃",
    "precedes": "≺", "follows": "≻", "precedesequal": "⪯", "followsequal": "⪰",
    "subsetsqequal": "⊑", "supersetsqequal": "⊒", "negationslash": "⧸",
    "lessequal": "≤", "greaterequal": "≥", "notequal": "≠", "equivalence": "≡", "approxequal": "≈",
    "similar": "∼", "arrowright": "→", "arrowleft": "←", "arrowdblright": "⇒", "arrowdblleft": "⇐",
    "arrowdblboth": "⇔", "arrowboth": "↔", "mapsto": "↦", "infinity": "∞", "emptyset": "∅",
    "intersection": "∩", "union": "∪", "minus": "−", "multiply": "×", "divide": "÷", "plusminus": "±",
    "circlemultiply": "⊗", "circleplus": "⊕", "openbullet": "◦", "bullet": "•", "periodcentered": "·",
    "dotmath": "⋅", "prime": "′", "partialdiff": "∂", "gradient": "∇", "integral": "∫", "summation": "∑",
    "product": "∏", "radical": "√", "proportional": "∝", "turnstileleft": "⊢", "turnstileright": "⊣",
    "latticetop": "⊤", "perpendicular": "⊥", "bardbl": "‖", "iotainverted": "℩",
    "bracketleftwhite": "⟦", "bracketrightwhite": "⟧", "dblbracketleft": "⟦", "dblbracketright": "⟧",
    "lscript": "ℓ", "weierstrass": "℘", "aleph": "ℵ", "vector": "⃗",
}


DROP = "\x00"  # sentinel: glyph is a drawing piece, not text


def glyph_unicode(name: str) -> str:
    """Unicode for a glyph name. Sized variants of delimiters ('parenleftbig3',
    'braceleftBigg', 'summationtext') map to the base character; pieces of
    extensible delimiters ('bracketlefttp', 'braceex') carry no text: DROP."""
    if name in TEX_NAMES:
        return TEX_NAMES[name]
    if re.search(r"(tp|ex|bt|mid)$", name) and not name.endswith(("index", "complex")):
        return DROP
    base = re.sub(r"(big+|Big+|text|display)\d*$", "", name, flags=0)
    if base != name:
        return glyph_unicode(base) or {"summation": "∑", "product": "∏", "integral": "∫",
                                       "union": "⋃", "intersection": "⋂"}.get(base, "")
    u = toUnicode(name)
    return u if u and u.isprintable() else ""


def _parse_tounicode(cmap: bytes) -> dict[int, str]:
    out: dict[int, str] = {}
    s = cmap.decode("latin-1")

    def u(h: str) -> str:
        b = bytes.fromhex(h)
        try:
            return b.decode("utf-16-be")
        except UnicodeDecodeError:
            return ""

    for block in re.findall(r"beginbfchar(.*?)endbfchar", s, re.S):
        for a, b in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]*)>", block):
            out[int(a, 16)] = u(b)
    for block in re.findall(r"beginbfrange(.*?)endbfrange", s, re.S):
        for a, b, rest in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(\[[^\]]*\]|<[0-9A-Fa-f]*>)", block):
            lo, hi = int(a, 16), int(b, 16)
            if rest.startswith("["):
                for i, h in enumerate(re.findall(r"<([0-9A-Fa-f]*)>", rest)):
                    out[lo + i] = u(h)
            else:
                base = u(rest[1:-1])
                for i in range(hi - lo + 1):
                    out[lo + i] = base[:-1] + chr(ord(base[-1]) + i) if base else ""
    return out


def _differences(doc: pymupdf.Document, xref: int) -> dict[int, str]:
    kind, val = doc.xref_get_key(xref, "Encoding")
    if kind == "xref":
        enc = int(val.split()[0])
        kind, diffs = doc.xref_get_key(enc, "Differences")
    elif kind == "dict":
        m = re.search(r"/Differences\s*\[(.*?)\]", val, re.S)
        kind, diffs = ("array", "[" + m.group(1) + "]") if m else ("null", "")
    else:
        return {}
    if kind != "array":
        return {}
    out, code = {}, 0
    for tok in re.findall(r"\d+|/[^\s/\[\]]+", diffs):
        if tok.isdigit():
            code = int(tok)
        else:
            out[code] = tok[1:]
            code += 1
    return out


class FontFixer:
    """Per-document cache: span font name -> {wrong char: right char}."""

    def __init__(self, doc: pymupdf.Document):
        self.doc = doc
        self.by_xref: dict[int, dict[str, str]] = {}
        self.big_by_xref: dict[int, set[str]] = {}  # chars that are sized/extensible delimiters
        self.fixed = Counter()
        self.delims: dict[int, list[tuple]] = defaultdict(list)  # page -> bboxes of big delimiters

    def _font_map(self, xref: int, basefont: str) -> dict[str, str]:
        if xref in self.by_xref:
            return self.by_xref[xref]
        m: dict[str, str] = {}
        diffs_name: dict[str, str] = {}
        if True:
            diffs = _differences(self.doc, xref)
            kind, tu = self.doc.xref_get_key(xref, "ToUnicode")
            if diffs and kind == "xref":
                try:
                    tomap = _parse_tounicode(self.doc.xref_stream(int(tu.split()[0])) or b"")
                except Exception:
                    tomap = {}
                for code, name in diffs.items():
                    right = glyph_unicode(name)
                    wrong = tomap.get(code, chr(code) if 32 < code < 127 else "")
                    # never touch whitespace: MuPDF synthesizes spaces between words
                    if right and wrong and len(wrong) == 1 and wrong != right and not wrong.isspace():
                        m[wrong] = right
                        diffs_name[wrong] = name
                # a remap is only safe if it's a bijection on what we saw (drops aside);
                # several sizes of one delimiter may share a base character
                real = [v for k, v in m.items() if v != DROP and not re.search(r"big|Big|text", diffs_name.get(k, ""))]
                if len(set(real)) != len(real):
                    m = {}
        self.by_xref[xref] = m
        self.big_by_xref[xref] = {w for w, n in (diffs_name.items() if m else ())
                                  if re.search(r"big|Big|(tp|ex|bt|mid)$", n)}
        return m

    def page_maps(self, page: pymupdf.Page) -> dict[str, dict[str, str]]:
        """Span font name (as MuPDF reports it: no subset tag, sometimes truncated) -> map."""
        maps: dict[str, dict[str, str]] = {}
        self._big: dict[str, set[str]] = {}
        for f in page.get_fonts(full=False):
            xref, base = f[0], f[3].split("+", 1)[-1]
            m = self._font_map(xref, base)
            if m:
                maps[base] = m
                self._big[base] = self.big_by_xref.get(xref, set())
        return maps

    def fix_rawdict(self, page: pymupdf.Page, raw: dict) -> dict:
        maps = self.page_maps(page)
        if not maps:
            return raw
        for b in raw["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    base = next((b for b in maps if b.startswith(s["font"])), None)
                    if not base:
                        continue
                    m, big = maps[base], self._big.get(base, set())
                    keep = []
                    for c in s["chars"]:
                        if c["c"] in big:  # sized/extensible delimiter: marks a display
                            self.delims[page.number].append(tuple(c["bbox"]))
                        if c["c"] in m:
                            self.fixed[(s["font"], c["c"], m[c["c"]])] += 1
                            c["c"] = m[c["c"]]
                        if c["c"] != DROP:
                            keep.append(c)
                    s["chars"] = keep
        return raw


# --------------------------------------------------------------- margins
def _norm(t: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", t.strip().lower()))


def margin_junk(doc: pymupdf.Document, body_size: float) -> dict[int, list[tuple]]:
    """page -> bboxes of lines to drop (running heads/feet, page numbers, watermarks)."""
    n = len(doc)
    cands: list[tuple[int, tuple, str, float, float]] = []  # page, bbox, norm text, size, y-key
    for pno, page in enumerate(doc):
        H = page.rect.height
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                t = "".join(s["text"] for s in l["spans"]).strip()
                if not t:
                    continue
                x0, y0, x1, y1 = l["bbox"]
                # last lines of a block that starts in the body (a caption repeated
                # on every appendix page) aren't furniture; ditto at the top
                if (y1 < 0.13 * H and b["bbox"][3] < 0.13 * H) or (y0 > 0.87 * H and b["bbox"][1] > 0.87 * H):
                    size = max(s["size"] for s in l["spans"])
                    cands.append((pno, tuple(l["bbox"]), _norm(t), size, round(y0 / 3)))
    text_pages = defaultdict(set)
    band_pages = defaultdict(set)
    for pno, bb, t, size, yk in cands:
        text_pages[t].add(pno)
        if size < body_size - 0.6:
            band_pages[yk].add(pno)
    need_text = 3 if n >= 6 else n + 1  # short papers: don't guess
    need_band = max(4, int(0.15 * n)) if n >= 12 else n + 1
    out: dict[int, list[tuple]] = defaultdict(list)
    for pno, bb, t, size, yk in cands:
        if (len(text_pages[t]) >= need_text or re.fullmatch(r"[#ivxlc.\s]+", t)
                or (size < body_size - 0.6 and len(band_pages[yk]) >= need_band)):
            out[pno].append(bb)
    return out
