# PDF Audit Pipeline (5,000 Sharded)

Lightweight, fast diagnostic pipeline to inspect thousands of public-domain PDFs for the exact hazards that break real PDF editors (subsetted/non-embedded fonts, Type 3 fonts, missing `ToUnicode` CMaps, Form XObject nesting, transparency/SMask, CMYK/ICC color spaces, specialized image codecs, AcroForms/XFA, signatures, clipping paths, and garbled text extraction).

Instead of storing gigabytes of PDF binaries, each PDF is analyzed in memory and immediately discarded. Only compact `.jsonl`, `summary.json`, and `report.txt` outputs are saved.

## Quick start (Local)

```bash
pip install -r requirements.txt
python scripts/fetch_manifest.py --target 100 --out manifest/urls.txt
python scripts/audit_pdfs.py --manifest manifest/urls.txt --workers 8 --out results/shard-0.jsonl
python scripts/aggregate_report.py --input-dir results --out-json final/summary.json --out-txt final/report.txt
```

## GitHub Actions (5,000 PDFs in 10 parallel shards)

Push this folder to a GitHub repository, then go to **Actions → PDF Audit (5,000 Sharded) → Run workflow**.

- **10 parallel shards × 500 PDFs** with 8 concurrent threads each avoids hitting GitHub's 6-hour job limit and runs far faster than sequential processing.
- If you want reproducible runs, commit your generated `manifest/urls.txt` and the workflow will reuse it automatically.
- At the end, check the **Job Summary** or download the `pdf-audit-report` artifact (`summary.json` and `report.txt`).
