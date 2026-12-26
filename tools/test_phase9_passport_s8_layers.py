"""Phase-9 enhancement S1 tests: layered fidelity (P2).

Real Codex data is modeled with the existing synthetic SQLite fixture. No
message content, tool call, approval or model is invented; layers that cannot
be read must stay `missing`.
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
from test_phase9_passport_s3 import THREAD_ID, create_codex_fixture  # noqa: E402

LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
LAYER_NAMES = passport_cli.FIDELITY_LAYER_NAMES


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class CodexLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def detach(self) -> dict:
        report = passport_cli.detach_codex(
            THREAD_ID, self.out, repo=str(self.repo), codex_home=self.home
        )
        return report

    def layers(self) -> dict:
        return load(self.out / "manifest.json")["fidelity"]["layers"]

    def test_layers_split_identity_conversation_tools_approvals(self) -> None:
        self.detach()
        layers = self.layers()
        self.assertEqual(sorted(layers), sorted(LAYER_NAMES))

        self.assertEqual(layers["identity"]["status"], "source_metadata_only")
        self.assertEqual(
            layers["identity"]["missing"],
            ["system_prompt", "goals", "capabilities"],
        )
        self.assertEqual(layers["conversation"]["status"], "full")
        self.assertEqual(layers["tool_trace"]["status"], "full")
        self.assertEqual(layers["tool_results"]["status"], "full")
        self.assertEqual(layers["approvals"]["status"], "missing")
        self.assertEqual(
            layers["approvals"]["thread_level"],
            {"approval_mode": "unknown", "sandbox_policy": "unknown"},
        )
        self.assertEqual(layers["runtime_git"]["status"], "missing")
        self.assertEqual(layers["runtime_env"]["status"], "names_only")
        self.assertEqual(layers["memory"]["status"], "missing")
        self.assertEqual(layers["policy"]["status"], "missing")
        self.assertEqual(layers["system_prompt"]["status"], "missing")
        self.assertEqual(layers["model"]["status"], "known")

    def test_flat_fidelity_fields_remain_for_compatibility(self) -> None:
        self.detach()
        fidelity = load(self.out / "manifest.json")["fidelity"]
        self.assertEqual(fidelity["identity"], "source")
        self.assertEqual(fidelity["messages"], "full")
        self.assertEqual(fidelity["tool_calls"], "full")
        self.assertEqual(fidelity["runtime_git"], "missing")
        self.assertEqual(fidelity["runtime_env"], "names_only")
        self.assertEqual(fidelity["system_prompt"], "missing")
        self.assertEqual(fidelity["model"], "known")

    def test_unmapped_item_types_include_function_call_output(self) -> None:
        self.detach()
        trace = self.layers()["tool_trace"]
        self.assertIn("functionCallOutput", trace["unmapped_item_types"])
        self.assertIn("reasoning", trace["unmapped_item_types"])
        self.assertIn("subAgentActivity", trace["unmapped_item_types"])
        self.assertIn("mystery", trace["unmapped_item_types"])
        self.assertNotIn("commandExecution", trace["unmapped_item_types"])
        self.assertNotIn("mcpToolCall", trace["unmapped_item_types"])
        self.assertNotIn("fileChange", trace["unmapped_item_types"])

    def test_tool_results_are_independent_from_tool_trace(self) -> None:
        history = sqlite3.connect(self.home / "thread_history_1.sqlite")
        history.execute(
            "update thread_items set item_json = ? where item_id = 'item-3'",
            (
                json.dumps(
                    {
                        "id": "item-3",
                        "command": "python -m pytest",
                        "cwd": str(self.repo),
                        "status": "completed",
                        "exitCode": 0,
                    }
                ),
            ),
        )
        history.commit()
        history.close()

        self.detach()
        layers = self.layers()
        self.assertEqual(layers["tool_trace"]["status"], "full")
        self.assertEqual(layers["tool_results"]["status"], "partial")
        fidelity = load(self.out / "manifest.json")["fidelity"]
        self.assertEqual(fidelity["tool_calls"], "partial")

    def test_inspect_emits_layers_and_layer_warnings(self) -> None:
        self.detach()
        manifest = load(self.out / "manifest.json")
        inspect = passport_cli.inspect_passport(self.out)

        self.assertEqual(inspect["fidelity"], manifest["fidelity"])
        self.assertEqual(
            inspect["layers"],
            {
                name: manifest["fidelity"]["layers"][name]["status"]
                for name in LAYER_NAMES
            },
        )
        for warning in (
            "identity_metadata_only",
            "approvals_missing",
            "runtime_git_missing",
            "memory_missing",
            "policy_missing",
            "system_prompt_missing",
        ):
            self.assertIn(warning, inspect["warnings"])
        self.assertFalse(inspect["full_agent_transfer"])

    def test_full_agent_transfer_is_derived_from_layers(self) -> None:
        fidelity = {
            "identity": "source",
            "messages": "full",
            "tool_calls": "full",
            "runtime_git": "full",
            "runtime_env": "names_only",
            "system_prompt": "full",
            "model": "known",
            "layers": {
                name: {"status": "full", "source": "test"}
                for name in LAYER_NAMES
            },
        }
        fidelity["layers"]["runtime_env"]["status"] = "names_only"
        fidelity["layers"]["model"]["status"] = "known"
        self.assertTrue(passport_cli.is_full_agent_transfer(fidelity))

        fidelity["layers"]["approvals"]["status"] = "missing"
        self.assertFalse(passport_cli.is_full_agent_transfer(fidelity))


class LegacyLayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "legacy.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_legacy_layers_reflect_handoff_and_guard(self) -> None:
        passport_cli.detach_legacy(LEGACY_DIR, self.out)
        layers = load(self.out / "manifest.json")["fidelity"]["layers"]

        self.assertEqual(layers["identity"]["status"], "missing")
        self.assertEqual(layers["conversation"]["status"], "partial")
        self.assertEqual(layers["tool_trace"]["status"], "missing")
        self.assertEqual(layers["tool_results"]["status"], "missing")
        self.assertEqual(layers["approvals"]["status"], "missing")
        self.assertEqual(layers["runtime_git"]["status"], "legacy_materials")
        self.assertEqual(layers["runtime_env"]["status"], "names_only")
        self.assertEqual(layers["memory"]["status"], "full")
        self.assertEqual(layers["policy"]["status"], "full")
        self.assertTrue(layers["policy"]["guard_compiled"])
        self.assertEqual(layers["system_prompt"]["status"], "missing")
        self.assertEqual(layers["model"]["status"], "missing")

    def test_old_passport_without_layers_defaults_to_missing(self) -> None:
        passport_cli.detach_legacy(LEGACY_DIR, self.out)
        manifest = load(self.out / "manifest.json")
        flat = dict(manifest["fidelity"])
        flat.pop("layers")
        manifest["fidelity"] = flat
        write_json(self.out / "manifest.json", manifest)

        pc.validate_passport(self.out)
        inspect = passport_cli.inspect_passport(self.out)
        layers = inspect["layers"]

        self.assertEqual(sorted(layers), sorted(LAYER_NAMES))
        self.assertEqual(layers["identity"], "missing")
        self.assertEqual(layers["conversation"], "partial")
        self.assertEqual(layers["tool_trace"], "missing")
        self.assertEqual(layers["tool_results"], "missing")
        self.assertEqual(layers["approvals"], "missing")
        self.assertEqual(layers["memory"], "missing")
        self.assertEqual(layers["policy"], "missing")
        self.assertEqual(layers["system_prompt"], "missing")
        self.assertFalse(inspect["full_agent_transfer"])


if __name__ == "__main__":
    unittest.main()
