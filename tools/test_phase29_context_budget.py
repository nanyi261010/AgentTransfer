"""Phase 29 tests: unified context plan, budget, rules, smart selection, history access."""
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

import context_filter as cf
import context_history as ch
import dev_memory as dm
import model_provider as mp
import passport_common as pc
import passport_mcp as mcp
import semantic_selector as ss

NOW = "2026-12-19T10:00:00+08:00"


def make_turns(items):
    turns = []
    for index, item in enumerate(items, start=1):
        if isinstance(item, dict):
            turn = dict(item)
            turn.setdefault("turn_id", f"T-{index:04d}")
            turn.setdefault("ordinal", index)
            turn.setdefault("source_id", "codex")
            turn.setdefault("session_id", "session-1")
            turn.setdefault("role", "user")
            turn.setdefault("created_at", NOW)
            turn.setdefault("content", "")
            turn.setdefault("tool_calls", [])
            turn.setdefault("native_ref", {"kind": "native_id", "value": f"item-{index}"})
            turn.setdefault("fidelity", "full")
            for call in turn.get("tool_calls") or []:
                if isinstance(call, dict):
                    call.setdefault("status", "ok")
                    call.setdefault("approval", "unknown")
            turns.append(turn)
        else:
            role, content = item
            turns.append(
                {
                    "turn_id": f"T-{index:04d}",
                    "ordinal": index,
                    "source_id": "codex",
                    "session_id": "session-1",
                    "role": role,
                    "created_at": NOW,
                    "content": content,
                    "tool_calls": [],
                    "native_ref": {"kind": "native_id", "value": f"item-{index}"},
                    "fidelity": "full",
                }
            )
    return turns


def make_snapshot(turns, *, rules=None, task=None, system_prompt="OLD SYSTEM PROMPT\n"):
    return {
        "passport": "",
        "manifest": {
            "passport_version": pc.PASSPORT_VERSION,
            "passport_id": "ap-test-phase29",
            "created_at": NOW,
            "source": {"kind": "codex", "tool": "codex", "product": "Codex", "version": "0.155.0"},
            "fidelity": {
                "identity": "source",
                "messages": "full",
                "tool_calls": "full",
                "runtime_git": "missing",
                "runtime_env": "missing",
                "system_prompt": "full" if system_prompt is not None else "missing",
                "model": "known",
            },
            "checksums": {},
        },
        "agent": {
            "agent_id": "agent-test",
            "display_name": "Test Agent",
            "display_name_source": "source_title",
            "role": "assistant",
            "goals": [],
            "source_host": {"tool": "codex", "product": "Codex", "version": "0.155.0"},
            "model": {"provider": "openai", "name": "gpt-5", "known": True},
            "system_prompt_ref": "memory/system_prompt.md" if system_prompt is not None else None,
            "capabilities": [],
            "identity_source": "source",
        },
        "turns": turns,
        "task": task
        if task is not None
        else {
            "status": "available",
            "task": {
                "title": "实现预约模块",
                "status": "in_progress",
                "completed": ["基础接口"],
                "remaining": ["预约冲突校验"],
                "allowed_paths": ["app/"],
                "frozen_tests": ["tests/test_frozen.py"],
                "open_questions": ["是否需要审计日志"],
                "verification": {"commands": [{"command": "pytest", "expected": "pass"}]},
            },
        },
        "decisions": {
            "status": "available",
            "captured_at": NOW,
            "rules": rules
            if rules is not None
            else [
                {
                    "rule_id": "R1",
                    "status": "active",
                    "statement": "不能删除预约数据",
                    "evidence_refs": [
                        {"evidence_id": "E1", "source_id": "codex", "session_id": "session-1", "message_id": "item-2"}
                    ],
                },
                {"rule_id": "R2", "status": "abandoned", "statement": "旧规则不要自动恢复", "evidence_refs": []},
            ],
        },
        "evidence": {
            "status": "available",
            "captured_at": NOW,
            "evidence": [
                {"evidence_id": "E1", "source_id": "codex", "session_id": "session-1", "message_id": "item-2"}
            ],
        },
        "system_prompt": system_prompt,
    }


def make_passport(root: Path, snapshot: dict) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for directory in ("session", "memory", "runtime", "policy", "project"):
        (root / directory).mkdir(exist_ok=True)
    pc.write_jsonl_atomic(root / pc.TURNS_PATH, snapshot["turns"])
    pc.write_json_atomic(root / "manifest.json", snapshot["manifest"])
    pc.write_json_atomic(root / "agent.json", snapshot["agent"])
    pc.write_json_atomic(root / "memory" / "task.json", snapshot["task"])
    pc.write_json_atomic(root / "memory" / "decisions.json", snapshot["decisions"])
    pc.write_json_atomic(root / "memory" / "evidence.json", snapshot["evidence"])
    if snapshot.get("system_prompt") is not None:
        pc.write_text_atomic(root / "memory" / "system_prompt.md", snapshot["system_prompt"])
    return root


