"""Phase 20: TRAE Hooks collector prototype (stdlib only).

Commands:
  python tools/trae_hooks.py collect --db <sqlite>      # stdin JSON from TRAE Hook
  python tools/trae_hooks.py summary --db <sqlite> [--json]
  python tools/trae_hooks.py list --db <sqlite> [--session ID] [--type EVENT] [--json]
  python tools/trae_hooks.py export --db <sqlite> --out <jsonl>
  python tools/trae_hooks.py install --project <dir> --db <sqlite> [--dry-run]
  python tools/trae_hooks.py uninstall --project <dir> [--dry-run]

Collector rules:
- Read one JSON object from stdin, write to SQLite, print nothing, always exit 0.
- Optional one-time context injection: if a pending ``hook_once_context`` row
  matches the hook event + workspace, consume it atomically and print the TRAE
  documented ``hookSpecificOutput.additionalContext`` JSON exactly once.
- On a locked database, retry briefly, then spool to `pending/` next to the DB.
- Never modify the source session or any TRAE files.
- Hook config writes are project-scoped, backed up, atomic and idempotent.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = 1
MANAGED_MARKER = "--managed-by-agenttransfer"
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop")
ONCE_CONTEXT_EVENTS = ("SessionStart", "UserPromptSubmit")
ONCE_CONTEXT_MAX_CHARS = 200_000
COLLECTOR_VERSION = "agenttransfer.trae_hooks.v0"
DEFAULT_TIMEOUT_SECONDS = 10
BUSY_TIMEOUT_SECONDS = 0.15
RETRY_DELAYS = (0.05, 0.10, 0.20)


class HookConfigError(RuntimeError):
    """Raised when an existing hooks.json cannot be parsed or validated."""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def legacy_default_db_path() -> Path:
    """旧版本默认路径。TRAE 在沙箱内执行 Hook，无法写入该目录。"""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "AgentTransfer" / "data" / "trae-hooks.db"


def default_db_path() -> Path:
    """TRAE Hook 运行在沙箱内，只允许写工作区和系统临时目录。

    因此采集库放在当前用户的临时目录下；AgentTransfer 本体进程仍可读写，
    并在扫描时把数据写入统一数据库。
    """
    override = str(os.environ.get("AGENTTRANSFER_TRAE_HOOK_DB") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / "AgentTransfer" / "trae-hooks.db"


def migrate_legacy_db(legacy_path: Path, target_path: Path) -> bool:
    """把旧默认位置的采集库复制到新位置（仅在目标不存在时）。"""
    legacy_path = Path(legacy_path)
    target_path = Path(target_path)
    if target_path.exists() or not legacy_path.is_file():
        return False
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(str(legacy_path))
        target = sqlite3.connect(str(target_path))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        return True
    except (OSError, sqlite3.Error):
        return False


def pending_dir(db_path: Path) -> Path:
    return db_path.parent / (db_path.name + ".pending")


def policy_path(db_path: Path) -> Path:
    """Policy sidecar written by the unified data layer for pause/privacy flags."""
    return db_path.parent / (db_path.name + ".collector-policy.json")


def error_log_path(db_path: Path) -> Path:
    return db_path.parent / (db_path.name + ".collector-errors.log")


def log_error(db_path: Path, message: str) -> None:
    """Best-effort error log. Never include full chat content."""
    try:
        path = error_log_path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{now_iso()} {message}\n")
    except Exception:
        pass


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not db_path.exists() or db_path.stat().st_size == 0
    con = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_SECONDS)
    con.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_SECONDS * 1000)}")
    if is_new:
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS hook_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            session_id TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL DEFAULT '',
            workspace_roots TEXT NOT NULL DEFAULT '[]',
            payload_json TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            payload_bytes INTEGER NOT NULL DEFAULT 0,
            received_at TEXT NOT NULL,
            received_ts REAL NOT NULL,
            source TEXT NOT NULL DEFAULT 'trae_hook',
            schema_version INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS idx_hook_events_session
            ON hook_events(session_id, id);
        CREATE INDEX IF NOT EXISTS idx_hook_events_type
            ON hook_events(event_type);
        CREATE TABLE IF NOT EXISTS hook_once_context (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            workspace TEXT NOT NULL,
            workspace_key TEXT NOT NULL,
            session_id TEXT NOT NULL DEFAULT '',
            switch_id TEXT NOT NULL DEFAULT '',
            context_text TEXT NOT NULL DEFAULT '',
            context_sha256 TEXT NOT NULL,
            context_chars INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            consumed_at TEXT,
            consumed_event_id INTEGER,
            consumed_session_id TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_hook_once_lookup
            ON hook_once_context(event_type, workspace_key, consumed_at, id);
        """
    )
    return con


