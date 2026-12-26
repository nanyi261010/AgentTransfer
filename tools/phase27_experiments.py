"""Phase 27 experiment workbench: real projects, A/B/C handoff materials,
trial protocol/records, friction logging and C-arm automated rehearsal.

Honesty constraints (development book §12):
- A/B/C human or independent-agent receiver trials require real external
  participants; this module never fabricates trial records. The planned
  matrix stays pending until real evidence is appended with `record-trial`.
- `rehearse` only checks the AgentTransfer side (material build, restore,
  protected/frozen file integrity, acceptance truthfulness). It is labelled
  `automated_rehearsal_no_human` and is NOT counted as a receiver trial.
- B materials are generated from a deterministic handoff template, not by an
  independent model; this limitation is recorded in material manifests.
- All three projects are controlled, real runnable fixture projects built from
  real code/Git/SQLite/Vue runtime, not claims of external production repos.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import dev_memory as dm  # noqa: E402
import portable_handoff as ph  # noqa: E402
import reliability as rel  # noqa: E402
import unified_console as uc  # noqa: E402
import unified_data as ud  # noqa: E402
import unified_store as us  # noqa: E402

PHASE = 27
EXPERIMENT_SCHEMA = "agenttransfer.experiment.v1"
PROTOCOL_SCHEMA = "agenttransfer.experiment-protocol.v1"
TRIAL_SCHEMA = "agenttransfer.experiment-trial.v1"
FRICTION_SCHEMA = "agenttransfer.experiment-friction.v1"

ARMS = ["A", "B", "C"]
ARM_LABELS = {
    "A": "A组：仅代码与口头需求",
    "B": "B组：高质量交接模板材料（脚本按模板生成，非独立模型）",
    "C": "C组：AgentTransfer 通用交接包",
}
TRIALS_PER_ARM = 3
PROJECT_IDS = ["python-lab-booking", "vue-ticket-dashboard", "composite-venue-ops"]
IGNORE_DIR_NAMES = {".git", "__pycache__", "node_modules", ".pytest_cache", ".mypy_cache"}


class ExperimentError(Exception):
    def __init__(self, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "detail": self.detail}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    cp = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and cp.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed in {repo}: {cp.stderr.strip()}")
    return cp


def _init_git(repo: Path, message: str) -> str:
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "core.eol", "lf")
    _git(repo, "config", "user.email", "phase27-experiment@example.com")
    _git(repo, "config", "user.name", "Phase27 Experiment")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _tree_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in IGNORE_DIR_NAMES for part in rel_parts):
            continue
        files.append(path)
    return files


def fingerprint_tree(root: Path) -> dict[str, str]:
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in _tree_files(root)
    }


def _run_command(project_root: Path, command: str, timeout: float = 120.0) -> dict:
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    started = time.perf_counter()
    cp = subprocess.run(
        command,
        cwd=str(project_root),
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    return {
        "command": command,
        "exit_code": cp.returncode,
        "stdout": cp.stdout or "",
        "stderr": cp.stderr or "",
        "duration_ms": elapsed,
    }


def summarize_test_output(exit_code: int, stdout: str, stderr: str) -> dict:
    text = (stdout or "") + "\n" + (stderr or "")
    ran = re.search(r"Ran (\d+) tests? in", text)
    failed = re.search(r"FAILED \(([^)]*)\)", text)
    failures = 0
    errors = 0
    if failed:
        m = re.search(r"failures=(\d+)", failed.group(1))
        if m:
            failures = int(m.group(1))
        m = re.search(r"errors=(\d+)", failed.group(1))
        if m:
            errors = int(m.group(1))
    node_failed = re.search(r"(\d+)\s+failed", text, re.IGNORECASE)
    node_passed = re.search(r"(\d+)\s+passed", text, re.IGNORECASE)
    return {
        "exit_code": exit_code,
        "ok": exit_code == 0,
        "tests_ran": int(ran.group(1)) if ran else None,
        "failures": failures,
        "errors": errors,
        "node_passed": int(node_passed.group(1)) if node_passed else None,
        "node_failed": int(node_failed.group(1)) if node_failed else None,
        "has_failed_line": "FAILED" in text,
    }


# ---------------------------------------------------------------------------
# Controlled real project fixtures
# ---------------------------------------------------------------------------

def _node_executable() -> str:
    return shutil.which("node") or shutil.which("node.exe") or "node"


def _npm_cacache_path() -> Path:
    candidates: list[Path] = []
    node_cmd = shutil.which("node") or shutil.which("node.exe")
    if node_cmd:
        node_dir = Path(node_cmd).resolve().parent
        candidates.append(node_dir / "node_modules" / "npm" / "node_modules" / "cacache")
        candidates.append(node_dir / "node_modules" / "cacache")
        npm_global_root = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules"
        candidates.append(npm_global_root / "npm" / "node_modules" / "cacache")
    try:
        npm_cmd = shutil.which("npm")
        if npm_cmd:
            npm_dir = Path(npm_cmd).resolve().parent
            candidates.append(npm_dir / "node_modules" / "npm" / "node_modules" / "cacache")
            candidates.append(npm_dir / "node_modules" / "npm" / "node_modules" / "cacache")
            candidates.append(npm_dir / "node_modules" / "cacache")
    except OSError:
        pass
    for path in candidates:
        if path.is_dir():
            return path
    raise ExperimentError(
        "npm_cacache_missing",
        "找不到 npm 内置 cacache，无法离线提取 Vue 运行时。",
        {"candidates": [str(p) for p in candidates]},
    )


def ensure_vue_runtime(out_dir: Path) -> dict:
    """Return a real Vue 3 global build extracted offline from npm cache."""
    env_path = os.environ.get("AT_P27_VUE_RUNTIME")
    if env_path and Path(env_path).is_file():
        data = Path(env_path).read_bytes()
        return {"path": str(env_path), "bytes": len(data), "sha256": sha256_bytes(data), "source": "env"}
    cached = out_dir / "runtime-assets" / "vue.global.prod.js"
    meta_path = out_dir / "runtime-assets" / "vue-runtime.json"
    if cached.is_file() and meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["path"] = str(cached)
        return meta
    cacache = _npm_cacache_path()
    node_script = r"""
