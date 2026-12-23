#!/usr/bin/env python3
"""Run allowlisted read-only static analyzers and normalize findings to JSON.

Zero third-party dependencies (Python 3.10+ stdlib only).
Never uses shell=True; unavailable or inapplicable tools are skipped gracefully.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from review_core.git_io import read_json, write_json
from review_core.static_parsers import (
    annotate_diff_overlap,
    find_local_semgrep_config,
    has_ext,
    import_sarif,
    merge_static_results,
    normalize_sarif_path,
    parse_bandit,
    parse_cargo_check,
    parse_cppcheck,
    parse_eslint,
    parse_go_vet,
    parse_mypy,
    parse_ruff,
    parse_semgrep,
    parse_tsc,
    rel_posix,
    run_cmd,
    safe_file_list,
)


CPP_EXTS = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}
JSON_TOOLS = {"ruff", "bandit", "eslint", "semgrep"}


def run_analyzers(
    repo: Path,
    files: list[str],
    timeout: int,
    semgrep_config: str | None = None,
    diff_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scoped_mode = bool(files) or (diff_context is not None)
    effective_files = files or (
        [item["new_path"] for item in diff_context.get("files", []) if item.get("new_path")] if diff_context else []
    )
    target_files = safe_file_list(repo, effective_files)
    py_files = [f for f in target_files if f.endswith((".py", ".pyi"))]
    js_files = [f for f in target_files if Path(f).suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}]
    cpp_files = [f for f in target_files if Path(f).suffix.lower() in CPP_EXTS]

    if scoped_mode and not target_files:
        has_py = has_js = has_cpp = has_go = has_rust = has_tsconfig = False
        resolved_semgrep_cfg = None
    else:
        has_py = has_ext(repo, {".py", ".pyi"}, target_files)
        has_js = has_ext(repo, {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}, target_files)
        has_cpp = has_ext(repo, CPP_EXTS, target_files)
        has_go = (repo / "go.mod").is_file() or has_ext(repo, {".go"}, target_files)
        has_rust = (repo / "Cargo.toml").is_file()
        has_tsconfig = (repo / "tsconfig.json").is_file()
        resolved_semgrep_cfg = semgrep_config or find_local_semgrep_config(repo)

    specs: list[tuple[str, str, bool, list[str], Any]] = [
        (
            "ruff",
            "ruff",
            has_py,
            ["ruff", "check", "--output-format", "json", "--", *(py_files if target_files else ["."])],
            lambda p: parse_ruff(repo, p.stdout),
        ),
        (
            "mypy",
            "mypy",
            has_py,
            ["mypy", "--no-error-summary", "--no-color-output", "--", *(py_files if target_files else ["."])],
            lambda p: parse_mypy(repo, f"{p.stdout}\n{p.stderr}"),
        ),
        (
            "bandit",
            "bandit",
            has_py,
            ["bandit", "-q", "-f", "json", "-r", "--", *(py_files if target_files else ["."])],
            lambda p: parse_bandit(repo, p.stdout),
        ),
        (
            "eslint",
            "eslint",
            has_js and any(
                (repo / cfg).is_file()
                for cfg in (".eslintrc", ".eslintrc.js", ".eslintrc.json", ".eslintrc.yml", "eslint.config.js", "eslint.config.mjs", "eslint.config.ts")
            ),
            ["eslint", "-f", "json", "--", *(js_files if target_files else ["."])],
            lambda p: parse_eslint(repo, p.stdout),
        ),
        (
            "tsc",
            "tsc",
            has_tsconfig,
            ["tsc", "--noEmit", "--pretty", "false"],
            lambda p: parse_tsc(repo, f"{p.stdout}\n{p.stderr}"),
        ),
        (
            "go_vet",
            "go",
            has_go,
            ["go", "vet", "./..."],
            lambda p: parse_go_vet(repo, f"{p.stdout}\n{p.stderr}"),
        ),
        (
            "cargo_check",
            "cargo",
            has_rust,
            ["cargo", "check", "--message-format=json"],
            lambda p: parse_cargo_check(repo, p.stdout),
        ),
        (
            "cppcheck",
            "cppcheck",
            has_cpp,
            ["cppcheck", "--enable=warning,performance,portability", "--template={file}:{line}:1: {severity}: {id}: {message}", "--quiet", "--", *(cpp_files if target_files else ["."])],
            lambda p: parse_cppcheck(repo, f"{p.stdout}\n{p.stderr}"),
        ),
        (
            "semgrep",
            "semgrep",
            resolved_semgrep_cfg is not None,
            ["semgrep", "--config", resolved_semgrep_cfg or "", "--json", "--quiet", "--", *(target_files if target_files else ["."])],
            lambda p: parse_semgrep(repo, p.stdout),
        ),
    ]

    tool_reports: list[dict[str, Any]] = []
    all_issues: list[dict[str, Any]] = []

    for name, binary, applicable, cmd, parser_fn in specs:
        if scoped_mode and not target_files:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "no_matching_files", "issue_count": 0})
            continue
        if not applicable:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "not_applicable", "issue_count": 0})
            continue
        if target_files and name in {"ruff", "mypy", "bandit"} and not py_files:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "no_matching_files", "issue_count": 0})
            continue
        if target_files and name == "eslint" and not js_files:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "no_matching_files", "issue_count": 0})
            continue
        if target_files and name == "cppcheck" and not cpp_files:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "no_matching_files", "issue_count": 0})
            continue
        exe = shutil.which(binary)
        if not exe:
            tool_reports.append({"tool": name, "status": "skipped", "reason": "not_installed", "issue_count": 0})
            continue

        resolved_cmd = [exe, *cmd[1:]]
        try:
            proc = run_cmd(resolved_cmd, cwd=repo, timeout=timeout)
            if name in JSON_TOOLS and proc.returncode != 0 and not proc.stdout.strip() and proc.stderr.strip():
                raise ValueError(proc.stderr.strip().splitlines()[0])
            parsed = parser_fn(proc)
            if target_files:
                allowed = set(target_files)
                parsed = [issue for issue in parsed if issue["file"] in allowed]
            all_issues.extend(parsed)
            tool_reports.append(
                {
                    "tool": name,
                    "status": "ok",
                    "exit_code": proc.returncode,
                    "issue_count": len(parsed),
                }
            )
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError) as exc:
            tool_reports.append(
                {
                    "tool": name,
                    "status": "failed",
                    "reason": f"{type(exc).__name__}: {exc}",
                    "issue_count": 0,
                }
            )

    result = {
        "repo": repo.as_posix(),
        "files_filter": target_files,
        "tools": tool_reports,
        "issues": all_issues,
        "total_issues": len(all_issues),
    }
    return annotate_diff_overlap(result, diff_context)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run allowlisted read-only static analyzers.")
    parser.add_argument("--repo", default=".", help="Path to target repository")
    parser.add_argument("--files", nargs="*", default=[], help="Optional list of changed relative file paths")
    parser.add_argument("--diff-context", type=Path, help="Optional diff_context.py JSON to scope and annotate in-diff issues")
    parser.add_argument("--timeout", type=int, default=60, help="Timeout per tool in seconds")
    parser.add_argument("--semgrep-config", help="Explicit Semgrep config path or registry ID (local-only by default)")
    parser.add_argument("--sarif", action="append", type=Path, default=[],
                        help="Import an existing SARIF report without running analyzers. Repeat for multiple reports.")
    parser.add_argument("--strip-prefix", action="append", default=[],
                        help="CI runner workspace prefix to strip from SARIF file URIs (repeatable)")
    parser.add_argument("--out", help="Write normalized JSON to file instead of stdout")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    try:
        diff_data = read_json(args.diff_context) if args.diff_context else None
        if args.sarif:
            result = import_sarif(
                repo, args.sarif, args.files,
                strip_prefixes=args.strip_prefix, diff_context=diff_data,
            )
        else:
            result = run_analyzers(
                repo, files=args.files, timeout=args.timeout,
                semgrep_config=args.semgrep_config, diff_context=diff_data,
            )
    except (OSError, ValueError, AttributeError, TypeError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.out:
        write_json(Path(args.out), result)
    else:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


__all__ = [
    "annotate_diff_overlap",
    "find_local_semgrep_config",
    "has_ext",
    "import_sarif",
    "main",
    "merge_static_results",
    "normalize_sarif_path",
    "parse_bandit",
    "parse_cargo_check",
    "parse_cppcheck",
    "parse_eslint",
    "parse_go_vet",
    "parse_mypy",
    "parse_ruff",
    "parse_semgrep",
    "parse_tsc",
    "rel_posix",
    "run_analyzers",
    "run_cmd",
    "safe_file_list",
]

if __name__ == "__main__":
    raise SystemExit(main())
