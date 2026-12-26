"""S2-1: the AGENTS.md projection is marker-based, idempotent and non-destructive."""
from __future__ import annotations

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
from at_common import sha256_bytes  # noqa: E402

SAMPLE_REPO = ROOT / "sample" / "lab-booking"
HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"


def load_handoff() -> tuple[dict, bytes]:
    raw = HANDOFF.read_bytes()
    return json.loads(raw.decode("utf-8")), raw


def copy_handoff(overrides: dict) -> dict:
    document, _ = load_handoff()
    document = json.loads(json.dumps(document, ensure_ascii=False))
    document["current_task"].update(overrides)
    return document


def segment_of(text: str) -> str:
    start = text.index(agenttransfer.AGENTS_MD_BEGIN)
    stop = text.index(agenttransfer.AGENTS_MD_END) + len(agenttransfer.AGENTS_MD_END)
    if text[stop:stop + 1] == "\n":
        stop += 1
    return text[start:stop]


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=str(repo), capture_output=True)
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
    git(
        repo,
        "add",
        "tests/test_booking_limits.py",
        "tests/test_booking_conflict.py",
    )
    git(repo, "clean", "-qfd")
    return repo


class AgentsMdRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-1-render-")
        self.root = Path(self.temp.name)
        self.handoff, _ = load_handoff()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_render_points_at_task_paths_and_commands(self) -> None:
        guard_doc = guard_compiler.compile_guard(self.handoff, "0" * 64)
        text = agenttransfer.render_agents_md(self.handoff, guard_doc)

        task = self.handoff["current_task"]
        self.assertIn(task["title"], text)
        self.assertIn("`in_progress`", text)
        for path in task["allowed_paths"]:
            self.assertIn(f"`{path}`", text)
        for path in task["frozen_tests"]:
            self.assertIn(f"`{path}`", text)
        self.assertIn("## 硬约束", text)
        self.assertIn("git reset", text)
        self.assertIn("pre-commit", text)
        for command in task["verification"]["commands"]:
            self.assertIn(f"`{command['command_id']}`", text)
            self.assertIn(command["command"], text)
            self.assertIn(f"cwd：`{command['cwd']}`", text)
            self.assertIn(command["expected"], text)
        for entry in (
            "materials/handoff.md",
            "materials/evidence.md",
            "materials/rules/agenttransfer.md",
        ):
            self.assertIn(entry, text)
        self.assertTrue(text.startswith(agenttransfer.AGENTS_MD_BEGIN))
        self.assertIn(agenttransfer.AGENTS_MD_END, text)

    def test_render_is_deterministic(self) -> None:
        first = agenttransfer.render_agents_md(self.handoff)
        second = agenttransfer.render_agents_md(self.handoff)
        self.assertEqual(first, second)


class AgentsMdInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-1-install-")
        self.root = Path(self.temp.name)
        self.workspace = self.root / "worktree"
        self.workspace.mkdir()
        self.materials = self.root / "materials"
        self.handoff, _ = load_handoff()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_install_creates_agents_md_and_sidecar(self) -> None:
        block = agenttransfer.install_agents_md(
            self.workspace, self.handoff, None, self.materials
        )
        self.assertTrue(block["written"], block)
        self.assertTrue(block["changed"])
        path = self.workspace / "AGENTS.md"
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8")
        self.assertIn(self.handoff["current_task"]["title"], text)
        self.assertIn("V-001", text)

        sidecar = json.loads(
            (self.workspace / ".agenttransfer" / "agents-md.json").read_text(
                encoding="utf-8"
            )
        )
        segment = segment_of(text)
        self.assertEqual(sidecar["segment_sha256"], sha256_bytes(segment.encode("utf-8")))
        self.assertEqual(sidecar["segment_bytes"], len(segment.encode("utf-8")))
        self.assertEqual(sidecar["handoff_id"], self.handoff["handoff_id"])

    def test_repeat_install_is_idempotent(self) -> None:
        first = agenttransfer.install_agents_md(
            self.workspace, self.handoff, None, self.materials
        )
        path = self.workspace / "AGENTS.md"
        before = path.read_bytes()
        second = agenttransfer.install_agents_md(
            self.workspace, self.handoff, None, self.materials
        )
        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"], second)
        self.assertFalse(second["sidecar_changed"], second)
        self.assertEqual(path.read_bytes(), before)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_BEGIN), 1)
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_END), 1)

    def test_custom_content_is_preserved_and_segment_appended(self) -> None:
        path = self.workspace / "AGENTS.md"
        custom = "# 我自己的仓库约定\n\n- 只用标准库\n"
        path.write_text(custom, encoding="utf-8", newline="\n")

        block = agenttransfer.install_agents_md(
            self.workspace, self.handoff, None, self.materials
        )
        self.assertTrue(block["written"], block)
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(custom))
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_BEGIN), 1)
        self.assertIn(self.handoff["current_task"]["title"], text)

    def test_repeat_attach_replaces_segment_instead_of_duplicating(self) -> None:
        path = self.workspace / "AGENTS.md"
        custom = "# 保留我\n"
        path.write_text(custom, encoding="utf-8", newline="\n")
        agenttransfer.install_agents_md(self.workspace, self.handoff, None, self.materials)

        changed = copy_handoff({"title": "新的任务标题（重导）"})
        block = agenttransfer.install_agents_md(
            self.workspace, changed, None, self.materials
        )
        self.assertTrue(block["changed"], block)
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(custom))
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_BEGIN), 1)
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_END), 1)
        self.assertIn("新的任务标题（重导）", text)
        self.assertNotIn(self.handoff["current_task"]["title"], text)

    def test_incomplete_marker_fails_closed_without_writing(self) -> None:
        path = self.workspace / "AGENTS.md"
        original = "# 用户内容\n\n" + agenttransfer.AGENTS_MD_BEGIN + "\n未完成\n"
        path.write_text(original, encoding="utf-8", newline="\n")
        before = path.read_bytes()

        block = agenttransfer.install_agents_md(
            self.workspace, self.handoff, None, self.materials
        )
        self.assertFalse(block["written"], block)
        self.assertIn("标记", block["error"])
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((self.workspace / ".agenttransfer" / "agents-md.json").exists())


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir(),
    "git or sample repository is unavailable",
)
class AgentsMdApplyProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-1-apply-")
        self.root = Path(self.temp.name)
        self.repo = prepare_repo(self.root)
        self.workspace = self.root / "worktree"
        shutil.copytree(self.repo, self.workspace)
        self.handoff, self.handoff_bytes = load_handoff()
        self.materials = self.root / "materials"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_worktree_mode_writes_projection_and_keeps_b_untouched(self) -> None:
        before = git(self.repo, "status", "--porcelain=v1", "--untracked-files=all")
        bundle = {"files": {"handoff.json": self.handoff_bytes}}
        block = agenttransfer.install_guard(
            bundle, self.handoff, self.workspace, self.materials, "worktree", None
        )
        self.assertTrue(block["compiled"], block)
        self.assertTrue(block["agents_md"]["written"], block["agents_md"])
        agents_path = self.workspace / "AGENTS.md"
        self.assertTrue(agents_path.is_file())
        text = agents_path.read_text(encoding="utf-8")
        self.assertIn(self.handoff["current_task"]["title"], text)
        self.assertIn("V-001", text)
        self.assertTrue((self.workspace / ".agenttransfer" / "agents-md.json").is_file())
        self.assertEqual(
            git(self.repo, "status", "--porcelain=v1", "--untracked-files=all"),
            before,
        )

        second = agenttransfer.install_guard(
            bundle, self.handoff, self.workspace, self.materials, "worktree", None
        )
        self.assertTrue(second["agents_md"]["written"], second["agents_md"])
        self.assertFalse(second["agents_md"]["changed"], second["agents_md"])
        self.assertEqual(
            agents_path.read_text(encoding="utf-8").count(
                agenttransfer.AGENTS_MD_BEGIN
            ),
            1,
        )

    def test_existing_mode_does_not_modify_b_repository(self) -> None:
        before = git(self.repo, "status", "--porcelain=v1", "--untracked-files=all")
        bundle = {"files": {"handoff.json": self.handoff_bytes}}
        block = agenttransfer.install_guard(
            bundle, self.handoff, self.repo, self.materials, "existing", None
        )
        self.assertFalse(block["agents_md"]["written"], block["agents_md"])
        self.assertIn("existing", block["agents_md"]["reason"])
        self.assertFalse((self.repo / "AGENTS.md").exists())
        self.assertEqual(
            git(self.repo, "status", "--porcelain=v1", "--untracked-files=all"),
            before,
        )


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir(),
    "git or sample repository is unavailable",
)
class AgentsMdAttachTests(unittest.TestCase):
    def setUp(self) -> None:
        import passport as passport_cli

        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-1-attach-")
        self.base = Path(self.temp.name)
        source = ROOT / "sample" / "lab-booking-handoff"
        self.passport = self.base / "legacy.passport"
        passport_cli.detach_legacy(source, self.passport)
        self.handoff = json.loads(
            (source / "handoff.json").read_text(encoding="utf-8")
        )
        self.repo = self.base / "attach-repo"
        shutil.copytree(SAMPLE_REPO, self.repo)
        subprocess.run(
            ["git", "-C", str(self.repo), "config", "core.autocrlf", "false"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "reset",
                "--hard",
                self.handoff["git_scene"]["baseline_commit"]["sha"],
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo), "clean", "-fdx"],
            check=True,
            capture_output=True,
        )
        self.workspace_root = self.base / "workspaces"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_trae_workspace_attach_writes_agents_md(self) -> None:
        import passport as passport_cli

        before = git(self.repo, "status", "--porcelain=v1", "--untracked-files=all")
        report = passport_cli.attach_trae_workspace(
            self.passport, self.repo, self.workspace_root, open_workspace=False
        )
        workspace = Path(report["workspace"])
        agents_path = workspace / "AGENTS.md"
        self.assertTrue(agents_path.is_file())
        self.assertTrue(report["agents_md"]["written"], report["agents_md"])
        text = agents_path.read_text(encoding="utf-8")
        self.assertIn(self.handoff["current_task"]["title"], text)
        self.assertIn("V-001", text)
        self.assertEqual(text.count(agenttransfer.AGENTS_MD_BEGIN), 1)
        sidecar = json.loads(
            (workspace / ".agenttransfer" / "agents-md.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(sidecar["handoff_id"], self.handoff["handoff_id"])
        self.assertEqual(
            sidecar["segment_sha256"],
            sha256_bytes(segment_of(text).encode("utf-8")),
        )
        self.assertEqual(
            git(self.repo, "status", "--porcelain=v1", "--untracked-files=all"),
            before,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
