"""Claude Code source adapter primitives (phase 16 S0-S2).

This module is read-only with respect to every Claude Code home. It locates
session JSONL files, parses verified record shapes, builds Passport turns and
reports what cannot be mapped. It never writes ``~/.claude`` and never invokes a
model.

Verified against Claude Code 2.1.330, 2.1.334 and 2.1.345 session files:

- ``<home>/projects/<group>/<session-id>.jsonl`` one JSON object per line
- conversation records: ``type`` = ``user`` / ``assistant``
- ``message.content`` is a string or a list of content blocks
- assistant blocks sharing ``message.id`` belong to one message
- tool calls pair by ``tool_use.id`` <-> ``tool_result.tool_use_id``
- per-call decisions live in ``user.permissionDecision``
- ``isSidechain`` exists; no subagent topology was observed
- request snapshots (``api-request*``), attachments, cost/tools records are
  metadata and are never mapped as conversation messages

Unknown versions or layouts fail closed with ``source_unavailable``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402

PROBE_SCHEMA = "agentpassport.claude_probe.v0"
SESSION_DETAIL_SCHEMA = "agentpassport.claude_session_detail.v0"
SESSION_INDEX_SCHEMA = "agentpassport.claude_sessions.v0"

# Versions verified against real session files. 2.1.334/2.1.345 were observed
# in Claude desktop "local agent mode" sessions and use the same record shape
# (user/assistant + message.content blocks + tool_use/tool_result).
SUPPORTED_SESSION_VERSIONS = ("2.1.330", "2.1.334", "2.1.345")

MAX_TOOL_RESULT_BYTES = 512_000
TOOL_RESULT_FILE_THRESHOLD = 2000
TOOL_RESULT_EXCERPT_CHARS = 400
TOOL_RESULT_DIR = "session/tool_results"
SIDECHAIN_DIR = "session/subagents"
SIDECHAIN_FILE = f"{SIDECHAIN_DIR}/records.jsonl"
ORPHAN_FILE = "session/orphan_tool_results.jsonl"

# S7-8: desktop title metadata limits. Reading is strictly best-effort: bad or
# oversized metadata files are skipped with a limitation, never blocking the list.
TITLE_MAX_CHARS = 120
PREVIEW_MAX_CHARS = 80
METADATA_MAX_BYTES = 1_000_000
TITLE_SCAN_SECONDS = 5.0

CONVERSATION_TYPES = ("user", "assistant")

# Record types observed by the S0 probe and deliberately not mapped as
# conversation messages. They stay visible in counts/limitations.
KNOWN_METADATA_TYPES = (
    "queue-operation",
    "attachment",
    "atis-latch",
    "api-request-shape",
    "api-request-blob",
    "api-request",
    "last-prompt",
    "tools-used",
    "cost-state",
    "mode",
    "system",
)

COMPRESSION_TYPES = (
    "summary",
    "compact",
    "compact-boundary",
    "compact_boundary",
    "compaction",
)

_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$"
)
_UNSAFE_PATH_PARTS = (":", "\\", "\x00")


class ClaudeSourceError(RuntimeError):
    """A Claude source could not be read without guessing."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Paths / CLI
# ---------------------------------------------------------------------------


def resolve_claude_home(explicit: str | Path | None = None) -> Path:
    """Resolve the Claude home: explicit flag, CLAUDE_CONFIG_DIR, or ~/.claude."""
    if explicit:
        return Path(explicit).expanduser()
    env_value = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_value:
        return Path(env_value).expanduser()
    return Path.home() / ".claude"


def resolve_claude_bin(explicit: str | Path | None = None) -> dict:
    """Locate the Claude Code CLI without running a shell.

    Returns ``{"found", "path", "source"}``. A missing CLI is not an error:
    probing sessions stays possible, but CLI capabilities remain unverified.
    """
    candidates: list[tuple[Path, str]] = []
    if explicit:
        candidates.append((Path(explicit), "argument"))
    env_value = os.environ.get("CLAUDE_BIN")
    if env_value:
        candidates.append((Path(env_value).expanduser(), "env"))
    for name in ("claude.exe", "claude", "claude.cmd", "claude.bat"):
        found = shutil.which(name)
        if found:
            candidates.append((Path(found), "path"))
    for candidate, source in candidates:
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        return {"found": True, "path": str(candidate.resolve()), "source": source}
    return {"found": False, "path": None, "source": "none"}


def _cli_argv(bin_path: str | Path, args: list[str]) -> list[str]:
    """Build argv for an exe or a Windows npm ``.cmd`` shim without shell=True."""
    path = Path(bin_path)
    if path.suffix.lower() in (".cmd", ".bat"):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/c", str(path), *args]
    return [str(path), *args]


def run_claude_cli(
    bin_path: str | Path,
    args: list[str],
    *,
    cwd: str | Path | None = None,
    config_dir: str | Path | None = None,
    timeout: float = 30.0,
) -> dict:
    """Run the Claude CLI with an isolated config dir; capture bounded output."""
    env = os.environ.copy()
    if config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
    try:
        completed = subprocess.run(
            _cli_argv(bin_path, args),
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "status": "timeout",
            "returncode": None,
            "stdout": (exc.stdout or "")[:20_000] if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "")[:4_000] if isinstance(exc.stderr, str) else "",
        }
    except OSError as exc:
        return {
            "status": "error",
            "returncode": None,
            "stdout": "",
            "stderr": str(exc)[:4_000],
        }
    return {
        "status": "ok" if completed.returncode == 0 else "failed",
        "returncode": completed.returncode,
        "stdout": (completed.stdout or "")[:20_000],
        "stderr": (completed.stderr or "")[:4_000],
    }


def detect_claude_cli(explicit: str | Path | None = None) -> dict:
    """Record the CLI path/version. Never fails when the CLI is absent."""
    resolved = resolve_claude_bin(explicit)
    result = {
        "found": bool(resolved["found"]),
        "path": resolved["path"],
        "source": resolved["source"],
        "version": None,
        "version_status": "unavailable",
        "mcp_help_mentions_project_config": None,
    }
    if not resolved["found"]:
        return result
    temp_home = Path(tempfile.mkdtemp(prefix="claude-probe-home-"))
    try:
        version = run_claude_cli(
            resolved["path"], ["--version"], config_dir=temp_home, timeout=30
        )
        result["version_status"] = version["status"]
        if version["status"] == "ok":
            first = (version["stdout"] or "").strip().splitlines()
            result["version"] = first[0].strip() if first else None
        help_result = run_claude_cli(
            resolved["path"], ["mcp", "--help"], config_dir=temp_home, timeout=30
        )
        text = (help_result.get("stdout") or "") + (help_result.get("stderr") or "")
        result["mcp_help_mentions_project_config"] = ".mcp.json" in text
    finally:
        shutil.rmtree(temp_home, ignore_errors=True)
    return result


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


def _iso_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, pc.TZ).replace(
            microsecond=0
        ).isoformat()
    except OSError:
        return pc.now_iso()


def _safe_group(path: Path, projects_root: Path) -> str:
    try:
        return path.parent.relative_to(projects_root).as_posix()
    except ValueError:
        return path.parent.name


