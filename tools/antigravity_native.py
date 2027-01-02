"""Read-only Antigravity (Google Antigravity) local session adapter.

This module never writes inside the Antigravity home and never calls a model.
It opens `conversation_summaries.db` with SQLite URI `?mode=ro` first.  Only
when Windows file locking makes that fail and the database is smaller than
64 MB is a temporary read-only snapshot used; the temporary directory is always
removed.  Transcript JSONL files are read-only.  Everything persisted later is
passed through reliability.redact_text / redact_structure first.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402
import reliability as rl  # noqa: E402

SOURCE_ID = "antigravity"
SOURCE_LABEL = "Antigravity"
PROBE_SCHEMA = "agentpassport.antigravity_probe.v0"
SESSION_DETAIL_SCHEMA = "agentpassport.antigravity_session_detail.v0"
SESSION_INDEX_SCHEMA = "agentpassport.antigravity_sessions.v0"

SNAPSHOT_LIMIT_BYTES = 64 * 1024 * 1024
MAX_TOOL_RESULT_BYTES = 512_000
TOOL_RESULT_FILE_THRESHOLD = 2000
TOOL_RESULT_EXCERPT_CHARS = 400
TOOL_RESULT_DIR = "session/tool_results"
ORPHAN_FILE = "session/orphan_tool_results.jsonl"
HASH_FULL_LIMIT_BYTES = 16 * 1024 * 1024

TITLE_MAX_CHARS = 120
PREVIEW_MAX_CHARS = 80
MAX_TRANSCRIPT_BYTES = 32 * 1024 * 1024

EXCLUDED_MISSING = [
    "agent_identity",
    "system_prompt",
    "goals",
    "capabilities",
]

SUMMARY_COLUMNS = (
    "conversation_id",
    "title",
    "preview",
    "step_count",
    "last_modified_time",
    "last_user_input_time",
    "workspace_uris",
    "status",
    "source",
    "project_id",
    "agent_name",
    "parent_conversation_id",
    "nesting_depth",
    "killed",
)

_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}(?::?\d{2})?)?$"
)


class AntigravitySourceError(RuntimeError):
    """An Antigravity source could not be read without guessing."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Paths / CLI
# ---------------------------------------------------------------------------


def resolve_antigravity_home(explicit: str | Path | None = None, env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    if explicit:
        return Path(explicit).expanduser()
    value = env.get("ANTIGRAVITY_HOME")
    if value:
        return Path(value).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def detect_antigravity_cli(explicit: str | Path | None = None) -> dict:
    """Locate the Antigravity executable without running unknown programs."""
    candidates: list[tuple[str, Path]] = []
    if explicit:
        candidates.append(("explicit", Path(explicit).expanduser()))
    found = shutil.which("agy")
    if found:
        candidates.append(("path", Path(found)))
    found_cmd = shutil.which("agy.cmd")
    if found_cmd:
        candidates.append(("path", Path(found_cmd)))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        for rel in (
            ("Programs", "Antigravity", "Antigravity.exe"),
            ("Programs", "antigravity", "Antigravity.exe"),
        ):
            candidates.append(("local_app_data", Path(local).joinpath(*rel)))
    home = Path.home()
    for rel in (
        (".local", "bin", "agy"),
        ("AppData", "Local", "Programs", "Antigravity", "Antigravity.exe"),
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
    return {
        "found": False,
        "path": None,
        "kind": None,
        "version": None,
        "launchable": False,
    }


def detect_antigravity(explicit: str | Path | None = None, env: dict | None = None) -> dict:
    home = resolve_antigravity_home(explicit, env)
    db = home / "conversation_summaries.db"
    brain = home / "brain"
    cli = detect_antigravity_cli()
    has_db = _is_file(db)
    has_brain = _has_brain_transcripts(brain)
    return {
        "found": bool(_is_dir(home) and (has_db or has_brain)),
        "home": str(home),
        "path": str(home),
        "summary_db": str(db),
        "summary_db_found": has_db,
        "brain_found": _is_dir(brain),
        "brain_transcripts_found": has_brain,
        "cli": cli,
    }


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


def _has_brain_transcripts(brain: Path) -> bool:
    if not _is_dir(brain):
        return False
    try:
        for item in brain.iterdir():
            if not item.is_dir():
                continue
            transcript = item / ".system_generated" / "logs" / "transcript.jsonl"
            if _is_file(transcript):
                return True
    except OSError:
        return False
    return False


def _iso_mtime(path: Path) -> str:
    try:
        stamp = path.stat().st_mtime
    except OSError:
        stamp = 0
    return datetime.fromtimestamp(stamp, tz=timezone.utc).replace(microsecond=0).isoformat()


def _safe_session_id(session_id: str) -> str:
    value = str(session_id or "").strip()
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or ".." in value
    ):
        raise AntigravitySourceError(
            "source_unavailable",
            "Antigravity 会话 ID 不合法；拒绝路径猜测。",
            {"session_id": value},
        )
    return value


def transcript_paths(home: str | Path, session_id: str) -> tuple[Path, Path]:
    sid = _safe_session_id(session_id)
    logs = Path(home) / "brain" / sid / ".system_generated" / "logs"
    return logs / "transcript.jsonl", logs / "transcript_full.jsonl"


def transcript_exists_nonempty(home: str | Path, session_id: str) -> bool:
    try:
        path, _ = transcript_paths(home, session_id)
        return _is_file(path) and path.stat().st_size > 0
    except (OSError, AntigravitySourceError):
        return False


# ---------------------------------------------------------------------------
# Read-only SQLite access
# ---------------------------------------------------------------------------


def _hash_or_stat(path: Path, key: str) -> list[str]:
    files: list[str] = []
    try:
        size = path.stat().st_size
        if size <= HASH_FULL_LIMIT_BYTES:
            files.append(pc.sha256_bytes(path.read_bytes()))
        else:
            files.append(f"stat:{size}:{path.stat().st_mtime_ns}")
    except OSError:
        return []
    return files


@contextmanager
def _open_summary_db(db_path: Path):
    """Open summary DB read-only; bounded temp snapshot only on lock errors."""
    db_path = Path(db_path)
    if not _is_file(db_path):
        raise AntigravitySourceError(
            "source_unavailable",
            "conversation_summaries.db 不存在。",
            {"summary_db": str(db_path)},
        )
    tempdir: tempfile.TemporaryDirectory | None = None
    conn: sqlite3.Connection | None = None
    opened = "mode:ro"
    try:
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=3)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.Error as first_error:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                conn = None
            try:
                size = db_path.stat().st_size
            except OSError as exc:
                raise AntigravitySourceError(
                    "source_unavailable",
                    f"Antigravity 会话库不可读: {exc}",
                    {"summary_db": str(db_path)},
                ) from exc
            if size >= SNAPSHOT_LIMIT_BYTES:
                raise AntigravitySourceError(
                    "source_unavailable",
                    "只读打开 Antigravity 会话库失败，且文件不小于 64MB；拒绝复制大库。",
                    {"summary_db": str(db_path), "size": size, "sqlite_error": str(first_error)},
                ) from first_error
            tempdir = tempfile.TemporaryDirectory(prefix="agenttransfer-antigravity-")
            snapshot = Path(tempdir.name) / "conversation_summaries.db"
            try:
                shutil.copy2(db_path, snapshot)
                for suffix in ("-wal", "-shm"):
                    side = db_path.with_name(db_path.name + suffix)
                    if _is_file(side):
                        shutil.copy2(side, snapshot.with_name(snapshot.name + suffix))
                uri = snapshot.resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=3)
                conn.execute("PRAGMA query_only=ON")
                conn.row_factory = sqlite3.Row
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                opened = "temp_ro_snapshot"
            except (OSError, sqlite3.Error) as exc:
                raise AntigravitySourceError(
                    "source_unavailable",
                    "Antigravity 会话库只读快照读取失败。",
                    {"summary_db": str(db_path), "error": str(exc)},
                ) from exc
        conn.row_factory = sqlite3.Row
        yield conn, opened
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if tempdir is not None:
            tempdir.cleanup()


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


