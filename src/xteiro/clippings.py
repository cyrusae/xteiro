"""Read CrossNext highlights and map them back to PDF positions.

Two sources:
  * the structured store /.crosspoint/clippings/epub_<hash>.bin (exact chapter
    codepoint offsets; preferred)
  * My Clippings.txt (Kindle format; text only, used as a fallback/cross-check)

Usage:
  xteiro import-sd <sd_root>            # dry run: show mapping
  xteiro import-sd <sd_root> --apply    # create Zotero highlights
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from . import config
from .zotero import Zotero
TITLE_MAX = 48  # CLIPPING_CHAPTER_TITLE_MAX in src/ClippingStore.h


@dataclass
class Clip:
    spine: int
    start: int  # chapter codepoint offset (inclusive)
    end: int  # exclusive
    timestamp: int
    id: str
    chapter: str
    text: str


@dataclass
class Store:
    version: int
    title: str
    author: str
    path: str
    clips: list[Clip]


def _read_store(data: bytes) -> Store:
    """Parse ClippingStore v4 (src/ClippingStore.cpp saveToFile)."""
    pos = 0

    def take(fmt: str):
        nonlocal pos
        v = struct.unpack_from("<" + fmt, data, pos)
        pos += struct.calcsize("<" + fmt)
        return v if len(v) > 1 else v[0]

    def string() -> str:
        nonlocal pos
        n = take("I")
        s = data[pos : pos + n].decode("utf-8", "replace")
        pos += n
        return s

    version = take("B")
    if version != 4:
        raise ValueError(f"unsupported clipping store version {version}")
    count = take("H")
    title, author, path = string(), string(), string()
    clips = []
    for _ in range(count):
        spine, _sp, _ep, _pc, _sw, _ew, _wc, _para = take("8H")
        ts, _layout, start, end = take("4I")
        _rev = take("Q")
        _pending = take("B")
        cid = data[pos : pos + 65].split(b"\0", 1)[0].decode()
        pos += 65
        chapter = data[pos : pos + TITLE_MAX].split(b"\0", 1)[0].decode("utf-8", "replace")
        pos += TITLE_MAX
        tlen = take("H")
        text = data[pos : pos + tlen].decode("utf-8", "replace")
        pos += tlen
        clips.append(Clip(spine, start, end, ts, cid, chapter, text))
    return Store(version, title, author, path, clips)


def load_stores(sd: Path) -> list[Store]:
    return [_read_store(p.read_bytes()) for p in sorted((sd / ".crosspoint" / "clippings").glob("epub_*.bin"))]


def provenances() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(config.get().cache.glob("*/provenance.json"))]


def provenance_for_doc(document: str) -> dict | None:
    """Match a CrossNext document id to a built book. The binary hash identifies one
    exact build (older builds are kept under cache/<att>/builds/); the filename hash
    falls back to the latest build of that book."""
    for p in config.get().cache.glob(f"*/builds/{document}.json"):
        return json.loads(p.read_text())
    return next((p for p in provenances() if document in (p.get("koreader_hash"), p.get("filename_hash"))), None)


def find_provenance(store: Store) -> dict | None:
    for prov in provenances():
        if Path(prov["epub"]).stem == Path(store.path).stem or prov["clipping_header"].startswith(store.title):
            return prov
    return None


def map_clip(prov: dict, clip: Clip) -> list[dict]:
    """One highlight per PDF page: {page, rects, text}. `text` is our own
    (clean: accents composed, words rejoined) text of the words on that page."""
    ch = next(c for c in prov["chapters"] if c["spine_index"] == clip.spine)
    by_page: dict[int, dict] = {}
    for b in ch["blocks"]:
        if "words" not in b or b["end"] <= clip.start or b["off"] >= clip.end:
            continue
        lo, hi = clip.start - b["off"], clip.end - b["off"]
        for w in b["words"]:
            if w["e"] <= lo or w["s"] >= hi:
                continue
            word = b.get("text", "")[w["s"]:w["e"]]
            for n, (pg, *r) in enumerate(w["r"]):
                h = by_page.setdefault(pg, {"page": pg, "rects": [], "words": []})
                h["rects"].append(r)
                if n == 0:  # a word hyphenated across pages is named once, on its first page
                    h["words"].append(word)
    out = []
    for k in sorted(by_page):
        h = by_page[k]
        h["text"] = " ".join(h.pop("words"))
        out.append(h)
    return out


def _norm(t: str) -> str:
    return "".join(ch for ch in t.lower() if ch.isalnum())


def verify(prov: dict, clip: Clip) -> bool:
    """Does this provenance (i.e. this EPUB build) contain the clip's text at its offsets?"""
    ch = next((c for c in prov["chapters"] if c["spine_index"] == clip.spine), None)
    if ch is None:
        return False
    got = []
    for b in ch["blocks"]:
        if "text" in b and b["end"] > clip.start and b["off"] < clip.end:
            got.append(b["text"][max(0, clip.start - b["off"]) : clip.end - b["off"]])
    return _norm(" ".join(got)) == _norm(clip.text)


