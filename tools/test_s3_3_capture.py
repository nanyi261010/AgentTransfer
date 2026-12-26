"""S3-3: MCP self-report capture (agenttransfer_capture).

Run: python tools/test_s3_3_capture.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402
import passport_common as pc  # noqa: E402
import passport_mcp as mcp  # noqa: E402

GIT = shutil.which("git")


def init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "requirements.txt").write_text("flask==3.0.0\n", encoding="utf-8")
    subprocess.run([GIT, "init", "-q"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.email", "t@example.com"], cwd=path, check=True)
    subprocess.run([GIT, "config", "user.name", "t"], cwd=path, check=True)
    subprocess.run([GIT, "add", "."], cwd=path, check=True)
    subprocess.run([GIT, "commit", "-qm", "init"], cwd=path, check=True)


def sample_payload() -> dict:
    return {
        "task": {
            "title": "给预约加上限校验",
            "status": "in_progress",
            "completed": ["读取 booking 模块"],
            "remaining": ["补测试"],
            "allowed_paths": ["app/"],
        },
        "decisions": [
            {
                "statement": "默认时长改为 90 分钟",
                "attribution": "decided",
                "evidence_refs": ["E-0001"],
            },
            {
                "statement": "上限可能保持 120 分钟",
                "attribution": "inferred",
            },
        ],
        "next_steps": ["运行 test_booking_limits.py"],
        "evidence": ["用户要求默认时长改 90 分钟。"],
    }


class CaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s3-3-capture-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.out = self.base / "capture.passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    @unittest.skipUnless(GIT, "git 不可用")
    def test_capture_writes_partial_conversation_and_decided_inferred(self) -> None:
        init_repo(self.repo)
        (self.repo / "requirements.txt").write_text(
            "flask==3.0.0\nrequests==2.32.0\n", encoding="utf-8"
        )
        report = passport_cli.capture_self_report(
            self.out, repo=self.repo, **sample_payload()
        )
        self.assertEqual(report["status"], "captured")
        self.assertEqual(report["conversation"], "partial")
        self.assertEqual(report["turns_written"], 0)
        self.assertEqual(report["decision_counts"], {"total": 2, "decided": 1, "inferred": 1})
        self.assertEqual(report["runtime_git"]["status"], "available")
        self.assertIn("self_report_not_conversation", report["warnings"])
        self.assertIn("decisions_decided_vs_inferred", report["warnings"])
        self.assertFalse(report["full_agent_transfer"])

        manifest = pc.read_json(self.out / "manifest.json")
        layers = manifest["fidelity"]["layers"]
        self.assertEqual(layers["conversation"]["status"], "partial")
        self.assertEqual(layers["memory"]["status"], "partial")
        self.assertEqual(layers["policy"]["status"], "missing")
        self.assertEqual(manifest["fidelity"]["messages"], "partial")
        self.assertEqual(manifest["source"]["kind"], "manual")

        decisions = pc.read_json(self.out / "memory" / "decisions.json")
        self.assertEqual(
            [(rule["status"], rule["attribution"]) for rule in decisions["rules"]],
            [("active", "decided"), ("unresolved", "inferred")],
        )
        self.assertEqual(decisions["attribution_counts"]["inferred"], 1)

        turns = (self.out / pc.TURNS_PATH).read_text(encoding="utf-8")
        self.assertEqual(turns, "")

        inspected = passport_cli.inspect_passport(self.out)
        self.assertEqual(inspected["turn_count"], 0)
        self.assertEqual(
            inspected["decision_attribution"],
            {"total": 2, "decided": 1, "inferred": 1},
        )
        self.assertIn("self_report_not_conversation", inspected["warnings"])
        self.assertTrue(inspected["checksums_verified"])

    def test_non_git_repo_still_captures_with_missing_git(self) -> None:
        self.repo.mkdir()
        report = passport_cli.capture_self_report(
            self.out, repo=self.repo, **sample_payload()
        )
        self.assertEqual(report["status"], "captured")
        self.assertEqual(report["runtime_git"]["status"], "unavailable")
        self.assertIn("capture_git_unavailable", report["warnings"])
        self.assertTrue((self.out / "manifest.json").is_file())

    def test_capture_rejects_output_inside_repo(self) -> None:
        self.repo.mkdir()
        with self.assertRaises(passport_cli.CaptureError) as raised:
            passport_cli.capture_self_report(
                self.repo / "inside.passport", repo=self.repo, **sample_payload()
            )
        self.assertEqual(raised.exception.code, "capture_out_inside_repo")

    def test_capture_rejects_missing_attribution_and_unknown_fields(self) -> None:
        self.repo.mkdir()
        with self.assertRaises(passport_cli.CaptureError) as raised:
            passport_cli.capture_self_report(
                self.out,
                task={"title": "x"},
                decisions=[{"statement": "未标记来源"}],
                repo=self.repo,
            )
        self.assertEqual(raised.exception.code, "capture_invalid")

        with self.assertRaises(passport_cli.CaptureError) as raised:
            passport_cli.capture_self_report(
                self.base / "unknown.passport",
                task={"title": "x", "made_up": "y"},
                repo=self.repo,
            )
        self.assertEqual(raised.exception.code, "capture_invalid")
        self.assertIn("made_up", str(raised.exception))

    def test_capture_rejects_unknown_evidence_ref(self) -> None:
        self.repo.mkdir()
        with self.assertRaises(passport_cli.CaptureError) as raised:
            passport_cli.capture_self_report(
                self.out,
                task={"title": "x"},
                decisions=[
                    {
                        "statement": "引用不存在的证据",
                        "attribution": "decided",
                        "evidence_refs": ["E-9999"],
                    }
                ],
                repo=self.repo,
            )
        self.assertEqual(raised.exception.code, "capture_invalid")
        self.assertIn("E-9999", str(raised.exception))

    def test_default_capture_out_under_runtime(self) -> None:
        with mock.patch.dict(
            os.environ, {"AGENTTRANSFER_RUNTIME": str(self.base / "runtime")}
        ):
            target = passport_cli.default_capture_out("ap-demo")
        self.assertEqual(
            target.parent.parent.resolve(), (self.base / "runtime").resolve()
        )
        self.assertEqual(target.parent.name, "captures")
        self.assertIn("ap-demo", target.name)

    @unittest.skipUnless(GIT, "git 不可用")
    def test_attach_context_marks_self_report_and_inferred(self) -> None:
        init_repo(self.repo)
        passport_cli.capture_self_report(
            self.out, repo=self.repo, **sample_payload()
        )
        attached = self.base / "generic"
        passport_cli.attach_generic(self.out, attached)
        context = (attached / "AGENT_CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("## 自述采集", context)
        self.assertIn("conversation=partial", context)
        self.assertIn("inferred", context)
        self.assertIn("不得补造未发生的决策", context)


class CaptureMcpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="at-s3-3-mcp-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.served = self.base / "served.passport"
        self.out = self.base / "capture.passport"
        report = passport_cli.capture_self_report(
            self.served, repo=self.repo, **sample_payload()
        )
        self.assertTrue(report["passport_id"])

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_tools_list_includes_capture(self) -> None:
        names = [tool["name"] for tool in mcp.TOOL_DEFS]
        self.assertIn("agenttransfer_capture", names)

    def test_tool_call_creates_new_passport_and_keeps_served_untouched(self) -> None:
        before = (self.served / "manifest.json").read_bytes()
        tools = mcp.PassportTools(self.served, capture_out=self.out)
        payload = tools.call("agenttransfer_capture", sample_payload())
        self.assertEqual(payload["status"], "captured")
        self.assertEqual(payload["decision_counts"]["inferred"], 1)
        self.assertEqual((self.served / "manifest.json").read_bytes(), before)
        self.assertTrue((self.out / "manifest.json").is_file())

    def test_tool_call_rejects_bad_decision_through_jsonrpc(self) -> None:
        tools = mcp.PassportTools(self.served, capture_out=self.out)
        server = mcp.McpServer(tools)
        response = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "agenttransfer_capture",
                    "arguments": {
                        "task": {"title": "x"},
                        "decisions": [{"statement": "没有来源"}],
                    },
                },
            }
        )
        result = response["result"]
        self.assertTrue(result["isError"])
        body = json.loads(result["content"][0]["text"])
        self.assertEqual(body["code"], "capture_invalid")

    def test_tool_call_rejects_output_inside_served_passport(self) -> None:
        tools = mcp.PassportTools(
            self.served, capture_out=self.served / "nested.passport"
        )
        with self.assertRaises(mcp.PassportMcpError) as raised:
            tools.call("agenttransfer_capture", {"task": {"title": "x"}})
        self.assertEqual(raised.exception.code, "capture_out_conflict")


if __name__ == "__main__":
    unittest.main(verbosity=2)
