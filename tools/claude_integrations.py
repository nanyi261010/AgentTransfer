"""Claude Code project-level MCP integration (phase 16 S3).

Only the project ``.mcp.json`` surface is touched. The function first proves
that the installed Claude Code version actually reads that surface; when the
surface cannot be proven it writes nothing and reports ``mcp_unverified``.

The fixed entry is ``agenttransfer-passport`` and is backed by
``passport_mcp.py --check``. Existing unrelated servers are preserved and a
foreign entry with the same name is never overwritten.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import claude_native as cn  # noqa: E402
import passport_common as pc  # noqa: E402

SERVER_NAME = "agenttransfer-passport"
CONFIG_NAME = ".mcp.json"
PROBE_SERVER_NAME = "agenttransfer-surface-probe"


class ClaudeIntegrationError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _default_runner(
    bin_path: str | Path,
    args: list[str],
    *,
    cwd: str | Path | None = None,
    config_dir: str | Path | None = None,
    timeout: float = 30.0,
) -> dict:
    return cn.run_claude_cli(
        bin_path, args, cwd=cwd, config_dir=config_dir, timeout=timeout
    )


def _run_any(
    argv: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict | None = None,
    timeout: float = 30.0,
) -> dict:
    try:
        completed = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "returncode": None, "stdout": "", "stderr": ""}
    except OSError as exc:
        return {
            "status": "error",
            "returncode": None,
            "stdout": "",
            "stderr": str(exc)[:4000],
        }
    return {
        "status": "ok" if completed.returncode == 0 else "failed",
        "returncode": completed.returncode,
        "stdout": (completed.stdout or "")[:20_000],
        "stderr": (completed.stderr or "")[:4_000],
    }


def probe_config_surface(
    claude_bin: str | Path | None = None,
    *,
    runner=None,
    timeout: float = 45.0,
) -> dict:
    """Prove that ``.mcp.json`` is read by the installed Claude Code.

    The probe runs in a temporary project with an isolated ``CLAUDE_CONFIG_DIR``
    and an unapproved dummy server. No model call, no network health check and
    no user config file is touched.
    """
    runner = runner or _default_runner
    resolved = cn.resolve_claude_bin(claude_bin)
    result = {
        "status": "unverified",
        "reason": "claude_cli_not_found",
        "config_surface": CONFIG_NAME,
        "cli": resolved,
        "version": None,
        "evidence": {},
        "checked_at": pc.now_iso(),
    }
    if not resolved["found"]:
        return result

    temp_root = Path(tempfile.mkdtemp(prefix="claude-mcp-surface-"))
    project = temp_root / "project"
    config_home = temp_root / "home"
    project.mkdir()
    config_home.mkdir()
    try:
        version = runner(
            resolved["path"],
            ["--version"],
            cwd=str(project),
            config_dir=str(config_home),
            timeout=timeout,
        )
        version_lines = (version.get("stdout") or "").strip().splitlines()
        result["version"] = version_lines[0].strip() if version_lines else None
        if version.get("status") != "ok":
            result["reason"] = "cli_version_failed"
            result["evidence"] = {
                "version_status": version.get("status"),
                "version_exit_code": version.get("returncode"),
            }
            return result
        config = {
            "mcpServers": {
                PROBE_SERVER_NAME: {
                    "type": "stdio",
                    "command": sys.executable,
                    "args": ["-c", "print('agenttransfer-surface-probe')"],
                }
            }
        }
        (project / CONFIG_NAME).write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        listed = runner(
            resolved["path"],
            ["mcp", "list"],
            cwd=str(project),
            config_dir=str(config_home),
            timeout=timeout,
        )
        text = (listed.get("stdout") or "") + "\n" + (listed.get("stderr") or "")
        contains_server = PROBE_SERVER_NAME in text
        mentions_pending = "Pending approval" in text or "pending approval" in text
        mentions_config = CONFIG_NAME in text
        result["evidence"] = {
            "list_status": listed.get("status"),
            "list_exit_code": listed.get("returncode"),
            "contains_probe_server": contains_server,
            "mentions_pending_approval": mentions_pending,
            "mentions_project_config": mentions_config,
        }
        if listed.get("status") == "timeout":
            result["reason"] = "mcp_list_timeout"
            return result
        if listed.get("status") == "error":
            result["reason"] = f"mcp_list_error: {listed.get('stderr', '')[:200]}"
            return result
        if contains_server and (mentions_pending or mentions_config):
            result["status"] = "verified"
            result["reason"] = "project_config_listed"
            return result
        result["reason"] = "project_config_not_observed"
        return result
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def build_server_entry(
    passport: str | Path,
    passport_id: str,
    *,
    python_exe: str | Path | None = None,
    mcp_script: str | Path | None = None,
) -> dict:
    """Build the fixed entry with absolute Passport coordinates."""
    executable = str(python_exe or sys.executable)
    script = Path(mcp_script) if mcp_script else TOOLS / "passport_mcp.py"
    return {
        "type": "stdio",
        "command": executable,
        "args": [
            str(Path(script).resolve()),
            "--mcp",
            "--passport",
            str(Path(passport).resolve()),
            "--passport-id",
            str(passport_id),
        ],
    }


def _same_entry(existing: dict, expected: dict) -> bool:
    if not isinstance(existing, dict):
        return False
    if existing.get("command") != expected["command"]:
        return False
    return list(existing.get("args") or []) == expected["args"]


def _looks_like_ours(existing: dict) -> bool:
    if not isinstance(existing, dict):
        return False
    args = existing.get("args")
    if not isinstance(args, list):
        return False
    text = " ".join(str(item) for item in args).lower()
    command = str(existing.get("command") or "").lower()
    return (
        "--passport" in text
        and ("passport_mcp.py" in text or "--mcp" in text or "agenttransfer" in command)
    )


def run_entry_check(
    entry: dict,
    *,
    cwd: str | Path | None = None,
    timeout: float = 45.0,
) -> dict:
    """Run the exact configured entry with ``--check`` and parse its JSON."""
    command = entry.get("command") if isinstance(entry, dict) else None
    args = entry.get("args") if isinstance(entry, dict) else None
    if not isinstance(command, str) or not command:
        return {"status": "unavailable", "reason": "entry_command_missing"}
    if not isinstance(args, list):
        return {"status": "unavailable", "reason": "entry_args_missing"}
    argv = [command, *[str(item) for item in args], "--check"]
    result = _run_any(argv, cwd=cwd, timeout=timeout)
    payload = None
    for line in reversed((result.get("stdout") or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    ok = (
        result.get("status") == "ok"
        and isinstance(payload, dict)
        and payload.get("ok") is True
    )
    return {
        "status": "ok" if ok else "failed",
        "exit_code": result.get("returncode"),
        "run_status": result.get("status"),
        "payload": payload,
    }


def _backup_config(
    config_path: Path,
    backup_dir: Path | None,
    original: bytes,
) -> str:
    stamp = datetime.now(pc.TZ).strftime("%Y%m%dT%H%M%S")
    if backup_dir is not None:
        target_dir = Path(backup_dir)
    else:
        target_dir = config_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{CONFIG_NAME}.{stamp}.bak"
    pc.write_atomic(target, original)
    return str(target.resolve())


def install_project_mcp(
    workspace: str | Path,
    passport: str | Path,
    passport_id: str,
    *,
    claude_bin: str | Path | None = None,
    backup_dir: str | Path | None = None,
    surface: dict | None = None,
    runner=None,
) -> dict:
    """Probe, merge, back up and self-check the fixed MCP entry."""
    workspace = Path(workspace)
    config_path = workspace / CONFIG_NAME
    expected = build_server_entry(passport, passport_id)
    surface = surface or probe_config_surface(claude_bin, runner=runner)
    report = {
        "config_surface": surface.get("status", "unverified"),
        "config_path": str(config_path.resolve()),
        "written": False,
        "changed": False,
        "backup": None,
        "check": {"status": "unavailable", "exit_code": None},
        "warnings": [],
        "reason": None,
        "server_name": SERVER_NAME,
        "surface": surface,
    }
    if surface.get("status") != "verified":
        report["reason"] = "mcp_unverified"
        report["warnings"].append("mcp_unverified")
        return report

    document: dict = {"mcpServers": {}}
    original = None
    if config_path.is_file():
        try:
            original = config_path.read_bytes()
            document = json.loads(original.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            report["reason"] = "config_invalid"
            report["warnings"].append("mcp_config_invalid")
            report["detail"] = str(exc)
            return report
        if not isinstance(document, dict):
            report["reason"] = "config_not_object"
            report["warnings"].append("mcp_config_invalid")
            return report
        servers = document.get("mcpServers")
        if servers is None:
            document["mcpServers"] = {}
        elif not isinstance(servers, dict):
            report["reason"] = "mcp_servers_not_object"
            report["warnings"].append("mcp_config_invalid")
            return report
    servers = document["mcpServers"]
    existing = servers.get(SERVER_NAME)
    if existing is not None:
        if _same_entry(existing, expected):
            report["reason"] = "entry_already_present"
            report["check"] = run_entry_check(expected, cwd=workspace)
            if report["check"]["status"] != "ok":
                report["warnings"].append("mcp_check_failed")
            return report
        if not _looks_like_ours(existing):
            report["reason"] = "entry_conflict"
            report["warnings"].append("mcp_entry_conflict")
            return report

    servers[SERVER_NAME] = expected
    if original is not None:
        report["backup"] = _backup_config(
            config_path, Path(backup_dir) if backup_dir else None, original
        )
    pc.write_json_atomic(config_path, document)
    report["written"] = True
    report["changed"] = True
    report["check"] = run_entry_check(expected, cwd=workspace)
    if report["check"]["status"] != "ok":
        report["warnings"].append("mcp_check_failed")
    if surface.get("evidence", {}).get("mentions_pending_approval"):
        report["warnings"].append("mcp_requires_claude_approval")
    report["warnings"] = list(dict.fromkeys(report["warnings"]))
    return report
