"""Phase 22 real-data desktop console acceptance verification.

Usage:
  python tools/phase22_verify.py
  python tools/phase22_verify.py --db dist/phase22/agenttransfer-phase22.db \
      --out dist/phase22/phase22-verification.json

Starts the real local HTTP host with the refreshed console UI, scans real
Codex / Claude / TRAE snapshot data read-only through the same API routes used
by the desktop page, then exercises:
- overview / projects / project detail / sessions / messages
- full-text search
- multi-session export to a Chinese + space path
- import round-trip (including idempotent re-import)
- tool connection test / pause / resume / policy sidecar
- failed job + retry evidence
- persisted transfer history and host activity log
- unchanged source file fingerprints

Evidence is written to JSON; nothing is fabricated when a check fails.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import claude_native as cn  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_fingerprint(path: Path) -> dict | None:
    path = Path(path)
    if not path.is_file():
        return None
    stat = path.stat()
    return {"path": str(path), "size": stat.st_size, "sha256": sha256_file(path)}


def snapshot_sources(codex_home: Path, claude_home: Path, trae_files: list[Path]) -> dict:
    codex_files = []
    for name in ("state_5.sqlite", "thread_history_1.sqlite"):
        entry = file_fingerprint(codex_home / name)
        if entry:
            codex_files.append(entry)
    claude_files = []
    try:
        roots = cn.claude_project_roots(claude_home, env=os.environ)
    except OSError:
        roots = []
    seen = set()
    for root in roots:
        for path in sorted(Path(root).rglob("*.jsonl")):
            resolved = str(path.resolve())
            if resolved in seen or not path.is_file():
                continue
            seen.add(resolved)
            entry = file_fingerprint(path)
            if entry:
                claude_files.append(entry)
    claude_files.sort(key=lambda item: item["path"])
    trae_entries = []
    for path in trae_files:
        entry = file_fingerprint(path)
        if entry:
            trae_entries.append(entry)
    result = {
        "codex": {"files": codex_files},
        "claude": {"files": claude_files},
        "trae": {"files": trae_entries},
    }
    for group in result.values():
        digest = hashlib.sha256()
        for item in group["files"]:
            digest.update((item["path"] + "|" + item["sha256"] + "\n").encode("utf-8"))
        group["combined_sha256"] = digest.hexdigest()
        group["file_count"] = len(group["files"])
    return result


def changed_between(before: dict, after: dict) -> list[str]:
    changed = []
    for source in ("codex", "claude", "trae"):
        before_map = {item["path"]: item["sha256"] for item in before[source]["files"]}
        after_map = {item["path"]: item["sha256"] for item in after[source]["files"]}
        for path in sorted(set(before_map) | set(after_map)):
            if before_map.get(path) != after_map.get(path):
                changed.append(path)
    return changed


class StubDialogs:
    def __init__(self) -> None:
        self.save_path = ""
        self.open_path = ""

    def call(self, action: str, **kwargs):
        if action == "save":
            return self.save_path
        if action == "file":
            return self.open_path
        return None


class HttpConsole:
    def __init__(self, base: str, token: str) -> None:
        self.base = base
        self.token = token

    def get_text(self, path: str) -> str:
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return response.read().decode("utf-8", errors="replace")

    def post(self, action: str, body: dict | None = None, timeout: float = 60.0) -> dict:
        request = urllib.request.Request(
            self.base + "/api/" + action,
            data=json.dumps(body or {}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-AT-Token": self.token},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def ok(self, action: str, body: dict | None = None, timeout: float = 60.0) -> dict:
        payload = self.post(action, body, timeout=timeout)
        if not payload.get("ok"):
            raise RuntimeError(f"{action} failed: {payload.get('error')}")
        return payload["data"]

    def wait_job(self, job_id: str, timeout: float = 60.0, trace: list | None = None) -> dict:
        deadline = time.time() + timeout
        last_marker = None
        while time.time() < deadline:
            jobs = self.ok("unified/jobs", {"limit": 40})["jobs"]
            job = next((item for item in jobs if item["id"] == job_id), None)
            if job is None:
                payload = self.ok("unified/job", {"job_id": job_id})
                job = payload
            marker = (job["status"], job.get("stage"), job.get("percent"), job.get("message"))
            if trace is not None and marker != last_marker:
                trace.append(
                    {
                        "status": job["status"],
                        "stage": job.get("stage"),
                        "percent": job.get("percent"),
                        "current": job.get("current"),
                        "total": job.get("total"),
                        "message": job.get("message"),
                    }
                )
                last_marker = marker
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.04)
        raise TimeoutError(f"job timeout: {job_id}")

    def start_and_wait(self, action: str, body: dict, timeout: float = 60.0, trace: list | None = None) -> dict:
        started = self.ok(action, body)
        job_id = started.get("job_id") or (started.get("job") or {}).get("id")
        return self.wait_job(job_id, timeout=timeout, trace=trace)


def find_message_token(messages: list[dict]) -> str | None:
    pattern = re.compile(r"[\u4e00-\u9fffA-Za-z0-9_]{10,80}")
    fallback = None
    for role in ("user", "assistant"):
        for message in messages:
            if message.get("role") != role:
                continue
            for line in (message.get("content") or "").splitlines():
                for match in pattern.finditer(line):
                    run = match.group(0)
                    if len(run) < 10:
                        continue
                    start = max(0, min(len(run) - 12, len(run) // 3))
                    token = run[start : start + 12]
                    if len(token) < 8:
                        continue
                    if any("\u4e00" <= ch <= "\u9fff" for ch in token):
                        return token
                    if fallback is None:
                        fallback = token
    return fallback


def verify(args) -> tuple[dict, bool]:
    phase_dir = ROOT / "dist" / "phase22"
    phase_dir.mkdir(parents=True, exist_ok=True)
    db = Path(args.db)
    out_path = Path(args.out)
    runtime = Path(args.runtime)
    codex_home = Path(
        args.codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    )
    claude_home = Path(
        args.claude_home or os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")
    )
    original_trae = ROOT / "dist" / "phase20" / "phase20-events-all.db"
    snapshot_copy = phase_dir / "trae-events-snapshot.db"
    if args.trae_db:
        trae_db = Path(args.trae_db)
    else:
        if not original_trae.is_file():
            raise FileNotFoundError(f"未找到真实 TRAE 事件快照: {original_trae}")
        if snapshot_copy.exists():
            snapshot_copy.unlink()
        shutil.copy2(original_trae, snapshot_copy)
        sidecar = th.policy_path(snapshot_copy)
        if sidecar.exists():
            sidecar.unlink()
        trae_db = snapshot_copy

    if not args.keep_db:
        for candidate in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
            if candidate.exists():
                candidate.unlink()
    if runtime.exists() and not args.keep_runtime:
        shutil.rmtree(runtime, ignore_errors=True)
    runtime.mkdir(parents=True, exist_ok=True)
    export_dir = phase_dir / "export"
    export_dir.mkdir(parents=True, exist_ok=True)
    export_file = export_dir / "会话 上下文包 验收.json"
    for candidate in (export_file, phase_dir / "invalid-bundle.json"):
        if candidate.exists():
            candidate.unlink()
    invalid_file = phase_dir / "invalid-bundle.json"
    invalid_file.write_text("{this is not a valid agenttransfer bundle", encoding="utf-8")

    trae_fingerprints = [original_trae] if original_trae.is_file() else []
    if trae_db.resolve() != original_trae.resolve():
        trae_fingerprints.append(trae_db)
    before = snapshot_sources(codex_home, claude_home, trae_fingerprints)

    dialogs = StubDialogs()
    dialogs.save_path = str(export_file)
    source_paths = {
        "codex_home": str(codex_home),
        "claude_home": str(claude_home),
        "trae_db": str(trae_db),
    }
    httpd, api, state = host.create_server(
        0, runtime, dialogs, data_db=db, source_paths=source_paths
    )
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{api.port}"

    checks: dict = {}
    evidence: dict = {
        "phase": 22,
        "generated_at": uc.now_iso(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "paths": {
            "db": str(db),
            "runtime": str(runtime),
            "export_file": str(export_file),
            "trae_source": str(trae_db),
            "original_trae_snapshot": str(original_trae),
            "codex_home": str(codex_home),
            "claude_home": str(claude_home),
        },
    }

    try:
        page = httpd and urllib.request.urlopen(base + "/", timeout=10).read().decode("utf-8")
        match = re.search(r'name="at-token" content="([^"]+)"', page or "")
        token = match.group(1) if match else api.token
        client = HttpConsole(base, token)
        legacy = client.get_text("/legacy")
        console_css = client.get_text("/console.css")
        console_js = client.get_text("/console.js")
        ui_markers = {
            "console_root_served": "console-shell" in (page or ""),
            "sidebar_pages": all(
                f'data-page="{name}"' in (page or "")
                for name in ("home", "projects", "sessions", "migration", "handoff", "history", "settings")
            ),
            "session_center_features": all(
                marker in (page or "")
                for marker in (
                    'id="session-search"',
                    'id="session-select-all"',
                    'id="btn-export-selected"',
                    'id="export-modal"',
                    'id="import-path"',
                    'id="legacy-frame"',
                    'id="active-task-strip"',
                )
            ),
            "legacy_workbench_served": 'id="panel-choose"' in legacy,
            "console_assets_served": ".console-shell" in console_css and "unified/overview" in console_js,
            "all_pages_real_data_endpoints": all(
                marker in console_js
                for marker in (
                    "unified/overview",
                    "unified/projects",
                    "unified/sessions",
                    "unified/search",
                    "unified/messages",
                    "unified/export-sessions",
                    "unified/import-sessions",
                    "unified/source-test",
                    "unified/source-action",
                )
            ),
        }
        evidence["ui_markers"] = ui_markers
        checks["desktop_console_ui_served"] = all(ui_markers.values())

        # 1. empty overview before scan
        initial = client.ok("unified/overview", {})
        evidence["initial_overview"] = {
            "counts": initial["counts"],
            "sources": [
                {
                    "id": item["id"],
                    "status": item["status"],
                    "connection_state": item["connection_state"],
                    "data_path": item["data_path"],
                }
                for item in initial["sources"]
            ],
        }
        checks["no_demo_data_before_scan"] = (
            initial["counts"]["sessions"] == 0
            and initial["counts"]["projects"] == 0
            and initial["recent_sessions"] == []
        )
        checks["all_three_sources_detected_available"] = all(
            item["status"] == "available" for item in initial["sources"]
        )

        # 2. background scan with real progress trace
        scan_trace: list = []
        scan_job = client.start_and_wait("unified/scan", {}, timeout=120, trace=scan_trace)
        evidence["scan_job"] = {
            "status": scan_job["status"],
            "message": scan_job["message"],
            "stage": scan_job.get("stage"),
            "percent": scan_job.get("percent"),
            "totals": (scan_job.get("result") or {}).get("totals"),
            "summary": (scan_job.get("result") or {}).get("summary"),
            "progress_trace": scan_trace[:40],
            "log_count": len(scan_job.get("logs") or []),
        }
        checks["scan_job_succeeded"] = scan_job["status"] == "succeeded"
        checks["scan_progress_real_observable"] = (
            len(scan_trace) >= 2
            and any(item["status"] == "running" for item in scan_trace)
            and any((item.get("percent") or 0) > 0 for item in scan_trace)
            and any(entry.get("stage") == "source_done" for entry in scan_job.get("logs") or [])
        )
        totals = (scan_job.get("result") or {}).get("totals") or {}
        checks["three_sources_scan_have_real_sessions"] = (
            totals.get("sessions_indexed", 0) > 0
            and totals.get("messages_indexed", 0) > 0
            and (scan_job.get("result") or {}).get("summary", {}).get("trae", {}).get("events_indexed", 0) > 0
        )

        overview = client.ok("unified/overview", {})
        evidence["overview"] = {
            "counts": overview["counts"],
            "sources": [
                {
                    "id": item["id"],
                    "label": item["label"],
                    "connection_state": item["connection_state"],
                    "state_label": item["state_label"],
                    "status": item["status"],
                    "counts": item["counts"],
                    "data_path": item["data_path"],
                    "last_scan_at": item["last_scan_at"],
                    "hooks": item.get("hooks"),
                }
                for item in overview["sources"]
            ],
            "capture_settings": overview["capture_settings"],
            "db": overview["db"],
        }
        checks["all_sources_recording_after_scan"] = all(
            item["connection_state"] == "recording" for item in overview["sources"]
        )
        checks["overview_counts_match_scan_totals"] = (
            overview["counts"]["sessions"] == totals.get("sessions_indexed")
            and overview["counts"]["messages"] == totals.get("messages_indexed")
            and overview["counts"]["tool_calls"] == totals.get("tool_calls_indexed")
            and overview["counts"]["events"] == totals.get("events_indexed")
        )

        # 3. projects + detail
        projects_payload = client.ok("unified/projects", {})
        projects = projects_payload["items"]
        shared = next(
            (item for item in projects if item["name"] == "AgentTransfer" and set(item.get("sources") or []) >= {"codex", "claude", "trae"}),
            None,
        )
        project_detail = client.ok("unified/project", {"project_id": shared["id"]}) if shared else None
        evidence["projects"] = {
            "count": len(projects),
            "shared_project": shared,
            "shared_detail_sessions": len(project_detail["sessions"]) if project_detail else 0,
        }
        checks["project_center_lists_real_projects"] = (
            len(projects) > 0
            and shared is not None
            and project_detail is not None
            and len(project_detail["sessions"]) >= 3
            and all(item.get("path_exists") for item in projects if item["name"] == "AgentTransfer")
        )

        # 4. sessions, full-text search, message view
        sessions_payload = client.ok("unified/sessions", {"limit": 2000})
        sessions = sessions_payload["items"]
        evidence["sessions"] = {
            "count": len(sessions),
            "by_source": {
                source: sum(1 for item in sessions if item["source"] == source)
                for source in ("codex", "claude", "trae")
            },
            "filters": sessions_payload["filters"]["sources"],
        }
        checks["sessions_listed_across_sources"] = all(
            sum(1 for item in sessions if item["source"] == source) > 0
            for source in ("codex", "claude", "trae")
        )

        chosen = []
        if project_detail:
            for source in ("codex", "claude", "trae"):
                candidate = sorted(
                    [item for item in project_detail["sessions"] if item["source"] == source],
                    key=lambda item: int(item.get("message_count") or 0),
                    reverse=True,
                )[0]
                chosen.append(candidate)
        checks["multi_source_shared_sessions_selected"] = len(chosen) == 3
        first_messages = client.ok(
            "unified/messages", {"session_id": chosen[0]["id"], "include_tools": True}
        )
        evidence["message_view_sample"] = {
            "session_id": chosen[0]["id"],
            "title": chosen[0]["title"],
            "source": chosen[0]["source"],
            "message_count": first_messages["message_count"],
            "tool_calls_returned": len(first_messages.get("tool_calls") or []),
            "first_role": first_messages["messages"][0]["role"] if first_messages["messages"] else None,
            "limitations": first_messages["session"].get("limitations") or [],
        }
        checks["conversation_original_view_works"] = (
            first_messages["message_count"] > 0
            and first_messages["messages"][0]["content"]
            and len(first_messages.get("tool_calls") or []) == int(chosen[0].get("tool_call_count") or 0)
        )

        token_text = None
        search_source_session = None
        for candidate in chosen:
            msgs = client.ok(
                "unified/messages", {"session_id": candidate["id"], "include_tools": False}
            )["messages"]
            token_text = find_message_token(msgs)
            if token_text:
                search_source_session = candidate
                break
        if not token_text:
            raise RuntimeError("无法从真实会话中取得全文搜索验收片段")
        search_payload = client.ok(
            "unified/search", {"query": token_text, "limit": 200}
        )
        evidence["full_text_search"] = {
            "query": token_text,
            "hits": search_payload["count"],
            "sample": [
                {
                    "session_id": item["session_id"],
                    "session_title": item["session_title"],
                    "source": item["source"],
                    "role": item["role"],
                    "seq": item["seq"],
                    "snippet": item["snippet"][:120],
                }
                for item in search_payload["items"][:3]
            ],
        }
        checks["full_text_search_hits_real_messages"] = (
            search_payload["count"] >= 1
            and any(item["session_id"] == search_source_session["id"] for item in search_payload["items"])
            and all(token_text.lower() in item["snippet"].lower() for item in search_payload["items"][:1])
        )

        # 5. multi-select export to a Chinese + space path
        export_ids = [item["id"] for item in chosen]
        export_trace: list = []
        export_job = client.start_and_wait(
            "unified/export-sessions",
            {"session_ids": export_ids, "path": str(export_file)},
            timeout=60,
            trace=export_trace,
        )
        export_result = export_job.get("result") or {}
        document = json.loads(export_file.read_text(encoding="utf-8")) if export_file.is_file() else {}
        evidence["export"] = {
            "status": export_job["status"],
            "message": export_job["message"],
            "path": str(export_file),
            "size_bytes": export_file.stat().st_size if export_file.is_file() else 0,
            "sha256": sha256_file(export_file) if export_file.is_file() else None,
            "totals": export_result.get("totals"),
            "schema_version": document.get("schema_version"),
            "progress_trace": export_trace[:20],
        }
        expected_messages = sum(int(item.get("message_count") or 0) for item in chosen)
        expected_tools = sum(int(item.get("tool_call_count") or 0) for item in chosen)
        checks["multi_select_export_succeeded"] = (
            export_job["status"] == "succeeded"
            and export_file.is_file()
            and document.get("schema_version") == uc.BUNDLE_SCHEMA_VERSION
            and len(document.get("sessions") or []) == 3
            and export_result.get("totals", {}).get("sessions") == 3
            and export_result.get("totals", {}).get("messages") == expected_messages
            and export_result.get("totals", {}).get("tool_calls") == expected_tools
            and export_result.get("sha256") == sha256_file(export_file)
        )

        # 6. import round-trip + idempotent import
        import_trace: list = []
        import_job = client.start_and_wait(
            "unified/import-sessions",
            {"path": str(export_file)},
            timeout=60,
            trace=import_trace,
        )
        import_totals = (import_job.get("result") or {}).get("totals") or {}
        after_import = client.ok("unified/overview", {})
        imported_sessions = client.ok("unified/sessions", {"source": "imported"})["items"]
        imported_detail = (
            client.ok("unified/messages", {"session_id": imported_sessions[0]["id"], "include_tools": False})
            if imported_sessions
            else None
        )
        search_after_import = client.ok("unified/search", {"query": token_text, "limit": 200})
        evidence["import"] = {
            "status": import_job["status"],
            "message": import_job["message"],
            "totals": import_totals,
            "sessions_after_import": after_import["counts"]["sessions"],
            "extra_sources": after_import["extra_sources"],
            "imported_sessions": [
                {
                    "id": item["id"],
                    "title": item["title"],
                    "source": item["source"],
                    "project_name": item.get("project_name"),
                    "message_count": item["message_count"],
                }
                for item in imported_sessions
            ],
            "sample_limitations": (imported_detail or {}).get("session", {}).get("limitations"),
            "search_hits_after_import": search_after_import["count"],
            "progress_trace": import_trace[:20],
        }
        checks["import_roundtrip_succeeded"] = (
            import_job["status"] == "succeeded"
            and import_totals.get("imported_sessions") == 3
            and import_totals.get("messages") == expected_messages
            and len(imported_sessions) == 3
            and after_import["counts"]["sessions"] == len(sessions) + 3
        )
        imported_ids = {item["id"] for item in imported_sessions}
        checks["imported_sessions_disclosed_and_searchable"] = (
            len(imported_sessions) >= 1
            and imported_detail is not None
            and any("导入" in str(item) for item in imported_detail["session"].get("limitations") or [])
            and search_after_import["count"] > search_payload["count"]
            and any(item["session_id"] in imported_ids for item in search_after_import["items"])
            and any(source["id"] == "imported" for source in after_import["extra_sources"])
            and any(item.get("project_name") == "AgentTransfer" for item in imported_sessions)
        )
        # idempotent re-import
        reimport_job = client.start_and_wait(
            "unified/import-sessions", {"path": str(export_file)}, timeout=60
        )
        after_reimport = client.ok("unified/overview", {})
        evidence["import"]["reimport_status"] = reimport_job["status"]
        evidence["import"]["sessions_after_reimport"] = after_reimport["counts"]["sessions"]
        checks["import_is_idempotent"] = (
            reimport_job["status"] == "succeeded"
            and after_reimport["counts"]["sessions"] == after_import["counts"]["sessions"]
        )

        # 7. tool connection test, pause/resume + policy sidecar
        tested = client.ok("unified/source-test", {"source": "trae"})
        trae_view = tested["source"]
        policy_path = th.policy_path(trae_db)
        pause_result = client.ok("unified/source-action", {"source": "trae", "action": "pause"})
        policy_paused = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
        resume_result = client.ok("unified/source-action", {"source": "trae", "action": "resume"})
        policy_resumed = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
        global_pause = client.ok("unified/settings-update", {"patch": {"paused": True}})
        policy_global_pause = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
        global_resume = client.ok("unified/settings-update", {"patch": {"paused": False}})
        policy_global_resume = json.loads(policy_path.read_text(encoding="utf-8")) if policy_path.is_file() else {}
        evidence["tool_connection"] = {
            "trae_test": {
                "status": trae_view["status"],
                "connection_state": trae_view["connection_state"],
                "state_label": trae_view["state_label"],
                "detect": tested["detect"],
                "hooks": trae_view.get("hooks"),
            },
            "policy_path": str(policy_path),
            "policy_exists": policy_path.is_file(),
            "policy_states": {
                "after_source_pause": policy_paused.get("paused"),
                "after_source_resume": policy_resumed.get("paused"),
                "after_global_pause": policy_global_pause.get("paused"),
                "after_global_resume": policy_global_resume.get("paused"),
            },
            "source_pause_state": pause_result["source"]["connection_state"],
            "source_resume_state": resume_result["source"]["connection_state"],
            "global_paused_value": global_pause["capture_settings"].get("paused"),
            "global_resumed_value": global_resume["capture_settings"].get("paused"),
        }
        checks["tool_connection_test_real"] = (
            tested["detect"]["status"] == "available"
            and trae_view["connection_state"] == "recording"
            and trae_view["hooks"]["db_exists"]
            and trae_view["hooks"]["event_count"] > 0
        )
        checks["pause_resume_policy_sidecar_synced"] = (
            policy_path.is_file()
            and pause_result["source"]["connection_state"] == "paused"
            and resume_result["source"]["connection_state"] == "recording"
            and policy_paused.get("paused") is True
            and policy_resumed.get("paused") is False
            and global_pause["capture_settings"].get("paused") is True
            and policy_global_pause.get("paused") is True
            and global_resume["capture_settings"].get("paused") is False
            and policy_global_resume.get("paused") is False
        )

        # 8. failed job + retry evidence
        bad_job_trace: list = []
        bad_job = client.start_and_wait(
            "unified/import-sessions",
            {"path": str(invalid_file)},
            timeout=30,
            trace=bad_job_trace,
        )
        retry_data = client.ok("unified/job-retry", {"job_id": bad_job["id"]})
        retry_id = retry_data.get("id") or retry_data.get("job_id")
        retried_job = client.wait_job(retry_id, timeout=30)
        evidence["failure_retry"] = {
            "failed_status": bad_job["status"],
            "error": bad_job.get("error"),
            "retry_status": retried_job["status"],
            "retry_of": retried_job.get("retry_of"),
            "retry_error": retried_job.get("error"),
        }
        checks["failed_job_shows_error_and_retry_works"] = (
            bad_job["status"] == "failed"
            and "合法 JSON" in ((bad_job.get("error") or {}).get("message") or "")
            and retried_job["status"] == "failed"
            and retried_job.get("retry_of") == bad_job["id"]
        )

        # 9. persisted transfers + host activity log
        transfers = client.ok("unified/transfers", {"limit": 100})["items"]
        activity = client.ok("unified/activity", {"limit": 100})["items"]
        evidence["history"] = {
            "transfer_count": len(transfers),
            "transfers": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "status": item["status"],
                    "source": item.get("source"),
                    "target": item.get("target"),
                    "created_at": item.get("created_at"),
                    "totals": (item.get("detail") or {}).get("totals"),
                    "error": (item.get("detail") or {}).get("error"),
                }
                for item in transfers[:10]
            ],
            "activity_count": len(activity),
            "activity_sample": activity[:8],
        }
        checks["transfer_history_and_activity_real"] = (
            any(item["kind"] == "export_sessions" and item["status"] == "success" for item in transfers)
            and any(item["kind"] == "import_sessions" and item["status"] == "success" for item in transfers)
            and any(item["kind"] == "import_sessions" and item["status"] == "failed" for item in transfers)
            and any(item["action"] == "unified/export-sessions" and item["result"] == "ok" for item in activity)
            and any(item["action"] == "unified/import-sessions" and item["result"] == "ok" for item in activity)
        )

        # 10. source files read-only fingerprints + DB integrity
        after = snapshot_sources(codex_home, claude_home, trae_fingerprints)
        changed = changed_between(before, after)
        evidence["source_fingerprints"] = {
            "before": {
                source: {
                    "file_count": before[source]["file_count"],
                    "combined_sha256": before[source]["combined_sha256"],
                }
                for source in before
            },
            "after": {
                source: {
                    "file_count": after[source]["file_count"],
                    "combined_sha256": after[source]["combined_sha256"],
                }
                for source in after
            },
            "changed_files": changed,
        }
        checks["source_files_unchanged"] = not changed and all(
            before[source]["file_count"] > 0 for source in ("codex", "claude", "trae")
        )

        con = sqlite3.connect(str(db.resolve()), timeout=5)
        try:
            integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
            row_counts = {
                table: con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("projects", "sessions", "messages", "tool_calls", "events", "transfers")
            }
        finally:
            con.close()
        evidence["database"] = {"integrity_check": integrity, "row_counts": row_counts}
        final_overview = client.ok("unified/overview", {})
        checks["database_integrity_and_counts_consistent"] = (
            integrity == "ok"
            and row_counts["sessions"] == final_overview["counts"]["sessions"]
            and row_counts["messages"] == final_overview["counts"]["messages"]
            and row_counts["tool_calls"] == final_overview["counts"]["tool_calls"]
            and row_counts["events"] == final_overview["counts"]["events"]
            and row_counts["transfers"] == final_overview["counts"]["transfers"]
        )

        evidence["checks"] = checks
        passed = all(checks.values())
        evidence["passed"] = passed
        return evidence, passed
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 22 real-data console verification")
    parser.add_argument("--db", default=str(ROOT / "dist" / "phase22" / "agenttransfer-phase22.db"))
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase22" / "phase22-verification.json"))
    parser.add_argument("--runtime", default=str(ROOT / "dist" / "phase22" / "runtime"))
    parser.add_argument("--codex-home", default="")
    parser.add_argument("--claude-home", default="")
    parser.add_argument("--trae-db", default="")
    parser.add_argument("--keep-db", action="store_true")
    parser.add_argument("--keep-runtime", action="store_true")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    evidence, passed = verify(args)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print("Phase 22 桌面控制台真实验收")
    print("数据库:", evidence["paths"]["db"])
    if evidence.get("scan_job", {}).get("totals"):
        totals = evidence["scan_job"]["totals"]
        print(
            "扫描结果: 会话={sessions_indexed} 消息={messages_indexed} 工具调用={tool_calls_indexed} 事件={events_indexed} 错误={errors}".format(
                **totals
            )
        )
    overview = evidence.get("overview") or {}
    if overview.get("sources"):
        for item in overview["sources"]:
            print(
                f"  {item['id']:<6} 状态={item['connection_state']:<9} 会话={item['counts']['sessions']:<3} "
                f"消息={item['counts']['messages']:<4} 工具={item['counts']['tool_calls']:<4} 事件={item['counts']['events']}"
            )
    if evidence.get("overview", {}).get("counts"):
        counts = evidence["overview"]["counts"]
        print(
            f"总览: 项目={counts['projects']} 会话={counts['sessions']} 消息={counts['messages']} "
            f"工具调用={counts['tool_calls']} 事件={counts['events']}"
        )
    if evidence.get("full_text_search"):
        item = evidence["full_text_search"]
        print(f"全文搜索: query={item['query']!r} 命中={item['hits']}")
    if evidence.get("export"):
        item = evidence["export"]
        print(f"多选导出: {item['status']} 路径={item['path']} 大小={item['size_bytes']}")
    if evidence.get("import"):
        item = evidence["import"]
        print(
            f"导入: {item['status']} 导入会话={item['totals'].get('imported_sessions')} "
            f"数据库会话数={item['sessions_after_import']} 重复导入后={item.get('sessions_after_reimport')}"
        )
    if evidence.get("tool_connection"):
        item = evidence["tool_connection"]
        print(f"工具连接策略: {item['policy_states']}")
    if evidence.get("failure_retry"):
        item = evidence["failure_retry"]
        print(f"失败与重试: failed={item['failed_status']} retry={item['retry_status']}")
    if evidence.get("history"):
        item = evidence["history"]
        print(
            f"迁移记录: {item['transfer_count']} 条 · 工作台日志 {item['activity_count']} 条"
        )
    failed = [name for name, value in (evidence.get("checks") or {}).items() if not value]
    print("阶段验收结果:", "通过" if passed else "未通过")
    if failed:
        print("未通过检查项:", ", ".join(failed))
    print("证据文件:", str(out_path))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
