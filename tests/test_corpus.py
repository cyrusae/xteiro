"""Real-PDF regression corpus (pytest --corpus). See tests/corpus.toml.

For each paper: build the EPUB (no Zotero needed: the Item is made from the PDF
path), then check the invariants the highlight round trip depends on:

  * every block's [off, end) in provenance equals the firmware's count of the
    chapter XHTML (build.py asserts this; a build failure fails the test)
  * every word's rects cover exactly that word's glyphs on the PDF page
    (what a Zotero highlight will visually cover)
  * the clip a device would send for a sampled span is accepted by verify() and
    maps to exactly those words' rects, with matching text
  * must / must_not strings from corpus.toml
  * reading flow: whole captions, subfigure labels kept with their figure,
    same_para / split_para pins from corpus.toml
"""

from __future__ import annotations

import json
import random
import unicodedata
import zipfile

import pymupdf
import pytest

from conftest import corpus, corpus_pdf

PAPERS = corpus()
SPANS_PER_BLOCK = 4
MIN_WORDS = 0.995  # share of words whose rects must cover exactly their glyphs


def _fold(t: str) -> str:
    """Compare text the way a reader would: ignore case, how accents are encoded
    (TeX PDFs draw them as separate spacing glyphs), ligatures and punctuation."""
    t = unicodedata.normalize("NFKD", t)
    return "".join(c for c in t.lower()
                   if unicodedata.category(c)[0] in "LN" and unicodedata.category(c) != "Lm")


