"""Phase-9 S6 tests: attach to generic context and isolated TRAE workspace.

Generic attach only writes readable context files. TRAE workspace attach reuses
the existing isolated worktree/apply path. No native TRAE chat session is
created or claimed by either target.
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
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import at_common  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
import test_phase9_passport_s3 as s3fixture  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
LEGACY_HANDOFF = LEGACY_DIR / "handoff.json"
SAMPLE_REPO = ROOT / "sample" / "lab-booking"

BANNED_CLAIMS = ("原生 Session 已水合", "完整转移", "会话拓扑完整", "已水合")
REPORT_FIELDS = (
    "agent_id",
    "target",
    "native_session",
    "workspace_only",
    "same_model",
    "identity_continuity",
    "fidelity",
    "warnings",
)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_cli(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = passport_cli.main(argv)
    return code, buffer.getvalue()


def selected_untracked(handoff: dict) -> list[dict]:
    return [
        row
        for row in handoff["git_scene"]["untracked"]["files"]
        if row.get("selected")
    ]


def prepare_sample_repo(base: Path) -> Path:
    repo = base / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.autocrlf", "false"],
        check=True,
        capture_output=True,
    )
    baseline = load(LEGACY_HANDOFF)["git_scene"]["baseline_commit"]["sha"]
    subprocess.run(
        ["git", "-C", str(repo), "reset", "--hard", baseline],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "clean", "-fdx"],
        check=True,
        capture_output=True,
    )
    return repo


def git_state(repo: Path) -> tuple[str, str]:
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    return head, status


class GenericAttachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.passport = self.base / "legacy.passport"
        self.handoff = load(LEGACY_HANDOFF)
        passport_cli.detach_legacy(LEGACY_DIR, self.passport)

    def tearDown(self):
        self.temp.cleanup()

    def test_generic_writes_three_files_and_report(self):
        out = self.base / "context"
        report = passport_cli.attach_generic(self.passport, out)

        for name in ("AGENT_CONTEXT.md", "session/summary.md", "runtime/README.md"):
            path = out / name
            self.assertTrue(path.is_file(), name)
            self.assertTrue(path.read_text(encoding="utf-8").strip(), name)
        self.assertTrue((out / "attach-report.json").is_file())

        context = (out / "AGENT_CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("agent_id", context)
        self.assertIn("native_session：`false`", context)
        self.assertIn("workspace_only：`false`", context)
        self.assertIn("same_model：`false`", context)
        self.assertIn("identity_continuity：`legacy_unknown`", context)
        self.assertIn("这是 generic 上下文；没有创建聊天会话，也没有创建工作区。", context)

        saved = load(out / "attach-report.json")
        for field in REPORT_FIELDS:
            self.assertIn(field, saved)
        self.assertEqual(saved["agent_id"], report["agent_id"])
        self.assertEqual(saved["target"], "generic")
        self.assertFalse(saved["native_session"])
        self.assertFalse(saved["native_session_created"])
        self.assertFalse(saved["workspace_only"])
        self.assertFalse(saved["same_model"])
        self.assertEqual(saved["identity_continuity"], "legacy_unknown")
        self.assertEqual(saved["session_injection"], "none")
        self.assertIn("native_session_not_created", saved["warnings"])
        self.assertIn("generic_context_only", saved["warnings"])
        self.assertIn("source_model_unknown", saved["warnings"])
        self.assertIn("target_model_unknown", saved["warnings"])
        self.assertEqual(saved["files"], report["files"])

    def test_generic_refuses_non_empty_output(self):
        out = self.base / "context"
        out.mkdir()
        (out / "keep.txt").write_text("do not overwrite", encoding="utf-8")
        with self.assertRaises(passport_cli.AttachError) as caught:
            passport_cli.attach_generic(self.passport, out)
        self.assertEqual(caught.exception.code, "output_not_empty")
        self.assertEqual((out / "keep.txt").read_text(encoding="utf-8"), "do not overwrite")

    def test_generic_does_not_call_subprocess(self):
        out = self.base / "context"
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no subprocess")):
            passport_cli.attach_generic(self.passport, out)
        self.assertTrue((out / "AGENT_CONTEXT.md").is_file())

    def test_generic_cli_json_and_render(self):
        out = self.base / "cli-context"
        code, stdout = run_cli(
            ["attach", "--passport", str(self.passport), "--target", "generic",
             "--out", str(out), "--json"]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        for field in REPORT_FIELDS:
            self.assertIn(field, report)
        self.assertEqual(report["target"], "generic")
        self.assertFalse(report["native_session"])
        self.assertFalse(report["workspace_only"])

        text = passport_cli.render_attach(report)
        self.assertIn(report["agent_id"], text)
        self.assertIn("native_session：false", text)
        self.assertIn("workspace_only：false", text)
        self.assertIn("same_model：false", text)
        self.assertIn("identity_continuity：legacy_unknown", text)
        for phrase in BANNED_CLAIMS:
            self.assertNotIn(phrase, text)
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))

    def test_generic_cli_requires_out(self):
        code, stdout = run_cli(
            ["attach", "--passport", str(self.passport), "--target", "generic", "--json"]
        )
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertEqual(payload["error"]["code"], "missing_out")

    def test_generic_outputs_have_no_overclaim(self):
        out = self.base / "context"
        passport_cli.attach_generic(self.passport, out)
        for path in out.rglob("*"):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for phrase in BANNED_CLAIMS:
                self.assertNotIn(phrase, text, str(path))


class CodexGenericModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = s3fixture.create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.passport = self.base / "codex.passport"
        passport_cli.detach_codex(
            s3fixture.THREAD_ID,
            self.passport,
            repo=str(self.repo),
            codex_home=self.home,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_same_model_false_without_target_model(self):
        report = passport_cli.attach_generic(self.passport, self.base / "ctx-1")
        self.assertFalse(report["same_model"])
        self.assertTrue(report["model"]["source"]["known"])
        self.assertFalse(report["model"]["target"]["known"])
        self.assertIn("target_model_unknown", report["warnings"])
        self.assertEqual(report["identity_continuity"], "declared")

    def test_same_model_true_only_when_known_and_equal(self):
        report = passport_cli.attach_generic(
            self.passport,
            self.base / "ctx-2",
            target_model="test-model",
        )
        self.assertTrue(report["same_model"])
        self.assertTrue(report["model"]["target"]["known"])
        self.assertNotIn("model_mismatch", report["warnings"])
        self.assertNotIn("target_model_unknown", report["warnings"])

    def test_different_model_is_mismatch(self):
        report = passport_cli.attach_generic(
            self.passport,
            self.base / "ctx-3",
            target_model="other-model",
        )
        self.assertFalse(report["same_model"])
        self.assertIn("model_mismatch", report["warnings"])

    def test_known_different_provider_is_mismatch(self):
        report = passport_cli.attach_generic(
            self.passport,
            self.base / "ctx-4",
            target_model="test-model",
            target_model_provider="other-provider",
        )
        self.assertFalse(report["same_model"])
        self.assertIn("model_mismatch", report["warnings"])

    def test_legacy_unknown_source_never_same_model(self):
        self.assertFalse(
            passport_cli._resolve_target_model(
                {"provider": "unknown", "name": "unknown", "known": False},
                "test-model",
                None,
            )[0]
        )


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir(),
    "git or sample repository is unavailable",
)
class TraeWorkspaceAttachTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.passport = self.base / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_DIR, self.passport)
        self.handoff = load(LEGACY_HANDOFF)
        self.repo = prepare_sample_repo(self.base)
        self.workspace_root = self.base / "workspaces"

    def tearDown(self):
        self.temp.cleanup()

    def report_path(self, report: dict) -> Path:
        return Path(report["report_path"])

    def test_workspace_attach_restores_isolated_worktree(self):
        report = passport_cli.attach_trae_workspace(
            self.passport, self.repo, self.workspace_root, open_workspace=False
        )

        for field in REPORT_FIELDS:
            self.assertIn(field, report)
        self.assertEqual(report["target"], "trae_workspace")
        self.assertFalse(report["native_session"])
        self.assertFalse(report["native_session_created"])
        self.assertTrue(report["workspace_only"])
        self.assertFalse(report["same_model"])
        self.assertEqual(report["identity_continuity"], "legacy_unknown")
        self.assertEqual(report["session_injection"], "none")
        self.assertIn("native_session_not_created", report["warnings"])
        self.assertIn("workspace_only_attach", report["warnings"])
        self.assertFalse(report["open"]["requested"])
        self.assertEqual(report["open"]["reason"], "not_requested")
        self.assertFalse(report["open"]["native_session"])

        report_path = self.report_path(report)
        self.assertTrue(report_path.is_file())
        self.assertEqual(load(report_path)["agent_id"], report["agent_id"])

        worktree = Path(report["workspace"])
        self.assertTrue(worktree.is_dir())
        self.assertTrue(str(worktree).startswith(str(self.workspace_root)))
        self.assertFalse(str(worktree).startswith(str(self.repo)))

        staged_now, _ = at_common.patch_metadata(worktree, cached=True)
        unstaged_now, _ = at_common.patch_metadata(worktree, cached=False)
        self.assertEqual(
            staged_now, (self.passport / "runtime" / "git" / "staged.patch").read_bytes()
        )
        self.assertEqual(
            unstaged_now,
            (self.passport / "runtime" / "git" / "unstaged.patch").read_bytes(),
        )
        for row in selected_untracked(self.handoff):
            expected = (self.passport / "runtime" / "git" / "untracked" / row["path"]).read_bytes()
            self.assertEqual((worktree / row["path"]).read_bytes(), expected)
        self.assertFalse((worktree / "scratch" / "试用记录.md").exists())

        materials = Path(report["materials"])
        for name in (
            "handoff.md",
            "evidence.md",
            "instructions.md",
            "handoff.json",
            "schema/handoff.v0.schema.json",
            "schema/bundle.v0.schema.json",
            "patches/staged.patch",
            "patches/unstaged.patch",
            "README.txt",
        ):
            self.assertTrue((materials / name).is_file(), name)
        self.assertEqual(
            (materials / "patches" / "staged.patch").read_bytes(),
            (self.passport / "runtime" / "git" / "staged.patch").read_bytes(),
        )
        self.assertIn("handoff.md", report["files"])

    def test_original_repository_is_untouched(self):
        before = git_state(self.repo)
        passport_cli.attach_trae_workspace(
            self.passport, self.repo, self.workspace_root, open_workspace=False
        )
        after = git_state(self.repo)
        self.assertEqual(before, after)
        self.assertEqual(after[1], "")

    def test_workspace_attach_can_open_workspace_without_native_session(self):
        with mock.patch.object(
            passport_cli,
            "open_trae_workspace",
            side_effect=lambda workspace: {
                "requested": True,
                "opened": True,
                "mode": "trae_cli",
                "workspace": str(workspace),
                "native_session": False,
            },
        ) as opened:
            report = passport_cli.attach_trae_workspace(
                self.passport, self.repo, self.workspace_root, open_workspace=True
            )
        self.assertTrue(report["open"]["requested"])
        self.assertTrue(report["open"]["opened"])
        self.assertFalse(report["open"]["native_session"])
        self.assertFalse(report["native_session"])
        self.assertEqual(
            Path(opened.call_args.args[0]).resolve(), Path(report["workspace"]).resolve()
        )

    def test_workspace_attach_without_runtime_git_is_allowed_with_warning(self):
        bare = self.base / "bare.passport"
        passport_cli.detach_legacy(LEGACY_HANDOFF, bare)
        report = passport_cli.attach_trae_workspace(
            bare, self.repo, self.workspace_root
        )
        self.assertFalse(report["runtime_git_applied"])
        self.assertEqual(report["snapshot_origin"], "missing")
        self.assertEqual(report["applied"], "none")
        self.assertEqual(report["applied_base"], "none")
        self.assertEqual(report["dirty_layers"], [])
        self.assertIn("runtime_git_missing", report["warnings"])
        self.assertTrue(Path(report["workspace"]).is_dir())

    def test_workspace_attach_rejects_non_git_repo(self):
        not_repo = self.base / "not-repo"
        not_repo.mkdir()
        with self.assertRaises(passport_cli.AttachError) as caught:
            passport_cli.attach_trae_workspace(self.passport, not_repo, self.workspace_root)
        self.assertEqual(caught.exception.code, "project_code_required")

    def test_workspace_root_inside_repo_is_rejected(self):
        with self.assertRaises(passport_cli.AttachError) as caught:
            passport_cli.attach_trae_workspace(
                self.passport, self.repo, self.repo / "inside"
            )
        self.assertEqual(caught.exception.code, "workspace_root_inside_repo")

    def test_second_attach_to_same_workspace_root_is_rejected(self):
        passport_cli.attach_trae_workspace(
            self.passport, self.repo, self.workspace_root, open_workspace=False
        )
        with self.assertRaises(passport_cli.AttachError) as caught:
            passport_cli.attach_trae_workspace(
                self.passport, self.repo, self.workspace_root, open_workspace=False
            )
        self.assertEqual(caught.exception.code, "workspace_exists")

    def test_cli_workspace_attach_reports_fields(self):
        code, stdout = run_cli(
            [
                "attach",
                "--passport",
                str(self.passport),
                "--target",
                "trae_workspace",
                "--repo",
                str(self.repo),
                "--workspace-root",
                str(self.workspace_root),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        for field in REPORT_FIELDS:
            self.assertIn(field, report)
        self.assertTrue(report["workspace_only"])
        self.assertFalse(report["native_session"])
        self.assertFalse(report["open"]["opened"])
        text = passport_cli.render_attach(report)
        self.assertIn("native_session：false", text)
        self.assertIn("workspace_only：true", text)
        for phrase in BANNED_CLAIMS:
            self.assertNotIn(phrase, text)
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))
        for name in ("handoff.md", "instructions.md"):
            material_text = (Path(report["materials"]) / name).read_text(encoding="utf-8")
            self.assertNotIn("原生 Session 已水合", material_text)


class OpenWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name) / "workspace"
        self.workspace.mkdir()
        (self.workspace / "main.py").write_text("print('real project')\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_gui_command_only_opens_workspace(self):
        with mock.patch.object(passport_cli, "_find_trae", return_value={"exe": "trae.exe", "kind": "gui"}), \
                mock.patch.object(passport_cli.subprocess, "Popen") as popen:
            result = passport_cli.open_trae_workspace(self.workspace)
        self.assertTrue(result["requested"])
        self.assertTrue(result["opened"])
        self.assertFalse(result["native_session"])
        self.assertEqual(result["mode"], "trae_gui")
        command = popen.call_args.args[0]
        self.assertEqual(command, ["trae.exe", "-n", str(self.workspace)])

    def test_cli_kind_uses_cmd_shell(self):
        with mock.patch.object(passport_cli, "_find_trae", return_value={"exe": "trae-cn.cmd", "kind": "cli"}), \
                mock.patch.object(passport_cli.subprocess, "Popen") as popen:
            result = passport_cli.open_trae_workspace(self.workspace)
        self.assertTrue(result["opened"])
        self.assertEqual(result["mode"], "trae_cli")
        command = popen.call_args.args[0]
        self.assertEqual(command[1:3], ["/c", "trae-cn.cmd"])
        self.assertEqual(command[-2:], ["-n", str(self.workspace)])

    def test_trae_not_found_does_not_claim_open(self):
        with mock.patch.object(passport_cli, "_find_trae", return_value={}):
            result = passport_cli.open_trae_workspace(self.workspace)
        self.assertTrue(result["requested"])
        self.assertFalse(result["opened"])
        self.assertFalse(result["native_session"])
        self.assertEqual(result["error"], "trae_not_found")


if __name__ == "__main__":
    unittest.main(verbosity=2)
