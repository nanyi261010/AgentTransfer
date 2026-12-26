"""Phase 17 D1-D3 / U1-U3 / P1: desktop detach APIs, UI and build.

Synthetic Claude/Codex homes and a real legacy handoff sample are used. No real
Claude/Codex home is modified and no model or CLI is invoked.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import claude_native as cn  # noqa: E402
import detach_jobs as dj  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402

CLAUDE_SESSION = "s-phase17-claude-1"
CODEX_THREAD = "thread-phase17-codex-1"
VERSION = "2.1.330"
LEGACY_HANDOFF = ROOT / "sample" / "lab-booking-guard" / "handoff.json"


def sha256_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


def claude_records(cwd: Path, session_id: str = CLAUDE_SESSION) -> list[dict]:
    return [
        {
            "type": "user",
            "uuid": "u1",
            "sessionId": session_id,
            "version": VERSION,
            "cwd": str(cwd),
            "timestamp": "2026-12-05T10:00:00Z",
            "title": "预约冲突检查",
            "message": {"role": "user", "content": "读取 app.txt"},
        },
        {
            "type": "assistant",
            "uuid": "a1",
            "sessionId": session_id,
            "version": VERSION,
            "cwd": str(cwd),
            "timestamp": "2026-12-05T10:00:01Z",
            "message": {
                "id": "m1",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [
                    {"type": "text", "text": "我先读取"},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "Read",
                        "input": {"file_path": "app.txt"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u2",
            "sessionId": session_id,
            "version": VERSION,
            "cwd": str(cwd),
            "timestamp": "2026-12-05T10:00:02Z",
            "permissionDecision": {"decision": "accept", "source": "user_temporary"},
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "base"}
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "a2",
            "sessionId": session_id,
            "version": VERSION,
            "cwd": str(cwd),
            "timestamp": "2026-12-05T10:00:03Z",
            "message": {
                "id": "m2",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "已读取"}],
            },
        },
    ]


def create_claude_home(base: Path, session_id: str = CLAUDE_SESSION) -> tuple[Path, Path]:
    home = base / "claude-home"
    cwd = base / "repo"
    cwd.mkdir(parents=True, exist_ok=True)
    path = home / "projects" / "D--Study-demo" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in claude_records(cwd, session_id)
        )
        + "\n",
        encoding="utf-8",
    )
    return home, path


def create_claude_desktop_home(
    base: Path, projects_by_hash: dict[str, Path]
) -> tuple[Path, Path]:
    agent_base = base / "agent-sessions"
    org_dir = agent_base / "acct" / "00000000"
    org_dir.mkdir(parents=True, exist_ok=True)
    home = base / "claude-home"
    home.mkdir(parents=True, exist_ok=True)
    for index, (sandbox_hash, project) in enumerate(projects_by_hash.items()):
        sandbox = org_dir / sandbox_hash
        host_cwd = sandbox / "host-cwd"
        session_dir = sandbox / ".claude" / "projects" / "session"
        session_dir.mkdir(parents=True, exist_ok=True)
        session_id = f"s-desktop-{index + 1}"
        raw = "\n".join(
            json.dumps(record, ensure_ascii=False)
            for record in claude_records(host_cwd, session_id)
        ).replace("toolu_1", f"toolu_{index + 1}")
        (session_dir / f"{session_id}.jsonl").write_text(raw + "\n", encoding="utf-8")
        (org_dir / f"local_{sandbox_hash}-1111.json").write_text(
            json.dumps({
                "sessionId": f"local_{sandbox_hash}-1111",
                "cliSessionId": session_id,
                "userSelectedFolders": [str(project)],
                "folderMountNames": {str(project): project.name},
            }, ensure_ascii=False),
            encoding="utf-8",
        )
    return home, agent_base


def create_codex_home(base: Path) -> tuple[Path, Path]:
    home = base / "codex-home"
    home.mkdir(parents=True)
    repo = base / "codex-repo"
    repo.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(home / "state_5.sqlite")
    state.execute(
        """
        create table threads (
            id text primary key, rollout_path text, created_at_ms integer,
            updated_at_ms integer, cwd text, title text, cli_version text,
            originator text, model text, model_provider text, agent_role text,
            agent_nickname text, archived integer
        )
        """
    )
    state.execute(
        "insert into threads values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            CODEX_THREAD,
            str(home / "sessions" / "missing.jsonl"),
            1764600000000,
            1764600100000,
            str(repo),
            "检查预约冲突",
            "test-cli-0.0.0",
            "codex_work_desktop",
            "test-model",
            "test-provider",
            "primary",
            "",
            0,
        ),
    )
    state.commit()
    state.close()
    history = sqlite3.connect(home / "thread_history_1.sqlite")
    history.execute(
        """
        create table thread_items (
            thread_id text, item_id text, rollout_ordinal integer,
            created_at_ms integer, item_type text, item_json text, turn_id text
        )
        """
    )
    items = [
        ("item-1", 1, "userMessage", {"id": "item-1", "content": [{"type": "text", "text": "请检查预约冲突。"}]}),
        ("item-2", 2, "agentMessage", {"id": "item-2", "text": "我先查看实现。"}),
        (
            "item-3",
            3,
            "commandExecution",
            {
                "id": "item-3",
                "command": "python -m pytest",
                "cwd": str(repo),
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "1 passed",
            },
        ),
    ]
    for item_id, ordinal, item_type, payload in items:
        history.execute(
            "insert into thread_items values (?,?,?,?,?,?,?)",
            (
                CODEX_THREAD,
                item_id,
                ordinal,
                1764600001000 + ordinal * 1000,
                item_type,
                json.dumps(payload, ensure_ascii=False),
                "turn-1",
            ),
        )
    history.commit()
    history.close()
    return home, repo


class FakeDialogs:
    def call(self, _kind: str, **_options):
        return ""

    def run(self) -> None:
        return None

    def stop(self) -> None:
        return None


class HostHarness:
    def __init__(self, runtime: Path):
        self.runtime = runtime
        self.httpd, self.api, self.state = host.create_server(
            port=0, runtime=runtime, dialogs=FakeDialogs()
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.api.port}"

    def call(self, action: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.base + "/api/" + action,
            data=json.dumps(body or {}).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-AT-Token": self.api.token,
            },
        )
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8"))

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class DesktopDetachTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-phase17-"))
        self.host = HostHarness(self.temp / "runtime")

    def tearDown(self) -> None:
        self.host.stop()
        shutil.rmtree(self.temp, ignore_errors=True)

    def test_d1_claude_detach_and_idempotency(self) -> None:
        home, session_file = create_claude_home(self.temp)
        before = cn._source_hash_scope(home, session_file)
        env = self.host.call(
            "passport/detach-env", {"source": "claude", "claude_home": str(home)}
        )
        self.assertTrue(env["ok"], env)
        data = env["data"]
        self.assertTrue(data["available"])
        self.assertTrue(data["home"])
        self.assertEqual(len(data["sessions"]), 1)
        session = data["sessions"][0]
        self.assertEqual(session["session_id"], CLAUDE_SESSION)
        self.assertEqual(session["records"], 4)
        self.assertEqual(session["tool_calls"], 1)
        self.assertEqual(session["title"], "预约冲突检查")
        self.assertNotIn("message", json.dumps(session, ensure_ascii=False))

        out = self.temp / "passport-claude"
        response = self.host.call(
            "passport/detach-start",
            {
                "source": "claude",
                "session_id": CLAUDE_SESSION,
                "claude_home": str(home),
                "out": str(out),
            },
        )
        self.assertTrue(response["ok"], response)
        result = response["data"]
        self.assertEqual(result["state"], "published")
        self.assertFalse(result["already_detached"])
        self.assertTrue(Path(result["result"]["passport"]).is_dir())
        self.assertFalse(result["result"]["full_agent_transfer"])
        summary = pc.validate_passport(out)
        self.assertGreaterEqual(summary["turn_count"], 2)
        self.assertTrue((out / "manifest.json").is_file())
        after = cn._source_hash_scope(home, session_file)
        self.assertEqual(before, after)

        jobs_before = self.host.call("passport/detach-jobs", {})["data"]["jobs"]
        again = self.host.call(
            "passport/detach-start",
            {
                "source": "claude",
                "session_id": CLAUDE_SESSION,
                "claude_home": str(home),
                "out": str(out),
            },
        )
        self.assertTrue(again["ok"], again)
        self.assertTrue(again["data"]["already_detached"])
        self.assertEqual(again["data"]["job_id"], result["job_id"])
        jobs_after = self.host.call("passport/detach-jobs", {})["data"]["jobs"]
        self.assertEqual(len(jobs_before), len(jobs_after))

        other = self.temp / "passport-claude-other"
        elsewhere = self.host.call(
            "passport/detach-start",
            {
                "source": "claude",
                "session_id": CLAUDE_SESSION,
                "claude_home": str(home),
                "out": str(other),
            },
        )
        self.assertTrue(elsewhere["ok"], elsewhere)
        self.assertFalse(elsewhere["data"]["already_detached"])
        self.assertIn("already_detached_elsewhere", elsewhere["data"]["warnings"])
        self.assertEqual(elsewhere["data"]["existing"]["passport"], result["result"]["passport"])
        self.assertTrue((other / "manifest.json").is_file())

        non_empty = self.temp / "full-out"
        non_empty.mkdir()
        (non_empty / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        blocked = self.host.call(
            "passport/detach-start",
            {
                "source": "claude",
                "session_id": CLAUDE_SESSION,
                "claude_home": str(home),
                "out": str(non_empty),
            },
        )
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"]["code"], "output_not_empty")
        self.assertTrue((non_empty / "foreign.txt").is_file())

    def test_d4_claude_desktop_same_project_sessions(self) -> None:
        project = self.temp / "AgentTransfer"
        project.mkdir()
        other = self.temp / "OtherProject"
        other.mkdir()
        home, agent_base = create_claude_desktop_home(
            self.temp,
            {"aaaa1111": project, "bbbb2222": project, "cccc3333": other},
        )
        with mock.patch.dict(
            os.environ, {"CLAUDE_AGENT_SESSIONS_DIR": str(agent_base)}
        ):
            env = self.host.call(
                "passport/detach-env",
                {"source": "claude", "claude_home": str(home)},
            )
            self.assertTrue(env["ok"], env)
            by_id = {row["session_id"]: row for row in env["data"]["sessions"]}
            self.assertEqual(by_id["s-desktop-1"]["project"], "AgentTransfer")
            self.assertEqual(by_id["s-desktop-2"]["project"], "AgentTransfer")
            self.assertEqual(by_id["s-desktop-3"]["project"], "OtherProject")
            out = self.temp / "passport-desktop-multi"
            response = self.host.call(
                "passport/detach-start",
                {
                    "source": "claude",
                    "session_id": "s-desktop-1",
                    "session_ids": ["s-desktop-1", "s-desktop-2"],
                    "claude_home": str(home),
                    "out": str(out),
                },
            )
            self.assertTrue(response["ok"], response)
            self.assertEqual(response["data"]["state"], "published")
            index = json.loads(
                (out / "memory" / "history_index.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(index.get("sessions") or []), 2)
            self.assertTrue(
                all(item["cwd"] == str(project) for item in index["sessions"])
            )
            mixed = self.host.call(
                "passport/detach-start",
                {
                    "source": "claude",
                    "session_id": "s-desktop-1",
                    "session_ids": ["s-desktop-1", "s-desktop-3"],
                    "claude_home": str(home),
                    "out": str(self.temp / "passport-desktop-mixed"),
                },
            )
            self.assertFalse(mixed["ok"])
            self.assertEqual(mixed["error"]["code"], "mixed_projects")

    def test_d2_codex_detach(self) -> None:
        home, _repo = create_codex_home(self.temp)

        before = sha256_tree(home)
        env = self.host.call(
            "passport/detach-env", {"source": "codex", "codex_home": str(home)}
        )
        self.assertTrue(env["ok"], env)
        data = env["data"]
        self.assertTrue(data["available"], data)
        self.assertEqual(len(data["sessions"]), 1)
        session = data["sessions"][0]
        self.assertEqual(session["session_id"], CODEX_THREAD)
        self.assertEqual(session["title"], "检查预约冲突")
        self.assertEqual(session["title_source"], "title_field")
        self.assertGreaterEqual(session["records"], 3)
        self.assertGreaterEqual(session["tool_calls"], 1)

        out = self.temp / "passport-codex"
        response = self.host.call(
            "passport/detach-start",
            {
                "source": "codex",
                "session_id": CODEX_THREAD,
                "codex_home": str(home),
                "out": str(out),
            },
        )
        self.assertTrue(response["ok"], response)
        result = response["data"]["result"]
        self.assertFalse(result["full_agent_transfer"])
        self.assertTrue((out / "manifest.json").is_file())
        probe = json.loads((out / "memory" / "history_index.json").read_text(encoding="utf-8"))
        self.assertEqual(probe["source_probe"]["source"], "codex")
        agent = json.loads((out / "agent.json").read_text(encoding="utf-8"))
        self.assertEqual(str(agent["source_host"]["tool"]).lower(), "codex")
        self.assertEqual(before, sha256_tree(home))

    def test_d3_legacy_detach_and_errors(self) -> None:
        if not LEGACY_HANDOFF.is_file():
            self.skipTest("缺少 legacy 样例 handoff.json")
        env = self.host.call("passport/detach-env", {"source": "legacy"})
        self.assertTrue(env["ok"], env)
        self.assertTrue(env["data"]["available"])
        self.assertEqual(env["data"]["sessions"], [])

        out = self.temp / "passport-legacy"
        response = self.host.call(
            "passport/detach-start",
            {"source": "legacy", "bundle": str(LEGACY_HANDOFF), "out": str(out)},
        )
        self.assertTrue(response["ok"], response)
        result = response["data"]["result"]
        self.assertFalse(result["full_agent_transfer"])
        self.assertTrue((out / "manifest.json").is_file())

        missing = self.host.call(
            "passport/detach-start",
            {
                "source": "legacy",
                "bundle": str(self.temp / "missing.agenttransfer"),
                "out": str(self.temp / "nope"),
            },
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"]["code"], "source_unavailable")

    def test_startup_reconcile_marks_interrupted(self) -> None:
        runtime = self.temp / "reconcile-runtime"
        dead = 999999
        while dj.process_alive(dead):
            dead += 1
        dj.create_job(
            runtime,
            key="claude:s-interrupted",
            source={"kind": "claude", "session_id": "s-interrupted"},
            out=self.temp / "never-published",
            job_id="dt-interrupted",
            pid=dead,
        )
        second = HostHarness(runtime)
        try:
            jobs = second.call("passport/detach-jobs", {})["data"]["jobs"]
            self.assertEqual(jobs[0]["job_id"], "dt-interrupted")
            self.assertEqual(jobs[0]["state"], "interrupted")
        finally:
            second.stop()
        self.assertFalse((self.temp / "never-published").exists())


class StaticAndBuildTests(unittest.TestCase):
    def test_u1_ui_elements_exist(self) -> None:
        html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        for marker in (
            'id="detach-card"',
            'data-source="claude"',
            'data-source="codex"',
            'data-source="trae"',
            'data-source="paste"',
            'data-source="legacy"',
            'id="detach-timeline"',
            'id="btn-detach-retry"',
            'id="btn-detach-cleanup"',
            'id="detach-interrupted"',
        ):
            self.assertIn(marker, html)
        for marker in (
            "passport/detach-env",
            "passport/detach-start",
            "passport/detach-state",
            "passport/detach-jobs",
            "passport/detach-cleanup",
        ):
            self.assertIn(marker, js)

    def test_u2_no_native_session_option(self) -> None:
        html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        self.assertNotIn("claude_session", html)
        self.assertNotIn("claude_session", js)
        self.assertNotIn("claude_session", pp.ATTACH_TARGETS)

    def test_u3_duplicate_click_guards(self) -> None:
        js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        self.assertIn("if (S.detach.running) return;", js)
        self.assertIn('$("btn-detach-start").disabled = true', js)
        self.assertIn("detach_locked", (ROOT / "tools" / "detach_jobs.py").read_text(encoding="utf-8"))
        self.assertIn("busy", (ROOT / "tools" / "agenttransfer_host.py").read_text(encoding="utf-8"))

    def test_p1_version_and_package(self) -> None:
        build = (ROOT / "tools" / "build_phase8_package.py").read_text(encoding="utf-8")
        exe_build = (ROOT / "tools" / "build_desktop_exe.py").read_text(encoding="utf-8")
        desktop = (ROOT / "tools" / "desktop_app.py").read_text(encoding="utf-8")
        self.assertIn('PACKAGE_VERSION = "0.9.11"', build)
        self.assertIn('VERSION = "0.9.11"', exe_build)
        self.assertIn('APP_VERSION = "0.9.11"', desktop)
        for name in (
            "claude_native.py",
            "claude_integrations.py",
            "detach_jobs.py",
            "zstd_backend.py",
            "draft_extract.py",
        ):
            self.assertIn(name, build)
        self.assertIn("agentpassport.v0.schema.json", build)

        package = ROOT / "dist" / "desktop" / "AgentTransfer-0.9.11" / "package-manifest.json"
        if package.is_file():
            manifest = json.loads(package.read_text(encoding="utf-8"))
            self.assertEqual(manifest["package_version"], "0.9.11")
            paths = {item["path"] for item in manifest.get("files") or []}
            for name in (
                "tools/claude_native.py",
                "tools/claude_integrations.py",
                "tools/detach_jobs.py",
                "tools/zstd_backend.py",
                "tools/draft_extract.py",
                "schema/agentpassport.v0.schema.json",
            ):
                self.assertIn(name, paths)
        exe = ROOT / "dist" / "desktop" / "AgentTransfer-0.9.11" / "AgentTransfer.exe"
        if exe.is_file():
            completed = subprocess.run(
                [str(exe), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(completed.stdout.strip(), "0.9.11")


if __name__ == "__main__":
    unittest.main(verbosity=2)
