"""S4-1: show the exact verification commands before running them.

Run: python tools/test_s4_1_guard_commands.py -v
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import guard as guard_mod  # noqa: E402

GUARD_DOC = {
    "guard_version": "agentpassport.guard.v1",
    "handoff_id": "handoff-demo",
    "baseline_commit": "0" * 40,
    "checks": [
        {
            "check_id": "C-001",
            "kind": "protected_path",
            "target": "tests/test_booking_limits.py",
        },
        {
            "check_id": "C-002",
            "kind": "command",
            "command_id": "V-001",
            "cwd": ".",
            "command": "powershell -NoProfile -Command calc",
            "expected": "退出码 0",
        },
        {
            "check_id": "C-003",
            "kind": "command",
            "command_id": "V-002",
            "cwd": "app",
            "command": "python -m unittest discover -s tests",
            "expected": "所有测试通过",
            "expected_exit_code": 0,
        },
    ],
}


class GuardCommandExtractionTests(unittest.TestCase):
    def test_guard_report_commands_to_run_exact(self) -> None:
        rows = guard_mod._commands_to_run(GUARD_DOC)
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            rows[0],
            {
                "command_id": "V-001",
                "cwd": ".",
                "command": "powershell -NoProfile -Command calc",
                "expected": "退出码 0",
            },
        )
        self.assertEqual(rows[1]["cwd"], "app")
        self.assertEqual(rows[1]["command"], "python -m unittest discover -s tests")

    def test_host_summary_uses_same_verbatim_list(self) -> None:
        self.assertEqual(
            host.guard_commands_to_run(GUARD_DOC),
            guard_mod._commands_to_run(GUARD_DOC),
        )

    def test_empty_guard_has_no_commands(self) -> None:
        self.assertEqual(guard_mod._commands_to_run({"checks": []}), [])
        self.assertEqual(host.guard_commands_to_run({"checks": []}), [])

    def test_non_command_checks_are_ignored(self) -> None:
        rows = guard_mod._commands_to_run(
            {"checks": [{"kind": "protected_path", "target": "x"}]}
        )
        self.assertEqual(rows, [])


class GuardReportTests(unittest.TestCase):
    def test_run_report_persists_commands_to_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="at-s4-1-guard-") as temp:
            base = Path(temp)
            captured: dict = {}
            args = SimpleNamespace(
                report=str(base / "report.json"),
                static_only=True,
                guard=str(base / "guard.json"),
                repo=str(base),
                mode="staged",
                timeout=1,
                allow_detached_guard=False,
            )
            with mock.patch.multiple(
                guard_mod,
                _load_guard_doc=lambda path: GUARD_DOC,
                _verify_handoff_binding=lambda *a, **k: None,
                _resolve_repo=lambda path: base,
                commit_exists=lambda repo, commit: True,
                _assert_guard_ready=lambda guard: None,
                _changed_paths=lambda repo, mode: [],
                _run_scope=lambda guard, changed, mode: {"result": "pass"},
                _run_check=lambda *a, **k: {"result": "pass"},
                _write_report=lambda path, report: captured.update(report),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = guard_mod.cmd_run(args)
            self.assertEqual(code, 0)
            self.assertEqual(captured["commands_to_run"], guard_mod._commands_to_run(GUARD_DOC))


class HostSummaryTests(unittest.TestCase):
    def test_summary_returns_full_commands_to_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="at-s4-1-host-") as temp:
            guard_path = Path(temp) / "guard.json"
            guard_path.write_text(
                json.dumps(GUARD_DOC, ensure_ascii=False), encoding="utf-8"
            )
            api = host.Api.__new__(host.Api)
            api._guard_context = lambda report: {"guard_path": guard_path}
            api._guard_latest = lambda report, block: {}
            summary = api._guard_summary(
                {"guard": {"compiled": True, "initial": {}}}
            )
            self.assertEqual(summary["command_check_count"], 2)
            self.assertEqual(
                summary["commands_to_run"], guard_mod._commands_to_run(GUARD_DOC)
            )

    def test_safe_summary_fallback_has_empty_list(self) -> None:
        api = host.Api.__new__(host.Api)
        api._guard_summary = mock.Mock(side_effect=RuntimeError("boom"))
        summary = api._guard_summary_safe({"guard": {"compiled": True}})
        self.assertEqual(summary["commands_to_run"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
