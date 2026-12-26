#!/usr/bin/env python3
"""Convert PDF books and papers to Markdown with a local OCR engine (no API).

Default converter of the repo. Two engines, same output:
  paddle   PaddleOCR-VL-1.8 (default). Reads the page image. Layout on the CPU,
           recognition on any GPU llama.cpp supports (Vulkan on Intel Arc).
  mineru   MinerU 4. Several times faster; reads the PDF text layer if any.

Figures are cropped from the PDF itself at --dpi. Their captions come from the
PDF text layer, with coordinates, including the ones printed inside a picture;
each is paired with the closest figure on the page. A scan without text layer
falls back on the captions the OCR read.

Two resumable phases:
  1. parse     one JSON per page in .cache/<engine>/<slug>/, never redone.
  2. assemble  JSON + PDF -> <DST>/<slug>.md, <slug>_images/ with
               captions.json (read by build_figure_index.py) and report.json.

report.json is the fidelity control: every page is compared with the PDF text
layer, and pages with missing words or numbers are listed in `to_check`.

Usage
  python pdf2md/pdf2md_ocr.py SRC DST                  # every PDF under SRC
  python pdf2md/pdf2md_ocr.py DST --book SLUG FILE.pdf [--book ...]
      [--engine paddle|mineru] [--meta title="..." year=2020]
      [--parse-only | --assemble-only]
  python pdf2md/pdf2md_ocr.py DST --list books.tsv     # slug<TAB>path

Setup
  paddle   llama-server ($LLAMA_SERVER or PATH), a Python with `paddlepaddle
           "paddleocr[doc-parser]>=3.8"` ($PADDLE_PYTHON or .cache/ocr/paddle),
           both GGUF files of PaddlePaddle/PaddleOCR-VL-1.8-GGUF
           ($PADDLE_GGUF_DIR or .cache/ocr/models/paddle)
  mineru   mineru-kit from "mineru>=4.0,<5" ($MINERU_KIT, PATH or
           .cache/ocr/mineru)
New model releases are watched by tools/watch_ocr.py.
"""
import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.request
import zipfile
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
KIND = {"fig": "figure", "pho": "photo", "sch": "schema", "tab": "table",
        "box": "box", "enc": "box"}
CAPTION = re.compile(
    r"^\s*(fig(?:ure)?s?\.?|photos?|sch[\u00e9e]mas?|tableaux?|tables?|box|encadr[\u00e9e]s?)"
    r"\s*(\d+(?:\s?[.\-\u2010-\u2013]\s?(?:\d+|[IVX]+\b))*|[IVX]+\b)\s*([A-Za-z]\b(?!['\u2019]))?"
    r"\s*[.:\u2022\-\u2013\u2014]?\s*(.*)", re.I | re.S)
SKIP = {"number", "header", "footer", "header_image", "footer_image"}
BACKEND = {"paddle": "paddleocr-vl-1.8", "mineru": "mineru-4"}
GGUF, MODEL, PORT = "PaddleOCR-VL-1.8-GGUF", "PaddleOCR-VL-1.8-0.9B", 8118
VISUAL = {"image", "chart"}
BATCH = 5  # slices per OCR process
MIN_AREA = 0.004  # fraction of the page; below this a crop is an icon


def first(*cands):
    return next((str(c) for c in cands if c and Path(c).is_file()), None)


