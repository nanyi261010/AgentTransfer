"""Phase-9 enhancement S7 tests: attach consumes runtime/git snapshots.

Clean snapshots pin the worktree to current_head without applying patches.
Dirty snapshots apply only when HEAD matches the session, or when the caller
explicitly accepts a historical mismatch. Legacy materials keep the old path.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture, run_cli  # noqa: E402
from test_phase9_passport_s6 import prepare_sample_repo  # noqa: E402
from test_phase9_passport_s9_overlay import (  # noqa: E402
    add_git_identity,
    write_overlay,
)
from test_phase9_passport_s10_capture_git import REMOTE, git  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"


def build_clean_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_bytes(b"print('v1')\n")
    git(repo, "add", "app.py")
    git(repo, "commit", "-q", "-m", "baseline")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "remote", "add", "origin", REMOTE)
    return head


def advance_head(repo: Path) -> str:
    (repo / "advance.txt").write_bytes(b"advance\n")
    git(repo, "add", "advance.txt")
    git(repo, "commit", "-q", "-m", "advance")
    return git(repo, "rev-parse", "HEAD")


def add_dirty_layers(repo: Path) -> None:
    (repo / "app.py").write_bytes(b"print('v2')\n")
    (repo / "staged.txt").write_bytes(b"staged\n")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_bytes(b"new file\n")


class AttachSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex.passport"
        self.workspaces = self.base / "workspaces"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def detach(self, session_sha: str) -> None:
        overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=session_sha,
        )
        add_git_identity(self.home, session_sha, REMOTE)
        passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            handoff=overlay,
            capture_git=True,
        )

    def test_clean_snapshot_pins_workspace_without_patches(self) -> None:
        head = build_clean_repo(self.repo)
        self.detach(head)
        report = passport_cli.attach_trae_workspace(
            self.out, self.repo, self.workspaces
        )
        self.assertEqual(report["snapshot_origin"], "current_repo_snapshot")
        self.assertTrue(report["runtime_git_applied"])
        self.assertEqual(report["applied"], "clean_snapshot")
        self.assertEqual(report["applied_base"], "current_head")
        self.assertEqual(report["dirty_layers"], [])
        self.assertEqual(report["git"]["layers"], [])
        self.assertEqual(report["git"]["baseline"], head)
        self.assertTrue(report["git"]["historical_match"])

        worktree = Path(report["workspace"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)
        status_lines = [
            line
            for line in git(worktree, "status", "--porcelain=v1").splitlines()
            if "AGENTS.md" not in line and ".agenttransfer" not in line
        ]
        self.assertEqual(status_lines, [])
        self.assertTrue((worktree / "AGENTS.md").is_file())
        self.assertFalse((worktree.parent / "apply").exists())

    def test_dirty_snapshot_with_matching_head_applies(self) -> None:
        head = build_clean_repo(self.repo)
        add_dirty_layers(self.repo)
        self.detach(head)
        report = passport_cli.attach_trae_workspace(
            self.out, self.repo, self.workspaces
        )
        self.assertEqual(report["snapshot_origin"], "current_repo_snapshot")
        self.assertTrue(report["runtime_git_applied"])
        self.assertEqual(report["applied"], "current_repo_snapshot")
        self.assertEqual(report["applied_base"], "current_head")
        self.assertEqual(
            report["dirty_layers"], ["staged", "unstaged", "untracked"]
        )
        self.assertEqual(len(report["git"]["layers"]), 3)
        self.assertNotIn("git_historical_match_false", report["warnings"])

        worktree = Path(report["workspace"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), head)
        status = git(worktree, "status", "--porcelain=v1")
        self.assertIn("staged.txt", status)
        self.assertIn("app.py", status)
        self.assertIn("untracked.txt", status)
        self.assertEqual((worktree / "app.py").read_bytes(), b"print('v2')\n")
        self.assertEqual(
            (worktree / "untracked.txt").read_bytes(), b"new file\n"
        )

    def test_dirty_snapshot_with_mismatched_head_requires_accept(self) -> None:
        session_head = build_clean_repo(self.repo)
        current_head = advance_head(self.repo)
        add_dirty_layers(self.repo)
        self.detach(session_head)

        with self.assertRaises(passport_cli.AttachError) as caught:
            passport_cli.attach_trae_workspace(
                self.out, self.repo, self.workspaces
            )
        self.assertEqual(caught.exception.code, "git_snapshot_requires_accept")
        self.assertFalse(self.workspaces.exists())

        report = passport_cli.attach_trae_workspace(
            self.out,
            self.repo,
            self.workspaces,
            accept_git_snapshot=True,
        )
        self.assertEqual(report["snapshot_origin"], "current_repo_snapshot")
        self.assertEqual(report["applied"], "current_repo_snapshot")
        self.assertEqual(report["applied_base"], "current_head")
        self.assertEqual(report["session_git_sha"], session_head)
        self.assertFalse(report["historical_match"])
        self.assertFalse(report["git"]["historical_match"])
        self.assertTrue(report["git"]["accepted_snapshot"])
        self.assertIn("git_snapshot_history_mismatch_accepted", report["warnings"])
        self.assertIn("git_historical_match_false", report["warnings"])

        worktree = Path(report["workspace"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), current_head)
        self.assertEqual((worktree / "app.py").read_bytes(), b"print('v2')\n")

    def test_clean_snapshot_with_mismatched_head_pins_without_accept(self) -> None:
        session_head = build_clean_repo(self.repo)
        current_head = advance_head(self.repo)
        self.detach(session_head)
        report = passport_cli.attach_trae_workspace(
            self.out, self.repo, self.workspaces
        )
        self.assertEqual(report["applied"], "clean_snapshot")
        self.assertEqual(report["applied_base"], "current_head")
        self.assertFalse(report["git"]["historical_match"])
        self.assertIn("git_historical_match_false", report["warnings"])
        worktree = Path(report["workspace"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), current_head)

    def test_legacy_attach_keeps_old_behavior(self) -> None:
        passport = self.base / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_DIR, passport)
        sample_base = self.base / "sample"
        sample_base.mkdir()
        repo = prepare_sample_repo(sample_base)
        report = passport_cli.attach_trae_workspace(
            passport, repo, sample_base / "workspaces"
        )
        self.assertEqual(report["snapshot_origin"], "legacy_materials")
        self.assertTrue(report["runtime_git_applied"])
        self.assertEqual(report["applied"], "legacy_materials")
        self.assertEqual(report["applied_base"], "session_git_sha")
        self.assertTrue(report["dirty_layers"])

    def test_cli_requires_accept_flag_for_mismatched_dirty_snapshot(self) -> None:
        session_head = build_clean_repo(self.repo)
        advance_head(self.repo)
        add_dirty_layers(self.repo)
        self.detach(session_head)

        args = [
            "attach",
            "--passport",
            str(self.out),
            "--target",
            "trae_workspace",
            "--repo",
            str(self.repo),
            "--workspace-root",
            str(self.workspaces),
            "--json",
        ]
        code, stdout = run_cli(args)
        self.assertEqual(code, 2)
        self.assertIn("git_snapshot_requires_accept", stdout)

        code, stdout = run_cli(args + ["--accept-git-snapshot"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["applied_base"], "current_head")
        self.assertTrue(payload["git"]["accepted_snapshot"])


if __name__ == "__main__":
    unittest.main()
