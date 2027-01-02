"""Per-target Agent Passport attach dispatch shared by host and switch engine.

Phase 29: every target consumes one budgeted context plan. The same plan drives
preview, entry files, hooks and report; entry files never carry a second full
copy of the handoff body.
"""
from __future__ import annotations

import copy
import os
import shutil
import time
import uuid
from pathlib import Path

import claude_desktop
import context_filter as cf
import host_integrations
import passport as pp
import passport_common as pc
import trae_hooks as th

TARGETS = (
    "generic",
    "trae_workspace",
    "claude_workspace",
    "codex_thread",
    "antigravity_workspace",
    "cursor_workspace",
)
TARGET_AUTOMATION = {
    "generic": {
        "level": "materials_only",
        "label": "材料目录（需手动打开）",
        "requires_repo": False,
    },
    "trae_workspace": {
        "level": "trae_workspace_mcp",
        "label": "TRAE 工作区 + MCP 配置",
        "requires_repo": True,
    },
    "claude_workspace": {
        "level": "claude_workspace",
        "label": "Claude 工作区（隔离工作树）",
        "requires_repo": True,
    },
    "codex_thread": {
        "level": "experimental_codex_thread",
        "label": "实验性：新建 Codex 线程并注入历史",
        "requires_repo": True,
    },
    "antigravity_workspace": {
        "level": "antigravity_workspace_mcp",
        "label": "Antigravity 工作区 + MCP 配置（隔离工作树）",
        "requires_repo": True,
    },
    "cursor_workspace": {
        "level": "cursor_workspace_mcp",
        "label": "Cursor 工作区 + MCP 配置（隔离工作树）",
        "requires_repo": True,
    },
}

START_MARKER = "<!-- agenttransfer-switch-handoff:start -->"
END_MARKER = "<!-- agenttransfer-switch-handoff:end -->"
LEGACY_MARKERS = ("<!-- agenttransfer-handoff -->",)


def _require_repo(repo, target: str) -> Path:
    value = str(repo or "").strip()
    if not value:
        raise pp.AttachError(
            "project_required",
            f"{target} 只支持关联真实项目：请选择包含项目源码的目录（优先 Git 仓库）。纯对话请在 AgentTransfer 内部查看、搜索或归档。",
            {"target": target, "missing": "repo"},
        )
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise pp.AttachError(
            "not_directory",
            "目标项目目录不存在或不是目录。",
            {"target": target, "repo": str(path)},
        )
    root = pc.resolve_project_root(path)
    evidence = pc.project_code_evidence(root)
    if not evidence.get("has_project_code"):
        raise pp.AttachError(
            "project_code_required",
            "目标目录不包含项目源码（空目录或仅含交接材料），不能作为三端接手项目。",
            {
                "target": target,
                "repo": str(root),
                "sample_files": evidence.get("sample_files") or [],
            },
        )
    return root


def _materials_dir(attach: dict) -> Path:
    for key in ("materials_dir", "materials"):
        value = attach.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value)
    if attach.get("output"):
        return Path(str(attach["output"]))
    return Path(str(attach.get("workspace", ""))).parent / "materials"


