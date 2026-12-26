"""Phase 21: unified data layer tests (synthetic fixtures, temp databases).

Run: python tools/test_phase21_unified_data.py -v

All fixtures here are synthetic. Real Codex/Claude/TRAE evidence is produced
separately by tools/phase21_verify.py and never claimed by these unit tests.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402

COLLECTOR = str(TOOLS / "trae_hooks.py")
UNIFIED_CLI = str(TOOLS / "unified_data.py")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run_collect(db_path: Path, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, COLLECTOR, "collect", "--db", str(db_path)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
    )


def make_git_project(root: Path, name: str = "demo-project") -> Path:
    project = root / name
    (project / ".git").mkdir(parents=True)
    (project / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n\turl = https://example.invalid/demo.git\n',
        encoding="utf-8",
    )
    (project / "app.py").write_text("print('demo')\n", encoding="utf-8")
    return project


def make_codex_home(
    root: Path,
    project: Path,
    *,
    thread_id: str = "01a-phase21-codex",
    title: str = "Codex 夹具会话",
    user_text: str = "请检查预约模块的登录接口",
    assistant_text: str = "预约模块检查完成",
    tool_command: str = "pytest -q",
) -> Path:
    home = root / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(str(home / "state_5.sqlite"))
    columns = passport_cli.CODEX_THREAD_COLUMNS
    types = {
        "created_at_ms": "INTEGER",
        "updated_at_ms": "INTEGER",
        "archived": "INTEGER",
    }
    state.execute(
        "CREATE TABLE threads ("
        + ", ".join(f'"{name}" {types.get(name, "TEXT")}' for name in columns)
        + ")"
    )
    values = {name: None for name in columns}
    base_ms = 1797500000000
    values.update(
        {
            "id": thread_id,
            "rollout_path": str(home / "rollout-missing.jsonl"),
            "created_at_ms": base_ms,
            "updated_at_ms": base_ms + 5000,
            "cwd": "\\\\?\\" + str(project),
            "title": title,
            "name": None,
            "preview": user_text,
            "first_user_message": user_text,
            "cli_version": "0.9.11",
            "originator": "codex-desktop",
            "model": "gpt-demo",
            "model_provider": "openai",
            "source": "codex-desktop",
            "archived": 0,
            "git_branch": "main",
        }
    )
    state.execute(
        "INSERT INTO threads ("
        + ", ".join(f'"{name}"' for name in columns)
        + ") VALUES ("
        + ", ".join("?" for _ in columns)
        + ")",
        [values[name] for name in columns],
    )
    state.commit()
    state.close()

    history = sqlite3.connect(str(home / "thread_history_1.sqlite"))
    history.execute(
        "CREATE TABLE thread_items ("
        "thread_id TEXT, item_id TEXT, rollout_ordinal INTEGER, created_at_ms INTEGER, "
        "item_type TEXT, item_json TEXT, turn_id TEXT)"
    )
    items = [
        (
            thread_id,
            f"{thread_id}-u1",
            1,
            base_ms + 1000,
            "userMessage",
            json.dumps({"content": [{"type": "text", "text": user_text}]}, ensure_ascii=False),
            "turn-1",
        ),
        (
            thread_id,
            f"{thread_id}-a1",
            2,
            base_ms + 2000,
            "agentMessage",
            json.dumps({"text": assistant_text}, ensure_ascii=False),
            "turn-1",
        ),
        (
            thread_id,
            f"{thread_id}-t1",
            3,
            base_ms + 3000,
            "commandExecution",
            json.dumps(
                {
                    "command": tool_command,
                    "cwd": str(project),
                    "status": "completed",
                    "exitCode": 0,
                    "aggregatedOutput": "1 passed in 0.1s",
                },
                ensure_ascii=False,
            ),
            "turn-1",
        ),
    ]
    history.executemany(
        "INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?)", items
    )
    history.commit()
    history.close()
    return home


def make_claude_home(
    root: Path,
    project: Path,
    *,
    session_id: str = "s-phase21-claude",
    user_text: str = "请把预约时间改为120分钟",
    assistant_text: str = "已改为预约时间120分钟",
) -> Path:
    home = root / "claude-home"
    session_dir = home / "projects" / "demo-group"
    session_dir.mkdir(parents=True, exist_ok=True)
    version = "2.1.334"
    cwd = str(project)

    def base(record_type: str, uuid: str, second: int) -> dict:
        return {
            "type": record_type,
            "uuid": uuid,
            "sessionId": session_id,
            "version": version,
            "cwd": cwd,
            "timestamp": f"2026-12-17T10:00:{second:02d}Z",
        }

    user1 = base("user", "u1", 0)
    user1["message"] = {"role": "user", "content": user_text}
    assistant1 = base("assistant", "a1", 1)
    assistant1["message"] = {
        "id": "msg_1",
        "role": "assistant",
        "model": "claude-demo",
        "content": [{"type": "text", "text": assistant_text}],
    }
    assistant_tool = base("assistant", "a2", 2)
    assistant_tool["message"] = {
        "id": "msg_tool_1",
        "role": "assistant",
        "model": "claude-demo",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "bash",
                "input": {"command": "pytest -q"},
            }
        ],
    }
    tool_result = base("user", "u2", 3)
    tool_result["message"] = {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "1 passed in 0.1s",
            }
        ],
    }
    tool_result["permissionDecision"] = {"decision": "accept", "source": "user_temporary"}
    path = session_dir / f"{session_id}.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in (user1, assistant1, assistant_tool, tool_result)
        )
        + "\n",
        encoding="utf-8",
    )
    return home


def store_trae_event(db_path: Path, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False)
    record = th.build_record(raw)
    th.store_record(db_path, record)


def make_trae_db(root: Path, project: Path) -> Path:
    db_path = root / "trae" / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    base = {
        "cwd": str(project),
        "workspace_roots": [str(project)],
        "agent_id": "solo_agent",
        "agent_type": "solo_agent",
    }
    session_id = "trae-phase21-001"
    events = [
        {"session_id": session_id, "hook_event_name": "SessionStart", "source": "startup", **base},
        {
            "session_id": session_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "预约功能第01轮测试",
            **base,
        },
        {
            "session_id": session_id,
            "hook_event_name": "Stop",
            "last_assistant_message": "预约功能收到第01轮",
            "stop_hook_active": False,
            "loop_count": 0,
            **base,
        },
        {
            "session_id": session_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "第02轮继续",
            **base,
        },
        {
            "session_id": session_id,
            "hook_event_name": "Stop",
            "last_assistant_message": "第02轮完成",
            "stop_hook_active": False,
            "loop_count": 0,
            **base,
        },
    ]
    for payload in events:
        store_trae_event(db_path, payload)

    edge_id = "trae-phase21-edge"
    edge_events = [
        {"session_id": edge_id, "hook_event_name": "SessionStart", "source": "startup", **base},
        {"session_id": edge_id, "hook_event_name": "SessionStart", "source": "startup", **base},
        {
            "session_id": edge_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "中断测试提示",
            **base,
        },
        {
            "session_id": edge_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "重新生成提示",
            **base,
        },
        {
            "session_id": edge_id,
            "hook_event_name": "Stop",
            "last_assistant_message": "重新生成回复",
            "stop_hook_active": False,
            "loop_count": 0,
            **base,
        },
        {
            "session_id": edge_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "重新生成提示",
            **base,
        },
        {
            "session_id": edge_id,
            "hook_event_name": "Stop",
            "last_assistant_message": "重新生成回复",
            "stop_hook_active": False,
            "loop_count": 0,
            **base,
        },
        {
            "session_id": edge_id,
            "hook_event_name": "UserPromptSubmit",
            "prompt": "篡改事件不应生成消息",
            **base,
        },
    ]
    for payload in edge_events:
        store_trae_event(db_path, payload)
    con = sqlite3.connect(str(db_path))
    try:
        last_id = con.execute(
            "SELECT MAX(id) FROM hook_events WHERE session_id=?", (edge_id,)
        ).fetchone()[0]
        con.execute(
            "UPDATE hook_events SET content_sha256=? WHERE id=?",
            ("0" * 64, last_id),
        )
        con.commit()
    finally:
        con.close()
    return db_path


class Phase21Fixture:
    def __init__(self, root: Path):
        self.root = root
        self.project = make_git_project(root)
        self.codex_home = make_codex_home(root, self.project)
        self.claude_home = make_claude_home(root, self.project)
        self.trae_db = make_trae_db(root, self.project)
        self.db = root / "unified.db"

    def scan_all(self, db_path: Path | None = None) -> dict:
        return ud.scan_all(
            db_path or self.db,
            codex_home=self.codex_home,
            claude_home=self.claude_home,
            trae_db=self.trae_db,
        )


class Phase21Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-phase21-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def make_fixture(self) -> Phase21Fixture:
        return Phase21Fixture(self.tmp)


class SchemaMigrationTests(Phase21Base):
    def test_01_schema_init_idempotent_and_defaults(self):
        db = self.tmp / "init.db"
        first = ud.initialize_db(db)
        self.assertEqual(first["version"], 1)
        self.assertEqual(first["applied"], [1])
        second = ud.initialize_db(db)
        self.assertEqual(second["applied"], [])
        con = sqlite3.connect(str(db))
        try:
            tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            required = {
                "schema_migrations",
                "projects",
                "project_roots",
                "sources",
                "sessions",
                "messages",
                "events",
                "tool_calls",
                "requirements",
                "decisions",
                "tasks",
                "evidence",
                "transfers",
                "settings",
            }
            self.assertTrue(required <= tables, required - tables)
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()
        settings = ud.get_capture_settings(db)
        self.assertTrue(settings["save_user_prompt"])
        self.assertTrue(settings["save_assistant_reply"])
        self.assertFalse(settings["save_tool_arguments"])
        self.assertFalse(settings["save_tool_results"])
        self.assertFalse(settings["paused"])
        self.assertEqual(settings["scope"], "all_authorized_projects")
        with self.assertRaises(ValueError):
            ud.update_capture_settings(db, {"not_a_setting": True})
        with self.assertRaises(ValueError):
            ud.update_capture_settings(db, {"save_user_prompt": "yes"})
        updated = ud.update_capture_settings(db, {"save_tool_arguments": True})
        self.assertTrue(updated["save_tool_arguments"])
        self.assertTrue(ud.get_capture_settings(db)["save_tool_arguments"])
        with self.assertRaises(us.SchemaVersionError):
            con = sqlite3.connect(str(db))
            con.execute("PRAGMA user_version=99")
            con.commit()
            con.close()
            ud.ensure_schema(db)

    def test_02_migration_sequence_backup_and_checksum_guard(self):
        m1 = us.Migration(1, "test v1", ("CREATE TABLE t1 (id INTEGER PRIMARY KEY, name TEXT)",))
        m2 = us.Migration(
            2,
            "test v2",
            (
                "ALTER TABLE t1 ADD COLUMN flag INTEGER DEFAULT 0",
                "CREATE TABLE t2 (id INTEGER PRIMARY KEY)",
            ),
        )
        db = self.tmp / "migrate.db"
        r1 = us.apply_migrations(db, [m1])
        self.assertEqual(r1["applied"], [1])
        self.assertIsNone(r1["backup"])
        con = sqlite3.connect(str(db))
        con.execute("INSERT INTO t1 (id, name) VALUES (1, 'keep-me')")
        con.commit()
        con.close()
        r2 = us.apply_migrations(db, [m1, m2])
        self.assertEqual(r2["applied"], [2])
        self.assertTrue(r2["backup"] and Path(r2["backup"]).is_file())
        con = sqlite3.connect(str(db))
        try:
            self.assertEqual(con.execute("SELECT name FROM t1 WHERE id=1").fetchone()[0], "keep-me")
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 2)
            tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("t2", tables)
        finally:
            con.close()
        r3 = us.apply_migrations(db, [m1, m2])
        self.assertEqual(r3["applied"], [])
        changed_m1 = us.Migration(1, "test v1", ("CREATE TABLE t1 (id INTEGER PRIMARY KEY, name TEXT, x TEXT)",))
        with self.assertRaises(us.SchemaVersionError):
            us.apply_migrations(db, [changed_m1, m2])


class ProjectIdentityTests(Phase21Base):
    def test_03_project_identity_paths_git_and_same_name_collision(self):
        project = make_git_project(self.tmp)
        sub = project / "src" / "nested"
        sub.mkdir(parents=True)
        identities = [
            us.resolve_project_identity(["\\\\?\\" + str(project)]),
            us.resolve_project_identity([str(project) + "\\"]),
            us.resolve_project_identity([str(sub)]),
            us.resolve_project_identity([str(project).replace("\\", "/")]),
        ]
        for identity in identities:
            self.assertIsNotNone(identity)
            self.assertEqual(identity["identity_kind"], "git")
            self.assertEqual(identity["root_key"], us.path_key(project))
            self.assertEqual(identity["name"], project.name)
            self.assertEqual(identity["git_origin_url"], "https://example.invalid/demo.git")
        self.assertEqual(len({item["root_key"] for item in identities}), 1)

        left = self.tmp / "left" / "same-name"
        right = self.tmp / "right" / "same-name"
        left.mkdir(parents=True)
        right.mkdir(parents=True)
        id_left = us.resolve_project_identity([str(left)])
        id_right = us.resolve_project_identity([str(right)])
        self.assertEqual(id_left["name"], id_right["name"])
        self.assertNotEqual(id_left["root_key"], id_right["root_key"])
        self.assertEqual(us.project_id_for(id_left["root_key"]) != us.project_id_for(id_right["root_key"]), True)
        self.assertTrue(us.identity_is_excluded(id_left, {"excluded_projects": [str(left)]}))
        self.assertFalse(us.identity_is_excluded(id_left, {"excluded_projects": [str(right)]}))


class DetectionAndAdapterTests(Phase21Base):
    def test_04_detect_missing_and_fixture_sources(self):
        missing_db = self.tmp / "missing.db"
        results = ud.detect_and_record(
            missing_db,
            codex_home=self.tmp / "no-codex",
            claude_home=self.tmp / "no-claude",
            trae_db=self.tmp / "no-trae.db",
        )
        self.assertEqual([item["source"] for item in results], ["codex", "claude", "trae"])
        missing_by_source = {item["source"]: item for item in results}
        for info in results:
            self.assertEqual(info["status"], "not_found")
        self.assertFalse(missing_by_source["codex"]["found"])
        self.assertFalse(missing_by_source["claude"]["found"])
        self.assertFalse(missing_by_source["trae"]["hooks_db_exists"])
        rows = ud.list_sources(missing_db)
        self.assertEqual(len(rows), 3)
        rows_by_id = {row["id"]: row for row in rows}
        self.assertEqual(
            {key: row["status"] for key, row in rows_by_id.items()},
            {"codex": "not_found", "claude": "not_found", "trae": "not_found"},
        )
        self.assertFalse(rows_by_id["codex"]["detected"])
        self.assertFalse(rows_by_id["claude"]["detected"])
        self.assertNotIn("hook_db", rows_by_id["trae"]["config"])

        fixture = self.make_fixture()
        results = ud.detect_and_record(
            fixture.db,
            codex_home=fixture.codex_home,
            claude_home=fixture.claude_home,
            trae_db=fixture.trae_db,
        )
        by_source = {item["source"]: item for item in results}
        self.assertEqual(by_source["codex"]["status"], "available")
        self.assertEqual(by_source["codex"]["session_count"], 1)
        self.assertEqual(by_source["claude"]["status"], "available")
        self.assertEqual(by_source["claude"]["session_count"], 1)
        self.assertEqual(by_source["trae"]["status"], "available")
        self.assertEqual(by_source["trae"]["session_count"], 2)
        self.assertEqual(by_source["trae"]["event_count"], 13)
        self.assertTrue(all(item["capabilities"] for item in results))
        self.assertTrue(all(item["limitations"] for item in results))

    def test_12_adapter_interface_and_export_context(self):
        fixture = self.make_fixture()
        specs = [
            (ud.adapters.CodexAdapter(home=fixture.codex_home), "01a-phase21-codex"),
            (ud.adapters.ClaudeAdapter(home=fixture.claude_home), "s-phase21-claude"),
            (ud.adapters.TraeAdapter(db_path=fixture.trae_db), "trae-phase21-001"),
        ]
        for adapter, session_id in specs:
            for method in (
                "detect",
                "list_projects",
                "list_sessions",
                "read_messages",
                "get_capabilities",
                "get_limitations",
                "export_context",
            ):
                self.assertTrue(callable(getattr(adapter, method, None)), (adapter.source_id, method))
            self.assertIsInstance(adapter.get_capabilities(), dict)
            self.assertTrue(adapter.get_limitations())
            exported = adapter.export_context(session_id)
            self.assertEqual(exported["source"], adapter.source_id)
            self.assertEqual(exported["source_session_id"], session_id)
            self.assertTrue(exported["messages"])
            self.assertFalse(exported["redaction"]["applied"])
            projects = adapter.list_projects()
            self.assertTrue(any(p["name"] == fixture.project.name for p in projects))


class UnifiedIndexTests(Phase21Base):
    def test_05_unified_scan_three_sources_project_query_search_format(self):
        fixture = self.make_fixture()
        report = fixture.scan_all()
        self.assertEqual(report["totals"]["sessions_found"], 4)
        self.assertEqual(report["totals"]["sessions_indexed"], 4)
        self.assertEqual(report["totals"]["messages_indexed"], 13)
        self.assertEqual(report["totals"]["tool_calls_indexed"], 2)
        self.assertEqual(report["totals"]["events_indexed"], 13)
        self.assertEqual(report["totals"]["errors"], 0)
        for source in ud.SOURCE_ORDER:
            self.assertEqual(report["sources"][source]["scan_status"], "indexed")

        projects = ud.list_projects(fixture.db)
        self.assertEqual(len(projects), 1)
        project = projects[0]
        self.assertEqual(project["name"], fixture.project.name)
        self.assertEqual(project["sources"], ["codex", "claude", "trae"])
        self.assertEqual(project["session_count"], 4)
        self.assertEqual(project["session_counts_by_source"], {"claude": 1, "codex": 1, "trae": 2})
        self.assertEqual(project["git_origin_url"], "https://example.invalid/demo.git")

        sessions = ud.list_sessions(fixture.db, limit=50)
        self.assertEqual(len(sessions), 4)
        by_key = {(s["source"], s["source_session_id"]): s for s in sessions}
        codex = by_key[("codex", "01a-phase21-codex")]
        claude = by_key[("claude", "s-phase21-claude")]
        trae = by_key[("trae", "trae-phase21-001")]
        edge = by_key[("trae", "trae-phase21-edge")]
        for session in sessions:
            self.assertTrue(session["id"].startswith("ses_"))
            self.assertEqual(session["project_id"], project["id"])
            self.assertTrue(session["capture_method"])
        self.assertEqual(codex["message_count"], 2)
        self.assertEqual(codex["tool_call_count"], 1)
        self.assertEqual(codex["title"], "Codex 夹具会话")
        self.assertEqual(codex["capture_method"], "codex_thread_items")
        self.assertEqual(claude["message_count"], 2)
        self.assertEqual(claude["tool_call_count"], 1)
        self.assertEqual(claude["capture_method"], "claude_jsonl")
        self.assertEqual(trae["message_count"], 4)
        self.assertEqual(trae["tool_call_count"], 0)
        self.assertEqual(trae["title"], "预约功能第01轮测试")
        self.assertEqual(edge["message_count"], 5)
        self.assertEqual(edge["capture_status"], "partial")

        self.assertEqual(len(ud.list_sessions(fixture.db, source="codex")), 1)
        self.assertEqual(len(ud.list_sessions(fixture.db, source="claude")), 1)
        self.assertEqual(len(ud.list_sessions(fixture.db, source="trae")), 2)
        self.assertEqual(len(ud.list_sessions(fixture.db, project_id=project["id"])), 4)
        self.assertEqual(len(ud.list_sessions(fixture.db, query="Codex 夹具")), 1)

        codex_messages = ud.get_messages(fixture.db, "01a-phase21-codex")["messages"]
        self.assertEqual([m["role"] for m in codex_messages], ["user", "assistant"])
        self.assertEqual(
            [m["content"] for m in codex_messages],
            ["请检查预约模块的登录接口", "预约模块检查完成"],
        )
        required_fields = {
            "id",
            "source",
            "session_id",
            "project_id",
            "seq",
            "role",
            "content",
            "timestamp",
            "capture_method",
            "capture_status",
            "source_message_id",
            "content_hash",
            "attachments",
            "limitations",
            "source_ref",
            "turn_index",
        }
        for message in codex_messages:
            self.assertTrue(required_fields <= set(message), set(message))
            self.assertTrue(message["id"].startswith("msg_"))
            self.assertEqual(message["source"], "codex")
            self.assertEqual(
                message["content_hash"], "sha256:" + hashlib.sha256(message["content"].encode("utf-8")).hexdigest()
            )
            self.assertTrue(message["timestamp"].endswith("+08:00"))
            self.assertIsNotNone(message["source_message_id"])
            self.assertIsInstance(message["attachments"], list)
            self.assertIsInstance(message["limitations"], list)
        self.assertEqual(codex_messages[0]["source_message_id"], "01a-phase21-codex-u1")

        claude_data = ud.get_messages(fixture.db, "s-phase21-claude", include_tool_calls=True)
        self.assertEqual([m["role"] for m in claude_data["messages"]], ["user", "assistant"])
        self.assertEqual(claude_data["messages"][0]["capture_method"], "claude_jsonl")
        self.assertTrue(claude_data["messages"][0]["timestamp"].endswith("+08:00"))
        self.assertEqual(claude_data["messages"][1]["source_message_id"], "msg_1")
        self.assertEqual(len(claude_data["tool_calls"]), 1)
        claude_tool = claude_data["tool_calls"][0]
        self.assertEqual(claude_tool["name"], "bash")
        self.assertEqual(claude_tool["arguments"], {})
        self.assertIn("tool_arguments_not_saved_by_setting", claude_tool["limitations"])
        self.assertEqual(claude_tool["result_source"], "omitted_by_setting")
        self.assertIn("tool_results_not_saved_by_setting", claude_tool["limitations"])

        trae_messages = ud.get_messages(fixture.db, "trae-phase21-001")["messages"]
        self.assertEqual([m["role"] for m in trae_messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual(
            [m["content"] for m in trae_messages],
            ["预约功能第01轮测试", "预约功能收到第01轮", "第02轮继续", "第02轮完成"],
        )
        for message in trae_messages:
            self.assertIsNone(message["source_message_id"])
            self.assertEqual(message["capture_method"], "trae_hook")
            self.assertEqual(message["source_ref"]["kind"], "trae_hook_event")
            self.assertEqual(message["source"], "trae")
        self.assertEqual([m["turn_index"] for m in trae_messages], [1, 1, 2, 2])

        results = ud.search_messages(fixture.db, "预约", limit=50)
        self.assertEqual({item["source"] for item in results}, {"codex", "claude", "trae"})
        self.assertTrue(all(item["match_start"] >= 0 for item in results))
        self.assertTrue(any("预约时间" in item["snippet"] for item in results))
        self.assertEqual(ud.search_messages(fixture.db, "完全不存在的关键字xyz"), [])
        escaped_results = ud.search_messages(fixture.db, "100%_不存在")
        self.assertEqual(escaped_results, [])

        exported = ud.export_context(fixture.db, "s-phase21-claude", out_path=self.tmp / "ctx.json")
        self.assertTrue((self.tmp / "ctx.json").is_file())
        self.assertEqual(exported["project"]["id"], project["id"])
        self.assertEqual(len(exported["messages"]), 2)
        self.assertEqual(len(exported["tool_calls"]), 1)
        self.assertFalse(exported["redaction"]["applied"])

    def test_06_idempotent_rescan_and_sources_read_only(self):
        fixture = self.make_fixture()
        codex_files = [
            fixture.codex_home / "state_5.sqlite",
            fixture.codex_home / "thread_history_1.sqlite",
        ]
        claude_files = list((fixture.claude_home / "projects").rglob("*.jsonl"))
        trae_files = [fixture.trae_db]
        before = {str(path): sha256_file(path) for path in codex_files + claude_files + trae_files}
        fixture.scan_all()
        after = {str(path): sha256_file(path) for path in codex_files + claude_files + trae_files}
        self.assertEqual(before, after)

        def snapshot(db_path: Path):
            con = sqlite3.connect(str(db_path))
            try:
                return (
                    con.execute("SELECT COUNT(*) FROM projects").fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                    {
                        row[0]
                        for row in con.execute("SELECT id FROM messages")
                    },
                )
            finally:
                con.close()

        first = snapshot(fixture.db)
        fixture.scan_all()
        second = snapshot(fixture.db)
        self.assertEqual(first, second)
        self.assertEqual(
            snapshot(fixture.db)[:5],
            (1, 4, 13, 2, 13),
        )

    def test_07_trae_edge_cases_missing_stop_duplicate_and_integrity(self):
        fixture = self.make_fixture()
        fixture.scan_all()
        edge = ud.get_messages(fixture.db, "trae-phase21-edge")
        messages = edge["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "user", "assistant", "user", "assistant"])
        self.assertEqual(
            [m["content"] for m in messages],
            ["中断测试提示", "重新生成提示", "重新生成回复", "重新生成提示", "重新生成回复"],
        )
        self.assertIn("missing_stop_event", messages[0]["limitations"])
        self.assertEqual(messages[0]["turn_index"], 1)
        self.assertIn("duplicate_turn_possible_regeneration", messages[3]["limitations"])
        self.assertIn("duplicate_turn_possible_regeneration", messages[4]["limitations"])
        session = edge["session"]
        self.assertEqual(session["capture_status"], "partial")
        self.assertEqual(session["metadata"]["missing_stop_turns"], 1)
        self.assertEqual(session["metadata"]["duplicate_pairs"], 1)
        self.assertEqual(session["metadata"]["session_start_count"], 2)
        self.assertEqual(session["metadata"]["integrity_failures"], 1)
        joined = "\n".join(session["limitations"])
        self.assertIn("缺少 Stop", joined)
        self.assertIn("重新生成", joined)
        self.assertIn("SessionStart", joined)
        con = sqlite3.connect(str(fixture.db))
        try:
            rows = con.execute(
                "SELECT source_event_id, processing_status, payload_json, content_sha256, processed_session_id "
                "FROM events WHERE source='trae' AND source_session_id=? ORDER BY id",
                ("trae-phase21-edge",),
            ).fetchall()
        finally:
            con.close()
        self.assertEqual(len(rows), 8)
        statuses = [row[1] for row in rows]
        self.assertEqual(statuses.count("integrity_failed"), 1)
        failed = [row for row in rows if row[1] == "integrity_failed"][0]
        self.assertIn("篡改事件不应生成消息", failed[2])
        self.assertEqual(failed[3], "0" * 64)
        self.assertEqual(failed[4], session["id"])


class SettingsPauseTests(Phase21Base):
    def test_08_privacy_flags_reindex_tool_args_and_content(self):
        fixture = self.make_fixture()
        fixture.scan_all()
        codex_tool = ud.get_messages(fixture.db, "01a-phase21-codex", include_tool_calls=True)["tool_calls"][0]
        self.assertEqual(codex_tool["arguments"], {})
        self.assertEqual(codex_tool["result_source"], "omitted_by_setting")
        self.assertIn("tool_arguments_not_saved_by_setting", codex_tool["limitations"])

        ud.update_capture_settings(
            fixture.db, {"save_tool_arguments": True, "save_tool_results": True}
        )
        fixture.scan_all()
        codex_tool = ud.get_messages(fixture.db, "01a-phase21-codex", include_tool_calls=True)["tool_calls"][0]
        self.assertEqual(codex_tool["arguments"]["command"], "pytest -q")
        self.assertEqual(codex_tool["result_source"], "result_excerpt")
        self.assertIn("1 passed", codex_tool["result_excerpt"])
        self.assertNotIn("tool_arguments_not_saved_by_setting", codex_tool["limitations"])
        claude_tool = ud.get_messages(fixture.db, "s-phase21-claude", include_tool_calls=True)["tool_calls"][0]
        self.assertEqual(claude_tool["arguments"], {"command": "pytest -q"})
        self.assertIn("1 passed", claude_tool["result_excerpt"])

        ud.update_capture_settings(fixture.db, {"save_assistant_reply": False})
        fixture.scan_all()
        codex_data = ud.get_messages(fixture.db, "01a-phase21-codex")
        self.assertEqual([m["role"] for m in codex_data["messages"]], ["user"])
        self.assertEqual(codex_data["session"]["capture_status"], "partial")
        self.assertTrue(
            any("未保存" in item and "AI 回复" in item for item in codex_data["session"]["limitations"])
        )
        ud.update_capture_settings(fixture.db, {"save_user_prompt": False, "save_assistant_reply": True})
        fixture.scan_all()
        claude_data = ud.get_messages(fixture.db, "s-phase21-claude")
        self.assertEqual([m["role"] for m in claude_data["messages"]], ["assistant"])

        extra_db = self.tmp / "attachments.db"
        result = ud.index_bundle(
            extra_db,
            {
                "source": "codex",
                "source_session_id": "att-1",
                "title": "附件测试",
                "project_candidates": [str(fixture.project)],
                "messages": [
                    {
                        "seq": 1,
                        "role": "user",
                        "content": "带附件的消息",
                        "timestamp": "2026-12-17T10:00:00Z",
                        "attachments": [{"name": "a.png"}],
                    }
                ],
            },
        )
        self.assertTrue(result["stored"])
        msg = ud.get_messages(extra_db, "att-1")["messages"][0]
        self.assertEqual(msg["attachments"], [])
        self.assertIn("attachments_not_saved_by_setting", msg["limitations"])

    def test_09_pause_resume_policy_sidecar_and_collector(self):
        fixture = self.make_fixture()
        report = ud.scan_source(
            fixture.db, "trae", trae_db=fixture.trae_db
        )
        self.assertEqual(report["scan_status"], "indexed")
        source = ud.get_source(fixture.db, "trae")
        self.assertEqual(source["config"]["hook_db"], str(fixture.trae_db))
        policy_file = th.policy_path(fixture.trae_db)

        paused = ud.pause_capture(fixture.db)
        self.assertTrue(paused["policy_sync"]["written"])
        self.assertEqual(Path(paused["policy_sync"]["path"]), policy_file)
        policy = json.loads(policy_file.read_text(encoding="utf-8"))
        self.assertTrue(policy["paused"])

        payload = {
            "session_id": "paused-session",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "暂停期间不应保存",
            "cwd": str(fixture.project),
            "workspace_roots": [str(fixture.project)],
        }
        proc = run_collect(fixture.trae_db, payload)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(th.fetch_events(fixture.trae_db, session_id="paused-session"), [])
        scan = ud.scan_source(fixture.db, "trae", trae_db=fixture.trae_db)
        self.assertEqual(scan["scan_status"], "capture_paused")

        ud.resume_capture(fixture.db)
        policy = json.loads(policy_file.read_text(encoding="utf-8"))
        self.assertFalse(policy["paused"])
        proc = run_collect(fixture.trae_db, payload)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(th.fetch_events(fixture.trae_db, session_id="paused-session")), 1)

        ud.pause_capture(fixture.db, "trae")
        self.assertTrue(ud.get_source(fixture.db, "trae")["capture_paused"])
        self.assertTrue(json.loads(policy_file.read_text(encoding="utf-8"))["paused"])
        scan = ud.scan_source(fixture.db, "trae", trae_db=fixture.trae_db)
        self.assertEqual(scan["scan_status"], "source_paused")
        ud.resume_capture(fixture.db, "trae")
        self.assertFalse(json.loads(policy_file.read_text(encoding="utf-8"))["paused"])

        ud.update_capture_settings(fixture.db, {"save_user_prompt": False})
        proc = run_collect(
            fixture.trae_db,
            {
                "session_id": "flag-session",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "不应保存的用户输入",
                "cwd": str(fixture.project),
            },
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(th.fetch_events(fixture.trae_db, session_id="flag-session"), [])
        proc = run_collect(
            fixture.trae_db,
            {
                "session_id": "flag-session",
                "hook_event_name": "Stop",
                "last_assistant_message": "允许保存的 AI 回复",
                "cwd": str(fixture.project),
            },
        )
        self.assertEqual(proc.returncode, 0)
        rows = th.fetch_events(fixture.trae_db, session_id="flag-session")
        self.assertEqual([row["event_type"] for row in rows], ["Stop"])
        ud.update_capture_settings(fixture.db, {"save_user_prompt": True, "save_assistant_reply": False})
        proc = run_collect(
            fixture.trae_db,
            {
                "session_id": "flag-session",
                "hook_event_name": "Stop",
                "last_assistant_message": "不应保存的 AI 回复",
                "cwd": str(fixture.project),
            },
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(th.fetch_events(fixture.trae_db, session_id="flag-session")), 1)

    def test_10_exclusion_scope_delete_and_cli(self):
        fixture = self.make_fixture()
        excluded_db = self.tmp / "excluded.db"
        ud.initialize_db(excluded_db)
        ud.update_capture_settings(excluded_db, {"excluded_projects": [str(fixture.project)]})
        report = fixture.scan_all(excluded_db)
        self.assertEqual(report["totals"]["sessions_indexed"], 0)
        self.assertEqual(report["totals"]["sessions_skipped"], 4)
        self.assertEqual(ud.list_projects(excluded_db), [])
        for source in ud.SOURCE_ORDER:
            self.assertEqual(report["sources"][source]["skipped_reasons"], {"project_excluded": report["sources"][source]["sessions_found"]})
        ud.update_capture_settings(
            excluded_db,
            {
                "excluded_projects": [],
                "scope": "selected_projects",
                "authorized_projects": [],
            },
        )
        report = fixture.scan_all(excluded_db)
        self.assertEqual(report["totals"]["sessions_indexed"], 0)
        self.assertEqual(report["sources"]["codex"]["skipped_reasons"], {"project_not_selected": 1})
        ud.update_capture_settings(excluded_db, {"authorized_projects": [str(fixture.project)]})
        report = fixture.scan_all(excluded_db)
        self.assertEqual(report["totals"]["sessions_indexed"], 4)

        fixture.scan_all()
        trae_session = ud.resolve_session(fixture.db, "trae-phase21-001", "trae")
        source_before = sha256_file(fixture.trae_db)
        deleted = ud.delete_session(fixture.db, trae_session["id"])
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["messages_deleted"], 4)
        self.assertEqual(deleted["events_deleted"], 5)
        self.assertEqual(sha256_file(fixture.trae_db), source_before)
        with self.assertRaises(us.NotFoundError):
            ud.get_messages(fixture.db, trae_session["id"])
        self.assertEqual(len(th.fetch_events(fixture.trae_db, session_id="trae-phase21-001")), 5)

        out = self.tmp / "cli-context.json"
        proc = subprocess.run(
            [
                sys.executable,
                UNIFIED_CLI,
                "--db",
                str(fixture.db),
                "export-context",
                "--session",
                "s-phase21-claude",
                "--out",
                str(out),
                "--json",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        exported = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(len(exported["messages"]), 2)
        self.assertTrue(out.is_file())
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = ud.main(["--db", str(fixture.db), "projects", "--json"])
        self.assertEqual(code, 0)
        projects = json.loads(buffer.getvalue())
        self.assertEqual(projects[0]["name"], fixture.project.name)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = ud.main(["--db", str(fixture.db), "settings-show", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("save_user_prompt", json.loads(buffer.getvalue()))


class ConcurrencyTests(Phase21Base):
    def test_11_multiprocess_concurrent_writes(self):
        db = self.tmp / "concurrent.db"
        project = self.tmp / "shared-project"
        project.mkdir()
        worker_code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[4])\n"
            "import unified_data as ud\n"
            "from pathlib import Path\n"
            "db = Path(sys.argv[1]); worker = int(sys.argv[2]); proj = sys.argv[3]\n"
            "for i in range(5):\n"
            "    sid = f'stress-{worker}-{i}'\n"
            "    bundle = {\n"
            "        'source': 'codex', 'source_session_id': sid, 'title': f'并发测试 {sid}',\n"
            "        'project_candidates': [proj], 'capture_method': 'test',\n"
            "        'messages': [\n"
            "            {'seq': 1, 'role': 'user', 'content': f'并发用户消息 {sid}',\n"
            "             'timestamp': '2026-12-17T10:00:00Z'},\n"
            "            {'seq': 2, 'role': 'assistant', 'content': f'并发回复 {sid}',\n"
            "             'timestamp': '2026-12-17T10:00:01Z'},\n"
            "        ],\n"
            "    }\n"
            "    result = ud.index_bundle(db, bundle)\n"
            "    if not result.get('stored'):\n"
            "        raise SystemExit(3)\n"
        )
        processes = []
        for worker in range(8):
            proc = subprocess.Popen(
                [sys.executable, "-c", worker_code, str(db), str(worker), str(project), str(TOOLS)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            processes.append(proc)
        for proc in processes:
            stdout, stderr = proc.communicate(timeout=90)
            self.assertEqual(proc.returncode, 0, stderr.decode("utf-8", "replace"))
            self.assertEqual(stdout, b"")
        con = sqlite3.connect(str(db))
        try:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 40)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 80)
            sources = con.execute(
                "SELECT COUNT(DISTINCT source_session_id) FROM sessions"
            ).fetchone()[0]
            self.assertEqual(sources, 40)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
