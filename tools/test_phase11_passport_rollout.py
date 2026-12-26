"""Phase-11 tests: rollout instructions and tool-result mapping.

Fixtures are synthetic and modeled on the read-only phase-10/11 field probe.
No real instruction, message or command text is used here.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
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

LEGACY_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
THREAD_ID = "019b0000-0000-7000-8000-000000000011"
BASE_TEXT = "BASE-SECRET-阶段十一基础指令\n第二行"
DEV_A = "DEV-SECRET-开发者指令-A"
DEV_B = "DEV-SECRET-开发者指令-B"
LONG_OUTPUT = "rollout output line\n" * 300


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_cli(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = passport_cli.main(argv)
    return code, buffer.getvalue()


def session_meta(ordinal: int, base_text: str | None) -> dict:
    payload = {"id": THREAD_ID, "timestamp": "2026-12-01T10:00:00+08:00"}
    if base_text is not None:
        payload["base_instructions"] = {
            "text": base_text,
            "provenance": {"type": "test", "model": "test-model"},
        }
    return {
        "type": "session_meta",
        "ordinal": ordinal,
        "timestamp": "2026-12-01T10:00:00+08:00",
        "payload": payload,
    }


def developer_record(ordinal: int, text: str, *, turn_context: bool = False) -> dict:
    if turn_context:
        payload = {
            "type": "turn_context",
            "collaboration_mode": {"settings": {"developer_instructions": text}},
        }
        return {
            "type": "turn_context",
            "ordinal": ordinal,
            "timestamp": f"2026-12-01T10:00:{ordinal:02d}+08:00",
            "payload": payload,
        }
    payload = {
        "type": "thread_settings_applied",
        "thread_settings": {
            "collaboration_mode": {"settings": {"developer_instructions": text}}
        },
    }
    return {
        "type": "event_msg",
        "ordinal": ordinal,
        "timestamp": f"2026-12-01T10:00:{ordinal:02d}+08:00",
        "payload": payload,
    }


def response_item(ordinal: int, payload: dict) -> dict:
    return {
        "type": "response_item",
        "ordinal": ordinal,
        "timestamp": f"2026-12-01T10:01:{ordinal:02d}+08:00",
        "payload": payload,
    }


def default_records() -> list[dict]:
    return [
        session_meta(0, BASE_TEXT),
        developer_record(1, DEV_A),
        developer_record(2, DEV_A, turn_context=True),
        developer_record(3, DEV_B),
        response_item(
            4,
            {
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-1",
                "name": "exec",
                "arguments": "{}",
                "status": "completed",
            },
        ),
        response_item(
            5,
            {
                "type": "function_call_output",
                "id": "fco-1",
                "call_id": "call-1",
                "output": LONG_OUTPUT,
            },
        ),
        response_item(
            6,
            {
                "type": "function_call",
                "id": "fc-2",
                "call_id": "call-2",
                "name": "exec",
                "arguments": "{}",
                "status": "completed",
            },
        ),
        response_item(
            7,
            {
                "type": "function_call_output",
                "id": "fco-2",
                "call_id": "call-2",
                "output": "rollout duplicate result",
            },
        ),
        response_item(
            8,
            {
                "type": "function_call",
                "id": "fc-8",
                "call_id": "call-8",
                "name": "wait",
                "arguments": "{}",
                "status": "completed",
            },
        ),
        response_item(
            9,
            {
                "type": "function_call_output",
                "id": "fco-9",
                "call_id": "call-9",
                "output": "orphan rollout output",
            },
        ),
        response_item(
            10,
            {
                "type": "custom_tool_call",
                "id": "ctc-1",
                "call_id": "custom-1",
                "name": "exec",
                "input": "{}",
                "status": "completed",
            },
        ),
        response_item(
            11,
            {
                "type": "custom_tool_call_output",
                "id": "ctco-1",
                "call_id": "custom-1",
                "output": "custom paired result",
            },
        ),
        response_item(
            12,
            {
                "type": "custom_tool_call_output",
                "id": "ctco-2",
                "call_id": "custom-orphan",
                "output": "custom orphan result",
            },
        ),
    ]


def default_items(repo: Path) -> list[tuple[str, int, str, dict]]:
    return [
        (
            "item-1",
            1,
            "userMessage",
            {"id": "item-1", "content": [{"type": "text", "text": "用户消息"}]},
        ),
        ("item-2", 2, "agentMessage", {"id": "item-2", "text": "助手消息"}),
        (
            "call-1",
            3,
            "commandExecution",
            {
                "id": "call-1",
                "command": "pytest",
                "cwd": str(repo),
                "status": "completed",
                "exitCode": 0,
            },
        ),
        (
            "call-2",
            4,
            "commandExecution",
            {
                "id": "call-2",
                "command": "echo ok",
                "cwd": str(repo),
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "sqlite result",
            },
        ),
        (
            "custom-1",
            5,
            "mcpToolCall",
            {
                "id": "custom-1",
                "server": "docs",
                "tool": "search",
                "status": "completed",
                "arguments": {},
            },
        ),
    ]


def create_fixture(
    base: Path,
    *,
    records: list[dict] | None = None,
    rollout_name: str = "rollout.jsonl",
    items: list[tuple[str, int, str, dict]] | None = None,
) -> Path:
    home = base / "codex"
    home.mkdir(parents=True)
    repo = base / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    rollout = home / "sessions" / rollout_name
    if records is not None:
        rollout.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(
            json.dumps(record, ensure_ascii=False) + "\n" for record in records
        )
        rollout.write_text(payload, encoding="utf-8")

    state = sqlite3.connect(home / "state_5.sqlite")
    state.execute(
        """
        create table threads (
            id text primary key, rollout_path text, created_at_ms integer,
            updated_at_ms integer, cwd text, title text, cli_version text,
            originator text, model text, model_provider text, agent_role text,
            agent_nickname text, archived integer
        )
        """
    )
    state.execute(
        "insert into threads values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            THREAD_ID,
            str(rollout),
            1764600000000,
            1764600100000,
            str(repo),
            "阶段十一测试会话",
            "test-cli-0.0.0",
            "codex_work_desktop",
            "test-model",
            "test-provider",
            "primary",
            "",
            0,
        ),
    )
    state.commit()
    state.close()

    history = sqlite3.connect(home / "thread_history_1.sqlite")
    history.execute(
        """
        create table thread_items (
            thread_id text, item_id text, rollout_ordinal integer,
            created_at_ms integer, item_type text, item_json text, turn_id text
        )
        """
    )
    for item_id, ordinal, item_type, payload in items or default_items(repo):
        history.execute(
            "insert into thread_items values (?,?,?,?,?,?,?)",
            (
                THREAD_ID,
                item_id,
                ordinal,
                1764600001000 + ordinal * 1000,
                item_type,
                json.dumps(payload, ensure_ascii=False),
                f"turn-{ordinal}",
            ),
        )
    history.commit()
    history.close()
    return home


class RolloutProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_probe_answers_q1_q5_without_text(self) -> None:
        home = create_fixture(self.base, records=default_records())
        probe = passport_cli.probe_codex_rollout(
            str(home / "sessions" / "rollout.jsonl")
        )
        self.assertEqual(probe["status"], "available")
        self.assertEqual(probe["record_count"], len(default_records()))
        self.assertEqual(probe["invalid_json_lines"], 0)
        self.assertEqual(
            probe["base_instructions"]["paths"],
            {"payload.base_instructions.text": 1},
        )
        self.assertEqual(probe["base_instructions"]["unique_sha256"], 1)
        self.assertEqual(probe["base_instructions"]["chars_min"], len(BASE_TEXT))
        self.assertEqual(probe["developer_instructions"]["occurrences"], 3)
        self.assertEqual(probe["developer_instructions"]["unique_sha256"], 2)
        self.assertEqual(probe["function_calls"]["count"], 3)
        self.assertEqual(probe["function_call_outputs"]["count"], 3)
        self.assertEqual(probe["function_call_outputs"]["call_id_present"], 3)
        self.assertEqual(probe["custom_tool_calls"]["call_id_present"], 1)
        self.assertTrue(probe["custom_tool_call_outputs"]["call_id_confirmed"])
        self.assertEqual(probe["task_events"]["task_started"]["count"], 0)
        self.assertEqual(probe["decision_key_count"], 0)
        serialized = json.dumps(probe, ensure_ascii=False)
        self.assertNotIn("BASE-SECRET", serialized)
        self.assertNotIn("DEV-SECRET", serialized)
        self.assertNotIn(LONG_OUTPUT[:40], serialized)

    def test_probe_zst_without_backend_fails_closed(self) -> None:
        home = create_fixture(
            self.base,
            records=None,
            rollout_name="rollout.jsonl.zst",
        )
        target = home / "sessions" / "rollout.jsonl.zst"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ZSTD-SENTINEL")
        missing = passport_cli.zb.Backend(
            kind="none", available=False, reason="zstd_backend_missing"
        )
        with mock.patch.object(
            passport_cli.zb, "detect_backend", return_value=missing
        ), mock.patch.object(
            passport_cli, "_copy_rollout_snapshot"
        ) as copy_snapshot:
            probe = passport_cli.probe_codex_rollout(str(target))
        copy_snapshot.assert_not_called()
        self.assertEqual(probe["status"], "unavailable")
        self.assertEqual(probe["reason"], "zstd_backend_unavailable")
        self.assertIsNone(probe["sha256"])

    def test_probe_missing_rollout(self) -> None:
        home = create_fixture(self.base, records=None)
        probe = passport_cli.probe_codex_rollout(
            str(home / "sessions" / "rollout.jsonl")
        )
        self.assertEqual(probe["status"], "unavailable")
        self.assertEqual(probe["reason"], "rollout_missing")


class InstructionMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_fixture(self.base, records=default_records())
        self.out = self.base / "codex.passport"
        self.report = passport_cli.detach_codex(
            THREAD_ID, self.out, codex_home=self.home
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_t1_base_instructions_written_with_coordinates(self) -> None:
        prompt_path = self.out / "memory" / "system_prompt.md"
        self.assertEqual(prompt_path.read_text(encoding="utf-8"), BASE_TEXT)
        document = load(self.out / "memory" / "instructions.json")
        self.assertEqual(document["schema_version"], "agentpassport.instructions.v0")
        self.assertEqual(document["rollout"]["status"], "available")
        self.assertEqual(
            document["rollout"]["sha256"],
            pc.sha256_file(self.home / "sessions" / "rollout.jsonl"),
        )
        self.assertEqual(len(document["rollout"]["sha256"]), 64)
        self.assertEqual(document["base"]["status"], "full")
        self.assertEqual(document["base"]["ref"], "memory/system_prompt.md")
        self.assertEqual(document["base"]["chars"], len(BASE_TEXT))
        self.assertEqual(
            document["base"]["sha256"],
            pc.sha256_bytes(BASE_TEXT.encode("utf-8")),
        )
        self.assertEqual(
            document["base"]["source"],
            {
                "record_type": "session_meta",
                "payload_path": "payload.base_instructions.text",
                "ordinal": 0,
                "timestamp": "2026-12-01T10:00:00+08:00",
            },
        )
        agent = load(self.out / "agent.json")
        self.assertEqual(agent["system_prompt_ref"], "memory/system_prompt.md")
        manifest = load(self.out / "manifest.json")
        self.assertEqual(manifest["fidelity"]["system_prompt"], "partial")
        self.assertEqual(manifest["fidelity"]["layers"]["system_prompt"]["status"], "partial")
        self.assertEqual(
            manifest["fidelity"]["layers"]["system_prompt"]["source"],
            "rollout.session_meta.base_instructions",
        )
        self.assertEqual(
            manifest["fidelity"]["layers"]["system_prompt"]["missing"],
            ["agent_specific_identity", "goals", "capabilities"],
        )
        self.assertIn("memory/system_prompt.md", manifest["checksums"])
        self.assertIn("memory/instructions.json", manifest["checksums"])

    def test_t2_reports_and_cli_do_not_print_instruction_text(self) -> None:
        serialized = json.dumps(self.report, ensure_ascii=False)
        inspect = passport_cli.inspect_passport(self.out)
        inspect_serialized = json.dumps(inspect, ensure_ascii=False)
        code, stdout = run_cli(["inspect", "--passport", str(self.out), "--json"])
        self.assertEqual(code, 0)
        for text in (serialized, inspect_serialized, stdout):
            self.assertNotIn("BASE-SECRET", text)
            self.assertNotIn("DEV-SECRET", text)
        self.assertEqual(self.report["instructions"]["base"]["chars"], len(BASE_TEXT))
        self.assertEqual(inspect["instructions"]["base"]["status"], "full")
        self.assertNotIn("text", inspect["instructions"]["base"])

    def test_t5_t6_developer_dedup_and_index_keep_timeline(self) -> None:
        developer_dir = self.out / "memory" / "instructions"
        files = sorted(developer_dir.glob("developer-*.md"))
        self.assertEqual(len(files), 2)
        by_sha = {
            pc.sha256_bytes(DEV_A.encode("utf-8")): DEV_A,
            pc.sha256_bytes(DEV_B.encode("utf-8")): DEV_B,
        }
        for path in files:
            sha = path.stem.removeprefix("developer-")
            self.assertIn(sha, by_sha)
            self.assertEqual(path.read_text(encoding="utf-8"), by_sha[sha])
        index = pc.read_jsonl(developer_dir / "developer_index.jsonl")
        self.assertEqual(len(index), 3)
        self.assertEqual([entry["ordinal"] for entry in index], [1, 2, 3])
        self.assertEqual(
            [entry["timestamp"] for entry in index],
            [
                "2026-12-01T10:00:01+08:00",
                "2026-12-01T10:00:02+08:00",
                "2026-12-01T10:00:03+08:00",
            ],
        )
        self.assertEqual(
            [entry["sha256"] for entry in index],
            [
                pc.sha256_bytes(DEV_A.encode("utf-8")),
                pc.sha256_bytes(DEV_A.encode("utf-8")),
                pc.sha256_bytes(DEV_B.encode("utf-8")),
            ],
        )
        for entry in index:
            self.assertEqual(entry["chars"], len(DEV_A) if entry["ordinal"] < 3 else len(DEV_B))
            self.assertTrue(entry["ref"].startswith("memory/instructions/developer-"))
        document = load(self.out / "memory" / "instructions.json")
        self.assertEqual(document["developer"]["occurrences"], 3)
        self.assertEqual(document["developer"]["unique"], 2)
        self.assertEqual(len(document["developer"]["refs"]), 2)
        manifest = load(self.out / "manifest.json")
        for relative in document["developer"]["refs"] + [
            "memory/instructions/developer_index.jsonl"
        ]:
            self.assertIn(relative, manifest["checksums"])

    def test_t11_inspect_partial_and_transfer_false(self) -> None:
        inspect = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspect["fidelity"]["system_prompt"], "partial")
        self.assertIn("system_prompt_partial", inspect["warnings"])
        self.assertFalse(inspect["full_agent_transfer"])
        self.assertTrue(any("system_prompt: partial" in item for item in inspect["missing"]))


class MissingBaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_t3_missing_base_stays_missing(self) -> None:
        records = [developer_record(1, DEV_A)]
        home = create_fixture(self.base, records=records)
        out = self.base / "no-base.passport"
        report = passport_cli.detach_codex(THREAD_ID, out, codex_home=home)
        document = load(out / "memory" / "instructions.json")
        self.assertEqual(document["base"]["status"], "missing")
        self.assertIsNone(document["base"]["ref"])
        self.assertFalse((out / "memory" / "system_prompt.md").exists())
        agent = load(out / "agent.json")
        self.assertIsNone(agent["system_prompt_ref"])
        manifest = load(out / "manifest.json")
        self.assertEqual(manifest["fidelity"]["system_prompt"], "missing")
        self.assertEqual(
            manifest["fidelity"]["layers"]["system_prompt"]["status"], "missing"
        )
        self.assertEqual(report["instructions"]["base"]["status"], "missing")
        self.assertIn("system_prompt_missing", report["warnings"])
        self.assertFalse(report["full_agent_transfer"])


class ToolResultMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_fixture(self.base, records=default_records())
        self.out = self.base / "codex.passport"
        self.report = passport_cli.detach_codex(
            THREAD_ID, self.out, codex_home=self.home
        )
        self.turns = pc.read_jsonl(self.out / pc.TURNS_PATH)
        self.calls = {
            call["call_id"]: call
            for turn in self.turns
            for call in turn["tool_calls"]
        }

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_t7_output_merged_by_call_id_without_new_turn(self) -> None:
        self.assertEqual(len(self.turns), 5)
        call = self.calls["call-1"]
        self.assertEqual(call["result_source"], "rollout.function_call_output")
        self.assertEqual(call["result_call_id"], "call-1")
        self.assertEqual(
            call["result_native_ref"],
            {"ordinal": 5, "timestamp": "2026-12-01T10:01:05+08:00"},
        )
        self.assertTrue(call["result_excerpt"].endswith("..."))
        self.assertTrue(call["result_ref"].startswith("session/tool_results/"))
        result_file = self.out / call["result_ref"]
        self.assertEqual(result_file.read_text(encoding="utf-8"), LONG_OUTPUT)
        turn = next(t for t in self.turns if t["tool_calls"] and t["tool_calls"][0]["call_id"] == "call-1")
        self.assertEqual(turn["fidelity"], "full")
        manifest = load(self.out / "manifest.json")
        self.assertIn("+rollout.function_call_output", manifest["fidelity"]["layers"]["tool_results"]["source"])
        self.assertIn(call["result_ref"], manifest["checksums"])
        probe = load(self.out / "memory" / "history_index.json")["source_probe"]
        self.assertEqual(probe["rollout"]["merged_function_call_outputs"], 1)
        self.assertEqual(probe["unmatched_function_call_outputs"], 1)
        self.assertEqual(probe["unmatched_function_calls"], 1)

    def test_t8_orphan_output_is_counted_not_materialized(self) -> None:
        self.assertNotIn("call-9", self.calls)
        self.assertEqual(self.report["source_probe"]["unmatched_function_call_outputs"], 1)
        self.assertEqual(self.report["source_probe"]["unmatched_function_calls"], 1)
        self.assertEqual(len(self.turns), 5)

    def test_t9_sqlite_result_is_not_overwritten(self) -> None:
        call = self.calls["call-2"]
        self.assertEqual(call["result_excerpt"], "sqlite result")
        self.assertNotIn("result_source", call)
        probe = load(self.out / "memory" / "history_index.json")["source_probe"]
        self.assertEqual(probe["rollout"]["duplicate_function_call_outputs"], 1)
        self.assertEqual(probe["rollout_duplicate_results"], 1)

    def test_t10_custom_output_with_call_id_is_paired(self) -> None:
        call = self.calls["custom-1"]
        self.assertEqual(call["result_excerpt"], "custom paired result")
        self.assertEqual(call["result_source"], "rollout.custom_tool_call_output")
        self.assertEqual(call["result_call_id"], "custom-1")
        self.assertEqual(
            self.report["source_probe"]["unmatched_custom_tool_call_outputs"], 1
        )
        self.assertNotIn("custom-orphan", self.calls)
        manifest = load(self.out / "manifest.json")
        self.assertIn(
            "+rollout.custom_tool_call_output",
            manifest["fidelity"]["layers"]["tool_results"]["source"],
        )


class UnavailableRolloutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_t4_zst_detach_without_backend_fails_closed(self) -> None:
        home = create_fixture(
            self.base,
            records=None,
            rollout_name="rollout.jsonl.zst",
        )
        target = home / "sessions" / "rollout.jsonl.zst"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ZSTD-SENTINEL")
        out = self.base / "zst.passport"
        missing = passport_cli.zb.Backend(
            kind="none", available=False, reason="zstd_backend_missing"
        )
        with mock.patch.object(
            passport_cli.zb, "detect_backend", return_value=missing
        ), mock.patch.object(
            passport_cli, "_copy_rollout_snapshot"
        ) as copy_snapshot:
            with self.assertRaises(passport_cli.SourceError) as caught:
                passport_cli.detach_codex(THREAD_ID, out, codex_home=home)
        copy_snapshot.assert_not_called()
        self.assertEqual(caught.exception.code, "zstd_backend_unavailable")
        self.assertFalse(out.exists())

    def test_t12_legacy_passport_has_no_instructions_mapping(self) -> None:
        out = self.base / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_HANDOFF, out)
        self.assertFalse((out / "memory" / "instructions.json").exists())
        inspect = passport_cli.inspect_passport(out)
        self.assertIsNone(inspect["instructions"])
        self.assertEqual(inspect["fidelity"]["system_prompt"], "missing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