# ---------------------------------------------------------------------------
# Workspace URI decoding
# ---------------------------------------------------------------------------


def _decode_one_uri(value: str) -> str | None:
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


def decode_workspace_uris(value) -> list[str]:
    """Decode workspace_uris (empty/single/newline/JSON array) into local paths."""
    if value is None:
        return []
    items: list = []
    if isinstance(value, (list, tuple)):
        items = list(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    items = parsed
            except json.JSONDecodeError:
                items = [text]
        elif "\n" in text:
            items = [line.strip() for line in text.splitlines() if line.strip()]
        else:
            items = [text]
    else:
        return []
    result: list[str] = []
    for item in items:
        path = _decode_one_uri(str(item))
        if path and path not in result:
            result.append(path)
    return result


def decode_workspace_uri(value) -> str:
    paths = decode_workspace_uris(value)
    return paths[0] if paths else ""


def _project_fields(paths: list[str]) -> dict:
    project_paths: list[str] = []
    projects: list[str] = []
    for raw in paths:
        try:
            root = pc.resolve_project_root(raw)
            root_text = str(root)
            name = root.name or root_text
        except (OSError, ValueError):
            root_text = str(raw)
            name = Path(raw).name or raw
        if root_text not in project_paths:
            project_paths.append(root_text)
            projects.append(name)
    if not project_paths:
        return {
            "project_path": None,
            "project": None,
            "project_candidates": [],
            "working_directories": [],
        }
    return {
        "project_path": project_paths[0],
        "project": projects[0],
        "project_candidates": project_paths,
        "working_directories": paths,
    }


# ---------------------------------------------------------------------------
# Timestamp / redaction helpers
# ---------------------------------------------------------------------------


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
        if tz == "Z":
            tz = "Z"
        elif re.match(r"^[+-]\d{2}$", tz):
            tz = tz + ":00"
        elif re.match(r"^[+-]\d{2}\d{2}$", tz):
            tz = tz[:3] + ":" + tz[3:]
        frac_part = ""
        if frac:
            frac_part = "." + (frac[:6].ljust(6, "0"))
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


def _redact(text: str | None, path: str = "text") -> tuple[str, Counter]:
    if text is None:
        return None, Counter()
    result = rl.redact_text(str(text), path)
    return result["text"], Counter(result.get("counts") or {})


def redact_text_only(text: str | None) -> str | None:
    if text is None:
        return None
    return rl.redact_text_only(str(text))


def _merge_counts(target: Counter, extra: dict | Counter) -> None:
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


def _media_summary(record: dict) -> str:
    media = record.get("media")
    if not isinstance(media, list) or not media:
        return ""
    parts: list[str] = []
    for item in media:
        if isinstance(item, dict):
            kind = item.get("type") or item.get("mime") or item.get("mime_type") or "媒体"
            name = item.get("name") or item.get("filename") or ""
            if not name and isinstance(item.get("path"), str):
                name = Path(item["path"]).name
            name = Path(str(name)).name if name else ""
            parts.append(f"[媒体: {kind}{' · ' + name if name else ''}]")
        elif isinstance(item, str):
            parts.append(f"[媒体: {Path(item).name or '未知'}]")
    return " ".join(parts)


def _text_value(value) -> str | None:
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
        return "\n".join(parts) if parts else None
    return None


def _record_result(text: str | None, tool_results: dict, redactions: Counter, path: str = "tool_result") -> tuple[str | None, str | None, bool]:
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


# ---------------------------------------------------------------------------
# Summary database scan
# ---------------------------------------------------------------------------


def _hidden_reason(
    row: dict,
    parent_ids: set[str],
    fts_archived: bool,
    transcript_nonempty: bool,
) -> str | None:
    cid = str(row.get("conversation_id") or "")
    try:
        nesting = int(row.get("nesting_depth") or 0)
    except (TypeError, ValueError):
        nesting = 0
    if nesting > 0:
        return "nesting_depth"
    if str(row.get("parent_conversation_id") or "").strip():
        return "parent_conversation_id"
    if cid in parent_ids:
        return "parent_table"
    if str(row.get("agent_name") or "").strip():
        return "workflow_agent"
    killed = row.get("killed")
    if killed not in (None, 0, False, "", "0", "false", "False"):
        return "killed"
    if fts_archived:
        return "fts_archived"
    try:
        step_count = int(row.get("step_count") or 0)
    except (TypeError, ValueError):
        step_count = 0
    if step_count <= 0 and not transcript_nonempty:
        return "empty"
    return None


def _scan_from_summary_db(home: Path, db_path: Path, max_sessions: int) -> tuple[list[dict], list[str], dict]:
    limitations: list[str] = []
    sessions: list[dict] = []
    meta = {"opened_via": None, "summary_db_missing": False}
    with _open_summary_db(db_path) as (conn, opened):
        meta["opened_via"] = opened
        if not _table_exists(conn, "conversation_summaries"):
            raise AntigravitySourceError(
                "unsupported_layout",
                "conversation_summaries 表不存在；不猜测表结构。",
                {"summary_db": str(db_path)},
            )
        info = conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()
        columns = {row[1] for row in info}
        select_parts = []
        for name in SUMMARY_COLUMNS:
            if name in columns:
                select_parts.append(name)
            else:
                select_parts.append(f"NULL AS {name}")
        sql = f"SELECT {', '.join(select_parts)} FROM conversation_summaries"
        rows = [dict(row) for row in conn.execute(sql).fetchall()]

        parent_ids: set[str] = set()
        if _table_exists(conn, "conversation_parents"):
            try:
                for row in conn.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ).fetchall():
                    child = str(row[0] or "").strip()
                    parent = str(row[1] or "").strip()
                    if child:
                        parent_ids.add(child)
            except sqlite3.Error as exc:
                limitations.append(f"conversation_parents 读取失败（不阻断）：{exc}")

        fts_map: dict[str, dict] = {}
        if _table_exists(conn, "conversations_fts"):
            try:
                fts_info = conn.execute("PRAGMA table_info(conversations_fts)").fetchall()
                fts_cols = {row[1] for row in fts_info}
                has_chunk = "chunk_index" in fts_cols
                where = " WHERE chunk_index = 0" if has_chunk else ""
                select_cols = []
                for col in ("conversation_id", "workspace", "project", "archived"):
                    select_cols.append(col if col in fts_cols else f"NULL AS {col}")
                for row in conn.execute(
                    f"SELECT {', '.join(select_cols)} FROM conversations_fts{where} LIMIT 5000"
                ).fetchall():
                    cid = str(row[0] or "").strip()
                    if cid and cid not in fts_map:
                        fts_map[cid] = {
                            "workspace": row[1],
                            "project": row[2],
                            "archived": row[3],
                        }
            except sqlite3.Error as exc:
                limitations.append(f"conversations_fts 回退读取失败（不阻断）：{exc}")

    rows.sort(
        key=lambda item: str(item.get("last_modified_time") or item.get("last_user_input_time") or ""),
        reverse=True,
    )
    if len(rows) > max_sessions:
        limitations.append(f"会话超过上限 {max_sessions}，只列出最近的 {max_sessions} 个")
        rows = rows[:max_sessions]
    for row in rows:
        cid = str(row.get("conversation_id") or "").strip()
        if not cid:
            continue
        fts_row = fts_map.get(cid) or {}
        transcript_path, _full_path = transcript_paths(home, cid)
        transcript_nonempty = transcript_exists_nonempty(home, cid)
        fts_archived = bool(fts_row.get("archived"))
        hidden_reason = _hidden_reason(row, parent_ids, fts_archived, transcript_nonempty)
        visible = hidden_reason is None
        paths = decode_workspace_uris(row.get("workspace_uris"))
        if not paths and fts_row.get("workspace"):
            paths = decode_workspace_uris(fts_row.get("workspace"))
        project = _project_fields(paths)
        title = _clean_title(row.get("title"))
        preview = _clean_preview(row.get("preview"))
        title_source = "summary_title" if title else "first_message"
        updated_at = (
            normalize_timestamp(row.get("last_modified_time"))
            or normalize_timestamp(row.get("last_user_input_time"))
            or _iso_mtime(transcript_path)
        )
        sessions.append(
            {
                "session_id": cid,
                "source": SOURCE_ID,
                "title": title,
                "title_source": title_source,
                "preview": preview,
                "cwd": project["project_path"],
                "project_path": project["project_path"],
                "project": project["project"],
                "project_candidates": project["project_candidates"],
                "updated_at": updated_at,
                "record_count": int(row.get("step_count") or 0),
                "step_count": int(row.get("step_count") or 0),
                "tool_calls": 0,
                "group": project["project"] or "未关联项目",
                "visible": visible,
                "hidden_reason": hidden_reason,
                "agent_name": str(row.get("agent_name") or ""),
                "source_layer": "conversation_summaries",
                "transcript_available": transcript_nonempty,
                "capture_method": "antigravity_transcript",
            }
        )
    hidden_count = sum(1 for item in sessions if not item.get("visible"))
    meta["hidden_count"] = hidden_count
    meta["visible_count"] = len(sessions) - hidden_count
    return sessions, limitations, meta


