"""Phase 11 runtime dependency inventory tests.

Covers the read-only repo-root scan, explicit unavailable/missing states,
checksum coverage and attach material copying. No dependency is installed,
resolved or replayed in these tests.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
import test_phase9_passport_s3 as s3fixture  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
_UNSET = object()


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class RuntimeDependencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = s3fixture.create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.requirements = self.repo / "requirements.txt"
        self.requirements.write_text("requests==2.32.0\n", encoding="utf-8")
        self.lock = self.repo / "package-lock.json"
        self.lock.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "requirements.txt").write_text(
            "installed package", encoding="utf-8"
        )
        (self.repo / ".venv").mkdir()
        (self.repo / ".venv" / "package-lock.json").write_text(
            "virtualenv", encoding="utf-8"
        )
        (self.repo / "nested").mkdir()
        (self.repo / "nested" / "pyproject.toml").write_text(
            "[project]\n", encoding="utf-8"
        )
        self.out = self.base / "deps.passport"

    def tearDown(self):
        self.temp.cleanup()

    def detach(self, out: Path, repo=_UNSET) -> dict:
        target_repo = str(self.repo) if repo is _UNSET else repo
        return passport_cli.detach_codex(
            s3fixture.THREAD_ID, out, repo=target_repo, codex_home=self.home
        )

    def test_codex_detach_records_root_manifests(self):
        report = self.detach(self.out)
        document = load(self.out / "runtime" / "dependencies.json")

        self.assertEqual(document["status"], "available")
        self.assertEqual(document["file_count"], 2)
        self.assertEqual(document["excluded"], [])
        self.assertFalse(document["installed"])
        self.assertFalse(document["resolved"])
        self.assertFalse(document["replayed"])
        rows = {row["path"]: row for row in document["files"]}
        self.assertEqual(set(rows), {"requirements.txt", "package-lock.json"})
        self.assertEqual(rows["requirements.txt"]["ecosystem"], "python")
        self.assertEqual(rows["requirements.txt"]["kind"], "manifest")
        self.assertEqual(rows["package-lock.json"]["ecosystem"], "node")
        self.assertEqual(rows["package-lock.json"]["kind"], "lockfile")
        for name, row in rows.items():
            stored = self.out / row["stored_path"]
            self.assertTrue(stored.is_file())
            self.assertEqual(stored.read_bytes(), (self.repo / name).read_bytes())
            self.assertEqual(
                row["sha256"], "sha256:" + pc.sha256_bytes(stored.read_bytes())
            )

        joined = "\n".join(row["path"] for row in document["files"])
        self.assertNotIn("node_modules", joined)
        self.assertNotIn(".venv", joined)
        self.assertNotIn("nested", joined)

        manifest = pc.read_json(self.out / "manifest.json")
        self.assertIn("runtime/dependencies.json", manifest["checksums"])
        self.assertIn(
            "runtime/dependencies/files/requirements.txt", manifest["checksums"]
        )
        self.assertIn(
            "runtime/dependencies/files/package-lock.json", manifest["checksums"]
        )
        pc.validate_passport(self.out)

        runtime = report["runtime"]["dependencies"]
        self.assertEqual(runtime["status"], "available")
        self.assertEqual(runtime["file_count"], 2)
        self.assertEqual(runtime["ecosystems"], ["node", "python"])
        self.assertFalse(runtime["installed"])
        self.assertFalse(runtime["resolved"])
        self.assertFalse(runtime["replayed"])

    def test_codex_detach_without_repo_is_unavailable(self):
        self.detach(self.out, repo=None)
        document = load(self.out / "runtime" / "dependencies.json")
        self.assertEqual(document["status"], "unavailable")
        self.assertEqual(document["reason"], "repo_not_provided")
        self.assertEqual(document["source"], "none")
        self.assertFalse(document["installed"])

        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["runtime"]["dependencies"]["status"], "unavailable")
        self.assertTrue(
            any("runtime_dependencies" in item for item in inspect["missing"])
        )
        self.assertIn("runtime_dependencies_unavailable", inspect["warnings"])

    def test_codex_detach_without_manifests_is_missing(self):
        alt_base = self.base / "alt"
        alt_base.mkdir()
        alt_home = s3fixture.create_codex_fixture(alt_base)
        empty = alt_base / "repo"
        passport_cli.detach_codex(
            s3fixture.THREAD_ID, self.out, repo=str(empty), codex_home=alt_home
        )
        document = load(self.out / "runtime" / "dependencies.json")
        self.assertEqual(document["status"], "missing")
        self.assertEqual(document["reason"], "no_dependency_manifest_found")
        self.assertEqual(document["file_count"], 0)
        self.assertEqual(document["files"], [])

        inspect = passport_cli.inspect_passport(self.out)
        self.assertIn("runtime_dependencies_missing", inspect["warnings"])
        self.assertTrue(
            any("runtime_dependencies: missing" in item for item in inspect["missing"])
        )

    def test_oversized_manifest_is_reported_as_partial(self):
        with mock.patch.object(passport_cli, "DEPENDENCY_MAX_FILE_BYTES", 4):
            self.detach(self.out)
        document = load(self.out / "runtime" / "dependencies.json")
        self.assertEqual(document["status"], "partial")
        self.assertEqual(document["reason"], "dependency_file_limits")
        self.assertEqual(document["file_count"], 0)
        self.assertEqual(
            {row["reason"] for row in document["excluded"]},
            {"file_too_large"},
        )
        self.assertFalse(
            (self.out / "runtime" / "dependencies" / "files" / "requirements.txt").exists()
        )
        self.assertIn(
            "runtime_dependencies_partial",
            passport_cli.inspect_passport(self.out)["warnings"],
        )

    def test_generic_attach_copies_dependency_materials(self):
        self.detach(self.out)
        out = self.base / "generic"
        report = passport_cli.attach_generic(self.out, out)

        self.assertIn("runtime/dependencies.json", report["files"])
        self.assertIn("runtime/dependencies/files/requirements.txt", report["files"])
        self.assertIn("runtime/dependencies/files/package-lock.json", report["files"])
        copied = out / "runtime" / "dependencies" / "files" / "requirements.txt"
        self.assertEqual(copied.read_bytes(), self.requirements.read_bytes())
        self.assertEqual(load(out / "runtime" / "dependencies.json")["status"], "available")

    def test_legacy_detach_dependencies_is_explicit(self):
        out = self.base / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_DIR, out)
        document = load(out / "runtime" / "dependencies.json")
        self.assertEqual(document["status"], "unavailable")
        self.assertEqual(document["reason"], "repo_not_provided")
        manifest = pc.read_json(out / "manifest.json")
        self.assertIn("runtime/dependencies.json", manifest["checksums"])

        inspect = passport_cli.inspect_passport(out)
        self.assertIn("runtime_dependencies_unavailable", inspect["warnings"])
        text = passport_cli.render_inspect(inspect)
        self.assertIn("运行时依赖", text)
        self.assertNotIn("依赖清单已捕获", text)


if __name__ == "__main__":
    unittest.main()
