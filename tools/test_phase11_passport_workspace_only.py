"""Phase-11 tests: workspace-only attach without project/handoff.json."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
from test_phase11_passport_rollout import (  # noqa: E402
    BASE_TEXT,
    THREAD_ID,
    create_fixture,
    default_records,
)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


class WorkspaceOnlyAttachTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.home = create_fixture(self.base, records=default_records())
        self.repo = self.base / "repo"
        git(self.repo, "init")
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "AgentTransfer Test")
        git(self.repo, "config", "core.autocrlf", "false")
        (self.repo / "app.py").write_text("print('base')\n", encoding="utf-8")
        (self.repo / "requirements.txt").write_text(
            "requests==2.32.0\n", encoding="utf-8"
        )
        git(self.repo, "add", "app.py")
        git(self.repo, "commit", "-m", "base")
        head = git(self.repo, "rev-parse", "HEAD")

        state = sqlite3.connect(self.home / "state_5.sqlite")
        state.execute("alter table threads add column git_sha text")
        state.execute(
            "update threads set git_sha=? where id=?", (head, THREAD_ID)
        )
        state.commit()
        state.close()

        (self.repo / "app.py").write_text("print('changed')\n", encoding="utf-8")
        (self.repo / "new.txt").write_text("untracked\n", encoding="utf-8")
        self.passport = self.base / "passport"
        passport_cli.detach_codex(
            session_id=THREAD_ID,
            out=self.passport,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=True,
            compile_guard=False,
        )
        self.head = head

    def tearDown(self):
        self._temp.cleanup()

    def test_attach_without_handoff_uses_runtime_git(self):
        report = passport_cli.attach_trae_workspace(
            self.passport, self.repo, self.base / "workspaces"
        )

        self.assertEqual(report["handoff_mode"], "workspace_only")
        self.assertIn("workspace_only_no_handoff", report["warnings"])
        self.assertFalse(report["native_session"])
        self.assertTrue(report["workspace_only"])
        self.assertTrue(report["runtime_git_applied"])
        self.assertEqual(report["applied"], "current_repo_snapshot")
        self.assertIn("unstaged", report["dirty_layers"])
        self.assertIn("untracked", report["dirty_layers"])
        self.assertEqual(report["layers"]["memory"], "missing")
        self.assertEqual(report["layers"]["policy"], "missing")

        materials = Path(report["materials"])
        for relative in (
            "AGENT_CONTEXT.md",
            "README.txt",
            "session/summary.md",
            "runtime/README.md",
            "memory/system_prompt.md",
            "memory/instructions.json",
        ):
            self.assertTrue((materials / relative).is_file(), relative)
        self.assertFalse((materials / "handoff.md").exists())
        self.assertFalse((materials / "evidence.md").exists())
        self.assertIn(
            BASE_TEXT,
            (materials / "memory/system_prompt.md").read_text(encoding="utf-8"),
        )
        dependency_doc = materials / "runtime" / "dependencies.json"
        self.assertTrue(dependency_doc.is_file())
        self.assertEqual(
            json.loads(dependency_doc.read_text(encoding="utf-8"))["status"],
            "available",
        )
        copied = materials / "runtime" / "dependencies" / "files" / "requirements.txt"
        self.assertEqual(copied.read_bytes(), (self.repo / "requirements.txt").read_bytes())
        self.assertIn("runtime/dependencies/files/requirements.txt", report["files"])

        worktree = Path(report["workspace"])
        self.assertEqual(
            (worktree / "app.py").read_text(encoding="utf-8"),
            "print('changed')\n",
        )
        self.assertEqual(
            (worktree / "new.txt").read_text(encoding="utf-8"),
            "untracked\n",
        )
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        status = git(self.repo, "status", "--porcelain")
        self.assertIn("app.py", status)
        self.assertIn("new.txt", status)

    def test_attach_without_handoff_and_without_git_raises(self):
        passport = self.base / "passport-no-git"
        passport_cli.detach_codex(
            session_id=THREAD_ID,
            out=passport,
            repo=str(self.repo),
            codex_home=self.home,
            capture_git=False,
            compile_guard=False,
        )
        with self.assertRaises(passport_cli.AttachError) as ctx:
            passport_cli.attach_trae_workspace(
                passport, self.repo, self.base / "workspaces-no-git"
            )
        self.assertEqual(ctx.exception.code, "runtime_git_missing")


if __name__ == "__main__":
    unittest.main()
