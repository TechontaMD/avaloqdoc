#!/usr/bin/env python3
"""Offline measurement of code blocks and tables across the crawled corpus (issue #10).

Reads the raw HTML recorded in the crawl state, never the network. Two parts:

* source inventory: what the HTML contains (``<pre>`` blocks, language hints, table features),
  for the pages `build` would emit (roots in ``flare.roots``, not in ``flare.exclude_sections``);
* output check: what ``avaloqdoc.extract.extract_document`` makes of it (tagged fences,
  multi-line code that survives with its line breaks, pipe-table shape).

The output check goes through the project's own converter, so rerunning the script after a
change to ``extract.py`` measures that change.

Usage (from the repository root):
    .venv/bin/python scripts/measure_corpus.py [--exclude-section NAME]... [--json OUT]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from multiprocessing import Pool
from pathlib import Path
from typing import Any

from bs4 import Tag

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from avaloqdoc.config import Config, ExtractConfig, load_config  # noqa: E402
from avaloqdoc.extract import (  # noqa: E402
    code_lines,
    content_container,
    extract_document,
    fence_language,
    language_of,
    needs_html_table,
)
from avaloqdoc.flare import clean_name, is_excluded, normalize_sections  # noqa: E402
from avaloqdoc.state import in_configured_scope  # noqa: E402

SEPARATOR_ROW = re.compile(r"\s*\|(\s*:?-{3,}:?\s*\|)+\s*")
INLINE_CODE = re.compile(r"`[^`]*`")
FLAT_FENCE = re.compile(r"```.+?```")
LIST_MARKER = re.compile(r"^(?:\d+[.)]|[-*+])\s+(?=```)")
QUOTE_MARKERS = re.compile(r"^(?:\s*>\s?)+")  # a block inside a blockquote is still a block
TAGGED_FLAT = re.compile(r"```[A-Za-z0-9_+#.-]+ ")
UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")

_CFG: ExtractConfig | None = None
_ROOT: Path | None = None


def squash(line: str) -> str:
    """Whitespace-insensitive form of a line (the source uses NBSP freely inside code)."""
    return "".join(line.split())


def squashed_lines(pre: Tag) -> list[str]:
    """Code lines normalised the way the output lines are (quote markers, whitespace)."""
    return [sq for sq in (squash(QUOTE_MARKERS.sub("", ln)) for ln in code_lines(pre)) if sq]


def column_count(row: str) -> int:
    row = INLINE_CODE.sub("x", row.strip())
    return len(UNESCAPED_PIPE.split(row.strip("|")))


def section_of(rec: dict[str, Any]) -> str:
    """Top breadcrumb level, folded the way `build` folds it."""
    crumbs = [c for c in (clean_name(c) for c in rec.get("toc_path") or []) if c]
    crumbs = [c for c in crumbs if c.lower() != "home"]
    return crumbs[0] if crumbs else "(no toc_path)"


def _init(cfg: ExtractConfig, root: Path) -> None:
    global _CFG, _ROOT
    _CFG, _ROOT = cfg, root


def analyse(item: tuple[str, dict[str, Any]]) -> tuple[str, Counter[str], Counter[str]]:
    """Return (section, counters, language histogram) for one page."""
    url, rec = item
    assert _CFG is not None and _ROOT is not None
    c: Counter[str] = Counter(pages=1)
    langs: Counter[str] = Counter()
    html = (_ROOT / rec["raw_path"]).read_text(encoding="utf-8", errors="replace")
    markdown = extract_document(html, url, _CFG).markdown
    md_lines = [QUOTE_MARKERS.sub("", ln) for ln in markdown.splitlines()]
    # Every non-blank output line, squashed, one per line: a code block is "kept" only if all
    # of its lines appear here as consecutive whole lines.
    md_text = "\n" + "\n".join(sq for sq in map(squash, md_lines) if sq) + "\n"

    # The same element the converter works on (after the strip selectors).
    main = content_container(html, url, _CFG)

    for crumb in rec.get("toc_path") or []:
        folded = clean_name(crumb)
        if folded != crumb:
            c["crumbs_unfolded_in_manifest"] += 1
        if clean_name(folded) != folded or any(ch in folded for ch in "\u00a0\u200b\ufeff\u00ad"):
            c["crumbs_unfolded_after_clean"] += 1

    # --- source inventory: code blocks -------------------------------------------------
    pres = main.find_all("pre")
    if pres:
        c["pages_with_pre"] += 1
    for pre in pres:
        lang = language_of(pre)
        table = pre.find_parent("table")
        in_table = table is not None
        lines = squashed_lines(pre)
        where = "in_table" if in_table else "outside"
        # The converter's own rule for where a tag may be written; a <pre> with no text at
        # all produces no fence.
        if fence_language(pre) and pre.get_text() != "":
            c["pre_taggable"] += 1
        c["pre"] += 1
        c[f"pre_{where}"] += 1
        c[f"pre_{where}_{'hinted' if lang else 'unhinted'}"] += 1
        if lang:
            c["pre_hinted"] += 1
            langs[lang] += 1
        if len(lines) > 1:
            c[f"pre_{where}_multiline"] += 1
            # output check: is every code line still a line of its own, in order?
            if "\n" + "\n".join(lines) + "\n" in md_text:
                c[f"multiline_{where}_kept"] += 1
            else:
                c[f"multiline_{where}_flattened"] += 1

    # --- source inventory: tables ------------------------------------------------------
    tables = [t for t in main.find_all("table") if t.find_parent("table") is None]
    if tables:
        c["pages_with_table"] += 1
    for tbl in tables:
        cells = [x for x in tbl.find_all(["td", "th"]) if x.find_parent("table") is tbl]
        feats = {
            "nested_table": tbl.find("table") is not None,
            "row_or_colspan": any(
                (x.get(a) or "1") not in ("1", "") for x in cells for a in ("rowspan", "colspan")
            ),
            "no_th": tbl.find("th") is None,
            "list_in_cell": any(x.find(["ul", "ol"]) for x in cells),
            "multiline_code_in_cell": needs_html_table(tbl),
        }
        c["tables"] += 1
        for name, present in feats.items():
            if present:
                c[f"table_{name}"] += 1
        structural = feats["nested_table"] or feats["row_or_colspan"]
        if structural or feats["multiline_code_in_cell"]:
            c["table_at_risk"] += 1
        elif feats["no_th"] or feats["list_in_cell"]:
            c["table_cosmetic"] += 1
        else:
            c["table_plain"] += 1

    # --- output check: fences and pipe tables in the converted Markdown ---------------
    in_fence = False
    block: list[str] = []

    def close_block() -> None:
        if not block:
            return
        c["md_table_blocks"] += 1
        if len(block) < 2 or not SEPARATOR_ROW.fullmatch(block[1]):
            c["md_table_no_header_row"] += 1
        if len({column_count(r) for r in block}) > 1:
            c["md_table_uneven_columns"] += 1
        block.clear()

    for line in md_lines:
        stripped = LIST_MARKER.sub("", line.strip())  # a list item may open with a fence
        if stripped.startswith("```") and not FLAT_FENCE.search(stripped):
            if not in_fence:
                c["fences"] += 1
                if stripped[3:].strip():
                    c["fences_tagged"] += 1
            in_fence = not in_fence
            close_block()
            continue
        if not in_fence and stripped == "<table>":
            c["md_html_tables"] += 1
        if not in_fence and stripped.startswith("|"):
            block.append(stripped)
            flat = FLAT_FENCE.findall(stripped)
            c["md_flat_code_in_row"] += len(flat)
            c["md_tagged_code_in_row"] += sum(1 for f in flat if TAGGED_FLAT.match(f))
        else:
            close_block()
    close_block()
    return section_of(rec), c, langs


def measure(cfg: Config, workers: int, limit: int | None, exclude: set[str]) -> dict[str, Any]:
    state = json.loads(cfg.paths.state_file.read_text(encoding="utf-8"))
    excluded = normalize_sections(cfg.flare.exclude_sections)
    items = [
        (url, rec)
        for url, rec in state["pages"].items()
        if rec.get("raw_path")
        and rec.get("status") == 200
        and in_configured_scope(rec, cfg.flare.roots)
        and not is_excluded(rec.get("toc_path") or [], rec.get("toc_title") or "", excluded)
        and section_of(rec) not in exclude
    ][:limit]
    total: Counter[str] = Counter()
    langs: Counter[str] = Counter()
    sections: dict[str, Counter[str]] = {}
    with Pool(workers, initializer=_init, initargs=(cfg.extract, cfg.root)) as pool:
        for section, c, page_langs in pool.imap_unordered(analyse, items, chunksize=100):
            total.update(c)
            langs.update(page_langs)
            sections.setdefault(section, Counter()).update(c)
    return {
        "excluded_sections": sorted(exclude),
        "total": dict(total),
        "languages": dict(langs.most_common()),
        "sections": {k: dict(v) for k, v in sections.items()},
    }


def report(result: dict[str, Any]) -> str:
    t: Counter[str] = Counter(result["total"])

    def pct(part: int, whole: int) -> str:
        return f"{100 * part / whole:5.1f}%" if whole else "    -"

    excluded = ", ".join(result["excluded_sections"]) or "none"
    out = [
        f"pages analysed            {t['pages']:7d}   (excluded sections: {excluded})",
        "",
        "SOURCE: code blocks",
        f"  <pre> total             {t['pre']:7d}   on {t['pages_with_pre']} pages",
        f"  with language class     {t['pre_hinted']:7d}   {pct(t['pre_hinted'], t['pre'])}",
        f"  outside tables          {t['pre_outside']:7d}   hinted {t['pre_outside_hinted']}, "
        f"unhinted {t['pre_outside_unhinted']}, multi-line {t['pre_outside_multiline']}",
        f"  inside tables           {t['pre_in_table']:7d}   hinted {t['pre_in_table_hinted']}, "
        f"unhinted {t['pre_in_table_unhinted']}, multi-line {t['pre_in_table_multiline']}",
        "  languages: " + ", ".join(f"{k} {v}" for k, v in result["languages"].items()),
        "",
        "SOURCE: tables (outermost)",
        f"  tables total            {t['tables']:7d}   on {t['pages_with_table']} pages",
        f"  plain                   {t['table_plain']:7d}   {pct(t['table_plain'], t['tables'])}",
        f"  cosmetic risk only      {t['table_cosmetic']:7d}   "
        f"{pct(t['table_cosmetic'], t['tables'])}   (no <th>, or a list in a cell)",
        f"  structure at risk       {t['table_at_risk']:7d}   "
        f"{pct(t['table_at_risk'], t['tables'])}   (nested, row/colspan, multi-line code)",
    ]
    feats = ("nested_table", "row_or_colspan", "multiline_code_in_cell", "no_th", "list_in_cell")
    for feat in feats:
        out.append(f"    {feat:22s}{t['table_' + feat]:7d}")
    out += [
        "",
        "OUTPUT: converted Markdown",
        f"  fences                  {t['fences']:7d}   tagged {t['fences_tagged']} "
        f"(taggable: {t['pre_taggable']} hinted <pre> not in a pipe table)",
        f"  multi-line code kept    {t['multiline_outside_kept']:7d}   outside tables, "
        f"flattened {t['multiline_outside_flattened']}",
        f"  multi-line code kept    {t['multiline_in_table_kept']:7d}   inside tables, "
        f"flattened {t['multiline_in_table_flattened']}",
        f"  code squeezed into a table row ('``` x ```') {t['md_flat_code_in_row']}, "
        f"with a language tag glued on {t['md_tagged_code_in_row']}",
        f"  <table> tags written    {t['md_html_tables']:7d}   (HTML-skeleton tables, nested "
        "ones counted too)",
        f"  pipe-table blocks       {t['md_table_blocks']:7d}   without header row "
        f"{t['md_table_no_header_row']}, uneven columns {t['md_table_uneven_columns']}",
        f"  TOC names with invisible characters: {t['crumbs_unfolded_in_manifest']} in the "
        f"manifest, {t['crumbs_unfolded_after_clean']} after folding",
        "",
        "BY SECTION: pages / <pre> / hinted / in-table multi-line / tables / at risk",
    ]
    for name, raw in sorted(result["sections"].items(), key=lambda kv: -kv[1].get("pages", 0)):
        s: Counter[str] = Counter(raw)
        out.append(
            f"  {s['pages']:6d} {s['pre']:6d} {s['pre_hinted']:6d} "
            f"{s['pre_in_table_multiline']:6d} {s['tables']:6d} {s['table_at_risk']:6d}  {name!r}"
        )
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=None, help="config file (default: config/avaloq.yaml)")
    ap.add_argument("--json", type=Path, default=None, help="also write the aggregates as JSON")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 2))
    ap.add_argument("--limit", type=int, default=None, help="analyse only the first N pages")
    ap.add_argument(
        "--exclude-section",
        action="append",
        default=[],
        metavar="NAME",
        help="skip a top-level section, as named in the BY SECTION list (repeatable)",
    )
    args = ap.parse_args()
    cfg = load_config(args.config) if args.config else load_config()
    result = measure(cfg, args.workers, args.limit, set(args.exclude_section))
    print(report(result))
    if args.json:
        text = json.dumps(result, indent=2, sort_keys=True)
        args.json.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
