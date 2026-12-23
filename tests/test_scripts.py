from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import diff_context  # noqa: E402
import project_context  # noqa: E402
import render_report  # noqa: E402
import repo_map  # noqa: E402
import run_static  # noqa: E402
import verify_findings  # noqa: E402
from review_core.constants import NATIVE_BUILD_NAMES, SKILL_VERSION  # noqa: E402


class TestRepoMap(unittest.TestCase):
    def test_native_vendor_scope_includes_and_scan_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "vendor/oem"
            directory.mkdir(parents=True)
            (directory / "frame.hh").write_text("int frame();\n", encoding="utf-8")
            (directory / "main.cpp").write_text('#include "frame.hh"\nint main() {}\n', encoding="utf-8")
            data = repo_map.analyze_repo(root, ["vendor/oem"], 100, 100_000)
            self.assertEqual(data["stats"]["scoped_code_files"], 2)
            self.assertEqual(data["stats"]["dependency_edges"], 1)
            self.assertEqual(data["entrypoints"], ["vendor/oem/main.cpp"])
            limited = repo_map.analyze_repo(root, ["vendor/oem"], 1, 100_000)
            self.assertTrue(limited["stats"]["inventory_truncated"])
            self.assertIn("scan limit", repo_map.to_markdown(limited))

    def test_python_graph_cycles_and_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "auth").mkdir(parents=True)
            (root / "src" / "orders").mkdir(parents=True)

            (root / "src" / "auth" / "service.py").write_text(
                "from src.orders.api import get_order\n"
                "def check_token(token):\n"
                "    return bool(token) and get_order(1) is not None\n",
                encoding="utf-8",
            )
            (root / "src" / "orders" / "api.py").write_text(
                "from src.auth.service import check_token\n"
                "def get_order(order_id):\n"
                "    if not check_token('x'):\n"
                "        return None\n"
                "    return {'id': order_id}\n"
                "if __name__ == '__main__':\n"
                "    print(get_order(1))\n",
                encoding="utf-8",
            )
            (root / "src" / "auth" / "__init__.py").write_text(
                "from . import service\n",
                encoding="utf-8",
            )

            data = repo_map.analyze_repo(root, scopes=[], max_files=100, max_file_bytes=100_000)
            self.assertEqual(data["stats"]["scoped_code_files"], 3)
            self.assertGreaterEqual(data["stats"]["dependency_cycles_count"], 1)
            self.assertIn("src/orders/api.py", data["entrypoints"])
            unit_names = {u["name"] for u in data["review_units"]}
            self.assertEqual(unit_names, {"src/auth", "src/orders"})

            md = repo_map.to_markdown(data)
            self.assertIn("## Review Units", md)
            self.assertIn("## Dependency Cycles", md)

            scoped = repo_map.analyze_repo(root, scopes=["src/auth"], max_files=100, max_file_bytes=100_000)
            self.assertEqual([u["name"] for u in scoped["review_units"]], ["src/auth"])
            self.assertIn("src/orders/api.py", scoped["review_units"][0]["context_files"])

    def test_cpp_symbols_and_cross_dir_includes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "include").mkdir()
            (root / "src").mkdir()
            (root / "include" / "codec.hpp").write_text(
                "class FrameCodec {\npublic:\n    int decode();\n};\n",
                encoding="utf-8",
            )
            (root / "src" / "main.cpp").write_text(
                '#include "codec.hpp"\nint run_app() { return 0; }\n',
                encoding="utf-8",
            )
            data = repo_map.analyze_repo(root, scopes=[], max_files=100, max_file_bytes=100_000)
            self.assertEqual(data["stats"]["dependency_edges"], 1)
            units = {u["name"]: u for u in data["review_units"]}
            self.assertIn("include/codec.hpp", units["src"]["context_files"])
            self.assertIn("src/main.cpp", units["include"]["context_files"])

    def test_scope_prioritized_before_max_files_limit_and_exact_line_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "aaa").mkdir()
            (root / "zzz").mkdir()
            (root / "aaa/a1.py").write_text("x = 1\n", encoding="utf-8")
            (root / "aaa/a2.py").write_text("x = 2\n", encoding="utf-8")
            (root / "aaa/a3.py").write_text("x = 3\n", encoding="utf-8")
            (root / "zzz/target.py").write_text("def run():\n    return 42\n", encoding="utf-8")

            data = repo_map.analyze_repo(root, scopes=["zzz"], max_files=2, max_file_bytes=100_000)
            self.assertEqual(data["stats"]["scoped_code_files"], 1)
            self.assertEqual(data["review_units"][0]["files"], ["zzz/target.py"])
            self.assertEqual(data["review_units"][0]["total_lines"], 2)
            self.assertTrue(data["stats"]["inventory_truncated"])


