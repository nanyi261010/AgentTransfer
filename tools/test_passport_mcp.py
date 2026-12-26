"""Tests for the read-only Passport MCP bridge (phase 14)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_mcp as mcp  # noqa: E402
import passport_common as pc  # noqa: E402
import test_phase12_codex_native as fixture  # noqa: E402


def _fixture(root: Path) -> Path:
    passport = fixture._write_passport(root)
    pc.write_json_atomic(
        passport / "memory/evidence.json",
        {
            "status": "available",
            "counts": {"evidence_ids": 1, "rule_refs": 1},
            "evidence": [
                {
                    "evidence_id": "E1",
                    "source_id": "codex",
                    "session_id": "session-1",
                    "message_id": "m1",
                    "quote": "Do not edit frozen tests",
                    "rule_ids": ["R1"],
                }
            ],
        },
    )
    pc.write_json_atomic(
        passport / "runtime/env.json",
        {
            "status": "available",
            "variables": [
                {"name": "PATH", "set": True, "value": "SECRET-VALUE"},
                {"name": "HOME", "set": False},
            ],
        },
    )
    pc.write_json_atomic(
        passport / "runtime/git/baseline.json",
        {
            "status": "available",
            "head": "abc123",
            "branch": "main",
            "diff": "x" * 5000,
        },
    )
    return passport


class PassportToolsTests(unittest.TestCase):
    def test_manifest_task_and_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            tools = mcp.PassportTools(root)
            manifest = tools.get_manifest()
            task = tools.get_task()
            search = tools.search_messages("hello")
        self.assertEqual(manifest["manifest"]["passport_id"], "ap-test-0001")
        self.assertEqual(task["task"]["task"]["title"], "Fix booking")
        self.assertEqual(search["total"], 1)
        self.assertEqual(search["matches"][0]["turn_id"], "T-0001")

    def test_list_and_get_turn_with_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            tools = mcp.PassportTools(root)
            page = tools.list_turns(limit=2, include_preview=True)
            turn = tools.get_turn("T-0003", include_tool_results=True)
        self.assertEqual(page["total"], 5)
        self.assertEqual(len(page["turns"]), 2)
        self.assertEqual(turn["tool_calls"][0]["call_id"], "call-1")
        self.assertEqual(turn["tool_calls"][0]["result_text"], "full command output\n")
        self.assertFalse(turn["tool_calls"][0]["result_text_truncated"])

    def test_tool_call_rules_evidence_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            tools = mcp.PassportTools(root)
            call = tools.get_tool_call("call-2")
            rules = tools.get_rules()
            evidence = tools.get_evidence(evidence_id="E1")
            runtime = tools.get_runtime()
        self.assertEqual(call["name"], "mcpToolCall")
        self.assertEqual(call["result_excerpt"], "mcp result")
        self.assertEqual(rules["decisions"]["rules"][0]["rule_id"], "R1")
        self.assertEqual(evidence["total"], 1)
        self.assertEqual(evidence["evidence"][0]["evidence_id"], "E1")
        env_values = runtime["env"]["variables"]
        self.assertNotIn("value", env_values[0])
        self.assertEqual(runtime["git"]["diff"]["omitted"], True)

    def test_read_file_path_safety_and_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            tools = mcp.PassportTools(root, max_bytes=10)
            text = tools.read_file("memory/system_prompt.md")
            with self.assertRaises(mcp.PassportMcpError) as traversal:
                tools.read_file("../manifest.json")
            with self.assertRaises(mcp.PassportMcpError) as absolute:
                tools.read_file("C:/Windows/win.ini")
        self.assertTrue(text["truncated"])
        self.assertEqual(traversal.exception.code, "unsafe_path")
        self.assertEqual(absolute.exception.code, "unsafe_path")

    def test_unknown_tool_and_missing_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            tools = mcp.PassportTools(root)
            with self.assertRaises(mcp.PassportMcpError) as unknown:
                tools.call("passport_does_not_exist", {})
            with self.assertRaises(mcp.PassportMcpError) as missing:
                tools.get_turn("missing")
        self.assertEqual(unknown.exception.code, "unknown_tool")
        self.assertEqual(missing.exception.code, "turn_not_found")


class McpProtocolTests(unittest.TestCase):
    def _run(self, passport: Path, requests: list[dict]) -> tuple[list[dict], str]:
        payload = "\n".join(json.dumps(item, ensure_ascii=False) for item in requests) + "\n"
        proc = subprocess.run(
            [
                sys.executable,
                str(TOOLS / "passport_mcp.py"),
                "--passport",
                str(passport),
            ],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        return responses, proc.stderr

    def test_initialize_list_and_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            responses, stderr = self._run(
                root,
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
                    },
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "passport_get_manifest", "arguments": {}},
                    },
                    {"jsonrpc": "2.0", "id": 4, "method": "ping"},
                    {"jsonrpc": "2.0", "id": 5, "method": "unknown/method"},
                ],
            )
        by_id = {item["id"]: item for item in responses}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agenttransfer-passport")
        tool_names = [tool["name"] for tool in by_id[2]["result"]["tools"]]
        self.assertIn("passport_get_manifest", tool_names)
        self.assertIn("passport_read_file", tool_names)
        text = by_id[3]["result"]["content"][0]["text"]
        self.assertIn("ap-test-0001", text)
        self.assertEqual(by_id[4]["result"], {})
        self.assertEqual(by_id[5]["error"]["code"], -32601)
        self.assertIn("serving", stderr)

    def test_prompts_list_and_get(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            responses, _ = self._run(
                root,
                [
                    {"jsonrpc": "2.0", "id": 1, "method": "prompts/list"},
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "prompts/get",
                        "params": {"name": "resume_passport_session"},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "prompts/get",
                        "params": {"name": "missing"},
                    },
                ],
            )
        by_id = {item["id"]: item for item in responses}
        self.assertEqual(by_id[1]["result"]["prompts"][0]["name"], "resume_passport_session")
        text = by_id[2]["result"]["messages"][0]["content"]["text"]
        self.assertIn("passport_get_manifest", text)
        self.assertIn("passport_get_task", text)
        self.assertEqual(by_id[3]["error"]["code"], -32602)

    def test_tool_error_is_a_tool_result_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            responses, _ = self._run(
                root,
                [
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "passport_get_turn", "arguments": {"turn_id": "missing"}},
                    }
                ],
            )
        result = responses[0]["result"]
        self.assertTrue(result["isError"])
        self.assertIn("turn_not_found", result["content"][0]["text"])


def _run_mcp(
    args: list[str],
    input_text: str = "",
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / "passport_mcp.py"), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
    )


class PassportResolutionTests(unittest.TestCase):
    def test_check_reports_ok_for_valid_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            proc = _run_mcp(["--passport", str(root), "--check"])
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["resolved_from"], "argument")
        self.assertEqual(payload["server_version"], "0.1.2")
        self.assertEqual(payload["missing_required"], [])

    def test_check_missing_argument_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing"
            proc = _run_mcp(["--passport", str(missing), "--check"])
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "passport_unresolvable")
        self.assertIn("argument_missing", payload["errors"])

    def test_check_rejects_incomplete_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "partial"
            root.mkdir()
            (root / "manifest.json").write_text("{}", encoding="utf-8")
            proc = _run_mcp(["--passport", str(root), "--check"])
        payload = json.loads(proc.stdout.strip())
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(payload["ok"])
        self.assertIn("agent.json", payload["missing_required"])
        self.assertIn("session/turns.jsonl", payload["missing_required"])

    def test_registry_fallback_after_passport_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp) / "passport")
            registry = Path(tmp) / "registry.json"
            recorded = pc.record_passport_location(root, "ap-test-0001", registry)
            self.assertEqual(recorded["status"], "recorded")
            moved = Path(tmp) / "moved-passport"
            root.rename(moved)
            # Reopening the moved passport in the desktop app updates the index.
            reopened = pc.record_passport_location(moved, "ap-test-0001", registry)
            self.assertEqual(reopened["status"], "recorded")
            env = os.environ.copy()
            env["AGENTTRANSFER_REGISTRY"] = str(registry)
            request = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
                }
            ) + "\n"
            proc = _run_mcp(
                ["--passport", str(root), "--passport-id", "ap-test-0001"],
                input_text=request,
                env=env,
            )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "agenttransfer-passport")
        self.assertIn("fallback via registry", proc.stderr)
        self.assertIn(str(moved.resolve()), proc.stderr)

    def test_registry_stale_path_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp) / "passport")
            registry = Path(tmp) / "registry.json"
            pc.record_passport_location(root, "ap-test-0001", registry)
            shutil_target = Path(tmp) / "moved-passport"
            root.rename(shutil_target)
            env = os.environ.copy()
            env["AGENTTRANSFER_REGISTRY"] = str(registry)
            proc = _run_mcp(
                ["--passport", str(root), "--passport-id", "ap-test-0001"],
                env=env,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("no usable passport", proc.stderr)


class DesktopAppMcpModeTests(unittest.TestCase):
    def test_desktop_app_dispatches_mcp_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _fixture(Path(tmp))
            payload = "\n".join(
                [
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "initialize",
                            "params": {"protocolVersion": "2024-11-05", "capabilities": {}},
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {"name": "passport_get_manifest", "arguments": {}},
                        }
                    ),
                ]
            ) + "\n"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(TOOLS / "desktop_app.py"),
                    "--mcp",
                    "--passport",
                    str(root),
                ],
                input=payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        by_id = {item["id"]: item for item in responses}
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "agenttransfer-passport")
        self.assertIn("ap-test-0001", by_id[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
