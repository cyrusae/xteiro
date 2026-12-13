"""Draw what the extractor decided onto the PDF itself (`xteiro layout`).

Each output block gets its line boxes outlined and tinted by kind, labelled with
its reading-order index and id. Misread captions, paragraphs glued across a
figure, or reference entries split in the wrong place are visible at a glance.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

from .extract import Doc, Figure, Para, extract

COLORS = {
    "body": (0.15, 0.35, 0.9),
    "caption": (0.95, 0.5, 0.0),
    "footnote": (0.1, 0.6, 0.2),
    "h1": (0.55, 0.1, 0.7),
    "h2": (0.55, 0.1, 0.7),
    "h3": (0.55, 0.1, 0.7),
    "figure": (0.85, 0.1, 0.1),
    "table": (0.55, 0.3, 0.1),
    "equation": (0.85, 0.0, 0.55),
}


def _line_boxes(p: Para) -> list[tuple[int, list[float]]]:
    """Merge a paragraph's glyph boxes into one box per printed line."""
    out: list[tuple[int, list[float]]] = []
    for ch in p.chars:
        if ch.bbox is None:
            continue
        x0, y0, x1, y1 = ch.bbox
        cy = (y0 + y1) / 2
        if out and out[-1][0] == ch.page:
            r = out[-1][1]
            if r[1] - 1 <= cy <= r[3] + 1 and x0 >= r[0] - 4:
                r[0], r[1], r[2], r[3] = min(r[0], x0), min(r[1], y0), max(r[2], x1), max(r[3], y1)
                continue
        out.append((ch.page, [x0, y0, x1, y1]))
    return out


def render(pdf_path: str | Path, out: Path, pages: list[int] | None = None, png_dpi: int = 0,
           doc: Doc | None = None) -> list[Path]:
    """Write an annotated copy of the PDF to `out` (and PNGs of `pages` if png_dpi).
    `pages` are 1-based. Returns the files written."""
    doc = doc or extract(str(pdf_path))
    pdf = pymupdf.open(str(pdf_path))
    labelled: set[tuple[int, str]] = set()
    for n, b in enumerate(doc.blocks):
        color = COLORS.get(b.kind, (0.4, 0.4, 0.4))
        if isinstance(b, Figure):
            boxes = [(b.page, list(b.bbox))] if b.bbox else []
        else:
            boxes = _line_boxes(b)
        prev = None
        for pg, r in boxes:
            page = pdf[pg]
            # label the block's first box on a page, and any box that doesn't follow
            # on from the previous one (where a paragraph was glued across something)
            jump = prev is not None and (prev[0] != pg or not -4 < r[1] - prev[1][3] < 2 * (r[3] - r[1]))
            prev = (pg, r)
            sh = page.new_shape()
            sh.draw_rect(pymupdf.Rect(r))
            sh.finish(color=color, fill=color, fill_opacity=0.12, width=0.6)
            sh.commit()
            if (pg, b.id) not in labelled or jump:
                label = f"{n}:{b.id} {b.kind}" if (pg, b.id) not in labelled else f"…{b.id} cont."
                labelled.add((pg, b.id))
                at = pymupdf.Point(max(r[0] - 1, 1), max(r[1] - 1.5, 6))
                bg = pymupdf.Rect(at.x, at.y - 5.5, at.x + 3.3 * len(label), at.y + 1)
                sh = page.new_shape()
                sh.draw_rect(bg)
                sh.finish(color=None, fill=(1, 1, 1), fill_opacity=0.85)
                sh.commit()
                page.insert_text(at, label, fontsize=5.5, color=color)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    written = []
    if pages and png_dpi:
        for p in pages:
            f = out.with_name(f"{out.stem}-p{p}.png")
            pdf[p - 1].get_pixmap(dpi=png_dpi).save(str(f))
            written.append(f)
    if pages:
        pdf.select([p - 1 for p in pages])
    pdf.save(str(out), garbage=3, deflate=True)
    return [out, *written]
