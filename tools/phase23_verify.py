"""Phase 23 real-data verification for development memory and evidence management.

Usage:
  python tools/phase23_verify.py
  python tools/phase23_verify.py --db dist/phase23/agenttransfer-phase23.db \
      --out dist/phase23/phase23-verification.json

Starts the real local HTTP host on a fresh database, scans the real local
Codex / Claude / TRAE snapshot data read-only through the same API routes used
by the desktop console, then verifies:
- three-source draft extraction into development memory
- every extracted memory item jumps back to an existing session / message / quote
- idempotent re-extraction and preservation of user-confirmed / edited items
- requirement statuses and decision timeline persisted in the unified DB
- compact / standard / archive context bundles, token estimation and budget trim
- unchanged source file fingerprints

No source data is modified and nothing is fabricated when a check fails.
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
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import dev_memory as dm  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_verify import (  # noqa: E402
    HttpConsole,
    StubDialogs,
    changed_between,
    snapshot_sources,
)


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def verify_evidence(db: Path, project_id: str) -> dict:
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        sessions = {row["id"]: dict(row) for row in con.execute("SELECT * FROM sessions").fetchall()}
        messages = {
            row["id"]: dict(row)
            for row in con.execute(
                "SELECT id, session_id, role, content, source FROM messages"
            ).fetchall()
        }
        project_clause = "project_id=?"
        req_rows = [dict(row) for row in con.execute("SELECT * FROM requirements WHERE project_id=?", (project_id,)).fetchall()]
        dec_rows = [dict(row) for row in con.execute("SELECT * FROM decisions WHERE project_id=?", (project_id,)).fetchall()]
        task_rows = [dict(row) for row in con.execute("SELECT * FROM tasks WHERE project_id=?", (project_id,)).fetchall()]
        evidence_rows = [dict(row) for row in con.execute("SELECT * FROM evidence WHERE project_id=?", (project_id,)).fetchall()]
    finally:
        con.close()

    errors: list[str] = []
    checked_items = 0
    checked_evidence = 0
    for owner_type, rows in (("requirement", req_rows), ("decision", dec_rows), ("task", task_rows)):
        for row in rows:
            checked_items += 1
            evidence = json.loads(row.get("evidence_json") or "[]")
            if not isinstance(evidence, list) or not evidence:
                errors.append(f"{owner_type}:{row['id']} 缺少证据")
                continue
            for ev in evidence:
                checked_evidence += 1
                session_id = ev.get("session_id")
                message_id = ev.get("message_id")
                quote = normalize_ws(ev.get("quote") or "")
                if not session_id or session_id not in sessions:
                    errors.append(f"{owner_type}:{row['id']} 证据会话不存在: {session_id}")
                    continue
                message = messages.get(message_id)
                if not message:
                    errors.append(f"{owner_type}:{row['id']} 证据消息不存在: {message_id}")
                    continue
                if message.get("session_id") != session_id:
                    errors.append(f"{owner_type}:{row['id']} 证据消息与会话不匹配: {message_id}")
                if not quote:
                    errors.append(f"{owner_type}:{row['id']} 证据引用为空")
                    continue
                content = normalize_ws(message.get("content") or "")
                prefix = quote.rstrip("…").strip()
                if not prefix or prefix not in content:
                    errors.append(
                        f"{owner_type}:{row['id']} 证据引用不在原消息中: {quote[:40]}"
                    )
    return {
        "checked_items": checked_items,
        "checked_evidence": checked_evidence,
        "evidence_table_rows": len(evidence_rows),
        "errors": errors[:30],
        "error_count": len(errors),
        "passed": len(errors) == 0 and checked_items > 0 and checked_evidence > 0,
    }


def verify(args) -> tuple[dict, bool]:
    phase_dir = ROOT / "dist" / "phase23"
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
        "phase": 23,
        "generated_at": uc.now_iso(),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "paths": {
            "db": str(db),
            "runtime": str(runtime),
            "trae_source": str(trae_db),
            "original_trae_snapshot": str(original_trae),
            "codex_home": str(codex_home),
            "claude_home": str(claude_home),
        },
    }
    try:
        client = HttpConsole(base, api.token)
        # 1. scan real sources through the product API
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
        source_counts = {
            item.get("source") or item.get("id"): item.get("session_count")
            for item in overview.get("sources") or []
        }
        evidence["overview_sources"] = overview.get("sources")

        # 2. choose target real project (AgentTransfer if present, else largest)
        memory_empty = client.ok("unified/memory", {})
        projects = memory_empty.get("projects") or []
        target = next((p for p in projects if p.get("name") == "AgentTransfer"), None)
        if target is None and projects:
            target = max(projects, key=lambda p: (p.get("session_count") or 0, p.get("name") or ""))
        if target is None:
            raise RuntimeError("没有可用于开发记忆验收的真实项目")
        project_id = target["id"]
        evidence["target_project"] = target
        checks["target_project_selected"] = bool(project_id)

        # 3. initial memory is empty, then extract from real three sources
        checks["memory_starts_empty"] = all(
            (memory_empty.get("counts", {}).get(k) or 0) == 0
            for k in ("requirements", "decisions", "tasks", "evidence")
        )
        started = time.time()
        report = client.ok("unified/memory-extract", {"project_id": project_id}, timeout=120)
        elapsed = round(time.time() - started, 3)
        evidence["extraction_report"] = report
        evidence["extraction_elapsed_seconds"] = elapsed
        project_report = {
            "sessions_scanned": report.get("sessions_scanned"),
            "messages_scanned": report.get("messages_scanned"),
            "sources": report.get("sources"),
            "merge": report.get("merge"),
            "limitations": report.get("limitations"),
        }
        evidence["extraction_summary"] = project_report
        checks["three_sources_extracted"] = set(report.get("sources") or {}) >= {"codex", "claude", "trae"}
        checks["real_sessions_messages_scanned"] = (
            (report.get("sessions_scanned") or 0) > 0
            and (report.get("messages_scanned") or 0) > 0
        )
        checks["real_memory_created"] = (
            (report.get("merge", {}).get("requirements", {}).get("created", 0) or 0) > 0
            and (report.get("merge", {}).get("evidence_written", 0) or 0) > 0
        )

        view = client.ok("unified/memory", {"project_id": project_id})
        requirements = view.get("requirements") or []
        decisions = view.get("decisions") or []
        tasks = view.get("tasks") or []
        counts = view.get("counts") or {}
        evidence["memory_counts"] = {
            "requirements": len(requirements),
            "requirements_by_status": counts.get("requirements_by_status"),
            "requirements_by_kind": counts.get("requirements_by_kind"),
            "decisions": len(decisions),
            "decisions_by_status": counts.get("decisions_by_status"),
            "tasks": len(tasks),
            "conflicts": len(view.get("conflicts") or []),
            "evidence": counts.get("evidence"),
        }
        checks["valid_memory_statuses"] = all(
            item.get("status") in dm.STATUSES for item in requirements + decisions
        ) and all(item.get("kind") in dm.KINDS for item in requirements)
        checks["requirement_and_decision_memory_present"] = len(requirements) > 0 and len(decisions) > 0
        checks["extraction_preserves_no_demo"] = "demo" not in json.dumps(
            [r.get("content") for r in requirements[:20]], ensure_ascii=False
        ).lower()

        # 4. evidence traceability (session_id + message_id + quote in raw message)
        trace = verify_evidence(db, project_id)
        evidence["evidence_traceability"] = trace
        checks["evidence_traceability"] = trace["passed"]

        # 5. idempotent re-extraction
        report2 = client.ok("unified/memory-extract", {"project_id": project_id}, timeout=120)
        view2 = client.ok("unified/memory", {"project_id": project_id})
        evidence["reextract"] = {
            "merge": report2.get("merge"),
            "counts": {
                "requirements": len(view2.get("requirements") or []),
                "decisions": len(view2.get("decisions") or []),
                "tasks": len(view2.get("tasks") or []),
                "evidence": view2.get("counts", {}).get("evidence"),
            },
        }
        checks["reextract_idempotent"] = (
            (report2.get("merge", {}).get("requirements", {}).get("created", 0) or 0) == 0
            and (report2.get("merge", {}).get("decisions", {}).get("created", 0) or 0) == 0
            and len(view2.get("requirements") or []) == len(requirements)
            and len(view2.get("decisions") or []) == len(decisions)
            and len(view2.get("tasks") or []) == len(tasks)
        )

        # 6. three context modes + token estimation + budget trim on real data
        compact = client.ok("unified/memory-context", {"project_id": project_id, "mode": "compact"})
        standard = client.ok(
            "unified/memory-context",
            {"project_id": project_id, "mode": "standard", "recent_messages": 20},
        )
        archive = client.ok("unified/memory-context", {"project_id": project_id, "mode": "archive"})
        con = sqlite3.connect(str(db))
        try:
            project_messages = con.execute(
                "SELECT COUNT(*) FROM messages m JOIN sessions s ON s.id=m.session_id WHERE s.project_id=?",
                (project_id,),
            ).fetchone()[0]
            first_msg = con.execute(
                "SELECT content FROM messages m JOIN sessions s ON s.id=m.session_id "
                "WHERE s.project_id=? AND LENGTH(TRIM(content)) >= 12 ORDER BY s.id, m.seq LIMIT 1",
                (project_id,),
            ).fetchone()
        finally:
            con.close()
        archive_snippet = normalize_ws((first_msg[0] if first_msg else ""))[:16]
        budget = int(compact["stats"]["estimated_tokens"]) + 600
        trimmed = client.ok(
            "unified/memory-context",
            {
                "project_id": project_id,
                "mode": "standard",
                "recent_messages": 20,
                "max_tokens": budget,
            },
        )
        archive_budget = client.ok(
            "unified/memory-context",
            {"project_id": project_id, "mode": "archive", "max_tokens": 10},
        )
        context_summary = {
            "project_message_count": project_messages,
            "compact": {
                "label": compact["mode_label"],
                "tokens": compact["stats"]["estimated_tokens"],
                "chars": compact["stats"]["chars"],
                "messages": compact["stats"]["message_count"],
                "requirements": compact["stats"]["requirement_count"],
                "decisions": compact["stats"]["decision_count"],
                "sections": [s["key"] for s in compact["sections"]],
            },
            "standard": {
                "label": standard["mode_label"],
                "tokens": standard["stats"]["estimated_tokens"],
                "chars": standard["stats"]["chars"],
                "messages": standard["stats"]["message_count"],
                "total_messages": standard["stats"]["total_message_count"],
                "sections": [s["key"] for s in standard["sections"]],
            },
            "archive": {
                "label": archive["mode_label"],
                "tokens": archive["stats"]["estimated_tokens"],
                "chars": archive["stats"]["chars"],
                "messages": archive["stats"]["message_count"],
                "total_messages": archive["stats"]["total_message_count"],
                "sections": [s["key"] for s in archive["sections"]],
            },
            "budget_trim": {
                "budget": budget,
                "tokens": trimmed["stats"]["estimated_tokens"],
                "within_budget": trimmed["within_budget"],
                "truncated": trimmed["truncated"],
                "dropped_messages": trimmed["dropped_messages"],
                "dropped_items": trimmed["dropped_items"],
                "notes": trimmed["notes"],
            },
            "archive_over_budget": {
                "within_budget": archive_budget["within_budget"],
                "truncated": archive_budget["truncated"],
                "messages": archive_budget["stats"]["message_count"],
                "limitations": archive_budget["limitations"],
            },
            "estimation_method": archive["estimation"]["method"],
            "estimation_description": archive["estimation"]["description"],
        }
        evidence["context"] = context_summary
        checks["compact_has_no_raw_messages"] = compact["messages"] == [] and compact["stats"]["message_count"] == 0
        checks["standard_recent_messages_limited"] = (
            0 < standard["stats"]["message_count"] <= min(20, project_messages)
        )
        checks["archive_contains_all_project_messages"] = (
            archive["stats"]["message_count"] == project_messages
            and archive["stats"]["total_message_count"] == project_messages
        )
        checks["context_tokens_ordered"] = (
            0 < compact["stats"]["estimated_tokens"] < standard["stats"]["estimated_tokens"]
            < archive["stats"]["estimated_tokens"]
        )
        checks["token_estimation_matches_text"] = all(
            bundle["stats"]["estimated_tokens"] == dm.estimate_tokens(bundle["text"])
            for bundle in (compact, standard, archive)
        )
        checks["estimation_method_disclosed"] = (
            archive["estimation"]["method"] == dm.TOKEN_ESTIMATE_METHOD
            and "token" in archive["estimation"]["description"].lower()
        )
        checks["standard_budget_trim_works"] = (
            trimmed["stats"]["estimated_tokens"] <= budget
            and trimmed["within_budget"] is True
            and trimmed["truncated"] is True
            and trimmed["dropped_messages"] > 0
        )
        checks["archive_does_not_truncate_on_budget"] = (
            archive_budget["stats"]["message_count"] == project_messages
            and archive_budget["truncated"] is False
            and archive_budget["within_budget"] is False
            and "archive_exceeds_budget_not_truncated" in archive_budget["limitations"]
        )
        checks["archive_contains_real_message_text"] = bool(
            archive_snippet and archive_snippet in normalize_ws(archive["text"])
        )

        # 7. user confirmation + edit on a real extracted draft, then re-extract preserves it
        draft = next(
            (r for r in requirements if r.get("status") == "draft" and r.get("kind") != "issue"),
            None,
        ) or next((r for r in requirements if r.get("status") == "draft"), None)
        if draft is None:
            raise RuntimeError("真实数据中没有待确认草稿，无法验证用户确认与编辑")
        original_content = draft["content"]
        edited_content = original_content + "（第二十三阶段验收人工确认）"
        confirmed = client.ok(
            "unified/memory-update",
            {"entity_type": "requirement", "id": draft["id"], "patch": {"status": "active"}},
        )
        edited = client.ok(
            "unified/memory-update",
            {
                "entity_type": "requirement",
                "id": draft["id"],
                "patch": {
                    "content": edited_content,
                    "rationale": "phase23 真实验收：用户确认并编辑草稿",
                    "status": "active",
                },
            },
        )
        view3 = client.ok("unified/memory", {"project_id": project_id})
        locked_after_edit = next(r for r in view3["requirements"] if r["id"] == draft["id"])
        revision_actions = [
            rev["action"] for rev in view3.get("revisions") or [] if rev.get("entity_id") == draft["id"]
        ]
        report3 = client.ok("unified/memory-extract", {"project_id": project_id}, timeout=120)
        view4 = client.ok("unified/memory", {"project_id": project_id})
        preserved = next(r for r in view4["requirements"] if r["id"] == draft["id"])
        evidence["user_review"] = {
            "requirement_id": draft["id"],
            "original_content": original_content,
            "edited_content": edited_content,
            "confirmed_status": confirmed["item"]["status"],
            "edited_status": edited["item"]["status"],
            "edited_metadata": edited["item"].get("metadata"),
            "revision_actions": revision_actions,
            "reextract_preserved": {
                "status": preserved["status"],
                "content": preserved["content"],
                "confirmed_by": preserved["confirmed_by"],
            },
            "reextract_merge": report3.get("merge"),
        }
        checks["user_confirm_and_edit_persisted"] = (
            locked_after_edit["status"] == "active"
            and locked_after_edit["confirmed_by"] == "user"
            and locked_after_edit["content"] == edited_content
            and locked_after_edit["rationale"] == "phase23 真实验收：用户确认并编辑草稿"
            and locked_after_edit["metadata"].get("user_locked") is True
            and locked_after_edit["metadata"].get("edited_by_user") is True
            and "confirm" in revision_actions
            and "edit" in revision_actions
        )
        checks["user_review_survives_reextract"] = (
            preserved["status"] == "active"
            and preserved["content"] == edited_content
            and preserved["confirmed_by"] == "user"
            and (report3.get("merge", {}).get("requirements", {}).get("preserved_locked", 0) or 0) >= 1
            and len(view4.get("requirements") or []) == len(requirements)
        )

        # 8. source fingerprints unchanged
        after = snapshot_sources(codex_home, claude_home, trae_fingerprints)
        changed = changed_between(before, after)
        evidence["source_fingerprints"] = {
            "before": before,
            "after": after,
            "changed": changed,
        }
        checks["source_files_unchanged"] = changed == []

        evidence["checks"] = checks
        evidence["passed"] = all(checks.values())
        evidence["failed_checks"] = [key for key, value in checks.items() if not value]
    finally:
        httpd.shutdown()
        httpd.server_close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = bool(evidence.get("passed"))
    print(f"Phase 23 真实验收：{'通过' if passed else '未通过'}（{sum(1 for v in checks.values() if v)}/{len(checks)} 项）")
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    if evidence.get("failed_checks"):
        print("失败项:", ", ".join(evidence["failed_checks"]))
    print("证据文件:", str(out_path))
    return evidence, passed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 23 real-data verification")
    parser.add_argument("--db", default=str(ROOT / "dist" / "phase23" / "agenttransfer-phase23.db"))
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase23" / "phase23-verification.json"))
    parser.add_argument("--runtime", default=str(ROOT / "dist" / "phase23" / "runtime"))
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
    try:
        _evidence, passed = verify(args)
        return 0 if passed else 1
    except Exception as exc:
        print(f"Phase 23 真实验收异常: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
