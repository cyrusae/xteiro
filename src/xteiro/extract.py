"""Turn a born-digital PDF into a structured document that keeps provenance.

Every character of body text keeps the page and bbox it came from, so a
highlight that comes back from the device (chapter + codepoint offsets + text)
can be mapped to exact PDF rectangles for a Zotero annotation.

Regions that can't be text on the device (display equations, tables, figures)
are rendered from the PDF as images; their extracted text is kept as alt text.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

import pymupdf

BOLD_RE = re.compile(r"Medi|Bold|Semibold|CMBX|Black", re.I)
ITAL_RE = re.compile(r"Ital|Oblique|CMMI|CMTI", re.I)
MATH_RE = re.compile(r"^(CM(MI|SY|EX|R|BX|MIB)\d|MSBM|MSAM|rsfs|eufm|stmary)", re.I)
CAPTION_RE = re.compile(r"^(Table|Figure|Fig\.|Algorithm)\s+\d+[:.]")
EQNUM_RE = re.compile(r"\(\d+[a-z]?\)\s*$")


@dataclass
class Char:
    c: str
    page: int | None  # None for synthesized spaces
    bbox: tuple[float, float, float, float] | None
    style: str = ""  # combination of "i", "b", "sub", "sup"


@dataclass
class Para:
    kind: str  # "body" | "h1" | "h2" | "h3" | "footnote" | "caption"
    chars: list[Char] = field(default_factory=list)
    id: str = ""

    @property
    def text(self) -> str:
        return "".join(ch.c for ch in self.chars)


@dataclass
class Figure:
    kind: str  # "equation" | "table" | "figure"
    page: int
    bbox: tuple[float, float, float, float]
    alt: str
    id: str = ""


@dataclass
class Doc:
    blocks: list[Para | Figure]
    body_size: float
    toc: list = field(default_factory=list)  # PDF outline: [level, title, page (1-based)]
    page_count: int = 0
    meta: list[str] = field(default_factory=list)  # publisher furniture moved off the reading path
    meta_boxes: dict = field(default_factory=dict)  # page -> [bbox] of that furniture


# --------------------------------------------------------------------------- helpers


def _style(span: dict, main_size: float, baseline: float) -> str:
    s = []
    if ITAL_RE.search(span["font"]) or span["flags"] & 2:
        s.append("i")
    if BOLD_RE.search(span["font"]) or span["flags"] & 16:
        s.append("b")
    if span["size"] < main_size * 0.85:
        oy = span["origin"][1]
        if oy < baseline - 1:
            s.append("sup")
        elif oy > baseline + 1:
            s.append("sub")
    return " ".join(s)


def _line_chars(spans: list[dict], page: int) -> list[Char]:
    main = max(spans, key=lambda s: (round(s["size"]), sum(not c["c"].isspace() for c in s["chars"])))
    main_size, baseline = main["size"], main["origin"][1]
    out: list[Char] = []
    prev_x1 = None
    accents: list[Char] = []
    for sp in spans:
        if not sp["chars"]:
            continue
        if all(c["c"] in SPACING_ACCENTS or c["c"].isspace() for c in sp["chars"]):
            # TeX places accents as separate glyphs; fold them in after spacing
            accents += [Char(c["c"], page, tuple(c["bbox"])) for c in sp["chars"] if not c["c"].isspace()]
            continue
        st = _style(sp, main_size, baseline)
        x0 = sp["chars"][0]["bbox"][0]
        if (
            prev_x1 is not None
            and x0 - prev_x1 > 0.2 * main_size
            and out
            and out[-1].c != " "
            and sp["chars"][0]["c"] != " "
        ):
            out.append(Char(" ", None, None))
        for c in sp["chars"]:
            if ord(c["c"]) < 0x20 or 0xD800 <= ord(c["c"]) <= 0xDFFF or c["c"] in "\ufffe\uffff":
                continue  # control codes from math fonts aren't text (and aren't legal XML)
            out.append(Char(c["c"], page, tuple(c["bbox"]), st))
        prev_x1 = sp["chars"][-1]["bbox"][2]
    return _normalize(out, accents)


# Spacing accents that TeX places as separate glyphs over/next to a letter.
SPACING_ACCENTS = {
    "\u02c7": "\u030c", "\u00b4": "\u0301", "`": "\u0300", "\u00a8": "\u0308",
    "\u02c6": "\u0302", "\u02dc": "\u0303", "\u00af": "\u0304", "\u02d8": "\u0306",
    "\u02d9": "\u0307", "\u00b8": "\u0327", "\u02db": "\u0328", "\u02da": "\u030a",
}
LIGATURES = {"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl"}


def _normalize(chars: list[Char], accents: list[Char] = ()) -> list[Char]:
    """Expand ligatures; fold TeX spacing accents into the letter they sit on."""
    out: list[Char] = []
    for ch in chars:
        if ch.c in LIGATURES:
            out.extend(Char(x, ch.page, ch.bbox, ch.style) for x in LIGATURES[ch.c])
        elif ch.c in SPACING_ACCENTS and ch.bbox:
            accents = [*accents, ch]  # accent inside a text span
        else:
            out.append(ch)
    for acc in accents:
        cx = (acc.bbox[0] + acc.bbox[2]) / 2
        hits = [j for j, o in enumerate(out) if o.bbox and o.c.isalpha() and o.bbox[0] - 1 <= cx <= o.bbox[2] + 1]
        if hits:
            j = min(hits, key=lambda j: abs(cx - (out[j].bbox[0] + out[j].bbox[2]) / 2))
            out[j].c = unicodedata.normalize("NFC", out[j].c + SPACING_ACCENTS[acc.c])
        else:
            out.append(acc)  # keep unexplained glyphs rather than lose text
    # a synthesized space between two letters of one word is an accent artefact
    return [c for k, c in enumerate(out)
            if not (c.c == " " and c.bbox is None and 0 < k < len(out) - 1
                    and out[k - 1].c.isalpha() and out[k + 1].c.isalpha()
                    and out[k + 1].bbox and out[k - 1].bbox and out[k + 1].bbox[0] - out[k - 1].bbox[2] < 1.0)]


def _join(a: list[Char], b: list[Char]) -> list[Char]:
    """Join two runs of text across a line break, dehyphenating 'deb- iasing'."""
    if not a:
        return list(b)
    if not b:
        return a
    if len(a) >= 2 and a[-1].c in "-­" and a[-2].c.isalpha() and b[0].c.islower():
        head = _word_before(a[:-1])
        tail = _word_after(b)
        if a[-1].c == "-" and _keep_hyphen(head, tail):
            return a + b  # real compound: "cross-|lingual"
        return a[:-1] + b
    return a + [Char(" ", None, None)] + b


# Hyphenated compounds seen mid-line in the current document (set by extract()).
_DOC_COMPOUNDS: set[str] = set()
_WORDS: set[str] | None = None


def _wordlist() -> set[str]:
    global _WORDS
    if _WORDS is None:
        try:
            _WORDS = {w.strip().lower() for w in open("/usr/share/dict/words")}
        except OSError:
            _WORDS = set()
    return _WORDS


def _word_before(chars: list[Char]) -> str:
    k = len(chars)
    while k > 0 and (chars[k - 1].c.isalpha() or chars[k - 1].c == "-"):
        k -= 1
    return "".join(c.c for c in chars[k:])


def _word_after(chars: list[Char]) -> str:
    k = 0
    while k < len(chars) and chars[k].c.isalpha():
        k += 1
    return "".join(c.c for c in chars[:k])


def _keep_hyphen(head: str, tail: str) -> bool:
    """Is 'head-' + 'tail' at a line break a real compound rather than a split word?"""
    h, t = head.lower(), tail.lower()
    if f"{h}-{t}" in _DOC_COMPOUNDS:
        return True
    if f"{h}{t}" in _DOC_COMPOUNDS:
        return False
    words = _wordlist()
    joined = (h + t).rstrip("s")
    if not words or (h + t) in words or joined in words:
        return False
    # inflectional/derivational tails are word splits ("embed-ding", "differ-ing")
    if re.fullmatch(r"(d|r|t|n|m|s)?(ing|ed|er|ers|ion|ions|ment|ments|ness|ity|ities|ly|ally|able|ible|ive|ous|ings)", t):
        return False
    last = h.rsplit("-", 1)[-1]
    return len(last) > 2 and last in words and (t in words or t.rstrip("s") in words)


def _inside(inner, outer, slack=2.0) -> bool:
    cx, cy = (inner[0] + inner[2]) / 2, (inner[1] + inner[3]) / 2
    return outer[0] - slack <= cx <= outer[2] + slack and outer[1] - slack <= cy <= outer[3] + slack


def _rect_union(rects):
    return (min(r[0] for r in rects), min(r[1] for r in rects), max(r[2] for r in rects), max(r[3] for r in rects))


# --------------------------------------------------------------------------- main


@dataclass
class Line:
    spans: list[dict]
    bbox: list[float]
    baseline: float
    size: float
    order: tuple
    col: str  # "full" | "0" | "1"

    def stats(self):
        n = bold = math = 0
        for sp in self.spans:
            k = sum(1 for c in sp["chars"] if not c["c"].isspace())
            n += k
            if BOLD_RE.search(sp["font"]) or sp["flags"] & 16:
                bold += k
            if MATH_RE.search(sp["font"]):
                math += k
        n = max(n, 1)
        return bold / n, math / n

    @property
    def text(self) -> str:
        return "".join(c["c"] for sp in sorted(self.spans, key=lambda s: s["bbox"][0]) for c in sp["chars"]).strip()


def _page_lines(page, body_size: float, fixer=None) -> list[Line]:
    W, H = page.rect.width, page.rect.height
    raw = page.get_text("rawdict")
    if fixer is not None:
        raw = fixer.fix_rawdict(page, raw)
    lines: list[Line] = []
    for bi, b in enumerate(raw["blocks"]):
        if b["type"] != 0:
            continue
        for li, l in enumerate(b["lines"]):
            if abs(l["dir"][1]) > 0.1:  # rotated text, e.g. arXiv sidebar
                continue
            spans = [s for s in l["spans"] if s["chars"]]
            if not spans or not "".join(c["c"] for s in spans for c in s["chars"]).strip():
                continue
            # baseline of the text-bearing span at the dominant size (a lone space
            # glyph can sit on a subscript's baseline)
            big = max(round(s["size"]) for s in spans)
            main = max((s for s in spans if round(s["size"]) == big),
                       key=lambda s: sum(not c["c"].isspace() for c in s["chars"]))
            x0, y0, x1, y1 = l["bbox"]
            col = "full" if (x1 - x0) > 0.6 * W else ("0" if (x0 + x1) / 2 < W / 2 else "1")
            lines.append(Line(spans, list(l["bbox"]), main["origin"][1], main["size"], (bi, li), col))
    # Columns are a property of the page, not of a line: on a one-column page a
    # short last line or an indented list line is still in the one column.
    mid = W / 2
    left = sum(1 for l in lines if l.bbox[2] < mid + 2)
    right = sum(1 for l in lines if l.bbox[0] > mid - 2)
    if not (left >= 5 and right >= 5 and min(left, right) > 0.2 * len(lines)):
        for l in lines:
            l.col = "full"

    def same_col(a: Line, b: Line) -> bool:
        return a.col == b.col or "full" in (a.col, b.col)

    def absorb(m: Line, l: Line):
        m.spans.extend(l.spans)
        m.bbox = [min(m.bbox[0], l.bbox[0]), min(m.bbox[1], l.bbox[1]), max(m.bbox[2], l.bbox[2]), max(m.bbox[3], l.bbox[3])]
        m.order = min(m.order, l.order)

    # 1. Fragments of one visual line split at font changes (same baseline).
    lines.sort(key=lambda l: (l.col, round(l.baseline), l.bbox[0]))
    merged: list[Line] = []
    for l in lines:
        m = next(
            (m for m in reversed(merged[-6:]) if same_col(m, l) and abs(m.baseline - l.baseline) < 1.5
             and abs(m.size - l.size) < 1.5
             and (l.bbox[0] - m.bbox[2] < 25 or EQNUM_RE.fullmatch(l.text))),
            None,
        )
        if m:
            absorb(m, l)
        else:
            merged.append(l)

    # 2. Sub/superscript fragments: smaller lines overlapping a bigger line.
    merged.sort(key=lambda l: l.size)
    keep: list[Line] = []
    for i, l in enumerate(merged):
        best, best_d = None, 1e9
        lc = (l.bbox[1] + l.bbox[3]) / 2
        for m in merged[i + 1:]:
            if m.size < l.size * 1.15 or not same_col(m, l):
                continue
            ov = min(l.bbox[3], m.bbox[3]) - max(l.bbox[1], m.bbox[1])
            d = abs(lc - (m.bbox[1] + m.bbox[3]) / 2)
            # fragment must straddle m's text band: top above m's baseline, bottom below m's top
            straddles = l.bbox[1] < m.baseline - 0.5 and l.bbox[3] > m.bbox[1] + 0.5
            if straddles and l.bbox[0] >= m.bbox[0] - 3 and l.bbox[2] <= m.bbox[2] + 12 and d < best_d:
                best, best_d = m, d
        if best is not None:
            absorb(best, l)
        else:
            keep.append(l)
    keep.sort(key=lambda l: l.order)
    return keep


def _regions(page) -> list[list]:
    regs: list[list] = []
    for img in page.get_image_info():
        r = list(img["bbox"])
        if (r[2] - r[0]) > 20 and (r[3] - r[1]) > 20:
            regs.append(["figure", r, []])
    try:
        for t in page.find_tables().tables:
            # a ruled box around prose (Elsevier's article-info/abstract frame) isn't a table
            txt = page.get_textbox(t.bbox)
            words = txt.split()
            digits = sum(ch.isdigit() for ch in txt) / max(len(txt), 1)
            longest = max((len(x) for x in txt.splitlines()), default=0)
            if len(words) > 80 and digits < 0.08 and longest > 60:
                continue
            regs.append(["table", list(t.bbox), []])
    except Exception:
        pass
    for r in page.cluster_drawings():
        r = list(r)
        if (r[2] - r[0]) > 40 and (r[3] - r[1]) > 25 and not any(_inside(r, q[1]) for q in regs):
            regs.append(["figure", r, []])
    return regs


_SECNUM = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")


def _smallcaps_heading(l, txt: str) -> str | None:
    """'h2'/'h3' for a numbered heading set in capitals/small caps, else None."""
    m = _SECNUM.match(txt)
    # letter-spaced caps double the length: judge length without the tracking spaces
    if not m or len(re.sub(r"(?<=\S) (?=\S)", "", txt)) > 110 or txt.rstrip().endswith((".", ",", ";")):
        return None
    letters = [c for c in txt[m.end() - 1:] if c.isalpha()]
    if len(letters) < 3 or sum(c.isupper() for c in letters) < 0.9 * len(letters):
        return None
    return "h2" if m.group(1).count(".") == 0 else "h3"


def _unspace_letters(chars: list) -> list:
    """Letter-spaced caps ('I N T R O D U C T I O N', 'O N E V E R B'): every letter is
    followed by a narrow gap; real word breaks are wider. Keep only the wide gaps."""
    gaps = []
    for k in range(1, len(chars) - 1):
        a, b = chars[k - 1], chars[k + 1]
        if chars[k].c == " " and a.bbox and b.bbox and a.c.isalpha() and b.c.isalpha():
            gaps.append(b.bbox[0] - a.bbox[2])
    if len(gaps) < 3:
        return chars
    tight = sorted(gaps)[len(gaps) // 4]  # inter-letter tracking
    out = []
    for k, ch in enumerate(chars):
        if ch.c == " " and 0 < k < len(chars) - 1:
            a, b = chars[k - 1], chars[k + 1]
            if a.bbox and b.bbox and (a.c.isalpha() or a.c in "’'") and b.c.isalpha() \
                    and (b.bbox[0] - a.bbox[2]) < tight * 1.6 + 0.3:
                continue
        out.append(ch)
    return out


_STOP = set("the a an of to in and or is are was were be been that this these those it its for on with as by "
             "from at which who not but if then than so such can could may might will would should must has have "
             "had do does did we our they their there what when where how all any some no".split())


def prose_run(t: str) -> int:
    """Longest run of tokens that read as running English (words, with function
    words every few tokens). Labels, glosses-with-tags, numbers and code break runs."""
    best = cur = since = 0
    for tok in re.findall(r"[A-Za-z’'-]+|[^\sA-Za-z]+", t):
        w = tok.lower().strip("’'-")
        if w and re.fullmatch(r"[a-z’'-]+", w):
            cur += 1
            since = 0 if w in _STOP else since + 1
            if since > 6:
                cur = since = 0
        elif not re.fullmatch(r"[,.;:()“”‘’\"!?—–-]+", tok):
            cur = since = 0
        best = max(best, cur)
    return best


def prose_box(page, bbox, body_size: float) -> bool:
    """A framed box of ordinary body-size prose (abstract frame, remark, notice):
    reading matter that must stay text. Monospace (prompts, code) and boxes
    that are mostly raster image are not."""
    R = pymupdf.Rect(bbox)
    if R.is_empty:
        return False
    img = sum((pymupdf.Rect(i["bbox"]) & R).get_area() for i in page.get_image_info())
    if img > 0.25 * R.get_area():
        return False
    tot = mono = 0
    sizes: dict[float, int] = {}
    text = []
    for bl in page.get_text("dict", clip=R)["blocks"]:
        for l in bl.get("lines", []):
            for sp in l["spans"]:
                n = len(sp["text"])
                tot += n
                if sp["flags"] & 8 or re.search(r"Mono|Courier|Code", sp["font"]):
                    mono += n
                sizes[round(sp["size"], 1)] = sizes.get(round(sp["size"], 1), 0) + n
                text.append(sp["text"])
    if tot < 200 or mono > 0.3 * tot:
        return False
    dom = max(sizes, key=sizes.get)
    return dom >= 0.9 * body_size and prose_run(" ".join(text)) >= 40


def _cluster(rects: list[tuple], gap: float) -> list[list[float]]:
    """Union-find of rects closer than `gap`; returns cluster bboxes."""
    boxes = [list(r) for r in rects]
    merged = True
    while merged:
        merged = False
        out: list[list[float]] = []
        for b in boxes:
            for o in out:
                if b[0] - gap <= o[2] and o[0] - gap <= b[2] and b[1] - gap <= o[3] and o[1] - gap <= b[3]:
                    o[0], o[1], o[2], o[3] = min(o[0], b[0]), min(o[1], b[1]), max(o[2], b[2]), max(o[3], b[3])
                    merged = True
                    break
            else:
                out.append(b)
        boxes = out
    return boxes


def _grow(box: list[float], lines: list, W: float, dx: float, dy: float) -> tuple[list[float], list[str]]:
    """Absorb short text lines (node labels, brace contents) near the drawn shape."""
    box, texts, used = list(box), [], set()
    changed = True
    while changed:
        changed = False
        for i, l in enumerate(lines):
            if i in used or (l.bbox[2] - l.bbox[0]) > W:
                continue
            x0, y0, x1, y1 = l.bbox
            if x0 >= box[0] - dx and x1 <= box[2] + dx and y0 >= box[1] - dy and y1 <= box[3] + dy:
                used.add(i)
                texts.append(l.text)
                box = [min(box[0], x0), min(box[1], y0), max(box[2], x1), max(box[3], y1)]
                changed = True
    return box, texts


def _ragged(ws) -> bool:
    """Word gaps padded out to columns: several gaps well above the line's
    narrowest (justified prose stretches all gaps about equally)."""
    ws = sorted(ws, key=lambda w: w[0])
    gaps = [b[0] - a[2] for a, b in zip(ws, ws[1:])]
    if len(gaps) < 2:
        return False
    lo = max(min(gaps), 1.0)
    return sum(g > 2.2 * lo + 2 for g in gaps) >= 2


def _gloss_regions(page) -> list[list]:
    """Interlinear glosses: consecutive lines whose words line up in columns
    (source / morpheme gloss). Reflowing them destroys the alignment, so they
    become images. Prose lines share at most their first word's x position."""
    # rows by baseline across blocks (MuPDF splits a gloss row into fragments),
    # and within one text column (a gap > 30pt separates columns)
    rowsd: dict[int, list] = {}
    for w in page.get_text("words"):
        key = next((k for k in rowsd if abs(k - w[3]) < 3), round(w[3]))
        rowsd.setdefault(key, []).append(w)
    # two-column page: plenty of text lines on each side of the centre, few crossing it
    mid = page.rect.width / 2
    tl = [l["bbox"] for b in page.get_text("dict")["blocks"] for l in b.get("lines", [])]
    left = sum(1 for b in tl if b[2] < mid)
    right = sum(1 for b in tl if b[0] > mid)
    two_col = left > 8 and right > 8 and min(left, right) > 0.3 * len(tl)
    lines = []
    for k in sorted(rowsd):
        ws = sorted(rowsd[k], key=lambda w: w[0])
        cur = [ws[0]]
        for w in ws[1:]:
            if w[0] - cur[-1][2] > 30 or (two_col and w[0] - cur[-1][2] > 8
                                           and cur[-1][2] <= mid + 4 and w[0] >= mid - 4):
                lines.append(cur)
                cur = []
            cur.append(w)
        lines.append(cur)
    # dot leaders (a printed table of contents) align too; they aren't glosses
    lines = [ws for ws in lines if sum(w[4] == "." for w in ws) < 4]
    starts = [sorted({round(w[0]) for w in ws}) for ws in lines]
    boxes = [(min(w[0] for w in ws), min(w[1] for w in ws), max(w[2] for w in ws), max(w[3] for w in ws))
             for ws in lines]
    hits = []
    for i in range(len(lines) - 1):
        a, b = starts[i], starts[i + 1]
        ba, bb = boxes[i], boxes[i + 1]
        if not (0 < bb[1] - ba[3] < 6) or len(a) < 3 or len(b) < 3:
            continue
        shared = sum(1 for x in a[1:] if any(abs(x - y) <= 1.5 for y in b[1:]))
        # aligned *identical* words = parallel list items ("1. The original ... / 2. The original ...")
        wa = {round(w[0]): w[4] for w in lines[i]}
        same = sum(1 for w in lines[i + 1] if any(abs(round(w[0]) - x) <= 1.5 and wa[x] == w[4] for x in wa))
        if same >= 0.5 * max(1, shared):
            continue
        if shared >= 3 and shared >= 0.6 * (min(len(a), len(b)) - 1) and (_ragged(lines[i]) or _ragged(lines[i + 1]) or shared >= 5):
            hits.append(i)
    regs = []
    for i in hits:
        box = [min(boxes[i][0], boxes[i + 1][0]), boxes[i][1], max(boxes[i][2], boxes[i + 1][2]), boxes[i + 1][3]]
        if regs and box[1] - regs[-1][1][3] < 14 and abs(box[0] - regs[-1][1][0]) < 60:
            r = regs[-1][1]
            regs[-1][1] = [min(r[0], box[0]), r[1], max(r[2], box[2]), max(r[3], box[3])]
        else:
            regs.append(["equation", box, []])
    # sub-examples (a)/(b) of one numbered example, separated by translation lines,
    # become one image: merge regions less than ~3 rows apart
    merged: list[list] = []
    for r in regs:
        if merged and 0 <= r[1][1] - merged[-1][1][3] < 36 and abs(r[1][0] - merged[-1][1][0]) < 80:
            m = merged[-1][1]
            merged[-1][1] = [min(m[0], r[1][0]), m[1], max(m[2], r[1][2]), max(m[3], r[1][3])]
        else:
            merged.append(r)
    regs = merged
    # the free translation line ('...') right below belongs with it; aligned
    # columns of numbers are an unruled table rather than a gloss
    for r in regs:
        txt = page.get_textbox(pymupdf.Rect(r[1]))
        if sum(c.isdigit() for c in txt) > 0.15 * max(1, sum(not c.isspace() for c in txt)):
            r[0] = "table"
        quoted = False
        for ws, bx in zip(lines, boxes):  # rows are in reading order
            t = " ".join(w[4] for w in ws)
            if r[1][1] - 1 <= bx[1] and bx[3] <= r[1][3] + 1 and bx[0] >= r[1][0] - 2:
                if t[:1] in "‘'\"“#" or "‘" in t[:3]:  # a translation already inside the region
                    quoted = not t.rstrip().endswith(("’", "'", "”", '"', ")"))
                continue
            starts_quote = t[:1] in "‘'\"“#"
            continues = quoted and bx[0] >= r[1][0] - 2 and not re.match(r"\(?[a-z0-9]{1,3}[.)]\s", t)
            if 0 <= bx[1] - r[1][3] < 6 and (starts_quote or continues):
                # translation line, or the wrapped continuation of one
                r[1] = [min(r[1][0], bx[0]), r[1][1], max(r[1][2], bx[2]), bx[3]]
                quoted = not t.rstrip().endswith(("’", "'", "”", '"', ")"))
    return regs


