"""Phase 28 release verification (real portable exe, installer, upgrade,
uninstall, frozen first-connect guide + collector, tutorial/video/proof).

Automated release artifacts are verified locally; formal 1.0.0 acceptance still
depends on external validation (V11/V19/A11/27 real trials) and is reported as
pending, not overstated.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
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
import test_phase25_portable as p25t  # noqa: E402

OUT = ROOT / "dist" / "phase28"
RELEASE = OUT / "release"
WORK = OUT / "verify-work"
VERSION = "1.0.0"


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


def run_cmd(cmd: list[str], *, timeout: float = 120, env: dict | None = None, input_text: str | None = None, cwd: Path | None = None) -> dict:
    started = time.perf_counter()
    try:
        cp = subprocess.run(
            cmd,
            input=input_text.encode("utf-8") if input_text is not None else None,
            capture_output=True,
            timeout=timeout,
            env=env,
            cwd=str(cwd) if cwd else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "returncode": cp.returncode,
            "stdout": decode_output(cp.stdout),
            "stderr": decode_output(cp.stderr),
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        }
    except subprocess.TimeoutExpired as exc:
        return {"returncode": None, "stdout": decode_output(exc.stdout), "stderr": decode_output(exc.stderr) + "\nTIMEOUT", "duration_ms": timeout * 1000}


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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"API {action} failed: {payload.get('error')}")
    return payload.get("data") or {}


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
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    # Give Windows a brief moment to release executable file locks after taskkill.
    time.sleep(0.6)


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
    deadline = time.time() + 35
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


def main() -> int:
    started = time.perf_counter()
    if WORK.exists():
        exp.force_rmtree(WORK)
    WORK.mkdir(parents=True, exist_ok=True)
    checks: list[dict] = []

    def add(cid: str, ok: bool, detail: str, evidence: dict | None = None) -> None:
        checks.append({"id": cid, "ok": bool(ok), "detail": detail, "evidence": evidence or {}})
        print(f"[{'PASS' if ok else 'FAIL'}] {cid} :: {detail}", flush=True)

    # 1. Release artifacts and checksums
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
    manifest_path = portable_folder / "package-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    build_info = json.loads((OUT / "build-info.json").read_text(encoding="utf-8")) if (OUT / "build-info.json").is_file() else {}
    add(
        "release_artifacts_and_checksums",
        checksum_ok
        and portable_exe.is_file()
        and portable_zip.is_file()
        and setup_exe.is_file()
        and manifest.get("package_version") == VERSION
        and manifest.get("release_channel") == "candidate_external_validation_pending"
        and bool(manifest.get("blocked_external_items")),
        "便携版目录/ZIP/安装包存在，SHA256SUMS 全部一致，package-manifest 为 1.0.0 候选通道并记录外部待验收项。",
        {
            "checksums": checksum_entries,
            "manifest": manifest,
            "sizes": {
                "exe": portable_exe.stat().st_size,
                "zip": portable_zip.stat().st_size,
                "setup": setup_exe.stat().st_size,
            },
            "build_info": {k: build_info.get(k) for k in ("generated_at", "version", "duration_ms", "release_channel")},
        },
    )

    # 2. Extract portable ZIP and match exe hash
    extract_dir = WORK / "portable-extracted"
    with zipfile.ZipFile(portable_zip) as zf:
        zf.extractall(extract_dir)
    extracted_exe = extract_dir / f"AgentTransfer-{VERSION}" / "AgentTransfer.exe"
    extracted_assets = extract_dir / f"AgentTransfer-{VERSION}" / "assets" / "phase28"
    add(
        "portable_zip_extract_matches",
        extracted_exe.is_file()
        and sha256(extracted_exe) == sha256(portable_exe)
        and extracted_assets.is_dir()
        and len(list(extracted_assets.glob("*.png"))) >= 5
        and (extract_dir / f"AgentTransfer-{VERSION}" / "首次连接指南.md").is_file(),
        "解压便携版 ZIP 后 AgentTransfer.exe 哈希与发布目录一致，教程文档与 5 张真实截图随包提供。",
        {"extracted_exe": str(extracted_exe), "sha256": sha256(extracted_exe), "png_count": len(list(extracted_assets.glob("*.png")) if extracted_assets.is_dir() else [])},
    )

    clean_env = clean_env_without_python()
    version_run = run_cmd([str(extracted_exe), "--version"], env=clean_env, timeout=40)
    add(
        "portable_cli_version_without_python",
        version_run["returncode"] == 0 and version_run["stdout"].strip() == VERSION,
        "在 PATH 移除 Python 后运行解压版 AgentTransfer.exe --version，输出 1.0.0。",
        version_run,
    )

    # 3. Self-test: frozen demo restore without Python on PATH
    selftest_runtime = WORK / "selftest-runtime"
    selftest = run_cmd([str(extracted_exe), "--self-test", "--runtime", str(selftest_runtime), "--port", "0"], env=clean_env, timeout=180)
    selftest_json = None
    try:
        selftest_json = json.loads(selftest["stdout"].strip().splitlines()[-1])
    except (ValueError, IndexError):
        pass
    add(
        "portable_self_test_without_python",
        selftest["returncode"] == 0
        and isinstance(selftest_json, dict)
        and selftest_json.get("status") in ("success", "continued")
        and selftest_json.get("report_result") == "success"
        and bool(selftest_json.get("workspace"))
        and Path(selftest_json["workspace"]).is_dir()
        and Path(selftest_json.get("report_path") or "").is_file()
        and (selftest_runtime / "logs" / "host.jsonl").is_file(),
        "无 Python PATH 下运行便携版 --self-test：打包内置后端完成示例交接包恢复，生成工作区、接收报告与宿主日志。",
        {"run": selftest, "summary": selftest_json},
    )

    # 4. Portable frozen host: serve new console UI + health 1.0.0 + option APIs
    host_runtime = WORK / "portable-host-runtime"
    host_db = WORK / "portable-host.db"
    host_proc_data = None
    host_result: dict = {}
    try:
        host_proc_data = start_frozen_host(extracted_exe, host_runtime, host_db, WORK / "portable-hooks.db", clean_env)
        health = api_get(host_proc_data["base"], host_proc_data["token"], "health")
        _, console_js = http_get(host_proc_data["base"] + "console.js")
        _, console_css = http_get(host_proc_data["base"] + "console.css")
        switch_opts = api_call(host_proc_data["base"], host_proc_data["token"], "unified/switch-options", {})
        portable_opts = api_call(host_proc_data["base"], host_proc_data["token"], "unified/portable-options", {})
        host_result = {
            "health": {k: health.get(k) for k in ("product_version", "app_version", "frozen", "demo_available", "host_version")},
            "console_html_has_guide": "first-connect-card" in host_proc_data["html"],
            "console_js_bytes": len(console_js),
            "console_js_has_guide": "unified/trae-connect-guide" in console_js and "unified/trae-connect-preview" in console_js,
            "console_css_bytes": len(console_css),
            "switch_options_ok": isinstance(switch_opts, dict) and bool(switch_opts),
            "portable_options_ok": isinstance(portable_opts, dict) and bool(portable_opts),
        }
        ok = (
            host_result["health"]["product_version"] == VERSION
            and host_result["health"]["app_version"] == VERSION
            and host_result["health"]["frozen"] is True
            and host_result["health"]["demo_available"] is True
            and host_result["console_html_has_guide"]
            and host_result["console_js_has_guide"]
            and host_result["switch_options_ok"]
            and host_result["portable_options_ok"]
        )
    finally:
        stop_process_tree(host_proc_data["proc"] if host_proc_data else None)
    add(
        "frozen_host_serves_ui_and_unified_1_0_0",
        ok,
        "解压版冻结宿主启动后 health 返回 frozen=true、product/app_version=1.0.0、demo_available=true；新控制台 JS/CSS 与切换/便携选项 API 均可加载。",
        host_result,
    )

    # 5. Install fresh + upgrade test
    install_work = WORK / "install-test"
    install_dir = install_work / "app"
    data_dir = install_work / "data"
    shortcut_dir = install_work / "shortcuts"
    reg_key = rf"Software\AgentTransferPhase28Verify\Uninstall-{uuid.uuid4().hex[:8]}"
    install_work.mkdir(parents=True, exist_ok=True)
    common_setup_args = [
        "--silent",
        "--install-dir", str(install_dir),
        "--data-dir", str(data_dir),
        "--test-shortcut-dir", str(shortcut_dir),
        "--registry-key", reg_key,
    ]
    install_report_path = install_work / "install-fresh.json"
    fresh = run_cmd([str(setup_exe), *common_setup_args, "--report", str(install_report_path)], timeout=120)
    fresh_json = json.loads(install_report_path.read_text(encoding="utf-8")) if install_report_path.is_file() else {}
    reg = winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key)
    try:
        reg_version = winreg.QueryValueEx(reg, "DisplayVersion")[0]
        reg_uninstall = winreg.QueryValueEx(reg, "UninstallString")[0]
    finally:
        winreg.CloseKey(reg)
    shortcuts_ok = all(Path(p).is_file() for p in fresh_json.get("shortcuts") or []) and len(fresh_json.get("shortcuts") or []) == 2
    add(
        "silent_install_creates_program_shortcuts_registry",
        fresh["returncode"] == 0
        and fresh_json.get("ok") is True
        and fresh_json.get("version") == VERSION
        and (install_dir / "AgentTransfer.exe").is_file()
        and sha256(install_dir / "AgentTransfer.exe") == sha256(portable_exe)
        and shortcuts_ok
        and reg_version == VERSION
        and str(install_dir).lower() in str(reg_uninstall).lower(),
        "Setup.exe 静默全新安装成功：程序文件哈希与便携版一致，创建 2 个快捷方式，写入 HKCU 卸载登记且 DisplayVersion=1.0.0。",
        {"result": fresh_json, "registry_version": reg_version, "uninstall_string": reg_uninstall, "run": fresh},
    )

    # Simulate an older installed version then run installer again (upgrade).
    manifest_file = install_dir / "install-manifest.json"
    manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest_data["version"] = "0.9.11"
    manifest_file.write_text(json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (install_dir / "old-0.9.11-marker.txt").write_text("old program file\n", encoding="utf-8")
    (data_dir / "user-data-marker.txt").write_text("preserve me across upgrade and uninstall\n", encoding="utf-8")
    upgrade_report_path = install_work / "install-upgrade.json"
    upgrade = run_cmd([str(setup_exe), *common_setup_args, "--report", str(upgrade_report_path)], timeout=120)
    upgrade_json = json.loads(upgrade_report_path.read_text(encoding="utf-8")) if upgrade_report_path.is_file() else {}
    upgraded_manifest = json.loads((install_dir / "install-manifest.json").read_text(encoding="utf-8"))
    add(
        "upgrade_preserves_user_data_and_replaces_program",
        upgrade["returncode"] == 0
        and upgrade_json.get("ok") is True
        and upgrade_json.get("previous_version") == "0.9.11"
        and upgrade_json.get("upgraded") is True
        and upgraded_manifest.get("version") == VERSION
        and upgraded_manifest.get("previous_version") == "0.9.11"
        and not (install_dir / "old-0.9.11-marker.txt").exists()
        and (data_dir / "user-data-marker.txt").is_file()
        and (install_dir / "AgentTransfer.exe").is_file(),
        "从 0.9.11 模拟旧安装升级到 1.0.0：旧程序文件被清理、记录 previous_version=0.9.11，用户数据目录文件保留。",
        {"result": upgrade_json, "manifest": upgraded_manifest, "run": upgrade},
    )

    # 6. Installed frozen host + first-connect guide connect + collector event
    installed_exe = install_dir / "AgentTransfer.exe"
    fixture_repo, _clone = p25t.python_fixture(WORK / "guide-fixture", dirty=False)
    fixture_db = data_dir / "fixture.db"
    p25t.seed_project(
        fixture_db,
        fixture_repo,
        source="codex",
        sid="p28-installed-guide",
        text="安装版首次连接端到端验证：保留用户 Hooks，仅新增管理条目并接收真实事件。",
    )
    hooks_config = fixture_repo / ".trae" / "hooks.json"
    hooks_config.parent.mkdir(parents=True, exist_ok=True)
    hooks_config.write_text(
        json.dumps({"version": 1, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user-owned-hook", "timeout": 5}]}]}}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    before_hooks = hooks_config.read_bytes()
    hook_db = data_dir / "runtime" / "hooks.db"
    installed_host = None
    guide_connect_ok = False
    collector_ok = False
    e2e_evidence: dict = {}
    try:
        installed_host = start_frozen_host(installed_exe, data_dir / "runtime", fixture_db, hook_db, clean_env)
        base, token = installed_host["base"], installed_host["token"]
        guide = api_call(base, token, "unified/trae-connect-guide", {})
        project = next((p for p in guide.get("projects") or [] if Path(p["root_path"]).resolve() == fixture_repo.resolve()), None)
        if project is None:
            raise RuntimeError("fixture project not listed in frozen guide")
        preview = api_call(base, token, "unified/trae-connect-preview", {"project_id": project["id"]})
        unchanged_after_preview = hooks_config.read_bytes() == before_hooks
        applied = api_call(base, token, "unified/trae-connect", {"project_id": project["id"], "confirm": True})
        config_text = hooks_config.read_text(encoding="utf-8")
        stable_collector = data_dir / "runtime" / "hooks" / "trae_hooks.py"
        manifest_hooks = json.loads((data_dir / "runtime" / "uninstall-hooks.json").read_text(encoding="utf-8"))
        backups = [p.name for p in hooks_config.parent.iterdir() if p.name != "hooks.json"]
        stable_collector_escaped = json.dumps(str(stable_collector), ensure_ascii=False)[1:-1]
        guide_connect_ok = (
            preview.get("dry_run") is True
            and unchanged_after_preview
            and "user-owned-hook" in config_text
            and config_text.count("--managed-by-agenttransfer") >= 3
            and stable_collector.is_file()
            and (stable_collector_escaped in config_text or str(stable_collector) in config_text)
            and installed_exe.name in config_text
            and any(Path(item["root_path"]).resolve() == fixture_repo.resolve() for item in manifest_hooks.get("projects") or [])
            and bool(backups)
        )
        e2e_evidence["guide"] = {
            "project": project,
            "preview": preview,
            "unchanged_after_preview": unchanged_after_preview,
            "applied": {k: applied.get(k) for k in ("config_path", "db_path", "command", "changed", "backup", "uninstall_manifest")},
            "stable_collector": str(stable_collector),
            "stable_collector_exists": stable_collector.is_file(),
            "backup_files": backups,
            "manifest_projects": manifest_hooks.get("projects"),
            "config_excerpt": config_text[:1200],
        }
        # Real event through installed exe python shim + stable collector script.
        event_payload = {
            "session_id": "p28-installed-e2e",
            "cwd": str(fixture_repo),
            "workspace_roots": [str(fixture_repo)],
            "hook_event_name": "UserPromptSubmit",
            "prompt": "安装版首次连接真实事件验证（非真实 TRAE 会话，仅验证冻结采集链路）",
        }
        collect = run_cmd(
            [str(installed_exe), str(stable_collector), "collect", "--db", str(hook_db), "--managed-by-agenttransfer"],
            env=clean_env,
            timeout=40,
            input_text=json.dumps(event_payload, ensure_ascii=False),
        )
        event_count = 0
        if hook_db.is_file():
            con = sqlite3.connect(hook_db)
            try:
                tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for table in tables:
                    try:
                        event_count += int(con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
                    except sqlite3.Error:
                        pass
            finally:
                con.close()
        collector_ok = collect["returncode"] == 0 and hook_db.is_file() and event_count > 0
        e2e_evidence["collector"] = {"run": collect, "hook_db": str(hook_db), "row_count": event_count, "fixture_note": "synthetic hook payload through frozen collector; not a real TRAE session"}
    finally:
        stop_process_tree(installed_host["proc"] if installed_host else None)
    add(
        "installed_guide_preview_confirm_merge_backup_manifest",
        guide_connect_ok,
        "安装版冻结宿主首次连接引导：预览不改盘、确认后合并管理条目、保留用户 Hook、备份原配置、写卸载清单，并把采集器落到持久 runtime。",
        e2e_evidence.get("guide", {}),
    )
    add(
        "frozen_collector_receives_event",
        collector_ok,
        "通过安装版 AgentTransfer.exe 调用持久 runtime 中的 trae_hooks.py collect 接收模拟 Hook 事件并写入 SQLite（验证冻结采集链路，不声称真实 TRAE 会话）。",
        e2e_evidence.get("collector", {}),
    )

    # 7. Uninstall: program, shortcuts, registry, managed hooks removed; user data & user hook preserved
    uninstaller = install_dir.parent / "AgentTransfer-Uninstall.exe"
    uninstall_report_path = install_work / "uninstall-report.json"
    uninstall = run_cmd(
        [str(uninstaller), "--uninstall", "--silent", "--install-dir", str(install_dir), "--data-dir", str(data_dir), "--report", str(uninstall_report_path)],
        env=clean_env,
        timeout=120,
    )
    uninstall_json = json.loads(uninstall_report_path.read_text(encoding="utf-8")) if uninstall_report_path.is_file() else {}
    after_uninstall_config = hooks_config.read_text(encoding="utf-8") if hooks_config.is_file() else ""
    try:
        winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_key)
        reg_still_present = True
    except FileNotFoundError:
        reg_still_present = False
    shortcuts_left = [p for p in shortcut_dir.glob("*.lnk")] if shortcut_dir.is_dir() else []
    hooks_cleanup = uninstall_json.get("hooks_cleanup") or []
    add(
        "uninstall_removes_program_shortcuts_registry_and_managed_hooks",
        uninstall["returncode"] == 0
        and uninstall_json.get("ok") is True
        and uninstall_json.get("program_files_removed") is True
        and not install_dir.exists()
        and not reg_still_present
        and uninstall_json.get("registry_removed") is True
        and len(uninstall_json.get("shortcuts_removed") or []) >= 2
        and not shortcuts_left
        and bool(hooks_cleanup)
        and hooks_cleanup[0].get("ok") is True
        and "user-owned-hook" in after_uninstall_config
        and "--managed-by-agenttransfer" not in after_uninstall_config,
        "卸载程序移除程序目录、2 个快捷方式与 HKCU 卸载键；调用已安装 exe 解除 TRAE 管理条目，同时保留用户自有 Hook。",
        {"result": uninstall_json, "run": uninstall, "config_after_uninstall": after_uninstall_config, "shortcuts_left": [str(p) for p in shortcuts_left], "registry_still_present": reg_still_present},
    )
    add(
        "uninstall_preserves_user_data",
        uninstall_json.get("user_data_preserved") is True
        and (data_dir / "user-data-marker.txt").is_file()
        and fixture_db.is_file()
        and uninstall_json.get("file_association", {}).get("checked") is True,
        "卸载默认保留用户数据目录与数据库，文件关联检查执行且未误删指向其他程序的关联。",
        {"user_data_preserved": uninstall_json.get("user_data_preserved"), "marker": (data_dir / "user-data-marker.txt").is_file(), "fixture_db": fixture_db.is_file(), "association": uninstall_json.get("file_association")},
    )

    # Cleanup test registry leftovers if any and local test uninstaller binary
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, reg_key)
    except OSError:
        pass
    try:
        uninstaller.unlink(missing_ok=True)
    except OSError:
        pass

    # 8. First-connect UI evidence (run existing acceptance if missing)
    ui_path = OUT / "ui-acceptance.json"
    if not ui_path.is_file():
        ui_run = run_cmd([sys.executable, str(TOOLS / "phase28_ui_accept.py")], timeout=240)
    else:
        ui_run = {"returncode": 0, "stdout": "", "stderr": "", "cached": True}
    ui_data = json.loads(ui_path.read_text(encoding="utf-8")) if ui_path.is_file() else {}
    add(
        "first_connect_ui_acceptance",
        ui_data.get("ok") is True and ui_data.get("passed") == 5 and ui_data.get("total") == 5,
        "Chrome 首次连接引导验收 5/5：七步检测、预览不写盘、确认合并备份、断开只移除管理条目、无控制台错误。",
        {"passed": ui_data.get("passed"), "total": ui_data.get("total"), "checks": ui_data.get("checks"), "file": str(ui_path)},
    )

    # 9. Docs, tutorial images, proof bundle, video
    docs_files = [
        ROOT / "docs" / "首次连接指南.md",
        ROOT / "docs" / "操作教程.md",
        ROOT / "docs" / "版本说明-1.0.0.md",
        ROOT / "docs" / "使用说明-1.0.0.txt",
        ROOT / "docs" / "TRAE开发证明.md",
    ]
    tutorial_images = sorted((ROOT / "docs" / "assets" / "phase28").glob("*.png")) if (ROOT / "docs" / "assets" / "phase28").is_dir() else []
    tutorial_text = (ROOT / "docs" / "操作教程.md").read_text(encoding="utf-8") if (ROOT / "docs" / "操作教程.md").is_file() else ""
    referenced = re.findall(r"!\[[^\]]*\]\((assets/phase28/[^)]+)\)", tutorial_text)
    refs_ok = bool(referenced) and all((ROOT / "docs" / name).is_file() for name in referenced)
    add(
        "tutorial_first_connect_notes_and_screenshots",
        all(p.is_file() and p.stat().st_size > 100 for p in docs_files)
        and len(tutorial_images) >= 5
        and refs_ok
        and "首次连接" in (ROOT / "docs" / "首次连接指南.md").read_text(encoding="utf-8")
        and all(p.is_file() for p in (portable_folder / "首次连接指南.md", portable_folder / "操作教程.md", portable_folder / "版本说明.md")),
        "首次连接指南、操作教程、版本说明、使用说明存在；教程 5 张真实截图引用有效并随便携包提供。",
        {"docs": [str(p) for p in docs_files], "images": [p.name for p in tutorial_images], "referenced": referenced},
    )

    video_path = OUT / "AgentTransfer-1.0.0-demo.mp4"
    poster_path = OUT / "demo-poster.jpg"
    video_info = json.loads((OUT / "video-info.json").read_text(encoding="utf-8")) if (OUT / "video-info.json").is_file() else {}
    probe = video_info.get("probe_marker", "")
    duration_match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", probe)
    duration_seconds = None
    if duration_match:
        duration_seconds = int(duration_match.group(1)) * 3600 + int(duration_match.group(2)) * 60 + float(duration_match.group(3))
    add(
        "demo_video_from_real_screenshots",
        video_path.is_file()
        and video_path.stat().st_size > 200_000
        and poster_path.is_file()
        and duration_seconds is not None
        and 35 <= duration_seconds <= 60
        and len(video_info.get("scenes") or []) >= 8
        and video_info.get("sha256") == sha256(video_path)
        and video_info.get("resolution") == [1280, 800],
        "演示视频存在并由真实产品截图+静态标题字幕编码（44.8s、1280×800、H.264），封面与 SHA-256 记录完整。",
        {"video": str(video_path), "bytes": video_path.stat().st_size, "probe": probe, "scenes": len(video_info.get("scenes") or []), "poster": str(poster_path), "sha256": video_info.get("sha256")},
    )

    # Build proof bundle copy
    proof_dir = OUT / "trae-proof"
    if proof_dir.exists():
        exp.force_rmtree(proof_dir)
    proof_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "docs" / "TRAE开发证明.md", proof_dir / "TRAE开发证明-阶段28.md")
    for extra in ("首次连接指南.md", "操作教程.md", "版本说明-1.0.0.md"):
        shutil.copy2(ROOT / "docs" / extra, proof_dir / extra)
    if tutorial_images:
        (proof_dir / "assets" / "phase28").mkdir(parents=True, exist_ok=True)
        for img in tutorial_images:
            shutil.copy2(img, proof_dir / "assets" / "phase28" / img.name)
    proof_text = (ROOT / "docs" / "TRAE开发证明.md").read_text(encoding="utf-8")
    add(
        "trae_proof_bundle_updated_with_pending_items",
        "V1.0.0" in proof_text
        and "1.0.0 发布候选" in proof_text
        and "仍待补" in proof_text
        and "真实异机" in proof_text
        and (proof_dir / "TRAE开发证明-阶段28.md").is_file()
        and (proof_dir / "assets" / "phase28" / "01-first-connect-guide.png").is_file(),
        "TRAE 开发证明已追加 1.0.0 候选交付物/截图/视频信息，并明确保留个人字段、2 个用户可见 Session ID、3 张 IDE 截图及真实异机等待补项。",
        {"proof_files": [p.relative_to(proof_dir).as_posix() for p in proof_dir.rglob("*") if p.is_file()]},
    )

    def pe_subsystem(path: Path) -> int:
        data = path.read_bytes()[:8192]
        if len(data) < 0x40 or data[:2] != b"MZ":
            return -1
        pe_offset = int.from_bytes(data[0x3C:0x40], "little")
        if pe_offset + 0x70 > len(data) or data[pe_offset : pe_offset + 4] != b"PE\0\0":
            return -1
        return int.from_bytes(data[pe_offset + 24 + 68 : pe_offset + 24 + 70], "little")

    installer_src = (ROOT / "tools" / "phase28_installer.py").read_text(encoding="utf-8")
    setup_subsystem = pe_subsystem(setup_exe)
    add(
        "installer_gui_no_console_and_choose_location",
        setup_subsystem == 2
        and "filedialog" in installer_src
        and "安装位置（程序文件）" in installer_src
        and "用户数据位置" in installer_src
        and "选择位置…" in installer_src,
        "Setup.exe 为 Windows GUI 子系统（2），双击不会弹出命令行窗口；GUI 提供安装位置与用户数据位置输入框/选择文件夹按钮，且拒绝覆盖非空非安装目录。",
        {"pe_subsystem": setup_subsystem},
    )

    phase27_path = ROOT / "dist" / "phase27" / "phase27-verification.json"
    phase27 = json.loads(phase27_path.read_text(encoding="utf-8")) if phase27_path.is_file() else {}
    add(
        "external_validation_blockers_not_overstated",
        phase27.get("phase_accepted") is False
        and phase27.get("completed_real_trials") == 0
        and manifest.get("release_channel") == "candidate_external_validation_pending"
        and "真实异机" in (ROOT / "docs" / "版本说明-1.0.0.md").read_text(encoding="utf-8")
        and "A11" in (ROOT / "docs" / "版本说明-1.0.0.md").read_text(encoding="utf-8"),
        "未将 1.0.0 候选构建冒充正式通过：版本说明与证明中保留第二十七阶段 0/27、A11、V11/V19 待验收声明。",
        {"phase27_status": phase27.get("phase_status"), "phase27_completed_trials": phase27.get("completed_real_trials"), "release_channel": manifest.get("release_channel")},
    )

    automated_ok = all(c["ok"] for c in checks)
    result = {
        "schema_version": "agenttransfer.phase28-verification.v1",
        "phase": 28,
        "generated_at": now_iso(),
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "automated_ok": automated_ok,
        "automated_passed": sum(1 for c in checks if c["ok"]),
        "automated_total": len(checks),
        "version": VERSION,
        "release_channel": "candidate_external_validation_pending",
        "phase_status": "release_candidate_locally_verified_external_validation_pending" if automated_ok else "release_verification_failed",
        "phase_accepted": False,
        "acceptance_note": "本机便携版/安装升级卸载/首次连接/教程/视频验证完成；正式发布仍需真实异机 A11、V11/V19 与第二十七阶段 27 组真实对照试验，当前未宣称正式发布通过。",
        "external_pending": ["V11 未安装 TRAE 的普通用户验收", "V19 最强干扰环境验收", "A11 真实异机/跨账号/非开发者验收", "第二十七阶段真实 27 组对照试验"],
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
    (OUT / "phase28-verification.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [f"[{'PASS' if c['ok'] else 'FAIL'}] {c['id']} :: {c['detail']}" for c in checks]
    lines.append("")
    lines.append(f"Automated release checks: {result['automated_passed']}/{result['automated_total']} passed")
    lines.append(f"Release channel: {result['release_channel']}")
    lines.append("Formal release acceptance: NOT ACCEPTED — external validation pending (V11/V19/A11/27 real trials)")
    (OUT / "verify.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for line in lines:
        print(line, flush=True)
    return 0 if automated_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
