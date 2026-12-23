"""Evidence validation, snippet matching, deduplication, and Blue defense checks."""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any

from .constants import (
    SEVERITY_RANK,
    VALID_CATEGORIES,
    VALID_SEVERITIES,
    VALID_SOURCES,
)
from .git_io import git, is_repo_path, normalize_ws


def snippet_matches(actual_slice: str, snippet: str, *, strict_lines: bool) -> bool:
    actual_lines = actual_slice.split("\n")
    snippet_lf = snippet.replace("\r\n", "\n")
    if snippet_lf.endswith("\n"):
        snippet_lf = snippet_lf[:-1]
    snippet_lines = snippet_lf.split("\n")

    if len(actual_lines) != len(snippet_lines):
        return False
    if not strict_lines and len(actual_lines) == 1:
        norm_snippet = normalize_ws(snippet_lf)
        return bool(norm_snippet) and norm_snippet in normalize_ws(actual_slice)
    return all(normalize_ws(a) == normalize_ws(s) for a, s in zip(actual_lines, snippet_lines))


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


def verify_evidence_list(
    repo: Path,
    title: str,
    evidence_in: Any,
    diff: DiffEvidence | None,
    *,
    field_name: str = "evidence",
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    if not isinstance(evidence_in, list) or not evidence_in:
        return None, {
            "title": title,
            "reason": f"missing_{field_name}",
            "detail": f"At least one {field_name} span is required",
        }

    verified: list[dict[str, Any]] = []
    for idx, ev in enumerate(evidence_in):
        if not isinstance(ev, dict):
            return None, {"title": title, "reason": "invalid_evidence", "detail": f"{field_name}[{idx}] must be an object"}
        raw_file = ev.get("file")
        snippet = ev.get("snippet")
        if not isinstance(raw_file, str) or not raw_file.strip():
            return None, {"title": title, "reason": "missing_evidence_file", "detail": f"{field_name}[{idx}].file is empty"}
        if not isinstance(snippet, str) or not snippet.strip():
            return None, {"title": title, "reason": "missing_snippet", "detail": f"{field_name}[{idx}].snippet is empty"}

        side = ev.get("side", "new")
        if diff:
            if side not in ("old", "new"):
                return None, {"title": title, "reason": "invalid_side", "detail": "Use old or new"}
            if not is_repo_path(raw_file):
                return None, {"title": title, "reason": "invalid_path", "detail": raw_file}
            norm_rel = raw_file
            try:
                file_lines = diff.lines(side, norm_rel)
            except ValueError:
                return None, {"title": title, "reason": "file_not_found", "detail": f"{side}:{norm_rel}"}
        else:
            repo_root = repo.resolve()
            candidate_path = repo_root / raw_file.replace("\\", "/")
            try:
                resolved = candidate_path.resolve()
                if not resolved.is_relative_to(repo_root):
                    return None, {"title": title, "reason": "path_outside_repo", "detail": raw_file}
                norm_rel = resolved.relative_to(repo_root).as_posix()
                file_lines = resolved.read_text(encoding="utf-8", errors="replace").splitlines()
            except (OSError, RuntimeError, ValueError):
                return None, {"title": title, "reason": "file_not_found", "detail": raw_file}

        start_line, end_line = ev.get("start_line"), ev.get("end_line")
        if type(start_line) is not int or type(end_line) is not int:
            return None, {
                "title": title,
                "reason": "invalid_line_numbers",
                "detail": f"{field_name}[{idx}] requires integer start_line and end_line",
            }

        total_lines = len(file_lines)
        if start_line < 1 or end_line < start_line or end_line > total_lines:
            return None, {
                "title": title,
                "reason": "line_out_of_range",
                "detail": f"{norm_rel}:{start_line}-{end_line} outside file bounds (1..{total_lines})",
            }

        actual_slice = "\n".join(file_lines[start_line - 1 : end_line])
        strict_lines = bool(diff) or (end_line > start_line)
        if not snippet_matches(actual_slice, snippet, strict_lines=strict_lines):
            win_start = max(1, start_line - 15)
            win_end = min(total_lines, end_line + 15)
            nearby_slice = "\n".join(file_lines[win_start - 1 : win_end])
            hint = (
                f" (snippet found nearby in lines {win_start}-{win_end})"
                if normalize_ws(snippet) in normalize_ws(nearby_slice)
                else ""
            )
            return None, {
                "title": title,
                "reason": "snippet_mismatch",
                "detail": f"snippet not found in {norm_rel}:{start_line}-{end_line}{hint}",
            }

        entry: dict[str, Any] = {
            "file": norm_rel,
            "start_line": start_line,
            "end_line": end_line,
            "symbol": ev.get("symbol") or None,
            "snippet": actual_slice if diff else snippet.rstrip(),
        }
        if diff:
            entry["side"] = side
            changed_file = diff.files.get((side, norm_rel), {})
            in_diff = any(
                start_line <= end and start <= end_line
                for start, end in changed_file.get(f"{side}_ranges", [])
            )
            anchor = ev.get("change_kind", "line")
            if anchor == "path" and changed_file.get("status") == "R":
                entry["diff_anchor"] = "path"
            elif (
                anchor == "mode" and changed_file.get("old_path") and changed_file.get("new_path")
                and changed_file["old_mode"] != changed_file["new_mode"]
            ):
                entry["diff_anchor"] = "mode"
            elif anchor == "line":
                entry["diff_anchor"] = "line" if in_diff else None
            else:
                return None, {"title": title, "reason": "invalid_change_kind", "detail": norm_rel}
            entry["in_diff"] = in_diff
        verified.append(entry)
    return verified, None


def verify_defense(
    repo: Path,
    title: str,
    item: dict[str, Any],
    diff: DiffEvidence | None,
    *,
    required: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    raw_defense = item.get("defense")
    raw_counter = item.get("counter_evidence")
    if raw_defense is None and raw_counter is None:
        if required:
            return None, {
                "title": title,
                "reason": "missing_counter_evidence",
                "detail": "Dismissed finding requires defense.reason and verified counter_evidence.",
            }
        return None, None

    if raw_defense is None:
        defense_obj: dict[str, Any] = {"counter_evidence": raw_counter}
    elif isinstance(raw_defense, dict):
        defense_obj = dict(raw_defense)
        if raw_counter is not None and "counter_evidence" not in defense_obj:
            defense_obj["counter_evidence"] = raw_counter
    else:
        return None, {"title": title, "reason": "invalid_defense", "detail": "defense must be a JSON object"}

    reason = defense_obj.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return None, {
            "title": title,
            "reason": "missing_defense_reason",
            "detail": "defense requires a non-empty reason explaining why the claim is mitigated or uncertain.",
        }

    counter_in = defense_obj.get("counter_evidence")
    verified_counter: list[dict[str, Any]] = []
    if required or counter_in is not None:
        verified_list, err = verify_evidence_list(repo, title, counter_in, diff, field_name="counter_evidence")
        if err is not None:
            return None, err
        assert verified_list is not None
        verified_counter = verified_list

    cleaned_defense: dict[str, Any] = {
        "reason": reason.strip(),
        "counter_evidence": verified_counter,
    }
    basis = defense_obj.get("basis")
    if isinstance(basis, str) and basis.strip():
        cleaned_defense["basis"] = basis.strip()
    return cleaned_defense, None


def validate_finding(
    repo: Path,
    item: Any,
    min_confidence: float,
    diff: DiffEvidence | None = None,
    *,
    require_diff_anchor: bool = True,
    require_defense: bool = False,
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

    title = item["title"].strip()
    source = str(item.get("source") or "agent").lower()
    if source not in VALID_SOURCES:
        return None, {"title": title, "reason": "invalid_source", "detail": f"Unsupported source: {source}"}

    category = str(item.get("category") or "logic").lower()
    if category not in VALID_CATEGORIES:
        return None, {"title": title, "reason": "invalid_category", "detail": f"Unsupported category: {category}"}

    severity = str(item.get("severity") or "").lower()
    if severity not in VALID_SEVERITIES:
        return None, {"title": title, "reason": "invalid_severity", "detail": f"Unsupported severity: {severity}"}

    try:
        confidence = float(item.get("confidence", 0.0))
    except (TypeError, ValueError):
        return None, {"title": title, "reason": "invalid_confidence", "detail": "confidence must be numeric"}
    if not (0.0 <= confidence <= 1.0):
        return None, {"title": title, "reason": "invalid_confidence", "detail": f"confidence out of [0,1]: {confidence}"}
    if confidence < min_confidence and not require_defense:
        return None, {
            "title": title,
            "reason": "below_min_confidence",
            "detail": f"confidence {confidence:.2f} < min {min_confidence:.2f}",
        }

    verified_evidence, ev_err = verify_evidence_list(repo, title, item.get("evidence"), diff, field_name="evidence")
    if ev_err is not None:
        return None, ev_err
    assert verified_evidence is not None

    verified_defense, def_err = verify_defense(repo, title, item, diff, required=require_defense)
    if def_err is not None:
        return None, def_err

    cleaned: dict[str, Any] = {
        "source": source,
        "category": category,
        "severity": severity,
        "confidence": round(confidence, 3),
        "rule_id": item.get("rule_id") or None,
        "title": title,
        "description": item["description"].strip(),
        "trigger_path": item["trigger_path"].strip(),
        "evidence": verified_evidence,
        "suggestion": item["suggestion"].strip(),
        "patch_hint": item.get("patch_hint") or None,
    }
    if verified_defense is not None:
        cleaned["defense"] = verified_defense
    if isinstance(item.get("open_question"), str) and item["open_question"].strip():
        cleaned["open_question"] = item["open_question"].strip()

    if diff:
        reason = item.get("change_reason")
        if require_diff_anchor:
            if not isinstance(reason, str) or not reason.strip():
                return None, {
                    "title": title,
                    "reason": "missing_change_reason",
                    "detail": "Explain how the change introduced the issue.",
                }
            if not any(ev["diff_anchor"] for ev in verified_evidence):
                return None, {
                    "title": title,
                    "reason": "missing_changed_evidence",
                    "detail": "Include verified evidence of the line, rename, or mode change that causes the issue.",
                }
        if isinstance(reason, str) and reason.strip():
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


def sort_findings(findings: list[dict[str, Any]]) -> None:
    findings.sort(
        key=lambda f: (
            SEVERITY_RANK[f["severity"]],
            -f["confidence"],
            f["evidence"][0]["file"],
            f["evidence"][0]["start_line"],
        )
    )
