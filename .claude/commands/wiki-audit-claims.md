---
description: Audit a concept / synthesis / method page for citation drift - results stated on the page that the cited source never reports. Deterministic pass first (free), then a Haiku verdict per claim.
argument-hint: "<page path or page name> [--dir <folder>] [--apply]"
---

Audit derived pages for **citation drift**: a result written on a concept,
synthesis, method or recommendation page that the source it cites does not
actually report.

Arguments: $ARGUMENTS - a page path (`wiki/<vault>/syntheses/x.md`), a bare
page name, or `--dir wiki/<vault>/concepts` to sweep a folder. `--apply`
means fix the confirmed findings; without it, report only.

This is the mirror of `verify_ingest.py`. That one asks "the source I just
ingested, are its numbers real?". This one starts from a page and asks
"every claim here, does its cited source back it?".

# Procedure

## 1. Deterministic pass (free, always first)

```bash
python tools/audit_claims.py --page <path> --plan /tmp/claims-plan.json
```

It reports what is provable without a model - uncited numeric results,
wikilinks that resolve to nothing, sources whose article is not on disk,
and numbers no cited source prints - and writes the work plan for step 2.

Read its output. If it flags `not_in_source` at high severity, those are
already findings: the number is in no cited article, in any notation.

Note the `source_not_converted` count. Those claims cannot be audited at
all; say so in the report rather than passing over it silently.

## 2. Semantic pass (Haiku, one agent per group)

The plan groups claims by `(page, source)` - one article read, N claims
judged. Launch the groups **in parallel**, in one message, one
`claim-auditor` per group:

```
Agent(subagent_type=claim-auditor, prompt="<the group's JSON object, verbatim>")
```

Cap a batch at about 10 agents and let it finish before the next, so a
large sweep stays legible. Skip any group whose `article_tokens` exceeds
150000 and report it as needing a manual read - tell the user rather than
letting the agent silently truncate a book.

Each agent returns a JSON array of verdicts. Collect them all.

## 3. Report

Merge the deterministic findings and the verdicts into one report, ordered
by severity:

1. `contradicted` - the article says the opposite. Worst case.
2. `not_found` at high confidence, and `not_in_source` from step 1.
3. `not_found` at low confidence - to re-read by hand.
4. `unverifiable` - grouped by cause (conversion damage, missing page).
5. `missing_page_ref`, `broken_citation` - hygiene, not drift.

For each finding give `page:line`, the claim as written, the cited source,
and the agent's evidence. Never report a verdict without the evidence that
justifies it.

State plainly how much of the page could NOT be checked. An audit that
verified 40 claims out of 90 and does not say so reads as a clean bill of
health.

## 4. Fix (only with `--apply`, and only what is confirmed)

For each confirmed finding, in order of preference:

1. **The claim is right, the citation is wrong** - repoint the wikilink to
   the source that does report it. Most common outcome on a synthesis
   written from several papers at once.
2. **The number is wrong** - correct it to what the article prints,
   verbatim.
3. **The claim overreaches** - narrow it to what was measured (population,
   condition, significance).
4. **Nothing supports it** - remove the claim, and note the removal in the
   page's log entry.

Never delete a claim on a `low` confidence verdict or an `unverifiable`
one. Re-read the article yourself first, and if it is a conversion
artefact, mark it on the page as read-off-a-figure or lost-in-conversion
rather than deleting a real result.

Do not touch anything the audit did not flag.

# Cost

The deterministic pass is free. The semantic pass reads each cited article
once per audited page: a synthesis citing 14 sources of ~15 k tokens costs
a few cents on Haiku. Sweeping a whole folder with `--dir` multiplies that
by the number of pages, so start with one page.
