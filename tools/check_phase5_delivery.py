"""Phase-5 delivery drill: unzip the final release and actually walk it.

Steps, all from the extracted ZIP (not the source tree):
  1. verify the ZIP sidecar SHA-256, extract, verify package manifest
  2. run `doctor.py`
  3. clone B repo from the packaged baseline bundle, add B-local dirt
  4. apply the handoff, then add staged/unstaged/untracked progress
  5. apply again and prove the progress, HEAD and first report are untouched
  6. implement the remaining task, create the first commit
  7. run workspace check, first-commit acceptance and an independent clone rerun
  8. verify B's original repo status never changed

Writes two separate records:
  dist/phase5/drill-same-machine.json   real same-machine drill
  dist/phase5/off-machine-pending.json  real-person off-machine result (pending)

Run: python tools/check_phase5_delivery.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZIP = ROOT / "dist" / "archive" / "AgentTransfer-0.4.1.zip"
DEFAULT_OUT = ROOT / "dist" / "phase5"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def force_rmtree(path: Path) -> None:
    """Remove a tree even when Git object files are read-only on Windows."""
    def handler(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    try:
        shutil.rmtree(path, onexc=handler)
    except TypeError:
        shutil.rmtree(path, onerror=lambda func, target, exc: handler(func, target, exc))


def run(cmd: list[str], cwd: Path, timeout: float = 180.0) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return {
            "command": subprocess.list2cmdline(cmd),
            "cwd": str(cwd),
            "exit_code": proc.returncode,
            "output": ((proc.stdout or "") + (proc.stderr or "")).strip(),
            "seconds": round(time.time() - started, 3),
            "timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "command": subprocess.list2cmdline(cmd),
            "cwd": str(cwd),
            "exit_code": None,
            "output": str(exc),
            "seconds": round(time.time() - started, 3),
            "timeout": True,
        }


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return proc.stdout


def git_status(repo: Path) -> str:
    """Same view of B's original checkout that apply uses (default autocrlf)."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    return proc.stdout


def python_exe() -> str:
    return sys.executable


