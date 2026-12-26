"""Phase-9 S1 tests: Agent Passport container, schema and legacy project mapping.

S1 scope only:
- the new passport schema covers manifest / agent / turn and passes both the
  jsonschema validator and the stdlib fallback;
- the fixed passport layout rejects empty directories and missing
  manifest.json / agent.json;
- a legacy `.agenttransfer` handoff maps into `project/` verbatim;
- the frozen handoff v0 schema still matches the recorded contract hash.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402
from mini_schema import SchemaValidationError  # noqa: E402
from mini_schema import validate as mini_validate  # noqa: E402

SCHEMA = ROOT / "schema" / "agentpassport.v0.schema.json"
HANDOFF_SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
LEGACY_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
LEGACY_BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"

# Frozen after S4-3 tightened frozen_tests to relativePath (drive letters rejected).
HANDOFF_SCHEMA_SHA256 = "dfce55061e601667887373272063fc993a476cfc5891f73b4d368c0207a976e0"
FIXED_TIME = "2026-12-01T12:00:00+08:00"


def manifest_doc(**overrides) -> dict:
    document = {
        "passport_version": "agentpassport.v0",
        "passport_id": "ap-20261201-s1test",
        "created_at": FIXED_TIME,
        "source": {"kind": "legacy"},
        "fidelity": {
            "identity": "legacy_unknown",
            "messages": "missing",
            "tool_calls": "missing",
            "runtime_git": "missing",
            "runtime_env": "missing",
            "system_prompt": "missing",
            "model": "unknown",
        },
        "checksums": {},
    }
    document.update(overrides)
    return document


def agent_doc(**overrides) -> dict:
    document = {
        "agent_id": "agent-s1test",
        "display_name": "来源未知的旧项目包",
        "display_name_source": "unknown",
        "role": "unknown",
        "goals": [],
        "source_host": {"tool": "legacy"},
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "legacy_unknown",
    }
    document.update(overrides)
    return document


def tool_call_doc(**overrides) -> dict:
    document = {
        "call_id": "call-001",
        "name": "shell",
        "arguments": {"command": "git status --short"},
        "status": "ok",
        "exit_code": 0,
        "result_excerpt": " M app/booking.py",
        "result_ref": None,
        "approval": "none",
    }
    document.update(overrides)
    return document


def turn_doc(**overrides) -> dict:
    document = {
        "turn_id": "T-0001",
        "ordinal": 1,
        "source_id": "legacy-handoff",
        "session_id": "session-1",
        "role": "assistant",
        "created_at": FIXED_TIME,
        "content": "",
        "tool_calls": [tool_call_doc()],
        "native_ref": None,
        "fidelity": "partial",
    }
    document.update(overrides)
    return document


def schema_wrapper(kind: str) -> dict:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    return {"$ref": f"#/$defs/{kind}", "$defs": schema["$defs"]}


class PassportSchemaTests(unittest.TestCase):
    def test_schema_covers_manifest_agent_turn(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        self.assertEqual(schema["$id"], "https://agenttransfer.local/schema/agentpassport.v0.schema.json")
        for kind in ("manifest", "agent", "turn"):
            self.assertIn(kind, schema["$defs"])

    def test_documents_validate_with_both_validators(self):
        documents = {
            "manifest": manifest_doc(),
            "agent": agent_doc(),
            "turn": turn_doc(),
        }
        for kind, document in documents.items():
            with self.subTest(kind=kind):
                pc.validate_document(document, kind)
                mini_validate(document, schema_wrapper(kind))

    def test_top_level_one_of_accepts_each_document(self):
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        for document in (manifest_doc(), agent_doc(), turn_doc()):
            mini_validate(document, schema)

    def test_turn_needs_content_or_tool_calls(self):
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(turn_doc(content="", tool_calls=[]), "turn")
        with self.assertRaises(SchemaValidationError):
            mini_validate(turn_doc(content="", tool_calls=[]), schema_wrapper("turn"))

        pc.validate_document(turn_doc(content="", tool_calls=[tool_call_doc()]), "turn")
        pc.validate_document(turn_doc(content="只有文本，没有工具调用。", tool_calls=[]), "turn")

    def test_turn_requires_tool_calls_array(self):
        document = turn_doc(content="有文本")
        document.pop("tool_calls")
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(document, "turn")

    def test_turn_rejects_unknown_approval(self):
        document = turn_doc(tool_calls=[tool_call_doc(approval="maybe")])
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(document, "turn")

    def test_manifest_rejects_wrong_version_and_extra_field(self):
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(manifest_doc(passport_version="agentpassport.v1"), "manifest")
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(manifest_doc(extra="nope"), "manifest")

    def test_agent_rejects_invented_identity_state(self):
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(agent_doc(identity_source="native"), "agent")
        pc.validate_document(agent_doc(identity_source="generated"), "agent")
        pc.validate_document(agent_doc(system_prompt_ref="memory/system_prompt.md"), "agent")
        with self.assertRaises(pc.PassportValidationError):
            pc.validate_document(agent_doc(system_prompt_ref="../escape.md"), "agent")


class PassportDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "demo.passport"

    def tearDown(self):
        self.temp.cleanup()

    def make_valid_passport(self) -> tuple[dict, dict]:
        pc.ensure_layout(self.root)
        turn = turn_doc()
        turns_path = self.root / pc.TURNS_PATH
        pc.write_jsonl_atomic(turns_path, [turn])
        manifest = manifest_doc(checksums={pc.TURNS_PATH: pc.tagged_sha256(turns_path)})
        agent = agent_doc()
        pc.write_json_atomic(self.root / "manifest.json", manifest)
        pc.write_json_atomic(self.root / "agent.json", agent)
        return manifest, agent

    def test_empty_directory_is_rejected(self):
        self.root.mkdir(parents=True)
        with self.assertRaises(pc.PassportValidationError) as caught:
            pc.validate_passport(self.root)
        self.assertIn("为空", str(caught.exception))

    def test_missing_manifest_and_agent_are_rejected(self):
        pc.ensure_layout(self.root)
        with self.assertRaises(pc.PassportValidationError) as caught:
            pc.validate_passport(self.root)
        message = str(caught.exception)
        self.assertIn("manifest.json", message)
        self.assertIn("agent.json", message)

    def test_missing_agent_only_is_rejected(self):
        pc.ensure_layout(self.root)
        pc.write_json_atomic(self.root / "manifest.json", manifest_doc())
        with self.assertRaises(pc.PassportValidationError) as caught:
            pc.validate_passport(self.root)
        self.assertIn("agent.json", str(caught.exception))

    def test_valid_passport_summary(self):
        self.make_valid_passport()
        summary = pc.validate_passport(self.root)
        self.assertEqual(summary["passport_version"], "agentpassport.v0")
        self.assertEqual(summary["agent_id"], "agent-s1test")
        self.assertEqual(summary["identity_source"], "legacy_unknown")
        self.assertEqual(summary["turn_count"], 1)
        self.assertEqual(summary["tool_call_count"], 1)
        self.assertEqual(summary["checksums_verified"], 1)
        self.assertEqual(summary["fidelity"]["tool_calls"], "missing")

    def test_checksum_mismatch_is_rejected(self):
        pc.ensure_layout(self.root)
        pc.write_jsonl_atomic(self.root / pc.TURNS_PATH, [turn_doc()])
        manifest = manifest_doc(checksums={pc.TURNS_PATH: "sha256:" + "0" * 64})
        pc.write_json_atomic(self.root / "manifest.json", manifest)
        pc.write_json_atomic(self.root / "agent.json", agent_doc())
        with self.assertRaises(pc.PassportValidationError) as caught:
            pc.validate_passport(self.root)
        self.assertIn("checksums", str(caught.exception))

    def test_checksum_path_escape_is_rejected(self):
        pc.ensure_layout(self.root)
        manifest = manifest_doc(checksums={"../escape.txt": "sha256:" + "0" * 64})
        pc.write_json_atomic(self.root / "manifest.json", manifest)
        pc.write_json_atomic(self.root / "agent.json", agent_doc())
        with self.assertRaises(pc.PassportError) as caught:
            pc.validate_passport(self.root)
        self.assertIn("不安全", str(caught.exception))

    def test_ensure_layout_creates_fixed_structure(self):
        pc.ensure_layout(self.root)
        for name in pc.LAYOUT_DIRS:
            self.assertTrue((self.root / name).is_dir(), name)
        self.assertTrue((self.root / pc.TURNS_PATH).is_file())
        self.assertEqual(pc.read_jsonl(self.root / pc.TURNS_PATH), [])

    def test_turns_jsonl_line_error_is_reported(self):
        path = Path(self.temp.name) / "turns.jsonl"
        pc.write_atomic(path, b'{"turn_id":"T-0001"}\nnot-json\n')
        with self.assertRaises(pc.PassportError) as caught:
            pc.read_jsonl(path)
        self.assertIn("第 2 行", str(caught.exception))


class PassportPathTests(unittest.TestCase):
    def test_safe_rel_path(self):
        for good in ("manifest.json", "session/turns.jsonl", "project/handoff.json"):
            self.assertTrue(pc.safe_rel_path(good), good)
        for bad in ("", "/abs", "a\\b", "C:/x", "a/../b", "./a", "a//b", "a/", "../x"):
            self.assertFalse(pc.safe_rel_path(bad), bad)

    def test_passport_path_rejects_escape(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "p.passport"
            root.mkdir()
            with self.assertRaises(pc.PassportError):
                pc.passport_path(root, "../outside.json")
            self.assertEqual(pc.passport_path(root, "session/turns.jsonl"), root / "session" / "turns.jsonl")


class LegacyProjectMappingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_legacy_handoff_maps_to_project(self):
        project = self.base / "project"
        report = pc.map_legacy_handoff_to_project(LEGACY_HANDOFF, project)

        source_bytes = LEGACY_HANDOFF.read_bytes()
        self.assertEqual((project / "handoff.json").read_bytes(), source_bytes)
        self.assertEqual(report["source_kind"], "handoff")
        self.assertEqual(report["handoff_id"], json.loads(source_bytes.decode("utf-8"))["handoff_id"])
        self.assertTrue((project / "handoff.md").is_file())
        self.assertTrue((project / "evidence.md").is_file())
        self.assertFalse((project / "instructions.md").exists())

        handoff = json.loads((project / "handoff.json").read_text(encoding="utf-8"))
        self.assertEqual(handoff["schema_version"], "agenttransfer.handoff.v0")
        mini_validate(handoff, json.loads(HANDOFF_SCHEMA.read_text(encoding="utf-8")))

        for relative, digest in report["checksums"].items():
            self.assertEqual("sha256:" + pc.sha256_file(project / relative), digest)
        self.assertTrue(any("instructions.md" in item for item in report["deferred"]))

    @unittest.skipUnless(LEGACY_BUNDLE.is_file(), "legacy bundle fixture is not built")
    def test_legacy_bundle_maps_to_project(self):
        import agenttransfer

        project = self.base / "project"
        report = pc.map_legacy_handoff_to_project(LEGACY_BUNDLE, project)
        bundle = agenttransfer.read_bundle(LEGACY_BUNDLE)
        self.assertEqual(report["source_kind"], "bundle")
        self.assertEqual((project / "handoff.json").read_bytes(), bundle["files"]["handoff.json"])
        self.assertEqual(report["handoff_id"], bundle["handoff"]["handoff_id"])

    def test_mapping_fills_a_valid_passport(self):
        root = self.base / "mapped.passport"
        pc.ensure_layout(root)
        pc.map_legacy_handoff_to_project(LEGACY_HANDOFF, root / pc.PROJECT_DIR)
        pc.write_jsonl_atomic(root / pc.TURNS_PATH, [])
        manifest = manifest_doc(checksums={pc.TURNS_PATH: pc.tagged_sha256(root / pc.TURNS_PATH)})
        pc.write_json_atomic(root / "manifest.json", manifest)
        pc.write_json_atomic(root / "agent.json", agent_doc())
        summary = pc.validate_passport(root)
        self.assertEqual(summary["passport_id"], "ap-20261201-s1test")

    def test_mapping_refuses_to_overwrite_when_asked(self):
        project = self.base / "project"
        pc.map_legacy_handoff_to_project(LEGACY_HANDOFF, project)
        with self.assertRaises(pc.PassportError) as caught:
            pc.map_legacy_handoff_to_project(LEGACY_HANDOFF, project, replace=False)
        self.assertIn("不覆盖", str(caught.exception))

    def test_mapping_rejects_non_handoff_json(self):
        fake = self.base / "fake.json"
        fake.write_text("{}\n", encoding="utf-8")
        with self.assertRaises(pc.PassportValidationError):
            pc.map_legacy_handoff_to_project(fake, self.base / "project")

    def test_mapping_rejects_missing_source(self):
        with self.assertRaises(pc.PassportError):
            pc.map_legacy_handoff_to_project(self.base / "absent.json", self.base / "project")


class FrozenHandoffContractTests(unittest.TestCase):
    def test_handoff_schema_matches_frozen_contract(self):
        self.assertEqual(pc.sha256_file(HANDOFF_SCHEMA), HANDOFF_SCHEMA_SHA256)

    def test_legacy_sample_still_validates_with_old_schema(self):
        handoff = json.loads(LEGACY_HANDOFF.read_text(encoding="utf-8"))
        mini_validate(handoff, json.loads(HANDOFF_SCHEMA.read_text(encoding="utf-8")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