def _diagram_regions(page, lines: list, pieces: list[tuple]) -> list[list]:
    """Things drawn rather than written, that read as gibberish if reflowed:
    * trees (syntax trees, derivations): diagonal vector strokes + short labels
    * displays built from extensible delimiters (big braces/brackets stacked
      from pieces), e.g. a brace-grouped list of words: equation images."""
    # "short label" = clearly narrower than a full line of the text column
    widths = sorted((l.bbox[2] - l.bbox[0]) for l in lines)
    col = widths[int(len(widths) * 0.9)] if widths else page.rect.width
    W = 0.8 * col
    PW = page.rect.width
    regs = []
    diag, strokes = [], []
    for dr in page.get_drawings():
        for it in dr["items"]:
            if it[0] == "l":
                p, q = it[1], it[2]
                seg = (min(p.x, q.x), min(p.y, q.y), max(p.x, q.x), max(p.y, q.y))
                if abs(q.x - p.x) > 2 and abs(q.y - p.y) > 2:
                    diag.append(seg)
                    strokes.append(seg)
                elif abs(q.x - p.x) < 0.5 * PW:  # stems, triangle bases (not page-wide rules)
                    strokes.append(seg)
            elif it[0] == "c":  # movement arrows
                strokes.append(tuple(pymupdf.Rect(it[1], it[4]).normalize() | pymupdf.Rect(it[2], it[3]).normalize()))
    for box in _cluster(strokes, 30):
        n = sum(1 for d in diag if _inside(d, box, slack=1))
        if n >= 2:
            for _ in range(3):  # labels around the strokes (roots sit well above the first branch)
                box, texts = _grow(box, lines, W, dx=40, dy=22)
            regs.append(["figure", box, texts])
    for box in _cluster(pieces, 6):
        # A delimiter display = the text rows its pieces span (any width: a brace
        # can sit mid-sentence, "He {knows|expects} ..."). Glyph boxes overhang
        # their ink, so the vertical extent comes from those rows, not the pieces.
        # full-column lines are the surrounding paragraph, not the display
        rows = [l for l in lines if box[1] - 2 <= (l.bbox[1] + l.bbox[3]) / 2 <= box[3] + 2
                and (l.bbox[2] - l.bbox[0]) < 0.95 * col]
        if not rows:
            continue
        y0 = min(l.bbox[1] for l in rows) - 2
        y1 = max(l.bbox[3] for l in rows) + 2
        regs.append(["equation", [min([box[0]] + [l.bbox[0] for l in rows]), y0,
                                  max([box[2]] + [l.bbox[2] for l in rows]), y1], [l.text for l in rows]])
    out = []
    for b in _cluster([tuple(r[1]) for r in regs], 4):  # merge overlaps; a tree wins over a brace
        kinds = {r[0] for r in regs if _inside(r[1], b, slack=1)}
        # the example number "(64)" to the left belongs with it
        for l in lines:
            if re.fullmatch(r"\(\d+[a-z]?\)", l.text) and l.bbox[2] <= b[0] and b[1] - 4 <= l.bbox[1] <= b[3]:
                b = [min(b[0], l.bbox[0]), min(b[1], l.bbox[1]), b[2], max(b[3], l.bbox[3])]
        kind = "figure" if "figure" in kinds else "equation"
        pr = page.rect  # drawings can lie partly or wholly off the page (clipped art)
        b = [max(b[0], pr.x0), max(b[1], pr.y0), min(b[2], pr.x1), min(b[3], pr.y1)]
        if b[2] - b[0] < 8 or b[3] - b[1] < 6:
            continue
        out.append([kind, b, []])
    return out


