"""Phase 31 Antigravity 双向适配与五端 UI 契约测试（离线 / 临时夹具）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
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
import antigravity_native as ag  # noqa: E402
import attach_dispatch as ad  # noqa: E402
import context_filter as cf  # noqa: E402
import host_integrations as hi  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402


SECRET = "sk-agphase31SECRET1234567890abcdef"
PROMPT_TEXT = "请修复登录回调问题并保留中文项目上下文，密钥 " + SECRET + " 不要写入交接包。"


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


class AntigravityFixture:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "ag-home"
        self.project = root / "中文登录项目"
        self.project.mkdir(parents=True)
        (self.project / "src").mkdir()
        (self.project / "src" / "login.py").write_text("def login():\n    return True\n", encoding="utf-8")
        self.home.mkdir(parents=True)
        self._build_db()
        self._build_transcripts()

    def transcript_dir(self, cid: str) -> Path:
        path = self.home / "brain" / cid / ".system_generated" / "logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _build_db(self) -> None:
        db = self.home / "conversation_summaries.db"
        con = sqlite3.connect(str(db))
        try:
            con.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    preview TEXT,
                    step_count INTEGER,
                    last_modified_time TEXT,
                    last_user_input_time TEXT,
                    workspace_uris TEXT,
                    status TEXT,
                    source TEXT,
                    project_id TEXT,
                    agent_name TEXT,
                    parent_conversation_id TEXT,
                    nesting_depth INTEGER,
                    killed NUMERIC
                )
                """
            )
            con.execute("CREATE TABLE conversation_parents (conversation_id TEXT, parent_id TEXT)")
            con.execute(
                "CREATE TABLE conversations_fts (conversation_id TEXT, chunk_index INTEGER, workspace TEXT, project TEXT, archived INTEGER)"
            )
            uri = self.project.resolve().as_uri()
            rows = [
                ("ag-main-1", "中文登录修复", "修复登录问题", 5, "2027-01-01T10:05:00Z", "2027-01-01T10:00:01Z", uri, "done", "web", "proj-1", "", "", 0, 0),
                ("ag-main-2", "同一项目第二会话", "继续检查测试", 2, "2027-01-01T09:00:00Z", "2027-01-01T08:59:00Z", "", "done", "web", "proj-1", "", "", 0, 0),
                ("ag-child", "子会话", "隐藏", 2, "2027-01-01T10:01:00Z", "2027-01-01T10:01:00Z", uri, "done", "web", "proj-1", "", "ag-main-1", 1, 0),
                ("ag-parenttbl", "父表子记录", "隐藏", 2, "2027-01-01T10:01:00Z", "2027-01-01T10:01:00Z", uri, "done", "web", "proj-1", "", "", 0, 0),
                ("ag-research", "", "后台研究", 3, "2027-01-01T10:02:00Z", "2027-01-01T10:02:00Z", uri, "done", "web", "proj-1", "research", "", 0, 0),
                ("ag-killed", "已终止", "隐藏", 1, "2027-01-01T10:02:00Z", "2027-01-01T10:02:00Z", uri, "killed", "web", "proj-1", "", "", 0, 1),
                ("ag-empty", "空会话", "", 0, "2027-01-01T10:03:00Z", "2027-01-01T10:03:00Z", uri, "done", "web", "proj-1", "", "", 0, 0),
                ("ag-archived", "归档会话", "归档", 2, "2027-01-01T10:03:00Z", "2027-01-01T10:03:00Z", uri, "done", "web", "proj-1", "", "", 0, 0),
            ]
            con.executemany(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
            con.execute("INSERT INTO conversation_parents VALUES (?,?)", ("ag-parenttbl", "ag-main-1"))
            con.execute(
                "INSERT INTO conversations_fts VALUES (?,?,?,?,?)",
                ("ag-main-2", 0, uri, "中文登录项目", 0),
            )
            con.execute(
                "INSERT INTO conversations_fts VALUES (?,?,?,?,?)",
                ("ag-archived", 0, uri, "中文登录项目", 1),
            )
            con.commit()
        finally:
            con.close()

    def _write_jsonl(self, path: Path, rows: list[dict]) -> None:
        path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )

    def _build_transcripts(self) -> None:
        d1 = self.transcript_dir("ag-main-1")
        self._write_jsonl(
            d1 / "transcript.jsonl",
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "step_index": 1,
                    "created_at": "2027-01-01T10:00:01Z",
                    "content": PROMPT_TEXT,
                    "media": [{"type": "image/png", "filename": "screenshot.png", "path": "C:/Users/private/secret.png"}],
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "created_at": "2027-01-01T10:00:02Z",
                    "content": None,
                    "model": "gemini-2.5-pro",
                    "thinking": "不应进入默认可见正文的思考内容 THINKING_HIDDEN_MARKER",
                    "tool_calls": [{"name": "read_file", "args": {"path": "src/login.py"}}],
                },
                {
                    "source": "MODEL",
                    "type": "GENERIC",
                    "step_index": 3,
                    "created_at": "2027-01-01T10:00:03Z",
                    "content": "截断结果",
                    "status": "ok",
                    "exit_code": 0,
                    "truncated_fields": ["content"],
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "step_index": 4,
                    "created_at": "2027-01-01T10:00:04Z",
                    "content": "已定位问题并修复登录回调。",
                    "model": "gemini-2.5-pro",
                },
                {
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "step_index": 5,
                    "created_at": "2027-01-01T10:00:05Z",
                    "content": "系统通知：这不是用户提问",
                },
                {
                    "source": "SYSTEM",
                    "type": "ERROR_MESSAGE",
                    "step_index": 6,
                    "created_at": "2027-01-01T10:00:06Z",
                    "error_code": "E_TEST",
                    "error": "测试错误事件",
                },
            ],
        )
        self._write_jsonl(
            d1 / "transcript_full.jsonl",
            [
                {
                    "source": "MODEL",
                    "type": "GENERIC",
                    "step_index": 3,
                    "created_at": "2027-01-01T10:00:03Z",
                    "content": "FULL_RESULT_MARKER 完整工具输出，读取 src/login.py 成功。",
                    "status": "ok",
                    "exit_code": 0,
                }
            ],
        )
        d2 = self.transcript_dir("ag-main-2")
        self._write_jsonl(
            d2 / "transcript.jsonl",
            [
                {
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "step_index": 1,
                    "created_at": "2027-01-01T08:59:01Z",
                    "content": "第二会话：请检查测试文件。",
                },
                {
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "step_index": 2,
                    "created_at": "2027-01-01T08:59:02Z",
                    "content": "已检查测试文件。",
                    "model": "gemini-2.5-pro",
                },
            ],
        )


