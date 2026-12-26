"""Phase 18 D1-D7 / U3: rule-based, evidence-bound draft extraction.

Every assertion is about candidates, coordinates and non-canonical output. No
model is called and no canonical memory file is written.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import draft_extract as dx  # noqa: E402


def message_record(role: str, text: str) -> dict:
    block_type = "input_text" if role == "user" else "output_text"
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": block_type, "text": text}],
        },
    }


def extract(records: list[dict]) -> dict:
    return dx.extract_drafts(
        records,
        list(range(1, len(records) + 1)),
        session_id="thread-draft-test",
    )


def items_of(document: dict, kind: str) -> list[dict]:
    return [item for item in document["items"] if item.get("kind") == kind]


class DraftExtractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-drafts-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_d1_last_user_request_is_current_with_line(self) -> None:
        document = extract(
            [message_record("user", "请修复预约页的冲突校验。")]
        )
        tasks = items_of(document, "task")
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task["task_kind"], "current")
        self.assertEqual(task["confidence"], "medium")
        self.assertEqual(task["evidence"][0]["line"], 1)
        self.assertEqual(task["evidence"][0]["record_ordinal"], 0)
        self.assertIn("修复", task["evidence"][0]["quote"])
        self.assertEqual(document["rules_version"], "draft-rules.v1")
        self.assertFalse(document["canonical"])

    def test_d2_change_of_mind_supersedes_earlier_request(self) -> None:
        document = extract(
            [
                message_record("user", "请实现方案 A 的预约校验。"),
                message_record("user", "不要实现 A 了，改成方案 B 的预约校验。"),
            ]
        )
        tasks = items_of(document, "task")
        self.assertGreaterEqual(len(tasks), 2)
        self.assertEqual(tasks[-1]["task_kind"], "current")
        self.assertIn("方案 B", tasks[-1]["text"])
        old = tasks[0]
        self.assertEqual(old["task_kind"], "superseded")
        self.assertEqual(old["confidence"], "low")
        self.assertEqual(old["superseded_by"], tasks[-1]["id"])

    def test_d3_assistant_explicit_list_is_next_low(self) -> None:
        document = extract(
            [
                message_record("user", "请检查预约冲突的校验逻辑。"),
                message_record(
                    "assistant",
                    "计划：\n- 检查预约表单的校验逻辑\n- 运行预约冲突的回归测试",
                ),
            ]
        )
        next_items = [
            item for item in items_of(document, "task") if item["task_kind"] == "next"
        ]
        self.assertEqual(len(next_items), 2)
        for item in next_items:
            self.assertEqual(item["confidence"], "low")
            self.assertEqual(item["evidence"][0]["line"], 2)

    def test_d3b_assistant_prose_is_not_split_into_todos(self) -> None:
        document = extract(
            [
                message_record("user", "请检查预约冲突。"),
                message_record(
                    "assistant",
                    "我会先检查表单校验逻辑，然后运行预约冲突的回归测试。",
                ),
            ]
        )
        next_items = [
            item for item in items_of(document, "task") if item["task_kind"] == "next"
        ]
        self.assertEqual(next_items, [])

    def test_d4_explicit_decision_and_rationale(self) -> None:
        document = extract(
            [message_record("user", "我们决定采用方案 A，因为更简单。")]
        )
        decisions = items_of(document, "decision")
        self.assertEqual(len(decisions), 1)
        decision = decisions[0]
        self.assertEqual(decision["status"], "decided")
        self.assertIn(decision["confidence"], ("medium", "high"))
        self.assertEqual(decision["rationale"], "更简单。")
        self.assertEqual(decision["evidence"][0]["line"], 1)
        self.assertEqual(decision["evidence"][0]["quote"], "我们决定采用方案 A，因为更简单。")

    def test_d5_comparison_without_choice_is_proposed(self) -> None:
        document = extract(
            [message_record("user", "我们可以比较方案 A 和方案 B 的各有利弊。")]
        )
        decisions = items_of(document, "decision")
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["status"], "proposed")
        self.assertEqual(decisions[0]["confidence"], "low")

    def test_d6_every_item_has_verifiable_evidence(self) -> None:
        records = [
            message_record("user", "请修复预约页的冲突校验。"),
            message_record("user", "以后每次提交前必须运行回归测试。"),
            message_record("assistant", "计划：\n- 检查预约表单的校验逻辑"),
        ]
        document = extract(records)
        self.assertTrue(document["items"])
        for item in document["items"]:
            self.assertTrue(item["evidence"])
            evidence = item["evidence"][0]
            self.assertIsInstance(evidence["line"], int)
            self.assertGreaterEqual(evidence["line"], 1)
            source = records[evidence["line"] - 1]
            original = source["payload"]["content"][0]["text"]
            self.assertIn(evidence["quote"].rstrip("…"), original)
            self.assertLessEqual(len(evidence["quote"]), 300)

    def test_d7_dedupe_and_limit(self) -> None:
        records = [
            message_record("user", "请修复预约页的冲突校验。"),
            message_record("user", "请修复预约页的冲突校验。   "),
        ]
        records += [
            message_record("user", f"请修复预约页的第 {index} 个日期校验问题。")
            for index in range(1, 25)
        ]
        document = extract(records)
        tasks = items_of(document, "task")
        self.assertEqual(len(tasks), 20)
        self.assertEqual(len({item["text"] for item in tasks}), 20)
        self.assertIn("第 24 个日期校验问题", tasks[-1]["text"])
        self.assertFalse(any("冲突校验" in item["text"] for item in tasks))
        self.assertIn("task_limit_reached:20", document["limitations"])

    def test_u3_write_drafts_never_creates_canonical_memory(self) -> None:
        document = extract([message_record("user", "请修复预约页的冲突校验。")])
        written = dx.write_drafts(self.temp, document)
        self.assertEqual(written["status"], "draft")
        self.assertFalse(written["canonical"])
        self.assertTrue((self.temp / dx.DRAFTS_JSON).is_file())
        self.assertTrue((self.temp / dx.DRAFTS_MD).is_file())
        report = json.loads(
            (self.temp / dx.REPORT_JSON).read_text(encoding="utf-8")
        )
        self.assertEqual(report["rules_version"], "draft-rules.v1")
        self.assertTrue(report["canonical_memory_unchanged"])
        self.assertFalse((self.temp / "memory" / "task.json").exists())
        self.assertFalse((self.temp / "memory" / "decisions.json").exists())
        markdown = (self.temp / dx.DRAFTS_MD).read_text(encoding="utf-8")
        self.assertIn("不是正式开发记忆", markdown)
        self.assertIn("line 1", markdown)


if __name__ == "__main__":
    unittest.main(verbosity=2)
