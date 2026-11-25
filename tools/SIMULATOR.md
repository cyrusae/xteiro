# Running CrossNext's desktop simulator headlessly

Built from https://github.com/manuelx900/CrossNext (branch `xteink`, commit cff0f52) with
`uvx --from platformio pio run -e simulator_x4_pro` on macOS (needs `brew install sdl2`).
Three local patches were needed:

1. `src/apps_local/{words,carnivoro}/*Activity.cpp`: the `static_assert(sizeof(...) <= 16 * 1024)`
   workspace checks fail on 64-bit hosts; relaxed to `4 * 16 * 1024`.
2. Simulator HAL (`.pio/libdeps/simulator_x4_pro/simulator/src/HalMemory.{h,cpp}`) lacks
   `HalMemory::reallocatePsram`; added it as `heap_caps_realloc(buffer, bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT)`.
3. `HalGPIO.cpp`: scripted `SWIPE` only sent down/up, so selection handles could not be dragged.
   Added a `TouchMove` synthetic action and interpolated moves every 40 ms during a swipe.

Environment: `CROSSPOINT_SIM_SD=<dir>` (SD card root), `CROSSPOINT_SIM_HIDDEN=1`,
`CROSSPOINT_SIM_INPUT_SCRIPT='ms:KEY;ms:TAP:x,y[,hold];ms:SWIPE:x1,y1,x2,y2,dur;ms:QUIT'`,
`CROSSPOINT_SIM_SCREENSHOTS='ms:/path.bmp;...'`. Coordinates are logical 480×800; screenshots are 2×.

Making a highlight (touch, X4 Pro): `TAP:x,y,900` long-presses a word; drag the end handle
(≈30 px below the word) with a slow `SWIPE`; then tap **Save quote** in the toolbar above the selection.
Results land in `<sd>/My Clippings.txt` and `<sd>/.crosspoint/clippings/epub_<hash>.bin`.

## `tools/simrun.sh`

`XTEIRO_SIM_WORK=<dir with crossnext/> XTEIRO_EPUB=<book.epub> tools/simrun.sh '<input script>' '<shots using SHOTS/>'`
starts from a fresh SD card each run (hard 60 s kill). Optional: `SIM_FONT_DIR` (+ `SIM_EXTRA_SETTINGS`),
`SIM_KOSYNC=http://127.0.0.1:<port>` (sync as user `test` / `secret`), `SIM_OPDS=<feed url>`.
`tests/test_sim.py` drives the simulator directly and needs only `XTEIRO_SIM_WORK`.

## Math font

CrossNext has no per-glyph fallback for book text, so the reader family itself must
contain the math symbols. `tools/mathfont.py` takes any base font (up to four styles),
reports which characters it lacks, fills them from STIXGeneral (converted to TrueType:
FreeInkFont rejects CFF `.otf`, "FreeInkFont could not parse STIX"), subsets to
Latin/Greek/Cyrillic/punctuation/math so it streams quickly from SD, and renames per OFL:

```sh
uv run --with fonttools python tools/mathfont.py --name "Aporetic Serif Math" \
  --regular aporetic-serif-normalregularupright.ttf --bold …boldupright.ttf \
  --italic …regularitalic.ttf --bold-italic …bolditalic.ttf \
  --check cache/<attachment>/provenance.json --out out/fonts
```

Built so far (in `out/fonts/`, not committed): Noto Serif, Julia, Iosevka, Ioskeley (normal
and SemiCondensed), Aporetic (Sans Mono, Serif Mono, Serif), CMU Serif / Typewriter, all
"… Math". Current pick: **Aporetic Serif Math** with Paragraph Alignment = Left.
Comparison renders: `docs/img/font-compare*.png`, `docs/img/fonts-left/`.

Copy the family folder to `/fonts/` on the SD card and pick it in Settings → Reading → Font Family.
In the simulator, `SIM_FONT_DIR=<dir> simrun.sh …` installs it and preselects it via
`/.crosspoint/settings.json` (`sdFontFamilyName`; add `SIM_EXTRA_SETTINGS=', "paragraphAlignment": 1'`).
