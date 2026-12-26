"""Phase-9 S5 tests: memory/task/decisions/evidence and policy/rules/guard.

Legacy tests use the real sample handoff and reuse guard.py's compiler. The
Codex test reuses the synthetic S3 fixture and checks explicit unavailable
facts. No guard judgment is re-implemented here.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import at_common  # noqa: E402
import guard  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
import test_phase9_passport_s3 as s3fixture  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
LEGACY_HANDOFF = LEGACY_DIR / "handoff.json"

EXPECTED_COUNTS = {
    "active": 8,
    "superseded": 1,
    "abandoned": 1,
    "unresolved": 1,
}
POLICY_BANNED = (
    "以策略为中心",
    "以 policy 为中心",
    "策略中心",
    "政策中心",
    "policy 是核心",
    "产品中心",
)
OVERCLAIM_BANNED = (
    "完整转移",
    "原生 Session 已水合",
    "会话拓扑完整",
    "已水合",
)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_cli(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = passport_cli.main(argv)
    return code, buffer.getvalue()


class LegacyMemoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "legacy-s5.passport"
        self.handoff = load(LEGACY_HANDOFF)
        self.report = passport_cli.detach_legacy(LEGACY_DIR, self.out)

    def tearDown(self):
        self.temp.cleanup()

    def test_task_rules_and_decisions_are_verbatim(self):
        task_doc = load(self.out / "memory" / "task.json")
        decisions = load(self.out / "memory" / "decisions.json")
        policy_rules = load(self.out / "policy" / "rules.json")

        self.assertEqual(task_doc["status"], "available")
        self.assertEqual(task_doc["task"], self.handoff["current_task"])
        self.assertEqual(task_doc["counts"]["frozen_tests"], 2)
        self.assertEqual(decisions["status"], "available")
        self.assertEqual(decisions["rules"], self.handoff["rules"])
        self.assertEqual(decisions["rule_count"], len(self.handoff["rules"]))
        self.assertEqual(decisions["counts"], EXPECTED_COUNTS)
        self.assertEqual(policy_rules["status"], "available")
        self.assertEqual(policy_rules["rules"], self.handoff["rules"])
        self.assertEqual(policy_rules["counts"], EXPECTED_COUNTS)
        self.assertIn("guard.py", policy_rules["note"])

    def test_evidence_is_openable_and_matches_refs(self):
        evidence = load(self.out / "memory" / "evidence.json")
        self.assertEqual(evidence["status"], "available")
        self.assertEqual(evidence["counts"]["evidence_ids"], 19)
        self.assertEqual(evidence["counts"]["rule_refs"], 19)
        self.assertEqual(evidence["limitations"], [])

        refs = {}
        for rule in self.handoff["rules"]:
            for ref in rule["evidence_refs"]:
                refs[ref["evidence_id"]] = ref
        self.assertEqual(len(evidence["evidence"]), len(refs))
        for entry in evidence["evidence"]:
            ref = refs[entry["evidence_id"]]
            self.assertEqual(entry["quote"], ref["quote"])
            self.assertEqual(entry["text_span"], ref["text_span"])
            self.assertTrue(entry["rule_ids"])
            self.assertIsNotNone(entry["source"])

        evidence_md = (self.out / "project" / "evidence.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("# 证据原文", evidence_md)
        for evidence_id in refs:
            self.assertIn(evidence_id, evidence_md)
        first_quote = next(iter(refs.values()))["quote"].splitlines()[0]
        self.assertIn(first_quote, evidence_md)
        self.assertTrue((self.out / "project" / "handoff.md").is_file())

    def test_guard_is_existing_compiler_output(self):
        stored = load(self.out / "policy" / "guard.json")
        expected = guard.compile_guard(
            self.handoff,
            pc.sha256_bytes(LEGACY_HANDOFF.read_bytes()),
            generated_at=stored["generated_at"],
        )
        self.assertEqual(stored, expected)
        self.assertEqual(
            stored["handoff_sha256"], pc.sha256_bytes(LEGACY_HANDOFF.read_bytes())
        )

        rules_md = (self.out / "policy" / "rules.md").read_text(encoding="utf-8")
        self.assertIn("# 规则投影", rules_md)
        self.assertIn("不得重新启用", rules_md)
        self.assertIn("不得自行推断", rules_md)
        self.assertTrue((self.out / "policy" / "GUARD.md").is_file())

    def test_inspect_reports_rule_counts_and_memory_policy(self):
        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["rule_counts"], EXPECTED_COUNTS)
        self.assertEqual(inspect["memory"]["task"]["status"], "available")
        self.assertEqual(inspect["memory"]["task"]["task_status"], "in_progress")
        self.assertEqual(inspect["memory"]["decisions"]["status"], "available")
        self.assertEqual(inspect["memory"]["evidence"]["evidence_count"], 19)
        self.assertEqual(inspect["policy"]["status"], "available")
        self.assertEqual(inspect["policy"]["guard_status"], "compiled")
        self.assertFalse(
            any("memory/" in item or "policy/guard" in item for item in inspect["missing"])
        )

        text = passport_cli.render_inspect(inspect)
        self.assertIn("规则计数：active 8 / superseded 1 / abandoned 1 / unresolved 1", text)
        self.assertIn("memory/：task=available", text)
        self.assertIn("policy/：rules=available，guard=compiled", text)

    def test_memory_and_policy_files_are_checksummed(self):
        manifest = load(self.out / "manifest.json")
        expected = [
            "memory/task.json",
            "memory/decisions.json",
            "memory/evidence.json",
            "policy/rules.json",
            "policy/rules.md",
            "policy/guard.json",
            "policy/GUARD.md",
        ]
        for relative in expected:
            self.assertIn(relative, manifest["checksums"])
            self.assertEqual(
                manifest["checksums"][relative],
                pc.tagged_sha256(self.out / relative),
            )
        pc.validate_passport(self.out)

    def test_old_renderers_remain_callable(self):
        evidence_md = at_common.render_evidence_md(self.handoff)
        self.assertIn("# 证据原文", evidence_md)
        instructions = at_common.render_instructions_md(
            self.handoff,
            Path("workspace"),
            Path("materials"),
            "existing",
        )
        self.assertIn("接手指令", instructions)
        self.assertIn("evidence.md", instructions)

    def test_no_policy_centered_copy(self):
        texts = [
            json.dumps(self.report, ensure_ascii=False),
            json.dumps(passport_cli.inspect_passport(self.out), ensure_ascii=False),
            (self.out / "memory" / "task.json").read_text(encoding="utf-8"),
            (self.out / "memory" / "decisions.json").read_text(encoding="utf-8"),
            (self.out / "memory" / "evidence.json").read_text(encoding="utf-8"),
            (self.out / "policy" / "rules.json").read_text(encoding="utf-8"),
            (self.out / "policy" / "rules.md").read_text(encoding="utf-8"),
            (self.out / "policy" / "GUARD.md").read_text(encoding="utf-8"),
        ]
        for text in texts:
            for phrase in POLICY_BANNED + OVERCLAIM_BANNED:
                self.assertNotIn(phrase, text)


class CodexMemoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = s3fixture.create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex-s5.passport"
        self.report = passport_cli.detach_codex(
            s3fixture.THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_codex_memory_and_policy_are_unavailable(self):
        task_doc = load(self.out / "memory" / "task.json")
        decisions = load(self.out / "memory" / "decisions.json")
        evidence = load(self.out / "memory" / "evidence.json")
        policy_rules = load(self.out / "policy" / "rules.json")
        guard_unavailable = load(
            self.out / "policy" / "guard.unavailable.json"
        )

        self.assertEqual(task_doc["status"], "unavailable")
        self.assertIsNone(task_doc["task"])
        self.assertEqual(decisions["status"], "unavailable")
        self.assertEqual(decisions["rules"], [])
        self.assertEqual(decisions["counts"], {status: 0 for status in passport_cli.RULE_STATUSES})
        self.assertEqual(evidence["status"], "unavailable")
        self.assertEqual(evidence["evidence"], [])
        self.assertEqual(policy_rules["status"], "unavailable")
        self.assertEqual(policy_rules["rules"], [])
        self.assertEqual(guard_unavailable["status"], "unavailable")
        self.assertFalse((self.out / "policy" / "guard.json").exists())
        self.assertTrue((self.out / "policy" / "rules.md").is_file())

        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(
            inspect["rule_counts"], {status: 0 for status in passport_cli.RULE_STATUSES}
        )
        self.assertEqual(inspect["policy"]["guard_status"], "unavailable")
        self.assertEqual(inspect["policy"]["status"], "unavailable")
        for warning in (
            "memory_task_unavailable",
            "memory_decisions_unavailable",
            "memory_evidence_unavailable",
            "policy_rules_unavailable",
            "policy_guard_unavailable",
        ):
            self.assertIn(warning, inspect["warnings"])
        self.assertTrue(
            any("memory/task" in item for item in inspect["missing"])
        )
        self.assertTrue(
            any("policy/guard" in item for item in inspect["missing"])
        )

    def test_codex_checksums_cover_memory_policy(self):
        manifest = load(self.out / "manifest.json")
        for relative in (
            "memory/task.json",
            "memory/decisions.json",
            "memory/evidence.json",
            "policy/rules.json",
            "policy/rules.md",
            "policy/guard.unavailable.json",
        ):
            self.assertIn(relative, manifest["checksums"])
        pc.validate_passport(self.out)


class MemoryPolicyCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_cli_detach_and_inspect_show_rule_counts(self):
        out = self.base / "cli-s5.passport"
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "legacy",
                "--bundle",
                str(LEGACY_DIR),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(report["rule_counts"], EXPECTED_COUNTS)
        self.assertEqual(report["policy"]["guard_status"], "compiled")

        code, stdout = run_cli(["inspect", "--passport", str(out), "--json"])
        self.assertEqual(code, 0)
        inspect = json.loads(stdout)
        self.assertEqual(inspect["rule_counts"], EXPECTED_COUNTS)
        self.assertEqual(inspect["memory"]["evidence"]["evidence_count"], 19)
        self.assertEqual(inspect["policy"]["guard_status"], "compiled")


if __name__ == "__main__":
    unittest.main(verbosity=2)
