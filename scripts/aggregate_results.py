#!/usr/bin/env python3
"""Validate candidate evaluations and build role-group-aware triage reports."""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TIER_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "X": 4}
GATE_ORDER = {"PASS": 0, "CONDITIONAL_PASS": 1, "REVIEW": 2, "UNKNOWN": 3, "FAIL": 4}
TIER_ACTION = {
    "A": "优先沟通，安排初轮面谈",
    "B": "可进一步看，补齐关键信息后排序",
    "C": "先核实门槛或证据，再决定是否沟通",
    "D": "暂不优先；人工确认，不自动淘汰",
    "X": "补充材料或人工查看原始简历",
}
DEFAULT_THRESHOLDS = {
    "A": {"min_score": 85, "min_coverage": 60},
    "B": {"min_score": 70, "min_coverage": 50},
    "C": {"min_score": 55, "min_coverage": 0},
}


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path} at line {line_number}: {exc}") from exc
    return rows


def redact(text: str) -> str:
    value = text or ""
    value = re.sub(r"1[3-9]\d{9}", "[手机号已脱敏]", value)
    value = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[邮箱已脱敏]", value)
    return value.strip()


def canonical_gate_status(items: list[dict[str, Any]], fallback: str) -> str:
    if not items:
        return fallback if fallback in GATE_ORDER else "UNKNOWN"
    statuses = {str(item.get("status", "UNKNOWN")).upper() for item in items}
    if "FAIL" in statuses:
        return "FAIL"
    if "UNKNOWN" in statuses:
        return "UNKNOWN"
    if "REVIEW" in statuses:
        return "REVIEW"
    return "PASS"


def prior_screened_gate_status(items: list[dict[str, Any]], provided: str) -> str:
    """Previously screened candidates keep prior gate status unless a clear issue appears."""
    if provided in ("FAIL", "REVIEW"):
        return provided
    if any(str(item.get("status", "")).upper() == "FAIL" for item in items):
        return "FAIL"
    if any(str(item.get("status", "")).upper() == "REVIEW" for item in items):
        return "REVIEW"
    return "PASS"


def compute_dimensions(dimensions: list[dict[str, Any]]) -> tuple[int | None, int, str, list[str]]:
    warnings: list[str] = []
    known_weight = 0.0
    weighted_score = 0.0
    total_weight = 0.0
    for index, dim in enumerate(dimensions):
        weight = float(dim.get("weight", 0))
        total_weight += weight
        raw_score = dim.get("score")
        evidence_type = str(dim.get("evidence_type", "NA")).upper()
        evidence = str(dim.get("evidence", "")).strip()
        if raw_score in (None, "", "NA", "na"):
            if evidence_type != "NA":
                warnings.append(f"dimension {dim.get('id', index)} has no score; treated as NA")
            continue
        try:
            score = int(raw_score)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid score for dimension {dim.get('id', index)}: {raw_score!r}") from exc
        if score not in (1, 2, 3, 4):
            raise ValueError(f"Dimension {dim.get('id', index)} score must be 1-4 or NA, got {score}")
        if evidence_type not in ("DIRECT", "INDIRECT"):
            raise ValueError(f"Dimension {dim.get('id', index)} needs DIRECT or INDIRECT evidence_type")
        if not evidence:
            raise ValueError(f"Dimension {dim.get('id', index)} has score {score} but no evidence")
        known_weight += weight
        weighted_score += weight * score
    if dimensions and abs(total_weight - 100.0) > 0.1:
        raise ValueError(f"Dimension weights must total 100; got {total_weight:g}")
    if known_weight <= 0:
        return None, 0, "NA", warnings
    score = int((100.0 * weighted_score / (4.0 * known_weight)) + 0.5)
    coverage = int(round(known_weight))
    if coverage >= 75:
        confidence = "HIGH"
    elif coverage >= 50:
        confidence = "MEDIUM"
    else:
        confidence = "LOW"
    return score, coverage, confidence, warnings


