"""Phase-9 enhancement S2 tests: overlay validation and project match.

The overlay is always an explicit handoff. Matching uses only fields present in
the Codex thread row and the handoff; missing fields are never guessed. These
tests also verify that a matched overlay is merged by S3.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture, run_cli  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
SAMPLE_ROOT_SHA = "aa99846c5dc4b25907805d4d58cdf94b4cf670f9"
OTHER_SHA = "f" * 40


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def add_git_identity(
    home: Path,
    sha: str,
    remote: str,
    branch: str = "master",
) -> None:
    con = sqlite3.connect(home / "state_5.sqlite")
    for column in ("git_sha", "git_origin_url", "git_branch"):
        con.execute(f"alter table threads add column {column} text")
    con.execute(
        "update threads set git_sha = ?, git_origin_url = ?, git_branch = ? where id = ?",
        (sha, remote, branch, THREAD_ID),
    )
    con.commit()
    con.close()


def write_overlay(
    base: Path,
    *,
    remote_normalized: str | None,
    root_commit_sha: str | None,
    project_key: str = "lab-booking",
    root_hint: str | None = None,
    source_path_hint: str | None = None,
) -> Path:
    handoff = load(LEGACY_DIR / "handoff.json")
    scene = handoff["git_scene"]
    scene["project_key"] = project_key
    repository = scene["repository"]
    repository["remote"] = None
    repository["remote_normalized"] = remote_normalized
    if root_commit_sha is None:
        repository.pop("root_commit_sha", None)
    else:
        repository["root_commit_sha"] = root_commit_sha
    repository["root_hint"] = root_hint or f"sample/{project_key}"
    project = handoff["source_and_scope"]["project"]
    project["project_key"] = project_key
    project["source_path_hint"] = source_path_hint or f"sample/{project_key}"
    target = base / "overlay" / "handoff.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target


class OverlayMatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_verified_overlay_merges_task_and_policy(self) -> None:
        add_git_identity(
            self.home,
            SAMPLE_ROOT_SHA,
            "https://github.com/example/lab-booking.git",
        )
        overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=SAMPLE_ROOT_SHA,
        )
        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            handoff=overlay,
        )

        manifest = load(self.out / "manifest.json")
        metadata = manifest["overlay"]
        self.assertEqual(metadata["source"], "handoff.json")
        self.assertEqual(metadata["handoff_id"], "lab-booking-handoff-v0-phase2")
        self.assertEqual(metadata["project_key"], "lab-booking")
        self.assertEqual(metadata["project_match"], "verified")
        self.assertEqual(metadata["project_source"], "overlay")
        self.assertEqual(
            metadata["merged"],
            ["task", "decisions", "evidence", "rules", "guard"],
        )
        self.assertTrue(metadata["guard"]["compiled"])
        self.assertGreater(metadata["guard"]["check_count"], 0)
        self.assertIsNone(metadata["guard"]["error"])

        self.assertEqual(report["overlay"], metadata)
        self.assertNotIn("overlay_not_merged", report["warnings"])
        self.assertNotIn("overlay_project_unknown", report["warnings"])
        self.assertEqual(report["overlay_match"]["status"], "verified")
        self.assertIn("remote_match", report["overlay_match"]["evidence"])
        self.assertIn("commit_match", report["overlay_match"]["evidence"])

        self.assertEqual(report["layers"]["memory"], "overlay")
        self.assertEqual(report["layers"]["policy"], "overlay")
        task_doc = pc.read_json(self.out / "memory" / "task.json")
        self.assertEqual(task_doc["status"], "available")
        self.assertEqual(task_doc["source"], "overlay_handoff")
        self.assertTrue((self.out / "project" / "handoff.json").is_file())

        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["overlay"], metadata)
        self.assertNotIn("overlay_not_merged", inspect["warnings"])
        self.assertEqual(inspect["layers"]["memory"], "overlay")
        self.assertEqual(inspect["layers"]["policy"], "overlay")

    def test_verified_by_cwd_when_only_the_path_matches(self) -> None:
        overlay = write_overlay(
            self.base,
            remote_normalized=None,
            root_commit_sha=None,
            project_key="repo",
        )
        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            handoff=overlay,
        )
        metadata = load(self.out / "manifest.json")["overlay"]
        self.assertEqual(metadata["project_match"], "verified_by_cwd")
        self.assertEqual(report["overlay_match"]["status"], "verified_by_cwd")
        self.assertIn("cwd_match", report["overlay_match"]["evidence"])

    def test_mismatched_overlay_fails_without_a_passport(self) -> None:
        add_git_identity(
            self.home,
            SAMPLE_ROOT_SHA,
            "https://github.com/example/lab-booking.git",
        )
        overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=OTHER_SHA,
        )
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex(
                THREAD_ID,
                self.out,
                repo=str(self.repo),
                codex_home=self.home,
                handoff=overlay,
            )
        self.assertEqual(caught.exception.code, "project_mismatch")
        self.assertFalse(self.out.exists())

    def test_remote_mismatch_fails(self) -> None:
        add_git_identity(
            self.home,
            SAMPLE_ROOT_SHA,
            "https://github.com/example/other-project.git",
        )
        overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=SAMPLE_ROOT_SHA,
        )
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex(
                THREAD_ID,
                self.out,
                repo=str(self.repo),
                codex_home=self.home,
                handoff=overlay,
            )
        self.assertEqual(caught.exception.code, "project_mismatch")

    def test_unknown_overlay_requires_explicit_flag(self) -> None:
        overlay = write_overlay(
            self.base,
            remote_normalized=None,
            root_commit_sha=None,
            project_key="other-project",
        )
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex(
                THREAD_ID,
                self.out,
                repo=str(self.repo),
                codex_home=self.home,
                handoff=overlay,
            )
        self.assertEqual(caught.exception.code, "project_unknown")
        self.assertFalse(self.out.exists())

        report = passport_cli.detach_codex(
            THREAD_ID,
            self.out,
            repo=str(self.repo),
            codex_home=self.home,
            handoff=overlay,
            allow_unknown_project=True,
        )
        metadata = load(self.out / "manifest.json")["overlay"]
        self.assertEqual(metadata["project_match"], "unknown")
        self.assertTrue(metadata["allow_unknown_project"])
        self.assertIn("overlay_project_unknown", report["warnings"])
        self.assertNotIn("overlay_not_merged", report["warnings"])

    def test_cli_accepts_overlay_flags(self) -> None:
        add_git_identity(
            self.home,
            SAMPLE_ROOT_SHA,
            "https://github.com/example/lab-booking.git",
        )
        overlay = write_overlay(
            self.base,
            remote_normalized="github.com/example/lab-booking",
            root_commit_sha=SAMPLE_ROOT_SHA,
        )
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "codex",
                "--session",
                THREAD_ID,
                "--repo",
                str(self.repo),
                "--codex-home",
                str(self.home),
                "--handoff",
                str(overlay),
                "--compile-guard",
                "--out",
                str(self.out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(payload["overlay"]["project_match"], "verified")
        self.assertIn("guard", payload["overlay"]["merged"])


class OverlayCliGuardTests(unittest.TestCase):
    def test_handoff_is_codex_only(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "legacy",
                "--bundle",
                str(LEGACY_DIR / "handoff.json"),
                "--handoff",
                str(LEGACY_DIR / "handoff.json"),
                "--out",
                str(base / "legacy.passport"),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn("passport_error", stdout)
        self.assertFalse((base / "legacy.passport").exists())


if __name__ == "__main__":
    unittest.main()
