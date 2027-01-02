"""Agent Passport v0 CLI (phase 9).

S4 scope: migrate the legacy three-layer Git scene into `runtime/git/`, record
environment variable names only (never values), and write explicit
`unavailable` facts for processes, open files and terminal state.

The runtime capture is read-only: it never runs `git apply`, never replays a
process and never executes a terminal command. `attach` supports generic
context, trae_workspace, and an experimental codex_thread target that creates a
new Codex app-server thread and injects history. It never resumes a native
session, never calls `turn/start`, and never claims the original session was
restored. Sources that cannot be read return `source_unavailable`; the command
never falls back to legacy and never invents sessions, tool calls, model names
or native identities.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import antigravity_native as ag  # noqa: E402
import at_common as atc  # noqa: E402
import claude_native as cn  # noqa: E402
import cursor_native as cu  # noqa: E402
import detach_jobs as dj  # noqa: E402
import draft_extract as dx  # noqa: E402
import env_check as ec  # noqa: E402
import missing_view as mv  # noqa: E402
import passport_common as pc  # noqa: E402
import paste_parse as pp  # noqa: E402
import unified_store as us  # noqa: E402
import zstd_backend as zb  # noqa: E402

LEGACY_DISPLAY_NAME = "未识别的 Agent（legacy 导入）"
LEGACY_STATEMENT = "这是 legacy 项目包导入：只迁移项目现场与来源事实，不是完整 agent 转移。"

TOOL_RESULT_DIR = "session/tool_results"
TOOL_RESULT_FILE_THRESHOLD = 2000
TOOL_RESULT_EXCERPT_CHARS = 400

MEMORY_SYSTEM_PROMPT_PATH = "memory/system_prompt.md"
MEMORY_INSTRUCTIONS_PATH = "memory/instructions.json"
MEMORY_INSTRUCTIONS_DIR = "memory/instructions"
DEVELOPER_INDEX_PATH = "memory/instructions/developer_index.jsonl"

# Actual payload coordinates verified by the phase-11 read-only probe. The base
# text is nested one level below `payload.base_instructions`.
ROLLOUT_BASE_PATH = "payload.base_instructions.text"
ROLLOUT_DEVELOPER_PATHS = (
    "payload.thread_settings.collaboration_mode.settings.developer_instructions",
    "payload.collaboration_mode.settings.developer_instructions",
)
ROLLOUT_RECORD_RESPONSE_ITEM = "response_item"

RUNTIME_GIT_DIR = "runtime/git"
RUNTIME_GIT_BASELINE = "runtime/git/baseline.json"
RUNTIME_GIT_UNTRACKED_DIR = "runtime/git/untracked"
RUNTIME_ENV_PATH = "runtime/env.json"
RUNTIME_PROCESSES_PATH = "runtime/processes.json"
RUNTIME_OPEN_FILES_PATH = "runtime/open_files.json"
RUNTIME_TERMINAL_PATH = "runtime/terminal.json"
RUNTIME_DEPENDENCIES_PATH = "runtime/dependencies.json"
RUNTIME_DEPENDENCIES_DIR = "runtime/dependencies"
RUNTIME_DEPENDENCIES_FILES_DIR = "runtime/dependencies/files"
RUNTIME_PATHS = (
    RUNTIME_GIT_BASELINE,
    RUNTIME_ENV_PATH,
    RUNTIME_PROCESSES_PATH,
    RUNTIME_OPEN_FILES_PATH,
    RUNTIME_TERMINAL_PATH,
    RUNTIME_DEPENDENCIES_PATH,
)

# Fixed repo-root whitelist: only these names are inspected. Installed package
# directories and subdirectories are never scanned, read, copied or resolved.
DEPENDENCY_FILE_CANDIDATES = (
    ("requirements.txt", "python", "manifest"),
    ("pyproject.toml", "python", "manifest"),
    ("poetry.lock", "python", "lockfile"),
    ("Pipfile", "python", "manifest"),
    ("Pipfile.lock", "python", "lockfile"),
    ("setup.py", "python", "manifest"),
    ("setup.cfg", "python", "manifest"),
    ("environment.yml", "python", "manifest"),
    ("package.json", "node", "manifest"),
    ("package-lock.json", "node", "lockfile"),
    ("npm-shrinkwrap.json", "node", "lockfile"),
    ("yarn.lock", "node", "lockfile"),
    ("pnpm-lock.yaml", "node", "lockfile"),
    ("Cargo.toml", "rust", "manifest"),
    ("Cargo.lock", "rust", "lockfile"),
    ("go.mod", "go", "manifest"),
    ("go.sum", "go", "lockfile"),
    ("pom.xml", "java", "manifest"),
    ("build.gradle", "java", "manifest"),
    ("build.gradle.kts", "java", "manifest"),
    ("gradle.lockfile", "java", "lockfile"),
    ("Gemfile", "ruby", "manifest"),
    ("Gemfile.lock", "ruby", "lockfile"),
    ("composer.json", "php", "manifest"),
    ("composer.lock", "php", "lockfile"),
    ("pubspec.yaml", "dart", "manifest"),
    ("pubspec.lock", "dart", "lockfile"),
    ("Package.swift", "swift", "manifest"),
    ("Package.resolved", "swift", "lockfile"),
    ("vcpkg.json", "cpp", "manifest"),
    ("conanfile.txt", "cpp", "manifest"),
    ("conanfile.py", "cpp", "manifest"),
)
DEPENDENCY_MAX_FILE_BYTES = 20 * 1024 * 1024
DEPENDENCY_MAX_TOTAL_BYTES = 64 * 1024 * 1024

# Capture limits mirror the legacy bundle limits so an optional snapshot cannot
# silently balloon. Exceeded files are listed as excluded, never truncated.
GIT_CAPTURE_MAX_FILES = 2048
GIT_CAPTURE_MAX_TOTAL_BYTES = 200 * 1024 * 1024
GIT_CAPTURE_MAX_FILE_BYTES = 50 * 1024 * 1024

MEMORY_TASK_PATH = "memory/task.json"
MEMORY_DECISIONS_PATH = "memory/decisions.json"
MEMORY_EVIDENCE_PATH = "memory/evidence.json"
POLICY_RULES_PATH = "policy/rules.json"
POLICY_RULES_MD_PATH = "policy/rules.md"
POLICY_GUARD_PATH = "policy/guard.json"
POLICY_GUARD_MD_PATH = "policy/GUARD.md"
POLICY_GUARD_UNAVAILABLE_PATH = "policy/guard.unavailable.json"
RULE_STATUSES = ("active", "superseded", "abandoned", "unresolved")

ATTACH_TARGETS = (
    "generic",
    "trae_workspace",
    "claude_workspace",
    "codex_thread",
    "antigravity_workspace",
    "cursor_workspace",
)
ATTACH_REPORT_NAME = "attach-report.json"

# Only names are ever inspected. A few names are always listed with set=false
# so a reader can tell "absent" apart from "not checked".
ENV_NAME_HINTS = (
    "PATH",
    "HOME",
    "USERPROFILE",
    "SHELL",
    "COMSPEC",
    "TERM",
    "LANG",
    "TZ",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "NODE_OPTIONS",
    "JAVA_HOME",
    "GOPATH",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "CI",
)

# Candidate names verified by the read-only probe (state_5 / thread_history_1).
# Every use is guarded by PRAGMA table_info; missing columns fail with
# source_unavailable instead of being guessed or synthesized.
CODEX_THREAD_COLUMNS = (
    "id",
    "rollout_path",
    "created_at_ms",
    "updated_at_ms",
    "cwd",
    "title",
    "name",
    "preview",
    "first_user_message",
    "cli_version",
    "originator",
    "model",
    "model_provider",
    "agent_role",
    "agent_nickname",
    "source",
    "project_id",
    "archived",
    "git_sha",
    "git_origin_url",
    "git_branch",
)
CODEX_ITEM_COLUMNS = (
    "thread_id",
    "item_id",
    "rollout_ordinal",
    "created_at_ms",
    "item_type",
    "item_json",
    "turn_id",
)
# Verified by the read-only probe as real Codex item types the Passport does
# not map. They stay visible even when a selected session happens to have none.
CODEX_KNOWN_UNMAPPED_ITEM_TYPES = (
    "functionCallOutput",
    "reasoning",
    "subAgentActivity",
)


class SourceError(pc.PassportError):
    """A real source could not be read; no fallback and no guessed fields."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class AttachError(pc.PassportError):
    """Attach target validation or workspace restoration failed closed."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------


def _single_source_host(handoff: dict) -> dict | None:
    hosts = []
    for source in handoff["source_and_scope"]["sources"]:
        host = {
            "tool": source["tool"],
            "product": source["product"],
            "version": source["version"],
        }
        if host not in hosts:
            hosts.append(host)
    return hosts[0] if len(hosts) == 1 else None


def legacy_messages_fidelity(handoff: dict) -> str:
    """Describe the selected legacy messages without inventing missing text."""
    selected = []
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            if session["selection"].get("selected"):
                selected.append((source, session))
    if not selected:
        return "missing"
    for source, session in selected:
        completeness = session.get("completeness") or {}
        if completeness.get("truncated") or completeness.get("missing"):
            return "partial"
        cutoff = (session.get("selection") or {}).get("cutoff") or {}
        if cutoff.get("kind") in ("message", "timestamp"):
            return "partial"
        if (source.get("access") or {}).get("method") != "auto_read":
            return "partial"
    return "full"


def build_legacy_agent(handoff: dict, handoff_bytes: bytes) -> dict:
    digest = pc.sha256_bytes(handoff_bytes)
    host = _single_source_host(handoff)
    return {
        "agent_id": "agent-legacy-" + digest[:12],
        "display_name": LEGACY_DISPLAY_NAME,
        "display_name_source": "unknown",
        "role": "unknown",
        "goals": [],
        "source_host": host or {"tool": "multiple"},
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "legacy_unknown",
    }


def build_legacy_manifest(
    handoff: dict,
    handoff_bytes: bytes,
    checksums: dict,
    created_at: str,
    runtime_env: str = "names_only",
    runtime_git_status: str = "missing",
    runtime_git_source: str = "none",
    guard_compiled: bool = False,
    conversation_unavailable: bool = False,
    memory_decisions_missing: bool = False,
) -> dict:
    host = _single_source_host(handoff)
    source = {"kind": "legacy"}
    if host:
        source.update(host)
    messages_fidelity = legacy_messages_fidelity(handoff)
    conversation_status = (
        "unavailable" if conversation_unavailable else messages_fidelity
    )
    if conversation_unavailable:
        # Flat `messages` only accepts full/partial/missing in the schema; the
        # unavailable fact lives in the layered fidelity.
        messages_fidelity = "missing"
    has_task = bool(handoff.get("current_task"))
    has_rules = bool(handoff.get("rules"))
    if memory_decisions_missing:
        memory_status = "partial" if (has_task or has_rules) else "missing"
    elif has_task and has_rules:
        memory_status = "full"
    elif has_task or has_rules:
        memory_status = "partial"
    else:
        memory_status = "missing"
    policy_status = "full" if has_rules else "missing"
    layers = {
        "identity": {
            "status": "missing",
            "source": "legacy_unknown",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": conversation_status,
            "source": (
                "disk_only_no_conversation"
                if conversation_unavailable
                else "legacy_handoff_selected_messages"
            ),
        },
        "tool_trace": {"status": "missing", "source": "none"},
        "tool_results": {"status": "missing", "source": "none"},
        "approvals": {
            "status": "missing",
            "source": "no_item_level_decision",
        },
        "runtime_git": {
            "status": runtime_git_status,
            "source": runtime_git_source,
        },
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "detach_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_status,
            "source": "handoff.json" if memory_status != "missing" else "none",
        },
        "policy": {
            "status": policy_status,
            "source": "handoff.json" if policy_status != "missing" else "none",
            "guard_compiled": bool(guard_compiled),
        },
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "legacy_unknown"},
    }
    if conversation_unavailable:
        layers["conversation"]["missing"] = ["conversation"]
    if memory_decisions_missing:
        layers["memory"]["source"] = (
            "handoff.json+disk_only_no_decisions"
            if memory_status != "missing"
            else "none"
        )
    return {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-legacy-" + pc.sha256_bytes(handoff_bytes)[:12],
        "created_at": created_at,
        "source": source,
        "fidelity": {
            "identity": "legacy_unknown",
            "messages": messages_fidelity,
            "tool_calls": "missing",
            "runtime_git": "full",
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }


def build_disk_agent(repo: Path, probe: dict | None = None) -> dict:
    """Agent identity for an explicit disk-only detach (no native session read)."""
    digest = pc.sha256_bytes(str(Path(repo).resolve()).encode("utf-8"))[:12]
    host = {"tool": "TRAE", "product": "TRAE", "version": "unknown"}
    if probe and probe.get("product"):
        host["product"] = str(probe["product"])
    if probe and probe.get("version"):
        host["version"] = str(probe["version"])
    return {
        "agent_id": "agent-trae-disk-" + digest,
        "display_name": "TRAE（磁盘侧降级）",
        "display_name_source": "generated",
        "role": "unknown",
        "goals": [],
        "source_host": host,
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_disk_manifest(
    repo: Path,
    created_at: str,
    checksums: dict,
    *,
    runtime_env: str,
    runtime_git_status: str,
    runtime_git_source: str,
    memory_status: str,
    policy_status: str,
    guard_compiled: bool,
    probe: dict | None = None,
    source_kind: str = "trae",
) -> dict:
    digest = pc.sha256_bytes(str(Path(repo).resolve()).encode("utf-8"))[:12]
    runtime_git_flat = {
        "available": "full",
        "full": "full",
        "legacy_materials": "full",
        "partial": "partial",
    }.get(runtime_git_status, "missing")
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "trae_disk_probe",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": "unavailable",
            "source": "disk_only_no_conversation",
            "missing": ["conversation"],
        },
        "tool_trace": {"status": "missing", "source": "none"},
        "tool_results": {"status": "missing", "source": "none"},
        "approvals": {
            "status": "missing",
            "source": "no_item_level_decision",
        },
        "runtime_git": {
            "status": runtime_git_status,
            "source": runtime_git_source,
        },
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "detach_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_status,
            "source": "overlay_handoff" if memory_status != "missing" else "none",
        },
        "policy": {
            "status": policy_status,
            "source": "overlay_handoff" if policy_status != "unavailable" else "none",
            "guard_compiled": bool(guard_compiled),
        },
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "trae_unknown"},
    }
    return {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": f"ap-{source_kind}-disk-" + digest,
        "created_at": created_at,
        "source": {
            "kind": source_kind,
            "tool": "TRAE",
            "product": "TRAE",
            "version": str((probe or {}).get("version") or "unknown"),
        },
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": "missing",
            "tool_calls": "missing",
            "runtime_git": runtime_git_flat,
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }


def build_trae_hook_agent(session_id: str, hooks_db: Path, title: str = "") -> dict:
    """Agent identity for TRAE Hooks-captured conversation (no native agent store)."""
    digest = pc.sha256_bytes(f"{Path(hooks_db)}\n{session_id}".encode("utf-8"))[:12]
    clean_title = " ".join(str(title or "").split()).strip()
    display_name = f"TRAE · {clean_title[:80]}" if clean_title else "TRAE（Hooks 已采集会话）"
    return {
        "agent_id": "agent-trae-hook-" + digest,
        "display_name": display_name,
        "display_name_source": "source_title" if clean_title else "generated",
        "role": "unknown",
        "goals": [],
        "source_host": {"tool": "TRAE", "product": "TRAE", "version": "unknown"},
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_trae_hook_manifest(
    session_id: str,
    hooks_db: Path,
    created_at: str,
    checksums: dict,
    *,
    runtime_env: str,
    runtime_git_status: str,
    runtime_git_source: str,
    runtime_git_origin: str | None = None,
    runtime_git_historical_match: bool | None = None,
    memory_status: str,
    policy_status: str,
    guard_compiled: bool,
) -> dict:
    digest = pc.sha256_bytes(f"{Path(hooks_db)}\n{session_id}".encode("utf-8"))[:12]
    runtime_git_flat = {
        "available": "full",
        "full": "full",
        "partial": "partial",
    }.get(runtime_git_status, "missing")
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "trae_hook_session_metadata",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": "partial",
            "source": "trae_hook.UserPromptSubmit+Stop",
            "missing": [
                "tool_calls",
                "intermediate_assistant_steps",
                "attachments",
                "system_prompt",
                "model",
            ],
        },
        "tool_trace": {
            "status": "missing",
            "source": "trae_hook_not_captured",
            "missing": ["tool_calls"],
        },
        "tool_results": {
            "status": "missing",
            "source": "trae_hook_not_captured",
            "missing": ["tool_results"],
        },
        "approvals": {
            "status": "missing",
            "source": "no_item_level_decision",
        },
        "runtime_git": {
            "status": runtime_git_status,
            "source": runtime_git_source,
            **({"origin": runtime_git_origin} if runtime_git_origin else {}),
            **(
                {
                    "historical_match": bool(runtime_git_historical_match),
                    "version_state": (
                        "unknown"
                        if runtime_git_historical_match is None
                        else ("match" if runtime_git_historical_match else "mismatch")
                    ),
                }
                if runtime_git_origin
                else {}
            ),
            **(
                {"missing": ["current_repo_git_snapshot"]}
                if runtime_git_status in ("missing", "unavailable")
                else {}
            ),
        },
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "detach_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_status,
            "source": "overlay_handoff" if memory_status != "missing" else "none",
        },
        "policy": {
            "status": policy_status,
            "source": "overlay_handoff" if policy_status != "unavailable" else "none",
            "guard_compiled": bool(guard_compiled),
        },
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "trae_hook_no_model_info"},
    }
    return {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-trae-hook-" + digest,
        "created_at": created_at,
        "source": {
            "kind": "trae",
            "tool": "TRAE",
            "product": "TRAE",
            "version": "unknown",
        },
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": "partial",
            "tool_calls": "missing",
            "runtime_git": runtime_git_flat,
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }


def build_paste_agent(session_id: str) -> dict:
    """Agent identity for a clipboard-paste Passport (no native session)."""
    digest = pc.sha256_bytes(session_id.encode("utf-8"))[:12]
    return {
        "agent_id": "agent-paste-" + digest,
        "display_name": "TRAE（剪贴板粘贴）",
        "display_name_source": "generated",
        "role": "unknown",
        "goals": [],
        "source_host": {"tool": "TRAE", "product": "TRAE", "version": "unknown"},
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_paste_manifest(
    session_id: str,
    created_at: str,
    checksums: dict,
    *,
    runtime_env: str,
    memory_status: str,
    policy_status: str,
    guard_compiled: bool,
) -> dict:
    digest = pc.sha256_bytes(session_id.encode("utf-8"))[:12]
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "generated_identity",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": "partial",
            "source": "manual_paste",
        },
        "tool_trace": {"status": "missing", "source": "none"},
        "tool_results": {"status": "missing", "source": "none"},
        "approvals": {"status": "missing", "source": "no_item_level_decision"},
        "runtime_git": {"status": "missing", "source": "none"},
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "detach_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_status,
            "source": "none",
        },
        "policy": {
            "status": policy_status,
            "source": "none",
            "guard_compiled": bool(guard_compiled),
        },
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "paste_unknown"},
    }
    return {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-manual-" + digest,
        "created_at": created_at,
        "source": {
            "kind": "manual",
            "tool": "TRAE",
            "product": "TRAE",
            "version": "unknown",
        },
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": "partial",
            "tool_calls": "missing",
            "runtime_git": "missing",
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }


class CaptureError(RuntimeError):
    """MCP self-report capture failed closed."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


CAPTURE_MAX_ITEMS = 200
CAPTURE_MAX_TEXT_CHARS = 20_000
CAPTURE_MAX_TOTAL_CHARS = 200_000
CAPTURE_TASK_STATUSES = (
    "not_started",
    "in_progress",
    "blocked",
    "done",
    "unknown",
)
CAPTURE_DECISION_ATTRIBUTIONS = ("decided", "inferred")


def build_capture_manifest(
    session_id: str,
    created_at: str,
    checksums: dict,
    *,
    runtime_env: str,
    runtime_git_status: str,
    runtime_git_source: str,
    memory_status: str,
) -> dict:
    digest = pc.sha256_bytes(session_id.encode("utf-8"))[:12]
    runtime_git = {
        "available": "full",
        "full": "full",
        "partial": "partial",
        "unavailable": "missing",
    }.get(runtime_git_status, "missing")
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "generated_identity",
            "missing": [
                "native_agent_identity",
                "system_prompt",
                "goals",
                "capabilities",
            ],
        },
        "conversation": {
            "status": "partial",
            "source": "mcp_self_report_no_conversation",
            "missing": ["native_conversation"],
        },
        "tool_trace": {"status": "missing", "source": "self_report_no_tool_trace"},
        "tool_results": {"status": "missing", "source": "self_report_no_tool_results"},
        "approvals": {"status": "missing", "source": "no_item_level_decision"},
        "runtime_git": {"status": runtime_git, "source": runtime_git_source},
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "capture_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_status,
            "source": "mcp_self_report",
        },
        "policy": {"status": "missing", "source": "no_guard"},
        "system_prompt": {"status": "missing", "source": "unavailable"},
        "model": {"status": "missing", "source": "self_report_unknown"},
    }
    return {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-capture-" + digest,
        "created_at": created_at,
        "source": {
            "kind": "manual",
            "tool": "TRAE",
            "product": "TRAE",
            "version": "unknown",
        },
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": "partial",
            "tool_calls": "missing",
            "runtime_git": runtime_git,
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }


def build_capture_agent(session_id: str) -> dict:
    digest = pc.sha256_bytes(session_id.encode("utf-8"))[:12]
    return {
        "agent_id": "agent-capture-" + digest,
        "display_name": "TRAE（自述采集）",
        "display_name_source": "generated",
        "role": "unknown",
        "goals": [],
        "source_host": {"tool": "TRAE", "product": "TRAE", "version": "unknown"},
        "model": {"provider": "unknown", "name": "unknown", "known": False},
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_legacy_turns(handoff: dict) -> tuple[list[dict], dict]:
    """Convert selected legacy session messages to turns; skip unselected ones."""
    turns = []
    included = 0
    excluded = 0
    counter = 0
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            if not session["selection"].get("selected"):
                excluded += 1
                continue
            included += 1
            messages = sorted(session["messages"], key=lambda message: message["ordinal"])
            for message in messages:
                counter += 1
                turns.append(
                    {
                        "turn_id": f"T-{counter:04d}",
                        "ordinal": counter,
                        "source_id": source["source_id"],
                        "session_id": session["session_id"],
                        "role": message["role"],
                        "created_at": message["created_at"],
                        "content": message["text"],
                        "tool_calls": [],
                        "native_ref": message.get("native_ref"),
                        "fidelity": "partial",
                    }
                )
    return turns, {"sessions_included": included, "sessions_excluded": excluded}


def _checksums(root: Path, relatives: list[str]) -> dict:
    return {relative: pc.tagged_sha256(Path(root) / relative) for relative in sorted(relatives)}


# ---------------------------------------------------------------------------
# Runtime capture (S4)
# ---------------------------------------------------------------------------


def _read_runtime_document(root: Path, relative: str) -> dict | None:
    path = Path(root) / relative
    if not path.is_file():
        return None
    try:
        return pc.read_json(path)
    except pc.PassportError:
        return None


def _verify_declared_material(
    label: str,
    data: bytes,
    declared_sha256,
    declared_bytes=None,
) -> str:
    """Fail closed when a migrated byte stream does not match the handoff."""
    if not isinstance(declared_sha256, str) or not declared_sha256.strip():
        raise pc.PassportError(f"handoff 未声明 {label} 的 sha256，拒绝猜测")
    actual = pc.sha256_bytes(data)
    if actual != declared_sha256:
        raise pc.PassportError(
            f"{label} 与 handoff 声明不一致: {actual} != {declared_sha256}"
        )
    if isinstance(declared_bytes, int) and not isinstance(declared_bytes, bool):
        if len(data) != declared_bytes:
            raise pc.PassportError(
                f"{label} 字节数与 handoff 声明不一致: {len(data)} != {declared_bytes}"
            )
    return actual


def _legacy_git_materials(loaded: dict) -> dict:
    """Collect raw three-layer materials from the legacy bundle or unpacked dir."""
    handoff = loaded["handoff"]
    scene = handoff["git_scene"]
    bundle = loaded.get("bundle")
    result = {
        "source": "legacy_handoff_only",
        "staged": None,
        "unstaged": None,
        "untracked": {},
        "missing": [],
    }
    if bundle is not None:
        result["source"] = "legacy_bundle"
        result["staged"] = bundle["staged_patch"]
        result["unstaged"] = bundle["unstaged_patch"]
        result["untracked"] = {
            item["path"]: item["data"] for item in bundle["selected_files"]
        }
        return result

    source = Path(loaded["source"])
    if not source.is_dir():
        result["missing"].append(
            "来源是单个 handoff.json，没有 patches/ 与 selected-files/ 目录"
        )
        return result
    result["source"] = "legacy_directory"
    for layer in ("staged", "unstaged"):
        path = source / "patches" / f"{layer}.patch"
        if path.is_file():
            result[layer] = path.read_bytes()
        else:
            result["missing"].append(f"patches/{layer}.patch 不存在")
    for row in scene["untracked"]["files"]:
        if not row.get("selected"):
            continue
        path_text = row.get("path")
        if not isinstance(path_text, str) or not pc.safe_rel_path(path_text):
            raise pc.PassportError(f"handoff 中的未跟踪文件路径不安全: {path_text!r}")
        ref = row.get("content_ref") or f"selected-files/{path_text}"
        if not pc.safe_rel_path(ref) or not ref.startswith("selected-files/"):
            raise pc.PassportError(f"handoff 中的未跟踪文件引用不安全: {ref!r}")
        path = source / ref
        if path.is_file():
            result["untracked"][path_text] = path.read_bytes()
        else:
            result["missing"].append(f"{ref} 不存在")
    return result


def build_runtime_git(
    root: Path,
    *,
    source_kind: str,
    loaded: dict | None = None,
) -> dict:
    """Migrate the legacy Git scene, or record why it is unavailable.

    The bytes written for `staged.patch`, `unstaged.patch` and
    `untracked/<path>` are exactly the bytes `apply_worktree_layers` consumes.
    No Git command is executed during detach.
    """
    git_dir = Path(root) / RUNTIME_GIT_DIR
    (Path(root) / RUNTIME_GIT_UNTRACKED_DIR).mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    captured_at = pc.now_iso()
    scene = dict(((loaded or {}).get("handoff") or {}).get("git_scene") or {})

    if source_kind != "legacy" or loaded is None:
        document = {
            "schema_version": "agentpassport.runtime_git.v0",
            "status": "unavailable",
            "captured_at": captured_at,
            "source": "codex_session_store" if source_kind == "codex" else source_kind,
            "reason": "source_has_no_git_scene",
            "detail": "来源没有提供 staged/unstaged/untracked 三层 Git 材料；不伪造 baseline 或补丁。",
            "project_key": None,
            "repository": None,
            "baseline_commit": None,
            "apply_order": [],
            "snapshot_fingerprint": None,
            "layers": {
                "staged": {"status": "unavailable", "reason": "source_has_no_git_scene"},
                "unstaged": {"status": "unavailable", "reason": "source_has_no_git_scene"},
                "untracked": {
                    "status": "unavailable",
                    "reason": "source_has_no_git_scene",
                    "selected": [],
                    "excluded": [],
                },
            },
            "restore_protocol": {
                "reference": "tools/agenttransfer.py:apply_worktree_layers",
                "steps": [],
                "replayed": False,
                "note": "attach 前不重放 Git；只记录来源事实。",
            },
            "limitations": [
                "没有可信的 Git 三层材料；runtime/git 只是不可用事实记录。",
                "没有运行 git 命令、没有读取目标仓库、没有伪造补丁。",
            ],
        }
        pc.write_json_atomic(git_dir / "baseline.json", document)
        files.append(RUNTIME_GIT_BASELINE)
        return {
            "status": "unavailable",
            "source": document["source"],
            "reason": document["reason"],
            "baseline_commit": None,
            "snapshot_fingerprint": None,
            "layers": {
                "staged": "unavailable",
                "unstaged": "unavailable",
                "untracked": "unavailable",
            },
            "replayed": False,
            "files": files,
            "missing": ["runtime/git: 来源没有 Git 三层材料"],
        }

    materials = _legacy_git_materials(loaded)
    missing = list(materials["missing"])
    limitations = [
        "材料来自旧交接包/目录；未重新执行 git 命令核对目标仓库。",
        "不复制未选中的新文件，不补造 baseline 或补丁。",
    ]
    layers: dict[str, dict] = {}

    for layer in ("staged", "unstaged"):
        row = scene.get(layer) or {}
        data = materials.get(layer)
        if data is not None:
            actual = _verify_declared_material(
                f"{layer}.patch", data, row.get("patch_sha256")
            )
            relative = f"{RUNTIME_GIT_DIR}/{layer}.patch"
            pc.write_atomic(Path(root) / relative, data)
            files.append(relative)
            layers[layer] = {
                "status": "available",
                "path": f"{layer}.patch",
                "sha256": "sha256:" + actual,
                "bytes": len(data),
                "source_declared_sha256": "sha256:" + row["patch_sha256"],
                "file_count": row.get("file_count", len(row.get("files") or [])),
                "files": row.get("files") or [],
            }
        elif row.get("present"):
            layers[layer] = {
                "status": "unavailable",
                "reason": "material_missing_in_source",
                "detail": f"handoff 声明该层存在，但来源没有提供 {layer}.patch",
            }
        else:
            layers[layer] = {
                "status": "not_present",
                "reason": "handoff.git_scene 标记该层不存在",
            }

    selected_rows = []
    excluded_rows = []
    for row in scene.get("untracked", {}).get("files", []):
        if not row.get("selected"):
            excluded_rows.append(
                {
                    "path": row.get("path"),
                    "selected": False,
                    "reason": row.get("excluded_reason"),
                }
            )
            continue
        path_text = row.get("path")
        data = materials["untracked"].get(path_text)
        if data is None:
            selected_rows.append(
                {
                    "path": path_text,
                    "status": "unavailable",
                    "reason": "material_missing_in_source",
                }
            )
            missing.append(f"selected-files/{path_text} 不存在")
            continue
        actual = _verify_declared_material(
            f"selected-files/{path_text}",
            data,
            row.get("sha256"),
            row.get("bytes"),
        )
        relative = f"{RUNTIME_GIT_UNTRACKED_DIR}/{path_text}"
        if not pc.safe_rel_path(relative):
            raise pc.PassportError(f"runtime/git 未跟踪文件路径不安全: {path_text!r}")
        pc.write_atomic(pc.passport_path(root, relative), data)
        files.append(relative)
        selected_rows.append(
            {
                "path": path_text,
                "status": "available",
                "stored_path": f"untracked/{path_text}",
                "sha256": "sha256:" + actual,
                "bytes": len(data),
                "source_declared_sha256": "sha256:" + row["sha256"],
            }
        )

    if not selected_rows:
        untracked_status = "not_present"
    elif all(row["status"] == "available" for row in selected_rows):
        untracked_status = "available"
    elif any(row["status"] == "available" for row in selected_rows):
        untracked_status = "partial"
    else:
        untracked_status = "unavailable"
    layers["untracked"] = {
        "status": untracked_status,
        "selected": selected_rows,
        "excluded": excluded_rows,
    }
    if excluded_rows:
        limitations.append(
            f"{len(excluded_rows)} 个未选中新文件未复制（selection.selected=false）。"
        )

    baseline = scene.get("baseline_commit") or {}
    if not baseline.get("sha"):
        missing.append("handoff.git_scene.baseline_commit.sha 缺失")

    statuses = [
        layers["staged"]["status"],
        layers["unstaged"]["status"],
        untracked_status,
    ]
    if missing:
        overall = (
            "partial"
            if any(status in ("available", "partial") for status in statuses)
            else "unavailable"
        )
    else:
        overall = "available"
    reason = None
    if overall == "partial":
        reason = "material_partial"
    elif overall == "unavailable":
        reason = "material_missing_in_source"

    document = {
        "schema_version": "agentpassport.runtime_git.v0",
        "status": overall,
        "captured_at": captured_at,
        "source": materials["source"],
        "reason": reason,
        "detail": "Git 三层材料按 handoff.git_scene 迁入；补丁与选中新文件保持原始字节。",
        "project_key": scene.get("project_key"),
        "repository": scene.get("repository"),
        "baseline_commit": scene.get("baseline_commit"),
        "apply_order": scene.get("apply_order", []),
        "snapshot_fingerprint": (scene.get("snapshot") or {}).get("fingerprint"),
        "layers": layers,
        "restore_protocol": {
            "reference": "tools/agenttransfer.py:apply_worktree_layers",
            "steps": [
                "git apply --index --binary --whitespace=nowarn staged.patch",
                "git apply --binary --whitespace=nowarn unstaged.patch",
                "按 untracked/<path> 写入选中新文件的原始字节",
            ],
            "replayed": False,
            "note": "detach 只迁入材料，不执行 git apply；attach 前不重放。",
        },
        "limitations": limitations,
    }
    pc.write_json_atomic(git_dir / "baseline.json", document)
    files.append(RUNTIME_GIT_BASELINE)

    return {
        "status": overall,
        "source": materials["source"],
        "reason": reason,
        "baseline_commit": baseline.get("sha"),
        "snapshot_fingerprint": document["snapshot_fingerprint"],
        "layers": {
            "staged": layers["staged"]["status"],
            "unstaged": layers["unstaged"]["status"],
            "untracked": untracked_status,
        },
        "replayed": False,
        "files": sorted(files),
        "missing": missing,
    }


def _git_unavailable_summary(
    root: Path,
    *,
    captured_at: str,
    reason: str,
    detail: str,
    project_key: str | None,
    session_git_sha: str | None = None,
) -> dict:
    """Record a capture failure without falling back to legacy materials."""
    git_dir = Path(root) / RUNTIME_GIT_DIR
    (Path(root) / RUNTIME_GIT_UNTRACKED_DIR).mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": "agentpassport.runtime_git.v0",
        "status": "unavailable",
        "captured_at": captured_at,
        "source": "current_repo",
        "origin": "none",
        "historical_match": False,
        "session_git_sha": session_git_sha,
        "current_head": None,
        "reason": reason,
        "detail": detail,
        "project_key": project_key,
        "repository": None,
        "baseline_commit": None,
        "apply_order": [],
        "snapshot_fingerprint": None,
        "layers": {
            "staged": {"status": "unavailable", "reason": reason},
            "unstaged": {"status": "unavailable", "reason": reason},
            "untracked": {
                "status": "unavailable",
                "reason": reason,
                "selected": [],
                "excluded": [],
            },
        },
        "restore_protocol": {
            "reference": "tools/agenttransfer.py:apply_worktree_layers",
            "steps": [],
            "replayed": False,
            "note": "捕获失败；没有读取或重放 Git，也没有回退 legacy 现场。",
        },
        "limitations": [
            "没有可用的当前仓库快照；runtime/git 只记录失败原因。",
            "没有执行 git apply、reset 或任何写仓库命令。",
        ],
    }
    pc.write_json_atomic(git_dir / "baseline.json", document)
    return {
        "status": "unavailable",
        "source": "current_repo",
        "origin": "none",
        "historical_match": False,
        "session_git_sha": session_git_sha,
        "current_head": None,
        "reason": reason,
        "baseline_commit": None,
        "snapshot_fingerprint": None,
        "layers": {
            "staged": "unavailable",
            "unstaged": "unavailable",
            "untracked": "unavailable",
        },
        "untracked_selected": 0,
        "untracked_excluded": 0,
        "replayed": False,
        "files": [RUNTIME_GIT_BASELINE],
        "missing": ["runtime/git: 当前仓库快照不可用"],
    }


def capture_current_repo_git(
    root: Path,
    repo: Path | str | None,
    *,
    session_git_sha: str | None,
    project_key: str | None = None,
) -> dict:
    """Read-only snapshot of the current repo for optional `--capture-git`.

    Only read commands are used (rev-parse / diff / status / config). The repo
    is never modified and no legacy material is substituted on failure.
    """
    captured_at = pc.now_iso()
    if repo is None:
        return _git_unavailable_summary(
            root,
            captured_at=captured_at,
            reason="repo_not_provided",
            detail="--capture-git 需要 --repo；本次不捕获当前仓库。",
            project_key=project_key,
            session_git_sha=session_git_sha,
        )
    repo_path = Path(repo)
    if not repo_path.is_dir():
        return _git_unavailable_summary(
            root,
            captured_at=captured_at,
            reason="repo_missing",
            detail=f"仓库目录不存在: {repo_path}",
            project_key=project_key,
            session_git_sha=session_git_sha,
        )
    try:
        info = atc.repo_info(repo_path)
        staged_patch, staged_rows = atc.patch_metadata(repo_path, cached=True)
        unstaged_patch, unstaged_rows = atc.patch_metadata(repo_path, cached=False)
        status = atc.status_sets(repo_path)
    except (atc.GitError, OSError) as exc:
        return _git_unavailable_summary(
            root,
            captured_at=captured_at,
            reason="repo_not_git",
            detail=str(exc),
            project_key=project_key,
            session_git_sha=session_git_sha,
        )

    git_dir = Path(root) / RUNTIME_GIT_DIR
    git_dir.mkdir(parents=True, exist_ok=True)
    (Path(root) / RUNTIME_GIT_UNTRACKED_DIR).mkdir(parents=True, exist_ok=True)
    files: list[str] = []
    layers: dict[str, dict] = {}
    for layer, data, rows in (
        ("staged", staged_patch, staged_rows),
        ("unstaged", unstaged_patch, unstaged_rows),
    ):
        relative = f"{RUNTIME_GIT_DIR}/{layer}.patch"
        pc.write_atomic(Path(root) / relative, data)
        files.append(relative)
        layers[layer] = {
            "status": "available",
            "path": f"{layer}.patch",
            "sha256": "sha256:" + pc.sha256_bytes(data),
            "bytes": len(data),
            "file_count": len(rows),
            "empty": not rows,
            "files": rows,
        }

    repo_root = Path(info["toplevel"])
    selected_rows: list[dict] = []
    excluded_rows: list[dict] = []
    total_bytes = 0
    for path_text in status["untracked"]:
        if not isinstance(path_text, str) or not pc.safe_rel_path(path_text):
            excluded_rows.append({"path": path_text, "reason": "unsafe_path"})
            continue
        try:
            source = pc.passport_path(repo_root, path_text)
        except pc.PassportError:
            excluded_rows.append({"path": path_text, "reason": "unsafe_path"})
            continue
        if source.is_symlink():
            excluded_rows.append({"path": path_text, "reason": "symlink"})
            continue
        if not source.is_file():
            excluded_rows.append({"path": path_text, "reason": "not_a_file"})
            continue
        size = source.stat().st_size
        if len(selected_rows) >= GIT_CAPTURE_MAX_FILES:
            excluded_rows.append({"path": path_text, "reason": "file_limit"})
            continue
        if size > GIT_CAPTURE_MAX_FILE_BYTES:
            excluded_rows.append({"path": path_text, "reason": "file_too_large"})
            continue
        if total_bytes + size > GIT_CAPTURE_MAX_TOTAL_BYTES:
            excluded_rows.append({"path": path_text, "reason": "total_size_limit"})
            continue
        data = source.read_bytes()
        relative = f"{RUNTIME_GIT_UNTRACKED_DIR}/{path_text}"
        pc.write_atomic(pc.passport_path(root, relative), data)
        files.append(relative)
        total_bytes += len(data)
        selected_rows.append(
            {
                "path": path_text,
                "status": "available",
                "stored_path": f"untracked/{path_text}",
                "sha256": "sha256:" + pc.sha256_bytes(data),
                "bytes": len(data),
            }
        )

    untracked_status = "partial" if excluded_rows else "available"
    layers["untracked"] = {
        "status": untracked_status,
        "selected": selected_rows,
        "excluded": excluded_rows,
    }
    overall = "partial" if excluded_rows else "available"
    reason = "untracked_partial" if excluded_rows else None
    if isinstance(session_git_sha, str) and session_git_sha.strip():
        historical_match = bool(_same_commit(session_git_sha, info["head"]))
    else:
        historical_match = None
    limitations = [
        "快照来自 detach 时的当前仓库；只读执行 rev-parse/diff/status，未执行 git apply 或 reset。",
        "当前 HEAD 只作为快照基线；不重写历史，不补齐缺失提交。",
    ]
    if excluded_rows:
        limitations.append(
            f"{len(excluded_rows)} 个未跟踪文件未捕获（路径不安全、符号链接或超过限制）。"
        )
    document = {
        "schema_version": "agentpassport.runtime_git.v0",
        "status": overall,
        "captured_at": captured_at,
        "source": "current_repo",
        "origin": "current_repo_snapshot",
        "historical_match": bool(historical_match),
        "version_state": (
            "unknown" if historical_match is None else ("match" if historical_match else "mismatch")
        ),
        "session_git_sha": session_git_sha,
        "current_head": info["head"],
        "reason": reason,
        "detail": "当前仓库三层快照；补丁与未跟踪文件保持捕获时的原始字节。",
        "project_key": project_key,
        "repository": {
            "remote": info.get("remote"),
            "remote_normalized": info.get("remote_normalized"),
            "root_commit_sha": info.get("root_commit_sha"),
            "branch": info.get("branch"),
        },
        "baseline_commit": {
            "sha": info["head"],
            "branch": info.get("branch"),
        },
        "apply_order": ["staged", "unstaged", "untracked"],
        "snapshot_fingerprint": None,
        "layers": layers,
        "restore_protocol": {
            "reference": "tools/agenttransfer.py:apply_worktree_layers",
            "steps": [
                "git apply --index --binary --whitespace=nowarn staged.patch",
                "git apply --binary --whitespace=nowarn unstaged.patch",
                "按 untracked/<path> 写入捕获的新文件原始字节",
            ],
            "replayed": False,
            "note": "detach 只读取当前仓库；不执行 git apply，也不改动仓库。",
        },
        "limitations": limitations,
    }
    pc.write_json_atomic(git_dir / "baseline.json", document)
    files.append(RUNTIME_GIT_BASELINE)
    return {
        "status": overall,
        "source": "current_repo",
        "origin": "current_repo_snapshot",
        "historical_match": historical_match,
        "session_git_sha": session_git_sha,
        "current_head": info["head"],
        "reason": reason,
        "baseline_commit": info["head"],
        "snapshot_fingerprint": None,
        "layers": {
            "staged": layers["staged"]["status"],
            "unstaged": layers["unstaged"]["status"],
            "untracked": untracked_status,
        },
        "untracked_selected": len(selected_rows),
        "untracked_excluded": len(excluded_rows),
        "replayed": False,
        "files": sorted(files),
        "missing": [],
    }


def capture_environment(environ=None) -> dict:
    """Record environment variable names and set flags, never their values."""
    source = os.environ if environ is None else environ
    try:
        observed = {str(name) for name in source.keys() if str(name)}
    except AttributeError as exc:
        raise pc.PassportError("环境变量来源必须提供 keys()") from exc
    names = sorted(observed | set(ENV_NAME_HINTS))
    variables = [{"name": name, "set": name in observed} for name in names]
    return {
        "schema_version": "agentpassport.runtime_env.v0",
        "status": "names_only",
        "captured_at": pc.now_iso(),
        "source": "detach_process_environment",
        "value_policy": "names_and_set_flag_only",
        "values_stored": False,
        "names": names,
        "variables": variables,
        "variable_count": len(variables),
        "set_count": sum(1 for item in variables if item["set"]),
        "unset_count": sum(1 for item in variables if not item["set"]),
        "unavailable": [
            "完整环境变量值出于安全不保存",
            "环境是否与源 agent 会话时一致未知（取自 detach 进程）",
        ],
        "limitations": [
            "只枚举变量名与是否设置，未读取或写入任何变量值。",
            "不保证与源 agent 会话时的环境一致；不做自动重放。",
        ],
    }


def build_runtime_env(root: Path, environ=None) -> dict:
    document = capture_environment(environ)
    pc.write_json_atomic(Path(root) / RUNTIME_ENV_PATH, document)
    return {
        "status": document["status"],
        "path": RUNTIME_ENV_PATH,
        "source": document["source"],
        "variable_count": document["variable_count"],
        "set_count": document["set_count"],
        "values_stored": False,
        "value_policy": document["value_policy"],
        "files": [RUNTIME_ENV_PATH],
    }


def _dependency_summary(document: dict) -> dict:
    rows = document.get("files") or []
    return {
        "status": document["status"],
        "path": RUNTIME_DEPENDENCIES_PATH,
        "source": document.get("source"),
        "reason": document.get("reason"),
        "file_count": document.get("file_count", 0),
        "ecosystems": sorted(
            {row.get("ecosystem") for row in rows if row.get("ecosystem")}
        ),
        "excluded_count": len(document.get("excluded") or []),
        "total_bytes": document.get("total_bytes", 0),
        "installed": False,
        "resolved": False,
        "replayed": False,
        "files": [RUNTIME_DEPENDENCIES_PATH]
        + [row["stored_path"] for row in rows if row.get("stored_path")],
    }


def _dependency_document(
    *,
    status: str,
    source: str,
    reason: str | None,
    detail: str,
    files: list[dict] | None = None,
    excluded: list[dict] | None = None,
    total_bytes: int = 0,
) -> dict:
    return {
        "schema_version": "agentpassport.runtime_dependencies.v0",
        "status": status,
        "captured_at": pc.now_iso(),
        "source": source,
        "scope": "repo_root",
        "reason": reason,
        "detail": detail,
        "files": files or [],
        "excluded": excluded or [],
        "file_count": len(files or []),
        "total_bytes": total_bytes,
        "installed": False,
        "resolved": False,
        "replayed": False,
        "limitations": [
            "只记录仓库根目录依赖清单原文；未安装、未解析、未重放。",
            "不读取已安装包目录（node_modules、虚拟环境、site-packages 等）。",
        ],
    }


def build_runtime_dependencies(root: Path, repo: Path | str | None) -> dict:
    """Snapshot repo-root dependency manifests verbatim; never install or resolve."""
    root = Path(root)
    if repo is None:
        document = _dependency_document(
            status="unavailable",
            source="none",
            reason="repo_not_provided",
            detail="未提供仓库根目录；本次不扫描依赖清单。",
        )
    else:
        repo_path = Path(repo)
        if not repo_path.is_dir():
            document = _dependency_document(
                status="unavailable",
                source="none",
                reason="repo_missing",
                detail=f"仓库根目录不存在或不是目录: {repo_path}",
            )
        else:
            files: list[dict] = []
            excluded: list[dict] = []
            total_bytes = 0
            for name, ecosystem, kind in DEPENDENCY_FILE_CANDIDATES:
                source = repo_path / name
                if not source.exists():
                    continue
                if source.is_symlink() or not source.is_file():
                    excluded.append({"path": name, "reason": "symlink"})
                    continue
                size = source.stat().st_size
                if size > DEPENDENCY_MAX_FILE_BYTES:
                    excluded.append({"path": name, "reason": "file_too_large"})
                    continue
                if total_bytes + size > DEPENDENCY_MAX_TOTAL_BYTES:
                    excluded.append({"path": name, "reason": "total_size_limit"})
                    continue
                data = source.read_bytes()
                stored_path = f"{RUNTIME_DEPENDENCIES_FILES_DIR}/{name}"
                pc.write_atomic(pc.passport_path(root, stored_path), data)
                total_bytes += len(data)
                files.append(
                    {
                        "path": name,
                        "ecosystem": ecosystem,
                        "kind": kind,
                        "bytes": len(data),
                        "sha256": "sha256:" + pc.sha256_bytes(data),
                        "stored_path": stored_path,
                    }
                )
            if excluded:
                status = "partial"
                reason = "dependency_file_limits"
                detail = "部分依赖清单因符号链接或大小限制未捕获。"
            elif files:
                status = "available"
                reason = None
                detail = "仓库根目录依赖清单已按原始字节保存。"
            else:
                status = "missing"
                reason = "no_dependency_manifest_found"
                detail = "仓库根目录没有固定候选中的依赖清单/lockfile。"
            document = _dependency_document(
                status=status,
                source="repo_root_scan",
                reason=reason,
                detail=detail,
                files=files,
                excluded=excluded,
                total_bytes=total_bytes,
            )
    pc.write_json_atomic(root / RUNTIME_DEPENDENCIES_PATH, document)
    return _dependency_summary(document)


def _unavailable_runtime_document(
    kind: str,
    reason: str,
    detail: str,
    limitations: list[str],
    extra: dict | None = None,
) -> dict:
    document = {
        "schema_version": f"agentpassport.runtime_{kind}.v0",
        "status": "unavailable",
        "captured_at": pc.now_iso(),
        "reason": reason,
        "detail": detail,
        "items": [],
        "limitations": limitations,
    }
    if extra:
        document.update(extra)
    return document


def write_runtime(
    root: Path,
    *,
    source_kind: str,
    loaded: dict | None = None,
    environ=None,
    git_capture: dict | None = None,
    repo: Path | str | None = None,
) -> dict:
    """Write the runtime facts for a passport; no replay and no execution."""
    git = (
        git_capture
        if git_capture is not None
        else build_runtime_git(root, source_kind=source_kind, loaded=loaded)
    )
    env = build_runtime_env(root, environ)
    dependencies = build_runtime_dependencies(root, repo)

    processes = _unavailable_runtime_document(
        "processes",
        "no_verified_process_source",
        "来源没有提供可核验的运行中进程清单；不读取宿主进程，也不伪造 PID。",
        ["attach 前不重放进程。", "不推断命令行、工作目录或启动时间。"],
        {"replayed": False},
    )
    open_files = _unavailable_runtime_document(
        "open_files",
        "no_verified_open_file_source",
        "来源没有提供可核验的打开文件清单；不扫描用户文件句柄。",
        ["attach 前不恢复打开文件。", "不猜测路径或文件描述符。"],
    )
    terminal = _unavailable_runtime_document(
        "terminal",
        "no_verified_terminal_source",
        "来源没有提供可核验的终端会话或历史；不自动执行任何命令。",
        ["attach 前不重放终端命令。", "不伪造历史命令或退出码。"],
        {"commands_executed": False, "commands_replayed": False},
    )
    documents = (
        (RUNTIME_PROCESSES_PATH, processes),
        (RUNTIME_OPEN_FILES_PATH, open_files),
        (RUNTIME_TERMINAL_PATH, terminal),
    )
    for relative, document in documents:
        pc.write_json_atomic(Path(root) / relative, document)

    return {
        "git": git,
        "env": env,
        "dependencies": dependencies,
        "processes": {"status": "unavailable", "path": RUNTIME_PROCESSES_PATH},
        "open_files": {"status": "unavailable", "path": RUNTIME_OPEN_FILES_PATH},
        "terminal": {
            "status": "unavailable",
            "path": RUNTIME_TERMINAL_PATH,
            "commands_executed": False,
            "commands_replayed": False,
        },
        "files": sorted(
            git["files"]
            + env["files"]
            + dependencies["files"]
            + [RUNTIME_PROCESSES_PATH, RUNTIME_OPEN_FILES_PATH, RUNTIME_TERMINAL_PATH]
        ),
    }


def runtime_report(root: Path, fidelity: dict) -> dict:
    """Summarize runtime facts for inspect/detach without reading env values."""
    git_doc = _read_runtime_document(root, RUNTIME_GIT_BASELINE) or {}
    env_doc = _read_runtime_document(root, RUNTIME_ENV_PATH) or {}
    process_doc = _read_runtime_document(root, RUNTIME_PROCESSES_PATH) or {}
    open_doc = _read_runtime_document(root, RUNTIME_OPEN_FILES_PATH) or {}
    terminal_doc = _read_runtime_document(root, RUNTIME_TERMINAL_PATH) or {}
    dependency_doc = _read_runtime_document(root, RUNTIME_DEPENDENCIES_PATH) or {}
    dependency_rows = dependency_doc.get("files") or []
    layer_docs = git_doc.get("layers") or {}
    layers = {
        name: (layer_docs.get(name) or {}).get("status") or "unavailable"
        for name in ("staged", "unstaged", "untracked")
    }
    untracked = (layer_docs.get("untracked") or {}).get("selected") or []
    return {
        "git": {
            "fidelity": fidelity["runtime_git"],
            "status": git_doc.get("status") or "unavailable",
            "source": git_doc.get("source"),
            "origin": git_doc.get("origin"),
            "historical_match": git_doc.get("historical_match"),
            "session_git_sha": git_doc.get("session_git_sha"),
            "current_head": git_doc.get("current_head"),
            "captured_at": git_doc.get("captured_at"),
            "reason": git_doc.get("reason"),
            "baseline_commit": (git_doc.get("baseline_commit") or {}).get("sha"),
            "snapshot_fingerprint": git_doc.get("snapshot_fingerprint"),
            "layers": layers,
            "untracked_selected": len(untracked),
            "untracked_excluded": len(
                (layer_docs.get("untracked") or {}).get("excluded") or []
            ),
            "replayed": bool((git_doc.get("restore_protocol") or {}).get("replayed")),
        },
        "env": {
            "fidelity": fidelity["runtime_env"],
            "status": env_doc.get("status") or "unavailable",
            "source": env_doc.get("source"),
            "variable_count": env_doc.get("variable_count", 0),
            "set_count": env_doc.get("set_count", 0),
            "values_stored": bool(env_doc.get("values_stored", False)),
            "value_policy": env_doc.get("value_policy"),
        },
        "dependencies": {
            "status": dependency_doc.get("status") or "unavailable",
            "source": dependency_doc.get("source"),
            "reason": dependency_doc.get("reason"),
            "file_count": dependency_doc.get("file_count", len(dependency_rows)),
            "ecosystems": sorted(
                {
                    row.get("ecosystem")
                    for row in dependency_rows
                    if row.get("ecosystem")
                }
            ),
            "excluded_count": len(dependency_doc.get("excluded") or []),
            "total_bytes": dependency_doc.get("total_bytes", 0),
            "installed": bool(dependency_doc.get("installed", False)),
            "resolved": bool(dependency_doc.get("resolved", False)),
            "replayed": bool(dependency_doc.get("replayed", False)),
        },
        "processes": {
            "status": process_doc.get("status") or "unavailable",
            "replayed": bool(process_doc.get("replayed", False)),
        },
        "open_files": {
            "status": open_doc.get("status") or "unavailable",
        },
        "terminal": {
            "status": terminal_doc.get("status") or "unavailable",
            "commands_executed": bool(terminal_doc.get("commands_executed", False)),
            "commands_replayed": bool(terminal_doc.get("commands_replayed", False)),
        },
    }


def _runtime_warnings(runtime: dict) -> list[str]:
    warnings = []
    status = runtime["git"]["status"]
    if status == "partial":
        warnings.append("runtime_git_materials_partial")
    elif status == "unavailable":
        warnings.append("runtime_git_materials_unavailable")
    if runtime["git"]["replayed"]:
        warnings.append("runtime_git_replayed")
    if (
        runtime["git"].get("origin") == "current_repo_snapshot"
        and not runtime["git"].get("historical_match")
    ):
        warnings.append("git_historical_match_false")
    dependencies = runtime.get("dependencies") or {}
    if dependencies.get("status") == "unavailable":
        warnings.append("runtime_dependencies_unavailable")
    elif dependencies.get("status") == "missing":
        warnings.append("runtime_dependencies_missing")
    elif dependencies.get("status") == "partial":
        warnings.append("runtime_dependencies_partial")
    for key, label in (
        ("processes", "runtime_processes_unavailable"),
        ("open_files", "runtime_open_files_unavailable"),
        ("terminal", "runtime_terminal_unavailable"),
    ):
        if runtime[key]["status"] == "unavailable":
            warnings.append(label)
    if runtime["terminal"]["commands_executed"] or runtime["terminal"]["commands_replayed"]:
        warnings.append("runtime_terminal_executed")
    if runtime["env"]["values_stored"]:
        warnings.append("runtime_env_values_stored")
    return warnings


# ---------------------------------------------------------------------------
# Memory and policy (S5)
# ---------------------------------------------------------------------------


def _normalized_rule_counts(value) -> dict:
    if not isinstance(value, dict):
        value = {}
    counts = {}
    for status in RULE_STATUSES:
        try:
            counts[status] = int(value.get(status, 0))
        except (TypeError, ValueError):
            counts[status] = 0
    return counts


def _rule_counts(rules: list[dict]) -> dict:
    counts = {status: 0 for status in RULE_STATUSES}
    for rule in rules:
        status = rule.get("status")
        if status in counts:
            counts[status] += 1
    return counts


def build_memory_task(handoff: dict, source: str = "legacy_handoff") -> dict:
    task = handoff["current_task"]
    return {
        "schema_version": "agentpassport.memory_task.v0",
        "status": "available",
        "source": source,
        "handoff_id": handoff["handoff_id"],
        "task": task,
        "counts": {
            "completed": len(task.get("completed") or []),
            "remaining": len(task.get("remaining") or []),
            "allowed_paths": len(task.get("allowed_paths") or []),
            "frozen_tests": len(task.get("frozen_tests") or []),
            "open_questions": len(task.get("open_questions") or []),
        },
        "render_ref": "project/handoff.md",
        "unavailable": [],
    }


def build_memory_decisions(handoff: dict, source: str = "legacy_handoff") -> dict:
    rules = handoff["rules"]
    return {
        "schema_version": "agentpassport.memory_decisions.v0",
        "status": "available",
        "source": source,
        "handoff_id": handoff["handoff_id"],
        "rules": rules,
        "rule_count": len(rules),
        "counts": _rule_counts(rules),
        "policy_ref": POLICY_RULES_PATH,
        "unavailable": [],
    }


def build_memory_evidence(handoff: dict, source: str = "legacy_handoff") -> dict:
    sources = {
        source["source_id"]: source
        for source in handoff["source_and_scope"]["sources"]
    }
    evidence = []
    index = {}
    limitations = []
    total_refs = 0
    for rule in handoff["rules"]:
        for ref in rule["evidence_refs"]:
            total_refs += 1
            evidence_id = ref["evidence_id"]
            existing = index.get(evidence_id)
            if existing is None:
                source_doc = sources.get(ref["source_id"])
                entry = dict(ref)
                entry["rule_ids"] = [rule["rule_id"]]
                entry["source"] = (
                    {
                        "source_id": source_doc["source_id"],
                        "tool": source_doc["tool"],
                        "product": source_doc["product"],
                        "version": source_doc["version"],
                    }
                    if source_doc
                    else None
                )
                if source_doc is None:
                    limitations.append(
                        f"证据 {evidence_id} 引用了不存在的来源 {ref['source_id']}"
                    )
                index[evidence_id] = entry
                evidence.append(entry)
                continue
            if rule["rule_id"] not in existing["rule_ids"]:
                existing["rule_ids"].append(rule["rule_id"])
            if any(
                existing.get(key) != ref.get(key)
                for key in ("source_id", "session_id", "message_id", "quote", "text_span")
            ):
                limitations.append(
                    f"证据 {evidence_id} 在多个规则中字段不一致；保留首次出现。"
                )
    return {
        "schema_version": "agentpassport.memory_evidence.v0",
        "status": "available",
        "source": source,
        "handoff_id": handoff["handoff_id"],
        "evidence": evidence,
        "counts": {"evidence_ids": len(evidence), "rule_refs": total_refs},
        "render_ref": "project/evidence.md",
        "limitations": limitations,
        "unavailable": [],
    }


def _rule_status_label(rule: dict) -> str:
    status = rule["status"]
    if status == "superseded":
        return f"superseded（由 {rule['superseded_by_rule_id']} 取代，不得重新启用）"
    if status == "abandoned":
        return "abandoned（已放弃，不得重新启用）"
    if status == "unresolved":
        return "unresolved（未决，不得自行推断）"
    return status


def render_policy_rules_md(handoff: dict, counts: dict) -> str:
    lines = [
        "# 规则投影",
        "",
        f"- handoff_id：`{handoff['handoff_id']}`",
        f"- 规则数：{len(handoff['rules'])}（active {counts['active']}，"
        f"superseded {counts['superseded']}，abandoned {counts['abandoned']}，"
        f"unresolved {counts['unresolved']}）",
        "- 本文件只是规则投影；判定仍由现有 guard.py 执行。",
        "",
    ]
    for rule in handoff["rules"]:
        lines += [
            f"## {rule['rule_id']} · {rule['topic']}",
            "",
            f"- 状态：{_rule_status_label(rule)}",
            f"- 规则：{rule['statement']}",
        ]
        if rule.get("rationale"):
            lines.append(f"- 理由：{rule['rationale']}")
        if rule["status"] == "superseded":
            lines.append(f"- 由：`{rule['superseded_by_rule_id']}` 取代")
            if rule.get("superseded_note"):
                lines.append(f"- 取代说明：{rule['superseded_note']}")
        lines.append(
            "- 证据："
            + ", ".join(ref["evidence_id"] for ref in rule["evidence_refs"])
        )
        annotation = rule.get("annotation")
        if annotation:
            lines.append(
                f"- 标注：{annotation.get('method')} / "
                f"{annotation.get('annotator')} / {annotation.get('annotated_at')}"
            )
        lines.append("")
    return "\n".join(lines)


def _unavailable_memory_document(
    kind: str,
    source: str,
    reason: str,
    detail: str,
    status: str = "unavailable",
) -> dict:
    document = {
        "schema_version": f"agentpassport.memory_{kind}.v0",
        "status": status,
        "source": source,
        "reason": reason,
        "detail": detail,
        "unavailable": [detail],
        "limitations": ["不根据会话消息推断任务、规则或证据。"],
    }
    if kind == "task":
        document["task"] = None
        document["counts"] = {
            "completed": 0,
            "remaining": 0,
            "allowed_paths": 0,
            "frozen_tests": 0,
            "open_questions": 0,
        }
    elif kind == "decisions":
        document["rules"] = []
        document["rule_count"] = 0
        document["counts"] = {status: 0 for status in RULE_STATUSES}
    elif kind == "evidence":
        document["evidence"] = []
        document["counts"] = {"evidence_ids": 0, "rule_refs": 0}
    return document


def _compile_policy_guard(handoff: dict, handoff_bytes: bytes) -> dict:
    """Reuse guard.py's compiler; never re-implement its checks."""
    try:
        import guard as guard_tool

        guard_doc = guard_tool.compile_guard(
            handoff, pc.sha256_bytes(handoff_bytes)
        )
        return {
            "status": "compiled",
            "reason": None,
            "detail": None,
            "guard_doc": guard_doc,
            "guard_md": guard_tool.render_guard_md(guard_doc, handoff),
        }
    except Exception as exc:  # noqa: BLE001 - record, never change guard judgment
        return {
            "status": "unavailable",
            "reason": "guard_compile_failed",
            "detail": str(exc),
            "guard_doc": None,
            "guard_md": None,
        }


def write_memory_policy(
    out: Path,
    *,
    source_kind: str,
    loaded: dict | None = None,
    overlay_loaded: dict | None = None,
    compile_guard: bool = True,
    disk_only: bool = False,
    decisions_missing_reason: str | None = None,
    decisions_missing_detail: str | None = None,
) -> dict:
    """Write memory/ and policy/ projections; guard judgment stays in guard.py."""
    out = Path(out)
    source = (
        "legacy_handoff"
        if source_kind == "legacy"
        else f"{source_kind}_session_store"
    )
    handoff_bytes = None
    overlay_summary = None
    if source_kind in ("codex", "claude", "trae", "antigravity", "cursor") and overlay_loaded is not None:
        handoff = overlay_loaded["handoff"]
        handoff_bytes = overlay_loaded["handoff_bytes"]
        source = "overlay_handoff"
        counts = _rule_counts(handoff["rules"])
        task_doc = build_memory_task(handoff, source=source)
        decisions_doc = build_memory_decisions(handoff, source=source)
        if disk_only:
            decisions_doc = _unavailable_memory_document(
                "decisions",
                source,
                "disk_only_no_conversation",
                "显式选择只取磁盘侧；不从会话推断决策。",
                status="missing",
            )
        evidence_doc = build_memory_evidence(handoff, source=source)
        rules_doc = {
            "schema_version": "agentpassport.policy_rules.v0",
            "status": "available",
            "source": source,
            "handoff_id": handoff["handoff_id"],
            "rules": handoff["rules"],
            "rule_count": len(handoff["rules"]),
            "counts": counts,
            "render_ref": POLICY_RULES_MD_PATH,
            "note": "规则投影来自 overlay；判定仍由现有 guard.py 执行。",
        }
        rules_md = render_policy_rules_md(handoff, counts)
        if compile_guard:
            guard_result = _compile_policy_guard(handoff, handoff_bytes)
        else:
            guard_result = {
                "status": "unavailable",
                "reason": "guard_compile_disabled",
                "detail": "--compile-guard 被显式关闭；未编译 guard。",
                "guard_doc": None,
                "guard_md": None,
            }
        policy_status = (
            "overlay" if guard_result["status"] == "compiled" else "partial"
        )
    elif source_kind == "legacy" and loaded is not None:
        handoff = loaded["handoff"]
        handoff_bytes = loaded["handoff_bytes"]
        counts = _rule_counts(handoff["rules"])
        task_doc = build_memory_task(handoff)
        decisions_doc = build_memory_decisions(handoff)
        if disk_only:
            decisions_doc = _unavailable_memory_document(
                "decisions",
                source,
                "disk_only_no_conversation",
                "显式选择只取磁盘侧；不从会话推断决策。",
                status="missing",
            )
        evidence_doc = build_memory_evidence(handoff)
        rules_doc = {
            "schema_version": "agentpassport.policy_rules.v0",
            "status": "available",
            "source": source,
            "handoff_id": handoff["handoff_id"],
            "rules": handoff["rules"],
            "rule_count": len(handoff["rules"]),
            "counts": counts,
            "render_ref": POLICY_RULES_MD_PATH,
            "note": "规则投影；判定仍由现有 guard.py 执行。",
        }
        rules_md = render_policy_rules_md(handoff, counts)
        guard_result = _compile_policy_guard(handoff, handoff_bytes)
        policy_status = rules_doc["status"]
    else:
        counts = {status: 0 for status in RULE_STATUSES}
        task_doc = _unavailable_memory_document(
            "task",
            source,
            "source_has_no_task_store",
            "来源没有任务仓库；不根据会话消息推断任务。",
        )
        decisions_doc = _unavailable_memory_document(
            "decisions",
            source,
            "source_has_no_rule_store",
            "来源没有规则仓库；不根据会话消息推断规则。",
        )
        if disk_only:
            decisions_doc = _unavailable_memory_document(
                "decisions",
                source,
                "disk_only_no_conversation",
                "显式选择只取磁盘侧；不从会话推断决策。",
                status="missing",
            )
        elif decisions_missing_reason:
            decisions_doc = _unavailable_memory_document(
                "decisions",
                source,
                decisions_missing_reason,
                decisions_missing_detail or "没有可核验的决策来源。",
                status="missing",
            )
        evidence_doc = _unavailable_memory_document(
            "evidence",
            source,
            "source_has_no_evidence_store",
            "来源没有证据仓库；不根据会话消息推断证据。",
        )
        rules_doc = {
            "schema_version": "agentpassport.policy_rules.v0",
            "status": "unavailable",
            "source": source,
            "reason": "source_has_no_rules",
            "detail": "来源没有可核验的规则；不根据消息推断规则。",
            "rules": [],
            "rule_count": 0,
            "counts": counts,
            "unavailable": ["规则来源不可用"],
        }
        rules_md = "# 规则投影\n\n来源没有可核验的规则；不根据消息推断规则。\n"
        guard_result = {
            "status": "unavailable",
            "reason": "source_has_no_guard",
            "detail": "来源没有守卫材料；未编译、未执行。",
            "guard_doc": None,
            "guard_md": None,
        }
        policy_status = rules_doc["status"]

    files = []
    documents = (
        (MEMORY_TASK_PATH, task_doc),
        (MEMORY_DECISIONS_PATH, decisions_doc),
        (MEMORY_EVIDENCE_PATH, evidence_doc),
        (POLICY_RULES_PATH, rules_doc),
    )
    for relative, document in documents:
        pc.write_json_atomic(out / relative, document)
        files.append(relative)
    pc.write_text_atomic(out / POLICY_RULES_MD_PATH, rules_md)
    files.append(POLICY_RULES_MD_PATH)

    if guard_result["status"] == "compiled":
        pc.write_json_atomic(out / POLICY_GUARD_PATH, guard_result["guard_doc"])
        pc.write_text_atomic(out / POLICY_GUARD_MD_PATH, guard_result["guard_md"])
        guard_files = [POLICY_GUARD_PATH, POLICY_GUARD_MD_PATH]
        guard_summary = {
            "guard_status": "compiled",
            "guard_path": POLICY_GUARD_PATH,
            "guard_md_path": POLICY_GUARD_MD_PATH,
            "guard_unavailable_path": None,
            "guard_reason": None,
        }
    else:
        unavailable_doc = {
            "schema_version": "agentpassport.policy_guard.v0",
            "status": "unavailable",
            "source": source,
            "reason": guard_result["reason"],
            "detail": guard_result["detail"],
            "handoff_id": rules_doc.get("handoff_id"),
            "handoff_sha256": (
                "sha256:" + pc.sha256_bytes(handoff_bytes)
                if handoff_bytes is not None
                else None
            ),
            "items": [],
            "limitations": [
                "不改变现有 guard.py 的判定；本文件只记录未编译事实。"
            ],
        }
        pc.write_json_atomic(out / POLICY_GUARD_UNAVAILABLE_PATH, unavailable_doc)
        guard_files = [POLICY_GUARD_UNAVAILABLE_PATH]
        guard_summary = {
            "guard_status": "unavailable",
            "guard_path": None,
            "guard_md_path": None,
            "guard_unavailable_path": POLICY_GUARD_UNAVAILABLE_PATH,
            "guard_reason": guard_result["reason"],
        }
    files += guard_files

    if source_kind in ("codex", "claude", "trae", "antigravity", "cursor") and overlay_loaded is not None:
        guard_compiled = guard_result["status"] == "compiled"
        merged = ["task", "decisions", "evidence", "rules"]
        if guard_compiled:
            merged.append("guard")
        overlay_summary = {
            "merged": merged,
            "policy_status": policy_status,
            "guard": {
                "compiled": guard_compiled,
                "check_count": (
                    len((guard_result.get("guard_doc") or {}).get("checks") or [])
                    if guard_compiled
                    else 0
                ),
                "error": None if guard_compiled else guard_result["reason"],
            },
        }

    memory_summary = {
        "source": source,
        "task": {
            "status": task_doc["status"],
            "path": MEMORY_TASK_PATH,
            "task_status": (task_doc.get("task") or {}).get("status"),
        },
        "decisions": {
            "status": decisions_doc["status"],
            "path": MEMORY_DECISIONS_PATH,
            "rule_count": decisions_doc.get("rule_count", 0),
            "rule_counts": counts,
        },
        "evidence": {
            "status": evidence_doc["status"],
            "path": MEMORY_EVIDENCE_PATH,
            "evidence_count": (evidence_doc.get("counts") or {}).get(
                "evidence_ids", 0
            ),
        },
        "rule_counts": counts,
        "files": sorted(
            [MEMORY_TASK_PATH, MEMORY_DECISIONS_PATH, MEMORY_EVIDENCE_PATH]
        ),
    }
    policy_summary = {
        "status": policy_status,
        "source": source,
        "rules_path": POLICY_RULES_PATH,
        "rules_md_path": POLICY_RULES_MD_PATH,
        **guard_summary,
        "files": sorted([POLICY_RULES_PATH, POLICY_RULES_MD_PATH] + guard_files),
    }
    return {
        "memory": memory_summary,
        "policy": policy_summary,
        "rule_counts": counts,
        "overlay": overlay_summary,
        "files": sorted(memory_summary["files"] + policy_summary["files"]),
    }


def memory_policy_report(root: Path) -> dict:
    """Summarize memory/policy for inspect; missing files are unavailable."""
    task_doc = _read_runtime_document(root, MEMORY_TASK_PATH) or {}
    decisions_doc = _read_runtime_document(root, MEMORY_DECISIONS_PATH) or {}
    evidence_doc = _read_runtime_document(root, MEMORY_EVIDENCE_PATH) or {}
    rules_doc = _read_runtime_document(root, POLICY_RULES_PATH) or {}
    guard_doc = _read_runtime_document(root, POLICY_GUARD_PATH) or {}
    guard_unavailable_doc = (
        _read_runtime_document(root, POLICY_GUARD_UNAVAILABLE_PATH) or {}
    )
    counts = _normalized_rule_counts(
        decisions_doc.get("counts") or rules_doc.get("counts")
    )
    guard_status = "compiled" if guard_doc else "unavailable"
    memory_summary = {
        "task": {
            "status": task_doc.get("status") or "unavailable",
            "path": MEMORY_TASK_PATH,
            "task_status": (task_doc.get("task") or {}).get("status"),
        },
        "decisions": {
            "status": decisions_doc.get("status") or "unavailable",
            "path": MEMORY_DECISIONS_PATH,
            "rule_count": decisions_doc.get("rule_count", 0),
            "rule_counts": counts,
        },
        "evidence": {
            "status": evidence_doc.get("status") or "unavailable",
            "path": MEMORY_EVIDENCE_PATH,
            "evidence_count": (evidence_doc.get("counts") or {}).get(
                "evidence_ids", 0
            ),
        },
        "rule_counts": counts,
    }
    policy_summary = {
        "status": rules_doc.get("status") or "unavailable",
        "rules_path": POLICY_RULES_PATH,
        "rules_md_path": POLICY_RULES_MD_PATH,
        "guard_status": guard_status,
        "guard_path": POLICY_GUARD_PATH if guard_doc else None,
        "guard_md_path": (
            POLICY_GUARD_MD_PATH
            if guard_doc and (Path(root) / POLICY_GUARD_MD_PATH).is_file()
            else None
        ),
        "guard_unavailable_path": (
            None if guard_doc else POLICY_GUARD_UNAVAILABLE_PATH
        ),
        "guard_reason": (
            None if guard_doc else guard_unavailable_doc.get("reason")
        ),
    }
    return {
        "memory": memory_summary,
        "policy": policy_summary,
        "rule_counts": counts,
    }


def _memory_policy_warnings(summary: dict) -> list[str]:
    warnings = []
    for key in ("task", "decisions", "evidence"):
        if summary["memory"][key]["status"] == "unavailable":
            warnings.append(f"memory_{key}_unavailable")
    if summary["policy"]["status"] == "unavailable":
        warnings.append("policy_rules_unavailable")
    if summary["policy"]["guard_status"] != "compiled":
        warnings.append("policy_guard_unavailable")
    if summary["rule_counts"]["unresolved"]:
        warnings.append("rules_unresolved_present")
    return warnings


# ---------------------------------------------------------------------------
# Attach (S6): generic context and trae_workspace only
# ---------------------------------------------------------------------------


def _model_name_key(value) -> str:
    return str(value or "").strip().lower()


def _model_block(model: dict | None) -> dict:
    model = model or {}
    name = model.get("name") or "unknown"
    known = bool(model.get("known")) and _model_name_key(name) not in ("", "unknown")
    return {
        "provider": model.get("provider") or "unknown",
        "name": name,
        "known": known,
        "source": "passport",
    }


def _resolve_target_model(
    source_model: dict | None,
    target_model_name: str | None,
    target_model_provider: str | None,
) -> tuple[bool, dict, dict]:
    source = _model_block(source_model)
    if target_model_name and _model_name_key(target_model_name) != "unknown":
        target = {
            "provider": target_model_provider or "unknown",
            "name": target_model_name,
            "known": True,
            "source": "cli",
        }
    else:
        target = {
            "provider": "unknown",
            "name": "unknown",
            "known": False,
            "source": "unknown",
        }
    same = False
    if source["known"] and target["known"]:
        same = _model_name_key(source["name"]) == _model_name_key(target["name"])
        if (
            same
            and _model_name_key(source["provider"]) not in ("", "unknown")
            and _model_name_key(target["provider"]) not in ("", "unknown")
        ):
            same = _model_name_key(source["provider"]) == _model_name_key(
                target["provider"]
            )
    return same, source, target


def _identity_continuity(agent: dict) -> str:
    source = agent.get("identity_source")
    if source == "source":
        return "declared"
    if source == "legacy_unknown":
        return "legacy_unknown"
    return "unknown"


def _attach_warnings(
    inspect_report: dict,
    *,
    target: str,
    same_model: bool,
    source_model: dict,
    target_model: dict,
    identity: dict | None = None,
    open_result: dict | None = None,
) -> list[str]:
    warnings = list(inspect_report.get("warnings") or [])
    if target == "codex_thread":
        warnings.append("native_session_not_resumed")
        warnings.append("new_native_thread_only")
    else:
        warnings.append("native_session_not_created")
        warnings.append(
            "workspace_only_attach"
            if target in (
                "trae_workspace",
                "claude_workspace",
                "cursor_workspace",
                "antigravity_workspace",
            )
            else "generic_context_only"
        )
    if not source_model.get("known"):
        warnings.append("source_model_unknown")
    if not target_model.get("known"):
        warnings.append("target_model_unknown")
    if source_model.get("known") and target_model.get("known") and not same_model:
        warnings.append("model_mismatch")
    if identity and identity.get("remote_match") is False:
        warnings.append("remote_mismatch")
    if open_result and open_result.get("requested") and not open_result.get("opened"):
        if target == "trae_workspace":
            warnings.append("trae_open_failed")
        elif target == "cursor_workspace":
            warnings.append("cursor_open_failed")
        elif target == "antigravity_workspace":
            warnings.append("antigravity_open_failed")
    return list(dict.fromkeys(warnings))


def _attach_layers(inspect_report: dict) -> dict:
    """Report layers for attach; a captured repo overrides the fidelity summary."""
    layers = dict(inspect_report.get("layers") or {})
    git = (inspect_report.get("runtime") or {}).get("git") or {}
    if git.get("origin") == "current_repo_snapshot":
        layers["runtime_git"] = "current_repo_snapshot"
    return layers


def _attach_id(manifest: dict, target: str, attached_at: str) -> str:
    seed = f"{manifest.get('passport_id', '')}|{target}|{attached_at}".encode("utf-8")
    return "attach-" + pc.sha256_bytes(seed)[:12]


def _prepare_generic_output(out: Path) -> Path:
    out = Path(out)
    if out.exists():
        if not out.is_dir():
            raise AttachError("output_not_directory", f"输出路径不是目录: {out}")
        if any(out.iterdir()):
            raise AttachError(
                "output_not_empty",
                "generic 输出目录非空；为避免覆盖已有内容，拒绝 attach。",
                {"out": str(out)},
            )
        return out
    try:
        out.mkdir(parents=True)
    except OSError as exc:
        raise AttachError("output_unwritable", f"无法创建输出目录: {out}", {"detail": str(exc)}) from exc
    return out


def _truncate_text(value, limit: int) -> str:
    text = str(value or "").replace("\r\n", "\n").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def build_session_summary_md(passport: Path, manifest: dict) -> str:
    turns = pc.read_jsonl(Path(passport) / pc.TURNS_PATH)
    message_count = sum(1 for turn in turns if not turn.get("tool_calls"))
    calls = [
        call
        for turn in turns
        for call in (turn.get("tool_calls") or [])
    ]
    roles: dict[str, int] = {}
    call_names: dict[str, int] = {}
    call_statuses: dict[str, int] = {}
    for turn in turns:
        role = str(turn.get("role") or "unknown")
        roles[role] = roles.get(role, 0) + 1
    for call in calls:
        name = str(call.get("name") or "unknown")
        status = str(call.get("status") or "unknown")
        call_names[name] = call_names.get(name, 0) + 1
        call_statuses[status] = call_statuses.get(status, 0) + 1

    lines = [
        "# 会话摘要",
        "",
        f"- turn 数：{len(turns)}",
        f"- 消息数：{message_count}",
        f"- 工具调用数：{len(calls)}",
        f"- 角色分布：{', '.join(f'{key}={value}' for key, value in sorted(roles.items())) or '无'}",
    ]
    if any(turn.get("source") == pp.TURN_SOURCE for turn in turns):
        lines.append(
            "- 归属：manual_paste（unverified）；角色、消息时间与项目归属未核验。"
        )
    lines.append("")
    if not turns:
        lines += ["没有可读 turn；只能说明本 Passport 没有 turn。", ""]
        return "\n".join(lines)

    if calls:
        lines += [
            "## 工具调用",
            "",
            "- 名称：" + ", ".join(f"`{key}` {value}" for key, value in sorted(call_names.items())),
            "- 状态：" + ", ".join(f"`{key}` {value}" for key, value in sorted(call_statuses.items())),
            "",
        ]
    else:
        lines += ["## 工具调用", "", "没有工具调用记录；不要把它当成完整会话。", ""]

    lines += ["## 最近 turn", ""]
    for turn in turns[-8:]:
        lines += [
            f"### {turn.get('turn_id')} · {turn.get('role')} · {turn.get('created_at')}",
            "",
            _truncate_text(turn.get("content"), 400) or "（无文本）",
            "",
        ]
        for call in turn.get("tool_calls") or []:
            exit_code = call.get("exit_code")
            lines.append(
                f"- 工具 `{call.get('name')}` / {call.get('status')}"
                + (f" / exit={exit_code}" if exit_code is not None else "")
            )
        lines.append("")
    return "\n".join(lines)


def build_runtime_readme_md(passport: Path, inspect_report: dict, target: str) -> str:
    runtime = inspect_report["runtime"]
    git = runtime["git"]
    env = runtime["env"]
    lines = [
        "# Runtime",
        "",
        f"- Git fidelity：`{git['fidelity']}`",
        f"- Git 材料状态：`{git['status']}`",
        f"- baseline：`{git.get('baseline_commit') or 'unavailable'}`",
        "- Git 层："
        + "，".join(f"{key}={value}" for key, value in git["layers"].items()),
        f"- 环境变量 fidelity：`{env['fidelity']}`",
        f"- 环境变量来源：`{env.get('source') or 'unavailable'}`",
        f"- 环境变量值已保存：`{str(env['values_stored']).lower()}`",
        "- 运行时依赖：status=`{status}`，文件数={count}，生态={ecosystems}，"
        "只记录清单原文，未安装/未解析/未重放".format(
            status=(runtime.get("dependencies") or {}).get("status", "unavailable"),
            count=(runtime.get("dependencies") or {}).get("file_count", 0),
            ecosystems="、".join(
                (runtime.get("dependencies") or {}).get("ecosystems") or []
            )
            or "无",
        ),
        "- 依赖清单目录：`runtime/dependencies/files/`（attach 时随材料复制）",
        f"- 进程：`{runtime['processes']['status']}`；"
        f"打开文件：`{runtime['open_files']['status']}`；"
        f"终端：`{runtime['terminal']['status']}`",
        "",
        "## 边界",
        "",
        "- 环境变量只记录名称和是否设置，没有保存任何值。",
        "- 进程、打开文件、终端不可见；attach 不重放进程，也不执行终端命令。",
    ]
    if target == "generic":
        lines.append("- generic attach 只生成上下文，不应用 Git 补丁，也不创建工作区。")
    else:
        lines.append("- trae_workspace attach 复用隔离 worktree/apply 恢复 Git 现场。")
    lines.append(f"- Git 材料目录：`{(Path(passport) / RUNTIME_GIT_DIR).as_posix()}`")
    return "\n".join(lines) + "\n"


def build_agent_context_md(
    passport: Path,
    report: dict,
    inspect_report: dict,
    agent: dict,
    manifest: dict,
    task_doc: dict,
    decisions_doc: dict,
) -> str:
    fidelity = manifest["fidelity"]
    runtime = inspect_report["runtime"]
    turns = pc.read_jsonl(Path(passport) / pc.TURNS_PATH)
    tool_call_count = sum(len(turn.get("tool_calls") or []) for turn in turns)
    counts = inspect_report["rule_counts"]
    task = task_doc.get("task") or {}
    rules = decisions_doc.get("rules") or []
    active_rules = [rule for rule in rules if rule.get("status") == "active"]

    lines = [
        "# Agent Context",
        "",
        f"- agent_id：`{agent.get('agent_id')}`",
        f"- display_name：{agent.get('display_name')}",
        f"- identity_source：`{agent.get('identity_source')}`",
        f"- source_kind：`{manifest.get('source', {}).get('kind')}`",
        f"- target：`{report['target']}`",
        f"- native_session：`{str(report['native_session']).lower()}`",
        f"- workspace_only：`{str(report['workspace_only']).lower()}`",
        f"- same_model：`{str(report['same_model']).lower()}`",
        f"- identity_continuity：`{report['identity_continuity']}`",
        f"- passport：`{Path(passport).as_posix()}`",
        f"- attached_at：{report['attached_at']}",
        "",
        "这是 generic 上下文；没有创建聊天会话，也没有创建工作区。",
        "",
        "## 保真度",
        "",
        "| 字段 | 值 |",
        "| --- | --- |",
    ]
    for key in (
        "identity",
        "messages",
        "tool_calls",
        "runtime_git",
        "runtime_env",
        "system_prompt",
        "model",
    ):
        lines.append(f"| {key} | {fidelity.get(key)} |")

    lines += ["", "## 任务", ""]
    if task_doc.get("status") == "available" and task:
        lines += [
            f"- 标题：{task.get('title')}",
            f"- 状态：{task.get('status')}",
            f"- 已完成：{len(task.get('completed') or [])} 项",
            f"- 剩余：{len(task.get('remaining') or [])} 项",
            f"- 允许路径：{', '.join(task.get('allowed_paths') or []) or '（无）'}",
            f"- 冻结测试：{', '.join(task.get('frozen_tests') or []) or '（无）'}",
        ]
        commands = ((task.get("verification") or {}).get("commands") or [])
        if commands:
            lines.append("- 验证命令：")
            for command in commands:
                lines.append(
                    f"  - `{command.get('command')}`（预期：{command.get('expected')}）"
                )
        next_steps = task.get("next_steps") or []
        if next_steps:
            lines.append("- 下一步：")
            for step in next_steps:
                lines.append(f"  - {step}")
    else:
        lines.append("来源没有任务记录；不要根据消息推断任务。")

    if task_doc.get("source") == "mcp_self_report":
        lines += [
            "",
            "## 自述采集",
            "",
            "- 本 Passport 来自 agent 自述：`conversation=partial`，没有原会话 turn。",
            "- 决策分 `decided` / `inferred`；`inferred` 标 unresolved，不是已决定。",
            "- 不得把自述当成完整会话，也不得补造未发生的决策或证据。",
        ]

    lines += [
        "",
        "## 规则",
        "",
        f"- active {counts['active']} / superseded {counts['superseded']} / "
        f"abandoned {counts['abandoned']} / unresolved {counts['unresolved']}",
        f"- 规则文件：`{(Path(passport) / MEMORY_DECISIONS_PATH).as_posix()}`；"
        f"投影：`{(Path(passport) / POLICY_RULES_MD_PATH).as_posix()}`",
    ]
    if active_rules:
        lines.append("- 当前 active 规则：")
        for rule in active_rules[:20]:
            lines.append(f"  - {rule.get('rule_id')}：{rule.get('statement')}")
    elif rules:
        lines.append("- 没有 active 规则；已放弃/被取代/未决规则不得重新启用或自行推断。")
    else:
        lines.append("- 没有可读规则；不要根据消息推断规则。")

    evidence = inspect_report["memory"]["evidence"]
    lines += [
        "",
        "## 证据",
        "",
        f"- 证据条目：{evidence.get('evidence_count', 0)}",
        f"- 可读版：`{(Path(passport) / 'project' / 'evidence.md').as_posix()}`",
        f"- JSON：`{(Path(passport) / MEMORY_EVIDENCE_PATH).as_posix()}`",
        "",
        "## 运行时",
        "",
        f"- Git：fidelity=`{runtime['git']['fidelity']}`，"
        f"材料=`{runtime['git']['status']}`，"
        f"baseline=`{runtime['git'].get('baseline_commit') or 'unavailable'}`",
        f"- 环境变量：fidelity=`{runtime['env']['fidelity']}`，"
        f"变量名={runtime['env']['variable_count']}，"
        f"保存值={str(runtime['env']['values_stored']).lower()}",
        f"- 进程/打开文件/终端：`{runtime['processes']['status']}` / "
        f"`{runtime['open_files']['status']}` / `{runtime['terminal']['status']}`",
        "- 没有重放进程，也没有执行终端命令。",
        "",
        "## 会话",
        "",
        f"- turn 数：{len(turns)}",
        f"- 工具调用数：{tool_call_count}",
        "- 摘要：`session/summary.md`",
        "",
        "## 警告",
        "",
    ]
    for warning in report["warnings"]:
        lines.append(f"- `{warning}`")
    if not report["warnings"]:
        lines.append("- 无")
    missing = inspect_report.get("missing") or []
    if missing:
        lines += ["", "## 缺失项", ""]
        for item in missing[:20]:
            lines.append(f"- {item}")
        if len(missing) > 20:
            lines.append(f"- …另有 {len(missing) - 20} 项，见 attach-report.json")
    return "\n".join(lines) + "\n"


def _copy_runtime_dependencies(passport: Path, materials: Path) -> list[str]:
    """Copy the dependency manifest and its stored files into attach materials."""
    passport = Path(passport)
    materials = Path(materials)
    copied: list[str] = []
    document = passport / RUNTIME_DEPENDENCIES_PATH
    if document.is_file():
        pc.write_atomic(materials / RUNTIME_DEPENDENCIES_PATH, document.read_bytes())
        copied.append(RUNTIME_DEPENDENCIES_PATH)
    files_dir = passport / RUNTIME_DEPENDENCIES_DIR / "files"
    if files_dir.is_dir():
        for source in sorted(files_dir.rglob("*")):
            if source.is_symlink() or not source.is_file():
                continue
            rel = source.relative_to(passport).as_posix()
            pc.write_atomic(materials / rel, source.read_bytes())
            copied.append(rel)
    return sorted(dict.fromkeys(copied))


def _write_workspace_only_materials(
    passport: Path,
    workspace: Path,
    materials: Path,
    agent: dict,
    manifest: dict,
    inspect_report: dict,
    target: str = "trae_workspace",
    handoff_mode: str = "workspace_only",
) -> list[str]:
    """只写工作区材料副本；不伪造任务、规则或 guard。"""
    if materials.exists():
        raise AttachError(
            "materials_exists",
            "材料目录已存在，按保护策略不覆盖。",
            {"materials": str(materials)},
        )
    materials.mkdir(parents=True, exist_ok=True)
    layers = inspect_report.get("layers") or {}
    memory_docs = inspect_report.get("memory") or {}
    memory_available = any(
        (memory_docs.get(name) or {}).get("status") == "available"
        for name in ("task", "decisions", "evidence")
    )
    task_doc = _read_runtime_document(passport, MEMORY_TASK_PATH) or {}
    self_report = task_doc.get("source") == "mcp_self_report"
    layer_rows = "\n".join(
        f"| {name} | {layers.get(name, 'missing')} |"
        for name in FIDELITY_LAYER_NAMES
    )
    files: list[str] = []
    lines = [
        "# Agent Workspace Context",
        "",
        f"- agent_id：`{agent.get('agent_id')}`",
        f"- display_name：{agent.get('display_name')}",
        f"- source_kind：`{(manifest.get('source') or {}).get('kind')}`",
        f"- target：`{target}`",
        "- native_session：`false`",
        "- workspace_only：`true`",
        f"- handoff_mode：`{handoff_mode}`",
        f"- workspace：`{Path(workspace).as_posix()}`",
        "",
        (
            "Passport 含 `project/handoff.json`；本材料目录只做工作区材料副本，"
            "任务/规则/guard 仍以 Passport 内的 memory/policy 为准。"
            if handoff_mode == "project"
            else (
                "Passport 没有 `project/handoff.json`；任务/规则来自 `memory/`"
                "（agent 自述），`policy/guard` 未提供。"
                if memory_available
                else "Passport 没有 `project/handoff.json`；任务、规则、guard 未提供，"
                "memory/policy 保持 `missing`。工作区只按 runtime/git 快照恢复。"
            )
        ),
        "",
        "## 保真度分层",
        "",
        "| 层 | 状态 |",
        "| --- | --- |",
        layer_rows,
        "",
        "## 指令",
        "",
    ]
    if (Path(passport) / MEMORY_SYSTEM_PROMPT_PATH).is_file():
        lines.append(f"- 系统提示词：`{MEMORY_SYSTEM_PROMPT_PATH}`")
    else:
        lines.append("- 系统提示词：`missing`")
    if (Path(passport) / MEMORY_INSTRUCTIONS_PATH).is_file():
        lines.append(f"- 开发者指令索引：`{MEMORY_INSTRUCTIONS_PATH}`")
    else:
        lines.append("- 开发者指令：`missing`")
    if self_report:
        lines += [
            "",
            "## 自述采集",
            "",
            "- `conversation=partial`：没有原会话 turn，只有 agent 自述。",
            "- 决策分 `decided` / `inferred`；`inferred` 标 unresolved，不是已决定。",
            "- 不得把自述当成完整会话，也不得补造未发生的决策或证据。",
        ]
    lines += [
        "",
        "## 会话",
        "",
        "- 摘要：`session/summary.md`",
        "- 详细 turn / 工具结果仍在 Passport 中，未复制进材料目录。",
        f"- 查询方式：`python tools/passport_mcp.py --passport {Path(passport).resolve()} --check`，"
        "或 `python tools/passport.py inspect --passport <passport-dir>`。",
        "",
        "## 警告",
        "",
    ]
    for warning in inspect_report.get("warnings") or []:
        lines.append(f"- `{warning}`")
    if not inspect_report.get("warnings"):
        lines.append("- 无")
    missing = inspect_report.get("missing") or []
    if missing:
        lines += ["", "## 缺失项", ""]
        for item in missing[:20]:
            lines.append(f"- {item}")
    pc.write_text_atomic(materials / "AGENT_CONTEXT.md", "\n".join(lines) + "\n")
    files.append("AGENT_CONTEXT.md")

    pc.write_text_atomic(
        materials / "session" / "summary.md",
        build_session_summary_md(passport, manifest),
    )
    files.append("session/summary.md")

    pc.write_text_atomic(
        materials / "runtime" / "README.md",
        build_runtime_readme_md(passport, inspect_report, target),
    )
    files.append("runtime/README.md")
    files.extend(_copy_runtime_dependencies(passport, materials))

    for rel in (MEMORY_SYSTEM_PROMPT_PATH, MEMORY_INSTRUCTIONS_PATH):
        source = Path(passport) / rel
        if source.is_file():
            dest = materials / rel
            pc.ensure_parent(dest)
            pc.write_atomic(dest, source.read_bytes())
            files.append(rel)
    source_dir = Path(passport) / MEMORY_INSTRUCTIONS_DIR
    if source_dir.is_dir():
        for source in sorted(source_dir.rglob("*")):
            if not source.is_file():
                continue
            rel = source.relative_to(passport).as_posix()
            dest = materials / rel
            pc.ensure_parent(dest)
            pc.write_atomic(dest, source.read_bytes())
            files.append(rel)

    readme = "\n".join(
        [
            "AgentPassport 工作区材料（无项目接手卡）",
            "",
            "1. AGENT_CONTEXT.md：agent、保真度与指令引用",
            "2. memory/：系统提示词与开发者指令（若源内存在）",
            "3. session/summary.md：会话摘要",
            "4. runtime/README.md：运行时说明",
            "",
            (
                "注意：没有 project/handoff.json；任务/规则来自 memory（agent 自述），"
                "policy/guard 未提供。"
                if memory_available
                else "注意：没有 project/handoff.json；任务、规则、guard 未提供，"
                "memory/policy 为 missing。"
            ),
            "",
        ]
    )
    pc.write_text_atomic(materials / "README.txt", readme)
    files.append("README.txt")
    return sorted(dict.fromkeys(files))


def attach_generic(
    passport: Path,
    out: Path,
    *,
    target_model: str | None = None,
    target_model_provider: str | None = None,
) -> dict:
    passport = Path(passport).resolve()
    inspect_report = inspect_passport(passport)
    manifest = pc.read_json(passport / "manifest.json")
    agent = pc.read_json(passport / "agent.json")
    target = "generic"
    same_model, source_model, target_model_block = _resolve_target_model(
        agent.get("model"), target_model, target_model_provider
    )
    identity_continuity = _identity_continuity(agent)
    warnings = _attach_warnings(
        inspect_report,
        target=target,
        same_model=same_model,
        source_model=source_model,
        target_model=target_model_block,
    )
    attached_at = pc.now_iso()
    report = {
        "report_version": "agentpassport.attach.v1",
        "attach_id": _attach_id(manifest, target, attached_at),
        "attached_at": attached_at,
        "passport_id": manifest.get("passport_id"),
        "agent_id": agent.get("agent_id"),
        "target": target,
        "native_session": False,
        "native_session_created": False,
        "session_injection": "none",
        "workspace_only": False,
        "same_model": same_model,
        "identity_continuity": identity_continuity,
        "fidelity": manifest["fidelity"],
        "layers": _attach_layers(inspect_report),
        "model": {"source": source_model, "target": target_model_block, "same": same_model},
        "warnings": warnings,
        "missing": inspect_report.get("missing") or [],
        "missing_layers": mv.from_passport(manifest["fidelity"], None, None),
        "passport": str(passport),
        "source_kind": manifest.get("source", {}).get("kind"),
        "open": {
            "requested": False,
            "opened": False,
            "mode": "none",
            "reason": "not_applicable",
        },
    }

    out = _prepare_generic_output(out)
    task_doc = _read_runtime_document(passport, MEMORY_TASK_PATH) or {}
    decisions_doc = _read_runtime_document(passport, MEMORY_DECISIONS_PATH) or {}
    context = build_agent_context_md(
        passport,
        report,
        inspect_report,
        agent,
        manifest,
        task_doc,
        decisions_doc,
    )
    summary = build_session_summary_md(passport, manifest)
    runtime_readme = build_runtime_readme_md(passport, inspect_report, target)

    files = [
        "AGENT_CONTEXT.md",
        "session/summary.md",
        "runtime/README.md",
        ATTACH_REPORT_NAME,
    ]
    pc.write_text_atomic(out / "AGENT_CONTEXT.md", context)
    pc.write_text_atomic(out / "session" / "summary.md", summary)
    pc.write_text_atomic(out / "runtime" / "README.md", runtime_readme)
    files.extend(_copy_runtime_dependencies(passport, out))
    report["output"] = str(out)
    report["files"] = files
    report["report_path"] = str(out / ATTACH_REPORT_NAME)
    pc.write_json_atomic(out / ATTACH_REPORT_NAME, report)
    return report


def _read_snapshot_patch(
    passport: Path,
    layer: str,
    layer_doc: dict,
    *,
    required: bool,
) -> bytes:
    path = passport / RUNTIME_GIT_DIR / f"{layer}.patch"
    if not path.is_file():
        if required:
            raise AttachError(
                "runtime_git_missing",
                f"runtime/git/{layer}.patch 不存在。",
                {"file": f"runtime/git/{layer}.patch"},
            )
        return b""
    data = path.read_bytes()
    expected = layer_doc.get("sha256")
    if isinstance(expected, str) and expected:
        actual = "sha256:" + pc.sha256_bytes(data)
        if actual != expected:
            raise AttachError(
                "git_material_mismatch",
                f"runtime/git/{layer}.patch 与 baseline 声明不一致。",
                {"file": f"runtime/git/{layer}.patch"},
            )
    expected_bytes = layer_doc.get("bytes")
    if isinstance(expected_bytes, int) and len(data) != expected_bytes:
        raise AttachError(
            "git_material_mismatch",
            f"runtime/git/{layer}.patch 字节数与 baseline 声明不一致。",
            {"file": f"runtime/git/{layer}.patch"},
        )
    return data


def _load_snapshot_untracked(
    passport: Path,
    rows: list[dict],
) -> list[dict]:
    selected = []
    for row in rows:
        path_text = row.get("path")
        if not isinstance(path_text, str) or not pc.safe_rel_path(path_text):
            raise AttachError(
                "git_material_path_unsafe",
                f"baseline 中的未跟踪文件路径不安全: {path_text!r}",
            )
        target = pc.passport_path(
            passport, f"{RUNTIME_GIT_UNTRACKED_DIR}/{path_text}"
        )
        if not target.is_file():
            raise AttachError(
                "runtime_git_missing",
                f"runtime/git/untracked/{path_text} 不存在。",
                {"file": f"runtime/git/untracked/{path_text}"},
            )
        data = target.read_bytes()
        actual_sha = pc.sha256_bytes(data)
        declared_sha = row.get("sha256")
        if (
            declared_sha not in (actual_sha, "sha256:" + actual_sha)
            or len(data) != row.get("bytes")
        ):
            raise AttachError(
                "git_material_mismatch",
                f"runtime/git/untracked/{path_text} 与 baseline 声明不一致。",
                {"file": f"runtime/git/untracked/{path_text}"},
            )
        selected.append({"path": path_text, "data": data})
    return selected


def _captured_attach_handoff(
    handoff: dict,
    baseline: dict,
    staged: bytes,
    unstaged: bytes,
    staged_rows: list[dict],
    unstaged_rows: list[dict],
    untracked_rows: list[dict],
) -> dict:
    """Build an in-memory handoff whose scene is the captured snapshot.

    The original project handoff stays untouched on disk; this copy is only
    used for worktree identity checks, apply and exact verification.
    """
    current_head = baseline["current_head"]
    baseline_commit = baseline.get("baseline_commit") or {}
    scene = {
        "project_key": handoff["git_scene"].get("project_key"),
        "repository": dict(baseline.get("repository") or {}),
        "baseline_commit": {
            "sha": current_head,
            "short_sha": current_head[:12],
            "subject": baseline_commit.get("subject") or "",
            "committed_at": baseline_commit.get("committed_at") or "",
        },
        "staged": {
            "present": bool(staged),
            "file_count": len(staged_rows),
            "files": staged_rows,
            "patch_sha256": pc.sha256_bytes(staged),
            "patch_bytes": len(staged),
        },
        "unstaged": {
            "present": bool(unstaged),
            "file_count": len(unstaged_rows),
            "files": unstaged_rows,
            "patch_sha256": pc.sha256_bytes(unstaged),
            "patch_bytes": len(unstaged),
        },
        "untracked": {
            "present": bool(untracked_rows),
            "files": [dict(row, selected=True) for row in untracked_rows],
        },
        "apply_order": ["staged", "unstaged", "untracked"],
        "snapshot": {
            "fingerprint": None,
            "captured_at": baseline.get("captured_at"),
        },
    }
    apply_handoff = copy.deepcopy(handoff)
    apply_handoff["git_scene"] = scene
    return apply_handoff


def _load_attach_bundle(
    passport: Path,
    *,
    allow_missing_handoff: bool = False,
    allow_missing_git: bool = False,
) -> tuple[dict, dict, dict, dict, bool]:
    import agenttransfer as at

    passport = Path(passport)
    manifest = pc.read_json(passport / "manifest.json")
    agent = pc.read_json(passport / "agent.json")
    handoff_path = passport / pc.PROJECT_DIR / "handoff.json"
    has_handoff = handoff_path.is_file()
    if has_handoff:
        handoff_bytes = handoff_path.read_bytes()
        try:
            handoff = json.loads(handoff_bytes.decode("utf-8"))
            at.validate_handoff_doc(handoff)
        except Exception as exc:
            raise AttachError(
                "project_handoff_invalid",
                f"project/handoff.json 无法通过校验: {exc}",
                {"passport": str(passport)},
            ) from exc
        files = {
            "handoff.json": handoff_bytes,
            "schema/handoff.v0.schema.json": pc.HANDOFF_SCHEMA_PATH.read_bytes(),
            "schema/bundle.v0.schema.json": (
                pc.ROOT / "schema" / "bundle.v0.schema.json"
            ).read_bytes(),
        }
    elif allow_missing_handoff:
        handoff_bytes = b""
        handoff = {
            "handoff_id": "workspace-"
            + str(agent.get("agent_id") or manifest.get("passport_id") or "unknown"),
            "git_scene": {},
        }
        files = {}
    else:
        raise AttachError(
            "project_handoff_missing",
            "Passport 没有 project/handoff.json，不能恢复项目工作区。",
            {"passport": str(passport)},
        )

    bundle = {
        "handoff": handoff,
        "files": files,
        "staged_patch": b"",
        "unstaged_patch": b"",
        "selected_files": [],
    }
    baseline = _read_runtime_document(passport, RUNTIME_GIT_BASELINE) or {}
    origin = baseline.get("origin")
    if baseline.get("status") != "available":
        if not has_handoff and not allow_missing_git:
            raise AttachError(
                "runtime_git_missing",
                "Passport 没有 project/handoff.json，也没有可用的 runtime/git 快照，无法恢复工作区。",
                {"passport": str(passport)},
            )
        return (
            bundle,
            manifest,
            agent,
            {
                "origin": "missing",
                "status": baseline.get("status") or "unavailable",
                "snapshot": baseline or None,
                "apply_handoff": handoff,
                "dirty_layers": [],
                "clean": True,
                "historical_match": baseline.get("historical_match"),
                "session_git_sha": baseline.get("session_git_sha"),
                "current_head": baseline.get("current_head"),
                "requires_accept": False,
                "runtime_git_applied": False,
                "applied": "none",
                "applied_base": "none",
                "untracked_excluded": 0,
            },
            has_handoff,
        )

    layers = baseline.get("layers") or {}
    if origin == "current_repo_snapshot":
        current_head = baseline.get("current_head")
        if not isinstance(current_head, str) or not current_head.strip():
            raise AttachError(
                "runtime_git_invalid",
                "baseline 声明 current_repo_snapshot，但缺少 current_head。",
                {"file": RUNTIME_GIT_BASELINE},
            )
        staged_doc = layers.get("staged") or {}
        unstaged_doc = layers.get("unstaged") or {}
        untracked_doc = layers.get("untracked") or {}
        staged_rows = staged_doc.get("files") or []
        unstaged_rows = unstaged_doc.get("files") or []
        untracked_rows = untracked_doc.get("selected") or []
        dirty_layers = []
        if staged_doc.get("file_count") or int(staged_doc.get("bytes") or 0) > 0:
            dirty_layers.append("staged")
        if unstaged_doc.get("file_count") or int(unstaged_doc.get("bytes") or 0) > 0:
            dirty_layers.append("unstaged")
        if untracked_rows:
            dirty_layers.append("untracked")

        staged = _read_snapshot_patch(
            passport, "staged", staged_doc, required="staged" in dirty_layers
        )
        unstaged = _read_snapshot_patch(
            passport, "unstaged", unstaged_doc, required="unstaged" in dirty_layers
        )
        selected = _load_snapshot_untracked(passport, untracked_rows)
        captured_handoff = _captured_attach_handoff(
            handoff,
            baseline,
            staged,
            unstaged,
            staged_rows,
            unstaged_rows,
            untracked_rows,
        )
        bundle.update(
            {
                "staged_patch": staged,
                "unstaged_patch": unstaged,
                "selected_files": selected,
            }
        )
        session_git_sha = baseline.get("session_git_sha")
        has_session_sha = isinstance(session_git_sha, str) and bool(session_git_sha.strip())
        raw_match = baseline.get("historical_match")
        if has_session_sha:
            historical_match = bool(raw_match) if isinstance(raw_match, bool) else bool(_same_commit(session_git_sha, current_head))
            version_state = "match" if historical_match else "mismatch"
        else:
            historical_match = None
            version_state = "unknown"
        return (
            bundle,
            manifest,
            agent,
            {
                "origin": origin,
                "status": "available",
                "snapshot": baseline,
                "apply_handoff": captured_handoff,
                "dirty_layers": dirty_layers,
                "clean": not dirty_layers,
                "historical_match": historical_match,
                "version_state": version_state,
                "session_git_sha": session_git_sha,
                "current_head": current_head,
                "requires_accept": bool(dirty_layers) and historical_match is not True,
                "runtime_git_applied": True,
                "applied": "clean_snapshot" if not dirty_layers else origin,
                "applied_base": "current_head",
                "untracked_excluded": len(untracked_doc.get("excluded") or []),
            },
            has_handoff,
        )

    if not has_handoff:
        raise AttachError(
            "runtime_git_unavailable",
            "无 project/handoff.json 时只支持 current_repo_snapshot 的 runtime/git 快照。",
            {"origin": origin},
        )

    git_dir = passport / RUNTIME_GIT_DIR
    staged_path = git_dir / "staged.patch"
    unstaged_path = git_dir / "unstaged.patch"
    if not staged_path.is_file() or not unstaged_path.is_file():
        raise AttachError(
            "runtime_git_missing",
            "runtime/git 缺少 staged.patch 或 unstaged.patch。",
            {"runtime_git": str(git_dir)},
        )
    staged = staged_path.read_bytes()
    unstaged = unstaged_path.read_bytes()
    scene = handoff["git_scene"]
    if pc.sha256_bytes(staged) != scene["staged"]["patch_sha256"]:
        raise AttachError(
            "git_material_mismatch",
            "runtime/git/staged.patch 与 handoff 声明不一致。",
            {"file": "runtime/git/staged.patch"},
        )
    if pc.sha256_bytes(unstaged) != scene["unstaged"]["patch_sha256"]:
        raise AttachError(
            "git_material_mismatch",
            "runtime/git/unstaged.patch 与 handoff 声明不一致。",
            {"file": "runtime/git/unstaged.patch"},
        )
    selected = _load_snapshot_untracked(
        passport,
        [row for row in scene["untracked"]["files"] if row.get("selected")],
    )
    dirty_layers = []
    if scene["staged"]["files"]:
        dirty_layers.append("staged")
    if scene["unstaged"]["files"]:
        dirty_layers.append("unstaged")
    if selected:
        dirty_layers.append("untracked")
    bundle.update(
        {
            "staged_patch": staged,
            "unstaged_patch": unstaged,
            "selected_files": selected,
        }
    )
    return (
        bundle,
        manifest,
        agent,
        {
            "origin": origin or "legacy_materials",
            "status": "available",
            "snapshot": baseline,
            "apply_handoff": handoff,
            "dirty_layers": dirty_layers,
            "clean": False,
            "historical_match": None,
            "session_git_sha": baseline.get("session_git_sha"),
            "current_head": baseline.get("current_head"),
            "requires_accept": False,
            "runtime_git_applied": True,
            "applied": origin or "legacy_materials",
            "applied_base": "session_git_sha",
            "untracked_excluded": len(
                (scene["untracked"].get("files") or [])
            ) - len(selected),
        },
        has_handoff,
    )


def _find_trae() -> dict:
    try:
        from agenttransfer_host import find_trae

        return find_trae()
    except Exception:
        return {}


def open_trae_workspace(workspace: Path) -> dict:
    """Open a workspace with the existing TRAE CLI; never create a chat session."""
    workspace = Path(workspace)
    found = _find_trae()
    result = {
        "requested": True,
        "opened": False,
        "mode": "none",
        "workspace": str(workspace),
        "native_session": False,
    }
    if not workspace.is_dir():
        result["error"] = "workspace_missing"
        result["note"] = "TRAE 工作区目录不存在。"
        return result
    evidence = pc.project_code_evidence(workspace)
    if not evidence.get("has_project_code"):
        result["error"] = "project_code_required"
        result["note"] = "该目录不包含项目源码（仅交接材料或空目录），不会作为 TRAE 项目打开。"
        return result
    if not found:
        result["error"] = "trae_not_found"
        result["note"] = "没有找到 TRAE CN 可执行文件；工作区已恢复，可手动打开。"
        return result
    exe = found["exe"]
    if found.get("kind") == "cli":
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, "-n", str(workspace)]
    else:
        command = [exe, "-n", str(workspace)]
    try:
        subprocess.Popen(
            command,
            cwd=str(workspace),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        result["error"] = "trae_failed"
        result["detail"] = str(exc)
        return result
    result.update(
        {
            "opened": True,
            "mode": "trae_cli" if found.get("kind") == "cli" else "trae_gui",
            "exe": exe,
            "note": "只打开工作区；没有创建聊天会话，也没有注入会话。",
        }
    )
    return result


def _copy_non_git_project_snapshot(repo: Path, worktree: Path) -> dict:
    """Copy a complete non-Git project tree with the existing full-project snapshot rules."""
    import portable_handoff as portable

    scan = portable._scan_snapshot_files(repo, copy_to=worktree)
    if not scan.get("files"):
        raise AttachError(
            "project_code_required",
            "目标目录不包含可交接的项目源码，无法使用完整项目快照创建隔离工作区。",
            {"repo": str(repo), "excluded": (scan.get("excluded") or [])[:10]},
        )
    return scan


def attach_trae_workspace(
    passport: Path,
    repo: Path,
    workspace_root: Path | None = None,
    *,
    open_workspace: bool = False,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
) -> dict:
    import agenttransfer as at

    passport = Path(passport).resolve()
    bundle, manifest, agent, git_info, has_handoff = _load_attach_bundle(
        passport, allow_missing_handoff=True, allow_missing_git=True
    )
    handoff = bundle["handoff"]
    apply_handoff = git_info["apply_handoff"]
    inspect_report = inspect_passport(passport)
    target = "trae_workspace"
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise AttachError(
            "not_directory",
            "目标工作目录不存在或不是目录。",
            {"repo": str(repo)},
        )
    evidence = pc.project_code_evidence(repo)
    if not evidence.get("has_project_code"):
        raise AttachError(
            "project_code_required",
            "目标目录不包含项目源码，不能作为真实项目交接工作区。",
            {"repo": str(repo), "sample_files": evidence.get("sample_files") or []},
        )
    is_git_repo = bool(evidence.get("is_git"))
    if is_git_repo and git_info["requires_accept"] and not accept_git_snapshot:
        version_state = git_info.get("version_state") or (
            "unknown" if not git_info.get("session_git_sha") else ("match" if git_info.get("historical_match") else "mismatch")
        )
        if version_state == "unknown":
            message = (
                "本次会话没有记录交接时的代码提交编号，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        elif version_state == "mismatch":
            message = (
                "当前项目代码版本与会话记录的版本不同，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        else:
            message = "交接包包含需要确认的代码修改；确认后才恢复到新工作区。"
        raise AttachError(
            "git_snapshot_requires_accept",
            message,
            {
                "snapshot_origin": git_info["origin"],
                "version_state": version_state,
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "dirty_layers": git_info["dirty_layers"],
            },
        )
    root = (
        Path(workspace_root).resolve()
        if workspace_root
        else (repo.parent / "agentpassport-workspaces").resolve()
    )
    try:
        root.relative_to(repo)
        inside_repo = True
    except ValueError:
        inside_repo = False
    if root == repo or inside_repo:
        raise AttachError(
            "workspace_root_inside_repo",
            "隔离工作区不能建在原仓库内部；请选择仓库外的目录。",
            {"workspace_root": str(root), "repo": str(repo)},
        )
    if root.exists() and not root.is_dir():
        raise AttachError(
            "bad_workspace_root",
            "工作区根路径已存在，但不是目录。",
            {"workspace_root": str(root)},
        )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AttachError(
            "workspace_root_unwritable",
            f"无法创建工作区根目录: {root}",
            {"detail": str(exc)},
        ) from exc

    handoff_dir = root / at.safe_handoff_dir(handoff["handoff_id"])
    if handoff_dir.exists():
        raise AttachError(
            "workspace_exists",
            "该 handoff 的隔离工作区已存在；请换一个工作区根目录或先人工处理旧目录。",
            {"target": str(handoff_dir)},
        )
    lock_held, lock_path = at.acquire_apply_lock(root, handoff["handoff_id"])
    if not lock_held:
        raise AttachError(
            "workspace_locked",
            "无法取得该工作区的 attach 锁；未改动任何文件。",
            {"lock": str(lock_path)},
        )
    worktree = handoff_dir / "worktree"
    materials = handoff_dir / "materials"
    created_worktree = False
    created_handoff = False
    snapshot_scan = None
    baseline_sha = None
    steps: list[dict] = []
    diffs: list[str] = []
    try:
        if is_git_repo:
            try:
                info = at.repo_info(repo)
                if git_info["origin"] == "missing":
                    identity = {
                        "result": "skipped",
                        "reason": "runtime_git_missing",
                        "local_head": info["head"],
                    }
                    baseline_sha = info["head"]
                else:
                    identity = at.check_identity(repo, apply_handoff, info)
                    baseline_sha = apply_handoff["git_scene"]["baseline_commit"]["sha"]
            except AttachError:
                raise
            except Exception as exc:
                raise AttachError(
                    "repo_error",
                    f"读取目标仓库失败: {exc}",
                    {"repo": str(repo)},
                ) from exc
            if identity["result"] == "wrong_repository":
                raise AttachError(
                    "repository_mismatch",
                    "目标仓库与 handoff 的源仓库身份不匹配。",
                    {
                        "source_root_commit": identity.get("source_root_commit"),
                        "local_root_commits": identity.get("local_root_commits"),
                    },
                )
            if identity["result"] == "baseline_missing":
                raise AttachError(
                    "baseline_missing",
                    "目标仓库缺少 handoff 的基线提交，无法创建隔离工作区。",
                    {"source_baseline": identity.get("source_baseline")},
                )
        else:
            identity = {
                "result": "not_applicable",
                "reason": "non_git_project_file_snapshot",
                "mode": "non_git_file_snapshot",
            }
        try:
            handoff_dir.mkdir(parents=True, exist_ok=False)
            created_handoff = True
            if is_git_repo:
                at.run_git(
                    repo,
                    "worktree",
                    "add",
                    "--detach",
                    str(worktree),
                    baseline_sha,
                )
                created_worktree = True
                if git_info["origin"] == "missing":
                    diffs = []
                else:
                    if git_info["applied"] != "clean_snapshot":
                        steps = at.apply_worktree_layers(
                            repo, worktree, bundle, apply_handoff, handoff_dir / "apply"
                        )
                    diffs = at.compare_scene_exact(worktree, apply_handoff, bundle)
                    if diffs:
                        raise AttachError(
                            "scene_mismatch",
                            "恢复后逐层复核不一致。",
                            {"diffs": diffs[:10]},
                        )
            else:
                snapshot_scan = _copy_non_git_project_snapshot(repo, worktree)
                identity.update(
                    {
                        "file_count": snapshot_scan["file_count"],
                        "total_bytes": snapshot_scan["total_bytes"],
                        "excluded_count": len(snapshot_scan.get("excluded") or []),
                        "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                    }
                )
            if has_handoff:
                material_files = at.extract_materials(
                    bundle, worktree, materials, "worktree", replace=False
                )
                material_files = list(material_files) + _copy_runtime_dependencies(
                    passport, materials
                )
                agents_md = at.install_agents_md(worktree, handoff, None, materials)
            else:
                material_files = _write_workspace_only_materials(
                    passport, worktree, materials, agent, manifest, inspect_report
                )
                agents_md = {
                    "path": str(worktree / at.AGENTS_MD_NAME),
                    "written": False,
                    "reason": "没有 project/handoff.json，未生成 AGENTS.md。",
                }
            env_report = ec.check_env(worktree, handoff if has_handoff else None)
            pc.write_json_atomic(handoff_dir / ec.ENV_CHECK_NAME, env_report)
        except AttachError:
            raise
        except Exception as exc:
            raise AttachError(
                "attach_failed",
                f"恢复工作区失败: {exc}",
                {"workspace": str(handoff_dir)},
            ) from exc

        same_model, source_model, target_model_block = _resolve_target_model(
            agent.get("model"), target_model, target_model_provider
        )
        identity_continuity = _identity_continuity(agent)
        open_result = (
            open_trae_workspace(worktree)
            if open_workspace
            else {
                "requested": False,
                "opened": False,
                "mode": "none",
                "reason": "not_requested",
                "workspace": str(worktree),
                "native_session": False,
            }
        )
        warnings = _attach_warnings(
            inspect_report,
            target=target,
            same_model=same_model,
            source_model=source_model,
            target_model=target_model_block,
            identity=identity,
            open_result=open_result,
        )
        if git_info["origin"] == "missing":
            warnings.append("runtime_git_missing")
        if not has_handoff:
            warnings.append("workspace_only_no_handoff")
        if env_report["status"] != "ok":
            warnings.append("env_missing")
        if git_info["origin"] == "current_repo_snapshot":
            if git_info.get("historical_match") is False:
                warnings.append("git_historical_match_false")
            elif git_info.get("historical_match") is None:
                warnings.append("git_historical_match_unknown")
            if git_info["requires_accept"] and accept_git_snapshot:
                if git_info.get("historical_match") is False:
                    warnings.append("git_snapshot_history_mismatch_accepted")
                else:
                    warnings.append("git_snapshot_unknown_history_accepted")
            if git_info.get("untracked_excluded"):
                warnings.append("git_snapshot_untracked_excluded")
        if not is_git_repo:
            warnings += ["non_git_project_file_snapshot", "non_git_project_no_git_baseline"]
            if (snapshot_scan or {}).get("limit_excluded"):
                warnings.append("project_snapshot_limit_excluded_files")
            if git_info["origin"] != "missing":
                warnings.append("source_git_layers_not_applied_non_git_project")
        warnings = list(dict.fromkeys(warnings))
        attached_at = pc.now_iso()
        report = {
            "report_version": "agentpassport.attach.v1",
            "attach_id": _attach_id(manifest, target, attached_at),
            "attached_at": attached_at,
            "passport_id": manifest.get("passport_id"),
            "agent_id": agent.get("agent_id"),
            "target": target,
            "native_session": False,
            "native_session_created": False,
            "session_injection": "none",
            "workspace_only": True,
            "handoff_mode": "project" if has_handoff else "workspace_only",
            "workspace_mode": "isolated" if is_git_repo else "file_snapshot",
            "git_restored": bool(is_git_repo),
            "same_model": same_model,
            "identity_continuity": identity_continuity,
            "fidelity": manifest["fidelity"],
            "layers": _attach_layers(inspect_report),
            "snapshot_origin": git_info["origin"] if is_git_repo else "non_git_file_snapshot",
            "runtime_git_applied": git_info["runtime_git_applied"],
            "applied": git_info["applied"] if is_git_repo else "file_snapshot_copy",
            "applied_base": git_info["applied_base"] if is_git_repo else "current_tree_snapshot",
            "dirty_layers": git_info["dirty_layers"] if is_git_repo else [],
            "session_git_sha": git_info.get("session_git_sha"),
            "historical_match": git_info.get("historical_match") if is_git_repo else None,
            "model": {
                "source": source_model,
                "target": target_model_block,
                "same": same_model,
            },
            "warnings": warnings,
            "missing": inspect_report.get("missing") or [],
            "missing_layers": mv.from_passport(
                manifest["fidelity"], env_report, handoff if has_handoff else None
            ),
            "passport": str(passport),
            "source_kind": manifest.get("source", {}).get("kind"),
            "workspace": str(worktree),
            "materials": str(materials),
            "agents_md": agents_md,
            "env": ec.summary(env_report),
            "env_check_path": str(handoff_dir / ec.ENV_CHECK_NAME),
            "workspace_root": str(root),
            "report_path": str(handoff_dir / ATTACH_REPORT_NAME),
            "files": material_files,
            "project_snapshot": (
                {
                    "mode": "non_git_file_snapshot",
                    "source_project": str(repo),
                    "file_count": snapshot_scan["file_count"],
                    "total_bytes": snapshot_scan["total_bytes"],
                    "excluded_count": len(snapshot_scan.get("excluded") or []),
                    "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                }
                if snapshot_scan is not None
                else None
            ),
            "git": {
                "baseline": baseline_sha if is_git_repo else None,
                "snapshot_origin": git_info["origin"],
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "accepted_snapshot": bool(
                    is_git_repo and git_info["requires_accept"] and accept_git_snapshot
                ),
                "layers": steps,
                "diffs_after": diffs,
                "restored": bool(is_git_repo),
                "mode": "git_worktree" if is_git_repo else "non_git_file_snapshot",
            },
            "identity": identity,
            "open": open_result,
        }
        pc.write_json_atomic(handoff_dir / ATTACH_REPORT_NAME, report)
        return report
    except Exception:
        if created_worktree:
            try:
                at.cleanup_created_worktree(repo, worktree)
            except Exception:
                pass
        elif created_handoff:
            shutil.rmtree(handoff_dir, ignore_errors=True)
        raise
    finally:
        at.release_apply_lock(lock_path, lock_held)


def attach_claude_workspace(
    passport: Path,
    repo: Path,
    workspace_root: Path | None = None,
    *,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    claude_bin: str | None = None,
) -> dict:
    """Restore a Claude Passport into an isolated worktree (L1 only)."""
    import agenttransfer as at
    from claude_integrations import install_project_mcp

    passport = Path(passport).resolve()
    bundle, manifest, agent, git_info, has_handoff = _load_attach_bundle(
        passport, allow_missing_handoff=True, allow_missing_git=True
    )
    inspect_report = inspect_passport(passport)
    target = "claude_workspace"
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise AttachError(
            "not_directory",
            "目标工作目录不存在或不是目录。",
            {"repo": str(repo)},
        )
    evidence = pc.project_code_evidence(repo)
    if not evidence.get("has_project_code"):
        raise AttachError(
            "project_code_required",
            "目标目录不包含项目源码，不能作为真实项目交接工作区。",
            {"repo": str(repo), "sample_files": evidence.get("sample_files") or []},
        )
    is_git_repo = bool(evidence.get("is_git"))
    if is_git_repo and git_info["requires_accept"] and not accept_git_snapshot:
        version_state = git_info.get("version_state") or (
            "unknown" if not git_info.get("session_git_sha") else ("match" if git_info.get("historical_match") else "mismatch")
        )
        if version_state == "unknown":
            message = (
                "本次会话没有记录交接时的代码提交编号，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        elif version_state == "mismatch":
            message = (
                "当前项目代码版本与会话记录的版本不同，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        else:
            message = "交接包包含需要确认的代码修改；确认后才恢复到新工作区。"
        raise AttachError(
            "git_snapshot_requires_accept",
            message,
            {
                "snapshot_origin": git_info["origin"],
                "version_state": version_state,
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "dirty_layers": git_info["dirty_layers"],
            },
        )
    root = (
        Path(workspace_root).resolve()
        if workspace_root
        else (repo.parent / "agentpassport-workspaces").resolve()
    )
    try:
        root.relative_to(repo)
        inside_repo = True
    except ValueError:
        inside_repo = False
    if root == repo or inside_repo:
        raise AttachError(
            "workspace_root_inside_repo",
            "隔离工作区不能建在原仓库内部；请选择仓库外的目录。",
            {"workspace_root": str(root), "repo": str(repo)},
        )
    if root.exists() and not root.is_dir():
        raise AttachError(
            "bad_workspace_root",
            "工作区根路径已存在，但不是目录。",
            {"workspace_root": str(root)},
        )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AttachError(
            "workspace_root_unwritable",
            f"无法创建工作区根目录: {root}",
            {"detail": str(exc)},
        ) from exc

    handoff = bundle["handoff"]
    handoff_dir = root / at.safe_handoff_dir(handoff["handoff_id"])
    if handoff_dir.exists():
        raise AttachError(
            "workspace_exists",
            "该 Passport 的隔离工作区已存在；请换一个工作区根目录或先人工处理旧目录。",
            {"target": str(handoff_dir)},
        )
    lock_held, lock_path = at.acquire_apply_lock(root, handoff["handoff_id"])
    if not lock_held:
        raise AttachError(
            "workspace_locked",
            "无法取得该工作区的 attach 锁；未改动任何文件。",
            {"lock": str(lock_path)},
        )
    worktree = handoff_dir / "worktree"
    materials = handoff_dir / "materials"
    created_worktree = False
    created_handoff = False
    snapshot_scan = None
    baseline = None
    repo_before = {"head": None, "status": None}
    repo_after = {"head": None, "status": None}
    steps: list[dict] = []
    diffs: list[str] = []
    try:
        if is_git_repo:
            try:
                info = at.repo_info(repo)
                repo_before = {
                    "head": info["head"],
                    "status": at.status_sets(repo),
                }
                if git_info["origin"] == "missing":
                    identity = {
                        "result": "skipped",
                        "reason": "runtime_git_missing",
                        "local_head": info["head"],
                    }
                    baseline = info["head"]
                else:
                    identity = at.check_identity(
                        repo, git_info["apply_handoff"], info
                    )
                    if identity["result"] == "wrong_repository":
                        raise AttachError(
                            "repository_mismatch",
                            "目标仓库与 Passport 的源仓库身份不匹配。",
                            {
                                "source_root_commit": identity.get("source_root_commit"),
                                "local_root_commits": identity.get("local_root_commits"),
                            },
                        )
                    if identity["result"] == "baseline_missing":
                        raise AttachError(
                            "baseline_missing",
                            "目标仓库缺少 Passport 的基线提交，无法创建隔离工作区。",
                            {"source_baseline": identity.get("source_baseline")},
                        )
                    baseline = git_info["apply_handoff"]["git_scene"]["baseline_commit"]["sha"]
            except AttachError:
                raise
            except Exception as exc:
                raise AttachError(
                    "repo_error",
                    f"读取目标仓库失败: {exc}",
                    {"repo": str(repo)},
                ) from exc
        else:
            identity = {
                "result": "not_applicable",
                "reason": "non_git_project_file_snapshot",
                "mode": "non_git_file_snapshot",
            }
        try:
            handoff_dir.mkdir(parents=True, exist_ok=False)
            created_handoff = True
            if is_git_repo:
                at.run_git(repo, "worktree", "add", "--detach", str(worktree), baseline)
                created_worktree = True
                if git_info["origin"] != "missing":
                    if git_info["applied"] != "clean_snapshot":
                        steps = at.apply_worktree_layers(
                            repo,
                            worktree,
                            bundle,
                            git_info["apply_handoff"],
                            handoff_dir / "apply",
                        )
                    diffs = at.compare_scene_exact(
                        worktree, git_info["apply_handoff"], bundle
                    )
                    if diffs:
                        raise AttachError(
                            "scene_mismatch",
                            "恢复后逐层复核不一致。",
                            {"diffs": diffs[:10]},
                        )
            else:
                snapshot_scan = _copy_non_git_project_snapshot(repo, worktree)
                identity.update(
                    {
                        "file_count": snapshot_scan["file_count"],
                        "total_bytes": snapshot_scan["total_bytes"],
                        "excluded_count": len(snapshot_scan.get("excluded") or []),
                        "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                    }
                )
            material_files = _write_workspace_only_materials(
                passport,
                worktree,
                materials,
                agent,
                manifest,
                inspect_report,
                target="claude_workspace",
                handoff_mode="project" if has_handoff else "workspace_only",
            )
            if has_handoff:
                agents_md = at.install_agents_md(worktree, handoff, None, materials)
            else:
                agents_md = {
                    "path": str(worktree / at.AGENTS_MD_NAME),
                    "written": False,
                    "reason": "没有 project/handoff.json，未生成 AGENTS.md。",
                }
            env_report = ec.check_env(worktree, handoff if has_handoff else None)
            pc.write_json_atomic(handoff_dir / ec.ENV_CHECK_NAME, env_report)
            mcp = install_project_mcp(
                worktree,
                passport,
                manifest["passport_id"],
                claude_bin=claude_bin,
                backup_dir=handoff_dir / "mcp-backup",
            )
            if is_git_repo:
                repo_after = {
                    "head": at.repo_info(repo)["head"],
                    "status": at.status_sets(repo),
                }
        except AttachError:
            raise
        except Exception as exc:
            raise AttachError(
                "attach_failed",
                f"恢复 Claude 工作区失败: {exc}",
                {"workspace": str(handoff_dir)},
            ) from exc

        same_model, source_model, target_model_block = _resolve_target_model(
            agent.get("model"), target_model, target_model_provider
        )
        identity_continuity = _identity_continuity(agent)
        warnings = _attach_warnings(
            inspect_report,
            target=target,
            same_model=same_model,
            source_model=source_model,
            target_model=target_model_block,
            identity=identity,
            open_result={
                "requested": False,
                "opened": False,
                "mode": "none",
                "reason": "not_requested",
                "workspace": str(worktree),
                "native_session": False,
            },
        )
        warnings += ["native_session_not_created", "claude_workspace_only"]
        if not has_handoff:
            warnings.append("workspace_only_no_handoff")
        if env_report["status"] != "ok":
            warnings.append("env_missing")
        if git_info["origin"] == "missing":
            warnings.append("runtime_git_missing")
        if git_info["origin"] == "current_repo_snapshot":
            if git_info.get("historical_match") is False:
                warnings.append("git_historical_match_false")
            elif git_info.get("historical_match") is None:
                warnings.append("git_historical_match_unknown")
            if git_info["requires_accept"] and accept_git_snapshot:
                if git_info.get("historical_match") is False:
                    warnings.append("git_snapshot_history_mismatch_accepted")
                else:
                    warnings.append("git_snapshot_unknown_history_accepted")
            if git_info.get("untracked_excluded"):
                warnings.append("git_snapshot_untracked_excluded")
        if not is_git_repo:
            warnings += ["non_git_project_file_snapshot", "non_git_project_no_git_baseline"]
            if (snapshot_scan or {}).get("limit_excluded"):
                warnings.append("project_snapshot_limit_excluded_files")
            if git_info["origin"] != "missing":
                warnings.append("source_git_layers_not_applied_non_git_project")
        for warning in mcp.get("warnings") or []:
            warnings.append(warning)
        warnings = list(dict.fromkeys(warnings))
        attached_at = pc.now_iso()
        report = {
            "report_version": "agentpassport.attach.v1",
            "attach_id": _attach_id(manifest, target, attached_at),
            "attached_at": attached_at,
            "passport_id": manifest.get("passport_id"),
            "agent_id": agent.get("agent_id"),
            "target": target,
            "native_session": False,
            "native_session_created": False,
            "session_injection": "none",
            "workspace_only": True,
            "handoff_mode": "project" if has_handoff else "workspace_only",
            "workspace_mode": "isolated" if is_git_repo else "file_snapshot",
            "git_restored": bool(is_git_repo),
            "same_model": same_model,
            "identity_continuity": identity_continuity,
            "fidelity": manifest["fidelity"],
            "layers": _attach_layers(inspect_report),
            "snapshot_origin": git_info["origin"] if is_git_repo else "non_git_file_snapshot",
            "runtime_git_applied": git_info["runtime_git_applied"],
            "applied": git_info["applied"] if is_git_repo else "file_snapshot_copy",
            "applied_base": git_info["applied_base"] if is_git_repo else "current_tree_snapshot",
            "dirty_layers": git_info["dirty_layers"] if is_git_repo else [],
            "session_git_sha": git_info.get("session_git_sha"),
            "historical_match": git_info.get("historical_match") if is_git_repo else None,
            "model": {
                "source": source_model,
                "target": target_model_block,
                "same": same_model,
            },
            "warnings": warnings,
            "missing": inspect_report.get("missing") or [],
            "missing_layers": mv.from_passport(
                manifest["fidelity"], env_report, handoff if has_handoff else None
            ),
            "passport": str(passport),
            "source_kind": manifest.get("source", {}).get("kind"),
            "workspace": str(worktree),
            "workspace_root": str(root),
            "materials_dir": str(materials),
            "agents_md": agents_md,
            "env": ec.summary(env_report),
            "env_check_path": str(handoff_dir / ec.ENV_CHECK_NAME),
            "materials": material_files,
            "files": material_files,
            "report_path": str(handoff_dir / ATTACH_REPORT_NAME),
            "project_snapshot": (
                {
                    "mode": "non_git_file_snapshot",
                    "source_project": str(repo),
                    "file_count": snapshot_scan["file_count"],
                    "total_bytes": snapshot_scan["total_bytes"],
                    "excluded_count": len(snapshot_scan.get("excluded") or []),
                    "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                }
                if snapshot_scan is not None
                else None
            ),
            "git": {
                "baseline": baseline,
                "snapshot_origin": git_info["origin"],
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "accepted_snapshot": bool(
                    is_git_repo and git_info["requires_accept"] and accept_git_snapshot
                ),
                "layers": steps,
                "diffs_after": diffs,
                "restored": bool(is_git_repo),
                "mode": "git_worktree" if is_git_repo else "non_git_file_snapshot",
            },
            "git_restore": {
                "applied": git_info["applied"] if is_git_repo else "file_snapshot_copy",
                "baseline": baseline,
                "diffs": diffs,
                "clean_snapshot": bool(
                    is_git_repo and git_info["applied"] == "clean_snapshot"
                ),
            },
            "claude_integration": {
                "config_surface": mcp.get("config_surface"),
                "config_path": mcp.get("config_path"),
                "written": mcp.get("written"),
                "backup": mcp.get("backup"),
                "check": mcp.get("check"),
                "reason": mcp.get("reason"),
                "warnings": mcp.get("warnings") or [],
                "server_name": mcp.get("server_name"),
            },
            "original_repo": {
                "before": repo_before,
                "after": repo_after,
                "head_unchanged": repo_before["head"] == repo_after["head"],
                "status_unchanged": repo_before["status"] == repo_after["status"],
            },
            "identity": identity,
        }
        pc.write_json_atomic(handoff_dir / ATTACH_REPORT_NAME, report)
        return report
    except Exception:
        if created_worktree:
            try:
                at.cleanup_created_worktree(repo, worktree)
            except Exception:
                pass
        elif created_handoff:
            shutil.rmtree(handoff_dir, ignore_errors=True)
        raise
    finally:
        at.release_apply_lock(lock_path, lock_held)


def open_cursor_workspace(workspace: Path, *, cursor_bin: str | None = None) -> dict:
    """Try to open a folder in Cursor; never creates or restores a chat session."""
    workspace = Path(workspace)
    found = cu.detect_cursor_cli(cursor_bin)
    result = {
        "requested": True,
        "opened": False,
        "mode": "none",
        "workspace": str(workspace),
        "native_session": False,
    }
    if not workspace.is_dir():
        result["error"] = "workspace_missing"
        result["note"] = "Cursor 工作区目录不存在。"
        return result
    evidence = pc.project_code_evidence(workspace)
    if not evidence.get("has_project_code"):
        result["error"] = "project_code_required"
        result["note"] = "该目录不包含项目源码，不会作为 Cursor 项目打开。"
        return result
    if not found.get("found") or not found.get("path"):
        result["error"] = "cursor_not_found"
        result["note"] = "没有找到 Cursor 可执行文件；工作区已恢复，可手动打开。"
        return result
    exe = str(found["path"])
    if exe.lower().endswith((".cmd", ".bat")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, "-n", str(workspace)]
    else:
        command = [exe, "-n", str(workspace)]
    try:
        subprocess.Popen(
            command,
            cwd=str(workspace),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        result["error"] = "cursor_failed"
        result["detail"] = str(exc)
        return result
    result.update(
        {
            "opened": True,
            "mode": "cursor_CLI_or_GUI",
            "exe": exe,
            "note": "只打开工作区文件夹；不创建或接管 Cursor 原生聊天会话。",
        }
    )
    return result


def open_antigravity_workspace(
    workspace: Path, *, antigravity_bin: str | None = None
) -> dict:
    """Try to open a folder in Antigravity; never creates a native conversation."""
    workspace = Path(workspace)
    found = ag.detect_antigravity_cli(antigravity_bin)
    result = {
        "requested": True,
        "opened": False,
        "mode": "none",
        "workspace": str(workspace),
        "native_session": False,
    }
    if not workspace.is_dir():
        result["error"] = "workspace_missing"
        result["note"] = "Antigravity 工作区目录不存在。"
        return result
    evidence = pc.project_code_evidence(workspace)
    if not evidence.get("has_project_code"):
        result["error"] = "project_code_required"
        result["note"] = "该目录不包含项目源码，不会作为 Antigravity 项目打开。"
        return result
    if not found.get("found") or not found.get("path"):
        result["error"] = "antigravity_not_found"
        result["note"] = "没有找到 Antigravity 可执行文件；工作区已恢复，可手动打开。"
        return result
    exe = str(found["path"])
    if exe.lower().endswith((".cmd", ".bat")):
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, str(workspace)]
    else:
        command = [exe, str(workspace)]
    try:
        subprocess.Popen(
            command,
            cwd=str(workspace),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as exc:
        result["error"] = "antigravity_failed"
        result["detail"] = str(exc)
        return result
    result.update(
        {
            "opened": True,
            "mode": "antigravity_cli_or_gui",
            "exe": exe,
            "note": "只打开工作区文件夹；不自动创建 Antigravity 原生对话。",
        }
    )
    return result


def _attach_native_workspace(
    passport: Path,
    repo: Path,
    workspace_root: Path | None,
    *,
    target: str,
    source: str,
    label: str,
    open_workspace: bool = False,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    native_bin: str | None = None,
) -> dict:
    import agenttransfer as at
    import host_integrations as hi

    passport = Path(passport).resolve()
    bundle, manifest, agent, git_info, has_handoff = _load_attach_bundle(
        passport, allow_missing_handoff=True, allow_missing_git=True
    )
    inspect_report = inspect_passport(passport)
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise AttachError(
            "not_directory",
            "目标工作目录不存在或不是目录。",
            {"repo": str(repo)},
        )
    evidence = pc.project_code_evidence(repo)
    if not evidence.get("has_project_code"):
        raise AttachError(
            "project_code_required",
            "目标目录不包含项目源码，不能作为真实项目交接工作区。",
            {"repo": str(repo), "sample_files": evidence.get("sample_files") or []},
        )
    is_git_repo = bool(evidence.get("is_git"))
    if is_git_repo and git_info["requires_accept"] and not accept_git_snapshot:
        version_state = git_info.get("version_state") or (
            "unknown"
            if not git_info.get("session_git_sha")
            else ("match" if git_info.get("historical_match") else "mismatch")
        )
        if version_state == "unknown":
            message = (
                "本次会话没有记录交接时的代码提交编号，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        elif version_state == "mismatch":
            message = (
                "当前项目代码版本与会话记录的版本不同，但交接包包含需要确认的代码修改。"
                "确认后才会将这些修改应用到当前项目的新工作区，不会修改原项目。"
            )
        else:
            message = "交接包包含需要确认的代码修改；确认后才恢复到新工作区。"
        raise AttachError(
            "git_snapshot_requires_accept",
            message,
            {
                "snapshot_origin": git_info["origin"],
                "version_state": version_state,
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "dirty_layers": git_info["dirty_layers"],
            },
        )
    root = (
        Path(workspace_root).resolve()
        if workspace_root
        else (repo.parent / "agentpassport-workspaces").resolve()
    )
    try:
        root.relative_to(repo)
        inside_repo = True
    except ValueError:
        inside_repo = False
    if root == repo or inside_repo:
        raise AttachError(
            "workspace_root_inside_repo",
            "隔离工作区不能建在原仓库内部；请选择仓库外的目录。",
            {"workspace_root": str(root), "repo": str(repo)},
        )
    if root.exists() and not root.is_dir():
        raise AttachError(
            "bad_workspace_root",
            "工作区根路径已存在，但不是目录。",
            {"workspace_root": str(root)},
        )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise AttachError(
            "workspace_root_unwritable",
            f"无法创建工作区根目录: {root}",
            {"detail": str(exc)},
        ) from exc
    handoff = bundle["handoff"]
    handoff_dir = root / at.safe_handoff_dir(handoff["handoff_id"])
    if handoff_dir.exists():
        raise AttachError(
            "workspace_exists",
            "该 Passport 的隔离工作区已存在；请换一个工作区根目录或先人工处理旧目录。",
            {"target": str(handoff_dir)},
        )
    lock_held, lock_path = at.acquire_apply_lock(root, handoff["handoff_id"])
    if not lock_held:
        raise AttachError(
            "workspace_locked",
            "无法取得该工作区的 attach 锁；未改动任何文件。",
            {"lock": str(lock_path)},
        )
    worktree = handoff_dir / "worktree"
    materials = handoff_dir / "materials"
    created_worktree = False
    created_handoff = False
    snapshot_scan = None
    baseline = None
    repo_before = {"head": None, "status": None}
    repo_after = {"head": None, "status": None}
    steps: list[dict] = []
    diffs: list[str] = []
    open_result = {
        "requested": False,
        "opened": False,
        "mode": "none",
        "reason": "not_requested",
        "workspace": str(worktree),
        "native_session": False,
    }
    try:
        if is_git_repo:
            try:
                info = at.repo_info(repo)
                repo_before = {
                    "head": info["head"],
                    "status": at.status_sets(repo),
                }
                if git_info["origin"] == "missing":
                    identity = {
                        "result": "skipped",
                        "reason": "runtime_git_missing",
                        "local_head": info["head"],
                    }
                    baseline = info["head"]
                else:
                    identity = at.check_identity(repo, git_info["apply_handoff"], info)
                    if identity["result"] == "wrong_repository":
                        raise AttachError(
                            "repository_mismatch",
                            "目标仓库与 Passport 的源仓库身份不匹配。",
                            {
                                "source_root_commit": identity.get("source_root_commit"),
                                "local_root_commits": identity.get("local_root_commits"),
                            },
                        )
                    if identity["result"] == "baseline_missing":
                        raise AttachError(
                            "baseline_missing",
                            "目标仓库缺少 Passport 的基线提交，无法创建隔离工作区。",
                            {"source_baseline": identity.get("source_baseline")},
                        )
                    baseline = git_info["apply_handoff"]["git_scene"]["baseline_commit"]["sha"]
            except AttachError:
                raise
            except Exception as exc:
                raise AttachError(
                    "repo_error",
                    f"读取目标仓库失败: {exc}",
                    {"repo": str(repo)},
                ) from exc
        else:
            identity = {
                "result": "not_applicable",
                "reason": "non_git_project_file_snapshot",
                "mode": "non_git_file_snapshot",
            }
        try:
            handoff_dir.mkdir(parents=True, exist_ok=False)
            created_handoff = True
            if is_git_repo:
                at.run_git(repo, "worktree", "add", "--detach", str(worktree), baseline)
                created_worktree = True
                if git_info["origin"] != "missing":
                    if git_info["applied"] != "clean_snapshot":
                        steps = at.apply_worktree_layers(
                            repo,
                            worktree,
                            bundle,
                            git_info["apply_handoff"],
                            handoff_dir / "apply",
                        )
                    diffs = at.compare_scene_exact(
                        worktree, git_info["apply_handoff"], bundle
                    )
                    if diffs:
                        raise AttachError(
                            "scene_mismatch",
                            "恢复后逐层复核不一致。",
                            {"diffs": diffs[:10]},
                        )
            else:
                snapshot_scan = _copy_non_git_project_snapshot(repo, worktree)
                identity.update(
                    {
                        "file_count": snapshot_scan["file_count"],
                        "total_bytes": snapshot_scan["total_bytes"],
                        "excluded_count": len(snapshot_scan.get("excluded") or []),
                        "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                    }
                )
            material_files = _write_workspace_only_materials(
                passport,
                worktree,
                materials,
                agent,
                manifest,
                inspect_report,
                target=target,
                handoff_mode="project" if has_handoff else "workspace_only",
            )
            env_report = ec.check_env(worktree, handoff if has_handoff else None)
            pc.write_json_atomic(handoff_dir / ec.ENV_CHECK_NAME, env_report)
            if target == "cursor_workspace":
                mcp = hi.configure_cursor_mcp(
                    worktree,
                    passport,
                    passport_id=manifest["passport_id"],
                    backup_dir=handoff_dir / "mcp-backup",
                )
            else:
                mcp = hi.configure_antigravity_workspace_mcp(
                    worktree,
                    passport,
                    passport_id=manifest["passport_id"],
                    backup_dir=handoff_dir / "mcp-backup",
                )
            if open_workspace:
                if target == "cursor_workspace":
                    open_result = open_cursor_workspace(
                        worktree, cursor_bin=native_bin
                    )
                else:
                    open_result = open_antigravity_workspace(
                        worktree, antigravity_bin=native_bin
                    )
                open_result["requested"] = True
            if is_git_repo:
                repo_after = {
                    "head": at.repo_info(repo)["head"],
                    "status": at.status_sets(repo),
                }
        except AttachError:
            raise
        except Exception as exc:
            raise AttachError(
                "attach_failed",
                f"恢复 {label} 工作区失败: {exc}",
                {"workspace": str(handoff_dir)},
            ) from exc

        same_model, source_model, target_model_block = _resolve_target_model(
            agent.get("model"), target_model, target_model_provider
        )
        identity_continuity = _identity_continuity(agent)
        warnings = _attach_warnings(
            inspect_report,
            target=target,
            same_model=same_model,
            source_model=source_model,
            target_model=target_model_block,
            identity=identity,
            open_result=open_result,
        )
        warnings += ["native_session_not_created", f"{source}_workspace_only"]
        if not has_handoff:
            warnings.append("workspace_only_no_handoff")
        if env_report["status"] != "ok":
            warnings.append("env_missing")
        if git_info["origin"] == "missing":
            warnings.append("runtime_git_missing")
        if git_info["origin"] == "current_repo_snapshot":
            if git_info.get("historical_match") is False:
                warnings.append("git_historical_match_false")
            elif git_info.get("historical_match") is None:
                warnings.append("git_historical_match_unknown")
            if git_info["requires_accept"] and accept_git_snapshot:
                if git_info.get("historical_match") is False:
                    warnings.append("git_snapshot_history_mismatch_accepted")
                else:
                    warnings.append("git_snapshot_unknown_history_accepted")
            if git_info.get("untracked_excluded"):
                warnings.append("git_snapshot_untracked_excluded")
        if not is_git_repo:
            warnings += ["non_git_project_file_snapshot", "non_git_project_no_git_baseline"]
            if (snapshot_scan or {}).get("limit_excluded"):
                warnings.append("project_snapshot_limit_excluded_files")
            if git_info["origin"] != "missing":
                warnings.append("source_git_layers_not_applied_non_git_project")
        for warning in mcp.get("warnings") or []:
            warnings.append(warning)
        warnings = list(dict.fromkeys(warnings))
        attached_at = pc.now_iso()
        integration = {
            "status": mcp.get("status"),
            "config_surface": (
                "cursor_project_mcp_json"
                if target == "cursor_workspace"
                else "antigravity_workspace_mcp_json"
            ),
            "config_path": mcp.get("mcp_config"),
            "written": mcp.get("status") in ("configured", "unchanged"),
            "backup": mcp.get("backup"),
            "sidecar": mcp.get("sidecar"),
            "check": mcp.get("check"),
            "reason": None if mcp.get("status") in ("configured", "unchanged") else mcp.get("status"),
            "warnings": mcp.get("warnings") or [],
            "server_name": mcp.get("server"),
        }
        integration_key = (
            "cursor_integration"
            if target == "cursor_workspace"
            else "antigravity_integration"
        )
        report = {
            "report_version": "agentpassport.attach.v1",
            "attach_id": _attach_id(manifest, target, attached_at),
            "attached_at": attached_at,
            "passport_id": manifest.get("passport_id"),
            "agent_id": agent.get("agent_id"),
            "target": target,
            "native_session": False,
            "native_session_created": False,
            "session_injection": "none",
            "workspace_only": True,
            "handoff_mode": "project" if has_handoff else "workspace_only",
            "workspace_mode": "isolated" if is_git_repo else "file_snapshot",
            "git_restored": bool(is_git_repo),
            "same_model": same_model,
            "identity_continuity": identity_continuity,
            "fidelity": manifest["fidelity"],
            "layers": _attach_layers(inspect_report),
            "snapshot_origin": git_info["origin"] if is_git_repo else "non_git_file_snapshot",
            "runtime_git_applied": git_info["runtime_git_applied"],
            "applied": git_info["applied"] if is_git_repo else "file_snapshot_copy",
            "applied_base": git_info["applied_base"] if is_git_repo else "current_tree_snapshot",
            "dirty_layers": git_info["dirty_layers"] if is_git_repo else [],
            "session_git_sha": git_info.get("session_git_sha"),
            "historical_match": git_info.get("historical_match") if is_git_repo else None,
            "model": {
                "source": source_model,
                "target": target_model_block,
                "same": same_model,
            },
            "warnings": warnings,
            "missing": inspect_report.get("missing") or [],
            "missing_layers": mv.from_passport(
                manifest["fidelity"], env_report, handoff if has_handoff else None
            ),
            "passport": str(passport),
            "source_kind": manifest.get("source", {}).get("kind"),
            "workspace": str(worktree),
            "workspace_root": str(root),
            "materials_dir": str(materials),
            "agents_md": {
                "path": str(worktree / "AGENTS.md"),
                "written": False,
                "reason": "宿主规则文件由 attach_dispatch 写出",
            },
            "env": ec.summary(env_report),
            "env_check_path": str(handoff_dir / ec.ENV_CHECK_NAME),
            "materials": material_files,
            "files": material_files,
            "report_path": str(handoff_dir / ATTACH_REPORT_NAME),
            "project_snapshot": (
                {
                    "mode": "non_git_file_snapshot",
                    "source_project": str(repo),
                    "file_count": snapshot_scan["file_count"],
                    "total_bytes": snapshot_scan["total_bytes"],
                    "excluded_count": len(snapshot_scan.get("excluded") or []),
                    "limit_excluded": snapshot_scan.get("limit_excluded") or 0,
                }
                if snapshot_scan is not None
                else None
            ),
            "git": {
                "baseline": baseline,
                "snapshot_origin": git_info["origin"],
                "session_git_sha": git_info.get("session_git_sha"),
                "current_head": git_info.get("current_head"),
                "historical_match": git_info.get("historical_match"),
                "accepted_snapshot": bool(
                    is_git_repo and git_info["requires_accept"] and accept_git_snapshot
                ),
                "layers": steps,
                "diffs_after": diffs,
                "restored": bool(is_git_repo),
                "mode": "git_worktree" if is_git_repo else "non_git_file_snapshot",
            },
            "git_restore": {
                "applied": git_info["applied"] if is_git_repo else "file_snapshot_copy",
                "baseline": baseline,
                "diffs": diffs,
                "clean_snapshot": bool(
                    is_git_repo and git_info["applied"] == "clean_snapshot"
                ),
            },
            integration_key: integration,
            "open": open_result,
            "original_repo": {
                "before": repo_before,
                "after": repo_after,
                "head_unchanged": repo_before["head"] == repo_after["head"],
                "status_unchanged": repo_before["status"] == repo_after["status"],
            },
            "identity": identity,
        }
        pc.write_json_atomic(handoff_dir / ATTACH_REPORT_NAME, report)
        return report
    except Exception:
        if created_worktree:
            try:
                at.cleanup_created_worktree(repo, worktree)
            except Exception:
                pass
        elif created_handoff:
            shutil.rmtree(handoff_dir, ignore_errors=True)
        raise
    finally:
        at.release_apply_lock(lock_path, lock_held)


def attach_cursor_workspace(
    passport: Path,
    repo: Path,
    workspace_root: Path | None = None,
    *,
    open_workspace: bool = False,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    cursor_bin: str | None = None,
) -> dict:
    """Restore a Cursor Passport into an isolated worktree / file snapshot."""
    return _attach_native_workspace(
        passport,
        repo,
        workspace_root,
        target="cursor_workspace",
        source="cursor",
        label="Cursor",
        open_workspace=open_workspace,
        accept_git_snapshot=accept_git_snapshot,
        target_model=target_model,
        target_model_provider=target_model_provider,
        native_bin=cursor_bin,
    )


def attach_antigravity_workspace(
    passport: Path,
    repo: Path,
    workspace_root: Path | None = None,
    *,
    open_workspace: bool = False,
    accept_git_snapshot: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    antigravity_bin: str | None = None,
) -> dict:
    """Restore an Antigravity Passport into an isolated worktree / file snapshot."""
    return _attach_native_workspace(
        passport,
        repo,
        workspace_root,
        target="antigravity_workspace",
        source="antigravity",
        label="Antigravity",
        open_workspace=open_workspace,
        accept_git_snapshot=accept_git_snapshot,
        target_model=target_model,
        target_model_provider=target_model_provider,
        native_bin=antigravity_bin,
    )


def _prepare_plain_output(out: Path) -> Path:
    out = Path(out)
    if out.exists():
        if not out.is_dir():
            raise AttachError(
                "output_not_directory", f"输出路径不是目录: {out}", {"out": str(out)}
            )
        if any(out.iterdir()):
            raise AttachError(
                "output_not_empty",
                "输出目录非空；为避免覆盖已有内容，拒绝创建普通工作区。",
                {"out": str(out)},
            )
        return out
    try:
        out.mkdir(parents=True)
    except OSError as exc:
        raise AttachError(
            "output_unwritable", f"无法创建输出目录: {out}", {"detail": str(exc)}
        ) from exc
    return out


def prepare_plain_workspace(
    passport: Path,
    out: Path,
    *,
    target: str,
    include_agents_md: bool = True,
) -> dict:
    """Create a plain (no Git restore) workspace with handoff materials."""
    raise AttachError(
        "project_required",
        "已停止生成仅包含交接材料的普通工作区；三端接手只支持关联包含项目源码的真实项目目录。",
        {"target": target, "out": str(out)},
    )
    import agenttransfer as at

    passport = Path(passport).resolve()
    bundle, manifest, agent, git_info, has_handoff = _load_attach_bundle(
        passport, allow_missing_handoff=True, allow_missing_git=True
    )
    inspect_report = inspect_passport(passport)
    handoff = bundle.get("handoff") if isinstance(bundle.get("handoff"), dict) else None
    handoff_id = (
        (handoff or {}).get("handoff_id")
        or manifest.get("passport_id")
        or "passport"
    )
    out = _prepare_plain_output(Path(out).expanduser().resolve())
    handoff_dir = out / at.safe_handoff_dir(handoff_id)
    if handoff_dir.exists():
        raise AttachError(
            "workspace_exists",
            "该 Passport 的普通工作区已存在；请换一个输出目录或先人工处理旧目录。",
            {"target": str(handoff_dir)},
        )
    try:
        handoff_dir.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise AttachError(
            "output_unwritable",
            f"无法创建普通工作区目录: {handoff_dir}",
            {"detail": str(exc)},
        ) from exc
    workspace = handoff_dir / "workspace"
    materials = handoff_dir / "materials"
    try:
        workspace.mkdir(parents=True, exist_ok=False)
        material_files = _write_workspace_only_materials(
            passport,
            workspace,
            materials,
            agent,
            manifest,
            inspect_report,
            target=target,
            handoff_mode="project" if has_handoff else "workspace_only",
        )
        if has_handoff and include_agents_md:
            agents_md = at.install_agents_md(workspace, handoff, None, materials)
        else:
            agents_md = {
                "path": str(workspace / at.AGENTS_MD_NAME),
                "written": False,
                "reason": "没有 project/handoff.json，未生成 AGENTS.md。"
                if not has_handoff
                else "plain workspace 未写 AGENTS.md。",
            }
        env_report = ec.check_env(workspace, handoff if has_handoff else None)
        pc.write_json_atomic(handoff_dir / ec.ENV_CHECK_NAME, env_report)
    except AttachError:
        shutil.rmtree(handoff_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(handoff_dir, ignore_errors=True)
        raise AttachError(
            "attach_failed",
            f"创建普通工作区失败: {exc}",
            {"workspace": str(handoff_dir)},
        ) from exc
    return {
        "passport": passport,
        "bundle": bundle,
        "manifest": manifest,
        "agent": agent,
        "git_info": git_info,
        "has_handoff": has_handoff,
        "handoff": handoff,
        "inspect_report": inspect_report,
        "out": out,
        "handoff_dir": handoff_dir,
        "workspace": workspace,
        "materials": materials,
        "material_files": material_files,
        "agents_md": agents_md,
        "env_report": env_report,
    }


def attach_plain_workspace(
    passport: Path,
    target: str,
    out: Path,
    *,
    open_workspace: bool = False,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    claude_bin: str | None = None,
) -> dict:
    """Attach TRAE/Claude into a plain workspace without restoring Git."""
    raise AttachError(
        "project_required",
        "已停止生成仅包含交接材料的普通工作区；请使用真实项目目录（Git 隔离 worktree 或完整源码快照）。",
        {"target": target, "out": str(out)},
    )
    if target not in ("trae_workspace", "claude_workspace"):
        raise AttachError(
            "bad_target",
            "普通工作区只支持 trae_workspace 或 claude_workspace。",
            {"target": target},
        )
    prep = prepare_plain_workspace(passport, out, target=target)
    passport = prep["passport"]
    manifest = prep["manifest"]
    agent = prep["agent"]
    git_info = prep["git_info"]
    has_handoff = prep["has_handoff"]
    handoff = prep["handoff"]
    inspect_report = prep["inspect_report"]
    handoff_dir = prep["handoff_dir"]
    workspace = prep["workspace"]
    materials = prep["materials"]
    material_files = prep["material_files"]
    agents_md = prep["agents_md"]
    env_report = prep["env_report"]
    same_model, source_model, target_model_block = _resolve_target_model(
        agent.get("model"), target_model, target_model_provider
    )
    identity_continuity = _identity_continuity(agent)
    open_result = (
        open_trae_workspace(workspace)
        if open_workspace and target == "trae_workspace"
        else {
            "requested": bool(open_workspace and target == "trae_workspace"),
            "opened": False,
            "mode": "none",
            "reason": "not_requested",
            "workspace": str(workspace),
            "native_session": False,
        }
    )
    identity = {
        "result": "skipped",
        "reason": "plain_workspace_no_git_restore",
        "git_restored": False,
    }
    warnings = _attach_warnings(
        inspect_report,
        target=target,
        same_model=same_model,
        source_model=source_model,
        target_model=target_model_block,
        identity=identity,
        open_result=open_result,
    )
    warnings += ["plain_workspace_no_git_restore", "plain_workspace_no_worktree"]
    if not has_handoff:
        warnings.append("workspace_only_no_handoff")
    if env_report["status"] != "ok":
        warnings.append("env_missing")
    missing_layers = mv.from_passport(
        manifest["fidelity"], env_report, handoff if has_handoff else None
    )
    missing_layers = [
        item for item in missing_layers if item.get("layer") != "runtime_git"
    ]
    missing_layers.append(
        mv._item(
            "runtime_git",
            "missing",
            "普通工作区模式未恢复 Git 现场：未创建隔离 worktree，也未应用 Git 补丁。",
        )
    )
    claude_integration = None
    if target == "claude_workspace":
        from claude_integrations import install_project_mcp

        try:
            mcp = install_project_mcp(
                workspace,
                passport,
                manifest["passport_id"],
                claude_bin=claude_bin,
                backup_dir=handoff_dir / "mcp-backup",
            )
        except Exception as exc:
            warnings.append("claude_mcp_config_failed")
            claude_integration = {
                "config_path": None,
                "written": False,
                "reason": f"{type(exc).__name__}: {exc}",
                "warnings": ["claude_mcp_config_failed"],
            }
        else:
            warnings += list(mcp.get("warnings") or [])
            claude_integration = {
                "config_surface": mcp.get("config_surface"),
                "config_path": mcp.get("config_path"),
                "written": mcp.get("written"),
                "backup": mcp.get("backup"),
                "check": mcp.get("check"),
                "reason": mcp.get("reason"),
                "warnings": mcp.get("warnings") or [],
                "server_name": mcp.get("server_name"),
            }
    warnings = list(dict.fromkeys(warnings))
    attached_at = pc.now_iso()
    report = {
        "report_version": "agentpassport.attach.v1",
        "attach_id": _attach_id(manifest, target, attached_at),
        "attached_at": attached_at,
        "passport_id": manifest.get("passport_id"),
        "agent_id": agent.get("agent_id"),
        "target": target,
        "workspace_mode": "plain",
        "git_restored": False,
        "native_session": False,
        "native_session_created": False,
        "session_injection": "none",
        "workspace_only": True,
        "handoff_mode": "project" if has_handoff else "workspace_only",
        "same_model": same_model,
        "identity_continuity": identity_continuity,
        "fidelity": manifest["fidelity"],
        "layers": _attach_layers(inspect_report),
        "snapshot_origin": git_info.get("origin"),
        "runtime_git_applied": False,
        "applied": "not_restored_plain_workspace",
        "applied_base": "none",
        "dirty_layers": [],
        "session_git_sha": git_info.get("session_git_sha"),
        "historical_match": None,
        "model": {
            "source": source_model,
            "target": target_model_block,
            "same": same_model,
        },
        "warnings": warnings,
        "missing": inspect_report.get("missing") or [],
        "missing_layers": missing_layers,
        "passport": str(passport),
        "source_kind": manifest.get("source", {}).get("kind"),
        "workspace": str(workspace),
        "workspace_root": str(prep["out"]),
        "materials_dir": str(materials),
        "agents_md": agents_md,
        "env": ec.summary(env_report),
        "env_check_path": str(handoff_dir / ec.ENV_CHECK_NAME),
        "files": material_files,
        "report_path": str(handoff_dir / ATTACH_REPORT_NAME),
        "git": {
            "baseline": None,
            "snapshot_origin": git_info.get("origin"),
            "restored": False,
            "reason": "plain_workspace_no_git_restore",
            "layers": [],
            "diffs_after": [],
        },
        "identity": identity,
        "open": open_result,
    }
    if target == "claude_workspace":
        report["materials"] = material_files
        report["claude_integration"] = claude_integration
    else:
        report["materials"] = str(materials)
    pc.write_json_atomic(handoff_dir / ATTACH_REPORT_NAME, report)
    return report


def attach_codex_thread(
    passport: Path,
    repo: Path,
    *,
    out: Path | None = None,
    codex_bin: str | Path | None = None,
    codex_home: Path | None = None,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    dry_run: bool = False,
    timeout: float = 120.0,
    context_options: dict | None = None,
    prebuilt_context_plan: dict | None = None,
    workspace_mode: str = "direct",
) -> dict:
    """Create a NEW Codex app-server thread and inject Passport history.

    This is intentionally not a resume: it never calls `thread/resume`,
    `turn/start`, `codex resume/fork/queue`, and it never replays tools.
    """
    import codex_native as cn

    passport = Path(passport).resolve()
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise AttachError(
            "not_directory",
            "目标工作目录不存在或不是目录。",
            {"repo": str(repo)},
        )
    inspect_report = inspect_passport(passport)
    manifest = pc.read_json(passport / "manifest.json")
    agent = pc.read_json(passport / "agent.json")
    target = "codex_thread"
    try:
        plan = cn.build_plan(
            passport,
            repo,
            manifest,
            agent,
            target_model=target_model,
            target_model_provider=target_model_provider,
            context_options=context_options,
            prebuilt_context_plan=prebuilt_context_plan,
            workspace_mode=workspace_mode,
        )
    except cn.CodexNativeError as exc:
        raise AttachError(exc.code, str(exc), exc.details) from exc

    same_model, source_model, target_model_block = _resolve_target_model(
        agent.get("model"), target_model, target_model_provider
    )
    identity_continuity = _identity_continuity(agent)
    warnings = _attach_warnings(
        inspect_report,
        target=target,
        same_model=same_model,
        source_model=source_model,
        target_model=target_model_block,
    )
    warnings = list(dict.fromkeys(warnings + list(plan.get("warnings") or [])))
    desktop_labels = cn.build_desktop_thread_labels(
        agent,
        manifest,
        injected_items=plan["item_count"],
        item_count=plan["item_count"],
    )
    if dry_run:
        warnings.append("dry_run")

    handoff_path = passport / pc.PROJECT_DIR / "handoff.json"
    handoff_doc = None
    if handoff_path.is_file():
        try:
            handoff_doc = json.loads(handoff_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            handoff_doc = None
    env_report = ec.check_env(repo, handoff_doc)
    if env_report["status"] != "ok":
        warnings.append("env_missing")
    warnings = list(dict.fromkeys(warnings))

    attached_at = pc.now_iso()
    report = {
        "report_version": "agentpassport.attach.v1",
        "attach_id": _attach_id(manifest, target, attached_at),
        "attached_at": attached_at,
        "passport_id": manifest.get("passport_id"),
        "agent_id": agent.get("agent_id"),
        "target": target,
        "native_session": False,
        "native_session_created": False,
        "session_injection": "none",
        "workspace_only": False,
        "handoff_mode": (
            "project"
            if (passport / pc.PROJECT_DIR / "handoff.json").is_file()
            else "workspace_only"
        ),
        "same_model": same_model,
        "identity_continuity": identity_continuity,
        "fidelity": manifest["fidelity"],
        "layers": _attach_layers(inspect_report),
        "model": {"source": source_model, "target": target_model_block, "same": same_model},
        "warnings": warnings,
        "missing": inspect_report.get("missing") or [],
        "missing_layers": mv.from_passport(manifest["fidelity"], env_report, handoff_doc),
        "passport": str(passport),
        "source_kind": (manifest.get("source") or {}).get("kind"),
        "repo": str(repo),
        "original_session_id": plan.get("source_session_id"),
        "dry_run": bool(dry_run),
        "env": ec.summary(env_report),
        "native_thread": {
            "created": False,
            "thread_id": None,
            "cwd": str(repo),
            "ephemeral": False,
            "name": desktop_labels["name"],
            "preview": desktop_labels["preview"],
            "desktop": {
                "applied": False,
                "name_set": False,
                "preview_set": False,
                "goal_cleared": False,
                "listed": None,
                "errors": [],
            },
        },
        "injection": {
            "method": "thread/inject_items",
            "executed": False,
            "item_count": plan["item_count"],
            "item_counts": plan["item_counts"],
            "skipped": plan["skipped"],
            "batches": plan["batch_count"],
            "injected": 0,
            "plan_sha256": plan["plan_sha256"],
            "base_instructions": plan["base_instructions"],
            "developer_instructions": plan["developer_instructions"],
            "tool_items": "unverified",
            "readback": "unavailable",
            "readback_counts": {
                "count": 0,
                "expected": plan["item_count"],
                "pages": 0,
                "truncated": False,
                "item_types": {},
            },
            "canary": "not_run",
        },
        "full_agent_transfer": False,
        "report_path": None,
        "context_plan": plan.get("context_plan") or {},
        "budget": plan.get("budget") or {},
        "entry_channels": (plan.get("context_plan") or {}).get("entry_channels") or [],
        "availability": {
            "workspace_prepared": bool(repo.is_dir()),
            "entry_exists": False,
            "content_loaded": "unknown",
            "history_tools_callable": "unknown",
            "first_reply": "not_run",
            "multi_turn_chat": "not_run",
            "development_task": "not_run",
        },
    }

    if not dry_run:
        client = cn.CodexAppServerClient(
            codex_bin=codex_bin,
            codex_home=codex_home,
            cwd=repo,
            timeout=timeout,
        )
        desktop_result = None
        try:
            execution = cn.execute_plan(plan, client, timeout=timeout)
            readback = cn.read_thread_items(
                client, execution["thread_id"], timeout=timeout
            )
            if getattr(client, "supports_desktop_metadata", False):
                desktop_result = cn.make_thread_desktop_visible(
                    client,
                    execution["thread_id"],
                    name=desktop_labels["name"],
                    preview=desktop_labels["preview"],
                    timeout=timeout,
                )
        except cn.CodexNativeError as exc:
            raise AttachError(exc.code, str(exc), exc.details) from exc
        finally:
            client.close()
        report["native_session_created"] = True
        report["session_injection"] = "new_thread_items"
        report["native_thread"] = {
            "created": True,
            "thread_id": execution["thread_id"],
            "cwd": str(repo),
            "ephemeral": False,
            "name": desktop_labels["name"],
            "preview": desktop_labels["preview"],
            "desktop": desktop_result
            or report["native_thread"]["desktop"],
        }
        if desktop_result is not None:
            if desktop_result.get("listed") is not True:
                warnings.append("codex_desktop_visibility_unverified")
            if desktop_result.get("errors"):
                warnings.append("codex_desktop_metadata_partial")
            report["warnings"] = list(dict.fromkeys(warnings))
        report["injection"]["executed"] = True
        report["injection"]["injected"] = execution["injected_items"]
        report["injection"]["batches"] = execution["batches"]
        report["injection"]["tool_items"] = (
            "accepted"
            if (plan["item_counts"].get("function_call") or 0) > 0
            or (plan["item_counts"].get("function_call_output") or 0) > 0
            else "messages_only"
        )
        report["injection"]["readback"] = (
            "partial"
            if readback["status"] == "verified"
            and readback["count"] < plan["item_count"]
            else readback["status"]
        )
        report["injection"]["readback_counts"] = {
            "count": readback["count"],
            "expected": plan["item_count"],
            "pages": readback["pages"],
            "truncated": readback["truncated"],
            "item_types": readback["item_types"],
        }

    if out is not None:
        out = Path(out)
        if out.exists() and not out.is_dir():
            raise AttachError(
                "output_not_directory", f"输出路径不是目录: {out}", {"out": str(out)}
            )
        try:
            out.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise AttachError(
                "output_unwritable", f"无法创建输出目录: {out}", {"detail": str(exc)}
            ) from exc
        report["report_path"] = str(out / ATTACH_REPORT_NAME)
        report["env_check_path"] = str(out / ec.ENV_CHECK_NAME)
        pc.write_json_atomic(out / ec.ENV_CHECK_NAME, env_report)
        pc.write_json_atomic(out / ATTACH_REPORT_NAME, report)
    return report


# ---------------------------------------------------------------------------
# Fidelity reporting
# ---------------------------------------------------------------------------


FIDELITY_LAYER_NAMES = (
    "identity",
    "conversation",
    "tool_trace",
    "tool_results",
    "approvals",
    "runtime_git",
    "runtime_env",
    "memory",
    "policy",
    "system_prompt",
    "model",
)

# A layer may only claim transfer readiness with these statuses. Everything
# else (missing / partial / unavailable / metadata-only) keeps the summary
# false instead of overclaiming a complete agent transfer.
TRANSFER_READY_LAYER_STATUSES = {
    "identity": ("full",),
    "conversation": ("full",),
    "tool_trace": ("full",),
    "tool_results": ("full",),
    "approvals": ("full",),
    "runtime_git": ("full",),
    "runtime_env": ("names_only", "full"),
    "memory": ("full", "overlay"),
    "policy": ("full", "overlay"),
    "system_prompt": ("full",),
    "model": ("known",),
}

_FLAT_LAYER_STATUSES = {
    "conversation": ("full", "partial", "missing", "unavailable"),
    "tool_trace": ("full", "partial", "missing", "unavailable"),
    "runtime_git": ("full", "partial", "missing", "unavailable"),
    "runtime_env": ("names_only", "missing", "full", "unavailable"),
    "system_prompt": ("full", "partial", "missing", "unavailable"),
}


_FLAT_LAYER_KEYS = {
    "conversation": "messages",
    "tool_trace": "tool_calls",
    "runtime_git": "runtime_git",
    "runtime_env": "runtime_env",
    "system_prompt": "system_prompt",
}


def _flat_layer_value(fidelity: dict, layer: str) -> str:
    key = _FLAT_LAYER_KEYS.get(layer, layer)
    value = fidelity.get(key)
    allowed = _FLAT_LAYER_STATUSES.get(layer, ())
    return value if value in allowed else "missing"


def default_fidelity_layers(fidelity: dict) -> dict:
    """Build default layers for an old passport that only has flat fidelity.

    Unknown separation (e.g. tool_trace vs tool_results) defaults to `missing`
    rather than being guessed from a combined legacy field.
    """
    identity = fidelity.get("identity")
    return {
        "identity": {
            "status": "source_metadata_only" if identity == "source" else "missing",
            "source": "manifest_fidelity_summary",
            "missing": (
                ["system_prompt", "goals", "capabilities"]
                if identity == "source"
                else ["native_agent_identity", "system_prompt", "goals", "capabilities"]
            ),
        },
        "conversation": {
            "status": _flat_layer_value(fidelity, "conversation"),
            "source": "manifest_fidelity_summary",
        },
        "tool_trace": {
            "status": _flat_layer_value(fidelity, "tool_trace"),
            "source": "manifest_fidelity_summary",
            "unmapped_item_types": [],
        },
        "tool_results": {
            "status": "missing",
            "source": "manifest_fidelity_summary",
            "missing": ["tool_results_not_separated"],
        },
        "approvals": {
            "status": "missing",
            "source": "no_item_level_decision",
            "missing": ["item_level_approval"],
        },
        "runtime_git": {
            "status": _flat_layer_value(fidelity, "runtime_git"),
            "source": "manifest_fidelity_summary",
        },
        "runtime_env": {
            "status": _flat_layer_value(fidelity, "runtime_env"),
            "source": "manifest_fidelity_summary",
        },
        "memory": {
            "status": "missing",
            "source": "manifest_fidelity_summary",
            "missing": ["task", "decisions", "evidence"],
        },
        "policy": {
            "status": "missing",
            "source": "manifest_fidelity_summary",
            "missing": ["rules", "guard"],
        },
        "system_prompt": {
            "status": _flat_layer_value(fidelity, "system_prompt"),
            "source": "unavailable",
        },
        "model": {
            "status": "known" if fidelity.get("model") == "known" else "missing",
            "source": "manifest_fidelity_summary",
        },
    }


def normalize_fidelity_layers(fidelity: dict) -> dict:
    """Return all 11 layers, filling missing ones from flat fields."""
    defaults = default_fidelity_layers(fidelity)
    raw = fidelity.get("layers")
    if not isinstance(raw, dict):
        return defaults
    layers = {}
    for name in FIDELITY_LAYER_NAMES:
        layer = raw.get(name)
        if isinstance(layer, dict) and isinstance(layer.get("status"), str):
            layers[name] = layer
        else:
            layers[name] = defaults[name]
    return layers


def fidelity_layer_statuses(fidelity: dict) -> dict:
    layers = normalize_fidelity_layers(fidelity)
    return {name: layers[name]["status"] for name in FIDELITY_LAYER_NAMES}


def layer_warnings(layers: dict) -> list[str]:
    """Derive warnings from layer statuses; never from assumptions."""
    statuses = {name: layers[name]["status"] for name in FIDELITY_LAYER_NAMES}
    warnings = []
    if statuses["identity"] == "source_metadata_only":
        warnings.append("identity_metadata_only")
    if statuses["conversation"] in ("missing", "unavailable"):
        warnings.append("conversation_missing")
    elif statuses["conversation"] == "partial":
        warnings.append("conversation_partial")
    if statuses["tool_trace"] in ("missing", "unavailable"):
        warnings.append("tool_trace_missing")
    elif statuses["tool_trace"] == "partial":
        warnings.append("tool_trace_partial")
    if statuses["tool_results"] in ("missing", "unavailable"):
        warnings.append("tool_results_missing")
    elif statuses["tool_results"] == "partial":
        warnings.append("tool_results_partial")
    if statuses["approvals"] in ("missing", "unavailable"):
        warnings.append("approvals_missing")
    elif statuses["approvals"] == "partial":
        warnings.append("approvals_partial")
    if statuses["runtime_git"] in ("missing", "unavailable"):
        warnings.append("runtime_git_missing")
    if statuses["runtime_env"] in ("missing", "unavailable"):
        warnings.append("runtime_env_missing")
    if statuses["memory"] in ("missing", "unavailable"):
        warnings.append("memory_missing")
    elif statuses["memory"] == "partial":
        warnings.append("memory_partial")
    if statuses["policy"] in ("missing", "unavailable"):
        warnings.append("policy_missing")
    elif statuses["policy"] == "partial":
        warnings.append("policy_partial")
    if statuses["system_prompt"] in ("missing", "unavailable"):
        warnings.append("system_prompt_missing")
    elif statuses["system_prompt"] == "partial":
        warnings.append("system_prompt_partial")
    if statuses["model"] in ("missing", "unavailable"):
        warnings.append("model_unknown")
    return warnings


def is_full_agent_transfer(fidelity: dict) -> bool:
    statuses = fidelity_layer_statuses(fidelity)
    return all(
        statuses[name] in allowed
        for name, allowed in TRANSFER_READY_LAYER_STATUSES.items()
    )


def missing_fields(
    root: Path,
    fidelity: dict,
    agent: dict,
    turn_count: int,
    runtime: dict | None = None,
    memory_policy: dict | None = None,
) -> list[str]:
    """List every field the passport cannot substantiate, including partials."""
    runtime = runtime or runtime_report(root, fidelity)
    memory_policy = memory_policy or memory_policy_report(root)
    missing = []
    if fidelity["identity"] != "source":
        missing.append(
            f"agent_identity: {fidelity['identity']}"
            "（源未提供可核验的原生 agent 身份）"
        )
    if agent.get("display_name_source") == "unknown":
        missing.append("display_name: 占位标签，来源未知（display_name_source=unknown）")
    if agent.get("role") in (None, "", "unknown"):
        missing.append("role: unknown（源未提供 agent 角色）")
    if not agent.get("goals"):
        missing.append("goals: 未记录（源未提供 agent 目标）")
    if not agent.get("capabilities"):
        missing.append("capabilities: 未记录（源未提供能力清单）")
    if agent.get("source_host", {}).get("tool") == "multiple":
        missing.append("source_host: multiple（旧包含多个来源工具，无法指向单一宿主）")
    if fidelity["messages"] != "full":
        missing.append(f"messages: {fidelity['messages']}（会话文本不完整或缺失）")
    if fidelity["tool_calls"] != "full":
        missing.append(f"tool_calls: {fidelity['tool_calls']}（没有工具调用/结果记录）")
    if fidelity["runtime_git"] != "full":
        missing.append(f"runtime_git: {fidelity['runtime_git']}（Git 现场不完整）")
    elif runtime["git"]["status"] != "available":
        missing.append(
            "runtime/git: manifest 记录来源 full，"
            f"但已迁入材料状态为 {runtime['git']['status']}"
        )
    if runtime["env"]["status"] == "unavailable":
        missing.append("runtime_env: unavailable（没有 runtime/env.json）")
    elif fidelity["runtime_env"] == "missing":
        missing.append("runtime_env: missing（没有环境变量名）")
    else:
        missing.append(
            "runtime_env: names_only（只有 detach 进程的变量名和是否设置，未保存值）"
        )
    dependencies = runtime.get("dependencies") or {}
    if dependencies.get("status") == "unavailable":
        missing.append("runtime_dependencies: unavailable（未提供 --repo，未扫描依赖清单）")
    elif dependencies.get("status") == "missing":
        missing.append(
            "runtime_dependencies: missing（仓库根目录没有常见 manifest/lockfile）"
        )
    elif dependencies.get("status") == "partial":
        missing.append(
            "runtime_dependencies: partial（部分依赖清单因限制未捕获）"
        )
    if runtime["processes"]["status"] == "unavailable":
        missing.append("runtime_processes: unavailable（来源未提供运行中进程清单；未重放）")
    if runtime["open_files"]["status"] == "unavailable":
        missing.append("runtime_open_files: unavailable（来源未提供打开文件清单）")
    if runtime["terminal"]["status"] == "unavailable":
        missing.append("runtime_terminal: unavailable（来源未提供终端会话；未自动执行命令）")
    if memory_policy["memory"]["task"]["status"] == "unavailable":
        missing.append("memory/task: unavailable（源未提供任务）")
    decisions_status = memory_policy["memory"]["decisions"]["status"]
    if decisions_status == "missing":
        decisions_doc = _read_runtime_document(root, MEMORY_DECISIONS_PATH) or {}
        detail = decisions_doc.get("detail") or "没有可核验的决策来源。"
        missing.append(f"memory/decisions: missing（{detail}）")
    elif decisions_status == "unavailable":
        missing.append("memory/decisions: unavailable（源未提供规则）")
    if memory_policy["memory"]["evidence"]["status"] == "unavailable":
        missing.append("memory/evidence: unavailable（源未提供证据）")
    if memory_policy["policy"]["guard_status"] != "compiled":
        missing.append("policy/guard: unavailable（守卫未编译）")
    if fidelity["system_prompt"] != "full":
        if fidelity["system_prompt"] == "partial":
            missing.append(
                "system_prompt: partial（已映射 rollout base_instructions；"
                "agent 专属身份/目标/能力仍缺失）"
            )
        else:
            missing.append("system_prompt: missing（源未暴露系统提示词）")
    if fidelity["model"] != "known" or not agent.get("model", {}).get("known"):
        missing.append("model: unknown（不猜模型名）")
    if turn_count == 0:
        missing.append("session/turns.jsonl: 0 turns（没有写入会话 turn）")
    return missing


def fidelity_warnings(fidelity: dict, agent: dict, turn_count: int) -> list[str]:
    warnings = []
    if fidelity["identity"] != "source":
        warnings.append(
            "identity_legacy_unknown"
            if fidelity["identity"] == "legacy_unknown"
            else f"identity_{fidelity['identity']}"
        )
    if agent.get("display_name_source") == "unknown":
        warnings.append("display_name_unknown")
    if agent.get("source_host", {}).get("tool") == "multiple":
        warnings.append("source_host_multiple")
    if fidelity["messages"] != "full":
        warnings.append("messages_not_full")
    if fidelity["tool_calls"] == "missing":
        warnings.append("tool_calls_missing")
    if fidelity["runtime_git"] != "full":
        warnings.append("runtime_git_incomplete")
    if fidelity["runtime_env"] == "missing":
        warnings.append("runtime_env_missing")
    elif fidelity["runtime_env"] == "names_only":
        warnings.append("runtime_env_names_only")
    if fidelity["system_prompt"] != "full":
        if fidelity["system_prompt"] == "partial":
            warnings.append("system_prompt_partial")
        else:
            warnings.append("system_prompt_missing")
    if fidelity["model"] != "known":
        warnings.append("model_unknown")
    if agent.get("identity_source") != "source":
        warnings.append("agent_id_generated")
    if turn_count == 0:
        warnings.append("turns_empty")
    warnings.extend(layer_warnings(normalize_fidelity_layers(fidelity)))
    if not is_full_agent_transfer(fidelity):
        warnings.append("not_full_agent_transfer")
    return list(dict.fromkeys(warnings))


def _statement(source_kind: str, fidelity: dict) -> str:
    if source_kind == "legacy":
        return LEGACY_STATEMENT
    if is_full_agent_transfer(fidelity):
        return "manifest.fidelity 显示关键字段齐全；未记录的宿主内部状态仍不声明。"
    return "按 manifest.fidelity，本 Passport 仍有关键缺失项，不视为完整 agent 转移。"


# ---------------------------------------------------------------------------
# Real source probing (read-only)
# ---------------------------------------------------------------------------


def _norm_path(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("\\", "/")
    if text.startswith("//?/"):
        text = text[4:]
    return os.path.normcase(os.path.normpath(text))


def _path_basename(value) -> str | None:
    text = _norm_path(value)
    if not text:
        return None
    text = text.replace("\\", "/").rstrip("/")
    return text.rsplit("/", 1)[-1] or None


def _normalize_remote(value) -> str | None:
    """Normalize an origin URL for comparison; never invent a missing remote."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("\\", "/")
    if "://" in text:
        text = text.split("://", 1)[1]
        if "@" in text:
            text = text.split("@", 1)[1]
    elif "@" in text:
        text = text.split("@", 1)[1]
        if ":" in text:
            host, rest = text.split(":", 1)
            text = host + "/" + rest
    text = text.rstrip("/").lower()
    if text.endswith(".git"):
        text = text[:-4]
    return text or None


def _same_commit(left, right) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    a = left.strip().lower()
    b = right.strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))


def _overlay_project_match(thread: dict, handoff: dict) -> dict:
    """Compare Codex thread identity with an overlay handoff.

    Only observed fields are compared. Path hints are weak evidence used for
    `verified_by_cwd`; a missing remote or commit is never treated as a match.
    """
    scene = handoff.get("git_scene") or {}
    repository = scene.get("repository") or {}
    baseline = scene.get("baseline_commit") or {}
    project = (handoff.get("source_and_scope") or {}).get("project") or {}
    project_key = scene.get("project_key") or project.get("project_key")

    codex_cwd = thread.get("cwd")
    codex_sha = thread.get("git_sha")
    codex_remote = _normalize_remote(thread.get("git_origin_url"))
    overlay_remote = _normalize_remote(
        repository.get("remote_normalized")
    ) or _normalize_remote(repository.get("remote"))
    overlay_shas = [
        value
        for value in (repository.get("root_commit_sha"), baseline.get("sha"))
        if isinstance(value, str) and value.strip()
    ]

    remote_both = bool(codex_remote and overlay_remote)
    remote_match = remote_both and codex_remote == overlay_remote
    remote_mismatch = remote_both and not remote_match
    commit_both = bool(codex_sha and overlay_shas)
    commit_match = commit_both and any(
        _same_commit(codex_sha, sha) for sha in overlay_shas
    )
    commit_mismatch = commit_both and not commit_match

    cwd_base = _path_basename(codex_cwd)
    hints = []
    for value in (
        project_key,
        repository.get("root_hint"),
        project.get("source_path_hint"),
    ):
        base = _path_basename(value)
        if base and base.casefold() not in {item.casefold() for item in hints}:
            hints.append(base)
    cwd_match = bool(
        cwd_base and any(cwd_base.casefold() == item.casefold() for item in hints)
    )

    if remote_match and commit_match:
        status = "verified"
    elif remote_mismatch or commit_mismatch:
        status = "mismatch"
    elif cwd_match:
        status = "verified_by_cwd"
    else:
        status = "unknown"

    evidence = []
    if remote_both:
        evidence.append("remote_match" if remote_match else "remote_mismatch")
    elif codex_remote or overlay_remote:
        evidence.append("remote_not_comparable")
    if commit_both:
        evidence.append("commit_match" if commit_match else "commit_mismatch")
    elif codex_sha or overlay_shas:
        evidence.append("commit_not_comparable")
    evidence.append("cwd_match" if cwd_match else "cwd_not_matched")

    return {
        "status": status,
        "project_key": project_key,
        "codex": {
            "cwd": codex_cwd,
            "git_sha": codex_sha,
            "git_branch": thread.get("git_branch"),
            "remote": codex_remote,
        },
        "overlay": {
            "project_key": project_key,
            "remote": overlay_remote,
            "root_commit_sha": repository.get("root_commit_sha"),
            "baseline_commit": baseline.get("sha"),
        },
        "evidence": evidence,
        "cwd_match": cwd_match,
    }


def _sqlite_tables(con: sqlite3.Connection) -> set[str]:
    return {row[0] for row in con.execute("select name from sqlite_master where type='table'")}


def _sqlite_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in con.execute(f'pragma table_info("{table}")')]


def _copy_sqlite_snapshot(source: Path, target_dir: Path) -> Path:
    target = target_dir / source.name
    shutil.copy2(source, target)
    for suffix in ("-wal", "-shm"):
        extra = Path(str(source) + suffix)
        if extra.exists():
            shutil.copy2(extra, Path(str(target) + suffix))
    return target


def _iso_from_ms(value) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000, pc.TZ).replace(microsecond=0).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _blocks_text(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))
        text = "\n".join(part for part in parts if part)
        return text or None
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return value["text"]
        if "content" in value:
            return _blocks_text(value["content"])
        return json.dumps(value, ensure_ascii=False)
    return None


def _map_tool_status(value) -> str:
    if value in ("completed", "success", "ok", "succeeded"):
        return "ok"
    if value in ("failed", "error", "declined", "cancelled", "canceled"):
        return "error"
    return "unknown"


def _record_tool_result(text: str | None, tool_results: dict) -> tuple[str | None, str | None]:
    if text is None:
        return None, None
    if len(text) > TOOL_RESULT_FILE_THRESHOLD:
        digest = pc.sha256_bytes(text.encode("utf-8"))
        relative = f"{TOOL_RESULT_DIR}/{digest}.txt"
        tool_results[relative] = text.encode("utf-8")
        excerpt = text[:TOOL_RESULT_EXCERPT_CHARS]
        if len(text) > TOOL_RESULT_EXCERPT_CHARS:
            excerpt += "..."
        return excerpt, relative
    return text, None


def _codex_source_id(originator) -> str:
    text = originator.lower() if isinstance(originator, str) else ""
    if "desktop" in text:
        return "codex-desktop"
    if "exec" in text or "cli" in text:
        return "codex-cli"
    return "codex"


def _load_codex_data(codex_home: Path | None, session_id: str | None) -> dict:
    """Read Codex storage read-only via SQLite file copies; never parse content blindly."""
    home = Path(codex_home) if codex_home else Path.home() / ".codex"
    probe = {
        "source": "codex",
        "home": str(home),
        "available": False,
        "storage_locations": [],
        "verified_fields": [],
        "limitations": [],
        "thread_count": 0,
        "item_count": 0,
        "session": None,
        "source_versions": {
            "declared": None,
            "thread_cli_versions": {},
            "version_source": "unavailable",
        },
    }
    for candidate in (
        home,
        home / "state_5.sqlite",
        home / "thread_history_1.sqlite",
        home / "sessions",
        home / "session_index.jsonl",
        home / "version.json",
    ):
        if candidate.exists():
            probe["storage_locations"].append(str(candidate))
    version_path = home / "version.json"
    if version_path.is_file():
        try:
            version_doc = json.loads(version_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            probe["limitations"].append(f"version.json 读取失败: {exc}")
        else:
            probe["source_versions"]["declared"] = {
                "latest_version": version_doc.get("latest_version"),
                "last_checked_at": version_doc.get("last_checked_at"),
            }
            if version_doc.get("latest_version"):
                probe["verified_fields"].append("version.json.latest_version")
                probe["source_versions"]["version_source"] = "version.json"

    state_path = home / "state_5.sqlite"
    history_path = home / "thread_history_1.sqlite"
    probe["limitations"].append(
        "存储文件名按当前探测固定为 state_5.sqlite / thread_history_1.sqlite；"
        "版本变化会返回 source_unavailable"
    )
    if not state_path.is_file() or not history_path.is_file():
        probe["limitations"].append("缺少 state_5.sqlite 或 thread_history_1.sqlite，无法读取 Codex 会话")
        return {"probe": probe, "thread": None, "items": []}

    tmp = Path(tempfile.mkdtemp(prefix="agentpassport-codex-"))
    state_con = None
    history_con = None
    try:
        try:
            state_copy = _copy_sqlite_snapshot(state_path, tmp)
            history_copy = _copy_sqlite_snapshot(history_path, tmp)
        except OSError as exc:
            probe["limitations"].append(f"创建只读副本失败: {exc}")
            return {"probe": probe, "thread": None, "items": []}
        probe["limitations"].append("使用 SQLite 文件副本读取；未对源库加锁，极端并发下快照可能不一致")

        try:
            state_con = sqlite3.connect(state_copy)
            state_con.row_factory = sqlite3.Row
            history_con = sqlite3.connect(history_copy)
            history_con.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            probe["limitations"].append(f"SQLite 打开失败: {exc}")
            return {"probe": probe, "thread": None, "items": []}

        state_tables = _sqlite_tables(state_con)
        if "threads" not in state_tables:
            probe["limitations"].append("state_5.sqlite 缺少 threads 表")
            return {"probe": probe, "thread": None, "items": []}
        thread_columns = _sqlite_columns(state_con, "threads")
        missing_thread = [name for name in ("id", "created_at_ms", "cwd") if name not in thread_columns]
        if missing_thread:
            probe["limitations"].append("threads 缺少必要列: " + ", ".join(missing_thread))
            return {"probe": probe, "thread": None, "items": []}
        used_thread_columns = [name for name in CODEX_THREAD_COLUMNS if name in thread_columns]
        probe["verified_fields"].extend(
            f"state_5.sqlite.threads.{name}" for name in used_thread_columns
        )
        probe["thread_count"] = state_con.execute("select count(*) from threads").fetchone()[0]
        if "cli_version" in thread_columns:
            probe["source_versions"]["thread_cli_versions"] = {
                str(row[0] if row[0] is not None else "unknown"): row[1]
                for row in state_con.execute(
                    "select cli_version, count(*) from threads group by cli_version"
                )
            }
            probe["source_versions"]["version_source"] = (
                "version.json+threads.cli_version"
                if probe["source_versions"]["declared"]
                else "threads.cli_version"
            )

        history_tables = _sqlite_tables(history_con)
        if "thread_items" not in history_tables:
            probe["limitations"].append("thread_history_1.sqlite 缺少 thread_items 表")
            return {"probe": probe, "thread": None, "items": []}
        item_columns = _sqlite_columns(history_con, "thread_items")
        missing_item = [
            name
            for name in ("thread_id", "item_id", "rollout_ordinal", "created_at_ms", "item_type", "item_json")
            if name not in item_columns
        ]
        if missing_item:
            probe["limitations"].append("thread_items 缺少必要列: " + ", ".join(missing_item))
            return {"probe": probe, "thread": None, "items": []}
        used_item_columns = [name for name in CODEX_ITEM_COLUMNS if name in item_columns]
        probe["verified_fields"].extend(
            f"thread_history_1.sqlite.thread_items.{name}" for name in used_item_columns
        )
        probe["verified_fields"].extend(
            [
                "thread_items.item_json.userMessage.content[].text",
                "thread_items.item_json.agentMessage.text",
                "thread_items.item_json.commandExecution.command",
                "thread_items.item_json.commandExecution.cwd",
                "thread_items.item_json.commandExecution.status",
                "thread_items.item_json.commandExecution.exitCode",
                "thread_items.item_json.commandExecution.aggregatedOutput",
                "thread_items.item_json.mcpToolCall.tool",
                "thread_items.item_json.mcpToolCall.arguments",
                "thread_items.item_json.mcpToolCall.status",
                "thread_items.item_json.mcpToolCall.result",
                "thread_items.item_json.fileChange.status",
                "thread_items.item_json.fileChange.changes",
            ]
        )
        if (home / "sessions").exists():
            probe["limitations"].append(
                "压缩 rollout 通过 zstd 后端只读解压；会话结构仍从 "
                "thread_history_1.sqlite 的 item_json 读取"
            )
        probe["item_count"] = history_con.execute("select count(*) from thread_items").fetchone()[0]

        thread = None
        items = []
        if session_id:
            row = state_con.execute(
                f'SELECT {",".join(used_thread_columns)} FROM threads WHERE id = ?',
                (session_id,),
            ).fetchone()
            if row is None:
                probe["limitations"].append("指定 session_id 在 threads 中不存在")
            else:
                thread = dict(row)
                probe["session"] = {
                    "id": thread.get("id"),
                    "title": thread.get("title"),
                    "cwd": thread.get("cwd"),
                    "created_at_ms": thread.get("created_at_ms"),
                    "updated_at_ms": thread.get("updated_at_ms"),
                    "cli_version": thread.get("cli_version"),
                    "originator": thread.get("originator"),
                    "model": thread.get("model"),
                    "model_provider": thread.get("model_provider"),
                    "agent_role": thread.get("agent_role"),
                    "agent_nickname": thread.get("agent_nickname"),
                    "git_sha": thread.get("git_sha"),
                    "git_branch": thread.get("git_branch"),
                    "git_origin_url": thread.get("git_origin_url"),
                }
                item_rows = history_con.execute(
                    f'SELECT {",".join(used_item_columns)} FROM thread_items '
                    "WHERE thread_id = ? ORDER BY rollout_ordinal, item_id",
                    (session_id,),
                ).fetchall()
                items = [dict(item) for item in item_rows]
                if not items:
                    probe["limitations"].append("指定 session 没有 thread_items 记录")
        probe["available"] = True if not session_id else (thread is not None and bool(items))
        return {"probe": probe, "thread": thread, "items": items}
    finally:
        if history_con is not None:
            history_con.close()
        if state_con is not None:
            state_con.close()
        shutil.rmtree(tmp, ignore_errors=True)


def probe_codex(codex_home: Path | None = None, session_id: str | None = None) -> dict:
    return _load_codex_data(codex_home, session_id)["probe"]


CODEX_CLIPBOARD_TITLE_PREFIX = "# Files mentioned by the user:"


def _codex_single_line(value, limit: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split()).strip()
    if not text or text == "None":
        return ""
    return text[:limit]


def _codex_preview(item: dict) -> str:
    for column in ("preview", "first_user_message"):
        text = _codex_single_line(item.get(column), limit=80)
        if not text:
            continue
        if text.startswith(CODEX_CLIPBOARD_TITLE_PREFIX):
            continue
        return text
    return ""


def _codex_display_title(item: dict) -> tuple[str, str, str]:
    """Return ``(title, title_source, preview)``: name > title > preview > none."""
    preview = _codex_preview(item)
    name = _codex_single_line(item.get("name"))
    if name:
        return name, "name_field", preview
    title = _codex_single_line(item.get("title"))
    if title and not title.startswith(CODEX_CLIPBOARD_TITLE_PREFIX):
        return title, "title_field", preview
    if preview:
        return "", "preview_field", preview
    return "", "none", ""


def _codex_thread_visibility(item: dict) -> tuple[bool, str]:
    """Classify whether a thread is a user-facing Codex conversation.

    Codex's own UI hides background exec/cli runs, subagent threads and archived
    chats. Listing them next to real conversations makes the picker look like it
    read the wrong store, so they are marked hidden and filtered by the host UI.
    """
    if item.get("archived"):
        return False, "archived"
    source = item.get("source")
    if isinstance(source, str):
        text = source.strip()
        lowered = text.lower()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and "subagent" in parsed:
                return False, "subagent"
        if "subagent" in lowered:
            return False, "subagent"
        if lowered in ("exec", "cli", "mcp"):
            return False, "background"
    if item.get("agent_role") or item.get("agent_nickname"):
        return False, "subagent"
    return True, ""


def _codex_projects(state_con) -> list[dict]:
    """Read Codex's project list and root paths from a state snapshot."""
    tables = _sqlite_tables(state_con)
    project_rows: list[dict] = []
    if "projects" in tables:
        cols = _sqlite_columns(state_con, "projects")
        if "id" in cols and "name" in cols:
            order = "position" if "position" in cols else "name"
            for row in state_con.execute(f"select id, name, {order} from projects order by {order}"):
                if not row[0] or not row[1]:
                    continue
                project_rows.append(
                    {"id": str(row[0]), "name": str(row[1]), "position": row[2], "roots": []}
                )
    if not project_rows:
        return []
    by_id = {item["id"]: item for item in project_rows}
    if "project_roots" in tables:
        cols = _sqlite_columns(state_con, "project_roots")
        if "project_id" in cols and "path" in cols:
            for row in state_con.execute("select project_id, path from project_roots"):
                project = by_id.get(str(row[0]))
                root = _norm_path(row[1])
                if project is None or not root:
                    continue
                project["roots"].append(root)
    return project_rows


def _codex_match_project(cwd, projects: list[dict]) -> dict | None:
    target = _norm_path(cwd)
    if not target:
        return None
    best = None
    best_key = (-1, -1)
    for project in projects:
        for root in project.get("roots") or []:
            prefix = root.rstrip("\\/")
            if target == root or target.startswith(prefix + os.sep) or target.startswith(prefix + "/"):
                base = prefix.replace("\\", "/").split("/")[-1].lower()
                name_match = 1 if base == str(project.get("name") or "").lower() else 0
                key = (len(root), name_match)
                if key > best_key:
                    best = project
                    best_key = key
    return best


def list_codex_sessions(
    codex_home: Path | None = None, limit: int = 200
) -> tuple[list[dict], list[str]]:
    """List Codex thread metadata read-only; never reads rollout or message text."""
    home = Path(codex_home) if codex_home else Path.home() / ".codex"
    sessions: list[dict] = []
    limitations: list[str] = []
    state_path = home / "state_5.sqlite"
    history_path = home / "thread_history_1.sqlite"
    if not state_path.is_file() or not history_path.is_file():
        return sessions, ["缺少 state_5.sqlite 或 thread_history_1.sqlite，无法列出 Codex 会话"]
    tmp = Path(tempfile.mkdtemp(prefix="agentpassport-codex-list-"))
    state_con = None
    history_con = None
    try:
        try:
            state_copy = _copy_sqlite_snapshot(state_path, tmp)
            history_copy = _copy_sqlite_snapshot(history_path, tmp)
        except OSError as exc:
            return sessions, [f"创建只读副本失败: {exc}"]
        try:
            state_con = sqlite3.connect(state_copy)
            state_con.row_factory = sqlite3.Row
            history_con = sqlite3.connect(history_copy)
            history_con.row_factory = sqlite3.Row
        except sqlite3.Error as exc:
            return sessions, [f"SQLite 打开失败: {exc}"]
        if "threads" not in _sqlite_tables(state_con):
            return sessions, ["state_5.sqlite 缺少 threads 表"]
        thread_columns = _sqlite_columns(state_con, "threads")
        missing = [name for name in ("id", "created_at_ms", "cwd") if name not in thread_columns]
        if missing:
            return sessions, ["threads 缺少必要列: " + ", ".join(missing)]
        used = [name for name in CODEX_THREAD_COLUMNS if name in thread_columns]
        order_column = "updated_at_ms" if "updated_at_ms" in used else "created_at_ms"
        rows = state_con.execute(
            f'SELECT {",".join(used)} FROM threads '
            f"ORDER BY {order_column} DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        projects = _codex_projects(state_con)
        item_counts: dict[str, int] = {}
        tool_counts: dict[str, int] = {}
        if "thread_items" in _sqlite_tables(history_con):
            item_columns = _sqlite_columns(history_con, "thread_items")
            if "thread_id" in item_columns:
                item_counts = {
                    str(row[0]): int(row[1])
                    for row in history_con.execute(
                        "select thread_id, count(*) from thread_items group by thread_id"
                    )
                }
                if "item_type" in item_columns:
                    tool_types = (
                        "commandExecution",
                        "mcpToolCall",
                        "fileChange",
                        "functionCall",
                        "customToolCall",
                        "webSearch",
                    )
                    placeholders = ",".join("?" for _ in tool_types)
                    tool_counts = {
                        str(row[0]): int(row[1])
                        for row in history_con.execute(
                            "select thread_id, count(*) from thread_items "
                            f"where item_type in ({placeholders}) group by thread_id",
                            tool_types,
                        )
                    }
        else:
            limitations.append("thread_history_1.sqlite 缺少 thread_items 表，记录数为不可用")
        for row in rows:
            item = dict(row)
            updated_ms = item.get("updated_at_ms")
            if updated_ms is None:
                updated_ms = item.get("created_at_ms")
            rollout_path = str(item.get("rollout_path") or "")
            rollout_compressed = rollout_path.lower().endswith(".zst")
            rollout_available = bool(rollout_path) and Path(rollout_path).is_file()
            if rollout_path and not rollout_available and not rollout_compressed:
                zst_candidate = Path(rollout_path + ".zst")
                if zst_candidate.is_file():
                    rollout_path = str(zst_candidate)
                    rollout_compressed = True
                    rollout_available = True
            title, title_source, preview = _codex_display_title(item)
            visible, hidden_reason = _codex_thread_visibility(item)
            project = _codex_match_project(item.get("cwd"), projects)
            sessions.append(
                {
                    "session_id": item.get("id"),
                    "title": title,
                    "title_source": title_source,
                    "preview": preview,
                    "updated_at": _iso_from_ms(updated_ms),
                    "records": item_counts.get(str(item.get("id")), 0),
                    "tool_calls": tool_counts.get(str(item.get("id")), 0),
                    "cwd": item.get("cwd"),
                    "model": item.get("model"),
                    "cli_version": item.get("cli_version"),
                    "source": item.get("source"),
                    "archived": bool(item.get("archived")),
                    "visible": visible,
                    "hidden_reason": hidden_reason,
                    "project": project["name"] if project else None,
                    "project_id": project["id"] if project else item.get("project_id"),
                    "project_order": project["position"] if project else None,
                    "rollout_path": rollout_path or None,
                    "rollout_compressed": rollout_compressed,
                    "rollout_available": rollout_available,
                }
            )
        return sessions, limitations
    finally:
        if history_con is not None:
            history_con.close()
        if state_con is not None:
            state_con.close()
        shutil.rmtree(tmp, ignore_errors=True)


def _trae_homes(trae_home: Path | None) -> list[Path]:
    if trae_home:
        return [Path(trae_home)]
    appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    return [appdata / "Trae CN", appdata / "TRAE SOLO CN"]


def probe_trae(trae_home: Path | None = None) -> dict:
    """Probe TRAE locations without parsing unverified message storage."""
    probe = {
        "source": "trae",
        "homes": [],
        "available": False,
        "storage_locations": [],
        "verified_fields": [],
        "limitations": [],
        "format": {"homes": []},
        "message_storage_readable": False,
        "degradation": "source_unavailable; 不降级到 legacy",
        "source_versions": {
            "product": None,
            "version_source": "unavailable",
        },
    }
    for home in _trae_homes(trae_home):
        if not home.exists():
            continue
        probe["homes"].append(str(home))
        probe["storage_locations"].append(str(home))
        home_format = {"home": str(home)}
        database = home / "ModularData" / "ai-agent" / "database.db"
        if database.is_file():
            probe["storage_locations"].append(str(database))
            try:
                with database.open("rb") as handle:
                    header = handle.read(16)
            except OSError as exc:
                probe["limitations"].append(f"{database} 读取失败: {exc}")
            else:
                if header != b"SQLite format 3\x00":
                    home_format["database"] = {
                        "path": str(database),
                        "kind": "not_plain_sqlite",
                        "header_hex": header.hex(),
                    }
                    probe["limitations"].append(
                        f"{database} 不是明文 SQLite，不解析内部格式"
                    )
                    probe["limitations"].append(
                        f"{database} 头部 {header.hex()}；未识别加密/封装格式，未尝试解密"
                    )
                else:
                    home_format["database"] = {
                        "path": str(database),
                        "kind": "sqlite",
                    }
                    probe["limitations"].append(
                        f"{database} 是 SQLite，但未验证消息表/字段，不猜测列名"
                    )
        state = home / "User" / "globalStorage" / "state.vscdb"
        if state.is_file():
            probe["storage_locations"].append(str(state))
            state_info = {"path": str(state), "kind": "sqlite"}
            try:
                con = sqlite3.connect(f"file:{state.as_posix()}?mode=ro", uri=True)
                try:
                    tables = [
                        row[0]
                        for row in con.execute(
                            "select name from sqlite_master where type='table' order by name"
                        )
                    ]
                    state_info["tables"] = tables
                    if "ItemTable" in tables:
                        state_info["item_rows"] = con.execute(
                            "select count(*) from ItemTable"
                        ).fetchone()[0]
                finally:
                    con.close()
            except sqlite3.Error as exc:
                state_info["kind"] = "sqlite_unreadable"
                state_info["error"] = str(exc)
                probe["limitations"].append(f"{state} 只读打开失败: {exc}")
            home_format["state_db"] = state_info
            probe["limitations"].append(
                f"{state} 只有会话元数据，未观察到消息正文、角色或边界"
            )
        probe["format"]["homes"].append(home_format)
    if not probe["storage_locations"]:
        probe["limitations"].append("未找到 TRAE 本地存储目录")
    probe["limitations"].append(
        "TRAE 产品版本不从 AppData 存储推断；版本需从安装目录 product.json 读取"
    )
    probe["limitations"].append("TRAE 消息不可自动读取；不降级到 legacy")
    return probe


# ---------------------------------------------------------------------------
# Codex turn mapping
# ---------------------------------------------------------------------------


def _codex_tool_call(item_type: str, obj: dict, item_id: str, tool_results: dict) -> dict | None:
    if item_type == "commandExecution":
        name = "commandExecution"
        arguments = {}
        if isinstance(obj.get("command"), str):
            arguments["command"] = obj["command"]
        if isinstance(obj.get("cwd"), str):
            arguments["cwd"] = obj["cwd"]
        status = _map_tool_status(obj.get("status"))
        exit_code = obj.get("exitCode")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool):
            exit_code = None
        output = obj.get("aggregatedOutput")
        text = output if isinstance(output, str) else None
    elif item_type == "mcpToolCall":
        tool = obj.get("tool")
        name = tool if isinstance(tool, str) and tool else "mcpToolCall"
        arguments = obj.get("arguments") if isinstance(obj.get("arguments"), dict) else {}
        status = _map_tool_status(obj.get("status"))
        exit_code = None
        text = _blocks_text(obj.get("result"))
    elif item_type == "fileChange":
        name = "fileChange"
        arguments = {"changes": obj["changes"]} if "changes" in obj else {}
        status = _map_tool_status(obj.get("status"))
        exit_code = None
        text = None
    else:
        return None

    excerpt, result_ref = _record_tool_result(text, tool_results)
    return {
        "call_id": item_id,
        "name": name,
        "arguments": arguments,
        "status": status,
        "exit_code": exit_code,
        "result_excerpt": excerpt,
        "result_ref": result_ref,
        "approval": "unknown",
    }


def build_codex_turns(thread: dict, items: list[dict]) -> tuple[list[dict], dict, dict, list[str]]:
    session_id = thread["id"]
    source_id = _codex_source_id(thread.get("originator"))
    turns = []
    tool_results = {}
    stats = {
        "message_items": 0,
        "message_turns": 0,
        "tool_items": 0,
        "tool_calls": 0,
        "tool_calls_with_result": 0,
        "mapped_item_types": set(),
        "unmapped_item_types": set(),
        "skipped": {},
    }
    limitations = []
    counter = 0

    def skip(item_type: str, reason: str):
        key = f"{reason}:{item_type or 'unknown'}"
        stats["skipped"][key] = stats["skipped"].get(key, 0) + 1
        if item_type and reason in ("unsupported_item_type", "unmapped_tool_item"):
            stats["unmapped_item_types"].add(item_type)

    for item in items:
        item_type = item.get("item_type")
        item_id = item.get("item_id")
        item_session_id = item.get("thread_id") or session_id
        created_at = _iso_from_ms(item.get("created_at_ms"))
        if not isinstance(item_id, str) or not item_id:
            skip(item_type, "missing_item_id")
            continue
        if created_at is None:
            skip(item_type, "missing_created_at")
            continue
        try:
            obj = json.loads(item.get("item_json") or "")
        except (TypeError, json.JSONDecodeError):
            skip(item_type, "invalid_item_json")
            continue
        if not isinstance(obj, dict):
            skip(item_type, "non_object_item_json")
            continue

        if item_type in ("userMessage", "agentMessage"):
            stats["message_items"] += 1
            if item_type == "userMessage":
                content = _blocks_text(obj.get("content"))
                role = "user"
            else:
                text = obj.get("text")
                content = text if isinstance(text, str) else None
                role = "assistant"
            if not content:
                skip(item_type, "empty_message")
                continue
            counter += 1
            turns.append(
                {
                    "turn_id": f"T-{counter:04d}",
                    "ordinal": counter,
                    "source_id": source_id,
                    "session_id": item_session_id,
                    "role": role,
                    "created_at": created_at,
                    "content": content,
                    "tool_calls": [],
                    "native_ref": {"kind": "native_id", "value": item_id},
                    "fidelity": "full",
                }
            )
            stats["message_turns"] += 1
            stats["mapped_item_types"].add(item_type)
            continue

        if item_type in ("commandExecution", "mcpToolCall", "fileChange"):
            stats["tool_items"] += 1
            call = _codex_tool_call(item_type, obj, item_id, tool_results)
            if call is None:
                skip(item_type, "unmapped_tool_item")
                continue
            has_result = (
                call["result_excerpt"] is not None
                or call["result_ref"] is not None
                or item_type == "fileChange"
            )
            counter += 1
            turns.append(
                {
                    "turn_id": f"T-{counter:04d}",
                    "ordinal": counter,
                    "source_id": source_id,
                    "session_id": item_session_id,
                    "role": "tool",
                    "created_at": created_at,
                    "content": "",
                    "tool_calls": [call],
                    "native_ref": {"kind": "native_id", "value": item_id},
                    "fidelity": "full" if has_result else "partial",
                }
            )
            stats["tool_calls"] += 1
            if has_result:
                stats["tool_calls_with_result"] += 1
            stats["mapped_item_types"].add(item_type)
            continue

        skip(item_type, "unsupported_item_type")

    for key, count in sorted(stats["skipped"].items()):
        limitations.append(f"跳过 {count} 个 {key} 项：不猜测字段、不补造内容")
    if stats["tool_items"]:
        limitations.append("approval 字段未在 thread_items 中观察到，统一写 unknown")
        limitations.append("status 只映射 completed→ok、failed→error，其余写 unknown")
        limitations.append("工具结果原文复制，未做密钥扫描")
    return turns, tool_results, stats, limitations


# ---------------------------------------------------------------------------
# Codex rollout mapping (phase 11)
# ---------------------------------------------------------------------------


def _rollout_payload_at(payload: dict, dotted: str):
    """Read a verified payload path; missing path returns None, never guessed."""
    if dotted.startswith("payload."):
        dotted = dotted[len("payload."):]
    value = payload
    for part in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _rollout_ordinal(record: dict) -> int | None:
    value = record.get("ordinal")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _rollout_timestamp(record: dict) -> str | None:
    value = record.get("timestamp")
    return value if isinstance(value, str) else None


def _rollout_unavailable(reason: str, **extra) -> dict:
    value = {
        "status": "unavailable",
        "source": "rollout_jsonl",
        "reason": reason,
        "sha256": None,
        "compressed": False,
        "compressed_sha256": None,
        "decompressed_sha256": None,
        "record_count": 0,
        "invalid_json_lines": 0,
        "line_numbers": [],
        "records": [],
        "zstd_backend": None,
        "limits": None,
        "error_detail": None,
    }
    value.update(extra)
    return value


def _copy_rollout_snapshot(source: Path, target_dir: Path, suffix: str = ".jsonl") -> Path:
    target = Path(target_dir) / ("rollout" + suffix)
    shutil.copy2(source, target)
    return target


def _parse_rollout_text(text: str) -> dict:
    records = []
    line_numbers = []
    invalid = 0
    physical = 0
    for line_no, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        physical = line_no
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if isinstance(record, dict):
            records.append(record)
            line_numbers.append(line_no)
        else:
            invalid += 1
    return {
        "records": records,
        "line_numbers": line_numbers,
        "invalid_json_lines": invalid,
        "physical_lines": physical,
    }


def load_codex_rollout(rollout_path, codex_home: Path | None = None, zstd_path=None) -> dict:
    """Read the selected session's rollout through a temp copy.

    Uncompressed `.jsonl` and zstd-compressed `.jsonl.zst` are supported through
    ``zstd_backend`` (stdlib or an explicitly configured external zstd). The
    source file is never modified; decompression has bytes/time limits.
    """
    raw = rollout_path.strip() if isinstance(rollout_path, str) else ""
    if not raw:
        return _rollout_unavailable("rollout_missing")
    path = Path(raw)
    if not path.is_absolute():
        home = Path(codex_home) if codex_home else Path.home() / ".codex"
        path = home / path
    name = path.name.lower()
    compressed = name.endswith(".zst")
    if not compressed and not name.endswith(".jsonl"):
        return _rollout_unavailable("unsupported_rollout_format")
    if not path.is_file() and not compressed:
        compressed_candidate = Path(str(path) + ".zst")
        if compressed_candidate.is_file():
            path = compressed_candidate
            name = path.name.lower()
            compressed = True
    if not path.is_file():
        return _rollout_unavailable("rollout_missing")

    backend = zb.detect_backend(zstd_path) if compressed else None
    if compressed and not backend.available:
        return _rollout_unavailable(
            "zstd_backend_unavailable",
            compressed=True,
            zstd_backend=backend.info(),
            limits=dict(backend.limits),
        )
    tmp = Path(tempfile.mkdtemp(prefix="agentpassport-rollout-"))
    try:
        suffix = ".jsonl.zst" if compressed else ".jsonl"
        try:
            snapshot = _copy_rollout_snapshot(path, tmp, suffix)
        except OSError:
            return _rollout_unavailable(
                "rollout_unreadable",
                compressed=compressed,
                zstd_backend=backend.info() if backend else None,
            )
        compressed_sha256 = pc.sha256_file(snapshot)
        decompressed_sha256 = None
        if compressed:
            try:
                data = backend.decompress_to_bytes(snapshot)
            except zb.ZstdError as exc:
                return _rollout_unavailable(
                    exc.code,
                    compressed=True,
                    compressed_sha256=compressed_sha256,
                    zstd_backend=backend.info() if backend else None,
                    limits=dict(backend.limits) if backend else None,
                    error_detail=exc.detail,
                )
            decompressed_sha256 = pc.sha256_bytes(data)
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                return _rollout_unavailable(
                    "rollout_corrupt",
                    compressed=True,
                    compressed_sha256=compressed_sha256,
                    decompressed_sha256=decompressed_sha256,
                    zstd_backend=backend.info() if backend else None,
                )
        else:
            try:
                text = snapshot.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                return _rollout_unavailable("rollout_unreadable")
        parsed = _parse_rollout_text(text)
        return {
            "status": "available",
            "source": "rollout_jsonl_zst" if compressed else "rollout_jsonl",
            "reason": None,
            "path": str(path),
            "sha256": compressed_sha256,
            "compressed": compressed,
            "compressed_sha256": compressed_sha256 if compressed else None,
            "decompressed_sha256": decompressed_sha256,
            "record_count": len(parsed["records"]),
            "invalid_json_lines": parsed["invalid_json_lines"],
            "physical_lines": parsed["physical_lines"],
            "line_numbers": parsed["line_numbers"],
            "records": parsed["records"],
            "zstd_backend": backend.info() if backend else None,
            "limits": dict(backend.limits) if backend else None,
            "error_detail": None,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def scan_rollout_records(records: list[dict]) -> dict:
    """Report field names and counts only; never instruction or output text."""
    record_types = Counter()
    payload_types = Counter()
    base = {"occurrences": 0, "paths": Counter(), "sha256": [], "chars": []}
    developer = {"occurrences": 0, "paths": Counter(), "sha256": []}
    function_calls = {"count": 0, "fields": set(), "call_id_present": 0}
    function_outputs = {
        "count": 0,
        "fields": set(),
        "call_id_present": 0,
        "without_call_id": 0,
        "output_types": Counter(),
    }
    custom_calls = {"count": 0, "fields": set(), "call_id_present": 0}
    custom_outputs = {
        "count": 0,
        "fields": set(),
        "call_id_present": 0,
        "without_call_id": 0,
        "output_types": Counter(),
    }
    task_events = {
        "task_started": {"count": 0, "fields": set()},
        "task_complete": {"count": 0, "fields": set()},
    }
    reasoning = {"count": 0, "fields": set()}
    decision_keys = 0
    function_call_ids, function_output_ids = set(), set()
    custom_call_ids, custom_output_ids = set(), set()

    def walk_keys(value) -> None:
        nonlocal decision_keys
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "decision":
                    decision_keys += 1
                walk_keys(child)
        elif isinstance(value, list):
            for child in value:
                walk_keys(child)

    for record in records:
        if not isinstance(record, dict):
            continue
        record_type = record.get("type")
        record_type = record_type if isinstance(record_type, str) else "unknown"
        record_types[record_type] += 1
        payload = record.get("payload")
        walk_keys(payload)
        if not isinstance(payload, dict):
            continue
        payload_type = payload.get("type")
        if isinstance(payload_type, str):
            payload_types[payload_type] += 1

        text = _rollout_payload_at(payload, ROLLOUT_BASE_PATH)
        if isinstance(text, str) and text:
            base["occurrences"] += 1
            base["paths"][ROLLOUT_BASE_PATH] += 1
            base["sha256"].append(pc.sha256_bytes(text.encode("utf-8")))
            base["chars"].append(len(text))

        for path in ROLLOUT_DEVELOPER_PATHS:
            value = _rollout_payload_at(payload, path)
            if isinstance(value, str) and value:
                developer["occurrences"] += 1
                developer["paths"][path] += 1
                developer["sha256"].append(pc.sha256_bytes(value.encode("utf-8")))

        if record_type == "event_msg" and payload_type in task_events:
            task_events[payload_type]["count"] += 1
            task_events[payload_type]["fields"].update(payload.keys())
            continue
        if record_type != ROLLOUT_RECORD_RESPONSE_ITEM:
            continue
        if payload_type == "function_call":
            function_calls["count"] += 1
            function_calls["fields"].update(payload.keys())
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                function_calls["call_id_present"] += 1
                function_call_ids.add(call_id)
        elif payload_type == "function_call_output":
            function_outputs["count"] += 1
            function_outputs["fields"].update(payload.keys())
            function_outputs["output_types"][type(payload.get("output")).__name__] += 1
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                function_outputs["call_id_present"] += 1
                function_output_ids.add(call_id)
            else:
                function_outputs["without_call_id"] += 1
        elif payload_type == "custom_tool_call":
            custom_calls["count"] += 1
            custom_calls["fields"].update(payload.keys())
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                custom_calls["call_id_present"] += 1
                custom_call_ids.add(call_id)
        elif payload_type == "custom_tool_call_output":
            custom_outputs["count"] += 1
            custom_outputs["fields"].update(payload.keys())
            custom_outputs["output_types"][type(payload.get("output")).__name__] += 1
            call_id = payload.get("call_id")
            if isinstance(call_id, str) and call_id:
                custom_outputs["call_id_present"] += 1
                custom_output_ids.add(call_id)
            else:
                custom_outputs["without_call_id"] += 1
        elif payload_type == "reasoning":
            reasoning["count"] += 1
            reasoning["fields"].update(payload.keys())

    function_call_ids_unique = len(function_call_ids)
    return {
        "record_types": dict(sorted(record_types.items())),
        "payload_types": dict(sorted(payload_types.items())),
        "base_instructions": {
            "occurrences": base["occurrences"],
            "paths": dict(base["paths"]),
            "unique_sha256": len(set(base["sha256"])),
            "sha256": list(dict.fromkeys(base["sha256"])),
            "chars_min": min(base["chars"]) if base["chars"] else None,
            "chars_max": max(base["chars"]) if base["chars"] else None,
        },
        "developer_instructions": {
            "occurrences": developer["occurrences"],
            "paths": dict(developer["paths"]),
            "unique_sha256": len(set(developer["sha256"])),
            "sha256": list(dict.fromkeys(developer["sha256"])),
        },
        "function_calls": {
            "count": function_calls["count"],
            "fields": sorted(function_calls["fields"]),
            "call_id_present": function_calls["call_id_present"],
            "call_id_unique": function_call_ids_unique,
            "paired_call_ids": len(function_call_ids & function_output_ids),
            "calls_without_output": len(function_call_ids - function_output_ids),
        },
        "function_call_outputs": {
            "count": function_outputs["count"],
            "fields": sorted(function_outputs["fields"]),
            "call_id_present": function_outputs["call_id_present"],
            "without_call_id": function_outputs["without_call_id"],
            "output_types": dict(sorted(function_outputs["output_types"].items())),
            "paired_call_ids": len(function_call_ids & function_output_ids),
            "orphan_call_ids": len(function_output_ids - function_call_ids),
        },
        "custom_tool_calls": {
            "count": custom_calls["count"],
            "fields": sorted(custom_calls["fields"]),
            "call_id_present": custom_calls["call_id_present"],
            "call_id_unique": len(custom_call_ids),
            "paired_call_ids": len(custom_call_ids & custom_output_ids),
            "calls_without_output": len(custom_call_ids - custom_output_ids),
            "call_id_confirmed": (
                custom_calls["count"] > 0
                and custom_calls["call_id_present"] == custom_calls["count"]
            ),
        },
        "custom_tool_call_outputs": {
            "count": custom_outputs["count"],
            "fields": sorted(custom_outputs["fields"]),
            "call_id_present": custom_outputs["call_id_present"],
            "without_call_id": custom_outputs["without_call_id"],
            "output_types": dict(sorted(custom_outputs["output_types"].items())),
            "paired_call_ids": len(custom_call_ids & custom_output_ids),
            "orphan_call_ids": len(custom_output_ids - custom_call_ids),
            "call_id_confirmed": (
                custom_outputs["count"] > 0
                and custom_outputs["call_id_present"] == custom_outputs["count"]
            ),
        },
        "task_events": {
            name: {
                "count": value["count"],
                "fields": sorted(value["fields"]),
            }
            for name, value in task_events.items()
        },
        "reasoning_items": {
            "count": reasoning["count"],
            "fields": sorted(reasoning["fields"]),
        },
        "decision_key_count": decision_keys,
    }


def _parse_time_ms(value) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric = float(value)
        if numeric > 1e12:
            return int(numeric)
        if numeric > 1e9:
            return int(numeric * 1000)
        return None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return int(parsed.timestamp() * 1000)
    return None


def rollout_last_timestamp_ms(records: list[dict]) -> int | None:
    latest = None
    for record in records:
        if not isinstance(record, dict):
            continue
        candidates = [record.get("timestamp")]
        payload = record.get("payload")
        if isinstance(payload, dict):
            candidates.extend(
                [
                    payload.get("timestamp"),
                    payload.get("completed_at"),
                    payload.get("started_at"),
                    payload.get("completed_at_ms"),
                    payload.get("started_at_ms"),
                ]
            )
            item = payload.get("item")
            if isinstance(item, dict):
                candidates.extend([item.get("completed_at_ms"), item.get("started_at_ms")])
        for candidate in candidates:
            value = _parse_time_ms(candidate)
            if value is not None and (latest is None or value > latest):
                latest = value
    return latest


def rollout_authority(
    loaded: dict,
    *,
    session_id: str | None = None,
    codex_home: Path | None = None,
    tolerance_ms: int = 120000,
) -> dict:
    """Compare the rollout tail with SQLite thread metadata; never uses text."""
    authority = {
        "authoritative": False,
        "reason": "rollout_unavailable",
        "rollout_last_timestamp": None,
        "sqlite_updated_at": None,
        "sqlite_item_count": None,
        "rollout_record_count": loaded.get("record_count") if loaded else None,
        "lag_seconds": None,
    }
    if not loaded or loaded.get("status") != "available":
        return authority
    last_ms = rollout_last_timestamp_ms(loaded.get("records") or [])
    authority["rollout_last_timestamp"] = (
        datetime.fromtimestamp(last_ms / 1000, tz=datetime.now().astimezone().tzinfo).isoformat()
        if last_ms is not None
        else None
    )
    if session_id:
        try:
            data = _load_codex_data(codex_home, session_id)
            thread = data["thread"]
            items = data["items"]
            sqlite_ms = thread.get("updated_at_ms")
            authority["sqlite_updated_at"] = (
                datetime.fromtimestamp(
                    int(sqlite_ms) / 1000, tz=datetime.now().astimezone().tzinfo
                ).isoformat()
                if isinstance(sqlite_ms, (int, float))
                else None
            )
            authority["sqlite_item_count"] = len(items)
            if last_ms is None or not isinstance(sqlite_ms, (int, float)):
                authority["reason"] = "rollout_timestamp_missing"
                return authority
            lag_ms = int(sqlite_ms) - int(last_ms)
            authority["lag_seconds"] = int(lag_ms / 1000)
            if lag_ms > tolerance_ms:
                authority["reason"] = "rollout_behind_sqlite"
                return authority
        except (SourceError, pc.PassportError):
            authority["reason"] = "sqlite_unavailable"
            return authority
    elif last_ms is None:
        authority["reason"] = "rollout_timestamp_missing"
        return authority
    authority["authoritative"] = True
    authority["reason"] = "authoritative"
    return authority


def probe_codex_rollout(
    rollout_path,
    codex_home: Path | None = None,
    zstd_path=None,
    session_id: str | None = None,
) -> dict:
    """Read-only S1 probe for one rollout file; no instruction text in output."""
    loaded = load_codex_rollout(rollout_path, codex_home=codex_home, zstd_path=zstd_path)
    probe = {
        "status": loaded["status"],
        "source": loaded["source"],
        "reason": loaded["reason"],
        "sha256": loaded["sha256"],
        "compressed": bool(loaded.get("compressed")),
        "compressed_sha256": loaded.get("compressed_sha256"),
        "decompressed_sha256": loaded.get("decompressed_sha256"),
        "record_count": loaded["record_count"],
        "invalid_json_lines": loaded["invalid_json_lines"],
        "zstd_backend": loaded.get("zstd_backend"),
        "limits": loaded.get("limits"),
        "error_detail": loaded.get("error_detail"),
        "authority": rollout_authority(
            loaded, session_id=session_id, codex_home=codex_home
        ),
    }
    if loaded["status"] == "available":
        scanned = scan_rollout_records(loaded["records"])
        probe.update(scanned)
        instructions, developer = extract_rollout_instructions(loaded["records"])
        scanned_base = probe.get("base_instructions") or {}
        scanned_base.update(
            {
                "present": True,
                "chars": len(instructions["text"]),
                "sha256": pc.sha256_bytes(instructions["text"].encode("utf-8")),
            }
            if instructions
            else {"present": False, "chars": 0, "sha256": None}
        )
        probe["base_instructions"] = scanned_base
        scanned_developer = probe.get("developer_instructions") or {}
        scanned_developer.update(
            {
                "count": len(developer),
                "chars": sum(item.get("chars", 0) for item in developer),
            }
        )
        probe["developer_instructions"] = scanned_developer
        probe["tool_coverage"] = {
            "function_calls": scanned["function_calls"]["count"],
            "function_call_outputs": scanned["function_call_outputs"]["count"],
            "custom_tool_calls": scanned["custom_tool_calls"]["count"],
            "custom_tool_call_outputs": scanned["custom_tool_call_outputs"]["count"],
        }
    return probe


def extract_rollout_instructions(records: list[dict]) -> tuple[dict | None, list[dict]]:
    """Return (base instruction, developer occurrences) with source coordinates."""
    base = None
    developer = []
    for record in records:
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        record_type = record.get("type")
        record_type = record_type if isinstance(record_type, str) else "unknown"
        if base is None:
            text = _rollout_payload_at(payload, ROLLOUT_BASE_PATH)
            if isinstance(text, str) and text:
                base = {
                    "text": text,
                    "record_type": record_type,
                    "payload_path": ROLLOUT_BASE_PATH,
                    "ordinal": _rollout_ordinal(record),
                    "timestamp": _rollout_timestamp(record),
                }
        for path in ROLLOUT_DEVELOPER_PATHS:
            text = _rollout_payload_at(payload, path)
            if not isinstance(text, str) or not text:
                continue
            developer.append(
                {
                    "text": text,
                    "sha256": pc.sha256_bytes(text.encode("utf-8")),
                    "chars": len(text),
                    "record_type": record_type,
                    "payload_path": path,
                    "ordinal": _rollout_ordinal(record),
                    "timestamp": _rollout_timestamp(record),
                }
            )
    return base, developer


def write_rollout_instructions(out: Path, loaded: dict) -> dict:
    """Map base/developer instructions into memory/; return a text-free summary."""
    out = Path(out)
    available = loaded["status"] == "available"
    document = {
        "schema_version": "agentpassport.instructions.v0",
        "rollout": {
            "status": "available" if available else "unavailable",
            "source": loaded.get("source") or "rollout_jsonl",
            "reason": loaded["reason"],
            "sha256": loaded["sha256"],
            "compressed": bool(loaded.get("compressed")),
            "compressed_sha256": loaded.get("compressed_sha256"),
            "decompressed_sha256": loaded.get("decompressed_sha256"),
            "zstd_backend": loaded.get("zstd_backend"),
        },
        "base": {
            "status": "missing" if available else "unavailable",
            "source": None,
            "sha256": None,
            "chars": None,
            "ref": None,
        },
        "developer": {
            "status": "missing" if available else "unavailable",
            "occurrences": 0,
            "unique": 0,
            "index_ref": None,
            "refs": [],
        },
    }
    files = []
    if available:
        base, developer = extract_rollout_instructions(loaded["records"])
        if base is not None:
            pc.write_text_atomic(out / MEMORY_SYSTEM_PROMPT_PATH, base["text"])
            files.append(MEMORY_SYSTEM_PROMPT_PATH)
            document["base"] = {
                "status": "full",
                "source": {
                    "record_type": base["record_type"],
                    "payload_path": base["payload_path"],
                    "ordinal": base["ordinal"],
                    "timestamp": base["timestamp"],
                },
                "sha256": pc.sha256_bytes(base["text"].encode("utf-8")),
                "chars": len(base["text"]),
                "ref": MEMORY_SYSTEM_PROMPT_PATH,
            }
        if developer:
            unique = {}
            index = []
            for occurrence in developer:
                ref = (
                    f"{MEMORY_INSTRUCTIONS_DIR}/developer-"
                    f"{occurrence['sha256']}.md"
                )
                unique.setdefault(occurrence["sha256"], (ref, occurrence["text"]))
                index.append(
                    {
                        "ordinal": occurrence["ordinal"],
                        "timestamp": occurrence["timestamp"],
                        "record_type": occurrence["record_type"],
                        "payload_path": occurrence["payload_path"],
                        "sha256": occurrence["sha256"],
                        "chars": occurrence["chars"],
                        "ref": ref,
                    }
                )
            for _, (ref, text) in sorted(unique.items()):
                pc.write_text_atomic(out / ref, text)
                files.append(ref)
            pc.write_jsonl_atomic(out / DEVELOPER_INDEX_PATH, index)
            files.append(DEVELOPER_INDEX_PATH)
            document["developer"] = {
                "status": "full",
                "occurrences": len(index),
                "unique": len(unique),
                "index_ref": DEVELOPER_INDEX_PATH,
                "refs": sorted(ref for ref, _ in unique.values()),
            }
    pc.write_json_atomic(out / MEMORY_INSTRUCTIONS_PATH, document)
    files.append(MEMORY_INSTRUCTIONS_PATH)
    report = {
        "base": {
            key: document["base"].get(key)
            for key in ("status", "sha256", "chars", "ref", "source")
        },
        "developer": dict(document["developer"]),
        "rollout": dict(document["rollout"]),
    }
    return {
        "files": sorted(files),
        "document": document,
        "report": report,
        "base_status": document["base"]["status"],
        "developer_status": document["developer"]["status"],
        "base_ref": document["base"].get("ref"),
    }


def instructions_report(root: Path) -> dict | None:
    """Summarize memory/instructions.json for inspect; the file holds no text."""
    path = Path(root) / MEMORY_INSTRUCTIONS_PATH
    if not path.is_file():
        return None
    document = pc.read_json(path)
    return {
        "rollout": document.get("rollout"),
        "base": document.get("base"),
        "developer": document.get("developer"),
    }


def _rollout_tool_output_text(payload: dict) -> str | None:
    return _blocks_text(payload.get("output"))


def _set_rollout_result(
    turn: dict,
    call: dict,
    payload: dict,
    record: dict,
    source: str,
    tool_results: dict,
) -> str:
    if call.get("result_excerpt") is not None or call.get("result_ref") is not None:
        return "duplicate"
    text = _rollout_tool_output_text(payload)
    if text is None or text == "":
        return "empty"
    excerpt, result_ref = _record_tool_result(text, tool_results)
    call["result_excerpt"] = excerpt
    call["result_ref"] = result_ref
    call["result_source"] = source
    call["result_call_id"] = payload.get("call_id")
    ordinal = _rollout_ordinal(record)
    if ordinal is not None:
        call["result_native_ref"] = {
            "ordinal": ordinal,
            "timestamp": _rollout_timestamp(record),
        }
    if turn.get("fidelity") == "partial":
        turn["fidelity"] = "full"
    return "merged"


def merge_rollout_tool_outputs(
    turns: list[dict], records: list[dict], tool_results: dict
) -> dict:
    """Merge rollout outputs by call_id into existing calls; never create calls."""
    index = {}
    for turn in turns:
        for call in turn.get("tool_calls") or []:
            call_id = call.get("call_id")
            if isinstance(call_id, str) and call_id and call_id not in index:
                index[call_id] = (turn, call)

    stats = {
        "merged": 0,
        "merged_function": 0,
        "merged_custom": 0,
        "duplicates": 0,
        "empty_outputs": 0,
        "unmatched_function_call_outputs": 0,
        "unmatched_function_calls": 0,
        "unmatched_custom_tool_call_outputs": 0,
        "unmatched_custom_tool_calls": 0,
        "function_outputs_without_call_id": 0,
        "custom_outputs_without_call_id": 0,
    }
    function_call_ids, function_output_ids = set(), set()
    custom_call_ids, custom_output_ids = set(), set()

    for record in records:
        if not isinstance(record, dict):
            continue
        if record.get("type") != ROLLOUT_RECORD_RESPONSE_ITEM:
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        payload_type = payload.get("type")
        call_id = payload.get("call_id")
        if payload_type == "function_call":
            if isinstance(call_id, str) and call_id:
                function_call_ids.add(call_id)
            continue
        if payload_type == "custom_tool_call":
            if isinstance(call_id, str) and call_id:
                custom_call_ids.add(call_id)
            continue
        if payload_type == "function_call_output":
            if not isinstance(call_id, str) or not call_id:
                stats["function_outputs_without_call_id"] += 1
                stats["unmatched_function_call_outputs"] += 1
                continue
            function_output_ids.add(call_id)
        elif payload_type == "custom_tool_call_output":
            if not isinstance(call_id, str) or not call_id:
                stats["custom_outputs_without_call_id"] += 1
                stats["unmatched_custom_tool_call_outputs"] += 1
                continue
            custom_output_ids.add(call_id)
        else:
            continue

        hit = index.get(call_id)
        if hit is None:
            if payload_type == "function_call_output":
                stats["unmatched_function_call_outputs"] += 1
            else:
                stats["unmatched_custom_tool_call_outputs"] += 1
            continue
        turn, call = hit
        source = (
            "rollout.function_call_output"
            if payload_type == "function_call_output"
            else "rollout.custom_tool_call_output"
        )
        outcome = _set_rollout_result(
            turn, call, payload, record, source, tool_results
        )
        if outcome == "merged":
            stats["merged"] += 1
            if payload_type == "custom_tool_call_output":
                stats["merged_custom"] += 1
            else:
                stats["merged_function"] += 1
        elif outcome == "duplicate":
            stats["duplicates"] += 1
        elif outcome == "empty":
            stats["empty_outputs"] += 1

    stats["unmatched_function_calls"] = len(function_call_ids - function_output_ids)
    stats["unmatched_custom_tool_calls"] = len(custom_call_ids - custom_output_ids)
    return stats


def build_codex_agent(thread: dict, system_prompt_ref: str | None = None) -> dict:
    title = thread.get("title") if isinstance(thread.get("title"), str) else ""
    title = title.strip()
    model_name = thread.get("model") if isinstance(thread.get("model"), str) else ""
    provider = thread.get("model_provider") if isinstance(thread.get("model_provider"), str) else ""
    role = thread.get("agent_role") if isinstance(thread.get("agent_role"), str) else ""
    host = {"tool": "Codex", "product": "Codex"}
    if isinstance(thread.get("cli_version"), str) and thread["cli_version"]:
        host["version"] = thread["cli_version"]
    return {
        "agent_id": str(thread["id"]),
        "display_name": title or "未命名 Codex 会话",
        "display_name_source": "source_title" if title else "unknown",
        "role": role or "unknown",
        "goals": [],
        "source_host": host,
        "model": {
            "provider": provider or "unknown",
            "name": model_name or "unknown",
            "known": bool(model_name),
        },
        "system_prompt_ref": system_prompt_ref,
        "capabilities": [],
        "identity_source": "source",
    }


def build_codex_manifest(
    thread: dict,
    stats: dict,
    checksums: dict,
    created_at: str,
    runtime_env: str = "names_only",
    runtime_git: str = "missing",
    runtime_git_source: str = "none",
    runtime_git_origin: str | None = None,
    runtime_git_historical_match: bool | None = None,
    runtime_git_capture: bool = False,
    memory_layer_status: str = "missing",
    memory_layer_source: str = "none",
    policy_layer_status: str = "missing",
    policy_layer_source: str = "none",
    guard_compiled: bool | None = None,
    overlay: dict | None = None,
    system_prompt_status: str = "missing",
    system_prompt_source: str = "unavailable",
    system_prompt_missing: list[str] | None = None,
    tool_result_source_suffix: str | None = None,
    function_call_output_unmatched: int | None = None,
) -> dict:
    if stats["message_items"] == 0:
        messages_fidelity = "missing"
    elif stats["message_turns"] == stats["message_items"]:
        messages_fidelity = "full"
    else:
        messages_fidelity = "partial"
    if stats["tool_items"] == 0:
        tool_fidelity = "missing"
    elif stats["tool_calls"] == stats["tool_items"] and stats["tool_calls_with_result"] == stats["tool_items"]:
        tool_fidelity = "full"
    else:
        tool_fidelity = "partial"
    if stats["tool_items"] == 0:
        tool_trace_status = "missing"
    elif stats["tool_calls"] == stats["tool_items"]:
        tool_trace_status = "full"
    else:
        tool_trace_status = "partial"
    if stats["tool_items"] == 0:
        tool_results_status = "missing"
    elif stats["tool_calls_with_result"] == stats["tool_items"]:
        tool_results_status = "full"
    else:
        tool_results_status = "partial"
    unmapped_item_types = sorted(
        set(
            name
            for name in CODEX_KNOWN_UNMAPPED_ITEM_TYPES
            if not (
                name == "functionCallOutput"
                and function_call_output_unmatched == 0
            )
        )
        | set(stats.get("unmapped_item_types") or [])
    )
    model_name = thread.get("model") if isinstance(thread.get("model"), str) else ""
    source = {"kind": "codex", "tool": "Codex", "product": "Codex"}
    if isinstance(thread.get("cli_version"), str) and thread["cli_version"]:
        source["version"] = thread["cli_version"]
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "codex_threads",
            "missing": ["system_prompt", "goals", "capabilities"],
        },
        "conversation": {
            "status": messages_fidelity,
            "source": "thread_items.userMessage/agentMessage",
        },
        "tool_trace": {
            "status": tool_trace_status,
            "source": "thread_items.commandExecution/mcpToolCall/fileChange",
            "unmapped_item_types": unmapped_item_types,
        },
        "tool_results": {
            "status": tool_results_status,
            "source": (
                "commandExecution.aggregatedOutput/"
                "mcpToolCall.result/fileChange.changes"
                + (tool_result_source_suffix or "")
            ),
            "unmapped_item_types": unmapped_item_types,
        },
        "approvals": {
            "status": "missing",
            "source": "no_item_level_decision",
            "missing": ["item_level_approval"],
            "thread_level": {
                "approval_mode": str(thread.get("approval_mode") or "unknown"),
                "sandbox_policy": str(thread.get("sandbox_policy") or "unknown"),
            },
        },
        "runtime_git": {
            "status": (
                {
                    "full": "full",
                    "partial": "partial",
                }.get(runtime_git, "unavailable")
                if runtime_git_capture
                else "missing"
            ),
            "source": runtime_git_source,
            **(
                {"origin": runtime_git_origin}
                if runtime_git_origin
                else {}
            ),
            **(
                {
                    "historical_match": bool(runtime_git_historical_match),
                    "version_state": (
                        "unknown"
                        if runtime_git_historical_match is None
                        else ("match" if runtime_git_historical_match else "mismatch")
                    ),
                }
                if runtime_git_origin
                else {}
            ),
            **(
                {"missing": ["current_repo_snapshot"]}
                if runtime_git == "missing"
                else {}
            ),
        },
        "runtime_env": {
            "status": runtime_env,
            "source": (
                "detach_process_environment"
                if runtime_env != "missing"
                else "none"
            ),
        },
        "memory": {
            "status": memory_layer_status,
            "source": memory_layer_source,
            **(
                {"missing": ["task", "decisions", "evidence"]}
                if memory_layer_status == "missing"
                else {}
            ),
        },
        "policy": {
            "status": policy_layer_status,
            "source": policy_layer_source,
            **(
                {"missing": ["rules", "guard"]}
                if policy_layer_status == "missing"
                else {}
            ),
            **(
                {"guard_compiled": guard_compiled}
                if guard_compiled is not None
                else {}
            ),
        },
        "system_prompt": {
            "status": system_prompt_status,
            "source": system_prompt_source,
            **({"missing": system_prompt_missing} if system_prompt_missing else {}),
        },
        "model": {
            "status": "known" if model_name else "missing",
            "source": "codex_threads.model",
        },
    }
    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-codex-" + pc.sha256_bytes(str(thread["id"]).encode("utf-8"))[:12],
        "created_at": created_at,
        "source": source,
        "fidelity": {
            "identity": "source",
            "messages": messages_fidelity,
            "tool_calls": tool_fidelity,
            "runtime_git": runtime_git,
            "runtime_env": runtime_env,
            "system_prompt": system_prompt_status,
            "model": "known" if model_name else "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }
    if overlay is not None:
        manifest["overlay"] = overlay
    return manifest


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _prepare_output(out: Path) -> Path:
    out = Path(out)
    if out.exists():
        if not out.is_dir():
            raise pc.PassportError(f"输出路径已存在且不是目录: {out}")
        if any(out.iterdir()):
            raise pc.PassportError(f"输出目录已存在且非空，拒绝覆盖: {out}")
    return out


def _emit_progress(progress, stage: str) -> None:
    """Report a stage name only; never include session text."""
    if progress is not None:
        progress(stage)


def detach_legacy(
    source: Path, out: Path, environ=None, progress=None, disk_only: bool = False
) -> dict:
    _emit_progress(progress, "probing")
    out = _prepare_output(out)

    loaded = pc.load_legacy_handoff(source)
    _emit_progress(progress, "snapshotting")
    handoff = loaded["handoff"]
    handoff_bytes = loaded["handoff_bytes"]
    _emit_progress(progress, "parsing")
    turns, session_stats = build_legacy_turns(handoff)
    skipped_messages = 0
    if disk_only:
        all_sessions = sum(
            len(source_row.get("sessions") or [])
            for source_row in handoff["source_and_scope"]["sources"]
        )
        selected_sessions = sum(
            1
            for source_row in handoff["source_and_scope"]["sources"]
            for session in source_row.get("sessions") or []
            if (session.get("selection") or {}).get("selected")
        )
        skipped_messages = sum(
            len(session.get("messages") or [])
            for source_row in handoff["source_and_scope"]["sources"]
            for session in source_row.get("sessions") or []
            if (session.get("selection") or {}).get("selected")
        )
        session_stats = {
            "sessions_included": 0,
            "sessions_excluded": all_sessions - selected_sessions,
        }
        turns = []
    for turn in turns:
        pc.validate_document(turn, "turn")

    pc.ensure_layout(out)
    mapping = pc.map_legacy_handoff_to_project(source, out / pc.PROJECT_DIR)
    pc.write_jsonl_atomic(out / pc.TURNS_PATH, turns)
    agent = build_legacy_agent(handoff, handoff_bytes)
    pc.write_json_atomic(out / "agent.json", agent)
    runtime = write_runtime(out, source_kind="legacy", loaded=loaded, environ=environ)
    memory_policy = write_memory_policy(
        out, source_kind="legacy", loaded=loaded, disk_only=disk_only
    )

    relatives = ["agent.json", pc.TURNS_PATH]
    relatives += [f"{pc.PROJECT_DIR}/{name}" for name in mapping["files"]]
    relatives += runtime["files"]
    relatives += memory_policy["files"]
    runtime_git_layer_status = {
        "available": "legacy_materials",
        "partial": "partial",
        "unavailable": "unavailable",
    }.get(runtime["git"]["status"], "unavailable")
    manifest = build_legacy_manifest(
        handoff,
        handoff_bytes,
        _checksums(out, relatives),
        pc.now_iso(),
        runtime_env=runtime["env"]["status"],
        runtime_git_status=runtime_git_layer_status,
        runtime_git_source=runtime["git"].get("source") or "none",
        guard_compiled=memory_policy["policy"]["guard_status"] == "compiled",
        conversation_unavailable=disk_only,
        memory_decisions_missing=disk_only,
    )
    pc.write_json_atomic(out / "manifest.json", manifest)

    _emit_progress(progress, "verifying")
    summary = pc.validate_passport(out)
    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    if manifest["fidelity"]["runtime_git"] == "full":
        for item in runtime["git"].get("missing", []):
            entry = f"runtime/git: {item}"
            if entry not in missing:
                missing.append(entry)
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    if session_stats["sessions_excluded"]:
        warnings.append("sessions_excluded")
        missing.append(
            f"sessions: 排除 {session_stats['sessions_excluded']} 个未选择会话"
            "（selection.selected=false）"
        )
    if disk_only:
        warnings.append("disk_only_no_conversation")
        missing.append(
            f"conversation: 显式选择只取磁盘侧，跳过 {skipped_messages} 条会话消息"
        )
    return {
        "ok": True,
        "command": "detach",
        "source": "legacy",
        "input_kind": loaded["kind"],
        "disk_only": bool(disk_only),
        "conversation_skipped": bool(disk_only),
        "skipped_message_count": skipped_messages,
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": agent["identity_source"] != "source",
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "sessions_included": session_stats["sessions_included"],
        "sessions_excluded": session_stats["sessions_excluded"],
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "full_agent_transfer": is_full_agent_transfer(manifest["fidelity"]),
        "statement": _statement(manifest["source"]["kind"], manifest["fidelity"]),
        "deferred": mapping["deferred"],
    }


def detach_codex(
    session_id: str,
    out: Path,
    repo: str | None = None,
    codex_home: Path | None = None,
    environ=None,
    handoff: Path | str | None = None,
    allow_unknown_project: bool = False,
    compile_guard: bool = True,
    capture_git: bool = False,
    progress=None,
    zstd_path=None,
    extract_drafts: bool = False,
    session_ids: list[str] | None = None,
) -> dict:
    _emit_progress(progress, "probing")
    out = _prepare_output(out)
    selected_ids: list[str] = []
    for candidate in [session_id] + list(session_ids or []):
        value = str(candidate or "").strip()
        if value and value not in selected_ids:
            selected_ids.append(value)
    datas = [_load_codex_data(codex_home, sid) for sid in selected_ids]
    for sid, data in zip(selected_ids, datas):
        if not data["probe"]["available"] or data["thread"] is None:
            raise SourceError(
                "source_unavailable",
                "Codex 源不可用或指定 session 不存在；不回退 legacy，不编造会话。",
                {"session_id": sid, "source_probe": data["probe"]},
            )
    primary = datas[0]
    probe = primary["probe"]
    thread = primary["thread"]
    items: list[dict] = []
    for data in datas:
        items.extend(data["items"])
    if len(datas) > 1:
        cwds = {_norm_path(data["thread"].get("cwd")) for data in datas}
        cwds.discard(None)
        if len(cwds) > 1:
            raise SourceError(
                "mixed_projects",
                "一次只能迁移同一个项目（相同 cwd）下的多个 Codex 会话。",
                {"session_ids": selected_ids, "cwds": sorted(cwds)},
            )
        extra_limitations = [
            item
            for data in datas[1:]
            for item in data["probe"].get("limitations") or []
        ]
        probe["limitations"] = list(dict.fromkeys(probe["limitations"] + extra_limitations))
        probe["sessions"] = [
            dict(
                data["probe"].get("session") or {},
                session_id=data["thread"].get("id"),
                records=len(data["items"]),
            )
            for data in datas
        ]
        probe["merged_session_count"] = len(datas)
        probe["limitations"].append(
            f"已合并 {len(datas)} 个同一项目的 Codex 会话；"
            "agent.json 使用主会话元数据，每条 turn 的 session_id 保留各自来源"
        )
        items.sort(
            key=lambda it: (
                it.get("created_at_ms") or 0,
                str(it.get("thread_id") or ""),
                it.get("rollout_ordinal") or 0,
                str(it.get("item_id") or ""),
            )
        )
    if repo:
        for data in datas:
            session_thread = data["thread"]
            if session_thread.get("cwd") and _norm_path(repo) != _norm_path(session_thread["cwd"]):
                raise SourceError(
                    "repo_mismatch",
                    "指定 repo 与 Codex session 的 cwd 不一致，拒绝迁移错误项目。",
                    {"repo": str(repo), "session_cwd": session_thread.get("cwd")},
                )
    if capture_git and repo:
        try:
            capture_info = atc.repo_info(Path(repo))
        except (atc.GitError, OSError):
            capture_info = None
        if capture_info is not None:
            repo_remote = _normalize_remote(capture_info.get("remote"))
            for data in datas:
                codex_remote = _normalize_remote(data["thread"].get("git_origin_url"))
                if codex_remote and repo_remote and codex_remote != repo_remote:
                    raise SourceError(
                        "repo_mismatch",
                        "指定 repo 的 origin 与 Codex session 的 git_origin_url 不一致，拒绝捕获错误仓库。",
                        {
                            "repo_remote": capture_info.get("remote"),
                            "session_remote": data["thread"].get("git_origin_url"),
                        },
                    )

    overlay = None
    overlay_match = None
    overlay_loaded = None
    overlay_handoff = None
    if handoff:
        loaded_overlay = pc.load_legacy_handoff(Path(handoff))
        overlay_loaded = loaded_overlay
        overlay_handoff = loaded_overlay["handoff"]
        overlay_match = _overlay_project_match(thread, overlay_handoff)
        if overlay_match["status"] == "mismatch":
            raise SourceError(
                "project_mismatch",
                "overlay 项目身份与 Codex 会话不一致，拒绝合并错误项目。",
                {"overlay_match": overlay_match},
            )
        if overlay_match["status"] == "unknown" and not allow_unknown_project:
            raise SourceError(
                "project_unknown",
                "overlay 与 Codex 会话没有可比较的项目身份；"
                "如确认匹配，请显式加 --allow-unknown-project。",
                {"overlay_match": overlay_match},
            )
        overlay = {
            "source": (
                "legacy_bundle"
                if loaded_overlay["kind"] == "bundle"
                else "handoff.json"
            ),
            "handoff_id": overlay_handoff["handoff_id"],
            "project_key": overlay_match["project_key"],
            "project_match": overlay_match["status"],
            "allow_unknown_project": bool(allow_unknown_project),
            "merged": [],
        }

    _emit_progress(progress, "snapshotting")
    _emit_progress(progress, "parsing")
    turns, tool_results, stats, turn_limitations = build_codex_turns(thread, items)
    if not turns:
        raise SourceError(
            "source_unavailable",
            "Codex session 没有可迁移的消息或工具项。",
            {"session_id": session_id, "source_probe": probe},
        )
    session_rollouts: list[tuple[dict, dict, dict | None]] = []
    for data in datas:
        session_thread = data["thread"]
        item_rollout = load_codex_rollout(
            session_thread.get("rollout_path"), codex_home=codex_home, zstd_path=zstd_path
        )
        if item_rollout["reason"] == "zstd_backend_unavailable":
            raise SourceError(
                "zstd_backend_unavailable",
                "rollout 是 .zst，但没有可用的 zstd 解压后端；不回退 legacy，不生成不完整 Passport。",
                {
                    "session_id": session_thread.get("id"),
                    "rollout": session_thread.get("rollout_path"),
                    "zstd_backend": item_rollout.get("zstd_backend"),
                },
            )
        item_merge = None
        if item_rollout["status"] == "available":
            if len(datas) == 1:
                scoped_turns = turns
            else:
                scoped_turns = [
                    turn for turn in turns if turn.get("session_id") == session_thread.get("id")
                ]
            item_merge = merge_rollout_tool_outputs(
                scoped_turns, item_rollout["records"], tool_results
            )
        session_rollouts.append((session_thread, item_rollout, item_merge))
    rollout = session_rollouts[0][1]
    merge_stats = session_rollouts[0][2]
    if len(datas) > 1:
        merges = [item[2] for item in session_rollouts if item[2] is not None]
        if merges:
            merge_stats = {
                key: sum(int(item.get(key) or 0) for item in merges)
                for key in merges[0].keys()
            }
        else:
            merge_stats = None
    if any(item[2] is not None for item in session_rollouts):
        stats["tool_calls_with_result"] = sum(
            1
            for turn in turns
            for call in turn["tool_calls"]
            if call["result_excerpt"] is not None
            or call["result_ref"] is not None
            or call["name"] == "fileChange"
        )
    for turn in turns:
        pc.validate_document(turn, "turn")
    probe["mapped_item_types"] = sorted(stats["mapped_item_types"])
    probe["skipped_items"] = dict(sorted(stats["skipped"].items()))
    probe["limitations"].extend(turn_limitations)

    pc.ensure_layout(out)
    pc.write_jsonl_atomic(out / pc.TURNS_PATH, turns)
    for relative, data_bytes in sorted(tool_results.items()):
        pc.write_atomic(pc.passport_path(out, relative), data_bytes)
    instructions = write_rollout_instructions(out, rollout)
    draft_files: list[str] = []
    draft_summary = {"status": "disabled", "canonical": False}
    if extract_drafts:
        if rollout["status"] != "available":
            draft_summary = {
                "status": "skipped",
                "canonical": False,
                "reason": rollout["reason"],
                "files": [],
                "summary": None,
                "limitations": ["rollout 不可用，无法提取草稿"],
            }
            probe["limitations"].append(
                f"draft extraction skipped: rollout {rollout['reason']}"
            )
        else:
            try:
                document = dx.extract_drafts(
                    rollout["records"],
                    rollout["line_numbers"],
                    session_id=session_id,
                    rollout={
                        "path": thread.get("rollout_path"),
                        "source": rollout.get("source"),
                        "compressed": bool(rollout.get("compressed")),
                        "sha256": rollout.get("sha256"),
                        "compressed_sha256": rollout.get("compressed_sha256"),
                        "decompressed_sha256": rollout.get("decompressed_sha256"),
                        "zstd_backend": rollout.get("zstd_backend"),
                    },
                    source_kind="codex",
                )
                written = dx.write_drafts(out, document)
                draft_files = list(written["files"])
                draft_summary = {
                    "status": "draft",
                    "canonical": False,
                    "reason": None,
                    "files": draft_files,
                    "summary": written.get("summary"),
                    "limitations": written.get("limitations") or [],
                }
            except (OSError, pc.PassportError) as exc:
                draft_summary = {
                    "status": "failed",
                    "canonical": False,
                    "reason": type(exc).__name__,
                    "files": [],
                    "summary": None,
                    "limitations": [str(exc)],
                }
                probe["limitations"].append(f"draft extraction failed: {exc}")
    probe["drafts"] = draft_summary
    source_hashes = None
    if rollout.get("path"):
        source_path = Path(rollout["path"])
        before = rollout.get("compressed_sha256") or rollout.get("sha256")
        try:
            after = pc.sha256_file(source_path)
        except OSError:
            after = None
        source_hashes = {
            "path": str(source_path),
            "before": before,
            "after": after,
            "unchanged": (before == after) if before and after else None,
        }
    if rollout["status"] == "available":
        authority = rollout_authority(
            rollout, session_id=session_id, codex_home=codex_home
        )
        if not authority.get("authoritative"):
            probe["limitations"].append(
                f"rollout_not_authoritative:{authority.get('reason')}"
            )
        probe["rollout"] = {
            "status": "available",
            "source": rollout.get("source") or "rollout_jsonl",
            "reason": None,
            "path": thread.get("rollout_path"),
            "sha256": rollout["sha256"],
            "authority": authority,
            "compressed": bool(rollout.get("compressed")),
            "compressed_sha256": rollout.get("compressed_sha256"),
            "decompressed_sha256": rollout.get("decompressed_sha256"),
            "record_count": rollout["record_count"],
            "invalid_json_lines": rollout["invalid_json_lines"],
            "zstd_backend": rollout.get("zstd_backend"),
            "base_instructions_status": instructions["base_status"],
            "developer_instructions_occurrences": instructions["document"][
                "developer"
            ]["occurrences"],
            "developer_instructions_unique": instructions["document"]["developer"][
                "unique"
            ],
            "merged_function_call_outputs": merge_stats["merged_function"],
            "duplicate_function_call_outputs": merge_stats["duplicates"],
            "merged_custom_tool_call_outputs": merge_stats["merged_custom"],
        }
        probe["unmatched_function_call_outputs"] = merge_stats[
            "unmatched_function_call_outputs"
        ]
        probe["unmatched_function_calls"] = merge_stats[
            "unmatched_function_calls"
        ]
        probe["unmatched_custom_tool_call_outputs"] = merge_stats[
            "unmatched_custom_tool_call_outputs"
        ]
        probe["unmatched_custom_tool_calls"] = merge_stats[
            "unmatched_custom_tool_calls"
        ]
        probe["rollout_duplicate_results"] = merge_stats["duplicates"]
    else:
        probe["rollout"] = {
            "status": "unavailable",
            "source": "rollout_jsonl",
            "reason": rollout["reason"],
            "sha256": None,
            "record_count": 0,
            "invalid_json_lines": 0,
        }
        probe["limitations"].append(
            f"rollout 不可用：{rollout['reason']}；未读取、未解压，"
            "指令与 rollout 工具结果保持不可用"
        )
    if len(datas) > 1:
        probe["rollout_sessions"] = [
            {
                "session_id": session_thread.get("id"),
                "rollout_path": session_thread.get("rollout_path"),
                "status": item_rollout.get("status"),
                "reason": item_rollout.get("reason"),
                "sha256": item_rollout.get("sha256"),
                "record_count": item_rollout.get("record_count"),
                "merged": item_merge is not None,
            }
            for session_thread, item_rollout, item_merge in session_rollouts
        ]
        if extract_drafts:
            probe["limitations"].append(
                "多会话包仅从主会话 rollout 提取草稿；其余会话不生成草稿"
            )
        if isinstance(source_hashes, dict):
            session_hashes = []
            for session_thread, item_rollout, _merge in session_rollouts:
                candidate_path = item_rollout.get("path")
                before_hash = item_rollout.get("compressed_sha256") or item_rollout.get("sha256")
                after_hash = None
                if candidate_path:
                    try:
                        after_hash = pc.sha256_file(Path(candidate_path))
                    except OSError:
                        after_hash = None
                session_hashes.append(
                    {
                        "session_id": session_thread.get("id"),
                        "path": str(candidate_path) if candidate_path else None,
                        "before": before_hash,
                        "after": after_hash,
                        "unchanged": (
                            (before_hash == after_hash) if before_hash and after_hash else None
                        ),
                    }
                )
            source_hashes["sessions"] = session_hashes

    index = {
        "schema_version": "agentpassport.history_index.v0",
        "generated_at": pc.now_iso(),
        "source_probe": probe,
    }
    pc.write_json_atomic(out / "memory" / "history_index.json", index)

    agent = build_codex_agent(thread, system_prompt_ref=instructions["base_ref"])
    pc.write_json_atomic(out / "agent.json", agent)
    git_capture = None
    if capture_git:
        git_capture = capture_current_repo_git(
            out,
            Path(repo) if repo else None,
            session_git_sha=thread.get("git_sha"),
            project_key=(overlay or {}).get("project_key"),
        )
    runtime = write_runtime(
        out,
        source_kind="codex",
        environ=environ,
        git_capture=git_capture,
        repo=repo,
    )
    memory_policy = write_memory_policy(
        out,
        source_kind="codex",
        overlay_loaded=overlay_loaded,
        compile_guard=compile_guard,
    )
    project_files = []
    if overlay_loaded is not None:
        pc.write_atomic(
            out / pc.PROJECT_DIR / "handoff.json",
            overlay_loaded["handoff_bytes"],
        )
        pc.write_text_atomic(
            out / pc.PROJECT_DIR / "handoff.md",
            pc.render_handoff_md(overlay_handoff),
        )
        pc.write_text_atomic(
            out / pc.PROJECT_DIR / "evidence.md",
            pc.render_evidence_md(overlay_handoff),
        )
        project_files = [
            "project/handoff.json",
            "project/handoff.md",
            "project/evidence.md",
        ]
        if memory_policy.get("overlay"):
            overlay["merged"] = memory_policy["overlay"]["merged"]
            overlay["guard"] = memory_policy["overlay"]["guard"]
        overlay["project_source"] = "overlay"
    relatives = ["agent.json", pc.TURNS_PATH, "memory/history_index.json"]
    relatives += sorted(tool_results)
    relatives += runtime["files"]
    relatives += memory_policy["files"]
    relatives += instructions["files"]
    relatives += draft_files
    relatives += project_files
    git_runtime = runtime["git"]
    runtime_git_flat = {
        "available": "full",
        "partial": "partial",
    }.get(git_runtime.get("status"), "missing")
    overlay_policy = (memory_policy.get("overlay") or {}).get("policy_status")
    memory_layer_status = "overlay" if overlay_loaded is not None else "missing"
    policy_layer_status = (
        overlay_policy if overlay_loaded is not None else "missing"
    )
    memory_layer_source = (
        "overlay_handoff" if overlay_loaded is not None else "none"
    )
    policy_layer_source = (
        "overlay_handoff" if overlay_loaded is not None else "none"
    )
    guard_compiled = (
        ((memory_policy.get("overlay") or {}).get("guard") or {}).get("compiled")
        if overlay_loaded is not None
        else None
    )
    base_mapped = instructions["base_status"] == "full"
    system_prompt_status = "partial" if base_mapped else "missing"
    system_prompt_source = (
        "rollout.session_meta.base_instructions"
        if base_mapped
        else "unavailable"
    )
    system_prompt_missing = (
        ["agent_specific_identity", "goals", "capabilities"]
        if base_mapped
        else None
    )
    tool_result_suffix = ""
    if merge_stats is not None:
        if merge_stats["merged_function"]:
            tool_result_suffix += "+rollout.function_call_output"
        if merge_stats["merged_custom"]:
            tool_result_suffix += "+rollout.custom_tool_call_output"
    manifest = build_codex_manifest(
        thread,
        stats,
        _checksums(out, relatives),
        pc.now_iso(),
        runtime_env=runtime["env"]["status"],
        runtime_git=runtime_git_flat,
        runtime_git_source=git_runtime.get("source") or "none",
        runtime_git_origin=git_runtime.get("origin"),
        runtime_git_historical_match=git_runtime.get("historical_match"),
        runtime_git_capture=capture_git,
        memory_layer_status=memory_layer_status,
        memory_layer_source=memory_layer_source,
        policy_layer_status=policy_layer_status,
        policy_layer_source=policy_layer_source,
        guard_compiled=guard_compiled,
        overlay=overlay,
        system_prompt_status=system_prompt_status,
        system_prompt_source=system_prompt_source,
        system_prompt_missing=system_prompt_missing,
        tool_result_source_suffix=tool_result_suffix,
        function_call_output_unmatched=(
            merge_stats["unmatched_function_call_outputs"]
            if merge_stats is not None
            else None
        ),
    )
    pc.write_json_atomic(out / "manifest.json", manifest)

    _emit_progress(progress, "verifying")
    summary = pc.validate_passport(out)
    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    if probe["limitations"]:
        warnings.append("source_probe_limitations")
    if overlay is not None and overlay["project_match"] == "unknown":
        warnings.append("overlay_project_unknown")
    warnings = list(dict.fromkeys(warnings))
    return {
        "ok": True,
        "command": "detach",
        "source": "codex",
        "input_kind": "codex_state",
        "source_hashes": source_hashes,
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": agent["identity_source"] != "source",
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "tool_item_count": stats["tool_items"],
        "skipped_item_count": sum(stats["skipped"].values()),
        "sessions_included": len(datas),
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "instructions": instructions["report"],
        "drafts": draft_summary,
        "full_agent_transfer": is_full_agent_transfer(manifest["fidelity"]),
        "statement": _statement(manifest["source"]["kind"], manifest["fidelity"]),
        "overlay": overlay,
        "overlay_match": overlay_match,
        "source_probe": probe,
        "deferred": [
            "workspace attach 应用 current_repo_snapshot 快照：待后续集成",
        ],
    }


def extract_drafts_for_passport(
    passport: Path,
    *,
    rollout_path=None,
    zstd_path=None,
    out: Path | None = None,
) -> dict:
    """Extract drafts into a sidecar; never modify the existing Passport."""
    passport = Path(passport)
    if not (passport / "manifest.json").is_file():
        raise pc.PassportError(f"不是有效的 Passport: {passport}")
    target = Path(out) if out else Path(str(passport) + ".extraction")
    _prepare_output(target)
    try:
        target.resolve().relative_to(passport.resolve())
        raise pc.PassportError("sidecar 输出不能位于 Passport 内，避免修改已发布产物。")
    except ValueError:
        pass
    history_path = passport / "memory" / "history_index.json"
    history = pc.read_json(history_path) if history_path.is_file() else {}
    source_probe = history.get("source_probe") or {}
    session_id = (source_probe.get("thread") or {}).get("id") if isinstance(source_probe, dict) else None
    selected_rollout = rollout_path or (source_probe.get("rollout") or {}).get("path")
    if not selected_rollout:
        raise SourceError(
            "rollout_missing",
            "Passport 没有记录 rollout 路径；请用 --rollout 指定。",
            {"passport": str(passport)},
        )
    loaded = load_codex_rollout(selected_rollout, zstd_path=zstd_path)
    if loaded["status"] != "available":
        raise SourceError(
            loaded["reason"] or "source_unavailable",
            "rollout 不可用，无法提取草稿。",
            {
                "rollout": str(selected_rollout),
                "reason": loaded["reason"],
                "zstd_backend": loaded.get("zstd_backend"),
            },
        )
    manifest_before = pc.sha256_file(passport / "manifest.json")
    agent_before = pc.sha256_file(passport / "agent.json")
    document = dx.extract_drafts(
        loaded["records"],
        loaded["line_numbers"],
        session_id=session_id,
        rollout={
            "path": str(selected_rollout),
            "source": loaded.get("source"),
            "compressed": bool(loaded.get("compressed")),
            "sha256": loaded.get("sha256"),
            "compressed_sha256": loaded.get("compressed_sha256"),
            "decompressed_sha256": loaded.get("decompressed_sha256"),
            "zstd_backend": loaded.get("zstd_backend"),
        },
        source_kind="codex",
    )
    document["source"]["passport"] = str(passport.resolve())
    passport_before = pc.tree_sha256(passport)
    written = dx.write_drafts(target, document)
    manifest_after = pc.sha256_file(passport / "manifest.json")
    agent_after = pc.sha256_file(passport / "agent.json")
    pc.validate_passport(passport)
    passport_after = pc.tree_sha256(passport)
    integrity = dx.record_passport_integrity(
        target, before=passport_before, after=passport_after
    )
    return {
        "ok": True,
        "command": "extract-drafts",
        "passport": str(passport.resolve()),
        "out": str(target.resolve()),
        "source": "codex",
        "drafts": {
            "status": "draft",
            "canonical": False,
            "summary": written.get("summary"),
            "files": written.get("files"),
            "limitations": written.get("limitations"),
        },
        "passport_unchanged": (
            integrity["passport_unchanged"]
            and manifest_before == manifest_after
            and agent_before == agent_after
        ),
        "passport_hash_before": passport_before,
        "passport_hash_after": passport_after,
        "integrity": {
            "passport_unchanged": integrity["passport_unchanged"],
            "passport_hash_before": passport_before,
            "passport_hash_after": passport_after,
            "manifest_unchanged": manifest_before == manifest_after,
            "agent_unchanged": agent_before == agent_after,
        },
        "full_agent_transfer": False,
    }


def detach_claude(
    session_id: str,
    out: Path,
    *,
    claude_home: Path | None = None,
    session_file: Path | None = None,
    repo: str | None = None,
    handoff: Path | str | None = None,
    allow_unknown_project: bool = False,
    compile_guard: bool = True,
    capture_git: bool = False,
    environ=None,
    claude_bin: str | None = None,
    progress=None,
    session_ids: list[str] | None = None,
) -> dict:
    """Detach one or more Claude Code sessions into an atomic Passport.

    The Claude home is only read. Output is built in ``out.tmp-*`` and published
    with one rename after schema validation and a source-hash recheck.
    """
    _emit_progress(progress, "probing")
    out = Path(out)
    _prepare_output(out)
    home = cn.resolve_claude_home(claude_home)
    selected_ids: list[str] = []
    for candidate in [session_id] + list(session_ids or []):
        value = str(candidate or "").strip()
        if value and value not in selected_ids:
            selected_ids.append(value)
    if session_file is not None and len(selected_ids) > 1:
        raise SourceError(
            "source_unavailable",
            "多会话模式不支持 session_file；请按 session_id 从 Claude home 读取。",
        )
    loaded_many: list[tuple[str, Path, dict, dict]] = []
    for sid in selected_ids:
        if session_file is not None and sid == session_id:
            session_path = Path(session_file)
        else:
            session_path = cn.find_session_file(home, sid)
        hash_home = home if (claude_home is not None or session_file is None) else None
        _emit_progress(progress, "snapshotting")
        try:
            before_one = cn._source_hash_scope(hash_home, session_path)
        except OSError as exc:
            raise SourceError(
                "source_unavailable",
                f"Claude 源文件不可读: {exc}",
                {"session_file": str(session_path)},
            ) from exc
        _emit_progress(progress, "parsing")
        try:
            parsed = cn.parse_session_file(session_path, session_id=sid)
        except cn.ClaudeSourceError as exc:
            raise SourceError(exc.code, str(exc), exc.details) from exc
        loaded_many.append((sid, session_path, parsed, before_one))
    session_path = loaded_many[0][1]
    loaded = loaded_many[0][2]
    before_hashes = loaded_many[0][3]

    cwds = {_norm_path(item[2].get("cwd")) for item in loaded_many}
    cwds.discard(None)
    if len(cwds) > 1:
        raise SourceError(
            "mixed_projects",
            "一次只能迁移同一个项目（相同 cwd）下的多个 Claude 会话。",
            {"session_ids": selected_ids, "cwds": sorted(cwds)},
        )
    if repo:
        for sid, _path, parsed, _before in loaded_many:
            if parsed.get("cwd") and _norm_path(repo) != _norm_path(parsed["cwd"]):
                raise SourceError(
                    "repo_mismatch",
                    "指定 repo 与 Claude session 的 cwd 不一致，拒绝迁移错误项目。",
                    {"repo": str(repo), "session_cwd": parsed.get("cwd")},
                )
    if capture_git and not repo:
        # Explicitly recorded as unavailable by write_runtime; no guessing.
        pass

    overlay = None
    overlay_match = None
    overlay_loaded = None
    if handoff:
        loaded_overlay = pc.load_legacy_handoff(Path(handoff))
        overlay_loaded = loaded_overlay
        overlay_handoff = loaded_overlay["handoff"]
        thread_ref = {
            "cwd": loaded.get("cwd"),
            "git_sha": None,
            "git_origin_url": None,
            "git_branch": loaded.get("git_branch"),
        }
        overlay_match = _overlay_project_match(thread_ref, overlay_handoff)
        if overlay_match["status"] == "mismatch":
            raise SourceError(
                "project_mismatch",
                "overlay 项目身份与 Claude 会话不一致，拒绝合并错误项目。",
                {"overlay_match": overlay_match},
            )
        if overlay_match["status"] == "unknown" and not allow_unknown_project:
            raise SourceError(
                "project_unknown",
                "overlay 与 Claude 会话没有可比较的项目身份；"
                "如确认匹配，请显式加 --allow-unknown-project。",
                {"overlay_match": overlay_match},
            )
        overlay = {
            "source": (
                "legacy_bundle"
                if loaded_overlay["kind"] == "bundle"
                else "handoff.json"
            ),
            "handoff_id": overlay_handoff["handoff_id"],
            "project_key": overlay_match["project_key"],
            "project_match": overlay_match["status"],
            "allow_unknown_project": bool(allow_unknown_project),
            "merged": [],
        }

    turns: list[dict] = []
    tool_results: dict[str, bytes] = {}
    stats: dict | None = None
    detail: dict | None = None
    turn_limitations: list[str] = []
    session_details: list[dict] = []

    def merge_stats(target: dict, extra: dict) -> None:
        for key, value in extra.items():
            if isinstance(value, dict):
                bucket = target.get(key)
                if not isinstance(bucket, dict):
                    bucket = {}
                    target[key] = bucket
                for sub_key, sub_value in value.items():
                    if isinstance(sub_value, (int, float)) and not isinstance(sub_value, bool):
                        bucket[sub_key] = bucket.get(sub_key, 0) + sub_value
                    else:
                        bucket.setdefault(sub_key, sub_value)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                current = target.get(key, 0)
                target[key] = (current if isinstance(current, (int, float)) else 0) + value
            else:
                target.setdefault(key, value)

    for sid, path, parsed, _before in loaded_many:
        try:
            part_turns, part_tool, part_stats, part_detail, part_limitations = (
                cn.build_claude_turns(parsed)
            )
        except cn.ClaudeSourceError as exc:
            raise SourceError(exc.code, str(exc), exc.details) from exc
        if not part_turns:
            raise SourceError(
                "source_unavailable",
                "Claude 会话没有可迁移的消息或工具调用。",
                {"session_id": sid, "session_file": str(path)},
            )
        for turn in part_turns:
            turn["ordinal"] = len(turns) + 1
            turns.append(turn)
        for relative, blob in part_tool.items():
            target = relative
            if target in tool_results and tool_results[target] != blob:
                suffix = Path(relative).suffix
                stem = Path(relative).stem
                parent = Path(relative).parent.as_posix()
                tag = pc.sha256_bytes(sid.encode("utf-8"))[:8]
                target = f"{parent}/{stem}-{tag}{suffix}"
                index = 2
                while target in tool_results and tool_results[target] != blob:
                    target = f"{parent}/{stem}-{tag}-{index}{suffix}"
                    index += 1
            tool_results[target] = blob
        if stats is None:
            stats = dict(part_stats)
            detail = part_detail
        else:
            merge_stats(stats, part_stats)
        turn_limitations.extend(part_limitations)
        session_details.append(
            {
                "session_id": parsed.get("session_id"),
                "file": parsed.get("path"),
                "sha256": parsed.get("sha256"),
                "records": parsed.get("record_count"),
                "cwd": parsed.get("cwd"),
                "conversation_records": part_stats.get("conversation_records", 0),
                "tool_calls": part_stats.get("tool_calls", 0),
                "tool_calls_with_result": part_stats.get("tool_calls_with_result", 0),
            }
        )
    if detail is None:
        detail = session_details[0] if session_details else {}
    if len(loaded_many) > 1:
        detail["merged_sessions"] = session_details
        turn_limitations.append(
            f"已合并 {len(loaded_many)} 个同一项目的 Claude 会话；"
            "agent.json 使用主会话元数据，每条 turn 的 session_id 保留各自来源"
        )
    for turn in turns:
        pc.validate_document(turn, "turn")

    temp = out.parent / f"{out.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
    if temp.exists():
        shutil.rmtree(temp)
    temp.mkdir(parents=True)
    try:
        pc.ensure_layout(temp)
        pc.write_jsonl_atomic(temp / pc.TURNS_PATH, turns)
        for relative, data_bytes in sorted(tool_results.items()):
            pc.write_atomic(pc.passport_path(temp, relative), data_bytes)

        probe_doc = {
            "source": "claude",
            "available": True,
            "version": loaded["version"],
            "session": {
                "id": loaded["session_id"],
                "file": loaded["path"],
                "sha256": loaded["sha256"],
                "records": loaded["record_count"],
                "conversation_records": stats["conversation_records"],
            },
            "verified_fields": [
                "sessionId",
                "type",
                "timestamp",
                "message.role",
                "message.content",
                "message.id",
                "message.model",
                "tool_use.id",
                "tool_result.tool_use_id",
                "permissionDecision",
                "isSidechain",
            ],
            "mapped_record_types": ["user", "assistant"],
            "ignored_record_types": {
                name: stats.get(f"metadata_{name}", 0)
                for name in cn.KNOWN_METADATA_TYPES
                if stats.get(f"metadata_{name}", 0)
            },
            "unknown_record_types": stats["unknown_record_types"],
            "limitations": list(dict.fromkeys(turn_limitations + detail["limitations"])),
            "system_prompt": "missing",
            "subagents": (
                "partial" if stats["sidechain_records"] else "unavailable"
            ),
        }
        if len(loaded_many) > 1:
            probe_doc["sessions"] = session_details
            probe_doc["merged_session_count"] = len(loaded_many)
        index = {
            "schema_version": "agentpassport.history_index.v0",
            "generated_at": pc.now_iso(),
            "source_probe": probe_doc,
            "session": {
                "id": loaded["session_id"],
                "file": loaded["path"],
                "version": loaded["version"],
                "sha256": loaded["sha256"],
            },
            "subagents": {
                "status": (
                    "partial" if stats["sidechain_records"] else "unavailable"
                ),
                "records": stats["sidechain_records"],
                "reason": (
                    "claude_sidechain_topology_unverified"
                    if stats["sidechain_records"]
                    else "claude_session_has_no_verified_subagent_topology"
                ),
                "file": cn.SIDECHAIN_FILE if stats["sidechain_records"] else None,
            },
            "orphan_tool_results": stats["orphan_tool_results"],
            "limitations": probe_doc["limitations"],
        }
        if len(loaded_many) > 1:
            index["sessions"] = session_details
        pc.write_json_atomic(temp / "memory" / "history_index.json", index)

        agent = cn.build_claude_agent(loaded, stats)
        pc.write_json_atomic(temp / "agent.json", agent)

        git_capture = None
        if capture_git:
            git_capture = capture_current_repo_git(
                temp,
                Path(repo) if repo else None,
                session_git_sha=None,
                project_key=(overlay or {}).get("project_key"),
            )
        runtime = write_runtime(
            temp,
            source_kind="claude",
            environ=environ,
            git_capture=git_capture,
            repo=repo,
        )
        memory_policy = write_memory_policy(
            temp,
            source_kind="claude",
            overlay_loaded=overlay_loaded,
            compile_guard=compile_guard,
        )
        project_files = []
        if overlay_loaded is not None:
            pc.write_atomic(
                temp / pc.PROJECT_DIR / "handoff.json",
                overlay_loaded["handoff_bytes"],
            )
            pc.write_text_atomic(
                temp / pc.PROJECT_DIR / "handoff.md",
                pc.render_handoff_md(overlay_handoff),
            )
            pc.write_text_atomic(
                temp / pc.PROJECT_DIR / "evidence.md",
                pc.render_evidence_md(overlay_handoff),
            )
            project_files = [
                "project/handoff.json",
                "project/handoff.md",
                "project/evidence.md",
            ]
            if memory_policy.get("overlay"):
                overlay["merged"] = memory_policy["overlay"]["merged"]
                overlay["guard"] = memory_policy["overlay"]["guard"]
            overlay["project_source"] = "overlay"

        relatives = ["agent.json", pc.TURNS_PATH, "memory/history_index.json"]
        relatives += sorted(tool_results)
        relatives += runtime["files"]
        relatives += memory_policy["files"]
        relatives += project_files
        git_runtime = runtime["git"]
        runtime_git_flat = {
            "available": "full",
            "partial": "partial",
        }.get(git_runtime.get("status"), "missing")
        overlay_policy = (memory_policy.get("overlay") or {}).get("policy_status")
        memory_layer_status = "overlay" if overlay_loaded is not None else "missing"
        policy_layer_status = (
            overlay_policy if overlay_loaded is not None else "missing"
        )
        guard_compiled = (
            ((memory_policy.get("overlay") or {}).get("guard") or {}).get("compiled")
            if overlay_loaded is not None
            else None
        )
        manifest = cn.build_claude_manifest(
            loaded,
            stats,
            _checksums(temp, relatives),
            pc.now_iso(),
            runtime_env=runtime["env"]["status"],
            runtime_git=runtime_git_flat,
            runtime_git_source=git_runtime.get("source") or "none",
            runtime_git_origin=git_runtime.get("origin"),
            runtime_git_historical_match=git_runtime.get("historical_match"),
            runtime_git_capture=capture_git,
            memory_layer_status=memory_layer_status,
            memory_layer_source=(
                "overlay_handoff" if overlay_loaded is not None else "none"
            ),
            policy_layer_status=policy_layer_status,
            policy_layer_source=(
                "overlay_handoff" if overlay_loaded is not None else "none"
            ),
            guard_compiled=guard_compiled,
            overlay=overlay,
        )
        pc.write_json_atomic(temp / "manifest.json", manifest)
        _emit_progress(progress, "verifying")
        summary = pc.validate_passport(temp)
        after_scopes: list[tuple[str, Path, dict, dict]] = []
        for sid, path, _parsed, before_one in loaded_many:
            scope_home = home if (claude_home is not None or session_file is None) else None
            try:
                after_one = cn._source_hash_scope(scope_home, path)
            except OSError as exc:
                raise SourceError(
                    "source_mutated",
                    f"Claude 源文件在 detach 期间不可读: {exc}",
                    {"session_file": str(path)},
                ) from exc
            after_scopes.append((sid, path, before_one, after_one))
        after_hashes = after_scopes[0][3]
        mutated = [row for row in after_scopes if row[2] != row[3]]
        if mutated:
            raise SourceError(
                "source_mutated",
                "Claude 源文件在 detach 期间发生变化；不发布半成品。",
                {"session_file": str(mutated[0][1])},
            )
        if out.exists():
            try:
                out.rmdir()
            except OSError as exc:
                raise pc.PassportError(
                    f"输出目录已存在且无法安全替换: {out}"
                ) from exc
        os.replace(temp, out)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    if probe_doc["limitations"]:
        warnings.append("source_probe_limitations")
    if overlay is not None and overlay["project_match"] == "unknown":
        warnings.append("overlay_project_unknown")
    warnings = list(dict.fromkeys(warnings))
    created_at = manifest["created_at"]
    detach_report = {
        "ok": True,
        "command": "detach",
        "detach_id": "detach-claude-"
        + pc.sha256_bytes((loaded["session_id"] + created_at).encode("utf-8"))[:12],
        "status": "detached",
        "source": "claude",
        "input_kind": "claude_session_jsonl",
        "source_detail": {
            "kind": "claude",
            "session_id": loaded["session_id"],
            "session_ids": selected_ids,
            "session_file": loaded["path"],
            "version": loaded["version"],
        },
        "source_hashes": {
            "before": before_hashes,
            "after": after_hashes,
            "unchanged": before_hashes == after_hashes,
            **(
                {
                    "sessions": [
                        {
                            "session_id": row[0],
                            "session_file": str(row[1]),
                            "before": row[2],
                            "after": row[3],
                            "unchanged": row[2] == row[3],
                        }
                        for row in after_scopes
                    ]
                }
                if len(loaded_many) > 1
                else {}
            ),
        },
        "stats": {
            "records": loaded["record_count"],
            "conversation_records": stats["conversation_records"],
            "turns": summary["turn_count"],
            "messages": stats["mapped_message_turns"],
            "tool_calls": stats["tool_calls"],
            "tool_calls_with_result": stats["tool_calls_with_result"],
            "orphan_tool_results": stats["orphan_tool_results"],
            "subagents": stats["sidechain_records"],
            "unknown_records": stats["unknown_records"],
        },
        "limitations": probe_doc["limitations"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": True,
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "tool_item_count": stats["tool_calls"],
        "skipped_item_count": (
            stats["unknown_records"]
            + stats["unmapped_message_records"]
            + stats["orphan_tool_results"]
        ),
        "sessions_included": len(loaded_many),
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "instructions": None,
        "full_agent_transfer": is_full_agent_transfer(manifest["fidelity"]),
        "statement": _statement("claude", manifest["fidelity"]),
        "overlay": overlay,
        "overlay_match": overlay_match,
        "source_probe": probe_doc,
        "source_stats": detail,
        "deferred": [
            "claude_session 原生水合未实现；本步只交付 claude_workspace",
        ],
    }
    return detach_report


def _detach_native_sessions(
    source: str,
    session_id: str,
    out: Path,
    *,
    home: Path,
    home_explicit: bool = True,
    cli_home: Path | None = None,
    session_ids: list[str] | None = None,
    repo: str | None = None,
    handoff: Path | str | None = None,
    allow_unknown_project: bool = False,
    compile_guard: bool = True,
    capture_git: bool = False,
    environ=None,
    progress=None,
) -> dict:
    """Shared atomic detach flow for Antigravity and Cursor local stores."""
    _emit_progress(progress, "probing")
    out = Path(out)
    _prepare_output(out)
    if source == "antigravity":
        label = "Antigravity"
        module = ag
        resolve_home = ag.resolve_antigravity_home
    elif source == "cursor":
        label = "Cursor"
        module = cu
        resolve_home = cu.resolve_cursor_user_dir
    else:  # pragma: no cover - internal guard
        raise SourceError("source_unavailable", "未知原生来源。")
    source_home_value = home if home_explicit else resolve_home(home)
    selected_ids: list[str] = []
    for candidate in [session_id] + list(session_ids or []):
        value = str(candidate or "").strip()
        if value and value not in selected_ids:
            selected_ids.append(value)
    if not selected_ids:
        raise SourceError("source_unavailable", f"缺少 {label} session id。")
    loaded_many: list[tuple[str, dict, dict]] = []
    cursor_query_log: list[dict] = []
    for sid in selected_ids:
        _emit_progress(progress, "snapshotting")
        try:
            if source == "antigravity":
                before_one = ag._source_hash_scope(source_home_value, session_id=sid)
            else:
                before_one = cu._source_hash_scope(
                    source_home_value, sid, cli_home=cli_home
                )
        except OSError as exc:
            raise SourceError(
                "source_unavailable",
                f"{label} 源文件不可读: {exc}",
                {"session_id": sid},
            ) from exc
        _emit_progress(progress, "parsing")
        try:
            if source == "antigravity":
                parsed = ag.load_session(source_home_value, sid)
            else:
                parsed = cu.load_session(
                    source_home_value,
                    sid,
                    cli_home=cli_home,
                    query_log=cursor_query_log,
                )
        except (ag.AntigravitySourceError if source == "antigravity" else cu.CursorSourceError) as exc:
            raise SourceError(exc.code, str(exc), exc.details) from exc
        loaded_many.append((sid, parsed, before_one))
    loaded = loaded_many[0][1]
    before_hashes = loaded_many[0][2]

    projects: set[str] = set()
    missing_project = False
    for _sid, parsed, _before in loaded_many:
        value = parsed.get("project_path") or parsed.get("cwd")
        normalized = _norm_path(value)
        if normalized:
            projects.add(normalized)
        else:
            missing_project = True
    if len(projects) > 1:
        raise SourceError(
            "mixed_projects",
            f"一次只能迁移同一个项目下的多个 {label} 会话。",
            {"session_ids": selected_ids, "projects": sorted(projects)},
        )
    if projects and missing_project:
        raise SourceError(
            "mixed_projects",
            f"所选 {label} 会话中有部分没有关联到同一项目；请只选择同一项目的会话。",
            {"session_ids": selected_ids},
        )
    if repo:
        for sid, parsed, _before in loaded_many:
            source_project = parsed.get("project_path") or parsed.get("cwd")
            if source_project and _norm_path(repo) != _norm_path(source_project):
                raise SourceError(
                    "repo_mismatch",
                    f"指定 repo 与 {label} 会话记录的项目不一致，拒绝迁移错误项目。",
                    {"repo": str(repo), "session_project": source_project, "session_id": sid},
                )

    overlay = None
    overlay_match = None
    overlay_loaded = None
    if handoff:
        loaded_overlay = pc.load_legacy_handoff(Path(handoff))
        overlay_loaded = loaded_overlay
        overlay_handoff = loaded_overlay["handoff"]
        thread_ref = {
            "cwd": loaded.get("project_path") or loaded.get("cwd"),
            "git_sha": None,
            "git_origin_url": None,
            "git_branch": None,
        }
        overlay_match = _overlay_project_match(thread_ref, overlay_handoff)
        if overlay_match["status"] == "mismatch":
            raise SourceError(
                "project_mismatch",
                f"overlay 项目身份与 {label} 会话不一致，拒绝合并错误项目。",
                {"overlay_match": overlay_match},
            )
        if overlay_match["status"] == "unknown" and not allow_unknown_project:
            raise SourceError(
                "project_unknown",
                f"overlay 与 {label} 会话没有可比较的项目身份；"
                "如确认匹配，请显式加 --allow-unknown-project。",
                {"overlay_match": overlay_match},
            )
        overlay = {
            "source": (
                "legacy_bundle"
                if loaded_overlay["kind"] == "bundle"
                else "handoff.json"
            ),
            "handoff_id": overlay_handoff["handoff_id"],
            "project_key": overlay_match["project_key"],
            "project_match": overlay_match["status"],
            "allow_unknown_project": bool(allow_unknown_project),
            "merged": [],
        }

    turns: list[dict] = []
    tool_results: dict[str, bytes] = {}
    stats: dict | None = None
    detail: dict | None = None
    turn_limitations: list[str] = []
    session_details: list[dict] = []
    total_records = 0

    def merge_stats(target: dict, extra: dict) -> None:
        for key, value in extra.items():
            if isinstance(value, dict):
                bucket = target.get(key)
                if not isinstance(bucket, dict):
                    bucket = {}
                    target[key] = bucket
                for sub_key, sub_value in value.items():
                    if isinstance(sub_value, (int, float)) and not isinstance(sub_value, bool):
                        bucket[sub_key] = bucket.get(sub_key, 0) + sub_value
                    else:
                        bucket.setdefault(sub_key, sub_value)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                current = target.get(key, 0)
                target[key] = (current if isinstance(current, (int, float)) else 0) + value
            elif isinstance(value, list):
                bucket = target.get(key)
                if not isinstance(bucket, list):
                    bucket = []
                    target[key] = bucket
                for item in value:
                    if item not in bucket:
                        bucket.append(item)
            else:
                target.setdefault(key, value)

    build_turns = (
        ag.build_antigravity_turns if source == "antigravity" else cu.build_cursor_turns
    )
    for sid, parsed, _before in loaded_many:
        try:
            part_turns, part_tool, part_stats, part_detail, part_limitations = build_turns(parsed)
        except (ag.AntigravitySourceError if source == "antigravity" else cu.CursorSourceError) as exc:
            raise SourceError(exc.code, str(exc), exc.details) from exc
        if not part_turns:
            raise SourceError(
                "source_unavailable",
                f"{label} 会话没有可迁移的消息或工具调用。",
                {"session_id": sid},
            )
        for turn in part_turns:
            turn["ordinal"] = len(turns) + 1
            turns.append(turn)
        for relative, blob in part_tool.items():
            target = relative
            if target in tool_results and tool_results[target] != blob:
                suffix = Path(relative).suffix
                stem = Path(relative).stem
                parent = Path(relative).parent.as_posix()
                tag = pc.sha256_bytes(sid.encode("utf-8"))[:8]
                target = f"{parent}/{stem}-{tag}{suffix}"
                index = 2
                while target in tool_results and tool_results[target] != blob:
                    target = f"{parent}/{stem}-{tag}-{index}{suffix}"
                    index += 1
            tool_results[target] = blob
        if stats is None:
            stats = dict(part_stats)
            detail = part_detail
        else:
            merge_stats(stats, part_stats)
        turn_limitations.extend(part_limitations)
        total_records += int(parsed.get("record_count") or 0)
        session_details.append(
            {
                "session_id": parsed.get("session_id"),
                "file": parsed.get("relative_path") or "",
                "records": parsed.get("record_count"),
                "project_path": parsed.get("project_path"),
                "source_layer": parsed.get("source_layer"),
                "tool_calls": part_stats.get("tool_calls", 0),
                "tool_calls_with_result": part_stats.get("tool_calls_with_result", 0),
            }
        )
    if stats is None:
        stats = {}
    if detail is None:
        detail = session_details[0] if session_details else {}
    if len(loaded_many) > 1:
        detail["merged_sessions"] = session_details
        detail["record_total"] = total_records
        turn_limitations.append(
            f"已合并 {len(loaded_many)} 个同一项目的 {label} 会话；"
            "agent.json 使用主会话元数据，每条 turn 的 session_id 保留各自来源"
        )
    for turn in turns:
        pc.validate_document(turn, "turn")

    temp = out.parent / f"{out.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
    if temp.exists():
        shutil.rmtree(temp)
    temp.mkdir(parents=True)
    try:
        pc.ensure_layout(temp)
        pc.write_jsonl_atomic(temp / pc.TURNS_PATH, turns)
        for relative, data_bytes in sorted(tool_results.items()):
            pc.write_atomic(pc.passport_path(temp, relative), data_bytes)

        primary_files = loaded.get("files") or []
        primary_sha = next(
            (
                item.get("sha256")
                for item in primary_files
                if str(item.get("key", "")).endswith("transcript.jsonl")
            ),
            None,
        )
        session_probe = {
            "id": loaded.get("session_id"),
            "file": loaded.get("relative_path") or "",
            "sha256": primary_sha,
            "records": loaded.get("record_count"),
            "backfilled_fields": loaded.get("backfilled_fields", 0),
            "truncated_unresolved": loaded.get("truncated_unresolved", 0),
            "source_layer": loaded.get("source_layer"),
        }
        if source == "antigravity":
            verified = [
                "conversation_id",
                "title",
                "preview",
                "step_count",
                "workspace_uris",
                "transcript.type",
                "transcript.source",
                "transcript.step_index",
                "transcript.created_at",
                "transcript.tool_calls",
            ]
            mapped_types = ["USER_INPUT", "PLANNER_RESPONSE", "GENERIC"]
            ignored_types = ["SYSTEM_MESSAGE", "ERROR_MESSAGE"]
        else:
            verified = [
                "cursorDiskKV.composerData",
                "cursorDiskKV.bubbleId",
                "fullConversationHeadersOnly",
                "bubble.type",
                "bubble.text",
                "bubble.createdAt",
                "toolFormerData.name",
                "toolFormerData.params",
                "toolFormerData.result",
                "toolFormerData.userDecision",
            ]
            mapped_types = ["bubble.type==1", "bubble.type==2", "toolFormerData"]
            ignored_types = ["agentKv", "checkpointId"]
        probe_doc = {
            "source": source,
            "available": True,
            "version": loaded.get("version") or "unknown",
            "session": session_probe,
            "verified_fields": verified,
            "mapped_record_types": mapped_types,
            "ignored_record_types": ignored_types,
            "unknown_record_types": stats.get("unknown_record_types", {}),
            "limitations": list(dict.fromkeys(turn_limitations + (detail.get("limitations") or []))),
            "system_prompt": "missing",
            "subagents": "not_loaded",
        }
        if source == "cursor":
            probe_doc["source_layer"] = stats.get("source_layer") or loaded.get("source_layer")
            probe_doc["query_log"] = list(cursor_query_log)
        if len(loaded_many) > 1:
            probe_doc["sessions"] = session_details
            probe_doc["merged_session_count"] = len(loaded_many)
        index = {
            "schema_version": "agentpassport.history_index.v0",
            "generated_at": pc.now_iso(),
            "source_probe": probe_doc,
            "session": {
                "id": loaded.get("session_id"),
                "file": loaded.get("relative_path") or "",
                "version": loaded.get("version") or "unknown",
                "sha256": primary_sha,
            },
            "subagents": {
                "status": "not_loaded",
                "reason": f"{source}_hidden_subagents_filtered_or_not_mapped",
                "file": None,
            },
            "orphan_tool_results": int(stats.get("orphan_tool_results") or 0),
            "limitations": probe_doc["limitations"],
        }
        if len(loaded_many) > 1:
            index["sessions"] = session_details
        pc.write_json_atomic(temp / "memory" / "history_index.json", index)

        if source == "antigravity":
            agent = ag.build_antigravity_agent(loaded, stats)
        else:
            agent = cu.build_cursor_agent(loaded, stats)
        pc.write_json_atomic(temp / "agent.json", agent)

        git_capture = None
        if capture_git:
            git_capture = capture_current_repo_git(
                temp,
                Path(repo) if repo else None,
                session_git_sha=None,
                project_key=(overlay or {}).get("project_key"),
            )
        runtime = write_runtime(
            temp,
            source_kind=source,
            environ=environ,
            git_capture=git_capture,
            repo=repo,
        )
        memory_policy = write_memory_policy(
            temp,
            source_kind=source,
            overlay_loaded=overlay_loaded,
            compile_guard=compile_guard,
        )
        project_files = []
        if overlay_loaded is not None:
            pc.write_atomic(
                temp / pc.PROJECT_DIR / "handoff.json",
                overlay_loaded["handoff_bytes"],
            )
            pc.write_text_atomic(
                temp / pc.PROJECT_DIR / "handoff.md",
                pc.render_handoff_md(overlay_handoff),
            )
            pc.write_text_atomic(
                temp / pc.PROJECT_DIR / "evidence.md",
                pc.render_evidence_md(overlay_handoff),
            )
            project_files = [
                "project/handoff.json",
                "project/handoff.md",
                "project/evidence.md",
            ]
            if memory_policy.get("overlay"):
                overlay["merged"] = memory_policy["overlay"]["merged"]
                overlay["guard"] = memory_policy["overlay"]["guard"]
            overlay["project_source"] = "overlay"

        relatives = ["agent.json", pc.TURNS_PATH, "memory/history_index.json"]
        relatives += sorted(tool_results)
        relatives += runtime["files"]
        relatives += memory_policy["files"]
        relatives += project_files
        git_runtime = runtime["git"]
        runtime_git_flat = {"full": "full", "partial": "partial"}.get(
            git_runtime.get("status"), "missing"
        )
        overlay_policy = (memory_policy.get("overlay") or {}).get("policy_status")
        memory_layer_status = "overlay" if overlay_loaded is not None else "missing"
        policy_layer_status = overlay_policy if overlay_loaded is not None else "missing"
        guard_compiled = (
            ((memory_policy.get("overlay") or {}).get("guard") or {}).get("compiled")
            if overlay_loaded is not None
            else None
        )
        manifest_kwargs = dict(
            runtime_env=runtime["env"]["status"],
            runtime_git=runtime_git_flat,
            runtime_git_source=git_runtime.get("source") or "none",
            runtime_git_origin=git_runtime.get("origin"),
            runtime_git_historical_match=git_runtime.get("historical_match"),
            runtime_git_capture=capture_git,
            memory_layer_status=memory_layer_status,
            memory_layer_source=("overlay_handoff" if overlay_loaded is not None else "none"),
            policy_layer_status=policy_layer_status,
            policy_layer_source=("overlay_handoff" if overlay_loaded is not None else "none"),
            guard_compiled=guard_compiled,
            overlay=overlay,
        )
        if source == "antigravity":
            manifest = ag.build_antigravity_manifest(
                loaded, stats, _checksums(temp, relatives), pc.now_iso(), **manifest_kwargs
            )
        else:
            manifest = cu.build_cursor_manifest(
                loaded, stats, _checksums(temp, relatives), pc.now_iso(), **manifest_kwargs
            )
        pc.write_json_atomic(temp / "manifest.json", manifest)
        _emit_progress(progress, "verifying")
        summary = pc.validate_passport(temp)
        after_scopes: list[tuple[str, dict, dict]] = []
        for sid, _parsed, before_one in loaded_many:
            try:
                if source == "antigravity":
                    after_one = ag._source_hash_scope(source_home_value, session_id=sid)
                else:
                    after_one = cu._source_hash_scope(
                        source_home_value, sid, cli_home=cli_home
                    )
            except OSError as exc:
                raise SourceError(
                    "source_mutated",
                    f"{label} 源文件在 detach 期间不可读: {exc}",
                    {"session_id": sid},
                ) from exc
            after_scopes.append((sid, before_one, after_one))
        after_hashes = after_scopes[0][2]
        mutated = [row for row in after_scopes if row[1] != row[2]]
        if mutated:
            raise SourceError(
                "source_mutated",
                f"{label} 源文件在 detach 期间发生变化；不发布半成品。",
                {"session_id": mutated[0][0]},
            )
        if out.exists():
            try:
                out.rmdir()
            except OSError as exc:
                raise pc.PassportError(
                    f"输出目录已存在且无法安全替换: {out}"
                ) from exc
        os.replace(temp, out)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    if probe_doc["limitations"]:
        warnings.append("source_probe_limitations")
    if overlay is not None and overlay["project_match"] == "unknown":
        warnings.append("overlay_project_unknown")
    warnings = list(dict.fromkeys(warnings))
    created_at = manifest["created_at"]
    report = {
        "ok": True,
        "command": "detach",
        "detach_id": f"detach-{source}-"
        + pc.sha256_bytes((str(loaded.get("session_id")) + created_at).encode("utf-8"))[:12],
        "status": "detached",
        "source": source,
        "input_kind": f"{source}_local_store",
        "source_detail": {
            "kind": source,
            "session_id": loaded.get("session_id"),
            "session_ids": selected_ids,
            "source_layer": stats.get("source_layer") or loaded.get("source_layer"),
        },
        "source_hashes": {
            "before": before_hashes,
            "after": after_hashes,
            "unchanged": before_hashes == after_hashes,
            **(
                {
                    "sessions": [
                        {
                            "session_id": row[0],
                            "before": row[1],
                            "after": row[2],
                            "unchanged": row[1] == row[2],
                        }
                        for row in after_scopes
                    ]
                }
                if len(loaded_many) > 1
                else {}
            ),
        },
        "stats": {
            "records": total_records or loaded.get("record_count", 0),
            "turns": summary["turn_count"],
            "messages": stats.get("mapped_message_turns", summary["message_count"]),
            "tool_calls": stats.get("tool_calls", 0),
            "tool_calls_with_result": stats.get("tool_calls_with_result", 0),
            "orphan_tool_results": stats.get("orphan_tool_results", 0),
            "unknown_records": stats.get("unknown_records", 0),
            "tool_call_ids_synthesized": stats.get("tool_call_ids_synthesized", 0),
            "redactions": stats.get("redactions") or {},
        },
        "limitations": probe_doc["limitations"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": True,
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "tool_item_count": stats.get("tool_calls", 0),
        "skipped_item_count": (
            int(stats.get("unknown_records") or 0)
            + int(stats.get("orphan_tool_results") or 0)
        ),
        "sessions_included": len(loaded_many),
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "instructions": None,
        "full_agent_transfer": is_full_agent_transfer(manifest["fidelity"]),
        "statement": _statement(source, manifest["fidelity"]),
        "overlay": overlay,
        "overlay_match": overlay_match,
        "source_probe": probe_doc,
        "source_stats": detail,
        "deferred": [
            f"{source} 原生会话水合未实现；本步只交付 {source}_workspace 工作区",
        ],
    }
    return report


def detach_antigravity(
    session_id: str,
    out: Path,
    *,
    antigravity_home: Path | str | None = None,
    session_ids: list[str] | None = None,
    repo: str | None = None,
    handoff: Path | str | None = None,
    allow_unknown_project: bool = False,
    compile_guard: bool = True,
    capture_git: bool = False,
    environ=None,
    progress=None,
) -> dict:
    """Detach one or more Antigravity sessions (same project) into a Passport."""
    home = ag.resolve_antigravity_home(antigravity_home)
    return _detach_native_sessions(
        "antigravity",
        session_id,
        out,
        home=home,
        home_explicit=antigravity_home is not None,
        session_ids=session_ids,
        repo=repo,
        handoff=handoff,
        allow_unknown_project=allow_unknown_project,
        compile_guard=compile_guard,
        capture_git=capture_git,
        environ=environ,
        progress=progress,
    )


def detach_cursor(
    session_id: str,
    out: Path,
    *,
    cursor_home: Path | str | None = None,
    cursor_cli_home: Path | str | None = None,
    session_ids: list[str] | None = None,
    repo: str | None = None,
    handoff: Path | str | None = None,
    allow_unknown_project: bool = False,
    compile_guard: bool = True,
    capture_git: bool = False,
    environ=None,
    progress=None,
) -> dict:
    """Detach one or more Cursor sessions (same project) into a Passport."""
    user_dir = cu.resolve_cursor_user_dir(cursor_home)
    cli_path = cu.resolve_cursor_cli_home(cursor_cli_home)
    return _detach_native_sessions(
        "cursor",
        session_id,
        out,
        home=user_dir,
        home_explicit=True,
        cli_home=cli_path,
        session_ids=session_ids,
        repo=repo,
        handoff=handoff,
        allow_unknown_project=allow_unknown_project,
        compile_guard=compile_guard,
        capture_git=capture_git,
        environ=environ,
        progress=progress,
    )


def trae_project_attribution(candidates, repo: str | Path | None) -> dict:
    """Compare recorded TRAE hook cwd/workspace_roots with the selected repo."""
    normalized = []
    for value in candidates or []:
        if isinstance(value, str) and value.strip():
            norm = us.normalize_path_text(value)
            if norm and norm not in normalized:
                normalized.append(norm)
    repo_norm = None
    if repo:
        try:
            repo_norm = us.normalize_path_text(str(Path(repo).expanduser().resolve()))
        except OSError:
            repo_norm = us.normalize_path_text(str(repo))
    result = {
        "status": "unverified",
        "reason": "session_has_no_cwd",
        "candidates": normalized,
        "repo": repo_norm,
        "evidence": [],
    }
    if not normalized:
        return result
    if not repo_norm:
        result.update({"status": "recorded", "reason": "repo_not_selected"})
        return result
    repo_key = os.path.normcase(repo_norm.rstrip("\\/"))
    for candidate in normalized:
        key = os.path.normcase(candidate.rstrip("\\/"))
        if key == repo_key:
            result.update(
                {
                    "status": "verified",
                    "reason": "candidates_match_repo",
                    "evidence": ["cwd_or_workspace_root_matches_repo"],
                }
            )
            return result
    result.update({"status": "mismatch", "reason": "candidates_do_not_match_repo"})
    return result


def _detach_trae_hooks(
    session_ids: list[str],
    out: Path,
    *,
    repo: str | None,
    trae_hooks_db: Path | str | None,
    handoff: Path | str | None,
    allow_unknown_project: bool,
    compile_guard: bool,
    environ=None,
    progress=None,
) -> dict:
    """Build a Passport from TRAE official Hook capture events + current repo scene."""
    import source_adapters as sa
    import trae_hooks as th

    _emit_progress(progress, "probing")
    out = _prepare_output(out)
    if not repo:
        raise SourceError(
            "repo_missing",
            "TRAE 已采集会话需要 --repo <真实项目目录>，用于核验项目归属并捕获项目现场。",
            {"session_ids": session_ids, "hint": "不会跳过项目现场；请选择包含项目源码的项目目录。"},
        )
    repo_path = Path(repo).expanduser()
    if not repo_path.is_dir():
        raise SourceError(
            "repo_missing",
            f"--repo 不是有效目录：{repo_path}",
            {"session_ids": session_ids},
        )
    if trae_hooks_db:
        db_path = Path(str(trae_hooks_db)).expanduser()
    else:
        env_db = str(os.environ.get("AGENTTRANSFER_TRAE_HOOK_DB") or "").strip()
        db_path = Path(env_db).expanduser() if env_db else th.default_db_path()
    fallback_hint = "如只需项目现场，请显式选择“仅项目现场”（--disk-only）并提供 --repo；不会自动降级。"
    if not db_path.is_file():
        raise SourceError(
            "source_unavailable",
            "TRAE Hooks 采集库不存在；不会静默降级为仅项目现场。",
            {
                "session_ids": session_ids,
                "hooks_db": str(db_path),
                "hint": fallback_hint,
            },
        )
    adapter = sa.TraeAdapter(db_path=db_path)
    detect = adapter.detect()
    if detect.get("status") in ("not_found", "error"):
        raise SourceError(
            "source_unavailable",
            "TRAE Hooks 采集库不可读或尚未就绪；不会静默降级为仅项目现场。",
            {
                "session_ids": session_ids,
                "hooks_db": str(db_path),
                "source_probe": detect,
                "hint": fallback_hint,
            },
        )
    listed, list_limitations = adapter.list_sessions(max_sessions=10000)
    by_id = {item.get("source_session_id"): item for item in listed}
    missing = [sid for sid in session_ids if sid not in by_id]
    if missing:
        raise SourceError(
            "bad_session",
            "所选 TRAE 会话不在 Hooks 采集库中；不会自动改用磁盘模式。",
            {"missing_session_ids": missing, "hooks_db": str(db_path)},
        )
    try:
        before_hash = pc.sha256_file(db_path)
    except OSError as exc:
        raise SourceError(
            "source_unavailable",
            "TRAE Hooks 采集库不可读。",
            {"hooks_db": str(db_path), "detail": str(exc)},
        ) from exc

    bundles: list[tuple[str, dict, dict]] = []
    for sid in session_ids:
        bundle = adapter.read_messages(sid)
        if not bundle.get("messages"):
            raise SourceError(
                "source_unavailable",
                "所选 TRAE 会话没有可迁移的消息；未编造对话内容。",
                {
                    "session_id": sid,
                    "hooks_db": str(db_path),
                    "limitations": bundle.get("limitations") or [],
                },
            )
        bundles.append((sid, by_id[sid], bundle))

    all_limitations: list[str] = []
    for item in list_limitations + (detect.get("limitations") or []):
        if item and item not in all_limitations:
            all_limitations.append(item)
    attribution_pairs: list[tuple[str, dict]] = []
    for sid, desc, bundle in bundles:
        session = bundle.get("session") or {}
        candidates = session.get("project_candidates") or desc.get("project_candidates") or []
        if not candidates and session.get("cwd"):
            candidates = [session["cwd"]]
        attribution = trae_project_attribution(candidates, repo_path)
        if attribution["status"] == "mismatch":
            raise SourceError(
                "repo_mismatch",
                "所选项目与 TRAE 会话记录的工作目录 / workspace_roots 不一致，拒绝迁移错误项目。",
                {"session_id": sid, "project_attribution": attribution},
            )
        attribution_pairs.append((sid, attribution))
        for item in bundle.get("limitations") or []:
            if item and item not in all_limitations:
                all_limitations.append(item)

    overlay_loaded = None
    overlay_match = None
    overlay = None
    if handoff:
        loaded_overlay = pc.load_legacy_handoff(Path(handoff))
        overlay_loaded = loaded_overlay
        overlay_handoff = loaded_overlay["handoff"]
        thread_ref = {
            "cwd": repo_path.resolve(),
            "git_sha": None,
            "git_origin_url": None,
            "git_branch": None,
        }
        overlay_match = _overlay_project_match(thread_ref, overlay_handoff)
        if overlay_match["status"] == "mismatch":
            raise SourceError(
                "project_mismatch",
                "overlay 项目身份与 TRAE 已采集会话不一致，拒绝合并错误项目。",
                {"overlay_match": overlay_match},
            )
        if overlay_match["status"] == "unknown" and not allow_unknown_project:
            raise SourceError(
                "project_unknown",
                "overlay 与 TRAE 已采集会话没有可比较的项目身份；"
                "如确认匹配，请显式加 --allow-unknown-project。",
                {"overlay_match": overlay_match},
            )
        overlay = {
            "source": (
                "legacy_bundle"
                if loaded_overlay["kind"] == "bundle"
                else "handoff.json"
            ),
            "handoff_id": overlay_handoff["handoff_id"],
            "project_key": overlay_match["project_key"],
            "project_match": overlay_match["status"],
            "allow_unknown_project": bool(allow_unknown_project),
            "merged": [],
        }

    _emit_progress(progress, "parsing")
    turns: list[dict] = []
    skipped_untimed = 0
    turn_event_refs: dict[str, list[str]] = {}
    session_details: list[dict] = []
    role_counts = {"user": 0, "assistant": 0}
    user_messages = 0
    assistant_messages = 0
    incomplete_turns = 0
    orphan_stop_events = 0
    duplicate_pairs = 0
    integrity_failures = 0
    events_total = 0
    for sid, desc, bundle in bundles:
        session = bundle.get("session") or {}
        metadata = session.get("metadata") or desc.get("metadata") or {}
        attribution = next(attr for pair_sid, attr in attribution_pairs if pair_sid == sid)
        if metadata.get("missing_stop_turns"):
            incomplete_turns += int(metadata.get("missing_stop_turns") or 0)
        if metadata.get("orphan_stop_events"):
            orphan_stop_events += int(metadata.get("orphan_stop_events") or 0)
        if metadata.get("duplicate_pairs"):
            duplicate_pairs += int(metadata.get("duplicate_pairs") or 0)
        if metadata.get("integrity_failures"):
            integrity_failures += int(metadata.get("integrity_failures") or 0)
        session_turn_ids: list[str] = []
        for message in bundle.get("messages") or []:
            role = message.get("role")
            timestamp = message.get("timestamp")
            if role not in ("user", "assistant"):
                continue
            if not timestamp:
                skipped_untimed += 1
                continue
            ref = message.get("source_ref") or {}
            event_id = ref.get("event_id")
            limits = list(message.get("limitations") or [])
            fidelity = "partial" if limits else "full"
            ordinal = len(turns) + 1
            turn_id = f"T-{ordinal:04d}"
            native_ref = None
            if event_id is not None:
                native_ref = {
                    "kind": "hook_event",
                    "value": f"{sid}:event:{event_id}",
                }
                turn_event_refs.setdefault(str(event_id), []).append(turn_id)
            turn = {
                "turn_id": turn_id,
                "ordinal": ordinal,
                "source_id": "trae",
                "session_id": sid,
                "role": role,
                "created_at": timestamp,
                "content": message.get("content") or "",
                "tool_calls": [],
                "native_ref": native_ref,
                "capture_method": "trae_hook",
                "fidelity": fidelity,
            }
            turns.append(turn)
            session_turn_ids.append(turn_id)
            role_counts[role] = role_counts.get(role, 0) + 1
            if role == "user":
                user_messages += 1
            else:
                assistant_messages += 1
        event_refs = []
        for event in bundle.get("events") or []:
            events_total += 1
            raw_id = str(event.get("source_event_id") or "")
            event_refs.append(
                {
                    "event_id": raw_id,
                    "event_type": event.get("event_type"),
                    "received_at": event.get("received_at"),
                    "content_sha256": event.get("content_sha256"),
                    "payload_bytes": event.get("payload_bytes"),
                    "processing_status": event.get("processing_status"),
                    "limitations": list(event.get("limitations") or []),
                    "turn_ids": turn_event_refs.get(raw_id, []),
                }
            )
        session_details.append(
            {
                "id": sid,
                "title": desc.get("title") or session.get("title") or "",
                "cwd": session.get("cwd") or desc.get("cwd"),
                "project_candidates": session.get("project_candidates")
                or desc.get("project_candidates")
                or [],
                "project_attribution": attribution["status"],
                "project_attribution_detail": attribution,
                "capture_method": "trae_hook",
                "capture_status": session.get("capture_status")
                or desc.get("capture_status")
                or "captured",
                "record_count": session.get("record_count") or desc.get("record_count"),
                "event_count": len(bundle.get("events") or []),
                "user_messages": sum(
                    1
                    for msg in bundle.get("messages") or []
                    if msg.get("role") == "user" and msg.get("timestamp")
                ),
                "assistant_replies": sum(
                    1
                    for msg in bundle.get("messages") or []
                    if msg.get("role") == "assistant" and msg.get("timestamp")
                ),
                "incomplete_turns": int(metadata.get("missing_stop_turns") or 0),
                "orphan_stop_events": int(metadata.get("orphan_stop_events") or 0),
                "duplicate_pairs": int(metadata.get("duplicate_pairs") or 0),
                "turn_ids": session_turn_ids,
                "events": event_refs,
            }
        )
    if not turns:
        raise SourceError(
            "source_unavailable",
            "所选 TRAE 会话没有带有效时间戳的消息；不编造时间或对话。",
            {"session_ids": session_ids, "skipped_untimed": skipped_untimed},
        )
    if skipped_untimed:
        note = f"有 {skipped_untimed} 条 Hook 消息缺少有效时间戳，未写入 turns（不伪造时间）"
        if note not in all_limitations:
            all_limitations.append(note)
    for turn in turns:
        pc.validate_document(turn, "turn")

    try:
        after_hash = pc.sha256_file(db_path)
    except OSError:
        after_hash = None
    db_unchanged = bool(before_hash and after_hash and before_hash == after_hash)
    if not db_unchanged:
        note = "读取期间 TRAE Hooks 采集库发生变化；Passport 使用本次读取到的一致内容，不修改采集库"
        if note not in all_limitations:
            all_limitations.append(note)

    collector_policy = th.load_collector_policy(db_path) or {}
    policy_view = {
        "exists": th.policy_path(db_path).exists(),
        "paused": collector_policy.get("paused") is True,
        "save_user_prompt": collector_policy.get("save_user_prompt") is not False,
        "save_assistant_reply": collector_policy.get("save_assistant_reply") is not False,
    }
    overall_attribution = (
        "verified"
        if all(attr["status"] == "verified" for _sid, attr in attribution_pairs)
        else "unverified"
    )
    first_title = bundles[0][2].get("session", {}).get("title") or bundles[0][1].get("title") or ""

    _emit_progress(progress, "snapshotting")
    temp = out.parent / f"{out.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
    if temp.exists():
        shutil.rmtree(temp)
    temp.mkdir(parents=True)
    try:
        pc.ensure_layout(temp)
        pc.write_jsonl_atomic(temp / pc.TURNS_PATH, turns)
        digest_key = "|".join(session_ids)
        agent = build_trae_hook_agent(digest_key, db_path, first_title)
        pc.write_json_atomic(temp / "agent.json", agent)

        git_capture = capture_current_repo_git(
            temp,
            repo_path,
            session_git_sha=None,
            project_key=(overlay or {}).get("project_key"),
        )
        runtime = write_runtime(
            temp,
            source_kind="trae",
            environ=environ,
            git_capture=git_capture,
            repo=str(repo_path),
        )
        memory_policy = write_memory_policy(
            temp,
            source_kind="trae",
            overlay_loaded=overlay_loaded,
            compile_guard=compile_guard,
            disk_only=False,
        )

        generated_at = pc.now_iso()
        probe_doc = {
            "source": "trae",
            "available": True,
            "capture_method": "trae_hook",
            "hooks_db": str(db_path.resolve()),
            "hooks_db_status": detect.get("status"),
            "hooks_db_sha256": {
                "before": before_hash,
                "after": after_hash,
                "unchanged": db_unchanged,
            },
            "collector_policy": policy_view,
            "verified_fields": [
                "SessionStart.session_id/cwd/workspace_roots",
                "UserPromptSubmit.prompt",
                "Stop.last_assistant_message",
                "hook_events.received_at",
                "hook_events.content_sha256",
            ],
            "captured_message_types": ["UserPromptSubmit", "Stop.last_assistant_message"],
            "uncollected": [
                "tool_calls",
                "tool_results",
                "approvals",
                "system_prompt",
                "model",
                "attachments",
                "intermediate_assistant_steps",
            ],
            "sessions": session_details,
            "stats": {
                "sessions_included": len(bundles),
                "events": events_total,
                "user_messages": user_messages,
                "assistant_replies": assistant_messages,
                "incomplete_turns": incomplete_turns,
                "orphan_stop_events": orphan_stop_events,
                "duplicate_pairs": duplicate_pairs,
                "integrity_failures": integrity_failures,
                "skipped_untimed_messages": skipped_untimed,
            },
            "project_snapshot": {
                "source": "current_repo_snapshot",
                "repo": str(repo_path.resolve()),
                "captured_at": generated_at,
                "note": "Git/项目现场为剥离时的当前磁盘状态，不代表历史对话发生时的项目状态。",
            },
            "limitations": list(all_limitations),
        }
        history_index = {
            "schema_version": "agentpassport.history_index.v0",
            "generated_at": generated_at,
            "mode": "trae_hook",
            "conversation": "partial",
            "capture_method": "trae_hook",
            "project_attribution": overall_attribution,
            "source_probe": probe_doc,
            "session": {
                "id": session_ids[0],
                "sessions": [
                    {
                        "id": item["id"],
                        "title": item["title"],
                        "cwd": item["cwd"],
                        "project_attribution": item["project_attribution"],
                        "capture_method": "trae_hook",
                        "capture_status": item["capture_status"],
                        "record_count": item["record_count"],
                    }
                    for item in session_details
                ],
            },
            "stats": probe_doc["stats"],
            "limitations": list(all_limitations),
        }
        pc.write_json_atomic(temp / "memory" / "history_index.json", history_index)

        note_lines = [
            "# TRAE Hooks 已采集会话交接",
            "",
            "- 来源：TRAE 官方 Hooks（SessionStart / UserPromptSubmit / Stop）只读采集库。",
            f"- 采集库：`{db_path.resolve()}`",
            f"- 选中会话：{', '.join(f'`{sid}`' for sid in session_ids)}",
            f"- 项目仓库：`{repo_path.resolve()}`",
            f"- 项目归属核验：`{overall_attribution}`（逐会话见 `memory/history_index.json`）。",
            "- 每条消息保留：原始内容、Hooks 事件时间 `received_at`、来源标识 `source_id=trae`、`capture_method=trae_hook`、事件引用 `hook_event` 与事件 `content_sha256`。",
            "- 未采集：工具调用及结果、逐次审批、系统提示词、模型信息、附件/图片、助手中间步骤；不编造缺失回复或历史决策。",
            "- 时间戳：使用 Hooks 事件写入采集库时的 `received_at`，不是根据内容推测的时间。",
            "- Git / 项目现场：**剥离时的当前仓库快照**（`current_repo_snapshot`），不代表历史对话发生时的项目状态。",
            "- 隐私与授权：沿用现有 Hooks 采集授权与 collector policy；本步骤不绕过暂停或关闭项，不复制完整原始事件载荷。",
        ]
        pc.write_text_atomic(temp / pc.PROJECT_DIR / "trae-hook.md", "\n".join(note_lines) + "\n")
        project_files = ["project/trae-hook.md"]
        if overlay_loaded is not None:
            pc.write_atomic(
                temp / pc.PROJECT_DIR / "handoff.json", overlay_loaded["handoff_bytes"]
            )
            pc.write_text_atomic(
                temp / pc.PROJECT_DIR / "handoff.md",
                pc.render_handoff_md(overlay_loaded["handoff"]),
            )
            project_files += ["project/handoff.json", "project/handoff.md"]

        relatives = [
            "agent.json",
            pc.TURNS_PATH,
            "memory/history_index.json",
        ]
        relatives += runtime["files"]
        relatives += memory_policy["files"]
        relatives += project_files
        memory_statuses = memory_policy["memory"]
        has_memory = any(
            memory_statuses[key]["status"] == "available"
            for key in ("task", "decisions", "evidence")
        )
        memory_status = "partial" if has_memory else "missing"
        git_status = runtime["git"]["status"]

        _emit_progress(progress, "verifying")
        manifest = build_trae_hook_manifest(
            digest_key,
            db_path,
            generated_at,
            _checksums(temp, relatives),
            runtime_env=runtime["env"]["status"],
            runtime_git_status={
                "available": "full",
                "full": "full",
                "partial": "partial",
            }.get(git_status, "unavailable"),
            runtime_git_source=runtime["git"].get("source") or "none",
            runtime_git_origin=runtime["git"].get("origin"),
            runtime_git_historical_match=runtime["git"].get("historical_match"),
            memory_status=memory_status,
            policy_status=memory_policy["policy"]["status"],
            guard_compiled=memory_policy["policy"]["guard_status"] == "compiled",
        )
        pc.write_json_atomic(temp / "manifest.json", manifest)
        summary = pc.validate_passport(temp)
        if out.exists():
            try:
                out.rmdir()
            except OSError as exc:
                raise pc.PassportError(
                    f"输出目录已存在且无法安全替换: {out}"
                ) from exc
        os.replace(temp, out)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(dict.fromkeys(warnings + _runtime_warnings(runtime) + _memory_policy_warnings(memory_policy)))
    warnings.append("trae_hook_capture_partial")
    if incomplete_turns:
        warnings.append("trae_hook_incomplete_turns")
    if duplicate_pairs:
        warnings.append("trae_hook_duplicate_turns")
    if overall_attribution != "verified":
        warnings.append("trae_project_attribution_unverified")
    if not db_unchanged:
        warnings.append("trae_hook_db_changed_during_read")
    warnings.append("trae_current_repo_snapshot")
    if collector_policy.get("paused") is True or (
        collector_policy.get("save_user_prompt") is False
        or collector_policy.get("save_assistant_reply") is False
    ):
        warnings.append("trae_collector_policy_restricted")
    if all_limitations:
        warnings.append("source_probe_limitations")
    warnings = list(dict.fromkeys(warnings))

    return {
        "ok": True,
        "command": "detach",
        "source": "trae",
        "input_kind": "trae_hook",
        "disk_only": False,
        "capture_method": "trae_hook",
        "turn_source": "trae_hook",
        "attribution": overall_attribution,
        "project_attribution": overall_attribution,
        "session_id": session_ids[0],
        "session_ids": session_ids,
        "hooks_db": str(db_path.resolve()),
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": True,
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "sessions_included": len(bundles),
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "role_counts": role_counts,
        "trae_hook_stats": probe_doc["stats"],
        "source_hashes": {
            "before": before_hash,
            "after": after_hash,
            "unchanged": db_unchanged,
        },
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "full_agent_transfer": False,
        "statement": (
            "TRAE Hooks 已采集会话：保留用户输入与 AI 最终回复原文、事件时间与事件引用；"
            "工具调用、审批、系统提示词、模型信息未采集；项目现场是剥离时的当前状态，"
            "不是历史对话时状态，也不声称完整 agent 转移。"
        ),
        "overlay": overlay,
        "overlay_match": overlay_match,
        "source_probe": probe_doc,
        "deferred": [
            "tool_trace",
            "approvals",
            "system_prompt",
            "model",
            "attachments",
        ],
    }


def detach_trae(
    session_id: str,
    out: Path,
    repo: str | None = None,
    trae_home: Path | None = None,
    *,
    disk_only: bool = False,
    handoff: Path | str | None = None,
    compile_guard: bool = True,
    environ=None,
    progress=None,
    allow_unknown_project: bool = False,
    trae_hooks_db: Path | str | None = None,
    session_ids: list[str] | None = None,
) -> dict:
    _emit_progress(progress, "probing")
    selected_ids: list[str] = []
    for candidate in list(session_ids or []) + [session_id]:
        value = str(candidate or "").strip()
        if value and value not in selected_ids:
            selected_ids.append(value)
    if not disk_only:
        collected_ids = list(session_ids or [])
        if not collected_ids and trae_hooks_db is not None and session_id:
            collected_ids = [session_id]
        if not collected_ids:
            probe = probe_trae(trae_home)
            raise SourceError(
                "source_unavailable",
                "TRAE 本地消息不可读；不降级到 legacy，不解析猜测内部格式。",
                {
                    "session_id": session_id,
                    "repo": str(repo) if repo else None,
                    "source_probe": probe,
                    "hint": "如需只取磁盘侧，请显式加 --disk-only 并提供 --repo。",
                },
            )
        return _detach_trae_hooks(
            collected_ids,
            out,
            repo=repo,
            trae_hooks_db=trae_hooks_db,
            handoff=handoff,
            allow_unknown_project=allow_unknown_project,
            compile_guard=compile_guard,
            environ=environ,
            progress=progress,
        )
    out = _prepare_output(out)
    probe = probe_trae(trae_home)
    if not repo:
        raise SourceError(
            "disk_only_requires_repo",
            "--source trae --disk-only 需要 --repo <项目目录>。",
            {"source_probe": probe},
        )
    repo_path = Path(repo)
    if not repo_path.is_dir():
        raise SourceError(
            "repo_missing",
            f"--repo 不是有效目录：{repo_path}",
            {"source_probe": probe},
        )
    overlay_loaded = pc.load_legacy_handoff(Path(handoff)) if handoff else None

    _emit_progress(progress, "snapshotting")
    pc.ensure_layout(out)
    pc.write_jsonl_atomic(out / pc.TURNS_PATH, [])
    agent = build_disk_agent(repo_path, probe)
    pc.write_json_atomic(out / "agent.json", agent)
    hist_index = {
        "schema_version": "agentpassport.history_index.v0",
        "generated_at": pc.now_iso(),
        "mode": "disk_only",
        "conversation": "unavailable",
        "source_probe": probe,
    }
    pc.write_json_atomic(out / "memory" / "history_index.json", hist_index)

    git_capture = capture_current_repo_git(
        out,
        repo_path,
        session_git_sha=None,
    )
    runtime = write_runtime(
        out,
        source_kind="trae",
        environ=environ,
        git_capture=git_capture,
        repo=str(repo_path),
    )
    memory_policy = write_memory_policy(
        out,
        source_kind="trae",
        overlay_loaded=overlay_loaded,
        compile_guard=compile_guard,
        disk_only=True,
    )

    project_files = []
    note = (
        "# 磁盘侧接手（未取会话）\n\n"
        "- 来源：TRAE\n"
        f"- 仓库：`{repo_path.resolve()}`\n"
        "- 显式模式：`--disk-only`\n"
        "- 已采集：Git 三层、环境变量名、依赖清单。\n"
        "- 未采集：会话原文、工具调用轨迹、审批记录、系统提示词、模型身份。\n"
        "- 规则、材料、测试结果：以仓库自身为准；本 Passport 不运行测试。\n"
    )
    pc.write_text_atomic(out / pc.PROJECT_DIR / "disk-only.md", note)
    project_files.append("project/disk-only.md")
    if overlay_loaded is not None:
        pc.write_atomic(
            out / pc.PROJECT_DIR / "handoff.json", overlay_loaded["handoff_bytes"]
        )
        pc.write_text_atomic(
            out / pc.PROJECT_DIR / "handoff.md",
            pc.render_handoff_md(overlay_loaded["handoff"]),
        )
        project_files += ["project/handoff.json", "project/handoff.md"]

    relatives = ["agent.json", pc.TURNS_PATH, "memory/history_index.json"]
    relatives += runtime["files"]
    relatives += memory_policy["files"]
    relatives += project_files
    memory_statuses = memory_policy["memory"]
    has_memory = any(
        memory_statuses[key]["status"] == "available"
        for key in ("task", "decisions", "evidence")
    )
    memory_status = "partial" if has_memory else "missing"
    git_status = runtime["git"]["status"]
    _emit_progress(progress, "parsing")
    manifest = build_disk_manifest(
        repo_path,
        pc.now_iso(),
        _checksums(out, relatives),
        runtime_env=runtime["env"]["status"],
        runtime_git_status={
            "available": "full",
            "partial": "partial",
        }.get(git_status, "unavailable"),
        runtime_git_source=runtime["git"].get("source") or "none",
        memory_status=memory_status,
        policy_status=memory_policy["policy"]["status"],
        guard_compiled=memory_policy["policy"]["guard_status"] == "compiled",
        probe=probe,
    )
    pc.write_json_atomic(out / "manifest.json", manifest)

    _emit_progress(progress, "verifying")
    summary = pc.validate_passport(out)
    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    warnings.append("disk_only_no_conversation")
    if probe.get("limitations"):
        warnings.append("source_probe_limitations")
    warnings = list(dict.fromkeys(warnings))
    return {
        "ok": True,
        "command": "detach",
        "source": "trae",
        "input_kind": "disk_only",
        "disk_only": True,
        "conversation_skipped": True,
        "skipped_message_count": 0,
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": True,
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "sessions_included": 0,
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "full_agent_transfer": False,
        "statement": "显式选择只取磁盘侧：未读取 TRAE 会话，不声称完整 agent 转移。",
        "source_probe": probe,
        "deferred": [
            "conversation",
            "tool_trace",
            "approvals",
            "system_prompt",
            "model",
        ],
    }


def detach_paste(
    text: str,
    out: Path,
    *,
    captured_at: str | None = None,
    environ=None,
    progress=None,
) -> dict:
    """Build a Passport from user-pasted transcript; attribution stays unverified."""
    _emit_progress(progress, "probing")
    try:
        parsed = pp.parse_pasted_text(text)
    except pp.PasteError as exc:
        raise SourceError(exc.code, exc.message, {"detail": exc.detail}) from exc
    out = _prepare_output(out)
    captured = captured_at or pc.now_iso()
    turns = []
    for ordinal, segment in enumerate(parsed["segments"], 1):
        turns.append(
            {
                "turn_id": f"T-{ordinal:04d}",
                "ordinal": ordinal,
                "source_id": pp.SOURCE_ID,
                "session_id": parsed["session_id"],
                "role": segment["role"],
                "created_at": captured,
                "content": segment["text"],
                "tool_calls": [],
                "native_ref": {
                    "kind": "clipboard",
                    "value": f"paste-{ordinal:04d}",
                },
                "source": pp.TURN_SOURCE,
                "attribution": pp.ATTRIBUTION,
                "fidelity": "partial",
            }
        )
    for turn in turns:
        pc.validate_document(turn, "turn")

    _emit_progress(progress, "snapshotting")
    pc.ensure_layout(out)
    pc.write_jsonl_atomic(out / pc.TURNS_PATH, turns)
    agent = build_paste_agent(parsed["session_id"])
    pc.write_json_atomic(out / "agent.json", agent)
    history_index = {
        "schema_version": "agentpassport.history_index.v0",
        "generated_at": captured,
        "mode": "manual_paste",
        "conversation": "partial",
        "attribution": pp.ATTRIBUTION,
        "source_id": pp.SOURCE_ID,
        "session_id": parsed["session_id"],
        "source_sha256": parsed["text_sha256"],
        "stats": parsed["stats"],
        "limitations": [
            "粘贴文本不是原生导出；角色、时间与项目归属未核验。",
            "只有显式角色前缀会被识别；其余保持 role=unknown。",
            "created_at 为剥离时刻，不是原消息时间。",
        ],
    }
    pc.write_json_atomic(out / "memory" / "history_index.json", history_index)

    runtime = write_runtime(out, source_kind="manual", environ=environ)
    memory_policy = write_memory_policy(
        out,
        source_kind="manual",
        decisions_missing_reason="manual_paste_no_decisions",
        decisions_missing_detail="剪贴板粘贴只提供会话文本；不从粘贴内容推断决策。",
    )

    note = (
        "# 剪贴板粘贴（归属未核验）\n\n"
        "- 来源：TRAE（用户手动复制）\n"
        f"- session_id：`{parsed['session_id']}`\n"
        f"- 标记：`source=manual_paste`，`attribution=unverified`\n"
        f"- 解析：{parsed['stats']['turn_count']} 段；"
        f"角色前缀 {parsed['stats']['marker_count']} 个。\n"
        "- 时间：`created_at` 为剥离时刻，不是原消息时间。\n"
        "- 未采集：工具调用轨迹、审批记录、系统提示词、模型身份；不运行测试。\n"
    )
    pc.write_text_atomic(out / pc.PROJECT_DIR / "paste.md", note)

    relatives = [
        "agent.json",
        pc.TURNS_PATH,
        "memory/history_index.json",
        "project/paste.md",
    ]
    relatives += runtime["files"]
    relatives += memory_policy["files"]
    has_memory = any(
        memory_policy["memory"][key]["status"] == "available"
        for key in ("task", "decisions", "evidence")
    )
    memory_status = "partial" if has_memory else "missing"

    _emit_progress(progress, "parsing")
    manifest = build_paste_manifest(
        parsed["session_id"],
        captured,
        _checksums(out, relatives),
        runtime_env=runtime["env"]["status"],
        memory_status=memory_status,
        policy_status=memory_policy["policy"]["status"],
        guard_compiled=memory_policy["policy"]["guard_status"] == "compiled",
    )
    pc.write_json_atomic(out / "manifest.json", manifest)

    _emit_progress(progress, "verifying")
    summary = pc.validate_passport(out)
    missing = missing_fields(
        out,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
            + parsed["warnings"]
        )
    )
    return {
        "ok": True,
        "command": "detach",
        "source": "paste",
        "input_kind": "clipboard_paste",
        "turn_source": pp.TURN_SOURCE,
        "attribution": pp.ATTRIBUTION,
        "session_id": parsed["session_id"],
        "passport": str(out.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "agent_id_generated": True,
        "identity_source": agent["identity_source"],
        "source_host": agent["source_host"],
        "fidelity": manifest["fidelity"],
        "layers": fidelity_layer_statuses(manifest["fidelity"]),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "sessions_included": 1,
        "sessions_excluded": 0,
        "checksums_verified": summary["checksums_verified"],
        "role_counts": parsed["stats"]["role_counts"],
        "character_count": parsed["stats"]["char_count"],
        "missing": missing,
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "full_agent_transfer": False,
        "statement": (
            "剪贴板粘贴：会话来自用户复制，角色、时间与项目归属未核验；"
            "不是逐字原文，也不声称完整 agent 转移。"
        ),
        "deferred": [
            "tool_trace",
            "approvals",
            "system_prompt",
            "model",
        ],
    }


def default_capture_out(passport_id: str | None = None) -> Path:
    """Default capture target under app runtime, never inside the repo."""
    base = dj.default_runtime() / "captures"
    safe = "".join(
        ch if ch.isalnum() or ch in "._-" else "-" for ch in (passport_id or "capture")
    ).strip(".-") or "capture"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    return base / f"{safe[:64]}-{stamp}"


def _path_within(child: Path, parent: Path) -> bool:
    try:
        Path(child).resolve().relative_to(Path(parent).resolve())
        return True
    except ValueError:
        return False


def _capture_text(value, field: str, *, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise CaptureError("capture_invalid", f"{field} 必须是字符串。", {"field": field})
    text = value.strip()
    if required and not text:
        raise CaptureError(
            "capture_invalid", f"{field} 必须是非空字符串。", {"field": field}
        )
    if len(text) > CAPTURE_MAX_TEXT_CHARS:
        raise CaptureError(
            "capture_too_large",
            f"{field} 长度 {len(text)} 超过上限 {CAPTURE_MAX_TEXT_CHARS}。",
            {"field": field, "chars": len(text)},
        )
    return text


def _capture_list(value, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise CaptureError("capture_invalid", f"{field} 必须是数组。", {"field": field})
    if len(value) > CAPTURE_MAX_ITEMS:
        raise CaptureError(
            "capture_too_large",
            f"{field} 最多 {CAPTURE_MAX_ITEMS} 项。",
            {"field": field, "count": len(value)},
        )
    result = []
    for index, item in enumerate(value, 1):
        if not isinstance(item, str):
            raise CaptureError(
                "capture_invalid",
                f"{field}[{index}] 必须是字符串。",
                {"field": field, "index": index},
            )
        text = item.strip()
        if not text:
            raise CaptureError(
                "capture_invalid",
                f"{field}[{index}] 不能为空。",
                {"field": field, "index": index},
            )
        if len(text) > CAPTURE_MAX_TEXT_CHARS:
            raise CaptureError(
                "capture_too_large",
                f"{field}[{index}] 超过 {CAPTURE_MAX_TEXT_CHARS} 字符。",
                {"field": field, "index": index},
            )
        result.append(text)
    return result


def _capture_reject_unknown(mapping: dict, allowed: set[str], field: str) -> None:
    extra = sorted(set(mapping) - allowed)
    if extra:
        raise CaptureError(
            "capture_invalid",
            f"{field} 含未知字段: {', '.join(extra)}",
            {"field": field, "unknown": extra},
        )


def _normalize_capture_task(raw) -> dict:
    if not isinstance(raw, dict):
        raise CaptureError("capture_invalid", "task 必须是对象。", {"field": "task"})
    _capture_reject_unknown(
        raw,
        {
            "title",
            "status",
            "completed",
            "remaining",
            "open_questions",
            "allowed_paths",
            "do_not_change",
            "frozen_tests",
            "verification",
        },
        "task",
    )
    title = _capture_text(raw.get("title"), "task.title")
    status = raw.get("status", "unknown")
    if status not in CAPTURE_TASK_STATUSES:
        raise CaptureError(
            "capture_invalid",
            "task.status 必须是 " + "/".join(CAPTURE_TASK_STATUSES) + "。",
            {"field": "task.status", "value": status},
        )
    verification = raw.get("verification") or {}
    if not isinstance(verification, dict):
        raise CaptureError(
            "capture_invalid",
            "task.verification 必须是对象。",
            {"field": "task.verification"},
        )
    _capture_reject_unknown(verification, {"commands"}, "task.verification")
    commands_raw = verification.get("commands") or []
    if not isinstance(commands_raw, list) or len(commands_raw) > CAPTURE_MAX_ITEMS:
        raise CaptureError(
            "capture_invalid",
            "task.verification.commands 必须是不超过上限的数组。",
            {"field": "task.verification.commands"},
        )
    commands = []
    for index, item in enumerate(commands_raw, 1):
        field = f"task.verification.commands[{index}]"
        if isinstance(item, str):
            commands.append({"command": _capture_text(item, field)})
            continue
        if not isinstance(item, dict):
            raise CaptureError("capture_invalid", f"{field} 必须是字符串或对象。")
        _capture_reject_unknown(item, {"command", "expected"}, field)
        command = {"command": _capture_text(item.get("command"), field + ".command")}
        expected = _capture_text(item.get("expected"), field + ".expected", required=False)
        if expected:
            command["expected"] = expected
        commands.append(command)
    return {
        "title": title,
        "status": status,
        "confirmed_by_user": False,
        "completed": _capture_list(raw.get("completed"), "task.completed"),
        "remaining": _capture_list(raw.get("remaining"), "task.remaining"),
        "open_questions": _capture_list(
            raw.get("open_questions"), "task.open_questions"
        ),
        "allowed_paths": _capture_list(raw.get("allowed_paths"), "task.allowed_paths"),
        "do_not_change": _capture_list(
            raw.get("do_not_change"), "task.do_not_change"
        ),
        "frozen_tests": _capture_list(raw.get("frozen_tests"), "task.frozen_tests"),
        "verification": {"commands": commands},
    }


def _normalize_capture_evidence(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > CAPTURE_MAX_ITEMS:
        raise CaptureError(
            "capture_invalid",
            f"evidence 必须是不超过 {CAPTURE_MAX_ITEMS} 项的数组。",
            {"field": "evidence"},
        )
    entries = []
    seen = set()
    for index, item in enumerate(raw, 1):
        field = f"evidence[{index}]"
        if isinstance(item, str):
            quote = _capture_text(item, field)
            evidence_id = f"E-{index:04d}"
            note = ""
        elif isinstance(item, dict):
            _capture_reject_unknown(item, {"evidence_id", "quote", "note"}, field)
            quote = _capture_text(item.get("quote"), field + ".quote")
            evidence_id = _capture_text(
                item.get("evidence_id"), field + ".evidence_id", required=False
            ) or f"E-{index:04d}"
            note = _capture_text(item.get("note"), field + ".note", required=False)
        else:
            raise CaptureError(
                "capture_invalid", f"{field} 必须是字符串或对象。", {"field": field}
            )
        if len(evidence_id) > 64 or any(ch.isspace() for ch in evidence_id):
            raise CaptureError(
                "capture_invalid",
                f"{field}.evidence_id 不能含空白且最多 64 字符。",
                {"field": field + ".evidence_id"},
            )
        if evidence_id in seen:
            raise CaptureError(
                "capture_invalid",
                f"{field}.evidence_id 重复: {evidence_id}",
                {"field": field + ".evidence_id"},
            )
        seen.add(evidence_id)
        entries.append(
            {"evidence_id": evidence_id, "quote": quote, "note": note}
        )
    return entries


def _normalize_capture_decisions(raw, evidence_ids: set[str]) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > CAPTURE_MAX_ITEMS:
        raise CaptureError(
            "capture_invalid",
            f"decisions 必须是不超过 {CAPTURE_MAX_ITEMS} 项的数组。",
            {"field": "decisions"},
        )
    decisions = []
    for index, item in enumerate(raw, 1):
        field = f"decisions[{index}]"
        if not isinstance(item, dict):
            raise CaptureError("capture_invalid", f"{field} 必须是对象。")
        _capture_reject_unknown(
            item, {"statement", "attribution", "rationale", "evidence_refs"}, field
        )
        statement = _capture_text(item.get("statement"), field + ".statement")
        attribution = item.get("attribution")
        if attribution not in CAPTURE_DECISION_ATTRIBUTIONS:
            raise CaptureError(
                "capture_invalid",
                f"{field}.attribution 必须是 decided 或 inferred。",
                {"field": field + ".attribution", "value": attribution},
            )
        refs = _capture_list(item.get("evidence_refs"), field + ".evidence_refs")
        unknown = [ref for ref in refs if ref not in evidence_ids]
        if unknown:
            raise CaptureError(
                "capture_invalid",
                f"{field}.evidence_refs 引用了未提供的证据: {', '.join(unknown)}",
                {"field": field + ".evidence_refs", "unknown": unknown},
            )
        decisions.append(
            {
                "statement": statement,
                "attribution": attribution,
                "rationale": _capture_text(
                    item.get("rationale"), field + ".rationale", required=False
                ),
                "evidence_refs": refs,
            }
        )
    return decisions


def capture_self_report(
    out: Path,
    *,
    task: dict,
    decisions=None,
    next_steps=None,
    evidence=None,
    repo: Path | str | None = None,
    environ=None,
) -> dict:
    """Create a Passport from the agent's own report; never claims a conversation."""
    normalized_task = _normalize_capture_task(task)
    normalized_next = _capture_list(next_steps, "next_steps")
    normalized_evidence = _normalize_capture_evidence(evidence)
    evidence_ids = {entry["evidence_id"] for entry in normalized_evidence}
    normalized_decisions = _normalize_capture_decisions(decisions, evidence_ids)

    payload_text = json.dumps(
        {
            "task": normalized_task,
            "next_steps": normalized_next,
            "evidence": normalized_evidence,
            "decisions": normalized_decisions,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    if len(payload_text) > CAPTURE_MAX_TOTAL_CHARS:
        raise CaptureError(
            "capture_too_large",
            f"自述总长度 {len(payload_text)} 超过上限 {CAPTURE_MAX_TOTAL_CHARS}。",
            {"chars": len(payload_text)},
        )

    repo_path = Path(repo).resolve() if repo else Path.cwd().resolve()
    if not repo_path.is_dir():
        raise CaptureError(
            "capture_repo_missing",
            f"仓库目录不存在: {repo_path}",
            {"repo": str(repo_path)},
        )
    out_path = Path(out).resolve()
    if _path_within(out_path, repo_path):
        raise CaptureError(
            "capture_out_inside_repo",
            "采集输出目录不能位于仓库内；请选择仓库外的目录。",
            {"out": str(out_path), "repo": str(repo_path)},
        )
    out_path = _prepare_output(out_path)
    captured = pc.now_iso()
    digest = pc.sha256_bytes(payload_text.encode("utf-8"))
    session_id = "capture-" + digest[:16]
    agent = build_capture_agent(session_id)

    rules = []
    evidence_rules: dict[str, list[str]] = {}
    for index, decision in enumerate(normalized_decisions, 1):
        rule_id = f"D-{index:04d}"
        status = "active" if decision["attribution"] == "decided" else "unresolved"
        refs = [
            {"evidence_id": evidence_id}
            for evidence_id in decision["evidence_refs"]
        ]
        rules.append(
            {
                "rule_id": rule_id,
                "topic": "self_report",
                "statement": decision["statement"],
                "status": status,
                "rationale": decision["rationale"],
                "evidence_refs": refs,
                "annotation": {"status": "pending", "method": "manual"},
                "attribution": decision["attribution"],
            }
        )
        for evidence_id in decision["evidence_refs"]:
            evidence_rules.setdefault(evidence_id, []).append(rule_id)

    rule_counts = _rule_counts(rules)
    decision_counts = {
        "total": len(rules),
        "decided": sum(1 for rule in rules if rule["attribution"] == "decided"),
        "inferred": sum(1 for rule in rules if rule["attribution"] == "inferred"),
    }
    task_doc = {
        "schema_version": "agentpassport.memory_task.v0",
        "status": "available",
        "source": "mcp_self_report",
        "captured_at": captured,
        "task": {**normalized_task, "next_steps": normalized_next},
        "counts": {
            "completed": len(normalized_task["completed"]),
            "remaining": len(normalized_task["remaining"]),
            "next_steps": len(normalized_next),
            "allowed_paths": len(normalized_task["allowed_paths"]),
            "frozen_tests": len(normalized_task["frozen_tests"]),
            "open_questions": len(normalized_task["open_questions"]),
        },
        "render_ref": "project/self-report.md",
        "unavailable": [],
        "limitations": ["任务状态来自 agent 自述，未经会话逐字核验。"],
    }
    decisions_doc = {
        "schema_version": "agentpassport.memory_decisions.v0",
        "status": "available",
        "source": "mcp_self_report",
        "captured_at": captured,
        "rules": rules,
        "rule_count": len(rules),
        "counts": rule_counts,
        "attribution_counts": decision_counts,
        "policy_ref": None,
        "unavailable": [],
        "limitations": [
            "决策来自 agent 自述；inferred 标 unresolved，不是已决定。",
            "没有写入 policy/rules.json，守卫未编译。",
        ],
    }
    evidence_entries = []
    total_refs = 0
    for entry in normalized_evidence:
        rule_ids = evidence_rules.get(entry["evidence_id"], [])
        total_refs += len(rule_ids)
        evidence_entries.append(
            {
                "evidence_id": entry["evidence_id"],
                "source_id": "mcp-self-report",
                "session_id": session_id,
                "message_id": None,
                "quote": entry["quote"],
                "text_span": None,
                "note": entry["note"],
                "rule_ids": rule_ids,
                "source": {
                    "source_id": "mcp-self-report",
                    "tool": "TRAE",
                    "product": "TRAE",
                    "version": "unknown",
                },
            }
        )
    evidence_doc = {
        "schema_version": "agentpassport.memory_evidence.v0",
        "status": "available" if evidence_entries else "unavailable",
        "source": "mcp_self_report",
        "captured_at": captured,
        "evidence": evidence_entries,
        "counts": {
            "evidence_ids": len(evidence_entries),
            "rule_refs": total_refs,
        },
        "render_ref": "project/self-report.md",
        "limitations": ["证据来自 agent 自述引文，没有原生消息坐标。"],
        "unavailable": (
            []
            if evidence_entries
            else [{"field": "evidence", "reason": "self_report_no_evidence"}]
        ),
    }

    task_lines = [
        "# agent 自述采集",
        "",
        "这不是原会话，也没有工具轨迹或审批记录；以下内容由 agent 自己提交。",
        "",
        f"- session_id：`{session_id}`",
        f"- 任务：{normalized_task['title']}",
        f"- 状态：{normalized_task['status']}",
        f"- 下一步：{len(normalized_next)} 项",
        f"- 决策：{decision_counts['decided']} decided / "
        f"{decision_counts['inferred']} inferred",
        f"- 证据：{len(evidence_entries)} 条",
        "",
        "## 边界",
        "",
        "- conversation 标 partial：没有写入任何 turn。",
        "- inferred 决策标 unresolved，不得当作已决定；不得补造未发生的决策。",
        "- 未采集工具轨迹、审批、系统提示词和模型身份；不运行测试。",
        "",
    ]

    pc.ensure_layout(out_path)
    pc.write_jsonl_atomic(out_path / pc.TURNS_PATH, [])
    pc.write_json_atomic(out_path / "agent.json", agent)
    pc.write_json_atomic(out_path / MEMORY_TASK_PATH, task_doc)
    pc.write_json_atomic(out_path / MEMORY_DECISIONS_PATH, decisions_doc)
    pc.write_json_atomic(out_path / MEMORY_EVIDENCE_PATH, evidence_doc)
    history_index = {
        "schema_version": "agentpassport.history_index.v0",
        "generated_at": captured,
        "mode": "mcp_self_report",
        "conversation": "partial",
        "session_id": session_id,
        "source_sha256": digest,
        "decision_counts": decision_counts,
        "limitations": [
            "自述采集没有原会话；conversation=partial。",
            "decisions 来自 agent 自述，inferred 不是已决定。",
        ],
    }
    pc.write_json_atomic(out_path / "memory" / "history_index.json", history_index)
    pc.write_text_atomic(
        out_path / "project" / "self-report.md", "\n".join(task_lines)
    )

    git_capture = capture_current_repo_git(
        out_path, repo_path, session_git_sha=None
    )
    runtime = write_runtime(
        out_path,
        source_kind="mcp_self_report",
        environ=environ,
        git_capture=git_capture,
        repo=repo_path,
    )
    memory_policy = {
        "memory": {
            "task": {"status": task_doc["status"], "path": MEMORY_TASK_PATH},
            "decisions": {
                "status": decisions_doc["status"],
                "path": MEMORY_DECISIONS_PATH,
                "rule_count": len(rules),
            },
            "evidence": {
                "status": evidence_doc["status"],
                "path": MEMORY_EVIDENCE_PATH,
                "evidence_count": len(evidence_entries),
            },
        },
        "policy": {"status": "missing", "guard_status": "unavailable"},
        "rule_counts": rule_counts,
    }
    relatives = [
        "agent.json",
        pc.TURNS_PATH,
        MEMORY_TASK_PATH,
        MEMORY_DECISIONS_PATH,
        MEMORY_EVIDENCE_PATH,
        "memory/history_index.json",
        "project/self-report.md",
    ]
    relatives += runtime["files"]
    manifest = build_capture_manifest(
        session_id,
        captured,
        _checksums(out_path, relatives),
        runtime_env=runtime["env"]["status"],
        runtime_git_status=runtime["git"]["status"],
        runtime_git_source=runtime["git"].get("origin") or "current_repo_snapshot",
        memory_status="partial",
    )
    pc.write_json_atomic(out_path / "manifest.json", manifest)

    summary = pc.validate_passport(out_path)
    missing = missing_fields(
        out_path,
        manifest["fidelity"],
        agent,
        summary["turn_count"],
        runtime=runtime,
        memory_policy=memory_policy,
    )
    warnings = fidelity_warnings(manifest["fidelity"], agent, summary["turn_count"])
    warnings += _runtime_warnings(runtime)
    warnings += [
        "self_report_not_conversation",
        "decisions_decided_vs_inferred",
    ]
    if runtime["git"]["status"] != "available":
        warnings.append("capture_git_unavailable")
    warnings = list(dict.fromkeys(warnings))
    return {
        "status": "captured",
        "source": "mcp_self_report",
        "passport": str(out_path.resolve()),
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "created_at": captured,
        "session_id": session_id,
        "task": {
            "title": normalized_task["title"],
            "status": normalized_task["status"],
        },
        "next_steps": normalized_next,
        "decision_counts": decision_counts,
        "evidence_count": len(evidence_entries),
        "conversation": "partial",
        "turns_written": 0,
        "runtime_git": {
            "status": runtime["git"]["status"],
            "origin": runtime["git"].get("origin"),
            "baseline_commit": runtime["git"].get("baseline_commit"),
        },
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "checksums_verified": summary["checksums_verified"],
        "missing": missing,
        "warnings": warnings,
        "full_agent_transfer": False,
        "statement": (
            "MCP 自述采集：任务、决策与证据由 agent 自己提交；"
            "没有原会话 turn，决策分 decided/inferred，不声称完整 agent 转移。"
        ),
    }


_INSPECT_SECRET_RE = __import__("re").compile(
    r"(?:sk|pk|api|key|token)[-_][A-Za-z0-9_\-]{8,}|Bearer\s+[A-Za-z0-9._\-]{8,}",
    __import__("re").IGNORECASE,
)


def _inspect_derived_rules(root: Path) -> dict:
    try:
        return dx.extract_rules_and_decisions(root)
    except Exception as exc:  # noqa: BLE001 - extraction is best-effort and read-only
        return {
            "schema_version": "agentpassport.inspect_rules.v0",
            "ok": False,
            "rules": [],
            "decisions": [],
            "items": [],
            "counts": {"rule": 0, "decision": 0, "total": 0},
            "limitations": [f"规则提取失败：{exc}"],
        }


def _inspect_metrics(
    root: Path,
    turns: list[dict],
    fidelity: dict,
    runtime: dict,
    memory_policy: dict,
    derived: dict,
) -> dict:
    """Compute truthful summary metrics for the read-only inspect card."""
    import context_filter as cf
    import dev_memory as dm

    original_tokens = 0
    redacted_secrets = 0
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        content = turn.get("content")
        text = content if isinstance(content, str) else ""
        original_tokens += dm.estimate_tokens(text) if text else 0
        redacted_secrets += len(_INSPECT_SECRET_RE.findall(text))
        tool_calls = turn.get("tool_calls")
        if isinstance(tool_calls, list):
            calls_text = json.dumps(tool_calls, ensure_ascii=False)
            original_tokens += dm.estimate_tokens(calls_text)
            redacted_secrets += len(_INSPECT_SECRET_RE.findall(calls_text))

    planned_tokens = None
    budgeted_tokens = None
    budget_tokens = 8000
    plan_error = None
    try:
        plan = cf.build_context_plan(
            root, "generic", {"mode": "basic", "budget_tokens": budget_tokens}
        )
        planned_tokens = int(plan.get("estimated_payload_tokens") or 0) or None
        budgeted_tokens = int(plan.get("budgeted_tokens") or 0) or None
        budget_tokens = int(plan.get("budget_tokens") or budget_tokens)
    except Exception as exc:  # noqa: BLE001 - metrics must not block inspect
        plan_error = str(exc)

    saved_percent = None
    if original_tokens > 0 and planned_tokens is not None and planned_tokens < original_tokens:
        saved_percent = int(round((1 - planned_tokens / original_tokens) * 100))
    elif original_tokens > 0 and planned_tokens is not None:
        saved_percent = 0

    existing_total = sum(
        int(value or 0)
        for value in (memory_policy.get("rule_counts") or {}).values()
        if str(value).lstrip("-").isdigit()
    )
    derived_counts = derived.get("counts") or {}
    derived_total = int(derived_counts.get("total") or 0)

    hidden_subagents = None
    history_path = root / "memory" / "history_index.json"
    if history_path.is_file():
        try:
            history = json.loads(history_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            history = None
        subagents = history.get("subagents") if isinstance(history, dict) else None
        if isinstance(subagents, dict) and isinstance(subagents.get("records"), (int, float)):
            hidden_subagents = int(subagents["records"])
        elif isinstance(subagents, dict) and subagents.get("status") in ("unavailable", "none"):
            hidden_subagents = 0

    return {
        "token_method": dm.TOKEN_ESTIMATE_METHOD,
        "context": {
            "original_tokens": original_tokens or None,
            "planned_tokens": planned_tokens,
            "budgeted_tokens": budgeted_tokens,
            "budget_tokens": budget_tokens,
            "saved_percent": saved_percent,
            "plan_error": plan_error,
        },
        "rules": {
            "existing_total": existing_total,
            "derived_rules": int(derived_counts.get("rule") or 0),
            "derived_decisions": int(derived_counts.get("decision") or 0),
            "derived_total": derived_total,
            "effective_total": existing_total if existing_total > 0 else derived_total,
            "source": "existing" if existing_total > 0 else ("derived" if derived_total > 0 else "none"),
        },
        "denoise": {
            "hidden_subagents": hidden_subagents,
            "redacted_secrets": redacted_secrets,
        },
        "code": {
            "runtime_git": fidelity.get("runtime_git"),
            "git_status": (runtime.get("git") or {}).get("status"),
            "has_runtime_snapshot": fidelity.get("runtime_git") == "full",
        },
    }


def inspect_passport(root: Path) -> dict:
    root = Path(root)
    summary = pc.validate_passport(root)
    manifest = pc.read_json(root / "manifest.json")
    agent = pc.read_json(root / "agent.json")
    fidelity = manifest["fidelity"]
    probe_path = root / "memory" / "history_index.json"
    source_probe = None
    if probe_path.is_file():
        source_probe = pc.read_json(probe_path).get("source_probe")
    runtime = runtime_report(root, fidelity)
    memory_policy = memory_policy_report(root)
    warnings = fidelity_warnings(fidelity, agent, summary["turn_count"])
    warnings = list(
        dict.fromkeys(
            warnings
            + _runtime_warnings(runtime)
            + _memory_policy_warnings(memory_policy)
        )
    )
    turns = pc.read_jsonl(root / pc.TURNS_PATH)
    manual_paste_turns = sum(
        1 for turn in turns if turn.get("source") == pp.TURN_SOURCE
    )
    if manual_paste_turns:
        warnings.append("manual_paste_unverified_attribution")
    task_doc = _read_runtime_document(root, MEMORY_TASK_PATH) or {}
    decisions_doc = _read_runtime_document(root, MEMORY_DECISIONS_PATH) or {}
    if task_doc.get("source") == "mcp_self_report":
        warnings.append("self_report_not_conversation")
        if any(
            isinstance(rule, dict)
            and rule.get("attribution") in ("decided", "inferred")
            for rule in decisions_doc.get("rules") or []
        ):
            warnings.append("decisions_decided_vs_inferred")
    if source_probe and source_probe.get("limitations"):
        warnings.append("source_probe_limitations")
    overlay = manifest.get("overlay")
    if overlay:
        if not overlay.get("merged"):
            warnings.append("overlay_not_merged")
        if overlay.get("project_match") == "unknown":
            warnings.append("overlay_project_unknown")
    warnings = list(dict.fromkeys(warnings))
    derived_rules = _inspect_derived_rules(root)
    inspect_metrics = _inspect_metrics(
        root,
        turns,
        fidelity,
        runtime,
        memory_policy,
        derived_rules,
    )
    return {
        "ok": True,
        "command": "inspect",
        "passport": str(root.resolve()),
        "passport_id": summary["passport_id"],
        "agent_id": summary["agent_id"],
        "display_name": agent["display_name"],
        "identity_source": summary["identity_source"],
        "source_kind": summary["source_kind"],
        "source_host": agent["source_host"],
        "fidelity": fidelity,
        "layers": fidelity_layer_statuses(fidelity),
        "overlay": manifest.get("overlay"),
        "turn_count": summary["turn_count"],
        "message_count": summary["message_count"],
        "tool_call_count": summary["tool_call_count"],
        "manual_paste_turns": manual_paste_turns,
        "decision_attribution": decisions_doc.get("attribution_counts") or {},
        "checksums_verified": summary["checksums_verified"],
        "missing": missing_fields(
            root,
            fidelity,
            agent,
            summary["turn_count"],
            runtime=runtime,
            memory_policy=memory_policy,
        ),
        "warnings": warnings,
        "runtime": runtime,
        "memory": memory_policy["memory"],
        "policy": memory_policy["policy"],
        "rule_counts": memory_policy["rule_counts"],
        "derived_rules": derived_rules,
        "metrics": inspect_metrics,
        "instructions": instructions_report(root),
        "full_agent_transfer": is_full_agent_transfer(fidelity),
        "statement": _statement(summary["source_kind"], fidelity),
        "source_probe": source_probe,
    }


# ---------------------------------------------------------------------------
# Output / CLI
# ---------------------------------------------------------------------------


def _host_label(host: dict) -> str:
    parts = [host.get("tool", "unknown")]
    if host.get("product"):
        parts.append(host["product"])
    if host.get("version"):
        parts.append(host["version"])
    return " · ".join(parts)


def _layer_line(layers: dict | None) -> str:
    if not layers:
        return "unavailable"
    return "，".join(
        f"{name}={layers.get(name, 'missing')}" for name in FIDELITY_LAYER_NAMES
    )


def _instructions_line(instructions: dict | None) -> str:
    if not instructions:
        return "unavailable"
    base = instructions.get("base") or {}
    developer = instructions.get("developer") or {}
    return (
        f"base={base.get('status')}（sha256={base.get('sha256') or 'none'}，"
        f"chars={base.get('chars')}，ref={base.get('ref') or 'none'}）；"
        f"developer 出现 {developer.get('occurrences', 0)} 次 / "
        f"唯一 {developer.get('unique', 0)} 条"
    )


def _overlay_line(overlay: dict | None) -> str:
    if not overlay:
        return "none"
    merged = ",".join(overlay.get("merged") or []) or "none"
    return (
        f"{overlay.get('source')} / project_match={overlay.get('project_match')} / "
        f"merged={merged}"
    )


def _probe_lines(report: dict) -> list[str]:
    probe = report.get("source_probe")
    if not probe:
        return []
    fields = len(probe.get("verified_fields") or [])
    limitations = probe.get("limitations") or []
    lines = [f"- 来源探测：已验证 {fields} 个字段；限制 {len(limitations)} 条"]
    lines.extend(f"  - {item}" for item in limitations)
    return lines


def render_detach(report: dict) -> str:
    lines = [
        f"Detach 完成：{report['passport']}",
        f"- passport_id：{report['passport_id']}",
        f"- agent_id：{report['agent_id']}（本地生成：{str(report['agent_id_generated']).lower()}）",
        f"- 身份来源：{report['identity_source']}",
        f"- 来源类型：{report['source']}（输入：{report['input_kind']}）",
        "- 模式："
        + (
            "只取磁盘侧（未读取会话）"
            if report.get("disk_only")
            else (
                "剪贴板粘贴（归属未核验）"
                if report.get("turn_source") == pp.TURN_SOURCE
                else "完整来源解析"
            )
        ),
        f"- 来源宿主：{_host_label(report['source_host'])}",
        f"- 分层保真度：{_layer_line(report.get('layers'))}",
        f"- Overlay：{_overlay_line(report.get('overlay'))}",
        f"- 消息保真度：{report['fidelity']['messages']}",
        f"- 工具调用：{report['fidelity']['tool_calls']}",
        f"- 运行时 Git：{report['fidelity']['runtime_git']}"
        f"（材料：{report['runtime']['git']['status']}；"
        f"origin：{report['runtime']['git'].get('origin') or 'none'}；"
        f"historical_match：{str(report['runtime']['git'].get('historical_match')).lower()}；"
        f"baseline：{report['runtime']['git'].get('baseline_commit') or 'unavailable'}）",
        f"- 运行时环境：{report['fidelity']['runtime_env']}"
        f"（变量名：{report['runtime']['env']['variable_count']}；"
        f"来源：{report['runtime']['env'].get('source') or 'unavailable'}；"
        f"保存值：{str(report['runtime']['env']['values_stored']).lower()}）",
        f"- 运行时进程/打开文件/终端：{report['runtime']['processes']['status']} / "
        f"{report['runtime']['open_files']['status']} / {report['runtime']['terminal']['status']}"
        "（未重放、未执行命令）",
        f"- 规则计数：active {report['rule_counts']['active']} / "
        f"superseded {report['rule_counts']['superseded']} / "
        f"abandoned {report['rule_counts']['abandoned']} / "
        f"unresolved {report['rule_counts']['unresolved']}",
        f"- memory/：task={report['memory']['task']['status']}，"
        f"decisions={report['memory']['decisions']['status']}，"
        f"evidence={report['memory']['evidence']['status']}；"
        f"policy/：rules={report['policy']['status']}，"
        f"guard={report['policy']['guard_status']}",
        (
            f"- 决策归属：decided {report['decision_attribution'].get('decided', 0)} / "
            f"inferred {report['decision_attribution'].get('inferred', 0)}"
            if report.get("decision_attribution")
            else "- 决策归属：未记录"
        ),
        f"- 系统提示词：{report['fidelity']['system_prompt']}",
        f"- 指令：{_instructions_line(report.get('instructions'))}",
        f"- 模型：{report['fidelity']['model']}",
        f"- turn 数：{report['turn_count']}；消息数：{report.get('message_count', 0)}；"
        f"工具调用数：{report['tool_call_count']}",
        f"- 会话：纳入 {report.get('sessions_included', 0)}，排除 {report.get('sessions_excluded', 0)}",
        *_probe_lines(report),
        f"声明：{report['statement']}",
        "缺失字段：",
        *[f"  - {item}" for item in report["missing"]],
    ]
    return "\n".join(lines)


def render_inspect(report: dict) -> str:
    lines = [
        f"Agent Passport：{report['passport']}",
        f"- passport_id：{report['passport_id']}",
        f"- agent_id：{report['agent_id']}",
        f"- display_name：{report['display_name']}",
        f"- 身份来源：{report['identity_source']}",
        f"- 来源类型：{report['source_kind']}",
        f"- 来源宿主：{_host_label(report['source_host'])}",
        f"- 分层保真度：{_layer_line(report.get('layers'))}",
        f"- Overlay：{_overlay_line(report.get('overlay'))}",
        f"- turn 数：{report['turn_count']}；消息数：{report.get('message_count', 0)}；"
        f"工具调用数：{report['tool_call_count']}",
        f"- 运行时 Git：fidelity={report['runtime']['git']['fidelity']}，"
        f"材料={report['runtime']['git']['status']}，"
        f"origin={report['runtime']['git'].get('origin') or 'none'}，"
        f"historical_match={str(report['runtime']['git'].get('historical_match')).lower()}，"
        f"baseline={report['runtime']['git'].get('baseline_commit') or 'unavailable'}",
        f"- 运行时环境：fidelity={report['runtime']['env']['fidelity']}，"
        f"状态={report['runtime']['env']['status']}，"
        f"来源={report['runtime']['env'].get('source') or 'unavailable'}，"
        f"变量名={report['runtime']['env']['variable_count']}，"
        f"保存值={str(report['runtime']['env']['values_stored']).lower()}",
        "- 运行时依赖：status={status}，文件数={count}，生态={ecosystems}"
        "（只记录清单原文，未安装/未解析/未重放）".format(
            status=(report["runtime"].get("dependencies") or {}).get(
                "status", "unavailable"
            ),
            count=(report["runtime"].get("dependencies") or {}).get("file_count", 0),
            ecosystems="、".join(
                (report["runtime"].get("dependencies") or {}).get("ecosystems") or []
            )
            or "无",
        ),
        f"- 运行时进程：{report['runtime']['processes']['status']}；"
        f"打开文件：{report['runtime']['open_files']['status']}；"
        f"终端：{report['runtime']['terminal']['status']}（未重放、未执行命令）",
        f"- 规则计数：active {report['rule_counts']['active']} / "
        f"superseded {report['rule_counts']['superseded']} / "
        f"abandoned {report['rule_counts']['abandoned']} / "
        f"unresolved {report['rule_counts']['unresolved']}",
        f"- memory/：task={report['memory']['task']['status']}，"
        f"decisions={report['memory']['decisions']['status']}，"
        f"evidence={report['memory']['evidence']['status']}；"
        f"policy/：rules={report['policy']['status']}，"
        f"guard={report['policy']['guard_status']}",
        f"- 指令：{_instructions_line(report.get('instructions'))}",
        f"- 校验的 checksum 数：{report['checksums_verified']}",
        *_probe_lines(report),
        f"声明：{report['statement']}",
        "警告：",
        *[f"  - {item}" for item in report.get("warnings") or []],
        "缺失字段：",
        *[f"  - {item}" for item in report["missing"]],
    ]
    return "\n".join(lines)


def render_attach(report: dict) -> str:
    fidelity = report["fidelity"]
    lines = [
        f"Attach 完成：{report['passport']}",
        f"- attach_id：{report['attach_id']}",
        f"- agent_id：{report['agent_id']}",
        f"- target：{report['target']}",
    ]
    if report["target"] == "codex_thread":
        lines += [
            "- native_session：false（没有恢复原会话）",
            f"- native_session_created：{str(report['native_session_created']).lower()}",
            f"- session_injection：{report.get('session_injection')}",
        ]
    else:
        lines += [
            f"- native_session：{str(report['native_session']).lower()}（没有创建聊天会话）",
            f"- workspace_only：{str(report['workspace_only']).lower()}",
        ]
    lines += [
        f"- same_model：{str(report['same_model']).lower()}"
        f"（源 {report['model']['source']['name']} / 目标 {report['model']['target']['name']}）",
        f"- identity_continuity：{report['identity_continuity']}",
        "- 保真度："
        + "，".join(f"{key}={fidelity.get(key)}" for key in (
            "identity",
            "messages",
            "tool_calls",
            "runtime_git",
            "runtime_env",
            "system_prompt",
            "model",
        )),
        "- 分层："
        + "，".join(
            f"{name}={report.get('layers', {}).get(name)}"
            for name in FIDELITY_LAYER_NAMES
        ),
        "- Git 快照："
        f"origin={report.get('snapshot_origin') or 'none'}，"
        f"applied={report.get('applied') or 'none'}，"
        f"base={report.get('applied_base') or 'none'}，"
        f"dirty={','.join(report.get('dirty_layers') or []) or 'none'}",
    ]
    env = report.get("env") or {}
    if env:
        lines.append(
            f"- 环境自检：{env.get('status')}"
            f"（checked_at={env.get('checked_at')}）"
        )
        for item in env.get("missing") or []:
            lines.append(f"  - 缺少：{item}")
        if env.get("repair_command"):
            lines.append(f"  - 修复命令：{env.get('repair_command')}")
        if env.get("status") != "ok":
            lines.append("  - 环境缺失不阻塞 attach，但会阻塞验收。")
    if report["target"] == "generic":
        lines.append(f"- 输出目录：{report.get('output')}")
    elif report["target"] == "claude_workspace":
        integration = report.get("claude_integration") or {}
        lines += [
            f"- 隔离工作区：{report.get('workspace')}",
            f"- 材料目录：{report.get('materials_dir')}",
            f"- MCP 配置面：{integration.get('config_surface')}；"
            f"written={integration.get('written')}；"
            f"check={(integration.get('check') or {}).get('status')}",
        ]
        for warning in report.get("warnings") or []:
            lines.append(f"- 警告：{warning}")
    elif report["target"] == "codex_thread":
        injection = report.get("injection") or {}
        native_thread = report.get("native_thread") or {}
        base = injection.get("base_instructions") or {}
        developer = injection.get("developer_instructions") or {}
        desktop = native_thread.get("desktop") or {}
        lines += [
            f"- 目标工作目录：{report.get('repo')}",
            f"- 原会话：{report.get('original_session_id') or 'unknown'}（仅来源坐标）",
            f"- 新线程：created={str(native_thread.get('created')).lower()}，"
            f"thread_id={native_thread.get('thread_id') or 'none'}",
            f"- 桌面端显示：name={native_thread.get('name') or 'none'}，"
            f"preview_set={str(desktop.get('preview_set')).lower()}，"
            f"listed={str(desktop.get('listed')).lower()}",
            f"- 注入：items={injection.get('item_count')}，"
            f"injected={injection.get('injected')}，"
            f"batches={injection.get('batches')}，"
            f"messages={((injection.get('item_counts') or {}).get('message'))}，"
            f"calls={((injection.get('item_counts') or {}).get('function_call'))}，"
            f"outputs={((injection.get('item_counts') or {}).get('function_call_output'))}",
            f"- instructions：base={base.get('status')}，"
            f"developer_sections={','.join(developer.get('sections') or []) or 'none'}，"
            f"developer_chars={developer.get('chars')}",
            f"- 工具项：tool_items={injection.get('tool_items')}，"
            f"canary={injection.get('canary')}",
            f"- 回读：readback={injection.get('readback')}，"
            f"count={(injection.get('readback_counts') or {}).get('count')}，"
            f"expected={(injection.get('readback_counts') or {}).get('expected')}",
            f"- dry_run：{str(report.get('dry_run')).lower()}",
            "- full_agent_transfer：false",
        ]
    else:
        lines.append(f"- 隔离工作区：{report.get('workspace')}")
        lines.append(f"- 材料目录：{report.get('materials')}")
        opened = report.get("open") or {}
        lines.append(
            f"- 打开工作区：requested={str(opened.get('requested')).lower()}，"
            f"opened={str(opened.get('opened')).lower()}，mode={opened.get('mode')}"
        )
    lines.append(f"- 报告：{report.get('report_path')}")
    lines.append("警告：")
    for warning in report["warnings"]:
        lines.append(f"  - {warning}")
    if not report["warnings"]:
        lines.append("  - 无")
    if report["target"] == "generic":
        lines.append("说明：generic attach 只写上下文，不创建聊天会话，也不创建工作区。")
    elif report["target"] == "codex_thread":
        lines.append(
            "说明：实验性 codex_thread 只创建新线程并注入历史；历史是模型可见上下文，"
            "不会显示为桌面端旧聊天记录；没有恢复原会话、没有调用 turn/start、没有重放工具。"
        )
    else:
        lines.append("说明：trae_workspace attach 只恢复并打开工作区，不创建聊天会话、不注入会话。")
    return "\n".join(lines)


def _print_report(report: dict, json_only: bool, renderer) -> None:
    if json_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(renderer(report))
    print("--- JSON ---")
    print(json.dumps(report, ensure_ascii=False, indent=2))


def _emit_error(error: dict, json_only: bool) -> None:
    payload = {"ok": False, "error": error}
    if json_only:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(f"ERROR: {error['code']}: {error['message']}")
    print("--- JSON ---")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_detach(args: argparse.Namespace) -> int:
    if args.handoff and args.source not in (
        "codex", "claude", "trae", "antigravity", "cursor"
    ):
        raise pc.PassportError("--handoff 仅支持 --source codex/claude/trae/antigravity/cursor")
    if args.disk_only and args.source not in ("legacy", "trae"):
        raise pc.PassportError("--disk-only 仅支持 --source legacy/trae")
    if args.capture_git and args.source not in (
        "codex", "claude", "antigravity", "cursor"
    ):
        raise pc.PassportError("--capture-git 仅支持 --source codex/claude/antigravity/cursor")
    if args.session_file and args.source != "claude":
        raise pc.PassportError("--session-file 仅支持 --source claude")
    if args.extract_drafts and args.source != "codex":
        raise pc.PassportError("--extract-drafts 仅支持 --source codex")
    if args.zstd and args.source != "codex":
        raise pc.PassportError("--zstd 仅支持 --source codex")
    paste_text = None
    if args.source == "paste":
        if bool(args.paste_file) == bool(args.clipboard):
            raise pc.PassportError(
                "--source paste 需要二选一：--paste-file <文件> 或 --clipboard"
            )
        for name in (
            "bundle", "session", "repo", "handoff", "trae_home", "trae_hooks_db",
            "codex_home", "claude_home", "antigravity_home", "cursor_home",
            "cursor_cli_home",
        ):
            if getattr(args, name, None):
                raise pc.PassportError(f"--source paste 不接受 --{name.replace('_', '-')}")
        if args.paste_file:
            try:
                paste_text = Path(args.paste_file).read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise SourceError("paste_unreadable", "粘贴文件不可读。", {"detail": str(exc)}) from exc
        else:
            try:
                paste_text = pp.read_clipboard_text()
            except pp.PasteError as exc:
                raise SourceError(exc.code, exc.message, {"detail": exc.detail}) from exc
    lock = None
    lock_runtime = None
    lock_key = None
    try:
        if args.source == "legacy":
            if not args.bundle:
                raise pc.PassportError("--source legacy 需要 --bundle（.agenttransfer、handoff.json 或解包目录）")
            lock_key = dj.key_for_legacy(Path(args.bundle))
        elif args.source in ("codex", "claude", "antigravity", "cursor"):
            if not args.session:
                raise pc.PassportError(
                    f"--source {args.source} 需要 --session <session-id>"
                )
            key_builders = {
                "codex": dj.key_for_codex,
                "claude": dj.key_for_claude,
                "antigravity": dj.key_for_antigravity,
                "cursor": dj.key_for_cursor,
            }
            lock_key = key_builders[args.source](args.session)
        elif args.source == "paste":
            lock_key = dj.key_for_paste(paste_text or "")
        elif args.disk_only:
            if not args.repo:
                raise pc.PassportError("--source trae --disk-only 需要 --repo <项目目录>")
            lock_key = dj.key_for_legacy(Path(args.repo))
        elif not args.session:
            raise pc.PassportError("--source trae 需要 --session <session-id>")
        else:
            lock_key = dj.key_for_trae(args.session)
        if lock_key:
            lock_runtime = dj.resolve_runtime(getattr(args, "runtime", None))
            lock = dj.acquire_lock(
                lock_runtime,
                lock_key,
                job_id=dj.new_job_id(),
                host="cli",
                force_stale=bool(getattr(args, "force_stale", False)),
            )
        if args.source == "legacy":
            report = detach_legacy(Path(args.bundle), Path(args.out), disk_only=args.disk_only)
        elif args.source == "codex":
            report = detach_codex(
                args.session,
                Path(args.out),
                repo=args.repo,
                codex_home=Path(args.codex_home) if args.codex_home else None,
                handoff=Path(args.handoff) if args.handoff else None,
                allow_unknown_project=args.allow_unknown_project,
                compile_guard=args.compile_guard,
                capture_git=args.capture_git,
                zstd_path=args.zstd,
                extract_drafts=args.extract_drafts,
            )
        elif args.source == "paste":
            report = detach_paste(paste_text or "", Path(args.out))
        elif args.source == "claude":
            report = detach_claude(
                args.session,
                Path(args.out),
                claude_home=Path(args.claude_home) if args.claude_home else None,
                session_file=Path(args.session_file) if args.session_file else None,
                repo=args.repo,
                handoff=Path(args.handoff) if args.handoff else None,
                allow_unknown_project=args.allow_unknown_project,
                compile_guard=args.compile_guard,
                capture_git=args.capture_git,
                claude_bin=args.claude_bin,
            )
        elif args.source == "antigravity":
            report = detach_antigravity(
                args.session,
                Path(args.out),
                antigravity_home=Path(args.antigravity_home) if args.antigravity_home else None,
                repo=args.repo,
                handoff=Path(args.handoff) if args.handoff else None,
                allow_unknown_project=args.allow_unknown_project,
                compile_guard=args.compile_guard,
                capture_git=args.capture_git,
            )
        elif args.source == "cursor":
            report = detach_cursor(
                args.session,
                Path(args.out),
                cursor_home=Path(args.cursor_home) if args.cursor_home else None,
                cursor_cli_home=Path(args.cursor_cli_home) if args.cursor_cli_home else None,
                repo=args.repo,
                handoff=Path(args.handoff) if args.handoff else None,
                allow_unknown_project=args.allow_unknown_project,
                compile_guard=args.compile_guard,
                capture_git=args.capture_git,
            )
        else:
            if not args.disk_only and not args.session:
                raise pc.PassportError("--source trae 需要 --session <session-id>")
            report = detach_trae(
                args.session or "disk-only",
                Path(args.out),
                repo=args.repo,
                trae_home=Path(args.trae_home) if args.trae_home else None,
                disk_only=args.disk_only,
                handoff=Path(args.handoff) if args.handoff else None,
                compile_guard=args.compile_guard,
                allow_unknown_project=args.allow_unknown_project,
                trae_hooks_db=getattr(args, "trae_hooks_db", None),
                session_ids=[args.session] if args.session else None,
            )
    finally:
        if lock is not None:
            dj.release_lock(lock_runtime, lock_key, lock["owner_token"])
    _print_report(report, args.json, render_detach)
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    evidence = None
    if args.source == "codex":
        probe = probe_codex(
            Path(args.codex_home) if args.codex_home else None,
            session_id=args.session,
        )
    elif args.source == "claude":
        result = cn.probe_claude(
            Path(args.claude_home) if args.claude_home else None,
            session_id=args.session,
            session_file=Path(args.session_file) if args.session_file else None,
            claude_bin=args.claude_bin,
        )
        probe = result["probe"]
        evidence = cn.write_probe_evidence(
            Path(args.out) if args.out else Path("claude-probe"), result
        )
    elif args.source == "antigravity":
        probe = ag.probe_antigravity(
            Path(args.antigravity_home) if args.antigravity_home else None,
            max_sessions=getattr(args, "max_sessions", 200),
        )
        if args.out:
            evidence = ag.write_probe_evidence(Path(args.out), probe)
    elif args.source == "cursor":
        probe = cu.probe_cursor(
            Path(args.cursor_home) if args.cursor_home else None,
            cli_home=Path(args.cursor_cli_home) if args.cursor_cli_home else None,
            max_sessions=getattr(args, "max_sessions", 200),
        )
        if args.out:
            evidence = cu.write_probe_evidence(Path(args.out), probe)
    else:
        probe = probe_trae(Path(args.trae_home) if args.trae_home else None)
    report = {
        "ok": True,
        "command": "probe",
        "source": args.source,
        "available": (
            bool(probe.get("layout", {}).get("verified"))
            if args.source == "claude"
            else probe.get("available", False)
        ),
        "probe": probe,
    }
    if evidence is not None:
        report["evidence"] = evidence
    _print_report(report, args.json, render_probe)
    return 0


def cmd_probe_zstd(args: argparse.Namespace) -> int:
    document = zb.probe_document(args.sample, args.zstd)
    if args.out:
        out = Path(args.out)
        try:
            pc.write_json_atomic(out, document)
        except OSError as exc:
            raise pc.PassportError(f"探针结果写入失败: {exc}") from exc
    print(json.dumps(document, ensure_ascii=False, indent=2))
    return 0 if document.get("status") == "available" else 2


def cmd_probe_rollout(args: argparse.Namespace) -> int:
    home = Path(args.codex_home) if args.codex_home else None
    rollout = args.rollout
    if not rollout:
        if not args.session:
            raise pc.PassportError(
                "probe-rollout 需要 --rollout，或同时给出 --session 以从 SQLite 解析。"
            )
        data = _load_codex_data(home, args.session)
        thread = data.get("thread") or {}
        rollout = thread.get("rollout_path")
        if not rollout:
            raise SourceError(
                "rollout_missing",
                "该会话在 SQLite 中没有 rollout_path；请显式传 --rollout。",
                {"session_id": args.session},
            )
    probe = probe_codex_rollout(
        rollout,
        codex_home=home,
        zstd_path=args.zstd,
        session_id=args.session,
    )
    report = {
        "ok": probe.get("status") == "available",
        "command": "probe-rollout",
        "source": "codex",
        "session": args.session,
        "probe": probe,
    }
    if args.out:
        try:
            pc.write_json_atomic(Path(args.out), report)
        except OSError as exc:
            raise pc.PassportError(f"探针结果写入失败: {exc}") from exc
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 2


def cmd_extract_drafts(args: argparse.Namespace) -> int:
    report = extract_drafts_for_passport(
        Path(args.passport),
        rollout_path=args.rollout,
        zstd_path=args.zstd,
        out=Path(args.out) if args.out else None,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    report = inspect_passport(Path(args.passport))
    _print_report(report, args.json, render_inspect)
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    import attach_dispatch

    passport = Path(args.passport)
    if args.target == "generic" and not args.out:
        raise AttachError("missing_out", "attach --target generic 需要 --out <目录>")
    if args.target in (
        "codex_thread", "claude_workspace", "trae_workspace",
        "antigravity_workspace", "cursor_workspace",
    ):
        if not args.repo and not getattr(args, "out", None):
            raise AttachError(
                "missing_repo", f"attach --target {args.target} 需要 --repo <仓库> 或 --out <输出目录>"
            )
    context_options: dict = {}
    startup_mode = str(getattr(args, "startup_mode", None) or getattr(args, "context_mode", "basic") or "basic")
    if startup_mode not in ("basic", "smart"):
        raise AttachError("bad_context_mode", "启动筛选模式必须是 basic 或 smart。", {"mode": startup_mode})
    context_options["mode"] = startup_mode
    budget_value = getattr(args, "max_tokens", None)
    if budget_value is not None:
        if isinstance(budget_value, bool):
            raise AttachError("bad_budget", "启动预算必须是正整数。")
        try:
            budget_int = int(budget_value)
        except (TypeError, ValueError) as exc:
            raise AttachError("bad_budget", "启动预算必须是正整数。") from exc
        if budget_int <= 0:
            raise AttachError("bad_budget", "启动预算必须大于 0。", {"budget_tokens": budget_int})
        context_options["budget_tokens"] = budget_int
    plan_sha = str(getattr(args, "plan_sha256", None) or "").strip()
    if plan_sha:
        context_options["plan_sha256"] = plan_sha
    pinned = list(getattr(args, "pinned_id", None) or [])
    excluded = list(getattr(args, "excluded_id", None) or [])
    if pinned:
        context_options["pinned_ids"] = pinned
    if excluded:
        context_options["excluded_ids"] = excluded
    context_options_path = str(getattr(args, "context_options", None) or "").strip()
    if context_options_path:
        try:
            loaded_options = pc.read_json(Path(context_options_path))
        except (OSError, pc.PassportError) as exc:
            raise AttachError(
                "bad_context_options",
                "无法读取 --context-options 指定的 JSON 文件。",
                {"path": context_options_path, "detail": str(exc)},
            ) from exc
        if not isinstance(loaded_options, dict):
            raise AttachError("bad_context_options", "--context-options JSON 必须是对象。")
        context_options = {**context_options, **loaded_options}
    report = attach_dispatch.dispatch_attach(
        passport,
        args.target,
        repo=Path(args.repo) if args.repo else None,
        out=Path(args.out) if args.out else None,
        workspace_root=Path(args.workspace_root) if args.workspace_root else None,
        open_workspace=bool(args.open),
        accept_git_snapshot=bool(args.accept_git_snapshot),
        target_model=args.target_model,
        target_model_provider=args.target_model_provider,
        configure_trae_mcp=True,
        dry_run=bool(args.dry_run),
        codex_bin=args.codex_bin,
        codex_home=Path(args.codex_home) if args.codex_home else None,
        claude_bin=args.claude_bin,
        cursor_bin=getattr(args, "cursor_bin", None),
        antigravity_bin=getattr(args, "antigravity_bin", None),
        arm_trae_hooks=bool(getattr(args, "arm_trae_hooks", False)),
        trae_hooks_db=getattr(args, "trae_hooks_db", None),
        context_options=context_options or None,
        register_claude_desktop=True,
    )
    _print_report(report, args.json, render_attach)
    return 0


def render_probe(report: dict) -> str:
    probe = report["probe"]
    lines = [
        f"Probe：{report['source']}",
        f"- 可用：{str(report['available']).lower()}",
    ]
    if report["source"] == "claude":
        cli = probe.get("cli") or {}
        lines.append(
            f"- CLI：found={str(cli.get('found')).lower()}，"
            f"version={cli.get('version') or 'unavailable'}"
        )
        home = probe.get("home") or {}
        lines.append(f"- Claude home：{home.get('path')}（exists={home.get('exists')}）")
        layout = probe.get("layout") or {}
        lines.append(
            f"- 布局：verified={layout.get('verified')}；"
            f"supported={len(layout.get('supported') or [])}；"
            f"unverified={len(layout.get('unverified') or [])}"
        )
        session = probe.get("session") or {}
        lines.append(
            f"- 会话：{session.get('id') or 'all'}；records={session.get('records', 0)}；"
            f"tool_calls={session.get('tool_calls', 0)}；"
            f"tool_results={session.get('tool_results', 0)}；"
            f"subagents={session.get('subagents', 0)}"
        )
        capabilities = probe.get("capabilities") or {}
        lines.append(
            "- 能力矩阵："
            + "，".join(f"{name}={value}" for name, value in capabilities.items())
        )
        hashes = probe.get("source_hashes") or {}
        if hashes:
            lines.append(f"- 源哈希不变：{hashes.get('unchanged')}")
        for limitation in probe.get("limitations") or []:
            lines.append(f"  - {limitation}")
        return "\n".join(lines)
    if "thread_count" in probe:
        lines.append(f"- thread 数：{probe['thread_count']}；item 数：{probe.get('item_count', 0)}")
    for title, key in (("存储位置", "storage_locations"), ("已验证字段", "verified_fields"), ("限制", "limitations")):
        values = probe.get(key) or []
        lines.append(f"- {title}：{len(values)}")
        lines.extend(f"  - {item}" for item in values)
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Agent Passport v0（阶段 9）")
    sub = parser.add_subparsers(dest="command", required=True)

    detach = sub.add_parser("detach", help="把来源剥离为 .passport")
    detach.add_argument(
        "--source",
        required=True,
        choices=["legacy", "codex", "trae", "claude", "antigravity", "cursor", "paste"],
    )
    detach.add_argument("--bundle", help="legacy 来源：.agenttransfer、handoff.json 或解包目录")
    detach.add_argument(
        "--paste-file",
        help="paste 来源：读取 UTF-8 文本文件（与 --clipboard 二选一）",
    )
    detach.add_argument(
        "--clipboard",
        action="store_true",
        help="paste 来源：读取 Windows 剪贴板文本（与 --paste-file 二选一）",
    )
    detach.add_argument(
        "--disk-only",
        action="store_true",
        help="legacy/trae：显式只取磁盘侧（git、规则、材料、依赖），不写入会话，conversation=unavailable、decision=missing",
    )
    detach.add_argument("--session", help="codex/trae/claude：来源会话 ID")
    detach.add_argument(
        "--session-file", help="claude：仅测试/离线样本使用的会话 JSONL 文件"
    )
    detach.add_argument("--repo", help="可选：校验来源会话的 cwd")
    detach.add_argument(
        "--handoff",
        help="codex/claude/trae：可选磁盘 overlay（handoff.json、.agenttransfer 或解包目录）",
    )
    detach.add_argument(
        "--allow-unknown-project",
        action="store_true",
        help="overlay 无可比较项目字段时显式允许，并在报告中警告",
    )
    detach.add_argument(
        "--compile-guard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="overlay 合并时编译 guard（默认开启；失败时 policy=partial）",
    )
    detach.add_argument(
        "--capture-git",
        action="store_true",
        help="codex：只读捕获 --repo 的当前 Git 三层快照（默认关闭）",
    )
    detach.add_argument("--out", required=True, help="输出 Passport 目录")
    detach.add_argument("--codex-home", help="可选：覆盖 Codex 本地存储目录")
    detach.add_argument("--trae-home", help="可选：覆盖 TRAE 本地存储目录")
    detach.add_argument("--antigravity-home", help="可选：覆盖 Antigravity 本地存储目录（~/.gemini/antigravity）")
    detach.add_argument("--cursor-home", help="可选：覆盖 Cursor 用户目录（.../Cursor/User）")
    detach.add_argument("--cursor-cli-home", help="可选：覆盖 Cursor ~/.cursor transcript 目录")
    detach.add_argument(
        "--trae-hooks-db",
        help="trae：Hooks 采集库路径（默认 AGENTTRANSFER_TRAE_HOOK_DB 或默认数据目录）",
    )
    detach.add_argument(
        "--claude-home", help="可选：覆盖 Claude Code 本地存储目录（CLAUDE_CONFIG_DIR）"
    )
    detach.add_argument("--claude-bin", help="可选：Claude Code CLI 路径（默认 CLAUDE_BIN/PATH）")
    detach.add_argument(
        "--zstd",
        help="codex：外部 zstd 可执行文件路径（默认 AGENTTRANSFER_ZSTD/ZSTD_BIN/PATH）",
    )
    detach.add_argument(
        "--extract-drafts",
        action="store_true",
        help="codex：把任务/决策/规则草稿写到 session/extraction/（不写 canonical memory）",
    )
    detach.add_argument(
        "--runtime",
        help="可选：迁出锁运行目录（默认 AGENTTRANSFER_RUNTIME 或应用运行目录）",
    )
    detach.add_argument(
        "--force-stale",
        action="store_true",
        help="显式归档已失效的迁出锁后继续；存活锁仍会拒绝",
    )
    detach.add_argument("--json", action="store_true", help="只输出 JSON")
    detach.set_defaults(func=cmd_detach)

    probe = sub.add_parser("probe", help="只读探测真实源存储位置与字段")
    probe.add_argument("--source", required=True, choices=["codex", "trae", "claude", "antigravity", "cursor"])
    probe.add_argument("--session", help="可选：查看指定会话的元数据")
    probe.add_argument("--session-file", help="claude：仅测试/离线样本使用的会话 JSONL 文件")
    probe.add_argument("--codex-home", help="可选：覆盖 Codex 本地存储目录")
    probe.add_argument("--trae-home", help="可选：覆盖 TRAE 本地存储目录")
    probe.add_argument("--antigravity-home", help="可选：覆盖 Antigravity 本地存储目录")
    probe.add_argument("--cursor-home", help="可选：覆盖 Cursor 用户目录")
    probe.add_argument("--cursor-cli-home", help="可选：覆盖 Cursor ~/.cursor transcript 目录")
    probe.add_argument("--max-sessions", type=int, default=200, help="可选：最多列出会话数（默认 200）")
    probe.add_argument(
        "--claude-home", help="可选：覆盖 Claude Code 本地存储目录（CLAUDE_CONFIG_DIR）"
    )
    probe.add_argument("--claude-bin", help="可选：Claude Code CLI 路径（默认 CLAUDE_BIN/PATH）")
    probe.add_argument("--out", help="claude：探针证据目录（默认 claude-probe）")
    probe.add_argument("--json", action="store_true", help="只输出 JSON")
    probe.set_defaults(func=cmd_probe)

    probe_zstd = sub.add_parser("probe-zstd", help="只读探测 zstd 后端与样本解压")
    probe_zstd.add_argument("--sample", help="可选：.jsonl.zst 样本文件")
    probe_zstd.add_argument(
        "--zstd", help="外部 zstd 路径（默认 AGENTTRANSFER_ZSTD/ZSTD_BIN/ZSTD/PATH）"
    )
    probe_zstd.add_argument("--out", help="可选：把 JSON 结果写入文件")
    probe_zstd.set_defaults(func=cmd_probe_zstd)

    probe_rollout = sub.add_parser("probe-rollout", help="只读探测 Codex rollout（含压缩）")
    probe_rollout.add_argument("--rollout", help=".jsonl 或 .jsonl.zst 路径；配合 --session 可省略")
    probe_rollout.add_argument("--session", help="可选：用 SQLite 会话元数据检查权威性")
    probe_rollout.add_argument("--codex-home", help="可选：覆盖 Codex 本地存储目录")
    probe_rollout.add_argument("--zstd", help="外部 zstd 路径")
    probe_rollout.add_argument("--out", help="可选：把 JSON 结果写入文件")
    probe_rollout.set_defaults(func=cmd_probe_rollout)

    extract_drafts = sub.add_parser(
        "extract-drafts", help="从已有 Codex Passport + rollout 提取草稿 sidecar"
    )
    extract_drafts.add_argument("--passport", required=True)
    extract_drafts.add_argument("--rollout", help="可选：覆盖 rollout 路径")
    extract_drafts.add_argument("--zstd", help="外部 zstd 路径")
    extract_drafts.add_argument(
        "--out", help="sidecar 目录（默认 <passport>.extraction）"
    )
    extract_drafts.set_defaults(func=cmd_extract_drafts)

    inspect = sub.add_parser("inspect", help="只读查看身份、保真度与缺失字段")
    inspect.add_argument("--passport", required=True)
    inspect.add_argument("--json", action="store_true", help="只输出 JSON")
    inspect.set_defaults(func=cmd_inspect)

    attach = sub.add_parser(
        "attach",
        help="转移到 generic、TRAE/Claude 隔离工作区，或实验性 Codex 新线程",
    )
    attach.add_argument("--passport", required=True)
    attach.add_argument("--target", required=True, choices=list(ATTACH_TARGETS))
    attach.add_argument("--out", help="generic：输出目录；codex_thread：可选报告目录")
    attach.add_argument("--repo", help="trae_workspace / codex_thread：目标工作目录")
    attach.add_argument(
        "--workspace-root",
        help="trae_workspace / claude_workspace：隔离工作区根目录（必须在仓库外）",
    )
    attach.add_argument(
        "--open",
        action="store_true",
        help="trae_workspace：恢复后只打开工作区，不创建聊天会话",
    )
    attach.add_argument(
        "--accept-git-snapshot",
        action="store_true",
        help="trae_workspace：快照 HEAD 与会话不一致时，显式接受并应用捕获快照",
    )
    attach.add_argument("--codex-bin", help="codex_thread：codex.exe 路径")
    attach.add_argument("--codex-home", help="codex_thread：可选 Codex 本地存储目录")
    attach.add_argument(
        "--claude-bin", help="claude_workspace：Claude Code CLI 路径（用于验证 MCP 配置面）"
    )
    attach.add_argument("--cursor-bin", help="cursor_workspace：Cursor 可执行文件路径")
    attach.add_argument("--antigravity-bin", help="antigravity_workspace：Antigravity 可执行文件路径")
    attach.add_argument(
        "--dry-run",
        action="store_true",
        help="codex_thread：只构建并校验注入计划，不启动 app-server、不创建线程",
    )
    attach.add_argument("--target-model", help="可选：目标宿主模型名，用于 same_model 判定")
    attach.add_argument("--target-model-provider", help="可选：目标宿主模型提供方")
    attach.add_argument(
        "--context-mode",
        choices=["basic", "smart"],
        default="basic",
        help="启动上下文筛选模式：basic 本地规则（默认）/ smart 可选模型二次筛选（需授权）",
    )
    attach.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="目标启动载荷预算（默认 8000；按实际交付文本计量，余量系数 1.25 只加一次）",
    )
    attach.add_argument("--plan-sha256", help="已预览确认的上下文计划指纹；输入变化会要求重新预览")
    attach.add_argument("--pinned-id", action="append", default=[], help="必选消息/片段 ID（可重复）")
    attach.add_argument("--excluded-id", action="append", default=[], help="仅归档不加载的消息/片段 ID（可重复）")
    attach.add_argument("--context-options", help="可选：context_options JSON 文件路径（高级/模型配置）")
    attach.add_argument("--arm-trae-hooks", action="store_true", help="trae_workspace：发布完成后待命一次性 SessionStart 短提示 Hook")
    attach.add_argument("--trae-hooks-db", help="可选：TRAE Hooks 数据库路径")
    attach.add_argument("--json", action="store_true", help="只输出 JSON")
    attach.set_defaults(func=cmd_attach)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except dj.DetachJobError as exc:
        error = {"code": exc.code, "message": exc.message}
        if exc.detail:
            error["detail"] = exc.detail
        if exc.details:
            error["details"] = exc.details
        _emit_error(error, getattr(args, "json", False))
        return 2
    except AttachError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if exc.details:
            error["details"] = exc.details
        _emit_error(error, getattr(args, "json", False))
        return 2
    except SourceError as exc:
        error = {"code": exc.code, "message": str(exc)}
        if exc.details:
            error["details"] = exc.details
        _emit_error(error, getattr(args, "json", False))
        return 2
    except pc.PassportError as exc:
        _emit_error({"code": "passport_error", "message": str(exc)}, getattr(args, "json", False))
        return 2
    except OSError as exc:
        _emit_error({"code": "io_error", "message": str(exc)}, getattr(args, "json", False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
