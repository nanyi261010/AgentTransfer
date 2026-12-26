"""Phase-2 edge tests: bundle security, identity gates, isolation and cleanup.

Run: python tools/test_phase2_edges.py -v
Requires dist/lab-booking.agenttransfer and sample/lab-booking.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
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
from at_common import (  # noqa: E402
    build_snapshot,
    canonical_json,
    sha256_bytes,
    tagged_digest,
)

A_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
PREVIEW = ROOT / "sample" / "lab-booking-handoff" / "preview.json"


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


class Phase2EdgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BUNDLE.exists():
            raise unittest.SkipTest("dist/lab-booking.agenttransfer 不存在，先运行导出")
        cls.base_tmp = Path(tempfile.mkdtemp(prefix="at-edge-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base_tmp, ignore_errors=True)

    def tmp(self, name: str) -> Path:
        path = self.base_tmp / name
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        return path

    # ---- bundle integrity -------------------------------------------------

    def test_01_bundle_is_readonly_and_valid(self):
        before = BUNDLE.stat().st_mtime_ns
        bundle = agenttransfer.read_bundle(BUNDLE)
        self.assertEqual(bundle["handoff"]["handoff_id"], "lab-booking-handoff-v0-phase2")
        self.assertEqual(bundle["manifest"]["snapshot_fingerprint"], bundle["snapshot"]["fingerprint"])
        self.assertEqual(BUNDLE.stat().st_mtime_ns, before)

    def test_02_corrupted_byte_is_rejected(self):
        bad = self.tmp("corrupt.agenttransfer")
        data = bytearray(BUNDLE.read_bytes())
        data[len(data) // 2] ^= 0xFF
        bad.write_bytes(bytes(data))
        with self.assertRaises(agenttransfer.BundleError):
            agenttransfer.read_bundle(bad)

    def test_03_zip_traversal_is_rejected(self):
        bad = self.tmp("traversal.agenttransfer")
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("../escape.txt", b"x")
            zf.writestr("manifest.json", b"{}")
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        self.assertIn("路径不安全", str(ctx.exception))

    def test_04_symlink_entry_is_rejected(self):
        bad = self.tmp("symlink.agenttransfer")
        with zipfile.ZipFile(bad, "w") as zf:
            info = zipfile.ZipInfo("selected-files/link")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, b"../outside")
            zf.writestr("manifest.json", b"{}")
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        self.assertIn("符号链接", str(ctx.exception))

    def test_05_duplicate_entry_is_rejected(self):
        bad = self.tmp("duplicate.agenttransfer")
        with zipfile.ZipFile(bad, "w") as zf:
            zf.writestr("handoff.json", b"{}")
            zf.writestr("handoff.json", b"{}")
            zf.writestr("manifest.json", b"{}")
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        self.assertIn("重复条目", str(ctx.exception))

    def test_06_manifest_hash_mismatch_is_rejected(self):
        bad = self.tmp("hash-mismatch.agenttransfer")
        with zipfile.ZipFile(BUNDLE) as src, zipfile.ZipFile(bad, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename.startswith("selected-files/"):
                    data = data + b"tampered"
                dst.writestr(info, data)
        with self.assertRaises(agenttransfer.BundleError) as ctx:
            agenttransfer.read_bundle(bad)
        self.assertTrue(
            "哈希" in str(ctx.exception) or "大小" in str(ctx.exception),
            str(ctx.exception),
        )

    # ---- identity gates ---------------------------------------------------

    def test_07_wrong_repository_is_refused(self):
        wrong = self.tmp("wrong-repo")
        wrong.mkdir(parents=True)
        git(wrong, "init", "-b", "master")
        (wrong / "README.md").write_text("wrong\n", encoding="utf-8")
        git(wrong, "add", "README.md")
        git(wrong, "-c", "user.name=X", "-c", "user.email=x@example.invalid", "commit", "-m", "wrong")
        code, out = run_cli(
            ["apply", str(BUNDLE), "--repo", str(wrong), "--workspace-root", str(self.tmp("ws-wrong"))]
        )
        self.assertEqual(code, 3, out)
        self.assertIn("仓库身份不匹配", out)

    def test_08_missing_baseline_is_blocked(self):
        repo = self.tmp("baseline-missing")
        self._repo_with_root_only(repo)
        baseline = git(A_REPO, "rev-parse", "HEAD").strip()
        self.assertNotEqual(subprocess.run(["git", "-C", str(repo), "cat-file", "-e", baseline + "^{commit}"]).returncode, 0)
        code, out = run_cli(
            ["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(self.tmp("ws-missing"))]
        )
        self.assertEqual(code, 3, out)
        self.assertIn("缺少源基线提交", out)

    def _repo_with_root_only(self, repo: Path) -> None:
        root = git(A_REPO, "rev-list", "--max-parents=0", "HEAD").strip()
        pack = subprocess.run(
            ["git", "-C", str(A_REPO), "pack-objects", "--stdout", "--revs"],
            input=(root + "\n").encode(),
            capture_output=True,
            check=True,
        ).stdout
        subprocess.run(["git", "init", "-b", "master", str(repo)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(repo), "index-pack", "--stdin"],
            input=pack,
            capture_output=True,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", "refs/heads/master", root],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "checkout", "-f", "master"],
            check=True,
            capture_output=True,
        )
        self.assertEqual(git(repo, "rev-parse", "HEAD").strip(), root)

    # ---- isolation, reuse, raw bytes -------------------------------------

    def test_09_worktree_restore_is_layer_verified_and_protects_b(self):
        repo = clone_dirty(self.tmp("b-worktree"))
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")
        ws = self.tmp("ws-worktree")
        code, out = run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 0, out)
        worktree = ws / "lab-booking-handoff-v0-phase2" / "worktree"
        self.assertTrue(worktree.exists())
        status = git(worktree, "status", "--porcelain=v1", "--untracked-files=all")
        self.assertIn("M  app/booking.py", status.replace("\r\n", "\n"))
        self.assertIn("MM README.md", status.replace("\r\n", "\n"))
        self.assertNotIn("scratch", status)
        self.assertEqual(
            (worktree / "docs" / "预约界面示意.png").read_bytes(),
            (A_REPO / "docs" / "预约界面示意.png").read_bytes(),
        )
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        report = json.loads((ws / "lab-booking-handoff-v0-phase2" / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["result"], "success")
        self.assertEqual(report["scene"]["decision"], "worktree")
        self.assertTrue(report["scene"]["b_original_unchanged"])
        self.assertEqual([s["layer"] for s in report["worktree"]["steps"]], ["staged", "unstaged", "untracked"])
        self.assertTrue(all(s["result"] == "pass" for s in report["worktree"]["steps"]))
        self.assertFalse(Path(report["materials"]["path"]).is_relative_to(repo))

    def test_10_reapply_reuses_worktree(self):
        repo = clone_dirty(self.tmp("b-reuse"))
        ws = self.tmp("ws-reuse")
        self.assertEqual(run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])[0], 0)
        code, out = run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 0, out)
        report = json.loads((ws / "lab-booking-handoff-v0-phase2" / "receive-report.json").read_text(encoding="utf-8"))
        self.assertTrue(report["worktree"]["reused"])
        self.assertEqual(report["worktree"]["steps"][0]["layer"], "reuse")

    def test_11_exact_scene_uses_existing_directory(self):
        repo = self.tmp("b-exact")
        shutil.copytree(A_REPO, repo)
        shutil.rmtree(repo / "scratch", ignore_errors=True)
        before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")
        ws = self.tmp("ws-exact")
        code, out = run_cli(["apply", str(BUNDLE), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 0, out)
        report = json.loads((ws / "lab-booking-handoff-v0-phase2" / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["scene"]["decision"], "existing")
        self.assertFalse((ws / "lab-booking-handoff-v0-phase2" / "worktree").exists())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), before)

    # ---- drift and failure cleanup ---------------------------------------

    def test_12_preview_drift_refuses_export(self):
        repo = self.tmp("a-drift")
        shutil.copytree(A_REPO, repo)
        preview = self.tmp("drift-preview.json")
        shutil.copyfile(PREVIEW, preview)
        target = self.tmp("drift-out.agenttransfer")
        selected = repo / "tests" / "test_booking_conflict.py"
        original = selected.read_bytes()
        selected.write_bytes(original + b"\n# drift\n")
        try:
            code, out = run_cli(
                [
                    "export", "--repo", str(repo), "--handoff", str(HANDOFF),
                    "--preview", str(preview), "--confirm",
                    json.loads(preview.read_text(encoding="utf-8"))["snapshot"]["fingerprint"],
                    "--target", str(target),
                ]
            )
        finally:
            selected.write_bytes(original)
        self.assertEqual(code, 2, out)
        self.assertIn("旧预览已失效", out)
        self.assertFalse(target.exists())

    def test_13_failed_restore_cleans_worktree_and_protects_b(self):
        repo = clone_dirty(self.tmp("b-fail"))
        status_before = git(repo, "status", "--porcelain=v1", "--untracked-files=all")
        bad_bundle = self.tmp("bad-stage.agenttransfer")
        self._tamper_staged_patch(bad_bundle)
        agenttransfer.read_bundle(bad_bundle)  # internally consistent, but patch cannot apply
        ws = self.tmp("ws-fail")
        code, out = run_cli(["apply", str(bad_bundle), "--repo", str(repo), "--workspace-root", str(ws)])
        self.assertEqual(code, 4, out)
        self.assertIn("已清理残留工作区", out)
        self.assertFalse((ws / "lab-booking-handoff-v0-phase2" / "worktree").exists())
        self.assertEqual(git(repo, "status", "--porcelain=v1", "--untracked-files=all"), status_before)
        report = json.loads((ws / "lab-booking-handoff-v0-phase2" / "receive-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["result"], "failed")
        self.assertTrue(report["scene"]["b_original_unchanged"])

    def _tamper_staged_patch(self, out: Path) -> None:
        with zipfile.ZipFile(BUNDLE) as zf:
            entries = {info.filename: zf.read(info.filename) for info in zf.infolist()}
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
        entries["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        agenttransfer.write_bundle_zip(out, entries)


if __name__ == "__main__":
    unittest.main(verbosity=2)
