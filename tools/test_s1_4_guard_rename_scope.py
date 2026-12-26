"""S1-4: scope checks must see both the old and new path of a rename."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import guard as guard_compiler  # noqa: E402
from at_common import sha256_bytes  # noqa: E402

SAMPLE_HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"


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


class GuardRenameScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s1-4-rename-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "AgentTransfer Fixture")
        git(self.repo, "config", "user.email", "fixture@agenttransfer.local")
        (self.repo / "docs").mkdir()
        (self.repo / "app").mkdir()
        (self.repo / "docs" / "x.py").write_text(
            "VALUE = 1\n", encoding="utf-8", newline="\n"
        )
        (self.repo / "app" / "y.py").write_text(
            "VALUE = 2\n", encoding="utf-8", newline="\n"
        )
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "fixture: files")
        baseline = git(self.repo, "rev-parse", "HEAD")

        handoff = json.loads(SAMPLE_HANDOFF.read_text(encoding="utf-8"))
        task = handoff["current_task"]
        task["allowed_paths"] = ["app/"]
        task["protected_paths"] = []
        task["frozen_tests"] = []
        task["verification"]["assertions"] = []
        handoff["git_scene"]["baseline_commit"]["sha"] = baseline
        handoff["git_scene"]["baseline_commit"]["short_sha"] = baseline[:7]
        self.guard = guard_compiler.compile_guard(
            handoff, sha256_bytes(b"detached-rename-fixture")
        )
        self.guard_path = self.root / "guard.json"
        self.guard_path.write_text(
            json.dumps(self.guard, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_guard(self, mode: str, label: str) -> tuple[int, dict]:
        report_path = self.root / f"report-{label}.json"
        code = guard_compiler.main(
            [
                "run",
                "--repo",
                str(self.repo),
                "--guard",
                str(self.guard_path),
                "--report",
                str(report_path),
                "--mode",
                mode,
                "--static-only",
                "--allow-detached-guard",
            ]
        )
        return code, json.loads(report_path.read_text(encoding="utf-8"))

    def scope_row(self, report: dict) -> dict:
        return next(row for row in report["checks"] if row["kind"] == "scope")

    def test_workspace_rename_out_of_scope_fails_with_old_path(self) -> None:
        git(self.repo, "mv", "docs/x.py", "app/x.py")
        code, report = self.run_guard("workspace", "workspace-out")
        self.assertEqual(code, 1)
        row = self.scope_row(report)
        self.assertEqual(row["result"], "fail")
        self.assertIn("docs/x.py", row["detail"])
        self.assertIn("app/x.py", report["changed_paths"])

    def test_staged_rename_out_of_scope_fails_with_old_path(self) -> None:
        git(self.repo, "mv", "docs/x.py", "app/x.py")
        code, report = self.run_guard("staged", "staged-out")
        self.assertEqual(code, 1)
        row = self.scope_row(report)
        self.assertEqual(row["result"], "fail")
        self.assertIn("docs/x.py", row["detail"])
        self.assertIn("app/x.py", report["changed_paths"])

    def test_rename_inside_allowed_paths_passes_both_modes(self) -> None:
        git(self.repo, "mv", "app/y.py", "app/z.py")
        for mode in ("workspace", "staged"):
            code, report = self.run_guard(mode, f"inside-{mode}")
            self.assertEqual(code, 0, report["blocked_reasons"])
            row = self.scope_row(report)
            self.assertEqual(row["result"], "pass")
            self.assertIn("app/y.py", report["changed_paths"])
            self.assertIn("app/z.py", report["changed_paths"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
