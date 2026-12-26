"""Experimental Codex native thread hydration (phase 12).

This module is intentionally isolated from `passport.py`:

- It creates a *new* Codex app-server thread with `thread/start`.
- It appends Passport history with `thread/inject_items`.
- It names the new thread and writes a preview (through the official
  `thread/name/set` + paused `thread/goal/set` + `thread/goal/clear` API) so
  Codex Desktop can list it; this still never starts a model turn.
- It never calls `thread/resume`, `turn/start`, `codex resume/fork/queue`,
  and it never replays tools or restores processes.

The native thread id is new. The original session id is only recorded as a
source coordinate. A successful run is therefore *not* a full agent transfer.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import passport_common as pc  # noqa: E402

CODEX_NATIVE_VERSION = "codex-native.v0"
CLIENT_NAME = "agenttransfer"
CLIENT_VERSION = "0.7.0"

MAX_INSTRUCTION_CHARS = 200_000
MAX_TOTAL_ITEMS = 5_000
MAX_ITEMS_PER_BATCH = 200
MAX_BATCH_BYTES = 2_000_000
MAX_RESULT_BYTES = 512_000
DEFAULT_TIMEOUT = 120.0


class CodexNativeError(RuntimeError):
    """A native-thread request could not be completed without guessing."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# ---------------------------------------------------------------------------
# Binary resolution
# ---------------------------------------------------------------------------


def _npm_codex_exe() -> Path | None:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        return None
    candidates = [
        Path(appdata)
        / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-x64"
        / "vendor/x86_64-pc-windows-msvc/bin/codex.exe",
        Path(appdata)
        / "npm/node_modules/@openai/codex/node_modules/@openai/codex-win32-arm64"
        / "vendor/aarch64-pc-windows-msvc/bin/codex.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _desktop_codex_exe() -> Path | None:
    """Locate the codex.exe bundled with the installed Codex Desktop package."""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    base = (
        r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
        r"\AppModel\Repository\Packages"
    )
    found: list[Path] = []
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, base)
    except OSError:
        return None
    try:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            lowered = name.lower()
            if not lowered.startswith("openai.codex_") or "primaryruntime" in lowered:
                continue
            try:
                package = winreg.OpenKey(root, name)
            except OSError:
                continue
            try:
                try:
                    package_root, _ = winreg.QueryValueEx(package, "PackageRootFolder")
                except OSError:
                    continue
            finally:
                winreg.CloseKey(package)
            candidate = Path(str(package_root)) / "app" / "resources" / "codex.exe"
            try:
                if candidate.is_file():
                    found.append(candidate)
            except OSError:
                continue
    finally:
        winreg.CloseKey(root)
    if not found:
        return None
    try:
        found.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    except OSError:
        pass
    return found[0]


