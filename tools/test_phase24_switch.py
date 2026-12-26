from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent
ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import agenttransfer_host as host  # noqa: E402
import attach_dispatch  # noqa: E402
import dev_memory as dm  # noqa: E402
import host_integrations  # noqa: E402
import passport as pp  # noqa: E402
import switch_engine as sw  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=20,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stderr}")
    return result.stdout.strip()


def make_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "config", "user.email", "phase24@example.com")
    git(path, "config", "user.name", "Phase24 Tester")
    (path / "app.py").write_text("print('phase24')\n", encoding="utf-8")
    (path / "README.md").write_text("# phase24 fixture\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


def add_session(
    db: Path,
    project: Path,
    *,
    source: str,
    source_session_id: str,
    title: str,
    created_at: str,
    messages: list[tuple[str, str, str]],
) -> dict:
    bundle = {
        "source": source,
        "source_session_id": source_session_id,
        "title": title,
        "created_at": created_at,
        "updated_at": messages[-1][2] if messages else created_at,
        "capture_method": "phase24_fixture",
        "capture_status": "captured",
        "project_candidates": [str(project)],
        "messages": [
            {
                "role": role,
                "content": content,
                "timestamp": timestamp,
                "seq": index + 1,
            }
            for index, (role, content, timestamp) in enumerate(messages)
        ],
    }
    return ud.index_bundle(db, bundle)


class Phase24SwitchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="at-phase24-")
        self.root = Path(self.tmp.name)
        self._old_claude_desktop_dir = os.environ.get("CLAUDE_DESKTOP_DATA_DIR")
        os.environ["CLAUDE_DESKTOP_DATA_DIR"] = str(self.root / "no-real-claude-desktop")
        self.db = self.root / "unified.db"
        us.ensure_schema(self.db)
        self.repo = make_git_repo(self.root / "repo")
        self.runtime = self.root / "runtime"
        identities = {}
        for source, sid, title, hour, marker in (
            ("codex", "cx-p24", "Codex 来源会话", "10", "CODEX_HANDOFF_MARKER"),
            ("claude", "cl-p24", "Claude 来源会话", "11", "CLAUDE_HANDOFF_MARKER"),
            ("trae", "tr-p24", "TRAE 来源会话", "12", "TRAE_HANDOFF_MARKER"),
        ):
            add_session(
                self.db,
                self.repo,
                source=source,
                source_session_id=sid,
                title=title,
                created_at=f"2026-12-10T{hour}:00:00+08:00",
                messages=[
                    (
                        "user",
                        f"请实现预约模块，默认预约时间设置为60分钟。来源标记 {marker}。",
                        f"2026-12-10T{hour}:00:01+08:00",
                    ),
                    (
                        "assistant",
                        f"好的，已记录实现方案，将保留 {marker}。",
                        f"2026-12-10T{hour}:00:02+08:00",
                    ),
                ],
            )
        self.project_id = ud.list_projects(self.db, with_counts=True)[0]["id"]
        dm.extract_memory(self.db, project_id=self.project_id)
        self.sessions = {
            item["source"]: item
            for item in ud.list_sessions(self.db, project_id=self.project_id)
        }
        self.assertEqual(set(self.sessions), {"codex", "claude", "trae"})

    def tearDown(self):
        if self._old_claude_desktop_dir is None:
            os.environ.pop("CLAUDE_DESKTOP_DATA_DIR", None)
        else:
            os.environ["CLAUDE_DESKTOP_DATA_DIR"] = self._old_claude_desktop_dir
        self.tmp.cleanup()

    def _run(self, source: str, target: str, **kwargs):
        session = self.sessions[source]
        params = {
            "db_path": self.db,
            "project_id": self.project_id,
            "source": source,
            "target": target,
            "session_ids": [session["id"]],
            "repo": self.repo,
            "runtime": self.runtime,
        }
        params.update(kwargs)
        return sw.run_switch(**params)

    def test_dispatch_targets_and_validation(self):
        first = self._run("codex", "trae")
        passport_dir = Path(first["artifacts"]["passport_dir"])
        self.assertTrue((passport_dir / "manifest.json").is_file())

        generic = attach_dispatch.dispatch_attach(
            passport_dir, "generic", out=self.root / "dispatch-generic"
        )
        self.assertEqual(generic["target"], "generic")
        self.assertTrue(
            (self.root / "dispatch-generic" / "AGENT_CONTEXT.md").is_file()
        )

        trae = attach_dispatch.dispatch_attach(
            passport_dir,
            "trae_workspace",
            repo=self.repo,
            workspace_root=self.root / "dispatch-workspaces",
            accept_git_snapshot=True,
        )
        self.assertEqual(trae["target"], "trae_workspace")
        self.assertTrue(Path(trae["workspace"]).is_dir())
        self.assertTrue((Path(trae["workspace"]) / ".trae" / "mcp.json").is_file())
        self.assertIn(
            trae["host_integrations"]["trae_mcp"]["status"],
            ("configured", "unchanged"),
        )

        claude = attach_dispatch.dispatch_attach(
            passport_dir,
            "claude_workspace",
            repo=self.repo,
            workspace_root=self.root / "dispatch-claude",
            accept_git_snapshot=True,
        )
        self.assertEqual(claude["target"], "claude_workspace")
        self.assertTrue(Path(claude["workspace"]).is_dir())

        codex_dry = attach_dispatch.dispatch_attach(
            passport_dir,
            "codex_thread",
            repo=self.repo,
            out=self.root / "dispatch-codex",
            dry_run=True,
        )
        self.assertEqual(codex_dry["target"], "codex_thread")
        self.assertTrue(codex_dry["dry_run"])
        self.assertFalse(codex_dry["native_thread"]["created"])
        self.assertGreater(codex_dry["injection"]["item_count"], 0)

        with self.assertRaises(pp.AttachError) as ctx:
            attach_dispatch.dispatch_attach(passport_dir, "unknown", repo=self.repo)
        self.assertEqual(ctx.exception.code, "bad_target")
        self.assertEqual(
            set(ctx.exception.details["allowed"]),
            {"generic", "trae_workspace", "claude_workspace", "codex_thread"},
        )
        with self.assertRaises(pp.AttachError) as ctx:
            attach_dispatch.dispatch_attach(passport_dir, "claude_workspace")
        self.assertEqual(ctx.exception.code, "project_required")
        with self.assertRaises(pp.AttachError) as ctx:
            attach_dispatch.dispatch_attach(
                passport_dir, "codex_thread", repo=self.repo, dry_run="yes"
            )
        self.assertEqual(ctx.exception.code, "bad_request")

    def test_six_directions_context_handoff_and_levels(self):
        expected_levels = {
            "claude": "claude_workspace",
            "trae": "trae_workspace_mcp",
            "codex": "generic_materials",
        }
        marker_by_source = {
            "codex": "CODEX_HANDOFF_MARKER",
            "claude": "CLAUDE_HANDOFF_MARKER",
            "trae": "TRAE_HANDOFF_MARKER",
        }
        directions = []
        for source in sw.TOOLS:
            for target in sw.TOOLS:
                if source == target:
                    continue
                kwargs = {"execute_native": False} if target == "codex" else {}
                result = self._run(source, target, **kwargs)
                directions.append(result["direction"])
                self.assertIn(result["status"], ("success", "degraded"), result)
                self.assertEqual(result["automation_level"], expected_levels[target])
                expected_dispatch = {
                    "claude": "claude_workspace",
                    "trae": "trae_workspace",
                    "codex": "generic",
                }[target]
                self.assertEqual(result["target_dispatch"], expected_dispatch)
                passport_dir = Path(result["artifacts"]["passport_dir"])
                self.assertTrue((passport_dir / "manifest.json").is_file())
                self.assertTrue(result["passport"]["checksum_verified"])
                self.assertGreaterEqual(result["passport"]["turn_count"], 2)
                handoff_file = result["artifacts"]["handoff_file"]
                self.assertTrue(handoff_file and Path(handoff_file).is_file(), result)
                text = Path(handoff_file).read_text(encoding="utf-8")
                self.assertIn(marker_by_source[source], text)
                self.assertIn("请实现预约模块", text)
                self.assertIn("Token 估算", text)
                if target == "claude":
                    workspace = Path(result["artifacts"]["workspace"])
                    self.assertTrue((workspace / "AGENTTRANSFER_HANDOFF.md").is_file())
                    CLAUDE = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
                    self.assertIn("AGENTTRANSFER_HANDOFF.md", CLAUDE)
                    self.assertIn("agenttransfer-switch-handoff", CLAUDE)
                    self.assertEqual(result["automation_level"], "claude_workspace")
                elif target == "trae":
                    workspace = Path(result["artifacts"]["workspace"])
                    self.assertTrue((workspace / ".trae" / "mcp.json").is_file())
                    self.assertTrue((workspace / ".trae" / "rules" / "agenttransfer_handoff.md").is_file())
                    self.assertEqual(result["status"], "success")
                else:
                    self.assertTrue(result["fallback_used"])
                    self.assertFalse(result["degraded"])
                    output_dir = Path(result["artifacts"]["output_dir"])
                    self.assertTrue((output_dir / "AGENTS.md").is_file())
                    self.assertTrue((output_dir / "AGENTTRANSFER_HANDOFF.md").is_file())
        self.assertEqual(
            sorted(directions),
            sorted([
                "codex_to_claude",
                "codex_to_trae",
                "claude_to_codex",
                "claude_to_trae",
                "trae_to_codex",
                "trae_to_claude",
            ]),
        )

    def test_codex_native_success_mock_and_failure_degradation(self):
        fake_report = {
            "report_version": "agentpassport.attach.v0",
            "target": "codex_thread",
            "attach_id": "att-fake",
            "passport_id": "ap-fake",
            "repo": str(self.repo),
            "dry_run": False,
            "warnings": [],
            "native_thread": {"created": True, "thread_id": "thread-fake-1"},
            "injection": {"planned_items": 3, "injected_items": 3, "verified_by_readback": False},
        }
        with mock.patch.object(pp, "attach_codex_thread", return_value=fake_report) as patched:
            result = self._run("claude", "codex")
        self.assertEqual(patched.call_count, 1)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["automation_level"], "experimental_codex_thread")
        self.assertEqual(result["target_dispatch"], "codex_thread")
        self.assertEqual(result["attach"]["native_thread"]["thread_id"], "thread-fake-1")

        degraded = self._run(
            "trae",
            "codex",
            execute_native=True,
            codex_bin=self.root / "not-a-real-codex.exe",
        )
        self.assertEqual(degraded["status"], "degraded")
        self.assertTrue(degraded["degraded"])
        self.assertTrue(degraded["fallback_used"])
        self.assertEqual(degraded["automation_level"], "generic_materials")
        self.assertTrue(degraded["fallback_reason"])
        self.assertTrue(Path(degraded["artifacts"]["output_dir"]).is_dir())
        self.assertTrue(Path(degraded["artifacts"]["handoff_file"]).is_file())

        non_git = self.root / "not-a-repo"
        non_git.mkdir()
        degraded_claude = self._run("codex", "claude", repo=non_git)
        self.assertEqual(degraded_claude["status"], "degraded")
        self.assertEqual(degraded_claude["automation_level"], "generic_materials")
        # Empty directory has no project source code, so the three-target project handoff is refused
        # and degrades to internal generic materials.
        self.assertEqual(degraded_claude["fallback_reason"], "project_code_required")

        with mock.patch.object(
            host_integrations,
            "configure_trae_mcp",
            side_effect=host_integrations.HostIntegrationError("boom", "mcp failed"),
        ):
            mcp_failed = self._run("codex", "trae")
        self.assertEqual(mcp_failed["status"], "degraded")
        self.assertEqual(mcp_failed["automation_level"], "trae_workspace")
        self.assertTrue(mcp_failed["fallback_reason"] == "trae_mcp_config_failed")
        self.assertIn("trae_mcp_config_failed", mcp_failed["warnings"])
        self.assertTrue(Path(mcp_failed["artifacts"]["workspace"]).is_dir())

    def test_trae_hooks_once_injection_and_switch_integration(self):
        hooks_db = self.root / "hooks.db"
        workspace = self.root / "hook-ws"
        workspace.mkdir()
        other_ws = self.root / "other-ws"
        other_ws.mkdir()
        context = "AgentTransfer 一次性上下文：默认预约时间 60 分钟。"
        armed = th.arm_once_context(
            hooks_db,
            workspace=workspace,
            context_text=context,
            event="SessionStart",
            switch_id="sw-test",
        )
        self.assertEqual(armed["status"], "armed")
        self.assertEqual(len(th.list_once_context(hooks_db, include_consumed=False)), 1)

        def run_collect(payload: dict) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(TOOLS_DIR / "trae_hooks.py"), "collect", "--db", str(hooks_db)],
                input=json.dumps(payload, ensure_ascii=False),
                capture_output=True,
                text=True,
                timeout=20,
                encoding="utf-8",
                errors="replace",
            )

        base_payload = {
            "hook_event_name": "SessionStart",
            "session_id": "trae-new-session",
            "cwd": str(other_ws),
            "workspace_roots": [str(other_ws)],
        }
        wrong = run_collect(base_payload)
        self.assertEqual(wrong.returncode, 0)
        self.assertEqual(wrong.stdout.strip(), "")
        self.assertEqual(len(th.list_once_context(hooks_db, include_consumed=False)), 1)

        right_payload = dict(base_payload, cwd=str(workspace), workspace_roots=[str(workspace)])
        first = run_collect(right_payload)
        self.assertEqual(first.returncode, 0, first.stderr)
        injected = json.loads(first.stdout)
        self.assertEqual(
            injected,
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": context,
                }
            },
        )
        self.assertEqual(len(th.list_once_context(hooks_db, include_consumed=False)), 0)
        consumed = th.list_once_context(hooks_db, include_consumed=True)[0]
        self.assertEqual(consumed["status"], "consumed")
        self.assertEqual(consumed["consumed_session_id"], "trae-new-session")
        second = run_collect(right_payload)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(second.stdout.strip(), "")

        prompt = th.arm_once_context(
            hooks_db,
            workspace=workspace,
            context_text="提示词一次性上下文",
            event="UserPromptSubmit",
        )
        self.assertEqual(prompt["status"], "armed")
        prompt_payload = dict(right_payload, hook_event_name="UserPromptSubmit")
        prompt_out = run_collect(prompt_payload)
        parsed = json.loads(prompt_out.stdout)
        self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertEqual(parsed["hookSpecificOutput"]["additionalContext"], "提示词一次性上下文")

        # switch engine arms hooks and installs project hooks config in the isolated worktree
        result = self._run("codex", "trae", arm_trae_hooks=True, trae_hooks_db=hooks_db)
        self.assertEqual(result["hooks_injection"]["status"], "armed", result["hooks_injection"])
        self.assertEqual(result["hooks_injection"]["event_type"], "SessionStart")
        ws = Path(result["artifacts"]["workspace"])
        self.assertTrue((ws / ".trae" / "hooks.json").is_file())
        hook_payload = {
            "hook_event_name": "SessionStart",
            "session_id": "trae-switch-session",
            "cwd": str(ws),
            "workspace_roots": [str(ws)],
        }
        hook_run = run_collect(hook_payload)
        self.assertEqual(hook_run.returncode, 0, hook_run.stderr)
        hook_json = json.loads(hook_run.stdout)
        self.assertEqual(
            hook_json["hookSpecificOutput"]["hookEventName"],
            "SessionStart",
        )
        hook_context = hook_json["hookSpecificOutput"]["additionalContext"]
        # Phase 29: hook carries only a short pointer (plan id + relative handoff path),
        # never a second full copy of the handoff body.
        self.assertIn(result["hooks_injection"]["plan_id"], hook_context)
        self.assertIn("AGENTTRANSFER_HANDOFF.md", hook_context)
        self.assertNotIn("CODEX_HANDOFF_MARKER", hook_context)
        handoff_text = (ws / "AGENTTRANSFER_HANDOFF.md").read_text(encoding="utf-8")
        self.assertIn("CODEX_HANDOFF_MARKER", handoff_text)
        rules_text = (ws / ".trae" / "rules" / "agenttransfer_handoff.md").read_text(encoding="utf-8")
        self.assertIn(result["hooks_injection"]["plan_id"], rules_text)
        self.assertNotIn("CODEX_HANDOFF_MARKER", rules_text)
        again = run_collect(hook_payload)
        self.assertEqual(again.stdout.strip(), "")

    def test_validation_errors(self):
        sid = self.sessions["codex"]["id"]
        cases = [
            ({"source": "bad", "target": "claude", "session_ids": [sid]}, "bad_source"),
            ({"source": "codex", "target": "bad", "session_ids": [sid]}, "bad_target"),
            ({"source": "codex", "target": "codex", "session_ids": [sid]}, "same_tool"),
            ({"source": "codex", "target": "claude", "session_ids": []}, "session_required"),
            ({"source": "codex", "target": "claude", "session_ids": ["missing"]}, "session_not_found"),
            (
                {"source": "codex", "target": "claude", "session_ids": [self.sessions["claude"]["id"]]},
                "source_mismatch",
            ),
            (
                {"source": "codex", "target": "claude", "session_ids": [sid], "context_mode": "huge"},
                "bad_context_mode",
            ),
            (
                {"source": "codex", "target": "claude", "session_ids": [sid], "max_tokens": -1},
                "bad_request",
            ),
            (
                {"source": "codex", "target": "claude", "session_ids": [sid], "execute_native": "yes"},
                "bad_request",
            ),
        ]
        for overrides, code in cases:
            params = {
                "project_id": self.project_id,
                "source": "codex",
                "target": "claude",
                "session_ids": [sid],
            }
            params.update(overrides)
            with self.subTest(code=code, overrides=overrides):
                with self.assertRaises(sw.SwitchError) as ctx:
                    sw.preview_switch(self.db, repo=self.repo, **params)
                self.assertEqual(ctx.exception.code, code)

    def test_switch_api_routes_and_console_ui_markers(self):
        runtime = self.root / "api-runtime"
        httpd, api, _state = host.create_server(
            0, runtime, None, data_db=self.db, source_paths={}
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{api.port}"

        def post_json(action: str, body: dict) -> dict:
            request = urllib.request.Request(
                base + "/api/" + action,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-AT-Token": api.token},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with urllib.request.urlopen(base + "/", timeout=5) as response:
                page = response.read().decode("utf-8")
            with urllib.request.urlopen(base + "/console.js", timeout=5) as response:
                script = response.read().decode("utf-8")
            with urllib.request.urlopen(base + "/console.css", timeout=5) as response:
                css = response.read().decode("utf-8")
            for marker in (
                'id="page-migration"',
                'id="switch-project"',
                'id="switch-source"',
                'id="switch-target"',
                'id="switch-sessions"',
                'id="switch-context-mode"',
                'id="switch-max-tokens"',
                'id="switch-execute-native"',
                'id="switch-arm-hooks"',
                'id="switch-repo-note"',
                'id="switch-direction-note"',
                'id="btn-switch-preview"',
                'id="btn-switch-run"',
                'id="switch-preview"',
                'id="switch-result"',
                'id="switch-result-pill"',
            ):
                self.assertIn(marker, page)
            for marker in (
                "unified/switch-options",
                "unified/switch-preview",
                "unified/switch-run",
                "renderSwitchSessions",
                "renderSwitchResult",
                "fallback_reason",
                "automation_label",
            ):
                self.assertIn(marker, script)
            self.assertIn(".switch-form-grid", css)
            self.assertIn(".switch-session-option", css)

            options = post_json("unified/switch-options", {"project_id": self.project_id})
            self.assertTrue(options["ok"], options)
            data = options["data"]
            self.assertEqual(len(data["directions"]), 6)
            self.assertEqual({t["id"] for t in data["targets"]}, {"codex", "claude", "trae"})
            self.assertEqual(len(data["sessions_by_source"]["codex"]), 1)

            sid = self.sessions["codex"]["id"]
            preview = post_json(
                "unified/switch-preview",
                {
                    "project_id": self.project_id,
                    "source": "codex",
                    "target": "trae",
                    "session_ids": [sid],
                    "repo": str(self.repo),
                    "context_mode": "standard",
                },
            )
            self.assertTrue(preview["ok"], preview)
            self.assertEqual(preview["data"]["direction"], "codex_to_trae")
            self.assertEqual(preview["data"]["plan"]["primary_automation_level"], "trae_workspace_mcp")
            self.assertTrue(preview["data"]["repo"]["is_git"])
            self.assertGreater(preview["data"]["totals"]["messages"], 0)
            self.assertGreaterEqual(preview["data"]["memory"]["counts"]["requirements"], 1)

            bad = post_json(
                "unified/switch-preview",
                {
                    "project_id": self.project_id,
                    "source": "codex",
                    "target": "codex",
                    "session_ids": [sid],
                },
            )
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["error"]["code"], "same_tool")

            run_body = {
                "project_id": self.project_id,
                "source": "codex",
                "target": "trae",
                "session_ids": [sid],
                "repo": str(self.repo),
                "runtime": str(runtime),
                "context_mode": "standard",
                "execute_native": False,
                "arm_trae_hooks": True,
            }
            # Console service uses its own runtime; repo is still honoured.
            run_body.pop("runtime")
            run = post_json("unified/switch-run", run_body)
            self.assertTrue(run["ok"], run)
            result = run["data"]
            self.assertEqual(result["source"], "codex")
            self.assertEqual(result["target"], "trae")
            self.assertEqual(result["automation_level"], "trae_workspace_mcp")
            self.assertEqual(result["hooks_injection"]["status"], "armed")
            self.assertIsNotNone(result["transfer_id"])
            passport_dir = result["artifacts"]["passport_dir"]

            transfers = post_json("unified/transfers", {"limit": 20})
            self.assertTrue(transfers["ok"], transfers)
            switch_rows = [
                item for item in transfers["data"]["items"] if item["kind"] == "switch_tool"
            ]
            self.assertTrue(switch_rows)
            self.assertEqual(switch_rows[0]["kind_label"], "跨工具一键切换")
            self.assertEqual(switch_rows[0]["source"], "codex")
            self.assertEqual(switch_rows[0]["target"], "trae")

            # host passport/attach target dispatch is split per concrete target
            claude_attach = post_json(
                "passport/attach",
                {
                    "passport": passport_dir,
                    "target": "claude_workspace",
                    "repo": str(self.repo),
                    "workspace_root": str(runtime / "host-claude"),
                },
            )
            self.assertTrue(claude_attach["ok"], claude_attach)
            self.assertEqual(claude_attach["data"]["target"], "claude_workspace")
            self.assertNotIn("trae_mcp", claude_attach["data"].get("host_integrations") or {})
            codex_attach = post_json(
                "passport/attach",
                {
                    "passport": passport_dir,
                    "target": "codex_thread",
                    "repo": str(self.repo),
                    "out": str(runtime / "host-codex"),
                    "dry_run": True,
                },
            )
            self.assertTrue(codex_attach["ok"], codex_attach)
            self.assertEqual(codex_attach["data"]["target"], "codex_thread")
            self.assertTrue(codex_attach["data"]["dry_run"])
            bad_target = post_json(
                "passport/attach",
                {"passport": passport_dir, "target": "nope", "repo": str(self.repo)},
            )
            self.assertFalse(bad_target["ok"])
            self.assertEqual(bad_target["error"]["code"], "bad_target")
            bad_bool = post_json(
                "passport/attach",
                {
                    "passport": passport_dir,
                    "target": "codex_thread",
                    "repo": str(self.repo),
                    "dry_run": "yes",
                },
            )
            self.assertFalse(bad_bool["ok"])
            self.assertEqual(bad_bool["error"]["code"], "bad_request")
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
