"""S1-2: guard.json must be verified against materials/handoff.json."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import guard as guard_compiler  # noqa: E402
from at_common import sha256_bytes  # noqa: E402

SAMPLE_REPO = ROOT / "sample" / "lab-booking"
HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: "
            + result.stderr.decode("utf-8", "replace")
        )
    return result.stdout.decode("utf-8", "replace").strip()


def prepare_repo(root: Path) -> Path:
    repo = root / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    git(repo, "reset", "-q", "--hard", "HEAD")
    # Frozen tests are untracked in the sample; staged mode only sees the index.
    git(
        repo,
        "add",
        "tests/test_booking_limits.py",
        "tests/test_booking_conflict.py",
    )
    git(repo, "clean", "-qfd")
    return repo


class GuardHandoffBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s1-2-guard-")
        self.root = Path(self.temp.name)
        self.repo = prepare_repo(self.root)
        self.handoff_bytes = HANDOFF.read_bytes()
        self.handoff = json.loads(self.handoff_bytes.decode("utf-8"))
        self.materials = self.root / "materials"
        self.guard_dir = self.materials / "guard"
        self.guard_dir.mkdir(parents=True)
        (self.materials / "handoff.json").write_bytes(self.handoff_bytes)
        self.guard = guard_compiler.compile_guard(
            self.handoff, sha256_bytes(self.handoff_bytes)
        )
        self.guard_path = self.guard_dir / "guard.json"
        self.write_guard(self.guard)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_guard(self, document: dict) -> None:
        self.guard_path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def run_guard(self, label: str, allow_detached: bool = False) -> tuple[int, dict]:
        report_path = self.root / f"report-{label}.json"
        argv = [
            "run",
            "--repo",
            str(self.repo),
            "--guard",
            str(self.guard_path),
            "--report",
            str(report_path),
            "--mode",
            "staged",
            "--static-only",
        ]
        if allow_detached:
            argv.append("--allow-detached-guard")
        code = guard_compiler.main(argv)
        return code, json.loads(report_path.read_text(encoding="utf-8"))

    def test_bound_guard_passes(self) -> None:
        code, report = self.run_guard("bound")
        self.assertEqual(code, 0)
        self.assertEqual(report["result"], "pass")

    def test_tampered_protected_paths_fail_closed(self) -> None:
        self.guard["scope"]["protected_paths"] = []
        self.write_guard(self.guard)
        code, report = self.run_guard("tampered")
        self.assertEqual(code, 2)
        self.assertEqual(report["result"], "fail")
        self.assertTrue(
            any("guard_handoff_mismatch" in reason for reason in report["blocked_reasons"]),
            report["blocked_reasons"],
        )
        self.assertEqual(report["checks"], [])

    def test_missing_handoff_fails_closed(self) -> None:
        (self.materials / "handoff.json").unlink()
        code, report = self.run_guard("missing")
        self.assertEqual(code, 2)
        self.assertTrue(
            any("guard_handoff_mismatch" in reason for reason in report["blocked_reasons"])
        )

    def test_allow_detached_guard_runs_without_handoff(self) -> None:
        (self.materials / "handoff.json").unlink()
        code, report = self.run_guard("detached", allow_detached=True)
        self.assertEqual(code, 0)
        self.assertEqual(report["result"], "pass")
        self.assertFalse(report["blocked_reasons"])

    def test_mismatched_handoff_content_fails_closed(self) -> None:
        other = dict(self.handoff)
        other["current_task"] = dict(self.handoff["current_task"])
        other["current_task"]["title"] = self.handoff["current_task"]["title"] + "（改）"
        (self.materials / "handoff.json").write_text(
            json.dumps(other, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        code, report = self.run_guard("mismatch")
        self.assertEqual(code, 2)
        self.assertTrue(
            any("guard_handoff_mismatch" in reason for reason in report["blocked_reasons"])
        )

    def test_install_guard_rebinds_when_handoff_changes(self) -> None:
        materials = self.root / "install-materials"
        bundle = {"files": {"handoff.json": self.handoff_bytes}}
        first = agenttransfer.install_guard(
            bundle, self.handoff, self.repo, materials, "existing", None
        )
        self.assertTrue(first["compiled"])
        guard_path = Path(first["guard_path"])
        self.assertEqual(
            (materials / "handoff.json").read_bytes(), self.handoff_bytes
        )
        self.assertEqual(
            first["guard_material_writable"], os.access(guard_path, os.W_OK)
        )
        first_sha = json.loads(guard_path.read_text(encoding="utf-8"))["handoff_sha256"]
        self.assertEqual(first_sha, sha256_bytes(self.handoff_bytes))
        self.assertNotIn("reused", first["initial"])

        changed = dict(self.handoff)
        changed["current_task"] = dict(self.handoff["current_task"])
        changed["current_task"]["title"] = self.handoff["current_task"]["title"] + "（重导）"
        changed_bytes = (
            json.dumps(changed, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        second = agenttransfer.install_guard(
            {"files": {"handoff.json": changed_bytes}},
            changed,
            self.repo,
            materials,
            "existing",
            None,
        )
        self.assertTrue(second["compiled"])
        self.assertEqual(
            (materials / "handoff.json").read_bytes(), changed_bytes
        )
        second_sha = json.loads(guard_path.read_text(encoding="utf-8"))["handoff_sha256"]
        self.assertEqual(second_sha, sha256_bytes(changed_bytes))
        self.assertNotEqual(second_sha, first_sha)
        self.assertFalse(second["initial"].get("reused"))
        self.assertIn(second["initial"]["result"], ("pass", "fail"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
