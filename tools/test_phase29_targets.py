"""Phase 29 target integration tests: three entry chains, hook, reconnect, 1014-turn budget."""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as ah
import attach_dispatch as ad
import context_filter as cf
import dev_memory as dm
import passport as pp
import passport_common as pc
import switch_engine as sw
import trae_hooks as th
import unified_data as ud
import unified_store as us
import test_phase24_switch as p24
import test_phase29_context_budget as fixtures

NOW = fixtures.NOW


def rich_snapshot(turns=None, marker="HANDOFF_MARKER_9f3a"):
    turns = turns or fixtures.make_turns(
        [
            ("system", "SYSTEM_ARCHIVE_ONLY_9f3a"),
            ("user", f"请实现预约模块。验收标记 {marker}"),
            ("assistant", "方案A：本地JSON；方案B：SQLite。"),
            ("user", "第二个"),
            {
                "role": "tool",
                "content": "TOOL_ARCHIVE_ONLY_9f3a " + "log " * 400,
                "tool_calls": [{"call_id": "c1", "name": "shell", "arguments": {"command": "pytest"}}],
            },
            ("user", "不要用SQLite，改成文件存储，并保留 marker " + marker),
            ("assistant", "已改为文件存储。"),
        ]
    )
    return fixtures.make_snapshot(
        turns,
        task={
            "status": "available",
            "task": {
                "title": "实现预约模块",
                "status": "in_progress",
                "completed": ["基础接口"],
                "remaining": ["冲突校验"],
                "allowed_paths": ["app/"],
                "frozen_tests": ["tests/test_frozen.py"],
                "open_questions": ["是否审计"],
                "verification": {"commands": [{"command": "pytest", "expected": "pass"}]},
            },
        },
    )


