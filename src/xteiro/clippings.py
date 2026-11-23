"""Read CrossNext highlights and map them back to PDF positions.

Two sources:
  * the structured store /.crosspoint/clippings/epub_<hash>.bin (exact chapter
    codepoint offsets; preferred)
  * My Clippings.txt (Kindle format; text only, used as a fallback/cross-check)

Usage:
  uv run python -m xteiro.clippings <sd_root>            # dry run: show mapping
  uv run python -m xteiro.clippings <sd_root> --apply    # create Zotero highlights
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pymupdf

CACHE = Path(__file__).resolve().parents[2] / "cache"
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


def find_provenance(store: Store) -> dict | None:
    for p in CACHE.glob("*/provenance.json"):
        prov = json.loads(p.read_text())
        if Path(prov["epub"]).stem == Path(store.path).stem or prov["clipping_header"].startswith(store.title):
            return prov
    return None


def map_clip(prov: dict, clip: Clip) -> list[dict]:
    """Return one highlight per PDF page: {page, rects, text}."""
    ch = next(c for c in prov["chapters"] if c["spine_index"] == clip.spine)
    by_page: dict[int, dict] = {}
    for b in ch["blocks"]:
        if "words" not in b or b["end"] <= clip.start or b["off"] >= clip.end:
            continue
        lo, hi = clip.start - b["off"], clip.end - b["off"]
        for w in b["words"]:
            if w["e"] <= lo or w["s"] >= hi:
                continue
            for pg, *r in w["r"]:
                by_page.setdefault(pg, {"page": pg, "rects": []})["rects"].append(r)
    return [by_page[k] for k in sorted(by_page)]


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


def _existing_highlights(item_key: str) -> dict[tuple[int, str], str]:
    """(page, normalized text) -> annotation key for highlights already on the item,
    so a highlight re-synced from a rebuilt EPUB doesn't get created twice."""
    r = subprocess.run(["zotero-cli", "--json", "annotations", "list", "--item-key", item_key],
                       capture_output=True, text=True)
    try:
        data = json.loads(r.stdout)["data"]
    except Exception:
        return {}
    return {(int(a["page"]), _norm(a["text"] or "")): a["annotation_key"]
            for a in data if a.get("type") == "highlight" and str(a.get("page", "")).isdigit()}


def import_clips(prov: dict, clips: list[Clip], apply: bool, log=print) -> None:
    """Map clips to PDF positions and (with apply) create Zotero highlights once each."""
    pdf = pymupdf.open(prov["pdf"])
    ledger_path = CACHE / prov["zotero_attachment"] / "imported.json"
    ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {}
    log(f"{prov['clipping_header'][:70]}  →  Zotero {prov['zotero_item']} / {prov['zotero_attachment']}")
    existing = _existing_highlights(prov["zotero_item"]) if apply else {}
    for clip in clips:
        key = clip_key(clip)
        log(f"  [{clip.spine}:{clip.start}-{clip.end}] {clip.text[:70]!r}")
        if key in ledger:
            log(f"      already imported → {', '.join(ledger[key]['annotations'])}")
            continue
        if not verify(prov, clip):
            log("      SKIP: text at these offsets differs (EPUB on device is from another build?)")
            continue
        made = []
        for h in map_clip(prov, clip):
            h["text"] = pdf_text(pdf, h["page"], h["rects"])
            log(f"      PDF p{h['page'] + 1}: {len(h['rects'])} rects  {h['text'][:70]!r}")
            same = existing.get((h["page"] + 1, _norm(h["text"])))
            if apply and same:
                log(f"      → already in Zotero as {same}; linking instead of duplicating")
                made.append(same)
                continue
            if apply:
                cmd = ["zotero-cli", "--json", "annotations", "create", "--attachment-key",
                       prov["zotero_attachment"], "--page", str(h["page"] + 1), "--text", h["text"],
                       "--tags", "xteink"]
                r = subprocess.run(cmd, capture_output=True, text=True)
                m = re.search(r"Annotation Key:\W*([A-Z0-9]{8})", r.stdout)
                ak = m.group(1) if r.returncode == 0 and m else None
                if not ak:
                    log(f"      FAILED: {(r.stdout or r.stderr).strip()[:300]}")
                    continue
                log(f"      → created {ak}")
                made.append(ak)
        if made:
            ledger[key] = {"annotations": made, "text": clip.text, "chapter": clip.chapter, "clip_id": clip.id}
            ledger_path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1))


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
