"""Phase 24 one-click local AI switch engine.

Builds a valid Agent Passport from unified sessions + development memory, then
dispatches to the concrete target capability with explicit degradation and
verifiable handoff files:

- target Claude: claude_workspace (isolated worktree + materials + CLAUDE.md)
- target TRAE:   trae_workspace + .trae/mcp.json (+ optional one-time hooks)
- target Codex:  experimental codex_thread, fallback generic materials
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import attach_dispatch
import claude_native as cn
import context_filter as cf
import codex_native as cnx
import dev_memory as dm
import passport as pp
import passport_common as pc
import trae_hooks as th
import unified_data as ud
import unified_store as us

SWITCH_SCHEMA_VERSION = "agenttransfer.switch.v1"
TOOLS = ("codex", "claude", "trae")
TOOL_LABELS = {"codex": "Codex", "claude": "Claude Code", "trae": "TRAE"}
TOOL_PRODUCTS = {"codex": "Codex", "claude": "Claude Code", "trae": "TRAE"}
CONTEXT_MODES = dict(dm.CONTEXT_MODES)
_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
)

TARGET_PLANS = {
    "claude": {
        "primary_target": "claude_workspace",
        "primary_automation_level": "claude_workspace",
        "primary_automation_label": "Claude 工作区（隔离工作树 + MCP 状态按检测结果）",
        "fallback_target": "generic",
        "fallback_automation_level": "generic_materials",
        "fallback_automation_label": "材料目录（自动降级，需手动接手）",
        "requires_git_repo": True,
        "notes": [
            "在隔离 Git 工作树中恢复项目基线，不修改原工作区。",
            "写入 AGENTTRANSFER_HANDOFF.md 与 CLAUDE.md 入口；Claude CLI 存在时合并 .mcp.json。",
        ],
    },
    "trae": {
        "primary_target": "trae_workspace",
        "primary_automation_level": "trae_workspace_mcp",
        "primary_automation_label": "TRAE 工作区 + MCP 配置",
        "fallback_target": "generic",
        "fallback_automation_level": "generic_materials",
        "fallback_automation_label": "材料目录（自动降级，需手动接手）",
        "requires_git_repo": True,
        "notes": [
            "在隔离 Git 工作树中恢复项目基线，并在 .trae/mcp.json 合并 Passport MCP 服务。",
            "写入 .trae/rules/agenttransfer_handoff.md 与 AGENTTRANSFER_HANDOFF.md。",
            "可选：安装项目级 Hooks 并预备一次性 SessionStart 上下文注入（需在 TRAE 中信任并启用）。",
        ],
    },
    "codex": {
        "primary_target": "codex_thread",
        "primary_automation_level": "experimental_codex_thread",
        "primary_automation_label": "实验性：新建 Codex 线程并注入历史",
        "fallback_target": "generic",
        "fallback_automation_level": "generic_materials",
        "fallback_automation_label": "材料目录（自动降级，需手动接手）",
        "requires_git_repo": True,
        "notes": [
            "优先通过 Codex app-server 新建线程并注入 Passport 历史（不恢复原会话、不重放工具）。",
            "Codex CLI 不可用、认证失败或注入失败时自动降级为通用材料目录。",
            "注入历史项在 thread/items/list 中不可回读，属于实验能力限制。",
        ],
    },
}


class SwitchError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict | str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _session_summary(session: dict) -> dict:
    return {
        "id": session.get("id"),
        "source": session.get("source"),
        "source_session_id": session.get("source_session_id"),
        "project_id": session.get("project_id"),
        "title": session.get("title") or "",
        "created_at": session.get("created_at"),
        "updated_at": session.get("updated_at"),
        "message_count": int(session.get("message_count") or 0),
        "tool_call_count": int(session.get("tool_call_count") or 0),
        "cwd": session.get("cwd"),
        "capture_status": session.get("capture_status") or "unknown",
    }


def _git_probe(repo: Path | str | None) -> dict:
    if not repo:
        return {
            "path": None,
            "exists": False,
            "is_git": False,
            "has_project_code": False,
            "head": None,
            "dirty_count": None,
            "error": "repo_missing",
        }
    path = Path(str(repo)).expanduser()
    evidence = pc.project_code_evidence(path) if path.is_dir() else {"has_project_code": False}
    result = {
        "path": str(path),
        "exists": path.is_dir(),
        "is_git": False,
        "has_project_code": bool(evidence.get("has_project_code")),
        "head": None,
        "dirty_count": None,
        "error": None,
    }
    if not path.is_dir():
        result["error"] = "repo_not_directory"
        return result
    if not result["has_project_code"]:
        result["error"] = "project_code_missing"
        return result
    try:
        inside = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            result["error"] = "not_git_repo"
            return result
        result["is_git"] = True
        head = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        if head.returncode == 0:
            result["head"] = head.stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
        if status.returncode == 0:
            result["dirty_count"] = len(
                [line for line in status.stdout.splitlines() if line.strip()]
            )
    except (OSError, subprocess.SubprocessError) as exc:
        result["error"] = type(exc).__name__
    return result


def _tool_capability(target: str) -> dict:
    if target == "codex":
        try:
            binary = cnx.resolve_codex_bin(None)
            found, path, source, error = True, str(binary), "resolved", None
        except cnx.CodexNativeError as exc:
            found, path, source, error = False, None, None, exc.code
        return {
            "id": "codex",
            "label": TOOL_LABELS["codex"],
            "primary_target": "codex_thread",
            "primary_automation_level": "experimental_codex_thread",
            "primary_automation_label": TARGET_PLANS["codex"]["primary_automation_label"],
            "fallback_target": "generic",
            "fallback_automation_level": "generic_materials",
            "fallback_automation_label": TARGET_PLANS["codex"]["fallback_automation_label"],
            "primary_capability": {
                "found": found,
                "path": path,
                "source": source,
                "error": error,
            },
            "notes": TARGET_PLANS["codex"]["notes"],
        }
    if target == "claude":
        resolved = cn.resolve_claude_bin(None)
        return {
            "id": "claude",
            "label": TOOL_LABELS["claude"],
            "primary_target": "claude_workspace",
            "primary_automation_level": "claude_workspace",
            "primary_automation_label": TARGET_PLANS["claude"]["primary_automation_label"],
            "fallback_target": "generic",
            "fallback_automation_level": "generic_materials",
            "fallback_automation_label": TARGET_PLANS["claude"]["fallback_automation_label"],
            "primary_capability": {
                "found": bool(resolved.get("found")),
                "path": resolved.get("path"),
                "source": resolved.get("source"),
                "mcp_verification": bool(resolved.get("found")),
            },
            "notes": TARGET_PLANS["claude"]["notes"],
        }
    return {
        "id": "trae",
        "label": TOOL_LABELS["trae"],
        "primary_target": "trae_workspace",
        "primary_automation_level": "trae_workspace_mcp",
        "primary_automation_label": TARGET_PLANS["trae"]["primary_automation_label"],
        "fallback_target": "generic",
        "fallback_automation_level": "generic_materials",
        "fallback_automation_label": TARGET_PLANS["trae"]["fallback_automation_label"],
        "primary_capability": {
            "workspace": True,
            "mcp_config": True,
            "hooks_once_events": list(th.ONCE_CONTEXT_EVENTS),
            "hooks_once_status": "documented_protocol_supported",
        },
        "notes": TARGET_PLANS["trae"]["notes"],
    }


def _directions() -> list[dict]:
    items = []
    for source in TOOLS:
        for target in TOOLS:
            if source == target:
                continue
            plan = TARGET_PLANS[target]
            items.append(
                {
                    "source": source,
                    "source_label": TOOL_LABELS[source],
                    "target": target,
                    "target_label": TOOL_LABELS[target],
                    "direction": f"{source}_to_{target}",
                    "direction_label": f"{TOOL_LABELS[source]} → {TOOL_LABELS[target]}",
                    "primary_target": plan["primary_target"],
                    "primary_automation_level": plan["primary_automation_level"],
                    "primary_automation_label": plan["primary_automation_label"],
                    "fallback_target": plan["fallback_target"],
                    "fallback_automation_level": plan["fallback_automation_level"],
                    "fallback_automation_label": plan["fallback_automation_label"],
                    "notes": list(plan["notes"]),
                }
            )
    return items


def get_switch_options(db_path, *, project_id: str | None = None) -> dict:
    db_path = Path(db_path)
    projects = ud.list_projects(db_path, with_counts=True)
    selected_project = None
    if project_id:
        selected_project = next((p for p in projects if p["id"] == project_id), None)
        if selected_project is None:
            raise SwitchError("project_not_found", "找不到所选项目。", {"project_id": project_id})
    sessions = []
    sessions_by_source = {source: [] for source in TOOLS}
    if selected_project is not None:
        raw_sessions = ud.list_sessions(db_path, project_id=selected_project["id"], limit=2000)
        for item in raw_sessions:
            summary = _session_summary(item)
            sessions.append(summary)
            if summary["source"] in sessions_by_source:
                sessions_by_source[summary["source"]].append(summary)
    project_items = []
    for project in projects:
        project_items.append(
            {
                "id": project["id"],
                "name": project["name"],
                "root_path": project.get("root_path"),
                "git_root": project.get("git_root"),
                "identity_kind": project.get("identity_kind"),
                "session_count": project.get("session_count"),
                "message_count": project.get("message_count"),
                "sources": project.get("sources") or [],
                "session_counts_by_source": project.get("session_counts_by_source") or {},
            }
        )
    return {
        "schema_version": SWITCH_SCHEMA_VERSION,
        "projects": project_items,
        "selected_project": (
            {
                "id": selected_project["id"],
                "name": selected_project["name"],
                "root_path": selected_project.get("root_path"),
            }
            if selected_project
            else None
        ),
        "sessions": sessions,
        "sessions_by_source": sessions_by_source,
        "sources": [
            {"id": source, "label": TOOL_LABELS[source]} for source in TOOLS
        ],
        "targets": [_tool_capability(target) for target in TOOLS],
        "directions": _directions(),
        "context_modes": [
            {"id": mode, "label": label, "description": dm.CONTEXT_MODE_DESCRIPTIONS[mode]}
            for mode, label in CONTEXT_MODES.items()
        ],
        "token_estimation": {
            "method": dm.TOKEN_ESTIMATE_METHOD,
            "description": dm.TOKEN_ESTIMATE_DESCRIPTION,
        },
        "hooks_research": {
            "events": list(th.ONCE_CONTEXT_EVENTS),
            "protocol": "official TRAE hookSpecificOutput.additionalContext stdout JSON",
            "status": "implemented_opt_in",
            "trust_required": True,
        },
    }


def _normalize_scope(
    db_path: Path,
    *,
    project_id: str | None,
    source: str | None,
    target: str | None,
    session_ids,
) -> tuple[dict, str, str, list[dict]]:
    source = str(source or "").strip()
    target = str(target or "").strip()
    if source not in TOOLS:
        raise SwitchError("bad_source", "来源必须是 codex、claude 或 trae。", {"source": source})
    if target not in TOOLS:
        raise SwitchError("bad_target", "目标必须是 codex、claude 或 trae。", {"target": target})
    if source == target:
        raise SwitchError(
            "same_tool",
            "来源与目标相同，无需跨工具切换；请选择另一个目标 AI。",
            {"source": source, "target": target},
        )
    project_id = str(project_id or "").strip()
    if not project_id:
        raise SwitchError("project_required", "请选择要迁移的项目。", {})
    projects = {item["id"]: item for item in ud.list_projects(db_path, with_counts=True)}
    project = projects.get(project_id)
    if project is None:
        raise SwitchError("project_not_found", "找不到所选项目。", {"project_id": project_id})
    if not isinstance(session_ids, list) or not session_ids:
        raise SwitchError("session_required", "请至少选择一个来源会话。", {})
    normalized = []
    for value in session_ids:
        if not isinstance(value, str) or not value.strip():
            raise SwitchError("bad_session", "会话 ID 不合法。", {"value": repr(value)})
        sid = value.strip()
        if sid not in normalized:
            normalized.append(sid)
    all_sessions = ud.list_sessions(db_path, project_id=project_id, limit=5000)
    by_id = {item["id"]: item for item in all_sessions}
    by_source_id = {}
    for item in all_sessions:
        by_source_id.setdefault(item.get("source_session_id"), item)
    selected = []
    for sid in normalized:
        session = by_id.get(sid) or by_source_id.get(sid)
        if session is None:
            raise SwitchError("session_not_found", "找不到所选会话。", {"session_id": sid})
        if session.get("project_id") != project_id:
            raise SwitchError(
                "session_project_mismatch",
                "所选会话不属于该项目。",
                {"session_id": session["id"], "project_id": project_id},
            )
        if session.get("source") != source:
            raise SwitchError(
                "source_mismatch",
                "所选会话不属于所选来源。",
                {
                    "session_id": session["id"],
                    "session_source": session.get("source"),
                    "source": source,
                },
            )
        selected.append(session)
    if not selected:
        raise SwitchError("session_required", "请至少选择一个来源会话。", {})
    selected.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
    return project, source, target, selected


def _memory_snapshot(db_path: Path, project_id: str, source_sessions: list[dict]) -> dict:
    view = dm.get_memory_view(db_path, project_id=project_id)
    # 与 dev_memory.build_context_bundle 一致：切换携带项目级开发记忆投影，
    # 避免只选一个会话时丢失其他会话中已确认的需求/决策。
    scoped_requirements = view.get("requirements") or []
    scoped_decisions = view.get("decisions") or []
    scoped_tasks = view.get("tasks") or []
    conflicts = view.get("conflicts") or []
    req_by_status: dict[str, int] = {}
    for item in scoped_requirements:
        key = item.get("status") or "unknown"
        req_by_status[key] = req_by_status.get(key, 0) + 1
    dec_by_status: dict[str, int] = {}
    for item in scoped_decisions:
        key = item.get("status") or "unknown"
        dec_by_status[key] = dec_by_status.get(key, 0) + 1
    evidence_count = sum(
        len(item.get("evidence") or [])
        for item in scoped_requirements + scoped_decisions + scoped_tasks
    )
    return {
        "requirements": scoped_requirements,
        "decisions": scoped_decisions,
        "tasks": scoped_tasks,
        "conflicts": conflicts,
        "counts": {
            "requirements": len(scoped_requirements),
            "requirements_by_status": req_by_status,
            "decisions": len(scoped_decisions),
            "decisions_by_status": dec_by_status,
            "tasks": len(scoped_tasks),
            "conflicts": len(conflicts),
            "evidence": evidence_count,
        },
    }


def _context_preview(bundle: dict) -> dict:
    return {
        "mode": bundle.get("mode"),
        "mode_label": bundle.get("mode_label"),
        "mode_description": bundle.get("mode_description"),
        "stats": bundle.get("stats"),
        "estimation": bundle.get("estimation"),
        "max_tokens": bundle.get("max_tokens"),
        "within_budget": bundle.get("within_budget"),
        "truncated": bundle.get("truncated"),
        "dropped_messages": bundle.get("dropped_messages"),
        "dropped_items": bundle.get("dropped_items"),
        "limitations": bundle.get("limitations") or [],
        "preview": (bundle.get("text") or "")[:800],
        "text_chars": len(bundle.get("text") or ""),
        "text_sha256": _sha256_text(bundle.get("text") or ""),
    }


def _validate_context_mode(mode: str | None) -> str:
    value = str(mode or "standard").strip()
    if value not in CONTEXT_MODES:
        raise SwitchError(
            "bad_context_mode",
            "上下文模式必须是 compact、standard 或 archive。",
            {"context_mode": value},
        )
    return value


def _validate_max_tokens(value) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise SwitchError("bad_request", "max_tokens 必须是正整数。", {"value": repr(value)})
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise SwitchError(
            "bad_request", "max_tokens 必须是正整数。", {"value": repr(value)}
        ) from exc
    if number <= 0:
        raise SwitchError("bad_request", "max_tokens 必须是正整数。", {"value": number})
    return number


def _target_plan(target: str, *, repo_info: dict, execute_native: bool) -> dict:
    plan = TARGET_PLANS[target]
    warnings = []
    if plan["requires_git_repo"] and not repo_info.get("is_git"):
        if repo_info.get("has_project_code"):
            warnings.append("repo_not_git_full_snapshot_used")
        else:
            warnings.append("repo_not_ready_for_workspace_target")
    if plan["requires_git_repo"] and (repo_info.get("dirty_count") or 0) > 0:
        warnings.append("repo_has_uncommitted_changes_captured_as_snapshot")
    if target == "codex" and not execute_native:
        warnings.append("codex_native_disabled_by_request")
    if target == "codex":
        capability = _tool_capability("codex")["primary_capability"]
        if execute_native and not capability.get("found"):
            warnings.append("codex_cli_unavailable_will_degrade")
    return {
        "primary_target": plan["primary_target"],
        "primary_automation_level": plan["primary_automation_level"],
        "primary_automation_label": plan["primary_automation_label"],
        "fallback_target": plan["fallback_target"],
        "fallback_automation_level": plan["fallback_automation_level"],
        "fallback_automation_label": plan["fallback_automation_label"],
        "requires_git_repo": plan["requires_git_repo"],
        "git_ready": bool(repo_info.get("is_git")),
        "project_code_ready": bool(repo_info.get("has_project_code")),
        "execute_native_requested": bool(execute_native) if target == "codex" else None,
        "warnings": warnings,
        "notes": list(plan["notes"]),
    }


def _switch_target_for_plan(target: str) -> str:
    return {
        "codex": "codex_thread",
        "claude": "claude_workspace",
        "trae": "trae_workspace",
    }.get(target, "generic")


def _plan_context_options(context_options: dict | None, fallback_mode: str = "basic", fallback_budget=None) -> dict:
    options = dict(context_options or {})
    if "mode" not in options:
        options["mode"] = fallback_mode
    if "budget_tokens" not in options and "max_tokens" not in options and fallback_budget is not None:
        options["budget_tokens"] = fallback_budget
    return options


def preview_switch(
    db_path,
    *,
    project_id: str | None,
    source: str | None,
    target: str | None,
    session_ids,
    context_mode: str | None = "standard",
    max_tokens=None,
    repo: str | Path | None = None,
    execute_native: bool = True,
    context_options: dict | None = None,
    planned_switch_id: str | None = None,
    runtime: str | Path | None = None,
) -> dict:
    db_path = Path(db_path)
    project, source, target, sessions = _normalize_scope(
        db_path,
        project_id=project_id,
        source=source,
        target=target,
        session_ids=session_ids,
    )
    mode = _validate_context_mode(context_mode)
    budget = _validate_max_tokens(max_tokens)
    if not isinstance(execute_native, bool):
        raise SwitchError(
            "bad_request", "execute_native 必须是布尔值。", {"value": repr(execute_native)}
        )
    repo_raw = repo or project.get("root_path")
    repo_info = _git_probe(repo_raw)
    project_sessions = sessions
    messages = []
    for session in project_sessions:
        detail = ud.get_messages(db_path, session["id"], include_tool_calls=False)
        messages.extend(detail.get("messages") or [])
    bundle = dm.build_context_bundle(
        db_path,
        mode=mode,
        project_id=project["id"],
        session_ids=[s["id"] for s in project_sessions],
        max_tokens=budget,
    )
    memory = _memory_snapshot(db_path, project["id"], project_sessions)
    plan = _target_plan(target, repo_info=repo_info, execute_native=execute_native)
    warnings = list(plan["warnings"])
    if repo_info.get("error") and repo_info.get("error") not in ("not_git_repo", "project_code_missing"):
        warnings.append("repo_probe_" + str(repo_info.get("error")))

    import tempfile

    planned_id = str(planned_switch_id or "").strip()
    if not re.fullmatch(r"sw_[a-z0-9]{10}", planned_id):
        planned_id = "sw_" + uuid.uuid4().hex[:10]
    runtime_root = (
        Path(str(runtime)).expanduser()
        if runtime
        else pp.dj.default_runtime() / "switches"
    )
    base_dir = runtime_root / "switches" if runtime_root.name != "switches" and not str(runtime_root).endswith("switches") else runtime_root
    switch_dir = base_dir / planned_id
    repo_path = Path(str(repo_raw)).expanduser() if repo_raw else None
    effective_target = _switch_target_for_plan(target)
    if target == "codex" and not execute_native:
        effective_target = "generic"
    elif target in ("claude", "trae") and (repo_path is None or not repo_info.get("has_project_code")):
        effective_target = "generic"
    target_context_options = _plan_context_options(context_options)
    context_plan = None
    context_plan_error = None
    try:
        with tempfile.TemporaryDirectory(prefix="at-switch-preview-") as temp_dir:
            temp_passport = Path(temp_dir) / "passport"
            _build_unified_passport(
                db_path,
                temp_passport,
                project=project,
                source=source,
                sessions=project_sessions,
                memory=memory,
                context_bundle=bundle,
                captured_at=_now(),
                repo_path=repo_path if repo_info.get("is_git") else None,
            )
            if effective_target == "generic":
                predicted_ws: Path | None = switch_dir / "context"
                ws_mode = "plain"
                history_label = "history/index.json"
            else:
                predicted = attach_dispatch.predict_workspace(
                    temp_passport,
                    effective_target,
                    repo=repo_path if repo_info.get("has_project_code") else None,
                    out=(switch_dir / "codex-thread") if effective_target == "codex_thread" else None,
                    workspace_root=(switch_dir / "workspace")
                    if effective_target in ("claude_workspace", "trae_workspace")
                    else None,
                )
                predicted_ws = predicted.get("workspace")
                ws_mode = predicted.get("workspace_mode") or "isolated"
                history_label = attach_dispatch._history_label_for(
                    effective_target, ws_mode, predicted, predicted.get("materials")
                )
            context_plan = cf.build_context_plan(
                temp_passport,
                effective_target,
                target_context_options,
                workspace=predicted_ws if effective_target != "generic" else (switch_dir / "context"),
                workspace_mode=ws_mode,
                history_label=history_label,
                repo=repo_path if effective_target != "generic" else None,
                plan_sha256_expected=target_context_options.get("plan_sha256"),
            )
    except cf.ContextPlanError as exc:
        context_plan_error = {"code": exc.code, "message": exc.message, "details": exc.details}
        raise SwitchError(exc.code, exc.message, exc.details) from exc
    context_public = cf.public_context_plan(context_plan) if context_plan else None
    if context_public is not None:
        context_public["planned_switch_id"] = planned_id
    return {
        "schema_version": SWITCH_SCHEMA_VERSION,
        "source": source,
        "source_label": TOOL_LABELS[source],
        "target": target,
        "target_label": TOOL_LABELS[target],
        "direction": f"{source}_to_{target}",
        "direction_label": f"{TOOL_LABELS[source]} → {TOOL_LABELS[target]}",
        "project": {
            "id": project["id"],
            "name": project["name"],
            "root_path": project.get("root_path"),
        },
        "repo": repo_info,
        "sessions": [_session_summary(s) for s in project_sessions],
        "totals": {
            "sessions": len(project_sessions),
            "messages": len(messages),
            "sessions_by_source": {source: len(project_sessions)},
        },
        "memory": {
            "counts": memory["counts"],
            "requirements_preview": [
                {
                    "id": item["id"],
                    "content": item.get("content"),
                    "status": item.get("status"),
                    "kind": item.get("kind"),
                }
                for item in memory["requirements"][:12]
            ],
            "decisions_preview": [
                {
                    "id": item["id"],
                    "statement": item.get("statement"),
                    "status": item.get("status"),
                }
                for item in memory["decisions"][:8]
            ],
        },
        "context": _context_preview(bundle),
        "context_plan": context_public,
        "planned_switch_id": planned_id,
        "context_plan_sha256": context_plan["plan_sha256"] if context_plan else None,
        "plan": plan,
        "warnings": list(dict.fromkeys(warnings)),
        "limitations": [
            "预览只读取统一数据库与目标仓库状态，不修改目标仓库、不创建线程、不写入 TRAE/Claude 配置。",
            "Token 数量为本地字符估算 local_char_estimate_v1，不是模型精确 tokenizer。",
            "预览中的上下文计划按预计工作目录计算指纹；执行时若使用同一 planned_switch_id 且输入不变则复用该选择。",
        ],
    }


def _valid_datetime(value, fallback: str) -> str:
    if isinstance(value, str) and _DATETIME_RE.match(value.strip()):
        return value.strip()
    return fallback


def _build_memory_documents(memory: dict, project: dict, captured_at: str) -> dict:
    requirements = memory["requirements"]
    decisions = memory["decisions"]
    tasks = memory["tasks"]
    rules = []
    for index, item in enumerate(decisions, 1):
        status = "active" if item.get("status") == "active" else "unresolved"
        rules.append(
            {
                "rule_id": f"D-{index:04d}",
                "topic": item.get("topic_key") or "decision",
                "statement": item.get("statement") or item.get("title") or "",
                "status": status,
                "rationale": item.get("rationale") or "",
                "evidence_refs": [
                    {"evidence_id": f"D-E{index:02d}"}
                ],
            }
        )
    for index, item in enumerate(requirements, 1):
        status = "active" if item.get("status") == "active" else "unresolved"
        rules.append(
            {
                "rule_id": f"R-{index:04d}",
                "topic": item.get("topic_key") or item.get("kind") or "requirement",
                "statement": item.get("content") or "",
                "status": status,
                "rationale": item.get("rationale") or "",
                "evidence_refs": [
                    {"evidence_id": f"R-E{index:02d}"}
                ],
            }
        )
    remaining = [
        item.get("content")
        for item in requirements
        if item.get("status") in ("active", "unresolved", "conflicted", "draft")
        and item.get("content")
    ]
    if not remaining:
        remaining = [item.get("title") for item in tasks[:10] if item.get("title")]
    open_questions = [
        item.get("content")
        for item in requirements
        if item.get("status") == "unresolved" and item.get("content")
    ]
    task_doc = {
        "schema_version": "agentpassport.memory_task.v0",
        "status": "available" if (requirements or decisions or tasks) else "unavailable",
        "source": "unified_dev_memory",
        "captured_at": captured_at,
        "task": {
            "title": f"接手项目：{project.get('name')}",
            "status": "in_progress",
            "completed": [],
            "remaining": remaining[:20],
            "next_steps": remaining[:5],
            "open_questions": open_questions[:20],
            "allowed_paths": [],
            "do_not_change": [],
            "frozen_tests": [],
            "verification": {"commands": []},
        },
        "counts": {
            "completed": 0,
            "remaining": len(remaining[:20]),
            "next_steps": len(remaining[:5]),
            "allowed_paths": 0,
            "frozen_tests": 0,
            "open_questions": len(open_questions[:20]),
        },
        "render_ref": "project/switch.md",
        "unavailable": [],
        "limitations": ["任务投影来自统一开发记忆，未经目标工具会话确认。"],
    }
    decision_doc = {
        "schema_version": "agentpassport.memory_decisions.v0",
        "status": "available" if rules else "unavailable",
        "source": "unified_dev_memory",
        "captured_at": captured_at,
        "rules": rules,
        "rule_count": len(rules),
        "counts": {
            status: sum(1 for r in rules if r["status"] == status)
            for status in ("active", "superseded", "abandoned", "unresolved")
        },
        "policy_ref": None,
        "unavailable": [],
        "limitations": ["只投影统一开发记忆；不编译强约束 guard。"],
    }
    evidence_items = []
    for source_list, prefix in ((requirements, "R"), (decisions, "D"), (tasks, "T")):
        for index, item in enumerate(source_list, 1):
            for ev in item.get("evidence") or []:
                evidence_items.append(
                    {
                        "evidence_id": f"{prefix}-E{index:02d}-{len(evidence_items) + 1}",
                        "source_id": ev.get("source") or "unified",
                        "session_id": ev.get("session_id"),
                        "message_id": ev.get("message_id"),
                        "quote": ev.get("quote") or "",
                        "source": {
                            "tool": TOOL_LABELS.get(ev.get("source"), ev.get("source") or "unknown"),
                            "version": "unified-db",
                        },
                    }
                )
    evidence_doc = {
        "schema_version": "agentpassport.memory_evidence.v0",
        "status": "available" if evidence_items else "unavailable",
        "source": "unified_dev_memory",
        "captured_at": captured_at,
        "evidence": evidence_items[:500],
        "counts": {
            "evidence_ids": len(evidence_items[:500]),
            "rule_refs": sum(len(r.get("evidence_refs") or []) for r in rules),
        },
        "render_ref": "project/switch.md",
        "limitations": ["证据引用来自统一数据库，未复制原文全文。"],
        "unavailable": [],
    }
    return {
        "task": task_doc,
        "decisions": decision_doc,
        "evidence": evidence_doc,
        "has_memory": bool(requirements or decisions or tasks or evidence_items),
    }


def _build_unified_passport(
    db_path: Path,
    out_dir: Path,
    *,
    project: dict,
    source: str,
    sessions: list[dict],
    memory: dict,
    context_bundle: dict,
    captured_at: str,
    repo_path: Path | None = None,
    text_transform=None,
) -> dict:
    messages_by_session = {}
    skipped_empty = 0
    total_source_messages = 0
    for session in sessions:
        detail = ud.get_messages(db_path, session["id"], include_tool_calls=False)
        messages_by_session[session["id"]] = detail.get("messages") or []
        total_source_messages += len(messages_by_session[session["id"]])
    turns = []
    ordinal = 0
    unverified_any = False
    for session in sessions:
        session_dt = _valid_datetime(
            session.get("created_at") or session.get("updated_at"), captured_at
        )
        session_capture = session.get("capture_status") or "captured"
        if session_capture not in ("captured", "complete", "full"):
            unverified_any = True
        for message in messages_by_session.get(session["id"], []):
            content = str(message.get("content") or "").strip()
            if text_transform is not None and content:
                content = str(text_transform(content) or "").strip()
            if not content:
                skipped_empty += 1
                continue
            ordinal += 1
            role = str(message.get("role") or "").strip()
            if role not in ("user", "assistant", "tool", "system"):
                role = "unknown"
            msg_capture = message.get("capture_status") or session_capture
            if msg_capture not in ("captured", "complete", "full"):
                unverified_any = True
            created = _valid_datetime(
                message.get("timestamp")
                or message.get("created_at")
                or session.get("created_at"),
                session_dt,
            )
            turns.append(
                {
                    "turn_id": f"T-{ordinal:04d}",
                    "ordinal": ordinal,
                    "source_id": source,
                    "session_id": str(message.get("session_id") or session["id"]),
                    "role": role,
                    "created_at": created,
                    "content": content,
                    "tool_calls": [],
                    "native_ref": {
                        "kind": "native_id",
                        "value": str(message.get("id") or f"{session['id']}-{message.get('seq')}"),
                    },
                    "source": "native",
                    "attribution": "verified",
                    "fidelity": "full" if msg_capture in ("captured", "complete", "full") else "partial",
                }
            )
    if unverified_any:
        for turn in turns:
            turn["attribution"] = "unverified"
    if not turns:
        raise SwitchError(
            "no_messages",
            "所选会话没有可迁移的消息内容。",
            {"session_ids": [s["id"] for s in sessions]},
        )
    for turn in turns:
        pc.validate_document(turn, "turn")

    captured = captured_at or _now()
    pc.ensure_layout(out_dir)
    pc.write_jsonl_atomic(out_dir / pc.TURNS_PATH, turns)
    digest_seed = (
        f"{project['id']}|{source}|" + ",".join(sorted(s["id"] for s in sessions))
    )
    digest = _sha256_text(digest_seed)[:12]
    label = TOOL_LABELS[source]
    agent = {
        "agent_id": f"agent-{source}-switch-{digest}",
        "display_name": f"{label}（统一数据交接）",
        "display_name_source": "generated",
        "role": "unknown",
        "goals": [f"接手项目：{project.get('name')}"],
        "source_host": {
            "tool": label,
            "product": TOOL_PRODUCTS[source],
            "version": "unified-db",
        },
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }
    pc.validate_document(agent, "agent")
    pc.write_json_atomic(out_dir / "agent.json", agent)

    conversation_fidelity = (
        "partial"
        if (skipped_empty or unverified_any or any(t["fidelity"] != "full" for t in turns))
        else "full"
    )
    history_index = {
        "schema_version": "agentpassport.history_index.v0",
        "generated_at": captured,
        "mode": "unified_switch",
        "conversation": conversation_fidelity,
        "source_id": source,
        "session_id": sessions[0]["id"],
        "project_id": project["id"],
        "project_name": project.get("name"),
        "session_ids": [s["id"] for s in sessions],
        "source_session_ids": [s.get("source_session_id") for s in sessions],
        "source_sha256": _sha256_text(
            "".join(t["content"] for t in turns)
        ),
        "turn_count": len(turns),
        "source_message_count": total_source_messages,
        "skipped_empty_messages": skipped_empty,
        "stats": {
            "turn_count": len(turns),
            "role_counts": {
                role: sum(1 for t in turns if t["role"] == role)
                for role in sorted({t["role"] for t in turns})
            },
        },
        "limitations": [
            "内容来自 AgentTransfer 统一数据库已索引消息；工具调用轨迹未写入 Passport turn。",
            "TRAE 来源仅包含 Hooks 采集到的事件消息；未采集的工具/审批保持缺失。",
        ],
    }
    pc.write_json_atomic(out_dir / "memory" / "history_index.json", history_index)
    runtime = pp.write_runtime(out_dir, source_kind=source, environ={})
    git_capture = None
    if repo_path is not None and Path(repo_path).is_dir():
        try:
            git_capture = pp.capture_current_repo_git(
                out_dir, Path(repo_path), session_git_sha=None
            )
        except Exception as exc:  # noqa: BLE001 - snapshot failure must be reported
            git_capture = {
                "status": "missing",
                "origin": "unavailable",
                "error": type(exc).__name__,
                "message": str(exc),
            }
    memory_policy = pp.write_memory_policy(
        out_dir,
        source_kind=source,
        decisions_missing_reason="unified_switch_memory_overlay",
        decisions_missing_detail="决策投影来自统一数据库开发记忆，见 memory/decisions.json。",
    )
    memory_docs = _build_memory_documents(memory, project, captured)
    pc.write_json_atomic(out_dir / "memory" / "task.json", memory_docs["task"])
    pc.write_json_atomic(out_dir / "memory" / "decisions.json", memory_docs["decisions"])
    pc.write_json_atomic(out_dir / "memory" / "evidence.json", memory_docs["evidence"])

    summary_lines = [
        "# 统一数据跨工具交接",
        "",
        f"- 来源：{label}",
        f"- 项目：{project.get('name')}（`{project['id']}`）",
        f"- 会话数：{len(sessions)}；迁移消息：{len(turns)}；跳过空消息：{skipped_empty}",
        f"- 上下文模式：{context_bundle.get('mode_label')}",
        "- 说明：只迁出统一数据库已索引的消息与开发记忆；不伪造工具轨迹、审批或模型身份。",
        "",
    ]
    pc.write_text_atomic(out_dir / "project" / "switch.md", "\n".join(summary_lines))
    policy_status = (memory_policy.get("policy") or {}).get("status") or "unavailable"
    memory_status = "partial" if memory_docs["has_memory"] else "missing"
    runtime_env_status = (runtime.get("env") or {}).get("status") or "missing"
    if runtime_env_status not in ("names_only", "missing"):
        runtime_env_status = "missing"
    git_origin = (git_capture or {}).get("origin")
    if git_origin == "current_repo_snapshot":
        runtime_git_flat = "full" if git_capture.get("status") == "available" else "partial"
        runtime_git_layer = {
            "status": "current_repo_snapshot",
            "source": "target_repo_current_snapshot",
            "origin": "current_repo_snapshot",
            "historical_match": bool(git_capture.get("historical_match")),
        }
    else:
        runtime_git_flat = "missing"
        runtime_git_layer = {
            "status": "missing",
            "source": "target_git_snapshot_unavailable",
        }
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "unified_switch_generated_identity",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": conversation_fidelity,
            "source": "unified_session_store",
        },
        "tool_trace": {"status": "missing", "source": "unified_switch_not_mapped"},
        "tool_results": {"status": "missing", "source": "unified_switch_not_mapped"},
        "approvals": {"status": "missing", "source": "no_item_level_decision"},
        "runtime_git": runtime_git_layer,
        "runtime_env": {
            "status": runtime_env_status,
            "source": "detach_process_environment"
            if runtime_env_status != "missing"
            else "none",
        },
        "memory": {
            "status": memory_status,
            "source": "unified_dev_memory" if memory_status != "missing" else "none",
        },
        "policy": {
            "status": policy_status if policy_status in ("unavailable", "partial") else "unavailable",
            "source": "unified_dev_memory_projection",
            "guard_compiled": False,
        },
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "unified_unknown"},
    }
    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": f"ap-{source}-switch-{digest}",
        "created_at": captured,
        "source": {
            "kind": source,
            "tool": label,
            "product": TOOL_PRODUCTS[source],
            "version": "unified-db",
        },
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": conversation_fidelity,
            "tool_calls": "missing",
            "runtime_git": runtime_git_flat,
            "runtime_env": runtime_env_status,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
    }
    relatives = [
        "agent.json",
        pc.TURNS_PATH,
        "memory/history_index.json",
        "memory/task.json",
        "memory/decisions.json",
        "memory/evidence.json",
        "project/switch.md",
    ]
    relatives += list(runtime.get("files") or [])
    relatives += list((git_capture or {}).get("files") or [])
    relatives += list(memory_policy.get("files") or [])
    relatives = sorted(dict.fromkeys(relatives))
    existing = [relative for relative in relatives if (out_dir / relative).is_file()]
    manifest["checksums"] = {
        relative: pc.tagged_sha256(out_dir / relative) for relative in existing
    }
    pc.validate_document(manifest, "manifest")
    pc.write_json_atomic(out_dir / "manifest.json", manifest)
    summary = pc.validate_passport(out_dir)
    inspect_report = pp.inspect_passport(out_dir)
    return {
        "manifest": manifest,
        "agent": agent,
        "summary": summary,
        "inspect": inspect_report,
        "turn_count": len(turns),
        "source_message_count": total_source_messages,
        "skipped_empty_messages": skipped_empty,
        "conversation_fidelity": conversation_fidelity,
        "memory_docs": {
            "status": memory_status,
            "counts": memory_docs["decisions"].get("counts"),
            "evidence": memory_docs["evidence"].get("counts"),
        },
        "git_capture": {
            "status": (git_capture or {}).get("status") or "missing",
            "origin": (git_capture or {}).get("origin") or "unavailable",
            "current_head": (git_capture or {}).get("current_head"),
            "layers": (git_capture or {}).get("layers"),
            "error": (git_capture or {}).get("error"),
            "message": (git_capture or {}).get("message"),
        },
    }


def _switch_handoff_text(
    *,
    switch_id: str,
    source: str,
    target: str,
    project: dict,
    sessions: list[dict],
    context_mode: str,
    context_bundle: dict,
    memory: dict,
    repo_path: str | None,
) -> str:
    lines = [
        "# AgentTransfer 一键切换交接材料",
        "",
        f"- switch_id：`{switch_id}`",
        f"- 来源 → 目标：{TOOL_LABELS[source]} → {TOOL_LABELS[target]}",
        f"- 项目：{project.get('name')}（`{project.get('id')}`）",
        f"- 项目仓库：`{repo_path or project.get('root_path') or '未提供'}`",
        f"- 生成时间：{_now()}",
        f"- 上下文模式：{context_bundle.get('mode_label') or context_mode}",
        f"- 选中会话：{len(sessions)} 个（" + ", ".join(s["id"] for s in sessions) + "）",
        f"- 开发记忆：需求/约束/未决 {memory['counts']['requirements']} 条，"
        f"决策 {memory['counts']['decisions']} 条，任务草稿 {memory['counts']['tasks']} 条，"
        f"冲突 {memory['counts']['conflicts']} 条",
        f"- Token 估算：{context_bundle.get('stats', {}).get('estimated_tokens')} "
        f"（{dm.TOKEN_ESTIMATE_METHOD}，非精确 tokenizer）",
        "",
        "> 边界：本材料只包含统一数据库中已索引的会话消息与开发记忆；未包含工具调用轨迹、审批、"
        "系统提示词、模型身份或未提交的 Git 改动。请结合目标仓库现有代码继续任务。",
        "",
        "---",
        "",
        context_bundle.get("text") or "",
        "",
    ]
    return "\n".join(lines)


def _write_handoff_files(
    *,
    target: str,
    switch_id: str,
    handoff_text: str,
    switch_dir: Path,
    workspace: Path | None,
    materials_dir: Path | None,
    output_dir: Path | None,
) -> list[dict]:
    files: list[dict] = []

    def record(path: Path, role: str) -> None:
        if not path.is_file():
            return
        data = path.read_text(encoding="utf-8")
        files.append(
            {
                "path": str(path.resolve()),
                "role": role,
                "chars": len(data),
                "sha256": _sha256_file(path),
            }
        )

    audit_path = switch_dir / "context" / "SWITCH_HANDOFF.md"
    pc.write_text_atomic(audit_path, handoff_text)
    record(audit_path, "switch_audit_handoff")

    target_roots = []
    if workspace and workspace.is_dir():
        target_roots.append(workspace)
    if output_dir and output_dir.is_dir():
        target_roots.append(output_dir)
    if materials_dir and materials_dir.is_dir():
        target_roots.append(materials_dir)
    for root in target_roots:
        handoff_path = root / "AGENTTRANSFER_HANDOFF.md"
        pc.write_text_atomic(handoff_path, handoff_text)
        record(handoff_path, "target_handoff")
        if root == workspace:
            if target == "claude":
                claude_md = root / "CLAUDE.md"
                block = (
                    "\n<!-- agenttransfer-switch-handoff -->\n"
                    "## AgentTransfer 交接上下文\n\n"
                    "接手本项目前请先阅读 `@AGENTTRANSFER_HANDOFF.md`。\n"
                )
                existing = ""
                if claude_md.is_file():
                    try:
                        existing = claude_md.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        existing = ""
                if "<!-- agenttransfer-switch-handoff -->" not in existing:
                    pc.write_text_atomic(claude_md, existing.rstrip("\n") + "\n" + block)
                record(claude_md, "claude_entry")
            elif target == "trae":
                rules_path = root / ".trae" / "rules" / "agenttransfer_handoff.md"
                summary = handoff_text
                if len(summary) > 16000:
                    summary = summary[:16000].rstrip() + "\n\n…（已截断，完整内容见 AGENTTRANSFER_HANDOFF.md）\n"
                rules_text = (
                    "# AgentTransfer 交接规则\n\n"
                    "- 本项目由 AgentTransfer 从其他 AI 工具接手；请先阅读根目录 `AGENTTRANSFER_HANDOFF.md`。\n"
                    "- 开发记忆与证据只作为上下文；未决问题与草稿不得自行升级为强制规则。\n\n"
                    + summary
                )
                pc.write_text_atomic(rules_path, rules_text)
                record(rules_path, "trae_rules")
        if root == output_dir and target == "codex":
            agents_md = root / "AGENTS.md"
            pc.write_text_atomic(
                agents_md,
                "# AgentTransfer 交接指示\n\n"
                "请先阅读同目录下的 `AGENTTRANSFER_HANDOFF.md`，"
                "其中包含所选会话与开发记忆的交接上下文。\n"
                "边界：该目录是材料降级产物，不代表已创建 Codex 原生线程。\n",
            )
            record(agents_md, "codex_materials_entry")
    if target == "codex" and workspace is None and output_dir is None:
        # Native codex_thread path: the Passport itself carries the turns.
        pass
    return files


def _attach_summary(target: str, attach: dict) -> dict:
    keys = [
        "report_version",
        "attach_id",
        "attached_at",
        "passport_id",
        "agent_id",
        "target",
        "native_session",
        "native_session_created",
        "session_injection",
        "workspace_only",
        "handoff_mode",
        "warnings",
        "missing",
        "passport",
        "repo",
        "workspace",
        "workspace_root",
        "materials_dir",
        "output",
        "agents_md",
        "report_path",
        "files",
        "materials",
        "env",
        "git_restore",
        "claude_integration",
        "host_integrations",
        "native_thread",
        "injection",
        "dry_run",
        "full_agent_transfer",
        "original_repo",
        "claude_desktop",
    ]
    return {key: attach[key] for key in keys if key in attach}


def run_switch(
    db_path,
    *,
    project_id: str | None,
    source: str | None,
    target: str | None,
    session_ids,
    repo: str | Path | None = None,
    runtime: str | Path | None = None,
    context_mode: str | None = "standard",
    max_tokens=None,
    execute_native: bool = True,
    target_mode: str = "auto",
    dry_run: bool = False,
    codex_bin: str | Path | None = None,
    codex_home: str | Path | None = None,
    claude_bin: str | None = None,
    codex_timeout: float = 120.0,
    accept_git_snapshot: bool = True,
    open_workspace: bool = False,
    arm_trae_hooks: bool = False,
    trae_hooks_db: str | Path | None = None,
    context_options: dict | None = None,
    planned_switch_id: str | None = None,
) -> dict:
    db_path = Path(db_path)
    project, source, target, sessions = _normalize_scope(
        db_path,
        project_id=project_id,
        source=source,
        target=target,
        session_ids=session_ids,
    )
    mode = _validate_context_mode(context_mode)
    budget = _validate_max_tokens(max_tokens)
    for name, value in (
        ("execute_native", execute_native),
        ("dry_run", dry_run),
        ("accept_git_snapshot", accept_git_snapshot),
        ("open_workspace", open_workspace),
        ("arm_trae_hooks", arm_trae_hooks),
    ):
        if not isinstance(value, bool):
            raise SwitchError(
                "bad_request", f"{name} 必须是布尔值。", {"name": name, "value": repr(value)}
            )
    target_mode = str(target_mode or "auto").strip()
    if target_mode not in ("auto", "primary", "fallback"):
        raise SwitchError(
            "bad_request",
            "target_mode 必须是 auto、primary 或 fallback。",
            {"target_mode": target_mode},
        )
    if (
        not isinstance(codex_timeout, (int, float))
        or isinstance(codex_timeout, bool)
        or codex_timeout <= 0
    ):
        raise SwitchError("bad_request", "codex_timeout 必须是正数。", {"value": repr(codex_timeout)})
    repo_value = repo or project.get("root_path")
    repo_info = _git_probe(repo_value)
    repo_path = Path(str(repo_value)).expanduser() if repo_value else None
    runtime_root = (
        Path(str(runtime)).expanduser()
        if runtime
        else pp.dj.default_runtime() / "switches"
    )
    base_dir = runtime_root / "switches" if runtime_root.name != "switches" and not str(runtime_root).endswith("switches") else runtime_root
    planned_id = str(planned_switch_id or "").strip()
    if re.fullmatch(r"sw_[a-z0-9]{10}", planned_id) and not (base_dir / planned_id).exists():
        switch_id = planned_id
    else:
        switch_id = "sw_" + uuid.uuid4().hex[:10]
    switch_dir = base_dir / switch_id
    out_dir = switch_dir / "passport"
    if switch_dir.exists():
        raise SwitchError("output_exists", "切换输出目录已存在。", {"switch_dir": str(switch_dir)})
    switch_dir.mkdir(parents=True, exist_ok=False)
    created_at = _now()

    bundle = dm.build_context_bundle(
        db_path,
        mode=mode,
        project_id=project["id"],
        session_ids=[s["id"] for s in sessions],
        max_tokens=budget,
    )
    memory = _memory_snapshot(db_path, project["id"], sessions)
    try:
        passport_info = _build_unified_passport(
            db_path,
            out_dir,
            project=project,
            source=source,
            sessions=sessions,
            memory=memory,
            context_bundle=bundle,
            captured_at=created_at,
            repo_path=repo_path if repo_info.get("is_git") else None,
        )
    except SwitchError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SwitchError(
            "passport_build_failed",
            "无法从统一数据生成 Agent Passport。",
            {"error": type(exc).__name__, "message": str(exc)},
        ) from exc
    pc.record_passport_location(out_dir, passport_info["manifest"].get("passport_id"))

    plan = _target_plan(target, repo_info=repo_info, execute_native=execute_native)
    primary_error = None
    fallback_error = None
    attach = None
    attach_target = None
    fallback_used = False
    fallback_requested = False
    automation_level = None
    automation_label = None
    status = "success"
    degraded = False
    fallback_reason = None
    warnings = list(plan["warnings"])

    def _build_switch_context_plan(effective_target: str, *, strip_expected: bool = False):
        opts = _plan_context_options(context_options)
        if strip_expected:
            opts.pop("plan_sha256", None)
        if effective_target == "generic":
            ws_path = switch_dir / "context"
            ws_mode = "plain"
            hist_label = "history/index.json"
        else:
            repo_for_plan = repo_path if (repo_info.get("has_project_code") and effective_target != "generic") else None
            predicted = attach_dispatch.predict_workspace(
                out_dir,
                effective_target,
                repo=repo_for_plan,
                out=(switch_dir / "codex-thread") if effective_target == "codex_thread" else None,
                workspace_root=(switch_dir / "workspace")
                if effective_target in ("claude_workspace", "trae_workspace")
                else None,
            )
            ws_path = predicted.get("workspace")
            ws_mode = predicted.get("workspace_mode") or "isolated"
            hist_label = attach_dispatch._history_label_for(
                effective_target, ws_mode, predicted, predicted.get("materials")
            )
        try:
            return (
                cf.build_context_plan(
                    out_dir,
                    effective_target,
                    opts,
                    workspace=ws_path,
                    workspace_mode=ws_mode,
                    history_label=hist_label,
                    repo=repo_path if effective_target != "generic" else None,
                    plan_sha256_expected=opts.get("plan_sha256"),
                ),
                opts,
            )
        except cf.ContextPlanError as exc:
            raise SwitchError(exc.code, exc.message, exc.details) from exc

    if target == "codex":
        should_try_primary = execute_native and target_mode != "fallback"
        if target_mode == "fallback" or not execute_native:
            fallback_requested = True
        if should_try_primary:
            primary_plan, primary_opts = _build_switch_context_plan("codex_thread")
            try:
                attach = attach_dispatch.dispatch_attach(
                    out_dir,
                    "codex_thread",
                    repo=repo_path,
                    out=switch_dir / "codex-thread",
                    codex_bin=codex_bin,
                    codex_home=codex_home,
                    dry_run=dry_run,
                    timeout=float(codex_timeout),
                    context_options=primary_opts,
                    context_plan=primary_plan,
                )
                attach_target = "codex_thread"
                automation_level = "experimental_codex_thread"
                automation_label = TARGET_PLANS["codex"]["primary_automation_label"]
            except Exception as exc:  # noqa: BLE001
                primary_error = _error_info(exc)
                should_try_primary = False
        if attach is None:
            if not fallback_requested and target_mode == "primary":
                raise SwitchError(
                    "target_failed",
                    "Codex 实验新线程失败，且目标模式不允许降级。",
                    {"primary_error": primary_error},
                )
            try:
                fallback_out = switch_dir / "context"
                fallback_plan, fallback_opts = _build_switch_context_plan("generic", strip_expected=True)
                attach = attach_dispatch.dispatch_attach(
                    out_dir,
                    "generic",
                    out=fallback_out,
                    context_options=fallback_opts,
                    context_plan=fallback_plan,
                )
                attach_target = "generic"
                fallback_used = True
                automation_level = "generic_materials"
                if fallback_requested and primary_error is None:
                    status = "success"
                    degraded = False
                    fallback_reason = "native_thread_disabled_by_request"
                    automation_label = "材料目录（按要求生成，需手动接手）"
                else:
                    status = "degraded"
                    degraded = True
                    fallback_reason = (primary_error or {}).get("code") or "primary_failed"
                    automation_label = TARGET_PLANS["codex"]["fallback_automation_label"]
            except Exception as exc:  # noqa: BLE001
                fallback_error = _error_info(exc)
    else:
        should_try_primary = target_mode != "fallback"
        if target_mode == "fallback":
            fallback_requested = True
        if should_try_primary:
            primary_target = "claude_workspace" if target == "claude" else "trae_workspace"
            primary_plan = None
            primary_opts = _plan_context_options(context_options)
            if repo_path is not None and repo_info.get("has_project_code"):
                primary_plan, primary_opts = _build_switch_context_plan(primary_target)
            try:
                attach = attach_dispatch.dispatch_attach(
                    out_dir,
                    primary_target,
                    repo=repo_path,
                    workspace_root=switch_dir / "workspace",
                    open_workspace=open_workspace,
                    accept_git_snapshot=accept_git_snapshot,
                    configure_trae_mcp=True,
                    claude_bin=claude_bin,
                    context_options=primary_opts,
                    context_plan=primary_plan,
                    register_claude_desktop=(target == "claude"),
                )
                attach_target = primary_target
                if target == "claude":
                    automation_level = "claude_workspace"
                    automation_label = TARGET_PLANS["claude"]["primary_automation_label"]
                else:
                    trae_mcp = (attach.get("host_integrations") or {}).get("trae_mcp") or {}
                    if trae_mcp.get("status") in ("configured", "unchanged"):
                        automation_level = "trae_workspace_mcp"
                        automation_label = TARGET_PLANS["trae"]["primary_automation_label"]
                    else:
                        automation_level = "trae_workspace"
                        automation_label = "TRAE 工作区（MCP 配置异常）"
                        status = "degraded"
                        degraded = True
                        fallback_reason = "trae_mcp_config_failed"
                        warnings.append("trae_mcp_config_failed")
            except Exception as exc:  # noqa: BLE001
                primary_error = _error_info(exc)
                if target_mode == "primary":
                    raise SwitchError(
                        "target_failed",
                        f"{TOOL_LABELS[target]} 目标接入失败，且目标模式不允许降级。",
                        {"primary_error": primary_error},
                    ) from exc
        if attach is None:
            try:
                fallback_out = switch_dir / "context"
                fallback_plan, fallback_opts = _build_switch_context_plan("generic", strip_expected=True)
                attach = attach_dispatch.dispatch_attach(
                    out_dir,
                    "generic",
                    out=fallback_out,
                    context_options=fallback_opts,
                    context_plan=fallback_plan,
                )
                attach_target = "generic"
                fallback_used = True
                automation_level = "generic_materials"
                if fallback_requested and primary_error is None:
                    status = "success"
                    degraded = False
                    fallback_reason = "target_fallback_requested"
                    automation_label = "材料目录（按要求生成，需手动接手）"
                else:
                    status = "degraded"
                    degraded = True
                    fallback_reason = (primary_error or {}).get("code") or "primary_failed"
                    automation_label = TARGET_PLANS[target]["fallback_automation_label"]
                warnings.append("fallback_to_generic_materials")
            except Exception as exc:  # noqa: BLE001
                fallback_error = _error_info(exc)

    if attach is None:
        error_doc = {
            "switch_id": switch_id,
            "source": source,
            "target": target,
            "primary_error": primary_error,
            "fallback_error": fallback_error,
        }
        try:
            pc.write_json_atomic(switch_dir / "switch-result.json", error_doc)
        except Exception:
            pass
        raise SwitchError(
            "switch_failed",
            "目标接入与降级材料均失败。",
            error_doc,
        )

    workspace = Path(attach["workspace"]) if attach.get("workspace") else None
    materials_dir = Path(attach["materials_dir"]) if attach.get("materials_dir") else None
    output_dir = Path(attach["output"]) if attach.get("output") else None
    handoff_text = _switch_handoff_text(
        switch_id=switch_id,
        source=source,
        target=target,
        project=project,
        sessions=sessions,
        context_mode=mode,
        context_bundle=bundle,
        memory=memory,
        repo_path=str(repo_path) if repo_path else None,
    )
    # Phase 29: entry files (AGENTTRANSFER_HANDOFF.md / CLAUDE.md / rules / AGENTS.md)
    # are owned by attach_dispatch and the unified context plan. Switch only writes
    # an audit copy; it must never overwrite the delivered handoff text afterwards.
    audit_path = switch_dir / "context" / "SWITCH_HANDOFF.md"
    pc.ensure_parent(audit_path)
    pc.write_text_atomic(audit_path, handoff_text)
    context_files = [
        {
            "path": str(audit_path),
            "chars": len(handoff_text),
            "sha256": pc.sha256_bytes(handoff_text.encode("utf-8")),
            "role": "switch_audit_handoff",
        }
    ]
    for entry in attach.get("entry_files") or []:
        try:
            entry_path = Path(str(entry.get("path") or ""))
            if entry_path.is_file():
                content_bytes = entry_path.read_bytes()
                text_len = len(content_bytes.decode("utf-8", errors="replace"))
                context_files.append(
                    {
                        "path": str(entry_path),
                        "chars": text_len,
                        "sha256": pc.sha256_bytes(content_bytes),
                        "role": entry.get("role") or "entry",
                    }
                )
        except OSError:
            continue
    handoff_file = next(
        (
            item["path"]
            for item in context_files
            if item.get("role") in ("handoff_entry", "target_handoff")
        ),
        str(audit_path),
    )

    hooks_injection = {
        "status": "not_requested",
        "supported_events": list(th.ONCE_CONTEXT_EVENTS),
        "protocol": "hookSpecificOutput.additionalContext",
        "trust_required": True,
        "content_mode": "short_pointer",
        "plan_id": (attach.get("context_plan") or {}).get("plan_id"),
        "states": {"configured": False, "armed": False, "triggered": False, "sent": False, "readable": False},
    }
    if target == "trae" and arm_trae_hooks:
        if workspace is None or not workspace.is_dir():
            hooks_injection = {
                "status": "failed",
                "reason": "workspace_missing",
                "supported_events": list(th.ONCE_CONTEXT_EVENTS),
            }
            warnings.append("trae_hooks_arm_failed")
        else:
            hooks_db = (
                Path(str(trae_hooks_db)).expanduser()
                if trae_hooks_db
                else Path(str(runtime)) / "trae-hooks.db"
                if runtime
                else switch_dir / "trae-hooks.db"
            )
            hook_config = None
            try:
                hook_config = th.install_project_hooks(workspace, hooks_db, events=th.ONCE_CONTEXT_EVENTS)
            except Exception as exc:  # noqa: BLE001
                warnings.append("trae_hooks_config_failed")
                hook_config = {"error": type(exc).__name__, "message": str(exc)}
            try:
                attach_plan_public = attach.get("context_plan") or {}
                hook_plan_id = attach_plan_public.get("plan_id") or ("cp_" + switch_id)
                hook_history = (attach_plan_public.get("retrieval") or {}).get("history_index") or "../materials/history/index.json"
                hook_context_text = cf._trae_hook_prompt(hook_plan_id, hook_history)
                armed = th.arm_once_context(
                    hooks_db,
                    workspace=workspace,
                    context_text=hook_context_text,
                    event="SessionStart",
                    switch_id=str(attach_plan_public.get("plan_id") or switch_id),
                )
                hooks_injection = {
                    "status": "armed",
                    "event_type": armed["event_type"],
                    "pending_id": armed["id"],
                    "context_chars": armed["context_chars"],
                    "context_sha256": armed["context_sha256"],
                    "workspace": armed["workspace"],
                    "hooks_db": str(hooks_db.resolve()),
                    "hook_config_path": hooks_db
                    and (Path(workspace) / ".trae" / "hooks.json").as_posix(),
                    "hook_config": hook_config,
                    "supported_events": list(th.ONCE_CONTEXT_EVENTS),
                    "protocol": "hookSpecificOutput.additionalContext",
                    "trust_required": True,
                    "content_mode": "short_pointer",
                    "plan_id": hook_plan_id,
                    "states": {"configured": True, "armed": True, "triggered": False, "sent": False, "readable": False},
                    "note": "需在 TRAE 中信任该工作区目录并启用项目 Hooks；首次 SessionStart 只注入短提示（计划 ID 与相对路径），随后自动清空。",
                }
            except Exception as exc:  # noqa: BLE001
                hooks_injection = {
                    "status": "failed",
                    "reason": type(exc).__name__,
                    "message": str(exc),
                    "supported_events": list(th.ONCE_CONTEXT_EVENTS),
                }
                warnings.append("trae_hooks_arm_failed")

    attach_warnings = [
        str(item)
        for item in (attach.get("warnings") or [])
        if str(item)
    ]
    for warning in attach_warnings:
        if warning not in warnings:
            warnings.append(warning)
    if workspace is None and output_dir is None and target == "codex":
        context_note = "Codex 新线程由 thread/inject_items 注入 Passport turns；本地审计材料已写入 switch_dir/context。"
    elif workspace is not None:
        context_note = "目标工作树已写入按统一计划筛选的 AGENTTRANSFER_HANDOFF.md 与短入口文件。"
    else:
        context_note = "已生成降级材料目录（AGENTTRANSFER_HANDOFF.md / AGENTS.md）。"

    if hooks_injection.get("status") == "failed" and status == "success":
        status = "degraded"
        degraded = True
        if fallback_reason is None:
            fallback_reason = "trae_hooks_arm_failed"

    result = {
        "schema_version": SWITCH_SCHEMA_VERSION,
        "switch_id": switch_id,
        "created_at": created_at,
        "completed_at": _now(),
        "status": status,
        "degraded": degraded,
        "fallback_used": fallback_used,
        "fallback_requested": fallback_requested,
        "fallback_reason": fallback_reason,
        "primary_error": primary_error,
        "fallback_error": fallback_error,
        "source": source,
        "source_label": TOOL_LABELS[source],
        "target": target,
        "target_label": TOOL_LABELS[target],
        "direction": f"{source}_to_{target}",
        "direction_label": f"{TOOL_LABELS[source]} → {TOOL_LABELS[target]}",
        "automation_level": automation_level,
        "automation_label": automation_label,
        "target_dispatch": attach_target,
        "project": {
            "id": project["id"],
            "name": project["name"],
            "root_path": project.get("root_path"),
        },
        "repo": repo_info,
        "sessions": [_session_summary(s) for s in sessions],
        "session_ids": [s["id"] for s in sessions],
        "context_mode": mode,
        "context_mode_label": CONTEXT_MODES[mode],
        "context": _context_preview(bundle),
        "memory": {"counts": memory["counts"]},
        "passport": {
            "path": str(out_dir.resolve()),
            "passport_id": passport_info["manifest"]["passport_id"],
            "turn_count": passport_info["turn_count"],
            "source_message_count": passport_info["source_message_count"],
            "skipped_empty_messages": passport_info["skipped_empty_messages"],
            "conversation_fidelity": passport_info["conversation_fidelity"],
            "checksum_verified": bool(passport_info["summary"].get("checksums_verified")),
            "fidelity": passport_info["manifest"]["fidelity"],
            "memory": passport_info["memory_docs"],
            "git_capture": passport_info["git_capture"],
        },
        "attach": _attach_summary(attach_target or "generic", attach),
        "artifacts": {
            "switch_dir": str(switch_dir.resolve()),
            "passport_dir": str(out_dir.resolve()),
            "workspace": str(workspace.resolve()) if workspace else None,
            "materials_dir": str(materials_dir.resolve()) if materials_dir else None,
            "output_dir": str(output_dir.resolve()) if output_dir else None,
            "report_path": attach.get("report_path"),
            "context_files": context_files,
            "handoff_file": handoff_file,
            "switch_result_path": str((switch_dir / "switch-result.json").resolve()),
        },
        "context_plan": attach.get("context_plan"),
        "budget": attach.get("budget"),
        "availability": attach.get("availability"),
        "claude_desktop": attach.get("claude_desktop"),
        "hooks_injection": hooks_injection,
        "context_note": context_note,
        "warnings": list(dict.fromkeys(warnings)),
        "limitations": [
            "统一数据库未索引的工具调用轨迹、审批、系统提示词与模型身份不会迁出。",
            "工作区目标使用目标仓库当前 HEAD 创建隔离工作树，原仓库未提交改动不进入交接基线。",
            "Token 数量为本地字符估算 local_char_estimate_v1，不是模型精确 tokenizer；预算与估算边界见 context_plan。",
            "Codex 新线程为实验能力：不恢复原会话、不重放工具，历史工具调用默认仅归档，启动正文按统一计划筛选与计量。",
            "TRAE 一次性 Hooks 仅注入短提示（计划 ID 与相对路径），需用户在 TRAE 中信任工作区并启用项目 Hooks；本工具不修改全局配置。",
            "入口已写入不等于宿主已实际加载或已产生首条回复；真实加载、首条新消息与连续续聊需在目标宿主中实测。",
        ],
    }
    pc.write_json_atomic(switch_dir / "switch-result.json", result)
    return result


def _error_info(exc: Exception) -> dict:
    if isinstance(exc, SwitchError):
        return {"code": exc.code, "message": exc.message, "detail": exc.detail}
    code = getattr(exc, "code", None) or type(exc).__name__
    details = getattr(exc, "details", None)
    return {
        "code": str(code),
        "message": str(exc)[:500],
        "details": details if isinstance(details, dict) else None,
    }
