"""Read-only Git, path containment, and JSON I/O helpers."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from .constants import STANDARD_FILE_NAMES


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def is_repo_path(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        bool(value)
        and not path.is_absolute()
        and ".." not in path.parts
        and path.as_posix() == value
        and "\0" not in value
    )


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


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def discover_base_standards(
    repo: Path,
    base_commit: str | None,
    changed_paths: list[str],
    *,
    limit: int = 20,
) -> list[str]:
    """Locate repository-root, ancestor-directory, and (in full mode) scoped project standard files."""
    if base_commit:
        tree = [
            p
            for p in git(repo, "ls-tree", "-r", "--name-only", "-z", base_commit)
            .decode("utf-8", errors="replace")
            .split("\0")
            if p
        ]
    else:
        tree = []
        for root, dirs, filenames in os.walk(repo):
            dirs[:] = [d for d in dirs if d not in {".git", ".review", "node_modules", ".venv", "venv", "dist", "build"}]
            for fn in filenames:
                rel = (Path(root) / fn).relative_to(repo).as_posix()
                tree.append(rel)

    ancestor_dirs = {PurePosixPath(".")}
    normalized_scopes: list[str] = []
    for path in changed_paths:
        norm = path.replace("\\", "/").strip("/")
        if not norm or norm == ".":
            if base_commit is None:
                normalized_scopes.append(".")
            continue
        p = PurePosixPath(norm)
        ancestor_dirs.update(p.parents)
        if base_commit is None:
            ancestor_dirs.add(p)
            normalized_scopes.append(norm)

    def _matches(rel: str) -> bool:
        posix = PurePosixPath(rel)
        if posix.name not in STANDARD_FILE_NAMES:
            return False
        if posix.parent in ancestor_dirs:
            return True
        if base_commit is None:
            if not normalized_scopes or "." in normalized_scopes:
                return True
            return any(rel == s or rel.startswith(s + "/") for s in normalized_scopes)
        return False

    matches = [p for p in tree if _matches(p)]
    matches.sort(key=lambda p: (len(PurePosixPath(p).parts), p))
    return matches[:limit]
