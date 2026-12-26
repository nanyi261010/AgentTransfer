"""Phase-9 S2 tests: legacy detach identity/fidelity and inspect reports.

Scope: only `detach --source legacy` and `inspect`. No Codex/TRAE adapters are
exercised; requesting them must return `source_unavailable` without fallback.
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

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

LEGACY_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
LEGACY_BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"

BANNED_CLAIMS = ("完整转移", "原生 Session 已水合", "会话拓扑完整", "已水合")


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def selected_message_count(handoff: dict) -> int:
    total = 0
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            if session["selection"].get("selected"):
                total += len(session["messages"])
    return total


def run_cli(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = passport_cli.main(argv)
    return code, buffer.getvalue()


class LegacyDetachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def detach(self, source: Path = LEGACY_HANDOFF, name: str = "demo.passport"):
        out = self.base / name
        report = passport_cli.detach_legacy(source, out)
        return out, report

    def test_detach_writes_a_valid_passport(self):
        out, report = self.detach()
        summary = pc.validate_passport(out)
        expected = selected_message_count(load(LEGACY_HANDOFF))
        self.assertEqual(summary["agent_id"], report["agent_id"])
        self.assertEqual(summary["turn_count"], expected)
        self.assertEqual(summary["message_count"], expected)
        self.assertEqual(summary["tool_call_count"], 0)
        self.assertTrue((out / "project" / "handoff.json").is_file())
        self.assertEqual(len(pc.read_jsonl(out / pc.TURNS_PATH)), expected)
        self.assertEqual(report["input_kind"], "handoff")

    def test_agent_identity_is_not_fabricated(self):
        out, _ = self.detach()
        agent = pc.read_json(out / "agent.json")
        handoff = load(LEGACY_HANDOFF)
        project = handoff["source_and_scope"]["project"]

        self.assertEqual(agent["identity_source"], "legacy_unknown")
        self.assertEqual(agent["display_name_source"], "unknown")
        self.assertFalse(agent["model"]["known"])
        self.assertEqual(agent["model"]["provider"], "unknown")
        self.assertEqual(agent["model"]["name"], "unknown")
        self.assertIsNone(agent["system_prompt_ref"])
        self.assertEqual(agent["role"], "unknown")
        self.assertEqual(agent["goals"], [])
        self.assertEqual(agent["capabilities"], [])
        self.assertEqual(agent["source_host"]["tool"], "multiple")

        self.assertNotEqual(agent["display_name"], project["display_name"])
        self.assertNotIn(project["display_name"], agent["display_name"])
        self.assertNotIn(project["project_key"], agent["agent_id"])
        self.assertTrue(agent["agent_id"].startswith("agent-legacy-"))

    def test_manifest_fidelity_is_honest(self):
        out, _ = self.detach()
        manifest = pc.read_json(out / "manifest.json")
        fidelity = manifest["fidelity"]

        self.assertEqual(manifest["source"]["kind"], "legacy")
        self.assertEqual(fidelity["identity"], "legacy_unknown")
        self.assertIn(fidelity["messages"], ("partial", "full"))
        self.assertEqual(fidelity["messages"], "partial")
        self.assertEqual(fidelity["tool_calls"], "missing")
        self.assertEqual(fidelity["runtime_git"], "full")
        self.assertEqual(fidelity["runtime_env"], "names_only")
        self.assertEqual(fidelity["system_prompt"], "missing")
        self.assertEqual(fidelity["model"], "unknown")

    def test_project_handoff_is_copied_verbatim(self):
        out, _ = self.detach()
        self.assertEqual(
            (out / "project" / "handoff.json").read_bytes(),
            LEGACY_HANDOFF.read_bytes(),
        )

    def test_report_states_not_a_full_agent_transfer(self):
        _, report = self.detach()
        self.assertFalse(report["full_agent_transfer"])
        self.assertTrue(report["agent_id_generated"])
        self.assertIn("不是完整 agent 转移", report["statement"])
        for warning in (
            "identity_legacy_unknown",
            "tool_calls_missing",
            "system_prompt_missing",
            "model_unknown",
            "agent_id_generated",
            "not_full_agent_transfer",
        ):
            self.assertIn(warning, report["warnings"])
        joined = "\n".join(report["missing"])
        for field in ("agent_identity", "tool_calls", "system_prompt", "model", "runtime_env"):
            self.assertIn(field, joined)

    def test_identity_is_stable_for_the_same_source(self):
        _, first = self.detach(name="first.passport")
        _, second = self.detach(name="second.passport")
        self.assertEqual(first["agent_id"], second["agent_id"])
        self.assertEqual(first["passport_id"], second["passport_id"])

    def test_detach_refuses_non_empty_output(self):
        out = self.base / "busy.passport"
        out.mkdir()
        (out / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(pc.PassportError):
            passport_cli.detach_legacy(LEGACY_HANDOFF, out)

    @unittest.skipUnless(LEGACY_BUNDLE.is_file(), "legacy bundle fixture is not built")
    def test_bundle_detach_uses_embedded_handoff(self):
        import agenttransfer

        out, report = self.detach(source=LEGACY_BUNDLE, name="bundle.passport")
        bundle = agenttransfer.read_bundle(LEGACY_BUNDLE)
        self.assertEqual(report["input_kind"], "bundle")
        self.assertEqual(
            (out / "project" / "handoff.json").read_bytes(),
            bundle["files"]["handoff.json"],
        )

    def test_passport_text_has_no_overclaim(self):
        out, report = self.detach()
        texts = [
            json.dumps(report, ensure_ascii=False),
            (out / "agent.json").read_text(encoding="utf-8"),
            (out / "manifest.json").read_text(encoding="utf-8"),
        ]
        for text in texts:
            for phrase in BANNED_CLAIMS:
                self.assertNotIn(phrase, text)


class InspectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "inspect.passport"
        passport_cli.detach_legacy(LEGACY_HANDOFF, self.out)

    def tearDown(self):
        self.temp.cleanup()

    def test_inspect_lists_missing_fields(self):
        report = passport_cli.inspect_passport(self.out)
        expected = selected_message_count(load(LEGACY_HANDOFF))
        self.assertEqual(report["identity_source"], "legacy_unknown")
        self.assertEqual(report["source_kind"], "legacy")
        self.assertEqual(report["source_host"]["tool"], "multiple")
        self.assertEqual(report["turn_count"], expected)
        self.assertEqual(report["message_count"], expected)
        self.assertEqual(report["tool_call_count"], 0)
        self.assertFalse(report["full_agent_transfer"])
        self.assertIn("不是完整 agent 转移", report["statement"])

        joined = "\n".join(report["missing"])
        for field in ("agent_identity", "tool_calls", "system_prompt", "model", "runtime_env"):
            self.assertIn(field, joined)

    def test_inspect_marks_runtime_git_as_not_migrated(self):
        report = passport_cli.inspect_passport(self.out)
        self.assertTrue(any("runtime/git" in item for item in report["missing"]))

    def test_inspect_echoes_manifest_fidelity(self):
        report = passport_cli.inspect_passport(self.out)
        manifest = pc.read_json(self.out / "manifest.json")
        self.assertEqual(report["fidelity"], manifest["fidelity"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_detach_and_inspect_json(self):
        out = self.base / "cli.passport"
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "legacy",
                "--bundle",
                str(LEGACY_HANDOFF),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        detach_report = json.loads(stdout)
        self.assertTrue(detach_report["ok"])
        self.assertFalse(detach_report["full_agent_transfer"])
        self.assertIn("agent_id", detach_report)

        code, stdout = run_cli(["inspect", "--passport", str(out), "--json"])
        self.assertEqual(code, 0)
        inspect_report = json.loads(stdout)
        self.assertTrue(inspect_report["ok"])
        self.assertTrue(inspect_report["missing"])
        self.assertIn("tool_calls", "\n".join(inspect_report["missing"]))

    def test_inspect_default_prints_human_and_json(self):
        out = self.base / "human.passport"
        code, _ = run_cli(
            ["detach", "--source", "legacy", "--bundle", str(LEGACY_HANDOFF), "--out", str(out)]
        )
        self.assertEqual(code, 0)
        code, stdout = run_cli(["inspect", "--passport", str(out)])
        self.assertEqual(code, 0)
        self.assertIn("缺失字段", stdout)
        self.assertIn("--- JSON ---", stdout)
        report = json.loads(stdout.split("--- JSON ---", 1)[1].strip())
        self.assertTrue(report["missing"])
        for phrase in BANNED_CLAIMS:
            self.assertNotIn(phrase, stdout)

    def test_codex_source_returns_source_unavailable(self):
        out = self.base / "codex.passport"
        empty_home = self.base / "empty-codex"
        empty_home.mkdir()
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "codex",
                "--session",
                "missing-session",
                "--codex-home",
                str(empty_home),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "source_unavailable")
        self.assertFalse(out.exists())

    def test_legacy_requires_bundle(self):
        out = self.base / "missing.passport"
        code, stdout = run_cli(["detach", "--source", "legacy", "--out", str(out), "--json"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertEqual(payload["error"]["code"], "passport_error")
        self.assertIn("--bundle", payload["error"]["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
