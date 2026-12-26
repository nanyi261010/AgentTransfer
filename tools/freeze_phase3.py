"""Freeze A's phase-3 baseline, initial failure and public/frozen tests.

Run: python tools/freeze_phase3.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from at_common import (
    build_snapshot,
    now_iso,
    patch_metadata,
    read_untracked_files,
    repo_info,
    sha256_file,
    status_sets,
    write_atomic,
)

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT / "sample" / "lab-booking"
HANDOFF = ROOT / "sample" / "lab-booking-handoff" / "handoff.json"
OUT_DIR = ROOT / "dist" / "phase3"
BASELINE_JSON = OUT_DIR / "a-baseline.json"
FAILURE_TXT = OUT_DIR / "a-initial-failure.txt"


def run_tests(repo: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> None:
    handoff = json.loads(HANDOFF.read_text(encoding="utf-8"))
    info = repo_info(REPO)
    status = status_sets(REPO)
    staged_patch, staged_rows = patch_metadata(REPO, cached=True)
    unstaged_patch, unstaged_rows = patch_metadata(REPO, cached=False)
    selected, excluded = read_untracked_files(REPO, handoff)
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])

    exit_code, output = run_tests(REPO)
    failures = [
        line.strip()
        for line in output.splitlines()
        if line.startswith("FAIL:") or line.startswith("ERROR:")
    ]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    FAILURE_TXT.write_text(output, encoding="utf-8", newline="\n")

    test_files = [
        "tests/test_booking.py",
        "tests/test_booking_limits.py",
        "tests/test_booking_conflict.py",
    ]
    record = {
        "record_version": "agenttransfer.phase3.baseline.v0",
        "captured_at": now_iso(),
        "repo": str(REPO),
        "head": info["head"],
        "root_commit": info["root_commit_sha"],
        "branch": info["branch"],
        "remote": info["remote"],
        "status": {
            "staged": sorted(status["staged"]),
            "unstaged": sorted(status["unstaged"]),
            "untracked": sorted(status["untracked"]),
        },
        "staged": {
            "patch_sha256": sha256_file(ROOT / "sample" / "lab-booking-handoff" / "patches" / "staged.patch"),
            "patch_bytes": len(staged_patch),
            "files": [row["path"] for row in staged_rows],
        },
        "unstaged": {
            "patch_sha256": sha256_file(ROOT / "sample" / "lab-booking-handoff" / "patches" / "unstaged.patch"),
            "patch_bytes": len(unstaged_patch),
            "files": [row["path"] for row in unstaged_rows],
        },
        "selected_files": [
            {
                "path": item["path"],
                "bytes": len(item["data"]),
                "sha256": sha256_file(REPO / item["path"]),
            }
            for item in selected
        ],
        "excluded_files": [
            {
                "path": item["path"],
                "bytes": len(item["data"]),
                "sha256": sha256_file(REPO / item["path"]),
            }
            for item in excluded
        ],
        "snapshot_fingerprint": snapshot["fingerprint"],
        "initial_tests": {
            "command": "python -m unittest discover -s tests -q",
            "cwd": str(REPO),
            "exit_code": exit_code,
            "ran": 11,
            "result": "FAILED" if exit_code else "OK",
            "failures": failures,
            "output_tail": "\n".join(output.strip().splitlines()[-8:]),
            "full_output": str(FAILURE_TXT),
        },
        "test_hashes": {
            path: sha256_file(REPO / path)
            for path in test_files
        },
        "frozen_tests": [
            "tests/test_booking_limits.py",
            "tests/test_booking_conflict.py",
        ],
        "public_tests": [
            "tests/test_booking.py",
            "tests/test_booking_limits.py",
        ],
        "data_file": {
            "path": "data/reservations.json",
            "sha256": sha256_file(REPO / "data" / "reservations.json"),
        },
        "allowed_paths": handoff["current_task"]["allowed_paths"],
        "do_not_change": handoff["current_task"]["do_not_change"],
        "takeover_prompt": (
            "先只读核对 handoff.md、evidence.md、instructions.md；"
            "保留 A 的半成品，只完成剩余任务；不得修改冻结测试与 data/reservations.json；"
            "完成后运行 python -m unittest discover -s tests -q 并做首次提交。"
        ),
    }
    write_atomic(BASELINE_JSON, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    print("A HEAD", info["head"])
    print("root", info["root_commit_sha"])
    print("snapshot", snapshot["fingerprint"])
    print("initial tests", exit_code, "failures", failures)
    print("frozen/public hashes", json.dumps(record["test_hashes"], ensure_ascii=False))
    print("wrote", BASELINE_JSON)
    print("wrote", FAILURE_TXT)


if __name__ == "__main__":
    main()