SUBCAP_RE = re.compile(r"^\((?:[a-h]|[ivx]{1,4})\)(?:\s|$)")


def _strip(chars: list[Char]) -> list[Char]:
    i, j = 0, len(chars)
    while i < j and chars[i].c == " ":
        i += 1
    while j > i and chars[j - 1].c == " ":
        j -= 1
    return chars[i:j]


def _grow_block(lines: list[Line], start: int, taken) -> list[int]:
    """Lines set as one block with `start`: each next line directly below the last
    (at one line pitch, no paragraph gap), the same size, and within the block's left/right
    edges. Font size alone can't tell a caption from body text: many styles set
    captions at body size."""
    s = lines[start]
    group, box = [start], list(s.bbox)
    while True:
        last = lines[group[-1]]
        best, best_gap = None, 1e9
        for k, l in enumerate(lines):
            if k in taken or k in group or CAPTION_RE.match(l.text):
                continue
            # glyph boxes of consecutive lines can overlap (tall ascender/descender
            # boxes), so judge the gap by baselines: one line pitch, not a paragraph gap
            gap = l.baseline - last.baseline
            if (abs(l.size - s.size) <= 0.6 and 0.5 * s.size < gap < 1.5 * s.size and gap < best_gap
                    and l.bbox[0] >= box[0] - 3 and l.bbox[2] <= box[2] + 3):
                best, best_gap = k, gap
        if best is None:
            return group
        group.append(best)


