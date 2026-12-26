"""Phase 6 regression: local host over the existing backend.

Starts the real `tools/agenttransfer_host.py` on a loopback port and drives
the fixed HTTP API with absolute paths only (no native dialogs). Each temp
clone/worktree is created under the system temp directory and removed after
the run, so `sample/lab-booking-b` is never modified.

Run: python tools/test_phase6_host.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
HOST = TOOLS / "agenttransfer_host.py"
PRIMARY = ROOT / "dist" / "lab-booking.agenttransfer"
SECOND = ROOT / "dist" / "lab-booking-trae-to-trae.agenttransfer"
A_REPO = ROOT / "sample" / "lab-booking"
A_HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
B_REPO = ROOT / "sample" / "lab-booking-b"
BASELINE = ROOT / "dist" / "phase3" / "a-baseline.json"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


class HostProcess:
    def __init__(self, runtime: Path) -> None:
        self.runtime = runtime
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(HOST),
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
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read().decode("utf-8"))

    def stop(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


@unittest.skip("legacy .agenttransfer / receive 入口已在第二十九阶段取消")
class HostRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        for path in (PRIMARY, SECOND, A_REPO, A_HANDOFF, B_REPO, BASELINE):
            if not path.exists():
                raise unittest.SkipTest(f"缺少回归输入: {path}")
        cls.temp = Path(tempfile.mkdtemp(prefix="agenttransfer-phase6-"))
        cls.host = HostProcess(cls.temp / "runtime")
        cls.repo = cls.temp / "repo"
        clone = subprocess.run(
            ["git", "clone", "-q", "--no-local", str(B_REPO), str(cls.repo)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if clone.returncode != 0:
            raise RuntimeError(clone.stderr)
        for key, value in (("user.email", "phase6@example.com"), ("user.name", "Phase 6")):
            git(cls.repo, "config", key, value)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.host.stop()
        shutil.rmtree(cls.temp, ignore_errors=True)

    def test_01_health_and_bundles(self) -> None:
        health = self.host.call("health", None, "GET")
        self.assertTrue(health["ok"])
        self.assertEqual(health["data"]["app_version"], "0.5.0")
        self.assertTrue(health["data"]["trae"] or health["data"]["baseline"])
        first = self.host.call("bundle/open", {"path": str(PRIMARY)})
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["data"]["summary"]["handoff_id"], "lab-booking-handoff-v0-phase2")
        self.assertEqual(len(first["data"]["files"]), 9)
        second = self.host.call("bundle/open", {"path": str(SECOND)})
        self.assertTrue(second["ok"], second)
        self.assertEqual(second["data"]["summary"]["handoff_id"], "lab-booking-trae-to-trae-v0-phase3")
        self.assertNotEqual(
            first["data"]["summary"]["sha256"], second["data"]["summary"]["sha256"]
        )

    def test_02_receive_apply_continue_and_gates(self) -> None:
        self.assertTrue(self.host.call("bundle/open", {"path": str(PRIMARY)})["ok"])
        root = self.temp / "workspaces"
        plan = self.host.call("receive/plan", {"repo": str(self.repo), "workspace_root": str(root)})
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["data"]["decision"], "worktree")
        self.assertTrue(plan["data"]["can_apply"])
        applied = self.host.call("receive/apply", {"plan_id": plan["data"]["plan_id"]})
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["data"]["status"], "success")
        report = applied["data"]["report"]
        self.assertEqual(report["result"], "success")
        workspace = Path(report["next"]["open_directory"])
        self.assertTrue(workspace.is_dir())
        self.assertTrue(Path(report["next"]["instruction_file"]).is_file())

        again = self.host.call("receive/plan", {"repo": str(self.repo), "workspace_root": str(root)})
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["data"]["decision"], "existing_progress")
        continued = self.host.call("receive/continue", {"plan_id": again["data"]["plan_id"]})
        self.assertTrue(continued["ok"], continued)
        self.assertEqual(continued["data"]["status"], "continued")
        self.assertTrue(continued["data"]["report"]["repeat"])

        check = self.host.call("accept/workspace", {})
        self.assertTrue(check["ok"], check)
        # The restored scene still has A's two failing conflict tests; the gate
        # must really run them and report the failure, not pass on file presence.
        self.assertFalse(check["data"]["passed"], check["data"]["output_tail"])
        names = {item["name"]: item for item in check["data"]["record"]["checks"]}
        self.assertEqual(names["tests:full-suite"]["result"], "fail")
        self.assertEqual(names["tests:full-suite"]["tests"], "executed")
        self.assertEqual(names["hash:tests/test_booking_conflict.py"]["result"], "pass")

        git(workspace, "add", "-A")
        commit = git(workspace, "-c", "user.email=phase6@example.com", "-c", "user.name=Phase 6",
                     "commit", "-q", "-m", "test: phase6 takeover")
        self.assertEqual(commit.returncode, 0, commit.stderr)
        head = git(workspace, "rev-parse", "HEAD").stdout.strip()
        first = self.host.call("accept/first-commit", {"commit": head})
        self.assertTrue(first["ok"], first)
        self.assertFalse(first["data"]["passed"], first["data"]["output_tail"])
        record = first["data"]["record"]
        self.assertEqual(record["check_type"], "first-commit")
        self.assertEqual(record["tested_sha"], head)
        self.assertEqual(record["actual_parents"], [record["expected_parent"]])
        checks = {item["name"]: item for item in record["checks"]}
        self.assertEqual(checks["commit:parent-is-baseline"]["result"], "pass")
        self.assertEqual(checks["commit:allowed-paths"]["result"], "pass")
        self.assertEqual(checks["tests:full-suite"]["result"], "fail")

        repeat = self.host.call("receive/plan", {"repo": str(self.repo), "workspace_root": str(root)})
        self.assertTrue(repeat["ok"], repeat)
        self.assertEqual(repeat["data"]["decision"], "existing_progress")
        self.assertEqual(repeat["data"]["progress"]["head"], head)
        self.assertGreaterEqual(repeat["data"]["progress"]["commits_ahead"], 1)

    def test_03_failures_do_not_destroy(self) -> None:
        self.assertTrue(self.host.call("bundle/open", {"path": str(PRIMARY)})["ok"])

        corrupt = self.temp / "corrupt.agenttransfer"
        corrupt.write_bytes(b"not a zip")
        bad = self.host.call("bundle/open", {"path": str(corrupt)})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"]["code"], "backend_rejected")

        wrong = self.temp / "wrong-repo"
        wrong.mkdir()
        (wrong / "readme.txt").write_text("other\n", encoding="utf-8")
        git(wrong, "init", "-q")
        git(wrong, "add", ".")
        git(wrong, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "-m", "other")
        plan = self.host.call("receive/plan", {"repo": str(wrong), "workspace_root": str(self.temp / "wrong-root")})
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["data"]["decision"], "wrong_repository")
        self.assertFalse(plan["data"]["can_apply"])

        conflict_root = self.temp / "conflict-root"
        target = conflict_root / "lab-booking-handoff-v0-phase2"
        target.mkdir(parents=True)
        keep = target / "important.txt"
        keep.write_text("keep\n", encoding="utf-8")
        blocked = self.host.call("receive/plan", {"repo": str(self.repo), "workspace_root": str(conflict_root)})
        self.assertTrue(blocked["ok"], blocked)
        self.assertEqual(blocked["data"]["decision"], "blocked_existing")
        refused = self.host.call("receive/apply", {"plan_id": blocked["data"]["plan_id"]})
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error"]["code"], "not_applicable")
        self.assertEqual(keep.read_text(encoding="utf-8").strip(), "keep")

        copy = self.temp / "bundle-copy.agenttransfer"
        shutil.copy2(PRIMARY, copy)
        self.assertTrue(self.host.call("bundle/open", {"path": str(copy)})["ok"])
        with copy.open("ab") as handle:
            handle.write(b"x")
        changed = self.host.call("receive/plan", {"repo": str(self.repo), "workspace_root": str(self.temp / "changed")})
        self.assertFalse(changed["ok"])
        self.assertEqual(changed["error"]["code"], "bundle_changed")

    def test_04_send_preview_export_and_reopen(self) -> None:
        preview = self.host.call("send/preview", {"repo": str(A_REPO), "handoff": str(A_HANDOFF)})
        self.assertTrue(preview["ok"], preview)
        self.assertEqual(preview["data"]["status"], "preview")
        fingerprint = preview["data"]["preview"]["snapshot"]["fingerprint"]
        target = self.temp / "中文 目录" / "实验室 预约 导出.agenttransfer"
        exported = self.host.call(
            "send/export",
            {"preview_id": preview["data"]["preview_id"], "target": str(target)},
        )
        self.assertTrue(exported["ok"], exported)
        self.assertEqual(exported["data"]["status"], "exported")
        self.assertEqual(exported["data"]["info"]["snapshot_fingerprint"], fingerprint)
        self.assertTrue(target.is_file())
        reopened = self.host.call("bundle/open", {"path": str(target)})
        self.assertTrue(reopened["ok"], reopened)
        self.assertEqual(reopened["data"]["summary"]["snapshot_fingerprint"], fingerprint)

    def test_05_concurrent_apply_is_single_flight(self) -> None:
        self.assertTrue(self.host.call("bundle/open", {"path": str(PRIMARY)})["ok"])
        plan = self.host.call(
            "receive/plan",
            {"repo": str(self.repo), "workspace_root": str(self.temp / "concurrent")},
        )
        self.assertTrue(plan["ok"], plan)
        results: dict[str, dict] = {}

        def worker(name: str) -> None:
            results[name] = self.host.call("receive/apply", {"plan_id": plan["data"]["plan_id"]})

        threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ["a", "b"])
        successes = [item for item in results.values() if item["ok"]]
        busy = [item for item in results.values() if not item["ok"] and item["error"]["code"] == "busy"]
        self.assertEqual(len(successes), 1, results)
        self.assertEqual(len(busy), 1, results)

    def test_06_guard_run(self) -> None:
        self.assertTrue(self.host.call("bundle/open", {"path": str(PRIMARY)})["ok"])
        plan = self.host.call(
            "receive/plan",
            {"repo": str(self.repo), "workspace_root": str(self.temp / "guard-workspaces")},
        )
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["data"]["decision"], "worktree")
        applied = self.host.call("receive/apply", {"plan_id": plan["data"]["plan_id"]})
        self.assertTrue(applied["ok"], applied)
        self.assertEqual(applied["data"]["status"], "success")
        report = applied["data"]["report"]
        workspace = Path(report["next"]["open_directory"])
        summary = applied["data"]["guard"]
        self.assertTrue(summary["compiled"], summary)
        self.assertIn(summary["status"], ("manual_only", "hook_installed"))
        self.assertGreaterEqual(summary["command_check_count"], 1)
        self.assertEqual(
            summary["latest"]["command_checks_skipped"],
            summary["command_check_count"],
        )

        report_path = Path(applied["data"]["report_path"])
        stored = json.loads(report_path.read_text(encoding="utf-8"))
        guard_dir = Path(report["materials"]["path"]) / "guard"
        self.assertEqual(
            stored["guard"]["guard_path"],
            str(guard_dir / "guard.json"),
        )
        host_report = guard_dir / "host-report.json"
        sentinel = json.dumps({"sentinel": True})
        host_report.write_text(sentinel, encoding="utf-8")
        sentinel_mtime = host_report.stat().st_mtime_ns
        logs_before = sorted((self.temp / "runtime" / "logs").glob("guard-*.log"))

        denied = self.host.call("guard/run", {"run_commands": True})
        self.assertFalse(denied["ok"], denied)
        self.assertEqual(denied["error"]["code"], "confirm_required")
        self.assertEqual(host_report.read_text(encoding="utf-8"), sentinel)
        self.assertEqual(host_report.stat().st_mtime_ns, sentinel_mtime)
        self.assertEqual(sorted((self.temp / "runtime" / "logs").glob("guard-*.log")), logs_before)
        health = self.host.call("health", None, "GET")
        self.assertFalse(health["data"]["busy"])

        injected = self.host.call(
            "guard/run",
            {"run_commands": False, "guard_path": str(self.temp / "evil.json")},
        )
        self.assertFalse(injected["ok"], injected)
        self.assertEqual(injected["error"]["code"], "bad_request")
        self.assertEqual(host_report.read_text(encoding="utf-8"), sentinel)
        self.assertEqual(host_report.stat().st_mtime_ns, sentinel_mtime)

        bad_body = self.host.call("guard/run", ["not-a-dict"])
        self.assertFalse(bad_body["ok"], bad_body)
        self.assertEqual(bad_body["error"]["code"], "bad_request")

        static = self.host.call("guard/run", {"run_commands": False})
        self.assertTrue(static["ok"], static)
        self.assertIn(static["data"]["status"], ("pass", "fail"))
        self.assertTrue(Path(static["data"]["report_path"]).is_file())
        latest = static["data"]["guard"]["latest"]
        self.assertEqual(latest["commands_run_by"], "hook_skipped")
        self.assertFalse(latest["commands_ran"])
        self.assertEqual(latest["result"], static["data"]["status"])
        self.assertTrue(latest["skipped_checks"], latest)

        protected = workspace / "tests" / "test_booking_limits.py"
        protected.write_text(
            protected.read_text(encoding="utf-8") + "\n# guard regression\n",
            encoding="utf-8",
        )
        failed = self.host.call("guard/run", {"run_commands": False})
        self.assertTrue(failed["ok"], failed)
        self.assertEqual(failed["data"]["status"], "fail")
        latest = failed["data"]["guard"]["latest"]
        self.assertEqual(latest["result"], "fail")
        self.assertTrue(latest["failed_checks"], latest)
        self.assertTrue(
            any(item["check_id"] and item["rule_refs"] for item in latest["failed_checks"]),
            latest,
        )

        hook_report = guard_dir / "hook-report.json"
        hook_doc = json.loads(host_report.read_text(encoding="utf-8"))
        hook_doc["generated_at"] = "2999-01-01T00:00:00+08:00"
        hook_doc["commands_run_by"] = "hook_skipped"
        hook_report.write_text(json.dumps(hook_doc, ensure_ascii=False), encoding="utf-8")
        hooked = self.host.call("receive/state", {})
        self.assertTrue(hooked["ok"], hooked)
        self.assertEqual(hooked["data"]["guard"]["latest"]["source"], "hook")
        hook_report.unlink()

        wrong = json.loads(host_report.read_text(encoding="utf-8"))
        wrong["handoff_id"] = "wrong-handoff"
        host_report.write_text(json.dumps(wrong, ensure_ascii=False), encoding="utf-8")
        state = self.host.call("receive/state", {})
        self.assertTrue(state["ok"], state)
        self.assertIn(state["data"]["guard"]["latest"]["source"], ("initial", "hook"))
        self.assertTrue(state["data"]["guard"]["latest"]["ignored"])
        self.assertEqual(state["data"]["report"]["handoff_id"], report["handoff_id"])

        initial_report = guard_dir / "initial-report.json"
        if initial_report.is_file():
            initial_report.unlink()
        broken = self.host.call("receive/state", {})
        self.assertTrue(broken["ok"], broken)
        self.assertEqual(broken["data"]["guard"]["latest"]["result"], "error")
        self.assertTrue(broken["data"]["report"]["handoff_id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
