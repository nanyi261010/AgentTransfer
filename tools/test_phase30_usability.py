"""Phase 30 usability pass tests: simplified detach UI, auto drafts, lock policy.

These tests cover the frontend/backend contract for the usability overhaul:
- persistent risk checkboxes removed; overlay/lock confirmations are exception-driven
- Codex draft extraction runs automatically by default and never blocks handoff
- stale locks auto-recover only when the previous owner is clearly dead
- expired/corrupt locks require explicit confirmation; live tasks are never forced
- unknown-project overlay requires explicit merge confirmation
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import detach_jobs as dj  # noqa: E402

THREAD = "thread-phase30-usability-1"
LAST_TS = "2026-12-05T10:00:20+00:00"


def _rollout_records() -> list[dict]:
    def msg(role: str, text: str, ts: str) -> dict:
        kind = "input_text" if role == "user" else "output_text"
        return {
            "type": "response_item",
            "timestamp": ts,
            "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]},
        }

    return [
        {
            "type": "session_meta",
            "timestamp": "2026-12-05T10:00:00+00:00",
            "payload": {
                "base_instructions": {"text": "BASE INSTRUCTIONS: keep the guard intact."},
                "thread_settings": {},
            },
        },
        msg("user", "请检查预约冲突，并修复校验。", "2026-12-05T10:00:01+00:00"),
        msg(
            "assistant",
            "计划：\n- 检查预约表单的校验逻辑\n- 运行预约冲突回归测试",
            "2026-12-05T10:00:02+00:00",
        ),
        msg("user", "我们决定采用方案 A，因为更简单。", "2026-12-05T10:00:03+00:00"),
        msg("assistant", "规则：必须保留预约冲突校验，禁止绕过校验。", "2026-12-05T10:00:04+00:00"),
        {
            "type": "event_msg",
            "timestamp": LAST_TS,
            "payload": {"type": "user_message", "message": "继续完成回归测试。"},
        },
    ]


def create_codex_home(base: Path) -> tuple[Path, Path, Path]:
    home = base / "codex-home"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    repo = base / "repo"
    repo.mkdir(parents=True)
    rollout = sessions / "rollout-phase30.jsonl"
    rollout.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in _rollout_records()) + "\n",
        encoding="utf-8",
    )
    updated_ms = int(datetime.fromisoformat(LAST_TS).timestamp() * 1000)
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
            str(rollout),
            updated_ms - 20000,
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
        ("item-1", 1, "userMessage", {"id": "item-1", "content": [{"type": "text", "text": "请检查预约冲突。"}]}),
        ("item-2", 2, "agentMessage", {"id": "item-2", "text": "计划：\n- 检查预约表单的校验逻辑\n- 运行预约冲突回归测试"}),
        ("item-3", 3, "commandExecution", {"id": "item-3", "command": "python -m pytest", "cwd": str(repo), "status": "completed", "exitCode": 0}),
    ]
    for item_id, ordinal, item_type, payload in items:
        history.execute(
            "insert into thread_items values (?,?,?,?,?,?,?)",
            (THREAD, item_id, ordinal, updated_ms - 8000 + ordinal * 1000, item_type, json.dumps(payload, ensure_ascii=False), "turn-1"),
        )
    history.commit()
    history.close()
    return home, repo, rollout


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
            headers={"Content-Type": "application/json", "X-AT-Token": self.api.token},
        )
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8"))

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def write_unknown_overlay(base: Path) -> Path:
    source = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
    handoff = json.loads(source.read_text(encoding="utf-8"))
    scene = handoff["git_scene"]
    scene["project_key"] = "unknown-phase30"
    repository = scene["repository"]
    repository["remote"] = None
    repository["remote_normalized"] = None
    repository.pop("root_commit_sha", None)
    repository["root_hint"] = "sample/unknown-phase30"
    handoff["source_and_scope"]["project"]["project_key"] = "unknown-phase30"
    handoff["source_and_scope"]["project"]["source_path_hint"] = "sample/unknown-phase30"
    target = base / "overlay" / "handoff.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(handoff, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return target


class Phase30UsabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-phase30-"))
        self.home, self.repo, self.rollout = create_codex_home(self.temp)
        self.runtime = self.temp / "runtime"
        self.harness = HostHarness(self.runtime)
        self.key = dj.key_for_codex(THREAD)

    def tearDown(self) -> None:
        try:
            self.harness.stop()
        finally:
            shutil.rmtree(self.temp, ignore_errors=True)

    def detach_body(self, out: Path, **extra) -> dict:
        body = {
            "source": "codex",
            "session_id": THREAD,
            "codex_home": str(self.home),
            "repo": str(self.repo),
            "out": str(out),
        }
        body.update(extra)
        return body

    # ------------------------------------------------------------------
    # static UI contract
    # ------------------------------------------------------------------
    def test_static_ui_usability_contract(self) -> None:
        html = (ROOT / "app" / "host" / "index.html").read_text(encoding="utf-8")
        js = (ROOT / "app" / "host" / "host.js").read_text(encoding="utf-8")
        console_html = (ROOT / "app" / "host" / "console.html").read_text(encoding="utf-8")
        console_js = (ROOT / "app" / "host" / "console.js").read_text(encoding="utf-8")

        for marker in (
            "交出项目",
            "关联代码项目（可选）",
            ">选择项目<",
            "保存当前代码修改",
            "将已暂存、未暂存及可捕获的新增文件一起带走，即使尚未提交。",
            "先选择项目后可用。",
            "高级设置",
            "补充已有交接材料（可选）",
            "如果你已有项目交接说明、任务或规则文件，可以一并加入交接包。",
            "无法确认交接材料的项目归属",
            "取消合并",
            "仍然合并",
            "上一次交接任务可能未正常结束",
            "重新生成",
            'id="detach-drafts-banner"',
            'id="detach-drafts-details"',
            "查看详情",
            "技术详情",
        ):
            self.assertIn(marker, html, msg=f"index.html 缺少易用性要素: {marker}")

        # Persistent risk checkboxes are gone; advanced overlay is folded by default.
        for banned_id in (
            'id="detach-extract-drafts"',
            'id="detach-allow-unknown"',
            'id="detach-force-stale"',
        ):
            self.assertNotIn(banned_id, html)
        self.assertIn('<details class="give-options" id="detach-advanced">', html)
        self.assertNotIn('<details class="give-options" id="detach-advanced" open>', html)

        # Help tips for important features
        for tip in (
            "本地自动筛选",
            "AI 辅助筛选",
            "限制新会话首次加载的内容，降低上下文超限的风险",
            "在单独的目录中恢复开发进度，降低影响原项目的风险",
            "允许接手后的 AI 在需要时查询之前的对话和开发依据",
            "记录授权后产生的用户输入和 AI 回复，无法补录此前未采集的历史对话",
        ):
            self.assertTrue(tip in html or tip in js, msg=f"缺少帮助说明: {tip}")
        self.assertIn("help-tip", html)
        self.assertIn("help-tip", console_html)

        # host.js contract: auto drafts, confirmation retries, friendly errors, auto-fill/gating
        for marker in (
            'extract_drafts: source === "codex"',
            "allow_unknown_project: Boolean(opts.allow_unknown_project)",
            "force_stale: Boolean(opts.force_stale)",
            'error.code === "project_unknown"',
            'error.code === "lock_stale" && !body.force_stale',
            "已提取开发记忆草稿",
            "function autoFillDetachRepo",
            "function syncCaptureGate",
            "function friendlyErrorInfo",
            "function showFriendlyError",
            "project_identity_mismatch",
            "source_unavailable",
            "missing_stop_event",
            "budget_exceeded",
            "mcp_unavailable",
            "lock_auto_recovered",
        ):
            self.assertIn(marker, js, msg=f"host.js 缺少易用性逻辑: {marker}")

        # User-facing terminology is cleaned up in default pages.
        for old_term in (
            "Agent Passport",
            "关联仓库",
            "捕获 Git 现场",
            "handoff overlay",
            "只读预检",
            "启动预算",
            "脱敏副本",
            "原始副本",
            "运行守卫",
            "运行验证",
            "commit SHA",
            "失效任务锁",
        ):
            self.assertNotIn(old_term, html, msg=f"index.html 仍含旧术语: {old_term}")
            self.assertNotIn(old_term, console_html, msg=f"console.html 仍含旧术语: {old_term}")
        for old_term in ("脱敏副本", "原始副本", "启动预算", "Agent Passport"):
            self.assertNotIn(old_term, console_js, msg=f"console.js 仍含旧术语: {old_term}")

    # ------------------------------------------------------------------
    # auto drafts
    # ------------------------------------------------------------------
    def test_codex_detach_start_auto_extracts_drafts_without_formal_memory(self) -> None:
        out = self.temp / "auto-drafts"
        response = self.harness.call("passport/detach-start", self.detach_body(out))
        self.assertTrue(response["ok"], response)
        data = response["data"]
        drafts = data["result"]["drafts"]
        self.assertEqual(drafts["status"], "draft", drafts)
        self.assertFalse(drafts["canonical"])
        self.assertTrue(data["result"]["drafts_document"]["items"])
        self.assertIn("不是正式开发记忆", data["result"]["drafts_markdown"])
        summary = drafts["summary"]
        self.assertGreaterEqual(
            summary["task_candidates"] + summary["decision_candidates"] + summary["rule_candidates"],
            1,
        )
        # Formal memory is not polluted by draft extraction.
        task_doc = json.loads((out / "memory" / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(task_doc["status"], "unavailable")

    # ------------------------------------------------------------------
    # lock policy
    # ------------------------------------------------------------------
    def test_owner_dead_stale_lock_auto_recovers(self) -> None:
        dj.acquire_lock(self.runtime, self.key, job_id="dt-old-dead", pid=9_999_999)
        out = self.temp / "auto-recover"
        response = self.harness.call("passport/detach-start", self.detach_body(out))
        self.assertTrue(response["ok"], response)
        warnings = response["data"]["warnings"]
        self.assertIn("lock_auto_recovered", warnings)
        archive = dj.archive_dir(self.runtime)
        self.assertTrue(archive.exists() and any(archive.iterdir()), "旧锁应被归档")

    def test_expired_lock_requires_confirmation_then_force_retry(self) -> None:
        lock = dj.acquire_lock(self.runtime, self.key, job_id="dt-old-live", pid=os.getpid())
        lock_file = dj.lock_path(self.runtime, self.key)
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
        payload["created_at"] = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).replace(microsecond=0).isoformat()
        lock_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

        out = self.temp / "expired-lock"
        first = self.harness.call("passport/detach-start", self.detach_body(out))
        self.assertFalse(first["ok"], first)
        error = first["error"]
        self.assertEqual(error["code"], "lock_stale")
        detail = json.loads(error["detail"])
        self.assertTrue(detail.get("needs_confirmation"))
        self.assertEqual(detail.get("stale_reason"), "lock_expired")

        second = self.harness.call(
            "passport/detach-start", self.detach_body(out, force_stale=True)
        )
        self.assertTrue(second["ok"], second)
        self.assertIn("lock_forced", second["data"]["warnings"])
        dj.release_lock(self.runtime, self.key, lock["owner_token"])

    def test_corrupt_lock_requires_confirmation_then_force_retry(self) -> None:
        lock_file = dj.lock_path(self.runtime, self.key)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("{not-json", encoding="utf-8")

        out = self.temp / "corrupt-lock"
        first = self.harness.call("passport/detach-start", self.detach_body(out))
        self.assertFalse(first["ok"], first)
        self.assertEqual(first["error"]["code"], "lock_stale")
        detail = json.loads(first["error"]["detail"])
        self.assertEqual(detail.get("stale_reason"), "lock_invalid")
        self.assertTrue(detail.get("needs_confirmation"))

        second = self.harness.call(
            "passport/detach-start", self.detach_body(out, force_stale=True)
        )
        self.assertTrue(second["ok"], second)

    def test_live_lock_blocks_even_with_force_stale(self) -> None:
        lock = dj.acquire_lock(self.runtime, self.key, job_id="dt-running", pid=os.getpid())
        try:
            out = self.temp / "live-lock"
            response = self.harness.call(
                "passport/detach-start", self.detach_body(out, force_stale=True)
            )
            self.assertFalse(response["ok"], response)
            self.assertEqual(response["error"]["code"], "detach_locked")
        finally:
            dj.release_lock(self.runtime, self.key, lock["owner_token"])

    # ------------------------------------------------------------------
    # overlay project identity confirmation
    # ------------------------------------------------------------------
    def test_unknown_overlay_requires_merge_confirmation(self) -> None:
        overlay = write_unknown_overlay(self.temp)
        out = self.temp / "unknown-overlay"
        first = self.harness.call(
            "passport/detach-start", self.detach_body(out, handoff=str(overlay))
        )
        self.assertFalse(first["ok"], first)
        self.assertEqual(first["error"]["code"], "project_unknown")

        second = self.harness.call(
            "passport/detach-start",
            self.detach_body(out, handoff=str(overlay), allow_unknown_project=True),
        )
        self.assertTrue(second["ok"], second)
        self.assertIn("overlay_project_unknown", second["data"]["warnings"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
