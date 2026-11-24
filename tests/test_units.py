"""Fast, self-contained tests (no PDFs, no Zotero, no network)."""

from __future__ import annotations

import pytest

from conftest import FIXTURES


# ---------------------------------------------------------------- offsets
def test_visible_offsets_counts_like_firmware():
    from xteiro.build import visible_offsets

    x = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml">'
         "<head><title>Ignored title</title><style>p{}</style></head>"
         '<body>\n<h2 id="h">Títle</h2>\n<p id="a">x<sub>i</sub> ∈ <i>T</i></p>'
         '<div id="f"><img src="a.png" alt="not counted"/></div><p id="b">𝐰</p></body></html>')
    off = visible_offsets(x.encode())
    # "\n" after <body> counts (whitespace between tags is character data)
    assert off["h"] == (1, 1 + len("Títle"))  # combining accent = its own codepoint
    a0 = off["h"][1] + 1  # "\n" between </h2> and <p>
    assert off["a"] == (a0, a0 + len("xi ∈ T"))
    assert off["f"][0] == off["f"][1]  # alt text is synthetic: not counted
    assert off["b"][1] - off["b"][0] == 1  # astral char = one codepoint, not two UTF-16 units


def test_xml_safe_drops_control_codes():
    from xteiro.build import xml_safe

    assert xml_safe("ψ(h) =(1) \x1a 1if") == "ψ(h) =(1)  1if"
    assert xml_safe("tab\tnewline\n ok") == "tab\tnewline\n ok"


# ---------------------------------------------------------------- extraction helpers
def _c(ch, x0, x1, y0=0.0, y1=10.0):
    from xteiro.extract import Char

    return Char(ch, 0, (x0, y0, x1, y1))


def test_accent_folds_onto_letter_by_geometry():
    from xteiro.extract import _normalize

    # "Glavaˇs" as TeX draws it: the caron is a separate glyph sitting over the s
    chars = [_c(c, i * 5, i * 5 + 5) for i, c in enumerate("Glavas")]
    caron = _c("ˇ", 25.5, 29.5, -3, 3)
    assert "".join(c.c for c in _normalize(chars, [caron])) == "Glavaš"


def test_accent_without_precomposed_form_is_two_codepoints():
    from xteiro.extract import Para, _normalize, word_rects

    chars = _normalize([_c("b", 0, 5), _c(" ", 5, 7), _c("x", 7, 12)], [_c("ˆ", 0.5, 4.5, -3, 3)])
    p = Para("body", chars)
    assert p.text == "b̂ x"
    w = word_rects(p)
    # offsets are codepoints of p.text, so "x" starts at 3, not at char index 2
    assert [(d["s"], d["e"]) for d in w] == [(0, 2), (3, 4)]
    assert [p.text[d["s"]:d["e"]] for d in w] == ["b̂", "x"]


def test_ligatures_expand():
    from xteiro.extract import _normalize

    assert "".join(c.c for c in _normalize([_c("ﬁ", 0, 8), _c("x", 8, 12)])) == "fix"


@pytest.mark.parametrize("head,tail,keep", [
    ("cross", "lingual", True),     # real compound
    ("embed", "ding", False),       # word split
    ("differ", "ing", False),
    ("deb", "iasing", False),
])
def test_line_break_hyphens(head, tail, keep):
    from xteiro import extract

    if not extract._wordlist():
        pytest.skip("no system word list (/usr/share/dict/words); install one (e.g. wamerican)")
    extract._DOC_COMPOUNDS.clear()
    assert extract._keep_hyphen(head, tail) is keep


def test_document_compounds_override_wordlist():
    from xteiro import extract

    extract._DOC_COMPOUNDS.clear()
    extract._DOC_COMPOUNDS.add("zero-shot")
    try:
        assert extract._keep_hyphen("zero", "shot") is True
    finally:
        extract._DOC_COMPOUNDS.clear()


# ---------------------------------------------------------------- device files
def test_clipping_store_fixture():
    """Real ClippingStore v4 file written by the CrossNext simulator."""
    from xteiro.clippings import _read_store

    s = _read_store((FIXTURES / "clipping_store_v4.bin").read_bytes())
    assert s.version == 4
    assert s.title == "Metaphor Is Not All Attention Needs"
    assert s.path == "/paper.epub"
    (c,) = s.clips
    assert (c.spine, c.start, c.end) == (1, 1073, 1113)
    assert c.text == "on specific poetic devices, on a failure"
    assert c.end - c.start == len(c.text)
    kindle = (FIXTURES / "My Clippings.txt").read_text()
    assert c.text in kindle and s.title in kindle


