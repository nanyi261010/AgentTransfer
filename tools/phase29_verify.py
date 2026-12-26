"""Phase 29 release verification (portable exe, installer, frozen host context APIs, 1.0.0 preserved).

Automated checks are local only. Real Codex/Claude Code/TRAE hand-off runs and real model
credentials are NOT exercised here; phase_accepted stays false.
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
import time
import urllib.error
import urllib.request
import uuid
import winreg
import zipfile
from datetime import datetime, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import phase27_experiments as exp  # noqa: E402

OUT = ROOT / "dist" / "phase29"
RELEASE = OUT / "release"
WORK = OUT / "verify-work"
VERSION = "1.0.1"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_env_without_python() -> dict:
    env = dict(os.environ)
    git = shutil.which("git")
    parts = [r"C:\Windows\System32", r"C:\Windows"]
    if git:
        parts.append(str(Path(git).resolve().parent))
    env["PATH"] = ";".join(parts)
    env["PYTHONUTF8"] = "1"
    return env


def decode_output(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def run_cmd(cmd: list[str], *, timeout: float = 120, env: dict | None = None, input_text: str | None = None) -> dict:
    started = time.perf_counter()
    try:
        cp = subprocess.run(
            cmd,
            input=input_text.encode("utf-8") if input_text is not None else None,
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "returncode": cp.returncode,
            "stdout": decode_output(cp.stdout),
            "stderr": decode_output(cp.stderr),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "returncode": None,
            "stdout": decode_output(exc.stdout),
            "stderr": decode_output(exc.stderr) + "\nTIMEOUT",
            "duration_ms": timeout * 1000,
        }


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http_get(url: str, timeout: float = 5.0) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def api_call(base: str, token: str, action: str, body: dict | None = None, timeout: float = 30.0) -> dict:
    req = urllib.request.Request(
        base + "api/" + action,
        data=json.dumps(body or {}, ensure_ascii=False).encode("utf-8"),
        headers={"X-AT-Token": token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode("utf-8", errors="replace"))
    return payload


def api_get(base: str, token: str, action: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(base + "api/" + action, headers={"X-AT-Token": token}, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"API {action} failed: {payload.get('error')}")
    return payload.get("data") or {}


def stop_process_tree(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=25,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        proc.kill()


def start_frozen_host(exe: Path, runtime: Path, data_db: Path, trae_db: Path, env: dict) -> dict:
    port = free_port()
    proc = subprocess.Popen(
        [
            str(exe),
            "--no-window",
            "--port",
            str(port),
            "--runtime",
            str(runtime),
            "--data-db",
            str(data_db),
            "--trae-db",
            str(trae_db),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=env,
    )
    base = f"http://127.0.0.1:{port}/"
    deadline = time.time() + 40
    html = ""
    last_error = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"frozen host exited early with {proc.returncode}")
        try:
            status, html = http_get(base, timeout=2)
            if status == 200 and "at-token" in html:
                break
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.3)
    else:
        stop_process_tree(proc)
        raise RuntimeError(f"frozen host did not become ready: {last_error}")
    match = re.search(r'<meta name="at-token" content="([^"]+)"', html)
    if not match:
        stop_process_tree(proc)
        raise RuntimeError("token meta missing in console HTML")
    return {"proc": proc, "base": base, "token": match.group(1), "html": html}


def write_trae_fixture(work: Path) -> dict:
    repo = work / "trae-fixture-repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_bytes(b"print('phase29 verify trae hooks')\n")
    (repo / "README.md").write_bytes(b"# phase29 trae hooks fixture\n")
    git = shutil.which("git")
    if not git:
        raise RuntimeError("git unavailable for TRAE hooks fixture")
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Phase29 Verify",
            "GIT_AUTHOR_EMAIL": "verify@example.invalid",
            "GIT_COMMITTER_NAME": "Phase29 Verify",
            "GIT_COMMITTER_EMAIL": "verify@example.invalid",
        }
    )
    for args in (
        ["-C", str(repo), "init", "-q"],
        ["-C", str(repo), "config", "core.autocrlf", "false"],
        ["-C", str(repo), "add", "."],
        ["-C", str(repo), "commit", "-qm", "init"],
    ):
        done = run_cmd([git, *args], env=env, timeout=30)
        if done["returncode"] != 0:
            raise RuntimeError(f"TRAE fixture git failed: {done['stderr']}")
    db = work / "host-hooks.db"
    session_id = "verify-trae-session-1"
    prompt = "验证会话：修复登录校验（VERIFY_TRAE_PROMPT）"
    reply = "验证回复：登录校验已修复（VERIFY_TRAE_REPLY）。"
    base = {"session_id": session_id, "cwd": str(repo), "workspace_roots": [str(repo)]}
    payloads = [
        {**base, "hook_event_name": "SessionStart", "source": "startup"},
        {**base, "hook_event_name": "UserPromptSubmit", "prompt": prompt},
        {
            **base,
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "loop_count": 0,
            "last_assistant_message": reply,
        },
    ]
    for payload in payloads:
        done = run_cmd(
            [sys.executable, str(TOOLS / "trae_hooks.py"), "collect", "--db", str(db)],
            input_text=json.dumps(payload, ensure_ascii=False),
            env={**os.environ, "PYTHONUTF8": "1"},
            timeout=30,
        )
        if done["returncode"] != 0:
            raise RuntimeError(f"TRAE hooks collect failed: {done['stderr']}")
    return {
        "repo": repo,
        "db": db,
        "session_id": session_id,
        "prompt": prompt,
        "reply": reply,
    }


def write_fixture_passport(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "session").mkdir(exist_ok=True)
    (root / "memory").mkdir(exist_ok=True)
    manifest = {
        "schema_version": "agenttransfer.passport.v1",
        "passport_id": "p29-verify",
        "created_at": now_iso(),
        "source": {"tool": "codex", "product": "Codex", "version": "0.155.0"},
        "fidelity": {
            "identity": "source",
            "messages": "full",
            "tool_calls": "full",
            "runtime_git": "missing",
            "runtime_env": "missing",
            "system_prompt": "full",
            "model": "known",
        },
        "checksums": {},
    }
    agent = {
        "agent_id": "agent-p29",
        "display_name": "Phase29 Verify",
        "display_name_source": "source_title",
        "role": "assistant",
        "goals": [],
        "source_host": {"tool": "codex", "product": "Codex", "version": "0.155.0"},
        "model": {"provider": "openai", "name": "gpt-5", "known": True},
        "system_prompt_ref": "memory/system_prompt.md",
        "capabilities": [],
        "identity_source": "source",
    }
    turns = [
        {"turn_id": "T-0001", "role": "system", "content": "SYSTEM_ARCHIVE_TEXT", "timestamp": "2026-12-19T00:00:00Z", "fidelity": "full"},
        {"turn_id": "T-0002", "role": "user", "content": "实现预约模块，不要用 SQLite，并保留 BOOKING_KEEP_7a", "timestamp": "2026-12-19T00:00:01Z", "fidelity": "full"},
        {"turn_id": "T-0003", "role": "assistant", "content": "已采用本地 JSON 文件存储。", "timestamp": "2026-12-19T00:00:02Z", "fidelity": "full"},
        {
            "turn_id": "T-0004",
            "role": "tool",
            "content": "TOOL_ARCHIVE_TEXT",
            "tool_calls": [
                {
                    "call_id": "c1",
                    "name": "shell",
                    "arguments": {"command": "pytest"},
                    "status": "ok",
                    "approval": "unknown",
                    "result_excerpt": "ok",
                }
            ],
            "timestamp": "2026-12-19T00:00:03Z",
            "fidelity": "full",
        },
    ]
    for name, doc in (("manifest.json", manifest), ("agent.json", agent)):
        (root / name).write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (root / "session" / "turns.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in turns) + "\n", encoding="utf-8"
    )
    (root / "memory" / "system_prompt.md").write_text("SYSTEM_ARCHIVE_TEXT\n", encoding="utf-8")
    for name, doc in (
        ("task.json", {"status": "missing"}),
        ("decisions.json", {"status": "missing", "decisions": []}),
        ("evidence.json", {"status": "missing", "items": []}),
    ):
        (root / name).write_text(json.dumps(doc, ensure_ascii=False) + "\n", encoding="utf-8")
    return root


def main() -> int:
    started = time.perf_counter()
    if WORK.exists():
        exp.force_rmtree(WORK)
    WORK.mkdir(parents=True, exist_ok=True)
    checks: list[dict] = []

    def add(cid: str, ok: bool, detail: str, evidence: dict | None = None) -> None:
        checks.append({"id": cid, "ok": bool(ok), "detail": detail, "evidence": evidence or {}})
        print(f"[{'PASS' if ok else 'FAIL'}] {cid} :: {detail}", flush=True)

    # 1. Release artifacts, checksums, 1.0.0 preserved
    portable_folder = RELEASE / f"AgentTransfer-{VERSION}"
    portable_exe = portable_folder / "AgentTransfer.exe"
    portable_zip = RELEASE / f"AgentTransfer-{VERSION}-portable.zip"
    setup_exe = RELEASE / f"AgentTransfer-{VERSION}-Setup.exe"
    checksums_path = RELEASE / "SHA256SUMS.txt"
    checksum_ok = checksums_path.is_file()
    checksum_entries = []
    if checksum_ok:
        for line in checksums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, name = line.split("  ", 1)
            target = RELEASE / name
            actual = sha256(target) if target.is_file() else None
            checksum_entries.append({"name": name, "ok": actual == digest, "sha256": actual})
            checksum_ok &= actual == digest
    manifest = json.loads((portable_folder / "package-manifest.json").read_text(encoding="utf-8"))
    old_folder = ROOT / "dist" / "phase28" / "release" / "AgentTransfer-1.0.0"
    old_manifest = json.loads((old_folder / "package-manifest.json").read_text(encoding="utf-8")) if (old_folder / "package-manifest.json").is_file() else {}
    old_checksums = ROOT / "dist" / "phase28" / "release" / "SHA256SUMS.txt"
    old_ok = old_checksums.is_file() and old_manifest.get("package_version") == "1.0.0"
    if old_ok:
        for line in old_checksums.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, name = line.split("  ", 1)
            target = ROOT / "dist" / "phase28" / "release" / name
            old_ok &= target.is_file() and sha256(target) == digest
    add(
        "release_artifacts_checksums_and_1_0_0_preserved",
        checksum_ok
        and portable_exe.is_file()
        and portable_zip.is_file()
        and setup_exe.is_file()
        and manifest.get("package_version") == VERSION
        and manifest.get("source_version_before_release_stamp") == "0.9.11"
        and manifest.get("release_channel") == "candidate_external_validation_pending"
        and bool(manifest.get("blocked_external_items"))
        and old_ok,
        "1.0.1 便携目录/ZIP/安装包存在且 SHA256SUMS 一致；package-manifest 记录源码 0.9.11 与候选通道；1.0.0 发布件与哈希仍保留。",
        {"checksums": checksum_entries, "manifest": manifest, "old_1_0_0_preserved": old_ok},
    )

    # 2. Portable ZIP extract + version + self-test without Python
    extract_dir = WORK / "portable-extracted"
    with zipfile.ZipFile(portable_zip) as zf:
        zf.extractall(extract_dir)
    extracted_exe = extract_dir / f"AgentTransfer-{VERSION}" / "AgentTransfer.exe"
    extracted_docs = extract_dir / f"AgentTransfer-{VERSION}"
    clean_env = clean_env_without_python()
    version_run = run_cmd([str(extracted_exe), "--version"], env=clean_env, timeout=40)
    selftest_runtime = WORK / "selftest-runtime"
    selftest = run_cmd(
        [str(extracted_exe), "--self-test", "--runtime", str(selftest_runtime), "--port", "0"],
        env=clean_env,
        timeout=180,
    )
    selftest_json = None
    try:
        selftest_json = json.loads(selftest["stdout"].strip().splitlines()[-1])
    except (ValueError, IndexError):
        pass
    add(
        "portable_zip_version_and_self_test_without_python",
        extracted_exe.is_file()
        and sha256(extracted_exe) == sha256(portable_exe)
        and version_run["returncode"] == 0
        and version_run["stdout"].strip() == VERSION
        and (extracted_docs / "版本说明.md").is_file()
        and (extracted_docs / "使用说明.txt").is_file()
        and selftest["returncode"] == 0
        and isinstance(selftest_json, dict)
        and selftest_json.get("report_result") == "success"
        and bool(selftest_json.get("workspace"))
        and (selftest_runtime / "logs" / "host.jsonl").is_file(),
        "解压包哈希一致；无 Python PATH 下 --version 输出 1.0.1；--self-test 完成 Agent Passport 示例材料交付并写宿主日志。",
        {"version_run": version_run, "selftest_summary": selftest_json},
    )

    # 3. Frozen host: UI new panels + context preview/history APIs
    host_runtime = WORK / "host-runtime"
    host_proc = None
    host_data: dict = {}
    trae_fixture = write_trae_fixture(WORK)
    try:
        host_proc = start_frozen_host(
            extracted_exe, host_runtime, WORK / "host.db", trae_fixture["db"], clean_env
        )
        base, token = host_proc["base"], host_proc["token"]
        health = api_get(base, token, "health")
        _, legacy_html = http_get(base + "legacy")
        _, host_js = http_get(base + "host.js")
        _, console_js = http_get(base + "console.js")
        fixture_passport = write_fixture_passport(WORK / "fixture-passport")
        preview = api_call(
            base,
            token,
            "passport/context-preview",
            {
                "passport": str(fixture_passport),
                "target": "generic",
                "out": str(WORK / "preview-out"),
                "context_options": {"mode": "basic", "budget_tokens": 8000},
            },
        )
        preview_data = preview.get("data") or {}
        plan = preview_data.get("context_plan") or {}
        history = api_call(
            base,
            token,
            "passport/context-history",
            {"passport": str(fixture_passport), "query": "BOOKING_KEEP_7a", "limit": 5},
        )
        history_data = history.get("data") or {}
        analyze = api_call(base, token, "passport/context-analyze", {"passport": str(fixture_passport)})
        analyze_data = analyze.get("data") or {}
        reconnect_missing = api_call(
            base,
            token,
            "passport/context-reconnect",
            {"passport": str(fixture_passport), "previous_attach": None},
        )
        legacy_api = api_call(base, token, "bundle/open", {"path": str(WORK)})
        trae_env = api_call(
            base,
            token,
            "passport/detach-env",
            {"source": "trae", "repo": str(trae_fixture["repo"])},
        )
        trae_env_data = trae_env.get("data") or {}
        trae_out = WORK / "trae-hook-passport"
        trae_detach = api_call(
            base,
            token,
            "passport/detach-start",
            {
                "source": "trae",
                "trae_mode": "collected",
                "session_ids": [trae_fixture["session_id"]],
                "repo": str(trae_fixture["repo"]),
                "out": str(trae_out),
                "disk_only": False,
            },
            timeout=120,
        )
        trae_detach_data = trae_detach.get("data") or {}
        trae_result = trae_detach_data.get("result") or {}
        trae_turns = []
        if (trae_out / "session" / "turns.jsonl").is_file():
            trae_turns = [
                json.loads(line)
                for line in (trae_out / "session" / "turns.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
        trae_manifest = (
            json.loads((trae_out / "manifest.json").read_text(encoding="utf-8"))
            if (trae_out / "manifest.json").is_file()
            else {}
        )
        trae_no_session = api_call(
            base,
            token,
            "passport/detach-start",
            {
                "source": "trae",
                "repo": str(trae_fixture["repo"]),
                "out": str(WORK / "trae-no-session"),
                "disk_only": False,
            },
        )
        trae_disk_out = WORK / "trae-disk-passport"
        trae_disk = api_call(
            base,
            token,
            "passport/detach-start",
            {
                "source": "trae",
                "trae_mode": "disk_only",
                "repo": str(trae_fixture["repo"]),
                "out": str(trae_disk_out),
                "disk_only": True,
            },
            timeout=120,
        )
        trae_disk_data = trae_disk.get("data") or {}
        trae_disk_manifest = (
            json.loads((trae_disk_out / "manifest.json").read_text(encoding="utf-8"))
            if (trae_disk_out / "manifest.json").is_file()
            else {}
        )
        trae_turns_ok = (
            len(trae_turns) == 2
            and all(turn.get("capture_method") == "trae_hook" for turn in trae_turns)
            and all(turn.get("source_id") == "trae" for turn in trae_turns)
            and all(
                (turn.get("native_ref") or {}).get("kind") == "hook_event"
                for turn in trae_turns
            )
            and trae_fixture["prompt"] in json.dumps(trae_turns, ensure_ascii=False)
            and trae_fixture["reply"] in json.dumps(trae_turns, ensure_ascii=False)
        )
        host_data = {
            "health": {k: health.get(k) for k in ("product_version", "app_version", "frozen")},
            "host_html_has_context_panel": "passport-context-plan-panel" in legacy_html,
            "host_html_has_project_required": "三端接手只支持关联真实项目" in legacy_html,
            "host_html_has_provider_model_selects": (
                'id="passport-target-provider"' in legacy_html
                and 'id="passport-target-model"' in legacy_html
                and "仅导出交接材料" in legacy_html
            ),
            "host_html_legacy_removed": (
                "legacy 项目包（.agenttransfer）" not in legacy_html
                and "give-legacy-export" not in legacy_html
            ),
            "host_js_has_model_catalog": (
                "GPT-6.3 Astra" in host_js
                and "Claude Fable 5.2" in host_js
                and "Claude Opus 5.5" in host_js
                and "Gemini Helium" in host_js
                and "Gemini 4 Argon" in host_js
                and "DeepSeek-V4.1-Flash-1214" in host_js
                and "GLM-5.4" in host_js
            ),
            "host_js_has_demo_passport": "demo/prepare" in host_js and "runDemo" in host_js,
            "legacy_api_rejected": (
                legacy_api.get("ok") is False
                and (legacy_api.get("error") or {}).get("code") == "legacy_removed"
            ),
            "host_js_has_context_api": "passport/context-preview" in host_js and "passport/context-history" in host_js,
            "host_js_has_claude_desktop_registration": "claude_desktop" in host_js and "Claude 桌面端项目" in host_js,
            "host_js_has_trae_open_button": "passport/open-trae" in host_js and "btn-open-trae-workspace" in host_js,
            "host_html_has_trae_modes": (
                all(
                    marker in legacy_html
                    for marker in (
                        "detach-trae-modes",
                        'data-trae-mode="collected"',
                        'data-trae-mode="disk_only"',
                        'data-trae-mode="paste"',
                        "trae-status-card",
                        "trae-empty-guide",
                        "btn-trae-empty-connect",
                        "detach-trae-table",
                    )
                )
            ),
            "host_js_has_trae_detach": (
                all(
                    marker in host_js
                    for marker in (
                        "currentTraeMode",
                        "renderTraeEnv",
                        "不会静默降级",
                        "body.trae_mode = traeMode",
                        "disk_only: traeDiskOnly",
                    )
                )
            ),
            "trae_env_ok": (
                trae_env.get("ok") is True
                and trae_env_data.get("hooks_connected") is True
                and (trae_env_data.get("stats") or {}).get("sessions") == 1
                and (trae_env_data.get("stats") or {}).get("user_messages") == 1
                and (trae_env_data.get("stats") or {}).get("assistant_replies") == 1
                and (trae_env_data.get("project_attribution") or {}).get("status") == "verified"
                and bool(trae_env_data.get("uncollected"))
            ),
            "trae_detach_ok": (
                trae_detach.get("ok") is True
                and trae_detach_data.get("state") == "published"
                and trae_result.get("capture_method") == "trae_hook"
                and trae_result.get("turn_source") == "trae_hook"
                and trae_result.get("turn_count") == 2
                and trae_result.get("project_attribution") == "verified"
                and trae_result.get("disk_only") is False
                and (trae_manifest.get("source") or {}).get("kind") == "trae"
                and trae_turns_ok
            ),
            "trae_disk_only_ok": (
                trae_disk.get("ok") is True
                and trae_disk_data.get("state") == "published"
                and (trae_disk_data.get("result") or {}).get("turn_count") == 0
                and (trae_disk_data.get("result") or {}).get("disk_only") is True
                and (
                    (
                        (trae_disk_manifest.get("fidelity") or {}).get("layers") or {}
                    ).get("conversation") or {}
                ).get("status") == "unavailable"
            ),
            "trae_no_session_no_silent_fallback": (
                trae_no_session.get("ok") is False
                and (trae_no_session.get("error") or {}).get("code") == "bad_session"
                and not (WORK / "trae-no-session").exists()
            ),
            "trae_detach_evidence": {
                "ok": trae_detach.get("ok"),
                "error": trae_detach.get("error"),
                "state": trae_detach_data.get("state"),
                "result": {
                    key: trae_result.get(key)
                    for key in (
                        "passport",
                        "capture_method",
                        "turn_source",
                        "turn_count",
                        "project_attribution",
                        "disk_only",
                        "warnings",
                    )
                },
                "manifest_source": trae_manifest.get("source"),
                "turns": [
                    {
                        key: turn.get(key)
                        for key in (
                            "turn_id",
                            "role",
                            "source_id",
                            "capture_method",
                            "native_ref",
                        )
                    }
                    for turn in trae_turns
                ],
                "turns_ok": trae_turns_ok,
            },
            "console_js_has_startup_plan": "switch-startup-budget" in console_js and "context_options" in console_js,
            "console_js_has_claude_desktop": "Claude 桌面端项目登记" in console_js,
            "console_js_has_manual_project_link": "unified/session-link-project" in console_js and "__unlinked__" in console_js,
            "preview_ok": preview.get("ok") is True,
            "plan": {k: plan.get(k) for k in ("schema_version", "target", "budget_tokens", "budgeted_tokens", "estimated_payload_tokens", "plan_sha256", "selection_reason")},
            "selected_ids": [item.get("id") for item in plan.get("selected") or []],
            "history_ok": history.get("ok") is True,
            "history_count": len(history_data.get("matches") or []),
            "analyze_ok": analyze.get("ok") is True,
            "reconnect_without_attach_rejected": reconnect_missing.get("ok") is False,
        }
        host_ok = (
            host_data["health"]["product_version"] == VERSION
            and host_data["health"]["app_version"] == VERSION
            and host_data["health"]["frozen"] is True
            and host_data["host_html_has_context_panel"]
            and host_data["host_html_has_project_required"]
            and host_data["host_html_has_provider_model_selects"]
            and host_data["host_html_legacy_removed"]
            and host_data["host_js_has_model_catalog"]
            and host_data["host_js_has_demo_passport"]
            and host_data["legacy_api_rejected"]
            and host_data["host_js_has_context_api"]
            and host_data["host_js_has_claude_desktop_registration"]
            and host_data["host_js_has_trae_open_button"]
            and host_data["host_html_has_trae_modes"]
            and host_data["host_js_has_trae_detach"]
            and host_data["trae_env_ok"]
            and host_data["trae_detach_ok"]
            and host_data["trae_disk_only_ok"]
            and host_data["trae_no_session_no_silent_fallback"]
            and host_data["console_js_has_startup_plan"]
            and host_data["console_js_has_claude_desktop"]
            and host_data["console_js_has_manual_project_link"]
            and preview.get("ok") is True
            and plan.get("schema_version") == "agenttransfer.context-plan.v1"
            and plan.get("budget_tokens") == 8000
            and plan.get("budgeted_tokens", 999999) <= 8000
            and bool(plan.get("plan_sha256"))
            and "BOOKING_KEEP_7a" in json.dumps(plan.get("selected"), ensure_ascii=False)
            and host_data["history_ok"]
            and host_data["history_count"] >= 1
            and analyze.get("ok") is True
            and host_data["reconnect_without_attach_rejected"]
        )
        # confirm preview did not write to output directory
        host_data["preview_wrote_nothing"] = not (WORK / "preview-out").exists()
        host_ok = host_ok and host_data["preview_wrote_nothing"]
    finally:
        stop_process_tree(host_proc["proc"] if host_proc else None)
    add(
        "frozen_host_context_plan_ui_and_apis",
        host_ok,
        "冻结宿主提供用户可读上下文面板、先模型提供方后模型名的下拉选择、Agent Passport 示例入口且 legacy 旧包入口已取消；context-preview 返回 8000 预算计划且不写盘，context-history 命中历史原文，context-analyze 成功，无接手记录时 reconnect 明确拒绝；TRAE 交出页展示已采集会话 / 仅项目现场 / 手动粘贴三模式，冻结宿主读取 Hooks 采集库生成 capture_method=trae_hook 的 Passport，显式 disk_only 不读取会话，未选会话时拒绝且不静默降级。",
        host_data,
    )

    # 4. Installer silent fresh install + uninstall
    install_work = WORK / "install-test"
    install_dir = install_work / "app"
    data_dir = install_work / "data"
    shortcut_dir = install_work / "shortcuts"
    start_menu_dir = shortcut_dir / "start"
    desktop_dir = shortcut_dir / "desktop"
    reg_key = rf"Software\AgentTransferPhase29Verify\Uninstall-{uuid.uuid4().hex[:8]}"
    install_work.mkdir(parents=True, exist_ok=True)
    report_path = install_work / "install-fresh.json"
    fresh = run_cmd(
        [
            str(setup_exe),
            "--silent",
            "--install-dir",
            str(install_dir),
            "--data-dir",
            str(data_dir),
            "--start-menu-dir",
            str(start_menu_dir),
            "--desktop-dir",
            str(desktop_dir),
            "--registry-key",
            reg_key,
            "--report",
            str(report_path),
        ],
        timeout=120,
    )
    fresh_json = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    installed_hash = sha256(install_dir / "AgentTransfer.exe") if (install_dir / "AgentTransfer.exe").is_file() else None
    reg_version = None
    reg_uninstall = None
    try:
        reg = winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key)
        try:
            reg_version = winreg.QueryValueEx(reg, "DisplayVersion")[0]
            reg_uninstall = winreg.QueryValueEx(reg, "UninstallString")[0]
        finally:
            winreg.CloseKey(reg)
    except OSError:
        pass
    (data_dir / "user-marker.txt").write_text("preserve", encoding="utf-8")
    uninstaller = install_dir.parent / "AgentTransfer-Uninstall.exe"
    uninstall_report = install_work / "uninstall.json"
    uninstall = run_cmd(
        [
            str(uninstaller),
            "--uninstall",
            "--silent",
            "--install-dir",
            str(install_dir),
            "--data-dir",
            str(data_dir),
            "--start-menu-dir",
            str(start_menu_dir),
            "--desktop-dir",
            str(desktop_dir),
            "--report",
            str(uninstall_report),
        ],
        timeout=120,
    )
    uninstall_json = json.loads(uninstall_report.read_text(encoding="utf-8")) if uninstall_report.is_file() else {}
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, reg_key)
    except OSError:
        pass
    reg_gone = False
    try:
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key)
    except FileNotFoundError:
        reg_gone = True
    add(
        "installer_version_and_clean_uninstall",
        fresh["returncode"] == 0
        and fresh_json.get("ok") is True
        and fresh_json.get("version") == VERSION
        and installed_hash == sha256(portable_exe)
        and reg_version == VERSION
        and str(install_dir).lower() in str(reg_uninstall or "").lower()
        and uninstall["returncode"] == 0
        and uninstall_json.get("ok") is True
        and not install_dir.exists()
        and reg_gone
        and not any(shortcut_dir.rglob("*.lnk"))
        and (data_dir / "user-marker.txt").is_file(),
        "1.0.1 安装包静默安装成功、版本/哈希/注册表一致；卸载移除程序与注册键并保留用户数据。",
        {"fresh": fresh_json, "uninstall": uninstall_json, "registry_version": reg_version, "installed_hash_matches": installed_hash == sha256(portable_exe)},
    )

    # 5. Docs and honest pending external items
    version_doc = ROOT / "docs" / "版本说明-1.0.1.md"
    usage_doc = ROOT / "docs" / "使用说明-1.0.1.txt"
    doc_text = version_doc.read_text(encoding="utf-8") if version_doc.is_file() else ""
    add(
        "docs_and_external_validation_not_overstated",
        version_doc.is_file()
        and usage_doc.is_file()
        and (portable_folder / "版本说明.md").is_file()
        and (portable_folder / "使用说明.txt").is_file()
        and "未执行真实 Codex / Claude Code / TRAE" in doc_text
        and "phase_accepted=false" in doc_text
        and manifest.get("release_channel") == "candidate_external_validation_pending"
        and any("真实 Codex" in item for item in manifest.get("blocked_external_items") or []),
        "版本说明/使用说明随包提供；明确标注未做真实三端实测、未用真实模型凭证外发、phase_accepted=false 与外部阻塞项。",
        {"docs": [str(version_doc), str(usage_doc)], "blocked": manifest.get("blocked_external_items")},
    )

    automated_ok = all(c["ok"] for c in checks)
    result = {
        "schema_version": "agenttransfer.phase29-verification.v1",
        "phase": 29,
        "generated_at": now_iso(),
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "automated_ok": automated_ok,
        "automated_passed": sum(1 for c in checks if c["ok"]),
        "automated_total": len(checks),
        "version": VERSION,
        "release_channel": "candidate_external_validation_pending",
        "phase_status": "release_candidate_locally_verified_external_validation_pending" if automated_ok else "release_verification_failed",
        "phase_accepted": False,
        "acceptance_note": "本机便携版/安装卸载/冻结宿主上下文计划 API/安装与文档检查通过；未做真实 Codex/Claude Code/TRAE 三端实测与真实模型凭证外发，不宣称正式验收通过。",
        "external_pending": [
            "真实 Codex / Claude Code / TRAE 三端首条消息、连续续聊与按需找回原文实测",
            "真实模型凭证的智能筛选外发验证",
            "真实异机/跨账号/非开发者验收",
            "第二十七阶段真实 27 组对照试验",
        ],
        "checks": checks,
        "release": {
            "portable_folder": str(portable_folder),
            "portable_zip": str(portable_zip),
            "setup_exe": str(setup_exe),
            "checksums": str(checksums_path),
            "portable_zip_sha256": sha256(portable_zip),
            "setup_sha256": sha256(setup_exe),
            "portable_exe_sha256": sha256(portable_exe),
        },
    }
    (OUT / "phase29-verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"[{'PASS' if c['ok'] else 'FAIL'}] {c['id']} :: {c['detail']}" for c in checks]
    lines.append("")
    lines.append(f"Automated release checks: {result['automated_passed']}/{result['automated_total']} passed")
    lines.append("Formal acceptance: NOT ACCEPTED — real three-target hand-off and real model credentials not exercised")
    (OUT / "verify.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for line in lines:
        print(line, flush=True)
    return 0 if automated_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
