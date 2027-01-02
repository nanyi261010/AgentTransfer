"""Phase 21: unified data layer and tool access (Codex / Claude / TRAE).

Public API highlights:
- ``initialize_db(db)`` / ``apply_migrations``: versioned schema migrations
- ``detect_sources``: read-only source detection for Codex, Claude, TRAE
- ``scan_source`` / ``scan_all``: index real sessions into unified SQLite
- ``list_projects`` / ``list_sessions`` / ``get_messages`` / ``search_messages``
- ``get_capture_settings`` / ``update_capture_settings`` / ``pause_capture``
- ``index_bundle``: transactional multi-process writer used by tests/adapters

CLI: python tools/unified_data.py <command> [options]  (see --help)
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import source_adapters as adapters  # noqa: E402
import unified_store as us  # noqa: E402
from unified_store import (  # noqa: E402,F401
    DATA_LAYER_VERSION,
    DEFAULT_CAPTURE_SETTINGS,
    SCHEMA_VERSION,
    SOURCE_LABELS,
    SOURCE_ORDER,
    DataLayerError,
    NotFoundError,
    SchemaVersionError,
    apply_migrations,
    clean_unique,
    content_hash,
    default_db_path,
    ensure_schema,
    get_capture_settings,
    get_source,
    identity_is_excluded,
    identity_scope_allowed,
    message_id_for,
    normalize_path_text,
    normalize_timestamp,
    now_iso,
    path_key,
    pause_capture,
    record_source_detection,
    resolve_project_identity,
    resume_capture,
    run_write,
    session_id_for,
    set_source_enabled,
    sync_trae_policy,
    tool_call_id_for,
    update_capture_settings,
    validate_settings_patch,
    write_collector_policy,
)

initialize_db = ensure_schema


def _loads(value, default):
    try:
        parsed = json.loads(value) if isinstance(value, str) and value else default
    except ValueError:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _add_limit(limitations: list, value: str) -> None:
    if value and value not in limitations:
        limitations.append(value)


def index_bundle(db_path: Path, bundle: dict, *, settings: dict | None = None) -> dict:
    """Store one normalized session bundle in a single transaction."""
    path = Path(db_path)
    ensure_schema(path)
    if not isinstance(bundle, dict):
        raise DataLayerError("bundle 必须是对象")
    source = str(bundle.get("source") or "")
    source_session_id = str(bundle.get("source_session_id") or "")
    if not source or not source_session_id:
        raise DataLayerError("bundle 缺少 source 或 source_session_id")
    settings = get_capture_settings(path) if settings is None else settings
    if settings.get("paused") is True:
        return {"stored": False, "reason": "capture_paused"}
    source_row = get_source(path, source)
    if source_row:
        if not source_row.get("enabled"):
            return {"stored": False, "reason": "source_disabled"}
        if source_row.get("capture_paused"):
            return {"stored": False, "reason": "source_paused"}
    identity = resolve_project_identity(bundle.get("project_candidates") or [])
    if identity and identity_is_excluded(identity, settings):
        return {"stored": False, "reason": "project_excluded", "project": identity["root_path"]}
    if identity and not identity_scope_allowed(identity, settings):
        return {"stored": False, "reason": "project_not_selected", "project": identity["root_path"]}

    session_id = session_id_for(source, source_session_id)
    now = now_iso()

    def _store(con):
        existing_row = con.execute(
            "SELECT project_id, metadata_json FROM sessions WHERE id=?", (session_id,)
        ).fetchone()
        existing_metadata = {}
        if existing_row is not None:
            existing_metadata = _loads(existing_row["metadata_json"], {}) or {}
        manual_link = existing_metadata.get("manual_project_link")
        if not isinstance(manual_link, dict):
            manual_link = None
        project = None
        project_created = False
        if identity:
            project, project_created = us.find_or_create_project(con, identity, now)
        project_id = project["id"] if project else None
        if project_id is None and existing_row is not None:
            project_id = existing_row["project_id"]
        if manual_link and project_id and manual_link.get("project", {}).get("project_id") != project_id:
            manual_link = None

        limitations = list(bundle.get("limitations") or [])
        if not identity and not manual_link:
            _add_limit(limitations, "无法从来源确定项目路径，未关联项目")
        elif manual_link and not identity:
            limitations = [item for item in limitations if "未关联项目" not in str(item)]
            _add_limit(limitations, "用户手动关联真实项目；原始来源未提供项目路径")

        saved_messages = []
        dropped_user = 0
        dropped_assistant = 0
        attachments_omitted = 0
        used_seqs = set()
        for index, raw in enumerate(bundle.get("messages") or []):
            if not isinstance(raw, dict):
                continue
            role = str(raw.get("role") or "")
            content = raw.get("content")
            if role not in ("user", "assistant", "system") or not isinstance(content, str):
                continue
            if role == "user" and settings.get("save_user_prompt") is False:
                dropped_user += 1
                continue
            if role == "assistant" and settings.get("save_assistant_reply") is False:
                dropped_assistant += 1
                continue
            try:
                seq = int(raw.get("seq")) if raw.get("seq") is not None else index + 1
            except (TypeError, ValueError):
                seq = index + 1
            if seq <= 0 or seq in used_seqs:
                seq = (max(used_seqs) + 1) if used_seqs else 1
            used_seqs.add(seq)
            c_hash = raw.get("content_hash")
            if not (isinstance(c_hash, str) and c_hash.startswith("sha256:")):
                c_hash = content_hash(content)
            msg_limits = list(raw.get("limitations") or [])
            timestamp = raw.get("timestamp")
            if timestamp is not None:
                timestamp, ts_ok = normalize_timestamp(timestamp)
                if not ts_ok:
                    _add_limit(msg_limits, "timestamp_unparsed")
            attachments = raw.get("attachments") if isinstance(raw.get("attachments"), list) else []
            if attachments and settings.get("save_attachments") is False:
                attachments = []
                attachments_omitted += 1
                _add_limit(msg_limits, "attachments_not_saved_by_setting")
            source_message_id = (
                raw.get("source_message_id")
                if isinstance(raw.get("source_message_id"), str)
                else None
            )
            source_ref = raw.get("source_ref") if isinstance(raw.get("source_ref"), dict) else {}
            turn_index = raw.get("turn_index")
            if isinstance(turn_index, bool) or not isinstance(turn_index, int):
                turn_index = None
            msg_id = message_id_for(session_id, seq, role, c_hash)
            saved_messages.append(
                (
                    msg_id,
                    source,
                    session_id,
                    project_id,
                    seq,
                    role,
                    content,
                    timestamp,
                    str(raw.get("capture_method") or bundle.get("capture_method") or ""),
                    str(raw.get("capture_status") or "captured"),
                    source_message_id,
                    c_hash,
                    json.dumps(attachments, ensure_ascii=False),
                    json.dumps(clean_unique(msg_limits), ensure_ascii=False),
                    json.dumps(source_ref, ensure_ascii=False),
                    turn_index,
                    now,
                )
            )
        if dropped_user:
            _add_limit(limitations, f"按采集设置未保存 {dropped_user} 条用户输入")
        if dropped_assistant:
            _add_limit(limitations, f"按采集设置未保存 {dropped_assistant} 条 AI 回复")
        if attachments_omitted:
            _add_limit(limitations, f"按采集设置未保存 {attachments_omitted} 条消息的附件")

        saved_tools = []
        arguments_omitted = 0
        results_omitted = 0
        used_tool_seqs = set()
        for index, raw in enumerate(bundle.get("tool_calls") or []):
            if not isinstance(raw, dict):
                continue
            try:
                seq = int(raw.get("seq")) if raw.get("seq") is not None else index + 1
            except (TypeError, ValueError):
                seq = index + 1
            if seq <= 0 or seq in used_tool_seqs:
                seq = (max(used_tool_seqs) + 1) if used_tool_seqs else 1
            used_tool_seqs.add(seq)
            name = str(raw.get("name") or "unknown")
            source_call_id = raw.get("source_call_id")
            if not isinstance(source_call_id, str):
                source_call_id = None
            arguments = raw.get("arguments") if isinstance(raw.get("arguments"), dict) else {}
            result_excerpt = raw.get("result_excerpt")
            if not isinstance(result_excerpt, str):
                result_excerpt = None
            result_source = str(
                raw.get("result_source")
                or ("result_excerpt" if result_excerpt is not None else "none")
            )
            tool_limits = list(raw.get("limitations") or [])
            if arguments and settings.get("save_tool_arguments") is False:
                arguments = {}
                arguments_omitted += 1
                _add_limit(tool_limits, "tool_arguments_not_saved_by_setting")
            if result_source not in ("none", "") and settings.get("save_tool_results") is False:
                result_excerpt = None
                result_source = "omitted_by_setting"
                results_omitted += 1
                _add_limit(tool_limits, "tool_results_not_saved_by_setting")
            timestamp = raw.get("timestamp")
            if timestamp is not None:
                timestamp, _ok = normalize_timestamp(timestamp)
            metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
            tc_id = tool_call_id_for(session_id, seq, name, source_call_id or "")
            saved_tools.append(
                (
                    tc_id,
                    session_id,
                    source,
                    None,
                    seq,
                    source_call_id,
                    name,
                    json.dumps(arguments, ensure_ascii=False),
                    result_excerpt,
                    result_source,
                    str(raw.get("status") or "unknown"),
                    timestamp,
                    json.dumps(clean_unique(tool_limits), ensure_ascii=False),
                    json.dumps(metadata, ensure_ascii=False),
                )
            )
        if arguments_omitted:
            _add_limit(limitations, f"按采集设置未保存 {arguments_omitted} 次工具调用参数")
        if results_omitted:
            _add_limit(limitations, f"按采集设置未保存 {results_omitted} 次工具调用结果")

        events_saved = 0
        for raw in bundle.get("events") or []:
            if not isinstance(raw, dict):
                continue
            source_event_id = str(raw.get("source_event_id") or "")
            payload_json = raw.get("payload_json")
            if not source_event_id or not isinstance(payload_json, str):
                continue
            event_type = str(raw.get("event_type") or "unknown")
            content_sha = raw.get("content_sha256")
            if not isinstance(content_sha, str) or not content_sha:
                content_sha = us.sha256_text(payload_json)
            payload_bytes = raw.get("payload_bytes")
            if not isinstance(payload_bytes, int) or payload_bytes <= 0:
                payload_bytes = len(payload_json.encode("utf-8"))
            event_limits = json.dumps(clean_unique(raw.get("limitations") or []), ensure_ascii=False)
            con.execute(
                """
                INSERT INTO events(
                    source, source_event_id, event_type, source_session_id, received_at,
                    payload_json, content_sha256, payload_bytes, processing_status,
                    processed_session_id, processed_at, limitations_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, source_event_id) DO UPDATE SET
                    event_type=excluded.event_type,
                    source_session_id=excluded.source_session_id,
                    received_at=excluded.received_at,
                    processing_status=excluded.processing_status,
                    processed_session_id=excluded.processed_session_id,
                    processed_at=excluded.processed_at,
                    limitations_json=excluded.limitations_json
                """,
                (
                    source,
                    source_event_id,
                    event_type,
                    source_session_id,
                    raw.get("received_at"),
                    payload_json,
                    content_sha,
                    payload_bytes,
                    str(raw.get("processing_status") or "processed"),
                    session_id,
                    now,
                    event_limits,
                ),
            )
            events_saved += 1

        metadata = dict(bundle.get("metadata") or {})
        if identity:
            metadata["project_identity"] = {
                "root_path": identity["root_path"],
                "root_key": identity["root_key"],
                "identity_kind": identity["identity_kind"],
                "git_root": identity.get("git_root"),
                "git_origin_url": identity.get("git_origin_url"),
                "observed_path": identity["observed_path"],
            }
        if manual_link:
            metadata["manual_project_link"] = manual_link
        capture_status = str(bundle.get("capture_status") or "captured")
        if dropped_user or dropped_assistant or attachments_omitted:
            if capture_status == "captured":
                capture_status = "partial"
        created_at = bundle.get("created_at")
        if created_at is not None:
            created_at, _ok = normalize_timestamp(created_at)
        updated_at = bundle.get("updated_at")
        if updated_at is not None:
            updated_at, _ok = normalize_timestamp(updated_at)
        title = str(bundle.get("title") or "")
        preview = str(bundle.get("preview") or "")
        cwd = bundle.get("cwd")
        cwd = normalize_path_text(cwd) if isinstance(cwd, str) and cwd else None
        record_count = bundle.get("record_count")
        if not isinstance(record_count, int):
            record_count = events_saved or (len(saved_messages) + len(saved_tools))
        source_sha = bundle.get("source_sha256")
        source_size = bundle.get("source_size")
        con.execute(
            """
            INSERT INTO sessions(
                id, source, source_session_id, project_id, title, title_source, preview,
                cwd, created_at, updated_at, message_count, tool_call_count, record_count,
                capture_method, capture_status, source_path, source_sha256, source_size,
                indexed_at, limitations_json, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                source=excluded.source,
                source_session_id=excluded.source_session_id,
                project_id=COALESCE(excluded.project_id, sessions.project_id),
                title=excluded.title,
                title_source=excluded.title_source,
                preview=excluded.preview,
                cwd=COALESCE(excluded.cwd, sessions.cwd),
                created_at=COALESCE(excluded.created_at, sessions.created_at),
                updated_at=COALESCE(excluded.updated_at, sessions.updated_at),
                message_count=excluded.message_count,
                tool_call_count=excluded.tool_call_count,
                record_count=excluded.record_count,
                capture_method=excluded.capture_method,
                capture_status=excluded.capture_status,
                source_path=excluded.source_path,
                source_sha256=excluded.source_sha256,
                source_size=excluded.source_size,
                indexed_at=excluded.indexed_at,
                limitations_json=excluded.limitations_json,
                metadata_json=excluded.metadata_json
            """,
            (
                session_id,
                source,
                source_session_id,
                project_id,
                title,
                str(bundle.get("title_source") or ""),
                preview,
                cwd,
                created_at,
                updated_at,
                len(saved_messages),
                len(saved_tools),
                record_count,
                str(bundle.get("capture_method") or ""),
                capture_status,
                bundle.get("source_path"),
                source_sha if isinstance(source_sha, str) else None,
                source_size if isinstance(source_size, int) else None,
                now,
                json.dumps(clean_unique(limitations), ensure_ascii=False),
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
        con.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
        con.execute("DELETE FROM tool_calls WHERE session_id=?", (session_id,))
        if saved_messages:
            con.executemany(
                """
                INSERT INTO messages(
                    id, source, session_id, project_id, seq, role, content, timestamp,
                    capture_method, capture_status, source_message_id, content_hash,
                    attachments_json, limitations_json, source_ref_json, turn_index, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                saved_messages,
            )
        if saved_tools:
            con.executemany(
                """
                INSERT INTO tool_calls(
                    id, session_id, source, message_id, seq, source_call_id, name,
                    arguments_json, result_excerpt, result_source, status, timestamp,
                    limitations_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                saved_tools,
            )
        return {
            "session_id": session_id,
            "project_id": project_id,
            "project_created": bool(project_created),
            "messages": len(saved_messages),
            "tool_calls": len(saved_tools),
            "events": events_saved,
            "limitations": len(clean_unique(limitations)),
        }

    result = run_write(path, _store, ensure=False)
    result["stored"] = True
    result["source"] = source
    result["source_session_id"] = source_session_id
    return result


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _update_last_scan(db_path: Path, source: str, scan_status: str) -> None:
    def _update(con):
        now = now_iso()
        con.execute(
            "UPDATE sources SET last_scan_at=?, updated_at=? WHERE id=?",
            (now, now, source),
        )

    run_write(db_path, _update, ensure=False)


def _emit_progress(progress, event: dict) -> None:
    """Report scan progress to an optional callback; callback errors never break scans."""
    if progress is None:
        return
    try:
        progress(event)
    except Exception:
        pass


def scan_source(
    db_path: Path,
    source: str,
    *,
    codex_home=None,
    claude_home=None,
    trae_db=None,
    antigravity_home=None,
    cursor_home=None,
    cursor_cli_home=None,
    env=None,
    max_sessions: int = 200,
    include_hidden: bool = False,
    progress=None,
    cancel_event=None,
) -> dict:
    """Detect and index one source; never modifies source files."""
    path = Path(db_path)
    ensure_schema(path)
    started = now_iso()
    _emit_progress(
        progress,
        {"stage": "detect", "source": source, "message": f"正在检测 {SOURCE_LABELS.get(source, source)}"},
    )
    adapter = adapters.make_adapter(
        source,
        codex_home=codex_home,
        claude_home=claude_home,
        trae_db=trae_db,
        antigravity_home=antigravity_home,
        cursor_home=cursor_home,
        cursor_cli_home=cursor_cli_home,
        env=env,
    )
    try:
        detection = adapter.detect()
    except Exception as exc:
        detection = {
            "source": source,
            "label": SOURCE_LABELS.get(source, source),
            "found": False,
            "data_path": None,
            "status": "error",
            "session_count": 0,
            "detail": f"{type(exc).__name__}: {exc}",
            "capabilities": adapter.get_capabilities(),
            "limitations": [f"来源检测失败: {type(exc).__name__}: {exc}"],
        }
    hook_db = str(adapter.db_path) if source == "trae" else None
    record_source_detection(path, detection, hook_db=hook_db)
    report = {
        "source": source,
        "label": detection.get("label") or SOURCE_LABELS.get(source, source),
        "detected": bool(detection.get("found")),
        "detect_status": detection.get("status") or "unknown",
        "data_path": detection.get("data_path"),
        "started_at": started,
        "finished_at": None,
        "scan_status": "pending",
        "sessions_found": 0,
        "sessions_indexed": 0,
        "sessions_skipped": 0,
        "messages_indexed": 0,
        "tool_calls_indexed": 0,
        "events_indexed": 0,
        "projects_associated": 0,
        "projects_created": 0,
        "skipped_reasons": {},
        "skipped": [],
        "errors": [],
        "limitations": list(detection.get("limitations") or []),
    }
    settings = get_capture_settings(path)
    source_row = get_source(path, source) or {}
    if settings.get("paused") is True:
        report["scan_status"] = "capture_paused"
        report["finished_at"] = now_iso()
        return report
    if not source_row.get("enabled", True):
        report["scan_status"] = "source_disabled"
        report["finished_at"] = now_iso()
        return report
    if source_row.get("capture_paused"):
        report["scan_status"] = "source_paused"
        report["finished_at"] = now_iso()
        return report
    if detection.get("status") not in ("available", "empty"):
        report["scan_status"] = "unavailable"
        report["finished_at"] = now_iso()
        _emit_progress(
            progress,
            {
                "stage": "unavailable",
                "source": source,
                "message": f"{report['label']} 不可用：{detection.get('status')}",
            },
        )
        return report
    try:
        descriptors, list_limitations = adapter.list_sessions(
            max_sessions=max_sessions, include_hidden=include_hidden
        )
    except Exception as exc:
        report["scan_status"] = "failed"
        report["errors"].append(
            {
                "stage": "list_sessions",
                "error": type(exc).__name__,
                "message": str(exc)[:300],
            }
        )
        report["finished_at"] = now_iso()
        return report
    report["limitations"] = clean_unique(report["limitations"] + list(list_limitations or []))
    report["sessions_found"] = len(descriptors)
    _emit_progress(
        progress,
        {
            "stage": "index",
            "source": source,
            "message": f"{report['label']} 发现 {len(descriptors)} 个会话",
            "current": 0,
            "total": len(descriptors),
        },
    )
    project_ids = set()
    cancelled = False
    for descriptor in descriptors:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        sid = descriptor.get("source_session_id")
        if not sid:
            continue
        _emit_progress(
            progress,
            {
                "stage": "index_session",
                "source": source,
                "source_session_id": sid,
                "current": report["sessions_indexed"] + report["sessions_skipped"],
                "total": len(descriptors),
                "message": f"正在索引 {report['label']} 会话",
            },
        )
        try:
            detail = adapter.read_messages(sid)
            bundle = adapters.merge_bundle(descriptor, detail)
            result = index_bundle(path, bundle, settings=settings)
        except Exception as exc:
            report["errors"].append(
                {
                    "source_session_id": sid,
                    "error": type(exc).__name__,
                    "message": str(exc)[:300],
                }
            )
            report["sessions_skipped"] += 1
            continue
        if result.get("stored"):
            report["sessions_indexed"] += 1
            report["messages_indexed"] += int(result.get("messages") or 0)
            report["tool_calls_indexed"] += int(result.get("tool_calls") or 0)
            report["events_indexed"] += int(result.get("events") or 0)
            if result.get("project_id"):
                project_ids.add(result["project_id"])
            if result.get("project_created"):
                report["projects_created"] += 1
        else:
            report["sessions_skipped"] += 1
            reason = str(result.get("reason") or "skipped")
            report["skipped_reasons"][reason] = report["skipped_reasons"].get(reason, 0) + 1
            report["skipped"].append({"source_session_id": sid, "reason": reason})
    report["projects_associated"] = len(project_ids)
    if cancelled:
        report["scan_status"] = "cancelled"
    elif report["sessions_found"] == 0:
        report["scan_status"] = "empty"
    elif report["sessions_indexed"] > 0:
        report["scan_status"] = "indexed"
    elif report["sessions_skipped"] > 0:
        report["scan_status"] = "skipped"
    else:
        report["scan_status"] = "empty"
    report["finished_at"] = now_iso()
    if not cancelled:
        _update_last_scan(path, source, report["scan_status"])
    _emit_progress(
        progress,
        {
            "stage": "source_done",
            "source": source,
            "message": f"{report['label']} 扫描完成：索引 {report['sessions_indexed']} 个会话",
            "current": report["sessions_found"],
            "total": report["sessions_found"],
        },
    )
    return report


def scan_all(
    db_path: Path,
    *,
    sources=None,
    codex_home=None,
    claude_home=None,
    trae_db=None,
    antigravity_home=None,
    cursor_home=None,
    cursor_cli_home=None,
    include_new_sources: bool = False,
    env=None,
    max_sessions: int = 200,
    include_hidden: bool = False,
    progress=None,
    cancel_event=None,
) -> dict:
    path = Path(db_path)
    ensure_schema(path)
    started = now_iso()
    if sources:
        source_list = list(sources)
    elif (
        include_new_sources
        or antigravity_home is not None
        or cursor_home is not None
        or cursor_cli_home is not None
    ):
        source_list = list(us.FIVE_SOURCE_ORDER)
    else:
        source_list = list(SOURCE_ORDER)
    reports = {}
    for index, source in enumerate(source_list):
        if cancel_event is not None and cancel_event.is_set():
            break
        if progress is not None:
            _emit_progress(
                progress,
                {
                    "stage": "source_start",
                    "source": source,
                    "current": index,
                    "total": len(source_list),
                    "message": f"开始扫描 {SOURCE_LABELS.get(source, source)} ({index + 1}/{len(source_list)})",
                },
            )
        reports[source] = scan_source(
            path,
            source,
            codex_home=codex_home,
            claude_home=claude_home,
            trae_db=trae_db,
            antigravity_home=antigravity_home,
            cursor_home=cursor_home,
            cursor_cli_home=cursor_cli_home,
            env=env,
            max_sessions=max_sessions,
            include_hidden=include_hidden,
            progress=progress,
            cancel_event=cancel_event,
        )
    totals = {
        "sessions_found": sum(item["sessions_found"] for item in reports.values()),
        "sessions_indexed": sum(item["sessions_indexed"] for item in reports.values()),
        "sessions_skipped": sum(item["sessions_skipped"] for item in reports.values()),
        "messages_indexed": sum(item["messages_indexed"] for item in reports.values()),
        "tool_calls_indexed": sum(item["tool_calls_indexed"] for item in reports.values()),
        "events_indexed": sum(item["events_indexed"] for item in reports.values()),
        "errors": sum(len(item["errors"]) for item in reports.values()),
    }
    if cancel_event is not None and cancel_event.is_set():
        totals["cancelled"] = True
    return {
        "data_layer_version": DATA_LAYER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "db": str(path),
        "started_at": started,
        "finished_at": now_iso(),
        "sources": reports,
        "totals": totals,
    }


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _parse_session_row(row) -> dict:
    item = dict(row)
    if "limitations_json" in item:
        item["limitations"] = _loads(item.get("limitations_json"), [])
    if "metadata_json" in item:
        item["metadata"] = _loads(item.get("metadata_json"), {})
    return item


def _parse_message_row(row) -> dict:
    item = dict(row)
    item["attachments"] = _loads(item.get("attachments_json"), [])
    item["limitations"] = _loads(item.get("limitations_json"), [])
    item["source_ref"] = _loads(item.get("source_ref_json"), {})
    return item


def _parse_tool_row(row) -> dict:
    item = dict(row)
    item["arguments"] = _loads(item.get("arguments_json"), {})
    item["limitations"] = _loads(item.get("limitations_json"), [])
    item["metadata"] = _loads(item.get("metadata_json"), {})
    return item


def list_sources(db_path: Path) -> list[dict]:
    path = Path(db_path)
    if not path.is_file():
        return []
    con = None
    try:
        con = us.connect_readonly(path)
        rows = con.execute("SELECT * FROM sources ORDER BY id").fetchall()
    finally:
        if con is not None:
            con.close()
    result = []
    for row in rows:
        item = dict(row)
        item["capabilities"] = _loads(item.get("capabilities_json"), {})
        item["limitations"] = _loads(item.get("limitations_json"), [])
        item["config"] = _loads(item.get("config_json"), {})
        item["detected"] = bool(item.get("detected"))
        item["enabled"] = bool(item.get("enabled"))
        item["capture_paused"] = bool(item.get("capture_paused"))
        result.append(item)
    return result


def get_status(db_path: Path) -> dict:
    path = Path(db_path)
    status = {
        "data_layer_version": DATA_LAYER_VERSION,
        "schema_version": SCHEMA_VERSION,
        "db": str(path),
        "initialized": False,
        "migrations": [],
        "tables": {},
        "sources": [],
        "capture_settings": None,
    }
    if not path.is_file():
        return status
    con = None
    try:
        con = us.connect_readonly(path)
        tables = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        status["initialized"] = "schema_migrations" in tables
        if "schema_migrations" in tables:
            status["migrations"] = [
                dict(row)
                for row in con.execute(
                    "SELECT version, description, applied_at, checksum FROM schema_migrations ORDER BY version"
                ).fetchall()
            ]
        for table in (
            "projects",
            "project_roots",
            "sources",
            "sessions",
            "messages",
            "events",
            "tool_calls",
            "settings",
            "requirements",
            "decisions",
            "tasks",
            "evidence",
            "memory_conflicts",
            "memory_revisions",
        ):
            if table in tables:
                status["tables"][table] = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        try:
            status["db_size_bytes"] = path.stat().st_size
        except OSError:
            status["db_size_bytes"] = None
    finally:
        if con is not None:
            con.close()
    status["sources"] = list_sources(path)
    status["capture_settings"] = get_capture_settings(path)
    return status


def list_projects(db_path: Path, *, with_counts: bool = True) -> list[dict]:
    path = Path(db_path)
    if not path.is_file():
        return []
    con = None
    try:
        con = us.connect_readonly(path)
        rows = con.execute(
            "SELECT * FROM projects ORDER BY name COLLATE NOCASE, root_path COLLATE NOCASE"
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            if with_counts:
                source_rows = con.execute(
                    "SELECT DISTINCT source FROM sessions WHERE project_id=?", (item["id"],)
                ).fetchall()
                source_set = {r[0] for r in source_rows}
                item["sources"] = [s for s in SOURCE_ORDER if s in source_set] + sorted(
                    source_set - set(SOURCE_ORDER)
                )
                item["session_count"] = con.execute(
                    "SELECT COUNT(*) FROM sessions WHERE project_id=?", (item["id"],)
                ).fetchone()[0]
                item["message_count"] = con.execute(
                    "SELECT COUNT(*) FROM messages WHERE project_id=?", (item["id"],)
                ).fetchone()[0]
                item["session_counts_by_source"] = {
                    r[0]: r[1]
                    for r in con.execute(
                        "SELECT source, COUNT(*) FROM sessions WHERE project_id=? GROUP BY source",
                        (item["id"],),
                    ).fetchall()
                }
            result.append(item)
    finally:
        if con is not None:
            con.close()
    return result


def resolve_session(db_path: Path, identifier: str, source: str | None = None) -> dict:
    identifier = str(identifier)
    con = None
    try:
        con = us.connect_readonly(Path(db_path))
        if source:
            row = con.execute("SELECT * FROM sessions WHERE id=?", (identifier,)).fetchone()
            if row is None:
                row = con.execute(
                    "SELECT * FROM sessions WHERE source_session_id=? AND source=?",
                    (identifier, source),
                ).fetchone()
        else:
            row = con.execute("SELECT * FROM sessions WHERE id=?", (identifier,)).fetchone()
            if row is None:
                rows = con.execute(
                    "SELECT * FROM sessions WHERE source_session_id=?", (identifier,)
                ).fetchall()
                if len(rows) > 1:
                    sources = ", ".join(sorted({str(r["source"]) for r in rows}))
                    raise DataLayerError(
                        f"source_session_id={identifier} 在多个来源中存在（{sources}），请用内部 session id 或 --source 指定"
                    )
                row = rows[0] if rows else None
    finally:
        if con is not None:
            con.close()
    if row is None:
        raise NotFoundError(f"找不到会话: {identifier}")
    return _parse_session_row(row)


def list_sessions(
    db_path: Path,
    *,
    source: str | None = None,
    project_id: str | None = None,
    unlinked: bool = False,
    query: str | None = None,
    limit: int = 500,
) -> list[dict]:
    path = Path(db_path)
    if not path.is_file():
        return []
    clauses = []
    args: list = []
    if source:
        clauses.append("s.source = ?")
        args.append(source)
    if project_id:
        clauses.append("s.project_id = ?")
        args.append(project_id)
    elif unlinked:
        clauses.append("s.project_id IS NULL")
    if query:
        pattern = "%" + str(query).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses.append(
            "(s.title LIKE ? ESCAPE '\\' OR s.preview LIKE ? ESCAPE '\\' "
            "OR s.cwd LIKE ? ESCAPE '\\' OR s.source_session_id LIKE ? ESCAPE '\\')"
        )
        args.extend([pattern, pattern, pattern, pattern])
    sql = (
        "SELECT s.*, p.name AS project_name, p.root_path AS project_root "
        "FROM sessions s LEFT JOIN projects p ON p.id = s.project_id"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY COALESCE(s.updated_at, '') DESC, s.id ASC LIMIT ?"
    args.append(max(1, int(limit)))
    con = None
    try:
        con = us.connect_readonly(path)
        rows = con.execute(sql, args).fetchall()
    finally:
        if con is not None:
            con.close()
    return [_parse_session_row(row) for row in rows]


def get_messages(
    db_path: Path,
    identifier: str,
    *,
    source: str | None = None,
    include_tool_calls: bool = False,
) -> dict:
    session = resolve_session(db_path, identifier, source)
    con = None
    try:
        con = us.connect_readonly(Path(db_path))
        rows = con.execute(
            "SELECT * FROM messages WHERE session_id=? ORDER BY seq ASC", (session["id"],)
        ).fetchall()
        messages = [_parse_message_row(row) for row in rows]
        tool_calls = []
        if include_tool_calls:
            tool_rows = con.execute(
                "SELECT * FROM tool_calls WHERE session_id=? ORDER BY seq ASC", (session["id"],)
            ).fetchall()
            tool_calls = [_parse_tool_row(row) for row in tool_rows]
    finally:
        if con is not None:
            con.close()
    result = {"session": session, "messages": messages}
    if include_tool_calls:
        result["tool_calls"] = tool_calls
    return result


def search_messages(
    db_path: Path,
    query: str,
    *,
    source: str | None = None,
    project_id: str | None = None,
    unlinked: bool = False,
    session_id: str | None = None,
    limit: int = 100,
) -> list[dict]:
    text = (query or "").strip()
    if not text:
        return []
    path = Path(db_path)
    if not path.is_file():
        return []
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = "%" + escaped + "%"
    clauses = ["m.content LIKE ? ESCAPE '\\'"]
    args: list = [pattern]
    if source:
        clauses.append("m.source = ?")
        args.append(source)
    if project_id:
        clauses.append("m.project_id = ?")
        args.append(project_id)
    elif unlinked:
        clauses.append("m.project_id IS NULL")
    if session_id:
        clauses.append("m.session_id = ?")
        args.append(session_id)
    sql = (
        "SELECT m.*, s.source_session_id AS session_source_session_id, "
        "s.title AS session_title, p.name AS project_name, p.root_path AS project_root "
        "FROM messages m JOIN sessions s ON s.id = m.session_id "
        "LEFT JOIN projects p ON p.id = m.project_id WHERE "
        + " AND ".join(clauses)
        + " ORDER BY COALESCE(m.timestamp, '') DESC, m.id ASC LIMIT ?"
    )
    args.append(max(1, int(limit)))
    con = None
    try:
        con = us.connect_readonly(path)
        rows = con.execute(sql, args).fetchall()
    finally:
        if con is not None:
            con.close()
    results = []
    lower_query = text.lower()
    for row in rows:
        item = _parse_message_row(row)
        content = item.get("content") or ""
        pos = content.lower().find(lower_query)
        item["match_start"] = pos
        if pos >= 0:
            start = max(0, pos - 30)
            end = min(len(content), pos + len(text) + 60)
            item["snippet"] = content[start:end]
        else:
            item["snippet"] = content[:120]
        item["session_source_session_id"] = item.pop("session_source_session_id", None)
        results.append(item)
    return results


def export_context(db_path: Path, identifier: str, *, source: str | None = None, out_path=None) -> dict:
    data = get_messages(db_path, identifier, source=source, include_tool_calls=True)
    session = data["session"]
    project = None
    if session.get("project_id"):
        con = None
        try:
            con = us.connect_readonly(Path(db_path))
            row = con.execute(
                "SELECT * FROM projects WHERE id=?", (session["project_id"],)
            ).fetchone()
            if row is not None:
                project = dict(row)
        finally:
            if con is not None:
                con.close()
    context = {
        "schema_version": DATA_LAYER_VERSION,
        "exported_at": now_iso(),
        "source": session.get("source"),
        "source_session_id": session.get("source_session_id"),
        "project": project,
        "session": session,
        "messages": data.get("messages") or [],
        "tool_calls": data.get("tool_calls") or [],
        "limitations": session.get("limitations") or [],
        "redaction": {
            "applied": False,
            "note": "本地原始记录副本；对外导出敏感信息脱敏将在后续阶段实现",
        },
    }
    if out_path:
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(context, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    return context


def delete_session(db_path: Path, identifier: str, *, source: str | None = None) -> dict:
    path = Path(db_path)
    ensure_schema(path)

    def _delete(con):
        row = con.execute("SELECT * FROM sessions WHERE id=?", (str(identifier),)).fetchone()
        if row is None:
            sql = "SELECT * FROM sessions WHERE source_session_id=?"
            args = [str(identifier)]
            if source:
                sql += " AND source=?"
                args.append(source)
            rows = con.execute(sql, args).fetchall()
            if len(rows) > 1:
                raise DataLayerError(
                    f"source_session_id={identifier} 在多个来源中存在，请用内部 session id 或 --source 指定"
                )
            row = rows[0] if rows else None
        if row is None:
            raise NotFoundError(f"找不到会话: {identifier}")
        session_id = row["id"]
        messages = con.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        tool_calls = con.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE session_id=?", (session_id,)
        ).fetchone()[0]
        events = con.execute(
            "SELECT COUNT(*) FROM events WHERE source=? AND source_session_id=?",
            (row["source"], row["source_session_id"]),
        ).fetchone()[0]
        con.execute(
            "DELETE FROM events WHERE source=? AND source_session_id=?",
            (row["source"], row["source_session_id"]),
        )
        con.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
        con.execute("DELETE FROM tool_calls WHERE session_id=?", (session_id,))
        con.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        return {
            "deleted": True,
            "session_id": session_id,
            "source": row["source"],
            "source_session_id": row["source_session_id"],
            "messages_deleted": messages,
            "tool_calls_deleted": tool_calls,
            "events_deleted": events,
            "note": "仅删除统一数据库中的会话及其索引；来源工具原始文件未被修改",
        }

    return run_write(path, _delete, ensure=False)


def detect_and_record(
    db_path: Path,
    *,
    codex_home=None,
    claude_home=None,
    trae_db=None,
    antigravity_home=None,
    cursor_home=None,
    cursor_cli_home=None,
    include_new_sources: bool = False,
    sources=None,
    env=None,
) -> list[dict]:
    path = Path(db_path)
    ensure_schema(path)
    results = adapters.detect_sources(
        codex_home=codex_home,
        claude_home=claude_home,
        trae_db=trae_db,
        antigravity_home=antigravity_home,
        cursor_home=cursor_home,
        cursor_cli_home=cursor_cli_home,
        include_new_sources=include_new_sources,
        sources=sources,
        env=env,
    )
    for info in results:
        hook_db = None
        if info.get("source") == "trae" and info.get("hooks_db_exists"):
            hook_db = info.get("data_path")
        record_source_detection(path, info, hook_db=hook_db)
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_json(data) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_report(report: dict) -> None:
    print(f"来源 {report['source']} ({report['label']}) 扫描状态: {report['scan_status']}")
    print(f"  检测: {report['detect_status']}  数据路径: {report['data_path']}")
    print(
        f"  会话: 发现 {report['sessions_found']} / 索引 {report['sessions_indexed']} / "
        f"跳过 {report['sessions_skipped']}；消息 {report['messages_indexed']}；"
        f"工具调用 {report['tool_calls_indexed']}；事件 {report['events_indexed']}"
    )
    if report.get("skipped_reasons"):
        print(f"  跳过原因: {json.dumps(report['skipped_reasons'], ensure_ascii=False)}")
    for error in report.get("errors") or []:
        print(f"  错误: {error}")


def _parse_setting_value(key: str, raw: str):
    if key in us.BOOL_SETTING_KEYS:
        lowered = raw.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{key} 需要 true/false")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{key} 需要合法 JSON 值: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    default_db = str(default_db_path())
    parser = argparse.ArgumentParser(description="AgentTransfer unified data layer")
    parser.add_argument("--db", default=default_db, help="统一数据库路径")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化或迁移统一数据库")
    p_detect = sub.add_parser("detect", help="检测 Codex/Claude/TRAE 来源并记录")
    p_detect.add_argument("--codex-home", default=None)
    p_detect.add_argument("--claude-home", default=None)
    p_detect.add_argument("--trae-db", default=None)
    p_detect.add_argument("--json", action="store_true")

    p_scan = sub.add_parser("scan", help="扫描并索引来源会话")
    p_scan.add_argument("--source", choices=list(SOURCE_ORDER) + ["all"], default="all")
    p_scan.add_argument("--codex-home", default=None)
    p_scan.add_argument("--claude-home", default=None)
    p_scan.add_argument("--trae-db", default=None)
    p_scan.add_argument("--max-sessions", type=int, default=200)
    p_scan.add_argument("--include-hidden", action="store_true")
    p_scan.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", help="显示数据库状态与计数")
    p_status.add_argument("--json", action="store_true")

    p_projects = sub.add_parser("projects", help="列出统一项目")
    p_projects.add_argument("--json", action="store_true")

    p_sessions = sub.add_parser("sessions", help="列出统一会话")
    p_sessions.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_sessions.add_argument("--project", default=None)
    p_sessions.add_argument("--query", default=None)
    p_sessions.add_argument("--limit", type=int, default=200)
    p_sessions.add_argument("--json", action="store_true")

    p_messages = sub.add_parser("messages", help="读取一个会话的消息")
    p_messages.add_argument("--session", required=True)
    p_messages.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_messages.add_argument("--with-tools", action="store_true")
    p_messages.add_argument("--json", action="store_true")

    p_search = sub.add_parser("search", help="全文子串搜索消息")
    p_search.add_argument("--query", required=True)
    p_search.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--session", default=None)
    p_search.add_argument("--limit", type=int, default=50)
    p_search.add_argument("--json", action="store_true")

    p_export = sub.add_parser("export-context", help="导出一个会话的统一上下文")
    p_export.add_argument("--session", required=True)
    p_export.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_export.add_argument("--out", required=True)
    p_export.add_argument("--json", action="store_true")

    p_delete = sub.add_parser("delete-session", help="删除统一数据库中的一个会话及索引")
    p_delete.add_argument("--session", required=True)
    p_delete.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_delete.add_argument("--json", action="store_true")

    p_settings_show = sub.add_parser("settings-show", help="显示采集设置")
    p_settings_show.add_argument("--json", action="store_true")

    p_settings_set = sub.add_parser("settings-set", help="更新一项采集设置")
    p_settings_set.add_argument("--key", required=True)
    p_settings_set.add_argument("--value", required=True)
    p_settings_set.add_argument("--json", action="store_true")

    p_pause = sub.add_parser("pause", help="暂停采集（全局或指定来源）")
    p_pause.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_pause.add_argument("--json", action="store_true")

    p_resume = sub.add_parser("resume", help="恢复采集（全局或指定来源）")
    p_resume.add_argument("--source", choices=list(SOURCE_ORDER), default=None)
    p_resume.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    try:
        if args.command == "init":
            result = ensure_schema(db_path)
            _print_json(result)
            return 0
        if args.command == "detect":
            results = detect_and_record(
                db_path,
                codex_home=args.codex_home,
                claude_home=args.claude_home,
                trae_db=args.trae_db,
            )
            if args.json:
                _print_json({"db": str(db_path), "sources": results})
            else:
                for info in results:
                    print(
                        f"{info['source']:<7} {info['status']:<12} found={info['found']} "
                        f"sessions={info.get('session_count')} path={info.get('data_path')}"
                    )
            return 0
        if args.command == "scan":
            kwargs = {
                "codex_home": args.codex_home,
                "claude_home": args.claude_home,
                "trae_db": args.trae_db,
                "max_sessions": args.max_sessions,
                "include_hidden": args.include_hidden,
            }
            if args.source == "all":
                report = scan_all(db_path, **kwargs)
                if args.json:
                    _print_json(report)
                else:
                    for source in SOURCE_ORDER:
                        _print_report(report["sources"][source])
                    print(f"合计: {json.dumps(report['totals'], ensure_ascii=False)}")
            else:
                report = scan_source(db_path, args.source, **kwargs)
                if args.json:
                    _print_json(report)
                else:
                    _print_report(report)
            return 0
        if args.command == "status":
            status = get_status(db_path)
            if args.json:
                _print_json(status)
            else:
                print(f"数据库: {status['db']}  已初始化: {status['initialized']}")
                print(f"结构版本: {status['schema_version']}  迁移记录: {len(status['migrations'])}")
                print(f"计数: {json.dumps(status['tables'], ensure_ascii=False)}")
                for source in status["sources"]:
                    print(
                        f"来源 {source['id']}: detected={source['detected']} "
                        f"paused={source['capture_paused']} status={source['status']} "
                        f"last_scan={source.get('last_scan_at')}"
                    )
            return 0
        if args.command == "projects":
            projects = list_projects(db_path)
            if args.json:
                _print_json(projects)
            else:
                for project in projects:
                    print(
                        f"{project['id']}  {project['name']}  [{','.join(project.get('sources') or [])}] "
                        f"sessions={project.get('session_count')} messages={project.get('message_count')}  {project['root_path']}"
                    )
            return 0
        if args.command == "sessions":
            sessions = list_sessions(
                db_path,
                source=args.source,
                project_id=args.project,
                query=args.query,
                limit=args.limit,
            )
            if args.json:
                _print_json(sessions)
            else:
                for item in sessions:
                    print(
                        f"{item['id']}  {item['source']:<6} msgs={item['message_count']:<4} "
                        f"tools={item['tool_call_count']:<3} status={item['capture_status']:<11} "
                        f"project={item.get('project_name') or '-'}  {item.get('title') or item['source_session_id']}"
                    )
            return 0
        if args.command == "messages":
            data = get_messages(
                db_path,
                args.session,
                source=args.source,
                include_tool_calls=args.with_tools,
            )
            if args.json:
                _print_json(data)
            else:
                session = data["session"]
                print(
                    f"会话 {session['id']} 来源={session['source']} "
                    f"项目={session.get('project_id') or '-'} 消息={len(data['messages'])}"
                )
                for message in data["messages"]:
                    preview = " ".join((message["content"] or "").split())[:100]
                    print(f"  #{message['seq']} {message['role']:<9} {message['timestamp']}  {preview}")
            return 0
        if args.command == "search":
            results = search_messages(
                db_path,
                args.query,
                source=args.source,
                project_id=args.project,
                session_id=args.session,
                limit=args.limit,
            )
            if args.json:
                _print_json({"query": args.query, "count": len(results), "results": results})
            else:
                print(f"查询 {args.query!r}: {len(results)} 条匹配")
                for item in results:
                    print(
                        f"  {item['source']:<6} {item['session_id']} #{item['seq']} "
                        f"{item['snippet'].replace(chr(10), ' ')[:120]}"
                    )
            return 0
        if args.command == "export-context":
            data = export_context(
                db_path, args.session, source=args.source, out_path=args.out
            )
            if args.json:
                _print_json(data)
            else:
                print(
                    f"已导出会话 {data['source']}/{data['source_session_id']}："
                    f"{len(data['messages'])} 条消息 -> {args.out}"
                )
            return 0
        if args.command == "delete-session":
            result = delete_session(db_path, args.session, source=args.source)
            if args.json:
                _print_json(result)
            else:
                print(
                    f"已删除统一索引会话 {result['session_id']}：消息 {result['messages_deleted']}，"
                    f"工具调用 {result['tool_calls_deleted']}，事件 {result['events_deleted']}"
                )
            return 0
        if args.command == "settings-show":
            settings = get_capture_settings(db_path)
            if args.json:
                _print_json(settings)
            else:
                for key in us.DEFAULT_CAPTURE_SETTINGS:
                    print(f"{key}: {json.dumps(settings.get(key), ensure_ascii=False)}")
            return 0
        if args.command == "settings-set":
            if args.key not in us.DEFAULT_CAPTURE_SETTINGS:
                raise ValueError(f"未知捕获设置项: {args.key}")
            value = _parse_setting_value(args.key, args.value)
            settings = update_capture_settings(db_path, {args.key: value})
            if args.json:
                _print_json(settings)
            else:
                print(f"{args.key} = {json.dumps(settings.get(args.key), ensure_ascii=False)}")
                print(f"策略同步: {json.dumps(settings.get('_policy_sync'), ensure_ascii=False)}")
            return 0
        if args.command == "pause":
            result = pause_capture(db_path, source=args.source)
            if args.json:
                _print_json(result)
            else:
                print(f"已暂停采集: {result}")
            return 0
        if args.command == "resume":
            result = resume_capture(db_path, source=args.source)
            if args.json:
                _print_json(result)
            else:
                print(f"已恢复采集: {result}")
            return 0
    except (DataLayerError, ValueError, NotFoundError) as exc:
        if getattr(args, "json", False):
            _print_json({"error": type(exc).__name__, "message": str(exc)})
        else:
            print(f"错误: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
