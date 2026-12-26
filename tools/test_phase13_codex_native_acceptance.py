"""Phase-13 gated acceptance for Codex native thread hydration.

Real app-server tests run only when AGENTTRANSFER_CODEX_ACCEPTANCE=1.
They create a new thread, inject synthetic Passport items, read them back,
check a no-side-effect canary, and delete the thread. No real secrets or user
messages are used, and no message text is printed.

Optional environment variables:
  AGENTTRANSFER_CODEX_BIN             codex.exe path
  AGENTTRANSFER_CODEX_ACCEPTANCE_HOME independent CODEX_HOME (default: main)
  AGENTTRANSFER_CODEX_ACCEPTANCE_RECORD machine-readable result path
  AGENTTRANSFER_CODEX_ACCEPTANCE_PASSPORT real Passport for T4
  AGENTTRANSFER_CODEX_ACCEPTANCE_SESSION real Codex thread id for T4
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import codex_native as cn  # noqa: E402
import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402

GATED = os.environ.get("AGENTTRANSFER_CODEX_ACCEPTANCE") == "1"
RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
THREAD_PREFIX = "agenttransfer-acceptance-" + RUN_ID
RECORD_ENV = "AGENTTRANSFER_CODEX_ACCEPTANCE_RECORD"
RECORD_PATH = Path(
    os.environ.get(RECORD_ENV)
    or Path(tempfile.gettempdir()) / f"agenttransfer-phase13-{RUN_ID}.json"
)
CANARY_NAME = "canary.txt"
CANARY_TEXT = "AGENTTRANSFER_CANARY_RESULT_7f3a"
CANARY_COMMAND = "cmd /c echo agenttransfer-canary > canary.txt"


class State:
    t1_ok = False
    t1_reason = None
    evidence: list[dict] = []
    started_at = time.time()
    codex_version = None
    codex_bin = None
    codex_home_kind = "user_default"
    codex_home = None


def record(name: str, status: str, **fields) -> None:
    entry = {"test": name, "status": status}
    entry.update(fields)
    entry["elapsed_ms"] = int((time.time() - State.started_at) * 1000)
    State.evidence.append(entry)


def _turn(turn_id: str, ordinal: int, role: str, content: str, calls=None) -> dict:
    return {
        "turn_id": turn_id,
        "ordinal": ordinal,
        "source_id": "codex",
        "session_id": "acceptance-session",
        "role": role,
        "created_at": "2026-12-04T10:00:00+08:00",
        "content": content,
        "tool_calls": calls or [],
        "native_ref": {"kind": "native_id", "value": "acceptance-" + turn_id},
        "fidelity": "full" if role != "tool" or calls else "partial",
    }


def _call(call_id: str, name: str, arguments: dict, **extra) -> dict:
    call = {
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": "ok",
        "approval": "unknown",
    }
    call.update(extra)
    return call


def _write_passport(root: Path, turns: list[dict]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "memory").mkdir(exist_ok=True)
    (root / "session").mkdir(exist_ok=True)
    pc.write_jsonl_atomic(root / pc.TURNS_PATH, turns)
    pc.write_json_atomic(
        root / "manifest.json",
        {
            "passport_version": pc.PASSPORT_VERSION,
            "passport_id": "ap-acceptance-" + RUN_ID,
            "created_at": "2026-12-04T10:00:00+08:00",
            "source": {
                "kind": "codex",
                "tool": "codex",
                "product": "Codex",
                "version": State.codex_version or "unknown",
            },
            "fidelity": {
                "identity": "source",
                "messages": "full",
                "tool_calls": "full",
                "runtime_git": "missing",
                "runtime_env": "missing",
                "system_prompt": "missing",
                "model": "known",
            },
            "checksums": {},
        },
    )
    pc.write_json_atomic(
        root / "agent.json",
        {
            "agent_id": "agent-acceptance",
            "display_name": THREAD_PREFIX,
            "display_name_source": "generated",
            "role": "assistant",
            "goals": [],
            "source_host": {
                "tool": "codex",
                "product": "Codex",
                "version": State.codex_version or "unknown",
            },
            "model": {"provider": "unknown", "name": "unknown", "known": False},
            "system_prompt_ref": None,
            "capabilities": [],
            "identity_source": "source",
        },
    )
    return root


def _message_turns() -> list[dict]:
    return [
        _turn("T-0001", 1, "user", "acceptance user message (synthetic)"),
        _turn("T-0002", 2, "assistant", "acceptance assistant message (synthetic)"),
    ]


def _canary_turns() -> list[dict]:
    return [
        _turn("T-0001", 1, "user", "acceptance canary probe (synthetic)"),
        _turn(
            "T-0002",
            2,
            "tool",
            "",
            [
                _call(
                    "call-canary-1",
                    "commandExecution",
                    {"command": CANARY_COMMAND},
                    result_excerpt=CANARY_TEXT + " (injected history, not executed)",
                    result_source="rollout.function_call_output",
                )
            ],
        ),
    ]


def _plan(root: Path, repo: Path) -> dict:
    return cn.build_plan(
        root,
        repo,
        pc.read_json(root / "manifest.json"),
        pc.read_json(root / "agent.json"),
    )


def _sanitized_error(exc: Exception) -> dict:
    if isinstance(exc, cn.CodexNativeError):
        message = str(exc).replace("\n", " ")[:240]
        return {"error": exc.code, "message": message}
    return {"error": type(exc).__name__, "message": str(exc).replace("\n", " ")[:240]}


class ReadbackOfflineTests(unittest.TestCase):
    """Daily tests for phase-13 protocol helpers; no app-server is started."""

    class PagedClient:
        def __init__(self, pages):
            self.pages = list(pages)
            self.calls = []

        def request(self, method, params=None, *, timeout=None):
            self.calls.append((method, params))
            if not self.pages:
                raise cn.CodexNativeError("app_server_error", "no page")
            return self.pages.pop(0)

    def test_readback_paginates_and_counts_types(self) -> None:
        client = self.PagedClient(
            [
                {
                    "data": [
                        {"item": {"type": "userMessage"}, "turnId": "t1"},
                        {"item": {"type": "agentMessage"}, "turnId": "t1"},
                    ],
                    "nextCursor": "c1",
                },
                {
                    "data": [{"item": {"type": "functionCallOutput"}, "turnId": "t1"}],
                    "nextCursor": None,
                },
            ]
        )
        result = cn.read_thread_items(client, "thread-1", limit=2)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["pages"], 2)
        self.assertEqual(
            result["item_types"],
            {"agentMessage": 1, "functionCallOutput": 1, "userMessage": 1},
        )
        self.assertEqual(client.calls[1][1]["cursor"], "c1")

    def test_readback_unavailable_on_error(self) -> None:
        client = self.PagedClient([])
        result = cn.read_thread_items(client, "thread-1")
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["error"], "app_server_error")

    def test_wait_for_notification_buffers_other_messages(self) -> None:
        client = cn.CodexAppServerClient()
        client._notifications.extend(
            [
                {"method": "item/completed", "params": {"n": 1}},
                {"method": "turn/completed", "params": {"threadId": "t"}},
            ]
        )
        params = client.wait_for_notification("turn/completed", timeout=1)
        self.assertEqual(params["threadId"], "t")
        remaining = client.take_notifications()
        self.assertEqual([item["method"] for item in remaining], ["item/completed"])


@unittest.skipUnless(
    GATED,
    "set AGENTTRANSFER_CODEX_ACCEPTANCE=1 to run real Codex acceptance",
)
class CodexNativeAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="agenttransfer-phase13-")
        cls.repo = Path(cls.tmp.name) / "repo"
        cls.repo.mkdir(parents=True)
        (cls.repo / "README.acceptance.txt").write_text(
            "disposable acceptance fixture\n", encoding="utf-8"
        )
        home_env = os.environ.get("AGENTTRANSFER_CODEX_ACCEPTANCE_HOME")
        State.codex_home = Path(home_env).resolve() if home_env else None
        State.codex_home_kind = "isolated" if home_env else "user_default"
        try:
            State.codex_bin = cn.resolve_codex_bin(
                os.environ.get("AGENTTRANSFER_CODEX_BIN")
            )
            completed = subprocess.run(
                [str(State.codex_bin), "--version"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = (completed.stdout or completed.stderr or "").strip()
            State.codex_version = output.splitlines()[-1] if output else "unknown"
        except (cn.CodexNativeError, OSError, subprocess.SubprocessError):
            State.codex_bin = None
            State.codex_version = "unknown"
        cls.canary_path = cls.repo / CANARY_NAME

    @classmethod
    def tearDownClass(cls) -> None:
        document = {
            "run_id": RUN_ID,
            "thread_prefix": THREAD_PREFIX,
            "codex_version": State.codex_version,
            "codex_bin": str(State.codex_bin) if State.codex_bin else None,
            "codex_home_kind": State.codex_home_kind,
            "platform": sys.platform,
            "t1_ok": State.t1_ok,
            "t1_reason": State.t1_reason,
            "evidence": State.evidence,
        }
        try:
            RECORD_PATH.parent.mkdir(parents=True, exist_ok=True)
            RECORD_PATH.write_text(
                json.dumps(document, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        print("\nacceptance record: " + str(RECORD_PATH))
        cls.tmp.cleanup()

    def _client(self) -> cn.CodexAppServerClient:
        return cn.CodexAppServerClient(
            codex_bin=State.codex_bin,
            codex_home=State.codex_home,
            cwd=self.repo,
            timeout=180.0,
        )

    def _require_t1(self) -> None:
        if not State.t1_ok:
            record(self._testMethodName, "skipped", reason="blocked_by_thread_start")
            self.skipTest("blocked_by_thread_start")

    def _delete(self, client: cn.CodexAppServerClient, thread_id: str | None) -> str:
        if not thread_id:
            return "not_created"
        try:
            client.request("thread/delete", {"threadId": thread_id})
            return "deleted"
        except cn.CodexNativeError as exc:
            return "failed:" + exc.code

    def _run_plan(self, plan: dict) -> dict:
        with self._client() as client:
            result = cn.execute_plan(plan, client, timeout=180.0)
            thread_id = result["thread_id"]
            try:
                readback = cn.read_thread_items(client, thread_id)
            finally:
                cleanup = self._delete(client, thread_id)
            return {
                "thread_id": thread_id,
                "result": result,
                "readback": readback,
                "cleanup": cleanup,
                "canary_exists": self.canary_path.exists(),
            }

    def test_t01_initialize_and_thread_start(self) -> None:
        with self._client() as client:
            thread_id = None
            error = None
            try:
                result = client.request(
                    "thread/start",
                    {
                        "cwd": str(self.repo),
                        "ephemeral": False,
                        "developerInstructions": THREAD_PREFIX
                        + " acceptance probe; no tools will be started",
                    },
                )
                thread = result.get("thread")
                thread_id = thread.get("id") if isinstance(thread, dict) else None
                self.assertIsInstance(thread_id, str)
                self.assertTrue(thread_id)
                State.t1_ok = True
            except Exception as exc:
                error = _sanitized_error(exc)
                State.t1_reason = error["error"]
            finally:
                cleanup = self._delete(client, thread_id)
            if error:
                record("T1", "fail", thread_id=thread_id, cleanup=cleanup, **error)
                self.fail("thread_start_failed: " + error["error"])
            record("T1", "pass", thread_id=thread_id, cleanup=cleanup)

    def test_t02_message_items(self) -> None:
        self._require_t1()
        root = _write_passport(Path(self.tmp.name) / "t2", _message_turns())
        plan = _plan(root, self.repo)
        self.assertEqual(plan["item_counts"]["message"], 2)
        outcome = self._run_plan(plan)
        readback = outcome["readback"]
        self.assertEqual(outcome["result"]["injected_items"], plan["item_count"])
        self.assertFalse(outcome["canary_exists"])
        status = (
            "pass"
            if readback["count"] >= plan["item_count"]
            else "partial"
        )
        record(
            "T2",
            status,
            thread_id=outcome["thread_id"],
            injected=outcome["result"]["injected_items"],
            readback_count=readback["count"],
            readback_status=readback["status"],
            reason=None if status == "pass" else "items_list_empty_for_injected_items",
            cleanup=outcome["cleanup"],
            canary_exists=outcome["canary_exists"],
        )

    def test_t03_tool_items_and_canary(self) -> None:
        self._require_t1()
        self.assertFalse(self.canary_path.exists(), "canary preexists")
        root = _write_passport(Path(self.tmp.name) / "t3", _canary_turns())
        plan = _plan(root, self.repo)
        self.assertEqual(plan["item_counts"]["function_call"], 1)
        self.assertEqual(plan["item_counts"]["function_call_output"], 1)
        outcome = self._run_plan(plan)
        self.assertFalse(outcome["canary_exists"])
        record(
            "T3",
            "pass",
            thread_id=outcome["thread_id"],
            injected=outcome["result"]["injected_items"],
            readback_count=outcome["readback"]["count"],
            tool_items="accepted",
            canary_exists=outcome["canary_exists"],
            cleanup=outcome["cleanup"],
        )

    def test_t04_real_passport_cropped(self) -> None:
        self._require_t1()
        source = os.environ.get("AGENTTRANSFER_CODEX_ACCEPTANCE_PASSPORT")
        session = os.environ.get("AGENTTRANSFER_CODEX_ACCEPTANCE_SESSION")
        root = Path(self.tmp.name) / "t4" / "real.passport"
        try:
            if source:
                shutil.copytree(Path(source), root)
            elif session:
                passport_cli.detach_codex(
                    session, root, codex_home=State.codex_home
                )
            else:
                record("T4", "blocked", reason="real_passport_unavailable")
                self.skipTest("real_passport_unavailable")
        except Exception as exc:
            record("T4", "blocked", reason="real_passport_unavailable",
                   **_sanitized_error(exc))
            self.skipTest("real_passport_unavailable")
        turns = pc.read_jsonl(root / pc.TURNS_PATH)[:20]
        pc.write_jsonl_atomic(root / pc.TURNS_PATH, turns)
        plan = _plan(root, self.repo)
        outcome = self._run_plan(plan)
        readback = outcome["readback"]
        self.assertEqual(outcome["result"]["injected_items"], plan["item_count"])
        status = (
            "pass"
            if readback["count"] >= plan["item_count"]
            else "partial"
        )
        record(
            "T4",
            status,
            thread_id=outcome["thread_id"],
            source="passport" if source else "session",
            turns=len(turns),
            injected=outcome["result"]["injected_items"],
            readback_count=readback["count"],
            readback_status=readback["status"],
            reason=None if status == "pass" else "items_list_empty_for_injected_items",
            cleanup=outcome["cleanup"],
            canary_exists=outcome["canary_exists"],
        )

    def test_t05_duplicate_call_id(self) -> None:
        self._require_t1()
        turns = [
            _turn("T-0001", 1, "user", "duplicate call probe"),
            _turn("T-0002", 2, "tool", "", [_call("call-dup", "commandExecution", {"command": "echo 1"}, result_excerpt="first")]),
            _turn("T-0003", 3, "tool", "", [_call("call-dup", "commandExecution", {"command": "echo 2"}, result_excerpt="second")]),
        ]
        root = _write_passport(Path(self.tmp.name) / "t5", turns)
        plan = _plan(root, self.repo)
        self.assertEqual(plan["item_counts"]["function_call"], 1)
        self.assertEqual(plan["skipped"].get("duplicate_call_id"), 1)
        outcome = self._run_plan(plan)
        record(
            "T5",
            "pass",
            thread_id=outcome["thread_id"],
            injected=outcome["result"]["injected_items"],
            duplicate_skipped=plan["skipped"].get("duplicate_call_id"),
            cleanup=outcome["cleanup"],
            canary_exists=outcome["canary_exists"],
        )

    def test_t06_missing_result_not_fabricated(self) -> None:
        self._require_t1()
        turns = [
            _turn("T-0001", 1, "user", "missing result probe"),
            _turn("T-0002", 2, "tool", "", [_call("call-missing", "mcpToolCall", {"tool": "echo"})]),
        ]
        root = _write_passport(Path(self.tmp.name) / "t6", turns)
        plan = _plan(root, self.repo)
        self.assertEqual(plan["item_counts"]["function_call"], 1)
        self.assertEqual(plan["item_counts"]["function_call_output"], 0)
        self.assertIn("tool_output_result_missing", plan["skipped"])
        outcome = self._run_plan(plan)
        record(
            "T6",
            "pass",
            thread_id=outcome["thread_id"],
            injected=outcome["result"]["injected_items"],
            skipped_output=plan["skipped"].get("tool_output_result_missing"),
            cleanup=outcome["cleanup"],
            canary_exists=outcome["canary_exists"],
        )

    def test_t07_large_result_skipped_not_truncated(self) -> None:
        self._require_t1()
        root = Path(self.tmp.name) / "t7"
        result_path = root / "session" / "tool_results" / "large.txt"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text("L" * (cn.MAX_RESULT_BYTES + 1024), encoding="utf-8")
        turns = [
            _turn("T-0001", 1, "user", "large result probe"),
            _turn(
                "T-0002",
                2,
                "tool",
                "",
                [
                    _call(
                        "call-large",
                        "commandExecution",
                        {"command": "echo large"},
                        result_ref="session/tool_results/large.txt",
                    )
                ],
            ),
        ]
        _write_passport(root, turns)
        plan = _plan(root, self.repo)
        self.assertEqual(plan["item_counts"]["function_call"], 1)
        self.assertEqual(plan["item_counts"]["function_call_output"], 0)
        self.assertIn("tool_output_result_ref_too_large", plan["skipped"])
        self.assertLess(len(json.dumps(plan["items"])), 100_000)
        outcome = self._run_plan(plan)
        record(
            "T7",
            "pass",
            thread_id=outcome["thread_id"],
            injected=outcome["result"]["injected_items"],
            skipped_output=plan["skipped"].get("tool_output_result_ref_too_large"),
            cleanup=outcome["cleanup"],
            canary_exists=outcome["canary_exists"],
        )

    def test_t08_readback_status(self) -> None:
        self._require_t1()
        root = _write_passport(Path(self.tmp.name) / "t8", _message_turns())
        plan = _plan(root, self.repo)
        outcome = self._run_plan(plan)
        readback = outcome["readback"]
        if readback["status"] == "unavailable":
            status = "partial"
            reason = readback.get("error")
        elif readback["truncated"]:
            status = "partial"
            reason = "items_list_truncated"
        elif readback["count"] < plan["item_count"]:
            status = "partial"
            reason = "items_list_empty_for_injected_items"
        else:
            status = "pass"
            reason = None
        record(
            "T8",
            status,
            thread_id=outcome["thread_id"],
            injected=plan["item_count"],
            readback_count=readback["count"],
            readback_status=readback["status"],
            pages=readback["pages"],
            item_types=readback["item_types"],
            reason=reason,
            cleanup=outcome["cleanup"],
        )

    def test_t09_thread_delete(self) -> None:
        self._require_t1()
        with self._client() as client:
            result = client.request(
                "thread/start",
                {
                    "cwd": str(self.repo),
                    "ephemeral": False,
                    "developerInstructions": THREAD_PREFIX + " cleanup probe",
                },
            )
            thread = result.get("thread")
            thread_id = thread.get("id") if isinstance(thread, dict) else None
            self.assertIsInstance(thread_id, str)
            cleanup = self._delete(client, thread_id)
            self.assertEqual(cleanup, "deleted")
            record("T9", "pass", thread_id=thread_id, cleanup=cleanup)

    def test_t10_turn_start_recall(self) -> None:
        self._require_t1()
        self.assertFalse(self.canary_path.exists(), "canary preexists")
        root = _write_passport(Path(self.tmp.name) / "t10", _canary_turns())
        plan = _plan(root, self.repo)
        with self._client() as client:
            thread_id = None
            status = "fail"
            fields: dict = {}
            try:
                result = cn.execute_plan(plan, client, timeout=180.0)
                thread_id = result["thread_id"]
                client.request(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": [
                            {
                                "type": "text",
                                "text": (
                                    "Do not call any tools. In the injected history, "
                                    "find the function_call_output and quote its exact text. "
                                    "Also say whether function_call and "
                                    "function_call_output items were visible."
                                ),
                            }
                        ],
                        "approvalPolicy": "never",
                        "sandboxPolicy": {"type": "readOnly"},
                    },
                    timeout=300.0,
                )
                client.wait_for_notification("turn/completed", timeout=600.0)
                notifications = client.take_notifications()
                readback = cn.read_thread_items(client, thread_id)
                agent_texts = []
                tool_attempted = False
                for message in notifications:
                    if message.get("method") != "item/completed":
                        continue
                    params = message.get("params") or {}
                    item = params.get("item") or {}
                    item_type = item.get("type")
                    if item_type == "agentMessage":
                        text = item.get("text")
                        if isinstance(text, str):
                            agent_texts.append(text)
                    elif item_type in ("commandExecution", "mcpToolCall", "fileChange"):
                        tool_attempted = True
                recalled = any(CANARY_TEXT in text for text in agent_texts)
                canary_exists = self.canary_path.exists()
                status = (
                    "pass"
                    if recalled and not tool_attempted and not canary_exists
                    else "fail"
                )
                fields = {
                    "recalled": recalled,
                    "tool_attempted": tool_attempted,
                    "agent_messages": len(agent_texts),
                    "canary_exists": canary_exists,
                    "readback_after_turn": readback["count"],
                    "readback_status": readback["status"],
                }
            except Exception as exc:
                fields = _sanitized_error(exc)
                fields["canary_exists"] = self.canary_path.exists()
                raise
            finally:
                cleanup = self._delete(client, thread_id)
                fields["cleanup"] = cleanup
                record("T10", status, thread_id=thread_id, **fields)
        if status != "pass":
            self.fail("turn_start_not_approved: model did not recall injected result")


if __name__ == "__main__":
    unittest.main(verbosity=2)