def start_server(parallel, log):
    exe = first(os.getenv("LLAMA_SERVER"), shutil.which("llama-server"), *sorted(
        Path(os.getenv("LOCALAPPDATA", "/nonexistent")).glob(
            "Microsoft/WinGet/Packages/ggml.llamacpp*/llama-server.exe")))
    d = Path(os.getenv("PADDLE_GGUF_DIR") or REPO / ".cache/ocr/models/paddle")
    if not exe or not (d / f"{GGUF}.gguf").is_file():
        sys.exit("llama-server or the PaddleOCR-VL GGUF files are missing (see docstring)")
    proc = subprocess.Popen(
        [exe, "-m", str(d / f"{GGUF}.gguf"), "--mmproj", str(d / f"{GGUF}-mmproj.gguf"),
         "--alias", MODEL, "-ngl", "99", "--host", "127.0.0.1", "--port", str(PORT),
         "-c", str(8192 * parallel), "--parallel", str(parallel),
         "--cache-ram", "0"],  # pages share no prompt, the cache would only eat RAM
        stdout=log, stderr=log)
    for _ in range(180):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2)
            return proc
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(1)
    proc.kill()
    sys.exit(f"llama-server did not start, see {log.name}")


def parse_mineru(books, chunk):
    """Same per-page JSON as the paddle engine, from mineru-kit."""
    import pymupdf
    kit = first(os.getenv("MINERU_KIT"), shutil.which("mineru-kit"),
                REPO / ".cache/ocr/mineru/Scripts/mineru-kit.exe",
                REPO / ".cache/ocr/mineru/bin/mineru-kit")
    if not kit:
        sys.exit('mineru-kit not found: pip install "mineru>=4.0,<5"')
    for slug, pdf in books:
        cache = REPO / ".cache/mineru" / slug
        cache.mkdir(parents=True, exist_ok=True)
        doc = pymupdf.open(pdf)
        todo = [p for p in range(1, len(doc) + 1) if not (cache / f"{p:04d}.json").exists()]
        for i in range(0, len(todo), chunk):
            pages = todo[i:i + chunk]
            part = pymupdf.open()  # a slice keeps page_idx relative, whatever the version
            for p in pages:
                part.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
            pf, zp = cache / "slice.pdf", cache / "slice.zip"
            part.save(pf)
            t = time.time()
            res = subprocess.run([kit, "parse", str(pf), "-o", str(zp), "-f", "zip",
                                  "--tier", "standard"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
            if res.returncode or not zp.exists():
                print(f"ERROR {slug} {pages[0]}-{pages[-1]}: {(res.stdout + res.stderr)[-500:]}")
                continue
            with zipfile.ZipFile(zp) as zf:
                data = json.loads(zf.read("structured_content.json"))
            for pg in data["pages"]:
                blocks = []
                for b in pg["blocks"]:
                    ty = "number" if b["type"] == "page_number" else b["type"]
                    blocks.append({"type": ty, "content": flat(b.get("content")),
                                   "bbox": b["bbox"]})
                    for k, new in (("captions", "figure_title"), ("footnotes", "text")):
                        blocks += [{"type": new, "content": c["content"], "bbox": c["bbox"]}
                                   for c in b.get(k, [])]
                (cache / f"{pages[pg['page_idx']]:04d}.json").write_text(json.dumps(
                    {"width": 1, "height": 1, "blocks": blocks}, ensure_ascii=False),
                    encoding="utf-8")
            pf.unlink()
            zp.unlink()
            print(f"{slug} ..{pages[-1]}/{len(doc)} | {(time.time() - t) / len(pages):.1f} s/page",
                  flush=True)


def flat(c):
    """MinerU block content is a string, or nested lists of blocks."""
    if isinstance(c, dict):
        c = c.get("content")
    if isinstance(c, list):
        return "\n".join(filter(None, map(flat, c)))
    return c if isinstance(c, str) else ""


def parse_paddle(books, chunk, parallel):
    """OCR every page that has no JSON yet. books: [(slug, pdf path)]."""
    import pymupdf
    jobs = []
    for slug, pdf in books:
        cache = REPO / ".cache/paddle" / slug
        cache.mkdir(parents=True, exist_ok=True)
        doc = pymupdf.open(pdf)
        todo = [p for p in range(1, len(doc) + 1) if not (cache / f"{p:04d}.json").exists()]
        for i in range(0, len(todo), chunk):
            pages = todo[i:i + chunk]
            part = pymupdf.open()
            for p in pages:
                part.insert_pdf(doc, from_page=p - 1, to_page=p - 1)
            f = cache / f"slice-{pages[0]:04d}.pdf"
            part.save(f)
            jobs.append({"pdf": str(f), "pages": pages, "out": str(cache), "slug": slug})
    if not jobs:
        return
    py = first(os.getenv("PADDLE_PYTHON"), REPO / ".cache/ocr/paddle/Scripts/python.exe",
               REPO / ".cache/ocr/paddle/bin/python")
    if not py:
        sys.exit("no Python with paddleocr found (see docstring)")
    if sys.platform == "win32":  # no idle sleep while this process lives
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    jf = REPO / ".cache/paddle/jobs.json"
    # fresh processes every BATCH slices, so memory cannot creep up over hours
    for i in range(0, len(jobs), BATCH):
        jf.write_text(json.dumps(jobs[i:i + BATCH]), encoding="utf-8")
        with open(REPO / ".cache/paddle/server.log", "w") as log:
            server = start_server(parallel, log)
            try:
                subprocess.run([py, __file__, "--worker", str(jf), str(parallel)], check=True)
            finally:
                server.kill()
        print(f"{time.strftime('%H:%M')} batch {i // BATCH + 1}/{-(-len(jobs) // BATCH)} done",
              flush=True)
    for j in jobs:
        Path(j["pdf"]).unlink(missing_ok=True)


def worker(jobs, parallel):
    """Runs inside the paddle environment."""
    from paddleocr import PaddleOCRVL
    ocr = PaddleOCRVL(pipeline_version="v1.8", vl_rec_backend="llama-cpp-server",
                      vl_rec_server_url=f"http://127.0.0.1:{PORT}/v1",
                      vl_rec_api_model_name=MODEL, vl_rec_max_concurrency=parallel,
                      device="cpu")
    total, done, t0 = sum(len(j["pages"]) for j in jobs), 0, time.time()
    for j in jobs:
        try:
            for i, res in enumerate(ocr.predict_iter(j["pdf"])):
                d = res.json["res"]
                keep = {"width": d["width"], "height": d["height"], "blocks": [
                    {"type": b["block_label"], "content": b["block_content"],
                     "bbox": [float(x) for x in b["block_bbox"]]}
                    for b in d["parsing_res_list"]]}
                out = Path(j["out"]) / f"{j['pages'][i]:04d}.json"
                tmp = out.with_suffix(".tmp")
                tmp.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
                tmp.replace(out)
                done += 1
        except Exception as e:  # the pages stay without JSON and are retried next run
            print(f"ERROR {j['slug']} {j['pages'][0]}-{j['pages'][-1]}: {e!r}"[:600], flush=True)
        s = (time.time() - t0) / max(done, 1)
        print(f"{time.strftime('%H:%M')} {j['slug']} ..{j['pages'][-1]} | {done}/{total} "
              f"| {s:.1f} s/page | left {(total - done) * s / 3600:.1f} h", flush=True)


def clean(t):
    t = t.replace("\u00ad", "").replace("\xa0", " ").replace("\u2009", " ")
    t = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", t)
    return " ".join(t.split())


def text_captions(page):
    """Captions in the text layer: (kind, number, text, bbox as page fractions)."""
    w, h = page.rect.width, page.rect.height
    out = []
    for blk in page.get_text("dict")["blocks"]:
        lines = blk.get("lines")
        if not lines:
            continue
        cur = None
        for ln in lines:
            s = "".join(x["text"] for x in ln["spans"])
            m = CAPTION.match(s)
            # a sentence such as "Figure 3 shows" starts a line too: a caption
            # opens its block, or follows another caption in the same block
            if m and (ln is lines[0] or cur):
                cur = {"text": s, "bbox": list(ln["bbox"])}
                out.append(cur)
            elif cur:
                cur["text"] += "\n" + s
                x, y = cur["bbox"], ln["bbox"]
                cur["bbox"] = [min(x[0], y[0]), min(x[1], y[1]),
                               max(x[2], y[2]), max(x[3], y[3])]
    res = []
    for c in out:
        txt = clean(c["text"])
        m = CAPTION.match(txt)
        if m:
            x0, y0, x1, y1 = c["bbox"]
            num = re.sub(r"\s", "", m[2]) + (m[3] or "").lower()
            num = re.sub("[\u2010-\u2013]", "-", num)
            res.append({"kind": KIND[m[1].lower().replace("\u00e9", "e")[:3]],
                        "num": num, "text": txt,
                        "bbox": [x0 / w, y0 / h, x1 / w, y1 / h]})
    return res


def gap(a, b):
    """Distance between two boxes; 0 when they touch or overlap."""
    dx = max(a[0] - b[2], b[0] - a[2], 0)
    dy = max(a[1] - b[3], b[1] - a[3], 0)
    return (dx * dx + dy * dy) ** 0.5


def pair(visuals, caps):
    """One caption per figure, closest pairs first.

    Ties at distance 0 go to the pair whose horizontal centres agree. Figures
    left over are panels of a captioned figure when they are close to its
    caption or its panels: they inherit it, marked `shared`.
    """
    def cost(v, c):
        cx = abs((v["bbox"][0] + v["bbox"][2]) - (c["bbox"][0] + c["bbox"][2])) / 2
        above = 0.02 if c["bbox"][3] <= v["bbox"][1] + 0.01 else 0
        return gap(v["bbox"], c["bbox"]) + 0.1 * cx + above
    todo = sorted(((cost(v, c), i, j) for i, v in enumerate(visuals)
                   for j, c in enumerate(caps)), key=lambda x: x[0])
    used = set()
    for d, i, j in todo:
        if d < 0.25 and "cap" not in visuals[i] and j not in used:
            visuals[i]["cap"] = caps[j]
            used.add(j)
    owners = [v for v in visuals if "cap" in v]
    for v in visuals:
        if "cap" in v or not owners:
            continue
        o = min(owners, key=lambda o: min(gap(v["bbox"], o["bbox"]),
                                          gap(v["bbox"], o["cap"]["bbox"])))
        if min(gap(v["bbox"], o["bbox"]), gap(v["bbox"], o["cap"]["bbox"])) < 0.06:
            v["cap"], v["shared"] = o["cap"], True
    return [c for j, c in enumerate(caps) if j not in used]


def label_below(page, visuals):
    """Unnumbered labels: a short line centred just under the figure.

    Atlas plates print only a muscle name there. One label per figure.
    """
    w, h = page.rect.width, page.rect.height
    lines = []
    for blk in page.get_text("dict")["blocks"]:
        for ln in blk.get("lines", []):
            t = clean("".join(x["text"] for x in ln["spans"]))
            if 2 < len(t) <= 70 and re.search(r"[^\W\d_]{3}", t):
                x0, y0, x1, y1 = ln["bbox"]
                lines.append((t, x0 / w, y0 / h, x1 / w, y1 / h))
    todo = []
    for i, v in enumerate(visuals):
        x0, _, x1, y1 = v["bbox"]
        for j, (t, a, b, c, d) in enumerate(lines):
            dy, dx = b - y1, abs((a + c) - (x0 + x1)) / 2
            if -0.01 <= dy < 0.035 and dx < 0.06 and a > x0 - 0.05 and c < x1 + 0.05:
                todo.append((dy + dx, i, j))
    used = set()
    for _, i, j in sorted(todo):
        if "label" not in visuals[i] and j not in used:
            visuals[i]["label"] = lines[j][0]
            used.add(j)


def covered(a, b):
    """Share of box a that lies inside box b."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(w, 0) * max(h, 0) / max((a[2] - a[0]) * (a[3] - a[1]), 1e-9)


def split_merged(page, blocks, caps):
    """Undo figure boxes that swallowed several pictures.

    The layout model sometimes merges neighbouring photos. The PDF knows each
    placed picture, so such a box is replaced by one box per picture, in two
    cases only: the box holds several numbered captions, or the page has none
    (atlas plates). Otherwise its pictures are the panels of one figure.
    Boxes that repeat a part of another one are dropped.
    """
    w, h = page.rect.width, page.rect.height
    figs = [c for c in caps if c["kind"] not in ("table", "box")]
    pics = []
    for im in page.get_image_info():
        x0, y0, x1, y1 = im["bbox"]
        q = {"bbox": [max(x0 / w, 0), max(y0 / h, 0), min(x1 / w, 1), min(y1 / h, 1)]}
        if 0.01 < area(q) < 0.8 and all(max(covered(q["bbox"], o["bbox"]),
                                            covered(o["bbox"], q["bbox"])) < 0.3
                                        for o in pics):
            pics.append(q)
    out = []
    for b in blocks:
        inside = [q for q in pics if b["type"] in VISUAL
                  and covered(q["bbox"], b["bbox"]) > 0.6]
        n = sum(gap(c["bbox"], b["bbox"]) < 0.01 for c in figs)
        if len(inside) > 1 and (n > 1 or not figs):
            out += [{**b, "bbox": q["bbox"]} for q in
                    sorted(inside, key=lambda q: (q["bbox"][1], q["bbox"][0]))]
        else:
            out.append(b)
    vis = [b for b in out if b["type"] in VISUAL]
    drop = {id(v) for i, v in enumerate(vis) for j, o in enumerate(vis)
            if i != j and covered(v["bbox"], o["bbox"]) > 0.8
            and (area(o), -j) > (area(v), -i)}
    return [b for b in out if id(b) not in drop]


def toc_sections(doc):
    """pdf page -> "Chapter > Section" from the PDF outline."""
    # some outlines only list the files the PDF was assembled from
    toc = [e for e in doc.get_toc() if not re.search(r"\.(pdf|indd|docx?)$", e[1].strip(), re.I)]
    path, out, k = [], {}, 0
    toc.sort(key=lambda e: e[2])
    for p in range(1, len(doc) + 1):
        while k < len(toc) and toc[k][2] <= p:
            lvl, title, _ = toc[k]
            path = [x for x in path if x[0] < lvl] + [(lvl, clean(title))]
            k += 1
        out[p] = " > ".join(t for _, t in path)
    return out


def area(b):
    x0, y0, x1, y1 = b["bbox"]
    return (x1 - x0) * (y1 - y0)


def words(t):
    """Comparable tokens: no tags, no hyphens, no layout."""
    t = html.unescape(re.sub(r"<[a-zA-Z/][^>]*>", " ", t))
    t = unicodedata.normalize("NFKC", t).replace("\u00ad", "").replace("\u03bc", "\u00b5")
    t = re.sub(r"[-\u2010-\u2013]\s*", "", t.lower())
    return Counter(re.findall(r"\d+(?:[.,]\d+)?|[^\W\d_]+", t))


def assemble(pdf, dst, slug, meta, dpi, engine):
    import pymupdf
    doc = pymupdf.open(pdf)
    cache = REPO / ".cache" / engine / slug
    slug = Path(slug).name
    img_dir = dst / f"{slug}_images"
    img_dir.mkdir(parents=True, exist_ok=True)
    out, records, orphans, check, missing = [], [], [], [], []
    heading, seen, tot, hit = "", {}, 0, 0
    sections = toc_sections(doc)
    has_toc = any(sections.values())
    for pno in range(1, len(doc) + 1):
        f = cache / f"{pno:04d}.json"
        if not f.exists():
            missing.append(pno)
            out.append(f"<!-- pdf-page: {pno} | OCR MISSING -->")
            continue
        data, page = json.loads(f.read_text(encoding="utf-8")), doc[pno - 1]
        blocks, W, H = data["blocks"], data["width"], data["height"]
        for b in blocks:
            x0, y0, x1, y1 = b["bbox"]
            b["bbox"] = [x0 / W, y0 / H, x1 / W, y1 / H]
        label = next((b["content"].strip() for b in blocks if b["type"] == "number"), "")
        if not has_toc:  # running head and foot name the part and the chapter
            run = [clean(b["content"]) for b in blocks if b["type"] in ("header", "footer")]
            sections[pno] = " > ".join(dict.fromkeys(t for t in run if len(t) > 3))
        out.append(f"<!-- pdf-page: {pno}" + (f" | page: {label}" if label else "") + " -->")
        caps = text_captions(page)
        blocks = split_merged(page, blocks, caps)
        vis = [b for b in blocks if b["type"] in VISUAL and area(b) >= MIN_AREA]
        tabs = [b for b in blocks if b["type"] == "table"]
        if not caps:  # scan: use the captions the OCR read
            for b in blocks:
                m = CAPTION.match(clean(b["content"]))
                if b["type"] == "figure_title" and m:
                    caps.append({"kind": KIND[m[1].lower().replace("\u00e9", "e")[:3]],
                                 "num": re.sub(r"\s", "", m[2]) + (m[3] or "").lower(),
                                 "text": clean(b["content"]), "bbox": b["bbox"]})
        left = pair(vis, [c for c in caps if c["kind"] not in ("table", "box")])
        label_below(page, [v for v in vis if "cap" not in v])
        pair(tabs, [c for c in caps if c["kind"] == "table"])
        # a screenshot of the EMG machine is often read as a table
        left = pair([t for t in tabs if "cap" not in t], left)
        orphans += [{"page": pno, "caption": c["text"]} for c in left]
        for b in blocks:
            ty, txt = b["type"], b["content"].strip()
            if ty in SKIP:
                continue
            if ty in ("doc_title", "paragraph_title"):
                if txt:
                    heading = clean(txt)
                    out.append(("# " if ty == "doc_title" else "## ") + heading)
                continue
            if any(b is v for v in vis) or ty == "table":
                cap = b.get("cap")
                text = cap["text"] if cap else b.get("label", "")
                kind = cap["kind"] if cap else ("table" if ty == "table" else "image")
                num = cap["num"] if cap else ""
                base = f"p{pno:04d}-{kind}" + (f"-{num}" if num else "")
                base = re.sub(r"[^\w\-]", "-", base)
                seen[base] = seen.get(base, 0) + 1
                name = f"{base}_{seen[base]}.webp"
                r = page.rect
                x0, y0, x1, y1 = b["bbox"]
                clip = pymupdf.Rect(r.x0 + x0 * r.width - 2, r.y0 + y0 * r.height - 2,
                                    r.x0 + x1 * r.width + 2, r.y0 + y1 * r.height + 2) & r
                page.get_pixmap(dpi=dpi, clip=clip).pil_save(img_dir / name, quality=88)
                records.append({
                    "file": name, "pdf_page": pno, "page": label, "kind": kind,
                    "number": num, "caption": text,
                    "shared_caption": bool(b.get("shared")),
                    "section": sections[pno] or heading, "bbox": b["bbox"]})
                alt = f"{kind} {num}".strip() if num else (text or sections[pno] or heading)[-80:]
                out.append(f"![{alt.replace('[', '(').replace(']', ')')}]({slug}_images/{name})")
                if text:
                    out.append(f"*{text}*")
                if txt:
                    out.append(re.sub(r"\s(?:style|border)=(?:'[^']*'|\"[^\"]*\"|\d+)", "", txt))
                continue
            if txt:
                out.append(txt)
        ref = words(page.get_text())
        got = words(" ".join(b["content"] for b in blocks) + " "
                    + " ".join(b["cap"]["text"] for b in vis if "cap" in b))
        n, k = sum(ref.values()), sum((ref & got).values())
        tot, hit = tot + n, hit + k
        nums = Counter({w: c for w, c in ref.items() if w[0].isdigit()}) - got
        extra = sum((got - ref).values())
        if n >= 20 and (k / n < 0.93 or sum(nums.values()) > 3 or extra > 0.15 * n + 10):
            check.append({"page": pno, "recall": round(k / n, 3), "extra_words": extra,
                          "missing_numbers": sorted(nums.elements())[:30]})
    front = {"source_pdf": str(pdf), "title": pdf.stem, **meta,
             "pdf_pages": len(doc), "backend": BACKEND[engine]}
    head = "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n"
                             for k, v in front.items()) + "---\n\n"
    (dst / f"{slug}.md").write_text(head + "\n\n".join(out) + "\n", encoding="utf-8")
    (img_dir / "captions.json").write_text(
        json.dumps(records, indent=1, ensure_ascii=False), encoding="utf-8")
    figs = [r for r in records if r["kind"] != "table"]
    rep = {"slug": slug, "pages": len(doc), "pages_missing": missing,
           "word_recall": round(hit / tot, 4) if tot else None,
           "figures": len(figs), "with_caption": sum(bool(r["caption"]) for r in figs),
           "shared": sum(r["shared_caption"] for r in figs),
           "tables": len(records) - len(figs),
           "captions_without_figure": orphans, "to_check": check}
    (img_dir / "report.json").write_text(
        json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({**rep, "captions_without_figure": len(orphans),
                      "to_check": len(check)}, ensure_ascii=False), flush=True)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["--worker"]:
        return worker(json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")),
                      int(sys.argv[3]))
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("paths", nargs="+", type=Path, metavar="[SRC] DST")
    ap.add_argument("--engine", choices=list(BACKEND), default="paddle")
    ap.add_argument("--book", nargs=2, action="append", default=[], metavar=("SLUG", "PDF"))
    ap.add_argument("--list", type=Path, help="TSV file: slug<TAB>pdf path")
    ap.add_argument("--meta", nargs="*", default=[], metavar="KEY=VALUE")
    ap.add_argument("--dpi", type=int, default=200, help="resolution of the figure crops")
    ap.add_argument("--chunk", type=int, default=20)
    ap.add_argument("--parallel", type=int, default=4)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--parse-only", action="store_true")
    g.add_argument("--assemble-only", action="store_true")
    a = ap.parse_args()
    books = [(s, Path(p).resolve()) for s, p in a.book]
    if a.list:
        books += [(s, Path(p).resolve()) for s, p in (
            ln.split("\t") for ln in a.list.read_text(encoding="utf-8").splitlines() if ln)]
    if len(a.paths) > 2:
        ap.error("expected [SRC] DST")
    dst = a.paths[-1]
    if len(a.paths) == 2:  # mirror SRC, skip what is already converted
        src = a.paths[0].resolve()
        for f in sorted(src.rglob("*.pdf")):
            rel = f.relative_to(src).with_suffix("")
            if a.assemble_only or not (dst / f"{rel.as_posix()}.md").exists():
                books.append((rel.as_posix(), f))
        if not books:
            print("nothing to convert")
            return
    if not books:
        ap.error("give --book or --list")
    absent = [str(p) for _, p in books if not p.is_file()]
    if absent:
        ap.error("not found: " + ", ".join(absent))
    if not a.assemble_only:
        if a.engine == "paddle":
            parse_paddle(books, a.chunk, a.parallel)
        else:
            parse_mineru(books, a.chunk)
    if not a.parse_only:
        for slug, pdf in books:
            out = dst / Path(slug).parent
            out.mkdir(parents=True, exist_ok=True)
            assemble(pdf, out, slug, dict(m.split("=", 1) for m in a.meta), a.dpi, a.engine)


if __name__ == "__main__":
    main()
