"""Phase 16 S3 tests: claude_workspace attach, MCP merge and gating.

Tests use synthetic Claude JSONL and temporary Git repositories. The fake CLI
runner never starts a real Claude process, so no model call or network request
is made.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import claude_integrations as ci  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402
PASSPORT_CLI = ROOT / "tools" / "passport.py"
SESSION_ID = "s-phase16-attach-1"
VERSION = "2.1.330"


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return completed.stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "phase16@example.com")
    git(path, "config", "user.name", "Phase16")
    (path / "app.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "app.txt")
    git(path, "commit", "-qm", "init")
    return path


def session_records(cwd: str) -> list[dict]:
    return [
        {
            "type": "user",
            "uuid": "u1",
            "sessionId": SESSION_ID,
            "version": VERSION,
            "cwd": cwd,
            "timestamp": "2026-12-05T10:00:00Z",
            "message": {"role": "user", "content": "读取 app.txt"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "sessionId": SESSION_ID,
            "version": VERSION,
            "cwd": cwd,
            "timestamp": "2026-12-05T10:00:01Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [
                    {"type": "text", "text": "我先读取"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": {"file_path": "app.txt"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "sessionId": SESSION_ID,
            "version": VERSION,
            "cwd": cwd,
            "timestamp": "2026-12-05T10:00:02Z",
            "permissionDecision": {
                "decision": "accept",
                "source": "user_temporary",
            },
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "base",
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "sessionId": SESSION_ID,
            "version": VERSION,
            "cwd": cwd,
            "timestamp": "2026-12-05T10:00:03Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "已读取"}],
            },
        },
    ]


def write_session(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


def run_cli(args: list[str], *, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(PASSPORT_CLI), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def json_stdout(completed: subprocess.CompletedProcess) -> dict:
    return json.loads(completed.stdout)


class ClaudeFixture:
    """A temp Claude home, repo and detached Passport."""

    def __init__(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.repo = init_repo(self.root / "repo")
        self.session_file = write_session(
            self.home / "projects" / "session" / f"{SESSION_ID}.jsonl",
            session_records(str(self.repo)),
        )
        self.passport = self.root / "passport"
        result = run_cli(
            [
                "detach",
                "--source",
                "claude",
                "--claude-home",
                str(self.home),
                "--session",
                SESSION_ID,
                "--out",
                str(self.passport),
                "--json",
            ]
        )
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        self.detach_report = json_stdout(result)

    def close(self):
        # Remove worktrees first so TemporaryDirectory cleanup is reliable.
        try:
            listing = subprocess.run(
                ["git", "worktree", "list", "--porcelain"],
                cwd=str(self.repo),
                capture_output=True,
                text=True,
                encoding="utf-8",
            ).stdout
            for line in listing.splitlines():
                if line.startswith("worktree "):
                    path = Path(line.split(" ", 1)[1])
                    if path != self.repo and path.exists():
                        git(self.repo, "worktree", "remove", "--force", str(path))
        except Exception:
            pass
        shutil.rmtree(self.root, ignore_errors=True)
        self.temp.cleanup()


class DetachCliTests(unittest.TestCase):
    def test_detach_is_atomic_and_read_only(self):
        fixture = ClaudeFixture()
        self.addCleanup(fixture.close)
        before = fixture.session_file.read_bytes()
        self.assertTrue(fixture.passport.is_dir())
        self.assertFalse((fixture.root / "passport.tmp").exists())
        self.assertEqual(fixture.session_file.read_bytes(), before)
        report = fixture.detach_report
        self.assertTrue(report["ok"])
        self.assertEqual(report["source"], "claude")
        self.assertTrue(report["source_hashes"]["unchanged"])
        self.assertEqual(report["identity_source"], "generated")
        self.assertTrue(report["agent_id_generated"])
        self.assertFalse(report["full_agent_transfer"])
        self.assertEqual(report["fidelity"]["system_prompt"], "missing")
        self.assertIn(
            "claude_session 原生水合未实现；本步只交付 claude_workspace",
            report["deferred"],
        )
        inspect = run_cli(["inspect", "--passport", str(fixture.passport), "--json"])
        self.assertEqual(inspect.returncode, 0, inspect.stderr)
        inspected = json_stdout(inspect)
        self.assertEqual(inspected["source_kind"], "claude")
        self.assertFalse(inspected["ok"] is False)

    def test_detach_refuses_existing_output(self):
        fixture = ClaudeFixture()
        self.addCleanup(fixture.close)
        result = run_cli(
            [
                "detach",
                "--source",
                "claude",
                "--claude-home",
                str(fixture.home),
                "--session",
                SESSION_ID,
                "--out",
                str(fixture.passport),
                "--json",
            ]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(json_stdout(result)["ok"])

    def test_overlay_handoff_merges_memory_and_policy(self):
        fixture = ClaudeFixture()
        self.addCleanup(fixture.close)
        out = fixture.root / "passport-overlay"
        handoff = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
        self.assertTrue(handoff.is_file())
        result = run_cli(
            [
                "detach",
                "--source",
                "claude",
                "--claude-home",
                str(fixture.home),
                "--session",
                SESSION_ID,
                "--handoff",
                str(handoff),
                "--allow-unknown-project",
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json_stdout(result)
        self.assertEqual(report["overlay"]["source"], "handoff.json")
        self.assertEqual(report["overlay"]["project_match"], "unknown")
        self.assertIn("task", report["overlay"]["merged"])
        self.assertIn("guard", report["overlay"]["merged"])
        self.assertEqual(report["memory"]["task"]["status"], "available")
        self.assertEqual(report["policy"]["status"], "overlay")
        inspect = run_cli(["inspect", "--passport", str(out), "--json"])
        self.assertEqual(inspect.returncode, 0, inspect.stdout + inspect.stderr)
        self.assertIn("overlay", json_stdout(inspect)["fidelity"]["layers"]["memory"]["status"])

    def test_unsupported_version_produces_no_passport(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "home"
            session = write_session(
                home / "projects" / "session" / f"{SESSION_ID}.jsonl",
                [
                    {**session_records(str(root))[0], "version": "9.9.9"},
                    session_records(str(root))[1],
                ],
            )
            out = root / "passport"
            result = run_cli(
                [
                    "detach",
                    "--source",
                    "claude",
                    "--claude-home",
                    str(home),
                    "--session",
                    SESSION_ID,
                    "--out",
                    str(out),
                    "--json",
                ]
            )
            self.assertNotEqual(result.returncode, 0)
            error = json_stdout(result)["error"]
            self.assertEqual(error["code"], "unsupported_version")
            self.assertFalse(out.exists())


class AttachWithoutSnapshotTests(unittest.TestCase):
    def test_claude_workspace_uses_isolated_worktree_and_materials(self):
        fixture = ClaudeFixture()
        self.addCleanup(fixture.close)
        head_before = git(fixture.repo, "rev-parse", "HEAD")
        status_before = git(fixture.repo, "status", "--porcelain")
        workspace_root = fixture.root / "workspaces"
        unverified = {
            "status": "unverified",
            "reason": "cli_not_found",
            "config_surface": ".mcp.json",
        }
        with mock.patch.object(
            ci, "probe_config_surface", return_value=unverified
        ):
            report = pp.attach_claude_workspace(
                fixture.passport,
                fixture.repo,
                workspace_root,
                claude_bin=None,
            )
        self.assertEqual(report["target"], "claude_workspace")
        self.assertFalse(report["native_session"])
        self.assertFalse(report["native_session_created"])
        self.assertTrue(report["workspace_only"])
        self.assertEqual(report["git_restore"]["applied"], "none")
        self.assertEqual(report["claude_integration"]["config_surface"], "unverified")
        self.assertFalse(report["claude_integration"]["written"])
        self.assertFalse((Path(report["workspace"]) / ".mcp.json").exists())
        self.assertTrue((Path(report["workspace"]) / "app.txt").exists())
        self.assertTrue(
            (Path(report["materials_dir"]) / "AGENT_CONTEXT.md").exists()
        )
        self.assertIn("native_session_not_created", report["warnings"])
        self.assertIn("runtime_git_missing", report["warnings"])
        self.assertTrue(Path(report["report_path"]).is_file())
        self.assertEqual(git(fixture.repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(git(fixture.repo, "status", "--porcelain"), status_before)
        self.assertTrue(report["original_repo"]["head_unchanged"])
        self.assertTrue(report["original_repo"]["status_unchanged"])
        self.assertTrue(
            str(Path(report["workspace"])).startswith(str(workspace_root))
        )
        self.assertFalse(
            str(Path(report["workspace"])).startswith(str(fixture.repo))
        )


class GitSnapshotTests(unittest.TestCase):
    def test_git_layers_are_captured_then_restored(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = init_repo(root / "repo")
            app = repo / "app.txt"
            app.write_text("base\nunstaged-change\n", encoding="utf-8")
            (repo / "new.txt").write_text("untracked\n", encoding="utf-8")
            home = root / "home"
            write_session(
                home / "projects" / "session" / f"{SESSION_ID}.jsonl",
                session_records(str(repo)),
            )
            passport = root / "passport"
            detached = run_cli(
                [
                    "detach",
                    "--source",
                    "claude",
                    "--claude-home",
                    str(home),
                    "--session",
                    SESSION_ID,
                    "--repo",
                    str(repo),
                    "--capture-git",
                    "--out",
                    str(passport),
                    "--json",
                ]
            )
            self.assertEqual(detached.returncode, 0, detached.stdout + detached.stderr)
            detach_report = json_stdout(detached)
            self.assertEqual(detach_report["fidelity"]["runtime_git"], "full")
            self.assertEqual(detach_report["runtime"]["git"]["status"], "available")
            self.assertIn("runtime/git/unstaged.patch", detach_report["runtime"]["git"]["files"])
            self.assertIn(
                "runtime/git/untracked/new.txt", detach_report["runtime"]["git"]["files"]
            )
            git(repo, "checkout", "--", "app.txt")
            (repo / "new.txt").unlink()
            head_before = git(repo, "rev-parse", "HEAD")
            status_before = git(repo, "status", "--porcelain")
            workspace_root = root / "workspaces"
            try:
                with mock.patch.object(
                    ci,
                    "probe_config_surface",
                    return_value={
                        "status": "unverified",
                        "reason": "cli_not_found",
                        "config_surface": ".mcp.json",
                    },
                ):
                    report = pp.attach_claude_workspace(
                        passport,
                        repo,
                        workspace_root,
                        accept_git_snapshot=True,
                    )
                self.assertEqual(report["identity"]["result"], "verified")
                self.assertEqual(report["git_restore"]["applied"], "current_repo_snapshot")
                self.assertEqual(report["git_restore"]["diffs"], [])
                workspace = Path(report["workspace"])
                self.assertEqual(
                    (workspace / "app.txt").read_text(encoding="utf-8"),
                    "base\nunstaged-change\n",
                )
                self.assertEqual(
                    (workspace / "new.txt").read_text(encoding="utf-8"),
                    "untracked\n",
                )
                self.assertEqual(git(repo, "rev-parse", "HEAD"), head_before)
                self.assertEqual(git(repo, "status", "--porcelain"), status_before)
                self.assertEqual(
                    app.read_text(encoding="utf-8"), "base\n"
                )
            finally:
                try:
                    listing = git(repo, "worktree", "list", "--porcelain")
                    for line in listing.splitlines():
                        if line.startswith("worktree "):
                            path = Path(line.split(" ", 1)[1])
                            if path != repo and path.exists():
                                git(repo, "worktree", "remove", "--force", str(path))
                except Exception:
                    pass


class McpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = ClaudeFixture()
        self.addCleanup(self.fixture.close)
        self.workspace = self.fixture.root / "workspace"
        self.workspace.mkdir()
        self.verified = {
            "status": "verified",
            "reason": "project_config_listed",
            "config_surface": ".mcp.json",
            "evidence": {"mentions_pending_approval": True},
        }

    def test_merge_preserves_other_servers_and_backs_up(self):
        config_path = self.workspace / ".mcp.json"
        original = {
            "mcpServers": {
                "other": {"command": "other.exe", "args": ["--x"]},
            },
            "custom": {"keep": True},
        }
        config_path.write_text(
            json.dumps(original, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        before = config_path.read_bytes()
        report = ci.install_project_mcp(
            self.workspace,
            self.fixture.passport,
            "ap-claude-test",
            surface=self.verified,
            backup_dir=self.fixture.root / "backup",
        )
        self.assertTrue(report["written"])
        self.assertTrue(report["changed"])
        self.assertEqual(report["check"]["status"], "ok")
        self.assertIsNotNone(report["backup"])
        self.assertTrue(Path(report["backup"]).is_file())
        self.assertEqual(Path(report["backup"]).read_bytes(), before)
        document = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertIn("other", document["mcpServers"])
        self.assertEqual(document["custom"], {"keep": True})
        entry = document["mcpServers"]["agenttransfer-passport"]
        self.assertEqual(entry["command"], sys.executable)
        self.assertIn("--mcp", entry["args"])
        self.assertIn("--passport", entry["args"])
        self.assertIn("--passport-id", entry["args"])

    def test_foreign_same_name_entry_is_not_overwritten(self):
        config_path = self.workspace / ".mcp.json"
        foreign = {
            "mcpServers": {
                "agenttransfer-passport": {
                    "command": "foreign.exe",
                    "args": ["--unknown"],
                }
            }
        }
        config_path.write_text(json.dumps(foreign), encoding="utf-8")
        before = config_path.read_bytes()
        report = ci.install_project_mcp(
            self.workspace,
            self.fixture.passport,
            "ap-claude-test",
            surface=self.verified,
        )
        self.assertFalse(report["written"])
        self.assertEqual(report["reason"], "entry_conflict")
        self.assertIn("mcp_entry_conflict", report["warnings"])
        self.assertEqual(config_path.read_bytes(), before)

    def test_unverified_surface_writes_nothing(self):
        report = ci.install_project_mcp(
            self.workspace,
            self.fixture.passport,
            "ap-claude-test",
            surface={"status": "unverified", "reason": "cli_not_found"},
        )
        self.assertFalse(report["written"])
        self.assertEqual(report["reason"], "mcp_unverified")
        self.assertFalse((self.workspace / ".mcp.json").exists())

    def test_invalid_config_is_not_overwritten(self):
        config_path = self.workspace / ".mcp.json"
        config_path.write_text("{not-json", encoding="utf-8")
        before = config_path.read_bytes()
        report = ci.install_project_mcp(
            self.workspace,
            self.fixture.passport,
            "ap-claude-test",
            surface=self.verified,
        )
        self.assertFalse(report["written"])
        self.assertEqual(report["reason"], "config_invalid")
        self.assertEqual(config_path.read_bytes(), before)


class FakeCliTests(unittest.TestCase):
    def test_fake_cli_verifies_project_config(self):
        def runner(bin_path, args, **kwargs):
            if args == ["--version"]:
                return {
                    "status": "ok",
                    "returncode": 0,
                    "stdout": "2.1.330 (Claude Code)\n",
                    "stderr": "",
                }
            return {
                "status": "ok",
                "returncode": 0,
                "stdout": (
                    "agenttransfer-surface-probe: python -c ... - Pending approval "
                    "(run /mcp to approve .mcp.json)\n"
                ),
                "stderr": "",
            }

        with mock.patch(
            "claude_native.resolve_claude_bin",
            return_value={
                "found": True,
                "path": str(Path(sys.executable)),
                "source": "test",
            },
        ):
            result = ci.probe_config_surface("fake-claude", runner=runner)
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["evidence"]["contains_probe_server"])

    def test_fake_cli_timeout_is_unverified(self):
        def runner(bin_path, args, **kwargs):
            if args == ["--version"]:
                return {
                    "status": "ok",
                    "returncode": 0,
                    "stdout": "2.1.330\n",
                    "stderr": "",
                }
            return {
                "status": "timeout",
                "returncode": None,
                "stdout": "",
                "stderr": "",
            }

        with mock.patch(
            "claude_native.resolve_claude_bin",
            return_value={
                "found": True,
                "path": str(Path(sys.executable)),
                "source": "test",
            },
        ):
            result = ci.probe_config_surface("fake-claude", runner=runner)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "mcp_list_timeout")

    def test_fake_cli_auth_failure_is_unverified(self):
        def runner(bin_path, args, **kwargs):
            if args == ["--version"]:
                return {
                    "status": "ok",
                    "returncode": 0,
                    "stdout": "2.1.330\n",
                    "stderr": "",
                }
            return {
                "status": "failed",
                "returncode": 1,
                "stdout": "Authentication required\n",
                "stderr": "",
            }

        with mock.patch(
            "claude_native.resolve_claude_bin",
            return_value={
                "found": True,
                "path": str(Path(sys.executable)),
                "source": "test",
            },
        ):
            result = ci.probe_config_surface("fake-claude", runner=runner)
        self.assertEqual(result["status"], "unverified")
        self.assertEqual(result["reason"], "project_config_not_observed")


class GatingTests(unittest.TestCase):
    def test_claude_session_is_not_an_attach_target(self):
        self.assertNotIn("claude_session", pp.ATTACH_TARGETS)
        self.assertIn("claude_workspace", pp.ATTACH_TARGETS)
        result = run_cli(
            [
                "attach",
                "--target",
                "claude_session",
                "--passport",
                "unused",
                "--repo",
                ".",
            ]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid choice", (result.stderr or result.stdout).lower())

    def test_claude_attach_never_claims_native_session(self):
        fixture = ClaudeFixture()
        self.addCleanup(fixture.close)
        workspace_root = fixture.root / "workspaces"
        with mock.patch.object(
            ci,
            "probe_config_surface",
            return_value={
                "status": "unverified",
                "reason": "cli_not_found",
                "config_surface": ".mcp.json",
            },
        ):
            report = pp.attach_claude_workspace(
                fixture.passport, fixture.repo, workspace_root
            )
        self.assertFalse(report["native_session"])
        self.assertFalse(report["native_session_created"])
        self.assertEqual(report["session_injection"], "none")
        self.assertTrue(report["workspace_only"])


if __name__ == "__main__":
    unittest.main()
