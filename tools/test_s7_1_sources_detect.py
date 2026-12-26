"""S7-1: read-only source detection for the landing page.

Run: python tools/test_s7_1_sources_detect.py -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402


class SourceDetectTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-s7-1-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)

    def test_01_empty_home_has_no_sources_and_a_default_output(self):
        data = host.detect_sources(self.tmp, env={})
        rows = {row["source"]: row for row in data["sources"]}
        self.assertEqual(set(rows), {"claude", "codex", "trae"})
        self.assertFalse(rows["claude"]["found"])
        self.assertFalse(rows["codex"]["found"])
        # TRAE 是可选的本地应用，机器上装了就会 found；这里只要求结构正确。
        self.assertIn("found", rows["trae"])
        self.assertIsNone(rows["trae"]["sessions"])
        self.assertIn("zstd", data)
        self.assertTrue(data["defaults"]["detach_out"].startswith(str(self.tmp)))
        self.assertIn("交接包-", data["defaults"]["detach_out"])

    def test_02_claude_projects_directory_is_found(self):
        projects = self.tmp / ".claude" / "projects"
        projects.mkdir(parents=True)
        rows = {row["source"]: row for row in host.detect_sources(self.tmp, env={})["sources"]}
        self.assertTrue(rows["claude"]["found"])
        self.assertEqual(rows["claude"]["path"], str(self.tmp / ".claude"))
        self.assertEqual(rows["claude"]["sessions"], 0)

    def test_03_codex_cn_directory_is_found(self):
        (self.tmp / ".codex-cn").mkdir()
        rows = {row["source"]: row for row in host.detect_sources(self.tmp, env={})["sources"]}
        self.assertTrue(rows["codex"]["found"])
        self.assertEqual(rows["codex"]["path"], str(self.tmp / ".codex-cn"))

    def test_04_explicit_env_homes_win(self):
        explicit = self.tmp / "custom-claude"
        (explicit / "projects").mkdir(parents=True)
        (self.tmp / ".claude" / "projects").mkdir(parents=True)
        rows = {
            row["source"]: row
            for row in host.detect_sources(
                self.tmp, env={"CLAUDE_CONFIG_DIR": str(explicit)}
            )["sources"]
        }
        self.assertEqual(rows["claude"]["path"], str(explicit))

    def test_05_route_and_ui_markers_exist(self):
        source = (TOOLS / "agenttransfer_host.py").read_text(encoding="utf-8")
        self.assertIn('"sources/detect"', source)
        html = (TOOLS.parent / "app" / "host" / "index.html").read_text(encoding="utf-8")
        script = (TOOLS.parent / "app" / "host" / "host.js").read_text(encoding="utf-8")
        self.assertIn('id="panel-choose"', html)
        self.assertIn('id="btn-choose-give"', html)
        self.assertIn('id="btn-choose-receive"', html)
        self.assertIn("sources/detect", script)
        self.assertIn("detect-list", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
