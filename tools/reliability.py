"""Phase 26: reliability and security hardening.

Pure-local helpers shared by the host, console, portable handoff and tests:

- cross-thread / cross-process operation lock files
- operation journal + interrupted-operation recovery / quarantine
- sensitive information scanning and redaction for exported copies
- package import/restore ledger (duplicate import & identity conflict guards)
- configuration backup and exact rollback
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


RELIABILITY_SCHEMA = "agenttransfer.reliability.v1"
REDACTION_SCHEMA = "agenttransfer.redaction.v1"
LEDGER_SCHEMA = "agenttransfer.import_ledger.v1"
CONFIG_BACKUP_SCHEMA = "agenttransfer.config_backup.v1"
OPERATION_SCHEMA = "agenttransfer.operation.v1"

MAX_FINDINGS = 500
DEFAULT_LOCK_STALE_SECONDS = 6 * 3600


class ReliabilityError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:6]}"
    )
    with tmp.open("wb") as handle:
        handle.write(data)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    os.replace(tmp, path)


def _atomic_write_json(path: Path, data) -> None:
    _atomic_write_bytes(
        Path(path), (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    )


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ===========================================================================
# Sensitive information scanning / redaction
# ===========================================================================

_SKIP_REDACT_KEYS = {
    "id",
    "package_id",
    "session_id",
    "message_id",
    "source_session_id",
    "project_id",
    "role",
    "seq",
    "sha256",
    "content_hash",
    "source_sha256",
    "imported_file_sha256",
    "package_sha256",
    "checksum",
}

_PLACEHOLDER_MARK = "[REDACTED:"

_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_CRED_RE = re.compile(
    r"(?P<prefix>\b[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@]+:)(?P<value>[^/\s@]+)(?P<suffix>@)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(?P<prefix>\b(?:authorization|proxy-authorization)\s*[:=]\s*(?:bearer\s+|basic\s+)?)"
    r"(?P<value>[A-Za-z0-9._~+/=-]{8,})"
)
_BEARER_RE = re.compile(r"(?i)(?P<prefix>\bBearer\s+)(?P<value>[A-Za-z0-9._~+/=-]{8,})")
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:sk-ant-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|glpat-[A-Za-z0-9_-]{16,})\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_ENV_ASSIGN_RE = re.compile(
    r"(?m)(?P<prefix>\b(?P<name>[A-Za-z_][A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|PWD|"
    r"CREDENTIAL|PRIVATE_KEY|CLIENT_SECRET|ACCESS_KEY|AUTH)[A-Za-z0-9_]*)\s*=\s*)"
    r"(?P<quote>['\"]?)(?P<value>[A-Za-z0-9._~+/=-]{4,})(?P=quote)"
)
_KV_ASSIGN_RE = re.compile(
    r"(?i)(?P<prefix>\b(?P<name>api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
    r"client[_-]?secret|secret[_-]?key|password|passwd|pwd|token|private[_-]?key|auth[_-]?token)"
    r"\s*[:=]\s*)(?P<quote>['\"]?)(?P<value>[A-Za-z0-9._~+/=-]{4,})(?P=quote)"
)
_CONN_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>\b(?P<name>password|pwd)\s*=\s*)(?P<quote>['\"]?)"
    r"(?P<value>[^;\s'\"]{3,})(?P=quote)"
)

# Order matters: structured secrets before generic assignments.
_SIMPLE_RULES = (
    ("private_key", _PRIVATE_KEY_RE, "[REDACTED:PRIVATE_KEY]"),
    ("provider_token", _PROVIDER_TOKEN_RE, "[REDACTED:PROVIDER_TOKEN]"),
    ("jwt", _JWT_RE, "[REDACTED:JWT]"),
)


def _line_number(text: str, position: int) -> int:
    return text.count("\n", 0, max(0, position)) + 1


def _record_finding(findings: list, counts: dict, path: str, rule: str, line: int, placeholder: str) -> None:
    counts[rule] = counts.get(rule, 0) + 1
    if len(findings) < MAX_FINDINGS:
        findings.append(
            {"rule": rule, "path": path, "line": line, "placeholder": placeholder}
        )


def _redact_text_internal(text: str, path: str, *, replace: bool) -> tuple[str, list, dict]:
    findings: list = []
    counts: dict = {}
    if not isinstance(text, str) or not text:
        return text, findings, counts
    current = text

    for rule, pattern, placeholder in _SIMPLE_RULES:
        def simple_repl(match, _rule=rule, _placeholder=placeholder):
            value = match.group(0)
            if value.startswith(_PLACEHOLDER_MARK):
                return value
            _record_finding(
                findings, counts, path, _rule, _line_number(current, match.start()), _placeholder
            )
            return _placeholder if replace else value

        current = pattern.sub(simple_repl, current)

    def group_repl(rule, placeholder_factory):
        def _inner(match):
            groups = match.groupdict()
            value = groups.get("value") or ""
            if value.startswith(_PLACEHOLDER_MARK) or value.startswith("[REDACTED"):
                return match.group(0)
            placeholder = placeholder_factory(groups)
            _record_finding(
                findings, counts, path, rule, _line_number(current, match.start()), placeholder
            )
            if not replace:
                return match.group(0)
            prefix = groups.get("prefix") or ""
            quote = groups.get("quote")
            suffix = groups.get("suffix") or ""
            if quote is None:
                return prefix + placeholder + suffix
            return prefix + quote + placeholder + quote + suffix

        return _inner

    current = _URL_CRED_RE.sub(
        group_repl("url_credentials", lambda _g: "[REDACTED:PASSWORD]"), current
    )
    current = _AUTH_HEADER_RE.sub(
        group_repl("authorization_header", lambda _g: "[REDACTED:TOKEN]"), current
    )
    current = _BEARER_RE.sub(
        group_repl("bearer_token", lambda _g: "[REDACTED:TOKEN]"), current
    )
    current = _ENV_ASSIGN_RE.sub(
        group_repl(
            "env_assignment",
            lambda g: f"[REDACTED:ENV:{(g.get('name') or 'SECRET').upper()}]",
        ),
        current,
    )
    current = _KV_ASSIGN_RE.sub(
        group_repl(
            "key_value_secret",
            lambda g: "[REDACTED:" + re.sub(r"[^A-Za-z0-9]+", "_", (g.get("name") or "SECRET")).upper() + "]",
        ),
        current,
    )
    current = _CONN_PASSWORD_RE.sub(
        group_repl("connection_string_password", lambda _g: "[REDACTED:PASSWORD]"), current
    )
    return current, findings, counts


def redact_text_only(text: str, path: str = "text") -> str:
    redacted, _findings, _counts = _redact_text_internal(str(text or ""), path, replace=True)
    return redacted


def redact_text(text: str, path: str = "text") -> dict:
    redacted, findings, counts = _redact_text_internal(str(text or ""), path, replace=True)
    return {
        "schema_version": REDACTION_SCHEMA,
        "text": redacted,
        "changed": redacted != (text or ""),
        "findings": findings,
        "counts": counts,
        "findings_count": sum(counts.values()),
    }


def scan_text(text: str, path: str = "text") -> dict:
    _unchanged, findings, counts = _redact_text_internal(str(text or ""), path, replace=False)
    return {
        "findings": findings,
        "counts": counts,
        "findings_count": sum(counts.values()),
    }


def redact_structure(value, *, path: str = "$", skip_keys=None) -> dict:
    skip = set(_SKIP_REDACT_KEYS)
    if skip_keys:
        skip.update(str(item) for item in skip_keys)
    findings: list = []
    counts: dict = {}
    changed = False

    def walk(node, node_path: str):
        nonlocal changed
        if isinstance(node, str):
            redacted, local_findings, local_counts = _redact_text_internal(node, node_path, replace=True)
            findings.extend(local_findings)
            for key, val in local_counts.items():
                counts[key] = counts.get(key, 0) + val
            if redacted != node:
                changed = True
            return redacted
        if isinstance(node, list):
            return [walk(item, f"{node_path}[{index}]") for index, item in enumerate(node)]
        if isinstance(node, tuple):
            return tuple(walk(item, f"{node_path}[{index}]") for index, item in enumerate(node))
        if isinstance(node, dict):
            result = {}
            for key, item in node.items():
                key_text = str(key)
                if key_text in skip or key_text.endswith(("_hash", "_sha256")):
                    result[key] = copy.deepcopy(item)
                    continue
                result[key] = walk(item, f"{node_path}.{key_text}")
            return result
        return node

    redacted_value = walk(value, path)
    return {
        "value": redacted_value,
        "changed": changed,
        "findings": findings,
        "counts": counts,
        "findings_count": sum(counts.values()),
    }


def scan_structure(value, *, path: str = "$", skip_keys=None) -> dict:
    skip = set(_SKIP_REDACT_KEYS)
    if skip_keys:
        skip.update(str(item) for item in skip_keys)
    findings: list = []
    counts: dict = {}

    def walk(node, node_path: str):
        if isinstance(node, str):
            _text, local_findings, local_counts = _redact_text_internal(node, node_path, replace=False)
            findings.extend(local_findings)
            for key, val in local_counts.items():
                counts[key] = counts.get(key, 0) + val
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{node_path}[{index}]")
        elif isinstance(node, tuple):
            for index, item in enumerate(node):
                walk(item, f"{node_path}[{index}]")
        elif isinstance(node, dict):
            for key, item in node.items():
                key_text = str(key)
                if key_text in skip or key_text.endswith(("_hash", "_sha256")):
                    continue
                walk(item, f"{node_path}.{key_text}")

    walk(value, path)
    return {
        "findings": findings,
        "counts": counts,
        "findings_count": sum(counts.values()),
    }


def merge_counts(*items: dict) -> dict:
    result: dict = {}
    for item in items:
        for key, value in (item or {}).items():
            result[key] = result.get(key, 0) + int(value or 0)
    return result


def build_redaction_report(
    mode: str,
    *,
    applied: bool,
    counts: dict,
    findings: list,
    snapshot_counts: dict | None = None,
    snapshot_findings: list | None = None,
    note: str | None = None,
) -> dict:
    total = sum(int(v or 0) for v in (counts or {}).values())
    snapshot_total = sum(int(v or 0) for v in (snapshot_counts or {}).values())
    if note is None:
        if applied:
            note = "对外导出脱敏副本：敏感信息已替换为占位符；本地数据库原始记录保持不变。"
        else:
            note = "本地原始记录副本：未脱敏，请勿直接发送到不可信设备。"
    return {
        "schema_version": REDACTION_SCHEMA,
        "mode": mode,
        "applied": bool(applied),
        "findings_count": total,
        "counts": counts or {},
        "findings": (findings or [])[:MAX_FINDINGS],
        "snapshot": {
            "scanned": bool(snapshot_counts is not None or snapshot_findings is not None),
            "findings_count": snapshot_total,
            "counts": snapshot_counts or {},
            "findings": (snapshot_findings or [])[:MAX_FINDINGS],
            "auto_modified": False,
            "note": "完整项目文件快照不改写源码；仅报告疑似敏感信息路径与规则，不包含原文。",
        },
        "local_raw_preserved": True,
        "note": note,
        "generated_at": now_iso(),
    }


# ===========================================================================
# Cross-process operation locks
# ===========================================================================

def _safe_lock_name(name: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "lock")).strip("._")
    return text[:120] or "lock"


_WIN_KERNEL32 = None


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            global _WIN_KERNEL32
            if _WIN_KERNEL32 is None:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
                kernel32.OpenProcess.restype = wintypes.HANDLE
                kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                kernel32.GetExitCodeProcess.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                _WIN_KERNEL32 = kernel32
            kernel32 = _WIN_KERNEL32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    # STILL_ACTIVE (259): an exited process object kept alive by
                    # another handle must be treated as dead.
                    return int(exit_code.value) == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _lock_path(runtime: Path, name: str) -> Path:
    return Path(runtime).expanduser() / "locks" / f"{_safe_lock_name(name)}.lock"


def list_locks(runtime) -> list[dict]:
    lock_dir = Path(runtime).expanduser() / "locks"
    items = []
    if not lock_dir.is_dir():
        return items
    for path in sorted(lock_dir.glob("*.lock")):
        info = _read_json(path, {}) or {}
        pid = info.get("pid")
        alive = _pid_alive(pid) if pid is not None else False
        try:
            age = max(0.0, time.time() - path.stat().st_mtime)
        except OSError:
            age = 0.0
        items.append(
            {
                "name": info.get("name") or path.stem,
                "lock_path": str(path),
                "pid": pid,
                "alive": alive,
                "stale": not alive,
                "age_seconds": round(age, 3),
                "acquired_at": info.get("acquired_at"),
                "metadata": info.get("metadata") or {},
            }
        )
    return items


@contextmanager
def operation_lock(
    runtime,
    name: str,
    *,
    timeout: float = 0.0,
    stale_after: float = DEFAULT_LOCK_STALE_SECONDS,
    metadata: dict | None = None,
):
    runtime_path = Path(runtime).expanduser()
    path = _lock_path(runtime_path, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    deadline = time.monotonic() + max(0.0, float(timeout or 0))
    payload = {
        "schema_version": RELIABILITY_SCHEMA,
        "name": name,
        "token": token,
        "pid": os.getpid(),
        "thread": threading.get_ident(),
        "acquired_at": now_iso(),
        "metadata": metadata or {},
    }
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            break
        except FileExistsError:
            info = _read_json(path, {}) or {}
            owner_pid = info.get("pid")
            try:
                age = max(0.0, time.time() - path.stat().st_mtime)
            except OSError:
                age = 0.0
            stale = False
            if owner_pid is None:
                stale = age > min(stale_after, 30.0)
            elif not _pid_alive(owner_pid):
                stale = True
            elif age > stale_after and owner_pid != os.getpid():
                stale = True
            if stale:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise ReliabilityError(
                    "operation_locked",
                    "另一个恢复/迁移任务正在执行，请等待完成或先恢复中断操作。",
                    {
                        "lock": name,
                        "lock_path": str(path),
                        "owner": info,
                        "retryable": True,
                    },
                )
            time.sleep(0.05)
    try:
        yield {"name": name, "lock_path": str(path), "owner": payload}
    finally:
        info = _read_json(path, {}) or {}
        if info.get("token") == token:
            try:
                path.unlink()
            except OSError:
                pass


# ===========================================================================
# Operation journal & interrupted-operation recovery
# ===========================================================================

def _operations_dir(runtime: Path) -> Path:
    return Path(runtime).expanduser() / "operations"


def start_operation(
    runtime,
    kind: str,
    *,
    target: str | None = None,
    staging: str | None = None,
    meta: dict | None = None,
    operation_id: str | None = None,
) -> Path:
    op_id = operation_id or ("op_" + uuid.uuid4().hex[:12])
    path = _operations_dir(Path(runtime)) / f"{op_id}.json"
    payload = {
        "schema_version": OPERATION_SCHEMA,
        "operation_id": op_id,
        "kind": kind,
        "status": "running",
        "pid": os.getpid(),
        "thread": threading.get_ident(),
        "stage": "started",
        "target": target,
        "staging": staging,
        "meta": meta or {},
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "heartbeat_at": now_iso(),
        "result": None,
        "error": None,
        "recovered_at": None,
        "quarantined_to": None,
    }
    _atomic_write_json(path, payload)
    return path


def update_operation(path, *, stage: str | None = None, status: str | None = None, detail: dict | None = None) -> dict:
    path = Path(path)
    payload = _read_json(path, {}) or {}
    payload["updated_at"] = now_iso()
    payload["heartbeat_at"] = now_iso()
    if stage is not None:
        payload["stage"] = stage
    if status is not None:
        payload["status"] = status
    if detail:
        payload.setdefault("meta", {}).update(detail)
    _atomic_write_json(path, payload)
    return payload


def finish_operation(path, status: str, *, result: dict | None = None, error: dict | None = None) -> dict:
    path = Path(path)
    payload = _read_json(path, {}) or {}
    payload["status"] = status
    payload["stage"] = "completed" if status == "completed" else status
    payload["updated_at"] = now_iso()
    payload["heartbeat_at"] = now_iso()
    payload["finished_at"] = now_iso()
    if result is not None:
        payload["result"] = result
    if error is not None:
        payload["error"] = error
    _atomic_write_json(path, payload)
    return payload


def list_operations(runtime, *, limit: int = 100) -> list[dict]:
    op_dir = _operations_dir(Path(runtime))
    if not op_dir.is_dir():
        return []
    entries = []
    for path in op_dir.glob("*.json"):
        payload = _read_json(path, None)
        if not isinstance(payload, dict):
            continue
        payload["_path"] = str(path)
        entries.append(payload)
    entries.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return entries[: max(1, int(limit))]


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (ValueError, OSError):
        return False


def _pid_is_current(pid) -> bool:
    return _pid_alive(pid)


def recover_interrupted_operations(runtime, *, cleanup: bool = True) -> dict:
    runtime_path = Path(runtime).expanduser()
    interrupted: list[dict] = []
    active: list[dict] = []
    quarantined: list[dict] = []
    operations = list_operations(runtime_path, limit=500)
    for entry in operations:
        if entry.get("status") != "running":
            continue
        pid = entry.get("pid")
        if pid is not None and str(pid) != str(os.getpid()) and _pid_is_current(pid):
            active.append(entry)
            continue
        if pid is not None and str(pid) == str(os.getpid()):
            # A running operation from this live process is still active.
            active.append(entry)
            continue
        op_id = entry.get("operation_id") or Path(entry.get("_path")).stem
        staging_raw = entry.get("staging")
        staged_to = None
        if cleanup and staging_raw:
            staging_path = Path(str(staging_raw))
            allowed_roots = (
                runtime_path / "restores",
                runtime_path / "imports",
                runtime_path / "operations",
                runtime_path / "packages",
            )
            if any(_within(staging_path, root) for root in allowed_roots) and staging_path.exists():
                quarantine_root = runtime_path / "recovery-quarantine" / op_id
                try:
                    quarantine_root.mkdir(parents=True, exist_ok=True)
                    target = quarantine_root / staging_path.name
                    if target.exists():
                        shutil.rmtree(target, ignore_errors=True) if target.is_dir() else target.unlink(missing_ok=True)
                    shutil.move(str(staging_path), str(target))
                    staged_to = str(target.resolve())
                    quarantined.append(
                        {
                            "operation_id": op_id,
                            "kind": entry.get("kind"),
                            "from": str(staging_path),
                            "to": staged_to,
                        }
                    )
                except OSError:
                    staged_to = None
        meta = entry.get("meta") or {}
        source_repo = meta.get("source_repo")
        prune = None
        if cleanup and source_repo and Path(str(source_repo)).is_dir():
            try:
                import subprocess

                cp = subprocess.run(
                    ["git", "-C", str(source_repo), "worktree", "prune"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    encoding="utf-8",
                    errors="replace",
                )
                prune = {"repo": str(source_repo), "exit_code": cp.returncode}
            except Exception as exc:  # noqa: BLE001
                prune = {"repo": str(source_repo), "error": type(exc).__name__}
        entry.update(
            {
                "status": "interrupted",
                "stage": "recovered_interrupted",
                "recovered_at": now_iso(),
                "quarantined_to": staged_to,
                "error": {
                    "code": "process_interrupted",
                    "message": "检测到上次进程异常退出时未完成的迁移/恢复操作，已标记中断并隔离未完成暂存目录；已完成的工作与源码未受影响。",
                },
                "recovery": {
                    "action": "quarantined_partial_staging" if staged_to else "marked_interrupted",
                    "would_cleanup": bool(staging_raw),
                    "source_repo_prune": prune,
                    "suggestion": "重新执行恢复/导入即可；已完成的会话或交接工作不会被覆盖。",
                },
            }
        )
        path = entry.get("_path")
        if path:
            try:
                _atomic_write_json(Path(path), {k: v for k, v in entry.items() if k != "_path"})
            except OSError:
                pass
        interrupted.append(entry)
    stale_locks = []
    for lock in list_locks(runtime_path):
        if lock.get("stale"):
            stale_locks.append(
                {
                    "name": lock.get("name"),
                    "lock_path": lock.get("lock_path"),
                    "pid": lock.get("pid"),
                    "alive": lock.get("alive"),
                }
            )
            try:
                Path(lock["lock_path"]).unlink()
            except OSError:
                pass
    report = {
        "schema_version": RELIABILITY_SCHEMA,
        "checked_at": now_iso(),
        "runtime": str(runtime_path.resolve()),
        "interrupted_count": len(interrupted),
        "active_count": len(active),
        "interrupted": interrupted,
        "active": active,
        "quarantined": quarantined,
        "stale_locks_removed": stale_locks,
        "recovered": len(interrupted),
        "suggestions": [
            "中断操作未完成的工作已隔离，未覆盖已有项目源码或已完成的接手工作。",
            "重新执行恢复/导入时，重复保护会跳过已完成内容并补齐剩余部分。",
        ],
        "cleanup_performed": bool(cleanup),
    }
    report_dir = runtime_path / "recovery"
    report_dir.mkdir(parents=True, exist_ok=True)
    report_path = report_dir / f"recovery-{_stamp()}-{uuid.uuid4().hex[:4]}.json"
    _atomic_write_json(report_path, report)
    report["report_path"] = str(report_path.resolve())
    return report


# ===========================================================================
# Package import / restore ledger
# ===========================================================================

def _ledger_path(runtime: Path) -> Path:
    return Path(runtime).expanduser() / "import-ledger.json"


def _empty_ledger() -> dict:
    return {
        "schema_version": LEDGER_SCHEMA,
        "updated_at": None,
        "packages": {},
        "identities": {},
    }


def load_import_ledger(runtime) -> dict:
    ledger = _read_json(_ledger_path(Path(runtime)), None)
    if not isinstance(ledger, dict):
        return _empty_ledger()
    ledger.setdefault("packages", {})
    ledger.setdefault("identities", {})
    return ledger


def _entry_summary(entry: dict | None, *, before_import_count: int | None = None, before_restore_count: int | None = None) -> dict:
    entry = entry or {}
    imports = entry.get("imports") or []
    restores = entry.get("restores") or []
    successes = [item for item in restores if item.get("status") == "success"]
    return {
        "seen": bool(entry.get("seen_count")),
        "seen_count": int(entry.get("seen_count") or 0),
        "import_count": int(before_import_count if before_import_count is not None else len(imports)),
        "restore_count": int(before_restore_count if before_restore_count is not None else len(restores)),
        "successful_restore_count": len(successes),
        "last_import_at": entry.get("last_import_at"),
        "last_restore": entry.get("last_restore"),
        "last_upload": entry.get("last_upload"),
        "identity_conflict": False,
    }


def inspect_ledger(runtime, package_sha256: str, package_id: str | None = None) -> dict:
    ledger = load_import_ledger(runtime)
    entry = (ledger.get("packages") or {}).get(package_sha256)
    summary = _entry_summary(entry)
    identities = ledger.get("identities") or {}
    mapped = identities.get(str(package_id)) if package_id else None
    summary["identity_conflict"] = bool(mapped and mapped != package_sha256)
    if summary["identity_conflict"]:
        summary["conflicting_sha256"] = mapped
    summary["package_id"] = package_id
    summary["package_sha256"] = package_sha256
    return summary


def find_uploaded_package(runtime, package_sha256: str) -> dict | None:
    ledger = load_import_ledger(runtime)
    entry = (ledger.get("packages") or {}).get(package_sha256) or {}
    upload = entry.get("last_upload") or {}
    staged = upload.get("staged_path")
    if staged and Path(staged).is_file():
        return upload
    for item in reversed(entry.get("imports") or []):
        if item.get("event") == "upload" and item.get("staged_path") and Path(item["staged_path"]).is_file():
            return item
    return None


def record_package_event(
    runtime,
    *,
    package_sha256: str,
    package_id: str | None,
    event: str,
    path: str | None = None,
    filename: str | None = None,
    staged_path: str | None = None,
) -> dict:
    with operation_lock(runtime, "import-ledger", timeout=10.0):
        ledger = load_import_ledger(runtime)
        packages = ledger.setdefault("packages", {})
        identities = ledger.setdefault("identities", {})
        entry = packages.setdefault(
            package_sha256,
            {
                "package_sha256": package_sha256,
                "package_id": package_id,
                "first_seen_at": now_iso(),
                "seen_count": 0,
                "imports": [],
                "restores": [],
                "last_upload": None,
                "last_restore": None,
            },
        )
        before = _entry_summary(entry)
        conflict = False
        if package_id:
            mapped = identities.get(str(package_id))
            if mapped and mapped != package_sha256:
                conflict = True
            elif not mapped:
                identities[str(package_id)] = package_sha256
            entry["package_id"] = package_id
        now = now_iso()
        entry["seen_count"] = int(entry.get("seen_count") or 0) + 1
        entry["last_seen_at"] = now
        record = {
            "at": now,
            "event": event,
            "package_id": package_id,
            "filename": filename,
            "path": path,
            "staged_path": staged_path,
        }
        if event in ("inspect", "upload"):
            imports = entry.setdefault("imports", [])
            imports.append(record)
            entry["imports"] = imports[-50:]
            entry["last_import_at"] = now
            if event == "upload":
                entry["last_upload"] = record
        elif event in ("restore_success", "restore_failed"):
            restores = entry.setdefault("restores", [])
            restores.append(record)
            entry["restores"] = restores[-50:]
            if event == "restore_success":
                entry["last_restore"] = record
        entry["updated_at"] = now
        ledger["updated_at"] = now
        _atomic_write_json(_ledger_path(Path(runtime)), ledger)
        before["identity_conflict"] = conflict
        if conflict:
            before["conflicting_sha256"] = identities.get(str(package_id))
        before["duplicate_import"] = bool(before["seen"])
        before["duplicate_restore"] = bool(before["successful_restore_count"])
        before["package_id"] = package_id
        before["package_sha256"] = package_sha256
        before["event"] = event
        return before


def record_restore_result(
    runtime,
    *,
    package_sha256: str,
    package_id: str | None,
    status: str,
    restore_id: str | None = None,
    destination_key: str | None = None,
    result_path: str | None = None,
    workspace: str | None = None,
    scope: str | None = None,
) -> dict:
    summary = record_package_event(
        runtime,
        package_sha256=package_sha256,
        package_id=package_id,
        event="restore_success" if status == "success" else "restore_failed",
        path=result_path,
        filename=restore_id,
        staged_path=workspace,
    )
    _store_restore_detail(
        runtime,
        package_sha256=package_sha256,
        package_id=package_id,
        status=status,
        restore_id=restore_id,
        destination_key=destination_key,
        result_path=result_path,
        workspace=workspace,
        scope=scope,
    )
    return summary


def _store_restore_detail(
    runtime,
    *,
    package_sha256: str,
    package_id: str | None,
    status: str,
    restore_id: str | None,
    destination_key: str | None,
    result_path: str | None,
    workspace: str | None,
    scope: str | None,
) -> None:
    """Persist destination details on the last restore record (same ledger entry)."""
    try:
        with operation_lock(runtime, "import-ledger", timeout=10.0):
            ledger = load_import_ledger(runtime)
            entry = (ledger.get("packages") or {}).get(package_sha256)
            if not entry:
                return
            restores = entry.get("restores") or []
            detail = {
                "at": now_iso(),
                "event": "restore_success" if status == "success" else "restore_failed",
                "status": status,
                "restore_id": restore_id,
                "destination_key": destination_key,
                "result_path": result_path,
                "workspace": workspace,
                "scope": scope,
                "package_id": package_id,
            }
            if restores and restores[-1].get("filename") == restore_id:
                restores[-1] = {**restores[-1], **detail}
            else:
                restores.append(detail)
            entry["restores"] = restores[-50:]
            if status == "success":
                entry["last_restore"] = detail
            ledger["updated_at"] = now_iso()
            _atomic_write_json(_ledger_path(Path(runtime)), ledger)
    except Exception:  # noqa: BLE001 - detail enrichment must not break restore history
        pass


def find_duplicate_restore(runtime, package_sha256: str, destination_key: str | None) -> dict | None:
    ledger = load_import_ledger(runtime)
    entry = (ledger.get("packages") or {}).get(package_sha256) or {}
    for item in reversed(entry.get("restores") or []):
        if item.get("status") != "success" and item.get("event") != "restore_success":
            continue
        if destination_key and item.get("destination_key") and item.get("destination_key") == destination_key:
            return {
                "restore_id": item.get("restore_id"),
                "destination_key": item.get("destination_key"),
                "result_path": item.get("result_path"),
                "workspace": item.get("workspace"),
                "scope": item.get("scope"),
                "at": item.get("at"),
            }
    return None


# ===========================================================================
# Configuration backup & rollback
# ===========================================================================

def _config_backup_dir(runtime: Path) -> Path:
    return Path(runtime).expanduser() / "config-backups"


def _read_capture_state(db_path: Path) -> dict:
    path = Path(db_path)
    state = {
        "db_path": str(path.resolve()) if path.is_absolute() or path.exists() else str(path),
        "db_exists": path.is_file(),
        "schema_version": None,
        "capture_value": None,
        "capture_raw_json": None,
        "sources": [],
    }
    if not path.is_file():
        return state
    con = None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "schema_migrations" in tables:
            row = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            state["schema_version"] = int(row[0] or 0) if row else 0
        else:
            row = con.execute("PRAGMA user_version").fetchone()
            state["schema_version"] = int(row[0] or 0) if row else 0
        if "settings" in tables:
            row = con.execute("SELECT value_json FROM settings WHERE key='capture'").fetchone()
            if row is not None:
                state["capture_raw_json"] = row[0]
                try:
                    state["capture_value"] = json.loads(row[0])
                except ValueError:
                    state["capture_value"] = None
        if "sources" in tables:
            rows = con.execute(
                "SELECT id, label, kind, enabled, capture_paused, config_json FROM sources ORDER BY id"
            ).fetchall()
            state["sources"] = [
                {
                    "id": row["id"],
                    "label": row["label"],
                    "kind": row["kind"],
                    "enabled": int(row["enabled"]),
                    "capture_paused": int(row["capture_paused"]),
                    "config_json": row["config_json"],
                }
                for row in rows
            ]
    except sqlite3.Error:
        state["unreadable"] = True
    finally:
        if con is not None:
            con.close()
    return state


def _normalize_backup_files(files) -> list[Path]:
    result = []
    seen = set()
    for raw in files or []:
        if raw in (None, ""):
            continue
        path = Path(str(raw)).expanduser()
        if not path.is_absolute():
            path = path.resolve()
        key = str(path).lower() if os.name == "nt" else str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def _fingerprint_state(capture_state: dict, files_meta: list[dict]) -> str:
    canonical = {
        "capture_value": capture_state.get("capture_value"),
        "sources": capture_state.get("sources") or [],
        "files": [
            {"path": item["path"], "exists": bool(item["exists"]), "sha256": item.get("sha256")}
            for item in files_meta
        ],
    }
    return sha256_text(json.dumps(canonical, ensure_ascii=False, sort_keys=True))


def _collect_file_meta(paths: list[Path]) -> list[dict]:
    meta = []
    for path in paths:
        if path.exists() and not path.is_file():
            raise ReliabilityError(
                "config_path_invalid",
                "配置备份只支持文件路径。",
                {"path": str(path)},
            )
        if path.is_file():
            data = path.read_bytes()
            meta.append(
                {
                    "path": str(path),
                    "exists": True,
                    "sha256": sha256_bytes(data),
                    "size_bytes": len(data),
                    "_data": data,
                }
            )
        else:
            meta.append(
                {"path": str(path), "exists": False, "sha256": None, "size_bytes": 0, "_data": None}
            )
    return meta


def list_config_backups(runtime, *, limit: int = 50) -> list[dict]:
    base = _config_backup_dir(Path(runtime))
    items = []
    if not base.is_dir():
        return items
    for path in base.glob("cfg_*/manifest.json"):
        manifest = _read_json(path, None)
        if not isinstance(manifest, dict):
            continue
        items.append(
            {
                "backup_id": manifest.get("backup_id"),
                "label": manifest.get("label"),
                "reason": manifest.get("reason"),
                "auto": bool(manifest.get("auto")),
                "created_at": manifest.get("created_at"),
                "file_count": len(manifest.get("files") or []),
                "files": [item.get("path") for item in manifest.get("files") or []],
                "source_count": len((manifest.get("capture_state") or {}).get("sources") or []),
                "fingerprint": manifest.get("fingerprint"),
                "manifest_path": str(path),
            }
        )
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items[: max(1, int(limit))]


def _latest_backup_manifest(runtime: Path) -> dict | None:
    base = _config_backup_dir(runtime)
    manifests = []
    if not base.is_dir():
        return None
    for path in base.glob("cfg_*/manifest.json"):
        manifest = _read_json(path, None)
        if isinstance(manifest, dict):
            manifests.append(manifest)
    if not manifests:
        return None
    manifests.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("backup_id") or "")))
    return manifests[-1]


def create_config_backup(
    db_path,
    runtime,
    *,
    files=None,
    label: str = "",
    reason: str = "manual",
    auto: bool = False,
) -> dict:
    runtime_path = Path(runtime).expanduser()
    with operation_lock(runtime_path, "config-backup", timeout=10.0):
        paths = _normalize_backup_files(files)
        capture_state = _read_capture_state(Path(db_path))
        meta = _collect_file_meta(paths)
        fingerprint = _fingerprint_state(capture_state, meta)
        latest = _latest_backup_manifest(runtime_path)
        if (
            latest is not None
            and latest.get("fingerprint") == fingerprint
            and [item.get("path") for item in latest.get("files") or []]
            == [item["path"] for item in meta]
        ):
            return {
                "backup_id": latest.get("backup_id"),
                "reused": True,
                "unchanged": True,
                "fingerprint": fingerprint,
                "backup": latest,
                "label": latest.get("label"),
            }
        backup_id = "cfg_" + _stamp().replace("-", "") + "_" + uuid.uuid4().hex[:6]
        target_dir = _config_backup_dir(runtime_path) / backup_id
        target_dir.mkdir(parents=True, exist_ok=False)
        stored_files = []
        for index, item in enumerate(meta):
            entry = {k: v for k, v in item.items() if k != "_data"}
            if item.get("exists"):
                blob_rel = f"files/{index}.blob"
                blob_path = target_dir / blob_rel
                blob_path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(blob_path, item["_data"])
                entry["blob"] = blob_rel
            stored_files.append(entry)
        manifest = {
            "schema_version": CONFIG_BACKUP_SCHEMA,
            "backup_id": backup_id,
            "label": label or "配置备份",
            "reason": reason,
            "auto": bool(auto),
            "created_at": now_iso(),
            "fingerprint": fingerprint,
            "db_path": capture_state.get("db_path"),
            "capture_state": capture_state,
            "files": stored_files,
        }
        _atomic_write_json(target_dir / "manifest.json", manifest)
        return {
            "backup_id": backup_id,
            "reused": False,
            "unchanged": False,
            "fingerprint": fingerprint,
            "backup": manifest,
            "label": manifest["label"],
            "manifest_path": str((target_dir / "manifest.json").resolve()),
        }


def _apply_capture_state(db_path: Path, capture_state: dict) -> dict:
    import unified_store as us

    capture_raw_json = capture_state.get("capture_raw_json")
    sources = capture_state.get("sources") or []
    if capture_raw_json is None and not sources:
        return {"db_updated": False}
    path = Path(db_path)
    if not path.is_file():
        us.ensure_schema(path)
    applied_sources = 0

    def _write(con):
        nonlocal applied_sources
        now = now_iso()
        if capture_raw_json is not None:
            con.execute(
                "INSERT INTO settings(key, value_json, updated_at) VALUES ('capture', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (capture_raw_json, now),
            )
        for item in sources:
            con.execute(
                "INSERT INTO sources(id, label, kind, enabled, capture_paused, config_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET label=excluded.label, kind=excluded.kind, "
                "enabled=excluded.enabled, capture_paused=excluded.capture_paused, "
                "config_json=excluded.config_json, updated_at=excluded.updated_at",
                (
                    item.get("id"),
                    item.get("label") or item.get("id"),
                    item.get("kind") or item.get("id"),
                    int(item.get("enabled") or 0),
                    int(item.get("capture_paused") or 0),
                    item.get("config_json") or "{}",
                    now,
                ),
            )
            applied_sources += 1

    us.run_write(path, _write, ensure=True)
    policy_sync = None
    try:
        policy_sync = us.sync_trae_policy(path)
    except Exception as exc:  # noqa: BLE001
        policy_sync = {"error": type(exc).__name__}
    return {"db_updated": True, "sources_restored": applied_sources, "policy_sync": policy_sync}


def _append_rollback_log(runtime: Path, entry: dict) -> str:
    log_path = _config_backup_dir(runtime) / "rollback-log.json"
    log = _read_json(log_path, None)
    if not isinstance(log, list):
        log = []
    log.append(entry)
    _atomic_write_json(log_path, log[-100:])
    return str(log_path.resolve())


def rollback_config_backup(backup_id: str, runtime, *, db_path=None) -> dict:
    runtime_path = Path(runtime).expanduser()
    backup_id = str(backup_id or "").strip()
    if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
        raise ReliabilityError("bad_backup_id", "配置备份 ID 不合法。", {"backup_id": backup_id})
    manifest_path = _config_backup_dir(runtime_path) / backup_id / "manifest.json"
    manifest = _read_json(manifest_path, None)
    if not isinstance(manifest, dict):
        raise ReliabilityError("config_backup_not_found", "找不到配置备份。", {"backup_id": backup_id})
    with operation_lock(runtime_path, "config-rollback", timeout=10.0):
        # Verify every stored blob before touching any live configuration.
        blobs: dict[str, bytes] = {}
        for entry in manifest.get("files") or []:
            if not entry.get("exists"):
                continue
            blob_rel = entry.get("blob")
            blob_path = manifest_path.parent / str(blob_rel or "")
            if not blob_rel or not blob_path.is_file():
                raise ReliabilityError(
                    "config_backup_corrupt",
                    "配置备份缺少内容文件，拒绝回滚。",
                    {"backup_id": backup_id, "path": entry.get("path")},
                )
            data = blob_path.read_bytes()
            if sha256_bytes(data) != entry.get("sha256"):
                raise ReliabilityError(
                    "config_backup_corrupt",
                    "配置备份内容校验失败，拒绝回滚。",
                    {"backup_id": backup_id, "path": entry.get("path")},
                )
            blobs[str(entry.get("path"))] = data
        paths = [Path(str(entry.get("path"))) for entry in manifest.get("files") or []]
        capture_state = manifest.get("capture_state") or {}
        target_db = Path(db_path or capture_state.get("db_path") or "").expanduser()
        target_db_state = _read_capture_state(target_db) if str(target_db) and str(target_db) not in ("", ".") else capture_state
        current_meta = _collect_file_meta(paths)
        current_fingerprint = _fingerprint_state(target_db_state, current_meta)
        if current_fingerprint == manifest.get("fingerprint"):
            return {
                "ok": True,
                "backup_id": backup_id,
                "changed": False,
                "unchanged": True,
                "verified": True,
                "pre_rollback_backup_id": None,
                "fingerprint": current_fingerprint,
                "files": [str(item["path"]) for item in current_meta],
                "label": manifest.get("label"),
            }
        pre = create_config_backup(
            target_db,
            runtime_path,
            files=paths,
            label="回滚前自动备份",
            reason="pre_rollback",
            auto=True,
        )
        db_result = {"db_updated": False}
        if capture_state.get("db_exists") or capture_state.get("capture_raw_json") is not None or capture_state.get("sources"):
            if str(target_db) and str(target_db) not in ("", "."):
                db_result = _apply_capture_state(target_db, capture_state)
        restored_files = []
        for entry in manifest.get("files") or []:
            path = Path(str(entry.get("path")))
            if entry.get("exists"):
                data = blobs[str(entry.get("path"))]
                _atomic_write_bytes(path, data)
                restored_files.append({"path": str(path), "action": "restored", "sha256": entry.get("sha256")})
            else:
                action = "absent"
                if path.is_file():
                    try:
                        path.unlink()
                        action = "removed"
                    except OSError as exc:
                        raise ReliabilityError(
                            "config_rollback_file_failed",
                            f"无法移除回滚后本应不存在的配置文件: {path}",
                            {"path": str(path), "error": str(exc)},
                        ) from exc
                restored_files.append({"path": str(path), "action": action, "sha256": None})
        after_state = _read_capture_state(target_db) if str(target_db) and str(target_db) not in ("", ".") else {}
        after_meta = _collect_file_meta(paths)
        after_fingerprint = _fingerprint_state(after_state, after_meta)
        verified = after_fingerprint == manifest.get("fingerprint")
        result = {
            "ok": bool(verified),
            "backup_id": backup_id,
            "label": manifest.get("label"),
            "changed": True,
            "unchanged": False,
            "verified": bool(verified),
            "pre_rollback_backup_id": pre.get("backup_id"),
            "pre_rollback_reused": bool(pre.get("reused")),
            "fingerprint": after_fingerprint,
            "expected_fingerprint": manifest.get("fingerprint"),
            "db_path": str(target_db) if str(target_db) not in ("", ".") else None,
            "db": db_result,
            "files": restored_files,
            "rolled_back_at": now_iso(),
        }
        result["log_path"] = _append_rollback_log(
            runtime_path,
            {
                "at": result["rolled_back_at"],
                "backup_id": backup_id,
                "changed": True,
                "verified": bool(verified),
                "pre_rollback_backup_id": result["pre_rollback_backup_id"],
                "db_path": result["db_path"],
                "files": restored_files,
            },
        )
        if not verified:
            raise ReliabilityError(
                "config_rollback_verify_failed",
                "配置回滚后复核与备份指纹不一致。",
                {
                    "backup_id": backup_id,
                    "expected_fingerprint": manifest.get("fingerprint"),
                    "actual_fingerprint": after_fingerprint,
                    "pre_rollback_backup_id": pre.get("backup_id"),
                },
            )
        return result


# ===========================================================================
# CLI (optional local maintenance helper)
# ===========================================================================


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AgentTransfer 可靠性与安全维护工具")
    sub = parser.add_subparsers(dest="command", required=True)
    p_status = sub.add_parser("status")
    p_status.add_argument("--runtime", required=True)
    p_backup = sub.add_parser("config-backup")
    p_backup.add_argument("--db", required=True)
    p_backup.add_argument("--runtime", required=True)
    p_backup.add_argument("--file", action="append", default=[])
    p_backup.add_argument("--label", default="")
    p_rollback = sub.add_parser("config-rollback")
    p_rollback.add_argument("--runtime", required=True)
    p_rollback.add_argument("--backup", required=True)
    p_rollback.add_argument("--db", default=None)
    p_recover = sub.add_parser("recover")
    p_recover.add_argument("--runtime", required=True)
    p_redact = sub.add_parser("redact")
    p_redact.add_argument("--text", required=True)
    args = parser.parse_args(argv)
    if args.command == "status":
        output = {
            "locks": list_locks(args.runtime),
            "operations": list_operations(args.runtime),
            "config_backups": list_config_backups(args.runtime),
            "interrupted": [
                item for item in list_operations(args.runtime) if item.get("status") == "running"
                and not _pid_is_current(item.get("pid"))
            ],
        }
    elif args.command == "config-backup":
        output = create_config_backup(args.db, args.runtime, files=args.file, label=args.label)
    elif args.command == "config-rollback":
        output = rollback_config_backup(args.backup, args.runtime, db_path=args.db)
    elif args.command == "recover":
        output = recover_interrupted_operations(args.runtime)
    else:
        output = redact_text(args.text)
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
