"""AgentTransfer single-file desktop entry.

The frozen executable uses this module as its entry point:

- Normal launch starts the local host and opens a native pywebview window.
- A hidden Python shim mode lets the host call the bundled backend scripts
  (`agenttransfer.py`, `review_gate.py`) with the same arguments it would pass
  to a normal Python interpreter.
- `--self-test` runs the one-click demo without opening a window, for delivery
  verification on a machine without Python.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import runpy
import sys
import threading
import time
import traceback
from pathlib import Path

APP_NAME = "AgentTransfer"
APP_VERSION = "0.9.11"


def asset_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def ensure_stdio() -> None:
    """PyInstaller windowed builds have no stdio; restore it for shim and MCP."""
    for name, fd, mode in (("stdin", 0, "r"), ("stdout", 1, "w"), ("stderr", 2, "w")):
        if getattr(sys, name) is not None:
            continue
        try:
            raw = io.FileIO(fd, mode, closefd=False)
            setattr(
                sys,
                name,
                io.TextIOWrapper(
                    raw,
                    encoding="utf-8",
                    errors="replace",
                    newline="",
                    line_buffering=True,
                ),
            )
        except OSError:
            setattr(sys, name, io.StringIO())


def log_line(message: str) -> None:
    try:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AgentTransfer" / "runtime" / "logs"
        base.mkdir(parents=True, exist_ok=True)
        with (base / "desktop.log").open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%S") + " " + message + "\n")
    except OSError:
        pass


def python_shim(argv: list[str]) -> int | None:
    """Handle `-c`, `-m` and script paths so subprocess Python calls still work."""
    if not argv:
        return None
    first = argv[0]
    try:
        if first == "-c" and len(argv) >= 2:
            sys.argv = ["-c"] + argv[2:]
            sys.path.insert(0, os.getcwd())
            exec(compile(argv[1], "<string>", "exec"), {"__name__": "__main__", "__file__": "<string>", "__builtins__": __builtins__})
            return 0
        if first == "-m" and len(argv) >= 2:
            sys.argv = [argv[1]] + argv[2:]
            sys.path.insert(0, os.getcwd())
            runpy.run_module(argv[1], run_name="__main__", alter_sys=True)
            return 0
        if first.lower().endswith(".py") and Path(first).is_file():
            sys.argv = argv[:]
            sys.path.insert(0, os.getcwd())
            runpy.run_path(first, run_name="__main__")
            return 0
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    except BaseException:
        traceback.print_exc()
        return 1
    return None


def run_guard_mode(argv: list[str]) -> int:
    """Windowless guard entry used by the installed pre-commit hook."""
    tools = asset_root() / "tools"
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    if not argv:
        print(
            "usage: AgentTransfer.exe --guard run --repo <workspace> "
            "--guard <guard.json> --report <report.json> --mode workspace --static-only",
            file=sys.stderr,
        )
        return 2
    try:
        import guard
        return guard.main(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    except BaseException:
        traceback.print_exc()
        return 2


def run_mcp_mode(argv: list[str]) -> int:
    """Windowless stdio entry used by MCP host configs."""
    tools = asset_root() / "tools"
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    try:
        import passport_mcp
    except BaseException:
        traceback.print_exc()
        return 2
    return passport_mcp.main(argv)


def start_host(
    port: int,
    runtime: Path | None,
    data_db: Path | None = None,
    source_paths: dict | None = None,
    initial_open: str | None = None,
):
    root = asset_root()
    tools = root / "tools"
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    import agenttransfer_host as host

    dialogs = host.Win32DialogBridge()
    httpd, api, state = host.create_server(
        port,
        runtime,
        dialogs,
        data_db=data_db,
        source_paths=source_paths,
        initial_open=initial_open,
    )
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return host, httpd, api, state


def run_self_test(args: argparse.Namespace) -> int:
    runtime = Path(args.runtime) if args.runtime else None
    try:
        host, httpd, api, state = start_host(args.port, runtime)
    except Exception as exc:
        print("SELF-TEST FAILED: " + str(exc), flush=True)
        log_line("self-test start failed: " + repr(exc))
        return 2
    try:
        data = api.demo_start({})
        report = data.get("report") or {}
        summary = {
            "status": data.get("status"),
            "mode": data.get("mode") or "agent_passport_demo",
            "passport": (data.get("prepared") or {}).get("passport"),
            "report_result": data.get("report_result") or report.get("result") or ("success" if report.get("attach_id") else None),
            "workspace": data.get("workspace") or report.get("output") or ((report.get("next") or {}).get("open_directory")),
            "report_path": data.get("report_path") or report.get("report_path"),
        }
        ok = (
            data.get("status") in ("success", "continued")
            and summary["report_result"] == "success"
            and bool(summary["workspace"])
        )
        if ok and args.self_test_accept:
            acceptance = api.accept_workspace({})
            summary["accept_passed"] = acceptance.get("passed")
            summary["accept_exit"] = acceptance.get("exit_code")
            summary["accept_record"] = acceptance.get("record_path")
            ok = acceptance.get("passed") is True
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        log_line("self-test " + ("ok" if ok else "failed") + ": " + json.dumps(summary, ensure_ascii=False))
        return 0 if ok else 1
    except Exception as exc:
        print("SELF-TEST FAILED: " + str(exc), flush=True)
        traceback.print_exc()
        log_line("self-test failed: " + repr(exc))
        return 1
    finally:
        httpd.shutdown()
        httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    ensure_stdio()
    raw = list(sys.argv[1:] if argv is None else argv)

    if raw and raw[0] == "--guard":
        return run_guard_mode(raw[1:])

    if raw and raw[0] == "--mcp":
        return run_mcp_mode(raw[1:])

    if getattr(sys, "frozen", False):
        shim = python_shim(raw)
        if shim is not None:
            return shim

    parser = argparse.ArgumentParser(description="AgentTransfer 本地接手应用")
    parser.add_argument("--port", type=int, default=0, help="0 表示自动选择空闲端口")
    parser.add_argument("--runtime", default="", help="运行目录（测试用）")
    parser.add_argument("--data-db", default="", help="统一数据层数据库路径（测试/验收用）")
    parser.add_argument("--codex-home", default="", help="Codex 只读数据目录（测试/验收用）")
    parser.add_argument("--claude-home", default="", help="Claude 只读数据目录（测试/验收用）")
    parser.add_argument("--trae-db", default="", help="TRAE Hooks 只读数据库路径（测试/验收用）")
    parser.add_argument("--antigravity-home", default="", help="Antigravity 只读数据目录（测试/验收用）")
    parser.add_argument("--cursor-home", default="", help="Cursor User 只读数据目录（测试/验收用）")
    parser.add_argument("--cursor-cli-home", default="", help="Cursor CLI transcript 只读目录（测试/验收用）")
    parser.add_argument("--no-window", action="store_true", help="只启动本地后端，不打开窗口")
    parser.add_argument("--self-test", action="store_true", help="运行一键示例接手并退出")
    parser.add_argument("--self-test-accept", action="store_true", help="示例接手后再运行工作区检查")
    parser.add_argument("--open", default="", help="打开 .agentpassport 通用交接包（Windows 文件关联入口）")
    parser.add_argument("--register-file-association", action="store_true", help="注册 .agentpassport 文件关联 (HKCU)")
    parser.add_argument("--unregister-file-association", action="store_true", help="恢复/移除 .agentpassport 文件关联")
    parser.add_argument("--file-association-status", action="store_true", help="查看 .agentpassport 文件关联状态")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(raw)
    if args.version:
        print(APP_VERSION)
        return 0
    if args.register_file_association or args.unregister_file_association or args.file_association_status:
        root = asset_root()
        tools = root / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        import file_association

        action = (
            "register"
            if args.register_file_association
            else "unregister"
            if args.unregister_file_association
            else "status"
        )
        try:
            result = file_association.perform(
                action,
                executable=Path(sys.executable) if getattr(sys, "frozen", False) else None,
                runtime=Path(args.runtime) if args.runtime else None,
            )
        except file_association.FileAssociationError as exc:
            print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message, "detail": exc.detail}}, ensure_ascii=False))
            return 2
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
        return 0
    if args.self_test:
        return run_self_test(args)

    runtime = Path(args.runtime) if args.runtime else None
    source_paths = {
        "codex_home": args.codex_home or None,
        "claude_home": args.claude_home or None,
        "trae_db": args.trae_db or None,
        "antigravity_home": args.antigravity_home or None,
        "cursor_home": args.cursor_home or None,
        "cursor_cli_home": args.cursor_cli_home or None,
        "include_new_sources": True,
    }
    try:
        host, httpd, api, state = start_host(
            args.port,
            runtime,
            data_db=Path(args.data_db) if args.data_db else None,
            source_paths=source_paths,
            initial_open=args.open or None,
        )
    except Exception as exc:
        log_line("start failed: " + repr(exc))
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, str(exc), "AgentTransfer 启动失败", 0x00000010)
        except Exception:
            print(str(exc), file=sys.stderr)
        return 2

    # Use the previous workbench UI as the default window; the newer unified
    # console remains available at /console.html (e.g. TRAE first-connect guide).
    url = f"http://127.0.0.1:{api.port}/legacy"
    log_line(f"started {url} runtime={state.runtime} frozen={bool(getattr(sys, 'frozen', False))}")
    print(f"{APP_NAME} {APP_VERSION}", flush=True)
    print(f"url  {url}", flush=True)

    if args.no_window:
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.shutdown()
            httpd.server_close()
        return 0

    try:
        import webview

        window = webview.create_window(
            "AgentTransfer · 本地接手与交接",
            url,
            width=1460,
            height=980,
            min_size=(1100, 720),
            text_select=True,
        )
        state.exit_hook = window.destroy
        webview.start()
    except Exception as exc:
        log_line("native window failed: " + repr(exc))
        try:
            browser = host.open_window(url)
            log_line("browser fallback: " + str(browser))
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
