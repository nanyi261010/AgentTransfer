"""Phase-5 release checks: rebuilt ZIP, report-driven page, two gates.

Run: python tools/test_phase5_delivery.py -v
"""
from __future__ import annotations

import hashlib
import json
import sys
import unittest
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

PKG_ZIP = ROOT / "dist" / "archive" / "AgentTransfer-0.4.1.zip"
OLD_ZIP = ROOT / "dist" / "archive" / "AgentTransfer-0.4.0.zip"
PKG_INFO = ROOT / "dist" / "phase5" / "package-info.json"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"
SAMPLE = ROOT / "sample" / "lab-booking"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Phase5DeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not PKG_ZIP.exists():
            raise unittest.SkipTest("先运行 tools/build_phase4_package.py")
        cls.info = json.loads(PKG_INFO.read_text(encoding="utf-8"))

    def test_01_zip_and_sidecar(self):
        self.assertEqual(self.info["package_version"], "0.4.1")
        digest = sha256_file(PKG_ZIP)
        self.assertEqual(digest, self.info["zip"]["sha256"])
        sidecar = PKG_ZIP.with_name(PKG_ZIP.name + ".sha256")
        self.assertTrue(sidecar.is_file())
        self.assertEqual(sidecar.read_text(encoding="utf-8").split()[0], digest)

    def test_02_old_release_is_retained(self):
        self.assertTrue(OLD_ZIP.is_file(), "0.4.0 must stay available")

    def test_03_zip_layout_and_repeat_safe_tools(self):
        with zipfile.ZipFile(PKG_ZIP) as zf:
            names = zf.namelist()
            prefix = "AgentTransfer-0.4.1/"
            self.assertTrue(names and all(name.startswith(prefix) for name in names))
            html = zf.read(prefix + "AgentTransfer.html").decode("utf-8")
            self.assertIn("读取实际接收报告", html)
            self.assertIn("receive-report.json", html)
            self.assertIn("工作区检查（可在提交前）", html)
            self.assertIn("指定首次提交验收（提交后）", html)
            self.assertNotIn("<script src=", html)
            self.assertNotIn('rel="stylesheet"', html)
            guide = zf.read(prefix + "接手说明.md").decode("utf-8")
            self.assertIn("六步接手", guide)
            self.assertIn("已有接手进度", guide)
            accept = zf.read(prefix + "验收步骤.md").decode("utf-8")
            self.assertIn("--check workspace", accept)
            self.assertIn("--check first-commit", accept)
            cli = zf.read(prefix + "tools/agenttransfer.py").decode("utf-8")
            for needle in ("cleanup_created_worktree", "verify_existing_workspace", "acquire_apply_lock"):
                self.assertIn(needle, cli)
            gate = zf.read(prefix + "tools/review_gate.py").decode("utf-8")
            self.assertIn('"first-commit"', gate.replace("'", '"'))
            self.assertIn("git archive", gate)

    def test_04_manifest_and_sums(self):
        with zipfile.ZipFile(PKG_ZIP) as zf:
            prefix = "AgentTransfer-0.4.1/"
            manifest = json.loads(zf.read(prefix + "package-manifest.json"))
            for item in manifest["files"]:
                data = zf.read(prefix + item["path"])
                self.assertEqual(len(data), item["bytes"], item["path"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"], item["path"])
            for line in zf.read(prefix + "SHA256SUMS.txt").decode("utf-8").splitlines():
                if not line.strip():
                    continue
                expected, rel = line.split("  ", 1)
                self.assertEqual(hashlib.sha256(zf.read(prefix + rel.strip())).hexdigest(), expected, rel)

    def test_05_frozen_business_tests_are_byte_identical(self):
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
        for rel, expected in baseline["test_hashes"].items():
            self.assertEqual(sha256_file(SAMPLE / rel), expected, rel)
        data = baseline["data_file"]
        self.assertEqual(sha256_file(SAMPLE / data["path"]), data["sha256"], data["path"])

    def test_06_drill_and_off_machine_records_are_separate(self):
        drill = json.loads((ROOT / "dist" / "phase5" / "drill-same-machine.json").read_text(encoding="utf-8"))
        self.assertEqual(drill["mode"], "same-machine-drill")
        self.assertTrue(all(step["result"] == "pass" for step in drill["steps"]))
        off = json.loads((ROOT / "dist" / "phase5" / "off-machine-pending.json").read_text(encoding="utf-8"))
        self.assertEqual(off["mode"], "real-person-off-machine")
        self.assertEqual(off["status"], "pending")
        self.assertTrue(all(value is None for value in off["fields"].values()))

    def test_07_browser_uses_the_real_repeat_report(self):
        browser = json.loads((ROOT / "dist" / "phase5" / "browser-check.json").read_text(encoding="utf-8"))
        self.assertTrue(browser["passed"])
        self.assertTrue(all(item["ok"] for item in browser["assertions"]))
        self.assertTrue(browser["applied_report"]["repeat"])
        self.assertEqual(browser["applied_report"]["commits_ahead"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
