"""Phase 25 Chrome UI acceptance: portable packages, drag import, restore, file association.

Part A drives a controlled fixture database + real Git repo through the desktop
console in headless Chrome via CDP:
- portable page loads with project, stack detection, scopes, sessions
- preview incremental package with acceptance config
- create `.agentpassport` and inspect result
- restore incremental package into an isolated Git worktree with explicit
  project check execution; accept overall passed
- drag-and-drop a prebuilt Node non-git full_project package: synthetic drop
  uploads raw bytes to `/api/portable/upload`, preview validates it, restore
  without running project checks reports `partial` and `not_run` (never passed)
- Windows file association register/unregister round-trip through UI buttons

Part B copies the real Phase 24 database and verifies real data preview
read-only (no package creation).

Evidence: dist/phase25/ui-acceptance.json + screenshots.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import file_association as fa  # noqa: E402
import portable_handoff as ph  # noqa: E402
import test_phase25_portable as p25t  # noqa: E402
import unified_console as uc  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402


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


def set_value_js(element_id: str, value: str) -> str:
    return (
        "(() => { const el = document.getElementById(" + json.dumps(element_id) + ");"
        " el.value = " + json.dumps(value) + ";"
        " el.dispatchEvent(new Event('input', {bubbles: true}));"
        " el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
    )


def main() -> int:
    out_dir = ROOT / "dist" / "phase25"
    ui_dir = out_dir / "ui-check"
    shots_dir = ui_dir / "screenshots"
    if ui_dir.exists():
        force_rmtree(ui_dir)
    shots_dir.mkdir(parents=True, exist_ok=True)

    # Clean any previous UI test registry backup.
    try:
        fa.perform("unregister", runtime=ui_dir / "assoc-runtime")
    except Exception:
        pass

    # Fixture 1: Python Git repo (dirty) + controlled unified DB
    py_repo, _py_clone = p25t.python_fixture(ui_dir / "fixture-root", dirty=True)
    fixture_db = ui_dir / "fixture.db"
    seeded = p25t.seed_project(
        fixture_db,
        py_repo,
        source="codex",
        sid="ui-py-session",
        text="界面验收：必须保留 data/reservations.json 已有预订，暂存补丁加入周末价格规则 UI_PY_MARK。",
        title="Python 预约交接会话",
    )
    project_id = seeded["project"]["id"]
    session_id = seeded["session"]["id"]

    # Prebuilt Node non-git package for drag/drop import test
    node_parent = Path(tempfile.gettempdir()) / "AgentTransfer-phase25-ui"
    if node_parent.exists():
        force_rmtree(node_parent)
    node_parent.mkdir(parents=True, exist_ok=True)
    node_repo = p25t.node_fixture(node_parent)
    node_db = ui_dir / "node-prebuilt.db"
    node_seeded = p25t.seed_project(
        node_db,
        node_repo,
        source="claude",
        sid="ui-node-session",
        text="界面拖拽验收：Node 看板项目无 Git，使用完整项目包文件快照 NODE_UI_MARK。",
    )
    node_pkg = ph.create_portable_package(
        node_db,
        project_id=node_seeded["project"]["id"],
        source="claude",
        session_ids=[node_seeded["session"]["id"]],
        scope="full_project",
        runtime=ui_dir / "node-runtime",
        out_path=ui_dir / "prebuilt" / "node-kanban.agentpassport",
        check_commands=[{"label": "Node 测试", "command": "node tests/run.js"}],
    )

    browser_exe = find_browser()
    fixture_runtime = ui_dir / "fixture-runtime"
    checks: dict[str, bool] = {}
    evidence: dict = {
        "phase": 25,
        "generated_at": uc.now_iso(),
        "fixture": {
            "db": str(fixture_db),
            "project_id": project_id,
            "repo": str(py_repo),
            "session_id": session_id,
            "prebuilt_node_package": node_pkg["package_path"],
        },
        "screenshots": [],
        "views": {},
    }
    assoc_before = fa.query_file_association() if os.name == "nt" else {"registered": False}
    httpd = None
    browser = None
    real_httpd = None
    real_browser = None
    try:
        httpd, api, _state = host.create_server(
            0, fixture_runtime, StubDialogs(), data_db=fixture_db, source_paths={}
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{api.port}"
        browser = BrowserSession(browser_exe, ui_dir / "chrome-profile-main", base + "/")
        session = browser
        wait_until(
            session,
            "!!document.querySelector('.nav-btn[data-page=\"migration\"]') && "
            "!!document.getElementById('portable-project') && "
            "document.querySelectorAll('#home-stats .stat-card').length > 0",
            20,
            "控制台加载",
        )
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"migration\"]').click(); true")
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-migration');
              const proj = document.getElementById('portable-project');
              const sessions = document.querySelectorAll('#portable-sessions input[data-portable-session]');
              const src = document.getElementById('portable-source');
              return !!(page && page.classList.contains('active') && proj && proj.options.length >= 1 &&
                proj.value !== '' && src && src.options.length === 3 && sessions.length >= 1 &&
                !document.getElementById('btn-portable-preview').disabled);
            })()
            """,
            30,
            "通用交接包页面加载选项与会话",
        )
        initial = session.cdp.eval(
            """
            (() => ({
              project: document.getElementById('portable-project').value,
              source: document.getElementById('portable-source').value,
              scope: document.getElementById('portable-scope').value,
              scopeOptions: document.getElementById('portable-scope').options.length,
              scopeIncrementalDisabled: document.querySelector('#portable-scope option[value="incremental"]').disabled,
              contextModeOptions: document.getElementById('portable-context-mode').options.length,
              summary: document.getElementById('portable-session-summary').textContent,
              note: document.getElementById('portable-project-note').textContent,
              selected: [...document.querySelectorAll('#portable-sessions input[data-portable-session]')].filter(cb => cb.checked).length,
              assoc: document.getElementById('portable-assoc-status').textContent,
            }))()
            """
        )
        evidence["views"]["fixture_initial"] = initial
        checks["fixture_portable_page_loaded"] = (
            initial["project"] == project_id
            and initial["source"] == "codex"
            and initial["scope"] == "context"
            and initial["scopeOptions"] == 3
            and initial["scopeIncrementalDisabled"] is False
            and initial["contextModeOptions"] == 3
            and initial["selected"] == 1
            and "Python" in initial["note"]
            and "Git：已就绪" in initial["note"]
            and str(py_repo) in initial["note"]
        )
        checks["fixture_file_association_status_visible"] = bool(initial["assoc"]) and (
            "文件关联" in initial["assoc"] or "已注册" in initial["assoc"] or "Windows" in initial["assoc"]
        )

        # Configure incremental scope + protected file + project command; preview
        session.cdp.eval(set_value_js("portable-scope", "incremental"))
        session.cdp.eval(set_value_js("portable-protected-files", "data/reservations.json"))
        cmd = f'"{sys.executable}" -m unittest discover -s tests -v'
        session.cdp.eval(set_value_js("portable-check-commands", cmd))
        wait_until(
            session,
            "document.getElementById('portable-scope').value === 'incremental' && "
            "document.getElementById('portable-project-note').textContent.includes('增量交接包')",
            10,
            "选择增量交接包",
        )
        session.cdp.eval("document.getElementById('btn-portable-preview').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-preview');
              const text = document.getElementById('portable-preview-content').textContent;
              const btn = document.getElementById('btn-portable-preview');
              return !!(card && !card.classList.contains('hidden') && btn && !btn.disabled &&
                text.includes('增量交接包') && text.includes('通用验收配置（7 项）') &&
                text.includes('Python') && text.includes('unittest discover'));
            })()
            """,
            30,
            "交接包预览渲染",
        )
        preview_obs = session.cdp.eval(
            "({card: document.getElementById('portable-preview').className, text: document.getElementById('portable-preview-content').textContent})"
        )
        evidence["views"]["fixture_preview"] = preview_obs
        checks["fixture_preview_displays_scope_stack_acceptance"] = (
            "增量交接包" in preview_obs["text"]
            and "Python" in preview_obs["text"]
            and "通用验收配置（7 项）" in preview_obs["text"]
            and "unittest discover" in preview_obs["text"]
        )
        session.cdp.screenshot(shots_dir / "01-portable-preview.png")
        evidence["screenshots"].append(str(shots_dir / "01-portable-preview.png"))

        # Create package via UI
        session.cdp.eval("document.getElementById('btn-portable-create').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-create-result');
              const pill = document.getElementById('portable-create-pill');
              const text = document.getElementById('portable-create-content').textContent;
              const inspectCard = document.getElementById('portable-inspect-card');
              return !!(card && !card.classList.contains('hidden') && pill &&
                pill.textContent.includes('已生成') && text.includes('.agentpassport') &&
                text.includes('完整性') && inspectCard && !inspectCard.classList.contains('hidden') &&
                document.getElementById('portable-inspect-pill').textContent.includes('校验通过') &&
                !document.getElementById('btn-portable-restore').disabled);
            })()
            """,
            45,
            "界面生成交接包并通过回读校验",
        )
        created_obs = session.cdp.eval(
            """
            (() => ({
              createPill: document.getElementById('portable-create-pill').textContent,
              createText: document.getElementById('portable-create-content').textContent,
              inspectPill: document.getElementById('portable-inspect-pill').textContent,
              inspectText: document.getElementById('portable-inspect-content').textContent,
            }))()
            """
        )
        evidence["views"]["fixture_created"] = created_obs
        packages = sorted((fixture_runtime / "packages").glob("*.agentpassport"), key=lambda p: p.stat().st_mtime)
        checks["fixture_package_created_and_verified"] = (
            bool(packages)
            and "增量交接包" in created_obs["createText"]
            and "Python" in created_obs["createText"]
            and "完整性校验通过" in created_obs["inspectPill"]
            and "Python 单元测试" not in created_obs["inspectText"]
            and "unittest discover" in created_obs["inspectText"]
        )

        # Restore incremental package via UI into fixture repo (isolated worktree), running Python test
        session.cdp.eval(set_value_js("portable-restore-repo", str(py_repo)))
        session.cdp.eval(
            "(() => { const cb = document.getElementById('portable-run-checks'); cb.checked = true;"
            " cb.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
        )
        session.cdp.eval("document.getElementById('btn-portable-restore').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-restore-card');
              const pill = document.getElementById('portable-restore-pill');
              const text = document.getElementById('portable-restore-content').textContent;
              const btn = document.getElementById('btn-portable-restore');
              return !!(card && !card.classList.contains('hidden') && pill && pill.textContent.includes('恢复成功') &&
                btn && !btn.disabled && text.includes('验收全部通过') && text.includes('unittest discover') &&
                text.includes('通过'));
            })()
            """,
            60,
            "增量交接包恢复与 Python 验收完成",
        )
        restore_obs = session.cdp.eval(
            """
            (() => ({
              pill: document.getElementById('portable-restore-pill').textContent,
              text: document.getElementById('portable-restore-content').textContent,
            }))()
            """
        )
        evidence["views"]["fixture_restore"] = restore_obs
        result_files = sorted(
            (fixture_runtime / "restores").glob("rs_*/restore-result.json"),
            key=lambda p: p.stat().st_mtime,
        )
        disk_result = json.loads(result_files[-1].read_text(encoding="utf-8"))
        workspace = Path(disk_result["workspace"])
        checks["fixture_incremental_restore_passed_in_ui"] = (
            bool(result_files)
            and disk_result["status"] == "success"
            and disk_result["acceptance"]["overall"] == "passed"
            and disk_result["acceptance"]["summary"]["project_passed"] == 1
            and disk_result["acceptance"]["project_specific"]["checks"][0]["status"] == "passed"
            and "# staged feature" in (workspace / "app.py").read_text(encoding="utf-8")
            and (workspace / "docs" / "notes.md").is_file()
            and (workspace / "data" / "reservations.json").is_file()
            and "验收全部通过" in restore_obs["text"]
            and "恢复成功" in restore_obs["pill"]
            and bool(disk_result.get("transfer_id"))
        )
        session.cdp.screenshot(shots_dir / "02-portable-created-restored.png")
        evidence["screenshots"].append(str(shots_dir / "02-portable-created-restored.png"))

        # Drag/drop prebuilt Node non-git full_project package into the drop zone
        node_bytes = Path(node_pkg["package_path"]).read_bytes()
        node_b64 = base64.b64encode(node_bytes).decode("ascii")
        drop_js = """
        (() => {
          const b64 = %s;
          const bin = atob(b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const file = new File([bytes], 'node-kanban.agentpassport', { type: 'application/zip' });
          const dt = new DataTransfer();
          dt.items.add(file);
          const zone = document.getElementById('portable-drop-zone');
          zone.dispatchEvent(new DragEvent('dragenter', { bubbles: true, cancelable: true, dataTransfer: dt }));
          zone.dispatchEvent(new DragEvent('dragover', { bubbles: true, cancelable: true, dataTransfer: dt }));
          zone.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer: dt }));
          return { files: dt.files.length, name: dt.files[0] ? dt.files[0].name : '' };
        })()
        """ % json.dumps(node_b64)
        drop_obs = session.cdp.eval(drop_js)
        evidence["views"]["drag_drop_event"] = drop_obs
        wait_until(
            session,
            """
            (() => {
              const status = document.getElementById('portable-import-status').textContent;
              const pill = document.getElementById('portable-inspect-pill').textContent;
              const text = document.getElementById('portable-inspect-content').textContent;
              return !!(status.includes('拖拽导入并校验通过') && pill.includes('校验通过') &&
                text.includes('node-kanban') && text.includes('非 Git') &&
                text.includes('file_snapshot') && text.includes('node tests/run.js'));
            })()
            """,
            45,
            "拖拽导入 Node 非 Git 完整项目包并校验",
        )
        drag_obs = session.cdp.eval(
            """
            (() => ({
              status: document.getElementById('portable-import-status').textContent,
              pill: document.getElementById('portable-inspect-pill').textContent,
              text: document.getElementById('portable-inspect-content').textContent,
              path: document.getElementById('portable-import-path').value,
            }))()
            """
        )
        evidence["views"]["fixture_drag_inspect"] = drag_obs

        # Restore dragged package without running project checks -> partial/not_run truthfulness
        node_target = ui_dir / "node-restored"
        session.cdp.eval(set_value_js("portable-restore-target", str(node_target)))
        session.cdp.eval(
            "(() => { const cb = document.getElementById('portable-run-checks'); cb.checked = false;"
            " cb.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
        )
        session.cdp.eval("document.getElementById('btn-portable-restore').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-restore-card');
              const text = document.getElementById('portable-restore-content').textContent;
              return !!(card && !card.classList.contains('hidden') &&
                text.includes('部分检查未运行/不完整') && text.includes('未运行（不算通过）') &&
                text.includes('未请求执行'));
            })()
            """,
            60,
            "拖拽交接包恢复并显示未运行检查",
        )
        node_restore_obs = session.cdp.eval(
            """
            (() => ({
              pill: document.getElementById('portable-restore-pill').textContent,
              text: document.getElementById('portable-restore-content').textContent,
            }))()
            """
        )
        evidence["views"]["fixture_node_restore"] = node_restore_obs
        node_disk_files = sorted(
            (fixture_runtime / "restores").glob("rs_*/restore-result.json"),
            key=lambda p: p.stat().st_mtime,
        )
        node_disk = json.loads(node_disk_files[-1].read_text(encoding="utf-8"))
        checks["fixture_drag_import_and_restore_truthful"] = (
            drop_obs.get("files") == 1
            and "拖拽导入并校验通过" in drag_obs["status"]
            and "校验通过" in drag_obs["pill"]
        ) and (
            node_target.is_dir()
            and (node_target / "src" / "store.js").is_file()
            and not (node_target / ".git").exists()
            and node_disk["scope"] == "full_project"
            and node_disk["acceptance"]["overall"] == "partial"
            and node_disk["acceptance"]["passed"] is False
            and node_disk["acceptance"]["project_specific"]["checks"][0]["status"] == "not_run"
            and "未运行（不算通过）" in node_restore_obs["text"]
            and "部分检查未运行/不完整" in node_restore_obs["text"]
        )
        session.cdp.screenshot(shots_dir / "03-portable-drag-import-restored.png")
        evidence["screenshots"].append(str(shots_dir / "03-portable-drag-import-restored.png"))

        # File association register/unregister through UI
        if os.name == "nt":
            initial_assoc_text = initial.get("assoc") or ""
            session.cdp.eval("document.getElementById('btn-portable-assoc-register').click(); true")
            wait_until(
                session,
                "document.getElementById('portable-assoc-status').textContent.includes('已注册 .agentpassport') && "
                "document.getElementById('portable-assoc-status').textContent.includes('--open')",
                15,
                "界面注册 .agentpassport 文件关联",
            )
            reg_obs = session.cdp.eval("document.getElementById('portable-assoc-status').textContent")
            session.cdp.eval("document.getElementById('btn-portable-assoc-unregister').click(); true")
            wait_until(
                session,
                "document.getElementById('portable-assoc-status').textContent === " + json.dumps(initial_assoc_text),
                20,
                "界面恢复/移除 .agentpassport 文件关联",
            )
            after = fa.query_file_association()
            checks["fixture_file_association_ui_roundtrip"] = (
                "--open" in reg_obs
                and "已注册" in reg_obs
                and after.get("registered") == assoc_before.get("registered")
                and after.get("command") == assoc_before.get("command")
            )
            evidence["views"]["file_association"] = {
                "registered_status": reg_obs,
                "after": {k: after.get(k) for k in ("registered", "extension_default", "command")},
            }
        else:
            checks["fixture_file_association_ui_roundtrip"] = True
        errors = session.cdp.eval("window.__atErrors || []")
        checks["fixture_no_console_errors"] = not errors
        evidence["views"]["fixture_errors"] = errors
    finally:
        if browser is not None:
            browser.close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    # Part B: real Phase 24 database copy, read-only preview via Chrome
    real_source = ROOT / "dist" / "phase24" / "agenttransfer-phase24.db"
    if real_source.is_file():
        real_copy = ui_dir / "real-phase24.db"
        shutil.copyfile(real_source, real_copy)
        real_runtime = ui_dir / "real-runtime"
        try:
            real_httpd, real_api, _state = host.create_server(
                0, real_runtime, StubDialogs(), data_db=real_copy, source_paths={}
            )
            real_thread = threading.Thread(target=real_httpd.serve_forever, daemon=True)
            real_thread.start()
            real_base = f"http://127.0.0.1:{real_api.port}"
            real_browser = BrowserSession(browser_exe, ui_dir / "chrome-profile-real", real_base + "/")
            session = real_browser
            wait_until(
                session,
                "!!document.querySelector('.nav-btn[data-page=\"migration\"]') && "
                "!!document.getElementById('portable-project') && "
                "document.querySelectorAll('#home-stats .stat-card').length > 0",
                20,
                "真实库控制台加载",
            )
            session.cdp.eval("document.querySelector('.nav-btn[data-page=\"migration\"]').click(); true")
            wait_until(
                session,
                """
                (() => {
                  const proj = document.getElementById('portable-project');
                  const sessions = document.querySelectorAll('#portable-sessions input[data-portable-session]');
                  const note = document.getElementById('portable-project-note').textContent;
                  return !!(proj && proj.options.length >= 1 && proj.value !== '' &&
                    sessions.length >= 1 && note.includes('Python') &&
                    !document.getElementById('btn-portable-preview').disabled);
                })()
                """,
                30,
                "真实库加载交接包项目与会话",
            )
            real_init = session.cdp.eval(
                """
                (() => ({
                  projectName: document.getElementById('portable-project').selectedOptions[0].textContent,
                  source: document.getElementById('portable-source').value,
                  scope: document.getElementById('portable-scope').value,
                  summary: document.getElementById('portable-session-summary').textContent,
                  note: document.getElementById('portable-project-note').textContent,
                  selected: [...document.querySelectorAll('#portable-sessions input[data-portable-session]')].filter(cb => cb.checked).length,
                }))()
                """
            )
            session.cdp.eval(set_value_js("portable-check-commands", ""))
            session.cdp.eval("document.getElementById('btn-portable-preview').click(); true")
            wait_until(
                session,
                """
                (() => {
                  const card = document.getElementById('portable-preview');
                  const text = document.getElementById('portable-preview-content').textContent;
                  return !!(card && !card.classList.contains('hidden') &&
                    text.includes('上下文包') && text.includes('Python') &&
                    text.includes('AgentTransfer') && text.includes('通用验收配置（7 项）') &&
                    text.includes('开发记忆'));
                })()
                """,
                30,
                "真实库交接包预览",
            )
            real_preview = session.cdp.eval(
                "({text: document.getElementById('portable-preview-content').textContent, note: document.getElementById('portable-project-note').textContent})"
            )
            real_errors = session.cdp.eval("window.__atErrors || []")
            checks["real_data_preview_readonly"] = (
                "AgentTransfer" in real_init["projectName"]
                and "Python" in real_init["note"]
                and "开发记忆" in real_preview["text"]
                and ("统一数据库" in real_preview["text"] or "只读取" in real_preview["text"])
            ) and not real_errors
            evidence["views"]["real_initial"] = real_init
            evidence["views"]["real_preview"] = real_preview
            evidence["views"]["real_errors"] = real_errors
            session.cdp.screenshot(shots_dir / "04-real-portable-preview.png")
            evidence["screenshots"].append(str(shots_dir / "04-real-portable-preview.png"))
        except Exception as exc:  # noqa: BLE001
            checks["real_data_preview_readonly"] = False
            evidence["views"]["real_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if real_browser is not None:
                real_browser.close()
            if real_httpd is not None:
                real_httpd.shutdown()
                real_httpd.server_close()
    else:
        checks["real_data_preview_readonly"] = False
        evidence["views"]["real_error"] = "missing dist/phase24/agenttransfer-phase24.db"

    # Ensure registry restored even if UI test failed midway.
    if os.name == "nt":
        try:
            current = fa.query_file_association()
            if current.get("registered") != assoc_before.get("registered") or current.get("command") != assoc_before.get("command"):
                fa.perform("unregister", runtime=ui_dir / "assoc-runtime")
                fa.perform("unregister", runtime=fixture_runtime)
        except Exception:
            pass
    # Clean non-git temp fixture used for prebuilt package.
    try:
        if node_parent.exists():
            force_rmtree(node_parent)
    except OSError:
        pass

    passed = sum(1 for value in checks.values() if value)
    total = len(checks)
    evidence["checks"] = checks
    evidence["passed"] = passed
    evidence["total"] = total
    evidence["ok"] = passed == total
    evidence["generated_at"] = uc.now_iso()
    evidence_path = out_dir / "ui-acceptance.json"
    evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": passed, "total": total, "failed": [k for k, v in checks.items() if not v], "evidence": str(evidence_path)}, ensure_ascii=False))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
