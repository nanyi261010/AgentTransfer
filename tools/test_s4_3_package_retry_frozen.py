"""S4-3: required bundle entries, frozen_tests safety, and apply retry.

Run: python -m unittest tools.test_s4_3_package_retry_frozen -v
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

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import guard as guard_tool  # noqa: E402
from at_common import build_snapshot, sha256_bytes, tagged_digest  # noqa: E402

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF_ID = "lab-booking-handoff-v0-phase2"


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


def load_entries(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as zf:
        return {info.filename: zf.read(info.filename) for info in zf.infolist()}


class S43PackageRetryFrozenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BUNDLE.exists():
            raise unittest.SkipTest("dist/lab-booking.agenttransfer 不存在，先运行导出")
        cls.base_tmp = Path(tempfile.mkdtemp(prefix="at-s43-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def tmp(self, name: str) -> Path:
        path = self.base_tmp / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        return path

    # ---- bundle required entries -----------------------------------------

    def _bundle_without(self, drop: tuple[str, ...], name: str) -> Path:
        entries = load_entries(BUNDLE)
        manifest = json.loads(entries["manifest.json"])
        manifest["files"] = [row for row in manifest["files"] if row["path"] not in drop]
        manifest["file_count"] = len(manifest["files"])
        manifest["digest"] = tagged_digest(manifest["files"])
        entries["manifest.json"] = (
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        for item in drop:
            entries.pop(item, None)
        out = self.tmp(name)
        agenttransfer.write_bundle_zip(out, entries)
        return out

    def test_01_missing_schema_entries_are_rejected_at_open(self):
        drop = ("schema/handoff.v0.schema.json", "schema/bundle.v0.schema.json")
        bad = self._bundle_without(drop, "missing-schema.agenttransfer")
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        message = str(ctx.exception)
        self.assertIn("缺少必需条目", message)
        for item in drop:
            self.assertIn(item, message)

        code, out = run_cli(["inspect", str(bad)])
        self.assertEqual(code, 2, out)
        self.assertIn("缺少必需条目", out)
        self.assertIn("schema/handoff.v0.schema.json", out)

    def test_02_missing_patch_entries_are_rejected_at_open(self):
        drop = ("patches/staged.patch", "patches/unstaged.patch")
        bad = self._bundle_without(drop, "missing-patches.agenttransfer")
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        for item in drop:
            self.assertIn(item, str(ctx.exception))

    # ---- frozen_tests safety ---------------------------------------------

    def test_03_schema_rejects_absolute_or_parent_frozen_tests(self):
        handoff = agenttransfer.read_bundle(BUNDLE)["handoff"]
        for bad in ("C:/abs/test.py", "../escape.py", "tests\\test.py", "/abs.py"):
            document = json.loads(json.dumps(handoff))
            document["current_task"]["frozen_tests"] = [bad]
            with self.assertRaises(agenttransfer.BundleError, msg=bad):
                agenttransfer.validate_handoff_doc(document)

        document = json.loads(json.dumps(handoff))
        document["current_task"]["frozen_tests"] = ["tests/test_booking_limits.py"]
        agenttransfer.validate_handoff_doc(document)

    def test_04_frozen_hashes_skip_invalid_and_record_unreadable(self):
        workspace = self.tmp("frozen-workspace")
        (workspace / "tests").mkdir(parents=True)
        (workspace / "tests" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        (workspace / "tests" / "dir").mkdir()
        handoff = {
            "current_task": {
                "frozen_tests": [
                    "tests/ok.py",
                    "../escape.py",
                    "C:/abs.py",
                    "tests/dir",
                    "tests/missing.py",
                ]
            }
        }
        hashes, skipped = agenttransfer._frozen_hashes(workspace, handoff)
        self.assertEqual(list(hashes), ["tests/ok.py"])
        reasons = {(row["path"], row["reason"]) for row in skipped}
        self.assertIn(("../escape.py", "skipped_invalid"), reasons)
        self.assertIn(("C:/abs.py", "skipped_invalid"), reasons)
        self.assertIn(("tests/dir", "unreadable"), reasons)
        self.assertIn(("tests/missing.py", "unreadable"), reasons)

    def test_05_guard_skips_invalid_frozen_tests_and_records_them(self):
        handoff = json.loads(json.dumps(agenttransfer.read_bundle(BUNDLE)["handoff"]))
        handoff["current_task"]["frozen_tests"] = [
            "tests/test_booking_limits.py",
            "../escape.py",
        ]
        diagnostics: dict = {}
        document = guard_tool.compile_guard(handoff, "0" * 64, diagnostics=diagnostics)
        paths = [row["path"] for row in document["scope"]["protected_paths"]]
        self.assertIn("tests/test_booking_limits.py", paths)
        self.assertNotIn("../escape.py", paths)
        skipped = diagnostics["skipped_frozen_tests"]
        self.assertEqual(skipped[0]["value"], "../escape.py")
        self.assertEqual(skipped[0]["reason"], "invalid_relative_path")

    # ---- apply failure + retry -------------------------------------------

    def test_06_failed_apply_writes_report_and_retry_succeeds(self):
        repo = clone_dirty(self.tmp("b-retry"))
        bad = self.tmp("bad-stage.agenttransfer")
        self._tamper_staged_patch(bad)
        ws = self.tmp("ws-retry")
        code, out = run_cli(["apply", str(bad), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 4, out)
        handoff_dir = ws / HANDOFF_ID
        report = json.loads((handoff_dir / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["result"], "failed")
        self.assertTrue(report["cleanup"]["removed"], report["cleanup"])
        self.assertFalse((handoff_dir / "worktree").exists())

        code, out = run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 3, out)
        self.assertIn("--retry", out)

        code, out = run_cli(
            ["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws), "--retry"]
        )
        self.assertEqual(code, 0, out)
        report = json.loads((handoff_dir / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["result"], "success")
        archived = Path(report["retried_from"])
        self.assertTrue(archived.is_dir(), archived)
        old = json.loads((archived / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(old["result"], "failed")

    def test_07_retry_refuses_success_report(self):
        repo = clone_dirty(self.tmp("b-retry-success"))
        ws = self.tmp("ws-retry-success")
        self.assertEqual(
            run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])[0],
            0,
        )
        code, out = run_cli(
            ["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws), "--retry"]
        )
        self.assertEqual(code, 3, out)
        self.assertIn("只处理失败目录", out)

    def test_08_retry_refuses_restored_reports(self):
        repo = clone_dirty(self.tmp("b-retry-restored"))
        ws = self.tmp("ws-retry-restored")
        handoff_dir = ws / HANDOFF_ID
        handoff_dir.mkdir(parents=True)
        (handoff_dir / "receive-report.json").write_text(
            json.dumps({"result": "failed", "restored": True}, ensure_ascii=False),
            encoding="utf-8",
        )
        code, out = run_cli(
            ["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws), "--retry"]
        )
        self.assertEqual(code, 3, out)
        self.assertIn("不要 retry", out)

    def _tamper_staged_patch(self, out: Path) -> None:
        entries = load_entries(BUNDLE)
        handoff = json.loads(entries["handoff.json"])
        manifest = json.loads(entries["manifest.json"])
        bad_patch = (
            b"diff --git a/app/booking.py b/app/booking.py\n"
            b"--- a/app/booking.py\n"
            b"+++ b/app/booking.py\n"
            b"@@ -1,1 +1,1 @@\n"
            b"-THIS CONTEXT DOES NOT EXIST\n"
            b"+THIS CONTEXT STILL DOES NOT EXIST\n"
        )
        entries["patches/staged.patch"] = bad_patch
        handoff["git_scene"]["staged"]["patch_sha256"] = sha256_bytes(bad_patch)
        selected = []
        for row in handoff["git_scene"]["untracked"]["files"]:
            if row.get("selected"):
                selected.append(
                    {"path": row["path"], "data": entries["selected-files/" + row["path"]]}
                )
        snapshot = build_snapshot(
            handoff,
            bad_patch,
            entries["patches/unstaged.patch"],
            selected,
            handoff["git_scene"]["repository"]["root_commit_sha"],
        )
        handoff["git_scene"]["snapshot"]["fingerprint"] = snapshot["fingerprint"]
        manifest["snapshot_fingerprint"] = snapshot["fingerprint"]
        handoff_bytes = (json.dumps(handoff, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        entries["handoff.json"] = handoff_bytes
        manifest["handoff_sha256"] = sha256_bytes(handoff_bytes)
        for item in manifest["files"]:
            if item["path"] in entries:
                item["bytes"] = len(entries[item["path"]])
                item["sha256"] = sha256_bytes(entries[item["path"]])
        manifest["digest"] = tagged_digest(manifest["files"])
        entries["manifest.json"] = (
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        ).encode("utf-8")
        agenttransfer.write_bundle_zip(out, entries)


if __name__ == "__main__":
    unittest.main(verbosity=2)
