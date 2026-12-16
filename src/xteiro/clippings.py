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
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import pymupdf

from . import config, telemetry
from .storage import exclusive
from .zotero import Zotero, open_revision, source_pdf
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
    if not isinstance(document, str) or not re.fullmatch(r"[0-9a-f]{32}", document):
        return None
    for p in config.get().cache.glob(f"*/builds/{document}.json"):
        return json.loads(p.read_text())
    return next((p for p in provenances() if document in (p.get("koreader_hash"), p.get("filename_hash"))), None)


def find_provenance(store: Store, sd: Path | None = None) -> dict | None:
    """Prefer the EPUB actually on the SD card, including renamed or archived builds."""
    if sd is not None:
        from .build import koreader_partial_md5

        root = sd.resolve()
        epub = (root / store.path.lstrip("/")).resolve()
        if epub.is_relative_to(root) and epub.is_file():
            digest = koreader_partial_md5(epub)
            prov = provenance_for_doc(digest)
            return prov if prov and prov.get("koreader_hash") == digest else None

    candidates = provenances()
    matches = [p for p in candidates if p["epub"] == Path(store.path).name]
    if not matches:
        header = f"{store.title} ({store.author})"
        matches = [p for p in candidates if p["clipping_header"] == header]
    if len(matches) != 1:
        return None
    prov = matches[0]
    builds = config.get().cache / prov["zotero_attachment"] / "builds"
    if any(p.stem != prov.get("koreader_hash") for p in builds.glob("*.json")):
        return None  # the file is missing and its recorded name fits several builds
    return prov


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
    seen = set()
    out = []
    for rect in map(pymupdf.Rect, rects):
        for i, word in enumerate(words):
            box = pymupdf.Rect(word[:4])
            if i not in seen and (box & rect).get_area() > 0.5 * box.get_area():
                out.append(word[4])
                seen.add(i)
    return " ".join(out)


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


def ledger_lock(prov: dict):
    return exclusive(config.get().cache / prov["zotero_attachment"] / ".ledger.lock")