class GlyphIndex:
    """What a highlight rect visually covers: PDF glyphs whose centre lies inside it."""

    def __init__(self, pdf):
        from xteiro.pdffix import FontFixer

        self.pdf, self.pages, self.fixer = pdf, {}, FontFixer(pdf)

    def under(self, page: int, r) -> str:
        if page not in self.pages:
            g = []
            raw = self.fixer.fix_rawdict(self.pdf[page], self.pdf[page].get_text("rawdict"))
            for blk in raw["blocks"]:
                for ln in blk.get("lines", []):
                    for sp in ln["spans"]:
                        for c in sp["chars"]:
                            x0, y0, x1, y1 = c["bbox"]
                            g.append((c["c"], (x0 + x1) / 2, (y0 + y1) / 2))
            self.pages[page] = g
        x0, y0, x1, y1 = r
        return "".join(c for c, cx, cy in self.pages[page] if x0 <= cx <= x1 and y0 <= cy <= y1)


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Build each available corpus paper once per test session."""
    import os

    from xteiro import config
    from xteiro.build import build
    from xteiro.zotero import Item

    root = tmp_path_factory.mktemp("corpus")
    old = os.environ.get("XTEIRO_DATA_DIR")
    os.environ["XTEIRO_DATA_DIR"] = str(root)
    config.get.cache_clear()
    out = {}
    try:
        for key, meta in PAPERS.items():
            pdf = corpus_pdf(key)
            if pdf is None:
                continue
            item = Item(key=f"T{key[1:]}", attachment_key=key, pdf=pdf, title=meta.get("title", key),
                        creators=["Test Author"])
            try:
                epub = build(key, root / "out", item=item)
                prov = json.loads((root / "cache" / key / "provenance.json").read_text())
                out[key] = (epub, prov, None)
            except Exception as e:  # reported per paper below
                out[key] = (None, None, e)
    finally:
        if old is None:
            os.environ.pop("XTEIRO_DATA_DIR", None)
        else:
            os.environ["XTEIRO_DATA_DIR"] = old
        config.get.cache_clear()
    return out


def _need(built, key):
    if key not in built:
        pytest.skip(f"{key}: PDF not available")
    epub, prov, err = built[key]
    if err:
        raise err
    return epub, prov


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_builds(built, key):
    epub, prov = _need(built, key)
    with zipfile.ZipFile(epub) as z:
        assert z.namelist()[0] == "mimetype"
        assert z.read("mimetype") == b"application/epub+zip"
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            if "text" in b:
                assert b["end"] - b["off"] == len(b["text"]), b["id"]


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_strings(built, key):
    epub, prov = _need(built, key)
    text = "\n".join(b.get("text", "") + "\n" + (b.get("alt") or "")
                     for ch in prov["chapters"] for b in ch["blocks"])
    meta = PAPERS[key]
    missing = [s for s in meta.get("must", []) if s not in text]
    present = [s for s in meta.get("must_not", []) if s in text]
    assert not missing, f"expected in text: {missing}"
    assert not present, f"must not appear: {[(s, text[max(0, text.index(s) - 30):text.index(s) + 30]) for s in present]}"


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_word_rects(built, key):
    """Every word's provenance rects cover exactly that word's glyphs in the PDF."""
    epub, prov = _need(built, key)
    idx = GlyphIndex(pymupdf.open(prov["pdf"]))
    total, bad = 0, []
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            for w in b.get("words", []):
                word = b["text"][w["s"]:w["e"]]
                if not _fold(word):
                    continue
                total += 1
                got = "".join(idx.under(pg, r) for pg, *r in w["r"])
                if _fold(got) != _fold(word):
                    bad.append((b["id"], word, got))
    rate = 1 - len(bad) / max(total, 1)
    print(f"{key}: {total - len(bad)}/{total} words covered exactly ({rate:.2%})")
    report = "\n".join(f"  {bid:6} ours={wd!r:30} pdf={g!r}" for bid, wd, g in bad[:20])
    assert rate >= MIN_WORDS, f"{len(bad)}/{total} word rects cover different glyphs:\n{report}"


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_clip_mapping(built, key):
    """A device-shaped clip for a sampled span passes verify() and maps to exactly
    the rects of the words it overlaps, page by page, with matching text."""
    from xteiro.clippings import Clip, map_clip, verify

    epub, prov = _need(built, key)
    rng = random.Random(f"xteiro:{key}")
    n = 0
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            words = b.get("words")
            if not words or "text" not in b:
                continue
            picks = [(0, len(words) - 1)]
            for _ in range(SPANS_PER_BLOCK - 1):
                i = rng.randrange(len(words))
                picks.append((i, min(len(words) - 1, i + rng.randrange(1, 12))))
            for i, j in picks:
                s, e = words[i]["s"], words[j]["e"]
                clip = Clip(ch["spine_index"], b["off"] + s, b["off"] + e, 0, "t", ch["title"], b["text"][s:e])
                assert verify(prov, clip), (b["id"], clip.text[:80])
                got = map_clip(prov, clip)
                want: dict[int, list] = {}
                for w in words[i:j + 1]:
                    for pg, *r in w["r"]:
                        want.setdefault(pg, []).append(r)
                assert {h["page"]: h["rects"] for h in got} == want, (b["id"], clip.text[:80])
                assert _fold(" ".join(h["text"] for h in got)) == _fold(clip.text), (b["id"], clip.text[:80])
                n += 1
    assert n, "no text spans sampled"


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_zotero_to_device(built, key):
    """Device clip -> Zotero rects -> back to a clip gives the same offsets
    (what a Zotero-made highlight over the same words would map to)."""
    from xteiro.clippings import Clip, map_clip, zotero_position
    from xteiro.push import _word_index, map_annotation

    epub, prov = _need(built, key)
    pdf = pymupdf.open(prov["pdf"])
    idx = _word_index(prov)
    rng = random.Random(f"z:{key}")
    n = bad = 0
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            words = b.get("words")
            if not words or "text" not in b:
                continue
            i = rng.randrange(len(words))
            jx = min(len(words) - 1, i + rng.randrange(0, 10))
            s, e = words[i]["s"], words[jx]["e"]
            clip = Clip(ch["spine_index"], b["off"] + s, b["off"] + e, 0, "t", ch["title"], b["text"][s:e])
            for h in map_clip(prov, clip):
                rects, _ = zotero_position(pdf, h["page"], h["rects"])
                got = map_annotation(prov, pdf, {"key": "K", "page_index": h["page"], "rects": rects}, _idx=idx)
                n += 1
                if len(map_clip(prov, clip)) == 1 and [(g.spine, g.start, g.end) for g in got] != [(clip.spine, clip.start, clip.end)]:
                    bad += 1
    print(f"{key}: {n - bad}/{n} round trips exact")
    tol = PAPERS[key].get("zotero_drift", 0.01)
    assert n and bad / n <= tol, f"{bad}/{n} Zotero->device mappings drifted"


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_coverage(built, key):
    """Nothing silently dropped: PDF words outside margins (running heads, page
    numbers, watermarks) and outside image regions must appear in the EPUB text
    on the same page."""
    from collections import Counter

    from xteiro.pdffix import margin_junk

    epub, prov = _need(built, key)
    pdf = pymupdf.open(prov["pdf"])
    sizes = Counter()
    for pg in pdf:
        for b in pg.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for sp in l["spans"]:
                    sizes[round(sp["size"])] += len(sp["text"])
    junk = margin_junk(pdf, float(sizes.most_common(1)[0][0]))
    # publisher furniture moved to the title page on purpose (cover sheet, masthead, sidebar)
    for pg_s, boxes in prov.get("meta_boxes", {}).items():
        junk.setdefault(int(pg_s), []).extend(boxes)
    ours: dict[int, Counter] = {}
    ours_order: dict[int, list] = {}
    regions: dict[int, list] = {}
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            if "bbox" in b:
                regions.setdefault(b["page"], []).append(b["bbox"])
            for w in b.get("words", []):
                fw = _fold(b["text"][w["s"]:w["e"]])
                ours.setdefault(w["r"][0][0], Counter())[fw] += 1
                ours_order.setdefault(w["r"][0][0], []).append(fw)
    from xteiro.pdffix import FontFixer

    fixer = FontFixer(pdf)
    total = missing = 0
    examples = []
    for pno, pg in enumerate(pdf):
        # our words in order, concatenated: PDF word boundaries differ from ours
        # around math (PDF glues "𝑀𝑡denote"; we dehyphenate), so match substrings
        have = "".join(k * n for k, n in ours.get(pno, Counter()).items())
        page_text = "".join(ours_order.get(pno, []))
        for b in fixer.fix_rawdict(pg, pg.get_text("rawdict"))["blocks"]:
            for l in b.get("lines", []):
                if abs(l["dir"][1]) > 0.1:  # rotated (arXiv sidebar): dropped on purpose
                    continue
                for word in "".join(c["c"] for sp in l["spans"] for c in sp["chars"]).split():
                    fw = _fold(word)
                    if len(fw) < 3:
                        continue
                    x0, y0, x1, y1 = l["bbox"]
                    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                    inside = lambda bb: bb[0] - 2 <= cx <= bb[2] + 2 and bb[1] - 2 <= cy <= bb[3] + 2
                    if any(inside(bb) for bb in junk.get(pno, [])) or any(inside(bb) for bb in regions.get(pno, [])):
                        continue
                    total += 1
                    if fw not in page_text and fw not in have:
                        missing += 1
                        if len(examples) < 15:
                            examples.append((pno + 1, word))
    rate = 1 - missing / max(total, 1)
    print(f"{key}: {total - missing}/{total} PDF words present ({rate:.2%})")
    assert rate >= 0.99, f"{missing}/{total} PDF words missing, e.g. {examples}"


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_no_swallowed_prose(built, key):
    """Image regions (figures, trees, displays, glosses, tables) skip the coverage
    check, so a detector that grows over ordinary text would hide it. Flag any
    region holding a long run of body-size, proportional-font running prose.
    Known-good exceptions go in corpus.toml as prose_images = [ids]."""
    from collections import Counter

    from xteiro.extract import prose_run

    epub, prov = _need(built, key)
    pdf = pymupdf.open(prov["pdf"])
    sizes = Counter()
    for pg in pdf:
        for b in pg.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for sp in l["spans"]:
                    sizes[round(sp["size"], 1)] += len(sp["text"])
    body = sizes.most_common(1)[0][0]
    allowed = set(PAPERS[key].get("prose_images", []))
    bad = []
    for ch in prov["chapters"]:
        for b in ch["blocks"]:
            if "bbox" not in b or b["id"] in allowed:
                continue
            run = prose_run(b.get("alt") or "")
            if run < 60:
                continue
            tot = mono = 0
            sz = Counter()
            for bl in pdf[b["page"]].get_text("dict", clip=pymupdf.Rect(b["bbox"]))["blocks"]:
                for l in bl.get("lines", []):
                    for sp in l["spans"]:
                        tot += len(sp["text"])
                        sz[round(sp["size"], 1)] += len(sp["text"])
                        if sp["flags"] & 8 or "Mono" in sp["font"] or "Courier" in sp["font"]:
                            mono += len(sp["text"])
            if tot and mono < 0.3 * tot and sz.most_common(1)[0][0] >= 0.9 * body:
                bad.append((b["id"], b["kind"], b["page"] + 1, run, (b.get("alt") or "")[:80]))
    assert not bad, "image regions swallowing prose (id, kind, page, run, text):\n" + "\n".join(map(str, bad))


SUBCAPTION_RE = r"\((?:[a-h]|[ivx]{1,4})\)\s"


def structure_problems(blocks: list[dict], meta: dict) -> list[str]:
    """Reading-flow defects visible in provenance blocks: captions cut short (their
    remainder lands in the body), subfigure labels set as body paragraphs, and the
    paper's same_para / split_para pins from corpus.toml."""
    import re

    probs = []
    open_ok = tuple(meta.get("open_captions", []))
    floats = [(b["page"], b["bbox"]) for b in blocks if b.get("bbox") and b["kind"] != "equation"]

    def near_float(b) -> bool:  # '(a) ...' right under/over a figure, not a numbered example
        if not b.get("words"):
            return False
        pg, x0, y0, x1, y1 = b["words"][0]["r"][0]
        return any(p == pg and min(x1, f[2]) > max(x0, f[0]) and min(abs(y0 - f[3]), abs(f[1] - y1)) < 25
                   for p, f in floats)

    for b in blocks:
        t = (b.get("text") or "").strip()
        if b["kind"] == "caption" and t and t[-1] not in ".:)!?]" and not t.startswith(open_ok):
            probs.append(f"caption cut short ({b['id']}): …{t[-70:]!r}")
        if b["kind"] == "body" and re.match(SUBCAPTION_RE, t) and len(t) < 120 and near_float(b):
            probs.append(f"subfigure label as body text ({b['id']}): {t!r}")
    paras = [b.get("text", "") for b in blocks if "text" in b]
    for a, z in meta.get("same_para", []):
        if not any(a in p and z in p for p in paras):
            probs.append(f"expected in one paragraph: {a!r} … {z!r}")
    for a, z in meta.get("split_para", []):
        if any(a in p and z in p for p in paras):
            probs.append(f"expected in different paragraphs: {a!r} / {z!r}")
    return probs


@pytest.mark.corpus
@pytest.mark.parametrize("key", list(PAPERS))
def test_structure(built, key):
    """Captions are whole, subfigure labels stay with their figure, and pinned
    sentences land in the right paragraphs (see structure_problems)."""
    epub, prov = _need(built, key)
    blocks = [b for ch in prov["chapters"] for b in ch["blocks"]]
    probs = structure_problems(blocks, PAPERS[key])
    assert not probs, f"{len(probs)} reading-flow problems:\n  " + "\n  ".join(probs[:25])