def _transcript_quick_meta(path: Path) -> dict:
    result = {
        "preview": "",
        "updated_at": _iso_mtime(path),
        "records": 0,
        "tool_calls": 0,
        "hidden_reason": None,
    }
    try:
        if path.stat().st_size <= 0:
            result["hidden_reason"] = "empty"
            return result
    except OSError:
        result["hidden_reason"] = "missing"
        return result
    first_user = ""
    count = 0
    tools = 0
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                if not line.strip():
                    continue
                count += 1
                if count > 5000:
                    break
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                typ = record.get("type")
                if typ == "USER_INPUT" and not first_user:
                    text = _text_value(record.get("content"))
                    if text:
                        first_user = _clean_preview(text)
                if typ == "PLANNER_RESPONSE" and isinstance(record.get("tool_calls"), list):
                    tools += len(record["tool_calls"])
    except OSError:
        result["hidden_reason"] = "unreadable"
        return result
    result["preview"] = first_user
    result["records"] = count
    result["tool_calls"] = tools
    if count <= 0:
        result["hidden_reason"] = "empty"
    return result


def _scan_from_brain(home: Path, max_sessions: int) -> tuple[list[dict], list[str], dict]:
    limitations = ["conversation_summaries.db 不可用；回退枚举 brain/* transcript（summary_db_missing）。"]
    sessions: list[dict] = []
    brain = home / "brain"
    paths: list[Path] = []
    if _is_dir(brain):
        try:
            for child in brain.iterdir():
                if not child.is_dir():
                    continue
                transcript = child / ".system_generated" / "logs" / "transcript.jsonl"
                if _is_file(transcript):
                    paths.append(transcript)
        except OSError as exc:
            limitations.append(f"brain 目录枚举失败: {exc}")
    paths.sort(key=lambda p: p.stat().st_mtime if _is_file(p) else 0, reverse=True)
    if len(paths) > max_sessions:
        limitations.append(f"会话超过上限 {max_sessions}，只列出最近的 {max_sessions} 个")
        paths = paths[:max_sessions]
    for path in paths:
        cid = path.parents[2].name
        meta = _transcript_quick_meta(path)
        visible = meta["hidden_reason"] is None
        sessions.append(
            {
                "session_id": cid,
                "source": SOURCE_ID,
                "title": "",
                "title_source": "first_message",
                "preview": meta["preview"],
                "cwd": None,
                "project_path": None,
                "project": None,
                "project_candidates": [],
                "updated_at": meta["updated_at"],
                "record_count": meta["records"],
                "step_count": meta["records"],
                "tool_calls": meta["tool_calls"],
                "group": "未关联项目",
                "visible": visible,
                "hidden_reason": meta["hidden_reason"],
                "agent_name": "",
                "source_layer": "brain_transcript_scan",
                "transcript_available": True,
                "capture_method": "antigravity_transcript",
            }
        )
    hidden_count = sum(1 for item in sessions if not item.get("visible"))
    meta = {
        "opened_via": "missing_summary_db",
        "summary_db_missing": True,
        "hidden_count": hidden_count,
        "visible_count": len(sessions) - hidden_count,
    }
    return sessions, limitations, meta


