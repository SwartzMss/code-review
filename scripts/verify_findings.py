#!/usr/bin/env python3
"""Verify candidate code review findings and adversarial defenses against actual repository files.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from diff_context import build_context
from review_core.constants import (
    DIFF_ID_FIELDS,
    NATIVE_BUILD_NAMES,
    NATIVE_SUFFIXES,
    SEVERITY_RANK,
    VALID_ATTRIBUTIONS,
    VALID_CATEGORIES,
    VALID_DISPOSITIONS,
    VALID_SEVERITIES,
    VALID_SOURCES,
)
from review_core.coverage import (
    compute_diff_verdict,
    find_unaddressed_static_in_diff,
    needs_platform_coverage,
    summarize_diff_coverage,
    verify_platform_coverage,
    verify_reviewed_standards,
    verify_static_diff_binding,
)
from review_core.evidence import (
    DiffEvidence,
    compute_fingerprint,
    dedup_findings,
    snippet_matches,
    sort_findings,
    validate_finding,
    verify_defense,
    verify_evidence_list,
)
from review_core.git_io import is_repo_path, normalize_ws, read_json, resolve_commit, write_json

NATIVE_BUILD_FILES = NATIVE_BUILD_NAMES


def verify_pinned_diff(repo: Path, supplied: dict[str, Any]) -> dict[str, Any]:
    pinned = build_context(repo, supplied["base"], supplied["head"], exact_base=True)
    pinned["target"] = resolve_commit(repo, supplied["target"])
    if pinned != supplied:
        raise ValueError("Diff context does not match the pinned commits. Regenerate it before reviewing.")
    return pinned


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
    verify_static_diff_binding(static_data, diff_context)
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
    uncertain: list[dict[str, Any]] = []
    dismissed: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    rejected_dismissals = 0
    preexisting = 0

    for item in raw_findings:
        if not isinstance(item, dict):
            rejected.append({"reason": "invalid_type", "detail": "Finding must be a JSON object"})
            continue

        attribution = item.get("attribution", "introduced")
        disposition = item.get("disposition")
        disp = str(disposition).lower() if disposition is not None else None

        if diff and attribution == "preexisting" and disp != "dismissed":
            preexisting += 1
            continue

        if disp is not None and disp not in VALID_DISPOSITIONS:
            rejected.append({
                "title": str(item.get("title", "")),
                "reason": "invalid_disposition",
                "detail": f"Unsupported disposition: {disposition}",
            })
            continue

        if disp == "dismissed":
            ok, err = validate_finding(
                repo, item, min_confidence=min_confidence, diff=diff,
                require_diff_anchor=False, require_defense=True,
            )
            if ok is not None:
                ok["disposition"] = "dismissed"
                dismissed.append(ok)
            elif err is not None:
                rejected_dismissals += 1
                rejected.append(err)
            continue

        if disp == "uncertain" or attribution == "uncertain":
            ok, err = validate_finding(
                repo, item, min_confidence=0.0, diff=diff,
                require_diff_anchor=bool(diff), require_defense=False,
            )
            if ok is not None:
                ok["attribution"] = "uncertain"
                ok["disposition"] = "uncertain"
                uncertain.append(ok)
            elif err is not None:
                rejected.append(err)
            continue

        if diff and attribution not in VALID_ATTRIBUTIONS:
            rejected.append({
                "title": str(item.get("title", "")),
                "reason": "invalid_attribution",
                "detail": f"Unsupported attribution: {attribution}",
            })
            continue

        ok, err = validate_finding(
            repo, item, min_confidence=min_confidence, diff=diff,
            require_diff_anchor=bool(diff), require_defense=False,
        )
        if ok is not None:
            if disp == "confirmed" or ok.get("defense") is not None:
                ok["disposition"] = "confirmed"
            valid.append(ok)
        elif err is not None:
            rejected.append(err)

    deduped, duplicate_count = dedup_findings(valid)
    sort_findings(deduped)
    uncertain_deduped, uncertain_dups = dedup_findings(uncertain)
    sort_findings(uncertain_deduped)
    duplicate_count += uncertain_dups
    sort_findings(dismissed)

    counts = {sev: 0 for sev in ("critical", "high", "medium", "low")}
    for f in deduped:
        counts[f["severity"]] += 1

    static_summary = None
    if isinstance(static_data, dict):
        static_summary = {
            "total_issues": int(static_data.get("total_issues", 0)),
            "tools": static_data.get("tools", []),
        }
        if "in_diff_count" in static_data:
            static_summary["in_diff_count"] = int(static_data["in_diff_count"])

    unaddressed_static = find_unaddressed_static_in_diff(
        static_data, diff_context, [*deduped, *uncertain_deduped, *dismissed],
    )

    stats: dict[str, Any] = {
        "input_count": len(raw_findings),
        "verified_count": len(deduped),
        "uncertain_count": len(uncertain_deduped),
        "dismissed_count": len(dismissed),
        "rejected_count": len(rejected),
        "duplicate_count": duplicate_count,
        "by_severity": counts,
    }
    if dismissed or uncertain_deduped or rejected_dismissals or any(f.get("disposition") == "confirmed" for f in deduped):
        stats["adversarial"] = {
            "confirmed_count": len(deduped),
            "dismissed_count": len(dismissed),
            "uncertain_count": len(uncertain_deduped),
            "rejected_dismissals_count": rejected_dismissals,
        }

    result: dict[str, Any] = {
        "repo": repo.as_posix(),
        "mode": mode,
        "scope": meta.get("scope", ["."]),
        "summary": meta.get("summary", ""),
        "reviewed_units": meta.get("reviewed_units", []),
        "stats": stats,
        "static_summary": static_summary,
        "findings": deduped,
        "uncertain_findings": uncertain_deduped,
        "dismissed": dismissed,
        "rejected": rejected,
    }
    if unaddressed_static:
        result["unaddressed_static_in_diff"] = unaddressed_static
    if standards is not None:
        result["reviewed_standards"] = standards
    if diff_summary is not None:
        if platform_coverage:
            result["platform_coverage"] = platform_coverage
        result["verdict"] = compute_diff_verdict(
            counts, deduped, uncertain_deduped, rejected,
            unaddressed_static, platform_coverage, diff_summary["coverage"]["status"],
        )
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
        payload = read_json(Path(args.input))
        static_data = read_json(Path(args.static)) if args.static else None
        context = verify_pinned_diff(repo, read_json(Path(args.diff_context))) if args.diff_context else None
        result = verify_payload(repo, payload, args.min_confidence, static_data, context)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    if args.out:
        write_json(Path(args.out), result)
    else:
        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


__all__ = [
    "DIFF_ID_FIELDS",
    "DiffEvidence",
    "NATIVE_BUILD_FILES",
    "NATIVE_SUFFIXES",
    "SEVERITY_RANK",
    "VALID_ATTRIBUTIONS",
    "VALID_CATEGORIES",
    "VALID_DISPOSITIONS",
    "VALID_SEVERITIES",
    "VALID_SOURCES",
    "compute_diff_verdict",
    "compute_fingerprint",
    "dedup_findings",
    "find_unaddressed_static_in_diff",
    "is_repo_path",
    "main",
    "needs_platform_coverage",
    "normalize_ws",
    "snippet_matches",
    "sort_findings",
    "summarize_diff_coverage",
    "validate_finding",
    "verify_defense",
    "verify_evidence_list",
    "verify_payload",
    "verify_pinned_diff",
    "verify_platform_coverage",
    "verify_reviewed_standards",
    "verify_static_diff_binding",
]

if __name__ == "__main__":
    raise SystemExit(main())
