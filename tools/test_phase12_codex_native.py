"""Phase 12 tests: experimental Codex native thread hydration.

No test starts a real app-server, creates a real thread, or sends a message.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import codex_native as cn  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

NOW = "2026-12-03T10:00:00+08:00"


def _turn(turn_id, ordinal, role, content, tool_calls=None):
    return {
        "turn_id": turn_id,
        "ordinal": ordinal,
        "source_id": "codex",
        "session_id": "session-1",
        "role": role,
        "created_at": NOW,
        "content": content,
        "tool_calls": tool_calls or [],
        "native_ref": {"kind": "native_id", "value": "item-" + turn_id},
        "fidelity": "full",
    }


def _call(call_id, name, arguments=None, **extra):
    call = {
        "call_id": call_id,
        "name": name,
        "arguments": arguments or {},
        "status": "ok",
        "approval": "unknown",
    }
    call.update(extra)
    return call


def _write_passport(root: Path, *, with_system_prompt=True) -> Path:
    for directory in ("session", "memory", "runtime", "policy", "project"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    turns = [
        _turn("T-0001", 1, "user", "hello"),
        _turn("T-0002", 2, "assistant", "world"),
        _turn(
            "T-0003",
            3,
            "tool",
            "",
            [_call("call-1", "commandExecution", {"command": "pytest"}, result_ref="session/tool_results/result.txt", result_source="rollout.function_call_output")],
        ),
        _turn(
            "T-0004",
            4,
            "tool",
            "",
            [_call("call-2", "mcpToolCall", {"tool": "echo"}, result_excerpt="mcp result")],
        ),
        _turn(
            "T-0005",
            5,
            "tool",
            "",
            [_call("call-3", "fileChange", {"changes": []})],
        ),
    ]
    pc.write_jsonl_atomic(root / pc.TURNS_PATH, turns)
    pc.write_text_atomic(root / "session/tool_results/result.txt", "full command output\n")

    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-test-0001",
        "created_at": NOW,
        "source": {"kind": "codex", "tool": "codex", "product": "Codex", "version": "0.155.0"},
        "fidelity": {
            "identity": "source",
            "messages": "full",
            "tool_calls": "full",
            "runtime_git": "missing",
            "runtime_env": "missing",
            "system_prompt": "full" if with_system_prompt else "missing",
            "model": "known",
        },
        "checksums": {},
    }
    pc.write_json_atomic(root / "manifest.json", manifest)

    agent = {
        "agent_id": "agent-test",
        "display_name": "Test Agent",
        "display_name_source": "source_title",
        "role": "assistant",
        "goals": [],
        "source_host": {"tool": "codex", "product": "Codex", "version": "0.155.0"},
        "model": {"provider": "openai", "name": "gpt-5", "known": True},
        "system_prompt_ref": "memory/system_prompt.md" if with_system_prompt else None,
        "capabilities": [],
        "identity_source": "source",
    }
    pc.write_json_atomic(root / "agent.json", agent)

    if with_system_prompt:
        pc.write_text_atomic(root / "memory/system_prompt.md", "BASE INSTRUCTIONS\n")
    pc.write_json_atomic(
        root / "memory/task.json",
        {
            "status": "available",
            "task": {
                "title": "Fix booking",
                "status": "in_progress",
                "completed": ["a"],
                "remaining": ["b"],
                "allowed_paths": ["app/"],
                "frozen_tests": ["tests/test_booking_limits.py"],
                "open_questions": [],
                "verification": {"commands": [{"command": "pytest", "expected": "pass"}]},
            },
        },
    )
    pc.write_json_atomic(
        root / "memory/decisions.json",
        {
            "status": "available",
            "rules": [
                {
                    "rule_id": "R1",
                    "status": "active",
                    "statement": "Do not edit frozen tests",
                    "evidence_refs": [
                        {
                            "evidence_id": "E1",
                            "source_id": "codex",
                            "session_id": "session-1",
                            "message_id": "m1",
                        }
                    ],
                },
                {
                    "rule_id": "R2",
                    "status": "abandoned",
                    "statement": "Old rule",
                    "evidence_refs": [],
                },
            ],
        },
    )
    pc.write_json_atomic(
        root / "runtime/dependencies.json",
        {"status": "available", "file_count": 1, "ecosystems": ["python"]},
    )
    return root


class FakeClient:
    def __init__(self, *, fail_inject=False, **kwargs):
        self.calls = []
        self.fail_inject = fail_inject
        self.closed = False
        self.started = False
        self.initialized = False

    def start(self):
        self.started = True

    def initialize(self):
        self.initialized = True

    def request(self, method, params=None, *, timeout=None):
        self.calls.append((method, params))
        if method == "thread/start":
            return {"thread": {"id": "thread-new-1"}}
        if method == "thread/inject_items":
            if self.fail_inject:
                raise cn.CodexNativeError("app_server_error", "inject failed")
            return {}
        if method == "thread/items/list":
            return {"data": [], "nextCursor": None}
        raise AssertionError("unexpected method: " + method)

    def close(self):
        self.closed = True


class CodexNativePlanTests(unittest.TestCase):
    def test_build_plan_maps_messages_and_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            plan = cn.build_plan(
                root,
                Path(tmp),
                pc.read_json(root / "manifest.json"),
                pc.read_json(root / "agent.json"),
            )
        self.assertEqual(plan["source_session_id"], "session-1")
        # Phase 29 contract: source system prompt is archived only, never reused as baseInstructions.
        self.assertEqual(plan["base_instructions"]["status"], "archived_only")
        self.assertEqual(plan["base_instructions"]["sha256"], pc.sha256_bytes(b"BASE INSTRUCTIONS\n"))
        self.assertFalse(plan["base_instructions"]["used_as_base_instructions"])
        # Only visible selected dialogue becomes startup items; old tool calls stay archived/queryable.
        self.assertEqual(plan["item_counts"], {"message": 2, "function_call": 0, "function_call_output": 0})
        self.assertEqual(plan["item_count"], 2)
        self.assertIn("tool_record_archived", plan["skipped"])
        self.assertTrue(plan["base_instructions"]["archived"])
        types = [item["type"] for item in plan["items"]]
        self.assertEqual(types, ["message", "message"])
        self.assertNotIn("baseInstructions", plan["thread_start"])
        archived = plan["context_plan"]["counts"]["archived_records"]
        self.assertGreaterEqual(archived, 3)
        dev = plan["thread_start"]["developerInstructions"]
        self.assertIn("Fix booking", dev)
        self.assertIn("Do not edit frozen tests", dev)
        self.assertIn("Old rule", dev)
        self.assertIn("Evidence coordinates", dev)
        self.assertIn("历史边界", dev)
        self.assertNotIn("hello", dev)
        self.assertLessEqual(plan["context_plan"]["budgeted_tokens"], plan["context_plan"]["budget_tokens"])

    def test_missing_system_prompt_is_reported_not_invented(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport", with_system_prompt=False)
            plan = cn.build_plan(
                root,
                Path(tmp),
                pc.read_json(root / "manifest.json"),
                pc.read_json(root / "agent.json"),
            )
        self.assertEqual(plan["base_instructions"]["status"], "missing")
        self.assertNotIn("baseInstructions", plan["thread_start"])
        self.assertIn("base_instructions_missing", plan["warnings"])

    def test_empty_history_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            pc.write_jsonl_atomic(root / pc.TURNS_PATH, [])
            with self.assertRaises(cn.CodexNativeError) as ctx:
                cn.build_plan(
                    root,
                    Path(tmp),
                    pc.read_json(root / "manifest.json"),
                    pc.read_json(root / "agent.json"),
                )
        self.assertIn(ctx.exception.code, ("no_usable_content", "no_history_items"))
        self.assertIn("materials", str(ctx.exception.details.get("suggestion", "")))

    def test_resolve_codex_bin_rejects_cmd_launcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = Path(tmp) / "codex.cmd"
            launcher.write_text("@echo off\n", encoding="utf-8")
            with self.assertRaises(cn.CodexNativeError) as ctx:
                cn.resolve_codex_bin(launcher)
        self.assertEqual(ctx.exception.code, "codex_bin_not_executable")


class CodexNativeExecutionTests(unittest.TestCase):
    def _plan(self, tmp):
        root = _write_passport(Path(tmp) / "passport")
        return cn.build_plan(
            root,
            Path(tmp),
            pc.read_json(root / "manifest.json"),
            pc.read_json(root / "agent.json"),
        )

    def test_execute_plan_only_starts_thread_and_injects_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            client = FakeClient()
            result = cn.execute_plan(plan, client)
        self.assertEqual(result["thread_id"], "thread-new-1")
        self.assertEqual(result["injected_items"], plan["item_count"])
        methods = [method for method, _ in client.calls]
        self.assertEqual(methods, ["thread/start", "thread/inject_items"])
        self.assertNotIn("turn/start", methods)
        start_params = client.calls[0][1]
        self.assertEqual(start_params["cwd"], str(Path(tmp).resolve()))
        self.assertNotIn("baseInstructions", start_params)
        self.assertIn("developerInstructions", start_params)
        self.assertEqual(plan["base_instructions"]["status"], "archived_only")

    def test_inject_failure_reports_created_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            client = FakeClient(fail_inject=True)
            with self.assertRaises(cn.CodexNativeError) as ctx:
                cn.execute_plan(plan, client)
        self.assertEqual(ctx.exception.code, "inject_items_failed")
        self.assertEqual(ctx.exception.details["thread_id"], "thread-new-1")
        self.assertEqual(ctx.exception.details["injected_items"], 0)

    def test_attach_dry_run_writes_report_without_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            out = Path(tmp) / "report"
            report = passport_cli.attach_codex_thread(
                root, Path(tmp), out=out, dry_run=True
            )
            saved = json.loads((out / "attach-report.json").read_text(encoding="utf-8"))
        self.assertFalse(report["native_session"])
        self.assertFalse(report["native_session_created"])
        self.assertEqual(report["session_injection"], "none")
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["injection"]["injected"], 0)
        self.assertFalse(report["full_agent_transfer"])
        self.assertTrue(any("dry_run" == warning for warning in report["warnings"]))
        self.assertEqual(saved["attach_id"], report["attach_id"])

    def test_attach_with_fake_client_creates_new_thread_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            with mock.patch("codex_native.CodexAppServerClient", FakeClient):
                report = passport_cli.attach_codex_thread(root, Path(tmp))
        self.assertTrue(report["native_session_created"])
        self.assertEqual(report["session_injection"], "new_thread_items")
        self.assertEqual(report["native_thread"]["thread_id"], "thread-new-1")
        self.assertEqual(report["injection"]["injected"], report["injection"]["item_count"])
        self.assertFalse(report["full_agent_transfer"])
        self.assertIn("native_session_not_resumed", report["warnings"])
        self.assertIn("new_native_thread_only", report["warnings"])
        self.assertNotIn("turn/start", report["injection"]["method"])


if __name__ == "__main__":
    unittest.main()
