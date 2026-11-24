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
        self.pdf, self.pages = pdf, {}

    def under(self, page: int, r) -> str:
        if page not in self.pages:
            g = []
            for blk in self.pdf[page].get_text("rawdict")["blocks"]:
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
    assert n and bad / n <= 0.01, f"{bad}/{n} Zotero->device mappings drifted"
