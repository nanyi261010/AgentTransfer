"""Phase-9 S4 tests: runtime Git, env names only, explicit unavailable facts.

Legacy tests use the real sample handoff directory and bundle. The Codex test
reuses the synthetic S3 SQLite fixture; no real source content is copied here.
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
LEGACY_BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
SAMPLE_REPO = ROOT / "sample" / "lab-booking"

SECRET_NAME = "AGENTPASSPORT_S4_SECRET"
SECRET_VALUE = "s4-secret-value-3f9c1d7a"
BANNED_CLAIMS = ("完整转移", "原生 Session 已水合", "会话拓扑完整", "已水合")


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


class LegacyRuntimeGitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "legacy-runtime.passport"
        self.handoff = load(LEGACY_HANDOFF)
        self.report = passport_cli.detach_legacy(LEGACY_DIR, self.out)
        self.runtime_git = self.out / "runtime" / "git"

    def tearDown(self):
        self.temp.cleanup()

    def test_git_materials_match_legacy_directory(self):
        scene = self.handoff["git_scene"]
        baseline = load(self.runtime_git / "baseline.json")

        self.assertEqual(baseline["status"], "available")
        self.assertEqual(baseline["source"], "legacy_directory")
        self.assertEqual(
            baseline["baseline_commit"]["sha"], scene["baseline_commit"]["sha"]
        )
        self.assertEqual(
            baseline["snapshot_fingerprint"], scene["snapshot"]["fingerprint"]
        )
        self.assertEqual(baseline["restore_protocol"]["replayed"], False)
        self.assertEqual(baseline["layers"]["staged"]["status"], "available")
        self.assertEqual(baseline["layers"]["unstaged"]["status"], "available")
        self.assertEqual(baseline["layers"]["untracked"]["status"], "available")

        self.assertEqual(
            (self.runtime_git / "staged.patch").read_bytes(),
            (LEGACY_DIR / "patches" / "staged.patch").read_bytes(),
        )
        self.assertEqual(
            (self.runtime_git / "unstaged.patch").read_bytes(),
            (LEGACY_DIR / "patches" / "unstaged.patch").read_bytes(),
        )
        for row in selected_untracked(self.handoff):
            stored = self.runtime_git / "untracked" / row["path"]
            self.assertTrue(stored.is_file())
            self.assertEqual(
                stored.read_bytes(), (LEGACY_DIR / row["content_ref"]).read_bytes()
            )
            self.assertEqual(pc.tagged_sha256(stored), "sha256:" + row["sha256"])
        self.assertFalse(
            (self.runtime_git / "untracked" / "scratch" / "试用记录.md").exists()
        )

    def test_runtime_files_are_checksummed(self):
        manifest = pc.read_json(self.out / "manifest.json")
        checksums = manifest["checksums"]
        for relative in passport_cli.RUNTIME_PATHS:
            self.assertIn(relative, checksums)
            self.assertEqual(
                checksums[relative], pc.tagged_sha256(self.out / relative)
            )
        for row in selected_untracked(self.handoff):
            relative = f"runtime/git/untracked/{row['path']}"
            self.assertIn(relative, checksums)
        self.assertEqual(manifest["fidelity"]["runtime_git"], "full")
        self.assertEqual(manifest["fidelity"]["runtime_env"], "names_only")
        pc.validate_passport(self.out)

    @unittest.skipUnless(
        shutil.which("git") and SAMPLE_REPO.is_dir(),
        "git or sample repository is unavailable",
    )
    def test_runtime_git_applies_like_existing_apply(self):
        scene = self.handoff["git_scene"]
        repo = self.base / "apply-repo"
        shutil.copytree(SAMPLE_REPO, repo)
        subprocess.run(
            ["git", "-C", str(repo), "config", "core.autocrlf", "false"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "reset",
                "--hard",
                scene["baseline_commit"]["sha"],
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repo), "clean", "-fdx"],
            check=True,
            capture_output=True,
        )

        selected = [
            {
                "path": row["path"],
                "data": (self.runtime_git / "untracked" / row["path"]).read_bytes(),
            }
            for row in selected_untracked(self.handoff)
        ]
        bundle = {
            "staged_patch": (self.runtime_git / "staged.patch").read_bytes(),
            "unstaged_patch": (self.runtime_git / "unstaged.patch").read_bytes(),
            "selected_files": selected,
        }
        steps = agenttransfer.apply_worktree_layers(
            repo, repo, bundle, self.handoff, self.base / "apply-inputs"
        )
        self.assertEqual(
            [step["layer"] for step in steps], ["staged", "unstaged", "untracked"]
        )
        staged_now, _ = at_common.patch_metadata(repo, cached=True)
        unstaged_now, _ = at_common.patch_metadata(repo, cached=False)
        self.assertEqual(staged_now, bundle["staged_patch"])
        self.assertEqual(unstaged_now, bundle["unstaged_patch"])
        for item in selected:
            self.assertEqual((repo / item["path"]).read_bytes(), item["data"])

    def test_bare_handoff_git_is_unavailable(self):
        out = self.base / "bare.passport"
        passport_cli.detach_legacy(LEGACY_HANDOFF, out)
        baseline = load(out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["status"], "unavailable")
        self.assertEqual(baseline["reason"], "material_missing_in_source")
        self.assertEqual(baseline["layers"]["staged"]["status"], "unavailable")
        self.assertFalse((out / "runtime" / "git" / "staged.patch").exists())
        inspect = passport_cli.inspect_passport(out)
        self.assertEqual(inspect["runtime"]["git"]["status"], "unavailable")
        self.assertTrue(any("runtime/git" in item for item in inspect["missing"]))
        self.assertIn("runtime_git_materials_unavailable", inspect["warnings"])

    @unittest.skipUnless(LEGACY_BUNDLE.is_file(), "legacy bundle fixture is not built")
    def test_bundle_runtime_matches_bundle_bytes(self):
        out = self.base / "bundle.passport"
        passport_cli.detach_legacy(LEGACY_BUNDLE, out)
        bundle = agenttransfer.read_bundle(LEGACY_BUNDLE)
        runtime_git = out / "runtime" / "git"
        baseline = load(runtime_git / "baseline.json")
        self.assertEqual(baseline["status"], "available")
        self.assertEqual(baseline["source"], "legacy_bundle")
        self.assertEqual(
            (runtime_git / "staged.patch").read_bytes(), bundle["staged_patch"]
        )
        self.assertEqual(
            (runtime_git / "unstaged.patch").read_bytes(), bundle["unstaged_patch"]
        )
        for item in bundle["selected_files"]:
            self.assertEqual(
                (runtime_git / "untracked" / item["path"]).read_bytes(), item["data"]
            )


class CodexRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = s3fixture.create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex-runtime.passport"
        self.report = passport_cli.detach_codex(
            s3fixture.THREAD_ID, self.out, repo=str(self.repo), codex_home=self.home
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_codex_git_is_unavailable_with_reason(self):
        baseline = load(self.out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["status"], "unavailable")
        self.assertEqual(baseline["reason"], "source_has_no_git_scene")
        self.assertEqual(
            baseline["layers"]["staged"]["status"], "unavailable"
        )
        self.assertEqual(baseline["restore_protocol"]["replayed"], False)
        self.assertEqual(baseline["restore_protocol"]["steps"], [])
        manifest = pc.read_json(self.out / "manifest.json")
        self.assertEqual(manifest["fidelity"]["runtime_git"], "missing")
        self.assertEqual(manifest["fidelity"]["runtime_env"], "names_only")

    def test_codex_runtime_has_env_and_unavailable_facts(self):
        env = load(self.out / "runtime" / "env.json")
        self.assertEqual(env["status"], "names_only")
        self.assertFalse(env["values_stored"])
        for name in ("processes", "open_files", "terminal"):
            document = load(self.out / "runtime" / f"{name}.json")
            self.assertEqual(document["status"], "unavailable")
            self.assertTrue(document["reason"])
            self.assertTrue(document["detail"])
            self.assertEqual(document["items"], [])
        terminal = load(self.out / "runtime" / "terminal.json")
        self.assertFalse(terminal["commands_executed"])
        self.assertFalse(terminal["commands_replayed"])

        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["runtime"]["git"]["status"], "unavailable")
        self.assertEqual(inspect["runtime"]["env"]["status"], "names_only")
        self.assertEqual(inspect["runtime"]["processes"]["status"], "unavailable")


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_env_json_contains_names_not_values(self):
        out = self.base / "env.passport"
        environ = {"PATH": "C:/fake-path", SECRET_NAME: SECRET_VALUE}
        passport_cli.detach_legacy(LEGACY_DIR, out, environ=environ)
        env_path = out / "runtime" / "env.json"
        raw = env_path.read_bytes()
        document = json.loads(raw.decode("utf-8"))

        self.assertFalse(document["values_stored"])
        self.assertEqual(document["status"], "names_only")
        self.assertIn(SECRET_NAME, document["names"])
        self.assertIn("PATH", document["names"])
        variables = {item["name"]: item["set"] for item in document["variables"]}
        self.assertTrue(variables[SECRET_NAME])
        self.assertTrue(variables["PATH"])
        self.assertFalse(variables["CONDA_PREFIX"])
        self.assertTrue(document["unavailable"])
        self.assertNotIn(SECRET_VALUE.encode("utf-8"), raw)
        self.assertNotIn(b"C:/fake-path", raw)
        for path in (out / "runtime").rglob("*"):
            if path.is_file() and path != env_path:
                self.assertNotIn(SECRET_VALUE.encode("utf-8"), path.read_bytes())

    def test_capture_environment_never_reads_values(self):
        class KeysOnly:
            def keys(self):
                return ["PATH", SECRET_NAME]

            def __getitem__(self, key):
                raise AssertionError("environment values must not be read")

            def values(self):
                raise AssertionError("environment values must not be read")

            def items(self):
                raise AssertionError("environment values must not be read")

            def __iter__(self):
                return iter(self.keys())

        document = passport_cli.capture_environment(KeysOnly())
        self.assertFalse(document["values_stored"])
        self.assertIn(SECRET_NAME, document["names"])
        self.assertNotIn(SECRET_VALUE, json.dumps(document, ensure_ascii=False))


class UnavailableRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "runtime.passport"
        self.report = passport_cli.detach_legacy(LEGACY_DIR, self.out)

    def tearDown(self):
        self.temp.cleanup()

    def test_missing_runtime_documents_are_explicit(self):
        for name in ("processes", "open_files", "terminal"):
            document = load(self.out / "runtime" / f"{name}.json")
            self.assertNotEqual(document, {})
            self.assertEqual(document["status"], "unavailable")
            self.assertTrue(document["reason"])
            self.assertTrue(document["detail"])
            self.assertIsInstance(document["items"], list)
            self.assertTrue(document["limitations"])
        terminal = load(self.out / "runtime" / "terminal.json")
        self.assertFalse(terminal["commands_executed"])
        self.assertFalse(terminal["commands_replayed"])

    def test_inspect_shows_runtime_fidelity(self):
        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["fidelity"]["runtime_git"], "full")
        self.assertEqual(inspect["fidelity"]["runtime_env"], "names_only")
        self.assertEqual(inspect["runtime"]["git"]["status"], "available")
        self.assertEqual(
            inspect["runtime"]["git"]["baseline_commit"],
            load(LEGACY_HANDOFF)["git_scene"]["baseline_commit"]["sha"],
        )
        self.assertEqual(inspect["runtime"]["env"]["status"], "names_only")
        self.assertFalse(inspect["runtime"]["env"]["values_stored"])
        self.assertEqual(inspect["runtime"]["processes"]["status"], "unavailable")
        self.assertEqual(inspect["runtime"]["open_files"]["status"], "unavailable")
        self.assertEqual(inspect["runtime"]["terminal"]["status"], "unavailable")
        joined = "\n".join(inspect["missing"])
        for field in ("runtime_env", "runtime_processes", "runtime_open_files", "runtime_terminal"):
            self.assertIn(field, joined)
        self.assertNotIn("runtime_git:", joined)
        self.assertIn("runtime_env_names_only", inspect["warnings"])
        self.assertNotIn("runtime_git_materials_unavailable", inspect["warnings"])

        text = passport_cli.render_inspect(inspect)
        self.assertIn("运行时 Git", text)
        self.assertIn("运行时环境", text)
        self.assertIn("未重放", text)

    def test_detach_report_has_runtime_summary(self):
        self.assertEqual(self.report["runtime"]["git"]["status"], "available")
        self.assertEqual(self.report["runtime"]["env"]["status"], "names_only")
        self.assertFalse(self.report["runtime"]["env"]["values_stored"])
        self.assertEqual(self.report["runtime"]["terminal"]["status"], "unavailable")
        self.assertFalse(self.report["runtime"]["terminal"]["commands_executed"])

    def test_no_subprocess_during_detach_or_inspect(self):
        out = self.base / "no-subprocess.passport"
        with mock.patch("subprocess.run", side_effect=AssertionError("no subprocess")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no subprocess")), \
                mock.patch("os.system", side_effect=AssertionError("no shell")):
            passport_cli.detach_legacy(LEGACY_DIR, out)
            passport_cli.inspect_passport(out)

    def test_runtime_text_has_no_overclaim(self):
        texts = [
            json.dumps(self.report, ensure_ascii=False),
            json.dumps(passport_cli.inspect_passport(self.out), ensure_ascii=False),
            (self.out / "runtime" / "env.json").read_text(encoding="utf-8"),
            (self.out / "runtime" / "processes.json").read_text(encoding="utf-8"),
            (self.out / "runtime" / "open_files.json").read_text(encoding="utf-8"),
            (self.out / "runtime" / "terminal.json").read_text(encoding="utf-8"),
            (self.out / "runtime" / "git" / "baseline.json").read_text(encoding="utf-8"),
        ]
        for text in texts:
            for phrase in BANNED_CLAIMS:
                self.assertNotIn(phrase, text)


class RuntimeCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_cli_detach_and_inspect_show_runtime(self):
        out = self.base / "cli.passport"
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "legacy",
                "--bundle",
                str(LEGACY_DIR),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertEqual(report["runtime"]["git"]["status"], "available")
        self.assertFalse(report["runtime"]["env"]["values_stored"])

        code, stdout = run_cli(["inspect", "--passport", str(out), "--json"])
        self.assertEqual(code, 0)
        inspect = json.loads(stdout)
        self.assertEqual(inspect["fidelity"]["runtime_git"], "full")
        self.assertEqual(inspect["fidelity"]["runtime_env"], "names_only")
        self.assertEqual(inspect["runtime"]["git"]["status"], "available")
        self.assertEqual(inspect["runtime"]["terminal"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main(verbosity=2)
