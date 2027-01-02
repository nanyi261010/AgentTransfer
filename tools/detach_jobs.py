"""Detach locks and persistent job state for Agent Passport.

This module owns the per-source-session lock shared by the desktop host and the
CLI, the persisted job state machine, crash reconciliation, idempotency lookup
and temp cleanup. It never parses a source session and never publishes a
Passport itself; the existing ``passport.detach_*`` functions stay authoritative
for payload construction.

Lock path::

    <runtime>/passport-jobs/locks/<safe(key)>.lock

Job path::

    <runtime>/passport-jobs/<job_id>/
        state.json
        events.jsonl
        detach-report.json     (copied after a successful detach)

Stale locks are reported, never silently deleted. ``force_stale`` must be
explicit and archives the old lock under ``locks/archive/``.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402

LOCK_SCHEMA = "agentpassport.detach_lock.v1"
JOB_SCHEMA = "agentpassport.detach_job.v1"
LOCK_TTL_SECONDS = 24 * 60 * 60
TZ = timezone(timedelta(hours=8))

RUNNING_STAGES = ("probing", "snapshotting", "parsing", "verifying")
TERMINAL_STATES = ("published", "failed", "interrupted")
JOB_STATES = RUNNING_STAGES + TERMINAL_STATES

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_KEY_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class DetachJobError(RuntimeError):
    """A lock, job-state or cleanup operation failed closed."""

    def __init__(self, code: str, message: str, detail: str = "", details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.details = details or {}


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def default_runtime() -> Path:
    env = os.environ.get("AGENTTRANSFER_RUNTIME", "").strip()
    if env:
        return Path(env)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE") or str(Path.home())
    return Path(base) / "AgentTransfer" / "runtime"


def resolve_runtime(runtime: str | Path | None = None) -> Path:
    value = Path(runtime) if runtime else default_runtime()
    try:
        value.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DetachJobError(
            "runtime_unavailable", "无法创建应用运行目录。", str(exc), {"runtime": str(value)}
        ) from exc
    return value.resolve()


def jobs_root(runtime: str | Path) -> Path:
    return Path(runtime) / "passport-jobs"


def locks_dir(runtime: str | Path) -> Path:
    return jobs_root(runtime) / "locks"


def archive_dir(runtime: str | Path) -> Path:
    return locks_dir(runtime) / "archive"


def safe_lock_name(key: str) -> str:
    cleaned = _KEY_UNSAFE_RE.sub("-", key or "").strip(".-")
    return cleaned or "unknown"


def lock_path(runtime: str | Path, key: str) -> Path:
    return locks_dir(runtime) / f"{safe_lock_name(key)}.lock"


def valid_session_id(value: str | None) -> bool:
    return bool(value) and bool(_SESSION_ID_RE.match(str(value)))


def key_for_claude(session_id: str) -> str:
    if not valid_session_id(session_id):
        raise DetachJobError("bad_session", "Claude 会话 ID 不合法。", repr(session_id))
    return f"claude:{session_id}"


def key_for_codex(session_id: str) -> str:
    if not valid_session_id(session_id):
        raise DetachJobError("bad_session", "Codex 会话 ID 不合法。", repr(session_id))
    return f"codex:{session_id}"


def key_for_trae(session_id: str) -> str:
    if not valid_session_id(session_id):
        raise DetachJobError("bad_session", "TRAE 会话 ID 不合法。", repr(session_id))
    return f"trae:{session_id}"


def key_for_antigravity(session_id: str) -> str:
    if not valid_session_id(session_id):
        raise DetachJobError("bad_session", "Antigravity 会话 ID 不合法。", repr(session_id))
    return f"antigravity:{session_id}"


def key_for_cursor(session_id: str) -> str:
    if not valid_session_id(session_id):
        raise DetachJobError("bad_session", "Cursor 会话 ID 不合法。", repr(session_id))
    return f"cursor:{session_id}"


def sha256_path(path: str | Path) -> str:
    target = Path(path)
    try:
        if target.is_file() and not target.is_symlink():
            return pc.sha256_file(target)
        if target.is_dir() and not target.is_symlink():
            digest = hashlib.sha256()
            for child in sorted(target.rglob("*")):
                if not child.is_file() or child.is_symlink():
                    continue
                digest.update(child.relative_to(target).as_posix().encode("utf-8"))
                digest.update(b"\0")
                digest.update(bytes.fromhex(pc.sha256_file(child)))
            return digest.hexdigest()
    except OSError as exc:
        raise DetachJobError(
            "source_unavailable", "legacy 来源不可读。", str(exc), {"bundle": str(target)}
        ) from exc
    raise DetachJobError(
        "source_unavailable",
        "legacy 来源不存在或不是文件/目录。",
        str(target),
        {"bundle": str(target)},
    )


def key_for_legacy(bundle: str | Path) -> str:
    return "legacy:" + sha256_path(bundle)[:16]


def key_for_paste(text: str) -> str:
    digest = hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()
    return "paste:" + digest[:16]


def new_job_id() -> str:
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    return f"dt-{stamp}-{secrets.token_hex(4)}"


def _job_dir(runtime: str | Path, job_id: str) -> Path:
    if not _JOB_ID_RE.match(str(job_id or "")):
        raise DetachJobError("bad_job_id", "任务 ID 不合法。", repr(job_id))
    return jobs_root(runtime) / str(job_id)


def job_dir(runtime: str | Path, job_id: str) -> Path:
    return _job_dir(runtime, job_id)


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


# ---------------------------------------------------------------------------
# Process liveness
# ---------------------------------------------------------------------------


def process_alive(pid: int) -> bool:
    """Return True when a PID is alive; unknown/denied is treated as alive."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            error = kernel32.GetLastError()
            return error == ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


