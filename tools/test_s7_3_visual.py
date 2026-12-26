"""S7-3: visual subtraction stays CSS-only and keeps the banner id.

Run: python tools/test_s7_3_visual.py -v
"""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "app" / "host" / "host.css").read_text(encoding="utf-8")


class VisualSubtractionTest(unittest.TestCase):
    def test_01_about_panel_replaces_the_top_tech_banner(self):
        self.assertIn('<details class="about" id="host-banner">', HTML)
        self.assertIn("<summary>这是什么？</summary>", HTML)
        self.assertNotIn('class="banner" id="host-banner"', HTML)

    def test_02_typography_and_spacing(self):
        self.assertIn("body { font-size: 14px; line-height: 1.6; }", CSS)
        self.assertIn(".hint { font-size: 13px; line-height: 1.6; }", CSS)
        self.assertIn(".card { margin-bottom: 24px; }", CSS)

    def test_03_three_status_colors(self):
        self.assertIn(".pill.info { color: var(--muted)", CSS)
        self.assertIn(".pill.warn { color: var(--bad)", CSS)
        self.assertIn(".warn-line { color: #7f1d1d", CSS)

    def test_04_one_primary_action_per_screen(self):
        self.assertIn('<button class="btn demo-btn" id="btn-demo"', HTML)
        self.assertIn('<button class="btn ghost" id="btn-pick-bundle"', HTML)
        self.assertIn('<button class="btn ghost" id="btn-open-trae"', HTML)


if __name__ == "__main__":
    unittest.main(verbosity=2)
