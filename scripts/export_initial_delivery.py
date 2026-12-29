#!/usr/bin/env python3
"""Export initial screening delivery files: one Excel workbook and A/B/C resume folders."""
from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
except ImportError as exc:  # pragma: no cover - dependency guard
    raise SystemExit("缺少 openpyxl。请先运行: python -m pip install openpyxl") from exc

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import aggregate_results as agg  # noqa: E402

# Logo-derived brand palette.
BLUE = "1B1D80"
RED = "DE0012"
LIGHT_BLUE = "EEF0FA"
VERY_LIGHT_BLUE = "F7F8FD"
BORDER = "D9DDE8"
TEXT = "222222"
MUTED = "666666"
WHITE = "FFFFFF"
A_LIGHT = "FCE8EA"
B_LIGHT = "E9EBF8"

HEADERS = [
    "排名",
    "岗位分类",
    "候选人编号",
    "姓名",
    "筛选阶段",
    "分类",
    "门槛状态",
    "岗位相关粗分",
    "证据覆盖率",
    "置信度",
    "最强信号",
    "主要缺口",
    "下一步",
    "一句话理由",
]
COL_WIDTHS = [8, 26, 14, 15, 12, 20, 22, 16, 16, 11, 40, 40, 30, 46]
STAGE_LABELS = {"initial": "初筛", "re_screened": "复筛评估", "unknown": "未确认"}
TIER_LABELS = {
    "A": "A｜优先沟通",
    "B": "B｜可进一步看",
    "C": "C｜待补充核实",
    "D": "D｜暂不优先",
    "X": "X｜信息不足",
}
GATE_LABELS = {
    "PASS": "通过",
    "REVIEW": "待核实",
    "FAIL": "未通过",
    "UNKNOWN": "未知",
}
CONFIDENCE_LABELS = {"HIGH": "高", "MEDIUM": "中", "LOW": "低", "NA": "无"}