def _handoff_id(passport: Path) -> str:
    import agenttransfer as at

    handoff_path = Path(passport) / "project" / "handoff.json"
    handoff_id = None
    if handoff_path.is_file():
        try:
            import json

            doc = json.loads(handoff_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                handoff_id = doc.get("handoff_id")
        except (OSError, ValueError):
            handoff_id = None
    if not handoff_id:
        try:
            manifest = pc.read_json(Path(passport) / "manifest.json")
        except (OSError, pc.PassportError):
            manifest = {}
        try:
            agent = pc.read_json(Path(passport) / "agent.json")
        except (OSError, pc.PassportError):
            agent = {}
        # Match passport._load_attach_bundle fallback when project/handoff.json is absent.
        handoff_id = "workspace-" + str(
            agent.get("agent_id") or manifest.get("passport_id") or "unknown"
        )
    return at.safe_handoff_dir(str(handoff_id))


def predict_workspace(
    passport: Path,
    target: str,
    *,
    repo: str | Path | None = None,
    out: str | Path | None = None,
    workspace_root: str | Path | None = None,
) -> dict:
    """Predict final workspace/materials paths before attach creates anything."""
    import agenttransfer as at

    passport = Path(passport).resolve()
    handoff_dir_name = _handoff_id(passport)
    repo_path = Path(str(repo)).expanduser().resolve() if repo else None
    out_path = Path(str(out)).expanduser().resolve() if out else None
    if target == "generic":
        base = out_path or Path(".")
        return {
            "workspace": None,
            "materials": base,
            "workspace_mode": "plain",
            "handoff_dir": base,
        }
    if target == "codex_thread":
        repo_path = _require_repo(repo, target)
        return {
            "workspace": repo_path,
            "materials": out_path,
            "workspace_mode": "direct",
            "handoff_dir": out_path,
        }
    repo_path = _require_repo(repo, target)
    root = (
        Path(str(workspace_root)).expanduser().resolve()
        if workspace_root
        else (repo_path.parent / "agentpassport-workspaces").resolve()
    )
    handoff_dir = root / handoff_dir_name
    evidence = pc.project_code_evidence(repo_path)
    return {
        "workspace": handoff_dir / "worktree",
        "materials": handoff_dir / "materials",
        "workspace_mode": "isolated" if evidence.get("is_git") else "file_snapshot",
        "handoff_dir": handoff_dir,
    }


def _history_label_for(target: str, workspace_mode: str, predicted: dict, materials: Path | None) -> str:
    if target == "generic":
        return "history/index.json"
    if target == "codex_thread" and workspace_mode == "direct":
        if materials is not None:
            return str((Path(materials) / "history" / "index.json").resolve())
        return "history/index.json"
    return "../materials/history/index.json"


def _claude_space_name(passport_path: Path) -> str:
    title = ""
    try:
        agent = pc.read_json(Path(passport_path) / "agent.json")
        title = str(agent.get("display_name") or "").strip()
    except (OSError, pc.PassportError):
        title = ""
    if not title:
        try:
            manifest = pc.read_json(Path(passport_path) / "manifest.json")
            title = str(manifest.get("passport_id") or "").strip()
        except (OSError, pc.PassportError):
            title = ""
    return "AgentTransfer · " + (title or "接手工作区")


def _register_claude_desktop(
    attach: dict,
    passport_path: Path,
    *,
    root: str | Path | None,
) -> dict:
    workspace = str(attach.get("workspace") or "")
    evidence = pc.project_code_evidence(workspace) if workspace else {"has_project_code": False}
    if not workspace or not evidence.get("has_project_code"):
        result = {
            "schema_version": claude_desktop.SCHEMA_VERSION,
            "status": "blocked_not_project",
            "code": "project_code_required",
            "message": "该目录不包含项目源码，禁止登记为 Claude 项目。",
            "registered": False,
            "listed": "not_confirmed",
            "workspace": workspace,
        }
        attach.setdefault("warnings", []).append("claude_desktop_registration_blocked_not_project")
        return result
    try:
        result = claude_desktop.register_workspace(
            attach["workspace"],
            name=_claude_space_name(passport_path),
            data_root=root,
        )
    except Exception as exc:  # noqa: BLE001
        result = {
            "schema_version": claude_desktop.SCHEMA_VERSION,
            "status": "error",
            "code": getattr(exc, "code", type(exc).__name__),
            "message": str(exc),
            "registered": False,
            "listed": "not_confirmed",
            "workspace": str(attach.get("workspace") or ""),
        }
    if result.get("status") == "error":
        attach.setdefault("warnings", []).append("claude_desktop_registration_failed")
    elif result.get("status") == "not_available":
        attach.setdefault("warnings", []).append("claude_desktop_not_detected")
    elif result.get("status") == "registered" and not result.get("signed"):
        attach.setdefault("warnings", []).append("claude_desktop_registration_unsigned")
    return result


def _plan_options(context_options: dict | None, plan_sha: str | None = None) -> dict:
    opts = dict(context_options or {})
    if plan_sha and not opts.get("plan_sha256"):
        opts["plan_sha256"] = plan_sha
    return opts


def _replace_managed_block(path: Path, block: str) -> None:
    existing = ""
    if path.is_file():
        try:
            existing = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise pp.AttachError(
                "entry_unreadable", f"无法读取入口文件: {path}", {"path": str(path), "detail": str(exc)}
            ) from exc
    start_count = existing.count(START_MARKER)
    end_count = existing.count(END_MARKER)
    if start_count or end_count:
        if start_count != 1 or end_count != 1 or existing.index(END_MARKER) < existing.index(START_MARKER):
            raise pp.AttachError(
                "entry_conflict",
                "受管入口标记不完整或重复，拒绝猜测改写；请先人工检查。",
                {"path": str(path)},
            )
        start = existing.index(START_MARKER)
        end = existing.index(END_MARKER) + len(END_MARKER)
        before = existing[:start].rstrip("\n")
        after = existing[end:].lstrip("\n")
        parts = [part for part in (before, block.strip("\n"), after) if part]
        pc.write_text_atomic(path, "\n\n".join(parts).rstrip("\n") + "\n")
        return
    for legacy in LEGACY_MARKERS:
        index = existing.find(legacy)
        if index >= 0:
            if existing.count(legacy) != 1:
                raise pp.AttachError(
                    "entry_conflict",
                    "旧版受管入口标记重复，拒绝猜测改写。",
                    {"path": str(path)},
                )
            # Old format appended the managed block at the end of the file.
            existing = existing[:index].rstrip("\n")
            break
    merged = (existing.rstrip("\n") + "\n\n" + block.strip("\n") + "\n") if existing.strip() else block
    pc.write_text_atomic(path, merged)


def _write_entry_files(
    attach: dict,
    target: str,
    plan: dict,
    *,
    workspace_mode: str,
    materials_dir: Path | None,
) -> dict:
    workspace = Path(attach["workspace"]) if attach.get("workspace") else None
    output_dir = Path(attach["output"]) if attach.get("output") else None
    entries = list(attach.get("entry_files") or [])
    payload = plan.get("_payload") or {}
    texts = payload.get("entry_texts") or {}
    history_info = None

    def record(path: Path, role: str) -> None:
        item = {"path": str(path.resolve()), "role": role}
        if not any(existing.get("path") == item["path"] for existing in entries):
            entries.append(item)

    managed_paths: list[Path] = []
    backups: dict[Path, bytes | None] = {}

    def track(path: Path) -> None:
        if path not in backups:
            backups[path] = path.read_bytes() if path.is_file() else None
        managed_paths.append(path)

    try:
        if materials_dir is not None:
            materials_dir.mkdir(parents=True, exist_ok=True)
            snapshot = plan.get("_snapshot")
            if snapshot is None and attach.get("passport"):
                try:
                    snapshot = Path(str(attach["passport"]))
                except OSError:
                    snapshot = None
            history_info = cf.write_plan_history(snapshot, plan, materials_dir)
            index_path = Path(history_info["index_path"])
            record(index_path, "history_index")
            readme_path = materials_dir / "history" / "README.md"
            record(readme_path, "history_readme")

        if workspace is not None and target != "codex_thread":
            handoff_path = workspace / "AGENTTRANSFER_HANDOFF.md"
            track(handoff_path)
            pc.write_text_atomic(handoff_path, payload.get("handoff_text") or "")
            record(handoff_path, "handoff_entry")
            if target == "trae_workspace":
                rules_path = workspace / ".trae" / "rules" / "agenttransfer_handoff.md"
                track(rules_path)
                pc.write_text_atomic(
                    rules_path, texts.get("trae_rules_text") or ""
                )
                record(rules_path, "trae_rules")
            elif target == "claude_workspace":
                claude_md = workspace / "CLAUDE.md"
                track(claude_md)
                _replace_managed_block(claude_md, texts.get("claude_md_block") or "")
                record(claude_md, "claude_entry")
            elif target == "antigravity_workspace":
                rules_path = workspace / ".agents" / "rules" / "agenttransfer_handoff.md"
                track(rules_path)
                pc.write_text_atomic(
                    rules_path, texts.get("antigravity_rules_text") or ""
                )
                record(rules_path, "antigravity_rules")
                gemini_md = workspace / "GEMINI.md"
                track(gemini_md)
                _replace_managed_block(gemini_md, texts.get("gemini_md_block") or "")
                record(gemini_md, "gemini_entry")
            elif target == "cursor_workspace":
                rules_path = workspace / ".cursor" / "rules" / "agenttransfer-handoff.mdc"
                track(rules_path)
                pc.write_text_atomic(
                    rules_path, texts.get("cursor_rules_text") or ""
                )
                record(rules_path, "cursor_rules")
            elif target == "codex_thread" and workspace_mode == "plain":
                agents_md = workspace / "AGENTS.md"
                track(agents_md)
                _replace_managed_block(agents_md, texts.get("agents_md_block") or "")
                record(agents_md, "codex_entry")
        elif workspace is not None and target == "codex_thread" and workspace_mode == "plain":
            agents_md = workspace / "AGENTS.md"
            track(agents_md)
            _replace_managed_block(agents_md, texts.get("agents_md_block") or "")
            record(agents_md, "codex_entry")
        if output_dir is not None and target in ("generic",):
            handoff_path = output_dir / "AGENTTRANSFER_HANDOFF.md"
            track(handoff_path)
            pc.write_text_atomic(handoff_path, payload.get("handoff_text") or "")
            record(handoff_path, "handoff_entry")
            agents_md = output_dir / "AGENTS.md"
            track(agents_md)
            _replace_managed_block(agents_md, texts.get("agents_md_block") or "")
            record(agents_md, "codex_materials_entry")
        if output_dir is not None and target == "codex_thread" and workspace is None:
            # Not used by current targets but keeps output-dir pointers explicit.
            pass
    except Exception:
        for path, original in backups.items():
            try:
                if original is None:
                    if path.is_file():
                        path.unlink()
                else:
                    path.write_bytes(original)
            except OSError:
                pass
        raise
    attach["entry_files"] = entries
    return history_info or {}


def _record_uninstall_hooks(runtime: str | Path | None, workspace: Path, attach: dict) -> None:
    if not runtime:
        return
    manifest_path = Path(runtime).expanduser().resolve() / "uninstall-hooks.json"
    data: dict = {"schema": "agenttransfer.uninstall-hooks.v1", "projects": []}
    if manifest_path.is_file():
        try:
            loaded = pc.read_json(manifest_path)
            if isinstance(loaded, dict):
                data = loaded
        except Exception:  # noqa: BLE001
            data = {"schema": "agenttransfer.uninstall-hooks.v1", "projects": []}
    projects = [dict(item) for item in (data.get("projects") or []) if isinstance(item, dict)]
    root = str(workspace.resolve())
    key = os.path.normcase(root)
    config_path = str((workspace / ".trae" / "hooks.json").resolve())
    entry = {
        "project_id": str(attach.get("passport_id") or f"attach-{workspace.name}"),
        "project_name": workspace.name,
        "root_path": root,
        "config_path": config_path,
        "connected_at": pc.now_iso(),
    }
    replaced = False
    for index, existing in enumerate(projects):
        if os.path.normcase(str(existing.get("root_path") or "")) == key:
            projects[index] = {**existing, **entry}
            replaced = True
            break
    if not replaced:
        projects.append(entry)
    data["schema"] = "agenttransfer.uninstall-hooks.v1"
    data["projects"] = projects
    data["updated_at"] = pc.now_iso()
    pc.write_json_atomic(manifest_path, data)


def _arm_trae_hooks(
    attach: dict,
    plan: dict,
    trae_hooks_db: str | Path | None,
    runtime: str | Path | None,
) -> dict:
    workspace = Path(attach["workspace"])
    if trae_hooks_db:
        hooks_db = Path(str(trae_hooks_db)).expanduser().resolve()
    elif runtime:
        hooks_db = Path(str(runtime)).expanduser().resolve() / "trae-hooks.db"
    else:
        hooks_db = workspace.parent / "trae-hooks.db"
    texts = (plan.get("_payload") or {}).get("entry_texts") or {}
    prompt_text = texts.get("trae_hook_prompt") or ""
    base = {
        "supported_events": list(th.ONCE_CONTEXT_EVENTS),
        "protocol": "hookSpecificOutput.additionalContext",
        "trust_required": True,
        "plan_id": plan.get("plan_id"),
        "content_mode": "short_pointer",
    }
    try:
        hook_config = th.install_project_hooks(workspace, hooks_db, events=th.ONCE_CONTEXT_EVENTS)
    except Exception as exc:  # noqa: BLE001
        attach.setdefault("warnings", []).append("trae_hooks_config_failed")
        return {
            "status": "failed",
            "reason": "hook_config_failed",
            "message": str(exc),
            "states": {"configured": False, "armed": False, "triggered": False, "sent": False, "readable": False},
            **base,
        }
    _record_uninstall_hooks(runtime, workspace, attach)
    try:
        armed = th.arm_once_context(
            hooks_db,
            workspace=workspace,
            context_text=prompt_text,
            event="SessionStart",
            switch_id=str(plan.get("plan_id") or attach.get("attach_id") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        attach.setdefault("warnings", []).append("trae_hooks_arm_failed")
        return {
            "status": "failed",
            "reason": type(exc).__name__,
            "message": str(exc),
            "hooks_db": str(hooks_db),
            "hook_config": hook_config,
            "states": {"configured": True, "armed": False, "triggered": False, "sent": False, "readable": False},
            **base,
        }
    return {
        "status": "armed",
        "event_type": armed.get("event_type") or "SessionStart",
        "pending_id": armed.get("id"),
        "context_chars": armed.get("context_chars"),
        "context_sha256": armed.get("context_sha256"),
        "workspace": str(workspace),
        "hooks_db": str(hooks_db),
        "hook_config_path": str((workspace / ".trae" / "hooks.json").resolve()),
        "hook_config": hook_config,
        "prompt_relpath": "AGENTTRANSFER_HANDOFF.md",
        "note": "需在 TRAE 中信任该工作区目录并启用项目 Hooks；首次 SessionStart 只注入短提示，随后自动清空。",
        "states": {"configured": True, "armed": True, "triggered": False, "sent": False, "readable": False},
        **base,
    }


def _persist_report(attach: dict) -> None:
    report_path = attach.get("report_path")
    if not report_path:
        return
    try:
        pc.write_json_atomic(Path(report_path), attach)
    except (OSError, pc.PassportError):
        warnings = attach.setdefault("warnings", [])
        if "attach_report_write_failed" not in warnings:
            warnings.append("attach_report_write_failed")


def _availability(
    attach: dict,
    plan: dict,
    *,
    entry_exists: bool,
    hook_status: dict | None = None,
    mcp_status: str | None = None,
    desktop_status: str | None = None,
) -> dict:
    hook = hook_status or {}
    if entry_exists is False:
        content_loaded = "unknown"
    else:
        content_loaded = "entry_written_not_observed"
    result = {
        "workspace_prepared": bool(attach.get("workspace") and Path(str(attach["workspace"])).is_dir()),
        "entry_exists": bool(entry_exists),
        "content_loaded": content_loaded,
        "history_tools_callable": "unknown",
        "history_tools_config": mcp_status or "not_configured",
        "history_materials_readable": bool(plan.get("retrieval", {}).get("history_dir")),
        "hook_states": hook.get("states"),
        "first_reply": "not_run",
        "multi_turn_chat": "not_run",
        "development_task": "not_run",
        "note": "入口存在或 MCP 已配置不等于宿主实际加载/批准；真实加载与续聊需在目标宿主中实测。",
    }
    if desktop_status is not None:
        result["desktop_project_registered"] = desktop_status == "registered"
        result["desktop_status"] = desktop_status
        result["desktop_listed"] = "not_confirmed" if desktop_status == "registered" else "not_run"
    return result


def _decorate_report(
    attach: dict,
    plan: dict,
    *,
    target: str,
    workspace_mode: str,
    materials_dir: Path | None,
    history_info: dict,
) -> dict:
    public_plan = cf.public_context_plan(plan)
    history_info = history_info or {}
    if history_info.get("history_dir"):
        history_info = dict(history_info)
        history_info["index_rel"] = (
            "history/index.json" if target == "generic" else "../materials/history/index.json"
        )
        history_info["readme_rel"] = (
            "history/README.md" if target == "generic" else "../materials/history/README.md"
        )
        history_info["segments_dir_rel"] = (
            "history/segments/" if target == "generic" else "../materials/history/segments/"
        )
        plan_dir_label = "history/index.json" if target == "generic" else "../materials/history/index.json"
        plan["retrieval"].update(
            {
                "status": "available",
                "history_dir": history_info["history_dir"],
                "history_index": plan["retrieval"].get("history_index") or plan_dir_label,
                "page_count": history_info.get("page_count"),
                "record_count": history_info.get("record_count"),
            }
        )
        public_plan = cf.public_context_plan(plan)
    attach["context_plan"] = public_plan
    attach["budget"] = {
        "token_method": plan.get("token_method"),
        "estimated_payload_tokens": plan.get("estimated_payload_tokens"),
        "safety_factor": plan.get("safety_factor"),
        "budget_tokens": plan.get("budget_tokens"),
        "budgeted_tokens": plan.get("budgeted_tokens"),
        "within_budget": plan.get("within_budget"),
        "channels": plan.get("channels"),
        "plan_sha256": plan.get("plan_sha256"),
        "mode_requested": plan.get("mode_requested"),
        "mode_used": plan.get("mode_used"),
        "selection_reason": plan.get("selection_reason"),
    }
    attach["delivery"] = {
        "target": target,
        "workspace_mode": workspace_mode,
        "workspace": attach.get("workspace"),
        "materials_dir": str(materials_dir) if materials_dir else attach.get("materials_dir"),
        "output": attach.get("output"),
        "entry_channels": plan.get("entry_channels"),
        "entry_files": attach.get("entry_files") or [],
        "history": history_info,
        "plan_id": plan.get("plan_id"),
        "plan_sha256": plan.get("plan_sha256"),
        "partial_write": False,
    }
    warnings = list(dict.fromkeys((attach.get("warnings") or []) + [
        "plan_fixed_and_budgeted",
        "history_archived_not_loaded" if plan.get("counts", {}).get("archived_records") else None,
    ]))
    attach["warnings"] = [item for item in warnings if item]
    return attach


def _dispatch_with_plan(
    passport_path: Path,
    target: str,
    *,
    repo: Path | None,
    out: Path | None,
    workspace_root: Path | None,
    open_workspace: bool,
    accept_git_snapshot: bool,
    target_model: str | None,
    target_model_provider: str | None,
    configure_trae_mcp: bool,
    dry_run: bool,
    codex_bin: str | Path | None,
    codex_home: str | Path | None,
    claude_bin: str | None,
    cursor_bin: str | None = None,
    antigravity_bin: str | None = None,
    timeout: float = 120.0,
    arm_trae_hooks: bool = False,
    trae_hooks_db: str | Path | None,
    runtime: str | Path | None,
    context_options: dict | None,
    context_plan: dict | None = None,
    register_claude_desktop: bool = False,
    claude_desktop_root: str | Path | None = None,
) -> dict:
    predicted = predict_workspace(
        passport_path,
        target,
        repo=repo,
        out=out,
        workspace_root=workspace_root,
    )
    materials = predicted.get("materials")
    workspace_mode = predicted["workspace_mode"]
    history_label = _history_label_for(target, workspace_mode, predicted, materials)
    plan = context_plan
    if plan is None:
        try:
            plan = cf.build_context_plan(
                passport_path,
                target,
                context_options or {},
                workspace=predicted.get("workspace") if target != "generic" else predicted.get("materials"),
                workspace_mode=workspace_mode,
                history_label=history_label,
                repo=repo,
                plan_sha256_expected=(context_options or {}).get("plan_sha256"),
            )
        except cf.ContextPlanError as exc:
            raise pp.AttachError(exc.code, exc.message, exc.details) from exc

    # Codex plan option validation / expected fingerprint already checked when plan was prebuilt.
    if target == "generic":
        out_value = out
        if out_value is None and context_options and context_options.get("out"):
            out_value = Path(str(context_options["out"]))
        if not out_value:
            raise pp.AttachError(
                "bad_request", "generic 需要提供 out 输出目录。", {"target": target, "missing": "out"}
            )
        out_value = Path(out_value).expanduser().resolve()
        # Rebuild plan with the real output dir when it was unknown at prediction time.
        if str(predicted.get("materials")) != str(out_value):
            predicted["materials"] = out_value
            try:
                plan = cf.build_context_plan(
                    passport_path,
                    target,
                    context_options or {},
                    workspace=out_value,
                    workspace_mode="plain",
                    history_label="history/index.json",
                    plan_sha256_expected=(context_options or {}).get("plan_sha256"),
                )
            except cf.ContextPlanError as exc:
                raise pp.AttachError(exc.code, exc.message, exc.details) from exc
        attach = pp.attach_generic(
            passport_path,
            out_value,
            target_model=target_model,
            target_model_provider=target_model_provider,
        )
        materials = out_value
        history_info = _write_entry_files(
            attach, target, plan, workspace_mode="plain", materials_dir=materials
        )
        attach["workspace_mode"] = "plain"
        attach["git_restored"] = False
        _decorate_report(attach, plan, target=target, workspace_mode="plain", materials_dir=materials, history_info=history_info)
        attach["availability"] = _availability(attach, plan, entry_exists=True)
        attach["entry_channels"] = plan.get("entry_channels")
        attach["warnings"] = list(dict.fromkeys(attach.get("warnings") or []))
        _persist_report(attach)
        return attach

    if target == "codex_thread":
        repo_path = _require_repo(repo, target)
        predicted_ws = repo_path
        if str(predicted.get("workspace")) != str(predicted_ws):
            try:
                plan = cf.build_context_plan(
                    passport_path,
                    target,
                    context_options or {},
                    workspace=predicted_ws,
                    workspace_mode="direct",
                    history_label=history_label,
                    repo=repo_path,
                    plan_sha256_expected=(context_options or {}).get("plan_sha256"),
                )
            except cf.ContextPlanError as exc:
                raise pp.AttachError(exc.code, exc.message, exc.details) from exc
        out_path = out.expanduser().resolve() if out else None
        if materials is None:
            if out_path is not None:
                materials = out_path
            elif runtime:
                materials = (
                    Path(str(runtime)).expanduser().resolve()
                    / "attach-materials"
                    / _handoff_id(passport_path)
                )
            else:
                materials = repo_path.parent / "agenttransfer-materials" / _handoff_id(passport_path)
            history_label = str((materials / "history" / "index.json").resolve())
            try:
                plan = cf.build_context_plan(
                    passport_path,
                    target,
                    context_options or {},
                    workspace=repo_path,
                    workspace_mode="direct",
                    history_label=history_label,
                    repo=repo_path,
                    plan_sha256_expected=(context_options or {}).get("plan_sha256"),
                )
            except cf.ContextPlanError as exc:
                raise pp.AttachError(exc.code, exc.message, exc.details) from exc
        attach = pp.attach_codex_thread(
            passport_path,
            repo_path,
            out=out_path,
            codex_bin=codex_bin,
            codex_home=Path(codex_home).expanduser() if codex_home else None,
            target_model=target_model,
            target_model_provider=target_model_provider,
            dry_run=dry_run,
            timeout=float(timeout),
            prebuilt_context_plan=plan,
        )
        attach["workspace_mode"] = "direct"
        attach["git_restored"] = False
        attach.setdefault("workspace", str(repo_path))
        history_info = None
        if materials is not None:
            history_info = cf.write_plan_history(passport_path, plan, materials)
            attach["materials_dir"] = str(materials)
        _decorate_report(attach, plan, target=target, workspace_mode="direct", materials_dir=materials, history_info=history_info or {})
        attach["availability"] = _availability(attach, plan, entry_exists=True)
        attach["entry_channels"] = plan.get("entry_channels")
        attach["warnings"] = list(dict.fromkeys(attach.get("warnings") or []))
        _persist_report(attach)
        return attach

    # claude_workspace / trae_workspace (real project required)
    repo_path = _require_repo(repo, target)
    root_path = workspace_root.expanduser().resolve() if workspace_root else None
    workspace_mode = predicted["workspace_mode"]
    if target == "claude_workspace":
        attach = pp.attach_claude_workspace(
            passport_path,
            repo_path,
            root_path,
            accept_git_snapshot=accept_git_snapshot,
            target_model=target_model,
            target_model_provider=target_model_provider,
            claude_bin=claude_bin,
        )
        workspace_mode = attach.get("workspace_mode") or workspace_mode
        actual_workspace = Path(str(attach["workspace"])).resolve()
        actual_materials = _materials_dir(attach).resolve()
        if str(actual_workspace) != str(Path(str(predicted.get("workspace"))).resolve()):
            predicted["workspace"] = actual_workspace
            predicted["materials"] = actual_materials
            history_label = _history_label_for(target, workspace_mode, predicted, actual_materials)
            try:
                plan = cf.build_context_plan(
                    passport_path,
                    target,
                    context_options or {},
                    workspace=actual_workspace,
                    workspace_mode=workspace_mode,
                    history_label=history_label,
                    plan_sha256_expected=(context_options or {}).get("plan_sha256"),
                )
            except cf.ContextPlanError as exc:
                raise pp.AttachError(exc.code, exc.message, exc.details) from exc
        history_info = _write_entry_files(
            attach, target, plan, workspace_mode=workspace_mode, materials_dir=actual_materials
        )
        if register_claude_desktop:
            attach["claude_desktop"] = _register_claude_desktop(
                attach, passport_path, root=claude_desktop_root
            )
        else:
            attach["claude_desktop"] = {
                "schema_version": claude_desktop.SCHEMA_VERSION,
                "status": "not_requested",
                "registered": False,
                "listed": "not_confirmed",
                "workspace": str(actual_workspace),
            }
        claude_integration = attach.get("claude_integration") or {}
        mcp_status = "configured" if claude_integration.get("written") else (claude_integration.get("reason") or "not_configured")
        _decorate_report(attach, plan, target=target, workspace_mode=workspace_mode, materials_dir=actual_materials, history_info=history_info)
        attach["availability"] = _availability(
            attach,
            plan,
            entry_exists=True,
            mcp_status=mcp_status,
            desktop_status=(attach.get("claude_desktop") or {}).get("status"),
        )
        attach["entry_channels"] = plan.get("entry_channels")
        _persist_report(attach)
        return attach

    if target in ("antigravity_workspace", "cursor_workspace"):
        if target == "antigravity_workspace":
            attach = pp.attach_antigravity_workspace(
                passport_path,
                repo_path,
                root_path,
                open_workspace=False,
                accept_git_snapshot=accept_git_snapshot,
                target_model=target_model,
                target_model_provider=target_model_provider,
                antigravity_bin=antigravity_bin,
            )
        else:
            attach = pp.attach_cursor_workspace(
                passport_path,
                repo_path,
                root_path,
                open_workspace=False,
                accept_git_snapshot=accept_git_snapshot,
                target_model=target_model,
                target_model_provider=target_model_provider,
                cursor_bin=cursor_bin,
            )
        workspace_mode = attach.get("workspace_mode") or workspace_mode
        actual_workspace = Path(str(attach["workspace"])).resolve()
        actual_materials = _materials_dir(attach).resolve()
        if str(actual_workspace) != str(Path(str(predicted.get("workspace"))).resolve()):
            predicted["workspace"] = actual_workspace
            predicted["materials"] = actual_materials
            history_label = _history_label_for(target, workspace_mode, predicted, actual_materials)
            try:
                plan = cf.build_context_plan(
                    passport_path,
                    target,
                    context_options or {},
                    workspace=actual_workspace,
                    workspace_mode=workspace_mode,
                    history_label=history_label,
                    plan_sha256_expected=(context_options or {}).get("plan_sha256"),
                )
            except cf.ContextPlanError as exc:
                raise pp.AttachError(exc.code, exc.message, exc.details) from exc
        history_info = _write_entry_files(
            attach, target, plan, workspace_mode=workspace_mode, materials_dir=actual_materials
        )
        if open_workspace:
            try:
                if target == "antigravity_workspace":
                    attach["open"] = pp.open_antigravity_workspace(
                        actual_workspace, antigravity_bin=antigravity_bin
                    )
                else:
                    attach["open"] = pp.open_cursor_workspace(
                        actual_workspace, cursor_bin=cursor_bin
                    )
                attach["open"]["requested"] = True
            except Exception as exc:  # noqa: BLE001
                warning = (
                    "antigravity_open_failed"
                    if target == "antigravity_workspace"
                    else "cursor_open_failed"
                )
                attach.setdefault("warnings", []).append(warning)
                attach["open"] = {
                    "requested": True,
                    "opened": False,
                    "mode": "none",
                    "reason": type(exc).__name__,
                    "workspace": str(actual_workspace),
                    "native_session": False,
                }
        integration_key = (
            "cursor_integration"
            if target == "cursor_workspace"
            else "antigravity_integration"
        )
        integration = attach.get(integration_key) or {}
        mcp_status = (
            "configured"
            if integration.get("written")
            else (integration.get("reason") or integration.get("status") or "not_configured")
        )
        _decorate_report(
            attach,
            plan,
            target=target,
            workspace_mode=workspace_mode,
            materials_dir=actual_materials,
            history_info=history_info,
        )
        attach["availability"] = _availability(
            attach, plan, entry_exists=True, mcp_status=mcp_status
        )
        attach["entry_channels"] = plan.get("entry_channels")
        attach["warnings"] = list(dict.fromkeys(attach.get("warnings") or []))
        _persist_report(attach)
        return attach

    # trae_workspace
    attach = pp.attach_trae_workspace(
        passport_path,
        repo_path,
        root_path,
        open_workspace=False,
        accept_git_snapshot=accept_git_snapshot,
        target_model=target_model,
        target_model_provider=target_model_provider,
    )
    workspace_mode = attach.get("workspace_mode") or workspace_mode
    if configure_trae_mcp:
        try:
            integration = host_integrations.configure_trae_mcp(
                Path(attach["workspace"]),
                passport_path,
                passport_id=attach.get("passport_id"),
            )
        except host_integrations.HostIntegrationError as exc:
            integration = {"status": "error", "code": exc.code, "message": str(exc)}
            attach.setdefault("warnings", []).append("trae_mcp_config_failed")
        attach["host_integrations"] = {"trae_mcp": integration}
    actual_workspace = Path(str(attach["workspace"])).resolve()
    actual_materials = _materials_dir(attach).resolve()
    if str(actual_workspace) != str(Path(str(predicted.get("workspace"))).resolve()):
        predicted["workspace"] = actual_workspace
        predicted["materials"] = actual_materials
        history_label = _history_label_for(target, workspace_mode, predicted, actual_materials)
        try:
            plan = cf.build_context_plan(
                passport_path,
                target,
                context_options or {},
                workspace=actual_workspace,
                workspace_mode=workspace_mode,
                history_label=history_label,
                plan_sha256_expected=(context_options or {}).get("plan_sha256"),
            )
        except cf.ContextPlanError as exc:
            raise pp.AttachError(exc.code, exc.message, exc.details) from exc
    history_info = _write_entry_files(
        attach, target, plan, workspace_mode=workspace_mode, materials_dir=actual_materials
    )
    attach["hooks_injection"] = {
        "status": "not_requested",
        "supported_events": list(th.ONCE_CONTEXT_EVENTS),
        "protocol": "hookSpecificOutput.additionalContext",
        "trust_required": True,
        "plan_id": plan.get("plan_id"),
        "content_mode": "short_pointer",
        "states": {"configured": False, "armed": False, "triggered": False, "sent": False, "readable": False},
    }
    if arm_trae_hooks:
        attach["hooks_injection"] = _arm_trae_hooks(attach, plan, trae_hooks_db, runtime)
    if open_workspace:
        try:
            attach["open"] = pp.open_trae_workspace(actual_workspace)
        except Exception as exc:  # noqa: BLE001
            attach.setdefault("warnings", []).append("workspace_open_failed")
            attach["open"] = {
                "requested": True,
                "opened": False,
                "mode": "none",
                "reason": type(exc).__name__,
                "workspace": str(actual_workspace),
            }
        if (attach.get("open") or {}).get("error") == "project_code_required":
            attach.setdefault("warnings", []).append("workspace_open_blocked_not_project")
    trae_mcp = (attach.get("host_integrations") or {}).get("trae_mcp") or {}
    mcp_status = trae_mcp.get("status") or "not_configured"
    _decorate_report(attach, plan, target=target, workspace_mode=workspace_mode, materials_dir=actual_materials, history_info=history_info)
    attach["availability"] = _availability(
        attach,
        plan,
        entry_exists=True,
        hook_status=attach.get("hooks_injection"),
        mcp_status=mcp_status,
    )
    attach["entry_channels"] = plan.get("entry_channels")
    _persist_report(attach)
    return attach


def dispatch_attach(
    passport: Path,
    target: str,
    *,
    repo: str | Path | None = None,
    out: str | Path | None = None,
    workspace_root: str | Path | None = None,
    open_workspace: bool = False,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    configure_trae_mcp: bool = True,
    dry_run: bool = False,
    codex_bin: str | Path | None = None,
    codex_home: str | Path | None = None,
    claude_bin: str | None = None,
    cursor_bin: str | None = None,
    antigravity_bin: str | None = None,
    timeout: float = 120.0,
    arm_trae_hooks: bool = False,
    trae_hooks_db: str | Path | None = None,
    runtime: str | Path | None = None,
    context_options: dict | None = None,
    context_plan: dict | None = None,
    register_claude_desktop: bool = False,
    claude_desktop_root: str | Path | None = None,
) -> dict:
    """Dispatch one attach call to the concrete target implementation."""
    target = str(target or "").strip()
    if target not in TARGETS:
        raise pp.AttachError(
            "bad_target",
            "attach 目标必须是 generic、trae_workspace、claude_workspace、codex_thread、antigravity_workspace 或 cursor_workspace。",
            {"target": target, "allowed": list(TARGETS)},
        )
    for name, value in (
        ("open_workspace", open_workspace),
        ("accept_git_snapshot", accept_git_snapshot),
        ("configure_trae_mcp", configure_trae_mcp),
        ("dry_run", dry_run),
        ("arm_trae_hooks", arm_trae_hooks),
        ("register_claude_desktop", register_claude_desktop),
    ):
        if not isinstance(value, bool):
            raise pp.AttachError(
                "bad_request",
                f"{name} 必须是布尔值。",
                {"field": name, "value": repr(value)},
            )
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        raise pp.AttachError(
            "bad_request", "timeout 必须是正数。", {"field": "timeout", "value": repr(timeout)}
        )
    if context_options is not None and not isinstance(context_options, dict):
        raise pp.AttachError(
            "bad_request", "context_options 必须是对象。", {"field": "context_options"}
        )
    passport_path = Path(passport).expanduser().resolve()
    if not passport_path.is_dir():
        raise pp.AttachError(
            "missing_path", "Agent Passport 目录不存在。", {"passport": str(passport_path)}
        )
    repo_path = Path(str(repo)).expanduser().resolve() if str(repo or "").strip() else None
    out_path = Path(str(out)).expanduser().resolve() if str(out or "").strip() else None
    root_path = (
        Path(str(workspace_root)).expanduser().resolve()
        if str(workspace_root or "").strip()
        else None
    )
    return _dispatch_with_plan(
        passport_path,
        target,
        repo=repo_path,
        out=out_path,
        workspace_root=root_path,
        open_workspace=open_workspace,
        accept_git_snapshot=accept_git_snapshot,
        target_model=target_model,
        target_model_provider=target_model_provider,
        configure_trae_mcp=configure_trae_mcp,
        dry_run=dry_run,
        codex_bin=codex_bin,
        codex_home=codex_home,
        claude_bin=claude_bin,
        cursor_bin=cursor_bin,
        antigravity_bin=antigravity_bin,
        timeout=timeout,
        arm_trae_hooks=arm_trae_hooks,
        trae_hooks_db=trae_hooks_db,
        runtime=runtime,
        context_options=context_options,
        context_plan=context_plan,
        register_claude_desktop=register_claude_desktop,
        claude_desktop_root=claude_desktop_root,
    )


def reconnect_attach(
    previous_attach: dict | str | Path,
    passport: Path | str | None = None,
    *,
    context_options: dict | None = None,
    repo: str | Path | None = None,
    out: str | Path | None = None,
    runtime: str | Path | None = None,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    codex_bin: str | Path | None = None,
    codex_home: str | Path | None = None,
    claude_bin: str | None = None,
    timeout: float = 120.0,
    dry_run: bool = False,
    arm_trae_hooks: bool = False,
    trae_hooks_db: str | Path | None = None,
    register_claude_desktop: bool = False,
    claude_desktop_root: str | Path | None = None,
) -> dict:
    """Slim-context reconnect that preserves the old workspace, Git state and threads.

    - Codex: creates a NEW independent thread in the existing workspace.
    - Claude/TRAE/generic: refreshes only managed files in the existing workspace/materials.
    """
    if isinstance(previous_attach, (str, Path)):
        report_path = Path(previous_attach)
        if report_path.is_dir():
            report_path = report_path / pp.ATTACH_REPORT_NAME
        previous_attach = pc.read_json(report_path)
    if not isinstance(previous_attach, dict):
        raise pp.AttachError("bad_request", "缺少之前的接手报告。")
    passport_value = passport or previous_attach.get("passport")
    if not passport_value:
        raise pp.AttachError("bad_request", "缺少 Passport 路径。")
    passport_path = Path(str(passport_value)).expanduser().resolve()
    target = str(previous_attach.get("target") or "")
    if target not in TARGETS:
        raise pp.AttachError("bad_target", "之前报告的目标类型无效。", {"target": target})
    options = dict(context_options or {})
    if "budget_tokens" not in options:
        if "max_tokens" in options:
            options["budget_tokens"] = options["max_tokens"]
        else:
            options["budget_tokens"] = cf.DEFAULT_BUDGET_TOKENS
    options.pop("max_tokens", None)
    previous_workspace = previous_attach.get("workspace")
    if target == "codex_thread":
        workspace = Path(str(repo or previous_workspace or ""))
        if not workspace.is_dir():
            raise pp.AttachError(
                "workspace_missing",
                "原接手工作目录不存在，无法在不重建工作区的前提下重新接手。",
                {"workspace": str(workspace)},
            )
        if previous_attach.get("workspace_mode") == "plain" or not pc.project_code_evidence(workspace).get("has_project_code"):
            raise pp.AttachError(
                "project_required",
                "旧版普通工作区不包含项目源码，不能继续作为 Codex 项目线程接手；请重新关联真实项目。",
                {"workspace": str(workspace), "legacy_plain_workspace": True},
            )
        new_out = (
            Path(str(out)).expanduser().resolve()
            if out
            else (
                (Path(str(runtime)).expanduser().resolve() / "attach-reports" / f"reconnect-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}")
                if runtime
                else workspace.parent / f"agenttransfer-reconnect-{int(time.time() * 1000)}"
            )
        )
        result = dispatch_attach(
            passport_path,
            "codex_thread",
            repo=workspace,
            out=new_out,
            target_model=target_model,
            target_model_provider=target_model_provider,
            dry_run=dry_run,
            codex_bin=codex_bin,
            codex_home=codex_home,
            timeout=timeout,
            runtime=runtime,
            context_options=options,
            register_claude_desktop=False,
        )
        result["reconnect"] = {
            "mode": "slim_new_thread",
            "previous_thread_id": (previous_attach.get("native_thread") or {}).get("thread_id"),
            "previous_thread_preserved": True,
            "git_restored": False,
            "workspace_recreated": False,
            "old_workspace": str(workspace),
        }
        result["warnings"] = list(dict.fromkeys((result.get("warnings") or []) + ["slim_reconnect_new_thread"]))
        _persist_report(result)
        return result
    workspace_value = previous_attach.get("workspace")
    output_value = previous_attach.get("output")
    base_dir = workspace_value or output_value
    if not base_dir or not Path(str(base_dir)).is_dir():
        raise pp.AttachError(
            "workspace_missing",
            "原接手工作区不存在，无法刷新受管入口。",
            {"workspace": str(base_dir or "")},
        )
    workspace_path = Path(str(base_dir)).resolve()
    materials = _materials_dir(previous_attach)
    if target == "generic":
        materials = Path(str(output_value)).resolve()
    if not materials.is_dir():
        materials.mkdir(parents=True, exist_ok=True)
    workspace_mode = previous_attach.get("workspace_mode") or ("plain" if target == "generic" else "isolated")
    legacy_plain = target != "generic" and (
        workspace_mode == "plain"
        or not pc.project_code_evidence(workspace_path).get("has_project_code")
    )
    history_label = _history_label_for(target, workspace_mode, {"materials": materials}, materials)
    try:
        plan = cf.build_context_plan(
            passport_path,
            target,
            options,
            workspace=workspace_path if target != "generic" else materials,
            workspace_mode=workspace_mode,
            history_label=history_label,
            repo=repo,
            plan_sha256_expected=options.get("plan_sha256"),
        )
    except cf.ContextPlanError as exc:
        raise pp.AttachError(exc.code, exc.message, exc.details) from exc
    result = copy.deepcopy(previous_attach)
    history_info = _write_entry_files(
        result, target, plan, workspace_mode=workspace_mode, materials_dir=materials
    )
    # Save a new report beside the previous one instead of overwriting user history.
    if runtime:
        reports_dir = Path(str(runtime)).expanduser().resolve() / "attach-reports"
    else:
        reports_dir = materials.parent / "reconnect-reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    new_report_path = reports_dir / f"reconnect-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.json"
    result["report_path"] = str(new_report_path)
    if target == "trae_workspace" and arm_trae_hooks and not legacy_plain:
        result["hooks_injection"] = _arm_trae_hooks(result, plan, trae_hooks_db, runtime)
    if target == "claude_workspace":
        previous_desktop = result.get("claude_desktop") or {}
        if legacy_plain:
            result["claude_desktop"] = {
                "schema_version": claude_desktop.SCHEMA_VERSION,
                "status": "legacy_preserved",
                "registered": bool(previous_desktop.get("registered")),
                "listed": previous_desktop.get("listed") or "not_confirmed",
                "workspace": str(workspace_path),
                "hint": "旧版普通工作区仅保留，不包含项目源码，不会重新登记或修改 Claude 项目。",
            }
        elif register_claude_desktop:
            result["claude_desktop"] = _register_claude_desktop(
                result, passport_path, root=claude_desktop_root
            )
        else:
            result["claude_desktop"] = {
                "schema_version": claude_desktop.SCHEMA_VERSION,
                "status": "not_requested",
                "registered": False,
                "listed": "not_confirmed",
                "workspace": str(workspace_path),
            }
    if legacy_plain:
        result["legacy"] = {
            "plain_workspace": True,
            "preserved": True,
            "project_code_present": False,
            "note": "旧版普通工作区及既有 Claude 项目登记保留，不自动删除；不再作为目标 Agent 项目登记或打开。",
        }
    ok_entry = any(entry.get("role") in ("handoff_entry", "target_handoff") for entry in result.get("entry_files") or [])
    _decorate_report(
        result,
        plan,
        target=target,
        workspace_mode=workspace_mode,
        materials_dir=materials,
        history_info=history_info,
    )
    if target == "cursor_workspace":
        reconnect_mcp_status = (result.get("cursor_integration") or {}).get("status")
    elif target == "antigravity_workspace":
        reconnect_mcp_status = (result.get("antigravity_integration") or {}).get("status")
    else:
        reconnect_mcp_status = ((result.get("host_integrations") or {}).get("trae_mcp") or {}).get("status")
    result["availability"] = _availability(
        result,
        plan,
        entry_exists=ok_entry,
        hook_status=result.get("hooks_injection"),
        mcp_status=reconnect_mcp_status,
        desktop_status=(result.get("claude_desktop") or {}).get("status") if target == "claude_workspace" else None,
    )
    result["reconnect"] = {
        "mode": "update_managed_entries",
        "previous_report_preserved": True,
        "workspace_recreated": False,
        "git_restored": False,
        "old_workspace": str(workspace_path),
        "requires_new_session": target in (
            "claude_workspace",
            "trae_workspace",
            "generic",
            "antigravity_workspace",
            "cursor_workspace",
        ),
    }
    reconnect_warnings = ["slim_reconnect_updated_managed_entries"]
    if legacy_plain:
        reconnect_warnings.append("legacy_plain_workspace_preserved")
    result["warnings"] = list(dict.fromkeys((result.get("warnings") or []) + reconnect_warnings))
    pc.write_json_atomic(new_report_path, result)
    return result