def _caption_blocks(lines: list[Line]) -> tuple[list[list[int]], dict[int, int]]:
    """Captions as whole blocks: the 'Figure N:' line and the lines set under it."""
    caps: list[list[int]] = []
    cap_of: dict[int, int] = {}
    for i, l in enumerate(lines):
        if CAPTION_RE.match(l.text) and i not in cap_of:
            g = _grow_block(lines, i, cap_of)
            for k in g:
                cap_of[k] = len(caps)
            caps.append(g)
    return caps, cap_of


def _gather_floats(lines: list[Line], regs: list[list], caps, cap_of, body_size: float) -> list[list]:
    """Make each figure one float: captions are cut out of image regions (they stay
    text), subfigure labels '(a) ...' join the panel they label, and panels of one
    figure merge when nothing but their labels lies between them."""
    for g in caps:
        cb = _rect_union([lines[k].bbox for k in g])
        for r in regs:
            b = r[1]
            if b[0] < cb[2] and cb[0] < b[2] and b[1] < cb[3] and cb[1] < b[3]:
                if (cb[1] + cb[3]) / 2 > (b[1] + b[3]) / 2:
                    b[3] = min(b[3], cb[1] - 1)
                else:
                    b[1] = max(b[1], cb[3] + 1)
    regs = [r for r in regs if r[1][3] - r[1][1] >= 6]

    # subfigure labels just below (or above) a panel
    taken = set(cap_of)
    for i, l in enumerate(lines):
        if i in taken or not SUBCAP_RE.match(l.text) or l.size > body_size + 0.5:
            continue
        if any(_inside(l.bbox, r[1]) for r in regs):
            continue
        best, best_d = None, 22.0
        for r in regs:
            if r[0] == "equation" or min(l.bbox[2], r[1][2]) - max(l.bbox[0], r[1][0]) < 0.3 * (l.bbox[2] - l.bbox[0]):
                continue
            d = min(abs(l.bbox[1] - r[1][3]), abs(r[1][1] - l.bbox[3]))
            if d < best_d:
                best, best_d = r, d
        if best is None:
            continue
        g = _grow_block(lines, i, taken)
        taken.update(g)
        best[1] = list(_rect_union([best[1]] + [lines[k].bbox for k in g]))

    # panels of one figure: merge while the union holds no other text
    def overlaps(p, q):
        return p[0] < q[2] and q[0] < p[2] and p[1] < q[3] and q[1] < p[3]

    def contains(outer, inner):
        return outer[0] - 1 <= inner[0] and outer[1] - 1 <= inner[1] and inner[2] <= outer[2] + 1 and inner[3] <= outer[3] + 1

    cboxes = [_rect_union([lines[k].bbox for k in g]) for g in caps]

    def caption_of(r):
        """The caption directly below/above a panel: panels with different captions
        are different figures, however close (one per column, side by side)."""
        best, best_d = None, 40.0
        for ci, cb in enumerate(cboxes):
            if min(r[2], cb[2]) - max(r[0], cb[0]) < 0.3 * min(r[2] - r[0], cb[2] - cb[0]):
                continue
            d = min(abs(cb[1] - r[3]), abs(r[1] - cb[3]))
            if d < best_d:
                best, best_d = ci, d
        return best

    merged = True
    while merged:
        merged = False
        figs = [r for r in regs if r[0] == "figure"]
        pairs = []
        for x in range(len(figs)):
            for y in range(x + 1, len(figs)):
                a, b = figs[x][1], figs[y][1]
                dx = max(a[0], b[0]) - min(a[2], b[2])
                dy = max(a[1], b[1]) - min(a[3], b[3])
                ca, cb = caption_of(a), caption_of(b)
                if max(dx, dy) < 72 and (ca is None or cb is None or ca == cb):
                    pairs.append((max(dx, dy), x, y))
        for _, x, y in sorted(pairs):
            a, b = figs[x], figs[y]
            u = list(_rect_union([a[1], b[1]]))
            inner = [r for r in regs if r is not a and r is not b and overlaps(r[1], u)]
            if any(not contains(u, r[1]) for r in inner):
                continue  # would cut through another float
            parts = [a, b, *inner]
            if any(_inside(l.bbox, u, slack=0) and not any(_inside(l.bbox, p[1]) for p in parts) for l in lines):
                continue  # running text or a caption lies between them
            a[1] = u
            for r in parts[1:]:
                a[2] += r[2]
                regs.remove(r)
            merged = True
            break
    return regs


