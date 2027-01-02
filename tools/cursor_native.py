"""Read-only Cursor local session adapter.

Hard safety rules enforced here:
- `globalStorage/state.vscdb` is NEVER copied.  It is opened with
  `file:...?mode=ro` URI only.
- `cursorDiskKV` is only queried with indexed primary-key text ranges:
  `WHERE key >= 'composerData:' AND key < 'composerData;'` and
  `WHERE key >= ? AND key < ? ORDER BY key` for `bubbleId:<id>:` .. `bubbleId:<id>;`.
- `agentKv:*`, `checkpointId:*`, `LIKE`, and full-table scans are never issued.
- `workspaceStorage/*/state.vscdb` is also opened read-only and only reads the
  two known ItemTable keys.
- If `globalStorage/state.vscdb` is missing, `~/.cursor/projects/*/agent-transcripts`
  JSONL files are used as a documented fallback (`source_layer="agent_transcripts_jsonl"`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402
import reliability as rl  # noqa: E402

SOURCE_ID = "cursor"
SOURCE_LABEL = "Cursor"
PROBE_SCHEMA = "agentpassport.cursor_probe.v0"
SESSION_DETAIL_SCHEMA = "agentpassport.cursor_session_detail.v0"

MAX_TOOL_RESULT_BYTES = 512_000
TOOL_RESULT_FILE_THRESHOLD = 2000
TOOL_RESULT_EXCERPT_CHARS = 400
TOOL_RESULT_DIR = "session/tool_results"
HASH_FULL_LIMIT_BYTES = 16 * 1024 * 1024

TITLE_MAX_CHARS = 120
PREVIEW_MAX_CHARS = 80
FIRST_MESSAGE_TITLE_CHARS = 24

EXCLUDED_MISSING = [
    "agent_identity",
    "system_prompt",
    "goals",
    "capabilities",
]

COMPOSER_RANGE_SQL = (
    "SELECT key, value FROM cursorDiskKV "
    "WHERE key >= 'composerData:' AND key < 'composerData;'"
)
BUBBLE_RANGE_SQL = (
    "SELECT key, value FROM cursorDiskKV "
    "WHERE key >= ? AND key < ? ORDER BY key"
)
WORKSPACE_ITEM_SQL = (
    "SELECT key, value FROM ItemTable WHERE key IN "
    "('composer.composerData', 'workbench.panel.aichat.view.aichat.chatdata')"
)

_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$"
)


class CursorSourceError(RuntimeError):
    """A Cursor source could not be read without guessing."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Paths / CLI