class Drill:
    def __init__(self, zip_path: Path, out_dir: Path):
        self.zip_path = zip_path.resolve()
        self.out_dir = out_dir.resolve()
        self.work = self.out_dir / "drill"
        self.steps: list[dict] = []
        self.started = None
        self.package = None
        self.repo = None
        self.workspace_root = None
        self.worktree = None
        self.report_path = None
        self.repeat_report = None
        self.first_sha = None
        self.status_before = ""

    def step(self, name: str, ok: bool, detail, seconds: float | None = None, command: dict | None = None):
        item = {"step": name, "result": "pass" if ok else "fail", "detail": detail}
        if seconds is not None:
            item["seconds"] = round(seconds, 3)
        if command:
            item["command"] = command
        self.steps.append(item)
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            raise SystemExit(f"drill stopped at: {name}")

    def assert_ok(self, name: str, result: dict) -> dict:
        self.step(name, result["exit_code"] == 0, result["output"][-1200:], result["seconds"], result)
        return result

    # ------------------------------------------------------------------
    def verify_and_extract(self):
        self.step("zip:exists", self.zip_path.is_file(), str(self.zip_path))
        sidecar = self.zip_path.with_suffix(self.zip_path.suffix + ".sha256")
        self.step("zip:sidecar", sidecar.is_file(), str(sidecar))
        expected = sidecar.read_text(encoding="utf-8").split()[0].strip().lower()
        actual = sha256_file(self.zip_path)
        self.step(
            "zip:sha256",
            actual == expected,
            {"expected": expected, "actual": actual, "bytes": self.zip_path.stat().st_size},
        )

        if self.work.exists():
            force_rmtree(self.work)
        extract_root = self.work / "extracted"
        extract_root.mkdir(parents=True)
        with zipfile.ZipFile(self.zip_path) as zf:
            names = zf.namelist()
            prefix = names[0].split("/")[0] + "/"
            self.step("zip:single-top-level", all(name.startswith(prefix) for name in names), prefix)
            zf.extractall(extract_root)
        self.package = extract_root / prefix.rstrip("/")
        self.step("zip:extracted", self.package.is_dir(), str(self.package))

        manifest_path = self.package / "package-manifest.json"
        self.step("package:manifest", manifest_path.is_file(), str(manifest_path))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.manifest = manifest
        self.baseline = manifest.get("baseline") or {}
        self.step("package:version", manifest.get("package_version") == "0.4.1", manifest.get("package_version"))
        bad = []
        for row in manifest.get("files", []):
            target = self.package / row["path"]
            if not target.is_file() or sha256_file(target) != row["sha256"]:
                bad.append(row["path"])
        self.step("package:files", not bad, {"bad": bad, "count": len(manifest.get("files", []))})

    def doctor(self):
        result = run([python_exe(), "tools\\doctor.py"], self.package)
        self.assert_ok("doctor", result)
        bundle_sha = (self.manifest.get("bundle") or {}).get("sha256", "")
        self.step("doctor:bundle-sha", bool(bundle_sha) and bundle_sha in result["output"], bundle_sha)

    def make_b_repo(self):
        self.repo = self.work / "repo" / "lab-booking-b"
        self.repo.parent.mkdir(parents=True)
        bundle = self.package / "baseline" / "agenttransfer-lab-booking.bundle"
        self.step("baseline:exists", bundle.is_file(), str(bundle))
        result = run(["git", "clone", "--quiet", str(bundle), str(self.repo)], self.work, 120)
        self.assert_ok("baseline:clone", result)
        (self.repo / "notes").mkdir(exist_ok=True)
        (self.repo / "notes" / "B本地说明.md").write_text("B 的本地备注，不得被 apply 覆盖。\n", encoding="utf-8")
        with (self.repo / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n## B 的本地备注\n\n- 不得被覆盖。\n")
        self.status_before = git_status(self.repo)
        self.step(
            "b:original-dirty",
            "B本地说明.md" in self.status_before and "README.md" in self.status_before,
            self.status_before,
        )

    def first_apply(self):
        self.workspace_root = self.work / "workspaces"
        started = time.time()
        result = run(
            [
                python_exe(),
                "tools\\agenttransfer.py",
                "apply",
                "handoff.agenttransfer",
                "--repo",
                str(self.repo),
                "--workspace-root",
                str(self.workspace_root),
            ],
            self.package,
            180,
        )
        self.assert_ok("apply:first", result)
        self.first_apply_seconds = round(time.time() - started, 3)
        handoff_id = "lab-booking-handoff-v0-phase2"
        handoff_dir = self.workspace_root / handoff_id
        self.worktree = handoff_dir / "worktree"
        self.report_path = handoff_dir / "receive-report.json"
        report = json.loads(self.report_path.read_text(encoding="utf-8"))
        self.step("apply:report", report.get("result") == "success", report.get("result"))
        self.step("apply:decision", report.get("scene", {}).get("decision") == "worktree", report.get("scene", {}).get("decision"))
        self.step("apply:b-unchanged", report.get("scene", {}).get("b_original_unchanged") is True, "")
        for key in ("open_directory", "instruction_file", "handoff_md", "evidence_md"):
            value = Path((report.get("next") or {}).get(key) or "")
            self.step(f"apply:next:{key}", value.exists(), str(value))
        self.step("apply:materials", Path((report.get("materials") or {}).get("path") or "").is_dir(), "")
        self.step(
            "apply:worktree-registered",
            self.worktree.resolve().as_posix() in git(self.repo, "worktree", "list", "--porcelain"),
            "",
        )
        self.first_report_bytes = self.report_path.read_bytes()
        self.step(
            "b:unchanged-after-apply",
            git_status(self.repo) == self.status_before,
            "",
        )

    def add_progress(self):
        (self.worktree / "docs" / "B进度-暂存.md").write_text("B 的暂存进度\n", encoding="utf-8")
        git(self.worktree, "add", "docs/B进度-暂存.md")
        with (self.worktree / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\nB 的未暂存进度\n")
        (self.worktree / "docs" / "B进度-未跟踪.md").write_text("B 的未跟踪进度\n", encoding="utf-8")
        self.progress_head = git(self.worktree, "rev-parse", "HEAD").strip()
        self.progress_status = git(self.worktree, "status", "--porcelain=v1", "--untracked-files=all")
        self.step(
            "progress:created",
            "B进度-暂存.md" in self.progress_status
            and "B进度-未跟踪.md" in self.progress_status
            and "README.md" in self.progress_status,
            self.progress_status,
        )

    def repeat_apply(self):
        result = run(
            [
                python_exe(),
                "tools\\agenttransfer.py",
                "apply",
                "handoff.agenttransfer",
                "--repo",
                str(self.repo),
                "--workspace-root",
                str(self.workspace_root),
            ],
            self.package,
            180,
        )
        self.assert_ok("apply:repeat", result)
        self.step("apply:repeat-message", "已有接手进度" in result["output"], result["output"][-500:])
        self.step(
            "apply:repeat-head",
            git(self.worktree, "rev-parse", "HEAD").strip() == self.progress_head,
            "",
        )
        self.step(
            "apply:repeat-status",
            git(self.worktree, "status", "--porcelain=v1", "--untracked-files=all") == self.progress_status,
            "",
        )
        for name in ("B进度-暂存.md", "B进度-未跟踪.md"):
            self.step(f"apply:repeat-file:{name}", (self.worktree / "docs" / name).is_file(), "")
        self.step(
            "apply:repeat-readme",
            "B 的未暂存进度" in (self.worktree / "README.md").read_text(encoding="utf-8"),
            "",
        )
        self.repeat_report = json.loads(self.report_path.read_text(encoding="utf-8"))
        self.step("apply:repeat-report", self.repeat_report.get("repeat") is True, self.repeat_report.get("repeat"))
        progress = self.repeat_report.get("progress") or {}
        self.step("apply:repeat-progress", progress.get("has_progress") is True, progress)
        first_report = self.workspace_root / "lab-booking-handoff-v0-phase2" / "receive-report.first.json"
        self.step("apply:first-report-kept", first_report.is_file() and first_report.read_bytes() == self.first_report_bytes, str(first_report))
        self.step(
            "apply:repeat-b-unchanged",
            git_status(self.repo) == self.status_before,
            "",
        )
        self.step(
            "apply:repeat-worktree-registered",
            self.worktree.resolve().as_posix() in git(self.repo, "worktree", "list", "--porcelain"),
            "",
        )

    def implement_and_commit(self):
        path = self.worktree / "app" / "booking.py"
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        old = "    start_dt = _parse_start(start)\n    records = storage.load_reservations()\n"
        new = (
            "    start_dt = _parse_start(start)\n"
            "    end_dt = start_dt + timedelta(minutes=duration_minutes)\n"
            "    records = storage.load_reservations()\n"
            "    _ensure_no_conflict(records, instrument_id, start_dt, end_dt)\n"
        )
        if old not in text:
            raise SystemExit("drill: 找不到 booking.py 的插入点")
        text = text.replace(old, new)
        helper = (
            "\n\ndef _ensure_no_conflict(records, instrument_id, start_dt, end_dt):\n"
            '    """同一仪器的 pending/approved 预约不得与新区间重叠；首尾相接允许。"""\n'
            "    for record in records:\n"
            '        if record.get("instrument_id") != instrument_id:\n'
            "            continue\n"
            '        if record.get("status") not in ("pending", "approved"):\n'
            "            continue\n"
            '        existing_start = _parse_start(record.get("start"))\n'
            '        existing_end = _parse_start(record.get("end"))\n'
            "        if start_dt < existing_end and existing_start < end_dt:\n"
            '            raise BookingError("时间冲突")\n'
        )
        text = text.replace("\n\ndef _parse_start(start):", helper + "\n\ndef _parse_start(start):")
        path.write_text(text, encoding="utf-8", newline="\n")
        with (self.worktree / "README.md").open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n## 接手完成\n\n- 同一仪器冲突校验已实现，首尾相接允许。\n")
        tests = run([python_exe(), "-m", "unittest", "discover", "-s", "tests", "-q"], self.worktree)
        self.assert_ok("tests:workspace", tests)
        self.step("tests:workspace-count", "Ran 11 tests" in tests["output"] and "OK" in tests["output"], tests["output"][-500:])
        git(self.worktree, "add", "-A")
        git(
            self.worktree,
            "-c",
            "user.name=Receiver B",
            "-c",
            "user.email=b@example.invalid",
            "commit",
            "-m",
            "feat: 完成同一仪器预约冲突校验",
        )
        self.first_sha = git(self.worktree, "rev-parse", "HEAD").strip()
        parents = git(self.worktree, "rev-list", "--parents", "-n", "1", self.first_sha).split()[1:]
        self.step("commit:created", len(self.first_sha) == 40, self.first_sha)
        self.step("commit:single-parent", len(parents) == 1 and parents[0] == self.baseline.get("head"), parents)

    def repeat_after_commit(self):
        result = run(
            [
                python_exe(),
                "tools\\agenttransfer.py",
                "apply",
                "handoff.agenttransfer",
                "--repo",
                str(self.repo),
                "--workspace-root",
                str(self.workspace_root),
            ],
            self.package,
            180,
        )
        self.assert_ok("apply:repeat-after-commit", result)
        self.step("apply:repeat-after-commit-message", "已有接手进度" in result["output"], result["output"][-400:])
        self.step("apply:commit-kept", git(self.worktree, "rev-parse", "HEAD").strip() == self.first_sha, "")
        report = json.loads(self.report_path.read_text(encoding="utf-8"))
        self.repeat_report = report
        progress = report.get("progress") or {}
        self.step("apply:report-head", report.get("scene", {}).get("head") == self.first_sha, report.get("scene", {}).get("head"))
        self.step("apply:report-commits-ahead", progress.get("commits_ahead") == 1, progress.get("commits_ahead"))
        first_report = self.workspace_root / "lab-booking-handoff-v0-phase2" / "receive-report.first.json"
        self.step("apply:first-report-still-kept", first_report.is_file() and first_report.read_bytes() == self.first_report_bytes, str(first_report))
        self.step(
            "apply:repeat-after-commit-b-unchanged",
            git_status(self.repo) == self.status_before,
            "",
        )

    def accept_dir(self) -> Path:
        path = self.work / "accept"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def workspace_check(self):
        out = self.accept_dir() / "workspace-check.json"
        result = run(
            [
                python_exe(),
                "tools\\review_gate.py",
                "--check",
                "workspace",
                "--repo",
                str(self.worktree),
                "--baseline",
                "baseline\\source-baseline.json",
                "--out",
                str(out),
            ],
            self.package,
            180,
        )
        self.assert_ok("gate:workspace", result)
        record = json.loads(out.read_text(encoding="utf-8"))
        self.step("gate:workspace-type", record.get("check_type") == "workspace", record.get("check_type"))
        self.step("gate:workspace-head", record.get("head_at_check") == self.first_sha, record.get("head_at_check"))
        self.step("gate:workspace-dirty", record.get("dirty") is False, record.get("dirty"))
        self.workspace_gate = record

    def first_commit_check(self):
        out = self.accept_dir() / "first-commit.json"
        result = run(
            [
                python_exe(),
                "tools\\review_gate.py",
                "--check",
                "first-commit",
                "--repo",
                str(self.worktree),
                "--commit",
                self.first_sha,
                "--baseline",
                "baseline\\source-baseline.json",
                "--out",
                str(out),
            ],
            self.package,
            180,
        )
        self.assert_ok("gate:first-commit", result)
        record = json.loads(out.read_text(encoding="utf-8"))
        self.step("gate:first-commit-type", record.get("check_type") == "first-commit", record.get("check_type"))
        self.step("gate:first-commit-sha", record.get("tested_sha") == self.first_sha, record.get("tested_sha"))
        self.step("gate:first-commit-parent", record.get("actual_parents") == [record.get("expected_parent")], record.get("actual_parents"))
        self.step("gate:first-commit-tests", record.get("tests") == "executed" and record.get("test_exit_code") == 0, record.get("tests"))
        self.step("gate:first-commit-clean-copy", (record.get("clean_copy") or {}).get("created") is True, record.get("clean_copy"))
        self.first_gate = record

    def rerun(self):
        rerun = self.work / "verify-runs" / "phase5"
        if rerun.exists():
            force_rmtree(rerun)
        rerun.parent.mkdir(parents=True)
        clone = run(["git", "-c", "core.autocrlf=false", "clone", "--quiet", str(self.worktree), str(rerun)], self.work, 120)
        self.assert_ok("rerun:clone", clone)
        checkout = run(["git", "-C", str(rerun), "checkout", self.first_sha], self.work, 60)
        self.assert_ok("rerun:checkout", checkout)
        self.step("rerun:head", git(rerun, "rev-parse", "HEAD").strip() == self.first_sha, "")
        out = self.accept_dir() / "rerun.json"
        result = run(
            [
                python_exe(),
                "tools\\review_gate.py",
                "--check",
                "workspace",
                "--repo",
                str(rerun),
                "--baseline",
                "baseline\\source-baseline.json",
                "--out",
                str(out),
            ],
            self.package,
            180,
        )
        self.assert_ok("gate:rerun", result)
        record = json.loads(out.read_text(encoding="utf-8"))
        self.step("gate:rerun-head", record.get("head_at_check") == self.first_sha, record.get("head_at_check"))
        self.rerun_gate = record

    def finish_b(self):
        final_status = git_status(self.repo)
        self.step("b:original-status-final", final_status == self.status_before, final_status)
        self.step(
            "b:original-head",
            git(self.repo, "rev-parse", "HEAD").strip() == self.baseline.get("head"),
            "",
        )

    def write(self):
        elapsed = round(time.time() - self.started, 3)
        baseline = json.loads((self.package / "baseline" / "source-baseline.json").read_text(encoding="utf-8"))
        record = {
            "record_version": "agenttransfer.phase5.drill.v1",
            "mode": "same-machine-drill",
            "mode_label": "同机演练（Agent 子会话操作，不是真人异机）",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "zip": {
                "path": str(self.zip_path),
                "bytes": self.zip_path.stat().st_size,
                "sha256": sha256_file(self.zip_path),
            },
            "package": str(self.package),
            "environment": {
                "os": os.name,
                "python": sys.version.split()[0],
                "git": run(["git", "--version"], self.work)["output"],
                "cwd": str(ROOT),
            },
            "paths": {
                "b_repo": str(self.repo),
                "b_repo_status_before": self.status_before,
                "workspace_root": str(self.workspace_root),
                "worktree": str(self.worktree),
                "materials": str(self.workspace_root / "lab-booking-handoff-v0-phase2" / "materials"),
                "receive_report": str(self.report_path),
            },
            "apply": {
                "first": "success / worktree",
                "first_seconds": self.first_apply_seconds,
                "repeat": "success / 已有接手进度",
                "repeat_after_commit": "success / 首次提交保留",
                "commits_ahead": (self.repeat_report.get("progress") or {}).get("commits_ahead"),
                "progress_preserved": True,
                "first_report_kept": True,
                "b_original_unchanged": True,
            },
            "first_commit": {
                "sha": self.first_sha,
                "baseline": baseline["head"],
                "parent": self.first_gate.get("actual_parents"),
                "changed_paths": self.first_gate.get("changed_paths"),
            },
            "workspace_check": {
                "type": self.workspace_gate.get("check_type"),
                "head_at_check": self.workspace_gate.get("head_at_check"),
                "dirty": self.workspace_gate.get("dirty"),
                "result": self.workspace_gate.get("result"),
            },
            "first_commit_acceptance": {
                "type": self.first_gate.get("check_type"),
                "tested_sha": self.first_gate.get("tested_sha"),
                "expected_parent": self.first_gate.get("expected_parent"),
                "actual_parents": self.first_gate.get("actual_parents"),
                "tests": self.first_gate.get("tests"),
                "test_exit_code": self.first_gate.get("test_exit_code"),
                "result": self.first_gate.get("result"),
            },
            "independent_rerun": {
                "head_at_check": self.rerun_gate.get("head_at_check"),
                "result": self.rerun_gate.get("result"),
            },
            "duration_seconds": elapsed,
            "duration_minutes": round(elapsed / 60, 2),
            "steps": self.steps,
            "conclusion": "同机演练通过；真人异机结果单独记录。",
        }
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "drill-same-machine.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        pending = {
            "record_version": "agenttransfer.phase5.off-machine.v1",
            "mode": "real-person-off-machine",
            "status": "pending",
            "reason": "还没有找到未看过本案、愿意在自己的电脑与 TRAE 账号上独立接手的同学。",
            "requirements": [
                "真人未参与本项目开发",
                "使用自己的电脑和新的 TRAE 账号/会话",
                "从最终发布 ZIP 解压开始，不读取 A 的开发目录",
                "自行完成 apply、读取 receive-report.json、TRAE 接手、首次提交、两段验收与独立复跑",
            ],
            "fields": {
                "person": None,
                "machine": None,
                "started_at": None,
                "finished_at": None,
                "duration_minutes": None,
                "first_blocker": None,
                "environment_help": None,
                "business_explanation": None,
                "workspace_check": None,
                "first_commit_sha": None,
                "first_commit_acceptance": None,
                "independent_rerun": None,
                "b_original_unchanged": None,
                "conclusion": None,
            },
            "note": "本文件只记录真人异机；同机演练见 drill-same-machine.json。",
        }
        (self.out_dir / "off-machine-pending.json").write_text(
            json.dumps(pending, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print("DRILL PASS", self.out_dir / "drill-same-machine.json")
        print("OFF-MACHINE", "pending", self.out_dir / "off-machine-pending.json")
        print("duration", record["duration_minutes"], "min")
        return record

    def go(self):
        self.started = time.time()
        self.verify_and_extract()
        self.doctor()
        self.make_b_repo()
        self.first_apply()
        self.add_progress()
        self.repeat_apply()
        self.implement_and_commit()
        self.repeat_after_commit()
        self.workspace_check()
        self.first_commit_check()
        self.rerun()
        self.finish_b()
        return self.write()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", default=str(DEFAULT_ZIP))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()
    Drill(Path(args.zip), Path(args.out)).go()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
