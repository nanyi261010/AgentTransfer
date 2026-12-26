"""P0-2: protected files must be checked against the Git index in staged mode."""
from __future__ import annotations

import hashlib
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

import agenttransfer  # noqa: E402
import guard as guard_compiler  # noqa: E402

SAMPLE_REPO = ROOT / "sample" / "lab-booking"
HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"
PROTECTED = "data/reservations.json"


def git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        input=input_bytes,
        capture_output=True,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: "
            + result.stderr.decode("utf-8", "replace")
        )
    return result.stdout.decode("utf-8", "replace").strip()


class GuardStagedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-p0-2-guard-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        shutil.copytree(SAMPLE_REPO, self.repo)
        git(self.repo, "reset", "-q", "--hard", "HEAD")
        # These two frozen tests are untracked in the sample; staged mode can
        # only see index entries, so put them in the index before the run.
        git(
            self.repo,
            "add",
            "tests/test_booking_limits.py",
            "tests/test_booking_conflict.py",
        )
        git(self.repo, "clean", "-qfd")
        self.handoff, handoff_sha = guard_compiler.load_handoff_source(HANDOFF)
        self.guard = guard_compiler.compile_guard(self.handoff, handoff_sha)
        self.guard_path = self.root / "guard.json"
        self.guard_path.write_text(
            json.dumps(self.guard, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        self.assertEqual(
            self.guard["baseline_commit"],
            git(self.repo, "rev-parse", "HEAD"),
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

    def protected_row(self, report: dict) -> dict:
        return next(
            row for row in report["checks"] if row["kind"] == "protected_path"
        )

    def test_clean_index_passes_staged(self) -> None:
        code, report = self.run_guard("staged", "clean")
        self.assertEqual(code, 0)
        self.assertEqual(report["result"], "pass")
        row = self.protected_row(report)
        self.assertEqual(row["result"], "pass")
        self.assertEqual(row["checked_source"], "index")
        self.assertEqual(row["expected_source"], "git baseline blob")

    def test_index_only_change_fails_staged_and_passes_workspace(self) -> None:
        path = self.repo / PROTECTED
        original = path.read_bytes()
        changed = original + b"\n"
        blob = git(
            self.repo, "hash-object", "-w", "--stdin", input_bytes=changed
        )
        git(
            self.repo,
            "update-index",
            "--cacheinfo",
            f"100644,{blob},{PROTECTED}",
        )
        self.assertEqual(path.read_bytes(), original, "工作区不应被改动")

        code, report = self.run_guard("staged", "index-only")
        self.assertEqual(code, 1)
        row = self.protected_row(report)
        self.assertEqual(row["result"], "fail")
        self.assertEqual(row["checked_source"], "index")
        self.assertIn("在 index 中被改动", row["detail"])
        self.assertEqual(
            row["actual_sha256"], hashlib.sha256(changed).hexdigest()
        )

        code, report = self.run_guard("workspace", "workspace-view")
        self.assertEqual(code, 1)
        workspace_row = self.protected_row(report)
        self.assertEqual(workspace_row["result"], "pass")
        self.assertEqual(workspace_row["checked_source"], "workspace")
        self.assertIn(
            "G-SCOPE",
            {row["check_id"] for row in report["checks"] if row["result"] == "fail"},
        )

    def test_git_add_protected_change_fails_staged(self) -> None:
        path = self.repo / PROTECTED
        path.write_bytes(path.read_bytes() + b"\n")
        git(self.repo, "add", PROTECTED)
        code, report = self.run_guard("staged", "git-add")
        self.assertEqual(code, 1)
        row = self.protected_row(report)
        self.assertEqual(row["result"], "fail")
        self.assertEqual(row["checked_source"], "index")

    def test_protected_missing_from_index_fails_staged(self) -> None:
        git(self.repo, "rm", "--cached", PROTECTED)
        code, report = self.run_guard("staged", "missing-index")
        self.assertEqual(code, 1)
        row = self.protected_row(report)
        self.assertEqual(row["result"], "fail")
        self.assertIn("不在 index 中", row["detail"])

    def test_hook_template_uses_staged_and_guard_md_documents_it(self) -> None:
        hook = agenttransfer._guard_hook_ps1_text()
        self.assertIn('"--mode", "staged"', hook)
        self.assertNotIn('"--mode", "workspace"', hook)
        rendered = guard_compiler.render_guard_md(self.guard, self.handoff)
        self.assertIn("staged 模式不检查未跟踪文件", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
