#!/usr/bin/env python3
"""Unified orchestration CLI for code-review (prepare + finalize).

Zero third-party dependencies (Python 3.10+ stdlib only).
Reduces multi-script review workflows into two deterministic commands:
- prepare: build diff/repo-map, native project context, static summary, standards list, brief, and candidate template
- finalize: verify candidates against pinned commits and render Markdown, SARIF, and GitLab discussion payloads
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import diff_context
import project_context
import render_report
import repo_map
import run_static
import verify_findings
from review_core.constants import DIFF_ID_FIELDS, SKILL_VERSION
from review_core.coverage import needs_platform_coverage
from review_core.git_io import discover_base_standards, read_json, write_json
from review_core.static_parsers import merge_static_results

SCRIPT_DIR = Path(__file__).resolve().parent
DIFF_CONTEXT_SCRIPT = (SCRIPT_DIR / "diff_context.py").as_posix()
REVIEW_CLI_SCRIPT = Path(__file__).resolve().as_posix()

FORMAT_TARGETS = {
    "markdown": ("report.md", render_report.render_markdown),
    "sarif": ("report.sarif", render_report.render_sarif),
    "gitlab-comments": ("gitlab-comments.json", render_report.render_gitlab_comments),
}


def _unlink_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def build_diff_template(
    diff: dict[str, Any],
    proj: dict[str, Any] | None,
) -> dict[str, Any]:
    reviewable = [
        item["new_path"] or item["old_path"]
        for item in diff["files"]
        if not item["skipped"]
    ]
    template: dict[str, Any] = {
        "mode": "diff",
        "diff": {field: diff[field] for field in DIFF_ID_FIELDS},
        "reviewed_files": reviewable,
        "reviewed_standards": [],
        "summary": "",
        "findings": [],
    }
    if needs_platform_coverage(diff):
        hints: set[str] = set()
        if isinstance(proj, dict):
            for side in ("old", "new"):
                hints.update((proj.get(side) or {}).get("platform_hints", {}).keys())
        hint_note = f"检测到平台线索: {', '.join(sorted(hints))}；请结合构建配置替换为实际受影响目标。" if hints else "变更涉及原生代码或构建配置，请填写实际受影响目标。"
        template["platform_coverage"] = [
            {
                "target": "未确定",
                "source_review": "pending",
                "notes": hint_note,
                "build": {"status": "not_verified"},
            }
        ]
    return template


def render_diff_brief(
    diff: dict[str, Any],
    standards: list[str],
    proj: dict[str, Any] | None,
    static_data: dict[str, Any] | None,
    out_dir: Path,
) -> str:
    triage = diff.get("triage") or {}
    lines = [
        "# Review Brief (diff)",
        "",
        f"- **提交范围**: `{diff['base'][:12]}` → `{diff['head'][:12]}`",
        f"- **diff_id**: `{diff['diff_id']}`",
        f"- **变更统计**: {len(diff['files'])} 个文件，+{diff['additions']} / -{diff['deletions']}",
        f"- **风险等级**: `{triage.get('risk_level', 'low')}` | **建议红蓝对抗**: `{triage.get('adversarial_recommended', False)}`",
    ]
    triggers = triage.get("adversarial_triggers") or []
    if triggers:
        lines.append(f"- **对抗触发信号**: {', '.join(f'`{t}`' for t in triggers)}")
    rules = triage.get("recommended_rules") or []
    if rules:
        lines.append(f"- **建议规则**: {', '.join(f'`{r}`' for r in rules)}")

    order = triage.get("review_order") or []
    if order:
        lines.extend(["", "## 建议审查顺序", ""])
        by_path = {(f["new_path"] or f["old_path"]): f for f in diff["files"]}
        for path in order:
            item = by_path.get(path, {})
            sigs = ", ".join(item.get("risk_signals") or []) or "-"
            lines.append(
                f"- `{path}` (status=`{item.get('status')}`, +{item.get('additions', 0)}/-{item.get('deletions', 0)}, score={item.get('risk_score', 0)}, signals={sigs})"
            )

    skipped = [f for f in diff["files"] if f.get("skipped")]
    if skipped:
        lines.extend(["", "## 跳过或超大文件", ""])
        for item in skipped:
            path = item["new_path"] or item["old_path"]
            lines.append(f"- `{path}` ({item['skipped']})")
            if item["skipped"] == "patch_too_large":
                old_arg = f' --old-path "{item["old_path"]}"' if item.get("old_path") and item["old_path"] != path else ""
                lines.append(
                    f"  - 分片读取命令: `python \"{DIFF_CONTEXT_SCRIPT}\" --repo <REPO> --base {diff['base']} --head {diff['head']} --exact-base --extract-patch \"{path}\"{old_arg} --offset 0 --max-bytes 65536`"
                )

    lines.extend(["", "## 基准提交中的候选项目规范", ""])
    if standards:
        for st in standards:
            lines.append(f"- `{st}`（读取参考: `git show {diff['base'][:12]}:{st}`）")
    else:
        lines.append("- 未自动发现常见项目规范文件。")

    if isinstance(proj, dict):
        lines.extend(["", "## 原生与构建上下文", ""])
        for side_label, side_key in (("旧侧 base", "old"), ("新侧 head", "new")):
            side = proj.get(side_key) or {}
            hints = side.get("platform_hints") or {}
            if hints:
                hint_desc = "; ".join(f"{k}: {', '.join(v[:5])}" for k, v in sorted(hints.items()))
                lines.append(f"- **{side_label} 平台线索**: {hint_desc}")
            trans = side.get("transitive_include_candidates") or {}
            if trans:
                for hdr, row in sorted(trans.items()):
                    lines.append(f"- **{side_label} 传递包含 `{hdr}`**: {row['count']} 个文件（如 {', '.join(row['files'][:5])}）")
            dbs = side.get("compilation_variants") or {}
            if dbs:
                lines.append(f"- **{side_label} 编译变体**: {', '.join(f'{k}({len(v)})' for k, v in dbs.items())}")

    if isinstance(static_data, dict):
        high_in_diff = [
            i for i in (static_data.get("issues") or [])
            if i.get("in_diff") and str(i.get("severity") or "").lower() in {"critical", "high", "error"}
        ]
        lines.extend([
            "",
            "## 静态分析摘要",
            "",
            f"- 总告警 {static_data.get('total_issues', 0)} 条，变更行内 {static_data.get('in_diff_count', 0)} 条（高危 {len(high_in_diff)} 条）。",
        ])
        for issue in high_in_diff[:10]:
            lines.append(f"- `{issue['file']}:{issue['line']}` [{issue['tool']} / `{issue.get('rule_id', '-')}`] {issue['message']}")

    lines.extend([
        "",
        "## 下一步",
        "",
        f"1. 基于 `{out_dir.as_posix()}/candidates.template.json` 审查并写入 `{out_dir.as_posix()}/candidates.json`。",
        f"2. 运行 `python \"{REVIEW_CLI_SCRIPT}\" finalize --repo <REPO> --dir \"{out_dir.as_posix()}\"` 生成全部校验报告。",
    ])
    return "\n".join(lines) + "\n"


def render_full_brief(
    rmap: dict[str, Any],
    standards: list[str],
    static_data: dict[str, Any] | None,
    out_dir: Path,
) -> str:
    stats = rmap["stats"]
    lines = [
        "# Review Brief (full)",
        "",
        f"- **范围**: {', '.join(f'`{s}`' for s in rmap['scopes'])}",
        f"- **文件**: {stats['total_files']} 总计 / {stats['scoped_code_files']} 范围内源码文件",
        f"- **审查单元**: {len(rmap['review_units'])} 个 | **依赖环**: {stats['dependency_cycles_count']} 个",
    ]
    if standards:
        lines.extend(["", "## 候选项目规范", ""])
        for st in standards:
            lines.append(f"- `{st}`")
    if isinstance(static_data, dict):
        lines.extend(["", "## 静态分析摘要", "", f"- 总告警 {static_data.get('total_issues', 0)} 条"])
    lines.extend([
        "",
        "## 下一步",
        "",
        f"1. 结合 `{out_dir.as_posix()}/repo-map.md` 与 `{out_dir.as_posix()}/candidates.template.json` 审查并写入 `{out_dir.as_posix()}/candidates.json`。",
        f"2. 运行 `python \"{REVIEW_CLI_SCRIPT}\" finalize --repo <REPO> --dir \"{out_dir.as_posix()}\"` 生成校验报告。",
    ])
    return "\n".join(lines) + "\n"


def prepare_review(
    repo: Path,
    out_dir: Path,
    *,
    mode: str = "diff",
    base: str | None = None,
    head: str = "HEAD",
    exact_base: bool = False,
    scopes: list[str] | None = None,
    max_files: int = 3000,
    max_file_bytes: int = 512_000,
    limit: int = 30,
    include_depth: int = 3,
    compile_commands: list[Path] | None = None,
    sarif_reports: list[Path] | None = None,
    strip_prefixes: list[str] | None = None,
    run_static_analyzers: bool = False,
    semgrep_config: str | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, str] = {}

    if mode == "diff":
        if not base:
            raise ValueError("--base is required in diff mode")
        diff = diff_context.build_context(repo, base, head, exact_base=exact_base)
        diff_path = out_dir / "diff.json"
        write_json(diff_path, diff)
        artifacts["diff"] = diff_path.as_posix()
        _unlink_if_exists(out_dir / "repo-map.json")
        _unlink_if_exists(out_dir / "repo-map.md")

        changed_paths = [
            p
            for item in diff["files"]
            for p in (item["old_path"], item["new_path"])
            if p
        ]
        standards = discover_base_standards(repo, diff["base"], changed_paths)

        proj = None
        proj_path = out_dir / "project-context.json"
        if needs_platform_coverage(diff) or compile_commands:
            proj = project_context.collect_project_context(
                repo, diff, limit=limit, include_depth=include_depth,
                external_compile_commands=compile_commands,
            )
            write_json(proj_path, proj)
            artifacts["project_context"] = proj_path.as_posix()
        else:
            _unlink_if_exists(proj_path)

        static_parts: list[dict[str, Any]] = []
        if sarif_reports:
            static_parts.append(run_static.import_sarif(
                repo, sarif_reports, [], strip_prefixes=strip_prefixes, diff_context=diff,
            ))
        if run_static_analyzers:
            static_parts.append(run_static.run_analyzers(
                repo, files=[], timeout=timeout, semgrep_config=semgrep_config, diff_context=diff,
            ))
        static_data = None
        static_path = out_dir / "static.json"
        if len(static_parts) == 1:
            static_data = static_parts[0]
        elif len(static_parts) > 1:
            static_data = merge_static_results(repo, static_parts, diff_context=diff)
        if static_data is not None:
            write_json(static_path, static_data)
            artifacts["static"] = static_path.as_posix()
        else:
            _unlink_if_exists(static_path)

        template = build_diff_template(diff, proj)
        template_path = out_dir / "candidates.template.json"
        write_json(template_path, template)
        artifacts["candidates_template"] = template_path.as_posix()

        brief_path = out_dir / "review-brief.md"
        brief_path.write_text(render_diff_brief(diff, standards, proj, static_data, out_dir), encoding="utf-8")
        artifacts["brief"] = brief_path.as_posix()

        high_static_in_diff = sum(
            1
            for issue in ((static_data or {}).get("issues") or [])
            if issue.get("in_diff") and str(issue.get("severity") or "").lower() in {"critical", "high", "error"}
        )
        return {
            "version": SKILL_VERSION,
            "mode": "diff",
            "out_dir": out_dir.as_posix(),
            "diff": {field: diff[field] for field in DIFF_ID_FIELDS},
            "triage": diff["triage"],
            "standards_candidates": standards,
            "native_detected": needs_platform_coverage(diff),
            "static_high_in_diff": high_static_in_diff,
            "artifacts": artifacts,
        }

    # full mode
    _unlink_if_exists(out_dir / "diff.json")
    _unlink_if_exists(out_dir / "project-context.json")
    rmap = repo_map.analyze_repo(repo, scopes=scopes or [], max_files=max_files, max_file_bytes=max_file_bytes)
    rmap_json = out_dir / "repo-map.json"
    rmap_md = out_dir / "repo-map.md"
    write_json(rmap_json, rmap)
    rmap_md.write_text(repo_map.to_markdown(rmap), encoding="utf-8")
    artifacts["repo_map_json"] = rmap_json.as_posix()
    artifacts["repo_map_md"] = rmap_md.as_posix()

    standards = discover_base_standards(repo, None, scopes or [])
    static_parts_full: list[dict[str, Any]] = []
    if sarif_reports:
        static_parts_full.append(run_static.import_sarif(repo, sarif_reports, [], strip_prefixes=strip_prefixes))
    if run_static_analyzers:
        static_parts_full.append(run_static.run_analyzers(repo, files=[], timeout=timeout, semgrep_config=semgrep_config))
    static_data = None
    static_path = out_dir / "static.json"
    if len(static_parts_full) == 1:
        static_data = static_parts_full[0]
    elif len(static_parts_full) > 1:
        static_data = merge_static_results(repo, static_parts_full)
    if static_data is not None:
        write_json(static_path, static_data)
        artifacts["static"] = static_path.as_posix()
    else:
        _unlink_if_exists(static_path)

    template = {
        "mode": "full",
        "scope": scopes or ["."],
        "reviewed_units": [
            {"id": u["id"], "name": u["name"], "files": u["files"], "module_summary": ""}
            for u in rmap["review_units"]
        ],
        "reviewed_standards": [],
        "summary": "",
        "findings": [],
    }
    template_path = out_dir / "candidates.template.json"
    write_json(template_path, template)
    artifacts["candidates_template"] = template_path.as_posix()

    brief_path = out_dir / "review-brief.md"
    brief_path.write_text(render_full_brief(rmap, standards, static_data, out_dir), encoding="utf-8")
    artifacts["brief"] = brief_path.as_posix()

    return {
        "version": SKILL_VERSION,
        "mode": "full",
        "out_dir": out_dir.as_posix(),
        "stats": rmap["stats"],
        "standards_candidates": standards,
        "artifacts": artifacts,
    }


def finalize_review(
    repo: Path,
    out_dir: Path,
    *,
    candidates_path: Path | None = None,
    diff_context_path: Path | None = None,
    static_path: Path | None = None,
    min_confidence: float = 0.6,
    formats: list[str] | None = None,
    start_sha: str | None = None,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    input_path = candidates_path or (out_dir / "candidates.json")
    payload = read_json(input_path)

    explicit_mode = payload.get("mode") if isinstance(payload, dict) else None
    resolved_diff_path = diff_context_path
    if resolved_diff_path is None and explicit_mode != "full":
        auto_diff = out_dir / "diff.json"
        if auto_diff.is_file():
            resolved_diff_path = auto_diff

    context = verify_findings.verify_pinned_diff(repo, read_json(resolved_diff_path)) if resolved_diff_path else None

    resolved_static_path = static_path
    if resolved_static_path is None:
        auto_static = out_dir / "static.json"
        if auto_static.is_file():
            resolved_static_path = auto_static
    static_data = read_json(resolved_static_path) if resolved_static_path else None

    verified = verify_findings.verify_payload(
        repo, payload, min_confidence=min_confidence, static_data=static_data, diff_context=context,
    )
    verified_path = out_dir / "verified.json"
    write_json(verified_path, verified)
    artifacts: dict[str, str] = {"verified": verified_path.as_posix()}

    selected_formats = formats or ["markdown", "sarif", "gitlab-comments"]
    for fmt in selected_formats:
        if fmt not in FORMAT_TARGETS:
            raise ValueError(f"Unsupported report format: {fmt}")
        filename, renderer = FORMAT_TARGETS[fmt]
        target = out_dir / filename
        rendered = (
            render_report.render_gitlab_comments(verified, start_sha=start_sha)
            if fmt == "gitlab-comments"
            else renderer(verified)
        )
        target.write_text(rendered, encoding="utf-8")
        artifacts[fmt] = target.as_posix()

    summary: dict[str, Any] = {
        "version": SKILL_VERSION,
        "mode": verified["mode"],
        "stats": verified["stats"],
        "unaddressed_static_count": len(verified.get("unaddressed_static_in_diff") or []),
        "artifacts": artifacts,
    }
    if "verdict" in verified:
        summary["verdict"] = verified["verdict"]
        summary["coverage"] = verified["diff"]["coverage"]
    if verified["rejected"]:
        summary["rejected_preview"] = verified["rejected"][:10]
    return summary


def parse_formats(raw: str) -> list[str]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        raise argparse.ArgumentTypeError("formats must not be empty")
    for item in items:
        if item not in FORMAT_TARGETS:
            raise argparse.ArgumentTypeError(f"unsupported format: {item}")
    return list(dict.fromkeys(items))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_prep = subparsers.add_parser("prepare", help="Collect diff/repo-map, native context, standards, and static hints.")
    p_prep.add_argument("--repo", default=".", help="Target repository path")
    p_prep.add_argument("--mode", choices=["diff", "full"], default="diff")
    p_prep.add_argument("--base", help="MR target ref or comparison base (required for diff mode)")
    p_prep.add_argument("--head", default="HEAD", help="MR source ref or commit")
    p_prep.add_argument("--exact-base", action="store_true", help="Use --base directly instead of merge base")
    p_prep.add_argument("--scope", action="append", default=[], help="Restrict full-mode map to relative path(s)")
    p_prep.add_argument("--max-files", type=int, default=3000)
    p_prep.add_argument("--max-file-bytes", type=int, default=512_000)
    p_prep.add_argument("--limit", type=int, default=30, help="Inventory limit for project_context")
    p_prep.add_argument("--include-depth", type=int, default=3, help="Transitive header include depth")
    p_prep.add_argument("--compile-commands", action="append", type=Path, default=[])
    p_prep.add_argument("--sarif", action="append", type=Path, default=[])
    p_prep.add_argument("--strip-prefix", action="append", default=[])
    p_prep.add_argument("--run-static", action="store_true", help="Run installed local read-only static analyzers")
    p_prep.add_argument("--semgrep-config", help="Explicit local Semgrep config path")
    p_prep.add_argument("--timeout", type=int, default=60)
    p_prep.add_argument("--out-dir", type=Path, default=Path(".review"))

    p_fin = subparsers.add_parser("finalize", help="Verify candidates and render Markdown, SARIF, and GitLab comments.")
    p_fin.add_argument("--repo", default=".", help="Target repository path")
    p_fin.add_argument("--dir", dest="out_dir", type=Path, default=Path(".review"), help="Review workspace directory")
    p_fin.add_argument("--input", type=Path, help="Candidates JSON path (default: <dir>/candidates.json)")
    p_fin.add_argument("--diff-context", type=Path, help="Diff context JSON (default: auto-detect <dir>/diff.json)")
    p_fin.add_argument("--static", type=Path, help="Static JSON (default: auto-detect <dir>/static.json)")
    p_fin.add_argument("--min-confidence", type=float, default=0.6)
    p_fin.add_argument("--start-sha", help="Optional GitLab diff_refs.start_sha override for gitlab-comments.json")
    p_fin.add_argument("--formats", type=parse_formats, default=["markdown", "sarif", "gitlab-comments"],
                       help="Comma-separated output formats (default: markdown,sarif,gitlab-comments)")

    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    try:
        if args.command == "prepare":
            if args.limit < 1 or args.include_depth < 1:
                parser.error("--limit and --include-depth must be positive")
            result = prepare_review(
                repo,
                args.out_dir,
                mode=args.mode,
                base=args.base,
                head=args.head,
                exact_base=args.exact_base,
                scopes=args.scope,
                max_files=args.max_files,
                max_file_bytes=args.max_file_bytes,
                limit=args.limit,
                include_depth=args.include_depth,
                compile_commands=args.compile_commands,
                sarif_reports=args.sarif,
                strip_prefixes=args.strip_prefix,
                run_static_analyzers=args.run_static,
                semgrep_config=args.semgrep_config,
                timeout=args.timeout,
            )
        else:
            if not 0 <= args.min_confidence <= 1:
                parser.error("--min-confidence must be between 0 and 1")
            result = finalize_review(
                repo,
                args.out_dir,
                candidates_path=args.input,
                diff_context_path=args.diff_context,
                static_path=args.static,
                min_confidence=args.min_confidence,
                formats=args.formats,
                start_sha=args.start_sha,
            )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
