from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import render_report  # noqa: E402
import repo_map  # noqa: E402
import run_static  # noqa: E402
import verify_findings  # noqa: E402


class TestRepoMap(unittest.TestCase):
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
            "mode": "scope",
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

    def test_fingerprint_stable_across_line_shift_and_baseline(self) -> None:
        baseline_path = self.root / ".review" / "baseline.json"
        first = verify_findings.verify_payload(
            self.root,
            {"findings": [self._base_finding()]},
            save_baseline_path=baseline_path,
        )
        fp_before = first["findings"][0]["fingerprint"]

        # Shift code down by 5 blank lines
        (self.root / "src" / "api.py").write_text(
            "\n\n\n\n\n"
            "def delete_order(db, order_id):\n"
            "    order = db.get(order_id)\n"
            "    db.delete(order)\n"
            "    return True\n",
            encoding="utf-8",
        )
        shifted = self._base_finding(
            evidence=[
                {
                    "file": "src/api.py",
                    "start_line": 7,
                    "end_line": 8,
                    "symbol": "delete_order",
                    "snippet": "order = db.get(order_id)\ndb.delete(order)",
                }
            ]
        )
        new_finding = self._base_finding(
            rule_id="LOG-01",
            category="logic",
            title="Another distinct finding",
            evidence=[{"file": "src/other.py", "start_line": 1, "end_line": 2, "symbol": "helper", "snippet": "return x + 1"}],
        )
        second = verify_findings.verify_payload(
            self.root,
            {"findings": [shifted, new_finding]},
            baseline_path=baseline_path,
            only_new=True,
        )
        self.assertEqual(second["stats"]["suppressed_baseline_count"], 1)
        self.assertEqual(second["stats"]["verified_count"], 1)
        self.assertEqual(second["findings"][0]["title"], "Another distinct finding")
        self.assertEqual(second["findings"][0]["baseline_status"], "new")
        self.assertNotEqual(fp_before, second["findings"][0]["fingerprint"])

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
                "suppressed_baseline_count": 0,
                "resolved_baseline_count": 0,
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

        sarif = json.loads(render_report.render_sarif(sample))
        self.assertEqual(sarif["version"], "2.1.0")
        res = sarif["runs"][0]["results"][0]
        self.assertEqual(res["level"], "error")
        self.assertEqual(res["ruleId"], "SEC-01")
        self.assertEqual(len(res["relatedLocations"]), 1)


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

    def test_empty_repo_skips_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = run_static.run_analyzers(Path(tmp).resolve(), files=[], timeout=5)
            self.assertEqual(res["total_issues"], 0)
            self.assertTrue(all(t["status"] == "skipped" for t in res["tools"]))


if __name__ == "__main__":
    unittest.main()