# ---------------------------------------------------------------------------
# Lock metadata / stale detection
# ---------------------------------------------------------------------------


def _read_lock_metadata(path: Path) -> tuple[dict | None, str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, f"锁文件不可读: {exc}"
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"锁文件不是有效 JSON: {exc}"
    if not isinstance(document, dict):
        return None, "锁元数据顶层不是 JSON 对象"
    required = ("schema_version", "key", "job_id", "owner_token", "pid", "created_at")
    missing = [name for name in required if name not in document]
    if missing:
        return None, "锁元数据缺少字段: " + ", ".join(missing)
    if document.get("schema_version") != LOCK_SCHEMA:
        return None, "锁元数据 schema_version 不匹配"
    if _parse_time(document.get("created_at")) is None:
        return None, "锁元数据 created_at 无法解析"
    return document, ""


def lock_info(runtime: str | Path, key: str) -> dict:
    """Read-only lock status; stale detection never deletes anything."""
    path = lock_path(runtime, key)
    info = {
        "key": key,
        "path": str(path),
        "exists": path.exists(),
        "valid": False,
        "metadata": None,
        "stale": False,
        "stale_reason": None,
        "detail": "",
        "owner_alive": False,
        "age_seconds": None,
        "ttl_seconds": LOCK_TTL_SECONDS,
    }
    if not info["exists"]:
        return info
    metadata, error = _read_lock_metadata(path)
    if metadata is None:
        info.update(
            {
                "stale": True,
                "stale_reason": "lock_invalid",
                "detail": error,
            }
        )
        return info
    info["metadata"] = metadata
    info["valid"] = True
    created = _parse_time(metadata.get("created_at"))
    age = max(0.0, (datetime.now(TZ) - created).total_seconds()) if created else None
    info["age_seconds"] = int(age) if age is not None else None
    info["owner_alive"] = process_alive(metadata.get("pid"))
    if not info["owner_alive"]:
        info.update(
            {
                "stale": True,
                "stale_reason": "owner_dead",
                "detail": f"锁进程 {metadata.get('pid')} 已不存在",
            }
        )
        return info
    if age is not None and age > LOCK_TTL_SECONDS:
        info.update(
            {
                "stale": True,
                "stale_reason": "lock_expired",
                "detail": f"锁已存在 {int(age)} 秒，超过 {LOCK_TTL_SECONDS} 秒 TTL",
            }
        )
    return info


def _archive_lock(runtime: str | Path, key: str, path: Path, reason: str) -> Path:
    archive = archive_dir(runtime)
    try:
        archive.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S-%f")
        target = archive / f"{safe_lock_name(key)}.{stamp}.stale.json"
        os.replace(path, target)
        return target
    except OSError as exc:
        raise DetachJobError(
            "lock_unwritable",
            "无法归档过期迁出锁；拒绝在锁状态不明时继续。",
            str(exc),
            {"lock": str(path), "reason": reason, "archive": str(archive)},
        ) from exc


def acquire_lock(
    runtime: str | Path,
    key: str,
    *,
    job_id: str | None = None,
    host: str = "desktop",
    owner_token: str | None = None,
    pid: int | None = None,
    force_stale: bool = False,
) -> dict:
    """Acquire the per-key lock atomically. Raises detach_locked/lock_stale."""
    runtime = resolve_runtime(runtime)
    directory = locks_dir(runtime)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DetachJobError(
            "lock_unwritable",
            "迁出锁目录不可写；拒绝降级为无锁运行。",
            str(exc),
            {"locks": str(directory)},
        ) from exc
    path = lock_path(runtime, key)
    token = owner_token or secrets.token_hex(16)
    job_id = job_id or new_job_id()
    pid = os.getpid() if pid is None else int(pid)
    forced = False
    stale_reason = None

    if path.exists():
        info = lock_info(runtime, key)
        if not info["stale"]:
            raise DetachJobError(
                "detach_locked",
                "同一来源会话正在被另一个进程剥离。",
                json.dumps(info, ensure_ascii=False),
                info,
            )
        if not force_stale:
            raise DetachJobError(
                "lock_stale",
                "迁出锁已失效，需要显式确认强制接管。",
                json.dumps(info, ensure_ascii=False),
                info,
            )
        _archive_lock(runtime, key, path, info.get("stale_reason") or "stale")
        forced = True
        stale_reason = info.get("stale_reason")

    metadata = {
        "schema_version": LOCK_SCHEMA,
        "key": key,
        "job_id": job_id,
        "owner_token": token,
        "pid": pid,
        "host": host,
        "created_at": now_iso(),
    }
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(path), flags, 0o600)
    except FileExistsError as exc:
        info = lock_info(runtime, key)
        code = "lock_stale" if info["stale"] else "detach_locked"
        raise DetachJobError(
            code,
            "同一来源会话正在被另一个进程剥离。"
            if code == "detach_locked"
            else "迁出锁已失效，需要显式确认强制接管。",
            json.dumps(info, ensure_ascii=False),
            info,
        ) from exc
    except OSError as exc:
        raise DetachJobError(
            "lock_unwritable",
            "无法创建迁出锁；拒绝降级为无锁运行。",
            str(exc),
            {"lock": str(path)},
        ) from exc
    try:
        payload = (json.dumps(metadata, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
    except OSError as exc:
        os.close(fd)
        try:
            path.unlink()
        except OSError:
            pass
        raise DetachJobError(
            "lock_unwritable", "迁出锁元数据写入失败，已清理不完整锁。", str(exc)
        ) from exc
    else:
        os.close(fd)
    return {
        "key": key,
        "path": str(path),
        "metadata": metadata,
        "owner_token": token,
        "pid": pid,
        "job_id": job_id,
        "forced": forced,
        "stale_reason": stale_reason,
    }


def release_lock(runtime: str | Path, key: str, owner_token: str) -> bool:
    """Release only our own lock. Unknown or mismatched locks are kept."""
    path = lock_path(runtime, key)
    if not path.exists():
        return False
    metadata, _ = _read_lock_metadata(path)
    if not metadata or metadata.get("owner_token") != owner_token:
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Persistent job state
# ---------------------------------------------------------------------------


def _write_state(job_dir: Path, state: dict) -> None:
    pc.write_json_atomic(job_dir / "state.json", state)


def create_job(
    runtime: str | Path,
    *,
    key: str,
    source: dict,
    out: str | Path,
    temp_out: str | None = None,
    host: str = "desktop",
    owner_token: str | None = None,
    job_id: str | None = None,
    pid: int | None = None,
    warnings: list[str] | None = None,
) -> dict:
    runtime = resolve_runtime(runtime)
    job_id = job_id or new_job_id()
    job_dir = _job_dir(runtime, job_id)
    try:
        job_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise DetachJobError("job_exists", "任务目录已存在。", str(job_dir)) from exc
    except OSError as exc:
        raise DetachJobError(
            "job_unwritable", "无法创建任务目录。", str(exc), {"job_dir": str(job_dir)}
        ) from exc
    at = now_iso()
    state = {
        "schema_version": JOB_SCHEMA,
        "job_id": job_id,
        "key": key,
        "source": source,
        "host": host,
        "out": str(Path(out)),
        "temp_out": temp_out,
        "state": "probing",
        "created_at": at,
        "updated_at": at,
        "pid": os.getpid() if pid is None else int(pid),
        "owner_token": owner_token,
        "steps": [
            {"name": "probing", "state": "running", "started_at": at}
        ],
        "error": None,
        "result": None,
        "warnings": list(warnings or []),
    }
    try:
        _write_state(job_dir, state)
    except OSError as exc:
        raise DetachJobError(
            "state_unwritable",
            "状态文件写入失败；拒绝在不可观察的状态下继续。",
            str(exc),
            {"job_dir": str(job_dir)},
        ) from exc
    append_event(
        job_dir,
        {
            "at": at,
            "event": "job_created",
            "state": "probing",
            "pid": state["pid"],
            "host": host,
        },
    )
    return state


def append_event(job_dir: Path, event: dict) -> None:
    record = dict(event)
    record.setdefault("at", now_iso())
    try:
        with (Path(job_dir) / "events.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
    except OSError:
        # Events are diagnostic; losing one must not corrupt state.json.
        pass


def read_state(runtime: str | Path, job_id: str) -> dict:
    job_dir = _job_dir(runtime, job_id)
    path = job_dir / "state.json"
    if not path.is_file():
        raise DetachJobError("job_not_found", "任务不存在。", str(job_id), {"job_id": job_id})
    try:
        return pc.read_json(path)
    except (OSError, pc.PassportError) as exc:
        raise DetachJobError(
            "state_invalid", "任务状态不可读。", str(exc), {"job_id": job_id}
        ) from exc


def update_temp_out(runtime: str | Path, job_id: str, temp_out: str | None) -> None:
    """Record the concrete temp directory discovered after a failed detach."""
    state = read_state(runtime, job_id)
    state["temp_out"] = temp_out
    state["updated_at"] = now_iso()
    _write_state(_job_dir(runtime, job_id), state)


def read_events(runtime: str | Path, job_id: str, limit: int = 50) -> list[dict]:
    path = _job_dir(runtime, job_id) / "events.jsonl"
    if not path.is_file():
        return []
    events: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                events.append(value)
    except OSError:
        return []
    return events[-limit:]


def transition(
    runtime: str | Path,
    job_id: str,
    new_state: str,
    *,
    error: dict | None = None,
    result: dict | None = None,
    warnings: list[str] | None = None,
) -> dict:
    if new_state not in JOB_STATES:
        raise DetachJobError("bad_state", "未知任务状态。", new_state)
    state = read_state(runtime, job_id)
    current = state.get("state")
    if current in TERMINAL_STATES:
        if current == new_state:
            return state
        raise DetachJobError(
            "job_terminal",
            "任务已结束，不能回到运行态。",
            f"{current} -> {new_state}",
            {"job_id": job_id, "state": current},
        )
    if current == new_state:
        changed = False
        at = now_iso()
        if warnings is not None:
            merged = list(dict.fromkeys(warnings))
            if merged != list(state.get("warnings") or []):
                state["warnings"] = merged
                changed = True
        if error is not None and error != state.get("error"):
            state["error"] = error
            changed = True
        if result is not None and result != state.get("result"):
            state["result"] = result
            changed = True
        if not changed:
            return state
        state["updated_at"] = at
        try:
            _write_state(_job_dir(runtime, job_id), state)
        except OSError as exc:
            raise DetachJobError(
                "state_unwritable", "任务状态写入失败。", str(exc), {"job_id": job_id}
            ) from exc
        append_event(
            _job_dir(runtime, job_id),
            {"at": at, "event": "state_updated", "state": current},
        )
        return state

    at = now_iso()
    steps = list(state.get("steps") or [])
    for step in steps:
        if step.get("name") == current and step.get("state") == "running":
            step["state"] = "failed" if new_state == "failed" else "done"
            step["finished_at"] = at
    if new_state in RUNNING_STAGES:
        steps.append({"name": new_state, "state": "running", "started_at": at})
    else:
        steps.append(
            {
                "name": new_state,
                "state": "failed" if new_state == "failed" else "done",
                "started_at": at,
                "finished_at": at,
            }
        )
    state["state"] = new_state
    state["steps"] = steps
    state["updated_at"] = at
    if error is not None:
        state["error"] = error
    if result is not None:
        state["result"] = result
    if warnings is not None:
        state["warnings"] = list(dict.fromkeys(warnings))
    try:
        _write_state(_job_dir(runtime, job_id), state)
    except OSError as exc:
        raise DetachJobError(
            "state_unwritable", "任务状态写入失败。", str(exc), {"job_id": job_id}
        ) from exc
    event = {"at": at, "event": "transition", "from": current, "to": new_state}
    if error:
        event["error_code"] = error.get("code")
    append_event(_job_dir(runtime, job_id), event)
    return state


def _summary(state: dict) -> dict:
    result = state.get("result") or {}
    error = state.get("error") or {}
    return {
        "job_id": state.get("job_id"),
        "key": state.get("key"),
        "source": state.get("source"),
        "out": state.get("out"),
        "state": state.get("state"),
        "created_at": state.get("created_at"),
        "updated_at": state.get("updated_at"),
        "error_code": error.get("code"),
        "passport": result.get("passport"),
    }


def list_jobs(runtime: str | Path, limit: int = 50) -> list[dict]:
    root = jobs_root(runtime)
    if not root.is_dir():
        return []
    jobs: list[dict] = []
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name, reverse=True)
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir() or entry.name == "locks":
            continue
        try:
            state = pc.read_json(entry / "state.json")
        except (OSError, pc.PassportError):
            continue
        jobs.append(_summary(state))
    jobs.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
    return jobs[: max(0, int(limit))]


def find_published(runtime: str | Path, key: str) -> dict | None:
    for summary in list_jobs(runtime, limit=500):
        if summary.get("key") != key or summary.get("state") != "published":
            continue
        try:
            return read_state(runtime, summary["job_id"])
        except DetachJobError:
            continue
    return None


def latest_job(runtime: str | Path, key: str | None = None) -> dict | None:
    for summary in list_jobs(runtime, limit=500):
        if key is None or summary.get("key") == key:
            return summary
    return None


def passport_valid(path: str | Path) -> bool:
    try:
        pc.validate_passport(Path(path))
        return True
    except Exception:  # noqa: BLE001 - a broken output is a reported fact
        return False


def same_path(left: str | Path, right: str | Path) -> bool:
    try:
        return Path(str(left)).resolve() == Path(str(right)).resolve()
    except OSError:
        return False


def existing_output(runtime: str | Path, key: str, out: str | Path) -> dict:
    """Decide whether a published job already satisfies this key/output."""
    published = find_published(runtime, key)
    if published is None:
        return {"status": "none"}
    if same_path(published.get("out"), out):
        if passport_valid(out):
            return {"status": "already_detached", "job": published}
        return {"status": "existing_output_invalid", "job": published}
    return {"status": "already_detached_elsewhere", "job": published}


def check_output(runtime: str | Path, key: str, out: str | Path) -> dict:
    """Idempotency + non-empty output check; never writes or deletes."""
    existing = existing_output(runtime, key, out)
    target = Path(out)
    if existing["status"] == "already_detached_elsewhere":
        if target.exists() and target.is_dir():
            try:
                if any(target.iterdir()):
                    return {"status": "output_not_empty"}
            except OSError:
                return {"status": "bad_output"}
        return existing
    if existing["status"] != "none":
        return existing
    if target.exists() and target.is_dir():
        try:
            if any(target.iterdir()):
                return {"status": "output_not_empty"}
        except OSError:
            return {"status": "bad_output"}
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Crash reconciliation / cleanup
# ---------------------------------------------------------------------------


def reconcile(runtime: str | Path) -> dict:
    """Scan jobs after startup; mark dead nonterminal jobs interrupted.

    Never publishes, never deletes temp/out and never retries. Only state.json
    and events.jsonl are written (plus residual published locks are released).
    """
    root = jobs_root(runtime)
    report = {"scanned": 0, "interrupted": [], "cleaned_locks": [], "errors": []}
    if not root.is_dir():
        return report
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name == "locks":
            continue
        state_path = entry / "state.json"
        if not state_path.is_file():
            continue
        try:
            state = pc.read_json(state_path)
        except (OSError, pc.PassportError) as exc:
            report["errors"].append({"job_id": entry.name, "error": str(exc)})
            continue
        report["scanned"] += 1
        job_id = state.get("job_id") or entry.name
        current = state.get("state")
        key = state.get("key") or ""
        if current not in TERMINAL_STATES:
            info = lock_info(runtime, key) if key else {
                "exists": False,
                "stale": False,
                "metadata": None,
            }
            owner_alive = process_alive(state.get("pid"))
            if not owner_alive and (not info["exists"] or info["stale"]):
                error = {
                    "code": "interrupted",
                    "message": "进程已退出，任务未完成；已标记为中断，可清理或重试。",
                    "detail": f"job pid={state.get('pid')} 不存活；锁不存在或已失效。",
                }
                try:
                    transition(runtime, job_id, "interrupted", error=error)
                    append_event(
                        entry,
                        {
                            "at": now_iso(),
                            "event": "reconciled_interrupted",
                            "reason": "owner_dead_without_lock",
                            "pid": state.get("pid"),
                            "lock_stale": info.get("stale_reason"),
                        },
                    )
                    report["interrupted"].append(job_id)
                except DetachJobError as exc:
                    report["errors"].append({"job_id": job_id, "error": str(exc)})
            continue
        if current == "published":
            info = lock_info(runtime, key) if key else {"exists": False}
            metadata = info.get("metadata") or {}
            if info["exists"] and metadata.get("job_id") == job_id:
                lock_pid = metadata.get("pid")
                if info["stale"] or not process_alive(lock_pid):
                    if release_lock(runtime, key, metadata.get("owner_token") or ""):
                        report["cleaned_locks"].append(job_id)
                        append_event(
                            entry,
                            {
                                "at": now_iso(),
                                "event": "lock_reconciled_cleaned",
                                "reason": "published_job_lock_residual",
                            },
                        )
    return report


def cleanup(runtime: str | Path, job_id: str, remove_temp: bool = True) -> dict:
    """Remove temp artifacts of a failed/interrupted job only.

    Source files, source homes and a published Passport are never deleted.
    """
    state = read_state(runtime, job_id)
    current = state.get("state")
    if current not in ("failed", "interrupted"):
        raise DetachJobError(
            "cleanup_not_allowed",
            "只能清理失败或中断的任务。",
            f"当前状态: {current}",
            {"job_id": job_id, "state": current},
        )
    key = state.get("key") or ""
    info = lock_info(runtime, key) if key else {"exists": False, "stale": False}
    if info.get("exists") and not info.get("stale"):
        raise DetachJobError(
            "detach_locked",
            "该会话仍有存活锁，不能清理临时目录。",
            json.dumps(info, ensure_ascii=False),
            info,
        )

    job_dir = _job_dir(runtime, job_id)
    removed: list[str] = []
    if remove_temp:
        out = Path(str(state.get("out") or ""))
        candidates: list[Path] = []
        declared = state.get("temp_out")
        if isinstance(declared, str) and declared.strip():
            text = declared.strip()
            if "*" not in text:
                candidates.append(Path(text))
        if out.name:
            pid = state.get("pid")
            prefix = f"{out.name}.tmp-{pid}-" if pid else out.name + ".tmp-"
            try:
                candidates.extend(sorted(out.parent.glob(prefix + "*")))
            except OSError:
                pass
        seen: set[str] = set()
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            key_name = str(resolved).lower()
            if key_name in seen:
                continue
            seen.add(key_name)
            allowed = False
            try:
                resolved.relative_to(job_dir.resolve())
                allowed = True
            except ValueError:
                pass
            if not allowed and out.name:
                if (
                    resolved.parent == out.parent.resolve()
                    and resolved.name.startswith(out.name + ".tmp-")
                ):
                    allowed = True
            if not allowed or not resolved.is_dir():
                continue
            try:
                shutil.rmtree(resolved)
                removed.append(str(resolved))
            except OSError as exc:
                raise DetachJobError(
                    "cleanup_failed", "临时目录删除失败。", str(exc), {"path": str(resolved)}
                ) from exc
    append_event(
        job_dir,
        {
            "at": now_iso(),
            "event": "cleanup",
            "remove_temp": bool(remove_temp),
            "removed": removed,
        },
    )
    return {"job_id": job_id, "state": current, "removed": removed}
