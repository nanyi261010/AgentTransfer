"""Phase 22: desktop console tests (synthetic fixtures, temp databases).

Run: python tools/test_phase22_console.py -v

Real Codex / Claude / TRAE evidence is produced separately by
tools/phase22_verify.py; these unit tests use synthetic fixture data only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import passport as passport_cli  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_git_project(root: Path, name: str = "演示 项目") -> Path:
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
    thread_id: str = "01a-phase22-codex",
    title: str = "Codex 夹具会话",
    user_text: str = "请检查预约模块的登录接口",
    assistant_text: str = "预约模块检查完成",
    tool_command: str = "pytest -q",
) -> Path:
    home = root / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(str(home / "state_5.sqlite"))
    columns = passport_cli.CODEX_THREAD_COLUMNS
    types = {"created_at_ms": "INTEGER", "updated_at_ms": "INTEGER", "archived": "INTEGER"}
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
    history.executemany("INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?)", items)
    history.commit()
    history.close()
    return home


def make_claude_home(
    root: Path,
    project: Path,
    *,
    session_id: str = "s-phase22-claude",
    user_text: str = "请把预约时间改为120分钟",
    assistant_text: str = "已改为预约时间120分钟",
    count: int = 1,
) -> Path:
    home = root / "claude-home"
    session_dir = home / "projects" / "demo-group"
    session_dir.mkdir(parents=True, exist_ok=True)
    version = "2.1.334"
    cwd = str(project)

    for index in range(count):
        sid = session_id if count == 1 else f"{session_id}-{index:03d}"
        text = user_text if count == 1 else f"{user_text} 第{index}项"
        reply = assistant_text if count == 1 else f"{assistant_text} 第{index}项"

        def base(record_type: str, uuid: str, second: int) -> dict:
            return {
                "type": record_type,
                "uuid": f"{sid}-{uuid}",
                "sessionId": sid,
                "version": version,
                "cwd": cwd,
                "timestamp": f"2026-12-17T10:00:{second:02d}Z",
            }

        user1 = base("user", "u1", 0)
        user1["message"] = {"role": "user", "content": text}
        assistant1 = base("assistant", "a1", 1)
        assistant1["message"] = {
            "id": f"msg_1_{sid}",
            "role": "assistant",
            "model": "claude-demo",
            "content": [{"type": "text", "text": reply}],
        }
        assistant_tool = base("assistant", "a2", 2)
        assistant_tool["message"] = {
            "id": f"msg_tool_1_{sid}",
            "role": "assistant",
            "model": "claude-demo",
            "content": [
                {
                    "type": "tool_use",
                    "id": f"toolu_1_{sid}",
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
                    "tool_use_id": f"toolu_1_{sid}",
                    "content": "1 passed in 0.1s",
                }
            ],
        }
        tool_result["permissionDecision"] = {"decision": "accept", "source": "user_temporary"}
        path = session_dir / f"{sid}.jsonl"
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
    th.store_record(db_path, th.build_record(raw))


def make_trae_db(root: Path, project: Path) -> Path:
    db_path = root / "trae" / "events.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    base = {
        "cwd": str(project),
        "workspace_roots": [str(project)],
        "agent_id": "solo_agent",
        "agent_type": "solo_agent",
    }
    session_id = "trae-phase22-001"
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
    return db_path


def wait_job(service: uc.ConsoleService, job_id: str, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = service.get_job({"job_id": job_id})
        if job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.03)
    raise AssertionError(f"job timeout: {job_id}")


class ConsoleTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="at-phase22-")
        self.root = Path(self.tmp.name)
        self.project = make_git_project(self.root)
        self.codex_home = make_codex_home(self.root, self.project)
        self.claude_home = make_claude_home(self.root, self.project)
        self.trae_db = make_trae_db(self.root, self.project)
        self.db = self.root / "data" / "agenttransfer.db"
        self.runtime = self.root / "runtime"
        self.source_paths = {
            "codex_home": str(self.codex_home),
            "claude_home": str(self.claude_home),
            "trae_db": str(self.trae_db),
        }
        self.service = uc.ConsoleService(self.db, self.runtime, self.source_paths)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def scan(self) -> dict:
        result = self.service.start_scan({})
        job = wait_job(self.service, result["job_id"])
        self.assertEqual(job["status"], "succeeded", job.get("error"))
        return job


class Phase22ConsoleTests(ConsoleTestBase):
    def test_empty_overview_has_no_fake_data(self) -> None:
        empty_root = self.root / "empty-homes"
        empty_root.mkdir()
        db = self.root / "empty.db"
        service = uc.ConsoleService(
            db,
            self.runtime,
            {
                "codex_home": str(empty_root / "codex"),
                "claude_home": str(empty_root / "claude"),
                "trae_db": str(empty_root / "trae.db"),
            },
        )
        overview = service.overview()
        self.assertTrue(overview["initialized"])
        self.assertEqual(overview["counts"]["sessions"], 0)
        self.assertEqual(overview["counts"]["projects"], 0)
        self.assertEqual(overview["recent_sessions"], [])
        self.assertEqual(overview["recent_projects"], [])
        self.assertEqual(len(overview["sources"]), 3)
        self.assertTrue(all(item["connection_state"] != "recording" for item in overview["sources"]))
        self.assertEqual(service.sessions({})["count"], 0)
        self.assertEqual(service.search({"query": "不存在的短语"})["count"], 0)

    def test_scan_job_progress_and_unified_queries(self) -> None:
        hashes_before = {
            "codex_state": sha256_file(self.codex_home / "state_5.sqlite"),
            "claude_jsonl": sha256_file(self.claude_home / "projects" / "demo-group" / "s-phase22-claude.jsonl"),
            "trae_db": sha256_file(self.trae_db),
        }
        job = self.scan()
        totals = job["result"]["totals"]
        self.assertEqual(totals["sessions_indexed"], 3)
        self.assertEqual(totals["messages_indexed"], 8)
        self.assertEqual(totals["tool_calls_indexed"], 2)
        self.assertEqual(totals["events_indexed"], 5)
        self.assertGreaterEqual(job["percent"], 99)
        self.assertTrue(any(entry["stage"] == "source_done" for entry in job["logs"]))

        overview = self.service.overview()
        self.assertEqual(overview["counts"]["projects"], 1)
        self.assertEqual(overview["counts"]["sessions"], 3)
        self.assertEqual(overview["counts"]["sources_connected"], 3)
        self.assertEqual(
            {item["id"]: item["connection_state"] for item in overview["sources"]},
            {"codex": "recording", "claude": "recording", "trae": "recording"},
        )
        project = self.service.projects({})["items"][0]
        self.assertEqual(project["name"], "演示 项目")
        self.assertEqual(sorted(project["sources"]), ["claude", "codex", "trae"])
        self.assertEqual(project["session_count"], 3)
        self.assertTrue(project["roots"])

        detail = self.service.project_detail({"project_id": project["id"]})
        self.assertEqual(len(detail["sessions"]), 3)
        listing = self.service.sessions({"source": "trae"})
        self.assertEqual(listing["count"], 1)
        self.assertTrue(any(item["id"] == "imported" for item in listing["filters"]["sources"]) is False)

        hits = self.service.search({"query": "预约时间"})
        self.assertEqual(hits["count"], 2)
        self.assertIn("预约时间", hits["items"][0]["snippet"])
        chinese_hits = self.service.search({"query": "预约功能第01轮"})
        self.assertEqual(chinese_hits["count"], 1)

        session_id = hits["items"][0]["session_id"]
        messages = self.service.messages({"session_id": session_id, "include_tools": False})
        self.assertEqual(messages["message_count"], 2)
        self.assertEqual(messages["session"]["tool_call_count"], 1)
        with_tools = self.service.messages({"session_id": session_id, "include_tools": True})
        self.assertEqual(len(with_tools["tool_calls"]), 1)

        hashes_after = {
            "codex_state": sha256_file(self.codex_home / "state_5.sqlite"),
            "claude_jsonl": sha256_file(self.claude_home / "projects" / "demo-group" / "s-phase22-claude.jsonl"),
            "trae_db": sha256_file(self.trae_db),
        }
        self.assertEqual(hashes_before, hashes_after)

    def test_export_import_roundtrip_and_failed_import_retry(self) -> None:
        self.scan()
        sessions = self.service.sessions({})["items"]
        codes = [item["source"] for item in sessions]
        export_ids = [item["id"] for item in sessions if item["source"] in ("codex", "claude")]
        self.assertEqual(len(export_ids), 2)
        out = self.root / "导出 目录" / "上下文 包.json"
        start = self.service.start_export({"session_ids": export_ids, "path": str(out)})
        export_job = wait_job(self.service, start["job_id"])
        self.assertEqual(export_job["status"], "succeeded", export_job.get("error"))
        result = export_job["result"]
        self.assertTrue(out.is_file())
        self.assertEqual(result["sha256"], sha256_file(out))
        self.assertEqual(result["totals"]["sessions"], 2)
        document = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(document["schema_version"], uc.BUNDLE_SCHEMA_VERSION)
        self.assertEqual(len(document["sessions"]), 2)
        self.assertFalse(document["redaction"]["applied"])

        transfers = self.service.transfers({})["items"]
        self.assertEqual(transfers[0]["kind"], "export_sessions")
        self.assertEqual(transfers[0]["status"], "success")

        imported = self.service.start_import({"path": str(out)})
        import_job = wait_job(self.service, imported["job_id"])
        self.assertEqual(import_job["status"], "succeeded", import_job.get("error"))
        self.assertEqual(import_job["result"]["totals"]["imported_sessions"], 2)
        self.assertEqual(import_job["result"]["totals"]["messages"], 4)
        overview = self.service.overview()
        self.assertEqual(overview["counts"]["sessions"], 5)
        imported_sessions = self.service.sessions({"source": "imported"})["items"]
        self.assertEqual(len(imported_sessions), 2)
        self.assertEqual(sorted(item["source"] for item in sessions), sorted(codes))
        imported_detail = self.service.messages({"session_id": imported_sessions[0]["id"], "include_tools": False})
        self.assertIn("从会话上下文包导入", " ".join(imported_detail["session"]["limitations"]))
        self.assertFalse(imported_detail["messages"][0]["content"] == "")

        again = self.service.start_import({"path": str(out)})
        again_job = wait_job(self.service, again["job_id"])
        self.assertEqual(again_job["status"], "succeeded")
        self.assertEqual(self.service.overview()["counts"]["sessions"], 5)

        bad = self.root / "bad.json"
        bad.write_text("{not valid json", encoding="utf-8")
        bad_start = self.service.start_import({"path": str(bad)})
        bad_job = wait_job(self.service, bad_start["job_id"])
        self.assertEqual(bad_job["status"], "failed")
        self.assertIn("合法 JSON", bad_job["error"]["message"])
        bad_transfer = self.service.transfers({})["items"][0]
        self.assertEqual(bad_transfer["status"], "failed")
        self.assertEqual(bad_transfer["detail"]["kind"], "import_sessions")

        retried = self.service.retry_job({"job_id": bad_job["id"]})
        retried_job = wait_job(self.service, retried["id"])
        self.assertEqual(retried_job["status"], "failed")
        self.assertEqual(retried_job["retry_of"], bad_job["id"])

    def test_cancel_and_retry_scan_job(self) -> None:
        many_root = self.root / "many"
        project = make_git_project(many_root, "批量项目")
        claude_home = make_claude_home(many_root, project, count=140)
        db = self.root / "cancel.db"
        service = uc.ConsoleService(
            db,
            self.runtime,
            {
                "codex_home": str(many_root / "none-codex"),
                "claude_home": str(claude_home),
                "trae_db": str(many_root / "none-trae.db"),
            },
        )
        start = service.start_scan({"sources": ["claude"], "max_sessions": 500})
        service.cancel_job({"job_id": start["job_id"]})
        cancelled = wait_job(service, start["job_id"], timeout=30)
        self.assertEqual(cancelled["status"], "cancelled")
        retried = service.retry_job({"job_id": cancelled["id"]})
        retried_job = wait_job(service, retried["id"], timeout=60)
        self.assertEqual(retried_job["status"], "succeeded", retried_job.get("error"))
        self.assertEqual(retried_job["retry_of"], cancelled["id"])
        self.assertGreaterEqual(service.overview()["counts"]["sessions"], 1)

    def test_source_actions_settings_and_trae_policy(self) -> None:
        self.scan()
        tested = self.service.test_source({"source": "trae"})
        self.assertEqual(tested["detect"]["status"], "available")
        self.assertEqual(tested["source"]["connection_state"], "recording")

        paused = self.service.source_action({"source": "trae", "action": "pause"})
        self.assertTrue(paused["source"]["capture_paused"])
        self.assertEqual(paused["source"]["connection_state"], "paused")
        policy_path = th.policy_path(self.trae_db)
        self.assertTrue(policy_path.is_file())
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertTrue(policy["paused"])

        resumed = self.service.source_action({"source": "trae", "action": "resume"})
        self.assertFalse(resumed["source"]["capture_paused"])
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertFalse(policy["paused"])

        disabled = self.service.source_action({"source": "codex", "action": "disable"})
        self.assertFalse(disabled["source"]["enabled"])
        self.assertEqual(disabled["source"]["connection_state"], "disabled")
        enabled = self.service.source_action({"source": "codex", "action": "enable"})
        self.assertTrue(enabled["source"]["enabled"])

        updated = self.service.update_settings(
            {
                "patch": {
                    "save_tool_arguments": True,
                    "save_assistant_reply": False,
                    "excluded_projects": [str(self.root / "never-excluded")],
                }
            }
        )
        self.assertTrue(updated["capture_settings"]["save_tool_arguments"])
        self.assertFalse(updated["capture_settings"]["save_assistant_reply"])
        policy = json.loads(policy_path.read_text(encoding="utf-8"))
        self.assertFalse(policy["save_assistant_reply"])
        self.assertTrue(policy["save_tool_arguments"])

        with self.assertRaises(uc.ConsoleError) as ctx:
            self.service.update_settings({"patch": {"unknown_key": True}})
        self.assertEqual(ctx.exception.code, "bad_request")

        paused_all = self.service.update_settings({"patch": {"paused": True}})
        self.assertTrue(paused_all["capture_settings"]["paused"])
        self.assertTrue(json.loads(policy_path.read_text(encoding="utf-8"))["paused"])


class StubDialogs:
    def __init__(self, save_path: Path, open_path: Path) -> None:
        self.save_path = str(save_path)
        self.open_path = str(open_path)

    def call(self, action: str, **kwargs):
        if action == "save":
            return self.save_path
        if action == "file":
            return self.open_path
        return None


class Phase22HostHttpTests(ConsoleTestBase):
    def test_console_web_entry_and_routes(self) -> None:
        html = (ROOT / "app" / "host" / "console.html").read_text(encoding="utf-8")
        script = (ROOT / "app" / "host" / "console.js").read_text(encoding="utf-8")
        for marker in (
            'id="page-home"', 'id="page-projects"', 'id="page-sessions"',
            'id="page-settings"', 'id="session-search"', 'id="session-select-all"',
            'id="btn-export-selected"', 'id="export-modal"', 'id="import-path"',
            'id="legacy-frame"', 'id="active-task-strip"', 'id="task-drawer"',
            'id="settings-sources"', 'id="btn-global-pause"', 'data-src="/legacy"',
        ):
            self.assertIn(marker, html)
        for marker in (
            "unified/overview", "unified/sessions", "unified/search",
            "unified/messages", "unified/export-sessions", "unified/import-sessions",
            "unified/job-cancel", "unified/job-retry", "unified/source-test",
            "data-select-session", "legacy-frame",
        ):
            self.assertIn(marker, script)

        dialogs = StubDialogs(self.root / "picked.json", self.root / "picked-in.json")
        httpd, api, state = host.create_server(
            0, self.runtime, dialogs, data_db=self.db, source_paths=self.source_paths
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{api.port}"

        def get_text(path: str) -> str:
            with urllib.request.urlopen(base + path, timeout=5) as response:
                return response.read().decode("utf-8")

        def post_json(action: str, body: dict) -> dict:
            request = urllib.request.Request(
                base + "/api/" + action,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-AT-Token": api.token},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            page = get_text("/")
            self.assertIn("console-shell", page)
            match = re.search(r'name="at-token" content="([^"]+)"', page)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(1), api.token)
            legacy = get_text("/legacy")
            self.assertIn('id="panel-choose"', legacy)
            css = get_text("/console.css")
            self.assertIn(".console-shell", css)
            js = get_text("/console.js")
            self.assertIn("unified/overview", js)

            overview = post_json("unified/overview", {})
            self.assertTrue(overview["ok"])
            self.assertEqual(overview["data"]["counts"]["sessions"], 0)
            saved = post_json("dialog/save", {"kind": "session_bundle"})
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["data"]["path"], str(self.root / "picked.json"))
            picked = post_json("dialog/file", {"kind": "session_bundle"})
            self.assertEqual(picked["data"]["path"], str(self.root / "picked-in.json"))

            started = post_json("unified/scan", {})
            self.assertTrue(started["ok"])
            job_id = started["data"]["job_id"]
            deadline = time.time() + 20
            job = None
            while time.time() < deadline:
                payload = post_json("unified/jobs", {"limit": 10})
                job = next(item for item in payload["data"]["jobs"] if item["id"] == job_id)
                if job["status"] not in ("queued", "running"):
                    break
                time.sleep(0.05)
            self.assertEqual(job["status"], "succeeded", job.get("error"))
            overview = post_json("unified/overview", {})
            self.assertEqual(overview["data"]["counts"]["sessions"], 3)
            self.assertEqual(post_json("unified/search", {"query": "预约"})["data"]["count"] >= 1, True)

            bad = post_json("unified/messages", {"session_id": "missing"})
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"]["code"], "not_found")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
