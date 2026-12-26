"""S7-8: truthful Claude titles and the noise-free give flow.

Run: python tools/test_s7_8_titles_give_ux.py -v
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import claude_native as cn  # noqa: E402
import passport as pp  # noqa: E402


def write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


def user_record(content) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}}


class ClaudeTitleTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-s7-8-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.agent_base = self.tmp / "local-agent-mode-sessions"
        self.session_dir = (
            self.agent_base / "group" / "00000000" / "deadbeef"
            / ".claude" / "projects" / "session"
        )
        self.session_dir.mkdir(parents=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {
            "CLAUDE_AGENT_SESSIONS_DIR": str(self.agent_base),
            "LOCALAPPDATA": str(self.tmp / "no-local-appdata"),
        }

    def write_local_meta(self, name: str, data) -> Path:
        directory = self.agent_base / "group" / "00000000"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def summaries(self, home: Path | None = None, env: dict | None = None) -> list[dict]:
        rows, _ = cn.session_summaries(
            home or self.home, env=self.env if env is None else env
        )
        return rows

    def test_01_desktop_title_maps_current_and_previous_ids(self):
        self.write_local_meta("local_a.json", {
            "title": "参赛作品功能漏洞审查",
            "cliSessionId": "sess-a",
            "previousCliSessionIds": ["sess-old", "sess-older"],
        })
        for session_id in ("sess-a", "sess-old", "sess-older"):
            write_jsonl(
                self.session_dir / f"{session_id}.jsonl",
                [user_record("帮我检查漏洞")],
            )
        rows = self.summaries()
        self.assertEqual(len(rows), 3)
        self.assertEqual({row["session_id"] for row in rows}, {"sess-a", "sess-old", "sess-older"})
        for row in rows:
            self.assertEqual(row["title"], "参赛作品功能漏洞审查")
            self.assertEqual(row["title_source"], "desktop_title")

    def test_02_desktop_title_ignores_empty_none_and_corrupt_json(self):
        self.write_local_meta("local_bad.json", "{not valid json")
        self.write_local_meta("local_none.json", {"title": "None", "cliSessionId": "sess-none"})
        self.write_local_meta("local_empty.json", {"title": "   ", "cliSessionId": "sess-empty"})
        self.write_local_meta("local_null.json", {"title": None, "cliSessionId": "sess-null"})
        for session_id in ("sess-none", "sess-empty", "sess-null"):
            write_jsonl(
                self.session_dir / f"{session_id}.jsonl",
                [user_record("真实问题")],
            )
        rows, limitations = cn.session_summaries(self.home, env=self.env)
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["title"], "")
            self.assertEqual(row["title_source"], "first_message")
            self.assertEqual(row["preview"], "真实问题")
        text = "\n".join(limitations)
        self.assertIn("local_bad.json", text)
        self.assertIn("无法解析", text)

    def test_03_agent_meta_description_is_used_for_subsession(self):
        session_file = write_jsonl(
            self.session_dir / "agent-sub1.jsonl",
            [user_record("审查一下")],
        )
        (session_file.with_name("agent-sub1.meta.json")).write_text(
            json.dumps({"description": "审查 guard 与验收门"}, ensure_ascii=False),
            encoding="utf-8",
        )
        rows = self.summaries()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "审查 guard 与验收门")
        self.assertEqual(rows[0]["title_source"], "agent_description")

    def test_04_explicit_home_does_not_read_desktop_metadata(self):
        local_appdata = self.tmp / "localappdata"
        base = local_appdata / "Claude-3p" / "local-agent-mode-sessions"
        meta_dir = base / "group" / "00000000"
        meta_dir.mkdir(parents=True)
        (meta_dir / "local_iso.json").write_text(
            json.dumps({
                "title": "桌面标题不该被读到",
                "cliSessionId": "iso-session",
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        isolated = self.tmp / "isolated-home"
        write_jsonl(
            isolated / "projects" / "session" / "iso-session.jsonl",
            [user_record("孤立目录的问题")],
        )
        env = {"LOCALAPPDATA": str(local_appdata)}
        titles, _ = cn.desktop_title_index(isolated, env=env)
        self.assertEqual(titles, {})
        rows, _ = cn.session_summaries(isolated, env=env)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "")
        self.assertEqual(rows[0]["title_source"], "first_message")
        self.assertEqual(rows[0]["preview"], "孤立目录的问题")

    def test_05_first_message_fallback_skips_noise_and_truncates(self):
        plain = self.tmp / "plain-home"
        records = [
            user_record("[Image: screenshot.png]"),
            user_record("<system-reminder>\n不要显示这段"),
            user_record([{"type": "tool_result", "tool_use_id": "t1", "content": "结果"}]),
            user_record("  第一个   问题\n第二行  "),
            user_record("第二个问题"),
        ]
        write_jsonl(
            plain / "projects" / "session" / "sess-preview.jsonl",
            records,
        )
        long_text = "长" * 120
        write_jsonl(
            plain / "projects" / "session" / "sess-long.jsonl",
            [user_record(long_text)],
        )
        rows, _ = cn.session_summaries(plain, env={})
        by_id = {row["session_id"]: row for row in rows}
        row = by_id["sess-preview"]
        self.assertEqual(row["title"], "")
        self.assertEqual(row["title_source"], "first_message")
        self.assertEqual(row["preview"], "第一个 问题 第二行")
        self.assertEqual(len(by_id["sess-long"]["preview"]), cn.PREVIEW_MAX_CHARS)

    def test_06_session_field_title_wins_over_desktop_title(self):
        self.write_local_meta("local_field.json", {
            "title": "桌面标题",
            "cliSessionId": "sess-field",
        })
        plain = self.tmp / "field-home"
        write_jsonl(
            plain / "projects" / "session" / "sess-field.jsonl",
            [
                {
                    "type": "user",
                    "summary": "会话记录里的标题",
                    "message": {"role": "user", "content": "问题"},
                }
            ],
        )
        # Opt in via CLAUDE_AGENT_SESSIONS_DIR so desktop metadata is in scope.
        rows = self.summaries(plain, env=self.env)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "会话记录里的标题")
        self.assertEqual(rows[0]["title_source"], "session_field")


class CodexTitleTest(unittest.TestCase):
    COLUMNS = (
        "id",
        "rollout_path",
        "created_at_ms",
        "updated_at_ms",
        "cwd",
        "title",
        "name",
        "preview",
        "first_user_message",
    )

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-s7-8-codex-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "codex-home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()

    def make_home(self, home: Path, columns: tuple[str, ...], rows: list[dict]) -> None:
        home.mkdir(parents=True, exist_ok=True)
        state = sqlite3.connect(home / "state_5.sqlite")
        state.execute("create table threads (" + ", ".join(f"{name} text" for name in columns) + ")")
        for index, row in enumerate(rows):
            values = []
            for name in columns:
                if name in row:
                    values.append(row[name])
                elif name in ("created_at_ms", "updated_at_ms"):
                    values.append(1700000000000 + index)
                elif name == "cwd":
                    values.append(str(self.repo))
                else:
                    values.append("")
            placeholders = ",".join("?" for _ in columns)
            state.execute(
                f"insert into threads ({','.join(columns)}) values ({placeholders})",
                values,
            )
        state.commit()
        state.close()
        history = sqlite3.connect(home / "thread_history_1.sqlite")
        history.execute(
            "create table thread_items (thread_id text, item_id text, "
            "rollout_ordinal integer, created_at_ms integer, item_type text, "
            "item_json text, turn_id text)"
        )
        history.commit()
        history.close()

    def test_01_title_priority_and_fallbacks(self) -> None:
        rows = [
            {
                "id": "t-name",
                "updated_at_ms": 1700000009000,
                "name": "Project Passport · Trae 零依赖交接 A 侧\n续行",
                "title": "截图里的其他标题",
                "preview": "原始摘要",
            },
            {
                "id": "t-title",
                "updated_at_ms": 1700000008000,
                "name": "   ",
                "title": "审查预约冲突",
                "preview": "忽略不用的摘要",
            },
            {
                "id": "t-clip",
                "updated_at_ms": 1700000007000,
                "name": "",
                "title": "# Files mentioned by the user: ## codex-clipboard-abc\n# 继续",
                "preview": "我这个项目想参加这个活动，你觉得可以不，说实话不丰城",
            },
            {
                "id": "t-long",
                "updated_at_ms": 1700000006000,
                "name": "",
                "title": "",
                "preview": "长" * 120,
                "first_user_message": "",
            },
            {
                "id": "t-first",
                "updated_at_ms": 1700000005000,
                "name": None,
                "title": None,
                "preview": "",
                "first_user_message": "来自首条消息\n第二行",
            },
            {
                "id": "t-empty",
                "updated_at_ms": 1700000004000,
                "name": "",
                "title": "",
                "preview": "",
                "first_user_message": "",
            },
            {
                "id": "t-nametrunc",
                "updated_at_ms": 1700000003000,
                "name": "名" * 150,
                "title": "",
                "preview": "",
                "first_user_message": "",
            },
        ]
        self.make_home(self.home, self.COLUMNS, rows)
        before_state = (self.home / "state_5.sqlite").read_bytes()
        before_history = (self.home / "thread_history_1.sqlite").read_bytes()
        sessions, _limitations = pp.list_codex_sessions(self.home, limit=50)
        by_id = {item["session_id"]: item for item in sessions}
        self.assertEqual(len(sessions), 7)

        name_row = by_id["t-name"]
        self.assertEqual(name_row["title"], "Project Passport · Trae 零依赖交接 A 侧 续行")
        self.assertEqual(name_row["title_source"], "name_field")
        self.assertEqual(name_row["preview"], "原始摘要")

        title_row = by_id["t-title"]
        self.assertEqual(title_row["title"], "审查预约冲突")
        self.assertEqual(title_row["title_source"], "title_field")

        clip_row = by_id["t-clip"]
        self.assertEqual(clip_row["title"], "")
        self.assertEqual(clip_row["title_source"], "preview_field")
        self.assertEqual(
            clip_row["preview"],
            "我这个项目想参加这个活动，你觉得可以不，说实话不丰城",
        )

        long_row = by_id["t-long"]
        self.assertEqual(long_row["title"], "")
        self.assertEqual(long_row["title_source"], "preview_field")
        self.assertEqual(len(long_row["preview"]), 80)

        first_row = by_id["t-first"]
        self.assertEqual(first_row["title_source"], "preview_field")
        self.assertEqual(first_row["preview"], "来自首条消息 第二行")

        empty_row = by_id["t-empty"]
        self.assertEqual(empty_row["title"], "")
        self.assertEqual(empty_row["title_source"], "none")
        self.assertEqual(empty_row["preview"], "")

        trunc_row = by_id["t-nametrunc"]
        self.assertEqual(trunc_row["title_source"], "name_field")
        self.assertEqual(len(trunc_row["title"]), 120)
        self.assertNotIn("\n", trunc_row["title"])

        self.assertEqual(before_state, (self.home / "state_5.sqlite").read_bytes())
        self.assertEqual(before_history, (self.home / "thread_history_1.sqlite").read_bytes())

    def test_02_old_database_without_name_column(self) -> None:
        old_home = self.tmp / "codex-old"
        columns = ("id", "created_at_ms", "updated_at_ms", "cwd", "title")
        self.make_home(
            old_home,
            columns,
            [{"id": "t-old", "title": "旧库标题", "updated_at_ms": 1700000001000}],
        )
        sessions, limitations = pp.list_codex_sessions(old_home, limit=50)
        self.assertEqual(len(sessions), 1, limitations)
        row = sessions[0]
        self.assertEqual(row["title"], "旧库标题")
        self.assertEqual(row["title_source"], "title_field")
        self.assertEqual(row["preview"], "")


class GiveUxStaticTest(unittest.TestCase):
    def setUp(self) -> None:
        self.html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        self.js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")

    def test_01_sources_are_grouped_and_renamed(self):
        for marker in (
            'id="detach-sources"',
            'data-source="claude"',
            'data-source="codex"',
            'data-source="trae"',
            'data-source="paste"',
            'data-source="legacy"',
            'id="detach-other-sources"',
            "其他来源（粘贴对话 / 旧格式交接包）",
            '<button type="button" data-source="trae">TRAE</button>',
            "TRAE 已支持项目级 Hooks 自动采集",
            "TRAE Hooks 怎么做？",
            "打开 TRAE 首次连接引导",
            "粘贴对话文本",
            "旧格式交接包",
            "Claude Code / Codex 可直接读取本机会话。",
        ):
            self.assertIn(marker, self.html)
        for old in (">TRAE 磁盘<", ">剪贴板<", ">legacy</button>", "TRAE（仅磁盘现场）", "其他来源（TRAE / 粘贴对话 / 旧格式交接包）"):
            self.assertNotIn(old, self.html)
        # TRAE 与 Claude Code / Codex 同组，位于“其他来源”折叠之外。
        tabs = self.html.index('id="detach-sources"')
        more = self.html.index('id="detach-other-sources"')
        trae = self.html.index('data-source="trae"')
        self.assertTrue(tabs < trae < more)
        self.assertIn("detach-trae-hook-guide", self.html)
        self.assertIn("btn-open-trae-hooks-guide", self.js)

    def test_01a_trae_guide_is_in_page_and_receive_can_pick_folder(self):
        for marker in (
            'id="trae-guide-modal"',
            'id="trae-guide-steps"',
            'id="trae-guide-project"',
            'id="btn-trae-guide-preview"',
            'id="btn-trae-guide-connect"',
            'id="btn-trae-guide-scan"',
            "选择交接包文件夹",
            "选择交接包文件",
            "选择文件 / 文件夹 →",
            'value="claude_workspace"',
            'value="codex_thread"',
            'id="passport-arm-hooks"',
            'id="passport-target-note"',
            'id="passport-destination-preview"',
            'id="passport-destination-box"',
            'id="btn-open-attach-folder"',
            'id="btn-copy-codex-id"',
            'id="passport-out-title"',
            'id="passport-repo-title"',
        ):
            self.assertIn(marker, self.html)
        for old in ("/console.html#first-connect-card", "window.open("):
            self.assertNotIn(old, self.js)
        self.assertIn("openTraeGuideModal", self.js)
        self.assertIn("unified/trae-connect-preview", self.js)
        self.assertIn("unified/trae-connect-guide", self.js)
        self.assertIn("arm_trae_hooks", self.js)
        self.assertIn("native_session_created", self.js)
        self.assertIn("workspace_mode", self.js)
        self.assertIn("codex resume", self.js)
        self.assertIn("未恢复 Git 现场", self.js)
        self.assertIn('btn-pick-bundle-dir', self.html)
        # 点“接手别人的工作”不再直接弹出仅文件对话框，而是进入可选择文件/文件夹的面板。
        self.assertNotIn("showStep(\"open\");\n      openBundle();", self.js)

    def test_01b_desktop_opens_previous_frontend_by_default(self):
        desktop = (ROOT / "tools" / "desktop_app.py").read_text(encoding="utf-8")
        self.assertIn('url = f"http://127.0.0.1:{api.port}/legacy"', desktop)

    def test_02_cli_status_is_not_visible_in_main_form(self):
        self.assertNotIn("CLI 状态", self.html)
        self.assertIn('id="detach-claude-tech"', self.html)
        self.assertIn("技术信息", self.html)
        self.assertIn('id="detach-claude-cli"', self.html)
        self.assertIn('id="detach-claude-limitations"', self.html)
        self.assertGreater(
            self.html.index('id="detach-claude-cli"'),
            self.html.index('id="detach-claude-tech"'),
        )
        self.assertIn("detach-claude-limitations", self.js)

    def test_03_legacy_export_fold_is_default_collapsed(self):
        self.assertIn('id="give-legacy-export"', self.html)
        self.assertIn("高级：导出旧格式 .agenttransfer（兼容旧流程，一般不需要）", self.html)
        self.assertNotIn('id="give-legacy-export" open', self.html)
        for marker in (
            'id="a-repo"',
            'id="a-handoff"',
            'id="btn-preview"',
            'id="preview-card"',
            'id="btn-export"',
            'id="export-card"',
            'id="give-sentence"',
        ):
            self.assertIn(marker, self.html)

    def test_04_main_give_flow_has_no_preview_or_pack_steps(self):
        self.assertNotIn('id="give-steps"', self.html)
        self.assertNotIn('id="btn-give-next"', self.html)
        self.assertNotIn("下一步：预览与导出", self.html)
        self.assertIn(
            "把当前会话剥离成 Agent Passport，保存到所选文件夹后即可交给对方；不需要填写仓库或 handoff 文件。",
            self.html,
        )
        self.assertIn("交接包已生成，位置：", self.js)
        self.assertIn("继续检查 / 接手", self.js)
        self.assertIn("把当前会话剥离成 Agent Passport", self.html)

    def test_05_title_display_markers(self):
        self.assertIn("function displayTitle", self.js)
        self.assertIn("首条消息：", self.js)
        self.assertIn("未命名会话", self.js)
        self.assertIn("Claude 桌面会话标题", self.js)
        self.assertIn("子会话说明", self.js)
        self.assertIn("会话记录标题", self.js)
        self.assertIn("Codex 会话名称", self.js)
        self.assertIn("Codex 会话标题", self.js)
        self.assertIn("首条消息回退", self.js)
        self.assertIn("title-fallback", self.js)
        self.assertIn('data-label="${esc(label)}"', self.js)
        self.assertIn("detach-selection-line", self.js)

    def test_06_notice_levels_are_split(self):
        html = self.html
        js = self.js
        css = (ROOT / "app" / "host" / "host.css").read_text(encoding="utf-8")
        self.assertIn('id="detach-codex-info"', html)
        self.assertIn("来源说明（只读边界）", html)
        self.assertIn('id="detach-codex-limitations"', html)
        self.assertIn('<div class="note-line info" id="detach-zstd-note"', html)
        self.assertIn('<div class="note-line info" id="detach-claude-limitations"', html)
        self.assertIn('"note-line ok"', js)
        self.assertIn("isCodexBoundaryLimitation", js)
        self.assertNotIn('note.innerHTML = "<b>来源限制：</b>"', js)
        self.assertIn(".note-line.ok", css)
        self.assertIn(".note-line.info", css)
        self.assertIn(".note-line.warn", css)
        self.assertIn(".error-line", css)
        self.assertIn("只读边界", js)
        self.assertIn("来源不可用", js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
