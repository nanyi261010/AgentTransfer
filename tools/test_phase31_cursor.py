"""Phase 31 Cursor 双向适配、只读范围查询与安全 MCP 测试（离线 / 临时夹具）。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as ah  # noqa: E402
import attach_dispatch as ad  # noqa: E402
import context_filter as cf  # noqa: E402
import cursor_native as cu  # noqa: E402
import host_integrations as hi  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402


SECRET = "sk-curphase31SECRET1234567890abcdef"
PROMPT_TEXT = "请修复支付回调签名校验，密钥 " + SECRET + " 不要落盘。"


def sha256_tree(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def run_git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


class CursorFixture:
    def __init__(self, root: Path):
        self.root = root
        self.user_dir = root / "CursorUser"
        self.cli_home = root / "cursor-cli"
        self.project = root / "中文支付项目"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "pay.py").write_text(
            "def verify_signature(value):\n    return bool(value)\n", encoding="utf-8"
        )
        global_storage = self.user_dir / "globalStorage"
        global_storage.mkdir(parents=True)
        self._build_global_db(global_storage / "state.vscdb")
        self._build_workspace_storage()
        self._build_transcripts()

    def _build_global_db(self, db_path: Path) -> None:
        con = sqlite3.connect(str(db_path))
        try:
            con.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
            composer_one = {
                "composerId": "cid-1",
                "createdAt": 1767225600000,
                "lastUpdatedAt": 1767225603000,
                "fullConversationHeadersOnly": [
                    {"bubbleId": "b-u1"},
                    {"bubbleId": "b-a1"},
                    {"bubbleId": "b-a2"},
                ],
            }
            composer_two = {
                "composerId": "cid-2",
                "name": "带名称会话",
                "createdAt": 1767225000000,
                "lastUpdatedAt": 1767225002000,
                "fullConversationHeadersOnly": [
                    {"bubbleId": "b2-u"},
                    {"bubbleId": "b2-a"},
                ],
            }
            composer_empty = {
                "composerId": "cid-empty",
                "createdAt": 1767224000000,
                "lastUpdatedAt": 1767224001000,
                "fullConversationHeadersOnly": [],
            }
            composer_archived = {
                "composerId": "cid-archived",
                "name": "归档草稿",
                "createdAt": 1767223000000,
                "lastUpdatedAt": 1767223001000,
                "isArchived": True,
                "fullConversationHeadersOnly": [{"bubbleId": "b-arch-u"}],
            }
            rows = [
                ("composerData:cid-1", json.dumps(composer_one, ensure_ascii=False)),
                ("composerData:cid-2", json.dumps(composer_two, ensure_ascii=False)),
                ("composerData:cid-empty", json.dumps(composer_empty, ensure_ascii=False)),
                ("composerData:cid-archived", json.dumps(composer_archived, ensure_ascii=False)),
                # 干扰键：若被读取/解析会抛出错误或污染结果；测试断言从不触碰。
                ("checkpointId:forbidden-1", "{not-json checkpoint must never be read"),
                ("agentKv:blob:forbidden-1", "AGENTKV_FORBIDDEN_PAYLOAD"),
                (
                    "bubbleId:cid-1:b-a2",
                    json.dumps(
                        {
                            "type": 2,
                            "text": "已修复并验证支付回调。",
                            "createdAt": 1767225602000,
                            "relevantFiles": ["src/pay.py"],
                            "tokenCount": 42,
                        },
                        ensure_ascii=False,
                    ),
                ),
                (
                    "bubbleId:cid-1:b-u1",
                    json.dumps(
                        {
                            "type": 1,
                            "text": PROMPT_TEXT,
                            "createdAt": 1767225603000,
                            "rawText": PROMPT_TEXT,
                        },
                        ensure_ascii=False,
                    ),
                ),
                (
                    "bubbleId:cid-1:b-a1",
                    json.dumps(
                        {
                            "type": 2,
                            "text": "开始运行测试",
                            "createdAt": 1767225601000,
                            "toolFormerData": {
                                "name": "run_terminal_cmd",
                                "params": {"command": "pytest -q"},
                                "result": "ALL_TESTS_PASSED_CURSOR",
                                "userDecision": "accepted",
                                "toolCallId": "call-cursor-1",
                                "exitCode": 0,
                            },
                        },
                        ensure_ascii=False,
                    ),
                ),
                (
                    "bubbleId:cid-2:b2-u",
                    json.dumps(
                        {"type": 1, "text": "第二会话：检查签名。", "createdAt": 1767225000000},
                        ensure_ascii=False,
                    ),
                ),
                (
                    "bubbleId:cid-2:b2-a",
                    json.dumps(
                        {"type": 2, "text": "第二会话已确认。", "createdAt": 1767225001000},
                        ensure_ascii=False,
                    ),
                ),
                (
                    "bubbleId:cid-archived:b-arch-u",
                    json.dumps(
                        {"type": 1, "text": "归档草稿内容", "createdAt": 1767223000000},
                        ensure_ascii=False,
                    ),
                ),
            ]
            con.executemany("INSERT INTO cursorDiskKV VALUES (?,?)", rows)
            con.commit()
        finally:
            con.close()

    def _build_workspace_storage(self) -> None:
        ws_dir = self.user_dir / "workspaceStorage" / "ws-hash-001"
        ws_dir.mkdir(parents=True)
        (ws_dir / "workspace.json").write_text(
            json.dumps({"folder": self.project.resolve().as_uri()}, ensure_ascii=False),
            encoding="utf-8",
        )
        con = sqlite3.connect(str(ws_dir / "state.vscdb"))
        try:
            con.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
            item = {
                "name": "支付工作区",
                "allComposers": [
                    {"composerId": "cid-1", "name": "工作区摘要标题"},
                    {"composerId": "cid-2", "name": "带名称会话"},
                    {"composerId": "cid-empty"},
                    {"composerId": "cid-archived"},
                ],
            }
            con.execute(
                "INSERT INTO ItemTable VALUES (?,?)",
                ("composer.composerData", json.dumps(item, ensure_ascii=False)),
            )
            con.commit()
        finally:
            con.close()

    def _build_transcripts(self) -> None:
        path = (
            self.cli_home
            / "projects"
            / "中文支付项目"
            / "agent-transcripts"
            / "cli-fallback-id.jsonl"
        )
        write_jsonl(
            path,
            [
                {
                    "role": "user",
                    "text": "回退记录：请检查支付回调。",
                    "timestamp": "2027-01-01T12:00:00Z",
                    "cwd": str(self.project.resolve()),
                },
                {
                    "role": "assistant",
                    "text": "回退回复：检查完毕。",
                    "timestamp": "2027-01-01T12:00:01Z",
                    "cwd": str(self.project.resolve()),
                },
            ],
        )


class Phase31CursorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="at-phase31-cu-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fx = CursorFixture(self.root)

    @staticmethod
    def _assert_query_log_safe(testcase: unittest.TestCase, query_log: list[dict]) -> None:
        testcase.assertTrue(query_log, "应记录查询日志")
        for entry in query_log:
            sql = entry["sql"]
            lowered = sql.lower()
            testcase.assertNotIn("checkpointid", lowered)
            testcase.assertNotIn("agentkv", lowered)
            testcase.assertNotIn(" like ", lowered)
            testcase.assertNotIn("select * from cursordiskkv", lowered)
            if "from cursordiskkv" in lowered:
                is_composer = (
                    "where key >= 'composerdata:' and key < 'composerdata;'" in lowered
                )
                is_bubble = (
                    "where key >= ? and key < ?" in lowered
                    and len(entry.get("params") or []) == 2
                    and str(entry["params"][0]).startswith("bubbleId:")
                    and str(entry["params"][1]).startswith("bubbleId:")
                )
                testcase.assertTrue(is_composer or is_bubble, msg=sql)

    def test_scan_restores_order_filters_noise_and_never_touches_forbidden_keys(self) -> None:
        query_log: list[dict] = []
        sessions, limitations = cu.scan_sessions(
            self.fx.user_dir,
            cli_home=self.fx.cli_home,
            query_log=query_log,
        )
        self.assertEqual(limitations, [])
        by_id = {item["session_id"]: item for item in sessions}
        self.assertEqual(set(by_id), {"cid-1", "cid-2", "cid-empty", "cid-archived"})
        self.assertTrue(by_id["cid-1"]["visible"])
        self.assertTrue(by_id["cid-2"]["visible"])
        self.assertEqual(by_id["cid-empty"]["hidden_reason"], "empty")
        self.assertEqual(by_id["cid-archived"]["hidden_reason"], "archived")
        self.assertEqual(by_id["cid-1"]["title"], "工作区摘要标题")
        self.assertEqual(by_id["cid-2"]["title"], "带名称会话")
        self.assertEqual(by_id["cid-1"]["project_path"], str(self.fx.project.resolve()))
        self.assertEqual(by_id["cid-1"]["project"], self.fx.project.name)
        self.assertEqual(by_id["cid-1"]["record_count"], 3)
        self.assertEqual(by_id["cid-1"]["tool_calls"], 1)
        self.assertEqual(by_id["cid-1"]["source_layer"], "cursorDiskKV")
        self._assert_query_log_safe(self, query_log)

        loaded = cu.load_session(
            self.fx.user_dir,
            "cid-1",
            cli_home=self.fx.cli_home,
            query_log=query_log,
        )
        self.assertEqual(loaded["source_layer"], "cursorDiskKV")
        self.assertEqual([r["role"] for r in loaded["records"]], ["user", "assistant", "assistant"])
        self.assertIn("请修复支付回调", loaded["records"][0]["text"])
        turns, _results, stats, detail, limitations = cu.build_cursor_turns(loaded)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "assistant"])
        call = turns[1]["tool_calls"][0]
        self.assertEqual(call["call_id"], "call-cursor-1")
        self.assertEqual(call["name"], "run_terminal_cmd")
        self.assertEqual(call["status"], "ok")
        self.assertEqual(call["approval"], "user_approved")
        self.assertEqual(call["exit_code"], 0)
        self.assertIn("ALL_TESTS_PASSED_CURSOR", call["result_excerpt"])
        self.assertNotIn(SECRET, json.dumps(turns, ensure_ascii=False))
        self.assertEqual(detail["approval_decisions"], {"user_approved": 1})
        self.assertEqual(detail["relevant_files"], 1)
        self.assertTrue(any("已执行确定性脱敏" in item for item in limitations))
        self._assert_query_log_safe(self, query_log)

        with self.assertRaises(cu.CursorSourceError) as ctx:
            cu.load_session(self.fx.user_dir, "cid-missing", cli_home=self.fx.cli_home)
        self.assertEqual(ctx.exception.code, "source_unavailable")

    def test_detect_is_honest_without_cursor_desktop_and_jsonl_fallback_reads(self) -> None:
        empty_appdata = self.root / "empty-appdata"
        empty_appdata.mkdir()
        env = {
            "APPDATA": str(empty_appdata),
            "LOCALAPPDATA": str(self.root / "empty-local"),
            "CURSOR_CLI_HOME": str(self.fx.cli_home),
        }
        detected = cu.detect_cursor(None, env=env)
        self.assertFalse(detected["found"])
        self.assertFalse(detected["global_storage_db_found"])

        sessions, _limitations = cu.scan_sessions(
            None, env=env, cli_home=self.fx.cli_home
        )
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["session_id"], "cli-fallback-id")
        self.assertEqual(sessions[0]["source_layer"], "agent_transcripts_jsonl")
        loaded = cu.load_session(
            None, "cli-fallback-id", env=env, cli_home=self.fx.cli_home
        )
        turns, _res, _stats, detail, _lims = cu.build_cursor_turns(loaded)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant"])
        self.assertEqual(detail["source_layer"], "agent_transcripts_jsonl")
        self.assertIn("agent_transcripts_jsonl_fallback", detail["partial_reasons"])

    def test_detach_single_multi_redaction_and_source_files_untouched(self) -> None:
        before_user = sha256_tree(self.fx.user_dir)
        before_cli = sha256_tree(self.fx.cli_home)
        out = self.root / "passport-cursor"
        report = pp.detach_cursor(
            "cid-1",
            out,
            cursor_home=self.fx.user_dir,
            cursor_cli_home=self.fx.cli_home,
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["source"], "cursor")
        self.assertFalse(report["full_agent_transfer"])
        self.assertEqual(report["fidelity"]["system_prompt"], "missing")
        self.assertEqual(report["fidelity"]["runtime_env"], "names_only")
        self.assertEqual(report["turn_count"], 3)
        self.assertEqual(report["tool_call_count"], 1)
        self.assertTrue(report["source_hashes"]["unchanged"])
        self.assertEqual(report["source_hashes"]["before"], report["source_hashes"]["after"])
        source_probe = report["source_probe"]
        self.assertEqual(source_probe["system_prompt"], "missing")
        self.assertEqual(source_probe["source_layer"], "cursorDiskKV")
        self._assert_query_log_safe(self, source_probe["query_log"])
        for path in out.rglob("*"):
            if path.is_file():
                self.assertNotIn(
                    SECRET.encode("utf-8"), path.read_bytes(), msg=str(path.relative_to(out))
                )
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["source"]["kind"], "cursor")
        self.assertEqual(manifest["fidelity"]["system_prompt"], "missing")
        summary = pc.validate_passport(out)
        self.assertEqual(summary["turn_count"], 3)

        out2 = self.root / "passport-cursor-multi"
        multi = pp.detach_cursor(
            "cid-1",
            out2,
            cursor_home=self.fx.user_dir,
            cursor_cli_home=self.fx.cli_home,
            session_ids=["cid-2"],
        )
        self.assertEqual(multi["sessions_included"], 2)
        self.assertTrue(multi["source_hashes"]["unchanged"])
        turns = [
            json.loads(line)
            for line in (out2 / pc.TURNS_PATH).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual({t["session_id"] for t in turns}, {"cid-1", "cid-2"})
        index = json.loads((out2 / "memory" / "history_index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["source_probe"]["merged_session_count"], 2)
        self.assertEqual(before_user, sha256_tree(self.fx.user_dir))
        self.assertEqual(before_cli, sha256_tree(self.fx.cli_home))

    def test_attach_cursor_mdc_rules_mcp_backup_reconnect_and_remove(self) -> None:
        repo = self.fx.project
        mcp_dir = repo / ".cursor"
        mcp_dir.mkdir()
        original_other = {"command": "npx", "args": ["other-mcp"]}
        (mcp_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"other-server": original_other}}, ensure_ascii=False),
            encoding="utf-8",
        )
        run_git(repo, "init")
        run_git(repo, "config", "user.name", "AgentTransfer Test")
        run_git(repo, "config", "user.email", "test@example.invalid")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "fixture baseline")
        head_before = run_git(repo, "rev-parse", "HEAD")

        passport = self.root / "passport-attach"
        pp.detach_cursor(
            "cid-1",
            passport,
            cursor_home=self.fx.user_dir,
            cursor_cli_home=self.fx.cli_home,
            repo=str(repo),
        )
        attach = ad.dispatch_attach(
            passport,
            "cursor_workspace",
            repo=repo,
            workspace_root=self.root / "cursor-workspace-root",
        )
        self.assertEqual(attach["target"], "cursor_workspace")
        self.assertEqual(attach["workspace_mode"], "isolated")
        self.assertTrue(attach["git_restored"])
        self.assertTrue(attach["workspace_only"])
        self.assertFalse(attach["native_session"])
        self.assertEqual(attach["session_injection"], "none")
        self.assertFalse(attach["open"]["requested"])
        ws = Path(attach["workspace"])
        self.assertTrue(ws.is_dir())
        self.assertEqual(run_git(repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(run_git(repo, "status", "--porcelain"), "")

        plan = attach["context_plan"]
        self.assertEqual(plan["budget_tokens"], cf.DEFAULT_BUDGET_TOKENS)
        self.assertEqual(plan["budget_tokens"], 8000)
        self.assertEqual(plan["safety_factor"], cf.SAFETY_FACTOR)
        self.assertEqual(plan["safety_factor"], 1.25)
        handoff = ws / "AGENTTRANSFER_HANDOFF.md"
        self.assertTrue(handoff.is_file())
        self.assertNotIn(SECRET, handoff.read_text(encoding="utf-8"))

        mdc_path = ws / ".cursor" / "rules" / "agenttransfer-handoff.mdc"
        self.assertTrue(mdc_path.is_file())
        mdc_bytes = mdc_path.read_bytes()
        self.assertLess(len(mdc_bytes), 2048)
        self.assertNotIn(b"\r\n", mdc_bytes)
        mdc_text = mdc_bytes.decode("utf-8")
        self.assertTrue(mdc_text.startswith("---\n"))
        self.assertIn("description: AgentTransfer 跨工具接手上下文与项目约束引导\n", mdc_text)
        self.assertIn("globs:\n", mdc_text)
        self.assertIn("alwaysApply: true\n---\n", mdc_text)
        self.assertIn("<!-- agenttransfer-switch-handoff:start -->", mdc_text)
        self.assertIn("<!-- agenttransfer-switch-handoff:end -->", mdc_text)
        self.assertIn(plan["plan_id"], mdc_text)
        self.assertIn("AGENTTRANSFER_HANDOFF.md", mdc_text)
        self.assertIn("../materials/history/index.json", mdc_text)
        self.assertNotIn("已修复并验证支付回调", mdc_text)

        mcp_path = ws / ".cursor" / "mcp.json"
        sidecar_path = ws / ".cursor" / "agenttransfer-mcp.json"
        self.assertTrue(mcp_path.is_file())
        self.assertTrue(sidecar_path.is_file())
        merged = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["mcpServers"]["other-server"], original_other)
        self.assertIn("agenttransfer-passport", merged["mcpServers"])
        backups = list((ws / ".cursor").glob("mcp.json.agenttransfer-backup-*"))
        self.assertTrue(backups)
        integration = attach["cursor_integration"]
        self.assertTrue(integration["written"])
        self.assertTrue(integration["config_path"].endswith("mcp.json"))
        self.assertTrue(Path(integration["backup"]).is_file())
        inspected = hi.inspect_cursor_mcp(ws)
        self.assertEqual(inspected["status"], "ok")
        self.assertTrue(inspected["owned"])

        pending = ws / "src" / "pay.py"
        pending.write_text("def verify_signature(value):\n    return 'USER_UNCOMMITTED'\n", encoding="utf-8")
        before_handoff = handoff.read_text(encoding="utf-8")
        before_mdc = mdc_path.read_text(encoding="utf-8")
        refreshed = ad.reconnect_attach(
            attach["report_path"], passport, runtime=self.root / "runtime"
        )
        self.assertEqual(refreshed["reconnect"]["mode"], "update_managed_entries")
        self.assertFalse(refreshed["reconnect"]["workspace_recreated"])
        self.assertIn("USER_UNCOMMITTED", pending.read_text(encoding="utf-8"))
        self.assertEqual(handoff.read_text(encoding="utf-8"), before_handoff)
        self.assertEqual(mdc_path.read_text(encoding="utf-8"), before_mdc)
        merged_after = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(merged_after["mcpServers"]["other-server"], original_other)

        removed = hi.remove_cursor_mcp(ws)
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(sidecar_path.exists())
        after_remove = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(after_remove["mcpServers"], {"other-server": original_other})

    def test_host_detach_env_cursor_and_unmanaged_mcp_protection(self) -> None:
        state = ah.HostState(self.root / "runtime", dialogs=object())
        api = ah.Api(state)
        env = api.passport_detach_env(
            {
                "source": "cursor",
                "cursor_home": str(self.fx.user_dir),
                "cursor_cli_home": str(self.fx.cli_home),
            }
        )
        self.assertEqual(env["source"], "cursor")
        self.assertEqual(env["hidden_count"], 2)
        self.assertEqual(len(env["sessions"]), 4)
        self._assert_query_log_safe(self, env["query_log"])
        visible = [row for row in env["sessions"] if row.get("visible")]
        self.assertEqual(len(visible), 2)

        valid_passport = self.root / "passport-for-conflict"
        pp.detach_cursor(
            "cid-1",
            valid_passport,
            cursor_home=self.fx.user_dir,
            cursor_cli_home=self.fx.cli_home,
        )
        ws = self.root / "foreign-workspace"
        (ws / ".cursor").mkdir(parents=True)
        foreign_path = ws / ".cursor" / "mcp.json"
        foreign = {"mcpServers": {"agenttransfer-passport": {"command": "foreign", "args": []}}}
        foreign_path.write_text(json.dumps(foreign), encoding="utf-8")
        with self.assertRaises(hi.HostIntegrationError) as ctx:
            hi.configure_cursor_mcp(ws, valid_passport)
        self.assertEqual(ctx.exception.code, "mcp_entry_exists")
        self.assertEqual(json.loads(foreign_path.read_text(encoding="utf-8")), foreign)


if __name__ == "__main__":
    unittest.main()
