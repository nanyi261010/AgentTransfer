"""Phase 21: unified SQLite storage foundation (stdlib only).

Contains:
- versioned schema migrations (schema_migrations + PRAGMA user_version)
- WAL / busy_timeout connection helpers and multi-process write retry
- path normalization, git identity and project identity resolution
- capture settings, pause/resume and TRAE collector policy sidecar
- project/source/session upsert primitives used by `unified_data.py`
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
DATA_LAYER_VERSION = "agenttransfer.data.v2"
SCHEMA_VERSION = 2
TZ = timezone(timedelta(hours=8))
SOURCE_LABELS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "trae": "TRAE",
    "cursor": "Cursor",
    "antigravity": "Antigravity",
}
SOURCE_ORDER = ("codex", "claude", "trae")
FIVE_SOURCE_ORDER = ("codex", "claude", "trae", "antigravity", "cursor")
BUSY_TIMEOUT_SECONDS = 5.0
RETRY_DELAYS = (0.05, 0.10, 0.20, 0.40, 0.80, 1.20)


class DataLayerError(RuntimeError):
    """Base error for the unified data layer."""


class SchemaVersionError(DataLayerError):
    """The database schema is newer than this program or has a bad checksum."""


class NotFoundError(DataLayerError):
    """A requested project/session/message row does not exist."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def now_ts() -> float:
    return time.time()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_hash(text: str) -> str:
    return "sha256:" + sha256_text(text)


def clean_unique(values) -> list:
    seen = set()
    rows = []
    for value in values or []:
        if value in (None, ""):
            continue
        if value in seen:
            continue
        seen.add(value)
        rows.append(value)
    return rows


def default_db_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "AgentTransfer" / "data" / "agenttransfer.db"


def normalize_timestamp(value):
    """Return ``(iso_with_offset, parsed_ok)``; unparseable values stay as-is."""
    if value is None:
        return None, True
    if not isinstance(value, str):
        return None, False
    raw = value.strip()
    if not raw:
        return None, True
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw, False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed.astimezone(TZ).isoformat(timespec="milliseconds"), True


def ms_to_iso(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(value / 1000.0, TZ).isoformat(timespec="milliseconds")
    except (OverflowError, OSError, ValueError):
        return None


def project_id_for(root_key: str) -> str:
    return "prj_" + sha256_text(root_key)[:12]


def session_id_for(source: str, source_session_id: str) -> str:
    return f"ses_{source}_{sha256_text(source_session_id)[:12]}"


def message_id_for(session_id: str, seq: int, role: str, c_hash: str) -> str:
    return "msg_" + sha256_text(f"{session_id}|{seq}|{role}|{c_hash}")[:16]


def tool_call_id_for(session_id: str, seq: int, name: str, source_call_id: str) -> str:
    return "tool_" + sha256_text(f"{session_id}|{seq}|{name}|{source_call_id}")[:16]


# ---------------------------------------------------------------------------
# Path normalization, git identity and project identity
# ---------------------------------------------------------------------------


def normalize_path_text(raw) -> str:
    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str):
        return ""
    text = raw.strip().strip('"').strip("'")
    if not text:
        return ""
    if text.startswith("\\\\?\\") or text.startswith("\\\\.\\"):
        text = text[4:]
    elif text.startswith("//?/"):
        text = text[4:]
    try:
        if os.name == "nt":
            text = text.replace("/", "\\")
        text = os.path.normpath(text)
    except (OSError, ValueError):
        return ""
    if len(text) > 3:
        text = text.rstrip("\\/")
    return text


def path_key(raw) -> str:
    text = normalize_path_text(raw)
    return os.path.normcase(text) if text else ""


def _path_under(key: str, prefix: str) -> bool:
    prefix = prefix.rstrip("\\/")
    return key == prefix or key.startswith(prefix + os.sep)


def find_git_root(path_text: str) -> str | None:
    text = normalize_path_text(path_text)
    if not text:
        return None
    current = Path(text)
    for candidate in (current, *current.parents):
        try:
            if (candidate / ".git").exists():
                return normalize_path_text(str(candidate))
        except OSError:
            continue
    return None


def read_git_origin_url(git_root: str | None) -> str | None:
    if not git_root:
        return None
    dotgit = Path(git_root) / ".git"
    config_path = None
    try:
        if dotgit.is_dir():
            config_path = dotgit / "config"
        elif dotgit.is_file():
            first = dotgit.read_text(encoding="utf-8", errors="replace").splitlines()[0]
            if first.lower().startswith("gitdir:"):
                raw = first.split(":", 1)[1].strip()
                gitdir = Path(raw)
                if not gitdir.is_absolute():
                    gitdir = Path(git_root) / gitdir
                config_path = gitdir / "config"
        if config_path is None or not config_path.is_file():
            return None
        section = ""
        for line in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped[1:-1].strip().lower()
                continue
            if "remote" in section and "origin" in section and "=" in stripped:
                key, value = stripped.split("=", 1)
                if key.strip().lower() == "url" and value.strip():
                    return value.strip()
    except (OSError, IndexError):
        return None
    return None


def resolve_project_identity(candidates) -> dict | None:
    """Resolve candidate paths into a stable project identity (no DB access)."""
    cleaned = []
    seen = set()
    for raw in candidates or []:
        text = normalize_path_text(raw)
        if not text:
            continue
        key = path_key(text)
        if key in seen:
            continue
        seen.add(key)
        cleaned.append((text, key))
    if not cleaned:
        return None
    chosen_git = None
    chosen_path = None
    for text, _key in cleaned:
        git_root = find_git_root(text)
        if git_root:
            chosen_git = git_root
            chosen_path = text
            break
    if chosen_path is None:
        for text, _key in cleaned:
            try:
                if Path(text).is_dir():
                    chosen_path = text
                    break
            except OSError:
                continue
    if chosen_path is None:
        chosen_path = cleaned[0][0]
    root_path = chosen_git or chosen_path
    root_key = path_key(root_path)
    candidate_keys = clean_unique([root_key, path_key(chosen_path)] + [key for _t, key in cleaned])
    name = Path(root_path).name or root_path
    return {
        "root_path": root_path,
        "root_key": root_key,
        "name": name,
        "identity_kind": "git" if chosen_git else "directory",
        "git_root": chosen_git,
        "git_origin_url": read_git_origin_url(chosen_git) if chosen_git else None,
        "observed_path": chosen_path,
        "observed_key": path_key(chosen_path),
        "candidate_paths": [text for text, _k in cleaned],
        "candidate_keys": candidate_keys,
    }


