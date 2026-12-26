"""Phase 26 reliability & security hardening tests."""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import dev_memory as dm  # noqa: E402
import host_integrations as hi  # noqa: E402
import portable_handoff as ph  # noqa: E402
import reliability as rel  # noqa: E402
import test_phase25_portable as p25t  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402


def wait_job(svc: uc.ConsoleService, job_id: str, timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = svc.get_job({"job_id": job_id})
        if job.get("status") not in uc.ACTIVE_JOB_STATUSES:
            return job
        time.sleep(0.05)
    raise TimeoutError(f"job timeout: {job_id}")


def legacy_token_estimation(text: str) -> int:
    text = text or ""
    cjk = 0
    other = 0
    for ch in text:
        if ch.isspace():
            continue
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF
            or 0xF900 <= code <= 0xFAFF
        ):
            cjk += 1
        else:
            other += 1
    tokens = cjk + math.ceil(other / 4) if (cjk or other) else 0
    if text and tokens == 0:
        tokens = 1
    return tokens


def rewrite_package_entry(src: Path, dest: Path, entry: str, new_bytes: bytes) -> Path:
    """Forge a valid-checksum package with the same package_id but different content."""
    with zipfile.ZipFile(src) as zf:
        names = [info.filename for info in zf.infolist() if not info.is_dir()]
        blobs = {name: zf.read(name) for name in names}
    blobs[entry] = new_bytes
    checksums = json.loads(blobs["checksums.json"].decode("utf-8"))
    checksums["files"][entry] = "sha256:" + rel.sha256_bytes(new_bytes)
    blobs["checksums.json"] = (json.dumps(checksums, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in blobs.items():
            zf.writestr(name, data)
    return dest


class Phase26ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="at-phase26-test-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_01_redaction_rules_and_structure(self):
        sample = (
            "OPENAI_API_KEY=plainvalue123456\n"
            "password: hunter2pass\n"
            "url=https://user:pw123456@example.test/path\n"
            "Authorization: Bearer abcdefghijklmnopqrstu\n"
            "aws=AKIAABCDEFGHIJKLMNOP\n"
            "token=ghp_1234567890abcdefghijklmnopqrstuvwxyz\n"
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NDU2In0.signaturevalue12345\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
            "普通文本与中文说明保持不变。"
        )
        result = rel.redact_text(sample, "demo")
        redacted = result["text"]
        for secret in (
            "plainvalue123456",
            "hunter2pass",
            "pw123456",
            "abcdefghijklmnopqrstu",
            "AKIAABCDEFGHIJKLMNOP",
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "signaturevalue12345",
            "MIIEowIBAAKCAQEA",
        ):
            self.assertNotIn(secret, redacted)
        self.assertIn("[REDACTED:ENV:OPENAI_API_KEY]", redacted)
        self.assertIn("[REDACTED:PASSWORD]", redacted)
        self.assertIn("[REDACTED:PRIVATE_KEY]", redacted)
        self.assertEqual(result["counts"]["private_key"], 1)
        self.assertGreaterEqual(result["counts"]["provider_token"], 2)
        self.assertIn("普通文本与中文说明保持不变。", redacted)
        findings_text = json.dumps(result["findings"], ensure_ascii=False)
        for secret in (
            "plainvalue123456",
            "hunter2pass",
            "pw123456",
            "abcdefghijklmnopqrstu",
            "AKIAABCDEFGHIJKLMNOP",
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "signaturevalue12345",
            "MIIEowIBAAKCAQEA",
        ):
            self.assertNotIn(secret, findings_text)
        # scan is read-only and redact_structure handles nested fields + skips hashes
        scanned = rel.scan_text(sample, "demo")
        self.assertGreaterEqual(scanned["findings_count"], result["findings_count"])
        self.assertTrue(scanned["counts"])
        structured = rel.redact_structure(
            {
                "content": "password=mysecret123",
                "content_hash": "sha256:keep-me",
                "nested": [{"args": {"api_key": "sk-abcdefghijklmnopqrstu"}}],
            },
            path="bundle",
        )
        self.assertNotIn("mysecret123", structured["value"]["content"])
        self.assertEqual(structured["value"]["content_hash"], "sha256:keep-me")
        self.assertIn("[REDACTED:", structured["value"]["nested"][0]["args"]["api_key"])
        self.assertTrue(structured["changed"])
        # env names: only the value is redacted; placeholder contains variable name
        env_only = rel.redact_text("DB_PASSWORD=myplainvalue1234", "env")
        self.assertIn("DB_PASSWORD=[REDACTED:ENV:DB_PASSWORD]", env_only["text"])

    def test_02_export_redaction_keeps_local_raw_and_is_importable(self):
        repo, _clone = p25t.python_fixture(self.tmp / "fixture")
        db = self.tmp / "fixture.db"
        seeded = p25t.seed_project(
            db,
            repo,
            source="codex",
            sid="secret-session",
            text="配置 OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx 与 password=hunter2pass，仅用于导出测试。",
            title="含密钥会话",
        )
        project_id = seeded["project"]["id"]
        session_id = seeded["session"]["id"]
        raw_db_con = sqlite3.connect(db)
        raw_content = raw_db_con.execute("SELECT content FROM messages WHERE session_id=? ORDER BY seq LIMIT 1", (session_id,)).fetchone()[0]
        raw_db_con.close()
        self.assertIn("sk-abcdefghijklmnopqrstuvwx", raw_content)
        runtime = self.tmp / "runtime"
        svc = uc.ConsoleService(db, runtime)
        redacted_path = self.tmp / "redacted.json"
        raw_path = self.tmp / "raw.json"
        default_path = self.tmp / "default.json"

        j1 = svc.start_export({"session_ids": [session_id], "path": str(redacted_path), "redaction_mode": "redacted"})
        self.assertEqual(wait_job(svc, j1["job_id"])["status"], "succeeded")
        j2 = svc.start_export({"session_ids": [session_id], "path": str(raw_path), "redaction_mode": "raw"})
        self.assertEqual(wait_job(svc, j2["job_id"])["status"], "succeeded")
        j3 = svc.start_export({"session_ids": [session_id], "path": str(default_path)})
        self.assertEqual(wait_job(svc, j3["job_id"])["status"], "succeeded")

        redacted_doc = json.loads(redacted_path.read_text(encoding="utf-8"))
        raw_doc = json.loads(raw_path.read_text(encoding="utf-8"))
        default_doc = json.loads(default_path.read_text(encoding="utf-8"))
        redacted_text = json.dumps(redacted_doc, ensure_ascii=False)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", redacted_text)
        self.assertNotIn("hunter2pass", redacted_text)
        self.assertIn("[REDACTED:PROVIDER_TOKEN]", redacted_text)
        self.assertTrue(redacted_doc["redaction"]["applied"])
        self.assertTrue(redacted_doc["redaction"]["local_raw_preserved"])
        self.assertGreaterEqual(redacted_doc["redaction"]["findings_count"], 2)
        msg = redacted_doc["sessions"][0]["messages"][0]
        self.assertEqual(msg["content_hash"], ud.content_hash(msg["content"]))
        # raw and default (API compatibility) keep raw content with explicit warning
        self.assertIn("sk-abcdefghijklmnopqrstuvwx", raw_path.read_text(encoding="utf-8"))
        self.assertIn("sk-abcdefghijklmnopqrstuvwx", default_path.read_text(encoding="utf-8"))
        self.assertFalse(raw_doc["redaction"]["applied"])
        self.assertFalse(default_doc["redaction"]["applied"])
        self.assertIn("raw_export_contains_sensitive_information", raw_doc.get("warnings", []))
        # local raw database record remains untouched
        con = sqlite3.connect(db)
        stored = con.execute("SELECT content FROM messages WHERE session_id=? ORDER BY seq LIMIT 1", (session_id,)).fetchone()[0]
        con.close()
        self.assertEqual(stored, raw_content)
        # redacted copy can be imported and carries placeholders, not secrets
        db2 = self.tmp / "import-redacted.db"
        svc2 = uc.ConsoleService(db2, self.tmp / "runtime2")
        svc2.overview()
        j4 = svc2.start_import({"path": str(redacted_path)})
        done = wait_job(svc2, j4["job_id"])
        self.assertEqual(done["status"], "succeeded")
        con = sqlite3.connect(db2)
        imported_text = "\n".join(row[0] for row in con.execute("SELECT content FROM messages").fetchall())
        con.close()
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", imported_text)
        self.assertIn("[REDACTED:PROVIDER_TOKEN]", imported_text)

    def test_03_duplicate_import_protection_and_resume(self):
        repo, _clone = p25t.python_fixture(self.tmp / "fixture")
        db = self.tmp / "fixture.db"
        s1 = p25t.seed_project(db, repo, source="codex", sid="dup-1", text="第一次会话内容 DUP_ONE")
        s2 = p25t.seed_project(db, repo, source="codex", sid="dup-2", text="第二次会话内容 DUP_TWO")
        bundle_path = self.tmp / "bundle.json"
        svc = uc.ConsoleService(db, self.tmp / "rt-src")
        job = svc.start_export({"session_ids": [s1["session"]["id"], s2["session"]["id"]], "path": str(bundle_path), "redaction_mode": "redacted"})
        self.assertEqual(wait_job(svc, job["job_id"])["status"], "succeeded")
        target_db = self.tmp / "target.db"
        target_svc = uc.ConsoleService(target_db, self.tmp / "rt-target")
        target_svc.overview()
        first = wait_job(target_svc, target_svc.start_import({"path": str(bundle_path)})["job_id"])
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(first["result"]["totals"]["imported_sessions"], 2)
        con = sqlite3.connect(target_db)
        count_before = con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        msg_before = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        existing_id = con.execute("SELECT id FROM sessions WHERE source='imported' AND source_session_id LIKE '%dup-1%'").fetchone()[0]
        con.close()
        second = wait_job(target_svc, target_svc.start_import({"path": str(bundle_path)})["job_id"])
        self.assertEqual(second["status"], "succeeded")
        self.assertEqual(second["result"]["totals"]["imported_sessions"], 0)
        self.assertEqual(second["result"]["totals"]["skipped_sessions"], 2)
        self.assertEqual(second["result"]["totals"]["duplicate_protected_sessions"], 2)
        self.assertEqual(len(second["result"]["duplicate_protection"]["duplicates"]), 2)
        self.assertTrue(all(d["reason"] == "duplicate_import_protected" for d in second["result"]["duplicate_protection"]["duplicates"]))
        con = sqlite3.connect(target_db)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], count_before)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0], msg_before)
        self.assertEqual(con.execute("SELECT id FROM sessions WHERE source='imported' AND source_session_id LIKE '%dup-1%'").fetchone()[0], existing_id)
        con.close()
        # Resume after interruption: only one session already exists, re-import brings the missing one without touching existing.
        resume_db = self.tmp / "resume.db"
        resume_svc = uc.ConsoleService(resume_db, self.tmp / "rt-resume")
        resume_svc.overview()
        doc = json.loads(bundle_path.read_text(encoding="utf-8"))
        partial_doc = dict(doc, sessions=[doc["sessions"][0]])
        partial_path = self.tmp / "partial.json"
        partial_path.write_text(json.dumps(partial_doc, ensure_ascii=False), encoding="utf-8")
        partial = wait_job(resume_svc, resume_svc.start_import({"path": str(partial_path)})["job_id"])
        self.assertEqual(partial["status"], "succeeded")
        con = sqlite3.connect(resume_db)
        first_partial_id = con.execute("SELECT id FROM sessions WHERE source='imported'").fetchone()[0]
        con.close()
        resumed = wait_job(resume_svc, resume_svc.start_import({"path": str(bundle_path)})["job_id"])
        self.assertEqual(resumed["status"], "succeeded")
        self.assertEqual(resumed["result"]["totals"]["imported_sessions"], 1)
        self.assertEqual(resumed["result"]["totals"]["duplicate_protected_sessions"], 1)
        con = sqlite3.connect(resume_db)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions WHERE source='imported'").fetchone()[0], 2)
        self.assertEqual(con.execute("SELECT id FROM sessions WHERE source='imported' ORDER BY created_at LIMIT 1").fetchone()[0], first_partial_id)
        con.close()

    def test_04_portable_duplicate_restore_upload_and_identity_conflict(self):
        node_parent = Path(tempfile.mkdtemp(prefix="at-phase26-node-"))
        self.addCleanup(lambda: p25t.force_rmtree(node_parent))
        node_repo = p25t.node_fixture(node_parent)
        node_db = self.tmp / "node.db"
        seeded = p25t.seed_project(node_db, node_repo, source="claude", sid="node-p", text="Node 重复恢复保护测试 NODE_DUP_MARK。")
        pkg_runtime = self.tmp / "pkg-rt"
        pkg = ph.create_portable_package(
            node_db,
            project_id=seeded["project"]["id"],
            source="claude",
            session_ids=[seeded["session"]["id"]],
            scope="full_project",
            runtime=pkg_runtime,
            check_commands=[{"label": "Node 测试", "command": "node tests/run.js"}],
        )
        package_path = Path(pkg["package_path"])
        raw = package_path.read_bytes()
        rt = self.tmp / "restore-rt"
        up1 = ph.save_uploaded_package(raw, "my node 交接包.agentpassport", runtime=rt)
        up2 = ph.save_uploaded_package(raw, "重复上传.agentpassport", runtime=rt)
        self.assertFalse(up1["upload"]["reused"])
        self.assertTrue(up2["upload"]["reused"])
        self.assertEqual(up1["staged_path"], up2["staged_path"])
        self.assertEqual(len(list((rt / "imports").glob("*.agentpassport"))), 1)
        self.assertTrue(up2["duplicate_import"]["duplicate_import"])
        first = ph.restore_portable_package(package_path, runtime=rt)
        self.assertTrue(first["acceptance"]["overall"] in ("passed", "partial"))
        with self.assertRaises(ph.PortableError) as ctx:
            ph.restore_portable_package(package_path, runtime=rt)
        self.assertEqual(ctx.exception.code, "duplicate_restore")
        self.assertEqual(ctx.exception.detail["previous_restore"]["restore_id"], first["restore_id"])
        # explicit override allows an isolated duplicate copy
        again = ph.restore_portable_package(package_path, runtime=rt, allow_duplicate=True)
        self.assertNotEqual(again["restore_id"], first["restore_id"])
        # identity conflict: same package_id but modified content + recomputed checksums
        forged = self.tmp / "forged.agentpassport"
        rewrite_package_entry(package_path, forged, "materials/HANDOFF.md", b"# forged handoff content\n")
        insp = ph.inspect_portable_package(forged)
        self.assertEqual(insp["package_id"], pkg["package_id"])
        with self.assertRaises(ph.PortableError) as ctx2:
            ph.restore_portable_package(forged, runtime=rt)
        self.assertEqual(ctx2.exception.code, "package_identity_conflict")
        # original package still restores into a distinct target
        target = self.tmp / "fresh-target"
        fresh = ph.restore_portable_package(package_path, runtime=rt, target_dir=target)
        self.assertTrue((target / "package.json").is_file())
        self.assertEqual(Path(fresh["workspace"]), target.resolve())

    def test_05_concurrency_locks_and_parallel_writes(self):
        node_parent = Path(tempfile.mkdtemp(prefix="at-phase26-conc-"))
        self.addCleanup(lambda: p25t.force_rmtree(node_parent))
        node_repo = p25t.node_fixture(node_parent)
        node_db = self.tmp / "node.db"
        seeded = p25t.seed_project(node_db, node_repo, source="claude", sid="node-c", text="并发恢复测试 NODE_CONC_MARK。")
        pkg = ph.create_portable_package(
            node_db,
            project_id=seeded["project"]["id"],
            source="claude",
            session_ids=[seeded["session"]["id"]],
            scope="full_project",
            runtime=self.tmp / "pkg-rt",
        )
        package_path = Path(pkg["package_path"])
        rt = self.tmp / "rt"
        # Lock contention is explicit, retryable, and creates no partial directory.
        with rel.operation_lock(rt, "portable-restore", metadata={"test": "hold"}):
            with self.assertRaises(ph.PortableError) as ctx:
                ph.restore_portable_package(package_path, runtime=rt)
            self.assertEqual(ctx.exception.code, "operation_locked")
            self.assertTrue(ctx.exception.detail.get("retryable"))
            self.assertFalse((rt / "restores").exists() and any((rt / "restores").iterdir()))
        self.assertEqual(rel.list_locks(rt), [])
        # Two real processes restore the same package to the same target simultaneously.
        target = self.tmp / "race-target"
        script = (
            "import json, sys\n"
            "sys.path.insert(0, " + json.dumps(str(TOOLS)) + ")\n"
            "import portable_handoff as ph\n"
            "try:\n"
            "    r = ph.restore_portable_package(sys.argv[1], runtime=sys.argv[2], target_dir=sys.argv[3])\n"
            "    print(json.dumps({'ok': True, 'restore_id': r['restore_id']}))\n"
            "except ph.PortableError as e:\n"
            "    print(json.dumps({'ok': False, 'code': e.code}))\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(package_path), str(rt), str(target)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            for _ in range(2)
        ]
        outputs = []
        for proc in procs:
            out, err = proc.communicate(timeout=90)
            self.assertEqual(proc.returncode, 0, err)
            outputs.append(json.loads(out.strip().splitlines()[-1]))
        successes = [item for item in outputs if item["ok"]]
        failures = [item for item in outputs if not item["ok"]]
        self.assertEqual(len(successes), 1, outputs)
        self.assertEqual(len(failures), 1, outputs)
        self.assertIn(
            failures[0]["code"],
            ("duplicate_restore", "operation_locked", "restore_target_exists"),
        )
        self.assertTrue((target / "package.json").is_file())
        self.assertEqual([p.name for p in (rt / "restores").glob(".staging-*")], [])
        self.assertEqual(rel.list_locks(rt), [])
        # Parallel writes keep SQLite healthy and never duplicate rows.
        db = self.tmp / "parallel.db"
        us.ensure_schema(db)
        writer = (
            "import sys\n"
            "sys.path.insert(0, " + json.dumps(str(TOOLS)) + ")\n"
            "import unified_store as us\n"
            "us.update_capture_settings(sys.argv[1], {'save_tool_arguments': True, 'excluded_projects': ['/tmp/p' + sys.argv[2]]})\n"
        )
        procs = [
            subprocess.Popen([sys.executable, "-c", writer, str(db), str(i)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in range(4)
        ]
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        health = us.database_health(db, runtime=rt)
        self.assertTrue(health["ok"], health)
        self.assertEqual(health["status"], "ok")
        settings = us.get_capture_settings(db)
        self.assertTrue(settings["save_tool_arguments"])
        self.assertEqual(len(settings["excluded_projects"]), 1)
        self.assertIn(settings["excluded_projects"][0], ["/tmp/p0", "/tmp/p1", "/tmp/p2", "/tmp/p3"])

    def test_06_interrupted_restore_recovery_is_safe(self):
        node_parent = Path(tempfile.mkdtemp(prefix="at-phase26-crash-"))
        self.addCleanup(lambda: p25t.force_rmtree(node_parent))
        node_repo = p25t.node_fixture(node_parent)
        node_db = self.tmp / "node.db"
        seeded = p25t.seed_project(node_db, node_repo, source="claude", sid="node-crash", text="中断恢复测试 NODE_CRASH_MARK。")
        pkg = ph.create_portable_package(
            node_db,
            project_id=seeded["project"]["id"],
            source="claude",
            session_ids=[seeded["session"]["id"]],
            scope="full_project",
            runtime=self.tmp / "pkg-rt",
        )
        rt = self.tmp / "rt"
        target = self.tmp / "target-after-crash"
        existing = self.tmp / "existing-project"
        existing.mkdir()
        (existing / "keep.txt").write_text("existing work must stay", encoding="utf-8")
        crash_script = (
            "import os,sys; sys.path.insert(0, r'" + str(TOOLS) + "'); "
            "import portable_handoff as ph; "
            "ph._commit_restore_staging = lambda *a, **k: os._exit(77); "
            "ph.restore_portable_package(sys.argv[1], runtime=sys.argv[2], target_dir=sys.argv[3])"
        )
        proc = subprocess.run(
            [sys.executable, "-c", crash_script, str(pkg["package_path"]), str(rt), str(target)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        self.assertEqual(proc.returncode, 77, proc.stderr)
        # Target and existing project untouched; journal/lock/staging left by dead process.
        self.assertFalse(target.exists())
        self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "existing work must stay")
        staging = list((rt / "restores").glob(".staging-*"))
        self.assertEqual(len(staging), 1)
        ops = rel.list_operations(rt)
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["status"], "running")
        self.assertEqual(len(rel.list_locks(rt)), 1)
        recovery = rel.recover_interrupted_operations(rt)
        self.assertEqual(recovery["interrupted_count"], 1)
        self.assertEqual(len(recovery["quarantined"]), 1)
        self.assertEqual(len(recovery["stale_locks_removed"]), 1)
        self.assertTrue(Path(recovery["quarantined"][0]["to"]).is_dir())
        self.assertFalse(staging[0].exists())
        self.assertEqual(rel.list_locks(rt), [])
        op_after = rel.list_operations(rt)[0]
        self.assertEqual(op_after["status"], "interrupted")
        self.assertEqual(op_after["recovery"]["action"], "quarantined_partial_staging")
        self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "existing work must stay")
        # Recovery is idempotent; a fresh restore to the same target now succeeds.
        second_recovery = rel.recover_interrupted_operations(rt)
        self.assertEqual(second_recovery["interrupted_count"], 0)
        result = ph.restore_portable_package(pkg["package_path"], runtime=rt, target_dir=target)
        self.assertTrue((target / "package.json").is_file())
        self.assertEqual(Path(result["workspace"]), target.resolve())
        self.assertEqual([p.name for p in (rt / "restores").glob(".staging-*")], [])

    def test_07_config_backup_rollback_and_host_integration_idempotency(self):
        db = self.tmp / "config.db"
        rt = self.tmp / "rt"
        svc = uc.ConsoleService(db, rt)
        svc.overview()
        workspace = self.tmp / "workspace"
        workspace.mkdir()
        mcp = workspace / hi.TRAE_MCP_PATH
        sidecar = workspace / hi.TRAE_SIDECAR_PATH
        artifacts = [str(mcp), str(sidecar)]
        before = svc.config_backup({"files": artifacts, "label": "配置初始状态"})
        self.assertFalse(before["reused"])
        reuse = svc.config_backup({"files": artifacts, "label": "配置初始状态"})
        self.assertTrue(reuse["reused"])
        self.assertTrue(reuse["unchanged"])
        self.assertEqual(reuse["backup_id"], before["backup_id"])
        # Repeated host integration configure must not create duplicate servers or extra backups.
        passport = self.tmp / "passport"
        passport.mkdir()
        (passport / "manifest.json").write_text(json.dumps({"passport_id": "pp_test", "schema_version": "agent.passport.v1"}), encoding="utf-8")
        cfg1 = hi.configure_trae_mcp(workspace, passport)
        cfg2 = hi.configure_trae_mcp(workspace, passport)
        self.assertEqual(cfg1["status"], "configured")
        self.assertEqual(cfg2["status"], "unchanged")
        self.assertIsNone(cfg2["backup"])
        data = json.loads(mcp.read_text(encoding="utf-8"))
        self.assertEqual(list(data["mcpServers"].keys()).count(hi.TRAE_SERVER_NAME), 1)
        self.assertEqual(len(data["mcpServers"]), 1)
        self.assertTrue(sidecar.is_file())
        # Changing settings auto-creates a rollback point; rollback restores settings and files exactly.
        settings_before = svc.sources()["capture_settings"]
        saved_resp = svc.update_settings({"patch": {"save_user_prompt": False, "save_tool_arguments": True}})
        saved = saved_resp["capture_settings"]
        self.assertEqual(saved["save_user_prompt"], False)
        self.assertEqual(saved["save_tool_arguments"], True)
        mcp.write_text(mcp.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        backups = svc.config_backups({})["backups"]
        self.assertGreaterEqual(len(backups), 2)
        auto = next(item for item in backups if item["auto"])
        rollback = svc.config_rollback({"backup_id": before["backup_id"]})
        self.assertTrue(rollback["changed"])
        self.assertTrue(rollback["verified"])
        self.assertTrue(rollback["pre_rollback_backup_id"])
        self.assertFalse(mcp.exists())
        self.assertFalse(sidecar.exists())
        after = svc.sources()["capture_settings"]
        self.assertEqual(after.get("save_user_prompt"), settings_before.get("save_user_prompt"))
        self.assertEqual(after.get("save_tool_arguments"), settings_before.get("save_tool_arguments"))
        again = svc.config_rollback({"backup_id": before["backup_id"]})
        self.assertTrue(again["unchanged"])
        self.assertTrue(again["verified"])
        self.assertIsNone(again["pre_rollback_backup_id"])
        # Corrupt backup blob is refused without touching live configuration.
        mcp.write_text('{"mcpServers": {"live": {"command": "x"}}}', encoding="utf-8")
        manifest_path = rt / "config-backups" / before["backup_id"] / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        cfg2_backup = svc.config_backup({"files": artifacts, "label": "live 状态"})
        manifest2_path = rt / "config-backups" / cfg2_backup["backup_id"] / "manifest.json"
        manifest2 = json.loads(manifest2_path.read_text(encoding="utf-8"))
        blob = next(item for item in manifest2["files"] if item["exists"])["blob"]
        (rt / "config-backups" / cfg2_backup["backup_id"] / blob).write_bytes(b"corrupted")
        with self.assertRaises(uc.ConsoleError) as ctx:
            svc.config_rollback({"backup_id": cfg2_backup["backup_id"]})
        self.assertEqual(ctx.exception.code, "config_backup_corrupt")
        self.assertIn("live", mcp.read_text(encoding="utf-8"))

    def test_08_database_health_backup_restore_and_error_classification(self):
        db = self.tmp / "db.db"
        rt = self.tmp / "rt"
        svc = uc.ConsoleService(db, rt)
        svc.overview()
        svc.update_settings({"patch": {"save_tool_arguments": True}})
        health = svc.db_integrity({})
        self.assertTrue(health["ok"])
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["integrity"], "ok")
        backup = svc.db_backup({})
        self.assertTrue(backup["ok"])
        self.assertTrue(Path(backup["path"]).is_file())
        self.assertGreater(len(svc.reliability_status()["database_backups"]), 0)
        svc.update_settings({"patch": {"save_tool_arguments": False}})
        restored = svc.db_restore({"backup_path": backup["path"]})
        self.assertTrue(restored["ok"])
        self.assertTrue(svc.sources()["capture_settings"]["save_tool_arguments"])
        self.assertTrue(restored["pre_backup"])
        # Corrupt database: health does not raise, console returns structured error, backup refused,
        # valid backup recovery preserves the corrupt file for forensics.
        bad = self.tmp / "bad.db"
        bad.write_bytes(b"this is not a sqlite database" * 80)
        bad_health = us.database_health(bad, runtime=rt)
        self.assertFalse(bad_health["ok"])
        self.assertEqual(bad_health["status"], "corrupt")
        bad_svc = uc.ConsoleService(bad, rt)
        self.assertEqual(bad_svc.db_integrity({})["status"], "corrupt")
        with self.assertRaises(uc.ConsoleError) as ctx:
            bad_svc.overview()
        self.assertEqual(ctx.exception.code, "database_unavailable")
        self.assertIn("恢复", ctx.exception.message)
        with self.assertRaises(uc.ConsoleError) as ctx2:
            bad_svc.db_backup({})
        self.assertEqual(ctx2.exception.code, "database_backup_failed")
        recovered = bad_svc.db_restore({"backup_path": backup["path"]})
        self.assertTrue(recovered["ok"])
        self.assertEqual(recovered["health"]["status"], "ok")
        self.assertTrue(Path(recovered["pre_backup"]["preserved_corrupt_path"]).is_file())
        self.assertTrue(bad_svc.sources()["capture_settings"]["save_tool_arguments"])
        # Error classification covers disk full / readonly / busy without real disk exhaustion.
        self.assertEqual(us.classify_database_error(sqlite3.OperationalError("database or disk is full"))["kind"], "disk_full")
        self.assertEqual(us.classify_database_error(sqlite3.OperationalError("database is locked"))["kind"], "busy")
        self.assertEqual(us.classify_database_error(sqlite3.DatabaseError("database disk image is malformed"))["kind"], "corrupt")
        self.assertEqual(us.classify_database_error(sqlite3.OperationalError("attempt to write a readonly database"))["kind"], "readonly")
        # A transaction failure inside run_write rolls back completely.
        with self.assertRaises(us.DataLayerError):
            def failing(con):
                con.execute("UPDATE settings SET value_json='{\"save_tool_arguments\": false}' WHERE key='capture'")
                con.execute("INSERT INTO no_such_table VALUES (1)")
            us.run_write(db, failing)
        self.assertTrue(svc.sources()["capture_settings"]["save_tool_arguments"])

    def test_09_large_session_performance_and_old_schema_migration(self):
        db = self.tmp / "large.db"
        us.ensure_schema(db)
        messages = []
        for index in range(1200):
            body = f"第 {index} 条消息：说明 AgentTransfer 上下文预算与导出性能。 " + ("detail-" * 45)
            if index % 300 == 0:
                body += " token=sk-abcdefghijklmnopqrstuvwx"
            messages.append(
                {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": body,
                    "timestamp": f"2026-12-10T09:{index // 60 % 60:02d}:{index % 60:02d}+08:00",
                    "seq": index + 1,
                }
            )
        bundle = {
            "source": "codex",
            "source_session_id": "large-session",
            "title": "大会话性能测试",
            "created_at": "2026-12-10T09:00:00+08:00",
            "updated_at": "2026-12-10T10:00:00+08:00",
            "capture_method": "test_fixture",
            "capture_status": "captured",
            "messages": messages,
        }
        indexed = ud.index_bundle(db, bundle)
        self.assertTrue(indexed["stored"])
        started = time.perf_counter()
        ctx = dm.build_context_bundle(db, mode="standard", session_ids=[indexed["session_id"]], max_tokens=1000)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 15.0, f"large context build too slow: {elapsed:.2f}s")
        self.assertLessEqual(ctx["stats"]["estimated_tokens"], 1000)
        self.assertGreater(ctx["dropped_messages"], 0)
        self.assertTrue(ctx["truncated"])
        self.assertEqual(ctx["stats"]["estimated_tokens"], legacy_token_estimation(ctx["text"]))
        self.assertLess(len(ctx["text"]), 20000)
        # token estimator matches the previous algorithm on samples
        for text in ("", "hello", "中文 abcdef", "a" * 2000 + " 中" * 300, "tabs\t\nspaces  here"):
            self.assertEqual(dm.token_estimation(text)["estimated_tokens"], legacy_token_estimation(text))
        # linear redaction on large text with scattered secrets stays fast and complete
        big = ("normal line with details\n" * 15000) + "OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwx\npassword=hunter2pass\n"
        t0 = time.perf_counter()
        red = rel.redact_text(big, "large")
        red_elapsed = time.perf_counter() - t0
        self.assertLess(red_elapsed, 5.0)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwx", red["text"])
        self.assertNotIn("hunter2pass", red["text"])
        self.assertGreaterEqual(red["counts"]["provider_token"], 1)
        # Old schema v1 database migrates forward with a backup and keeps settings/source rows.
        v1 = self.tmp / "old-v1.db"
        us.apply_migrations(v1, us.MIGRATIONS[:1], backup=False)
        con = sqlite3.connect(v1)
        con.execute(
            "INSERT INTO settings(key, value_json, updated_at) VALUES ('capture', ?, '2026-01-01T00:00:00+00:00')",
            (json.dumps({"save_tool_arguments": True, "save_user_prompt": False}),),
        )
        con.execute(
            "INSERT INTO sources(id, label, kind, enabled, capture_paused, config_json, updated_at) "
            "VALUES ('codex', 'Codex', 'codex', 1, 0, '{}', '2026-01-01T00:00:00+00:00')"
        )
        con.commit()
        con.close()
        us.ensure_schema(v1)
        old_health = us.database_health(v1)
        self.assertTrue(old_health["ok"])
        self.assertEqual(old_health["schema_version"], us.SCHEMA_VERSION)
        migrated_settings = us.get_capture_settings(v1)
        self.assertTrue(migrated_settings["save_tool_arguments"])
        self.assertFalse(migrated_settings["save_user_prompt"])
        con = sqlite3.connect(v1)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sources WHERE id='codex'").fetchone()[0], 1)
        con.close()
        self.assertTrue(list((v1.parent / "backups").glob("*.db")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
