#!/usr/bin/env python3
"""Build a deterministic repository map, dependency graph, hotspots, and ReviewUnits.

Zero third-party dependencies (Python 3.10+ stdlib only).
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".review",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
    "out",
    "target",
    ".next",
    ".nuxt",
    "coverage",
}

IGNORE_FILE_PATTERNS = (
    "*.lock",
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "poetry.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.snap",
    "*.pb.go",
    "*_pb2.py",
    "*.generated.*",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.ico",
    "*.svg",
    "*.pdf",
    "*.zip",
    "*.tar",
    "*.gz",
    "*.woff",
    "*.woff2",
    "*.ttf",
    "*.exe",
    "*.dll",
    "*.so",
    "*.dylib",
    "*.pyc",
)

LANG_BY_EXT = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".inl": "cpp",
    ".ipp": "cpp",
    ".tpp": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".sql": "sql",
    ".sh": "shell",
    ".bash": "shell",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
}

CODE_LANGS = {
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
    "java",
    "kotlin",
    "c",
    "cpp",
    "csharp",
    "ruby",
    "php",
    "sql",
    "shell",
}

RISK_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "security": [
        re.compile(r"\b(subprocess|os\.system|execSync|child_process|eval|pickle\.loads|yaml\.load)\b"),
        re.compile(r"\b(jwt|oauth|auth|permission|tenant|rbac|acl|csrf|cors|password|secret|token|apikey|api_key)\b", re.IGNORECASE),
        re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b.*\b(FROM|INTO|SET|WHERE)\b", re.IGNORECASE),
        re.compile(r"\b(dangerouslySetInnerHTML|innerHTML|v-html|render_template_string|verify\s*=\s*False)\b"),
    ],
    "concurrency": [
        re.compile(r"\b(async\s+def|async\s+function|threading\.|multiprocessing\.|asyncio\.|sync\.Mutex|go\s+\w+\(|tokio::|Mutex|RwLock|Semaphore)\b"),
        re.compile(r"\b(transaction|atomic|FOR\s+UPDATE|idempotent|queue|consumer|worker|celery|kafka|redis)\b", re.IGNORECASE),
    ],
    "perf": [
        re.compile(r"\b(SELECT\s+\*|findAll|fetchall|read_bytes|readFileSync|re\.compile)\b"),
        re.compile(r"\b(cache|lru_cache|batch|pagination|cursor|bulk_create|executemany)\b", re.IGNORECASE),
    ],
    "entrypoint": [
        re.compile(r"@(app|router|bp|blueprint)\.(route|get|post|put|patch|delete|websocket)\b"),
        re.compile(r"\b(app|router)\.(get|post|put|patch|delete|use)\s*\("),
        re.compile(r"\b(http\.HandleFunc|http\.Handle|mux\.Handle|gin\.Default|Echo\(|argparse\.ArgumentParser|click\.command|typer\.Typer)\b"),
        re.compile(r"if\s+__name__\s*==\s*[\"']__main__[\"']\s*:"),
        re.compile(r"\bfunc\s+main\s*\("),
        re.compile(r"\bpublic\s+static\s+void\s+main\s*\("),
        re.compile(r"\bfn\s+main\s*\("),
    ],
}

JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+[\s\S]*?\s+from\s+|require\s*\(\s*)["']([^"']+)["']"""
)
QUOTED_INCLUDE_RE = re.compile(r'^\s*#\s*include\s*"([^"\r\n]+)"', re.MULTILINE)
NATIVE_MAIN_RE = re.compile(r'^\s*(?:int|auto)\s+main\s*\(', re.MULTILINE)
GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[.\w]+\s+)?"([^"]+)"\s*$', re.MULTILINE)
GO_IMPORT_BLOCK_RE = re.compile(r'import\s*\(([\s\S]*?)\)')
GO_IMPORT_PATH_RE = re.compile(r'"([^"]+)"')