def _save_ledger(path: Path, ledger: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        json.dump(ledger, tmp, ensure_ascii=False, indent=1)
    Path(tmp.name).replace(path)


def _quote(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _covered_words(words: list[pymupdf.Rect], rects) -> set[int]:
    """Identify occurrences by their index in this page's PDF word list."""
    boxes = [pymupdf.Rect(r) for r in rects]
    return {i for i, word in enumerate(words)
            if any((word & r).get_area() > 0.5 * word.get_area() for r in boxes)}


def _matching_key(page, target, texts: set[str], annotations: list[dict]) -> str | None:
    words = [pymupdf.Rect(w[:4]) for w in page.get_text("words")]
    selected = _covered_words(words, target)
    matches = []
    for ann in annotations:
        if ann["page_index"] != page.number or _quote(ann["text"]) not in texts:
            continue
        boxes = [pymupdf.Rect(r) * page.transformation_matrix for r in ann["rects"]]
        if not any(box.intersects(pymupdf.Rect(r)) for box in boxes for r in target):
            continue
        if not selected or _covered_words(words, boxes) != selected:
            raise ValueError("overlapping quotation has uncertain PDF word boundaries")
        matches.append(ann["key"])
    if len(matches) > 1:
        raise ValueError("multiple Zotero highlights cover this quotation")
    return next(iter(matches), None)


def import_clips(prov: dict, clips: list[Clip], apply: bool, log=print, *, strict=False) -> list[str]:
    """Return newly created or linked keys. Persist each successful page before continuing."""
    with telemetry.span("xteiro.clippings.import", {"zotero.attachment": prov.get("zotero_attachment"),
                                                    "xteiro.clippings": len(clips), "xteiro.apply": apply}) as s:
        keys = _import_clips(prov, clips, apply, log, strict)
        s.set_attribute("xteiro.annotations", len(keys))
        telemetry.ANNOTATIONS.add(len(keys), {"mode": "apply" if apply else "dry_run"})
        return keys


def _import_clips(prov: dict, clips: list[Clip], apply: bool, log, strict) -> list[str]:
    with ledger_lock(prov):
        z = Zotero(config.get())
        if apply:
            pdf = open_revision(prov, z)
        else:
            pdf = pymupdf.open(stream=source_pdf(prov, z), filetype="pdf")
        with pdf:
            return _import_pages(prov, clips, apply, log, pdf, z, strict)


def _import_pages(prov: dict, clips: list[Clip], apply: bool, log, pdf: pymupdf.Document, z, strict) -> list[str]:
    cfg = config.get()
    att = prov["zotero_attachment"]
    ledger_path = cfg.cache / att / "imported.json"
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
    existing = [a for a in z.annotations(att) if a["type"] == "highlight"] if apply else []
    log(f"{prov['clipping_header'][:70]}  →  Zotero {prov['zotero_item']} / {att}")
    keys = []
    for clip in clips:
        key = clip_key(clip)
        if not verify(prov, clip):
            if strict:
                raise ValueError("text at these offsets differs")
            log(f"      SKIP {clip.id}: text at these offsets differs")
            continue
        entry = ledger.get(key)
        if apply and entry is not None and clip.id:
            ids = entry.get("clip_ids", [entry.get("clip_id")])
            if clip.id not in ids:
                entry["clip_ids"] = [cid for cid in ids if cid] + [clip.id]
                _save_ledger(ledger_path, ledger)
        if entry is not None and "pages" not in entry:  # legacy ledger recorded whole clips
            log(f"      already imported → {', '.join(entry['annotations'])}")
            continue
        if entry is None:
            entry = {"annotations": [], "created": [], "pages": {}, "text": clip.text,
                     "chapter": clip.chapter, "clip_id": clip.id}
        mapped = map_clip(prov, clip)
        if not mapped:
            if strict:
                raise ValueError("selection has no mapped PDF words")
            log(f"      SKIP {clip.id}: selection has no mapped PDF words")
        for h in mapped:
            pg = h["page"]
            if str(pg) in entry["pages"]:
                continue
            page = pdf[pg]
            native = pdf_text(pdf, pg, h["rects"])
            text = h["text"] if cfg.web else native
            log(f"      PDF p{pg + 1}: {len(h['rects'])} word boxes  {text[:70]!r}")
            if not apply:
                continue
            try:
                ak = _matching_key(page, h["rects"], {_quote(h["text"]), _quote(native)}, existing)
                if ak is None:
                    if not cfg.web:
                        # The local CLI accepts only text. Refuse a search which also
                        # matches outside the selection or misses part of the selection.
                        hits = page.search_for(native) if native else []
                        words = [pymupdf.Rect(w[:4]) for w in page.get_text("words")]
                        target = _covered_words(words, h["rects"])
                        outside = any(not any(hit.intersects(words[i]) for i in target) for hit in hits)
                        if not target or outside or _covered_words(words, hits) != target:
                            raise ValueError("local text search cannot uniquely place this quote; use Web API")
                    rects, sort_index = zotero_position(pdf, pg, h["rects"])
                    ak = z.create_highlight(att, pg, rects, text, sort_index)
                    existing.append({"page_index": pg, "text": text, "rects": rects, "key": ak})
                    entry["created"].append(ak)
            except Exception as exc:
                if strict:
                    raise RuntimeError(f"PDF p{pg + 1}: {exc}") from exc
                log(f"      pending {clip.id}, PDF p{pg + 1}: {exc}")
                continue
            entry["annotations"].append(ak)
            entry["pages"][str(pg)] = ak
            ledger[key] = entry
            _save_ledger(ledger_path, ledger)
            keys.append(ak)
            log(f"      → {ak}")
    return keys


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("sd", type=Path)
    ap.add_argument("--apply", action="store_true", help="create the highlights in Zotero")
    a = ap.parse_args()

    for store in load_stores(a.sd):
        prov = find_provenance(store, a.sd)
        if not prov:
            print(f"skip (no provenance): {store.title}")
            continue
        import_clips(prov, store.clips, a.apply)
    if not a.apply:
        print("(dry run; pass --apply to write to Zotero)", file=sys.stderr)


if __name__ == "__main__":
    main()


def forget_device_clip(prov: dict, clip_id: str, apply: bool, log=print, *, strict=False) -> list[str]:
    """The device deleted clipping `clip_id`: delete the Zotero highlights xteiro
    created for it (never ones it only linked to). Returns deleted keys."""
    with ledger_lock(prov):
        return _forget_device_clip(prov, clip_id, apply, log, strict)


def _forget_device_clip(prov: dict, clip_id: str, apply: bool, log, strict) -> list[str]:
    cfg = config.get()
    ledger_path = cfg.cache / prov["zotero_attachment"] / "imported.json"
    if not ledger_path.exists():
        return []
    ledger = json.loads(ledger_path.read_text())
    hits = [k for k, e in ledger.items() if clip_id in e.get("clip_ids", [e.get("clip_id")])]
    gone = []
    errors = []
    for k in hits:
        e = ledger[k]
        mine = e.get("created", [])
        if not apply:
            log(f"device deleted {clip_id!r}: would delete Zotero {', '.join(mine) or 'nothing (linked only)'} (dry run)")
            continue
        others = [cid for cid in e.get("clip_ids", []) if cid != clip_id]
        if others:
            e["clip_ids"] = others
            e["clip_id"] = others[0]
            continue
        z = Zotero(cfg)
        remaining = []
        for ak in mine:
            # A second clip can refer to the same annotation, e.g. after a rebuild.
            owner = next((other for other_key, other in ledger.items()
                          if other_key != k and ak in other["annotations"]), None)
            if owner is not None:
                if ak not in owner.setdefault("created", []):
                    owner["created"].append(ak)
                continue
            try:
                z.delete_annotation(ak)
                gone.append(ak)
            except Exception as ex:
                errors.append(f"{ak}: {ex}")
                remaining.append(ak)
                log(f"  couldn't delete {ak}: {ex}")
        log(f"device deleted {e['text'][:50]!r}: deleted Zotero {', '.join(gone) or 'nothing'}"
            + (f"; kept linked {', '.join(set(e['annotations']) - set(mine))}" if set(e["annotations"]) - set(mine) else ""))
        if remaining:
            e["created"] = remaining
            e["annotations"] = [ak for ak in e["annotations"] if ak not in gone]
        else:
            del ledger[k]
    if apply and hits:
        _save_ledger(ledger_path, ledger)
    if strict and errors:
        raise RuntimeError(", ".join(errors))
    return gone