def resolve_codex_bin(explicit: str | Path | None = None) -> Path:
    """Resolve the Codex executable without invoking a shell."""
    candidates: list[Path] = []
    if explicit:
        explicit_path = Path(explicit)
        try:
            exists = explicit_path.is_file()
        except OSError:
            exists = False
        if not exists:
            raise CodexNativeError(
                "codex_bin_not_found",
                "指定的 Codex 可执行文件不存在。",
                {"path": str(explicit_path)},
            )
        candidates.append(explicit_path)
    env_value = os.environ.get("CODEX_BIN")
    if env_value:
        candidates.append(Path(env_value))
    desktop_exe = _desktop_codex_exe()
    if desktop_exe:
        candidates.append(desktop_exe)
    for name in ("codex.exe", "codex"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    npm_exe = _npm_codex_exe()
    if npm_exe:
        candidates.append(npm_exe)
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
        except OSError:
            continue
        if candidate.suffix.lower() in (".cmd", ".bat", ".ps1", ".js"):
            if explicit:
                raise CodexNativeError(
                    "codex_bin_not_executable",
                    "Codex 入口不是可直接执行的二进制；请指向 codex.exe。",
                    {"path": str(candidate)},
                )
            continue
        return candidate.resolve()
    raise CodexNativeError(
        "codex_bin_not_found",
        "未找到 Codex 可执行文件；请用 --codex-bin 指定 codex.exe。",
        {"tried": [str(candidate) for candidate in candidates]},
    )


# ---------------------------------------------------------------------------
# JSON-RPC stdio client
# ---------------------------------------------------------------------------


class CodexAppServerClient:
    """Minimal JSONL JSON-RPC client for `codex app-server --listen stdio://`."""

    supports_desktop_metadata = True

    def __init__(
        self,
        *,
        codex_bin: str | Path | None = None,
        codex_home: str | Path | None = None,
        cwd: str | Path | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ):
        self.codex_bin = codex_bin
        self.codex_home = Path(codex_home).resolve() if codex_home else None
        self.cwd = Path(cwd).resolve() if cwd else None
        self.timeout = timeout
        self._proc: subprocess.Popen | None = None
        self._messages: queue.Queue = queue.Queue()
        self._stderr_tail: list[str] = []
        self._reader: threading.Thread | None = None
        self._stderr_reader: threading.Thread | None = None
        self._unparsed: list[str] = []
        self._notifications: list[dict] = []
        self._next_id = 0
        self.initialized = False

    def __enter__(self) -> "CodexAppServerClient":
        self.start()
        self.initialize()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_tail[-12:])

    def start(self) -> None:
        if self._proc is not None:
            return
        binary = resolve_codex_bin(self.codex_bin)
        if self.codex_home is not None:
            self.codex_home.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        if self.codex_home is not None:
            env["CODEX_HOME"] = str(self.codex_home)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [str(binary), "app-server", "--listen", "stdio://"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(self.cwd) if self.cwd else None,
                env=env,
                creationflags=creationflags,
            )
        except OSError as exc:
            raise CodexNativeError(
                "app_server_start_failed",
                "无法启动 Codex app-server。",
                {"binary": str(binary), "detail": str(exc)},
            ) from exc
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader.start()
        self._stderr_reader.start()

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        for raw in iter(proc.stdout.readline, b""):
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except json.JSONDecodeError:
                if len(self._unparsed) < 8:
                    self._unparsed.append(text[:200])
                continue
            if isinstance(message, dict):
                self._messages.put(message)
        proc.stdout.close()

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for raw in iter(proc.stderr.readline, b""):
            text = raw.decode("utf-8", "replace").strip()
            if not text:
                continue
            self._stderr_tail.append(text[-500:])
            if len(self._stderr_tail) > 30:
                del self._stderr_tail[:-30]
        proc.stderr.close()

    def _send(self, payload: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise CodexNativeError("app_server_not_started", "Codex app-server 尚未启动。")
        if self._proc.poll() is not None:
            raise CodexNativeError(
                "app_server_exited",
                "Codex app-server 已退出。",
                {"exit_code": self._proc.returncode, "stderr": self.stderr_tail},
            )
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except OSError as exc:
            raise CodexNativeError(
                "app_server_write_failed",
                "无法向 Codex app-server 写入请求。",
                {"detail": str(exc), "stderr": self.stderr_tail},
            ) from exc

    def notify(self, method: str, params: dict | None = None) -> None:
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def request(
        self, method: str, params: dict | None = None, *, timeout: float | None = None
    ) -> dict:
        self._next_id += 1
        request_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CodexNativeError(
                    "app_server_timeout",
                    f"Codex app-server 请求超时: {method}",
                    {"method": method, "stderr": self.stderr_tail},
                )
            try:
                message = self._messages.get(timeout=min(0.5, remaining))
            except queue.Empty:
                continue
            if "id" not in message or message.get("id") is None:
                if len(self._notifications) < 2000:
                    self._notifications.append(message)
                continue  # notification
            if message.get("id") != request_id:
                if "method" in message:
                    # Server-initiated request. This prototype starts no turn,
                    # so reject instead of guessing an approval decision.
                    self._reject_server_request(message)
            if "error" in message:
                error = message.get("error") or {}
                raise CodexNativeError(
                    "app_server_error",
                    f"Codex app-server 返回错误: {method}",
                    {
                        "method": method,
                        "code": error.get("code"),
                        "message": error.get("message"),
                        "stderr": self.stderr_tail,
                    },
                )
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def _reject_server_request(self, message: dict) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "id": message.get("id"),
                "error": {
                    "code": -32601,
                    "message": "agenttransfer prototype does not handle server requests",
                },
            }
        )

    def wait_for_notification(self, method: str, *, timeout: float | None = None) -> dict:
        """Wait for one notification by method; never prints its content."""
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        while True:
            for index, message in enumerate(self._notifications):
                if message.get("method") == method:
                    return self._notifications.pop(index).get("params") or {}
            remaining = deadline - time.time()
            if remaining <= 0:
                raise CodexNativeError(
                    "app_server_timeout",
                    f"Codex app-server 通知超时: {method}",
                    {"method": method, "stderr": self.stderr_tail},
                )
            try:
                message = self._messages.get(timeout=min(0.5, remaining))
            except queue.Empty:
                continue
            if "id" in message and message.get("id") is not None:
                if "method" in message:
                    self._reject_server_request(message)
                continue
            if message.get("method") == method:
                return message.get("params") or {}
            if len(self._notifications) < 2000:
                self._notifications.append(message)

    def take_notifications(self) -> list[dict]:
        """Return buffered notifications without their text being printed."""
        messages = self._notifications
        self._notifications = []
        return messages

    def initialize(self) -> dict:
        if self.initialized:
            return {}
        result = self.request(
            "initialize",
            {
                "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
                "capabilities": {"experimentalApi": True},
            },
            timeout=self.timeout,
        )
        self.notify("initialized")
        self.initialized = True
        return result

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        self._proc = None