def scan_sessions(
    home: str | Path | None = None,
    max_sessions: int = 200,
    env: dict | None = None,
) -> tuple[list[dict], list[str]]:
    """List session metadata without returning conversation bodies."""
    home_path = resolve_antigravity_home(home, env)
    if not _is_dir(home_path):
        return [], [f"未找到 Antigravity 数据目录: {home_path}"]
    db_path = home_path / "conversation_summaries.db"
    limitations: list[str] = []
    if _is_file(db_path):
        try:
            sessions, more, _meta = _scan_from_summary_db(home_path, db_path, max_sessions)
            limitations.extend(more)
            return sessions, limitations
        except AntigravitySourceError as exc:
            limitations.append(f"会话索引库不可读：{exc}")
            return [], limitations
    sessions, more, _meta = _scan_from_brain(home_path, max_sessions)
    limitations.extend(more)
    return sessions, limitations


def session_summaries(
    home: str | Path | None = None, max_sessions: int = 200, env: dict | None = None
) -> tuple[list[dict], list[str]]:
    return scan_sessions(home, max_sessions=max_sessions, env=env)


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------


def _read_jsonl_lines(path: Path, limitations: list[str], label: str) -> tuple[list[dict], int]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AntigravitySourceError(
            "source_unavailable",
            f"Antigravity transcript 不可读: {exc}",
            {"file": label},
        ) from exc
    if len(raw) > MAX_TRANSCRIPT_BYTES:
        limitations.append(f"{label} 超过 {MAX_TRANSCRIPT_BYTES} 字节上限；拒绝整文件加载")
        raw = raw[:MAX_TRANSCRIPT_BYTES]
    text = raw.decode("utf-8-sig", errors="replace")
    records: list[dict] = []
    invalid = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if isinstance(record, dict):
            records.append(record)
        else:
            invalid += 1
    return records, invalid


def load_transcript(home: str | Path, session_id: str) -> dict:
    """Load transcript.jsonl, lazily backfill truncated fields from transcript_full."""
    sid = _safe_session_id(session_id)
    home_path = Path(home)
    path, full_path = transcript_paths(home_path, sid)
    if not _is_file(path):
        raise AntigravitySourceError(
            "source_unavailable",
            "指定 Antigravity 会话的 transcript.jsonl 不存在；不猜测路径。",
            {"session_id": sid},
        )
    limitations: list[str] = []
    records, invalid = _read_jsonl_lines(path, limitations, "transcript.jsonl")
    full_records: list[dict] = []
    full_invalid = 0
    if _is_file(full_path):
        try:
            full_records, full_invalid = _read_jsonl_lines(full_path, limitations, "transcript_full.jsonl")
        except AntigravitySourceError as exc:
            limitations.append(f"transcript_full.jsonl 不可读，截断字段无法回填：{exc}")
    full_by_step: dict = {}
    for row in full_records:
        step = row.get("step_index")
        if step is not None and step not in full_by_step:
            full_by_step[step] = row
    backfilled_fields = 0
    backfilled_records = 0
    unresolved_fields = 0
    for record in records:
        fields = record.get("truncated_fields")
        if not isinstance(fields, list) or not fields:
            continue
        step = record.get("step_index")
        full = full_by_step.get(step) if step is not None else None
        if full is None:
            unresolved_fields += len(fields)
            record["_truncated_unresolved"] = True
            continue
        record_backfilled = 0
        for field in fields:
            if not isinstance(field, str) or not field:
                continue
            if field in full:
                record[field] = full[field]
                backfilled_fields += 1
                record_backfilled += 1
            else:
                unresolved_fields += 1
                record["_truncated_unresolved"] = True
        if record_backfilled:
            backfilled_records += 1
    if invalid:
        limitations.append(f"transcript.jsonl 有 {invalid} 行无法解析，未映射")
    if unresolved_fields:
        limitations.append(
            f"{unresolved_fields} 个截断字段未能在 transcript_full.jsonl 回填；未猜测内容"
        )
    if backfilled_fields:
        limitations.append(
            f"已从 transcript_full.jsonl 回填 {backfilled_records} 条记录的 {backfilled_fields} 个截断字段"
        )
    files = []
    for file_path, key in ((path, f"brain/{sid}/.system_generated/logs/transcript.jsonl"),
                           (full_path, f"brain/{sid}/.system_generated/logs/transcript_full.jsonl")):
        if _is_file(file_path):
            try:
                data = file_path.read_bytes()
                files.append(
                    {
                        "key": key,
                        "path": str(file_path),
                        "size": len(data),
                        "sha256": pc.sha256_bytes(data),
                    }
                )
            except OSError:
                continue
    return {
        "schema_version": SESSION_DETAIL_SCHEMA,
        "session_id": sid,
        "path": str(path),
        "relative_path": f"brain/{sid}/.system_generated/logs/transcript.jsonl",
        "full_path": str(full_path) if _is_file(full_path) else None,
        "files": files,
        "records": records,
        "record_count": len(records),
        "invalid_lines": invalid,
        "full_record_count": len(full_records),
        "full_invalid_lines": full_invalid,
        "backfilled_fields": backfilled_fields,
        "backfilled_records": backfilled_records,
        "truncated_unresolved": unresolved_fields,
        "limitations": limitations,
    }


