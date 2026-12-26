#!/usr/bin/env python3
"""Watch for OCR models newer or better than the ones pdf2md_ocr.py runs.

Three public sources, no key, nothing about the user or the vault is sent:
  - OmniDocBench leaderboard: models scoring above the one in use
  - Hugging Face: new releases of the followed families
  - PyPI: new versions of paddleocr and mineru

It only reports. Switching engine stays a human decision, after a test on real
pages: leaderboard scores are often self-reported and do not cover EMG traces.

What is in use lives in tools/data/ocr_models.json. The SessionStart hook runs
`--hook`: at most one check a week, and silence unless something new appeared
since the last notice.

Usage
  python tools/watch_ocr.py            # full report now
  python tools/watch_ocr.py --hook     # weekly, new items only, JSON for the hook
"""
import argparse
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "data/ocr_models.json"
STATE = HERE / ".cache/ocr_watch.json"
BOARD = "https://raw.githubusercontent.com/opendatalab/OmniDocBench/main/README.md"
WEEK = 7 * 86400


def get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "ocr-watch"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def leaderboard(text):
    """{model: (size, overall)} from the first end-to-end table."""
    rows = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S):
        c = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip()
             for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        for i, v in enumerate(c[:5]):  # the first columns may be row-spanned
            if i >= 2 and re.fullmatch(r"\d{2}\.\d+", v):
                rows.setdefault(c[0], (c[i - 1], float(v)))
                break
    return rows


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def check(cfg, timeout):
    """Returns (items, errors); an item is (stable key, sentence)."""
    items, errors, use = [], [], cfg["in_use"]
    try:
        rows = leaderboard(get(BOARD, timeout))
        ours = rows.get(use["leaderboard"])
        if not ours:
            errors.append(f"OmniDocBench: {use['leaderboard']} not found, table format changed?")
        else:
            for m, (size, score) in sorted(rows.items(), key=lambda x: -x[1][1]):
                if score > ours[1]:
                    items.append((f"board:{m}", f"OmniDocBench: {m} ({size}) scores {score}, "
                                  f"above {use['leaderboard']} ({ours[1]})"))
    except Exception as e:
        errors.append(f"OmniDocBench: {e}")
    for f in cfg["families"]:
        q = urllib.parse.urlencode({"author": f["author"], "search": f["search"],
                                    "sort": "createdAt", "direction": -1, "limit": 10})
        try:
            for m in json.loads(get(f"https://huggingface.co/api/models?{q}", timeout)):
                day = m.get("createdAt", "")[:10]
                if day > f["newest_known"]:
                    items.append((f"hf:{m['id']}", f"Hugging Face: {m['id']} published {day}"))
        except Exception as e:
            errors.append(f"Hugging Face {f['author']}: {e}")
    for pkg, have in use["pypi"].items():
        try:
            new = json.loads(get(f"https://pypi.org/pypi/{pkg}/json", timeout))["info"]["version"]
            if vtuple(new) > vtuple(have):
                items.append((f"pypi:{pkg}:{new}", f"PyPI: {pkg} {new} (in use: {have})"))
        except Exception as e:
            errors.append(f"PyPI {pkg}: {e}")
    return items, errors


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--hook", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.is_file() else {}
    if a.hook and time.time() - state.get("checked", 0) < WEEK:
        return
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    items, errors = check(cfg, 4 if a.hook else 20)
    told = set(state.get("told", []))
    fresh = [t for k, t in items if k not in told]
    # an offline start is not a check: try again next session
    done = time.time() if len(errors) < 2 + len(cfg["families"]) else state.get("checked", 0)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"checked": done, "told": sorted(
        told | {k for k, _ in items})}, indent=1), encoding="utf-8")
    if a.hook:
        if fresh:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "SessionStart", "additionalContext":
                "OCR watch (tools/watch_ocr.py), new since the last notice:\n- "
                + "\n- ".join(fresh) + "\nMention it to the user in one line. Do not switch "
                "or install anything unless they ask."}}))
        return
    print(f"In use: {cfg['in_use']['leaderboard']} | "
          + ", ".join(f"{k} {v}" for k, v in cfg["in_use"]["pypi"].items()))
    print("\n".join(f"- {t}" for _, t in items) or "Nothing newer or better found.")
    for e in errors:
        print(f"! {e}")


if __name__ == "__main__":
    main()
