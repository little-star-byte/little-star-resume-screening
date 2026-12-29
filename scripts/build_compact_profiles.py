#!/usr/bin/env python3
"""Build compact, role-agnostic reading profiles for fast batch triage."""
from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any

DATE_RANGE = re.compile(
    r"((?:19|20)\d{2})[./年](\d{1,2})\s*[-–—至~]\s*(至今|(?:19|20)\d{2}[./年]\d{1,2})"
)
OUTCOME_HINT = re.compile(
    r"\d+(?:\.\d+)?[%％]|提升|增长|降低|节省|缩短|上线|落地|交付|验收|营收|收入|转化|留存|降本|提效|获客|复购|DAU|MAU|GMV",
    re.I,
)
RESPONSIBILITY_HINT = re.compile(
    r"负责|主导|统筹|推进|制定|搭建|设计|规划|管理|协调|带领|牵头|参与|完成|推动",
    re.I,
)
BOILERPLATE = (
    "id：", "简历下载", "扫码", "微信", "智联app", "点击此处", "在电脑端查看", "应聘企业：",
    "应聘职位：", "工作地点：", "手机：", "电话：", "邮箱：", "基本信息", "求职意向",
)


def clean_line(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def read_text(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def quality_score(line: str) -> float:
    n = len(line)
    score = 0.0
    if 25 <= n <= 170:
        score += 4.0
    elif 16 <= n < 230:
        score += 2.0
    else:
        score -= 2.0
    if re.search(r"\d", line):
        score += 2.0
    if OUTCOME_HINT.search(line):
        score += 3.0
    if RESPONSIBILITY_HINT.search(line):
        score += 1.5
    return score


def compact_profile(record: dict[str, Any], text: str) -> dict[str, Any]:
    raw_lines = [clean_line(x) for x in text.splitlines() if clean_line(x)]
    lines = [x for x in raw_lines if not any(token in x.lower() for token in BOILERPLATE)]

    role_context: list[str] = []
    for index, line in enumerate(lines):
        if DATE_RANGE.search(line):
            block = lines[max(0, index - 2):index + 1]
            for item in block:
                if item not in role_context and len(item) <= 80:
                    role_context.append(item)
            if len(role_context) >= 16:
                break

    outcomes = sorted(
        ((quality_score(line), line[:200]) for line in lines if 12 <= len(line) <= 240 and OUTCOME_HINT.search(line)),
        reverse=True,
    )
    responsibilities = sorted(
        ((quality_score(line), line[:200]) for line in lines if 12 <= len(line) <= 240 and RESPONSIBILITY_HINT.search(line)),
        reverse=True,
    )

    summary: list[str] = []
    for _, line in outcomes[:6] + responsibilities[:8] + [(0.0, x) for x in role_context]:
        if line and line not in summary:
            summary.append(line)
        if len(summary) >= 10:
            break

    return {
        "candidate_id": record["candidate_id"],
        "display_name": record.get("profile", {}).get("display_name"),
        "status": record.get("status"),
        "text_chars": record.get("text_chars", len(text)),
        "profile": record.get("profile", {}),
        "role_context": role_context[:16],
        "outcome_lines": [line for _, line in outcomes[:6]],
        "responsibility_lines": [line for _, line in responsibilities[:6]],
        "summary_lines": summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build compact reading profiles for a resume run")
    parser.add_argument("--run-dir", required=True, help="Run directory containing candidates.jsonl and texts/")
    args = parser.parse_args()

    run_dir = Path(args.run_dir).expanduser().resolve()
    candidates_path = run_dir / "candidates.jsonl"
    if not candidates_path.exists():
        raise FileNotFoundError(candidates_path)
    records = [json.loads(line) for line in candidates_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    started = time.perf_counter()
    profiles: list[dict[str, Any]] = []
    for record in records:
        text_path = run_dir / record["text_path"] if record.get("text_path") else None
        if not text_path or not text_path.exists():
            profiles.append({
                "candidate_id": record["candidate_id"],
                "display_name": record.get("profile", {}).get("display_name"),
                "status": record.get("status"),
                "text_chars": 0,
                "profile": record.get("profile", {}),
                "role_context": [],
                "outcome_lines": [],
                "responsibility_lines": [],
                "summary_lines": ["简历文本不可用或尚未提取"],
            })
            continue
        profiles.append(compact_profile(record, read_text(text_path)))

    jsonl_path = run_dir / "compact-profiles.jsonl"
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as fh:
        for profile in profiles:
            fh.write(json.dumps(profile, ensure_ascii=False) + "\n")

    md_lines = ["# 简历快速阅读摘要", ""]
    for profile in profiles:
        p = profile.get("profile", {})
        md_lines.extend([
            f"## {profile['candidate_id']} {profile.get('display_name') or ''}",
            "",
            f"- 工作经验：{p.get('years_experience', '未知')} 年；学历：{p.get('highest_degree_found', '未知')}；"
            f"目标：{' / '.join(p.get('target_roles', [])) or '未识别'}",
        ])
        for line in profile.get("summary_lines", []):
            md_lines.append(f"- {line}")
        md_lines.append("")
    (run_dir / "compact-profiles.md").write_text("\n".join(md_lines), encoding="utf-8")

    elapsed = time.perf_counter() - started
    print(json.dumps({"profiles": len(profiles), "elapsed_sec": round(elapsed, 2), "jsonl": str(jsonl_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
