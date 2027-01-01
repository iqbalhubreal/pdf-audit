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
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

USER_AGENT = "pdf-editor-audit/1.0 (https://github.com/example/pdf-audit)"
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504, 507}


def _http_get(
    url: str,
    timeout: int = 30,
    max_retries: int = 5,
    base_delay: float = 3.0,
) -> bytes:
    """Fetch a URL with exponential backoff and jitter on transient errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in RETRYABLE_HTTP_CODES or attempt == max_retries - 1:
                raise
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            if retry_after and retry_after.isdigit():
                delay = min(120.0, float(retry_after))
            else:
                delay = min(120.0, base_delay * (2 ** attempt)) + random.uniform(0.5, 2.0)
            print(
                f"[retry] HTTP {exc.code} (attempt {attempt + 1}/{max_retries}), "
                f"sleeping {delay:.1f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == max_retries - 1:
                raise
            delay = min(120.0, base_delay * (2 ** attempt)) + random.uniform(0.5, 2.0)
            print(
                f"[retry] {type(exc).__name__} (attempt {attempt + 1}/{max_retries}), "
                f"sleeping {delay:.1f}s...",
                file=sys.stderr,
            )
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def fetch_arxiv_urls(limit: int) -> list[str]:
    """Fetch diverse arXiv PDF URLs across several categories with polite pacing."""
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
        consecutive_failures = 0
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
                raw = _http_get(api_url, timeout=45, max_retries=5, base_delay=5.0)
                root = ET.fromstring(raw)
                consecutive_failures = 0
            except Exception as exc:
                consecutive_failures += 1
                print(
                    f"[arxiv:{cat}] warning (failure {consecutive_failures}/3): {exc}",
                    file=sys.stderr,
                )
                if consecutive_failures >= 3:
                    break
                time.sleep(10.0 * consecutive_failures)
                continue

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
            # Respect arXiv API guideline (~1 request every 3 seconds)
            time.sleep(3.5)

    return urls


def fetch_internet_archive_urls(limit: int) -> list[str]:
    """Fetch public-domain PDF URLs from Internet Archive's advanced search."""
    urls: list[str] = []
    page = 1
    rows = 200
    consecutive_failures = 0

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
            data = json.loads(
                _http_get(search_url, timeout=45, max_retries=5, base_delay=3.0).decode("utf-8")
            )
            consecutive_failures = 0
        except Exception as exc:
            consecutive_failures += 1
            print(
                f"[archive.org] warning at page {page} (failure {consecutive_failures}/3): {exc}",
                file=sys.stderr,
            )
            if consecutive_failures >= 3:
                break
            page += 1
            time.sleep(5.0 * consecutive_failures)
            continue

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
        time.sleep(1.0)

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
