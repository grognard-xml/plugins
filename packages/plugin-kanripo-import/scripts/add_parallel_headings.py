#!/usr/bin/env python3
"""Add Wikisource section headings to Kanripo juans punctuated before transfers kept them.

Until grognard-xml/grognard#60 a Wikisource punctuation transfer dropped the parallel's section
headings, so juans punctuated from it (太平御覽 from zh.wikisource) have none. This adds them
the way the transfer now does, without re-running it: each juan's Wikisource page is fetched and
its headings placed by ``insert_parallel_source_headings`` (a juan's own heading line, e.g.
``<p>日下</p>``, becomes the ``<head>``; a heading whose section starts mid-paragraph is skipped
unless ``--split-paragraphs`` is given, which splits that paragraph at the heading). Only
``<div>``/``<head>`` are added, duplicate heading lines removed and, with ``--split-paragraphs``,
paragraphs split; punctuation, tagging and every other edit made since import are left as they
are. ``--report FILE`` writes the headings still left out to a TSV, with the heading before each
and the start of its section, to place by hand.

DRY RUN by default: reports what would change and writes nothing. With ``--write-dir DIR`` the
*changed* files are written there (same names), to diff against the project and copy back by
hand. Project files are never modified by this script.

The juan number in each file name (``KR3k0012_004.xml`` -> 4) fills ``--page``. Fetched pages
are cached as HTML (``--cache``) and parsed on every run, so a second run makes no requests and
still picks up fixes to the parser.

    add_parallel_headings.py "…/imported/kanripo/KR3k0012 太平御覽"
    add_parallel_headings.py DIR --juan 1-20 --write-dir /tmp/tpyl-heads
    add_parallel_headings.py DIR --split-paragraphs --write-dir /tmp/tpyl-heads --report left.tsv
    add_parallel_headings.py DIR --page "太平御覽/{n:04d}" --api-host zh.wikisource.org
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from lxml import etree

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PLUGIN_ROOT / "python"))

from kanripo_import.paragraph_align import (  # noqa: E402
    _HEADING_NOTE_RE,
    insert_parallel_source_headings,
    normalize_para_key,
)

_WIKISOURCE_MODULE = _PLUGIN_ROOT / "scripts" / "wikisource-parallel.mjs"
_JUAN_NUMBER_RE = re.compile(r"_(\d+)\.xml$")
_BODY_RE = re.compile(r"(<body\b[^>]*>)(.*)(</body>)", re.DOTALL)
_HEAD_RE = re.compile(r"<head\b[^>]*>(.*?)</head>", re.DOTALL)
_NOTE_RE = re.compile(r"<note\b.*?</note>", re.DOTALL)

# Fetch one page's HTML (mode "fetch"), or parse HTML from stdin into rows (mode "rows"), with
# the same code the transfer's fetch uses.
_NODE_HELPER = """
const [moduleUrl, mode, apiHost, page] = process.argv.slice(1);
const m = await import(moduleUrl);
if (mode === 'fetch') {
  const data = await m.mediaWikiGet(apiHost, {
    action: 'parse', page, prop: 'text', format: 'json', disableeditsection: '1',
  });
  console.log(JSON.stringify(data.error
    ? { error: data.error.info || data.error.code }
    : { html: data.parse.text['*'] }));
} else {
  let html = '';
  for await (const chunk of process.stdin) html += chunk;
  console.log(JSON.stringify(m.htmlToParallelRows(html)));
}
"""


def parse_juan_filter(spec: str | None) -> set[int] | None:
    if not spec:
        return None
    wanted: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            low, high = part.split("-", 1)
            wanted.update(range(int(low), int(high) + 1))
        elif part:
            wanted.add(int(part))
    return wanted


def _node(mode: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            _NODE_HELPER,
            _WIKISOURCE_MODULE.resolve().as_uri(),
            mode,
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def fetch_rows(api_host: str, page: str, cache_dir: Path) -> tuple[list[dict] | None, str | None, bool]:
    """Rows for ``page``. The page's HTML is cached and parsed on every run, so a fix to the
    parser applies without fetching again. Returns (rows, error, fetched)."""
    cache_file = cache_dir / api_host / (page.replace("/", "__") + ".html.json")
    fetched = False
    if cache_file.exists():
        page_data = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        done = _node("fetch", api_host, page)
        fetched = True
        if done.returncode != 0:
            # Not cached: a network failure should be retried on the next run.
            return None, (done.stderr.strip().splitlines() or ["node failed"])[-1], fetched
        page_data = json.loads(done.stdout)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(page_data, ensure_ascii=False), encoding="utf-8")
    if page_data.get("error"):
        return None, page_data["error"], fetched
    done = _node("rows", stdin=page_data.get("html") or "")
    if done.returncode != 0:
        return None, (done.stderr.strip().splitlines() or ["node failed"])[-1], fetched
    return json.loads(done.stdout), None, fetched


def heading_key(text: str) -> set[str]:
    plain = _NOTE_RE.sub("", text)
    return {normalize_para_key(plain), normalize_para_key(_HEADING_NOTE_RE.sub("", plain))} - {""}


def report_lines(rows: list[dict], left_out: list[str]) -> list[str]:
    """For each heading left out: the heading before it in the source and the start of its
    section, enough to find the spot in the juan by hand."""
    lines = []
    missing = set(left_out)
    previous = ""
    for index, row in enumerate(rows):
        if row.get("kind") != "heading":
            continue
        if row["text"] in missing:
            following = next(
                (r["text"] for r in rows[index + 1 :] if r.get("kind") == "content"), ""
            )
            opening = " ".join(following.split())[:30]
            lines.append(f"{row['text']}\t{previous}\t{opening}")
        previous = row["text"]
    return lines


def mend_file(
    path: Path, rows: list[dict], label: str, split_paragraphs: bool = False
) -> tuple[str | None, int, list[str]]:
    """Return (new document or None, headings inserted, Wikisource headings left out)."""
    doc = path.read_text(encoding="utf-8")
    body_match = _BODY_RE.search(doc)
    if not body_match:
        raise ValueError("no <body>")
    body = body_match.group(2)
    new_body, inserted = insert_parallel_source_headings(
        body, [{"label": label, "rows": rows}], split_paragraphs=split_paragraphs
    )
    present: set[str] = set()
    for head in _HEAD_RE.findall(new_body):
        present |= heading_key(head)
    left_out = [
        row["text"] for row in rows if row.get("kind") == "heading" and not heading_key(row["text"]) & present
    ]
    if not inserted:
        return None, 0, left_out
    new_doc = doc[: body_match.start(2)] + new_body + doc[body_match.end(2) :]
    etree.fromstring(new_doc.encode("utf-8"))  # raises if the result is not well-formed
    return new_doc, inserted, left_out


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("directory", type=Path, help="folder of imported juan files")
    parser.add_argument("--page", default="太平御覽/{n:04d}", help="Wikisource page for juan n")
    parser.add_argument("--api-host", default="zh.wikisource.org")
    parser.add_argument("--juan", help="only these juan numbers, e.g. 1-20,35")
    parser.add_argument("--write-dir", type=Path, help="write changed files here (default: dry run)")
    parser.add_argument(
        "--cache",
        type=Path,
        default=Path.home() / ".cache" / "grognard" / "wikisource-rows",
        help="where fetched pages are kept",
    )
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    parser.add_argument(
        "--split-paragraphs",
        action="store_true",
        help="also place a heading whose section starts inside a paragraph, splitting it there",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="write the headings left out to this TSV, with where each should go, to fix by hand",
    )
    args = parser.parse_args()

    wanted = parse_juan_filter(args.juan)
    files = []
    for path in sorted(args.directory.glob("*.xml")):
        number = _JUAN_NUMBER_RE.search(path.name)
        if number and (wanted is None or int(number.group(1)) in wanted):
            files.append((int(number.group(1)), path))
    if not files:
        print("No juan files matched.", file=sys.stderr)
        return 1
    if args.write_dir:
        args.write_dir.mkdir(parents=True, exist_ok=True)

    report: list[str] = ["file\theading\tafter heading\tsection opens with"]
    totals = {"files": 0, "changed": 0, "headings": 0, "inserted": 0, "left_out": 0, "failed": 0}
    for number, path in files:
        page = args.page.format(n=number)
        rows, error, fetched = fetch_rows(args.api_host, page, args.cache)
        if fetched:
            time.sleep(args.delay)
        totals["files"] += 1
        if error or rows is None:
            totals["failed"] += 1
            print(f"{path.name}: {page}: {error or 'no rows'}")
            continue
        heading_count = sum(1 for row in rows if row.get("kind") == "heading")
        totals["headings"] += heading_count
        try:
            new_doc, inserted, left_out = mend_file(
                path, rows, f"Wikisource: {page}", args.split_paragraphs
            )
        except (ValueError, etree.XMLSyntaxError) as exc:
            totals["failed"] += 1
            print(f"{path.name}: skipped, {exc}")
            continue
        totals["inserted"] += inserted
        totals["left_out"] += len(left_out)
        report.extend(f"{path.name}\t{line}" for line in report_lines(rows, left_out))
        note = f"  left out: {'、'.join(left_out)}" if left_out else ""
        print(f"{path.name}: {inserted}/{heading_count} headings{note}")
        if new_doc is not None:
            totals["changed"] += 1
            if args.write_dir:
                (args.write_dir / path.name).write_text(new_doc, encoding="utf-8")

    if args.report:
        args.report.write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        f"\n{totals['files']} files, {totals['changed']} would change"
        f"{' (written to ' + str(args.write_dir) + ')' if args.write_dir else ' (dry run)'}; "
        f"{totals['inserted']} of {totals['headings']} Wikisource headings added, "
        f"{totals['left_out']} left out, {totals['failed']} files failed."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
