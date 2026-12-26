"""S3-1: explicit disk-only detach (no conversation read).

Run: python tools/test_s3_1_disk_only.py -v
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402

SAMPLE_HANDOFF = ROOT / "sample" / "lab-booking-handoff"
SAMPLE_REPO = ROOT / "sample" / "lab-booking"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip()


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_HANDOFF.is_dir(), "git or sample handoff unavailable"
)
class LegacyDiskOnlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s3-1-legacy-")
        self.base = Path(self.temp.name)
        self.passport = self.base / "legacy-disk.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_legacy_disk_only_skips_turns_and_decisions(self) -> None:
        report = passport_cli.detach_legacy(
            SAMPLE_HANDOFF, self.passport, disk_only=True
        )
        self.assertTrue(report["disk_only"])
        self.assertTrue(report["conversation_skipped"])
        self.assertGreater(report["skipped_message_count"], 0)
        self.assertEqual(report["turn_count"], 0)
        self.assertEqual(report["message_count"], 0)
        self.assertEqual(
            report["fidelity"]["layers"]["conversation"]["status"], "unavailable"
        )
        self.assertEqual(report["memory"]["decisions"]["status"], "missing")
        self.assertTrue(
            any(
                item.startswith("memory/decisions: missing")
                for item in report["missing"]
            )
        )
        self.assertEqual(report["policy"]["status"], "available")
        self.assertGreater(report["rule_counts"]["active"], 0)
        self.assertIn("disk_only_no_conversation", report["warnings"])

        inspected = passport_cli.inspect_passport(self.passport)
        self.assertEqual(
            inspected["fidelity"]["layers"]["conversation"]["status"], "unavailable"
        )
        self.assertEqual(inspected["turn_count"], 0)
        self.assertEqual(inspected["memory"]["decisions"]["status"], "missing")
        self.assertTrue(inspected["policy"]["rules_path"])

    def test_attach_disk_only_passport_reports_conversation_unavailable(self) -> None:
        passport_cli.detach_legacy(SAMPLE_HANDOFF, self.passport, disk_only=True)
        handoff = json.loads(
            (SAMPLE_HANDOFF / "handoff.json").read_text(encoding="utf-8")
        )
        repo = self.base / "attach-repo"
        shutil.copytree(SAMPLE_REPO, repo)
        subprocess.run(
            ["git", "-C", str(repo), "config", "core.autocrlf", "false"],
            check=True,
            capture_output=True,
        )
        git(repo, "reset", "--hard", handoff["git_scene"]["baseline_commit"]["sha"])
        git(repo, "clean", "-fdx")
        report = passport_cli.attach_trae_workspace(
            self.passport,
            repo,
            self.base / "workspaces",
            open_workspace=False,
        )
        conversation = next(
            item
            for item in report["missing_layers"]
            if item["layer"] == "conversation"
        )
        self.assertEqual(conversation["status"], "unavailable")


@unittest.skipUnless(shutil.which("git"), "git is unavailable")
class TraeDiskOnlyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s3-1-trae-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        git(self.repo, "init")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Disk Only")
        (self.repo / "README.md").write_text("disk only\n", encoding="utf-8")
        (self.repo / "requirements.txt").write_text(
            "agenttransfer-s3-1-not-installed==0.0.1\n", encoding="utf-8"
        )
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        self.passport = self.base / "trae-disk.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_trae_disk_only_captures_disk_layers(self) -> None:
        report = passport_cli.detach_trae(
            "disk-only",
            self.passport,
            repo=str(self.repo),
            disk_only=True,
        )
        self.assertTrue(report["disk_only"])
        self.assertEqual(report["turn_count"], 0)
        self.assertEqual(report["message_count"], 0)
        self.assertEqual(report["source_host"]["tool"], "TRAE")
        self.assertEqual(
            report["fidelity"]["layers"]["conversation"]["status"], "unavailable"
        )
        self.assertEqual(report["runtime"]["git"]["status"], "available")
        self.assertEqual(report["memory"]["decisions"]["status"], "missing")
        self.assertEqual(report["policy"]["status"], "unavailable")
        self.assertIn("disk_only_no_conversation", report["warnings"])
        self.assertGreater(report["runtime"]["dependencies"]["file_count"], 0)
        self.assertIn("python", report["runtime"]["dependencies"]["ecosystems"])
        dependency_files = list(
            (self.passport / "runtime" / "dependencies" / "files").glob(
                "**/requirements.txt"
            )
        )
        self.assertTrue(dependency_files)
        inspected = passport_cli.inspect_passport(self.passport)
        self.assertEqual(inspected["turn_count"], 0)
        self.assertEqual(
            inspected["fidelity"]["layers"]["conversation"]["status"], "unavailable"
        )

    def test_trae_without_disk_only_stays_unavailable(self) -> None:
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_trae(
                "missing-session", self.passport, repo=str(self.repo)
            )
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertIn("--disk-only", caught.exception.details.get("hint", ""))

    def test_cli_accepts_disk_only_flag(self) -> None:
        out = self.base / "cli-disk.passport"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = passport_cli.main(
                [
                    "detach",
                    "--source",
                    "trae",
                    "--disk-only",
                    "--repo",
                    str(self.repo),
                    "--out",
                    str(out),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue((out / "manifest.json").is_file())
        self.assertIn("只取磁盘侧", buffer.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
