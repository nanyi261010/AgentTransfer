"""Unit tests for Phase 27 experiment workbench (no fabricated human/model trials)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import phase27_experiments as exp  # noqa: E402


def _evidence_file(base: Path) -> str:
    path = base / "evidence" / "receiver-notes.txt"
    exp.write_text(path, "真实接收者手写记录占位\n")
    return str(path)


def _trial(base: Path, project: str, arm: str, trial: int, **overrides) -> dict:
    record = {
        "project": project,
        "arm": arm,
        "trial": trial,
        "receiver_type": "human",
        "receiver_id": "R-001",
        "started_at": "2026-12-18T10:00:00+08:00",
        "finished_at": "2026-12-18T10:10:00+08:00",
        "handoff_ready_seconds": 60,
        "first_effective_edit_seconds": 120,
        "total_seconds": 600,
        "requirement_total": 4,
        "requirement_preserved": 3,
        "rule_violations": 0,
        "first_acceptance_passed": False,
        "manual_explanations_required": True,
        "token_usage": 12000,
        "expected_files_total": 10,
        "expected_files_restored": 9,
        "evidence_paths": [_evidence_file(base)],
    }
    record.update(overrides)
    return record


class Phase27ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="at-phase27-unit-")
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_protocol_has_27_pending_slots_and_real_blockers(self):
        protocol = exp.default_protocol()
        self.assertEqual(protocol["planned_trials"], 27)
        self.assertEqual(len(protocol["slots"]), 27)
        self.assertEqual(len({s["slot_id"] for s in protocol["slots"]}), 27)
        self.assertTrue(all(s["status"] == "pending_real_receiver" for s in protocol["slots"]))
        blockers = exp.detect_blockers()
        codes = {b["code"] for b in blockers}
        self.assertIn("off_machine_receiver_missing", codes)
        self.assertIn("second_human_participant_missing", codes)
        self.assertIn("independent_model_not_available", codes)
        self.assertIn("a11_real_off_machine_pending", codes)

    def test_validation_rejects_missing_fields_and_bad_receiver_type(self):
        bad = _trial(self.root, "python-lab-booking", "A", 1)
        bad.pop("finished_at")
        with self.assertRaises(exp.ExperimentError) as ctx:
            exp.validate_and_normalize_trial(bad)
        self.assertEqual(ctx.exception.code, "trial_missing_fields")
        auto = _trial(self.root, "python-lab-booking", "A", 1, receiver_type="automated_rehearsal_no_human")
        with self.assertRaises(exp.ExperimentError) as ctx2:
            exp.validate_and_normalize_trial(auto)
        self.assertEqual(ctx2.exception.code, "trial_bad_receiver")

    def test_validation_rejects_missing_evidence_and_bad_slot(self):
        missing = _trial(self.root, "python-lab-booking", "A", 1, evidence_paths=[str(self.root / "no-such.txt")])
        with self.assertRaises(exp.ExperimentError) as ctx:
            exp.validate_and_normalize_trial(missing)
        self.assertEqual(ctx.exception.code, "trial_evidence_not_found")
        bad_slot = _trial(self.root, "python-lab-booking", "A", 4)
        with self.assertRaises(exp.ExperimentError) as ctx2:
            exp.validate_and_normalize_trial(bad_slot)
        self.assertEqual(ctx2.exception.code, "trial_bad_index")
        bad_counts = _trial(self.root, "python-lab-booking", "A", 1, requirement_total=2, requirement_preserved=3)
        with self.assertRaises(exp.ExperimentError) as ctx3:
            exp.validate_and_normalize_trial(bad_counts)
        self.assertEqual(ctx3.exception.code, "trial_bad_requirement_counts")

    def test_append_and_aggregate_do_not_fabricate_pending_slots(self):
        out = self.root / "out"
        empty = exp.aggregate_trials([], exp.default_protocol())
        self.assertEqual(empty["planned"], 27)
        self.assertEqual(empty["completed"], 0)
        self.assertFalse(empty["all_completed"])
        self.assertIsNone(empty["arms"]["A"]["mean_total_seconds"])
        record = exp.append_trial_record(out, _trial(self.root, "python-lab-booking", "B", 2))
        self.assertEqual(record["schema_version"], exp.TRIAL_SCHEMA)
        self.assertEqual(record["requirement_retention"], 0.75)
        self.assertTrue(record["counts_as_real_trial"])
        with self.assertRaises(exp.ExperimentError) as ctx:
            exp.append_trial_record(out, _trial(self.root, "python-lab-booking", "B", 2))
        self.assertEqual(ctx.exception.code, "trial_slot_duplicate")
        records = exp.load_trial_records(out)
        self.assertEqual(len(records), 1)
        agg = exp.aggregate_trials(records, exp.default_protocol())
        self.assertEqual(agg["completed"], 1)
        self.assertEqual(agg["pending"], 26)
        self.assertEqual(agg["arms"]["B"]["completed"], 1)
        self.assertEqual(agg["arms"]["B"]["mean_requirement_retention"], 0.75)
        self.assertEqual(agg["arms"]["B"]["mean_code_restore_ratio"], 0.9)
        self.assertEqual(agg["arms"]["A"]["completed"], 0)
        self.assertIsNone(agg["arms"]["A"]["first_acceptance_pass_rate"])

    def test_summarize_test_output_parses_unittest_and_node(self):
        uni = exp.summarize_test_output(1, "", "Ran 11 tests in 0.1s\n\nFAILED (failures=2)\n")
        self.assertEqual(uni["tests_ran"], 11)
        self.assertEqual(uni["failures"], 2)
        self.assertFalse(uni["ok"])
        ok = exp.summarize_test_output(0, "Ran 3 tests in 0.0s\nOK\n", "")
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["failures"], 0)
        node = exp.summarize_test_output(1, "FAIL: x\nVue ticket tests: 3 passed, 2 failed\n", "")
        self.assertEqual(node["node_passed"], 3)
        self.assertEqual(node["node_failed"], 2)

    def test_material_audit_for_source_archive(self):
        arm_dir = self.root / "arms" / "A"
        zip_path = arm_dir / "source-and-task.zip"
        arm_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("task.md", "# 任务\n")
            zf.writestr("source/app.py", "print('hello')\n")
        manifest = {
            "schema_version": exp.EXPERIMENT_SCHEMA,
            "project": "python-lab-booking",
            "arm": "A",
            "kind": "source_archive_plus_task",
            "archive_path": str(zip_path),
            "archive_sha256": exp.sha256_file(zip_path),
            "archive_bytes": zip_path.stat().st_size,
        }
        exp.write_text(arm_dir / "material-manifest.json", json.dumps(manifest))
        project = {"id": "python-lab-booking", "task_prompt": "x"}
        audit = exp.audit_handoff_material(project, "A", arm_dir)
        self.assertTrue(audit["archive_exists"])
        self.assertTrue(audit["sha_matches_manifest"])
        self.assertTrue(audit["has_task_md"])
        self.assertFalse(audit["has_handoff_doc"])
        self.assertTrue(audit["has_full_source"])
        self.assertEqual(audit["audit_kind"], "artifact_audit_not_receiver_trial")

    def test_friction_and_a11_blocker_package_written(self):
        out = self.root / "phase27"
        friction_path = exp.write_friction_records(out)
        friction = json.loads(Path(friction_path).read_text(encoding="utf-8"))
        ids = [f["id"] for f in friction["frictions"]]
        self.assertEqual(ids, ["FR-27-01", "FR-27-02", "FR-27-03"])
        self.assertEqual(sum(1 for f in friction["frictions"] if f["status"] == "resolved"), 2)
        status = exp.write_a11_blocker_package(out)
        self.assertEqual(status["status"], "pending_real_off_machine")
        self.assertFalse(status["local_preflight"]["non_developer_available"])
        template = out / "a11" / "A11-阶段27-待执行记录.md"
        self.assertTrue(template.is_file())
        text = template.read_text(encoding="utf-8")
        self.assertIn("待执行", text)
        self.assertIn("严禁", text)

    def test_fingerprint_and_hashes_are_stable(self):
        root = self.root / "tree"
        exp.write_text(root / "a.txt", "hello\n")
        exp.write_text(root / "sub" / "b.txt", "world\n")
        fp1 = exp.fingerprint_tree(root)
        fp2 = exp.fingerprint_tree(root)
        self.assertEqual(fp1, fp2)
        self.assertEqual(sorted(fp1), ["a.txt", "sub/b.txt"])
        self.assertEqual(exp.sha256_bytes(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


if __name__ == "__main__":
    unittest.main()
