"""S6-2: guard hook install must not default to "no protection".

Covers the extensions.worktreeConfig dead end recorded in S6-1:
- without an explicit opt-in the hook stays uninstalled and says how to fix it;
- `--enable-worktree-config` enables the repo config and installs the hook;
- repeat apply can install the hook on an already restored worktree;
- the receive plan exposes the repo's worktreeConfig state to the host UI.

Run: python tools/test_s6_2_worktree_config.py -v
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

import agenttransfer  # noqa: E402

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF_DIR = "lab-booking-handoff-v0-phase2"


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return proc.stdout


def run_cli(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = agenttransfer.main(argv)
    return code, buf.getvalue()


class WorktreeConfigUnitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-s6-2-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_worktree(self, name: str) -> tuple[Path, Path]:
        repo = self.tmp / name
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "Receiver")
        git(repo, "config", "user.email", "receiver@example.invalid")
        (repo / "a.txt").write_text("a\n", encoding="utf-8", newline="\n")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-q", "-m", "init")
        worktree = self.tmp / (name + "-wt")
        git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
        hooks_dir = self.tmp / name / "guard" / "hooks"
        hooks_dir.mkdir(parents=True)
        pre_commit = hooks_dir / "pre-commit"
        pre_commit.write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
        return worktree, hooks_dir

    def test_01_disabled_config_keeps_hook_off_and_prints_enable_command(self):
        worktree, hooks_dir = self.make_worktree("blocked")
        block = agenttransfer._install_worktree_hook(
            worktree, hooks_dir, hooks_dir / "pre-commit", hooks_dir.parent / "guard.cmd"
        )
        self.assertFalse(block["installed"])
        self.assertEqual(block["blocked_reason"], "worktree_config_disabled")
        self.assertIn("extensions.worktreeConfig", block["enable_command"])
        self.assertIn("--enable-worktree-config", block["reason"])
        self.assertEqual(
            git(worktree, "config", "--get", "extensions.worktreeConfig", check=False).strip(),
            "",
        )

    def test_02_opt_in_enables_config_and_installs_hook(self):
        worktree, hooks_dir = self.make_worktree("enabled")
        block = agenttransfer._install_worktree_hook(
            worktree,
            hooks_dir,
            hooks_dir / "pre-commit",
            hooks_dir.parent / "guard.cmd",
            enable_worktree_config=True,
        )
        self.assertTrue(block["installed"], block)
        self.assertTrue(block["enabled_by_apply"])
        self.assertTrue(block["extensions_worktree_config"])
        self.assertEqual(block["path"], str(hooks_dir / "pre-commit"))
        self.assertEqual(
            git(worktree, "config", "--get", "extensions.worktreeConfig").strip(),
            "true",
        )
        configured = git(worktree, "config", "--worktree", "--get", "core.hooksPath").strip()
        self.assertEqual(Path(configured).resolve(), hooks_dir.resolve())


class WorktreeConfigApplyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BUNDLE.is_file() or not (A_REPO / ".git").exists():
            raise unittest.SkipTest("缺少 dist/lab-booking.agenttransfer 或 sample/lab-booking")
        cls.base_tmp = Path(tempfile.mkdtemp(prefix="at-s6-2-apply-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def test_03_plan_exposes_worktree_config_state(self):
        repo = self.base_tmp / "plan-repo"
        subprocess.run(["git", "clone", "--quiet", str(A_REPO), str(repo)], check=True)
        ws = self.base_tmp / "plan-ws"
        plan = agenttransfer.build_receive_plan(
            agenttransfer.read_bundle(BUNDLE), repo.resolve(), ws.resolve()
        )
        self.assertIs(plan["repo"]["worktree_config"], False)
        git(repo, "config", "extensions.worktreeConfig", "true")
        plan = agenttransfer.build_receive_plan(
            agenttransfer.read_bundle(BUNDLE), repo.resolve(), ws.resolve()
        )
        self.assertIs(plan["repo"]["worktree_config"], True)

    def test_04_apply_without_opt_in_warns_then_repeat_apply_installs_hook(self):
        repo = self.base_tmp / "apply-repo"
        subprocess.run(["git", "clone", "--quiet", str(A_REPO), str(repo)], check=True)
        with (repo / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n## B 的本地备注\n\n- 触发 worktree 模式。\n")
        ws = self.base_tmp / "apply-ws"
        report_path = ws / HANDOFF_DIR / "receive-report.json"

        code, out = run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 0, out)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["scene"]["decision"], "worktree")
        hook = report["guard"]["hook"]
        self.assertFalse(hook["installed"])
        self.assertEqual(hook.get("blocked_reason"), "worktree_config_disabled")
        self.assertIn("WARN", out)
        self.assertIn("--enable-worktree-config", out)
        self.assertEqual(
            git(repo, "config", "--get", "extensions.worktreeConfig", check=False).strip(),
            "",
        )

        code, out = run_cli(
            [
                "apply",
                str(BUNDLE),
                "--repo",
                str(repo),
                "--workspace-root",
                str(ws),
                "--enable-worktree-config",
            ]
        )
        self.assertEqual(code, 0, out)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        hook = report["guard"]["hook"]
        self.assertTrue(hook["installed"], hook)
        self.assertTrue(hook.get("enabled_by_apply"))
        self.assertEqual(
            git(repo, "config", "--get", "extensions.worktreeConfig").strip(),
            "true",
        )
        self.assertTrue(report["repeat"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