# ---------------------------------------------------------------------------
# Passport -> Responses API item mapping
# ---------------------------------------------------------------------------


def _sha256_json(value) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return pc.sha256_bytes(data.encode("utf-8"))


def _source_session_id(manifest: dict, turns: list[dict] | None = None) -> str | None:
    source = manifest.get("source") or {}
    sessions = source.get("sessions") or []
    if isinstance(sessions, list):
        for session in sessions:
            if not isinstance(session, dict):
                continue
            if (session.get("selection") or {}).get("selected") and session.get("session_id"):
                return str(session["session_id"])
        for session in sessions:
            if isinstance(session, dict) and session.get("session_id"):
                return str(session["session_id"])
    for turn in turns or []:
        if isinstance(turn, dict) and turn.get("session_id"):
            return str(turn["session_id"])
    return None


def _read_optional_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return pc.read_json(path)
    except pc.PassportError:
        return None


def _message_item(role: str, text: str) -> dict | None:
    if role == "user":
        content_type = "input_text"
    elif role == "assistant":
        content_type = "output_text"
    elif role == "system":
        content_type = "input_text"
    else:
        return None
    return {
        "type": "message",
        "role": role,
        "content": [{"type": content_type, "text": text}],
    }


def _tool_output(passport: Path, call: dict) -> tuple[str | None, str, str | None]:
    """Return (output, source, reason). Prefer the full stored result."""
    ref_reason = None
    ref = call.get("result_ref")
    if isinstance(ref, str) and ref:
        try:
            path = pc.passport_path(passport, ref)
        except pc.PassportError:
            ref_reason = "unsafe_result_ref"
        else:
            if not path.is_file():
                ref_reason = "result_ref_missing"
            else:
                try:
                    size = path.stat().st_size
                except OSError:
                    ref_reason = "result_ref_unreadable"
                else:
                    if size > MAX_RESULT_BYTES:
                        ref_reason = "result_ref_too_large"
                    else:
                        try:
                            return (
                                path.read_text(encoding="utf-8", errors="replace"),
                                "result_ref",
                                None,
                            )
                        except OSError:
                            ref_reason = "result_ref_unreadable"
    excerpt = call.get("result_excerpt")
    if isinstance(excerpt, str) and excerpt.strip():
        return excerpt, "result_excerpt", ref_reason
    return None, "none", ref_reason or "result_missing"


