"""Diff coverage, standards verification, platform coverage, static cross-check, and verdicts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .constants import DIFF_ID_FIELDS, is_native_path
from .git_io import git, is_repo_path


def summarize_diff_coverage(context: dict[str, Any], candidates: dict[str, Any]) -> dict[str, Any]:
    identity = {field: context[field] for field in DIFF_ID_FIELDS}
    if candidates.get("diff") != identity:
        raise ValueError("Candidates must match the diff context's base, head and diff_id. Review that diff before verifying.")

    files = context["files"]
    paths = {item["new_path"] or item["old_path"] for item in files}
    reviewed = candidates.get("reviewed_files", [])
    if not isinstance(reviewed, list) or any(not isinstance(path, str) or path not in paths for path in reviewed):
        raise ValueError("reviewed_files must list changed paths (old paths for deletions).")

    reviewed_large = candidates.get("reviewed_large_files", [])
    large_patch_paths = {
        item["new_path"] or item["old_path"]
        for item in files
        if item["skipped"] == "patch_too_large"
    }
    if not isinstance(reviewed_large, list) or any(
        not isinstance(path, str) or path not in large_patch_paths for path in reviewed_large
    ):
        raise ValueError("reviewed_large_files must only list files skipped with patch_too_large.")
    reviewed_large_set = set(reviewed_large)

    skipped = [
        {"file": item["new_path"] or item["old_path"], "reason": item["skipped"]}
        for item in files
        if item["skipped"] and (item["new_path"] or item["old_path"]) not in reviewed_large_set
    ]
    eligible = paths - {item["file"] for item in skipped}
    reviewed_paths = eligible.intersection(set(reviewed) | reviewed_large_set)
    unreviewed = sorted(eligible - reviewed_paths)

    if not files:
        status = "no_changes"
    elif not skipped and not unreviewed:
        status = "complete"
    elif reviewed_paths:
        status = "partial"
    else:
        status = "unreviewed"

    renames = [
        {"old_path": item["old_path"], "new_path": item["new_path"]}
        for item in files
        if item.get("status") == "R" and item.get("old_path") and item.get("new_path")
    ]
    summary: dict[str, Any] = {
        **identity,
        "target": context.get("target", context["base"]),
        "file_count": len(files),
        "additions": context["additions"],
        "deletions": context["deletions"],
        "skipped_files": skipped,
        "unreviewed_files": unreviewed,
        "coverage": {
            "status": status,
            "reviewed_count": len(reviewed_paths),
            "skipped_count": len(skipped),
            "unreviewed_count": len(unreviewed),
        },
    }
    if renames:
        summary["renames"] = renames
    return summary


def verify_reviewed_standards(
    repo: Path, standards: Any, base: str | None,
) -> list[dict[str, str]]:
    if not isinstance(standards, list):
        raise ValueError("reviewed_standards must be a JSON array.")
    verified = []
    for index, standard in enumerate(standards):
        file = standard.get("file") if isinstance(standard, dict) else None
        applied = standard.get("applied") if isinstance(standard, dict) else None
        if (
            not isinstance(file, str) or not is_repo_path(file)
            or not isinstance(applied, str) or not applied.strip()
        ):
            raise ValueError(f"reviewed_standards[{index}] requires a repository path and a nonempty applied rule.")
        if base:
            try:
                is_file = git(repo, "cat-file", "-t", f"{base}:{file}").strip() == b"blob"
            except ValueError:
                is_file = False
        else:
            try:
                repo_root = repo.resolve()
                resolved = (repo_root / file).resolve()
                is_file = resolved.is_relative_to(repo_root) and resolved.is_file()
            except (OSError, RuntimeError, ValueError):
                is_file = False
        if not is_file:
            source = "diff base" if base else "working tree"
            raise ValueError(f"reviewed_standards[{index}] source file is unavailable in the {source}: {file}")
        verified.append({"file": file, "applied": applied.strip()})
    return verified


def needs_platform_coverage(context: dict[str, Any]) -> bool:
    return any(
        is_native_path(path)
        for item in context["files"]
        for path in (item["old_path"], item["new_path"])
        if path
    )


def verify_platform_coverage(raw: Any, head: str) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise ValueError("platform_coverage must be a JSON array.")
    coverage = []
    targets: set[str] = set()
    for index, item in enumerate(raw):
        label = f"platform_coverage[{index}]"
        if not isinstance(item, dict):
            raise ValueError(f"{label} must be an object.")
        target, notes, source = (item.get(key) for key in ("target", "notes", "source_review"))
        if not all(isinstance(value, str) and value.strip() for value in (target, notes)):
            raise ValueError(f"{label} requires a target and notes.")
        target = target.strip()
        if target.casefold() in targets:
            raise ValueError(f"{label} repeats target {target}.")
        targets.add(target.casefold())
        if source not in ("reviewed", "pending"):
            raise ValueError(f"{label}.source_review must be reviewed or pending.")
        build = item.get("build")
        if not isinstance(build, dict) or build.get("status") not in ("not_verified", "passed", "failed"):
            raise ValueError(f"{label}.build requires a valid status.")
        result: dict[str, Any] = {"status": build["status"]}
        if "required" in build:
            if not isinstance(build["required"], bool):
                raise ValueError(f"{label}.build.required must be a boolean.")
            result["required"] = build["required"]
        if build["status"] != "not_verified":
            evidence = build.get("evidence")
            if build.get("commit") != head or not isinstance(evidence, str) or not evidence.strip():
                raise ValueError(f"{label}.build requires the MR head commit and evidence.")
            result.update(commit=head, evidence=evidence.strip())
        coverage.append({"target": target, "source_review": source, "notes": notes.strip(), "build": result})
    return coverage


def verify_static_diff_binding(
    static_data: dict[str, Any] | None,
    diff_context: dict[str, Any] | None,
) -> None:
    if not isinstance(static_data, dict) or diff_context is None:
        return
    static_diff_id = static_data.get("diff_id")
    if static_diff_id is not None and static_diff_id != diff_context.get("diff_id"):
        raise ValueError(
            "Static analysis output does not match the diff context's diff_id. "
            "Re-import or re-run static analysis for this diff."
        )


def find_unaddressed_static_in_diff(
    static_data: dict[str, Any] | None,
    diff_context: dict[str, Any] | None,
    covered_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(static_data, dict) or diff_context is None:
        return []
    verify_static_diff_binding(static_data, diff_context)
    issues = static_data.get("issues") or []
    if not isinstance(issues, list):
        return []

    by_new_path = {
        item["new_path"]: item
        for item in diff_context.get("files", [])
        if item.get("new_path")
    }
    covered_spans: list[tuple[str, int, int]] = []
    for f in covered_items:
        for ev in f.get("evidence") or []:
            if ev.get("side", "new") == "new":
                covered_spans.append((ev["file"], ev["start_line"], ev["end_line"]))

    static_bound = static_data.get("diff_id") == diff_context.get("diff_id")
    unaddressed: list[dict[str, Any]] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        sev = str(issue.get("severity") or "").lower()
        if sev not in {"critical", "high", "error"}:
            continue
        fpath = issue.get("file", "")
        line = int(issue.get("line") or 1)
        end_line = int(issue.get("end_line") or line)
        in_diff = issue.get("in_diff") if static_bound else None
        if in_diff is None:
            entry = by_new_path.get(fpath)
            in_diff = bool(entry and any(line <= end and start <= end_line for start, end in entry.get("new_ranges") or []))
        if not in_diff:
            continue

        is_covered = any(
            cf == fpath and (line - 2) <= ce and (cs - 2) <= end_line
            for cf, cs, ce in covered_spans
        )
        if not is_covered:
            issue_rule = str(issue.get("rule_id") or issue.get("rule") or "")
            unaddressed.append({
                "tool": issue.get("tool", "static"),
                "file": fpath,
                "line": line,
                "end_line": end_line,
                "severity": "high",
                "rule_id": issue_rule or issue.get("tool", "static"),
                "message": issue.get("message", ""),
            })
    return unaddressed


def compute_diff_verdict(
    counts: dict[str, int],
    findings: list[dict[str, Any]],
    uncertain: list[dict[str, Any]],
    rejected: list[dict[str, Any]],
    unaddressed_static: list[dict[str, Any]],
    platform_coverage: list[dict[str, Any]],
    coverage_status: str,
) -> str:
    platform_pending = any(
        row["source_review"] == "pending"
        or row["build"]["status"] == "failed"
        or (row["build"].get("required") and row["build"]["status"] == "not_verified")
        for row in platform_coverage
    )
    if counts["critical"] or counts["high"]:
        return "request_changes"
    if (
        findings
        or uncertain
        or rejected
        or unaddressed_static
        or platform_pending
        or coverage_status in {"partial", "unreviewed"}
    ):
        return "comment"
    return "approve"
