#!/usr/bin/env python3
"""Run allowlisted read-only static analyzers and normalize findings to JSON.

Zero third-party dependencies (Python 3.10+ stdlib only).
Never uses shell=True; unavailable or inapplicable tools are skipped gracefully.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

TSC_RE = re.compile(r"^(.+?)\((\d+),(\d+)\):\s+(error|warning)\s+(TS\d+):\s+(.+)$")
GO_VET_RE = re.compile(r"^(.+?\.go):(\d+)(?::\d+)?:\s+(.+)$")
MYPY_RE = re.compile(r"^(.+?):(\d+)(?::(\d+))?:\s+(error|warning|note):\s+(.+?)(?:\s+\[([^\]]+)\])?$")
CPPCHECK_RE = re.compile(r"^(.+?):(\d+):(\d+):\s+(error|warning|style|performance|portability|information):\s+([^:]+):\s+(.+)$")

ALLOWED_URI_BASES = {None, "", "%SRCROOT%", "SRCROOT", "PROJECT_DIR", "$CI_PROJECT_DIR", "REPO_ROOT", "GITHUB_WORKSPACE"}
SARIF_LEVEL_MAP = {"error": "high", "warning": "medium", "note": "low", "none": "low"}


def rel_posix(repo: Path, raw_path: str) -> str:
    p = Path(raw_path)
    try:
        full = p.resolve() if p.is_absolute() else (repo / p).resolve()
        if full.is_relative_to(repo):
            return full.relative_to(repo).as_posix()
    except OSError:
        pass
    return raw_path.replace("\\", "/")


def safe_file_list(repo: Path, files: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in files:
        if raw.startswith("-"):
            continue
        full = (repo / raw).resolve()
        if full.is_file() and full.is_relative_to(repo):
            cleaned.append(full.relative_to(repo).as_posix())
    return cleaned


def has_ext(repo: Path, exts: set[str], files: list[str]) -> bool:
    if files:
        return any(Path(f).suffix.lower() in exts for f in files)
    for _root, dirs, filenames in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv", "venv", "dist", "build", "target", ".review"}]
        for fn in filenames:
            if Path(fn).suffix.lower() in exts:
                return True
    return False


def run_cmd(cmd: list[str], cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def parse_ruff(repo: Path, stdout: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    data = json.loads(stdout or "[]")
    for item in data:
        loc = item.get("location") or {}
        end_loc = item.get("end_location") or loc
        issues.append(
            {
                "tool": "ruff",
                "file": rel_posix(repo, item.get("filename", "")),
                "line": int(loc.get("row") or 1),
                "end_line": int(end_loc.get("row") or loc.get("row") or 1),
                "severity": "medium",
                "rule_id": item.get("code") or "ruff",
                "message": item.get("message") or "",
            }
        )
    return issues


def parse_mypy(repo: Path, output: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for line in output.splitlines():
        m = MYPY_RE.match(line.strip())
        if not m:
            continue
        file_p, row, _col, level, msg, code = m.groups()
        if level == "note":
            continue
        issues.append(
            {
                "tool": "mypy",
                "file": rel_posix(repo, file_p),
                "line": int(row),
                "end_line": int(row),
                "severity": "high" if level == "error" else "medium",
                "rule_id": code or "mypy",
                "message": msg,
            }
        )
    return issues


def parse_bandit(repo: Path, stdout: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    data = json.loads(stdout or "{}")
    sev_map = {"HIGH": "high", "MEDIUM": "medium", "LOW": "low"}
    for item in data.get("results", []):
        line_range = item.get("line_range") or [item.get("line_number") or 1]
        issues.append(
            {
                "tool": "bandit",
                "file": rel_posix(repo, item.get("filename", "")),
                "line": int(min(line_range)),
                "end_line": int(max(line_range)),
                "severity": sev_map.get(str(item.get("issue_severity", "")).upper(), "medium"),
                "rule_id": item.get("test_id") or "bandit",
                "message": item.get("issue_text") or "",
            }
        )
    return issues


def parse_semgrep(repo: Path, stdout: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    data = json.loads(stdout or "{}")
    sev_map = {"ERROR": "high", "WARNING": "medium", "INFO": "low"}
    for item in data.get("results", []):
        extra = item.get("extra") or {}
        start = item.get("start") or {}
        end = item.get("end") or start
        issues.append(
            {
                "tool": "semgrep",
                "file": rel_posix(repo, item.get("path", "")),
                "line": int(start.get("line") or 1),
                "end_line": int(end.get("line") or start.get("line") or 1),
                "severity": sev_map.get(str(extra.get("severity", "")).upper(), "medium"),
                "rule_id": item.get("check_id") or "semgrep",
                "message": extra.get("message") or "",
            }
        )
    return issues


def parse_eslint(repo: Path, stdout: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    data = json.loads(stdout or "[]")
    for entry in data:
        fpath = rel_posix(repo, entry.get("filePath", ""))
        for msg in entry.get("messages", []):
            sev = "high" if msg.get("severity") == 2 else "low"
            line = int(msg.get("line") or 1)
            issues.append(
                {
                    "tool": "eslint",
                    "file": fpath,
                    "line": line,
                    "end_line": int(msg.get("endLine") or line),
                    "severity": sev,
                    "rule_id": msg.get("ruleId") or "eslint",
                    "message": msg.get("message") or "",
                }
            )
    return issues


def parse_tsc(repo: Path, output: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for line in output.splitlines():
        m = TSC_RE.match(line.strip())
        if not m:
            continue
        fpath, row, _col, level, code, msg = m.groups()
        issues.append(
            {
                "tool": "tsc",
                "file": rel_posix(repo, fpath),
                "line": int(row),
                "end_line": int(row),
                "severity": "high" if level == "error" else "medium",
                "rule_id": code,
                "message": msg,
            }
        )
    return issues


def parse_go_vet(repo: Path, output: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for line in output.splitlines():
        m = GO_VET_RE.match(line.strip())
        if not m:
            continue
        fpath, row, msg = m.groups()
        issues.append(
            {
                "tool": "go_vet",
                "file": rel_posix(repo, fpath),
                "line": int(row),
                "end_line": int(row),
                "severity": "medium",
                "rule_id": "go-vet",
                "message": msg,
            }
        )
    return issues


def parse_cargo_check(repo: Path, stdout: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("reason") != "compiler-message":
            continue
        msg = obj.get("message") or {}
        level = msg.get("level", "")
        if level not in {"error", "warning"}:
            continue
        spans = [s for s in msg.get("spans", []) if s.get("is_primary")]
        if not spans:
            continue
        sp = spans[0]
        code_obj = msg.get("code") or {}
        issues.append(
            {
                "tool": "cargo_check",
                "file": rel_posix(repo, sp.get("file_name", "")),
                "line": int(sp.get("line_start") or 1),
                "end_line": int(sp.get("line_end") or sp.get("line_start") or 1),
                "severity": "high" if level == "error" else "medium",
                "rule_id": code_obj.get("code") or "rustc",
                "message": msg.get("message") or "",
            }
        )
    return issues


def parse_cppcheck(repo: Path, output: str) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    sev_map = {"error": "high", "warning": "medium", "performance": "medium", "portability": "medium", "style": "low", "information": "low"}
    for line in output.splitlines():
        m = CPPCHECK_RE.match(line.strip())
        if not m:
            continue
        fpath, row, _col, level, code, msg = m.groups()
        issues.append(
            {
                "tool": "cppcheck",
                "file": rel_posix(repo, fpath),
                "line": int(row),
                "end_line": int(row),
                "severity": sev_map.get(level, "medium"),
                "rule_id": code or "cppcheck",
                "message": msg,
            }
        )
    return issues


def find_local_semgrep_config(repo: Path) -> str | None:
    for candidate in (".semgrep.yml", ".semgrep.yaml", "semgrep.yml", "semgrep.yaml", ".semgrep"):
        if (repo / candidate).exists():
            return candidate
    return None


def annotate_diff_overlap(result: dict[str, Any], diff_context: dict[str, Any] | None) -> dict[str, Any]:
    if not diff_context:
        return result
    by_new_path = {
        item["new_path"]: item
        for item in diff_context.get("files", [])
        if item.get("new_path")
    }
    in_diff_count = 0
    for issue in result["issues"]:
        entry = by_new_path.get(issue["file"])
        if entry is None:
            issue["in_diff"] = False
            continue
        line = int(issue.get("line") or 1)
        end_line = int(issue.get("end_line") or line)
        ranges = entry.get("new_ranges") or []
        overlaps = any(line <= end and start <= end_line for start, end in ranges)
        issue["in_diff"] = overlaps
        if overlaps:
            in_diff_count += 1
    result["diff_id"] = diff_context.get("diff_id")
    result["in_diff_count"] = in_diff_count
    return result


def run_analyzers(
    repo: Path,
    files: list[str],
    timeout: int,
    semgrep_config: str | None = None,
    diff_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    effective_files = files or ([item["new_path"] for item in diff_context.get("files", []) if item.get("new_path")] if diff_context else [])
    target_files = safe_file_list(repo, effective_files)
    py_files = [f for f in target_files if f.endswith((".py", ".pyi"))]
    js_files = [f for f in target_files if Path(f).suffix.lower() in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}]
    cpp_files = [f for f in target_files if Path(f).suffix.lower() in {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}]

    has_py = has_ext(repo, {".py", ".pyi"}, target_files)
    has_js = has_ext(repo, {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}, target_files)
    has_cpp = has_ext(repo, {".c", ".cc", ".cpp", ".cxx"}, target_files)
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
            has_js and (
                any((repo / cfg).is_file() for cfg in (".eslintrc", ".eslintrc.js", ".eslintrc.json", ".eslintrc.yml", "eslint.config.js", "eslint.config.mjs", "eslint.config.ts"))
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


def normalize_sarif_path(repo: Path, uri: str, uri_base_id: str | None, strip_prefixes: list[str]) -> str | None:
    if not uri:
        return None
    parsed = urlsplit(uri)
    if parsed.scheme and parsed.scheme != "file":
        return None
    raw_file = unquote(parsed.path)
    if parsed.scheme == "file" and parsed.netloc:
        raw_file = f"//{parsed.netloc}{raw_file}"
    # On Windows file:///C:/... produces /C:/...
    if re.match(r"^/[A-Za-z]:/", raw_file):
        raw_file = raw_file[1:]
    norm = raw_file.replace("\\", "/")

    stripped = False
    prefixes = [p.replace("\\", "/").rstrip("/") for p in strip_prefixes if p]
    repo_posix = repo.as_posix().rstrip("/")
    if repo_posix and repo_posix not in prefixes:
        prefixes.append(repo_posix)
    for prefix in sorted(prefixes, key=len, reverse=True):
        if norm == prefix:
            return None
        if norm.startswith(prefix + "/"):
            norm = norm[len(prefix) + 1 :]
            stripped = True
            break

    if parsed.scheme == "file" and not stripped:
        return None
    if not stripped and uri_base_id not in ALLOWED_URI_BASES:
        return None

    path = posixpath.normpath(norm).lstrip("./")
    if path in {"", ".", ".."} or path.startswith(("/", "../")) or ":" in path:
        return None
    return path


def import_sarif(
    repo: Path,
    reports: list[Path],
    files: list[str],
    *,
    strip_prefixes: list[str] | None = None,
    diff_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read existing CI analysis artifacts without launching analyzers."""
    tools = []
    issues = []
    effective_files = files or ([item["new_path"] for item in diff_context.get("files", []) if item.get("new_path")] if diff_context else [])
    paths = set(effective_files)
    prefixes = strip_prefixes or []
    for report in reports:
        data = json.loads(report.read_text(encoding="utf-8-sig"))
        if data.get("version") != "2.1.0" or not isinstance(data.get("runs"), list):
            raise ValueError(f"{report.name}: expected a SARIF 2.1.0 report")
        for run in data["runs"]:
            tool = run["tool"]["driver"]["name"]
            before = len(issues)
            unmapped = 0
            for result in run.get("results", []):
                locations = result.get("locations", [])
                location = locations[0].get("physicalLocation", {}) if locations else {}
                artifact = location.get("artifactLocation", {})
                uri = artifact.get("uri", "")
                path = normalize_sarif_path(repo, uri, artifact.get("uriBaseId"), prefixes)
                region = location.get("region", {})
                line = region.get("startLine", 0)
                end_line = region.get("endLine", line)
                if path is None or not isinstance(line, int) or line < 1:
                    unmapped += 1
                    continue
                if paths and path not in paths:
                    continue
                if not isinstance(end_line, int) or end_line < line:
                    end_line = line
                message = result.get("message", {})
                level = str(result.get("level") or "warning").lower()
                rule_id = result.get("ruleId") or tool
                issues.append({
                    "tool": tool,
                    "file": path,
                    "line": line,
                    "end_line": end_line,
                    "rule_id": rule_id,
                    "severity": SARIF_LEVEL_MAP.get(level, "medium"),
                    "message": message.get("text") or message.get("markdown", ""),
                })
            tools.append({
                "tool": tool,
                "status": "imported",
                "artifact": report.name,
                "issue_count": len(issues) - before,
                "unmapped_count": unmapped,
            })
    result = {
        "repo": repo.as_posix(),
        "files_filter": sorted(paths),
        "tools": tools,
        "issues": issues,
        "total_issues": len(issues),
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
        diff_data = json.loads(args.diff_context.read_text(encoding="utf-8-sig")) if args.diff_context else None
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
    payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
