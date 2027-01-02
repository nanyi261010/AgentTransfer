"""AgentTransfer local desktop host.

A thin Windows host over the existing HTML workbench and the existing
`agenttransfer.py` / `review_gate.py` commands.

- Serves the local UI on 127.0.0.1 with a per-run token.
- Opens native file/directory/save dialogs (Win32 or Tk, depending on mode).
- Calls the existing backend with fixed operations and absolute paths.
- Returns structured request IDs, results, errors and next actions.
- Never exposes a generic shell, file read or command endpoint.

Run:
  python tools/agenttransfer_host.py
  python tools/agenttransfer_host.py --no-browser --port 18765
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

if getattr(sys, "frozen", False):
    ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)).resolve()
    TOOLS = ROOT / "tools"
else:
    TOOLS = Path(__file__).resolve().parent
    ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import antigravity_native as ag  # noqa: E402
import attach_dispatch  # noqa: E402
import claude_native as cn  # noqa: E402
import context_filter as cf  # noqa: E402
import context_history as ch  # noqa: E402
import cursor_native as cu  # noqa: E402
import detach_jobs as dj  # noqa: E402
import host_integrations  # noqa: E402
import missing_view as mv  # noqa: E402
import passport as passport_cli  # noqa: E402
import portable_handoff as portable  # noqa: E402
import passport_common as pc  # noqa: E402
import paste_parse as pp  # noqa: E402
import review_gate  # noqa: E402
import source_adapters as sa  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console  # noqa: E402
import zstd_backend as zb  # noqa: E402

HOST_VERSION = "agenttransfer.host.v1"
APP_VERSION = "0.9.11"
TZ = timezone(timedelta(hours=8))
MAX_BODY = 1 * 1024 * 1024
TEXT_LIMIT = 512 * 1024
GUARD_REPORT_NAME = "host-report.json"
GUARD_HOOK_REPORT_NAME = "hook-report.json"
GUARD_INITIAL_REPORT_NAME = "initial-report.json"
TRAE_CANDIDATES = [
    Path(r"D:\ai\Trae CN\Trae CN.exe"),
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Trae CN" / "Trae CN.exe",
    Path(os.environ.get("PROGRAMFILES", "")) / "Trae CN" / "Trae CN.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Trae" / "Trae.exe",
    Path(os.environ.get("PROGRAMFILES", "")) / "Trae" / "Trae.exe",
]


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def request_id() -> str:
    return uuid.uuid4().hex[:12]


def sha256_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tail(text: str, limit: int = 4000) -> str:
    value = (text or "").strip()
    return value if len(value) <= limit else value[-limit:]


def python_env() -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_backend(args: list[str], cwd: Path, timeout: float = 600) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=python_env(),
        )
        return {
            "exit_code": proc.returncode,
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "timeout": False,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "exit_code": None,
            "stdout": (exc.stdout or "") if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "") if isinstance(exc.stderr, str) else "",
            "timeout": True,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except OSError as exc:
        return {
            "exit_code": None,
            "stdout": "",
            "stderr": str(exc),
            "timeout": False,
            "error": str(exc),
            "elapsed_ms": int((time.time() - started) * 1000),
        }


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def guard_commands_to_run(guard_doc: dict) -> list[dict]:
    rows = []
    for check in guard_doc.get("checks") or []:
        if not isinstance(check, dict) or check.get("kind") != "command":
            continue
        rows.append(
            {
                "command_id": str(check.get("command_id") or ""),
                "cwd": str(check.get("cwd") or ""),
                "command": str(check.get("command") or ""),
                "expected": str(check.get("expected") or ""),
            }
        )
    return rows


def find_trae() -> dict:
    for candidate in TRAE_CANDIDATES:
        try:
            if candidate and candidate.is_file():
                return {"exe": str(candidate), "kind": "gui"}
        except OSError:
            continue
    for name in ("trae-cn.cmd", "trae-cn", "trae"):
        found = shutil.which(name)
        if found:
            return {"exe": found, "kind": "cli"}
    return {}


def find_browser() -> str:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


def _unique_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    rows: list[Path] = []
    for path in paths:
        key = str(path).rstrip("\\/").lower()
        if not key or key in seen:
            continue
        seen.add(key)
        rows.append(path)
    return rows


def _first_existing(paths: list[Path], require_dir: bool = True) -> Path | None:
    for path in _unique_paths(paths):
        try:
            if (path.is_dir() if require_dir else path.exists()):
                return path
        except OSError:
            continue
    return None


def claude_home_candidates(home: Path, env: dict | None = None) -> list[Path]:
    env = os.environ if env is None else env
    rows = []
    explicit = str(env.get("CLAUDE_CONFIG_DIR") or "").strip()
    if explicit:
        rows.append(Path(explicit).expanduser())
    rows.append(home / ".claude")
    appdata = str(env.get("APPDATA") or "").strip()
    if appdata:
        rows.append(Path(appdata) / "Claude")
    rows.append(home / ".config" / "claude")
    return _unique_paths(rows)


def codex_home_candidates(home: Path, env: dict | None = None) -> list[Path]:
    env = os.environ if env is None else env
    rows = []
    explicit = str(env.get("CODEX_HOME") or "").strip()
    if explicit:
        rows.append(Path(explicit).expanduser())
    rows.append(home / ".codex")
    rows.append(home / ".codex-cn")
    return _unique_paths(rows)


def _latest_value(rows: list[dict]) -> str | None:
    values = [str(item.get("updated_at") or "") for item in rows]
    values = [value for value in values if value]
    return max(values) if values else None


def detect_sources(
    home: Path | None = None,
    env: dict | None = None,
    *,
    include_new: bool = False,
) -> dict:
    """Read-only source detection for the landing page.

    Never raises for a missing/unreadable source; each row reports what it found.
    Legacy callers keep the three-source contract unless include_new=True.
    """
    home = (home or Path.home()).expanduser()
    env = os.environ if env is None else env
    sources: list[dict] = []

    claude = _first_existing(claude_home_candidates(home, env))
    claude_sessions: list[dict] = []
    claude_detail = ""
    if claude:
        try:
            claude_sessions, limitations = cn.session_summaries(claude, max_sessions=200, env=env)
            claude_detail = limitations[0] if limitations and not claude_sessions else ""
        except (OSError, ValueError) as exc:
            claude_detail = f"读取会话失败：{type(exc).__name__}"
    sources.append({
        "source": "claude",
        "label": "Claude Code",
        "found": claude is not None,
        "path": str(claude) if claude else None,
        "sessions": len(claude_sessions),
        "latest": _latest_value(claude_sessions),
        "detail": claude_detail,
    })

    codex = _first_existing(codex_home_candidates(home, env))
    codex_sessions: list[dict] = []
    codex_detail = ""
    codex_hidden = 0
    if codex:
        try:
            codex_sessions, limitations = passport_cli.list_codex_sessions(codex, limit=200)
            visible_codex = [item for item in codex_sessions if item.get("visible", True)]
            codex_hidden = len(codex_sessions) - len(visible_codex)
            codex_sessions = visible_codex
            codex_detail = limitations[0] if limitations and not codex_sessions else ""
            if codex_hidden and not codex_detail:
                codex_detail = f"已隐藏 {codex_hidden} 条后台执行/子代理/归档记录（Codex 界面不显示）"
        except (OSError, ValueError) as exc:
            codex_detail = f"读取线程失败：{type(exc).__name__}"
    sources.append({
        "source": "codex",
        "label": "Codex",
        "found": codex is not None,
        "path": str(codex) if codex else None,
        "sessions": len(codex_sessions),
        "latest": _latest_value(codex_sessions),
        "detail": codex_detail,
        "hidden": codex_hidden,
    })

    if include_new:
        cur_env = dict(env)
        cur_user_explicit = None
        if not str(cur_env.get("CURSOR_USER_DIR") or "").strip():
            if sys.platform.startswith("win"):
                appdata_value = str(cur_env.get("APPDATA") or "").strip()
                if appdata_value:
                    cur_user_explicit = Path(appdata_value) / "Cursor" / "User"
                elif home != Path.home():
                    cur_user_explicit = home / "AppData" / "Roaming" / "Cursor" / "User"
            elif sys.platform == "darwin" and home != Path.home():
                cur_user_explicit = home / "Library" / "Application Support" / "Cursor" / "User"
            elif home != Path.home():
                cur_user_explicit = home / ".config" / "Cursor" / "User"
        cur_user = cu.resolve_cursor_user_dir(cur_user_explicit, cur_env)
        if (
            not str(cur_env.get("CURSOR_CLI_HOME") or "").strip()
            and not str(cur_env.get("CURSOR_TRANSCRIPT_HOME") or "").strip()
            and home != Path.home()
        ):
            cur_cli = home / ".cursor"
        else:
            cur_cli = cu.resolve_cursor_cli_home(None, cur_env)
        cursor_detected = cu.detect_cursor(cur_user, cur_env)
        cursor_sessions: list[dict] = []
        cursor_hidden = 0
        cursor_detail = ""
        try:
            cursor_sessions, cursor_limits = cu.scan_sessions(
                cur_user, max_sessions=200, env=cur_env, cli_home=cur_cli
            )
            cursor_visible = [item for item in cursor_sessions if item.get("visible", True)]
            cursor_hidden = len(cursor_sessions) - len(cursor_visible)
            cursor_sessions = cursor_visible
            cursor_detail = cursor_limits[0] if cursor_limits and not cursor_sessions else ""
            if cursor_hidden and not cursor_detail:
                cursor_detail = f"已隐藏 {cursor_hidden} 条空会话/归档草稿"
        except (OSError, ValueError) as exc:
            cursor_detail = f"读取 Cursor 会话失败：{type(exc).__name__}"
        cursor_found = bool(cursor_detected.get("found"))
        sources.append({
            "source": "cursor",
            "label": "Cursor",
            "found": cursor_found,
            "path": (
                str(cursor_detected.get("home"))
                if cursor_found and cursor_detected.get("home")
                else (str(cur_cli) if cursor_sessions else None)
            ),
            "sessions": len(cursor_sessions),
            "latest": _latest_value(cursor_sessions),
            "detail": cursor_detail,
            "hidden": cursor_hidden,
            "cursor_home": str(cur_user),
            "cursor_cli_home": str(cur_cli),
        })

        ag_env = dict(env)
        if (
            not str(ag_env.get("ANTIGRAVITY_HOME") or "").strip()
            and home != Path.home()
        ):
            ag_home = home / ".gemini" / "antigravity"
        else:
            ag_home = ag.resolve_antigravity_home(None, ag_env)
        ag_detected = ag.detect_antigravity(ag_home, ag_env)
        ag_sessions: list[dict] = []
        ag_hidden = 0
        ag_detail = ""
        try:
            ag_all, ag_limits = ag.scan_sessions(ag_home, max_sessions=200, env=ag_env)
            ag_visible = [item for item in ag_all if item.get("visible", True)]
            ag_hidden = len(ag_all) - len(ag_visible)
            ag_sessions = ag_visible
            ag_detail = ag_limits[0] if ag_limits and not ag_sessions else ""
            if ag_hidden and not ag_detail:
                ag_detail = f"已隐藏 {ag_hidden} 条后台子代理/执行记录"
        except (OSError, ValueError) as exc:
            ag_detail = f"读取 Antigravity 会话失败：{type(exc).__name__}"
        sources.append({
            "source": "antigravity",
            "label": "Antigravity",
            "found": bool(ag_detected.get("found")),
            "path": str(ag_home) if ag_detected.get("found") else None,
            "sessions": len(ag_sessions),
            "latest": _latest_value(ag_sessions),
            "detail": ag_detail,
            "hidden": ag_hidden,
            "antigravity_home": str(ag_home),
            "summary_db_found": bool(ag_detected.get("summary_db_found")),
            "cli": ag_detected.get("cli") or {},
        })

    trae = find_trae()
    appdata = str(env.get("APPDATA") or "").strip()
    localappdata = str(env.get("LOCALAPPDATA") or "").strip()
    trae_dirs = [home / ".trae-cn"]
    if appdata:
        trae_dirs.append(Path(appdata) / "Trae CN")
    if localappdata:
        trae_dirs.append(Path(localappdata) / "Trae CN")
    trae_dir = _first_existing(trae_dirs)
    sources.append({
        "source": "trae",
        "label": "TRAE",
        "found": bool(trae or trae_dir),
        "path": str(trae.get("exe")) if trae else (str(trae_dir) if trae_dir else None),
        "sessions": None,
        "latest": None,
        "detail": "支持 Hooks 采集；也可按磁盘现场打包" if (trae or trae_dir) else "",
    })

    try:
        zstd = zb.detect_backend(None).info()
    except (OSError, RuntimeError) as exc:
        zstd = {"available": False, "reason": str(exc)}

    desktop = home / "Desktop"
    if not desktop.is_dir():
        desktop = home
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    default_out = desktop / ("交接包-" + stamp)
    suffix = 2
    while default_out.exists():
        default_out = desktop / f"交接包-{stamp}-{suffix}"
        suffix += 1

    return {
        "sources": sources,
        "zstd": zstd,
        "defaults": {"detach_out": str(default_out)},
    }


def ui_dir() -> Path:
    release_ui = ROOT / "ui"
    if (release_ui / "index.html").is_file():
        return release_ui
    return ROOT / "app" / "host"


def base_css_path() -> Path:
    release = ROOT / "ui" / "base.css"
    if release.is_file():
        return release
    return ROOT / "app" / "desktop" / "phase4.css"


def baseline_path() -> Path:
    candidates = [
        ROOT / "baseline" / "source-baseline.json",
        ROOT / "dist" / "phase3" / "a-baseline.json",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def package_version() -> str:
    for path in (ROOT / "package-manifest.json", ROOT / "dist" / "phase6" / "package-info.json"):
        try:
            data = read_json(path)
            value = data.get("package_version")
            if value:
                return str(value)
        except (OSError, json.JSONDecodeError):
            continue
    return APP_VERSION


def default_runtime() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE") or str(Path.home())
    return Path(base) / "AgentTransfer" / "runtime"


def ensure_runtime(path: Path | None = None) -> Path:
    """Create a writable runtime dir, falling back to TEMP only for the default path."""
    candidates = [path] if path is not None else [
        default_runtime(),
        Path(tempfile.gettempdir()) / "AgentTransfer" / "runtime",
    ]
    last_error: Exception | None = None
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate.resolve()
        except OSError as exc:
            last_error = exc
    raise HostError("runtime_unavailable", "无法创建运行目录。", str(last_error))


def demo_assets() -> tuple[Path, Path]:
    """Return the bundled sample repo and current-format Agent Passport demo."""
    candidates = [
        (ROOT / "a-sample" / "repo", ROOT / "a-sample" / "agent-passport"),
        (ROOT / "sample" / "meeting-room-booking", ROOT / "sample" / "agent-passport-demo"),
        (ROOT / "sample" / "lab-booking", ROOT / "sample" / "agent-passport-demo"),
        (ROOT / "dist" / "desktop" / "AgentTransfer-0.9.11" / "a-sample" / "repo",
         ROOT / "sample" / "agent-passport-demo"),
    ]
    for repo, passport_dir in candidates:
        if (
            repo.is_dir()
            and (repo / ".git").exists()
            and passport_dir.is_dir()
            and (passport_dir / "manifest.json").is_file()
        ):
            return repo, passport_dir
    return candidates[0]


class HostError(RuntimeError):
    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


class DialogBridge:
    """Run Tk dialogs on the main thread; HTTP handlers wait for the result."""

    def __init__(self) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("AgentTransfer")
        self.jobs: queue.Queue = queue.Queue()
        self.closed = False
        self.root.after(50, self._poll)

    def _poll(self) -> None:
        try:
            while True:
                kind, options, event, box = self.jobs.get_nowait()
                try:
                    box["value"] = self._run(kind, options)
                except Exception as exc:  # dialog failures must not kill the host
                    box["error"] = exc
                finally:
                    event.set()
        except queue.Empty:
            pass
        if not self.closed:
            self.root.after(50, self._poll)

    def _run(self, kind: str, options: dict) -> Any:
        from tkinter import filedialog, messagebox

        if kind == "file":
            return filedialog.askopenfilename(
                parent=self.root,
                title=options["title"],
                initialdir=options.get("initialdir") or str(Path.home()),
                filetypes=options["filetypes"],
            )
        if kind == "directory":
            return filedialog.askdirectory(
                parent=self.root,
                title=options["title"],
                initialdir=options.get("initialdir") or str(Path.home()),
                mustexist=options.get("mustexist", True),
            )
        if kind == "save":
            return filedialog.asksaveasfilename(
                parent=self.root,
                title=options["title"],
                initialdir=options.get("initialdir") or str(Path.home()),
                initialfile=options.get("initialfile") or "",
                defaultextension=options.get("defaultextension") or "",
                filetypes=options.get("filetypes") or [("所有文件", "*.*")],
            )
        if kind == "confirm":
            return messagebox.askyesno(
                parent=self.root,
                title=options.get("title") or "AgentTransfer",
                message=options["message"],
                icon=messagebox.WARNING,
            )
        raise HostError("bad_dialog", f"未知的对话框类型: {kind}")

    def call(self, kind: str, **options) -> Any:
        if self.closed:
            raise HostError("host_closing", "应用正在关闭。")
        event = threading.Event()
        box: dict = {}
        self.jobs.put((kind, options, event, box))
        if not event.wait(600):
            raise HostError("dialog_timeout", "原生对话框超时未返回。")
        if box.get("error"):
            raise HostError("dialog_failed", "原生对话框执行失败。", str(box["error"]))
        return box.get("value") or None

    def stop(self) -> None:
        self.closed = True
        try:
            self.root.after(0, self.root.quit)
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


class Win32DialogBridge:
    """Native Win32 dialogs callable from HTTP worker threads (frozen app mode)."""

    def __init__(self) -> None:
        self.closed = False
        self._local = threading.local()

    def _com_init(self) -> None:
        if getattr(self._local, "com", False):
            return
        try:
            import ctypes

            ctypes.windll.ole32.CoInitialize(None)
        except Exception:
            pass
        self._local.com = True

    @staticmethod
    def _filter_string(filetypes: list | None) -> str:
        parts: list[str] = []
        for label, pattern in (filetypes or []):
            parts.extend([f"{label} ({pattern})", str(pattern)])
        parts.extend(["所有文件 (*.*)", "*.*"])
        return "\0".join(parts) + "\0\0"

    def _file_dialog(self, options: dict, save: bool) -> str | None:
        import ctypes
        from ctypes import wintypes

        class OPENFILENAMEW(ctypes.Structure):
            _fields_ = [
                ("lStructSize", wintypes.DWORD),
                ("hwndOwner", wintypes.HWND),
                ("hInstance", wintypes.HINSTANCE),
                ("lpstrFilter", wintypes.LPCWSTR),
                ("lpstrCustomFilter", ctypes.c_void_p),
                ("nMaxCustFilter", wintypes.DWORD),
                ("nFilterIndex", wintypes.DWORD),
                ("lpstrFile", ctypes.c_wchar_p),
                ("nMaxFile", wintypes.DWORD),
                ("lpstrFileTitle", ctypes.c_void_p),
                ("nMaxFileTitle", wintypes.DWORD),
                ("lpstrInitialDir", wintypes.LPCWSTR),
                ("lpstrTitle", wintypes.LPCWSTR),
                ("Flags", wintypes.DWORD),
                ("nFileOffset", wintypes.WORD),
                ("nFileExtension", wintypes.WORD),
                ("lpstrDefExt", wintypes.LPCWSTR),
                ("lCustData", wintypes.LPARAM),
                ("lpfnHook", ctypes.c_void_p),
                ("lpTemplateName", wintypes.LPCWSTR),
                ("pvReserved", ctypes.c_void_p),
                ("dwReserved", wintypes.DWORD),
                ("FlagsEx", wintypes.DWORD),
            ]

        initial = str(options.get("initialfile") or "") if save else ""
        buffer = ctypes.create_unicode_buffer(initial, 4096)
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.lpstrFilter = self._filter_string(options.get("filetypes"))
        ofn.lpstrFile = ctypes.cast(buffer, ctypes.c_wchar_p)
        ofn.nMaxFile = 4096
        ofn.lpstrInitialDir = str(options.get("initialdir") or "")
        ofn.lpstrTitle = str(options.get("title") or "")
        ofn.lpstrDefExt = str(options.get("defaultextension") or "").lstrip(".")
        flags = 0x00080000 | 0x00000008 | 0x00000004  # EXPLORER | NOCHANGEDIR | HIDEREADONLY
        flags |= 0x00000002 if save else (0x00001000 | 0x00000800)
        ofn.Flags = flags
        func = ctypes.windll.comdlg32.GetSaveFileNameW if save else ctypes.windll.comdlg32.GetOpenFileNameW
        if not func(ctypes.byref(ofn)):
            return None
        return buffer.value or None

    def _directory_dialog(self, options: dict) -> str | None:
        import ctypes
        from ctypes import wintypes

        class BROWSEINFOW(ctypes.Structure):
            _fields_ = [
                ("hwndOwner", wintypes.HWND),
                ("pidlRoot", ctypes.c_void_p),
                ("pszDisplayName", ctypes.c_wchar_p),
                ("lpszTitle", wintypes.LPCWSTR),
                ("ulFlags", wintypes.UINT),
                ("lpfn", ctypes.c_void_p),
                ("lParam", wintypes.LPARAM),
                ("iImage", ctypes.c_int),
            ]

        display = ctypes.create_unicode_buffer(260)
        info = BROWSEINFOW()
        info.pszDisplayName = ctypes.cast(display, ctypes.c_wchar_p)
        info.lpszTitle = str(options.get("title") or "选择目录")
        info.ulFlags = 0x0001 | 0x0010 | 0x0040  # RETURNONLYFSDIRS | EDITBOX | NEWDIALOGSTYLE
        shell32 = ctypes.windll.shell32
        shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
        shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(BROWSEINFOW)]
        shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
        shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
        ole32 = ctypes.windll.ole32
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        pidl = shell32.SHBrowseForFolderW(ctypes.byref(info))
        if not pidl:
            return None
        path_buffer = ctypes.create_unicode_buffer(32768)
        ok = shell32.SHGetPathFromIDListW(pidl, path_buffer)
        ole32.CoTaskMemFree(pidl)
        return path_buffer.value if ok else None

    def _confirm(self, options: dict) -> bool:
        import ctypes

        title = str(options.get("title") or "AgentTransfer")
        message = str(options["message"])
        # MB_YESNO | MB_ICONWARNING
        return ctypes.windll.user32.MessageBoxW(None, message, title, 0x00000004 | 0x00000030) == 6

    def call(self, kind: str, **options: Any) -> Any:
        if self.closed:
            raise HostError("host_closing", "应用正在关闭。")
        self._com_init()
        if kind == "file":
            return self._file_dialog(options, save=False)
        if kind == "save":
            return self._file_dialog(options, save=True)
        if kind == "directory":
            return self._directory_dialog(options)
        if kind == "confirm":
            return self._confirm(options)
        raise HostError("bad_dialog", f"未知的对话框类型: {kind}")

    def stop(self) -> None:
        self.closed = True

    def run(self) -> None:
        return


def safe_name(value: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "-", value or "").strip(" .-")
    return cleaned or "agenttransfer"


class HostState:
    def __init__(
        self,
        runtime: Path,
        dialogs: Any,
        data_db: Path | None = None,
        source_paths: dict | None = None,
        initial_open: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.dialogs = dialogs
        self.data_db = Path(data_db) if data_db else unified_console.resolve_data_db()
        self.source_paths = dict(source_paths or {})
        self.initial_open = str(initial_open).strip() if initial_open else None
        self.initial_open_delivered = False
        self.lock = threading.RLock()
        self.job_lock = threading.Lock()
        self.bundle_path: Path | None = None
        self.bundle_sha = ""
        self.bundle: dict | None = None
        self.bundle_seq = 0
        self.plan_seq = 0
        self.plan: dict | None = None
        self.plan_id = ""
        self.report: dict | None = None
        self.report_path: Path | None = None
        self.preview: dict | None = None
        self.preview_id = ""
        self.passport_path: Path | None = None
        self.passport_inspect: dict | None = None
        self.passport_attach: dict | None = None
        self.detach_job_id: str | None = None
        self.detach_last: dict | None = None
        self.last_export: dict | None = None
        self.last_trae_open: dict | None = None
        self.last_native_open: dict[str, dict] = {}
        self.exit_hook = None
        self.last_dirs = {
            "bundle": str(Path.home()),
            "passport": str(Path.home()),
            "passport_out": str(Path.home()),
            "repo": str(Path.home()),
            "workspace_root": str(Path.home()),
            "handoff": str(ROOT if (ROOT / "materials").is_dir() else Path.home()),
            "a_repo": str(Path.home()),
            "claude_home": str(Path.home()),
            "codex_home": str(Path.home()),
            "antigravity_home": str(Path.home()),
            "cursor_home": str(Path.home()),
            "cursor_cli_home": str(Path.home()),
            "detach_out": str(Path.home()),
            "detach_repo": str(Path.home()),
            "detach_bundle": str(Path.home()),
            "session_bundle": str(Path.home()),
        }
        self.log_path = runtime / "logs" / "host.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, action: str, payload: dict, result: str = "ok", detail: str = "") -> None:
        record = {
            "at": now_iso(),
            "action": action,
            "result": result,
            "detail": detail,
            "payload": payload,
        }
        try:
            with self.log_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def require_bundle(self) -> dict:
        if not self.bundle or not self.bundle_path:
            raise HostError("no_bundle", "还没有打开有效的交接包。", "先选择 .agenttransfer 文件。")
        return self.bundle

    def require_report(self) -> dict:
        if not self.report or not self.report_path:
            raise HostError("no_report", "还没有可用的接收报告。", "先完成恢复或继续已有接手。")
        return self.report

    def clear_downstream(self, keep_bundle: bool = False) -> None:
        self.plan = None
        self.plan_id = ""
        self.report = None
        self.report_path = None
        if not keep_bundle:
            self.bundle = None
            self.bundle_path = None
            self.bundle_sha = ""

    def clear_passport(self) -> None:
        self.passport_path = None
        self.passport_inspect = None
        self.passport_attach = None

    def require_passport(self) -> tuple[Path, dict]:
        if not self.passport_path or not self.passport_inspect:
            raise HostError(
                "no_passport",
                "还没有选择 Agent Passport。",
                "先在上方选择 Agent Passport 目录。",
            )
        return self.passport_path, self.passport_inspect

    def release(self, path: Path) -> str:
        return str(path.resolve())

    def acquire_job(self) -> None:
        if not self.job_lock.acquire(blocking=False):
            raise HostError("busy", "已有一次恢复、导出或守卫运行正在进行。", "等它结束再试；不要重复点击。")


class Api:
    def __init__(self, state: HostState) -> None:
        self.state = state
        self.started = now_iso()
        self.token = secrets.token_urlsafe(24)
        self.port = 0
        self.console = unified_console.ConsoleService(
            state.data_db, state.runtime, state.source_paths
        )

    # ------------------------------------------------------------------
    # dialogs (fixed kinds only; the client cannot supply paths or filters)
    # ------------------------------------------------------------------
    def dialog_file(self, body: dict) -> dict:
        kind = (body.get("kind") or "").strip()
        specs = {
            "bundle": (
                "选择 .agenttransfer 交接包",
                "bundle",
                [("AgentTransfer 交接包", "*.agenttransfer"), ("ZIP 文件", "*.zip")],
            ),
            "handoff": (
                "选择 handoff.json",
                "handoff",
                [("handoff.json", "*.json")],
            ),
            "detach_bundle": (
                "选择交接材料（.agenttransfer / handoff.json）",
                "detach_bundle",
                [
                    ("AgentTransfer 交接包", "*.agenttransfer"),
                    ("handoff.json", "*.json"),
                    ("所有文件", "*.*"),
                ],
            ),
            "zstd": (
                "选择 zstd 可执行文件",
                "zstd",
                [("zstd.exe", "zstd.exe"), ("可执行文件", "*.exe"), ("所有文件", "*.*")],
            ),
            "session_bundle": (
                "选择会话上下文包（JSON）",
                "session_bundle",
                [("会话上下文包", "*.json"), ("所有文件", "*.*")],
            ),
        }
        if kind not in specs:
            raise HostError("bad_dialog", "不支持的文件选择类型。", kind)
        title, dir_key, filetypes = specs[kind]
        chosen = self.state.dialogs.call(
            "file",
            title=title,
            initialdir=self.state.last_dirs[dir_key],
            filetypes=filetypes,
        )
        if not chosen:
            raise HostError("cancelled", "已取消选择。")
        if kind == "session_bundle":
            with self.state.lock:
                self.state.last_dirs[dir_key] = str(Path(chosen).parent)
        return {"path": chosen}

    def dialog_save(self, body: dict) -> dict:
        kind = (body.get("kind") or "").strip()
        specs = {
            "session_bundle": (
                "导出会话上下文包",
                "session_bundle",
                ".json",
                [("会话上下文包", "*.json")],
                "agenttransfer-sessions.json",
            )
        }
        if kind not in specs:
            raise HostError("bad_dialog", "不支持的保存类型。", kind)
        title, dir_key, extension, filetypes, default_name = specs[kind]
        initial = str(body.get("initial_path") or "").strip()
        initial_dir = self.state.last_dirs[dir_key]
        initial_file = default_name
        if initial:
            path = Path(initial).expanduser()
            if str(path.parent):
                initial_dir = str(path.parent)
            if path.name:
                initial_file = path.name
        chosen = self.state.dialogs.call(
            "save",
            title=title,
            initialdir=initial_dir,
            initialfile=initial_file,
            defaultextension=extension,
            filetypes=filetypes,
        )
        if not chosen:
            raise HostError("cancelled", "已取消选择。")
        with self.state.lock:
            self.state.last_dirs[dir_key] = str(Path(chosen).parent)
        return {"path": chosen}

    def dialog_directory(self, body: dict) -> dict:
        kind = (body.get("kind") or "").strip()
        specs = {
            "bundle_dir": ("选择包含 .agenttransfer 的文件夹", "bundle"),
            "passport_out": ("选择 generic 上下文输出目录（必须为空）", "passport_out"),
            "repo": ("选择 B 的已有 Git 仓库", "repo"),
            "project_repo": ("选择真实项目目录（包含项目源码，优先 Git 仓库）", "repo"),
            "workspace_root": ("选择隔离工作区根目录（仓库外）", "workspace_root"),
            "a_repo": ("选择 A 的 Git 工作区", "a_repo"),
            "claude_home": ("选择 Claude Code 本地存储目录（只读）", "claude_home"),
            "codex_home": ("选择 Codex 本地存储目录（只读）", "codex_home"),
            "cursor_home": ("选择 Cursor User 目录（只读）", "cursor_home"),
            "cursor_cli_home": ("选择 Cursor CLI transcript 目录（只读）", "cursor_cli_home"),
            "antigravity_home": ("选择 Antigravity 数据目录（只读）", "antigravity_home"),
            "detach_out": ("选择交接包保存位置（新文件夹或空文件夹）", "detach_out"),
            "detach_repo": ("选择剥离时关联的 Git 仓库（可选）", "detach_repo"),
            "detach_bundle": ("选择 legacy 解包目录", "detach_bundle"),
        }
        if kind not in specs:
            raise HostError("bad_dialog", "不支持的目录选择类型。", kind)
        title, dir_key = specs[kind]
        chosen = self.state.dialogs.call(
            "directory",
            title=title,
            initialdir=self.state.last_dirs[dir_key],
        )
        if not chosen:
            raise HostError("cancelled", "已取消选择。")
        return {"path": chosen}

    def dialog_confirm(self, body: dict) -> dict:
        message = str(body.get("message") or "").strip()
        if not message:
            raise HostError("bad_dialog", "确认内容为空。")
        if len(message) > 4000:
            raise HostError("bad_dialog", "确认内容过长。")
        title = str(body.get("title") or "确认操作")[:80]
        confirmed = self.state.dialogs.call("confirm", title=title, message=message)
        return {"confirmed": bool(confirmed)}

    # ------------------------------------------------------------------
    # legacy bundle (retired)
    # ------------------------------------------------------------------
    def legacy_removed(self, _body: dict) -> dict:
        raise HostError(
            "legacy_removed",
            "legacy 项目包功能已取消。",
            "旧格式 .agenttransfer / handoff.json 不再支持导入、恢复或导出；请使用当前交接包。",
        )

    def bundle_open(self, body: dict) -> dict:
        path_value = (body.get("path") or "").strip()
        if not path_value:
            chosen = self.state.dialogs.call(
                "file",
                title="选择 .agenttransfer 交接包",
                initialdir=self.state.last_dirs["bundle"],
                filetypes=[("AgentTransfer 交接包", "*.agenttransfer"), ("ZIP 文件", "*.zip")],
            )
            if not chosen:
                raise HostError("cancelled", "已取消选择交接包。")
            path_value = chosen
        path = Path(path_value)
        if not path.is_absolute():
            raise HostError("bad_path", "交接包必须使用绝对路径。", path_value)
        if path.is_dir():
            candidates = sorted(
                item for item in path.iterdir()
                if item.is_file() and item.suffix.lower() in (".agenttransfer", ".zip")
            )
            if not candidates:
                for folder in sorted(item for item in path.iterdir() if item.is_dir()):
                    candidates.extend(sorted(
                        item for item in folder.iterdir()
                        if item.is_file() and item.suffix.lower() in (".agenttransfer", ".zip")
                    ))
            if not candidates:
                raise HostError(
                    "no_bundle_in_folder",
                    "这个文件夹里没有 .agenttransfer 交接包。",
                    "请选择包含交接包的文件夹，或直接选择 .agenttransfer 文件。",
                )
            if len(candidates) > 1:
                raise HostError(
                    "multiple_bundles",
                    "这个文件夹里有多个交接包，请直接选择其中一个文件。",
                    "\n".join(str(item) for item in candidates[:10]),
                )
            path = candidates[0]
        if not path.is_file():
            raise HostError("missing_file", "交接包不存在。", str(path))
        if path.suffix.lower() not in (".agenttransfer", ".zip"):
            raise HostError("bad_type", "文件扩展名不是 .agenttransfer 或 .zip。", str(path))
        with self.state.lock:
            self.state.bundle_seq += 1
            seq = self.state.bundle_seq
        bundle = agenttransfer.read_bundle(path)
        summary = agenttransfer.bundle_summary(bundle)
        files = [
            {
                "path": item["path"],
                "role": item.get("role", "other"),
                "bytes": item["bytes"],
                "sha256": item["sha256"],
            }
            for item in bundle["manifest"]["files"]
        ]
        with self.state.lock:
            same = (
                self.state.bundle_path is not None
                and self.state.bundle_path.resolve() == path.resolve()
                and self.state.bundle_sha == bundle["sha256"]
            )
        with self.state.lock:
            if seq != self.state.bundle_seq:
                raise HostError("stale_request", "这个验包请求已被更新的选择取代。", str(path))
            self.state.bundle = bundle
            self.state.bundle_path = path
            self.state.bundle_sha = bundle["sha256"]
            self.state.clear_passport()
            if not same:
                self.state.clear_downstream(keep_bundle=True)
            self.state.last_dirs["bundle"] = str(path.parent)
        return {
            "summary": summary,
            "handoff": bundle["handoff"],
            "missing_layers": mv.from_handoff(bundle["handoff"]),
            "manifest": {
                "format": bundle["manifest"]["format"],
                "format_version": bundle["manifest"]["format_version"],
                "file_count": bundle["manifest"]["file_count"],
                "digest": bundle["manifest"]["digest"],
                "created_at": bundle["manifest"].get("created_at"),
            },
            "files": files,
            "checks": [
                {"name": "ZIP 结构与路径安全", "result": "pass"},
                {"name": "manifest 与条目集合", "result": "pass"},
                {"name": "逐文件字节 / SHA-256", "result": "pass"},
                {"name": "handoff Schema", "result": "pass"},
                {"name": "补丁与选中新文件", "result": "pass"},
                {"name": "快照指纹", "result": "pass"},
            ],
        }

    def bundle_close(self, _body: dict) -> dict:
        with self.state.lock:
            self.state.clear_downstream()
        return {"closed": True}

    # ------------------------------------------------------------------
    # Agent Passport (phase 9 S7)
    # ------------------------------------------------------------------
    def _inspect_passport(self, path: Path) -> dict:
        try:
            return passport_cli.inspect_passport(path)
        except pc.PassportValidationError as exc:
            raise HostError(
                "passport_invalid",
                "这个目录不是有效的 Agent Passport。",
                str(exc),
            ) from exc
        except pc.PassportError as exc:
            raise HostError("passport_unreadable", "无法读取 Agent Passport。", str(exc)) from exc
        except OSError as exc:
            raise HostError("passport_unreadable", "无法读取 Agent Passport。", str(exc)) from exc

    @staticmethod
    def _absolute_path(value: str, label: str) -> Path:
        text = str(value or "").strip()
        if not text:
            raise HostError("bad_path", f"{label}不能为空。")
        path = Path(text)
        if not path.is_absolute():
            raise HostError("bad_path", f"{label}必须使用绝对路径。", text)
        return path

    def passport_open_trae(self, body: dict) -> dict:
        """Open a prepared TRAE workspace in the TRAE desktop app."""
        workspace_value = str(body.get("workspace") or "").strip()
        workspace: Path | None = None
        if workspace_value:
            workspace = self._absolute_path(workspace_value, "TRAE 工作区路径")
        else:
            with self.state.lock:
                attach = copy.deepcopy(getattr(self.state, "passport_attach", None))
            if attach and str(attach.get("workspace") or "").strip():
                workspace = Path(str(attach["workspace"]))
            else:
                report = self.state.require_report()
                candidate = str((report.get("next") or {}).get("open_directory") or "").strip()
                if candidate:
                    workspace = Path(candidate)
        if workspace is None:
            raise HostError("no_workspace", "当前没有可打开的 TRAE 工作区。", "workspace")
        workspace = workspace.expanduser().resolve()
        if not workspace.is_dir():
            raise HostError("missing_workspace", "TRAE 工作区目录不存在。", str(workspace))
        evidence = pc.project_code_evidence(workspace)
        if not evidence.get("has_project_code"):
            raise HostError(
                "project_code_required",
                "该目录不包含项目源码（只有交接材料或是空目录），不会作为 TRAE 项目打开。",
                str(workspace),
            )
        result = passport_cli.open_trae_workspace(workspace)
        if not result.get("opened"):
            code = result.get("error") or "trae_failed"
            if code == "project_code_required":
                raise HostError("project_code_required", str(result.get("note") or "目录不包含项目源码。"), str(workspace))
            if code == "workspace_missing":
                raise HostError("missing_workspace", "TRAE 工作区目录不存在。", str(workspace))
            if code == "trae_not_found":
                raise HostError(
                    "trae_missing",
                    "没有找到 TRAE CN 的可执行文件。",
                    result.get("note") or str(workspace),
                )
            raise HostError(
                "trae_failed",
                "启动 TRAE 失败。",
                result.get("detail") or result.get("note") or str(workspace),
            )
        return result

    def _passport_open_native(
        self,
        body: dict,
        *,
        target: str,
        label: str,
        opener,
        missing_code: str,
        failed_code: str,
    ) -> dict:
        workspace_value = str(body.get("workspace") or "").strip()
        workspace: Path | None = None
        if workspace_value:
            workspace = self._absolute_path(workspace_value, f"{label} 工作区路径")
        else:
            with self.state.lock:
                attach = copy.deepcopy(getattr(self.state, "passport_attach", None))
            attach_target = str((attach or {}).get("target") or "").strip()
            if attach and str(attach.get("workspace") or "").strip() and (
                not attach_target or attach_target == target
            ):
                workspace = Path(str(attach["workspace"]))
            else:
                try:
                    report = self.state.require_report()
                except HostError:
                    report = {}
                candidate = str((report.get("next") or {}).get("open_directory") or "").strip()
                if candidate:
                    workspace = Path(candidate)
        if workspace is None:
            raise HostError("no_workspace", f"当前没有可打开的 {label} 工作区。", "workspace")
        workspace = workspace.expanduser().resolve()
        if not workspace.is_dir():
            raise HostError("missing_workspace", f"{label} 工作区目录不存在。", str(workspace))
        evidence = pc.project_code_evidence(workspace)
        if not evidence.get("has_project_code"):
            raise HostError(
                "project_code_required",
                f"该目录不包含项目源码（只有交接材料或是空目录），不会作为 {label} 项目打开。",
                str(workspace),
            )
        workspace_key = str(workspace)
        debounce_key = f"{target}:{workspace_key}"
        with self.state.lock:
            last = self.state.last_native_open.get(debounce_key)
            if (
                last
                and last.get("workspace") == workspace_key
                and time.time() - float(last.get("at") or 0) < 600
            ):
                return {
                    "requested": True,
                    "opened": True,
                    "already_open": True,
                    "mode": "debounced",
                    "workspace": workspace_key,
                    "native_session": False,
                    "note": f"这个工作区刚刚已经用 {label} 打开过，本次没有重复启动。",
                }
        result = opener(workspace)
        if not result.get("opened"):
            code = result.get("error") or failed_code
            if code == "project_code_required":
                raise HostError(
                    "project_code_required",
                    str(result.get("note") or "目录不包含项目源码。"),
                    str(workspace),
                )
            if code == "workspace_missing":
                raise HostError("missing_workspace", f"{label} 工作区目录不存在。", str(workspace))
            if code in ("cursor_not_found", "antigravity_not_found"):
                raise HostError(
                    missing_code,
                    f"没有找到 {label} 的可执行文件。",
                    result.get("note") or str(workspace),
                )
            raise HostError(
                failed_code,
                f"启动 {label} 失败。",
                result.get("detail") or result.get("note") or str(workspace),
            )
        with self.state.lock:
            self.state.last_native_open[debounce_key] = {
                "workspace": workspace_key,
                "at": time.time(),
            }
        out = dict(result)
        out["already_open"] = False
        return out

    def passport_open_cursor(self, body: dict) -> dict:
        return self._passport_open_native(
            body,
            target="cursor_workspace",
            label="Cursor",
            opener=lambda ws: passport_cli.open_cursor_workspace(
                ws, cursor_bin=str(body.get("cursor_bin") or "").strip() or None
            ),
            missing_code="cursor_missing",
            failed_code="cursor_failed",
        )

    def passport_open_antigravity(self, body: dict) -> dict:
        return self._passport_open_native(
            body,
            target="antigravity_workspace",
            label="Antigravity",
            opener=lambda ws: passport_cli.open_antigravity_workspace(
                ws,
                antigravity_bin=str(body.get("antigravity_bin") or "").strip() or None,
            ),
            missing_code="antigravity_missing",
            failed_code="antigravity_failed",
        )

    def passport_open(self, body: dict) -> dict:
        """Open a Passport dir, or delegate an old package to legacy bundle/open."""
        path_value = (body.get("path") or "").strip()
        if not path_value:
            chosen = self.state.dialogs.call(
                "directory",
                title="选择 Agent Passport 目录",
                initialdir=self.state.last_dirs["passport"],
            )
            if not chosen:
                raise HostError("cancelled", "已取消选择 Agent Passport。")
            path_value = chosen
        path = self._absolute_path(path_value, "Agent Passport 路径")
        if not path.exists():
            raise HostError("missing_path", "选择的路径不存在。", str(path))
        if not path.is_dir() or not (
            (path / "manifest.json").exists() or (path / "agent.json").exists()
        ):
            raise HostError(
                "not_agent_passport",
                "这个路径不是当前格式的 Agent Passport。",
                "legacy 项目包兼容入口已取消；请选择包含 manifest.json 或 agent.json 的 Agent Passport 目录。",
            )
        report = self._inspect_passport(path)
        pc.record_passport_location(path, report.get("passport_id"))
        with self.state.lock:
            # A Passport and a legacy package are alternative current selections.
            self.state.clear_downstream()
            self.state.passport_path = path.resolve()
            self.state.passport_inspect = report
            self.state.passport_attach = None
            self.state.last_dirs["passport"] = str(path.parent)
        return {"kind": "passport", "passport": str(path.resolve()), "inspect": report}

    def passport_inspect(self, body: dict) -> dict:
        path_value = (body.get("path") or "").strip()
        if path_value:
            path = self._absolute_path(path_value, "Agent Passport 路径")
        else:
            path, _ = self.state.require_passport()
        report = self._inspect_passport(path)
        pc.record_passport_location(path, report.get("passport_id"))
        with self.state.lock:
            changed = (
                self.state.passport_path is not None
                and self.state.passport_path != path.resolve()
            )
            self.state.passport_path = path.resolve()
            self.state.passport_inspect = report
            if changed:
                self.state.passport_attach = None
            self.state.last_dirs["passport"] = str(path.parent)
        return {"passport": str(path.resolve()), "inspect": report}

    def passport_attach(self, body: dict) -> dict:
        accept_git_snapshot = body.get("accept_git_snapshot", False)
        if not isinstance(accept_git_snapshot, bool):
            raise HostError(
                "bad_request",
                "accept_git_snapshot 必须是布尔值。",
                repr(accept_git_snapshot),
            )
        configure_mcp = body.get("configure_trae_mcp", True)
        if not isinstance(configure_mcp, bool):
            raise HostError(
                "bad_request",
                "configure_trae_mcp 必须是布尔值。",
                repr(configure_mcp),
            )
        open_raw = body.get("open")
        if open_raw is not None and not isinstance(open_raw, bool):
            raise HostError(
                "bad_request",
                "open 必须是布尔值。",
                repr(open_raw),
            )
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            raise HostError(
                "bad_request",
                "dry_run 必须是布尔值。",
                repr(dry_run),
            )
        arm_trae_hooks = body.get("arm_trae_hooks", False)
        if not isinstance(arm_trae_hooks, bool):
            raise HostError(
                "bad_request",
                "arm_trae_hooks 必须是布尔值。",
                repr(arm_trae_hooks),
            )
        trae_hooks_db_value = str(body.get("trae_hooks_db") or "").strip()
        trae_hooks_db = (
            self._absolute_path(trae_hooks_db_value, "TRAE Hooks 数据库路径")
            if trae_hooks_db_value
            else None
        )
        timeout_value = body.get("timeout", 120.0)
        if (
            not isinstance(timeout_value, (int, float))
            or isinstance(timeout_value, bool)
            or timeout_value <= 0
        ):
            raise HostError(
                "bad_request",
                "timeout 必须是正数。",
                repr(timeout_value),
            )
        path_value = (body.get("passport") or "").strip()
        if path_value:
            path = self._absolute_path(path_value, "Agent Passport 路径")
            report = self._inspect_passport(path)
            with self.state.lock:
                self.state.passport_path = path.resolve()
                self.state.passport_inspect = report
        else:
            path, _ = self.state.require_passport()
        target = (body.get("target") or "").strip()
        if target not in attach_dispatch.TARGETS:
            raise HostError(
                "bad_target",
                "attach 目标必须是 generic、trae_workspace、claude_workspace、codex_thread、cursor_workspace 或 antigravity_workspace。",
                target,
            )
        # TRAE 只手写工作区时桌面端不会自动出现，默认创建完成后直接打开工作区。
        open_value = open_raw if open_raw is not None else (target == "trae_workspace")
        target_model = str(body.get("target_model") or "").strip() or None
        target_model_provider = str(body.get("target_model_provider") or "").strip() or None
        context_options = self._context_options(body)
        out = None
        repo = None
        workspace_root = None
        codex_bin = None
        codex_home = None
        claude_bin = str(body.get("claude_bin") or "").strip() or None
        cursor_bin = str(body.get("cursor_bin") or "").strip() or None
        antigravity_bin = str(body.get("antigravity_bin") or "").strip() or None
        try:
            if target == "generic":
                out = self._absolute_path(body.get("out") or "", "generic 输出目录")
            else:
                repo_value = str(body.get("repo") or "").strip()
                if not repo_value:
                    raise HostError(
                        "project_required",
                        "接手只支持关联真实项目：请选择包含项目源码的目录（优先 Git 仓库）。纯对话请在会话中心查看、搜索或归档。",
                        "repo_required",
                    )
                repo = self._absolute_path(repo_value, "目标项目目录（包含源码，优先 Git 仓库）")
                root_value = str(body.get("workspace_root") or "").strip()
                workspace_root = (
                    self._absolute_path(root_value, "隔离工作区根目录")
                    if root_value
                    else None
                )
                codex_bin_value = str(body.get("codex_bin") or "").strip()
                codex_bin = codex_bin_value or None
                codex_home_value = str(body.get("codex_home") or "").strip()
                if codex_home_value:
                    codex_home = self._absolute_path(codex_home_value, "Codex 配置目录")
                out_value = str(body.get("out") or "").strip()
                out = (
                    self._absolute_path(out_value, "输出目录")
                    if out_value
                    else None
                )
                if target == "codex_thread" and out is None:
                    out = (
                        self.state.runtime
                        / "attach-reports"
                        / f"codex-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}"
                    )
        except HostError:
            raise
        self.state.acquire_job()
        try:
            try:
                attach = attach_dispatch.dispatch_attach(
                    path,
                    target,
                    repo=repo,
                    out=out,
                    workspace_root=workspace_root,
                    open_workspace=open_value,
                    accept_git_snapshot=accept_git_snapshot,
                    target_model=target_model,
                    target_model_provider=target_model_provider,
                    configure_trae_mcp=configure_mcp,
                    dry_run=dry_run,
                    codex_bin=codex_bin,
                    codex_home=codex_home,
                    claude_bin=claude_bin,
                    cursor_bin=cursor_bin,
                    antigravity_bin=antigravity_bin,
                    timeout=float(timeout_value),
                    arm_trae_hooks=arm_trae_hooks,
                    trae_hooks_db=trae_hooks_db,
                    runtime=self.state.runtime,
                    context_options=context_options,
                    register_claude_desktop=bool(body.get("register_claude_desktop", True)),
                )
            except passport_cli.AttachError as exc:
                detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
                raise HostError(exc.code, str(exc), detail) from exc
            except pc.PassportError as exc:
                raise HostError("passport_invalid", "Agent Passport 无法 attach。", str(exc)) from exc
            pc.record_passport_location(path, attach.get("passport_id"))
            with self.state.lock:
                self.state.passport_attach = attach
                if target == "generic":
                    self.state.last_dirs["passport_out"] = str(Path(attach["output"]).parent)
                elif repo is not None:
                    self.state.last_dirs["repo"] = str(Path(str(repo)).parent)
            return attach
        finally:
            self.state.job_lock.release()

    def passport_state(self, _body: dict) -> dict:
        with self.state.lock:
            attach = self.state.passport_attach
            return {
                "passport": str(self.state.passport_path) if self.state.passport_path else None,
                "inspect": self.state.passport_inspect,
                "attach": attach,
                "attach_report_path": (attach or {}).get("report_path"),
            }

    # ------------------------------------------------------------------
    # Phase 29 unified context plan / history / slim reconnect
    # ------------------------------------------------------------------
    def _context_passport_path(self, body: dict) -> Path:
        path_value = str(body.get("passport") or "").strip()
        if path_value:
            path = self._absolute_path(path_value, "Agent Passport 路径")
            return path
        path, _ = self.state.require_passport()
        return path

    @staticmethod
    def _context_options(body: dict) -> dict:
        raw = body.get("context_options")
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise HostError("bad_request", "context_options 必须是对象。", "context_options")
        # Keep model_config explicit only; keys remain memory-only and never logged.
        return dict(raw)

    def _context_workspace(self, path: Path, target: str, body: dict) -> dict:
        if target not in cf.TARGETS:
            raise HostError(
                "bad_target",
                "上下文目标必须是 generic、trae_workspace、claude_workspace、codex_thread、cursor_workspace 或 antigravity_workspace。",
                target,
            )
        repo_value = str(body.get("repo") or "").strip()
        repo = self._absolute_path(repo_value, "目标 Git 仓库 / 工作目录") if repo_value else None
        out_value = str(body.get("out") or "").strip()
        out = self._absolute_path(out_value, "输出目录") if out_value else None
        root_value = str(body.get("workspace_root") or "").strip()
        workspace_root = (
            self._absolute_path(root_value, "隔离工作区根目录") if root_value else None
        )
        if target == "generic" and out is None:
            raise HostError("bad_request", "generic 上下文预览需要提供 out 输出目录。", "out_required")
        if target != "generic" and repo is None:
            raise HostError(
                "project_required",
                "接手只支持关联真实项目：请选择包含项目源码的目录（优先 Git 仓库）。纯对话请在会话中心查看、搜索或归档。",
                "repo_required",
            )
        try:
            predicted = attach_dispatch.predict_workspace(
                path, target, repo=repo, out=out, workspace_root=workspace_root
            )
        except passport_cli.AttachError as exc:
            detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
            raise HostError(exc.code, str(exc), detail) from exc
        workspace = predicted.get("materials") if target == "generic" else predicted.get("workspace")
        workspace_mode = predicted.get("workspace_mode") or "isolated"
        history_label = attach_dispatch._history_label_for(
            target, workspace_mode, predicted, predicted.get("materials")
        )
        return {
            "repo": repo,
            "out": out,
            "workspace_root": workspace_root,
            "predicted": predicted,
            "workspace": workspace,
            "workspace_mode": workspace_mode,
            "history_label": history_label,
        }

    def passport_context_analyze(self, body: dict) -> dict:
        path = self._context_passport_path(body)
        snapshot = ch.load_snapshot(path)
        analysis = cf.analyze_snapshot(snapshot)
        analysis["passport"] = str(path)
        return {"analysis": analysis, "counts": cf.analyze_snapshot(snapshot)}

    def passport_context_preview(self, body: dict) -> dict:
        path = self._context_passport_path(body)
        target = str(body.get("target") or "generic").strip()
        options = self._context_options(body)
        workspace_info = self._context_workspace(path, target, body)
        try:
            plan = cf.build_context_plan(
                path,
                target,
                options,
                workspace=workspace_info["workspace"],
                workspace_mode=workspace_info["workspace_mode"],
                history_label=workspace_info["history_label"],
                repo=workspace_info["repo"],
                plan_sha256_expected=options.get("plan_sha256"),
            )
        except cf.ContextPlanError as exc:
            raise HostError(exc.code, exc.message, json.dumps(exc.details, ensure_ascii=False)) from exc
        public_plan = cf.public_context_plan(plan)
        return {
            "passport": str(path),
            "target": target,
            "context_plan": public_plan,
            "plan_sha256": plan["plan_sha256"],
            "plan_id": plan["plan_id"],
            "planned_workspace": str(workspace_info["workspace"]) if workspace_info["workspace"] else None,
            "workspace_mode": workspace_info["workspace_mode"],
            "model_disclosure": (plan.get("model_use") or {}).get("disclosure"),
            "budget": public_plan.get("budget_tokens"),
            "budgeted_tokens": public_plan.get("budgeted_tokens"),
            "estimated_payload_tokens": public_plan.get("estimated_payload_tokens"),
            "warnings": public_plan.get("warnings"),
        }

    def passport_context_history(self, body: dict) -> dict:
        path = self._context_passport_path(body)
        snapshot = ch.load_snapshot(path)
        records = ch.build_records(snapshot)
        try:
            result = ch.search_records(
                records,
                str(body.get("query") or ""),
                limit=body.get("limit", 5),
                offset=body.get("offset", 0),
                session_id=(str(body.get("session_id")).strip() or None) if body.get("session_id") is not None else None,
                role=(str(body.get("role")).strip() or None) if body.get("role") is not None else None,
                start_time=(str(body.get("start_time")).strip() or None) if body.get("start_time") is not None else None,
                end_time=(str(body.get("end_time")).strip() or None) if body.get("end_time") is not None else None,
                filename=(str(body.get("filename")).strip() or None) if body.get("filename") is not None else None,
                max_chars=body.get("max_chars", ch.DEFAULT_HIT_CHARS),
                context_rounds=body.get("context_rounds", 0),
                max_tokens=body.get("max_tokens", ch.DEFAULT_QUERY_BUDGET),
            )
        except (TypeError, ValueError) as exc:
            raise HostError("bad_request", "历史检索参数无效。", str(exc)) from exc
        result["passport"] = str(path)
        attach = self.state.passport_attach or {}
        history_info = ((attach.get("context_plan") or {}).get("retrieval") or {})
        result["history_index"] = history_info.get("history_index")
        result["history_dir"] = history_info.get("history_dir")
        result["materials_method"] = "local_files"
        return result

    def passport_context_reconnect(self, body: dict) -> dict:
        with self.state.lock:
            previous = self.state.passport_attach
        previous_value = body.get("previous_attach")
        if previous_value and not previous:
            previous = previous_value
        if not previous:
            report_path = str(body.get("report_path") or "").strip()
            if report_path:
                previous = self._absolute_path(report_path, "接手报告路径")
        if not previous:
            raise HostError(
                "missing_previous_attach",
                "还没有可重新接手的接手结果；请先完成一次接手或提供报告路径。",
            )
        path = self._context_passport_path(body)
        options = self._context_options(body)
        repo_value = str(body.get("repo") or "").strip()
        repo = self._absolute_path(repo_value, "目标工作目录") if repo_value else None
        out_value = str(body.get("out") or "").strip()
        out = self._absolute_path(out_value, "输出目录") if out_value else None
        self.state.acquire_job()
        try:
            try:
                result = attach_dispatch.reconnect_attach(
                    previous,
                    path,
                    context_options=options,
                    repo=repo,
                    out=out,
                    runtime=self.state.runtime,
                    codex_bin=str(body.get("codex_bin") or "").strip() or None,
                    codex_home=self._absolute_path(str(body["codex_home"]), "Codex 配置目录")
                    if str(body.get("codex_home") or "").strip()
                    else None,
                    claude_bin=str(body.get("claude_bin") or "").strip() or None,
                    timeout=float(body.get("timeout", 120.0)),
                    dry_run=bool(body.get("dry_run", False)),
                    arm_trae_hooks=bool(body.get("arm_trae_hooks", False)),
                    trae_hooks_db=self._absolute_path(str(body["trae_hooks_db"]), "TRAE Hooks 数据库路径")
                    if str(body.get("trae_hooks_db") or "").strip()
                    else None,
                    register_claude_desktop=bool(body.get("register_claude_desktop", True)),
                )
            except passport_cli.AttachError as exc:
                detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
                raise HostError(exc.code, str(exc), detail) from exc
            with self.state.lock:
                self.state.passport_attach = result
            return result
        finally:
            self.state.job_lock.release()

    # ------------------------------------------------------------------
    # detach from a source session (phase 17)
    # ------------------------------------------------------------------
    @staticmethod
    def _same_path(left, right) -> bool:
        try:
            return Path(str(left)).resolve() == Path(str(right)).resolve()
        except OSError:
            return False

    @staticmethod
    def _is_within(child, parent) -> bool:
        try:
            Path(str(child)).resolve().relative_to(Path(str(parent)).resolve())
            return True
        except (ValueError, OSError):
            return False

    def _detach_home(self, body: dict, source: str) -> Path:
        value = str(body.get(f"{source}_home") or "").strip()
        if not value:
            source_paths = self.state.source_paths or {}
            value = str(source_paths.get(f"{source}_home") or "").strip()
        if not value:
            if source == "claude":
                return cn.resolve_claude_home(None)
            if source == "codex":
                return Path.home() / ".codex"
            if source == "antigravity":
                return ag.resolve_antigravity_home(None)
            if source == "cursor":
                return cu.resolve_cursor_user_dir(None)
            raise HostError("bad_source", "未知的来源。", source)
        path = self._absolute_path(value, f"{source} home")
        if source == "cursor":
            resolved = cu.resolve_cursor_user_dir(path)
            if resolved.is_dir():
                return resolved
        if not path.exists() or not path.is_dir():
            raise HostError("source_unavailable", f"{source} home 不存在。", str(path))
        return path

    def _cursor_cli_home(self, body: dict) -> Path:
        value = str(body.get("cursor_cli_home") or "").strip()
        if not value:
            source_paths = self.state.source_paths or {}
            value = str(source_paths.get("cursor_cli_home") or "").strip()
        if value:
            path = self._absolute_path(value, "cursor cli home")
            if not path.exists() or not path.is_dir():
                raise HostError("source_unavailable", "cursor cli home 不存在。", str(path))
            return path
        return cu.resolve_cursor_cli_home(None)

    def _trae_hooks_db(self, body: dict) -> Path:
        value = str(body.get("trae_hooks_db") or "").strip()
        if value:
            return self._absolute_path(value, "TRAE Hooks 采集库")
        source_db = str((self.state.source_paths or {}).get("trae_db") or "").strip()
        if source_db:
            return Path(source_db).expanduser()
        env_db = str(os.environ.get("AGENTTRANSFER_TRAE_HOOK_DB") or "").strip()
        return Path(env_db).expanduser() if env_db else th.default_db_path()

    def _trae_detach_env(self, body: dict) -> dict:
        try:
            self.console._ensure_hooks_current()
            self.console._sync_trae_outbox()
        except Exception:  # noqa: BLE001 - hook migration is best effort
            pass
        hooks_db = self._trae_hooks_db(body)
        repo_value = str(body.get("repo") or "").strip()
        repo: Path | None = None
        if repo_value:
            try:
                candidate = self._absolute_path(repo_value, "项目仓库")
                if candidate.is_dir():
                    repo = candidate
            except HostError:
                repo = None
        adapter = sa.TraeAdapter(db_path=hooks_db)
        try:
            detect = adapter.detect()
        except Exception as exc:  # noqa: BLE001 - report as state, not HTTP 500
            detect = {
                "status": "error",
                "hooks_db_exists": hooks_db.is_file(),
                "event_count": 0,
                "session_count": 0,
                "latest": None,
                "limitations": [f"读取 TRAE Hooks 采集库失败: {exc}"],
                "capabilities": {},
            }
        status = str(detect.get("status") or "not_found")
        limitations = [str(item) for item in (detect.get("limitations") or []) if item]
        policy_raw = th.load_collector_policy(hooks_db) or {}
        policy_path = th.policy_path(hooks_db)
        collector_policy = {
            "path": str(policy_path),
            "exists": policy_path.is_file(),
            "paused": policy_raw.get("paused") is True,
            "save_user_prompt": policy_raw.get("save_user_prompt") is not False,
            "save_assistant_reply": policy_raw.get("save_assistant_reply") is not False,
        }
        repo_hooks_config = None
        if repo is not None:
            config_path = repo / ".trae" / "hooks.json"
            config_exists = config_path.is_file()
            managed = False
            if config_exists:
                try:
                    managed = th.MANAGED_MARKER in config_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
                except OSError:
                    managed = False
            repo_hooks_config = {
                "path": str(config_path),
                "exists": config_exists,
                "managed": managed,
            }
        sessions_out: list[dict] = []
        stats = {
            "sessions": 0,
            "sessions_total": int(detect.get("session_count") or 0),
            "events": int(detect.get("event_count") or 0),
            "user_messages": 0,
            "assistant_replies": 0,
            "incomplete_turns": 0,
            "orphan_stop_events": 0,
            "duplicate_pairs": 0,
            "integrity_failures": 0,
        }
        attribution_counts = {"verified": 0, "mismatch": 0, "recorded": 0, "unverified": 0}
        if status == "available":
            try:
                listed, list_limits = adapter.list_sessions(max_sessions=200)
            except Exception as exc:  # noqa: BLE001
                listed = []
                list_limits = []
                status = "error"
                limitations.append(f"读取 TRAE Hooks 会话列表失败: {exc}")
            for item in list_limits:
                if item and str(item) not in limitations:
                    limitations.append(str(item))
            for descriptor in listed:
                sid = str(descriptor.get("source_session_id") or "").strip()
                if not sid:
                    continue
                bundle = adapter.read_messages(sid)
                session = bundle.get("session") or {}
                metadata = session.get("metadata") or descriptor.get("metadata") or {}
                messages = bundle.get("messages") or []
                user_messages = sum(1 for msg in messages if msg.get("role") == "user")
                assistant_replies = sum(1 for msg in messages if msg.get("role") == "assistant")
                incomplete_turns = int(metadata.get("missing_stop_turns") or 0)
                orphan_stop_events = int(metadata.get("orphan_stop_events") or 0)
                duplicate_pairs = int(metadata.get("duplicate_pairs") or 0)
                integrity_failures = int(metadata.get("integrity_failures") or 0)
                candidates = list(
                    session.get("project_candidates")
                    or descriptor.get("project_candidates")
                    or []
                )
                if not candidates:
                    cwd_hint = session.get("cwd") or descriptor.get("cwd")
                    if cwd_hint:
                        candidates = [cwd_hint]
                attribution = passport_cli.trae_project_attribution(candidates, repo)
                attribution_counts[attribution["status"]] = (
                    attribution_counts.get(attribution["status"], 0) + 1
                )
                record_count = (
                    session.get("record_count")
                    or descriptor.get("record_count")
                    or metadata.get("event_count")
                    or 0
                )
                sessions_out.append(
                    {
                        "source": "trae",
                        "session_id": sid,
                        "source_session_id": sid,
                        "title": descriptor.get("title") or session.get("title") or "",
                        "title_source": descriptor.get("title_source")
                        or session.get("title_source")
                        or "",
                        "preview": descriptor.get("preview") or session.get("preview") or "",
                        "cwd": session.get("cwd") or descriptor.get("cwd"),
                        "project_candidates": candidates,
                        "project_attribution": attribution,
                        "updated_at": session.get("updated_at") or descriptor.get("updated_at"),
                        "created_at": session.get("created_at"),
                        "record_count": record_count,
                        "records": record_count,
                        "message_count": len(messages),
                        "user_messages": user_messages,
                        "assistant_replies": assistant_replies,
                        "tool_calls": 0,
                        "incomplete_turns": incomplete_turns,
                        "orphan_stop_events": orphan_stop_events,
                        "duplicate_pairs": duplicate_pairs,
                        "integrity_failures": integrity_failures,
                        "capture_method": "trae_hook",
                        "capture_status": session.get("capture_status")
                        or descriptor.get("capture_status")
                        or "captured",
                        "limitations": [
                            str(x)
                            for x in (
                                session.get("limitations")
                                or descriptor.get("limitations")
                                or []
                            )
                            if x
                        ],
                    }
                )
                stats["user_messages"] += user_messages
                stats["assistant_replies"] += assistant_replies
                stats["incomplete_turns"] += incomplete_turns
                stats["orphan_stop_events"] += orphan_stop_events
                stats["duplicate_pairs"] += duplicate_pairs
                stats["integrity_failures"] += integrity_failures
        stats["sessions"] = len(sessions_out)
        stats["sessions_total"] = max(stats["sessions_total"], stats["sessions"])
        if repo is None:
            attribution_status = "not_checked"
        elif sessions_out and attribution_counts.get("verified") == len(sessions_out):
            attribution_status = "verified"
        elif attribution_counts.get("mismatch"):
            attribution_status = "mismatch"
        else:
            attribution_status = "unverified"
        return {
            "source": "trae",
            "available": True,
            "mode": "collected",
            "hooks_db": str(hooks_db),
            "hooks_db_exists": bool(detect.get("hooks_db_exists")),
            "hooks_status": status,
            "hooks_connected": status == "available",
            "install_path": detect.get("install_path"),
            "global_hooks_config_exists": bool(detect.get("global_hooks_config_exists")),
            "last_event_at": detect.get("latest"),
            "event_count": stats["events"],
            "session_count": stats["sessions_total"],
            "repo": str(repo.resolve()) if repo is not None else None,
            "repo_hooks_config": repo_hooks_config,
            "collector_policy": collector_policy,
            "project_attribution": {
                "repo": str(repo.resolve()) if repo is not None else None,
                "status": attribution_status,
                "counts": attribution_counts,
            },
            "sessions": sessions_out,
            "stats": stats,
            "capabilities": detect.get("capabilities") or {},
            "uncollected": [
                "tool_calls",
                "tool_results",
                "approvals",
                "system_prompt",
                "model",
                "attachments",
                "intermediate_assistant_steps",
            ],
            "limitations": limitations,
            "max_sessions": 200,
        }

    def _detach_source(self, body: dict) -> dict:
        source = str(body.get("source") or "").strip()
        if source not in (
            "claude",
            "codex",
            "legacy",
            "trae",
            "paste",
            "antigravity",
            "cursor",
        ):
            raise HostError(
                "bad_source",
                "来源必须是 claude、codex、legacy、trae、paste、antigravity 或 cursor。",
                source,
            )
        session_id = str(body.get("session_id") or "").strip()
        session_ids: list[str] = []
        raw_ids = body.get("session_ids")
        if isinstance(raw_ids, list):
            for value in raw_ids:
                candidate = str(value or "").strip()
                if candidate and candidate not in session_ids:
                    session_ids.append(candidate)
        if session_id and session_id not in session_ids:
            session_ids.insert(0, session_id)
        if not session_ids and session_id:
            session_ids = [session_id]
        if len(session_ids) > 50:
            raise HostError("too_many_sessions", "一次最多选择 50 个会话。", len(session_ids))

        def _cwd_key(value) -> str | None:
            text = str(value or "").strip()
            if not text:
                return None
            if text.startswith("\\\\?\\"):
                text = text[4:]
            return os.path.normcase(text.replace("/", "\\").rstrip("\\"))

        def _multi_key(prefix: str, primary_key: str) -> str:
            if len(session_ids) == 1:
                return primary_key
            digest = hashlib.sha256("\n".join(session_ids).encode("utf-8")).hexdigest()[:16]
            return f"{prefix}:multi-{digest}"

        info = {
            "source": source,
            "session_id": None,
            "session_ids": [],
            "home": None,
            "bundle": None,
            "repo": None,
            "key": "",
            "source_doc": {"kind": source},
        }
        if source == "claude":
            if not session_ids:
                raise HostError("bad_session", "Claude 会话 ID 不合法。", session_id)
            for sid in session_ids:
                if not dj.valid_session_id(sid):
                    raise HostError("bad_session", "Claude 会话 ID 不合法。", sid)
            home = self._detach_home(body, "claude")
            if not cn.claude_project_roots(home):
                raise HostError(
                    "source_unavailable",
                    "Claude 会话目录不存在；不扫描磁盘猜测会话。",
                    str(home / "projects"),
                )
            project_keys: list[str] = []
            for sid in session_ids:
                try:
                    path = cn.find_session_file(home, sid)
                except cn.ClaudeSourceError as exc:
                    raise HostError("bad_session", "会话不在 Claude 存储中。", str(exc)) from exc
                workspace = cn.session_workspace(path)
                cwd_value = workspace.get("project_path") or workspace.get("raw_cwd")
                key_value = _cwd_key(cwd_value)
                if not key_value:
                    key_value = f"group:{path.parent.name.lower()}"
                project_keys.append(key_value)
            if len(set(project_keys)) > 1:
                raise HostError(
                    "mixed_projects",
                    "一次只能选择同一个项目下的 Claude 会话。",
                    "；".join(f"{sid[:12]} → {key}" for sid, key in zip(session_ids, project_keys)),
                )
            info.update(
                {
                    "session_id": session_ids[0],
                    "session_ids": session_ids,
                    "home": home,
                    "key": _multi_key("claude", dj.key_for_claude(session_ids[0])),
                    "source_doc": {
                        "kind": "claude",
                        "session_id": session_ids[0],
                        "session_ids": session_ids,
                    },
                }
            )
            self.state.last_dirs["claude_home"] = str(home.parent if home.name else home)
            return info
        if source == "codex":
            if not session_ids:
                raise HostError("bad_session", "Codex 会话 ID 不合法。", session_id)
            for sid in session_ids:
                if not dj.valid_session_id(sid):
                    raise HostError("bad_session", "Codex 会话 ID 不合法。", sid)
            home = self._detach_home(body, "codex")
            probe = passport_cli.probe_codex(home)
            if not probe.get("available"):
                raise HostError(
                    "source_unavailable",
                    "Codex 源不可用；不回退 legacy。",
                    json.dumps(probe.get("limitations") or [], ensure_ascii=False),
                )
            sessions, _ = passport_cli.list_codex_sessions(home, limit=10000)
            by_id = {item.get("session_id"): item for item in sessions}
            project_keys = []
            for sid in session_ids:
                item = by_id.get(sid)
                if item is None:
                    raise HostError("bad_session", "会话不在 Codex 存储中。", sid)
                key_value = _cwd_key(item.get("cwd"))
                if not key_value:
                    key_value = (
                        f"project:{item.get('project')}"
                        if item.get("project")
                        else "ungrouped"
                    )
                project_keys.append(key_value)
            if len(set(project_keys)) > 1:
                raise HostError(
                    "mixed_projects",
                    "一次只能选择同一个项目下的 Codex 会话。",
                    "；".join(f"{sid[:12]} → {key}" for sid, key in zip(session_ids, project_keys)),
                )
            info.update(
                {
                    "session_id": session_ids[0],
                    "session_ids": session_ids,
                    "home": home,
                    "key": _multi_key("codex", dj.key_for_codex(session_ids[0])),
                    "source_doc": {
                        "kind": "codex",
                        "session_id": session_ids[0],
                        "session_ids": session_ids,
                    },
                }
            )
            self.state.last_dirs["codex_home"] = str(home.parent if home.name else home)
            return info
        if source == "antigravity":
            if not session_ids:
                raise HostError("bad_session", "Antigravity 会话 ID 不合法。", session_id)
            for sid in session_ids:
                if not dj.valid_session_id(sid):
                    raise HostError("bad_session", "Antigravity 会话 ID 不合法。", sid)
            home = self._detach_home(body, "antigravity")
            detected = ag.detect_antigravity(home)
            if not detected.get("found"):
                raise HostError(
                    "source_unavailable",
                    "Antigravity 源不可用；不回退 legacy。",
                    str(home),
                )
            sessions, limitations = ag.scan_sessions(home, max_sessions=10000)
            by_id = {item.get("session_id"): item for item in sessions}
            project_keys = []
            for sid in session_ids:
                item = by_id.get(sid)
                if item is None:
                    raise HostError("bad_session", "会话不在 Antigravity 存储中。", sid)
                key_value = _cwd_key(item.get("project_path") or item.get("cwd"))
                if not key_value:
                    key_value = (
                        f"project:{item.get('project')}"
                        if item.get("project")
                        else "ungrouped"
                    )
                project_keys.append(key_value)
            if len(set(project_keys)) > 1:
                raise HostError(
                    "mixed_projects",
                    "一次只能选择同一个项目下的 Antigravity 会话。",
                    "；".join(f"{sid[:12]} → {key}" for sid, key in zip(session_ids, project_keys)),
                )
            try:
                base_key = dj.key_for_antigravity(session_ids[0])
            except dj.DetachJobError as exc:
                raise HostError(exc.code, exc.message, exc.detail) from exc
            info.update(
                {
                    "session_id": session_ids[0],
                    "session_ids": session_ids,
                    "home": home,
                    "key": _multi_key("antigravity", base_key),
                    "source_doc": {
                        "kind": "antigravity",
                        "session_id": session_ids[0],
                        "session_ids": session_ids,
                    },
                }
            )
            self.state.last_dirs["antigravity_home"] = str(home.parent if home.name else home)
            return info
        if source == "cursor":
            if not session_ids:
                raise HostError("bad_session", "Cursor 会话 ID 不合法。", session_id)
            for sid in session_ids:
                if not dj.valid_session_id(sid):
                    raise HostError("bad_session", "Cursor 会话 ID 不合法。", sid)
            home = self._detach_home(body, "cursor")
            cli_home = self._cursor_cli_home(body)
            detected = cu.detect_cursor(home)
            sessions, limitations = cu.scan_sessions(
                home, max_sessions=10000, cli_home=cli_home
            )
            if not detected.get("found") and not sessions:
                raise HostError(
                    "source_unavailable",
                    "Cursor 源不可用；不回退 legacy。",
                    str(home),
                )
            by_id = {item.get("session_id"): item for item in sessions}
            project_keys = []
            for sid in session_ids:
                item = by_id.get(sid)
                if item is None:
                    raise HostError("bad_session", "会话不在 Cursor 存储中。", sid)
                key_value = _cwd_key(item.get("project_path") or item.get("cwd"))
                if not key_value:
                    key_value = (
                        f"project:{item.get('project')}"
                        if item.get("project")
                        else "ungrouped"
                    )
                project_keys.append(key_value)
            if len(set(project_keys)) > 1:
                raise HostError(
                    "mixed_projects",
                    "一次只能选择同一个项目下的 Cursor 会话。",
                    "；".join(f"{sid[:12]} → {key}" for sid, key in zip(session_ids, project_keys)),
                )
            try:
                base_key = dj.key_for_cursor(session_ids[0])
            except dj.DetachJobError as exc:
                raise HostError(exc.code, exc.message, exc.detail) from exc
            info.update(
                {
                    "session_id": session_ids[0],
                    "session_ids": session_ids,
                    "home": home,
                    "cursor_cli_home": cli_home,
                    "key": _multi_key("cursor", base_key),
                    "source_doc": {
                        "kind": "cursor",
                        "session_id": session_ids[0],
                        "session_ids": session_ids,
                        "cursor_cli_home": str(cli_home),
                    },
                }
            )
            self.state.last_dirs["cursor_home"] = str(home.parent if home.name else home)
            return info
        if source == "trae":
            repo_value = str(body.get("repo") or "").strip()
            disk_only_raw = body.get("disk_only")
            if disk_only_raw is not None and not isinstance(disk_only_raw, bool):
                raise HostError("bad_request", "disk_only 必须是布尔值。", repr(disk_only_raw))
            trae_mode = str(body.get("trae_mode") or "").strip()
            if trae_mode and trae_mode not in ("collected", "disk_only"):
                raise HostError("bad_request", "TRAE 交出方式只能是 collected 或 disk_only。", trae_mode)
            if trae_mode == "disk_only" and disk_only_raw is False:
                raise HostError("bad_request", "trae_mode=disk_only 与 disk_only=false 冲突。")
            if trae_mode == "collected" and disk_only_raw is True:
                raise HostError("bad_request", "trae_mode=collected 与 disk_only=true 冲突。")
            disk_only = (
                True
                if trae_mode == "disk_only"
                else (bool(disk_only_raw) if disk_only_raw is not None else False)
            )
            if not repo_value:
                raise HostError(
                    "source_unavailable",
                    "TRAE 交出需要选择包含项目源码的项目仓库。",
                    "disk_only=true" if disk_only else "collected",
                )
            repo = self._absolute_path(repo_value, "项目仓库")
            if not repo.is_dir():
                raise HostError("source_unavailable", "项目仓库不存在。", str(repo))
            if disk_only:
                if session_ids:
                    raise HostError(
                        "bad_request",
                        "仅项目现场模式不读取会话，请勿同时提交会话 ID。",
                    )
                try:
                    key = dj.key_for_legacy(repo)
                except dj.DetachJobError as exc:
                    raise HostError(exc.code, exc.message, exc.detail) from exc
                info.update(
                    {
                        "repo": repo,
                        "key": key,
                        "source_doc": {
                            "kind": "trae",
                            "disk_only": True,
                            "repo": str(repo),
                        },
                    }
                )
                self.state.last_dirs["detach_repo"] = str(repo)
                return info
            if not session_ids:
                raise HostError(
                    "bad_session",
                    "TRAE 已采集会话交出需要选择至少一个 Hooks 已采集会话；不会静默降级为仅项目现场。",
                    "session_ids_required",
                )
            for sid in session_ids:
                if not dj.valid_session_id(sid):
                    raise HostError("bad_session", "TRAE 会话 ID 不合法。", sid)
            hooks_db = self._trae_hooks_db(body)
            if not hooks_db.is_file():
                raise HostError(
                    "source_unavailable",
                    "TRAE Hooks 采集库不存在；不会静默降级为仅项目现场。",
                    str(hooks_db),
                )
            adapter = sa.TraeAdapter(db_path=hooks_db)
            try:
                detect = adapter.detect()
            except Exception as exc:  # noqa: BLE001
                raise HostError(
                    "source_unavailable",
                    "读取 TRAE Hooks 采集库失败；不会静默降级为仅项目现场。",
                    str(exc),
                ) from exc
            if detect.get("status") in ("not_found", "error"):
                raise HostError(
                    "source_unavailable",
                    "TRAE Hooks 采集库不可读或尚未就绪；不会静默降级为仅项目现场。",
                    json.dumps(
                        {
                            "hooks_db": str(hooks_db),
                            "status": detect.get("status"),
                            "limitations": (detect.get("limitations") or [])[:6],
                        },
                        ensure_ascii=False,
                    ),
                )
            try:
                listed, _list_limits = adapter.list_sessions(max_sessions=10000)
            except Exception as exc:  # noqa: BLE001
                raise HostError(
                    "source_unavailable",
                    "读取 TRAE Hooks 会话列表失败；不会静默降级为仅项目现场。",
                    str(exc),
                ) from exc
            by_id = {item.get("source_session_id"): item for item in listed}
            missing = [sid for sid in session_ids if sid not in by_id]
            if missing:
                raise HostError(
                    "bad_session",
                    "所选会话不在 TRAE Hooks 采集库中；不会自动改用仅项目现场。",
                    ", ".join(missing),
                )
            attributions = []
            for sid in session_ids:
                item = by_id[sid]
                candidates = list(item.get("project_candidates") or [])
                if not candidates and item.get("cwd"):
                    candidates = [item.get("cwd")]
                attribution = passport_cli.trae_project_attribution(candidates, repo)
                if attribution["status"] == "mismatch":
                    raise HostError(
                        "repo_mismatch",
                        "所选项目与 TRAE 会话记录的工作目录 / workspace_roots 不一致，拒绝迁移错误项目。",
                        json.dumps(attribution, ensure_ascii=False),
                    )
                attributions.append(
                    {
                        "session_id": sid,
                        "status": attribution["status"],
                        "reason": attribution["reason"],
                    }
                )
            try:
                key = _multi_key("trae", dj.key_for_trae(session_ids[0]))
            except dj.DetachJobError as exc:
                raise HostError(exc.code, exc.message, exc.detail) from exc
            info.update(
                {
                    "repo": repo,
                    "session_id": session_ids[0],
                    "session_ids": session_ids,
                    "trae_hooks_db": hooks_db,
                    "project_attribution": attributions,
                    "key": key,
                    "source_doc": {
                        "kind": "trae",
                        "capture_method": "trae_hook",
                        "disk_only": False,
                        "repo": str(repo),
                        "hooks_db": str(hooks_db),
                        "session_id": session_ids[0],
                        "session_ids": session_ids,
                    },
                }
            )
            self.state.last_dirs["detach_repo"] = str(repo)
            return info
        if source == "paste":
            text = body.get("paste_text")
            if not isinstance(text, str) or not text.strip():
                raise HostError("paste_empty", "粘贴内容为空。")
            if len(text) > pp.MAX_PASTE_CHARS:
                raise HostError(
                    "paste_too_large",
                    f"粘贴内容过长（{len(text)} 字符），上限 {pp.MAX_PASTE_CHARS} 字符。",
                )
            info.update(
                {
                    "paste_text": text,
                    "key": dj.key_for_paste(text),
                    "source_doc": {
                        "kind": "paste",
                        "sha256": hashlib.sha256(
                            text.encode("utf-8")
                        ).hexdigest(),
                        "char_count": len(text),
                        "attribution": "unverified",
                    },
                }
            )
            return info
        bundle_value = str(body.get("bundle") or "").strip()
        if not bundle_value:
            raise HostError("source_unavailable", "legacy 剥离需要选择交接文件或目录。")
        bundle = self._absolute_path(bundle_value, "legacy 交接文件")
        if not bundle.exists():
            raise HostError("source_unavailable", "legacy 交接文件不存在。", str(bundle))
        try:
            key = dj.key_for_legacy(bundle)
        except dj.DetachJobError as exc:
            raise HostError(exc.code, exc.message, exc.detail) from exc
        info.update(
            {
                "bundle": bundle,
                "key": key,
                "source_doc": {
                    "kind": "legacy",
                    "bundle": str(bundle),
                    "disk_only": bool(body.get("disk_only", False)),
                },
            }
        )
        self.state.last_dirs["detach_bundle"] = (
            str(bundle.parent) if bundle.is_file() else str(bundle)
        )
        return info

    def passport_clipboard_read(self, _body: dict) -> dict:
        try:
            text = pp.read_clipboard_text()
        except pp.PasteError as exc:
            raise HostError(exc.code, exc.message, exc.detail) from exc
        return {
            "text": text,
            "char_count": len(text),
            "limit": pp.MAX_PASTE_CHARS,
            "attribution": pp.ATTRIBUTION,
        }

    def passport_detach_env(self, body: dict) -> dict:
        source = str(body.get("source") or "").strip()
        if source not in (
            "claude",
            "codex",
            "legacy",
            "trae",
            "paste",
            "antigravity",
            "cursor",
        ):
            raise HostError(
                "bad_source",
                "来源必须是 claude、codex、legacy、trae、paste、antigravity 或 cursor。",
                source,
            )
        if source == "trae":
            return self._trae_detach_env(body)
        if source == "paste":
            return {
                "source": "paste",
                "available": True,
                "clipboard": True,
                "last_dirs": {},
                "sessions": [],
                "limitations": [
                    "粘贴文本不是原生导出；角色、时间与项目归属未核验。",
                    "只识别显式角色前缀（用户：/助手：/User:/Assistant: 等），其余保持 unknown。",
                ],
                "max_sessions": 0,
            }
        if source == "antigravity":
            home = self._detach_home(body, "antigravity")
            detected = ag.detect_antigravity(home)
            sessions, limitations = ag.session_summaries(home, max_sessions=200)
            sessions_out = []
            for item in sessions:
                row = dict(item)
                row["source"] = "antigravity"
                sessions_out.append(row)
            hidden = sum(1 for item in sessions_out if not item.get("visible", True))
            self.state.last_dirs["antigravity_home"] = str(home.parent if home.name else home)
            return {
                "source": "antigravity",
                "available": bool(detected.get("found")),
                "home": str(home.resolve()),
                "cli": ag.detect_antigravity_cli(),
                "sessions": sessions_out,
                "limitations": limitations,
                "max_sessions": 200,
                "hidden_count": hidden,
                "summary_db_found": bool(detected.get("summary_db_found")),
                "source_layer": (
                    "conversation_summaries_db"
                    if detected.get("summary_db_found")
                    else "brain_transcript"
                ),
            }
        if source == "cursor":
            home = self._detach_home(body, "cursor")
            cli_home = self._cursor_cli_home(body)
            detected = cu.detect_cursor(home)
            query_log: list = []
            sessions, limitations = cu.session_summaries(
                home, max_sessions=200, cli_home=cli_home, query_log=query_log
            )
            sessions_out = []
            for item in sessions:
                row = dict(item)
                row["source"] = "cursor"
                sessions_out.append(row)
            hidden = sum(1 for item in sessions_out if not item.get("visible", True))
            available = bool(detected.get("found") or sessions_out)
            self.state.last_dirs["cursor_home"] = str(home.parent if home.name else home)
            return {
                "source": "cursor",
                "available": available,
                "home": str(home.resolve()),
                "cursor_cli_home": str(cli_home.resolve()),
                "cli": cu.detect_cursor_cli(),
                "sessions": sessions_out,
                "limitations": limitations,
                "max_sessions": 200,
                "hidden_count": hidden,
                "source_layer": (
                    "cursorDiskKV"
                    if (home / "globalStorage" / "state.vscdb").is_file()
                    else "agent_transcripts_jsonl"
                ),
                "query_log": list(query_log),
            }
        if source == "claude":
            home = self._detach_home(body, "claude")
            cli = cn.detect_claude_cli(None)
            sessions, limitations = cn.session_summaries(home, max_sessions=200)
            self.state.last_dirs["claude_home"] = str(home.parent if home.name else home)
            return {
                "source": "claude",
                "available": bool(cn.claude_project_roots(home)),
                "home": str(home.resolve()),
                "cli": cli,
                "sessions": sessions,
                "limitations": limitations,
                "max_sessions": 200,
            }
        if source == "codex":
            home = self._detach_home(body, "codex")
            probe = passport_cli.probe_codex(home)
            sessions, limitations = passport_cli.list_codex_sessions(home, limit=200)
            limitations = list(dict.fromkeys((probe.get("limitations") or []) + limitations))
            backend = zb.detect_backend(body.get("zstd"))
            zstd = backend.info()
            zstd["sample"] = None
            compressed = next(
                (item for item in sessions if item.get("rollout_compressed")), None
            )
            if backend.available and compressed and compressed.get("rollout_path"):
                try:
                    loaded = passport_cli.load_codex_rollout(
                        compressed["rollout_path"],
                        codex_home=home,
                        zstd_path=body.get("zstd"),
                    )
                    zstd["sample"] = {
                        "session_id": compressed.get("session_id"),
                        "status": loaded.get("status"),
                        "source": loaded.get("source"),
                        "reason": loaded.get("reason"),
                        "record_count": loaded.get("record_count"),
                        "invalid_json_lines": loaded.get("invalid_json_lines"),
                        "compressed_sha256": loaded.get("compressed_sha256"),
                        "decompressed_sha256": loaded.get("decompressed_sha256"),
                        "compressed_bytes": (
                            Path(compressed["rollout_path"]).stat().st_size
                            if Path(compressed["rollout_path"]).is_file()
                            else None
                        ),
                    }
                except (OSError, zb.ZstdError) as exc:
                    zstd["sample"] = {
                        "session_id": compressed.get("session_id"),
                        "status": "error",
                        "reason": getattr(exc, "code", type(exc).__name__),
                        "detail": str(exc),
                    }
            if not backend.available:
                limitations.append(f"zstd 后端不可用: {backend.reason}")
            self.state.last_dirs["codex_home"] = str(home.parent if home.name else home)
            return {
                "source": "codex",
                "available": bool(probe.get("available")),
                "home": str(home.resolve()),
                "cli": None,
                "sessions": sessions,
                "limitations": limitations,
                "max_sessions": 200,
                "zstd": zstd,
            }
        return {
            "source": "legacy",
            "available": True,
            "home": None,
            "cli": None,
            "sessions": [],
            "limitations": ["旧格式交接包不列会话；请选择 .agenttransfer、handoff.json 或解包目录。"],
            "max_sessions": 0,
        }

    def _detach_out(self, body: dict, source_info: dict) -> Path:
        out = self._absolute_path(str(body.get("out") or ""), "交接包保存位置")
        if out.exists() and not out.is_dir():
            raise HostError("bad_output", "这个保存位置已经存在，但不是文件夹。请换一个位置。", str(out))
        home = source_info.get("home")
        if home is not None and self._is_within(out, home):
            raise HostError(
                "bad_output",
                "交接包不能保存在来源的会话目录里，请换一个位置。",
                f"out={out} home={home}",
            )
        bundle = source_info.get("bundle")
        if bundle is not None:
            if bundle.is_dir() and self._is_within(out, bundle):
                raise HostError(
                    "bad_output", "交接包不能保存在来源交接文件夹里，请换一个位置。", str(out)
                )
            if bundle.is_file() and self._same_path(out, bundle):
                raise HostError("bad_output", "交接包保存位置不能和原来的交接文件相同。", str(out))
        repo = source_info.get("repo")
        if repo is not None and self._is_within(out, repo):
            raise HostError("bad_output", "交接包不能保存在项目仓库里，请换一个位置。", str(repo))
        return out

    def _detach_already(self, published: dict) -> dict:
        result = published.get("result") or {}
        return {
            "ok": True,
            "job_id": published.get("job_id"),
            "state": "published",
            "already_detached": True,
            "job": published,
            "result": result,
            "warnings": ["already_detached"],
        }

    def passport_detach_start(self, body: dict) -> dict:
        source_info = self._detach_source(body)
        if source_info["source"] == "legacy":
            self.legacy_removed({})
        out = self._detach_out(body, source_info)
        repo_value = str(body.get("repo") or "").strip()
        repo = self._absolute_path(repo_value, "关联代码项目") if repo_value else None
        handoff_value = str(body.get("handoff") or "").strip()
        handoff = self._absolute_path(handoff_value, "补充已有交接材料") if handoff_value else None
        capture_git = body.get("capture_git", False)
        allow_unknown_project = body.get("allow_unknown_project", False)
        force_stale = body.get("force_stale", False)
        if "extract_drafts" in body and body.get("extract_drafts") is not None:
            extract_drafts = body.get("extract_drafts")
        else:
            # 草稿提取已改为默认自动执行：Codex 来源满足条件时自动提取，
            # 失败不影响正常交接，也不会写入正式开发记忆。
            extract_drafts = source_info["source"] == "codex"
        disk_only = body.get("disk_only", False)
        zstd_path = str(body.get("zstd") or "").strip() or None
        for name, value in (
            ("capture_git", capture_git),
            ("allow_unknown_project", allow_unknown_project),
            ("force_stale", force_stale),
            ("extract_drafts", extract_drafts),
            ("disk_only", disk_only),
        ):
            if not isinstance(value, bool):
                raise HostError("bad_request", f"{name} 必须是布尔值。", repr(value))
        if extract_drafts and source_info["source"] != "codex":
            raise HostError("bad_request", "extract_drafts 仅支持 Codex。")
        if disk_only and source_info["source"] not in ("legacy", "trae"):
            raise HostError("bad_request", "disk_only 仅支持 legacy 或 TRAE。")
        if source_info["source"] == "trae":
            if disk_only and not source_info.get("repo"):
                raise HostError("source_unavailable", "TRAE 仅交接代码与项目资料模式需要选择代码项目。")
            if not disk_only and not (
                source_info.get("session_ids") and source_info.get("trae_hooks_db")
            ):
                raise HostError(
                    "bad_request",
                    "TRAE 已采集会话交出需要选择 Hooks 已采集会话；不会静默降级为仅项目现场。",
                )
        if source_info["source"] == "paste" and (
            repo_value or handoff_value or capture_git or extract_drafts
        ):
            raise HostError(
                "bad_request",
                "paste 来源不接受仓库、handoff、Git 捕获或草稿参数。",
            )

        key = source_info["key"]
        existing = dj.check_output(self.state.runtime, key, out)
        status = existing.get("status")
        warning = None
        existing_job = None
        if status == "already_detached":
            return self._detach_already(existing["job"])
        if status == "existing_output_invalid":
            published = existing.get("job") or {}
            raise HostError(
                "existing_output_invalid",
                "同会话同输出已有 published 记录，但 Passport 校验失败；请换输出或显式删除。",
                json.dumps(
                    {"job_id": published.get("job_id"), "out": str(out)},
                    ensure_ascii=False,
                ),
            )
        if status == "already_detached_elsewhere":
            warning = "already_detached_elsewhere"
            existing_job = existing.get("job")
        elif status == "output_not_empty":
            raise HostError(
                "output_not_empty",
                "这个文件夹里已有其他文件，不能直接保存交接包。请换一个新的空文件夹，或先把旧文件夹移走；已有文件不会被改动。",
                str(out),
            )
        elif status == "bad_output":
            raise HostError("bad_output", "输出目录不可读。", str(out))

        self.state.acquire_job()
        lock = None
        job_id = dj.new_job_id()
        try:
            auto_recovered = False
            try:
                lock = dj.acquire_lock(
                    self.state.runtime,
                    key,
                    job_id=job_id,
                    host="desktop",
                    force_stale=force_stale,
                )
            except dj.DetachJobError as exc:
                if exc.code == "lock_stale" and not force_stale:
                    info = exc.details if isinstance(exc.details, dict) else {}
                    # 旧进程已明确退出（有效锁元数据 + owner_alive=False）时，
                    # 安全校验通过后自动归档并恢复，无需用户确认。
                    if (
                        info.get("valid") is True
                        and info.get("owner_alive") is False
                        and info.get("stale_reason") == "owner_dead"
                    ):
                        try:
                            lock = dj.acquire_lock(
                                self.state.runtime,
                                key,
                                job_id=job_id,
                                host="desktop",
                                force_stale=True,
                            )
                        except dj.DetachJobError as retry_exc:
                            if retry_exc.code in (
                                "detach_locked",
                                "lock_stale",
                                "lock_unwritable",
                            ):
                                raise HostError(
                                    retry_exc.code,
                                    retry_exc.message,
                                    retry_exc.detail,
                                ) from retry_exc
                            raise
                        auto_recovered = True
                    else:
                        # 超时锁（旧进程可能仍在运行）或损坏锁：要求用户确认后重试。
                        detail = dict(info) if info else {}
                        detail["needs_confirmation"] = True
                        raise HostError(
                            "lock_stale",
                            "上一次交接任务可能未正常结束，请确认之前的生成任务已经停止，避免重复写入。",
                            json.dumps(detail, ensure_ascii=False),
                        ) from exc
                elif exc.code in ("detach_locked", "lock_stale", "lock_unwritable"):
                    raise HostError(exc.code, exc.message, exc.detail) from exc
                else:
                    raise
            job_id = lock["job_id"]
            warnings = [warning] if warning else []
            if auto_recovered:
                warnings.append("lock_auto_recovered")
            if source_info["source"] == "legacy":
                if capture_git:
                    warnings.append("legacy_capture_git_ignored")
                if repo is not None:
                    warnings.append("legacy_repo_ignored")
                if handoff is not None:
                    warnings.append("legacy_handoff_ignored")
            temp_out = str(out.parent / f"{out.name}.tmp-*")
            try:
                state = dj.create_job(
                    self.state.runtime,
                    key=key,
                    source=source_info["source_doc"],
                    out=out,
                    temp_out=temp_out,
                    host="desktop",
                    owner_token=lock["owner_token"],
                    job_id=job_id,
                    warnings=warnings,
                )
            except dj.DetachJobError as exc:
                raise HostError(exc.code, exc.message, exc.detail) from exc
            with self.state.lock:
                self.state.detach_job_id = job_id
                self.state.detach_last = state
            if lock.get("forced"):
                warnings.append("lock_forced")
                if auto_recovered:
                    warnings.append("lock_auto_recovered")
                dj.append_event(
                    dj.job_dir(self.state.runtime, job_id),
                    {
                        "at": dj.now_iso(),
                        "event": "lock_forced",
                        "stale_reason": lock.get("stale_reason"),
                        "auto_recovered": auto_recovered,
                    },
                )
                dj.transition(
                    self.state.runtime, job_id, "probing", warnings=warnings
                )

            def progress(stage: str) -> None:
                if stage not in dj.RUNNING_STAGES:
                    return
                try:
                    dj.transition(
                        self.state.runtime, job_id, stage, warnings=warnings
                    )
                except dj.DetachJobError as exc:
                    warnings.append(f"state_write_failed:{exc.code}")

            try:
                if source_info["source"] == "claude":
                    detach = passport_cli.detach_claude(
                        source_info["session_id"],
                        out,
                        claude_home=source_info["home"],
                        repo=str(repo) if repo else None,
                        handoff=handoff,
                        allow_unknown_project=allow_unknown_project,
                        capture_git=capture_git,
                        progress=progress,
                        session_ids=source_info.get("session_ids") or None,
                    )
                elif source_info["source"] == "codex":
                    detach = passport_cli.detach_codex(
                        source_info["session_id"],
                        out,
                        repo=str(repo) if repo else None,
                        codex_home=source_info["home"],
                        handoff=handoff,
                        allow_unknown_project=allow_unknown_project,
                        capture_git=capture_git,
                        zstd_path=zstd_path,
                        extract_drafts=extract_drafts,
                        progress=progress,
                        session_ids=source_info.get("session_ids") or None,
                    )
                elif source_info["source"] == "antigravity":
                    detach = passport_cli.detach_antigravity(
                        source_info["session_id"],
                        out,
                        antigravity_home=source_info["home"],
                        repo=str(repo) if repo else None,
                        handoff=handoff,
                        allow_unknown_project=allow_unknown_project,
                        capture_git=capture_git,
                        progress=progress,
                        session_ids=source_info.get("session_ids") or None,
                    )
                elif source_info["source"] == "cursor":
                    detach = passport_cli.detach_cursor(
                        source_info["session_id"],
                        out,
                        cursor_home=source_info["home"],
                        cursor_cli_home=source_info.get("cursor_cli_home"),
                        repo=str(repo) if repo else None,
                        handoff=handoff,
                        allow_unknown_project=allow_unknown_project,
                        capture_git=capture_git,
                        progress=progress,
                        session_ids=source_info.get("session_ids") or None,
                    )
                elif source_info["source"] == "paste":
                    detach = passport_cli.detach_paste(
                        source_info.get("paste_text") or "",
                        out,
                        progress=progress,
                    )
                elif source_info["source"] == "trae":
                    trae_repo = (
                        str(source_info["repo"]) if source_info.get("repo") else None
                    )
                    if disk_only:
                        detach = passport_cli.detach_trae(
                            "disk-only",
                            out,
                            repo=trae_repo,
                            disk_only=True,
                            handoff=handoff,
                            allow_unknown_project=allow_unknown_project,
                            progress=progress,
                        )
                    else:
                        trae_session_ids = source_info.get("session_ids") or []
                        detach = passport_cli.detach_trae(
                            trae_session_ids[0],
                            out,
                            repo=trae_repo,
                            trae_hooks_db=source_info.get("trae_hooks_db"),
                            session_ids=trae_session_ids,
                            disk_only=False,
                            handoff=handoff,
                            allow_unknown_project=allow_unknown_project,
                            progress=progress,
                        )
                else:
                    detach = passport_cli.detach_legacy(
                        source_info["bundle"],
                        out,
                        progress=progress,
                        disk_only=disk_only,
                    )
            except Exception as exc:  # noqa: BLE001 - jobs persist every failure
                if isinstance(exc, passport_cli.SourceError):
                    code = exc.code
                    detail = (
                        json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
                    )
                elif isinstance(exc, pc.PassportError):
                    code = "passport_invalid"
                    detail = str(exc)
                elif isinstance(exc, OSError):
                    code = "io_error"
                    detail = str(exc)
                else:
                    code = "internal"
                    detail = "".join(
                        traceback.format_exception_only(type(exc), exc)
                    ).strip()
                error = {"code": code, "message": str(exc), "detail": detail}
                actual_temp = None
                try:
                    candidates = sorted(
                        out.parent.glob(f"{out.name}.tmp-{os.getpid()}-*"),
                        key=lambda item: item.stat().st_mtime,
                    )
                    if candidates:
                        actual_temp = str(candidates[-1])
                except OSError:
                    actual_temp = None
                try:
                    failed_state = dj.transition(
                        self.state.runtime, job_id, "failed", error=error, warnings=warnings
                    )
                    if actual_temp:
                        dj.update_temp_out(self.state.runtime, job_id, actual_temp)
                        failed_state = dj.read_state(self.state.runtime, job_id)
                    with self.state.lock:
                        self.state.detach_last = failed_state
                    dj.append_event(
                        dj.job_dir(self.state.runtime, job_id),
                        {
                            "at": dj.now_iso(),
                            "event": "detach_failed",
                            "error_code": code,
                            "temp_out": actual_temp or temp_out,
                        },
                    )
                except dj.DetachJobError:
                    pass
                raise HostError(
                    code,
                    str(exc),
                    json.dumps(
                        {
                            "job_id": job_id,
                            "out": str(out),
                            "temp_out": actual_temp or temp_out,
                            "detail": detail,
                        },
                        ensure_ascii=False,
                    ),
                ) from exc

            detach_warnings = detach.get("warnings")
            if isinstance(detach_warnings, list):
                for item in detach_warnings:
                    if isinstance(item, str) and item not in warnings:
                        warnings.append(item)
            job_dir = dj.job_dir(self.state.runtime, job_id)
            report_path = job_dir / "detach-report.json"
            try:
                pc.write_json_atomic(report_path, detach)
            except OSError:
                warnings.append("report_copy_failed")
                report_path = None
            drafts_summary = detach.get("drafts") or {
                "status": "disabled",
                "canonical": False,
            }
            drafts_document = None
            drafts_markdown = None
            if drafts_summary.get("status") == "draft":
                try:
                    drafts_document = pc.read_json(
                        out / "session" / "extraction" / "drafts.json"
                    )
                    drafts_markdown = (
                        out / "session" / "extraction" / "drafts.md"
                    ).read_text(encoding="utf-8", errors="replace")
                except (OSError, pc.PassportError):
                    warnings.append("drafts_read_failed")
            result = {
                "passport": detach.get("passport") or str(out.resolve()),
                "report_path": str(report_path) if report_path else None,
                "message_count": detach.get("message_count"),
                "tool_record_count": (
                    detach.get("tool_item_count")
                    if detach.get("tool_item_count") is not None
                    else detach.get("tool_call_count")
                ),
                "capture_method": detach.get("capture_method"),
                "source_kind": detach.get("source"),
                "passport_id": detach.get("passport_id"),
                "source_hashes": detach.get("source_hashes")
                or {"before": None, "after": None},
                "full_agent_transfer": bool(detach.get("full_agent_transfer", False)),
                "fidelity": detach.get("fidelity"),
                "turn_count": detach.get("turn_count"),
                "tool_call_count": detach.get("tool_call_count"),
                "turn_source": detach.get("turn_source"),
                "attribution": detach.get("attribution"),
                "role_counts": detach.get("role_counts"),
                "capture_method": detach.get("capture_method"),
                "project_attribution": detach.get("project_attribution"),
                "trae_hook_stats": detach.get("trae_hook_stats"),
                "sessions_included": detach.get("sessions_included"),
                "session_ids": detach.get("session_ids"),
                "disk_only": detach.get("disk_only"),
                "statement": detach.get("statement"),
                "drafts": drafts_summary,
                "drafts_document": drafts_document,
                "drafts_markdown": drafts_markdown,
            }
            final_state = dj.transition(
                self.state.runtime, job_id, "published", result=result, warnings=warnings
            )
            dj.append_event(
                dj.job_dir(self.state.runtime, job_id),
                {"at": dj.now_iso(), "event": "published"},
            )
            with self.state.lock:
                self.state.detach_last = final_state
            response = {
                "ok": True,
                "job_id": job_id,
                "state": "published",
                "already_detached": False,
                "job": final_state,
                "result": result,
                "detach": detach,
                "warnings": final_state.get("warnings") or [],
            }
            if existing_job is not None:
                old_result = existing_job.get("result") or {}
                response["existing"] = {
                    "job_id": existing_job.get("job_id"),
                    "passport": old_result.get("passport") or existing_job.get("out"),
                    "out": existing_job.get("out"),
                }
            return response
        finally:
            if lock is not None:
                dj.release_lock(self.state.runtime, key, lock["owner_token"])
            self.state.job_lock.release()

    def passport_detach_state(self, body: dict) -> dict:
        job_id = str(body.get("job_id") or "").strip()
        key = str(body.get("key") or "").strip()
        if not job_id and key:
            latest = dj.latest_job(self.state.runtime, key)
            if latest is None:
                raise HostError("job_not_found", "没有这个会话的剥离任务。", key)
            job_id = latest["job_id"]
        if not job_id:
            with self.state.lock:
                job_id = self.state.detach_job_id or ""
        if not job_id:
            raise HostError("bad_request", "需要 job_id 或 key。")
        try:
            state = dj.read_state(self.state.runtime, job_id)
        except dj.DetachJobError as exc:
            raise HostError("job_not_found", exc.message, exc.detail) from exc
        events = dj.read_events(self.state.runtime, job_id, limit=50)
        lock = dj.lock_info(self.state.runtime, state.get("key") or "")
        return {"job": state, "events": events, "lock": lock}

    def passport_detach_jobs(self, _body: dict) -> dict:
        jobs = dj.list_jobs(self.state.runtime, limit=50)
        interrupted = [item for item in jobs if item.get("state") == "interrupted"]
        with self.state.lock:
            active = self.state.detach_job_id
        return {
            "jobs": jobs,
            "interrupted": interrupted,
            "active_job_id": active,
            "runtime": str(self.state.runtime),
        }

    def passport_detach_cleanup(self, body: dict) -> dict:
        job_id = str(body.get("job_id") or "").strip()
        if not job_id:
            raise HostError("bad_request", "需要 job_id。")
        remove_temp = body.get("remove_temp", True)
        if not isinstance(remove_temp, bool):
            raise HostError("bad_request", "remove_temp 必须是布尔值。")
        try:
            result = dj.cleanup(self.state.runtime, job_id, remove_temp=remove_temp)
        except dj.DetachJobError as exc:
            raise HostError(exc.code, exc.message, exc.detail) from exc
        return result

    def _mcp_workspace(self, body: dict, action: str) -> Path:
        workspace_value = str(body.get("workspace") or "").strip()
        if workspace_value:
            return self._absolute_path(workspace_value, "工作区")
        attach = self.state.passport_attach or {}
        workspace_value = str(attach.get("workspace") or "").strip()
        if not workspace_value:
            raise HostError("no_workspace", f"没有可{action} MCP 配置的工作区。")
        return Path(workspace_value).resolve()

    def _mcp_target(self, body: dict, workspace: Path) -> str:
        target = str(body.get("target") or "").strip()
        if not target:
            attach = self.state.passport_attach or {}
            target = str(attach.get("target") or "").strip()
        if target in ("trae_workspace", "cursor_workspace", "antigravity_workspace"):
            return target
        if (
            (workspace / ".cursor" / "mcp.json").exists()
            or (workspace / ".cursor" / "agenttransfer-mcp.json").is_file()
        ):
            return "cursor_workspace"
        if (workspace / ".agents" / "agenttransfer-mcp.json").is_file():
            return "antigravity_workspace"
        return "trae_workspace"

    def passport_mcp_remove(self, body: dict) -> dict:
        workspace = self._mcp_workspace(body, "移除")
        target = self._mcp_target(body, workspace)
        try:
            if target == "cursor_workspace":
                return host_integrations.remove_cursor_mcp(workspace)
            if target == "antigravity_workspace":
                return host_integrations.remove_antigravity_workspace_mcp(workspace)
            return host_integrations.remove_trae_mcp(workspace)
        except host_integrations.HostIntegrationError as exc:
            detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
            raise HostError(exc.code, str(exc), detail) from exc

    def passport_mcp_inspect(self, body: dict) -> dict:
        workspace = self._mcp_workspace(body, "检查")
        target = self._mcp_target(body, workspace)
        run_check = body.get("run_check", False)
        if not isinstance(run_check, bool):
            raise HostError("bad_request", "run_check 必须是布尔值。")
        try:
            if target == "cursor_workspace":
                return host_integrations.inspect_cursor_mcp(workspace, run_check=run_check)
            if target == "antigravity_workspace":
                return host_integrations.inspect_antigravity_workspace_mcp(
                    workspace, run_check=run_check
                )
            return host_integrations.inspect_trae_mcp(workspace, run_check=run_check)
        except host_integrations.HostIntegrationError as exc:
            detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
            raise HostError(exc.code, str(exc), detail) from exc

    def passport_mcp_repair(self, body: dict) -> dict:
        workspace = self._mcp_workspace(body, "修复")
        run_check = body.get("run_check", False)
        if not isinstance(run_check, bool):
            raise HostError("bad_request", "run_check 必须是布尔值。")
        passport_value = str(body.get("passport") or "").strip()
        passport = None
        if passport_value:
            passport = self._absolute_path(passport_value, "Agent Passport 路径")
            report = self._inspect_passport(passport)
            pc.record_passport_location(passport, report.get("passport_id"))
        target = self._mcp_target(body, workspace)
        try:
            if target == "cursor_workspace":
                return host_integrations.repair_cursor_mcp(
                    workspace, passport, run_check=run_check
                )
            if target == "antigravity_workspace":
                return host_integrations.repair_antigravity_workspace_mcp(
                    workspace, passport, run_check=run_check
                )
            return host_integrations.repair_trae_mcp(
                workspace, passport, run_check=run_check
            )
        except host_integrations.HostIntegrationError as exc:
            detail = json.dumps(exc.details, ensure_ascii=False) if exc.details else ""
            raise HostError(exc.code, str(exc), detail) from exc

    # ------------------------------------------------------------------
    # one-click demo
    # ------------------------------------------------------------------
    def sources_detect(self, _body: dict) -> dict:
        try:
            self.console._ensure_hooks_current()
        except Exception:  # noqa: BLE001 - hook migration is best effort
            pass
        env = dict(os.environ)
        source_paths = self.state.source_paths or {}
        if str(source_paths.get("antigravity_home") or "").strip():
            env["ANTIGRAVITY_HOME"] = str(source_paths["antigravity_home"])
        if str(source_paths.get("cursor_home") or "").strip():
            env["CURSOR_USER_DIR"] = str(source_paths["cursor_home"])
        if str(source_paths.get("cursor_cli_home") or "").strip():
            env["CURSOR_CLI_HOME"] = str(source_paths["cursor_cli_home"])
        return detect_sources(env=env, include_new=True)

    def _demo_paths(self, passport_sha: str = "") -> dict:
        demo_root = self.state.runtime / "demo"
        # 每个示例 Passport 版本用独立目录：升级后不会撞上旧版本留下的产物。
        name = "demo-passport-" + passport_sha[:12] if passport_sha else "demo-passport"
        return {
            "root": demo_root,
            "repo": demo_root / "repo",
            "passport": demo_root / name,
            "workspace_root": demo_root / ("workspaces-" + passport_sha[:12] if passport_sha else "workspaces"),
        }

    def demo_prepare(self, _body: dict) -> dict:
        source_repo, source_passport = demo_assets()
        if not source_repo.is_dir() or not (source_repo / ".git").exists():
            raise HostError("demo_missing", "示例项目仓库缺失。", str(source_repo))
        if not source_passport.is_dir() or not (source_passport / "manifest.json").is_file():
            raise HostError("demo_missing", "示例 Agent Passport 缺失。", str(source_passport))
        paths = self._demo_paths(sha256_file(source_passport / "manifest.json"))
        repo: Path = paths["repo"]
        passport_dir: Path = paths["passport"]
        created = False
        if not repo.exists():
            paths["root"].mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                source_repo,
                repo,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            created = True
        if not (repo / ".git").exists():
            raise HostError("demo_broken", "示例项目仓库不完整，请删除示例目录后重试。", str(repo))
        if not passport_dir.exists():
            paths["root"].mkdir(parents=True, exist_ok=True)
            shutil.copytree(
                source_passport,
                passport_dir,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
            created = True
        if not (passport_dir / "manifest.json").is_file():
            raise HostError("demo_broken", "示例 Agent Passport 不完整，请删除示例目录后重试。", str(passport_dir))
        opened = self.passport_open({"path": str(passport_dir)})
        return {
            "passport": str(passport_dir.resolve()),
            "repo": str(repo),
            "workspace_root": str(paths["workspace_root"]),
            "inspect": opened.get("inspect") or {},
            "created": created,
        }

    def demo_start(self, _body: dict) -> dict:
        """Self-test/demo: prepare demo project + Passport and export its context materials."""
        prepared = self.demo_prepare({})
        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
        out_dir = self.state.runtime / "demo" / f"context-{stamp}-{uuid.uuid4().hex[:6]}"
        report = self.passport_attach({
            "target": "generic",
            "out": str(out_dir),
            "target_model": "gpt-6.3-astra",
            "target_model_provider": "openai",
        })
        workspace = report.get("output") or report.get("workspace") or str(out_dir)
        return {
            "status": "success",
            "mode": "agent_passport_demo",
            "report_result": "success",
            "prepared": prepared,
            "inspect": prepared.get("inspect") or {},
            "report": report,
            "report_path": report.get("report_path"),
            "workspace": workspace,
            "context_plan": report.get("context_plan"),
        }

    # ------------------------------------------------------------------
    # receive
    # ------------------------------------------------------------------
    def receive_plan(self, body: dict) -> dict:
        bundle = self.state.require_bundle()
        repo_value = (body.get("repo") or "").strip()
        if not repo_value:
            raise HostError("no_repo", "还没有选择 B 的仓库。")
        repo = Path(repo_value)
        if not repo.is_absolute():
            raise HostError("bad_path", "仓库必须使用绝对路径。", repo_value)
        root_value = (body.get("workspace_root") or "").strip()
        workspace_root = Path(root_value).resolve() if root_value else (repo.parent / "agenttransfer-workspaces").resolve()
        if not workspace_root.is_absolute():
            raise HostError("bad_path", "工作区根目录必须使用绝对路径。", root_value)
        if self.state.bundle_path and sha256_file(self.state.bundle_path) != self.state.bundle_sha:
            raise HostError("bundle_changed", "交接包在打开后发生了变化。", "重新选择原包后再预检。")
        with self.state.lock:
            self.state.plan_seq += 1
            seq = self.state.plan_seq
        plan = agenttransfer.build_receive_plan(bundle, repo.resolve(), workspace_root)
        plan_id = uuid.uuid4().hex[:16]
        with self.state.lock:
            if seq != self.state.plan_seq:
                raise HostError("stale_request", "这个预检请求已被更新的选择取代。", str(repo))
            self.state.plan = plan
            self.state.plan_id = plan_id
            if repo.exists():
                self.state.last_dirs["repo"] = str(repo)
            self.state.last_dirs["workspace_root"] = str(workspace_root)
        result = dict(plan)
        result["plan_id"] = plan_id
        return result

    def _validate_plan(self, plan_id: str) -> dict:
        with self.state.lock:
            plan = self.state.plan
            current_id = self.state.plan_id
            bundle_path = self.state.bundle_path
            bundle_sha = self.state.bundle_sha
        if not plan or not plan_id or plan_id != current_id:
            raise HostError("stale_plan", "预检结果已过期或已被替换。", "重新选择仓库并再预检一次。")
        if not bundle_path or not bundle_path.is_file():
            raise HostError("bundle_missing", "交接包已不在原位置。", str(bundle_path))
        if sha256_file(bundle_path) != bundle_sha or plan["bundle"]["sha256"] != bundle_sha:
            raise HostError("bundle_changed", "交接包在预检后发生了变化。", "重新打开原包再预检。")
        return plan

    def receive_apply(self, body: dict) -> dict:
        plan = self._validate_plan((body.get("plan_id") or "").strip())
        if not plan.get("can_apply"):
            raise HostError("not_applicable", "当前预检结论不允许直接恢复。", plan.get("reason", ""))
        self.state.acquire_job()
        try:
            stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
            log_file = self.state.runtime / "logs" / f"apply-{stamp}.log"
            command = [
                sys.executable,
                str(TOOLS / "agenttransfer.py"),
                "apply",
                str(self.state.bundle_path),
                "--repo",
                plan["repo"]["path"],
                "--workspace-root",
                plan["workspace_root"],
            ]
            if body.get("enable_worktree_config") is True:
                command.append("--enable-worktree-config")
            result = run_backend(command, ROOT, timeout=600)
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(
                "command: " + " ".join(command) + "\n\n"
                + (result.get("stdout") or "") + "\n--- stderr ---\n" + (result.get("stderr") or ""),
                encoding="utf-8",
                newline="\n",
            )
            report_path = Path(plan["target"]["report_path"])
            report = None
            if report_path.is_file():
                try:
                    report = read_json(report_path)
                except (OSError, json.JSONDecodeError):
                    report = None
            status = "error"
            if result["exit_code"] == 0:
                status = "success"
            elif result["exit_code"] == 3:
                status = "blocked"
            elif result["exit_code"] == 4:
                status = "partial"
            if report and report.get("result") == "success":
                with self.state.lock:
                    self.state.report = report
                    self.state.report_path = report_path
                    self.state.plan = None
                    self.state.plan_id = ""
            return {
                "status": status,
                "exit_code": result["exit_code"],
                "timeout": result.get("timeout", False),
                "stdout": result.get("stdout", ""),
                "stderr": result.get("stderr", ""),
                "output_tail": tail((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")),
                "report": report,
                "report_path": str(report_path) if report_path.exists() else None,
                "guard": self._guard_summary_safe(report),
                "workspace_preserved": bool(report and (report.get("next") or {}).get("open_directory")),
                "log_path": str(log_file),
                "elapsed_ms": result.get("elapsed_ms"),
            }
        finally:
            self.state.job_lock.release()

    def receive_continue(self, body: dict) -> dict:
        plan = self._validate_plan((body.get("plan_id") or "").strip())
        if plan.get("decision") != "existing_progress" or not plan.get("existing_report"):
            raise HostError("not_continue", "当前预检没有可核实的已有接手进度。", plan.get("reason", ""))
        report = dict(plan["existing_report"])
        if "progress" not in report:
            report["progress"] = plan.get("progress")
        report["repeat"] = True
        with self.state.lock:
            self.state.report = report
            self.state.report_path = Path(plan["existing_report_path"])
            self.state.plan = None
            self.state.plan_id = ""
        return {
            "status": "continued",
            "report": report,
            "report_path": plan["existing_report_path"],
            "workspace": plan["workspace"],
            "progress": plan.get("progress"),
            "guard": self._guard_summary_safe(report),
        }

    def receive_state(self, _body: dict) -> dict:
        report = self.state.require_report()
        return {
            "report": report,
            "report_path": str(self.state.report_path),
            "workspace": (report.get("next") or {}).get("open_directory"),
            "guard": self._guard_summary_safe(report),
        }

    # ------------------------------------------------------------------
    # guard
    # ------------------------------------------------------------------
    def _guard_summary_safe(self, report: dict | None) -> dict | None:
        if not isinstance(report, dict):
            return None
        try:
            return self._guard_summary(report)
        except Exception as exc:  # noqa: BLE001 - summaries must not break receive/*
            block = report.get("guard") if isinstance(report.get("guard"), dict) else {}
            compiled = bool(block.get("compiled"))
            return {
                "compiled": compiled,
                "status": "manual_only" if compiled else "not_compiled",
                "guard_path": str(block.get("guard_path") or ""),
                "rules_path": str(block.get("rules_path") or ""),
                "system_prompt_path": str(block.get("system_prompt_path") or ""),
                "hook": block.get("hook") if isinstance(block.get("hook"), dict) else {"installed": False},
                "initial": block.get("initial") if isinstance(block.get("initial"), dict) else {
                    "result": "not_run",
                    "failed_check_ids": [],
                },
                "command_check_count": 0,
                "commands_to_run": [],
                "rules_auto_loaded": False,
                "error": str(exc),
                "latest": {
                    "source": None,
                    "result": "error" if compiled else "not_run",
                    "mode": "",
                    "commands_run_by": "",
                    "commands_ran": False,
                    "command_checks": 0,
                    "command_checks_skipped": 0,
                    "generated_at": "",
                    "report_path": "",
                    "failed_checks": [],
                    "skipped_checks": [],
                    "blocked_reasons": [],
                    "ignored": [],
                    "error": str(exc),
                },
            }

    def _guard_context(self, report: dict) -> dict:
        guard = report.get("guard") if isinstance(report.get("guard"), dict) else {}
        if not guard.get("compiled"):
            raise HostError(
                "guard_unavailable",
                "当前接收报告没有已编译的守卫。",
                str(guard.get("error") or ""),
            )
        next_info = report.get("next") if isinstance(report.get("next"), dict) else {}
        materials_block = report.get("materials") if isinstance(report.get("materials"), dict) else {}
        workspace_value = str(next_info.get("open_directory") or "").strip()
        materials_value = str(materials_block.get("path") or "").strip()
        guard_value = str(guard.get("guard_path") or "").strip()
        if not workspace_value or not materials_value or not guard_value:
            raise HostError(
                "guard_path_missing",
                "接收报告缺少工作区、材料目录或守卫路径。",
            )
        try:
            workspace = Path(workspace_value).resolve(strict=True)
            materials = Path(materials_value).resolve(strict=True)
            guard_path = Path(guard_value).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HostError("guard_path_missing", "守卫或工作区路径不可用。", str(exc)) from exc
        if not workspace.is_dir():
            raise HostError("missing_workspace", "报告里的工作区不存在。", str(workspace))
        if not materials.is_dir() or materials.name != "materials":
            raise HostError(
                "guard_path_outside_materials",
                "材料目录不是报告记录的材料目录。",
                str(materials),
            )
        worktree_block = report.get("worktree") if isinstance(report.get("worktree"), dict) else {}
        worktree_value = str(worktree_block.get("path") or "").strip()
        if worktree_value:
            try:
                worktree_path = Path(worktree_value).resolve(strict=True)
            except (OSError, RuntimeError, ValueError) as exc:
                raise HostError(
                    "guard_workspace_mismatch",
                    "报告里的隔离工作区不可用。",
                    str(exc),
                ) from exc
            if worktree_path != workspace:
                raise HostError(
                    "guard_workspace_mismatch",
                    "报告里的工作区与隔离工作区不一致。",
                    str(workspace),
                )
        expected_guard = (materials / "guard" / "guard.json").resolve()
        if guard_path != expected_guard:
            raise HostError(
                "guard_path_outside_materials",
                "守卫路径不是报告材料目录下的 guard/guard.json。",
                str(guard_path),
            )
        if not guard_path.is_file():
            raise HostError("missing_guard", "守卫文件不存在。", str(guard_path))
        return {
            "workspace": workspace,
            "materials": materials,
            "guard_path": guard_path,
            "guard": guard,
        }

    @staticmethod
    def _guard_public_check(check: dict) -> dict:
        return {
            "check_id": str(check.get("check_id") or ""),
            "kind": str(check.get("kind") or ""),
            "target": str(check.get("target") or ""),
            "result": str(check.get("result") or ""),
            "detail": str(check.get("detail") or ""),
            "rule_refs": [str(value) for value in (check.get("rule_refs") or [])],
            "evidence_refs": [str(value) for value in (check.get("evidence_refs") or [])],
            "command_skipped": bool(check.get("command_skipped")),
        }

    def _guard_report_doc(
        self,
        path: Path,
        expected: Path,
        report: dict,
        guard_version: str,
    ) -> tuple[dict | None, str]:
        try:
            resolved = path.resolve(strict=True)
            expected_resolved = expected.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            return None, f"路径不可用: {exc}"
        if resolved != expected_resolved:
            return None, "报告路径不在报告材料目录的预期位置"
        if resolved.parent != expected_resolved.parent:
            return None, "报告路径不是 materials/guard 的直接子文件"
        try:
            doc = read_json(resolved)
        except (OSError, ValueError) as exc:
            return None, f"JSON 不可读: {exc}"
        if not isinstance(doc, dict):
            return None, "报告不是 JSON 对象"
        if str(doc.get("handoff_id") or "") != str(report.get("handoff_id") or ""):
            return None, "handoff_id 与接收报告不一致"
        if str(doc.get("guard_version") or "") != guard_version:
            return None, "guard_version 与 guard.json 不一致"
        if not isinstance(doc.get("checks"), list):
            return None, "checks 不是数组"
        if doc.get("result") not in ("pass", "fail"):
            return None, "result 不是 pass/fail"
        return doc, ""

    def _guard_latest(self, report: dict, guard_block: dict) -> dict:
        compiled = bool(guard_block.get("compiled"))
        latest = {
            "source": None,
            "result": "not_run" if not compiled else "error",
            "mode": "",
            "commands_run_by": "",
            "commands_ran": False,
            "command_checks": 0,
            "command_checks_skipped": 0,
            "generated_at": "",
            "report_path": "",
            "failed_checks": [],
            "skipped_checks": [],
            "blocked_reasons": [],
            "ignored": [],
            "error": "守卫未编译" if not compiled else "",
        }
        if not compiled:
            return latest
        try:
            context = self._guard_context(report)
        except Exception as exc:  # noqa: BLE001 - best-effort summary
            latest["error"] = str(exc)
            return latest
        try:
            guard_doc = read_json(context["guard_path"])
        except (OSError, ValueError) as exc:
            latest["error"] = f"guard.json 不可读: {exc}"
            return latest
        if not isinstance(guard_doc, dict):
            latest["error"] = "guard.json 不是 JSON 对象"
            return latest
        guard_version = str(guard_doc.get("guard_version") or "")
        if not guard_version:
            latest["error"] = "guard.json 缺少 guard_version"
            return latest

        guard_dir = context["materials"] / "guard"
        initial = guard_block.get("initial") if isinstance(guard_block.get("initial"), dict) else {}
        initial_value = str(initial.get("report_path") or "").strip()
        candidates: list[tuple[str, Path, Path]] = []
        if initial_value:
            candidates.append(
                ("initial", Path(initial_value), guard_dir / GUARD_INITIAL_REPORT_NAME)
            )
        candidates.append(("host_run", guard_dir / GUARD_REPORT_NAME, guard_dir / GUARD_REPORT_NAME))
        candidates.append(("hook", guard_dir / GUARD_HOOK_REPORT_NAME, guard_dir / GUARD_HOOK_REPORT_NAME))

        valid: list[tuple[str, Path, dict, float]] = []
        for source, path, expected in candidates:
            try:
                if not path.is_file():
                    continue
                mtime = path.stat().st_mtime
            except OSError as exc:
                latest["ignored"].append({"path": str(path), "reason": f"路径不可用: {exc}"})
                continue
            doc, reason = self._guard_report_doc(path, expected, report, guard_version)
            if doc is None:
                latest["ignored"].append({"path": str(path), "reason": reason})
                continue
            valid.append((source, path, doc, mtime))
        if not valid:
            latest["error"] = "没有可读且匹配的守卫报告"
            return latest

        priority = {"initial": 0, "host_run": 1, "hook": 2}
        valid.sort(
            key=lambda item: (
                str(item[2].get("generated_at") or ""),
                item[3],
                priority.get(item[0], 0),
            )
        )
        source, path, doc, _ = valid[-1]
        checks = [item for item in (doc.get("checks") or []) if isinstance(item, dict)]
        command_checks = [item for item in checks if item.get("kind") == "command"]
        failed = [self._guard_public_check(item) for item in checks if item.get("result") == "fail"]
        skipped = [self._guard_public_check(item) for item in checks if item.get("result") == "skipped"]
        commands_ran = any(
            item.get("result") in ("pass", "fail") and not item.get("command_skipped")
            for item in command_checks
        )
        skipped_count = doc.get("command_checks_skipped")
        if not isinstance(skipped_count, int):
            skipped_count = len(
                [item for item in command_checks if item.get("result") == "skipped"]
            )
        latest.update(
            {
                "source": source,
                "result": (
                    "error"
                    if doc.get("error")
                    else (doc.get("result") if doc.get("result") in ("pass", "fail") else "error")
                ),
                "mode": str(doc.get("mode") or ""),
                "commands_run_by": str(doc.get("commands_run_by") or ""),
                "commands_ran": commands_ran,
                "command_checks": len(command_checks),
                "command_checks_skipped": skipped_count,
                "generated_at": str(doc.get("generated_at") or ""),
                "report_path": str(path),
                "failed_checks": failed,
                "skipped_checks": skipped,
                "blocked_reasons": [
                    str(value) for value in (doc.get("blocked_reasons") or [])
                ],
                "error": str(doc.get("error") or ""),
            }
        )
        return latest

    def _guard_summary(self, report: dict) -> dict:
        block = report.get("guard") if isinstance(report.get("guard"), dict) else {}
        compiled = bool(block.get("compiled"))
        hook = block.get("hook") if isinstance(block.get("hook"), dict) else {}
        initial = block.get("initial") if isinstance(block.get("initial"), dict) else {}
        command_check_count = 0
        commands_to_run: list[dict] = []
        summary_error = ""
        if compiled:
            try:
                context = self._guard_context(report)
                guard_doc = read_json(context["guard_path"])
                if isinstance(guard_doc, dict):
                    commands_to_run = guard_commands_to_run(guard_doc)
                    command_check_count = len(commands_to_run)
            except Exception as exc:  # noqa: BLE001 - best-effort summary
                summary_error = str(exc)
        latest = self._guard_latest(report, block)
        status = "not_compiled" if not compiled else (
            "hook_installed" if hook.get("installed") is True else "manual_only"
        )
        return {
            "compiled": compiled,
            "status": status,
            "guard_path": str(block.get("guard_path") or ""),
            "rules_path": str(block.get("rules_path") or ""),
            "system_prompt_path": str(block.get("system_prompt_path") or ""),
            "hook": {
                "installed": hook.get("installed") is True,
                "path": hook.get("path"),
                "reason": str(hook.get("reason") or ""),
                "guard_cmd": str(hook.get("guard_cmd") or ""),
                "blocked_reason": str(hook.get("blocked_reason") or ""),
                "enable_command": str(hook.get("enable_command") or ""),
                "enabled_by_apply": hook.get("enabled_by_apply") is True,
            },
            "initial": {
                "result": str(initial.get("result") or "not_run"),
                "failed_check_ids": [
                    str(value) for value in (initial.get("failed_check_ids") or [])
                ],
                "report_path": str(initial.get("report_path") or ""),
                "mode": str(initial.get("mode") or ""),
                "command_checks_skipped": int(initial.get("command_checks_skipped") or 0),
                "reused": bool(initial.get("reused")),
            },
            "command_check_count": command_check_count,
            "commands_to_run": commands_to_run,
            "rules_auto_loaded": False,
            "error": summary_error or str(block.get("error") or ""),
            "latest": latest,
        }

    def guard_run(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise HostError("bad_request", "guard/run 请求体必须是 JSON 对象。")
        allowed = {"run_commands", "confirm"}
        extra = sorted(set(body) - allowed)
        if extra:
            raise HostError(
                "bad_request",
                "guard/run 只接受 run_commands 和 confirm；不接受路径或其它参数。",
                ", ".join(extra),
            )
        run_commands = body.get("run_commands", False)
        confirm = body.get("confirm", False)
        if not isinstance(run_commands, bool) or not isinstance(confirm, bool):
            raise HostError("bad_request", "run_commands 和 confirm 必须是布尔值。")
        if run_commands and confirm is not True:
            raise HostError(
                "confirm_required",
                "运行验证会执行 handoff 中的命令，需要一次确认。",
                "先确认，再传 run_commands=true 和 confirm=true。",
            )

        report = self.state.require_report()
        context = self._guard_context(report)
        try:
            guard_doc = read_json(context["guard_path"])
        except (OSError, ValueError) as exc:
            raise HostError("guard_invalid", "守卫文件不可读。", str(exc)) from exc
        if not isinstance(guard_doc, dict):
            raise HostError("guard_invalid", "守卫文件不是 JSON 对象。")
        commands_to_run = guard_commands_to_run(guard_doc)
        command_check_count = len(commands_to_run)
        if run_commands and command_check_count == 0:
            raise HostError(
                "no_command_checks",
                "这个 handoff 没有命令检查，不需要运行验证。",
                "直接运行守卫即可。",
            )

        self.state.acquire_job()
        try:
            guard_dir = context["materials"] / "guard"
            host_report = guard_dir / GUARD_REPORT_NAME
            try:
                if host_report.exists():
                    host_report.unlink()
            except OSError as exc:
                raise HostError("guard_report_unwritable", "无法清理旧守卫报告。", str(exc)) from exc

            stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
            log_file = self.state.runtime / "logs" / f"guard-{stamp}.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)

            if getattr(sys, "frozen", False):
                command = [sys.executable, "--guard", "run"]
            else:
                command = [sys.executable, str((TOOLS / "guard.py").resolve()), "run"]
            command += [
                "--repo",
                str(context["workspace"]),
                "--guard",
                str(context["guard_path"]),
                "--report",
                str(host_report),
                "--mode",
                "staged",
            ]
            if not run_commands:
                command.append("--static-only")
            command += ["--timeout", "120"]
            timeout = 180 if not run_commands else min(
                900, max(180, 60 + 120 * command_check_count)
            )

            try:
                log_file.write_text(
                    "command: " + " ".join(command) + "\n\n",
                    encoding="utf-8",
                    newline="\n",
                )
            except OSError as exc:
                raise HostError("guard_log_unwritable", "无法创建守卫运行日志。", str(exc)) from exc

            result = run_backend(command, TOOLS, timeout=timeout)
            try:
                with log_file.open("a", encoding="utf-8", newline="\n") as handle:
                    handle.write(
                        (result.get("stdout") or "")
                        + "\n--- stderr ---\n"
                        + (result.get("stderr") or "")
                    )
            except OSError:
                pass

            guard_report = None
            if host_report.is_file():
                try:
                    guard_report = read_json(host_report)
                except (OSError, ValueError):
                    guard_report = None
            if result.get("timeout"):
                status = "timeout"
            elif not isinstance(guard_report, dict):
                status = "error"
            elif result.get("exit_code") == 2 or guard_report.get("error"):
                status = "error"
            elif guard_report.get("result") in ("pass", "fail"):
                status = guard_report.get("result")
            else:
                status = "error"
            if isinstance(guard_report, dict):
                guard_report.setdefault("commands_to_run", commands_to_run)

            return {
                "status": status,
                "run_commands": run_commands,
                "mode": "staged",
                "exit_code": result.get("exit_code"),
                "timeout": bool(result.get("timeout")),
                "elapsed_ms": result.get("elapsed_ms"),
                "report": guard_report,
                "commands_to_run": commands_to_run,
                "report_path": str(host_report) if host_report.is_file() else None,
                "guard": self._guard_summary_safe(report),
                "output_tail": tail(
                    (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")
                ),
                "log_path": str(log_file),
                "command": command,
            }
        finally:
            self.state.job_lock.release()

    # ------------------------------------------------------------------
    # materials / open
    # ------------------------------------------------------------------
    def materials_read(self, body: dict) -> dict:
        report = self.state.require_report()
        next_info = report.get("next") or {}
        materials = ((report.get("materials") or {}).get("path") or "")
        kinds = {
            "instructions": next_info.get("instruction_file"),
            "handoff": next_info.get("handoff_md"),
            "evidence": next_info.get("evidence_md"),
        }
        kind = (body.get("kind") or "instructions").strip()
        if kind not in kinds:
            raise HostError("bad_kind", "不支持的材料类型。", kind)
        expected = Path(str(kinds[kind] or ""))
        if not expected.is_file():
            raise HostError("missing_material", "报告里的材料文件不存在。", str(expected))
        try:
            if materials and Path(materials).resolve() not in expected.resolve().parents:
                raise HostError("bad_material", "材料文件不在报告记录的材料目录内。", str(expected))
        except OSError:
            pass
        text = expected.read_text(encoding="utf-8", errors="replace")
        if len(text) > TEXT_LIMIT:
            text = text[:TEXT_LIMIT] + "\n…（已截断）"
        return {"kind": kind, "path": str(expected), "text": text, "materials": materials}

    def open_folder(self, body: dict) -> dict:
        target = (body.get("target") or "").strip()
        report = self.state.report
        detach = self.state.detach_last or {}
        detach_result = detach.get("result") or {}
        candidates = {
            "workspace": (report or {}).get("next", {}).get("open_directory"),
            "materials": ((report or {}).get("materials") or {}).get("path"),
            "bundle": str(self.state.bundle_path.parent) if self.state.bundle_path else "",
            "export": str(Path(self.state.last_export["path"]).parent) if self.state.last_export else "",
            "detach": detach_result.get("passport") or detach.get("out"),
        }
        value = candidates.get(target)
        if not value:
            raise HostError("no_folder", "当前状态没有可打开的这个目录。", target)
        path = Path(value)
        if not path.exists() or not path.is_dir():
            raise HostError("missing_folder", "目录不存在。", str(path))
        os.startfile(str(path))  # noqa: S606 - fixed, validated local path
        return {"opened": str(path), "target": target}

    def open_trae(self, _body: dict) -> dict:
        report = self.state.require_report()
        workspace_value = (report.get("next") or {}).get("open_directory") or ""
        workspace = Path(workspace_value)
        if not workspace.is_dir():
            raise HostError("missing_workspace", "报告里的工作区不存在。", workspace_value)
        found = find_trae()
        if not found:
            raise HostError(
                "trae_missing",
                "没有找到 TRAE CN 的可执行文件。",
                "可以先用“打开工作区目录”，再在 TRAE 里手动打开这个目录。",
            )
        exe = found["exe"]
        workspace_key = str(workspace.resolve())
        with self.state.lock:
            last = self.state.last_trae_open
            if last and last.get("workspace") == workspace_key and time.time() - float(last.get("at") or 0) < 600:
                return {
                    "opened": True,
                    "already_open": True,
                    "workspace": workspace_key,
                    "note": "这个工作区刚刚已经用 TRAE 打开过，本次没有重复启动，避免生成重复的 worktree 任务。",
                }
        if found["kind"] == "cli":
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe, "-n", str(workspace)]
        else:
            command = [exe, "-n", str(workspace)]
        try:
            subprocess.Popen(
                command,
                cwd=str(workspace),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError as exc:
            raise HostError("trae_failed", "启动 TRAE 失败。", str(exc)) from exc
        with self.state.lock:
            self.state.last_trae_open = {"workspace": workspace_key, "at": time.time()}
        return {
            "opened": True,
            "already_open": False,
            "workspace": str(workspace),
            "command": " ".join(command),
            "note": "TRAE 会打开一个新窗口；新会话仍需在 TRAE 中新建并粘贴接手指令。重复点击不会再次启动。",
        }

    # ------------------------------------------------------------------
    # acceptance
    # ------------------------------------------------------------------
    def _acceptance(self, body: dict, first_commit: bool) -> dict:
        attach = self.state.passport_attach or {}
        workspace_value = str(attach.get("workspace") or "").strip()
        handoff_key = str(attach.get("passport_id") or "attach")
        if not workspace_value:
            report = self.state.require_report()
            workspace_value = str((report.get("next") or {}).get("open_directory") or "")
            handoff_key = str(report.get("handoff_id") or "handoff")
        workspace = Path(workspace_value)
        if not workspace.is_dir():
            raise HostError("missing_workspace", "报告里的工作区不存在。", str(workspace))
        baseline = baseline_path()
        if not baseline.is_file():
            raise HostError("missing_baseline", "找不到冻结基线 source-baseline.json。", str(baseline))
        self.state.acquire_job()
        try:
            out_dir = self.state.runtime / "accept" / agenttransfer.safe_handoff_dir(handoff_key)
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
            name = "first-commit" if first_commit else "workspace-check"
            out = out_dir / f"{name}-{stamp}.json"
            command = [
                sys.executable,
                str(TOOLS / "review_gate.py"),
                "--check",
                "first-commit" if first_commit else "workspace",
                "--repo",
                str(workspace),
                "--baseline",
                str(baseline),
                "--out",
                str(out),
            ]
            if first_commit:
                commit = (body.get("commit") or "").strip()
                if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
                    raise HostError("bad_commit", "首次提交必须是 40 位十六进制 SHA。", commit)
                command += ["--commit", commit]
            result = run_backend(command, TOOLS, timeout=600)
            record = None
            if out.is_file():
                try:
                    record = read_json(out)
                except (OSError, json.JSONDecodeError):
                    record = None
            return {
                "mode": name,
                "exit_code": result["exit_code"],
                "timeout": result.get("timeout", False),
                "passed": bool(result["exit_code"] == 0 and record and record.get("result") == "pass"),
                "record": record,
                "record_path": str(out) if out.exists() else None,
                "output_tail": tail((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")),
                "command": " ".join(command),
                "elapsed_ms": result.get("elapsed_ms"),
            }
        finally:
            self.state.job_lock.release()

    def accept_workspace(self, body: dict) -> dict:
        return self._acceptance(body, first_commit=False)

    def accept_first_commit(self, body: dict) -> dict:
        return self._acceptance(body, first_commit=True)

    # ------------------------------------------------------------------
    # send (A)
    # ------------------------------------------------------------------
    def send_preview(self, body: dict) -> dict:
        repo_value = (body.get("repo") or "").strip()
        handoff_value = (body.get("handoff") or "").strip()
        if not repo_value or not handoff_value:
            raise HostError("missing_input", "需要 A 的仓库目录和 handoff.json。")
        repo = Path(repo_value)
        handoff = Path(handoff_value)
        if not repo.is_absolute() or not handoff.is_absolute():
            raise HostError("bad_path", "A 的仓库和 handoff.json 都必须使用绝对路径。")
        if not repo.is_dir() or not (repo / ".git").exists():
            raise HostError("not_git_repo", "A 的目录不是 Git 工作区。", str(repo))
        if not handoff.is_file() or handoff.suffix.lower() != ".json":
            raise HostError("bad_handoff", "handoff 必须是已有的 .json 文件。", str(handoff))
        out_dir = self.state.runtime / "preview"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
        out = out_dir / f"preview-{stamp}.json"
        command = [
            sys.executable,
            str(TOOLS / "agenttransfer.py"),
            "preview",
            "--repo",
            str(repo),
            "--handoff",
            str(handoff),
            "--out",
            str(out),
        ]
        self.state.acquire_job()
        try:
            result = run_backend(command, ROOT, timeout=600)
            preview = None
            if out.is_file():
                try:
                    preview = read_json(out)
                except (OSError, json.JSONDecodeError):
                    preview = None
            if result["exit_code"] != 0 or not preview:
                return {
                    "status": "error",
                    "exit_code": result["exit_code"],
                    "stdout": result.get("stdout", ""),
                    "stderr": result.get("stderr", ""),
                    "output_tail": tail((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")),
                    "preview_path": str(out) if out.exists() else None,
                }
            preview_id = uuid.uuid4().hex[:16]
            with self.state.lock:
                self.state.preview = {
                    "path": str(out),
                    "data": preview,
                    "repo": str(repo),
                    "handoff": str(handoff),
                    "fingerprint": preview["snapshot"]["fingerprint"],
                }
                self.state.preview_id = preview_id
                self.state.last_dirs["a_repo"] = str(repo)
                self.state.last_dirs["handoff"] = str(handoff.parent)
            return {
                "status": "preview",
                "preview_id": preview_id,
                "preview": preview,
                "preview_path": str(out),
                "stdout": result.get("stdout", ""),
                "exit_code": result["exit_code"],
                "elapsed_ms": result.get("elapsed_ms"),
                "suggested_name": safe_name(preview["project"]["display_name"]) + ".agenttransfer",
            }
        finally:
            self.state.job_lock.release()

    def send_export(self, body: dict) -> dict:
        with self.state.lock:
            preview_state = self.state.preview
            preview_id = self.state.preview_id
        if not preview_state:
            raise HostError("no_preview", "还没有生成预览。", "先生成预览并核对材料。")
        if (body.get("preview_id") or "").strip() != preview_id:
            raise HostError("stale_preview", "预览已被替换或过期。", "重新生成预览。")
        target_value = (body.get("target") or "").strip()
        if not target_value:
            chosen = self.state.dialogs.call(
                "save",
                title="导出 .agenttransfer",
                initialdir=self.state.last_dirs.get("export") or str(Path.home()),
                initialfile=safe_name(preview_state["data"]["project"]["display_name"]) + ".agenttransfer",
                defaultextension=".agenttransfer",
                filetypes=[("AgentTransfer 交接包", "*.agenttransfer")],
            )
            if not chosen:
                raise HostError("cancelled", "已取消导出。")
            target_value = chosen
        target = Path(target_value)
        if not target.is_absolute():
            raise HostError("bad_path", "导出位置必须使用绝对路径。")
        if target.suffix.lower() != ".agenttransfer":
            raise HostError("bad_type", "导出文件必须以 .agenttransfer 结尾。", str(target))
        if target.exists():
            overwrite = self.state.dialogs.call(
                "confirm",
                title="覆盖已有文件？",
                message=f"目标文件已存在：\n{target}\n\n导出会先写临时文件，校验通过后才替换它。继续吗？",
            )
            if not overwrite:
                raise HostError("cancelled", "已取消覆盖。", "换一个文件名或选择新的目录。")
        self.state.acquire_job()
        try:
            stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
            info_path = self.state.runtime / "export" / f"bundle-info-{stamp}.json"
            info_path.parent.mkdir(parents=True, exist_ok=True)
            command = [
                sys.executable,
                str(TOOLS / "agenttransfer.py"),
                "export",
                "--repo",
                preview_state["repo"],
                "--handoff",
                preview_state["handoff"],
                "--preview",
                preview_state["path"],
                "--confirm",
                preview_state["fingerprint"],
                "--target",
                str(target),
                "--info",
                str(info_path),
            ]
            result = run_backend(command, ROOT, timeout=600)
            info = None
            if info_path.is_file():
                try:
                    info = read_json(info_path)
                except (OSError, json.JSONDecodeError):
                    info = None
            if result["exit_code"] != 0 or not info:
                return {
                    "status": "refused",
                    "exit_code": result["exit_code"],
                    "stdout": result.get("stdout", ""),
                    "stderr": result.get("stderr", ""),
                    "output_tail": tail((result.get("stdout") or "") + "\n" + (result.get("stderr") or "")),
                    "target": str(target),
                }
            with self.state.lock:
                self.state.last_export = info
                self.state.last_dirs["export"] = str(target.parent)
            return {
                "status": "exported",
                "info": info,
                "path": str(target),
                "stdout": result.get("stdout", ""),
                "exit_code": result["exit_code"],
                "elapsed_ms": result.get("elapsed_ms"),
            }
        finally:
            self.state.job_lock.release()

    # ------------------------------------------------------------------
    # unified console (phase 22)
    # ------------------------------------------------------------------
    def unified_overview(self, _body: dict) -> dict:
        return self.console.overview()

    def unified_projects(self, body: dict) -> dict:
        return self.console.projects(body)

    def unified_project(self, body: dict) -> dict:
        return self.console.project_detail(body)

    def unified_sessions(self, body: dict) -> dict:
        return self.console.sessions(body)

    def unified_messages(self, body: dict) -> dict:
        return self.console.messages(body)

    def unified_search(self, body: dict) -> dict:
        return self.console.search(body)

    def unified_session_link_project(self, body: dict) -> dict:
        return self.console.link_session_project(body)

    def unified_sources(self, _body: dict) -> dict:
        return self.console.sources()

    def unified_source_test(self, body: dict) -> dict:
        return self.console.test_source(body)

    def unified_source_action(self, body: dict) -> dict:
        return self.console.source_action(body)

    def unified_settings_update(self, body: dict) -> dict:
        return self.console.update_settings(body)

    def unified_scan(self, body: dict) -> dict:
        return self.console.start_scan(body)

    def unified_export_sessions(self, body: dict) -> dict:
        return self.console.start_export(body)

    def unified_import_sessions(self, body: dict) -> dict:
        return self.console.start_import(body)

    def unified_jobs(self, body: dict) -> dict:
        return self.console.list_jobs(body)

    def unified_job(self, body: dict) -> dict:
        return self.console.get_job(body)

    def unified_job_cancel(self, body: dict) -> dict:
        return self.console.cancel_job(body)

    def unified_job_retry(self, body: dict) -> dict:
        return self.console.retry_job(body)

    def unified_transfers(self, body: dict) -> dict:
        return self.console.transfers(body)

    def unified_activity(self, body: dict) -> dict:
        return self.console.activity(body)

    def unified_memory(self, body: dict) -> dict:
        return self.console.memory(body)

    def unified_memory_extract(self, body: dict) -> dict:
        return self.console.extract_memory(body)

    def unified_memory_update(self, body: dict) -> dict:
        return self.console.update_memory(body)

    def unified_memory_resolve_conflict(self, body: dict) -> dict:
        return self.console.resolve_memory_conflict(body)

    def unified_memory_context(self, body: dict) -> dict:
        return self.console.memory_context(body)

    def unified_switch_options(self, body: dict) -> dict:
        return self.console.switch_options(body)

    def unified_switch_preview(self, body: dict) -> dict:
        return self.console.switch_preview(body)

    def unified_switch_run(self, body: dict) -> dict:
        return self.console.switch_run(body)

    # ------------------------------------------------------------------
    # portable handoff packages + cross-device restore (phase 25)
    # ------------------------------------------------------------------
    def unified_portable_options(self, body: dict) -> dict:
        return self.console.portable_options(body)

    def unified_portable_preview(self, body: dict) -> dict:
        return self.console.portable_preview(body)

    def unified_portable_create(self, body: dict) -> dict:
        return self.console.portable_create(body)

    def unified_portable_inspect(self, body: dict) -> dict:
        return self.console.portable_inspect(body)

    def unified_portable_restore(self, body: dict) -> dict:
        return self.console.portable_restore(body)

    def unified_portable_file_association(self, body: dict) -> dict:
        return self.console.portable_file_association(body)

    # ------------------------------------------------------------------
    # reliability / security hardening (phase 26)
    # ------------------------------------------------------------------
    def unified_reliability_status(self, body: dict) -> dict:
        return self.console.reliability_status(body)

    def unified_db_integrity(self, body: dict) -> dict:
        return self.console.db_integrity(body)

    def unified_db_backup(self, body: dict) -> dict:
        return self.console.db_backup(body)

    def unified_db_restore(self, body: dict) -> dict:
        return self.console.db_restore(body)

    def unified_config_backups(self, body: dict) -> dict:
        return self.console.config_backups(body)

    def unified_config_backup(self, body: dict) -> dict:
        return self.console.config_backup(body)

    def unified_config_rollback(self, body: dict) -> dict:
        return self.console.config_rollback(body)

    def unified_reliability_recover(self, body: dict) -> dict:
        return self.console.reliability_recover(body)

    def unified_redaction_preview(self, body: dict) -> dict:
        return self.console.redaction_preview(body)

    # ------------------------------------------------------------------
    # first-connection guide (phase 28)
    # ------------------------------------------------------------------
    def unified_trae_connect_guide(self, body: dict) -> dict:
        return self.console.trae_connect_guide(body)

    def unified_trae_connect_preview(self, body: dict) -> dict:
        return self.console.trae_connect_preview(body)

    def unified_trae_connect(self, body: dict) -> dict:
        return self.console.trae_connect_apply(body)

    def unified_trae_disconnect(self, body: dict) -> dict:
        return self.console.trae_disconnect(body)

    def portable_upload(self, body: dict) -> dict:
        raw = body.get("__raw_bytes__")
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise HostError("empty_upload", "上传的交接包内容为空。")
        filename = body.get("filename")
        try:
            return portable.save_uploaded_package(
                bytes(raw),
                filename if isinstance(filename, str) else None,
                runtime=self.state.runtime,
            )
        except portable.PortableError as exc:
            raise HostError(
                exc.code,
                exc.message,
                json.dumps(exc.detail, ensure_ascii=False) if exc.detail else "",
            ) from exc

    def unified_portable_initial_open(self, _body: dict) -> dict:
        path = self.state.initial_open
        if not path:
            return {"path": None, "inspect": None, "error": None, "already_delivered": False}
        if self.state.initial_open_delivered:
            return {"path": path, "inspect": None, "error": None, "already_delivered": True}
        self.state.initial_open_delivered = True
        try:
            inspect = portable.inspect_portable_package(path)
            return {"path": path, "inspect": inspect, "error": None, "already_delivered": False}
        except portable.PortableError as exc:
            return {
                "path": path,
                "inspect": None,
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "detail": exc.detail,
                },
                "already_delivered": False,
            }

    def unified_open_folder(self, body: dict) -> dict:
        raw = str((body or {}).get("path") or "").strip()
        if not raw:
            raise HostError("bad_request", "缺少要打开的路径。")
        path = Path(raw).expanduser()
        if not path.is_absolute():
            raise HostError("bad_request", "只允许打开绝对路径。", raw)
        if path.is_file():
            path = path.parent
        if not path.is_dir():
            raise HostError("missing_folder", "原位置已找不到该文件夹", str(path))
        os.startfile(str(path))  # noqa: S606 - local path explicitly chosen by user
        return {"opened": str(path)}

    def unified_open_codex_thread(self, body: dict) -> dict:
        thread_id = str((body or {}).get("thread_id") or "").strip()
        if not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            thread_id,
        ):
            raise HostError("bad_request", "thread_id 格式无效。", thread_id)
        if os.name != "nt":
            raise HostError("unsupported", "仅支持 Windows Codex 桌面端。")
        url = f"codex://threads/{thread_id}"
        try:
            os.startfile(url)  # noqa: S606 - fixed codex:// scheme with validated UUID
        except OSError as exc:
            raise HostError(
                "open_failed",
                "无法唤起 Codex 桌面端；请确认已安装并登录 Codex 桌面端。",
                str(exc),
            ) from exc
        return {"opened": url, "thread_id": thread_id}

    # ------------------------------------------------------------------
    # status
    # ------------------------------------------------------------------
    def health(self, _body: dict) -> dict:
        trae = find_trae()
        baseline = baseline_path()
        with self.state.lock:
            bundle = {
                "path": str(self.state.bundle_path) if self.state.bundle_path else None,
                "sha256": self.state.bundle_sha or None,
                "handoff_id": (self.state.bundle or {}).get("handoff", {}).get("handoff_id") if self.state.bundle else None,
            }
            report = self.state.report
            report_info = {
                "path": str(self.state.report_path) if self.state.report_path else None,
                "handoff_id": (report or {}).get("handoff_id"),
                "result": (report or {}).get("result"),
                "repeat": bool((report or {}).get("repeat")),
                "workspace": ((report or {}).get("next") or {}).get("open_directory") if report else None,
            }
            preview = {
                "id": self.state.preview_id or None,
                "fingerprint": (self.state.preview or {}).get("fingerprint") if self.state.preview else None,
            }
            passport_attach = self.state.passport_attach
            passport_info = {
                "path": str(self.state.passport_path) if self.state.passport_path else None,
                "agent_id": (self.state.passport_inspect or {}).get("agent_id"),
                "display_name": (self.state.passport_inspect or {}).get("display_name"),
                "source_kind": (self.state.passport_inspect or {}).get("source_kind"),
                "attached": bool(passport_attach),
                "target": (passport_attach or {}).get("target"),
                "workspace_only": (passport_attach or {}).get("workspace_only"),
                "native_session": (passport_attach or {}).get("native_session"),
            }
            last_export = self.state.last_export
            busy = self.state.job_lock.locked()
            detach_job_id = self.state.detach_job_id
            detach_last = self.state.detach_last
        demo_repo, demo_passport = demo_assets()
        demo_available = (
            demo_repo.is_dir()
            and (demo_repo / ".git").exists()
            and demo_passport.is_dir()
            and (demo_passport / "manifest.json").is_file()
        )
        return {
            "host_version": HOST_VERSION,
            "app_version": package_version(),
            "product_version": APP_VERSION,
            "started_at": self.started,
            "url": f"http://127.0.0.1:{self.port}/",
            "python": sys.version.split()[0],
            "executable": sys.executable,
            "root": str(ROOT),
            "tools": str(TOOLS),
            "runtime": str(self.state.runtime),
            "trae": trae or None,
            "baseline": str(baseline) if baseline.is_file() else None,
            "browser": find_browser() or None,
            "ui": str(ui_dir()),
            "busy": busy,
            "frozen": bool(getattr(sys, "frozen", False)),
            "demo_available": demo_available,
            "demo": {
                "repo": str(demo_repo) if demo_available else None,
                "passport": str(demo_passport) if demo_available else None,
                "root": str(self._demo_paths()["root"]),
            },
            "bundle": bundle,
            "passport": passport_info,
            "report": report_info,
            "preview": preview,
            "last_export": last_export,
            "detach": {
                "job_id": detach_job_id,
                "state": (detach_last or {}).get("state"),
                "out": (detach_last or {}).get("out"),
            },
        }

    def exit_app(self, _body: dict) -> dict:
        hook = self.state.exit_hook
        if hook:
            try:
                hook()
            except Exception:
                pass
        threading.Thread(target=self.state.dialogs.stop, daemon=True).start()
        return {"closing": True}


HISTORY_TOOL_LABELS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "claude_code": "Claude Code",
    "trae": "TRAE",
    "legacy": "旧格式交接包",
    "paste": "粘贴文本",
    "manual": "粘贴文本",
    "trae_workspace": "TRAE",
    "claude_workspace": "Claude Code",
    "codex_thread": "Codex",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "detach_antigravity": "Antigravity",
    "detach_cursor": "Cursor",
    "antigravity_workspace": "Antigravity",
    "cursor_workspace": "Cursor",
    "generic": "通用材料",
}


def _history_path_name(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return Path(raw).name or raw
    except (OSError, ValueError):
        return raw


def _history_counts(data: dict) -> dict:
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    plan_counts = (((data.get("context_plan") or {}).get("counts")) or {}) if isinstance(data.get("context_plan"), dict) else {}
    sessions = counts.get("sessions")
    if sessions is None:
        sessions = data.get("sessions_included")
    if sessions is None and isinstance(data.get("session_ids"), list):
        sessions = len(data["session_ids"])
    messages = counts.get("messages")
    if messages is None:
        messages = data.get("message_count")
    if messages is None:
        messages = plan_counts.get("selected_messages")
    tools = counts.get("tool_records")
    if tools is None:
        tools = data.get("tool_record_count")
    if tools is None:
        tools = data.get("tool_call_count")
    out = {}
    for key, value in (("sessions", sessions), ("messages", messages), ("tool_records", tools)):
        if value is not None:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                pass
    return out


def build_history_log_payload(action: str, body: dict, state, outcome: str, data: dict | None = None, error: Exception | None = None) -> dict | None:
    """Build structured metadata for handoff history (kept inside host log payload)."""
    if action not in ("passport/detach-start", "passport/attach"):
        return None
    body = body if isinstance(body, dict) else {}
    data = data if isinstance(data, dict) else {}
    if action == "passport/detach-start":
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        detach = data.get("detach") if isinstance(data.get("detach"), dict) else {}
        out = str(result.get("passport") or detach.get("passport") or body.get("out") or "").strip()
        repo = str(body.get("repo") or "").strip()
        source = str(body.get("source") or detach.get("source") or result.get("source_kind") or "").strip()
        session_title = ""
        project_name = ""
        agent_json = ""
        if out:
            try:
                agent = json.loads((Path(out) / "agent.json").read_text(encoding="utf-8"))
                if isinstance(agent, dict):
                    session_title = str(agent.get("display_name") or "").strip()
                    source = source or str(agent.get("source_host", {}).get("tool") or "").strip().lower()
            except (OSError, ValueError):
                pass
        project_name = str(detach.get("project_name") or "").strip() or _history_path_name(repo)
        target = str(body.get("target") or "").strip()
        counts = _history_counts(result)
        capture_git = bool(body.get("capture_git"))
        summary_parts = []
        if outcome == "ok":
            summary_parts.append("已生成交接包")
            detail_bits = []
            if counts.get("messages"):
                detail_bits.append(f"{counts['messages']} 条对话消息")
            if counts.get("tool_records"):
                detail_bits.append(f"{counts['tool_records']} 条工具记录")
            if detail_bits:
                summary_parts.append("已保存 " + "、".join(detail_bits))
            if capture_git:
                summary_parts.append("当前代码修改")
        else:
            summary_parts.append("交接包生成失败")
        error_code = ""
        status = "completed"
        if outcome != "ok":
            error_code = getattr(error, "code", "") or type(error).__name__
            status = "cancelled" if str(error_code).lower() in ("cancelled", "canceled", "user_cancelled") else "failed"
            summary_parts = ["已取消交接包生成" if status == "cancelled" else "交接包生成失败"]
        return {
            "direction": "out",
            "project_name": project_name,
            "project_note": "" if project_name else "项目名称未记录",
            "session_title": session_title,
            "source_tool": source,
            "target_tool": target,
            "status": status,
            "error_code": error_code,
            "summary": "，".join(summary_parts).replace("，已保存", "；已保存") if summary_parts else "",
            "paths": {
                "source_project": repo,
                "target_project": "",
                "passport": out if outcome == "ok" or out else "",
                "workspace": "",
                "materials": "",
                "report": str(result.get("report_path") or "").strip(),
                "input": repo,
                "output": out if outcome == "ok" else "",
            },
            "counts": counts,
            "operation_key": "|".join(["detach", source, repo, out, str(body.get("target") or "")]),
        }
    # passport/attach
    inspect = getattr(state, "passport_inspect", None) or {}
    attach = data if outcome == "ok" else {}
    repo = str(body.get("repo") or "").strip()
    target = str(body.get("target") or "").strip()
    source = str(attach.get("source_kind") or inspect.get("source_kind") or "").strip()
    session_title = str(inspect.get("display_name") or "").strip()
    project_name = _history_path_name(repo)
    workspace = str(attach.get("workspace") or "").strip()
    materials_dir = str(attach.get("materials_dir") or attach.get("materials") or attach.get("output") or attach.get("out") or "").strip()
    if target == "generic":
        workspace = ""
    report_path = str(attach.get("report_path") or "").strip()
    passport = str(body.get("passport") or getattr(state, "passport_path", "") or attach.get("passport") or "").strip()
    if outcome == "ok":
        if target in ("trae_workspace", "claude_workspace"):
            label = "TRAE" if target == "trae_workspace" else "Claude Code"
            mode = str(attach.get("workspace_mode") or "")
            summary = "已复制完整项目快照" if mode == "file_snapshot" else ("旧版普通工作区（仅交接材料）" if mode == "plain" else "已恢复独立工作区")
        elif target == "codex_thread":
            summary = "已新建 Codex 线程" if (attach.get("native_session_created") or (attach.get("native_thread") or {}).get("created")) else "Codex 新线程未完成"
        else:
            summary = "已生成交接材料"
        status = "completed"
        error_code = ""
    else:
        error_code = getattr(error, "code", "") or type(error).__name__
        if str(error_code) == "git_snapshot_requires_accept":
            status = "pending_confirmation"
            summary = "等待确认按快照恢复"
        elif str(error_code).lower() in ("cancelled", "canceled", "user_cancelled"):
            status = "cancelled"
            summary = "已取消接手"
        else:
            status = "failed"
            summary = "接手失败"
    counts = _history_counts(attach)
    if not counts:
        counts = _history_counts(inspect)
    return {
        "direction": "in",
        "project_name": project_name,
        "project_note": "" if project_name else "项目名称未记录",
        "session_title": session_title,
        "source_tool": source,
        "target_tool": target,
        "status": status,
        "error_code": error_code,
        "summary": summary,
        "paths": {
            "source_project": str(inspect.get("repo_path") or inspect.get("project_path") or "").strip(),
            "target_project": repo,
            "passport": passport,
            "workspace": workspace,
            "materials": materials_dir,
            "report": report_path,
            "input": repo,
            "output": workspace or materials_dir,
        },
        "counts": counts,
        "workspace_mode": str(attach.get("workspace_mode") or ""),
        "operation_key": "|".join(["attach", source, repo, target, passport]),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentTransferHost/1"
    api: Api

    def log_message(self, fmt: str, *args) -> None:
        # Quiet the default HTTP noise; API calls are logged to host.jsonl.
        return

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin", "")
        if not origin or origin == "null":
            return True
        expected = f"http://127.0.0.1:{self.api.port}"
        return origin == expected

    def _token_ok(self) -> bool:
        supplied = self.headers.get("X-AT-Token", "")
        return bool(supplied) and secrets.compare_digest(supplied, self.api.token)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Same-origin framing is required by the console's embedded legacy
        # handoff workbench; external origins remain blocked.
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, rid: str, exc: Exception, elapsed: int) -> None:
        if isinstance(exc, unified_console.ConsoleError):
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "detail": exc.detail,
                    },
                },
            )
            return
        if isinstance(exc, HostError):
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {"code": exc.code, "message": exc.message, "detail": exc.detail},
                },
            )
            return
        if isinstance(exc, dj.DetachJobError):
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "detail": exc.detail,
                    },
                },
            )
            return
        if isinstance(exc, (passport_cli.AttachError, passport_cli.SourceError)):
            details = getattr(exc, "details", {}) or {}
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {
                        "code": exc.code,
                        "message": str(exc),
                        "detail": json.dumps(details, ensure_ascii=False) if details else "",
                    },
                },
            )
            return
        if isinstance(exc, pc.PassportError):
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {
                        "code": "passport_invalid",
                        "message": "Agent Passport 校验失败。",
                        "detail": str(exc),
                    },
                },
            )
            return
        if isinstance(exc, (agenttransfer.BundleError, agenttransfer.GitError)):
            self._json(
                200,
                {
                    "ok": False,
                    "request_id": rid,
                    "elapsed_ms": elapsed,
                    "error": {
                        "code": "backend_rejected",
                        "message": "后端拒绝了这个文件或仓库。",
                        "detail": str(exc),
                    },
                },
            )
            return
        self._json(
            200,
            {
                "ok": False,
                "request_id": rid,
                "elapsed_ms": elapsed,
                "error": {
                    "code": "internal",
                    "message": "本地宿主处理失败。",
                    "detail": "".join(traceback.format_exception_only(type(exc), exc)).strip(),
                },
            },
        )

    def _static(self, raw_path: str) -> None:
        path = urlparse(raw_path).path
        console = ui_dir() / "console.html"
        legacy = ui_dir() / "index.html"
        if path in ("/", "/console.html") and console.is_file():
            text = console.read_text(encoding="utf-8").replace("__AT_TOKEN__", self.api.token)
            body = text.encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path in ("/", "/index.html") or path in ("/legacy", "/legacy/", "/legacy.html"):
            text = legacy.read_text(encoding="utf-8").replace("__AT_TOKEN__", self.api.token)
            body = text.encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
            return
        mapping = {
            "/console.css": (ui_dir() / "console.css", "text/css; charset=utf-8"),
            "/console.js": (ui_dir() / "console.js", "application/javascript; charset=utf-8"),
            "/history-view.js": (ui_dir() / "history-view.js", "application/javascript; charset=utf-8"),
            "/host.css": (ui_dir() / "host.css", "text/css; charset=utf-8"),
            "/host.js": (ui_dir() / "host.js", "application/javascript; charset=utf-8"),
            "/base.css": (base_css_path(), "text/css; charset=utf-8"),
            "/assets/give.png": (ui_dir() / "assets" / "give.png", "image/png"),
            "/assets/receive.png": (ui_dir() / "assets" / "receive.png", "image/png"),
            "/assets/mark.png": (ui_dir() / "assets" / "mark.png", "image/png"),
        }
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        item = mapping.get(path)
        if not item or not item[0].is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        body = item[0].read_bytes()
        self._send(200, body, item[1])

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            if not self._origin_ok():
                self._json(403, {"ok": False, "error": {"code": "origin", "message": "来源不被允许。"}})
                return
            if not self._token_ok():
                self._json(403, {"ok": False, "error": {"code": "token", "message": "缺少本地会话令牌。"}})
                return
            if path == "/api/health":
                self._handle_api("health", {})
                return
            self._json(404, {"ok": False, "error": {"code": "not_found", "message": "未知接口。"}})
            return
        self._static(self.path)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not path.startswith("/api/"):
            self._json(404, {"ok": False, "error": {"code": "not_found", "message": "未知接口。"}})
            return
        if not self._origin_ok() or not self._token_ok():
            self._json(403, {"ok": False, "error": {"code": "token", "message": "本地请求校验失败。"}})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if path == "/api/portable/upload":
            if length <= 0:
                self._json(400, {"ok": False, "error": {"code": "empty_upload", "message": "上传内容为空。"}})
                return
            if length > portable.MAX_UPLOAD_BYTES:
                self._json(413, {"ok": False, "error": {"code": "package_too_large", "message": "交接包超过上传大小限制。"}})
                return
            raw = self.rfile.read(length)
            query = parse_qs(urlparse(self.path).query)
            filename = (query.get("filename") or [""])[0]
            self._handle_api("portable/upload", {"__raw_bytes__": raw, "filename": filename})
            return
        if length > MAX_BODY:
            self._json(413, {"ok": False, "error": {"code": "too_large", "message": "请求体过大。"}})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(400, {"ok": False, "error": {"code": "bad_json", "message": "请求体不是 JSON。"}})
            return
        self._handle_api(path[len("/api/"):], body)

    def _handle_api(self, action: str, body: dict) -> None:
        rid = request_id()
        started = time.time()
        routes = {
            "health": self.api.health,
            "sources/detect": self.api.sources_detect,
            "dialog/file": self.api.dialog_file,
            "dialog/directory": self.api.dialog_directory,
            "dialog/save": self.api.dialog_save,
            "dialog/confirm": self.api.dialog_confirm,
            "bundle/open": self.api.legacy_removed,
            "bundle/close": self.api.legacy_removed,
            "passport/open": self.api.passport_open,
            "passport/inspect": self.api.passport_inspect,
            "passport/attach": self.api.passport_attach,
            "passport/state": self.api.passport_state,
            "passport/context-analyze": self.api.passport_context_analyze,
            "passport/context-preview": self.api.passport_context_preview,
            "passport/context-history": self.api.passport_context_history,
            "passport/context-reconnect": self.api.passport_context_reconnect,
            "passport/open-trae": self.api.passport_open_trae,
            "passport/open-cursor": self.api.passport_open_cursor,
            "passport/open-antigravity": self.api.passport_open_antigravity,
            "passport/mcp-remove": self.api.passport_mcp_remove,
            "passport/mcp-inspect": self.api.passport_mcp_inspect,
            "passport/mcp-repair": self.api.passport_mcp_repair,
            "passport/state": self.api.passport_state,
            "passport/clipboard-read": self.api.passport_clipboard_read,
            "passport/detach-env": self.api.passport_detach_env,
            "passport/detach-start": self.api.passport_detach_start,
            "passport/detach-state": self.api.passport_detach_state,
            "passport/detach-jobs": self.api.passport_detach_jobs,
            "passport/detach-cleanup": self.api.passport_detach_cleanup,
            "demo/prepare": self.api.demo_prepare,
            "demo/start": self.api.demo_start,
            "receive/plan": self.api.legacy_removed,
            "receive/apply": self.api.legacy_removed,
            "receive/continue": self.api.legacy_removed,
            "receive/state": self.api.legacy_removed,
            "guard/run": self.api.legacy_removed,
            "materials/read": self.api.legacy_removed,
            "open/folder": self.api.open_folder,
            "open/trae": self.api.open_trae,
            "accept/workspace": self.api.legacy_removed,
            "accept/first-commit": self.api.legacy_removed,
            "send/preview": self.api.legacy_removed,
            "send/export": self.api.legacy_removed,
            "unified/overview": self.api.unified_overview,
            "unified/projects": self.api.unified_projects,
            "unified/project": self.api.unified_project,
            "unified/sessions": self.api.unified_sessions,
            "unified/messages": self.api.unified_messages,
            "unified/search": self.api.unified_search,
            "unified/session-link-project": self.api.unified_session_link_project,
            "unified/sources": self.api.unified_sources,
            "unified/source-test": self.api.unified_source_test,
            "unified/source-action": self.api.unified_source_action,
            "unified/settings-update": self.api.unified_settings_update,
            "unified/scan": self.api.unified_scan,
            "unified/export-sessions": self.api.unified_export_sessions,
            "unified/import-sessions": self.api.unified_import_sessions,
            "unified/jobs": self.api.unified_jobs,
            "unified/job": self.api.unified_job,
            "unified/job-cancel": self.api.unified_job_cancel,
            "unified/job-retry": self.api.unified_job_retry,
            "unified/transfers": self.api.unified_transfers,
            "unified/activity": self.api.unified_activity,
            "unified/memory": self.api.unified_memory,
            "unified/memory-extract": self.api.unified_memory_extract,
            "unified/memory-update": self.api.unified_memory_update,
            "unified/memory-resolve-conflict": self.api.unified_memory_resolve_conflict,
            "unified/memory-context": self.api.unified_memory_context,
            "unified/switch-options": self.api.unified_switch_options,
            "unified/switch-preview": self.api.unified_switch_preview,
            "unified/switch-run": self.api.unified_switch_run,
            "unified/portable-options": self.api.unified_portable_options,
            "unified/portable-preview": self.api.unified_portable_preview,
            "unified/portable-create": self.api.unified_portable_create,
            "unified/portable-inspect": self.api.unified_portable_inspect,
            "unified/portable-restore": self.api.unified_portable_restore,
            "unified/portable-file-association": self.api.unified_portable_file_association,
            "unified/portable-initial-open": self.api.unified_portable_initial_open,
            "portable/upload": self.api.portable_upload,
            "unified/reliability-status": self.api.unified_reliability_status,
            "unified/db-integrity": self.api.unified_db_integrity,
            "unified/db-backup": self.api.unified_db_backup,
            "unified/db-restore": self.api.unified_db_restore,
            "unified/config-backups": self.api.unified_config_backups,
            "unified/config-backup": self.api.unified_config_backup,
            "unified/config-rollback": self.api.unified_config_rollback,
            "unified/reliability-recover": self.api.unified_reliability_recover,
            "unified/redaction-preview": self.api.unified_redaction_preview,
            "unified/trae-connect-guide": self.api.unified_trae_connect_guide,
            "unified/trae-connect-preview": self.api.unified_trae_connect_preview,
            "unified/trae-connect": self.api.unified_trae_connect,
            "unified/trae-disconnect": self.api.unified_trae_disconnect,
            "unified/open-folder": self.api.unified_open_folder,
            "unified/open-codex-thread": self.api.unified_open_codex_thread,
            "exit": self.api.exit_app,
        }
        func = routes.get(action)
        if not func:
            self._json(404, {"ok": False, "request_id": rid, "error": {"code": "not_found", "message": "未知操作。"}})
            return
        try:
            if action == "guard/run" and not isinstance(body, dict):
                raise HostError("bad_request", "guard/run 请求体必须是 JSON 对象。")
            data = func(body if isinstance(body, dict) else {})
            elapsed = int((time.time() - started) * 1000)
            log_body = {**(body if isinstance(body, dict) else {})}
            if action == "portable/upload":
                log_body = {
                    "filename": log_body.get("filename"),
                    "bytes": len(log_body.get("__raw_bytes__") or b""),
                }
            history_payload = build_history_log_payload(action, log_body, self.api.state, "ok", data=data)
            if history_payload:
                log_body = {**log_body, "history": history_payload}
            self.api.state.log(
                action,
                {**log_body, "request_id": rid},
                "ok",
                f"{elapsed}ms",
            )
            self._json(200, {"ok": True, "request_id": rid, "elapsed_ms": elapsed, "data": data})
        except Exception as exc:  # noqa: BLE001 - structured API boundary
            elapsed = int((time.time() - started) * 1000)
            code = exc.code if isinstance(exc, HostError) else type(exc).__name__
            log_body = {**(body if isinstance(body, dict) else {})}
            if action == "portable/upload":
                log_body = {
                    "filename": log_body.get("filename"),
                    "bytes": len(log_body.get("__raw_bytes__") or b""),
                }
            history_payload = build_history_log_payload(action, log_body, self.api.state, "error", error=exc)
            if history_payload:
                log_body = {**log_body, "history": history_payload}
            self.api.state.log(
                action,
                {**log_body, "request_id": rid},
                "error",
                f"{code}: {exc}",
            )
            self._error(rid, exc, elapsed)


class HostServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def open_window(url: str) -> str:
    browser = find_browser()
    if browser:
        try:
            subprocess.Popen(
                [browser, f"--app={url}", "--window-size=1460,980"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return browser
        except OSError:
            pass
    webbrowser.open(url)
    return "default-browser"


def create_server(
    port: int = 0,
    runtime: Path | None = None,
    dialogs: Any = None,
    data_db: Path | None = None,
    source_paths: dict | None = None,
    initial_open: str | None = None,
) -> tuple[HostServer, Api, HostState]:
    """Start the local API server (not serving yet); shared by CLI and frozen app."""
    run_dir = ensure_runtime(runtime)
    if not (ui_dir() / "index.html").is_file():
        raise HostError("ui_missing", "UI 文件缺失。", str(ui_dir()))
    bridge = dialogs if dialogs is not None else DialogBridge()
    state = HostState(
        run_dir,
        bridge,
        data_db=unified_console.resolve_data_db(data_db),
        source_paths=source_paths,
        initial_open=initial_open,
    )
    state.log("host/start", {"host_version": HOST_VERSION, "root": str(ROOT), "ui": str(ui_dir())})
    try:
        reconciled = dj.reconcile(state.runtime)
        state.log(
            "detach/reconcile",
            reconciled,
            "ok" if not reconciled.get("errors") else "error",
            f"scanned={reconciled.get('scanned', 0)} interrupted={len(reconciled.get('interrupted') or [])}",
        )
    except Exception as exc:  # noqa: BLE001 - reconciliation must not hide the UI
        state.log("detach/reconcile", {"error": str(exc)}, "error")
    api = Api(state)
    # Bind the Api instance per server (not as a shared class attribute) so
    # multiple local hosts in one process (tests / maintenance tools) keep
    # independent tokens and state.
    handler_cls = type("BoundHostHandler", (Handler,), {"api": api})
    httpd = HostServer(("127.0.0.1", port), handler_cls)
    api.port = httpd.server_address[1]
    return httpd, api, state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AgentTransfer 本地桌面宿主")
    parser.add_argument("--port", type=int, default=0, help="0 表示自动选择空闲端口")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--runtime", default="", help="运行日志与验收输出的目录")
    parser.add_argument("--data-db", default="", help="统一数据层数据库路径（默认用户数据目录）")
    parser.add_argument("--codex-home", default="", help="Codex 只读数据目录（测试/验收用）")
    parser.add_argument("--claude-home", default="", help="Claude 只读数据目录（测试/验收用）")
    parser.add_argument("--trae-db", default="", help="TRAE Hooks 只读数据库路径（测试/验收用）")
    parser.add_argument("--antigravity-home", default="", help="Antigravity 只读数据目录（测试/验收用）")
    parser.add_argument("--cursor-home", default="", help="Cursor User 只读数据目录（测试/验收用）")
    parser.add_argument("--cursor-cli-home", default="", help="Cursor CLI transcript 只读目录（测试/验收用）")
    parser.add_argument("--open", default="", help="打开 .agentpassport 交接包（文件关联 / 拖入入口）")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    runtime = Path(args.runtime) if args.runtime else None
    source_paths = {
        "codex_home": args.codex_home or None,
        "claude_home": args.claude_home or None,
        "trae_db": args.trae_db or None,
        "antigravity_home": args.antigravity_home or None,
        "cursor_home": args.cursor_home or None,
        "cursor_cli_home": args.cursor_cli_home or None,
    }
    try:
        httpd, api, state = create_server(
            args.port,
            runtime,
            DialogBridge(),
            data_db=Path(args.data_db) if args.data_db else None,
            source_paths=source_paths,
            initial_open=args.open or None,
        )
    except HostError as exc:
        print(exc.message, exc.detail, file=sys.stderr)
        return 2
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{api.port}/"
    print("AgentTransfer host", HOST_VERSION)
    print("url      ", url)
    print("ui       ", ui_dir())
    print("runtime  ", state.runtime)
    print("data db  ", state.data_db)
    print("trae     ", find_trae().get("exe") or "未找到（会提示备用方式）")
    if not args.no_browser:
        browser = open_window(url)
        state.log("host/browser", {"browser": browser, "url": url})
        print("browser  ", browser)
    print("按 Ctrl+C 或关闭窗口中的“退出应用”结束。")
    try:
        state.dialogs.run()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
