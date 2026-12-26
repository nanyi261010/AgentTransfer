"""Phase 21 real-data acceptance verification.

Usage:
  python tools/phase21_verify.py
  python tools/phase21_verify.py --db dist/phase21/agenttransfer-phase21.db \
      --out dist/phase21/phase21-verification.json

The script resets the verification database (unless --keep-db), scans real
local Codex / Claude / TRAE hook data read-only, verifies unified listing,
project association, search, message format and unchanged source files, then
writes a JSON evidence file. It never claims pass for missing sources.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import claude_native as cn  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402

REQUIRED_MESSAGE_KEYS = {
    "id",
    "source",
    "session_id",
    "seq",
    "role",
    "content",
    "timestamp",
    "capture_method",
    "capture_status",
    "source_message_id",
    "content_hash",
    "attachments",
    "limitations",
    "source_ref",
    "turn_index",
}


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
    return {
        "path": str(path),
        "size": stat.st_size,
        "sha256": sha256_file(path),
    }


def snapshot_sources(codex_home: Path, claude_home: Path, trae_db: Path) -> dict:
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
    trae_files = []
    entry = file_fingerprint(trae_db)
    if entry:
        trae_files.append(entry)
    result = {
        "codex": {"files": codex_files},
        "claude": {"files": claude_files},
        "trae": {"files": trae_files},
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


def title_preview(text: str, limit: int = 40) -> str:
    clean = " ".join((text or "").split())
    return clean[:limit]


def search_token(content: str) -> str | None:
    compact = " ".join(content.split()).strip()
    if len(compact) < 8:
        return None
    length = 12 if len(compact) >= 12 else 8
    start = max(0, min(len(compact) - length, len(compact) // 3))
    token = compact[start : start + length].strip()
    if len(token) < 4 or "\n" in token:
        return None
    return token


def pick_search_candidate(db: Path, source: str, sessions: list[dict]):
    candidates = [
        item
        for item in sessions
        if item["source"] == source and int(item.get("message_count") or 0) > 0
    ]
    candidates.sort(key=lambda item: int(item.get("message_count") or 0), reverse=True)
    for session in candidates:
        messages = ud.get_messages(db, session["id"])["messages"]
        for message in messages:
            if message.get("role") != "user":
                continue
            token = search_token(message.get("content") or "")
            if token:
                return session, message, token
    for session in candidates:
        messages = ud.get_messages(db, session["id"])["messages"]
        for message in messages:
            token = search_token(message.get("content") or "")
            if token:
                return session, message, token
    return None


def verify(args) -> tuple[dict, bool]:
    db = Path(args.db)
    out_path = Path(args.out)
    codex_home = Path(args.codex_home) if args.codex_home else Path(
        os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    )
    claude_home = Path(args.claude_home) if args.claude_home else Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")
    )
    trae_db = Path(
        args.trae_db
        or str(ROOT / "dist" / "phase20" / "phase20-events-all.db")
    )

    removed = []
    if not args.keep_db:
        for candidate in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
            if candidate.exists():
                candidate.unlink()
                removed.append(str(candidate))

    before = snapshot_sources(codex_home, claude_home, trae_db)
    report = ud.scan_all(
        db,
        codex_home=codex_home,
        claude_home=claude_home,
        trae_db=trae_db,
        max_sessions=args.max_sessions,
    )
    after = snapshot_sources(codex_home, claude_home, trae_db)
    changed = changed_between(before, after)

    status = ud.get_status(db)
    projects = ud.list_projects(db)
    sessions = ud.list_sessions(db, limit=10000)
    settings = ud.get_capture_settings(db)

    checks: dict = {}
    source_stats: dict = {}
    for source in us.SOURCE_ORDER:
        scan_info = report["sources"][source]
        source_sessions = [s for s in sessions if s["source"] == source]
        with_messages = [s for s in source_sessions if int(s.get("message_count") or 0) > 0]
        sample_rows = sorted(
            with_messages,
            key=lambda item: int(item.get("message_count") or 0),
            reverse=True,
        )[:3]
        source_stats[source] = {
            "detect_status": scan_info["detect_status"],
            "scan_status": scan_info["scan_status"],
            "data_path": scan_info["data_path"],
            "detected": scan_info["detected"],
            "sessions_found": scan_info["sessions_found"],
            "sessions_indexed": scan_info["sessions_indexed"],
            "sessions_skipped": scan_info["sessions_skipped"],
            "sessions_with_messages": len(with_messages),
            "messages_indexed": scan_info["messages_indexed"],
            "tool_calls_indexed": scan_info["tool_calls_indexed"],
            "events_indexed": scan_info["events_indexed"],
            "projects_associated": scan_info["projects_associated"],
            "errors": scan_info["errors"],
            "skipped_reasons": scan_info["skipped_reasons"],
            "limitations_count": len(scan_info.get("limitations") or []),
            "limitations_sample": (scan_info.get("limitations") or [])[:6],
            "sample_sessions": [
                {
                    "id": item["id"],
                    "source_session_id": item["source_session_id"],
                    "project_id": item.get("project_id"),
                    "project_name": item.get("project_name"),
                    "title_preview": title_preview(item.get("title") or ""),
                    "message_count": item["message_count"],
                    "tool_call_count": item["tool_call_count"],
                    "capture_method": item["capture_method"],
                    "capture_status": item["capture_status"],
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                }
                for item in sample_rows
            ],
        }
    checks["three_sources_real_sessions_listed"] = all(
        source_stats[source]["detect_status"] == "available"
        and source_stats[source]["sessions_indexed"] > 0
        and source_stats[source]["sessions_with_messages"] > 0
        for source in us.SOURCE_ORDER
    )
    checks["source_scan_errors_empty"] = all(
        not source_stats[source]["errors"] for source in us.SOURCE_ORDER
    )

    con = None
    try:
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
        db_session_rows = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        db_message_rows = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        db_tool_rows = con.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0]
        db_event_rows = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        unassociated = con.execute(
            "SELECT id, source, source_session_id, limitations_json FROM sessions WHERE project_id IS NULL"
        ).fetchall()
    finally:
        if con is not None:
            con.close()
    unassociated_with_limitation = 0
    for row in unassociated:
        try:
            limitations = json.loads(row[3] or "[]")
        except ValueError:
            limitations = []
        if any("未关联项目" in str(item) or "无法从来源确定项目路径" in str(item) for item in limitations):
            unassociated_with_limitation += 1
    checks["database_counts_consistent"] = (
        integrity == "ok"
        and db_session_rows == len(sessions)
        and db_message_rows == sum(int(item["message_count"]) for item in sessions)
        and db_message_rows == report["totals"]["messages_indexed"]
        and db_tool_rows == sum(int(item["tool_call_count"]) for item in sessions)
        and db_tool_rows == report["totals"]["tool_calls_indexed"]
        and db_event_rows == report["totals"]["events_indexed"]
        and db_session_rows == report["totals"]["sessions_indexed"]
    )
    checks["unassociated_sessions_disclosed"] = len(unassociated) == unassociated_with_limitation

    shared_projects = [
        {
            "id": project["id"],
            "name": project["name"],
            "root_path": project["root_path"],
            "identity_kind": project["identity_kind"],
            "git_root": project.get("git_root"),
            "git_origin_url": project.get("git_origin_url"),
            "sources": project["sources"],
            "session_count": project["session_count"],
            "session_counts_by_source": project["session_counts_by_source"],
            "message_count": project["message_count"],
        }
        for project in projects
        if set(us.SOURCE_ORDER) <= set(project.get("sources") or [])
    ]
    checks["shared_project_links_three_sources"] = bool(shared_projects)

    project_links_ok = True
    link_errors = []
    project_ids = {project["id"] for project in projects}
    for session in sessions:
        if session.get("project_id") and session["project_id"] not in project_ids:
            project_links_ok = False
            link_errors.append(
                f"会话 {session['id']} 引用了不存在的项目 {session['project_id']}"
            )
    if shared_projects:
        shared_id = shared_projects[0]["id"]
        shared_sessions = [s for s in sessions if s["project_id"] == shared_id]
        if {s["source"] for s in shared_sessions} != set(us.SOURCE_ORDER):
            project_links_ok = False
            link_errors.append("共享项目下未同时包含三个来源会话")
        for source in us.SOURCE_ORDER:
            if not any(s["source"] == source and int(s["message_count"]) > 0 for s in shared_sessions):
                project_links_ok = False
                link_errors.append(f"共享项目下 {source} 没有带消息的会话")
    else:
        project_links_ok = False
        link_errors.append("未找到同时关联三个来源的共享项目")
    checks["project_links_valid"] = project_links_ok

    format_violations = []
    checked_messages = 0
    checked_tool_calls = 0
    sessions_by_id = {item["id"]: item for item in sessions}
    for session in sessions:
        data = ud.get_messages(db, session["id"], include_tool_calls=True)
        if data["session"]["id"] != session["id"]:
            format_violations.append(f"会话读取不一致: {session['id']}")
        for message in data["messages"]:
            checked_messages += 1
            missing = REQUIRED_MESSAGE_KEYS - set(message)
            if missing:
                format_violations.append(f"{message.get('id')} 缺少字段 {sorted(missing)}")
                continue
            if not str(message["id"]).startswith("msg_"):
                format_violations.append(f"消息 ID 前缀错误: {message['id']}")
            if message["session_id"] != session["id"]:
                format_violations.append(f"消息 {message['id']} session_id 不一致")
            if message.get("project_id") != session.get("project_id"):
                format_violations.append(f"消息 {message['id']} project_id 不一致")
            if message["source"] != session["source"]:
                format_violations.append(f"消息 {message['id']} source 不一致")
            if message["role"] not in ("user", "assistant", "system"):
                format_violations.append(f"消息 {message['id']} role 非预期: {message['role']}")
            if not isinstance(message["content"], str) or not message["content"].strip():
                format_violations.append(f"消息 {message['id']} 内容为空")
            expected_hash = "sha256:" + hashlib.sha256(message["content"].encode("utf-8")).hexdigest()
            if message["content_hash"] != expected_hash:
                format_violations.append(f"消息 {message['id']} content_hash 不匹配")
            if message["timestamp"] is not None:
                normalized, ok = us.normalize_timestamp(message["timestamp"])
                if not ok or normalized is None:
                    format_violations.append(f"消息 {message['id']} timestamp 无法解析")
            if not message["capture_method"]:
                format_violations.append(f"消息 {message['id']} 缺少 capture_method")
            if message["capture_status"] not in ("captured", "partial", "unavailable"):
                format_violations.append(f"消息 {message['id']} capture_status 异常")
            if not isinstance(message["attachments"], list) or not isinstance(message["limitations"], list):
                format_violations.append(f"消息 {message['id']} 附件/限制字段类型错误")
            if not isinstance(message["source_ref"], dict):
                format_violations.append(f"消息 {message['id']} source_ref 类型错误")
            if session["id"] not in sessions_by_id:
                format_violations.append("会话映射缺失")
        for tool in data.get("tool_calls") or []:
            checked_tool_calls += 1
            if not tool["id"].startswith("tool_"):
                format_violations.append(f"工具调用 ID 前缀错误: {tool['id']}")
            if tool["session_id"] != session["id"]:
                format_violations.append(f"工具调用 {tool['id']} session_id 不一致")
            if not isinstance(tool["arguments"], dict) or not isinstance(tool["limitations"], list):
                format_violations.append(f"工具调用 {tool['id']} 字段类型错误")
    checks["messages_format_complete"] = (
        not format_violations
        and checked_messages == db_message_rows
        and checked_tool_calls == report["totals"]["tool_calls_indexed"]
    )

    search_evidence = []
    search_ok = True
    for source in us.SOURCE_ORDER:
        candidate = pick_search_candidate(db, source, sessions)
        if not candidate:
            search_ok = False
            search_evidence.append(
                {"source": source, "passed": False, "error": "该来源没有可搜索的非空消息"}
            )
            continue
        session, message, token = candidate
        results = ud.search_messages(db, token, source=source, limit=500)
        matched = any(item["id"] == message["id"] for item in results)
        scoped = False
        if not matched:
            scoped = True
            scoped_results = ud.search_messages(
                db, token, source=source, session_id=session["id"], limit=100
            )
            matched = any(item["id"] == message["id"] for item in scoped_results)
            results = scoped_results
        if not matched:
            search_ok = False
        search_evidence.append(
            {
                "source": source,
                "session_id": session["id"],
                "source_session_id": session["source_session_id"],
                "message_id": message["id"],
                "query_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "query_chars": len(token),
                "result_count": len(results),
                "scoped_to_session": scoped,
                "matched": matched,
                "passed": matched,
            }
        )
    checks["search_works_for_all_three_sources"] = search_ok
    checks["source_files_unchanged"] = not changed

    evidence = {
        "phase": 21,
        "generated_at": ud.now_iso(),
        "phase_goal": "统一数据层与工具接入",
        "environment": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "os_name": os.name,
        },
        "paths": {
            "db": str(db),
            "codex_home": str(codex_home),
            "claude_home": str(claude_home),
            "trae_db": str(trae_db),
            "codex_home_exists": codex_home.is_dir(),
            "claude_home_exists": claude_home.is_dir(),
            "trae_db_exists": trae_db.is_file(),
        },
        "db_reset": removed,
        "schema": {
            "version": status.get("schema_version"),
            "data_layer_version": status.get("data_layer_version"),
            "migrations": status.get("migrations"),
            "tables": status.get("tables"),
            "integrity_check": integrity,
        },
        "source_fingerprints": {
            "before": before,
            "after": after,
            "changed_files": changed,
            "unchanged": not changed,
        },
        "scan": report,
        "source_stats": source_stats,
        "projects": [
            {
                "id": project["id"],
                "name": project["name"],
                "root_path": project["root_path"],
                "identity_kind": project["identity_kind"],
                "git_origin_url": project.get("git_origin_url"),
                "sources": project["sources"],
                "session_count": project["session_count"],
                "session_counts_by_source": project["session_counts_by_source"],
                "message_count": project["message_count"],
            }
            for project in projects
        ],
        "shared_projects": shared_projects,
        "project_link_errors": link_errors,
        "unassociated_sessions": {
            "count": len(unassociated),
            "with_disclosed_limitation": unassociated_with_limitation,
        },
        "format_check": {
            "checked_messages": checked_messages,
            "checked_tool_calls": checked_tool_calls,
            "total_messages": db_message_rows,
            "total_tool_calls": db_tool_rows,
            "violations": format_violations[:20],
            "violation_count": len(format_violations),
        },
        "search_evidence": search_evidence,
        "capture_settings": settings,
        "checks": checks,
        "phase21_pass_criteria_met": bool(all(checks.values())),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out_path)
    return evidence, evidence["phase21_pass_criteria_met"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 21 real-data verification")
    parser.add_argument("--db", default=str(ROOT / "dist" / "phase21" / "agenttransfer-phase21.db"))
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase21" / "phase21-verification.json"))
    parser.add_argument("--codex-home", default=None)
    parser.add_argument("--claude-home", default=None)
    parser.add_argument("--trae-db", default=None)
    parser.add_argument("--max-sessions", type=int, default=200)
    parser.add_argument("--keep-db", action="store_true")
    args = parser.parse_args(argv)
    evidence, passed = verify(args)
    print("第二十一阶段真实数据验收")
    for source in us.SOURCE_ORDER:
        stat = evidence["source_stats"][source]
        print(
            f"  {source:<6} 检测={stat['detect_status']:<10} 索引会话={stat['sessions_indexed']:<3} "
            f"消息={stat['messages_indexed']:<5} 工具调用={stat['tool_calls_indexed']:<4} "
            f"事件={stat['events_indexed']:<3} 错误={len(stat['errors'])}"
        )
    print(
        f"  项目总数={len(evidence['projects'])}  三来源共享项目={len(evidence['shared_projects'])}  "
        f"未关联会话={evidence['unassociated_sessions']['count']}"
    )
    for project in evidence["shared_projects"]:
        print(
            f"  共享项目: {project['name']} {project['root_path']} "
            f"会话={project['session_counts_by_source']} 消息={project['message_count']}"
        )
    print("  检查项:")
    for key, value in evidence["checks"].items():
        print(f"    {'[通过]' if value else '[失败]'} {key}")
    print(f"  证据文件: {args.out}")
    print(f"  阶段验收结果: {'通过' if passed else '未通过'}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
