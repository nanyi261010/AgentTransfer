"""Phase-9 enhancement S5 tests: optional read-only current-repo Git capture.

The snapshot is captured only from `--repo`; missing or non-Git repos stay
missing/unavailable and never fall back to legacy materials. Capture must not
run git apply/reset or modify the working tree.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import at_common  # noqa: E402
import passport as passport_cli  # noqa: E402
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture, run_cli  # noqa: E402
from test_phase9_passport_s9_overlay import OTHER_SHA, add_git_identity  # noqa: E402

REMOTE = "https://github.com/example/lab-booking.git"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def build_dirty_repo(repo: Path, remote: str | None = REMOTE) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_bytes(b"print('v1')\n")
    git(repo, "add", "app.py")
    git(repo, "commit", "-q", "-m", "baseline")
    head = git(repo, "rev-parse", "HEAD")
    if remote:
        git(repo, "remote", "add", "origin", remote)
    (repo / "app.py").write_bytes(b"print('v2')\n")
    (repo / "staged.txt").write_bytes(b"staged\n")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_bytes(b"new file\n")
    return head


class CaptureGitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_capture_writes_read_only_snapshot(self) -> None:
        head = build_dirty_repo(self.repo)
        add_git_identity(self.home, head, REMOTE)
        before = git(self.repo, "status", "--porcelain=v1")

        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
        )
        after = git(self.repo, "status", "--porcelain=v1")
        self.assertEqual(before, after)

        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["origin"], "current_repo_snapshot")
        self.assertEqual(baseline["status"], "available")
        self.assertTrue(baseline["historical_match"])
        self.assertEqual(baseline["session_git_sha"], head)
        self.assertEqual(baseline["current_head"], head)
        self.assertEqual(baseline["layers"]["staged"]["file_count"], 1)
        self.assertEqual(baseline["layers"]["unstaged"]["file_count"], 1)
        self.assertEqual(
            [row["path"] for row in baseline["layers"]["untracked"]["selected"]],
            ["untracked.txt"],
        )

        staged_expected, _ = at_common.patch_metadata(self.repo, cached=True)
        unstaged_expected, _ = at_common.patch_metadata(self.repo, cached=False)
        self.assertEqual(
            (self.out / "runtime" / "git" / "staged.patch").read_bytes(),
            staged_expected,
        )
        self.assertEqual(
            (self.out / "runtime" / "git" / "unstaged.patch").read_bytes(),
            unstaged_expected,
        )
        self.assertEqual(
            (
                self.out / "runtime" / "git" / "untracked" / "untracked.txt"
            ).read_bytes(),
            b"new file\n",
        )

        manifest = load(self.out / "manifest.json")
        self.assertEqual(manifest["fidelity"]["runtime_git"], "full")
        self.assertEqual(manifest["fidelity"]["layers"]["runtime_git"]["status"], "full")
        self.assertEqual(
            manifest["fidelity"]["layers"]["runtime_git"]["origin"],
            "current_repo_snapshot",
        )
        self.assertTrue(
            manifest["fidelity"]["layers"]["runtime_git"]["historical_match"]
        )
        self.assertEqual(report["runtime"]["git"]["origin"], "current_repo_snapshot")
        self.assertNotIn("git_historical_match_false", report["warnings"])
        self.assertNotIn("runtime_git_materials_unavailable", report["warnings"])

    def test_clean_repo_still_writes_a_snapshot(self) -> None:
        self.repo.mkdir(parents=True, exist_ok=True)
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "app.py").write_bytes(b"print('clean')\n")
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-q", "-m", "baseline")
        head = git(self.repo, "rev-parse", "HEAD")
        add_git_identity(self.home, head, None)

        passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
        )
        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["origin"], "current_repo_snapshot")
        self.assertEqual(baseline["status"], "available")
        self.assertEqual(baseline["layers"]["staged"]["file_count"], 0)
        self.assertEqual(baseline["layers"]["unstaged"]["file_count"], 0)
        self.assertEqual(baseline["layers"]["untracked"]["selected"], [])
        self.assertEqual((self.out / "runtime" / "git" / "staged.patch").read_bytes(), b"")
        self.assertEqual(
            (self.out / "runtime" / "git" / "unstaged.patch").read_bytes(), b""
        )

    def test_historical_mismatch_is_false_and_warns_in_attach(self) -> None:
        build_dirty_repo(self.repo)
        add_git_identity(self.home, OTHER_SHA, REMOTE)
        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
        )
        self.assertIn("git_historical_match_false", report["warnings"])
        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertFalse(baseline["historical_match"])
        self.assertEqual(baseline["session_git_sha"], OTHER_SHA)

        inspect = passport_cli.inspect_passport(self.out)
        self.assertIn("git_historical_match_false", inspect["warnings"])
        attach = passport_cli.attach_generic(self.out, self.base / "generic")
        self.assertIn("git_historical_match_false", attach["warnings"])

    def test_non_git_repo_stays_missing(self) -> None:
        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
        )
        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["status"], "unavailable")
        self.assertEqual(baseline["origin"], "none")
        self.assertEqual(baseline["reason"], "repo_not_git")
        manifest = load(self.out / "manifest.json")
        self.assertEqual(manifest["fidelity"]["runtime_git"], "missing")
        self.assertEqual(
            manifest["fidelity"]["layers"]["runtime_git"]["status"], "unavailable"
        )
        self.assertIn("runtime_git_materials_unavailable", report["warnings"])

    def test_missing_repo_stays_missing_without_fallback(self) -> None:
        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            codex_home=self.home,
            capture_git=True,
        )
        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["status"], "unavailable")
        self.assertEqual(baseline["reason"], "repo_not_provided")
        self.assertEqual(
            load(self.out / "manifest.json")["fidelity"]["runtime_git"], "missing"
        )
        self.assertIn("runtime_git_materials_unavailable", report["warnings"])

    def test_cli_capture_git_flag(self) -> None:
        head = build_dirty_repo(self.repo)
        add_git_identity(self.home, head, REMOTE)
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "codex",
                "--session",
                THREAD_ID,
                "--repo",
                str(self.repo),
                "--codex-home",
                str(self.home),
                "--capture-git",
                "--out",
                str(self.out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["runtime"]["git"]["origin"], "current_repo_snapshot")
        self.assertEqual(payload["fidelity"]["runtime_git"], "full")


if __name__ == "__main__":
    unittest.main()