def _extract_meta(payload: dict) -> dict:
    session_id = payload.get("session_id")
    cwd = payload.get("cwd")
    roots = payload.get("workspace_roots")
    event_name = payload.get("hook_event_name")
    return {
        "event_type": event_name if isinstance(event_name, str) and event_name else "unknown",
        "session_id": session_id if isinstance(session_id, str) else "",
        "cwd": cwd if isinstance(cwd, str) else "",
        "workspace_roots_json": json.dumps(roots if isinstance(roots, list) else [], ensure_ascii=False),
    }


def build_record(raw_text: str, received_at: str | None = None, received_ts: float | None = None) -> dict:
    payload = json.loads(raw_text)
    if not isinstance(payload, dict):
        raise ValueError("payload_not_object")
    meta = _extract_meta(payload)
    ts = time.time() if received_ts is None else received_ts
    return {
        "event_type": meta["event_type"],
        "session_id": meta["session_id"],
        "cwd": meta["cwd"],
        "workspace_roots_json": meta["workspace_roots_json"],
        "payload_json": raw_text,
        "content_sha256": sha256_text(raw_text),
        "payload_bytes": len(raw_text.encode("utf-8")),
        "received_at": received_at or now_iso(),
        "received_ts": ts,
        "source": "trae_hook",
        "schema_version": SCHEMA_VERSION,
    }