class BudgetAndFilterTests(unittest.TestCase):
    def test_budget_formula_exact_boundary(self):
        self.assertEqual(cf.apply_safety_factor(6400), 8000)
        self.assertEqual(cf.apply_safety_factor(6401), 8002)
        self.assertEqual(cf.apply_safety_factor(0), 0)
        budget = cf.compute_budget(None)
        self.assertEqual(budget["budget_tokens"], 8000)
        self.assertEqual(budget["requested_budget_tokens"], 8000)
        self.assertEqual(budget["safety_factor"], 1.25)
        capped = cf.compute_budget(8000, target_window=40000)
        self.assertEqual(capped["budget_tokens"], 6000)  # floor(40000 * 0.15)
        avail = cf.compute_budget(8000, available_tokens=5000)
        self.assertEqual(avail["budget_tokens"], 5000)
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.compute_budget(8000, available_tokens=0)
        self.assertEqual(ctx.exception.code, "budget_exhausted")
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.compute_budget(0)
        self.assertEqual(ctx.exception.code, "bad_budget")
        with self.assertRaises(cf.ContextPlanError):
            cf.compute_budget(True)

    def test_rule_filter_groups_archive_and_duplicate_collection(self):
        tool_long = "x" * 4000
        turns = make_turns(
            [
                {"turn_id": "T-0001", "role": "system", "content": "旧系统提示不要加载", "native_ref": {"value": "n1"}},
                {"turn_id": "T-0002", "role": "user", "content": "请实现预约模块", "native_ref": {"value": "n2"}},
                {"turn_id": "T-0003", "role": "assistant", "content": "方案A：本地JSON；方案B：SQLite。", "native_ref": {"value": "n3"}},
                {"turn_id": "T-0004", "role": "user", "content": "第二个", "native_ref": {"value": "n4"}},
                {
                    "turn_id": "T-0005",
                    "role": "tool",
                    "content": "",
                    "tool_calls": [{"call_id": "c1", "name": "shell", "arguments": {"cmd": "pytest"}}],
                    "native_ref": {"value": "n5"},
                },
                {"turn_id": "T-0006", "role": "tool", "content": tool_long, "native_ref": {"value": "n6"}},
                {"turn_id": "T-0007", "role": "tool", "content": "Traceback: assertion failed", "native_ref": {"value": "n7"}},
                {"turn_id": "T-0008", "role": "user", "content": "继续", "native_ref": {"value": "n8"}},
                {"turn_id": "T-0009", "role": "user", "content": "继续", "native_ref": {"value": "n9"}},
                # explicit duplicate collection of the same native message n9
                {"turn_id": "T-0010", "role": "user", "content": "继续", "native_ref": {"value": "n9"}},
                {"turn_id": "T-0011", "role": "user", "content": "取消方案B，不要用SQLite", "native_ref": {"value": "n11"}},
            ]
        )
        snapshot = make_snapshot(turns)
        plan = cf.build_context_plan(
            snapshot, "generic", {"budget_tokens": 8000}, workspace="/tmp/out", workspace_mode="plain"
        )
        selected_ids = [item["id"] for item in plan["selected"]]
        records = ch.build_records(snapshot)
        by_turn = {r["turn_id"]: r for r in records}
        # system/tool long archived, not loaded
        self.assertNotIn(by_turn["T-0001"]["id"], selected_ids)
        self.assertNotIn(by_turn["T-0006"]["id"], selected_ids)
        self.assertNotIn(by_turn["T-0005"]["id"], selected_ids)
        # short error reference may be selected as historical failure with source marker
        self.assertIn(by_turn["T-0007"]["id"], selected_ids)
        # anaphora "第二个" grouped with previous assistant options + user ask
        plan_selected = {item["id"]: item for item in plan["selected"]}
        group = plan_selected[by_turn["T-0004"]["id"]]["group_id"]
        self.assertEqual(plan_selected[by_turn["T-0003"]["id"]]["group_id"], group)
        self.assertEqual(plan_selected[by_turn["T-0002"]["id"]]["group_id"], group)
        # identical "继续" in different turns stays independent; only same native ref deduped
        self.assertIn(by_turn["T-0008"]["id"], selected_ids)
        self.assertIn(by_turn["T-0009"]["id"], selected_ids)
        self.assertNotIn(by_turn["T-0010"]["id"], selected_ids)
        self.assertIn("duplicate_collection", plan["counts"]["skipped"])
        # rejected/superseded requirement grouped with the replaced requirement and not active
        self.assertEqual(plan_selected[by_turn["T-0011"]["id"]]["status"], "superseded")
        self.assertEqual(plan_selected[by_turn["T-0011"]["id"]]["group_id"], plan_selected[by_turn["T-0002"]["id"]]["group_id"])
        # counts distinguish archived/selected/tool
        counts = plan["counts"]
        self.assertEqual(counts["source_records"], 11)
        self.assertEqual(counts["tool_records"], 3)
        self.assertGreaterEqual(counts["archived_records"], 3)
        self.assertEqual(counts["selected_messages"], len(plan["selected"]))
        self.assertLessEqual(plan["budgeted_tokens"], plan["budget_tokens"])
        # source system prompt only archived
        self.assertNotIn("旧系统提示", plan["_payload"]["handoff_text"])

    def test_anaphora_without_previous_is_uncertain(self):
        snapshot = make_snapshot(make_turns([("user", "第二个")]))
        plan = cf.build_context_plan(snapshot, "generic", {}, workspace="/tmp/out", workspace_mode="plain")
        item = plan["selected"][0]
        self.assertEqual(item["category"], "anaphora")
        self.assertEqual(item["status"], "uncertain")
        self.assertEqual(item["classification_reason"], "short_referential_reply")
        self.assertTrue(item["relation_unknown"])

    def test_mandatory_over_budget_and_no_usable_content(self):
        snapshot = make_snapshot(make_turns([("user", "请实现预约模块并保留全部约束")]))
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot, "generic", {"budget_tokens": 20}, workspace="/tmp/out", workspace_mode="plain"
            )
        error = ctx.exception
        self.assertEqual(error.code, "mandatory_over_budget")
        self.assertGreater(error.details["overflow_tokens"], 0)
        self.assertTrue(error.details["largest_groups"])
        self.assertIn("#s", error.details["suggestion"])
        # tools only -> no codex items; generic degrades explicitly to materials-only handoff
        tool_only = make_snapshot(
            make_turns(
                [
                    {
                        "role": "tool",
                        "content": "plain tool output",
                        "tool_calls": [{"call_id": "c1", "name": "shell", "arguments": {}}],
                    }
                ]
            )
        )
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(tool_only, "codex_thread", {}, workspace="/tmp/repo", workspace_mode="direct")
        self.assertEqual(ctx.exception.code, "no_usable_content")
        self.assertIn("materials", ctx.exception.details["suggestion"])
        material_plan = cf.build_context_plan(
            tool_only, "generic", {}, workspace="/tmp/out", workspace_mode="plain"
        )
        self.assertEqual(material_plan["content_mode"], "materials_only")
        self.assertIn("no_inline_messages_materials_only", material_plan["warnings"])

    def test_pin_exclude_slices_and_conflict(self):
        long_text = "需求说明：" + "".join(f"第{i:03d}段内容。" for i in range(600))
        turns = make_turns([{"turn_id": "T-0001", "role": "user", "content": long_text, "native_ref": {"value": "n1"}}])
        snapshot = make_snapshot(turns)
        record = ch.build_records(snapshot)[0]
        self.assertGreater(len(record["slices"]), 2)
        slice_id = record["slices"][1]["id"]
        plan = cf.build_context_plan(
            snapshot,
            "generic",
            {"budget_tokens": 4000, "pinned_ids": [slice_id]},
            workspace="/tmp/out",
            workspace_mode="plain",
        )
        self.assertEqual(len(plan["selected"]), 1)
        self.assertEqual(plan["selected"][0]["id"], slice_id)
        self.assertEqual(plan["selected"][0]["slice"]["index"], 1)
        self.assertEqual(plan["selected"][0]["reason"], "user_pinned")
        # pinning whole long message with tiny budget blocks and suggests slice coordinates
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot,
                "generic",
                {"budget_tokens": 60, "pinned_ids": [record["id"]]},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertEqual(ctx.exception.code, "mandatory_over_budget")
        self.assertEqual(ctx.exception.details["pinned_ids"], [record["id"]])
        # pin/exclude conflict
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot,
                "generic",
                {"pinned_ids": [record["id"], "n1"], "excluded_ids": ["n1"]},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertIn(ctx.exception.code, ("pin_exclude_conflict", "bad_context_options"))
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot,
                "generic",
                {"excluded_ids": ["n1"], "pinned_ids": [record["id"]]},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertEqual(ctx.exception.code, "pin_exclude_conflict")
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot,
                "generic",
                {"excluded_ids": ["no-such-id"]},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertEqual(ctx.exception.code, "unknown_id")
        excluded_plan = cf.build_context_plan(
            snapshot,
            "generic",
            {"excluded_ids": [record["id"]]},
            workspace="/tmp/out",
            workspace_mode="plain",
        )
        self.assertEqual(excluded_plan["selected"], [])
        self.assertTrue(excluded_plan["excluded"])

    def test_fingerprint_stability_change_and_stale(self):
        snapshot = make_snapshot(make_turns([("user", "请实现预约模块"), ("assistant", "好的，采用本地存储。")]))
        opts = {"budget_tokens": 8000}
        plan_a = cf.build_context_plan(snapshot, "generic", opts, workspace="/tmp/out", workspace_mode="plain")
        plan_b = cf.build_context_plan(snapshot, "generic", opts, workspace="/tmp/out", workspace_mode="plain")
        self.assertEqual(plan_a["plan_sha256"], plan_b["plan_sha256"])
        self.assertEqual(plan_a["plan_id"], plan_b["plan_id"])
        changed_budget = cf.build_context_plan(
            snapshot, "generic", {"budget_tokens": 4000}, workspace="/tmp/out", workspace_mode="plain"
        )
        self.assertNotEqual(plan_a["plan_sha256"], changed_budget["plan_sha256"])
        changed_target = cf.build_context_plan(
            snapshot, "claude_workspace", opts, workspace="/tmp/out", workspace_mode="plain"
        )
        self.assertNotEqual(plan_a["plan_sha256"], changed_target["plan_sha256"])
        changed_ws = cf.build_context_plan(snapshot, "generic", opts, workspace="/tmp/other", workspace_mode="plain")
        self.assertNotEqual(plan_a["plan_sha256"], changed_ws["plan_sha256"])
        changed_pin = cf.build_context_plan(
            snapshot,
            "generic",
            {"budget_tokens": 8000, "pinned_ids": ["item-1"]},
            workspace="/tmp/out",
            workspace_mode="plain",
        )
        self.assertNotEqual(plan_a["plan_sha256"], changed_pin["plan_sha256"])
        changed_exclude = cf.build_context_plan(
            snapshot,
            "generic",
            {"budget_tokens": 8000, "excluded_ids": ["item-2"]},
            workspace="/tmp/out",
            workspace_mode="plain",
        )
        self.assertNotEqual(plan_a["plan_sha256"], changed_exclude["plan_sha256"])
        with self.assertRaises(cf.ContextPlanError) as ctx:
            cf.build_context_plan(
                snapshot,
                "generic",
                {**opts, "plan_sha256": plan_a["plan_sha256"]},
                workspace="/tmp/other",
                workspace_mode="plain",
            )
        self.assertEqual(ctx.exception.code, "stale_context_plan")
        # timestamps do not change fingerprint
        snap_copy = json.loads(json.dumps(snapshot))
        snap_copy["task"]["captured_at"] = "2099-01-01T00:00:00Z"
        snap_copy["decisions"]["captured_at"] = "2099-01-01T00:00:00Z"
        snap_copy["evidence"]["captured_at"] = "2099-01-01T00:00:00Z"
        plan_c = cf.build_context_plan(snap_copy, "generic", opts, workspace="/tmp/out", workspace_mode="plain")
        self.assertEqual(plan_a["plan_sha256"], plan_c["plan_sha256"])

    def test_codex_items_only_selected_visible_messages(self):
        long_log = "y" * 8000
        turns = make_turns(
            [
                ("system", "来源系统旧提示"),
                ("user", "请实现预约模块"),
                ("assistant", "方案A：本地JSON；方案B：SQLite。"),
                ("user", "第二个"),
                {
                    "role": "tool",
                    "content": "",
                    "tool_calls": [{"call_id": "c1", "name": "shell", "arguments": {"cmd": "pytest"}, "result_excerpt": "failed"}],
                },
                ("user", "不要用SQLite，改成文件存储。"),
                ("tool", long_log),
            ]
        )
        snapshot = make_snapshot(turns)
        plan = cf.build_context_plan(snapshot, "codex_thread", {"budget_tokens": 8000}, workspace="/tmp/repo", workspace_mode="direct")
        items = plan["_payload"]["items"]
        self.assertTrue(items)
        self.assertTrue(all(item["type"] == "message" for item in items))
        self.assertNotIn("来源系统旧提示", json.dumps(items, ensure_ascii=False))
        self.assertNotIn("y" * 100, json.dumps(items, ensure_ascii=False))
        dev = plan["_payload"]["dev_text"]
        self.assertIn("历史边界", dev)
        self.assertIn("Evidence coordinates", dev)
        self.assertIn("不能删除预约数据", dev)
        self.assertNotIn("来源系统旧提示", dev)
        self.assertNotIn("请实现预约模块", dev)  # body injected as items, not duplicated in developer text
        channels = plan["channels"]
        self.assertEqual(sum(channels.values()), plan["estimated_payload_tokens"])
        self.assertEqual(cf.apply_safety_factor(plan["estimated_payload_tokens"]), plan["budgeted_tokens"])


