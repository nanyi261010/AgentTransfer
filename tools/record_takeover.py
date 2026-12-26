"""Record the real takeover result from actual run artifacts.

Reads dist/bundle-info.json and the receiver report, runs the frozen test
commands in A (initial state) and in B's restored workspace (final state),
then writes dist/takeover-result.json. Read-only with respect to both repos.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

from at_common import status_sets

ROOT = Path(__file__).resolve().parent.parent
BUNDLE_INFO = ROOT / "dist" / "bundle-info.json"
REPORT = ROOT / "sample" / "agenttransfer-workspaces" / "lab-booking-handoff-v0-phase2" / "receive-report.json"
FIRST_RUN_REPORT = ROOT / "dist" / "receive-report-first-run.json"
A_REPO = ROOT / "sample" / "lab-booking"
OUT = ROOT / "dist" / "takeover-result.json"

TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def run_tests(repo: Path) -> dict:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (proc.stdout + proc.stderr).strip()
    ran = re.search(r"Ran (\d+) tests?", output)
    failures = re.findall(r"^(FAIL|ERROR): (\S+)", output, re.MULTILINE)
    return {
        "command": "python -m unittest discover -s tests -q",
        "exit_code": proc.returncode,
        "ran": int(ran.group(1)) if ran else None,
        "result": "OK" if proc.returncode == 0 else "FAILED",
        "failures": [f"{kind}: {name}" for kind, name in failures],
        "output_tail": "\n".join(output.splitlines()[-12:]),
    }


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-c", "core.autocrlf=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def main() -> None:
    info = json.loads(BUNDLE_INFO.read_text(encoding="utf-8"))
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    first_run = json.loads(FIRST_RUN_REPORT.read_text(encoding="utf-8")) if FIRST_RUN_REPORT.exists() else None
    workspace = Path(report["scene"]["workspace"])
    b_repo = workspace
    if report["scene"]["decision"] == "worktree":
        b_repo = Path(git(workspace, "rev-parse", "--show-toplevel"))
    original_repo = ROOT / "sample" / "lab-booking-b"

    initial = run_tests(A_REPO)
    final = run_tests(workspace)
    before_entries = report["scene"]["b_original_status_before"]["entries"]
    after_status = status_sets(original_repo)
    before_set = {(e["x"], e["y"], e["path"]) for e in before_entries}
    after_set = {(e["x"], e["y"], e["path"]) for e in after_status["entries"]}
    status_unchanged = before_set == after_set
    status_after_lines = [
        f"{e['x']}{e['y']} {e['path']}" for e in after_status["entries"]
    ]

    frozen = {}
    for rel, expected in report["frozen_tests"].items():
        actual = __import__("hashlib").sha256((workspace / rel).read_bytes()).hexdigest()
        frozen[rel] = {
            "restored_sha256": expected,
            "after_takeover_sha256": actual,
            "unchanged": expected == actual,
        }

    commit_sha = git(b_repo, "rev-parse", "HEAD")
    commit_parent = git(b_repo, "rev-parse", "HEAD^")
    commit_subject = git(b_repo, "show", "-s", "--format=%s", "HEAD")
    commit_time = git(b_repo, "show", "-s", "--format=%cI", "HEAD")
    commit_stat = git(b_repo, "show", "--stat", "--oneline", "--format=%h %s", "HEAD")

    result = {
        "result_version": "agenttransfer.takeover.v0",
        "completed_at": now_iso(),
        "bundle": {
            "path": info["path"],
            "sha256": info["sha256"],
            "bytes": info["bytes"],
            "snapshot_fingerprint": info["snapshot_fingerprint"],
            "manifest_digest": info["manifest_digest"],
        },
        "receiver_session": {
            "tool": "TRAE CN（IDE）",
            "version": "3.4.25",
            "mode": "ide_chat",
            "session_id": "6b0ab3731c92e3dff0b27bbe",
            "project_id": "6b0ab35a1c92e3dff0b27bbc",
            "note": "宿主只暴露一个活动 TRAE 会话；A 的开发与 B 的接手在本会话完成，接手指令已解包可在新会话复跑。",
        },
        "identity": report["identity"],
        "scene": {
            "decision": report["scene"]["decision"],
            "workspace": str(workspace),
            "b_original_repo": str(original_repo),
            "b_original_status_unchanged": status_unchanged,
            "b_original_status": status_after_lines,
            "restore_steps": (
                first_run["worktree"]["steps"] if first_run else report["worktree"]["steps"]
            ),
            "restore_report": str(FIRST_RUN_REPORT) if first_run else str(REPORT),
            "reopen_report": {
                "path": str(REPORT),
                "reused": report["worktree"]["reused"],
                "steps": [step["layer"] for step in report["worktree"]["steps"]],
            },
            "frozen_tests": frozen,
        },
        "materials": report["materials"],
        "initial_failure": initial,
        "first_commit": {
            "sha": commit_sha,
            "parent": commit_parent,
            "subject": commit_subject,
            "committed_at": commit_time,
            "stat": commit_stat.splitlines(),
        },
        "final_tests": final,
        "worktree_status_after_commit": git(b_repo, "status", "--porcelain=v1", "--untracked-files=all"),
        "test_commands": [
            "python -m unittest discover -s tests -q",
            "python -m unittest tests.test_booking_conflict -q",
        ],
    }
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("wrote", OUT)
    print("initial:", initial["result"], initial["ran"], initial["failures"])
    print("final  :", final["result"], final["ran"])
    print("commit :", commit_sha, commit_subject)
    print("frozen :", {k: v["unchanged"] for k, v in frozen.items()})


if __name__ == "__main__":
    main()