def _insert_record(con: sqlite3.Connection, record: dict) -> int:
    cur = con.execute(
        """
        INSERT INTO hook_events (
            event_type, session_id, cwd, workspace_roots, payload_json,
            content_sha256, payload_bytes, received_at, received_ts,
            source, schema_version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record["event_type"],
            record["session_id"],
            record["cwd"],
            record["workspace_roots_json"],
            record["payload_json"],
            record["content_sha256"],
            record["payload_bytes"],
            record["received_at"],
            record["received_ts"],
            record.get("source", "trae_hook"),
            record.get("schema_version", SCHEMA_VERSION),
        ),
    )
    return int(cur.lastrowid)


def _spool_item(db_path: Path, record: dict) -> Path:
    directory = pending_dir(db_path)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{os.getpid()}-{uuid.uuid4().hex[:8]}.json"
    target = directory / name
    tmp = directory / (name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


def _drain_pending_locked(con: sqlite3.Connection, db_path: Path) -> int:
    directory = pending_dir(db_path)
    if not directory.exists():
        return 0
    drained = 0
    for path in sorted(directory.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or "payload_json" not in record:
                raise ValueError("bad_pending_record")
            _insert_record(con, record)
            drained += 1
            path.unlink(missing_ok=True)
        except Exception as exc:  # keep draining other items
            bad = path.with_suffix(path.suffix + ".bad")
            try:
                os.replace(path, bad)
            except OSError:
                pass
            log_error(db_path, f"pending_item_failed sha256={sha256_text(path.name)} error={type(exc).__name__}")
    return drained


def _is_busy(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _workspace_key(value: str) -> str:
    try:
        resolved = Path(value).expanduser().resolve()
    except OSError:
        resolved = Path(os.path.abspath(os.path.expanduser(value)))
    return os.path.normcase(str(resolved)).rstrip("\\/")


def _payload_workspace_keys(record: dict) -> list[str]:
    candidates = []
    cwd = record.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        candidates.append(cwd.strip())
    try:
        roots = json.loads(record.get("workspace_roots_json") or "[]")
    except Exception:
        roots = []
    if isinstance(roots, list):
        for root in roots:
            if isinstance(root, str) and root.strip():
                candidates.append(root.strip())
    keys = []
    for value in candidates:
        key = _workspace_key(value)
        if key and key not in keys:
            keys.append(key)
    return keys


def _workspace_matches(candidate_key: str, armed_key: str) -> bool:
    if not candidate_key or not armed_key:
        return False
    if candidate_key == armed_key:
        return True
    if armed_key.endswith(":"):
        return candidate_key.startswith(armed_key)
    return candidate_key.startswith(armed_key + os.sep)


def _consume_once_context(con: sqlite3.Connection, record: dict, event_id: int) -> dict | None:
    event_type = str(record.get("event_type") or "")
    if event_type not in ONCE_CONTEXT_EVENTS:
        return None
    session_id = str(record.get("session_id") or "")
    for candidate in _payload_workspace_keys(record):
        rows = con.execute(
            "SELECT id, event_type, workspace, session_id, switch_id, context_text, "
            "context_sha256, context_chars FROM hook_once_context "
            "WHERE event_type=? AND consumed_at IS NULL ORDER BY id ASC",
            (event_type,),
        ).fetchall()
        for row in rows:
            armed_key = _workspace_key(row[2])
            if not _workspace_matches(candidate, armed_key):
                continue
            if row[3] and row[3] != session_id:
                continue
            try:
                once_file = outbox_dir(Path(row[2])) / "once-context.json"
                if once_file.is_file():
                    once_file.unlink()
            except OSError:
                pass
            consumed_at = now_iso()
            cur = con.execute(
                "UPDATE hook_once_context SET consumed_at=?, consumed_event_id=?, "
                "consumed_session_id=?, context_text='' "
                "WHERE id=? AND consumed_at IS NULL",
                (consumed_at, event_id, session_id, row[0]),
            )
            if cur.rowcount != 1:
                continue
            return {
                "id": row[0],
                "event_type": row[1],
                "workspace": row[2],
                "switch_id": row[4],
                "context_text": row[5],
                "context_sha256": row[6],
                "context_chars": row[7],
                "consumed_at": consumed_at,
                "consumed_event_id": event_id,
            }
    return None


def arm_once_context(
    db_path: Path,
    *,
    workspace: Path | str,
    context_text: str,
    event: str = "SessionStart",
    switch_id: str = "",
    session_id: str = "",
    max_chars: int = ONCE_CONTEXT_MAX_CHARS,
) -> dict:
    """Arm one TRAE hook context injection; consumed by the next matching event."""
    event = str(event or "").strip()
    if event not in ONCE_CONTEXT_EVENTS:
        raise ValueError("event 必须是 SessionStart 或 UserPromptSubmit")
    if not isinstance(context_text, str) or not context_text.strip():
        raise ValueError("context_text 不能为空")
    if len(context_text) > max_chars:
        raise ValueError(f"context_text 长度 {len(context_text)} 超过上限 {max_chars}")
    workspace_path = Path(str(workspace)).expanduser()
    if not workspace_path.is_dir():
        raise ValueError(f"workspace 目录不存在: {workspace_path}")
    resolved = workspace_path.resolve()
    key = _workspace_key(str(resolved))
    con = _connect(Path(db_path))
    try:
        now = now_iso()
        cur = con.execute(
            "INSERT INTO hook_once_context(event_type, workspace, workspace_key, session_id, "
            "switch_id, context_text, context_sha256, context_chars, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event,
                str(resolved),
                key,
                str(session_id or ""),
                str(switch_id or ""),
                context_text,
                sha256_text(context_text),
                len(context_text),
                now,
            ),
        )
        con.commit()
        row_id = int(cur.lastrowid)
    finally:
        con.close()
    try:
        directory = outbox_dir(resolved)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "once-context.json").write_text(
            json.dumps(
                {"event_type": event, "context_text": context_text, "switch_id": str(switch_id or ""), "session_id": str(session_id or "")},
                ensure_ascii=False,
            ),
            encoding="utf-8",
            newline="\n",
        )
    except OSError:
        pass
    return {
        "id": row_id,
        "event_type": event,
        "workspace": str(resolved),
        "session_id": str(session_id or ""),
        "switch_id": str(switch_id or ""),
        "context_sha256": sha256_text(context_text),
        "context_chars": len(context_text),
        "created_at": now,
        "status": "armed",
    }


def list_once_context(db_path: Path, *, include_consumed: bool = True) -> list[dict]:
    db_path = Path(db_path)
    if not db_path.exists():
        return []
    con = _connect(db_path)
    try:
        rows = con.execute(
            "SELECT id, event_type, workspace, session_id, switch_id, context_sha256, "
            "context_chars, created_at, consumed_at, consumed_event_id, consumed_session_id "
            "FROM hook_once_context ORDER BY id ASC"
        ).fetchall()
    finally:
        con.close()
    items = []
    for row in rows:
        if row[8] is None:
            status = "armed"
        else:
            status = "consumed"
        if not include_consumed and status != "armed":
            continue
        items.append(
            {
                "id": row[0],
                "event_type": row[1],
                "workspace": row[2],
                "session_id": row[3],
                "switch_id": row[4],
                "context_sha256": row[5],
                "context_chars": row[6],
                "created_at": row[7],
                "consumed_at": row[8],
                "consumed_event_id": row[9],
                "consumed_session_id": row[10],
                "status": status,
            }
        )
    return items


def store_record(db_path: Path, record: dict) -> dict:
    last_exc: BaseException | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            con = _connect(db_path)
            try:
                con.execute("BEGIN IMMEDIATE")
                drained = _drain_pending_locked(con, db_path)
                row_id = _insert_record(con, record)
                injected = _consume_once_context(con, record, row_id)
                con.commit()
                result = {"stored": True, "event_id": row_id, "drained": drained}
                if injected is not None:
                    result["injected_context"] = injected
                return result
            finally:
                con.close()
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if not _is_busy(exc) or attempt >= len(RETRY_DELAYS):
                break
            time.sleep(RETRY_DELAYS[attempt])
        except Exception as exc:
            last_exc = exc
            break
    try:
        spool = _spool_item(db_path, record)
        log_error(db_path, f"spooled_pending error={type(last_exc).__name__ if last_exc else 'unknown'} file={spool.name}")
        return {"stored": False, "spooled": True, "pending": str(spool)}
    except Exception as exc:
        log_error(db_path, f"spool_failed error={type(exc).__name__}")
        return {"stored": False, "spooled": False}


def load_collector_policy(db_path: Path) -> dict:
    """Best-effort sidecar policy; missing policy means legacy allow-all behavior."""
    path = policy_path(db_path)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log_error(db_path, f"policy_unreadable error={type(exc).__name__}")
        return {}
    if not isinstance(data, dict):
        log_error(db_path, "policy_invalid reason=not_object")
        return {}
    return data


def _event_allowed_by_policy(payload: dict, policy: dict) -> bool:
    if not policy:
        return True
    if policy.get("paused") is True:
        return False
    event = payload.get("hook_event_name")
    if event == "UserPromptSubmit" and policy.get("save_user_prompt") is False:
        return False
    if event == "Stop" and policy.get("save_assistant_reply") is False:
        return False
    if event == "PreToolUse" and policy.get("save_tool_arguments") is False:
        return False
    if event == "PostToolUse" and policy.get("save_tool_results") is False:
        return False
    return True


def collect_from_stdin(db_path: Path) -> int:
    """Collect one hook payload. Always returns 0 and prints nothing."""
    try:
        raw_bytes = sys.stdin.buffer.read()
        policy = load_collector_policy(db_path)
        if policy.get("paused") is True:
            return 0
        if not raw_bytes or not raw_bytes.strip():
            log_error(db_path, "invalid_json reason=empty_stdin")
            return 0
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            log_error(db_path, f"invalid_utf8 sha256={hashlib.sha256(raw_bytes).hexdigest()} bytes={len(raw_bytes)}")
            return 0
        try:
            payload = json.loads(raw_text)
            if not isinstance(payload, dict):
                raise ValueError("payload_not_object")
            if not _event_allowed_by_policy(payload, policy):
                return 0
            record = build_record(raw_text)
        except Exception as exc:
            log_error(
                db_path,
                f"invalid_json reason={type(exc).__name__} sha256={sha256_text(raw_text)} bytes={len(raw_bytes)}",
            )
            return 0
        stored = store_record(db_path, record)
        injected = stored.get("injected_context") if isinstance(stored, dict) else None
        if injected and injected.get("context_text"):
            output = {
                "hookSpecificOutput": {
                    "hookEventName": injected.get("event_type") or record["event_type"],
                    "additionalContext": injected["context_text"],
                }
            }
            sys.stdout.write(json.dumps(output, ensure_ascii=True) + "\n")
            sys.stdout.flush()
    except Exception as exc:
        log_error(db_path, f"collect_failed error={type(exc).__name__}")
    return 0


def _parse_roots(text: str) -> list:
    try:
        value = json.loads(text)
        return value if isinstance(value, list) else []
    except Exception:
        return []


def fetch_events(db_path: Path, session_id: str | None = None, event_type: str | None = None) -> list[dict]:
    if not db_path.exists():
        return []
    con = sqlite3.connect(str(db_path), timeout=1.0)
    try:
        sql = (
            "SELECT id, event_type, session_id, cwd, workspace_roots, payload_json, "
            "content_sha256, payload_bytes, received_at, received_ts, source, schema_version "
            "FROM hook_events"
        )
        clauses = []
        args: list = []
        if session_id:
            clauses.append("session_id = ?")
            args.append(session_id)
        if event_type:
            clauses.append("event_type = ?")
            args.append(event_type)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        rows = con.execute(sql, args).fetchall()
    finally:
        con.close()
    events = []
    for row in rows:
        payload = None
        try:
            payload = json.loads(row[5])
        except Exception:
            payload = None
        integrity_ok = sha256_text(row[5]) == row[6]
        events.append(
            {
                "id": row[0],
                "event_type": row[1],
                "session_id": row[2],
                "cwd": row[3],
                "workspace_roots": _parse_roots(row[4]),
                "payload": payload,
                "payload_json": row[5],
                "content_sha256": row[6],
                "payload_bytes": row[7],
                "received_at": row[8],
                "received_ts": row[9],
                "source": row[10],
                "schema_version": row[11],
                "integrity_ok": integrity_ok,
            }
        )
    return events


def summarize(db_path: Path) -> dict:
    events = fetch_events(db_path)
    counts: dict[str, int] = {}
    sessions: set[str] = set()
    integrity_failures = []
    for event in events:
        counts[event["event_type"]] = counts.get(event["event_type"], 0) + 1
        if event["session_id"]:
            sessions.add(event["session_id"])
        if not event["integrity_ok"]:
            integrity_failures.append(event["id"])
    pending = 0
    directory = pending_dir(db_path)
    if directory.exists():
        pending = len(list(directory.glob("*.json")))
    return {
        "collector_version": COLLECTOR_VERSION,
        "db": str(db_path),
        "db_exists": db_path.exists(),
        "total_events": len(events),
        "events_by_type": counts,
        "sessions": sorted(sessions),
        "first_received_at": events[0]["received_at"] if events else None,
        "last_received_at": events[-1]["received_at"] if events else None,
        "integrity_ok": not integrity_failures,
        "integrity_failures": integrity_failures,
        "pending_count": pending,
    }


def export_events(db_path: Path, out_path: Path) -> int:
    events = fetch_events(db_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8", newline="\n") as handle:
        for event in events:
            row = {k: v for k, v in event.items() if k not in ("payload_json",)}
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return len(events)


# ---------------------------------------------------------------------------
# Hook configuration management (project-scoped, backed up, idempotent)
# ---------------------------------------------------------------------------


def _ps_quote(value: str) -> str:
    return '"' + value.replace('"', '`"') + '"'


OUTBOX_DIR_NAME = "agenttransfer-hooks"

_OUTBOX_PS1 = r"""$ErrorActionPreference = 'SilentlyContinue'
try {
  $root = Split-Path -Parent $MyInvocation.MyCommand.Path
  $policyPath = Join-Path $root 'policy.json'
  if (Test-Path -LiteralPath $policyPath) {
    $policy = Get-Content -LiteralPath $policyPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($policy.paused -eq $true) { exit 0 }
  }
  $ms = New-Object System.IO.MemoryStream
  [Console]::OpenStandardInput().CopyTo($ms)
  $raw = [System.Text.Encoding]::UTF8.GetString($ms.ToArray()).Trim()
  if ([string]::IsNullOrWhiteSpace($raw)) { exit 0 }
  $pending = Join-Path $root 'pending'
  if (-not (Test-Path -LiteralPath $pending)) { New-Item -ItemType Directory -Path $pending -Force | Out-Null }
  $name = [DateTime]::UtcNow.Ticks.ToString() + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8) + '.json'
  $tmp = Join-Path $pending ($name + '.tmp')
  [System.IO.File]::WriteAllText($tmp, $raw, (New-Object System.Text.UTF8Encoding($false)))
  Move-Item -LiteralPath $tmp -Destination (Join-Path $pending $name) -Force
  try {
    $obj = $raw | ConvertFrom-Json
    $evt = [string]$obj.hook_event_name
    $once = Join-Path $root 'once-context.json'
    if (($evt -eq 'UserPromptSubmit' -or $evt -eq 'SessionStart') -and (Test-Path -LiteralPath $once)) {
      $ctx = Get-Content -LiteralPath $once -Raw -Encoding UTF8 | ConvertFrom-Json
      if ([string]$ctx.event_type -eq $evt) {
        Remove-Item -LiteralPath $once -Force
        $out = @{ hookSpecificOutput = @{ hookEventName = $evt; additionalContext = [string]$ctx.context_text } } | ConvertTo-Json -Depth 6 -Compress
        $outBytes = [System.Text.Encoding]::UTF8.GetBytes($out)
        $stdout = [Console]::OpenStandardOutput()
        $stdout.Write($outBytes, 0, $outBytes.Length)
        $stdout.Flush()
      }
    }
  } catch { }
} catch { }
exit 0
"""


def outbox_dir(project_dir: Path) -> Path:
    return Path(project_dir) / ".trae" / OUTBOX_DIR_NAME


def build_outbox_hook_command(script_path: Path) -> str:
    shell = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
    if not Path(shell).is_file():
        shell = "powershell.exe"
    return (
        f"& {_ps_quote(shell)} -NoProfile -NonInteractive -ExecutionPolicy Bypass "
        f"-File {_ps_quote(str(script_path.resolve()))} {MANAGED_MARKER}"
    )


def write_outbox_collector(project_dir: Path) -> Path:
    directory = outbox_dir(project_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "collector.ps1"
    content = _OUTBOX_PS1
    try:
        if target.exists() and target.read_text(encoding="utf-8-sig") == content:
            return target
    except OSError:
        pass
    target.write_text(content, encoding="utf-8-sig", newline="\r\n")
    return target


def sync_project_outboxes(db_path: Path, project_roots: list[Path | str]) -> dict:
    """Import workspace-local TRAE hook outbox files into the central hook DB."""
    db_path = Path(db_path)
    imported = 0
    skipped = 0
    errors = 0
    seen: set[str] = set()
    policy = load_collector_policy(db_path)
    policy_text = json.dumps({"paused": bool(policy.get("paused")), "events": policy.get("events") or {}}, ensure_ascii=False)
    for raw_root in project_roots:
        root = str(raw_root or "").strip()
        if not root:
            continue
        key = os.path.normcase(root)
        if key in seen:
            continue
        seen.add(key)
        directory = outbox_dir(Path(root))
        if not directory.is_dir():
            continue
        try:
            (directory / "policy.json").write_text(policy_text, encoding="utf-8", newline="\n")
        except OSError:
            pass
        pending = directory / "pending"
        if not pending.is_dir():
            continue
        try:
            files = sorted(pending.glob("*.json"), key=lambda item: (item.stat().st_mtime_ns, item.name))
        except OSError:
            continue
        for item in files:
            try:
                raw_text = item.read_text(encoding="utf-8-sig").strip()
            except OSError:
                errors += 1
                continue
            if not raw_text:
                try:
                    item.unlink()
                except OSError:
                    pass
                continue
            try:
                payload = json.loads(raw_text)
                if not isinstance(payload, dict):
                    raise ValueError("payload_not_object")
                if policy and not _event_allowed_by_policy(payload, policy):
                    skipped += 1
                    try:
                        item.unlink()
                    except OSError:
                        pass
                    continue
                record = build_record(raw_text)
                result = store_record(db_path, record)
                if not isinstance(result, dict) or not result.get("stored"):
                    errors += 1
                    continue
                imported += 1
                try:
                    item.unlink()
                except OSError:
                    pass
            except Exception:
                errors += 1
    return {"imported": imported, "skipped": skipped, "errors": errors}


def build_hook_command(python_exe: str, collector_path: Path, db_path: Path) -> str:
    collector = str(collector_path.resolve())
    db = str(db_path.resolve())
    if os.name == "nt":
        return (
            f"& {_ps_quote(python_exe)} {_ps_quote(collector)} collect "
            f"--db {_ps_quote(db)} {MANAGED_MARKER}"
        )
    return f"{_ps_quote(python_exe)} {_ps_quote(collector)} collect --db {_ps_quote(db)} {MANAGED_MARKER}"


def hooks_config_path(project_dir: Path) -> Path:
    return project_dir / ".trae" / "hooks.json"


def _project_hooks_template() -> dict:
    return {"version": 1, "hooks": {}}


def load_hooks_config(path: Path) -> dict:
    if not path.exists():
        return _project_hooks_template()
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except Exception as exc:
        raise HookConfigError(f"hooks.json 无法解析（{type(exc).__name__}），已停止写入。") from exc
    if not isinstance(data, dict):
        raise HookConfigError("hooks.json 顶层必须是对象，已停止写入。")
    version = data.get("version", 1)
    if version != 1:
        raise HookConfigError(f"hooks.json version={version!r} 不受支持（仅支持 1）。")
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise HookConfigError("hooks.json 的 hooks 字段必须是对象，已停止写入。")
    return data


def _is_managed_entry(entry: object, command_contains: str = MANAGED_MARKER) -> bool:
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    return isinstance(command, str) and command_contains in command


def _strip_managed_from_events(data: dict, events: tuple[str, ...] | list[str]) -> tuple[dict, bool]:
    """Return a deep-copied config with managed hook entries removed from given events."""
    import copy

    new_data = copy.deepcopy(data)
    hooks = new_data.setdefault("hooks", {})
    removed = False
    for event in events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                kept_groups.append(group)
                continue
            kept_entries = [item for item in entries if not _is_managed_entry(item)]
            if len(kept_entries) != len(entries):
                removed = True
            if kept_entries:
                new_group = dict(group)
                new_group["hooks"] = kept_entries
                kept_groups.append(new_group)
        if kept_groups:
            hooks[event] = kept_groups
        elif event in hooks:
            del hooks[event]
    return new_data, removed


def _has_exact_managed_entry_for_events(data: dict, command: str, events: tuple[str, ...] | list[str]) -> bool:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return False
    for event in events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            return False
        matches = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            entries = group.get("hooks")
            if not isinstance(entries, list):
                continue
            for item in entries:
                if _is_managed_entry(item):
                    matches.append(item.get("command"))
        if matches != [command]:
            return False
    return True


def merge_managed_hooks(data: dict, command: str, events: tuple[str, ...] = HOOK_EVENTS) -> tuple[dict, bool]:
    """Merge one managed command per event; preserves existing non-managed hooks."""
    if _has_exact_managed_entry_for_events(data, command, events):
        return data, False
    import copy

    new_data, _ = _strip_managed_from_events(data, events)
    new_data.setdefault("version", 1)
    hooks = new_data.setdefault("hooks", {})
    for event in events:
        groups = hooks.setdefault(event, [])
        if not isinstance(groups, list):
            raise HookConfigError(f"hooks.{event} 必须是列表，已停止写入。")
        groups.append(
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": command,
                        "timeout": DEFAULT_TIMEOUT_SECONDS,
                    }
                ]
            }
        )
    return new_data, new_data != data


def _remove_managed_from_config(data: dict, events: tuple[str, ...] | list[str] | None = None) -> tuple[dict, bool, int]:
    """Remove all managed entries; return (new_data, changed, removed_count)."""
    import copy

    new_data = copy.deepcopy(data)
    hooks = new_data.get("hooks")
    if not isinstance(hooks, dict):
        return new_data, False, 0
    target_events = list(events) if events is not None else list(hooks.keys())
    removed_count = 0
    for event in target_events:
        groups = hooks.get(event)
        if not isinstance(groups, list):
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            kept_entries = [item for item in group["hooks"] if not _is_managed_entry(item)]
            removed_count += len(group["hooks"]) - len(kept_entries)
            if kept_entries:
                new_group = dict(group)
                new_group["hooks"] = kept_entries
                kept_groups.append(new_group)
        if kept_groups:
            hooks[event] = kept_groups
        elif event in hooks:
            del hooks[event]
    return new_data, removed_count > 0, removed_count


def _backup_and_write(path: Path, data: dict) -> Path | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        counter = 1
        while backup.exists():
            backup = path.with_name(f"{path.name}.bak-{stamp}-{counter}")
            counter += 1
        shutil.copy2(path, backup)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return backup


def install_project_hooks(
    project_dir: Path,
    db_path: Path,
    python_exe: str | None = None,
    collector_path: Path | None = None,
    events: tuple[str, ...] = HOOK_EVENTS,
    dry_run: bool = False,
    mode: str | None = None,
) -> dict:
    project_dir = Path(project_dir)
    db_path = Path(db_path)
    python_exe = python_exe or sys.executable
    collector_path = Path(collector_path) if collector_path else Path(__file__).resolve()
    if mode is None:
        # TRAE 沙箱只允许访问工作区：打包运行时改用工作区内的 PowerShell 采集脚本。
        mode = "outbox" if getattr(sys, "frozen", False) else "legacy"
    config_path = hooks_config_path(project_dir)
    original = load_hooks_config(config_path)
    if mode == "outbox":
        script_path = outbox_dir(project_dir) / "collector.ps1"
        command = build_outbox_hook_command(script_path)
        if not dry_run:
            write_outbox_collector(project_dir)
    else:
        command = build_hook_command(python_exe, collector_path, db_path)
    merged, changed = merge_managed_hooks(original, command, events)
    backup = None
    if changed and not dry_run:
        project_dir.mkdir(parents=True, exist_ok=True)
        backup = _backup_and_write(config_path, merged)
    return {
        "config_path": str(config_path),
        "db_path": str(db_path),
        "command": command,
        "events": list(events),
        "changed": changed,
        "dry_run": dry_run,
        "backup": str(backup) if backup else None,
        "config": merged,
    }


def uninstall_project_hooks(project_dir: Path, dry_run: bool = False) -> dict:
    project_dir = Path(project_dir)
    config_path = hooks_config_path(project_dir)
    if not config_path.exists():
        return {"config_path": str(config_path), "changed": False, "removed": 0, "dry_run": dry_run, "backup": None}
    original = load_hooks_config(config_path)
    new_data, changed, removed = _remove_managed_from_config(original)
    backup = None
    if changed and not dry_run:
        backup = _backup_and_write(config_path, new_data)
    return {
        "config_path": str(config_path),
        "changed": changed,
        "removed": removed,
        "dry_run": dry_run,
        "backup": str(backup) if backup else None,
        "config": new_data,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentTransfer TRAE Hooks collector prototype")
    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="read one hook event JSON from stdin")
    p_collect.add_argument("--db", default=str(default_db_path()))
    p_collect.add_argument("--managed-by-agenttransfer", action="store_true", help=argparse.SUPPRESS)

    p_summary = sub.add_parser("summary", help="show collection summary")
    p_summary.add_argument("--db", default=str(default_db_path()))
    p_summary.add_argument("--json", action="store_true")

    p_list = sub.add_parser("list", help="list collected events")
    p_list.add_argument("--db", default=str(default_db_path()))
    p_list.add_argument("--session", default="")
    p_list.add_argument("--type", default="")
    p_list.add_argument("--json", action="store_true")

    p_export = sub.add_parser("export", help="export events as JSONL")
    p_export.add_argument("--db", default=str(default_db_path()))
    p_export.add_argument("--out", required=True)

    p_install = sub.add_parser("install", help="install project TRAE hooks (merged, backed up)")
    p_install.add_argument("--project", required=True)
    p_install.add_argument("--db", default=str(default_db_path()))
    p_install.add_argument("--python", default=sys.executable)
    p_install.add_argument("--collector", default=str(Path(__file__).resolve()))
    p_install.add_argument("--dry-run", action="store_true")

    p_uninstall = sub.add_parser("uninstall", help="remove managed TRAE hooks from project")
    p_uninstall.add_argument("--project", required=True)
    p_uninstall.add_argument("--dry-run", action="store_true")

    p_arm = sub.add_parser("arm-context", help="arm one-time TRAE hook context injection")
    p_arm.add_argument("--db", default=str(default_db_path()))
    p_arm.add_argument("--workspace", required=True)
    p_arm.add_argument("--event", default="SessionStart", choices=list(ONCE_CONTEXT_EVENTS))
    p_arm.add_argument("--text", default="")
    p_arm.add_argument("--text-file", default="")
    p_arm.add_argument("--switch-id", default="")
    p_arm.add_argument("--session", default="")

    p_armed = sub.add_parser("once-list", help="list armed / consumed one-time hook contexts")
    p_armed.add_argument("--db", default=str(default_db_path()))
    p_armed.add_argument("--all", action="store_true")
    p_armed.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "collect":
        return collect_from_stdin(Path(args.db))
    if args.command == "summary":
        data = summarize(Path(args.db))
        if args.json:
            _print_json(data)
        else:
            print(f"collector 版本: {data['collector_version']}")
            print(f"数据库: {data['db']}")
            print(f"事件总数: {data['total_events']}  待补写队列: {data['pending_count']}")
            print(f"按事件统计: {json.dumps(data['events_by_type'], ensure_ascii=False)}")
            print(f"会话数: {len(data['sessions'])}")
            print(f"完整性校验: {'通过' if data['integrity_ok'] else '失败 ' + str(data['integrity_failures'])}")
        return 0
    if args.command == "list":
        events = fetch_events(Path(args.db), args.session or None, args.type or None)
        if args.json:
            _print_json({"count": len(events), "events": events})
        else:
            for event in events:
                payload = event.get("payload") or {}
                preview = ""
                if event["event_type"] == "UserPromptSubmit":
                    preview = str(payload.get("prompt") or "")[:40]
                elif event["event_type"] == "Stop":
                    preview = str(payload.get("last_assistant_message") or "")[:40]
                elif event["event_type"] == "SessionStart":
                    preview = str(payload.get("source") or "")
                preview = preview.replace("\n", "\\n")
                print(
                    f"#{event['id']} {event['received_at']} {event['event_type']} "
                    f"session={event['session_id'][:12]} bytes={event['payload_bytes']} {preview}"
                )
        return 0
    if args.command == "export":
        count = export_events(Path(args.db), Path(args.out))
        print(f"已导出 {count} 条事件到 {args.out}")
        return 0
    if args.command == "install":
        try:
            result = install_project_hooks(
                Path(args.project), Path(args.db), python_exe=args.python,
                collector_path=Path(args.collector), dry_run=args.dry_run,
            )
        except HookConfigError as exc:
            print(f"安装失败: {exc}", file=sys.stderr)
            return 2
        if args.dry_run:
            _print_json(result)
        else:
            state = "已更新" if result["changed"] else "无变化（已存在相同配置）"
            print(f"Hooks 配置{state}: {result['config_path']}")
            if result["backup"]:
                print(f"原配置备份: {result['backup']}")
            print(f"采集数据库: {result['db_path']}")
            print(f"事件: {', '.join(result['events'])}")
        return 0
    if args.command == "uninstall":
        try:
            result = uninstall_project_hooks(Path(args.project), dry_run=args.dry_run)
        except HookConfigError as exc:
            print(f"卸载失败: {exc}", file=sys.stderr)
            return 2
        if args.dry_run:
            _print_json(result)
        else:
            print(f"已移除 {result['removed']} 条 AgentTransfer 管理条目；变更={result['changed']}")
        return 0
    if args.command == "arm-context":
        text = args.text
        if args.text_file:
            text = Path(args.text_file).read_text(encoding="utf-8")
        try:
            result = arm_once_context(
                Path(args.db),
                workspace=Path(args.workspace),
                context_text=text,
                event=args.event,
                switch_id=args.switch_id,
                session_id=args.session,
            )
        except (OSError, ValueError) as exc:
            print(f"预备一次性上下文失败: {exc}", file=sys.stderr)
            return 2
        _print_json(result)
        return 0
    if args.command == "once-list":
        items = list_once_context(Path(args.db), include_consumed=bool(args.all))
        if args.json:
            _print_json({"count": len(items), "items": items})
        else:
            for item in items:
                print(
                    f"#{item['id']} {item['event_type']} {item['status']} "
                    f"workspace={item['workspace']} chars={item['context_chars']} "
                    f"switch={item['switch_id']}"
                )
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
