#!/usr/bin/env python3
"""Render verified code review findings to Markdown, SARIF 2.1.0, or GitLab MR comments JSON.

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

from review_core.constants import SKILL_VERSION
from review_core.git_io import read_json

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


def fence_for(text: str) -> str:
    return "`" * max(3, 1 + max((len(m) for m in re.findall(r"`+", text)), default=0))


def coverage_message(coverage: dict[str, Any], file_count: int) -> str:
    return (
        f"{COVERAGE_LABEL[coverage['status']]}（已审查 {coverage['reviewed_count']}/{file_count}，"
        f"跳过 {coverage['skipped_count']}，待审查 {coverage['unreviewed_count']}）"
    )


def render_evidence_lines(evidence: list[dict[str, Any]], *, label: str = "证据链", indent: str = "") -> list[str]:
    lines = [f"{indent}- **{label}**"]
    for ev in evidence:
        sym = f" (`{ev['symbol']}`)" if ev.get("symbol") else ""
        side_label = {"old": "（旧侧）", "new": "（新侧）"}.get(ev.get("side"), "")
        lines.append(f"{indent}  - `{ev['file']}:{ev['start_line']}-{ev['end_line']}`{side_label}{sym}")
        snippet = str(ev.get("snippet", ""))
        fence = fence_for(snippet)
        lines.append(f"{indent}    {fence}text")
        lines.extend(f"{indent}    {line}" for line in snippet.splitlines())
        lines.append(f"{indent}    {fence}")
    return lines


def render_finding_item(idx: int, f: dict[str, Any], *, uncertain: bool = False) -> list[str]:
    badge = SEVERITY_BADGE.get(f.get("severity", "medium"), "MEDIUM")
    prefix = "[待确认] " if uncertain else ""
    rule = f"`{f['rule_id']}`" if f.get("rule_id") else "-"
    lines = [
        f"### {idx}. [{badge}] {prefix}{f['title']}",
        "",
        f"- **类别**: `{f.get('category', 'logic')}` | **置信度**: `{f.get('confidence', 0):.2f}` | **规则**: {rule} | **指纹**: `{f.get('fingerprint', '')}`",
        f"- **根因**: {f['description']}",
        f"- **触发路径**: {f['trigger_path']}",
    ]
    if f.get("change_reason"):
        location = "改动位置" if f.get("diff_scope") == "changed" else "受影响位置"
        lines.append(f"- **改动归因**（{location}） {f['change_reason']}")
    if f.get("open_question"):
        lines.append(f"- **待确认焦点**: {f['open_question']}")
    lines.extend(render_evidence_lines(f.get("evidence") or []))
    defense = f.get("defense")
    if isinstance(defense, dict):
        lines.append(f"- **反证 / 防御核查**: {defense['reason']}")
        if defense.get("counter_evidence"):
            lines.extend(render_evidence_lines(defense["counter_evidence"], label="反证依据"))
    lines.append(f"- **修复建议**: {f['suggestion']}")
    if f.get("patch_hint"):
        hint = str(f["patch_hint"])
        fence = fence_for(hint)
        lines.append(f"  {fence}text")
        lines.extend(f"  {line}" for line in hint.splitlines())
        lines.append(f"  {fence}")
    lines.append("")
    return lines


def render_markdown(data: dict[str, Any]) -> str:
    stats = data.get("stats") or {}
    sev = stats.get("by_severity") or {}
    findings = data.get("findings") or []
    uncertain = data.get("uncertain_findings") or []
    dismissed = data.get("dismissed") or []
    scope = ", ".join(f"`{s}`" for s in (data.get("scope") or ["."]))

    filter_parts = [f"驳回 {stats.get('rejected_count', 0)}", f"去重 {stats.get('duplicate_count', 0)}"]
    if stats.get("uncertain_count", 0):
        filter_parts.append(f"待确认 {stats['uncertain_count']}")
    if stats.get("dismissed_count", 0):
        filter_parts.append(f"反证过滤 {stats['dismissed_count']}")

    lines = [
        "# Code Review Report",
        "",
        "| 指标 | 数值 |",
        "| :--- | :--- |",
        f"| 模式 | `{data.get('mode', 'unknown')}` |",
        f"| 范围 | {scope} |",
        f"| 已校验发现 | **{stats.get('verified_count', len(findings))}** (Critical: {sev.get('critical', 0)}, High: {sev.get('high', 0)}, Medium: {sev.get('medium', 0)}, Low: {sev.get('low', 0)}) |",
        f"| 校验过滤 | {' / '.join(filter_parts)} |",
    ]
    adv = stats.get("adversarial")
    if isinstance(adv, dict):
        lines.append(
            f"| 对抗复核 | 确认 {adv.get('confirmed_count', 0)} / 已证伪 {adv.get('dismissed_count', 0)} / 待确认 {adv.get('uncertain_count', 0)} / 驳回反证 {adv.get('rejected_dismissals_count', 0)} |"
        )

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
            lines.extend(render_finding_item(idx, f))

    if uncertain:
        lines.extend(["", "## 待人工确认项", ""])
        for idx, f in enumerate(uncertain, start=1):
            lines.extend(render_finding_item(idx, f, uncertain=True))

    unaddressed_static = data.get("unaddressed_static_in_diff") or []
    if unaddressed_static:
        lines.extend(["", "## 未处理的变更内静态高危告警", ""])
        for item in unaddressed_static:
            lines.append(
                f"- `{item['file']}:{item['line']}-{item['end_line']}` [{item['tool']} / `{item['rule_id']}`] {item['message']}"
            )

    if dismissed:
        lines.extend([
            "",
            "<details>",
            f"<summary>已证伪候选项（{len(dismissed)} 条，已通过反证校验）</summary>",
            "",
        ])
        for idx, item in enumerate(dismissed, start=1):
            defense = item.get("defense") or {}
            ev0 = (item.get("evidence") or [{}])[0]
            loc = f"`{ev0.get('file', '?')}:{ev0.get('start_line', 0)}`"
            lines.append(f"- **{idx}. {item['title']}**（{loc}）")
            lines.append(f"  - 反证结论: {defense.get('reason', '-')}")
            for cev in defense.get("counter_evidence") or []:
                side_label = {"old": "（旧侧）", "new": "（新侧）"}.get(cev.get("side"), "")
                lines.append(f"  - 反证代码: `{cev['file']}:{cev['start_line']}-{cev['end_line']}`{side_label}")
        lines.extend(["</details>"])

    units = data.get("reviewed_units") or []
    if units:
        lines.extend(["", "## 已审查单元", ""])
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
        if f.get("disposition"):
            res["properties"]["disposition"] = f["disposition"]
        if f.get("defense"):
            res["properties"]["defense"] = f["defense"]
        if f.get("diff_scope"):
            res["properties"]["diffScope"] = f["diff_scope"]
            if f.get("change_reason"):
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
                        "version": SKILL_VERSION,
                        "informationUri": "https://github.com/SwartzMss/code-review",
                        "rules": list(rules_map.values()),
                    }
                },
                "results": results,
            }
        ],
    }
    run = sarif["runs"][0]
    props = run.setdefault("properties", {})
    if "reviewed_standards" in data:
        props["reviewedStandards"] = data["reviewed_standards"]
    if "platform_coverage" in data:
        props["platformCoverage"] = data["platform_coverage"]
    if data.get("static_summary"):
        props["staticAnalysis"] = data["static_summary"]
    if data.get("uncertain_findings"):
        props["uncertainFindings"] = data["uncertain_findings"]
    if data.get("dismissed"):
        props["dismissedFindings"] = data["dismissed"]
    if data.get("unaddressed_static_in_diff"):
        props["unaddressedStaticInDiff"] = data["unaddressed_static_in_diff"]
    if (data.get("stats") or {}).get("adversarial"):
        props["adversarialSummary"] = data["stats"]["adversarial"]
    if diff:
        props.update({"verdict": data["verdict"], "diff": diff})
        coverage = diff.get("coverage") or {}
        if coverage.get("status") in INCOMPLETE_COVERAGE:
            run["invocations"] = [{
                "executionSuccessful": True,
                "toolExecutionNotifications": [{
                    "level": "warning",
                    "message": {"text": coverage_message(coverage, diff["file_count"])},
                }],
            }]
    if not props:
        del run["properties"]
    return json.dumps(sarif, ensure_ascii=False, indent=2) + "\n"


def render_gitlab_comments(data: dict[str, Any], *, start_sha: str | None = None) -> str:
    """Render verified findings and uncertain items as GitLab MR discussion JSON payloads."""
    diff = data.get("diff") or {}
    renames = diff.get("renames") or []
    old_by_new = {
        r["new_path"]: r["old_path"]
        for r in renames
        if isinstance(r, dict) and r.get("old_path") and r.get("new_path")
    }
    new_by_old = {
        r["old_path"]: r["new_path"]
        for r in renames
        if isinstance(r, dict) and r.get("old_path") and r.get("new_path")
    }

    def resolve_paths(path: str, side: str) -> tuple[str, str]:
        if side == "old":
            return path, new_by_old.get(path, path)
        return old_by_new.get(path, path), path

    discussions: list[dict[str, Any]] = []
    items = [
        *((f, False) for f in (data.get("findings") or [])),
        *((f, True) for f in (data.get("uncertain_findings") or [])),
    ]
    for f, is_uncertain in items:
        evidence = f.get("evidence") or []
        if not evidence:
            continue
        primary = evidence[0]
        has_diff = bool(diff.get("base") and diff.get("head"))

        anchor: dict[str, Any] | None = None
        anchored_on_related = False
        if has_diff:
            if primary.get("in_diff", True):
                anchor = primary
            else:
                for ev in evidence[1:]:
                    if ev.get("in_diff"):
                        anchor = ev
                        anchored_on_related = True
                        break

        badge = SEVERITY_BADGE.get(f.get("severity", "medium"), "MEDIUM")
        prefix = "[待确认] " if is_uncertain else ""
        body_lines = [
            f"**[{badge}] {prefix}{f['title']}**",
            "",
            f"- **根因**: {f['description']}",
            f"- **触发路径**: {f['trigger_path']}",
        ]
        if anchored_on_related:
            body_lines.append(f"- **受影响位置**: `{primary['file']}:{primary['start_line']}-{primary['end_line']}`")
        if f.get("change_reason"):
            body_lines.append(f"- **改动归因**: {f['change_reason']}")
        if f.get("open_question"):
            body_lines.append(f"- **待确认焦点**: {f['open_question']}")
        body_lines.append(f"- **修复建议**: {f['suggestion']}")
        if f.get("patch_hint"):
            hint = str(f["patch_hint"])
            fence = fence_for(hint)
            body_lines.extend(["", f"{fence}text", hint, fence])

        payload: dict[str, Any] = {
            "body": "\n".join(body_lines),
            "severity": f.get("severity"),
            "disposition": f.get("disposition", "uncertain" if is_uncertain else "confirmed"),
            "fingerprint": f.get("fingerprint"),
        }
        if has_diff and anchor is not None:
            side = anchor.get("side", "new")
            old_path, new_path = resolve_paths(anchor["file"], side)
            position: dict[str, Any] = {
                "position_type": "text",
                "base_sha": diff["base"],
                "start_sha": start_sha or diff.get("target") or diff["base"],
                "head_sha": diff["head"],
                "old_path": old_path,
                "new_path": new_path,
            }
            if side == "old":
                position["old_line"] = anchor["start_line"]
            else:
                position["new_line"] = anchor["start_line"]
            payload["inline"] = True
            payload["position"] = position
            if anchored_on_related:
                payload["affected_file"] = primary["file"]
                payload["affected_line"] = primary["start_line"]
        else:
            if has_diff:
                payload["inline"] = False
            payload["file"] = primary["file"]
            payload["line"] = primary["start_line"]
        discussions.append(payload)

    output = {
        "verdict": data.get("verdict"),
        "summary_note": render_markdown(data),
        "discussions": discussions,
    }
    return json.dumps(output, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render verified review findings to Markdown, SARIF 2.1.0, or GitLab MR comments.")
    parser.add_argument("--input", required=True, help="Path to verified findings JSON")
    parser.add_argument("--format", choices=["markdown", "sarif", "gitlab-comments"], default="markdown")
    parser.add_argument("--start-sha", help="Optional GitLab diff_refs.start_sha override for gitlab-comments format")
    parser.add_argument("--out", help="Write output to file instead of stdout")
    args = parser.parse_args(argv)

    data = read_json(Path(args.input))
    if args.format == "markdown":
        rendered = render_markdown(data)
    elif args.format == "sarif":
        rendered = render_sarif(data)
    else:
        rendered = render_gitlab_comments(data, start_sha=args.start_sha)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