def _build_history_items(
    passport: Path, turns: list[dict]
) -> tuple[list[dict], dict, dict]:
    items: list[dict] = []
    counts = {"message": 0, "function_call": 0, "function_call_output": 0}
    skipped: dict[str, int] = {}
    seen_calls: set[str] = set()

    def skip(reason: str, amount: int = 1) -> None:
        skipped[reason] = skipped.get(reason, 0) + amount

    for turn in turns:
        role = str(turn.get("role") or "unknown")
        content = turn.get("content")
        calls = turn.get("tool_calls") or []
        if role == "tool":
            if not isinstance(calls, list) or not calls:
                skip("tool_turn_without_calls")
                continue
            for call in calls:
                if not isinstance(call, dict):
                    skip("invalid_tool_call")
                    continue
                call_id = call.get("call_id")
                name = call.get("name")
                arguments = call.get("arguments")
                if not isinstance(call_id, str) or not call_id:
                    skip("missing_call_id")
                    continue
                if call_id in seen_calls:
                    skip("duplicate_call_id")
                    continue
                if not isinstance(name, str) or not name:
                    skip("missing_tool_name")
                    continue
                if not isinstance(arguments, dict):
                    skip("invalid_tool_arguments")
                    continue
                seen_calls.add(call_id)
                items.append(
                    {
                        "type": "function_call",
                        "name": name,
                        "arguments": json.dumps(
                            arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        ),
                        "call_id": call_id,
                    }
                )
                counts["function_call"] += 1
                output, source, reason = _tool_output(passport, call)
                if output is None:
                    skip(f"tool_output_{reason}" if reason else "tool_output_missing")
                    continue
                item = {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output,
                }
                items.append(item)
                counts["function_call_output"] += 1
            continue

        if role not in ("user", "assistant", "system"):
            skip(f"unsupported_role_{role}")
            continue
        if not isinstance(content, str) or not content.strip():
            skip("empty_message")
            continue
        item = _message_item(role, content)
        if item is None:
            skip(f"unsupported_role_{role}")
            continue
        items.append(item)
        counts["message"] += 1

    if len(items) > MAX_TOTAL_ITEMS:
        raise CodexNativeError(
            "history_too_large",
            f"Passport 历史共 {len(items)} 个 item，超过上限 {MAX_TOTAL_ITEMS}；拒绝静默截断。",
            {"items": len(items), "limit": MAX_TOTAL_ITEMS},
        )
    return items, counts, skipped


def _task_section(task_doc: dict | None) -> list[str]:
    lines = ["## Task state", ""]
    task = (task_doc or {}).get("task")
    if (task_doc or {}).get("status") != "available" or not isinstance(task, dict):
        lines.append("- unavailable：来源没有可核验的任务记录；不得根据消息推断任务。")
        return lines
    lines.append(f"- title: {task.get('title') or 'unknown'}")
    lines.append(f"- status: {task.get('status') or 'unknown'}")
    for key in ("completed", "remaining", "allowed_paths", "frozen_tests", "open_questions"):
        values = task.get(key) or []
        lines.append(f"- {key}:")
        if values:
            for value in values:
                lines.append(f"  - {value}")
        else:
            lines.append("  - （无）")
    commands = ((task.get("verification") or {}).get("commands") or [])
    lines.append("- verification:")
    if commands:
        for command in commands:
            lines.append(
                f"  - `{command.get('command')}`（预期：{command.get('expected')}）"
            )
    else:
        lines.append("  - （无）")
    return lines


def _rules_section(decisions_doc: dict | None) -> list[str]:
    lines = ["## Rules", ""]
    rules = (decisions_doc or {}).get("rules")
    if (decisions_doc or {}).get("status") != "available" or not isinstance(rules, list):
        lines.append("- unavailable：来源没有可核验的规则；不得根据消息推断规则。")
        return lines
    if not rules:
        lines.append("- 没有规则记录。")
        return lines
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        status = rule.get("status") or "unknown"
        if status == "active":
            marker = "active"
        elif status in ("superseded", "abandoned", "unresolved"):
            marker = f"{status}（不得重新启用或自行推断）"
        else:
            marker = str(status)
        evidence = rule.get("evidence_refs") or []
        evidence_ids = ", ".join(
            str(ref.get("evidence_id"))
            for ref in evidence
            if isinstance(ref, dict) and ref.get("evidence_id")
        )
        lines.append(
            f"- [{marker}] {rule.get('rule_id')}: {rule.get('statement')}"
            + (f"（evidence: {evidence_ids}）" if evidence_ids else "")
        )
    return lines


