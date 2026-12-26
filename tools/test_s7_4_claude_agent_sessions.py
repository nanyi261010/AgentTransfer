"""S7-4: read Claude sessions stored by the desktop "local agent mode".

The desktop app nests a normal Claude Code home under
``%LOCALAPPDATA%/Claude-3p/local-agent-mode-sessions/<a>/<b>/<c>/.claude``.
Run: python tools/test_s7_4_claude_agent_sessions.py -v
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import claude_native as cn  # noqa: E402


class ClaudeAgentModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-s7-4-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.agent_base = self.tmp / "local-agent-mode-sessions"
        self.session_dir = (
            self.agent_base / "group" / "00000000" / "deadbeef"
            / ".claude" / "projects" / "session"
        )
        self.session_dir.mkdir(parents=True)
        self.session_id = "11111111-2222-3333-4444-555555555555"
        self.session_file = self.session_dir / (self.session_id + ".jsonl")
        records = [
            {"type": "queue-operation", "operation": "enqueue", "content": "做一个预约系统"},
            {"type": "user", "message": {"content": "帮我做预约"}},
            {
                "type": "assistant",
                "message": {
                    "id": "m1",
                    "content": [
                        {"type": "text", "text": "好"},
                        {"type": "tool_use", "id": "t1", "name": "Read"},
                    ],
                },
            },
        ]
        self.session_file.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in records) + "\n",
            encoding="utf-8",
        )
        self.home = self.tmp / "empty-home"
        self.home.mkdir()
        self.env = {
            "CLAUDE_AGENT_SESSIONS_DIR": str(self.agent_base),
            "LOCALAPPDATA": str(self.tmp / "no-local-appdata"),
        }

    def test_01_session_summaries_scan_agent_mode_roots(self):
        sessions, limitations = cn.session_summaries(self.home, env=self.env)
        self.assertEqual(len(sessions), 1, limitations)
        row = sessions[0]
        self.assertEqual(row["session_id"], self.session_id)
        self.assertEqual(row["records"], 3)
        self.assertEqual(row["tool_calls"], 1)
        self.assertEqual(row["preview"], "帮我做预约")

    def test_02_find_session_file_across_roots(self):
        found = cn.find_session_file(self.home, self.session_id, env=self.env)
        self.assertEqual(found.resolve(), self.session_file.resolve())

    def test_03_detection_counts_agent_mode_sessions(self):
        (self.tmp / ".claude").mkdir()
        data = host.detect_sources(self.tmp, env=self.env)
        claude = [row for row in data["sources"] if row["source"] == "claude"][0]
        self.assertTrue(claude["found"])
        self.assertEqual(claude["sessions"], 1)
        self.assertEqual(claude["path"], str(self.tmp / ".claude"))

    def test_04_selection_line_markers(self):
        html = (TOOLS.parent / "app" / "host" / "index.html").read_text(encoding="utf-8")
        script = (TOOLS.parent / "app" / "host" / "host.js").read_text(encoding="utf-8")
        self.assertIn('id="detach-selection-line"', html)
        self.assertIn("detach-selection-line", script)
        self.assertIn("scrollIntoView", script)
        self.assertIn('点下方“生成交接包”', script)

    def test_05_explicit_home_stays_isolated(self):
        local = self.tmp / "localappdata"
        mirrored = (
            local / "Claude-3p" / "local-agent-mode-sessions"
            / "group" / "00000000" / "deadbeef" / ".claude" / "projects" / "session"
        )
        mirrored.mkdir(parents=True)
        shutil.copy(self.session_file, mirrored / self.session_file.name)
        env = {"LOCALAPPDATA": str(local)}
        self.assertEqual(cn.claude_project_roots(self.home, env), [])
        sessions, _ = cn.session_summaries(self.home, env=env)
        self.assertEqual(sessions, [])

    def test_06_supported_versions_cover_desktop_sessions(self):
        for version in ("2.1.334", "2.1.345"):
            self.assertIn(version, cn.SUPPORTED_SESSION_VERSIONS)

    def test_07_desktop_metadata_and_environment_resolve_project_name(self):
        project = self.tmp / "AgentTransfer"
        project.mkdir()
        meta_dir = self.agent_base / "group" / "00000000"
        (meta_dir / "local_deadbeef-0000.json").write_text(
            json.dumps({
                "sessionId": "local_deadbeef-0000",
                "cliSessionId": self.session_id,
                "userSelectedFolders": [str(project)],
                "folderMountNames": {str(project): "AgentTransfer"},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        rows, limitations = cn.session_summaries(self.home, env=self.env)
        self.assertEqual(len(rows), 1, limitations)
        self.assertEqual(rows[0]["project_path"], str(project))
        self.assertEqual(rows[0]["project"], "AgentTransfer")

        # Environment attachment fallback when desktop metadata is absent.
        other_project = self.tmp / "Project_Passport"
        other_project.mkdir()
        sandbox = self.agent_base / "group" / "00000000" / "cafebabe"
        host_cwd = sandbox / "host-cwd"
        session_dir = sandbox / ".claude" / "projects" / "session"
        session_dir.mkdir(parents=True)
        other_id = "22222222-3333-4444-5555-666666666666"
        other_path = session_dir / f"{other_id}.jsonl"
        other_records = [
            {
                "type": "attachment",
                "attachment": {
                    "type": "environment",
                    "snapshot": {
                        "workingDirectory": str(host_cwd),
                        "additionalWorkingDirectories": [
                            str(sandbox / "outputs"),
                            str(other_project),
                        ],
                    },
                },
                "cwd": str(host_cwd),
                "sessionId": other_id,
            },
            {
                "type": "user",
                "version": "2.1.334",
                "cwd": str(host_cwd),
                "sessionId": other_id,
                "message": {"role": "user", "content": "继续"},
            },
        ]
        other_path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in other_records) + "\n",
            encoding="utf-8",
        )
        rows, _ = cn.session_summaries(self.home, env=self.env)
        by_id = {row["session_id"]: row for row in rows}
        self.assertEqual(by_id[other_id]["project_path"], str(other_project))
        self.assertEqual(by_id[other_id]["project"], "Project_Passport")
        self.assertTrue(by_id[other_id]["cwd"].endswith("host-cwd"))
        parsed = cn.parse_session_file(other_path, session_id=other_id)
        self.assertEqual(parsed["cwd"], str(other_project))
        self.assertEqual(parsed["project"], "Project_Passport")
        self.assertEqual(parsed["raw_cwd"], str(host_cwd))

        # A desktop chat without a selected or attached folder stays unassigned.
        sandbox2 = self.agent_base / "group" / "00000000" / "feedface"
        session_dir2 = sandbox2 / ".claude" / "projects" / "session"
        session_dir2.mkdir(parents=True)
        chat_id = "33333333-4444-5555-6666-777777777777"
        chat_cwd = sandbox2 / "host-cwd"
        chat_path = session_dir2 / f"{chat_id}.jsonl"
        chat_path.write_text(
            json.dumps({
                "type": "user",
                "version": "2.1.334",
                "cwd": str(chat_cwd),
                "sessionId": chat_id,
                "message": {"role": "user", "content": "聊聊"},
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        rows, _ = cn.session_summaries(self.home, env=self.env)
        by_id = {row["session_id"]: row for row in rows}
        self.assertIsNone(by_id[chat_id]["project_path"])
        self.assertIsNone(by_id[chat_id]["project"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
