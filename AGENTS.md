# AGENTS.md

Guidance for coding agents working in this repo. Human-facing docs: `README.md` (what it does, setup, status), `docs/` (deploy, first-day hardware checklist, sync audit, upstream simulator patches, extraction QA status in `EXTRACTION-QA.md`), `tests/README.md`, `tools/SIMULATOR.md`.

## What this is

xteiro converts Zotero PDFs into EPUBs for the Xteink X4 Pro e-reader running CrossNext firmware, serves them over OPDS, and syncs highlights both ways (device ⇄ Zotero annotations on the original PDF), plus reading progress and "finished" status. Python 3.12, managed with `uv`. Entry point: `xteiro` (`src/xteiro/cli.py`).

## Commands

```sh
uv sync
uv run pytest                          # fast unit + server + sync-audit tests (seconds); run before every commit
uv run pytest --corpus                 # real-PDF regression corpus (~7 min); needs the PDFs locally (see below)
XTEIRO_SIM_WORK=<dir> uv run pytest --sim   # real CrossNext firmware in the desktop simulator (~2 min)
tools/sim/build_sim.sh <durable dir>   # one-time simulator build (~6 min; needs SDL2)
uv run xteiro config | pull | serve | build <attachment_key> | receipts | import-sd
uv run xteiro layout <attachment_key> --pages 3-5 --png 90   # draw extracted blocks onto the PDF
```

Missing corpus PDFs or simulator → those tests skip, they don't fail. Run `--corpus` after any change to `extract.py`, `pdffix.py`, `frontmatter.py` or `build.py`; run `--sim` after changes to offsets, `clippings.py`, `push.py` or the sync endpoints in `server.py`.

## Module map (`src/xteiro/`)

| Module | Role |
|---|---|
| `pdffix.py` | Text-layer repair before layout: TeX math fonts with broken ToUnicode (glyph-name re-derivation, sized/extensible delimiters), running heads/page numbers/watermarks |
| `frontmatter.py` | Cover sheets, mastheads, first-page metadata, sidebars → title page |
| `extract.py` | Glyph-geometry text reconstruction; image regions (equations, tables, figures, trees, brace displays, interlinear glosses); captions grown as geometric blocks, subfigure panels gathered into one float; paragraph breaks from per-document line pitch/parskip, short last lines and first-line vs hanging indents (`_para_break`); `prose_box`/`prose_run` |
| `layoutdebug.py` | `xteiro layout`: overlay of extracted blocks (kind, reading order, glued pieces) on the PDF |
| `build.py` | EPUB3 + `cache/<attachment>/provenance.json` (chapter offsets, word → PDF rects); `BUILDER_VERSION`; outline-driven chapters |
| `cover.py` | Deterministic B/W cover cards |
| `clippings.py` | Device clip → PDF rects → Zotero annotation; ledger `cache/<attachment>/imported.json` |
| `push.py` | Zotero annotation → EPUB offsets → device clipping |
| `server.py` | OPDS, KOSync progress, CrossPoint clipping sync v2, durable receipts + retry worker |
| `library.py` | Tag/collection selection, catalog (`cache/library.json`), finish + progress |
| `zotero.py` | Local desktop API (read) or Web API (read/write) backend |
| `storage.py` | Cross-process locks |
| `telemetry.py` | OpenTelemetry: request spans for the stdlib server, pull/build/receipt spans, metrics, JSON logs. API-only dependency; no-ops without the SDK |
| `ocr.py` | Mistral OCR client (unused until the account is unblocked) |

## Invariants — break these and highlights land on the wrong words

- **Offsets must match the firmware.** `build.visible_offsets()` mirrors CrossNext's `ChapterHtmlSlimParser` character accounting (all body character data incl. inter-tag whitespace; not head/style/script/title/rp; not alt text; codepoints, not UTF-16). `build()` asserts each block's offsets; don't weaken that assert. Word offsets in `extract.word_rects` are codepoints of `Para.text` (a `Char` can be several codepoints).
- **Bump `BUILDER_VERSION`** in `build.py` whenever EPUB text, structure or provenance output changes, so `xteiro pull` rebuilds.
- **Never delete provenance.** `cache/<attachment>/builds/<document id>.json` keeps every build so old device copies still map. `cache/` and `out/` are gitignored, not disposable.
- **Sync durability is subtle.** Read `docs/SYNC-AUDIT.md` before changing `clippings.py`, `server.py` or `library.py`: receipts are written before the HTTP ack, imports checkpoint per PDF page, PDF revisions are fingerprinted, and only annotations xteiro *created* may be deleted (linked ones never). `tests/test_sync_audit.py` covers this; keep it green.
- **Image regions hide text from the coverage test.** Anything you turn into an image must not swallow running prose; `test_no_swallowed_prose` guards this. Allowlist real exceptions per paper in `tests/corpus.toml` (`prose_images`).

## Working with the user's Zotero library

- Everything defaults to dry run; Zotero writes need `serve --apply` / `import-sd --apply` or explicit `retag`/`delete` calls.
- Tests must never touch the real library or the real `cache/`: use the `data_dir` fixture and fake Zotero backends (see `tests/test_units.py`, `tests/test_sync_audit.py`).
- A live write test against the real library needs the user's explicit OK, should use one paper, and must be undone afterwards (restore tags/Extra, delete created annotations, clean ledger and sync DB entries).
- `.env` holds API keys (Zotero, Mistral). Never print, log or commit it; `xteiro config` masks secrets.

## Regression corpus

`tests/corpus.toml` lists real PDFs by Zotero attachment key (PDFs are not committed; found under `~/Zotero/storage/<key>/` or `XTEIRO_TEST_CORPUS`). When a PDF exposes a bug: add it with an `exercises` note and `must`/`must_not` strings that pin the fix, then fix it. Reading-flow bugs (text glued across a figure, a caption split into the body) get `same_para`/`split_para` pairs instead: `test_structure` checks those, plus whole captions (allowlist genuinely unpunctuated ones in `open_captions`) and subfigure labels kept with their figure. Look at problems with `xteiro layout` before guessing. The user tags candidate papers `xteiro-test` in Zotero; list them via the Zotero backend rather than asking for keys.

## Simulator

Built from CrossNext commit `cff0f52` with four local patches (`tools/sim/patch_sim.py`, documented in `docs/UPSTREAM-SIM-PATCHES.md`). Logical screen 480×800; touch scripts in `tests/test_sim.py` are layout-dependent. Run it with a hard timeout (it can hang on bad fonts, e.g. CFF `.otf`).

## External blockers (check before planning work)

- Mistral OCR: account returned HTTP 429 with `x-ratelimit-limit-req-minute: 0` as of 2026-11-24 — scanned PDFs and table structure wait on it.
- Physical X4: hardware checks are listed in `docs/FIRST-DAY.md`.