def clip_key(clip: Clip) -> str:
    return f"{clip.spine}:{clip.start}-{clip.end}:{hashlib.sha1(clip.text.encode()).hexdigest()[:8]}"


def pdf_text(pdf: pymupdf.Document, page: int, rects: list[list[float]]) -> str:
    """Text of the PDF text layer under the given word rects, in order."""
    words = pdf[page].get_text("words")
    out = []
    for r in rects:
        R = pymupdf.Rect(r)
        out += [w[4] for w in words if pymupdf.Rect(w[:4]).intersects(R)
                and (pymupdf.Rect(w[:4]) & R).get_area() > 0.5 * pymupdf.Rect(w[:4]).get_area()]
    # de-duplicate consecutive repeats (a word split into several rects)
    dedup = [w for i, w in enumerate(out) if i == 0 or w != out[i - 1]]
    return " ".join(dedup)


def _line_rects(rects: list[list[float]]) -> list[list[float]]:
    """Merge word boxes that sit on the same text line into one box per line."""
    out: list[list[float]] = []
    for r in sorted(rects, key=lambda r: (round(r[1]), r[0])):
        if out and min(out[-1][3], r[3]) - max(out[-1][1], r[1]) > 0.5 * (r[3] - r[1]) and r[0] - out[-1][2] < 8:
            o = out[-1]
            o[0], o[1], o[2], o[3] = min(o[0], r[0]), min(o[1], r[1]), max(o[2], r[2]), max(o[3], r[3])
        else:
            out.append(list(r))
    return out


def zotero_position(pdf: pymupdf.Document, page: int, rects: list[list[float]]) -> tuple[list[list[float]], str]:
    """Convert MuPDF (top-left origin) rects to Zotero's PDF user-space rects and a sort index."""
    pg = pdf[page]
    inv = ~pg.transformation_matrix
    zr = []
    for r in _line_rects(rects):
        R = pymupdf.Rect(r) * inv
        zr.append([R.x0, R.y0, R.x1, R.y1])
    first = min(rects, key=lambda r: (r[1], r[0]))
    words = pg.get_text("words")
    offset = next((i for i, w in enumerate(words) if pymupdf.Rect(w[:4]).intersects(pymupdf.Rect(first))), 0)
    chars = sum(len(w[4]) + 1 for w in words[:offset])
    top = int(first[1])
    return zr, f"{page:05d}|{chars:06d}|{top:05d}"


