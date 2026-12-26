"""Phase 26 reliability & security hardening real verification."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
import agenttransfer_host as host  # noqa: E402
import dev_memory as dm  # noqa: E402
import host_integrations as hi  # noqa: E402
import portable_handoff as ph  # noqa: E402
import reliability as rel  # noqa: E402
import test_phase25_portable as p25t  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402
from phase22_verify import HttpConsole, StubDialogs  # noqa: E402


CHECKS: list[dict] = []


def add(check_id: str, ok: bool, detail: str, evidence: dict | None = None) -> None:
    CHECKS.append({"id": check_id, "ok": bool(ok), "detail": detail, "evidence": evidence or {}})
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {check_id}: {detail}", flush=True)


def legacy_token_estimation(text: str) -> int:
    text = text or ""
    cjk = other = 0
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


def fingerprint_tree(root: Path) -> dict:
    items = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(".git/") or "/__pycache__/" in f"/{rel}" or rel.endswith(".pyc"):
            continue
        items[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return items


def raw_upload(client: HttpConsole, filename: str, data: bytes) -> dict:
    request = urllib.request.Request(
        f"{client.base}/api/portable/upload?filename={urllib.parse.quote(filename)}",
        data=data,
        headers={"Content-Type": "application/octet-stream", "X-AT-Token": client.token},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def start_host(runtime: Path, db: Path):
    httpd, api, state = host.create_server(
        port=0,
        runtime=runtime,
        dialogs=StubDialogs(),
        data_db=db,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return httpd, api, state, thread, HttpConsole(base, api.token)


def rewrite_package_entry(src: Path, dest: Path, entry: str, new_bytes: bytes) -> Path:
    import zipfile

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


def run() -> int:
    out_dir = ROOT / "dist" / "phase26"
    if (out_dir / "verify.db").exists() or (out_dir / "verify-runtime").exists():
        for candidate in (
            out_dir / "verify.db",
            out_dir / "verify.db-wal",
            out_dir / "verify.db-shm",
            out_dir / "verify-runtime",
            out_dir / "verify-bad.db",
            out_dir / "bad-host-runtime",
            out_dir / "compat-runtime",
            out_dir / "old-compat-restored",
            out_dir / "perf.db",
            out_dir / "workspace",
            out_dir / "crash-target",
            out_dir / "race-target",
            out_dir / "forged-target",
            out_dir / "compat-runtime",
            out_dir / "old-compat-restored",
        ):
            if candidate.is_dir():
                p25t.force_rmtree(candidate)
            elif candidate.exists():
                candidate.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)
    fixture_root = out_dir / "verify-fixtures"
    if fixture_root.exists():
        p25t.force_rmtree(fixture_root)
    fixture_root.mkdir(parents=True, exist_ok=True)
    repo, _clone = p25t.python_fixture(fixture_root / "py-booking")
    node_parent = Path(tempfile.mkdtemp(prefix="at-phase26-node-"))
    node_repo = p25t.node_fixture(node_parent)
    db = out_dir / "verify.db"
    runtime = out_dir / "verify-runtime"
    secret_text = (
        "部署说明：OPENAI_API_KEY=sk-verifyabcdefghijklmnopqrstuvwxyz0123 "
        "以及 password=hunter2verifypass，token=ghp_verify1234567890abcdefghijklmnopqrstuvwxyz；"
        "请在交接前脱敏。"
    )
    seeded1 = p25t.seed_project(
        db, repo, source="codex", sid="verify-secret-1", text=secret_text, title="含敏感信息会话一"
    )
    seeded2 = p25t.seed_project(
        db, repo, source="codex", sid="verify-plain-2", text="普通交接会话二 PLAIN_TWO_MARK。", title="普通会话二"
    )
    seeded_node = p25t.seed_project(
        db, node_repo, source="claude", sid="verify-node-1", text="Node 项目恢复测试 NODE_VERIFY_MARK。", title="Node 会话"
    )
    project_id = seeded1["project"]["id"]
    s1, s2 = seeded1["session"]["id"], seeded2["session"]["id"]
    svc = uc.ConsoleService(db, runtime)
    svc.overview()
    source_fp_before = fingerprint_tree(repo)
    node_fp_before = fingerprint_tree(node_repo)

    httpd = api = state = thread = None
    bad_httpd = None
    client = None
    try:
        httpd, api, state, thread, client = start_host(runtime, db)

        # ------------------------------------------------------------------
        # 1. Redaction rules via real HTTP endpoint
        # ------------------------------------------------------------------
        sample = (
            "OPENAI_API_KEY=plainvalue123456\npassword: hunter2pass\n"
            "https://user:pw123456@example.test/path\nAuthorization: Bearer abcdefghijklmnopqrstu\n"
            "AKIAABCDEFGHIJKLMNOP ghp_1234567890abcdefghijklmnopqrstuvwxyz\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----\n"
            "普通文本保留。"
        )
        preview = client.ok("unified/redaction-preview", {"text": sample, "path": "verify"})
        secrets = [
            "plainvalue123456",
            "hunter2pass",
            "pw123456",
            "abcdefghijklmnopqrstu",
            "AKIAABCDEFGHIJKLMNOP",
            "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
            "MIIEowIBAAKCAQEA",
        ]
        no_secret = all(secret not in preview["text"] and secret not in json.dumps(preview["findings"], ensure_ascii=False) for secret in secrets)
        required_rules = {"private_key", "provider_token", "url_credentials", "authorization_header", "key_value_secret"}
        add(
            "redaction_rules_and_preview_http",
            no_secret and required_rules.issubset(set(preview["counts"].keys())) and "普通文本保留" in preview["text"],
            "脱敏规则覆盖私钥/API Key/密码/URL 凭据/Authorization；预览不泄露原文",
            {"counts": preview["counts"], "findings_count": preview["findings_count"], "redacted_preview": preview["text"]},
        )

        # ------------------------------------------------------------------
        # 2. Redacted vs raw export through HTTP jobs, local raw preserved
        # ------------------------------------------------------------------
        redacted_path = out_dir / "export-redacted.json"
        raw_path = out_dir / "export-raw.json"
        j1 = client.ok("unified/export-sessions", {"session_ids": [s1, s2], "path": str(redacted_path), "redaction_mode": "redacted"})
        done1 = client.wait_job(j1["job_id"], timeout=40)
        j2 = client.ok("unified/export-sessions", {"session_ids": [s1, s2], "path": str(raw_path), "redaction_mode": "raw"})
        done2 = client.wait_job(j2["job_id"], timeout=40)
        red_doc = json.loads(redacted_path.read_text(encoding="utf-8"))
        raw_doc = json.loads(raw_path.read_text(encoding="utf-8"))
        red_text = redacted_path.read_text(encoding="utf-8")
        con = sqlite3.connect(db)
        local_raw = con.execute("SELECT content FROM messages WHERE session_id=? ORDER BY seq LIMIT 1", (s1,)).fetchone()[0]
        con.close()
        ok_export = (
            done1["status"] == "succeeded"
            and done2["status"] == "succeeded"
            and "sk-verifyabcdefghijklmnopqrstuvwxyz0123" not in red_text
            and "hunter2verifypass" not in red_text
            and red_doc["redaction"]["applied"] is True
            and red_doc["redaction"]["local_raw_preserved"] is True
            and red_doc["redaction"]["findings_count"] >= 2
            and red_doc["sessions"][0]["messages"][0]["content_hash"] == ud.content_hash(red_doc["sessions"][0]["messages"][0]["content"])
            and "sk-verifyabcdefghijklmnopqrstuvwxyz0123" in raw_path.read_text(encoding="utf-8")
            and raw_doc["redaction"]["applied"] is False
            and "raw_export_contains_sensitive_information" in (raw_doc.get("warnings") or [])
            and local_raw == secret_text
        )
        add(
            "redacted_export_local_raw_preserved",
            ok_export,
            "HTTP 导出生成对外脱敏副本与原始副本；本地原始记录未变化",
            {
                "redacted_file": str(redacted_path),
                "raw_file": str(raw_path),
                "redacted_counts": red_doc["redaction"]["counts"],
                "raw_warnings": raw_doc.get("warnings"),
                "local_raw_unchanged": local_raw == secret_text,
                "job1": {"status": done1["status"], "result": done1.get("result")},
            },
        )

        # ------------------------------------------------------------------
        # 3. Duplicate import protection + resume after partial import
        # ------------------------------------------------------------------
        target_db = out_dir / "import-target.db"
        if target_db.exists():
            target_db.unlink()
        target_runtime = out_dir / "import-runtime"
        if target_runtime.exists():
            p25t.force_rmtree(target_runtime)
        target_svc = uc.ConsoleService(target_db, target_runtime)
        target_svc.overview()
        j_imp1 = target_svc.start_import({"path": str(redacted_path)})
        imp1 = target_svc.get_job({"job_id": j_imp1["job_id"]})
        deadline = time.time() + 40
        while imp1["status"] in uc.ACTIVE_JOB_STATUSES and time.time() < deadline:
            time.sleep(0.05)
            imp1 = target_svc.get_job({"job_id": j_imp1["job_id"]})
        j_imp2 = target_svc.start_import({"path": str(redacted_path)})
        imp2 = target_svc.get_job({"job_id": j_imp2["job_id"]})
        deadline = time.time() + 40
        while imp2["status"] in uc.ACTIVE_JOB_STATUSES and time.time() < deadline:
            time.sleep(0.05)
            imp2 = target_svc.get_job({"job_id": j_imp2["job_id"]})
        con = sqlite3.connect(target_db)
        n_sessions = con.execute("SELECT COUNT(*) FROM sessions WHERE source='imported'").fetchone()[0]
        n_messages = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        existing_id = con.execute("SELECT id FROM sessions WHERE source='imported' ORDER BY created_at LIMIT 1").fetchone()[0]
        con.close()
        # partial import then resume
        resume_db = out_dir / "import-resume.db"
        if resume_db.exists():
            resume_db.unlink()
        resume_rt = out_dir / "resume-runtime"
        if resume_rt.exists():
            p25t.force_rmtree(resume_rt)
        resume_svc = uc.ConsoleService(resume_db, resume_rt)
        resume_svc.overview()
        doc = json.loads(redacted_path.read_text(encoding="utf-8"))
        partial_path = out_dir / "export-partial-one.json"
        partial_path.write_text(json.dumps(dict(doc, sessions=[doc["sessions"][0]]), ensure_ascii=False), encoding="utf-8")
        jp = resume_svc.start_import({"path": str(partial_path)})
        jobp = resume_svc.get_job({"job_id": jp["job_id"]})
        deadline = time.time() + 40
        while jobp["status"] in uc.ACTIVE_JOB_STATUSES and time.time() < deadline:
            time.sleep(0.05)
            jobp = resume_svc.get_job({"job_id": jp["job_id"]})
        con = sqlite3.connect(resume_db)
        first_id = con.execute("SELECT id FROM sessions WHERE source='imported'").fetchone()[0]
        con.close()
        jr = resume_svc.start_import({"path": str(redacted_path)})
        jobr = resume_svc.get_job({"job_id": jr["job_id"]})
        deadline = time.time() + 40
        while jobr["status"] in uc.ACTIVE_JOB_STATUSES and time.time() < deadline:
            time.sleep(0.05)
            jobr = resume_svc.get_job({"job_id": jr["job_id"]})
        con = sqlite3.connect(resume_db)
        resumed_count = con.execute("SELECT COUNT(*) FROM sessions WHERE source='imported'").fetchone()[0]
        resumed_first = con.execute("SELECT id FROM sessions WHERE source='imported' ORDER BY created_at LIMIT 1").fetchone()[0]
        con.close()
        add(
            "duplicate_import_and_resume_protection",
            imp1["status"] == "succeeded"
            and imp1["result"]["totals"]["imported_sessions"] == 2
            and imp2["status"] == "succeeded"
            and imp2["result"]["totals"]["imported_sessions"] == 0
            and imp2["result"]["totals"]["duplicate_protected_sessions"] == 2
            and n_sessions == 2
            and n_messages == imp1["result"]["totals"]["messages"]
            and jobr["result"]["totals"]["imported_sessions"] == 1
            and jobr["result"]["totals"]["duplicate_protected_sessions"] == 1
            and resumed_count == 2
            and resumed_first == first_id,
            "重复导入跳过已有会话不覆盖；中断后只补齐缺失会话",
            {
                "first_import": imp1["result"]["totals"],
                "second_import": imp2["result"]["totals"],
                "duplicate_protection": imp2["result"].get("duplicate_protection"),
                "sessions_in_db": n_sessions,
                "messages_in_db": n_messages,
                "resume_import": jobr["result"]["totals"],
                "resume_preserved_session_id": resumed_first == first_id,
                "existing_first_session_id": existing_id,
            },
        )

        # ------------------------------------------------------------------
        # 4. Portable package duplicate upload / duplicate restore / identity conflict
        # ------------------------------------------------------------------
        pkg_runtime = out_dir / "portable-runtime"
        if pkg_runtime.exists():
            p25t.force_rmtree(pkg_runtime)
        node_pkg = ph.create_portable_package(
            db,
            project_id=seeded_node["project"]["id"],
            source="claude",
            session_ids=[seeded_node["session"]["id"]],
            scope="full_project",
            runtime=pkg_runtime,
            check_commands=[{"label": "Node 测试", "command": "node tests/run.js"}],
        )
        package_path = Path(node_pkg["package_path"])
        raw_bytes = package_path.read_bytes()
        up1 = raw_upload(client, "node verify.agentpassport", raw_bytes)
        up2 = raw_upload(client, "node verify duplicate.agentpassport", raw_bytes)
        uploads_ok = (
            up1.get("ok")
            and up2.get("ok")
            and up1["data"]["upload"]["reused"] is False
            and up2["data"]["upload"]["reused"] is True
            and up1["data"]["staged_path"] == up2["data"]["staged_path"]
            and up2["data"]["duplicate_import"]["duplicate_import"] is True
            and len(list((runtime / "imports").glob("*.agentpassport"))) == 1
            and up1["data"]["redaction"]["applied"] is True
        )
        add(
            "portable_upload_reuse_and_redaction",
            uploads_ok,
            "相同交接包重复上传复用暂存副本并标记重复；包内材料默认脱敏",
            {
                "first_upload": up1["data"]["upload"],
                "second_upload": up2["data"]["upload"],
                "staged_path": up1["data"]["staged_path"],
                "duplicate_import": up2["data"]["duplicate_import"],
                "redaction": {k: up1["data"]["redaction"][k] for k in ("mode", "applied", "findings_count")},
            },
        )
        first_restore = client.ok(
            "unified/portable-restore",
            {"package_path": str(package_path)},
            timeout=90,
        )
        dup_resp = client.post(
            "unified/portable-restore",
            {"package_path": str(package_path)},
            timeout=30,
        )
        dup_code = (dup_resp.get("error") or {}).get("code")
        dup_detail_raw = (dup_resp.get("error") or {}).get("detail")
        if isinstance(dup_detail_raw, str):
            try:
                dup_detail = json.loads(dup_detail_raw)
            except ValueError:
                dup_detail = {}
        else:
            dup_detail = dup_detail_raw or {}
        forged = rewrite_package_entry(
            package_path, out_dir / "forged-node.agentpassport", "materials/HANDOFF.md", b"# forged content\n"
        )
        forged_resp = client.post(
            "unified/portable-restore",
            {"package_path": str(forged), "target_dir": str(out_dir / "forged-target")},
            timeout=30,
        )
        forged_code = (forged_resp.get("error") or {}).get("code")
        add(
            "portable_duplicate_restore_and_identity_conflict",
            dup_code == "duplicate_restore"
            and isinstance(dup_detail, dict)
            and (dup_detail.get("previous_restore") or {}).get("restore_id") == first_restore["restore_id"]
            and forged_code == "package_identity_conflict"
            and not (out_dir / "forged-target").exists(),
            "重复恢复同一目标被阻止并返回上次结果；同 ID 不同内容的伪造包被拒绝",
            {
                "first_restore_id": first_restore["restore_id"],
                "first_workspace": first_restore["workspace"],
                "first_acceptance": first_restore["acceptance"]["overall"],
                "duplicate_error": dup_resp.get("error"),
                "identity_conflict_error": forged_resp.get("error"),
            },
        )

        # ------------------------------------------------------------------
        # 5. Concurrent restores + parallel DB writes
        # ------------------------------------------------------------------
        # lock contention through HTTP
        race_target = out_dir / "race-target"
        with rel.operation_lock(runtime, "portable-restore", metadata={"verify": "hold"}):
            locked_resp = client.post(
                "unified/portable-restore",
                {"package_path": str(package_path), "target_dir": str(race_target)},
                timeout=10,
            )
        locked_code = (locked_resp.get("error") or {}).get("code")
        locked_detail_raw = (locked_resp.get("error") or {}).get("detail")
        if isinstance(locked_detail_raw, str) and locked_detail_raw:
            try:
                locked_detail = json.loads(locked_detail_raw)
            except ValueError:
                locked_detail = {}
        else:
            locked_detail = locked_detail_raw or {}
        lock_retryable = bool(locked_detail.get("retryable"))
        script = (
            "import json, sys\n"
            "sys.path.insert(0, " + json.dumps(str(TOOLS)) + ")\n"
            "import portable_handoff as ph\n"
            "try:\n"
            "    r = ph.restore_portable_package(sys.argv[1], runtime=sys.argv[2], target_dir=sys.argv[3])\n"
            "    print(json.dumps({'ok': True, 'restore_id': r['restore_id'], 'workspace': r['workspace']}))\n"
            "except ph.PortableError as e:\n"
            "    print(json.dumps({'ok': False, 'code': e.code}))\n"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(package_path), str(pkg_runtime), str(race_target)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            for _ in range(2)
        ]
        race_results = []
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=90)
            if proc.returncode != 0:
                raise RuntimeError(f"concurrent restore worker failed: {stderr}")
            race_results.append(json.loads(stdout.strip().splitlines()[-1]))
        race_success = [item for item in race_results if item["ok"]]
        race_fail = [item for item in race_results if not item["ok"]]
        staging_left = [p.name for p in (pkg_runtime / "restores").glob(".staging-*")]
        race_locks = rel.list_locks(pkg_runtime)
        # parallel SQLite writes
        parallel_db = out_dir / "parallel.db"
        if parallel_db.exists():
            parallel_db.unlink()
        us.ensure_schema(parallel_db)
        writer = (
            "import sys\n"
            "sys.path.insert(0, " + json.dumps(str(TOOLS)) + ")\n"
            "import unified_store as us\n"
            "us.update_capture_settings(sys.argv[1], {'save_tool_arguments': True, 'excluded_projects': ['/tmp/verify/' + sys.argv[2]]})\n"
        )
        writers = [
            subprocess.Popen(
                [sys.executable, "-c", writer, str(parallel_db), str(i)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for i in range(4)
        ]
        writer_errors = []
        for proc in writers:
            _out, err = proc.communicate(timeout=60)
            if proc.returncode != 0:
                writer_errors.append(err)
        parallel_health = us.database_health(parallel_db, runtime=out_dir / "parallel-runtime")
        parallel_settings = us.get_capture_settings(parallel_db) if parallel_health.get("ok") else {}
        add(
            "concurrency_locks_and_parallel_db_writes",
            locked_code == "operation_locked"
            and lock_retryable
            and len(race_success) == 1
            and len(race_fail) == 1
            and race_fail[0]["code"] in ("duplicate_restore", "operation_locked", "restore_target_exists")
            and (race_target / "package.json").is_file()
            and not staging_left
            and race_locks == []
            and not writer_errors
            and parallel_health.get("status") == "ok"
            and parallel_settings.get("save_tool_arguments") is True
            and len(parallel_settings.get("excluded_projects") or []) == 1,
            "锁竞争显式返回 operation_locked；并发恢复仅一个成功且目标完整；并发写入数据库健康",
            {
                "locked_error": locked_resp.get("error"),
                "race_results": race_results,
                "race_target_has_package_json": (race_target / "package.json").is_file(),
                "staging_left": staging_left,
                "locks_left": race_locks,
                "parallel_writer_errors": writer_errors,
                "parallel_db_health": {
                    "ok": parallel_health.get("ok"),
                    "status": parallel_health.get("status"),
                    "integrity": parallel_health.get("integrity"),
                },
                "parallel_settings": parallel_settings,
            },
        )

        # ------------------------------------------------------------------
        # 6. Interrupted restore recovery via real crashed process + HTTP recover
        # ------------------------------------------------------------------
        crash_target = out_dir / "crash-target"
        existing_workspace = out_dir / "existing-workspace"
        existing_workspace.mkdir(parents=True, exist_ok=True)
        (existing_workspace / "keep.txt").write_text("existing completed handoff work", encoding="utf-8")
        existing_fp = fingerprint_tree(existing_workspace)
        crash_script = (
            "import os, sys\n"
            "sys.path.insert(0, " + json.dumps(str(TOOLS)) + ")\n"
            "import portable_handoff as ph\n"
            "ph._commit_restore_staging = lambda *a, **k: os._exit(77)\n"
            "ph.restore_portable_package(sys.argv[1], runtime=sys.argv[2], target_dir=sys.argv[3])\n"
        )
        crash_proc = subprocess.run(
            [sys.executable, "-c", crash_script, str(package_path), str(runtime), str(crash_target)],
            capture_output=True,
            text=True,
            timeout=90,
        )
        staging_before = [p.name for p in (runtime / "restores").glob(".staging-*")]
        crash_target_absent = not crash_target.exists()
        ops_before = [op for op in rel.list_operations(runtime) if op.get("status") == "running"]
        locks_before = rel.list_locks(runtime)
        status_before = client.ok("unified/reliability-status", {})
        recover_resp = client.ok("unified/reliability-recover", {})
        staging_after = [p.name for p in (runtime / "restores").glob(".staging-*")]
        retry_restore = client.ok(
            "unified/portable-restore",
            {"package_path": str(package_path), "target_dir": str(crash_target)},
            timeout=90,
        )
        existing_after = fingerprint_tree(existing_workspace)
        add(
            "interrupted_restore_recovery_safe",
            crash_proc.returncode == 77
            and crash_target_absent
            and existing_fp == existing_after
            and len(staging_before) == 1
            and len(ops_before) == 1
            and len(locks_before) == 1
            and status_before["interrupted_count"] >= 1
            and recover_resp["interrupted_count"] >= 1
            and len(recover_resp["quarantined"]) >= 1
            and Path(recover_resp["quarantined"][0]["to"]).is_dir()
            and not staging_after
            and rel.list_locks(runtime) == []
            and (crash_target / "package.json").is_file()
            and Path(retry_restore["workspace"]) == crash_target.resolve()
            and existing_fp == fingerprint_tree(existing_workspace),
            "进程中断后暂存被隔离，目标与已有接手工作未受影响；恢复后重试成功",
            {
                "crash_exit_code": crash_proc.returncode,
                "target_absent_before_retry": crash_target_absent,
                "staging_before_recovery": staging_before,
                "running_operations_before": len(ops_before),
                "stale_locks_before": locks_before,
                "interrupted_count_before_recover": status_before["interrupted_count"],
                "recovery_report": recover_resp,
                "retry_restore": {
                    "restore_id": retry_restore["restore_id"],
                    "workspace": retry_restore["workspace"],
                    "overall": retry_restore["acceptance"]["overall"],
                },
                "existing_workspace_unchanged": existing_fp == existing_after,
                "staging_after_recovery": staging_after,
            },
        )

        # ------------------------------------------------------------------
        # 7. Config backup & rollback via HTTP + host integration idempotency
        # ------------------------------------------------------------------
        workspace = out_dir / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        mcp = workspace / hi.TRAE_MCP_PATH
        sidecar = workspace / hi.TRAE_SIDECAR_PATH
        files = [str(mcp), str(sidecar)]
        cfg_b0 = client.ok("unified/config-backup", {"files": files, "label": "阶段26配置初始"})
        cfg_b0_reuse = client.ok("unified/config-backup", {"files": files, "label": "阶段26配置初始"})
        passport_dir = workspace / "fake-passport"
        passport_dir.mkdir(parents=True, exist_ok=True)
        (passport_dir / "manifest.json").write_text(
            json.dumps({"passport_id": "pp_verify26", "schema_version": "agent.passport.v1"}), encoding="utf-8"
        )
        cfg1 = hi.configure_trae_mcp(workspace, passport_dir)
        cfg2 = hi.configure_trae_mcp(workspace, passport_dir)
        mcp_doc = json.loads(mcp.read_text(encoding="utf-8"))
        settings_before = client.ok("unified/sources", {})["capture_settings"]
        upload_start = time.time()
        saved = client.ok("unified/settings-update", {"patch": {"save_user_prompt": False, "save_tool_arguments": True}})
        mcp.write_text(mcp.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        backups_after_update = client.ok("unified/config-backups", {})["backups"]
        rollback_resp = client.ok("unified/config-rollback", {"backup_id": cfg_b0["backup_id"]})
        settings_after = client.ok("unified/sources", {})["capture_settings"]
        rollback_again = client.ok("unified/config-rollback", {"backup_id": cfg_b0["backup_id"]})
        config_files_removed_by_rollback = not mcp.exists() and not sidecar.exists()
        # corrupt blob guard
        mcp.write_text('{"mcpServers": {"live": {"command": "x"}}}', encoding="utf-8")
        live_backup = client.ok("unified/config-backup", {"files": files, "label": "live 状态"})
        manifest_path = runtime / "config-backups" / live_backup["backup_id"] / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        blob = next(item for item in manifest["files"] if item["exists"])["blob"]
        (manifest_path.parent / blob).write_bytes(b"corrupted-blob")
        corrupt_resp = client.post("unified/config-rollback", {"backup_id": live_backup["backup_id"]})
        add(
            "config_backup_rollback_and_idempotency",
            cfg_b0["reused"] is False
            and cfg_b0_reuse["reused"] is True
            and cfg1.get("status") == "configured"
            and cfg2.get("status") == "unchanged"
            and len(mcp_doc["mcpServers"]) == 1
            and cfg2.get("backup") is None
            and rollback_resp["changed"] is True
            and rollback_resp["verified"] is True
            and bool(rollback_resp.get("pre_rollback_backup_id"))
            and rollback_again["unchanged"] is True
            and rollback_again["verified"] is True
            and config_files_removed_by_rollback
            and settings_after.get("save_user_prompt") == settings_before.get("save_user_prompt")
            and settings_after.get("save_tool_arguments") == settings_before.get("save_tool_arguments")
            and corrupt_resp.get("ok") is False
            and (corrupt_resp.get("error") or {}).get("code") == "config_backup_corrupt"
            and "live" in mcp.read_text(encoding="utf-8")
            and any(item.get("auto") for item in backups_after_update),
            "配置备份重复执行复用不重复；集成配置幂等；设置/文件可精确回滚并经指纹复核；损坏备份拒绝回滚",
            {
                "initial_backup": cfg_b0["backup_id"],
                "reuse_unchanged": cfg_b0_reuse["unchanged"],
                "host_integration_first": cfg1.get("status"),
                "host_integration_second": cfg2.get("status"),
                "servers_count": len(mcp_doc["mcpServers"]),
                "auto_backups_count": sum(1 for item in backups_after_update if item.get("auto")),
                "rollback": {k: rollback_resp.get(k) for k in ("changed", "verified", "pre_rollback_backup_id", "fingerprint", "db")},
                "rollback_again": {k: rollback_again.get(k) for k in ("changed", "unchanged", "verified")},
                "config_file_removed_by_rollback": config_files_removed_by_rollback,
                "settings_restored": {
                    "save_user_prompt": settings_after.get("save_user_prompt"),
                    "save_tool_arguments": settings_after.get("save_tool_arguments"),
                },
                "corrupt_backup_error": corrupt_resp.get("error"),
            },
        )

        # ------------------------------------------------------------------
        # 8. DB health / backup / restore + corrupt DB recovery via HTTP
        # ------------------------------------------------------------------
        health0 = client.ok("unified/db-integrity", {})
        backup_resp = client.ok("unified/db-backup", {})
        backup_path = backup_resp["path"]
        client.ok("unified/settings-update", {"patch": {"save_tool_arguments": True}})
        restored_resp = client.ok("unified/db-restore", {"backup_path": backup_path})
        settings_after_restore = client.ok("unified/sources", {})["capture_settings"]
        # corrupt database host
        bad_db = out_dir / "verify-bad.db"
        bad_db.write_bytes(b"this is not a sqlite database" * 200)
        bad_rt = out_dir / "bad-host-runtime"
        bad_httpd, _bad_api, _bad_state, _bad_thread, bad_client = start_host(bad_rt, bad_db)
        try:
            bad_status = bad_client.ok("unified/reliability-status", {})
            bad_overview = bad_client.post("unified/overview", {})
            bad_backup_resp = bad_client.post("unified/db-backup", {})
            bad_restore = bad_client.ok("unified/db-restore", {"backup_path": backup_path}, timeout=60)
            healthy_overview = bad_client.ok("unified/overview", {})
        finally:
            bad_httpd.shutdown()
            bad_httpd.server_close()
        add(
            "db_health_backup_restore_and_corrupt_recovery",
            health0.get("ok") is True
            and health0.get("status") == "ok"
            and health0.get("integrity") == "ok"
            and Path(backup_path).is_file()
            and restored_resp.get("ok") is True
            and settings_after_restore.get("save_tool_arguments") is False
            and bool(restored_resp.get("pre_backup"))
            and bad_status["database"]["status"] == "corrupt"
            and bad_overview.get("ok") is False
            and (bad_overview.get("error") or {}).get("code") == "database_unavailable"
            and bad_backup_resp.get("ok") is False
            and (bad_backup_resp.get("error") or {}).get("code") == "database_backup_failed"
            and bad_restore.get("ok") is True
            and bad_restore["health"]["status"] == "ok"
            and bool((bad_restore.get("pre_backup") or {}).get("preserved_corrupt_path"))
            and bool(healthy_overview.get("counts"))
            and bool(healthy_overview.get("source_views") is not None or healthy_overview.get("sources") is not None),
            "健康检查/备份/恢复通过；损坏库不崩溃且返回结构化错误，可由有效备份恢复并保留损坏文件",
            {
                "initial_health": {
                    "status": health0.get("status"),
                    "integrity": health0.get("integrity"),
                    "schema_version": health0.get("schema_version"),
                    "tables": health0.get("tables"),
                },
                "backup": {"path": backup_path, "size_bytes": backup_resp.get("size_bytes"), "sha256": backup_resp.get("sha256")},
                "restore": {
                    "ok": restored_resp.get("ok"),
                    "pre_backup_path": (restored_resp.get("pre_backup") or {}).get("path"),
                    "settings_after_restore": settings_after_restore.get("save_tool_arguments"),
                },
                "corrupt_status": bad_status["database"]["status"],
                "corrupt_overview_error": bad_overview.get("error"),
                "corrupt_backup_error": bad_backup_resp.get("error"),
                "recovered_health": {
                    "status": bad_restore["health"]["status"],
                    "preserved_corrupt_path": (bad_restore.get("pre_backup") or {}).get("preserved_corrupt_path"),
                },
            },
        )

        # ------------------------------------------------------------------
        # 9. DB error classification + transaction rollback
        # ------------------------------------------------------------------
        classifications = {
            "disk_full": us.classify_database_error(sqlite3.OperationalError("database or disk is full")),
            "busy": us.classify_database_error(sqlite3.OperationalError("database is locked")),
            "corrupt": us.classify_database_error(sqlite3.DatabaseError("database disk image is malformed")),
            "readonly": us.classify_database_error(sqlite3.OperationalError("attempt to write a readonly database")),
        }
        settings_before_fail = client.ok("unified/sources", {})["capture_settings"]["save_tool_arguments"]
        rollback_error = None
        try:
            def failing_write(con):
                con.execute("UPDATE settings SET value_json='{\"save_tool_arguments\": true}' WHERE key='capture'")
                con.execute("INSERT INTO table_that_does_not_exist VALUES (1)")
            us.run_write(db, failing_write)
        except us.DataLayerError as exc:
            rollback_error = str(exc)
        client._ = None
        svc._schema_ready = False
        settings_after_fail = client.ok("unified/sources", {})["capture_settings"]["save_tool_arguments"]
        add(
            "db_error_classification_and_transaction_rollback",
            all(item["kind"] == kind for kind, item in classifications.items())
            and all(bool(item.get("message")) and bool(item.get("suggestion")) for item in classifications.values())
            and rollback_error is not None
            and settings_after_fail == settings_before_fail
            and us.database_health(db, runtime=runtime)["status"] == "ok",
            "磁盘满/锁/损坏/只读错误被准确分类并给出恢复建议；事务失败完整回滚",
            {
                "classifications": {k: {"label": v["label"], "retryable": v["retryable"], "message": v["message"]} for k, v in classifications.items()},
                "rollback_error": rollback_error,
                "settings_unchanged_after_failed_tx": settings_after_fail == settings_before_fail,
            },
        )

        # ------------------------------------------------------------------
        # 10. Large session performance
        # ------------------------------------------------------------------
        perf_db = out_dir / "perf.db"
        us.ensure_schema(perf_db)
        big_messages = []
        for index in range(4000):
            body = f"第 {index} 条消息：AgentTransfer 大会话性能测试。 " + ("context-" * 28)
            if index == 3990:
                body += " password=perfsecret123"
            big_messages.append(
                {
                    "role": "user" if index % 2 == 0 else "assistant",
                    "content": body,
                    "timestamp": f"2026-12-11T{9 + index // 3600 % 8:02d}:{index // 60 % 60:02d}:{index % 60:02d}+08:00",
                    "seq": index + 1,
                }
            )
        perf_bundle = {
            "source": "codex",
            "source_session_id": "perf-large-4000",
            "title": "大会话性能测试",
            "created_at": "2026-12-11T09:00:00+08:00",
            "updated_at": "2026-12-11T12:00:00+08:00",
            "capture_method": "verify_fixture",
            "capture_status": "captured",
            "messages": big_messages,
        }
        perf_index = ud.index_bundle(perf_db, perf_bundle)
        t0 = time.perf_counter()
        ctx = dm.build_context_bundle(perf_db, mode="standard", session_ids=[perf_index["session_id"]], max_tokens=800)
        optimized_ms = round((time.perf_counter() - t0) * 1000, 2)
        con = us.connect_readonly(perf_db)
        t0 = time.perf_counter()
        _sessions, full_msgs, full_total = dm._load_context_messages(
            con, project_id=perf_index["project_id"], session_ids=[perf_index["session_id"]], message_limit=None
        )
        full_load_ms = round((time.perf_counter() - t0) * 1000, 2)
        con.close()
        big_text = ("word " * 60000) + "中" * 10000 + "\npassword=benchsecret123\n" + ("normal line text\n" * 20000)
        t0 = time.perf_counter()
        new_tokens = dm.token_estimation(big_text)
        new_token_ms = round((time.perf_counter() - t0) * 1000, 3)
        t0 = time.perf_counter()
        legacy_tokens = legacy_token_estimation(big_text)
        legacy_token_ms = round((time.perf_counter() - t0) * 1000, 3)
        t0 = time.perf_counter()
        red = rel.redact_text(big_text, "perf")
        redaction_ms = round((time.perf_counter() - t0) * 1000, 3)
        token_speedup = round(legacy_token_ms / max(new_token_ms, 0.001), 2)
        add(
            "large_session_performance",
            ctx["stats"]["total_message_count"] == 4000
            and ctx["stats"]["message_count"] <= 20
            and ctx["stats"]["message_count"] > 0
            and ctx["dropped_messages"] > 0
            and ctx["truncated"] is True
            and ctx["stats"]["estimated_tokens"] <= 800
            and ctx["stats"]["estimated_tokens"] == legacy_token_estimation(ctx["text"])
            and len(full_msgs) == 4000
            and full_total == 4000
            and new_tokens["estimated_tokens"] == legacy_tokens
            and new_token_ms < legacy_token_ms
            and "perfsecret123" not in red["text"]
            and red["counts"].get("key_value_secret", 0) >= 1
            and optimized_ms < 5000
            and redaction_ms < 5000,
            "大会话仅读取最近窗口并二分裁剪预算，Token 估算与脱敏线性快速，结果与旧算法一致",
            {
                "messages": 4000,
                "message_bytes_approx": len(big_text),
                "optimized_context_ms": optimized_ms,
                "legacy_full_load_ms": full_load_ms,
                "legacy_full_loaded_messages": len(full_msgs),
                "optimized_bundle": {
                    "total_message_count": ctx["stats"]["total_message_count"],
                    "message_count": ctx["stats"]["message_count"],
                    "dropped_messages": ctx["dropped_messages"],
                    "truncated": ctx["truncated"],
                    "estimated_tokens": ctx["stats"]["estimated_tokens"],
                    "max_tokens": 800,
                },
                "token_estimation": {
                    "text_chars": len(big_text),
                    "new_ms": new_token_ms,
                    "legacy_ms": legacy_token_ms,
                    "speedup": token_speedup,
                    "tokens_equal": new_tokens["estimated_tokens"] == legacy_tokens,
                    "tokens": new_tokens["estimated_tokens"],
                },
                "redaction_ms": redaction_ms,
                "redaction_counts": red["counts"],
            },
        )

        # ------------------------------------------------------------------
        # 11. Old schema v1 migration
        # ------------------------------------------------------------------
        v1 = out_dir / "old-schema-v1.db"
        if v1.exists():
            v1.unlink()
        for side in (out_dir / "backups",):
            pass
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
        v1_before = us._peek_applied_version(v1)
        us.ensure_schema(v1)
        v1_health = us.database_health(v1)
        v1_backups = list((v1.parent / "backups").glob("*.db"))
        v1_settings = us.get_capture_settings(v1)
        con = sqlite3.connect(v1)
        v1_sources = con.execute("SELECT COUNT(*) FROM sources WHERE id='codex'").fetchone()[0]
        con.close()
        add(
            "old_schema_v1_migration_with_backup",
            v1_before == 1
            and v1_health["ok"] is True
            and v1_health["schema_version"] == us.SCHEMA_VERSION
            and bool(v1_backups)
            and v1_settings.get("save_tool_arguments") is True
            and v1_settings.get("save_user_prompt") is False
            and v1_sources == 1,
            "旧 schema v1 数据库自动备份并迁移至当前 schema，设置与来源数据保留",
            {
                "before_version": v1_before,
                "after_version": v1_health["schema_version"],
                "backup_files": [str(p) for p in v1_backups],
                "settings_preserved": {"save_tool_arguments": v1_settings.get("save_tool_arguments"), "save_user_prompt": v1_settings.get("save_user_prompt")},
                "sources_preserved": v1_sources,
            },
        )

        # ------------------------------------------------------------------
        # 12. Old legacy .agenttransfer + old Phase25 .agentpassport compatibility
        # ------------------------------------------------------------------
        legacy_checked = []
        for version in ("0.4.0", "0.9.1", "0.9.11"):
            path = ROOT / "dist" / "archive" / f"AgentTransfer-{version}" / "handoff.agenttransfer"
            if not path.is_file():
                path = ROOT / "dist" / "desktop" / f"AgentTransfer-{version}" / "handoff.agenttransfer"
            if path.is_file():
                bundle = agenttransfer.read_bundle(path)
                summary = agenttransfer.bundle_summary(bundle)
                legacy_checked.append(
                    {"version": version, "path": str(path), "ok": bool(bundle.get("manifest")), "sha256": bundle.get("sha256"), "project": summary.get("project") if isinstance(summary, dict) else None}
                )
        old_packages = sorted(
            [
                path
                for folder in (ROOT / "dist" / "phase25" / "verify-runtime" / "packages", ROOT / "dist" / "phase25" / "real-runtime" / "packages")
                if folder.is_dir()
                for path in folder.glob("*.agentpassport")
            ]
        )
        old_inspections = []
        for path in old_packages:
            report = ph.inspect_portable_package(path)
            old_inspections.append(
                {
                    "name": path.name,
                    "package_id": report.get("package_id"),
                    "integrity_ok": bool((report.get("integrity") or {}).get("ok")),
                    "passport_valid": bool((report.get("passport") or {}).get("valid")),
                    "has_redaction_field": "redaction" in report,
                }
            )
        old_node = next((path for path in old_packages if "node-kanban_full_project" in path.name), None)
        old_restore_ok = False
        old_restore_info = None
        if old_node is not None:
            compat_rt = out_dir / "compat-runtime"
            target_old = out_dir / "old-compat-restored"
            try:
                res = ph.restore_portable_package(
                    old_node,
                    runtime=compat_rt,
                    target_dir=target_old,
                    run_project_checks=True,
                    timeout=30,
                )
                old_restore_ok = (target_old / "package.json").is_file() and res["acceptance"]["overall"] in ("passed", "partial")
                old_restore_info = {
                    "package": old_node.name,
                    "restore_id": res["restore_id"],
                    "workspace": res["workspace"],
                    "overall": res["acceptance"]["overall"],
                    "project_check": (res["acceptance"].get("project_specific") or {}).get("checks", [{}])[0].get("status"),
                    "warnings": res.get("warnings"),
                }
            except Exception as exc:  # noqa: BLE001
                old_restore_info = {"package": old_node.name, "error": f"{type(exc).__name__}: {exc}"}
        add(
            "old_version_packages_compatible",
            len(legacy_checked) >= 2
            and all(item["ok"] for item in legacy_checked)
            and len(old_inspections) >= 3
            and all(item["integrity_ok"] and item["passport_valid"] for item in old_inspections)
            and old_restore_ok,
            "旧版 .agenttransfer 与第二十五阶段 .agentpassport 均可读/校验/恢复，保持向后兼容",
            {
                "legacy_agenttransfer": legacy_checked,
                "old_agentpassport_inspections": old_inspections,
                "old_package_restore": old_restore_info,
            },
        )

        # ------------------------------------------------------------------
        # 13. Original project workspaces untouched
        # ------------------------------------------------------------------
        source_fp_after = fingerprint_tree(repo)
        node_fp_after = fingerprint_tree(node_repo)
        add(
            "source_workspaces_untouched",
            source_fp_before == source_fp_after and node_fp_before == node_fp_after,
            "全部导出/恢复/并发/中断实验后源项目工作区指纹保持不变",
            {
                "python_source_changed": [k for k in sorted(set(source_fp_before) | set(source_fp_after)) if source_fp_before.get(k) != source_fp_after.get(k)],
                "node_source_changed": [k for k in sorted(set(node_fp_before) | set(node_fp_after)) if node_fp_before.get(k) != node_fp_after.get(k)],
            },
        )
    except Exception as exc:  # noqa: BLE001
        import traceback

        add("unhandled_verification_error", False, f"{type(exc).__name__}: {exc}", {"traceback": traceback.format_exc()})
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        p25t.force_rmtree(node_parent)

    passed = sum(1 for item in CHECKS if item["ok"])
    total = len(CHECKS)
    result = {
        "phase": 26,
        "title": "可靠性与安全加固",
        "generated_at": rel.now_iso(),
        "passed": passed,
        "total": total,
        "ok": passed == total and total > 0,
        "checks": CHECKS,
    }
    (out_dir / "phase26-verification.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"\nPhase 26 verification: {passed}/{total} passed", flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(run())
