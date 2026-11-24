# Tests

| Command | What | Time |
|---|---|---|
| `uv run pytest` | unit + server tests: offset counting, accent/hyphen/ligature handling, clipping-store parsing (real fixture from the simulator), clip→PDF mapping, Zotero rect→EPUB offset mapping, config validation, the full HTTP protocol (KOSync, clipping sync paging/deletion, OPDS feeds/paging/search/download, auth, finish hook) | seconds |
| `uv run pytest --corpus` | builds every paper in `corpus.toml` from your local PDFs and checks: firmware offset accounting, every word's PDF rects cover exactly that word's glyphs, device-shaped clips verify and map back, and device clip → Zotero rects → clip returns the same offsets, per-paper must/must-not strings | ~3 min |
| `XTEIRO_SIM_WORK=<dir> uv run pytest --sim` | real CrossNext firmware in the simulator: highlight by touch → Wi-Fi sync → xteiro server → PDF words; Finish book → finish hook. Zotero is never written. | ~2 min |

Nothing in the suite writes to Zotero or the real `cache/`; each test gets its own data dir.

**Keeping it current.** When a paper breaks something, add it to `corpus.toml` with a note and a `must`/`must_not` string that pins the fix, then fix it. When the firmware changes (new release, menus move), re-run `--sim`; the touch scripts in `test_sim.py` are the only layout-dependent part. When the clipping store format changes, capture a new fixture (see `fixtures/`). Bump `BUILDER_VERSION` in `build.py` whenever extraction output changes so `xteiro pull` rebuilds.

The corpus PDFs aren't committed. They're found under `ZOTERO_STORAGE/<attachment key>/` or `XTEIRO_TEST_CORPUS/<key>.pdf`; missing ones are skipped.

Current corpus result (builder 8, 10 papers + a 327-page book): word rects exact on 99.7–100%; PDF word coverage ≥ 99.7% (the book 99.99%); Zotero→device round trips exact except in the book’s columned linguistic examples (2631/2692). The remainder are math glyphs drawn in an order the text layer doesn't follow (e.g. `P̂` drawn as hat-then-letter), which the glyph-overlap check flags but which highlight correctly.
