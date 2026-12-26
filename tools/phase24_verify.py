"""Phase 24 real three-source one-click switch verification.

Usage:
  python tools/phase24_verify.py
  python tools/phase24_verify.py --skip-native-codex

Starts the real local HTTP host on a fresh database, scans the real local
Codex / Claude / TRAE snapshot data read-only, extracts real development memory
and verifies:
- source/target selection options and six directions (Codex/Claude/TRAE)
- Passport build from unified sessions + development memory with checksums
- Claude workspace, TRAE workspace + MCP, Codex opt-out material fallback
- failure degradation with explicit reasons
- TRAE Hooks one-time context injection through the real collector subprocess
- Codex experimental new-thread capability with synthetic minimal context
- source fingerprints unchanged

No source file is modified; target worktrees are created from a controlled
local verification git repository to protect the real project working tree.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import codex_native as cnx  # noqa: E402
import passport_common as pc  # noqa: E402
import switch_engine as sw  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_verify import (  # noqa: E402
    HttpConsole,
    StubDialogs,
    changed_between,
    snapshot_sources,
)


def normalize_ws(text: str) -> str:
    return " ".join((text or "").split())


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=20,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args} failed: {result.stderr}")
    return result.stdout.strip()


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


def make_verify_repo(repo: Path) -> Path:
    if repo.exists():
        force_rmtree(repo)
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "phase24-verify@example.com")
    git(repo, "config", "user.name", "Phase24 Verify")
    (repo / "app.py").write_text("print('phase24 verify repo')\n", encoding="utf-8")
    (repo / "README.md").write_text(
        "# Phase 24 controlled verification repository\n", encoding="utf-8"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "phase24 verify init")
    return repo


def project_message_snippet(db: Path, session_id: str) -> str:
    con = sqlite3.connect(str(db))
    try:
        rows = con.execute(
            "SELECT content FROM messages WHERE session_id=? AND LENGTH(TRIM(content)) >= 8 "
            "ORDER BY seq DESC",
            (session_id,),
        ).fetchall()
    finally:
        con.close()
    for (content,) in rows:
        snippet = normalize_ws(content)[:24]
        if snippet:
            return snippet
    return ""


def run_collector(hooks_db: Path, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / "trae_hooks.py"), "collect", "--db", str(hooks_db)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=20,
        encoding="utf-8",
        errors="replace",
    )


def verify(args) -> tuple[dict, bool]:
    phase_dir = ROOT / "dist" / "phase24"
    phase_dir.mkdir(parents=True, exist_ok=True)
    db = Path(args.db)
    out_path = Path(args.out)
    runtime = Path(args.runtime)
    repo = Path(args.repo)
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

    for candidate in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if candidate.exists():
            candidate.unlink()
    if runtime.exists():
        force_rmtree(runtime)
    runtime.mkdir(parents=True, exist_ok=True)
    make_verify_repo(repo)

    trae_fingerprints = [original_trae] if original_trae.is_file() else []
    if trae_db.resolve() != original_trae.resolve():
        trae_fingerprints.append(trae_db)
    before = snapshot_sources(codex_home, claude_home, trae_fingerprints)

    source_paths = {
        "codex_home": str(codex_home),
        "claude_home": str(claude_home),
        "trae_db": str(trae_db),
    }
    httpd, api, _state = host.create_server(
        0, runtime, StubDialogs(), data_db=db, source_paths=source_paths
    )
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{api.port}"
    checks: dict = {}
    evidence: dict = {
        "phase": 24,
        "generated_at": uc.now_iso(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "paths": {
            "db": str(db),
            "runtime": str(runtime),
            "verify_repo": str(repo),
            "trae_source": str(trae_db),
            "original_trae_snapshot": str(original_trae),
            "codex_home": str(codex_home),
            "claude_home": str(claude_home),
        },
        "directions": {},
        "checks": checks,
    }
    try:
        client = HttpConsole(base, api.token)
        scan_job = client.start_and_wait("unified/scan", {}, timeout=120)
        evidence["scan"] = {
            "status": scan_job.get("status"),
            "result": scan_job.get("result"),
            "error": scan_job.get("error"),
        }
        checks["real_scan_succeeded"] = scan_job.get("status") == "succeeded"
        overview = client.ok("unified/overview", {})
        evidence["overview_counts"] = overview["counts"]
        checks["real_data_present"] = (
            overview["counts"].get("sessions", 0) > 0
            and overview["counts"].get("messages", 0) > 0
        )

        memory_empty = client.ok("unified/memory", {})
        projects = memory_empty.get("projects") or []
        target = next((p for p in projects if p.get("name") == "AgentTransfer"), None)
        if target is None and projects:
            target = max(
                projects, key=lambda p: (p.get("session_count") or 0, p.get("name") or "")
            )
        if target is None:
            raise RuntimeError("没有可用于一键切换验收的真实项目")
        project_id = target["id"]
        evidence["target_project"] = target
        extract = client.ok("unified/memory-extract", {"project_id": project_id}, timeout=120)
        evidence["extraction_merge"] = extract.get("merge")
        checks["real_memory_extracted"] = (
            (extract.get("merge", {}).get("requirements", {}).get("created", 0) or 0) > 0
            and (extract.get("merge", {}).get("decisions", {}).get("created", 0) or 0) > 0
        )

        options = client.ok("unified/switch-options", {"project_id": project_id})
        evidence["options_summary"] = {
            "directions": [
                {
                    "direction": item["direction"],
                    "primary_automation_level": item["primary_automation_level"],
                    "fallback_automation_level": item["fallback_automation_level"],
                }
                for item in options.get("directions") or []
            ],
            "targets": [
                {
                    "id": item["id"],
                    "primary_target": item["primary_target"],
                    "primary_automation_level": item["primary_automation_level"],
                    "primary_capability": item.get("primary_capability"),
                }
                for item in options.get("targets") or []
            ],
            "context_modes": [item["id"] for item in options.get("context_modes") or []],
            "hooks_research": options.get("hooks_research"),
        }
        checks["six_directions_declared"] = len(options.get("directions") or []) == 6
        checks["three_targets_declared"] = {
            item["id"] for item in options.get("targets") or []
        } == {"codex", "claude", "trae"}
        by_source = options.get("sessions_by_source") or {}
        chosen = {}
        for source in ("codex", "claude", "trae"):
            items = [s for s in by_source.get(source) or [] if (s.get("message_count") or 0) > 0]
            if not items:
                raise RuntimeError(f"真实项目缺少可切换的 {source} 会话")
            chosen[source] = max(
                items,
                key=lambda s: (
                    s.get("message_count") or 0,
                    s.get("updated_at") or "",
                    s.get("id") or "",
                ),
            )
        evidence["chosen_sessions"] = {
            source: {
                "id": item["id"],
                "source_session_id": item.get("source_session_id"),
                "title": item.get("title"),
                "message_count": item.get("message_count"),
            }
            for source, item in chosen.items()
        }
        checks["all_three_source_sessions_available"] = len(chosen) == 3
        checks["real_sessions_have_messages"] = all(
            (item.get("message_count") or 0) > 0 for item in chosen.values()
        )

        snippets = {
            source: project_message_snippet(db, item["id"])
            for source, item in chosen.items()
        }
        evidence["source_message_snippets"] = snippets
        checks["real_source_snippets_selected"] = all(snippets.values())

        expected_levels = {
            "claude": "claude_workspace",
            "trae": "trae_workspace_mcp",
            "codex": "generic_materials",
        }
        expected_preview_levels = {
            "claude": "claude_workspace",
            "trae": "trae_workspace_mcp",
            "codex": "experimental_codex_thread",
        }
        expected_dispatch = {
            "claude": "claude_workspace",
            "trae": "trae_workspace",
            "codex": "generic",
        }
        hooks_db = runtime / "trae-hooks.db"
        hook_result = None
        for source in sw.TOOLS:
            for target in sw.TOOLS:
                if source == target:
                    continue
                direction = f"{source}_to_{target}"
                session = chosen[source]
                preview_body = {
                    "project_id": project_id,
                    "source": source,
                    "target": target,
                    "session_ids": [session["id"]],
                    "repo": str(repo),
                    "context_mode": "standard",
                    "execute_native": target != "codex",
                }
                preview = client.ok("unified/switch-preview", preview_body, timeout=60)
                run_body = {
                    "project_id": project_id,
                    "source": source,
                    "target": target,
                    "session_ids": [session["id"]],
                    "repo": str(repo),
                    "context_mode": "standard",
                    "execute_native": target != "codex",
                    "accept_git_snapshot": True,
                    "arm_trae_hooks": target == "trae",
                }
                result = client.ok("unified/switch-run", run_body, timeout=180)
                handoff = Path(result["artifacts"]["handoff_file"])
                handoff_text = handoff.read_text(encoding="utf-8") if handoff.is_file() else ""
                norm_handoff = normalize_ws(handoff_text)
                snippet = normalize_ws(snippets[source])
                checks[f"{direction}_preview_plan"] = (
                    preview["direction"] == direction
                    and preview["plan"]["primary_automation_level"]
                    == expected_preview_levels[target]
                    and preview["totals"]["messages"] >= session["message_count"]
                    and preview["memory"]["counts"]["requirements"] > 0
                )
                checks[f"{direction}_status_and_level"] = (
                    result["status"] == "success"
                    and result["automation_level"] == expected_levels[target]
                    and result["target_dispatch"] == expected_dispatch[target]
                )
                checks[f"{direction}_passport_valid"] = (
                    Path(result["artifacts"]["passport_dir"]).is_dir()
                    and (Path(result["artifacts"]["passport_dir"]) / "manifest.json").is_file()
                    and result["passport"]["checksum_verified"] is True
                    and result["passport"]["turn_count"] > 0
                )
                checks[f"{direction}_context_contains_real_snippet"] = bool(
                    snippet and snippet in norm_handoff
                )
                checks[f"{direction}_transfer_recorded"] = bool(result.get("transfer_id"))
                target_checks = {
                    "handoff_file": str(handoff),
                    "handoff_chars": len(handoff_text),
                    "has_real_snippet": bool(snippet and snippet in norm_handoff),
                }
                workspace = result["artifacts"].get("workspace")
                if target == "claude":
                    claude_md = Path(workspace) / "CLAUDE.md"
                    target_checks["workspace"] = workspace
                    target_checks["claude_md"] = str(claude_md)
                    target_checks["claude_entry_ok"] = (
                        claude_md.is_file()
                        and "AGENTTRANSFER_HANDOFF.md" in claude_md.read_text(encoding="utf-8")
                    )
                    checks[f"{direction}_claude_workspace_entry"] = target_checks["claude_entry_ok"]
                elif target == "trae":
                    rules = Path(workspace) / ".trae" / "rules" / "agenttransfer_handoff.md"
                    mcp = Path(workspace) / ".trae" / "mcp.json"
                    target_checks.update(
                        {
                            "workspace": workspace,
                            "rules_file": str(rules),
                            "mcp_file": str(mcp),
                            "mcp_status": (
                                (result["attach"].get("host_integrations") or {})
                                .get("trae_mcp", {})
                                .get("status")
                            ),
                            "rules_ok": rules.is_file(),
                            "mcp_ok": mcp.is_file(),
                        }
                    )
                    checks[f"{direction}_trae_workspace_mcp"] = (
                        rules.is_file()
                        and mcp.is_file()
                        and target_checks["mcp_status"] in ("configured", "unchanged")
                    )
                    hooks = result.get("hooks_injection") or {}
                    target_checks["hooks_injection"] = {
                        "status": hooks.get("status"),
                        "event_type": hooks.get("event_type"),
                        "pending_id": hooks.get("pending_id"),
                        "hooks_db": hooks.get("hooks_db"),
                    }
                    checks[f"{direction}_hooks_armed"] = hooks.get("status") == "armed"
                else:
                    output_dir = Path(result["artifacts"]["output_dir"])
                    agents_md = output_dir / "AGENTS.md"
                    target_checks.update(
                        {
                            "output_dir": str(output_dir),
                            "agents_md": str(agents_md),
                            "agents_md_ok": agents_md.is_file(),
                            "fallback_used": result["fallback_used"],
                            "fallback_reason": result["fallback_reason"],
                        }
                    )
                    checks[f"{direction}_codex_material_fallback"] = (
                        agents_md.is_file()
                        and result["fallback_used"] is True
                        and result["degraded"] is False
                        and result["automation_label"].startswith("材料目录")
                    )
                evidence["directions"][direction] = {
                    "source": source,
                    "target": target,
                    "status": result["status"],
                    "automation_level": result["automation_level"],
                    "automation_label": result["automation_label"],
                    "degraded": result["degraded"],
                    "fallback_used": result["fallback_used"],
                    "fallback_reason": result["fallback_reason"],
                    "switch_id": result["switch_id"],
                    "transfer_id": result.get("transfer_id"),
                    "passport": result["passport"],
                    "context_stats": (result.get("context") or {}).get("stats"),
                    "artifacts": {
                        "passport_dir": result["artifacts"]["passport_dir"],
                        "workspace": result["artifacts"].get("workspace"),
                        "materials_dir": result["artifacts"].get("materials_dir"),
                        "output_dir": result["artifacts"].get("output_dir"),
                        "handoff_file": str(handoff),
                    },
                    "target_checks": target_checks,
                    "warnings": result.get("warnings") or [],
                }
                if target == "trae" and source == "codex":
                    hook_result = result
        checks["six_directions_all_verified"] = all(
            checks.get(f"{direction}_status_and_level")
            and checks.get(f"{direction}_passport_valid")
            and checks.get(f"{direction}_context_contains_real_snippet")
            and checks.get(f"{direction}_transfer_recorded")
            for direction in evidence["directions"]
        )

        # TRAE hooks one-time injection through the real collector subprocess
        if hook_result is not None:
            hooks_info = hook_result["hooks_injection"]
            ws = Path(hook_result["artifacts"]["workspace"])
            payload = {
                "hook_event_name": "SessionStart",
                "session_id": "phase24-real-switch-session",
                "cwd": str(ws),
                "workspace_roots": [str(ws)],
            }
            first = run_collector(hooks_db, payload)
            second = run_collector(hooks_db, payload)
            parsed = None
            try:
                parsed = json.loads(first.stdout) if first.stdout.strip() else None
            except json.JSONDecodeError:
                parsed = None
            injected_ok = bool(
                parsed
                and parsed.get("hookSpecificOutput", {}).get("hookEventName") == "SessionStart"
                and normalize_ws(snippets["codex"])
                in normalize_ws(parsed.get("hookSpecificOutput", {}).get("additionalContext", ""))
            )
            consumed = [
                item for item in th.list_once_context(hooks_db, include_consumed=True)
                if item["event_type"] == "SessionStart"
            ]
            evidence["trae_hooks_injection"] = {
                "switch_hooks": hooks_info,
                "hooks_db": str(hooks_db),
                "first_exit": first.returncode,
                "first_stdout_chars": len(first.stdout),
                "first_event": (
                    parsed.get("hookSpecificOutput", {}).get("hookEventName")
                    if parsed
                    else None
                ),
                "injected_context_contains_real_snippet": injected_ok,
                "second_stdout_empty": second.stdout.strip() == "",
                "consumed_rows": consumed[-2:],
            }
            checks["trae_hooks_once_injection_verified"] = (
                hooks_info.get("status") == "armed"
                and first.returncode == 0
                and injected_ok
                and second.stdout.strip() == ""
                and any(item["status"] == "consumed" for item in consumed)
            )
        else:
            checks["trae_hooks_once_injection_verified"] = False

        # Failure degradation on real data: invalid Codex binary and non-git repo
        degraded_codex = client.ok(
            "unified/switch-run",
            {
                "project_id": project_id,
                "source": "trae",
                "target": "codex",
                "session_ids": [chosen["trae"]["id"]],
                "repo": str(repo),
                "context_mode": "compact",
                "execute_native": True,
                "codex_bin": str(phase_dir / "missing-codex.exe"),
            },
            timeout=60,
        )
        non_git = phase_dir / "non-git-target"
        if non_git.exists():
            force_rmtree(non_git)
        non_git.mkdir(parents=True)
        degraded_workspace = client.ok(
            "unified/switch-run",
            {
                "project_id": project_id,
                "source": "claude",
                "target": "trae",
                "session_ids": [chosen["claude"]["id"]],
                "repo": str(non_git),
                "context_mode": "compact",
            },
            timeout=60,
        )
        evidence["degradation"] = {
            "codex_unavailable": {
                "status": degraded_codex["status"],
                "degraded": degraded_codex["degraded"],
                "fallback_used": degraded_codex["fallback_used"],
                "fallback_reason": degraded_codex["fallback_reason"],
                "automation_level": degraded_codex["automation_level"],
                "output_dir": degraded_codex["artifacts"].get("output_dir"),
                "handoff_file": degraded_codex["artifacts"].get("handoff_file"),
            },
            "workspace_non_git": {
                "status": degraded_workspace["status"],
                "degraded": degraded_workspace["degraded"],
                "fallback_used": degraded_workspace["fallback_used"],
                "fallback_reason": degraded_workspace["fallback_reason"],
                "automation_level": degraded_workspace["automation_level"],
                "output_dir": degraded_workspace["artifacts"].get("output_dir"),
                "handoff_file": degraded_workspace["artifacts"].get("handoff_file"),
            },
        }
        checks["codex_unavailable_degrades_to_materials"] = (
            degraded_codex["status"] == "degraded"
            and degraded_codex["degraded"] is True
            and degraded_codex["fallback_used"] is True
            and degraded_codex["automation_level"] == "generic_materials"
            and bool(degraded_codex["fallback_reason"])
            and Path(degraded_codex["artifacts"]["handoff_file"]).is_file()
        )
        checks["non_git_workspace_degrades_to_materials"] = (
            degraded_workspace["status"] == "degraded"
            and degraded_workspace["fallback_used"] is True
            and degraded_workspace["automation_level"] == "generic_materials"
            and degraded_workspace["fallback_reason"] == "not_git_repo"
            and Path(degraded_workspace["artifacts"]["handoff_file"]).is_file()
        )

        # Codex experimental new thread: real execution with a minimal synthetic context,
        # then delete the verification thread to avoid leaving test threads behind.
        if args.skip_native_codex:
            evidence["codex_native_thread"] = {"skipped": True, "reason": "--skip-native-codex"}
            checks["codex_native_thread_real_check"] = False
        else:
            native_db = phase_dir / "codex-native-fixture.db"
            for candidate in (
                native_db,
                Path(str(native_db) + "-wal"),
                Path(str(native_db) + "-shm"),
            ):
                if candidate.exists():
                    candidate.unlink()
            us.ensure_schema(native_db)
            ud.index_bundle(
                native_db,
                {
                    "source": "claude",
                    "source_session_id": "cl-p24-native",
                    "title": "Phase24 Codex 新线程最小验收样本",
                    "created_at": "2026-12-10T09:00:00+08:00",
                    "updated_at": "2026-12-10T09:00:02+08:00",
                    "capture_method": "phase24_native_fixture",
                    "capture_status": "captured",
                    "project_candidates": [str(repo)],
                    "messages": [
                        {
                            "role": "user",
                            "content": "Phase24 Codex 新线程验收：请继续实现预约模块，保持默认预约时间 60 分钟。",
                            "timestamp": "2026-12-10T09:00:01+08:00",
                            "seq": 1,
                        },
                        {
                            "role": "assistant",
                            "content": "已记录 Phase24 交接上下文，准备在 Codex 新线程继续。",
                            "timestamp": "2026-12-10T09:00:02+08:00",
                            "seq": 2,
                        },
                    ],
                },
            )
            native_project = ud.list_projects(native_db, with_counts=True)[0]
            native_session = ud.list_sessions(native_db, project_id=native_project["id"])[0]
            native_result = sw.run_switch(
                native_db,
                project_id=native_project["id"],
                source="claude",
                target="codex",
                session_ids=[native_session["id"]],
                repo=repo,
                runtime=runtime / "codex-native-runtime",
                context_mode="compact",
                execute_native=True,
                target_mode="auto",
                dry_run=False,
                codex_home=codex_home,
                codex_timeout=120.0,
            )
            thread_id = (
                (native_result.get("attach") or {}).get("native_thread") or {}
            ).get("thread_id")
            cleanup = {"attempted": False, "deleted": False, "error": None}
            if native_result.get("automation_level") == "experimental_codex_thread" and thread_id:
                cleanup["attempted"] = True
                try:
                    with cnx.CodexAppServerClient(
                        codex_bin=None,
                        codex_home=codex_home,
                        cwd=repo,
                        timeout=30.0,
                    ) as app_client:
                        app_client.request(
                            "thread/delete", {"threadId": thread_id}, timeout=30.0
                        )
                    cleanup["deleted"] = True
                except Exception as exc:  # noqa: BLE001
                    cleanup["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            evidence["codex_native_thread"] = {
                "status": native_result.get("status"),
                "automation_level": native_result.get("automation_level"),
                "automation_label": native_result.get("automation_label"),
                "fallback_reason": native_result.get("fallback_reason"),
                "primary_error": native_result.get("primary_error"),
                "native_thread": (native_result.get("attach") or {}).get("native_thread"),
                "injection": {
                    key: value
                    for key, value in (
                        (native_result.get("attach") or {}).get("injection") or {}
                    ).items()
                    if key
                    in (
                        "method",
                        "executed",
                        "item_count",
                        "item_counts",
                        "injected",
                        "batches",
                        "plan_sha256",
                        "readback",
                        "readback_counts",
                        "canary",
                        "tool_items",
                    )
                },
                "switch_id": native_result.get("switch_id"),
                "cleanup": cleanup,
            }
            checks["codex_native_thread_real_check"] = (
                native_result.get("status") == "success"
                and native_result.get("automation_level") == "experimental_codex_thread"
                and bool(thread_id)
                and (native_result.get("attach") or {}).get("injection", {}).get("executed")
                is True
                and ((native_result.get("attach") or {}).get("injection") or {}).get("injected", 0) >= 2
                and cleanup["deleted"] is True
            )

        # real transfer history rows
        transfers = client.ok("unified/transfers", {"limit": 100})
        switch_rows = [
            item for item in transfers.get("items") or [] if item.get("kind") == "switch_tool"
        ]
        evidence["transfer_history"] = {
            "total": len(transfers.get("items") or []),
            "switch_tool_count": len(switch_rows),
            "statuses": sorted({item.get("status") for item in switch_rows}),
            "sample": switch_rows[0] if switch_rows else None,
        }
        checks["switch_transfers_recorded"] = len(switch_rows) >= 6

        after = snapshot_sources(codex_home, claude_home, trae_fingerprints)
        changed = changed_between(before, after)
        evidence["source_fingerprints"] = {
            "before": before,
            "after": after,
            "changed": changed,
        }
        checks["source_files_unchanged"] = not changed
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass

    evidence["check_list"] = [
        {"name": name, "passed": bool(value)} for name, value in checks.items()
    ]
    evidence["passed"] = sum(1 for value in checks.values() if value)
    evidence["total"] = len(checks)
    evidence["failed_checks"] = [name for name, value in checks.items() if not value]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return evidence, all(checks.values())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=str(ROOT / "dist" / "phase24" / "agenttransfer-phase24.db"))
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase24" / "phase24-verification.json"))
    parser.add_argument("--runtime", default=str(ROOT / "dist" / "phase24" / "runtime"))
    parser.add_argument("--repo", default=str(ROOT / "dist" / "phase24" / "verify-repo"))
    parser.add_argument("--codex-home", default="")
    parser.add_argument("--claude-home", default="")
    parser.add_argument("--trae-db", default="")
    parser.add_argument("--skip-native-codex", action="store_true")
    args = parser.parse_args()
    evidence, passed = verify(args)
    if passed:
        print(f"Phase 24 真实验收：通过（{evidence['passed']}/{evidence['total']} 项）")
        print(f"证据：{args.out}")
        return 0
    print(f"Phase 24 真实验收：未通过（{evidence['passed']}/{evidence['total']} 项）")
    for name in evidence["failed_checks"]:
        print(f"  - 未通过：{name}")
    print(f"证据：{args.out}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