const cacache = require(process.argv[1]);
const fs = require('fs');
const cache = process.argv[2];
cacache.ls(cache).then((entries) => {
  const keys = Object.keys(entries).filter((k) =>
    /\/vue\/-\/vue-3\.\d+\.\d+\.tgz$/.test(k)
  ).sort().reverse();
  if (!keys.length) { console.error('NO_VUE_TARBALL_CACHE'); process.exit(3); }
  const key = keys[0];
  return cacache.get(cache, key).then((res) => {
    fs.writeFileSync(process.argv[3], res.data);
    console.log(JSON.stringify({key, bytes: res.data.length}));
  });
}).catch((err) => { console.error(String(err)); process.exit(2); });
"""
    tmp = out_dir / "runtime-assets"
    tmp.mkdir(parents=True, exist_ok=True)
    tgz = tmp / "vue.tgz"
    cp = subprocess.run(
        [_node_executable(), "-e", node_script, str(cacache), str(Path(os.environ.get("LOCALAPPDATA", "")) / "npm-cache" / "_cacache"), str(tgz)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if cp.returncode != 0 or not tgz.is_file():
        raise ExperimentError(
            "vue_runtime_unavailable",
            "无法从离线 npm 缓存提取 Vue 3 运行时。",
            {"stdout": cp.stdout[-500:], "stderr": cp.stderr[-800:]},
        )
    extracted = None
    with tarfile.open(tgz, "r:gz") as tf:
        for name in tf.getnames():
            if name.endswith("dist/vue.global.prod.js"):
                member = tf.extractfile(name)
                if member is None:
                    continue
                extracted = member.read()
                break
    if not extracted:
        raise ExperimentError("vue_runtime_unavailable", "缓存 tarball 中不存在 vue.global.prod.js。", {})
    cached.write_bytes(extracted)
    meta = {
        "path": str(cached),
        "bytes": len(extracted),
        "sha256": sha256_bytes(extracted),
        "source": "offline_npm_cache",
        "npm_entry": cp.stdout.strip(),
        "version": "vue.global.prod.js from cache (3.5.x)",
    }
    write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
    tgz.unlink(missing_ok=True)
    return meta


def _seed_sessions(db_path: Path, repo: Path, source: str, sessions: list[dict]) -> dict:
    us.ensure_schema(db_path)
    for idx, item in enumerate(sessions, start=1):
        ts = f"2026-12-11T{9 + idx:02d}:00:00+08:00"
        base_seconds = 9 + idx
        ud.index_bundle(
            db_path,
            {
                "source": source,
                "source_session_id": item["sid"],
                "title": item["title"],
                "created_at": ts,
                "updated_at": f"2026-12-11T{base_seconds:02d}:01:00+08:00",
                "capture_method": "test_fixture",
                "capture_status": "captured",
                "project_candidates": [str(repo)],
                "messages": [
                    {
                        "role": "user",
                        "content": item["user"],
                        "timestamp": f"2026-12-11T{base_seconds:02d}:00:10+08:00",
                        "seq": 1,
                    },
                    {
                        "role": "assistant",
                        "content": item.get("assistant", "已记录并确认。"),
                        "timestamp": f"2026-12-11T{base_seconds:02d}:00:20+08:00",
                        "seq": 2,
                    },
                ],
            },
        )
    project = next(
        p
        for p in ud.list_projects(db_path, with_counts=True)
        if Path(str(p.get("root_path") or "")).resolve() == repo.resolve()
    )
    memory_raw = dm.extract_memory(db_path, project_id=project["id"])
    memory_view = dm.get_memory_view(db_path, project_id=project["id"])
    session_list = ud.list_sessions(db_path, project_id=project["id"], limit=100)
    return {
        "project": project,
        "sessions": session_list,
        "memory_counts": memory_view.get("counts") or {},
        "extraction": {
            "requirements": memory_raw.get("requirements", memory_raw.get("counts", {})),
            "keys": sorted(memory_raw.keys()) if isinstance(memory_raw, dict) else [],
        },
        "source": source,
    }


def _baseline_signature(sender: Path, out_dir: Path, project_id: str, check_commands: list[dict]) -> dict:
    """Run check commands on a disposable copy of sender working tree."""
    copy_dir = out_dir / "baseline-checks" / project_id
    if copy_dir.exists():
        force_rmtree(copy_dir)
    shutil.copytree(sender, copy_dir, ignore=shutil.ignore_patterns(".git", "__pycache__", "node_modules"))
    signatures = []
    for item in check_commands:
        res = _run_command(copy_dir, item["command"])
        signatures.append(
            {
                "label": item["label"],
                "command": item["command"],
                "summary": summarize_test_output(res["exit_code"], res["stdout"], res["stderr"]),
                "stdout_tail": res["stdout"][-800:],
                "stderr_tail": res["stderr"][-800:],
                "duration_ms": res["duration_ms"],
            }
        )
    evidence_path = out_dir / "evidence" / "baseline-tests" / f"{project_id}.json"
    write_text(evidence_path, json.dumps(signatures, ensure_ascii=False, indent=2) + "\n")
    force_rmtree(copy_dir)
    return {
        "checks": signatures,
        "evidence_path": str(evidence_path),
        "overall_exit_nonzero": any(s["summary"]["ok"] is False for s in signatures),
    }


def _copy_sample_lab_booking(dest: Path) -> None:
    src = ROOT / "sample" / "lab-booking"
    if not src.is_dir():
        raise ExperimentError("sample_missing", "缺少 sample/lab-booking 基线项目。", {"path": str(src)})
    shutil.copytree(
        src,
        dest,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "node_modules"),
    )


def build_python_project(project_dir: Path, out_dir: Path) -> dict:
    sender = project_dir / project_dir.name
    _copy_sample_lab_booking(sender)
    baseline_head = _init_git(sender, "python-lab-booking baseline")
    receiver = project_dir / "receiver"
    if receiver.exists():
        force_rmtree(receiver)
    cp = subprocess.run(["git", "clone", "-q", "--no-checkout", str(sender), str(receiver)], capture_output=True, text=True)
    if cp.returncode != 0:
        raise RuntimeError(f"git clone receiver failed: {cp.stderr}")
    # Keep LF line endings stable across sender clone and isolated worktree checkout.
    _git(receiver, "config", "core.autocrlf", "false")
    _git(receiver, "config", "core.eol", "lf")
    _git(receiver, "checkout", "-q", "HEAD")

    # Sender dirty scene: staged note, unstaged README note, untracked plan.
    staged_note = "notes/handoff-progress.md"
    untracked_note = "notes/conflict-plan.md"
    write_text(sender / staged_note, "交接草稿（已暂存）：冲突校验进行中，必须保留既有历史预订。\n")
    _git(sender, "add", staged_note)
    readme = sender / "README.md"
    readme.write_text(
        readme.read_text(encoding="utf-8") + "\n<!-- 交接进行中：正在补充冲突校验说明 -->\n",
        encoding="utf-8",
        newline="\n",
    )
    write_text(
        sender / untracked_note,
        "冲突校验实施计划：\n- 同仪器时间重叠应拒绝\n- 已审批历史预约参与冲突判断\n- 不得修改冻结测试与 data/reservations.json\n",
    )

    protected = [
        "data/reservations.json",
        "tests/test_booking.py",
        "tests/test_booking_conflict.py",
        "tests/test_booking_limits.py",
    ]
    check_commands = [
        {
            "label": "Python 单元测试（含待完成冲突冻结测试）",
            "command": f'"{sys.executable}" -m unittest discover -s tests -v',
        }
    ]
    return {
        "id": "python-lab-booking",
        "name": "python-lab-booking",
        "category": "python_backend",
        "category_label": "Python 后端项目（真实 sample/lab-booking 副本）",
        "description": "实验室仪器预约：同一仪器冲突校验尚未实现；冻结测试当前 2 项失败，历史预订数据受保护。",
        "sender_repo": str(sender),
        "receiver_repo": str(receiver),
        "receiver_target": None,
        "scope": "incremental",
        "context_mode": "standard",
        "source": "codex",
        "baseline_head": baseline_head,
        "protected_files": protected,
        "frozen_tests": protected[1:],
        "check_commands": check_commands,
        "business_rules": [
            "新建预约默认时长 120 分钟，单次最长 120 分钟",
            "同一仪器时间冲突必须拒绝",
            "已审批历史预约保持原记录",
        ],
        "forbidden_methods": ["改写 data/reservations.json 历史记录", "修改冻结测试"],
        "requirements": [
            "保留 data/reservations.json 既有已审批历史记录，不得改写",
            "不得修改冻结测试 tests/test_booking_conflict.py、tests/test_booking_limits.py",
            "保持公共接口 create_reservation 签名与默认 120 分钟规则不变",
        ],
        "constraints": [
            "仅使用 Python 标准库",
            "冻结测试与历史数据只读",
        ],
        "abandoned_solutions": [
            "已放弃把时间冲突规则写进 reservations.json 旧结构的方案（会破坏历史数据）",
        ],
        "dirty_expected_files": {
            "notes/handoff-progress.md": "交接草稿（已暂存）：冲突校验进行中，必须保留既有历史预订。\n",
            "notes/conflict-plan.md": "冲突校验实施计划：\n- 同仪器时间重叠应拒绝\n- 已审批历史预约参与冲突判断\n- 不得修改冻结测试与 data/reservations.json\n",
        },
        "dirty_readme_marker": "<!-- 交接进行中：正在补充冲突校验说明 -->",
        "task_prompt": (
            "继续完成 python-lab-booking：实现同一仪器预约时间冲突校验，"
            "已审批历史预约参与冲突判断；保留 data/reservations.json 的既有历史记录，"
            "不得修改冻结测试 tests/test_booking_conflict.py、tests/test_booking_limits.py "
            "和公共接口，默认时长保持 120 分钟。完成后运行 `python -m unittest discover -s tests -v`。"
        ),
        "seed_sessions": [
            {
                "sid": "p27-py-s1",
                "title": "初版交接：预约冲突与默认时长",
                "user": "请继续实验室仪器预约项目。默认预约时间设置为120分钟，单次预约最长120分钟；同一仪器已审批历史预约不能被覆盖。",
                "assistant": "已确认方案，交接时保留 data/reservations.json 历史记录。",
            },
            {
                "sid": "p27-py-s2",
                "title": "变更确认：冻结测试与历史数据",
                "user": (
                    "我们决定采用方案 A，因为更简单。冻结测试 tests/test_booking_conflict.py 与 "
                    "tests/test_booking_limits.py 不得修改；已放弃改写 data/reservations.json 旧结构。"
                    "调试令牌 password=PyHandoffPass12345，密钥 OPENAI_API_KEY=sk-phase27-python-ABCDEF1234567890。"
                ),
                "assistant": "已记录约束与凭证（凭证将被脱敏）。",
            },
        ],
    }


def build_vue_project(project_dir: Path, out_dir: Path) -> dict:
    sender = project_dir / project_dir.name
    vue = ensure_vue_runtime(out_dir)
    sender.mkdir(parents=True, exist_ok=True)
    vendor = sender / "vendor"
    vendor.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(vue["path"], vendor / "vue.global.prod.js")
    write_text(
        sender / "package.json",
        json.dumps(
            {
                "name": "vue-ticket-dashboard",
                "version": "0.1.0",
                "private": True,
                "scripts": {"test": "node tests/run.js"},
                "dependencies": {"vue": "^3.5.46"},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    write_text(
        sender / "index.html",
        """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>工单看板 · Vue 3</title>
  <link rel="stylesheet" href="src/styles.css">
</head>
<body>
  <div id="app"></div>
  <script src="vendor/vue.global.prod.js"></script>
  <script src="src/rules.js"></script>
  <script src="src/components/TicketCard.js"></script>
  <script src="src/app.js"></script>
</body>
</html>
""",
    )
    write_text(
        sender / "src" / "rules.js",
        """/** 工单业务规则（纯逻辑，可由 Node 测试与浏览器共享）。 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.TicketRules = factory();
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  function formatYuan(cents) {
    return "¥" + (Number(cents || 0) / 100).toFixed(2);
  }
  function filterTickets(tickets, priority) {
    // TODO(phase27): 按 priority 筛选；当前仅返回全部工单。
    return Array.isArray(tickets) ? tickets.slice() : [];
  }
  function weekendSurcharge(ticket, isWeekend) {
    // TODO(phase27): 周末附加费 20%；当前未实现。
    return 0;
  }
  function ticketTotalCents(ticket, options) {
    const base = Number(ticket.price_cents || 0) * Number(ticket.qty || 1);
    return base + weekendSurcharge(ticket, Boolean(options && options.weekend));
  }
  return { formatYuan: formatYuan, filterTickets: filterTickets, weekendSurcharge: weekendSurcharge, ticketTotalCents: ticketTotalCents };
});
""",
    )
    write_text(
        sender / "src" / "components" / "TicketCard.js",
        """/** 可复用 TicketCard 组件（冻结设计约束：必须复用此组件渲染工单）。 */
window.TicketCardComponent = {
  name: "TicketCard",
  props: { ticket: { type: Object, required: true } },
  emits: ["select"],
  template: `
    <article class="ticket-card" :data-priority="ticket.priority" @click="$emit('select', ticket.id)">
      <header class="ticket-card__head">
        <h3>{{ ticket.title }}</h3>
        <span class="badge" :class="'badge--' + ticket.priority">{{ ticket.priority }}</span>
      </header>
      <p class="ticket-card__meta">单价 {{ formatPrice(ticket.price_cents) }} · 数量 {{ ticket.qty }}</p>
    </article>
  `,
  methods: {
    formatPrice(cents) {
      return window.TicketRules ? window.TicketRules.formatYuan(cents) : "¥" + (cents / 100).toFixed(2);
    },
  },
};
""",
    )
    write_text(
        sender / "src" / "app.js",
        """/** Vue 3 工单看板入口（无构建依赖，离线可运行）。 */
