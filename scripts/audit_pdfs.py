#!/usr/bin/env python3
"""Fast, shardable PDF diagnostic auditor for PDF editor engineering.

Downloads PDFs concurrently into memory/temp storage, inspects raw PDF objects
(fonts, subsetting, ToUnicode CMaps, XObjects, color spaces, transparency,
image codecs, AcroForms/XFA, signatures, text quality), deletes each PDF
immediately, and appends structured JSONL rows.

Example:
  python scripts/audit_pdfs.py \
    --manifest manifest/urls.txt \
    --shard-index 0 \
    --shard-count 20 \
    --workers 15 \
    --out results/shard-0.jsonl
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from pypdf.generic import DictionaryObject, IndirectObject

SUBSET_RE = re.compile(r"^[A-Z]{6}\+")
USER_AGENT = "pdf-editor-audit/1.0 (https://github.com/example/pdf-audit)"


def _resolve(obj: Any) -> Any:
    if isinstance(obj, IndirectObject):
        try:
            return obj.get_object()
        except Exception:
            return None
    return obj


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    try:
        return str(val)[:200]
    except Exception:
        return ""


def _inspect_font(font_obj: DictionaryObject, stats: dict[str, Any]) -> None:
    subtype = _safe_str(font_obj.get("/Subtype"))
    base_font = _safe_str(font_obj.get("/BaseFont"))
    stats["total_fonts"] += 1
    if subtype:
        stats["font_subtypes"][subtype] = stats["font_subtypes"].get(subtype, 0) + 1

    if base_font and SUBSET_RE.match(base_font.lstrip("/")):
        stats["subset_fonts"] += 1

    encoding = font_obj.get("/Encoding")
    if isinstance(_resolve(encoding), DictionaryObject):
        stats["custom_encoding_fonts"] += 1

    if "/ToUnicode" not in font_obj:
        stats["missing_tounicode"] += 1

    # Check font embedding via FontDescriptor (including DescendantFonts for Type0)
    descriptors = []
    if "/FontDescriptor" in font_obj:
        descriptors.append(_resolve(font_obj.get("/FontDescriptor")))
    if subtype == "/Type0" and "/DescendantFonts" in font_obj:
        desc_list = _resolve(font_obj.get("/DescendantFonts"))
        if desc_list:
            for d in desc_list:
                d_obj = _resolve(d)
                if isinstance(d_obj, DictionaryObject) and "/FontDescriptor" in d_obj:
                    descriptors.append(_resolve(d_obj.get("/FontDescriptor")))

    embedded = False
    for desc in descriptors:
        if isinstance(desc, DictionaryObject) and (
            "/FontFile" in desc or "/FontFile2" in desc or "/FontFile3" in desc
        ):
            embedded = True
            break
    if descriptors and not embedded:
        stats["non_embedded_fonts"] += 1
    elif subtype == "/Type3":
        # Type3 fonts are defined directly as glyph streams.
        stats["type3_fonts"] += 1


def _inspect_colorspace(cs_obj: Any, found: set[str]) -> None:
    cs = _resolve(cs_obj)
    if cs is None:
        return
    if isinstance(cs, list) and cs:
        head = _safe_str(_resolve(cs[0]))
        if head:
            found.add(head)
    else:
        name = _safe_str(cs)
        if name.startswith("/"):
            found.add(name)


def _inspect_resources(
    resources: Any,
    stats: dict[str, Any],
    seen_ids: set[int],
    depth: int = 0,
) -> None:
    if depth > 4:
        stats["deep_xobject_nesting"] = True
        return

    res = _resolve(resources)
    if not isinstance(res, DictionaryObject):
        return

    # Fonts
    fonts = _resolve(res.get("/Font"))
    if isinstance(fonts, DictionaryObject):
        for _, f_ref in fonts.items():
            f_obj = _resolve(f_ref)
            if not isinstance(f_obj, DictionaryObject):
                continue
            obj_id = id(f_obj)
            if obj_id in seen_ids:
                continue
            seen_ids.add(obj_id)
            _inspect_font(f_obj, stats)

    # ColorSpaces
    cs_dict = _resolve(res.get("/ColorSpace"))
    if isinstance(cs_dict, DictionaryObject):
        for _, cs_val in cs_dict.items():
            _inspect_colorspace(cs_val, stats["colorspaces"])

    # ExtGState (transparency / blend modes)
    ext_gs = _resolve(res.get("/ExtGState"))
    if isinstance(ext_gs, DictionaryObject):
        for _, gs_ref in ext_gs.items():
            gs = _resolve(gs_ref)
            if not isinstance(gs, DictionaryObject):
                continue
            ca = gs.get("/ca")
            CA = gs.get("/CA")
            if (ca is not None and ca != 1) or (CA is not None and CA != 1):
                stats["has_transparency"] = True
            if "/SMask" in gs and _safe_str(gs.get("/SMask")) != "/None":
                stats["has_smask"] = True
            bm = gs.get("/BM")
            if bm is not None and _safe_str(bm) not in ("/Normal", ""):
                stats["has_blend_mode"] = True

    # XObjects (Images & nested Form XObjects)
    xobjs = _resolve(res.get("/XObject"))
    if isinstance(xobjs, DictionaryObject):
        for _, x_ref in xobjs.items():
            x_obj = _resolve(x_ref)
            if not isinstance(x_obj, DictionaryObject):
                continue
            obj_id = id(x_obj)
            if obj_id in seen_ids:
                continue
            seen_ids.add(obj_id)

            subtype = _safe_str(x_obj.get("/Subtype"))
            if subtype == "/Image":
                stats["image_count"] += 1
                flt = _resolve(x_obj.get("/Filter"))
                if isinstance(flt, list):
                    for item in flt:
                        stats["image_filters"][_safe_str(item)] = (
                            stats["image_filters"].get(_safe_str(item), 0) + 1
                        )
                elif flt is not None:
                    f_str = _safe_str(flt)
                    stats["image_filters"][f_str] = (
                        stats["image_filters"].get(f_str, 0) + 1
                    )
                if "/SMask" in x_obj or "/Mask" in x_obj:
                    stats["masked_images"] += 1
                _inspect_colorspace(x_obj.get("/ColorSpace"), stats["colorspaces"])
            elif subtype == "/Form":
                stats["form_xobject_count"] += 1
                if "/Group" in x_obj:
                    stats["has_transparency_group"] = True
                _inspect_resources(
                    x_obj.get("/Resources"), stats, seen_ids, depth + 1
                )


def analyze_pdf_bytes(data: bytes, url: str, max_pages: int) -> dict[str, Any]:
    record: dict[str, Any] = {
        "url": url,
        "status": "ok",
        "file_size_bytes": len(data),
        "error": "",
    }

    if not data.startswith(b"%PDF-"):
        record["status"] = "invalid_header"
        record["error"] = "Response did not start with %PDF-"
        return record

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        record["status"] = "parse_error"
        record["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        return record

    record["pdf_version"] = _safe_str(getattr(reader, "pdf_header", ""))
    record["encrypted"] = bool(reader.is_encrypted)

    if reader.is_encrypted:
        try:
            res = reader.decrypt("")
            if not res:
                record["status"] = "encrypted_locked"
                return record
        except Exception as exc:
            record["status"] = "encrypted_locked"
            record["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            return record

    meta = reader.metadata or {}
    record["producer"] = _safe_str(meta.get("/Producer"))
    record["creator"] = _safe_str(meta.get("/Creator"))

    root = _resolve(reader.trailer.get("/Root"))
    if isinstance(root, DictionaryObject):
        acro = _resolve(root.get("/AcroForm"))
        record["has_acroform"] = isinstance(acro, DictionaryObject)
        record["has_xfa"] = (
            isinstance(acro, DictionaryObject) and "/XFA" in acro
        )
        mark = _resolve(root.get("/MarkInfo"))
        record["is_tagged"] = bool(
            isinstance(mark, DictionaryObject) and mark.get("/Marked")
        )
        record["has_struct_tree"] = "/StructTreeRoot" in root
    else:
        record["has_acroform"] = False
        record["has_xfa"] = False
        record["is_tagged"] = False
        record["has_struct_tree"] = False

    try:
        total_pages = len(reader.pages)
    except Exception as exc:
        record["status"] = "pages_error"
        record["error"] = f"{type(exc).__name__}: {str(exc)[:240]}"
        return record

    record["page_count"] = total_pages
    pages_to_scan = min(total_pages, max_pages)
    record["pages_scanned"] = pages_to_scan

    stats: dict[str, Any] = {
        "total_fonts": 0,
        "subset_fonts": 0,
        "non_embedded_fonts": 0,
        "type3_fonts": 0,
        "custom_encoding_fonts": 0,
        "missing_tounicode": 0,
        "font_subtypes": {},
        "image_count": 0,
        "masked_images": 0,
        "image_filters": {},
        "form_xobject_count": 0,
        "deep_xobject_nesting": False,
        "has_transparency": False,
        "has_transparency_group": False,
        "has_smask": False,
        "has_blend_mode": False,
        "colorspaces": set(),
        "has_annotations": False,
        "has_signatures": False,
        "rotated_pages": 0,
        "clip_ops_detected": False,
        "total_chars": 0,
        "replacement_chars": 0,
        "empty_text_pages": 0,
        "text_extract_errors": 0,
    }
    seen_ids: set[int] = set()

    for idx in range(pages_to_scan):
        try:
            page = reader.pages[idx]
        except Exception:
            stats["text_extract_errors"] += 1
            continue

        rot = _resolve(page.get("/Rotate"))
        try:
            if rot is not None and int(rot) % 360 != 0:
                stats["rotated_pages"] += 1
        except (TypeError, ValueError):
            pass

        annots = _resolve(page.get("/Annots"))
        if isinstance(annots, list) and annots:
            stats["has_annotations"] = True
            for a_ref in annots:
                a_obj = _resolve(a_ref)
                if isinstance(a_obj, DictionaryObject) and _safe_str(a_obj.get("/FT")) == "/Sig":
                    stats["has_signatures"] = True

        _inspect_resources(page.get("/Resources"), stats, seen_ids)

        # Quick raw content check for clipping operators (W / W*)
        if not stats["clip_ops_detected"]:
            try:
                contents = page.get_contents()
                if contents is not None:
                    raw_c = contents.get_data()[:65536]
                    if b" W\n" in raw_c or b" W*\n" in raw_c or b" W " in raw_c or b" W* " in raw_c:
                        stats["clip_ops_detected"] = True
            except Exception:
                pass

        try:
            txt = page.extract_text() or ""
            if not txt.strip():
                stats["empty_text_pages"] += 1
            else:
                stats["total_chars"] += len(txt)
                stats["replacement_chars"] += txt.count("\ufffd")
        except Exception:
            stats["text_extract_errors"] += 1

    # Serialize sets & compute compact hazard flags
    stats["colorspaces"] = sorted(stats["colorspaces"])
    record["hazards"] = _compute_hazards(record, stats)
    record.update(stats)
    return record


def _compute_hazards(record: dict[str, Any], stats: dict[str, Any]) -> list[str]:
    hazards: list[str] = []
    if stats["subset_fonts"] > 0:
        hazards.append("subset_fonts")
    if stats["non_embedded_fonts"] > 0:
        hazards.append("non_embedded_fonts")
    if stats["type3_fonts"] > 0:
        hazards.append("type3_fonts")
    if stats["custom_encoding_fonts"] > 0:
        hazards.append("custom_encoding")
    if stats["missing_tounicode"] > 0:
        hazards.append("missing_tounicode")
    if stats["deep_xobject_nesting"]:
        hazards.append("deep_xobject_nesting")
    if stats["has_transparency"] or stats["has_transparency_group"]:
        hazards.append("transparency")
    if stats["has_smask"] or stats["masked_images"] > 0:
        hazards.append("smask")
    if stats["has_blend_mode"]:
        hazards.append("blend_mode")
    if any(cs in stats["colorspaces"] for cs in ("/DeviceCMYK", "/Separation", "/DeviceN", "/ICCBased")):
        hazards.append("complex_colorspace")
    if any(flt in stats["image_filters"] for flt in ("/JPXDecode", "/JBIG2Decode", "/CCITTFaxDecode")):
        hazards.append("specialized_image_codec")
    if record.get("has_xfa"):
        hazards.append("xfa_form")
    if stats["has_signatures"]:
        hazards.append("digital_signature")
    if stats["rotated_pages"] > 0:
        hazards.append("rotated_pages")
    if stats["clip_ops_detected"]:
        hazards.append("clipping_paths")
    if stats["replacement_chars"] > 0:
        hazards.append("garbled_unicode")
    if stats["empty_text_pages"] == record.get("pages_scanned", 0) and stats["image_count"] > 0:
        hazards.append("likely_scanned")
    if stats["text_extract_errors"] > 0:
        hazards.append("text_extract_error")
    return hazards


def download_url(url: str, timeout: int, max_bytes: int) -> tuple[bytes | None, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_length = resp.headers.get("Content-Length")
            if content_length and int(content_length) > max_bytes:
                return None, f"too_large:{content_length}"
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None, f"too_large:>{max_bytes}"
                chunks.append(chunk)
            return b"".join(chunks), ""
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except Exception as exc:
        return None, f"{type(exc).__name__}:{str(exc)[:120]}"


def process_one(
    url: str, timeout: int, max_bytes: int, max_pages: int
) -> dict[str, Any]:
    started = time.monotonic()
    data, dl_err = download_url(url, timeout=timeout, max_bytes=max_bytes)
    if data is None:
        return {
            "url": url,
            "status": "download_error",
            "error": dl_err,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    rec = analyze_pdf_bytes(data, url=url, max_pages=max_pages)
    rec["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    return rec


def load_done_urls(out_path: Path) -> set[str]:
    done: set[str] = set()
    if not out_path.exists():
        return done
    with out_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                done.add(json.loads(line)["url"])
            except Exception:
                continue
    return done


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit PDFs in parallel shards.")
    parser.add_argument("--manifest", type=Path, required=True, help="File with PDF URLs (one per line)")
    parser.add_argument("--out", type=Path, required=True, help="Output JSONL path")
    parser.add_argument("--shard-index", type=int, default=0, help="0-based shard index")
    parser.add_argument("--shard-count", type=int, default=1, help="Total number of shards")
    parser.add_argument("--workers", type=int, default=15, help="Concurrent worker threads")
    parser.add_argument("--timeout", type=int, default=150, help="Per-download timeout in seconds")
    parser.add_argument("--max-mb", type=float, default=25.0, help="Skip PDFs larger than this")
    parser.add_argument("--max-pages", type=int, default=40, help="Max pages scanned per PDF")
    parser.add_argument("--limit", type=int, default=0, help="Optional cap for quick test runs")
    args = parser.parse_args()

    all_urls = [
        line.strip()
        for line in args.manifest.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    shard_urls = [
        u for idx, u in enumerate(all_urls) if idx % args.shard_count == args.shard_index
    ]
    if args.limit > 0:
        shard_urls = shard_urls[: args.limit]

    args.out.parent.mkdir(parents=True, exist_ok=True)
    already_done = load_done_urls(args.out)
    pending = [u for u in shard_urls if u not in already_done]

    print(
        f"Shard {args.shard_index}/{args.shard_count}: "
        f"{len(shard_urls)} total, {len(already_done)} already done, {len(pending)} pending"
    )
    if not pending:
        return 0

    max_bytes = int(args.max_mb * 1024 * 1024)
    write_lock = threading.Lock()
    completed = 0
    started = time.monotonic()

    with args.out.open("a", encoding="utf-8") as out_fh:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(process_one, url, args.timeout, max_bytes, args.max_pages): url
                for url in pending
            }
            for fut in concurrent.futures.as_completed(futures):
                rec = fut.result()
                with write_lock:
                    out_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    completed += 1
                    if completed % 25 == 0 or completed == len(pending):
                        elapsed = time.monotonic() - started
                        rate = completed / elapsed if elapsed > 0 else 0
                        out_fh.flush()
                        print(
                            f"[{completed}/{len(pending)}] "
                            f"{rate:.1f} pdf/s (elapsed {elapsed:.1f}s)"
                        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
