"""S2-2: attach environment self-check and fail-closed acceptance.

Run: python tools/test_s2_2_env_check.py -v
"""
from __future__ import annotations

import json
import platform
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

import env_check  # noqa: E402
import review_gate  # noqa: E402

SAMPLE_REPO = ROOT / "sample" / "lab-booking"
LEGACY_HANDOFF_DIR = ROOT / "sample" / "lab-booking-handoff"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip()


def handoff_with(**overrides) -> dict:
    document = {
        "handoff_id": "env-check-test",
        "current_task": {
            "verification": {
                "commands": [
                    {
                        "command_id": "V-001",
                        "cwd": ".",
                        "command": "python -m unittest discover -s tests -q",
                        "expected": "OK",
                    }
                ]
            }
        },
        "dependencies": {"status": "none", "entries": [], "notes": []},
    }
    document.update(overrides)
    return document


class CheckEnvUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-2-env-")
        self.workspace = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_clean_workspace_without_handoff_is_ok(self) -> None:
        report = env_check.check_env(self.workspace)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["missing"], [])
        names = {row["name"] for row in report["checks"]}
        self.assertIn("test_runner:unittest", names)
        self.assertEqual(report["repair_command"], None)

    def test_missing_requirement_reports_pip_command(self) -> None:
        (self.workspace / "requirements.txt").write_text(
            "agenttransfer-s2-2-not-installed==0.0.1\n", encoding="utf-8"
        )
        report = env_check.check_env(self.workspace)
        self.assertEqual(report["status"], "missing")
        self.assertTrue(
            any("agenttransfer-s2-2-not-installed" in item for item in report["missing"]),
            report["missing"],
        )
        self.assertEqual(report["repair_command"], "pip install -r requirements.txt")

    def test_python_version_hint_is_compared(self) -> None:
        handoff = handoff_with(
            dependencies={
                "status": "declared",
                "entries": [
                    {
                        "dependency_id": "DEP-001",
                        "name": "Python",
                        "kind": "runtime",
                        "required": True,
                        "declared_in": ["README.md"],
                        "version_hint": ">=99.0",
                        "verification": {
                            "configured": "ok",
                            "reachable": "ok",
                            "invoked": "ok",
                        },
                    }
                ],
                "notes": [],
            }
        )
        report = env_check.check_env(self.workspace, handoff)
        self.assertEqual(report["status"], "missing")
        self.assertTrue(
            any("Python 版本不满足" in item for item in report["missing"]),
            report["missing"],
        )

    def test_missing_verification_cwd_is_reported(self) -> None:
        handoff = handoff_with()
        handoff["current_task"]["verification"]["commands"][0]["cwd"] = "missing-dir"
        report = env_check.check_env(self.workspace, handoff)
        self.assertEqual(report["status"], "missing")
        self.assertTrue(
            any("missing-dir" in item and "不存在" in item for item in report["missing"]),
            report["missing"],
        )

    def test_missing_declared_tool_is_reported(self) -> None:
        handoff = handoff_with(
            dependencies={
                "status": "declared",
                "entries": [
                    {
                        "dependency_id": "DEP-002",
                        "name": "Frobnicator",
                        "kind": "runtime",
                        "required": True,
                        "declared_in": ["README.md"],
                        "verification": {
                            "configured": "ok",
                            "reachable": "ok",
                            "invoked": "ok",
                        },
                        "minimal_check": "frobnicator --version",
                    }
                ],
                "notes": [],
            }
        )
        report = env_check.check_env(self.workspace, handoff)
        self.assertEqual(report["status"], "missing")
        self.assertTrue(
            any("frobnicator" in item and "PATH" in item for item in report["missing"]),
            report["missing"],
        )

    def test_pytest_command_without_pytest_is_reported(self) -> None:
        handoff = handoff_with()
        handoff["current_task"]["verification"]["commands"][0]["command"] = "pytest -q"
        with mock.patch.object(
            env_check,
            "_module_available",
            side_effect=lambda name: False if name == "pytest" else True,
        ):
            report = env_check.check_env(self.workspace, handoff)
        self.assertEqual(report["status"], "missing")
        self.assertIn("python -m pip install pytest", report["repair_command"])
        self.assertTrue(
            any("pytest" in item for item in report["missing"]), report["missing"]
        )

    def test_version_satisfies_handles_common_hints(self) -> None:
        self.assertTrue(env_check.version_satisfies("3.12.1", ">=3.11"))
        self.assertFalse(env_check.version_satisfies("3.10.9", ">=3.11"))
        self.assertTrue(env_check.version_satisfies("3.11.2", "~=3.11"))
        self.assertTrue(env_check.version_satisfies("3.12.0", "~=3.11"))
        self.assertFalse(env_check.version_satisfies("4.0.0", "~=3.11"))
        self.assertIsNone(env_check.version_satisfies("3.12.0", "随便写的版本"))

    def test_recheck_uses_current_environment(self) -> None:
        document = env_check.check_env(self.workspace)
        self.assertEqual(document["status"], "ok")
        (self.workspace / "requirements.txt").write_text(
            "agenttransfer-s2-2-not-installed==0.0.1\n", encoding="utf-8"
        )
        fresh = env_check.recheck_env(self.workspace, document)
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh["status"], "missing")
        self.assertTrue(fresh["rechecked"])


