#!/usr/bin/env python3
"""Verify candidate code review findings against actual repository files.

Zero third-party dependencies (Python 3.10+ stdlib only).
Checks:
- Path containment inside --repo (blocks ../ and symlink escapes)
- File existence & line-range bounds
- Exact snippet presence (whitespace-normalized) inside claimed lines
- Required field & enum validation + confidence threshold
- Stable content-based fingerprints (survives line shifts) & deduplication
- Optional old/new commit evidence and diff attribution checks
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from diff_context import build_context, git, resolve_commit

VALID_SOURCES = {"agent", "static", "arch"}
VALID_CATEGORIES = {"logic", "security", "concurrency", "perf", "arch", "spec", "static"}
VALID_SEVERITIES = {"critical", "high", "medium", "low"}
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
DIFF_ID_FIELDS = ("base", "head", "diff_id")


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def is_repo_path(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        bool(value) and not path.is_absolute() and ".." not in path.parts
        and path.as_posix() == value and "\0" not in value
    )


def compute_fingerprint(finding: dict[str, Any]) -> str:
    key_rule = str(finding.get("rule_id") or finding.get("category") or "general").lower().strip()
    evidence = finding.get("evidence") or []
    files = sorted({str(e.get("file", "")).replace("\\", "/") for e in evidence})
    primary = evidence[0] if evidence else {}
    symbol = normalize_ws(str(primary.get("symbol") or ""))
    snippet_norm = normalize_ws(str(primary.get("snippet") or ""))[:160]
    raw = "|".join([key_rule, ",".join(files), symbol, snippet_norm])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class DiffEvidence:
    def __init__(self, repo: Path, context: dict[str, Any]) -> None:
        self.repo = repo
        self.commits = {"old": context["base"], "new": context["head"]}
        self.files = {
            (side, item[f"{side}_path"]): item
            for item in context["files"]
            for side in self.commits
            if item[f"{side}_path"] is not None
        }
        self.lines = lru_cache(maxsize=128)(self.read_lines)

    def read_lines(self, side: str, path: str) -> list[str]:
        content = git(self.repo, "cat-file", "blob", f"{self.commits[side]}:{path}")
        if not content:
            return []
        text = content.decode("utf-8", errors="replace").replace("\r\n", "\n")
        return text.removesuffix("\n").split("\n")


def validate_finding(
    repo: Path, item: Any, min_confidence: float, diff: DiffEvidence | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(item, dict):
        return None, {"reason": "invalid_type", "detail": "Finding must be a JSON object"}

    required_text = ("title", "description", "trigger_path", "suggestion")
    for field in required_text:
        val = item.get(field)
        if not isinstance(val, str) or not val.strip():
            return None, {
                "title": str(item.get("title", "")),
                "reason": "missing_field",
                "detail": f"Missing or empty required field: {field}",
            }

    source = str(item.get("source") or "agent").lower()
    if source not in VALID_SOURCES:
        return None, {"title": item["title"], "reason": "invalid_source", "detail": f"Unsupported source: {source}"}

    category = str(item.get("category") or "logic").lower()
    if category not in VALID_CATEGORIES:
        return None, {"title": item["title"], "reason": "invalid_category", "detail": f"Unsupported category: {category}"}

    severity = str(item.get("severity") or "").lower()
    if severity not in VALID_SEVERITIES:
        return None, {"title": item["title"], "reason": "invalid_severity", "detail": f"Unsupported severity: {severity}"}

    try:
        confidence = float(item.get("confidence", 0.0))
    except (TypeError, ValueError):
        return None, {"title": item["title"], "reason": "invalid_confidence", "detail": "confidence must be numeric"}
    if not (0.0 <= confidence <= 1.0):
        return None, {"title": item["title"], "reason": "invalid_confidence", "detail": f"confidence out of [0,1]: {confidence}"}
    if confidence < min_confidence:
        return None, {
            "title": item["title"],
            "reason": "below_min_confidence",
            "detail": f"confidence {confidence:.2f} < min {min_confidence:.2f}",
        }

    evidence_in = item.get("evidence")
    if not isinstance(evidence_in, list) or not evidence_in:
        return None, {"title": item["title"], "reason": "missing_evidence", "detail": "At least one evidence span is required"}

    verified_evidence: list[dict[str, Any]] = []
    for idx, ev in enumerate(evidence_in):
        if not isinstance(ev, dict):
            return None, {"title": item["title"], "reason": "invalid_evidence", "detail": f"evidence[{idx}] must be an object"}
        raw_file = ev.get("file")
        snippet = ev.get("snippet")
        if not isinstance(raw_file, str) or not raw_file.strip():
            return None, {"title": item["title"], "reason": "missing_evidence_file", "detail": f"evidence[{idx}].file is empty"}
        if not isinstance(snippet, str) or not snippet.strip():
            return None, {"title": item["title"], "reason": "missing_snippet", "detail": f"evidence[{idx}].snippet is empty"}

        side = ev.get("side", "new")
        if diff:
            if side not in ("old", "new"):
                return None, {"title": item["title"], "reason": "invalid_side", "detail": "Use old or new"}
            if not is_repo_path(raw_file):
                return None, {"title": item["title"], "reason": "invalid_path", "detail": raw_file}
            norm_rel = raw_file
            try:
                file_lines = diff.lines(side, norm_rel)
            except ValueError:
                return None, {"title": item["title"], "reason": "file_not_found", "detail": f"{side}:{norm_rel}"}
        else:
            candidate_path = repo / raw_file.replace("\\", "/")
            try:
                resolved = candidate_path.resolve()
                if not resolved.is_relative_to(repo):
                    return None, {"title": item["title"], "reason": "path_outside_repo", "detail": raw_file}
                norm_rel = resolved.relative_to(repo).as_posix()
                file_lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
            except (OSError, RuntimeError, ValueError):
                return None, {"title": item["title"], "reason": "file_not_found", "detail": raw_file}

        start_line, end_line = ev.get("start_line"), ev.get("end_line")
        if type(start_line) is not int or type(end_line) is not int:
            return None, {
                "title": item["title"],
                "reason": "invalid_line_numbers",
                "detail": f"evidence[{idx}] requires integer start_line and end_line",
            }

        total_lines = len(file_lines)
        if start_line < 1 or end_line < start_line or end_line > total_lines:
            return None, {
                "title": item["title"],
                "reason": "line_out_of_range",
                "detail": f"{norm_rel}:{start_line}-{end_line} outside file bounds (1..{total_lines})",
            }

        actual_slice = "\n".join(file_lines[start_line - 1 : end_line])
        # In a diff, the snippet must cover the claimed range to establish overlap.
        if diff:
            snippet_lf = snippet.replace("\r\n", "\n")
            matches = actual_slice in (snippet_lf, snippet_lf.removesuffix("\n"))
        else:
            matches = normalize_ws(snippet) in normalize_ws(actual_slice)
        if not matches:
            win_start = max(1, start_line - 15)
            win_end = min(total_lines, end_line + 15)
            nearby_slice = "\n".join(file_lines[win_start - 1 : win_end])
            hint = (
                f" (snippet found nearby in lines {win_start}-{win_end})"
                if normalize_ws(snippet) in normalize_ws(nearby_slice)
                else ""
            )
            return None, {
                "title": item["title"],
                "reason": "snippet_mismatch",
                "detail": f"snippet not found in {norm_rel}:{start_line}-{end_line}{hint}",
            }

        verified_evidence.append(
            {
                "file": norm_rel,
                "start_line": start_line,
                "end_line": end_line,
                "symbol": ev.get("symbol") or None,
                "snippet": actual_slice if diff else snippet.rstrip(),
            }
        )
        if diff:
            verified_evidence[-1]["side"] = side
            changed_file = diff.files.get((side, norm_rel), {})
            in_diff = any(
                start_line <= end and start <= end_line
                for start, end in changed_file.get(f"{side}_ranges", [])
            )
            anchor = ev.get("change_kind", "line")
            if anchor == "path" and changed_file.get("status") == "R":
                verified_evidence[-1]["diff_anchor"] = "path"
            elif (
                anchor == "mode" and changed_file.get("old_path") and changed_file.get("new_path")
                and changed_file["old_mode"] != changed_file["new_mode"]
            ):
                verified_evidence[-1]["diff_anchor"] = "mode"
            elif anchor == "line":
                verified_evidence[-1]["diff_anchor"] = "line" if in_diff else None
            else:
                return None, {"title": item["title"], "reason": "invalid_change_kind", "detail": norm_rel}
            verified_evidence[-1]["in_diff"] = in_diff

    cleaned: dict[str, Any] = {
        "source": source,
        "category": category,
        "severity": severity,
        "confidence": round(confidence, 3),
        "rule_id": item.get("rule_id") or None,
        "title": item["title"].strip(),
        "description": item["description"].strip(),
        "trigger_path": item["trigger_path"].strip(),
        "evidence": verified_evidence,
        "suggestion": item["suggestion"].strip(),
        "patch_hint": item.get("patch_hint") or None,
    }
    if diff:
        reason = item.get("change_reason")
        if not isinstance(reason, str) or not reason.strip():
            return None, {
                "title": item["title"], "reason": "missing_change_reason",
                "detail": "Explain how the change introduced the issue.",
            }
        if not any(ev["diff_anchor"] for ev in verified_evidence):
            return None, {
                "title": item["title"], "reason": "missing_changed_evidence",
                "detail": "Include verified evidence of the line, rename, or mode change that causes the issue.",
            }
        cleaned["change_reason"] = reason.strip()
        cleaned["diff_scope"] = "changed" if verified_evidence[0]["diff_anchor"] else "related"
    cleaned["fingerprint"] = compute_fingerprint(cleaned)
    return cleaned, None


def dedup_findings(findings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    best_by_key: dict[tuple[str, str, str, int, int], dict[str, Any]] = {}
    duplicates = 0
    for f in findings:
        primary = f["evidence"][0]
        key = (
            f["fingerprint"], primary.get("side", ""), primary["file"],
            primary["start_line"], primary["end_line"],
        )
        if key not in best_by_key:
            best_by_key[key] = f
            continue
        duplicates += 1
        prev = best_by_key[key]
        cur_score = (SEVERITY_RANK[f["severity"]], -f["confidence"], -len(f["evidence"]))
        prev_score = (SEVERITY_RANK[prev["severity"]], -prev["confidence"], -len(prev["evidence"]))
        if cur_score < prev_score:
            best_by_key[key] = f
    return list(best_by_key.values()), duplicates


def summarize_diff_coverage(context: dict[str, Any], candidates: dict[str, Any]) -> dict[str, Any]:
    identity = {field: context[field] for field in DIFF_ID_FIELDS}
    if candidates.get("diff") != identity:
        raise ValueError("Candidates must match the diff context's base, head and diff_id. Review that diff before verifying.")

    files = context["files"]
    paths = {item["new_path"] or item["old_path"] for item in files}
    reviewed = candidates.get("reviewed_files", [])
    if not isinstance(reviewed, list) or any(not isinstance(path, str) or path not in paths for path in reviewed):
        raise ValueError("reviewed_files must list changed paths (old paths for deletions).")
    skipped = [
        {"file": item["new_path"] or item["old_path"], "reason": item["skipped"]}
        for item in files if item["skipped"]
    ]
    eligible = paths - {item["file"] for item in skipped}
    reviewed_paths = eligible.intersection(reviewed)
    unreviewed = sorted(eligible - reviewed_paths)

    if not files:
        status = "no_changes"
    elif not skipped and not unreviewed:
        status = "complete"
    elif reviewed_paths:
        status = "partial"
    else:
        status = "unreviewed"

    return {
        **identity,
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
                resolved = (repo / file).resolve()
                is_file = resolved.is_relative_to(repo) and resolved.is_file()
            except (OSError, RuntimeError, ValueError):
                is_file = False
        if not is_file:
            source = "diff base" if base else "working tree"
            raise ValueError(f"reviewed_standards[{index}] source file is unavailable in the {source}: {file}")
        verified.append({"file": file, "applied": applied.strip()})
    return verified


NATIVE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".ipp",
                   ".tpp", ".S", ".s", ".C", ".H", ".cmake", ".aidl", ".hal", ".ld"}
NATIVE_BUILD_FILES = {"Android.bp", "Android.mk", "Application.mk", "CMakeLists.txt",
                      "common.mk", "qconfig.mk", "Makefile", "compile_commands.json"}


def needs_platform_coverage(context: dict[str, Any]) -> bool:
    return any(
        PurePosixPath(path).suffix in NATIVE_SUFFIXES or PurePosixPath(path).name in NATIVE_BUILD_FILES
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
        result = {"status": build["status"]}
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


def verify_payload(
    repo: Path,
    payload: Any,
    min_confidence: float = 0.6,
    static_data: dict[str, Any] | None = None,
    diff_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if isinstance(payload, list):
        raw_findings = payload
        meta: dict[str, Any] = {}
    elif isinstance(payload, dict):
        raw_findings = payload.get("findings")
        meta = {k: v for k, v in payload.items() if k != "findings"}
    else:
        raise ValueError("Input JSON must be an object with 'findings' or a list of findings")

    if not isinstance(raw_findings, list):
        raise ValueError("findings must be a JSON array")
    mode = "diff" if diff_context is not None else "full"
    if meta.get("mode", mode) != mode:
        raise ValueError("Use --diff-context for diff mode, or omit it for full mode.")

    diff_summary = summarize_diff_coverage(diff_context, meta) if diff_context is not None else None
    platform_coverage = []
    if diff_context is not None:
        platform_coverage = verify_platform_coverage(meta.get("platform_coverage", []), diff_context["head"])
        if not platform_coverage and needs_platform_coverage(diff_context):
            platform_coverage = [{
                "target": "未确定",
                "source_review": "pending",
                "notes": "变更涉及原生代码或构建配置，尚未记录受影响目标。",
                "build": {"status": "not_verified"},
            }]
    diff = DiffEvidence(repo, diff_context) if diff_context is not None else None
    standards = None
    if "reviewed_standards" in meta:
        base = diff_context["base"] if diff_context is not None else None
        standards = verify_reviewed_standards(repo, meta["reviewed_standards"], base)
    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    preexisting = 0
    for item in raw_findings:
        if diff and isinstance(item, dict) and item.get("attribution") == "preexisting":
            preexisting += 1
            continue
        if diff and isinstance(item, dict) and item.get("attribution", "introduced") != "introduced":
            rejected.append({
                "title": str(item.get("title", "")), "reason": "unconfirmed_attribution",
                "detail": "The reviewer has not confirmed that the change introduced this issue.",
            })
            continue
        ok, err = validate_finding(repo, item, min_confidence=min_confidence, diff=diff)
        if ok is not None:
            valid.append(ok)
        elif err is not None:
            rejected.append(err)

    deduped, duplicate_count = dedup_findings(valid)
    deduped.sort(
        key=lambda f: (
            SEVERITY_RANK[f["severity"]],
            -f["confidence"],
            f["evidence"][0]["file"],
            f["evidence"][0]["start_line"],
        )
    )

    counts = {sev: 0 for sev in ("critical", "high", "medium", "low")}
    for f in deduped:
        counts[f["severity"]] += 1

    static_summary = None
    if isinstance(static_data, dict):
        static_summary = {
            "total_issues": int(static_data.get("total_issues", 0)),
            "tools": static_data.get("tools", []),
        }

    result = {
        "repo": repo.as_posix(),
        "mode": mode,
        "scope": meta.get("scope", ["."]),
        "summary": meta.get("summary", ""),
        "reviewed_units": meta.get("reviewed_units", []),
        "stats": {
            "input_count": len(raw_findings),
            "verified_count": len(deduped),
            "rejected_count": len(rejected),
            "duplicate_count": duplicate_count,
            "by_severity": counts,
        },
        "static_summary": static_summary,
        "findings": deduped,
        "rejected": rejected,
    }
    if standards is not None:
        result["reviewed_standards"] = standards
    if diff_summary is not None:
        if platform_coverage:
            result["platform_coverage"] = platform_coverage
        platform_pending = any(
            row["source_review"] == "pending"
            or row["build"]["status"] == "failed"
            or (row["build"].get("required") and row["build"]["status"] == "not_verified")
            for row in platform_coverage
        )
        if counts["critical"] or counts["high"]:
            verdict = "request_changes"
        elif deduped or rejected or platform_pending or diff_summary["coverage"]["status"] in {"partial", "unreviewed"}:
            verdict = "comment"
        else:
            verdict = "approve"
        result["verdict"] = verdict
        result["stats"]["preexisting_count"] = preexisting
        result["diff"] = diff_summary
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify candidate code review findings against disk.")
    parser.add_argument("--repo", default=".", help="Path to target repository")
    parser.add_argument("--input", required=True, help="Path to candidates JSON")
    parser.add_argument("--static", help="Optional path to run_static.py JSON output")
    parser.add_argument("--min-confidence", type=float, default=0.6, help="Minimum confidence threshold (0-1)")
    parser.add_argument("--diff-context", help="Path to diff_context.py JSON for MR review")
    parser.add_argument("--out", help="Write verified JSON to file instead of stdout")
    args = parser.parse_args(argv)
    if not 0 <= args.min_confidence <= 1:
        parser.error("--min-confidence must be between 0 and 1")

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    try:
        payload = json.loads(Path(args.input).read_text(encoding="utf-8-sig"))
        static_data = json.loads(Path(args.static).read_text(encoding="utf-8-sig")) if args.static else None
        context = None
        if args.diff_context:
            supplied = json.loads(Path(args.diff_context).read_text(encoding="utf-8-sig"))
            pinned = build_context(repo, supplied["base"], supplied["head"], exact_base=True)
            pinned["target"] = resolve_commit(repo, supplied["target"])
            if pinned != supplied:
                raise ValueError("Diff context does not match the pinned commits. Regenerate it before reviewing.")
            context = pinned
        result = verify_payload(repo, payload, args.min_confidence, static_data, context)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    rendered = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
