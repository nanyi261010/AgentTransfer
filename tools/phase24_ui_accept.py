"""Phase 24 Chrome UI acceptance for one-click local AI switch.

Part A drives a controlled three-source fixture database + real local git repo
through the desktop console in headless Chrome via CDP:
- source / target selectors and session selection
- preview plan / memory / token counts
- one-click TRAE workspace + MCP run and result display (plus hooks arming)
- Codex experimental native opt-out -> material fallback display
- filesystem artifacts and transfer history verification

Part B copies the real Phase 24 verification database and verifies real data
project options and preview (read-only, no worktree created in the real repo).

Evidence is persisted to dist/phase24/ui-acceptance.json with screenshots.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import dev_memory as dm  # noqa: E402
import trae_hooks as th  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402
from phase22_verify import HttpConsole  # noqa: E402


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=20,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args} failed: {result.stderr}")
    return result.stdout.strip()


def make_git_project(root: Path, name: str) -> Path:
    repo = root / name
    if repo.exists():
        force_rmtree(repo)
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "phase24-ui@example.com")
    git(repo, "config", "user.name", "Phase24 UI")
    (repo / "app.py").write_text("print('phase24 ui fixture')\n", encoding="utf-8")
    (repo / "README.md").write_text("# phase24 ui fixture repo\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "phase24 ui init")
    return repo


def add_fixture_session(
    db: Path,
    project: Path,
    *,
    source: str,
    source_session_id: str,
    title: str,
    created_at: str,
    messages: list[tuple[str, str, str]],
) -> dict:
    bundle = {
        "source": source,
        "source_session_id": source_session_id,
        "title": title,
        "created_at": created_at,
        "updated_at": messages[-1][2] if messages else created_at,
        "capture_method": "phase24_ui_fixture",
        "capture_status": "captured",
        "project_candidates": [str(project)],
        "messages": [
            {
                "role": role,
                "content": content,
                "timestamp": timestamp,
                "seq": index + 1,
            }
            for index, (role, content, timestamp) in enumerate(messages)
        ],
    }
    return ud.index_bundle(db, bundle)


def build_fixture_db(db: Path, ui_dir: Path) -> tuple[str, Path]:
    for candidate in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if candidate.exists():
            candidate.unlink()
    us.ensure_schema(db)
    repo = make_git_project(ui_dir, "switch-repo-fixture")
    for source, sid, title, hour, marker in (
        ("codex", "ui-codex-1", "Codex 预约需求基线", "09", "CODEX_UI_MARKER"),
        ("codex", "ui-codex-2", "Codex 导出讨论", "10", "CODEX_UI_SECOND"),
        ("claude", "ui-claude-1", "Claude 需求变更与决策", "11", "CLAUDE_UI_MARKER"),
        ("trae", "ui-trae-1", "TRAE 未决问题", "12", "TRAE_UI_MARKER"),
    ):
        add_fixture_session(
            db,
            repo,
            source=source,
            source_session_id=sid,
            title=title,
            created_at=f"2026-12-10T{hour}:00:00+08:00",
            messages=[
                (
                    "user",
                    f"请实现预约模块，默认预约时间设置为60分钟。来源标记 {marker}。",
                    f"2026-12-10T{hour}:00:01+08:00",
                ),
                (
                    "assistant",
                    f"好的，已记录方案，将保留 {marker}。",
                    f"2026-12-10T{hour}:00:02+08:00",
                ),
                (
                    "user",
                    "登录接口是否需要限流？",
                    f"2026-12-10T{hour}:00:03+08:00",
                ),
            ],
        )
    projects = ud.list_projects(db, with_counts=True)
    project = next((p for p in projects if p.get("name") == "switch-repo-fixture"), None)
    if project is None:
        project = projects[0]
    dm.extract_memory(db, project_id=project["id"])
    return project["id"], repo


def copy_sqlite(src: Path, dst: Path) -> None:
    if dst.exists():
        dst.unlink()
    src_con = sqlite3.connect(str(src))
    dst_con = sqlite3.connect(str(dst))
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def run_collector(hooks_db: Path, payload: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(TOOLS / "trae_hooks.py"), "collect", "--db", str(hooks_db)],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=20,
        encoding="utf-8",
        errors="replace",
    )


def switch_selects(session: BrowserSession, source: str, target: str) -> None:
    session.cdp.eval(
        """
        (() => {
          const source = document.getElementById('switch-source');
          source.value = %s;
          source.dispatchEvent(new Event('change', { bubbles: true }));
          const target = document.getElementById('switch-target');
          target.value = %s;
          target.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        })()
        """
        % (json.dumps(source), json.dumps(target))
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 24 Chrome UI acceptance")
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase24" / "ui-acceptance.json"))
    parser.add_argument(
        "--real-db", default=str(ROOT / "dist" / "phase24" / "agenttransfer-phase24.db")
    )
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    phase_dir = ROOT / "dist" / "phase24"
    ui_dir = phase_dir / "ui-check"
    if ui_dir.exists():
        force_rmtree(ui_dir)
    ui_dir.mkdir(parents=True, exist_ok=True)
    shots_dir = ui_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    fixture_db = ui_dir / "fixture.db"
    fixture_runtime = ui_dir / "fixture-runtime"
    project_id, fixture_repo = build_fixture_db(fixture_db, ui_dir)
    browser_exe = find_browser()
    checks: dict = {}
    evidence: dict = {
        "phase": 24,
        "generated_at": uc.now_iso(),
        "fixture": {
            "db": str(fixture_db),
            "project_id": project_id,
            "repo": str(fixture_repo),
        },
        "screenshots": [],
        "views": {},
    }

    fixture_httpd = None
    fixture_browser = None
    real_httpd = None
    real_browser = None
    try:
        fixture_httpd, fixture_api, _state = host.create_server(
            0, fixture_runtime, StubDialogs(), data_db=fixture_db, source_paths={}
        )
        fixture_thread = threading.Thread(target=fixture_httpd.serve_forever, daemon=True)
        fixture_thread.start()
        fixture_base = f"http://127.0.0.1:{fixture_api.port}"
        fixture_client = HttpConsole(fixture_base, fixture_api.token)

        fixture_browser = BrowserSession(
            browser_exe, ui_dir / "chrome-profile-fixture", fixture_base + "/"
        )
        session = fixture_browser
        wait_until(
            session,
            "!!document.querySelector('.nav-btn[data-page=\"migration\"]') && "
            "!!document.getElementById('switch-project') && "
            "document.querySelectorAll('#home-stats .stat-card').length > 0",
            20,
            "控制台加载",
        )
        session.cdp.eval(
            "document.querySelector('.nav-btn[data-page=\"migration\"]').click(); true"
        )
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-migration');
              const proj = document.getElementById('switch-project');
              const sessions = document.querySelectorAll('#switch-sessions input[data-switch-session]');
              const src = document.getElementById('switch-source');
              return !!(page && page.classList.contains('active') && proj && proj.options.length >= 1 &&
                proj.value !== '' && src && src.options.length === 3 && sessions.length >= 1);
            })()
            """,
            25,
            "一键切换页面加载项目与会话",
        )
        initial = session.cdp.eval(
            """
            (() => ({
              project: document.getElementById('switch-project').value,
              source: document.getElementById('switch-source').value,
              target: document.getElementById('switch-target').value,
              sessionSummary: document.getElementById('switch-session-summary').textContent,
              repoNote: document.getElementById('switch-repo-note').textContent,
              directionNote: document.getElementById('switch-direction-note').textContent,
              selected: [...document.querySelectorAll('#switch-sessions input[data-switch-session]')]
                .filter(cb => cb.checked).length,
              sourceOptions: document.getElementById('switch-source').options.length,
              targetOptions: document.getElementById('switch-target').options.length,
              contextModes: document.getElementById('switch-context-mode').options.length,
            }))()
            """
        )
        evidence["views"]["fixture_initial"] = initial
        checks["fixture_switch_page_loaded"] = (
            initial["project"] == project_id
            and initial["sourceOptions"] == 3
            and initial["targetOptions"] == 3
            and initial["selected"] == 1
            and str(fixture_repo) in initial["repoNote"]
            and initial["contextModes"] == 3
        )
        checks["fixture_direction_automation_note"] = (
            "Claude 工作区" in initial["directionNote"]
            and "失败降级" in initial["directionNote"]
            and "local_char_estimate_v1" in initial["directionNote"]
        )

        # Select Codex -> TRAE, preview and run real one-click switch with hooks
        switch_selects(session, "codex", "trae")
        wait_until(
            session,
            """
            (() => {
              const target = document.getElementById('switch-target');
              const sessions = document.querySelectorAll('#switch-sessions input[data-switch-session]');
              const note = document.getElementById('switch-direction-note');
              return !!(target.value === 'trae' && sessions.length === 2 &&
                [...sessions].filter(cb => cb.checked).length >= 1 &&
                note.textContent.includes('TRAE 工作区 + MCP 配置') &&
                !document.getElementById('switch-arm-hooks').disabled);
            })()
            """,
            15,
            "选择来源 Codex 与目标 TRAE",
        )
        session.cdp.eval(
            """
            (() => {
              const hooks = document.getElementById('switch-arm-hooks');
              hooks.checked = true;
              hooks.dispatchEvent(new Event('change', { bubbles: true }));
              document.getElementById('switch-context-mode').value = 'standard';
              document.getElementById('switch-context-mode').dispatchEvent(new Event('change', { bubbles: true }));
              document.getElementById('btn-switch-preview').click();
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('switch-preview');
              const text = document.getElementById('switch-preview-content').textContent;
              const btn = document.getElementById('btn-switch-preview');
              return !!(card && !card.classList.contains('hidden') && btn && !btn.disabled &&
                text.includes('TRAE 工作区 + MCP 配置') && text.includes('开发记忆') &&
                text.includes('上下文 Token（估算）'));
            })()
            """,
            25,
            "迁移预览渲染",
        )
        preview_obs = session.cdp.eval(
            """
            (() => ({
              text: document.getElementById('switch-preview-content').textContent,
              direction: document.getElementById('switch-direction-note').textContent,
              summary: document.getElementById('switch-session-summary').textContent,
            }))()
            """
        )
        session.cdp.screenshot(shots_dir / "01-switch-preview.png")
        evidence["screenshots"].append(str(shots_dir / "01-switch-preview.png"))
        evidence["views"]["fixture_preview"] = preview_obs
        checks["fixture_preview_displays_plan_and_memory"] = (
            "TRAE 工作区 + MCP 配置" in preview_obs["text"]
            and "开发记忆" in preview_obs["text"]
            and "会话 / 消息" in preview_obs["text"]
        )

        session.cdp.eval("document.getElementById('btn-switch-run').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('switch-result');
              const pill = document.getElementById('switch-result-pill');
              const text = document.getElementById('switch-result-content').textContent;
              const btn = document.getElementById('btn-switch-run');
              return !!(card && !card.classList.contains('hidden') && pill &&
                pill.textContent.includes('成功') && btn && !btn.disabled &&
                text.includes('trae_workspace_mcp') && text.includes('AGENTTRANSFER_HANDOFF.md') &&
                text.includes('armed'));
            })()
            """,
            45,
            "一键切换 TRAE 执行完成",
        )
        trae_obs = session.cdp.eval(
            """
            (() => ({
              pill: document.getElementById('switch-result-pill').textContent,
              text: document.getElementById('switch-result-content').textContent,
            }))()
            """
        )
        session.cdp.screenshot(shots_dir / "02-switch-trae-result.png")
        evidence["screenshots"].append(str(shots_dir / "02-switch-trae-result.png"))
        evidence["views"]["fixture_trae_result"] = trae_obs

        switch_dirs = sorted(
            (fixture_runtime / "switches").glob("sw_*"),
            key=lambda p: (p / "switch-result.json").stat().st_mtime if (p / "switch-result.json").is_file() else 0,
        )
        trae_result = None
        for switch_dir in reversed(switch_dirs):
            result_path = switch_dir / "switch-result.json"
            if not result_path.is_file():
                continue
            data = json.loads(result_path.read_text(encoding="utf-8"))
            if data.get("source") == "codex" and data.get("target") == "trae":
                trae_result = data
                break
        self_ok = False
        hook_first = hook_second = None
        if trae_result:
            workspace = Path(trae_result["artifacts"]["workspace"])
            rules = workspace / ".trae" / "rules" / "agenttransfer_handoff.md"
            mcp = workspace / ".trae" / "mcp.json"
            handoff = workspace / "AGENTTRANSFER_HANDOFF.md"
            hooks_db = Path(trae_result["hooks_injection"].get("hooks_db") or "")
            payload = {
                "hook_event_name": "SessionStart",
                "session_id": "phase24-ui-session",
                "cwd": str(workspace),
                "workspace_roots": [str(workspace)],
            }
            hook_first = run_collector(hooks_db, payload) if hooks_db.is_file() else None
            hook_second = run_collector(hooks_db, payload) if hooks_db.is_file() else None
            hook_json = None
            if hook_first and hook_first.stdout.strip():
                try:
                    hook_json = json.loads(hook_first.stdout)
                except json.JSONDecodeError:
                    hook_json = None
            self_ok = (
                trae_result["status"] == "success"
                and trae_result["automation_level"] == "trae_workspace_mcp"
                and (workspace / "AGENTTRANSFER_HANDOFF.md").is_file()
                and "CODEX_UI_MARKER" in handoff.read_text(encoding="utf-8")
                and rules.is_file()
                and mcp.is_file()
                and bool(trae_result.get("transfer_id"))
                and hook_json is not None
                and "CODEX_UI_MARKER"
                in hook_json.get("hookSpecificOutput", {}).get("additionalContext", "")
                and hook_second is not None
                and hook_second.stdout.strip() == ""
            )
            evidence["views"]["fixture_trae_filesystem"] = {
                "switch_id": trae_result["switch_id"],
                "transfer_id": trae_result.get("transfer_id"),
                "workspace": str(workspace),
                "handoff_chars": len(handoff.read_text(encoding="utf-8")),
                "rules_exists": rules.is_file(),
                "mcp_exists": mcp.is_file(),
                "hooks_status": trae_result["hooks_injection"].get("status"),
                "hook_first_event": (
                    hook_json.get("hookSpecificOutput", {}).get("hookEventName")
                    if hook_json
                    else None
                ),
                "hook_second_empty": bool(hook_second and hook_second.stdout.strip() == ""),
            }
        checks["fixture_ui_run_trae_workspace_mcp"] = (
            "trae_workspace_mcp" in trae_obs["text"]
            and "成功" in trae_obs["pill"]
            and "armed" in trae_obs["text"]
            and self_ok
        )
        fixture_transfers = fixture_client.ok("unified/transfers", {"limit": 20})
        transfer_rows = [
            item for item in fixture_transfers.get("items") or [] if item.get("kind") == "switch_tool"
        ]
        checks["fixture_ui_transfer_recorded"] = bool(
            transfer_rows and transfer_rows[0].get("status") == "success" and trae_result
            and transfer_rows[0].get("id") == trae_result.get("transfer_id")
        )

        # Switch to source Claude -> target Codex and opt out of native thread:
        # verify target options, disabled arm hooks, preview warning and material result.
        session.cdp.eval(
            """
            (() => {
              const source = document.getElementById('switch-source');
              source.value = 'claude';
              source.dispatchEvent(new Event('change', { bubbles: true }));
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const target = document.getElementById('switch-target');
              const options = [...target.options];
              const sessions = [...document.querySelectorAll('#switch-sessions input[data-switch-session]')];
              return !!(target.value === 'trae' && options.some(o => o.value === 'claude' && o.disabled) &&
                sessions.length === 1 && sessions[0].checked);
            })()
            """,
            15,
            "切换来源 Claude",
        )
        session.cdp.eval(
            """
            (() => {
              const target = document.getElementById('switch-target');
              target.value = 'codex';
              target.dispatchEvent(new Event('change', { bubbles: true }));
              const native = document.getElementById('switch-execute-native');
              native.checked = false;
              native.dispatchEvent(new Event('change', { bubbles: true }));
              document.getElementById('btn-switch-preview').click();
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('switch-preview');
              const text = document.getElementById('switch-preview-content').textContent;
              return !!(card && !card.classList.contains('hidden') &&
                text.includes('实验性：新建 Codex 线程并注入历史') &&
                text.includes('材料目录（自动降级，需手动接手）'));
            })()
            """,
            20,
            "Codex 预览显示实验与降级方案",
        )
        session.cdp.eval("document.getElementById('btn-switch-run').click(); true")
        wait_until(
            session,
            """
            (() => {
              const pill = document.getElementById('switch-result-pill');
              const text = document.getElementById('switch-result-content').textContent;
              const btn = document.getElementById('btn-switch-run');
              return !!(pill && pill.textContent.includes('成功') && btn && !btn.disabled &&
                text.includes('generic_materials') && text.includes('材料目录（按要求生成，需手动接手）') &&
                text.includes('AGENTS.md'));
            })()
            """,
            30,
            "Codex 材料降级结果渲染",
        )
        codex_obs = session.cdp.eval(
            """
            (() => ({
              pill: document.getElementById('switch-result-pill').textContent,
              text: document.getElementById('switch-result-content').textContent,
              nativeChecked: document.getElementById('switch-execute-native').checked,
              hooksDisabled: document.getElementById('switch-arm-hooks').disabled,
            }))()
            """
        )
        session.cdp.screenshot(shots_dir / "03-switch-codex-materials.png")
        evidence["screenshots"].append(str(shots_dir / "03-switch-codex-materials.png"))
        evidence["views"]["fixture_codex_result"] = codex_obs
        checks["fixture_ui_codex_native_opt_out_materials"] = bool(
            "generic_materials" in codex_obs["text"]
            and "材料目录（按要求生成，需手动接手）" in codex_obs["text"]
            and "AGENTS.md" in codex_obs["text"]
            and codex_obs["hooksDisabled"] is True
            and codex_obs["nativeChecked"] is False
        )
        checks["fixture_ui_no_console_errors"] = bool(
            not session.cdp.console_events
            and not session.cdp.eval("window.__atErrors || []")
        )
        fixture_browser.close()
        fixture_browser = None
        fixture_httpd.shutdown()
        fixture_httpd.server_close()
        fixture_httpd = None

        # --------------------------------------------------------------
        # Part B: real Phase 24 database UI smoke (preview only)
        # --------------------------------------------------------------
        real_src = Path(args.real_db)
        if real_src.is_file():
            real_db = ui_dir / "real-phase24.db"
            real_runtime = ui_dir / "real-runtime"
            copy_sqlite(real_src, real_db)
            real_httpd, real_api, _real_state = host.create_server(
                0, real_runtime, StubDialogs(), data_db=real_db, source_paths={}
            )
            real_thread = threading.Thread(target=real_httpd.serve_forever, daemon=True)
            real_thread.start()
            real_base = f"http://127.0.0.1:{real_api.port}"
            real_client = HttpConsole(real_base, real_api.token)
            real_options = real_client.ok("unified/switch-options", {})
            real_projects = real_options.get("projects") or []
            real_project = next(
                (p for p in real_projects if p.get("name") == "AgentTransfer"), None
            )
            if real_project is None and real_projects:
                real_project = max(
                    real_projects, key=lambda p: (p.get("session_count") or 0, p.get("name") or "")
                )
            checks["real_ui_project_available"] = real_project is not None
            real_browser = BrowserSession(
                browser_exe, ui_dir / "chrome-profile-real", real_base + "/"
            )
            session = real_browser
            wait_until(
                session,
                "!!document.querySelector('.nav-btn[data-page=\"migration\"]') && "
                "!!document.getElementById('switch-project') && "
                "document.querySelectorAll('#home-stats .stat-card').length > 0",
                20,
                "真实数据库控制台加载",
            )
            session.cdp.eval(
                "document.querySelector('.nav-btn[data-page=\"migration\"]').click(); true"
            )
            wait_until(
                session,
                "document.getElementById('switch-project').options.length > 1 && "
                "document.getElementById('switch-source').options.length === 3",
                20,
                "真实切换页面选项加载",
            )
            target_project_id = real_project["id"] if real_project else ""
            session.cdp.eval(
                """
                (() => {
                  const sel = document.getElementById('switch-project');
                  sel.value = %s;
                  sel.dispatchEvent(new Event('change', { bubbles: true }));
                  return true;
                })()
                """
                % json.dumps(target_project_id)
            )
            wait_until(
                session,
                """
                (() => {
                  const sel = document.getElementById('switch-project');
                  const sessions = document.querySelectorAll('#switch-sessions input[data-switch-session]');
                  return !!(sel.value === %s && sessions.length >= 1 &&
                    [...sessions].some(cb => cb.checked) &&
                    document.getElementById('switch-session-summary').textContent.includes('已选'));
                })()
                """
                % json.dumps(target_project_id),
                25,
                "真实项目来源会话加载",
            )
            switch_selects(session, "codex", "claude")
            wait_until(
                session,
                """
                (() => {
                  const sessions = document.querySelectorAll('#switch-sessions input[data-switch-session]');
                  const target = document.getElementById('switch-target');
                  return !!(target.value === 'claude' && sessions.length >= 1 &&
                    [...sessions].some(cb => cb.checked) &&
                    document.getElementById('switch-direction-note').textContent.includes('Claude 工作区'));
                })()
                """,
                20,
                "真实项目选择 Codex → Claude",
            )
            session.cdp.eval("document.getElementById('btn-switch-preview').click(); true")
            wait_until(
                session,
                """
                (() => {
                  const card = document.getElementById('switch-preview');
                  const text = document.getElementById('switch-preview-content').textContent;
                  return !!(card && !card.classList.contains('hidden') &&
                    text.includes('Claude 工作区') && text.includes('开发记忆') &&
                    text.includes('上下文 Token（估算）'));
                })()
                """,
                30,
                "真实数据切换预览",
            )
            real_obs = session.cdp.eval(
                """
                (() => ({
                  project: document.getElementById('switch-project').value,
                  sessionSummary: document.getElementById('switch-session-summary').textContent,
                  repoNote: document.getElementById('switch-repo-note').textContent,
                  directionNote: document.getElementById('switch-direction-note').textContent,
                  previewText: document.getElementById('switch-preview-content').textContent,
                  selected: [...document.querySelectorAll('#switch-sessions input[data-switch-session]')]
                    .filter(cb => cb.checked).length,
                  sourceOptions: [...document.getElementById('switch-source').options].map(o => o.value),
                }))()
                """
            )
            session.cdp.screenshot(shots_dir / "04-real-switch-preview.png")
            evidence["screenshots"].append(str(shots_dir / "04-real-switch-preview.png"))
            evidence["views"]["real_ui"] = {
                "project": {
                    "id": real_project.get("id") if real_project else None,
                    "name": real_project.get("name") if real_project else None,
                    "root_path": real_project.get("root_path") if real_project else None,
                },
                "observation": real_obs,
            }
            checks["real_ui_options_and_sessions_loaded"] = bool(
                real_project
                and real_obs["project"] == real_project["id"]
                and real_obs["selected"] >= 1
                and "Codex" in real_obs["sessionSummary"]
            )
            checks["real_ui_preview_with_real_memory"] = bool(
                "Claude 工作区" in real_obs["previewText"]
                and "开发记忆" in real_obs["previewText"]
                and "会话 / 消息" in real_obs["previewText"]
                and "TRAE Hooks" not in real_obs["previewText"]
            )
            checks["real_ui_no_console_errors"] = bool(
                not session.cdp.console_events
                and not session.cdp.eval("window.__atErrors || []")
            )
            real_browser.close()
            real_browser = None
            real_httpd.shutdown()
            real_httpd.server_close()
            real_httpd = None
        else:
            checks["real_ui_skipped_missing_db"] = False

        evidence["checks"] = checks
        evidence["passed"] = all(checks.values())
        evidence["failed_checks"] = [key for key, value in checks.items() if not value]
    except Exception as exc:
        evidence["exception"] = f"{type(exc).__name__}: {exc}"
        evidence["checks"] = checks
        evidence["passed"] = False
        evidence["failed_checks"] = [key for key, value in checks.items() if not value]
        raise
    finally:
        for browser in (fixture_browser, real_browser):
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
        for httpd in (fixture_httpd, real_httpd):
            if httpd is not None:
                try:
                    httpd.shutdown()
                    httpd.server_close()
                except Exception:
                    pass

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = bool(evidence.get("passed"))
    print(
        f"Phase 24 界面验收：{'通过' if passed else '未通过'}"
        f"（{sum(1 for v in checks.values() if v)}/{len(checks)} 项）"
    )
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    if evidence.get("failed_checks"):
        print("失败项:", ", ".join(evidence["failed_checks"]))
    print("证据文件:", str(out_path))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