def derive_tier(gate_status: str, score: int | None, coverage: int, thresholds: dict[str, dict[str, float]]) -> str:
    if gate_status == "FAIL":
        return "D"
    if gate_status == "UNKNOWN":
        return "X"
    if gate_status == "REVIEW":
        return "C"
    if score is None:
        return "X"
    a = thresholds.get("A", DEFAULT_THRESHOLDS["A"])
    b = thresholds.get("B", DEFAULT_THRESHOLDS["B"])
    c = thresholds.get("C", DEFAULT_THRESHOLDS["C"])
    if score >= float(a.get("min_score", 85)) and coverage >= float(a.get("min_coverage", 60)):
        return "A"
    if score >= float(b.get("min_score", 70)) and coverage >= float(b.get("min_coverage", 50)):
        return "B"
    if score >= float(c.get("min_score", 55)) and coverage >= float(c.get("min_coverage", 0)):
        return "C"
    return "D"


def normalize_evaluation(
    raw: dict[str, Any],
    manifest_record: dict[str, Any] | None,
    default_job_group: str,
    default_stage: str,
    default_gate_policy: str,
    thresholds: dict[str, dict[str, float]] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    candidate_id = str(raw.get("candidate_id", "")).strip()
    if not candidate_id:
        raise ValueError("Evaluation is missing candidate_id")
    profile = (manifest_record or {}).get("profile", {})
    display_name = str(raw.get("display_name") or profile.get("display_name") or candidate_id)
    job_group = str(raw.get("job_group") or default_job_group or "未分组岗位")
    stage = str(raw.get("stage") or default_stage or "unknown").lower()
    if stage not in ("initial", "re_screened", "unknown"):
        raise ValueError(f"{candidate_id}: invalid stage {stage!r}")
    gate_policy = str(raw.get("gate_policy") or default_gate_policy or "standard").lower()
    if gate_policy not in ("standard", "prior_screened", "auto"):
        raise ValueError(f"{candidate_id}: invalid gate_policy {gate_policy!r}")
    if gate_policy == "auto":
        gate_policy = "prior_screened" if stage == "re_screened" else "standard"

    gate_items = list(raw.get("gate_items") or [])
    provided_gate = str(raw.get("gate_status", "")).upper()
    if gate_policy == "prior_screened":
        gate_status = prior_screened_gate_status(gate_items, provided_gate)
    else:
        gate_status = canonical_gate_status(gate_items, provided_gate)
    if provided_gate and provided_gate != gate_status:
        warnings.append(f"{candidate_id}: gate_status changed from {provided_gate} to {gate_status}")
    for item in gate_items:
        status = str(item.get("status", "UNKNOWN")).upper()
        if status not in GATE_ORDER:
            raise ValueError(f"{candidate_id}: invalid gate status {status!r}")
        if status != "UNKNOWN" and not str(item.get("evidence", "")).strip():
            raise ValueError(f"{candidate_id}: gate item {item.get('id', '?')} needs evidence")
        if status == "CONDITIONAL_PASS" and not str(item.get("note") or item.get("explanation") or "").strip():
            raise ValueError(f"{candidate_id}: CONDITIONAL_PASS gate item {item.get('id', '?')} needs a note")

    raw_dimensions = list(raw.get("dimensions") or [])
    score, coverage, confidence, dim_warnings = compute_dimensions(raw_dimensions)
    warnings.extend(f"{candidate_id}: {item}" for item in dim_warnings)
    tier = derive_tier(gate_status, score, coverage, thresholds or DEFAULT_THRESHOLDS)
    if raw.get("tier") and str(raw.get("tier")).upper() != tier:
        warnings.append(f"tier changed from {raw.get('tier')} to {tier} by rules")

    verify = [str(item).strip() for item in (raw.get("verify") or []) if str(item).strip()]
    timeline_findings = raw.get("timeline_findings") or []
    probes = [str(item).strip() for item in (raw.get("interview_probes") or []) if str(item).strip()]
    conditional_items = [item for item in gate_items if str(item.get("status", "")).upper() == "CONDITIONAL_PASS"]
    conditional_gate_count = len(conditional_items)
    gate_notes = [redact(str(item.get("note") or item.get("explanation") or "").strip()) for item in conditional_items]
    return {
        "candidate_id": candidate_id,
        "display_name": display_name,
        "job_group": job_group,
        "stage": stage,
        "gate_policy": gate_policy,
        "prior_screen_note": redact(str(raw.get("prior_screen_note") or "")),
        "gate_status": gate_status,
        "gate_items": gate_items,
        "conditional_gate_count": conditional_gate_count,
        "gate_notes": gate_notes,
        "dimensions": raw_dimensions,
        "score": score,
        "coverage": coverage,
        "confidence": confidence,
        "tier": tier,
        "one_line_reason": redact(str(raw.get("one_line_reason") or "未提供评估理由")),
        "strongest_signal": redact(str(raw.get("strongest_signal") or "未识别")),
        "main_gap": redact(str(raw.get("main_gap") or "待核实")),
        "verify": [redact(item) for item in verify],
        "timeline_findings": timeline_findings,
        "interview_probes": [redact(item) for item in probes],
        "next_step": redact(str(raw.get("next_step") or TIER_ACTION[tier])),
        "human_decision": redact(str(raw.get("human_decision") or "")),
        "override_reason": redact(str(raw.get("override_reason") or "")),
        "duplicate_of": (manifest_record or {}).get("duplicate_of"),
    }, warnings


def placeholder_evaluation(
    manifest_record: dict[str, Any], default_job_group: str, default_stage: str, default_gate_policy: str
) -> dict[str, Any]:
    profile = manifest_record.get("profile", {})
    cid = manifest_record["candidate_id"]
    return {
        "candidate_id": cid,
        "display_name": profile.get("display_name") or cid,
        "job_group": default_job_group or "未分组岗位",
        "stage": default_stage or "unknown",
        "gate_policy": default_gate_policy or "standard",
        "prior_screen_note": "",
        "gate_status": "UNKNOWN",
        "gate_items": [],
        "conditional_gate_count": 0,
        "gate_notes": [],
        "dimensions": [],
        "score": None,
        "coverage": 0,
        "confidence": "NA",
        "tier": "X",
        "one_line_reason": "未找到该候选人的评估记录",
        "strongest_signal": "未评估",
        "main_gap": "缺少评估记录或简历无法解析",
        "verify": ["补充可读简历或重新运行评估"],
        "timeline_findings": [],
        "interview_probes": [],
        "next_step": TIER_ACTION["X"],
        "human_decision": "",
        "override_reason": "",
        "duplicate_of": manifest_record.get("duplicate_of"),
    }


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields = [
        "rank", "job_group", "candidate_id", "display_name", "stage", "tier", "gate_status", "conditional_gate_count", "score",
        "coverage", "confidence", "strongest_signal", "main_gap", "next_step", "one_line_reason",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field, "") for field in fields})