SYMBOL_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "javascript": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", re.MULTILINE),
    ],
    "typescript": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)", re.MULTILINE),
        re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>", re.MULTILINE),
    ],
    "go": [
        re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\(", re.MULTILINE),
        re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b", re.MULTILINE),
    ],
    "rust": [
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)", re.MULTILINE),
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)", re.MULTILINE),
    ],
    "java": [
        re.compile(r"^\s*(?:public|private|protected)?\s*(?:static\s+)?(?:final\s+)?(?:abstract\s+)?(?:class|interface|enum|record)\s+([A-Za-z_]\w*)", re.MULTILINE),
    ],
    "kotlin": [
        re.compile(r"^\s*(?:data\s+|sealed\s+|open\s+|abstract\s+)?(?:class|interface|object)\s+([A-Za-z_]\w*)", re.MULTILINE),
        re.compile(r"^\s*(?:suspend\s+)?fun\s+([A-Za-z_]\w*)", re.MULTILINE),
    ],
    "c": [
        re.compile(r"^\s*(?:typedef\s+)?struct\s+([A-Za-z_]\w*)\b", re.MULTILINE),
        re.compile(r"^\s*(?:static\s+|inline\s+|extern\s+)*[A-Za-z_][\w\s\*]+?\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{", re.MULTILINE),
    ],
    "cpp": [
        re.compile(r"^\s*(?:class|struct|enum(?:\s+class)?|namespace)\s+([A-Za-z_]\w*)", re.MULTILINE),
        re.compile(r"^\s*(?:template\s*<[^>]*>\s*)?(?:static\s+|inline\s+|virtual\s+|constexpr\s+)*[A-Za-z_:][\w:\s\*&<>]+?\b([A-Za-z_~]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?\{", re.MULTILINE),
    ],
}

CONTROL_KEYWORDS = {"if", "for", "while", "switch", "catch", "sizeof", "alignof"}

RULE_FILE_MAP = {
    "logic": "references/rules-logic.md",
    "security": "references/rules-security.md",
    "concurrency": "references/rules-concurrency.md",
    "architecture": "references/rules-architecture.md",
    "perf": "references/rules-performance.md",
}