class SmartSelectionTests(unittest.TestCase):
    def test_strict_schema_validation(self):
        allowed = {"a", "b"}
        valid = {"selections": [{"id": "a", "priority": 90, "category": "correction", "status": "confirmed", "related_ids": ["b"]}]}
        cleaned = ss.validate_selection_document(valid, allowed)
        self.assertEqual(cleaned[0]["id"], "a")
        bad_cases = [
            ({"selections": []}, "empty_response"),
            ({"selections": [{"id": "x", "priority": 1, "category": "other", "status": "active"}]}, "unknown_id"),
            ({"selections": [{"id": "a", "priority": 1, "category": "other", "status": "active", "text": "inject"}]}, "unexpected_fields"),
            ({"selections": [{"id": "a", "priority": True, "category": "other", "status": "active"}]}, "invalid_priority"),
            ({"selections": [{"id": "a", "priority": 101, "category": "other", "status": "active"}]}, "invalid_priority"),
            ({"selections": [{"id": "a", "priority": 1, "category": "summary", "status": "active"}]}, "invalid_category"),
            ({"selections": [{"id": "a", "priority": 1, "category": "other", "status": "maybe"}]}, "invalid_status"),
            ({"selections": [{"id": "a", "priority": 1, "category": "other", "status": "active", "related_ids": ["zzz"]}]}, "out_of_scope_related"),
            ({"selections": [{"id": "a", "priority": 1, "category": "other", "status": "active"}, {"id": "a", "priority": 2, "category": "other", "status": "active"}]}, "duplicate_id"),
            ({"summary": "hello", "selections": []}, "unexpected_fields"),
        ]
        for document, code in bad_cases:
            with self.assertRaises(ss.SelectionOutputError) as ctx:
                ss.validate_selection_document(document, allowed)
            self.assertEqual(ctx.exception.code, code, document)

    def _over_budget_snapshot(self):
        turns = make_turns(
            [
                ("user", "必须保留约束：不能删除数据。请实现预约模块并支持日历视图、冲突校验、导出和审计。"),
                ("assistant", "方案A：SQLite；方案B：本地JSON。请选择。"),
                ("user", "第二个"),
                ("user", "第1部分：这是需要背景说明的长消息。" * 120),
                ("user", "不要用SQLite，改成文件存储，并解释路径 C:\\Users\\alice\\secret\\key.txt 与 sk-1234567890abcdef 的处理。"),
                ("assistant", "已改为文件存储，并继续补充导入、导出、提醒、日历同步与冲突检测的详细设计。" * 80),
            ]
        )
        for index, turn in enumerate(turns, start=1):
            turn["native_ref"] = {"value": f"n{index}"}
        return make_snapshot(turns)

    def test_within_budget_smart_makes_zero_model_calls(self):
        snapshot = make_snapshot(make_turns([("user", "请实现预约模块")]))
        with mock.patch.object(mp, "request_json_completion", side_effect=AssertionError("should not call")) as patched:
            plan = cf.build_context_plan(
                snapshot,
                "generic",
                {"mode": "smart", "budget_tokens": 8000, "allow_external": True, "model_config": {"base_url": "https://example.invalid/v1", "model": "m"}},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertFalse(patched.called)
        self.assertEqual(plan["mode_used"], "basic")
        self.assertEqual(plan["selection_reason"], "within_budget_after_rules")
        self.assertFalse(plan["model_use"]["called"])

    def test_smart_consent_gate_and_redaction_disclosure(self):
        snapshot = self._over_budget_snapshot()
        base = {
            "mode": "smart",
            "budget_tokens": 1600,
            "model_config": {"base_url": "https://example.invalid/v1", "model": "test-model", "api_key": "sk-secret-key"},
        }
        with mock.patch.object(mp, "request_json_completion", side_effect=AssertionError("no consent")) as patched:
            no_consent = cf.build_context_plan(snapshot, "generic", base, workspace="/tmp/out", workspace_mode="plain")
        self.assertFalse(patched.called)
        self.assertEqual(no_consent["model_use"]["error_code"], "external_not_authorized")
        self.assertEqual(no_consent["mode_used"], "basic")
        disclosure = no_consent["model_use"]["disclosure"]
        self.assertEqual(disclosure["recipient_host"], "example.invalid")
        self.assertNotIn("sk-secret-key", json.dumps(no_consent, ensure_ascii=False))
        wrong_scope = cf.build_context_plan(
            snapshot,
            "generic",
            {**base, "allow_external": True, "external_consent_scope": "wrong"},
            workspace="/tmp/out",
            workspace_mode="plain",
        )
        self.assertEqual(wrong_scope["model_use"]["error_code"], "consent_scope_mismatch")
        # candidates sent must be redacted and exclude tools/system; capture call args
        captured = {"messages": []}

        def fake_completion(config, messages, max_tokens=1800):
            captured["messages"].append(messages[1]["content"])
            payload = json.loads(messages[1]["content"])
            ids = payload["allowed_ids"]
            picked = ids[:2]
            return {
                "document": {
                    "selections": [
                        {"id": item_id, "priority": 88, "category": "constraint", "status": "active", "related_ids": []}
                        for item_id in picked
                    ]
                },
                "model": "test-model",
                "endpoint_host": "example.invalid",
                "raw_chars": 10,
            }

        with mock.patch.object(mp, "request_json_completion", side_effect=fake_completion) as patched:
            plan = cf.build_context_plan(
                snapshot,
                "generic",
                {
                    **base,
                    "allow_external": True,
                    "external_consent_scope": disclosure["scope_sha256"],
                },
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertTrue(patched.called)
        self.assertEqual(plan["mode_used"], "smart")
        self.assertEqual(plan["selection_reason"], "smart_model_selection")
        self.assertTrue(plan["model_use"]["called"])
        sent = "\n".join(captured["messages"])
        self.assertNotIn("C:\\Users\\alice", sent)
        self.assertNotIn("sk-1234567890abcdef", sent)
        self.assertIn("<local_path>", sent)
        self.assertIn("<secret>", sent)
        self.assertIn("sk-secret-key", json.dumps(base))  # config only, never plan report
        self.assertNotIn("sk-secret-key", json.dumps(plan, ensure_ascii=False))
        self.assertTrue(plan["selected"])
        self.assertLessEqual(plan["budgeted_tokens"], plan["budget_tokens"])

    def test_invalid_model_output_falls_back_and_keeps_pinned(self):
        snapshot = self._over_budget_snapshot()
        base = {
            "mode": "smart",
            "budget_tokens": 1600,
            "pinned_ids": ["n3"],
            "model_config": {"base_url": "https://example.invalid/v1", "model": "test-model"},
        }
        preview = cf.build_context_plan(snapshot, "generic", base, workspace="/tmp/out", workspace_mode="plain")
        scope = preview["model_use"]["disclosure"]["scope_sha256"]

        def bad_completion(config, messages, max_tokens=1800):
            payload = json.loads(messages[1]["content"])
            first = payload["allowed_ids"][0]
            return {
                "document": {"selections": [{"id": first, "priority": 99, "category": "other", "status": "active", "summary": "injected text"}]},
                "model": "test-model",
                "endpoint_host": "example.invalid",
                "raw_chars": 50,
            }

        with mock.patch.object(mp, "request_json_completion", side_effect=bad_completion):
            plan = cf.build_context_plan(
                snapshot,
                "generic",
                {**base, "allow_external": True, "external_consent_scope": scope},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertEqual(plan["mode_used"], "basic")
        self.assertIn("smart_fallback_", plan["selection_reason"])
        self.assertEqual(plan["model_use"]["error_code"], "unexpected_fields")
        selected_refs = {item["id"] for item in plan["selected"]} | {
            (item.get("native_ref") or {}).get("value") for item in plan["selected"]
        }
        self.assertIn("n3", selected_refs)
        self.assertNotIn("injected text", plan["_payload"]["handoff_text"])
        self.assertLessEqual(plan["budgeted_tokens"], plan["budget_tokens"])

    def test_long_message_slice_ids_and_chunking(self):
        long_text = "".join(f"第{i:03d}段：需要检查的关键约束与错误信息。" for i in range(240))
        turns = make_turns(
            [
                {"turn_id": "T-0001", "role": "user", "content": long_text, "native_ref": {"value": "n1"}},
                {"turn_id": "T-0002", "role": "user", "content": "另一个很长的问题描述。" * 420, "native_ref": {"value": "n2"}},
                {"turn_id": "T-0003", "role": "assistant", "content": "最后一条简短答复。", "native_ref": {"value": "n3"}},
            ]
        )
        snapshot = make_snapshot(turns)
        rec = ch.build_records(snapshot)
        slice_target = rec[0]["slices"][2]["id"]
        base = {
            "mode": "smart",
            "budget_tokens": 3200,
            "model_config": {"base_url": "https://example.invalid/v1", "model": "test-model"},
        }
        preview = cf.build_context_plan(snapshot, "generic", base, workspace="/tmp/out", workspace_mode="plain")
        disclosure = preview["model_use"]["disclosure"]
        calls = []

        def chunk_reply(config, messages, max_tokens=1800):
            payload = json.loads(messages[1]["content"])
            allowed = payload["allowed_ids"]
            calls.append(allowed)
            if slice_target in allowed:
                picked = [slice_target]
                if "n3" in allowed:
                    picked.append("n3")
            else:
                others = [item for item in allowed if not item.startswith("codex:session-1:T-0001#")]
                picked = others[:1] or allowed[:1]
            return {
                "document": {
                    "selections": [
                        {"id": item_id, "priority": 95, "category": "constraint", "status": "confirmed", "related_ids": []}
                        for item_id in picked
                    ]
                },
                "model": "test-model",
                "endpoint_host": "example.invalid",
                "raw_chars": 20,
            }

        with mock.patch.object(mp, "request_json_completion", side_effect=chunk_reply) as patched:
            plan = cf.build_context_plan(
                snapshot,
                "generic",
                {**base, "allow_external": True, "external_consent_scope": disclosure["scope_sha256"]},
                workspace="/tmp/out",
                workspace_mode="plain",
            )
        self.assertTrue(patched.called)
        self.assertGreaterEqual(len(calls), 2)
        flat_allowed = {item for chunk in calls for item in chunk}
        self.assertIn(slice_target, flat_allowed)
        selected_slices = [item for item in plan["selected"] if item.get("slice")]
        self.assertTrue(selected_slices)
        slice_item = selected_slices[0]
        message_id = slice_item["message_id"]
        source_record = next(r for r in rec if r["id"] == message_id)
        expected_meta = next(
            s for s in source_record["slices"] if s["index"] == slice_item["slice"]["index"]
        )
        self.assertEqual(slice_item["slice"]["start"], expected_meta["start"])
        self.assertEqual(slice_item["slice"]["end"], expected_meta["end"])
        self.assertEqual(slice_item["content_sha256"], expected_meta["sha256"])
        self.assertLessEqual(plan["budgeted_tokens"], plan["budget_tokens"])
        # preferred model slices are chosen first by the local slice selector
        fake_entry = {
            "slices": source_record["slices"],
            "content": source_record["content"],
        }
        preferred = cf._slice_indices_for_entry(fake_entry, 10_000, preferred=[2])
        self.assertEqual(preferred, [2])

    def test_model_provider_connection_check_minimal(self):
        payloads = []

        def fake_post(url, payload, api_key, timeout):
            payloads.append((url, payload, api_key))
            return {"choices": [{"message": {"content": "ok"}}]}

        with mock.patch.object(mp, "_post_json", side_effect=fake_post):
            result = mp.check_connection(
                {"base_url": "https://api.example.invalid/v1", "model": "m1", "api_key": "sk-test"}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["endpoint_host"], "api.example.invalid")
        url, payload, key = payloads[0]
        self.assertTrue(url.endswith("/chat/completions"))
        self.assertEqual(payload["messages"], [{"role": "user", "content": "ping"}])
        self.assertEqual(payload["max_tokens"], 1)
        self.assertNotIn("sk-test", json.dumps(result))
        with self.assertRaises(mp.ModelProviderError) as ctx:
            mp.validate_config({"base_url": "ftp://x", "model": "m"})
        self.assertEqual(ctx.exception.code, "bad_model_config")
        store = mp.InMemoryCredentialStore()
        stored = store.set("k", "secret")
        self.assertFalse(stored["persisted"])
        self.assertEqual(store.get("k"), "secret")


class HistoryAndMcpTests(unittest.TestCase):
    def _passport(self, root):
        turns = make_turns(
            [
                ("user", "请实现预约模块，文件名 booking.py"),
                ("assistant", "方案A：booking.py 本地JSON；方案B：SQLite。"),
                ("user", "第二个"),
                {
                    "role": "tool",
                    "content": "",
                    "tool_calls": [
                        {
                            "call_id": "call-1",
                            "name": "shell",
                            "arguments": {"command": "pytest booking.py"},
                            "result_excerpt": "AssertionError: booking limit failed in booking.py",
                        }
                    ],
                },
                ("user", "长消息开始 " + "".join(f"seg{i:03d}-" for i in range(260)) + " 长消息结束"),
                ("assistant", "好的，改用本地文件 booking.py。"),
            ]
        )
        snapshot = make_snapshot(turns)
        passport = make_passport(root, snapshot)
        return passport, snapshot

    def test_history_materials_index_and_segments(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport, snapshot = self._passport(root / "passport")
            plan = cf.build_context_plan(
                snapshot, "generic", {"budget_tokens": 8000}, workspace=str(root / "out"), workspace_mode="plain"
            )
            materials = root / "out"
            info = cf.write_plan_history(passport, plan, materials)
            index = json.loads((materials / "history" / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(index["schema_version"], ch.HISTORY_SCHEMA)
            self.assertEqual(index["record_count"], 6)
            self.assertTrue(index["pages"])
            self.assertTrue((materials / "history" / "README.md").is_file())
            self.assertEqual(info["page_count"], len(index["pages"]))
            records = ch.build_records(snapshot)
            by_id = {item["id"]: item for item in index["entries"]}
            for record in records:
                entry = by_id[record["id"]]
                self.assertEqual(entry["content_sha256"], record["content_sha256"])
                self.assertTrue((materials / entry["path"]).is_file())
            long_record = next(r for r in records if r["turn_id"] == "T-0005")
            long_entry = by_id[long_record["id"]]
            self.assertTrue(long_entry["slices"])
            for slice_meta in long_entry["slices"]:
                piece = long_record["content"][slice_meta["start"] : slice_meta["end"]]
                self.assertEqual(ch.sha256_text(piece), slice_meta["sha256"])
            segment_text = "\n".join(
                (materials / page["path"]).read_text(encoding="utf-8") for page in index["pages"]
            )
            self.assertIn("booking.py", segment_text)
            self.assertIn("长消息结束", segment_text)
            self.assertIn("AssertionError: booking limit failed", segment_text)
            self.assertIn("selected_before", index["entries"][0])

    def test_mcp_search_filters_context_and_response_budget(self):
        with tempfile.TemporaryDirectory() as td:
            passport, snapshot = self._passport(Path(td) / "passport")
            tools = mcp.PassportTools(passport)
            legacy = tools.call("passport_search_messages", {"query": "booking.py"})
            self.assertGreaterEqual(legacy["total"], 1)
            self.assertIn("turn_id", legacy["matches"][0])
            self.assertLessEqual(legacy["response_tokens"], 2000)
            filtered = tools.search_messages("booking.py", role="user")
            self.assertTrue(all(hit["role"] == "user" for hit in filtered["matches"]))
            by_session = tools.search_messages("booking.py", session_id="session-1", filename="booking.py")
            self.assertGreaterEqual(by_session["total"], 1)
            wrong_session = tools.search_messages("booking.py", session_id="other")
            self.assertEqual(wrong_session["total"], 0)
            tool_hits = tools.search_messages("AssertionError")
            self.assertTrue(any(hit["role"] == "tool" for hit in tool_hits["matches"]))
            self.assertTrue(any(hit["field"].startswith("tool_") for hit in tool_hits["matches"]))
            with_ctx = tools.search_messages("第二个", context_rounds=2)
            self.assertTrue(with_ctx["matches"][0]["context"])
            self.assertTrue(any(item["role"] == "assistant" for item in with_ctx["matches"][0]["context"]))
            # paging long turn
            long_id = "T-0005"
            page1 = tools.get_turn(long_id, offset=0, max_chars=200, max_tokens=500)
            self.assertEqual(page1["content_range"], [0, 200])
            self.assertIsNotNone(page1["next_offset"])
            page2 = tools.get_turn(long_id, offset=page1["next_offset"], max_chars=200, max_tokens=500)
            self.assertEqual(page2["content_offset"], 200)
            full = tools.get_turn(long_id)["content"]
            self.assertEqual(page1["content"] + page2["content"], full[: page2["content_range"][1]])
            self.assertLessEqual(page1["response_tokens"], 500)
            # context tool
            ctx = tools.call("passport_get_context", {"turn_id": "T-0003", "before": 1, "after": 1})
            self.assertEqual(len(ctx["turns"]), 3)
            anchor = next(item for item in ctx["turns"] if item["is_anchor"])
            self.assertEqual(anchor["turn_id"], "T-0003")
            # budget cap limits hits/pages
            many = tools.search_messages("booking.py", limit=100, max_tokens=200)
            self.assertLessEqual(many["response_tokens"], 400)
            self.assertIsNotNone(many["next_offset"])
            self.assertTrue(many["truncated"])
            # filters in list_turns
            listed = tools.list_turns(role="user", session_id="session-1")
            self.assertTrue(listed["turns"])
            self.assertTrue(all(turn["role"] == "user" for turn in listed["turns"]))
            with self.assertRaises(mcp.PassportMcpError):
                tools.get_context(turn_id="T-9999")


if __name__ == "__main__":
    unittest.main()
