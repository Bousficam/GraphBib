# Conversion Workflow

Triggered by: *"convert pdfs from <path>"*, *"convert epubs from
<path>"*, *"run the conversion pipeline"*, or `/wiki-convert <SRC>
[DST]`.

This workflow turns a directory of source documents (PDFs, EPUBs)
into ingestion-ready Markdown. It is **separate from ingestion** - 
it produces the input that the Ingest Workflow consumes.

## The default is local OCR

Every conversion starts with `pdf2md/pdf2md_ocr.py` (PaddleOCR-VL, local,
free). Marker and Mistral run only when the user asks for them. There is no
session question about the backend any more: the `session_start_convert.py`
hook that asked whether Mistral stayed the default is gone.

## A missing API key is not a conversion failure

This applies only when the user asked for Mistral. `pdf2md_mistral.py`
resolves the key from, in order: `$MISTRAL_API_KEY`, `MISTRAL_API_KEY=` in
the gitignored `.env`, the macOS keychain, then a hidden prompt when stdin
is a terminal. An agent-launched run has no terminal, so with no key it
exits with **code 3**.

**Exit code 3 means "ask the user for a key", not "this PDF cannot be
converted."** Ask for a key (free experimental at `console.mistral.ai`),
offer to write it to `.env` as `MISTRAL_API_KEY=...` (`.env*` is
gitignored; never commit a key, never echo it back), and re-run. Never
switch to another backend because a key is missing.

## Phases (PDFs)

1. **Local OCR - the default converter** (`pdf2md/pdf2md_ocr.py SRC DST`,
   or `DST --book SLUG FILE.pdf` for one file) - local and free,
   resumable page by page. Setup is in the script's docstring.

   | Engine | When | Speed on an Intel Arc 140T |
   |---|---|---|
   | `--engine paddle` (**default**, PaddleOCR-VL-1.8) | always, unless the user asks otherwise | about 15 s per page |
   | `--engine mineru` (MinerU 4) | on request; reads the PDF text layer | about 3 s per page |

   *Why paddle is the default:* on 14 pages of a French EMG textbook
   (tables of norms, traces, photo plates) it had the best word recall and
   precision of the two. Fidelity comes before speed. Announce the
   duration and run books **in the background**.

   Both engines write `<slug>_images/` with:
   - the figures, cropped from the PDF and named after their number;
   - `captions.json`: caption, page, section, read from the PDF text layer;
   - `report.json`: the fidelity control. **Read it after every
     conversion** and surface `word_recall`, `pages_missing`, `tables_to_check` and `to_check`
     (pages whose words or numbers differ from the PDF text layer). A scan
     has no text layer, so nothing can be checked there: say so.

   Then build the figure bank:
   `python tools/build_figure_index.py DST --vault <vault>`.

2. **Marker** (`pdf2md/pdf2md_marker.py SRC DST`) - alternative, on
   request. About 40 min per paper on a laptop CPU (measured: 5 h 26 for
   two 17-page articles). Faithful on formulas, shreds tables whose headers
   are set vertically. Its failures go to `pdf2md/pdf2md_fallback.py SRC
   DST` (pymupdf4llm), which reads `marker_report.json`.

3. **Mistral OCR - disabled by default, explicit request only**
   (`pdf2md/pdf2md_mistral.py SRC DST [--files a.pdf b.pdf]`) - hosted
   Document AI: it uploads the PDFs to a third party. **Never run it
   automatically**, not as a default, not as a fallback when local
   OCR fails or is slow, and not because `MISTRAL_API_KEY` is set. Run it
   only when the user asks for Mistral by name in the current session.
   Writes `mistral_report.json`.

   *For reference:* about 5 s per paper. Better than marker on tables,
   worse on math - it corrupts superscripts and subscripts (observed:
   `2^36` rendered `2^90`, `(3!)^5` rendered `(3)^15`).

**Tell the ingester what it is reading.** Whichever backend produced the
markdown, the ingest MUST flag rather than guess: any exponent, index or
table cell that is not legible with certainty is reported as unverifiable
(with the paper's own prose quoted instead), never transcribed on a hunch.
This is a standing rule in `.claude/agents/ingester.md` > Citation
discipline; restate the backend used in the ingest prompt so the agent
knows which failure mode to watch for.

4. **Enrich frontmatter** (`pdf2md/enrich_frontmatter.py DST`) - 
   Crossref lookup populates `title`, `authors`, `journal`, `year`,
   `doi`. Same pass extracts a raw `cites:` list from the References
   section by regex. Writes `enrich_report.json`.

   **The script is not incremental**: it walks DST recursively and
   re-enriches *every* `.md` it finds, already-enriched ones included.
   Pointing it at a populated `raw/<vault>/papers/` therefore rewrites
   hundreds of files and hammers Crossref. For an incremental batch,
   copy just the new `.md` into a scratch directory, enrich there,
   **check the resulting `doi:` against the PDF's own first page**, then
   copy back - `enrich_frontmatter` is known to mis-tag a source with a
   DOI harvested from one of its cited references.

5. **Validate + curate citations**
   (`tools/parse_references.py --curate --all DST`) - each extracted
   DOI is checked against Crossref; broken or missing DOIs are
   recovered via free-text bibliographic search when score and title
   overlap thresholds pass. Writes the validation cache to
   `tools/.cache/doi_validation.json` (gitignored).

## Phase E (EPUBs - academic books)

EPUB is the native distribution format for most contemporary
academic books, edited volumes, and handbooks. Unlike PDFs, EPUBs
expose chapter structure and bibliographic metadata directly through
the OPF manifest, so conversion is cleaner.

**EPUB conversion** (`pdf2md/epub2md.py SRC [DST]`) - walks SRC
recursively for `*.epub`, mirrors arborescence to DST (default
`raw/<vault>/books/`), and converts each book to Markdown via **pandoc**
(primary) or **markitdown** (fallback). Metadata is extracted from
the OPF (`dc:title`, `dc:creator` with `aut`/`edt` roles, ISBN,
publisher, year, language) and written to frontmatter. The backend
used (`pandoc-epub` or `markitdown-epub`) is recorded for audit.
Writes `epub.log` and `epub_report.json`. Idempotent.

For long books / edited volumes (≥ 150 pages or any handbook with
distinct per-chapter authors), follow with `pdf2md/split_thesis.py`
on each produced `raw/<vault>/books/<slug>.md` - the script splits by
chapter heading and is type-agnostic. The chapters then ingest via
`source-academic-paper.md` with the `parent_book` / `book_editors`
extra fields documented in `docs/templates/source-book.md`.

After Phase E, the Crossref enrichment + reference curation phases
(Phases 4-5 above) apply identically to book chapters that contain
DOI-bearing references.

## Agent procedure

1. Confirm SRC exists. **Sniff content**:
   - PDFs present → default DST `raw/<vault>/papers/`, run Phases 1, 4, 5.
   - EPUBs present → default DST `raw/<vault>/books/`, run Phase E + Phases
     4-5 on the produced markdown.
   - Both → ask which to process (or run both in sequence with
     distinct DSTs).
2. Run Phase 1 for PDFs, in the background for a batch, after announcing
   the duration. Surface each `report.json`. Say in the recap which engine
   was used and which pages are to check against the PDF.
3. Phase 2 (marker) and Phase 3 (Mistral) run only if the user asks.
4. Run Phase 4 (enrich) - surface each report.
5. For Phase E (EPUBs), check pandoc availability first
   (`which pandoc`). If absent, suggest install (`apt install pandoc`
   / `brew install pandoc`) or fall back to `--engine markitdown`.
6. After EPUB conversion, ask whether to split long books:
   *"K books ≥ 150 pages produced. Split each into per-chapter pages
   via `split_thesis.py`?"*.
7. Phase 5 is network-heavy (5-13 min); **ask before launching**
   Crossref curation. Otherwise stop and tell the user to run it later.
8. Print recap (converted / metadata / cites: / total per format) and
   suggest ingestion via `/wiki-batch-ingest`.

If any phase errors, stop and show the error before going further. The
pipeline is idempotent - the user can re-run the same command and only
the unfinished work will be redone.

## Watching for better OCR models

`python tools/watch_ocr.py` compares the engines in use
(`tools/data/ocr_models.json`) with the OmniDocBench leaderboard, Hugging
Face and PyPI. The `SessionStart` hook runs it at most once a week and speaks
only when something new appeared. It never switches engine: test a candidate
on real pages first, then update `pdf2md_ocr.py` and `ocr_models.json`.
