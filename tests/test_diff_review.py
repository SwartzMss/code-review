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
import project_context
import render_report
import run_static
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

    def test_uncertain_finding_preserved_and_verified(self) -> None:
        self.write("handler.py", "def handle(user_id, item_id):\n    return delete_item(item_id)\n")
        base = self.commit("base")
        self.write("handler.py", "def handle(user_id, item_id):\n    return delete_item(item_id, force=True)\n")
        head = self.commit("add force delete")
        context = diff_context.build_context(self.repo, base, head)
        valid_uncertain = self.candidate(
            [self.evidence("handler.py", 2, "    return delete_item(item_id, force=True)")],
            source="red",
            attribution="uncertain",
            open_question="Need to confirm whether upstream gateway checks item ownership.",
        )
        invalid_uncertain = self.candidate(
            [self.evidence("handler.py", 2, "nonexistent()")],
            attribution="uncertain",
        )
        result = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["handler.py"],
            "findings": [valid_uncertain, invalid_uncertain],
        }, diff_context=context)
        self.assertEqual(result["verdict"], "comment")
        self.assertEqual(result["stats"]["verified_count"], 0)
        self.assertEqual(result["stats"]["uncertain_count"], 1)
        self.assertEqual(result["stats"]["rejected_count"], 1)
        self.assertEqual(result["uncertain_findings"][0]["attribution"], "uncertain")
        md = render_report.render_markdown(result)
        self.assertIn("待人工确认项", md)
        self.assertIn("Need to confirm whether upstream gateway", md)
        sarif = json.loads(render_report.render_sarif(result))
        self.assertEqual(len(sarif["runs"][0]["properties"]["uncertainFindings"]), 1)
        gl = json.loads(render_report.render_gitlab_comments(result))
        self.assertEqual(len(gl["discussions"]), 1)
        self.assertIn("[待确认]", gl["discussions"][0]["body"])
        self.assertEqual(gl["discussions"][0]["position"]["new_line"], 2)

    def test_adversarial_dismissed_requires_verified_counter_evidence(self) -> None:
        self.write("routes.py", "def endpoint(user, oid):\n    check_owner(user, oid)\n    return remove_order(oid)\n")
        self.write("orders.py", "def remove_order(oid):\n    return db_remove(oid)\n")
        base = self.commit("base")
        self.write("orders.py", "def remove_order(oid):\n    return db_force_remove(oid)\n")
        self.commit("update remove")
        context = diff_context.build_context(self.repo, base)
        dismissed_ok = self.candidate(
            [self.evidence("orders.py", 2, "    return db_force_remove(oid)")],
            source="red",
            disposition="dismissed",
            defense={
                "basis": "guarded_upstream",
                "reason": "Caller checks ownership before invoking remove_order.",
                "counter_evidence": [
                    self.evidence("routes.py", 2, "    check_owner(user, oid)"),
                ],
            },
        )
        dismissed_fake = self.candidate(
            [self.evidence("orders.py", 2, "    return db_force_remove(oid)")],
            source="red",
            disposition="dismissed",
            defense={
                "reason": "Claimed guard that does not exist.",
                "counter_evidence": [
                    self.evidence("routes.py", 2, "    nonexistent_guard()"),
                ],
            },
        )
        clean = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["orders.py"],
            "findings": [dismissed_ok],
        }, diff_context=context)
        self.assertEqual(clean["verdict"], "approve")
        self.assertEqual(clean["stats"]["dismissed_count"], 1)
        self.assertEqual(clean["stats"]["adversarial"]["dismissed_count"], 1)
        self.assertIn("已证伪候选项", render_report.render_markdown(clean))

        tampered = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["orders.py"],
            "findings": [dismissed_fake],
        }, diff_context=context)
        self.assertEqual(tampered["verdict"], "comment")
        self.assertEqual(tampered["stats"]["dismissed_count"], 0)
        self.assertEqual(tampered["stats"]["adversarial"]["rejected_dismissals_count"], 1)
        self.assertEqual(tampered["rejected"][0]["reason"], "snippet_mismatch")

    def test_diff_snippet_tolerates_indentation_and_checks_line_count(self) -> None:
        self.write("calc.py", "def f(x):\n    return x + 1\n")
        base = self.commit("base")
        self.write("calc.py", "def f(x):\n    return x + 2\n")
        self.commit("bump")
        context = diff_context.build_context(self.repo, base)
        stripped_indent = self.candidate([self.evidence("calc.py", 2, "return x + 2")])
        bad_span = self.candidate([{"file": "calc.py", "start_line": 1, "end_line": 2, "snippet": "return x + 2", "side": "new"}])
        result = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["calc.py"],
            "findings": [stripped_indent, bad_span],
        }, diff_context=context)
        self.assertEqual(result["stats"]["verified_count"], 1)
        self.assertEqual(result["findings"][0]["evidence"][0]["snippet"], "    return x + 2")
        self.assertEqual(result["rejected"][0]["reason"], "snippet_mismatch")

    def test_diff_triage_and_large_patch_chunking(self) -> None:
        self.write("auth.py", "def login(u):\n    return True\n")
        self.write("blob.txt", "line\n")
        base = self.commit("base")
        self.write("auth.py", "def login(u, token):\n    return check_jwt(token)\n")
        self.write("blob.txt", "".join(f"row {i} payload\n" for i in range(10000)))
        head = self.commit("auth and large text")
        context = diff_context.build_context(self.repo, base, head)
        self.assertTrue(context["triage"]["adversarial_recommended"])
        self.assertIn("security_boundary", context["triage"]["adversarial_triggers"])
        files = {item["new_path"]: item for item in context["files"]}
        self.assertEqual(files["blob.txt"]["skipped"], "patch_too_large")

        chunk = diff_context.extract_file_patch(self.repo, base, head, "blob.txt", exact_base=True, offset=0, max_bytes=512)
        self.assertTrue(chunk["has_more"])
        self.assertGreater(chunk["total_bytes"], 512)

        verified = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["auth.py", "blob.txt"],
            "reviewed_large_files": ["blob.txt"],
            "findings": [],
        }, diff_context=context)
        self.assertEqual(verified["diff"]["coverage"]["status"], "complete")
        self.assertEqual(verified["verdict"], "approve")

        self.write("docs.md", "Security guide mentioning jwt and password handling.\n")
        doc_head = self.commit("add docs only")
        doc_ctx = diff_context.build_context(self.repo, head, doc_head, exact_base=True)
        self.assertEqual(doc_ctx["files"][0]["risk_signals"], [])
        self.assertFalse(doc_ctx["triage"]["adversarial_recommended"])

    def test_project_context_transitive_includes_and_external_compile_commands(self) -> None:
        (self.repo / "src").mkdir()
        self.write("src/base.h", "int api(int x);\n")
        self.write("src/mid.h", '#include "base.h"\n')
        self.write("src/impl.cpp", '#include "mid.h"\nint run() { return api(1); }\n')
        base = self.commit("base")
        self.write("src/base.h", "int api(int x, int y);\n")
        head = self.commit("update api")
        ext_db = self.repo / ".review/ci_compile_commands.json"
        ext_db.parent.mkdir(parents=True)
        ext_db.write_text(json.dumps([
            {"file": "src/impl.cpp", "arguments": ["qcc", "-Vgcc_ntoaarch64le", "-D__QNXNTO__", "-fno-exceptions", "src/impl.cpp"]},
        ]), encoding="utf-8")
        diff = diff_context.build_context(self.repo, base, head, exact_base=True)
        diff_file = self.repo / ".review/diff.json"
        diff_file.write_text(json.dumps(diff), encoding="utf-8")
        self.cli(
            "project_context.py",
            "--diff-context", str(diff_file),
            "--compile-commands", str(ext_db),
            "--out", ".review/proj.json",
        )
        data = json.loads((self.repo / ".review/proj.json").read_text(encoding="utf-8"))
        self.assertEqual(data["new"]["transitive_include_candidates"]["src/base.h"]["files"], ["src/impl.cpp"])
        variants = data["new"]["compilation_variants"]["ci_compile_commands.json"]
        self.assertEqual(variants[0]["defines"], ["__QNXNTO__"])
        self.assertIn("-fno-exceptions", variants[0]["target_flags"])
        self.assertIn("-Vgcc_ntoaarch64le", variants[0]["target_flags"])

    def test_unaddressed_high_static_in_diff_triggers_comment(self) -> None:
        (self.repo / "src").mkdir()
        self.write("src/app.py", "def f():\n    return 1\n")
        base = self.commit("base")
        self.write("src/app.py", "import os\ndef f(x):\n    return os.system(x)\n")
        head = self.commit("shell call")
        context = diff_context.build_context(self.repo, base, head, exact_base=True)
        sarif = self.repo / ".review/ci.sarif"
        sarif.parent.mkdir(parents=True)
        sarif.write_text(json.dumps({
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {"name": "semgrep"}},
                "results": [{
                    "ruleId": "python.lang.security.audit.os-system",
                    "level": "error",
                    "message": {"text": "Avoid os.system with untrusted input."},
                    "locations": [{"physicalLocation": {
                        "artifactLocation": {"uri": "file:///ci/runner/work/src/app.py"},
                        "region": {"startLine": 3, "endLine": 3},
                    }}],
                }],
            }],
        }), encoding="utf-8")
        static_res = run_static.import_sarif(
            self.repo, [sarif], [], strip_prefixes=["/ci/runner/work"], diff_context=context,
        )
        self.assertEqual(static_res["in_diff_count"], 1)
        self.assertEqual(static_res["issues"][0]["rule_id"], "python.lang.security.audit.os-system")

        unaddressed = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["src/app.py"],
            "findings": [],
        }, static_data=static_res, diff_context=context)
        self.assertEqual(unaddressed["verdict"], "comment")
        self.assertEqual(len(unaddressed["unaddressed_static_in_diff"]), 1)
        self.assertIn("未处理的变更内静态高危告警", render_report.render_markdown(unaddressed))

        addressed = verify_findings.verify_payload(self.repo, {
            "diff": self.diff_binding(context),
            "reviewed_files": ["src/app.py"],
            "findings": [self.candidate(
                [self.evidence("src/app.py", 3, "    return os.system(x)")],
                rule_id="SEC-CMD-01",
            )],
        }, static_data=static_res, diff_context=context)
        self.assertEqual(addressed["verdict"], "request_changes")
        self.assertNotIn("unaddressed_static_in_diff", addressed)

    def test_review_cli_prepare_and_finalize_diff_pipeline(self) -> None:
        (self.repo / "src").mkdir()
        self.write("AGENTS.md", "Keep public C API binary compatible.\n")
        self.write("src/.clang-tidy", "Checks: '*'\n")
        self.write("src/base.h", "int decode(int x);\n")
        self.write("src/mid.h", '#include "base.h"\n')
        self.write("src/impl.cpp", '#include "mid.h"\nint run() { return decode(1); }\n')
        base = self.commit("base")

        self.write("src/base.h", "int decode(int x, int flags);\n")
        head = self.commit("break decode signature")

        # Mutate working tree after commit to confirm prepare/finalize stay pinned to base/head.
        self.write("AGENTS.md", "Dirty working tree rules.\n")
        self.write("NEW_UNCOMMITTED.md", "Should not be discovered.\n")

        ext_db = self.repo / ".ci/compile_commands.json"
        ext_db.parent.mkdir(parents=True)
        ext_db.write_text(json.dumps([
            {"file": "src/impl.cpp", "arguments": ["qcc", "-Vgcc_ntoaarch64le", "-D__QNXNTO__", "src/impl.cpp"]},
        ]), encoding="utf-8")

        sarif = self.repo / ".ci/clang.sarif"
        sarif.write_text(json.dumps({
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {"name": "clang-tidy"}},
                "results": [{
                    "ruleId": "misc-unused",
                    "level": "error",
                    "message": {"text": "Signature mismatch"},
                    "locations": [{"physicalLocation": {
                        "artifactLocation": {"uri": "file:///ci/work/src/base.h"},
                        "region": {"startLine": 1, "endLine": 1},
                    }}],
                }],
            }],
        }), encoding="utf-8")

        prep = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "review_cli.py"), "prepare",
                "--repo", str(self.repo),
                "--base", base, "--head", head, "--exact-base",
                "--compile-commands", str(ext_db),
                "--sarif", str(sarif), "--strip-prefix", "/ci/work",
                "--out-dir", ".review",
            ],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(prep.returncode, 0, prep.stderr)
        prep_summary = json.loads(prep.stdout)
        self.assertEqual(prep_summary["mode"], "diff")
        self.assertTrue(prep_summary["native_detected"])
        self.assertTrue(prep_summary["triage"]["adversarial_recommended"])
        self.assertEqual(prep_summary["static_high_in_diff"], 1)
        self.assertIn("AGENTS.md", prep_summary["standards_candidates"])
        self.assertIn("src/.clang-tidy", prep_summary["standards_candidates"])
        self.assertTrue((self.repo / ".review/project-context.json").is_file())
        self.assertTrue((self.repo / ".review/static.json").is_file())
        self.assertTrue((self.repo / ".review/review-brief.md").is_file())

        template = json.loads((self.repo / ".review/candidates.template.json").read_text(encoding="utf-8"))
        template["reviewed_standards"] = [{"file": "AGENTS.md", "applied": "Keep public C API binary compatible."}]
        template["platform_coverage"] = [{
            "target": "QNX ARM64",
            "source_review": "reviewed",
            "notes": "Verified QNX caller src/impl.cpp breaks on signature change.",
            "build": {"status": "not_verified"},
        }]
        template["findings"] = [self.candidate(
            [
                self.evidence("src/impl.cpp", 2, "int run() { return decode(1); }"),
                self.evidence("src/base.h", 1, "int decode(int x, int flags);"),
            ],
            change_reason="decode now requires a second flags parameter.",
        )]
        cand_path = self.repo / ".review/candidates.json"
        cand_path.write_text(json.dumps(template), encoding="utf-8")

        # Re-running prepare with the same inputs must never overwrite an existing candidates.json.
        self.cli(
            "review_cli.py", "prepare",
            "--base", base, "--head", head, "--exact-base",
            "--compile-commands", str(ext_db),
            "--sarif", str(sarif), "--strip-prefix", "/ci/work",
            "--out-dir", ".review",
        )
        self.assertEqual(len(json.loads(cand_path.read_text(encoding="utf-8"))["findings"]), 1)

        fin = subprocess.run(
            [sys.executable, str(SCRIPTS / "review_cli.py"), "finalize", "--repo", str(self.repo), "--dir", ".review"],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(fin.returncode, 0, fin.stderr)
        fin_summary = json.loads(fin.stdout)
        self.assertEqual(fin_summary["verdict"], "request_changes")
        self.assertEqual(fin_summary["unaddressed_static_count"], 0)
        verified_out = json.loads((self.repo / ".review/verified.json").read_text(encoding="utf-8"))
        self.assertEqual(verified_out["static_summary"]["total_issues"], 1)
        self.assertTrue((self.repo / ".review/report.md").is_file())
        self.assertTrue((self.repo / ".review/report.sarif").is_file())
        self.assertTrue((self.repo / ".review/gitlab-comments.json").is_file())
        brief_text = (self.repo / ".review/review-brief.md").read_text(encoding="utf-8")
        self.assertIn((SCRIPTS / "review_cli.py").resolve().as_posix(), brief_text)

    def test_review_cli_full_mode_pipeline(self) -> None:
        (self.repo / "pkg").mkdir()
        self.write("AGENTS.md", "Document public helpers.\n")
        self.write("pkg/mod.py", "def helper(x):\n    return x + 1\n")
        self.commit("init")

        prep = subprocess.run(
            [sys.executable, str(SCRIPTS / "review_cli.py"), "prepare", "--repo", str(self.repo), "--mode", "full", "--out-dir", ".review"],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(prep.returncode, 0, prep.stderr)
        prep_summary = json.loads(prep.stdout)
        self.assertEqual(prep_summary["mode"], "full")
        self.assertTrue((self.repo / ".review/repo-map.json").is_file())
        self.assertTrue((self.repo / ".review/repo-map.md").is_file())

        template = json.loads((self.repo / ".review/candidates.template.json").read_text(encoding="utf-8"))
        template["reviewed_standards"] = [{"file": "AGENTS.md", "applied": "Document public helpers."}]
        (self.repo / ".review/candidates.json").write_text(json.dumps(template), encoding="utf-8")

        fin = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "review_cli.py"), "finalize",
                "--repo", str(self.repo), "--dir", ".review", "--formats", "markdown,sarif",
            ],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(fin.returncode, 0, fin.stderr)
        fin_summary = json.loads(fin.stdout)
        self.assertEqual(fin_summary["mode"], "full")
        self.assertEqual(fin_summary["stats"]["verified_count"], 0)
        self.assertTrue((self.repo / ".review/report.md").is_file())
        self.assertTrue((self.repo / ".review/report.sarif").is_file())
        self.assertFalse((self.repo / ".review/gitlab-comments.json").exists())

    def test_stale_static_diff_id_rejected_and_prepare_cleans_stale_artifacts(self) -> None:
        (self.repo / "src").mkdir()
        self.write("src/app.py", "def f():\n    return 1\n")
        base = self.commit("base")
        self.write("src/app.py", "import os\ndef f(x):\n    return os.system(x)\n")
        head1 = self.commit("first push")

        sarif = self.repo / ".ci/s.sarif"
        sarif.parent.mkdir(parents=True)
        sarif.write_text(json.dumps({
            "version": "2.1.0",
            "runs": [{
                "tool": {"driver": {"name": "semgrep"}},
                "results": [{
                    "ruleId": "os-system",
                    "level": "error",
                    "message": {"text": "Avoid os.system"},
                    "locations": [{"physicalLocation": {
                        "artifactLocation": {"uri": "src/app.py"},
                        "region": {"startLine": 3, "endLine": 3},
                    }}],
                }],
            }],
        }), encoding="utf-8")

        self.cli(
            "review_cli.py", "prepare",
            "--base", base, "--head", head1, "--exact-base",
            "--sarif", str(sarif), "--run-static",
            "--out-dir", ".review",
        )
        old_static = json.loads((self.repo / ".review/static.json").read_text(encoding="utf-8"))
        tool_names = {t["tool"] for t in old_static["tools"]}
        self.assertIn("semgrep", tool_names)
        self.assertGreater(len(old_static["tools"]), 1)

        # Push a second commit and verify stale static.json is rejected on diff_id mismatch.
        self.write("src/app.py", "def f(x):\n    return x\n")
        head2 = self.commit("fix push")
        diff2 = diff_context.build_context(self.repo, base, head2, exact_base=True)
        with self.assertRaisesRegex(ValueError, "diff_id"):
            verify_findings.verify_payload(
                self.repo,
                {"diff": self.diff_binding(diff2), "reviewed_files": ["src/app.py"], "findings": []},
                static_data=old_static,
                diff_context=diff2,
            )

        # Re-running prepare without --sarif removes stale static.json; switching to full removes diff.json.
        self.cli("review_cli.py", "prepare", "--base", base, "--head", head2, "--exact-base", "--out-dir", ".review")
        self.assertFalse((self.repo / ".review/static.json").exists())
        self.cli("review_cli.py", "prepare", "--mode", "full", "--out-dir", ".review")
        self.assertFalse((self.repo / ".review/diff.json").exists())
        self.assertTrue((self.repo / ".review/repo-map.json").is_file())

    def test_gitlab_comments_handles_renames_related_callers_and_start_sha(self) -> None:
        self.write(
            "old_calc.py",
            "def total(items):\n"
            "    subtotal = sum(items)\n"
            "    tax = subtotal * 0.1\n"
            "    return subtotal + tax\n",
        )
        self.write("caller.py", "from new_calc import total\nprint(total([]))\n")
        self.write("pure_old.py", "X = 1\n")
        base = self.commit("base")

        # Move target branch ahead of merge-base to test target/start_sha distinction.
        self.write("target_other.txt", "target branch moved\n")
        target = self.commit("target moved")

        self.git("checkout", "--detach", base)
        self.git("mv", "old_calc.py", "new_calc.py")
        self.git("mv", "pure_old.py", "pure_new.py")
        self.write(
            "new_calc.py",
            "def total(items, discount):\n"
            "    subtotal = sum(items)\n"
            "    tax = subtotal * 0.1\n"
            "    return subtotal + tax\n",
        )
        head = self.commit("rename and break signature")

        context = diff_context.build_context(self.repo, target, head)
        renamed_entry = next(f for f in context["files"] if f["new_path"] == "new_calc.py")
        self.assertEqual(renamed_entry["status"], "R")
        renamed_direct = self.candidate(
            [self.evidence("new_calc.py", 1, "def total(items, discount):")],
            title="Direct issue on renamed file",
        )
        related_caller = self.candidate(
            [
                self.evidence("caller.py", 2, "print(total([]))"),
                self.evidence("new_calc.py", 1, "def total(items, discount):"),
            ],
            title="Caller breaks on signature change",
        )
        pure_rename_ev = self.evidence("pure_old.py", 1, "X = 1", "old")
        pure_rename_ev["change_kind"] = "path"
        pure_rename = self.candidate([pure_rename_ev], title="Import path breaks on pure rename")

        verified = verify_findings.verify_payload(
            self.repo,
            {
                "diff": self.diff_binding(context),
                "reviewed_files": ["new_calc.py", "pure_new.py"],
                "findings": [renamed_direct, related_caller, pure_rename],
            },
            diff_context=context,
        )
        gl = json.loads(render_report.render_gitlab_comments(verified))
        by_title = {d["body"].splitlines()[0]: d for d in gl["discussions"]}

        direct_disc = next(v for k, v in by_title.items() if "Direct issue" in k)
        self.assertTrue(direct_disc["inline"])
        self.assertEqual(direct_disc["position"]["old_path"], "old_calc.py")
        self.assertEqual(direct_disc["position"]["new_path"], "new_calc.py")
        self.assertEqual(direct_disc["position"]["new_line"], 1)
        self.assertEqual(direct_disc["position"]["base_sha"], base)
        self.assertEqual(direct_disc["position"]["start_sha"], target)
        self.assertEqual(direct_disc["position"]["head_sha"], head)

        caller_disc = next(v for k, v in by_title.items() if "Caller breaks" in k)
        self.assertTrue(caller_disc["inline"])
        self.assertEqual(caller_disc["position"]["old_path"], "old_calc.py")
        self.assertEqual(caller_disc["position"]["new_path"], "new_calc.py")
        self.assertEqual(caller_disc["position"]["new_line"], 1)
        self.assertEqual(caller_disc["affected_file"], "caller.py")
        self.assertEqual(caller_disc["affected_line"], 2)
        self.assertIn("`caller.py:2-2`", caller_disc["body"])

        pure_disc = next(v for k, v in by_title.items() if "pure rename" in k)
        self.assertFalse(pure_disc["inline"])
        self.assertNotIn("position", pure_disc)
        self.assertEqual(pure_disc["file"], "pure_old.py")

        override_gl = json.loads(render_report.render_gitlab_comments(verified, start_sha="1" * 40))
        override_inline = [d for d in override_gl["discussions"] if d.get("inline")]
        self.assertTrue(all(d["position"]["start_sha"] == "1" * 40 for d in override_inline))

    def test_project_context_multiple_compile_commands_directory_and_qnx_v_flag(self) -> None:
        (self.repo / "src").mkdir()
        self.write("src/api.h", "int api(void);\n")
        self.write("src/impl.cpp", '#include "api.h"\nint run() { return api(); }\n')
        base = self.commit("base")
        self.write("src/api.h", "int api(int mode);\n")
        head = self.commit("update api")

        qnx_db = self.repo / ".ci/build-qnx/compile_commands.json"
        android_db = self.repo / ".ci/build-android/compile_commands.json"
        qnx_db.parent.mkdir(parents=True)
        android_db.parent.mkdir(parents=True)
        qnx_db.write_text(json.dumps([
            {
                "directory": "/builds/repo/build",
                "file": "../src/impl.cpp",
                "command": 'qcc -V gcc_ntoaarch64le -D"__QNXNTO__=1" -I"/opt/qnx/include" ../src/impl.cpp',
            }
        ]), encoding="utf-8")
        android_db.write_text(json.dumps([
            {
                "directory": "/builds/repo/src",
                "file": "impl.cpp",
                "arguments": ["clang++", "--target", "aarch64-linux-android33", "-D__ANDROID__", "impl.cpp"],
            }
        ]), encoding="utf-8")

        diff = diff_context.build_context(self.repo, base, head, exact_base=True)
        proj = project_context.collect_project_context(
            self.repo, diff, external_compile_commands=[qnx_db, android_db],
        )
        dbs = proj["new"]["compilation_variants"]
        self.assertIn("build-qnx/compile_commands.json", dbs)
        self.assertIn("build-android/compile_commands.json", dbs)
        qnx_entry = dbs["build-qnx/compile_commands.json"][0]
        self.assertEqual(qnx_entry["file"], "src/impl.cpp")
        self.assertIn("-Vgcc_ntoaarch64le", qnx_entry["target_flags"])
        self.assertIn("__QNXNTO__=1", qnx_entry["defines"])
        self.assertIn("/opt/qnx/include", qnx_entry["include_paths"])
        android_entry = dbs["build-android/compile_commands.json"][0]
        self.assertEqual(android_entry["file"], "src/impl.cpp")
        self.assertIn("aarch64-linux-android33", android_entry["target_flags"])

    def test_extract_file_patch_preserves_utf8_boundaries_and_large_security_triage(self) -> None:
        self.write("auth_big.py", "# 初始版本\n")
        base = self.commit("base")
        self.write(
            "auth_big.py",
            "def verify_jwt(token):\n    return bool(token)\n"
            + "".join(f"# 中文权限校验说明行 {i:05d}：验证租户边界\n" for i in range(4000)),
        )
        head = self.commit("large utf8 security diff")
        context = diff_context.build_context(self.repo, base, head, exact_base=True)
        self.assertEqual(context["files"][0]["skipped"], "patch_too_large")
        self.assertTrue(context["triage"]["adversarial_recommended"])

        assembled: list[str] = []
        offset = 0
        for _ in range(30):
            chunk = diff_context.extract_file_patch(
                self.repo, base, head, "auth_big.py", exact_base=True, offset=offset, max_bytes=101,
            )
            self.assertNotIn("\ufffd", chunk["patch"])
            assembled.append(chunk["patch"])
            if not chunk["has_more"]:
                break
            offset = chunk["next_offset"]
        full_prefix = diff_context.extract_file_patch(
            self.repo, base, head, "auth_big.py", exact_base=True, offset=0, max_bytes=offset + 101,
        )["patch"]
        self.assertTrue(full_prefix.startswith("".join(assembled)))

    def test_uncertain_allows_low_confidence_and_uppercase_dismissed_preexisting(self) -> None:
        self.write("svc.py", "def run(x):\n    return x\n")
        self.write("guard.py", "def check(x):\n    assert x > 0\n")
        base = self.commit("base")
        self.write("svc.py", "def run(x):\n    return x * 2\n")
        head = self.commit("update svc")
        context = diff_context.build_context(self.repo, base, head, exact_base=True)

        low_conf_uncertain = self.candidate(
            [self.evidence("svc.py", 2, "    return x * 2")],
            disposition="uncertain",
            confidence=0.45,
            open_question="Whether caller expects overflow checks.",
        )
        preexisting_dismissed = self.candidate(
            [self.evidence("svc.py", 2, "    return x * 2")],
            attribution="preexisting",
            disposition="DISMISSED",
            defense={
                "reason": "Guarded upstream.",
                "counter_evidence": [self.evidence("guard.py", 2, "    assert x > 0")],
            },
        )
        verified = verify_findings.verify_payload(
            self.repo,
            {
                "diff": self.diff_binding(context),
                "reviewed_files": ["svc.py"],
                "findings": [low_conf_uncertain, preexisting_dismissed],
            },
            min_confidence=0.6,
            diff_context=context,
        )
        self.assertEqual(verified["stats"]["uncertain_count"], 1)
        self.assertEqual(verified["stats"]["dismissed_count"], 1)
        self.assertEqual(verified["stats"]["rejected_count"], 0)
        self.assertEqual(verified["stats"]["preexisting_count"], 0)

    def test_full_mode_discovers_scoped_and_nested_standards(self) -> None:
        (self.repo / "services/billing/sub").mkdir(parents=True)
        (self.repo / "services/other").mkdir(parents=True)
        self.write("AGENTS.md", "root\n")
        self.write("services/AGENTS.md", "services\n")
        self.write("services/billing/AGENTS.md", "billing\n")
        self.write("services/billing/sub/.clang-tidy", "Checks: '*'\n")
        self.write("services/other/AGENTS.md", "other\n")
        self.write("services/billing/app.py", "def bill():\n    return 1\n")
        self.commit("init")

        prep = subprocess.run(
            [
                sys.executable, str(SCRIPTS / "review_cli.py"), "prepare",
                "--repo", str(self.repo), "--mode", "full",
                "--scope", "services/billing", "--out-dir", ".review",
            ],
            cwd=self.repo, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(prep.returncode, 0, prep.stderr)
        summary = json.loads(prep.stdout)
        cands = summary["standards_candidates"]
        self.assertIn("AGENTS.md", cands)
        self.assertIn("services/AGENTS.md", cands)
        self.assertIn("services/billing/AGENTS.md", cands)
        self.assertIn("services/billing/sub/.clang-tidy", cands)
        self.assertNotIn("services/other/AGENTS.md", cands)
