"""Phase-4 delivery checks that do not need a browser.

Run: python tools/test_phase4_delivery.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import mini_schema  # noqa: E402
import review_gate  # noqa: E402
from agenttransfer import read_bundle  # noqa: E402

SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
PKG_ZIP = ROOT / "dist" / "archive" / "AgentTransfer-0.4.0.zip"


class MiniSchemaTest(unittest.TestCase):
    def test_accepts_real_handoff(self):
        handoff = read_bundle(BUNDLE)["handoff"]
        mini_schema.validate(handoff, json.loads(SCHEMA.read_text(encoding="utf-8")))

    def test_rejects_missing_required_field(self):
        handoff = read_bundle(BUNDLE)["handoff"]
        broken = dict(handoff)
        broken.pop("current_task")
        with self.assertRaises(mini_schema.SchemaValidationError):
            mini_schema.validate(broken, json.loads(SCHEMA.read_text(encoding="utf-8")))


class ReviewGateHashTest(unittest.TestCase):
    def test_accepts_crlf_checkout(self):
        source = ROOT / "sample" / "lab-booking" / "tests" / "test_booking_limits.py"
        expected = review_gate.sha256_file(source)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "test_booking_limits.py"
            target.write_bytes(source.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
            result = review_gate.hash_check(target, expected, "hash:test_booking_limits.py")
            self.assertEqual(result["result"], "pass")
            self.assertTrue(result.get("eol_normalized"))

    def test_rejects_real_edit(self):
        source = ROOT / "sample" / "lab-booking" / "tests" / "test_booking_limits.py"
        expected = review_gate.sha256_file(source)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "test_booking_limits.py"
            target.write_bytes(source.read_bytes() + b"\n# tampered\n")
            result = review_gate.hash_check(target, expected, "hash:test_booking_limits.py")
            self.assertEqual(result["result"], "fail")


class DesktopPackageTest(unittest.TestCase):
    def test_zip_layout_and_bundle_bytes(self):
        self.assertTrue(PKG_ZIP.exists(), "先运行 tools/build_phase4_package.py")
        with zipfile.ZipFile(PKG_ZIP) as zf:
            names = zf.namelist()
            prefix = "AgentTransfer-0.4.0/"
            self.assertTrue(names and all(name.startswith(prefix) for name in names))
            self.assertEqual(zf.read(prefix + "handoff.agenttransfer"), BUNDLE.read_bytes())
            html = zf.read(prefix + "AgentTransfer.html").decode("utf-8")
            self.assertIn(read_bundle(BUNDLE)["sha256"], html)
            self.assertNotIn("<script src=", html)
            self.assertNotIn('rel="stylesheet"', html)
            self.assertIn("五步接手", zf.read(prefix + "接手说明.md").decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
