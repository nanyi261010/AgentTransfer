"""Phase 21: unified source adapters for Codex, Claude Code and TRAE Hooks.

All adapters are read-only against their source stores. Each exposes:
``detect()``, ``list_projects()``, ``list_sessions()``, ``read_messages()``,
``get_capabilities()``, ``get_limitations()``, ``export_context()``.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import antigravity_native as ag
import claude_native as cn
import cursor_native as cu
import passport as passport_cli
import trae_hooks as th
import unified_store as us

DATA_LAYER_VERSION = us.DATA_LAYER_VERSION
TRAE_EVENT_TYPES = ("SessionStart", "UserPromptSubmit", "Stop")


def _title(text: str, limit: int = 120) -> str:
    clean = " ".join((text or "").split()).strip()
    return clean[:limit]


def _preview(text: str, limit: int = 80) -> str:
    return _title(text, limit)


def _add_limit(limitations: list, value: str) -> None:
    if value and value not in limitations:
        limitations.append(value)


def _merge_limitations(*groups) -> list:
    rows = []
    for group in groups:
        for item in group or []:
            _add_limit(rows, item)
    return rows


class BaseAdapter:
    source_id = ""
    label = ""
    CAPABILITIES: dict = {}
    BASE_LIMITATIONS: list = []

    def __init__(self, env: dict | None = None):
        self.env = os.environ if env is None else env

    def detect(self) -> dict:
        raise NotImplementedError

    def list_projects(self) -> list[dict]:
        sessions, _limitations = self.list_sessions()
        projects = []
        seen = set()
        for item in sessions:
            identity = us.resolve_project_identity(item.get("project_candidates") or [])
            if not identity or identity["root_key"] in seen:
                continue
            seen.add(identity["root_key"])
            projects.append(
                {
                    "source": self.source_id,
                    "name": identity["name"],
                    "root_path": identity["root_path"],
                    "identity_kind": identity["identity_kind"],
                    "git_root": identity.get("git_root"),
                }
            )
        return projects

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        raise NotImplementedError

    def read_messages(self, source_session_id: str) -> dict:
        raise NotImplementedError

    def get_capabilities(self) -> dict:
        return dict(self.CAPABILITIES)

    def get_limitations(self) -> list[str]:
        return list(self.BASE_LIMITATIONS)

    def export_context(self, source_session_id: str) -> dict:
        bundle = self.read_messages(source_session_id)
        return {
            "schema_version": DATA_LAYER_VERSION,
            "source": self.source_id,
            "source_session_id": source_session_id,
            "exported_at": us.now_iso(),
            "session": bundle.get("session") or {},
            "messages": bundle.get("messages") or [],
            "tool_calls": bundle.get("tool_calls") or [],
            "limitations": bundle.get("limitations") or [],
            "redaction": {
                "applied": False,
                "note": "本地原始记录副本；对外导出敏感信息脱敏将在后续阶段实现",
            },
        }


# ---------------------------------------------------------------------------
# Codex adapter
# ---------------------------------------------------------------------------


class CodexAdapter(BaseAdapter):
    source_id = "codex"
    label = "Codex"
    CAPABILITIES = {
        "session_list": "verified",
        "messages": "verified",
        "tool_calls": "verified",
        "attachments": "unavailable",
        "source_access": "read_only_sqlite_copy",
    }
    BASE_LIMITATIONS = [
        "Codex 会话通过只读 SQLite 副本读取 state_5.sqlite / thread_history_1.sqlite；存储结构变化时返回不可用，不猜测字段",
        "默认只索引 Codex 界面可见会话；后台执行、子代理与归档记录计入隐藏数量，不进入统一会话列表",
        "工具调用仅保存来源摘要与引用坐标，不展开 result_ref 外部文件；参数与结果默认不保存，可在采集设置中开启",
    ]

    def __init__(self, home=None, env=None):
        super().__init__(env)
        env = os.environ if env is None else env
        explicit = str(env.get("CODEX_HOME") or "").strip()
        if home:
            self.home = Path(home)
        elif explicit:
            self.home = Path(explicit).expanduser()
        else:
            self.home = Path.home() / ".codex"

    def detect(self) -> dict:
        home = self.home
        state_path = home / "state_5.sqlite"
        history_path = home / "thread_history_1.sqlite"
        found = home.is_dir()
        limitations = list(self.BASE_LIMITATIONS)
        sessions = []
        hidden = 0
        if found and state_path.is_file() and history_path.is_file():
            try:
                listed, list_limitations = passport_cli.list_codex_sessions(home, limit=200)
            except Exception as exc:  # detection must never crash the caller
                status = "error"
                limitations = _merge_limitations(
                    limitations, list_limitations if "list_limitations" in locals() else [],
                    [f"读取 Codex 会话失败: {type(exc).__name__}: {exc}"],
                )
            else:
                visible = [item for item in listed if item.get("visible", True)]
                hidden = len(listed) - len(visible)
                sessions = visible
                limitations = _merge_limitations(limitations, list_limitations)
                if hidden:
                    limitations.append(
                        f"已隐藏 {hidden} 条后台执行/子代理/归档记录（Codex 界面不显示）"
                    )
                status = "available" if visible else "empty"
        elif found:
            status = "incomplete"
            limitations.append("缺少 state_5.sqlite 或 thread_history_1.sqlite，无法列出 Codex 会话")
        else:
            status = "not_found"
            limitations.append(f"未找到 Codex 数据目录: {home}")
        latest = None
        if sessions:
            values = [str(item.get("updated_at") or "") for item in sessions]
            values = [value for value in values if value]
            latest = max(values) if values else None
        return {
            "source": self.source_id,
            "label": self.label,
            "found": bool(found),
            "data_path": str(home),
            "status": status,
            "session_count": len(sessions),
            "hidden_count": hidden,
            "latest": latest,
            "detail": f"{len(sessions)} 个可见会话"
            if status == "available"
            else (limitations[-1] if limitations else status),
            "capabilities": self.get_capabilities(),
            "limitations": limitations,
        }

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        listed, list_limitations = passport_cli.list_codex_sessions(
            self.home, limit=max(200, int(max_sessions) * 3)
        )
        limitations = _merge_limitations(self.BASE_LIMITATIONS, list_limitations)
        hidden = [item for item in listed if not item.get("visible", True)]
        rows = listed if include_hidden else [item for item in listed if item.get("visible", True)]
        if not include_hidden and hidden:
            limitations.append(
                f"已跳过 {len(hidden)} 条后台执行/子代理/归档记录（Codex 界面不显示）"
            )
        rows = rows[:max_sessions]
        sessions = []
        for item in rows:
            cwd = us.normalize_path_text(item.get("cwd"))
            updated_at, _ok = us.normalize_timestamp(item.get("updated_at"))
            sessions.append(
                {
                    "source": self.source_id,
                    "source_session_id": item.get("session_id"),
                    "title": item.get("title") or "",
                    "title_source": item.get("title_source") or "",
                    "preview": item.get("preview") or "",
                    "cwd": cwd,
                    "updated_at": updated_at or item.get("updated_at"),
                    "record_count": int(item.get("records") or 0),
                    "capture_method": "codex_thread_items",
                    "project_candidates": [cwd] if cwd else [],
                    "metadata": {
                        "codex_model": item.get("model"),
                        "cli_version": item.get("cli_version"),
                        "originator": item.get("source"),
                        "archived": bool(item.get("archived")),
                        "visible": bool(item.get("visible", True)),
                        "hidden_reason": item.get("hidden_reason"),
                        "codex_tool_calls": item.get("tool_calls"),
                        "rollout_path": item.get("rollout_path"),
                        "rollout_compressed": bool(item.get("rollout_compressed")),
                        "rollout_available": bool(item.get("rollout_available")),
                        "codex_project_name": item.get("project"),
                    },
                    "limitations": ["archived"] if item.get("archived") else [],
                }
            )
        return sessions, limitations

    def read_messages(self, source_session_id: str) -> dict:
        session = {
            "capture_method": "codex_thread_items",
            "capture_status": "unavailable",
            "limited_probe": [],
        }
        base = {
            "source": self.source_id,
            "source_session_id": source_session_id,
            "session": session,
            "messages": [],
            "tool_calls": [],
            "events": [],
            "limitations": [],
        }
        try:
            data = passport_cli._load_codex_data(self.home, source_session_id)
        except Exception as exc:
            base["limitations"] = _merge_limitations(
                self.BASE_LIMITATIONS, [f"读取 Codex 会话失败: {type(exc).__name__}: {exc}"]
            )
            return base
        probe = data.get("probe") or {}
        thread = data.get("thread")
        items = data.get("items") or []
        probe_limitations = [str(item) for item in (probe.get("limitations") or [])]
        limitations = _merge_limitations(self.BASE_LIMITATIONS, probe_limitations)
        if not isinstance(thread, dict) or not items:
            base["limitations"] = _merge_limitations(
                limitations, ["指定 Codex 会话没有可读的 thread/thread_items"]
            )
            return base
        turns, _tool_results, stats, turn_limitations = passport_cli.build_codex_turns(
            thread, items
        )
        limitations = _merge_limitations(limitations, turn_limitations)
        cwd = us.normalize_path_text(thread.get("cwd"))
        created_at = us.ms_to_iso(thread.get("created_at_ms"))
        updated_at = us.ms_to_iso(thread.get("updated_at_ms"))
        messages = []
        tool_calls = []
        seq = 0
        tc_seq = 0
        for turn in turns:
            role = turn.get("role")
            timestamp, ts_ok = us.normalize_timestamp(turn.get("created_at"))
            fidelity = turn.get("fidelity")
            native_ref = turn.get("native_ref") or {}
            native_id = native_ref.get("value") if isinstance(native_ref, dict) else None
            if role in ("user", "assistant", "system"):
                content = turn.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                seq += 1
                msg_limits = []
                if turn.get("created_at") and not ts_ok:
                    _add_limit(msg_limits, "timestamp_unparsed")
                if fidelity not in (None, "full"):
                    _add_limit(msg_limits, "source_fidelity_partial")
                messages.append(
                    {
                        "seq": seq,
                        "role": role,
                        "content": content,
                        "timestamp": timestamp,
                        "capture_method": "codex_thread_items",
                        "capture_status": "captured" if fidelity in (None, "full") else "partial",
                        "source_message_id": native_id,
                        "attachments": [],
                        "limitations": msg_limits,
                        "source_ref": {
                            "kind": "codex_item",
                            "item_id": native_id or "",
                            "turn_id": turn.get("turn_id"),
                        },
                        "turn_index": turn.get("ordinal"),
                    }
                )
                continue
            if role == "tool":
                for call in turn.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    tc_seq += 1
                    arguments = call.get("arguments")
                    if not isinstance(arguments, dict):
                        arguments = {}
                    result_excerpt = call.get("result_excerpt")
                    result_ref = call.get("result_ref")
                    if result_ref:
                        result_source = "result_ref"
                    elif result_excerpt is not None:
                        result_source = "result_excerpt"
                    else:
                        result_source = "none"
                    tool_calls.append(
                        {
                            "seq": tc_seq,
                            "source_call_id": call.get("call_id"),
                            "name": call.get("name") or "unknown",
                            "arguments": arguments,
                            "result_excerpt": result_excerpt,
                            "result_source": result_source,
                            "status": call.get("status") or "unknown",
                            "timestamp": timestamp,
                            "limitations": [],
                            "metadata": {
                                "approval": call.get("approval"),
                                "exit_code": call.get("exit_code"),
                                "result_ref": result_ref,
                                "turn_id": turn.get("turn_id"),
                            },
                        }
                    )
        session = {
            "title": _title(thread.get("name") or thread.get("title") or ""),
            "title_source": "thread_field" if (thread.get("name") or thread.get("title")) else "",
            "cwd": cwd,
            "project_candidates": [cwd] if cwd else [],
            "created_at": created_at,
            "updated_at": updated_at,
            "capture_method": "codex_thread_items",
            "capture_status": "partial" if stats.get("skipped") else "captured",
            "source_path": thread.get("rollout_path"),
            "source_sha256": None,
            "source_size": None,
            "record_count": len(items),
            "metadata": {
                "codex_model": thread.get("model"),
                "cli_version": thread.get("cli_version"),
                "originator": thread.get("originator"),
                "git_branch": thread.get("git_branch"),
                "git_sha": thread.get("git_sha"),
                "rollout_path": thread.get("rollout_path"),
                "item_count": len(items),
                "message_items": stats.get("message_items"),
                "tool_items": stats.get("tool_items"),
                "skipped_items": stats.get("skipped"),
            },
            "limitations": limitations,
        }
        base["session"] = session
        base["messages"] = messages
        base["tool_calls"] = tool_calls
        base["limitations"] = limitations
        return base


# ---------------------------------------------------------------------------
# Claude Code / Claude desktop agent-mode adapter
# ---------------------------------------------------------------------------


class ClaudeAdapter(BaseAdapter):
    source_id = "claude"
    label = "Claude Code"
    CAPABILITIES = {
        "session_list": "verified",
        "messages": "verified",
        "tool_calls": "verified",
        "attachments": "unavailable",
        "source_access": "read_only_jsonl",
    }
    BASE_LIMITATIONS = [
        "Claude 会话只解析已验证 JSONL 版本白名单（2.1.330 / 2.1.334 / 2.1.345）；版本不在白名单时返回不可用，不猜测结构",
        "助手 thinking 块与系统注入 attachment 不作为消息正文；工具调用只保存来源摘要与引用坐标，不展开外部结果文件",
        "会话标题缺失时不伪造标题，使用首条用户消息预览作为显示标题来源",
    ]

    def __init__(self, home=None, env=None):
        super().__init__(env)
        env = os.environ if env is None else env
        explicit = str(env.get("CLAUDE_CONFIG_DIR") or "").strip()
        if home:
            self.home = Path(home)
        elif explicit:
            self.home = Path(explicit).expanduser()
        else:
            self.home = Path.home() / ".claude"

    def detect(self) -> dict:
        home = self.home
        roots = []
        try:
            roots = cn.claude_project_roots(home, env=self.env)
        except OSError:
            roots = []
        found = bool(roots) or home.is_dir()
        limitations = list(self.BASE_LIMITATIONS)
        sessions = []
        status = "not_found"
        if roots:
            try:
                listed, list_limitations = cn.session_summaries(
                    home, max_sessions=200, env=self.env
                )
            except Exception as exc:
                status = "error"
                limitations = _merge_limitations(
                    limitations, [f"读取 Claude 会话失败: {type(exc).__name__}: {exc}"]
                )
            else:
                sessions = listed
                limitations = _merge_limitations(limitations, list_limitations)
                status = "available" if listed else "empty"
        else:
            limitations.append(f"未找到 Claude 会话目录: {home}")
        latest = None
        if sessions:
            values = [str(item.get("updated_at") or "") for item in sessions]
            values = [value for value in values if value]
            latest = max(values) if values else None
        return {
            "source": self.source_id,
            "label": self.label,
            "found": bool(found),
            "data_path": str(home),
            "project_roots": [str(root) for root in roots],
            "status": status,
            "session_count": len(sessions),
            "latest": latest,
            "detail": f"{len(sessions)} 个会话，{len(roots)} 个会话目录"
            if status == "available"
            else (limitations[-1] if limitations else status),
            "capabilities": self.get_capabilities(),
            "limitations": limitations,
        }

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        listed, list_limitations = cn.session_summaries(
            self.home, max_sessions=max_sessions, env=self.env
        )
        limitations = _merge_limitations(self.BASE_LIMITATIONS, list_limitations)
        sessions = []
        for item in listed:
            project_path = us.normalize_path_text(item.get("project_path"))
            raw_cwd = us.normalize_path_text(item.get("cwd"))
            updated_at, _ok = us.normalize_timestamp(item.get("updated_at"))
            sessions.append(
                {
                    "source": self.source_id,
                    "source_session_id": item.get("session_id"),
                    "title": item.get("title") or "",
                    "title_source": item.get("title_source") or "",
                    "preview": item.get("preview") or "",
                    "cwd": project_path or raw_cwd,
                    "updated_at": updated_at or item.get("updated_at"),
                    "record_count": int(item.get("records") or 0),
                    "capture_method": "claude_jsonl",
                    "project_candidates": [project_path] if project_path else [],
                    "metadata": {
                        "group": item.get("group"),
                        "project_path": project_path or None,
                        "raw_cwd": raw_cwd or None,
                        "claude_tool_calls": item.get("tool_calls"),
                        "desktop_project": item.get("project"),
                        "size": item.get("size"),
                    },
                    "limitations": []
                    if project_path
                    else ["无法从 Claude 会话元数据确定项目路径，未关联项目"],
                }
            )
        return sessions, limitations

    def read_messages(self, source_session_id: str) -> dict:
        session = {
            "capture_method": "claude_jsonl",
            "capture_status": "unavailable",
        }
        base = {
            "source": self.source_id,
            "source_session_id": source_session_id,
            "session": session,
            "messages": [],
            "tool_calls": [],
            "events": [],
            "limitations": [],
        }
        try:
            path = cn.find_session_file(self.home, source_session_id, env=self.env)
            loaded = cn.parse_session_file(path, session_id=source_session_id)
            turns, _tool_results, stats, _detail, turn_limitations = cn.build_claude_turns(
                loaded
            )
        except cn.ClaudeSourceError as exc:
            base["limitations"] = _merge_limitations(
                self.BASE_LIMITATIONS, [f"Claude 会话不可读: {exc}"]
            )
            return base
        except Exception as exc:
            base["limitations"] = _merge_limitations(
                self.BASE_LIMITATIONS, [f"读取 Claude 会话失败: {type(exc).__name__}: {exc}"]
            )
            return base
        limitations = _merge_limitations(self.BASE_LIMITATIONS, turn_limitations)
        project_path = us.normalize_path_text(loaded.get("project_path"))
        cwd = us.normalize_path_text(loaded.get("cwd"))
        messages = []
        tool_calls = []
        seq = 0
        tc_seq = 0
        earliest = None
        latest = None
        for turn in turns:
            role = turn.get("role")
            timestamp, ts_ok = us.normalize_timestamp(turn.get("created_at"))
            if timestamp:
                if earliest is None or timestamp < earliest:
                    earliest = timestamp
                if latest is None or timestamp > latest:
                    latest = timestamp
            fidelity = turn.get("fidelity")
            native_ref = turn.get("native_ref") or {}
            native_id = native_ref.get("value") if isinstance(native_ref, dict) else None
            if role in ("user", "assistant", "system"):
                content = turn.get("content")
                if isinstance(content, str) and content.strip():
                    seq += 1
                    msg_limits = []
                    if turn.get("created_at") and not ts_ok:
                        _add_limit(msg_limits, "timestamp_unparsed")
                    if fidelity not in (None, "full"):
                        _add_limit(msg_limits, "source_fidelity_partial")
                    messages.append(
                        {
                            "seq": seq,
                            "role": role,
                            "content": content,
                            "timestamp": timestamp,
                            "capture_method": "claude_jsonl",
                            "capture_status": "captured"
                            if fidelity in (None, "full")
                            else "partial",
                            "source_message_id": native_id,
                            "attachments": [],
                            "limitations": msg_limits,
                            "source_ref": {
                                "kind": "claude_message",
                                "message_id": native_id or "",
                                "turn_id": turn.get("turn_id"),
                            },
                            "turn_index": turn.get("ordinal"),
                        }
                    )
            for call in turn.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                tc_seq += 1
                arguments = call.get("arguments")
                if not isinstance(arguments, dict):
                    arguments = {}
                result_excerpt = call.get("result_excerpt")
                result_ref = call.get("result_ref")
                if result_ref:
                    result_source = "result_ref"
                elif result_excerpt is not None:
                    result_source = "result_excerpt"
                else:
                    result_source = "none"
                tool_calls.append(
                    {
                        "seq": tc_seq,
                        "source_call_id": call.get("call_id"),
                        "name": call.get("name") or "unknown",
                        "arguments": arguments,
                        "result_excerpt": result_excerpt,
                        "result_source": result_source,
                        "status": call.get("status") or "unknown",
                        "timestamp": timestamp,
                        "limitations": [],
                        "metadata": {
                            "approval": call.get("approval"),
                            "result_ref": result_ref,
                            "result_call_id": call.get("result_call_id"),
                            "turn_id": turn.get("turn_id"),
                        },
                    }
                )
        session = {
            "cwd": cwd or project_path,
            "project_candidates": [project_path] if project_path else [],
            "created_at": earliest,
            "updated_at": latest,
            "capture_method": "claude_jsonl",
            "capture_status": "captured",
            "source_path": str(path),
            "source_sha256": loaded.get("sha256"),
            "source_size": loaded.get("size"),
            "record_count": loaded.get("record_count"),
            "metadata": {
                "claude_version": loaded.get("version"),
                "claude_versions": loaded.get("versions"),
                "git_branch": loaded.get("git_branch"),
                "working_directories": loaded.get("working_directories"),
                "message_turns": stats.get("mapped_message_turns"),
                "tool_calls": stats.get("tool_calls"),
                "tool_calls_with_result": stats.get("tool_calls_with_result"),
                "sidechain_records": stats.get("sidechain_records"),
            },
            "limitations": limitations,
        }
        base["session"] = session
        base["messages"] = messages
        base["tool_calls"] = tool_calls
        base["limitations"] = limitations
        return base


# ---------------------------------------------------------------------------
# TRAE Hooks adapter
# ---------------------------------------------------------------------------


def _empty_trae_bundle(source_session_id: str, db_path: Path, limitations: list) -> dict:
    return {
        "source": "trae",
        "source_session_id": source_session_id,
        "session": {
            "capture_method": "trae_hook",
            "capture_status": "unavailable",
            "limitations": limitations,
        },
        "messages": [],
        "tool_calls": [],
        "events": [],
        "limitations": limitations,
    }


def derive_trae_bundle(source_session_id: str, events: list[dict], db_path: Path) -> dict:
    """Derive unified messages from raw TRAE hook events without guessing gaps."""
    limitations = list(TraeAdapter.BASE_LIMITATIONS)
    messages = []
    events_out = []
    meta = {
        "hook_db": str(db_path),
        "agent_id": None,
        "agent_type": None,
        "startup_source": None,
        "workspace_roots": [],
        "event_count": len(events),
        "event_types": {},
        "session_start_count": 0,
        "integrity_failures": 0,
        "missing_stop_turns": 0,
        "orphan_stop_events": 0,
        "duplicate_pairs": 0,
    }
    cwd_raw = ""
    roots = []
    first_prompt = ""
    times = []
    pending = None
    turn_index = 0
    seq = 0
    missing_stop = 0
    orphan_stop = 0
    corrupt = 0
    for event in events:
        event_type = event.get("event_type") or "unknown"
        meta["event_types"][event_type] = meta["event_types"].get(event_type, 0) + 1
        payload = event.get("payload")
        payload_json = event.get("payload_json")
        integrity_ok = bool(event.get("integrity_ok"))
        processing = "processed"
        event_limits = []
        msg_limits = []
        if not isinstance(payload_json, str):
            payload_json = ""
        if not integrity_ok:
            processing = "integrity_failed"
            corrupt += 1
            event_limits.append("content_sha256_mismatch")
            limitations.append(
                f"事件 #{event.get('id')} 内容完整性校验失败（SHA-256 不一致），未用于生成消息，原始记录保留"
            )
        elif not isinstance(payload, dict):
            processing = "invalid_payload"
            event_limits.append("payload_unparseable")
            limitations.append(f"事件 #{event.get('id')} 载荷无法解析为 JSON 对象，未用于生成消息")
        else:
            received_at = event.get("received_at")
            norm_time, ts_ok = us.normalize_timestamp(received_at)
            if norm_time and ts_ok:
                times.append(norm_time)
            payload_cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
            if payload_cwd.strip() and not cwd_raw:
                cwd_raw = payload_cwd.strip()
            payload_roots = payload.get("workspace_roots")
            if isinstance(payload_roots, list):
                for root in payload_roots:
                    if isinstance(root, str) and root.strip() and root not in roots:
                        roots.append(root.strip())
                    if isinstance(root, str) and root.strip() and not cwd_raw:
                        cwd_raw = root.strip()
            is_core = event_type in TRAE_EVENT_TYPES
            if not is_core:
                processing = "ignored"
                event_limits.append("event_type_not_indexed")
            elif event_type == "SessionStart":
                meta["session_start_count"] += 1
                if payload.get("source"):
                    meta["startup_source"] = payload.get("source")
                if payload.get("agent_id"):
                    meta["agent_id"] = payload.get("agent_id")
                if payload.get("agent_type"):
                    meta["agent_type"] = payload.get("agent_type")
            elif event_type == "UserPromptSubmit":
                prompt = payload.get("prompt")
                if not isinstance(prompt, str) or prompt == "":
                    processing = "invalid_payload"
                    event_limits.append("missing_prompt")
                    limitations.append(
                        f"事件 #{event.get('id')} UserPromptSubmit 缺少有效 prompt，未生成用户消息"
                    )
                else:
                    if pending is not None:
                        previous = messages[pending["msg_index"]]
                        _add_limit(previous["limitations"], "missing_stop_event")
                        missing_stop += 1
                    turn_index += 1
                    seq += 1
                    if not first_prompt:
                        first_prompt = prompt
                    c_hash = us.content_hash(prompt)
                    messages.append(
                        {
                            "seq": seq,
                            "role": "user",
                            "content": prompt,
                            "timestamp": norm_time,
                            "capture_method": "trae_hook",
                            "capture_status": "captured",
                            "source_message_id": None,
                            "content_hash": c_hash,
                            "attachments": [],
                            "limitations": [],
                            "source_ref": {
                                "kind": "trae_hook_event",
                                "event_id": event.get("id"),
                                "content_sha256": event.get("content_sha256"),
                            },
                            "turn_index": turn_index,
                        }
                    )
                    pending = {
                        "msg_index": len(messages) - 1,
                        "turn_index": turn_index,
                        "event_id": event.get("id"),
                    }
            elif event_type == "Stop":
                text = payload.get("last_assistant_message")
                if not isinstance(text, str) or text == "":
                    processing = "invalid_payload"
                    event_limits.append("missing_assistant_message")
                    limitations.append(
                        f"事件 #{event.get('id')} Stop 缺少有效 last_assistant_message，未生成 AI 消息"
                    )
                else:
                    if pending is None:
                        orphan_stop += 1
                        turn_index += 1
                        current_turn = turn_index
                        msg_limits.append("orphan_stop_event")
                    else:
                        current_turn = pending["turn_index"]
                        pending = None
                    if payload.get("stop_hook_active") is True:
                        msg_limits.append("stop_hook_active")
                    seq += 1
                    messages.append(
                        {
                            "seq": seq,
                            "role": "assistant",
                            "content": text,
                            "timestamp": norm_time,
                            "capture_method": "trae_hook",
                            "capture_status": "captured",
                            "source_message_id": None,
                            "content_hash": us.content_hash(text),
                            "attachments": [],
                            "limitations": msg_limits,
                            "source_ref": {
                                "kind": "trae_hook_event",
                                "event_id": event.get("id"),
                                "content_sha256": event.get("content_sha256"),
                            },
                            "turn_index": current_turn,
                        }
                    )
        events_out.append(
            {
                "source_event_id": str(event.get("id")),
                "event_type": event_type,
                "source_session_id": source_session_id,
                "received_at": event.get("received_at"),
                "payload_json": payload_json,
                "content_sha256": event.get("content_sha256")
                or us.sha256_text(payload_json),
                "payload_bytes": int(
                    event.get("payload_bytes") or len(payload_json.encode("utf-8"))
                ),
                "processing_status": processing,
                "limitations": event_limits,
            }
        )
    if pending is not None:
        previous = messages[pending["msg_index"]]
        _add_limit(previous["limitations"], "missing_stop_event")
        missing_stop += 1
    if missing_stop:
        limitations.append(
            f"有 {missing_stop} 轮存在 UserPromptSubmit 但缺少 Stop 事件（可能中途停止或未完成），未生成 AI 回复"
        )
    if orphan_stop:
        limitations.append(
            f"有 {orphan_stop} 条 Stop 没有对应的 UserPromptSubmit（孤立回复），已按原时间保留"
        )
    if meta["session_start_count"] > 1:
        limitations.append(
            f"同一会话收到 {meta['session_start_count']} 次 SessionStart（窗口恢复会重复触发），已合并为一个会话并保留全部原始事件"
        )
    elif meta["session_start_count"] == 0:
        limitations.append("未收到 SessionStart，会话元数据来自其他事件")
    turns: dict = {}
    for message in messages:
        bucket = turns.setdefault(message.get("turn_index"), {})
        bucket.setdefault(message["role"], []).append(message)
    duplicate_pairs = 0
    order = sorted(turns)
    for prev_turn, cur_turn in zip(order, order[1:]):
        pu = turns[prev_turn].get("user") or []
        cu = turns[cur_turn].get("user") or []
        pa = turns[prev_turn].get("assistant") or []
        ca = turns[cur_turn].get("assistant") or []
        if (
            pu
            and cu
            and pa
            and ca
            and pu[0]["content_hash"] == cu[0]["content_hash"]
            and pa[0]["content_hash"] == ca[0]["content_hash"]
        ):
            duplicate_pairs += 1
            for message in cu + ca:
                _add_limit(message["limitations"], "duplicate_turn_possible_regeneration")
    if duplicate_pairs:
        limitations.append(
            f"检测到 {duplicate_pairs} 组相邻轮次用户输入与 AI 回复完全相同，可能是重新生成或重复发送；两组记录均保留，原始事件无法区分分支"
        )
    meta["integrity_failures"] = corrupt
    meta["missing_stop_turns"] = missing_stop
    meta["orphan_stop_events"] = orphan_stop
    meta["duplicate_pairs"] = duplicate_pairs
    meta["workspace_roots"] = roots
    display_cwd = us.normalize_path_text(cwd_raw)
    candidates = []
    for value in list(roots) + ([cwd_raw] if cwd_raw else []):
        normalized = us.normalize_path_text(value)
        if normalized and normalized not in candidates:
            candidates.append(normalized)
    created_at = min(times) if times else None
    updated_at = max(times) if times else None
    title = _title(first_prompt)
    preview = _preview(first_prompt)
    capture_status = "partial" if (missing_stop or orphan_stop or corrupt) else "captured"
    session = {
        "title": title,
        "title_source": "first_message" if title else "",
        "preview": preview,
        "cwd": display_cwd or (candidates[0] if candidates else None),
        "project_candidates": candidates,
        "created_at": created_at,
        "updated_at": updated_at,
        "capture_method": "trae_hook",
        "capture_status": capture_status,
        "source_path": str(db_path),
        "source_sha256": None,
        "source_size": None,
        "record_count": len(events),
        "metadata": meta,
        "limitations": limitations,
    }
    return {
        "source": "trae",
        "source_session_id": source_session_id,
        "session": session,
        "messages": messages,
        "tool_calls": [],
        "events": events_out,
        "limitations": limitations,
    }


class TraeAdapter(BaseAdapter):
    source_id = "trae"
    label = "TRAE"
    CAPABILITIES = {
        "session_list": "verified_from_hook_db",
        "messages": "verified_for_hook_events",
        "tool_calls": "unavailable",
        "attachments": "unavailable",
        "history_sessions": "unavailable_except_hooks",
        "source_access": "read_only_hook_db",
    }
    BASE_LIMITATIONS = [
        "TRAE 通过官方 Hooks（SessionStart / UserPromptSubmit / Stop）采集，只记录事件到达时可见的用户输入与 AI 最终回复",
        "TRAE Hooks 未采集工具调用参数/结果、图片和附件本体，也未接入 PreToolUse / PostToolUse / Notification",
        "用户中途停止生成不会触发 Stop，只能标记为有输入无 Stop 的未完成轮次，不推测缺失回复",
        "TRAE 重新生成会重复触发 UserPromptSubmit 与 Stop 且 payload 无消息/分支 ID；重复记录均保留并标记可能为重新生成",
    ]
    _APP_CANDIDATES = (
        r"D:\ai\Trae CN\Trae CN.exe",
        r"Trae CN\Trae CN.exe",
        r"Trae\Trae.exe",
    )

    def __init__(self, db_path=None, env=None):
        super().__init__(env)
        env = os.environ if env is None else env
        explicit = str(env.get("AGENTTRANSFER_TRAE_HOOK_DB") or "").strip()
        if db_path:
            self.db_path = Path(db_path)
        elif explicit:
            self.db_path = Path(explicit).expanduser()
        else:
            self.db_path = th.default_db_path()

    def _fetch_events(self, session_id: str | None = None) -> list[dict]:
        path = self.db_path
        if not path.is_file():
            raise us.DataLayerError(f"TRAE Hooks 数据库不存在: {path}")
        con = us.connect_readonly(path)
        try:
            tables = {
                row[0]
                for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "hook_events" not in tables:
                raise us.DataLayerError("TRAE Hooks 数据库缺少 hook_events 表")
            sql = (
                "SELECT id, event_type, session_id, cwd, workspace_roots, payload_json, "
                "content_sha256, payload_bytes, received_at, received_ts, source, schema_version "
                "FROM hook_events"
            )
            args = []
            if session_id is not None:
                sql += " WHERE session_id = ?"
                args.append(session_id)
            sql += " ORDER BY id ASC"
            rows = con.execute(sql, args).fetchall()
        except sqlite3.Error as exc:
            raise us.DataLayerError(f"读取 TRAE Hooks 数据库失败: {exc}") from exc
        finally:
            con.close()
        events = []
        for row in rows:
            payload_json = row["payload_json"]
            if not isinstance(payload_json, str):
                payload_json = ""
            try:
                payload = json.loads(payload_json)
            except ValueError:
                payload = None
            integrity_ok = us.sha256_text(payload_json) == (row["content_sha256"] or "")
            events.append(
                {
                    "id": row["id"],
                    "event_type": row["event_type"],
                    "session_id": row["session_id"],
                    "cwd": row["cwd"],
                    "workspace_roots": row["workspace_roots"],
                    "payload": payload,
                    "payload_json": payload_json,
                    "content_sha256": row["content_sha256"],
                    "payload_bytes": row["payload_bytes"],
                    "received_at": row["received_at"],
                    "received_ts": row["received_ts"],
                    "integrity_ok": integrity_ok,
                }
            )
        return events

    def detect(self) -> dict:
        limitations = list(self.BASE_LIMITATIONS)
        status = "not_found"
        event_count = 0
        session_ids = set()
        latest = None
        hooks_db_exists = self.db_path.is_file()
        if hooks_db_exists:
            try:
                events = self._fetch_events()
            except Exception as exc:
                status = "error"
                limitations = _merge_limitations(
                    limitations, [f"读取 TRAE Hooks 数据库失败: {exc}"]
                )
            else:
                event_count = len(events)
                session_ids = {event["session_id"] for event in events if event.get("session_id")}
                latest = events[-1].get("received_at") if events else None
                status = "available" if event_count else "empty"
        else:
            limitations.append(f"TRAE Hooks 数据库不存在: {self.db_path}")
        install_found = None
        for candidate in self._APP_CANDIDATES:
            path = Path(candidate)
            if not path.is_absolute():
                path = Path(os.environ.get("LOCALAPPDATA", "") or "") / "Programs" / candidate
            try:
                if path.is_file():
                    install_found = str(path)
                    break
            except OSError:
                continue
        appdata_dirs = []
        appdata = str(self.env.get("APPDATA") or "")
        if appdata:
            candidate_dir = Path(appdata) / "Trae CN"
            if candidate_dir.is_dir():
                appdata_dirs.append(str(candidate_dir))
        user_dir = Path.home() / ".trae-cn"
        if user_dir.is_dir():
            appdata_dirs.append(str(user_dir))
        global_hooks = Path.home() / ".trae-cn" / "hooks.json"
        found = bool(hooks_db_exists or install_found or appdata_dirs)
        policy_exists = th.policy_path(self.db_path).exists() if hooks_db_exists else False
        return {
            "source": self.source_id,
            "label": self.label,
            "found": found,
            "data_path": str(self.db_path),
            "hooks_db_exists": hooks_db_exists,
            "collector_policy_exists": policy_exists,
            "install_path": install_found,
            "app_data_dirs": appdata_dirs,
            "global_hooks_config_exists": global_hooks.exists(),
            "status": status,
            "session_count": len(session_ids),
            "event_count": event_count,
            "latest": latest,
            "detail": (
                f"Hooks 数据库 {event_count} 条事件 / {len(session_ids)} 个会话"
                if hooks_db_exists and status != "error"
                else (limitations[-1] if not hooks_db_exists else status)
            ),
            "capabilities": self.get_capabilities(),
            "limitations": limitations,
        }

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        limitations = list(self.BASE_LIMITATIONS)
        events = self._fetch_events()
        grouped: dict[str, list[dict]] = {}
        missing_session = 0
        for event in events:
            sid = event.get("session_id") or ""
            if not sid:
                missing_session += 1
                continue
            grouped.setdefault(sid, []).append(event)
        if missing_session:
            limitations.append(f"有 {missing_session} 条事件缺少 session_id，未形成会话")
        sessions = []
        for sid, group in grouped.items():
            bundle = derive_trae_bundle(sid, group, self.db_path)
            session = bundle["session"]
            sessions.append(
                {
                    "source": self.source_id,
                    "source_session_id": sid,
                    "title": session.get("title") or "",
                    "title_source": session.get("title_source") or "",
                    "preview": session.get("preview") or "",
                    "cwd": session.get("cwd"),
                    "updated_at": session.get("updated_at"),
                    "record_count": session.get("record_count") or len(group),
                    "capture_method": "trae_hook",
                    "capture_status": session.get("capture_status") or "captured",
                    "project_candidates": session.get("project_candidates") or [],
                    "metadata": session.get("metadata") or {},
                    "limitations": session.get("limitations") or limitations,
                }
            )
        sessions.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        return sessions[:max_sessions], limitations

    def read_messages(self, source_session_id: str) -> dict:
        try:
            events = self._fetch_events(session_id=source_session_id)
        except Exception as exc:
            return _empty_trae_bundle(
                source_session_id,
                self.db_path,
                _merge_limitations(self.BASE_LIMITATIONS, [f"读取 TRAE Hooks 数据库失败: {exc}"]),
            )
        if not events:
            return _empty_trae_bundle(
                source_session_id,
                self.db_path,
                _merge_limitations(self.BASE_LIMITATIONS, ["指定会话在 Hooks 数据库中没有事件"]),
            )
        return derive_trae_bundle(source_session_id, events, self.db_path)


class _NativeTranscriptAdapter(BaseAdapter):
    """Shared message/tool projection for native transcript adapters."""

    capture_method = ""

    def _bundle_from_turns(
        self,
        *,
        source_session_id: str,
        loaded: dict,
        turns: list[dict],
        stats: dict,
        limitations: list[str],
        capture_method: str,
        source_path: str | None,
        source_sha256: str | None,
        source_size: int | None,
        extra_metadata: dict | None = None,
    ) -> dict:
        messages = []
        tool_calls = []
        seq = 0
        tc_seq = 0
        earliest = None
        latest = None
        partial = False
        for turn in turns:
            role = turn.get("role")
            timestamp, ts_ok = us.normalize_timestamp(turn.get("created_at"))
            if timestamp:
                if earliest is None or timestamp < earliest:
                    earliest = timestamp
                if latest is None or timestamp > latest:
                    latest = timestamp
            fidelity = turn.get("fidelity")
            if fidelity not in (None, "full"):
                partial = True
            native_ref = turn.get("native_ref") or {}
            native_id = native_ref.get("value") if isinstance(native_ref, dict) else None
            if role in ("user", "assistant", "system"):
                content = turn.get("content")
                if isinstance(content, str) and content.strip():
                    seq += 1
                    msg_limits = []
                    if turn.get("created_at") and not ts_ok:
                        _add_limit(msg_limits, "timestamp_unparsed")
                    if fidelity not in (None, "full"):
                        _add_limit(msg_limits, "source_fidelity_partial")
                    messages.append(
                        {
                            "seq": seq,
                            "role": role,
                            "content": content,
                            "timestamp": timestamp,
                            "capture_method": turn.get("capture_method") or capture_method,
                            "capture_status": "captured" if fidelity in (None, "full") else "partial",
                            "source_message_id": native_id,
                            "attachments": [],
                            "limitations": msg_limits,
                            "source_ref": {
                                "kind": "native_step",
                                "turn_id": turn.get("turn_id"),
                                "step": native_id or "",
                            },
                            "turn_index": turn.get("ordinal"),
                        }
                    )
            for call in turn.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                tc_seq += 1
                arguments = call.get("arguments")
                if not isinstance(arguments, dict):
                    arguments = {}
                result_excerpt = call.get("result_excerpt")
                result_ref = call.get("result_ref")
                if result_ref:
                    result_source = "result_ref"
                elif result_excerpt is not None:
                    result_source = "result_excerpt"
                else:
                    result_source = "none"
                tool_calls.append(
                    {
                        "seq": tc_seq,
                        "source_call_id": call.get("call_id"),
                        "name": call.get("name") or "unknown",
                        "arguments": arguments,
                        "result_excerpt": result_excerpt,
                        "result_source": result_source,
                        "status": call.get("status") or "unknown",
                        "timestamp": timestamp,
                        "limitations": [],
                        "metadata": {
                            "approval": call.get("approval"),
                            "exit_code": call.get("exit_code"),
                            "result_ref": result_ref,
                            "turn_id": turn.get("turn_id"),
                        },
                    }
                )
        cwd = us.normalize_path_text(loaded.get("cwd") or loaded.get("project_path"))
        candidates = [
            str(item)
            for item in (loaded.get("project_candidates") or [cwd] if cwd else loaded.get("project_candidates") or [])
            if item
        ]
        session = {
            "title": _title(loaded.get("title") or ""),
            "title_source": loaded.get("title_source") or "",
            "preview": _preview(loaded.get("preview") or ""),
            "cwd": cwd,
            "project_candidates": candidates,
            "created_at": earliest,
            "updated_at": us.normalize_timestamp(loaded.get("updated_at"))[0] or latest,
            "capture_method": capture_method,
            "capture_status": "partial" if partial or limitations else "captured",
            "source_path": source_path,
            "source_sha256": source_sha256,
            "source_size": source_size,
            "record_count": loaded.get("record_count") or len(messages),
            "metadata": {
                "native_stats": stats,
                "source_layer": loaded.get("source_layer"),
                "visible": loaded.get("visible", True),
                "hidden_reason": loaded.get("hidden_reason"),
                **(extra_metadata or {}),
            },
            "limitations": list(dict.fromkeys(limitations)),
        }
        return {
            "source": self.source_id,
            "source_session_id": source_session_id,
            "session": session,
            "messages": messages,
            "tool_calls": tool_calls,
            "events": [],
            "limitations": list(dict.fromkeys(limitations)),
        }


class AntigravityAdapter(_NativeTranscriptAdapter):
    source_id = "antigravity"
    label = "Antigravity"
    capture_method = "antigravity_transcript"
    CAPABILITIES = {
        "session_list": "verified_from_summary_db",
        "messages": "verified_from_transcript",
        "tool_calls": "synthesized_call_ids",
        "attachments": "metadata_only",
        "history_sessions": "transcript_only",
        "approvals": "unavailable",
        "system_prompt": "missing",
        "source_access": "read_only_sqlite_or_bounded_snapshot",
    }
    BASE_LIMITATIONS = [
        "Antigravity 仅只读解析 conversation_summaries.db 与 brain/*/transcript.jsonl；优先 mode=ro，Windows 锁且库小于 64MB 时才用临时只读快照",
        "嵌套子会话、工作流代理（agent_name）、killed、归档与空壳会话计入隐藏数量，不进入统一会话列表",
        "来源工具调用不含原生 call_id，使用确定性来源坐标（会话语义+step+序号）标记；system_prompt 与逐项审批保持 missing",
        "不创建、不恢复 Antigravity 原生聊天会话，也不自动执行终端命令",
    ]

    def __init__(self, home=None, env=None):
        super().__init__(env)
        env = os.environ if env is None else env
        self.home = Path(home) if home else ag.resolve_antigravity_home(None, env)

    def detect(self) -> dict:
        limitations = list(self.BASE_LIMITATIONS)
        info = ag.detect_antigravity(self.home, self.env)
        sessions, list_lims = [], []
        status = "not_found"
        if info.get("found"):
            try:
                sessions, list_lims = ag.scan_sessions(self.home, max_sessions=200, env=self.env)
            except Exception as exc:  # noqa: BLE001
                status = "error"
                limitations.append(f"读取 Antigravity 会话失败: {type(exc).__name__}: {exc}")
            else:
                limitations = _merge_limitations(limitations, list_lims)
                visible = [item for item in sessions if item.get("visible", True)]
                hidden = len(sessions) - len(visible)
                if hidden:
                    limitations.append(f"已隐藏 {hidden} 条子会话/工作流代理/归档记录")
                status = "available" if visible else "empty"
        else:
            limitations.append(f"未找到 Antigravity 数据目录: {self.home}")
        visible = [item for item in sessions if item.get("visible", True)]
        latest = max((str(item.get("updated_at") or "") for item in visible), default="") or None
        return {
            "source": self.source_id,
            "label": self.label,
            "found": bool(info.get("found")),
            "data_path": str(self.home),
            "status": status,
            "session_count": len(visible),
            "hidden_count": len(sessions) - len(visible),
            "latest": latest,
            "detail": (
                f"{len(visible)} 个可见会话"
                if status == "available"
                else (limitations[-1] if limitations else status)
            ),
            "capabilities": self.get_capabilities(),
            "limitations": limitations,
            "summary_db_found": bool(info.get("summary_db_found")),
            "brain_transcripts_found": bool(info.get("brain_transcripts_found")),
        }

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        sessions, list_lims = ag.scan_sessions(
            self.home, max_sessions=max(200, int(max_sessions) * 3), env=self.env
        )
        limitations = _merge_limitations(self.BASE_LIMITATIONS, list_lims)
        hidden = [item for item in sessions if not item.get("visible", True)]
        rows = sessions if include_hidden else [item for item in sessions if item.get("visible", True)]
        if not include_hidden and hidden:
            limitations.append(f"已跳过 {len(hidden)} 条子会话/工作流代理/归档记录")
        output = []
        for item in rows[:max_sessions]:
            updated_at, _ok = us.normalize_timestamp(item.get("updated_at"))
            cwd = us.normalize_path_text(item.get("cwd"))
            output.append(
                {
                    "source": self.source_id,
                    "source_session_id": item.get("session_id"),
                    "title": item.get("title") or "",
                    "title_source": item.get("title_source") or "",
                    "preview": item.get("preview") or "",
                    "cwd": cwd,
                    "updated_at": updated_at or item.get("updated_at"),
                    "record_count": int(item.get("record_count") or 0),
                    "capture_method": item.get("capture_method") or self.capture_method,
                    "capture_status": "captured",
                    "project_candidates": item.get("project_candidates") or ([cwd] if cwd else []),
                    "metadata": {
                        "antigravity_source_layer": item.get("source_layer"),
                        "visible": bool(item.get("visible", True)),
                        "hidden_reason": item.get("hidden_reason"),
                        "agent_name": item.get("agent_name"),
                        "tool_calls": item.get("tool_calls"),
                    },
                    "limitations": list(item.get("limitations") or []),
                }
            )
        return output, limitations

    def read_messages(self, source_session_id: str) -> dict:
        base = {
            "source": self.source_id,
            "source_session_id": source_session_id,
            "session": {"capture_method": self.capture_method, "capture_status": "unavailable"},
            "messages": [],
            "tool_calls": [],
            "events": [],
            "limitations": list(self.BASE_LIMITATIONS),
        }
        try:
            loaded = ag.load_session(self.home, source_session_id)
            turns, _tool_results, stats, detail, turn_lims = ag.build_antigravity_turns(loaded)
        except Exception as exc:  # noqa: BLE001
            base["limitations"] = _merge_limitations(
                self.BASE_LIMITATIONS, [f"读取 Antigravity 会话失败: {type(exc).__name__}: {exc}"]
            )
            return base
        limitations = _merge_limitations(
            self.BASE_LIMITATIONS, loaded.get("limitations") or [], turn_lims
        )
        files = loaded.get("files") or []
        first = files[0] if files else {}
        return self._bundle_from_turns(
            source_session_id=source_session_id,
            loaded=loaded,
            turns=turns,
            stats=stats,
            limitations=limitations,
            capture_method=self.capture_method,
            source_path=loaded.get("path"),
            source_sha256=first.get("sha256"),
            source_size=first.get("size"),
            extra_metadata={
                "backfilled_fields": detail.get("backfilled_fields"),
                "partial_reasons": detail.get("partial_reasons"),
                "redactions": detail.get("redactions"),
            },
        )

    def export_context(self, source_session_id: str) -> dict:
        bundle = self.read_messages(source_session_id)
        return {
            "schema_version": DATA_LAYER_VERSION,
            "source": self.source_id,
            "source_session_id": source_session_id,
            "exported_at": us.now_iso(),
            "session": bundle.get("session") or {},
            "messages": bundle.get("messages") or [],
            "tool_calls": bundle.get("tool_calls") or [],
            "limitations": bundle.get("limitations") or [],
            "redaction": {"applied": True, "note": "落盘前已执行确定性脱敏"},
        }


class CursorAdapter(_NativeTranscriptAdapter):
    source_id = "cursor"
    label = "Cursor"
    capture_method = "cursor_disk_kv"
    CAPABILITIES = {
        "session_list": "verified_cursor_disk_kv",
        "messages": "verified_cursor_disk_kv",
        "tool_calls": "verified_toolFormerData",
        "approvals": "verified_toolFormerData",
        "attachments": "unavailable",
        "history_sessions": "verified_cursor_disk_kv_or_jsonl_fallback",
        "system_prompt": "missing",
        "source_access": "read_only_indexed_sqlite",
    }
    BASE_LIMITATIONS = [
        "Cursor 仅以 mode=ro 执行 cursorDiskKV 索引范围查询（composerData:* 与 bubbleId:<id>:*）；禁止读取 agentKv:*、checkpointId:*，禁止复制全局库",
        "全局 state.vscdb 不可用时可只读回退 agent-transcripts JSONL，并在 source_layer 标注 cursor_agent_transcripts_jsonl",
        "空壳/归档 composer 计入隐藏数量；system_prompt 与目标模型保持 missing/unknown，不猜测",
        "不创建 Cursor 原生聊天会话，仅在工作区打开文件夹",
    ]

    def __init__(self, home=None, cli_home=None, env=None):
        super().__init__(env)
        env = os.environ if env is None else env
        self.cursor_home = Path(home) if home else cu.resolve_cursor_user_dir(None, env)
        self.cli_home = (
            Path(cli_home) if cli_home else cu.resolve_cursor_cli_home(None, env)
        )

    def detect(self) -> dict:
        env = dict(self.env)
        if self.cli_home:
            env["CURSOR_CLI_HOME"] = str(self.cli_home)
        info = cu.detect_cursor(self.cursor_home, env)
        limitations = list(self.BASE_LIMITATIONS)
        sessions, list_lims = [], []
        status = "not_found"
        if info.get("found"):
            try:
                sessions, list_lims = cu.scan_sessions(
                    self.cursor_home, max_sessions=200, env=env, cli_home=self.cli_home
                )
            except Exception as exc:  # noqa: BLE001
                status = "error"
                limitations.append(f"读取 Cursor 会话失败: {type(exc).__name__}: {exc}")
            else:
                limitations = _merge_limitations(limitations, list_lims)
                visible = [item for item in sessions if item.get("visible", True)]
                hidden = len(sessions) - len(visible)
                if hidden:
                    limitations.append(f"已隐藏 {hidden} 条空壳或归档会话")
                status = "available" if visible else "empty"
        else:
            limitations.append("未检测到 Cursor 数据目录或全局 state.vscdb（未安装客户端属正常）")
        visible = [item for item in sessions if item.get("visible", True)]
        latest = max((str(item.get("updated_at") or "") for item in visible), default="") or None
        return {
            "source": self.source_id,
            "label": self.label,
            "found": bool(info.get("found")),
            "data_path": str(self.cursor_home),
            "status": status,
            "session_count": len(visible),
            "hidden_count": len(sessions) - len(visible),
            "latest": latest,
            "detail": (
                f"{len(visible)} 个可见会话"
                if status == "available"
                else (limitations[-1] if limitations else status)
            ),
            "capabilities": self.get_capabilities(),
            "limitations": limitations,
            "global_storage_db_found": bool(info.get("global_storage_db_found")),
            "workspace_storage_found": bool(info.get("workspace_storage_found")),
            "transcript_count": int(info.get("transcript_count") or 0),
        }

    def list_sessions(self, max_sessions: int = 200, include_hidden: bool = False):
        sessions, list_lims = cu.scan_sessions(
            self.cursor_home,
            max_sessions=max(200, int(max_sessions) * 3),
            env=self.env,
            cli_home=self.cli_home,
        )
        limitations = _merge_limitations(self.BASE_LIMITATIONS, list_lims)
        hidden = [item for item in sessions if not item.get("visible", True)]
        rows = sessions if include_hidden else [item for item in sessions if item.get("visible", True)]
        if not include_hidden and hidden:
            limitations.append(f"已跳过 {len(hidden)} 条空壳或归档会话")
        output = []
        for item in rows[:max_sessions]:
            updated_at, _ok = us.normalize_timestamp(item.get("updated_at"))
            cwd = us.normalize_path_text(item.get("cwd"))
            output.append(
                {
                    "source": self.source_id,
                    "source_session_id": item.get("session_id"),
                    "title": item.get("title") or "",
                    "title_source": item.get("title_source") or "",
                    "preview": item.get("preview") or "",
                    "cwd": cwd,
                    "updated_at": updated_at or item.get("updated_at"),
                    "record_count": int(item.get("record_count") or 0),
                    "capture_method": item.get("capture_method") or self.capture_method,
                    "capture_status": "captured",
                    "project_candidates": item.get("project_candidates") or ([cwd] if cwd else []),
                    "metadata": {
                        "cursor_source_layer": item.get("source_layer"),
                        "visible": bool(item.get("visible", True)),
                        "hidden_reason": item.get("hidden_reason"),
                        "tool_calls": item.get("tool_calls"),
                        "project": item.get("project"),
                    },
                    "limitations": list(item.get("limitations") or []),
                }
            )
        return output, limitations

    def read_messages(self, source_session_id: str) -> dict:
        base = {
            "source": self.source_id,
            "source_session_id": source_session_id,
            "session": {"capture_method": self.capture_method, "capture_status": "unavailable"},
            "messages": [],
            "tool_calls": [],
            "events": [],
            "limitations": list(self.BASE_LIMITATIONS),
        }
        try:
            loaded = cu.load_session(
                self.cursor_home,
                source_session_id,
                env=self.env,
                cli_home=self.cli_home,
            )
            turns, _tool_results, stats, detail, turn_lims = cu.build_cursor_turns(loaded)
        except Exception as exc:  # noqa: BLE001
            base["limitations"] = _merge_limitations(
                self.BASE_LIMITATIONS, [f"读取 Cursor 会话失败: {type(exc).__name__}: {exc}"]
            )
            return base
        limitations = _merge_limitations(
            self.BASE_LIMITATIONS, loaded.get("limitations") or [], turn_lims
        )
        files = loaded.get("files") or []
        first = files[0] if files else {}
        layer = loaded.get("source_layer") or "cursorDiskKV"
        capture_method = (
            "cursor_agent_transcript" if layer == "agent_transcripts_jsonl" else "cursor_disk_kv"
        )
        return self._bundle_from_turns(
            source_session_id=source_session_id,
            loaded=loaded,
            turns=turns,
            stats=stats,
            limitations=limitations,
            capture_method=capture_method,
            source_path=loaded.get("path"),
            source_sha256=first.get("sha256"),
            source_size=first.get("size"),
            extra_metadata={
                "source_layer": layer,
                "query_log": detail.get("query_log"),
                "approval_decisions": detail.get("approval_decisions"),
                "redactions": detail.get("redactions"),
            },
        )

    def export_context(self, source_session_id: str) -> dict:
        bundle = self.read_messages(source_session_id)
        return {
            "schema_version": DATA_LAYER_VERSION,
            "source": self.source_id,
            "source_session_id": source_session_id,
            "exported_at": us.now_iso(),
            "session": bundle.get("session") or {},
            "messages": bundle.get("messages") or [],
            "tool_calls": bundle.get("tool_calls") or [],
            "limitations": bundle.get("limitations") or [],
            "redaction": {"applied": True, "note": "落盘前已执行确定性脱敏"},
        }


def make_adapter(
    source: str,
    *,
    codex_home=None,
    claude_home=None,
    trae_db=None,
    antigravity_home=None,
    cursor_home=None,
    cursor_cli_home=None,
    env=None,
):
    if source == "codex":
        return CodexAdapter(home=codex_home, env=env)
    if source == "claude":
        return ClaudeAdapter(home=claude_home, env=env)
    if source == "trae":
        return TraeAdapter(db_path=trae_db, env=env)
    if source == "antigravity":
        return AntigravityAdapter(home=antigravity_home, env=env)
    if source == "cursor":
        return CursorAdapter(home=cursor_home, cli_home=cursor_cli_home, env=env)
    raise ValueError(f"未知来源: {source}")


def detect_sources(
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
    if sources is not None:
        order = list(sources)
    elif (
        include_new_sources
        or antigravity_home is not None
        or cursor_home is not None
        or cursor_cli_home is not None
    ):
        order = list(us.FIVE_SOURCE_ORDER)
    else:
        order = list(us.SOURCE_ORDER)
    results = []
    for source in order:
        adapter = make_adapter(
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
            info = adapter.detect()
        except Exception as exc:
            info = {
                "source": source,
                "label": us.SOURCE_LABELS.get(source, source),
                "found": False,
                "data_path": None,
                "status": "error",
                "session_count": 0,
                "detail": f"{type(exc).__name__}: {exc}",
                "capabilities": adapter.get_capabilities(),
                "limitations": _merge_limitations(
                    adapter.get_limitations(),
                    [f"来源检测失败: {type(exc).__name__}: {exc}"],
                ),
            }
        results.append(info)
    return results


def merge_bundle(descriptor: dict, detail: dict) -> dict:
    """Merge list descriptor and read_messages detail into one indexable bundle."""
    session = detail.get("session") or {}
    metadata = {}
    metadata.update(descriptor.get("metadata") or {})
    metadata.update(session.get("metadata") or {})
    limitations = _merge_limitations(
        descriptor.get("limitations") or [],
        session.get("limitations") or [],
        detail.get("limitations") or [],
    )
    title = descriptor.get("title") or session.get("title") or ""
    title_source = descriptor.get("title_source") or session.get("title_source") or ""
    if not title and descriptor.get("preview"):
        title = _title(descriptor.get("preview") or "")
    if title and not title_source:
        title_source = "source_title"
    preview = descriptor.get("preview") or _preview(title) or session.get("preview") or ""
    cwd = session.get("cwd") or descriptor.get("cwd")
    candidates = session.get("project_candidates")
    if candidates is None:
        candidates = descriptor.get("project_candidates") or []
    capture_status = session.get("capture_status") or descriptor.get("capture_status") or "captured"
    bundle = {
        "source": descriptor.get("source") or detail.get("source"),
        "source_session_id": descriptor.get("source_session_id")
        or detail.get("source_session_id"),
        "title": title,
        "title_source": title_source,
        "preview": preview,
        "cwd": cwd,
        "project_candidates": list(candidates or []),
        "created_at": session.get("created_at") or descriptor.get("created_at"),
        "updated_at": session.get("updated_at") or descriptor.get("updated_at"),
        "capture_method": session.get("capture_method")
        or descriptor.get("capture_method")
        or "",
        "capture_status": capture_status,
        "source_path": session.get("source_path") or descriptor.get("source_path"),
        "source_sha256": session.get("source_sha256") or descriptor.get("source_sha256"),
        "source_size": session.get("source_size")
        if session.get("source_size") is not None
        else descriptor.get("source_size"),
        "record_count": descriptor.get("record_count")
        if descriptor.get("record_count") is not None
        else session.get("record_count", 0),
        "metadata": metadata,
        "limitations": limitations,
        "messages": detail.get("messages") or [],
        "tool_calls": detail.get("tool_calls") or [],
        "events": detail.get("events") or [],
    }
    if not candidates:
        _add_limit(bundle["limitations"], "无法从来源确定项目路径，未关联项目")
    return bundle
