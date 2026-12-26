# Conversion Workflow

Triggered by: *"convert pdfs from <path>"*, *"convert epubs from
<path>"*, *"run the conversion pipeline"*, or `/wiki-convert <SRC>
[DST]`.

This workflow turns a directory of source documents (PDFs, EPUBs)
into ingestion-ready Markdown. It is **separate from ingestion** - 
it produces the input that the Ingest Workflow consumes.

## Phases (PDFs)

1. **Marker conversion - the default converter**
   (`pdf2md/pdf2md_marker.py SRC DST`) - local and free, mirrored
   arborescence, idempotent, extracts figures into `<slug>_images/`
   (needed by `source-illustrator`). Writes `marker_report.json`.

   *What it costs:* on a laptop CPU, marker runs roughly 40 min per
   paper (measured: 5 h 26 for two 17-page articles). Announce the
   estimate before starting and launch any batch **in the background**.
   It is faithful on formulas but shreds tables whose headers are set
   vertically.

2. **Fallback** (`pdf2md/pdf2md_fallback.py SRC DST`) - pymupdf4llm, on
   the entries marker errored on or flagged suspicious. Writes
   `fallback_report.json`.

3. **Mistral OCR - disabled by default, explicit request only**
   (`pdf2md/pdf2md_mistral.py SRC DST [--files a.pdf b.pdf]`) - hosted
   Document AI: it uploads the PDFs to a third party. **Never run it
   automatically**, not as a default, not as a fallback when marker
   fails or is slow, and not because `MISTRAL_API_KEY` is set. Run it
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
   - PDFs present → default DST `raw/<vault>/papers/`, run Phases 1, 2, 4, 5.
   - EPUBs present → default DST `raw/<vault>/books/`, run Phase E + Phases
     4-5 on the produced markdown.
   - Both → ask which to process (or run both in sequence with
     distinct DSTs).
2. Run Phase 1 (marker) for PDFs, in the background for a batch, after
   announcing the ~40 min per paper CPU cost. Surface
   `marker_report.json`. Say in the recap which backend was used and
   what its known failure mode is, so the user can judge the ingest
   that follows.
3. Run Phase 2 (pymupdf4llm) on what marker failed on. **Do not run
   Phase 3 (Mistral)** unless the user explicitly asked for it.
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
