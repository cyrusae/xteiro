# xteiro

Zotero ⇄ Xteink X4 Pro round trip: read and highlight papers on the e-ink device (CrossNext firmware), and get the highlights back into Zotero as real annotations on the original PDF.

```
 Zotero (tag: to-xteink)                                     Zotero highlight annotations
        │                                                                   ▲
        ▼                                                                   │
 xteiro pull ── PDF ─► extract (per-character provenance) ─► EPUB      import_clips (exact PDF rects)
                                                    │                       ▲
                                                    ▼                       │
                                     xteiro serve ── OPDS ─► X4 ── Sync Progress (Wi-Fi) ─┘
```

## Quick start (laptop)

```sh
uv sync
cp .env.example .env          # leave Zotero settings empty to use Zotero desktop
# tag a few papers "to-xteink" (and/or set XTEIRO_COLLECTION) in Zotero, then:
uv run xteiro pull            # builds EPUBs into out/library/
uv run xteiro serve --apply   # OPDS + highlight sync on :8722
```

On the X4 (CrossNext):
- **Settings → Connectivity → OPDS Servers**: add `http://<host>:8722/opds` (+ the sync user/password if set), then browse it to download books. The catalog has **New** (last 14 days, unfinished), **By collection**, **All** (A–Z), all paged 20 at a time, plus **search** over title, authors, collections and abstract.
- **Settings → Connectivity → CrossPoint Sync**: server `http://<host>:8722`, type **Other**, match method **Binary**, **Sync Clippings** on.
- Read, highlight (long-press → drag → *Save quote*), then **… → Sync Progress**. The highlights show up in Zotero tagged `xteink`.
- Fonts: the device's built-in fonts lack most math symbols. Copy a family from `out/fonts/` (e.g. `Aporetic Serif Math/`) to `/fonts/` on the SD card and select it, with Paragraph Alignment = Left. Build others with `tools/mathfont.py` (see `tools/SIMULATOR.md` § Math font).
- Done with a paper? **… → Finish book**, go back into the book, **Sync Progress**. The server sees 100% and (by default) removes the send tag / collection membership and adds `xteink-read`; the next pull drops it from the catalog. Configure with `XTEIRO_ON_FINISH` (`remove`, `keep`, `none`).

### Zotero highlights on the device

Every *Sync Progress* also brings the book's Zotero highlights and underlines onto the device (made on your laptop, or before the book was ever sent). They're mapped from PDF rectangles to EPUB character offsets and drawn like device highlights. Highlights that came from the device aren't echoed back; deleting one on the device keeps it deleted there (Zotero is untouched); deleting it in Zotero removes it from the device on the next sync. Annotations on figures, tables or image equations have no text in the EPUB and are skipped (logged). Turn off with `XTEIRO_PUSH_HIGHLIGHTS=0`.

![Zotero highlights rendered on the device](docs/img/zotero-highlights-on-device.png)

### Deleting, progress, covers

- **Deleting on the device**: by default Zotero is left alone. With `XTEIRO_DEVICE_DELETES=delete`, deleting a device-made highlight also deletes the Zotero highlight xteiro created for it. Highlights that already existed in Zotero (linked rather than created) and ones that came from Zotero are never deleted.
- **Reading progress**: every sync records it (shown in the catalog as "42% read"); it's written to the item's Extra field as `Xteink-Progress: 42% (2026-11-24)` when it moves by 5% or more, on finishing, or on a new day. `XTEIRO_PROGRESS_FIELD=` turns the Zotero write off.
- **Covers**: each EPUB gets a generated title card: a bold black-and-white pattern (family and parameters picked from the Zotero key, so neighbours differ), a tab with the collection, the title, and author · year. Deterministic, so rebuilds don't change it. Set `XTEIRO_COVER_FONT` to a .ttf on servers without DejaVu/Helvetica.
- **Rebuilt books** keep their old provenance under `cache/<attachment>/builds/<document id>.json`, so a binary-matched device copy can still sync after an EPUB rebuild from the same PDF. Imports check the source bytes and the current Zotero attachment revision. A replaced PDF or missing fingerprint leaves the receipt pending for review.

![Covers](docs/img/covers.png)

### Tag, collection and "read" disagreeing

Selection is the **union** of `XTEIRO_TAG` and `XTEIRO_COLLECTION`. The finished tag (`xteink-read`) is history, not a filter: if a paper carries it *and* is tagged/in the collection, it's sent (you put it back, so presumably you want to reread it) and shows as "read before" in the catalog. Set `XTEIRO_SKIP_FINISHED=1` to make the finished tag win instead. An item pruned and later re-added can trigger the finish action again. An item retained with its catalog finish marker keeps that marker when reopened. Highlights go in with `XTEIRO_HIGHLIGHT_COLOR` (Zotero color name or `#rrggbb`).

