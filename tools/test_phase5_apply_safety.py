"""Phase-5 repeat-apply safety: never lose B's files, Git state or commits.

Run: python tools/test_phase5_apply_safety.py -v
Requires dist/lab-booking.agenttransfer and sample/lab-booking.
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
import zipfile
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF_ID = "lab-booking-handoff-v0-phase2"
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


def clone_dirty(dst: Path) -> Path:
    subprocess.run(["git", "clone", "--quiet", str(A_REPO), str(dst)], check=True)
    (dst / "notes").mkdir(exist_ok=True)
    (dst / "notes" / "B本地说明.md").write_text("B 的本地备注\n", encoding="utf-8")
    with (dst / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n## B 的本地备注\n\n- 不得被覆盖。\n")
    return dst


class ApplySafetyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BUNDLE.exists():
            raise unittest.SkipTest("dist/lab-booking.agenttransfer 不存在，先运行导出")
        cls.base_tmp = Path(tempfile.mkdtemp(prefix="at-safety-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def tmp(self, name: str) -> Path:
        path = self.base_tmp / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        return path

    def paths(self, ws: Path) -> dict:
        handoff_dir = ws / HANDOFF_DIR
        return {
            "root": ws,
            "handoff_dir": handoff_dir,
            "worktree": handoff_dir / "worktree",
            "materials": handoff_dir / "materials",
            "report": handoff_dir / "receive-report.json",
            "first_report": handoff_dir / "receive-report.first.json",
        }

    def report(self, ws: Path) -> dict:
        return json.loads(self.paths(ws)["report"].read_text(encoding="utf-8"))

    def apply(self, repo: Path, ws: Path, bundle: Path = BUNDLE) -> tuple[int, str]:
        return run_cli(["apply", str(bundle), "--repo", str(repo), "--workspace-root", str(ws)])

    def committer(self) -> list[str]:
        return ["-c", "user.name=Receiver B", "-c", "user.email=b@example.invalid"]

    def test_01_reapply_preserves_uncommitted_progress(self):
        repo = clone_dirty(self.tmp("b-uncommitted"))
        ws = self.tmp("ws-uncommitted")
        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        p = self.paths(ws)
        self.assertTrue(p["worktree"].exists())
        first_report = p["report"].read_bytes()

        with (p["worktree"] / "app" / "booking.py").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n# B 继续开发（暂存）\n")
        git(p["worktree"], "add", "app/booking.py")
        with (p["worktree"] / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\nB 继续开发（未暂存）\n")
        (p["worktree"] / "B进度.md").write_text("不要丢\n", encoding="utf-8")
        status_before = git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all")
        head_before = git(p["worktree"], "rev-parse", "HEAD").strip()
        booking_bytes = (p["worktree"] / "app" / "booking.py").read_bytes()

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        self.assertIn("已有接手进度", out)
        self.assertEqual(git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        self.assertEqual(git(p["worktree"], "rev-parse", "HEAD").strip(), head_before)
        self.assertEqual((p["worktree"] / "app" / "booking.py").read_bytes(), booking_bytes)
        self.assertEqual((p["worktree"] / "B进度.md").read_text(encoding="utf-8"), "不要丢\n")
        self.assertIn(p["worktree"].resolve().as_posix(), git(repo, "worktree", "list", "--porcelain"))

        report = self.report(ws)
        self.assertTrue(report["repeat"])
        self.assertTrue(report["progress"]["has_progress"])
        self.assertIn("app/booking.py", report["progress"]["staged"])
        self.assertIn("B进度.md", report["progress"]["untracked"])
        self.assertEqual(report["worktree"]["steps"][0]["layer"], "reuse")
        self.assertTrue(report["worktree"]["reused"])
        self.assertTrue(report["materials"]["reused"])
        self.assertEqual(Path(report["next"]["open_directory"]), p["worktree"].resolve())
        self.assertEqual(Path(report["next"]["instruction_file"]), (p["materials"] / "instructions.md").resolve())
        self.assertEqual(p["first_report"].read_bytes(), first_report)

    def test_02_reapply_preserves_new_commits(self):
        repo = clone_dirty(self.tmp("b-commit"))
        ws = self.tmp("ws-commit")
        self.assertEqual(self.apply(repo, ws)[0], 0)
        p = self.paths(ws)
        (p["worktree"] / "docs").mkdir(exist_ok=True)
        (p["worktree"] / "docs" / "B提交记录.md").write_text("B 的第一次提交\n", encoding="utf-8")
        git(p["worktree"], "add", "docs/B提交记录.md")
        git(p["worktree"], *self.committer(), "commit", "-m", "B 的第一次提交", "--", "docs/B提交记录.md")
        head_before = git(p["worktree"], "rev-parse", "HEAD").strip()
        status_before = git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        self.assertEqual(git(p["worktree"], "rev-parse", "HEAD").strip(), head_before)
        self.assertEqual(git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        self.assertEqual(
            git(p["worktree"], "log", "-1", "--format=%s").strip(), "B 的第一次提交"
        )
        report = self.report(ws)
        self.assertEqual(report["progress"]["commits_ahead"], 1)
        self.assertEqual(report["scene"]["head"], head_before)

    def test_03_existing_mode_reapply_preserves_progress_and_materials(self):
        repo = self.tmp("b-existing-progress")
        shutil.copytree(A_REPO, repo)
        shutil.rmtree(repo / "scratch", ignore_errors=True)
        ws = self.tmp("ws-existing-progress")
        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        p = self.paths(ws)
        self.assertEqual(self.report(ws)["scene"]["decision"], "existing")
        (p["materials"] / "keep.txt").write_text("材料也要保留\n", encoding="utf-8")

        (repo / "B仓库备注.md").write_text("B 在 existing 模式继续\n", encoding="utf-8")
        git(repo, "add", "B仓库备注.md")
        git(repo, *self.committer(), "commit", "-m", "B existing 进度", "--", "B仓库备注.md")
        head_before = git(repo, "rev-parse", "HEAD").strip()
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        self.assertEqual(git(repo, "rev-parse", "HEAD").strip(), head_before)
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        self.assertTrue((p["materials"] / "keep.txt").is_file())
        self.assertFalse(p["worktree"].exists())
        report = self.report(ws)
        self.assertEqual(report["scene"]["decision"], "existing")
        self.assertEqual(report["progress"]["commits_ahead"], 1)
        self.assertIsNone(report["worktree"]["path"])
        self.assertTrue(report["materials"]["reused"])

    def test_04_unregistered_target_is_preserved(self):
        repo = clone_dirty(self.tmp("b-unregistered"))
        ws = self.tmp("ws-unregistered")
        p = self.paths(ws)
        p["worktree"].mkdir(parents=True)
        (p["worktree"] / "keep.txt").write_text("归属不清也不能删\n", encoding="utf-8")
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 3, out)
        self.assertIn("无法核实归属", out)
        self.assertTrue((p["worktree"] / "keep.txt").is_file())
        self.assertFalse(p["report"].exists())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)

    def test_05_same_handoff_different_bundle_stops(self):
        repo = clone_dirty(self.tmp("b-other-bundle"))
        ws = self.tmp("ws-other-bundle")
        self.assertEqual(self.apply(repo, ws)[0], 0)
        p = self.paths(ws)
        (p["worktree"] / "B进度.md").write_text("进度保留\n", encoding="utf-8")
        report_before = p["report"].read_bytes()
        status_before = git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all")

        variant = self.tmp("variant.agenttransfer")
        shutil.copyfile(BUNDLE, variant)
        with zipfile.ZipFile(variant, "a") as zf:
            zf.comment = b"same handoff, different bundle bytes"
        self.assertNotEqual(agenttransfer.read_bundle(variant)["sha256"], self.report(ws)["bundle"]["sha256"])

        code, out = self.apply(repo, ws, variant)
        self.assertEqual(code, 3, out)
        self.assertIn("包摘要不同", out)
        self.assertEqual(p["report"].read_bytes(), report_before)
        self.assertEqual(git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        self.assertEqual((p["worktree"] / "B进度.md").read_text(encoding="utf-8"), "进度保留\n")

    def test_06_concurrent_lock_blocks_without_changes(self):
        repo = clone_dirty(self.tmp("b-lock"))
        ws = self.tmp("ws-lock")
        ws.mkdir(parents=True)
        lock = ws / f".{HANDOFF_DIR}.apply.lock"
        lock.write_text('{"pid": 1}\n', encoding="utf-8")
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 3, out)
        self.assertIn("接收锁", out)
        self.assertTrue(lock.is_file())
        self.assertFalse((ws / HANDOFF_DIR).exists())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)

    def test_07_old_report_without_next_paths_stops_and_preserves(self):
        repo = clone_dirty(self.tmp("b-old-report"))
        ws = self.tmp("ws-old-report")
        self.assertEqual(self.apply(repo, ws)[0], 0)
        p = self.paths(ws)
        raw = self.report(ws)
        raw.pop("next", None)
        p["report"].write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report_before = p["report"].read_bytes()
        status_before = git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 3, out)
        self.assertIn("保守", out)
        self.assertEqual(p["report"].read_bytes(), report_before)
        self.assertTrue(p["worktree"].exists())
        self.assertEqual(git(p["worktree"], "status", "--porcelain=v1", "--untracked-files=all"), status_before)

    def test_08_old_report_with_paths_is_upgraded(self):
        repo = clone_dirty(self.tmp("b-upgrade"))
        ws = self.tmp("ws-upgrade")
        self.assertEqual(self.apply(repo, ws)[0], 0)
        p = self.paths(ws)
        raw = self.report(ws)
        raw["report_version"] = "agenttransfer.receive.v0"
        p["report"].write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 0, out)
        report = self.report(ws)
        self.assertTrue(report["repeat"])
        self.assertEqual(report["report_version"], "agenttransfer.receive.v1")
        self.assertEqual(report["upgraded_from_version"], "agenttransfer.receive.v0")
        self.assertTrue(p["first_report"].is_file())

    def test_09_report_write_failure_keeps_restored_workspace(self):
        repo = clone_dirty(self.tmp("b-report-fail"))
        ws = self.tmp("ws-report-fail")
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")
        with mock.patch.object(agenttransfer, "write_receive_report", side_effect=OSError("disk full")):
            code, out = self.apply(repo, ws)
        self.assertEqual(code, 4, out)
        self.assertIn("报告写入失败", out)
        p = self.paths(ws)
        self.assertTrue(p["worktree"].exists())
        self.assertTrue((p["materials"] / "instructions.md").is_file())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        self.assertIn(p["worktree"].resolve().as_posix(), git(repo, "worktree", "list", "--porcelain"))

    def test_10_failed_report_target_is_preserved(self):
        repo = clone_dirty(self.tmp("b-failed-report"))
        ws = self.tmp("ws-failed-report")
        p = self.paths(ws)
        p["handoff_dir"].mkdir(parents=True)
        failed = {
            "report_version": "agenttransfer.receive.v1",
            "result": "failed",
            "handoff_id": HANDOFF_ID,
            "bundle": {"sha256": "0" * 64},
            "scene": {"workspace": str(p["worktree"])},
        }
        p["report"].write_text(json.dumps(failed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        report_before = p["report"].read_bytes()
        (p["handoff_dir"] / "keep.txt").write_text("失败现场也保留\n", encoding="utf-8")
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")

        code, out = self.apply(repo, ws)
        self.assertEqual(code, 3, out)
        self.assertIn("不是成功报告", out)
        self.assertEqual(p["report"].read_bytes(), report_before)
        self.assertTrue((p["handoff_dir"] / "keep.txt").is_file())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)


if __name__ == "__main__":
    unittest.main(verbosity=2)
