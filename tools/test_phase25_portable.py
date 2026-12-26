"""Phase 25 tests: portable handoff packages, scopes, restore, acceptance, file association, HTTP."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import agenttransfer_host as host
import dev_memory as dm
import file_association as fa
import portable_handoff as ph
import unified_console as uc
import unified_data as ud
import unified_store as us
from phase22_verify import HttpConsole


class StubDialogs:
    def call(self, action: str, **kwargs):
        return None


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


def git(repo: Path, *args: str) -> str:
    cp = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=30,
        encoding="utf-8",
        errors="replace",
    )
    if cp.returncode != 0:
        raise RuntimeError(f"git {args} failed: {cp.stderr}")
    return cp.stdout.strip()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def init_git(repo: Path, message: str = "init") -> None:
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "phase25-test@example.com")
    git(repo, "config", "user.name", "Phase25 Test")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)


def seed_project(db: Path, repo: Path, *, source: str, sid: str, text: str, title: str = "fixture") -> dict:
    us.ensure_schema(db)
    ud.index_bundle(
        db,
        {
            "source": source,
            "source_session_id": sid,
            "title": title,
            "created_at": "2026-12-10T09:00:00+08:00",
            "updated_at": "2026-12-10T09:00:03+08:00",
            "capture_method": "test_fixture",
            "capture_status": "captured",
            "project_candidates": [str(repo)],
            "messages": [
                {"role": "user", "content": text, "timestamp": "2026-12-10T09:00:01+08:00", "seq": 1},
                {"role": "assistant", "content": "已记录并完成方案确认。", "timestamp": "2026-12-10T09:00:02+08:00", "seq": 2},
            ],
        },
    )
    project = next(
        p for p in ud.list_projects(db, with_counts=True) if Path(str(p.get("root_path") or "")).resolve() == repo.resolve()
    )
    dm.extract_memory(db, project_id=project["id"])
    session = ud.list_sessions(db, project_id=project["id"])[0]
    return {"project": project, "session": session, "source": source}


def python_fixture(base: Path, *, dirty: bool = True) -> tuple[Path, Path]:
    repo = base / "py-booking"
    write(repo / "pyproject.toml", "[project]\nname = 'py-booking'\nversion = '0.1.0'\n")
    write(
        repo / "app.py",
        "def total_price(nights, nightly):\n    return nights * nightly\n",
    )
    write(
        repo / "tests" / "test_app.py",
        "import unittest\nfrom app import total_price\n\n"
        "class PriceTests(unittest.TestCase):\n"
        "    def test_total(self):\n"
        "        self.assertEqual(total_price(2, 100), 200)\n",
    )
    write(repo / "data" / "reservations.json", '{"items": []}\n')
    init_git(repo, "py-booking baseline")
    clone = base / "py-booking-receiver"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    if dirty:
        write(repo / "app.py", "def total_price(nights, nightly):\n    # staged feature\n    return nights * nightly\n")
        git(repo, "add", "app.py")
        write(
            repo / "tests" / "test_app.py",
            (repo / "tests" / "test_app.py").read_text(encoding="utf-8") + "# unstaged note\n",
        )
        write(repo / "docs" / "notes.md", "untracked note from sender\n")
    return repo, clone


def node_fixture(base: Path) -> Path:
    repo = base / "node-kanban"
    write(
        repo / "package.json",
        json.dumps(
            {"name": "node-kanban", "version": "1.0.0", "scripts": {"test": "node tests/run.js"}},
            indent=2,
        )
        + "\n",
    )
    write(
        repo / "src" / "store.js",
        "const tasks = [];\nfunction addTask(t) { tasks.push(t); return tasks.length; }\n"
        "module.exports = { addTask, list: () => tasks };\n",
    )
    write(
        repo / "tests" / "run.js",
        "const { addTask, list } = require('../src/store');\n"
        "if (addTask('a') !== 1 || list().length !== 1) process.exit(1);\n"
        "console.log('node-kanban tests passed');\n",
    )
    return repo


def java_fixture(base: Path) -> Path:
    repo = base / "java-inventory"
    write(
        repo / "pom.xml",
        "<project><modelVersion>4.0.0</modelVersion><groupId>demo</groupId>"
        "<artifactId>inventory</artifactId><version>1.0</version></project>\n",
    )
    write(
        repo / "src" / "Inventory.java",
        "public class Inventory {\n"
        "  public static void main(String[] args) {\n"
        "    int stock = 3 + 4;\n"
        "    if (stock != 7) throw new AssertionError(\"bad stock\");\n"
        "    System.out.println(\"java-inventory acceptance passed: \" + stock);\n"
        "  }\n"
        "}\n",
    )
    write(repo / "data" / "rules.json", '{"reserved": true}\n')
    init_git(repo, "java-inventory baseline")
    return repo


class PortableHandoffTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="at-p25-test-"))

    def tearDown(self):
        try:
            force_rmtree(self.base)
        except OSError:
            pass

    def test_stack_detection_three_stacks_and_unknown(self):
        py = self.base / "stack-py"
        write(py / "pyproject.toml", "[project]\nname='x'\n")
        write(py / "pkg" / "mod.py", "x = 1\n")
        write(py / "tests" / "test_mod.py", "x = 1\n")
        stack = ph.detect_tech_stack(py)
        self.assertEqual(stack["primary_type"], "python")
        self.assertIn("Python", stack["languages"])
        self.assertIn("pyproject.toml", stack["manifests"])
        self.assertTrue(any(c["command"].startswith("python -m unittest") for c in stack["suggested_commands"]))

        node = node_fixture(self.base / "stack-node")
        nstack = ph.detect_tech_stack(node)
        self.assertEqual(nstack["primary_type"], "javascript")
        self.assertTrue(any(c["command"] == "npm test" for c in nstack["suggested_commands"]))

        java = java_fixture(self.base / "stack-java")
        jstack = ph.detect_tech_stack(java)
        self.assertEqual(jstack["primary_type"], "java")
        self.assertIn("pom.xml", jstack["manifests"])
        self.assertTrue(any(c["command"] == "mvn test" for c in jstack["suggested_commands"]))

        unknown = self.base / "stack-unknown"
        write(unknown / "notes.txt", "plain files\n")
        ustack = ph.detect_tech_stack(unknown)
        self.assertEqual(ustack["primary_type"], "generic")
        self.assertFalse(ustack["matched"])
        self.assertTrue(any("未识别" in item for item in ustack["limitations"]))

        vue = self.base / "stack-vue"
        write(vue / "package.json", json.dumps({"dependencies": {"vue": "^3.0.0"}, "scripts": {"test": "vitest"}}))
        write(vue / "src" / "App.vue", "<template><div/></template>\n")
        vstack = ph.detect_tech_stack(vue)
        self.assertEqual(vstack["primary_type"], "vue")
        self.assertIn("Vue", vstack["languages"])

    def test_acceptance_truthfulness_and_failures(self):
        repo = self.base / "accept-repo"
        write(repo / "pyproject.toml", "[project]\nname='x'\n")
        write(repo / "protected.json", '{"keep": true}\n')
        init_git(repo)
        stack = ph.detect_tech_stack(repo)
        config = ph.build_acceptance_config(
            repo,
            stack,
            protected_files=["protected.json"],
            check_commands=[{"label": "slow", "command": f'"{sys.executable}" -c "import time; time.sleep(2)"'}],
        )
        self.assertEqual(config["truth_policy"]["not_run_is_not_passed"], True)
        result = ph.run_acceptance(
            config,
            workspace=repo,
            expected_files=[
                {"path": "pyproject.toml", "sha256": ph._sha256_file(repo / "pyproject.toml")},
                {"path": "protected.json", "sha256": ph._sha256_file(repo / "protected.json")},
            ],
            git_expected={"root_commit_sha": git(repo, "rev-list", "--max-parents=0", "HEAD"), "head": git(repo, "rev-parse", "HEAD")},
            restoration={"ok": True, "mode": "test"},
            run_project_checks=False,
        )
        self.assertEqual(result["overall"], "partial")
        self.assertFalse(result["passed"])
        self.assertIn("project_checks_not_run", result["reasons"])
        project_check = result["project_specific"]["checks"][0]
        self.assertEqual(project_check["status"], "not_run")
        self.assertFalse(project_check["executed"])

        # Missing expected file -> file_integrity failed; modified protected file -> protected_files failed.
        write(repo / "protected.json", '{"keep": false}\n')
        result2 = ph.run_acceptance(
            config,
            workspace=repo,
            expected_files=[
                {"path": "pyproject.toml", "sha256": "0" * 64},
                {"path": "missing.txt", "sha256": "0" * 64},
            ],
            run_project_checks=False,
        )
        by_id = {c["id"]: c for c in result2["common"]["checks"]}
        self.assertEqual(by_id["file_integrity"]["status"], "failed")
        self.assertEqual(by_id["protected_files"]["status"], "failed")
        self.assertEqual(result2["overall"], "failed")

        # Timeout must be failed/timeout, never passed.
        timeout_cfg = ph.build_acceptance_config(
            repo,
            stack,
            check_commands=[{"label": "timeout", "command": f'"{sys.executable}" -c "import time; time.sleep(2)"'}],
        )
        result3 = ph.run_acceptance(timeout_cfg, workspace=repo, restoration={"ok": True}, run_project_checks=True, timeout=0.2)
        self.assertEqual(result3["project_specific"]["checks"][0]["status"], "timeout")
        self.assertEqual(result3["overall"], "failed")

        # Missing configured project check command -> failed.
        missing_cfg = ph.build_acceptance_config(repo, stack, check_commands=["definitely-not-a-real-command-p25 --check"])
        result4 = ph.run_acceptance(missing_cfg, workspace=repo, restoration={"ok": True}, run_project_checks=True)
        self.assertEqual(result4["project_specific"]["checks"][0]["status"], "failed")
        self.assertEqual(result4["overall"], "failed")

    def test_incremental_git_package_tamper_and_restore(self):
        repo, clone = python_fixture(self.base)
        db = self.base / "incremental.db"
        seeded = seed_project(db, repo, source="codex", sid="py-s1", text="实现价格计算并保留预订数据 SMOKE_PY。")
        project, session = seeded["project"], seeded["session"]
        result = ph.create_portable_package(
            db,
            project_id=project["id"],
            source="codex",
            session_ids=[session["id"]],
            scope="incremental",
            runtime=self.base / "runtime",
            protected_files=["data/reservations.json"],
            check_commands=[{"label": "Python 单元测试", "command": f'"{sys.executable}" -m unittest discover -s tests -v'}],
        )
        self.assertEqual(result["scope"], "incremental")
        self.assertTrue(result["package_path"].endswith(".agentpassport"))
        self.assertTrue(result["integrity"]["ok"])
        self.assertTrue(result["passport"]["passport_id"])
        self.assertEqual(
            sorted(result["snapshot"]["expected_changes"]),
            ["app.py", "docs/notes.md", "tests/test_app.py"],
        )
        self.assertIn("repo_has_uncommitted_changes_captured_as_snapshot", result["warnings"])
        inspect = ph.inspect_portable_package(result["package_path"])
        self.assertEqual(inspect["integrity"]["verified_files"], result["integrity"]["verified_files"])
        self.assertEqual(inspect["scope"], "incremental")
        self.assertEqual(inspect["tech_stack"]["primary_type"], "python")
        self.assertEqual(inspect["passport"]["passport_id"], result["passport"]["passport_id"])
        self.assertTrue(inspect["acceptance"]["truth_policy"]["not_run_is_not_passed"])

        restored = ph.restore_portable_package(
            result["package_path"], runtime=self.base / "runtime", repo=clone, run_project_checks=True
        )
        self.assertEqual(restored["status"], "success")
        self.assertEqual(restored["acceptance"]["overall"], "passed")
        self.assertEqual(restored["acceptance"]["summary"]["project_passed"], 1)
        for check in restored["acceptance"]["common"]["checks"] + restored["acceptance"]["project_specific"]["checks"]:
            self.assertIn(check["status"], ("passed", "not_applicable"), check)
        workspace = Path(restored["workspace"])
        self.assertIn("# staged feature", (workspace / "app.py").read_text(encoding="utf-8"))
        self.assertEqual((workspace / "docs" / "notes.md").read_text(encoding="utf-8"), "untracked note from sender\n")
        self.assertIn("# unstaged note", (workspace / "tests" / "test_app.py").read_text(encoding="utf-8"))
        # Receiver's original clone stays untouched.
        self.assertEqual(git(clone, "status", "--porcelain"), "")
        # Restored worktree scene matches staged/unstaged/untracked layers.
        scene = ph._git_scene_sets(workspace)
        self.assertEqual(scene["staged"], ["app.py"])
        self.assertEqual(scene["unstaged"], ["tests/test_app.py"])
        self.assertEqual(
            [p for p in scene["untracked"] if "__pycache__" not in p],
            ["docs/notes.md"],
        )

        # Tampered package entry -> integrity failed.
        tampered = self.base / "tampered.agentpassport"
        with zipfile.ZipFile(result["package_path"]) as src, zipfile.ZipFile(tampered, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "project/metadata.json":
                    data = data.replace(b"py-booking", b"evil-project")
                dst.writestr(info, data)
        with self.assertRaises(ph.PortableError) as ctx:
            ph.inspect_portable_package(tampered)
        self.assertEqual(ctx.exception.code, "integrity_failed")
        self.assertIn("project/metadata.json", ctx.exception.detail["mismatched"])

        # Missing entry -> integrity failed.
        missing = self.base / "missing.agentpassport"
        with zipfile.ZipFile(result["package_path"]) as src, zipfile.ZipFile(missing, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                if info.filename != "materials/HANDOFF.md":
                    dst.writestr(info, src.read(info.filename))
        with self.assertRaises(ph.PortableError) as ctx2:
            ph.inspect_portable_package(missing)
        self.assertEqual(ctx2.exception.code, "integrity_failed")
        self.assertIn("materials/HANDOFF.md", ctx2.exception.detail["missing_in_zip"])

        # Path traversal zip -> rejected before extraction.
        evil = self.base / "evil.agentpassport"
        with zipfile.ZipFile(evil, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps({"schema_version": ph.PORTABLE_SCHEMA_VERSION, "scope": "context"}))
            zf.writestr("checksums.json", json.dumps({"files": {}}))
            zf.writestr("../escape.txt", "evil")
        with self.assertRaises(ph.PortableError) as ctx3:
            ph.inspect_portable_package(evil)
        self.assertEqual(ctx3.exception.code, "invalid_package_path")
        self.assertFalse((self.base / "escape.txt").exists())

        # Restoring into an unrelated repository is rejected; untouched.
        other = self.base / "other-repo"
        write(other / "other.txt", "other repo\n")
        init_git(other, "other baseline")
        before = git(other, "status", "--porcelain")
        with self.assertRaises(ph.PortableError) as ctx4:
            ph.restore_portable_package(result["package_path"], runtime=self.base / "runtime", repo=other)
        self.assertEqual(ctx4.exception.code, "repository_mismatch")
        self.assertEqual(git(other, "status", "--porcelain"), before)

    def test_full_project_non_git_node_snapshot_and_overwrite_guard(self):
        repo = node_fixture(self.base)
        db = self.base / "node.db"
        seeded = seed_project(db, repo, source="claude", sid="node-s1", text="实现看板任务存储模块，保留 NODE_MARK。")
        with self.assertRaises(ph.PortableError) as ctx:
            ph.create_portable_package(
                db,
                project_id=seeded["project"]["id"],
                source="claude",
                session_ids=[seeded["session"]["id"]],
                scope="incremental",
                runtime=self.base / "runtime",
            )
        self.assertEqual(ctx.exception.code, "incremental_requires_git_repo")

        result = ph.create_portable_package(
            db,
            project_id=seeded["project"]["id"],
            source="claude",
            session_ids=[seeded["session"]["id"]],
            scope="full_project",
            runtime=self.base / "runtime",
            check_commands=[{"label": "Node 测试", "command": "node tests/run.js"}],
        )
        self.assertEqual(result["scope"], "full_project")
        self.assertEqual(result["tech_stack"]["primary_type"], "javascript")
        self.assertEqual(result["snapshot"]["kind"], "file_snapshot")
        self.assertFalse(result["snapshot"]["git_bundle"]["present"])
        self.assertIn("non_git_project_no_git_baseline", result["warnings"])
        self.assertGreaterEqual(result["snapshot"]["file_count"], 3)
        inspect = ph.inspect_portable_package(result["package_path"])
        self.assertEqual(inspect["snapshot"]["kind"], "file_snapshot")
        self.assertFalse(inspect["git"]["is_git"])

        target = self.base / "node-restored"
        restored = ph.restore_portable_package(
            result["package_path"],
            runtime=self.base / "runtime",
            target_dir=target,
            run_project_checks=True,
        )
        self.assertEqual(restored["status"], "success")
        self.assertEqual(restored["restoration"]["mode"], "non_git_file_snapshot")
        self.assertEqual(restored["git"]["restored"], False)
        self.assertEqual(restored["snapshot"]["restored_files"], restored["snapshot"]["verified_files"])
        self.assertFalse((target / ".git").exists())
        self.assertTrue((target / "src" / "store.js").is_file())
        by_id = {c["id"]: c for c in restored["acceptance"]["common"]["checks"]}
        self.assertEqual(by_id["git_repo_identity"]["status"], "not_applicable")
        self.assertEqual(by_id["file_integrity"]["status"], "passed")
        self.assertEqual(by_id["code_modification_scope"]["status"], "passed")
        self.assertEqual(by_id["workspace_restore"]["status"], "passed")
        if shutil.which("node"):
            self.assertEqual(restored["acceptance"]["overall"], "passed")
            pcheck = restored["acceptance"]["project_specific"]["checks"][0]
            self.assertEqual(pcheck["status"], "passed")
            self.assertIn("node-kanban tests passed", pcheck["evidence"]["stdout"])
        else:
            self.assertEqual(restored["acceptance"]["project_specific"]["checks"][0]["status"], "failed")
            self.assertEqual(restored["acceptance"]["overall"], "failed")

        # Non-empty target must never be overwritten.
        occupied = self.base / "occupied"
        write(occupied / "keep.txt", "keep me\n")
        with self.assertRaises(ph.PortableError) as ctx2:
            ph.restore_portable_package(result["package_path"], runtime=self.base / "runtime", target_dir=occupied)
        self.assertEqual(ctx2.exception.code, "restore_target_exists")
        self.assertEqual((occupied / "keep.txt").read_text(encoding="utf-8"), "keep me\n")
        self.assertFalse((occupied / "package.json").exists())

    def test_full_project_git_java_bundle_restore(self):
        repo = java_fixture(self.base)
        db = self.base / "java.db"
        seeded = seed_project(db, repo, source="trae", sid="java-s1", text="实现库存盘点模块，保护规则数据 JAVA_MARK。")
        result = ph.create_portable_package(
            db,
            project_id=seeded["project"]["id"],
            source="trae",
            session_ids=[seeded["session"]["id"]],
            scope="full_project",
            runtime=self.base / "runtime",
            protected_files=["data/rules.json"],
            check_commands=[
                {"label": "Java 编译", "command": "javac -d build src/Inventory.java"},
                {"label": "Java 运行检查", "command": "java -cp build Inventory"},
            ],
        )
        self.assertEqual(result["tech_stack"]["primary_type"], "java")
        self.assertEqual(result["snapshot"]["kind"], "git_bundle_plus_file_snapshot")
        self.assertTrue(result["snapshot"]["git_bundle"]["present"])
        inspect = ph.inspect_portable_package(result["package_path"])
        self.assertTrue(inspect["snapshot"]["git_bundle"]["present"])
        self.assertEqual(inspect["tech_stack"]["primary_type"], "java")

        target = self.base / "java-restored"
        restored = ph.restore_portable_package(
            result["package_path"],
            runtime=self.base / "runtime",
            target_dir=target,
            run_project_checks=True,
        )
        self.assertEqual(restored["status"], "success")
        self.assertTrue(restored["git"]["restored"])
        self.assertTrue(restored["git"]["bundle_used"])
        self.assertEqual(restored["git"]["head"], git(repo, "rev-parse", "HEAD"))
        self.assertEqual(git(target, "log", "-1", "--format=%s"), "java-inventory baseline")
        # javac/java above may create build/; verify tracked clean state excluding build/
        status_lines = [line for line in git(target, "status", "--porcelain").splitlines() if line.strip() != "?? build/"]
        self.assertEqual(status_lines, [])
        self.assertEqual((target / "data" / "rules.json").read_text(encoding="utf-8"), '{"reserved": true}\n')
        by_id = {c["id"]: c for c in restored["acceptance"]["common"]["checks"]}
        self.assertEqual(by_id["git_repo_identity"]["status"], "passed")
        self.assertEqual(by_id["protected_files"]["status"], "passed")
        if shutil.which("javac") and shutil.which("java"):
            self.assertEqual(restored["acceptance"]["overall"], "passed")
            checks = restored["acceptance"]["project_specific"]["checks"]
            self.assertEqual([c["status"] for c in checks], ["passed", "passed"])
            self.assertIn("java-inventory acceptance passed: 7", checks[1]["evidence"]["stdout"])
        else:
            self.assertEqual(restored["acceptance"]["project_specific"]["checks"][0]["status"], "failed")
            self.assertEqual(restored["acceptance"]["overall"], "failed")

    def test_context_scope_and_upload_and_file_association(self):
        repo, clone = python_fixture(self.base)
        db = self.base / "context.db"
        seeded = seed_project(db, repo, source="codex", sid="ctx-s1", text="上下文包测试需求 CONTEXT_MARK。")
        result = ph.create_portable_package(
            db,
            project_id=seeded["project"]["id"],
            source="codex",
            session_ids=[seeded["session"]["id"]],
            scope="context",
            runtime=self.base / "runtime",
        )
        self.assertEqual(result["snapshot"]["kind"], "none")
        self.assertEqual(result["snapshot"]["file_count"], 0)
        self.assertEqual(result["totals"]["snapshot_files"], 0)
        inspect = ph.inspect_portable_package(result["package_path"])
        self.assertFalse(inspect["snapshot"]["has_file_snapshot"])
        self.assertGreater(inspect["message_count"], 0)
        with self.assertRaises(ph.PortableError) as ctx:
            ph.restore_portable_package(result["package_path"], runtime=self.base / "runtime")
        self.assertEqual(ctx.exception.code, "repo_required")

        before = git(clone, "status", "--porcelain")
        restored = ph.restore_portable_package(result["package_path"], runtime=self.base / "runtime", repo=clone)
        self.assertEqual(restored["status"], "success")
        self.assertEqual(restored["restoration"]["mode"], "context_only_existing_repo")
        self.assertEqual(Path(restored["workspace"]).resolve(), clone.resolve())
        self.assertEqual(git(clone, "status", "--porcelain"), before)
        self.assertTrue(Path(restored["handoff_file"]).is_file())
        self.assertTrue(Path(restored["context_file"]).is_file())
        self.assertEqual(restored["acceptance"]["overall"], "partial")
        self.assertIn("context_only", restored["restoration"]["mode"])

        # Upload raw bytes with a hostile filename is sanitized and staged under imports/.
        raw = Path(result["package_path"]).read_bytes()
        uploaded = ph.save_uploaded_package(raw, "..\\..\\evil name.agentpassport", runtime=self.base / "runtime")
        staged = Path(uploaded["staged_path"])
        self.assertTrue(staged.is_file())
        self.assertEqual(staged.parent.name, "imports")
        self.assertEqual(staged.parent.parent.resolve(), (self.base / "runtime").resolve())
        self.assertEqual(uploaded["integrity"]["ok"], True)
        self.assertEqual(uploaded["package_id"], result["package_id"])
        with self.assertRaises(ph.PortableError):
            ph.save_uploaded_package(b"not a zip", "bad.agentpassport", runtime=self.base / "runtime")
        leftovers = [p.name for p in (self.base / "runtime" / "imports").iterdir() if p.name.endswith("bad.agentpassport")]
        self.assertEqual(leftovers, [])

        # File association command shape + safe register/unregister round-trip on Windows.
        command = fa.build_open_command()
        self.assertIn("--open", command)
        self.assertIn('"%1"', command)
        if os.name == "nt":
            before_state = fa.query_file_association()
            backup_runtime = self.base / "fa-runtime"
            registered = fa.perform("register", runtime=backup_runtime)
            self.assertTrue(registered["registered"])
            self.assertIn("--open", registered["command"])
            self.assertTrue(Path(registered["backup_path"]).is_file())
            after = fa.perform("unregister", runtime=backup_runtime)
            self.assertEqual(after["registered"], before_state["registered"])
            self.assertEqual(after.get("extension_default"), before_state.get("extension_default"))
            self.assertEqual(after.get("command"), before_state.get("command"))

    def test_http_upload_options_initial_open_and_transfers(self):
        repo, _clone = python_fixture(self.base, dirty=False)
        db = self.base / "http.db"
        seeded = seed_project(db, repo, source="codex", sid="http-s1", text="HTTP 交接包接口测试 HTTP_MARK。")
        project = seeded["project"]
        session = seeded["session"]
        runtime = self.base / "runtime"
        created = ph.create_portable_package(
            db,
            project_id=project["id"],
            source="codex",
            session_ids=[session["id"]],
            scope="context",
            runtime=runtime,
        )
        package_path = created["package_path"]
        httpd, api, state = host.create_server(
            port=0,
            runtime=runtime,
            dialogs=StubDialogs(),
            data_db=db,
            initial_open=package_path,
        )
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        client = HttpConsole(f"http://127.0.0.1:{httpd.server_address[1]}", api.token)
        try:
            options = client.ok("unified/portable-options", {"project_id": project["id"]})
            self.assertEqual(options["schema_version"], ph.PORTABLE_OPTIONS_SCHEMA)
            self.assertEqual(options["portable"]["selected_stack"]["primary_type"], "python")
            self.assertEqual(len(options["portable"]["scopes"]), 3)
            self.assertIn(session["id"], [s["id"] for s in options["sessions_by_source"].get("codex", [])])

            preview = client.ok(
                "unified/portable-preview",
                {"project_id": project["id"], "source": "codex", "session_ids": [session["id"]], "scope": "context"},
            )
            self.assertEqual(preview["tech_stack"]["primary_type"], "python")
            self.assertEqual(len(preview["acceptance"]["common"]["checks"]), 7)

            listed = client.ok("unified/portable-inspect", {"package_path": package_path})
            self.assertTrue(listed["integrity"]["ok"])

            # Raw drag-drop upload route (no JSON / base64).
            raw = Path(package_path).read_bytes()
            filename = urllib.parse.quote("拖拽 交接包.agentpassport")
            request = urllib.request.Request(
                f"{client.base}/api/portable/upload?filename={filename}",
                data=raw,
                headers={"Content-Type": "application/octet-stream", "X-AT-Token": api.token},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                uploaded = json.loads(response.read().decode("utf-8"))
            self.assertTrue(uploaded["ok"])
            self.assertTrue(uploaded["data"]["integrity"]["ok"])
            self.assertEqual(uploaded["data"]["package_id"], created["package_id"])
            self.assertTrue(Path(uploaded["data"]["staged_path"]).is_file())

            opened = client.ok("unified/portable-initial-open", {})
            self.assertEqual(opened["path"], package_path)
            self.assertEqual(opened["inspect"]["package_id"], created["package_id"])
            again = client.ok("unified/portable-initial-open", {})
            self.assertTrue(again["already_delivered"])
            self.assertIsNone(again["inspect"])

            # ConsoleService create/restore should record transfers.
            service = uc.ConsoleService(db, runtime=runtime)
            created2 = service.portable_create(
                {
                    "project_id": project["id"],
                    "source": "codex",
                    "session_ids": [session["id"]],
                    "scope": "context",
                }
            )
            self.assertTrue(created2["transfer_id"])
            restored = service.portable_restore({"package_path": created2["package_path"], "repo": str(repo)})
            self.assertTrue(restored["transfer_id"])
            self.assertEqual(restored["status"], "success")
            transfers = service.transfers({"limit": 20})["items"]
            kinds = {item.get("kind") for item in transfers}
            self.assertIn("portable_package", kinds)
            self.assertIn("portable_restore", kinds)
            disk = json.loads(Path(restored["result_path"]).read_text(encoding="utf-8"))
            self.assertEqual(disk["transfer_id"], restored["transfer_id"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
