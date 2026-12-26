"""Tests for workspace-scoped host integration config writers."""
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

import host_integrations as hi  # noqa: E402
import test_phase12_codex_native as fixture  # noqa: E402


class TraeMcpConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "workspace"
        self.passport = Path(self.tmp.name) / "passport"
        self.workspace.mkdir()
        self.passport.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _configure(self, **kwargs):
        return hi.configure_trae_mcp(
            self.workspace,
            self.passport,
            command="C:/AgentTransfer/AgentTransfer.exe",
            args=["--mcp", "--passport", str(self.passport)],
            **kwargs,
        )

    def _mcp(self):
        return json.loads((self.workspace / ".trae" / "mcp.json").read_text(encoding="utf-8"))

    def test_merges_existing_servers_and_writes_sidecar(self):
        config = self.workspace / ".trae" / "mcp.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps({"mcpServers": {"other": {"command": "other.exe"}}}),
            encoding="utf-8",
        )
        result = self._configure()
        servers = self._mcp()["mcpServers"]
        self.assertEqual(result["status"], "configured")
        self.assertIn("other", servers)
        self.assertEqual(servers["agenttransfer-passport"]["command"], "C:/AgentTransfer/AgentTransfer.exe")
        self.assertTrue((self.workspace / ".trae" / "agenttransfer-mcp.json").is_file())
        self.assertTrue(Path(result["backup"]).is_file())

    def test_idempotent_and_update(self):
        first = self._configure()
        second = self._configure()
        self.assertEqual(first["status"], "configured")
        self.assertEqual(second["status"], "unchanged")
        other_passport = Path(self.tmp.name) / "passport-2"
        other_passport.mkdir()
        third = hi.configure_trae_mcp(
            self.workspace,
            other_passport,
            command="C:/AgentTransfer/AgentTransfer.exe",
            args=["--mcp", "--passport", str(other_passport)],
        )
        self.assertEqual(third["status"], "configured")
        self.assertEqual(
            self._mcp()["mcpServers"]["agenttransfer-passport"]["args"][-1],
            str(other_passport.resolve()),
        )

    def test_foreign_entry_is_not_overwritten(self):
        config = self.workspace / ".trae" / "mcp.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps({"mcpServers": {"agenttransfer-passport": {"command": "foreign"}}}),
            encoding="utf-8",
        )
        with self.assertRaises(hi.HostIntegrationError) as raised:
            self._configure()
        self.assertEqual(raised.exception.code, "mcp_entry_exists")
        self.assertEqual(
            json.loads(config.read_text(encoding="utf-8"))["mcpServers"]["agenttransfer-passport"]["command"],
            "foreign",
        )

    def test_invalid_json_is_not_overwritten(self):
        config = self.workspace / ".trae" / "mcp.json"
        config.parent.mkdir()
        config.write_text("{not-json", encoding="utf-8")
        with self.assertRaises(hi.HostIntegrationError) as raised:
            self._configure()
        self.assertEqual(raised.exception.code, "mcp_config_invalid")
        self.assertEqual(config.read_text(encoding="utf-8"), "{not-json")

    def test_remove_preserves_other_servers(self):
        config = self.workspace / ".trae" / "mcp.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps({"mcpServers": {"other": {"command": "other.exe"}}}),
            encoding="utf-8",
        )
        self._configure()
        result = hi.remove_trae_mcp(self.workspace)
        servers = self._mcp()["mcpServers"]
        self.assertEqual(result["status"], "removed")
        self.assertNotIn("agenttransfer-passport", servers)
        self.assertIn("other", servers)
        self.assertFalse((self.workspace / ".trae" / "agenttransfer-mcp.json").exists())

    def test_remove_without_sidecar_is_noop(self):
        result = hi.remove_trae_mcp(self.workspace)
        self.assertEqual(result["status"], "not_configured")
        self.assertFalse((self.workspace / ".trae" / "mcp.json").exists())


class TraeMcpSelfHealTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "workspace"
        self.workspace.mkdir()
        self.passport = fixture._write_passport(Path(self.tmp.name) / "passport")

    def tearDown(self):
        self.tmp.cleanup()

    def _configure_current(self, **kwargs) -> dict:
        return hi.configure_trae_mcp(
            self.workspace,
            self.passport,
            passport_id="ap-test-0001",
            **kwargs,
        )

    def _entry(self) -> dict:
        document = json.loads(
            (self.workspace / ".trae" / "mcp.json").read_text(encoding="utf-8")
        )
        return document["mcpServers"][hi.TRAE_SERVER_NAME]

    def test_configure_embeds_passport_id_and_checks_entry(self):
        result = self._configure_current(run_check=True)
        entry = self._entry()
        self.assertEqual(result["passport_id"], "ap-test-0001")
        self.assertIn("--passport-id", entry["args"])
        self.assertEqual(entry["args"][entry["args"].index("--passport-id") + 1], "ap-test-0001")
        self.assertEqual(result["check"]["status"], "ok")
        self.assertTrue(result["check"]["result"]["ok"])
        sidecar = json.loads(
            (self.workspace / ".trae" / "agenttransfer-mcp.json").read_text(encoding="utf-8")
        )
        self.assertEqual(sidecar["passport_id"], "ap-test-0001")

    def test_configure_defaults_to_structure_only(self):
        result = self._configure_current()
        self.assertEqual(result["check"], {"status": "not_run", "reason": "structure_only"})

    def test_inspect_reports_ok(self):
        self._configure_current()
        result = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["stale"], [])
        self.assertTrue(result["passport_exists"])
        self.assertTrue(result["owned"])
        self.assertEqual(result["check"]["status"], "ok")

    def test_repair_after_passport_move(self):
        self._configure_current()
        moved = Path(self.tmp.name) / "moved-passport"
        self.passport.rename(moved)

        before = hi.inspect_trae_mcp(self.workspace)
        self.assertEqual(before["status"], "stale")
        self.assertIn("passport_missing", before["stale"])

        repaired = hi.repair_trae_mcp(self.workspace, moved)
        self.assertEqual(repaired["status"], "configured")
        self.assertEqual(repaired["after"]["status"], "ok")
        self.assertEqual(repaired["after"]["passport"], str(moved.resolve()))
        entry = self._entry()
        self.assertIn(str(moved.resolve()), entry["args"])
        self.assertIn("--passport-id", entry["args"])
        self.assertTrue(Path(repaired["configure"]["backup"]).is_file())

    def test_repair_without_passport_fails_closed(self):
        self._configure_current()
        shutil.rmtree(self.passport)
        with self.assertRaises(hi.HostIntegrationError) as raised:
            hi.repair_trae_mcp(self.workspace)
        self.assertEqual(raised.exception.code, "passport_missing")

    def test_inspect_treats_foreign_entry_as_unmanaged(self):
        config = self.workspace / ".trae" / "mcp.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps({"mcpServers": {hi.TRAE_SERVER_NAME: {"command": "foreign"}}}),
            encoding="utf-8",
        )
        result = hi.inspect_trae_mcp(self.workspace)
        self.assertEqual(result["status"], "unmanaged_entry")
        with self.assertRaises(hi.HostIntegrationError) as raised:
            hi.repair_trae_mcp(self.workspace, self.passport)
        self.assertEqual(raised.exception.code, "mcp_entry_exists")
        self.assertEqual(
            json.loads(config.read_text(encoding="utf-8"))["mcpServers"][hi.TRAE_SERVER_NAME]["command"],
            "foreign",
        )

    def test_inspect_flags_missing_command(self):
        hi.configure_trae_mcp(
            self.workspace,
            self.passport,
            command="C:/missing/AgentTransfer.exe",
            args=["--mcp", "--passport", str(self.passport), "--passport-id", "ap-test-0001"],
            passport_id="ap-test-0001",
        )
        result = hi.inspect_trae_mcp(self.workspace, run_check=True)
        self.assertEqual(result["status"], "stale")
        self.assertIn("command_missing", result["stale"])
        self.assertEqual(result["check"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
