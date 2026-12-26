"""Phase 20: TRAE Hooks collector prototype and lab verification tests.

Run: python tools/test_phase20_trae_hooks.py -v

These tests use synthetic hook payloads and a temporary SQLite database. They
does NOT claim to be real TRAE session evidence; real evidence is collected in
the isolated lab project and checked by tools/phase20_lab.py verify.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import phase20_lab as lab  # noqa: E402
import trae_hooks as th  # noqa: E402

COLLECTOR = str(TOOLS / "trae_hooks.py")


def run_collect(db_path: Path, payload: object, timeout: float = 15.0) -> subprocess.CompletedProcess:
    raw = payload if isinstance(payload, (bytes, str)) else json.dumps(payload, ensure_ascii=False)
    if isinstance(raw, str):
        data = raw.encode("utf-8")
    else:
        data = raw
    return subprocess.run(
        [sys.executable, COLLECTOR, "collect", "--db", str(db_path)],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


class TraeHooksCollectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-phase20-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = self.tmp / "events.db"

    def test_01_collect_three_core_events_with_exact_text(self):
        base = {
            "session_id": "sess-real-1",
            "cwd": str(self.tmp / "project"),
            "workspace_roots": [str(self.tmp / "project")],
        }
        events = [
            {**base, "hook_event_name": "SessionStart", "source": "startup"},
            {
                **base,
                "hook_event_name": "UserPromptSubmit",
                "prompt": "第03轮：代码块测试\n```python\nprint('中文' + \"引号\")\n```",
            },
            {
                **base,
                "hook_event_name": "Stop",
                "stop_hook_active": False,
                "loop_count": 0,
                "last_assistant_message": "长回复" + ("甲" * 20000) + "\n结尾",
            },
        ]
        for payload in events:
            proc = run_collect(self.db, payload)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
        rows = th.fetch_events(self.db)
        self.assertEqual([r["event_type"] for r in rows], ["SessionStart", "UserPromptSubmit", "Stop"])
        self.assertEqual(rows[0]["payload"]["source"], "startup")
        self.assertEqual(rows[1]["payload"]["prompt"], events[1]["prompt"])
        self.assertEqual(rows[2]["payload"]["last_assistant_message"], events[2]["last_assistant_message"])
        self.assertEqual(rows[2]["payload_bytes"], len(rows[2]["payload_json"].encode("utf-8")))
        self.assertGreater(rows[2]["payload_bytes"], 20000)
        self.assertTrue(all(row["integrity_ok"] for row in rows))
        self.assertTrue(all(row["session_id"] == "sess-real-1" for row in rows))

    def test_02_invalid_json_fails_open_without_stdout_or_content_log(self):
        secret = "sk-should-not-be-logged-123456"
        proc = run_collect(self.db, "{\"bad\": " + secret)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")
        self.assertEqual(th.fetch_events(self.db), [])
        log = th.error_log_path(self.db)
        self.assertTrue(log.exists())
        text = log.read_text(encoding="utf-8")
        self.assertIn("invalid_json", text)
        self.assertNotIn(secret, text)

    def test_03_empty_and_non_object_payload_fail_open(self):
        for raw in (b"", b"   ", b"[]"):
            proc = run_collect(self.db, raw)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
        self.assertEqual(th.fetch_events(self.db), [])

    def test_04_locked_db_spools_then_drains_on_next_event(self):
        run_collect(self.db, {
            "session_id": "s1",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "first",
            "cwd": str(self.tmp),
        })
        con = sqlite3.connect(str(self.db), timeout=0.2)
        try:
            con.execute("BEGIN EXCLUSIVE")
            started = time.time()
            proc = run_collect(self.db, {
                "session_id": "s1",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "第二个-排队",
                "cwd": str(self.tmp),
            })
            elapsed = time.time() - started
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
            self.assertLess(elapsed, 8.0)
            pending = list(th.pending_dir(self.db).glob("*.json"))
            self.assertEqual(len(pending), 1)
            con.rollback()
        finally:
            con.close()
        proc = run_collect(self.db, {
            "session_id": "s1",
            "hook_event_name": "Stop",
            "last_assistant_message": "third",
            "stop_hook_active": False,
            "loop_count": 0,
            "cwd": str(self.tmp),
        })
        self.assertEqual(proc.returncode, 0)
        rows = th.fetch_events(self.db)
        prompts = [r["payload"].get("prompt") for r in rows if r["event_type"] == "UserPromptSubmit"]
        self.assertEqual(prompts, ["first", "第二个-排队"])
        self.assertEqual(len([r for r in rows if r["event_type"] == "Stop"]), 1)
        self.assertEqual(list(th.pending_dir(self.db).glob("*.json")), [])

    def test_05_concurrent_collectors_lose_no_events(self):
        procs = []
        for index in range(8):
            payload = {
                "session_id": f"parallel-{index % 2}",
                "hook_event_name": "UserPromptSubmit",
                "prompt": f"并发消息 {index}",
                "cwd": str(self.tmp),
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            procs.append(subprocess.Popen(
                [sys.executable, COLLECTOR, "collect", "--db", str(self.db)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
            procs[-1].stdin.write(raw)
            procs[-1].stdin.close()
        for proc in procs:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, err.decode("utf-8", "replace"))
            self.assertEqual(out, b"")
        rows = th.fetch_events(self.db)
        self.assertEqual(len(rows), 8)
        self.assertEqual({r["payload"]["prompt"] for r in rows}, {f"并发消息 {i}" for i in range(8)})
        self.assertEqual(th.summarize(self.db)["pending_count"], 0)
        self.assertTrue(all(r["integrity_ok"] for r in rows))

    def test_06_summary_export_and_missing_db(self):
        empty = th.summarize(self.db)
        self.assertFalse(empty["db_exists"])
        self.assertEqual(empty["total_events"], 0)
        run_collect(self.db, {"session_id": "s", "hook_event_name": "SessionStart", "source": "startup", "cwd": "x"})
        summary = th.summarize(self.db)
        self.assertEqual(summary["total_events"], 1)
        self.assertEqual(summary["events_by_type"], {"SessionStart": 1})
        out = self.tmp / "out.jsonl"
        self.assertEqual(th.export_events(self.db, out), 1)
        row = json.loads(out.read_text(encoding="utf-8").strip())
        self.assertEqual(row["event_type"], "SessionStart")
        self.assertNotIn("payload_json", row)


class HookConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-phase20-cfg-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.db = self.project / ".agenttransfer-hooks" / "events.db"

    def test_01_install_preserves_existing_hooks_and_is_idempotent(self):
        cfg = th.hooks_config_path(self.project)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "version": 1,
            "hooks": {
                "UserPromptSubmit": [
                    {
                        "hooks": [
                            {"type": "command", "command": "echo user-hook"},
                        ]
                    }
                ],
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": "echo start-hook", "timeout": 5}]}
                ],
            },
            "custom": {"keep": True},
        }
        cfg.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        first = th.install_project_hooks(self.project, self.db)
        self.assertTrue(first["changed"])
        self.assertIsNotNone(first["backup"])
        self.assertTrue(Path(first["backup"]).exists())
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved["custom"], {"keep": True})
        self.assertEqual(saved["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"], "echo user-hook")
        self.assertEqual(saved["hooks"]["SessionStart"][0]["hooks"][0]["command"], "echo start-hook")
        for event in th.HOOK_EVENTS:
            managed = [
                item for group in saved["hooks"][event] for item in group["hooks"]
                if th.MANAGED_MARKER in item["command"]
            ]
            self.assertEqual(len(managed), 1)
            self.assertEqual(managed[0]["command"], first["command"])
        content_after_first = cfg.read_text(encoding="utf-8")
        backups_after_first = sorted(p.name for p in cfg.parent.glob("hooks.json.bak-*"))
        second = th.install_project_hooks(self.project, self.db)
        self.assertFalse(second["changed"])
        self.assertIsNone(second["backup"])
        self.assertEqual(cfg.read_text(encoding="utf-8"), content_after_first)
        self.assertEqual(sorted(p.name for p in cfg.parent.glob("hooks.json.bak-*")), backups_after_first)

    def test_02_install_refuses_invalid_existing_config(self):
        cfg = th.hooks_config_path(self.project)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("{ broken json", encoding="utf-8")
        before = cfg.read_text(encoding="utf-8")
        with self.assertRaises(th.HookConfigError):
            th.install_project_hooks(self.project, self.db)
        self.assertEqual(cfg.read_text(encoding="utf-8"), before)
        self.assertEqual(list(cfg.parent.glob("hooks.json.bak-*")), [])
        proc = subprocess.run(
            [sys.executable, COLLECTOR, "install", "--project", str(self.project), "--db", str(self.db)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("安装失败", proc.stderr)
        self.assertEqual(cfg.read_text(encoding="utf-8"), before)

    def test_03_install_dry_run_does_not_write(self):
        result = th.install_project_hooks(self.project, self.db, dry_run=True)
        self.assertTrue(result["changed"])
        self.assertFalse(th.hooks_config_path(self.project).exists())

    def test_04_uninstall_removes_only_managed_entries(self):
        cfg = th.hooks_config_path(self.project)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        existing = {
            "version": 1,
            "hooks": {
                "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo keep"}]}],
            },
        }
        cfg.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
        th.install_project_hooks(self.project, self.db)
        result = th.uninstall_project_hooks(self.project)
        self.assertTrue(result["changed"])
        self.assertEqual(result["removed"], 3)
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(saved, existing)
        again = th.uninstall_project_hooks(self.project)
        self.assertFalse(again["changed"])
        self.assertEqual(again["removed"], 0)

    @unittest.skipUnless(os.name == "nt", "Windows PowerShell hook command test")
    def test_05_powershell_hook_command_handles_quotes_chinese_space_paths(self):
        project = self.tmp / "中文 项目 with space"
        project.mkdir()
        db = project / ".agenttransfer-hooks" / "events.db"
        result = th.install_project_hooks(project, db)
        command = result["command"]
        payload = {
            "session_id": "ps-test",
            "hook_event_name": "UserPromptSubmit",
            "prompt": "PowerShell 引号与中文路径测试",
            "cwd": str(project),
            "workspace_roots": [str(project)],
        }
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout, b"")
        rows = th.fetch_events(db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["payload"]["prompt"], payload["prompt"])


class Phase20LabTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="at-phase20-lab-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_01_setup_lab_creates_isolated_project_and_preserves_global_hooks(self):
        fake_home = self.tmp / "home"
        (fake_home / ".trae-cn").mkdir(parents=True)
        global_hooks = fake_home / ".trae-cn" / "hooks.json"
        global_hooks.write_text('{"version": 1, "hooks": {"Stop": []}}\n', encoding="utf-8")
        before = global_hooks.read_bytes()
        old_home = Path.home
        try:
            Path.home = staticmethod(lambda: fake_home)
            setup = lab.setup_lab(self.tmp / "lab")
        finally:
            Path.home = old_home
        self.assertTrue(setup["global_hooks_unchanged"])
        self.assertEqual(global_hooks.read_bytes(), before)
        cfg = Path(setup["hooks_config"])
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        for event in th.HOOK_EVENTS:
            self.assertIn(event, saved["hooks"])
        self.assertTrue(Path(setup["prompts_file"]).exists())
        prompts = json.loads(Path(setup["prompts_file"]).with_name("20-round-prompts.json").read_text(encoding="utf-8"))
        self.assertEqual(prompts["count"], 20)
        self.assertEqual(len(prompts["prompts"]), 20)
        self.assertTrue(any("```python" in p for p in prompts["prompts"]))
        self.assertTrue(any(len(p.encode("utf-8")) > 1000 for p in prompts["prompts"]))

    def _seed_session(self, db: Path, prompts: list[str], stops: int | None = None, session: str = "fake-session"):
        th.store_record(db, th.build_record(json.dumps({
            "session_id": session, "hook_event_name": "SessionStart",
            "source": "startup", "cwd": str(self.tmp), "workspace_roots": [str(self.tmp)],
        }, ensure_ascii=False)))
        stop_count = len(prompts) if stops is None else stops
        for index, prompt in enumerate(prompts):
            th.store_record(db, th.build_record(json.dumps({
                "session_id": session, "hook_event_name": "UserPromptSubmit",
                "prompt": prompt, "cwd": str(self.tmp), "workspace_roots": [str(self.tmp)],
            }, ensure_ascii=False)))
            if index < stop_count:
                th.store_record(db, th.build_record(json.dumps({
                    "session_id": session, "hook_event_name": "Stop",
                    "stop_hook_active": False, "loop_count": 0,
                    "last_assistant_message": f"第{index + 1}轮真实回复", "cwd": str(self.tmp),
                    "workspace_roots": [str(self.tmp)],
                }, ensure_ascii=False)))

    def test_02_verify_requires_real_20_rounds_and_explicit_ui_confirmation(self):
        db = self.tmp / "events.db"
        self._seed_session(db, lab.LAB_PROMPTS)
        result = lab.verify_session(db)
        self.assertEqual(result["prompts_matched"], 20)
        self.assertTrue(result["prompts_match_all"])
        self.assertEqual(result["stop_count"], 20)
        self.assertTrue(result["integrity_ok"])
        self.assertTrue(result["collection_complete"])
        self.assertEqual(result["ui_comparison"], "pending_user_review")
        self.assertFalse(result["phase20_pass_criteria_met"])
        confirmed = lab.verify_session(db, out_path=self.tmp / "verify.json", ui_confirmed=True)
        self.assertTrue(confirmed["phase20_pass_criteria_met"])
        self.assertTrue((self.tmp / "verify.json").exists())

    def test_03_verify_flags_missing_round_tampering_and_unpaired_stop(self):
        db = self.tmp / "events.db"
        self._seed_session(db, lab.LAB_PROMPTS[:19], stops=19)
        result = lab.verify_session(db)
        self.assertEqual(result["prompts_matched"], 19)
        self.assertFalse(result["prompts_match_all"])
        self.assertFalse(result["collection_complete"])
        self.assertFalse(result["phase20_pass_criteria_met"])
        self.assertEqual(result["prompt_matches"][19]["matched"], False)

        db2 = self.tmp / "events2.db"
        self._seed_session(db2, lab.LAB_PROMPTS[:20])
        con = sqlite3.connect(str(db2))
        con.execute("UPDATE hook_events SET payload_json = replace(payload_json, '第01轮', '第01轮被改') WHERE event_type='UserPromptSubmit' AND id=2")
        con.commit()
        con.close()
        tampered = lab.verify_session(db2)
        self.assertFalse(tampered["integrity_ok"])
        self.assertTrue(any("content_sha256_mismatch" in issue["issue"] for issue in tampered["integrity"]["field_issues"]))

        db3 = self.tmp / "events3.db"
        self._seed_session(db3, lab.LAB_PROMPTS[:20], stops=19)
        partial = lab.verify_session(db3)
        self.assertEqual(partial["stop_count"], 19)
        self.assertFalse(partial["collection_complete"])

    def test_04_verify_reports_multiple_sessions_and_picks_busy_one(self):
        db = self.tmp / "events.db"
        self._seed_session(db, lab.LAB_PROMPTS[:2], session="small")
        self._seed_session(db, lab.LAB_PROMPTS[:5], session="busy")
        result = lab.verify_session(db)
        self.assertEqual(result["session_id"], "busy")
        self.assertEqual(result["user_prompt_count"], 5)
        self.assertEqual(result["session_count_in_db"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