def load_session(home: str | Path, session_id: str) -> dict:
    """Load one session with metadata when summary DB is available."""
    home_path = Path(home)
    sid = _safe_session_id(session_id)
    loaded = load_transcript(home_path, sid)
    summary_row = None
    summary_limitations: list[str] = []
    db_path = home_path / "conversation_summaries.db"
    if _is_file(db_path):
        try:
            sessions, _lims, _meta = _scan_from_summary_db(home_path, db_path, max_sessions=100000)
            for item in sessions:
                if item.get("session_id") == sid:
                    summary_row = item
                    break
        except AntigravitySourceError as exc:
            summary_limitations.append(f"会话摘要库不可读，仅使用 transcript：{exc}")
    if summary_row:
        loaded["title"] = summary_row.get("title") or ""
        loaded["title_source"] = summary_row.get("title_source") or "first_message"
        loaded["preview"] = summary_row.get("preview") or ""
        loaded["project_path"] = summary_row.get("project_path")
        loaded["cwd"] = summary_row.get("cwd")
        loaded["project"] = summary_row.get("project")
        loaded["project_candidates"] = summary_row.get("project_candidates") or []
        loaded["working_directories"] = []
        loaded["visible"] = summary_row.get("visible", True)
        loaded["hidden_reason"] = summary_row.get("hidden_reason")
        loaded["step_count"] = summary_row.get("step_count")
        loaded["agent_name"] = summary_row.get("agent_name") or ""
        loaded["updated_at"] = summary_row.get("updated_at")
        loaded["source_layer"] = summary_row.get("source_layer") or "conversation_summaries"
    else:
        loaded.setdefault("title", "")
        loaded.setdefault("title_source", "first_message")
        loaded.setdefault("preview", "")
        loaded["project_path"] = None
        loaded["cwd"] = None
        loaded["project"] = None
        loaded["project_candidates"] = []
        loaded["working_directories"] = []
        loaded["visible"] = True
        loaded["hidden_reason"] = None
        loaded["step_count"] = None
        loaded["agent_name"] = ""
        loaded["updated_at"] = None
        loaded["source_layer"] = "brain_transcript_scan"
    loaded["version"] = "unknown"
    loaded["limitations"] = list(loaded.get("limitations") or []) + summary_limitations
    return loaded


# ---------------------------------------------------------------------------
# Turn / tool construction
# ---------------------------------------------------------------------------


