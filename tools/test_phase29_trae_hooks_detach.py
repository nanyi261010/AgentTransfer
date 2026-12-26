"""阶段 29：TRAE Hooks 已采集会话交出完整流程测试。

覆盖：
- 真实 Hooks collector（子进程）写入事件 → 工作台 env 状态 → 选择会话 → 生成 Passport；
- 原文 / 时间戳 / 来源标识 / hook_event 引用 / capture_method=trae_hook 保真；
- 显式仅项目现场（disk_only）与手动粘贴（paste）保持原有行为；
- 没有采集记录 / 未选会话 / 缺失数据库时绝不静默降级；
- 异机复制 Passport → 新 Host 导入 → TRAE / Claude / Codex 三端接手（Codex dry_run）
  → 启动预算筛选 → 未进入启动上下文的原文可经 MCP / Host 历史检索按需取回。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import agenttransfer_host as ah  # noqa: E402
import context_filter as cf  # noqa: E402
import context_history as ch  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402
import passport_mcp as pm  # noqa: E402
import test_phase24_switch as p24  # noqa: E402
import trae_hooks as th  # noqa: E402


def make_clean_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    p24.git(path, "init", "-q")
    p24.git(path, "config", "core.autocrlf", "false")
    p24.git(path, "config", "user.email", "phase29@example.com")
    p24.git(path, "config", "user.name", "Phase29 Tester")
    (path / "app.py").write_bytes(b"print('phase29 trae hooks')\n")
    (path / "README.md").write_bytes(b"# phase29 trae hooks fixture\n")
    p24.git(path, "add", ".")
    p24.git(path, "commit", "-qm", "init")
    return path


def collect(db: Path, payload: dict) -> None:
    proc = subprocess.run(
        [sys.executable, str(TOOLS_DIR / "trae_hooks.py"), "collect", "--db", str(db)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"trae_hooks collect 失败: {proc.returncode} {proc.stderr.decode('utf-8', 'replace')}"
        )


def session_payloads(session_id: str, repo: Path) -> list[dict]:
    base = {
        "session_id": session_id,
        "cwd": str(repo),
        "workspace_roots": [str(repo)],
    }
    return [
        {**base, "hook_event_name": "SessionStart", "source": "startup"},
        {
            **base,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "第一轮：请帮我修复登录校验 bug（USER_MARKER_1）",
        },
        {
            **base,
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "loop_count": 0,
            "last_assistant_message": "已定位登录校验问题并给出修复建议（ASSISTANT_MARKER_1）。",
        },
        {
            **base,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "第二轮：再补一个单元测试（USER_MARKER_2）",
        },
        {
            **base,
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "loop_count": 0,
            "last_assistant_message": "已补充单元测试并通过（ASSISTANT_MARKER_2）。",
        },
        {
            **base,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "第三轮：顺便看看性能（INCOMPLETE_PROMPT_MARKER）",
        },
    ]


def read_turns(passport: Path) -> list[dict]:
    raw = (passport / "session" / "turns.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def tree_hash(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[str(path.relative_to(root)).replace("\\", "/")] = pc.sha256_file(path)
    return result


class TraeHooksDetachFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-phase29-trae-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = make_clean_repo(self.tmp / "repo")
        self.runtime = self.tmp / "runtime-host"
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.state = ah.HostState(self.runtime, dialogs=object())
        self.api = ah.Api(self.state)

    def _collect_default(self, db: Path, session_id: str = "trae-e2e-sess-1") -> None:
        for payload in session_payloads(session_id, self.repo):
            collect(db, payload)

    def test_collected_session_passport_preserves_raw_turns_and_provenance(self) -> None:
        db = self.tmp / "trae-hooks.db"
        sid = "trae-e2e-sess-1"
        self._collect_default(db, sid)
        events = th.fetch_events(db, session_id=sid)
        self.assertEqual([event["event_type"] for event in events].count("Stop"), 2)

        env = self.api.passport_detach_env(
            {"source": "trae", "trae_hooks_db": str(db), "repo": str(self.repo)}
        )
        self.assertTrue(env["hooks_connected"])
        self.assertEqual(env["hooks_status"], "available")
        self.assertEqual(env["stats"]["sessions"], 1)
        self.assertEqual(env["stats"]["user_messages"], 3)
        self.assertEqual(env["stats"]["assistant_replies"], 2)
        self.assertEqual(env["stats"]["incomplete_turns"], 1)
        self.assertEqual(env["project_attribution"]["status"], "verified")
        self.assertEqual(env["project_attribution"]["counts"]["verified"], 1)
        self.assertIn("tool_calls", env["uncollected"])
        self.assertIn("model", env["uncollected"])
        self.assertTrue(env["limitations"])
        self.assertEqual(env["sessions"][0]["session_id"], sid)
        self.assertEqual(env["sessions"][0]["capture_method"], "trae_hook")
        self.assertEqual(env["sessions"][0]["project_attribution"]["status"], "verified")
        self.assertEqual(env["sessions"][0]["incomplete_turns"], 1)
        self.assertIn("policy", json.dumps(env, ensure_ascii=False).lower())
        # 未选择项目时归属状态为「已记录 / 未核验」，不能假装已核验。
        env_no_repo = self.api.passport_detach_env({"source": "trae", "trae_hooks_db": str(db)})
        self.assertEqual(env_no_repo["project_attribution"]["status"], "not_checked")
        self.assertEqual(env_no_repo["sessions"][0]["project_attribution"]["status"], "recorded")

        db_hash_before = pc.sha256_file(db)
        out = self.tmp / "passport-collected"
        resp = self.api.passport_detach_start(
            {
                "source": "trae",
                "trae_mode": "collected",
                "session_ids": [sid],
                "repo": str(self.repo),
                "out": str(out),
                "trae_hooks_db": str(db),
                "disk_only": False,
            }
        )
        self.assertEqual(resp["state"], "published")
        result = resp["result"]
        detach = resp["detach"]
        self.assertEqual(detach["input_kind"], "trae_hook")
        self.assertEqual(result["capture_method"], "trae_hook")
        self.assertEqual(result["turn_source"], "trae_hook")
        self.assertEqual(result["project_attribution"], "verified")
        self.assertEqual(result["turn_count"], 5)
        self.assertEqual(result["role_counts"]["user"], 3)
        self.assertEqual(result["role_counts"]["assistant"], 2)
        self.assertEqual(result["trae_hook_stats"]["incomplete_turns"], 1)
        self.assertEqual(result["trae_hook_stats"]["user_messages"], 3)
        self.assertEqual(result["trae_hook_stats"]["assistant_replies"], 2)
        self.assertTrue(result["source_hashes"]["unchanged"])
        self.assertEqual(pc.sha256_file(db), db_hash_before)
        self.assertIn("trae_hook_capture_partial", detach["warnings"])
        self.assertIn("trae_hook_incomplete_turns", detach["warnings"])
        self.assertIn("trae_current_repo_snapshot", detach["warnings"])
        self.assertFalse(detach["full_agent_transfer"])

        summary = pc.validate_passport(out)
        self.assertEqual(summary["turn_count"], 5)
        self.assertTrue(summary["checksums_verified"])
        manifest = pc.read_json(out / "manifest.json")
        agent = pc.read_json(out / "agent.json")
        self.assertEqual(manifest["source"]["kind"], "trae")
        self.assertEqual(manifest["source"]["tool"], "TRAE")
        self.assertEqual(agent["source_host"]["tool"], "TRAE")
        self.assertEqual(agent["model"]["known"], False)
        layers = manifest["fidelity"]["layers"]
        self.assertEqual(layers["conversation"]["status"], "partial")
        self.assertIn("trae_hook", layers["conversation"]["source"])
        self.assertEqual(layers["tool_trace"]["status"], "missing")
        self.assertEqual(layers["tool_results"]["status"], "missing")
        self.assertEqual(layers["approvals"]["status"], "missing")
        self.assertEqual(layers["system_prompt"]["status"], "missing")
        self.assertEqual(layers["runtime_git"]["origin"], "current_repo_snapshot")
        self.assertIs(layers["runtime_git"]["historical_match"], False)
        self.assertEqual(manifest["fidelity"]["messages"], "partial")
        self.assertEqual(manifest["fidelity"]["tool_calls"], "missing")

        turns = read_turns(out)
        self.assertEqual(len(turns), 5)
        user_events = [e for e in events if e["event_type"] == "UserPromptSubmit"]
        stop_events = [e for e in events if e["event_type"] == "Stop"]
        turn_by_native = {turn["native_ref"]["value"]: turn for turn in turns}
        for event, expected in zip(user_events, [
            "第一轮：请帮我修复登录校验 bug（USER_MARKER_1）",
            "第二轮：再补一个单元测试（USER_MARKER_2）",
            "第三轮：顺便看看性能（INCOMPLETE_PROMPT_MARKER）",
        ]):
            native = f"{sid}:event:{event['id']}"
            self.assertIn(native, turn_by_native)
            turn = turn_by_native[native]
            self.assertEqual(turn["role"], "user")
            self.assertEqual(turn["content"], expected)
            self.assertEqual(turn["source_id"], "trae")
            self.assertEqual(turn["session_id"], sid)
            self.assertEqual(turn["capture_method"], "trae_hook")
            self.assertEqual(turn["created_at"], event["received_at"])
            self.assertEqual(turn["native_ref"], {"kind": "hook_event", "value": native})
            self.assertEqual(turn["tool_calls"], [])
        for event, expected in zip(stop_events, [
            "已定位登录校验问题并给出修复建议（ASSISTANT_MARKER_1）。",
            "已补充单元测试并通过（ASSISTANT_MARKER_2）。",
        ]):
            native = f"{sid}:event:{event['id']}"
            self.assertIn(native, turn_by_native)
            turn = turn_by_native[native]
            self.assertEqual(turn["role"], "assistant")
            self.assertEqual(turn["content"], expected)
            self.assertEqual(turn["capture_method"], "trae_hook")
            self.assertEqual(turn["created_at"], event["received_at"])
            self.assertEqual(turn["tool_calls"], [])
        incomplete_turn = next(
            t for t in turns if "INCOMPLETE_PROMPT_MARKER" in t["content"]
        )
        self.assertEqual(incomplete_turn["fidelity"], "partial")
        # 没有为未完成轮次编造助手回复：助手 turns 严格等于 Stop 事件数。
        self.assertEqual(sum(1 for t in turns if t["role"] == "assistant"), len(stop_events))
        self.assertFalse(any("没有回复" in t["content"] for t in turns))

        history = pc.read_json(out / "memory" / "history_index.json")
        self.assertEqual(history["mode"], "trae_hook")
        self.assertEqual(history["conversation"], "partial")
        self.assertEqual(history["capture_method"], "trae_hook")
        self.assertEqual(history["project_attribution"], "verified")
        probe = history["source_probe"]
        self.assertEqual(probe["capture_method"], "trae_hook")
        self.assertEqual(probe["stats"]["sessions_included"], 1)
        self.assertEqual(probe["stats"]["incomplete_turns"], 1)
        serialized_probe = json.dumps(probe, ensure_ascii=False)
        self.assertNotIn("payload_json", serialized_probe)
        event_refs = probe["sessions"][0]["events"]
        self.assertEqual(len(event_refs), len(events))
        allowed_ref_keys = {
            "event_type",
            "event_id",
            "received_at",
            "content_sha256",
            "payload_bytes",
            "processing_status",
            "limitations",
            "turn_ids",
        }
        for ref in event_refs:
            self.assertIn("event_id", ref)
            self.assertIn("content_sha256", ref)
            self.assertNotIn("payload_json", ref)
            self.assertNotIn("payload", ref)
            self.assertTrue(set(ref) <= allowed_ref_keys, msg=set(ref) - allowed_ref_keys)

        md = (out / "project" / "trae-hook.md").read_text(encoding="utf-8")
        self.assertIn("capture_method=trae_hook", md)
        self.assertIn("current_repo_snapshot", md)
        self.assertIn("不代表历史对话发生时", md)
        baseline = pc.read_json(out / "runtime" / "git" / "baseline.json")
        self.assertEqual(baseline["origin"], "current_repo_snapshot")
        self.assertIs(baseline["historical_match"], False)

        # collector policy 限制会在 env 中如实报告，并在 Passport 警告中体现。
        policy_path = th.policy_path(db)
        policy_path.write_text(
            json.dumps({"paused": False, "save_user_prompt": True, "save_assistant_reply": False}),
            encoding="utf-8",
        )
        env_policy = self.api.passport_detach_env(
            {"source": "trae", "trae_hooks_db": str(db), "repo": str(self.repo)}
        )
        self.assertFalse(env_policy["collector_policy"]["save_assistant_reply"])
        out2 = self.tmp / "passport-policy"
        resp2 = self.api.passport_detach_start(
            {
                "source": "trae",
                "session_ids": [sid],
                "repo": str(self.repo),
                "out": str(out2),
                "trae_hooks_db": str(db),
                "disk_only": False,
            }
        )
        self.assertIn("trae_collector_policy_restricted", resp2["detach"]["warnings"])

    def test_no_silent_fallback_and_explicit_disk_only_and_paste(self) -> None:
        db = self.tmp / "trae-hooks.db"
        sid = "trae-e2e-sess-1"
        self._collect_default(db, sid)

        # 没有任何采集记录：env 返回未连接状态而不是 500，也不创建磁盘模式。
        missing_env = self.api.passport_detach_env(
            {"source": "trae", "trae_hooks_db": str(self.tmp / "missing.db")}
        )
        self.assertFalse(missing_env["hooks_connected"])
        self.assertEqual(missing_env["hooks_status"], "not_found")
        self.assertEqual(missing_env["sessions"], [])
        self.assertTrue(missing_env["limitations"])

        # 未选会话：拒绝，不静默降级为 disk_only。
        out_none = self.tmp / "out-none"
        with self.assertRaises(ah.HostError) as ctx:
            self.api.passport_detach_start(
                {
                    "source": "trae",
                    "repo": str(self.repo),
                    "out": str(out_none),
                    "trae_hooks_db": str(db),
                    "disk_only": False,
                }
            )
        self.assertEqual(ctx.exception.code, "bad_session")
        self.assertIn("不会静默降级", ctx.exception.message)
        self.assertFalse(out_none.exists())

        # 采集库缺失：拒绝，不降级。
        out_missing = self.tmp / "out-missing-db"
        with self.assertRaises(ah.HostError) as ctx:
            self.api.passport_detach_start(
                {
                    "source": "trae",
                    "session_ids": [sid],
                    "repo": str(self.repo),
                    "out": str(out_missing),
                    "trae_hooks_db": str(self.tmp / "missing.db"),
                    "disk_only": False,
                }
            )
        self.assertEqual(ctx.exception.code, "source_unavailable")
        self.assertIn("不会静默降级", ctx.exception.message)
        self.assertFalse(out_missing.exists())

        # 会话 ID 不在采集库：拒绝。
        with self.assertRaises(ah.HostError) as ctx:
            self.api.passport_detach_start(
                {
                    "source": "trae",
                    "session_ids": ["trae-not-exist"],
                    "repo": str(self.repo),
                    "out": str(self.tmp / "out-unknown-sid"),
                    "trae_hooks_db": str(db),
                    "disk_only": False,
                }
            )
        self.assertEqual(ctx.exception.code, "bad_session")

        # disk_only 与会话同时提交：拒绝。
        with self.assertRaises(ah.HostError) as ctx:
            self.api.passport_detach_start(
                {
                    "source": "trae",
                    "trae_mode": "disk_only",
                    "session_ids": [sid],
                    "repo": str(self.repo),
                    "out": str(self.tmp / "out-conflict"),
                    "trae_hooks_db": str(db),
                    "disk_only": True,
                }
            )
        self.assertEqual(ctx.exception.code, "bad_request")

        # 模拟磁盘模式显式提交：生成 conversation=unavailable 的 Passport。
        out_disk = self.tmp / "out-disk"
        resp_disk = self.api.passport_detach_start(
            {
                "source": "trae",
                "trae_mode": "disk_only",
                "repo": str(self.repo),
                "out": str(out_disk),
                "trae_hooks_db": str(db),
                "disk_only": True,
            }
        )
        self.assertEqual(resp_disk["state"], "published")
        self.assertEqual(resp_disk["detach"]["input_kind"], "disk_only")
        self.assertEqual(resp_disk["result"]["turn_count"], 0)
        self.assertTrue(resp_disk["result"]["disk_only"])
        pc.validate_passport(out_disk)
        disk_history = pc.read_json(out_disk / "memory" / "history_index.json")
        self.assertEqual(disk_history["mode"], "disk_only")
        self.assertEqual(disk_history["conversation"], "unavailable")
        disk_manifest = pc.read_json(out_disk / "manifest.json")
        self.assertEqual(disk_manifest["source"]["kind"], "trae")
        self.assertEqual(
            disk_manifest["fidelity"]["layers"]["conversation"]["status"], "unavailable"
        )
        self.assertEqual(read_turns(out_disk), [])

        # 项目归属不一致：拒绝交出错误项目。
        other_repo = make_clean_repo(self.tmp / "other-repo")
        other_sid = "trae-other-project"
        for payload in session_payloads(other_sid, other_repo):
            collect(db, payload)
        env_mismatch = self.api.passport_detach_env(
            {"source": "trae", "trae_hooks_db": str(db), "repo": str(self.repo)}
        )
        self.assertEqual(env_mismatch["project_attribution"]["counts"]["mismatch"], 1)
        out_mismatch = self.tmp / "out-mismatch"
        with self.assertRaises(ah.HostError) as ctx:
            self.api.passport_detach_start(
                {
                    "source": "trae",
                    "session_ids": [other_sid],
                    "repo": str(self.repo),
                    "out": str(out_mismatch),
                    "trae_hooks_db": str(db),
                    "disk_only": False,
                }
            )
        self.assertEqual(ctx.exception.code, "repo_mismatch")
        self.assertFalse(out_mismatch.exists())

        # 手动粘贴模式保持原有「未核验来源」语义。
        out_paste = self.tmp / "out-paste"
        resp_paste = self.api.passport_detach_start(
            {
                "source": "paste",
                "paste_text": "用户：帮我修复登录校验。\n助手：已检查登录校验并给出修复建议。\n",
                "out": str(out_paste),
            }
        )
        self.assertEqual(resp_paste["state"], "published")
        self.assertEqual(resp_paste["detach"]["input_kind"], "clipboard_paste")
        self.assertEqual(resp_paste["detach"]["turn_source"], "manual_paste")
        self.assertEqual(resp_paste["detach"]["attribution"], "unverified")
        self.assertNotIn("trae_hook", json.dumps(resp_paste["detach"], ensure_ascii=False))
        pc.validate_passport(out_paste)
        paste_manifest = pc.read_json(out_paste / "manifest.json")
        self.assertEqual(paste_manifest["source"]["kind"], "manual")

    def test_cross_machine_import_three_targets_and_history_retrieval(self) -> None:
        db = self.tmp / "trae-hooks.db"
        sid = "trae-budget-sess-1"
        long_reply = "长回复内容：" + ("阶段细节说明。" * 900) + " ARCHIVED_REPLY_MARKER"
        payloads = [
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "SessionStart",
                "source": "startup",
            },
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "UserPromptSubmit",
                "prompt": "第一轮：请实现登录页（ARCHIVED_USER_MARKER）",
            },
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "loop_count": 0,
                "last_assistant_message": long_reply,
            },
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "UserPromptSubmit",
                "prompt": "第二轮：继续修复登录校验（KEPT_USER_MARKER）",
            },
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "loop_count": 0,
                "last_assistant_message": "第二轮回复：登录校验已修复（KEPT_REPLY_MARKER）。",
            },
            {
                "session_id": sid,
                "cwd": str(self.repo),
                "workspace_roots": [str(self.repo)],
                "hook_event_name": "UserPromptSubmit",
                "prompt": "第三轮：补充一个回归测试（INCOMPLETE_MARKER）",
            },
        ]
        for payload in payloads:
            collect(db, payload)

        out = self.tmp / "passport-src"
        resp = self.api.passport_detach_start(
            {
                "source": "trae",
                "session_ids": [sid],
                "repo": str(self.repo),
                "out": str(out),
                "trae_hooks_db": str(db),
                "disk_only": False,
            }
        )
        self.assertEqual(resp["state"], "published")
        self.assertEqual(resp["result"]["turn_count"], 5)
        turns = read_turns(out)
        archived_turn = next(t for t in turns if "ARCHIVED_REPLY_MARKER" in t["content"])
        kept_turn = next(t for t in turns if "KEPT_USER_MARKER" in t["content"])
        self.assertEqual(archived_turn["role"], "assistant")
        self.assertEqual(archived_turn["capture_method"], "trae_hook")
        snapshot = ch.load_snapshot(out)
        records = ch.build_records(snapshot)
        self.assertEqual(len(records), 5)
        archived_record = next(r for r in records if "ARCHIVED_REPLY_MARKER" in r["content"])
        kept_record = next(r for r in records if "KEPT_USER_MARKER" in r["content"])

        # 模拟异机：复制 Passport 与项目仓库到全新目录，启动全新 Host 状态导入。
        other = self.tmp / "other-machine"
        other.mkdir()
        copied = other / "imported-passport"
        shutil.copytree(out, copied)
        other_repo = other / "repo"
        shutil.copytree(self.repo, other_repo)
        self.assertNotEqual(out.parent, copied.parent)
        pc.validate_passport(copied)

        runtime2 = other / "runtime"
        runtime2.mkdir()
        state2 = ah.HostState(runtime2, dialogs=object())
        api2 = ah.Api(state2)
        opened = api2.passport_open({"path": str(copied)})
        self.assertEqual(opened["kind"], "passport")
        self.assertEqual(opened["inspect"]["turn_count"], 5)

        analysis = api2.passport_context_analyze({"passport": str(copied)})
        counts = analysis["counts"]
        self.assertEqual(counts["records"], 5)
        host_history = api2.passport_context_history(
            {"passport": str(copied), "query": "ARCHIVED_REPLY_MARKER", "limit": 5}
        )
        self.assertGreaterEqual(len(host_history.get("matches") or []), 1)
        self.assertIn("ARCHIVED_REPLY_MARKER", json.dumps(host_history, ensure_ascii=False))

        budget = 1200
        base_opts = {"mode": "basic", "budget_tokens": budget}

        # --- TRAE 接手 ---------------------------------------------------
        trae_root = other / "workspaces-trae"
        trae_report = api2.passport_attach(
            {
                "passport": str(copied),
                "target": "trae_workspace",
                "repo": str(other_repo),
                "workspace_root": str(trae_root),
                "open": False,
                "configure_trae_mcp": True,
                "arm_trae_hooks": False,
                "register_claude_desktop": False,
                "context_options": base_opts,
            }
        )
        self.assertEqual(trae_report["target"], "trae_workspace")
        trae_plan = trae_report["context_plan"]
        self.assertEqual(trae_plan["budget_tokens"], budget)
        self.assertLessEqual(trae_plan["budgeted_tokens"], budget)
        self.assertTrue(trae_plan["within_budget"])
        self.assertEqual(trae_plan["counts"]["source_records"], 5)
        self.assertLess(
            trae_plan["counts"]["selected_messages"],
            trae_plan["counts"]["source_records"],
        )
        self.assertTrue(trae_plan["dropped_groups"])
        self.assertEqual(trae_report["workspace_mode"], "isolated")
        trae_workspace = Path(trae_report["workspace"])
        self.assertTrue(trae_workspace.is_dir())
        trae_handoff = (trae_workspace / "AGENTTRANSFER_HANDOFF.md").read_text(encoding="utf-8")
        self.assertIn("KEPT_USER_MARKER", trae_handoff)
        self.assertNotIn("ARCHIVED_REPLY_MARKER", trae_handoff)
        self.assertNotIn("KEPT_REPLY_MARKER", trae_handoff + "|" + trae_handoff)
        trae_rules = (trae_workspace / ".trae" / "rules" / "agenttransfer_handoff.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("AGENTTRANSFER_HANDOFF.md", trae_rules)
        self.assertIn("history/index.json", trae_rules)
        self.assertNotIn("ARCHIVED_REPLY_MARKER", trae_rules)
        mcp_config = trae_workspace / ".trae" / "mcp.json"
        self.assertTrue(mcp_config.is_file())
        mcp_doc = json.loads(mcp_config.read_text(encoding="utf-8"))
        self.assertIn("agenttransfer", json.dumps(mcp_doc, ensure_ascii=False).lower())
        self.assertIn("passport", json.dumps(mcp_doc, ensure_ascii=False).lower())
        self.assertTrue((trae_workspace / "app.py").is_file())

        # --- Claude Code 接手 -------------------------------------------
        claude_root = other / "workspaces-claude"
        claude_report = api2.passport_attach(
            {
                "passport": str(copied),
                "target": "claude_workspace",
                "repo": str(other_repo),
                "workspace_root": str(claude_root),
                "open": False,
                "configure_trae_mcp": False,
                "arm_trae_hooks": False,
                "register_claude_desktop": False,
                "context_options": base_opts,
            }
        )
        self.assertEqual(claude_report["target"], "claude_workspace")
        claude_plan = claude_report["context_plan"]
        self.assertEqual(claude_plan["budget_tokens"], budget)
        self.assertLessEqual(claude_plan["budgeted_tokens"], budget)
        claude_workspace = Path(claude_report["workspace"])
        self.assertTrue(claude_workspace.is_dir())
        claude_handoff = (claude_workspace / "AGENTTRANSFER_HANDOFF.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("KEPT_USER_MARKER", claude_handoff)
        self.assertNotIn("ARCHIVED_REPLY_MARKER", claude_handoff)
        claude_md = (claude_workspace / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("AGENTTRANSFER_HANDOFF.md", claude_md)
        self.assertTrue((claude_workspace / "app.py").is_file())
        self.assertIn("claude_md_pointer", claude_plan.get("entry_channels") or [])

        # --- Codex 接手（dry_run，不启动真实 Codex）----------------------
        codex_out = other / "codex-out"
        codex_report = api2.passport_attach(
            {
                "passport": str(copied),
                "target": "codex_thread",
                "repo": str(other_repo),
                "out": str(codex_out),
                "open": False,
                "dry_run": True,
                "configure_trae_mcp": False,
                "arm_trae_hooks": False,
                "register_claude_desktop": False,
                "context_options": base_opts,
            }
        )
        self.assertEqual(codex_report["target"], "codex_thread")
        codex_plan = codex_report["context_plan"]
        self.assertEqual(codex_plan["budget_tokens"], budget)
        self.assertLessEqual(codex_plan["budgeted_tokens"], budget)
        self.assertTrue(codex_report["dry_run"])
        self.assertFalse(codex_report["injection"]["executed"])
        self.assertFalse(codex_report["native_session_created"])
        self.assertTrue(codex_report["report_path"].endswith("attach-report.json"))
        self.assertTrue(Path(codex_report["report_path"]).is_file())
        self.assertTrue((codex_out / "env-check.json").is_file())
        codex_selected_excerpts = " ".join(
            str(item.get("excerpt_preview") or "") for item in codex_plan["selected"]
        )
        self.assertTrue(codex_plan["selected"])
        self.assertTrue(
            any(
                marker in codex_selected_excerpts
                for marker in (
                    "KEPT_USER_MARKER",
                    "ARCHIVED_USER_MARKER",
                    "INCOMPLETE_MARKER",
                )
            )
        )
        self.assertNotIn("ARCHIVED_REPLY_MARKER", codex_selected_excerpts)

        # 三端启动计划均保留证据检索入口与预算信息，且超预算长回复不进入启动上下文。
        for plan in (trae_plan, claude_plan, codex_plan):
            self.assertEqual(plan["retrieval"]["method"], "passport_mcp+local_files")
            self.assertTrue(plan["retrieval"]["history_index"])
            self.assertIn("passport_search_messages", plan["retrieval"]["mcp_tools"])
            self.assertTrue(plan["selected"])
            selected_ids = [item["id"] for item in plan["selected"]]
            self.assertNotIn(archived_record["id"], selected_ids)
            self.assertFalse(any(rid.startswith(archived_record["id"] + "#") for rid in selected_ids))
            self.assertFalse(any(rid.startswith(archived_record["id"] + ":") for rid in selected_ids))
            dropped_ids = {
                rid for group in plan.get("dropped_groups") or [] for rid in group.get("ids") or []
            }
            self.assertIn(archived_record["id"], dropped_ids)
        trae_dropped_ids = {
            rid
            for group in trae_plan.get("dropped_groups") or []
            for rid in group.get("ids") or []
        }
        claude_dropped_ids = {
            rid
            for group in claude_plan.get("dropped_groups") or []
            for rid in group.get("ids") or []
        }
        self.assertNotIn(kept_record["id"], trae_dropped_ids)
        self.assertNotIn(kept_record["id"], claude_dropped_ids)

        # 未进入启动上下文的原文仍然可按需检索（MCP + Host 历史检索 + get_turn）。
        tools = pm.PassportTools(copied)
        search = tools.call("passport_search_messages", {"query": "ARCHIVED_REPLY_MARKER", "limit": 10})
        self.assertGreaterEqual(search["total"], 1)
        hit = search["matches"][0]
        self.assertEqual(hit["turn_id"], archived_turn["turn_id"])
        self.assertEqual(hit["role"], "assistant")
        self.assertIn("ARCHIVED_REPLY_MARKER", hit["excerpt"])
        self.assertEqual(hit["native_ref"]["kind"], "hook_event")
        self.assertEqual(hit["native_ref"], archived_turn["native_ref"])
        self.assertEqual(hit["turn_id"], archived_turn["turn_id"])

        full_turn = tools.call("passport_get_turn", {"turn_id": archived_turn["turn_id"]})
        self.assertEqual(full_turn["turn_id"], archived_turn["turn_id"])
        self.assertIn("ARCHIVED_REPLY_MARKER", full_turn["content"])
        self.assertFalse(full_turn["content_truncated"])
        self.assertEqual(full_turn["created_at"], archived_turn["created_at"])
        self.assertEqual(full_turn["native_ref"], archived_turn["native_ref"])
        self.assertEqual(full_turn["content_sha256"], ch.sha256_text(archived_turn["content"]))

        context = tools.call(
            "passport_get_context", {"turn_id": archived_turn["turn_id"], "before": 1, "after": 1}
        )
        self.assertIn(archived_turn["turn_id"], json.dumps(context, ensure_ascii=False))
        listed = tools.call("passport_list_turns", {"limit": 10})
        self.assertEqual(listed["total"], 5)
        listed_turns = {item["turn_id"]: item for item in listed["turns"]}
        self.assertEqual(listed_turns[archived_turn["turn_id"]]["native_ref"]["kind"], "hook_event")
        self.assertEqual(
            listed_turns[archived_turn["turn_id"]]["created_at"], archived_turn["created_at"]
        )

        # 智能筛选沿用现有机制（无模型配置时透明回退 basic 并给出告警，不崩溃）。
        smart_snapshot = ch.load_snapshot(copied)
        smart_plan = cf.build_context_plan(
            smart_snapshot,
            "generic",
            {"mode": "smart", "budget_tokens": budget},
        )
        self.assertEqual(smart_plan["mode_requested"], "smart")
        self.assertIn(smart_plan["mode_used"], ("basic", "smart"))
        if smart_plan["mode_used"] == "basic":
            self.assertTrue(
                any("smart" in str(w).lower() for w in smart_plan.get("warnings") or [])
            )

        # 基础排除列表同样作用于 TRAE turns。
        excluded_plan = cf.build_context_plan(
            smart_snapshot,
            "generic",
            {
                "mode": "basic",
                "budget_tokens": 4000,
                "excluded_ids": [kept_turn["turn_id"]],
            },
        )
        self.assertTrue(excluded_plan["excluded"])
        excluded_ids = {item.get("id") for item in excluded_plan["excluded"]}
        self.assertIn(kept_record["id"], excluded_ids)
        self.assertNotIn(
            kept_turn["turn_id"],
            {item.get("turn_id") for item in excluded_plan["selected"]},
        )

    def test_workbench_ui_exposes_collected_trae_flow_without_removed_modes(self) -> None:
        html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        css = (ROOT / "app" / "host" / "host.css").read_text(encoding="utf-8")

        for marker in (
            'data-source="trae"',
            "TRAE 自动采集怎么做？",
            "打开 TRAE 首次连接引导",
            'id="detach-trae-hook-guide"',
            'id="btn-open-trae-hooks-guide"',
            'id="trae-guide-modal"',
            'id="detach-trae-repo"',
            'id="detach-trae-handoff"',
            'id="detach-trae-note"',
            'id="detach-trae-modes"',
            'data-trae-mode="collected"',
            "已采集会话",
            'id="trae-status-card"',
            'id="trae-hooks-pill"',
            'id="trae-stat-sessions"',
            'id="trae-stat-messages"',
            'id="trae-stat-incomplete"',
            'id="trae-attr-pill"',
            'id="trae-limits-list"',
            'id="trae-empty-guide"',
            'id="btn-trae-empty-connect"',
            'id="detach-trae-table"',
            "自动采集状态",
            "用户消息 / 助手回复",
            "未完成轮次",
            "项目归属核验",
        ):
            self.assertIn(marker, html, msg=f"index.html 缺少 TRAE 交出要素: {marker}")
        # 已删除的两个 TRAE 子选项不得再出现在界面里。
        for removed in (
            'data-trae-mode="disk_only"',
            'data-trae-mode="paste"',
            "仅交接代码与项目资料",
            "手动粘贴对话",
            'id="btn-trae-empty-disk"',
            'id="btn-trae-empty-paste"',
        ):
            self.assertNotIn(removed, html, msg=f"index.html 仍包含已删除的 TRAE 子选项: {removed}")
        self.assertIn("未采集：", js)

        for marker in (
            "currentTraeMode",
            "setTraeMode",
            "renderTraeEnv",
            "renderTraeSessions",
            "不会静默降级",
            "body.trae_mode = traeMode",
            "trae_hook_capture_partial",
            "trae_hook_incomplete_turns",
            "trae_current_repo_snapshot",
            "capture_method === \"trae_hook\"",
            "btn-trae-empty-connect",
            "openTraeGuideModal",
            "passport/detach-env",
            "traeMode: \"collected\"",
        ):
            self.assertIn(marker, js, msg=f"host.js 缺少 TRAE 交出逻辑: {marker}")
        for removed in ("仅交接代码与项目资料", "手动粘贴对话"):
            self.assertNotIn(removed, js, msg=f"host.js 仍包含已删除的 TRAE 子选项文案: {removed}")
        self.assertNotIn('disk_only: source === "trae"', js)
        self.assertNotIn("TRAE 来源当前只支持显式磁盘侧", js)
        self.assertIn(".trae-mode-tabs", css)
        self.assertIn(".trae-status-card", css)
        self.assertIn(".trae-empty", css)

    def test_phase29_trae_hooks_cli_detach(self) -> None:
        db = self.tmp / "trae-hooks.db"
        sid = "trae-cli-sess-1"
        self._collect_default(db, sid)
        out = self.tmp / "passport-cli"
        proc = subprocess.run(
            [
                sys.executable,
                str(TOOLS_DIR / "passport.py"),
                "detach",
                "--source",
                "trae",
                "--session",
                sid,
                "--repo",
                str(self.repo),
                "--trae-hooks-db",
                str(db),
                "--runtime",
                str(self.tmp / "runtime-cli"),
                "--out",
                str(out),
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["capture_method"], "trae_hook")
        self.assertEqual(payload["turn_count"], 5)
        self.assertEqual(payload["project_attribution"], "verified")
        pc.validate_passport(out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
