"""Phase 22 real Chrome headless UI acceptance for the refreshed desktop console.

Starts the real local host on a fresh verification database (real Codex /
Claude / TRAE snapshot data via the same environment as phase22_verify), drives
the page through Chrome DevTools Protocol using a tiny stdlib WebSocket client,
and records DOM observations, screenshots, console errors and pass/fail checks.

Usage:
  python tools/phase22_ui_accept.py
  python tools/phase22_ui_accept.py --out dist/phase22/ui-acceptance.json

The test interacts with the page like a user: waits for the first-run scan,
opens 会话中心, full-text searches, opens a conversation, selects sessions,
exports through the modal, imports through the 交接包 page, checks tool
connection actions in 设置, checks 迁移记录, and checks responsive layout.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402


def find_browser() -> str:
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise FileNotFoundError("未找到可用的 Chrome / Edge 浏览器用于界面验收")


def free_port() -> int:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


class MiniWebSocket:
    """Minimal RFC6455 client (text frames only) sufficient for local CDP."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        match = re.match(r"ws://([^/:]+):(\d+)(/.*)", url)
        if not match:
            raise ValueError(f"unsupported ws url: {url}")
        host_name, port, path = match.group(1), int(match.group(2)), match.group(3)
        self.sock = socket.create_connection((host_name, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_name}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            data += chunk
        head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        if " 101 " not in head.splitlines()[0]:
            raise ConnectionError("websocket handshake rejected: " + head.splitlines()[0])

    def _recv_exact(self, count: int) -> bytes:
        chunks = []
        remaining = count
        while remaining > 0:
            chunk = self.sock.recv(remaining)
            if not chunk:
                raise ConnectionError("websocket closed")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length <= 125:
            header.append(0x80 | length)
        elif length <= 0xFFFF:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[index % 4] for index, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout: float = 10.0) -> str:
        self.sock.settimeout(timeout)
        fragments: list[bytes] = []
        while True:
            first = self._recv_exact(2)
            fin = bool(first[0] & 0x80)
            opcode = first[0] & 0x0F
            masked = bool(first[1] & 0x80)
            length = first[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask[index % 4] for index, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self.send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise ConnectionError("websocket closed by peer")
            if opcode in (0x1, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
                continue

    def close(self) -> None:
        try:
            self.send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class CDP:
    def __init__(self, ws_url: str) -> None:
        self.ws = MiniWebSocket(ws_url)
        self.next_id = 0
        self.console_events: list[dict] = []

    def _handle_event(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            self.console_events.append(
                {"kind": "exception", "text": details.get("text") or str(details)}
            )
        elif method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            text = " ".join(
                str(item.get("value") if "value" in item else item.get("description", ""))
                for item in (params.get("args") or [])
            )
            self.console_events.append({"kind": "console", "text": text})
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") in ("error", "warning") and "favicon" not in (entry.get("url") or ""):
                if entry.get("level") == "error":
                    self.console_events.append(
                        {"kind": "log", "text": entry.get("text") or ""}
                    )

    def send(self, method: str, params: dict | None = None, timeout: float = 20.0) -> dict:
        self.next_id += 1
        request_id = self.next_id
        self.ws.send_text(
            json.dumps({"id": request_id, "method": method, "params": params or {}})
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            text = self.ws.recv_text(timeout=max(0.2, deadline - time.time()))
            message = json.loads(text)
            if message.get("id") == request_id:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} error: {message['error']}")
                return message.get("result") or {}
            if "method" in message:
                self._handle_event(message)
        raise TimeoutError(f"CDP timeout: {method}")

    def eval(self, expression: str, await_promise: bool = True):
        result = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            description = (details.get("exception") or {}).get("description") or details.get("text")
            raise RuntimeError(f"JS error: {description}")
        remote = result.get("result") or {}
        return remote.get("value")

    def screenshot(self, path: Path, full_page: bool = False) -> None:
        params = {"format": "png", "captureBeyondViewport": bool(full_page)}
        result = self.send("Page.captureScreenshot", params, timeout=30)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(result["data"]))

    def close(self) -> None:
        try:
            self.send("Browser.close", timeout=3)
        except Exception:
            pass
        self.ws.close()


class BrowserSession:
    def __init__(self, browser: str, profile_dir: Path, url: str, width: int = 1366, height: int = 768) -> None:
        if profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
        profile_dir.mkdir(parents=True, exist_ok=True)
        self.debug_port = free_port()
        self.process = subprocess.Popen(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
                "--metrics-recording-only",
                "--remote-allow-origins=*",
                f"--remote-debugging-port={self.debug_port}",
                f"--user-data-dir={profile_dir}",
                f"--window-size={width},{height}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        ws_url = None
        deadline = time.time() + 25
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{self.debug_port}/json/list", timeout=1
                ) as response:
                    targets = json.loads(response.read().decode("utf-8"))
                page_target = next(
                    (item for item in targets if item.get("type") == "page" and item.get("webSocketDebuggerUrl")),
                    None,
                )
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.15)
        if not ws_url:
            self.process.terminate()
            raise RuntimeError("Chrome DevTools 端口未就绪")
        self.cdp = CDP(ws_url)
        self.cdp.send("Page.enable")
        self.cdp.send("Runtime.enable")
        self.cdp.send("Log.enable")
        self.cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )
        self.cdp.send(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
                    window.__atErrors = [];
                    window.addEventListener('error', function (event) {
                      window.__atErrors.push('error: ' + (event.message || String(event.error || '')));
                    });
                    window.addEventListener('unhandledrejection', function (event) {
                      var reason = event.reason;
                      window.__atErrors.push('unhandledrejection: ' + ((reason && reason.message) || String(reason)));
                    });
                    (function () {
                      var original = console.error;
                      console.error = function () {
                        try { window.__atErrors.push('console.error: ' + Array.prototype.map.call(arguments, String).join(' ')); } catch (_) {}
                        return original.apply(console, arguments);
                      };
                    })();
                """
            },
        )
        self.cdp.send("Page.navigate", {"url": url})

    def set_viewport(self, width: int, height: int) -> None:
        self.cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": 1,
                "mobile": False,
            },
        )

    def close(self) -> None:
        try:
            self.cdp.close()
        finally:
            try:
                self.process.wait(timeout=5)
            except Exception:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except Exception:
                    self.process.kill()


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def wait_until(session: BrowserSession, expression: str, timeout: float, description: str, poll: float = 0.15):
    deadline = time.time() + timeout
    last_value = None
    while time.time() < deadline:
        try:
            value = session.cdp.eval(expression)
            if value:
                return value
            last_value = value
        except Exception as exc:
            last_value = str(exc)
        time.sleep(poll)
    raise TimeoutError(f"等待超时：{description}（最后值 {last_value!r}）")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 22 real Chrome UI acceptance")
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase22" / "ui-acceptance.json"))
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    phase_dir = ROOT / "dist" / "phase22"
    ui_dir = phase_dir / "ui-check"
    if ui_dir.exists():
        shutil.rmtree(ui_dir, ignore_errors=True)
    ui_dir.mkdir(parents=True, exist_ok=True)
    shots_dir = ui_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    db = ui_dir / "agenttransfer-ui.db"
    runtime = ui_dir / "runtime"
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    snapshot = phase_dir / "trae-events-snapshot.db"
    original_snapshot = ROOT / "dist" / "phase20" / "phase20-events-all.db"
    if not snapshot.is_file():
        if not original_snapshot.is_file():
            print("未找到真实 TRAE 快照", file=sys.stderr)
            return 2
        shutil.copy2(original_snapshot, snapshot)
    source_paths = {
        "codex_home": str(codex_home),
        "claude_home": str(claude_home),
        "trae_db": str(snapshot),
    }

    httpd, api, state = host.create_server(0, runtime, StubDialogs(), data_db=db, source_paths=source_paths)
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    base = f"http://127.0.0.1:{api.port}"
    browser_exe = find_browser()
    session = BrowserSession(browser_exe, ui_dir / "chrome-profile", base + "/")
    checks: dict = {}
    evidence: dict = {
        "phase": 22,
        "generated_at": uc.now_iso(),
        "browser": browser_exe,
        "base_url": base,
        "db": str(db),
        "platform": platform.platform(),
        "screenshots": {},
        "observations": {},
    }
    export_file = ui_dir / "ui-browser-export.json"
    invalid_file = phase_dir / "invalid-bundle.json"
    if not invalid_file.is_file():
        invalid_file.write_text("{invalid bundle for ui retry check", encoding="utf-8")

    try:
        wait_until(
            session,
            "document.readyState === 'complete' && !!document.getElementById('side-nav') && !!document.getElementById('home-stats')",
            25,
            "控制台首页脚本加载",
        )
        # First-run auto scan: observe real progress strip and final counts.
        progress_observations = []
        deadline = time.time() + 120
        active_seen = False
        stats_ready = False
        while time.time() < deadline:
            snapshot_state = session.cdp.eval(
                """(() => {
                  const strip = document.getElementById('active-task-strip');
                  const cards = Array.from(document.querySelectorAll('#home-stats .stat-card .stat-value')).map(n => n.textContent.trim());
                  const sources = document.getElementById('home-sources') ? document.getElementById('home-sources').innerText : '';
                  return {
                    stripHidden: strip.hidden,
                    stripText: strip.innerText.replace(/\\s+/g, ' ').trim(),
                    cards: cards,
                    sources: sources,
                    emptyHidden: document.getElementById('home-empty').hidden
                  };
                })()"""
            )
            if snapshot_state["stripText"] and not snapshot_state["stripHidden"]:
                active_seen = True
                if len(progress_observations) < 30:
                    progress_observations.append(snapshot_state["stripText"])
            if (
                snapshot_state["cards"]
                and snapshot_state["cards"][1] == "41"
                and snapshot_state["sources"].count("正常记录中") == 3
                and snapshot_state["stripHidden"]
            ):
                stats_ready = True
                break
            time.sleep(0.2)
        evidence["observations"]["first_run_progress"] = progress_observations
        evidence["observations"]["home_after_scan"] = session.cdp.eval(
            "({stats: document.querySelectorAll('#home-stats .stat-card')[1].innerText, sources: document.getElementById('home-sources').innerText, projects: document.getElementById('home-projects').innerText.slice(0, 500)})"
        )
        session.cdp.screenshot(shots_dir / "01-home-1366x768.png")
        evidence["screenshots"]["home"] = str(shots_dir / "01-home-1366x768.png")
        checks["home_first_run_scan_with_real_progress"] = active_seen and stats_ready and bool(progress_observations)
        checks["home_real_overview_and_connections"] = (
            "41" in evidence["observations"]["home_after_scan"]["stats"]
            and evidence["observations"]["home_after_scan"]["sources"].count("正常记录中") == 3
            and "AgentTransfer" in evidence["observations"]["home_after_scan"]["projects"]
        )
        checks["home_no_horizontal_overflow_1366"] = bool(
            session.cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1")
        )
        topbar_actions_visible = bool(
            session.cdp.eval(
                """(() => {
                  return Array.from(document.querySelectorAll('.topbar-actions .btn')).every(btn => {
                    const rect = btn.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0 && rect.right <= window.innerWidth + 1 && rect.left >= 0;
                  });
                })()"""
            )
        )
        checks["topbar_actions_visible_1366"] = topbar_actions_visible

        # Projects page
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"projects\"]').click()")
        wait_until(session, "document.querySelectorAll('#project-list .project-card').length === 13", 15, "项目列表")
        session.cdp.eval(
            """(() => {
              const card = Array.from(document.querySelectorAll('#project-list .project-card')).find(n => n.innerText.includes('AgentTransfer'));
              if (card) card.click();
            })()"""
        )
        wait_until(
            session,
            "document.getElementById('project-detail').innerText.includes('关联会话') && document.getElementById('project-detail').innerText.includes('D:\\\\Study')",
            15,
            "项目详情",
        )
        project_text = session.cdp.eval("document.getElementById('project-detail').innerText")
        evidence["observations"]["project_detail"] = project_text[:900]
        session.cdp.screenshot(shots_dir / "02-projects-1366x768.png")
        evidence["screenshots"]["projects"] = str(shots_dir / "02-projects-1366x768.png")
        checks["project_center_real_projects_and_detail"] = (
            "AgentTransfer" in project_text
            and "关联会话（11）" in project_text
            and "codex" in project_text.lower()
        )

        # Sessions page, search, conversation view
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"sessions\"]').click()")
        wait_until(session, "document.querySelectorAll('#session-list .session-row').length === 41", 20, "会话列表")
        initial_session_rows = int(
            session.cdp.eval("document.querySelectorAll('#session-list .session-row').length")
        )
        search_query = "我这个项目想参加这个活动"
        session.cdp.eval(
            f"""(() => {{
              const input = document.getElementById('session-search');
              input.value = {json.dumps(search_query, ensure_ascii=False)};
              input.dispatchEvent(new Event('input', {{bubbles: true}}));
              document.getElementById('btn-session-search').click();
            }})()"""
        )
        wait_until(
            session,
            "!document.getElementById('search-results-panel').hidden && document.querySelectorAll('#search-results .hit').length >= 1 && document.getElementById('search-results-title').innerText.includes('1 条匹配')",
            15,
            "全文搜索结果",
        )
        search_text = session.cdp.eval("document.getElementById('search-results').innerText")
        evidence["observations"]["search"] = search_text[:600]
        session.cdp.eval("document.querySelector('#search-results .hit').click()")
        wait_until(
            session,
            "document.querySelectorAll('#session-detail .msg').length > 0 && document.getElementById('session-detail').innerText.includes('会话原文')",
            20,
            "会话原文查看",
        )
        detail_text = session.cdp.eval("document.getElementById('session-detail').innerText")
        evidence["observations"]["session_detail_head"] = detail_text[:800]
        session.cdp.screenshot(shots_dir / "03-session-search-detail-1366x768.png")
        evidence["screenshots"]["session_detail"] = str(shots_dir / "03-session-search-detail-1366x768.png")
        checks["session_center_lists_41_real_sessions"] = initial_session_rows == 41
        checks["full_text_search_ui_shows_hits"] = bool(
            "我这个项目想参加这个活动" in search_text and len(search_text.strip()) > 10
        )
        checks["session_original_view_ui_renders_messages"] = (
            "会话原文" in detail_text
            and bool(session.cdp.eval("document.querySelectorAll('#session-detail .msg').length >= 2"))
        )

        # Clear filters, select first two sessions and export via modal
        session.cdp.eval("document.getElementById('btn-session-clear-filter').click()")
        wait_until(session, "document.querySelectorAll('#session-list .session-row').length === 41 && document.getElementById('search-results-panel').hidden", 15, "清空筛选")
        time.sleep(0.2)
        session.cdp.eval(
            """(() => {
              const boxes = Array.from(document.querySelectorAll('#session-list input[data-select-session]')).slice(0, 2);
              boxes.forEach(box => box.click());
            })()"""
        )
        wait_until(
            session,
            "document.getElementById('session-selected-count').innerText.includes('已选 2 个会话') && !document.getElementById('btn-export-selected').disabled",
            10,
            "多选会话",
        )
        session.cdp.eval("document.getElementById('btn-export-selected').click()")
        wait_until(session, "!document.getElementById('export-modal').hidden", 5, "导出对话框")
        session.cdp.eval(
            f"""(() => {{
              const input = document.getElementById('export-path');
              input.value = {json.dumps(str(export_file), ensure_ascii=False)};
              input.dispatchEvent(new Event('input', {{bubbles: true}}));
              document.getElementById('btn-export-confirm').click();
            }})()"""
        )
        wait_until(session, "document.getElementById('export-modal').hidden", 8, "导出开始")
        deadline = time.time() + 30
        while time.time() < deadline and not export_file.is_file():
            time.sleep(0.15)
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"history\"]').click()")
        wait_until(
            session,
            "document.querySelectorAll('#history-transfers .history-item').length >= 1 && document.getElementById('history-transfers').innerText.includes('导出会话上下文包')",
            15,
            "历史记录显示导出",
        )
        export_doc = json.loads(export_file.read_text(encoding="utf-8")) if export_file.is_file() else {}
        evidence["observations"]["ui_export"] = {
            "path": str(export_file),
            "exists": export_file.is_file(),
            "size_bytes": export_file.stat().st_size if export_file.is_file() else 0,
            "sessions": len(export_doc.get("sessions") or []),
            "sha256": hashlib.sha256(export_file.read_bytes()).hexdigest() if export_file.is_file() else None,
        }
        session.cdp.screenshot(shots_dir / "04-history-after-export-1366x768.png")
        evidence["screenshots"]["history"] = str(shots_dir / "04-history-after-export-1366x768.png")
        checks["multi_select_export_through_ui_modal"] = (
            export_file.is_file()
            and export_doc.get("schema_version") == uc.BUNDLE_SCHEMA_VERSION
            and len(export_doc.get("sessions") or []) == 2
        )

        # Handoff page: legacy iframe + import through UI
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"handoff\"]').click()")
        wait_until(
            session,
            "!!document.getElementById('legacy-frame') && document.getElementById('legacy-frame').src.includes('/legacy')",
            10,
            "原有交接工作台 iframe",
        )
        wait_until(
            session,
            "(() => { try { const d = document.getElementById('legacy-frame').contentDocument; return !!(d && d.getElementById('panel-choose') && d.getElementById('btn-choose-give') && d.getElementById('btn-choose-receive')); } catch (e) { return false; } })()",
            20,
            "原有工作台页面加载",
        )
        legacy_exit_hidden = session.cdp.eval(
            "(() => { try { const exit = document.getElementById('legacy-frame').contentDocument.getElementById('btn-exit'); return !exit || getComputedStyle(exit).display === 'none'; } catch (e) { return false; } })()"
        )
        session.cdp.eval(
            f"""(() => {{
              const input = document.getElementById('import-path');
              input.value = {json.dumps(str(export_file), ensure_ascii=False)};
              input.dispatchEvent(new Event('input', {{bubbles: true}}));
              document.getElementById('btn-start-import').click();
            }})()"""
        )
        wait_until(
            session,
            "document.getElementById('handoff-import-status').innerText.includes('已完成')",
            25,
            "界面导入完成",
        )
        # failed import + retry from task drawer via UI
        session.cdp.eval(
            f"""(() => {{
              const input = document.getElementById('import-path');
              input.value = {json.dumps(str(invalid_file), ensure_ascii=False)};
              input.dispatchEvent(new Event('input', {{bubbles: true}}));
              document.getElementById('btn-start-import').click();
            }})()"""
        )
        wait_until(
            session,
            "document.getElementById('handoff-import-status').innerText.includes('失败')",
            20,
            "失败任务结束",
        )
        session.cdp.eval("document.getElementById('btn-open-tasks').click()")
        wait_until(
            session,
            "!document.getElementById('task-drawer').hidden && document.getElementById('task-list').innerText.includes('失败') && document.getElementById('task-list').innerText.includes('合法 JSON')",
            10,
            "任务面板错误原因",
        )
        session.cdp.eval("document.querySelector('#task-list button[data-retry-job]').click()")
        wait_until(
            session,
            "document.querySelectorAll('#task-list button[data-retry-job]').length >= 2",
            15,
            "任务面板重试",
        )
        task_text = session.cdp.eval("document.getElementById('task-list').innerText")
        evidence["observations"]["task_drawer"] = task_text[:1200]
        session.cdp.screenshot(shots_dir / "05-handoff-and-tasks-1366x768.png")
        evidence["screenshots"]["task_drawer"] = str(shots_dir / "05-handoff-and-tasks-1366x768.png")
        session.cdp.eval("document.getElementById('btn-close-tasks').click()")
        session.cdp.eval("document.querySelector('.legacy-card').scrollIntoView({block: 'start'})")
        time.sleep(0.3)
        session.cdp.screenshot(shots_dir / "06-handoff-legacy-1366x768.png")
        evidence["screenshots"]["handoff"] = str(shots_dir / "06-handoff-legacy-1366x768.png")
        checks["legacy_workbench_embedded_and_navigation_safe"] = bool(legacy_exit_hidden)
        checks["import_through_ui_succeeds"] = "已完成" in session.cdp.eval("document.getElementById('handoff-import-status').innerText")

        # Back to sessions and verify 43 sessions + imported badge
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"sessions\"]').click()")
        wait_until(session, "document.querySelectorAll('#session-list .session-row').length === 43", 20, "导入后 43 个会话")
        imported_badge = session.cdp.eval("document.getElementById('session-list').innerText.includes('导入的会话')")
        checks["imported_sessions_visible_in_session_center"] = bool(imported_badge)
        checks["failed_job_reason_and_retry_visible_in_ui"] = (
            "合法 JSON" in task_text
            and "失败" in task_text
            and bool(session.cdp.eval("document.querySelectorAll('#task-list .task-item').length >= 2"))
        )

        # Settings page: source cards, test connection, pause/resume, capture settings, DB card
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"settings\"]').click()")
        wait_until(session, "document.querySelectorAll('#settings-sources .source-card').length === 3", 15, "工具连接卡片")
        settings_text = session.cdp.eval("document.getElementById('settings-sources').innerText")
        trae_card = session.cdp.eval(
            "document.querySelector('[data-source-card=\"trae\"]').innerText"
        )
        session.cdp.eval("document.querySelector('[data-source-action=\"test\"][data-source=\"codex\"]').click()")
        wait_until(session, "!!document.querySelector('[data-source-card=\"codex\"] .live-result')", 15, "测试连接结果")
        live_result = session.cdp.eval("document.querySelector('[data-source-card=\"codex\"] .live-result').innerText")
        session.cdp.eval("document.querySelector('[data-source-action=\"pause\"][data-source=\"trae\"]').click()")
        wait_until(session, "document.querySelector('[data-source-card=\"trae\"] .source-card-head .pill').innerText.includes('已暂停')", 15, "TRAE 暂停记录")
        paused_text = session.cdp.eval("document.querySelector('[data-source-card=\"trae\"]').innerText")
        session.cdp.eval("document.querySelector('[data-source-action=\"resume\"][data-source=\"trae\"]').click()")
        wait_until(session, "document.querySelector('[data-source-card=\"trae\"] .source-card-head .pill').innerText.includes('正常记录中')", 15, "TRAE 恢复记录")
        db_text = session.cdp.eval("document.getElementById('settings-database').innerText")
        capture_text = session.cdp.eval("document.getElementById('page-settings').innerText")
        evidence["observations"]["settings"] = {
            "sources": settings_text[:1200],
            "trae_card": trae_card[:1200],
            "test_connection_result": live_result,
            "paused_trae": paused_text[:500],
            "database": db_text[:500],
            "capture_has_privacy_flags": "保存用户输入原文" in capture_text and "暂停全部采集" in capture_text,
        }
        session.cdp.screenshot(shots_dir / "07-settings-1366x768.png")
        evidence["screenshots"]["settings"] = str(shots_dir / "07-settings-1366x768.png")
        checks["tool_connection_cards_real_state"] = (
            settings_text.count("正常记录中") == 3
            and "Hooks 数据库" in trae_card
            and "策略附属文件" in trae_card
            and "已找到" in trae_card
        )
        checks["tool_connection_test_and_pause_resume_ui"] = (
            "测试完成" in live_result
            and "发现" in live_result
            and "已暂停" in paused_text
            and "正常记录中" in session.cdp.eval("document.querySelector('[data-source-card=\"trae\"]').innerText")
        )
        checks["settings_privacy_and_database_surfaces"] = (
            "保存用户输入原文" in capture_text
            and "暂停全部采集" in capture_text
            and "数据库路径" in db_text
            and "结构版本" in db_text
        )

        # Responsive checks at 1920x1080 and 1024x768 (scaled)
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"sessions\"]').click()")
        wait_until(session, "document.querySelectorAll('#session-list .session-row').length === 43", 15, "响应式会话列表")
        session.set_viewport(1920, 1080)
        time.sleep(0.4)
        wide_overflow = session.cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1")
        session.cdp.screenshot(shots_dir / "08-sessions-1920x1080.png")
        evidence["screenshots"]["sessions_1920"] = str(shots_dir / "08-sessions-1920x1080.png")
        session.set_viewport(1024, 768)
        time.sleep(0.4)
        narrow_overflow = session.cdp.eval("document.documentElement.scrollWidth <= window.innerWidth + 1")
        nav_visible = session.cdp.eval(
            "Array.from(document.querySelectorAll('#side-nav .nav-btn')).every(b => b.getBoundingClientRect().width > 10 && b.getBoundingClientRect().height > 10)"
        )
        session.cdp.screenshot(shots_dir / "09-sessions-1024x768-scaled.png")
        evidence["screenshots"]["sessions_1024"] = str(shots_dir / "09-sessions-1024x768-scaled.png")
        checks["responsive_1920_and_scaled_1024_no_overflow"] = bool(wide_overflow and narrow_overflow and nav_visible)
        session.set_viewport(1366, 768)
        time.sleep(0.2)

        # UI console errors
        ui_errors = session.cdp.eval("window.__atErrors || []")
        cdp_errors = [
            item for item in session.cdp.console_events
            if "favicon" not in (item.get("text") or "").lower()
        ]
        evidence["console_errors"] = {"window": ui_errors, "cdp": cdp_errors}
        checks["no_ui_runtime_errors"] = not ui_errors and not cdp_errors

        evidence["checks"] = checks
        evidence["passed"] = all(checks.values())
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("Phase 22 桌面界面真实验收")
        print("证据文件:", str(out_path))
        for name, value in checks.items():
            print(("通过  " if value else "未通过"), name)
        print("界面验收结果:", "通过" if evidence["passed"] else "未通过")
        if ui_errors or cdp_errors:
            print("界面错误:", ui_errors, cdp_errors)
        return 0 if evidence["passed"] else 1
    except Exception as exc:  # noqa: BLE001
        evidence["checks"] = checks
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        evidence["passed"] = False
        try:
            evidence["console_errors"] = {
                "window": session.cdp.eval("window.__atErrors || []"),
                "cdp": session.cdp.console_events,
            }
            evidence["debug_text"] = session.cdp.eval("document.body.innerText.slice(0, 2500)")
        except Exception:
            pass
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("界面验收失败:", evidence["error"], file=sys.stderr)
        print("证据文件:", str(out_path), file=sys.stderr)
        return 1
    finally:
        try:
            session.close()
        except Exception:
            pass
        try:
            time.sleep(0.5)
            shutil.rmtree(ui_dir / "chrome-profile", ignore_errors=True)
        except Exception:
            pass
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
