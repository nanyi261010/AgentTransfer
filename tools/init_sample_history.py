"""Reset sample/lab-booking to the exact A-side phase-2 scene.

History:
  root     chore: 初始化实验室预约项目
  baseline feat: 实验室仪器预约基线（默认 90 分钟）
  working  staged: README.md + app/booking.py (90 -> 120)
           unstaged: README.md (adds handoff note), docs/预约规则.md, tests/test_booking.py
           untracked selected: tests/test_booking_limits.py, tests/test_booking_conflict.py,
                               docs/实验室 预约说明.md, docs/预约界面示意.png
           untracked excluded: scratch/试用记录.md

Run once (or to reset the demo): python tools/init_sample_history.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT / "sample" / "lab-booking"

ROOT_DATE = "2026-11-18T09:00:00+08:00"
BASELINE_DATE = "2026-11-19T09:00:00+08:00"


def run_git(*args: str, date: str | None = None) -> str:
    env = os.environ.copy()
    if date:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    proc = subprocess.run(
        ["git", *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=True,
    )
    return proc.stdout


def rmtree(path: Path) -> None:
    def onerror(func, target, exc_info):
        os.chmod(target, 0o700)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=onerror)


def without_handoff_note(text: str) -> str:
    marker = "\n## 交接备注"
    idx = text.find(marker)
    return text if idx < 0 else text[:idx].rstrip() + "\n"


def main() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    booking = (REPO / "app" / "booking.py").read_text(encoding="utf-8")
    rules = (REPO / "docs" / "预约规则.md").read_text(encoding="utf-8")
    tests = (REPO / "tests" / "test_booking.py").read_text(encoding="utf-8")
    gitignore = (REPO / ".gitignore").read_text(encoding="utf-8")
    init_py = (REPO / "app" / "__init__.py").read_text(encoding="utf-8")
    storage = (REPO / "app" / "storage.py").read_text(encoding="utf-8")
    data = (REPO / "data" / "reservations.json").read_text(encoding="utf-8")

    readme_no_note = without_handoff_note(readme)
    readme_90 = readme_no_note.replace(
        "新建预约默认时长 **120 分钟**", "新建预约默认时长 **90 分钟**"
    )
    booking_90 = booking.replace(
        "DEFAULT_DURATION_MINUTES = 120", "DEFAULT_DURATION_MINUTES = 90"
    )
    rules_90 = rules.replace(
        "新建预约默认时长：120 分钟", "新建预约默认时长：90 分钟"
    )
    tests_90 = tests.replace(
        "def test_default_duration_is_120", "def test_default_duration_is_90"
    ).replace(
        '        self.assertEqual(record["duration_minutes"], 120)\n',
        '        self.assertEqual(record["duration_minutes"], 90)\n',
    )

    # Guard: only the first expected-value line changes in the 90 version.
    assert "DEFAULT_DURATION_MINUTES = 90" in booking_90
    assert "test_default_duration_is_90" in tests_90
    assert "新建预约默认时长 **90 分钟**" in readme_90
    assert "新建预约默认时长：90 分钟" in rules_90

    rmtree(REPO / ".git")
    lock = REPO / ".git" / "index.lock"
    if lock.exists():
        lock.unlink()

    (REPO / "app").mkdir(exist_ok=True)
    (REPO / "tests").mkdir(exist_ok=True)
    (REPO / "docs").mkdir(exist_ok=True)
    (REPO / "data").mkdir(exist_ok=True)

    run_git("init", "-b", "master")
    run_git("config", "user.name", "AgentTransfer A")
    run_git("config", "user.email", "a@example.invalid")
    run_git("config", "core.quotepath", "false")
    run_git("config", "core.autocrlf", "false")

    # ---- root commit -----------------------------------------------------
    (REPO / ".gitignore").write_text(gitignore, encoding="utf-8", newline="\n")
    (REPO / "app" / "__init__.py").write_text(init_py, encoding="utf-8", newline="\n")
    (REPO / "app" / "storage.py").write_text(storage, encoding="utf-8", newline="\n")
    (REPO / "data" / "reservations.json").write_text(data, encoding="utf-8", newline="\n")
    run_git("add", ".gitignore", "app/__init__.py", "app/storage.py", "data/reservations.json")
    run_git("commit", "-m", "chore: 初始化实验室预约项目", date=ROOT_DATE)

    # ---- baseline commit -------------------------------------------------
    (REPO / "README.md").write_text(readme_90, encoding="utf-8", newline="\n")
    (REPO / "app" / "booking.py").write_text(booking_90, encoding="utf-8", newline="\n")
    (REPO / "docs" / "预约规则.md").write_text(rules_90, encoding="utf-8", newline="\n")
    (REPO / "tests" / "test_booking.py").write_text(tests_90, encoding="utf-8", newline="\n")
    run_git("add", "README.md", "app/booking.py", "docs/预约规则.md", "tests/test_booking.py")
    run_git("commit", "-m", "feat: 实验室仪器预约基线（默认 90 分钟）", date=BASELINE_DATE)

    # ---- restore A's working scene ---------------------------------------
    # README is partially staged: the 90 -> 120 line is staged, the handoff
    # note below it stays unstaged.
    (REPO / "README.md").write_text(readme_no_note, encoding="utf-8", newline="\n")
    (REPO / "app" / "booking.py").write_text(booking, encoding="utf-8", newline="\n")
    (REPO / "docs" / "预约规则.md").write_text(rules, encoding="utf-8", newline="\n")
    (REPO / "tests" / "test_booking.py").write_text(tests, encoding="utf-8", newline="\n")
    run_git("add", "README.md", "app/booking.py")
    (REPO / "README.md").write_text(readme, encoding="utf-8", newline="\n")

    print("HEAD", run_git("rev-parse", "HEAD").strip())
    print("root", run_git("rev-list", "--max-parents=0", "HEAD").strip())
    print(run_git("log", "--oneline", "--decorate"))
    print(run_git("status", "--porcelain=v1", "--untracked-files=all"))


if __name__ == "__main__":
    main()