# ---------------------------------------------------------------------------


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _default_user_dir(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    if sys.platform.startswith("win"):
        appdata = env.get("APPDATA")
        if appdata:
            return Path(appdata) / "Cursor" / "User"
        return Path.home() / "AppData" / "Roaming" / "Cursor" / "User"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Cursor" / "User"
    return Path.home() / ".config" / "Cursor" / "User"


def resolve_cursor_user_dir(explicit: str | Path | None = None, env: dict | None = None) -> Path:
    """Resolve the Cursor User directory: explicit / CURSOR_USER_DIR / platform default."""
    env = os.environ if env is None else env
    if explicit:
        path = Path(explicit).expanduser()
    else:
        env_value = env.get("CURSOR_USER_DIR")
        path = Path(env_value).expanduser() if env_value else _default_user_dir(env)
    try:
        if not ((path / "globalStorage").is_dir() or (path / "workspaceStorage").is_dir()):
            nested = path / "User"
            if (nested / "globalStorage").is_dir() or (nested / "workspaceStorage").is_dir():
                return nested
    except OSError:
        pass
    return path


def resolve_cursor_cli_home(explicit: str | Path | None = None, env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    if explicit:
        return Path(explicit).expanduser()
    for key in ("CURSOR_CLI_HOME", "CURSOR_TRANSCRIPT_HOME"):
        value = env.get(key)
        if value:
            return Path(value).expanduser()
    return Path.home() / ".cursor"


def detect_cursor_cli(explicit: str | Path | None = None) -> dict:
    candidates: list[tuple[str, Path]] = []
    if explicit:
        candidates.append(("explicit", Path(explicit).expanduser()))
    for name in ("cursor", "cursor.cmd"):
        found = shutil.which(name)
        if found:
            candidates.append(("path", Path(found)))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for rel in (
            ("Programs", "cursor", "Cursor.exe"),
            ("Programs", "Cursor", "Cursor.exe"),
        ):
            candidates.append(("local_app_data", Path(local).joinpath(*rel)))
    home = Path.home()
    for rel in (
        (".local", "bin", "cursor"),
        ("Applications", "Cursor.app", "Contents", "MacOS", "Cursor"),
    ):
        candidates.append(("home", home.joinpath(*rel)))
    seen: set[str] = set()
    for kind, path in candidates:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if path.is_file():
                return {
                    "found": True,
                    "path": str(path),
                    "kind": kind,
                    "version": None,
                    "launchable": True,
                }
        except OSError:
            continue
    return {"found": False, "path": None, "kind": None, "version": None, "launchable": False}


def _transcript_files(cli_home: Path) -> list[tuple[Path, str, str]]:
    result: list[tuple[Path, str, str]] = []
    projects = cli_home / "projects"
    if not _is_dir(projects):
        return result
    try:
        for project_dir in sorted(projects.iterdir()):
            if not project_dir.is_dir():
                continue
            folder = project_dir / "agent-transcripts"
            if not _is_dir(folder):
                continue
            try:
                candidates = list(folder.glob("*.jsonl")) + list(folder.glob("*/*.jsonl"))
            except OSError:
                continue
            for path in candidates:
                if not _is_file(path):
                    continue
                result.append((path, path.stem, project_dir.name))
    except OSError:
        return result
    return result


def detect_cursor(explicit: str | Path | None = None, env: dict | None = None) -> dict:
    user_dir = resolve_cursor_user_dir(explicit, env)
    cli_home = resolve_cursor_cli_home(None, env)
    db = user_dir / "globalStorage" / "state.vscdb"
    ws_root = user_dir / "workspaceStorage"
    has_ws = False
    if _is_dir(ws_root):
        try:
            has_ws = any(item.is_dir() for item in ws_root.iterdir())
        except OSError:
            has_ws = False
    transcripts = _transcript_files(cli_home)
    # Honest detection: Cursor desktop is only reported as found when the
    # resolved User directory exists on disk.  JSONL transcripts remain usable
    # by scan_sessions() as an explicit fallback layer, but must not make a
    # machine without %APPDATA%\Cursor look like an installed desktop client.
    found = _is_dir(user_dir)
    return {
        "found": found,
        "home": str(user_dir),
        "path": str(user_dir),
        "user_dir": str(user_dir),
        "global_storage_db": str(db),
        "global_storage_db_found": _is_file(db),
        "workspace_storage": str(ws_root),
        "workspace_storage_found": has_ws,
        "cli_home": str(cli_home),
        "transcript_count": len(transcripts),
        "cli": detect_cursor_cli(),
    }


def _iso_mtime(path: Path) -> str:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = 0
    return datetime.fromtimestamp(stamp, tz=timezone.utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# URI / timestamp / redaction helpers
# ---------------------------------------------------------------------------


def _decode_workspace_uri(value) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.lower().startswith("file:"):
        parsed = urlparse(text)
        raw = unquote(parsed.path or "")
        if parsed.netloc and parsed.netloc.lower() not in ("", "localhost"):
            raw = "//" + parsed.netloc + raw
        if re.match(r"^/[A-Za-z]:[/\\]", raw):
            raw = raw[1:]
        if not raw:
            return None
        try:
            return str(Path(raw))
        except (OSError, ValueError):
            return raw
    if re.match(r"^[A-Za-z]:[/\\]", text) or text.startswith("\\\\"):
        try:
            return str(Path(text))
        except (OSError, ValueError):
            return text
    return None


def normalize_timestamp(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 1e11:
            number = number / 1000.0
        try:
            return (
                datetime.fromtimestamp(number, tz=timezone.utc)
                .replace(microsecond=0)
                .isoformat()
            )
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _TS_RE.match(text)
    if match:
        date_part, time_part, frac, tz_part = match.groups()
        if not tz_part:
            return None
        tz = tz_part
        if tz != "Z":
            if re.match(r"^[+-]\d{2}$", tz):
                tz = tz + ":00"
            elif re.match(r"^[+-]\d{2}\d{2}$", tz):
                tz = tz[:3] + ":" + tz[3:]
        frac_part = ""
        if frac:
            frac_part = "." + frac[:6].ljust(6, "0")
            frac_part = frac_part.rstrip("0")
            if frac_part == ".":
                frac_part = ""
        return f"{date_part}T{time_part}{frac_part}{tz}"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.isoformat()


def redact_text_only(text: str | None) -> str | None:
    if text is None:
        return None
    return rl.redact_text_only(str(text))


def _redact(text: str | None, path: str = "text") -> tuple[str | None, Counter]:
    if text is None:
        return None, Counter()
    result = rl.redact_text(str(text), path)
    return result["text"], Counter(result.get("counts") or {})


def _merge_counts(target: Counter, extra) -> None:
    for key, value in dict(extra).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            target[key] += int(value)


def _clean_title(value, limit: int = TITLE_MAX_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\r", " ").replace("\n", " ").split()).strip()
    if not text:
        return ""
    text = redact_text_only(text) or ""
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _clean_preview(value, limit: int = PREVIEW_MAX_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\r", " ").replace("\n", " ").split()).strip()
    if not text:
        return ""
    text = redact_text_only(text) or ""
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return text


def _first_chars(text: str, limit: int = FIRST_MESSAGE_TITLE_CHARS) -> str:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ""
    if len(cleaned) > limit:
        return cleaned[:limit].rstrip() + "…"
    return cleaned


def _text_value(value) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
        return "\n".join(parts) if parts else None
    return None


def _decode_db_value(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _parse_json_maybe(value):
    text = _decode_db_value(value).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, str) and parsed.strip()[:1] in ("{", "["):
        try:
            again = json.loads(parsed)
            return again
        except json.JSONDecodeError:
            return parsed
    return parsed


def _record_result(
    text: str | None,
    tool_results: dict,
    redactions: Counter,
    path: str = "tool_result",
) -> tuple[str | None, str | None, bool]:
    if text is None:
        return None, None, False
    redacted, counts = _redact(text, path)
    _merge_counts(redactions, counts)
    data = redacted.encode("utf-8")
    truncated = len(data) > MAX_TOOL_RESULT_BYTES
    if truncated:
        data = data[:MAX_TOOL_RESULT_BYTES]
        redacted = data.decode("utf-8", errors="ignore")
        data = redacted.encode("utf-8")
    if len(redacted) > TOOL_RESULT_FILE_THRESHOLD:
        digest = pc.sha256_bytes(data)
        relative = f"{TOOL_RESULT_DIR}/{digest}.txt"
        tool_results[relative] = data
        excerpt = redacted[:TOOL_RESULT_EXCERPT_CHARS]
        if len(redacted) > TOOL_RESULT_EXCERPT_CHARS:
            excerpt += "..."
        return excerpt, relative, truncated
    return redacted, None, truncated


def _tool_args(value, redactions: Counter, path: str) -> tuple[dict, bool]:
    if value is None:
        return {}, False
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}, False
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            value = parsed
        else:
            redacted, counts = _redact(value, path)
            _merge_counts(redactions, counts)
            return {"raw": redacted}, True
    if not isinstance(value, dict):
        redacted = rl.redact_structure(value, path=path)
        _merge_counts(redactions, redacted.get("counts") or {})
        return {"raw": redacted["value"]}, True
    redacted = rl.redact_structure(value, path=path)
    _merge_counts(redactions, redacted.get("counts") or {})
    return redacted["value"], False


def _approval_from_decision(value) -> str:
    if value is None:
        return "unknown"
    text = str(value).strip().lower()
    if not text:
        return "unknown"
    if text in (
        "accepted",
        "accept",
        "approved",
        "approve",
        "allow",
        "allowed",
        "yes",
        "allowed_once",
        "allowed_always",
        "user_approved",
    ):
        return "user_approved"
    if text in (
        "rejected",
        "reject",
        "denied",
        "deny",
        "declined",
        "no",
        "cancelled",
        "canceled",
        "user_rejected",
    ):
        return "denied"
    return "unknown"


def _tool_status(tool_data: dict, result_present: bool) -> str:
    raw = tool_data.get("status")
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in ("ok", "success", "succeeded", "completed", "done"):
            return "ok"
        if lowered in ("error", "failed", "failure", "cancelled", "timeout"):
            return "error"
    error = tool_data.get("error")
    if error not in (None, "", False):
        return "error"
    if result_present:
        return "ok"
    return "unknown"


def _result_text(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _parse_tool_former_data(value, limitations: list[str] | None = None) -> dict | None:
    if value is None:
        return None
    data = value
    if isinstance(data, str):
        text = data.strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            if limitations is not None:
                limitations.append("存在无法解析的 toolFormerData JSON；该气泡未映射工具调用")
            return None
    if not isinstance(data, dict):
        return None
    if not data:
        return None
    return data


# ---------------------------------------------------------------------------
# Read-only SQLite access (no DB copy)
# ---------------------------------------------------------------------------


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    if not _is_file(db_path):
        raise CursorSourceError(
            "source_unavailable",
            "Cursor state.vscdb 不存在。",
            {"file": str(db_path)},
        )
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as exc:
        raise CursorSourceError(
            "source_unavailable",
            "Cursor 数据库只读打开失败；绝不复制大库或改写源库。",
            {"file": str(db_path), "error": str(exc)},
        ) from exc


def _log_query(query_log: list | None, sql: str, params: list | tuple = ()) -> None:
    if query_log is None:
        return
    query_log.append({"sql": sql, "params": [str(p) for p in params]})


def _table_exists(conn: sqlite3.Connection, name: str, query_log: list | None = None) -> bool:
    sql = "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1"
    _log_query(query_log, sql, [name])
    row = conn.execute(sql, (name,)).fetchone()
    return row is not None


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------------------
# Workspace mapping (workspaceStorage)
# ---------------------------------------------------------------------------


def _read_workspace_mapping(
    user_dir: Path,
    query_log: list | None,
    limitations: list[str],
) -> tuple[dict[str, dict], list[str]]:
    mapping: dict[str, dict] = {}
    files_used: list[str] = []
    ws_root = user_dir / "workspaceStorage"
    if not _is_dir(ws_root):
        return mapping, files_used
    try:
        dirs = sorted(item for item in ws_root.iterdir() if item.is_dir())
    except OSError as exc:
        limitations.append(f"workspaceStorage 枚举失败: {exc}")
        return mapping, files_used
    for ws_dir in dirs:
        workspace_json = ws_dir / "workspace.json"
        project_path = None
        project = None
        if _is_file(workspace_json):
            files_used.append(f"workspaceStorage/{ws_dir.name}/workspace.json")
            obj = _read_json_file(workspace_json)
            if isinstance(obj, dict):
                for key in ("folder", "workspace", "workspaceFolder"):
                    if key in obj:
                        decoded = _decode_workspace_uri(obj.get(key))
                        if decoded:
                            project_path = decoded
                            break
        if project_path:
            try:
                root = pc.resolve_project_root(project_path)
                project_path = str(root)
                project = root.name or project_path
            except (OSError, ValueError):
                project = Path(project_path).name or project_path
        workspace_title = ""
        composers: list[dict] = []
        state_db = ws_dir / "state.vscdb"
        if _is_file(state_db):
            files_used.append(f"workspaceStorage/{ws_dir.name}/state.vscdb")
            conn = None
            try:
                conn = _connect_ro(state_db)
                if _table_exists(conn, "ItemTable", query_log):
                    _log_query(query_log, WORKSPACE_ITEM_SQL)
                    rows = conn.execute(WORKSPACE_ITEM_SQL).fetchall()
                    for row in rows:
                        data = _parse_json_maybe(row["value"])
                        if not isinstance(data, dict):
                            continue
                        for key in ("name", "title", "workspaceName"):
                            value = data.get(key)
                            if isinstance(value, str) and value.strip() and not workspace_title:
                                workspace_title = _clean_title(value)
                        all_items = data.get("allComposers")
                        if not isinstance(all_items, list):
                            all_items = data.get("composers")
                        if isinstance(all_items, list):
                            for item in all_items:
                                if isinstance(item, dict):
                                    composers.append(item)
                        single = data.get("composerId") or data.get("id")
                        if isinstance(single, str) and single.strip():
                            composers.append(data)
            except (sqlite3.Error, CursorSourceError) as exc:
                limitations.append(
                    f"workspaceStorage/{ws_dir.name}/state.vscdb 读取失败（不影响其他工作区）：{exc}"
                )
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
        for item in composers:
            cid = item.get("composerId") or item.get("id")
            if not isinstance(cid, str) or not cid.strip():
                continue
            cid = cid.strip()
            name = item.get("name") or item.get("title")
            title = _clean_title(name) if isinstance(name, str) else ""
            mapping[cid] = {
                "project_path": project_path,
                "project": project,
                "workspace_title": title or workspace_title,
                "workspace_key": ws_dir.name,
            }
    return mapping, files_used


# ---------------------------------------------------------------------------
# Dictionary parsing
# ---------------------------------------------------------------------------


def _bubble_sort_key(item: dict) -> tuple:
    raw = item.get("createdAt")
    created = normalize_timestamp(raw)
    numeric = 0.0
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        numeric = float(raw)
    elif created:
        try:
            numeric = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
        except ValueError:
            numeric = 0.0
    return (numeric, str(item.get("_bubble_id") or ""))


def _parse_bubble_record(
    bubble_id: str,
    data: dict,
    *,
    native_id: bool,
    limitations: list[str],
) -> dict:
    btype = data.get("type")
    role_raw = data.get("role")
    if btype == 1 or role_raw == "user":
        role = "user"
    elif btype == 2 or role_raw == "assistant":
        role = "assistant"
    elif role_raw in ("user", "assistant"):
        role = role_raw
    else:
        role = None
    text = _text_value(data.get("text"))
    if text is None:
        text = _text_value(data.get("rawText"))
    created = normalize_timestamp(
        data.get("createdAt")
        if data.get("createdAt") is not None
        else (data.get("created_at") if data.get("created_at") is not None else data.get("timestamp"))
    )
    tool_data = _parse_tool_former_data(data.get("toolFormerData"), limitations)
    relevant_files = data.get("relevantFiles")
    relevant_count = len(relevant_files) if isinstance(relevant_files, list) else 0
    token_count = data.get("tokenCount")
    if not isinstance(token_count, int) or isinstance(token_count, bool):
        token_count = None
    return {
        "_bubble_id": bubble_id,
        "native_id": bubble_id if native_id and bubble_id else None,
        "role": role,
        "type": btype,
        "text": text,
        "createdAt": created,
        "toolFormerData": tool_data,
        "relevantFilesCount": relevant_count,
        "tokenCount": token_count,
        "rawBubbleId": bubble_id,
    }


def _bubble_id_from_key(key: str, cid: str) -> str:
    prefix = f"bubbleId:{cid}:"
    if isinstance(key, str) and key.startswith(prefix):
        return key[len(prefix):]
    if isinstance(key, str) and key.startswith("bubbleId:"):
        parts = key.split(":", 2)
        if len(parts) == 3:
            return parts[2]
    return str(key or "")


def _load_bubbles_for_composer(
    conn: sqlite3.Connection,
    cid: str,
    query_log: list | None,
    limitations: list[str],
) -> tuple[dict[str, dict], list[tuple[str, dict]], int]:
    """Return (by_id, ordered_rows, invalid_count) using only an indexed range scan."""
    start = f"bubbleId:{cid}:"
    end = f"bubbleId:{cid};"
    _log_query(query_log, BUBBLE_RANGE_SQL, [start, end])
    by_id: dict[str, dict] = {}
    ordered: list[tuple[str, dict]] = []
    invalid = 0
    for row in conn.execute(BUBBLE_RANGE_SQL, (start, end)).fetchall():
        key = _decode_db_value(row["key"])
        data = _parse_json_maybe(row["value"])
        if not isinstance(data, dict):
            invalid += 1
            continue
        bid = _bubble_id_from_key(key, cid)
        by_id[bid] = data
        ordered.append((bid, data))
    if invalid:
        limitations.append(f"{cid} 有 {invalid} 条 bubbleId 记录无法解析；未猜测内容")
    return by_id, ordered, invalid


def _assemble_bubbles(
    composer: dict,
    cid: str,
    conn: sqlite3.Connection | None,
    query_log: list | None,
    limitations: list[str],
) -> list[dict]:
    headers = composer.get("fullConversationHeadersOnly")
    if isinstance(headers, list) and headers:
        if conn is None:
            limitations.append(f"{cid} 仅有气泡头但无法读取 bubbleId（数据库不可用）")
            return []
        by_id, _ordered, _invalid = _load_bubbles_for_composer(conn, cid, query_log, limitations)
        records: list[dict] = []
        missing = 0
        invalid_headers = 0
        for header in headers:
            if isinstance(header, dict):
                bid = header.get("bubbleId") or header.get("id")
            elif isinstance(header, str):
                bid = header
            else:
                bid = None
            if not isinstance(bid, str) or not bid.strip():
                invalid_headers += 1
                continue
            data = by_id.get(bid)
            if data is None:
                missing += 1
                continue
            records.append(_parse_bubble_record(bid, data, native_id=True, limitations=limitations))
        if missing:
            limitations.append(f"{cid} 的 fullConversationHeadersOnly 有 {missing} 个气泡在数据库中缺失；未伪造")
        if invalid_headers:
            limitations.append(f"{cid} 有 {invalid_headers} 个气泡头缺少 bubbleId；未映射")
        return records
    inline = composer.get("conversation")
    if isinstance(inline, list) and inline:
        records = []
        for index, item in enumerate(inline):
            if not isinstance(item, dict):
                continue
            provided = item.get("bubbleId") or item.get("id")
            bid = str(provided) if isinstance(provided, str) and provided.strip() else f"inline-{index}"
            records.append(
                _parse_bubble_record(
                    bid,
                    item,
                    native_id=bool(isinstance(provided, str) and provided.strip()),
                    limitations=limitations,
                )
            )
        return records
    if conn is None:
        return []
    _by_id, ordered, _invalid = _load_bubbles_for_composer(conn, cid, query_log, limitations)
    records = [
        _parse_bubble_record(bid, data, native_id=True, limitations=limitations)
        for bid, data in ordered
    ]
    records.sort(key=_bubble_sort_key)
    return records


def _composer_flags(composer: dict) -> dict:
    updated = normalize_timestamp(
        composer.get("lastUpdatedAt")
        if composer.get("lastUpdatedAt") is not None
        else (
            composer.get("updatedAt")
            if composer.get("updatedAt") is not None
            else composer.get("createdAt")
        )
    )
    archived = bool(
        composer.get("isArchived")
        or composer.get("archived")
        or str(composer.get("status") or "").strip().lower() == "archived"
    )
    return {"updated_at": updated, "archived": archived}


def _summarize_composer(
    cid: str,
    composer: dict,
    workspace: dict | None,
    records: list[dict],
    limitations: list[str],
) -> dict:
    flags = _composer_flags(composer)
    text_records = [item for item in records if item.get("role") in ("user", "assistant")]
    tool_count = sum(1 for item in records if item.get("toolFormerData"))
    contentful = any(
        (isinstance(item.get("text"), str) and item["text"].strip()) or item.get("toolFormerData")
        for item in text_records
    )
    first_user_text = ""
    for item in text_records:
        if item.get("role") == "user" and isinstance(item.get("text"), str) and item["text"].strip():
            first_user_text = item["text"]
            break
    preview = _clean_preview(first_user_text)
    composer_name = composer.get("name")
    workspace_title = (workspace or {}).get("workspace_title") or ""
    if isinstance(composer_name, str) and composer_name.strip():
        title = _clean_title(composer_name)
        title_source = "composer_name"
    elif workspace_title:
        title = _clean_title(workspace_title)
        title_source = "workspace_title"
    elif first_user_text.strip():
        raw_title = redact_text_only(" ".join(first_user_text.split()).strip()) or ""
        title = _first_chars(raw_title, FIRST_MESSAGE_TITLE_CHARS)
        title_source = "first_message"
    else:
        title = "未命名会话"
        title_source = "none"
    hidden_reason = None
    if flags["archived"]:
        hidden_reason = "archived"
    elif not contentful:
        hidden_reason = "empty"
    updated_at = flags["updated_at"]
    if not updated_at:
        dated = [item["createdAt"] for item in records if item.get("createdAt")]
        updated_at = max(dated) if dated else None
    workspace = workspace or {}
    project_path = workspace.get("project_path")
    project = workspace.get("project")
    return {
        "session_id": cid,
        "source": SOURCE_ID,
        "title": title,
        "title_source": title_source,
        "preview": preview,
        "cwd": project_path,
        "project_path": project_path,
        "project": project,
        "project_candidates": [project_path] if project_path else [],
        "updated_at": updated_at or "",
        "record_count": len(records),
        "tool_calls": tool_count,
        "group": project or "未关联项目",
        "visible": hidden_reason is None,
        "hidden_reason": hidden_reason,
        "source_layer": "cursorDiskKV",
        "capture_method": "cursor_disk_kv",
    }


# ---------------------------------------------------------------------------
# Public scan / load
# ---------------------------------------------------------------------------


def _scan_disk_kv(
    user_dir: Path,
    query_log: list | None,
    max_sessions: int,
    limitations: list[str],
) -> tuple[list[dict], bool]:
    """Return (sessions, used_db). raises CursorSourceError on DB failure."""
    db_path = user_dir / "globalStorage" / "state.vscdb"
    if not _is_file(db_path):
        return [], False
    mapping, _files = _read_workspace_mapping(user_dir, query_log, limitations)
    conn = _connect_ro(db_path)
    try:
        if not _table_exists(conn, "cursorDiskKV", query_log):
            limitations.append("cursorDiskKV 表不存在；尝试 JSONL 会话回退")
            return [], False
        _log_query(query_log, COMPOSER_RANGE_SQL)
        rows = conn.execute(COMPOSER_RANGE_SQL).fetchall()
        if not rows:
            return [], True
        composer_entries: list[tuple[str, dict, str]] = []
        invalid = 0
        for row in rows:
            key = _decode_db_value(row["key"])
            cid = key[len("composerData:"):] if key.startswith("composerData:") else key
            data = _parse_json_maybe(row["value"])
            if not isinstance(data, dict):
                invalid += 1
                continue
            if not cid:
                cid = str(data.get("composerId") or data.get("id") or "")
            if not cid:
                invalid += 1
                continue
            composer_entries.append((cid, data, key))
        if invalid:
            limitations.append(f"有 {invalid} 条 composerData 记录无法解析；未猜测")
        if len(composer_entries) > max_sessions:
            limitations.append(f"会话超过上限 {max_sessions}，只列出最近的 {max_sessions} 个")
            composer_entries = composer_entries[:max_sessions]
        sessions: list[dict] = []
        for cid, composer, _key in composer_entries:
            records = _assemble_bubbles(composer, cid, conn, query_log, limitations)
            sessions.append(
                _summarize_composer(cid, composer, mapping.get(cid), records, limitations)
            )
        return sessions, True
    finally:
        conn.close()


def _parse_agent_transcript(path: Path, session_id: str, project_key: str, cli_home: Path) -> dict:
    limitations: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CursorSourceError(
            "source_unavailable",
            f"Cursor agent transcript 不可读: {exc}",
            {"file": path.name},
        ) from exc
    text = raw.decode("utf-8-sig", errors="replace")
    records: list[dict] = []
    invalid = 0
    explicit_title = ""
    cwd = None
    for index, line in enumerate(text.splitlines()):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if not isinstance(obj, dict):
            invalid += 1
            continue
        if not explicit_title:
            for key in ("title", "name"):
                value = obj.get(key)
                if isinstance(value, str) and value.strip():
                    explicit_title = _clean_title(value)
                    break
        if not cwd:
            for key in ("cwd", "workspace", "projectPath", "project_path"):
                value = obj.get(key)
                if isinstance(value, str) and value.strip():
                    decoded = _decode_workspace_uri(value) or (
                        value if os.path.isabs(value) else None
                    )
                    if decoded:
                        cwd = decoded
                        break
        role = obj.get("role") or obj.get("type")
        text_value = _text_value(obj.get("text"))
        if text_value is None:
            text_value = _text_value(obj.get("rawText"))
        if text_value is None:
            text_value = _text_value(obj.get("content"))
        message = obj.get("message")
        if isinstance(message, dict):
            message_role = message.get("role")
            if message_role in ("user", "assistant"):
                role = message_role
            if text_value is None:
                text_value = _text_value(message.get("content"))
                if text_value is None:
                    text_value = _text_value(message.get("text"))
        if role not in ("user", "assistant"):
            continue
        created = normalize_timestamp(
            obj.get("timestamp")
            if obj.get("timestamp") is not None
            else (
                obj.get("createdAt")
                if obj.get("createdAt") is not None
                else (
                    obj.get("created_at")
                    if obj.get("created_at") is not None
                    else obj.get("time")
                )
            )
        )
        tool_data = _parse_tool_former_data(obj.get("toolFormerData"), limitations)
        if tool_data is None and isinstance(obj.get("tool_calls"), list):
            # JSONL fallback rarely carries tools; record as evidence only if well-formed.
            calls = []
            for raw_call in obj.get("tool_calls"):
                if isinstance(raw_call, dict):
                    fn = raw_call.get("function") if isinstance(raw_call.get("function"), dict) else {}
                    calls.append(
                        {
                            "name": raw_call.get("name") or fn.get("name"),
                            "params": raw_call.get("arguments") if raw_call.get("arguments") is not None else fn.get("arguments"),
                            "result": None,
                            "userDecision": raw_call.get("userDecision"),
                        }
                    )
            if len(calls) == 1:
                tool_data = calls[0]
        native_id = obj.get("bubbleId") or obj.get("id") or obj.get("uuid")
        if not isinstance(native_id, str) or not native_id.strip():
            native_id = None
        records.append(
            {
                "_bubble_id": native_id or f"line-{index}",
                "native_id": native_id,
                "role": role,
                "type": 1 if role == "user" else 2,
                "text": text_value,
                "createdAt": created,
                "toolFormerData": tool_data,
                "relevantFilesCount": 0,
                "tokenCount": None,
                "rawBubbleId": native_id or f"line-{index}",
            }
        )
    if invalid:
        limitations.append(f"{path.name} 有 {invalid} 行无法解析；未猜测内容")
    if not records:
        raise CursorSourceError(
            "source_unavailable",
            "Cursor agent transcript 没有可映射的 user/assistant 消息。",
            {"file": path.name},
        )
    project_path = None
    project = None
    if cwd:
        try:
            root = pc.resolve_project_root(cwd)
            project_path = str(root)
            project = root.name or project_path
        except (OSError, ValueError):
            project_path = cwd
            project = Path(cwd).name or cwd
    first_user = next(
        (
            item["text"]
            for item in records
            if item.get("role") == "user" and isinstance(item.get("text"), str) and item["text"].strip()
        ),
        "",
    )
    preview = _clean_preview(first_user)
    if explicit_title:
        title = explicit_title
        title_source = "session_field"
    elif first_user.strip():
        raw_title = redact_text_only(" ".join(first_user.split()).strip()) or ""
        title = _first_chars(raw_title, FIRST_MESSAGE_TITLE_CHARS)
        title_source = "first_message"
    else:
        title = "未命名会话"
        title_source = "none"
    dated = [item["createdAt"] for item in records if item.get("createdAt")]
    updated_at = max(dated) if dated else _iso_mtime(path)
    contentful = any(
        (isinstance(item.get("text"), str) and item["text"].strip()) or item.get("toolFormerData")
        for item in records
    )
    hidden_reason = None if contentful else "empty"
    try:
        relative = path.relative_to(cli_home).as_posix()
    except ValueError:
        relative = f"projects/{project_key}/agent-transcripts/{path.name}"
    return {
        "session_id": session_id,
        "source": SOURCE_ID,
        "title": title,
        "title_source": title_source,
        "preview": preview,
        "cwd": project_path,
        "project_path": project_path,
        "project": project,
        "project_candidates": [project_path] if project_path else [],
        "updated_at": updated_at,
        "record_count": len(records),
        "tool_calls": sum(1 for item in records if item.get("toolFormerData")),
        "group": project or "未关联项目",
        "visible": hidden_reason is None,
        "hidden_reason": hidden_reason,
        "source_layer": "agent_transcripts_jsonl",
        "capture_method": "cursor_agent_transcript",
        "records": records,
        "files": [
            {
                "key": f"cli/{relative}",
                "path": str(path),
                "relative_path": relative,
                "size": len(raw),
                "sha256": pc.sha256_bytes(raw),
            }
        ],
        "project_key": project_key,
        "limitations": limitations,
        "version": "unknown",
    }


def _fallback_sessions(
    cli_home: Path,
    max_sessions: int,
    limitations: list[str],
) -> list[dict]:
    files = _transcript_files(cli_home)
    if not files:
        limitations.append("未找到 Cursor agent-transcripts 回退文件")
        return []
    dated = []
    for path, sid, project_key in files:
        try:
            dated.append((path.stat().st_mtime, path, sid, project_key))
        except OSError:
            continue
    dated.sort(key=lambda item: item[0], reverse=True)
    if len(dated) > max_sessions:
        limitations.append(f"会话超过上限 {max_sessions}，只列出最近的 {max_sessions} 个")
        dated = dated[:max_sessions]
    sessions: list[dict] = []
    for _mtime, path, sid, project_key in dated:
        try:
            parsed = _parse_agent_transcript(path, sid, project_key, cli_home)
        except CursorSourceError as exc:
            limitations.append(f"{path.name}: {exc}")
            continue
        limitations.extend(parsed.get("limitations") or [])
        summary = {k: v for k, v in parsed.items() if k not in ("records", "files", "limitations", "project_key")}
        sessions.append(summary)
    return sessions


def scan_sessions(
    cursor_home: str | Path | None = None,
    max_sessions: int = 200,
    env: dict | None = None,
    *,
    cli_home: str | Path | None = None,
    query_log: list | None = None,
) -> tuple[list[dict], list[str]]:
    """List Cursor session metadata with read-only indexed queries only."""
    user_dir = resolve_cursor_user_dir(cursor_home, env)
    cli_path = resolve_cursor_cli_home(cli_home, env)
    limitations: list[str] = []
    db_path = user_dir / "globalStorage" / "state.vscdb"
    if _is_file(db_path):
        try:
            sessions, used_db = _scan_disk_kv(user_dir, query_log, max_sessions, limitations)
            if used_db:
                return sessions, limitations
        except CursorSourceError as exc:
            limitations.append(f"Cursor 全局库不可读：{exc}")
            return [], limitations
    sessions = _fallback_sessions(cli_path, max_sessions, limitations)
    return sessions, limitations


def session_summaries(
    cursor_home: str | Path | None = None,
    max_sessions: int = 200,
    env: dict | None = None,
    *,
    cli_home: str | Path | None = None,
    query_log: list | None = None,
) -> tuple[list[dict], list[str]]:
    return scan_sessions(
        cursor_home,
        max_sessions=max_sessions,
        env=env,
        cli_home=cli_home,
        query_log=query_log,
    )


def load_session(
    cursor_home: str | Path | None = None,
    session_id: str | None = None,
    env: dict | None = None,
    *,
    cli_home: str | Path | None = None,
    query_log: list | None = None,
) -> dict:
    """Load one Cursor session read-only, from cursorDiskKV or JSONL fallback."""
    sid = str(session_id or "").strip()
    if not sid:
        raise CursorSourceError("source_unavailable", "缺少 Cursor session_id。")
    user_dir = resolve_cursor_user_dir(cursor_home, env)
    cli_path = resolve_cursor_cli_home(cli_home, env)
    limitations: list[str] = []
    db_path = user_dir / "globalStorage" / "state.vscdb"
    mapping: dict[str, dict] = {}
    workspace_files: list[str] = []
    used_db = False
    db_can_query = False
    loaded: dict | None = None
    if _is_file(db_path):
        try:
            mapping, workspace_files = _read_workspace_mapping(user_dir, query_log, limitations)
            conn = _connect_ro(db_path)
            try:
                if _table_exists(conn, "cursorDiskKV", query_log):
                    db_can_query = True
                    _log_query(query_log, COMPOSER_RANGE_SQL)
                    rows = conn.execute(COMPOSER_RANGE_SQL).fetchall()
                    composer = None
                    exact_key = f"composerData:{sid}"
                    for row in rows:
                        key = _decode_db_value(row["key"])
                        if key == exact_key:
                            data = _parse_json_maybe(row["value"])
                            if isinstance(data, dict):
                                composer = data
                            break
                    if composer is None:
                        raise CursorSourceError(
                            "source_unavailable",
                            "指定 Cursor composer 不存在于 cursorDiskKV；不回退 legacy，不猜测。",
                            {"session_id": sid},
                        )
                    used_db = True
                    records = _assemble_bubbles(composer, sid, conn, query_log, limitations)
                    summary = _summarize_composer(sid, composer, mapping.get(sid), records, limitations)
                    files = [
                        {
                            "key": "globalStorage/state.vscdb",
                            "path": str(db_path),
                            "relative_path": "globalStorage/state.vscdb",
                            "size": db_path.stat().st_size,
                        }
                    ] + [
                        {"key": key, "path": str(user_dir / key)}
                        for key in workspace_files
                    ]
                    loaded = {
                        "schema_version": SESSION_DETAIL_SCHEMA,
                        "composer_id": sid,
                        "session_id": sid,
                        "path": str(db_path),
                        "relative_path": "globalStorage/state.vscdb",
                        "files": files,
                        "workspace_files": workspace_files,
                        "records": records,
                        "record_count": len(records),
                        "source_layer": "cursorDiskKV",
                        "version": "unknown",
                        "limitations": limitations,
                        "query_log": list(query_log or []),
                        **summary,
                    }
            finally:
                conn.close()
        except CursorSourceError:
            if used_db or db_can_query:
                raise
            limitations.append("Cursor 全局库无法读取 cursorDiskKV；尝试 JSONL 回退")
        except sqlite3.Error as exc:
            if used_db or db_can_query:
                raise CursorSourceError(
                    "source_unavailable",
                    f"Cursor 数据库查询失败：{exc}",
                    {"session_id": sid},
                ) from exc
            limitations.append(f"Cursor 全局库读取失败：{exc}；尝试 JSONL 回退")
    if loaded is None:
        matches = [
            item for item in _transcript_files(cli_path) if item[1] == sid
        ]
        if not matches:
            raise CursorSourceError(
                "source_unavailable",
                "未找到 Cursor 会话数据（既无 cursorDiskKV 也无 agent-transcripts）；不猜测。",
                {"session_id": sid},
            )
        if len(matches) > 1:
            raise CursorSourceError(
                "source_unavailable",
                "同一 session id 对应多个 Cursor transcript 文件；拒绝猜测归属。",
                {"session_id": sid, "count": len(matches)},
            )
        path, file_sid, project_key = matches[0]
        parsed = _parse_agent_transcript(path, file_sid, project_key, cli_path)
        limitations.extend(parsed.get("limitations") or [])
        loaded = {
            "schema_version": SESSION_DETAIL_SCHEMA,
            "composer_id": file_sid,
            "session_id": file_sid,
            "path": str(path),
            "relative_path": f"cli/{parsed['files'][0]['relative_path']}",
            "files": parsed["files"],
            "workspace_files": workspace_files,
            "records": parsed["records"],
            "record_count": parsed["record_count"],
            "source_layer": "agent_transcripts_jsonl",
            "version": "unknown",
            "limitations": limitations,
            "query_log": list(query_log or []),
            **{k: v for k, v in parsed.items() if k not in ("records", "files", "limitations", "project_key")},
        }
    return loaded


# ---------------------------------------------------------------------------
# Turn / tool construction
# ---------------------------------------------------------------------------


def build_cursor_turns(loaded: dict) -> tuple[list[dict], dict, dict, dict, list[str]]:
    records = loaded.get("records") or []
    session_id = str(loaded.get("session_id") or "")
    source_layer = str(loaded.get("source_layer") or "cursorDiskKV")
    turns: list[dict] = []
    tool_results: dict[str, bytes] = {}
    redactions: Counter = Counter()
    limitations: list[str] = [str(x) for x in (loaded.get("limitations") or [])]
    partial_reasons: list[str] = []
    stats: Counter = Counter()
    approval_counts: Counter = Counter()
    unknown_roles: Counter = Counter()

    def add_limit(message: str) -> None:
        if message not in limitations:
            limitations.append(message)

    def add_partial(reason: str) -> None:
        if reason not in partial_reasons:
            partial_reasons.append(reason)

    for index, record in enumerate(records):
        if not isinstance(record, dict):
            stats["unknown_records"] += 1
            continue
        role = record.get("role")
        if role not in ("user", "assistant"):
            key = f"role:{role or 'unknown'}"
            unknown_roles[key] += 1
            stats["unknown_records"] += 1
            add_partial("unknown_roles")
            add_limit(f"未映射的 Cursor 气泡角色：{key}")
            continue
        text = _text_value(record.get("text"))
        if text is None:
            text = ""
        created_at = record.get("createdAt")
        if created_at:
            created_at = normalize_timestamp(created_at)
        calls: list[dict] = []
        tool_data = _parse_tool_former_data(record.get("toolFormerData"), limitations)
        if record.get("toolFormerData") not in (None, "", {}) and tool_data is None:
            stats["unparsed_tool_data"] += 1
            add_partial("toolFormerData_unparsed")
        if tool_data:
            name = tool_data.get("name") or tool_data.get("toolName")
            if not isinstance(name, str) or not name.strip():
                stats["tool_calls_without_name"] += 1
                add_partial("tool_call_missing_name")
                add_limit("部分 toolFormerData 缺少工具名；未生成调用")
            else:
                args_raw = tool_data.get("params", tool_data.get("arguments"))
                arguments, wrapped = _tool_args(
                    args_raw, redactions, f"turns[{index}].tool_calls[0].params"
                )
                if wrapped:
                    stats["tool_args_wrapped"] += 1
                    add_limit("部分 Cursor 工具参数不是 JSON 对象；以 raw 字段保留，不猜测结构")
                raw_result = tool_data.get("result")
                if raw_result is None and tool_data.get("error") not in (None, ""):
                    raw_result = tool_data.get("error")
                result_text = _result_text(raw_result)
                excerpt, ref, truncated = _record_result(
                    result_text, tool_results, redactions, f"turns[{index}].tool_result"
                )
                if truncated:
                    stats["tool_results_truncated"] += 1
                    add_limit("部分工具结果超过 512KB；result_ref 只保存脱敏后的截断内容")
                approval = _approval_from_decision(
                    tool_data.get("userDecision")
                    if tool_data.get("userDecision") is not None
                    else tool_data.get("decision")
                )
                approval_counts[approval] += 1
                native_call_id = tool_data.get("toolCallId") or tool_data.get("callId") or tool_data.get("id")
                if isinstance(native_call_id, str) and native_call_id.strip():
                    call_id = native_call_id.strip()
                else:
                    stats["tool_call_ids_synthesized"] += 1
                    bubble_id = record.get("_bubble_id") or f"index-{index}"
                    call_id = f"cursor:{session_id}:{bubble_id}:{len(calls)}"
                result_present = raw_result is not None
                status = _tool_status(tool_data, result_present)
                call = {
                    "call_id": call_id,
                    "name": name.strip(),
                    "arguments": arguments,
                    "status": status,
                    "approval": approval,
                    "result_excerpt": excerpt,
                    "result_ref": ref,
                }
                exit_code = tool_data.get("exitCode")
                if exit_code is None:
                    exit_code = tool_data.get("exit_code")
                if isinstance(exit_code, int) and not isinstance(exit_code, bool):
                    call["exit_code"] = exit_code
                calls.append(call)
                stats["tool_calls"] += 1
                stats["tool_calls_with_approval_record"] += 1
                if result_present:
                    stats["tool_calls_with_result"] += 1
        stats["relevant_files"] += int(record.get("relevantFilesCount") or 0)
        if record.get("tokenCount"):
            stats["tokens_reported"] += int(record["tokenCount"])
        if not text.strip() and not calls:
            stats["empty_bubbles"] += 1
            continue
        if not created_at:
            stats["untimed_records"] += 1
            add_partial("untimed_records")
            add_limit("跳过缺少有效时间戳的气泡：不伪造时间")
            continue
        redacted_text, counts = _redact(text, f"turns[{index}]." + str(role))
        _merge_counts(redactions, counts)
        native_id = record.get("native_id")
        turn = {
            "turn_id": "",
            "ordinal": len(turns) + 1,
            "source_id": SOURCE_ID,
            "session_id": session_id,
            "role": role,
            "created_at": created_at,
            "content": redacted_text or "",
            "tool_calls": calls,
            "native_ref": (
                {"kind": "native_id", "value": str(native_id)}
                if isinstance(native_id, str) and native_id.strip()
                else None
            ),
            "capture_method": (
                "cursor_agent_transcript"
                if source_layer == "agent_transcripts_jsonl"
                else "cursor_disk_kv"
            ),
            "fidelity": "full",
        }
        turns.append(turn)
        if role == "user":
            stats["user_messages"] += 1
        else:
            stats["assistant_messages"] += 1

    if source_layer == "agent_transcripts_jsonl":
        add_partial("agent_transcripts_jsonl_fallback")
        add_limit("Cursor 全局 state.vscdb 不可用；使用 agent-transcripts JSONL 回退读取")
    if stats["tool_call_ids_synthesized"]:
        add_limit(
            f"{stats['tool_call_ids_synthesized']} 个 Cursor 工具调用缺少原生 call_id；"
            "以确定性来源坐标（会话+bubbleId+序号）标记，不生成随机 ID"
        )
    if stats["tool_calls_without_name"]:
        add_limit("部分 Cursor 工具调用缺少工具名；未生成调用")
    if redactions:
        stats["redactions"] = dict(redactions)
        total = sum(redactions.values())
        add_limit(f"落盘前已执行确定性脱敏（{total} 处敏感信息）")

    for turn in turns:
        turn["turn_id"] = "CU-" + pc.sha256_bytes(
            f"{session_id}:{turn['ordinal']}".encode("utf-8")
        )[:12].upper()

    stats["mapped_message_turns"] = stats["user_messages"] + stats["assistant_messages"]
    stats["turns"] = len(turns)
    stats["unknown_record_types"] = dict(unknown_roles)
    stats["approval_decisions"] = dict(approval_counts)
    stats["partial_reasons"] = partial_reasons
    stats["source_layer"] = source_layer
    detail = {
        "schema_version": SESSION_DETAIL_SCHEMA,
        "id": session_id,
        "file": loaded.get("relative_path") or "",
        "source_layer": source_layer,
        "records": loaded.get("record_count", len(records)),
        "user_messages": stats["user_messages"],
        "assistant_messages": stats["assistant_messages"],
        "tool_calls": stats["tool_calls"],
        "tool_calls_with_result": stats["tool_calls_with_result"],
        "tool_call_ids_synthesized": stats["tool_call_ids_synthesized"],
        "tool_results_truncated": stats["tool_results_truncated"],
        "approval_decisions": dict(approval_counts),
        "unknown_record_types": dict(unknown_roles),
        "empty_bubbles": stats["empty_bubbles"],
        "untimed_records": stats["untimed_records"],
        "relevant_files": stats["relevant_files"],
        "redactions": dict(redactions),
        "partial_reasons": partial_reasons,
        "limitations": limitations,
        "query_log": list(loaded.get("query_log") or []),
    }
    return turns, tool_results, dict(stats), detail, limitations


# ---------------------------------------------------------------------------
# Agent / manifest
# ---------------------------------------------------------------------------


def cursor_model_block(loaded: dict, stats: dict) -> dict:
    models = sorted(stats.get("models") or {})
    if len(models) == 1:
        return {"provider": "Cursor", "name": models[0], "known": True}
    if len(models) > 1:
        return {"provider": "Cursor", "name": "mixed", "known": False}
    return {"provider": "Cursor", "name": "unknown", "known": False}


def build_cursor_agent(loaded: dict, stats: dict) -> dict:
    session_id = str(loaded.get("session_id") or "")
    title = _clean_title(loaded.get("title"))
    if title and loaded.get("title_source") in ("composer_name", "workspace_title", "session_field"):
        display_name = title
        display_name_source = "source_title"
    elif title and loaded.get("title_source") != "none":
        display_name = title
        display_name_source = "source_title"
    else:
        display_name = f"Cursor 会话 {session_id[:8]}"
        display_name_source = "generated"
    return {
        "agent_id": "ap-cursor-" + pc.sha256_bytes(session_id.encode("utf-8"))[:12],
        "display_name": display_name,
        "display_name_source": display_name_source,
        "role": "unknown",
        "goals": [],
        "source_host": {
            "tool": "Cursor",
            "product": "Cursor",
            "version": str(loaded.get("version") or "unknown"),
        },
        "model": cursor_model_block(loaded, stats),
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_cursor_manifest(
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
    source_layer = str(stats.get("source_layer") or "cursorDiskKV")
    fallback = source_layer == "agent_transcripts_jsonl"
    partial_reasons = list(stats.get("partial_reasons") or [])
    if stats.get("mapped_message_turns", 0) == 0:
        conversation_status = "missing"
    elif fallback or partial_reasons or stats.get("unknown_records") or stats.get("untimed_records"):
        conversation_status = "partial"
    else:
        conversation_status = "full"
    tool_calls = int(stats.get("tool_calls") or 0)
    with_result = int(stats.get("tool_calls_with_result") or 0)
    tool_trace_status = "missing" if tool_calls == 0 else "full"
    if stats.get("unmapped_tool_calls") or stats.get("tool_calls_without_name") or stats.get("unparsed_tool_data"):
        tool_trace_status = "partial"
    tool_results_status = (
        "missing"
        if tool_calls == 0
        else ("full" if with_result >= tool_calls else "partial")
    )
    decisions = dict(stats.get("approval_decisions") or {})
    decided = sum(
        int(value)
        for key, value in decisions.items()
        if key in ("user_approved", "denied")
    )
    if tool_calls == 0 or decided == 0:
        approvals_status = "missing"
    elif decided >= tool_calls:
        approvals_status = "full"
    else:
        approvals_status = "partial"
    conversation_source = (
        "cursor_agent_transcripts_jsonl"
        if fallback
        else "cursorDiskKV.bubble"
    )
    tool_source = (
        "cursor_agent_transcripts_jsonl.toolFormerData"
        if fallback
        else "cursorDiskKV.bubble.toolFormerData"
    )
    model = cursor_model_block(loaded, stats)
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "cursor_composerData",
            "missing": list(EXCLUDED_MISSING),
        },
        "conversation": {
            "status": conversation_status,
            "source": conversation_source,
            **(
                {"unmapped_item_types": sorted(stats.get("unknown_record_types") or {})}
                if stats.get("unknown_record_types")
                else {}
            ),
        },
        "tool_trace": {
            "status": tool_trace_status,
            "source": tool_source,
            **(
                {"unmapped_item_types": ["tool_call_without_native_id"]}
                if stats.get("tool_call_ids_synthesized")
                else {}
            ),
        },
        "tool_results": {
            "status": tool_results_status,
            "source": tool_source + ".result",
        },
        "approvals": {
            "status": approvals_status,
            "source": (
                tool_source + ".userDecision"
                if approvals_status != "missing"
                else "cursor_toolFormerData_has_no_item_level_decision"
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
            "source": "cursor_data_has_no_verified_system_prompt",
            "missing": ["native_system_prompt"],
        },
        "model": {
            "status": "known" if model["known"] else "missing",
            "source": "cursor_has_no_verified_model_field",
            **(
                {"missing": ["mixed_models"]}
                if not model["known"] and model["name"] == "mixed"
                else {}
            ),
        },
    }
    source = {
        "kind": "cursor",
        "tool": "Cursor",
        "product": "Cursor",
        "version": str(loaded.get("version") or "unknown"),
    }
    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-cursor-"
        + pc.sha256_bytes(str(loaded.get("session_id") or "").encode("utf-8"))[:12],
        "created_at": created_at,
        "source": source,
        "fidelity": {
            "identity": "source_metadata_only",
            "messages": conversation_status,
            "tool_calls": (
                "missing"
                if tool_calls == 0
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
# Read-only hash scope / probe
# ---------------------------------------------------------------------------


def _fingerprint(path: Path) -> str | None:
    try:
        size = path.stat().st_size
        if size <= HASH_FULL_LIMIT_BYTES:
            return pc.sha256_bytes(path.read_bytes())
        return f"stat:{size}:{path.stat().st_mtime_ns}"
    except OSError:
        return None


def _source_hash_scope(
    cursor_home: str | Path | None = None,
    session_id: str | None = None,
    *,
    env: dict | None = None,
    cli_home: str | Path | None = None,
) -> dict:
    """Fingerprint Cursor source files without ever copying or hashing huge DBs."""
    user_dir = resolve_cursor_user_dir(cursor_home, env)
    scope: dict[str, str] = {}
    db = user_dir / "globalStorage" / "state.vscdb"
    if _is_file(db):
        value = _fingerprint(db)
        if value:
            scope["globalStorage/state.vscdb"] = value
    ws_root = user_dir / "workspaceStorage"
    if _is_dir(ws_root):
        try:
            dirs = sorted(item for item in ws_root.iterdir() if item.is_dir())
        except OSError:
            dirs = []
        for ws_dir in dirs:
            for name in ("workspace.json", "state.vscdb"):
                path = ws_dir / name
                if _is_file(path):
                    value = _fingerprint(path)
                    if value:
                        scope[f"workspaceStorage/{ws_dir.name}/{name}"] = value
    if session_id:
        cli_path = resolve_cursor_cli_home(cli_home, env)
        for path, sid, _project in _transcript_files(cli_path):
            if sid != session_id:
                continue
            value = _fingerprint(path)
            if value:
                try:
                    rel = path.relative_to(cli_path).as_posix()
                except ValueError:
                    rel = path.name
                scope[f"cli/{rel}"] = value
    return scope


def probe_cursor(
    cursor_home: str | Path | None = None,
    *,
    env: dict | None = None,
    cli_home: str | Path | None = None,
    max_sessions: int = 200,
) -> dict:
    user_dir = resolve_cursor_user_dir(cursor_home, env)
    cli_path = resolve_cursor_cli_home(cli_home, env)
    query_log: list = []
    limitations: list[str] = []
    detection = detect_cursor(cursor_home, env)
    db = user_dir / "globalStorage" / "state.vscdb"
    source_layer = "cursorDiskKV" if _is_file(db) else "agent_transcripts_jsonl"
    result = {
        "schema_version": PROBE_SCHEMA,
        "source": SOURCE_ID,
        "available": False,
        "found": detection["found"],
        "home": str(user_dir),
        "global_storage_db": str(db),
        "source_layer": source_layer,
        "cli": detect_cursor_cli(),
        "sessions": [],
        "session_count": 0,
        "visible_count": 0,
        "hidden_count": 0,
        "hidden_by_reason": {},
        "verified_fields": [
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
            "workspaceStorage.workspace.json.folder",
            "workspaceStorage.state.vscdb.ItemTable",
        ],
        "system_prompt": "missing",
        "query_log": query_log,
        "limitations": limitations,
    }
    if not detection["found"]:
        limitations.append("未检测到 Cursor 本机数据目录；可安装后重试或通过 --cursor-home 指定。")
        return result
    sessions, more = scan_sessions(
        cursor_home,
        max_sessions=max_sessions,
        env=env,
        cli_home=cli_home,
        query_log=query_log,
    )
    limitations.extend(more)
    result["sessions"] = sessions
    result["session_count"] = len(sessions)
    result["visible_count"] = sum(1 for item in sessions if item.get("visible") is not False)
    result["hidden_count"] = result["session_count"] - result["visible_count"]
    reasons: Counter = Counter()
    for item in sessions:
        if item.get("visible") is False:
            reasons[str(item.get("hidden_reason") or "hidden")] += 1
    result["hidden_by_reason"] = dict(reasons)
    if any(item.get("source_layer") == "agent_transcripts_jsonl" for item in sessions):
        result["source_layer"] = "agent_transcripts_jsonl"
    result["available"] = True
    return result


def write_probe_evidence(out_dir: str | Path, result: dict) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    safe = json.loads(json.dumps(result, ensure_ascii=False))
    if isinstance(safe.get("home"), str):
        safe["home"] = "<cursor_user_dir>"
    for key in ("global_storage_db",):
        if key in safe:
            safe.pop(key, None)
    for session in safe.get("sessions") or []:
        for key in ("project_path", "cwd"):
            session.pop(key, None)
    target = out / "cursor_probe.json"
    target.write_text(
        json.dumps(safe, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return {"path": str(target), "schema_version": PROBE_SCHEMA}