class TestSarifImport(unittest.TestCase):
    def test_import_keeps_only_locatable_results_in_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "native.sarif"
            def entry(uri: str) -> dict:
                return {
                    "message": {"text": "review this diagnostic"}, "ruleId": "check",
                    "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri},
                                                        "region": {"startLine": 5}}}],
                }

            report.write_text(json.dumps({"version": "2.1.0", "runs": [{
                "tool": {"driver": {"name": "clang-tidy"}},
                "results": [entry("vendor/main.cpp"), entry("other.cpp"), entry("file:///tmp/unmapped.cpp")],
            }]}), encoding="utf-8")
            result = run_static.import_sarif(root, [report], ["vendor/main.cpp"])
            self.assertEqual([issue["file"] for issue in result["issues"]], ["vendor/main.cpp"])
            self.assertEqual(result["issues"][0]["rule_id"], "check")
            self.assertEqual(result["issues"][0]["end_line"], 5)
            self.assertEqual(result["tools"], [{
                "tool": "clang-tidy", "status": "imported", "artifact": "native.sarif",
                "issue_count": 1, "unmapped_count": 1,
            }])
            verified = verify_findings.verify_payload(root, {"findings": []}, static_data=result)
            self.assertIn("从产物导入", render_report.render_markdown(verified))
            run, = json.loads(render_report.render_sarif(verified))["runs"]
            self.assertEqual(run["properties"]["staticAnalysis"]["total_issues"], 1)

    def test_import_sarif_supports_strip_prefix_and_srcroot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "ci.sarif"
            report.write_text(json.dumps({"version": "2.1.0", "runs": [{
                "tool": {"driver": {"name": "semgrep"}},
                "results": [
                    {
                        "ruleId": "r1",
                        "level": "error",
                        "message": {"text": "bad"},
                        "locations": [{"physicalLocation": {
                            "artifactLocation": {"uri": "file:///builds/team/repo/src/a.py"},
                            "region": {"startLine": 10, "endLine": 12},
                        }}],
                    },
                    {
                        "ruleId": "r2",
                        "level": "note",
                        "message": {"text": "info"},
                        "locations": [{"physicalLocation": {
                            "artifactLocation": {"uri": "src/b.py", "uriBaseId": "SRCROOT"},
                            "region": {"startLine": 4},
                        }}],
                    },
                ],
            }]}), encoding="utf-8")
            result = run_static.import_sarif(root, [report], [], strip_prefixes=["/builds/team/repo"])
            self.assertEqual([i["file"] for i in result["issues"]], ["src/a.py", "src/b.py"])
            self.assertEqual([i["severity"] for i in result["issues"]], ["high", "low"])
            self.assertEqual(result["issues"][0]["end_line"], 12)


