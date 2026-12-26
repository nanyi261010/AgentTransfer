"""Phase 26 UI acceptance: reliability & security hardening through Chrome.

Drives the real desktop-host console (HTML/CSS/JS + local HTTP API) against a
controlled SQLite fixture and real Git repository:

- settings page reliability card loads real database health / backup / redaction
  status; database integrity check and online database backup buttons work
- manual config backup is idempotent (unchanged config reuses existing backup);
  settings change triggers auto backup (reused when config unchanged, new when
  config differs); rollback restores settings and refreshes visible form state
- interrupted operation with dead PID, stale staging and stale lock is marked
  interrupted, quarantined and cleaned by the UI recovery action without
  touching an existing target directory
- redaction preview replaces API key/password/Authorization/URL credentials
  while keeping the input untouched and the local DB raw record unchanged
- export modal defaults to redacted copy: redacted export removes secrets and
  raw export keeps them; local DB raw messages remain unchanged
- portable package preview/create default to redacted copy: package contains
  placeholders, never raw secrets, and records redaction metadata
- no console errors and settings/migration pages stay within viewport width.

Evidence: dist/phase26/ui-acceptance.json + screenshots + ui-accept.log
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import reliability as rel  # noqa: E402
import test_phase25_portable as p25t  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402


SECRETS = (
    "sk-ui-PROJSECRET1234567890abcdef",
    "UiSecretPass9876",
    "uibearertoken1234567890abcdef",
    "UiDbPass123456",
)

SESSION_TEXT = (
    "部署说明：\n"
    f"OPENAI_API_KEY={SECRETS[0]}\n"
    f"password={SECRETS[1]}\n"
    f"Authorization: Bearer {SECRETS[2]}\n"
    f"数据库=https://admin:{SECRETS[3]}@db.example.test/app\n"
    "普通中文说明保留。"
)


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, 0o700)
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


def wait_file_json(path: Path, timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("sessions"):
                    return data
            except (OSError, ValueError) as exc:
                last = str(exc)
        time.sleep(0.1)
    raise TimeoutError(f"等待导出文件超时：{path}（{last!r}）")


def raw_message_text(db: Path, sid: str) -> str:
    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT content FROM messages WHERE session_id=? ORDER BY seq", (sid,)
        ).fetchall()
    finally:
        con.close()
    return "\n".join(str(row[0] or "") for row in rows)


def main() -> int:
    out_dir = ROOT / "dist" / "phase26"
    ui_dir = out_dir / "ui-check"
    shots_dir = ui_dir / "screenshots"
    if ui_dir.exists():
        force_rmtree(ui_dir)
    shots_dir.mkdir(parents=True, exist_ok=True)

    py_repo, _clone = p25t.python_fixture(ui_dir / "fixture-root", dirty=True)
    fixture_db = ui_dir / "fixture.db"
    seeded = p25t.seed_project(
        fixture_db,
        py_repo,
        source="codex",
        sid="ui-p26-session",
        text=SESSION_TEXT,
        title="界面验收：可靠性与敏感信息脱敏会话",
    )
    project_id = seeded["project"]["id"]
    session_id = seeded["session"]["id"]
    fixture_runtime = ui_dir / "fixture-runtime"

    browser_exe = find_browser()
    checks: dict[str, bool] = {}
    evidence: dict = {
        "phase": 26,
        "generated_at": uc.now_iso(),
        "fixture": {
            "db": str(fixture_db),
            "project_id": project_id,
            "repo": str(py_repo),
            "session_id": session_id,
            "runtime": str(fixture_runtime),
        },
        "screenshots": [],
        "views": {},
    }
    httpd = None
    browser = None
    try:
        httpd, api, _state = host.create_server(
            0, fixture_runtime, StubDialogs(), data_db=fixture_db, source_paths={}
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{api.port}"
        browser = BrowserSession(browser_exe, ui_dir / "chrome-profile", base + "/")
        session = browser
        wait_until(
            session,
            "!!document.querySelector('.nav-btn[data-page=\"settings\"]') && "
            "document.querySelectorAll('#home-stats .stat-card').length > 0",
            20,
            "控制台主页加载",
        )

        # ------------------------------------------------------------------
        # 1. Settings reliability card status
        # ------------------------------------------------------------------
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"settings\"]').click(); true")
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-settings');
              const summary = document.getElementById('reliability-summary');
              const list = document.getElementById('config-backups-list');
              if (!page || !page.classList.contains('active') || !summary || !list) return false;
              const text = summary.innerText;
              return text.includes('完整可用') && text.includes('脱敏副本') &&
                text.includes('导出默认脱敏') && !text.includes('正在读取可靠性状态');
            })()
            """,
            30,
            "设置页可靠性卡片加载真实状态",
        )
        initial = session.cdp.eval(
            """
            (() => ({
              summary: document.getElementById('reliability-summary').innerText,
              configList: document.getElementById('config-backups-list').innerText,
              buttons: ['btn-reliability-refresh','btn-reliability-integrity','btn-reliability-db-backup',
                'btn-reliability-config-backup','btn-reliability-recover','btn-reliability-redaction']
                .map(id => { const el = document.getElementById(id); return !!(el && !el.disabled); }),
              widthOk: document.documentElement.scrollWidth <= window.innerWidth + 1,
              redactionInputInitial: document.getElementById('reliability-redaction-input').value,
            }))()
            """
        )
        evidence["views"]["initial_reliability"] = initial
        checks["settings_reliability_card_status"] = (
            "完整可用" in initial["summary"]
            and "导出默认脱敏" in initial["summary"]
            and "脱敏副本" in initial["summary"]
            and "规则" in initial["summary"]
            and "尚无配置备份" in initial["configList"]
            and all(initial["buttons"])
            and initial["widthOk"]
            and initial["redactionInputInitial"] == ""
        )
        shot = shots_dir / "01-settings-reliability-initial.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        # ------------------------------------------------------------------
        # 2. DB integrity check + online DB backup
        # ------------------------------------------------------------------
        session.cdp.eval("document.getElementById('btn-reliability-integrity').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('数据库完整性检查') && "
            "document.getElementById('reliability-result').innerText.includes('完整可用')",
            20,
            "数据库完整性检查结果",
        )
        integrity_text = session.cdp.eval("document.getElementById('reliability-result').innerText")
        evidence["views"]["integrity_result"] = integrity_text

        session.cdp.eval("document.getElementById('btn-reliability-db-backup').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('数据库备份已创建') && "
            "document.getElementById('reliability-result').innerText.includes('SHA-256')",
            30,
            "数据库备份结果",
        )
        backup_obs = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              path: (document.querySelector('#reliability-result code.mono') || {}).textContent || '',
              summary: document.getElementById('reliability-summary').innerText,
            }))()
            """
        )
        backup_path = Path(backup_obs["path"].strip())
        backup_ok = (
            backup_path.is_file()
            and fixture_runtime.resolve() in backup_path.resolve().parents
            and "SHA-256" in backup_obs["result"]
        )
        wait_until(
            session,
            "!document.getElementById('reliability-summary').innerText.includes('尚无备份')",
            20,
            "数据库备份状态刷新",
        )
        evidence["views"]["db_backup"] = {
            **backup_obs,
            "backup_exists": backup_path.is_file(),
            "summary_after": session.cdp.eval("document.getElementById('reliability-summary').innerText"),
        }
        checks["db_integrity_and_backup_ui"] = (
            "状态 完整可用" in integrity_text
            and "schema v2" in integrity_text
            and "完整性 ok" in integrity_text
            and backup_ok
        )
        shot = shots_dir / "02-settings-db-backup.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        # ------------------------------------------------------------------
        # 3. Config backup idempotency, auto backup, rollback via UI
        # ------------------------------------------------------------------
        baseline_cfg = None
        session.cdp.eval("document.getElementById('btn-reliability-config-backup').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('配置备份已创建')",
            20,
            "手动配置备份创建",
        )
        cfg_first = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              id: ((document.querySelector('#reliability-result code.mono') || {}).textContent || '').trim(),
              rows: document.querySelectorAll('#config-backups-list .row-item').length,
            }))()
            """
        )
        baseline_cfg = cfg_first["id"]
        session.cdp.eval("document.getElementById('btn-reliability-config-backup').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('配置未变化，已复用现有备份') && "
            "document.getElementById('reliability-result').innerText.includes(" + json.dumps(baseline_cfg) + ")",
            20,
            "重复配置备份复用",
        )
        cfg_second = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              id: ((document.querySelector('#reliability-result code.mono') || {}).textContent || '').trim(),
              rows: document.querySelectorAll('#config-backups-list .row-item').length,
              hasRollbackButton: !!document.querySelector('#config-backups-list button[data-config-rollback]'),
            }))()
            """
        )
        # First settings change: current state equals baseline so auto backup is reused
        session.cdp.eval(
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
            session,
            "document.getElementById('settings-save-result').textContent.includes('已保存')",
            20,
            "保存采集设置第一次变更",
        )
        session.cdp.eval("document.getElementById('btn-reliability-refresh').click(); true")
        wait_until(
            session,
            "document.querySelectorAll('#config-backups-list .row-item').length >= 1 && "
            "!document.getElementById('reliability-summary').innerText.includes('正在读取可靠性状态')",
            20,
            "刷新配置备份列表",
        )
        rows_after_first_change = session.cdp.eval(
            "document.querySelectorAll('#config-backups-list .row-item').length"
        )
        db_after_first_change = us.get_capture_settings(fixture_db)

        # Second settings change: auto backup must capture the previous changed state
        session.cdp.eval(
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
            session,
            "document.getElementById('settings-save-result').textContent.includes('已保存') && "
            "document.getElementById('setting-save-tool-results').checked === true",
            20,
            "保存采集设置第二次变更",
        )
        session.cdp.eval("document.getElementById('btn-reliability-refresh').click(); true")
        wait_until(
            session,
            "document.querySelectorAll('#config-backups-list .row-item').length >= 2 && "
            "document.getElementById('config-backups-list').innerText.includes('自动')",
            20,
            "自动配置备份出现在列表",
        )
        cfg_list_before_rollback = session.cdp.eval(
            """
            (() => ({
              rows: document.querySelectorAll('#config-backups-list .row-item').length,
              text: document.getElementById('config-backups-list').innerText,
            }))()
            """
        )
        # Rollback baseline via the button rendered in the list
        session.cdp.eval(
            "(() => { const b = Array.from(document.querySelectorAll('#config-backups-list button[data-config-rollback]'))"
            ".find(x => x.dataset.configRollback === " + json.dumps(baseline_cfg) + ");"
            " if (!b) return false; b.click(); return true; })()"
        )
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('配置回滚完成') && "
            "document.getElementById('reliability-result').innerText.includes('已恢复并复核通过')",
            25,
            "配置回滚结果",
        )
        wait_until(
            session,
            "document.getElementById('setting-save-tool-args').checked === false && "
            "document.getElementById('setting-save-tool-results').checked === false",
            20,
            "回滚后设置表单同步恢复",
        )
        rollback_obs = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              toolArgs: document.getElementById('setting-save-tool-args').checked,
              toolResults: document.getElementById('setting-save-tool-results').checked,
              rows: document.querySelectorAll('#config-backups-list .row-item').length,
              listText: document.getElementById('config-backups-list').innerText,
            }))()
            """
        )
        db_after_rollback = us.get_capture_settings(fixture_db)
        evidence["views"]["config_backup_rollback"] = {
            "baseline": cfg_first,
            "reuse_result": cfg_second,
            "rows_after_first_change": rows_after_first_change,
            "db_after_first_change": {
                "save_tool_arguments": db_after_first_change.get("save_tool_arguments"),
                "save_tool_results": db_after_first_change.get("save_tool_results"),
            },
            "list_before_rollback": cfg_list_before_rollback,
            "rollback": rollback_obs,
            "db_after_rollback": {
                "save_tool_arguments": db_after_rollback.get("save_tool_arguments"),
                "save_tool_results": db_after_rollback.get("save_tool_results"),
            },
        }
        checks["config_backup_reuse_auto_and_rollback_ui"] = (
            "配置备份已创建" in cfg_first["result"]
            and baseline_cfg.startswith("cfg_")
            and cfg_first["rows"] >= 1
            and "配置未变化，已复用现有备份" in cfg_second["result"]
            and cfg_second["id"] == baseline_cfg
            and cfg_second["rows"] == cfg_first["rows"]
            and cfg_second["hasRollbackButton"]
            and rows_after_first_change == cfg_first["rows"]
            and db_after_first_change.get("save_tool_arguments") is True
            and db_after_first_change.get("save_tool_results") is False
            and cfg_list_before_rollback["rows"] > cfg_first["rows"]
            and "自动" in cfg_list_before_rollback["text"]
            and "已恢复并复核通过" in rollback_obs["result"]
            and "回滚前自动备份" in rollback_obs["result"]
            and rollback_obs["toolArgs"] is False
            and rollback_obs["toolResults"] is False
            and db_after_rollback.get("save_tool_arguments") is False
            and db_after_rollback.get("save_tool_results") is False
        )
        shot = shots_dir / "03-settings-config-rollback.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        # ------------------------------------------------------------------
        # 4. Interrupted operation recovery via UI
        # ------------------------------------------------------------------
        recovery_target = fixture_runtime / "restores" / "ui-recovery-target"
        recovery_target.mkdir(parents=True, exist_ok=True)
        keep_file = recovery_target / "keep.txt"
        keep_file.write_text("已完成的接手工作，不得被中断恢复覆盖\n", encoding="utf-8")
        keep_before = keep_file.read_text(encoding="utf-8")
        stale_staging = fixture_runtime / "restores" / ".staging-ui-interrupted"
        stale_staging.mkdir(parents=True, exist_ok=True)
        (stale_staging / "partial.txt").write_text("未完成暂存内容\n", encoding="utf-8")
        op_path = rel.start_operation(
            fixture_runtime,
            "portable_restore",
            target=str(recovery_target),
            staging=str(stale_staging),
            meta={"ui_test": True, "package_id": "pkg_ui_interrupted"},
        )
        op_payload = json.loads(op_path.read_text(encoding="utf-8"))
        op_payload["pid"] = 999999
        op_path.write_text(json.dumps(op_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        lock_path = fixture_runtime / "locks" / "portable-restore.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(
            json.dumps(
                {
                    "schema_version": rel.RELIABILITY_SCHEMA,
                    "name": "portable-restore",
                    "token": "ui-stale-lock",
                    "pid": 999999,
                    "thread": 0,
                    "acquired_at": rel.now_iso(),
                    "metadata": {"ui_test": True},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        session.cdp.eval("document.getElementById('btn-reliability-recover').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('中断操作恢复检查完成') && "
            "document.getElementById('reliability-result').innerText.includes('发现并标记中断 1 个')",
            25,
            "中断操作恢复检查结果",
        )
        recover_obs = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              summary: document.getElementById('reliability-summary').innerText,
            }))()
            """
        )
        op_id = op_payload["operation_id"]
        quarantine = fixture_runtime / "recovery-quarantine" / op_id / ".staging-ui-interrupted"
        recovery_reports = sorted((fixture_runtime / "recovery").glob("recovery-*.json"), key=lambda p: p.stat().st_mtime)
        recovery_doc = json.loads(recovery_reports[-1].read_text(encoding="utf-8")) if recovery_reports else {}
        quarantined_entries = recovery_doc.get("quarantined") or []
        evidence["views"]["interrupted_recovery"] = {
            "operation_id": op_id,
            "result": recover_obs,
            "target_keep_unchanged": keep_file.is_file() and keep_file.read_text(encoding="utf-8") == keep_before,
            "staging_left": stale_staging.exists(),
            "quarantine_exists": (quarantine / "partial.txt").is_file(),
            "stale_lock_exists": lock_path.exists(),
            "report_path": str(recovery_reports[-1]) if recovery_reports else None,
            "report_quarantined": quarantined_entries,
        }
        checks["interrupted_recovery_ui"] = (
            "发现并标记中断 1 个" in recover_obs["result"]
            and "隔离未完成暂存 1 个" in recover_obs["result"]
            and "清理过期锁 1 个" in recover_obs["result"]
            and not stale_staging.exists()
            and not lock_path.exists()
            and (quarantine / "partial.txt").is_file()
            and keep_file.is_file()
            and keep_file.read_text(encoding="utf-8") == keep_before
            and any(item.get("operation_id") == op_id for item in quarantined_entries)
            and bool(recovery_reports)
        )
        shot = shots_dir / "04-settings-interrupted-recovery.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        # ------------------------------------------------------------------
        # 5. Redaction rules preview via UI; input and local DB raw untouched
        # ------------------------------------------------------------------
        preview_sample = (
            "调试日志：\n"
            f"OPENAI_API_KEY={SECRETS[0]}\n"
            f"password={SECRETS[1]}\n"
            f"Authorization: Bearer {SECRETS[2]}\n"
            f"数据库=https://admin:{SECRETS[3]}@db.example.test/app\n"
            "普通中文说明保留。"
        )
        session.cdp.eval(set_value_js("reliability-redaction-input", preview_sample))
        session.cdp.eval("document.getElementById('btn-reliability-redaction').click(); true")
        wait_until(
            session,
            "document.getElementById('reliability-result').innerText.includes('脱敏预览') && "
            "document.getElementById('reliability-result').innerText.includes('普通中文说明保留')",
            20,
            "脱敏规则测试预览",
        )
        redaction_obs = session.cdp.eval(
            """
            (() => ({
              result: document.getElementById('reliability-result').innerText,
              html: document.getElementById('reliability-result').innerHTML,
              inputValue: document.getElementById('reliability-redaction-input').value,
              pills: Array.from(document.querySelectorAll('#reliability-result .pill')).map(p => p.textContent),
            }))()
            """
        )
        local_raw_after_preview = raw_message_text(fixture_db, session_id)
        evidence["views"]["redaction_preview"] = {
            "result_text": redaction_obs["result"],
            "pills": redaction_obs["pills"],
            "input_unchanged": redaction_obs["inputValue"] == preview_sample,
            "raw_secret_in_result": any(secret in redaction_obs["result"] for secret in SECRETS),
            "local_raw_unchanged": all(secret in local_raw_after_preview for secret in SECRETS),
        }
        checks["redaction_preview_ui"] = (
            "脱敏预览（仅本地显示）" in redaction_obs["result"]
            and "[REDACTED:" in redaction_obs["result"]
            and "普通中文说明保留" in redaction_obs["result"]
            and not any(secret in redaction_obs["result"] for secret in SECRETS)
            and not any(secret in redaction_obs["html"] for secret in SECRETS)
            and redaction_obs["inputValue"] == preview_sample
            and len(redaction_obs["pills"]) >= 3
            and all(secret in local_raw_after_preview for secret in SECRETS)
        )
        shot = shots_dir / "05-settings-redaction-preview.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        # ------------------------------------------------------------------
        # 6. Export modal default redacted + raw via UI; local raw preserved
        # ------------------------------------------------------------------
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"sessions\"]').click(); true")
        wait_until(
            session,
            "document.querySelectorAll('#session-list .session-row').length >= 1 && "
            "!!document.querySelector('#session-list input[data-select-session]')",
            20,
            "会话列表加载",
        )
        session.cdp.eval(
            """
            (() => {
              const cb = document.querySelector('#session-list input[data-select-session]');
              cb.click();
              return cb.checked;
            })()
            """
        )
        wait_until(
            session,
            "!document.getElementById('btn-export-selected').disabled",
            10,
            "会话选择按钮启用",
        )
        session.cdp.eval("document.getElementById('btn-export-selected').click(); true")
        wait_until(
            session,
            "!document.getElementById('export-modal').hidden && "
            "!!document.getElementById('export-redaction-mode')",
            10,
            "导出会话弹窗打开",
        )
        export_default = session.cdp.eval(
            """
            (() => ({
              mode: document.getElementById('export-redaction-mode').value,
              options: Array.from(document.getElementById('export-redaction-mode').options).map(o => o.value),
              summary: document.getElementById('export-modal-summary').innerText,
            }))()
            """
        )
        shot = shots_dir / "06-export-modal-redacted-default.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        redacted_path = ui_dir / "export-redacted.json"
        raw_path = ui_dir / "export-raw.json"
        session.cdp.eval(set_value_js("export-path", str(redacted_path)))
        session.cdp.eval("document.getElementById('btn-export-confirm').click(); true")
        wait_until(session, "document.getElementById('export-modal').hidden", 10, "脱敏导出提交")
        red_doc = wait_file_json(redacted_path)
        red_raw_text = redacted_path.read_text(encoding="utf-8")
        local_raw_after_export = raw_message_text(fixture_db, session_id)
        red_summary = {
            "sessions": len(red_doc.get("sessions") or []),
            "redaction": red_doc.get("redaction"),
            "warnings": red_doc.get("warnings"),
            "contains_placeholder": "[REDACTED:" in red_raw_text,
            "contains_raw_secret": any(secret in red_raw_text for secret in SECRETS),
        }

        # Re-open modal and export raw copy
        session.cdp.eval(
            """
            (() => {
              const btn = document.getElementById('btn-export-selected');
              if (btn.disabled) {
                const cb = document.querySelector('#session-list input[data-select-session]');
                if (cb && !cb.checked) cb.click();
              }
              return !btn.disabled;
            })()
            """
        )
        wait_until(session, "!document.getElementById('btn-export-selected').disabled", 10, "再次导出按钮可用")
        session.cdp.eval("document.getElementById('btn-export-selected').click(); true")
        wait_until(
            session,
            "!document.getElementById('export-modal').hidden && "
            "document.getElementById('export-redaction-mode').value === 'redacted'",
            10,
            "再次打开导出弹窗恢复默认脱敏",
        )
        session.cdp.eval(set_value_js("export-redaction-mode", "raw"))
        session.cdp.eval(set_value_js("export-path", str(raw_path)))
        session.cdp.eval("document.getElementById('btn-export-confirm').click(); true")
        wait_until(session, "document.getElementById('export-modal').hidden", 10, "原始导出提交")
        raw_doc = wait_file_json(raw_path)
        raw_text = raw_path.read_text(encoding="utf-8")
        raw_summary = {
            "sessions": len(raw_doc.get("sessions") or []),
            "redaction": raw_doc.get("redaction"),
            "warnings": raw_doc.get("warnings"),
            "contains_raw_secret": any(secret in raw_text for secret in SECRETS),
        }
        evidence["views"]["export_ui"] = {
            "default": export_default,
            "redacted": red_summary,
            "raw": raw_summary,
            "local_raw_after_exports_unchanged": all(secret in local_raw_after_export for secret in SECRETS),
        }
        checks["export_ui_default_redacted_and_raw"] = (
            export_default["mode"] == "redacted"
            and export_default["options"] == ["redacted", "raw"]
            and red_summary["sessions"] >= 1
            and isinstance(red_summary["redaction"], dict)
            and red_summary["redaction"].get("applied") is True
            and bool(red_summary["redaction"].get("counts"))
            and red_summary["contains_placeholder"] is True
            and red_summary["contains_raw_secret"] is False
            and "sensitive_information_redacted" in (red_summary["warnings"] or [])
            and red_doc["redaction"].get("mode") == "redacted"
            and raw_summary["redaction"].get("applied") is False
            and raw_summary["contains_raw_secret"] is True
            and "raw_export_contains_sensitive_information" in (raw_summary["warnings"] or [])
            and all(secret in local_raw_after_export for secret in SECRETS)
        )

        # ------------------------------------------------------------------
        # 7. Portable package preview/create default redacted via UI
        # ------------------------------------------------------------------
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"migration\"]').click(); true")
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-migration');
              const proj = document.getElementById('portable-project');
              const sessions = document.querySelectorAll('#portable-sessions input[data-portable-session]');
              const mode = document.getElementById('portable-redaction-mode');
              return !!(page && page.classList.contains('active') && proj && proj.options.length >= 1 &&
                proj.value !== '' && sessions.length >= 1 && mode &&
                !document.getElementById('btn-portable-preview').disabled);
            })()
            """,
            30,
            "交接包页面加载",
        )
        portable_default = session.cdp.eval(
            """
            (() => ({
              mode: document.getElementById('portable-redaction-mode').value,
              options: Array.from(document.getElementById('portable-redaction-mode').options).map(o => o.value),
              scope: document.getElementById('portable-scope').value,
              widthOk: document.documentElement.scrollWidth <= window.innerWidth + 1,
            }))()
            """
        )
        session.cdp.eval(set_value_js("portable-scope", "context"))
        session.cdp.eval("document.getElementById('btn-portable-preview').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-preview');
              const text = document.getElementById('portable-preview-content').innerText;
              return !!(card && !card.classList.contains('hidden') &&
                text.includes('敏感信息处理') && text.includes('对外脱敏副本') && text.includes('检测'));
            })()
            """,
            30,
            "交接包脱敏预览",
        )
        portable_preview = session.cdp.eval(
            "({text: document.getElementById('portable-preview-content').innerText, raw: document.getElementById('portable-preview-content').innerHTML})"
        )
        preview_match = re.search(r"检测\s*(\d+)\s*处", portable_preview["text"])
        preview_findings = int(preview_match.group(1)) if preview_match else 0

        session.cdp.eval("document.getElementById('btn-portable-create').click(); true")
        wait_until(
            session,
            """
            (() => {
              const card = document.getElementById('portable-create-result');
              const pill = document.getElementById('portable-create-pill');
              const inspect = document.getElementById('portable-inspect-card');
              const inspectPill = document.getElementById('portable-inspect-pill');
              const inspectText = document.getElementById('portable-inspect-content').innerText;
              return !!(card && !card.classList.contains('hidden') && pill &&
                pill.textContent.includes('已生成并通过回读校验') && inspect &&
                !inspect.classList.contains('hidden') && inspectPill &&
                inspectPill.textContent.includes('完整性校验通过') &&
                inspectText.includes('对外脱敏副本'));
            })()
            """,
            90,
            "交接包生成与回读校验",
        )
        portable_created = session.cdp.eval(
            """
            (() => ({
              createText: document.getElementById('portable-create-content').innerText,
              inspectText: document.getElementById('portable-inspect-content').innerText,
              createPill: document.getElementById('portable-create-pill').textContent,
              inspectPill: document.getElementById('portable-inspect-pill').textContent,
              paths: Array.from(document.querySelectorAll('#portable-create-content .switch-path-row code')).map(c => c.textContent.trim()),
              importPath: document.getElementById('portable-import-path').value,
            }))()
            """
        )
        package_path = Path(portable_created["paths"][0]) if portable_created["paths"] else None
        if not (package_path and package_path.is_file()):
            candidates = sorted(
                (fixture_runtime / "packages").glob("*.agentpassport"),
                key=lambda p: p.stat().st_mtime,
            )
            package_path = candidates[-1] if candidates else None
        package_obs: dict = {"package_path": str(package_path) if package_path else None}
        if package_path and package_path.is_file():
            with zipfile.ZipFile(package_path) as zf:
                names = [info.filename for info in zf.infolist() if not info.is_dir()]
                text_blobs: dict[str, str] = {}
                for name in names:
                    try:
                        text_blobs[name] = zf.read(name).decode("utf-8")
                    except UnicodeDecodeError:
                        continue
            redaction_entry = next(
                (name for name in text_blobs if name.endswith("project/redaction.json") or name == "project/redaction.json"),
                None,
            )
            redaction_doc = json.loads(text_blobs[redaction_entry]) if redaction_entry else {}
            combined = "\n".join(text_blobs.values())
            package_obs.update(
                {
                    "entry_count": len(names),
                    "redaction_entry": redaction_entry,
                    "redaction": redaction_doc,
                    "contains_placeholder": "[REDACTED:" in combined,
                    "contains_raw_secret": any(secret in combined for secret in SECRETS),
                }
            )
        create_match = re.search(r"已脱敏\s*(\d+)\s*处", portable_created["createText"])
        create_findings = int(create_match.group(1)) if create_match else 0
        evidence["views"]["portable_ui"] = {
            "default": portable_default,
            "preview_text": portable_preview["text"][:1500],
            "preview_contains_raw_secret": any(secret in portable_preview["raw"] for secret in SECRETS),
            "preview_findings": preview_findings,
            "created": portable_created,
            "package": package_obs,
        }
        checks["portable_ui_default_redacted"] = (
            portable_default["mode"] == "redacted"
            and portable_default["options"] == ["redacted", "raw"]
            and portable_default["widthOk"]
            and "对外脱敏副本" in portable_preview["text"]
            and preview_findings > 0
            and not any(secret in portable_preview["raw"] for secret in SECRETS)
            and "对外脱敏副本 · 已脱敏" in portable_created["createText"]
            and create_findings > 0
            and "完整性校验通过" in portable_created["inspectPill"]
            and "对外脱敏副本 · 已脱敏" in portable_created["inspectText"]
            and bool(package_path and package_path.is_file())
            and fixture_runtime.resolve() in package_path.resolve().parents
            and portable_created["importPath"] == str(package_path)
            and package_obs.get("contains_placeholder") is True
            and package_obs.get("contains_raw_secret") is False
            and (package_obs.get("redaction") or {}).get("mode") == "redacted"
            and (package_obs.get("redaction") or {}).get("applied") is True
            and int((package_obs.get("redaction") or {}).get("findings_count") or 0) > 0
        )
        shot = shots_dir / "07-portable-redacted-created.png"
        session.cdp.screenshot(shot)
        evidence["screenshots"].append(str(shot))

        errors = session.cdp.eval("window.__atErrors || []")
        checks["no_console_errors"] = not errors
        evidence["views"]["console_errors"] = errors
    finally:
        if browser is not None:
            browser.close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    passed = sum(1 for value in checks.values() if value)
    total = len(checks)
    result = {
        "phase": 26,
        "title": "可靠性与安全加固 UI 验收",
        "generated_at": uc.now_iso(),
        "passed": passed,
        "total": total,
        "ok": passed == total and total > 0,
        "checks": [{"id": key, "ok": bool(value)} for key, value in checks.items()],
        "evidence": evidence,
    }
    (out_dir / "ui-acceptance.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = []
    for key, value in checks.items():
        line = f"[{'PASS' if value else 'FAIL'}] {key}"
        print(line, flush=True)
        lines.append(line)
    summary = f"\nPhase 26 UI acceptance: {passed}/{total} passed"
    print(summary, flush=True)
    lines.append(summary)
    (out_dir / "ui-accept.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