def identity_is_excluded(identity: dict | None, settings: dict) -> bool:
    if not identity:
        return False
    excluded = [path_key(item) for item in settings.get("excluded_projects") or []]
    excluded = [item for item in excluded if item]
    if not excluded:
        return False
    keys = set(identity.get("candidate_keys") or [])
    keys.update([identity.get("root_key", ""), identity.get("observed_key", "")])
    keys.discard("")
    for prefix in excluded:
        for key in keys:
            if _path_under(key, prefix):
                return True
    return False


def identity_scope_allowed(identity: dict | None, settings: dict) -> bool:
    if settings.get("scope") != "selected_projects":
        return True
    if not identity:
        return False
    allowed = [path_key(item) for item in settings.get("authorized_projects") or []]
    allowed = [item for item in allowed if item]
    if not allowed:
        return False
    keys = set(identity.get("candidate_keys") or [])
    keys.update([identity.get("root_key", ""), identity.get("observed_key", "")])
    keys.discard("")
    for prefix in allowed:
        for key in keys:
            if _path_under(key, prefix):
                return True
    return False


# ---------------------------------------------------------------------------
# Schema migrations
# ---------------------------------------------------------------------------

_MIGRATION_1 = (
    """
    CREATE TABLE projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        root_path TEXT NOT NULL,
        root_key TEXT NOT NULL UNIQUE,
        identity_kind TEXT NOT NULL,
        git_root TEXT,
        git_origin_url TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE project_roots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        root_path TEXT NOT NULL,
        root_key TEXT NOT NULL UNIQUE,
        is_git_root INTEGER NOT NULL DEFAULT 0,
        is_observed INTEGER NOT NULL DEFAULT 1,
        git_origin_url TEXT,
        first_seen_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_project_roots_project ON project_roots(project_id)",
    """
    CREATE TABLE sources (
        id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        kind TEXT NOT NULL,
        detected INTEGER NOT NULL DEFAULT 0,
        data_path TEXT,
        enabled INTEGER NOT NULL DEFAULT 1,
        capture_paused INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'unknown',
        capabilities_json TEXT NOT NULL DEFAULT '{}',
        limitations_json TEXT NOT NULL DEFAULT '[]',
        config_json TEXT NOT NULL DEFAULT '{}',
        detected_at TEXT,
        last_scan_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        source_session_id TEXT NOT NULL,
        project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
        title TEXT NOT NULL DEFAULT '',
        title_source TEXT NOT NULL DEFAULT '',
        preview TEXT NOT NULL DEFAULT '',
        cwd TEXT,
        created_at TEXT,
        updated_at TEXT,
        message_count INTEGER NOT NULL DEFAULT 0,
        tool_call_count INTEGER NOT NULL DEFAULT 0,
        record_count INTEGER NOT NULL DEFAULT 0,
        capture_method TEXT NOT NULL DEFAULT '',
        capture_status TEXT NOT NULL DEFAULT 'captured',
        source_path TEXT,
        source_sha256 TEXT,
        source_size INTEGER,
        indexed_at TEXT NOT NULL,
        limitations_json TEXT NOT NULL DEFAULT '[]',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(source, source_session_id)
    )
    """,
    "CREATE INDEX idx_sessions_source ON sessions(source)",
    "CREATE INDEX idx_sessions_project ON sessions(project_id)",
    "CREATE INDEX idx_sessions_updated ON sessions(updated_at)",
    """
    CREATE TABLE messages (
        id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        project_id TEXT,
        seq INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        timestamp TEXT,
        capture_method TEXT NOT NULL,
        capture_status TEXT NOT NULL,
        source_message_id TEXT,
        content_hash TEXT NOT NULL,
        attachments_json TEXT NOT NULL DEFAULT '[]',
        limitations_json TEXT NOT NULL DEFAULT '[]',
        source_ref_json TEXT NOT NULL DEFAULT '{}',
        turn_index INTEGER,
        created_at TEXT NOT NULL,
        UNIQUE(session_id, seq)
    )
    """,
    "CREATE INDEX idx_messages_session ON messages(session_id, seq)",
    "CREATE INDEX idx_messages_project ON messages(project_id)",
    "CREATE INDEX idx_messages_hash ON messages(content_hash)",
    """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        source_event_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        source_session_id TEXT NOT NULL DEFAULT '',
        received_at TEXT,
        payload_json TEXT NOT NULL,
        content_sha256 TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL DEFAULT 0,
        processing_status TEXT NOT NULL DEFAULT 'pending',
        processed_session_id TEXT,
        processed_at TEXT,
        limitations_json TEXT NOT NULL DEFAULT '[]',
        UNIQUE(source, source_event_id)
    )
    """,
    "CREATE INDEX idx_events_session ON events(source, source_session_id)",
    """
    CREATE TABLE tool_calls (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        message_id TEXT,
        seq INTEGER NOT NULL,
        source_call_id TEXT,
        name TEXT NOT NULL,
        arguments_json TEXT NOT NULL DEFAULT '{}',
        result_excerpt TEXT,
        result_source TEXT NOT NULL DEFAULT 'none',
        status TEXT NOT NULL DEFAULT 'unknown',
        timestamp TEXT,
        limitations_json TEXT NOT NULL DEFAULT '[]',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        UNIQUE(session_id, seq)
    )
    """,
    "CREATE INDEX idx_tool_calls_session ON tool_calls(session_id, seq)",
    """
    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE requirements (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        content TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',
        confirmed_by TEXT,
        evidence_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE decisions (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        title TEXT NOT NULL DEFAULT '',
        statement TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE tasks (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'draft',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE evidence (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        session_id TEXT,
        message_id TEXT,
        source TEXT,
        quote TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE transfers (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        source TEXT,
        target TEXT,
        status TEXT NOT NULL DEFAULT 'draft',
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)


# Phase 23: development memory, evidence ownership, revision audit and conflicts.
_MIGRATION_2 = (
    "ALTER TABLE requirements ADD COLUMN kind TEXT NOT NULL DEFAULT 'requirement'",
    "ALTER TABLE requirements ADD COLUMN topic_key TEXT",
    "ALTER TABLE requirements ADD COLUMN source TEXT",
    "ALTER TABLE requirements ADD COLUMN session_id TEXT",
    "ALTER TABLE requirements ADD COLUMN message_id TEXT",
    "ALTER TABLE requirements ADD COLUMN turn_index INTEGER",
    "ALTER TABLE requirements ADD COLUMN rationale TEXT",
    "ALTER TABLE requirements ADD COLUMN confidence TEXT",
    "ALTER TABLE requirements ADD COLUMN supersedes TEXT",
    "ALTER TABLE requirements ADD COLUMN superseded_by TEXT",
    "ALTER TABLE requirements ADD COLUMN rejected_by TEXT",
    "ALTER TABLE requirements ADD COLUMN origin TEXT NOT NULL DEFAULT 'extracted'",
    "ALTER TABLE requirements ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE decisions ADD COLUMN topic_key TEXT",
    "ALTER TABLE decisions ADD COLUMN confirmed_by TEXT",
    "ALTER TABLE decisions ADD COLUMN source TEXT",
    "ALTER TABLE decisions ADD COLUMN session_id TEXT",
    "ALTER TABLE decisions ADD COLUMN message_id TEXT",
    "ALTER TABLE decisions ADD COLUMN turn_index INTEGER",
    "ALTER TABLE decisions ADD COLUMN rationale TEXT",
    "ALTER TABLE decisions ADD COLUMN confidence TEXT",
    "ALTER TABLE decisions ADD COLUMN decided_at TEXT",
    "ALTER TABLE decisions ADD COLUMN supersedes TEXT",
    "ALTER TABLE decisions ADD COLUMN superseded_by TEXT",
    "ALTER TABLE decisions ADD COLUMN rejected_by TEXT",
    "ALTER TABLE decisions ADD COLUMN origin TEXT NOT NULL DEFAULT 'extracted'",
    "ALTER TABLE decisions ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE tasks ADD COLUMN source TEXT",
    "ALTER TABLE tasks ADD COLUMN session_id TEXT",
    "ALTER TABLE tasks ADD COLUMN message_id TEXT",
    "ALTER TABLE tasks ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE tasks ADD COLUMN confidence TEXT",
    "ALTER TABLE tasks ADD COLUMN task_kind TEXT",
    "ALTER TABLE tasks ADD COLUMN origin TEXT NOT NULL DEFAULT 'extracted'",
    "ALTER TABLE evidence ADD COLUMN seq INTEGER",
    "ALTER TABLE evidence ADD COLUMN role TEXT",
    "ALTER TABLE evidence ADD COLUMN quote_hash TEXT",
    "ALTER TABLE evidence ADD COLUMN owner_type TEXT",
    "ALTER TABLE evidence ADD COLUMN owner_id TEXT",
    "ALTER TABLE evidence ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}'",
    """
    CREATE TABLE memory_conflicts (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        kind TEXT NOT NULL DEFAULT 'value_conflict',
        topic_key TEXT,
        summary TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        severity TEXT NOT NULL DEFAULT 'warning',
        requirement_ids_json TEXT NOT NULL DEFAULT '[]',
        decision_ids_json TEXT NOT NULL DEFAULT '[]',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        resolution TEXT,
        origin TEXT NOT NULL DEFAULT 'extracted',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE memory_revisions (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        action TEXT NOT NULL,
        old_status TEXT,
        new_status TEXT,
        old_content TEXT,
        new_content TEXT,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE memory_extractions (
        id TEXT PRIMARY KEY,
        project_id TEXT,
        scope_key TEXT NOT NULL,
        rules_version TEXT,
        summary_json TEXT NOT NULL DEFAULT '{}',
        limitations_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX idx_requirements_project ON requirements(project_id)",
    "CREATE INDEX idx_requirements_topic ON requirements(project_id, topic_key)",
    "CREATE INDEX idx_decisions_project ON decisions(project_id)",
    "CREATE INDEX idx_tasks_project ON tasks(project_id)",
    "CREATE INDEX idx_evidence_message ON evidence(session_id, message_id)",
    "CREATE INDEX idx_evidence_owner ON evidence(owner_type, owner_id)",
    "CREATE INDEX idx_conflicts_project ON memory_conflicts(project_id, status)",
    "CREATE INDEX idx_revisions_entity ON memory_revisions(entity_type, entity_id)",
)


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    statements: tuple[str, ...]

    def checksum(self) -> str:
        return sha256_text(f"{self.version}\n{self.description}\n" + "\n".join(self.statements))


MIGRATIONS = (
    Migration(1, "initial unified data schema", tuple(_MIGRATION_1)),
    Migration(2, "development memory, evidence and conflicts", tuple(_MIGRATION_2)),
)

DEFAULT_CAPTURE_SETTINGS = {
    "save_user_prompt": True,
    "save_assistant_reply": True,
    "save_tool_arguments": False,
    "save_tool_results": False,
    "save_attachments": False,
    "scope": "all_authorized_projects",
    "retention": "keep_forever",
    "paused": False,
    "excluded_projects": [],
    "authorized_projects": [],
}
BOOL_SETTING_KEYS = (
    "save_user_prompt",
    "save_assistant_reply",
    "save_tool_arguments",
    "save_tool_results",
    "save_attachments",
    "paused",
)
LIST_SETTING_KEYS = ("excluded_projects", "authorized_projects")


def validate_settings(settings: dict) -> None:
    if not isinstance(settings, dict):
        raise ValueError("捕获设置必须是 JSON 对象")
    for key in settings:
        if key not in DEFAULT_CAPTURE_SETTINGS:
            raise ValueError(f"未知捕获设置项: {key}")
    for key in BOOL_SETTING_KEYS:
        if key in settings and not isinstance(settings[key], bool):
            raise ValueError(f"设置项 {key} 必须是布尔值")
    for key in LIST_SETTING_KEYS:
        if key in settings:
            value = settings[key]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"设置项 {key} 必须是字符串列表")
    if "scope" in settings and settings["scope"] not in (
        "selected_projects",
        "all_authorized_projects",
    ):
        raise ValueError("scope 只能是 selected_projects 或 all_authorized_projects")
    if "retention" in settings and (
        not isinstance(settings["retention"], str) or not settings["retention"].strip()
    ):
        raise ValueError("retention 必须是非空字符串")


def _connect_writable(db_path: Path, timeout: float = BUSY_TIMEOUT_SECONDS) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=timeout)
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def connect_readonly(db_path: Path, timeout: float = 2.0) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise DataLayerError(f"数据库尚未初始化: {path}")
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    con.row_factory = sqlite3.Row
    con.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    return con


def _is_busy(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def classify_database_error(exc: BaseException) -> dict:
    """Map raw SQLite / IO failures to stable kinds and user-facing guidance."""
    text = f"{type(exc).__name__}: {exc}".lower()
    if "disk is full" in text or "disk full" in text or "no space left" in text or "full" in text and "database or disk" in text:
        return {
            "kind": "disk_full",
            "label": "磁盘空间不足",
            "retryable": False,
            "message": "磁盘空间不足，数据库写入未完成；已有数据未被覆盖，请清理空间后重试。",
            "suggestion": "清理磁盘空间或移动数据库到剩余空间更大的磁盘后重试；必要时先备份数据库。",
        }
    if (
        "malformed" in text
        or "not a database" in text
        or "file is encrypted" in text
        or "database corrupt" in text
        or "corrupt" in text
    ):
        return {
            "kind": "corrupt",
            "label": "数据库损坏",
            "retryable": False,
            "message": "统一数据库文件损坏或不是有效的 SQLite 数据库，已停止写入以保护原始数据。",
            "suggestion": "不要覆盖原数据库；从 backups 目录选择最近的有效备份，使用数据库恢复接口恢复，或保留损坏文件后重新初始化。",
        }
    if "readonly" in text or "read-only" in text or "attempt to write a readonly" in text:
        return {
            "kind": "readonly",
            "label": "数据库只读",
            "retryable": False,
            "message": "数据库或所在目录当前只读，无法写入；已有数据未被修改。",
            "suggestion": "检查数据库文件与所在目录的写权限，或将数据库移动到可写目录后重试。",
        }
    if "locked" in text or "busy" in text:
        return {
            "kind": "busy",
            "label": "数据库忙/被锁",
            "retryable": True,
            "message": "数据库正被其他进程写入（忙/锁），已重试仍未完成；已完成的写入保持事务一致。",
            "suggestion": "等待其他迁移/扫描任务结束后重试；不要同时运行多个数据库维护操作。",
        }
    if "unable to open" in text or "cannot open" in text or "disk i/o" in text or "ioerr" in text:
        return {
            "kind": "unavailable",
            "label": "数据库暂不可用",
            "retryable": True,
            "message": "无法打开数据库文件或发生磁盘 I/O 错误。",
            "suggestion": "检查数据库路径、磁盘连接与文件权限后重试。",
        }
    return {
        "kind": "database_error",
        "label": "数据库错误",
        "retryable": False,
        "message": "数据库操作失败，事务已回滚。",
        "suggestion": "查看数据库健康检查与备份列表，确认数据库完好后重试。",
    }


def _peek_applied_version(db_path: Path) -> int:
    path = Path(db_path)
    if not path.is_file() or path.stat().st_size == 0:
        return 0
    con = None
    try:
        con = connect_readonly(path, timeout=0.5)
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "schema_migrations" in tables:
            row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            return int(row[0] or 0)
        row = con.execute("PRAGMA user_version").fetchone()
        return int(row[0] or 0)
    except (sqlite3.Error, DataLayerError):
        return 0
    finally:
        if con is not None:
            con.close()


def _backup_database(db_path: Path) -> Path:
    path = Path(db_path)
    backup_dir = path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}-backup-{stamp}.db"
    counter = 1
    while target.exists():
        target = backup_dir / f"{path.stem}-backup-{stamp}-{counter}.db"
        counter += 1
    source = sqlite3.connect(str(path))
    try:
        dest = sqlite3.connect(str(target))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    return target


def apply_migrations(
    db_path: Path,
    migrations=None,
    *,
    backup: bool = True,
) -> dict:
    """Apply pending versioned migrations atomically; safe across processes."""
    path = Path(db_path)
    migrations = sorted(
        MIGRATIONS if migrations is None else migrations, key=lambda item: item.version
    )
    if not migrations:
        return {"db": str(path), "version": 0, "applied": [], "backup": None}
    versions = [item.version for item in migrations]
    if len(set(versions)) != len(versions) or min(versions) < 1:
        raise DataLayerError("迁移版本号必须为递增的正整数且不能重复")
    latest = max(versions)
    lookup = {item.version: item for item in migrations}

    peek = _peek_applied_version(path)
    if peek > latest:
        raise SchemaVersionError(f"数据库版本 {peek} 高于当前程序支持的 {latest}，拒绝降级打开")

    backup_path = None
    if backup and 0 < peek < latest and path.is_file() and path.stat().st_size > 0:
        backup_path = _backup_database(path)

    last_error = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        con = None
        try:
            con = _connect_writable(path)
            try:
                con.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    description TEXT NOT NULL,
                    applied_at TEXT NOT NULL,
                    checksum TEXT NOT NULL
                )
                """
            )
            user_version = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
            rows = con.execute(
                "SELECT version, checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
            applied_versions = [int(row[0]) for row in rows]
            current = max(applied_versions) if applied_versions else 0
            if current > latest or user_version > latest:
                raise SchemaVersionError(
                    f"数据库版本 {max(current, user_version)} 高于当前程序支持的 {latest}，拒绝降级打开"
                )
            for row in rows:
                known = lookup.get(int(row[0]))
                if known is not None and known.checksum() != row[1]:
                    raise SchemaVersionError(f"迁移版本 {row[0]} 校验和不匹配，拒绝继续迁移")
            pending = [item for item in migrations if item.version > current]
            if not pending:
                con.commit()
                return {
                    "db": str(path),
                    "version": current,
                    "applied": [],
                    "backup": str(backup_path) if backup_path else None,
                }
            if not applied_versions and user_version == 0:
                # New database: create schema_migrations implicit from the first migration.
                pass
            applied = []
            for migration in pending:
                for statement in migration.statements:
                    con.execute(statement)
                con.execute(
                    "INSERT INTO schema_migrations(version, description, applied_at, checksum) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        migration.version,
                        migration.description,
                        now_iso(),
                        migration.checksum(),
                    ),
                )
                applied.append(migration.version)
            con.execute(f"PRAGMA user_version={latest}")
            con.commit()
            return {
                "db": str(path),
                "version": latest,
                "applied": applied,
                "backup": str(backup_path) if backup_path else None,
            }
        except sqlite3.OperationalError as exc:
            last_error = exc
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
                con.close()
                con = None
            if not _is_busy(exc) or attempt >= len(RETRY_DELAYS):
                info = classify_database_error(exc)
                raise DataLayerError(f"数据库迁移失败（{info['label']}）: {exc}") from exc
            time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        except sqlite3.DatabaseError as exc:
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            info = classify_database_error(exc)
            raise DataLayerError(f"数据库迁移失败（{info['label']}）: {exc}") from exc
        except Exception:
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            if con is not None:
                con.close()
    raise DataLayerError(f"数据库迁移失败: {last_error}")


def ensure_schema(db_path: Path) -> dict:
    """Create or migrate the database to the current schema version."""
    path = Path(db_path)
    applied = apply_migrations(path, MIGRATIONS, backup=True)
    if not path.exists():
        raise DataLayerError("数据库初始化失败")
    if applied.get("applied"):
        # Make sure the default capture settings row exists after initialization.
        def _init_settings(con):
            con.execute(
                "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                ("capture", json.dumps(DEFAULT_CAPTURE_SETTINGS, ensure_ascii=False), now_iso()),
            )
        run_write(path, _init_settings, ensure=False)
    return applied


def run_write(db_path: Path, fn, *, ensure: bool = True):
    """Run ``fn(con)`` in one BEGIN IMMEDIATE transaction with lock retries."""
    path = Path(db_path)
    if ensure:
        ensure_schema(path)
    last_error = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        con = None
        try:
            con = _connect_writable(path)
            con.execute("BEGIN IMMEDIATE")
            result = fn(con)
            con.commit()
            return result
        except sqlite3.OperationalError as exc:
            last_error = exc
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            if not _is_busy(exc) or attempt >= len(RETRY_DELAYS):
                info = classify_database_error(exc)
                raise DataLayerError(f"数据库写入失败（{info['label']}）: {exc}") from exc
            time.sleep(RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)])
        except sqlite3.DatabaseError as exc:
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            info = classify_database_error(exc)
            raise DataLayerError(f"数据库写入失败（{info['label']}）: {exc}") from exc
        except Exception:
            if con is not None:
                try:
                    con.rollback()
                except sqlite3.Error:
                    pass
            raise
        finally:
            if con is not None:
                con.close()
    raise DataLayerError(f"数据库写入失败: {last_error}")


# ---------------------------------------------------------------------------
# Capture settings, pause/resume and TRAE collector policy sidecar
# ---------------------------------------------------------------------------


def get_capture_settings(db_path: Path) -> dict:
    settings = dict(DEFAULT_CAPTURE_SETTINGS)
    settings["excluded_projects"] = []
    settings["authorized_projects"] = []
    path = Path(db_path)
    if not path.is_file():
        return settings
    con = None
    try:
        con = connect_readonly(path)
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "settings" not in tables:
            return settings
        row = con.execute("SELECT value_json FROM settings WHERE key='capture'").fetchone()
        if row:
            stored = json.loads(row[0])
            if isinstance(stored, dict):
                for key, value in stored.items():
                    if key in DEFAULT_CAPTURE_SETTINGS:
                        settings[key] = value
    except (sqlite3.Error, ValueError, DataLayerError):
        return settings
    finally:
        if con is not None:
            con.close()
    return settings


def validate_settings_patch(patch: dict, current: dict | None = None) -> dict:
    if not isinstance(patch, dict):
        raise ValueError("设置更新必须是 JSON 对象")
    unknown = [key for key in patch if key not in DEFAULT_CAPTURE_SETTINGS]
    if unknown:
        raise ValueError("未知捕获设置项: " + ", ".join(sorted(unknown)))
    merged = dict(DEFAULT_CAPTURE_SETTINGS if current is None else current)
    merged["excluded_projects"] = list(merged.get("excluded_projects") or [])
    merged["authorized_projects"] = list(merged.get("authorized_projects") or [])
    merged.update(patch)
    validate_settings(merged)
    return merged


def write_collector_policy(
    hook_db_path: Path,
    settings: dict,
    *,
    source_paused: bool = False,
) -> Path:
    """Write the stdlib-only policy sidecar consumed by `trae_hooks.py`."""
    import trae_hooks as th

    path = th.policy_path(Path(hook_db_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "paused": bool(settings.get("paused") is True or source_paused),
        "save_user_prompt": bool(settings.get("save_user_prompt", True)),
        "save_assistant_reply": bool(settings.get("save_assistant_reply", True)),
        "save_tool_arguments": bool(settings.get("save_tool_arguments", False)),
        "save_tool_results": bool(settings.get("save_tool_results", False)),
        "save_attachments": bool(settings.get("save_attachments", False)),
        "updated_at": now_iso(),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return path


def sync_trae_policy(db_path: Path, hook_db: str | Path | None = None) -> dict:
    """Write the sidecar policy if a TRAE hook DB has been configured."""
    target = hook_db
    source_row = get_source(db_path, "trae")
    if target is None and source_row:
        config = source_row.get("config") or {}
        target = config.get("hook_db")
    if not target:
        return {"written": False, "path": None, "reason": "trae_hook_db_unknown"}
    settings = get_capture_settings(db_path)
    paused = bool(source_row and source_row.get("capture_paused"))
    path = write_collector_policy(Path(target), settings, source_paused=paused)
    return {"written": True, "path": str(path), "paused": settings.get("paused") or paused}


def update_capture_settings(db_path: Path, patch: dict) -> dict:
    path = Path(db_path)
    ensure_schema(path)
    current = get_capture_settings(path)
    merged = validate_settings_patch(patch, current)

    def _write(con):
        con.execute(
            "INSERT INTO settings(key, value_json, updated_at) VALUES ('capture', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
            (json.dumps(merged, ensure_ascii=False), now_iso()),
        )
        return merged

    saved = run_write(path, _write, ensure=False)
    sync = sync_trae_policy(path)
    result = dict(saved)
    result["_policy_sync"] = sync
    return result


def _ensure_source_row(con, source: str, now: str) -> None:
    con.execute(
        "INSERT OR IGNORE INTO sources(id, label, kind, updated_at) VALUES (?, ?, ?, ?)",
        (source, SOURCE_LABELS.get(source, source), source, now),
    )


def pause_capture(db_path: Path, source: str | None = None) -> dict:
    path = Path(db_path)
    ensure_schema(path)
    settings = get_capture_settings(path) if source is None else None

    def _pause(con):
        now = now_iso()
        if source is None:
            settings["paused"] = True
            con.execute(
                "INSERT INTO settings(key, value_json, updated_at) VALUES ('capture', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (json.dumps(settings, ensure_ascii=False), now),
            )
        else:
            _ensure_source_row(con, source, now)
            con.execute(
                "UPDATE sources SET capture_paused=1, updated_at=? WHERE id=?",
                (now, source),
            )
        return now

    paused_at = run_write(path, _pause, ensure=False)
    sync = sync_trae_policy(path)
    return {"paused": True, "source": source, "paused_at": paused_at, "policy_sync": sync}


def resume_capture(db_path: Path, source: str | None = None) -> dict:
    path = Path(db_path)
    ensure_schema(path)
    settings = get_capture_settings(path) if source is None else None

    def _resume(con):
        now = now_iso()
        if source is None:
            settings["paused"] = False
            con.execute(
                "INSERT INTO settings(key, value_json, updated_at) VALUES ('capture', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (json.dumps(settings, ensure_ascii=False), now),
            )
        else:
            _ensure_source_row(con, source, now)
            con.execute(
                "UPDATE sources SET capture_paused=0, updated_at=? WHERE id=?",
                (now, source),
            )
        return now

    resumed_at = run_write(path, _resume, ensure=False)
    sync = sync_trae_policy(path)
    return {"paused": False, "source": source, "resumed_at": resumed_at, "policy_sync": sync}


def get_source(db_path: Path, source: str) -> dict | None:
    path = Path(db_path)
    if not path.is_file():
        return None
    con = None
    try:
        con = connect_readonly(path)
        row = con.execute("SELECT * FROM sources WHERE id=?", (source,)).fetchone()
    except (sqlite3.Error, DataLayerError):
        return None
    finally:
        if con is not None:
            con.close()
    if row is None:
        return None
    item = dict(row)
    for key_src, key_dst, default in (
        ("capabilities_json", "capabilities", {}),
        ("limitations_json", "limitations", []),
        ("config_json", "config", {}),
    ):
        try:
            item[key_dst] = json.loads(item.get(key_src) or ("{}" if isinstance(default, dict) else "[]"))
        except ValueError:
            item[key_dst] = default
    item["enabled"] = bool(item.get("enabled"))
    item["capture_paused"] = bool(item.get("capture_paused"))
    item["detected"] = bool(item.get("detected"))
    return item


def record_source_detection(db_path: Path, info: dict, *, hook_db: str | None = None) -> dict:
    path = Path(db_path)
    ensure_schema(path)
    source = info["source"]

    def _upsert(con):
        now = now_iso()
        _ensure_source_row(con, source, now)
        existing = con.execute("SELECT config_json FROM sources WHERE id=?", (source,)).fetchone()
        config = {}
        try:
            config = json.loads((existing[0] if existing else "{}") or "{}")
        except ValueError:
            config = {}
        if not isinstance(config, dict):
            config = {}
        if hook_db:
            config["hook_db"] = str(hook_db)
        if info.get("project_roots"):
            config["project_roots"] = info["project_roots"]
        con.execute(
            """
            UPDATE sources SET
                label=?, kind=?, detected=?, data_path=?, status=?,
                capabilities_json=?, limitations_json=?, config_json=?,
                detected_at=?, updated_at=?
            WHERE id=?
            """,
            (
                info.get("label") or SOURCE_LABELS.get(source, source),
                source,
                1 if info.get("found") else 0,
                info.get("data_path"),
                info.get("status") or "unknown",
                json.dumps(info.get("capabilities") or {}, ensure_ascii=False),
                json.dumps(info.get("limitations") or [], ensure_ascii=False),
                json.dumps(config, ensure_ascii=False),
                now,
                now,
                source,
            ),
        )
        return True

    run_write(path, _upsert, ensure=False)
    return get_source(path, source) or {}


def set_source_enabled(db_path: Path, source: str, enabled: bool) -> dict:
    path = Path(db_path)
    ensure_schema(path)

    def _set(con):
        now = now_iso()
        _ensure_source_row(con, source, now)
        con.execute(
            "UPDATE sources SET enabled=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, now, source),
        )

    run_write(path, _set, ensure=False)
    return get_source(path, source) or {}


# ---------------------------------------------------------------------------
# Project identity persistence
# ---------------------------------------------------------------------------


def find_or_create_project(con, identity: dict, now: str | None = None) -> tuple[dict, bool]:
    """Resolve an identity to one project row inside an open transaction."""
    now = now or now_iso()
    keys = clean_unique(
        [identity.get("root_key"), identity.get("observed_key")]
        + list(identity.get("candidate_keys") or [])
    )
    row = con.execute(
        "SELECT * FROM projects WHERE root_key=?", (identity["root_key"],)
    ).fetchone()
    if row is not None:
        project = dict(row)
        _upsert_project_roots(con, project, identity, now)
        _touch_project(con, project["id"], identity, now)
        return _reload_project(con, project["id"]), False

    for key in keys:
        row = con.execute(
            "SELECT p.* FROM project_roots r JOIN projects p ON p.id=r.project_id "
            "WHERE r.root_key=?",
            (key,),
        ).fetchone()
        if row is not None:
            project = dict(row)
            _upsert_project_roots(con, project, identity, now)
            _touch_project(con, project["id"], identity, now)
            return _reload_project(con, project["id"]), False

    # Longest prefix match among known roots (e.g. nested directory of a known repo).
    best_id = None
    best_len = -1
    for root_row in con.execute("SELECT project_id, root_key FROM project_roots").fetchall():
        known_key = root_row["root_key"]
        prefix = known_key.rstrip("\\/")
        for key in keys:
            if key == known_key or key.startswith(prefix + os.sep):
                if len(known_key) > best_len:
                    best_id = root_row["project_id"]
                    best_len = len(known_key)
    if best_id:
        row = con.execute("SELECT * FROM projects WHERE id=?", (best_id,)).fetchone()
        if row is not None:
            project = dict(row)
            _upsert_project_roots(con, project, identity, now)
            _touch_project(con, project["id"], identity, now)
            return _reload_project(con, project["id"]), False

    project_id = project_id_for(identity["root_key"])
    con.execute(
        """
        INSERT INTO projects(
            id, name, root_path, root_key, identity_kind, git_root,
            git_origin_url, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(root_key) DO NOTHING
        """,
        (
            project_id,
            identity["name"],
            identity["root_path"],
            identity["root_key"],
            identity["identity_kind"],
            identity.get("git_root"),
            identity.get("git_origin_url"),
            now,
            now,
        ),
    )
    project = dict(
        con.execute("SELECT * FROM projects WHERE root_key=?", (identity["root_key"],)).fetchone()
    )
    _upsert_project_roots(con, project, identity, now)
    _touch_project(con, project["id"], identity, now)
    return _reload_project(con, project["id"]), True


def _reload_project(con, project_id: str) -> dict:
    return dict(con.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())


def _touch_project(con, project_id: str, identity: dict, now: str) -> None:
    con.execute(
        """
        UPDATE projects SET
            updated_at=?,
            git_root=COALESCE(git_root, ?),
            git_origin_url=COALESCE(git_origin_url, ?)
        WHERE id=?
        """,
        (now, identity.get("git_root"), identity.get("git_origin_url"), project_id),
    )


def _upsert_project_roots(con, project: dict, identity: dict, now: str) -> None:
    rows = []
    root_key = identity["root_key"]
    rows.append(
        (
            project["id"],
            identity["root_path"],
            root_key,
            1 if identity.get("git_root") else 0,
            1 if identity.get("observed_key") == root_key else 0,
            identity.get("git_origin_url"),
            now,
            now,
        )
    )
    if identity.get("observed_key") and identity["observed_key"] != root_key:
        rows.append(
            (
                project["id"],
                identity["observed_path"],
                identity["observed_key"],
                0,
                1,
                identity.get("git_origin_url"),
                now,
                now,
            )
        )
    for text in identity.get("candidate_paths") or []:
        key = path_key(text)
        rows.append(
            (
                project["id"],
                text,
                key,
                1 if key == root_key and identity.get("git_root") else 0,
                1,
                identity.get("git_origin_url"),
                now,
                now,
            )
        )
    seen = set()
    for row in rows:
        key = row[2]
        if not key or key in seen:
            continue
        seen.add(key)
        con.execute(
            """
            INSERT INTO project_roots(
                project_id, root_path, root_key, is_git_root, is_observed,
                git_origin_url, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(root_key) DO UPDATE SET
                root_path=excluded.root_path,
                is_observed=MAX(project_roots.is_observed, excluded.is_observed),
                last_seen_at=excluded.last_seen_at
            """,
            row,
        )


def remove_database_files(db_path: Path) -> list[str]:
    """Delete a verification database and its SQLite sidecar files."""
    path = Path(db_path)
    removed = []
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if candidate.exists():
            candidate.unlink()
            removed.append(str(candidate))
    return removed


# ---------------------------------------------------------------------------
# Phase 26: database health, classified errors, backup & recovery
# ---------------------------------------------------------------------------


def _backup_roots(db_path: Path, runtime=None) -> list[Path]:
    roots = []
    if runtime:
        roots.append(Path(runtime).expanduser() / "backups")
    roots.append(Path(db_path).parent / "backups")
    return roots


def list_database_backups(db_path: Path, *, runtime=None, limit: int = 20) -> list[dict]:
    items = []
    seen = set()
    for root in _backup_roots(Path(db_path), runtime):
        if not root.is_dir():
            continue
        for path in root.glob("*.db"):
            key = str(path.resolve()).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                stat = path.stat()
            except OSError:
                continue
            items.append(
                {
                    "path": str(path.resolve()),
                    "name": path.name,
                    "size_bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
                    "mtime": stat.st_mtime,
                }
            )
    items.sort(key=lambda item: item["mtime"], reverse=True)
    for item in items:
        item.pop("mtime", None)
    return items[: max(1, int(limit))]


def database_health(db_path: Path, *, runtime=None) -> dict:
    """Inspect a database without ever raising for corrupt / missing files."""
    path = Path(db_path)
    info = {
        "ok": False,
        "status": "missing",
        "db": str(path),
        "exists": path.is_file(),
        "size_bytes": 0,
        "schema_version": None,
        "user_version": None,
        "integrity": None,
        "journal_mode": None,
        "tables": {},
        "foreign_key_errors": 0,
        "error": None,
        "error_kind": None,
        "recovery": {
            "suggestion": "数据库尚未创建；首次执行扫描、设置或导入时会自动初始化。",
            "auto_backup_before_migration": True,
        },
        "backups": list_database_backups(path, runtime=runtime, limit=10),
        "backup_count": 0,
        "last_backup": None,
        "wal_bytes": 0,
    }
    if not path.is_file():
        info["backup_count"] = len(info["backups"])
        info["last_backup"] = info["backups"][0] if info["backups"] else None
        return info
    try:
        info["size_bytes"] = path.stat().st_size
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_file() and suffix == "-wal":
                info["wal_bytes"] = sidecar.stat().st_size
    except OSError:
        pass
    if info["size_bytes"] == 0:
        info.update(
            {
                "status": "empty",
                "integrity": "empty",
                "error": {"kind": "empty", "message": "数据库文件为空。"},
                "error_kind": "empty",
                "recovery": {
                    "suggestion": "空文件将在首次初始化时建立 schema；若期望已有数据，请从 backups 目录恢复有效备份。",
                    "auto_backup_before_migration": True,
                },
                "backup_count": len(info["backups"]),
                "last_backup": info["backups"][0] if info["backups"] else None,
            }
        )
        return info
    con = None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=2000")
        integrity_rows = [str(row[0]) for row in con.execute("PRAGMA integrity_check").fetchall()]
        info["integrity"] = "ok" if integrity_rows == ["ok"] else "; ".join(integrity_rows[:10])
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        info["user_version"] = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        if "schema_migrations" in tables:
            row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            info["schema_version"] = int(row[0] or 0) if row else info["user_version"]
        else:
            info["schema_version"] = info["user_version"]
        try:
            row = con.execute("PRAGMA journal_mode").fetchone()
            info["journal_mode"] = row[0] if row else None
        except sqlite3.Error:
            pass
        for table in (
            "projects",
            "sessions",
            "messages",
            "tool_calls",
            "events",
            "transfers",
            "requirements",
            "decisions",
            "tasks",
            "evidence",
        ):
            if table in tables:
                try:
                    info["tables"][table] = int(
                        con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0
                    )
                except sqlite3.Error:
                    info["tables"][table] = None
        try:
            fk_rows = con.execute("PRAGMA foreign_key_check").fetchall()
            info["foreign_key_errors"] = len(fk_rows)
        except sqlite3.Error:
            info["foreign_key_errors"] = 0
        if info["integrity"] == "ok":
            info["ok"] = True
            info["status"] = "ok"
            if info["schema_version"] is not None and info["schema_version"] > SCHEMA_VERSION:
                info.update(
                    {
                        "ok": False,
                        "status": "schema_too_new",
                        "error": {
                            "kind": "schema_too_new",
                            "message": f"数据库 schema v{info['schema_version']} 高于当前程序支持的 v{SCHEMA_VERSION}，拒绝降级打开。",
                        },
                        "error_kind": "schema_too_new",
                        "recovery": {
                            "suggestion": "保留当前数据库并使用更高版本程序，或从同版本备份恢复；不要手工降低 user_version。",
                        },
                    }
                )
            else:
                info["recovery"] = {
                    "suggestion": "数据库完整；可在修改配置前创建备份，配置变更会自动保留回滚点。",
                }
        else:
            info.update(
                {
                    "ok": False,
                    "status": "corrupt",
                    "error": {"kind": "corrupt", "message": f"完整性检查失败: {info['integrity']}"},
                    "error_kind": "corrupt",
                    "recovery": {
                        "suggestion": "不要覆盖损坏文件；从 backups 选择有效备份恢复，必要时先复制保存损坏文件。",
                    },
                }
            )
    except sqlite3.Error as exc:
        classified = classify_database_error(exc)
        info.update(
            {
                "ok": False,
                "status": "corrupt" if classified["kind"] == "corrupt" else "unavailable",
                "integrity": info.get("integrity") or "error",
                "error": {"kind": classified["kind"], "message": classified["message"], "raw": str(exc)},
                "error_kind": classified["kind"],
                "recovery": {"suggestion": classified["suggestion"]},
            }
        )
    except OSError as exc:
        info.update(
            {
                "ok": False,
                "status": "unavailable",
                "error": {"kind": "io_error", "message": str(exc)},
                "error_kind": "io_error",
                "recovery": {"suggestion": "检查磁盘与文件权限后重试。"},
            }
        )
    finally:
        if con is not None:
            con.close()
    info["backup_count"] = len(info["backups"])
    info["last_backup"] = info["backups"][0] if info["backups"] else None
    return info


def backup_database(db_path: Path, *, out_path=None, runtime=None) -> dict:
    """Create a consistent SQLite backup using the online backup API."""
    path = Path(db_path)
    if not path.is_file() or path.stat().st_size == 0:
        raise DataLayerError("数据库尚未初始化或为空，无法创建备份。")
    health = database_health(path, runtime=runtime)
    if not health.get("ok"):
        raise DataLayerError(
            f"数据库健康检查未通过（{health.get('status')}），拒绝备份损坏/不可用数据库。"
        )
    if out_path:
        target = Path(str(out_path)).expanduser()
        if target.exists() and target.is_dir():
            target = target / f"{path.stem}-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
        if target.suffix.lower() != ".db":
            target = target.with_suffix(".db")
    else:
        backup_dir = (Path(runtime).expanduser() / "backups") if runtime else (path.parent / "backups")
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"{path.stem}-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{time.time_ns()}")
    source = None
    dest = None
    try:
        source = sqlite3.connect(str(path))
        dest = sqlite3.connect(str(tmp))
        source.backup(dest)
        dest.commit()
        dest.close()
        dest = None
        source.close()
        source = None
        check = sqlite3.connect(str(tmp))
        try:
            row = check.execute("PRAGMA quick_check").fetchone()
            if not row or str(row[0]).lower() != "ok":
                raise DataLayerError("数据库备份完整性校验失败。")
        finally:
            check.close()
        os.replace(tmp, target)
    except Exception:
        if dest is not None:
            try:
                dest.close()
            except sqlite3.Error:
                pass
        if source is not None:
            try:
                source.close()
            except sqlite3.Error:
                pass
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return {
        "ok": True,
        "source_db": str(path.resolve()),
        "path": str(target.resolve()),
        "name": target.name,
        "size_bytes": target.stat().st_size,
        "sha256": digest,
        "created_at": now_iso(),
        "integrity": "ok",
    }


def restore_database(backup_path: Path, db_path: Path, *, runtime=None) -> dict:
    """Restore a verified SQLite backup with an automatic pre-restore backup."""
    backup = Path(backup_path)
    target = Path(db_path)
    if not backup.is_file():
        raise DataLayerError(f"备份文件不存在: {backup}")
    backup_health = database_health(backup)
    if not backup_health.get("ok"):
        raise DataLayerError(
            f"备份数据库校验失败（{backup_health.get('status')}），拒绝恢复。"
        )
    # Preserve the backup bytes before creating a pre-restore backup in case the
    # backup file happens to live in the same backup directory.
    backup_snapshot = tmp_snapshot = target.with_name(f".{target.name}.restore-{os.getpid()}-{time.time_ns()}")
    shutil.copy2(backup, tmp_snapshot)
    pre_backup = None
    if target.is_file() and target.stat().st_size > 0:
        try:
            pre_backup = backup_database(target, runtime=runtime)
        except DataLayerError:
            # The current database may be corrupt; preserve its raw bytes instead
            # of blocking recovery from a valid backup.
            preserve_dir = (
                (Path(runtime).expanduser() / "backups") if runtime else (target.parent / "backups")
            )
            preserve_dir.mkdir(parents=True, exist_ok=True)
            preserved = preserve_dir / f"{target.stem}-corrupt-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.db"
            shutil.copy2(target, preserved)
            pre_backup = {
                "ok": False,
                "preserved_corrupt_path": str(preserved.resolve()),
                "reason": "current_db_not_backupable",
            }
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = backup_snapshot
    # Remove stale sidecars so SQLite does not replay a WAL from the old DB.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(target) + suffix)
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                pass
    os.replace(tmp, target)
    health = database_health(target, runtime=runtime)
    if not health.get("ok"):
        raise DataLayerError(f"恢复后数据库校验失败（{health.get('status')}）。")
    return {
        "ok": True,
        "restored": True,
        "backup_path": str(backup.resolve()),
        "db_path": str(target.resolve()),
        "pre_backup": pre_backup,
        "health": health,
        "restored_at": now_iso(),
    }