def build_antigravity_turns(loaded: dict) -> tuple[list[dict], dict, dict, dict, list[str]]:
    """Map transcript records into Passport turns with deterministic pairing."""
    records = loaded.get("records") or []
    session_id = str(loaded.get("session_id") or "")
    turns: list[dict] = []
    tool_results: dict[str, bytes] = {}
    pending_calls: list[dict] = []
    orphan_records: list[dict] = []
    error_events: list[dict] = []
    redactions: Counter = Counter()
    limitations: list[str] = []
    partial_reasons: list[str] = []
    stats: Counter = Counter()
    models: Counter = Counter()
    unknown_types: Counter = Counter()
    approval_counts: Counter = Counter()
    call_sequence = 0

    def add_limit(message: str) -> None:
        if message not in limitations:
            limitations.append(message)

    def add_partial(reason: str) -> None:
        if reason not in partial_reasons:
            partial_reasons.append(reason)

    for record_index, record in enumerate(records):
        if not isinstance(record, dict):
            stats["unknown_records"] += 1
            continue
        source_flag = str(record.get("source") or "")
        typ = str(record.get("type") or "")
        step_index = record.get("step_index")
        created_at = normalize_timestamp(record.get("created_at"))
        unresolved_truncation = bool(record.get("_truncated_unresolved"))

        if source_flag == "USER_EXPLICIT" and typ == "USER_INPUT":
            stats["user_records"] += 1
            stats["user_input_records"] += 1
            text = _text_value(record.get("content"))
            media_note = _media_summary(record)
            if media_note:
                stats["media_records"] += 1
                text = (text + "\n" + media_note).strip() if text else media_note
            if not text or not text.strip():
                stats["empty_user_messages"] += 1
                add_partial("empty_user_message")
                continue
            if not created_at:
                stats["untimed_records"] += 1
                add_partial("untimed_records")
                add_limit("跳过缺少有效时间戳的用户消息：不伪造时间")
                continue
            redacted, counts = _redact(text, f"turns[{record_index}].user")
            _merge_counts(redactions, counts)
            turn = {
                "turn_id": "",
                "ordinal": len(turns) + 1,
                "source_id": SOURCE_ID,
                "session_id": session_id,
                "role": "user",
                "created_at": created_at,
                "content": redacted,
                "tool_calls": [],
                "native_ref": (
                    {"kind": "rollout_ordinal", "value": str(step_index)}
                    if isinstance(step_index, int)
                    else None
                ),
                "capture_method": "antigravity_transcript",
                "fidelity": "partial" if unresolved_truncation else "full",
            }
            turns.append(turn)
            stats["user_messages"] += 1
            if unresolved_truncation:
                add_partial("truncated_fields_unresolved")
            continue

        if source_flag == "MODEL" and typ == "PLANNER_RESPONSE":
            stats["assistant_records"] += 1
            stats["planner_records"] += 1
            if isinstance(record.get("thinking"), (str, dict, list)) and record.get("thinking"):
                stats["thinking_ignored"] += 1
                add_limit("thinking 字段未写入可见正文（避免撑爆 8k 启动预算）")
            model = record.get("model")
            if isinstance(model, str) and model.strip():
                models[model.strip()] += 1
            text = _text_value(record.get("content")) or ""
            calls: list[dict] = []
            raw_calls = record.get("tool_calls")
            if raw_calls is not None and not isinstance(raw_calls, list):
                stats["unmapped_tool_calls"] += 1
                add_partial("tool_calls_not_list")
                raw_calls = []
            for call_index, raw_call in enumerate(raw_calls or []):
                if not isinstance(raw_call, dict):
                    stats["unmapped_tool_calls"] += 1
                    add_partial("tool_call_not_object")
                    continue
                name = raw_call.get("name")
                if not isinstance(name, str) or not name.strip():
                    stats["tool_calls_without_name"] += 1
                    stats["unmapped_tool_calls"] += 1
                    add_partial("tool_call_missing_name")
                    continue
                raw_args = raw_call.get("args", raw_call.get("arguments"))
                arguments, args_wrapped = _tool_args(
                    raw_args, redactions, f"turns[{record_index}].tool_calls[{call_index}].args"
                )
                if args_wrapped:
                    stats["tool_args_wrapped"] += 1
                    add_limit("部分工具参数不是 JSON 对象；以 raw 字段保留，不猜测结构")
                call_sequence += 1
                step_part = step_index if isinstance(step_index, int) else record_index
                call_id = f"antigravity:{session_id}:{step_part}:{call_index}"
                call = {
                    "call_id": call_id,
                    "name": name.strip(),
                    "arguments": arguments,
                    "status": "unknown",
                    "approval": "unknown",
                    "result_excerpt": None,
                    "result_ref": None,
                }
                stats["tool_call_ids_synthesized"] += 1
                calls.append(call)
                # most recent unclosed is the last one appended; later calls follow in order
                pending_calls.append(call)
                stats["tool_calls"] += 1
            if text.strip():
                redacted_text, counts = _redact(text, f"turns[{record_index}].assistant")
                _merge_counts(redactions, counts)
            else:
                redacted_text = ""
            if not redacted_text.strip() and not calls:
                stats["empty_assistant_messages"] += 1
                add_partial("empty_assistant_message")
                continue
            if not created_at:
                stats["untimed_records"] += 1
                add_partial("untimed_records")
                add_limit("跳过缺少有效时间戳的助手消息：不伪造时间")
                continue
            turn = {
                "turn_id": "",
                "ordinal": len(turns) + 1,
                "source_id": SOURCE_ID,
                "session_id": session_id,
                "role": "assistant",
                "created_at": created_at,
                "content": redacted_text,
                "tool_calls": calls,
                "native_ref": (
                    {"kind": "rollout_ordinal", "value": str(step_index)}
                    if isinstance(step_index, int)
                    else None
                ),
                "capture_method": "antigravity_transcript",
                "fidelity": "partial" if unresolved_truncation else "full",
            }
            turns.append(turn)
            stats["assistant_messages"] += 1
            if unresolved_truncation:
                add_partial("truncated_fields_unresolved")
            continue

        if source_flag == "MODEL" and typ == "GENERIC":
            stats["generic_records"] += 1
            stats["tool_result_records"] += 1
            raw_content = _text_value(record.get("content"))
            error_text = record.get("error")
            if error_text is not None and not isinstance(error_text, str):
                error_text = json.dumps(error_text, ensure_ascii=False, sort_keys=True)
            combined = raw_content or ""
            if error_text:
                combined = (combined + "\n" if combined else "") + str(error_text)
            if record.get("truncated_fields"):
                stats["generic_truncated"] += 1
            excerpt, ref, truncated = _record_result(
                combined if combined or raw_content is not None else None,
                tool_results,
                redactions,
                f"turns[{record_index}].tool_result",
            )
            if truncated:
                stats["tool_results_truncated"] += 1
                add_limit("部分工具结果超过 512KB；result_ref 只保存脱敏后的截断内容")
            raw_status = str(record.get("status") or "").strip().lower()
            exit_code = record.get("exit_code")
            if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                exit_code = None
            if raw_status in ("error", "failed", "failure", "cancelled", "timeout") or (
                exit_code is not None and exit_code != 0
            ):
                status = "error"
            elif raw_status in ("ok", "success", "succeeded", "completed", "done") or exit_code == 0:
                status = "ok"
            else:
                status = "unknown"
            if pending_calls:
                call = pending_calls.pop()
                call["result_excerpt"] = excerpt
                call["result_ref"] = ref
                call["status"] = status
                if exit_code is not None:
                    call["exit_code"] = exit_code
                call["approval"] = "unknown"
                approval_counts["unknown"] += 1
                stats["tool_calls_with_result"] += 1
                if unresolved_truncation:
                    add_partial("truncated_fields_unresolved")
            else:
                stats["orphan_tool_results"] += 1
                orphan_records.append(
                    {
                        "step_index": step_index,
                        "status": status,
                        "exit_code": exit_code,
                        "result_excerpt": excerpt,
                        "result_ref": ref,
                    }
                )
                add_limit("存在没有前序调用的工具输出；只进 orphan 证据")
            if unresolved_truncation:
                add_partial("truncated_fields_unresolved")
            continue

        if source_flag == "SYSTEM" or typ in ("SYSTEM_MESSAGE", "ERROR_MESSAGE"):
            stats["system_records"] += 1
            if typ == "ERROR_MESSAGE" or record.get("error") or record.get("error_code"):
                stats["error_records"] += 1
                err = record.get("error") or record.get("content") or record.get("error_code")
                if isinstance(err, dict):
                    err = err.get("message") or json.dumps(err, ensure_ascii=False, sort_keys=True)
                err_text = redact_text_only(str(err or "系统错误事件")) or "系统错误事件"
                error_events.append(
                    {
                        "step_index": step_index,
                        "error_code": record.get("error_code"),
                        "message": err_text[:300],
                    }
                )
            continue

        stats["unknown_records"] += 1
        key = f"{source_flag or 'unknown'}:{typ or 'unknown'}"
        unknown_types[key] += 1
        add_partial("unknown_records")
        add_limit(f"未知记录类型 {key}；未映射、不猜测")

    if stats["tool_call_ids_synthesized"]:
        add_limit(
            f"{stats['tool_call_ids_synthesized']} 个工具调用在源记录中没有原生 call_id；"
            "以确定性来源坐标（会话+step+序号）标记，不生成随机 ID"
        )
    if pending_calls:
        stats["tool_calls_without_result"] = len(pending_calls)
        add_limit(f"{len(pending_calls)} 个工具调用没有配对的 GENERIC 执行回执；状态保持 unknown")
    if stats["error_records"]:
        add_limit(f"记录到 {stats['error_records']} 条系统错误事件；未映射为用户提问")
    if loaded.get("truncated_unresolved"):
        add_partial("truncated_fields_unresolved")
    if loaded.get("invalid_lines"):
        add_partial("invalid_transcript_lines")
    if loaded.get("backfilled_fields"):
        stats["backfilled_fields"] = loaded.get("backfilled_fields")
    if redactions:
        stats["redactions"] = dict(redactions)
        total = sum(redactions.values())
        add_limit(f"落盘前已执行确定性脱敏（{total} 处敏感信息）")

    for turn in turns:
        turn["turn_id"] = "AT-" + pc.sha256_bytes(
            f"{session_id}:{turn['ordinal']}".encode("utf-8")
        )[:12].upper()

    if orphan_records:
        lines = [
            json.dumps(row, ensure_ascii=False, separators=(",", ":"))
            for row in orphan_records
        ]
        tool_results[ORPHAN_FILE] = ("\n".join(lines) + "\n").encode("utf-8")

    stats["mapped_message_turns"] = stats["user_messages"] + stats["assistant_messages"]
    stats["conversation_records"] = stats["user_records"] + stats["assistant_records"]
    stats["models"] = dict(models)
    stats["unknown_record_types"] = dict(unknown_types)
    stats["approval_decisions"] = dict(approval_counts)
    stats["partial_reasons"] = partial_reasons
    stats["turns"] = len(turns)
    detail = {
        "schema_version": SESSION_DETAIL_SCHEMA,
        "id": session_id,
        "file": loaded.get("relative_path") or "",
        "sha256": next(
            (item.get("sha256") for item in loaded.get("files") or [] if str(item.get("key", "")).endswith("transcript.jsonl")),
            None,
        ),
        "records": loaded.get("record_count", len(records)),
        "user_records": stats["user_records"],
        "assistant_records": stats["assistant_records"],
        "generic_records": stats["generic_records"],
        "system_records": stats["system_records"],
        "error_records": stats["error_records"],
        "user_messages": stats["user_messages"],
        "assistant_messages": stats["assistant_messages"],
        "tool_calls": stats["tool_calls"],
        "tool_calls_with_result": stats["tool_calls_with_result"],
        "orphan_tool_results": stats["orphan_tool_results"],
        "tool_results_truncated": stats["tool_results_truncated"],
        "backfilled_fields": loaded.get("backfilled_fields", 0),
        "backfilled_records": loaded.get("backfilled_records", 0),
        "truncated_unresolved": loaded.get("truncated_unresolved", 0),
        "invalid_lines": loaded.get("invalid_lines", 0),
        "models": sorted(models),
        "mixed_models": len(models) > 1,
        "unknown_record_types": dict(unknown_types),
        "redactions": dict(redactions),
        "error_summary": error_events[:50],
        "partial_reasons": partial_reasons,
        "limitations": limitations,
    }
    return turns, tool_results, dict(stats), detail, limitations


