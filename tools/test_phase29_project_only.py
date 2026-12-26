from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as ah
import attach_dispatch as ad
import passport as pp
import unified_console as uc
import unified_data as ud
import test_phase29_context_budget as fixtures


def _unlinked_bundle(source_session_id: str, marker: str, *, cwd=None) -> dict:
    return {
        "source": "claude",
        "source_session_id": source_session_id,
        "title": "纯对话历史 " + marker,
        "created_at": "2026-12-20T08:00:00Z",
        "updated_at": "2026-12-20T08:01:00Z",
        "capture_method": "project_only_fixture",
        "capture_status": "captured",
        "project_candidates": [],
        "cwd": cwd,
        "messages": [
            {
                "role": "user",
                "content": "纯对话归档标记 " + marker,
                "timestamp": "2026-12-20T08:00:00Z",
                "seq": 1,
            },
            {
                "role": "assistant",
                "content": "收到纯对话 " + marker,
                "timestamp": "2026-12-20T08:01:00Z",
                "seq": 2,
            },
        ],
    }


class ProjectOnlyHandoffTests(unittest.TestCase):
    def test_three_targets_require_real_project(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(
                root / "passport",
                fixtures.make_snapshot(
                    fixtures.make_turns(
                        [("user", "无项目纯对话标记 PURE_CHAT_9f3a"), ("assistant", "收到")]
                    )
                ),
            )
            out = root / "out"
            handoff_only = root / "handoff-only"
            handoff_only.mkdir()
            (handoff_only / "AGENTTRANSFER_HANDOFF.md").write_text("handoff", encoding="utf-8")
            (handoff_only / ".trae").mkdir()
            (handoff_only / ".trae" / "rules").mkdir(parents=True)
            (handoff_only / "CLAUDE.md").write_text("# pointer\n", encoding="utf-8")

            for target in ("trae_workspace", "claude_workspace", "codex_thread"):
                with self.assertRaises(pp.AttachError) as ctx:
                    ad.dispatch_attach(passport, target, out=out)
                self.assertEqual(ctx.exception.code, "project_required")
                with self.assertRaises(pp.AttachError) as ctx:
                    ad.dispatch_attach(passport, target, repo=handoff_only, out=out)
                self.assertEqual(ctx.exception.code, "project_code_required")
                with self.assertRaises(pp.AttachError) as ctx:
                    ad.predict_workspace(passport, target, out=out)
                self.assertEqual(ctx.exception.code, "project_required")

            with self.assertRaises(pp.AttachError) as ctx:
                pp.prepare_plain_workspace(passport, out, target="trae_workspace")
            self.assertEqual(ctx.exception.code, "project_required")
            with self.assertRaises(pp.AttachError) as ctx:
                pp.attach_plain_workspace(passport, "claude_workspace", out)
            self.assertEqual(ctx.exception.code, "project_required")

            opened = pp.open_trae_workspace(handoff_only)
            self.assertFalse(opened["opened"])
            self.assertEqual(opened["error"], "project_code_required")

            state = ah.HostState(root / "runtime", dialogs=object())
            api = ah.Api(state)
            state.passport_path = passport
            state.passport_inspect = pp.inspect_passport(passport)
            with self.assertRaises(ah.HostError) as ctx:
                api.passport_attach({"target": "trae_workspace", "out": str(out)})
            self.assertEqual(ctx.exception.code, "project_required")
            with self.assertRaises(ah.HostError) as ctx:
                api.passport_attach({"target": "claude_workspace", "repo": str(handoff_only)})
            self.assertEqual(ctx.exception.code, "project_code_required")
            with self.assertRaises(ah.HostError) as ctx:
                api.passport_open_trae({"workspace": str(handoff_only)})
            self.assertEqual(ctx.exception.code, "project_code_required")
            with self.assertRaises(ah.HostError) as ctx:
                api.passport_context_preview({"target": "codex_thread", "out": str(out)})
            self.assertEqual(ctx.exception.code, "project_required")

            # Plain handoff-only directory must not be registered as a Claude project.
            blocked = ad._register_claude_desktop(
                {"workspace": str(handoff_only)}, passport, root=root / "Claude-3p"
            )
            self.assertEqual(blocked["status"], "blocked_not_project")
            self.assertFalse(blocked["registered"])

            index_html = (TOOLS.parent / "app" / "host" / "index.html").read_text(encoding="utf-8")
            host_js = (TOOLS.parent / "app" / "host" / "host.js").read_text(encoding="utf-8")
            self.assertIn("三端接手只支持关联真实项目", index_html)
            self.assertIn("不再生成仅含交接材料的普通工作区", host_js)

    def test_non_git_full_project_uses_snapshot_copy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(
                root / "passport",
                fixtures.make_snapshot(
                    fixtures.make_turns([("user", "无 Git 项目接手 SNAPSHOT_MARK"), ("assistant", "好")])
                ),
            )
            project = root / "plain-project"
            (project / "src").mkdir(parents=True)
            (project / "src" / "main.py").write_text("print('real source')\n", encoding="utf-8")
            (project / "README.md").write_text("# plain project\n", encoding="utf-8")
            before = sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file())

            claude = ad.dispatch_attach(
                passport,
                "claude_workspace",
                repo=project,
                workspace_root=root / "claude-root",
            )
            self.assertEqual(claude["workspace_mode"], "file_snapshot")
            self.assertFalse(claude["git_restored"])
            self.assertTrue(Path(claude["workspace"]).joinpath("src", "main.py").is_file())
            self.assertTrue(Path(claude["workspace"]).joinpath("CLAUDE.md").is_file())
            self.assertIn("non_git_project_file_snapshot", claude["warnings"])
            self.assertIn("non_git_project_no_git_baseline", claude["warnings"])
            self.assertGreaterEqual(claude["project_snapshot"]["file_count"], 2)

            trae = ad.dispatch_attach(
                passport,
                "trae_workspace",
                repo=project,
                workspace_root=root / "trae-root",
            )
            self.assertEqual(trae["workspace_mode"], "file_snapshot")
            self.assertFalse(trae["git_restored"])
            self.assertTrue(Path(trae["workspace"]).joinpath("src", "main.py").is_file())
            self.assertTrue(Path(trae["workspace"]).joinpath(".trae").is_dir())
            self.assertIn("non_git_project_file_snapshot", trae["warnings"])

            predicted = ad.predict_workspace(passport, "codex_thread", repo=project)
            self.assertEqual(predicted["workspace_mode"], "direct")
            self.assertEqual(predicted["workspace"], project.resolve())

            after = sorted(p.relative_to(project).as_posix() for p in project.rglob("*") if p.is_file())
            self.assertEqual(before, after)

    def test_legacy_plain_workspace_preserved_and_marked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            passport = fixtures.make_passport(
                root / "passport",
                fixtures.make_snapshot(
                    fixtures.make_turns([("user", "旧版普通工作区 LEGACY_PLAIN"), ("assistant", "好")])
                ),
            )
            legacy_ws = root / "legacy-workspace"
            legacy_ws.mkdir()
            (legacy_ws / "AGENTTRANSFER_HANDOFF.md").write_text("old handoff\n", encoding="utf-8")
            (legacy_ws / "CLAUDE.md").write_text("# old pointer\n", encoding="utf-8")
            legacy_report = {
                "report_version": "agentpassport.attach.v1",
                "attach_id": "legacy-plain",
                "target": "claude_workspace",
                "workspace_mode": "plain",
                "workspace": str(legacy_ws),
                "materials_dir": str(root / "legacy-materials"),
                "materials": [],
                "entry_files": [],
                "claude_desktop": {"status": "registered", "registered": True, "space_id": "old-space"},
                "warnings": ["plain_workspace_no_git_restore"],
            }
            (root / "legacy-materials").mkdir()
            desktop_root = root / "Claude-3p"
            again = ad.reconnect_attach(
                legacy_report,
                passport,
                runtime=root / "runtime",
                register_claude_desktop=True,
                claude_desktop_root=desktop_root,
            )
            self.assertEqual(again["claude_desktop"]["status"], "legacy_preserved")
            self.assertTrue(again["legacy"]["preserved"])
            self.assertFalse(again["legacy"]["project_code_present"])
            self.assertIn("legacy_plain_workspace_preserved", again["warnings"])
            self.assertFalse(desktop_root.exists())
            self.assertTrue((legacy_ws / "AGENTTRANSFER_HANDOFF.md").is_file())

            trae_legacy = dict(legacy_report, target="trae_workspace", attach_id="legacy-trae")
            hooks_db = root / "legacy-hooks.db"
            trae_again = ad.reconnect_attach(
                trae_legacy,
                passport,
                runtime=root / "runtime",
                arm_trae_hooks=True,
                trae_hooks_db=hooks_db,
            )
            self.assertTrue(trae_again["legacy"]["plain_workspace"])
            self.assertFalse(hooks_db.exists())

            codex_legacy = dict(legacy_report, target="codex_thread", attach_id="legacy-codex")
            with self.assertRaises(pp.AttachError) as ctx:
                ad.reconnect_attach(codex_legacy, passport, runtime=root / "runtime")
            self.assertEqual(ctx.exception.code, "project_required")


