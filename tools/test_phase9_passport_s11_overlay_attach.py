"""Phase-9 enhancement S3/S4 tests: overlay merge and attach layer report.

S3 projects overlay task/decisions/evidence/rules/guard into memory/policy and
records `merged`, without touching session turns or runtime/git. S4 exposes the
same layer statuses in attach reports and never claims a native session.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture  # noqa: E402
from test_phase9_passport_s9_overlay import (  # noqa: E402
    SAMPLE_ROOT_SHA,
    add_git_identity,
    write_overlay,
)
from test_phase9_passport_s6 import (  # noqa: E402
    BANNED_CLAIMS,
    prepare_sample_repo,
)
from test_phase9_passport_s10_capture_git import (  # noqa: E402
    REMOTE,
    build_dirty_repo,
)

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class OverlayMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=SAMPLE_ROOT_SHA,
        )
        add_git_identity(
            self.home,
            SAMPLE_ROOT_SHA,
            "https://github.com/example/lab-booking.git",
        )
        self.out = self.base / "codex.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def detach(self, **kwargs) -> dict:
        return passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            handoff=self.overlay,
            **kwargs,
        )

    def test_overlay_merges_memory_policy_and_guard(self) -> None:
        report = self.detach()
        handoff = load(self.overlay)
        manifest = load(self.out / "manifest.json")
        metadata = manifest["overlay"]

        self.assertEqual(
            metadata["merged"],
            ["task", "decisions", "evidence", "rules", "guard"],
        )
        self.assertTrue(metadata["guard"]["compiled"])
        self.assertGreater(metadata["guard"]["check_count"], 0)
        self.assertIsNone(metadata["guard"]["error"])
        self.assertEqual(metadata["project_source"], "overlay")

        self.assertEqual(
            (self.out / "project" / "handoff.json").read_bytes(),
            self.overlay.read_bytes(),
        )
        task_doc = load(self.out / "memory" / "task.json")
        self.assertEqual(task_doc["status"], "available")
        self.assertEqual(task_doc["source"], "overlay_handoff")
        self.assertEqual(task_doc["task"], handoff["current_task"])
        for name in ("decisions", "evidence"):
            document = load(self.out / "memory" / f"{name}.json")
            self.assertEqual(document["source"], "overlay_handoff")
        rules_doc = load(self.out / "policy" / "rules.json")
        self.assertEqual(rules_doc["source"], "overlay_handoff")
        self.assertEqual(rules_doc["rules"], handoff["rules"])
        self.assertTrue((self.out / "policy" / "rules.md").is_file())
        guard_doc = load(self.out / "policy" / "guard.json")
        self.assertEqual(
            metadata["guard"]["check_count"], len(guard_doc["checks"])
        )
        self.assertTrue((self.out / "policy" / "GUARD.md").is_file())

        self.assertEqual(report["layers"]["memory"], "overlay")
        self.assertEqual(report["layers"]["policy"], "overlay")
        self.assertNotIn("memory_missing", report["warnings"])
        self.assertNotIn("policy_missing", report["warnings"])
        self.assertNotIn("policy_guard_unavailable", report["warnings"])
        self.assertFalse(report["full_agent_transfer"])

        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["layers"]["memory"], "overlay")
        self.assertEqual(inspect["layers"]["policy"], "overlay")
        self.assertEqual(inspect["overlay"], metadata)

    def test_overlay_does_not_change_turns_or_runtime_git(self) -> None:
        plain = self.base / "plain.passport"
        passport_cli.detach_codex(
            THREAD_ID,
            plain,
            repo=str(self.repo),
            codex_home=self.home,
        )
        self.detach()

        self.assertEqual(
            (plain / pc.TURNS_PATH).read_bytes(),
            (self.out / pc.TURNS_PATH).read_bytes(),
        )
        plain_manifest = load(plain / "manifest.json")
        overlay_manifest = load(self.out / "manifest.json")
        self.assertEqual(
            plain_manifest["fidelity"]["messages"],
            overlay_manifest["fidelity"]["messages"],
        )
        self.assertEqual(
            plain_manifest["fidelity"]["tool_calls"],
            overlay_manifest["fidelity"]["tool_calls"],
        )
        plain_git = load(plain / "runtime" / "git" / "baseline.json")
        overlay_git = load(self.out / "runtime" / "git" / "baseline.json")
        for key in ("status", "source", "origin", "layers"):
            self.assertEqual(plain_git.get(key), overlay_git.get(key))

    def test_guard_compile_failure_is_partial(self) -> None:
        with mock.patch("guard.compile_guard", side_effect=RuntimeError("boom")):
            report = self.detach()
        manifest = load(self.out / "manifest.json")
        metadata = manifest["overlay"]
        self.assertEqual(
            metadata["merged"],
            ["task", "decisions", "evidence", "rules"],
        )
        self.assertFalse(metadata["guard"]["compiled"])
        self.assertEqual(metadata["guard"]["check_count"], 0)
        self.assertEqual(metadata["guard"]["error"], "guard_compile_failed")
        self.assertEqual(report["layers"]["memory"], "overlay")
        self.assertEqual(report["layers"]["policy"], "partial")
        self.assertFalse((self.out / "policy" / "guard.json").exists())
        unavailable = load(
            self.out / "policy" / "guard.unavailable.json"
        )
        self.assertEqual(unavailable["reason"], "guard_compile_failed")
        self.assertIn("policy_guard_unavailable", report["warnings"])
        self.assertIn("policy_partial", report["warnings"])

        attach = passport_cli.attach_generic(self.out, self.base / "generic")
        self.assertEqual(attach["layers"]["policy"], "partial")
        self.assertIn("policy_partial", attach["warnings"])

    def test_compile_guard_can_be_disabled(self) -> None:
        report = self.detach(compile_guard=False)
        metadata = load(self.out / "manifest.json")["overlay"]
        self.assertEqual(
            metadata["merged"],
            ["task", "decisions", "evidence", "rules"],
        )
        self.assertFalse(metadata["guard"]["compiled"])
        self.assertEqual(metadata["guard"]["error"], "guard_compile_disabled")
        self.assertEqual(report["layers"]["policy"], "partial")
        self.assertFalse((self.out / "policy" / "guard.json").exists())
        unavailable = load(
            self.out / "policy" / "guard.unavailable.json"
        )
        self.assertEqual(unavailable["reason"], "guard_compile_disabled")


class AttachLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_attach_without_overlay_reports_missing_memory_policy(self) -> None:
        out = self.base / "codex.passport"
        passport_cli.detach_codex(
            THREAD_ID,
            out,
            repo=str(self.repo),
            codex_home=self.home,
        )
        report = passport_cli.attach_generic(out, self.base / "generic")

        self.assertFalse(report["workspace_only"])
        self.assertFalse(report["native_session"])
        self.assertEqual(report["layers"]["memory"], "missing")
        self.assertEqual(report["layers"]["policy"], "missing")
        self.assertIn("memory_missing", report["warnings"])
        self.assertIn("policy_missing", report["warnings"])
        text = passport_cli.render_attach(report)
        self.assertIn("分层：", text)
        self.assertIn("memory=missing", text)
        for phrase in BANNED_CLAIMS:
            self.assertNotIn(phrase, text)
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))

    def test_attach_reports_captured_git_layer(self) -> None:
        head = build_dirty_repo(self.repo)
        add_git_identity(self.home, head, REMOTE)
        out = self.base / "codex.passport"
        passport_cli.detach_codex(
            THREAD_ID,
            out,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
        )
        report = passport_cli.attach_generic(out, self.base / "generic")
        self.assertEqual(report["layers"]["runtime_git"], "current_repo_snapshot")
        self.assertNotIn("git_historical_match_false", report["warnings"])

    def test_workspace_attach_keeps_layers_and_workspace_only(self) -> None:
        sample_base = self.base / "sample"
        sample_base.mkdir()
        passport = sample_base / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_DIR, passport)
        repo = prepare_sample_repo(sample_base)
        report = passport_cli.attach_trae_workspace(
            passport,
            repo,
            sample_base / "workspaces",
            open_workspace=False,
        )
        self.assertTrue(report["workspace_only"])
        self.assertFalse(report["native_session"])
        self.assertFalse(report["native_session_created"])
        self.assertEqual(report["layers"]["runtime_git"], "legacy_materials")
        self.assertEqual(report["layers"]["memory"], "full")
        self.assertEqual(report["layers"]["policy"], "full")
        self.assertIn("workspace_only_attach", report["warnings"])
        self.assertIn("native_session_not_created", report["warnings"])
        text = passport_cli.render_attach(report)
        for phrase in BANNED_CLAIMS:
            self.assertNotIn(phrase, text)
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