def test_clip_key_is_stable():
    from xteiro.clippings import Clip, clip_key

    a = Clip(1, 10, 20, 111, "x", "ch", "some text")
    b = Clip(1, 10, 20, 999, "y", "other", "some text")
    assert clip_key(a) == clip_key(b)  # identity = position + text, not device id/time


# ---------------------------------------------------------------- mapping
PROV = {
    "zotero_item": "ITEM0001", "zotero_attachment": "ATT00001", "pdf": "/dev/null",
    "chapters": [{"spine_index": 2, "title": "Intro", "blocks": [
        {"id": "p1", "kind": "body", "off": 1, "end": 24, "text": "alpha beta gamma-​delta",
         "words": [{"s": 0, "e": 5, "r": [[0, 10, 10, 30, 20]]},
                   {"s": 6, "e": 10, "r": [[0, 35, 10, 55, 20]]},
                   {"s": 11, "e": 23, "r": [[0, 60, 10, 90, 20], [1, 10, 50, 40, 60]]}]},
    ]}],
}


def test_map_clip_selects_overlapping_words_per_page():
    from xteiro.clippings import Clip, map_clip, verify

    clip = Clip(2, 1 + 6, 1 + 23, 0, "id", "Intro", "beta gamma-​delta")
    assert verify(PROV, clip)
    got = map_clip(PROV, clip)
    assert [h["page"] for h in got] == [0, 1]
    assert got[0]["rects"] == [[35, 10, 55, 20], [60, 10, 90, 20]]
    assert got[1]["rects"] == [[10, 50, 40, 60]]
    # a word continued on the next page is named once, on its first page
    assert got[0]["text"] == "beta gamma-​delta" and got[1]["text"] == ""


def test_verify_rejects_text_from_another_build():
    from xteiro.clippings import Clip, verify

    assert not verify(PROV, Clip(2, 7, 11, 0, "id", "Intro", "gamm"))
    assert not verify(PROV, Clip(9, 7, 11, 0, "id", "Intro", "beta"))


# ---------------------------------------------------------------- config
def test_highlight_color(data_dir, monkeypatch):
    from xteiro import config

    for given, want in [("green", "#5fb236"), ("#A1B2C3", "#a1b2c3"), ("a1b2c3", "#a1b2c3")]:
        monkeypatch.setenv("XTEIRO_HIGHLIGHT_COLOR", given)
        config.get.cache_clear()
        assert config.get().highlight_color == want
    monkeypatch.setenv("XTEIRO_HIGHLIGHT_COLOR", "mauve")
    config.get.cache_clear()
    with pytest.raises(SystemExit):
        config.get()


def test_on_finish_validated(data_dir, monkeypatch):
    from xteiro import config

    monkeypatch.setenv("XTEIRO_ON_FINISH", "delete-everything")
    config.get.cache_clear()
    with pytest.raises(SystemExit):
        config.get()


# ---------------------------------------------------------------- Zotero -> device
def _pdf_and_prov():
    import pymupdf

    doc = pymupdf.open()
    doc.new_page(width=600, height=800)
    return doc, PROV


def _zotero_rects(doc, page, rects):
    import pymupdf

    inv = ~doc[page].transformation_matrix
    return [list(pymupdf.Rect(r) * inv) for r in rects]


def test_push_maps_zotero_rects_to_offsets():
    from xteiro.push import map_annotation

    doc, prov = _pdf_and_prov()
    # Zotero highlight over "beta" and the first half of "gamma-delta" on page 0
    ann = {"key": "ABCD1234", "page_index": 0, "rects": _zotero_rects(doc, 0, [[34, 9, 91, 21]])}
    (p,) = map_annotation(prov, doc, ann, created=7)
    assert (p.spine, p.start, p.end) == (2, 1 + 6, 1 + 23)
    assert p.text == "beta gamma-\u200bdelta"
    item = p.item()
    assert item["id"] == "z-ABCD1234" and item["start_offset"] == 7 and item["end_offset"] == 24
    # fields the firmware's decode() insists on
    for k in ("revision",) if False else ("spine", "start_page", "end_page", "pages", "start_word", "end_word",
                                           "words", "created_at", "layout_signature", "text"):
        assert k in item


def test_push_ignores_barely_touched_words():
    from xteiro.push import map_annotation

    doc, prov = _pdf_and_prov()
    ann = {"key": "K", "page_index": 0, "rects": _zotero_rects(doc, 0, [[28, 9, 40, 21]])}  # sliver of alpha, 25% of beta
    assert map_annotation(prov, doc, ann) == []
