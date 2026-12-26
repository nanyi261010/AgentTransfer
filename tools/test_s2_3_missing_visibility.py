"""S2-3: receiver-facing missing-layer list.

Run: python tools/test_s2_3_missing_visibility.py -v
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
import missing_view  # noqa: E402
import passport as passport_cli  # noqa: E402

SAMPLE_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
SAMPLE_REPO = ROOT / "sample" / "lab-booking"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
HANDOFF_DIR = "lab-booking-handoff-v0-phase2"


def layer_names(items: list[dict]) -> list[str]:
    return [item["layer"] for item in items]


class MissingViewUnitTests(unittest.TestCase):
    def test_sample_handoff_shows_partial_and_unverified_layers(self) -> None:
        handoff = json.loads(SAMPLE_HANDOFF.read_text(encoding="utf-8"))
        items = missing_view.from_handoff(handoff)
        names = layer_names(items)
        self.assertIn("conversation", names)
        self.assertIn("native_session", names)
        self.assertIn("dependencies", names)
        self.assertIn("runtime_live", names)
        conversation = next(item for item in items if item["layer"] == "conversation")
        self.assertEqual(conversation["status"], "partial")
        self.assertIn("摘录", conversation["detail"])
        self.assertTrue(conversation["impact"])
        dependencies = next(item for item in items if item["layer"] == "dependencies")
        self.assertEqual(dependencies["status"], "unverified")
        for item in items:
            self.assertTrue(item["label"])
            self.assertTrue(item["detail"])
            self.assertTrue(item["impact"])

    def test_complete_auto_read_sessions_are_not_listed_as_partial(self) -> None:
        handoff = {
            "source_and_scope": {
                "sources": [
                    {
                        "tool": "Codex",
                        "access": {"method": "auto_read"},
                        "sessions": [
                            {
                                "selection": {"selected": True},
                                "completeness": {"truncated": False, "missing": []},
                            }
                        ],
                    }
                ]
            },
            "dependencies": {"entries": []},
        }
        items = missing_view.from_handoff(handoff)
        names = layer_names(items)
        self.assertNotIn("conversation", names)
        self.assertNotIn("native_session", names)
        self.assertIn("dependencies", names)
        self.assertIn("runtime_live", names)

    def test_passport_layers_only_show_non_full_and_env_missing(self) -> None:
        fidelity = {
            "layers": {
                "identity": {"status": "missing", "source": "legacy_unknown"},
                "conversation": {
                    "status": "partial",
                    "source": "legacy_handoff_selected_messages",
                },
                "tool_trace": {"status": "missing", "source": "none"},
                "runtime_git": {"status": "full", "source": "git_snapshot"},
                "runtime_env": {"status": "names_only", "source": "detach"},
                "system_prompt": {"status": "missing", "source": "unavailable"},
                "model": {"status": "known", "source": "rollout"},
            }
        }
        env = {
            "status": "missing",
            "missing": ["pytest：未安装"],
            "repair_command": "pip install -r requirements.txt",
        }
        items = missing_view.from_passport(fidelity, env, None)
        names = layer_names(items)
        self.assertIn("conversation", names)
        self.assertIn("identity", names)
        self.assertIn("runtime_env", names)
        self.assertNotIn("runtime_git", names)
        self.assertNotIn("model", names)
        dependencies = next(item for item in items if item["layer"] == "dependencies")
        self.assertEqual(dependencies["status"], "missing")
        self.assertIn("pip install -r requirements.txt", dependencies["detail"])

    def test_flat_fidelity_is_supported(self) -> None:
        items = missing_view.from_passport(
            {
                "identity": "legacy_unknown",
                "messages": "partial",
                "tool_calls": "missing",
                "runtime_git": "full",
                "runtime_env": "missing",
                "system_prompt": "missing",
                "model": "unknown",
            },
            {"status": "ok", "missing": []},
            None,
        )
        names = layer_names(items)
        self.assertIn("conversation", names)
        self.assertIn("runtime_env", names)
        self.assertNotIn("runtime_git", names)
        self.assertNotIn("dependencies", names)
        self.assertIn("runtime_live", names)


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir() and SAMPLE_HANDOFF.is_file(),
    "git or sample repository is unavailable",
)
class AttachMissingLayersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-3-attach-")
        self.base = Path(self.temp.name)
        passport_cli.detach_legacy(SAMPLE_HANDOFF.parent, self.base / "legacy.passport")
        handoff = json.loads(SAMPLE_HANDOFF.read_text(encoding="utf-8"))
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
                handoff["git_scene"]["baseline_commit"]["sha"],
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

    def test_attach_report_carries_missing_layers(self) -> None:
        report = passport_cli.attach_trae_workspace(
            self.base / "legacy.passport",
            self.repo,
            self.base / "workspaces",
            open_workspace=False,
        )
        items = report["missing_layers"]
        self.assertIsInstance(items, list)
        names = layer_names(items)
        self.assertIn("conversation", names)
        self.assertIn("runtime_live", names)
        if report["env"]["status"] == "ok":
            self.assertNotIn("dependencies", names)
        else:
            self.assertIn("dependencies", names)
        conversation = next(item for item in items if item["layer"] == "conversation")
        self.assertEqual(conversation["status"], "partial")
        on_disk = json.loads(Path(report["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(
            [item["layer"] for item in on_disk["missing_layers"]], names
        )


@unittest.skipUnless(
    shutil.which("git") and SAMPLE_REPO.is_dir() and BUNDLE.is_file(),
    "git, sample repository or bundle is unavailable",
)
class ReceiveMissingLayersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s2-3-receive-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        subprocess.run(
            ["git", "clone", "--quiet", str(SAMPLE_REPO), str(self.repo)],
            check=True,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_receive_report_carries_missing_layers(self) -> None:
        workspace_root = self.base / "workspaces"
        with contextlib.redirect_stdout(io.StringIO()):
            code = agenttransfer.main(
                [
                    "apply",
                    str(BUNDLE),
                    "--repo",
                    str(self.repo),
                    "--workspace-root",
                    str(workspace_root),
                ]
            )
        self.assertEqual(code, 0)
        report_path = workspace_root / HANDOFF_DIR / "receive-report.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        names = layer_names(report["missing_layers"])
        self.assertIn("conversation", names)
        self.assertIn("native_session", names)
        self.assertIn("dependencies", names)
        self.assertIn("runtime_live", names)
        conversation = next(
            item for item in report["missing_layers"] if item["layer"] == "conversation"
        )
        self.assertEqual(conversation["status"], "partial")


if __name__ == "__main__":
    unittest.main(verbosity=2)
