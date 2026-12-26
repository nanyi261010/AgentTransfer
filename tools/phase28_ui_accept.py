"""Phase 28 Chrome acceptance for the new-user first-connection guide.

Uses real host + SQLite + fixture project with an existing user-owned
.trae/hooks.json. Verifies:
- seven-step guide loads from real detection data
- preview never writes
- confirm connect merges managed entries, preserves user hook, backs up config,
  and writes the uninstall hooks manifest
- disconnect removes only managed entries and preserves user hook
- captures real tutorial screenshots.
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
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def main() -> int:
    out_dir = ROOT / "dist" / "phase28"
    ui_dir = out_dir / "ui-accept"
    assets_dir = ROOT / "docs" / "assets" / "phase28"
    for path in (ui_dir,):
        if path.exists():
            exp.force_rmtree(path)
    ui_dir.mkdir(parents=True, exist_ok=True)
    assets_dir.mkdir(parents=True, exist_ok=True)

    repo, _clone = p25t.python_fixture(ui_dir / "fixture-root", dirty=False)
    fixture_db = ui_dir / "fixture.db"
    p25t.seed_project(
        fixture_db,
        repo,
        source="codex",
        sid="p28-guide",
        text="首次连接引导验收夹具：保留原有 Hooks 条目并只新增 AgentTransfer 管理条目。",
    )
    runtime = ui_dir / "runtime"
    hook_db = ui_dir / "trae-hooks.db"
    hooks_config = repo / ".trae" / "hooks.json"
    hooks_config.parent.mkdir(parents=True, exist_ok=True)
    user_hook = {
        "version": 1,
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": "echo user-owned-hook", "timeout": 5}
                    ]
                }
            ]
        },
    }
    hooks_config.write_text(json.dumps(user_hook, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    before_bytes = hooks_config.read_bytes()

    checks: dict[str, bool] = {}
    evidence: dict = {"phase": 28, "generated_at": uc.now_iso(), "fixture_repo": str(repo), "hook_db": str(hook_db)}
    httpd = None
    browser = None
    try:
        httpd, api, _state = host.create_server(
            0,
            runtime,
            StubDialogs(),
            data_db=fixture_db,
            source_paths={"trae_db": str(hook_db)},
        )
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        browser = BrowserSession(find_browser(), ui_dir / "chrome-profile", f"http://127.0.0.1:{api.port}/")
        wait_until(
            browser,
            "document.querySelectorAll('.guide-step').length === 7 && "
            "document.querySelectorAll('#guide-project-select option').length >= 1 && "
            "!document.getElementById('guide-project-select').disabled",
            30,
            "首次连接引导七步加载与项目列表",
        )
        guide_before = browser.cdp.eval(
            """
            (() => ({
              badge: document.getElementById('first-connect-badge').textContent,
              steps: Array.from(document.querySelectorAll('.guide-step')).map(el => el.innerText.replace(/\\n+/g, ' ')),
              options: Array.from(document.querySelectorAll('#guide-project-select option')).map(o => ({value: o.value, text: o.textContent})),
              selectValue: document.getElementById('guide-project-select').value,
            }))()
            """
        )
        checks["guide_panel_loaded_real_detection"] = (
            len(guide_before["steps"]) == 7
            and "检测 TRAE 安装与版本" in guide_before["steps"][0]
            and "已完成" in guide_before["badge"]
            and bool(guide_before["options"])
        )
        browser.cdp.eval("document.getElementById('first-connect-card').open = false; true")
        browser.cdp.screenshot(assets_dir / "02-home-overview.png")
        browser.cdp.screenshot(out_dir / "home-overview.png")
        browser.cdp.eval("document.getElementById('first-connect-card').open = true; true")

        # Preview: no disk write
        browser.cdp.eval("document.getElementById('btn-guide-preview').click(); true")
        wait_until(
            browser,
            "document.getElementById('guide-result').innerText.includes('预览（未写入）') && "
            "document.getElementById('guide-result').innerText.includes('hooks.json')",
            25,
            "预览 Hooks 配置",
        )
        preview_text = browser.cdp.eval("document.getElementById('guide-result').innerText")
        after_preview_bytes = hooks_config.read_bytes()
        backup_files_preview = [p.name for p in (repo / ".trae").iterdir() if p.name != "hooks.json"]
        checks["preview_does_not_write"] = (
            "预览（未写入）" in preview_text
            and after_preview_bytes == before_bytes
            and not backup_files_preview
            and not (runtime / "uninstall-hooks.json").exists()
        )

        # Confirm connect: merge managed entries, preserve user hook, backup, manifest
        browser.cdp.eval("document.getElementById('btn-guide-connect').click(); true")
        wait_until(
            browser,
            "document.getElementById('guide-result').innerText.includes('已连接') && "
            "document.getElementById('guide-connected').innerText.includes(" + json.dumps(repo.name) + ") && "
            "!!document.querySelector('#guide-connected [data-guide-disconnect]')",
            30,
            "确认连接并显示已接入项目",
        )
        browser.cdp.screenshot(assets_dir / "01-first-connect-guide.png")
        browser.cdp.screenshot(out_dir / "first-connect-guide.png")
        connected_text = browser.cdp.eval("document.getElementById('guide-result').innerText + '\\n' + document.getElementById('guide-connected').innerText")
        config_text = hooks_config.read_text(encoding="utf-8")
        backup_files = [p.name for p in (repo / ".trae").iterdir() if p.name != "hooks.json"]
        manifest_path = runtime / "uninstall-hooks.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        checks["connect_merges_preserves_and_backups"] = (
            "已连接" in connected_text
            and "user-owned-hook" in config_text
            and config_text.count("--managed-by-agenttransfer") >= 3
            and bool(backup_files)
            and any(str(Path(item.get("root_path", "")).resolve()) == str(repo.resolve()) for item in manifest.get("projects", []))
        )

        # Disconnect: remove managed entries, preserve user hook and clear manifest
        browser.cdp.eval("document.querySelector('[data-guide-disconnect]').click(); true")
        wait_until(
            browser,
            "document.getElementById('guide-result').innerText.includes('已断开连接') && "
            "!document.getElementById('guide-connected').innerText.trim()",
            25,
            "断开连接并清空已接入列表",
        )
        after_disconnect = hooks_config.read_text(encoding="utf-8")
        manifest_after = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        result_after = browser.cdp.eval("document.getElementById('guide-result').innerText")
        checks["disconnect_removes_only_managed_entries"] = (
            "已断开连接" in result_after
            and "user-owned-hook" in after_disconnect
            and "--managed-by-agenttransfer" not in after_disconnect
            and manifest_after.get("projects") == []
        )

        errors = browser.cdp.eval("window.__atErrors || []")
        layout = browser.cdp.eval(
            "({widthOk: document.documentElement.scrollWidth <= window.innerWidth + 1, "
            "stepCount: document.querySelectorAll('.guide-step').length})"
        )
        checks["no_console_errors_and_layout_ok"] = (
            not errors and layout.get("widthOk") is True and layout.get("stepCount") == 7
        )
        evidence.update(
            {
                "guide_before": guide_before,
                "preview_text": preview_text,
                "preview_backup_files": backup_files_preview,
                "connected_text": connected_text,
                "connect_backup_files": backup_files,
                "uninstall_manifest": manifest,
                "disconnect_config": after_disconnect,
                "disconnect_result": result_after,
                "console_errors": errors,
                "layout": layout,
                "screenshots": [
                    str(assets_dir / "01-first-connect-guide.png"),
                    str(out_dir / "first-connect-guide.png"),
                ],
            }
        )
    finally:
        if browser is not None:
            browser.close()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    passed = sum(1 for v in checks.values() if v)
    result = {
        "schema_version": "agenttransfer.phase28-ui.v1",
        "phase": 28,
        "generated_at": uc.now_iso(),
        "ok": passed == len(checks) and bool(checks),
        "passed": passed,
        "total": len(checks),
        "checks": [{"id": k, "ok": bool(v)} for k, v in checks.items()],
        "evidence": evidence,
    }
    exp.write_text(out_dir / "ui-acceptance.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    lines = [f"[{'PASS' if v else 'FAIL'}] {k}" for k, v in checks.items()]
    lines.append(f"\nPhase 28 first-connect UI acceptance: {passed}/{len(checks)} passed")
    exp.write_text(out_dir / "ui-accept.log", "\n".join(lines) + "\n")
    for line in lines:
        print(line, flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