Running on a server instead: see **[docs/DEPLOY.md](docs/DEPLOY.md)**. When the device arrives: **[docs/FIRST-DAY.md](docs/FIRST-DAY.md)**.

## Commands

| | |
|---|---|
| `xteiro pull [--force] [--no-prune]` | Build/refresh EPUBs for everything tagged `XTEIRO_TAG` or in `XTEIRO_COLLECTION`; rebuilds when the PDF or the builder changes, drops books no longer selected. |
| `xteiro serve [--apply] [--pull-every MIN]` | OPDS catalog + KOSync progress + CrossPoint clipping sync. Without `--apply`, highlights are mapped and logged but not written. The catalog's "Refresh from Zotero" entry (`/opds/refresh`) starts a pull on demand. |
| `xteiro receipts [DOCUMENT]` | Show clipping, progress, and finish receipts with their state, attempt count, and last error. |
| `xteiro receipts DOCUMENT --apply-held` | Queue held clips for this book. An apply-mode server processes them on its next pass. |
| `xteiro import-sd <sd_root> [--apply]` | Import highlights from a mounted SD card instead of Wi-Fi. |
| `xteiro build <attachment_key>` | Build one EPUB (debugging). |
| `xteiro config` | Show effective configuration. |

Configuration is all environment variables (or `.env`); see `.env.example` and `src/xteiro/config.py`.

### Recovering a sync

The reader can disconnect as soon as xteiro acknowledges the upload. In apply mode a worker imports the saved revision, checkpoints each PDF page, and retries failures after 30 seconds with increasing delays up to an hour. Restarting the server resumes pending work. Run `xteiro receipts` in the same data directory to inspect the results.

For a cataloged book, the server also saves progress and finish work before acknowledging an apply-mode sync. A newer percentage replaces the pending percentage for the same Zotero item. An accepted finish has its own receipt, so opening an earlier page cannot cancel it. If a finish removes the book from the catalog while its progress field is still pending, the worker can finish that write without adding the book back. Progress-field dates use the time of the upload. The worker uses the current Zotero settings when it retries.

Highlights from a book xteiro didn't build (a regular ebook on the same device) have no PDF in Zotero to go to. They stay in the sync database, so other devices still get them, and their receipts show as `unmatched`: not retried, and not an error. The worker looks at them again when it starts and whenever a build record is added or changed, and queues them if their book now has one. If xteiro has recognized the book before, a missing build record is a real fault and the receipt keeps retrying.

Dry-run clips and eligible live clips from older databases appear as `held`. To queue those clips, inspect the receipts for the document, then run `xteiro receipts DOCUMENT --apply-held`. Dry-run reading updates and pre-upgrade progress snapshots have no replayable progress or finish receipt. Historical deletions are excluded from migration because their original deletion policy is unknown. A subsequent device revision supersedes the previous receipt.

## How it works

- **`pdffix.py`** repairs the text layer first: TeX math fonts with broken ToUnicode maps (∃ coming out as `9`) are re-derived from their glyph names, and running heads, page numbers and watermarks are found by repetition.
- **`frontmatter.py`** moves publisher furniture (cover sheets, mastheads, doi/received/© lines, Frontiers-style sidebars) to the EPUB title page.
- **`extract.py`** rebuilds text from the PDF's glyph geometry (two columns, sub/superscripts, TeX accents, ligatures, dehyphenation, footnotes, captions, bold and letter-spaced small-caps headings). Things that only make sense as laid out become images with their text as alt text: display equations, tables, figures, syntax trees, big-brace displays and interlinear glosses; framed prose stays text. Every character keeps its PDF page and box.
- **`build.py`** writes an EPUB3 (full metadata, Zotero key as identifier, generated cover from `cover.py`; chapters follow the PDF outline when there is one, with a nested table of contents, else detected headings) plus `cache/<attachment>/provenance.json`: for each chapter, each block's character offsets *counted exactly the way CrossNext's parser counts them*, and each word's PDF rectangles. It also records the book's CrossNext document ids (partial-MD5 and filename hash).
- **On the device**, a highlight is stored as (chapter, start codepoint, end codepoint, text) and uploaded on *Sync Progress*.
- **`server.py`** receives it, finds the book by document id, **`clippings.py`** maps offsets → words → PDF rects, checks the text matches, and checkpoints each created or linked page in `cache/<attachment>/imported.json`. An ambiguous match stays pending for review.
- **`push.py`** does the reverse for Zotero → device: Zotero highlight rectangles → the EPUB words they cover → clippings the device downloads on the next sync.
- **`library.py`** keeps the library in step with the tag/collection and handles finishing and reading progress.
- Zotero writes: with a Web API key, highlights are created with the exact rectangles; with the local desktop API (read-only), via `zotero-cli`, which places them by searching the page text.

