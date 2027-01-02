"""Phase 22: desktop console backend over the Phase 21 unified data layer.

Provides the APIs used by the refreshed desktop shell (``app/host/console.*``):

- overview / projects / project detail
- sessions / messages / full-text search
- tool connection state, live source testing and capture controls
- background jobs with real progress, cancellation, retry and error reasons
- multi-session context bundle export / import
- persisted migration records (``transfers``) plus legacy host activity

All values come from the local database, real source detection or actual
export/import files. Nothing here fabricates demo sessions or metrics.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from pathlib import Path

import dev_memory as dm
import file_association as fa
import passport_common as pc
import portable_handoff as ph
import reliability as rel
import source_adapters as adapters
import switch_engine as sw
import trae_hooks as th
import unified_data as ud
import unified_store as us

def _uri_to_local_path(uri: str) -> Path | None:
    text = str(uri or "").strip()
    if not text.lower().startswith("file:"):
        return None
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return None
    raw = urllib.parse.unquote(parsed.path or "")
    if not raw:
        return None
    if os.name == "nt":
        if parsed.netloc:
            raw = f"//{parsed.netloc}{raw}"
        elif raw.startswith("/") and len(raw) >= 3 and raw[2] == ":":
            raw = raw[1:]
        raw = raw.replace("/", "\\")
    return Path(raw)


BUNDLE_SCHEMA_VERSION = "agenttransfer.sessions.v1"
IMPORTED_SOURCE = "imported"
SOURCE_LABEL_EXTRA = {IMPORTED_SOURCE: "导入的会话"}
SOURCE_ORDER = tuple(us.SOURCE_ORDER)
FIVE_SOURCE_ORDER = tuple(us.FIVE_SOURCE_ORDER)
ACTIVE_JOB_STATUSES = ("queued", "running")
TERMINAL_JOB_STATUSES = ("succeeded", "failed", "cancelled")
MAX_JOB_LOG_LINES = 200

STATE_LABELS = {
    "disabled": "已停用",
    "paused": "已暂停",
    "error": "连接异常",
    "not_connected": "未连接",
    "incomplete": "数据不完整",
    "empty": "未发现会话",
    "ready": "已检测到，等待扫描",
    "recording": "正常记录中",
    "configured_unverified": "已配置，等待验证",
    "unavailable": "当前不可用",
    "unknown": "未检测",
}

ACTIVITY_ACTIONS = {
    "send/export": "导出旧格式交接包",
    "receive/apply": "确认并恢复仓库",
    "passport/detach-start": "生成 Agent Passport",
    "passport/attach": "接上 Agent",
    "unified/export-sessions": "导出会话上下文包",
    "unified/import-sessions": "导入会话上下文包",
    "unified/scan": "扫描来源会话",
    "unified/switch-run": "跨工具一键切换",
    "unified/portable-create": "生成通用交接包",
    "unified/portable-restore": "跨设备恢复交接包",
    "portable/upload": "拖拽导入通用交接包",
}


class ConsoleError(RuntimeError):
    """Structured error surfaced to the desktop console UI."""

    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


class JobCancelled(RuntimeError):
    """Raised inside a job runner when the user cancels the task."""


def now_iso() -> str:
    return us.now_iso()


def resolve_data_db(explicit=None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("AGENTTRANSFER_DATA_DB")
    if env:
        return Path(env).expanduser()
    return us.default_db_path()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _loads(value, default):
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value) if value else default
    except ValueError:
        return default
    return parsed if isinstance(parsed, type(default)) else default


def _error_dict(exc: BaseException) -> dict:
    return {
        "type": type(exc).__name__,
        "message": str(exc)[:500] or type(exc).__name__,
        "detail": "".join(traceback.format_exception_only(type(exc), exc)).strip()[:1000],
    }


def _safe_limit(value, default: int = 100, maximum: int = 2000) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(maximum, number))


class JobContext:
    """Mutable context handed to a background job runner."""

    def __init__(self, service: "ConsoleService", job_id: str, cancel_event: threading.Event):
        self._service = service
        self.job_id = job_id
        self.cancel_event = cancel_event

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelled("用户取消了任务")

    def update(
        self,
        *,
        stage: str | None = None,
        message: str | None = None,
        current=None,
        total=None,
        percent=None,
        log: str | None = None,
        level: str = "info",
    ) -> None:
        self._service._update_job(
            self.job_id,
            stage=stage,
            message=message,
            current=current,
            total=total,
            percent=percent,
            log=log,
            level=level,
        )

    def log(self, message: str, *, level: str = "info", stage: str | None = None) -> None:
        self._service._update_job(self.job_id, stage=stage, log=message, level=level)


class ConsoleService:
    """Thread-safe facade used by ``agenttransfer_host.Api``."""

    def __init__(self, db_path, runtime, source_paths: dict | None = None) -> None:
        self.db = resolve_data_db(db_path)
        self.runtime = Path(runtime)
        self.source_paths = dict(source_paths or {})
        self.log_path = self.runtime / "logs" / "host.jsonl"
        self._schema_lock = threading.RLock()
        self._schema_ready = False
        self._hooks_sync_lock = threading.RLock()
        self._hooks_synced = False
        self._jobs_lock = threading.RLock()
        self._jobs: dict[str, dict] = {}
        self._job_order: list[str] = []

    # ------------------------------------------------------------------
    # schema + helpers
    # ------------------------------------------------------------------
    def _ensure(self) -> None:
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            try:
                us.ensure_schema(self.db)
            except us.SchemaVersionError as exc:
                raise ConsoleError(
                    "database_schema_unsupported",
                    f"统一数据库 schema 版本不受当前程序支持，已拒绝写入以保护数据：{exc}",
                    json.dumps(
                        {
                            "health": us.database_health(self.db, runtime=self.runtime),
                            "suggestion": "使用匹配版本程序或从备份恢复；不要手工修改数据库版本。",
                        },
                        ensure_ascii=False,
                    ),
                ) from exc
            except (us.DataLayerError, sqlite3.Error) as exc:
                health = us.database_health(self.db, runtime=self.runtime)
                info = us.classify_database_error(exc)
                raise ConsoleError(
                    "database_unavailable",
                    f"统一数据库不可用（{info['label']}）：{info['message']} 恢复建议：{info['suggestion']}",
                    json.dumps(
                        {
                            "kind": info["kind"],
                            "raw": str(exc),
                            "health": health,
                            "suggestion": info["suggestion"],
                        },
                        ensure_ascii=False,
                    ),
                ) from exc
            self._schema_ready = True

    def _auto_config_backup(self, label: str) -> str | None:
        """Best-effort automatic config snapshot before changing settings."""
        try:
            result = rel.create_config_backup(
                self.db,
                self.runtime,
                label=label,
                reason="auto",
                auto=True,
            )
            return result.get("backup_id")
        except rel.ReliabilityError:
            return None
        except OSError:
            return None

    def _five_mode(self) -> bool:
        return bool(
            "antigravity_home" in self.source_paths
            or "cursor_home" in self.source_paths
            or "cursor_cli_home" in self.source_paths
            or self.source_paths.get("include_new_sources")
        )

    def _source_order(self) -> tuple:
        return FIVE_SOURCE_ORDER if self._five_mode() else SOURCE_ORDER

    def _scan_kwargs(self) -> dict:
        kwargs: dict = {}
        for key, value in (
            ("codex_home", self.source_paths.get("codex_home")),
            ("claude_home", self.source_paths.get("claude_home")),
            ("trae_db", self.source_paths.get("trae_db")),
            ("antigravity_home", self.source_paths.get("antigravity_home")),
            ("cursor_home", self.source_paths.get("cursor_home")),
            ("cursor_cli_home", self.source_paths.get("cursor_cli_home")),
        ):
            if value:
                kwargs[key] = str(value)
        if self._five_mode():
            kwargs["include_new_sources"] = True
        return kwargs

    def _hook_project_roots(self) -> list[str]:
        roots: list[str] = []
        for item in self._hooks_manifest_load():
            root = str(item.get("root_path") or "").strip()
            if root:
                roots.append(root)
        con = None
        try:
            con = us.connect_readonly(self.db)
            for row in con.execute("SELECT root_path FROM projects"):
                root = str(row["root_path"] or "").strip()
                if root:
                    roots.append(root)
        except (sqlite3.Error, us.DataLayerError):
            pass
        finally:
            if con is not None:
                con.close()
        return roots

    def _sync_trae_outbox(self, auto_index: bool = False) -> dict:
        try:
            result = th.sync_project_outboxes(self._hook_db_path(), self._hook_project_roots())
        except Exception:  # noqa: BLE001 - best effort sync
            return {"imported": 0, "skipped": 0, "errors": 0}
        if auto_index and int(result.get("imported") or 0) > 0:
            try:
                ud.scan_all(
                    self.db,
                    sources=["trae"],
                    max_sessions=500,
                    include_hidden=False,
                    **self._scan_kwargs(),
                )
            except Exception:  # noqa: BLE001 - indexing retries on next sync/scan
                pass
        return result

    def _adapter(self, source: str):
        if source == "trae":
            try:
                self._ensure_hooks_current()
                self._sync_trae_outbox()
            except Exception:  # noqa: BLE001
                pass
        kwargs = {}
        key_map = {
            "codex": "codex_home",
            "claude": "claude_home",
            "trae": "trae_db",
            "antigravity": "antigravity_home",
            "cursor": "cursor_home",
        }
        key = key_map.get(source)
        value = self.source_paths.get(key) if key else None
        if key and value:
            kwargs[key] = str(value)
        if source == "cursor":
            cli_home = self.source_paths.get("cursor_cli_home")
            if cli_home:
                kwargs["cursor_cli_home"] = str(cli_home)
        return adapters.make_adapter(source, **kwargs)

    @staticmethod
    def source_label(source: str) -> str:
        return us.SOURCE_LABELS.get(source) or SOURCE_LABEL_EXTRA.get(source) or source

    # ------------------------------------------------------------------
    # background jobs
    # ------------------------------------------------------------------
    def _new_job(self, kind: str, label: str, request: dict) -> dict:
        job_id = "job_" + uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "label": label,
            "status": "queued",
            "stage": "queued",
            "message": "等待开始",
            "current": None,
            "total": None,
            "percent": 0,
            "created_at": now_iso(),
            "started_at": None,
            "finished_at": None,
            "error": None,
            "result": None,
            "logs": [],
            "request": copy.deepcopy(request or {}),
            "retry_of": None,
            "cancel_requested": False,
            "_cancel": threading.Event(),
        }
        with self._jobs_lock:
            self._jobs[job_id] = job
            self._job_order.append(job_id)
            self._trim_jobs_locked()
        return job

    def _trim_jobs_locked(self) -> None:
        if len(self._job_order) <= 100:
            return
        for job_id in list(self._job_order):
            if len(self._job_order) <= 80:
                break
            job = self._jobs.get(job_id)
            if job and job["status"] in TERMINAL_JOB_STATUSES:
                self._job_order.remove(job_id)
                self._jobs.pop(job_id, None)

    def _snapshot(self, job: dict) -> dict:
        with self._jobs_lock:
            data = {}
            for key, value in job.items():
                if key.startswith("_") or key == "request":
                    continue
                data[key] = copy.deepcopy(value)
            data["request"] = copy.deepcopy(job.get("request") or {})
            return data

    def _update_job(
        self,
        job_id: str,
        *,
        stage: str | None = None,
        message: str | None = None,
        current=None,
        total=None,
        percent=None,
        log: str | None = None,
        level: str = "info",
    ) -> None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            if stage is not None:
                job["stage"] = stage
            if message is not None:
                job["message"] = message
            if current is not None:
                job["current"] = current
            if total is not None:
                job["total"] = total
            if percent is not None:
                try:
                    job["percent"] = max(0, min(100, int(percent)))
                except (TypeError, ValueError):
                    pass
            elif current is not None and total:
                try:
                    job["percent"] = max(0, min(100, int(round(100 * int(current) / int(total)))))
                except (TypeError, ValueError, ZeroDivisionError):
                    pass
            text = log if log is not None else message
            if text:
                entry = {
                    "at": now_iso(),
                    "level": level,
                    "stage": job.get("stage") or "",
                    "message": str(text),
                }
                logs = job["logs"]
                if not logs or logs[-1]["message"] != entry["message"] or logs[-1]["stage"] != entry["stage"]:
                    logs.append(entry)
                    if len(logs) > MAX_JOB_LOG_LINES:
                        del logs[: len(logs) - MAX_JOB_LOG_LINES]

    def _run_job(self, job: dict, runner) -> None:
        job_id = job["id"]
        cancel_event = job["_cancel"]
        ctx = JobContext(self, job_id, cancel_event)
        with self._jobs_lock:
            job["status"] = "running"
            job["started_at"] = now_iso()
            job["stage"] = "starting"
            job["message"] = "任务开始"
        try:
            ctx.check_cancelled()
            result = runner(ctx)
            with self._jobs_lock:
                current = self._jobs.get(job_id) or job
                current["result"] = result
                if cancel_event.is_set():
                    current["status"] = "cancelled"
                    current["message"] = "任务已取消"
                else:
                    current["status"] = "succeeded"
                    current["stage"] = "done"
                    current["percent"] = 100
                    if not current.get("message") or current.get("message") == "任务开始":
                        current["message"] = "任务完成"
        except JobCancelled as exc:
            with self._jobs_lock:
                current = self._jobs.get(job_id) or job
                current["status"] = "cancelled"
                current["stage"] = "cancelled"
                current["message"] = str(exc) or "任务已取消"
        except Exception as exc:  # noqa: BLE001 - job boundary records real failure
            error = _error_dict(exc)
            with self._jobs_lock:
                current = self._jobs.get(job_id) or job
                current["status"] = "failed"
                current["stage"] = "failed"
                current["message"] = error["message"]
                current["error"] = error
        finally:
            with self._jobs_lock:
                current = self._jobs.get(job_id) or job
                current["finished_at"] = now_iso()
                if current["status"] == "succeeded":
                    current["percent"] = 100
                current["_cancel"] = cancel_event

    def _launch(self, kind: str, label: str, request: dict, runner, retry_of: str | None = None) -> dict:
        job = self._new_job(kind, label, request)
        if retry_of:
            with self._jobs_lock:
                job["retry_of"] = retry_of
        thread = threading.Thread(target=self._run_job, args=(job, runner), daemon=True)
        thread.start()
        return self._snapshot(job)

    def list_jobs(self, body: dict | None = None) -> dict:
        limit = _safe_limit((body or {}).get("limit"), default=30, maximum=100)
        synced = 0
        try:
            self._ensure()
            self._ensure_hooks_current()
            synced = int(self._sync_trae_outbox(auto_index=True).get("imported") or 0)
        except Exception:  # noqa: BLE001 - job polling must stay available
            synced = 0
        with self._jobs_lock:
            jobs = []
            for job_id in reversed(self._job_order[-limit:]):
                job = self._jobs.get(job_id)
                if job:
                    jobs.append(self._snapshot(job))
        return {
            "jobs": jobs,
            "active_count": sum(1 for j in jobs if j["status"] in ACTIVE_JOB_STATUSES),
            "trae_synced": synced,
        }

    def get_job(self, body: dict) -> dict:
        job_id = str((body or {}).get("job_id") or "")
        if not job_id:
            raise ConsoleError("bad_request", "缺少 job_id")
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ConsoleError("not_found", f"找不到后台任务: {job_id}")
            return self._snapshot(job)

    def cancel_job(self, body: dict) -> dict:
        job_id = str((body or {}).get("job_id") or "")
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ConsoleError("not_found", f"找不到后台任务: {job_id}")
            if job["status"] in ACTIVE_JOB_STATUSES:
                job["cancel_requested"] = True
                job["message"] = "正在取消…"
                job["_cancel"].set()
                job["logs"].append(
                    {
                        "at": now_iso(),
                        "level": "warn",
                        "stage": job.get("stage") or "",
                        "message": "收到取消请求",
                    }
                )
            return self._snapshot(job)

    def retry_job(self, body: dict) -> dict:
        job_id = str((body or {}).get("job_id") or "")
        with self._jobs_lock:
            old = self._jobs.get(job_id)
            if not old:
                raise ConsoleError("not_found", f"找不到后台任务: {job_id}")
            if old["status"] in ACTIVE_JOB_STATUSES:
                raise ConsoleError("conflict", "任务仍在运行，不能重试")
            kind = old["kind"]
            request = copy.deepcopy(old.get("request") or {})
            retry_of = job_id
        if kind == "scan":
            result = self.start_scan(request)
        elif kind == "export_sessions":
            result = self.start_export(request)
        elif kind == "import_sessions":
            result = self.start_import(request)
        else:
            raise ConsoleError("bad_request", f"未知任务类型: {kind}")
        new_id = result.get("job_id")
        if new_id:
            with self._jobs_lock:
                job = self._jobs.get(new_id)
                if job:
                    job["retry_of"] = retry_of
            result = self.get_job({"job_id": new_id})
        return result

    # ------------------------------------------------------------------
    # source views and settings
    # ------------------------------------------------------------------
    def _source_counts(self) -> dict:
        stats: dict[str, dict] = {}

        def bucket(source: str) -> dict:
            return stats.setdefault(
                source,
                {
                    "sessions": 0,
                    "messages": 0,
                    "tool_calls": 0,
                    "events": 0,
                    "last_session_at": None,
                    "last_event_at": None,
                },
            )

        con = None
        try:
            con = us.connect_readonly(self.db)
            for row in con.execute(
                "SELECT source, COUNT(*), MAX(COALESCE(updated_at, created_at)) FROM sessions GROUP BY source"
            ):
                item = bucket(str(row[0]))
                item["sessions"] = int(row[1] or 0)
                item["last_session_at"] = row[2]
            for row in con.execute("SELECT source, COUNT(*) FROM messages GROUP BY source"):
                bucket(str(row[0]))["messages"] = int(row[1] or 0)
            for row in con.execute("SELECT source, COUNT(*) FROM tool_calls GROUP BY source"):
                bucket(str(row[0]))["tool_calls"] = int(row[1] or 0)
            for row in con.execute(
                "SELECT source, COUNT(*), MAX(received_at) FROM events GROUP BY source"
            ):
                item = bucket(str(row[0]))
                item["events"] = int(row[1] or 0)
                item["last_event_at"] = row[2]
        except sqlite3.Error:
            pass
        finally:
            if con is not None:
                con.close()
        return stats

    def _hook_db_path(self, config: dict | None = None) -> Path:
        """Return the effective TRAE hooks DB path.

        Explicit CLI/env overrides win. A stored legacy default path is ignored
        because TRAE hook processes run in a sandbox that cannot write there.
        """
        explicit = self.source_paths.get("trae_db") or os.environ.get("AGENTTRANSFER_TRAE_HOOK_DB")
        if explicit:
            return Path(str(explicit)).expanduser()
        configured = str((config or {}).get("hook_db") or "").strip()
        if configured:
            try:
                same_as_legacy = os.path.normcase(str(Path(configured).expanduser().resolve())) == os.path.normcase(
                    str(th.legacy_default_db_path().resolve())
                )
            except OSError:
                same_as_legacy = False
            if not same_as_legacy:
                return Path(configured).expanduser()
        return th.default_db_path()

    def _ensure_hooks_current(self) -> None:
        """Move legacy hook DB, and refresh managed hook commands to the writable DB.

        TRAE 在沙箱中执行个人 Hooks，无法写入 %LOCALAPPDATA%\\AgentTransfer；
        这里把旧采集库迁移到临时目录，并更新受管项目的 hooks.json 命令。
        """
        if self._hooks_synced:
            return
        with self._hooks_sync_lock:
            if self._hooks_synced:
                return
            try:
                hook_db = self._hook_db_path()
                th.migrate_legacy_db(th.legacy_default_db_path(), hook_db)
                legacy_key = os.path.normcase(str(th.legacy_default_db_path().resolve()))

                def _sync_source_config(con):
                    now = us.now_iso()
                    us._ensure_source_row(con, "trae", now)
                    row = con.execute("SELECT config_json FROM sources WHERE id='trae'").fetchone()
                    try:
                        config = json.loads((row[0] if row else "{}") or "{}")
                    except ValueError:
                        config = {}
                    if not isinstance(config, dict):
                        config = {}
                    old = str(config.get("hook_db") or "").strip()
                    try:
                        old_key = os.path.normcase(str(Path(old).expanduser().resolve())) if old else ""
                    except OSError:
                        old_key = ""
                    if not old or old_key == legacy_key:
                        config["hook_db"] = str(hook_db)
                        con.execute(
                            "UPDATE sources SET config_json=?, updated_at=? WHERE id='trae'",
                            (json.dumps(config, ensure_ascii=False), now),
                        )
                    return True

                try:
                    us.run_write(self.db, _sync_source_config, ensure=False)
                except (sqlite3.Error, us.DataLayerError, OSError):
                    pass
                collector = self._collector_path(ensure=True)
                roots = self._hook_project_roots()
                seen: set[str] = set()
                for root in roots:
                    key = os.path.normcase(root)
                    if key in seen:
                        continue
                    seen.add(key)
                    config_path = th.hooks_config_path(Path(root))
                    if not config_path.is_file():
                        continue
                    try:
                        text = config_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    if th.MANAGED_MARKER not in text:
                        continue
                    try:
                        th.install_project_hooks(
                            Path(root),
                            hook_db,
                            python_exe=sys.executable,
                            collector_path=collector,
                            dry_run=False,
                        )
                    except (th.HookConfigError, OSError):
                        continue
            finally:
                self._hooks_synced = True

    def _trae_hooks_info(self, config: dict, counts: dict) -> dict:
        hook_db = self._hook_db_path(config)
        policy_path = th.policy_path(hook_db)
        policy = None
        if policy_path.is_file():
            try:
                policy = json.loads(policy_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                policy = {"unreadable": True}
        global_config = Path.home() / ".trae-cn" / "hooks.json"
        global_text = ""
        if global_config.is_file():
            try:
                global_text = global_config.read_text(encoding="utf-8", errors="replace")
            except OSError:
                global_text = ""
        project_hooks = []
        con = None
        try:
            con = us.connect_readonly(self.db)
            rows = con.execute(
                "SELECT id, name, root_path FROM projects ORDER BY name COLLATE NOCASE"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            if con is not None:
                con.close()
        for row in rows:
            config_path = Path(row["root_path"]) / ".trae" / "hooks.json"
            if not config_path.is_file():
                continue
            managed = False
            try:
                managed = th.MANAGED_MARKER in config_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                managed = False
            project_hooks.append(
                {
                    "project_id": row["id"],
                    "project_name": row["name"],
                    "root_path": row["root_path"],
                    "config_path": str(config_path),
                    "managed": managed,
                }
            )
        return {
            "db_path": str(hook_db),
            "db_exists": hook_db.is_file(),
            "policy_path": str(policy_path),
            "policy_exists": policy_path.is_file(),
            "policy": policy,
            "global_hooks_config": str(global_config),
            "global_hooks_config_exists": global_config.is_file(),
            "global_hooks_managed": bool(global_text and th.MANAGED_MARKER in global_text),
            "project_hooks": project_hooks,
            "recent_received_at": counts.get("last_event_at"),
            "event_count": counts.get("events", 0),
        }

    @staticmethod
    def _connection_state(source: str, row: dict, counts: dict, hook_db_exists: bool) -> str:
        if not row.get("enabled", True):
            return "disabled"
        if row.get("capture_paused"):
            return "paused"
        status = row.get("status") or "unknown"
        if status == "error":
            return "error"
        if status == "not_found":
            return "not_connected"
        if status == "incomplete":
            return "incomplete"
        if status == "empty":
            return "configured_unverified" if source == "trae" else "empty"
        if status == "available":
            scanned = bool(row.get("last_scan_at"))
            if source == "trae":
                if hook_db_exists and counts.get("events", 0) > 0 and scanned:
                    return "recording"
                if hook_db_exists:
                    return "configured_unverified"
                return "not_connected"
            if scanned and counts.get("sessions", 0) > 0:
                return "recording"
            return "ready"
        return "unknown"

    def _source_views(self) -> tuple[list[dict], list[dict]]:
        self._ensure_hooks_current()
        self._sync_trae_outbox()
        rows = {item["id"]: item for item in ud.list_sources(self.db)}
        counts = self._source_counts()
        views: list[dict] = []
        for source in self._source_order():
            row = rows.get(source) or {
                "id": source,
                "label": self.source_label(source),
                "kind": source,
                "detected": False,
                "data_path": None,
                "enabled": True,
                "capture_paused": False,
                "status": "unknown",
                "capabilities": {},
                "limitations": [],
                "config": {},
                "detected_at": None,
                "last_scan_at": None,
                "updated_at": None,
            }
            adapter = self._adapter(source)
            capabilities = row.get("capabilities") or adapter.get_capabilities()
            limitations = list(row.get("limitations") or [])
            if not limitations:
                limitations = list(adapter.get_limitations())
            config = row.get("config") or {}
            count = counts.get(source) or {
                "sessions": 0,
                "messages": 0,
                "tool_calls": 0,
                "events": 0,
                "last_session_at": None,
                "last_event_at": None,
            }
            hooks = None
            hook_db_exists = False
            if source == "trae":
                hooks = self._trae_hooks_info(config, count)
                hook_db_exists = bool(hooks.get("db_exists"))
            state = self._connection_state(source, row, count, hook_db_exists)
            last_activity = count.get("last_event_at") or count.get("last_session_at")
            view = {
                "id": source,
                "label": self.source_label(source),
                "kind": row.get("kind") or source,
                "status": row.get("status") or "unknown",
                "connection_state": state,
                "state_label": STATE_LABELS.get(state, state),
                "detected": bool(row.get("detected")),
                "enabled": bool(row.get("enabled", True)),
                "capture_paused": bool(row.get("capture_paused")),
                "data_path": row.get("data_path"),
                "detected_at": row.get("detected_at"),
                "last_scan_at": row.get("last_scan_at"),
                "updated_at": row.get("updated_at"),
                "last_activity_at": last_activity,
                "capabilities": capabilities,
                "limitations": limitations,
                "config": config,
                "counts": {
                    "sessions": count.get("sessions", 0),
                    "messages": count.get("messages", 0),
                    "tool_calls": count.get("tool_calls", 0),
                    "events": count.get("events", 0),
                },
            }
            if hooks is not None:
                view["hooks"] = hooks
            views.append(view)
        extras: list[dict] = []
        for source, count in sorted(counts.items()):
            if source in self._source_order():
                continue
            extras.append(
                {
                    "id": source,
                    "label": self.source_label(source),
                    "counts": {
                        "sessions": count.get("sessions", 0),
                        "messages": count.get("messages", 0),
                        "tool_calls": count.get("tool_calls", 0),
                        "events": count.get("events", 0),
                    },
                    "last_activity_at": count.get("last_event_at") or count.get("last_session_at"),
                }
            )
        return views, extras

    def sources(self) -> dict:
        self._ensure()
        views, extras = self._source_views()
        return {"sources": views, "extra_sources": extras, "capture_settings": ud.get_capture_settings(self.db)}

    def test_source(self, body: dict) -> dict:
        self._ensure()
        self._ensure_hooks_current()
        self._sync_trae_outbox()
        source = str((body or {}).get("source") or "")
        if source not in self._source_order():
            raise ConsoleError("bad_request", f"未知来源: {source}")
        adapter = self._adapter(source)
        try:
            info = adapter.detect()
        except Exception as exc:  # noqa: BLE001
            raise ConsoleError(
                "detect_failed", f"{self.source_label(source)} 检测失败", str(exc)
            ) from exc
        hook_db = None
        if source == "trae" and info.get("hooks_db_exists"):
            hook_db = info.get("data_path")
        us.record_source_detection(self.db, info, hook_db=hook_db)
        views, extras = self._source_views()
        view = next((item for item in views if item["id"] == source), None)
        return {"source": view, "detect": info, "extra_sources": extras}

    def source_action(self, body: dict) -> dict:
        self._ensure()
        source = str((body or {}).get("source") or "")
        action = str((body or {}).get("action") or "")
        if source not in self._source_order():
            raise ConsoleError("bad_request", f"未知来源: {source}")
        if action == "pause":
            self._auto_config_backup("暂停采集前自动备份")
            result = us.pause_capture(self.db, source)
        elif action == "resume":
            self._auto_config_backup("恢复采集前自动备份")
            result = us.resume_capture(self.db, source)
        elif action in ("enable", "disable"):
            enabled = action == "enable"
            self._auto_config_backup("修改来源启用状态前自动备份")
            us.set_source_enabled(self.db, source, enabled)
            if source == "trae":
                views, _extras = self._source_views()
                view = next((item for item in views if item["id"] == source), None)
                hooks = (view or {}).get("hooks") or {}
                hook_db = Path(hooks.get("db_path") or "")
                if str(hook_db) and hook_db.is_file():
                    settings = ud.get_capture_settings(self.db)
                    us.write_collector_policy(
                        hook_db,
                        settings,
                        source_paused=bool(view and view.get("capture_paused")),
                    )
            result = {"enabled": enabled, "source": source}
        else:
            raise ConsoleError("bad_request", f"未知来源操作: {action}")
        views, extras = self._source_views()
        view = next((item for item in views if item["id"] == source), None)
        return {"result": result, "source": view, "sources": views, "extra_sources": extras}

    # ------------------------------------------------------------------
    # first-connection guide (phase 28)
    # ------------------------------------------------------------------
    @staticmethod
    def _trae_version(exe: str) -> str | None:
        if not exe or os.name != "nt":
            return None
        try:
            cp = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-Item -LiteralPath '{exe.replace(chr(39), chr(39) * 2)}').VersionInfo.ProductVersion",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                encoding="utf-8",
                errors="replace",
            )
            value = (cp.stdout or "").strip()
            return value or None
        except (OSError, subprocess.SubprocessError):
            return None

    def _hooks_manifest_path(self) -> Path:
        return self.runtime / "uninstall-hooks.json"

    def _collector_path(self, *, ensure: bool) -> Path:
        """Return the collector script path used in TRAE hook commands.

        Frozen onefile apps extract bundled tools into a temporary _MEI directory
        that disappears on exit; copy trae_hooks.py into the persistent runtime
        directory so hook commands keep working after AgentTransfer closes.
        """
        if getattr(sys, "frozen", False):
            target = self.runtime / "hooks" / "trae_hooks.py"
            if ensure:
                source = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "tools" / "trae_hooks.py"
                if not source.is_file():
                    source = Path(__file__).resolve().parent / "trae_hooks.py"
                if source.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(source.read_bytes())
            return target
        path = Path(th.__file__).resolve()
        if path.is_file():
            return path
        return Path(__file__).resolve().parent / "trae_hooks.py"

    def _hooks_manifest_load(self) -> list[dict]:
        path = self._hooks_manifest_path()
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = data.get("projects") if isinstance(data, dict) else None
        return [item for item in (items or []) if isinstance(item, dict) and item.get("root_path")]

    def _hooks_manifest_save(self, items: list[dict]) -> None:
        path = self._hooks_manifest_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"schema_version": "agenttransfer.uninstall-hooks.v1", "projects": items},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def _hooks_manifest_add(self, project: dict) -> None:
        root = str(Path(project["root_path"]).resolve())
        items = self._hooks_manifest_load()
        key = os.path.normcase(root)
        kept = [item for item in items if os.path.normcase(item.get("root_path") or "") != key]
        kept.append(
            {
                "project_id": project.get("id"),
                "project_name": project.get("name"),
                "root_path": root,
                "config_path": str(th.hooks_config_path(Path(root))),
                "connected_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            }
        )
        self._hooks_manifest_save(kept)

    def _hooks_manifest_remove(self, root_path: str) -> None:
        key = os.path.normcase(str(Path(root_path).resolve()))
        items = [
            item
            for item in self._hooks_manifest_load()
            if os.path.normcase(item.get("root_path") or "") != key
        ]
        self._hooks_manifest_save(items)

    def _trae_workspace_storage_dirs(self) -> list[Path]:
        override = self.source_paths.get("trae_workspace_storage")
        if override:
            return [Path(str(override)).expanduser()]
        if self.source_paths.get("trae_db"):
            # Fixture/custom hook DB mode: do not mix in the machine's real TRAE workspaces.
            return []
        appdata = str(os.environ.get("APPDATA") or "").strip()
        dirs: list[Path] = []
        if appdata:
            for name in ("Trae CN", "Trae"):
                candidate = Path(appdata) / name / "User" / "workspaceStorage"
                if candidate.is_dir():
                    dirs.append(candidate)
        return dirs

    def _discover_trae_projects(self) -> list[dict]:
        """Read recent TRAE workspace folders (read-only) so first connect works before scanning."""
        seen: set[str] = set()
        discovered: list[tuple[float, dict]] = []
        for storage in self._trae_workspace_storage_dirs():
            if not storage.is_dir():
                continue
            try:
                entries = list(storage.iterdir())
            except OSError:
                continue
            for entry in entries:
                workspace_json = entry / "workspace.json"
                if not workspace_json.is_file():
                    continue
                try:
                    data = json.loads(workspace_json.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                uri = str(data.get("folder") or data.get("workspace") or "")
                path = _uri_to_local_path(uri)
                if path is None:
                    continue
                try:
                    if not path.is_dir():
                        continue
                    resolved = str(path.resolve())
                    mtime = workspace_json.stat().st_mtime
                except OSError:
                    continue
                key = us.path_key(resolved)
                if not key or key in seen:
                    continue
                identity = us.resolve_project_identity([resolved])
                if not identity:
                    continue
                root = str(Path(identity["root_path"]))
                root_key = str(identity["root_key"])
                if root_key in seen:
                    continue
                seen.add(root_key)
                project_id = us.project_id_for(root_key)
                discovered.append(
                    (
                        mtime,
                        {
                            "id": project_id,
                            "name": identity.get("name") or Path(root).name,
                            "root_path": root,
                            "config_path": str(th.hooks_config_path(Path(root))),
                            "hooks_config_exists": Path(th.hooks_config_path(Path(root))).is_file(),
                            "managed": False,
                            "registered_for_uninstall": False,
                            "origin": "trae_workspace",
                            "discovered": True,
                        },
                    )
                )
        discovered.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in discovered]

    def _register_discovered_project(self, root_path: str) -> dict | None:
        identity = us.resolve_project_identity([root_path])
        if not identity:
            return None
        project_id = us.run_write(
            self.db,
            lambda con: us.find_or_create_project(con, identity, us.now_iso())[0]["id"],
            ensure=False,
        )
        return next(
            (item for item in self._projects_with_details() if item["id"] == project_id),
            None,
        )

    def _guide_project(self, body: dict, *, required: bool = True) -> dict | None:
        project_id = str((body or {}).get("project_id") or "").strip()
        if not project_id:
            if required:
                raise ConsoleError("bad_request", "请明确选择要接入的项目（缺少 project_id）。")
            return None
        project = next(
            (item for item in self._projects_with_details() if item["id"] == project_id),
            None,
        )
        if project is None:
            discovered = next(
                (item for item in self._discover_trae_projects() if item["id"] == project_id),
                None,
            )
            if discovered is not None:
                project = dict(discovered)
                project["path_exists"] = Path(project["root_path"]).is_dir()
        if project is None:
            raise ConsoleError("not_found", f"找不到项目: {project_id}")
        if not project.get("path_exists"):
            raise ConsoleError("project_path_missing", "所选项目目录不存在，无法接入 Hooks。")
        return project

    def _guide_context(self) -> dict:
        views, _extras = self._source_views()
        trae_view = next((item for item in views if item["id"] == "trae"), None) or {}
        hooks = trae_view.get("hooks") or self._trae_hooks_info({}, {})
        try:
            import agenttransfer_host as host

            trea = host.find_trae()
        except Exception:  # noqa: BLE001 - detection is best effort inside console
            trea = {}
        exe = str(trea.get("exe") or "")
        version = self._trae_version(exe) if exe else None
        hook_db = Path(str(hooks.get("db_path") or th.default_db_path()))
        projects = []
        known_roots: set[str] = set()
        project_hooks = {item.get("project_id"): item for item in hooks.get("project_hooks") or []}
        manifest_by_root = {
            os.path.normcase(str(Path(item["root_path"]).resolve())): item
            for item in self._hooks_manifest_load()
        }
        for project in self._projects_with_details():
            if not project.get("path_exists"):
                continue
            root = str(Path(project["root_path"]).resolve())
            known_roots.add(us.path_key(root))
            existing = project_hooks.get(project["id"]) or {}
            manifest = manifest_by_root.get(os.path.normcase(root))
            projects.append(
                {
                    "id": project["id"],
                    "name": project.get("name"),
                    "root_path": root,
                    "config_path": str(th.hooks_config_path(Path(root))),
                    "hooks_config_exists": Path(th.hooks_config_path(Path(root))).is_file(),
                    "managed": bool(existing.get("managed")),
                    "registered_for_uninstall": bool(manifest),
                    "origin": "unified_db",
                }
            )
        for project in self._discover_trae_projects():
            key = us.path_key(project["root_path"])
            if not key or key in known_roots:
                continue
            known_roots.add(key)
            projects.append(project)
        return {
            "trae": {"found": bool(exe), "exe": exe, "kind": trea.get("kind"), "version": version},
            "hooks": hooks,
            "hook_db": str(hook_db),
            "projects": projects,
        }

    def trae_connect_guide(self, _body: dict | None = None) -> dict:
        self._ensure()
        ctx = self._guide_context()
        hooks = ctx["hooks"]
        trae = ctx["trae"]
        projects = ctx["projects"]
        hook_db = Path(ctx["hook_db"])
        managed_count = sum(1 for p in projects if p["managed"])
        event_count = int(hooks.get("event_count") or 0)
        steps = [
            {
                "key": "detect_trae",
                "label": "检测 TRAE 安装与版本",
                "status": "ok" if trae["found"] else "missing",
                "detail": (
                    f"发现 {trae['kind'] or '本机'} 安装：{trae['exe']}"
                    + (f" · 版本 {trae['version']}" if trae.get("version") else " · 版本号未读取到")
                    if trae["found"]
                    else "未检测到 TRAE CN，可继续接入/扫描其他来源"
                ),
            },
            {
                "key": "detect_hooks",
                "label": "检测 Hooks 支持能力",
                "status": "verified" if (hooks.get("db_exists") or hooks.get("global_hooks_config_exists")) else "pending",
                "detail": (
                    "已发现 Hooks 数据库/配置"
                    if (hooks.get("db_exists") or hooks.get("global_hooks_config_exists"))
                    else "尚未发现 Hooks 数据库；连接项目后由 TRAE 产生真实事件再验证"
                ),
            },
            {
                "key": "read_config",
                "label": "读取现有 Hooks 配置",
                "status": "ok",
                "detail": (
                    f"全局配置 {hooks.get('global_hooks_config')}："
                    + ("存在" if hooks.get("global_hooks_config_exists") else "未找到")
                    + f" · 项目配置 {len(hooks.get('project_hooks') or [])} 个"
                ),
            },
            {
                "key": "select_scope",
                "label": "选择记录范围（推荐指定项目）",
                "status": "ready" if projects else "need_project",
                "detail": (
                    f"可接入项目 {len(projects)} 个；已连接 {managed_count} 个"
                    if projects
                    else "没有读取到项目：请先在 TRAE 中打开项目，然后点“刷新检测”；也可先扫描本机来源"
                ),
            },
            {
                "key": "preview_merge",
                "label": "展示即将增加的配置",
                "status": "ready" if projects else "waiting",
                "detail": "选择项目后先预览：只新增 AgentTransfer 管理条目，保留原有条目并备份原配置。",
            },
            {
                "key": "confirm_connect",
                "label": "用户确认后合并配置",
                "status": "verified" if managed_count else "waiting",
                "detail": (
                    f"已有 {managed_count} 个项目接入 TRAE Hooks"
                    if managed_count
                    else "预览后点击“确认连接”才会写入项目 .trae/hooks.json"
                ),
            },
            {
                "key": "verify_event",
                "label": "接收真实测试事件并验证",
                "status": "verified" if event_count > 0 else "waiting",
                "detail": (
                    f"已接收真实事件 {event_count} 条"
                    if event_count > 0
                    else "连接后在 TRAE 发送一次测试问答；只有收到真实事件才显示采集已验证"
                ),
            },
        ]
        return {
            "schema_version": "agenttransfer.first-connect.v1",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "trae": trae,
            "hooks": hooks,
            "hook_db": str(hook_db),
            "hook_db_exists": hook_db.is_file(),
            "projects": projects,
            "uninstall_manifest": str(self._hooks_manifest_path()),
            "steps": steps,
            "next_action": "select_project_preview_connect" if projects else "scan_sources_first",
        }

    def trae_connect_preview(self, body: dict) -> dict:
        self._ensure()
        project = self._guide_project(body)
        ctx = self._guide_context()
        if not ctx["trae"]["found"]:
            # Still allow integration tests without installed TRAE, but keep it visible.
            pass
        hook_db = Path(ctx["hook_db"])
        collector = self._collector_path(ensure=False)
        try:
            preview = th.install_project_hooks(
                Path(project["root_path"]),
                hook_db,
                python_exe=sys.executable,
                collector_path=collector,
                dry_run=True,
            )
        except th.HookConfigError as exc:
            raise ConsoleError("hooks_config_invalid", f"现有 Hooks 配置无法解析，已停止写入：{exc}") from exc
        return {
            "project": {k: project[k] for k in ("id", "name", "root_path")},
            "config_path": preview["config_path"],
            "db_path": preview["db_path"],
            "command": preview["command"],
            "events": preview["events"],
            "changed": preview["changed"],
            "dry_run": True,
            "would_modify": bool(preview["changed"]),
            "backup_will_be_created": bool(preview["changed"]),
            "summary": "预览：只新增/更新 AgentTransfer 管理条目，保留原有 Hooks 配置并在写入前备份。",
        }

    def trae_connect_apply(self, body: dict) -> dict:
        self._ensure()
        if (body or {}).get("confirm") is not True:
            raise ConsoleError("confirmation_required", "连接 Hooks 需要用户明确确认（confirm=true）。")
        project = self._guide_project(body)
        if project.get("discovered"):
            registered = self._register_discovered_project(project["root_path"])
            if registered is not None:
                project = registered
        ctx = self._guide_context()
        hook_db = Path(ctx["hook_db"])
        collector = self._collector_path(ensure=True)
        hook_db.parent.mkdir(parents=True, exist_ok=True)
        try:
            result = th.install_project_hooks(
                Path(project["root_path"]),
                hook_db,
                python_exe=sys.executable,
                collector_path=collector,
                dry_run=False,
            )
        except th.HookConfigError as exc:
            raise ConsoleError("hooks_config_invalid", f"现有 Hooks 配置无法解析，已停止写入：{exc}") from exc
        self._hooks_manifest_add(project)
        policy = None
        if hook_db.is_file():
            try:
                settings = ud.get_capture_settings(self.db)
                policy = us.write_collector_policy(hook_db, settings, source_paused=False)
            except (sqlite3.Error, OSError):
                policy = None
        return {
            "project": {k: project[k] for k in ("id", "name", "root_path")},
            "config_path": result["config_path"],
            "db_path": result["db_path"],
            "command": result["command"],
            "events": result["events"],
            "changed": result["changed"],
            "backup": result["backup"],
            "uninstall_manifest": str(self._hooks_manifest_path()),
            "policy_sync": policy,
        }

    def trae_disconnect(self, body: dict) -> dict:
        self._ensure()
        project = self._guide_project(body)
        try:
            result = th.uninstall_project_hooks(Path(project["root_path"]), dry_run=False)
        except th.HookConfigError as exc:
            raise ConsoleError("hooks_config_invalid", f"Hooks 配置无法解析：{exc}") from exc
        self._hooks_manifest_remove(project["root_path"])
        return {
            "project": {k: project[k] for k in ("id", "name", "root_path")},
            "config_path": result["config_path"],
            "changed": result["changed"],
            "removed": result["removed"],
            "backup": result["backup"],
            "uninstall_manifest": str(self._hooks_manifest_path()),
        }

    def update_settings(self, body: dict) -> dict:
        self._ensure()
        patch = (body or {}).get("patch")
        if not isinstance(patch, dict):
            raise ConsoleError("bad_request", "缺少设置补丁 patch")
        self._auto_config_backup("更新设置前自动备份")
        try:
            saved = us.update_capture_settings(self.db, patch)
        except ValueError as exc:
            raise ConsoleError("bad_request", str(exc)) from exc
        policy_sync = saved.pop("_policy_sync", None)
        views, extras = self._source_views()
        return {
            "capture_settings": saved,
            "policy_sync": policy_sync,
            "sources": views,
            "extra_sources": extras,
        }

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def _projects_with_details(self) -> list[dict]:
        items = ud.list_projects(self.db)
        roots: dict[str, list] = {}
        last_activity: dict[str, str] = {}
        con = None
        try:
            con = us.connect_readonly(self.db)
            for row in con.execute(
                "SELECT project_id, root_path, root_key, is_git_root, is_observed, git_origin_url "
                "FROM project_roots ORDER BY is_git_root DESC, root_path COLLATE NOCASE"
            ):
                roots.setdefault(row["project_id"], []).append(
                    {
                        "root_path": row["root_path"],
                        "root_key": row["root_key"],
                        "is_git_root": bool(row["is_git_root"]),
                        "is_observed": bool(row["is_observed"]),
                        "git_origin_url": row["git_origin_url"],
                    }
                )
            for row in con.execute(
                "SELECT project_id, MAX(COALESCE(updated_at, created_at)) FROM sessions "
                "WHERE project_id IS NOT NULL GROUP BY project_id"
            ):
                last_activity[row[0]] = row[1]
        except sqlite3.Error:
            pass
        finally:
            if con is not None:
                con.close()
        for item in items:
            item["roots"] = roots.get(item["id"], [])
            item["last_activity_at"] = last_activity.get(item["id"]) or item.get("updated_at")
            item["source_labels"] = [self.source_label(s) for s in item.get("sources") or []]
            try:
                item["path_exists"] = Path(item.get("root_path") or "").is_dir()
            except OSError:
                item["path_exists"] = False
        return items

    def projects(self, body: dict | None = None) -> dict:
        self._ensure()
        query = str((body or {}).get("query") or "").strip().lower()
        source_filter = str((body or {}).get("source") or "").strip()
        items = self._projects_with_details()
        if source_filter:
            items = [item for item in items if source_filter in (item.get("sources") or [])]
        if query:
            items = [
                item
                for item in items
                if query in (item.get("name") or "").lower()
                or query in (item.get("root_path") or "").lower()
                or query in (item.get("git_origin_url") or "").lower()
                or query in (item.get("git_root") or "").lower()
            ]
        return {"items": items, "count": len(items)}

    def project_detail(self, body: dict) -> dict:
        self._ensure()
        project_id = str((body or {}).get("project_id") or "")
        if not project_id:
            raise ConsoleError("bad_request", "缺少 project_id")
        items = self._projects_with_details()
        project = next((item for item in items if item["id"] == project_id), None)
        if project is None:
            raise ConsoleError("not_found", f"找不到项目: {project_id}")
        sessions = ud.list_sessions(self.db, project_id=project_id, limit=500)
        for session in sessions:
            session["source_label"] = self.source_label(session["source"])
            session["project_name"] = project.get("name")
            session["project_root"] = project.get("root_path")
        return {"project": project, "sessions": sessions, "session_count": len(sessions)}

    def sessions(self, body: dict | None = None) -> dict:
        self._ensure()
        self._ensure_hooks_current()
        self._sync_trae_outbox(auto_index=True)
        body = body or {}
        source = str(body.get("source") or "").strip() or None
        project_id = str(body.get("project_id") or "").strip() or None
        unlinked = project_id == "__unlinked__"
        if unlinked:
            project_id = None
        query = str(body.get("query") or "").strip() or None
        limit = _safe_limit(body.get("limit"), default=500, maximum=2000)
        items = ud.list_sessions(
            self.db,
            source=source,
            project_id=project_id,
            unlinked=unlinked,
            query=query,
            limit=limit,
        )
        for item in items:
            item["source_label"] = self.source_label(item["source"])
        views, extras = self._source_views()
        filters = {
            "sources": [
                {"id": view["id"], "label": view["label"]} for view in views
            ]
            + [{"id": item["id"], "label": item["label"]} for item in extras],
            "projects": [
                {"id": project["id"], "name": project["name"], "root_path": project["root_path"]}
                for project in self._projects_with_details()
            ],
        }
        return {"items": items, "count": len(items), "filters": filters}

    def messages(self, body: dict) -> dict:
        self._ensure()
        body = body or {}
        session_id = str(body.get("session_id") or body.get("session") or "")
        if not session_id:
            raise ConsoleError("bad_request", "缺少 session_id")
        include_tools = bool(body.get("include_tools"))
        try:
            data = ud.get_messages(
                self.db, session_id, include_tool_calls=include_tools
            )
        except us.NotFoundError as exc:
            raise ConsoleError("not_found", str(exc)) from exc
        except us.DataLayerError as exc:
            raise ConsoleError("bad_request", str(exc)) from exc
        session = data.get("session") or {}
        session["source_label"] = self.source_label(session.get("source") or "")
        if session.get("project_id"):
            con = None
            try:
                con = us.connect_readonly(self.db)
                row = con.execute(
                    "SELECT name, root_path FROM projects WHERE id=?",
                    (session.get("project_id"),),
                ).fetchone()
                if row:
                    session["project_name"] = row["name"]
                    session["project_root"] = row["root_path"]
            except sqlite3.Error:
                pass
            finally:
                if con is not None:
                    con.close()
        data["session"] = session
        data["message_count"] = len(data.get("messages") or [])
        if include_tools:
            data["tool_call_count"] = len(data.get("tool_calls") or [])
        return data

    def search(self, body: dict) -> dict:
        self._ensure()
        body = body or {}
        query = str(body.get("query") or "").strip()
        if not query:
            return {"query": "", "count": 0, "items": [], "limit": 0}
        source = str(body.get("source") or "").strip() or None
        project_id = str(body.get("project_id") or "").strip() or None
        unlinked = project_id == "__unlinked__"
        if unlinked:
            project_id = None
        session_id = str(body.get("session_id") or "").strip() or None
        limit = _safe_limit(body.get("limit"), default=100, maximum=500)
        items = ud.search_messages(
            self.db,
            query,
            source=source,
            project_id=project_id,
            unlinked=unlinked,
            session_id=session_id,
            limit=limit,
        )
        for item in items:
            item["source_label"] = self.source_label(item["source"])
        return {"query": query, "count": len(items), "items": items, "limit": limit}

    def link_session_project(self, body: dict) -> dict:
        """Manually link an unlinked history session to a real project directory."""
        self._ensure()
        body = body or {}
        session_id = str(body.get("session_id") or "").strip()
        root_value = str(body.get("root_path") or body.get("repo") or "").strip()
        if not session_id:
            raise ConsoleError("bad_request", "缺少 session_id")
        if not root_value:
            raise ConsoleError("bad_request", "缺少要关联的真实项目目录 root_path")
        root = Path(root_value).expanduser()
        if not root.is_absolute():
            raise ConsoleError("bad_path", "项目目录必须使用绝对路径。")
        if not root.is_dir():
            raise ConsoleError("project_path_missing", f"项目目录不存在: {root}")
        root = root.resolve()
        evidence = pc.project_code_evidence(root)
        if not evidence.get("has_project_code"):
            raise ConsoleError(
                "project_code_required",
                "所选目录不包含项目源码（空目录或仅含交接材料），不能作为真实项目关联。",
            )
        identity = us.resolve_project_identity([str(root)])
        if identity is None:
            raise ConsoleError("project_path_missing", f"无法解析项目目录: {root}")
        now = now_iso()

        def _write(con):
            row = con.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise ConsoleError("not_found", f"找不到会话: {session_id}")
            if row["project_id"]:
                raise ConsoleError("already_linked", "该会话已经关联项目；本功能只用于无项目历史会话。")
            project, created = us.find_or_create_project(con, identity, now)
            cwd = row["cwd"] if "cwd" in row.keys() else None
            cwd_key = us.path_key(cwd) if cwd else ""
            root_key = project.get("root_key") or identity["root_key"]
            cwd_match = bool(cwd_key and us._path_under(cwd_key, root_key))
            source_value = str(row["source"] or "")
            source_session_id = str(row["source_session_id"] or "")
            metadata = _loads(row["metadata_json"], {}) or {}
            link = {
                "kind": "manual_project_link",
                "linked_at": now,
                "linked_by": "user_manual",
                "source": {
                    "kind": source_value,
                    "source_session_id": source_session_id,
                    "recording_status": (
                        "native_source_recorded"
                        if source_value and (source_session_id or row["id"])
                        else "source_incomplete"
                    ),
                    "cwd": cwd,
                    "note": "会话原始来源与消息内容保持不变；未从原始来源重新抓取或改写。",
                },
                "project": {
                    "project_id": project["id"],
                    "name": project.get("name"),
                    "root_path": project.get("root_path"),
                    "root_key": root_key,
                    "identity_kind": project.get("identity_kind"),
                    "git_root": project.get("git_root"),
                    "git_origin_url": project.get("git_origin_url"),
                },
                "verification": {
                    "source_attribution": (
                        "native_source_recorded"
                        if source_value and (source_session_id or row["id"])
                        else "incomplete"
                    ),
                    "project_ownership": (
                        "cwd_matches_project" if cwd_match else "user_declared_unverified"
                    ),
                    "verified": cwd_match,
                    "match_basis": "original_cwd_under_project" if cwd_match else "user_manual_selection",
                    "project_path_exists": True,
                    "project_code_present": True,
                    "note": (
                        "原始会话 cwd 位于所选项目内，归属匹配；来源仍以原始记录为准。"
                        if cwd_match
                        else "用户手动关联；原始会话未记录 cwd 或 cwd 不在所选项目内，项目归属标记为未核验。"
                    ),
                },
            }
            metadata["manual_project_link"] = link
            limitations = _loads(row["limitations_json"], []) or []
            limitations = [item for item in limitations if "未关联项目" not in str(item)]
            limitations.append("已由用户手动关联真实项目；关联来源与项目归属核验状态见 metadata.manual_project_link")
            con.execute(
                "UPDATE sessions SET project_id=?, metadata_json=?, limitations_json=?, updated_at=? WHERE id=?",
                (
                    project["id"],
                    json.dumps(metadata, ensure_ascii=False),
                    json.dumps(limitations, ensure_ascii=False),
                    now,
                    session_id,
                ),
            )
            con.execute("UPDATE messages SET project_id=? WHERE session_id=?", (project["id"], session_id))
            return {
                "session_id": session_id,
                "project": {
                    "id": project["id"],
                    "name": project.get("name"),
                    "root_path": project.get("root_path"),
                    "root_key": root_key,
                    "identity_kind": project.get("identity_kind"),
                    "git_root": project.get("git_root"),
                    "git_origin_url": project.get("git_origin_url"),
                },
                "project_created": bool(created),
                "manual_project_link": link,
            }

        try:
            return us.run_write(self.db, _write, ensure=False)
        except ConsoleError:
            raise
        except sqlite3.Error as exc:
            raise ConsoleError("link_failed", f"关联项目失败: {exc}") from exc

    # ------------------------------------------------------------------
    # transfers + job history
    # ------------------------------------------------------------------
    def _record_transfer(
        self,
        kind: str,
        *,
        project_id=None,
        source=None,
        target=None,
        status="success",
        detail: dict | None = None,
    ) -> str | None:
        transfer_id = "tr_" + uuid.uuid4().hex[:12]
        now = now_iso()
        payload = {"kind": kind}
        payload.update(detail or {})
        try:
            def _write(con):
                con.execute(
                    "INSERT INTO transfers(id, project_id, source, target, status, detail_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        transfer_id,
                        project_id,
                        source,
                        target,
                        status,
                        json.dumps(payload, ensure_ascii=False),
                        now,
                        now,
                    ),
                )

            us.run_write(self.db, _write, ensure=False)
            return transfer_id
        except Exception:  # noqa: BLE001 - recording history must not break jobs
            return None

    def transfers(self, body: dict | None = None) -> dict:
        self._ensure()
        limit = _safe_limit((body or {}).get("limit"), default=200, maximum=500)
        con = None
        rows = []
        try:
            con = us.connect_readonly(self.db)
            rows = con.execute(
                "SELECT * FROM transfers ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            if con is not None:
                con.close()
        items = []
        for row in rows:
            item = dict(row)
            detail = _loads(item.pop("detail_json", "{}"), {})
            item["detail"] = detail
            item["kind"] = detail.get("kind") or "transfer"
            item["kind_label"] = {
                "export_sessions": "导出会话上下文包",
                "import_sessions": "导入会话上下文包",
                "switch_tool": "跨工具一键切换",
                "portable_package": "生成通用交接包",
                "portable_restore": "跨设备恢复交接包",
                "db_maintenance": "数据库备份与恢复",
                "config_backup": "配置备份与回滚",
            }.get(item["kind"], item["kind"])
            items.append(item)
        return {"items": items, "count": len(items)}

    def activity(self, body: dict | None = None) -> dict:
        limit = _safe_limit((body or {}).get("limit"), default=50, maximum=200)
        if not self.log_path.is_file():
            return {"items": [], "count": 0, "log_path": str(self.log_path)}
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        items = []
        completed_keys: set[str] = set()
        for line in reversed(lines):
            if len(items) >= limit:
                break
            try:
                record = json.loads(line)
            except ValueError:
                continue
            action = str(record.get("action") or "")
            if action not in ACTIVITY_ACTIONS:
                continue
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            history = payload.get("history") if isinstance(payload.get("history"), dict) else {}
            paths = history.get("paths") if isinstance(history.get("paths"), dict) else {}
            path_hint = ""
            for key in ("output", "workspace", "materials", "passport", "path", "out", "out_path", "bundle", "repo", "workspace_root"):
                value = paths.get(key) if key in paths else payload.get(key)
                if isinstance(value, str) and value:
                    path_hint = value
                    break
            if history:
                operation_key = str(history.get("operation_key") or "")
                status = str(history.get("status") or "")
                if status.startswith("pending") and operation_key and operation_key in completed_keys:
                    continue
                if operation_key and status == "completed":
                    completed_keys.add(operation_key)
            items.append(
                {
                    "at": record.get("at"),
                    "action": action,
                    "action_label": ACTIVITY_ACTIONS[action],
                    "result": record.get("result"),
                    "detail": record.get("detail"),
                    "path": path_hint,
                    "history": history,
                    "legacy": not action.startswith("unified/"),
                }
            )
        return {"items": items, "count": len(items), "log_path": str(self.log_path)}

    def _table_count(self, table: str) -> int:
        if table not in ("projects", "project_roots", "sources", "sessions", "messages", "events", "tool_calls", "transfers"):
            return 0
        con = None
        try:
            con = us.connect_readonly(self.db)
            return int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] or 0)
        except sqlite3.Error:
            return 0
        finally:
            if con is not None:
                con.close()

    def overview(self) -> dict:
        self._ensure()
        self._ensure_hooks_current()
        self._sync_trae_outbox(auto_index=True)
        if not ud.list_sources(self.db):
            try:
                ud.detect_and_record(self.db, **self._scan_kwargs())
            except Exception:  # noqa: BLE001 - overview still opens with real DB state
                pass
        status = ud.get_status(self.db)
        projects = self._projects_with_details()
        recent_sessions = ud.list_sessions(self.db, limit=8)
        for item in recent_sessions:
            item["source_label"] = self.source_label(item["source"])
        views, extras = self._source_views()
        jobs = self.list_jobs({"limit": 12})["jobs"]
        active_jobs = [job for job in jobs if job["status"] in ACTIVE_JOB_STATUSES or job.get("cancel_requested") and job["status"] in ACTIVE_JOB_STATUSES]
        tables = dict(status.get("tables") or {})
        counts = {
            "projects": len(projects),
            "sessions": int(tables.get("sessions") or 0),
            "messages": int(tables.get("messages") or 0),
            "tool_calls": int(tables.get("tool_calls") or 0),
            "events": int(tables.get("events") or 0),
            "transfers": int(tables.get("transfers") or self._table_count("transfers")),
            "sources_connected": sum(
                1 for view in views if view["connection_state"] == "recording"
            ),
        }
        settings = status.get("capture_settings") or ud.get_capture_settings(self.db)
        return {
            "db": str(self.db),
            "initialized": bool(status.get("initialized")),
            "schema_version": status.get("schema_version"),
            "db_size_bytes": status.get("db_size_bytes"),
            "counts": counts,
            "sources": views,
            "extra_sources": extras,
            "capture_settings": settings,
            "recent_projects": projects[:6],
            "recent_sessions": recent_sessions,
            "recent_jobs": jobs,
            "active_jobs": active_jobs,
            "recent_transfers": self.transfers({"limit": 5})["items"],
            "recent_activity": self.activity({"limit": 8})["items"],
            "data_layer_version": status.get("data_layer_version") or us.DATA_LAYER_VERSION,
            "defaults": {
                "export_path": str(
                    Path.home()
                    / "Documents"
                    / f"agenttransfer-sessions-{time.strftime('%Y%m%d-%H%M%S')}.json"
                ),
                "import_dir": str(Path.home()),
            },
        }

    # ------------------------------------------------------------------
    # background actions: scan / export / import
    # ------------------------------------------------------------------
    def start_scan(self, body: dict | None = None) -> dict:
        self._ensure()
        self._ensure_hooks_current()
        self._sync_trae_outbox()
        body = body or {}
        requested = body.get("sources")
        order = self._source_order()
        if requested is None:
            source_list = list(order)
        elif isinstance(requested, str):
            source_list = [requested]
        elif isinstance(requested, list):
            source_list = [str(item) for item in requested]
        else:
            raise ConsoleError("bad_request", "sources 必须是数组或字符串")
        invalid = [item for item in source_list if item not in order]
        if invalid or not source_list:
            raise ConsoleError("bad_request", "来源列表无效: " + ", ".join(invalid or ["空"]))
        max_sessions = _safe_limit(body.get("max_sessions"), default=200, maximum=1000)
        include_hidden = bool(body.get("include_hidden"))
        request = {
            "sources": source_list,
            "max_sessions": max_sessions,
            "include_hidden": include_hidden,
        }

        def runner(ctx: JobContext) -> dict:
            index_map = {source: idx for idx, source in enumerate(source_list)}
            ctx.update(stage="prepare", message="准备扫描来源会话", percent=1)

            def on_progress(event: dict) -> None:
                if ctx.cancelled:
                    return
                source = event.get("source")
                idx = index_map.get(source, 0)
                fraction = 0.0
                stage = event.get("stage") or "scan"
                if stage == "source_done":
                    fraction = 1.0
                elif stage == "index_session":
                    current = event.get("current")
                    total = event.get("total")
                    if isinstance(current, int) and isinstance(total, int) and total > 0:
                        fraction = max(0.0, min(0.99, current / total))
                percent = ((idx + fraction) / max(1, len(source_list))) * 100
                ctx.update(
                    stage=stage,
                    message=event.get("message") or "",
                    current=event.get("current"),
                    total=event.get("total"),
                    percent=min(99, int(percent)),
                )

            report = ud.scan_all(
                self.db,
                sources=source_list,
                max_sessions=max_sessions,
                include_hidden=include_hidden,
                progress=on_progress,
                cancel_event=ctx.cancel_event,
                **self._scan_kwargs(),
            )
            sources_report = report.get("sources") or {}
            summary = {}
            for source, item in sources_report.items():
                summary[source] = {
                    "scan_status": item.get("scan_status"),
                    "detect_status": item.get("detect_status"),
                    "sessions_found": item.get("sessions_found"),
                    "sessions_indexed": item.get("sessions_indexed"),
                    "sessions_skipped": item.get("sessions_skipped"),
                    "messages_indexed": item.get("messages_indexed"),
                    "tool_calls_indexed": item.get("tool_calls_indexed"),
                    "events_indexed": item.get("events_indexed"),
                    "projects_created": item.get("projects_created"),
                    "projects_associated": item.get("projects_associated"),
                    "skipped_reasons": item.get("skipped_reasons") or {},
                    "errors": item.get("errors") or [],
                }
            cancelled = bool(ctx.cancelled or (report.get("totals") or {}).get("cancelled"))
            if cancelled:
                ctx.update(stage="cancelled", message="扫描已取消，已索引部分已保留", percent=None)
            else:
                totals = report.get("totals") or {}
                ctx.update(
                    stage="done",
                    message=(
                        f"扫描完成：会话 {totals.get('sessions_indexed', 0)}，"
                        f"消息 {totals.get('messages_indexed', 0)}，"
                        f"错误 {totals.get('errors', 0)}"
                    ),
                    percent=100,
                )
            return {
                "db": str(self.db),
                "sources_scanned": list(sources_report.keys()),
                "summary": summary,
                "totals": report.get("totals") or {},
                "cancelled": cancelled,
                "started_at": report.get("started_at"),
                "finished_at": report.get("finished_at"),
            }

        label = "扫描会话来源" if len(source_list) > 1 else f"扫描 {self.source_label(source_list[0])}"
        snapshot = self._launch("scan", label, request, runner)
        return {"job_id": snapshot["id"], "job": snapshot}

    def _safe_out_path(self, raw) -> Path:
        text = str(raw or "").strip().strip('"')
        if not text:
            raise ConsoleError("bad_request", "缺少导出文件路径")
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if path.exists() and path.is_dir():
            raise ConsoleError("bad_request", "导出路径是目录，请选择具体的 JSON 文件")
        return path

    def start_export(self, body: dict) -> dict:
        self._ensure()
        body = body or {}
        raw_ids = body.get("session_ids")
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ConsoleError("bad_request", "请至少选择一个会话")
        session_ids = []
        for item in raw_ids:
            text = str(item or "").strip()
            if text and text not in session_ids:
                session_ids.append(text)
        if not session_ids:
            raise ConsoleError("bad_request", "请至少选择一个会话")
        target = self._safe_out_path(body.get("path") or body.get("out_path"))
        redaction_mode = str(body.get("redaction_mode") or "raw").strip().lower()
        if redaction_mode not in ("raw", "redacted"):
            raise ConsoleError("bad_request", "redaction_mode 必须是 raw 或 redacted")
        request = {"session_ids": session_ids, "path": str(target), "redaction_mode": redaction_mode}

        def runner(ctx: JobContext) -> dict:
            base_detail = {
                "job_id": ctx.job_id,
                "session_ids": session_ids,
                "out_path": str(target),
            }
            temp_path = target.with_name(
                f"{target.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}"
            )
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                total = len(session_ids)
                ctx.update(
                    stage="prepare",
                    message=f"准备导出 {total} 个会话",
                    current=0,
                    total=total,
                    percent=0,
                )
                sessions = []
                sources_used = set()
                project_ids = set()
                message_total = 0
                tool_total = 0
                for index, session_id in enumerate(session_ids):
                    ctx.check_cancelled()
                    ctx.update(
                        stage="collect",
                        message=f"正在读取会话 {index + 1}/{total}",
                        current=index,
                        total=total,
                    )
                    try:
                        data = ud.export_context(self.db, session_id)
                    except us.NotFoundError as exc:
                        raise ConsoleError("not_found", f"会话不存在: {session_id}") from exc
                    session = data.get("session") or {}
                    messages = data.get("messages") or []
                    tool_calls = data.get("tool_calls") or []
                    entry = {
                        "session": session,
                        "project": data.get("project"),
                        "messages": messages,
                        "tool_calls": tool_calls,
                        "limitations": data.get("limitations") or [],
                    }
                    sessions.append(entry)
                    sources_used.add(str(session.get("source") or ""))
                    if session.get("project_id"):
                        project_ids.add(str(session["project_id"]))
                    message_total += len(messages)
                    tool_total += len(tool_calls)
                    ctx.update(
                        stage="collect",
                        message=f"已读取 {index + 1}/{total}：{session.get('title') or session_id}",
                        current=index + 1,
                        total=total,
                    )
                ctx.check_cancelled()
                ctx.update(
                    stage="redact",
                    message="正在执行导出前敏感信息检查",
                    current=total,
                    total=total,
                )
                if redaction_mode == "redacted":
                    redacted_out = rel.redact_structure({"sessions": sessions}, path="export")
                    sessions = redacted_out["value"]["sessions"]
                    for entry in sessions:
                        for message in entry.get("messages") or []:
                            if isinstance(message, dict) and isinstance(message.get("content"), str):
                                message["content_hash"] = ud.content_hash(message["content"])
                    redaction_report = rel.build_redaction_report(
                        "redacted",
                        applied=True,
                        counts=redacted_out["counts"],
                        findings=redacted_out["findings"],
                    )
                else:
                    scanned = rel.scan_structure({"sessions": sessions}, path="export")
                    redaction_report = rel.build_redaction_report(
                        "raw",
                        applied=False,
                        counts=scanned["counts"],
                        findings=scanned["findings"],
                    )
                export_warnings = []
                if redaction_report["applied"] and redaction_report["findings_count"]:
                    export_warnings.append("sensitive_information_redacted")
                if not redaction_report["applied"] and redaction_report["findings_count"]:
                    export_warnings.append("raw_export_contains_sensitive_information")
                ctx.update(
                    stage="write",
                    message="正在写入会话上下文包",
                    current=total,
                    total=total,
                )
                exported_at = now_iso()
                package = {
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "app": "AgentTransfer",
                    "exported_at": exported_at,
                    "redaction": redaction_report,
                    "warnings": export_warnings,
                    "totals": {
                        "sessions": len(sessions),
                        "messages": message_total,
                        "tool_calls": tool_total,
                    },
                    "sessions": sessions,
                }
                with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
                    json.dump(package, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    try:
                        os.fsync(handle.fileno())
                    except OSError:
                        pass
                ctx.check_cancelled()
                os.replace(temp_path, target)
                digest = sha256_file(target)
                size_bytes = target.stat().st_size
                source_name = (
                    next(iter(sources_used)) if len(sources_used) == 1 else "mixed"
                )
                project_id = next(iter(project_ids)) if len(project_ids) == 1 else None
                result = {
                    "path": str(target),
                    "sha256": digest,
                    "size_bytes": size_bytes,
                    "exported_at": exported_at,
                    "totals": package["totals"],
                    "sessions": [
                        {
                            "id": (item.get("session") or {}).get("id"),
                            "title": (item.get("session") or {}).get("title"),
                            "source": (item.get("session") or {}).get("source"),
                            "messages": len(item.get("messages") or []),
                            "tool_calls": len(item.get("tool_calls") or []),
                        }
                        for item in sessions
                    ],
                    "schema_version": BUNDLE_SCHEMA_VERSION,
                    "redaction": {
                        "mode": redaction_report["mode"],
                        "applied": redaction_report["applied"],
                        "findings_count": redaction_report["findings_count"],
                        "counts": redaction_report["counts"],
                    },
                    "warnings": export_warnings,
                }
                detail = dict(base_detail)
                detail.update(
                    {
                        "sha256": digest,
                        "size_bytes": size_bytes,
                        "totals": package["totals"],
                        "exported_at": exported_at,
                        "redaction": result["redaction"],
                        "warnings": export_warnings,
                    }
                )
                self._record_transfer(
                    "export_sessions",
                    project_id=project_id,
                    source=source_name,
                    target=str(target),
                    status="success",
                    detail=detail,
                )
                ctx.update(
                    stage="done",
                    message=f"已导出 {len(sessions)} 个会话到 {target}",
                    percent=100,
                )
                return result
            except JobCancelled:
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass
                self._record_transfer(
                    "export_sessions",
                    source=None,
                    target=str(target),
                    status="cancelled",
                    detail={**base_detail, "error": "用户取消"},
                )
                raise
            except Exception as exc:  # noqa: BLE001
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass
                self._record_transfer(
                    "export_sessions",
                    source=None,
                    target=str(target),
                    status="failed",
                    detail={**base_detail, "error": _error_dict(exc)},
                )
                raise

        snapshot = self._launch("export_sessions", "导出选中会话", request, runner)
        return {"job_id": snapshot["id"], "job": snapshot}

    @staticmethod
    def _extract_import_entries(document) -> list[dict]:
        if isinstance(document, list):
            entries = document
        elif isinstance(document, dict):
            if isinstance(document.get("sessions"), list):
                entries = document["sessions"]
            elif document.get("messages") is not None and (
                document.get("session") is not None
                or document.get("source_session_id")
                or document.get("source")
            ):
                entries = [document]
            else:
                entries = []
        else:
            entries = []
        valid = [entry for entry in entries if isinstance(entry, dict)]
        return valid

    @staticmethod
    def _import_bundle(entry: dict, index: int, source_path: Path, file_sha: str, size: int) -> dict:
        session = entry.get("session") if isinstance(entry.get("session"), dict) else {}
        original_source = str(
            session.get("source") or entry.get("source") or "unknown"
        )
        original_sid = str(
            session.get("source_session_id")
            or entry.get("source_session_id")
            or session.get("id")
            or f"session-{index + 1}"
        )
        raw_messages = entry.get("messages") if isinstance(entry.get("messages"), list) else []
        raw_tools = entry.get("tool_calls") if isinstance(entry.get("tool_calls"), list) else []
        messages = []
        for pos, raw in enumerate(raw_messages):
            if not isinstance(raw, dict):
                continue
            role = str(raw.get("role") or "")
            content = raw.get("content")
            if role not in ("user", "assistant", "system") or not isinstance(content, str):
                continue
            messages.append(
                {
                    "seq": raw.get("seq") if isinstance(raw.get("seq"), int) else pos + 1,
                    "role": role,
                    "content": content,
                    "timestamp": raw.get("timestamp"),
                    "capture_method": raw.get("capture_method") or "imported_bundle",
                    "capture_status": raw.get("capture_status") or "captured",
                    "source_message_id": raw.get("source_message_id"),
                    "content_hash": raw.get("content_hash"),
                    "attachments": raw.get("attachments")
                    if isinstance(raw.get("attachments"), list)
                    else [],
                    "limitations": raw.get("limitations")
                    if isinstance(raw.get("limitations"), list)
                    else [],
                    "source_ref": raw.get("source_ref")
                    if isinstance(raw.get("source_ref"), dict)
                    else {},
                    "turn_index": raw.get("turn_index"),
                }
            )
        tool_calls = []
        for pos, raw in enumerate(raw_tools):
            if not isinstance(raw, dict):
                continue
            tool_calls.append(
                {
                    "seq": raw.get("seq") if isinstance(raw.get("seq"), int) else pos + 1,
                    "source_call_id": raw.get("source_call_id"),
                    "name": str(raw.get("name") or "unknown"),
                    "arguments": raw.get("arguments")
                    if isinstance(raw.get("arguments"), dict)
                    else {},
                    "result_excerpt": raw.get("result_excerpt")
                    if isinstance(raw.get("result_excerpt"), str)
                    else None,
                    "result_source": raw.get("result_source") or "none",
                    "status": raw.get("status") or "unknown",
                    "timestamp": raw.get("timestamp"),
                    "limitations": raw.get("limitations")
                    if isinstance(raw.get("limitations"), list)
                    else [],
                    "metadata": raw.get("metadata")
                    if isinstance(raw.get("metadata"), dict)
                    else {},
                }
            )
        project = entry.get("project") if isinstance(entry.get("project"), dict) else {}
        candidates = []
        for value in (project.get("root_path"), session.get("cwd")):
            if isinstance(value, str) and value.strip():
                candidates.append(value)
        if not candidates and isinstance(entry.get("project_candidates"), list):
            candidates = [str(v) for v in entry["project_candidates"] if isinstance(v, str)]
        limitations = []
        if isinstance(entry.get("limitations"), list):
            limitations.extend(str(item) for item in entry["limitations"] if item)
        if isinstance(session.get("limitations"), list):
            limitations.extend(str(item) for item in session["limitations"] if item)
        limitations.append(f"从会话上下文包导入：{source_path.name}")
        title = str(session.get("title") or session.get("preview") or f"导入会话 {index + 1}")
        metadata = {
            "imported": True,
            "original_source": original_source,
            "original_session_id": original_sid,
            "imported_from": str(source_path),
            "imported_file_sha256": file_sha,
            "imported_at": now_iso(),
            "original_project_name": project.get("name"),
            "original_project_path": project.get("root_path"),
            "original_session_metadata": session.get("metadata")
            if isinstance(session.get("metadata"), dict)
            else {},
        }
        return {
            "source": IMPORTED_SOURCE,
            "source_session_id": f"{original_source}:{original_sid}",
            "title": title,
            "title_source": session.get("title_source") or "imported",
            "preview": session.get("preview") or "",
            "cwd": session.get("cwd"),
            "project_candidates": candidates,
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
            "capture_method": "imported_bundle",
            "capture_status": session.get("capture_status") or "captured",
            "source_path": str(source_path),
            "source_sha256": file_sha,
            "source_size": size,
            "record_count": len(messages) + len(tool_calls),
            "metadata": metadata,
            "limitations": limitations,
            "messages": messages,
            "tool_calls": tool_calls,
            "events": [],
        }

    def start_import(self, body: dict) -> dict:
        self._ensure()
        raw_path = str((body or {}).get("path") or "").strip().strip('"')
        if not raw_path:
            raise ConsoleError("bad_request", "请选择要导入的会话上下文包（JSON 文件）")
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if not path.is_file():
            raise ConsoleError("not_found", f"导入文件不存在: {path}")
        request = {"path": str(path)}

        def runner(ctx: JobContext) -> dict:
            base_detail = {"job_id": ctx.job_id, "path": str(path)}
            try:
                if path.stat().st_size > 200 * 1024 * 1024:
                    raise ConsoleError("too_large", "导入文件超过 200 MB，请拆分后再导入")
                ctx.update(stage="read", message=f"正在读取 {path.name}", percent=5)
                file_sha = sha256_file(path)
                size = path.stat().st_size
                try:
                    raw_text = path.read_text(encoding="utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise ConsoleError("bad_package", "导入文件不是 UTF-8 JSON 文本") from exc
                try:
                    document = json.loads(raw_text)
                except ValueError as exc:
                    raise ConsoleError("bad_package", "导入文件不是合法 JSON") from exc
                entries = self._extract_import_entries(document)
                if not entries:
                    raise ConsoleError(
                        "bad_package",
                        "文件不是 AgentTransfer 会话上下文包（缺少 sessions 或 messages）",
                    )
                ctx.check_cancelled()
                total = len(entries)
                ctx.update(
                    stage="import",
                    message=f"发现 {total} 个待导入会话",
                    current=0,
                    total=total,
                )
                imported = []
                skipped = []
                duplicates = []
                messages_count = 0
                tools_count = 0

                def _existing_imported(source_session_id: str):
                    con = None
                    try:
                        con = us.connect_readonly(self.db)
                        row = con.execute(
                            "SELECT id, metadata_json FROM sessions WHERE source=? AND source_session_id=?",
                            (IMPORTED_SOURCE, source_session_id),
                        ).fetchone()
                        if row is None:
                            return None
                        return {
                            "id": row["id"],
                            "metadata": _loads(row["metadata_json"], {}),
                        }
                    except sqlite3.Error:
                        return None
                    finally:
                        if con is not None:
                            con.close()

                for index, entry in enumerate(entries):
                    ctx.check_cancelled()
                    ctx.update(
                        stage="import",
                        message=f"正在导入会话 {index + 1}/{total}",
                        current=index,
                        total=total,
                    )
                    bundle = self._import_bundle(entry, index, path, file_sha, size)
                    existing = _existing_imported(bundle["source_session_id"])
                    if existing is not None:
                        duplicate = {
                            "source_session_id": bundle["source_session_id"],
                            "reason": "duplicate_import_protected",
                            "existing_session_id": existing["id"],
                            "existing_imported_file_sha256": existing["metadata"].get(
                                "imported_file_sha256"
                            ),
                            "same_file": existing["metadata"].get("imported_file_sha256") == file_sha,
                        }
                        duplicates.append(duplicate)
                        skipped.append(
                            {
                                "source_session_id": bundle["source_session_id"],
                                "reason": "duplicate_import_protected",
                                "existing_session_id": existing["id"],
                            }
                        )
                        ctx.update(
                            stage="import",
                            message=f"跳过重复导入会话 {index + 1}/{total}（保留已有接手记录）",
                            current=index + 1,
                            total=total,
                        )
                        continue
                    result = ud.index_bundle(self.db, bundle)
                    if result.get("stored"):
                        messages_count += int(result.get("messages") or 0)
                        tools_count += int(result.get("tool_calls") or 0)
                        imported.append(
                            {
                                "id": result.get("session_id"),
                                "source": IMPORTED_SOURCE,
                                "source_session_id": bundle["source_session_id"],
                                "title": bundle["title"],
                                "messages": int(result.get("messages") or 0),
                                "tool_calls": int(result.get("tool_calls") or 0),
                                "original_source": bundle["metadata"]["original_source"],
                                "original_session_id": bundle["metadata"][
                                    "original_session_id"
                                ],
                            }
                        )
                    else:
                        skipped.append(
                            {
                                "source_session_id": bundle["source_session_id"],
                                "reason": result.get("reason") or "skipped",
                            }
                        )
                    ctx.update(
                        stage="import",
                        message=f"已处理 {index + 1}/{total}",
                        current=index + 1,
                        total=total,
                    )
                totals = {
                    "input_sessions": total,
                    "imported_sessions": len(imported),
                    "skipped_sessions": len(skipped),
                    "duplicate_protected_sessions": len(duplicates),
                    "messages": messages_count,
                    "tool_calls": tools_count,
                }
                duplicate_protection = {
                    "enabled": True,
                    "policy": "skip_existing_imported_session",
                    "duplicates": duplicates,
                }
                result_doc = {
                    "path": str(path),
                    "sha256": file_sha,
                    "size_bytes": size,
                    "totals": totals,
                    "sessions": imported,
                    "skipped": skipped,
                    "skipped_reasons": _count_reasons(skipped),
                    "duplicate_protection": duplicate_protection,
                }
                detail = dict(base_detail)
                detail.update(
                    {
                        "sha256": file_sha,
                        "size_bytes": size,
                        "totals": totals,
                        "imported_session_ids": [item["id"] for item in imported],
                        "duplicate_protection": duplicate_protection,
                    }
                )
                self._record_transfer(
                    "import_sessions",
                    project_id=None,
                    source=IMPORTED_SOURCE,
                    target=str(path),
                    status="success",
                    detail=detail,
                )
                ctx.update(
                    stage="done",
                    message=(
                        f"导入完成：{len(imported)} 个会话，消息 {messages_count}，"
                        f"跳过 {len(skipped)}"
                    ),
                    percent=100,
                )
                return result_doc
            except JobCancelled:
                self._record_transfer(
                    "import_sessions",
                    source=IMPORTED_SOURCE,
                    target=str(path),
                    status="cancelled",
                    detail={**base_detail, "error": "用户取消"},
                )
                raise
            except Exception as exc:  # noqa: BLE001
                self._record_transfer(
                    "import_sessions",
                    source=IMPORTED_SOURCE,
                    target=str(path),
                    status="failed",
                    detail={**base_detail, "error": _error_dict(exc)},
                )
                raise

        snapshot = self._launch("import_sessions", "导入会话上下文包", request, runner)
        return {"job_id": snapshot["id"], "job": snapshot}

    # ------------------------------------------------------------------
    # development memory & evidence (phase 23)
    # ------------------------------------------------------------------
    def _memory_project_id(self, body: dict | None):
        raw = (body or {}).get("project_id")
        if raw in (None, ""):
            return None
        return str(raw)

    def memory(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        try:
            return dm.get_memory_view(
                self.db,
                project_id=self._memory_project_id(body),
                status=str(body.get("status") or "") or None,
                kind=str(body.get("kind") or "") or None,
                query=str(body.get("query") or "") or None,
            )
        except dm.MemoryError as exc:
            raise ConsoleError(exc.code, exc.message) from exc

    def extract_memory(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        session_ids = body.get("session_ids")
        if session_ids is not None:
            if not isinstance(session_ids, list) or not all(isinstance(item, str) for item in session_ids):
                raise ConsoleError("bad_request", "session_ids 必须是字符串数组")
        try:
            return dm.extract_memory(
                self.db,
                project_id=self._memory_project_id(body),
                session_ids=session_ids,
            )
        except dm.MemoryError as exc:
            raise ConsoleError(exc.code, exc.message) from exc

    def update_memory(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        entity_type = str(body.get("entity_type") or "")
        entity_id = str(body.get("id") or body.get("entity_id") or "")
        patch = body.get("patch")
        if entity_type not in ("requirement", "decision", "task"):
            raise ConsoleError("bad_request", "entity_type 只能是 requirement / decision / task")
        if not entity_id:
            raise ConsoleError("bad_request", "缺少要更新的记忆条目 id")
        if not isinstance(patch, dict):
            raise ConsoleError("bad_request", "patch 必须是 JSON 对象")
        try:
            if entity_type == "requirement":
                item = dm.update_requirement(self.db, entity_id, patch)
            elif entity_type == "decision":
                item = dm.update_decision(self.db, entity_id, patch)
            else:
                item = dm.update_task(self.db, entity_id, patch)
        except dm.MemoryError as exc:
            raise ConsoleError(exc.code, exc.message) from exc
        return {"entity_type": entity_type, "item": item}

    def resolve_memory_conflict(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        conflict_id = str(body.get("conflict_id") or body.get("id") or "")
        if not conflict_id:
            raise ConsoleError("bad_request", "缺少冲突 id")
        chosen_id = body.get("chosen_id")
        chosen_id = str(chosen_id) if chosen_id not in (None, "") else None
        resolution = body.get("resolution")
        resolution = str(resolution) if resolution not in (None, "") else None
        note = body.get("note")
        note = str(note) if note not in (None, "") else None
        try:
            conflict = dm.resolve_conflict(
                self.db,
                conflict_id,
                chosen_id=chosen_id,
                resolution=resolution,
                note=note,
            )
        except dm.MemoryError as exc:
            raise ConsoleError(exc.code, exc.message) from exc
        return {"conflict": conflict}

    def memory_context(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        mode = str(body.get("mode") or "standard")
        max_tokens_raw = body.get("max_tokens")
        max_tokens = None
        if max_tokens_raw not in (None, ""):
            if isinstance(max_tokens_raw, bool):
                raise ConsoleError("bad_request", "max_tokens 必须是正整数或留空")
            try:
                max_tokens = int(max_tokens_raw)
            except (TypeError, ValueError) as exc:
                raise ConsoleError("bad_request", "max_tokens 必须是正整数或留空") from exc
            if max_tokens <= 0:
                raise ConsoleError("bad_request", "max_tokens 必须是正整数或留空")
        recent_raw = body.get("recent_messages", dm.DEFAULT_RECENT_MESSAGES)
        if isinstance(recent_raw, bool):
            raise ConsoleError("bad_request", "recent_messages 必须是非负整数")
        try:
            recent_messages = int(recent_raw) if recent_raw not in (None, "") else dm.DEFAULT_RECENT_MESSAGES
        except (TypeError, ValueError) as exc:
            raise ConsoleError("bad_request", "recent_messages 必须是非负整数") from exc
        if recent_messages < 0:
            raise ConsoleError("bad_request", "recent_messages 必须是非负整数")
        session_ids = body.get("session_ids")
        if session_ids is not None:
            if not isinstance(session_ids, list) or not all(isinstance(item, str) for item in session_ids):
                raise ConsoleError("bad_request", "session_ids 必须是字符串数组")
        try:
            return dm.build_context_bundle(
                self.db,
                mode=mode,
                project_id=self._memory_project_id(body),
                session_ids=session_ids,
                max_tokens=max_tokens,
                recent_messages=recent_messages,
            )
        except dm.MemoryError as exc:
            raise ConsoleError(exc.code, exc.message) from exc

    # ------------------------------------------------------------------
    # one-click local AI switch (phase 24)
    # ------------------------------------------------------------------
    @staticmethod
    def _switch_source(body: dict) -> str:
        return str(body.get("source") or body.get("from_tool") or "").strip()

    @staticmethod
    def _switch_target(body: dict) -> str:
        return str(body.get("target") or body.get("to_tool") or "").strip()

    def _switch_common(self, body: dict) -> dict:
        session_ids = body.get("session_ids")
        if session_ids is not None and (
            not isinstance(session_ids, list)
            or not all(isinstance(item, str) for item in session_ids)
        ):
            raise ConsoleError("bad_request", "session_ids 必须是字符串数组")
        repo = body.get("repo")
        if repo is not None and not isinstance(repo, str):
            raise ConsoleError("bad_request", "repo 必须是字符串路径")
        context_options = body.get("context_options")
        if context_options is not None and not isinstance(context_options, dict):
            raise ConsoleError("bad_request", "context_options 必须是对象")
        planned_switch_id = body.get("planned_switch_id")
        if planned_switch_id is not None and not isinstance(planned_switch_id, str):
            raise ConsoleError("bad_request", "planned_switch_id 必须是字符串")
        return {
            "project_id": str(body.get("project_id") or "").strip() or None,
            "source": self._switch_source(body) or None,
            "target": self._switch_target(body) or None,
            "session_ids": session_ids or [],
            "repo": repo.strip() if isinstance(repo, str) and repo.strip() else None,
            "context_mode": str(body.get("context_mode") or "standard"),
            "max_tokens": body.get("max_tokens"),
            "context_options": context_options,
            "planned_switch_id": planned_switch_id,
        }

    def switch_options(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        try:
            return sw.get_switch_options(
                self.db,
                project_id=str(body.get("project_id") or "").strip() or None,
            )
        except sw.SwitchError as exc:
            raise ConsoleError(exc.code, exc.message) from exc

    def switch_preview(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        common = self._switch_common(body)
        execute_native = body.get("execute_native", True)
        if not isinstance(execute_native, bool):
            raise ConsoleError("bad_request", "execute_native 必须是布尔值")
        try:
            return sw.preview_switch(
                self.db,
                project_id=common["project_id"],
                source=common["source"],
                target=common["target"],
                session_ids=common["session_ids"],
                context_mode=common["context_mode"],
                max_tokens=common["max_tokens"],
                repo=common["repo"],
                execute_native=execute_native,
                context_options=common.get("context_options"),
                planned_switch_id=common.get("planned_switch_id"),
                runtime=self.runtime,
            )
        except sw.SwitchError as exc:
            raise ConsoleError(exc.code, exc.message) from exc

    def switch_run(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        common = self._switch_common(body)
        execute_native = body.get("execute_native", True)
        dry_run = body.get("dry_run", False)
        accept_git_snapshot = body.get("accept_git_snapshot", True)
        open_workspace = body.get("open", False)
        arm_trae_hooks = body.get("arm_trae_hooks", False)
        for name, value in (
            ("execute_native", execute_native),
            ("dry_run", dry_run),
            ("accept_git_snapshot", accept_git_snapshot),
            ("open", open_workspace),
            ("arm_trae_hooks", arm_trae_hooks),
        ):
            if not isinstance(value, bool):
                raise ConsoleError("bad_request", f"{name} 必须是布尔值")
        timeout_raw = body.get("codex_timeout", 120.0)
        if (
            not isinstance(timeout_raw, (int, float))
            or isinstance(timeout_raw, bool)
            or timeout_raw <= 0
        ):
            raise ConsoleError("bad_request", "codex_timeout 必须是正数")
        hooks_db = body.get("trae_hooks_db")
        if hooks_db is not None and not isinstance(hooks_db, str):
            raise ConsoleError("bad_request", "trae_hooks_db 必须是字符串路径")
        try:
            result = sw.run_switch(
                self.db,
                project_id=common["project_id"],
                source=common["source"],
                target=common["target"],
                session_ids=common["session_ids"],
                repo=common["repo"],
                runtime=self.runtime,
                context_mode=common["context_mode"],
                max_tokens=common["max_tokens"],
                execute_native=execute_native,
                target_mode=str(body.get("target_mode") or "auto"),
                dry_run=dry_run,
                codex_bin=body.get("codex_bin") or None,
                codex_home=body.get("codex_home") or None,
                claude_bin=body.get("claude_bin") or None,
                codex_timeout=float(timeout_raw),
                accept_git_snapshot=accept_git_snapshot,
                open_workspace=open_workspace,
                arm_trae_hooks=arm_trae_hooks,
                trae_hooks_db=hooks_db or None,
                context_options=common.get("context_options"),
                planned_switch_id=common.get("planned_switch_id"),
            )
        except sw.SwitchError as exc:
            if exc.code in ("switch_failed", "passport_build_failed", "target_failed"):
                self._record_transfer(
                    "switch_tool",
                    project_id=common["project_id"],
                    source=common["source"],
                    target=common["target"],
                    status="failed",
                    detail={
                        "error": {"code": exc.code, "message": exc.message},
                        "session_ids": common["session_ids"],
                        "context_mode": common["context_mode"],
                    },
                )
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        detail = {
            "switch_id": result["switch_id"],
            "direction": result["direction"],
            "direction_label": result["direction_label"],
            "status": result["status"],
            "degraded": result["degraded"],
            "fallback_used": result["fallback_used"],
            "fallback_reason": result["fallback_reason"],
            "automation_level": result["automation_level"],
            "automation_label": result["automation_label"],
            "target_dispatch": result["target_dispatch"],
            "session_ids": result["session_ids"],
            "context_mode": result["context_mode"],
            "estimated_tokens": (result.get("context", {}).get("stats") or {}).get("estimated_tokens"),
            "passport_path": result["artifacts"]["passport_dir"],
            "workspace": result["artifacts"].get("workspace"),
            "materials_dir": result["artifacts"].get("materials_dir"),
            "output_dir": result["artifacts"].get("output_dir"),
            "handoff_file": result["artifacts"].get("handoff_file"),
            "hooks_injection": {
                "status": (result.get("hooks_injection") or {}).get("status"),
                "event_type": (result.get("hooks_injection") or {}).get("event_type"),
            },
            "warnings": result.get("warnings") or [],
        }
        transfer_id = self._record_transfer(
            "switch_tool",
            project_id=result["project"]["id"],
            source=result["source"],
            target=result["target"],
            status=result["status"],
            detail=detail,
        )
        result["transfer_id"] = transfer_id
        try:
            result_path = result.get("artifacts", {}).get("switch_result_path")
            if result_path:
                Path(result_path).write_text(
                    json.dumps(result, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except OSError:
            pass
        return result

    # ------------------------------------------------------------------
    # portable handoff packages + cross-device restore (phase 25)
    # ------------------------------------------------------------------
    def _portable_common(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ConsoleError("bad_request", "请求体必须是 JSON 对象")
        session_ids = body.get("session_ids")
        if session_ids is not None and (
            not isinstance(session_ids, list)
            or not all(isinstance(item, str) for item in session_ids)
        ):
            raise ConsoleError("bad_request", "session_ids 必须是字符串数组")
        repo = body.get("repo")
        if repo is not None and not isinstance(repo, str):
            raise ConsoleError("bad_request", "repo 必须是字符串路径")
        scope = str(body.get("scope") or "context").strip()
        out_path = body.get("out_path")
        if out_path is not None and not isinstance(out_path, str):
            raise ConsoleError("bad_request", "out_path 必须是字符串路径")
        redaction_mode = str(body.get("redaction_mode") or "redacted").strip().lower()
        if redaction_mode not in ("redacted", "raw"):
            raise ConsoleError("bad_request", "redaction_mode 必须是 redacted 或 raw")
        return {
            "project_id": str(body.get("project_id") or "").strip() or None,
            "source": self._switch_source(body) or None,
            "session_ids": session_ids or [],
            "scope": scope,
            "context_mode": str(body.get("context_mode") or "standard"),
            "max_tokens": body.get("max_tokens"),
            "redaction_mode": redaction_mode,
            "repo": repo.strip() if isinstance(repo, str) and repo.strip() else None,
            "out_path": out_path.strip() if isinstance(out_path, str) and out_path.strip() else None,
            "protected_files": body.get("protected_files"),
            "check_commands": body.get("check_commands"),
            "frozen_tests": body.get("frozen_tests"),
            "business_rules": body.get("business_rules"),
            "forbidden_methods": body.get("forbidden_methods"),
        }

    def portable_options(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        try:
            options = ph.get_portable_options(
                self.db,
                project_id=str(body.get("project_id") or "").strip() or None,
            )
        except ph.PortableError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        try:
            assoc = fa.perform("status", runtime=self.runtime)
        except fa.FileAssociationError as exc:
            assoc = {"action": "status", "supported": False, "registered": False, "error": {"code": exc.code, "message": exc.message}}
        options["portable"]["file_association"] = assoc
        return options

    def portable_preview(self, body: dict | None = None) -> dict:
        self._ensure()
        common = self._portable_common(body or {})
        try:
            return ph.preview_portable_package(
                self.db,
                project_id=common["project_id"],
                source=common["source"],
                session_ids=common["session_ids"],
                scope=common["scope"],
                context_mode=common["context_mode"],
                max_tokens=common["max_tokens"],
                repo=common["repo"],
                protected_files=common["protected_files"],
                check_commands=common["check_commands"],
                frozen_tests=common["frozen_tests"],
                business_rules=common["business_rules"],
                forbidden_methods=common["forbidden_methods"],
                redaction_mode=common["redaction_mode"],
            )
        except ph.PortableError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc

    def portable_create(self, body: dict | None = None) -> dict:
        self._ensure()
        common = self._portable_common(body or {})
        try:
            result = ph.create_portable_package(
                self.db,
                project_id=common["project_id"],
                source=common["source"],
                session_ids=common["session_ids"],
                scope=common["scope"],
                context_mode=common["context_mode"],
                max_tokens=common["max_tokens"],
                repo=common["repo"],
                runtime=self.runtime,
                out_path=common["out_path"],
                protected_files=common["protected_files"],
                check_commands=common["check_commands"],
                frozen_tests=common["frozen_tests"],
                business_rules=common["business_rules"],
                forbidden_methods=common["forbidden_methods"],
                redaction_mode=common["redaction_mode"],
            )
        except ph.PortableError as exc:
            self._record_transfer(
                "portable_package",
                project_id=common["project_id"],
                source=common["source"],
                target=common["scope"],
                status="failed",
                detail={
                    "error": {"code": exc.code, "message": exc.message},
                    "scope": common["scope"],
                    "session_ids": common["session_ids"],
                },
            )
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        transfer_id = self._record_transfer(
            "portable_package",
            project_id=result["project"]["id"],
            source=common["source"],
            target=common["scope"],
            status="success",
            detail={
                "package_id": result["package_id"],
                "package_path": result["package_path"],
                "package_sha256": result["package_sha256"],
                "package_bytes": result["package_bytes"],
                "scope": result["scope"],
                "session_ids": result["session_ids"],
                "sessions": result["totals"]["sessions"],
                "messages": result["totals"]["messages"],
                "snapshot_files": result["totals"]["snapshot_files"],
                "snapshot_bytes": result["totals"]["snapshot_bytes"],
                "tech_stack": result["tech_stack"].get("primary_type"),
                "context_mode": result["context"]["mode"],
                "estimated_tokens": (result["context"].get("stats") or {}).get("estimated_tokens"),
                "warnings": result.get("warnings") or [],
                "redaction": {
                    "mode": (result.get("redaction") or {}).get("mode"),
                    "applied": (result.get("redaction") or {}).get("applied"),
                    "findings_count": (result.get("redaction") or {}).get("findings_count"),
                    "counts": (result.get("redaction") or {}).get("counts"),
                    "snapshot_findings_count": (
                        ((result.get("redaction") or {}).get("snapshot") or {}).get("findings_count")
                    ),
                },
                "integrity": {"ok": result["integrity"].get("ok"), "verified_files": result["integrity"].get("verified_files")},
            },
        )
        result["transfer_id"] = transfer_id
        return result

    def portable_inspect(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        package_path = body.get("package_path") or body.get("path")
        if not isinstance(package_path, str) or not package_path.strip():
            raise ConsoleError("package_required", "请提供 .agentpassport 交接包路径")
        try:
            return ph.inspect_portable_package(
                package_path.strip(), runtime=self.runtime, record_event="inspect"
            )
        except ph.PortableError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc

    def portable_restore(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        package_path = body.get("package_path") or body.get("path")
        if not isinstance(package_path, str) or not package_path.strip():
            raise ConsoleError("package_required", "请提供已校验的 .agentpassport 交接包路径")
        repo = body.get("repo")
        if repo is not None and not isinstance(repo, str):
            raise ConsoleError("bad_request", "repo 必须是字符串路径")
        target_dir = body.get("target_dir")
        if target_dir is not None and not isinstance(target_dir, str):
            raise ConsoleError("bad_request", "target_dir 必须是字符串路径")
        run_project_checks = body.get("run_project_checks", False)
        if not isinstance(run_project_checks, bool):
            raise ConsoleError("bad_request", "run_project_checks 必须是布尔值")
        allow_duplicate = body.get("allow_duplicate", False)
        if not isinstance(allow_duplicate, bool):
            raise ConsoleError("bad_request", "allow_duplicate 必须是布尔值")
        timeout_raw = body.get("timeout", ph.DEFAULT_ACCEPTANCE_TIMEOUT)
        if not isinstance(timeout_raw, (int, float)) or isinstance(timeout_raw, bool) or timeout_raw <= 0:
            raise ConsoleError("bad_request", "timeout 必须是正数")
        try:
            result = ph.restore_portable_package(
                package_path.strip(),
                runtime=self.runtime,
                repo=repo.strip() if isinstance(repo, str) and repo.strip() else None,
                target_dir=target_dir.strip() if isinstance(target_dir, str) and target_dir.strip() else None,
                run_project_checks=run_project_checks,
                timeout=float(timeout_raw),
                allow_duplicate=allow_duplicate,
            )
        except ph.PortableError as exc:
            self._record_transfer(
                "portable_restore",
                project_id=None,
                source="portable",
                target=str(body.get("scope") or "package"),
                status="failed",
                detail={
                    "error": {"code": exc.code, "message": exc.message},
                    "error_detail": exc.detail,
                    "package_path": package_path.strip(),
                },
            )
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        transfer_id = self._record_transfer(
            "portable_restore",
            project_id=(result.get("project") or {}).get("id"),
            source="portable",
            target=result["scope"],
            status=result["status"],
            detail={
                "restore_id": result["restore_id"],
                "package_id": result["package_id"],
                "package_path": result["package_path"],
                "scope": result["scope"],
                "workspace": result.get("workspace"),
                "materials_dir": result.get("materials_dir"),
                "git_restored": bool((result.get("git") or {}).get("restored")),
                "acceptance_overall": (result.get("acceptance") or {}).get("overall"),
                "acceptance_passed": (result.get("acceptance") or {}).get("passed"),
                "run_project_checks": run_project_checks,
                "warnings": result.get("warnings") or [],
                "result_path": result.get("result_path"),
            },
        )
        result["transfer_id"] = transfer_id
        try:
            result_path = result.get("result_path")
            if result_path:
                Path(result_path).write_text(
                    json.dumps(result, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
        except OSError:
            pass
        return result

    def portable_file_association(self, body: dict | None = None) -> dict:
        self._ensure()
        body = body or {}
        action = str(body.get("action") or "status").strip()
        try:
            return fa.perform(action, runtime=self.runtime)
        except fa.FileAssociationError as exc:
            raise ConsoleError(exc.code, exc.message, exc.detail) from exc

    # ------------------------------------------------------------------
    # reliability / security hardening (phase 26)
    # ------------------------------------------------------------------
    def reliability_status(self, body: dict | None = None) -> dict:
        health = us.database_health(self.db, runtime=self.runtime)
        operations = rel.list_operations(self.runtime, limit=50)
        active_ops = []
        interrupted_ops = []
        for op in operations:
            if op.get("status") != "running":
                continue
            pid = op.get("pid")
            if pid is not None and rel._pid_alive(pid):
                active_ops.append(op)
            else:
                interrupted_ops.append(op)
        locks = rel.list_locks(self.runtime)
        config_backups = rel.list_config_backups(self.runtime)
        database_backups = us.list_database_backups(self.db, runtime=self.runtime)
        notes = []
        if interrupted_ops:
            notes.append(
                f"检测到 {len(interrupted_ops)} 个上次进程异常中断的未完成操作，可执行“恢复中断操作”隔离未完成暂存并保留已完成工作。"
            )
        if health.get("status") == "corrupt":
            notes.append("数据库完整性检查失败：请从备份恢复，不要覆盖原文件。")
        if health.get("status") == "schema_too_new":
            notes.append("数据库 schema 版本高于当前程序，已拒绝降级写入。")
        return {
            "schema_version": "agenttransfer.reliability.status.v1",
            "checked_at": now_iso(),
            "db": str(self.db),
            "runtime": str(self.runtime),
            "database": health,
            "operations": operations[:20],
            "active_operations": active_ops,
            "interrupted_operations": interrupted_ops,
            "interrupted_count": len(interrupted_ops),
            "active_lock_count": len(active_ops),
            "locks": locks,
            "config_backups": config_backups,
            "database_backups": database_backups,
            "redaction": {
                "modes": ["redacted", "raw"],
                "default_export_mode": "redacted",
                "default_console_export_mode": "redacted",
                "api_export_default_for_compatibility": "raw",
                "rules": [
                    "private_key",
                    "provider_token",
                    "jwt",
                    "url_credentials",
                    "authorization_header",
                    "bearer_token",
                    "env_assignment",
                    "key_value_secret",
                    "connection_string_password",
                ],
                "local_raw_preserved": True,
            },
            "performance": {
                "large_session_optimizations": [
                    "token_estimation_regex_counting",
                    "context_budget_binary_search_truncation",
                    "redaction_single_pass_linear_scan",
                ]
            },
            "notes": notes,
        }

    def db_integrity(self, body: dict | None = None) -> dict:
        return us.database_health(self.db, runtime=self.runtime)

    def db_backup(self, body: dict | None = None) -> dict:
        body = body or {}
        out_path = body.get("out_path") or body.get("path")
        if out_path is not None and not isinstance(out_path, str):
            raise ConsoleError("bad_request", "out_path 必须是字符串路径")
        try:
            result = us.backup_database(
                self.db,
                out_path=out_path.strip() if isinstance(out_path, str) and out_path.strip() else None,
                runtime=self.runtime,
            )
        except (us.DataLayerError, OSError) as exc:
            raise ConsoleError("database_backup_failed", str(exc)) from exc
        transfer_id = self._record_transfer(
            "db_maintenance",
            source="database",
            target=result.get("path"),
            status="success",
            detail={"action": "backup", **{k: result.get(k) for k in ("path", "size_bytes", "sha256")}},
        )
        result["transfer_id"] = transfer_id
        return result

    def db_restore(self, body: dict | None = None) -> dict:
        body = body or {}
        backup_path = str(body.get("backup_path") or body.get("path") or "").strip().strip('"')
        if not backup_path:
            raise ConsoleError("bad_request", "请提供要恢复的数据库备份路径")
        path = Path(backup_path).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if not path.is_file():
            raise ConsoleError("not_found", f"数据库备份不存在: {path}")
        try:
            with rel.operation_lock(self.runtime, "database-restore", timeout=0.0):
                result = us.restore_database(path, self.db, runtime=self.runtime)
        except rel.ReliabilityError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        except us.DataLayerError as exc:
            raise ConsoleError(
                "database_restore_failed",
                f"数据库恢复失败，现有数据库保持不变：{exc}",
                json.dumps({"health": us.database_health(self.db, runtime=self.runtime)}, ensure_ascii=False),
            ) from exc
        self._schema_ready = False
        try:
            self._ensure()
        except ConsoleError:
            pass
        transfer_id = self._record_transfer(
            "db_maintenance",
            source="database",
            target=result.get("db_path"),
            status="success",
            detail={
                "action": "restore",
                "backup_path": result.get("backup_path"),
                "pre_backup": result.get("pre_backup"),
                "health": (result.get("health") or {}).get("status"),
            },
        )
        result["transfer_id"] = transfer_id
        return result

    def config_backups(self, body: dict | None = None) -> dict:
        body = body or {}
        return {
            "backups": rel.list_config_backups(self.runtime, limit=_safe_limit(body.get("limit"), default=50, maximum=100)),
            "runtime": str(self.runtime),
        }

    def config_backup(self, body: dict | None = None) -> dict:
        body = body or {}
        files = body.get("files") or []
        if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
            raise ConsoleError("bad_request", "files 必须是字符串路径数组")
        label = str(body.get("label") or "").strip() or "手动配置备份"
        try:
            result = rel.create_config_backup(
                self.db,
                self.runtime,
                files=files,
                label=label,
                reason="manual",
                auto=False,
            )
        except rel.ReliabilityError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        except OSError as exc:
            raise ConsoleError("config_backup_failed", f"无法备份配置：{exc}") from exc
        transfer_id = self._record_transfer(
            "config_backup",
            source="config",
            target=result.get("backup_id"),
            status="success",
            detail={
                "action": "backup",
                "backup_id": result.get("backup_id"),
                "label": result.get("label"),
                "reused": bool(result.get("reused")),
                "files": files,
            },
        )
        result["transfer_id"] = transfer_id
        return result

    def config_rollback(self, body: dict | None = None) -> dict:
        body = body or {}
        backup_id = str(body.get("backup_id") or "").strip()
        if not backup_id:
            raise ConsoleError("bad_request", "请提供要回滚的配置备份 ID")
        try:
            result = rel.rollback_config_backup(backup_id, self.runtime, db_path=self.db)
        except rel.ReliabilityError as exc:
            raise ConsoleError(exc.code, exc.message, json.dumps(exc.detail, ensure_ascii=False)) from exc
        except (OSError, sqlite3.Error, us.DataLayerError) as exc:
            raise ConsoleError("config_rollback_failed", f"配置回滚失败：{exc}") from exc
        self._schema_ready = False
        try:
            self._ensure()
        except ConsoleError:
            pass
        transfer_id = self._record_transfer(
            "config_backup",
            source="config",
            target=backup_id,
            status="success",
            detail={
                "action": "rollback",
                "backup_id": backup_id,
                "changed": bool(result.get("changed")),
                "verified": bool(result.get("verified")),
                "pre_rollback_backup_id": result.get("pre_rollback_backup_id"),
            },
        )
        result["transfer_id"] = transfer_id
        return result

    def reliability_recover(self, body: dict | None = None) -> dict:
        return rel.recover_interrupted_operations(self.runtime)

    def redaction_preview(self, body: dict | None = None) -> dict:
        body = body or {}
        text = body.get("text")
        if not isinstance(text, str):
            raise ConsoleError("bad_request", "text 必须是字符串")
        if len(text) > 2 * 1024 * 1024:
            raise ConsoleError("too_large", "敏感信息预览文本超过 2 MB，请拆分后再检查")
        path = str(body.get("path") or "preview")
        report = rel.redact_text(text, path=path)
        return report


def _count_reasons(skipped: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for item in skipped:
        reason = str(item.get("reason") or "skipped")
        counts[reason] = counts.get(reason, 0) + 1
    return counts
