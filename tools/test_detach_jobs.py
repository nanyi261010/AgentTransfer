"""Phase 17 L1-L5 / S1-S7: detach locks, job state and idempotency.

All fixtures are temporary. No real Claude/Codex home is read or written.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import detach_jobs as dj  # noqa: E402
import passport_common as pc  # noqa: E402

PASSPORT_CLI = TOOLS / "passport.py"


def dead_pid() -> int:
    candidate = 999999
    while dj.process_alive(candidate):
        candidate += 1
    return candidate


def write_lock(runtime: Path, key: str, *, pid: int | None = None, token: str = "old-token") -> Path:
    path = dj.lock_path(runtime, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    metadata = {
        "schema_version": dj.LOCK_SCHEMA,
        "key": key,
        "job_id": "dt-old",
        "owner_token": token,
        "pid": dead_pid() if pid is None else pid,
        "host": "cli",
        "created_at": dj.now_iso(),
    }
    path.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    return path


def create_published(
    runtime: Path,
    key: str,
    out: Path,
    *,
    job_id: str = "dt-published",
    result: dict | None = None,
) -> dict:
    state = dj.create_job(
        runtime,
        key=key,
        source={"kind": "claude", "session_id": "s1"},
        out=out,
        job_id=job_id,
    )
    return dj.transition(runtime, job_id, "published", result=result or {"passport": str(out)})


class LockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = dj.resolve_runtime(Path(self.temp.name) / "runtime")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_l1_acquire_release(self) -> None:
        lock = dj.acquire_lock(self.runtime, "claude:s1", job_id="dt-l1")
        self.assertTrue(Path(lock["path"]).is_file())
        with self.assertRaises(dj.DetachJobError) as raised:
            dj.acquire_lock(self.runtime, "claude:s1", job_id="dt-l1b")
        self.assertEqual(raised.exception.code, "detach_locked")
        self.assertFalse(dj.release_lock(self.runtime, "claude:s1", "wrong-token"))
        self.assertTrue(Path(lock["path"]).is_file())
        self.assertTrue(dj.release_lock(self.runtime, "claude:s1", lock["owner_token"]))
        self.assertFalse(Path(lock["path"]).exists())
        again = dj.acquire_lock(self.runtime, "claude:s1", job_id="dt-l1c")
        self.assertTrue(dj.release_lock(self.runtime, "claude:s1", again["owner_token"]))

    def test_l2_concurrent_same_key(self) -> None:
        results: list[str] = []
        barrier = threading.Barrier(2)
        tokens: list[str] = []

        def worker() -> None:
            barrier.wait()
            try:
                lock = dj.acquire_lock(self.runtime, "codex:thread-1", job_id=dj.new_job_id())
                tokens.append(lock["owner_token"])
                results.append("ok")
            except dj.DetachJobError as exc:
                results.append(exc.code)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ["detach_locked", "ok"])
        self.assertEqual(len(tokens), 1)
        self.assertTrue(dj.release_lock(self.runtime, "codex:thread-1", tokens[0]))

    def test_l3_cli_and_api_share_lock(self) -> None:
        lock = dj.acquire_lock(self.runtime, "claude:s-cli", job_id="dt-api", host="desktop")
        out = Path(self.temp.name) / "out"
        completed = subprocess.run(
            [
                sys.executable,
                str(PASSPORT_CLI),
                "detach",
                "--source",
                "claude",
                "--session",
                "s-cli",
                "--out",
                str(out),
                "--runtime",
                str(self.runtime),
                "--json",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["error"]["code"], "detach_locked")
        self.assertFalse(out.exists())
        dj.release_lock(self.runtime, "claude:s-cli", lock["owner_token"])

    def test_l4_dead_pid_stale_and_force(self) -> None:
        key = "claude:s-dead"
        path = write_lock(self.runtime, key)
        info = dj.lock_info(self.runtime, key)
        self.assertTrue(info["stale"])
        self.assertEqual(info["stale_reason"], "owner_dead")
        with self.assertRaises(dj.DetachJobError) as raised:
            dj.acquire_lock(self.runtime, key, job_id="dt-l4")
        self.assertEqual(raised.exception.code, "lock_stale")
        self.assertTrue(path.exists())
        forced = dj.acquire_lock(
            self.runtime, key, job_id="dt-l4", force_stale=True
        )
        self.assertTrue(forced["forced"])
        self.assertEqual(forced["stale_reason"], "owner_dead")
        archived = list(dj.archive_dir(self.runtime).glob("*.stale.json"))
        self.assertEqual(len(archived), 1)
        current = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(current["owner_token"], forced["owner_token"])
        self.assertTrue(dj.release_lock(self.runtime, key, forced["owner_token"]))

    def test_l5_corrupt_metadata_is_stale_not_deleted(self) -> None:
        key = "codex:s-corrupt"
        path = dj.lock_path(self.runtime, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not-json", encoding="utf-8")
        info = dj.lock_info(self.runtime, key)
        self.assertTrue(info["stale"])
        self.assertEqual(info["stale_reason"], "lock_invalid")
        with self.assertRaises(dj.DetachJobError) as raised:
            dj.acquire_lock(self.runtime, key, job_id="dt-l5")
        self.assertEqual(raised.exception.code, "lock_stale")
        self.assertTrue(path.exists())
        forced = dj.acquire_lock(
            self.runtime, key, job_id="dt-l5", force_stale=True
        )
        archived = list(dj.archive_dir(self.runtime).glob("*.stale.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(encoding="utf-8"), "{not-json")
        dj.release_lock(self.runtime, key, forced["owner_token"])


class StateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = dj.resolve_runtime(Path(self.temp.name) / "runtime")
        self.out = Path(self.temp.name) / "passport"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _job(self, key: str = "claude:s-state", job_id: str = "dt-state") -> dict:
        return dj.create_job(
            self.runtime,
            key=key,
            source={"kind": "claude", "session_id": "s-state"},
            out=self.out,
            temp_out=str(self.out.parent / (self.out.name + ".tmp-*")),
            job_id=job_id,
        )

    def test_s1_normal_sequence(self) -> None:
        self._job()
        for stage in ("snapshotting", "parsing", "verifying"):
            state = dj.transition(self.runtime, "dt-state", stage)
            self.assertEqual(state["state"], stage)
        final = dj.transition(
            self.runtime, "dt-state", "published", result={"passport": str(self.out)}
        )
        self.assertEqual(final["state"], "published")
        states = [step["name"] for step in final["steps"]]
        self.assertEqual(
            states,
            ["probing", "snapshotting", "parsing", "verifying", "published"],
        )
        self.assertTrue(final["steps"][-1]["state"] == "done")
        events = dj.read_events(self.runtime, "dt-state", limit=50)
        transitions = [item for item in events if item.get("event") == "transition"]
        self.assertEqual(
            [item["to"] for item in transitions],
            ["snapshotting", "parsing", "verifying", "published"],
        )
        with self.assertRaises(dj.DetachJobError):
            dj.transition(self.runtime, "dt-state", "parsing")

    def test_s2_parse_failure_releases_lock(self) -> None:
        lock = dj.acquire_lock(self.runtime, "claude:s-state", job_id="dt-state")
        self._job()
        dj.transition(self.runtime, "dt-state", "parsing")
        failed = dj.transition(
            self.runtime,
            "dt-state",
            "failed",
            error={"code": "source_unavailable", "message": "bad jsonl", "detail": ""},
        )
        self.assertEqual(failed["state"], "failed")
        self.assertFalse(self.out.exists())
        self.assertTrue(dj.release_lock(self.runtime, "claude:s-state", lock["owner_token"]))
        retry = dj.acquire_lock(self.runtime, "claude:s-state", job_id="dt-state-2")
        self.assertTrue(dj.release_lock(self.runtime, "claude:s-state", retry["owner_token"]))

    def test_s3_verify_failure_never_publishes(self) -> None:
        self._job()
        dj.transition(self.runtime, "dt-state", "snapshotting")
        dj.transition(self.runtime, "dt-state", "parsing")
        dj.transition(self.runtime, "dt-state", "verifying")
        failed = dj.transition(
            self.runtime,
            "dt-state",
            "failed",
            error={"code": "passport_invalid", "message": "checksum", "detail": ""},
        )
        self.assertEqual(failed["state"], "failed")
        self.assertFalse(self.out.exists())
        self.assertNotIn("published", [step["name"] for step in failed["steps"]])

    def test_s4_reconcile_dead_job_and_published_lock(self) -> None:
        dj.create_job(
            self.runtime,
            key="claude:s-dead-job",
            source={"kind": "claude", "session_id": "s-dead-job"},
            out=self.out,
            job_id="dt-dead",
            pid=dead_pid(),
        )
        report = dj.reconcile(self.runtime)
        self.assertIn("dt-dead", report["interrupted"])
        state = dj.read_state(self.runtime, "dt-dead")
        self.assertEqual(state["state"], "interrupted")
        events = dj.read_events(self.runtime, "dt-dead", limit=20)
        self.assertTrue(any(item.get("event") == "reconciled_interrupted" for item in events))
        # Reconciliation never publishes or retries.
        self.assertFalse(self.out.exists())
        self.assertEqual(dj.read_state(self.runtime, "dt-dead")["state"], "interrupted")

        # Alive owner without a lock is left alone.
        dj.create_job(
            self.runtime,
            key="claude:s-alive",
            source={"kind": "claude", "session_id": "s-alive"},
            out=Path(self.temp.name) / "alive",
            job_id="dt-alive",
            pid=os.getpid(),
        )
        dj.reconcile(self.runtime)
        self.assertEqual(dj.read_state(self.runtime, "dt-alive")["state"], "probing")

        # Published job with a residual dead lock is cleaned.
        published = create_published(
            self.runtime,
            "claude:s-published-lock",
            Path(self.temp.name) / "published",
            job_id="dt-published-lock",
        )
        lock_path = write_lock(self.runtime, "claude:s-published-lock", token="residual")
        metadata = json.loads(lock_path.read_text(encoding="utf-8"))
        metadata["job_id"] = published["job_id"]
        lock_path.write_text(json.dumps(metadata), encoding="utf-8")
        report = dj.reconcile(self.runtime)
        self.assertIn("dt-published-lock", report["cleaned_locks"])
        self.assertFalse(lock_path.exists())

    def test_s5_s6_idempotency_decisions(self) -> None:
        out = Path(self.temp.name) / "same-out"
        create_published(self.runtime, "claude:s-idem", out, result={"passport": str(out)})
        with mock.patch.object(dj, "passport_valid", return_value=True):
            same = dj.check_output(self.runtime, "claude:s-idem", out)
            self.assertEqual(same["status"], "already_detached")
            other = dj.check_output(self.runtime, "claude:s-idem", Path(self.temp.name) / "other")
            self.assertEqual(other["status"], "already_detached_elsewhere")
        with mock.patch.object(dj, "passport_valid", return_value=False):
            invalid = dj.check_output(self.runtime, "claude:s-idem", out)
            self.assertEqual(invalid["status"], "existing_output_invalid")

    def test_cleanup_only_job_temp(self) -> None:
        out = Path(self.temp.name) / "cleanup-out"
        out.parent.mkdir(parents=True, exist_ok=True)
        job = dj.create_job(
            self.runtime,
            key="claude:s-cleanup",
            source={"kind": "claude", "session_id": "s-cleanup"},
            out=out,
            job_id="dt-cleanup",
            pid=os.getpid(),
        )
        own = out.parent / f"{out.name}.tmp-{os.getpid()}-own"
        foreign = out.parent / f"{out.name}.tmp-999999-foreign"
        own.mkdir()
        foreign.mkdir()
        dj.transition(
            self.runtime,
            "dt-cleanup",
            "failed",
            error={"code": "internal", "message": "simulated", "detail": ""},
        )
        result = dj.cleanup(self.runtime, "dt-cleanup", remove_temp=True)
        self.assertIn(str(own.resolve()), result["removed"])
        self.assertFalse(own.exists())
        self.assertTrue(foreign.exists())
        self.assertEqual(result["state"], "failed")

        published = create_published(
            self.runtime, "claude:s-cleanup-published", Path(self.temp.name) / "pub", job_id="dt-pub-clean"
        )
        with self.assertRaises(dj.DetachJobError) as raised:
            dj.cleanup(self.runtime, "dt-pub-clean")
        self.assertEqual(raised.exception.code, "cleanup_not_allowed")

        lock = dj.acquire_lock(self.runtime, "claude:s-cleanup-lock", job_id="dt-clean-lock")
        dj.create_job(
            self.runtime,
            key="claude:s-cleanup-lock",
            source={"kind": "claude", "session_id": "s-cleanup-lock"},
            out=Path(self.temp.name) / "locked-out",
            job_id="dt-clean-lock",
        )
        dj.transition(
            self.runtime,
            "dt-clean-lock",
            "failed",
            error={"code": "internal", "message": "simulated", "detail": ""},
        )
        with self.assertRaises(dj.DetachJobError) as raised:
            dj.cleanup(self.runtime, "dt-clean-lock")
        self.assertEqual(raised.exception.code, "detach_locked")
        dj.release_lock(self.runtime, "claude:s-cleanup-lock", lock["owner_token"])

    def test_s7_output_not_empty(self) -> None:
        out = Path(self.temp.name) / "full-out"
        out.mkdir()
        (out / "foreign.txt").write_text("foreign\n", encoding="utf-8")
        result = dj.check_output(self.runtime, "claude:s-empty", out)
        self.assertEqual(result["status"], "output_not_empty")
        self.assertTrue((out / "foreign.txt").is_file())

    def test_key_shapes(self) -> None:
        self.assertEqual(dj.key_for_claude("abc"), "claude:abc")
        self.assertEqual(dj.key_for_codex("thread"), "codex:thread")
        bundle = Path(self.temp.name) / "handoff.json"
        bundle.write_text("{}\n", encoding="utf-8")
        self.assertTrue(dj.key_for_legacy(bundle).startswith("legacy:"))
        self.assertEqual(len(dj.key_for_legacy(bundle)), len("legacy:") + 16)
        with self.assertRaises(dj.DetachJobError):
            dj.key_for_claude("../escape")


if __name__ == "__main__":
    unittest.main(verbosity=2)