## Upgrading (December 2026: builder 15, BookOrbit)

Extraction changed (whole captions, figures as one image, better paragraph and reference breaks; see [EXTRACTION-QA](docs/EXTRACTION-QA.md)), so every book rebuilds once. To move over:

1. On the device, run **Sync Progress** on each book you've highlighted, so those highlights reach the server first. Old builds' provenance is kept, so they still map correctly afterwards.
2. Restart `xteiro serve` (or redeploy the container) so it runs the new code.
3. `xteiro pull` (or wait for `--pull-every`) rebuilds everything.
4. Re-download the books from OPDS. A rebuilt EPUB is a new file, so expect to jump back to your place once.

**Why BookOrbit:** CrossNext 2.1.0's BookOrbit setting is a KOReader-style progress client that can sync automatically on sleep and wake, which CrossPoint Sync can't. xteiro now answers it under `/api/v1/koreader` from the same progress store, so reading progress and "finished" reach Zotero without opening the sync menu. Highlights still need **Sync Progress** per book (BookOrbit doesn't carry them). Setup: [first-day checklist](docs/FIRST-DAY.md) step 3a. Use `http://` in both sync URLs: an `https://` URL makes the device attempt TLS against a plain-HTTP server, which shows up in the server log as garbled `400` lines.

## Status (2026-11-26)

The reliability audit’s seven findings and the follow-up work on offline completion have implementations and regression tests. The latest runs passed 79 default tests, 105 corpus checks across 15 documents, and two CrossNext simulator tests. The restart tests use a fake Zotero backend. [Audit and verification record](docs/SYNC-AUDIT.md)

The November 24 checks exercised highlight and progress writes against a live Zotero library and tested the Docker deployment. Testing the updated version with a physical X4 Pro and a live Zotero library is still outstanding. [Deployment record](docs/DEPLOY.md) · [First-day checklist](docs/FIRST-DAY.md)

Known gaps:

- Wide tables are rotated images; real table structure is waiting on Mistral OCR (`ocr.py`; the account still returns 429 with a 0 req/min limit as of 2026-11-24).
- Scanned PDFs (no text layer) aren't supported yet; also the Mistral path. A clean non-OCR scan is ready to test with.
- Text inside images (trees, brace displays, glosses) can't be highlighted; it stays searchable via alt text.
- Zotero → device highlights are less exact inside columned linguistic examples (a line-wide highlight can pull in a neighbouring word).
- Front-matter detection is tuned on Taylor & Francis, Elsevier, Frontiers and Cambridge layouts; tag new oddities `xteiro-test`.
- Extraction leftovers (equation-continuation paragraphs, unruled tables, a bold bullet read as a heading): [EXTRACTION-QA](docs/EXTRACTION-QA.md).
- Deferred until the device arrives: a custom narrower Aporetic build.

## Firmware notes (CrossNext `manuelx900/CrossNext`, branch `xteink`)

- `My Clippings.txt` (Kindle format) is an append-only export whose "page" depends on layout, so xteiro uses the structured store / sync instead.
- Structured store `/.crosspoint/clippings/epub_<hash>.bin` (v4, parsed in `clippings.py`): spine index + chapter codepoint offsets, stable across fonts.
- Visible-offset counting (`ChapterHtmlSlimParser::characterData`): every codepoint of character data inside `<body>` except in `head/style/script/title/rp`, whitespace between tags included, image alt text excluded.
- Clipping sync: `GET/PUT {server}/api/v1/clippings/<documentHash>` with KOSync headers; requires `sync_version: 2`. Document hash = KOReader partial MD5 (Binary) or MD5 of the filename.
- No MathML/SVG; images are PNG/JPEG only. No per-glyph font fallback for book text, so the reading font must contain the math (hence `tools/mathfont.py`).
- Limits: 1024 clippings/book on the X4 Pro (ESP32-S3), 4 KiB per clipping, selections ≤ 3 pages / 240 words.

Simulator setup and patches: `tools/SIMULATOR.md`.

The [sync reliability audit](docs/SYNC-AUDIT.md) tracks failure cases, regression tests, and remaining work on import recovery.

## Tests

`uv run pytest` (fast), `--corpus` (real PDFs), `--sim` (real firmware). See [tests/README.md](tests/README.md).
