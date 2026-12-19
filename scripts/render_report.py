#!/usr/bin/env python3
"""Render verified code review findings to Markdown or SARIF 2.1.0.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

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
        f"| 校验过滤 | 驳回 {stats.get('rejected_count', 0)} / 去重 {stats.get('duplicate_count', 0)} / 基线忽略 {stats.get('suppressed_baseline_count', 0)} / 基线已修复 {stats.get('resolved_baseline_count', 0)} |",
    ]

    static_sum = data.get("static_summary")
    if isinstance(static_sum, dict):
        tools = static_sum.get("tools") or []
        ok_tools = [f"{t['tool']}({t.get('issue_count', 0)})" for t in tools if t.get("status") == "ok"]
        skipped = [t["tool"] for t in tools if t.get("status") == "skipped"]
        failed = [t["tool"] for t in tools if t.get("status") == "failed"]
        parts = []
        if ok_tools:
            parts.append("已跑: " + ", ".join(ok_tools))
        if skipped:
            parts.append("跳过: " + ", ".join(skipped))
        if failed:
            parts.append("失败: " + ", ".join(failed))
        lines.append(f"| 静态检查 | {'；'.join(parts) or '无'} |")

    summary = (data.get("summary") or "").strip()
    if summary:
        lines.extend(["", "## 摘要", "", summary])

    lines.extend(["", "## 问题清单", ""])
    if not findings:
        lines.append("未发现达到置信度阈值的有效问题。")
    else:
        for idx, f in enumerate(findings, start=1):
            badge = SEVERITY_BADGE.get(f.get("severity", "medium"), "MEDIUM")
            rule = f"`{f['rule_id']}`" if f.get("rule_id") else "-"
            bl = f" | 基线: `{f['baseline_status']}`" if f.get("baseline_status") else ""
            lines.extend(
                [
                    f"### {idx}. [{badge}] {f['title']}",
                    "",
                    f"- **类别**: `{f.get('category', 'logic')}` | **置信度**: `{f.get('confidence', 0):.2f}` | **规则**: {rule} | **指纹**: `{f.get('fingerprint', '')}`{bl}",
                    f"- **根因**: {f['description']}",
                    f"- **触发路径**: {f['trigger_path']}",
                    "- **证据链**:",
                ]
            )
            for ev in f.get("evidence") or []:
                sym = f" (`{ev['symbol']}`)" if ev.get("symbol") else ""
                lines.append(f"  - `{ev['file']}:{ev['start_line']}-{ev['end_line']}`{sym}")
                lines.append("    ```text")
                for sline in str(ev.get("snippet", "")).splitlines():
                    lines.append(f"    {sline}")
                lines.append("    ```")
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


def render_sarif(data: dict[str, Any]) -> str:
    findings = data.get("findings") or []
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
        primary = evidence[0]
        locations = [
            {
                "physicalLocation": {
                    "artifactLocation": {"uri": primary["file"], "uriBaseId": "%SRCROOT%"},
                    "region": {
                        "startLine": int(primary["start_line"]),
                        "endLine": int(primary["end_line"]),
                        "snippet": {"text": str(primary.get("snippet", ""))},
                    },
                }
            }
        ]
        related_locations = [
            {
                "id": idx,
                "message": {"text": f"Related evidence in {ev['file']}:{ev['start_line']}-{ev['end_line']}"},
                "physicalLocation": {
                    "artifactLocation": {"uri": ev["file"], "uriBaseId": "%SRCROOT%"},
                    "region": {
                        "startLine": int(ev["start_line"]),
                        "endLine": int(ev["end_line"]),
                        "snippet": {"text": str(ev.get("snippet", ""))},
                    },
                },
            }
            for idx, ev in enumerate(evidence[1:], start=1)
        ]
        msg_text = (
            f"{f['title']}\n\n"
            f"根因: {f['description']}\n"
            f"触发路径: {f['trigger_path']}\n"
            f"修复建议: {f['suggestion']}"
        )
        res: dict[str, Any] = {
            "ruleId": rule_id,
            "level": SARIF_LEVEL.get(f.get("severity", "medium"), "warning"),
            "message": {"text": msg_text},
            "locations": locations,
            "partialFingerprints": {"codeReviewFingerprint": f.get("fingerprint", "")},
            "properties": {
                "severity": f.get("severity"),
                "category": f.get("category"),
                "confidence": f.get("confidence"),
                "source": f.get("source"),
            },
        }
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