class ManualProjectLinkTests(unittest.TestCase):
    def test_unlinked_session_internal_view_search_link_and_verification(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "unified.db"
            runtime = root / "runtime"
            bundle1 = _unlinked_bundle("sess-unlinked-1", "UNLINKED_MARKER_1")
            indexed = ud.index_bundle(db, bundle1)
            session_id = indexed["session_id"]
            self.assertIsNone(indexed["project_id"])
            bundle2 = _unlinked_bundle("sess-unlinked-2", "UNLINKED_MARKER_2", cwd=None)
            indexed2 = ud.index_bundle(db, bundle2)
            session_id2 = indexed2["session_id"]
            self.assertIsNone(indexed2["project_id"])

            console = uc.ConsoleService(db, runtime=runtime)
            # Internal view/search/archive for unlinked pure conversations stays available.
            unlinked = console.sessions({"project_id": "__unlinked__"})
            self.assertEqual(unlinked["count"], 2)
            detail = console.messages({"session_id": session_id})
            self.assertEqual(len(detail["messages"]), 2)
            hits = console.search({"query": "UNLINKED_MARKER_1", "project_id": "__unlinked__"})
            self.assertEqual(hits["count"], 2)

            project_dir = root / "real-project"
            (project_dir / "app").mkdir(parents=True)
            (project_dir / "app" / "main.py").write_text("print('linked project')\n", encoding="utf-8")
            handoff_only = root / "handoff-only"
            handoff_only.mkdir()
            (handoff_only / "AGENTTRANSFER_HANDOFF.md").write_text("handoff", encoding="utf-8")
            with self.assertRaises(uc.ConsoleError) as ctx:
                console.link_session_project({"session_id": session_id, "root_path": str(handoff_only)})
            self.assertEqual(ctx.exception.code, "project_code_required")

            linked = console.link_session_project(
                {"session_id": session_id, "root_path": str(project_dir)}
            )
            link = linked["manual_project_link"]
            self.assertTrue(linked["project_created"])
            self.assertEqual(link["kind"], "manual_project_link")
            self.assertEqual(link["verification"]["source_attribution"], "native_source_recorded")
            self.assertEqual(link["verification"]["project_ownership"], "user_declared_unverified")
            self.assertFalse(link["verification"]["verified"])
            self.assertEqual(link["project"]["root_path"], str(project_dir.resolve()))
            detail_after = console.messages({"session_id": session_id})
            self.assertEqual(detail_after["session"]["project_id"], linked["project"]["id"])
            self.assertEqual(
                detail_after["session"]["metadata"]["manual_project_link"]["project"]["project_id"],
                linked["project"]["id"],
            )
            # linked messages are searchable and archived under the project
            project_hits = console.search({"query": "UNLINKED_MARKER_1", "project_id": linked["project"]["id"]})
            self.assertEqual(project_hits["count"], 2)
            self.assertEqual(console.sessions({"project_id": "__unlinked__"})["count"], 1)
            with self.assertRaises(uc.ConsoleError) as ctx:
                console.link_session_project({"session_id": session_id, "root_path": str(project_dir)})
            self.assertEqual(ctx.exception.code, "already_linked")

            # Re-indexing the same source preserves the manual link and message project association.
            rescanned = ud.index_bundle(db, bundle1)
            self.assertEqual(rescanned["project_id"], linked["project"]["id"])
            detail_rescan = console.messages({"session_id": session_id})
            self.assertEqual(
                detail_rescan["session"]["metadata"]["manual_project_link"]["project"]["project_id"],
                linked["project"]["id"],
            )
            self.assertEqual(
                console.search({"query": "UNLINKED_MARKER_1", "project_id": linked["project"]["id"]})["count"],
                2,
            )

            # Original cwd inside the selected project marks ownership as verified.
            bundle3 = _unlinked_bundle(
                "sess-unlinked-3",
                "UNLINKED_MARKER_3",
                cwd=str(project_dir / "app"),
            )
            indexed3 = ud.index_bundle(db, bundle3)
            linked2 = console.link_session_project(
                {"session_id": indexed3["session_id"], "root_path": str(project_dir)}
            )
            self.assertTrue(linked2["manual_project_link"]["verification"]["verified"])
            self.assertEqual(
                linked2["manual_project_link"]["verification"]["project_ownership"],
                "cwd_matches_project",
            )
            self.assertEqual(
                linked2["manual_project_link"]["verification"]["source_attribution"],
                "native_source_recorded",
            )

            host_js = (TOOLS.parent / "app" / "host" / "console.js").read_text(encoding="utf-8")
            host_py = (TOOLS / "agenttransfer_host.py").read_text(encoding="utf-8")
            self.assertIn("unified/session-link-project", host_js)
            self.assertIn("unified/session-link-project", host_py)
            self.assertIn("sessionProjectLinkHtml", host_js)


if __name__ == "__main__":
    unittest.main()
