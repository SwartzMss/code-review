#!/usr/bin/env python3
"""Verify candidate code review findings against actual repository files.

Zero third-party dependencies (Python 3.10+ stdlib only).
Checks:
- Path containment inside --repo (blocks ../ and symlink escapes)
- File existence & line-range bounds
- Exact snippet presence (whitespace-normalized) inside claimed lines
- Required field & enum validation + confidence threshold
- Stable content-based fingerprints (survives line shifts) & deduplication
- Optional baseline diffing (--baseline / --only-new / --save-baseline)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

VALID_SOURCES = {"agent", "static", "arch"}
VALID_CATEGORIES = {"logic", "security", "concurrency", "perf", "arch", "spec", "static"}
VALID_SEVERITIES = {"critical", "high", "medium", "low"}
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def compute_fingerprint(finding: dict[str, Any]) -> str:
    key_rule = str(finding.get("rule_id") or finding.get("category") or "general").lower().strip()
    evidence = finding.get("evidence") or []
    files = sorted({str(e.get("file", "")).replace("\\", "/") for e in evidence})
    primary = evidence[0] if evidence else {}
    symbol = normalize_ws(str(primary.get("symbol") or ""))
    snippet_norm = normalize_ws(str(primary.get("snippet") or ""))[:160]
    raw = "|".join([key_rule, ",".join(files), symbol, snippet_norm])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def validate_finding(repo: Path, item: Any, min_confidence: float) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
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

        norm_rel = raw_file.replace("\\", "/")
        candidate_path = repo / norm_rel
        try:
            resolved = candidate_path.resolve()
        except OSError as exc:
            return None, {"title": item["title"], "reason": "invalid_path", "detail": f"{norm_rel}: {exc}"}

        if not resolved.is_relative_to(repo):
            return None, {
                "title": item["title"],
                "reason": "path_outside_repo",
                "detail": f"evidence[{idx}].file escapes repository root: {norm_rel}",
            }
        if not resolved.is_file():
            return None, {
                "title": item["title"],
                "reason": "file_not_found",
                "detail": f"evidence[{idx}].file does not exist: {norm_rel}",
            }

        try:
            start_line = int(ev["start_line"])
            end_line = int(ev["end_line"])
        except (KeyError, TypeError, ValueError):
            return None, {
                "title": item["title"],
                "reason": "invalid_line_numbers",
                "detail": f"evidence[{idx}] requires integer start_line and end_line",
            }

        file_lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
        total_lines = len(file_lines)
        if start_line < 1 or end_line < start_line or end_line > total_lines:
            return None, {
                "title": item["title"],
                "reason": "line_out_of_range",
                "detail": f"{norm_rel}:{start_line}-{end_line} outside file bounds (1..{total_lines})",
            }

        actual_slice = "\n".join(file_lines[start_line - 1 : end_line])
        if normalize_ws(snippet) not in normalize_ws(actual_slice):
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
                "file": resolved.relative_to(repo).as_posix(),
                "start_line": start_line,
                "end_line": end_line,
                "symbol": ev.get("symbol") or None,
                "snippet": snippet.rstrip(),
            }
        )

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
    cleaned["fingerprint"] = compute_fingerprint(cleaned)
    return cleaned, None


def dedup_findings(findings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    best_by_key: dict[str, dict[str, Any]] = {}
    duplicates = 0
    for f in findings:
        fp = f["fingerprint"]
        if fp not in best_by_key:
            best_by_key[fp] = f
            continue
        duplicates += 1
        prev = best_by_key[fp]
        cur_score = (SEVERITY_RANK[f["severity"]], -f["confidence"], -len(f["evidence"]))
        prev_score = (SEVERITY_RANK[prev["severity"]], -prev["confidence"], -len(prev["evidence"]))
        if cur_score < prev_score:
            best_by_key[fp] = f
    return list(best_by_key.values()), duplicates


def load_baseline(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("fingerprints"), list):
        return {str(x) for x in data["fingerprints"]}
    if isinstance(data, list):
        return {str(x["fingerprint"] if isinstance(x, dict) else x) for x in data}
    return set()


def save_baseline(path: Path, findings: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "count": len(findings),
        "fingerprints": sorted({f["fingerprint"] for f in findings}),
        "entries": [
            {
                "fingerprint": f["fingerprint"],
                "severity": f["severity"],
                "category": f["category"],
                "title": f["title"],
                "file": f["evidence"][0]["file"],
            }
            for f in findings
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def verify_payload(
    repo: Path,
    payload: Any,
    min_confidence: float = 0.6,
    static_data: dict[str, Any] | None = None,
    baseline_path: Path | None = None,
    only_new: bool = False,
    save_baseline_path: Path | None = None,
) -> dict[str, Any]:
    if isinstance(payload, list):
        raw_findings = payload
        meta: dict[str, Any] = {}
    elif isinstance(payload, dict):
        raw_findings = payload.get("findings") or []
        meta = {k: v for k, v in payload.items() if k != "findings"}
    else:
        raise ValueError("Input JSON must be an object with 'findings' or a list of findings")

    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for item in raw_findings:
        ok, err = validate_finding(repo, item, min_confidence=min_confidence)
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

    if save_baseline_path is not None:
        save_baseline(save_baseline_path, deduped)

    baseline_fps = load_baseline(baseline_path) if baseline_path else None
    resolved_fps: list[str] = []
    suppressed_existing = 0
    final_findings: list[dict[str, Any]] = []
    if baseline_fps is not None:
        current_fps = {f["fingerprint"] for f in deduped}
        resolved_fps = sorted(baseline_fps - current_fps)
        for f in deduped:
            status = "existing" if f["fingerprint"] in baseline_fps else "new"
            f["baseline_status"] = status
            if only_new and status == "existing":
                suppressed_existing += 1
                continue
            final_findings.append(f)
    else:
        final_findings = deduped

    counts = {sev: 0 for sev in ("critical", "high", "medium", "low")}
    for f in final_findings:
        counts[f["severity"]] += 1

    static_summary = None
    if isinstance(static_data, dict):
        static_summary = {
            "total_issues": int(static_data.get("total_issues", 0)),
            "tools": static_data.get("tools", []),
        }

    return {
        "repo": repo.as_posix(),
        "mode": meta.get("mode", "unknown"),
        "scope": meta.get("scope", ["."]),
        "summary": meta.get("summary", ""),
        "reviewed_units": meta.get("reviewed_units", []),
        "stats": {
            "input_count": len(raw_findings),
            "verified_count": len(final_findings),
            "rejected_count": len(rejected),
            "duplicate_count": duplicate_count,
            "suppressed_baseline_count": suppressed_existing,
            "resolved_baseline_count": len(resolved_fps),
            "by_severity": counts,
        },
        "static_summary": static_summary,
        "findings": final_findings,
        "rejected": rejected,
        "resolved_fingerprints": resolved_fps,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify candidate code review findings against disk.")
    parser.add_argument("--repo", default=".", help="Path to target repository")
    parser.add_argument("--input", required=True, help="Path to candidates JSON")
    parser.add_argument("--static", help="Optional path to run_static.py JSON output")
    parser.add_argument("--min-confidence", type=float, default=0.6, help="Minimum confidence threshold (0-1)")
    parser.add_argument("--baseline", help="Optional baseline JSON path for new/existing/resolved diffing")
    parser.add_argument("--only-new", action="store_true", help="Keep only findings not present in --baseline")
    parser.add_argument("--save-baseline", help="Write verified finding fingerprints to this baseline JSON path")
    parser.add_argument("--out", help="Write verified JSON to file instead of stdout")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    static_data = json.loads(Path(args.static).read_text(encoding="utf-8")) if args.static else None

    result = verify_payload(
        repo=repo,
        payload=payload,
        min_confidence=args.min_confidence,
        static_data=static_data,
        baseline_path=Path(args.baseline) if args.baseline else None,
        only_new=args.only_new,
        save_baseline_path=Path(args.save_baseline) if args.save_baseline else None,
    )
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