# ---------------------------------------------------------------------------
# Agent / manifest
# ---------------------------------------------------------------------------


def antigravity_model_block(loaded: dict, stats: dict) -> dict:
    models = sorted(stats.get("models") or {})
    if len(models) == 1:
        return {"provider": "Google Antigravity", "name": models[0], "known": True}
    if len(models) > 1:
        return {"provider": "Google Antigravity", "name": "mixed", "known": False}
    return {"provider": "Google Antigravity", "name": "unknown", "known": False}


def build_antigravity_agent(loaded: dict, stats: dict) -> dict:
    session_id = str(loaded.get("session_id") or "")
    title = _clean_title(loaded.get("title"))
    if title:
        display_name = title
        display_name_source = "source_title"
    else:
        display_name = f"Antigravity 会话 {session_id[:8]}"
        display_name_source = "generated"
    return {
        "agent_id": "ap-antigravity-" + pc.sha256_bytes(session_id.encode("utf-8"))[:12],
        "display_name": display_name,
        "display_name_source": display_name_source,
        "role": "unknown",
        "goals": [],
        "source_host": {
            "tool": "Antigravity",
            "product": "Antigravity",
            "version": str(loaded.get("version") or "unknown"),
        },
        "model": antigravity_model_block(loaded, stats),
        "system_prompt_ref": None,
        "capabilities": [],
        "identity_source": "generated",
    }


