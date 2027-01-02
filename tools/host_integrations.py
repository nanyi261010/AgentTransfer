"""Host integration config writers.

Only file-backed, workspace-scoped config is managed here. The first supported
host is TRAE, whose workbench accepts `.trae/mcp.json`. The writer merges into
an existing file, backs it up before changing it, and records ownership in a
sidecar so removal never deletes an unrelated MCP server.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402

TRAE_MCP_PATH = Path(".trae") / "mcp.json"
TRAE_SIDECAR_PATH = Path(".trae") / "agenttransfer-mcp.json"
TRAE_SERVER_NAME = "agenttransfer-passport"


class HostIntegrationError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _default_command(passport: Path) -> tuple[str, list[str]]:
    if getattr(sys, "frozen", False):
        return sys.executable, ["--mcp", "--passport", str(passport)]
    return sys.executable, [str(TOOLS / "passport_mcp.py"), "--passport", str(passport)]


def _entry(
    passport: Path,
    command: str | None,
    args: list[str] | None,
    passport_id: str | None = None,
) -> dict:
    auto_args = args is None
    if command is None:
        command, default_args = _default_command(passport)
        if auto_args:
            args = default_args
    if args is None:
        args = ["--passport", str(passport)]
    args = [str(value) for value in args]
    if passport_id and auto_args:
        args = [*args, "--passport-id", str(passport_id)]
    return {"command": str(command), "args": args}


def _command_exists(command: str) -> bool:
    if not command:
        return False
    if any(sep in command for sep in ("/", "\\")):
        return Path(command).is_file()
    return shutil.which(command) is not None


def verify_mcp_entry(entry: dict, timeout: float = 15.0) -> dict:
    """Start the configured command with --check and parse its JSON verdict."""
    command = str(entry.get("command") or "")
    args = [str(value) for value in entry.get("args") or []]
    if not command:
        return {"status": "unavailable", "reason": "command_empty"}
    if not _command_exists(command):
        return {
            "status": "unavailable",
            "reason": "command_not_found",
            "command": command,
        }
    try:
        proc = subprocess.run(
            [command, *args, "--check"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"status": "failed", "reason": "timeout", "command": command}
    except OSError as exc:
        return {
            "status": "failed",
            "reason": "spawn_failed",
            "command": command,
            "error": str(exc),
        }
    payload = None
    for line in reversed((proc.stdout or "").splitlines()):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        break
    ok = proc.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True
    return {
        "status": "ok" if ok else "failed",
        "command": command,
        "exit_code": proc.returncode,
        "result": payload,
        "stderr": ((proc.stderr or "").strip()[-2000:] or None),
    }


def _manifest_passport_id(passport: Path) -> str | None:
    try:
        manifest = pc.read_json(Path(passport) / "manifest.json")
    except (OSError, pc.PassportError):
        return None
    value = manifest.get("passport_id")
    if isinstance(value, str) and value.strip():
        return value
    return None


def _entry_from_sidecar(sidecar: dict) -> dict | None:
    command = sidecar.get("command")
    args = sidecar.get("args")
    if isinstance(command, str) and isinstance(args, list):
        return {"command": command, "args": [str(value) for value in args]}
    return None


def _entry_shape_error(entry) -> str | None:
    """Structure check only; never runs the configured command."""
    if not isinstance(entry, dict):
        return "entry_not_object"
    command = entry.get("command")
    args = entry.get("args")
    if not isinstance(command, str) or not command.strip():
        return "command_invalid"
    if args is not None and (
        not isinstance(args, list) or any(not isinstance(value, str) for value in args)
    ):
        return "args_invalid"
    return None


def _not_run(reason: str) -> dict:
    return {"status": "not_run", "reason": reason}


def _load_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HostIntegrationError(
            "mcp_config_invalid",
            f"MCP 配置无法解析，未做任何写入: {path}",
            {"path": str(path), "error": str(exc)},
        ) from exc
    if not isinstance(value, dict):
        raise HostIntegrationError(
            "mcp_config_invalid",
            f"MCP 配置顶层必须是对象，未做任何写入: {path}",
            {"path": str(path)},
        )
    return value


def _backup(path: Path) -> str | None:
    if not path.is_file():
        return None
    backup = path.with_name(path.name + f".agenttransfer-backup-{time.time_ns()}")
    try:
        shutil.copy2(path, backup)
        return str(backup)
    except OSError as exc:
        raise HostIntegrationError(
            "mcp_backup_failed",
            f"无法备份现有 MCP 配置: {path}",
            {"path": str(path), "error": str(exc)},
        ) from exc


def configure_trae_mcp(
    workspace: Path,
    passport: Path,
    *,
    command: str | None = None,
    args: list[str] | None = None,
    passport_id: str | None = None,
    run_check: bool = False,
) -> dict:
    """Merge the Passport MCP server into <workspace>/.trae/mcp.json."""
    workspace = Path(workspace).resolve()
    passport = Path(passport).resolve()
    if not workspace.is_dir():
        raise HostIntegrationError(
            "workspace_missing",
            "目标工作区不存在，未写 MCP 配置。",
            {"workspace": str(workspace)},
        )
    if not passport.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未写 MCP 配置。",
            {"passport": str(passport)},
        )

    trae_dir = workspace / ".trae"
    mcp_path = workspace / TRAE_MCP_PATH
    sidecar_path = workspace / TRAE_SIDECAR_PATH
    entry = _entry(passport, command, args, passport_id)

    document: dict = {}
    if mcp_path.is_file():
        document = _load_json(mcp_path)
    servers = document.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise HostIntegrationError(
            "mcp_config_invalid",
            "mcpServers 必须是对象，未做任何写入。",
            {"path": str(mcp_path)},
        )

    managed: set[str] = set()
    if sidecar_path.is_file():
        sidecar = _load_json(sidecar_path)
        configured = sidecar.get("servers")
        if isinstance(configured, list):
            managed = {str(value) for value in configured}
        managed.add(TRAE_SERVER_NAME)

    existing = servers.get(TRAE_SERVER_NAME)
    if existing is not None and TRAE_SERVER_NAME not in managed and existing != entry:
        raise HostIntegrationError(
            "mcp_entry_exists",
            f"已有同名 MCP 配置且不是本工具写入: {TRAE_SERVER_NAME}",
            {"path": str(mcp_path)},
        )
    if existing is not None and not isinstance(existing, dict):
        raise HostIntegrationError(
            "mcp_entry_invalid",
            f"同名 MCP 配置不是对象: {TRAE_SERVER_NAME}",
            {"path": str(mcp_path)},
        )

    changed = existing != entry
    backup = None
    if changed:
        trae_dir.mkdir(parents=True, exist_ok=True)
        backup = _backup(mcp_path)
        servers[TRAE_SERVER_NAME] = entry
        document["mcpServers"] = servers
        pc.write_json_atomic(mcp_path, document)
    elif not mcp_path.is_file():
        trae_dir.mkdir(parents=True, exist_ok=True)
        servers[TRAE_SERVER_NAME] = entry
        document["mcpServers"] = servers
        pc.write_json_atomic(mcp_path, document)

    sidecar_document = {
        "version": 1,
        "servers": [TRAE_SERVER_NAME],
        "mcp_config": str(TRAE_MCP_PATH).replace("\\", "/"),
        "passport": str(passport),
        "passport_id": passport_id,
        "command": entry["command"],
        "args": entry["args"],
        "configured_at": pc.now_iso(),
    }
    pc.write_json_atomic(sidecar_path, sidecar_document)
    return {
        "status": "configured" if changed or existing is None else "unchanged",
        "host": "trae_workspace",
        "server": TRAE_SERVER_NAME,
        "mcp_config": str(mcp_path),
        "sidecar": str(sidecar_path),
        "passport": str(passport),
        "passport_id": passport_id,
        "command": entry["command"],
        "args": entry["args"],
        "backup": backup,
        "check": verify_mcp_entry(entry) if run_check else _not_run("structure_only"),
    }


def inspect_trae_mcp(workspace: Path, *, run_check: bool = False) -> dict:
    """Report whether the workspace MCP entry still points at a usable Passport.

    Default is structure-only. ``--check`` is executed only when ``run_check`` is
    explicitly requested AND the entry exactly matches the sidecar entry written
    by this tool; unmanaged or modified entries are never executed.
    """
    workspace = Path(workspace).resolve()
    mcp_path = workspace / TRAE_MCP_PATH
    sidecar_path = workspace / TRAE_SIDECAR_PATH
    result = {
        "status": "not_configured",
        "host": "trae_workspace",
        "server": TRAE_SERVER_NAME,
        "workspace": str(workspace),
        "mcp_config": str(mcp_path),
        "sidecar": str(sidecar_path),
        "entry": None,
        "expected": None,
        "passport": None,
        "passport_id": None,
        "passport_exists": None,
        "command": None,
        "command_exists": None,
        "owned": False,
        "check_ran": False,
        "stale": [],
        "check": None,
        "error": None,
    }
    sidecar = None
    if sidecar_path.is_file():
        try:
            sidecar = _load_json(sidecar_path)
        except HostIntegrationError as exc:
            result["status"] = "invalid_sidecar"
            result["error"] = {"code": exc.code, "message": str(exc)}
            return result
    if mcp_path.is_file():
        try:
            document = _load_json(mcp_path)
        except HostIntegrationError as exc:
            result["status"] = "invalid_config"
            result["error"] = {"code": exc.code, "message": str(exc)}
            return result
        servers = document.get("mcpServers")
        if servers is not None and not isinstance(servers, dict):
            result["status"] = "invalid_config"
            result["error"] = {
                "code": "mcp_config_invalid",
                "message": "mcpServers 必须是对象。",
            }
            return result
        if isinstance(servers, dict) and TRAE_SERVER_NAME in servers:
            result["entry"] = servers[TRAE_SERVER_NAME]
    if sidecar is None:
        entry = result["entry"]
        if entry is None:
            return result
        shape_error = _entry_shape_error(entry)
        result["command"] = entry.get("command") if isinstance(entry, dict) else None
        result["command_exists"] = _command_exists(str(result["command"] or ""))
        if shape_error:
            result["status"] = "invalid_entry"
            result["error"] = {
                "code": "mcp_entry_invalid",
                "message": f"同名 MCP 配置结构无效: {shape_error}",
            }
            result["check"] = _not_run("invalid_entry")
            return result
        result["status"] = "unmanaged_entry"
        result["check"] = _not_run("unmanaged_entry")
        return result

    result["passport"] = sidecar.get("passport")
    result["passport_id"] = sidecar.get("passport_id")
    result["expected"] = _entry_from_sidecar(sidecar)
    result["command"] = sidecar.get("command")
    result["command_exists"] = _command_exists(str(sidecar.get("command") or ""))
    passport_path = Path(str(sidecar.get("passport") or ""))
    result["passport_exists"] = passport_path.is_dir()
    if result["entry"] is None:
        result["status"] = "missing_entry"
        result["stale"] = ["entry_missing"]
        result["check"] = _not_run("entry_missing")
        return result
    shape_error = _entry_shape_error(result["entry"])
    if shape_error:
        result["status"] = "invalid_entry"
        result["error"] = {
            "code": "mcp_entry_invalid",
            "message": f"同名 MCP 配置结构无效: {shape_error}",
        }
        result["check"] = _not_run("invalid_entry")
        return result

    owned = result["expected"] is not None and result["entry"] == result["expected"]
    result["owned"] = owned
    stale = []
    if result["expected"] is not None and not owned:
        stale.append("entry_mismatch")
    if not result["passport_exists"]:
        stale.append("passport_missing")
    if not result["command_exists"]:
        stale.append("command_missing")
    entry_args = [str(value) for value in result["entry"].get("args") or []]
    if "--passport-id" not in entry_args and (
        result["passport_id"] or _manifest_passport_id(passport_path)
    ):
        stale.append("passport_id_missing")
    if run_check and owned:
        result["check"] = verify_mcp_entry(result["entry"])
        result["check_ran"] = result["check"].get("status") != "not_run"
        if result["check"]["status"] == "failed":
            stale.append("check_failed")
    elif run_check:
        result["check"] = _not_run(
            "entry_mismatch" if result["expected"] is not None else "entry_not_owned"
        )
    else:
        result["check"] = _not_run("structure_only")
    result["stale"] = stale
    result["status"] = "stale" if stale else "ok"
    return result


def repair_trae_mcp(
    workspace: Path,
    passport: Path | None = None,
    *,
    command: str | None = None,
    run_check: bool = False,
) -> dict:
    """Rewrite the managed entry; only the own entry may run --check."""
    workspace = Path(workspace).resolve()
    before = inspect_trae_mcp(workspace, run_check=run_check)
    target_value = passport if passport is not None else before.get("passport")
    if not target_value:
        raise HostIntegrationError(
            "passport_missing",
            "没有可修复的 Passport 路径，请先在应用里重新选择 Passport。",
            {"workspace": str(workspace)},
        )
    target = Path(target_value).resolve()
    if not target.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未修改 MCP 配置。",
            {"passport": str(target)},
        )
    passport_id = _manifest_passport_id(target) or before.get("passport_id")
    configure = configure_trae_mcp(
        workspace,
        target,
        command=command,
        passport_id=passport_id,
        run_check=run_check,
    )
    after = inspect_trae_mcp(workspace, run_check=run_check)
    warnings = []
    if not passport_id:
        warnings.append("passport_id_unavailable")
    if after["status"] != "ok":
        warnings.append("mcp_repair_incomplete")
    return {
        "status": configure["status"],
        "workspace": str(workspace),
        "passport": str(target),
        "passport_id": passport_id,
        "run_check": run_check,
        "before": before,
        "configure": configure,
        "after": after,
        "warnings": warnings,
    }


def remove_trae_mcp(workspace: Path) -> dict:
    """Remove only the server recorded in the sidecar; preserve all others."""
    workspace = Path(workspace).resolve()
    mcp_path = workspace / TRAE_MCP_PATH
    sidecar_path = workspace / TRAE_SIDECAR_PATH
    if not sidecar_path.is_file():
        return {"status": "not_configured", "mcp_config": str(mcp_path)}
    sidecar = _load_json(sidecar_path)
    configured = sidecar.get("servers")
    managed = {str(value) for value in configured} if isinstance(configured, list) else {TRAE_SERVER_NAME}
    managed.add(TRAE_SERVER_NAME)
    if not mcp_path.is_file():
        sidecar_path.unlink(missing_ok=True)
        return {"status": "config_missing", "mcp_config": str(mcp_path)}
    document = _load_json(mcp_path)
    servers = document.get("mcpServers")
    if not isinstance(servers, dict):
        raise HostIntegrationError(
            "mcp_config_invalid",
            "mcpServers 不是对象，未删除任何内容。",
            {"path": str(mcp_path)},
        )
    removed = []
    for name in managed:
        if name in servers:
            del servers[name]
            removed.append(name)
    backup = None
    if removed:
        backup = _backup(mcp_path)
        if servers:
            document["mcpServers"] = servers
            pc.write_json_atomic(mcp_path, document)
        else:
            mcp_path.unlink(missing_ok=True)
    sidecar_path.unlink(missing_ok=True)
    return {
        "status": "removed" if removed else "not_found",
        "removed": removed,
        "mcp_config": str(mcp_path),
        "backup": backup,
    }


# ---------------------------------------------------------------------------
# Phase 31: shared workspace/config MCP helpers for Cursor and Antigravity
# ---------------------------------------------------------------------------

CURSOR_MCP_PATH = Path(".cursor") / "mcp.json"
CURSOR_SIDECAR_PATH = Path(".cursor") / "agenttransfer-mcp.json"
CURSOR_SERVER_NAME = "agenttransfer-passport"

ANTIGRAVITY_WORKSPACE_MCP_PATH = Path(".agents") / "agenttransfer-mcp.json"
ANTIGRAVITY_WORKSPACE_SIDECAR_PATH = Path(".agents") / "agenttransfer-mcp.sidecar.json"
ANTIGRAVITY_SERVER_NAME = "agenttransfer-passport"
ANTIGRAVITY_GLOBAL_SIDECAR_NAME = "agenttransfer-mcp.json"


def _backup_into(path: Path, backup_dir: Path | None) -> str | None:
    backup = _backup(path)
    if backup and backup_dir is not None:
        try:
            target_dir = Path(backup_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target_dir / Path(backup).name)
        except OSError:
            pass
    return backup


def _configure_managed_mcp(
    *,
    container: Path,
    mcp_path: Path,
    sidecar_path: Path,
    server_name: str,
    host: str,
    config_rel: str,
    passport: Path,
    command: str | None,
    args: list[str] | None,
    passport_id: str | None,
    run_check: bool,
    backup_dir: Path | None = None,
    require_container: bool = True,
) -> dict:
    container = Path(container).resolve()
    if require_container and not container.is_dir():
        raise HostIntegrationError(
            "workspace_missing",
            "目标目录不存在，未写 MCP 配置。",
            {"workspace": str(container)},
        )
    passport = Path(passport).resolve()
    if not passport.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未写 MCP 配置。",
            {"passport": str(passport)},
        )
    mcp_path = Path(mcp_path)
    sidecar_path = Path(sidecar_path)
    effective_passport_id = passport_id or _manifest_passport_id(passport)
    entry = _entry(passport, command, args, effective_passport_id)
    document: dict = {}
    if mcp_path.is_file():
        document = _load_json(mcp_path)
    servers = document.get("mcpServers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise HostIntegrationError(
            "mcp_config_invalid",
            "mcpServers 必须是对象，未做任何写入。",
            {"path": str(mcp_path)},
        )
    managed: set[str] = set()
    if sidecar_path.is_file():
        sidecar = _load_json(sidecar_path)
        configured = sidecar.get("servers")
        if isinstance(configured, list):
            managed = {str(value) for value in configured}
        managed.add(server_name)
    existing = servers.get(server_name)
    if existing is not None and server_name not in managed and existing != entry:
        raise HostIntegrationError(
            "mcp_entry_exists",
            f"已有同名 MCP 配置且不是本工具写入: {server_name}",
            {"path": str(mcp_path)},
        )
    if existing is not None and not isinstance(existing, dict):
        raise HostIntegrationError(
            "mcp_entry_invalid",
            f"同名 MCP 配置不是对象: {server_name}",
            {"path": str(mcp_path)},
        )
    changed = existing != entry
    backup = None
    if changed or not mcp_path.is_file():
        mcp_path.parent.mkdir(parents=True, exist_ok=True)
        if mcp_path.is_file():
            backup = _backup_into(mcp_path, backup_dir)
        servers[server_name] = entry
        document["mcpServers"] = servers
        pc.write_json_atomic(mcp_path, document)
    sidecar_document = {
        "version": 1,
        "servers": [server_name],
        "mcp_config": config_rel,
        "passport": str(passport),
        "passport_id": effective_passport_id,
        "command": entry["command"],
        "args": entry["args"],
        "configured_at": pc.now_iso(),
    }
    sidecar_path.parent.mkdir(parents=True, exist_ok=True)
    pc.write_json_atomic(sidecar_path, sidecar_document)
    return {
        "status": "configured" if changed or existing is None else "unchanged",
        "host": host,
        "server": server_name,
        "mcp_config": str(mcp_path),
        "sidecar": str(sidecar_path),
        "passport": str(passport),
        "passport_id": effective_passport_id,
        "command": entry["command"],
        "args": entry["args"],
        "backup": backup,
        "check": verify_mcp_entry(entry) if run_check else _not_run("structure_only"),
    }


def _inspect_managed_mcp(
    *,
    mcp_path: Path,
    sidecar_path: Path,
    server_name: str,
    host: str,
    workspace: Path,
    run_check: bool = False,
) -> dict:
    mcp_path = Path(mcp_path)
    sidecar_path = Path(sidecar_path)
    result = {
        "status": "not_configured",
        "host": host,
        "server": server_name,
        "workspace": str(workspace),
        "mcp_config": str(mcp_path),
        "sidecar": str(sidecar_path),
        "entry": None,
        "expected": None,
        "passport": None,
        "passport_id": None,
        "passport_exists": None,
        "command": None,
        "command_exists": None,
        "owned": False,
        "check_ran": False,
        "stale": [],
        "check": None,
        "error": None,
    }
    sidecar = None
    if sidecar_path.is_file():
        try:
            sidecar = _load_json(sidecar_path)
        except HostIntegrationError as exc:
            result["status"] = "invalid_sidecar"
            result["error"] = {"code": exc.code, "message": str(exc)}
            return result
    if mcp_path.is_file():
        try:
            document = _load_json(mcp_path)
        except HostIntegrationError as exc:
            result["status"] = "invalid_config"
            result["error"] = {"code": exc.code, "message": str(exc)}
            return result
        servers = document.get("mcpServers")
        if servers is not None and not isinstance(servers, dict):
            result["status"] = "invalid_config"
            result["error"] = {
                "code": "mcp_config_invalid",
                "message": "mcpServers 必须是对象。",
            }
            return result
        if isinstance(servers, dict) and server_name in servers:
            result["entry"] = servers[server_name]
    if sidecar is None:
        entry = result["entry"]
        if entry is None:
            return result
        shape_error = _entry_shape_error(entry)
        result["command"] = entry.get("command") if isinstance(entry, dict) else None
        result["command_exists"] = _command_exists(str(result["command"] or ""))
        if shape_error:
            result["status"] = "invalid_entry"
            result["error"] = {
                "code": "mcp_entry_invalid",
                "message": f"同名 MCP 配置结构无效: {shape_error}",
            }
            result["check"] = _not_run("invalid_entry")
            return result
        result["status"] = "unmanaged_entry"
        result["check"] = _not_run("unmanaged_entry")
        return result
    result["passport"] = sidecar.get("passport")
    result["passport_id"] = sidecar.get("passport_id")
    result["expected"] = _entry_from_sidecar(sidecar)
    result["command"] = sidecar.get("command")
    result["command_exists"] = _command_exists(str(sidecar.get("command") or ""))
    passport_path = Path(str(sidecar.get("passport") or ""))
    result["passport_exists"] = passport_path.is_dir()
    if result["entry"] is None:
        result["status"] = "missing_entry"
        result["stale"] = ["entry_missing"]
        result["check"] = _not_run("entry_missing")
        return result
    shape_error = _entry_shape_error(result["entry"])
    if shape_error:
        result["status"] = "invalid_entry"
        result["error"] = {
            "code": "mcp_entry_invalid",
            "message": f"同名 MCP 配置结构无效: {shape_error}",
        }
        result["check"] = _not_run("invalid_entry")
        return result
    owned = result["expected"] is not None and result["entry"] == result["expected"]
    result["owned"] = owned
    stale = []
    if result["expected"] is not None and not owned:
        stale.append("entry_mismatch")
    if not result["passport_exists"]:
        stale.append("passport_missing")
    if not result["command_exists"]:
        stale.append("command_missing")
    entry_args = [str(value) for value in result["entry"].get("args") or []]
    if "--passport-id" not in entry_args and (
        result["passport_id"] or _manifest_passport_id(passport_path)
    ):
        stale.append("passport_id_missing")
    if run_check and owned:
        result["check"] = verify_mcp_entry(result["entry"])
        result["check_ran"] = result["check"].get("status") != "not_run"
        if result["check"]["status"] == "failed":
            stale.append("check_failed")
    elif run_check:
        result["check"] = _not_run(
            "entry_mismatch" if result["expected"] is not None else "entry_not_owned"
        )
    else:
        result["check"] = _not_run("structure_only")
    result["stale"] = stale
    result["status"] = "stale" if stale else "ok"
    return result


def _remove_managed_mcp(
    *,
    mcp_path: Path,
    sidecar_path: Path,
    server_name: str,
    backup_dir: Path | None = None,
) -> dict:
    mcp_path = Path(mcp_path)
    sidecar_path = Path(sidecar_path)
    if not sidecar_path.is_file():
        return {"status": "not_configured", "mcp_config": str(mcp_path)}
    sidecar = _load_json(sidecar_path)
    configured = sidecar.get("servers")
    managed = {str(value) for value in configured} if isinstance(configured, list) else {server_name}
    managed.add(server_name)
    if not mcp_path.is_file():
        sidecar_path.unlink(missing_ok=True)
        return {"status": "config_missing", "mcp_config": str(mcp_path)}
    document = _load_json(mcp_path)
    servers = document.get("mcpServers")
    if not isinstance(servers, dict):
        raise HostIntegrationError(
            "mcp_config_invalid",
            "mcpServers 不是对象，未删除任何内容。",
            {"path": str(mcp_path)},
        )
    removed = []
    for name in managed:
        if name in servers:
            del servers[name]
            removed.append(name)
    backup = None
    if removed:
        backup = _backup_into(mcp_path, backup_dir)
        if servers:
            document["mcpServers"] = servers
            pc.write_json_atomic(mcp_path, document)
        else:
            mcp_path.unlink(missing_ok=True)
    sidecar_path.unlink(missing_ok=True)
    return {
        "status": "removed" if removed else "not_found",
        "removed": removed,
        "mcp_config": str(mcp_path),
        "backup": backup,
    }


def configure_cursor_mcp(
    workspace: Path,
    passport: Path,
    *,
    command: str | None = None,
    args: list[str] | None = None,
    passport_id: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    """Merge the Passport MCP server into <workspace>/.cursor/mcp.json safely."""
    workspace = Path(workspace).resolve()
    return _configure_managed_mcp(
        container=workspace,
        mcp_path=workspace / CURSOR_MCP_PATH,
        sidecar_path=workspace / CURSOR_SIDECAR_PATH,
        server_name=CURSOR_SERVER_NAME,
        host="cursor_workspace",
        config_rel=CURSOR_MCP_PATH.as_posix(),
        passport=Path(passport),
        command=command,
        args=args,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )


def inspect_cursor_mcp(workspace: Path, *, run_check: bool = False) -> dict:
    workspace = Path(workspace).resolve()
    return _inspect_managed_mcp(
        mcp_path=workspace / CURSOR_MCP_PATH,
        sidecar_path=workspace / CURSOR_SIDECAR_PATH,
        server_name=CURSOR_SERVER_NAME,
        host="cursor_workspace",
        workspace=workspace,
        run_check=run_check,
    )


def repair_cursor_mcp(
    workspace: Path,
    passport: Path | None = None,
    *,
    command: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    workspace = Path(workspace).resolve()
    before = inspect_cursor_mcp(workspace, run_check=run_check)
    target_value = passport if passport is not None else before.get("passport")
    if not target_value:
        raise HostIntegrationError(
            "passport_missing",
            "没有可修复的 Passport 路径，请先重新选择 Passport。",
            {"workspace": str(workspace)},
        )
    target = Path(target_value).resolve()
    if not target.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未修改 MCP 配置。",
            {"passport": str(target)},
        )
    passport_id = _manifest_passport_id(target) or before.get("passport_id")
    configure = configure_cursor_mcp(
        workspace,
        target,
        command=command,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=backup_dir,
    )
    after = inspect_cursor_mcp(workspace, run_check=run_check)
    warnings = []
    if not passport_id:
        warnings.append("passport_id_unavailable")
    if after["status"] != "ok":
        warnings.append("mcp_repair_incomplete")
    return {
        "status": configure["status"],
        "workspace": str(workspace),
        "passport": str(target),
        "passport_id": passport_id,
        "run_check": run_check,
        "before": before,
        "configure": configure,
        "after": after,
        "warnings": warnings,
    }


def remove_cursor_mcp(workspace: Path, *, backup_dir: Path | str | None = None) -> dict:
    workspace = Path(workspace).resolve()
    return _remove_managed_mcp(
        mcp_path=workspace / CURSOR_MCP_PATH,
        sidecar_path=workspace / CURSOR_SIDECAR_PATH,
        server_name=CURSOR_SERVER_NAME,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )


def configure_antigravity_workspace_mcp(
    workspace: Path,
    passport: Path,
    *,
    command: str | None = None,
    args: list[str] | None = None,
    passport_id: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    """Write workspace-scoped Antigravity MCP fragment + ownership sidecar."""
    workspace = Path(workspace).resolve()
    return _configure_managed_mcp(
        container=workspace,
        mcp_path=workspace / ANTIGRAVITY_WORKSPACE_MCP_PATH,
        sidecar_path=workspace / ANTIGRAVITY_WORKSPACE_SIDECAR_PATH,
        server_name=ANTIGRAVITY_SERVER_NAME,
        host="antigravity_workspace",
        config_rel=ANTIGRAVITY_WORKSPACE_MCP_PATH.as_posix(),
        passport=Path(passport),
        command=command,
        args=args,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )


def inspect_antigravity_workspace_mcp(workspace: Path, *, run_check: bool = False) -> dict:
    workspace = Path(workspace).resolve()
    return _inspect_managed_mcp(
        mcp_path=workspace / ANTIGRAVITY_WORKSPACE_MCP_PATH,
        sidecar_path=workspace / ANTIGRAVITY_WORKSPACE_SIDECAR_PATH,
        server_name=ANTIGRAVITY_SERVER_NAME,
        host="antigravity_workspace",
        workspace=workspace,
        run_check=run_check,
    )


def repair_antigravity_workspace_mcp(
    workspace: Path,
    passport: Path | None = None,
    *,
    command: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    workspace = Path(workspace).resolve()
    before = inspect_antigravity_workspace_mcp(workspace, run_check=run_check)
    target_value = passport if passport is not None else before.get("passport")
    if not target_value:
        raise HostIntegrationError(
            "passport_missing",
            "没有可修复的 Passport 路径，请先重新选择 Passport。",
            {"workspace": str(workspace)},
        )
    target = Path(target_value).resolve()
    if not target.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未修改 MCP 配置。",
            {"passport": str(target)},
        )
    passport_id = _manifest_passport_id(target) or before.get("passport_id")
    configure = configure_antigravity_workspace_mcp(
        workspace,
        target,
        command=command,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=backup_dir,
    )
    after = inspect_antigravity_workspace_mcp(workspace, run_check=run_check)
    warnings = []
    if not passport_id:
        warnings.append("passport_id_unavailable")
    if after["status"] != "ok":
        warnings.append("mcp_repair_incomplete")
    return {
        "status": configure["status"],
        "workspace": str(workspace),
        "passport": str(target),
        "passport_id": passport_id,
        "run_check": run_check,
        "before": before,
        "configure": configure,
        "after": after,
        "warnings": warnings,
    }


def remove_antigravity_workspace_mcp(
    workspace: Path, *, backup_dir: Path | str | None = None
) -> dict:
    workspace = Path(workspace).resolve()
    return _remove_managed_mcp(
        mcp_path=workspace / ANTIGRAVITY_WORKSPACE_MCP_PATH,
        sidecar_path=workspace / ANTIGRAVITY_WORKSPACE_SIDECAR_PATH,
        server_name=ANTIGRAVITY_SERVER_NAME,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )


def _antigravity_global_paths(
    config_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
) -> tuple[Path, Path]:
    if config_path is not None:
        mcp_path = Path(config_path).expanduser()
    elif config_dir is not None:
        mcp_path = Path(config_dir).expanduser() / "mcp_config.json"
    elif home is not None:
        mcp_path = Path(home).expanduser() / ".gemini" / "config" / "mcp_config.json"
    else:
        mcp_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
    sidecar_path = mcp_path.with_name(ANTIGRAVITY_GLOBAL_SIDECAR_NAME)
    return mcp_path, sidecar_path


def configure_antigravity_global_mcp(
    passport: Path,
    *,
    config_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    command: str | None = None,
    args: list[str] | None = None,
    passport_id: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    """Safely merge the server into ~/.gemini/config/mcp_config.json (or explicit path).

    Backs up as mcp_config.json.agenttransfer-backup-*, preserves all other
    mcpServers, and never overwrites an identically named unmanaged entry.
    """
    mcp_path, sidecar_path = _antigravity_global_paths(config_path, config_dir, home)
    config_dir_resolved = mcp_path.parent
    result = _configure_managed_mcp(
        container=config_dir_resolved,
        require_container=False,
        mcp_path=mcp_path,
        sidecar_path=sidecar_path,
        server_name=ANTIGRAVITY_SERVER_NAME,
        host="antigravity_global",
        config_rel="mcp_config.json",
        passport=Path(passport),
        command=command,
        args=args,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )
    return result


def inspect_antigravity_global_mcp(
    *,
    config_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    run_check: bool = False,
) -> dict:
    mcp_path, sidecar_path = _antigravity_global_paths(config_path, config_dir, home)
    return _inspect_managed_mcp(
        mcp_path=mcp_path,
        sidecar_path=sidecar_path,
        server_name=ANTIGRAVITY_SERVER_NAME,
        host="antigravity_global",
        workspace=mcp_path.parent,
        run_check=run_check,
    )


def repair_antigravity_global_mcp(
    passport: Path | None = None,
    *,
    config_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    command: str | None = None,
    run_check: bool = False,
    backup_dir: Path | str | None = None,
) -> dict:
    mcp_path, _sidecar = _antigravity_global_paths(config_path, config_dir, home)
    before = inspect_antigravity_global_mcp(
        config_path=config_path, config_dir=config_dir, home=home, run_check=run_check
    )
    target_value = passport if passport is not None else before.get("passport")
    if not target_value:
        raise HostIntegrationError(
            "passport_missing",
            "没有可修复的 Passport 路径，请先重新选择 Passport。",
            {"mcp_config": str(mcp_path)},
        )
    target = Path(target_value).resolve()
    if not target.is_dir():
        raise HostIntegrationError(
            "passport_missing",
            "Passport 目录不存在，未修改 MCP 配置。",
            {"passport": str(target)},
        )
    passport_id = _manifest_passport_id(target) or before.get("passport_id")
    configure = configure_antigravity_global_mcp(
        target,
        config_path=config_path,
        config_dir=config_dir,
        home=home,
        command=command,
        passport_id=passport_id,
        run_check=run_check,
        backup_dir=backup_dir,
    )
    after = inspect_antigravity_global_mcp(
        config_path=config_path, config_dir=config_dir, home=home, run_check=run_check
    )
    warnings = []
    if not passport_id:
        warnings.append("passport_id_unavailable")
    if after["status"] != "ok":
        warnings.append("mcp_repair_incomplete")
    return {
        "status": configure["status"],
        "passport": str(target),
        "passport_id": passport_id,
        "run_check": run_check,
        "before": before,
        "configure": configure,
        "after": after,
        "warnings": warnings,
    }


def remove_antigravity_global_mcp(
    *,
    config_path: Path | str | None = None,
    config_dir: Path | str | None = None,
    home: Path | str | None = None,
    backup_dir: Path | str | None = None,
) -> dict:
    mcp_path, sidecar_path = _antigravity_global_paths(config_path, config_dir, home)
    return _remove_managed_mcp(
        mcp_path=mcp_path,
        sidecar_path=sidecar_path,
        server_name=ANTIGRAVITY_SERVER_NAME,
        backup_dir=Path(backup_dir) if backup_dir is not None else None,
    )

