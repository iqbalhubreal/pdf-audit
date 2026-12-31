#!/usr/bin/env python3
"""Aggregate shard JSONL outputs into summary.json and a human-readable report.txt."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


def main() -> int:
    parser = argparse.ArgumentParser(description="Aggregate PDF audit JSONL shards.")
    parser.add_argument("--input-dir", type=Path, required=True, help="Directory containing *.jsonl shards")
    parser.add_argument("--out-json", type=Path, default=Path("summary.json"))
    parser.add_argument("--out-txt", type=Path, default=Path("report.txt"))
    parser.add_argument("--top-n", type=int, default=20)
    args = parser.parse_args()

    files = sorted(args.input_dir.rglob("*.jsonl"))
    if not files:
        raise SystemExit(f"No .jsonl files found in {args.input_dir}")

    total = 0
    statuses: Counter[str] = Counter()
    hazards: Counter[str] = Counter()
    producers: Counter[str] = Counter()
    font_subtypes: Counter[str] = Counter()
    image_filters: Counter[str] = Counter()
    colorspaces: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    hardest: list[tuple[int, str, list[str], str]] = []

    ok_count = 0
    tagged_count = 0
    acroform_count = 0
    xfa_count = 0

    for fp in files:
        with fp.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                rec: dict[str, Any] = json.loads(line)
                total += 1
                st = rec.get("status", "unknown")
                statuses[st] += 1
                if st != "ok":
                    err = (rec.get("error") or st)[:80]
                    errors[err] += 1
                    continue

                ok_count += 1
                if rec.get("is_tagged"):
                    tagged_count += 1
                if rec.get("has_acroform"):
                    acroform_count += 1
                if rec.get("has_xfa"):
                    xfa_count += 1

                prod = (rec.get("producer") or "(empty)").strip()[:60]
                producers[prod] += 1

                h_list = rec.get("hazards") or []
                for h in h_list:
                    hazards[h] += 1

                for k, v in (rec.get("font_subtypes") or {}).items():
                    font_subtypes[k] += v
                for k, v in (rec.get("image_filters") or {}).items():
                    image_filters[k] += v
                for cs in rec.get("colorspaces") or []:
                    colorspaces[cs] += 1

                hardest.append((len(h_list), rec.get("url", ""), h_list, prod))

    hardest.sort(key=lambda x: (-x[0], x[1]))
    top_hardest = [
        {"hazard_count": c, "url": u, "hazards": hs, "producer": p}
        for c, u, hs, p in hardest[: args.top_n]
    ]

    summary = {
        "total_records": total,
        "ok_count": ok_count,
        "statuses": dict(statuses.most_common()),
        "tagged_pct": round(100.0 * tagged_count / ok_count, 2) if ok_count else 0.0,
        "acroform_pct": round(100.0 * acroform_count / ok_count, 2) if ok_count else 0.0,
        "xfa_pct": round(100.0 * xfa_count / ok_count, 2) if ok_count else 0.0,
        "hazards": {
            k: {"count": v, "pct_of_ok": round(100.0 * v / ok_count, 2) if ok_count else 0.0}
            for k, v in hazards.most_common()
        },
        "top_producers": dict(producers.most_common(args.top_n)),
        "font_subtypes": dict(font_subtypes.most_common()),
        "image_filters": dict(image_filters.most_common()),
        "colorspaces": dict(colorspaces.most_common()),
        "top_errors": dict(errors.most_common(args.top_n)),
        "hardest_pdfs": top_hardest,
    }

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines = [
        f"PDF Audit Report ({total} total, {ok_count} parsed OK)",
        "=" * 60,
        "",
        "Statuses:",
        *[f"  {k:22s} {v:6d}" for k, v in statuses.most_common()],
        "",
        f"Structure: tagged={summary['tagged_pct']}%  acroform={summary['acroform_pct']}%  xfa={summary['xfa_pct']}%",
        "",
        "Editor Hazards (% of OK PDFs):",
        *[
            f"  {k:26s} {v:6d}  ({(100.0 * v / ok_count) if ok_count else 0:.1f}%)"
            for k, v in hazards.most_common()
        ],
        "",
        "Top Font Subtypes:",
        *[f"  {k:20s} {v:8d}" for k, v in font_subtypes.most_common()],
        "",
        "Top Image Codecs:",
        *[f"  {k:20s} {v:8d}" for k, v in image_filters.most_common()],
        "",
        "Color Spaces (PDFs containing):",
        *[f"  {k:20s} {v:6d}" for k, v in colorspaces.most_common()],
        "",
        f"Top {args.top_n} Producers:",
        *[f"  {v:6d}  {k}" for k, v in producers.most_common(args.top_n)],
        "",
        f"Top {args.top_n} Errors:",
        *[f"  {v:6d}  {k}" for k, v in errors.most_common(args.top_n)],
        "",
        f"Hardest {min(args.top_n, len(top_hardest))} PDFs (most simultaneous hazards):",
        *[
            f"  [{item['hazard_count']:2d}] {item['url']} ({', '.join(item['hazards'])})"
            for item in top_hardest
        ],
        "",
    ]

    args.out_txt.parent.mkdir(parents=True, exist_ok=True)
    args.out_txt.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {args.out_json} and {args.out_txt} from {len(files)} shard(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