def build_antigravity_manifest(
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
    partial_reasons = list(stats.get("partial_reasons") or [])
    if stats.get("mapped_message_turns", 0) == 0:
        conversation_status = "missing"
    elif partial_reasons or stats.get("unknown_records") or stats.get("untimed_records"):
        conversation_status = "partial"
    else:
        conversation_status = "full"
    tool_calls = int(stats.get("tool_calls") or 0)
    with_result = int(stats.get("tool_calls_with_result") or 0)
    tool_trace_status = "missing" if tool_calls == 0 else "full"
    if stats.get("unknown_records") or stats.get("unmapped_tool_calls"):
        tool_trace_status = "partial"
    tool_results_status = (
        "missing"
        if tool_calls == 0
        else ("full" if with_result >= tool_calls else "partial")
    )
    model = antigravity_model_block(loaded, stats)
    layers = {
        "identity": {
            "status": "source_metadata_only",
            "source": "antigravity_conversation_summaries",
            "missing": list(EXCLUDED_MISSING),
        },
        "conversation": {
            "status": conversation_status,
            "source": "antigravity_transcript.user_input/planner_response",
            **(
                {"unmapped_item_types": sorted(stats.get("unknown_record_types") or {})}
                if stats.get("unknown_record_types")
                else {}
            ),
        },
        "tool_trace": {
            "status": tool_trace_status,
            "source": "antigravity_transcript.planner_response.tool_calls",
            **(
                {"unmapped_item_types": ["tool_call_without_native_id"]}
                if stats.get("tool_call_ids_synthesized")
                else {}
            ),
        },
        "tool_results": {
            "status": tool_results_status,
            "source": "antigravity_transcript.generic",
            **(
                {"missing": ["tool_result_without_pair"]}
                if stats.get("orphan_tool_results")
                else {}
            ),
        },
        "approvals": {
            "status": "missing",
            "source": "antigravity_has_no_item_level_approval",
            "missing": ["item_level_approval"],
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
            "source": "antigravity_transcript_has_no_verified_system_prompt",
            "missing": ["native_system_prompt"],
        },
        "model": {
            "status": "known" if model["known"] else "missing",
            "source": "antigravity_transcript.planner_response.model",
            **(
                {"missing": ["mixed_models"]}
                if not model["known"] and model["name"] == "mixed"
                else {}
            ),
        },
    }
    source = {
        "kind": "antigravity",
        "tool": "Antigravity",
        "product": "Antigravity",
        "version": str(loaded.get("version") or "unknown"),
    }
    manifest = {
        "passport_version": pc.PASSPORT_VERSION,
        "passport_id": "ap-antigravity-"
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
# Read-only hash scope and probe
# ---------------------------------------------------------------------------


def _source_hash_scope(home: Path | None, session_file: Path | None = None, session_id: str | None = None) -> dict:
    """Fingerprint the read-only database and transcript files without copying them."""
    scope: dict[str, str] = {}
    if home is not None:
        home = Path(home)
        db = home / "conversation_summaries.db"
        if _is_file(db):
            try:
                db_path = db
                size = db_path.stat().st_size
                if size <= HASH_FULL_LIMIT_BYTES:
                    scope["conversation_summaries.db"] = pc.sha256_bytes(db_path.read_bytes())
                else:
                    scope["conversation_summaries.db"] = f"stat:{size}:{db_path.stat().st_mtime_ns}"
            except OSError:
                pass
        if session_id:
            try:
                path, full_path = transcript_paths(home, session_id)
            except AntigravitySourceError:
                path = full_path = None
            if path is not None and _is_file(path):
                try:
                    scope[f"brain/{session_id}/.system_generated/logs/transcript.jsonl"] = pc.sha256_bytes(path.read_bytes())
                except OSError:
                    pass
            if full_path is not None and _is_file(full_path):
                try:
                    scope[f"brain/{session_id}/.system_generated/logs/transcript_full.jsonl"] = pc.sha256_bytes(full_path.read_bytes())
                except OSError:
                    pass
    if session_file is not None:
        session_file = Path(session_file)
        if _is_file(session_file):
            try:
                scope[f"file:{session_file.name}"] = pc.sha256_bytes(session_file.read_bytes())
            except OSError:
                pass
    return scope


def _query_summary_db_readonly(db_path: Path) -> dict:
    """Read-only structural probe; never mutates the DB and records the open mode."""
    info = {
        "available": False,
        "opened_via": None,
        "tables": [],
        "conversation_summaries": 0,
        "hidden": 0,
        "visible": 0,
        "error": None,
    }
    if not _is_file(db_path):
        info["error"] = "summary_db_missing"
        return info
    try:
        with _open_summary_db(db_path) as (conn, opened):
            info["opened_via"] = opened
            tables = [
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
            ]
            info["tables"] = tables
            if "conversation_summaries" in tables:
                row = conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()
                info["conversation_summaries"] = int(row[0] or 0)
            info["available"] = True
    except (AntigravitySourceError, sqlite3.Error) as exc:
        info["error"] = str(exc)
    return info


def probe_antigravity(
    home: str | Path | None = None,
    *,
    max_sessions: int = 200,
    env: dict | None = None,
) -> dict:
    home_path = resolve_antigravity_home(home, env)
    result = {
        "schema_version": PROBE_SCHEMA,
        "source": SOURCE_ID,
        "available": False,
        "found": False,
        "home": str(home_path),
        "summary_db": _query_summary_db_readonly(home_path / "conversation_summaries.db"),
        "cli": detect_antigravity_cli(),
        "sessions": [],
        "session_count": 0,
        "visible_count": 0,
        "hidden_count": 0,
        "hidden_by_reason": {},
        "verified_fields": [
            "conversation_id",
            "title",
            "preview",
            "step_count",
            "last_modified_time",
            "workspace_uris",
            "agent_name",
            "parent_conversation_id",
            "nesting_depth",
            "killed",
            "transcript.type",
            "transcript.source",
            "transcript.step_index",
            "transcript.created_at",
            "transcript.tool_calls",
        ],
        "mapped_record_types": ["USER_INPUT", "PLANNER_RESPONSE", "GENERIC"],
        "ignored_record_types": ["SYSTEM_MESSAGE", "ERROR_MESSAGE"],
        "system_prompt": "missing",
        "limitations": [],
    }
    if not _is_dir(home_path):
        result["limitations"].append("未检测到 Antigravity 数据目录；不扫描其他磁盘位置猜测。")
        return result
    result["found"] = True
    if result["summary_db"]["error"]:
        result["limitations"].append(f"会话索引库探测失败：{result['summary_db']['error']}")
    sessions, limitations = scan_sessions(home_path, max_sessions=max_sessions, env=env)
    result["sessions"] = sessions
    result["session_count"] = len(sessions)
    result["visible_count"] = sum(1 for item in sessions if item.get("visible") is not False)
    result["hidden_count"] = result["session_count"] - result["visible_count"]
    reasons: Counter = Counter()
    for item in sessions:
        if item.get("visible") is False:
            reasons[str(item.get("hidden_reason") or "hidden")] += 1
    result["hidden_by_reason"] = dict(reasons)
    result["limitations"].extend(limitations)
    result["available"] = True
    return result


def write_probe_evidence(out_dir: str | Path, result: dict) -> dict:
    """Write a sanitized read-only probe record into an evidence directory."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Never persist local absolute home paths in evidence.
    safe = json.loads(json.dumps(result, ensure_ascii=False))
    if isinstance(safe.get("home"), str):
        safe["home"] = "<antigravity_home>"
    db_info = safe.get("summary_db")
    if isinstance(db_info, dict):
        db_info.pop("path", None)
    for session in safe.get("sessions") or []:
        for key in ("project_path", "cwd"):
            session.pop(key, None)
    target = out / "antigravity_probe.json"
    target.write_text(
        json.dumps(safe, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return {"path": str(target), "schema_version": PROBE_SCHEMA}