def import_clips(prov: dict, clips: list[Clip], apply: bool, log=print) -> list[str]:
    """Map clips to PDF positions and (with apply) create Zotero highlights once each.
    Returns the annotation keys created or linked."""
    cfg = config.get()
    z = Zotero(cfg)
    pdf = pymupdf.open(prov["pdf"])
    att = prov["zotero_attachment"]
    ledger_path = cfg.cache / att / "imported.json"
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
    log(f"{prov['clipping_header'][:70]}  →  Zotero {prov['zotero_item']} / {att}")
    existing = {(h["page"], _norm(h["text"])): h["key"] for h in z.highlights(att)} if apply else {}
    keys: list[str] = []
    for clip in clips:
        key = clip_key(clip)
        log(f"  [{clip.spine}:{clip.start}-{clip.end}] {clip.text[:70]!r}")
        if key in ledger:
            log(f"      already imported → {', '.join(ledger[key]['annotations'])}")
            continue
        if not verify(prov, clip):
            log("      SKIP: text at these offsets differs (EPUB on device is from another build?)")
            continue
        made, created = [], []
        for h in map_clip(prov, clip):
            # Web API: our text (clean, includes math the text layer garbles);
            # local zotero-cli places by searching the page, so it needs the text layer's version
            text = h["text"] if cfg.web else pdf_text(pdf, h["page"], h["rects"])
            log(f"      PDF p{h['page'] + 1}: {len(h['rects'])} word boxes  {text[:70]!r}")
            if not apply:
                continue
            same = existing.get((h["page"] + 1, _norm(text)))
            if same:
                log(f"      → already in Zotero as {same}; linking instead of duplicating")
                made.append(same)
                continue
            rects, sort_index = zotero_position(pdf, h["page"], h["rects"])
            try:
                ak = z.create_highlight(att, h["page"], rects, text, sort_index)
            except Exception as e:  # keep going; the clip stays un-ledgered and is retried next sync
                log(f"      FAILED: {e}")
                continue
            log(f"      → created {ak}")
            made.append(ak)
            created.append(ak)
        if made:
            # "created" = made by xteiro (safe to delete later); linked pre-existing ones are not
            ledger[key] = {"annotations": made, "created": created, "text": clip.text, "chapter": clip.chapter,
                           "clip_id": clip.id}
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1))
            keys += made
    return keys


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sd", type=Path)
    ap.add_argument("--apply", action="store_true", help="create the highlights in Zotero")
    a = ap.parse_args()

    for store in load_stores(a.sd):
        prov = find_provenance(store)
        if not prov:
            print(f"skip (no provenance): {store.title}")
            continue
        import_clips(prov, store.clips, a.apply)
    if not a.apply:
        print("(dry run; pass --apply to write to Zotero)", file=sys.stderr)


if __name__ == "__main__":
    main()


def forget_device_clip(prov: dict, clip_id: str, apply: bool, log=print) -> list[str]:
    """The device deleted clipping `clip_id`: delete the Zotero highlights xteiro
    created for it (never ones it only linked to). Returns deleted keys."""
    cfg = config.get()
    ledger_path = cfg.cache / prov["zotero_attachment"] / "imported.json"
    if not ledger_path.exists():
        return []
    ledger = json.loads(ledger_path.read_text())
    hits = [k for k, e in ledger.items() if e.get("clip_id") == clip_id]
    gone = []
    for k in hits:
        e = ledger[k]
        mine = e.get("created", [])
        if not apply:
            log(f"device deleted {clip_id!r}: would delete Zotero {', '.join(mine) or 'nothing (linked only)'} (dry run)")
            continue
        z = Zotero(cfg)
        for ak in mine:
            try:
                z.delete_annotation(ak)
                gone.append(ak)
            except Exception as ex:
                log(f"  couldn't delete {ak}: {ex}")
        log(f"device deleted {e['text'][:50]!r}: deleted Zotero {', '.join(gone) or 'nothing'}"
            + (f"; kept linked {', '.join(set(e['annotations']) - set(mine))}" if set(e["annotations"]) - set(mine) else ""))
        del ledger[k]
    if apply and hits:
        ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1))
    return gone
