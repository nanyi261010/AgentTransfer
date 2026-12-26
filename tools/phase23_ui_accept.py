"""Phase 23 Chrome UI acceptance for development memory and evidence management.

Usage:
  python tools/phase23_ui_accept.py

Part A drives a controlled edge-case fixture database (three sources, requirement
60 -> 120 change, AI 180 suggestion rejected, unresolved issue, equal-timestamp
conflict, draft confirm/edit, evidence jump, context modes) through the real
desktop console in headless Chrome via CDP.

Part B copies the real phase23 verification database (real Codex/Claude/TRAE
data extracted by tools/phase23_verify.py) and performs a real-data UI smoke:
project memory loads, context preview estimates tokens, and an evidence jump
opens the original real session message with highlight.

All checks are persisted to dist/phase23/ui-acceptance.json with screenshots.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import dev_memory as dm  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_ui_accept import BrowserSession, find_browser, wait_until  # noqa: E402
from phase22_verify import HttpConsole  # noqa: E402


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def make_git_project(root: Path, name: str) -> Path:
    project = root / name
    (project / ".git").mkdir(parents=True, exist_ok=True)
    (project / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n\turl = https://example.invalid/memory-ui.git\n',
        encoding="utf-8",
    )
    (project / "app.py").write_text("print('memory ui fixture')\n", encoding="utf-8")
    return project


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
        "capture_method": "phase23_ui_fixture",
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


def build_fixture_db(db: Path, fixture_dir: Path) -> str:
    for candidate in (db, Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if candidate.exists():
            candidate.unlink()
    us.ensure_schema(db)
    project = make_git_project(fixture_dir, "memory-ui-fixture")
    add_fixture_session(
        db, project, source="codex", source_session_id="fx-codex-base", title="预约需求基线",
        created_at="2026-12-10T09:00:00+08:00",
        messages=[
            ("user", "请实现预约模块，默认预约时间设置为60分钟。", "2026-12-10T09:00:01+08:00"),
        ],
    )
    add_fixture_session(
        db, project, source="claude", source_session_id="fx-claude-change", title="决策与需求变更",
        created_at="2026-12-10T09:30:00+08:00",
        messages=[
            ("user", "我们决定采用方案 A，因为更简单。", "2026-12-10T09:30:01+08:00"),
            ("user", "决定改为方案 B，因为扩展性更好。", "2026-12-10T09:31:01+08:00"),
            ("user", "需求变更，改成120分钟。", "2026-12-10T10:00:01+08:00"),
            ("assistant", "建议将默认预约时间修改为180分钟。", "2026-12-10T10:00:02+08:00"),
            ("user", "拒绝180分钟的方案。", "2026-12-10T10:00:03+08:00"),
        ],
    )
    add_fixture_session(
        db, project, source="trae", source_session_id="fx-trae-issue", title="未决问题",
        created_at="2026-12-10T11:00:00+08:00",
        messages=[
            ("user", "登录接口是否需要限流？", "2026-12-10T11:00:01+08:00"),
            ("assistant", "建议将限流阈值设置为每分钟60次。", "2026-12-10T11:00:02+08:00"),
        ],
    )
    conflict_ts = "2026-12-10T12:00:00+08:00"
    add_fixture_session(
        db, project, source="codex", source_session_id="fx-codex-conf-a", title="导出格式冲突A",
        created_at=conflict_ts,
        messages=[("user", "导出格式设置为CSV。", conflict_ts)],
    )
    add_fixture_session(
        db, project, source="claude", source_session_id="fx-claude-conf-b", title="导出格式冲突B",
        created_at=conflict_ts,
        messages=[("user", "导出格式设置为JSON。", conflict_ts)],
    )
    add_fixture_session(
        db, project, source="trae", source_session_id="fx-trae-draft", title="AI 草稿建议",
        created_at="2026-12-10T13:00:00+08:00",
        messages=[
            ("assistant", "建议将导出编码设置为UTF-8。", "2026-12-10T13:00:01+08:00"),
        ],
    )
    projects = ud.list_projects(db, with_counts=True)
    for item in projects:
        if item.get("name") == "memory-ui-fixture":
            return item["id"]
    raise RuntimeError("fixture project not found")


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


def dom_tokens(session: BrowserSession) -> int:
    stats = session.cdp.eval("document.getElementById('context-stats').textContent") or ""
    match = re.search(r"([\d,]+)预计 Token", stats)
    if not match:
        raise AssertionError(f"无法读取预计 Token: {stats!r}")
    return int(match.group(1).replace(",", ""))


def switch_context_mode(session: BrowserSession, mode: str, label: str) -> dict:
    result = session.cdp.eval(
        """
        (async () => {
          const select = document.getElementById('context-mode');
          select.value = %s;
          select.dispatchEvent(new Event('change', { bubbles: true }));
          const start = Date.now();
          while (Date.now() - start < 15000) {
            const pill = document.getElementById('context-mode-pill');
            const button = document.getElementById('btn-context-preview');
            const preview = document.getElementById('context-preview-text');
            if (pill && pill.textContent.trim() === %s && button && !button.disabled &&
                preview && preview.textContent.trim().length > 30) {
              await new Promise(resolve => setTimeout(resolve, 80));
              return {
                label: pill.textContent.trim(),
                stats: document.getElementById('context-stats').textContent,
                desc: document.getElementById('context-mode-desc').textContent,
                sections: document.getElementById('context-sections').textContent,
                limitations: document.getElementById('context-limitations').textContent,
                preview: preview.textContent,
              };
            }
            await new Promise(resolve => setTimeout(resolve, 80));
          }
          return null;
        })()
        """
        % (json.dumps(mode), json.dumps(label)),
    )
    if not result:
        raise TimeoutError(f"上下文模式切换超时: {mode}")
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Phase 23 Chrome UI acceptance")
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase23" / "ui-acceptance.json"))
    parser.add_argument("--real-db", default=str(ROOT / "dist" / "phase23" / "agenttransfer-phase23.db"))
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    phase_dir = ROOT / "dist" / "phase23"
    ui_dir = phase_dir / "ui-check"
    if ui_dir.exists():
        shutil.rmtree(ui_dir, ignore_errors=True)
    ui_dir.mkdir(parents=True, exist_ok=True)
    shots_dir = ui_dir / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    fixture_db = ui_dir / "fixture.db"
    fixture_runtime = ui_dir / "fixture-runtime"
    project_id = build_fixture_db(fixture_db, ui_dir / "fixture-project")
    browser_exe = find_browser()
    checks: dict = {}
    evidence: dict = {
        "phase": 23,
        "generated_at": uc.now_iso(),
        "fixture": {"db": str(fixture_db), "project_id": project_id},
        "screenshots": [],
        "views": {},
    }

    fixture_httpd = None
    fixture_browser = None
    real_httpd = None
    real_browser = None
    try:
        # --------------------------------------------------------------
        # Part A: controlled edge-case fixture through the real console
        # --------------------------------------------------------------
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
            "!!document.querySelector('.nav-btn[data-page=\"memory\"]') && !!document.getElementById('memory-requirements') && document.querySelectorAll('#home-stats .stat-card').length > 0",
            20,
            "控制台加载",
        )
        session.cdp.eval("document.querySelector('.nav-btn[data-page=\"memory\"]').click(); true")
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-memory');
              const sel = document.getElementById('memory-project-select');
              const hint = document.getElementById('memory-extract-hint');
              return !!(page && page.classList.contains('active') && sel && sel.value !== '' &&
                hint && hint.textContent.includes('尚未提取'));
            })()
            """,
            20,
            "开发记忆页面首次加载并自动选择项目",
        )
        fixture_views_initial = session.cdp.eval(
            """
            ({
              projectValue: document.getElementById('memory-project-select').value,
              hint: document.getElementById('memory-extract-hint').textContent,
              empty: document.getElementById('memory-requirements').textContent,
              contextPill: document.getElementById('context-mode-pill').textContent,
            })
            """
        )
        evidence["views"]["fixture_initial"] = fixture_views_initial
        checks["fixture_page_loaded"] = (
            fixture_views_initial["projectValue"] == project_id
            and "尚未提取" in fixture_views_initial["hint"]
        )

        # click extract button like a user
        session.cdp.eval("document.getElementById('btn-memory-extract').click(); true")
        wait_until(
            session,
            """
            (() => {
              const button = document.getElementById('btn-memory-extract');
              const items = document.querySelectorAll('#memory-requirements .memory-item');
              const summary = document.getElementById('memory-extraction-summary');
              return !!(button && !button.disabled && items.length >= 7 && summary && !summary.hidden);
            })()
            """,
            25,
            "开发记忆提取完成",
        )
        session.cdp.screenshot(shots_dir / "01-memory-extracted.png")
        evidence["screenshots"].append(str(shots_dir / "01-memory-extracted.png"))

        extracted_obs = session.cdp.eval(
            """
            (() => {
              const items = [...document.querySelectorAll('#memory-requirements .memory-item')].map(el => ({
                id: el.dataset.memoryId,
                text: (el.querySelector('.memory-item-text') || {}).textContent || '',
                pills: [...el.querySelectorAll('.pill')].map(p => p.textContent.trim()),
                evidenceButtons: el.querySelectorAll('[data-memory-evidence-session]').length,
              }));
              const conflicts = [...document.querySelectorAll('#memory-conflicts .memory-conflict')].map(el => ({
                text: el.textContent,
                openButtons: el.querySelectorAll('[data-memory-resolve-conflict]').length,
              }));
              const decisions = [...document.querySelectorAll('#memory-decisions .timeline-item')].map(el => ({
                text: (el.querySelector('.memory-item-text') || {}).textContent || '',
                pills: [...el.querySelectorAll('.pill')].map(p => p.textContent.trim()),
              }));
              const tasks = [...document.querySelectorAll('#memory-tasks .memory-item')].map(el => el.textContent);
              return {
                items,
                conflicts,
                conflictPanelHidden: document.getElementById('memory-conflicts-panel').hidden,
                decisions,
                tasks,
                stats: document.getElementById('memory-stats').textContent,
                summary: document.getElementById('memory-extraction-summary').textContent,
              };
            })()
            """
        )
        evidence["views"]["fixture_extracted"] = extracted_obs

        def find_req(text_part: str):
            for item in extracted_obs["items"]:
                if text_part in item["text"]:
                    return item
            return None

        req60 = find_req("60分钟")
        req120 = find_req("120分钟")
        req180 = find_req("180分钟")
        issue = find_req("登录接口")
        req_utf8 = find_req("导出编码")
        checks["fixture_requirement_change_cycle"] = bool(
            req60 and req120 and req180
            and "已被替代" in req60["pills"]
            and "当前有效" in req120["pills"]
            and "已明确拒绝" in req180["pills"]
        )
        checks["fixture_unresolved_issue_present"] = bool(
            issue and "尚未决定" in issue["pills"] and "未决问题" in issue["pills"]
        )
        checks["fixture_draft_suggestion_present"] = bool(
            req_utf8 and "待确认" in req_utf8["pills"]
        )
        checks["fixture_conflict_detected_in_ui"] = (
            (not extracted_obs["conflictPanelHidden"])
            and any(
                "存在冲突" in conflict["text"] and "CSV" in conflict["text"]
                and "JSON" in conflict["text"] and conflict["openButtons"] >= 2
                for conflict in extracted_obs["conflicts"]
            )
        )
        checks["fixture_decision_timeline_present"] = any(
            "方案 B" in dec["text"] and "当前有效" in dec["pills"]
            for dec in extracted_obs["decisions"]
        ) and any(
            "方案 A" in dec["text"] and "已被替代" in dec["pills"]
            for dec in extracted_obs["decisions"]
        )
        checks["fixture_all_items_have_evidence_jump"] = all(
            item["evidenceButtons"] >= 1 for item in extracted_obs["items"]
        )

        # Resolve CSV/JSON conflict through UI by choosing CSV
        session.cdp.eval(
            """
            (() => {
              const items = [...document.querySelectorAll('#memory-conflicts .memory-conflict-item')];
              const target = items.find(el => el.textContent.includes('CSV') &&
                el.querySelector('[data-memory-resolve-conflict]'));
              if (!target) return false;
              target.querySelector('[data-memory-resolve-conflict]').click();
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const conflicts = document.getElementById('memory-conflicts');
              const csv = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出格式设置为CSV'));
              const json = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出格式设置为JSON'));
              return !!(conflicts && conflicts.textContent.includes('已处理') && csv && json &&
                csv.textContent.includes('当前有效') && json.textContent.includes('已被替代'));
            })()
            """,
            15,
            "冲突选择 CSV 后状态更新",
        )
        session.cdp.screenshot(shots_dir / "02-conflict-resolved.png")
        evidence["screenshots"].append(str(shots_dir / "02-conflict-resolved.png"))
        resolved_obs = session.cdp.eval(
            """
            ({
              conflicts: document.getElementById('memory-conflicts').textContent,
              csvText: ([...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出格式设置为CSV')) || {}).textContent || '',
              jsonText: ([...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出格式设置为JSON')) || {}).textContent || '',
            })
            """
        )
        evidence["views"]["fixture_conflict_resolved"] = resolved_obs
        checks["fixture_conflict_resolved_in_ui"] = (
            "已处理" in resolved_obs["conflicts"]
            and "当前有效" in resolved_obs["csvText"]
            and "已被替代" in resolved_obs["jsonText"]
        )

        # Context modes through UI
        compact_obs = switch_context_mode(session, "compact", "精简模式")
        compact_tokens = dom_tokens(session)
        standard_obs = switch_context_mode(session, "standard", "标准模式")
        standard_tokens = dom_tokens(session)
        archive_obs = switch_context_mode(session, "archive", "完整归档")
        archive_tokens = dom_tokens(session)
        session.cdp.screenshot(shots_dir / "03-context-archive.png")
        evidence["screenshots"].append(str(shots_dir / "03-context-archive.png"))
        evidence["views"]["fixture_context"] = {
            "compact": {"tokens": compact_tokens, "stats": compact_obs["stats"], "chars": len(compact_obs["preview"])},
            "standard": {"tokens": standard_tokens, "stats": standard_obs["stats"], "chars": len(standard_obs["preview"])},
            "archive": {"tokens": archive_tokens, "stats": archive_obs["stats"], "chars": len(archive_obs["preview"])},
            "estimation_description": archive_obs["desc"],
            "standard_limitations": standard_obs["limitations"],
        }
        checks["fixture_context_modes_ordered"] = 0 < compact_tokens < standard_tokens < archive_tokens
        checks["fixture_compact_excludes_raw_and_rejected"] = (
            "拒绝180分钟的方案" not in compact_obs["preview"]
            and "当前有效" in compact_obs["preview"]
            and "尚未决定" in compact_obs["preview"]
        )
        checks["fixture_standard_includes_recent_and_rejected"] = (
            "已明确拒绝" in standard_obs["preview"]
            and "最近对话" in standard_obs["preview"]
        )
        checks["fixture_archive_includes_full_raw"] = (
            "完整原文归档" in archive_obs["preview"]
            and "拒绝180分钟的方案" in archive_obs["preview"]
            and "需求变更，改成120分钟" in archive_obs["preview"]
        )
        checks["fixture_token_estimation_disclosed"] = (
            "本地字符估算" in archive_obs["desc"]
            and "不是模型精确 tokenizer" in archive_obs["desc"]
            and "预计 Token（估算）" in archive_obs["stats"]
        )

        # Budget trim through UI
        budget = compact_tokens + 250
        budget_obs = session.cdp.eval(
            """
            (async () => {
              document.getElementById('context-max-tokens').value = %s;
              const select = document.getElementById('context-mode');
              select.value = 'standard';
              select.dispatchEvent(new Event('change', { bubbles: true }));
              const button = document.getElementById('btn-context-preview');
              const start = Date.now();
              while (Date.now() - start < 15000) {
                const stats = document.getElementById('context-stats').textContent;
                if (!button.disabled && (stats.includes('预算内') || stats.includes('超出预算')) &&
                    document.getElementById('context-mode-pill').textContent.trim() === '标准模式' &&
                    stats.includes('已截断')) {
                  await new Promise(resolve => setTimeout(resolve, 80));
                  return {
                    stats: document.getElementById('context-stats').textContent,
                    limitations: document.getElementById('context-limitations').textContent,
                    preview: document.getElementById('context-preview-text').textContent,
                  };
                }
                await new Promise(resolve => setTimeout(resolve, 80));
              }
              return null;
            })()
            """
            % json.dumps(budget)
        )
        if not budget_obs:
            raise TimeoutError("上下文预算预览超时")
        evidence["views"]["fixture_budget"] = {
            "budget": budget,
            "stats": budget_obs["stats"],
            "limitations": budget_obs["limitations"],
            "preview_chars": len(budget_obs["preview"]),
        }
        checks["fixture_budget_trim_in_ui"] = (
            "预算内" in budget_obs["stats"]
            and "已截断" in budget_obs["stats"]
            and "预算" in budget_obs["limitations"]
        )

        # Confirm + edit draft through UI
        session.cdp.eval(
            """
            (() => {
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出编码'));
              if (!item) return false;
              const btn = item.querySelector('button[data-memory-status="active"]');
              if (!btn) return false;
              btn.click();
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出编码'));
              return !!(item && item.textContent.includes('当前有效'));
            })()
            """,
            15,
            "草稿确认生效",
        )
        session.cdp.eval(
            """
            (() => {
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('导出编码'));
              const btn = item && item.querySelector('[data-memory-edit-id]');
              if (!btn) return false;
              btn.click();
              return true;
            })()
            """
        )
        wait_until(session, "!document.getElementById('memory-edit-modal').hidden", 10, "编辑弹窗打开")
        session.cdp.eval(
            """
            (() => {
              document.getElementById('memory-edit-content').value = '导出编码设置为UTF-8（UI人工确认）';
              document.getElementById('memory-edit-rationale').value = 'phase23 UI 验收：人工确认并编辑';
              document.getElementById('memory-edit-status').value = 'active';
              return true;
            })()
            """
        )
        session.cdp.screenshot(shots_dir / "04-edit-modal.png")
        evidence["screenshots"].append(str(shots_dir / "04-edit-modal.png"))
        session.cdp.eval("document.getElementById('btn-memory-edit-save').click(); true")
        wait_until(
            session,
            """
            (() => {
              const modal = document.getElementById('memory-edit-modal');
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('（UI人工确认）'));
              return !!(modal && modal.hidden && item && item.textContent.includes('当前有效'));
            })()
            """,
            15,
            "编辑保存并刷新记忆",
        )
        edited_obs = session.cdp.eval(
            """
            (() => {
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('（UI人工确认）'));
              return {
                text: item ? item.textContent : '',
                stats: document.getElementById('memory-stats').textContent,
              };
            })()
            """
        )
        fixture_view = fixture_client.ok("unified/memory", {"project_id": project_id})
        edited_item = next(
            (r for r in fixture_view["requirements"] if "（UI人工确认）" in (r.get("content") or "")),
            None,
        )
        revision_actions = [
            rev["action"] for rev in fixture_view["revisions"]
            if edited_item and rev["entity_id"] == edited_item["id"]
        ]
        evidence["views"]["fixture_edit"] = {
            "dom": edited_obs,
            "item": {
                "id": edited_item["id"] if edited_item else None,
                "status": edited_item.get("status") if edited_item else None,
                "content": edited_item.get("content") if edited_item else None,
                "rationale": edited_item.get("rationale") if edited_item else None,
                "confirmed_by": edited_item.get("confirmed_by") if edited_item else None,
            } if edited_item else None,
            "revision_actions": revision_actions,
        }
        checks["fixture_confirm_edit_via_ui"] = (
            edited_item is not None
            and edited_item.get("status") == "active"
            and edited_item.get("confirmed_by") == "user"
            and edited_item.get("rationale") == "phase23 UI 验收：人工确认并编辑"
            and edited_item.get("metadata", {}).get("user_locked") is True
            and "confirm" in revision_actions and "edit" in revision_actions
        )

        # Evidence jump from memory item to original session message highlight
        session.cdp.eval(
            """
            (() => {
              const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                .find(el => el.textContent.includes('120分钟') && el.textContent.includes('当前有效'));
              if (!item) return false;
              const jump = item.querySelector('[data-memory-evidence-session]');
              if (!jump) return false;
              jump.click();
              return true;
            })()
            """
        )
        wait_until(
            session,
            """
            (() => {
              const page = document.getElementById('page-sessions');
              const hit = document.querySelector('#session-detail .msg.highlight');
              return !!(page && page.classList.contains('active') && hit &&
                hit.textContent.includes('120分钟'));
            })()
            """,
            20,
            "证据跳转到会话并高亮原消息",
        )
        session.cdp.screenshot(shots_dir / "05-evidence-jump.png")
        evidence["screenshots"].append(str(shots_dir / "05-evidence-jump.png"))
        jump_obs = session.cdp.eval(
            """
            (() => {
              const hit = document.querySelector('#session-detail .msg.highlight');
              return {
                pageActive: document.getElementById('page-sessions').classList.contains('active'),
                messageId: hit ? hit.dataset.messageId : null,
                messageSeq: hit ? hit.dataset.messageSeq : null,
                text: hit ? hit.textContent : '',
              };
            })()
            """
        )
        evidence["views"]["fixture_evidence_jump"] = jump_obs
        checks["fixture_evidence_jump_highlight"] = (
            jump_obs["pageActive"]
            and jump_obs["messageId"]
            and "120分钟" in jump_obs["text"]
        )
        checks["fixture_no_console_errors"] = (
            not session.cdp.console_events
            and not session.cdp.eval("window.__atErrors || []")
        )

        fixture_browser.close()
        fixture_browser = None
        fixture_httpd.shutdown()
        fixture_httpd.server_close()
        fixture_httpd = None

        # --------------------------------------------------------------
        # Part B: real phase23 verification database UI smoke
        # --------------------------------------------------------------
        real_src = Path(args.real_db)
        if real_src.is_file():
            real_copy = ui_dir / "real-phase23-ui.db"
            copy_sqlite(real_src, real_copy)
            real_runtime = ui_dir / "real-runtime"
            real_httpd, real_api, _state = host.create_server(
                0, real_runtime, StubDialogs(), data_db=real_copy, source_paths={}
            )
            threading.Thread(target=real_httpd.serve_forever, daemon=True).start()
            real_base = f"http://127.0.0.1:{real_api.port}"
            real_client = HttpConsole(real_base, real_api.token)
            real_view_data = real_client.ok("unified/memory", {})
            real_project = next(
                (p for p in real_view_data.get("projects") or [] if p.get("name") == "AgentTransfer"),
                None,
            )
            checks["real_ui_project_available"] = real_project is not None
            real_browser = BrowserSession(
                browser_exe, ui_dir / "chrome-profile-real", real_base + "/"
            )
            session = real_browser
            wait_until(
                session,
                "!!document.querySelector('.nav-btn[data-page=\"memory\"]') && !!document.getElementById('memory-project-select') && document.querySelectorAll('#home-stats .stat-card').length > 0",
                20,
                "真实数据库控制台加载",
            )
            session.cdp.eval("document.querySelector('.nav-btn[data-page=\"memory\"]').click(); true")
            wait_until(
                session,
                """
                (() => {
                  const page = document.getElementById('page-memory');
                  const sel = document.getElementById('memory-project-select');
                  return !!(page && page.classList.contains('active') && sel && sel.options.length > 1);
                })()
                """,
                20,
                "真实开发记忆页面加载",
            )
            target_project_id = real_project["id"] if real_project else ""
            session.cdp.eval(
                """
                (() => {
                  const sel = document.getElementById('memory-project-select');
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
                  const hint = document.getElementById('memory-extract-hint');
                  const items = document.querySelectorAll('#memory-requirements .memory-item');
                  return !!(items.length >= 10 && hint && hint.textContent.includes('最近提取'));
                })()
                """,
                25,
                "真实项目开发记忆加载",
            )
            real_standard = switch_context_mode(session, "standard", "标准模式")
            real_tokens = dom_tokens(session)
            real_obs = session.cdp.eval(
                """
                (() => ({
                  stats: document.getElementById('memory-stats').textContent,
                  summary: document.getElementById('memory-extraction-summary').textContent,
                  requirementCount: document.querySelectorAll('#memory-requirements .memory-item').length,
                  decisionCount: document.querySelectorAll('#memory-decisions .timeline-item').length,
                  evidenceButtons: document.querySelectorAll('[data-memory-evidence-session]').length,
                  contextStats: document.getElementById('context-stats').textContent,
                  contextPreviewChars: document.getElementById('context-preview-text').textContent.length,
                  contextDesc: document.getElementById('context-mode-desc').textContent,
                }))()
                """
            )
            session.cdp.screenshot(shots_dir / "06-real-memory-overview.png")
            evidence["screenshots"].append(str(shots_dir / "06-real-memory-overview.png"))
            checks["real_ui_memory_loaded"] = (
                real_obs["requirementCount"] >= 10
                and real_obs["decisionCount"] >= 1
                and real_obs["evidenceButtons"] >= 10
                and "最近一次提取" in real_obs["summary"]
            )
            checks["real_ui_context_preview_estimated"] = (
                real_tokens > 0
                and real_obs["contextPreviewChars"] > 100
                and "本地字符估算" in real_obs["contextDesc"]
            )
            # Evidence jump on a real extracted item
            session.cdp.eval(
                """
                (() => {
                  const item = [...document.querySelectorAll('#memory-requirements .memory-item')]
                    .find(el => el.querySelector('[data-memory-evidence-session]'));
                  if (!item) return false;
                  item.querySelector('[data-memory-evidence-session]').click();
                  return true;
                })()
                """
            )
            wait_until(
                session,
                """
                (() => {
                  const page = document.getElementById('page-sessions');
                  return !!(page && page.classList.contains('active') &&
                    document.querySelector('#session-detail .msg.highlight'));
                })()
                """,
                20,
                "真实证据跳转到原会话消息高亮",
            )
            real_jump = session.cdp.eval(
                """
                (() => {
                  const hit = document.querySelector('#session-detail .msg.highlight');
                  return {
                    messageId: hit ? hit.dataset.messageId : null,
                    seq: hit ? hit.dataset.messageSeq : null,
                    textLength: hit ? hit.textContent.length : 0,
                    preview: hit ? hit.textContent.slice(0, 160) : '',
                  };
                })()
                """
            )
            session.cdp.screenshot(shots_dir / "07-real-evidence-jump.png")
            evidence["screenshots"].append(str(shots_dir / "07-real-evidence-jump.png"))
            evidence["views"]["real_ui"] = {
                "project": real_project,
                "observation": real_obs,
                "context_tokens": real_tokens,
                "evidence_jump": real_jump,
            }
            checks["real_ui_evidence_jump_highlight"] = bool(
                real_jump["messageId"] and real_jump["textLength"] > 0
            )
            checks["real_ui_no_console_errors"] = (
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
    print(f"Phase 23 界面验收：{'通过' if passed else '未通过'}（{sum(1 for v in checks.values() if v)}/{len(checks)} 项）")
    for key, value in checks.items():
        print(f"  [{'PASS' if value else 'FAIL'}] {key}")
    if evidence.get("failed_checks"):
        print("失败项:", ", ".join(evidence["failed_checks"]))
    print("证据文件:", str(out_path))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
