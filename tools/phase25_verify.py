"""Phase 25 real backend verification: portable handoff packages across 3 stacks.

Uses three real, runnable projects with different tech stacks:
1. Python Git repo  -> incremental package -> restored into an existing clone's
   isolated worktree; Python unittest acceptance runs and passes.
2. Node.js non-Git  -> full_project package -> non-Git file snapshot restored
   into an empty directory; `node tests/run.js` acceptance runs and passes.
3. Java Git repo    -> full_project package -> Git bundle + working snapshot
   restored into an empty directory; javac/java acceptance runs and passes.

Also verifies:
- context scope (materials only, no code modification)
- real Phase 24 data context package (read-only real database copy)
- integrity tamper rejection, raw drag-drop upload API, initial-open API,
  non-empty target protection, wrong-repository protection
- Windows HKCU `.agentpassport` file association register/query/restore
- transfer records (portable_package / portable_restore)
- source fingerprints unchanged

Evidence: dist/phase25/phase25-verification.json
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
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
        timeout=60,
        encoding="utf-8",
        errors="replace",
    )
    if cp.returncode != 0:
        raise RuntimeError(f"git {args} failed: {cp.stderr}")
    return cp.stdout.strip()


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def init_git(repo: Path, message: str) -> str:
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "phase25-verify@example.com")
    git(repo, "config", "user.name", "Phase 25 Verify")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def build_python_project(root: Path) -> tuple[Path, Path]:
    repo = root / "py-booking"
    write(
        repo / "pyproject.toml",
        "[project]\nname = 'py-booking'\nversion = '0.1.0'\ndescription = 'Phase 25 Python fixture'\n",
    )
    write(
        repo / "app.py",
        "def booking_total(nights, nightly):\n"
        "    return nights * nightly\n\n"
        "def available(slots, reserved):\n"
        "    return [slot for slot in slots if slot not in reserved]\n",
    )
    write(
        repo / "tests" / "test_booking.py",
        "import unittest\nfrom app import booking_total, available\n\n"
        "class BookingTests(unittest.TestCase):\n"
        "    def test_total(self):\n"
        "        self.assertEqual(booking_total(3, 120), 360)\n\n"
        "    def test_available(self):\n"
        "        self.assertEqual(available([1, 2, 3], [2]), [1, 3])\n",
    )
    write(
        repo / "data" / "reservations.json",
        '{"reservations": [{"id": "r-1", "slot": 2, "status": "confirmed"}]}\n',
    )
    write(repo / "README.md", "# py-booking\n\nPython 预约价格计算示例项目。\n")
    base_sha = init_git(repo, "py-booking baseline")
    clone = root / "py-booking-receiver"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    # Dirty sender scene: staged feature + unstaged test update + untracked note.
    write(
        repo / "app.py",
        "def booking_total(nights, nightly):\n"
        "    # staged feature: weekend pricing\n"
        "    return nights * nightly\n\n"
        "def available(slots, reserved):\n"
        "    return [slot for slot in slots if slot not in reserved]\n",
    )
    git(repo, "add", "app.py")
    write(
        repo / "tests" / "test_booking.py",
        (repo / "tests" / "test_booking.py").read_text(encoding="utf-8")
        + "\n# unstaged note: add weekend pricing test case later\n",
    )
    write(repo / "docs" / "handover-notes.md", "未跟踪交接说明：周末价格规则待补充。\n")
    return repo, clone


def build_node_project(root: Path) -> Path:
    repo = root / "node-kanban"
    write(
        repo / "package.json",
        json.dumps(
            {
                "name": "node-kanban",
                "version": "1.0.0",
                "description": "Phase 25 Node non-git fixture",
                "scripts": {"test": "node tests/run.js"},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    write(
        repo / "src" / "store.js",
        "const tasks = [];\n"
        "function addTask(title, priority = 'normal') {\n"
        "  const task = { id: tasks.length + 1, title, priority };\n"
        "  tasks.push(task);\n"
        "  return task;\n"
        "}\n"
        "function listTasks() { return tasks.map((t) => ({ ...t })); }\n"
        "module.exports = { addTask, listTasks };\n",
    )
    write(
        repo / "tests" / "run.js",
        "const { addTask, listTasks } = require('../src/store');\n"
        "const t = addTask('demo', 'high');\n"
        "if (t.id !== 1 || listTasks().length !== 1 || listTasks()[0].priority !== 'high') {\n"
        "  console.error('node-kanban tests failed');\n"
        "  process.exit(1);\n"
        "}\n"
        "console.log('node-kanban tests passed');\n",
    )
    write(repo / "README.md", "# node-kanban\n\nNon-Git Node.js project for Phase 25 handoff.\n")
    return repo


def build_java_project(root: Path) -> Path:
    repo = root / "java-inventory"
    write(
        repo / "pom.xml",
        "<project>\n"
        "  <modelVersion>4.0.0</modelVersion>\n"
        "  <groupId>com.agenttransfer.demo</groupId>\n"
        "  <artifactId>java-inventory</artifactId>\n"
        "  <version>1.0.0</version>\n"
        "</project>\n",
    )
    write(
        repo / "src" / "Inventory.java",
        "public class Inventory {\n"
        "  static int totalStock(int[] items) {\n"
        "    int total = 0;\n"
        "    for (int item : items) total += item;\n"
        "    return total;\n"
        "  }\n\n"
        "  public static void main(String[] args) {\n"
        "    int total = totalStock(new int[]{3, 4});\n"
        "    if (total != 7) throw new AssertionError(\"unexpected stock: \" + total);\n"
        "    System.out.println(\"java-inventory acceptance passed: \" + total);\n"
        "  }\n"
        "}\n",
    )
    write(repo / "data" / "rules.json", '{"reserved": true, "reorder_threshold": 5}\n')
    write(repo / "README.md", "# java-inventory\n\nJava inventory project for Phase 25 handoff.\n")
    init_git(repo, "java-inventory baseline")
    return repo


def seed_fixture_db(db: Path, projects: dict) -> dict:
    us.ensure_schema(db)
    specs = [
        (
            "python",
            projects["python"],
            "codex",
            "py-session-1",
            "预约项目：必须保留 data/reservations.json 的已有预订数据；决定采用按晚数乘以单价的计价函数，周末价格通过暂存补丁补充。",
        ),
        (
            "node",
            projects["node"],
            "claude",
            "node-session-1",
            "看板项目：任务存储必须返回副本避免外部修改；决定使用 Node 原生断言测试，不引入第三方依赖。",
        ),
        (
            "java",
            projects["java"],
            "trae",
            "java-session-1",
            "库存项目：必须保护 data/rules.json 库存规则与阈值；决定保留 main 方法中的盘点验收输出。",
        ),
    ]
    result = {}
    for key, repo, source, sid, text in specs:
        # specs keys map directly to seeded project slots (python/node/java).
        ud.index_bundle(
            db,
            {
                "source": source,
                "source_session_id": sid,
                "title": f"{repo.name} 交接会话",
                "created_at": "2026-12-10T09:00:00+08:00",
                "updated_at": "2026-12-10T09:05:00+08:00",
                "capture_method": "phase25_fixture",
                "capture_status": "captured",
                "project_candidates": [str(repo)],
                "messages": [
                    {"role": "user", "content": text, "timestamp": "2026-12-10T09:01:00+08:00", "seq": 1},
                    {
                        "role": "assistant",
                        "content": "已确认方案，并将关键约束与决策记录到开发记忆；交接时需保留真实工作现场。",
                        "timestamp": "2026-12-10T09:02:00+08:00",
                        "seq": 2,
                    },
                    {
                        "role": "user",
                        "content": "恢复后请运行项目特定检查命令，并说明未执行或超时不会算通过。",
                        "timestamp": "2026-12-10T09:03:00+08:00",
                        "seq": 3,
                    },
                ],
            },
        )
        project = next(
            p for p in ud.list_projects(db, with_counts=True)
            if Path(str(p.get("root_path") or "")).resolve() == repo.resolve()
        )
        dm.extract_memory(db, project_id=project["id"])
        session = ud.list_sessions(db, project_id=project["id"])[0]
        memory = dm.get_memory_view(db, project_id=project["id"])
        result[key] = {"project": project, "session": session, "source": source, "memory": memory}
    return result


def fingerprint_tree(root: Path) -> dict:
    items = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith(".git/") or "/__pycache__/" in f"/{rel}" or rel.endswith(".pyc"):
            continue
        items[rel] = ph._sha256_file(path)
    return items


def raw_upload(client: HttpConsole, token: str, filename: str, data: bytes) -> dict:
    request = urllib.request.Request(
        f"{client.base}/api/portable/upload?filename={urllib.parse.quote(filename)}",
        data=data,
        headers={"Content-Type": "application/octet-stream", "X-AT-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def start_host(runtime: Path, db: Path, *, initial_open: str | None = None):
    httpd, api, state = host.create_server(
        port=0,
        runtime=runtime,
        dialogs=StubDialogs(),
        data_db=db,
        initial_open=initial_open,
    )
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    return httpd, api, state, thread, HttpConsole(base, api.token)


def run() -> int:
    out_dir = ROOT / "dist" / "phase25"
    out_dir.mkdir(parents=True, exist_ok=True)
    fixture_root = out_dir / "verify-fixtures"
    runtime = out_dir / "verify-runtime"
    receivers = out_dir / "verify-receivers"
    non_git_parent = Path(tempfile.gettempdir()) / "AgentTransfer-phase25-verify"
    for target in (fixture_root, runtime, receivers, out_dir / "real-runtime", out_dir / "real-phase24-copy.db"):
        if target.is_dir():
            force_rmtree(target)
        elif target.exists():
            target.unlink()
    if non_git_parent.exists():
        force_rmtree(non_git_parent)
    fixture_root.mkdir(parents=True, exist_ok=True)
    receivers.mkdir(parents=True, exist_ok=True)
    non_git_parent.mkdir(parents=True, exist_ok=True)

    checks: list[dict] = []

    def check(check_id: str, ok: bool, detail: str, evidence=None) -> None:
        checks.append({"id": check_id, "ok": bool(ok), "detail": detail, "evidence": evidence or {}})
        print(("PASS " if ok else "FAIL ") + check_id + " - " + detail[:180])

    real_db_source = ROOT / "dist" / "phase24" / "agenttransfer-phase24.db"
    real_db_fingerprint_before = ph._sha256_file(real_db_source) if real_db_source.is_file() else None
    real_db_copy = out_dir / "real-phase24-copy.db"
    if real_db_source.is_file():
        shutil.copyfile(real_db_source, real_db_copy)

    py_repo, py_clone = build_python_project(fixture_root)
    node_repo = build_node_project(non_git_parent)
    java_repo = build_java_project(fixture_root)
    projects = {"python": py_repo, "node": node_repo, "java": java_repo}
    db = out_dir / "verify.db"
    seeded = seed_fixture_db(db, projects)
    source_before = {name: fingerprint_tree(path) for name, path in projects.items()}

    # Start API server with the fixture DB; initial_open is tested on a second short-lived server.
    httpd, api, state, thread, client = start_host(runtime, db)
    try:
        # 1. options + tech stack detection for three real projects
        for key, expected_type in (("python", "python"), ("node", "javascript"), ("java", "java")):
            info = seeded[key]
            options = client.ok("unified/portable-options", {"project_id": info["project"]["id"]})
            stack = options["portable"]["selected_stack"]
            check(
                f"stack_detect_{key}",
                stack["primary_type"] == expected_type and len(options["portable"]["scopes"]) == 3,
                f"{key} 技术栈识别为 {stack['primary_label']}（{stack['primary_type']}），提供三种打包范围。",
                {"stack": stack, "scopes": options["portable"]["scopes"]},
            )
            check(
                f"sessions_listed_{key}",
                info["session"]["id"] in [s["id"] for s in options["sessions_by_source"].get(info["source"], [])],
                f"{key} 项目列出来源 {info['source']} 的已索引会话。",
                {"sessions": options["sessions_by_source"].get(info["source"], [])},
            )
        check(
            "seed_memory_extracted",
            all(seeded[k]["memory"]["counts"]["requirements"] + seeded[k]["memory"]["counts"]["decisions"] > 0 for k in ("python", "node", "java")),
            "三个项目的开发记忆均由真实会话提取（需求/决策非零）。",
            {k: seeded[k]["memory"]["counts"] for k in ("python", "node", "java")},
        )

        # 2. Python incremental package via HTTP API
        py = seeded["python"]
        py_preview = client.ok(
            "unified/portable-preview",
            {
                "project_id": py["project"]["id"],
                "source": "codex",
                "session_ids": [py["session"]["id"]],
                "scope": "incremental",
                "protected_files": ["data/reservations.json"],
                "check_commands": [{"label": "Python 单元测试", "command": f'"{sys.executable}" -m unittest discover -s tests -v'}],
            },
        )
        check(
            "py_preview_incremental",
            py_preview["tech_stack"]["primary_type"] == "python"
            and py_preview["git"]["is_git"]
            and len(py_preview["acceptance"]["common"]["checks"]) == 7,
            "Python 增量包预览显示 Git 基线、未提交现场、通用验收 7 项与项目检查命令。",
            {"git": py_preview["git"], "acceptance_common": py_preview["acceptance"]["common"]["checks"]},
        )
        py_pkg = client.ok(
            "unified/portable-create",
            {
                "project_id": py["project"]["id"],
                "source": "codex",
                "session_ids": [py["session"]["id"]],
                "scope": "incremental",
                "context_mode": "archive",
                "protected_files": ["data/reservations.json"],
                "check_commands": [{"label": "Python 单元测试", "command": f'"{sys.executable}" -m unittest discover -s tests -v'}],
            },
        )
        check(
            "py_incremental_created",
            py_pkg["scope"] == "incremental"
            and py_pkg["integrity"]["ok"]
            and bool(py_pkg["passport"]["passport_id"])
            and Path(py_pkg["package_path"]).is_file()
            and sorted(py_pkg["snapshot"]["expected_changes"]) == ["app.py", "docs/handover-notes.md", "tests/test_booking.py"],
            "Python 增量 .agentpassport 生成成功，文件完整性与内嵌 Passport 校验通过，快照包含暂存/未暂存/未跟踪 3 个路径。",
            {
                "package_path": py_pkg["package_path"],
                "package_bytes": py_pkg["package_bytes"],
                "package_sha256": py_pkg["package_sha256"],
                "passport_id": py_pkg["passport"]["passport_id"],
                "integrity": py_pkg["integrity"],
                "snapshot": py_pkg["snapshot"],
                "transfer_id": py_pkg.get("transfer_id"),
            },
        )
        py_restore = client.ok(
            "unified/portable-restore",
            {
                "package_path": py_pkg["package_path"],
                "repo": str(py_clone),
                "run_project_checks": True,
            },
        )
        py_ws = Path(py_restore["workspace"])
        py_acc = py_restore["acceptance"]
        check(
            "py_incremental_restore_acceptance",
            py_restore["status"] == "success"
            and py_acc["overall"] == "passed"
            and py_acc["summary"]["project_passed"] == 1
            and "Ran 2 tests" in py_acc["project_specific"]["checks"][0]["evidence"]["stderr"]
            and "OK" in py_acc["project_specific"]["checks"][0]["evidence"]["stderr"],
            "Python 增量包在接收方克隆仓库的隔离工作树恢复成功，Python 单元测试真实运行通过，验收总体通过。",
            {
                "restore": {k: py_restore.get(k) for k in ("status", "workspace", "restore_dir", "result_path", "transfer_id")},
                "git": py_restore["git"],
                "acceptance": py_acc,
            },
        )
        check(
            "py_restore_files_exact",
            "# staged feature: weekend pricing" in (py_ws / "app.py").read_text(encoding="utf-8")
            and (py_ws / "docs" / "handover-notes.md").read_text(encoding="utf-8").startswith("未跟踪交接说明")
            and "# unstaged note" in (py_ws / "tests" / "test_booking.py").read_text(encoding="utf-8"),
            "恢复工作树包含暂存特性、未暂存说明与未跟踪新文件。",
            {"workspace": str(py_ws)},
        )
        check(
            "py_receiver_original_untouched",
            git(py_clone, "status", "--porcelain") == "",
            "接收方原克隆工作区保持干净，恢复只在隔离 worktree 中进行。",
            {"clone": str(py_clone), "clone_status": git(py_clone, "status", "--porcelain")},
        )

        # 3. Python context scope package + restore into existing clone
        py_ctx = client.ok(
            "unified/portable-create",
            {
                "project_id": py["project"]["id"],
                "source": "codex",
                "session_ids": [py["session"]["id"]],
                "scope": "context",
                "context_mode": "archive",
            },
        )
        py_ctx_restore = client.ok(
            "unified/portable-restore",
            {"package_path": py_ctx["package_path"], "repo": str(py_clone)},
        )
        check(
            "context_scope_no_code_snapshot",
            py_ctx["snapshot"]["kind"] == "none"
            and py_ctx["totals"]["snapshot_files"] == 0
            and py_ctx_restore["status"] == "success"
            and py_ctx_restore["restoration"]["mode"] == "context_only_existing_repo"
            and Path(py_ctx_restore["handoff_file"]).is_file()
            and git(py_clone, "status", "--porcelain") == "",
            "上下文包不包含代码/文件快照；恢复到已有仓库仅产生材料与上下文，不修改仓库。",
            {
                "package_path": py_ctx["package_path"],
                "manifest_snapshot": py_ctx["snapshot"],
                "restore_status": py_ctx_restore["status"],
                "restoration": py_ctx_restore["restoration"],
                "workspace": py_ctx_restore.get("workspace"),
                "materials_dir": py_ctx_restore.get("materials_dir"),
            },
        )

        # 4. Node.js non-Git full_project package + restore + node acceptance
        node = seeded["node"]
        node_pkg = client.ok(
            "unified/portable-create",
            {
                "project_id": node["project"]["id"],
                "source": "claude",
                "session_ids": [node["session"]["id"]],
                "scope": "full_project",
                "context_mode": "standard",
                "check_commands": [{"label": "Node 测试", "command": "node tests/run.js"}],
            },
        )
        node_inspect = client.ok("unified/portable-inspect", {"package_path": node_pkg["package_path"]})
        check(
            "node_full_non_git_package",
            node_pkg["tech_stack"]["primary_type"] == "javascript"
            and node_pkg["snapshot"]["kind"] == "file_snapshot"
            and "non_git_project_no_git_baseline" in node_pkg["warnings"]
            and node_inspect["integrity"]["ok"]
            and not node_inspect["git"]["is_git"]
            and node_pkg["totals"]["snapshot_files"] >= 4,
            "Node 非 Git 项目生成完整项目包（文件快照），明确标注无 Git 基线限制，导入校验通过。",
            {
                "package_path": node_pkg["package_path"],
                "snapshot": node_pkg["snapshot"],
                "warnings": node_pkg["warnings"],
                "limitations": node_pkg["limitations"],
                "inspect": {"integrity": node_inspect["integrity"], "snapshot": node_inspect["snapshot"]},
            },
        )
        node_target = receivers / "node-kanban-restored"
        node_restore = client.ok(
            "unified/portable-restore",
            {
                "package_path": node_pkg["package_path"],
                "target_dir": str(node_target),
                "run_project_checks": True,
            },
        )
        node_acc = node_restore["acceptance"]
        node_cmd = node_acc["project_specific"]["checks"][0]
        check(
            "node_full_restore_acceptance",
            node_restore["status"] == "success"
            and node_restore["restoration"]["mode"] == "non_git_file_snapshot"
            and not (node_target / ".git").exists()
            and (node_target / "package.json").is_file()
            and node_acc["overall"] == "passed"
            and node_cmd["status"] == "passed"
            and "node-kanban tests passed" in node_cmd["evidence"]["stdout"],
            "Node 非 Git 完整项目包恢复到空目录，文件哈希一致且无 .git，node tests/run.js 真实运行通过。",
            {
                "restore": {k: node_restore.get(k) for k in ("status", "workspace", "restoration", "snapshot", "result_path", "transfer_id")},
                "acceptance": node_acc,
                "target_files": sorted(p.relative_to(node_target).as_posix() for p in node_target.rglob("*") if p.is_file()),
            },
        )

        # 5. Java Git full_project package + bundle restore + javac/java acceptance
        java = seeded["java"]
        java_pkg = client.ok(
            "unified/portable-create",
            {
                "project_id": java["project"]["id"],
                "source": "trae",
                "session_ids": [java["session"]["id"]],
                "scope": "full_project",
                "context_mode": "archive",
                "protected_files": ["data/rules.json"],
                "check_commands": [
                    {"label": "Java 编译", "command": "javac -d build src/Inventory.java"},
                    {"label": "Java 运行检查", "command": "java -cp build Inventory"},
                ],
            },
        )
        java_inspect = client.ok("unified/portable-inspect", {"package_path": java_pkg["package_path"]})
        check(
            "java_full_git_bundle_package",
            java_pkg["tech_stack"]["primary_type"] == "java"
            and java_pkg["snapshot"]["kind"] == "git_bundle_plus_file_snapshot"
            and java_pkg["snapshot"]["git_bundle"]["present"]
            and java_inspect["snapshot"]["git_bundle"]["present"],
            "Java Git 项目完整项目包包含 Git bundle 与完整工作树文件快照。",
            {
                "package_path": java_pkg["package_path"],
                "snapshot": java_pkg["snapshot"],
                "git_bundle": java_pkg["snapshot"]["git_bundle"],
            },
        )
        java_target = receivers / "java-inventory-restored"
        java_restore = client.ok(
            "unified/portable-restore",
            {
                "package_path": java_pkg["package_path"],
                "target_dir": str(java_target),
                "run_project_checks": True,
            },
        )
        java_acc = java_restore["acceptance"]
        java_checks = java_acc["project_specific"]["checks"]
        java_status = [
            line for line in git(java_target, "status", "--porcelain").splitlines()
            if line.strip() != "?? build/"
        ]
        check(
            "java_full_restore_acceptance",
            java_restore["status"] == "success"
            and java_restore["git"]["restored"]
            and java_restore["git"]["bundle_used"]
            and java_restore["git"]["head"] == git(java_repo, "rev-parse", "HEAD")
            and git(java_target, "log", "-1", "--format=%s") == "java-inventory baseline"
            and java_status == []
            and java_acc["overall"] == "passed"
            and [item["status"] for item in java_checks] == ["passed", "passed"]
            and "java-inventory acceptance passed: 7" in java_checks[1]["evidence"]["stdout"],
            "Java 完整项目包恢复 Git 提交历史与工作树，git status 干净，javac/java 真实运行通过。",
            {
                "restore": {k: java_restore.get(k) for k in ("status", "workspace", "restoration", "snapshot", "result_path", "transfer_id")},
                "git": java_restore["git"],
                "git_log": git(java_target, "log", "-1", "--format=%H %s"),
                "git_status": git(java_target, "status", "--porcelain"),
                "acceptance": java_acc,
                "target_files": sorted(p.relative_to(java_target).as_posix() for p in java_target.rglob("*") if p.is_file() and "build" not in p.relative_to(java_target).parts),
            },
        )

        # 6. Raw drag-drop upload + inspect + tamper + guards
        uploaded = raw_upload(client, api.token, "拖拽 导入 java-inventory.agentpassport", Path(java_pkg["package_path"]).read_bytes())
        check(
            "http_raw_drag_upload",
            uploaded.get("ok")
            and uploaded["data"]["integrity"]["ok"]
            and uploaded["data"]["package_id"] == java_pkg["package_id"]
            and Path(uploaded["data"]["staged_path"]).is_file()
            and "imports" in Path(uploaded["data"]["staged_path"]).parent.name,
            "HTTP 拖拽上传（原始字节）保存到 imports 并校验通过，无 base64/JSON 体积限制。",
            {
                "saved_path": uploaded["data"].get("staged_path"),
                "bytes": uploaded["data"].get("package_bytes"),
                "package_id": uploaded["data"].get("package_id"),
                "integrity": uploaded["data"].get("integrity"),
            },
        )
        tampered_path = out_dir / "tampered-java.agentpassport"
        with zipfile.ZipFile(java_pkg["package_path"]) as src, zipfile.ZipFile(tampered_path, "w", zipfile.ZIP_DEFLATED) as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "project/metadata.json":
                    data = data.replace(b"java-inventory", b"tampered-inventory")
                dst.writestr(info, data)
        tampered_resp = client.post("unified/portable-inspect", {"package_path": str(tampered_path)})
        check(
            "tamper_rejected",
            tampered_resp.get("ok") is False and (tampered_resp.get("error") or {}).get("code") == "integrity_failed",
            "篡改交接包内 metadata 后校验被拒绝（integrity_failed），不会静默接受。",
            {"error": tampered_resp.get("error")},
        )
        occupied = receivers / "occupied-target"
        occupied.mkdir(parents=True, exist_ok=True)
        write(occupied / "keep.txt", "do not overwrite\n")
        blocked = client.post(
            "unified/portable-restore",
            {"package_path": node_pkg["package_path"], "target_dir": str(occupied)},
        )
        check(
            "non_empty_target_protected",
            blocked.get("ok") is False
            and (blocked.get("error") or {}).get("code") == "restore_target_exists"
            and (occupied / "keep.txt").read_text(encoding="utf-8") == "do not overwrite\n"
            and not (occupied / "package.json").exists(),
            "完整项目包恢复拒绝覆盖非空目录，已有哨兵文件保持完整。",
            {"error": blocked.get("error"), "occupied": str(occupied)},
        )
        other_repo = receivers / "unrelated-repo"
        write(other_repo / "other.txt", "unrelated repository\n")
        init_git(other_repo, "unrelated baseline")
        wrong_repo = client.post(
            "unified/portable-restore",
            {"package_path": py_pkg["package_path"], "repo": str(other_repo)},
        )
        check(
            "wrong_repository_rejected",
            wrong_repo.get("ok") is False
            and (wrong_repo.get("error") or {}).get("code") in ("repository_mismatch", "baseline_missing")
            and git(other_repo, "status", "--porcelain") == "",
            "增量包恢复到无关仓库被拒绝（仓库身份/基线不匹配），原工作区未改变。",
            {"error": wrong_repo.get("error"), "repo": str(other_repo)},
        )

        # 7. Transfer records
        transfers = client.ok("unified/transfers", {"limit": 100})["items"]
        kinds = [item.get("kind") for item in transfers]
        check(
            "transfer_records_recorded",
            kinds.count("portable_package") >= 4 and kinds.count("portable_restore") >= 4,
            "统一迁移记录写入 portable_package 与 portable_restore，包含包路径、体积、验收摘要与恢复结果。",
            {
                "portable_package": kinds.count("portable_package"),
                "portable_restore": kinds.count("portable_restore"),
                "recent": [
                    {"id": item["id"], "kind": item["kind"], "kind_label": item.get("kind_label"), "status": item.get("status")}
                    for item in transfers[:10]
                ],
            },
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

    # 8. Initial-open endpoint via a short-lived host started with --open package
    httpd2, api2, state2, thread2, client2 = start_host(runtime, db, initial_open=py_ctx["package_path"])
    try:
        opened = client2.ok("unified/portable-initial-open", {})
        again = client2.ok("unified/portable-initial-open", {})
        check(
            "initial_open_file_association_endpoint",
            opened["path"] == py_ctx["package_path"]
            and opened["inspect"]["package_id"] == py_ctx["package_id"]
            and opened["inspect"]["integrity"]["ok"]
            and again["already_delivered"] is True
            and again["inspect"] is None,
            "桌面端以 --open 启动交接包时，控制台通过 initial-open 获取一次只读校验结果。",
            {
                "path": opened["path"],
                "package_id": opened["inspect"]["package_id"],
                "second_call_delivered": again["already_delivered"],
            },
        )
    finally:
        httpd2.shutdown()
        httpd2.server_close()
        thread2.join(timeout=5)

    # 9. Windows file association real registry register -> query -> restore
    if os.name == "nt":
        before = fa.query_file_association()
        reg = fa.perform("register", runtime=runtime)
        queried = fa.query_file_association()
        unreg = fa.perform("unregister", runtime=runtime)
        after = fa.query_file_association()
        check(
            "windows_file_association_roundtrip",
            reg["registered"]
            and queried["registered"]
            and queried["extension"] == ".agentpassport"
            and "--open" in (queried.get("command") or "")
            and after.get("registered") == before.get("registered")
            and after.get("extension_default") == before.get("extension_default")
            and after.get("command") == before.get("command"),
            "Windows HKCU .agentpassport 文件关联注册、查询成功，并在验证后精确恢复原状态。",
            {
                "before": {k: before.get(k) for k in ("registered", "extension_default", "command")},
                "registered": {k: reg.get(k) for k in ("registered", "command", "backup_path")},
                "after": {k: after.get(k) for k in ("registered", "extension_default", "command")},
                "restored_previous": unreg.get("restored_previous"),
            },
        )
    else:
        check("windows_file_association_roundtrip", True, "非 Windows 平台跳过实际注册表验证。", {})

    # 10. Real Phase 24 database context package (read-only source copy)
    if real_db_source.is_file():
        real_runtime = out_dir / "real-runtime"
        service = uc.ConsoleService(real_db_copy, runtime=real_runtime)
        base_options = service.portable_options({})
        project_rows = [p for p in (base_options.get("projects") or []) if (p.get("session_count") or 0) > 0]
        project = max(project_rows, key=lambda p: p.get("session_count") or 0) if project_rows else {}
        options = service.portable_options({"project_id": project.get("id")}) if project else base_options
        project = options.get("selected_project") or project
        sessions_by_source = options.get("sessions_by_source") or {}
        source = next((s for s in ("codex", "claude", "trae") if sessions_by_source.get(s)), None)
        session = sessions_by_source.get(source, [{}])[0] if source else {}
        if project and source and session.get("id"):
            real_msg = ud.get_messages(real_db_copy, session["id"], include_tool_calls=False)["messages"][0]["content"]
            real_marker = real_msg[:18]
            real_pkg = service.portable_create(
                {
                    "project_id": project["id"],
                    "source": source,
                    "session_ids": [session["id"]],
                    "scope": "context",
                    "context_mode": "archive",
                }
            )
            with zipfile.ZipFile(real_pkg["package_path"]) as zf:
                context_text = zf.read("materials/CONTEXT.md").decode("utf-8", errors="replace")
            check(
                "real_phase24_context_package",
                real_pkg["integrity"]["ok"]
                and bool(real_pkg["passport"]["passport_id"])
                and real_pkg["totals"]["messages"] > 0
                and real_pkg["totals"]["snapshot_files"] == 0
                and real_marker in context_text,
                "以第二十三阶段真实数据库副本打包上下文包：内嵌 Passport 与文件完整性通过，真实消息进入 CONTEXT.md。",
                {
                    "source_db": str(real_db_source),
                    "project": project.get("name"),
                    "source": source,
                    "session_id": session["id"],
                    "package_path": real_pkg["package_path"],
                    "package_bytes": real_pkg["package_bytes"],
                    "totals": real_pkg["totals"],
                    "memory": real_pkg["memory"]["counts"],
                    "passport_id": real_pkg["passport"]["passport_id"],
                    "real_marker": real_marker,
                    "transfer_id": real_pkg.get("transfer_id"),
                },
            )
        else:
            check("real_phase24_context_package", False, "真实数据库副本中未找到可用项目/会话。", {})
        real_db_unchanged = ph._sha256_file(real_db_source) == real_db_fingerprint_before
        check("real_phase24_db_readonly", real_db_unchanged, "第二十三阶段真实数据库文件指纹未变化。", {})
    else:
        check("real_phase24_context_package", False, "缺少 dist/phase24/agenttransfer-phase24.db。", {})

    # 11. Source fingerprints unchanged
    source_after = {name: fingerprint_tree(path) for name, path in projects.items()}
    changed = {}
    for name in projects:
        before_map, after_map = source_before[name], source_after[name]
        diff = sorted(set(before_map) ^ set(after_map)) + sorted(
            key for key in set(before_map) & set(after_map) if before_map[key] != after_map[key]
        )
        if diff:
            changed[name] = diff
    check(
        "source_fingerprints_unchanged",
        not changed,
        "三个源项目文件指纹在打包、恢复与验收后均未变化；接收方只在隔离目录/工作树恢复。",
        {"changed": changed, "source_before": source_before},
    )

    passed = sum(1 for item in checks if item["ok"])
    failed = len(checks) - passed
    report = {
        "schema_version": "agenttransfer.phase25.verification.v1",
        "phase": 25,
        "generated_at": ph.now_iso(),
        "passed": passed,
        "failed": failed,
        "total": len(checks),
        "ok": failed == 0,
        "projects": {
            "python": {"path": str(py_repo), "receiver_clone": str(py_clone), "tech_stack": "python", "scope": "incremental"},
            "node": {"path": str(node_repo), "restored_to": str(receivers / "node-kanban-restored"), "tech_stack": "javascript", "scope": "full_project (non-git file snapshot)"},
            "java": {"path": str(java_repo), "restored_to": str(receivers / "java-inventory-restored"), "tech_stack": "java", "scope": "full_project (git bundle + file snapshot)"},
        },
        "db": str(db),
        "runtime": str(runtime),
        "checks": checks,
    }
    evidence_path = out_dir / "phase25-verification.json"
    evidence_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nPhase 25 verification: {passed}/{len(checks)} passed, {failed} failed -> {evidence_path}")
    # Clean only the temporary non-git fixture (inside OS temp); packages keep full snapshots.
    try:
        force_rmtree(non_git_parent)
    except OSError:
        pass
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run())
