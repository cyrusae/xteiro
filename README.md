# xteiro

Zotero ⇄ Xteink X4 Pro round trip: read and highlight papers on the e-ink device, and get the highlights back into Zotero as real annotations.

## Pipeline (sketch)

```
Zotero item ──► fetch PDF + metadata ──► OCR / structure (Mistral OCR) ──► canonical doc (md + anchors)
                                                                              │
                                                                              ▼
Zotero annotations ◄── re-anchor to PDF ◄── parse My Clippings.txt ◄── Xteink ◄── EPUB build (pandoc)
```

### Stages

1. **ingest**: pick items from a Zotero collection or tag (e.g. `to-xteink`). Pull the PDF and its metadata: title, creators, date, DOI, item key, and the citekey if Better BibTeX is installed.
2. **convert**: PDF → Markdown with LaTeX math, plus page and block positions. Cache the raw OCR JSON per item so nothing gets paid for twice.
3. **build**: Markdown → EPUB with full OPF metadata. `dc:identifier` holds the Zotero item key, so every EPUB maps back to exactly one item. Math rendering depends on what the device can display (open question below).
4. **sync-out**: copy the EPUBs to the device or SD card and keep a manifest that maps book title → Zotero key.
5. **sync-in**: parse `My Clippings.txt`, keep only the highlights that are new, and match each one's text back to the PDF.
6. **annotate**: create Zotero highlight annotations (pageIndex + rects) on the original PDF attachment.

## Key design bet

Highlights come off the device as **text plus a coarse location**, not coordinates. Mapping them back to the PDF needs a different method for each kind of PDF:

- Born-digital PDFs: search the PDF text layer (PyMuPDF) for the exact quads. This is reliable and doesn't need OCR bboxes at all.
- Scanned PDFs: fall back to OCR block bboxes and fuzzy-match within the block.

The EPUB should carry anchors (block id → PDF page and bbox) so the search space stays small, and a highlight shouldn't depend on global fuzzy matching.

## Open questions

- [ ] Exact `My Clippings.txt` format in CrossPoint forks: what "location" means (page? percent? chapter + offset?), and how the title/author line is built.
- [ ] Math on the device: does the firmware render MathML or SVG at all? If not, math has to be bitmaps anyway, so put the LaTeX source in the alt text and size the images for the 480×800 panel.
- [ ] Which EPUB/CSS subset the firmware supports (fonts, tables, images, footnotes).
- [ ] Zotero write path: local connector vs Web API vs plugin, for creating annotations.
- [ ] Mistral OCR cost per page vs a free local route (marker / docling / MinerU) for born-digital PDFs.
