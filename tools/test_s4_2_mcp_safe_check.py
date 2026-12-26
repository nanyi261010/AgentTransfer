"""S4-2: MCP inspect/repair is structure-only unless the own entry opts in.

Run: python tools/test_s4_2_mcp_safe_check.py -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import host_integrations as hi  # noqa: E402


class McpSafeCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="at-s4-2-")
        self.base = Path(self.tmp.name)
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.passport = self.base / "passport"
        self.passport.mkdir()
        self.marker = self.base / "ran.marker"
        self.script = self.base / "server.py"
        self.script.write_text(
            "import json, pathlib\n"
            f"pathlib.Path({str(self.marker)!r}).write_text('ran', encoding='utf-8')\n"
            "print(json.dumps({'ok': True, 'skipped': 0}))\n",
            encoding="utf-8",
        )
        self.entry = {"command": sys.executable, "args": [str(self.script)]}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_config(self, entry: dict | None = None) -> None:
        trae = self.workspace / ".trae"
        trae.mkdir(exist_ok=True)
        (trae / "mcp.json").write_text(
            json.dumps({"mcpServers": {hi.TRAE_SERVER_NAME: entry or self.entry}}),
            encoding="utf-8",
        )

    def _write_sidecar(self, entry: dict | None = None) -> None:
        trae = self.workspace / ".trae"
        trae.mkdir(exist_ok=True)
        expected = entry or self.entry
        (trae / "agenttransfer-mcp.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "servers": [hi.TRAE_SERVER_NAME],
                    "passport": str(self.passport),
                    "passport_id": None,
                    "command": expected["command"],
                    "args": expected["args"],
                }
            ),
            encoding="utf-8",
        )

    def test_unmanaged_entry_is_never_executed(self) -> None:
        self._write_config()
        result = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(result["status"], "unmanaged_entry")
        self.assertFalse(result["owned"])
        self.assertFalse(result["check_ran"])
        self.assertEqual(result["check"], {"status": "not_run", "reason": "unmanaged_entry"})
        self.assertFalse(self.marker.exists())

    def test_owned_entry_runs_only_with_explicit_opt_in(self) -> None:
        self._write_config()
        self._write_sidecar()
        default = hi.inspect_trae_mcp(self.workspace)
        self.assertEqual(default["status"], "ok")
        self.assertTrue(default["owned"])
        self.assertEqual(default["check"], {"status": "not_run", "reason": "structure_only"})
        self.assertFalse(self.marker.exists())

        checked = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(checked["status"], "ok")
        self.assertTrue(checked["check_ran"])
        self.assertEqual(checked["check"]["status"], "ok")
        self.assertTrue(self.marker.exists())

    def test_tampered_owned_entry_is_not_executed(self) -> None:
        self._write_config({"command": sys.executable, "args": [str(self.script), "extra"]})
        self._write_sidecar()
        result = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(result["status"], "stale")
        self.assertIn("entry_mismatch", result["stale"])
        self.assertFalse(result["owned"])
        self.assertEqual(result["check"], {"status": "not_run", "reason": "entry_mismatch"})
        self.assertFalse(self.marker.exists())

    def test_structurally_invalid_entry_fails_closed(self) -> None:
        self._write_config({"command": 123, "args": "not-a-list"})
        result = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(result["status"], "invalid_entry")
        self.assertEqual(result["check"], {"status": "not_run", "reason": "invalid_entry"})
        self.assertFalse(self.marker.exists())

    def test_configure_defaults_to_no_execution(self) -> None:
        result = hi.configure_trae_mcp(
            self.workspace,
            self.passport,
            command=sys.executable,
            args=[str(self.script)],
        )
        self.assertEqual(result["check"], {"status": "not_run", "reason": "structure_only"})
        self.assertFalse(self.marker.exists())

    def test_repair_unmanaged_entry_fails_without_execution(self) -> None:
        self._write_config()
        with self.assertRaises(hi.HostIntegrationError) as raised:
            hi.repair_trae_mcp(self.workspace, self.passport)
        self.assertEqual(raised.exception.code, "mcp_entry_exists")
        self.assertFalse(self.marker.exists())


class HostMcpWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = host.Api.__new__(host.Api)
        self.workspace = Path(tempfile.mkdtemp(prefix="at-s4-2-ws-"))
        self.api._mcp_workspace = lambda body, action: self.workspace

    def test_inspect_passes_run_check(self) -> None:
        with mock.patch.object(
            hi, "inspect_trae_mcp", return_value={"status": "ok"}
        ) as inspect:
            result = self.api.passport_mcp_inspect({"run_check": True})
        self.assertEqual(result, {"status": "ok"})
        inspect.assert_called_once_with(self.workspace, run_check=True)

    def test_inspect_rejects_non_bool_run_check(self) -> None:
        with self.assertRaises(host.HostError) as raised:
            self.api.passport_mcp_inspect({"run_check": "yes"})
        self.assertEqual(raised.exception.code, "bad_request")


if __name__ == "__main__":
    unittest.main(verbosity=2)
