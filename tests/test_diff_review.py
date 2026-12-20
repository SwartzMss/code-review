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
import render_report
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
    def diff_binding(context: dict) -> dict:
        return {key: context[key] for key in ("base", "head", "diff_id")}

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
        self.write("AGENTS.md", "Preserve the total for empty orders.\n")
        self.write("totals.py", "def total(items):\n    if not items: return 0\n    return items[0]\n")
        self.write("defaults.py", "DEFAULT_TOTAL = 0\n")
        base = self.commit("base")
        self.write("totals.py", "def total(items):\n    return items[0]\n")
        (self.repo / "defaults.py").unlink()
        head = self.commit("remove defaults")
        self.cli("diff_context.py", "--base", base, "--head", head, "--exact-base", "--out", ".review/context.json")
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
            "diff": self.diff_binding(context),
            "reviewed_files": ["totals.py", "defaults.py"],
            "reviewed_standards": [
                {"file": "AGENTS.md", "applied": "Preserve the total for empty orders."},
            ],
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
        markdown = (self.repo / ".review/report.md").read_text(encoding="utf-8")
        self.assertIn("totals.py:2-2`（旧侧）", markdown)
        self.assertIn("采用的项目规范", markdown)
        self.assertIn("AGENTS.md` — Preserve the total for empty orders.", markdown)
        sarif = json.loads((self.repo / ".review/report.sarif").read_text(encoding="utf-8"))
        location = sarif["runs"][0]["results"][0]["locations"][0]
        self.assertEqual(location["properties"], {"gitSide": "old", "gitCommit": base})
        self.assertEqual(location["physicalLocation"]["artifactLocation"]["uriBaseId"], "%BASE%")
        self.assertEqual(
            sarif["runs"][0]["properties"]["reviewedStandards"], verified["reviewed_standards"],
        )

    def test_standard_added_by_mr_is_not_a_base_source(self) -> None:
        self.write("readme.txt", "Base commit\n")
        base = self.commit("base")
        self.write("AGENTS.md", "Rules added by the MR\n")
        self.commit("add project rules")
        context = diff_context.build_context(self.repo, base)
        payload = {
            "diff": self.diff_binding(context),
            "findings": [],
            "reviewed_files": ["AGENTS.md"],
            "reviewed_standards": [{"file": "AGENTS.md", "applied": "New rule"}],
        }
        with self.assertRaisesRegex(ValueError, "unavailable in the diff base: AGENTS.md"):
            verify_findings.verify_payload(self.repo, payload, diff_context=context)

        payload["reviewed_standards"] = []
        verified = verify_findings.verify_payload(self.repo, payload, diff_context=context)
        self.assertIn("未记录适用的项目规范", render_report.render_markdown(verified))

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
            "diff": self.diff_binding(context),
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
            "diff": self.diff_binding(context),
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
        payload = {"findings": [], "diff": self.diff_binding(context)}
        result = verify_findings.verify_payload(self.repo, payload, diff_context=context)
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["diff"]["coverage"]["status"], "unreviewed")
        payload["reviewed_files"] = ["shared.txt"]
        result = verify_findings.verify_payload(self.repo, payload, diff_context=context)
        self.assertEqual(result["verdict"], "approve")
        self.assertEqual(result["diff"]["coverage"]["status"], "complete")
        self.assertIn("全部覆盖", render_report.render_markdown(result))
        empty = diff_context.build_context(self.repo, head, head)
        result = verify_findings.verify_payload(self.repo, {
            "findings": [], "diff": self.diff_binding(empty),
        }, diff_context=empty)
        self.assertEqual(result["diff"]["coverage"]["status"], "no_changes")

        (self.repo / "asset.bin").write_bytes(b"\0binary")
        self.commit("include binary")
        context = diff_context.build_context(self.repo, target)
        payload["diff"] = self.diff_binding(context)
        payload["reviewed_files"].append("asset.bin")
        result = verify_findings.verify_payload(self.repo, payload, diff_context=context)
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["diff"]["skipped_files"], [{"file": "asset.bin", "reason": "binary"}])
        self.assertEqual(result["diff"]["coverage"], {
            "status": "partial", "reviewed_count": 1, "skipped_count": 1, "unreviewed_count": 0,
        })
        markdown = render_report.render_markdown(result)
        self.assertIn("部分覆盖（已审查 1/2", markdown)
        self.assertIn("已审查范围内未发现", markdown)
        run, = json.loads(render_report.render_sarif(result))["runs"]
        self.assertEqual(run["results"], [])
        self.assertEqual(run["properties"]["diff"]["coverage"], result["diff"]["coverage"])
        notice, = run["invocations"][0]["toolExecutionNotifications"]
        self.assertIn("部分覆盖", notice["message"]["text"])

    def test_shared_header_platform_coverage_and_build_are_independent(self) -> None:
        self.write("frame.h", "int decode(int value);\n")
        self.write("qnx.c", '#include "frame.h"\nint run(void) { return decode(0); }\n')
        base = self.commit("shared interface")
        self.write("frame.h", "#ifdef __QNXNTO__\nint decode(int value, int channel);\n"
                   "#else\nint decode(int value);\n#endif\n")
        head = self.commit("change QNX signature")
        context = diff_context.build_context(self.repo, base, head)
        payload = {"diff": self.diff_binding(context), "reviewed_files": ["frame.h"], "findings": []}

        def verify() -> dict:
            return verify_findings.verify_payload(self.repo, payload, diff_context=context)

        result = verify()
        self.assertEqual(result["diff"]["coverage"]["status"], "complete")
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["platform_coverage"][0]["source_review"], "pending")

        android = {
            "target": "Android ARM64", "source_review": "reviewed", "notes": "Android signature preserved.",
            "build": {"status": "passed", "commit": head, "evidence": "Android CI job 42"},
        }
        qnx = {
            "target": "QNX ARM64", "source_review": "pending", "notes": "QNX caller review pending.",
            "build": {"status": "not_verified"},
        }
        payload["platform_coverage"] = [android, qnx]
        result = verify()
        self.assertEqual(result["verdict"], "comment")
        markdown = render_report.render_markdown(result)
        self.assertIn("Android ARM64** · 源码审查 已审查 · 编译验证 通过", markdown)
        self.assertIn("QNX ARM64** · 源码审查 待确认 · 编译验证 未验证", markdown)
        run, = json.loads(render_report.render_sarif(result))["runs"]
        self.assertEqual(run["properties"]["platformCoverage"], [android, qnx])

        qnx["source_review"] = "reviewed"
        qnx["notes"] = "Unchanged QNX caller still passes one argument."
        self.assertEqual(verify()["verdict"], "approve")
        qnx["build"]["required"] = True
        self.assertEqual(verify()["verdict"], "comment")
        qnx["build"] = {"status": "failed", "commit": head, "evidence": "QNX CI job 43"}
        self.assertEqual(verify()["verdict"], "comment")

        payload["findings"] = [self.candidate([
            self.evidence("qnx.c", 2, "int run(void) { return decode(0); }"),
            self.evidence("frame.h", 2, "int decode(int value, int channel);"),
        ], change_reason="The QNX declaration now requires a second argument.")]
        result = verify()
        self.assertEqual(result["verdict"], "request_changes")
        self.assertEqual(result["findings"][0]["diff_scope"], "related")

        qnx["build"]["commit"] = base
        with self.assertRaisesRegex(ValueError, "MR head commit and evidence"):
            verify()
        qnx["build"]["commit"] = head
        del qnx["build"]["evidence"]
        with self.assertRaisesRegex(ValueError, "MR head commit and evidence"):
            verify()

    def test_android_build_only_change_requires_target_coverage(self) -> None:
        self.write("Android.bp", 'cc_library { name: "frame" }\n')
        base = self.commit("Android module")
        self.write("Android.bp", 'cc_library { name: "frame", compile_multilib: "64" }\n')
        context = diff_context.build_context(self.repo, base, self.commit("change supported architectures"))
        result = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context), "reviewed_files": ["Android.bp"],
            "platform_coverage": [], "findings": [],
        }, diff_context=context)
        self.assertEqual(result["diff"]["coverage"]["status"], "complete")
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["platform_coverage"][0]["source_review"], "pending")

    def test_project_context_tracks_renamed_headers_and_build_variants(self) -> None:
        (self.repo / "vendor/oem").mkdir(parents=True)
        self.write("vendor/oem/frame.h", "#ifdef __QNXNTO__\nint decode(int value);\n#endif\n")
        self.write("vendor/oem/main.cpp", '#include "frame.h"\nint main(){return 0;}\n')
        self.write("vendor/oem/Android.bp", 'cc_binary { name: "main" }\n')
        self.write("compile_commands.json", json.dumps([
            {"file": "vendor/oem/main.cpp", "arguments": ["qcc", "-D__QNXNTO__", "-Ivendor/oem"]},
            {"file": "vendor/oem/main.cpp", "arguments": ["clang", "-D", "__ANDROID__", "--target=aarch64-linux-android"]},
        ]))
        base = self.commit("native module")
        self.git("mv", "vendor/oem/frame.h", "vendor/oem/frame_v2.h")
        head = self.commit("rename native header")
        self.cli("diff_context.py", "--base", base, "--head", head, "--out", ".review/diff.json")
        self.git("checkout", "--detach", base)
        self.write("vendor/oem/main.cpp", "// unrelated worktree content\n")
        self.cli("project_context.py", "--diff-context", ".review/diff.json", "--out", ".review/project.json")
        data = json.loads((self.repo / ".review/project.json").read_text(encoding="utf-8"))
        self.assertEqual((data["base"], data["head"]), (base, head))
        self.assertEqual(data["old"]["platform_hints"]["android"], ["vendor/oem/Android.bp"])
        self.assertEqual(data["old"]["platform_hints"]["qnx"], ["vendor/oem/frame.h"])
        self.assertEqual(data["old"]["include_candidates"]["vendor/oem/frame.h"]["files"],
                         ["vendor/oem/main.cpp"])
        self.assertEqual(data["new"]["include_candidates"]["vendor/oem/frame_v2.h"]["files"], [])
        variants = data["old"]["compilation_variants"]["compile_commands.json"]
        self.assertEqual([entry["defines"] for entry in variants], [["__QNXNTO__"], ["__ANDROID__"]])
        self.assertEqual(variants[1]["target_flags"], ["aarch64-linux-android"])

    def test_coverage_cannot_be_reused_after_push_to_same_file(self) -> None:
        self.write("math_ops.py", "def a():\n    return 0\n\ndef b():\n    return 0\n")
        base = self.commit("base")
        self.write("math_ops.py", "def a():\n    return 1\n\ndef b():\n    return 0\n")
        self.commit("change a")
        earlier = diff_context.build_context(self.repo, base)
        payload = {
            "mode": "diff",
            "diff": self.diff_binding(earlier),
            "reviewed_files": ["math_ops.py"],
            "findings": [],
        }
        self.assertEqual(verify_findings.verify_payload(self.repo, payload, diff_context=earlier)["verdict"], "approve")

        self.write("math_ops.py", "def a():\n    return 1\n\ndef b():\n    return 1\n")
        self.commit("change b too")
        later = diff_context.build_context(self.repo, base)
        with self.assertRaisesRegex(ValueError, "Candidates.*diff"):
            verify_findings.verify_payload(self.repo, payload, diff_context=later)
        payload["diff"] = self.diff_binding(later)
        payload["diff"]["diff_id"] = earlier["diff_id"]
        with self.assertRaisesRegex(ValueError, "Candidates.*diff"):
            verify_findings.verify_payload(self.repo, payload, diff_context=later)
        del payload["diff"]
        with self.assertRaisesRegex(ValueError, "Candidates.*diff"):
            verify_findings.verify_payload(self.repo, payload, diff_context=later)

    def test_identical_snippets_at_distinct_changed_locations_survive(self) -> None:
        self.write("math_ops.py", "def a():\n    return 0\n\ndef b():\n    return 0\n")
        base = self.commit("base")
        self.write("math_ops.py", "def a():\n    return 1\n\ndef b():\n    return 1\n")
        self.commit("change both functions")
        context = diff_context.build_context(self.repo, base)
        first = self.candidate([self.evidence("math_ops.py", 2, "    return 1")])
        second = self.candidate([self.evidence("math_ops.py", 5, "    return 1")])
        duplicate = {**first, "confidence": 0.99}
        result = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["math_ops.py"],
            "findings": [first, second, duplicate],
        }, diff_context=context)
        self.assertEqual(result["stats"]["duplicate_count"], 1)
        self.assertEqual([finding["evidence"][0]["start_line"] for finding in result["findings"]], [2, 5])
        self.assertEqual(result["findings"][0]["confidence"], 0.99)
        self.assertEqual(result["findings"][0]["fingerprint"], result["findings"][1]["fingerprint"])
        sarif_results = json.loads(render_report.render_sarif(result))["runs"][0]["results"]
        self.assertNotEqual(sarif_results[0]["partialFingerprints"], sarif_results[1]["partialFingerprints"])
