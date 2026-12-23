"""Static analyzer output parsers, SARIF 2.1.0 importer, and diff overlap annotation."""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .constants import IGNORE_DIRS

TSC_RE = re.compile(r"^(.+?)\((\d+),(\d+)\):\s+(error|warning)\s+(TS\d+):\s+(.+)$")
GO_VET_RE = re.compile(r"^(.+?\.go):(\d+)(?::\d+)?:\s+(.+)$")
MYPY_RE = re.compile(r"^(.+?):(\d+)(?::(\d+))?:\s+(error|warning|note):\s+(.+?)(?:\s+\[([^\]]+)\])?$")
CPPCHECK_RE = re.compile(r"^(.+?):(\d+):(\d+):\s+(error|warning|style|performance|portability|information):\s+([^:]+):\s+(.+)$")

ALLOWED_URI_BASES = {None, "", "%SRCROOT%", "SRCROOT", "PROJECT_DIR", "$CI_PROJECT_DIR", "REPO_ROOT", "GITHUB_WORKSPACE"}
SARIF_LEVEL_MAP = {"error": "high", "warning": "medium", "note": "low", "none": "low"}


def rel_posix(repo: Path, raw_path: str) -> str:
    p = Path(raw_path)
    try:
        repo_root = repo.resolve()
        full = p.resolve() if p.is_absolute() else (repo_root / p).resolve()
        if full.is_relative_to(repo_root):
            return full.relative_to(repo_root).as_posix()
    except OSError:
        pass
    return raw_path.replace("\\", "/")


def safe_file_list(repo: Path, files: list[str]) -> list[str]:
    repo_root = repo.resolve()
    cleaned: list[str] = []
    for raw in files:
        if raw.startswith("-"):
            continue
        full = (repo_root / raw).resolve()
        if full.is_file() and full.is_relative_to(repo_root):
            cleaned.append(full.relative_to(repo_root).as_posix())
    return cleaned


def has_ext(repo: Path, exts: set[str], files: list[str]) -> bool:
    if files:
        return any(Path(f).suffix.lower() in exts for f in files)
    for _root, dirs, filenames in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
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
    sev_map = {
        "error": "high",
        "warning": "medium",
        "performance": "medium",
        "portability": "medium",
        "style": "low",
        "information": "low",
    }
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


def normalize_sarif_path(repo: Path, uri: str, uri_base_id: str | None, strip_prefixes: list[str]) -> str | None:
    if not uri:
        return None
    parsed = urlsplit(uri)
    if parsed.scheme and parsed.scheme != "file":
        return None
    raw_file = unquote(parsed.path)
    if parsed.scheme == "file" and parsed.netloc:
        raw_file = f"//{parsed.netloc}{raw_file}"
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
    effective_files = files or (
        [item["new_path"] for item in diff_context.get("files", []) if item.get("new_path")] if diff_context else []
    )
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


def merge_static_results(
    repo: Path,
    results: list[dict[str, Any]],
    diff_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tools: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    files_filter: set[str] = set()
    for part in results:
        tools.extend(part.get("tools") or [])
        issues.extend(part.get("issues") or [])
        files_filter.update(part.get("files_filter") or [])
    merged = {
        "repo": repo.as_posix(),
        "files_filter": sorted(files_filter),
        "tools": tools,
        "issues": issues,
        "total_issues": len(issues),
    }
    return annotate_diff_overlap(merged, diff_context)
