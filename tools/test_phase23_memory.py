"""Phase 23 development memory tests.

Run: python tools/test_phase23_memory.py -v

Synthetic fixture sessions are used here only to verify state transitions
(requirement change / rejection / unresolved / conflict / user edit) and
context modes. Real Codex / Claude / TRAE evidence is produced separately by
tools/phase23_verify.py.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host  # noqa: E402
import dev_memory as dm  # noqa: E402
import draft_extract as dx  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402


def make_git_project(root: Path, name: str = "memory-fixture") -> Path:
    project = root / name
    (project / ".git").mkdir(parents=True)
    (project / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n\turl = https://example.invalid/memory.git\n',
        encoding="utf-8",
    )
    (project / "app.py").write_text("print('memory')\n", encoding="utf-8")
    return project


def add_session(
    db: Path,
    project: Path,
    *,
    source: str,
    source_session_id: str,
    title: str,
    messages: list[tuple[str, str, str]],
    created_at: str,
) -> dict:
    bundle = {
        "source": source,
        "source_session_id": source_session_id,
        "title": title,
        "created_at": created_at,
        "updated_at": messages[-1][2] if messages else created_at,
        "capture_method": "phase23_fixture",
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


def project_id_for(db: Path, name: str = "memory-fixture") -> str:
    projects = ud.list_projects(db, with_counts=True)
    for project in projects:
        if project.get("name") == name:
            return project["id"]
    raise AssertionError(f"project not found: {name}")


class Phase23MemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="at-phase23-")
        self.root = Path(self.tmp.name)
        self.db = self.root / "unified.db"
        us.ensure_schema(self.db)
        self.project = make_git_project(self.root)
        identity = us.resolve_project_identity([str(self.project)])
        self.assertIsNotNone(identity)
        self.project_id = us.run_write(
            self.db,
            lambda con: us.find_or_create_project(con, identity, us.now_iso())[0]["id"],
            ensure=False,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _view(self, **kwargs):
        return dm.get_memory_view(self.db, project_id=self.project_id, **kwargs)

    def test_m1_migration_v1_to_v2_backup_and_columns(self):
        old_db = self.root / "old-v1.db"
        us.apply_migrations(old_db, [us.MIGRATIONS[0]], backup=False)
        con = sqlite3.connect(str(old_db))
        con.execute(
            "INSERT INTO requirements(id, project_id, content, status, evidence_json, created_at, updated_at) "
            "VALUES ('old-1', NULL, '旧需求', 'draft', '[]', '2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00')"
        )
        con.commit()
        con.close()
        result = us.ensure_schema(old_db)
        self.assertEqual(result["version"], us.SCHEMA_VERSION)
        self.assertEqual(result["applied"], [2])
        self.assertTrue(result.get("backup") and Path(result["backup"]).is_file())
        con = sqlite3.connect(str(old_db))
        con.row_factory = sqlite3.Row
        versions = [row[0] for row in con.execute("SELECT version FROM schema_migrations ORDER BY version")]
        self.assertEqual(versions, [1, 2])
        row = dict(con.execute("SELECT * FROM requirements WHERE id='old-1'").fetchone())
        self.assertEqual(row["content"], "旧需求")
        self.assertEqual(row["kind"], "requirement")
        self.assertEqual(row["origin"], "extracted")
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        for table in ("memory_conflicts", "memory_revisions", "memory_extractions"):
            self.assertIn(table, tables)
        dec_cols = {r[1] for r in con.execute("PRAGMA table_info(decisions)").fetchall()}
        self.assertIn("confirmed_by", dec_cols)
        self.assertIn("topic_key", dec_cols)
        con.close()
        # second call is idempotent
        again = us.ensure_schema(old_db)
        self.assertEqual(again["applied"], [])

    def test_t1_unified_draft_extraction_covers_three_sources(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-1", title="Codex 会话",
            created_at="2026-12-01T10:00:00+08:00",
            messages=[
                ("user", "请实现预约模块，并记录默认预约时间设置为60分钟。", "2026-12-01T10:00:01+08:00"),
                ("assistant", "已完成预约模块，建议将默认预约时间修改为180分钟。", "2026-12-01T10:00:02+08:00"),
            ],
        )
        add_session(
            self.db, self.project, source="claude", source_session_id="cl-1", title="Claude 会话",
            created_at="2026-12-01T11:00:00+08:00",
            messages=[
                ("user", "我们决定采用方案 A，因为更简单。", "2026-12-01T11:00:01+08:00"),
            ],
        )
        add_session(
            self.db, self.project, source="trae", source_session_id="tr-1", title="TRAE 会话",
            created_at="2026-12-01T12:00:00+08:00",
            messages=[
                ("user", "登录接口是否需要限流？", "2026-12-01T12:00:01+08:00"),
                ("assistant", "我还需要确认，请检查一下。", "2026-12-01T12:00:02+08:00"),
            ],
        )
        con = us.connect_readonly(self.db)
        try:
            sessions = dm._load_sessions(con)
        finally:
            con.close()
        draft = dx.extract_unified_drafts(sessions)
        self.assertEqual(draft["schema_version"], dx.MULTI_SCHEMA_VERSION)
        self.assertEqual(draft["status"], "draft")
        self.assertFalse(draft["canonical"])
        self.assertEqual(set(draft["source"]["sources"]), {"codex", "claude", "trae"})
        self.assertEqual(draft["summary"]["sessions_scanned"], 3)
        self.assertGreater(draft["summary"]["messages_scanned"], 0)
        kinds = {item["kind"] for item in draft["items"]}
        self.assertIn("task", kinds)
        self.assertIn("decision", kinds)
        # signals from all three sources with jump-back evidence coordinates
        signal_sources = {sig["source"] for sig in draft["signals"]}
        self.assertEqual(signal_sources, {"codex", "claude", "trae"})
        for sig in draft["signals"]:
            ev = sig["evidence"][0]
            self.assertTrue(ev["source"])
            self.assertTrue(ev["session_id"])
            self.assertTrue(ev["message_id"])
            self.assertIsInstance(ev["seq"], int)
            self.assertTrue(ev["quote"])
        # no canonical memory files were written
        self.assertFalse((ROOT / "memory" / "task.json").exists())

    def test_r1_requirement_change_rejection_cycle(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-req", title="预约需求",
            created_at="2026-12-02T10:00:00+08:00",
            messages=[
                ("user", "默认预约时间设置为60分钟。", "2026-12-02T10:00:01+08:00"),
            ],
        )
        add_session(
            self.db, self.project, source="claude", source_session_id="cl-req", title="需求变更",
            created_at="2026-12-02T11:00:00+08:00",
            messages=[
                ("user", "需求变更，改成120分钟。", "2026-12-02T11:00:01+08:00"),
            ],
        )
        add_session(
            self.db, self.project, source="trae", source_session_id="tr-req", title="AI 建议与拒绝",
            created_at="2026-12-02T12:00:00+08:00",
            messages=[
                ("assistant", "建议将默认预约时间修改为180分钟。", "2026-12-02T12:00:01+08:00"),
                ("user", "拒绝180分钟的方案。", "2026-12-02T12:00:02+08:00"),
            ],
        )
        report = dm.extract_memory(self.db, project_id=self.project_id)
        self.assertEqual(report["sessions_scanned"], 3)
        self.assertEqual(set(report["sources"]), {"codex", "claude", "trae"})
        view = self._view()
        reqs = [r for r in view["requirements"] if r["kind"] == "requirement"]
        by_value = {r["metadata"].get("value_key"): r for r in reqs}
        self.assertEqual(set(by_value), {"60分钟", "120分钟", "180分钟"})
        r60, r120, r180 = by_value["60分钟"], by_value["120分钟"], by_value["180分钟"]
        self.assertEqual(r60["status"], "superseded")
        self.assertEqual(r60["superseded_by"], r120["id"])
        self.assertEqual(r120["status"], "active")
        self.assertEqual(r120["confirmed_by"], "user")
        self.assertEqual(r180["status"], "rejected")
        self.assertEqual(r180["rejected_by"], "user")
        self.assertEqual(r120["superseded_by"], None)
        # evidence is traceable and rejection keeps both AI proposal + user rejection evidence
        self.assertEqual(by_value["60分钟"]["evidence"][0]["source"], "codex")
        self.assertIn("60分钟", by_value["60分钟"]["evidence"][0]["quote"])
        self.assertEqual(by_value["120分钟"]["evidence"][0]["source"], "claude")
        self.assertEqual(len(r180["evidence"]), 2)
        self.assertEqual([ev["role"] for ev in r180["evidence"]], ["assistant", "user"])
        self.assertIn("180分钟", r180["evidence"][0]["quote"])
        self.assertIn("拒绝", r180["evidence"][1]["quote"])
        # evidence rows are persisted for jumps
        con = us.connect_readonly(self.db)
        try:
            row = con.execute(
                "SELECT session_id, message_id, source, quote FROM evidence WHERE owner_type='requirement' AND owner_id=?",
                (r120["id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["source"], "claude")
            self.assertTrue(row["message_id"])
        finally:
            con.close()
        # re-extraction is idempotent and does not duplicate versions
        again = dm.extract_memory(self.db, project_id=self.project_id)
        view2 = self._view()
        reqs2 = [r for r in view2["requirements"] if r["kind"] == "requirement"]
        self.assertEqual(len(reqs2), 3)
        self.assertEqual(view2["counts"]["requirements_by_status"].get("active"), 1)
        self.assertGreaterEqual(again["merge"]["requirements"]["updated"], 0)

    def test_u1_user_confirm_edit_and_reextract_preserves_locked(self):
        add_session(
            self.db, self.project, source="claude", source_session_id="cl-lock", title="草稿需求",
            created_at="2026-12-03T10:00:00+08:00",
            messages=[
                ("assistant", "建议将登录接口超时时间改为30秒。", "2026-12-03T10:00:01+08:00"),
            ],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        view = self._view()
        drafts = [r for r in view["requirements"] if r["status"] == "draft"]
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        self.assertIn("30秒", draft["content"])
        confirmed = dm.update_requirement(self.db, draft["id"], {"status": "active"})
        self.assertEqual(confirmed["status"], "active")
        self.assertEqual(confirmed["confirmed_by"], "user")
        self.assertTrue(confirmed["metadata"].get("user_locked"))
        edited = dm.update_requirement(
            self.db,
            draft["id"],
            {"content": "登录接口超时时间设置为30秒（用户已确认）", "rationale": "统一超时策略"},
        )
        self.assertIn("用户已确认", edited["content"])
        self.assertEqual(edited["rationale"], "统一超时策略")
        self.assertTrue(edited["metadata"].get("edited_by_user"))
        # re-extract must preserve user-locked content/status, not overwrite with draft
        dm.extract_memory(self.db, project_id=self.project_id)
        after = self._view()
        locked = next(r for r in after["requirements"] if r["id"] == draft["id"])
        self.assertEqual(locked["status"], "active")
        self.assertIn("用户已确认", locked["content"])
        self.assertEqual(locked["confirmed_by"], "user")
        self.assertEqual(len([r for r in after["requirements"] if r["status"] == "draft"]), 0)
        # reject and inspect revision history
        rejected = dm.update_requirement(self.db, draft["id"], {"status": "rejected"})
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejected_by"], "user")
        revisions = self._view()["revisions"]
        actions = [rev["action"] for rev in revisions if rev["entity_id"] == draft["id"]]
        self.assertIn("confirm", actions)
        self.assertIn("edit", actions)
        self.assertIn("reject", actions)

    def test_d1_decision_timeline_change_proposal_and_rejection(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-dec", title="选型讨论",
            created_at="2026-12-04T09:00:00+08:00",
            messages=[
                ("user", "我们决定采用方案 A，因为更简单。", "2026-12-04T09:00:01+08:00"),
                ("user", "决定改为方案 B，因为扩展性更好。", "2026-12-04T09:10:01+08:00"),
            ],
        )
        add_session(
            self.db, self.project, source="trae", source_session_id="tr-dec", title="方案 C 提议",
            created_at="2026-12-04T09:20:00+08:00",
            messages=[
                ("assistant", "建议采用方案 C，因为性能更高。", "2026-12-04T09:20:01+08:00"),
                ("user", "拒绝方案 C。", "2026-12-04T09:21:01+08:00"),
            ],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        view = self._view()
        decisions = view["decisions"]
        self.assertGreaterEqual(len(decisions), 3)
        self.assertEqual([d["timeline_index"] for d in decisions], list(range(len(decisions))))
        stamps = [d.get("decided_at") or d.get("created_at") for d in decisions]
        self.assertEqual(stamps, sorted(stamps))
        statements = [d["statement"] for d in decisions]
        self.assertTrue(any("方案 A" in s for s in statements))
        self.assertTrue(any("方案 B" in s for s in statements))
        self.assertTrue(any("方案 C" in s for s in statements))
        dec_a = next(d for d in decisions if "方案 A" in d["statement"])
        dec_b = next(d for d in decisions if "方案 B" in d["statement"])
        dec_c = next(d for d in decisions if "方案 C" in d["statement"])
        self.assertEqual(dec_a["status"], "superseded")
        self.assertEqual(dec_a["superseded_by"], dec_b["id"])
        self.assertEqual(dec_b["status"], "active")
        self.assertIn("扩展性", dec_b["rationale"] or "")
        self.assertEqual(dec_c["status"], "rejected")
        self.assertEqual(dec_c["rejected_by"], "user")
        # timeline evidence quotes are retained and jumpable
        for dec in decisions:
            self.assertTrue(dec["evidence"])
            self.assertTrue(dec["evidence"][0]["message_id"])
        self.assertGreaterEqual(len(dec_c["evidence"]), 2)

    def test_c1_conflict_detection_and_user_resolution(self):
        same_ts = "2026-12-05T10:00:00+08:00"
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-conf-a", title="冲突A",
            created_at=same_ts,
            messages=[("user", "默认预约时间设置为60分钟。", same_ts)],
        )
        add_session(
            self.db, self.project, source="claude", source_session_id="cl-conf-b", title="冲突B",
            created_at=same_ts,
            messages=[("user", "默认预约时间设置为90分钟。", same_ts)],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        view = self._view()
        conflicted = [r for r in view["requirements"] if r["status"] == "conflicted"]
        self.assertEqual(len(conflicted), 2)
        open_conflicts = [c for c in view["conflicts"] if c["status"] == "open"]
        self.assertEqual(len(open_conflicts), 1)
        conflict = open_conflicts[0]
        self.assertEqual(conflict["kind"], "value_conflict")
        self.assertEqual(set(conflict["requirement_ids"]), {r["id"] for r in conflicted})
        self.assertEqual(view["counts"]["requirements_by_status"].get("conflicted"), 2)
        chosen = next(r for r in conflicted if r["metadata"].get("value_key") == "60分钟")
        other = next(r for r in conflicted if r["metadata"].get("value_key") == "90分钟")
        resolved = dm.resolve_conflict(
            self.db, conflict["id"], chosen_id=chosen["id"], note="采用 60 分钟作为最终值"
        )
        self.assertEqual(resolved["status"], "resolved")
        view2 = self._view()
        chosen_after = next(r for r in view2["requirements"] if r["id"] == chosen["id"])
        other_after = next(r for r in view2["requirements"] if r["id"] == other["id"])
        self.assertEqual(chosen_after["status"], "active")
        self.assertEqual(chosen_after["confirmed_by"], "user")
        self.assertEqual(other_after["status"], "superseded")
        self.assertEqual(other_after["superseded_by"], chosen["id"])
        self.assertEqual([c for c in view2["conflicts"] if c["status"] == "open"], [])
        # re-extract preserves the user resolution instead of reopening the conflict
        dm.extract_memory(self.db, project_id=self.project_id)
        view3 = self._view()
        self.assertEqual(
            next(r for r in view3["requirements"] if r["id"] == chosen["id"])["status"], "active"
        )
        self.assertEqual([c for c in view3["conflicts"] if c["status"] == "open"], [])
        resolved_after = next(c for c in view3["conflicts"] if c["id"] == conflict["id"])
        self.assertEqual(resolved_after["status"], "resolved")
        self.assertIn("60 分钟", resolved_after["resolution"] or "")

    def test_q1_unresolved_issue_and_no_forced_rule_upgrade(self):
        add_session(
            self.db, self.project, source="claude", source_session_id="cl-open", title="未决问题",
            created_at="2026-12-06T10:00:00+08:00",
            messages=[
                ("user", "登录接口是否需要限流？", "2026-12-06T10:00:01+08:00"),
                ("assistant", "建议将限流阈值设置为每分钟60次。", "2026-12-06T10:00:02+08:00"),
            ],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        view = self._view()
        issues = [r for r in view["requirements"] if r["kind"] == "issue"]
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["status"], "unresolved")
        self.assertIsNone(issue["confirmed_by"])
        self.assertEqual(view["counts"]["requirements_by_status"].get("unresolved"), 1)
        self.assertGreaterEqual(len(view["tasks"]), 1)
        self.assertTrue(all(task["evidence"] for task in view["tasks"]))
        drafts = [r for r in view["requirements"] if r["status"] == "draft"]
        self.assertEqual(len(drafts), 1)
        self.assertIn("60次", drafts[0]["content"])
        # unconfirmed AI suggestion remains draft and is not counted as active rule
        self.assertEqual(view["counts"]["requirements_by_status"].get("active"), 0)
        # user can edit and mark unresolved issue rejected
        updated = dm.update_requirement(
            self.db, issue["id"], {"status": "rejected", "content": "暂不限流"}
        )
        self.assertEqual(updated["status"], "rejected")
        self.assertTrue(updated["metadata"].get("edited_by_user"))

    def test_ctx1_context_modes_token_estimation_and_budget(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-ctx", title="上下文会话",
            created_at="2026-12-07T10:00:00+08:00",
            messages=[
                ("user", "默认预约时间设置为60分钟。", "2026-12-07T10:00:01+08:00"),
                ("assistant", "建议将默认预约时间修改为180分钟。", "2026-12-07T10:00:02+08:00"),
                ("user", "拒绝180分钟的方案。", "2026-12-07T10:00:03+08:00"),
                ("user", "登录接口是否需要限流？", "2026-12-07T10:00:04+08:00"),
                ("assistant", "请确认后再实现限流。", "2026-12-07T10:00:05+08:00"),
            ],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        compact = dm.build_context_bundle(self.db, mode="compact", project_id=self.project_id)
        standard = dm.build_context_bundle(
            self.db, mode="standard", project_id=self.project_id, recent_messages=2
        )
        archive = dm.build_context_bundle(self.db, mode="archive", project_id=self.project_id)
        self.assertEqual(compact["schema_version"], dm.CONTEXT_SCHEMA_VERSION)
        self.assertEqual(compact["mode_label"], "精简模式")
        self.assertEqual(standard["mode_label"], "标准模式")
        self.assertEqual(archive["mode_label"], "完整归档")
        self.assertEqual(compact["messages"], [])
        self.assertEqual(len(standard["messages"]), 2)
        self.assertEqual(len(archive["messages"]), 5)
        self.assertGreater(compact["stats"]["estimated_tokens"], 0)
        self.assertLess(compact["stats"]["estimated_tokens"], standard["stats"]["estimated_tokens"])
        self.assertLess(standard["stats"]["estimated_tokens"], archive["stats"]["estimated_tokens"])
        for bundle in (compact, standard, archive):
            self.assertEqual(
                bundle["stats"]["estimated_tokens"],
                dm.token_estimation(bundle["text"])["estimated_tokens"],
            )
            self.assertEqual(bundle["estimation"]["method"], dm.TOKEN_ESTIMATE_METHOD)
            self.assertIn("token", bundle["estimation"]["description"].lower())
            self.assertIn(bundle["mode_label"], bundle["text"])
        self.assertIn("当前有效", compact["text"])
        self.assertIn("已明确拒绝", standard["text"])
        self.assertIn("尚未决定", standard["text"])
        # archive contains full raw messages and historical rejected items
        self.assertIn("拒绝180分钟的方案", archive["text"])
        self.assertIn("完整需求与约束记忆", archive["text"])
        # budget trims recent messages first and reports truncation
        budget = max(50, compact["stats"]["estimated_tokens"] + 100)
        trimmed = dm.build_context_bundle(
            self.db, mode="standard", project_id=self.project_id, max_tokens=budget, recent_messages=20
        )
        self.assertLessEqual(trimmed["stats"]["estimated_tokens"], budget)
        self.assertTrue(trimmed["within_budget"])
        self.assertTrue(trimmed["truncated"])
        self.assertGreater(trimmed["dropped_messages"], 0)
        self.assertTrue(trimmed["notes"])
        self.assertIn("预算", "".join(trimmed["notes"]))
        # archive never truncates, but flags budget overflow
        archive_budget = dm.build_context_bundle(
            self.db, mode="archive", project_id=self.project_id, max_tokens=10
        )
        self.assertFalse(archive_budget["truncated"])
        self.assertFalse(archive_budget["within_budget"])
        self.assertIn("archive_exceeds_budget_not_truncated", archive_budget["limitations"])
        self.assertEqual(len(archive_budget["messages"]), 5)
        # token estimator handles CJK and ASCII
        estimate = dm.token_estimation("中文 abcdef")
        self.assertEqual(estimate["cjk_chars"], 2)
        self.assertEqual(estimate["other_chars"], 6)
        self.assertEqual(estimate["estimated_tokens"], 4)

    def test_api_routes_and_console_ui_markers(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-http", title="HTTP 需求",
            created_at="2026-12-09T10:00:00+08:00",
            messages=[
                ("user", "默认预约时间设置为60分钟。", "2026-12-09T10:00:01+08:00"),
                ("assistant", "建议将默认预约时间修改为180分钟。", "2026-12-09T10:00:02+08:00"),
            ],
        )
        runtime = self.root / "runtime"
        httpd, api, _state = host.create_server(
            0, runtime, None, data_db=self.db, source_paths={}
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{api.port}"

        def post_json(action: str, body: dict) -> dict:
            request = urllib.request.Request(
                base + "/api/" + action,
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-AT-Token": api.token},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with urllib.request.urlopen(base + "/", timeout=5) as response:
                page = response.read().decode("utf-8")
            with urllib.request.urlopen(base + "/console.js", timeout=5) as response:
                script = response.read().decode("utf-8")
            with urllib.request.urlopen(base + "/console.css", timeout=5) as response:
                css = response.read().decode("utf-8")
            for marker in (
                'data-page="memory"',
                'id="page-memory"',
                'id="memory-project-select"',
                'id="memory-requirements"',
                'id="memory-decisions"',
                'id="memory-conflicts-panel"',
                'id="memory-context-panel"',
                'id="context-mode"',
                'id="context-preview-text"',
                'id="btn-memory-extract"',
                'id="btn-context-preview"',
                'id="memory-edit-modal"',
                'id="memory-edit-content"',
            ):
                self.assertIn(marker, page)
            for marker in (
                "unified/memory-extract",
                "unified/memory-update",
                "unified/memory-resolve-conflict",
                "unified/memory-context",
                "data-memory-evidence-session",
                "highlightMessageId",
                "尚未提取开发记忆",
                "估算方式",
            ):
                self.assertIn(marker, script)
            self.assertIn(".memory-item", css)

            empty = post_json("unified/memory", {"project_id": self.project_id})
            self.assertTrue(empty["ok"], empty)
            self.assertEqual(empty["data"]["counts"]["requirements"], 0)
            extracted = post_json("unified/memory-extract", {"project_id": self.project_id})
            self.assertTrue(extracted["ok"], extracted)
            self.assertEqual(extracted["data"]["sessions_scanned"], 1)
            view = post_json("unified/memory", {"project_id": self.project_id})
            self.assertTrue(view["ok"])
            reqs = view["data"]["requirements"]
            self.assertEqual(len(reqs), 2)
            draft = next(item for item in reqs if item["status"] == "draft")
            updated = post_json(
                "unified/memory-update",
                {
                    "entity_type": "requirement",
                    "id": draft["id"],
                    "patch": {"status": "rejected", "content": "不采用180分钟（用户拒绝）"},
                },
            )
            self.assertTrue(updated["ok"], updated)
            self.assertEqual(updated["data"]["item"]["status"], "rejected")
            conflict_err = post_json(
                "unified/memory-resolve-conflict",
                {"conflict_id": "missing-id", "chosen_id": draft["id"]},
            )
            self.assertFalse(conflict_err["ok"])
            self.assertEqual(conflict_err["error"]["code"], "not_found")
            compact = post_json(
                "unified/memory-context",
                {"project_id": self.project_id, "mode": "compact"},
            )
            self.assertTrue(compact["ok"], compact)
            self.assertEqual(compact["data"]["mode"], "compact")
            self.assertEqual(compact["data"]["messages"], [])
            self.assertGreater(compact["data"]["stats"]["estimated_tokens"], 0)
            bad_context = post_json(
                "unified/memory-context",
                {"project_id": self.project_id, "mode": "standard", "max_tokens": "abc"},
            )
            self.assertFalse(bad_context["ok"])
            self.assertEqual(bad_context["error"]["code"], "bad_request")
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_v1_validation_and_conflict_errors(self):
        add_session(
            self.db, self.project, source="codex", source_session_id="cx-err", title="校验",
            created_at="2026-12-08T10:00:00+08:00",
            messages=[("user", "默认预约时间设置为60分钟。", "2026-12-08T10:00:01+08:00")],
        )
        dm.extract_memory(self.db, project_id=self.project_id)
        item = self._view()["requirements"][0]
        with self.assertRaises(dm.MemoryError):
            dm.update_requirement(self.db, item["id"], {"status": "unknown"})
        with self.assertRaises(dm.MemoryError):
            dm.update_requirement(self.db, "missing-id", {"status": "active"})
        with self.assertRaises(dm.MemoryError):
            dm.build_context_bundle(self.db, mode="nope", project_id=self.project_id)
        with self.assertRaises(dm.MemoryError):
            dm.build_context_bundle(self.db, mode="standard", project_id=self.project_id, max_tokens=0)
        with self.assertRaises(dm.MemoryError):
            dm.resolve_conflict(self.db, "missing-conflict", chosen_id=item["id"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