SENT_END_RE = re.compile(r"[.!?:][\"”’)\]]*$")


def _para_break(st: dict, rel: float, txt: str, body_size: float, dy: float | None, para_gap: float) -> bool:
    """Does a body line start a new paragraph? `st` describes the paragraph so far:
    its first and continuation lines' x offsets from the column edge, whether its
    last line stopped short of the right margin, and that line's text. `dy` is the
    baseline step from the previous line (None across a column, page or float)."""
    head = txt[:1]
    if (st["short"] and (SENT_END_RE.search(st["end"]) or st["cont"] is None)
            and (head.isupper() or head.isdigit() or head in "“\"‘'([•–—")):
        # last line ended a sentence before the margin (or a lone short line, like
        # an unstyled 'REFERENCES'): paragraph over
        return True
    if dy is not None and dy > para_gap:
        return True
    first, cont = st["first"], st["cont"]
    if cont is None:
        # one line so far: an indented line under a full one is a hanging indent
        return rel > first + 6 and st["short"]
    if cont > first + 3:  # hanging indent (reference entries, list items)
        return rel < cont - 3
    return rel > cont + 6  # first-line indent


def _line_pitch(doc, body_size: float) -> tuple[float, float]:
    """(line pitch, paragraph-break threshold) of the body text, from baseline
    steps between consecutive body-size lines. Styles that separate paragraphs
    with a little vertical space (NeurIPS, many preprints) show a second mode a
    few points above the line pitch; the threshold sits between the two."""
    steps: dict[float, int] = {}
    for page in doc:
        for b in page.get_text("dict")["blocks"]:
            prev = None
            for l in b.get("lines", []):
                sp = [s for s in l["spans"] if s["text"].strip()]
                if not sp:
                    continue
                main = max(sp, key=lambda s: len(s["text"]))
                if abs(main["size"] - body_size) > 0.6 or abs(l["dir"][1]) > 0.1:
                    prev = None
                    continue
                y = main["origin"][1]
                if prev is not None and 0.8 * body_size < y - prev < 2.4 * body_size:
                    k = round((y - prev) * 2) / 2
                    steps[k] = steps.get(k, 0) + 1
                prev = y
    if not steps:
        return 1.2 * body_size, 1.8 * body_size
    pitch = max(steps, key=steps.get)
    # a parskip mode: a clear peak at least 2.5pt above the pitch
    above = {k: n for k, n in steps.items() if k >= pitch + 2.5}
    if above:
        k = max(above, key=above.get)
        if above[k] >= max(5, 0.04 * steps[pitch]):
            return pitch, (pitch + k) / 2
    return pitch, pitch + 0.6 * body_size


