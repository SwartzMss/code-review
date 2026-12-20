from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import diff_context
import verify_findings


class TestDiffReview(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Test Reviewer")
        self.git("config", "user.email", "review@example.com")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        return diff_context.git(self.repo, *args).decode().strip()

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def write(self, path: str, text: str) -> None:
        (self.repo / path).write_text(text, encoding="utf-8")

    def cli(self, script: str, *args: str) -> None:
        run = subprocess.run(
            [sys.executable, str(SCRIPTS / script), *args],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(run.returncode, 0, run.stderr)

    @staticmethod
    def evidence(file: str, line: int, snippet: str, side: str = "new") -> dict:
        return {"file": file, "start_line": line, "end_line": line, "snippet": snippet, "side": side}

    @staticmethod
    def candidate(evidence: list[dict], **overrides: object) -> dict:
        return {
            "title": "Order calculation regresses",
            "description": "The response no longer matches the caller's contract.",
            "trigger_path": "A caller requests the total for an empty order.",
            "change_reason": "The change removes behavior the caller relies on.",
            "suggestion": "Preserve the existing behavior.",
            "severity": "high",
            "confidence": 0.95,
            "evidence": evidence,
            **overrides,
        }

    def test_delete_only_cli_chain_uses_pinned_old_side(self) -> None:
        self.write("totals.py", "def total(items):\n    if not items: return 0\n    return items[0]\n")
        self.write("defaults.py", "DEFAULT_TOTAL = 0\n")
        base = self.commit("base")
        self.write("totals.py", "def total(items):\n    return items[0]\n")
        (self.repo / "defaults.py").unlink()
        head = self.commit("remove defaults")
        self.cli("diff_context.py", "--base", base, "--head", head, "--out", ".review/context.json")
        context = json.loads((self.repo / ".review/context.json").read_text(encoding="utf-8"))
        files = {item["old_path"]: item for item in context["files"]}
        self.assertEqual(files["totals.py"]["old_ranges"], [[2, 2]])
        self.assertEqual(files["totals.py"]["new_ranges"], [])
        self.assertIsNone(files["defaults.py"]["new_path"])

        # Neither a dirty worktree nor a moved HEAD changes the evidence snapshots.
        self.git("checkout", "--detach", base)
        self.write("totals.py", "unrelated worktree contents\n")
        self.write(".review/candidates.json", json.dumps({
            "mode": "diff",
            "reviewed_files": ["totals.py", "defaults.py"],
            "findings": [self.candidate([
                self.evidence("totals.py", 2, "    if not items: return 0", "old"),
                self.evidence("defaults.py", 1, "DEFAULT_TOTAL = 0", "old"),
            ])],
        }))
        self.cli("verify_findings.py", "--diff-context", ".review/context.json",
                 "--input", ".review/candidates.json", "--out", ".review/verified.json")
        self.cli("render_report.py", "--input", ".review/verified.json", "--out", ".review/report.md")
        self.cli("render_report.py", "--input", ".review/verified.json", "--format", "sarif",
                 "--out", ".review/report.sarif")
        verified = json.loads((self.repo / ".review/verified.json").read_text(encoding="utf-8"))
        self.assertEqual(verified["verdict"], "request_changes")
        self.assertTrue(verified["findings"][0]["evidence"][0]["in_diff"])
        self.assertIn("totals.py:2-2`（旧侧）", (self.repo / ".review/report.md").read_text(encoding="utf-8"))
        sarif = json.loads((self.repo / ".review/report.sarif").read_text(encoding="utf-8"))
        location = sarif["runs"][0]["results"][0]["locations"][0]
        self.assertEqual(location["properties"], {"gitSide": "old", "gitCommit": base})
        self.assertEqual(location["physicalLocation"]["artifactLocation"]["uriBaseId"], "%BASE%")

    def test_rename_keeps_distinct_old_and_new_paths(self) -> None:
        self.write("old name.py", "def total(items):\n    subtotal = sum(items)\n    discount = 0\n    return subtotal - discount\n")
        self.write("constants old.py", "DEFAULT_PRICE = 10\n")
        base = self.commit("base")
        self.git("mv", "old name.py", "new name.py")
        self.git("mv", "constants old.py", "constants new.py")
        self.write("new name.py", "def total(items):\n    subtotal = sum(items)\n    discount = 1\n    return subtotal - discount\n")
        self.commit("rename files")
        context = diff_context.build_context(self.repo, base)
        files = {item["new_path"]: item for item in context["files"]}
        item = files["new name.py"]
        self.assertEqual((item["status"], item["old_path"]), ("R", "old name.py"))
        self.assertEqual((item["old_ranges"], item["new_ranges"]), ([[3, 3]], [[3, 3]]))
        self.assertEqual(files["constants new.py"]["new_ranges"], [])
        renamed_path = self.evidence("constants old.py", 1, "DEFAULT_PRICE = 10", "old")
        renamed_path["change_kind"] = "path"
        candidate = self.candidate([
            self.evidence("new name.py", 3, "    discount = 1"),
            self.evidence("old name.py", 3, "    discount = 0", "old"),
        ])
        wrong = self.candidate([self.evidence("old name.py", 3, "discount = 0")])
        result = verify_findings.verify_payload(self.repo, {
            "findings": [candidate, wrong, self.candidate([renamed_path])],
        }, diff_context=context)
        self.assertEqual(result["stats"]["verified_count"], 2)
        self.assertEqual(result["rejected"][0]["reason"], "file_not_found")
        anchors = {item["evidence"][0]["diff_anchor"] for item in result["findings"]}
        self.assertEqual(anchors, {"line", "path"})

    def test_unchanged_caller_requires_verified_changed_anchor(self) -> None:
        self.write("calc.py", "def total(items):\n    return sum(items)\n")
        self.write("caller.py", "from calc import total\nprint(total([]))\n")
        base = self.commit("base")
        self.write("calc.py", "def total(items, discount):\n    return sum(items) - discount\n")
        self.commit("require new argument")
        context = diff_context.build_context(self.repo, base)
        caller = self.evidence("caller.py", 2, "print(total([]))")
        changed = self.evidence("calc.py", 1, "def total(items, discount):")
        attributed = self.candidate([caller, changed])
        unanchored = self.candidate([caller])
        preexisting = self.candidate([caller], attribution="preexisting")
        partial = self.candidate([caller, {**changed, "end_line": 2}])
        result = verify_findings.verify_payload(self.repo, {
            "findings": [attributed, unanchored, preexisting, partial], "reviewed_files": ["calc.py"],
        }, diff_context=context)
        self.assertEqual(result["verdict"], "request_changes")
        finding, = result["findings"]
        self.assertEqual(finding["diff_scope"], "related")
        self.assertEqual([ev["in_diff"] for ev in finding["evidence"]], [False, True])
        self.assertEqual(
            [item["reason"] for item in result["rejected"]],
            ["missing_changed_evidence", "snippet_mismatch"],
        )
        self.assertEqual(result["stats"]["preexisting_count"], 1)

    def test_merge_base_and_coverage_control_verdict(self) -> None:
        self.write("shared.txt", "base\n")
        base = self.commit("base")
        self.write("target-only.txt", "parallel release work\n")
        target = self.commit("target branch moved")
        self.git("checkout", "--detach", base)
        self.write("shared.txt", "updated\n")
        head = self.commit("feature")
        context = diff_context.build_context(self.repo, target, head)
        self.assertEqual(context["base"], base)
        self.assertEqual([item["new_path"] for item in context["files"]], ["shared.txt"])
        payload = {"findings": []}
        self.assertEqual(verify_findings.verify_payload(self.repo, payload, diff_context=context)["verdict"], "comment")
        payload["reviewed_files"] = ["shared.txt"]
        self.assertEqual(verify_findings.verify_payload(self.repo, payload, diff_context=context)["verdict"], "approve")

        (self.repo / "asset.bin").write_bytes(b"\0binary")
        self.commit("include binary")
        context = diff_context.build_context(self.repo, target)
        payload["reviewed_files"].append("asset.bin")
        result = verify_findings.verify_payload(self.repo, payload, diff_context=context)
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["diff"]["skipped_files"], [{"file": "asset.bin", "reason": "binary"}])
