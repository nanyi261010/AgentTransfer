"""Tests for making AgentTransfer-created Codex threads visible in Codex Desktop.

Real app-server coverage is gated by AGENTTRANSFER_CODEX_DESKTOP_ACCEPTANCE=1.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import codex_native as cn  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

NOW = "2026-12-19T10:00:00+08:00"
GATED = os.environ.get("AGENTTRANSFER_CODEX_DESKTOP_ACCEPTANCE") == "1"
THREAD_ID = "01900000-0000-7000-8000-000000000001"


def _write_passport(root: Path) -> Path:
    for directory in ("session", "memory", "runtime", "policy", "project"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    turns = [
        {
            "turn_id": "T-0001",
            "ordinal": 1,
            "source_id": "codex",
            "session_id": "session-1",
            "role": "user",
            "created_at": NOW,
            "content": "请继续修复登录问题",
            "tool_calls": [],
            "native_ref": {"kind": "native_id", "value": "item-1"},
            "fidelity": "full",
        },
        {
            "turn_id": "T-0002",
            "ordinal": 2,
            "source_id": "codex",
            "session_id": "session-1",
            "role": "assistant",
            "created_at": NOW,
            "content": "好的，我先检查代码。",
            "tool_calls": [],
            "native_ref": {"kind": "native_id", "value": "item-2"},
            "fidelity": "full",
        },
    ]
    pc.write_jsonl_atomic(root / pc.TURNS_PATH, turns)
    pc.write_json_atomic(
        root / "manifest.json",
        {
            "passport_version": pc.PASSPORT_VERSION,
            "passport_id": "ap-desktop-0001",
            "created_at": NOW,
            "source": {"kind": "codex", "tool": "codex", "product": "Codex", "version": "0.179.0"},
            "fidelity": {
                "identity": "source",
                "messages": "full",
                "tool_calls": "full",
                "runtime_git": "missing",
                "runtime_env": "missing",
                "system_prompt": "full",
                "model": "known",
            },
            "checksums": {},
        },
    )
    pc.write_json_atomic(
        root / "agent.json",
        {
            "agent_id": "agent-desktop-test",
            "display_name": "登录问题修复会话",
            "display_name_source": "source_title",
            "role": "assistant",
            "goals": [],
            "source_host": {"tool": "codex", "product": "Codex", "version": "0.179.0"},
            "model": {"provider": "openai", "name": "gpt-5", "known": True},
            "system_prompt_ref": "memory/system_prompt.md",
            "capabilities": [],
            "identity_source": "source",
        },
    )
    pc.write_text_atomic(root / "memory/system_prompt.md", "BASE INSTRUCTIONS\n")
    return root


class DesktopFakeClient:
    supports_desktop_metadata = True

    def __init__(self, *, fail_method=None, listed=True, **kwargs):
        self.calls = []
        self.fail_method = fail_method
        self.listed = listed
        self.closed = False

    def start(self):
        pass

    def initialize(self):
        pass

    def request(self, method, params=None, *, timeout=None):
        self.calls.append((method, params))
        if method == self.fail_method:
            raise cn.CodexNativeError("app_server_error", "failed: " + method)
        if method == "thread/start":
            return {"thread": {"id": THREAD_ID}}
        if method == "thread/inject_items":
            return {}
        if method == "thread/items/list":
            return {"data": [], "nextCursor": None}
        if method == "thread/name/set":
            return {}
        if method == "thread/goal/set":
            return {}
        if method == "thread/goal/clear":
            return {}
        if method == "thread/list":
            data = [{"id": THREAD_ID, "name": params.get("name")}] if self.listed else []
            return {"data": data, "nextCursor": None}
        raise AssertionError("unexpected method: " + method)

    def close(self):
        self.closed = True


class DesktopVisibilityUnitTests(unittest.TestCase):
    def test_build_labels_uses_handoff_title_and_honest_preview(self):
        labels = cn.build_desktop_thread_labels(
            {"display_name": "登录问题修复会话"},
            {"passport_id": "ap-1"},
            injected_items=7,
            item_count=7,
        )
        self.assertEqual(labels["name"], "AgentTransfer 接手 · 登录问题修复会话")
        self.assertIn("7/7", labels["preview"])
        self.assertIn("新线程", labels["preview"])
        self.assertIn("未恢复原会话", labels["preview"])

    def test_labels_truncate_long_source_title(self):
        labels = cn.build_desktop_thread_labels(
            {"display_name": "长" * 100},
            {"passport_id": "ap-1"},
            injected_items=1,
            item_count=1,
        )
        self.assertLessEqual(len(labels["name"]), 120)
        self.assertTrue(labels["name"].startswith("AgentTransfer 接手 · "))
        self.assertTrue(labels["name"].endswith("…"))

    def test_make_thread_desktop_visible_uses_paused_goal_then_clears(self):
        client = DesktopFakeClient()
        result = cn.make_thread_desktop_visible(
            client,
            THREAD_ID,
            name="AgentTransfer 接手 · 测试",
            preview="AgentTransfer 接手：已注入 2/2 项历史（新线程，未恢复原会话）",
        )
        self.assertTrue(result["name_set"])
        self.assertTrue(result["preview_set"])
        self.assertTrue(result["goal_cleared"])
        self.assertTrue(result["listed"])
        self.assertEqual(result["errors"], [])
        methods = [method for method, _ in client.calls]
        self.assertEqual(
            methods,
            ["thread/name/set", "thread/goal/set", "thread/goal/clear", "thread/list"],
        )
        self.assertNotIn("turn/start", methods)
        goal_params = client.calls[1][1]
        self.assertEqual(goal_params["status"], "paused")
        self.assertNotIn("turn/start", json.dumps(client.calls, ensure_ascii=False))

    def test_make_thread_desktop_visible_reports_partial_failure(self):
        client = DesktopFakeClient(fail_method="thread/goal/set")
        result = cn.make_thread_desktop_visible(
            client, THREAD_ID, name="标题", preview="预览"
        )
        self.assertTrue(result["name_set"])
        self.assertFalse(result["preview_set"])
        self.assertIn("thread/goal/set", [item["step"] for item in result["errors"]])
        methods = [method for method, _ in client.calls]
        self.assertNotIn("thread/goal/clear", methods)

    def test_attach_records_desktop_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            with mock.patch("codex_native.CodexAppServerClient", DesktopFakeClient):
                report = passport_cli.attach_codex_thread(root, Path(tmp))
        thread = report["native_thread"]
        self.assertEqual(thread["name"], "AgentTransfer 接手 · 登录问题修复会话")
        self.assertTrue(thread["desktop"]["listed"])
        self.assertTrue(thread["desktop"]["preview_set"])
        self.assertNotIn("codex_desktop_visibility_unverified", report["warnings"])
        self.assertNotIn("codex_desktop_metadata_partial", report["warnings"])

    def test_plan_thread_start_marks_user_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_passport(Path(tmp) / "passport")
            plan = cn.build_plan(
                root,
                Path(tmp),
                pc.read_json(root / "manifest.json"),
                pc.read_json(root / "agent.json"),
            )
        self.assertEqual(plan["thread_start"]["threadSource"], "user")
        self.assertFalse(plan["thread_start"]["ephemeral"])

    def test_open_codex_thread_route_validates_uuid(self):
        with self.assertRaises(host.HostError):
            host.Api.unified_open_codex_thread(object(), {"thread_id": "not-a-uuid"})
        with mock.patch("agenttransfer_host.os.startfile") as startfile:
            result = host.Api.unified_open_codex_thread(object(), {"thread_id": THREAD_ID})
        startfile.assert_called_once_with(f"codex://threads/{THREAD_ID}")
        self.assertEqual(result["opened"], f"codex://threads/{THREAD_ID}")

    def test_resolve_codex_bin_rejects_missing_explicit_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "not-a-real-codex.exe"
            with self.assertRaises(cn.CodexNativeError) as ctx:
                cn.resolve_codex_bin(missing)
        self.assertEqual(ctx.exception.code, "codex_bin_not_found")

    def test_resolve_codex_bin_prefers_desktop_package_over_npm(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop = Path(tmp) / "codex.exe"
            desktop.write_bytes(b"MZ")
            with mock.patch.object(cn, "_desktop_codex_exe", return_value=desktop), mock.patch.object(
                cn.shutil, "which", return_value=None
            ), mock.patch.object(cn, "_npm_codex_exe", return_value=None), mock.patch.dict(
                os.environ, {"CODEX_BIN": ""}, clear=False
            ):
                self.assertEqual(cn.resolve_codex_bin(), desktop.resolve())


@unittest.skipUnless(GATED, "set AGENTTRANSFER_CODEX_DESKTOP_ACCEPTANCE=1 to run")
class CodexDesktopAcceptanceTests(unittest.TestCase):
    def test_real_attach_is_listed_by_desktop_state_db_query(self):
        codex_home = Path.home() / ".codex"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = tmp_path / "codex-home"
            home.mkdir()
            for name in ("config.toml", "auth.json"):
                source = codex_home / name
                if source.is_file():
                    shutil.copy2(source, home / name)
            root = _write_passport(tmp_path / "passport")
            repo = tmp_path / "repo"
            repo.mkdir()
            report = passport_cli.attach_codex_thread(root, repo, codex_home=home)
            thread = report["native_thread"]
            self.assertTrue(thread["created"])
            self.assertTrue(thread["desktop"]["listed"], json.dumps(thread, ensure_ascii=False))
            self.assertTrue(thread["desktop"]["goal_cleared"])


if __name__ == "__main__":
    unittest.main()