def extract(pdf_path: str) -> Doc:
    doc = pymupdf.open(pdf_path)

    size_count: dict[int, int] = {}
    for page in doc:
        for b in page.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    size_count[round(s["size"])] = size_count.get(round(s["size"]), 0) + len(s["text"])
    body_size = float(max(size_count, key=size_count.get))

    # Compounds written with a hyphen mid-line ("cross-lingual") and unhyphenated
    # words, to arbitrate hyphens at line breaks.
    _DOC_COMPOUNDS.clear()
    for page in doc:
        for line in page.get_text("text").splitlines():
            _DOC_COMPOUNDS.update(m.lower() for m in re.findall(r"[A-Za-z]+-[A-Za-z]+(?=\W)", line))

    _, para_gap = _line_pitch(doc, body_size)

    from .pdffix import FontFixer, margin_junk

    fixer = FontFixer(doc)
    junk = margin_junk(doc, body_size)  # running heads/feet, page numbers, watermarks
    from . import frontmatter as fm

    cover = {0} if len(doc) > 1 and fm.is_cover(doc[0].get_text()) else set()
    first_content = 1 if cover else 0
    meta: list[str] = []
    meta_boxes: dict[int, list] = {}

    out: list[Para | Figure] = []
    cur: Para | None = None
    pending: list[Para | Figure] = []  # footnotes/captions/tables seen mid-paragraph
    last_line: Line | None = None
    last_page = -1

    def close():
        nonlocal cur
        if cur is not None:
            out.append(cur)
            cur = None

    def flush():
        close()
        out.extend(pending)
        pending.clear()

    for pno, page in enumerate(doc):
        W, H = page.rect.width, page.rect.height
        lines = _page_lines(page, body_size, fixer)
        drop = junk.get(pno, [])
        if drop:
            lines = [l for l in lines if not any(_inside(l.bbox, bb, slack=3) or _inside(bb, l.bbox, slack=3) for bb in drop)]
        if pno in cover:
            meta.extend(l.text for l in lines)
            meta_boxes[pno] = [list(page.rect)]
            continue
        if pno == first_content:
            mi = fm.meta_lines(lines, body_size, H)
            if mi:
                meta.extend(lines[i].text for i in sorted(mi, key=lambda i: (lines[i].bbox[0] > W / 2, lines[i].bbox[1])))
                meta_boxes.setdefault(pno, []).extend(list(lines[i].bbox) for i in mi)
                lines = [l for i, l in enumerate(lines) if i not in mi]
        regs = _regions(page)
        if pno == first_content:
            body_ys = [l.bbox[1] for l in lines if l.size >= body_size - 0.5]
            first_y = min(body_ys) if body_ys else H
            keep = []
            for r in regs:
                inner = page.get_textbox(r[1])
                if fm.masthead_region(r[1], lines, H, first_y) or len(fm.META_RE.findall(inner)) >= 2:
                    if inner.strip():
                        meta.append(" ".join(inner.split()))
                    meta_boxes.setdefault(pno, []).append(list(r[1]))
                    lines = [l for l in lines if not _inside(l.bbox, r[1])]
                else:
                    keep.append(r)
            regs = keep
        for r in _diagram_regions(page, lines, fixer.delims.get(pno, [])) + _gloss_regions(page):
            if any(_inside(r[1], q[1]) for q in regs):
                continue
            touching = [q for q in regs if _inside(q[1], r[1], slack=6) or (
                q[1][0] < r[1][2] and r[1][0] < q[1][2] and q[1][1] < r[1][3] and r[1][1] < q[1][3])]
            for q in touching:  # pieces of the same drawing found by the generic clusterer
                regs.remove(q)
                r[1] = list(_rect_union([r[1], q[1]]))
            regs.append(r)
        # framed prose (abstract box, remark, notice) is text, not a figure
        regs = [r for r in regs if r[0] != "figure" or not prose_box(page, r[1], body_size)]
        caps, cap_of = _caption_blocks(lines)
        regs = _gather_floats(lines, regs, caps, cap_of, body_size)
        cap_done: set[int] = set()
        col_x0: dict[str, float] = {}
        col_x1: dict[str, float] = {}
        col_body_bottom: dict[str, float] = {}
        for l in lines:
            if l.size >= body_size - 0.5:
                col_x0[l.col] = min(col_x0.get(l.col, 1e9), l.bbox[0])
                col_x1[l.col] = max(col_x1.get(l.col, 0), l.bbox[2])
                if l.bbox[3] < 0.94 * H:
                    col_body_bottom[l.col] = max(col_body_bottom.get(l.col, 0), l.bbox[3])
        any_x0: dict[str, float] = {}
        any_x1: dict[str, float] = {}
        for l in lines:  # a column set entirely in a smaller size (reference list)
            if 0.06 * H < l.bbox[1] < 0.94 * H:
                any_x0[l.col] = min(any_x0.get(l.col, 1e9), l.bbox[0])
                any_x1[l.col] = max(any_x1.get(l.col, 0), l.bbox[2])
        for c in any_x0:
            col_x0.setdefault(c, any_x0[c])
            col_x1.setdefault(c, any_x1[c])
        # justified columns: most full-width body lines end at the right edge, so
        # a line that stops short ends its paragraph (not so in ragged-right text)
        justified: dict[str, bool] = {}
        for c in col_x1:
            ws = [l for l in lines if l.col == c and l.size >= 0.7 * body_size
                  and l.bbox[2] - l.bbox[0] > 0.5 * (col_x1[c] - col_x0[c])]
            justified[c] = len(ws) >= 4 and sum(l.bbox[2] >= col_x1[c] - 2 for l in ws) > 0.5 * len(ws)
        float_boxes = [r[1] for r in regs] + [_rect_union([lines[k].bbox for k in g]) for g in caps]

        def float_between(a: Line, b: Line) -> bool:
            return any(a.bbox[3] - 2 <= f[1] and f[3] <= b.bbox[1] + 2
                       and min(a.bbox[2], f[2]) > max(a.bbox[0], f[0]) for f in float_boxes)

        emitted_regs: set[int] = set()
        eq: Figure | None = None

        for li, l in enumerate(lines):
            txt = l.text
            if li in cap_of:
                # a caption is emitted whole when its first line comes up; its other
                # lines never become body text or image alt text
                g = cap_of[li]
                if g not in cap_done:
                    cap_done.add(g)
                    chars: list[Char] = []
                    for k in caps[g]:
                        lc = _line_chars(sorted(lines[k].spans, key=lambda s: s["bbox"][0]), pno)
                        chars = _join(chars, _strip(lc))
                    pending.append(Para("caption", chars))
                continue
            if l.bbox[3] < 0.06 * H or l.bbox[1] > 0.94 * H or re.fullmatch(r"\d{1,4}", txt):
                continue
            ri = next((i for i, r in enumerate(regs) if _inside(l.bbox, r[1])), None)
            if ri is not None:
                regs[ri][2].append(txt)
                regs[ri][1] = list(_rect_union([regs[ri][1], l.bbox]))
                if ri not in emitted_regs:
                    emitted_regs.add(ri)
                    pending.append(Figure(regs[ri][0], pno, (), ""))
                    pending[-1].__dict__["_reg"] = regs[ri]
                continue

            boldf, mathf = l.stats()
            cx0, cx1 = col_x0.get(l.col, l.bbox[0]), col_x1.get(l.col, l.bbox[2])
            same_flow = last_line is not None and last_page == pno and last_line.col == l.col
            centered = l.bbox[0] > cx0 + 12 and l.bbox[2] < cx1 - 12
            is_eq = (EQNUM_RE.search(txt) and mathf > 0.12) or (centered and mathf > 0.3)
            if is_eq:
                if (eq is not None and eq.page == pno and out and out[-1] is eq
                        and -2 < l.bbox[1] - eq.bbox[3] < 8 and abs(l.bbox[0] - eq.bbox[0]) < 0.4 * W):
                    eq.bbox = _rect_union([eq.bbox, l.bbox])
                    eq.alt += " " + txt
                else:
                    flush()
                    eq = Figure("equation", pno, tuple(l.bbox), txt)
                    out.append(eq)
                last_line, last_page = l, pno
                continue

            chars = _line_chars(sorted(l.spans, key=lambda s: s["bbox"][0]), pno)
            while chars and chars[0].c == " ":
                chars.pop(0)
            while chars and chars[-1].c == " ":
                chars.pop()

            # Headings: bold lines, or numbered small-caps lines ("1. INTRODUCTION",
            # set as "1. I N T R O D U C T I O N" in letter-spaced small caps).
            sc = _smallcaps_heading(l, txt)
            if (not sc and cur is not None and cur.kind in ("h2", "h3") and last_line is not None
                    and last_page == pno and 0 <= l.bbox[1] - last_line.bbox[3] < 8
                    and re.fullmatch(r"(?:[A-Z’'’:,\-] ?)+", txt) and len(txt) < 120):
                cur.chars = _join(cur.chars, _unspace_letters(chars))
                last_line = l
                continue
            if (boldf > 0.9 and len(txt) < 120 and not txt.endswith(".")) or sc:
                if sc:
                    chars = _unspace_letters(chars)
                    kind = sc
                else:
                    kind = "h1" if l.size > body_size + 3 else "h2" if l.size > body_size + 0.5 else "h3"
                if (cur is not None and cur.kind in (kind, "body") and getattr(cur, "_bold", False)
                        and last_line is not None and l.bbox[1] - last_line.bbox[3] < 6):
                    cur.chars = _join(cur.chars, chars)
                    if len(cur.text) > 200:  # a bold *paragraph* (some abstracts), not a heading
                        cur.kind = "body"
                else:
                    flush()
                    cur = Para(kind, chars)
                    cur._bold = True
                last_line, last_page = l, pno
                continue

            small = l.size < body_size - 0.4
            if small and l.bbox[1] > 0.5 * H and l.bbox[1] >= col_body_bottom.get(l.col, 0) - 1:
                starts_note = bool(chars) and ("sup" in chars[0].style or chars[0].c.isdigit())
                if pending and isinstance(pending[-1], Para) and pending[-1].kind == "footnote" and not starts_note:
                    pending[-1].chars = _join(pending[-1].chars, chars)
                else:
                    pending.append(Para("footnote", chars))
                continue

            # Body text.
            rel = l.bbox[0] - cx0
            short = justified.get(l.col, False) and l.bbox[2] < cx1 - body_size
            if cur is None or cur.kind != "body" or "_x" not in cur.__dict__:
                new_para = True
            else:
                dy = l.baseline - last_line.baseline if same_flow and not float_between(last_line, l) else None
                new_para = _para_break(cur.__dict__["_x"], rel, txt, body_size, dy, para_gap)
            if new_para:
                flush()
                cur = Para("body", chars)
                cur.__dict__["_x"] = {"first": rel, "cont": None, "short": short, "end": txt}
            else:
                cur.chars = _join(cur.chars, chars)
                st = cur.__dict__["_x"]
                if st["cont"] is None:
                    st["cont"] = rel
                st["short"], st["end"] = short, txt
            last_line, last_page = l, pno

        # Finalise region figures emitted on this page.
        for blk in out + pending:
            if isinstance(blk, Figure) and "_reg" in blk.__dict__:
                reg = blk.__dict__.pop("_reg")
                blk.bbox, blk.alt = tuple(reg[1]), " ".join(reg[2])
        # Regions with no text at all (pure images / drawings).
        for i, r in enumerate(regs):
            if i not in emitted_regs:
                pending.append(Figure(r[0], pno, tuple(r[1]), ""))

    flush()
    out = _merge_equations(out)
    out = _rejoin_split_paragraphs(out)
    out = _rejoin_footnotes(out)

    np = nf = 0
    for blk in out:
        if isinstance(blk, Para):
            np += 1
            blk.id = f"p{np}"
        else:
            nf += 1
            blk.id = f"f{nf}"
    for b in out:  # alt text: drop control codes math fonts emit (not text, not legal XML)
        if isinstance(b, Figure):
            b.alt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", b.alt)
    d = Doc(out, body_size)
    d.meta = [m for m in meta if m.strip()]
    d.meta_boxes = meta_boxes
    d.toc = doc.get_toc()
    d.page_count = len(doc)
    return d


