"""Phase 27 UI optimization acceptance (Chrome + real host + real SQLite):
- settings save auto-refreshes the reliability card / auto config backup list
- database backup list exposes per-backup "用此备份恢复" button
- clicking restore recovers the DB settings, syncs the visible settings form,
  keeps an automatic pre-restore backup and reports health ok.
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import phase27_experiments as exp  # noqa: E402
import test_phase25_portable as p25t  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def set_value_js(element_id: str, value: str) -> str:
    return (
        "(() => { const el = document.getElementById(" + json.dumps(element_id) + ");"
        " el.value = " + json.dumps(value) + ";"
        " el.dispatchEvent(new Event('input', {bubbles: true}));"
        " el.dispatchEvent(new Event('change', {bubbles: true})); return true; })()"
    )


def main() -> int:
    out_dir = ROOT / "dist" / "phase27"
    ui_dir = out_dir / "ui-opt"
    shots_dir = out_dir / "ui"
    if ui_dir.exists():
        exp.force_rmtree(ui_dir)
    ui_dir.mkdir(parents=True, exist_ok=True)
    shots_dir.mkdir(parents=True, exist_ok=True)

    repo, _clone = p25t.python_fixture(ui_dir / "fixture-root", dirty=False)
    fixture_db = ui_dir / "fixture.db"
    p25t.seed_project(
        fixture_db,
        repo,
        source="codex",
        sid="p27-ui-opt",
        text="界面优化验收夹具：确认设置保存自动刷新可靠性与数据库备份恢复。",
    )
    fixture_runtime = ui_dir / "fixture-runtime"

    checks: dict[str, bool] = {}
    evidence: dict = {
        "phase": 27,
        "generated_at": uc.now_iso(),
        "purpose": "验证 FR-27-01 自动刷新可靠性和 FR-27-02 数据库备份界面恢复",
    }
    httpd = None
    browser = None
    try:
        httpd, api, _state = host.create_server(
            0, fixture_runtime, StubDialogs(), data_db=fixture_db, source_paths={}
        )
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{api.port}"
        browser = BrowserSession(find_browser(), ui_dir / "chrome-profile", base_url + "/")
        wait_until(
            browser,
            "!!document.querySelector('.nav-btn[data-page=\"settings\"]') && "
            "document.querySelectorAll('#home-stats .stat-card').length > 0",
            20,
            "控制台主页加载",
        )
        browser.cdp.eval("document.querySelector('.nav-btn[data-page=\"settings\"]').click(); true")
        wait_until(
            browser,
            "document.getElementById('page-settings').classList.contains('active') && "
            "document.getElementById('reliability-summary').innerText.includes('完整可用') && "
            "!document.getElementById('reliability-summary').innerText.includes('正在读取可靠性状态')",
            30,
            "可靠性卡片加载",
        )

        # Baseline manual config backup
        browser.cdp.eval("document.getElementById('btn-reliability-config-backup').click(); true")
        wait_until(
            browser,
            "document.getElementById('reliability-result').innerText.includes('配置备份已创建') && "
            "document.querySelectorAll('#config-backups-list .row-item').length >= 1",
            20,
            "基线配置备份",
        )
        baseline_rows = browser.cdp.eval("document.querySelectorAll('#config-backups-list .row-item').length")

        # First save: state equals baseline -> auto backup reused, no manual refresh
        browser.cdp.eval(
            """
            (() => {
              const cb = document.getElementById('setting-save-tool-args');
              cb.checked = true;
              cb.dispatchEvent(new Event('change', {bubbles: true}));
              document.getElementById('btn-save-settings').click();
              return true;
            })()
            """
        )
        wait_until(
            browser,
            "document.getElementById('settings-save-result').textContent.includes('已保存') && "
            "document.getElementById('setting-save-tool-args').checked === true",
            20,
            "第一次保存设置",
        )
        rows_after_first = browser.cdp.eval("document.querySelectorAll('#config-backups-list .row-item').length")

        # Second save: auto backup captures changed state -> list must refresh WITHOUT manual refresh
        browser.cdp.eval(
            """
            (() => {
              const cb = document.getElementById('setting-save-tool-results');
              cb.checked = true;
              cb.dispatchEvent(new Event('change', {bubbles: true}));
              document.getElementById('btn-save-settings').click();
              return true;
            })()
            """
        )
        wait_until(
            browser,
            "document.getElementById('settings-save-result').textContent.includes('已保存') && "
            "document.getElementById('setting-save-tool-results').checked === true && "
            "document.querySelectorAll('#config-backups-list .row-item').length >= 2 && "
            "document.getElementById('config-backups-list').innerText.includes('自动')",
            25,
            "第二次保存后自动刷新配置备份列表（未点击刷新按钮）",
        )
        auto_refresh = browser.cdp.eval(
            """
            (() => ({
              rows: document.querySelectorAll('#config-backups-list .row-item').length,
              listText: document.getElementById('config-backups-list').innerText,
              resultText: document.getElementById('reliability-result').innerText,
              db: null,
            }))()
            """
        )
        db_true = us.get_capture_settings(fixture_db)
        auto_refresh["db"] = {
            "save_tool_arguments": db_true.get("save_tool_arguments"),
            "save_tool_results": db_true.get("save_tool_results"),
        }

        # Create a database backup while both settings are true
        browser.cdp.eval("document.getElementById('btn-reliability-db-backup').click(); true")
        wait_until(
            browser,
            "document.getElementById('reliability-result').innerText.includes('数据库备份已创建') && "
            "document.querySelectorAll('#reliability-summary button[data-db-restore]').length >= 1",
            30,
            "数据库备份创建与恢复按钮出现",
        )
        backup_obs = browser.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              backupPath: ((document.querySelector('#reliability-result code.mono') || {}).textContent || '').trim(),
              restoreButtons: Array.from(document.querySelectorAll('#reliability-summary button[data-db-restore]'))
                .map(b => b.dataset.dbRestore),
            }))()
            """
        )
        backup_path = Path(backup_obs["backupPath"])
        wait_until(
            browser,
            "document.getElementById('reliability-summary').innerText.includes('备份数量')",
            15,
            "数据库备份摘要刷新",
        )

        # Change settings back to false after backup, then restore backup via UI button
        browser.cdp.eval(
            """
            (() => {
              for (const id of ['setting-save-tool-args', 'setting-save-tool-results']) {
                const cb = document.getElementById(id);
                cb.checked = false;
                cb.dispatchEvent(new Event('change', {bubbles: true}));
              }
              document.getElementById('btn-save-settings').click();
              return true;
            })()
            """
        )
        wait_until(
            browser,
            "document.getElementById('settings-save-result').textContent.includes('已保存') && "
            "document.getElementById('setting-save-tool-args').checked === false && "
            "document.getElementById('setting-save-tool-results').checked === false",
            20,
            "恢复前把设置改回 false",
        )
        db_false = us.get_capture_settings(fixture_db)
        clicked = browser.cdp.eval(
            "(() => { const b = Array.from(document.querySelectorAll('#reliability-summary button[data-db-restore]'))"
            ".find(x => x.dataset.dbRestore === " + json.dumps(str(backup_path)) + ");"
            " if (!b) return false; b.click(); return true; })()"
        )
        wait_until(
            browser,
            "document.getElementById('reliability-result').innerText.includes('数据库已从备份恢复') && "
            "document.getElementById('reliability-result').innerText.includes('健康 ok') && "
            "document.getElementById('setting-save-tool-args').checked === true && "
            "document.getElementById('setting-save-tool-results').checked === true",
            30,
            "点击数据库备份恢复并同步表单",
        )
        restore_obs = browser.cdp.eval(
            """
            (() => {
              const details = document.querySelectorAll('#reliability-summary details');
              if (details.length) details[0].open = true;
              return {
                result: document.getElementById('reliability-result').innerText,
                monoPaths: Array.from(document.querySelectorAll('#reliability-result code.mono')).map(c => c.textContent.trim()),
                toolArgs: document.getElementById('setting-save-tool-args').checked,
                toolResults: document.getElementById('setting-save-tool-results').checked,
                backupButtons: document.querySelectorAll('#reliability-summary button[data-db-restore]').length,
                summary: document.getElementById('reliability-summary').innerText,
                widthOk: document.documentElement.scrollWidth <= window.innerWidth + 1,
              };
            })()
            """
        )
        db_restored = us.get_capture_settings(fixture_db)
        pre_path = Path(restore_obs["monoPaths"][1]) if len(restore_obs["monoPaths"]) > 1 else None
        health = us.database_health(fixture_db)
        shot = shots_dir / "p27-settings-reliability-optimized.png"
        browser.cdp.screenshot(shot)
        errors = browser.cdp.eval("window.__atErrors || []")

        evidence["auto_refresh"] = {
            "baseline_rows": baseline_rows,
            "rows_after_first_save": rows_after_first,
            "after_second_save": auto_refresh,
        }
        evidence["db_restore"] = {
            "backup": backup_obs,
            "clicked": clicked,
            "db_before_restore": {
                "save_tool_arguments": db_false.get("save_tool_arguments"),
                "save_tool_results": db_false.get("save_tool_results"),
            },
            "restore": restore_obs,
            "db_after_restore": {
                "save_tool_arguments": db_restored.get("save_tool_arguments"),
                "save_tool_results": db_restored.get("save_tool_results"),
            },
            "pre_restore_backup_path": str(pre_path) if pre_path else None,
            "pre_restore_backup_exists": bool(pre_path and pre_path.is_file()),
            "health_after_restore": {
                "status": health.get("status"),
                "integrity": health.get("integrity"),
                "schema_version": health.get("schema_version"),
            },
            "screenshot": str(shot),
            "console_errors": errors,
        }

        checks["settings_save_auto_refreshes_config_backups"] = (
            rows_after_first == baseline_rows
            and auto_refresh["rows"] > rows_after_first
            and "自动" in auto_refresh["listText"]
            and auto_refresh["db"]["save_tool_arguments"] is True
            and auto_refresh["db"]["save_tool_results"] is True
        )
        checks["database_backup_restore_button_visible"] = (
            backup_path.is_file()
            and str(backup_path) in backup_obs["restoreButtons"]
            and restore_obs["backupButtons"] >= 1
        )
        checks["database_restore_via_ui_recovers_settings"] = (
            clicked is True
            and "数据库已从备份恢复" in restore_obs["result"]
            and "健康 ok" in restore_obs["result"]
            and "恢复前快照" in restore_obs["result"]
            and db_false.get("save_tool_arguments") is False
            and db_false.get("save_tool_results") is False
            and restore_obs["toolArgs"] is True
            and restore_obs["toolResults"] is True
            and db_restored.get("save_tool_arguments") is True
            and db_restored.get("save_tool_results") is True
            and bool(pre_path and pre_path.is_file())
            and health.get("status") == "ok"
            and health.get("integrity") == "ok"
        )
        checks["no_console_errors_and_layout_ok"] = (
            not errors and restore_obs["widthOk"] is True
        )
    finally:
        if browser is not None:
            browser.close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    passed = sum(1 for v in checks.values() if v)
    total = len(checks)
    result = {
        "schema_version": "agenttransfer.phase27-ui-opt.v1",
        "phase": 27,
        "generated_at": uc.now_iso(),
        "passed": passed,
        "total": total,
        "ok": passed == total and total > 0,
        "checks": [{"id": k, "ok": bool(v)} for k, v in checks.items()],
        "evidence": evidence,
    }
    exp.write_text(out_dir / "ui-opt-acceptance.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    lines = [f"[{'PASS' if v else 'FAIL'}] {k}" for k, v in checks.items()]
    lines.append(f"\nPhase 27 UI optimization acceptance: {passed}/{total} passed")
    exp.write_text(out_dir / "ui-opt-accept.log", "\n".join(lines) + "\n")
    for line in lines:
        print(line, flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