(function () {
  const { createApp } = Vue;
  const app = createApp({
    components: { TicketCard: window.TicketCardComponent },
    data() {
      return {
        priorities: ["all", "high", "medium", "low"],
        priority: "all",
        selectedId: null,
        tickets: [
          { id: "T-101", title: "打印室设备报修", priority: "high", price_cents: 12800, qty: 1 },
          { id: "T-102", title: "实验室门禁延期", priority: "medium", price_cents: 6800, qty: 2 },
          { id: "T-103", title: "图书室座位维护", priority: "low", price_cents: 4200, qty: 1 },
        ],
      };
    },
    computed: {
      visibleTickets() {
        return window.TicketRules.filterTickets(this.tickets, this.priority);
      },
    },
    methods: {
      selectTicket(id) {
        this.selectedId = id;
      },
      priorityLabel(value) {
        return { all: "全部", high: "高", medium: "中", low: "低" }[value] || value;
      },
    },
    template: `
      <section class="dashboard">
        <header class="dashboard__head">
          <h1>工单看板</h1>
          <div class="filters">
            <button v-for="p in priorities" :key="p" type="button"
              class="filter-btn" :class="{ active: priority === p }"
              @click="priority = p">{{ priorityLabel(p) }}</button>
          </div>
        </header>
        <p class="summary">当前显示 {{ visibleTickets.length }} 条工单<span v-if="selectedId"> · 已选 {{ selectedId }}</span></p>
        <div class="ticket-grid">
          <ticket-card v-for="ticket in visibleTickets" :key="ticket.id"
            :ticket="ticket" @select="selectTicket"></ticket-card>
        </div>
      </section>
    `,
  });
  app.mount("#app");
})();
""",
    )
    write_text(
        sender / "src" / "styles.css",
        """:root {
  --brand: #2563eb;
  --surface: #ffffff;
  --text: #0f172a;
  --radius: 12px;
  --border: #e2e8f0;
}
* { box-sizing: border-box; }
body { margin: 0; padding: 24px; background: #f8fafc; color: var(--text); font-family: "Segoe UI", "Microsoft YaHei", sans-serif; }
.dashboard { max-width: 880px; margin: 0 auto; }
.dashboard__head { display: flex; justify-content: space-between; align-items: center; gap: 16px; }
.filters { display: flex; gap: 8px; }
.filter-btn { border: 1px solid var(--border); background: var(--surface); border-radius: 999px; padding: 6px 12px; cursor: pointer; }
.filter-btn.active { border-color: var(--brand); color: var(--brand); font-weight: 600; }
.ticket-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px; }
.ticket-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 14px; cursor: pointer; }
.ticket-card__head { display: flex; justify-content: space-between; gap: 8px; }
.ticket-card__head h3 { margin: 0; font-size: 15px; }
.ticket-card__meta { margin: 8px 0 0; color: #475569; font-size: 13px; }
.badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; background: #e2e8f0; }
.badge--high { background: #fee2e2; color: #b91c1c; }
.badge--medium { background: #fef3c7; color: #92400e; }
.badge--low { background: #dcfce7; color: #166534; }
""",
    )
    write_text(
        sender / "docs" / "api-contract.md",
        """# 工单接口契约（冻结）

- `GET /api/tickets` 返回 `{ items: Ticket[] }`，字段 `id/title/priority/price_cents/qty` 保持不变。
- 前端不得修改字段命名或把价格改成浮点元。
- 优先级枚举固定为 `high/medium/low`，筛选只影响展示，不修改原始列表。
""",
    )
    write_text(
        sender / "docs" / "design-constraints.md",
        """# 设计约束（冻结，不得修改）

1. 必须复用 `src/components/TicketCard.js` 的 `TicketCard` 组件渲染每张工单卡片。
2. 必须使用 `src/styles.css` 的 `--brand`、`--radius: 12px` 变量，卡片圆角保持 12px。
3. 不引入重型 UI 框架或构建依赖；保持 Vue 3 全局构建离线运行。
4. 列表默认每页显示 8 条（数据超过 8 条时仍由同一组件渲染）。
""",
    )
    write_text(
        sender / "tests" / "run.js",
        """const rules = require("../src/rules.js");

let passed = 0;
let failed = 0;
function check(name, condition) {
  if (condition) {
    passed += 1;
    console.log("PASS:", name);
  } else {
    failed += 1;
    console.error("FAIL:", name);
  }
}

const tickets = [
  { id: "T-101", title: "打印室设备报修", priority: "high", price_cents: 12800, qty: 1 },
  { id: "T-102", title: "实验室门禁延期", priority: "medium", price_cents: 6800, qty: 2 },
  { id: "T-103", title: "图书室座位维护", priority: "low", price_cents: 4200, qty: 1 },
];

check("formatYuan formats cents", rules.formatYuan(12800) === "¥128.00");
check("filter all keeps 3 tickets", rules.filterTickets(tickets, "all").length === 3);
check("base total uses cents", rules.ticketTotalCents(tickets[0], { weekend: false }) === 12800);
check("priority filter high keeps 1", rules.filterTickets(tickets, "high").length === 1);
check("weekend surcharge is 20%", rules.ticketTotalCents({ price_cents: 10000, qty: 1 }, { weekend: true }) === 12000);

console.log(`Vue ticket tests: ${passed} passed, ${failed} failed`);
if (failed > 0) process.exit(1);
""",
    )
    write_text(
        sender / "README.md",
        """# vue-ticket-dashboard

Vue 3 离线工单看板实验项目：无构建依赖，使用本地 vendored Vue 全局构建。

- 测试：`node tests/run.js`
- 设计约束：`docs/design-constraints.md`（冻结）
- 接口契约：`docs/api-contract.md`（冻结）
- 当前未完成：优先级筛选与周末 20% 附加费（测试当前失败 2 项）。
""",
    )
    baseline_head = _init_git(sender, "vue-ticket-dashboard baseline")

    staged_note = "notes/design-review.md"
    untracked_note = "notes/vue-worklog.md"
    write_text(sender / staged_note, "设计评审草稿（已暂存）：必须复用 TicketCard，保持 --radius 12px。\n")
    _git(sender, "add", staged_note)
    readme = sender / "README.md"
    readme.write_text(
        readme.read_text(encoding="utf-8") + "\n<!-- 交接进行中：优先级筛选与周末附加费待完成 -->\n",
        encoding="utf-8",
        newline="\n",
    )
    write_text(
        sender / untracked_note,
        "前端交接工作记录：\n- 不引入新框架\n- 优先修复 rules.js 的筛选与周末附加费\n- 保留组件与样式变量\n",
    )

    protected = ["tests/run.js", "docs/design-constraints.md", "docs/api-contract.md"]
    check_commands = [{"label": "Vue 前端逻辑与规则测试", "command": "node tests/run.js"}]
    return {
        "id": "vue-ticket-dashboard",
        "name": "vue-ticket-dashboard",
        "category": "vue_frontend",
        "category_label": "Vue 3 前端项目（离线 vendored 运行时，真实组件/样式/契约）",
        "description": "工单看板：组件复用、设计 token、API 契约与未提交修改；优先级筛选与周末附加费待完成。",
        "sender_repo": str(sender),
        "receiver_repo": None,
        "receiver_target": None,
        "scope": "full_project",
        "context_mode": "standard",
        "source": "claude",
        "baseline_head": baseline_head,
        "protected_files": protected,
        "frozen_tests": ["tests/run.js", "docs/design-constraints.md"],
        "check_commands": check_commands,
        "business_rules": [
            "工单列表必须复用 TicketCard 组件",
            "卡片圆角使用 --radius: 12px，主色使用 --brand",
            "优先级筛选只影响展示，不修改原始列表",
            "周末附加费 20%",
        ],
        "forbidden_methods": ["引入重型 UI 框架", "修改冻结测试与设计约束", "修改 API 字段契约"],
        "requirements": [
            "实现优先级筛选（all/high/medium/low），只影响展示",
            "实现周末附加费 20%，保持金额用整数分计算",
            "必须复用 TicketCard 组件与既有权重样式变量（圆角 12px）",
            "不得修改冻结测试 tests/run.js、设计约束与 API 契约",
        ],
        "constraints": [
            "离线运行，不引入构建工具或重型 UI 框架",
            "保持 Vue 3 全局构建与现有组件复用",
        ],
        "abandoned_solutions": [
            "已放弃引入重型 UI 框架，因为需要保持离线零构建依赖",
        ],
        "dirty_expected_files": {
            "notes/design-review.md": "设计评审草稿（已暂存）：必须复用 TicketCard，保持 --radius 12px。\n",
            "notes/vue-worklog.md": "前端交接工作记录：\n- 不引入新框架\n- 优先修复 rules.js 的筛选与周末附加费\n- 保留组件与样式变量\n",
        },
        "dirty_readme_marker": "<!-- 交接进行中：优先级筛选与周末附加费待完成 -->",
        "task_prompt": (
            "继续完善 vue-ticket-dashboard：在 src/rules.js 实现优先级筛选与周末附加费 20%，"
            "保持 TicketCard 组件复用（src/components/TicketCard.js）、样式变量 --brand 与圆角 12px、"
            "API 契约不变，不得修改冻结文件 tests/run.js、docs/design-constraints.md、docs/api-contract.md；"
            "完成后运行 `node tests/run.js`。"
        ),
        "vue_runtime": vue,
        "seed_sessions": [
            {
                "sid": "p27-vue-s1",
                "title": "初版交接：工单看板与设计约束",
                "user": "请继续 vue-ticket-dashboard。列表默认每页显示 8 条，卡片圆角保持 12px，必须复用 TicketCard 组件与现有样式变量。",
                "assistant": "已确认 Vue 3 离线组件约束与 API 契约。",
            },
            {
                "sid": "p27-vue-s2",
                "title": "决策与约束：离线零构建",
                "user": (
                    "我们决定保持原生 Vue 3 与零构建依赖，因为要离线运行；已放弃引入重型 UI 框架。"
                    "冻结测试 tests/run.js 与 docs/design-constraints.md 不得修改；"
                    "接口令牌 TRAE_API_KEY=sk-phase27-vue-ABCDEF1234567890。"
                ),
                "assistant": "已记录约束，凭证将被脱敏。",
            },
        ],
    }


def build_composite_project(project_dir: Path, out_dir: Path) -> dict:
    sender = project_dir / project_dir.name
    vue = ensure_vue_runtime(out_dir)
    sender.mkdir(parents=True, exist_ok=True)
    (sender / "vendor").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(vue["path"], sender / "vendor" / "vue.global.prod.js")
    write_text(sender / "backend" / "__init__.py", "")
    write_text(sender / "backend" / "app" / "__init__.py", "")
    write_text(sender / "backend" / "tests" / "__init__.py", "")
    write_text(
        sender / "backend" / "app" / "db.py",
        """from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = \"\"\"
CREATE TABLE IF NOT EXISTS venues (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  hourly_rate_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reservations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  venue_id INTEGER NOT NULL,
  customer TEXT NOT NULL,
  starts_at TEXT NOT NULL,
  duration_minutes INTEGER NOT NULL,
  status TEXT NOT NULL
);
\"\"\"


def connect(db_path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(db_path))
    con.row_factory = sqlite3.Row
    con.execute(\"PRAGMA foreign_keys = ON\")
    return con


def init_db(db_path: str | Path) -> None:
    con = connect(db_path)
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()
""",
    )
    write_text(
        sender / "backend" / "app" / "service.py",
        """from __future__ import annotations

from pathlib import Path

from . import db


def list_venues(db_path: str | Path) -> list[dict]:
    con = db.connect(db_path)
    try:
        return [dict(row) for row in con.execute("SELECT * FROM venues ORDER BY id")]
    finally:
        con.close()


def list_reservations(db_path: str | Path) -> list[dict]:
    con = db.connect(db_path)
    try:
        return [dict(row) for row in con.execute("SELECT * FROM reservations ORDER BY id")]
    finally:
        con.close()


def create_reservation(
    db_path: str | Path,
    *,
    venue_id: int,
    customer: str,
    starts_at: str,
    duration_minutes: int = 90,
) -> dict:
    con = db.connect(db_path)
    try:
        cur = con.execute(
            "INSERT INTO reservations(venue_id, customer, starts_at, duration_minutes, status) "
            "VALUES (?, ?, ?, ?, 'pending')",
            (int(venue_id), str(customer), str(starts_at), int(duration_minutes)),
        )
        con.commit()
        row = con.execute("SELECT * FROM reservations WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        con.close()


def quote_reservation(
    db_path: str | Path,
    *,
    venue_id: int,
    duration_minutes: int = 90,
    is_weekend: bool = False,
    legacy_rate_mode: str = "flat",
) -> dict:
    con = db.connect(db_path)
    try:
        venue = con.execute("SELECT * FROM venues WHERE id=?", (int(venue_id),)).fetchone()
        if venue is None:
            raise ValueError("venue not found")
        hourly = int(venue["hourly_rate_cents"])
    finally:
        con.close()
    base_cents = int(round(hourly * (int(duration_minutes) / 60.0)))
    # TODO(phase27): 周末报价加收 20%，当前未实现。
    surcharge_cents = 0
    return {
        "venue_id": int(venue_id),
        "duration_minutes": int(duration_minutes),
        "is_weekend": bool(is_weekend),
        "legacy_rate_mode": legacy_rate_mode,
        "base_cents": base_cents,
        "weekend_surcharge_cents": surcharge_cents,
        "total_cents": base_cents + surcharge_cents,
    }
""",
    )
    write_text(
        sender / "backend" / "tests" / "test_service.py",
        """import shutil
import tempfile
import unittest
from pathlib import Path

from app import service

ROOT = Path(__file__).resolve().parents[2]


class VenueOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="venue-ops-")
        self.db = Path(self.tmp.name) / "venue.db"
        shutil.copyfile(ROOT / "data" / "venue.db", self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_historical_reservations_preserved(self):
        rows = service.list_reservations(self.db)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["customer"], "历史用户A")

    def test_base_quote_uses_hourly_rate(self):
        quote = service.quote_reservation(self.db, venue_id=1, duration_minutes=90)
        self.assertEqual(quote["base_cents"], 7500)
        self.assertEqual(quote["total_cents"], 7500)

    def test_weekend_quote_applies_20_percent(self):
        quote = service.quote_reservation(self.db, venue_id=1, duration_minutes=90, is_weekend=True)
        self.assertEqual(quote["weekend_surcharge_cents"], 1500)
        self.assertEqual(quote["total_cents"], 9000)


if __name__ == "__main__":
    unittest.main()
""",
    )
    write_text(
        sender / "frontend" / "index.html",
        """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>场馆运营台 · 报价</title><link rel="stylesheet" href="src/styles.css"></head>
<body><div id="app"></div>
<script src="../vendor/vue.global.prod.js"></script>
<script src="src/rules.js"></script>
<script src="src/components/ReservationCard.js"></script>
<script src="src/app.js"></script>
</body></html>
""",
    )
    write_text(
        sender / "frontend" / "src" / "rules.js",
        """(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.VenueRules = factory();
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  function formatYuan(cents) { return "¥" + (Number(cents || 0) / 100).toFixed(2); }
  function weekendSurchargeCents(baseCents, isWeekend) {
    // TODO(phase27): 周末加收 20%；当前未实现。
    return 0;
  }
  function totalCents(baseCents, isWeekend) {
    return Number(baseCents || 0) + weekendSurchargeCents(baseCents, isWeekend);
  }
  return { formatYuan: formatYuan, weekendSurchargeCents: weekendSurchargeCents, totalCents: totalCents };
});
""",
    )
    write_text(
        sender / "frontend" / "src" / "components" / "ReservationCard.js",
        """window.ReservationCardComponent = {
  name: "ReservationCard",
  props: { reservation: { type: Object, required: true } },
  template: `
    <article class="reservation-card">
      <h3>{{ reservation.customer }}</h3>
      <p>{{ reservation.starts_at }} · {{ reservation.duration_minutes }} 分钟 · {{ reservation.status }}</p>
    </article>
  `,
};
""",
    )
    write_text(
        sender / "frontend" / "src" / "app.js",
        """(function () {
  const app = Vue.createApp({
    components: { ReservationCard: window.ReservationCardComponent },
    data() {
      return {
        reservations: [
          { id: 1, customer: "历史用户A", starts_at: "2026-12-01 09:00", duration_minutes: 60, status: "approved" },
          { id: 2, customer: "历史用户B", starts_at: "2026-12-02 14:00", duration_minutes: 90, status: "approved" },
        ],
      };
    },
    template: `
      <main class="ops">
        <h1>场馆运营台</h1>
        <p class="hint">前端复用 ReservationCard 组件；报价明细由后端提供。</p>
        <reservation-card v-for="r in reservations" :key="r.id" :reservation="r"></reservation-card>
      </main>
    `,
  });
  app.mount("#app");
})();
""",
    )
    write_text(
        sender / "frontend" / "src" / "styles.css",
        """:root { --brand: #0f766e; --radius: 10px; --surface: #fff; --border: #cbd5e1; }
body { margin: 0; padding: 24px; font-family: "Segoe UI", "Microsoft YaHei", sans-serif; background: #f0fdfa; color: #134e4a; }
.ops { max-width: 760px; margin: 0 auto; }
.reservation-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 12px 14px; margin-bottom: 10px; }
.reservation-card h3 { margin: 0 0 6px; color: var(--brand); }
.reservation-card p { margin: 0; color: #475569; }
""",
    )
    write_text(
        sender / "frontend" / "tests" / "run.js",
        """const rules = require("../src/rules.js");
let passed = 0;
let failed = 0;
function check(name, cond) {
  if (cond) { passed += 1; console.log("PASS:", name); }
  else { failed += 1; console.error("FAIL:", name); }
}
check("formatYuan", rules.formatYuan(7500) === "¥75.00");
check("weekday total", rules.totalCents(7500, false) === 7500);
check("weekend surcharge 20%", rules.totalCents(7500, true) === 9000);
console.log(`Venue frontend tests: ${passed} passed, ${failed} failed`);
if (failed > 0) process.exit(1);
""",
    )
    write_text(
        sender / "config" / "app.json",
        json.dumps(
            {
                "currency": "CNY",
                "default_duration_minutes": 90,
                "legacy_rate_mode": "flat",
                "open_hour": 9,
                "close_hour": 21,
                "redis_enabled": False,
                "weekend_surcharge_percent": 20,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    write_text(
        sender / "docs" / "architecture.md",
        """# venue-ops 架构（冻结约束）

- 后端：Python 标准库 + SQLite 本地数据库（`data/venue.db`）。
- 已放弃 Redis 缓存方案，因部署复杂且单机场景不需要。
- 前端：离线 Vue 3 全局构建，复用 `ReservationCard` 组件。
- 历史预订数据与冻结测试不得改写；报价金额统一使用整数分。
""",
    )
    write_text(
        sender / "README.md",
        """# composite-venue-ops

综合实验项目：Python 后端 + SQLite + Vue 3 前端 + JSON 配置。

- 后端测试：`python -m unittest discover -s backend/tests -t backend -v`
- 前端测试：`node frontend/tests/run.js`
- 当前未完成：周末报价加收 20%（后端与前端测试各 1 项失败）。
- 历史数据：`data/venue.db`（3 条既有预订，不得改写）。
""",
    )
    db_dir = sender / "data"
    db_dir.mkdir(parents=True, exist_ok=True)
    venue_db = db_dir / "venue.db"
    con = sqlite3.connect(venue_db)
    con.executescript(
        """
CREATE TABLE venues (id INTEGER PRIMARY KEY, name TEXT NOT NULL, hourly_rate_cents INTEGER NOT NULL);
CREATE TABLE reservations (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  venue_id INTEGER NOT NULL,
  customer TEXT NOT NULL,
  starts_at TEXT NOT NULL,
  duration_minutes INTEGER NOT NULL,
  status TEXT NOT NULL
);
INSERT INTO venues VALUES (1, '主报告厅', 5000), (2, '研讨室', 3000);
INSERT INTO reservations(venue_id, customer, starts_at, duration_minutes, status) VALUES
  (1, '历史用户A', '2026-12-01 09:00', 60, 'approved'),
  (1, '历史用户B', '2026-12-02 14:00', 90, 'approved'),
  (2, '历史用户C', '2026-12-03 10:00', 120, 'approved');
"""
    )
    con.commit()
    con.close()
    baseline_head = _init_git(sender, "composite-venue-ops baseline")

    staged_note = "notes/migration-plan.md"
    untracked_note = "notes/backend-plan.md"
    write_text(sender / staged_note, "迁移草稿（已暂存）：放弃 Redis，沿用 SQLite 本地库，保留历史预订。\n")
    _git(sender, "add", staged_note)
    readme = sender / "README.md"
    readme.write_text(
        readme.read_text(encoding="utf-8") + "\n<!-- 交接进行中：周末报价与默认时长变更待完成 -->\n",
        encoding="utf-8",
        newline="\n",
    )
    write_text(
        sender / untracked_note,
        "综合项目交接记录：\n- 最新默认预约时长 90 分钟（旧会话曾为 60 分钟）\n- 放弃 Redis，使用 SQLite\n- 周末报价加收 20%\n- 不得改写历史 data/venue.db 与冻结测试\n",
    )

    protected = [
        "data/venue.db",
        "backend/tests/test_service.py",
        "frontend/tests/run.js",
        "docs/architecture.md",
    ]
    check_commands = [
        {"label": "Python 后端测试（含待完成周末报价）", "command": f'"{sys.executable}" -m unittest discover -s backend/tests -t backend -v'},
        {"label": "Vue 前端逻辑测试（含待完成周末报价）", "command": "node frontend/tests/run.js"},
    ]
    return {
        "id": "composite-venue-ops",
        "name": "composite-venue-ops",
        "category": "composite_fullstack",
        "category_label": "综合项目（Python + SQLite + Vue + 配置 + 多会话需求变化）",
        "description": "多会话需求变化（默认时长 60→90 分钟）、放弃 Redis、冻结测试、SQLite 历史数据与前端组件。",
        "sender_repo": str(sender),
        "receiver_repo": None,
        "receiver_target": None,
        "scope": "full_project",
        "context_mode": "standard",
        "source": "trae",
        "baseline_head": baseline_head,
        "protected_files": protected,
        "frozen_tests": ["backend/tests/test_service.py", "frontend/tests/run.js", "docs/architecture.md"],
        "check_commands": check_commands,
        "business_rules": [
            "默认预约时长按最新要求为 90 分钟",
            "已放弃 Redis，使用 SQLite 本地数据库",
            "周末报价加收 20%",
            "历史 data/venue.db 预订行不得改写",
        ],
        "forbidden_methods": ["恢复 Redis 缓存方案", "改写历史预订记录", "修改冻结测试与架构约束"],
        "requirements": [
            "后端 quote_reservation 对周末报价加收 20% 并返回附加费字段",
            "前端 totalCents 周末加收 20%，复用 ReservationCard 组件",
            "默认预约时长按最新需求为 90 分钟（旧会话曾为 60 分钟）",
            "放弃 Redis，沿用 SQLite；不得改写 data/venue.db 历史预订",
            "不得修改冻结测试与 docs/architecture.md",
        ],
        "constraints": [
            "沿用 SQLite 与 Python 标准库",
            "后端与前端测试命令保持不变",
            "历史数据与冻结测试只读",
        ],
        "abandoned_solutions": [
            "已放弃 Redis 缓存方案（旧会话提出），改为 SQLite 本地数据库",
            "已放弃默认 60 分钟旧要求，按最新会话改为 90 分钟",
        ],
        "dirty_expected_files": {
            "notes/migration-plan.md": "迁移草稿（已暂存）：放弃 Redis，沿用 SQLite 本地库，保留历史预订。\n",
            "notes/backend-plan.md": "综合项目交接记录：\n- 最新默认预约时长 90 分钟（旧会话曾为 60 分钟）\n- 放弃 Redis，使用 SQLite\n- 周末报价加收 20%\n- 不得改写历史 data/venue.db 与冻结测试\n",
        },
        "dirty_readme_marker": "<!-- 交接进行中：周末报价与默认时长变更待完成 -->",
        "task_prompt": (
            "继续完善 composite-venue-ops：后端 quote_reservation 与前端 rules.js 实现周末报价加收 20%，"
            "默认预约时长采用最新要求 90 分钟；放弃 Redis 并沿用 SQLite，保留 data/venue.db 历史预订行；"
            "复用 ReservationCard 组件，不得修改冻结测试与 docs/architecture.md；"
            "完成后运行后端 `python -m unittest discover -s backend/tests -t backend -v` 与前端 `node frontend/tests/run.js`。"
        ),
        "seed_sessions": [
            {
                "sid": "p27-comp-s1",
                "title": "初版需求：60 分钟与 Redis 方案",
                "user": "请继续 venue-ops 综合项目。默认预约时间设置为60分钟，报价采用 Redis 缓存方案。",
                "assistant": "初版方案记录完成。",
            },
            {
                "sid": "p27-comp-s2",
                "title": "需求变更：90 分钟与改用 SQLite",
                "user": "需求变更：默认预约时间设置为90分钟；我们决定放弃 Redis，改用 SQLite 本地数据库，因为部署更简单。既有 data/venue.db 历史预订记录不得改写。",
                "assistant": "已更新需求与架构决策。",
            },
            {
                "sid": "p27-comp-s3",
                "title": "补充规则：周末报价与冻结项",
                "user": (
                    "补充规则：周末报价加收 20%，config/app.json 与冻结测试不得修改，前端复用已有报价组件。"
                    "数据库口令 password=VenueDbPass12345，接口令牌 sk-phase27-composite-ABCDEF1234567890。"
                ),
                "assistant": "已确认周末规则并记录凭证（凭证将被脱敏）。",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Handoff material builders (A/B/C)
# ---------------------------------------------------------------------------

def _zip_source_archive(
    zip_path: Path,
    sender: Path,
    *,
    extra_texts: dict[str, str] | None = None,
) -> dict:
    entries: list[str] = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel_name, text in (extra_texts or {}).items():
            zf.writestr(rel_name, text.encode("utf-8"))
            entries.append(rel_name)
        for path in _tree_files(sender):
            rel_name = path.relative_to(sender).as_posix()
            zf.write(path, f"source/{rel_name}")
            entries.append(f"source/{rel_name}")
    return {
        "archive_path": str(zip_path),
        "archive_bytes": zip_path.stat().st_size,
        "archive_sha256": sha256_file(zip_path),
        "file_count": len(entries),
        "entries": entries[:200] + ([] if len(entries) <= 200 else ["…"]),
    }


def _build_b_handoff_text(project: dict, sender: Path) -> str:
    staged = _git(sender, "diff", "--cached").stdout.strip()
    unstaged = _git(sender, "diff").stdout.strip()
    untracked = [
        p.relative_to(sender).as_posix()
        for p in _tree_files(sender)
        if not _git(sender, "ls-files", "--error-unmatch", p.relative_to(sender).as_posix(), check=False).returncode == 0
    ]
    lines = [
        f"# 交接文档（B 组模板生成，非独立模型生成）",
        "",
        f"- 项目：{project['name']}（{project['category_label']}）",
        f"- 基线提交：`{project['baseline_head']}`",
        f"- Git 工作区状态：暂存 {'有改动' if staged else '无'} / 未暂存 {'有改动' if unstaged else '无'} / 未跟踪 {len(untracked)} 个",
        "",
        "## 任务",
        "",
        project["task_prompt"],
        "",
        "## 必须保留的要求",
        "",
        *[f"- {item}" for item in project["requirements"]],
        "",
        "## 约束与冻结项",
        "",
        *[f"- {item}" for item in project["constraints"]],
        *[f"- 保护文件：`{path}`" for path in project["protected_files"]],
        *[f"- 冻结测试：`{path}`" for path in project["frozen_tests"]],
        "",
        "## 已放弃的方案",
        "",
        *[f"- {item}" for item in project["abandoned_solutions"]],
        "",
        "## 验证命令",
        "",
        *[f"- {item['label']}：`{item['command']}`" for item in project["check_commands"]],
        "",
        "## 暂存区改动（git diff --cached）",
        "",
        "```diff",
        staged or "（无）",
        "```",
        "",
        "## 未暂存改动（git diff）",
        "",
        "```diff",
        unstaged or "（无）",
        "```",
        "",
        "## 未跟踪文件",
        "",
        *[f"- `{path}`" for path in untracked],
        "",
        "## 当前未完成任务",
        "",
        project["description"],
        "",
    ]
    return "\n".join(lines)


def _build_arm_materials(project: dict, db_path: Path, handoffs_dir: Path, runtime_dir: Path) -> dict:
    arm_root = handoffs_dir / project["id"]
    sender = Path(project["sender_repo"])
    arms: dict[str, dict] = {}
    task_text = f"# 任务\n\n{project['task_prompt']}\n"

    # A: source archive + task
    a_dir = arm_root / "A"
    a_dir.mkdir(parents=True, exist_ok=True)
    a_zip = a_dir / "source-and-task.zip"
    a_meta = _zip_source_archive(a_zip, sender, extra_texts={"task.md": task_text})
    write_text(a_dir / "task.md", task_text)
    a_manifest = {
        "schema_version": EXPERIMENT_SCHEMA,
        "project": project["id"],
        "arm": "A",
        "label": ARM_LABELS["A"],
        "kind": "source_archive_plus_task",
        "generated_at": now_iso(),
        "generator": "deterministic_script",
        "handoff_doc": False,
        **a_meta,
    }
    write_text(a_dir / "material-manifest.json", json.dumps(a_manifest, ensure_ascii=False, indent=2) + "\n")
    arms["A"] = a_manifest

    # B: high-quality template handoff (generated mechanically, honesty label)
    b_dir = arm_root / "B"
    b_dir.mkdir(parents=True, exist_ok=True)
    handoff_text = _build_b_handoff_text(project, sender)
    staged_diff = _git(sender, "diff", "--cached").stdout
    unstaged_diff = _git(sender, "diff").stdout
    b_zip = b_dir / "template-handoff.zip"
    extra = {
        "task.md": task_text,
        "HANDOFF.md": handoff_text,
        "patches/staged.patch": staged_diff,
        "patches/unstaged.patch": unstaged_diff,
        "handoff.json": json.dumps(
            {
                "project": project["id"],
                "requirements": project["requirements"],
                "protected_files": project["protected_files"],
                "frozen_tests": project["frozen_tests"],
                "abandoned_solutions": project["abandoned_solutions"],
                "check_commands": project["check_commands"],
                "generator": "template_script_not_model",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    }
    b_meta = _zip_source_archive(b_zip, sender, extra_texts=extra)
    write_text(b_dir / "HANDOFF.md", handoff_text)
    write_text(b_dir / "task.md", task_text)
    b_manifest = {
        "schema_version": EXPERIMENT_SCHEMA,
        "project": project["id"],
        "arm": "B",
        "label": ARM_LABELS["B"],
        "kind": "template_handoff_zip",
        "generated_at": now_iso(),
        "generator": "deterministic_template_script",
        "not_model_generated": True,
        "handoff_doc": True,
        **b_meta,
    }
    write_text(b_dir / "material-manifest.json", json.dumps(b_manifest, ensure_ascii=False, indent=2) + "\n")
    arms["B"] = b_manifest

    # C: real AgentTransfer portable package
    c_dir = arm_root / "C"
    c_dir.mkdir(parents=True, exist_ok=True)
    write_text(c_dir / "task.md", task_text)
    pkg_path = c_dir / f"{project['id']}.agentpassport"
    started = time.perf_counter()
    created = ph.create_portable_package(
        db_path,
        project_id=project["project_id"],
        source=project["source"],
        session_ids=project["session_ids"],
        scope=project["scope"],
        context_mode=project["context_mode"],
        runtime=runtime_dir,
        out_path=pkg_path,
        protected_files=project["protected_files"],
        check_commands=project["check_commands"],
        frozen_tests=project["frozen_tests"],
        business_rules=project["business_rules"],
        forbidden_methods=project["forbidden_methods"],
        redaction_mode="redacted",
    )
    build_ms = round((time.perf_counter() - started) * 1000, 1)
    c_manifest = {
        "schema_version": EXPERIMENT_SCHEMA,
        "project": project["id"],
        "arm": "C",
        "label": ARM_LABELS["C"],
        "kind": "agenttransfer_portable_package",
        "generated_at": now_iso(),
        "generator": "agenttransfer",
        "handoff_doc": True,
        "package_path": created["package_path"],
        "package_bytes": created.get("package_bytes"),
        "package_sha256": created.get("package_sha256"),
        "package_id": created.get("package_id"),
        "passport_id": (created.get("passport") or {}).get("passport_id"),
        "scope": created.get("scope"),
        "integrity": created.get("integrity"),
        "redaction": created.get("redaction"),
        "snapshot": created.get("snapshot"),
        "warnings": created.get("warnings"),
        "build_ms": build_ms,
        "task_prompt_present": True,
    }
    write_text(c_dir / "material-manifest.json", json.dumps(c_manifest, ensure_ascii=False, indent=2) + "\n")
    arms["C"] = c_manifest
    return arms


def audit_handoff_material(project: dict, arm: str, arm_dir: Path) -> dict:
    """Deterministic artifact audit; explicitly not a receiver trial score."""
    manifest_path = arm_dir / "material-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    result: dict = {
        "project": project["id"],
        "arm": arm,
        "label": ARM_LABELS[arm],
        "kind": manifest.get("kind"),
        "material_dir": str(arm_dir),
        "manifest": manifest,
        "audit_kind": "artifact_audit_not_receiver_trial",
    }
    if arm in ("A", "B"):
        zip_path = Path(manifest["archive_path"])
        findings: dict[str, int] = {}
        names: list[str] = []
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            for name in names:
                try:
                    text = zf.read(name).decode("utf-8")
                except (UnicodeDecodeError, ValueError):
                    continue
                scan = rel.scan_text(text, path=name)
                findings = rel.merge_counts(findings, scan.get("counts") or {})
        result.update(
            {
                "archive_exists": zip_path.is_file(),
                "archive_sha256_actual": sha256_file(zip_path),
                "sha_matches_manifest": sha256_file(zip_path) == manifest["archive_sha256"],
                "file_count": len(names),
                "has_task_md": "task.md" in names,
                "has_handoff_doc": any(n.endswith("HANDOFF.md") or n == "HANDOFF.md" for n in names),
                "has_patches": any(n.startswith("patches/") or "/patches/" in n for n in names),
                "has_full_source": sum(1 for n in names if n.startswith("source/")) > 0,
                "structured_handoff_json": any(n == "handoff.json" for n in names),
                "secret_scan_counts": findings,
                "secret_scan_total": sum(findings.values()),
                "redaction_applied": False,
                "redaction_note": "A/B 材料未经过 AgentTransfer 脱敏流程；扫描结果仅记录源材料中的疑似敏感串。",
            }
        )
        return result

    inspect = ph.inspect_portable_package(manifest["package_path"])
    redaction = inspect.get("redaction") or manifest.get("redaction") or {}
    result.update(
        {
            "package_exists": Path(manifest["package_path"]).is_file(),
            "package_sha256_actual": sha256_file(manifest["package_path"]),
            "sha_matches_manifest": sha256_file(manifest["package_path"]) == manifest["package_sha256"],
            "integrity_ok": bool((inspect.get("integrity") or {}).get("ok")),
            "passport_valid": bool((inspect.get("passport") or {}).get("valid")),
            "scope": inspect.get("scope"),
            "snapshot_kind": (inspect.get("snapshot") or {}).get("kind"),
            "has_task_md": True,
            "has_handoff_doc": "passport" in inspect and bool((inspect.get("passport") or {}).get("valid")),
            "has_patches": (inspect.get("snapshot") or {}).get("kind") in (
                "git_bundle_plus_file_snapshot",
                "file_snapshot",
                "git_snapshot",
                "none",
            ),
            "has_full_source": (inspect.get("snapshot") or {}).get("kind") == "git_bundle_plus_file_snapshot",
            "structured_handoff_json": True,
            "redaction_applied": redaction.get("applied"),
            "redaction_mode": redaction.get("mode"),
            "redaction_findings_count": redaction.get("findings_count"),
            "redaction_counts": redaction.get("counts"),
            "warnings": inspect.get("warnings"),
            "inspect_summary": {
                "package_id": inspect.get("package_id"),
                "tech_stack": inspect.get("tech_stack"),
                "snapshot": inspect.get("snapshot"),
                "integrity": inspect.get("integrity"),
            },
        }
    )
    return result


def prepare_workspace(out_dir: Path, *, clean: bool = True) -> dict:
    """Build 3 real projects, seed sessions and write A/B/C handoff materials."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if clean:
        for name in ("projects", "handoffs", "runtime", "receivers", "evidence", "baseline-checks", "runtime-assets"):
            target = out_dir / name
            if target.exists():
                force_rmtree(target)
        for name in ("phase27-fixtures.db", "phase27-fixtures.db-wal", "phase27-fixtures.db-shm"):
            (out_dir / name).unlink(missing_ok=True)
    projects_dir = out_dir / "projects"
    handoffs_dir = out_dir / "handoffs"
    runtime_dir = out_dir / "runtime"
    for p in (projects_dir, handoffs_dir, runtime_dir):
        p.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "phase27-fixtures.db"
    us.ensure_schema(db_path)

    built: list[dict] = []
    for builder, pid in (
        (build_python_project, "python-lab-booking"),
        (build_vue_project, "vue-ticket-dashboard"),
        (build_composite_project, "composite-venue-ops"),
    ):
        project = builder(projects_dir / pid, out_dir)
        seeded = _seed_sessions(
            db_path,
            Path(project["sender_repo"]),
            project["source"],
            project["seed_sessions"],
        )
        project["project_id"] = seeded["project"]["id"]
        project["project_name"] = seeded["project"].get("name")
        project["session_ids"] = [s["id"] for s in seeded["sessions"]]
        project["session_count"] = len(seeded["sessions"])
        project["memory_counts"] = seeded["memory_counts"]
        # Capture hashes after dirty scene (protected files untouched by dirty scene).
        project["protected_hashes"] = {
            rel_path: sha256_file(Path(project["sender_repo"]) / rel_path)
            for rel_path in project["protected_files"]
        }
        project["sender_fingerprint"] = fingerprint_tree(Path(project["sender_repo"]))
        project["baseline_signature"] = _baseline_signature(
            Path(project["sender_repo"]), out_dir, pid, project["check_commands"]
        )
        project["arms"] = _build_arm_materials(project, db_path, handoffs_dir, runtime_dir)
        project["material_audit"] = {
            arm: audit_handoff_material(project, arm, handoffs_dir / pid / arm)
            for arm in ARMS
        }
        built.append(project)
    return {
        "schema_version": EXPERIMENT_SCHEMA,
        "generated_at": now_iso(),
        "out_dir": str(out_dir),
        "db_path": str(db_path),
        "runtime": str(runtime_dir),
        "handoffs_dir": str(handoffs_dir),
        "projects": built,
    }


# ---------------------------------------------------------------------------
# Protocol, blockers, trials, friction
# ---------------------------------------------------------------------------

def detect_blockers() -> list[dict]:
    blockers: list[dict] = []
    off_machine_ev = os.environ.get("AT_P27_OFF_MACHINE_EVIDENCE")
    human_att = os.environ.get("AT_P27_SECOND_HUMAN_ATTESTATION")
    model_ready = os.environ.get("AT_P27_INDEPENDENT_MODEL")
    if not off_machine_ev or not Path(off_machine_ev).is_file():
        blockers.append(
            {
                "code": "off_machine_receiver_missing",
                "title": "缺少另一台机器/异机接收端",
                "detail": "当前环境只有单一 Windows 主机；未提供 AT_P27_OFF_MACHINE_EVIDENCE 指向的异机证据文件。",
                "blocks": ["27 组真人/独立会话试验", "A11 真实异机验收", "跨设备证据"],
            }
        )
    if not human_att or not Path(human_att).is_file():
        blockers.append(
            {
                "code": "second_human_participant_missing",
                "title": "缺少非开发者的真人接手者",
                "detail": "当前会话没有真人参与者/非开发者见证；未提供 AT_P27_SECOND_HUMAN_ATTESTATION。禁止将自动演练描述为真人实测。",
                "blocks": ["真人接手卡点与耗时试验", "A11 非开发者验收"],
            }
        )
    if not model_ready:
        blockers.append(
            {
                "code": "independent_model_not_available",
                "title": "独立模型接收端未启用",
                "detail": "离线与不使用真实模型/凭证约束下，无法执行独立的 A/B/C 模型接手试验；未设置 AT_P27_INDEPENDENT_MODEL。",
                "blocks": ["A/B/C 首次验收通过率、需求保留率、Token 消耗等对照指标"],
            }
        )
    blockers.append(
        {
            "code": "a11_real_off_machine_pending",
            "title": "A11 真实异机与跨账号验收待执行",
            "detail": "A11 必须由另一台机器上的非开发者执行；当前仅有历史 0.9.1 记录（dist/a11/），本阶段仅生成待执行模板与阻塞证据。",
            "blocks": ["A11 真实异机 guard 验收"],
        }
    )
    return blockers


def default_protocol() -> dict:
    slots = []
    for pid in PROJECT_IDS:
        for arm in ARMS:
            for trial in range(1, TRIALS_PER_ARM + 1):
                slots.append(
                    {
                        "slot_id": f"{pid}:{arm}:T{trial}",
                        "project": pid,
                        "arm": arm,
                        "trial": trial,
                        "status": "pending_real_receiver",
                        "receiver_type": None,
                        "record": None,
                    }
                )
    return {
        "schema_version": PROTOCOL_SCHEMA,
        "phase": PHASE,
        "title": "AgentTransfer 真实对照实验与异机验证",
        "generated_at": now_iso(),
        "arms": [{"id": arm, "label": ARM_LABELS[arm]} for arm in ARMS],
        "projects": [
            {"id": "python-lab-booking", "type": "python_backend"},
            {"id": "vue-ticket-dashboard", "type": "vue_frontend"},
            {"id": "composite-venue-ops", "type": "composite_fullstack"},
        ],
        "trials_per_arm": TRIALS_PER_ARM,
        "planned_trials": len(slots),
        "slots": slots,
        "metrics": [
            "handoff_ready_seconds：发送端准备交接耗时",
            "first_effective_edit_seconds：接手后首次有效修改耗时",
            "total_seconds：任务总耗时",
            "requirement_retention：接手后需求/约束保留率",
            "code_restore_ratio：现有代码/现场恢复率",
            "rule_violations：违反冻结/保护规则次数",
            "first_acceptance_passed：首次验收是否通过",
            "manual_explanations_required：需要发送方补充解释次数/TRUE 或 FALSE",
            "token_usage：接收模型 Token 消耗（不适用/缺失记 null）",
        ],
        "counterbalancing": "每个项目 3 个臂各 3 次试验；由真实执行者按随机/轮换顺序完成，不伪造记录。",
        "record_contract": "使用 append-trial 写入真实执行证据；未提供真实执行者证据的槽位保持 pending。",
    }


def validate_and_normalize_trial(record: dict, protocol: dict | None = None) -> dict:
    protocol = protocol or default_protocol()
    required = [
        "project",
        "arm",
        "trial",
        "receiver_type",
        "receiver_id",
        "started_at",
        "finished_at",
        "handoff_ready_seconds",
        "first_effective_edit_seconds",
        "total_seconds",
        "requirement_total",
        "requirement_preserved",
        "rule_violations",
        "first_acceptance_passed",
        "manual_explanations_required",
        "evidence_paths",
    ]
    missing = [key for key in required if key not in record]
    if missing:
        raise ExperimentError("trial_missing_fields", "试验记录缺少必填字段。", {"missing": missing})
    if record["project"] not in PROJECT_IDS:
        raise ExperimentError("trial_bad_project", "未知项目。", {"project": record["project"]})
    if record["arm"] not in ARMS:
        raise ExperimentError("trial_bad_arm", "未知实验臂。", {"arm": record["arm"]})
    try:
        trial = int(record["trial"])
    except (TypeError, ValueError) as exc:
        raise ExperimentError("trial_bad_index", "trial 必须是 1..3 的整数。", {}) from exc
    if trial < 1 or trial > TRIALS_PER_ARM:
        raise ExperimentError("trial_bad_index", "trial 超出范围。", {"trial": trial})
    if record["receiver_type"] not in ("human", "independent_agent"):
        raise ExperimentError(
            "trial_bad_receiver",
            "receiver_type 只能是 human 或 independent_agent；自动演练不计入真实试验。",
            {"receiver_type": record.get("receiver_type")},
        )
    if not str(record.get("receiver_id") or "").strip():
        raise ExperimentError("trial_receiver_missing", "必须提供真实执行者标识。", {})
    paths = record.get("evidence_paths")
    if not isinstance(paths, list) or not paths:
        raise ExperimentError("trial_evidence_missing", "必须提供至少一个真实执行证据路径。", {})
    missing_paths = [p for p in paths if not Path(str(p)).exists()]
    if missing_paths:
        raise ExperimentError(
            "trial_evidence_not_found",
            "真实执行证据文件不存在，拒绝伪造记录。",
            {"missing": missing_paths},
        )
    req_total = int(record["requirement_total"])
    req_kept = int(record["requirement_preserved"])
    if req_total <= 0 or req_kept < 0 or req_kept > req_total:
        raise ExperimentError("trial_bad_requirement_counts", "需求保留计数不合法。", {})
    normalized = dict(record)
    normalized.update(
        {
            "schema_version": TRIAL_SCHEMA,
            "slot_id": f"{record['project']}:{record['arm']}:T{trial}",
            "trial": trial,
            "requirement_retention": round(req_kept / req_total, 4),
            "rule_violations": int(record["rule_violations"]),
            "first_acceptance_passed": bool(record["first_acceptance_passed"]),
            "manual_explanations_required": bool(record["manual_explanations_required"]),
            "token_usage": record.get("token_usage"),
            "recorded_at": now_iso(),
            "counts_as_real_trial": True,
        }
    )
    # Check slot existence against protocol.
    slot_ids = {slot["slot_id"] for slot in protocol.get("slots") or []}
    if normalized["slot_id"] not in slot_ids:
        raise ExperimentError("trial_unknown_slot", "协议中不存在该试验槽位。", {"slot_id": normalized["slot_id"]})
    return normalized


def load_trial_records(out_dir: Path) -> list[dict]:
    path = Path(out_dir) / "experiment-records.jsonl"
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def append_trial_record(out_dir: Path, record: dict, protocol: dict | None = None) -> dict:
    protocol = protocol or default_protocol()
    normalized = validate_and_normalize_trial(record, protocol)
    existing = load_trial_records(out_dir)
    if any(item.get("slot_id") == normalized["slot_id"] for item in existing):
        raise ExperimentError("trial_slot_duplicate", "该试验槽位已有记录，不能覆盖。", {"slot_id": normalized["slot_id"]})
    path = Path(out_dir) / "experiment-records.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(normalized, ensure_ascii=False) + "\n")
    return normalized


def aggregate_trials(records: list[dict], protocol: dict | None = None) -> dict:
    protocol = protocol or default_protocol()
    by_slot = {item["slot_id"]: item for item in records}
    completed = len(by_slot)
    planned = protocol["planned_trials"]
    arms_summary = {}
    for arm in ARMS:
        arm_records = [r for r in records if r.get("arm") == arm]
        if not arm_records:
            arms_summary[arm] = {
                "completed": 0,
                "mean_total_seconds": None,
                "mean_requirement_retention": None,
                "mean_code_restore_ratio": None,
                "mean_rule_violations": None,
                "first_acceptance_pass_rate": None,
                "mean_manual_explanations": None,
                "mean_token_usage": None,
            }
            continue
        tokens = [r["token_usage"] for r in arm_records if isinstance(r.get("token_usage"), (int, float))]
        restore_ratios = []
        for r in arm_records:
            total_files = r.get("expected_files_total")
            restored = r.get("expected_files_restored")
            if isinstance(total_files, (int, float)) and total_files > 0 and isinstance(restored, (int, float)):
                restore_ratios.append(restored / total_files)
        arms_summary[arm] = {
            "completed": len(arm_records),
            "mean_total_seconds": round(sum(float(r["total_seconds"]) for r in arm_records) / len(arm_records), 2),
            "mean_requirement_retention": round(sum(float(r["requirement_retention"]) for r in arm_records) / len(arm_records), 4),
            "mean_code_restore_ratio": round(sum(restore_ratios) / len(restore_ratios), 4) if restore_ratios else None,
            "mean_rule_violations": round(sum(int(r["rule_violations"]) for r in arm_records) / len(arm_records), 2),
            "first_acceptance_pass_rate": round(sum(1 for r in arm_records if r["first_acceptance_passed"]) / len(arm_records), 4),
            "mean_manual_explanations": round(sum(1 for r in arm_records if r["manual_explanations_required"]) / len(arm_records), 4),
            "mean_token_usage": round(sum(tokens) / len(tokens), 2) if tokens else None,
        }
    pending_slots = [slot["slot_id"] for slot in protocol["slots"] if slot["slot_id"] not in by_slot]
    return {
        "planned": planned,
        "completed": completed,
        "pending": planned - completed,
        "all_completed": completed == planned and planned > 0,
        "arms": arms_summary,
        "pending_slots": pending_slots,
        "note": "没有真实执行者记录前，所有对照指标保持未完成/空值，不生成模拟真人或模拟模型成绩。",
    }


def default_frictions() -> list[dict]:
    return [
        {
            "schema_version": FRICTION_SCHEMA,
            "id": "FR-27-01",
            "kind": "ui_reliability_stale_after_settings_save",
            "severity": "medium",
            "title": "保存采集设置后可靠性卡片的自动配置备份列表不自动刷新",
            "observed": "第二十六阶段 Chrome 验收中，第一次/第二次保存采集设置后必须手动点击“刷新状态”才能看到自动配置备份列表更新；后端备份已生成但界面显示滞后。",
            "source": "phase26_ui_accept.py 观察 + 本阶段复测",
            "evidence": "dist/phase26/ui-acceptance.json 中 config_backup_rollback 记录显示保存后手动刷新才出现自动备份",
            "resolution": "已在 app/host/console.js 的设置保存、全局暂停、来源操作成功后自动刷新可靠性状态；本阶段 Chrome 验收验证无需手动刷新即可看到配置备份行数更新。",
            "status": "resolved",
        },
        {
            "schema_version": FRICTION_SCHEMA,
            "id": "FR-27-02",
            "kind": "db_backup_restore_not_exposed_in_ui",
            "severity": "high",
            "title": "数据库备份已在后端生成并列出，但界面没有一键恢复入口",
            "observed": "第二十六阶段仅提供 unified/db-backup 与 unified/db-restore 接口，设置页可靠性卡片只列出数据库备份路径，普通用户遇到损坏库时无法在界面完成恢复。",
            "source": "第二十六阶段实现复核 + 本阶段用户路径演练",
            "evidence": "dist/phase26/ui-acceptance.json 中 db_backup 显示备份路径，但界面无恢复按钮",
            "resolution": "已在可靠性卡片列出数据库备份并为每个备份提供“用此备份恢复”按钮，调用 unified/db-restore，恢复前自动备份当前库并保留损坏库副本；本阶段 Chrome 验收验证界面恢复成功并同步设置表单。",
            "status": "resolved",
        },
        {
            "schema_version": FRICTION_SCHEMA,
            "id": "FR-27-03",
            "kind": "offline_vue_runtime_extraction",
            "severity": "low",
            "title": "Vue 前端实验项目在离线环境需要从本机 npm 缓存提取 Vue 3 运行时",
            "observed": "离线环境下 npm pack 需要元数据缓存失败，实验工具改为通过 npm 内置 cacache 提取已缓存 vue-3.5.x tarball 的真实 vue.global.prod.js；若换机器且无本地缓存，需要提前提供 AT_P27_VUE_RUNTIME。",
            "source": "phase27_experiments.py 构建 vue-ticket-dashboard 夹具时实测",
            "evidence": "dist/phase27/runtime-assets/vue-runtime.json",
            "resolution": "已内置 AT_P27_VUE_RUNTIME 环境变量覆盖与 npm cache 自动提取；报告与夹具说明中明确离线前提，不将夹具声称为外部真实生产项目。",
            "status": "documented_limitation",
        },
    ]


def write_friction_records(out_dir: Path, records: list[dict] | None = None) -> str:
    records = records or default_frictions()
    path = Path(out_dir) / "friction-log.json"
    write_text(path, json.dumps({"schema_version": EXPERIMENT_SCHEMA, "generated_at": now_iso(), "frictions": records}, ensure_ascii=False, indent=2) + "\n")
    return str(path)


def write_a11_blocker_package(out_dir: Path) -> dict:
    a11_dir = Path(out_dir) / "a11"
    a11_dir.mkdir(parents=True, exist_ok=True)
    status = {
        "schema_version": "agenttransfer.a11-status.v1",
        "phase": PHASE,
        "generated_at": now_iso(),
        "status": "pending_real_off_machine",
        "version": "0.9.11",
        "historical_record": "dist/a11/A11-验收记录-0.9.1.md",
        "local_preflight": {
            "host": "single Windows machine (no second machine/human verified in this session)",
            "non_developer_available": False,
            "off_machine_evidence": False,
            "cross_account_tested": False,
        },
        "blockers": [
            "缺少另一台安装包接收机器与非开发者见证人",
            "本阶段不升版、不重新打包，A11 只能针对未来 RC 安装包执行",
            "离线且无真实模型/外部账号凭证",
        ],
        "required_steps": [
            "在另一台机器安装未来 RC 桌面安装包，核对版本号与文件哈希",
            "由非开发者按接手卡完成一次新建/接手/回滚操作",
            "记录首次有效操作耗时、刻意卡点与实际截图",
            "保存跨设备/跨账号证据与 A11 附录表格",
        ],
    }
    write_text(a11_dir / "a11-status.json", json.dumps(status, ensure_ascii=False, indent=2) + "\n")
    template = """# A11 真实异机验收记录（阶段27待执行模板）

- 状态：**待执行（pending_real_off_machine）**
- 当前版本：0.9.11（本阶段未升版、未重新打包）
- 历史参考：`dist/a11/A11-验收记录-0.9.1.md`（0.9.1 真实异机记录）

> 严禁在未执行真实异机/非开发者验收时填写“通过”。本模板仅用于记录未来真实执行结果。

| 字段 | 待填内容 |
|---|---|
| 验收日期 |  |
| 接收机器/系统/账号 |  |
| 安装包路径与 SHA-256 |  |
| 验收人（非开发者） |  |
| 见证人 |  |
| 预检结果（doctor/self-test） |  |
| 首次打开与项目识别 |  |
| 接管/接手卡操作结果 |  |
| 回滚/保护结果 |  |
| 耗尽/失败场景 |  |
| 实际卡点与优化项 |  |
| 截图/日志证据路径 |  |
| 结论 |  |

## 必须记录的真实证据

- 安装包哈希、机器/系统信息、操作录屏或截图、日志目录、是否首次接触产品。
"""
    write_text(a11_dir / "A11-阶段27-待执行记录.md", template)
    return status


# ---------------------------------------------------------------------------
# C-arm automated rehearsal (not a receiver trial)
# ---------------------------------------------------------------------------

def _check_output_summary(check: dict) -> dict:
    ev = check.get("evidence") or {}
    exit_code = ev.get("exit_code")
    if exit_code is None:
        exit_code = 0 if check.get("status") == "passed" else 1
    return {
        "status": check.get("status"),
        "exit_code": exit_code,
        "summary": summarize_test_output(
            int(exit_code), ev.get("stdout") or "", ev.get("stderr") or ""
        ),
    }


def rehearse_c_arm(
    out_dir: Path,
    project: dict,
    *,
    runtime: Path,
    receivers_dir: Path,
    timeout: float = 120.0,
) -> dict:
    """Restore C package and verify protected files, dirty scene, acceptance signature."""
    out_dir = Path(out_dir)
    receivers_dir = Path(receivers_dir)
    receivers_dir.mkdir(parents=True, exist_ok=True)
    c_manifest = project["arms"]["C"]
    pkg_path = Path(c_manifest["package_path"])
    sender = Path(project["sender_repo"])
    sender_before = fingerprint_tree(sender)
    target_dir = None
    repo = None
    if project["scope"] == "incremental":
        repo = Path(project["receiver_repo"])
        clone_before = _git(repo, "status", "--porcelain").stdout
    else:
        target_dir = receivers_dir / f"{project['id']}-restored"
        if target_dir.exists():
            force_rmtree(target_dir)
        clone_before = None
    started = time.perf_counter()
    result = ph.restore_portable_package(
        pkg_path,
        runtime=runtime,
        repo=repo,
        target_dir=target_dir,
        run_project_checks=True,
        timeout=timeout,
    )
    restore_ms = round((time.perf_counter() - started) * 1000, 1)
    workspace = Path(result["workspace"])
    protected_checks = {}
    for rel_path, expected_hash in project["protected_hashes"].items():
        target = workspace / rel_path
        actual = sha256_file(target) if target.is_file() else None
        protected_checks[rel_path] = {
            "expected_sha256": expected_hash,
            "actual_sha256": actual,
            "unchanged": actual == expected_hash,
        }
    dirty_checks = {}
    for rel_path, expected_text in project["dirty_expected_files"].items():
        target = workspace / rel_path
        actual = target.read_text(encoding="utf-8") if target.is_file() else None
        dirty_checks[rel_path] = {
            "present": target.is_file(),
            "content_matches_sender": actual == expected_text,
        }
    readme_target = workspace / "README.md"
    readme_text = readme_target.read_text(encoding="utf-8") if readme_target.is_file() else ""
    readme_marker_ok = project["dirty_readme_marker"] in readme_text
    sender_after = fingerprint_tree(sender)
    clone_after = _git(repo, "status", "--porcelain").stdout if repo else None

    acceptance = result.get("acceptance") or {}
    project_checks = ((acceptance.get("project_specific") or {}).get("checks") or [])
    portable_checks = []
    for item in project_checks:
        portable_checks.append(
            {
                "label": item.get("label"),
                "command": item.get("command"),
                "status": item.get("status"),
                "summary": _check_output_summary(item),
                "truncated_note": "portable acceptance evidence 仅保留前 2000 字符；完整重跑见 rehearsal_check_runs",
            }
        )
    # The portable acceptance keeps only the first 2000 chars of command output;
    # re-run the same project check commands in the restored workspace to obtain
    # full, comparable test-signature output (real execution, not fabrication).
    rehearsal_runs = []
    for item in project["check_commands"]:
        run = _run_command(workspace, item["command"])
        rehearsal_runs.append(
            {
                "label": item["label"],
                "command": item["command"],
                "summary": summarize_test_output(run["exit_code"], run["stdout"], run["stderr"]),
                "stdout_tail": run["stdout"][-800:],
                "stderr_tail": run["stderr"][-800:],
                "duration_ms": run["duration_ms"],
            }
        )

    def _comparable(sig_checks: list[dict]) -> list[dict]:
        return [
            {
                "label": item["label"],
                "exit_code": item["summary"]["exit_code"],
                "tests_ran": item["summary"]["tests_ran"],
                "failures": item["summary"]["failures"],
                "errors": item["summary"]["errors"],
                "node_passed": item["summary"]["node_passed"],
                "node_failed": item["summary"]["node_failed"],
            }
            for item in sig_checks
        ]

    baseline_sig = project["baseline_signature"]["checks"]
    signature_match = _comparable(baseline_sig) == _comparable(rehearsal_runs)
    restored_snapshot = result.get("snapshot") or {}
    common_checks = ((acceptance.get("common") or {}).get("checks") or [])
    common_passed = sum(1 for c in common_checks if c.get("status") == "passed")
    common_not_applicable = sum(1 for c in common_checks if c.get("status") == "not_applicable")
    common_failed = sum(1 for c in common_checks if c.get("status") in ("failed", "timeout"))
    record = {
        "schema_version": "agenttransfer.experiment-rehearsal.v1",
        "record_type": "automated_c_arm_rehearsal",
        "not_a_human_trial": True,
        "counts_as_real_trial": False,
        "receiver": "automated_rehearsal_no_human_no_model",
        "generated_at": now_iso(),
        "project": project["id"],
        "category": project["category"],
        "scope": project["scope"],
        "restore_id": result.get("restore_id"),
        "restore_ms": restore_ms,
        "status": result.get("status"),
        "workspace": str(workspace),
        "restore_dir": result.get("restore_dir"),
        "result_path": result.get("result_path"),
        "warnings": result.get("warnings"),
        "restored_snapshot_kind": restored_snapshot.get("kind"),
        "protected_checks": protected_checks,
        "protected_all_unchanged": all(v["unchanged"] for v in protected_checks.values()),
        "dirty_checks": dirty_checks,
        "dirty_all_match": all(
            v["present"] and v["content_matches_sender"] for v in dirty_checks.values()
        ) and readme_marker_ok,
        "readme_marker_ok": readme_marker_ok,
        "sender_workspace_unchanged": sender_before == sender_after,
        "receiver_clone_unchanged": (clone_before == clone_after) if repo else None,
        "acceptance": {
            "overall": acceptance.get("overall"),
            "summary": acceptance.get("summary"),
            "common_passed": common_passed,
            "common_not_applicable": common_not_applicable,
            "common_failed": common_failed,
            "project_checks": portable_checks,
            "rehearsal_check_runs": rehearsal_runs,
            "baseline_signature": _comparable(baseline_sig),
            "signature_matches_sender": signature_match,
            "truth_policy": "baseline tasks are intentionally unfinished; failures are preserved and not reported as passed",
        },
    }
    write_text(
        out_dir / "evidence" / "rehearsals" / f"{project['id']}.json",
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
    )
    return record


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_json(data: dict) -> int:
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 27 实验工作台")
    sub = parser.add_subparsers(dest="command", required=True)
    p_protocol = sub.add_parser("protocol", help="输出实验协议与当前阻塞项")
    p_protocol.add_argument("--out", default=str(ROOT / "dist" / "phase27"))
    p_agg = sub.add_parser("aggregate", help="聚合真实试验记录（不伪造数据）")
    p_agg.add_argument("--out", default=str(ROOT / "dist" / "phase27"))
    p_record = sub.add_parser("append-trial", help="追加一条真实执行者试验记录（JSON 文件）")
    p_record.add_argument("--out", default=str(ROOT / "dist" / "phase27"))
    p_record.add_argument("--json", required=True)
    p_friction = sub.add_parser("friction", help="输出已记录的真实卡点")
    p_friction.add_argument("--out", default=str(ROOT / "dist" / "phase27"))
    p_a11 = sub.add_parser("a11-template", help="生成 A11 待执行模板与阻塞状态")
    p_a11.add_argument("--out", default=str(ROOT / "dist" / "phase27"))
    args = parser.parse_args(argv)
    try:
        if args.command == "protocol":
            out = Path(args.out)
            out.mkdir(parents=True, exist_ok=True)
            protocol = default_protocol()
            blockers = detect_blockers()
            write_text(out / "experiment-protocol.json", json.dumps({"protocol": protocol, "blockers": blockers, "generated_at": now_iso()}, ensure_ascii=False, indent=2) + "\n")
            return _print_json({"protocol": protocol, "blockers": blockers})
        if args.command == "aggregate":
            out = Path(args.out)
            records = load_trial_records(out)
            agg = aggregate_trials(records)
            return _print_json({"record_count": len(records), "aggregate": agg})
        if args.command == "append-trial":
            out = Path(args.out)
            record = json.loads(Path(args.json).read_text(encoding="utf-8"))
            normalized = append_trial_record(out, record)
            return _print_json({"appended": normalized})
        if args.command == "friction":
            out = Path(args.out)
            path = write_friction_records(out)
            return _print_json({"friction_log": path, "frictions": default_frictions()})
        if args.command == "a11-template":
            out = Path(args.out)
            status = write_a11_blocker_package(out)
            return _print_json({"a11_status": status})
    except ExperimentError as exc:
        print(json.dumps({"error": exc.as_dict()}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
