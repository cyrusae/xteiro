"""Build a device-friendly EPUB + provenance sidecar for one Zotero PDF attachment.

Usage: uv run python -m xteiro.build <attachment_key> [--out out/]

Outputs:
  out/<Short title> - <Author> [<KEY>].epub
  cache/<attachment_key>/provenance.json   (chapter -> paragraph -> word -> PDF rects)
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import io
import json
import re
import uuid
import zipfile
from pathlib import Path

import pymupdf

from .zotero import Item, Zotero, file_md5
from .extract import Doc, Figure, Para, extract, word_rects

from . import config, cover

# Glyph ranges in CrossNext's built-in reader fonts (lib/EpdFont/scripts/fontconvert.py).
BUILTIN_RANGES = [
    (0x0000, 0x017F), (0x018F, 0x018F), (0x01A0, 0x01A1), (0x01AF, 0x01B0), (0x01C4, 0x021F),
    (0x0259, 0x0259), (0x0300, 0x036F), (0x0400, 0x04FF), (0x1EA0, 0x1EF9), (0x2000, 0x206F),
    (0x2070, 0x209F), (0x20A0, 0x20CF), (0x2190, 0x21FF), (0x2200, 0x22FF),
]

# Rendering: device panel is 480x800; body text in images should roughly match reader text.
EQ_ZOOM = 2.0
FIG_MAX_W = 960  # px; device scales down, keep enough detail for tables

CSS = """\
body { margin: 0; }
h1 { font-size: 1.4em; text-align: center; margin: 0.5em 0; }
h2 { font-size: 1.2em; margin: 1em 0 0.3em; }
h3 { font-size: 1.05em; margin: 0.8em 0 0.2em; }
p { margin: 0 0 0.6em; }  /* alignment left to the reader setting (Left suits monospace) */
p.meta { text-align: center; font-style: italic; margin: 0; }
div.pubmeta { margin-top: 2em; font-size: 0.75em; }
p.pubmeta { margin: 0.2em 0; text-indent: 0; }
p.fn, p.cap { font-size: 0.85em; }
p.fn { margin-left: 1em; }
hr.fn { width: 30%; margin: 1em 0 0.5em; text-align: left; }
div.eq, div.fig { text-align: center; margin: 0.4em 0; }
img { max-width: 100%; }
div.rot { page-break-before: always; page-break-after: always; margin: 0; }
"""


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml_safe(t: str) -> str:
    """Drop characters XML 1.0 forbids (PDF math fonts emit control codes)."""
    return _XML_BAD.sub("", t)


NON_VISIBLE = {"head", "style", "script", "title", "rp"}


def visible_offsets(xhtml_bytes: bytes) -> dict[str, tuple[int, int]]:
    """Mirror CrossNext's ChapterHtmlSlimParser offset accounting: every codepoint
    of XML character data inside <body>, outside head/style/script/title/rp,
    counts (whitespace between tags included; image alt text does not).
    Returns {element id: (start, end)} in chapter codepoints."""
    from xml.parsers import expat

    pos = 0
    in_body = False
    hidden = 0
    stack: list[str | None] = []
    spans: dict[str, list[int]] = {}

    def start(name, attrs):
        nonlocal in_body, hidden
        local = name.rsplit(" ", 1)[-1]
        if local == "body":
            in_body = True
        if in_body and (hidden or local in NON_VISIBLE):
            hidden += 1
        eid = attrs.get("id")
        stack.append(eid)
        if eid:
            spans[eid] = [pos, pos]

    def end(name):
        nonlocal in_body, hidden
        local = name.rsplit(" ", 1)[-1]
        eid = stack.pop()
        if eid:
            spans[eid][1] = pos
        if hidden:
            hidden -= 1
        if local == "body":
            in_body = False

    def chars(data):
        nonlocal pos
        if in_body and not hidden:
            pos += len(data)  # Python str length == codepoints

    p = expat.ParserCreate(namespace_separator=" ")
    p.StartElementHandler, p.EndElementHandler, p.CharacterDataHandler = start, end, chars
    p.Parse(xhtml_bytes, True)
    return {k: (v[0], v[1]) for k, v in spans.items()}


def koreader_partial_md5(path: Path) -> str:
    """KOReader/CrossNext 'binary' document id: MD5 over 1 KiB chunks at offsets
    0 and 1024 << 2i for i = 0..10 (lib/KOReaderSync/KOReaderDocumentId.cpp)."""
    data = path.read_bytes()
    md5 = hashlib.md5()
    for i in range(-1, 11):
        off = 0 if i < 0 else 1024 << (2 * i)
        if off >= len(data):
            continue
        md5.update(data[off : off + 1024])
    return md5.hexdigest()


def unsupported(text: str) -> set[str]:
    return {c for c in text if not any(a <= ord(c) <= b for a, b in BUILTIN_RANGES)}


def para_html(p: Para) -> str:
    """Inline HTML for a paragraph. Visible text == p.text exactly, so that
    device codepoint offsets line up with our char indices."""
    out, cur = [], None
    for ch in p.chars:
        st = ch.style if ch.c != " " else (cur or "")
        if st != cur:
            if cur:
                out.append(_close(cur))
            if st:
                out.append(_open(st))
            cur = st
        out.append(html.escape(ch.c, quote=False))
    if cur:
        out.append(_close(cur))
    return "".join(out)


def _tags(st: str) -> list[str]:
    parts = st.split()
    return [t for t in ("b", "i", "sub", "sup") if t in parts]


def _open(st):
    return "".join(f"<{t}>" for t in _tags(st))


def _close(st):
    return "".join(f"</{t}>" for t in reversed(_tags(st)))


# Usable reading area on the X4 Pro (480x800 panel minus margins/status bar), px.
VIEW_W, VIEW_H = 464, 730


def render_figure(pdf: pymupdf.Document, f: Figure) -> tuple[bytes, int, int, bool]:
    """Crop a region from the PDF. Tables/figures that would be shrunk badly on a
    portrait screen are rotated 90° counter-clockwise (book convention: turn the
    device clockwise to read) and rendered at exactly the device size."""
    page = pdf[f.page]
    # equations/glosses are bounded by text rows (which include ascenders and
    # descenders): little vertical padding, or neighbouring lines bleed in
    r = pymupdf.Rect(f.bbox) + ((-3, -1, 3, 1) if f.kind == "equation" else (-3, -4, 3, 4))
    r &= page.rect
    if r.is_empty or r.width < 2 or r.height < 2:  # degenerate region: render a blank sliver
        r = pymupdf.Rect(page.rect.x0, page.rect.y0, page.rect.x0 + 4, page.rect.y0 + 4)
    if f.kind == "equation":
        zoom = min(EQ_ZOOM, FIG_MAX_W / r.width)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=r, colorspace=pymupdf.csGRAY)
        return pix.tobytes("png"), pix.width, pix.height, False
    upright = min(VIEW_W / r.width, VIEW_H / r.height)
    rotated = min(VIEW_W / r.height, VIEW_H / r.width)
    # only when upright would shrink it below its printed size (tiny text) and
    # turning it buys a real gain; column-width figures stay upright
    rotate = upright < 1.0 and rotated > upright * 1.3
    zoom = rotated if rotate else upright
    m = pymupdf.Matrix(zoom, zoom)
    if rotate:
        m = m.prerotate(-90)  # counter-clockwise: table top faces the left edge
    pix = page.get_pixmap(matrix=m, clip=r, colorspace=pymupdf.csGRAY)
    return pix.tobytes("png"), pix.width, pix.height, rotate


_META_LABEL = re.compile(r"^\*?[A-Z][A-Za-z -]{1,30}:|^(Received|Accepted|Published|Revised|doi|https?://|ISSN|©)", re.I)


def _meta_paras(lines: list[str]) -> list[str]:
    """Join publisher-metadata lines into short paragraphs: a new one at each
    'Label:' / Received / doi line; a bare label ('Edited by:') takes the next lines."""
    out: list[str] = []
    for ln in (x.strip() for x in lines):
        if not ln:
            continue
        if not out or _META_LABEL.match(ln):
            out.append(ln)
        else:
            out[-1] = (out[-1][:-1] if out[-1].endswith("-") else out[-1] + " ") + ln
    seen, uniq = set(), []
    for p in out:  # cover sheet + masthead often repeat the DOI
        k = re.sub(r"\W", "", p.lower())
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def _block_page(b) -> int:
    if isinstance(b, Figure):
        return b.page
    return next((c.page for c in b.chars if c.page is not None), -1)


def _key(t: str) -> str:
    return "".join(ch for ch in t.lower() if ch.isalnum())


def chapters(doc: Doc) -> list[dict]:
    """Spine chapters. With a usable PDF outline, split where it says (levels 1-2)
    and keep its full depth for the table of contents; otherwise split at h1/h2."""
    if len(doc.toc) >= 4:
        out = chapters_from_outline(doc)
        if out:
            return out
    chs: list[dict] = [{"title": "Front matter", "blocks": [], "nav": []}]
    for b in doc.blocks:
        seen_body = any(isinstance(x, Para) and x.kind == "body" and len(x.text) > 200
                        for c in chs for x in c["blocks"])
        if isinstance(b, Para) and b.kind in ("h1", "h2") and chs[-1]["blocks"] and seen_body:
            chs.append({"title": b.text, "blocks": [], "nav": []})
        if isinstance(b, Para) and b.kind == "h1" and len(chs) == 1:
            chs[0]["title"] = b.text
        chs[-1]["blocks"].append(b)
    for c in chs:
        c["nav"] = [(1, c["title"], None)]
    return [c for c in chs if c["blocks"]]


def chapters_from_outline(doc: Doc) -> list[dict] | None:
    """Anchor each outline entry to a block (the heading on its page whose text
    contains the entry's title, else the first block on that page), split the
    spine at level <= SPLIT entries, and attach every entry as a nav point."""
    blocks = doc.blocks
    pages = [_block_page(b) for b in blocks]
    toc = [(lvl, title.strip(), pg - 1) for lvl, title, pg, *_ in doc.toc if pg >= 1 and title.strip()]
    # shallowest level that gives >= 3 chapters (a paper's outline often has the
    # title alone at level 1); books split one level deeper (sections, not parts)
    levels = sorted({t[0] for t in toc})
    base = next((L for L in levels if sum(1 for t in toc if t[0] <= L) >= 3), levels[-1])
    split = base + 1 if doc.page_count > 40 and base + 1 in levels else base
    anchors: list[tuple[int, int, str]] = []  # block index, level, title
    pos = 0
    for lvl, title, pg in toc:
        k = _key(title)[:40]
        hit = None
        for i in range(pos, len(blocks)):
            if pages[i] > pg + 1:
                break
            b = blocks[i]
            if pages[i] >= pg and isinstance(b, Para) and k and k in _key(b.text[:200]):
                hit = i
                break
        if hit is None:
            hit = next((i for i in range(pos, len(blocks)) if pages[i] >= pg), None)
        if hit is None:
            continue
        anchors.append((hit, lvl, title))
        pos = hit
    if len(anchors) < len(toc) * 0.6:
        return None  # outline doesn't fit the text: fall back to headings
    cuts = sorted({0} | {i for i, lvl, _ in anchors if lvl <= split})
    chs = []
    for a, b in zip(cuts, cuts[1:] + [len(blocks)]):
        chunk = blocks[a:b]
        if not chunk:
            continue
        nav = [(lvl, t, blocks[i].id if i != a else None) for i, lvl, t in anchors if a <= i < b]
        title = nav[0][1] if nav and nav[0][2] is None else ("Front matter" if a == 0 else _block_title(chunk))
        chs.append({"title": title, "blocks": chunk, "nav": nav or [(split, title, None)]})
    # A chapter that is only its title page (heading + nothing) merges into the next.
    merged = []
    for c in chs:
        if merged and sum(len(x.text) for x in merged[-1]["blocks"] if isinstance(x, Para)) < 200 \
                and all(lvl < split for lvl, _, _ in merged[-1]["nav"]):
            prev = merged.pop()
            first = c["blocks"][0]
            c = {"title": prev["title"], "blocks": prev["blocks"] + c["blocks"],
                 "nav": prev["nav"] + [(lvl, t, bid if bid is not None else first.id) for lvl, t, bid in c["nav"]]}
        merged.append(c)
    return merged


def _block_title(chunk) -> str:
    for b in chunk:
        if isinstance(b, Para) and b.kind in ("h1", "h2", "h3"):
            return b.text[:80]
    return "…"


def xhtml(title: str, body: str, lang: str) -> str:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
        f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">\n'
        f'<head><meta charset="utf-8"/><title>{html.escape(title)}</title>'
        '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
        f"<body>\n{body}\n</body>\n</html>\n"
    )


# Bump when extraction/EPUB output changes so `xteiro pull` rebuilds existing books.
BUILDER_VERSION = 14


def build(attachment_key: str, outdir: Path, item: Item | None = None, label: str | None = None) -> Path:
    """label: short text for the cover's tab (the Zotero collection)."""
    item = item or Zotero().load(attachment_key)
    source_md5 = file_md5(item.pdf)
    if item.attachment_md5 and source_md5 != item.attachment_md5:
        raise ValueError("local PDF differs from Zotero attachment revision; refresh the stored file")
    doc = extract(str(item.pdf))
    pdf = pymupdf.open(item.pdf)
    lang = (item.language or "en").split("-")[0].lower()[:2] or "en"

    chs = chapters(doc)
    files: dict[str, bytes] = {}
    manifest: list[tuple[str, str, str]] = []  # id, href, media-type
    spine: list[str] = []
    prov_chapters = []
    missing: dict[str, int] = {}

    # Title page with metadata (the device shows it as the first page).
    meta_bits = [f"<h1>{html.escape(item.title)}</h1>"]
    if item.creators:
        meta_bits.append(f'<p class="meta">{html.escape(", ".join(item.creators))}</p>')
    venue = ", ".join(x for x in (item.publication, item.date[:4]) if x)
    if venue:
        meta_bits.append(f'<p class="meta">{html.escape(venue)}</p>')
    if item.doi:
        meta_bits.append(f'<p class="meta">doi:{html.escape(item.doi)}</p>')
    if doc.meta:
        meta_bits.append('<div class="pubmeta"><p class="meta"><b>From the PDF</b></p>'
                         + "".join(f'<p class="pubmeta">{html.escape(xml_safe(m))}</p>' for m in _meta_paras(doc.meta))
                         + "</div>")
    files["title.xhtml"] = xhtml(item.title, "\n".join(meta_bits), lang).encode()
    manifest.append(("title", "title.xhtml", "application/xhtml+xml"))
    spine.append("title")

    for ci, ch in enumerate(chs, start=1):
        name = f"ch{ci:02d}.xhtml"
        parts: list[str] = []
        prov_blocks = []
        # footnotes go to the end of the chapter so they don't interrupt the text
        blocks = [b for b in ch["blocks"] if not (isinstance(b, Para) and b.kind == "footnote")]
        notes = [b for b in ch["blocks"] if isinstance(b, Para) and b.kind == "footnote"]
        for b in blocks + notes:
            if notes and b is notes[0]:
                parts.append('<hr class="fn"/>')
            if isinstance(b, Para):
                if b.kind == "h1" and ci == 1:
                    continue  # already on the title page
                for c in unsupported(b.text):
                    missing[c] = missing.get(c, 0) + 1
                inner = para_html(b)
                tag = {"h1": "h2", "h2": "h2", "h3": "h3"}.get(b.kind, "p")
                cls = {"footnote": ' class="fn"', "caption": ' class="cap"'}.get(b.kind, "")
                parts.append(f'<{tag} id="{b.id}"{cls}>{inner}</{tag}>')
                prov_blocks.append({"id": b.id, "kind": b.kind, "text": b.text, "words": word_rects(b)})
            else:
                png, w, h, rotated = render_figure(pdf, b)
                img = f"img/{b.id}.png"
                files[img] = png
                manifest.append((f"img_{b.id}", img, "image/png"))
                alt = html.escape(xml_safe(b.alt or b.kind), quote=True)
                cls = "eq" if b.kind == "equation" else ("fig rot" if rotated else "fig")
                parts.append(f'<div class="{cls}" id="{b.id}"><img src="{img}" alt="{alt}" width="{w}" height="{h}"/></div>')
                prov_blocks.append({"id": b.id, "kind": b.kind, "alt": b.alt, "page": b.page,
                                    "bbox": [round(v, 1) for v in b.bbox], "rotated": rotated})
        files[name] = xhtml(ch["title"], "\n".join(parts), lang).encode()
        offs = visible_offsets(files[name])
        for pb in prov_blocks:
            if pb["id"] in offs:
                pb["off"], pb["end"] = offs[pb["id"]]
                if "text" in pb:
                    assert pb["end"] - pb["off"] == len(pb["text"]), (pb["id"], pb["end"] - pb["off"], len(pb["text"]))
        manifest.append((f"ch{ci:02d}", name, "application/xhtml+xml"))
        spine.append(f"ch{ci:02d}")
        prov_chapters.append({"spine_index": len(spine) - 1, "href": name, "title": ch["title"], "blocks": prov_blocks})

    # Navigation (EPUB3 nav + EPUB2 ncx for older readers).
    entries = [(1, "Title page", "title.xhtml")]
    for c, pc in zip(chs, prov_chapters):
        for lvl, t, bid in c["nav"]:
            entries.append((lvl, t, pc["href"] + (f"#{bid}" if bid else "")))
    base = min(lvl for lvl, _, _ in entries)
    parts, depth = [], base
    for n, (lvl, t, href) in enumerate(entries):
        lvl = max(base, min(lvl, depth + 1))  # never jump more than one level deeper
        if n:
            if lvl > depth:
                parts.append("<ol>")
            else:
                parts.append("</li>" + "</ol></li>" * (depth - lvl))
        parts.append(f'<li><a href="{href}">{html.escape(t)}</a>')
        depth = lvl
    parts.append("</li>" + "</ol></li>" * (depth - base))
    nav_items = "\n".join(parts)
    files["nav.xhtml"] = xhtml(
        "Contents", f'<nav epub:type="toc" id="toc"><h2>Contents</h2><ol>\n{nav_items}\n</ol></nav>', lang
    ).encode()
    manifest.append(("nav", "nav.xhtml", "application/xhtml+xml"))
    files["style.css"] = CSS.encode()
    manifest.append(("css", "style.css", "text/css"))

    book_id = f"urn:zotero:{item.key}"
    ncx_points = "\n".join(
        f'<navPoint id="n{i}" playOrder="{i}"><navLabel><text>{html.escape(c["title"])}</text></navLabel>'
        f'<content src="{c["href"]}"/></navPoint>'
        for i, c in enumerate(prov_chapters, start=1)
    )
    files["toc.ncx"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f'<head><meta name="dtb:uid" content="{book_id}"/></head>'
        f"<docTitle><text>{html.escape(item.title)}</text></docTitle><navMap>{ncx_points}</navMap></ncx>"
    ).encode()
    manifest.append(("ncx", "toc.ncx", "application/x-dtbncx+xml"))

    # OPF metadata: Zotero key is the book identity; everything else is for display/search.
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    md = [
        f'<dc:identifier id="bookid">{book_id}</dc:identifier>',
        f"<dc:title>{html.escape(item.title)}</dc:title>",
        f"<dc:language>{lang}</dc:language>",
        f'<meta property="dcterms:modified">{now}</meta>',
    ]
    for i, c in enumerate(item.creators):
        md.append(f'<dc:creator id="cr{i}">{html.escape(c)}</dc:creator>')
        first, _, last = c.rpartition(" ")
        md.append(f'<meta refines="#cr{i}" property="file-as">{html.escape(last + (", " + first if first else ""))}</meta>')
        md.append(f'<meta refines="#cr{i}" property="display-seq">{i + 1}</meta>')
    if item.date:
        md.append(f"<dc:date>{html.escape(item.date)}</dc:date>")
    if item.doi:
        md.append(f"<dc:identifier>doi:{html.escape(item.doi)}</dc:identifier>")
        md.append(f"<dc:source>https://doi.org/{html.escape(item.doi)}</dc:source>")
    if item.publication:
        md.append(f"<dc:publisher>{html.escape(item.publication)}</dc:publisher>")
    if item.abstract:
        md.append(f"<dc:description>{html.escape(item.abstract)}</dc:description>")
    md.append(f'<meta property="xteiro:zotero-item">{item.key}</meta>')
    md.append(f'<meta property="xteiro:zotero-attachment">{item.attachment_key}</meta>')
    if item.citekey:
        md.append(f'<meta property="xteiro:citekey">{html.escape(item.citekey)}</meta>')

    files["cover.png"] = cover.render(item.key, item.title, item.creators, item.date,
                                            item.publication, label)
    manifest.append(("cover-image", "cover.png", "image/png"))
    md.append('<meta name="cover" content="cover-image"/>')
    man_xml = "\n".join(
        f'<item id="{i}" href="{h}" media-type="{t}"' + ({"nav": ' properties="nav"', "cover-image": ' properties="cover-image"'}.get(i, "")) + "/>"
        for i, h, t in manifest
    )
    spine_xml = "\n".join(f'<itemref idref="{s}"/>' for s in spine)
    files["content.opf"] = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" '
        'prefix="xteiro: https://github.com/xteiro/ns#">\n'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n' + "\n".join(md) + "\n</metadata>\n"
        f"<manifest>\n{man_xml}\n</manifest>\n<spine toc=\"ncx\">\n{spine_xml}\n</spine>\n</package>\n"
    ).encode()

    # Write the zip (mimetype first, stored).
    short = re.sub(r"[^\w\- ]+", "", item.title)[:60].strip()
    epub = outdir / f"{short} - {item.short_author} [{item.key}].epub"
    outdir.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
            compress_type=zipfile.ZIP_DEFLATED,
        )
        for name, data in files.items():
            z.writestr(f"OEBPS/{name}", data, compress_type=zipfile.ZIP_DEFLATED)
    if file_md5(item.pdf) != source_md5:
        raise ValueError("PDF changed during EPUB conversion; retry the build")
    epub.write_bytes(buf.getvalue())

    prov = {
        "koreader_hash": koreader_partial_md5(epub),
        "filename_hash": hashlib.md5(epub.name.encode()).hexdigest(),
        "builder_version": BUILDER_VERSION,
        "attachment_md5": item.attachment_md5,
        "source_md5": source_md5,
        "zotero_item": item.key,
        "zotero_attachment": item.attachment_key,
        "pdf": str(item.pdf),
        "epub": epub.name,
        "book_id": book_id,
        "clipping_header": f"{item.title} ({', '.join(item.creators)})",
        "built": now,
        "chapters": prov_chapters,
        "meta_boxes": {str(k): v for k, v in doc.meta_boxes.items()},
    }
    pdir = config.get().cache / attachment_key
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "provenance.json").write_text(json.dumps(prov, ensure_ascii=False))
    # Keep every build's provenance by its device id: a copy already on the device
    # still syncs highlights correctly after the book is rebuilt.
    (pdir / "builds").mkdir(exist_ok=True)
    (pdir / "builds" / f"{prov['koreader_hash']}.json").write_text(json.dumps(prov, ensure_ascii=False))

    n_para = sum(isinstance(b, Para) for b in doc.blocks)
    n_fig = len(doc.blocks) - n_para
    print(f"wrote {epub} ({epub.stat().st_size // 1024} KiB): {len(chs)} chapters, {n_para} paragraphs, {n_fig} images")
    if missing:
        top = sorted(missing.items(), key=lambda kv: -kv[1])
        print("glyphs not in built-in font (paragraphs affected):",
              " ".join(f"{c}(U+{ord(c):04X})×{n}" for c, n in top))
    return epub


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("attachment_key")
    ap.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    build(a.attachment_key, a.out or config.get().out)


if __name__ == "__main__":
    main()
