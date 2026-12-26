"""S7-2/S7-8: give flow converges to one artifact, legacy export stays folded.

Static checks only: the UI is plain HTML/JS, and every existing id stays.
Run: python tools/test_s7_2_give_flow.py -v
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
HTML = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")


class GiveFlowStaticTest(unittest.TestCase):
    def test_01_single_give_flow_without_three_steps(self):
        self.assertNotIn('id="give-steps"', HTML)
        self.assertNotIn('data-give-step="preview"', HTML)
        self.assertNotIn('data-give-step="pack"', HTML)
        self.assertNotIn('id="btn-give-next"', HTML)
        self.assertNotIn("btn-give-next", JS)
        self.assertIn('id="give-source"', HTML)
        self.assertIn("function showGiveStep", JS)
        self.assertIn('$("give-source")', JS)

    def test_02_detach_card_is_moved_into_give_source_at_runtime(self):
        self.assertIn('id="detach-card"', HTML)
        self.assertIn('giveSource.appendChild($("detach-card"))', JS)

    def test_03_legacy_export_is_folded_and_keeps_ids(self):
        self.assertIn('id="give-legacy-export"', HTML)
        self.assertIn("高级：导出旧格式 .agenttransfer（兼容旧流程，一般不需要）", HTML)
        for marker in (
            'id="a-repo"',
            'id="a-handoff"',
            'id="btn-preview"',
            'id="preview-card"',
            'id="btn-export"',
            'id="export-card"',
            'id="give-sentence"',
            'id="btn-copy-sentence"',
            'id="give-preview"',
            'id="give-pack"',
        ):
            self.assertIn(marker, HTML)
        self.assertIn("S.giveSentence", JS)
        self.assertIn("用 AgentTransfer 打开就能接着做", JS)
        self.assertNotIn('showGiveStep("pack")', JS)

    def test_04_existing_ids_survive(self):
        for marker in (
            'id="detach-card"',
            'id="detach-claude-table"',
            'id="detach-codex-table"',
            'id="repo-path"',
            'id="root-path"',
            'id="detach-out"',
            'id="guard-card"',
            'id="prompt-text"',
            'id="btn-plan"',
            'id="btn-apply"',
            'id="btn-preview"',
            'id="btn-export"',
        ):
            self.assertIn(marker, HTML)

    def test_05_receive_step_is_slimmed_without_renames(self):
        self.assertIn('id="root-path-wrap"', HTML)
        self.assertIn('id="btn-toggle-root"', HTML)
        self.assertIn('id="detach-out-line"', HTML)
        self.assertIn('id="detach-out-wrap"', HTML)
        self.assertIn('id="fold-guard"', HTML)
        self.assertIn('id="fold-prompt"', HTML)
        self.assertIn("function guessRepoPath", JS)
        self.assertIn('$("btn-toggle-root").addEventListener', JS)
        self.assertIn("function mergeContinueCards", JS)
        self.assertIn('main.id = "continue-main"', JS)

    def test_06_panel_send_no_longer_promises_preview_pack(self):
        self.assertIn(
            "把当前会话剥离成 Agent Passport，保存到所选文件夹后即可交给对方；不需要填写仓库或 handoff 文件。",
            HTML,
        )
        self.assertNotIn("再预览、导出成一个包", HTML)
        self.assertIn("交接包已生成，位置：", JS)
        self.assertIn("继续检查 / 接手", JS)
        self.assertNotIn("下一步：预览与导出", HTML)


if __name__ == "__main__":
    unittest.main(verbosity=2)
