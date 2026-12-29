#!/usr/bin/env python3
"""Inventory and extract a resume library without requiring third-party packages.

PDF extraction is optional: if pypdf or PyPDF2 is installed it is used; otherwise
PDF files are marked needs_host_extraction so the calling agent can use host
document-reading tools. TXT/MD/CSV and DOCX extraction use the standard library.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
from concurrent.futures import ProcessPoolExecutor
import sys
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import xml.etree.ElementTree as ET

SUPPORTED_EXTS = {".pdf", ".docx", ".txt", ".md", ".csv"}
TEXT_EXTS = {".txt", ".md", ".csv"}
REPORT_MARKERS = ("简历下载报告", "下载简历（去重后）", "新增简历清单")
REPORT_NAME_HINTS = ("下载报告", "新增简历", "汇总报告", "resume_report", "download_report")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    lines: list[str] = []
    for paragraph in root.findall(".//w:p", ns):
        parts = [node.text or "" for node in paragraph.findall(".//w:t", ns)]
        if parts:
            lines.append("".join(parts))
    return "\n".join(lines)


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_pdf(path: Path) -> tuple[str, str, str | None, str]:
    # Fast path: pypdfium2 (PDFium) is typically 5-10x faster than pure-Python pypdf.
    pdfium_error = None
    try:
        import pypdfium2 as pdfium  # type: ignore
        pdf = None
        try:
            pdf = pdfium.PdfDocument(str(path))
            pages: list[str] = []
            for index in range(len(pdf)):
                page = pdf[index]
                try:
                    textpage = page.get_textpage()
                    try:
                        pages.append(textpage.get_text_range() or "")
                    finally:
                        textpage.close()
                finally:
                    page.close()
            text = normalize_text("\n".join(pages))
            if not text:
                return "", "needs_host_extraction", "No embedded text extracted; PDF may be scanned or image-only", "pypdfium2"
            return text, "extracted", None, "pypdfium2"
        finally:
            if pdf is not None:
                pdf.close()
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        pdfium_error = f"{type(exc).__name__}: {exc}"

    reader_cls = None
    engine = ""
    try:
        from pypdf import PdfReader as reader_cls  # type: ignore
        engine = "pypdf"
    except Exception:
        try:
            from PyPDF2 import PdfReader as reader_cls  # type: ignore
            engine = "PyPDF2"
        except Exception:
            if pdfium_error:
                return "", "unreadable", pdfium_error, "pdf-fallback"
            return "", "needs_host_extraction", "No optional PDF extractor installed", "pdf-fallback"
    try:
        reader = reader_cls(str(path))
        pages = []
        for page in reader.pages:
            pages.append(page.extract_text() or "")
        text = normalize_text("\n".join(pages))
        if not text:
            return "", "needs_host_extraction", "No embedded text extracted; PDF may be scanned or image-only", engine
        return text, "extracted", None, engine
    except Exception as exc:  # noqa: BLE001
        return "", "unreadable", f"{type(exc).__name__}: {exc}", engine or "pdf-fallback"


def extract_file(path: Path) -> tuple[str, str, str | None, str]:
    ext = path.suffix.lower()
    if ext in TEXT_EXTS:
        try:
            return normalize_text(read_text_file(path)), "extracted", None, "text"
        except Exception as exc:  # noqa: BLE001
            return "", "unreadable", f"{type(exc).__name__}: {exc}", "text"
    if ext == ".docx":
        try:
            return normalize_text(extract_docx(path)), "extracted", None, "zip-xml"
        except Exception as exc:  # noqa: BLE001
            return "", "unreadable", f"{type(exc).__name__}: {exc}", "docx"
    if ext == ".pdf":
        return extract_pdf(path)
    return "", "unsupported", f"Unsupported extension: {ext}", "none"


def extract_record(path_str: str, file_hash: str, cache_dir_str: str | None) -> dict[str, Any]:
    path = Path(path_str)
    cache_path = Path(cache_dir_str) / f"{file_hash}.txt" if cache_dir_str else None
    if cache_path and cache_path.exists():
        try:
            cached = normalize_text(cache_path.read_text(encoding="utf-8"))
            if cached:
                return {
                    "path": path_str,
                    "file_hash": file_hash,
                    "text": cached,
                    "status": "extracted",
                    "error": None,
                    "method": "cache",
                }
        except Exception:
            pass
    text, status, error, method = extract_file(path)
    return {
        "path": path_str,
        "file_hash": file_hash,
        "text": text,
        "status": status,
        "error": error,
        "method": method,
    }


def run_extractions(
    targets: list[dict[str, Any]],
    workers: int,
    cache_dir: Path | None,
    quiet: bool,
) -> dict[str, dict[str, Any]]:
    if not targets:
        return {}
    cache_str = str(cache_dir) if cache_dir else None
    path_args = [str(item["path"]) for item in targets]
    hash_args = [item["file_hash"] for item in targets]
    cache_args = [cache_str] * len(targets)
    results: dict[str, dict[str, Any]] = {}

    def consume(iterator: Any) -> None:
        for position, result in enumerate(iterator, start=1):
            results[result["path"]] = result
            if not quiet and (position == 1 or position % 10 == 0 or position == len(targets)):
                print(
                    f"[prepare_library] extract {position}/{len(targets)} "
                    f"{Path(result['path']).name} -> {result['status']} ({result['method']})",
                    flush=True,
                )

    if workers > 1 and len(targets) > 1:
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                consume(pool.map(extract_record, path_args, hash_args, cache_args, chunksize=1))
            return results
        except Exception as exc:  # noqa: BLE001
            if not quiet:
                print(f"[prepare_library] parallel extraction failed, falling back: {exc}", flush=True)
            results.clear()

    consume(extract_record(path, file_hash, cache_str) for path, file_hash in zip(path_args, hash_args))
    return results


def is_resume_report(name: str, text: str) -> bool:
    lower_name = name.lower()
    if any(hint in lower_name for hint in REPORT_NAME_HINTS):
        return True
    head = text[:3000]
    marker_hits = sum(1 for marker in REPORT_MARKERS if marker in head)
    return marker_hits >= 2 or "简历下载报告" in head


def display_name_from_path(path: Path) -> str:
    stem = path.stem.strip()
    first = stem.split("_", 1)[0].strip()
    if first:
        return first
    return stem[:40]


def city_from_path(path: Path) -> str | None:
    parts = path.stem.split("_")
    for index, part in enumerate(parts):
        if "智联简历" in part and index >= 1:
            return parts[index - 1].strip() or None
    for marker in ("上海", "北京", "深圳", "杭州", "苏州", "南京", "广州", "成都", "武汉", "重庆", "西安", "天津", "青岛", "宁波"):
        if marker in path.stem:
            return marker
    return None


def collapsed(text: str, limit: int = 3500) -> str:
    return re.sub(r"\s+", " ", text[:limit]).strip()


def extract_profile(path: Path, text: str) -> dict[str, Any]:
    head = collapsed(text)
    city = city_from_path(path)
    if not city:
        match = re.search(r"现居住地\s*[:：]\s*([^\s｜|]{2,12})", head)
        city = match.group(1) if match else None

    years = None
    patterns = (
        r"\d{1,2}岁(?:\([^)]*\))?\s*[｜|]\s*(\d{1,2})年",
        r"工作年限\s*[:：]\s*(\d{1,2})年",
        r"(\d{1,2})年工作经验",
    )
    for pattern in patterns:
        match = re.search(pattern, head)
        if match:
            years = int(match.group(1))
            break

    degree = None
    degree_priority = {"博士": 5, "硕士": 4, "本科": 3, "大专": 2, "专科": 2, "中专": 1, "高中": 1}
    found = [name for name in degree_priority if name in text[:6000]]
    if found:
        degree = max(found, key=lambda item: degree_priority[item])

    status_match = re.search(r"(在职-[^｜|\s]{1,24}|离职-[^｜|\s]{1,24}|应届生?)", head)
    current_status = status_match.group(1) if status_match else None

    salary = None
    salary_patterns = (
        r"\d+(?:\.\d+)?万\s*[-~至]\s*\d+(?:\.\d+)?万\s*/\s*月",
        r"\d+(?:\.\d+)?\s*[-~至]\s*\d+(?:\.\d+)?[kK]\s*/\s*月",
        r"\d+\s*[-~至]\s*\d+\s*元\s*/\s*月",
    )
    for pattern in salary_patterns:
        match = re.search(pattern, text[:4000])
        if match:
            salary = re.sub(r"\s+", "", match.group(0))
            break

    target_roles: list[str] = []
    intent_match = re.search(r"求职意向\s*(.{0,2200})", text[:5000], re.S)
    if intent_match:
        segment = re.split(r"\n\s*工作经历\s*\n", intent_match.group(1), maxsplit=1)[0]
        bad_tokens = (
            "万", "元", "K/月", "k/月", "全职", "兼职", "不限", "上海", "北京", "深圳", "杭州", "苏州",
            "南京", "广州", "成都", "武汉", "重庆", "西安", "天津", "青岛", "宁波", "｜", "|", "本科", "硕士", "大专",
            "工作经历", "项目经历", "教育经历", "ID：", "简历下载", "扫码", "点击", "自我评价",
        )
        for raw_line in segment.splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip(" ｜|")
            if not line or len(line) > 36:
                continue
            if any(token in line for token in bad_tokens):
                continue
            if re.fullmatch(r"[-–—\d.]+", line):
                continue
            if line not in target_roles:
                target_roles.append(line)
            if len(target_roles) >= 5:
                break

    return {
        "display_name": display_name_from_path(path),
        "listed_city": city,
        "years_experience": years,
        "highest_degree_found": degree,
        "current_status": current_status,
        "expected_salary_text": salary,
        "target_roles": target_roles,
    }


def discover_files(input_path: Path) -> list[Path]:
    if input_path.is_file():
        return [input_path]
    if not input_path.is_dir():
        raise FileNotFoundError(f"Input not found: {input_path}")
    files = []
    for path in input_path.rglob("*"):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(input_path).parts):
            continue
        if path.name.startswith("~$"):
            continue
        files.append(path)
    return sorted(files, key=lambda p: str(p).lower())


def candidate_id(index: int) -> str:
    return f"C{index:04d}"


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Inventory and extract a resume library.")
    parser.add_argument("--input", required=True, help="Resume file or directory")
    parser.add_argument("--out", required=True, help="Run directory to create/update")
    parser.add_argument("--quiet", action="store_true", help="Suppress progress output")
    parser.add_argument("--workers", type=int, default=0, help="Parallel extraction workers; 0 = auto (up to 4)")
    parser.add_argument("--cache-dir", help="Directory for hash-keyed extracted text cache")
    args = parser.parse_args()

    input_path = Path(args.input).expanduser().resolve()
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    texts_dir = out_dir / "texts"
    if texts_dir.exists():
        resolved_out = out_dir.resolve()
        resolved_texts = texts_dir.resolve()
        if resolved_texts.parent != resolved_out:
            raise RuntimeError("Refusing to clean texts directory outside the run directory")
        shutil.rmtree(texts_dir)
    texts_dir.mkdir(parents=True, exist_ok=True)

    files = discover_files(input_path)
    records: list[dict[str, Any]] = []
    ignored: list[dict[str, Any]] = []
    file_hash_owner: dict[str, str] = {}
    text_hash_owner: dict[str, str] = {}
    candidate_index = 0
    cache_dir = Path(args.cache_dir).expanduser().resolve() if args.cache_dir else None
    if cache_dir:
        cache_dir.mkdir(parents=True, exist_ok=True)
    by_extension = Counter((path.suffix.lower() or "(none)") for path in files)
    targets: list[dict[str, Any]] = []
    for path in files:
        if path.suffix.lower() in SUPPORTED_EXTS:
            targets.append({"path": path, "file_hash": sha256_file(path)})
    worker_count = args.workers if args.workers > 0 else min(4, os.cpu_count() or 1)
    worker_count = max(1, worker_count)
    extraction_results = run_extractions(targets, worker_count, cache_dir, args.quiet)

    for position, path in enumerate(files, start=1):
        ext = path.suffix.lower()
        if ext not in SUPPORTED_EXTS:
            ignored.append({
                "source_name": path.name,
                "source_path": str(path),
                "reason": f"Unsupported extension: {ext or '(none)'}",
            })
            continue

        extraction = extraction_results.get(str(path))
        if extraction is None:
            file_hash = sha256_file(path)
            text, status, error, method = "", "unreadable", "Extraction result missing", "none"
        else:
            file_hash = extraction["file_hash"]
            text = extraction["text"]
            status = extraction["status"]
            error = extraction["error"]
            method = extraction["method"]
        if status == "extracted" and is_resume_report(path.name, text):
            ignored.append({
                "source_name": path.name,
                "source_path": str(path),
                "reason": "Detected as a download report or resume list, not a candidate resume",
            })
            continue

        candidate_index += 1
        cid = candidate_id(candidate_index)
        profile = extract_profile(path, text) if text else {
            "display_name": display_name_from_path(path),
            "listed_city": city_from_path(path),
            "years_experience": None,
            "highest_degree_found": None,
            "current_status": None,
            "expected_salary_text": None,
            "target_roles": [],
        }

        duplicate_of = None
        if file_hash in file_hash_owner:
            duplicate_of = file_hash_owner[file_hash]
        elif status == "extracted" and text:
            normalized_hash = sha256_text(re.sub(r"\s+", "", text))
            if normalized_hash in text_hash_owner:
                duplicate_of = text_hash_owner[normalized_hash]
            else:
                text_hash_owner[normalized_hash] = cid
        file_hash_owner.setdefault(file_hash, cid)

        text_rel = None
        text_chars = 0
        if status == "extracted" and text:
            text_path = texts_dir / f"{cid}.txt"
            text_path.write_text(text, encoding="utf-8")
            text_rel = str(text_path.relative_to(out_dir))
            text_chars = len(text)
            if cache_dir and method != "cache":
                (cache_dir / f"{file_hash}.txt").write_text(text, encoding="utf-8")

        record = {
            "candidate_id": cid,
            "source_name": path.name,
            "source_path": str(path),
            "extension": ext,
            "size_bytes": path.stat().st_size,
            "file_sha256": file_hash,
            "status": status,
            "extraction_method": method,
            "error": error,
            "text_chars": text_chars,
            "text_path": text_rel,
            "duplicate_of": duplicate_of,
            "profile": profile,
        }
        records.append(record)
        if not args.quiet and (position == 1 or position % 10 == 0 or position == len(files)):
            print(f"[prepare_library] {position}/{len(files)} {cid} {path.name} -> {status}", flush=True)

    actual_candidates = records
    duplicate_count = sum(1 for item in actual_candidates if item["duplicate_of"])
    counts = {
        "discovered_files": len(files),
        "candidate_files": len(actual_candidates),
        "unique_candidates": len(actual_candidates) - duplicate_count,
        "duplicates": duplicate_count,
        "extracted": sum(1 for item in actual_candidates if item["status"] == "extracted"),
        "needs_host_extraction": sum(1 for item in actual_candidates if item["status"] == "needs_host_extraction"),
        "unreadable": sum(1 for item in actual_candidates if item["status"] == "unreadable"),
        "ignored_non_resume": len(ignored),
        "by_extension": dict(sorted(by_extension.items())),
    }
    created_at = datetime.now(timezone.utc).isoformat()
    manifest = {
        "schema_version": "1.0",
        "skill": "little-star-resume-screening",
        "skill_version": "1.0.0",
        "run_id": out_dir.name,
        "created_at": created_at,
        "input": str(input_path),
        "run_dir": str(out_dir),
        "cache_dir": str(cache_dir) if cache_dir else None,
        "workers": worker_count,
        "counts": counts,
        "files": actual_candidates,
        "ignored_files": ignored,
    }
    write_json(out_dir / "manifest.json", manifest)
    with (out_dir / "candidates.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for record in actual_candidates:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    lines = [
        "# 简历库盘点报告",
        "",
        f"- 输入路径：`{input_path}`",
        f"- 运行目录：`{out_dir}`",
        f"- 发现文件：{counts['discovered_files']}",
        f"- 候选人数：{counts['candidate_files']}（去重后 {counts['unique_candidates']}）",
        f"- 成功提取：{counts['extracted']}",
        f"- 待宿主提取：{counts['needs_host_extraction']}",
        f"- 不可解析：{counts['unreadable']}",
        f"- 重复：{counts['duplicates']}",
        f"- 忽略的非简历文件：{counts['ignored_non_resume']}",
        f"- 格式分布：{json.dumps(counts['by_extension'], ensure_ascii=False)}",
        "",
        "## 候选人索引",
        "",
        "| ID | 显示名 | 城市 | 经验(年) | 学历 | 薪资期望(原文) | 状态 | 重复 |",
        "|---|---|---|---:|---|---|---|---|",
    ]
    for record in actual_candidates:
        p = record["profile"]
        years = "" if p["years_experience"] is None else str(p["years_experience"])
        lines.append(
            "| {cid} | {name} | {city} | {years} | {degree} | {salary} | {status} | {dup} |".format(
                cid=record["candidate_id"],
                name=str(p["display_name"]).replace("|", "\\|"),
                city=p["listed_city"] or "",
                years=years,
                degree=p["highest_degree_found"] or "",
                salary=(p["expected_salary_text"] or "").replace("|", "\\|"),
                status=record["status"],
                dup=record["duplicate_of"] or "",
            )
        )
    if ignored:
        lines.extend(["", "## 已忽略文件", ""])
        for item in ignored:
            lines.append(f"- `{item['source_name']}`：{item['reason']}")
    (out_dir / "inventory.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(counts, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