@unittest.skipUnless(shutil.which("git"), "git is unavailable")
class ReviewGateEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-2-gate-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "worktree"
        self.repo.mkdir()
        git(self.repo, "init")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "user.name", "Env Test")
        (self.repo / "README.md").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "commit", "-m", "base")
        self.baseline = {
            "head": "",
            "test_hashes": {},
            "data_file": {"path": "missing.json", "sha256": "0" * 64},
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_missing_env_stops_workspace_check_before_tests(self) -> None:
        env_path = self.base / "env-check.json"
        env_path.write_text(
            json.dumps(
                {
                    "status": "missing",
                    "checked_at": "2026-12-10T10:00:00+08:00",
                    "missing": ["pytest：未安装"],
                    "repair_command": "pip install -r requirements.txt",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        record = review_gate.run_workspace(
            self.repo, Path("baseline.json"), self.baseline, str(env_path)
        )
        self.assertEqual(record["result"], "fail")
        self.assertEqual(record["tests"], "not_run")
        names = [row["name"] for row in record["checks"]]
        self.assertEqual(names, ["env:preflight"])
        self.assertEqual(record["checks"][0]["result"], "fail")
        self.assertIn("pip install -r requirements.txt", record["checks"][0]["detail"])
        self.assertIn("环境自检未通过", " ".join(record["notes"]))

    def test_attach_marker_makes_missing_env_check_fail_closed(self) -> None:
        (self.base / "attach-report.json").write_text("{}\n", encoding="utf-8")
        path, document = review_gate.resolve_env_check(self.repo)
        self.assertEqual(path, self.base / "env-check.json")
        self.assertIsNotNone(document)
        self.assertEqual(document["status"], "missing")
        self.assertIn("无法读取", document["missing"][0])

    def test_saved_declarations_are_rechecked_at_acceptance(self) -> None:
        env_path = self.base / "env-check.json"
        env_path.write_text(
            json.dumps(
                {
                    "status": "missing",
                    "checked_at": "2026-12-10T10:00:00+08:00",
                    "missing": ["pytest：未安装"],
                    "declarations": {
                        "handoff_id": "stale-check",
                        "current_task": {"verification": {"commands": []}},
                        "dependencies": {"status": "none", "entries": [], "notes": []},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _, document = review_gate.resolve_env_check(self.repo)
        self.assertEqual(document["status"], "ok")
        self.assertTrue(document["rechecked"])
        self.assertEqual(document["recorded_status"], "missing")


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir() and LEGACY_HANDOFF_DIR.is_dir(),
    "git or sample repository is unavailable",
)
class AttachEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        import passport as passport_cli

        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-2-attach-")
        self.base = Path(self.temp.name)
        passport_cli.detach_legacy(LEGACY_HANDOFF_DIR, self.base / "legacy.passport")
        self.handoff = json.loads(
            (LEGACY_HANDOFF_DIR / "handoff.json").read_text(encoding="utf-8")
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

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_attach_writes_env_check_and_report_block(self) -> None:
        import passport as passport_cli

        report = passport_cli.attach_trae_workspace(
            self.base / "legacy.passport",
            self.repo,
            self.base / "workspaces",
            open_workspace=False,
        )
        handoff_dir = Path(report["report_path"]).parent
        env_path = handoff_dir / "env-check.json"
        self.assertTrue(env_path.is_file())
        document = json.loads(env_path.read_text(encoding="utf-8"))
        self.assertEqual(document["schema_version"], env_check.ENV_CHECK_VERSION)
        self.assertIn("declarations", document)
        self.assertEqual(report["env"]["status"], document["status"])
        self.assertEqual(report["env_check_path"], str(env_path))
        self.assertEqual(
            document["status"],
            "ok" if env_check.version_satisfies(platform.python_version(), ">=3.11") else "missing",
        )
        on_disk = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(on_disk["env"]["status"], document["status"])
        self.assertIn("checked_at", on_disk["env"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
