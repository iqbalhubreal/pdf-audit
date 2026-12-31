#!/usr/bin/env python3
"""Build a deduplicated manifest of public-domain PDF URLs.

Supports pulling diverse PDFs from:
  - arXiv (LaTeX, multi-column, subsetted fonts, equations)
  - Internet Archive (scanned/OCR books, historical fonts, mixed layouts)
  - Local custom URL files (one URL per line)

Example:
  python scripts/fetch_manifest.py --target 200000 --out manifest/urls.txt
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

USER_AGENT = "pdf-editor-audit/1.0 (https://github.com/example/pdf-audit)"


def _http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_arxiv_urls(limit: int) -> list[str]:
    """Fetch diverse arXiv PDF URLs across several categories."""
    categories = [
        "cs.LG",
        "cs.SE",
        "math.NT",
        "physics.gen-ph",
        "q-bio.QM",
        "econ.EM",
        "stat.ML",
    ]
    per_cat = max(1, (limit + len(categories) - 1) // len(categories))
    urls: list[str] = []
    ns = {"atom": "http://www.w3.org/2005/Atom"}

    for cat in categories:
        if len(urls) >= limit:
            break
        start = 0
        fetched_cat = 0
        while fetched_cat < per_cat and len(urls) < limit:
            batch = min(200, per_cat - fetched_cat)
            params = urllib.parse.urlencode(
                {
                    "search_query": f"cat:{cat}",
                    "start": start,
                    "max_results": batch,
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                }
            )
            api_url = f"https://export.arxiv.org/api/query?{params}"
            try:
                raw = _http_get(api_url)
                root = ET.fromstring(raw)
            except Exception as exc:
                print(f"[arxiv:{cat}] warning: {exc}", file=sys.stderr)
                break

            entries = root.findall("atom:entry", ns)
            if not entries:
                break

            for entry in entries:
                id_el = entry.find("atom:id", ns)
                if id_el is None or not id_el.text:
                    continue
                paper_id = id_el.text.rstrip("/").split("/")[-1]
                urls.append(f"https://arxiv.org/pdf/{paper_id}.pdf")
                fetched_cat += 1
                if len(urls) >= limit or fetched_cat >= per_cat:
                    break

            start += len(entries)
            # Polite delay for arXiv API
            time.sleep(1.5)

    return urls


def fetch_internet_archive_urls(limit: int) -> list[str]:
    """Fetch public-domain PDF URLs from Internet Archive's advanced search."""
    urls: list[str] = []
    page = 1
    rows = 200

    while len(urls) < limit:
        params = urllib.parse.urlencode(
            {
                "q": "mediatype:texts AND format:PDF AND licenseurl:*publicdomain*",
                "fl[]": "identifier",
                "rows": rows,
                "page": page,
                "output": "json",
            },
            doseq=True,
        )
        search_url = f"https://archive.org/advancedsearch.php?{params}"
        try:
            data = json.loads(_http_get(search_url).decode("utf-8"))
        except Exception as exc:
            print(f"[archive.org] warning: {exc}", file=sys.stderr)
            break

        docs = data.get("response", {}).get("docs", [])
        if not docs:
            break

        for doc in docs:
            ident = doc.get("identifier")
            if not ident:
                continue
            urls.append(f"https://archive.org/download/{ident}/{ident}.pdf")
            if len(urls) >= limit:
                break

        page += 1
        time.sleep(0.5)

    return urls


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a manifest of PDF URLs.")
    parser.add_argument("--target", type=int, default=200000, help="Total target URLs")
    parser.add_argument(
        "--out", type=Path, default=Path("manifest/urls.txt"), help="Output file"
    )
    parser.add_argument(
        "--arxiv-share",
        type=float,
        default=0.5,
        help="Fraction of URLs to pull from arXiv (0.0-1.0)",
    )
    parser.add_argument(
        "--extra-file",
        type=Path,
        action="append",
        default=[],
        help="Optional text file(s) with one PDF URL per line",
    )
    args = parser.parse_args()

    seen: set[str] = set()
    final_urls: list[str] = []

    def add_all(items: list[str]) -> None:
        for u in items:
            u = u.strip()
            if u and not u.startswith("#") and u not in seen:
                seen.add(u)
                final_urls.append(u)

    for extra in args.extra_file:
        if extra.exists():
            add_all(extra.read_text(encoding="utf-8").splitlines())

    remaining = max(0, args.target - len(final_urls))
    if remaining > 0:
        arxiv_target = int(remaining * max(0.0, min(1.0, args.arxiv_share)))
        archive_target = remaining - arxiv_target
        if arxiv_target > 0:
            print(f"Fetching ~{arxiv_target} URLs from arXiv...")
            add_all(fetch_arxiv_urls(arxiv_target))
        if archive_target > 0:
            print(f"Fetching ~{archive_target} URLs from Internet Archive...")
            add_all(fetch_internet_archive_urls(archive_target))

    final_urls = final_urls[: args.target]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(final_urls) + ("\n" if final_urls else ""), encoding="utf-8")
    print(f"Wrote {len(final_urls)} unique URLs to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
