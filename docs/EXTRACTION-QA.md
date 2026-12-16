# EPUB extraction QA: where it stands

Started 2026-12-13 because papers with figures read as garbled: caption text and
subfigure labels landed in the middle of paragraphs, paragraphs separated by a
small gap ran together, and reference entries broke in odd places. The trigger
was *Metaphor Is Not All Attention Needs* (attachment `RTSZZJMV`).

## Done

| Commit | What |
|---|---|
| `bb7c43d` | Captions grown as geometric blocks (same line pitch, margins and size as the `Figure N:` line), so body-size captions no longer spill into the text. Subfigure labels `(a) …` join their panel; panels sharing a caption merge into one image. `margin_junk` no longer eats the tail of a caption that reaches into the footer band. `xteiro layout` overlay tool. `test_structure` in the corpus suite. Builder 14. |
| `ab1fc5c` | Paragraph breaks: columns decided per page; the document's own line pitch and parskip gap; a short last line that ends a sentence (justified text only); first-line vs hanging indents, so references and list items stay whole. Builder 15. |

Across the 18 corpus papers: captions cut short 219 → 0, reading-flow problems
233 → 0, merged paragraphs over 2,500 characters 43 → 14, paragraphs starting
mid-sentence about halved. Full `--corpus` run green (144 tests).

## How to look at a problem

```sh
uv run xteiro layout <attachment_key> --pages 7 --png 90
```

Writes an annotated PDF + PNG under `<data dir>/layout/`: every block outlined and
tinted by kind (blue body, orange caption, red figure, green footnote, purple
heading), labelled with reading-order number and id; `…pNN cont.` marks where one
paragraph was glued across something. Then pin the fix in `tests/corpus.toml`
with `same_para` / `split_para` pairs (see `RTSZZJMV` for examples).

## Next, in rough priority order

1. **"where …" after a display equation** starts a new paragraph; it should continue the sentence before the equation (`SQXMIT8Q` p.3–4, `IZ4HZNH3` p.21–24). Rule idea: a body line beginning lowercase right after an equation image continues the previous paragraph.
2. **Bold bullet taken for a heading** in `IZ4HZNH3` p.10 ("• Center those most impacted…" → h3, sentence split). Headings shouldn't start with a bullet or wrap mid-sentence.
3. **Unruled tables / word lists** come out as one paragraph per row (`SQXMIT8Q` p.11–12). Needs table detection without rules, or Mistral OCR.
4. **Plain-text "References" heading** (not bold) stays a one-line body paragraph.
5. Glyph mapping: "Few›shot" in `TGH93J46` (a hyphen mapped to ›); stray "tested 2." in `SBJVEHUA`.
6. Later, maybe: a layout model (DocLayNet/docling-style) as a region tagger only, feeding the same geometry code. Judged overkill for now but worth keeping in mind.

User feedback from reading on the device is the best source of new cases; add each
offending paper to the corpus.
