"""Single source of truth for constants, file classifiers, and risk patterns."""

from __future__ import annotations

import re
from pathlib import PurePosixPath

SKILL_VERSION = "0.7.0"
MAX_PATCH_BYTES = 128 * 1024

VALID_SOURCES = {"agent", "static", "arch", "red", "adversarial"}
VALID_CATEGORIES = {"logic", "security", "concurrency", "perf", "arch", "spec", "static"}
VALID_SEVERITIES = {"critical", "high", "medium", "low"}
VALID_DISPOSITIONS = {"confirmed", "dismissed", "uncertain"}
VALID_ATTRIBUTIONS = {"introduced", "preexisting", "uncertain"}
SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
DIFF_ID_FIELDS = ("base", "head", "diff_id")

HEADER_SUFFIXES = {".h", ".hh", ".hpp", ".hxx", ".H", ".inl", ".ipp", ".tpp"}
NATIVE_INTERFACE_SUFFIXES = {".aidl", ".hal"}
NATIVE_SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".C", ".s", ".S"}
NATIVE_SUFFIXES = NATIVE_SOURCE_SUFFIXES | HEADER_SUFFIXES | NATIVE_INTERFACE_SUFFIXES | {".cmake", ".ld"}

NATIVE_BUILD_NAMES = {
    "Android.bp",
    "Android.mk",
    "Application.mk",
    "CMakeLists.txt",
    "common.mk",
    "qconfig.mk",
    "Makefile",
    "meson.build",
    "BUILD.gn",
    "BUILD.bazel",
    "Kconfig",
    "compile_commands.json",
}

STANDARD_FILE_NAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    "CONTRIBUTING.md",
    "CODING_STANDARDS.md",
    "ARCHITECTURE.md",
    ".clang-tidy",
    ".clang-format",
    ".editorconfig",
    "pyproject.toml",
    "ruff.toml",
    ".ruff.toml",
    "mypy.ini",
    "tsconfig.json",
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.json",
    ".eslintrc.yml",
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.ts",
    ".semgrep.yml",
    ".semgrep.yaml",
    "Cargo.toml",
    "go.mod",
}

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

PATH_SECURITY_RE = re.compile(
    r"(?:^|[/_.-])(auth|perm|permission|rbac|login|token|secret|crypt|security|oauth|jwt|acl)(?:[/_.-]|$)",
    re.IGNORECASE,
)
PATH_CONCURRENCY_RE = re.compile(
    r"(?:^|[/_.-])(queue|worker|lock|sync|ipc|binder|msg|thread|async|store|db)(?:[/_.-]|$)",
    re.IGNORECASE,
)
PATH_TBOX_RE = re.compile(
    r"(?:^|[/_.-])(tbox|ota|can|someip|vsomeip|mqtt|power|sleep|wakeup|watchdog)(?:[/_.-]|$)",
    re.IGNORECASE,
)

SECURITY_PATTERNS = [
    re.compile(r"\b(subprocess|os\.system|execSync|child_process|eval|pickle\.loads|yaml\.load|render_template_string)\b"),
    re.compile(r"\b(dangerouslySetInnerHTML|innerHTML|v-html|verify\s*=\s*False|rejectUnauthorized\s*:\s*false)\b"),
    re.compile(r"\b(jwt|oauth|auth|permission|tenant|tenant_id|owner_id|rbac|acl|csrf|cors|password|secret|token|apikey|api_key)\b", re.IGNORECASE),
    re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b.*\b(FROM|INTO|SET|WHERE)\b", re.IGNORECASE),
]

CONCURRENCY_PATTERNS = [
    re.compile(r"\b(async\s+def|async\s+function|threading\.|multiprocessing\.|asyncio\.|sync\.Mutex|go\s+\w+\(|tokio::|pthread_mutex|std::mutex|std::atomic)\b"),
    re.compile(r"\b(Mutex|RwLock|Semaphore|MsgSend|MsgReceive|transact|FOR\s+UPDATE|transaction|atomic|idempotent|queue|consumer|worker|celery|kafka|redis)\b", re.IGNORECASE),
]

TBOX_PATTERNS = [
    re.compile(r"\b(sleep|wakeup|wake_up|power_?(?:on|off|state)|suspend|resume|ota|rollback|can_?fd|someip|vsomeip|mqtt|watchdog)\b", re.IGNORECASE),
]

ERROR_HANDLING_PATTERNS = [
    re.compile(r"\b(except\b|catch\s*\(|finally\b|goto\s+(?:err|fail|cleanup)|fclose|free\(|delete\b)"),
]

PERF_PATTERNS = [
    re.compile(r"\b(SELECT\s+\*|findAll|fetchall|read_bytes|readFileSync|re\.compile)\b"),
    re.compile(r"\b(cache|lru_cache|batch|pagination|cursor|bulk_create|executemany)\b", re.IGNORECASE),
]

ENTRYPOINT_PATTERNS = [
    re.compile(r"@(app|router|bp|blueprint)\.(route|get|post|put|patch|delete|websocket)\b"),
    re.compile(r"\b(app|router)\.(get|post|put|patch|delete|use)\s*\("),
    re.compile(r"\b(http\.HandleFunc|http\.Handle|mux\.Handle|gin\.Default|Echo\(|argparse\.ArgumentParser|click\.command|typer\.Typer)\b"),
    re.compile(r"if\s+__name__\s*==\s*[\"']__main__[\"']\s*:"),
    re.compile(r"\bfunc\s+main\s*\("),
    re.compile(r"\bpublic\s+static\s+void\s+main\s*\("),
    re.compile(r"\bfn\s+main\s*\("),
]

PREPROCESSOR_RE = re.compile(r"^[+-]\s*#\s*(?:if|ifdef|ifndef|elif|else|endif|define|undef)\b", re.MULTILINE)

PLATFORM_MARKERS = {
    "qnx": re.compile(r"__QNXNTO__|sys/neutrino\.h|\bqcc\b|CMAKE_SYSTEM_NAME\s+QNX"),
    "android": re.compile(r"__ANDROID__|\bandroid-ndk\b|\bjni\.h\b|\blibbinder(?:_ndk)?\b|android\.hardware\."),
    "tbox": re.compile(r"\b(vsomeip|someip|can_frame|CANFD|autosar)\b|\.(?:dbc|arxml|fidl)\b", re.IGNORECASE),
}

EXTRA_TARGET_FLAGS = (
    "-fno-exceptions",
    "-fno-rtti",
    "-funsigned-char",
    "-fsigned-char",
    "-fno-strict-aliasing",
    "-m32",
    "-m64",
    "-pthread",
)


def is_test_path(rel_posix: str) -> bool:
    parts = [p.lower() for p in rel_posix.split("/")]
    name = parts[-1]
    return (
        any(p in {"test", "tests", "__tests__", "spec", "specs"} for p in parts[:-1])
        or name.startswith("test_")
        or any(
            name.endswith(sfx)
            for sfx in (
                "_test.py", "_test.go", "_test.cpp", "_test.c",
                ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js",
            )
        )
    )


def is_header_path(rel_posix: str) -> bool:
    return PurePosixPath(rel_posix).suffix in HEADER_SUFFIXES


def is_build_file(rel_posix: str) -> bool:
    posix = PurePosixPath(rel_posix)
    return posix.name in NATIVE_BUILD_NAMES or rel_posix.endswith(".cmake")


def is_native_path(rel_posix: str) -> bool:
    posix = PurePosixPath(rel_posix)
    return posix.suffix in NATIVE_SUFFIXES or posix.name in NATIVE_BUILD_NAMES