def load_context(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到 manifest.json：{manifest_path}")
    manifest = agg.load_json(manifest_path)

    config_path = run_dir / "run-config.json"
    config = agg.load_json(config_path) if config_path.exists() else {}
    config.setdefault("input_path", manifest.get("input", ""))
    config.setdefault("role_title", agg.default_job_group_from_config(config, run_dir) or run_dir.name)
    config.setdefault("stage", "unknown")
    config.setdefault("gate_policy", "standard")
    config.setdefault("thresholds", agg.DEFAULT_THRESHOLDS)
    if config.get("stage") == "re_screened":
        raise ValueError("当前是复筛评估阶段，不生成初筛交付文件夹。")

    default_job_group = agg.default_job_group_from_config(config, run_dir) or "未分组岗位"
    manifest_by_id = {item["candidate_id"]: item for item in manifest.get("files", [])}

    raw_path = run_dir / "evaluations.jsonl"
    enriched_path = run_dir / "evaluations.enriched.jsonl"
    if raw_path.exists():
        raw_by_id: dict[str, dict[str, Any]] = {}
        for item in agg.load_jsonl(raw_path):
            cid = str(item.get("candidate_id", "")).strip()
            if not cid:
                raise ValueError("evaluations.jsonl 中存在缺少 candidate_id 的记录")
            if cid in raw_by_id:
                raise ValueError(f"evaluations.jsonl 中候选人重复：{cid}")
            raw_by_id[cid] = item

        rows: list[dict[str, Any]] = []
        for cid, manifest_record in manifest_by_id.items():
            raw = raw_by_id.get(cid)
            if raw is None:
                rows.append(agg.placeholder_evaluation(manifest_record, default_job_group, config["stage"], config["gate_policy"]))
            else:
                row, _warnings = agg.normalize_evaluation(
                    raw,
                    manifest_record,
                    default_job_group,
                    config["stage"],
                    config["gate_policy"],
                    config.get("thresholds", agg.DEFAULT_THRESHOLDS),
                )
                rows.append(row)
        if manifest_by_id:
            for cid, manifest_record in manifest_by_id.items():
                if manifest_record.get("duplicate_of"):
                    row = next((r for r in rows if r.get("candidate_id") == cid), None)
                    if row:
                        row.update({
                            "tier": "X",
                            "gate_status": "UNKNOWN",
                            "score": None,
                            "coverage": 0,
                            "confidence": "NA",
                            "one_line_reason": f"重复文件，已映射至 {manifest_record['duplicate_of']}",
                            "next_step": "合并重复记录，不重复进入排名",
                        })
    elif enriched_path.exists():
        rows = agg.load_jsonl(enriched_path)
        for row in rows:
            row.setdefault("job_group", default_job_group)
            row.setdefault("stage", config["stage"])
            row.setdefault("conditional_gate_count", 0)
            row.setdefault("gate_notes", [])
    else:
        raise FileNotFoundError("未找到 evaluations.jsonl 或 evaluations.enriched.jsonl。请先完成结构化评估。")

    rows.sort(
        key=lambda row: (
            row.get("job_group", ""),
            agg.TIER_ORDER.get(row.get("tier", "X"), 9),
            -(row.get("score") if row.get("score") is not None else -1),
            -row.get("coverage", 0),
            row.get("candidate_id", ""),
        )
    )
    if any("rank" not in row or row.get("rank") is None for row in rows):
        group_rank_maps: dict[str, dict[tuple[Any, ...], int]] = defaultdict(dict)
        for row in rows:
            group = row.get("job_group", default_job_group)
            rank_key = (row.get("tier"), row.get("score"), row.get("coverage"), row.get("gate_status"))
            rank_map = group_rank_maps[group]
            if rank_key not in rank_map:
                rank_map[rank_key] = len(rank_map) + 1
            row["rank"] = rank_map[rank_key]

    return config, manifest, rows


def gate_label(row: dict[str, Any]) -> str:
    status = str(row.get("gate_status", "UNKNOWN")).upper()
    conditional_count = int(row.get("conditional_gate_count") or 0)
    if status == "PASS" and conditional_count > 0:
        label = "有条件通过"
    else:
        label = GATE_LABELS.get(status, status or "未知")
    notes = [str(n).strip() for n in (row.get("gate_notes") or []) if str(n).strip()]
    if notes:
        label += "\n条件说明：" + "；".join(notes)
    return label


def Chinese_stage(value: Any) -> str:
    return STAGE_LABELS.get(str(value or "unknown"), str(value or "未确认"))


def cell_value(row: dict[str, Any], index: int) -> Any:
    tier = str(row.get("tier", "X")).upper()
    coverage = row.get("coverage")
    coverage_value: float | None = None
    if coverage is not None:
        try:
            coverage_value = float(coverage) / 100.0
        except (TypeError, ValueError):
            coverage_value = None
    values = [
        row.get("rank") if row.get("rank") is not None else "—",
        row.get("job_group") or "—",
        row.get("candidate_id") or "—",
        row.get("display_name") or row.get("candidate_id") or "—",
        Chinese_stage(row.get("stage")),
        TIER_LABELS.get(tier, tier),
        gate_label(row),
        row.get("score") if row.get("score") is not None else "—",
        coverage_value if coverage_value is not None else "—",
        CONFIDENCE_LABELS.get(str(row.get("confidence", "NA")).upper(), str(row.get("confidence") or "无")),
        row.get("strongest_signal") or "—",
        row.get("main_gap") or "—",
        row.get("next_step") or "—",
        row.get("one_line_reason") or "—",
    ]
    return values[index]


def apply_border(cell, color: str = BORDER, style: str = "thin") -> None:
    side = Side(style=style, color=color)
    cell.border = Border(left=side, right=side, top=side, bottom=side)


def estimated_lines(value: Any, width: float) -> int:
    text = str(value or "").replace("\r", "")
    if not text:
        return 1
    chars_per_line = max(6.0, width / 2.1)
    total = 0
    for part in text.split("\n"):
        total += max(1, math.ceil(len(part) / chars_per_line))
    return total


def write_excel(rows: list[dict[str, Any]], config: dict[str, Any], output_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "简历初筛评估"
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.tabColor = BLUE

    wb.properties.title = "招聘简历筛选评估结果"
    wb.properties.subject = "简历初筛评估"
    wb.properties.creator = "招聘简历筛选小助手｜little_star_byte"
    wb.properties.lastModifiedBy = "招聘简历筛选小助手｜little_star_byte"
    wb.properties.keywords = "招聘,简历,初筛,评估"
    wb.properties.category = "招聘筛选"

    blue_fill = PatternFill("solid", fgColor=BLUE)
    light_blue_fill = PatternFill("solid", fgColor=LIGHT_BLUE)
    very_light_fill = PatternFill("solid", fgColor=VERY_LIGHT_BLUE)
    a_fill = PatternFill("solid", fgColor=A_LIGHT)
    b_fill = PatternFill("solid", fgColor=B_LIGHT)

    # Title band.
    for col in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill = blue_fill
        cell.border = Border(bottom=Side(style="medium", color=RED))
    ws.merge_cells("A1:N1")
    ws["A1"] = "招聘简历筛选评估结果"
    ws["A1"].font = Font(name="Microsoft YaHei", size=16, bold=True, color=WHITE)
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 32

    # Metadata row.
    for col in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=2, column=col)
        cell.fill = light_blue_fill
        cell.border = Border(bottom=Side(style="thin", color=BORDER))
    ws.merge_cells("A2:N2")
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    ws["A2"] = (
        f"岗位：{config.get('role_title') or '未命名岗位'}    "
        f"阶段：{Chinese_stage(config.get('stage'))}    "
        f"候选人数：{len(rows)}    生成时间：{generated}"
    )
    ws["A2"].font = Font(name="Microsoft YaHei", size=10, color=BLUE)
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 24

    # Header row.
    header_row = 3
    for col, header in enumerate(HEADERS, 1):
        cell = ws.cell(row=header_row, column=col, value=header)
        cell.fill = blue_fill
        cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=WHITE)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(
            left=Side(style="thin", color=BLUE),
            right=Side(style="thin", color=BLUE),
            top=Side(style="thin", color=BLUE),
            bottom=Side(style="medium", color=RED),
        )
    ws.row_dimensions[header_row].height = 28

    for row_index, record in enumerate(rows, start=4):
        is_alt = (row_index % 2 == 0)
        base_fill = very_light_fill if is_alt else PatternFill("solid", fgColor=WHITE)
        tier = str(record.get("tier", "X")).upper()

        max_lines = 1
        for col in range(1, len(HEADERS) + 1):
            value = cell_value(record, col - 1)
            cell = ws.cell(row=row_index, column=col, value=value)
            cell.font = Font(name="Microsoft YaHei", size=10, color=TEXT)
            cell.fill = base_fill
            apply_border(cell)

            if col in (1, 3, 5, 6, 8, 9, 10):
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=(col == 6))
            elif col == 7:
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                max_lines = max(max_lines, estimated_lines(value, COL_WIDTHS[col - 1]))
            elif col in (11, 12, 13, 14):
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
                max_lines = max(max_lines, estimated_lines(value, COL_WIDTHS[col - 1]))
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

            if col == 6:
                cell.font = Font(
                    name="Microsoft YaHei",
                    size=10,
                    bold=tier in ("A", "B"),
                    color=RED if tier == "A" else BLUE if tier == "B" else MUTED,
                )
                if tier == "A":
                    cell.fill = a_fill
                elif tier == "B":
                    cell.fill = b_fill

            if col == 8 and isinstance(value, (int, float)):
                cell.number_format = "0"
                cell.font = Font(name="Microsoft YaHei", size=10, bold=tier in ("A", "B"), color=BLUE if tier in ("A", "B") else TEXT)
            if col == 9 and isinstance(value, (int, float)):
                cell.number_format = "0%"
            if col == 10:
                cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color=BLUE if str(record.get("confidence")).upper() == "HIGH" else MUTED)

        ws.row_dimensions[row_index].height = min(150, max(24, max_lines * 16 + 4))

    for index, width in enumerate(COL_WIDTHS, 1):
        ws.column_dimensions[chr(64 + index)].width = width

    last_row = max(3, 3 + len(rows))
    ws.freeze_panes = "A4"
    ws.auto_filter.ref = f"A3:N{last_row}"
    ws.print_title_rows = "1:3"
    ws.print_area = f"A1:N{last_row}"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_margins.left = ws.page_margins.right = 0.3
    ws.page_margins.top = ws.page_margins.bottom = 0.5

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)
    wb.close()