class EntryChainTests(unittest.TestCase):
    def test_generic_plan_entry_history_budget_and_reconnect(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snapshot = rich_snapshot()
            passport = fixtures.make_passport(root / "passport", snapshot)
            out = root / "generic-out"
            report = ad.dispatch_attach(passport, "generic", out=out)
            plan = report["context_plan"]
            self.assertEqual(plan["schema_version"], cf.SCHEMA_VERSION)
            self.assertEqual(report["target"], "generic")
            self.assertEqual(report["budget"]["plan_sha256"], plan["plan_sha256"])
            self.assertLessEqual(report["budget"]["budgeted_tokens"], report["budget"]["budget_tokens"])
            self.assertEqual(
                sum(report["budget"]["channels"].values()),
                report["budget"]["estimated_payload_tokens"],
            )
            handoff = (out / "AGENTTRANSFER_HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn("HANDOFF_MARKER_9f3a", handoff)
            self.assertIn("Token 估算", handoff)
            self.assertIn("历史检索入口", handoff)
            self.assertNotIn("SYSTEM_ARCHIVE_ONLY_9f3a", handoff)
            self.assertNotIn("TOOL_ARCHIVE_ONLY_9f3a", handoff)
            self.assertIn("不能删除预约数据", handoff)
            self.assertEqual(handoff.count("HANDOFF_MARKER_9f3a"), 2)  # selected twice in fixture messages
            agents_md = (out / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn(plan["plan_id"], agents_md)
            self.assertIn("AGENTTRANSFER_HANDOFF.md", agents_md)
            self.assertNotIn("HANDOFF_MARKER_9f3a", agents_md)
            history_index = out / "history" / "index.json"
            self.assertTrue(history_index.is_file())
            index_doc = json.loads(history_index.read_text(encoding="utf-8"))
            self.assertEqual(index_doc["record_count"], 7)
            self.assertTrue(list((out / "history" / "segments").glob("part-*.md")))
            availability = report["availability"]
            self.assertTrue(availability["entry_exists"])
            self.assertEqual(availability["content_loaded"], "entry_written_not_observed")
            self.assertEqual(availability["first_reply"], "not_run")
            self.assertEqual(availability["multi_turn_chat"], "not_run")
            self.assertEqual(availability["history_tools_callable"], "unknown")
            # reconnect refreshes managed entries in place, preserves user files/git and old report
            old_report_path = report.get("report_path")
            old_report_bytes = Path(old_report_path).read_bytes() if old_report_path else None
            user_file = out / "USER_NOTES.txt"
            user_file.write_text("user data untouched", encoding="utf-8")
            again = ad.reconnect_attach(
                report,
                passport,
                context_options={"budget_tokens": 4000},
                runtime=root / "runtime",
            )
            self.assertEqual(again["reconnect"]["mode"], "update_managed_entries")
            self.assertFalse(again["reconnect"]["workspace_recreated"])
            self.assertFalse(again["reconnect"]["git_restored"])
            self.assertTrue(again["reconnect"]["requires_new_session"])
            self.assertNotEqual(again["report_path"], old_report_path)
            self.assertEqual(user_file.read_text(encoding="utf-8"), "user data untouched")
            if old_report_path and old_report_bytes is not None:
                self.assertEqual(Path(old_report_path).read_bytes(), old_report_bytes)
            self.assertEqual(again["budget"]["budget_tokens"], 4000)
            new_handoff = (out / "AGENTTRANSFER_HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn(again["context_plan"]["plan_id"], new_handoff)
            self.assertNotEqual(again["context_plan"]["plan_sha256"], plan["plan_sha256"])
            self.assertIn("slim_reconnect_updated_managed_entries", again["warnings"])

    def test_claude_and_trae_entries_hooks_dedup_and_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snapshot = rich_snapshot()
            passport = fixtures.make_passport(root / "passport", snapshot)
            # ---- Claude project workspace (real Git project) ----
            claude_repo = p24.make_git_repo(root / "claude-repo")
            report = ad.dispatch_attach(
                passport,
                "claude_workspace",
                repo=claude_repo,
                workspace_root=root / "claude-workspace-root",
            )
            workspace = Path(report["workspace"])
            self.assertEqual(report["workspace_mode"], "isolated")
            self.assertTrue((workspace / "app.py").is_file())
            claude_md = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertEqual(claude_md.count(ad.START_MARKER), 1)
            self.assertEqual(claude_md.count(ad.END_MARKER), 1)
            self.assertEqual(claude_md.count("@AGENTTRANSFER_HANDOFF.md"), 1)
            self.assertNotIn("HANDOFF_MARKER_9f3a", claude_md)
            handoff_file = workspace / "AGENTTRANSFER_HANDOFF.md"
            handoff = handoff_file.read_text(encoding="utf-8")
            self.assertIn("HANDOFF_MARKER_9f3a", handoff)
            self.assertNotIn("SYSTEM_ARCHIVE_ONLY_9f3a", handoff)
            self.assertEqual(report["entry_channels"], ["claude_md_pointer", "handoff_file"])
            self.assertIn("claude_md_pointer", report["budget"]["channels"])
            self.assertIn("handoff_file", report["budget"]["channels"])
            # user content outside managed block is preserved on reconnect (idempotent)
            claude_path = workspace / "CLAUDE.md"
            claude_path.write_text(
                "# My Project\n\n用户自定义指令\n\n" + claude_md, encoding="utf-8"
            )
            user_note = workspace / "notes.txt"
            user_note.write_text("keep me", encoding="utf-8")
            again = ad.reconnect_attach(
                report,
                passport,
                context_options={"budget_tokens": 8000},
                runtime=root / "runtime",
                arm_trae_hooks=False,
            )
            updated = claude_path.read_text(encoding="utf-8")
            self.assertIn("用户自定义指令", updated)
            self.assertEqual(updated.count(ad.START_MARKER), 1)
            self.assertEqual(updated.count(ad.END_MARKER), 1)
            self.assertEqual(updated.count("@AGENTTRANSFER_HANDOFF.md"), 1)
            self.assertEqual(user_note.read_text(encoding="utf-8"), "keep me")
            # legacy single-marker block migrates idempotently
            claude_path.write_text(
                "# My Project\n\n用户原话\n\n<!-- agenttransfer-handoff -->\n旧版全文块\n",
                encoding="utf-8",
            )
            ad.reconnect_attach(report, passport, runtime=root / "runtime")
            migrated = claude_path.read_text(encoding="utf-8")
            self.assertIn("用户原话", migrated)
            self.assertEqual(migrated.count(ad.START_MARKER), 1)
            self.assertNotIn("<!-- agenttransfer-handoff -->", migrated)
            self.assertNotIn("旧版全文块", migrated)
            # malformed markers -> conflict, file untouched
            malformed = "# Keep\n" + ad.START_MARKER + "\n" + ad.START_MARKER + "\n" + ad.END_MARKER + "\n"
            claude_path.write_text(malformed, encoding="utf-8")
            with self.assertRaises(pp.AttachError) as ctx:
                ad.reconnect_attach(report, passport, runtime=root / "runtime")
            self.assertEqual(ctx.exception.code, "entry_conflict")
            self.assertEqual(claude_path.read_text(encoding="utf-8"), malformed)

            # ---- TRAE project workspace + one-time short hook ----
            trae_repo = p24.make_git_repo(root / "trae-repo")
            hooks_db = root / "trae-hooks.db"
            trae_report = ad.dispatch_attach(
                passport,
                "trae_workspace",
                repo=trae_repo,
                workspace_root=root / "trae-workspace-root",
                arm_trae_hooks=True,
                trae_hooks_db=hooks_db,
                runtime=root / "runtime",
            )
            trae_ws = Path(trae_report["workspace"])
            self.assertEqual(trae_report["workspace_mode"], "isolated")
            self.assertTrue((trae_ws / "app.py").is_file())
            rules = (trae_ws / ".trae" / "rules" / "agenttransfer_handoff.md").read_text(encoding="utf-8")
            trae_plan = trae_report["context_plan"]
            self.assertIn(trae_plan["plan_id"], rules)
            self.assertIn("AGENTTRANSFER_HANDOFF.md", rules)
            self.assertNotIn("HANDOFF_MARKER_9f3a", rules)
            trae_handoff = (trae_ws / "AGENTTRANSFER_HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn("HANDOFF_MARKER_9f3a", trae_handoff)
            self.assertIn("不能删除预约数据", trae_handoff)
            self.assertEqual(
                trae_report["entry_channels"],
                ["trae_rules_pointer", "trae_hook_prompt", "handoff_file"],
            )
            for channel in ("trae_rules_pointer", "trae_hook_prompt", "handoff_file"):
                self.assertIn(channel, trae_report["budget"]["channels"])
            hook = trae_report["hooks_injection"]
            self.assertEqual(hook["status"], "armed")
            self.assertEqual(hook["content_mode"], "short_pointer")
            self.assertEqual(hook["plan_id"], trae_plan["plan_id"])
            self.assertEqual(hook["states"]["configured"], True)
            self.assertEqual(hook["states"]["armed"], True)
            self.assertEqual(hook["states"]["triggered"], False)
            self.assertEqual(hook["states"]["sent"], False)
            pending = th.list_once_context(hooks_db)
            self.assertTrue(pending)
            con = sqlite3.connect(str(hooks_db))
            try:
                armed_text = con.execute(
                    "SELECT context_text FROM hook_once_context ORDER BY id DESC LIMIT 1"
                ).fetchone()[0]
            finally:
                con.close()
            self.assertIn(trae_plan["plan_id"], armed_text)
            self.assertIn("AGENTTRANSFER_HANDOFF.md", armed_text)
            self.assertNotIn("HANDOFF_MARKER_9f3a", armed_text)
            self.assertLess(len(armed_text), 600)
            # hooks config exists and only managed entries reference collector
            hooks_config_path = trae_ws / ".trae" / "hooks.json"
            self.assertTrue(hooks_config_path.is_file())
            self.assertIn("SessionStart", json.dumps(json.loads(hooks_config_path.read_text(encoding="utf-8"))))
            # preserve user hooks on reconnect and refresh armed prompt for new plan
            hooks_config = json.loads(hooks_config_path.read_text(encoding="utf-8"))
            events = hooks_config.setdefault("hooks", {})
            events.setdefault("SessionStart", []).append({"hooks": [{"type": "command", "command": "echo user-hook"}]})
            hooks_config_path.write_text(json.dumps(hooks_config, ensure_ascii=False), encoding="utf-8")
            trae_again = ad.reconnect_attach(
                trae_report,
                passport,
                context_options={"budget_tokens": 4000},
                runtime=root / "runtime",
                arm_trae_hooks=True,
                trae_hooks_db=hooks_db,
            )
            self.assertFalse(trae_again["reconnect"]["git_restored"])
            self.assertFalse(trae_again["reconnect"]["workspace_recreated"])
            config_after = hooks_config_path.read_text(encoding="utf-8")
            self.assertIn("echo user-hook", config_after)
            self.assertEqual(config_after.count(ad.END_MARKER), 0)  # hooks.json is not markdown
            new_rules = (trae_ws / ".trae" / "rules" / "agenttransfer_handoff.md").read_text(encoding="utf-8")
            self.assertIn(trae_again["context_plan"]["plan_id"], new_rules)
            self.assertEqual(trae_again["hooks_injection"]["content_mode"], "short_pointer")
            pending_after = th.list_once_context(hooks_db)
            self.assertTrue(pending_after)
            con = sqlite3.connect(str(hooks_db))
            try:
                armed_after = con.execute(
                    "SELECT context_text FROM hook_once_context ORDER BY id DESC LIMIT 1"
                ).fetchone()[0]
            finally:
                con.close()
            self.assertIn(trae_again["context_plan"]["plan_id"], armed_after)

    def test_preview_execute_shared_fingerprint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(root / "passport", rich_snapshot())
            # generic preview uses predicted output dir and must match executed report
            out = root / "out-generic"
            predicted = ad.predict_workspace(passport, "generic", out=out)
            options = {"mode": "basic", "budget_tokens": 8000}
            plan = cf.build_context_plan(
                passport,
                "generic",
                options,
                workspace=predicted["materials"],
                workspace_mode=predicted["workspace_mode"],
                history_label=ad._history_label_for("generic", predicted["workspace_mode"], predicted, predicted.get("materials")),
            )
            report = ad.dispatch_attach(passport, "generic", out=out, context_options={**options, "plan_sha256": plan["plan_sha256"]})
            self.assertEqual(report["context_plan"]["plan_sha256"], plan["plan_sha256"])
            self.assertEqual([item["id"] for item in report["context_plan"]["selected"]], [item["id"] for item in plan["selected"]])
            # same snapshot has a consistent selected set for generic/claude/trae when within budget
            target_ids = {}
            for target in ("generic", "claude_workspace", "trae_workspace"):
                ws = root / f"ws-{target}"
                target_plan = cf.build_context_plan(
                    passport, target, options, workspace=ws, workspace_mode="plain", history_label="history/index.json"
                )
                target_ids[target] = [item["id"] for item in target_plan["selected"]]
            self.assertEqual(target_ids["generic"], target_ids["claude_workspace"])
            self.assertEqual(target_ids["generic"], target_ids["trae_workspace"])
            # changing input invalidates confirmed plan before workspace/thread creation
            with self.assertRaises(pp.AttachError) as ctx:
                ad.dispatch_attach(
                    passport,
                    "generic",
                    out=root / "out-stale",
                    context_options={"mode": "basic", "budget_tokens": 4000, "plan_sha256": plan["plan_sha256"]},
                )
            self.assertEqual(ctx.exception.code, "stale_context_plan")
            self.assertFalse((root / "out-stale").exists())

    def test_codex_1014_turn_long_handoff_stays_within_budget(self):
        items = []
        for index in range(1, 1015):
            if index <= 714:
                role = "user" if index % 2 else "assistant"
                items.append(
                    {
                        "role": role,
                        "content": f"第{index}条消息：继续实现预约模块并检查冲突校验、导入导出与审计记录，不能删除已有数据。",
                        "native_ref": {"value": f"n{index}"},
                    }
                )
            elif index <= 1011:
                items.append(
                    {
                        "role": "tool",
                        "content": "",
                        "tool_calls": [
                            {
                                "call_id": f"c{index}",
                                "name": "shell",
                                "arguments": {"cmd": f"pytest -k case{index} " + "x" * 40},
                                "result_excerpt": "ok " + "y" * 120,
                            }
                        ],
                        "native_ref": {"value": f"n{index}"},
                    }
                )
            else:
                items.append({"role": "system", "content": "旧系统提示 " + "z" * 80, "native_ref": {"value": f"n{index}"}})
        snapshot = rich_snapshot(fixtures.make_turns(items))
        plan = cf.build_context_plan(
            snapshot,
            "codex_thread",
            {"mode": "basic", "budget_tokens": 8000},
            workspace="/tmp/repo",
            workspace_mode="direct",
        )
        self.assertLessEqual(plan["budgeted_tokens"], 8000)
        self.assertLessEqual(plan["estimated_payload_tokens"], plan["raw_limit_tokens"])
        self.assertGreaterEqual(plan["estimated_payload_tokens"], 6000)
        self.assertEqual(plan["counts"]["source_records"], 1014)
        self.assertEqual(plan["counts"]["tool_records"], 297)
        self.assertGreaterEqual(plan["counts"]["archived_records"], 300)
        self.assertLess(plan["counts"]["selected_messages"], 1014)
        self.assertIn("local_priority_after_rules", plan["selection_reason"])
        self.assertIn("optional_groups_dropped_over_budget", plan["warnings"])
        items_out = plan["_payload"]["items"]
        self.assertTrue(items_out)
        self.assertLess(len(items_out), 1014)
        self.assertTrue(all(item["type"] == "message" for item in items_out))
        self.assertTrue(all(item["role"] in ("user", "assistant") for item in items_out))
        self.assertNotIn("function_call", json.dumps(items_out, ensure_ascii=False))
        self.assertNotIn("旧系统提示", plan["_payload"]["dev_text"])
        self.assertIn("历史边界", plan["_payload"]["dev_text"])

    def test_codex_reconnect_creates_new_thread_plan_without_workspace_rebuild(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(root / "passport", rich_snapshot())
            repo = root / "work"
            repo.mkdir()
            (repo / "user.txt").write_text("uncommitted user change", encoding="utf-8")
            out = root / "codex-attach"
            prev = ad.dispatch_attach(
                passport,
                "codex_thread",
                repo=repo,
                out=out,
                dry_run=True,
                context_options={"budget_tokens": 8000},
            )
            self.assertEqual(prev["target"], "codex_thread")
            self.assertLessEqual(prev["budget"]["budgeted_tokens"], 8000)
            self.assertEqual(prev["workspace_mode"], "direct")
            self.assertFalse(prev["git_restored"])
            self.assertTrue((out / "history" / "index.json").is_file())
            self.assertFalse((repo / "AGENTS.md").exists())  # never rewrite user repo for indexes
            again = ad.reconnect_attach(
                prev,
                passport,
                context_options={"budget_tokens": 4000},
                runtime=root / "runtime",
                dry_run=True,
            )
            self.assertEqual(again["reconnect"]["mode"], "slim_new_thread")
            self.assertTrue(again["reconnect"]["previous_thread_preserved"])
            self.assertFalse(again["reconnect"]["git_restored"])
            self.assertFalse(again["reconnect"]["workspace_recreated"])
            self.assertEqual(again["budget"]["budget_tokens"], 4000)
            self.assertLessEqual(again["budget"]["budgeted_tokens"], 4000)
            self.assertEqual((repo / "user.txt").read_text(encoding="utf-8"), "uncommitted user change")
            self.assertNotEqual(again["context_plan"]["plan_sha256"], prev["context_plan"]["plan_sha256"])
            self.assertIn("slim_reconnect_new_thread", again["warnings"])

    def test_switch_preview_run_plan_consistency_and_stale_block(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "unified.db"
            us.ensure_schema(db)
            repo = p24.make_git_repo(root / "repo")
            p24.add_session(
                db,
                repo,
                source="codex",
                source_session_id="cx-p29",
                title="Phase29 切换",
                created_at="2026-12-19T10:00:00+08:00",
                messages=[
                    ("user", "实现预约模块，默认 60 分钟，标记 SWITCH_KEEP_1", "2026-12-19T10:00:01+08:00"),
                    ("assistant", "已记录实现方案。", "2026-12-19T10:00:02+08:00"),
                ],
            )
            p24.add_session(
                db,
                repo,
                source="claude",
                source_session_id="cl-p29",
                title="Phase29 Claude 切换",
                created_at="2026-12-19T11:00:00+08:00",
                messages=[
                    ("user", "整理 Claude 交接说明，标记 CLAUDE_SWITCH_KEEP_2", "2026-12-19T11:00:01+08:00"),
                    ("assistant", "已整理。", "2026-12-19T11:00:02+08:00"),
                ],
            )
            project_id = ud.list_projects(db, with_counts=True)[0]["id"]
            dm.extract_memory(db, project_id=project_id)
            sessions = {s["source"]: s for s in ud.list_sessions(db, project_id=project_id)}
            session = sessions["codex"]
            claude_session = sessions["claude"]
            runtime = root / "runtime"
            common = {
                "db_path": db,
                "project_id": project_id,
                "source": "codex",
                "target": "trae",
                "session_ids": [session["id"]],
                "repo": repo,
                "runtime": runtime,
            }
            preview = sw.preview_switch(**common, context_options={"mode": "basic", "budget_tokens": 8000})
            plan = preview["context_plan"]
            self.assertEqual(plan["target"], "trae_workspace")
            self.assertTrue(preview["planned_switch_id"].startswith("sw_"))
            self.assertLessEqual(plan["budgeted_tokens"], 8000)
            preview_ids = [item["id"] for item in plan["selected"]]
            run = sw.run_switch(
                **common,
                planned_switch_id=preview["planned_switch_id"],
                context_options={"mode": "basic", "budget_tokens": 8000, "plan_sha256": preview["context_plan_sha256"]},
            )
            attach = run["attach"]
            self.assertFalse(run.get("fallback_used"), run.get("fallback_reason"))
            self.assertIn(run["status"], ("success", "degraded"))
            if run["status"] == "degraded":
                self.assertEqual(run.get("fallback_reason"), "trae_mcp_config_failed")
            self.assertEqual(attach["target"], "trae_workspace")
            self.assertEqual(run["context_plan"]["plan_sha256"], preview["context_plan_sha256"])
            self.assertEqual([item["id"] for item in run["context_plan"]["selected"]], preview_ids)
            self.assertTrue(Path(run["artifacts"]["workspace"]).is_dir())
            # changed plan input (budget) invalidates confirmed plan before creating workspace
            stale_common = dict(common, target="claude", runtime=root / "runtime2")
            preview2 = sw.preview_switch(**stale_common, context_options={"mode": "basic", "budget_tokens": 8000})
            with self.assertRaises(sw.SwitchError) as ctx:
                sw.run_switch(
                    **stale_common,
                    planned_switch_id=preview2["planned_switch_id"],
                    context_options={"mode": "basic", "budget_tokens": 4000, "plan_sha256": preview2["context_plan_sha256"]},
                )
            self.assertEqual(ctx.exception.code, "stale_context_plan")
            self.assertFalse((root / "runtime2" / "switches" / preview2["planned_switch_id"] / "workspace").exists())
            # codex native disabled -> generic fallback; preview matches selected ids when inputs unchanged
            fallback_common = dict(
                common,
                source="claude",
                target="codex",
                session_ids=[claude_session["id"]],
                execute_native=False,
                runtime=root / "runtime3",
            )
            preview3 = sw.preview_switch(**fallback_common, context_options={"mode": "basic", "budget_tokens": 8000})
            self.assertEqual(preview3["context_plan"]["target"], "generic")
            run3 = sw.run_switch(
                **fallback_common,
                planned_switch_id=preview3["planned_switch_id"],
                context_options={"mode": "basic", "budget_tokens": 8000, "plan_sha256": preview3["context_plan_sha256"]},
            )
            self.assertEqual(run3["attach"]["target"], "generic")
            self.assertEqual(run3["status"], "success")
            self.assertEqual(run3["context_plan"]["target"], "generic")
            self.assertEqual([item["id"] for item in run3["context_plan"]["selected"]], [item["id"] for item in preview3["context_plan"]["selected"]])

    def test_trae_workspace_auto_open_and_host_open_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(root / "passport", rich_snapshot())
            opened_calls = []
            original = pp.open_trae_workspace

            def fake_open(workspace):
                opened_calls.append(str(workspace))
                return {
                    "requested": True,
                    "opened": True,
                    "mode": "trae_gui",
                    "workspace": str(workspace),
                    "native_session": False,
                    "exe": r"D:\ai\Trae CN\Trae CN.exe",
                    "note": "只打开工作区；没有创建聊天会话，也没有注入会话。",
                }

            pp.open_trae_workspace = fake_open
            try:
                repo = p24.make_git_repo(root / "trae-open-repo")
                report = ad.dispatch_attach(
                    passport,
                    "trae_workspace",
                    repo=repo,
                    workspace_root=root / "trae-open-ws",
                    open_workspace=True,
                )
                self.assertEqual(report["workspace_mode"], "isolated")
                self.assertTrue((Path(report["workspace"]) / "app.py").is_file())
                self.assertEqual(report["open"]["opened"], True)
                self.assertEqual(report["open"]["mode"], "trae_gui")
                self.assertNotIn("workspace_open_failed", report.get("warnings") or [])
                self.assertEqual(opened_calls, [report["workspace"]])
                # Host endpoint opens the attached workspace using the same TRAE launcher.
                state = ah.HostState(root / "runtime", dialogs=object())
                api = ah.Api(state)
                state.passport_attach = {"workspace": report["workspace"]}
                opened_calls.clear()
                result = api.passport_open_trae({})
                self.assertTrue(result["opened"])
                self.assertEqual(opened_calls, [report["workspace"]])
                explicit = api.passport_open_trae({"workspace": report["workspace"]})
                self.assertTrue(explicit["opened"])
                self.assertEqual(len(opened_calls), 2)
                with self.assertRaises(ah.HostError) as ctx:
                    api.passport_open_trae({"workspace": str(root / "missing-workspace")})
                self.assertEqual(ctx.exception.code, "missing_workspace")
            finally:
                pp.open_trae_workspace = original
            # UI: TRAE auto-open is checked by default and result has a reopen button.
            index_html = (Path(__file__).resolve().parent.parent / "app" / "host" / "index.html").read_text(encoding="utf-8")
            host_js = (Path(__file__).resolve().parent.parent / "app" / "host" / "host.js").read_text(encoding="utf-8")
            self.assertRegex(index_html, r'id="passport-open" type="checkbox" checked')
            self.assertIn('id="btn-open-trae-workspace"', index_html)
            self.assertIn('passport/open-trae', host_js)
            self.assertIn('passport/open-trae', (Path(__file__).resolve().parent / "agenttransfer_host.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
