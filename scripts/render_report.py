#!/usr/bin/env python3
"""Render verified code review findings to Markdown or SARIF 2.1.0.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote

SARIF_LEVEL = {
    "critical": "error",
    "high": "error",
    "medium": "warning",
    "low": "note",
}

SEVERITY_BADGE = {
    "critical": "CRITICAL",
    "high": "HIGH",
    "medium": "MEDIUM",
    "low": "LOW",
}

COVERAGE_LABEL = {
    "complete": "全部覆盖",
    "partial": "部分覆盖",
    "unreviewed": "尚无文件完成审查",
    "no_changes": "无变更",
}
INCOMPLETE_COVERAGE = {"partial", "unreviewed"}


def coverage_message(coverage: dict[str, Any], file_count: int) -> str:
    return (
        f"{COVERAGE_LABEL[coverage['status']]}（已审查 {coverage['reviewed_count']}/{file_count}，"
        f"跳过 {coverage['skipped_count']}，待审查 {coverage['unreviewed_count']}）"
    )


def render_markdown(data: dict[str, Any]) -> str:
    stats = data.get("stats") or {}
    sev = stats.get("by_severity") or {}
    findings = data.get("findings") or []
    scope = ", ".join(f"`{s}`" for s in (data.get("scope") or ["."]))

    lines = [
        "# Code Review Report",
        "",
        "| 指标 | 数值 |",
        "| :--- | :--- |",
        f"| 模式 | `{data.get('mode', 'unknown')}` |",
        f"| 范围 | {scope} |",
        f"| 已校验发现 | **{stats.get('verified_count', len(findings))}** (Critical: {sev.get('critical', 0)}, High: {sev.get('high', 0)}, Medium: {sev.get('medium', 0)}, Low: {sev.get('low', 0)}) |",
        f"| 校验过滤 | 驳回 {stats.get('rejected_count', 0)} / 去重 {stats.get('duplicate_count', 0)} |",
    ]
    diff = data.get("diff") or {}
    coverage = diff.get("coverage") or {}
    if diff:
        lines.extend([
            f"| 合入建议 | `{data['verdict']}` |",
            f"| 比较提交 | `{diff['base'][:12]}` → `{diff['head'][:12]}` |",
            f"| 变更 | {diff['file_count']} 个文件，+{diff['additions']} / -{diff['deletions']}（可统计的文本行） |",
        ])
        if coverage:
            lines.append(f"| 审查覆盖 | {coverage_message(coverage, diff['file_count'])} |")
        if diff["skipped_files"] or diff["unreviewed_files"]:
            lines.extend(["", "## 覆盖范围", ""])
            for item in diff["skipped_files"]:
                lines.append(f"- 跳过 `{item['file']}`（{item['reason']}）")
            for file in diff["unreviewed_files"]:
                lines.append(f"- 未审查 `{file}`")

    static_sum = data.get("static_summary")
    if isinstance(static_sum, dict):
        tools = static_sum.get("tools") or []
        ok_tools = [f"{t['tool']}({t.get('issue_count', 0)})" for t in tools if t.get("status") == "ok"]
        imported = [
            f"{t['tool']}（{t['artifact']}，{t['issue_count']} 条，未定位 {t['unmapped_count']} 条）"
            for t in tools if t.get("status") == "imported"
        ]
        skipped = [t["tool"] for t in tools if t.get("status") == "skipped"]
        failed = [t["tool"] for t in tools if t.get("status") == "failed"]
        parts = []
        if ok_tools:
            parts.append("已跑: " + ", ".join(ok_tools))
        if imported:
            parts.append("从产物导入 " + "，".join(imported))
        if skipped:
            parts.append("跳过: " + ", ".join(skipped))
        if failed:
            parts.append("失败: " + ", ".join(failed))
        lines.extend(["", "## 静态检查", "", "；".join(parts) or "无"])

    summary = (data.get("summary") or "").strip()
    if summary:
        lines.extend(["", "## 摘要", "", summary])

    if "reviewed_standards" in data:
        lines.extend(["", "## 采用的项目规范", ""])
        source = f"来源提交 `{diff['base'][:12]}`" if diff else "来源为当前检出版本"
        standards = data["reviewed_standards"]
        if standards:
            lines.append(source)
            lines.append("")
            for standard in standards:
                lines.append(f"- `{standard['file']}` — {standard['applied']}")
        else:
            lines.append("未记录适用的项目规范。")

    if data.get("platform_coverage"):
        lines.extend(["", "## 平台覆盖", ""])
        build_labels = {"not_verified": "未验证", "passed": "通过", "failed": "失败"}
        for row in data["platform_coverage"]:
            build = row["build"]
            source_label = "已审查" if row["source_review"] == "reviewed" else "待确认"
            build_label = build_labels[build["status"]]
            if build.get("required"):
                build_label += "（项目要求）"
            lines.append(f"- **{row['target']}** · 源码审查 {source_label} · 编译验证 {build_label}")
            lines.append(f"  - {row['notes']}")
            if build.get("evidence"):
                lines.append(f"  - 编译依据 `{build['commit'][:12]}` · {build['evidence']}")

    lines.extend(["", "## 问题清单", ""])
    if not findings and coverage.get("status") == "unreviewed":
        lines.append("尚无完成审查的文件，当前没有已校验发现。")
    elif not findings and coverage.get("status") == "partial":
        lines.append("已审查范围内未发现达到置信度阈值的有效问题。")
    elif not findings:
        lines.append("未发现达到置信度阈值的有效问题。")
    else:
        for idx, f in enumerate(findings, start=1):
            badge = SEVERITY_BADGE.get(f.get("severity", "medium"), "MEDIUM")
            rule = f"`{f['rule_id']}`" if f.get("rule_id") else "-"
            lines.extend(
                [
                    f"### {idx}. [{badge}] {f['title']}",
                    "",
                    f"- **类别**: `{f.get('category', 'logic')}` | **置信度**: `{f.get('confidence', 0):.2f}` | **规则**: {rule} | **指纹**: `{f.get('fingerprint', '')}`",
                    f"- **根因**: {f['description']}",
                    f"- **触发路径**: {f['trigger_path']}",
                ]
            )
            if f.get("change_reason"):
                location = "改动位置" if f["diff_scope"] == "changed" else "受影响位置"
                lines.append(f"- **改动归因**（{location}） {f['change_reason']}")
            lines.append("- **证据链**")
            for ev in f.get("evidence") or []:
                sym = f" (`{ev['symbol']}`)" if ev.get("symbol") else ""
                side_label = {"old": "（旧侧）", "new": "（新侧）"}.get(ev.get("side"), "")
                lines.append(f"  - `{ev['file']}:{ev['start_line']}-{ev['end_line']}`{side_label}{sym}")
                snippet = str(ev.get("snippet", ""))
                fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", snippet)), default=0))
                lines.append(f"    {fence}text")
                lines.extend(f"    {line}" for line in snippet.splitlines())
                lines.append(f"    {fence}")
            lines.append(f"- **修复建议**: {f['suggestion']}")
            if f.get("patch_hint"):
                lines.extend(["  ```text", f"  {f['patch_hint']}", "  ```"])
            lines.append("")

    units = data.get("reviewed_units") or []
    if units:
        lines.extend(["## 已审查单元", ""])
        for u in units:
            msum = f" — {u['module_summary']}" if u.get("module_summary") else ""
            lines.append(f"- `{u.get('name', u.get('id', 'unit'))}` ({len(u.get('files') or [])} files){msum}")

    rejected = data.get("rejected") or []
    if rejected:
        lines.extend(["", "## 校验拦截项", ""])
        for r in rejected[:20]:
            title = r.get("title") or "(untitled)"
            lines.append(f"- `{r.get('reason', 'unknown')}` — {title}: {r.get('detail', '')}")
        if len(rejected) > 20:
            lines.append(f"- ... 以及其余 {len(rejected) - 20} 项")

    return "\n".join(lines).rstrip() + "\n"


def sarif_location(ev: dict[str, Any], diff: dict[str, Any]) -> dict[str, Any]:
    side = ev.get("side")
    location: dict[str, Any] = {
        "physicalLocation": {
            "artifactLocation": {
                "uri": quote(ev["file"], safe="/"),
                "uriBaseId": "%BASE%" if side == "old" else "%SRCROOT%",
            },
            "region": {
                "startLine": ev["start_line"],
                "endLine": ev["end_line"],
                "snippet": {"text": ev.get("snippet", "")},
            },
        },
    }
    if side and diff:
        location["properties"] = {"gitSide": side, "gitCommit": diff["base" if side == "old" else "head"]}
    return location


def render_sarif(data: dict[str, Any]) -> str:
    findings = data.get("findings") or []
    diff = data.get("diff") or {}
    fingerprint_counts = Counter(f.get("fingerprint", "") for f in findings)
    rules_map: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for f in findings:
        rule_id = str(f.get("rule_id") or f"review/{f.get('category', 'logic')}")
        if rule_id not in rules_map:
            rules_map[rule_id] = {
                "id": rule_id,
                "shortDescription": {"text": f["title"]},
                "defaultConfiguration": {"level": SARIF_LEVEL.get(f.get("severity", "medium"), "warning")},
            }
        evidence = f.get("evidence") or []
        locations = [sarif_location(evidence[0], diff)]
        related_locations = [
            {
                "id": idx,
                "message": {"text": f"Related evidence in {ev['file']}:{ev['start_line']}-{ev['end_line']}"},
                **sarif_location(ev, diff),
            }
            for idx, ev in enumerate(evidence[1:], start=1)
        ]
        msg_text = (
            f"{f['title']}\n\n"
            f"根因: {f['description']}\n"
            f"触发路径: {f['trigger_path']}\n"
            f"修复建议: {f['suggestion']}"
        )
        fingerprint = f.get("fingerprint", "")
        sarif_fingerprint = fingerprint
        if fingerprint_counts[fingerprint] > 1:
            primary = evidence[0]
            path = quote(primary["file"], safe="/")
            side = primary.get("side", "")
            sarif_fingerprint = f"{fingerprint}:{side}:{path}:{primary['start_line']}:{primary['end_line']}"
        res: dict[str, Any] = {
            "ruleId": rule_id,
            "level": SARIF_LEVEL.get(f.get("severity", "medium"), "warning"),
            "message": {"text": msg_text},
            "locations": locations,
            "partialFingerprints": {"codeReviewFingerprint": sarif_fingerprint},
            "properties": {
                "severity": f.get("severity"),
                "category": f.get("category"),
                "confidence": f.get("confidence"),
                "source": f.get("source"),
            },
        }
        if f.get("diff_scope"):
            res["properties"]["diffScope"] = f["diff_scope"]
            res["properties"]["changeReason"] = f["change_reason"]
        if related_locations:
            res["relatedLocations"] = related_locations
        results.append(res)

    sarif = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "code-review-skill",
                        "version": "0.1.0",
                        "informationUri": "https://github.com/SwartzMss/code-review",
                        "rules": list(rules_map.values()),
                    }
                },
                "results": results,
            }
        ],
    }
    run = sarif["runs"][0]
    if "reviewed_standards" in data:
        run["properties"] = {"reviewedStandards": data["reviewed_standards"]}
    if "platform_coverage" in data:
        run.setdefault("properties", {})["platformCoverage"] = data["platform_coverage"]
    if data.get("static_summary"):
        run.setdefault("properties", {})["staticAnalysis"] = data["static_summary"]
    if diff:
        run.setdefault("properties", {}).update({"verdict": data["verdict"], "diff": diff})
        coverage = diff.get("coverage") or {}
        if coverage.get("status") in INCOMPLETE_COVERAGE:
            run["invocations"] = [{
                "executionSuccessful": True,
                "toolExecutionNotifications": [{
                    "level": "warning",
                    "message": {"text": coverage_message(coverage, diff["file_count"])},
                }],
            }]
    return json.dumps(sarif, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render verified review findings to Markdown or SARIF 2.1.0.")
    parser.add_argument("--input", required=True, help="Path to verified findings JSON")
    parser.add_argument("--format", choices=["markdown", "sarif"], default="markdown")
    parser.add_argument("--out", help="Write output to file instead of stdout")
    args = parser.parse_args(argv)

    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    rendered = render_markdown(data) if args.format == "markdown" else render_sarif(data)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