def resolve_original_file(manifest_record: dict[str, Any], manifest: dict[str, Any]) -> Path | None:
    source_path = manifest_record.get("source_path")
    if source_path:
        p = Path(str(source_path))
        if p.is_file():
            return p
    source_name = manifest_record.get("source_name")
    base = manifest.get("input")
    if source_name and base:
        p = Path(str(base)) / str(source_name)
        if p.is_file():
            return p
    return None


def copy_resumes(rows: list[dict[str, Any]], manifest: dict[str, Any], output_dir: Path) -> tuple[dict[str, int], list[str]]:
    manifest_by_id = {item["candidate_id"]: item for item in manifest.get("files", [])}
    copied = {"A": 0, "B": 0, "C": 0}
    warnings: list[str] = []
    for tier in ("A", "B", "C"):
        (output_dir / tier).mkdir(parents=True, exist_ok=True)

    for row in rows:
        tier = str(row.get("tier", "X")).upper()
        if tier not in copied:
            continue
        cid = str(row.get("candidate_id", ""))
        manifest_record = manifest_by_id.get(cid)
        if not manifest_record:
            warnings.append(f"{cid}: 未在 manifest.json 中找到原简历记录")
            continue
        source = resolve_original_file(manifest_record, manifest)
        if not source:
            warnings.append(f"{cid}: 未找到原始简历文件")
            continue
        target_dir = output_dir / tier
        target = target_dir / source.name
        if target.exists():
            target = target_dir / f"{cid}_{source.name}"
        try:
            shutil.copy2(source, target)
            copied[tier] += 1
        except Exception as exc:
            warnings.append(f"{cid}: 复制原简历失败：{exc}")
    return copied, warnings


def open_folder(path: Path) -> None:
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer.exe", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:
        print(f"提示：无法自动打开文件夹（{exc}）。请手动打开：{path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="导出初筛交付结果：Excel + A/B/C 原简历文件夹")
    parser.add_argument("--run-dir", required=True, help="包含 manifest.json 和结构化评估的运行目录")
    parser.add_argument("--output-dir", help="交付目录；默认 <run-dir>/初筛结果")
    parser.add_argument("--no-open", action="store_true", help="测试或无桌面环境下不自动打开文件夹")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else run_dir / "初筛结果"
    if not run_dir.is_dir():
        raise FileNotFoundError(f"运行目录不存在：{run_dir}")

    config, manifest, rows = load_context(run_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    excel_path = output_dir / "简历初筛评估结果.xlsx"
    write_excel(rows, config, excel_path)
    copied, warnings = copy_resumes(rows, manifest, output_dir)

    print(f"交付文件夹：{output_dir}")
    print(f"Excel：{excel_path}")
    print(f"原简历文件夹：A={copied['A']} 份，B={copied['B']} 份，C={copied['C']} 份")
    for warning in warnings:
        print(f"提示：{warning}")
    if not args.no_open:
        open_folder(output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())