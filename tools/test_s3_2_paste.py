"""S3-2: clipboard paste parsing into turns (manual_paste / unverified).

Run: python tools/test_s3_2_paste.py -v
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
import paste_parse as pp  # noqa: E402

SAMPLE_TEXT = """用户：把默认时长改成 90 分钟。
助手：好的，先改默认值，再补上限校验。
User: 上限是多少？
Assistant: 最多 120 分钟，121 要拒绝。
"""


class PasteParserTests(unittest.TestCase):
    def test_role_markers_preserve_order_and_multiline(self) -> None:
        parsed = pp.parse_pasted_text(SAMPLE_TEXT)
        self.assertEqual(parsed["stats"]["turn_count"], 4)
        self.assertEqual(
            [segment["role"] for segment in parsed["segments"]],
            ["user", "assistant", "user", "assistant"],
        )
        self.assertIn("90 分钟", parsed["segments"][0]["text"])
        self.assertIn("121 要拒绝", parsed["segments"][3]["text"])
        self.assertEqual(parsed["stats"]["marker_count"], 4)
        self.assertIn("manual_paste_unverified_attribution", parsed["warnings"])

    def test_without_markers_keeps_unknown_role(self) -> None:
        parsed = pp.parse_pasted_text("先按 90 分钟做默认值。\n历史预约不要动。")
        self.assertEqual(parsed["stats"]["turn_count"], 1)
        self.assertEqual(parsed["segments"][0]["role"], "unknown")
        self.assertIn("paste_no_role_markers", parsed["warnings"])
        self.assertIn("paste_unknown_roles", parsed["warnings"])

    def test_empty_and_oversized_input_fail_closed(self) -> None:
        with self.assertRaises(pp.PasteError) as empty:
            pp.parse_pasted_text("   \n\n")
        self.assertEqual(empty.exception.code, "paste_empty")
        with self.assertRaises(pp.PasteError) as large:
            pp.parse_pasted_text("x" * (pp.MAX_PASTE_CHARS + 1))
        self.assertEqual(large.exception.code, "paste_too_large")


class PasteDetachTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s3-2-paste-")
        self.base = Path(self.temp.name)
        self.passport = self.base / "paste.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_detach_marks_turns_manual_paste_unverified(self) -> None:
        report = passport_cli.detach_paste(SAMPLE_TEXT, self.passport)
        self.assertEqual(report["source"], "paste")
        self.assertEqual(report["turn_source"], "manual_paste")
        self.assertEqual(report["attribution"], "unverified")
        self.assertEqual(report["turn_count"], 4)
        self.assertEqual(report["memory"]["decisions"]["status"], "missing")
        self.assertEqual(
            report["fidelity"]["layers"]["conversation"]["status"], "partial"
        )
        self.assertIn("manual_paste_unverified_attribution", report["warnings"])
        self.assertFalse(report["full_agent_transfer"])

        manifest = json.loads(
            (self.passport / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["source"]["kind"], "manual")
        self.assertEqual(manifest["fidelity"]["messages"], "partial")

        turns = [
            json.loads(line)
            for line in (self.passport / pc.TURNS_PATH).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(turns), 4)
        for turn in turns:
            self.assertEqual(turn["source"], "manual_paste")
            self.assertEqual(turn["attribution"], "unverified")
            self.assertEqual(turn["native_ref"]["kind"], "clipboard")
            self.assertEqual(turn["fidelity"], "partial")

        inspected = passport_cli.inspect_passport(self.passport)
        self.assertEqual(inspected["source_kind"], "manual")
        self.assertEqual(inspected["turn_count"], 4)
        self.assertEqual(
            inspected["fidelity"]["layers"]["conversation"]["status"], "partial"
        )
        self.assertTrue(
            any("attribution=unverified" in item for item in inspected["warnings"])
            or "manual_paste_unverified_attribution" in inspected["warnings"]
        )

    def test_cli_accepts_paste_file(self) -> None:
        source = self.base / "paste.txt"
        source.write_text(SAMPLE_TEXT, encoding="utf-8")
        out = self.base / "cli-paste.passport"
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = passport_cli.main(
                [
                    "detach",
                    "--source",
                    "paste",
                    "--paste-file",
                    str(source),
                    "--out",
                    str(out),
                ]
            )
        self.assertEqual(code, 0)
        self.assertTrue((out / "manifest.json").is_file())
        text = buffer.getvalue()
        self.assertIn("剪贴板粘贴（归属未核验）", text)
        self.assertIn("turn 数：4", text)

    def test_cli_rejects_paste_without_input(self) -> None:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = passport_cli.main(
                ["detach", "--source", "paste", "--out", str(self.passport)]
            )
        self.assertEqual(code, 2)
        self.assertIn("--paste-file", buffer.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