class Phase31AntigravityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="at-phase31-ag-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.fx = AntigravityFixture(self.root)

    def test_scan_filters_subagents_noise_and_restores_project(self) -> None:
        sessions, limitations = ag.scan_sessions(self.fx.home)
        self.assertEqual(len(limitations), 0)
        by_id = {item["session_id"]: item for item in sessions}
        self.assertTrue(by_id["ag-main-1"]["visible"])
        self.assertTrue(by_id["ag-main-2"]["visible"])
        self.assertEqual(by_id["ag-main-1"]["project_path"], str(self.fx.project.resolve()))
        self.assertEqual(by_id["ag-main-2"]["project_path"], str(self.fx.project.resolve()))
        self.assertEqual(by_id["ag-child"]["hidden_reason"], "nesting_depth")
        self.assertEqual(by_id["ag-parenttbl"]["hidden_reason"], "parent_table")
        self.assertEqual(by_id["ag-research"]["hidden_reason"], "workflow_agent")
        self.assertEqual(by_id["ag-killed"]["hidden_reason"], "killed")
        self.assertEqual(by_id["ag-empty"]["hidden_reason"], "empty")
        self.assertEqual(by_id["ag-archived"]["hidden_reason"], "fts_archived")
        visible = [item for item in sessions if item.get("visible")]
        self.assertEqual(len(visible), 2)
        self.assertEqual(len(sessions) - len(visible), 6)

        probe = ag.probe_antigravity(self.fx.home)
        self.assertTrue(probe["found"])
        self.assertEqual(probe["visible_count"], 2)
        self.assertEqual(probe["hidden_count"], 6)
        self.assertEqual(probe["system_prompt"], "missing")
        evidence = ag.write_probe_evidence(self.root / "evidence", probe)
        raw = Path(evidence["path"]).read_bytes()
        self.assertNotIn(str(self.root).encode("utf-8"), raw)

    def test_transcript_backfill_tool_pairing_and_redaction(self) -> None:
        loaded = ag.load_transcript(self.fx.home, "ag-main-1")
        self.assertEqual(loaded["backfilled_fields"], 1)
        self.assertGreaterEqual(loaded["backfilled_records"], 1)
        generic = next(r for r in loaded["records"] if r.get("step_index") == 3)
        self.assertIn("FULL_RESULT_MARKER", generic["content"])

        session = ag.load_session(self.fx.home, "ag-main-1")
        turns, tool_results, stats, detail, limitations = ag.build_antigravity_turns(session)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "assistant"])
        self.assertEqual(stats["tool_calls"], 1)
        self.assertEqual(stats["tool_calls_with_result"], 1)
        call = turns[1]["tool_calls"][0]
        self.assertEqual(call["name"], "read_file")
        self.assertEqual(call["status"], "ok")
        self.assertEqual(call["exit_code"], 0)
        self.assertIn("FULL_RESULT_MARKER", call["result_excerpt"])
        self.assertNotIn("THINKING_HIDDEN_MARKER", turns[1]["content"])
        self.assertNotIn(SECRET, json.dumps(turns, ensure_ascii=False))
        self.assertTrue(any("已执行确定性脱敏" in item for item in limitations))
        self.assertIn("image/png", turns[0]["content"])
        self.assertNotIn("C:/Users/private/secret.png", turns[0]["content"])
        self.assertEqual(detail["error_records"], 1)
        self.assertFalse(any(t["role"] == "user" and "系统通知" in t["content"] for t in turns))
        self.assertTrue(tool_results is not None)

    def test_detach_single_multi_and_source_files_untouched(self) -> None:
        before = sha256_tree(self.fx.home)
        out = self.root / "passport-single"
        report = pp.detach_antigravity("ag-main-1", out, antigravity_home=self.fx.home)
        self.assertTrue(report["ok"])
        self.assertEqual(report["source"], "antigravity")
        self.assertFalse(report["full_agent_transfer"])
        self.assertEqual(report["fidelity"]["system_prompt"], "missing")
        self.assertEqual(report["fidelity"]["runtime_env"], "names_only")
        self.assertTrue(report["source_hashes"]["unchanged"])
        self.assertEqual(report["source_hashes"]["before"], report["source_hashes"]["after"])
        self.assertEqual(report["source_probe"]["system_prompt"], "missing")
        self.assertEqual(report["sessions_included"], 1)
        self.assertGreaterEqual(report["turn_count"], 3)
        self.assertEqual(report["tool_call_count"], 1)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["source"]["kind"], "antigravity")
        self.assertEqual(manifest["fidelity"]["system_prompt"], "missing")
        self.assertEqual(manifest["fidelity"]["runtime_env"], "names_only")
        summary = pc.validate_passport(out)
        self.assertGreaterEqual(summary["turn_count"], 3)

        for path in out.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                self.assertNotIn(SECRET.encode("utf-8"), data, msg=str(path.relative_to(out)))
                self.assertNotIn(b"C:/Users/private/secret.png", data, msg=str(path.relative_to(out)))

        out2 = self.root / "passport-multi"
        multi = pp.detach_antigravity(
            "ag-main-1",
            out2,
            antigravity_home=self.fx.home,
            session_ids=["ag-main-2"],
        )
        self.assertEqual(multi["sessions_included"], 2)
        self.assertTrue(multi["source_hashes"]["unchanged"])
        self.assertEqual(len(multi["source_hashes"]["sessions"]), 2)
        self.assertTrue(all(row["unchanged"] for row in multi["source_hashes"]["sessions"]))
        self.assertGreater(multi["turn_count"], report["turn_count"])
        index = json.loads((out2 / "memory" / "history_index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["source_probe"]["merged_session_count"], 2)
        turns = [json.loads(line) for line in (out2 / pc.TURNS_PATH).read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual({t["session_id"] for t in turns}, {"ag-main-1", "ag-main-2"})

        after = sha256_tree(self.fx.home)
        self.assertEqual(before, after)

    def test_attach_git_worktree_rules_mcp_reconnect_and_global_mcp(self) -> None:
        repo = self.fx.project
        (repo / "GEMINI.md").write_text("# 用户原有 GEMINI 说明\n\n请保留本行。\n", encoding="utf-8")
        run_git(repo, "init")
        run_git(repo, "config", "user.name", "AgentTransfer Test")
        run_git(repo, "config", "user.email", "test@example.invalid")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-m", "fixture baseline")
        head_before = run_git(repo, "rev-parse", "HEAD")
        status_before = run_git(repo, "status", "--porcelain")
        passport = self.root / "passport"
        report = pp.detach_antigravity(
            "ag-main-1", passport, antigravity_home=self.fx.home, repo=str(repo)
        )
        self.assertTrue(report["ok"])
        attach = ad.dispatch_attach(
            passport,
            "antigravity_workspace",
            repo=repo,
            workspace_root=self.root / "ag-workspace-root",
        )
        self.assertEqual(attach["target"], "antigravity_workspace")
        self.assertEqual(attach["workspace_mode"], "isolated")
        self.assertTrue(attach["git_restored"])
        self.assertTrue(attach["workspace_only"])
        self.assertFalse(attach["native_session"])
        self.assertEqual(attach["session_injection"], "none")
        self.assertFalse(attach["open"]["requested"])
        ws = Path(attach["workspace"])
        self.assertTrue(ws.is_dir())
        self.assertNotEqual(ws.resolve(), repo.resolve())
        self.assertEqual(run_git(repo, "rev-parse", "HEAD"), head_before)
        self.assertEqual(run_git(repo, "status", "--porcelain"), status_before)

        plan = attach["context_plan"]
        self.assertEqual(plan["budget_tokens"], cf.DEFAULT_BUDGET_TOKENS)
        self.assertEqual(plan["budget_tokens"], 8000)
        self.assertEqual(plan["safety_factor"], cf.SAFETY_FACTOR)
        self.assertEqual(plan["safety_factor"], 1.25)
        handoff = ws / "AGENTTRANSFER_HANDOFF.md"
        self.assertTrue(handoff.is_file())
        handoff_text = handoff.read_text(encoding="utf-8")
        self.assertIn("AGENTTRANSFER_HANDOFF", handoff_text)
        self.assertNotIn(SECRET, handoff_text)

        rule_path = ws / ".agents" / "rules" / "agenttransfer_handoff.md"
        self.assertTrue(rule_path.is_file())
        rule_bytes = rule_path.read_bytes()
        self.assertLess(len(rule_bytes), 2048)
        self.assertNotIn(b"\r\n", rule_bytes)
        rule_text = rule_bytes.decode("utf-8")
        self.assertIn("<!-- agenttransfer-switch-handoff:start -->", rule_text)
        self.assertIn("<!-- agenttransfer-switch-handoff:end -->", rule_text)
        self.assertIn(plan["plan_id"], rule_text)
        self.assertIn("AGENTTRANSFER_HANDOFF.md", rule_text)
        self.assertIn("../materials/history/index.json", rule_text)
        self.assertNotIn("已定位问题并修复登录回调", rule_text)

        gemini = ws / "GEMINI.md"
        self.assertTrue(gemini.is_file())
        gemini_text = gemini.read_text(encoding="utf-8")
        self.assertIn("请保留本行。", gemini_text)
        self.assertIn("@[AGENTTRANSFER_HANDOFF.md](AGENTTRANSFER_HANDOFF.md)", gemini_text)
        self.assertEqual(gemini_text.count("<!-- agenttransfer-switch-handoff:start -->"), 1)

        mcp_path = ws / ".agents" / "agenttransfer-mcp.json"
        sidecar_path = ws / ".agents" / "agenttransfer-mcp.sidecar.json"
        self.assertTrue(mcp_path.is_file())
        self.assertTrue(sidecar_path.is_file())
        mcp_doc = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertIn("agenttransfer-passport", mcp_doc["mcpServers"])
        inspected = hi.inspect_antigravity_workspace_mcp(ws)
        self.assertEqual(inspected["status"], "ok")
        self.assertTrue(inspected["owned"])

        # 重接幂等：刷新受管入口，但保留用户未提交改动与用户 GEMINI 内容。
        pending = ws / "src" / "login.py"
        pending.write_text("def login():\n    return 'USER_UNCOMMITTED_CHANGE'\n", encoding="utf-8")
        before_handoff = handoff.read_text(encoding="utf-8")
        before_rule = rule_path.read_text(encoding="utf-8")
        refreshed = ad.reconnect_attach(
            attach["report_path"], passport, runtime=self.root / "runtime"
        )
        self.assertEqual(refreshed["reconnect"]["mode"], "update_managed_entries")
        self.assertFalse(refreshed["reconnect"]["workspace_recreated"])
        self.assertIn("USER_UNCOMMITTED_CHANGE", pending.read_text(encoding="utf-8"))
        self.assertEqual(handoff.read_text(encoding="utf-8"), before_handoff)
        self.assertEqual(rule_path.read_text(encoding="utf-8"), before_rule)
        self.assertEqual(
            gemini.read_text(encoding="utf-8").count("<!-- agenttransfer-switch-handoff:start -->"), 1
        )
        self.assertIn("请保留本行。", gemini.read_text(encoding="utf-8"))

        removed = hi.remove_antigravity_workspace_mcp(ws)
        self.assertEqual(removed["status"], "removed")
        self.assertFalse(sidecar_path.exists())

        # 全局 mcp_config.json 安全合并 / 检查 / 移除（临时 home）。
        config_dir = self.root / "fake-home" / ".gemini" / "config"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "mcp_config.json"
        original = {
            "mcpServers": {"other-server": {"command": "other-bin", "args": ["serve"]}},
            "theme": "dark",
        }
        config_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
        configured = hi.configure_antigravity_global_mcp(passport, config_dir=config_dir)
        self.assertEqual(configured["status"], "configured")
        backups = list(config_dir.glob("mcp_config.json.agenttransfer-backup-*"))
        self.assertTrue(backups)
        merged = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(merged["mcpServers"]["other-server"], original["mcpServers"]["other-server"])
        self.assertIn("agenttransfer-passport", merged["mcpServers"])
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(hi.inspect_antigravity_global_mcp(config_dir=config_dir)["status"], "ok")
        repaired = hi.repair_antigravity_global_mcp(passport, config_dir=config_dir)
        self.assertIn(repaired["status"], ("configured", "unchanged"))
        self.assertEqual(hi.inspect_antigravity_global_mcp(config_dir=config_dir)["status"], "ok")
        removed_global = hi.remove_antigravity_global_mcp(config_dir=config_dir)
        self.assertEqual(removed_global["status"], "removed")
        after_remove = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(after_remove["mcpServers"], original["mcpServers"])
        self.assertEqual(after_remove["theme"], "dark")
        self.assertFalse((config_dir / "agenttransfer-mcp.json").exists())

        # 同名但非本工具写入的 MCP 条目绝不覆盖。
        other_dir = self.root / "fake-home-2" / ".gemini" / "config"
        other_dir.mkdir(parents=True)
        other_path = other_dir / "mcp_config.json"
        conflict = {"mcpServers": {"agenttransfer-passport": {"command": "foreign-server", "args": []}}}
        other_path.write_text(json.dumps(conflict), encoding="utf-8")
        with self.assertRaises(hi.HostIntegrationError) as ctx:
            hi.configure_antigravity_global_mcp(passport, config_dir=other_dir)
        self.assertEqual(ctx.exception.code, "mcp_entry_exists")
        self.assertEqual(json.loads(other_path.read_text(encoding="utf-8")), conflict)

    def test_non_git_project_uses_isolated_snapshot_copy(self) -> None:
        repo = self.root / "plain-antigravity-project"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "main.py").write_text("print('real project')\n", encoding="utf-8")
        passport = self.root / "passport-plain"
        pp.detach_antigravity("ag-main-1", passport, antigravity_home=self.fx.home)
        attach = ad.dispatch_attach(
            passport,
            "antigravity_workspace",
            repo=repo,
            workspace_root=self.root / "plain-ws-root",
        )
        self.assertEqual(attach["workspace_mode"], "file_snapshot")
        self.assertFalse(attach["git_restored"])
        ws = Path(attach["workspace"])
        self.assertTrue((ws / "src" / "main.py").is_file())
        self.assertTrue((ws / "AGENTTRANSFER_HANDOFF.md").is_file())
        self.assertTrue((ws / ".agents" / "rules" / "agenttransfer_handoff.md").is_file())
        self.assertFalse((repo / "GEMINI.md").exists())
        self.assertIn("non_git_project_file_snapshot", attach["warnings"])


class Phase31FiveEndUiContractTests(unittest.TestCase):
    def test_static_ui_six_sources_six_targets_badge_and_js_syntax(self) -> None:
        index = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        host_js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        host_css = (ROOT / "app" / "host" / "host.css").read_text(encoding="utf-8")
        console_js = (ROOT / "app" / "host" / "console.js").read_text(encoding="utf-8")

        tabs_block = re.search(r'<div class="source-tabs" id="detach-sources">(.*?)</div>', index, re.S)
        self.assertIsNotNone(tabs_block)
        sources = re.findall(r'data-source="([^"]+)"', tabs_block.group(1))
        self.assertEqual(sources, ["claude", "codex", "cursor", "antigravity", "trae", "paste"])

        targets = re.findall(r'class="target-card[^"]*"[^>]*data-target="([^"]+)"', index)
        if not targets:
            targets = re.findall(r'data-target="([^"]+)"', index)
        self.assertEqual(
            targets[:6],
            [
                "trae_workspace",
                "claude_workspace",
                "cursor_workspace",
                "antigravity_workspace",
                "codex_thread",
                "generic",
            ],
        )
        # 徽标已移出 Codex 面板，严格位于来源标签栏上方且全局唯一。
        badge_pos = index.index('id="detach-filter-badge"')
        codex_panel_pos = index.index('id="detach-codex"')
        self.assertLess(badge_pos, codex_panel_pos)
        self.assertEqual(index.count('id="detach-filter-badge"'), 1)

        self.assertIn("function detachNoisySource(source)", host_js)
        self.assertIn("function updateDetachFilterBadge(source)", host_js)
        self.assertIn('if (!detachNoisySource(active))', host_js)
        self.assertIn("updateDetachFilterBadge(source)", host_js)
        self.assertIn("S.detach.showHidden[active]", host_js)
        self.assertIn("repeat(auto-fit, minmax(210px, 1fr))", host_css)
        self.assertIn("max-width: 840px", host_css)
        for marker in ("btn-open-cursor-workspace", "btn-open-antigravity-workspace"):
            self.assertIn(marker, index)
            self.assertIn(marker, host_js)
        for label in ("Cursor", "Antigravity"):
            self.assertIn(label, console_js)

        for script_name in ("host.js", "console.js"):
            proc = subprocess.run(
                ["node", "--check", str(ROOT / "app" / "host" / script_name)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)


if __name__ == "__main__":
    unittest.main()
