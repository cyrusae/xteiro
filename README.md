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

## Firmware findings: CrossNext (`manuelx900/CrossNext`, branch `xteink`, read 2026-11-23)

- **`My Clippings.txt`**: built in `src/clippings/ClippingsManager.cpp`. Each entry looks like this:
  ```
  <title> (<author>)
  - Your Highlight on Page N | <chapter title> | Added on Weekday, Month D, YYYY, HH:MM AM

  <text, truncated to 2000 bytes>
  ==========
  ```
  "Page" means the page in the current layout, so it changes with font settings and is useless for anchoring. The file is append-only: deleting a highlight on the device doesn't remove it from this file.
- **Structured store**: `/.crosspoint/clippings/epub_<path-hash>.bin`. Each record has the spine index plus `startOffset`/`endOffset`, which are Unicode-codepoint offsets into the chapter's visible text, end exclusive. These stay the same when you change fonts. Format documented in `docs/file-formats.md` § "Clipping store".
- **Clipping sync**: `src/clippings/ClippingSync.cpp`. It uses `GET`/`PUT {kosync-base-url}/api/v1/clippings/<documentHash>` and expects `sync_version: 2` from the server. Items carry `id, spine, start_offset, end_offset, chapter, text, created_at, deleted, revision`. **A small self-hosted sync server could receive highlights over Wi-Fi with exact offsets**, so we wouldn't need to fuzzy-match or touch the SD card.
- Limits: 256 clippings per book on ESP32-C3 (1024 on S3), 4 KiB of text per clipping, and a selection spans at most 3 pages of the same chapter and 240 words.
- **Math**: there's no MathML or SVG text rendering, only an `ImageBlock` type. Math has to be images. In return, highlights carry codepoint offsets, so **alt text and the exact characters in the XHTML matter** for anchoring.
- **Emulator**: a WASM build of the whole firmware (`src`, `lib`, `platformio.sim.ini`). `site/assets/emulator.js` can write files into its in-memory file system (`options.files`), and `Module.FS.readFile` can read them back. So we should be able to load an EPUB, highlight, and read out `My Clippings.txt` or the `.bin` store headlessly.

## Open questions

- [ ] How `documentHash` is computed for clipping sync (KOReader-style partial MD5 of the file?). Rebuilding an EPUB would then change its hash.
- [ ] Do "chapter visible text" offsets count whitespace, image alt text, or footnotes? Test in the emulator.
- [ ] Which EPUB/CSS subset the firmware supports (fonts, tables, images, footnotes).
- [ ] Zotero write path: local connector vs Web API vs plugin, for creating annotations.
- [ ] Mistral OCR cost per page vs a free local route (marker / docling / MinerU) for born-digital PDFs.

## Wi-Fi highlight sync

`uv run python -m xteiro.syncserver --apply` runs a small CrossPoint-Sync-compatible
server (KOSync progress + `/api/v1/clippings`) on port 8722. On the X4: KOReader/CrossPoint
Sync → server URL `http://<this-mac>.local:8722`, server type **Other**, match method
**Binary**, **Sync Clippings** on; then *Sync Progress* from the reader menu uploads the
book's highlights, which are mapped through `cache/<key>/provenance.json` and created in
Zotero (tag `xteink`). Credentials come from `XTEIRO_SYNC_USER` / `XTEIRO_SYNC_PASSWORD`
in `.env` (any accepted if unset). Re-syncs are idempotent (ledger + matching existing
highlights by page and text). Device-side deletions are recorded but not propagated.
Verified end to end in the simulator (`SIM_KOSYNC=http://127.0.0.1:8722 tools/simrun.sh …`).