def should_ignore_relpath(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    if any(p in IGNORE_DIRS for p in parts[:-1]):
        return True
    name = parts[-1]
    return any(fnmatch.fnmatch(name, pat) for pat in IGNORE_FILE_PATTERNS)


def list_repo_files(repo: Path, max_files: int) -> list[str]:
    files: list[str] = []
    if (repo / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0:
                raw_items = proc.stdout.decode("utf-8", errors="replace").split("\x00")
                for item in raw_items:
                    if not item:
                        continue
                    rel = item.replace("\\", "/")
                    if should_ignore_relpath(rel):
                        continue
                    full = repo / rel
                    if full.is_file():
                        files.append(rel)
                return sorted(set(files))[:max_files]
        except (OSError, subprocess.SubprocessError):
            pass

    for root, dirs, filenames in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS)
        root_path = Path(root)
        for fname in sorted(filenames):
            full = root_path / fname
            if not full.is_file():
                continue
            rel = full.relative_to(repo).as_posix()
            if should_ignore_relpath(rel):
                continue
            files.append(rel)
            if len(files) >= max_files:
                return files
    return files


def get_git_churn(repo: Path, limit_commits: int = 200) -> Counter[str]:
    counts: Counter[str] = Counter()
    if not (repo / ".git").exists():
        return counts
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "log", f"-n{limit_commits}", "--format=", "--name-only"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                line = line.strip().replace("\\", "/")
                if line and not should_ignore_relpath(line):
                    counts[line] += 1
    except (OSError, subprocess.SubprocessError):
        pass
    return counts


def parse_python(rel: str, text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    raw_imports: list[str] = []
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError:
        return symbols, raw_imports

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(node.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                raw_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            if node.module:
                raw_imports.append(f"{prefix}{node.module}")
            else:
                for alias in node.names:
                    raw_imports.append(f"{prefix}{alias.name}")
    return symbols[:40], raw_imports


def parse_generic(lang: str, text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    for pat in SYMBOL_PATTERNS.get(lang, []):
        for m in pat.finditer(text):
            name = m.group(1)
            if name in CONTROL_KEYWORDS:
                continue
            if name not in symbols:
                symbols.append(name)
            if len(symbols) >= 40:
                break

    raw_imports: list[str] = []
    if lang in {"javascript", "typescript"}:
        raw_imports.extend(m.group(1) for m in JS_IMPORT_RE.finditer(text))
    elif lang == "go":
        raw_imports.extend(m.group(1) for m in GO_IMPORT_SINGLE_RE.finditer(text))
        for block in GO_IMPORT_BLOCK_RE.finditer(text):
            raw_imports.extend(m.group(1) for m in GO_IMPORT_PATH_RE.finditer(block.group(1)))
    elif lang in {"c", "cpp"}:
        raw_imports.extend(QUOTED_INCLUDE_RE.findall(text))
    return symbols, raw_imports


def resolve_python_import(importer: str, raw: str, all_files: set[str], module_index: dict[str, str]) -> str | None:
    if raw.startswith("."):
        dots = len(raw) - len(raw.lstrip("."))
        rest = raw[dots:]
        base_parts = importer.split("/")[:-1]
        up = dots - 1
        if up > len(base_parts):
            return None
        target_parts = base_parts[: len(base_parts) - up] if up > 0 else list(base_parts)
        if rest:
            target_parts.extend(rest.split("."))
        prefix = "/".join(target_parts)
        for cand in (f"{prefix}.py", f"{prefix}/__init__.py"):
            if cand in all_files and cand != importer:
                return cand
        return None
    if raw in module_index and module_index[raw] != importer:
        return module_index[raw]
    # Try parent package fallback (e.g. from pkg.mod import fn)
    parts = raw.split(".")
    for i in range(len(parts) - 1, 0, -1):
        sub = ".".join(parts[:i])
        if sub in module_index and module_index[sub] != importer:
            return module_index[sub]
    return None


def resolve_js_import(importer: str, raw: str, all_files: set[str]) -> str | None:
    if not raw.startswith("."):
        return None
    base_dir = Path(importer).parent
    joined = os.path.normpath((base_dir / raw).as_posix()).replace("\\", "/")
    candidates = [joined]
    for ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        candidates.append(f"{joined}{ext}")
        candidates.append(f"{joined}/index{ext}")
    for cand in candidates:
        if cand in all_files and cand != importer:
            return cand
    return None


def resolve_native_include(
    importer: str, include: str, all_files: set[str], header_by_name: dict[str, list[str]]
) -> str | None:
    rel_dir = posixpath.dirname(importer)
    candidates = [
        posixpath.normpath(posixpath.join(rel_dir, include)),
        posixpath.normpath(include),
        posixpath.normpath(posixpath.join("include", include)),
        posixpath.normpath(posixpath.join("inc", include)),
        posixpath.normpath(posixpath.join("src", include)),
    ]
    for cand in candidates:
        if cand in all_files and cand != importer:
            return cand
    matches = [p for p in header_by_name.get(posixpath.basename(include), []) if p != importer]
    if len(matches) == 1:
        return matches[0]
    return None


def build_python_module_index(files: list[str]) -> dict[str, str]:
    index: dict[str, str] = {}
    for rel in files:
        if not rel.endswith(".py"):
            continue
        no_ext = rel[:-3]
        parts = no_ext.split("/")
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if not parts:
            continue
        # Register full path and suffix after src/ if present
        index[".".join(parts)] = rel
        if parts[0] == "src" and len(parts) > 1:
            index[".".join(parts[1:])] = rel
    return index


def find_cycles(graph: dict[str, list[str]], max_cycles: int = 12) -> list[list[str]]:
    cycles: list[list[str]] = []
    seen_keys: set[tuple[str, ...]] = set()
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
    stack: list[str] = []

    def canonical(cyc: list[str]) -> tuple[str, ...]:
        min_idx = min(range(len(cyc)), key=lambda i: cyc[i])
        return tuple(cyc[min_idx:] + cyc[:min_idx])

    def dfs(node: str) -> None:
        if len(cycles) >= max_cycles:
            return
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cyc = stack[idx:]
                if len(cyc) >= 2:
                    key = canonical(cyc)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        cycles.append(cyc + [cyc[0]])
                        if len(cycles) >= max_cycles:
                            break
            elif st == 0:
                dfs(nxt)
                if len(cycles) >= max_cycles:
                    break
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            dfs(node)
            if len(cycles) >= max_cycles:
                break
    return cycles


def unit_key_for_file(rel: str) -> str:
    parts = rel.split("/")
    if len(parts) == 1:
        return "."
    if len(parts) >= 3 and parts[0] in {"src", "lib", "app", "apps", "packages", "services", "internal", "cmd", "pkg"}:
        return "/".join(parts[:2])
    return parts[0]


def matches_scope(rel: str, scopes: list[str]) -> bool:
    if not scopes:
        return True
    norm_rel = rel.strip("/")
    for raw in scopes:
        s = raw.replace("\\", "/").strip("/")
        if s in ("", "."):
            return True
        if norm_rel == s or norm_rel.startswith(s + "/"):
            return True
    return False


def analyze_repo(repo: Path, scopes: list[str], max_files: int, max_file_bytes: int) -> dict[str, Any]:
    listed = list_repo_files(repo, max_files=max_files + 1)
    all_files = listed[:max_files]
    all_file_set = set(all_files)
    py_index = build_python_module_index(all_files)
    header_by_name: dict[str, list[str]] = defaultdict(list)
    for rel in all_files:
        if Path(rel).suffix.lower() in {".h", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".tpp"}:
            header_by_name[posixpath.basename(rel)].append(rel)
    churn = get_git_churn(repo)

    file_infos: dict[str, dict[str, Any]] = {}
    lang_counts: Counter[str] = Counter()
    dep_graph: dict[str, list[str]] = {}
    rev_graph: dict[str, list[str]] = defaultdict(list)

    for rel in all_files:
        full = repo / rel
        ext = full.suffix.lower()
        lang = LANG_BY_EXT.get(ext, "other")
        lang_counts[lang] += 1
        try:
            size = full.stat().st_size
        except OSError:
            continue

        info: dict[str, Any] = {
            "path": rel,
            "lang": lang,
            "size_bytes": size,
            "lines": 0,
            "churn": churn.get(rel, 0),
            "symbols": [],
            "imports": [],
            "risk_tags": [],
            "is_entrypoint": False,
        }

        if lang in CODE_LANGS and size <= max_file_bytes:
            try:
                text = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            info["lines"] = text.count("\n") + (1 if text else 0)

            if lang == "python":
                symbols, raw_imports = parse_python(rel, text)
                deps = {
                    d
                    for r in raw_imports
                    if (d := resolve_python_import(rel, r, all_file_set, py_index)) is not None
                }
            else:
                symbols, raw_imports = parse_generic(lang, text)
                deps = set()
                if lang in {"javascript", "typescript"}:
                    deps = {
                        d
                        for r in raw_imports
                        if (d := resolve_js_import(rel, r, all_file_set)) is not None
                    }
                elif lang in {"c", "cpp"}:
                    for include in raw_imports:
                        resolved = resolve_native_include(rel, include, all_file_set, header_by_name)
                        if resolved is not None:
                            deps.add(resolved)
            info["symbols"] = symbols
            info["imports"] = sorted(deps)

            tags: list[str] = []
            for tag, patterns in RISK_PATTERNS.items():
                if any(p.search(text) for p in patterns):
                    tags.append(tag)
            if "entrypoint" in tags:
                info["is_entrypoint"] = True
                tags.remove("entrypoint")
            if lang in {"c", "cpp"} and NATIVE_MAIN_RE.search(text):
                info["is_entrypoint"] = True
            info["risk_tags"] = tags
            dep_graph[rel] = sorted(deps)
            for dep in deps:
                rev_graph[dep].append(rel)
        else:
            dep_graph[rel] = []

        file_infos[rel] = info

    # Calculate fan-in/fan-out and risk score
    for rel, info in file_infos.items():
        fan_in = len(set(rev_graph.get(rel, [])))
        fan_out = len(info["imports"])
        info["fan_in"] = fan_in
        info["fan_out"] = fan_out
        score = 0.0
        score += min(info["churn"], 20) * 0.6
        score += min(fan_in, 15) * 0.9
        score += len(info["risk_tags"]) * 2.0
        score += 2.5 if info["is_entrypoint"] else 0.0
        score += min(info["lines"] / 400.0, 2.0)
        info["risk_score"] = round(score, 2)

    cycles = find_cycles(dep_graph)
    scoped_files = [r for r in all_files if r in file_infos and matches_scope(r, scopes)]
    scoped_code = [file_infos[r] for r in scoped_files if file_infos[r]["lang"] in CODE_LANGS]

    entrypoints = [
        info["path"]
        for info in sorted(scoped_code, key=lambda x: (-x["risk_score"], x["path"]))
        if info["is_entrypoint"]
    ]
    hotspots = [
        {
            "path": info["path"],
            "lang": info["lang"],
            "lines": info["lines"],
            "churn": info["churn"],
            "fan_in": info["fan_in"],
            "fan_out": info["fan_out"],
            "risk_tags": info["risk_tags"],
            "is_entrypoint": info["is_entrypoint"],
            "risk_score": info["risk_score"],
        }
        for info in sorted(scoped_code, key=lambda x: (-x["risk_score"], x["path"]))[:20]
    ]

    # Group into ReviewUnits
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for info in scoped_code:
        grouped[unit_key_for_file(info["path"])].append(info)

    review_units: list[dict[str, Any]] = []
    for idx, (ukey, items) in enumerate(
        sorted(grouped.items(), key=lambda kv: (-sum(i["risk_score"] for i in kv[1]), kv[0])),
        start=1,
    ):
        unit_files = {i["path"] for i in items}
        context_files: set[str] = set()
        tags: set[str] = {"logic"}
        for item in items:
            tags.update(item["risk_tags"])
            for dep in item["imports"]:
                if dep not in unit_files:
                    context_files.add(dep)
            for caller in rev_graph.get(item["path"], []):
                if caller not in unit_files:
                    context_files.add(caller)
        if len(grouped) > 1 or cycles:
            tags.add("architecture")
        entry_files = [i["path"] for i in sorted(items, key=lambda x: (-x["risk_score"], x["path"]))[:8]]
        total_score = round(sum(i["risk_score"] for i in items), 2)
        review_units.append(
            {
                "id": f"unit-{idx}",
                "name": ukey,
                "file_count": len(items),
                "total_lines": sum(i["lines"] for i in items),
                "risk_score": total_score,
                "files": sorted(unit_files),
                "entry_files": entry_files,
                "context_files": sorted(context_files)[:15],
                "suggested_rules": [RULE_FILE_MAP[t] for t in sorted(tags) if t in RULE_FILE_MAP],
            }
        )

    # Module-level dependency edges
    mod_edges: set[tuple[str, str]] = set()
    for src, deps in dep_graph.items():
        if src not in file_infos or file_infos[src]["lang"] not in CODE_LANGS:
            continue
        sm = unit_key_for_file(src)
        for dst in deps:
            dm = unit_key_for_file(dst)
            if sm != dm:
                mod_edges.add((sm, dm))

    return {
        "repo": repo.as_posix(),
        "scopes": scopes or ["."],
        "stats": {
            "total_files": len(all_files),
            "inventory_truncated": len(listed) > max_files,
            "scoped_code_files": len(scoped_code),
            "languages": dict(lang_counts.most_common()),
            "dependency_edges": sum(len(v) for v in dep_graph.values()),
            "dependency_cycles_count": len(cycles),
        },
        "entrypoints": entrypoints[:30],
        "hotspots": hotspots,
        "dependency_cycles": cycles,
        "module_dependencies": [{"from": a, "to": b} for a, b in sorted(mod_edges)],
        "review_units": review_units,
    }


def to_markdown(data: dict[str, Any]) -> str:
    stats = data["stats"]
    lines = [
        "# Repository Map",
        "",
        f"- **Repo**: `{data['repo']}`",
        f"- **Scope**: {', '.join(f'`{s}`' for s in data['scopes'])}",
        f"- **Files**: {stats['total_files']} total / {stats['scoped_code_files']} scoped code files",
        f"- **Languages**: {', '.join(f'{k} ({v})' for k, v in stats['languages'].items()) or 'none'}",
        f"- **Dependency edges**: {stats['dependency_edges']} | **Cycles**: {stats['dependency_cycles_count']}",
        "",
        "## Review Units (by Risk Score)",
        "",
        "| ID | Module | Files | Lines | Risk | Suggested Rules |",
        "| :--- | :--- | ---: | ---: | ---: | :--- |",
    ]
    for unit in data["review_units"]:
        rules = ", ".join(Path(r).stem for r in unit["suggested_rules"])
        lines.append(
            f"| {unit['id']} | `{unit['name']}` | {unit['file_count']} | {unit['total_lines']} | {unit['risk_score']} | {rules} |"
        )
    if stats["inventory_truncated"]:
        lines.extend(["", "File inventory reached the scan limit. Increase `--max-files` to expand the map."])
    if data["entrypoints"]:
        lines.extend(["", "## Entrypoints", ""])
        for ep in data["entrypoints"][:15]:
            lines.append(f"- `{ep}`")
    if data["dependency_cycles"]:
        lines.extend(["", "## Dependency Cycles", ""])
        for cyc in data["dependency_cycles"]:
            lines.append("- " + " -> ".join(f"`{n}`" for n in cyc))
    if data["hotspots"]:
        lines.extend(["", "## Top Hotspots", ""])
        for h in data["hotspots"][:10]:
            tags = ", ".join(h["risk_tags"]) or "-"
            lines.append(
                f"- `{h['path']}` (score={h['risk_score']}, churn={h['churn']}, fan_in={h['fan_in']}, tags={tags})"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a deterministic repository map and ReviewUnits.")
    parser.add_argument("--repo", default=".", help="Path to target repository")
    parser.add_argument("--scope", action="append", default=[], help="Restrict ReviewUnits/hotspots to relative path(s)")
    parser.add_argument("--max-files", type=int, default=3000, help="Maximum files to scan")
    parser.add_argument("--max-file-bytes", type=int, default=512_000, help="Skip parsing files larger than this")
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    parser.add_argument("--out", help="Write output to file instead of stdout")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    if not repo.is_dir():
        print(f"error: repository directory not found: {repo}", file=sys.stderr)
        return 2

    data = analyze_repo(repo, scopes=args.scope, max_files=args.max_files, max_file_bytes=args.max_file_bytes)
    rendered = to_markdown(data) if args.format == "markdown" else json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
