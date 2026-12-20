#!/usr/bin/env python3
"""Capture a commit-to-commit review diff without changing the checkout."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
PATCH_HEADER = re.compile(rb"(?m)^diff --git ")
DIFF_OPTIONS = (
    "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
    "--ignore-submodules=none", "--find-renames=50%",
)
MAX_PATCH_BYTES = 128 * 1024


def git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", str(repo), *args],
        capture_output=True,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
    )
    if result.returncode:
        raise ValueError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def resolve_commit(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode("ascii").strip()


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

    index = 0
    for item in files:
        # Git emits separate deletion and addition patches for a type change.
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

    comparison = {
        "base": base_commit,
        "head": head_commit,
        "files": files,
        "additions": sum(item["additions"] for item in files),
        "deletions": sum(item["deletions"] for item in files),
    }
    # The target ref can move independently of the actual comparison.
    canonical = json.dumps(comparison, sort_keys=True, separators=(",", ":"))
    return {**comparison, "target": target, "diff_id": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Target Git repository")
    parser.add_argument("--base", required=True, help="MR target ref or comparison base")
    parser.add_argument("--head", default="HEAD", help="MR source ref or commit")
    parser.add_argument("--exact-base", action="store_true", help="Use --base directly instead of its merge base with --head")
    parser.add_argument("--out", help="Write diff context JSON to this path")
    args = parser.parse_args(argv)
    try:
        context = build_context(Path(args.repo), args.base, args.head, exact_base=args.exact_base)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    rendered = json.dumps(context, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        output = Path(args.out)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
