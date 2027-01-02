#!/usr/bin/env python3
"""Page-first citation-drift audit - does a derived page's claim survive its source?

`verify_ingest.py` asks the question source-first: "I just ingested <slug>,
are the numbers written during that ingest real?". This tool asks the
mirror question, page-first:

    Take a concept / synthesis / method page. For every claim it makes,
    open the source it cites and check the claim is actually in there.

That is the failure this catches: a result stated in a synthesis that the
cited article never reports. It creeps in when a concept page is written
from several sources at once and a finding drifts to the wrong `[[source]]`,
when a claim is generalised past what the paper measured, or when a number
is re-rounded until it stops matching.

Two layers, in that order:

  1. Deterministic (this script, free). Per claim line: does it cite
     anything, does the wikilink resolve, does the cited source have a
     converted article on disk, and - for numeric claims - does every
     number appear verbatim in that article. This alone catches
     transposed digits and claims attributed to the wrong paper.

  2. Semantic (an LLM, not this script). A number can be present and the
     sentence around it still be wrong, and a non-numeric result
     ("the authors recommend X") has no number to match at all. So the
     script also emits a WORK PLAN: the claims grouped by cited source,
     with the path to that source's article, ready to hand to a cheap
     model one group at a time. See `.claude/agents/claim-auditor.md`.

Grouping by source is what makes layer 2 cheap: a page citing 20 sources
costs 20 reads, not one read per claim.

Usage:
    python tools/audit_claims.py --page wiki/<vault>/concepts/X.md
    python tools/audit_claims.py --dir wiki/<vault>/concepts --limit 20
    python tools/audit_claims.py --page X.md --plan /tmp/plan.json
    python tools/audit_claims.py --page X.md --json

Exit code: 0 when no finding at or above `--fail-on` (default `high`),
1 otherwise. `--warn-only` always exits 0.

Findings are candidates, not verdicts. A number reported absent can be a
conversion artefact (a table the OCR shredded) rather than a bad claim;
the fix is then to say so on the page, not to delete a real result.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _lib import REPO_ROOT, SRC_DIR, WIKI_DIR, parse_fm  # noqa: E402
import verify_ingest as vi  # noqa: E402

# Pages that are indexes or reports, never claim-bearing prose.
SKIP_NAMES = {"index.md", "log.md", "overview.md", "figures-index.md"}

SEVERITY_ORDER = vi.SEVERITY_ORDER

# Rough characters-per-token, only used to size a group for the LLM pass so
# the caller can split an oversized source before spending anything.
CHARS_PER_TOKEN = 4


# ---------- source resolution ----------------------------------------------

class SourceResolver:
    """Slug -> (source page, converted article) with a per-run cache.

    Every claim on a page cites a slug, and the same slug is usually cited
    many times over. Resolving it means two filesystem walks (find the
    source page, then find the raw markdown its frontmatter points at), so
    the result is memoised for the whole run.

    Returns a dict with `page`, `raw`, `raw_text` (normalised), `values`
    (every number the article prints, as floats) and `reason` when the
    article could not be loaded. `raw_text` is loaded lazily: a slug whose
    claims are all non-numeric never needs the article read into memory
    here, only in the LLM pass.
    """

    def __init__(self):
        self._cache = {}

    def get(self, slug: str) -> dict:
        if slug not in self._cache:
            self._cache[slug] = self._resolve(slug)
        return self._cache[slug]

    def _resolve(self, slug: str) -> dict:
        rec = {"slug": slug, "page": None, "raw": None, "reason": None,
               "_text": None, "_values": None}
        hits = sorted(SRC_DIR.rglob(f"{slug}.md")) if SRC_DIR.exists() else []
        if not hits:
            hits = sorted(WIKI_DIR.rglob(f"{slug}.md"))
        if not hits:
            rec["reason"] = "no source page in the wiki"
            return rec
        rec["page"] = hits[0]
        fm, _ = parse_fm(hits[0].read_text(encoding="utf-8"))
        raw = vi.resolve_raw(fm, slug)
        if raw is None:
            rec["reason"] = "source page exists but its converted article is not on disk"
            return rec
        rec["raw"] = raw
        return rec

    def article(self, slug: str):
        """Normalised article text + the set of numbers it prints.

        Split from `get` so the article is read from disk only when a
        numeric claim actually needs checking against it.
        """
        rec = self.get(slug)
        if rec["raw"] is None:
            return None, None
        if rec["_text"] is None:
            text = rec["raw"].read_text(encoding="utf-8", errors="replace")
            rec["_text"] = vi.normalize(text)
            rec["_values"] = vi.article_values(rec["_text"])
        return rec["_text"], rec["_values"]


# ---------- the audit -------------------------------------------------------

# Bookkeeping sections `verify_ingest.SKIP_SECTIONS` misses because it matches
# titles EXACTLY: this vault writes "Bibliography (APA)", "Bibliographie APA
# (sources de niveau A et D citees)", "Fichiers associes". Their entries are
# reference lines - author, year, volume, pages - so auditing them reports a
# whole bibliography as uncited numeric claims.
BIB_HEADING_RE = re.compile(
    r"^(bibliograph|references?\b|r[eé]f[eé]rences?\b|works cited|further reading"
    r"|sources? (?:in this wiki|cit[eé]es)|fichiers associ|synth[eè]ses li[eé]es"
    r"|notable references)",
    re.I,
)


def bibliography_lines(text: str) -> set:
    """Line numbers falling under a bibliography-like heading.

    `verify_ingest.claim_lines` already skips the canonical bookkeeping
    sections, but only on an exact title match. This catches the same
    sections however they are worded, by walking the headings and marking
    every line from a matching one until the next heading of the same or
    higher level.
    """
    out, skip_level = set(), None
    for i, line in enumerate(text.splitlines(), start=1):
        h = vi.HEADING_RE.match(line.strip())
        if h:
            level = len(h.group(1))
            title = h.group(2).strip().lower()
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if BIB_HEADING_RE.match(title):
                skip_level = level
            continue
        if skip_level is not None:
            out.add(i)
    return out


STRUCTURAL_RE = re.compile(r"^([-*+]\s|\d+[.)]\s|\||>)")


def claim_blocks(text: str) -> list[dict]:
    """Group hard-wrapped lines into one claim each.

    Wiki prose is hard-wrapped, so a single claim routinely spans three or
    four physical lines with its `[[source]] (p. N)` landing on a different
    line from its numbers. Auditing line by line then reports the numbers
    as uncited and the citation as claimless - both false.

    A block is a run of consecutive claim lines (`verify_ingest.claim_lines`
    already drops blanks, headings, fences and bookkeeping sections, so a
    gap in the line numbers means a real paragraph break). A line that opens
    a structural unit - list item, table row, block quote - starts a new
    block even when it directly follows another, so table rows stay
    separate claims rather than merging into one wall of text.

    Returns dicts with the first line number, the joined text, and whether
    a page reference covers the block from its heading or its introducing
    sentence.
    """
    blocks: list[dict] = []
    prev_no = None
    for lineno, line, ctx in vi.claim_lines(text):
        stripped = line.strip()
        if prev_no is None or lineno != prev_no + 1 or STRUCTURAL_RE.match(stripped):
            blocks.append({"line": lineno, "parts": [stripped], "context_ref": ctx})
        else:
            blocks[-1]["parts"].append(stripped)
            blocks[-1]["context_ref"] = blocks[-1]["context_ref"] or ctx
        prev_no = lineno
    for b in blocks:
        b["text"] = " ".join(b["parts"])
    return blocks


# A source slug written as plain prose rather than as a wikilink:
# "chez afonso-2024", "aucune tendance chez lu-2025". The year in it is a
# name, not a result, but nothing masks it - `verify_ingest.MASKS` only
# blanks real `[[wikilinks]]`. Left alone, every such mention yields a
# spurious year token that no article "prints" as a finding.
BARE_CITATION_RE = re.compile(
    r"\b[A-Za-z][A-Za-z]+(?:-[A-Za-z]+)*-(?:19|20)\d{2}[a-z]?\b"   # slug form: afonso-2024
    r"|\b[A-Z][a-z]{2,}(?:\s+(?:et\s+al\.?|and\s+[A-Z][a-z]+))?\s+(?:19|20)\d{2}[a-z]?\b"  # APA: Ang 2015
)


def mask_bare_citations(text: str) -> str:
    """Blank out author-year slugs written outside a wikilink.

    Replaces with spaces rather than deleting, so line offsets and the
    excerpt shown in the report stay aligned with the file.
    """
    return BARE_CITATION_RE.sub(lambda m: " " * len(m.group(0)), text)


COMMA_DECIMAL_RE = re.compile(r"(?<=\d),(?=\d)")


def numeric_tokens_both(text: str) -> list[tuple[str, str]]:
    """Numbers in a claim, under both readings of a comma.

    The vault writes French decimals (`r=0,609`) while the converted
    articles print English ones (`r=0.609`). `verify_ingest.normalize`
    treats a comma between digits as a thousand separator, so `0,609`
    becomes `0609` and never matches - a false "absent from the article"
    on every French decimal in the wiki.

    So each number is carried as a pair of candidate spellings: the
    thousand-separator reading and the decimal-comma reading. A number
    counts as present when EITHER spelling is in the article, which cannot
    invent a match that is not there - the article still has to print one
    of the two.

    The two readings are paired by position. If they disagree on how many
    numbers the claim contains (they should not, both regexes see the same
    digit runs), the pairing is abandoned and only the standard reading is
    used, so a mismatch degrades to today's behaviour instead of crashing.
    """
    standard = vi.numeric_tokens(text)
    decimal = vi.numeric_tokens(COMMA_DECIMAL_RE.sub(".", text))
    if len(standard) != len(decimal):
        return [(t, t) for t in standard]
    return list(zip(standard, decimal))


def cited_slugs(line: str) -> list[str]:
    """Wikilink targets on a line, reduced to bare slugs.

    `[[papers/smith-2020|Smith 2020]]` and `[[smith-2020]]` both yield
    `smith-2020`, so a claim is grouped with its source however the link
    was written.
    """
    out = []
    for name in vi.WIKILINK_RE.findall(line):
        slug = name.strip().split("/")[-1]
        if slug and slug not in out:
            out.append(slug)
    return out


def audit_page(path: Path, resolver: SourceResolver) -> tuple[list[dict], list[dict]]:
    """Audit one derived page.

    Returns `(findings, claims)`. `findings` are the deterministic verdicts
    (things provable without a model). `claims` is the raw material for the
    semantic pass: one entry per (claim block, cited slug) pair that has a
    readable article behind it, which the caller groups by slug.
    """
    text = path.read_text(encoding="utf-8")
    rel = str(path.relative_to(REPO_ROOT))
    findings, claims = [], []
    bib = bibliography_lines(text)

    for block in claim_blocks(text):
        lineno, line, context_ref = block["line"], block["text"], block["context_ref"]
        if lineno in bib:
            continue
        slugs = cited_slugs(line)
        tokens = numeric_tokens_both(mask_bare_citations(line))

        # A numeric result with no wikilink at all cites nothing to check
        # against. Non-numeric uncited prose is left alone: on a concept
        # page it is usually connective tissue, not a result, and flagging
        # it deterministically drowns the report.
        if not slugs:
            if tokens:
                # Reported, but not as high: an uncited number is a
                # Citation Rule gap for `lint` to chase, not the drift
                # this audit exists for (a claim whose CITED source does
                # not back it). Ranking it high buries the real findings.
                findings.append(_finding(
                    rel, lineno, line, "uncited_claim", "medium",
                    "numeric result with no [[source]] wikilink to check it against",
                ))
            continue

        if not (vi.PAGE_REF_RE.search(line) or context_ref):
            findings.append(_finding(
                rel, lineno, line, "missing_page_ref", "medium",
                "claim cites a source but carries no (p. N), here or above it",
            ))

        # Split the cited slugs into the ones whose article can actually be
        # read and the ones that cannot be checked at all.
        readable = []
        for slug in slugs:
            rec = resolver.get(slug)
            if rec["page"] is None:
                findings.append(_finding(
                    rel, lineno, line, "broken_citation", "high",
                    f"[[{slug}]] resolves to no page",
                ))
            elif rec["raw"] is None:
                findings.append(_finding(
                    rel, lineno, line, "source_not_converted", "medium",
                    f"[[{slug}]]: {rec['reason']} - claim cannot be verified",
                ))
            else:
                readable.append(slug)

        if tokens and readable:
            absent, reformatted = _check_numbers(tokens, readable, resolver)
            cited_list = ", ".join(f"[[{s}]]" for s in readable)
            # When a co-cited source could not be read, a number missing
            # from the readable ones may simply belong to the unreadable
            # one. That is unprovable, not wrong - so it is reported, but
            # not as a high-severity drift.
            unreadable = len(slugs) - len(readable)
            if absent:
                findings.append(_finding(
                    rel, lineno, line, "not_in_source",
                    "medium" if unreadable else "high",
                    f"printed by none of {cited_list}: " + ", ".join(absent)
                    + (f" (but {unreadable} co-cited source(s) could not be read)"
                       if unreadable else ""),
                ))
            if reformatted:
                findings.append(_finding(
                    rel, lineno, line, "number_reformatted", "low",
                    f"{cited_list} print the same value differently "
                    "(rounding, trailing zero, sign): " + ", ".join(reformatted),
                ))

        # Queued for the semantic pass whether or not the numbers matched:
        # a present number in a wrong sentence is exactly the drift the
        # deterministic layer cannot see.
        for slug in readable:
            claims.append({
                "page": rel,
                "line": lineno,
                "text": line,
                "source": slug,
                "has_numbers": bool(tokens),
                "co_cited": [s for s in readable if s != slug],
            })

    return findings, claims


def _check_numbers(tokens, slugs, resolver) -> tuple[list[str], list[str]]:
    """Which of a block's numbers no cited source prints.

    A claim block often cites several sources at once ("[[a]] r=0,60 ;
    [[b]] r=0,45"), and nothing in the text says which number belongs to
    which paper. Attributing every number to every cited source would
    invent a finding on each. So a number is reported absent only when
    NONE of the cited, readable sources prints it - which is what makes
    the finding sound whatever the intended attribution.

    Returns `(absent, reformatted)`: absent = printed by no cited source
    in any spelling; reformatted = the value exists in at least one of
    them but is written differently (0.60 for 0,600, 3 for +3).
    """
    absent, reformatted = [], []
    for standard, decimal in tokens:
        printed, value_seen = False, False
        for slug in slugs:
            raw_norm, values = resolver.article(slug)
            if raw_norm is None:
                continue
            if (vi.token_present(standard, raw_norm)
                    or vi.token_present(decimal, raw_norm)):
                printed = True
                break
            for cand in (standard, decimal):
                try:
                    if float(vi.token_body(cand)) in values:
                        value_seen = True
                        break
                except ValueError:
                    continue
        if printed:
            continue
        (reformatted if value_seen else absent).append(standard)
    return absent, reformatted


def _finding(page, lineno, line, check, severity, detail) -> dict:
    """One deterministic verdict, in the shape the JSON report and the
    human report both read from."""
    return {
        "page": page,
        "line": lineno,
        "text": line.strip()[:300],
        "check": check,
        "severity": severity,
        "detail": detail,
    }


def build_plan(claims: list[dict], resolver: SourceResolver) -> list[dict]:
    """Group claims by (page, source) into units of work for the LLM pass.

    One group is one model call: read this article once, judge these N
    claims against it. `article_tokens` is an estimate so the caller can
    see, before spending anything, which group needs splitting (a 900 k
    token book will not fit a 200 k context window).
    """
    groups = {}
    for c in claims:
        key = (c["page"], c["source"])
        if key not in groups:
            rec = resolver.get(c["source"])
            raw = rec["raw"]
            groups[key] = {
                "page": c["page"],
                "source": c["source"],
                "source_page": str(rec["page"].relative_to(REPO_ROOT)) if rec["page"] else None,
                "article": str(raw.relative_to(REPO_ROOT)) if raw else None,
                "article_tokens": (raw.stat().st_size // CHARS_PER_TOKEN) if raw else None,
                "claims": [],
            }
        groups[key]["claims"].append(
            {"line": c["line"], "text": c["text"], "has_numbers": c["has_numbers"]}
        )
    out = list(groups.values())
    out.sort(key=lambda g: (-len(g["claims"]), g["page"], g["source"]))
    return out


# ---------- reporting -------------------------------------------------------

def target_pages(args) -> list[Path]:
    """Resolve --page / --dir into the list of pages to audit."""
    out = []
    for raw in args.page or []:
        p = Path(raw)
        if not p.is_absolute():
            p = REPO_ROOT / p
        if not p.is_file():
            sys.exit(f"no such page: {raw}")
        out.append(p)
    if args.dir:
        d = Path(args.dir)
        if not d.is_absolute():
            d = REPO_ROOT / d
        if not d.is_dir():
            sys.exit(f"no such directory: {args.dir}")
        out.extend(p for p in sorted(d.rglob("*.md")) if p.name not in SKIP_NAMES)
    if args.limit:
        out = out[: args.limit]
    return out


def report(findings, plan, pages):
    print(f"audit_claims: {len(pages)} page(s) audited")
    if not findings:
        print("  deterministic layer: nothing to flag")
    else:
        by_sev = {}
        for f in findings:
            by_sev.setdefault(f["severity"], []).append(f)
        for sev in ("high", "medium", "low"):
            group = by_sev.get(sev)
            if not group:
                continue
            print(f"\n  [{sev}] {len(group)} finding(s)")
            for f in group:
                print(f"    {f['page']}:{f['line']}  {f['check']}")
                print(f"      {f['detail']}")
                print(f"      > {f['text'][:160]}")

    total_claims = sum(len(g["claims"]) for g in plan)
    print(f"\n  semantic pass to run: {len(plan)} group(s), {total_claims} claim(s)")
    for g in plan[:12]:
        tok = g["article_tokens"]
        size = f"{tok // 1000} k tok" if tok else "?"
        print(f"    {g['page']} x [[{g['source']}]]  "
              f"{len(g['claims'])} claim(s), article {size}")
    if len(plan) > 12:
        print(f"    ... and {len(plan) - 12} more group(s)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--page", nargs="*", help="derived page(s) to audit")
    ap.add_argument("--dir", help="audit every .md under this directory")
    ap.add_argument("--limit", type=int, help="cap the number of pages")
    ap.add_argument("--plan", help="write the semantic-pass work plan here (JSON)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--fail-on", choices=["low", "medium", "high"], default="high")
    ap.add_argument("--warn-only", action="store_true", help="always exit 0")
    args = ap.parse_args()

    if not args.page and not args.dir:
        sys.exit("nothing to audit: pass --page or --dir")

    pages = target_pages(args)
    resolver = SourceResolver()
    findings, claims = [], []
    for p in pages:
        f, c = audit_page(p, resolver)
        findings.extend(f)
        claims.extend(c)

    plan = build_plan(claims, resolver)

    if args.plan:
        out = Path(args.plan)
        out.write_text(json.dumps({"groups": plan}, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        if not args.json:
            print(f"work plan written to {out}")

    if args.json:
        print(json.dumps({"findings": findings, "groups": plan},
                         indent=2, ensure_ascii=False))
    else:
        report(findings, plan, pages)

    if args.warn_only:
        return 0
    threshold = SEVERITY_ORDER[args.fail_on]
    worst = max((SEVERITY_ORDER[f["severity"]] for f in findings), default=-1)
    return 1 if worst >= threshold else 0


if __name__ == "__main__":
    sys.exit(main())
