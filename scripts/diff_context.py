#!/usr/bin/env python3
"""Capture a commit-to-commit review diff without changing the checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from review_core.constants import (
    CONCURRENCY_PATTERNS,
    ERROR_HANDLING_PATTERNS,
    HEADER_SUFFIXES,
    MAX_PATCH_BYTES,
    NATIVE_BUILD_NAMES,
    NATIVE_INTERFACE_SUFFIXES,
    NATIVE_SUFFIXES,
    PATH_CONCURRENCY_RE,
    PATH_SECURITY_RE,
    PATH_TBOX_RE,
    PREPROCESSOR_RE,
    SECURITY_PATTERNS,
    TBOX_PATTERNS,
    is_build_file,
    is_native_path,
    is_test_path,
)
from review_core.git_io import git, resolve_commit, write_json

HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PATCH_HEADER = re.compile(rb"(?m)^diff --git ")
DIFF_OPTIONS = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
    "--ignore-submodules=none", "--find-renames=50%",
)

SHARED_HEADER_SUFFIXES = HEADER_SUFFIXES | NATIVE_INTERFACE_SUFFIXES
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".txt", ".adoc"}

RULE_MAP = {
    "security": "references/rules-security.md",
    "concurrency": "references/rules-concurrency.md",
    "error_handling": "references/rules-logic.md",
    "native_platform": "references/platform-detection.md",
    "shared_header": "references/embedded-c-cpp.md",
    "tbox_state": "references/domain-tbox.md",
}


def changed_ranges(patch: bytes) -> tuple[list[list[int]], list[list[int]]]:
    """Return inclusive old/new line ranges, excluding hunk context."""
    old_ranges: list[list[int]] = []
    new_ranges: list[list[int]] = []
    old_line = new_line = old_remaining = new_remaining = 0
    for line in patch.split(b"\n"):
        match = HUNK.match(line)
        if match:
            old_line, old_remaining, new_line, new_remaining = (
                int(value or b"1") for value in match.groups()
            )
            continue
        if line[:1] == b"-" and old_remaining:
            if old_ranges and old_ranges[-1][1] == old_line - 1:
                old_ranges[-1][1] = old_line
            else:
                old_ranges.append([old_line, old_line])
            old_line += 1
            old_remaining -= 1
        elif line[:1] == b"+" and new_remaining:
            if new_ranges and new_ranges[-1][1] == new_line - 1:
                new_ranges[-1][1] = new_line
            else:
                new_ranges.append([new_line, new_line])
            new_line += 1
            new_remaining -= 1
        elif line[:1] == b" " and old_remaining and new_remaining:
            old_line += 1
            new_line += 1
            old_remaining -= 1
            new_remaining -= 1
    return old_ranges, new_ranges


def analyze_file_risk(item: dict[str, Any], patch_text: str) -> dict[str, Any]:
    path = item["new_path"] or item["old_path"] or ""
    posix = PurePosixPath(path)
    test_file = is_test_path(path)
    signals: list[str] = []

    if item["status"] in {"D", "R", "T"} or (
        item["old_path"] and item["new_path"] and item["old_mode"] != item["new_mode"]
    ):
        signals.append("deletion_or_rename")

    native = is_native_path(path)
    if native:
        signals.append("native_platform")
    if posix.suffix in SHARED_HEADER_SUFFIXES or is_build_file(path) or (native and PREPROCESSOR_RE.search(patch_text)):
        signals.append("shared_header")

    is_doc = posix.suffix.lower() in DOC_SUFFIXES
    if not is_doc:
        changed_lines = "\n".join(
            line[1:]
            for line in patch_text.splitlines()
            if (line.startswith("+") and not line.startswith("+++ "))
            or (line.startswith("-") and not line.startswith("--- "))
        )

        if PATH_SECURITY_RE.search(path) or any(p.search(changed_lines) for p in SECURITY_PATTERNS):
            signals.append("security")
        if PATH_CONCURRENCY_RE.search(path) or any(p.search(changed_lines) for p in CONCURRENCY_PATTERNS):
            signals.append("concurrency")
        if PATH_TBOX_RE.search(path) or any(p.search(changed_lines) for p in TBOX_PATTERNS):
            signals.append("tbox_state")
        if any(p.search(changed_lines) for p in ERROR_HANDLING_PATTERNS):
            signals.append("error_handling")

    weights = {
        "security": 3.5,
        "concurrency": 3.0,
        "shared_header": 3.0,
        "tbox_state": 3.0,
        "native_platform": 1.5,
        "error_handling": 1.5,
        "deletion_or_rename": 1.5,
    }
    churn = item["additions"] + item["deletions"]
    score = sum(weights.get(sig, 1.0) for sig in signals) + min(churn / 30.0, 3.0)
    if test_file:
        score -= 2.5
    return {
        "is_test": test_file,
        "risk_signals": sorted(set(signals)),
        "risk_score": round(max(score, 0.1), 2),
    }


def summarize_triage(files: list[dict[str, Any]]) -> dict[str, Any]:
    non_test = [f for f in files if not f.get("is_test")]
    triggers: set[str] = set()
    rules: set[str] = {"references/rules-logic.md"}

    for f in non_test:
        sigs = set(f.get("risk_signals") or [])
        for sig in sigs:
            if sig in RULE_MAP:
                rules.add(RULE_MAP[sig])
        if "security" in sigs:
            triggers.add("security_boundary")
        if "concurrency" in sigs:
            triggers.add("concurrency_or_ipc")
        if "shared_header" in sigs:
            triggers.add("shared_header_or_build")
        if "tbox_state" in sigs:
            triggers.add("tbox_state_or_power")

    reviewable = [f for f in non_test if not f.get("skipped")]
    total_churn = sum(f["additions"] + f["deletions"] for f in non_test)
    if len(reviewable) >= 4 and total_churn >= 120:
        triggers.add("multi_file_large_diff")

    max_score = max((f.get("risk_score", 0.0) for f in non_test), default=0.0)
    if triggers - {"multi_file_large_diff"} or max_score >= 6.0 or total_churn >= 300:
        risk_level = "high"
    elif max_score >= 2.5 or any("native_platform" in (f.get("risk_signals") or []) for f in non_test):
        risk_level = "medium"
    else:
        risk_level = "low"

    has_code_target = any(f.get("skipped") not in {"binary", "submodule"} for f in non_test)
    adversarial_recommended = bool(triggers) and has_code_target
    if adversarial_recommended:
        rules.add("references/adversarial-review.md")

    order = [
        f["new_path"] or f["old_path"]
        for f in sorted(files, key=lambda x: (-x.get("risk_score", 0.0), x["new_path"] or x["old_path"] or ""))
        if not f.get("skipped")
    ]
    return {
        "risk_level": risk_level,
        "adversarial_recommended": adversarial_recommended,
        "adversarial_triggers": sorted(triggers),
        "recommended_rules": sorted(rules),
        "review_order": order,
    }


def extract_file_patch(
    repo: Path,
    base: str,
    head: str,
    path: str,
    *,
    old_path: str | None = None,
    exact_base: bool = False,
    offset: int = 0,
    max_bytes: int = 65536,
) -> dict[str, Any]:
    if offset < 0 or max_bytes < 1:
        raise ValueError("--offset must be >= 0 and --max-bytes must be positive")
    target = resolve_commit(repo, base)
    head_commit = resolve_commit(repo, head)
    base_commit = target
    if not exact_base:
        bases = git(repo, "merge-base", "--all", target, head_commit).decode("ascii").splitlines()
        if len(bases) != 1:
            raise ValueError("Multiple merge bases. Supply the provider's diff base with --exact-base.")
        base_commit = bases[0]
    pathspecs = [old_path, path] if old_path and old_path != path else [path]
    patch_bytes = git(
        repo, "diff", "--patch", "--unified=0", "--submodule=short",
        "--output-indicator-new=+", "--output-indicator-old=-", "--output-indicator-context= ",
        *DIFF_OPTIONS, base_commit, head_commit, "--", *pathspecs,
    )
    total_bytes = len(patch_bytes)
    end = min(offset + max_bytes, total_bytes)
    if end < total_bytes and end > offset:
        aligned = end
        while aligned > offset and (patch_bytes[aligned] & 0xC0) == 0x80:
            aligned -= 1
        if aligned > offset:
            end = aligned
    chunk = patch_bytes[offset:end]
    return {
        "base": base_commit,
        "head": head_commit,
        "path": path,
        "offset": offset,
        "max_bytes": max_bytes,
        "total_bytes": total_bytes,
        "has_more": offset + len(chunk) < total_bytes,
        "next_offset": offset + len(chunk) if offset + len(chunk) < total_bytes else None,
        "patch": chunk.decode("utf-8", errors="replace"),
    }


def build_context(repo: Path, base: str, head: str = "HEAD", *, exact_base: bool = False) -> dict[str, Any]:
    target = resolve_commit(repo, base)
    head_commit = resolve_commit(repo, head)
    base_commit = target
    if not exact_base:
        bases = git(repo, "merge-base", "--all", target, head_commit).decode("ascii").splitlines()
        if len(bases) != 1:
            raise ValueError("Multiple merge bases. Supply the provider's diff base with --exact-base.")
        base_commit = bases[0]

    diff_args = (*DIFF_OPTIONS, base_commit, head_commit, "--")
    raw = git(repo, "diff", "--raw", "-z", *diff_args).split(b"\0")
    patch = git(
        repo, "diff", "--patch", "--unified=0", "--submodule=short",
        "--output-indicator-new=+", "--output-indicator-old=-", "--output-indicator-context= ",
        *diff_args,
    )
    offsets = [match.start() for match in PATCH_HEADER.finditer(patch)] + [len(patch)]
    entries = iter(raw[:-1])
    files = []
    for record in entries:
        old_mode, new_mode, _, _, code = record[1:].decode("ascii").split()
        status = code[0]
        path = next(entries).decode("utf-8")
        new_path = next(entries).decode("utf-8") if status in {"R", "C"} else path
        files.append({
            "status": status,
            "old_path": None if status == "A" else path,
            "new_path": None if status == "D" else new_path,
            "old_mode": old_mode,
            "new_mode": new_mode,
        })
    if sum(2 if item["status"] == "T" else 1 for item in files) != len(offsets) - 1:
        raise ValueError("Git returned mismatched raw and patch file counts.")

    core_files = []
    index = 0
    for item in files:
        next_index = index + (2 if item["status"] == "T" else 1)
        file_patch = patch[offsets[index]:offsets[next_index]]
        index = next_index
        old_ranges, new_ranges = changed_ranges(file_patch)
        item["old_ranges"] = old_ranges
        item["new_ranges"] = new_ranges
        item["deletions"] = sum(end - start + 1 for start, end in old_ranges)
        item["additions"] = sum(end - start + 1 for start, end in new_ranges)
        skipped = None
        if "160000" in (item["old_mode"], item["new_mode"]):
            skipped = "submodule"
        elif re.search(rb"(?m)^Binary files .* differ$", file_patch):
            skipped = "binary"
        elif len(file_patch) > MAX_PATCH_BYTES:
            skipped = "patch_too_large"
        item["skipped"] = skipped
        item["patch"] = None if skipped else file_patch.decode("utf-8", errors="replace")
        core_files.append(dict(item))

        item["patch_bytes"] = len(file_patch)
        sample_text = "" if skipped in {"submodule", "binary"} else file_patch[:MAX_PATCH_BYTES].decode("utf-8", errors="replace")
        item.update(analyze_file_risk(item, sample_text))

    comparison = {
        "base": base_commit,
        "head": head_commit,
        "files": core_files,
        "additions": sum(item["additions"] for item in core_files),
        "deletions": sum(item["deletions"] for item in core_files),
    }
    canonical = json.dumps(comparison, sort_keys=True, separators=(",", ":"))
    return {
        "base": base_commit,
        "head": head_commit,
        "files": files,
        "additions": comparison["additions"],
        "deletions": comparison["deletions"],
        "target": target,
        "diff_id": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "triage": summarize_triage(files),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Target Git repository")
    parser.add_argument("--base", required=True, help="MR target ref or comparison base")
    parser.add_argument("--head", default="HEAD", help="MR source ref or commit")
    parser.add_argument("--exact-base", action="store_true", help="Use --base directly instead of its merge base with --head")
    parser.add_argument("--extract-patch", help="Extract a chunked patch for a single path (useful for patch_too_large files)")
    parser.add_argument("--old-path", help="Optional old path for --extract-patch when the file was renamed")
    parser.add_argument("--offset", type=int, default=0, help="Byte offset for --extract-patch")
    parser.add_argument("--max-bytes", type=int, default=65536, help="Maximum bytes to return for --extract-patch")
    parser.add_argument("--out", help="Write diff context JSON to this path")
    args = parser.parse_args(argv)
    try:
        if args.extract_patch:
            context = extract_file_patch(
                Path(args.repo), args.base, args.head, args.extract_patch,
                old_path=args.old_path, exact_base=args.exact_base, offset=args.offset, max_bytes=args.max_bytes,
            )
        else:
            context = build_context(Path(args.repo), args.base, args.head, exact_base=args.exact_base)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out:
        write_json(Path(args.out), context)
    else:
        print(json.dumps(context, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "MAX_PATCH_BYTES",
    "NATIVE_BUILD_NAMES",
    "NATIVE_SUFFIXES",
    "analyze_file_risk",
    "build_context",
    "changed_ranges",
    "extract_file_patch",
    "git",
    "is_test_path",
    "main",
    "resolve_commit",
    "summarize_triage",
]

if __name__ == "__main__":
    raise SystemExit(main())