def _para_box(p: Para):
    rs = [c.bbox for c in p.chars if c.bbox]
    pg = next((c.page for c in p.chars if c.page is not None), None)
    return pg, (_rect_union(rs) if rs else None)


def _merge_equations(blocks: list) -> list:
    """Glue display-equation fragments (big operators, fraction bars, numbers,
    stray 's(BE) =' lines) into one figure per equation."""

    def as_eq(b):
        if isinstance(b, Figure):
            return (b.page, b.bbox) if b.kind == "equation" else None
        pg, box = _para_box(b)
        t = b.text.strip()
        if b.kind == "body" and box and len(t) < 70 and not t.endswith(".") and (
            EQNUM_RE.fullmatch(t) or t.endswith("=") or sum(not ch.isalnum() and not ch.isspace() for ch in t) >= 3
        ):
            return pg, box
        return None

    def close(a, b):
        (pa, ra), (pb, rb) = a, b
        if pa != pb:
            return False
        vgap = max(ra[1], rb[1]) - min(ra[3], rb[3])
        hover = min(ra[2], rb[2]) - max(ra[0], rb[0])
        return vgap < 5 and hover > -30

    out: list = []
    for b in blocks:
        e = as_eq(b)
        if e and out:
            prev = out[-1]
            pe = as_eq(prev)
            if pe and close(pe, e) and (isinstance(prev, Figure) or isinstance(b, Figure)):
                page, box = pe[0], _rect_union([pe[1], e[1]])
                alt = (prev.alt if isinstance(prev, Figure) else prev.text) + " " + (b.alt if isinstance(b, Figure) else b.text)
                out[-1] = Figure("equation", page, box, alt.strip())
                continue
        out.append(b)
    return out


