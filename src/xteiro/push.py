"""Zotero -> device: turn PDF annotations into CrossNext clippings.

The reverse of clippings.map_clip(). A Zotero highlight/underline is a page index
plus rectangles in PDF user space; provenance has every EPUB word's PDF rects.
The words whose box is mostly covered by the annotation's rects become a clip
(spine, start/end chapter offsets). CrossNext draws a clipping that carries
start/end offsets purely from those offsets (clippingContainsWord in
ClippingStore.h), so the layout fields can be placeholders.

Which annotations are sent:
  * highlights and underlines with rectangles on the book's PDF attachment
  * not ones that came from the device (their keys are in the import ledger)
  * not ones whose words aren't in the EPUB (figures, tables, equations-as-images)
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import pymupdf

from . import config
from .zotero import Zotero, open_revision

ID_PREFIX = "z-"  # clipping ids we mint for Zotero annotations ("z-<annotation key>")
COVER = 0.5  # share of a word's box an annotation must cover to include the word
MAX_TEXT = 4000  # CLIPPING_TEXT_MAX is 4 KiB of UTF-8


@dataclass
class Push:
    annotation: str
    spine: int
    start: int
    end: int
    text: str
    chapter: str
    created: int

    @property
    def id(self) -> str:
        return ID_PREFIX + self.annotation

    def item(self) -> dict:
        """A clipping-sync item the device's decode() accepts (ClippingSync.cpp)."""
        text = self.text.encode()[:MAX_TEXT].decode(errors="ignore") or "…"
        return {"id": self.id, "spine": self.spine, "start_offset": self.start, "end_offset": self.end,
                "start_page": 0, "end_page": 0, "pages": 0, "start_word": 0, "end_word": 0, "words": 0,
                "layout_signature": 0, "created_at": self.created, "chapter": self.chapter[:47], "text": text}


def _overlap(a, b) -> float:
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0.0


def _word_index(prov: dict) -> dict[int, list[tuple]]:
    """page -> [(rect, chapter_idx, block_idx, word_idx)]"""
    idx: dict[int, list[tuple]] = {}
    for ci, ch in enumerate(prov["chapters"]):
        for bi, b in enumerate(ch["blocks"]):
            for wi, w in enumerate(b.get("words", [])):
                for pg, *r in w["r"]:
                    idx.setdefault(pg, []).append((r, ci, bi, wi))
    return idx


def map_annotation(prov: dict, pdf: pymupdf.Document, ann: dict, created: int = 0,
                   _idx: dict | None = None) -> list[Push]:
    """Annotation -> one Push per chapter it touches (usually one)."""
    page = ann["page_index"]
    if page >= len(pdf):
        return []
    m = pdf[page].transformation_matrix  # PDF user space (bottom-left) -> MuPDF (top-left)
    rects = [tuple(pymupdf.Rect(r) * m) for r in ann["rects"]]
    idx = _idx if _idx is not None else _word_index(prov)
    hits: dict[tuple, float] = {}
    for r, ci, bi, wi in idx.get(page, []):
        area = max((r[2] - r[0]) * (r[3] - r[1]), 1e-6)
        cov = sum(_overlap(r, a) for a in rects) / area
        if cov >= COVER:
            hits[(ci, bi, wi)] = max(hits.get((ci, bi, wi), 0), cov)
    out = []
    for ci in sorted({k[0] for k in hits}):
        ch = prov["chapters"][ci]
        keys = sorted(k for k in hits if k[0] == ci)
        (_, b0, w0), (_, b1, w1) = keys[0], keys[-1]
        start = ch["blocks"][b0]["off"] + ch["blocks"][b0]["words"][w0]["s"]
        end = ch["blocks"][b1]["off"] + ch["blocks"][b1]["words"][w1]["e"]
        parts = []
        for bi in range(b0, b1 + 1):
            b = ch["blocks"][bi]
            if "text" not in b:
                continue
            lo, hi = max(start - b["off"], 0), min(end - b["off"], len(b["text"]))
            if hi > lo:
                parts.append(b["text"][lo:hi])
        out.append(Push(ann["key"], ch["spine_index"], start, end, " ".join(parts), ch["title"], created))
    return out


def from_device(prov: dict) -> set[str]:
    """Annotation keys that were created from device highlights (don't echo them back)."""
    p = config.get().cache / prov["zotero_attachment"] / "imported.json"
    if not p.exists():
        return set()
    return {k for e in json.loads(p.read_text()).values() for k in e.get("annotations", [])}


def zotero_clips(prov: dict, annotations: list[dict]) -> tuple[list[Push], list[dict]]:
    """Map every eligible annotation; returns (pushes, unmappable annotations)."""
    import time

    skip = from_device(prov)
    with open_revision(prov, Zotero()) as pdf:
        idx = _word_index(prov)
        pushes, missed = [], []
        for a in annotations:
            if a["key"] in skip:
                continue
            created = int(time.time())
            got = map_annotation(prov, pdf, a, created, _idx=idx)
            if got:
                pushes += got
            else:
                missed.append(a)
    return pushes, missed