def _runtime_section(manifest: dict, dependencies: dict | None) -> list[str]:
    fidelity = (manifest.get("fidelity") or {})
    layers = fidelity.get("layers") or {}
    lines = [
        "## Runtime",
        "",
        f"- git fidelity: {(layers.get('runtime_git') or {}).get('status') or fidelity.get('runtime_git')}",
        f"- env fidelity: {(layers.get('runtime_env') or {}).get('status') or fidelity.get('runtime_env')}",
        f"- approvals: {(layers.get('approvals') or {}).get('status') or 'unavailable'}",
        "- processes / open files / terminal: unavailable（未捕获、未重放）",
    ]
    if dependencies:
        lines.append(
            f"- dependencies: status={dependencies.get('status')}，"
            f"file_count={dependencies.get('file_count', 0)}，"
            f"ecosystems={','.join(dependencies.get('ecosystems') or []) or 'none'}；"
            "只记录清单，未安装、未解析、未重放"
        )
    else:
        lines.append("- dependencies: unavailable")
    return lines


def _evidence_section(turns: list[dict], decisions_doc: dict | None) -> list[str]:
    lines = ["## Evidence coordinates", ""]
    if not turns:
        lines.append("- 没有 turn 坐标。")
        return lines
    for turn in turns:
        turn_id = turn.get("turn_id") or "unknown"
        role = turn.get("role") or "unknown"
        native_ref = turn.get("native_ref") or {}
        native = ""
        if isinstance(native_ref, dict) and native_ref.get("kind"):
            native = f" native_ref={native_ref.get('kind')}:{native_ref.get('value')}"
        lines.append(f"- turn {turn_id} role={role}{native}")
        for call in turn.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            lines.append(
                f"  - call {call.get('call_id')} name={call.get('name')} "
                f"result_source={call.get('result_source') or 'none'} "
                f"result_native_ref={(call.get('result_native_ref') or {}).get('ordinal')}"
            )
    rules = (decisions_doc or {}).get("rules") or []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        for ref in rule.get("evidence_refs") or []:
            if not isinstance(ref, dict):
                continue
            lines.append(
                f"- rule {rule.get('rule_id')} evidence {ref.get('evidence_id')} "
                f"source={ref.get('source_id')} session={ref.get('session_id')} "
                f"message={ref.get('message_id')}"
            )
    return lines


def _build_developer_instructions(
    passport: Path,
    manifest: dict,
    agent: dict,
    source_session_id: str | None,
    task_doc: dict | None,
    decisions_doc: dict | None,
    turns: list[dict],
) -> tuple[str, dict]:
    dependencies = _read_optional_json(passport / "runtime/dependencies.json")
    header = [
        "# Agent Passport resume packet",
        "",
        f"- passport_id: {manifest.get('passport_id')}",
        f"- agent_id: {agent.get('agent_id')}",
        f"- source_session_id: {source_session_id or 'unknown'}",
        f"- source_kind: {(manifest.get('source') or {}).get('kind')}",
        f"- passport_path: {passport}",
        "- native_session: false（这是新建 Codex 线程，不是恢复原会话）",
        "- tool_replay: false（历史 item 只进入模型可见上下文，不执行工具）",
        "",
    ]
    sections = [
        _task_section(task_doc),
        _rules_section(decisions_doc),
        _runtime_section(manifest, dependencies),
    ]
    evidence = _evidence_section(turns, decisions_doc)
    omitted = []
    text = "\n".join(header + sum(sections, []) + evidence) + "\n"
    if len(text) > MAX_INSTRUCTION_CHARS:
        omitted.append("evidence_coordinates")
        text = "\n".join(header + sum(sections, [])) + "\n"
    if len(text) > MAX_INSTRUCTION_CHARS:
        raise CodexNativeError(
            "developer_instructions_too_large",
            f"developer instructions 长度 {len(text)} 超过上限 {MAX_INSTRUCTION_CHARS}；拒绝静默截断。",
            {"chars": len(text), "limit": MAX_INSTRUCTION_CHARS},
        )
    stats = {
        "chars": len(text),
        "sha256": pc.sha256_bytes(text.encode("utf-8")),
        "sections": ["header", "task", "rules", "runtime"]
        + (["evidence"] if "evidence_coordinates" not in omitted else []),
        "omitted": omitted,
    }
    return text, stats