def _rejoin_split_paragraphs(blocks: list) -> list:
    """A body paragraph interrupted by a column/page break, footnotes, a figure
    or a table continues in the next body paragraph if it stopped mid-sentence."""
    out: list = []
    for b in blocks:
        if isinstance(b, Para) and b.kind == "body" and b.chars and (b.chars[0].c.islower()):
            # find the last body paragraph, skipping floats (not equations / headings)
            j = len(out) - 1
            while j >= 0 and (
                (isinstance(out[j], Para) and out[j].kind in ("footnote", "caption"))
                or (isinstance(out[j], Figure) and out[j].kind != "equation")
            ):
                j -= 1
            if j >= 0:
                prev = out[j]
                if isinstance(prev, Para) and prev.kind == "body":
                    t = prev.text.rstrip()
                    if t and (t[-1] not in ".!?:" or t.endswith("-")):
                        prev.chars = _join(prev.chars, b.chars)
                        continue
        out.append(b)
    return out


def _rejoin_footnotes(blocks: list) -> list:
    """A footnote cut by a column/page break continues in the next footnote
    that starts lowercase."""
    out: list = []
    last_fn: Para | None = None
    for b in blocks:
        if isinstance(b, Para) and b.kind == "footnote":
            t = b.text.lstrip()
            marked = any(b.chars) and "sup" in b.chars[0].style
            if last_fn is not None and not marked and (
                t[:1].islower() or t[:1].isdigit() or last_fn.text.rstrip()[-1:] not in ".!?)"
            ):
                last_fn.chars = _join(last_fn.chars, b.chars)
                continue
            last_fn = b
        out.append(b)
    return out


def word_rects(para: Para) -> list[dict]:
    """Per-word provenance: plain-text offsets plus PDF rects (one per line part)."""
    words = []
    i, n = 0, len(para.chars)
    # offsets are in codepoints of para.text; a Char can be several codepoints
    # (a letter + combining accent with no precomposed form, e.g. "b̂")
    pos = [0]
    for ch in para.chars:
        pos.append(pos[-1] + len(ch.c))
    while i < n:
        if para.chars[i].c.isspace():
            i += 1
            continue
        j = i
        while j < n and not para.chars[j].c.isspace():
            j += 1
        rects: list[list] = []  # [page, x0, y0, x1, y1]
        for ch in para.chars[i:j]:
            if ch.bbox is None:
                continue
            if (
                rects
                and rects[-1][0] == ch.page
                and min(rects[-1][4], ch.bbox[3]) - max(rects[-1][2], ch.bbox[1]) > 0
                and ch.bbox[0] >= rects[-1][1] - 2
            ):
                r = rects[-1]
                r[1], r[2], r[3], r[4] = min(r[1], ch.bbox[0]), min(r[2], ch.bbox[1]), max(r[3], ch.bbox[2]), max(r[4], ch.bbox[3])
            else:
                rects.append([ch.page, *ch.bbox])
        words.append({"s": pos[i], "e": pos[j], "r": [[r[0]] + [round(v, 1) for v in r[1:]] for r in rects]})
        i = j
    return words
