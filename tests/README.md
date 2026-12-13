# Tests

| Command | What | Time |
|---|---|---|
| `uv run pytest` | unit, server and sync recovery tests: offset counting, accent/hyphen/ligature handling, glyph-name repair, cover-sheet and metadata handling, small-caps headings, tag/collection selection and finish modes, progress, deletes, covers, clipping-store parsing (real fixture from the simulator), clip→PDF mapping, Zotero rect→EPUB offset mapping, config validation, the full HTTP protocol (KOSync, clipping sync paging/deletion, OPDS feeds/paging/search/download, auth, finish hook), separate-process catalog updates and HTTP receipt recovery after a server restart | seconds |
| `uv run pytest --corpus` | builds every paper in `corpus.toml` from your local PDFs and checks: firmware offset accounting, every word's PDF rects cover exactly that word's glyphs, device-shaped clips verify and map back, and device clip → Zotero rects → clip returns the same offsets, per-paper must/must-not strings, and that no image region (figure, tree, display, gloss, table) holds a long run of ordinary body-size prose (the coverage check can't see inside images) | ~9 min on the audit machine |
| `XTEIRO_SIM_WORK=<dir> uv run pytest --sim` (build the simulator once with `tools/sim/build_sim.sh <dir>`) | real CrossNext firmware in the simulator: highlight by touch → Wi-Fi sync → xteiro server → PDF words; Finish book → finish hook. Zotero is never written. | ~2 min |

Nothing in the suite writes to Zotero or the real `cache/`; each test gets its own data dir.

**Keeping it current.** When a paper breaks something, add it to `corpus.toml` with a note and a `must`/`must_not` string that pins the fix (or `same_para`/`split_para` pairs for reading-flow bugs), then fix it. `xteiro layout <key> --pages N --png 90` shows how the extractor read a page. When the firmware changes (new release, menus move), re-run `--sim`; the touch scripts in `test_sim.py` are the only layout-dependent part. When the clipping store format changes, capture a new fixture (see `fixtures/`). Bump `BUILDER_VERSION` in `build.py` whenever extraction output changes so `xteiro pull` rebuilds.

The corpus PDFs aren't committed. They're found under `ZOTERO_STORAGE/<attachment key>/` or `XTEIRO_TEST_CORPUS/<key>.pdf`; missing ones are skipped.

Builder 13 passed all 105 corpus checks. [Verification record](../docs/SYNC-AUDIT.md)

Historical measurements (builder 10; 14 papers + a 327-page book): word rects exact on 99.7–100%; PDF word coverage ≥ 99.7% everywhere (cover sheets, mastheads and sidebars are excluded on purpose and land on the title page); Zotero→device round trips exact except in the book’s columned linguistic examples.
