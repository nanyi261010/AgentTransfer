"""Phase-9 S3 tests: legacy session topology and read-only Codex/TRAE probing.

Legacy tests use the real sample handoff. Codex/TRAE adapters are tested with
synthetic SQLite/file fixtures modeled on the read-only field probe; no message
content from a real source is used here.
"""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

LEGACY_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
THREAD_ID = "019b0000-0000-7000-8000-000000000001"
LONG_OUTPUT = "line of command output\n" * 200


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def run_cli(argv: list[str]) -> tuple[int, str]:
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = passport_cli.main(argv)
    return code, buffer.getvalue()


def selected_sessions(handoff: dict) -> list[tuple[dict, dict]]:
    result = []
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            if session["selection"].get("selected"):
                result.append((source, session))
    return result


def create_codex_fixture(base: Path, *, with_item_json: bool = True) -> Path:
    home = base / "codex"
    home.mkdir(parents=True)
    repo = base / "repo"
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
            THREAD_ID,
            str(home / "sessions" / "rollout.jsonl"),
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
    if with_item_json:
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
                    "aggregatedOutput": LONG_OUTPUT,
                },
            ),
            (
                "item-4",
                4,
                "mcpToolCall",
                {
                    "id": "item-4",
                    "server": "docs",
                    "tool": "search",
                    "status": "failed",
                    "arguments": {"query": "booking"},
                    "result": {"content": [{"type": "text", "text": "no match"}]},
                },
            ),
            (
                "item-5",
                5,
                "fileChange",
                {
                    "id": "item-5",
                    "status": "completed",
                    "changes": [{"path": "app.py", "kind": "update"}],
                },
            ),
            ("item-6", 6, "reasoning", {"id": "item-6", "summary": ["think"]}),
            ("item-7", 7, "functionCallOutput", {"id": "item-7", "output": "orphan"}),
            ("item-8", 8, "mystery", {"id": "item-8"}),
        ]
        for item_id, ordinal, item_type, payload in items:
            history.execute(
                "insert into thread_items values (?,?,?,?,?,?,?)",
                (
                    THREAD_ID,
                    item_id,
                    ordinal,
                    1764600001000 + ordinal * 1000,
                    item_type,
                    json.dumps(payload, ensure_ascii=False),
                    f"turn-{ordinal}",
                ),
            )
    else:
        history.execute(
            """
            create table thread_items (
                thread_id text, item_id text, rollout_ordinal integer,
                created_at_ms integer, item_type text
            )
            """
        )
    history.commit()
    history.close()
    return home


class LegacyTopologyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.out = self.base / "legacy.passport"
        self.handoff = load(LEGACY_HANDOFF)
        self.report = passport_cli.detach_legacy(LEGACY_HANDOFF, self.out)
        self.turns = pc.read_jsonl(self.out / pc.TURNS_PATH)

    def tearDown(self):
        self.temp.cleanup()

    def test_turn_count_matches_selected_messages(self):
        expected = sum(len(session["messages"]) for _, session in selected_sessions(self.handoff))
        self.assertEqual(len(self.turns), expected)
        self.assertEqual(self.report["message_count"], expected)
        self.assertEqual(self.report["tool_call_count"], 0)
        self.assertEqual(self.report["sessions_included"], len(selected_sessions(self.handoff)))
        self.assertEqual(
            self.report["sessions_excluded"],
            sum(1 for source in self.handoff["source_and_scope"]["sources"] for s in source["sessions"] if not s["selection"].get("selected")),
        )

    def test_turns_are_text_only_partial(self):
        for turn in self.turns:
            self.assertEqual(turn["tool_calls"], [])
            self.assertEqual(turn["fidelity"], "partial")
            self.assertTrue(turn["content"])
            self.assertTrue(turn["session_id"])
            self.assertTrue(turn["source_id"])
        self.assertEqual(self.report["fidelity"]["tool_calls"], "missing")

    def test_turn_provenance_matches_selected_messages(self):
        expected = []
        for source, session in selected_sessions(self.handoff):
            for message in sorted(session["messages"], key=lambda m: m["ordinal"]):
                expected.append((source["source_id"], session["session_id"], message["role"], message["text"]))
        actual = [(t["source_id"], t["session_id"], t["role"], t["content"]) for t in self.turns]
        self.assertEqual(actual, expected)
        excluded_ids = {
            session["session_id"]
            for source in self.handoff["source_and_scope"]["sources"]
            for session in source["sessions"]
            if not session["selection"].get("selected")
        }
        self.assertTrue(excluded_ids.isdisjoint({t["session_id"] for t in self.turns}))

    def test_turns_checksum_is_current(self):
        manifest = pc.read_json(self.out / "manifest.json")
        self.assertEqual(
            manifest["checksums"][pc.TURNS_PATH],
            pc.tagged_sha256(self.out / pc.TURNS_PATH),
        )

    def test_inspect_reports_message_and_tool_counts(self):
        report = passport_cli.inspect_passport(self.out)
        expected = len(self.turns)
        self.assertEqual(report["turn_count"], expected)
        self.assertEqual(report["message_count"], expected)
        self.assertEqual(report["tool_call_count"], 0)
        self.assertIn("tool_calls", "\n".join(report["missing"]))
        self.assertNotIn("会话拓扑完整", json.dumps(report, ensure_ascii=False))


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"
        self.out = self.base / "codex.passport"

    def tearDown(self):
        self.temp.cleanup()

    def detach(self):
        return passport_cli.detach_codex(
            THREAD_ID, self.out, repo=str(self.repo), codex_home=self.home
        )

    def test_codex_detach_maps_messages_and_tool_calls(self):
        report = self.detach()
        summary = pc.validate_passport(self.out)
        turns = pc.read_jsonl(self.out / pc.TURNS_PATH)

        self.assertEqual(report["source"], "codex")
        self.assertEqual(report["identity_source"], "source")
        self.assertEqual(report["agent_id"], THREAD_ID)
        self.assertFalse(report["agent_id_generated"])
        self.assertEqual(summary["message_count"], 2)
        self.assertEqual(summary["tool_call_count"], 3)
        self.assertEqual(summary["turn_count"], 5)
        self.assertEqual(report["tool_item_count"], 3)
        self.assertEqual(report["skipped_item_count"], 3)

        agent = pc.read_json(self.out / "agent.json")
        self.assertEqual(agent["agent_id"], THREAD_ID)
        self.assertEqual(agent["display_name"], "检查预约冲突")
        self.assertEqual(agent["display_name_source"], "source_title")
        self.assertEqual(agent["role"], "primary")
        self.assertEqual(agent["identity_source"], "source")
        self.assertEqual(agent["model"], {"provider": "test-provider", "name": "test-model", "known": True})
        self.assertIsNone(agent["system_prompt_ref"])
        self.assertEqual(agent["capabilities"], [])

        manifest = pc.read_json(self.out / "manifest.json")
        self.assertEqual(manifest["source"]["kind"], "codex")
        self.assertEqual(manifest["fidelity"]["identity"], "source")
        self.assertEqual(manifest["fidelity"]["messages"], "full")
        self.assertEqual(manifest["fidelity"]["tool_calls"], "full")
        self.assertEqual(manifest["fidelity"]["runtime_git"], "missing")
        self.assertEqual(manifest["fidelity"]["model"], "known")

        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "tool", "tool", "tool"])
        self.assertEqual([t["session_id"] for t in turns], [THREAD_ID] * 5)
        self.assertEqual([t["source_id"] for t in turns], ["codex-desktop"] * 5)
        for turn in turns:
            self.assertTrue(turn["created_at"].endswith("+08:00"))

    def test_long_source_title_is_accepted(self):
        long_title = "长" * 683
        state = sqlite3.connect(self.home / "state_5.sqlite")
        state.execute(
            "update threads set title=? where id=?", (long_title, THREAD_ID)
        )
        state.commit()
        state.close()

        report = self.detach()
        agent = pc.read_json(self.out / "agent.json")
        summary = pc.validate_passport(self.out)

        self.assertEqual(report["agent_id"], THREAD_ID)
        self.assertEqual(agent["display_name"], long_title)
        self.assertEqual(agent["display_name_source"], "source_title")
        self.assertEqual(summary["message_count"], 2)

    def test_inspect_does_not_mislabel_full_tool_trace(self):
        self.detach()
        report = passport_cli.inspect_passport(self.out)
        self.assertEqual(report["layers"]["tool_trace"], "full")
        self.assertNotIn("tool_calls_missing", report["warnings"])

    def test_tool_calls_have_verified_fields(self):
        self.detach()
        turns = pc.read_jsonl(self.out / pc.TURNS_PATH)
        calls = {turn["tool_calls"][0]["call_id"]: turn["tool_calls"][0] for turn in turns if turn["tool_calls"]}

        command = calls["item-3"]
        self.assertEqual(command["name"], "commandExecution")
        self.assertEqual(command["arguments"]["command"], "python -m pytest")
        self.assertEqual(command["status"], "ok")
        self.assertEqual(command["exit_code"], 0)
        self.assertEqual(command["approval"], "unknown")
        self.assertTrue(command["result_ref"].startswith("session/tool_results/"))
        self.assertTrue(command["result_excerpt"].endswith("..."))
        result_file = self.out / command["result_ref"]
        self.assertTrue(result_file.is_file())
        self.assertEqual(result_file.read_text(encoding="utf-8"), LONG_OUTPUT)
        self.assertEqual(result_file.name, pc.sha256_bytes(LONG_OUTPUT.encode("utf-8")) + ".txt")

        mcp = calls["item-4"]
        self.assertEqual(mcp["name"], "search")
        self.assertEqual(mcp["arguments"], {"query": "booking"})
        self.assertEqual(mcp["status"], "error")
        self.assertIsNone(mcp["exit_code"])
        self.assertEqual(mcp["result_excerpt"], "no match")
        self.assertIsNone(mcp["result_ref"])

        file_change = calls["item-5"]
        self.assertEqual(file_change["name"], "fileChange")
        self.assertEqual(file_change["arguments"]["changes"][0]["path"], "app.py")
        self.assertEqual(file_change["status"], "ok")
        self.assertIsNone(file_change["result_excerpt"])

    def test_history_index_records_verified_fields_and_limitations(self):
        self.detach()
        index = pc.read_json(self.out / "memory" / "history_index.json")
        probe = index["source_probe"]
        self.assertTrue(probe["available"])
        self.assertIn("state_5.sqlite.threads.id", probe["verified_fields"])
        self.assertIn("thread_history_1.sqlite.thread_items.item_json", probe["verified_fields"])
        self.assertEqual(probe["session"]["id"], THREAD_ID)
        self.assertTrue(any("approval" in item for item in probe["limitations"]))
        self.assertTrue(probe["mapped_item_types"])
        self.assertTrue(probe["skipped_items"])
        self.assertIn("commandExecution", probe["mapped_item_types"])

    def test_inspect_shows_source_probe_and_counts(self):
        self.detach()
        report = passport_cli.inspect_passport(self.out)
        self.assertEqual(report["message_count"], 2)
        self.assertEqual(report["tool_call_count"], 3)
        self.assertIsNotNone(report["source_probe"])
        self.assertTrue(any("runtime_git" in item for item in report["missing"]))
        self.assertIn("source_probe_limitations", report["warnings"])
        self.assertFalse(report["full_agent_transfer"])

    def test_missing_databases_is_source_unavailable(self):
        empty = self.base / "empty-codex"
        empty.mkdir()
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex("missing", self.out, codex_home=empty)
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertFalse(self.out.exists())

    def test_missing_session_is_source_unavailable(self):
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex("missing-session", self.out, codex_home=self.home)
        self.assertEqual(caught.exception.code, "source_unavailable")
        self.assertFalse(self.out.exists())

    def test_missing_item_column_fails_without_guessing(self):
        home = create_codex_fixture(self.base / "no-json", with_item_json=False)
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex(THREAD_ID, self.out, codex_home=home)
        self.assertEqual(caught.exception.code, "source_unavailable")
        limitations = caught.exception.details["source_probe"]["limitations"]
        self.assertTrue(any("item_json" in item for item in limitations))
        self.assertFalse(self.out.exists())

    def test_repo_mismatch_is_rejected(self):
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_codex(
                THREAD_ID, self.out, repo=str(self.base / "other-repo"), codex_home=self.home
            )
        self.assertEqual(caught.exception.code, "repo_mismatch")
        self.assertFalse(self.out.exists())

    def test_no_overclaim_in_codex_passport(self):
        report = self.detach()
        texts = [
            json.dumps(report, ensure_ascii=False),
            (self.out / "manifest.json").read_text(encoding="utf-8"),
            (self.out / "agent.json").read_text(encoding="utf-8"),
        ]
        for text in texts:
            self.assertNotIn("会话拓扑完整", text)
            self.assertNotIn("原生 Session 已水合", text)


class TraeProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = self.base / "trae"
        (self.home / "ModularData" / "ai-agent").mkdir(parents=True)
        (self.home / "User" / "globalStorage").mkdir(parents=True)
        (self.home / "ModularData" / "ai-agent" / "database.db").write_bytes(b"not a sqlite database")
        (self.home / "User" / "globalStorage" / "state.vscdb").write_bytes(b"SQLite format 3\x00" + b"\x00" * 32)

    def tearDown(self):
        self.temp.cleanup()

    def test_trae_detach_fails_source_unavailable(self):
        out = self.base / "trae.passport"
        with self.assertRaises(passport_cli.SourceError) as caught:
            passport_cli.detach_trae("session-x", out, trae_home=self.home)
        self.assertEqual(caught.exception.code, "source_unavailable")
        probe = caught.exception.details["source_probe"]
        self.assertFalse(probe["available"])
        self.assertTrue(any("不是明文 SQLite" in item for item in probe["limitations"]))
        self.assertFalse(out.exists())

    def test_probe_trae_reports_locations_and_limitations(self):
        probe = passport_cli.probe_trae(self.home)
        self.assertFalse(probe["available"])
        self.assertTrue(probe["storage_locations"])
        self.assertTrue(probe["limitations"])
        self.assertEqual(probe["verified_fields"], [])
        self.assertFalse(probe["message_storage_readable"])
        self.assertIn("source_unavailable", probe["degradation"])
        home_format = probe["format"]["homes"][0]
        self.assertEqual(home_format["database"]["kind"], "not_plain_sqlite")
        self.assertEqual(home_format["database"]["header_hex"], b"not a sqlite dat".hex())

    def test_cli_trae_returns_source_unavailable(self):
        out = self.base / "cli-trae.passport"
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "trae",
                "--session",
                "session-x",
                "--trae-home",
                str(self.home),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertEqual(payload["error"]["code"], "source_unavailable")
        self.assertTrue(payload["error"]["details"]["source_probe"]["limitations"])
        self.assertFalse(out.exists())


class CodexCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.home = create_codex_fixture(self.base)
        self.repo = self.base / "repo"

    def tearDown(self):
        self.temp.cleanup()

    def test_cli_codex_detach_and_inspect(self):
        out = self.base / "cli-codex.passport"
        code, stdout = run_cli(
            [
                "detach",
                "--source",
                "codex",
                "--session",
                THREAD_ID,
                "--repo",
                str(self.repo),
                "--codex-home",
                str(self.home),
                "--out",
                str(out),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads(stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["tool_call_count"], 3)
        self.assertEqual(report["message_count"], 2)

        code, stdout = run_cli(["inspect", "--passport", str(out), "--json"])
        self.assertEqual(code, 0)
        inspect = json.loads(stdout)
        self.assertEqual(inspect["tool_call_count"], 3)
        self.assertEqual(inspect["message_count"], 2)
        self.assertIsNotNone(inspect["source_probe"])

    def test_codex_probe_is_read_only(self):
        (self.home / "version.json").write_text(
            json.dumps({"latest_version": "test-version", "last_checked_at": "2026-01-01T00:00:00Z"}),
            encoding="utf-8",
        )
        code, stdout = run_cli(
            ["probe", "--source", "codex", "--codex-home", str(self.home), "--json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertTrue(payload["available"])
        self.assertEqual(payload["probe"]["thread_count"], 1)
        self.assertGreaterEqual(payload["probe"]["item_count"], 5)
        self.assertTrue(payload["probe"]["verified_fields"])
        versions = payload["probe"]["source_versions"]
        self.assertEqual(versions["declared"]["latest_version"], "test-version")
        self.assertEqual(versions["thread_cli_versions"], {"test-cli-0.0.0": 1})
        self.assertEqual(versions["version_source"], "version.json+threads.cli_version")


if __name__ == "__main__":
    unittest.main(verbosity=2)
