"""P0-3: review gate must enforce a test-count floor and keep frozen tests."""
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

import review_gate  # noqa: E402

GATE = TOOLS / "review_gate.py"


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def demo_test_source(count: int = 11) -> str:
    lines = ["import unittest", "", "", "class DemoTest(unittest.TestCase):"]
    for index in range(count):
        lines.extend([f"    def test_{index:02d}(self):", "        self.assertEqual(1 + 1, 2)"])
    return "\n".join(lines) + "\n"


class ReviewGateFloorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="at-p0-3-"))
        self.repo = self.temp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "app").mkdir()
        (self.repo / "app" / "impl.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
        (self.repo / "app" / "booking.py").write_text(
            "def create_reservation(instrument_id, user, start, duration_minutes=None):\n"
            "    return {}\n",
            encoding="utf-8",
            newline="\n",
        )
        (self.repo / "data").mkdir()
        (self.repo / "data" / "state.json").write_text("{}\n", encoding="utf-8", newline="\n")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_demo.py").write_text(
            demo_test_source(), encoding="utf-8", newline="\n"
        )
        git(self.repo, "add", "-A")
        git(
            self.repo,
            "-c",
            "user.name=Source A",
            "-c",
            "user.email=a@example.invalid",
            "commit",
            "-q",
            "-m",
            "baseline",
        )
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.baseline_path = self.temp / "baseline.json"
        baseline = {
            "head": self.head,
            "test_hashes": {
                "tests/test_demo.py": sha256_file(self.repo / "tests" / "test_demo.py")
            },
            "frozen_tests": ["tests/test_demo.py"],
            "public_tests": ["tests/test_demo.py"],
            "data_file": {
                "path": "data/state.json",
                "sha256": sha256_file(self.repo / "data" / "state.json"),
            },
            "initial_tests": {"ran": 11, "exit_code": 0, "result": "OK"},
        }
        self.baseline_path.write_text(
            json.dumps(baseline, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

    def commit(self, message: str) -> str:
        git(self.repo, "add", "-A")
        git(
            self.repo,
            "-c",
            "user.name=Receiver B",
            "-c",
            "user.email=b@example.invalid",
            "commit",
            "-q",
            "-m",
            message,
        )
        return git(self.repo, "rev-parse", "HEAD")

    def gate(self, sha: str) -> tuple[int, dict, str]:
        out = self.temp / "gate.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(GATE),
                "--check",
                "first-commit",
                "--repo",
                str(self.repo),
                "--baseline",
                str(self.baseline_path),
                "--commit",
                sha,
                "--out",
                str(out),
                "--timeout",
                "120",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        record = json.loads(out.read_text(encoding="utf-8"))
        return proc.returncode, record, (proc.stdout or "") + (proc.stderr or "")

    @staticmethod
    def row(record: dict, name: str) -> dict:
        return next(item for item in record["checks"] if item["name"] == name)

    def test_01_clean_commit_passes_with_real_test_count(self) -> None:
        (self.repo / "app" / "impl.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        sha = self.commit("fix: demo")
        code, record, out = self.gate(sha)
        self.assertEqual(code, 0, out)
        self.assertEqual(record["result"], "pass")
        tests = self.row(record, "tests:full-suite")
        self.assertEqual(tests["ran"], 11)
        self.assertEqual(tests["min_ran"], 11)
        self.assertEqual(self.row(record, "clean-copy:frozen-tests")["result"], "pass")
        self.assertEqual(self.row(record, "clean-copy:test-files")["result"], "pass")

    def test_02_zero_test_exit_is_rejected(self) -> None:
        (self.repo / "app" / "impl.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        (self.repo / "tests" / "test_zz_exit.py").write_text(
            "import os\n"
            "import sys\n"
            "\n"
            "sys.stdout.write('OK\\n')\n"
            "sys.stdout.flush()\n"
            "os._exit(0)\n",
            encoding="utf-8",
            newline="\n",
        )
        sha = self.commit("test: fake pass")
        code, record, out = self.gate(sha)
        self.assertEqual(code, 1, out)
        self.assertEqual(record["result"], "fail")
        tests = self.row(record, "tests:full-suite")
        self.assertEqual(tests["result"], "fail")
        self.assertEqual(tests["ran"], 0)
        self.assertEqual(tests["min_ran"], 11)
        self.assertIn("ran 0 < min 11", tests["detail"])

    def test_03_export_ignore_drops_frozen_tests(self) -> None:
        (self.repo / "app" / "impl.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        (self.repo / "tests" / ".gitattributes").write_text(
            "test_demo.py export-ignore\n", encoding="utf-8", newline="\n"
        )
        sha = self.commit("chore: hide tests from archive")
        code, record, out = self.gate(sha)
        self.assertEqual(code, 1, out)
        self.assertEqual(record["result"], "fail")
        frozen = self.row(record, "clean-copy:frozen-tests")
        self.assertEqual(frozen["result"], "fail")
        self.assertIn("export-ignore", frozen["detail"])
        self.assertIn("tests/test_demo.py", frozen["missing"])
        self.assertEqual(self.row(record, "clean-copy:test-files")["result"], "fail")

    def test_04_missing_baseline_count_falls_back_to_one(self) -> None:
        passed = review_gate.tests_check(
            {"exit_code": 0, "output": "Ran 1 test in 0.001s\n\nOK\n"}, {}
        )
        self.assertEqual(passed["result"], "pass")
        self.assertEqual(passed["min_ran"], 1)
        failed = review_gate.tests_check(
            {"exit_code": 0, "output": "Ran 0 tests in 0.000s\n\nOK\n"}, {}
        )
        self.assertEqual(failed["result"], "fail")
        self.assertIn("ran 0 < min 1", failed["detail"])

    def test_05_below_floor_is_rejected(self) -> None:
        row = review_gate.tests_check(
            {"exit_code": 0, "output": "Ran 9 tests in 0.010s\n\nOK\n"},
            {"initial_tests": {"ran": 11}},
        )
        self.assertEqual(row["result"], "fail")
        self.assertEqual(row["ran"], 9)
        self.assertEqual(row["min_ran"], 11)
        self.assertIn("ran 9 < min 11", row["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