def md_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ").strip()


def render_summary(
    path: Path,
    run_dir: Path,
    config: dict[str, Any],
    rows: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    role_title = config.get("role_title") or run_dir.name
    tier_counts = Counter(row["tier"] for row in rows)
    gate_counts = Counter(row["gate_status"] for row in rows)
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[row["job_group"]].append(row)

    lines = [
        f"# 简历批量粗筛汇总 — {role_title}",
        "",
        f"- 运行编号：`{run_dir.name}`",
        f"- 模式：`{config.get('mode', 'triage')}`",
        f"- 筛选阶段：`{config.get('stage', 'unknown')}`",
        f"- 门槛策略：`{config.get('gate_policy', 'standard')}`",
        f"- Role Brief 状态：`{config.get('role_brief_status', 'unknown')}`",
        f"- 评分卡版本：`{config.get('rubric_version', 'unknown')}`",
        f"- 输入路径：`{config.get('input_path', '')}`",
        f"- 评估候选人数：{len(rows)}",
        f"- 岗位族数量：{len(groups)}",
        f"- 分类阈值：A ≥{config.get('thresholds', DEFAULT_THRESHOLDS).get('A', {}).get('min_score', 85)}/覆盖≥{config.get('thresholds', DEFAULT_THRESHOLDS).get('A', {}).get('min_coverage', 60)}；B ≥{config.get('thresholds', DEFAULT_THRESHOLDS).get('B', {}).get('min_score', 70)}/覆盖≥{config.get('thresholds', DEFAULT_THRESHOLDS).get('B', {}).get('min_coverage', 50)}；C ≥{config.get('thresholds', DEFAULT_THRESHOLDS).get('C', {}).get('min_score', 55)}",
        "",
        "## 分类分布",
        "",
        "| 分类 | 数量 | 下一步 |",
        "|---|---:|---|",
    ]
    for tier in ("A", "B", "C", "D", "X"):
        lines.append(f"| {tier} | {tier_counts.get(tier, 0)} | {TIER_ACTION[tier]} |")
    lines.extend(["", "## 岗位族概览", "", "| 岗位族 | 人数 | A | B | C | D | X | 阶段 |", "|---|---:|---:|---:|---:|---:|---:|---|"])
    for group_name in sorted(groups):
        group_rows = groups[group_name]
        group_counts = Counter(row["tier"] for row in group_rows)
        stages = sorted({row.get("stage", "unknown") for row in group_rows})
        lines.append(
            f"| {md_cell(group_name)} | {len(group_rows)} | {group_counts.get('A', 0)} | {group_counts.get('B', 0)} | {group_counts.get('C', 0)} | {group_counts.get('D', 0)} | {group_counts.get('X', 0)} | {','.join(stages)} |"
        )

    for group_name in sorted(groups):
        group_rows = groups[group_name]
        lines.extend([
            "",
            f"## 岗位族：{group_name}",
            "",
            "| 组内排名 | ID | 姓名 | 分类 | 粗分 | 覆盖 | 置信度 | 最强信号 | 待核实 / 缺口 | 下一步 |",
            "|---:|---|---|---|---:|---:|---|---|---|---|",
        ])
        priority = [row for row in group_rows if row["tier"] in ("A", "B", "C")][:20]
        if not priority:
            lines.append("| - | - | 暂无 A/B/C 候选人 | - | - | - | - | - | - | - |")
        for row in priority:
            lines.append(
                "| {rank} | {cid} | {name} | {tier} | {score} | {coverage}% | {conf} | {signal} | {gap} | {step} |".format(
                    rank=row["rank"],
                    cid=row["candidate_id"],
                    name=md_cell(row["display_name"]),
                    tier=row["tier"],
                    score="" if row["score"] is None else row["score"],
                    coverage=row["coverage"],
                    conf=row["confidence"],
                    signal=md_cell(row["strongest_signal"]),
                    gap=md_cell(row["main_gap"]),
                    step=md_cell(row["next_step"]),
                )
            )
    lines.extend([
        "",
        "## 说明与限制",
        "",
        "- 分数只在同一岗位族、同一评分卡版本、同一批次内用于排序，不做跨岗位比较。",
        "- 缺失证据使用 NA，不按 0 分处理；覆盖度低会降低置信度。",
        "- 复筛评估不做 A/B/C/D/X 重新分流；本文件仅用于初筛。",
        "- A/B/C/D/X 是人工复核建议，不自动录用或淘汰候选人。",
        "- 本批次不是随机样本，不能推断整体市场或录用概率。",
    ])
    if config.get("role_brief_status") != "confirmed":
        lines.append("- Role Brief 状态未确认，不能作为正式初筛结果；请先确认标准。")
    if config.get("stage") == "unknown":
        lines.append("- 本批次未说明筛选阶段；如为复筛评估，请改走复筛评估卡流程，不运行本脚本生成 A/B/C/D/X。")
    if warnings:
        lines.extend(["", "## 校验提示", ""])
        for warning in warnings[:30]:
            lines.append(f"- {warning}")
        if len(warnings) > 30:
            lines.append(f"- 其余 {len(warnings) - 30} 条见 audit-log.json")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_cards(path: Path, rows: list[dict[str, Any]], card_tiers: set[str]) -> None:
    lines = ["# 候选人简卡", ""]
    for row in rows:
        if row["tier"] not in card_tiers:
            continue
        lines.extend([
            f"## {row['candidate_id']} {row['display_name']} — {row['tier']}",
            "",
            f"- 岗位族：{row['job_group']}",
            f"- 阶段：{row['stage']}",
            f"- 组内排名：{row['rank']}",
            f"- 门槛/复核状态：{row['gate_status']}",
            f"- 岗位相关粗分：{'' if row['score'] is None else row['score']} / 100",
            f"- 证据覆盖：{row['coverage']}%",
            f"- 置信度：{row['confidence']}",
            f"- 一句话理由：{row['one_line_reason']}",
            f"- 最强信号：{row['strongest_signal']}",
            f"- 主要缺口：{row['main_gap']}",
            f"- 下一步：{row['next_step']}",
            "",
        ])
        evidence_lines: list[str] = []
        for item in row.get("gate_items", []):
            if item.get("evidence"):
                evidence_lines.append(f"- [{item.get('id', 'G')} / {item.get('status', '')}] {redact(str(item.get('evidence')))}")
        for dim in row.get("dimensions", []):
            if dim.get("evidence"):
                score_text = "NA" if dim.get("score") in (None, "NA") else f"{dim.get('score')}/4"
                evidence_lines.append(f"- [{dim.get('id', 'D')} / {score_text}] {redact(str(dim.get('evidence')))}")
        if evidence_lines:
            lines.extend(["### 证据摘录", ""] + evidence_lines + [""])
        if row.get("gate_notes"):
            lines.extend(["### 门槛额外说明", ""] + [f"- {note}" for note in row["gate_notes"] if note] + [""])
        if row.get("verify"):
            lines.extend(["### 待核实", ""] + [f"- {item}" for item in row["verify"]] + [""])
        if row.get("timeline_findings"):
            lines.extend(["### 时间线核验", ""])
            for item in row["timeline_findings"]:
                lines.append(f"- 发现：{item.get('finding', '')}")
                lines.append(f"  影响：{item.get('impact', '')}")
            lines.append("")
        if row.get("interview_probes"):
            lines.extend(["### 面试问题与追问建议", ""] + [f"- {item}" for item in row["interview_probes"]] + [""])
    path.write_text("\n".join(lines), encoding="utf-8")


def default_job_group_from_config(config: dict[str, Any], run_dir: Path) -> str:
    if config.get("job_group"):
        return str(config["job_group"])
    groups = config.get("job_groups") or []
    if groups and isinstance(groups, list) and isinstance(groups[0], dict):
        return str(groups[0].get("job_group") or "")
    return str(config.get("role_title") or run_dir.name)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build validated triage reports from evaluations.jsonl")
    parser.add_argument("--run-dir", required=True, help="Run directory created by prepare_library.py")
    parser.add_argument("--evaluations", help="Defaults to <run-dir>/evaluations.jsonl")
    parser.add_argument("--card-tiers", default="A,B,C", help="Comma-separated tiers to render in candidate-cards.md")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).expanduser().resolve()
    manifest_path = run_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest.json not found in {run_dir}")
    manifest = load_json(manifest_path)
    config_path = run_dir / "run-config.json"
    config = load_json(config_path) if config_path.exists() else {}
    config.setdefault("input_path", manifest.get("input", ""))
    config.setdefault("role_title", default_job_group_from_config(config, run_dir) or run_dir.name)
    config.setdefault("mode", "triage")
    config.setdefault("interaction_mode", "guided")
    config.setdefault("stage", "unknown")
    config.setdefault("gate_policy", "standard")
    config.setdefault("role_brief_status", "unknown")
    config.setdefault("rubric_version", "unknown")
    if config.get("stage") == "re_screened":
        raise ValueError("stage=re_screened 使用复筛评估卡流程，不运行 A/B/C/D/X 聚合脚本。")
    default_job_group = default_job_group_from_config(config, run_dir)

    eval_path = Path(args.evaluations).expanduser().resolve() if args.evaluations else run_dir / "evaluations.jsonl"
    if not eval_path.exists():
        raise FileNotFoundError(f"Evaluation file not found: {eval_path}")
    raw_by_id: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for item in load_jsonl(eval_path):
        cid = str(item.get("candidate_id", "")).strip()
        if cid in raw_by_id:
            raise ValueError(f"Duplicate evaluation for {cid}")
        raw_by_id[cid] = item

    manifest_by_id = {item["candidate_id"]: item for item in manifest.get("files", [])}
    rows: list[dict[str, Any]] = []
    for cid, manifest_record in manifest_by_id.items():
        raw = raw_by_id.get(cid)
        if raw is None:
            warnings.append(f"{cid}: missing evaluation; inserted X placeholder")
            row = placeholder_evaluation(manifest_record, default_job_group, config["stage"], config["gate_policy"])
        else:
            row, item_warnings = normalize_evaluation(
                raw, manifest_record, default_job_group, config["stage"], config["gate_policy"], config.get("thresholds", DEFAULT_THRESHOLDS)
            )
            warnings.extend(item_warnings)
        if manifest_record.get("duplicate_of"):
            row.update({
                "tier": "X",
                "gate_status": "UNKNOWN",
                "score": None,
                "coverage": 0,
                "confidence": "NA",
                "one_line_reason": f"重复文件，已映射至 {manifest_record['duplicate_of']}",
                "next_step": "合并重复记录，不重复进入排名",
            })
        rows.append(row)

    rows.sort(key=lambda row: (row["job_group"], TIER_ORDER.get(row["tier"], 9), -(row["score"] if row["score"] is not None else -1), -row["coverage"], row["candidate_id"]))
    group_rank_maps: dict[str, dict[tuple[Any, ...], int]] = defaultdict(dict)
    for row in rows:
        group = row["job_group"]
        rank_key = (row["tier"], row["score"], row["coverage"], row["gate_status"])
        rank_map = group_rank_maps[group]
        if rank_key not in rank_map:
            rank_map[rank_key] = len(rank_map) + 1
        row["rank"] = rank_map[rank_key]

    tier_counts = Counter(row["tier"] for row in rows)
    gate_counts = Counter(row["gate_status"] for row in rows)
    confidence_counts = Counter(row["confidence"] for row in rows)

    write_csv(run_dir / "candidates.csv", rows)
    render_summary(run_dir / "batch-summary.md", run_dir, config, rows, warnings)
    card_tiers = {item.strip().upper() for item in args.card_tiers.split(",") if item.strip()}
    render_cards(run_dir / "candidate-cards.md", rows, card_tiers)

    with (run_dir / "evaluations.enriched.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    group_summary: dict[str, dict[str, Any]] = {}
    for group_name in sorted({row["job_group"] for row in rows}):
        group_rows = [row for row in rows if row["job_group"] == group_name]
        group_summary[group_name] = {
            "candidate_count": len(group_rows),
            "tier_counts": dict(Counter(row["tier"] for row in group_rows)),
            "gate_counts": dict(Counter(row["gate_status"] for row in group_rows)),
            "stages": sorted({row["stage"] for row in group_rows}),
        }

    summary = {
        "run_id": run_dir.name,
        "role_title": config.get("role_title"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stage": config.get("stage"),
        "gate_policy": config.get("gate_policy"),
        "candidate_count": len(rows),
        "job_group_count": len(group_summary),
        "tier_counts": dict(tier_counts),
        "gate_counts": dict(gate_counts),
        "confidence_counts": dict(confidence_counts),
        "job_groups": group_summary,
        "thresholds": config.get("thresholds", DEFAULT_THRESHOLDS),
        "warnings_count": len(warnings),
    }
    (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    audit = {
        "run_id": run_dir.name,
        "skill_version": manifest.get("skill_version", "1.0.0"),
        "role_title": config.get("role_title"),
        "mode": config.get("mode"),
        "interaction_mode": config.get("interaction_mode"),
        "stage": config.get("stage"),
        "gate_policy": config.get("gate_policy"),
        "role_brief_status": config.get("role_brief_status"),
        "rubric_version": config.get("rubric_version"),
        "input_path": config.get("input_path"),
        "manifest_created_at": manifest.get("created_at"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "counts": manifest.get("counts", {}),
        "tier_counts": dict(tier_counts),
        "gate_counts": dict(gate_counts),
        "job_groups": group_summary,
        "warnings": warnings,
        "thresholds": config.get("thresholds", DEFAULT_THRESHOLDS),
        "human_overrides": [
            {"candidate_id": row["candidate_id"], "human_decision": row.get("human_decision"), "override_reason": row.get("override_reason")}
            for row in rows if row.get("human_decision") or row.get("override_reason")
        ],
    }
    (run_dir / "audit-log.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())