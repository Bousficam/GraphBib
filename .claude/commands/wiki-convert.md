---
description: Run the PDF → Markdown conversion pipeline (local OCR → figure bank → enrich → curate)
argument-hint: "<SRC> [DST]"
---

Run the PDF → Markdown conversion pipeline on the given source directory.

Arguments: $ARGUMENTS

- The first argument is `SRC` - an absolute path to a directory containing PDFs (recurses into subdirectories).
- The second argument, if provided, is `DST` - the output directory. If omitted, default to `raw/<vault>/papers/` relative to the repo root.

Read **`docs/workflows/conversion.md`** before starting; it is the spec,
this file is the sequence.

# Backend

**Local OCR first** (`pdf2md_ocr.py`, PaddleOCR-VL): free, no API, resumable
page by page, figures cropped from the PDF with their captions and pages,
and a fidelity report per source. Mistral and marker run only when the
user asks for them.

**If the user asks for Mistral, a missing API key does not change the
backend.** `pdf2md_mistral.py` exits with **code 3** when it finds no key
in the environment, in `.env` or in the macOS keychain. That code means
*ask the user for a key*, not *this PDF cannot be converted*: ask for one,
offer to append it to the gitignored `.env` as `MISTRAL_API_KEY=...`
(never commit it, never echo it back), and re-run.

# Phases

1. **Phase 1 - Local OCR** (PaddleOCR-VL by default)
   ```
   python pdf2md/pdf2md_ocr.py "<SRC>" "<DST>"
   ```
   Add `--engine mineru` only if the user asks for MinerU. Announce the duration (about 15 s per page on an integrated GPU) and run it in the background. When done, read each `<DST>/<slug>_images/report.json` and show `word_recall`, `pages_missing` and `to_check`. If a dependency is missing, the script's docstring lists the setup.

2. **Phase 2 - Figure bank**
   ```
   python tools/build_figure_index.py "<DST>" --vault <vault>
   ```
   Show the number of images and how many have a caption.

3. **Phase 3 - Enrich frontmatter (Crossref metadata)**
   ```
   python pdf2md/enrich_frontmatter.py "<DST>"
   ```
   Show the summary from `<DST>/enrich_report.json` (crossref_ok /
   doi_only / no_doi / errors). Warn that this step can mis-tag a paper
   from a cited reference's DOI - `tools/verify_doi.py` catches it at
   ingest step 20.

4. **Phase 4 - Validate + curate citations** (network-heavy, optional)

   **Before launching, ask the user**: *"Phase 4 calls Crossref for every
   reference (~13 min on first run, ~5 min after, thanks to the cache).
   Proceed?"*

   ```
   python tools/parse_references.py --curate --all "<DST>"
   ```
   This is snowball work, not conversion work - it is fine to skip it
   here and run `/wiki-snowball --all` later.


After the phases, print:
- PDFs converted, engine used, and the pages `report.json` lists as
  `to_check` (words or numbers missing against the PDF text layer), plus
  `tables_to_check`. The user needs this to judge the ingest that follows.
- Files with bibliographic metadata (Crossref hits)
- Number of images in the figure bank and how many have a caption
- Next step: *"Ready to ingest? Try `ingest <DST>/<file>.md`"*

If a phase fails, stop and show the error before continuing. If a Mistral
or marker pass was asked for, say which backend produced which file and
its known failure mode (Mistral corrupts superscripts and subscripts,
marker shreds tables with vertically-set headers).
