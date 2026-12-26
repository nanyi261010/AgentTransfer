"""Phase 16 S0-S2 tests: Claude JSONL parsing and turn construction.

All fixtures are synthetic. No real Claude home is modified and no model is
called.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import claude_native as cn  # noqa: E402


SESSION_ID = "s-phase16-0001"
VERSION = "2.1.330"
TS = "2026-12-05T10:00:00Z"


def user(uuid: str, text: str, offset: int = 0, **extra) -> dict:
    record = {
        "type": "user",
        "uuid": uuid,
        "sessionId": SESSION_ID,
        "version": VERSION,
        "cwd": "C:/work/repo",
        "timestamp": f"2026-12-05T10:00:{offset:02d}Z",
        "message": {"role": "user", "content": text},
    }
    record.update(extra)
    return record


def assistant(
    uuid: str,
    message_id: str,
    blocks: list,
    offset: int = 0,
    model: str = "claude-haiku-5-5",
    **extra,
) -> dict:
    record = {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": SESSION_ID,
        "version": VERSION,
        "cwd": "C:/work/repo",
        "timestamp": f"2026-12-05T10:00:{offset:02d}Z",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": model,
            "content": blocks,
        },
    }
    record.update(extra)
    return record


def tool_result_user(
    uuid: str,
    tool_use_id: str,
    content,
    *,
    offset: int = 0,
    decision: str | None = "accept",
    is_error: bool | None = None,
) -> dict:
    block = {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": content,
    }
    if is_error is not None:
        block["is_error"] = is_error
    record = {
        "type": "user",
        "uuid": uuid,
        "sessionId": SESSION_ID,
        "version": VERSION,
        "cwd": "C:/work/repo",
        "timestamp": f"2026-12-05T10:00:{offset:02d}Z",
        "message": {"role": "user", "content": [block]},
    }
    if decision is not None:
        record["permissionDecision"] = {
            "decision": decision,
            "source": "user_temporary",
        }
    return record


class ClaudeFixture:
    def __init__(self, records: list[dict]):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.path = self.dir / "session.jsonl"
        self.path.write_text(
            "\n".join(
                json.dumps(record, ensure_ascii=False) for record in records
            )
            + "\n",
            encoding="utf-8",
        )
        self.records = records

    def load(self) -> dict:
        return cn.parse_session_file(self.path, session_id=SESSION_ID)

    def build(self):
        loaded = self.load()
        return (loaded, *cn.build_claude_turns(loaded))

    def close(self) -> None:
        self.temp.cleanup()


def manifest_for(loaded: dict, stats: dict) -> dict:
    return cn.build_claude_manifest(
        loaded,
        stats,
        {},
        "2026-12-05T10:00:00+08:00",
        runtime_env="names_only",
        runtime_git="missing",
        runtime_git_source="none",
    )


class PureMessageTests(unittest.TestCase):
    def test_multiple_messages_keep_order_and_full_fidelity(self):
        fixture = ClaudeFixture(
            [
                user("u1", "第一条", 0),
                assistant("a1", "m1", [{"type": "text", "text": "第一条回复"}], 1),
                user("u2", "第二条", 2),
                assistant("a2", "m2", [{"type": "text", "text": "第二条回复"}], 3),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        self.assertEqual([turn["role"] for turn in turns], ["user", "assistant", "user", "assistant"])
        self.assertEqual([turn["content"] for turn in turns], ["第一条", "第一条回复", "第二条", "第二条回复"])
        self.assertTrue(all(turn["fidelity"] == "full" for turn in turns))
        self.assertEqual(len({turn["turn_id"] for turn in turns}), 4)
        self.assertEqual(files, {})
        manifest = manifest_for(loaded, stats)
        self.assertEqual(manifest["fidelity"]["layers"]["conversation"]["status"], "full")
        self.assertEqual(manifest["fidelity"]["messages"], "full")
        self.assertEqual(manifest["fidelity"]["system_prompt"], "missing")
        self.assertFalse(limitations)


class ToolPairTests(unittest.TestCase):
    def test_tool_use_pairs_with_tool_result(self):
        fixture = ClaudeFixture(
            [
                user("u1", "读取文件", 0),
                assistant(
                    "a1",
                    "m1",
                    [
                        {"type": "text", "text": "我先读取"},
                        {
                            "type": "tool_use",
                            "id": "toolu_1",
                            "name": "Read",
                            "input": {"file_path": "app.txt"},
                        },
                    ],
                    1,
                ),
                tool_result_user("u2", "toolu_1", "file body", offset=2),
                assistant("a2", "m2", [{"type": "text", "text": "完成"}], 3),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        calls = [call for turn in turns for call in turn["tool_calls"]]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["call_id"], "toolu_1")
        self.assertEqual(call["name"], "Read")
        self.assertEqual(call["status"], "ok")
        self.assertEqual(call["approval"], "user_approved")
        self.assertEqual(call["result_excerpt"], "file body")
        self.assertIsNone(call["result_ref"])
        self.assertEqual(call["result_call_id"], "toolu_1")
        self.assertEqual(stats["tool_calls"], 1)
        self.assertEqual(stats["tool_calls_with_result"], 1)
        self.assertEqual(stats["orphan_tool_results"], 0)
        manifest = manifest_for(loaded, stats)
        layers = manifest["fidelity"]["layers"]
        self.assertEqual(layers["tool_trace"]["status"], "full")
        self.assertEqual(layers["tool_results"]["status"], "full")
        self.assertEqual(layers["approvals"]["status"], "full")
        self.assertEqual(manifest["fidelity"]["tool_calls"], "full")
        self.assertEqual(manifest["fidelity"]["layers"]["conversation"]["status"], "full")

    def test_denied_tool_result_records_denied(self):
        fixture = ClaudeFixture(
            [
                user("u1", "执行命令", 0),
                assistant(
                    "a1",
                    "m1",
                    [{"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {}}],
                    1,
                ),
                tool_result_user(
                    "u2",
                    "toolu_2",
                    "denied",
                    offset=2,
                    decision="reject",
                    is_error=True,
                ),
            ]
        )
        self.addCleanup(fixture.close)
        _, turns, _, stats, _, _ = fixture.build()
        call = turns[1]["tool_calls"][0]
        self.assertEqual(call["approval"], "denied")
        self.assertEqual(call["status"], "error")


class OrphanAndLargeResultTests(unittest.TestCase):
    def test_orphan_tool_result_is_evidence_not_a_turn(self):
        fixture = ClaudeFixture(
            [
                user("u1", "读取", 0),
                assistant(
                    "a1",
                    "m1",
                    [{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {}}],
                    1,
                ),
                tool_result_user("u2", "toolu_missing", "orphan body", offset=2),
                assistant("a2", "m2", [{"type": "text", "text": "结束"}], 3),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        self.assertEqual(stats["orphan_tool_results"], 1)
        self.assertIn(cn.ORPHAN_FILE, files)
        self.assertEqual(turns[1]["tool_calls"][0]["status"], "unknown")
        manifest = manifest_for(loaded, stats)
        self.assertEqual(
            manifest["fidelity"]["layers"]["tool_results"]["status"], "partial"
        )
        self.assertTrue(any("orphan" in line for line in limitations))

    def test_large_tool_result_is_stored_and_excerpt_truncated(self):
        body = "x" * 600_000
        fixture = ClaudeFixture(
            [
                user("u1", "读取大文件", 0),
                assistant(
                    "a1",
                    "m1",
                    [{"type": "tool_use", "id": "toolu_big", "name": "Read", "input": {}}],
                    1,
                ),
                tool_result_user("u2", "toolu_big", body, offset=2),
            ]
        )
        self.addCleanup(fixture.close)
        _, turns, files, stats, _, limitations = fixture.build()
        call = turns[1]["tool_calls"][0]
        self.assertIsNotNone(call["result_ref"])
        self.assertEqual(len(files[call["result_ref"]]), cn.MAX_TOOL_RESULT_BYTES)
        self.assertLessEqual(len(call["result_excerpt"]), cn.TOOL_RESULT_EXCERPT_CHARS + 3)
        self.assertTrue(call["result_excerpt"].endswith("..."))
        self.assertEqual(stats["tool_results_truncated"], 1)
        self.assertTrue(any("512KB" in line for line in limitations))


class UnknownAndCompactionTests(unittest.TestCase):
    def test_unknown_record_and_block_make_conversation_partial(self):
        fixture = ClaudeFixture(
            [
                user("u1", "开始", 0),
                {"type": "mystery-record", "payload": "not-mapped"},
                assistant(
                    "a1",
                    "m1",
                    [
                        {"type": "text", "text": "回复"},
                        {"type": "image", "source": "not-mapped"},
                    ],
                    1,
                ),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        self.assertEqual(stats["unknown_records"], 1)
        self.assertIn("mystery-record", stats["unknown_record_types"])
        self.assertIn("image", stats["unmapped_block_types"])
        manifest = manifest_for(loaded, stats)
        self.assertEqual(
            manifest["fidelity"]["layers"]["conversation"]["status"], "partial"
        )
        self.assertTrue(any("未知记录类型" in line for line in limitations))

    def test_compaction_record_makes_conversation_partial(self):
        fixture = ClaudeFixture(
            [
                user("u1", "开始", 0),
                assistant("a1", "m1", [{"type": "text", "text": "回复"}], 1),
                {"type": "summary", "summary": "compacted"},
                user("u2", "继续", 2),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        self.assertEqual(stats["compression_records"], 1)
        manifest = manifest_for(loaded, stats)
        self.assertEqual(
            manifest["fidelity"]["layers"]["conversation"]["status"], "partial"
        )
        self.assertTrue(any("压缩" in line for line in limitations))


class SidechainTests(unittest.TestCase):
    def test_sidechain_is_preserved_not_flattened(self):
        fixture = ClaudeFixture(
            [
                user("u1", "主会话", 0),
                user(
                    "side1",
                    "子代理秘密内容",
                    1,
                    isSidechain=True,
                ),
                assistant("a1", "m1", [{"type": "text", "text": "主回复"}], 2),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        self.assertEqual(stats["sidechain_records"], 1)
        self.assertNotIn(
            "子代理秘密内容", "\n".join(turn["content"] for turn in turns)
        )
        self.assertIn(cn.SIDECHAIN_FILE, files)
        manifest = manifest_for(loaded, stats)
        self.assertEqual(
            manifest["fidelity"]["layers"]["conversation"]["status"], "partial"
        )
        self.assertTrue(any("sidechain" in line for line in limitations))


class ModelAndIdentityTests(unittest.TestCase):
    def test_mixed_models_are_not_written_as_known(self):
        fixture = ClaudeFixture(
            [
                user("u1", "开始", 0),
                assistant("a1", "m1", [{"type": "text", "text": "A"}], 1, model="model-a"),
                assistant("a2", "m2", [{"type": "text", "text": "B"}], 2, model="model-b"),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        agent = cn.build_claude_agent(loaded, stats)
        self.assertFalse(agent["model"]["known"])
        self.assertEqual(agent["model"]["name"], "mixed")
        manifest = manifest_for(loaded, stats)
        self.assertEqual(manifest["fidelity"]["model"], "unknown")
        self.assertEqual(
            manifest["fidelity"]["layers"]["model"]["status"], "missing"
        )
        self.assertEqual(agent["display_name_source"], "generated")
        self.assertEqual(agent["identity_source"], "generated")
        self.assertIsNone(agent["system_prompt_ref"])
        self.assertEqual(manifest["fidelity"]["system_prompt"], "missing")

    def test_identity_layer_is_source_metadata_only(self):
        fixture = ClaudeFixture(
            [
                user("u1", "开始", 0),
                assistant("a1", "m1", [{"type": "text", "text": "回复"}], 1),
            ]
        )
        self.addCleanup(fixture.close)
        loaded, turns, files, stats, detail, limitations = fixture.build()
        manifest = manifest_for(loaded, stats)
        self.assertEqual(manifest["fidelity"]["identity"], "source_metadata_only")
        self.assertEqual(
            manifest["fidelity"]["layers"]["identity"]["status"],
            "source_metadata_only",
        )


class VersionGateTests(unittest.TestCase):
    def _parse(self, records):
        fixture = ClaudeFixture(records)
        self.addCleanup(fixture.close)
        return cn.parse_session_file(fixture.path, session_id=SESSION_ID)

    def test_unsupported_version_fails_closed(self):
        with self.assertRaises(cn.ClaudeSourceError) as caught:
            self._parse([user("u1", "x"), {"type": "user", "version": "9.9.9"}])
        self.assertEqual(caught.exception.code, "unsupported_version")

    def test_missing_version_fails_closed(self):
        record = user("u1", "x")
        record.pop("version")
        with self.assertRaises(cn.ClaudeSourceError) as caught:
            self._parse([record])
        self.assertEqual(caught.exception.code, "unsupported_layout")

    def test_malformed_json_line_fails_closed(self):
        fixture = ClaudeFixture([user("u1", "x")])
        self.addCleanup(fixture.close)
        with open(fixture.path, "ab") as handle:
            handle.write(b"{bad-json}\n")
        with self.assertRaises(cn.ClaudeSourceError) as caught:
            cn.parse_session_file(fixture.path, session_id=SESSION_ID)
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertEqual(caught.exception.details.get("line"), 2)


class ProbeTests(unittest.TestCase):
    def test_probe_and_evidence_do_not_expose_message_bodies(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp) / "home"
            project = home / "projects" / "session"
            project.mkdir(parents=True)
            session = project / f"{SESSION_ID}.jsonl"
            records = [
                user("u1", "SECRET-USER-BODY-123", 0),
                assistant("a1", "m1", [{"type": "text", "text": "SECRET-ASSISTANT-BODY-456"}], 1),
            ]
            session.write_text(
                "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
                + "\n",
                encoding="utf-8",
            )
            with mock.patch(
                "claude_native.resolve_claude_bin",
                return_value={"found": False, "path": None, "source": "none"},
            ):
                result = cn.probe_claude(home, session_id=SESSION_ID)
            probe = result["probe"]
            self.assertTrue(probe["layout"]["verified"])
            self.assertEqual(probe["session"]["tool_calls"], 0)
            self.assertTrue(probe["source_hashes"]["unchanged"])
            evidence = cn.write_probe_evidence(Path(temp) / "out", result)
            self.assertIn("probe.json", evidence["files"])
            self.assertIn(f"session-{SESSION_ID}.json", evidence["files"])
            combined = "\n".join(
                (Path(temp) / "out" / name).read_text(encoding="utf-8")
                for name in evidence["files"]
            )
            self.assertNotIn("SECRET-USER-BODY-123", combined)
            self.assertNotIn("SECRET-ASSISTANT-BODY-456", combined)

    def test_source_hash_is_unchanged_by_parse(self):
        fixture = ClaudeFixture(
            [
                user("u1", "x", 0),
                assistant("a1", "m1", [{"type": "text", "text": "y"}], 1),
            ]
        )
        self.addCleanup(fixture.close)
        before = fixture.path.read_bytes()
        digest = cn.pc.sha256_bytes(before)
        fixture.load()
        self.assertEqual(fixture.path.read_bytes(), before)
        self.assertEqual(cn.pc.sha256_bytes(fixture.path.read_bytes()), digest)


if __name__ == "__main__":
    unittest.main()