class TestVerifyFindings(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        (self.root / "src").mkdir()
        (self.root / "src" / "api.py").write_text(
            "def delete_order(db, order_id):\n"
            "    order = db.get(order_id)\n"
            "    db.delete(order)\n"
            "    return True\n",
            encoding="utf-8",
        )
        (self.root / "src" / "other.py").write_text(
            "def helper(x):\n"
            "    return x + 1\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _base_finding(self, **overrides: object) -> dict[str, object]:
        base: dict[str, object] = {
            "source": "agent",
            "category": "security",
            "severity": "high",
            "confidence": 0.9,
            "rule_id": "SEC-AUTH-01",
            "title": "Missing tenant check on delete_order",
            "description": "delete_order deletes by ID without tenant ownership filtering.",
            "trigger_path": "Authenticated user supplies another tenant's order_id.",
            "evidence": [
                {
                    "file": "src/api.py",
                    "start_line": 2,
                    "end_line": 3,
                    "symbol": "delete_order",
                    "snippet": "order = db.get(order_id)\ndb.delete(order)",
                }
            ],
            "suggestion": "Scope lookup and deletion by current_user.tenant_id.",
        }
        base.update(overrides)
        return base

    def test_valid_rejected_and_dedup(self) -> None:
        payload = {
            "mode": "full",
            "scope": ["src"],
            "summary": "Found one real IDOR issue.",
            "findings": [
                self._base_finding(),
                self._base_finding(confidence=0.95),  # duplicate -> kept higher confidence
                self._base_finding(
                    title="Hallucinated snippet",
                    evidence=[{"file": "src/api.py", "start_line": 1, "end_line": 2, "snippet": "nonexistent()"}],
                ),
                self._base_finding(
                    title="Path escape",
                    evidence=[{"file": "../outside.py", "start_line": 1, "end_line": 1, "snippet": "x"}],
                ),
                self._base_finding(title="Low confidence", confidence=0.3),
            ],
        }
        result = verify_findings.verify_payload(self.root, payload, min_confidence=0.6)
        self.assertEqual(result["stats"]["verified_count"], 1)
        self.assertEqual(result["stats"]["duplicate_count"], 1)
        self.assertEqual(result["stats"]["rejected_count"], 3)
        self.assertEqual(result["findings"][0]["confidence"], 0.95)
        reasons = {r["reason"] for r in result["rejected"]}
        self.assertEqual(reasons, {"snippet_mismatch", "path_outside_repo", "below_min_confidence"})

    def test_distinct_snippets_in_same_symbol_do_not_collide(self) -> None:
        f1 = self._base_finding(
            evidence=[{"file": "src/api.py", "start_line": 2, "end_line": 2, "symbol": "delete_order", "snippet": "order = db.get(order_id)"}],
        )
        f2 = self._base_finding(
            title="Unchecked None delete",
            evidence=[{"file": "src/api.py", "start_line": 3, "end_line": 3, "symbol": "delete_order", "snippet": "db.delete(order)"}],
        )
        result = verify_findings.verify_payload(self.root, {"findings": [f1, f2]})
        self.assertEqual(result["stats"]["verified_count"], 2)
        self.assertEqual(result["stats"]["duplicate_count"], 0)

    def test_full_mode_single_line_substring_snippet_matches(self) -> None:
        f = self._base_finding(
            evidence=[{
                "file": "src/api.py",
                "start_line": 2,
                "end_line": 2,
                "symbol": "delete_order",
                "snippet": "db.get(order_id)",
            }],
        )
        result = verify_findings.verify_payload(Path(self._tmp.name), {"findings": [f]})
        self.assertEqual(result["stats"]["verified_count"], 1)
        self.assertEqual(result["stats"]["rejected_count"], 0)


class TestRenderReport(unittest.TestCase):
    def test_markdown_and_sarif_output(self) -> None:
        sample = {
            "repo": "/repo",
            "mode": "full",
            "scope": ["."],
            "summary": "Review complete.",
            "stats": {
                "verified_count": 1,
                "rejected_count": 0,
                "duplicate_count": 0,
                "by_severity": {"critical": 0, "high": 1, "medium": 0, "low": 0},
            },
            "findings": [
                {
                    "source": "agent",
                    "category": "security",
                    "severity": "high",
                    "confidence": 0.9,
                    "rule_id": "SEC-01",
                    "fingerprint": "abcdef0123456789",
                    "title": "Sample issue",
                    "description": "Root cause",
                    "trigger_path": "Trigger path",
                    "suggestion": "Fix it",
                    "patch_hint": "```python\nx = 2\n```",
                    "evidence": [
                        {"file": "src/a.py", "start_line": 1, "end_line": 2, "symbol": "fn", "snippet": "x = 1"},
                        {"file": "src/b.py", "start_line": 5, "end_line": 6, "symbol": None, "snippet": "fn()"},
                    ],
                }
            ],
            "rejected": [],
        }
        md = render_report.render_markdown(sample)
        self.assertIn("[HIGH] Sample issue", md)
        self.assertIn("src/a.py:1-2", md)
        self.assertIn("src/b.py:5-6", md)
        self.assertIn("````text", md)

        sarif = json.loads(render_report.render_sarif(sample))
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertEqual(sarif["runs"][0]["tool"]["driver"]["version"], SKILL_VERSION)
        res = sarif["runs"][0]["results"][0]
        self.assertEqual(res["level"], "error")
        self.assertEqual(res["ruleId"], "SEC-01")
        self.assertEqual(len(res["relatedLocations"]), 1)

        gl = json.loads(render_report.render_gitlab_comments(sample))
        self.assertEqual(gl["discussions"][0]["file"], "src/a.py")
        self.assertEqual(gl["discussions"][0]["line"], 1)


class TestRunStaticParsers(unittest.TestCase):
    def test_parsers_normalize_outputs(self) -> None:
        repo = Path("/tmp/demo").resolve()
        ruff_out = json.dumps(
            [{"filename": str(repo / "a.py"), "location": {"row": 3}, "end_location": {"row": 3}, "code": "F401", "message": "unused import"}]
        )
        ruff_issues = run_static.parse_ruff(repo, ruff_out)
        self.assertEqual(ruff_issues[0]["rule_id"], "F401")
        self.assertEqual(ruff_issues[0]["line"], 3)

        tsc_issues = run_static.parse_tsc(repo, "src/index.ts(12,5): error TS2322: Type string is not assignable to number.")
        self.assertEqual(tsc_issues[0]["rule_id"], "TS2322")
        self.assertEqual(tsc_issues[0]["severity"], "high")

        go_issues = run_static.parse_go_vet(repo, "pkg/svc.go:19:2: printf format mismatch")
        self.assertEqual(go_issues[0]["file"], "pkg/svc.go")
        self.assertEqual(go_issues[0]["line"], 19)

        mypy_issues = run_static.parse_mypy(repo, "src/app.py:8:4: error: Incompatible types [assignment]")
        self.assertEqual(mypy_issues[0]["rule_id"], "assignment")
        self.assertEqual(mypy_issues[0]["severity"], "high")

        bandit_issues = run_static.parse_bandit(repo, json.dumps({"results": [
            {"filename": "src/cmd.py", "line_range": [4, 5], "issue_severity": "HIGH", "test_id": "B602", "issue_text": "shell=True"},
        ]}))
        self.assertEqual((bandit_issues[0]["rule_id"], bandit_issues[0]["end_line"]), ("B602", 5))

        cppcheck_issues = run_static.parse_cppcheck(repo, "src/mem.c:12:1: error: memleak: Memory leak: buf")
        self.assertEqual((cppcheck_issues[0]["tool"], cppcheck_issues[0]["rule_id"], cppcheck_issues[0]["severity"]), ("cppcheck", "memleak", "high"))

    def test_empty_repo_skips_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = run_static.run_analyzers(Path(tmp).resolve(), files=[], timeout=5)
            self.assertEqual(res["total_issues"], 0)
            self.assertTrue(all(t["status"] == "skipped" for t in res["tools"]))

    def test_header_only_delete_only_diff_and_tool_error_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / "api.h").write_text("int f(void);\n", encoding="utf-8")

            # Delete-only diff must not fall back to scanning the whole repo.
            delete_only = {"diff_id": "d1", "files": [{"old_path": "gone.py", "new_path": None, "new_ranges": []}]}
            res = run_static.run_analyzers(root, files=[], timeout=5, diff_context=delete_only)
            self.assertTrue(all(t["status"] == "skipped" and t["reason"] == "no_matching_files" for t in res["tools"]))

            # Header-only diff must consider cppcheck applicable.
            header_only = {"diff_id": "d2", "files": [{"old_path": "api.h", "new_path": "api.h", "new_ranges": [[1, 1]]}]}
            with mock.patch("run_static.shutil.which", return_value=None):
                hdr_res = run_static.run_analyzers(root, files=[], timeout=5, diff_context=header_only)
            cpp_status = next(t for t in hdr_res["tools"] if t["tool"] == "cppcheck")
            self.assertEqual(cpp_status["reason"], "not_installed")

            # JSON tool exiting non-zero with empty stdout and stderr error must be marked failed.
            fake_proc = subprocess.CompletedProcess(["ruff"], returncode=2, stdout="", stderr="ruff failed: bad config\n")
            with mock.patch("run_static.shutil.which", side_effect=lambda b: "/usr/bin/ruff" if b == "ruff" else None), \
                 mock.patch("run_static.run_cmd", return_value=fake_proc):
                err_res = run_static.run_analyzers(root, files=["app.py"], timeout=5)
            ruff_status = next(t for t in err_res["tools"] if t["tool"] == "ruff")
            self.assertEqual(ruff_status["status"], "failed")
            self.assertIn("bad config", ruff_status["reason"])


class TestReviewCoreSSOT(unittest.TestCase):
    def test_constants_and_skill_version_match_single_source_of_truth(self) -> None:
        self.assertIs(diff_context.NATIVE_BUILD_NAMES, NATIVE_BUILD_NAMES)
        self.assertIs(project_context.BUILD_NAMES, NATIVE_BUILD_NAMES)
        self.assertIs(verify_findings.NATIVE_BUILD_FILES, NATIVE_BUILD_NAMES)
        self.assertEqual(render_report.SKILL_VERSION, SKILL_VERSION)

        skill_md = (SCRIPTS_DIR.parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f'version: "{SKILL_VERSION}"', skill_md)


if __name__ == "__main__":
    unittest.main()
