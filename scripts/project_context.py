#!/usr/bin/env python3
"""Collect native build and include clues from the pinned MR commits."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path, PurePosixPath

from diff_context import build_context, git

HEADERS = {".h", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".tpp"}
BUILD_NAMES = {"Android.bp", "Android.mk", "Application.mk", "CMakeLists.txt", "Makefile",
               "common.mk", "qconfig.mk", "compile_commands.json"}
PLATFORM_MARKERS = {
    "qnx": re.compile(r"__QNXNTO__|sys/neutrino\.h|\bqcc\b|CMAKE_SYSTEM_NAME\s+QNX"),
    "android": re.compile(r"__ANDROID__|\bandroid-ndk\b|\bjni\.h\b|\blibbinder(?:_ndk)?\b"),
}


def include_candidates(repo: Path, commit: str, header: str) -> list[str]:
    name = PurePosixPath(header).name
    escaped = re.sub(r"([.\[\]\\*+?{}()^$|])", r"\\\1", name)
    pattern = r'^[[:space:]]*#[[:space:]]*include[[:space:]]*[<"]([^>"]*/)?' + escaped + r'[>"]'
    try:
        result = git(repo, "grep", "-I", "-l", "-z", "-E", "-e", pattern, commit, "--")
    except ValueError as exc:
        if str(exc):
            raise
        return []
    return sorted(path.partition(":")[2] for path in result.decode("utf-8").split("\0") if path)


def compilation_variants(raw: bytes, sources: set[str]) -> list[dict]:
    entries = json.loads(raw)
    if not isinstance(entries, list):
        raise ValueError("expected a JSON compilation database array")
    variants = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("file"), str):
            continue
        file = entry["file"].replace("\\", "/").removeprefix("./")
        matches = {path for path in sources if file == path or file.endswith("/" + path)}
        if len(matches) != 1:
            continue
        argv = entry.get("arguments")
        if argv is None and isinstance(entry.get("command"), str):
            argv = shlex.split(entry["command"], posix=False)
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            continue
        flags: dict[str, list[str]] = {"defines": [], "include_paths": [], "target_flags": []}
        for index, arg in enumerate(argv):
            for prefix, key in (("-D", "defines"), ("-I", "include_paths"), ("-isystem", "include_paths"),
                                ("--target", "target_flags"), ("-std=", "target_flags")):
                if arg.startswith(prefix):
                    value = arg[len(prefix):].lstrip("=")
                    if not value and index + 1 < len(argv):
                        value = argv[index + 1]
                    if value:
                        flags[key].append(value)
                    break
        variant = {"file": next(iter(matches)), **flags}
        if variant not in variants:
            variants.append(variant)
    return variants


def side_context(repo: Path, commit: str, paths: set[str], limit: int) -> dict:
    headers = sorted(path for path in paths if PurePosixPath(path).suffix.lower() in HEADERS)
    includes = {}
    relevant = set(paths)
    for header in headers[:limit]:
        callers = include_candidates(repo, commit, header)
        includes[header] = {"files": callers[:limit], "count": len(callers)}
        relevant.update(callers)
    tree = git(repo, "ls-tree", "-r", "--name-only", "-z", commit).decode("utf-8").split("\0")
    configs = [p for p in tree if PurePosixPath(p).name in BUILD_NAMES or p.endswith(".cmake")]
    parents = {parent for path in relevant for parent in PurePosixPath(path).parents}
    configs.sort(key=lambda path: (path not in paths, PurePosixPath(path).parent not in parents, path))
    platforms: dict[str, list[str]] = {}
    databases = {}
    limitations = []
    if len(headers) > limit or len(configs) > limit or any(row["count"] > limit for row in includes.values()):
        limitations.append("inventory_truncated")
    inspect = list(dict.fromkeys([*configs[:limit], *sorted(paths)]))
    if len(inspect) > limit * 2:
        limitations.append("content_scan_truncated")
    for path in inspect[:limit * 2]:
        if git(repo, "cat-file", "-t", f"{commit}:{path}").strip() != b"blob":
            continue
        if int(git(repo, "cat-file", "-s", f"{commit}:{path}")) > 2 * 1024 * 1024:
            limitations.append(f"file_too_large: {path}")
            continue
        content = git(repo, "show", f"{commit}:{path}")
        name = PurePosixPath(path).name
        if name == "compile_commands.json":
            try:
                variants = compilation_variants(content, relevant)
                databases[path] = variants[:limit]
                if len(variants) > limit:
                    limitations.append(f"compilation_variants_truncated: {path}")
            except ValueError:
                limitations.append(f"unreadable_compilation_database: {path}")
            continue
        view = content.decode("utf-8", errors="replace")
        for platform, regex in PLATFORM_MARKERS.items():
            if regex.search(view) or (platform == "android" and name in {"Android.bp", "Android.mk"}):
                platforms.setdefault(platform, []).append(path)
    return {"build_files": configs[:limit], "platform_hints": platforms,
            "include_candidates": includes, "compilation_variants": databases, "limitations": limitations}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--diff-context", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    repo = Path(args.repo)
    try:
        supplied = json.loads(args.diff_context.read_text(encoding="utf-8-sig"))
        diff = build_context(repo, supplied["base"], supplied["head"], exact_base=True)
        if supplied["diff_id"] != diff["diff_id"]:
            raise ValueError("diff context does not match the pinned commits")
        result = {key: diff[key] for key in ("base", "head", "diff_id")}
        for side, commit_key in (("old", "base"), ("new", "head")):
            mode_key = "old_mode" if side == "old" else "new_mode"
            paths = {item[f"{side}_path"] for item in diff["files"]
                     if item[f"{side}_path"] and item[mode_key].startswith("100")}
            result[side] = side_context(repo, diff[commit_key], paths, args.limit)
        output = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(output, encoding="utf-8")
        else:
            sys.stdout.write(output)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