def agent_mode_bases(env: dict | None = None) -> list[Path]:
    """Return existing desktop agent-mode session bases (``<a>/<b>/local_*.json``)."""
    env = os.environ if env is None else env
    bases: list[Path] = []
    explicit = str(env.get("CLAUDE_AGENT_SESSIONS_DIR") or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.is_dir() and candidate not in bases:
            bases.append(candidate)
    local = str(env.get("LOCALAPPDATA") or "").strip()
    if local:
        candidate = Path(local) / "Claude-3p" / "local-agent-mode-sessions"
        if candidate.is_dir() and candidate not in bases:
            bases.append(candidate)
    return bases


def agent_mode_project_roots(env: dict | None = None) -> list[Path]:
    """Claude desktop "local agent mode" keeps a private .claude per session.

    Verified layout:
    ``%LOCALAPPDATA%/Claude-3p/local-agent-mode-sessions/<a>/<b>/<c>/.claude/projects``
    These are ordinary Claude Code JSONL sessions, just nested one level deeper.
    """
    roots: list[Path] = []
    for base in agent_mode_bases(env):
        try:
            for projects in base.glob("*/*/*/.claude/projects"):
                if projects.is_dir() and projects not in roots:
                    roots.append(projects)
        except OSError:
            continue
    return roots


def _default_claude_home(env: dict) -> Path:
    value = str(env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if value:
        return Path(value).expanduser()
    return Path.home() / ".claude"


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _desktop_metadata_allowed(home: Path, env: dict) -> bool:
    """Desktop metadata is only read for the default Claude home or explicit opt-in."""
    opt_in = bool(str(env.get("CLAUDE_AGENT_SESSIONS_DIR") or "").strip())
    return opt_in or _same_path(home, _default_claude_home(env))


def claude_project_roots(home: str | Path, env: dict | None = None) -> list[Path]:
    """Return ``<home>/projects`` plus the desktop agent-mode roots.

    Agent-mode roots are only merged for the default Claude home or when
    ``CLAUDE_AGENT_SESSIONS_DIR`` is set explicitly. An explicit
    ``--claude-home`` (tests, fixtures, user-picked folders) stays isolated and
    never sees the machine's real desktop sessions.
    """
    env = os.environ if env is None else env
    home = Path(home)
    roots: list[Path] = []
    primary = home / "projects"
    if primary.is_dir():
        roots.append(primary)
    if _desktop_metadata_allowed(home, env):
        for root in agent_mode_project_roots(env):
            if root not in roots:
                roots.append(root)
    return roots


def _clean_title(value, limit: int = TITLE_MAX_CHARS) -> str:
    """Single-line title text; empty, null and the literal "None" are ignored."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split()).strip()
    if not text or text == "None":
        return ""
    return text[:limit]


def _read_metadata_json(path: Path) -> tuple[dict | None, str]:
    """Read one small metadata JSON file without following symlinks.

    Returns ``(document, limitation)``; ``limitation`` is empty when the file
    does not exist. Corrupt/unreadable files yield ``(None, reason)``.
    """
    try:
        if path.is_symlink():
            return None, f"元数据是符号链接，已忽略: {path.name}"
        if not path.is_file():
            return None, ""
        if path.stat().st_size > METADATA_MAX_BYTES:
            return None, f"元数据文件过大，已跳过: {path.name}"
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError, ValueError):
        return None, f"元数据无法解析: {path.name}"
    if not isinstance(data, dict):
        return None, f"元数据格式未知: {path.name}"
    return data, ""


# ---------------------------------------------------------------------------
# Workspace / project attribution
# ---------------------------------------------------------------------------


def _strip_workspace_path(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith("\\\\?\\"):
        text = text[4:]
    while len(text) > 3 and text[-1] in "/\\":
        text = text[:-1]
    return text


def _workspace_basename(value: str) -> str:
    parts = [part for part in re.split(r"[\\/]+", str(value or "").strip()) if part]
    return parts[-1] if parts else str(value or "").strip()


def is_internal_workspace_path(value) -> bool:
    """True for Claude desktop sandbox paths (``host-cwd`` / ``outputs``)."""
    text = _strip_workspace_path(str(value or ""))
    if not text:
        return True
    normalized = text.replace("/", "\\").lower()
    if "local-agent-mode-sessions" in normalized:
        return True
    return normalized.rsplit("\\", 1)[-1] == "host-cwd"


def _environment_workspace_dirs(record: dict) -> list[str]:
    """Working directories advertised by one Claude ``environment`` attachment."""
    attachment = record.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "environment":
        return []
    snapshot = attachment.get("snapshot")
    if not isinstance(snapshot, dict):
        return []
    found: list[str] = []
    additional = snapshot.get("additionalWorkingDirectories")
    if isinstance(additional, list):
        for value in additional:
            if isinstance(value, str):
                path = value.strip()
            elif isinstance(value, dict):
                path = str(value.get("path") or "").strip()
            else:
                continue
            if path and path not in found:
                found.append(path)
    working = snapshot.get("workingDirectory")
    if isinstance(working, str) and working.strip() and working.strip() not in found:
        found.append(working.strip())
    return found


def _resolve_workspace(
    raw_cwd: str | None,
    env_dirs: list[str],
    desktop_folders: list[tuple[str, str]],
) -> dict:
    """Pick the real project directory for a session.

    Priority: real JSONL ``cwd`` (classic Claude Code), then the desktop
    metadata folder, then environment attachment directories. Sandbox paths are
    never used as project identity.
    """
    raw = _strip_workspace_path(raw_cwd or "")
    if raw and not is_internal_workspace_path(raw):
        display = ""
        for folder, name in desktop_folders:
            if folder and _strip_workspace_path(folder).lower() == raw.lower() and name:
                display = name
                break
        return {
            "project_path": raw,
            "project": display or _workspace_basename(raw),
            "working_directories": [raw],
        }
    candidates: list[str] = []
    displays: dict[str, str] = {}
    for folder, name in desktop_folders:
        cleaned = _strip_workspace_path(folder or "")
        if not cleaned or is_internal_workspace_path(cleaned):
            continue
        if cleaned not in candidates:
            candidates.append(cleaned)
        if name:
            displays.setdefault(cleaned.lower(), name)
    for value in env_dirs:
        cleaned = _strip_workspace_path(value or "")
        if not cleaned or is_internal_workspace_path(cleaned):
            continue
        if cleaned not in candidates:
            candidates.append(cleaned)
    if not candidates:
        return {"project_path": None, "project": None, "working_directories": []}
    existing = [path for path in candidates if os.path.isdir(path)]
    chosen = existing[0] if existing else candidates[0]
    return {
        "project_path": chosen,
        "project": displays.get(chosen.lower()) or _workspace_basename(chosen),
        "working_directories": candidates,
    }


def _desktop_sandbox_key(path: Path) -> str:
    parts = path.parts
    for index, part in enumerate(parts):
        if part.lower() == ".claude" and index > 0:
            return parts[index - 1].lower()
    return ""


def _desktop_folder_for_path(path: Path) -> tuple[str, str] | None:
    """Read ``local_<hash>-*.json`` next to a desktop session, if present."""
    parts = path.parts
    try:
        claude_index = next(
            index for index, part in enumerate(parts) if part.lower() == ".claude"
        )
    except StopIteration:
        return None
    if claude_index == 0:
        return None
    sandbox_key = parts[claude_index - 1]
    try:
        org_dir = Path(*parts[:claude_index]).parent
        matches = sorted(org_dir.glob(f"local_{sandbox_key}-*.json"))
        candidates = matches or sorted(org_dir.glob("local_*.json"))
    except (OSError, ValueError):
        return None
    for meta_path in candidates:
        data, problem = _read_metadata_json(meta_path)
        if problem or data is None:
            continue
        if not matches and sandbox_key.lower() not in _desktop_metadata_hash_keys(
            data, meta_path
        ):
            continue
        folder = _desktop_metadata_folder(data)
        if folder:
            return folder
    return None


def session_workspace(path: str | Path) -> dict:
    """Best-effort workspace lookup for one session file (tolerant JSONL scan)."""
    path = Path(path)
    raw_cwd = ""
    env_dirs: list[str] = []
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if (
                    not raw_cwd
                    and isinstance(record.get("cwd"), str)
                    and record["cwd"].strip()
                ):
                    raw_cwd = record["cwd"].strip()
                for value in _environment_workspace_dirs(record):
                    if value not in env_dirs:
                        env_dirs.append(value)
    except OSError:
        pass
    folder = _desktop_folder_for_path(path)
    info = _resolve_workspace(raw_cwd, env_dirs, [folder] if folder else [])
    info["raw_cwd"] = raw_cwd or None
    return info


def _desktop_metadata_session_ids(data: dict) -> list[str]:
    """Session ids (current + previous CLI ids) bound to one metadata file."""
    session_ids: list[str] = []
    current = data.get("cliSessionId")
    if isinstance(current, str) and current.strip():
        session_ids.append(current.strip())
    previous = data.get("previousCliSessionIds")
    if isinstance(previous, list):
        for value in previous:
            if not isinstance(value, str):
                continue
            value = value.strip()
            if value and value not in session_ids:
                session_ids.append(value)
    return session_ids


def _desktop_metadata_hash_keys(data: dict, path: Path) -> list[str]:
    """Sandbox directory names (``<a>/<b>/<c>``) this metadata file belongs to."""
    keys: list[str] = []

    def add(value: str) -> None:
        token = str(value or "").strip().lower()
        if token and token not in keys:
            keys.append(token)

    session_id = data.get("sessionId")
    if isinstance(session_id, str) and session_id.startswith("local_"):
        add(session_id[len("local_"):].split("-", 1)[0])
    if path.name.startswith("local_"):
        add(path.name[len("local_"):].split("-", 1)[0])
    cwd = data.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        parts = [part for part in re.split(r"[\\/]+", cwd.strip()) if part]
        lowered = [part.lower() for part in parts]
        if "local-agent-mode-sessions" in lowered:
            index = lowered.index("local-agent-mode-sessions")
            if index + 3 < len(parts):
                add(parts[index + 3])
    return keys


def _desktop_metadata_folder(data: dict) -> tuple[str, str] | None:
    """Real project folder selected in Claude desktop for this session, if any."""
    display_names: dict[str, str] = {}
    mounts = data.get("folderMountNames")
    if isinstance(mounts, dict):
        for key, value in mounts.items():
            if not isinstance(key, str) or not key.strip():
                continue
            display_names[key.strip()] = _clean_title(value) if isinstance(value, str) else ""
    candidates: list[str] = []
    folders = data.get("userSelectedFolders")
    if isinstance(folders, list):
        for value in folders:
            if isinstance(value, str) and value.strip():
                candidates.append(value.strip())
    candidates.extend(key for key in display_names if key not in candidates)
    resolved = data.get("resolvedFolderKinds")
    if isinstance(resolved, list):
        for item in resolved:
            if isinstance(item, dict):
                display = item.get("display")
                if isinstance(display, str) and display.strip() and display.strip() not in candidates:
                    candidates.append(display.strip())
    for candidate in candidates:
        if is_internal_workspace_path(candidate):
            continue
        cleaned = _strip_workspace_path(candidate)
        if not cleaned:
            continue
        display = display_names.get(candidate) or display_names.get(cleaned) or ""
        return cleaned, display or _workspace_basename(cleaned)
    return None


def _desktop_metadata_index(
    home: str | Path, env: dict | None = None
) -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[str, tuple[str, str]],
    list[str],
]:
    """Read desktop ``local_*.json`` once for titles and selected project folders."""
    env = os.environ if env is None else env
    home = Path(home)
    titles: dict[str, str] = {}
    folders_by_session: dict[str, tuple[str, str]] = {}
    folders_by_hash: dict[str, tuple[str, str]] = {}
    limitations: list[str] = []
    if not _desktop_metadata_allowed(home, env):
        return titles, folders_by_session, folders_by_hash, limitations
    deadline = time.monotonic() + TITLE_SCAN_SECONDS
    for base in agent_mode_bases(env):
        try:
            files = sorted(base.glob("*/*/local_*.json"))
        except OSError as exc:
            limitations.append(f"枚举 Claude 桌面端标题失败: {exc}")
            continue
        for path in files:
            if time.monotonic() > deadline:
                limitations.append("Claude 桌面端标题读取超时，部分会话可能没有真实标题")
                return titles, folders_by_session, folders_by_hash, limitations
            data, problem = _read_metadata_json(path)
            if problem:
                limitations.append(f"Claude 桌面端标题{problem}")
                continue
            if data is None:
                continue
            title = _clean_title(data.get("title"))
            session_ids = _desktop_metadata_session_ids(data)
            if title:
                for session_id in session_ids:
                    titles.setdefault(session_id, title)
            folder = _desktop_metadata_folder(data)
            if folder:
                for session_id in session_ids:
                    folders_by_session.setdefault(session_id, folder)
                for hash_key in _desktop_metadata_hash_keys(data, path):
                    folders_by_hash.setdefault(hash_key, folder)
            if time.monotonic() > deadline:
                limitations.append("Claude 桌面端标题读取超时，部分会话可能没有真实标题")
                return titles, folders_by_session, folders_by_hash, limitations
    return titles, folders_by_session, folders_by_hash, limitations


def desktop_title_index(
    home: str | Path, env: dict | None = None
) -> tuple[dict[str, str], list[str]]:
    """Map Claude session ids to real desktop titles from ``local_*.json``.

    Only reads metadata when the desktop agent-mode directories are in scope for
    this home (default home or explicit ``CLAUDE_AGENT_SESSIONS_DIR``).
    """
    titles, _folders, _hashes, limitations = _desktop_metadata_index(home, env)
    return titles, limitations


def _agent_description(path: Path) -> tuple[str, str]:
    """Return ``(description, limitation)`` from ``agent-<id>.meta.json``."""
    if not path.stem.startswith("agent-"):
        return "", ""
    meta = path.with_name(path.stem + ".meta.json")
    data, problem = _read_metadata_json(meta)
    if problem:
        return "", f"子会话{problem}"
    if data is None:
        return "", ""
    return _clean_title(data.get("description")), ""


def _user_message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            value = block.get("text")
            if isinstance(value, str):
                parts.append(value)
        return " ".join(parts)
    return ""


def _clean_preview(text: str) -> str:
    """First-message preview; skips image placeholders and system reminders."""
    collapsed = " ".join((text or "").split())
    if not collapsed:
        return ""
    if collapsed.startswith("[Image:") or collapsed.startswith("<system-reminder>"):
        return ""
    return collapsed[:PREVIEW_MAX_CHARS]


def enumerate_sessions(
    home: Path, max_sessions: int = 5000, env: dict | None = None
) -> tuple[list[dict], list[str]]:
    """List Claude session JSONL files with size/sha256/mtime metadata."""
    home = Path(home)
    sessions: list[dict] = []
    limitations: list[str] = []
    roots = claude_project_roots(home, env)
    if not roots:
        return sessions, [f"未找到 Claude 会话目录: {home / 'projects'}"]
    paths: list[tuple[Path, Path]] = []
    for root in roots:
        try:
            paths.extend(
                (path, root)
                for path in root.rglob("*.jsonl")
                if path.is_file() and not path.is_symlink()
            )
        except OSError as exc:
            limitations.append(f"枚举 Claude 会话失败: {exc}")
    paths.sort(key=lambda item: str(item[0]))
    if len(paths) > max_sessions:
        limitations.append(
            f"会话文件超过上限 {max_sessions}，只记录前 {max_sessions} 个"
        )
        paths = paths[:max_sessions]
    for path, root in paths:
        try:
            size = path.stat().st_size
            digest = pc.sha256_file(path)
        except OSError as exc:
            limitations.append(f"会话文件不可读: {path.name}: {exc}")
            continue
        sessions.append(
            {
                "id": path.stem,
                "path": str(path.resolve()),
                "group": _safe_group(path, root),
                "size": size,
                "mtime": _iso_mtime(path),
                "sha256": digest,
            }
        )
    return sessions, limitations


def session_summaries(
    home: str | Path, max_sessions: int = 200, env: dict | None = None
) -> tuple[list[dict], list[str]]:
    """List session metadata for the desktop picker without returning bodies.

    Records and tool-call counts come from the JSONL lines. Title priority:
    explicit JSONL ``title``/``name``/``summary`` (``session_field``), then
    Claude desktop ``local_*.json`` title (``desktop_title``), then
    ``agent-*.meta.json`` description (``agent_description``), else an empty
    title with ``title_source="first_message"`` and a cleaned first user
    message ``preview``. Unparseable lines are counted as limitations instead
    of aborting the whole list.
    """
    home = Path(home)
    roots = claude_project_roots(home, env)
    if not roots:
        return [], [f"未找到 Claude 会话目录: {home / 'projects'}"]
    limitations: list[str] = []
    (
        desktop_titles,
        folders_by_session,
        folders_by_hash,
        title_limitations,
    ) = _desktop_metadata_index(home, env)
    limitations.extend(title_limitations)
    paths: list[tuple[Path, Path]] = []
    for root in roots:
        try:
            paths.extend(
                (path, root)
                for path in root.rglob("*.jsonl")
                if path.is_file() and not path.is_symlink()
            )
        except OSError as exc:
            limitations.append(f"枚举 Claude 会话失败: {exc}")
    dated: list[tuple[float, Path, Path]] = []
    for path, root in paths:
        try:
            dated.append((path.stat().st_mtime, path, root))
        except OSError:
            limitations.append(f"会话文件不可读: {path.name}")
    dated.sort(key=lambda item: item[0], reverse=True)
    if len(dated) > max_sessions:
        limitations.append(f"会话超过上限 {max_sessions}，只列出最近的 {max_sessions} 个")
        dated = dated[:max_sessions]
    sessions: list[dict] = []
    for _, path, root in dated:
        records = 0
        tool_calls = 0
        explicit_title = ""
        preview = ""
        session_cwd = ""
        env_dirs: list[str] = []
        invalid_lines = 0
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    records += 1
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        invalid_lines += 1
                        continue
                    if not isinstance(record, dict):
                        continue
                    if (
                        not session_cwd
                        and isinstance(record.get("cwd"), str)
                        and record["cwd"].strip()
                    ):
                        session_cwd = record["cwd"].strip()
                    for value in _environment_workspace_dirs(record):
                        if value not in env_dirs:
                            env_dirs.append(value)
                    if not explicit_title:
                        for name in ("title", "name", "summary"):
                            value = record.get(name)
                            if isinstance(value, str) and value.strip():
                                explicit_title = _clean_title(value)
                                if explicit_title:
                                    break
                    message = record.get("message")
                    if isinstance(message, dict):
                        content = message.get("content")
                        if isinstance(content, list):
                            tool_calls += sum(
                                1
                                for block in content
                                if isinstance(block, dict) and block.get("type") == "tool_use"
                            )
                        if not preview and record.get("type") == "user":
                            candidate = _clean_preview(_user_message_text(content))
                            if candidate:
                                preview = candidate
        except OSError as exc:
            limitations.append(f"会话文件不可读: {path.name}: {exc}")
            continue
        if invalid_lines:
            limitations.append(f"{path.name} 有 {invalid_lines} 行无法解析，工具计数可能偏低")
        folder = folders_by_session.get(path.stem)
        if folder is None:
            folder = folders_by_hash.get(_desktop_sandbox_key(path))
        workspace = _resolve_workspace(session_cwd, env_dirs, [folder] if folder else [])
        title = explicit_title
        title_source = "session_field" if title else ""
        if not title:
            desktop_title = desktop_titles.get(path.stem, "")
            if desktop_title:
                title = desktop_title
                title_source = "desktop_title"
        if not title:
            description, problem = _agent_description(path)
            if problem:
                limitations.append(problem)
            if description:
                title = description
                title_source = "agent_description"
        if not title:
            title_source = "first_message"
        sessions.append(
            {
                "session_id": path.stem,
                "title": title,
                "title_source": title_source,
                "preview": preview,
                "updated_at": _iso_mtime(path),
                "records": records,
                "tool_calls": tool_calls,
                "group": _safe_group(path, root),
                "cwd": session_cwd or None,
                "project_path": workspace["project_path"],
                "project": workspace["project"],
                "size": path.stat().st_size if path.exists() else 0,
            }
        )
    return sessions, limitations


def find_session_file(home: Path, session_id: str, env: dict | None = None) -> Path:
    """Find a Claude session JSONL across the primary and agent-mode roots."""
    home = Path(home)
    roots = claude_project_roots(home, env)
    if not roots:
        raise ClaudeSourceError(
            "source_unavailable",
            "Claude 会话目录不存在；不扫描磁盘猜测会话。",
            {"home": str(home), "projects": str(home / "projects")},
        )
    matches = []
    for root in roots:
        for path in root.rglob("*.jsonl"):
            if path.is_file() and path.stem == session_id and not path.is_symlink():
                matches.append(path)
    if not matches:
        raise ClaudeSourceError(
            "source_unavailable",
            "指定 Claude session 不存在；不回退 legacy，不猜测文件。",
            {"session_id": session_id, "home": str(home)},
        )
    if len(matches) > 1:
        raise ClaudeSourceError(
            "source_unavailable",
            "同一 session id 对应多个 Claude 会话文件；拒绝猜测。",
            {"session_id": session_id, "matches": [str(path) for path in matches]},
        )
    return matches[0]


# ---------------------------------------------------------------------------
# JSONL parsing
# ---------------------------------------------------------------------------


def _timestamp(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if _DATETIME_RE.match(text):
        return text
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.replace(microsecond=0).isoformat()


def parse_session_file(
    path: str | Path, session_id: str | None = None
) -> dict:
    """Parse one Claude JSONL file. Every non-empty line must be a JSON object."""
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ClaudeSourceError(
            "source_unavailable", f"Claude 会话文件不可读: {exc}", {"file": str(path)}
        ) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ClaudeSourceError(
            "source_unavailable",
            "Claude 会话文件不是 UTF-8，拒绝猜测编码。",
            {"file": str(path), "error": str(exc)},
        ) from exc
    records: list[dict] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ClaudeSourceError(
                "source_unavailable",
                "Claude 会话存在无法解析的 JSONL 行；不跳过、不猜测。",
                {"file": str(path), "line": number, "error": exc.msg},
            ) from exc
        if not isinstance(record, dict):
            raise ClaudeSourceError(
                "source_unavailable",
                "Claude 会话行不是 JSON 对象；不跳过、不猜测。",
                {"file": str(path), "line": number},
            )
        records.append(record)

    conversation = [record for record in records if record.get("type") in CONVERSATION_TYPES]
    if not conversation:
        raise ClaudeSourceError(
            "source_unavailable",
            "Claude 会话没有 user/assistant 消息记录。",
            {"file": str(path)},
        )
    versions = {
        str(record.get("version"))
        for record in conversation
        if isinstance(record.get("version"), str) and record["version"].strip()
    }
    if not versions:
        raise ClaudeSourceError(
            "unsupported_layout",
            "Claude 会话消息记录没有 version 字段；布局未经验证，拒绝解析。",
            {"file": str(path)},
        )
    unsupported = sorted(version for version in versions if version not in SUPPORTED_SESSION_VERSIONS)
    if unsupported:
        raise ClaudeSourceError(
            "unsupported_version",
            "Claude 会话版本不在已验证白名单；保留探针证据，不生成 Passport。",
            {
                "file": str(path),
                "observed": sorted(versions),
                "supported": list(SUPPORTED_SESSION_VERSIONS),
            },
        )

    ids = {
        record["sessionId"]
        for record in records
        if isinstance(record.get("sessionId"), str) and record["sessionId"].strip()
    }
    file_id = path.stem
    resolved_id = next(iter(ids)) if len(ids) == 1 else file_id
    if len(ids) > 1:
        raise ClaudeSourceError(
            "source_unavailable",
            "同一会话文件包含多个 sessionId；拒绝猜测归属。",
            {"file": str(path), "session_ids": sorted(ids)},
        )
    if session_id and session_id not in (resolved_id, file_id):
        raise ClaudeSourceError(
            "session_mismatch",
            "指定 session 与会话文件内的 sessionId 不一致。",
            {"requested": session_id, "file_id": file_id, "record_id": resolved_id},
        )

    raw_cwd = next(
        (
            record["cwd"]
            for record in conversation
            if isinstance(record.get("cwd"), str) and record["cwd"].strip()
        ),
        None,
    )
    env_dirs: list[str] = []
    for record in records:
        for value in _environment_workspace_dirs(record):
            if value not in env_dirs:
                env_dirs.append(value)
    folder = _desktop_folder_for_path(path)
    workspace = _resolve_workspace(raw_cwd, env_dirs, [folder] if folder else [])
    git_branch = next(
        (
            record["gitBranch"]
            for record in conversation
            if isinstance(record.get("gitBranch"), str) and record["gitBranch"].strip()
        ),
        None,
    )
    return {
        "schema_version": SESSION_DETAIL_SCHEMA,
        "path": str(path.resolve()),
        "file_name": path.name,
        "size": len(raw),
        "sha256": pc.sha256_bytes(raw),
        "records": records,
        "record_count": len(records),
        "conversation_count": len(conversation),
        "session_id": resolved_id,
        "file_id": file_id,
        "version": sorted(versions)[0],
        "versions": sorted(versions),
        "cwd": workspace["project_path"] or raw_cwd,
        "raw_cwd": raw_cwd,
        "project_path": workspace["project_path"],
        "project": workspace["project"],
        "working_directories": workspace["working_directories"],
        "git_branch": git_branch,
    }


def _block_summary(content) -> tuple[str | None, list[dict], int]:
    """Return (text, blocks, non_text_blocks) for a message content value."""
    if isinstance(content, str):
        return content, [], 0
    if not isinstance(content, list):
        return None, [], 1
    texts: list[str] = []
    blocks: list[dict] = []
    non_text = 0
    for block in content:
        if not isinstance(block, dict):
            non_text += 1
            continue
        block_type = block.get("type")
        blocks.append(block)
        if block_type == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block_type != "tool_result":
            non_text += 1
    return "\n\n".join(texts) if texts else None, blocks, non_text


def _record_result(text: str | None, tool_results: dict) -> tuple[str | None, str | None, bool]:
    if text is None:
        return None, None, False
    data = text.encode("utf-8")
    truncated = len(data) > MAX_TOOL_RESULT_BYTES
    if truncated:
        data = data[:MAX_TOOL_RESULT_BYTES]
        text = data.decode("utf-8", errors="ignore")
        data = text.encode("utf-8")
    if len(text) > TOOL_RESULT_FILE_THRESHOLD:
        digest = pc.sha256_bytes(data)
        relative = f"{TOOL_RESULT_DIR}/{digest}.txt"
        tool_results[relative] = data
        excerpt = text[:TOOL_RESULT_EXCERPT_CHARS]
        if len(text) > TOOL_RESULT_EXCERPT_CHARS:
            excerpt += "..."
        return excerpt, relative, truncated
    return text, None, truncated


def _result_text(content) -> tuple[str | None, int]:
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        return None, 1
    texts = []
    non_text = 0
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(
            block.get("text"), str
        ):
            texts.append(block["text"])
        elif isinstance(block, str):
            texts.append(block)
        else:
            non_text += 1
    return ("\n\n".join(texts) if texts else None), non_text


def _approval(value) -> str:
    if not isinstance(value, dict):
        return "unknown"
    decision = value.get("decision")
    if decision in ("accept", "allow", "approved"):
        return "user_approved"
    if decision in ("reject", "deny", "denied"):
        return "denied"
    return "unknown"


def _model_name(record: dict) -> str | None:
    message = record.get("message")
    if isinstance(message, dict):
        model = message.get("model")
        if isinstance(model, str) and model.strip():
            return model.strip()
    return None


# ---------------------------------------------------------------------------
# Turn / tool construction
# ---------------------------------------------------------------------------


def build_claude_turns(loaded: dict) -> tuple[list[dict], dict, dict, dict, list[str]]:
    """Map verified conversation records into Passport turns.

    Returns ``(turns, tool_results, stats, detail, limitations)``. Unknown or
    unmapped content is counted and never synthesized.
    """
    records = loaded["records"]
    session_id = loaded["session_id"]
    turns: list[dict] = []
    tool_results: dict[str, bytes] = {}
    calls_by_id: dict[str, dict] = {}
    results: list[dict] = []
    sidechain_lines: list[dict] = []
    orphan_records: list[dict] = []
    stats = Counter(
        {
            key: 0
            for key in (
                "user_records",
                "assistant_records",
                "user_messages",
                "assistant_messages",
                "assistant_groups",
                "assistant_groups_without_native_id",
                "assistant_groups_without_content",
                "unknown_records",
                "compression_records",
                "sidechain_records",
                "attachment_records",
                "thinking_blocks",
                "tool_calls",
                "tool_calls_with_result",
                "tool_result_blocks",
                "tool_results_without_id",
                "tool_results_truncated",
                "orphan_tool_results",
                "tool_calls_without_id",
                "tool_calls_without_name",
                "tool_use_input_not_object",
                "duplicate_tool_call_ids",
                "duplicate_tool_results",
                "untimed_user_messages",
                "untimed_assistant_groups",
                "empty_user_messages",
                "conversation_records",
                "mapped_message_turns",
                "unmapped_message_records",
                "assistant_records_mapped",
                "user_message_records_mapped",
                "tool_result_only_records",
            )
        }
    )
    limitations: list[str] = []
    models: Counter = Counter()
    decision_counts: Counter = Counter()
    block_types: Counter = Counter()
    unknown_types: Counter = Counter()
    unmapped_blocks: Counter = Counter()

    def add_limitation(message: str) -> None:
        if message not in limitations:
            limitations.append(message)

    pending: dict | None = None

    def flush_assistant() -> None:
        nonlocal pending
        if not pending:
            return
        group = pending
        pending = None
        stats["assistant_groups"] += 1
        created_at = None
        native_id = None
        for record in group["records"]:
            created_at = created_at or _timestamp(record.get("timestamp"))
            message = record.get("message")
            if native_id is None and isinstance(message, dict) and isinstance(
                message.get("id"), str
            ) and message["id"].strip():
                native_id = message["id"].strip()
            if native_id is None and isinstance(record.get("uuid"), str):
                native_id = record["uuid"]
            model = _model_name(record)
            if model:
                models[model] += 1
        if created_at is None:
            stats["untimed_assistant_groups"] += 1
            add_limitation(
                f"跳过 {stats['untimed_assistant_groups']} 组无有效时间戳的助手消息：不伪造时间"
            )
            return
        if not native_id:
            stats["assistant_groups_without_native_id"] += 1
            add_limitation(
                "部分助手消息没有 message.id/uuid，未写 native_ref：不生成假 ID"
            )
        texts: list[str] = []
        calls: list[dict] = []
        group_unmapped = 0
        for record in group["records"]:
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            text, blocks, non_text = _block_summary(content)
            if text:
                texts.append(text)
            group_unmapped += non_text
            for block in blocks:
                block_type = block.get("type")
                block_types[str(block_type)] += 1
                if block_type == "thinking":
                    stats["thinking_blocks"] += 1
                    continue
                if block_type == "tool_use":
                    call_id = block.get("id")
                    name = block.get("name")
                    if not isinstance(call_id, str) or not call_id.strip():
                        stats["tool_calls_without_id"] += 1
                        unmapped_blocks["tool_use_missing_id"] += 1
                        continue
                    if not isinstance(name, str) or not name.strip():
                        stats["tool_calls_without_name"] += 1
                        unmapped_blocks["tool_use_missing_name"] += 1
                        continue
                    arguments = block.get("input")
                    if not isinstance(arguments, dict):
                        arguments = {}
                        stats["tool_use_input_not_object"] += 1
                        add_limitation(
                            f"{stats['tool_use_input_not_object']} 个工具调用的 input 不是对象；"
                            "arguments 留空，不猜测参数"
                        )
                    if call_id in calls_by_id:
                        stats["duplicate_tool_call_ids"] += 1
                        add_limitation(
                            f"同一 call_id 出现 {stats['duplicate_tool_call_ids']} 次；只保留首次调用"
                        )
                        continue
                    call = {
                        "call_id": call_id,
                        "name": name,
                        "arguments": arguments,
                        "status": "unknown",
                        "approval": "unknown",
                        "result_excerpt": None,
                        "result_ref": None,
                    }
                    calls.append(call)
                    calls_by_id[call_id] = call
                    stats["tool_calls"] += 1
                elif block_type != "text":
                    unmapped_blocks[str(block_type)] += 1
        content = "\n\n".join(texts)
        if not content and not calls:
            stats["assistant_groups_without_content"] += 1
            add_limitation(
                f"跳过 {stats['assistant_groups_without_content']} 组只有 thinking/空内容的助手消息"
            )
            return
        turn = {
            "turn_id": "",
            "ordinal": len(turns) + 1,
            "source_id": "claude",
            "session_id": session_id,
            "role": "assistant",
            "created_at": created_at,
            "content": content,
            "tool_calls": calls,
            "native_ref": (
                {"kind": "native_id", "value": native_id} if native_id else None
            ),
            "fidelity": "partial" if group_unmapped else "full",
        }
        turns.append(turn)
        stats["assistant_messages"] += 1
        stats["assistant_records_mapped"] += len(group["records"])

    for record in records:
        record_type = record.get("type")
        if record_type in CONVERSATION_TYPES and record.get("isSidechain") is True:
            stats["sidechain_records"] += 1
            sidechain_lines.append(record)
            continue
        if record_type == "assistant":
            stats["assistant_records"] += 1
            message = record.get("message")
            message_id = (
                message.get("id")
                if isinstance(message, dict) and isinstance(message.get("id"), str)
                else None
            )
            key = message_id or record.get("uuid")
            if pending is not None and pending["key"] != key:
                flush_assistant()
            if pending is None:
                pending = {"key": key, "records": []}
            pending["records"].append(record)
            continue

        flush_assistant()
        if record_type == "user":
            stats["user_records"] += 1
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            text, blocks, non_text = _block_summary(content)
            record_unmapped = non_text
            record_results = 0
            for block in blocks:
                block_type = block.get("type")
                block_types[str(block_type)] += 1
                if block_type == "tool_result":
                    results.append(
                        {
                            "block": block,
                            "record": record,
                            "approval": record.get("permissionDecision"),
                        }
                    )
                    record_results += 1
                    stats["tool_result_blocks"] += 1
                elif block_type != "text":
                    unmapped_blocks[str(block_type)] += 1
            if isinstance(content, str) and content.strip() == "":
                stats["empty_user_messages"] += 1
                continue
            if not text:
                if record_results:
                    stats["tool_result_only_records"] += 1
                else:
                    stats["empty_user_messages"] += 1
                    add_limitation(
                        f"跳过 {stats['empty_user_messages']} 条空用户消息"
                    )
                continue
            created_at = _timestamp(record.get("timestamp"))
            if created_at is None:
                stats["untimed_user_messages"] += 1
                add_limitation(
                    f"跳过 {stats['untimed_user_messages']} 条无有效时间戳的用户消息：不伪造时间"
                )
                continue
            native_id = record.get("uuid")
            turns.append(
                {
                    "turn_id": "",
                    "ordinal": len(turns) + 1,
                    "source_id": "claude",
                    "session_id": session_id,
                    "role": "user",
                    "created_at": created_at,
                    "content": text,
                    "tool_calls": [],
                    "native_ref": (
                        {"kind": "native_id", "value": native_id}
                        if isinstance(native_id, str) and native_id.strip()
                        else None
                    ),
                    "fidelity": "partial" if record_unmapped else "full",
                }
            )
            stats["user_messages"] += 1
            stats["user_message_records_mapped"] += 1
            continue

        if record_type in KNOWN_METADATA_TYPES:
            stats[f"metadata_{record_type}"] += 1
            if record_type == "attachment":
                stats["attachment_records"] += 1
            if record_type in COMPRESSION_TYPES or (
                isinstance(record.get("subtype"), str)
                and any(
                    word in record["subtype"].lower()
                    for word in ("compact", "summar")
                )
            ):
                stats["compression_records"] += 1
                add_limitation(
                    "会话包含压缩/摘要记录；未映射为原始消息，conversation 标 partial"
                )
            continue

        if record_type in COMPRESSION_TYPES:
            stats["compression_records"] += 1
            add_limitation(
                "会话包含压缩/摘要记录；未映射为原始消息，conversation 标 partial"
            )
            continue

        stats["unknown_records"] += 1
        unknown_types[str(record_type)] += 1

    flush_assistant()

    for item in results:
        block = item["block"]
        record = item["record"]
        call_id = block.get("tool_use_id")
        call = calls_by_id.get(call_id) if isinstance(call_id, str) else None
        raw_result = block.get("content")
        text, non_text = _result_text(raw_result)
        if non_text:
            unmapped_blocks["tool_result_non_text"] += non_text
        if not isinstance(call_id, str) or not call_id.strip():
            stats["tool_results_without_id"] += 1
            add_limitation("部分工具结果没有 tool_use_id，未补造 call_id")
            continue
        if call is None:
            stats["orphan_tool_results"] += 1
            excerpt, ref, truncated = _record_result(text, tool_results)
            if truncated:
                stats["tool_results_truncated"] += 1
            orphan_records.append(
                {
                    "tool_use_id": call_id,
                    "status": "error" if block.get("is_error") is True else "ok",
                    "approval": _approval(record.get("permissionDecision")),
                    "result_excerpt": excerpt,
                    "result_ref": ref,
                    "native_ref": record.get("uuid"),
                }
            )
            continue
        if call.get("result_excerpt") is not None or call.get("result_ref") is not None:
            stats["duplicate_tool_results"] += 1
            add_limitation(
                f"同一 call_id 有 {stats['duplicate_tool_results']} 条重复结果；只保留首次结果"
            )
            continue
        excerpt, ref, truncated = _record_result(text, tool_results)
        call["result_excerpt"] = excerpt
        call["result_ref"] = ref
        call["result_call_id"] = call_id
        call["status"] = "error" if block.get("is_error") is True else "ok"
        approval = _approval(record.get("permissionDecision"))
        call["approval"] = approval
        decision_counts[approval] += 1
        stats["tool_calls_with_result"] += 1
        if truncated:
            stats["tool_results_truncated"] += 1
            add_limitation(
                "部分工具结果超过 512KB；result_ref 只保存截断后的内容"
            )

    if stats["metadata_api-request-blob"]:
        add_limitation(
            f"{stats['metadata_api-request-blob']} 条 api-request-blob 请求快照未映射；"
            "role=system 的 blob 不作为原生 system prompt"
        )
    if stats["attachment_records"]:
        add_limitation(
            f"{stats['attachment_records']} 条 attachment 是系统注入上下文，未作为用户消息"
        )
    if stats["thinking_blocks"]:
        add_limitation(
            f"{stats['thinking_blocks']} 个 thinking 块未映射到会话正文"
        )
    if stats["unknown_records"]:
        names = "、".join(
            f"{name}×{count}" for name, count in sorted(unknown_types.items())
        )
        add_limitation(f"未知记录类型 {stats['unknown_records']} 条：{names}；不映射、不猜测")
    if stats["sidechain_records"]:
        add_limitation(
            f"{stats['sidechain_records']} 条 sidechain 记录；子代理拓扑不可用，未摊平进主会话"
        )
    if stats["orphan_tool_results"]:
        add_limitation(
            f"{stats['orphan_tool_results']} 条工具结果没有配对调用；只进 orphan 证据"
        )
    if stats["tool_results_without_id"]:
        add_limitation(
            f"{stats['tool_results_without_id']} 条工具结果缺少 tool_use_id"
        )
    if stats["tool_calls_without_id"] or stats["tool_calls_without_name"]:
        add_limitation("部分工具调用缺少真实 call_id/name；未生成 ID")
    if unmapped_blocks:
        names = "、".join(
            f"{name}×{count}" for name, count in sorted(unmapped_blocks.items())
        )
        add_limitation(f"未映射内容块：{names}")

    for turn in turns:
        turn["turn_id"] = "CT-" + pc.sha256_bytes(
            f"{session_id}:{turn['ordinal']}".encode("utf-8")
        )[:12].upper()
    if orphan_records:
        lines = [
            json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            for row in orphan_records
        ]
        tool_results[ORPHAN_FILE] = ("\n".join(lines) + "\n").encode("utf-8")
    if sidechain_lines:
        lines = [
            json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            for row in sidechain_lines
        ]
        tool_results[SIDECHAIN_FILE] = ("\n".join(lines) + "\n").encode("utf-8")

    stats["mapped_message_turns"] = stats["user_messages"] + stats["assistant_messages"]
    stats["conversation_records"] = stats["user_records"] + stats["assistant_records"]
    stats["unmapped_message_records"] = max(
        0,
        stats["conversation_records"]
        - stats["user_message_records_mapped"]
        - stats["assistant_records_mapped"]
        - stats["tool_result_only_records"]
        - stats["sidechain_records"],
    )
    stats["untimed_records"] = (
        stats["untimed_user_messages"] + stats["untimed_assistant_groups"]
    )
    stats["models"] = dict(models)
    stats["approval_decisions"] = dict(decision_counts)
    stats["block_types"] = dict(block_types)
    stats["unknown_record_types"] = dict(unknown_types)
    stats["unmapped_block_types"] = dict(unmapped_blocks)
    stats["orphan_tool_results"] = int(stats["orphan_tool_results"])
    detail = {
        "schema_version": SESSION_DETAIL_SCHEMA,
        "id": session_id,
        "file": loaded["path"],
        "sha256": loaded["sha256"],
        "size": loaded["size"],
        "version": loaded["version"],
        "versions": loaded["versions"],
        "records": loaded["record_count"],
        "conversation_records": stats["conversation_records"],
        "record_types": dict(Counter(record.get("type") for record in records)),
        "unknown_record_types": dict(unknown_types),
        "user_records": stats["user_records"],
        "assistant_records": stats["assistant_records"],
        "user_messages": stats["user_messages"],
        "assistant_messages": stats["assistant_messages"],
        "thinking_blocks": stats["thinking_blocks"],
        "attachment_records": stats["attachment_records"],
        "sidechain_records": stats["sidechain_records"],
        "compression_records": stats["compression_records"],
        "block_types": dict(block_types),
        "models": sorted(models),
        "mixed_models": len(models) > 1,
        "approval_decisions": dict(decision_counts),
        "tool_calls": stats["tool_calls"],
        "tool_result_blocks": stats["tool_result_blocks"],
        "tool_calls_with_result": stats["tool_calls_with_result"],
        "orphan_tool_results": stats["orphan_tool_results"],
        "untimed_records": stats["untimed_user_messages"]
        + stats["untimed_assistant_groups"],
        "empty_user_messages": stats["empty_user_messages"],
        "limitations": limitations,
    }
    return turns, tool_results, dict(stats), detail, limitations


# ---------------------------------------------------------------------------
# Agent / manifest
# ---------------------------------------------------------------------------

EXCLUDED_MISSING = [
    "agent_identity",
    "system_prompt",
    "goals",
    "capabilities",
]


def claude_model_block(loaded: dict, stats: dict) -> dict:
    models = sorted(stats.get("models") or {})
    if len(models) == 1:
        return {"provider": "Anthropic", "name": models[0], "known": True}
    if len(models) > 1:
        return {"provider": "Anthropic", "name": "mixed", "known": False}
    return {"provider": "Anthropic", "name": "unknown", "known": False}


def build_claude_agent(loaded: dict, stats: dict) -> dict:
    session_id = loaded["session_id"]
    model = claude_model_block(loaded, stats)
    return {
        "agent_id": "ap-claude-" + pc.sha256_bytes(session_id.encode("utf-8"))[:12],
        "display_name": f"Claude Code 会话 {session_id[:8]}",
        "display_name_source": "generated",
        "role": "unknown",
        "goals": [],
        "source_host": {
            "tool": "Claude Code",
            "product": "Claude Code",
            "version": loaded["version"],
        },
        "model": model,
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_claude_manifest(
    loaded: dict,
    stats: dict,
    checksums: dict,
    created_at: str,
    *,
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
) -> dict:
    conversation_status = (
        "missing"
        if stats["mapped_message_turns"] == 0
        else (
            "full"
            if not (
                stats["unknown_records"]
                or stats["compression_records"]
                or stats["sidechain_records"]
                or stats["unmapped_message_records"]
                or stats["unmapped_block_types"]
                or stats["thinking_blocks"]
                or stats["untimed_records"]
                or stats["empty_user_messages"]
            )
            else "partial"
        )
    )
    tool_trace_status = (
        "missing"
        if stats["tool_calls"] == 0
        else ("full" if stats["tool_calls"] == stats["tool_calls_with_result"] else "partial")
    )
    tool_results_status = (
        "missing"
        if stats["tool_calls"] == 0
        else ("full" if stats["tool_calls_with_result"] == stats["tool_calls"] else "partial")
    )
    approvals_with_decision = sum(stats.get("approval_decisions", {}).values())
    if stats["tool_calls"] == 0:
        approvals_status = "missing"
    elif approvals_with_decision == 0:
        approvals_status = "missing"
    elif approvals_with_decision >= stats["tool_calls"]:
        approvals_status = "full"
    else:
        approvals_status = "partial"
    model = claude_model_block(loaded, stats)
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "claude_session_jsonl",
            "missing": list(EXCLUDED_MISSING),
        },
        "conversation": {
            "status": conversation_status,
            "source": "claude_session_jsonl.user/assistant",
        },
        "tool_trace": {
            "status": tool_trace_status,
            "source": "claude_session_jsonl.message.content.tool_use",
            "unmapped_item_types": sorted(stats.get("unmapped_block_types") or {}),
        },
        "tool_results": {
            "status": tool_results_status,
            "source": "claude_session_jsonl.message.content.tool_result",
            **(
                {"missing": ["tool_results_without_pair"]}
                if stats["orphan_tool_results"]
                else {}
            ),
        },
        "approvals": {
            "status": approvals_status,
            "source": (
                "claude_session_jsonl.user.permissionDecision"
                if approvals_status != "missing"
                else "no_item_level_decision"
            ),
            **(
                {"missing": ["item_level_approval"]}
                if approvals_status == "missing"
                else {}
            ),
        },
        "runtime_git": {
            "status": (
                "missing"
                if runtime_git == "missing"
                else (
                    {"full": "full", "partial": "partial"}.get(
                        runtime_git, "unavailable"
                    )
                    if runtime_git_capture
                    else "missing"
                )
            ),
            "source": runtime_git_source if runtime_git != "missing" else "none",
            **({"origin": runtime_git_origin} if runtime_git_origin else {}),
            **(
                {"historical_match": runtime_git_historical_match}
                if runtime_git_historical_match is not None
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
                "detach_process_environment" if runtime_env != "missing" else "none"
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
            "status": "missing",
            "source": "claude_session_has_no_verified_system_prompt",
            "missing": ["native_system_prompt"],
        },
        "model": {
            "status": "known" if model["known"] else "missing",
            "source": "claude_session_jsonl.message.model",
            **(
                {"missing": ["mixed_models"]}
                if not model["known"] and model["name"] == "mixed"
                else {}
            ),
        },
    }
    source = {
        "kind": "claude",
        "tool": "Claude Code",
        "product": "Claude Code",
        "version": loaded["version"],
    }
    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-claude-"
        + pc.sha256_bytes(str(loaded["session_id"]).encode("utf-8"))[:12],
        "created_at": created_at,
        "source": source,
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": conversation_status,
            "tool_calls": (
                "missing"
                if stats["tool_calls"] == 0
                else (
                    "full"
                    if tool_trace_status == "full" and tool_results_status == "full"
                    else "partial"
                )
            ),
            "runtime_git": runtime_git,
            "runtime_env": runtime_env,
            "system_prompt": "missing",
            "model": "known" if model["known"] else "unknown",
            "layers": layers,
        },
        "checksums": checksums,
    }
    if overlay is not None:
        manifest["overlay"] = overlay
    return manifest


# ---------------------------------------------------------------------------
# Read-only probe
# ---------------------------------------------------------------------------


def _source_hash_scope(home: Path | None, session_file: Path | None) -> dict:
    """Hash source files without copying them into the probe."""
    scope: dict[str, str] = {}
    if session_file is not None:
        scope[str(Path(session_file).resolve())] = pc.sha256_file(session_file)
    if home is not None and Path(home).is_dir():
        count = 0
        for path in sorted(Path(home).rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            count += 1
            if count > 2000:
                break
            try:
                scope[str(path.resolve())] = pc.sha256_file(path)
            except OSError:
                continue
    return scope


def probe_claude(
    claude_home: str | Path | None = None,
    session_id: str | None = None,
    *,
    session_file: str | Path | None = None,
    claude_bin: str | Path | None = None,
) -> dict:
    """Build the S0 probe report and per-session structure statistics."""
    home = resolve_claude_home(claude_home)
    cli = detect_claude_cli(claude_bin)
    limitations: list[str] = []
    sessions, session_limitations = enumerate_sessions(home)
    limitations.extend(session_limitations)
    try:
        before_hashes = _source_hash_scope(
            home,
            Path(session_file) if session_file is not None else None,
        )
    except OSError as exc:
        before_hashes = {}
        limitations.append(f"源哈希读取失败: {exc}")
    probe = {
        "schema_version": PROBE_SCHEMA,
        "generated_at": pc.now_iso(),
        "cli": cli,
        "home": {"path": str(home.resolve()), "exists": home.is_dir()},
        "layout": {
            "verified": False,
            "supported": [],
            "unverified": [],
            "unsupported": [],
        },
        "session": {
            "id": None,
            "records": 0,
            "unknown_records": 0,
            "tool_calls": 0,
            "tool_results": 0,
            "subagents": 0,
            "sessions": len(sessions),
        },
        "capabilities": {
            "resume": "unverified",
            "mcp_config": "unverified",
            "system_prompt": "unverified",
            "approvals": "unverified",
            "subagents": "unverified",
            "compaction": "unverified",
            "model": "unverified",
            "title": "unverified",
        },
        "limitations": limitations,
        "source_hashes": {},
    }

    selected_path: Path | None = None
    if session_file is not None:
        selected_path = Path(session_file)
    elif session_id is not None:
        try:
            selected_path = find_session_file(home, session_id)
        except ClaudeSourceError as exc:
            limitations.append(str(exc))
            probe["limitations"] = limitations
            try:
                after = _source_hash_scope(home, None)
            except OSError:
                after = {}
            probe["source_hashes"] = {
                "before": before_hashes,
                "after": after,
                "unchanged": before_hashes == after,
            }
            return {"probe": probe, "sessions": sessions, "session_detail": None}

    loaded = None
    detail = None
    if selected_path is not None:
        try:
            loaded = parse_session_file(selected_path, session_id=session_id)
        except ClaudeSourceError as exc:
            limitations.append(str(exc))
            probe["limitations"] = limitations
            try:
                after = _source_hash_scope(home, selected_path)
            except OSError:
                after = {}
            probe["source_hashes"] = {
                "before": before_hashes,
                "after": after,
                "unchanged": before_hashes == after,
            }
            return {"probe": probe, "sessions": sessions, "session_detail": None}
        _, _, stats, detail, turn_limitations = build_claude_turns(loaded)
        limitations.extend(turn_limitations)
        probe["session"] = {
            "id": loaded["session_id"],
            "file": loaded["path"],
            "records": loaded["record_count"],
            "conversation_records": stats["conversation_records"],
            "unknown_records": stats["unknown_records"],
            "tool_calls": stats["tool_calls"],
            "tool_results": stats["tool_result_blocks"],
            "orphan_tool_results": stats["orphan_tool_results"],
            "subagents": stats["sidechain_records"],
            "messages": stats["mapped_message_turns"],
            "models": stats["models"],
        }
        probe["layout"] = {
            "verified": True,
            "supported": [
                "projects/<group>/<session-id>.jsonl",
                "jsonl_one_object_per_line",
                "message.content:string|blocks",
                "assistant.message.id_groups_blocks",
                "tool_use.id<->tool_result.tool_use_id",
                "user.permissionDecision",
                "isSidechain_field",
            ],
            "unverified": [
                "projects_group_naming",
                "subagents_topology",
                "compaction_records",
                "system_prompt_origin",
                "resume_behavior",
                "title_field",
            ],
            "unsupported": [],
        }
        probe["capabilities"]["approvals"] = (
            "verified" if any(stats["approval_decisions"].values()) else "unverified"
        )
        probe["capabilities"]["subagents"] = (
            "verified" if stats["sidechain_records"] else "unverified"
        )
        probe["capabilities"]["compaction"] = (
            "verified" if stats["compression_records"] else "unverified"
        )
        probe["capabilities"]["model"] = "verified"
        probe["capabilities"]["system_prompt"] = "unverified"
        probe["capabilities"]["title"] = "unverified"
        if stats["orphan_tool_results"]:
            limitations.append(
                f"{stats['orphan_tool_results']} 条工具结果没有配对调用；只进 orphan 证据"
            )
        if stats["unknown_records"]:
            limitations.append(
                f"未知记录类型 {stats['unknown_records']} 条；不映射、不猜测"
            )
        if stats["compression_records"]:
            limitations.append("存在压缩/摘要记录；conversation 标 partial")
        if stats["sidechain_records"]:
            limitations.append("存在 sidechain 记录；子代理拓扑不可用")
        if stats["models"] and len(stats["models"]) > 1:
            limitations.append(
                "同一会话出现多个 assistant 模型；model 不写 known"
            )
    else:
        # No explicit session: summarize all parseable sessions without
        # printing bodies. A single unparseable file does not hide the rest.
        aggregate = Counter()
        versions = Counter()
        for row in sessions:
            try:
                item = parse_session_file(row["path"])
                _, _, stats, _, _ = build_claude_turns(item)
            except ClaudeSourceError as exc:
                aggregate["unparseable_sessions"] += 1
                limitations.append(f"会话 {row['id']} 不可解析：{exc}")
                continue
            aggregate["records"] += item["record_count"]
            aggregate["conversation_records"] += stats["conversation_records"]
            aggregate["unknown_records"] += stats["unknown_records"]
            aggregate["tool_calls"] += stats["tool_calls"]
            aggregate["tool_results"] += stats["tool_result_blocks"]
            aggregate["subagents"] += stats["sidechain_records"]
            versions[item["version"]] += 1
        probe["session"].update(
            {
                "records": aggregate["records"],
                "conversation_records": aggregate["conversation_records"],
                "unknown_records": aggregate["unknown_records"],
                "tool_calls": aggregate["tool_calls"],
                "tool_results": aggregate["tool_results"],
                "subagents": aggregate["subagents"],
                "versions": dict(versions),
                "unparseable_sessions": aggregate["unparseable_sessions"],
            }
        )
        probe["layout"]["verified"] = bool(sessions) and aggregate["unparseable_sessions"] == 0
        probe["layout"]["supported"] = (
            ["projects/<group>/<session-id>.jsonl", "jsonl_one_object_per_line"]
            if sessions
            else []
        )
        probe["layout"]["unverified"] = (
            ["subagents_topology", "compaction_records", "system_prompt_origin"]
            if sessions
            else []
        )
        probe["layout"]["unsupported"] = []

    if not cli["found"]:
        limitations.append(
            "未找到 Claude CLI（PATH/CLAUDE_BIN）；版本与 MCP 配置面未验证"
        )
    else:
        if cli.get("mcp_help_mentions_project_config") is not None:
            try:
                from claude_integrations import probe_config_surface

                surface = probe_config_surface(cli["path"], runner=None)
            except Exception as exc:  # pragma: no cover - defensive
                surface = {"status": "unverified", "reason": str(exc)}
            probe["capabilities"]["mcp_config"] = surface.get("status", "unverified")
            probe["mcp_surface"] = surface
        help_text = ""
        try:
            temp_home = Path(tempfile.mkdtemp(prefix="claude-help-home-"))
            try:
                help_result = run_claude_cli(
                    cli["path"], ["--help"], config_dir=temp_home, timeout=30
                )
                help_text = (help_result.get("stdout") or "") + (
                    help_result.get("stderr") or ""
                )
            finally:
                shutil.rmtree(temp_home, ignore_errors=True)
        except Exception:
            help_text = ""
        if help_text:
            probe["capabilities"]["resume"] = (
                "unverified" if "--resume" in help_text else "unsupported"
            )
    probe["limitations"] = list(dict.fromkeys(limitations))
    try:
        after = _source_hash_scope(home, selected_path)
    except OSError:
        after = {}
    probe["source_hashes"] = {
        "before": before_hashes,
        "after": after,
        "unchanged": before_hashes == after,
    }
    return {
        "probe": probe,
        "sessions": sessions,
        "session_detail": detail,
        "loaded": loaded,
    }


def write_probe_evidence(out_dir: str | Path, result: dict) -> dict:
    """Write ``probe.json``, ``sessions.json`` and one session detail file."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    probe = result["probe"]
    sessions_doc = {
        "schema_version": SESSION_INDEX_SCHEMA,
        "generated_at": pc.now_iso(),
        "home": probe["home"],
        "session_count": len(result["sessions"]),
        "sessions": result["sessions"],
    }
    files = []
    pc.write_json_atomic(out / "probe.json", probe)
    files.append("probe.json")
    pc.write_json_atomic(out / "sessions.json", sessions_doc)
    files.append("sessions.json")
    detail = result.get("session_detail")
    if detail is not None:
        name = f"session-{detail['id']}.json"
        pc.write_json_atomic(out / name, detail)
        files.append(name)
    return {"files": files, "out": str(out.resolve())}
