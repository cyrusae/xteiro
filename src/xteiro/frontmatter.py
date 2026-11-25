"""Publisher furniture on the first pages: cover sheets, mastheads, sidebars.

None of it is reading matter, but it's worth keeping (DOI, dates, citation),
so extract() moves it into Doc.meta and build() shows it on the title page
instead of in the text.

  * cover sheet: a page 0 that is a download/citation sheet (Taylor & Francis,
    JSTOR, ...) recognised by >= 2 telltale phrases: the whole page goes
  * on the first content page:
      - small-type lines matching metadata patterns (doi, ©, received/accepted,
        ISSN, journal homepage, correspondence, ...)
      - a sidebar: small-type lines entirely outside the horizontal span of
        the body text (Frontiers' "Edited by / Reviewed by / Citation" column)
      - images/drawings in the top band above the title (logos, mastheads)
"""

from __future__ import annotations

import re

COVER_RE = re.compile(
    # labels as printed on the sheet (with their colons), so prose that merely
    # mentions "article views" doesn't count
    r"To cite this article:|To link to this article:|Full Terms & Conditions|Terms and Conditions of (use|access)"
    r"|Download(ed)? by:|Published online:|View (supplementary material|related articles|Crossmark data)"
    r"|Submit your article to this journal|JSTOR is a not-for-profit|Your use of the JSTOR archive|Article views:")

META_RE = re.compile(
    r"\bdoi\b|https?://|www\.|©|\(c\)\s*\d{4}|\bISSN\b|\bE-?ISSN\b"
    r"|\b(Received|Accepted|Revised|Published( online)?|Available online|Article history)\b\s*[:\d(]"
    r"|\bEdited by\b|\bReviewed by\b|Specialty section|^\*?Correspondence|Corresponding author"
    r"|^Citation:|All rights reserved|Creative Commons|Open Access|open access article"
    r"|Contents lists available|journal homepage|Journal homepage|ScienceDirect|Elsevier"
    r"|\bE-?mail\b|@\w+\.\w", re.I)


def is_cover(text: str) -> bool:
    return len({m.group(0).lower() for m in COVER_RE.finditer(text)}) >= 2


def body_span(lines, body_size: float) -> tuple[float, float]:
    """x-range covered by body-size text on a page."""
    xs = [l.bbox for l in lines if l.size >= body_size - 0.5 and (l.bbox[2] - l.bbox[0]) > 60]
    if not xs:
        return (0.0, 1e9)
    return (min(b[0] for b in xs), max(b[2] for b in xs))


def meta_lines(lines, body_size: float, H: float) -> set[int]:
    """Indices of lines on the first content page that are publisher metadata."""
    x0, x1 = body_span(lines, body_size)
    out: set[int] = set()
    for i, l in enumerate(lines):
        small = l.size < body_size - 0.4
        sidebar = small and (l.bbox[2] <= x0 + 2 or l.bbox[0] >= x1 - 2)
        if sidebar or (small and META_RE.search(l.text)):
            out.add(i)
    # a sidebar run continues through lines without patterns (names, affiliations)
    side = sorted((lines[i] for i in out), key=lambda l: l.bbox[1])
    for i, l in enumerate(lines):
        if i in out or l.size >= body_size - 0.4:
            continue
        for s in side:
            same_col = abs(s.bbox[0] - l.bbox[0]) < 4 and (s.bbox[2] <= x0 + 2 or s.bbox[0] >= x1 - 2)
            if same_col and abs(s.bbox[1] - l.bbox[1]) < 3 * (l.bbox[3] - l.bbox[1]) + 6:
                out.add(i)
                break
    return out


def masthead_region(reg_bbox, lines, H: float, first_text_y: float) -> bool:
    """Image/drawing at the top of the first content page, above the title."""
    return reg_bbox[3] <= first_text_y + 2 and reg_bbox[1] < 0.3 * H
