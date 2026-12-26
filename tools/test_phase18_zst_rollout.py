"""Phase 18 R1-R3 / P1 / U1-U3: real `.jsonl.zst` detach and sidecar extraction.

A synthetic Codex home is created (SQLite + a compressed rollout). The real
external zstd is used when available; without it the integration tests skip and
only the fail-closed tests run. No real Codex home is touched.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import draft_extract as dx  # noqa: E402
import passport as pp  # noqa: E402
import passport_common as pc  # noqa: E402
import zstd_backend as zb  # noqa: E402

THREAD = "thread-phase18-zst-1"
BASE_TEXT = "BASE INSTRUCTIONS: keep the reservation guard intact."
DEV_TEXT = "DEVELOPER: never bypass the guard."
USER_TEXT = "请检查预约冲突，并修复校验。"
DECISION_TEXT = "我们决定采用方案 A，因为更简单。"
ASSISTANT_TEXT = "计划：\n- 检查预约表单的校验逻辑\n- 运行预约冲突回归测试"
LAST_TS = "2026-12-05T10:00:10+00:00"

ZSTD_CANDIDATES = (
    os.environ.get("AGENTTRANSFER_ZSTD"),
    os.environ.get("ZSTD_BIN"),
    os.environ.get("ZSTD"),
    str(ROOT / "tools" / "zstd" / "zstd.exe"),
    r"C:\Program Files\zstd\zstd.exe",
)


def find_zstd() -> Path | None:
    for value in ZSTD_CANDIDATES:
        if value and Path(value).is_file():
            return Path(value)
    found = shutil.which("zstd")
    return Path(found) if found else None


ZSTD = find_zstd()


def rollout_records() -> list[dict]:
    return [
        {
            "type": "session_meta",
            "timestamp": "2026-12-05T10:00:00+00:00",
            "payload": {
                "base_instructions": {"text": BASE_TEXT},
                "thread_settings": {
                    "collaboration_mode": {"settings": {"developer_instructions": DEV_TEXT}}
                },
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-05T10:00:01+00:00",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": USER_TEXT}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-05T10:00:02+00:00",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": ASSISTANT_TEXT}],
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-05T10:00:03+00:00",
            "payload": {
                "type": "function_call_output",
                "call_id": "item-3",
                "output": "1 passed",
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-12-05T10:00:04+00:00",
            "payload": {
                "type": "function_call_output",
                "call_id": "orphan-9",
                "output": "orphan output",
            },
        },
        {
            "type": "event_msg",
            "timestamp": LAST_TS,
            "payload": {"type": "user_message", "message": DECISION_TEXT},
        },
    ]


def raw_jsonl(records: list[dict]) -> bytes:
    return (
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n"
    ).encode("utf-8")


def compress_bytes(raw: bytes, target: Path) -> None:
    if ZSTD is None:
        raise unittest.SkipTest("没有可用的外部 zstd")
    source = target.with_suffix(".raw.jsonl")
    source.write_bytes(raw)
    subprocess.run(
        [str(ZSTD), "-q", "-f", "-o", str(target), str(source)],
        check=True,
        shell=False,
        timeout=30,
    )
    source.unlink(missing_ok=True)


def create_codex_home(base: Path, updated_offset_ms: int = 1000) -> tuple[Path, Path]:
    home = base / "codex-home"
    (home / "sessions").mkdir(parents=True)
    repo = base / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    rollout_missing = home / "sessions" / "rollout-phase18.jsonl"
    rollout_zst = Path(str(rollout_missing) + ".zst")
    compress_bytes(raw_jsonl(rollout_records()), rollout_zst)

    updated_ms = int(datetime.fromisoformat(LAST_TS).timestamp() * 1000) + updated_offset_ms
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
            THREAD,
            str(rollout_missing),
            updated_ms - 10000,
            updated_ms,
            str(repo),
            "预约冲突校验",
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
        (
            "item-1",
            1,
            "userMessage",
            {"id": "item-1", "content": [{"type": "text", "text": USER_TEXT}]},
        ),
        ("item-2", 2, "agentMessage", {"id": "item-2", "text": ASSISTANT_TEXT}),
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
            },
        ),
    ]
    for item_id, ordinal, item_type, payload in items:
        history.execute(
            "insert into thread_items values (?,?,?,?,?,?,?)",
            (
                THREAD,
                item_id,
                ordinal,
                updated_ms - 8000 + ordinal * 1000,
                item_type,
                json.dumps(payload, ensure_ascii=False),
                "turn-1",
            ),
        )
    history.commit()
    history.close()
    return home, rollout_zst


class FakeDialogs:
    def call(self, _kind: str, **_options):
        return ""

    def run(self) -> None:
        return None

    def stop(self) -> None:
        return None


class HostHarness:
    def __init__(self, runtime: Path):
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


def tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


class Phase18ZstTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-phase18-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.temp, ignore_errors=True)

    def require_zstd(self) -> None:
        if ZSTD is None:
            self.skipTest("没有可用的外部 zstd；跳过真实 .zst detach")

    def test_r1_r2_u3_zst_detach_instructions_tools_and_drafts(self) -> None:
        self.require_zstd()
        home, rollout_zst = create_codex_home(self.temp)
        out = self.temp / "passport"
        report = pp.detach_codex(
            THREAD,
            out,
            codex_home=home,
            zstd_path=ZSTD,
            extract_drafts=True,
        )

        self.assertTrue(report["ok"], report)
        self.assertEqual(report["source"], "codex")
        self.assertFalse(report["full_agent_transfer"])
        self.assertEqual(report["source_hashes"]["before"], report["source_hashes"]["after"])
        self.assertTrue(report["source_hashes"]["unchanged"])

        instructions = pc.read_json(out / "memory" / "instructions.json")
        self.assertEqual(instructions["rollout"]["source"], "rollout_jsonl_zst")
        self.assertTrue(instructions["rollout"]["compressed"])
        self.assertEqual(instructions["base"]["status"], "full")
        self.assertEqual(instructions["developer"]["occurrences"], 1)
        self.assertEqual(
            (out / "memory" / "system_prompt.md").read_text(encoding="utf-8"),
            BASE_TEXT,
        )

        turns = [
            json.loads(line)
            for line in (out / "session" / "turns.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        call = next(
            call
            for turn in turns
            for call in turn["tool_calls"]
            if call.get("call_id") == "item-3"
        )
        self.assertIn("1 passed", call["result_excerpt"])
        rollout_probe = report["source_probe"]["rollout"]
        self.assertEqual(rollout_probe["authority"]["reason"], "authoritative")
        self.assertEqual(report["source_probe"]["unmatched_function_call_outputs"], 1)

        drafts = pc.read_json(out / "session" / "extraction" / "drafts.json")
        self.assertEqual(drafts["status"], "draft")
        self.assertFalse(drafts["canonical"])
        self.assertEqual(drafts["rules_version"], "draft-rules.v1")
        self.assertGreaterEqual(drafts["summary"]["task_candidates"], 1)
        self.assertGreaterEqual(drafts["summary"]["decision_candidates"], 1)
        for item in drafts["items"]:
            self.assertTrue(item["evidence"])
            self.assertGreaterEqual(item["evidence"][0]["line"], 1)
            self.assertLessEqual(len(item["evidence"][0]["quote"]), 300)
        self.assertEqual(report["drafts"]["status"], "draft")

        task_doc = pc.read_json(out / "memory" / "task.json")
        decisions_doc = pc.read_json(out / "memory" / "decisions.json")
        self.assertNotIn(USER_TEXT, json.dumps(task_doc, ensure_ascii=False))
        self.assertNotIn(DECISION_TEXT, json.dumps(decisions_doc, ensure_ascii=False))
        self.assertEqual(task_doc["status"], "unavailable")

        summary = pc.validate_passport(out)
        self.assertGreaterEqual(summary["checksums_verified"], 1)

    def test_r3_rollout_behind_sqlite_is_not_authoritative(self) -> None:
        self.require_zstd()
        home, rollout_zst = create_codex_home(self.temp, updated_offset_ms=600000)
        probe = pp.probe_codex_rollout(
            str(rollout_zst), codex_home=home, zstd_path=ZSTD, session_id=THREAD
        )
        self.assertEqual(probe["status"], "available")
        self.assertFalse(probe["authority"]["authoritative"])
        self.assertEqual(probe["authority"]["reason"], "rollout_behind_sqlite")

        out = self.temp / "passport-behind"
        report = pp.detach_codex(
            THREAD, out, codex_home=home, zstd_path=ZSTD, extract_drafts=True
        )
        self.assertIn(
            "rollout_not_authoritative:rollout_behind_sqlite",
            report["source_probe"]["limitations"],
        )

    def test_p1_sidecar_extraction_never_touches_passport(self) -> None:
        self.require_zstd()
        home, rollout_zst = create_codex_home(self.temp)
        passport = self.temp / "passport-sidecar"
        pp.detach_codex(
            THREAD, passport, codex_home=home, zstd_path=ZSTD, extract_drafts=False
        )
        before = tree_hash(passport)
        sidecar = self.temp / "sidecar"
        result = pp.extract_drafts_for_passport(
            passport, zstd_path=ZSTD, out=sidecar
        )
        self.assertTrue(result["passport_unchanged"], result)
        self.assertEqual(tree_hash(passport), before)
        self.assertEqual(result["passport_hash_before"], result["passport_hash_after"])
        self.assertEqual(result["passport_hash_before"], pc.tree_sha256(passport))
        report = pc.read_json(sidecar / dx.REPORT_JSON)
        self.assertTrue(report["passport_unchanged"])
        self.assertTrue(report["canonical_memory_unchanged"])
        self.assertEqual(report["passport_hash_before"], report["passport_hash_after"])
        self.assertTrue((sidecar / dx.DRAFTS_JSON).is_file())
        self.assertFalse((sidecar / "memory" / "task.json").exists())
        document = pc.read_json(sidecar / dx.DRAFTS_JSON)
        self.assertEqual(document["source"]["passport"], str(passport.resolve()))

    def test_u2_host_env_and_detach_returns_drafts(self) -> None:
        self.require_zstd()
        home, _rollout_zst = create_codex_home(self.temp)
        harness = HostHarness(self.temp / "runtime")
        try:
            env = harness.call(
                "passport/detach-env",
                {
                    "source": "codex",
                    "codex_home": str(home),
                    "zstd": str(ZSTD),
                },
            )
            self.assertTrue(env["ok"], env)
            zstd = env["data"]["zstd"]
            self.assertTrue(zstd["available"])
            self.assertEqual(zstd["sample"]["status"], "available")

            out = self.temp / "passport-host"
            response = harness.call(
                "passport/detach-start",
                {
                    "source": "codex",
                    "session_id": THREAD,
                    "codex_home": str(home),
                    "zstd": str(ZSTD),
                    "extract_drafts": True,
                    "out": str(out),
                },
            )
            self.assertTrue(response["ok"], response)
            result = response["data"]["result"]
            self.assertEqual(result["drafts"]["status"], "draft")
            self.assertTrue(result["drafts_document"]["items"])
            self.assertIn("rules_version", result["drafts_document"])
            self.assertIn("不是正式开发记忆", result["drafts_markdown"])
        finally:
            harness.stop()

    def test_u1_u2_static_ui_has_backend_switch_drafts_and_export(self) -> None:
        html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        script = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        for marker in (
            'id="detach-zstd"',
            'id="btn-pick-detach-zstd"',
            'id="detach-drafts"',
            'id="detach-drafts-banner"',
            'id="detach-drafts-details"',
            'id="btn-drafts-md"',
            'id="btn-drafts-json"',
        ):
            self.assertIn(marker, html)
        self.assertNotIn('id="detach-extract-drafts"', html)
        self.assertIn('extract_drafts: source === "codex"', script)
        self.assertIn("开发记忆草稿", script)
        self.assertIn("需要 zstd", script)
        self.assertIn("草稿是候选", html)
        self.assertIn("导出选中草稿", html)
        self.assertIn("extract_drafts", script)
        self.assertIn("zstd", script)
        self.assertIn("renderDetachDrafts", script)
        self.assertIn("draft-pick", script)
        self.assertIn("draftMarkdown", script)
        self.assertIn("rules_version", script)

    def test_z1_zst_without_backend_fails_closed(self) -> None:
        self.require_zstd()
        home, _rollout_zst = create_codex_home(self.temp)
        out = self.temp / "passport-no-backend"
        missing = zb.Backend(
            kind="none", available=False, reason="zstd_backend_missing"
        )
        with mock.patch.object(pp.zb, "detect_backend", return_value=missing):
            with self.assertRaises(pp.SourceError) as caught:
                pp.detach_codex(THREAD, out, codex_home=home, extract_drafts=True)
        self.assertEqual(caught.exception.code, "zstd_backend_unavailable")
        self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
