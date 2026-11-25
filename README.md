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
- Done with a paper? **… → Finish book**, go back into the book, **Sync Progress**. The server sees 100% and (by default) removes the send tag / collection membership and adds `xteink-read`; the next pull drops it from the catalog. Configure with `XTEIRO_ON_FINISH` (`remove`, `keep`, `none`).

### Zotero highlights on the device

Every *Sync Progress* also brings the book's Zotero highlights and underlines onto the device (made on your laptop, or before the book was ever sent). They're mapped from PDF rectangles to EPUB character offsets and drawn like device highlights. Highlights that came from the device aren't echoed back; deleting one on the device keeps it deleted there (Zotero is untouched); deleting it in Zotero removes it from the device on the next sync. Annotations on figures, tables or image equations have no text in the EPUB and are skipped (logged). Turn off with `XTEIRO_PUSH_HIGHLIGHTS=0`.

![Zotero highlights rendered on the device](docs/img/zotero-highlights-on-device.png)

### Deleting, progress, covers

- **Deleting on the device**: by default Zotero is left alone. With `XTEIRO_DEVICE_DELETES=delete`, deleting a device-made highlight also deletes the Zotero highlight xteiro created for it. Highlights that already existed in Zotero (linked rather than created) and ones that came from Zotero are never deleted.
- **Reading progress**: every sync records it (shown in the catalog as "42% read"); it's written to the item's Extra field as `Xteink-Progress: 42% (2026-11-24)` when it moves by 5% or more, on finishing, or on a new day. `XTEIRO_PROGRESS_FIELD=` turns the Zotero write off.
- **Covers**: each EPUB gets a generated title card: a bold black-and-white pattern (family and parameters picked from the Zotero key, so neighbours differ), a tab with the collection, the title, and author · year. Deterministic, so rebuilds don't change it. Set `XTEIRO_COVER_FONT` to a .ttf on servers without DejaVu/Helvetica.
- **Rebuilt books** keep their old provenance under `cache/<attachment>/builds/<document id>.json`, so a copy already on the device still syncs correctly after a rebuild.

![Covers](docs/img/covers.png)

### Tag, collection and "read" disagreeing

Selection is the **union** of `XTEIRO_TAG` and `XTEIRO_COLLECTION`. The finished tag (`xteink-read`) is history, not a filter: if a paper carries it *and* is tagged/in the collection, it's sent (you put it back, so presumably you want to reread it) and shows as "read before" in the catalog. Set `XTEIRO_SKIP_FINISHED=1` to make the finished tag win instead. Finishing it again re-applies `XTEIRO_ON_FINISH`. Highlights go in with `XTEIRO_HIGHLIGHT_COLOR` (Zotero color name or `#rrggbb`).
- For math, copy a font family from `out/fonts/` to `/fonts/` on the SD card and select it (see `tools/SIMULATOR.md` § Math font).

Running on a server instead: see **[docs/DEPLOY.md](docs/DEPLOY.md)**. When the device arrives: **[docs/FIRST-DAY.md](docs/FIRST-DAY.md)**.

## Commands

| | |
|---|---|
| `xteiro pull [--force] [--no-prune]` | Build/refresh EPUBs for everything tagged `XTEIRO_TAG` or in `XTEIRO_COLLECTION`; rebuilds when the PDF or the builder changes, drops books no longer selected. |
| `xteiro serve [--apply] [--pull-every MIN]` | OPDS catalog + KOSync progress + CrossPoint clipping sync. Without `--apply`, highlights are mapped and logged but not written. |
| `xteiro import-sd <sd_root> [--apply]` | Import highlights from a mounted SD card instead of Wi-Fi. |
| `xteiro build <attachment_key>` | Build one EPUB (debugging). |
| `xteiro config` | Show effective configuration. |

Configuration is all environment variables (or `.env`); see `.env.example` and `src/xteiro/config.py`.

## How it works

- **`extract.py`** rebuilds text from the PDF's glyph geometry (two columns, sub/superscripts, TeX accents, ligatures, dehyphenation, footnotes, captions); display equations, tables and figures become image regions. Every character keeps its PDF page and box.
- **`build.py`** writes an EPUB3 (full metadata, Zotero key as identifier) plus `cache/<attachment>/provenance.json`: for each chapter, each block's character offsets *counted exactly the way CrossNext's parser counts them*, and each word's PDF rectangles. It also records the book's CrossNext document ids (partial-MD5 and filename hash).
- **On the device**, a highlight is stored as (chapter, start codepoint, end codepoint, text) and uploaded on *Sync Progress*.
- **`server.py`** receives it, finds the book by document id, **`clippings.py`** maps offsets → words → PDF rects, checks the text matches, and creates the Zotero highlight once (ledger in `cache/<attachment>/imported.json`; an identical existing highlight is linked instead of duplicated).
- Zotero writes: with a Web API key, highlights are created with the exact rectangles; with the local desktop API (read-only), via `zotero-cli`, which places them by searching the page text.

## Status

Verified in the CrossNext simulator: build → open → highlight → Wi-Fi sync → mapped to the right PDF words → Zotero annotation. Not yet verified on hardware; the Web API path and the Docker image have not been run yet (see DEPLOY.md). Known gaps:

- Wide tables are rotated images; real table structure is waiting on Mistral OCR (`ocr.py`, currently blocked on the account's 0 req/min limit).
- Scanned PDFs (no text layer) aren't supported yet; that's also the Mistral path.
- Deleting a highlight on the device doesn't delete the Zotero annotation (logged only, on purpose).
- The OPDS feeds are checked with curl and against CrossNext's parser source; browsing them from the device UI is untested (the simulator build didn't expose the OPDS browser entry).
- Finish detection and the Zotero writes it triggers have been run in dry-run mode only.

## Firmware notes (CrossNext `manuelx900/CrossNext`, branch `xteink`)

- `My Clippings.txt` (Kindle format) is an append-only export whose "page" depends on layout, so xteiro uses the structured store / sync instead.
- Structured store `/.crosspoint/clippings/epub_<hash>.bin` (v4, parsed in `clippings.py`): spine index + chapter codepoint offsets, stable across fonts.
- Visible-offset counting (`ChapterHtmlSlimParser::characterData`): every codepoint of character data inside `<body>` except in `head/style/script/title/rp`, whitespace between tags included, image alt text excluded.
- Clipping sync: `GET/PUT {server}/api/v1/clippings/<documentHash>` with KOSync headers; requires `sync_version: 2`. Document hash = KOReader partial MD5 (Binary) or MD5 of the filename.
- No MathML/SVG; images are PNG/JPEG only. No per-glyph font fallback for book text, so the reading font must contain the math (hence `tools/mathfont.py`).
- Limits: 1024 clippings/book on the X4 Pro (ESP32-S3), 4 KiB per clipping, selections ≤ 3 pages / 240 words.

Simulator setup and patches: `tools/SIMULATOR.md`.

## Tests

`uv run pytest` (fast), `--corpus` (real PDFs), `--sim` (real firmware). See [tests/README.md](tests/README.md).
