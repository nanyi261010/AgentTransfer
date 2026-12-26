"""Phase-11 tests: Project Passport bundle -> handoff overlay import."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

from import_project_passport import BundleImporter, ImportError_  # noqa: E402


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class ProjectPassportImportTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.base = Path(self._temp.name)
        self.bundle = self.base / "bundle"
        self.baseline = self.bundle / "checkpoint" / "baseline"
        self.baseline.mkdir(parents=True)
        subprocess.run(["git", "-C", str(self.baseline), "init"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.baseline), "config", "user.email", "test@example.com"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.baseline), "config", "user.name", "Test"],
            check=True,
            capture_output=True,
        )
        (self.baseline / "app").mkdir()
        (self.baseline / "app" / "orders.py").write_text("old\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(self.baseline), "add", "app/orders.py"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.baseline), "commit", "-m", "baseline"],
            check=True,
            capture_output=True,
        )
        head = subprocess.run(
            ["git", "-C", str(self.baseline), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        user_text = "Implement refund_line in app/orders.py."
        assistant_text = "I will apply the cumulative rule."
        record_a = "a" * 64
        record_b = "b" * 64
        events = [
            {
                "event_id": "ev-user-1",
                "record_index": 1,
                "timestamp": "2026-11-22T09:44:22.785Z",
                "role": "user",
                "text": user_text,
                "record_sha256": record_a,
                "source_id": "src-test",
            },
            {
                "event_id": "ev-assistant-1",
                "record_index": 2,
                "timestamp": "2026-11-22T09:45:00.000Z",
                "role": "assistant",
                "text": assistant_text,
                "record_sha256": record_b,
                "source_id": "src-test",
            },
        ]
        events_path = self.bundle / "history" / "events" / "events.jsonl"
        events_path.parent.mkdir(parents=True)
        events_path.write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events),
            encoding="utf-8",
        )
        ref = {
            "source_id": "src-test",
            "event_id": "ev-user-1",
            "record_index": 1,
            "record_sha256": record_a,
            "text_sha256": sha256_hex(user_text.encode("utf-8")),
        }
        state = {
            "schema_version": 1,
            "current_work": [
                {
                    "id": "current-work-1",
                    "statement": "refund_line is unfinished.",
                    "status": "in_progress",
                    "evidence_refs": [ref],
                }
            ],
            "constraints": [
                {
                    "id": "constraint-allowed",
                    "statement": "Only app/orders.py and tests/ may change.",
                    "scope": {"branch": "main", "paths": ["app/orders.py", "tests/"]},
                    "source_kind": "user_explicit",
                    "evidence_refs": [ref],
                }
            ],
            "decisions": [
                {
                    "id": "decision-rule",
                    "statement": "Use the cumulative target.",
                    "status": "active",
                    "rationale": "Accounting rule applies.",
                    "evidence_refs": [ref],
                }
            ],
            "checklist": [
                {
                    "id": "check-run",
                    "statement": "Run python -m pytest -q.",
                    "reason": "Tests must pass.",
                    "applies_to": ["tests/"],
                    "evidence_refs": [ref],
                }
            ],
            "failures": [],
            "unknowns": [{"question": "Is the policy active?"}],
            "coverage_notes": ["Coverage note"],
        }
        write_json(self.bundle / "state" / "state-v001.json", state)
        (self.bundle / "task.md").write_text(
            "# Test task\n\nImplement `refund_line`.\n\n"
            "Allowed paths: `app/orders.py`, `tests/`.\n"
            "Run `python -m pytest -q` and report.\n",
            encoding="utf-8",
        )
        write_json(
            self.bundle / "dependencies.json",
            {
                "dependencies": [
                    {
                        "name": "test-mcp",
                        "kind": "mcp_stdio",
                        "required": True,
                        "receiver_setup": {"command": "python"},
                        "verification": {
                            "action": "Call get_version once.",
                            "expected": {"version": "1.0"},
                        },
                    }
                ]
            },
        )
        staged_patch = (
            "diff --git a/app/orders.py b/app/orders.py\n"
            "--- a/app/orders.py\n"
            "+++ b/app/orders.py\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        ).encode("utf-8")
        unstaged_patch = (
            "diff --git a/app/orders.py b/app/orders.py\n"
            "--- a/app/orders.py\n"
            "+++ b/app/orders.py\n"
            "@@ -1 +1 @@\n"
            "-new\n"
            "+newer\n"
        ).encode("utf-8")
        (self.bundle / "checkpoint" / "staged.patch").write_bytes(staged_patch)
        (self.bundle / "checkpoint" / "unstaged.patch").write_bytes(unstaged_patch)
        extra_bytes = b"def test_new():\n    assert True\n"
        extra = self.bundle / "checkpoint" / "extras" / "tests" / "test_new.py"
        extra.parent.mkdir(parents=True)
        extra.write_bytes(extra_bytes)
        write_json(
            self.bundle / "checkpoint" / "manifest.json",
            {
                "baseline": {"branch": "main", "dir": "baseline", "head": head},
                "created_at": "2026-11-22T11:02:04.833580Z",
                "excluded_untracked": [],
                "extras": [
                    {
                        "path": "tests/test_new.py",
                        "sha256": sha256_hex(extra_bytes),
                        "size": len(extra_bytes),
                    }
                ],
                "patches": {
                    "staged": {
                        "path": "staged.patch",
                        "sha256": sha256_hex(staged_patch),
                        "size": len(staged_patch),
                    },
                    "unstaged": {
                        "path": "unstaged.patch",
                        "sha256": sha256_hex(unstaged_patch),
                        "size": len(unstaged_patch),
                    },
                },
                "source": {
                    "branch": "main",
                    "repo_root": str(self.baseline),
                    "head": head,
                },
                "status": {"entries": ["MM app/orders.py"]},
            },
        )
        write_json(
            self.bundle / "bundle.json",
            {
                "bundle_id": "bundle-test",
                "built_at": "2026-11-22T11:02:08.417103Z",
                "checkpoint_fingerprint": "c" * 64,
                "metadata": {
                    "scenario": "test-scenario",
                    "session_ids": ["session-test"],
                    "source_tool": {"name": "Codex CLI", "version": "0.155.0"},
                },
                "project_id": "project-test",
            },
        )

    def tearDown(self):
        self._temp.cleanup()

    def test_import_maps_real_fields(self):
        handoff, copies = BundleImporter(self.bundle).build()

        self.assertEqual(handoff["schema_version"], "agenttransfer.handoff.v0")
        self.assertFalse(handoff["sample"])
        self.assertEqual(handoff["data_origin"], "real")
        self.assertEqual(len(handoff["rules"]), 2)
        self.assertEqual(
            handoff["rules"][0]["evidence_refs"][0]["quote"],
            "Implement refund_line in app/orders.py.",
        )
        self.assertEqual(
            handoff["current_task"]["allowed_paths"], ["app/orders.py", "tests/"]
        )
        self.assertEqual(handoff["current_task"]["status"], "in_progress")
        self.assertEqual(handoff["current_task"]["verification"]["commands"][0]["command"], "python -m pytest -q")
        self.assertEqual(handoff["git_scene"]["staged"]["file_count"], 1)
        self.assertEqual(handoff["git_scene"]["unstaged"]["file_count"], 1)
        self.assertEqual(handoff["git_scene"]["untracked"]["files"][0]["path"], "tests/test_new.py")
        self.assertEqual(handoff["dependencies"]["entries"][0]["name"], "test-mcp")
        self.assertEqual(handoff["manifest"]["file_count"], 9)
        messages = handoff["source_and_scope"]["sources"][0]["sessions"][0]["messages"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(len(copies), 9)

    def test_evidence_hash_mismatch_fails_closed(self):
        state_path = self.bundle / "state" / "state-v001.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["constraints"][0]["evidence_refs"][0]["text_sha256"] = "0" * 64
        write_json(state_path, state)
        with self.assertRaises(ImportError_) as ctx:
            BundleImporter(self.bundle).build()
        self.assertIn("text_sha256", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