def _make_batches(items: list[dict]) -> list[list[dict]]:
    batches: list[list[dict]] = []
    current: list[dict] = []
    size = 0
    for item in items:
        item_bytes = len(
            json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if item_bytes > MAX_BATCH_BYTES:
            raise CodexNativeError(
                "item_too_large",
                "单个历史 item 超过批量上限；拒绝截断。",
                {"item_type": item.get("type"), "bytes": item_bytes},
            )
        if current and (
            len(current) >= MAX_ITEMS_PER_BATCH or size + item_bytes > MAX_BATCH_BYTES
        ):
            batches.append(current)
            current = []
            size = 0
        current.append(item)
        size += item_bytes
    if current:
        batches.append(current)
    return batches


def build_plan(
    passport: Path,
    repo: Path,
    manifest: dict,
    agent: dict,
    *,
    target_model: str | None = None,
    target_model_provider: str | None = None,
    context_options: dict | None = None,
    workspace_mode: str = "direct",
    materials_dir: str | Path | None = None,
    history_label: str | None = None,
    prebuilt_context_plan: dict | None = None,
) -> dict:
    """Build a deterministic, budgeted plan without starting app-server.

    Phase 29: consume the unified context plan instead of rebuilding items from
    every turn. Visible selected messages become items; old tool calls, outputs
    and historical system prompts stay archived and queryable only.
    """
    import context_filter as cf

    passport = Path(passport).resolve()
    repo = Path(repo).resolve()
    if not passport.is_dir():
        raise CodexNativeError("passport_missing", f"Passport 目录不存在: {passport}")
    if not repo.is_dir():
        raise CodexNativeError("repo_missing", f"目标工作目录不存在: {repo}")

    raw_turns = pc.read_jsonl(passport / pc.TURNS_PATH)
    if isinstance(prebuilt_context_plan, dict) and prebuilt_context_plan.get("schema_version") == cf.SCHEMA_VERSION:
        context_plan = prebuilt_context_plan
    else:
        try:
            context_plan = cf.build_context_plan(
                passport,
                "codex_thread",
                context_options or {},
                workspace=repo,
                workspace_mode=workspace_mode,
                history_label=history_label,
                repo=repo,
            )
        except cf.ContextPlanError as exc:
            raise CodexNativeError(exc.code, exc.message, exc.details) from exc

    payload = context_plan["_payload"]
    items = list(payload.get("items") or [])
    item_counts = {
        "message": len(items),
        "function_call": 0,
        "function_call_output": 0,
    }
    skipped = dict(context_plan["counts"].get("skipped") or {})
    if not items:
        raise CodexNativeError(
            "no_history_items",
            "Passport 没有可注入的历史 item；拒绝创建空线程。",
            {"turns": len(raw_turns), "skipped": skipped},
        )
    if len(items) > MAX_TOTAL_ITEMS:
        raise CodexNativeError(
            "history_too_large",
            f"选定历史共 {len(items)} 个 item，超过上限 {MAX_TOTAL_ITEMS}；拒绝静默截断。",
            {"items": len(items), "limit": MAX_TOTAL_ITEMS},
        )

    system_prompt_path = passport / "memory/system_prompt.md"
    base_stats = {
        "status": "missing",
        "source": "memory/system_prompt.md",
        "chars": 0,
        "archived": False,
        "used_as_base_instructions": False,
    }
    if system_prompt_path.is_file():
        try:
            base_raw = system_prompt_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            base_raw = ""
        base_stats = {
            "status": "archived_only" if base_raw.strip() else "missing",
            "source": "memory/system_prompt.md",
            "chars": len(base_raw),
            "sha256": pc.sha256_bytes(base_raw.encode("utf-8")),
            "archived": bool(base_raw.strip()),
            "used_as_base_instructions": False,
            "note": "来源宿主系统提示仅归档在 Passport，不写入目标 baseInstructions。",
        }

    dev_text = payload.get("dev_text") or ""
    dev_stats = {
        "chars": len(dev_text),
        "sha256": pc.sha256_bytes(dev_text.encode("utf-8")),
        "sections": ["header", "history_boundary", "task", "rules", "evidence", "retrieval"],
        "omitted": [],
    }
    if len(dev_text) > MAX_INSTRUCTION_CHARS:
        raise CodexNativeError(
            "developer_instructions_too_large",
            f"developer instructions 长度 {len(dev_text)} 超过上限 {MAX_INSTRUCTION_CHARS}；拒绝静默截断。",
            {"chars": len(dev_text), "limit": MAX_INSTRUCTION_CHARS},
        )

    thread_start = {"cwd": str(repo), "ephemeral": False, "threadSource": "user"}
    if dev_text.strip():
        thread_start["developerInstructions"] = dev_text
    if target_model:
        thread_start["model"] = target_model
    if target_model_provider:
        thread_start["modelProvider"] = target_model_provider

    batches = _make_batches(items)
    warnings = []
    if base_stats["status"] == "missing":
        warnings.append("base_instructions_missing")
    warnings.extend(context_plan.get("warnings") or [])
    if skipped:
        warnings.append("history_items_skipped")
    if any(
        (layer or {}).get("status") == "missing"
        for layer in ((manifest.get("fidelity") or {}).get("layers") or {}).values()
        if isinstance(layer, dict)
    ):
        warnings.append("passport_layers_missing")

    return {
        "schema_version": CODEX_NATIVE_VERSION,
        "passport_id": manifest.get("passport_id"),
        "agent_id": agent.get("agent_id"),
        "source_session_id": _source_session_id(manifest, raw_turns),
        "repo": str(repo),
        "thread_start": thread_start,
        "items": items,
        "item_count": len(items),
        "item_counts": item_counts,
        "skipped": skipped,
        "batches": batches,
        "batch_count": len(batches),
        "base_instructions": base_stats,
        "developer_instructions": dev_stats,
        "plan_sha256": context_plan["plan_sha256"],
        "context_plan": cf.public_context_plan(context_plan),
        "budget": {
            "budget_tokens": context_plan["budget_tokens"],
            "estimated_payload_tokens": context_plan["estimated_payload_tokens"],
            "budgeted_tokens": context_plan["budgeted_tokens"],
            "safety_factor": context_plan["safety_factor"],
            "channels": context_plan["channels"],
            "within_budget": context_plan["within_budget"],
        },
        "warnings": list(dict.fromkeys(warnings)),
        "limits": {
            "max_total_items": MAX_TOTAL_ITEMS,
            "max_items_per_batch": MAX_ITEMS_PER_BATCH,
            "max_batch_bytes": MAX_BATCH_BYTES,
            "max_instruction_chars": MAX_INSTRUCTION_CHARS,
        },
    }


def execute_plan(
    plan: dict,
    client: CodexAppServerClient,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Create a new thread and inject items; never starts a turn."""
    client.start()
    client.initialize()
    start_result = client.request("thread/start", plan["thread_start"], timeout=timeout)
    thread = start_result.get("thread")
    if not isinstance(thread, dict) or not isinstance(thread.get("id"), str) or not thread["id"]:
        raise CodexNativeError(
            "thread_start_invalid",
            "thread/start 没有返回线程 id。",
            {"result_keys": sorted(start_result.keys())},
        )
    thread_id = thread["id"]
    injected = 0
    for index, batch in enumerate(plan["batches"]):
        try:
            client.request(
                "thread/inject_items",
                {"threadId": thread_id, "items": batch},
                timeout=timeout,
            )
        except CodexNativeError as exc:
            raise CodexNativeError(
                "inject_items_failed",
                "thread/inject_items 失败；新线程已创建但历史注入不完整。",
                {
                    "status": "partial",
                    "thread_id": thread_id,
                    "created_thread_id": thread_id,
                    "injected_items": injected,
                    "confirmed_batches": index,
                    "total_batches": len(plan["batches"]),
                    "batch_index": index,
                    "batch_items": len(batch),
                    "last_state": "batch_failed_unknown_write",
                    "cause": exc.code,
                    "retry_hint": "禁止盲目重发整批；保留已创建线程与原工作目录，使用“用精简上下文重新接手”创建新线程。",
                },
            ) from exc
        injected += len(batch)
    return {
        "thread_id": thread_id,
        "thread": thread,
        "injected_items": injected,
        "batches": len(plan["batches"]),
    }


def build_desktop_thread_labels(
    agent: dict,
    manifest: dict,
    *,
    injected_items: int,
    item_count: int,
) -> dict:
    """Build the sidebar name and preview for a handed-off Codex thread."""
    display = " ".join(str(agent.get("display_name") or "").split())
    prefix = "AgentTransfer 接手"
    if display:
        short = display if len(display) <= 24 else display[:23].rstrip() + "…"
        name = f"{prefix} · {short}"
    else:
        fallback = str(manifest.get("passport_id") or "Codex 会话")
        name = f"{prefix} · {fallback}"
    preview = (
        f"AgentTransfer 接手：已注入 {injected_items}/{item_count} 项历史"
        "（新线程，未恢复原会话）"
    )
    return {"name": name[:120], "preview": preview[:200]}


def make_thread_desktop_visible(
    client: CodexAppServerClient,
    thread_id: str,
    *,
    name: str,
    preview: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict:
    """Make a new thread visible in Codex Desktop's state-db thread list.

    Codex Desktop lists threads with `useStateDbOnly: true` and hides rows
    without a preview. Official app-server APIs do not expose preview directly,
    but `thread/goal/set` records a `thread_goal_updated` event whose objective
    fills `preview`, even with `status: "paused"` (which starts no model turn).
    `thread/goal/clear` removes the goal while keeping the preview. Then
    `thread/name/set` gives the sidebar a readable title.
    """
    result = {
        "applied": True,
        "name": name,
        "preview": preview,
        "name_set": False,
        "preview_set": False,
        "goal_cleared": False,
        "listed": None,
        "errors": [],
    }
    try:
        client.request(
            "thread/name/set",
            {"threadId": thread_id, "name": name},
            timeout=timeout,
        )
        result["name_set"] = True
    except CodexNativeError as exc:
        result["errors"].append(
            {"step": "thread/name/set", "code": exc.code, "message": str(exc)}
        )
    try:
        client.request(
            "thread/goal/set",
            {"threadId": thread_id, "objective": preview, "status": "paused"},
            timeout=timeout,
        )
        result["preview_set"] = True
    except CodexNativeError as exc:
        result["errors"].append(
            {"step": "thread/goal/set", "code": exc.code, "message": str(exc)}
        )
    if result["preview_set"]:
        try:
            client.request(
                "thread/goal/clear", {"threadId": thread_id}, timeout=timeout
            )
            result["goal_cleared"] = True
        except CodexNativeError as exc:
            result["errors"].append(
                {"step": "thread/goal/clear", "code": exc.code, "message": str(exc)}
            )
    try:
        listing = client.request(
            "thread/list",
            {
                "limit": 100,
                "archived": False,
                "sortKey": "recency_at",
                "useStateDbOnly": True,
            },
            timeout=timeout,
        )
    except CodexNativeError as exc:
        result["errors"].append(
            {"step": "thread/list", "code": exc.code, "message": str(exc)}
        )
    else:
        entries = listing.get("data") if isinstance(listing, dict) else None
        if isinstance(entries, list):
            result["listed"] = any(
                isinstance(entry, dict) and entry.get("id") == thread_id
                for entry in entries
            )
        else:
            result["errors"].append(
                {"step": "thread/list", "code": "invalid_shape", "message": "thread/list 返回结构异常"}
            )
    return result


def read_thread_items(
    client: CodexAppServerClient,
    thread_id: str,
    *,
    limit: int = 100,
    max_pages: int = 50,
    timeout: float | None = None,
) -> dict:
    """Read back thread items; returns counts only, never item text."""
    items = []
    pages = 0
    cursor = None
    while True:
        params = {"threadId": thread_id, "limit": limit, "sortDirection": "asc"}
        if cursor:
            params["cursor"] = cursor
        try:
            result = client.request("thread/items/list", params, timeout=timeout)
        except CodexNativeError as exc:
            return {
                "status": "unavailable",
                "count": len(items),
                "pages": pages,
                "truncated": False,
                "item_types": {},
                "error": exc.code,
            }
        data = result.get("data")
        if not isinstance(data, list):
            return {
                "status": "unavailable",
                "count": len(items),
                "pages": pages,
                "truncated": False,
                "item_types": {},
                "error": "items_list_shape_invalid",
            }
        items.extend(data)
        pages += 1
        cursor = result.get("nextCursor")
        if not cursor:
            break
        if pages >= max_pages:
            return {
                "status": "partial",
                "count": len(items),
                "pages": pages,
                "truncated": True,
                "item_types": _thread_item_type_counts(items),
            }
    return {
        "status": "verified",
        "count": len(items),
        "pages": pages,
        "truncated": False,
        "item_types": _thread_item_type_counts(items),
    }


def _thread_item_type_counts(entries: list) -> dict:
    counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if isinstance(item_type, str):
            counts[item_type] = counts.get(item_type, 0) + 1
    return dict(sorted(counts.items()))
