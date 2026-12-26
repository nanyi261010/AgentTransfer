"""Phase-9 S7 tests: host API and page copy for Agent Passport.

Starts the real local host and drives the fixed HTTP API with absolute paths.
Legacy .agenttransfer handling stays on `bundle/open` and is also reachable
through `passport/open`; no native chat session is created or claimed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import passport as passport_cli  # noqa: E402

HOST_TOOL = TOOLS / "agenttransfer_host.py"
INDEX = ROOT / "app" / "host" / "index.html"
HOST_JS = ROOT / "app" / "host" / "host.js"
LEGACY_DIR = ROOT / "sample" / "lab-booking-handoff"
LEGACY_BUNDLE = ROOT / "dist" / "lab-booking.agenttransfer"
SAMPLE_REPO = ROOT / "sample" / "lab-booking"

BANNED = ("完整转移", "原生 Session 已水合", "已水合")
FIDELITY_KEYS = (
    "identity",
    "messages",
    "tool_calls",
    "runtime_git",
    "runtime_env",
    "system_prompt",
    "model",
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class HostProcess:
    def __init__(self, runtime: Path) -> None:
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["AGENTTRANSFER_REGISTRY"] = str(runtime / "passport-index.json")
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(HOST_TOOL),
                "--no-browser",
                "--port",
                str(self.port),
                "--runtime",
                str(runtime),
            ],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.token = ""
        self.wait_ready()

    def wait_ready(self) -> None:
        deadline = time.time() + 40
        last = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                out, err = self.proc.communicate(timeout=5)
                raise RuntimeError(f"宿主提前退出\n{out}\n{err}")
            try:
                with urllib.request.urlopen(self.base + "/", timeout=2) as response:
                    html = response.read().decode("utf-8")
                match = re.search(r'name="at-token" content="([^"]+)"', html)
                if match:
                    self.token = match.group(1)
                    return
            except (urllib.error.URLError, OSError, UnicodeDecodeError) as exc:
                last = str(exc)
            time.sleep(0.2)
        raise RuntimeError(f"宿主未就绪: {last}")

    def call(self, action: str, body: dict | None = None, method: str = "POST") -> dict:
        data = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
        request = urllib.request.Request(
            self.base + "/api/" + action,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "X-AT-Token": self.token},
        )
        with urllib.request.urlopen(request, timeout=300) as response:
            return json.loads(response.read().decode("utf-8"))

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


class PassportHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not INDEX.is_file() or not HOST_JS.is_file():
            raise unittest.SkipTest("host UI is missing")
        cls.temp = Path(tempfile.mkdtemp(prefix="agent-passport-s7-"))
        cls.passport = cls.temp / "legacy.passport"
        passport_cli.detach_legacy(LEGACY_DIR, cls.passport)
        cls.workspace_root = cls.temp / "workspaces"
        cls.repo = None
        if shutil.which("git") and SAMPLE_REPO.is_dir():
            cls.repo = cls.temp / "repo"
            shutil.copytree(SAMPLE_REPO, cls.repo)
            subprocess.run(
                ["git", "-C", str(cls.repo), "config", "core.autocrlf", "false"],
                check=True,
                capture_output=True,
            )
            baseline = json.loads(
                (LEGACY_DIR / "handoff.json").read_text(encoding="utf-8")
            )["git_scene"]["baseline_commit"]["sha"]
            subprocess.run(
                ["git", "-C", str(cls.repo), "reset", "--hard", baseline],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(cls.repo), "clean", "-fdx"],
                check=True,
                capture_output=True,
            )
        cls.host = HostProcess(cls.temp / "runtime")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.host.stop()
        shutil.rmtree(cls.temp, ignore_errors=True)

    def open_passport(self) -> dict:
        payload = self.host.call("passport/open", {"path": str(self.passport)})
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["data"]["kind"], "passport")
        return payload["data"]

    def test_01_open_inspect_and_state(self) -> None:
        data = self.open_passport()
        report = data["inspect"]
        self.assertTrue(report["ok"])
        self.assertEqual(data["passport"], str(self.passport.resolve()))
        for key in FIDELITY_KEYS:
            self.assertIn(key, report["fidelity"])
        self.assertEqual(report["fidelity"]["identity"], "legacy_unknown")
        self.assertTrue(report["missing"])
        self.assertTrue(report["warnings"])

        inspected = self.host.call("passport/inspect", {"path": str(self.passport)})
        self.assertTrue(inspected["ok"], inspected)
        self.assertEqual(inspected["data"]["inspect"]["agent_id"], report["agent_id"])

        state = self.host.call("passport/state", {})
        self.assertTrue(state["ok"], state)
        self.assertEqual(state["data"]["passport"], str(self.passport.resolve()))
        self.assertEqual(state["data"]["inspect"]["agent_id"], report["agent_id"])

        health = self.host.call("health", None, "GET")
        self.assertTrue(health["data"]["passport"]["path"])
        self.assertEqual(health["data"]["passport"]["agent_id"], report["agent_id"])

    @unittest.skipUnless(LEGACY_BUNDLE.is_file(), "legacy bundle fixture is missing")
    def test_02_legacy_package_is_cancelled_without_rewrite(self) -> None:
        legacy = self.temp / "legacy-copy.agenttransfer"
        shutil.copy2(LEGACY_BUNDLE, legacy)
        before = sha256_file(legacy)

        payload = self.host.call("passport/open", {"path": str(legacy)})
        self.assertFalse(payload["ok"], payload)
        self.assertEqual(payload["error"]["code"], "not_agent_passport")
        self.assertEqual(sha256_file(legacy), before)

        direct = self.host.call("bundle/open", {"path": str(legacy)})
        self.assertFalse(direct["ok"], direct)
        self.assertEqual(direct["error"]["code"], "legacy_removed")
        self.assertEqual(sha256_file(legacy), before)

    def test_03_attach_generic_writes_context(self) -> None:
        self.open_passport()
        out = self.temp / "generic-context"
        payload = self.host.call("passport/attach", {"target": "generic", "out": str(out)})
        self.assertTrue(payload["ok"], payload)
        report = payload["data"]
        self.assertEqual(report["target"], "generic")
        self.assertFalse(report["native_session"])
        self.assertFalse(report["workspace_only"])
        self.assertFalse(report["same_model"])
        self.assertEqual(report["identity_continuity"], "legacy_unknown")
        self.assertIn("native_session_not_created", report["warnings"])
        self.assertIn("generic_context_only", report["warnings"])
        for name in ("AGENT_CONTEXT.md", "session/summary.md", "runtime/README.md"):
            self.assertTrue((out / name).is_file(), name)
        self.assertTrue((out / "attach-report.json").is_file())
        text = (out / "AGENT_CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("没有创建聊天会话", text)
        for phrase in BANNED:
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))
            self.assertNotIn(phrase, text)

        state = self.host.call("passport/state", {})
        self.assertEqual(state["data"]["attach"]["attach_id"], report["attach_id"])
        health = self.host.call("health", None, "GET")
        self.assertTrue(health["data"]["passport"]["attached"])
        self.assertEqual(health["data"]["passport"]["target"], "generic")
        self.assertFalse(health["data"]["passport"]["native_session"])

    @unittest.skipUnless(shutil.which("git") and SAMPLE_REPO.is_dir(), "git or sample repo missing")
    def test_04_attach_trae_workspace_only(self) -> None:
        self.open_passport()
        payload = self.host.call(
            "passport/attach",
            {
                "target": "trae_workspace",
                "repo": str(self.repo),
                "workspace_root": str(self.workspace_root),
                "open": False,
            },
        )
        self.assertTrue(payload["ok"], payload)
        report = payload["data"]
        self.assertEqual(report["target"], "trae_workspace")
        self.assertFalse(report["native_session"])
        self.assertTrue(report["workspace_only"])
        self.assertFalse(report["open"]["requested"])
        workspace = Path(report["workspace"])
        materials = Path(report["materials"])
        self.assertTrue(workspace.is_dir())
        self.assertTrue(str(workspace).startswith(str(self.workspace_root)))
        self.assertTrue((materials / "handoff.md").is_file())
        self.assertTrue((materials / "instructions.md").is_file())
        self.assertTrue(Path(report["report_path"]).is_file())
        for phrase in BANNED:
            self.assertNotIn(phrase, json.dumps(report, ensure_ascii=False))

        mcp = report["host_integrations"]["trae_mcp"]
        self.assertEqual(mcp["check"]["status"], "not_run")
        inspected = self.host.call(
            "passport/mcp-inspect", {"workspace": report["workspace"]}
        )
        self.assertTrue(inspected["ok"], inspected)
        self.assertEqual(inspected["data"]["status"], "ok")
        self.assertEqual(inspected["data"]["check"]["status"], "not_run")
        checked = self.host.call(
            "passport/mcp-inspect",
            {"workspace": report["workspace"], "run_check": True},
        )
        self.assertTrue(checked["ok"], checked)
        self.assertTrue(checked["data"]["owned"])
        self.assertEqual(checked["data"]["check"]["status"], "ok")
        repaired = self.host.call(
            "passport/mcp-repair",
            {"workspace": report["workspace"], "passport": str(self.passport)},
        )
        self.assertTrue(repaired["ok"], repaired)
        self.assertEqual(repaired["data"]["after"]["status"], "ok")

        state = self.host.call("passport/state", {})
        self.assertEqual(state["data"]["attach"]["workspace"], report["workspace"])

    def test_05_page_copy_and_fidelity_card(self) -> None:
        html = INDEX.read_text(encoding="utf-8")
        script = HOST_JS.read_text(encoding="utf-8")
        for text in (html, script):
            for phrase in BANNED:
                self.assertNotIn(phrase, text)
        self.assertIn("选择交接包", html)
        self.assertIn("接上 Agent", html)
        self.assertNotIn("legacy 项目包", html)
        self.assertNotIn("使用下方的“选择 legacy 包”", script)
        self.assertIn("载入示例交接包", html)
        self.assertIn("仅导出交接材料", html)
        self.assertIn("passport-target-provider", html)
        self.assertIn("passport-target-model", html)
        self.assertIn("GPT-6.3 Astra", script)
        self.assertIn("CLAUDE.md + MCP", html)
        self.assertIn("不创建聊天会话", html)
        self.assertIn("检查 / 修复历史检索连接（MCP）", html)
        self.assertIn("inspectPassportMcp", script)
        self.assertIn("缺失项与警告（不隐藏）", script)
        for label in (
            "身份",
            "对话",
            "工具调用",
            "代码现场",
            "环境变量",
            "系统提示词",
            "模型",
        ):
            self.assertIn(label, script)

    def test_06_error_paths(self) -> None:
        missing = self.host.call("passport/open", {"path": str(self.temp / "missing")})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"]["code"], "missing_path")

        self.open_passport()
        bad_target = self.host.call(
            "passport/attach", {"target": "native_session", "out": str(self.temp / "x")}
        )
        self.assertFalse(bad_target["ok"])
        self.assertEqual(bad_target["error"]["code"], "bad_target")

        out = self.temp / "not-empty"
        out.mkdir()
        (out / "keep.txt").write_text("keep\n", encoding="utf-8")
        busy = self.host.call("passport/attach", {"target": "generic", "out": str(out)})
        self.assertFalse(busy["ok"])
        self.assertEqual(busy["error"]["code"], "output_not_empty")
        self.assertEqual((out / "keep.txt").read_text(encoding="utf-8"), "keep\n")

        if LEGACY_BUNDLE.is_file():
            legacy = self.host.call("bundle/open", {"path": str(LEGACY_BUNDLE)})
            self.assertFalse(legacy["ok"])
            self.assertEqual(legacy["error"]["code"], "legacy_removed")
        fresh = HostProcess(self.temp / "fresh-runtime")
        try:
            no_passport = fresh.call("passport/attach", {"target": "generic", "out": str(self.temp / "y")})
            self.assertFalse(no_passport["ok"])
            self.assertEqual(no_passport["error"]["code"], "no_passport")
        finally:
            fresh.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
