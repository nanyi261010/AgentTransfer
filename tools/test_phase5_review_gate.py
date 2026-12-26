"""Phase-5 review gate regressions: workspace vs first-commit acceptance.

Run: python tools/test_phase5_review_gate.py -v
Requires dist/lab-booking.agenttransfer, sample/lab-booking and
dist/phase3/a-baseline.json.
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
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
HANDOFF_DIR = "lab-booking-handoff-v0-phase2"
GATE = TOOLS / "review_gate.py"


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


class ReviewGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for path in (BUNDLE, A_REPO, BASELINE):
            if not path.exists():
                raise unittest.SkipTest(f"缺少前置产物: {path}")
        cls.baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        cls.base_tmp = Path(tempfile.mkdtemp(prefix="at-gate-"))
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def tmp(self, name: str) -> Path:
        path = self.base_tmp / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        return path

    def prepare(self, name: str) -> tuple[Path, Path]:
        repo = self.tmp(name)
        subprocess.run(["git", "clone", "--quiet", str(A_REPO), str(repo)], check=True)
        ws = self.tmp(name + "-ws")
        with contextlib.redirect_stdout(io.StringIO()):
            code = agenttransfer.main(
                ["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)]
            )
        self.assertEqual(code, 0)
        worktree = ws / HANDOFF_DIR / "worktree"
        self.assertTrue(worktree.exists())
        return repo, worktree

    def implement_conflict(self, worktree: Path) -> None:
        path = worktree / "app" / "booking.py"
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        old = "    start_dt = _parse_start(start)\n    records = storage.load_reservations()\n"
        new = (
            "    start_dt = _parse_start(start)\n"
            "    end_dt = start_dt + timedelta(minutes=duration_minutes)\n"
            "    records = storage.load_reservations()\n"
            "    _ensure_no_conflict(records, instrument_id, start_dt, end_dt)\n"
        )
        self.assertIn(old, text)
        text = text.replace(old, new)
        helper = (
            "\n\ndef _ensure_no_conflict(records, instrument_id, start_dt, end_dt):\n"
            '    """同一仪器的 pending/approved 预约不得与新区间重叠；首尾相接允许。"""\n'
            "    for record in records:\n"
            '        if record.get("instrument_id") != instrument_id:\n'
            "            continue\n"
            '        if record.get("status") not in ("pending", "approved"):\n'
            "            continue\n"
            '        existing_start = _parse_start(record.get("start"))\n'
            '        existing_end = _parse_start(record.get("end"))\n'
            "        if start_dt < existing_end and existing_start < end_dt:\n"
            '            raise BookingError("时间冲突")\n'
        )
        text = text.replace("\n\ndef _parse_start(start):", helper + "\n\ndef _parse_start(start):")
        path.write_text(text, encoding="utf-8", newline="\n")

    def committer(self) -> list[str]:
        return ["-c", "user.name=Receiver B", "-c", "user.email=b@example.invalid"]

    def commit_all(self, worktree: Path, message: str = "feat: 完成同一仪器预约冲突校验") -> str:
        git(worktree, "add", "-A")
        git(worktree, *self.committer(), "commit", "-m", message)
        return git(worktree, "rev-parse", "HEAD").strip()

    def gate(self, repo: Path, *extra: str) -> tuple[int, dict, str]:
        ReviewGateTest.counter += 1
        out = self.base_tmp / f"gate-result-{ReviewGateTest.counter}.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(GATE),
                "--repo",
                str(repo),
                "--baseline",
                str(BASELINE),
                "--out",
                str(out),
                *extra,
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        record = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
        return proc.returncode, record, (proc.stdout or "") + (proc.stderr or "")

    def check(self, record: dict, name: str) -> dict:
        return next(item for item in record["checks"] if item["name"] == name)

    # ---- workspace vs old HEAD -------------------------------------------

    def test_01_workspace_passes_before_commit_but_old_head_fails(self):
        _, worktree = self.prepare("old-head")
        self.implement_conflict(worktree)

        code, record, out = self.gate(worktree)
        self.assertEqual(code, 0, out)
        self.assertEqual(record["check_type"], "workspace")
        self.assertEqual(record["result"], "pass")
        self.assertEqual(record["head_at_check"], self.baseline["head"])
        self.assertTrue(record["dirty"])
        self.assertIsNone(record["tested_sha"])

        code, record, out = self.gate(
            worktree, "--check", "first-commit", "--commit", self.baseline["head"]
        )
        self.assertEqual(code, 1, out)
        self.assertEqual(record["check_type"], "first-commit")
        self.assertEqual(record["tested_sha"], self.baseline["head"])
        self.assertEqual(self.check(record, "commit:parent-is-baseline")["result"], "fail")

    def test_02_correct_first_commit_passes(self):
        _, worktree = self.prepare("correct")
        self.implement_conflict(worktree)
        sha = self.commit_all(worktree)

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", sha)
        self.assertEqual(code, 0, out)
        self.assertEqual(record["result"], "pass")
        self.assertEqual(record["tested_sha"], sha)
        self.assertEqual(record["actual_parents"], [self.baseline["head"]])
        self.assertEqual(record["tests"], "executed")
        self.assertEqual(record["test_exit_code"], 0)
        self.assertTrue(record["clean_copy"]["created"])
        self.assertTrue(record["clean_copy"]["removed"])

        code, record, out = self.gate(worktree)
        self.assertEqual(code, 0, out)
        self.assertFalse(record["dirty"])
        self.assertEqual(record["head_at_check"], sha)

    def test_03_wrong_parent_is_rejected(self):
        _, worktree = self.prepare("wrong-parent")
        self.implement_conflict(worktree)
        self.commit_all(worktree)
        with (worktree / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n第二个提交\n")
        second = self.commit_all(worktree, "docs: 第二个提交")

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", second)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.check(record, "commit:single-parent")["result"], "pass")
        self.assertEqual(self.check(record, "commit:parent-is-baseline")["result"], "fail")

    def test_04_merge_commit_is_rejected(self):
        _, worktree = self.prepare("merge")
        self.implement_conflict(worktree)
        sha = self.commit_all(worktree)
        tree = git(worktree, "rev-parse", f"{sha}^{{tree}}").strip()
        root = git(worktree, "rev-list", "--max-parents=0", "HEAD").strip()
        merge = git(
            worktree,
            *self.committer(),
            "commit-tree",
            tree,
            "-p",
            sha,
            "-p",
            root,
            "-m",
            "merge commit",
        ).strip()

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", merge)
        self.assertEqual(code, 1, out)
        self.assertEqual(record["actual_parents"], [sha, root])
        self.assertEqual(self.check(record, "commit:single-parent")["result"], "fail")

    def test_05_out_of_scope_change_is_rejected(self):
        _, worktree = self.prepare("out-of-scope")
        self.implement_conflict(worktree)
        (worktree / "scratch").mkdir(exist_ok=True)
        (worktree / "scratch" / "越界.md").write_text("不应提交\n", encoding="utf-8")
        sha = self.commit_all(worktree)

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", sha)
        self.assertEqual(code, 1, out)
        scope = self.check(record, "commit:allowed-paths")
        self.assertEqual(scope["result"], "fail")
        self.assertIn("scratch/越界.md", scope["outside"])
        self.assertEqual(self.check(record, "commit:parent-is-baseline")["result"], "pass")

    def test_06_modified_frozen_test_is_rejected(self):
        _, worktree = self.prepare("frozen")
        self.implement_conflict(worktree)
        with (worktree / "tests" / "test_booking_conflict.py").open(
            "a", encoding="utf-8", newline="\n"
        ) as fh:
            fh.write("\n# 篡改冻结测试\n")
        sha = self.commit_all(worktree)

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", sha)
        self.assertEqual(code, 1, out)
        frozen = self.check(record, "hash:tests/test_booking_conflict.py")
        self.assertEqual(frozen["result"], "fail")
        self.assertEqual(self.check(record, "commit:parent-is-baseline")["result"], "pass")
        self.assertEqual(self.check(record, "commit:allowed-paths")["result"], "pass")

    def test_07_failing_tests_are_rejected(self):
        _, worktree = self.prepare("tests-fail")
        self.implement_conflict(worktree)
        path = worktree / "app" / "booking.py"
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        self.assertIn("MAX_DURATION_MINUTES = 120", text)
        path.write_text(text.replace("MAX_DURATION_MINUTES = 120", "MAX_DURATION_MINUTES = 999"), encoding="utf-8", newline="\n")
        sha = self.commit_all(worktree)

        code, record, out = self.gate(worktree, "--check", "first-commit", "--commit", sha)
        self.assertEqual(code, 1, out)
        tests = self.check(record, "tests:full-suite")
        self.assertEqual(tests["result"], "fail")
        self.assertEqual(record["tests"], "executed")
        self.assertNotEqual(record["test_exit_code"], 0)
        self.assertEqual(self.check(record, "commit:parent-is-baseline")["result"], "pass")

    def test_08_timeout_is_reported_honestly(self):
        _, worktree = self.prepare("timeout")
        self.implement_conflict(worktree)
        sha = self.commit_all(worktree)

        code, record, out = self.gate(
            worktree, "--check", "first-commit", "--commit", sha, "--timeout", "0.001"
        )
        self.assertEqual(code, 1, out)
        self.assertEqual(record["tests"], "timeout")
        self.assertIsNone(record["test_exit_code"])
        tests = self.check(record, "tests:full-suite")
        self.assertEqual(tests["result"], "fail")
        self.assertIn("超时", tests["detail"])

    def test_09_missing_commit_is_rejected_without_running_tests(self):
        _, worktree = self.prepare("missing-commit")
        code, record, out = self.gate(
            worktree, "--check", "first-commit", "--commit", "0" * 40
        )
        self.assertEqual(code, 1, out)
        self.assertEqual(self.check(record, "commit:exists")["result"], "fail")
        self.assertEqual(record["tests"], "not_run")
        self.assertIsNone(record["tested_sha"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
