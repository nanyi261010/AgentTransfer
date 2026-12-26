"""Independent acceptance check for a phase-4 receiver run.

Reads `record.json` from the run, then verifies the first commit, frozen tests,
allowed paths, B's original directory, the shipped review gate and a fresh
clone rerun. Output is a machine-readable JSON for the phase-4 delivery record.

Usage:
  python tools/check_phase4_accept.py --run sample/phase4/run3 ^
      --out dist/phase4/acceptance-run3.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALLOWED = ("app/", "tests/", "README.md", "docs/")


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_lf(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败: {proc.stderr.strip()}")
    return proc.stdout.strip()


def run(cmd: list[str], cwd: Path) -> dict:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    lines = [line for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]
    return {
        "command": " ".join(cmd),
        "cwd": str(cwd),
        "exit_code": proc.returncode,
        "tail": lines[-12:],
    }


def hash_check(path: Path, expected: str) -> dict:
    if not path.exists():
        return {"path": str(path), "result": "fail", "reason": "缺失"}
    actual = sha256(path)
    if actual == expected:
        return {"path": str(path), "result": "pass", "sha256": actual, "mode": "exact"}
    if sha256_lf(path) == expected:
        return {"path": str(path), "result": "pass", "sha256": actual, "mode": "eol-normalized"}
    return {"path": str(path), "result": "fail", "sha256": actual, "expected": expected}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--out", default=str(ROOT / "dist" / "phase4" / "acceptance.json"))
    args = parser.parse_args()

    run_dir = (ROOT / args.run).resolve() if not Path(args.run).is_absolute() else Path(args.run)
    record = load(run_dir / "record.json")
    paths = record["paths"]
    package = Path(paths["package_dir"])
    worktree = Path(paths["worktree"])
    b_repo = Path(paths["b_repo"])
    first_commit = record["first_commit"]
    baseline = load(package / "baseline" / "source-baseline.json")
    checks: list[dict] = []

    def add(name: str, ok: bool, detail) -> None:
        checks.append({"name": name, "result": "pass" if ok else "fail", "detail": detail})

    # Commit and scope.
    head = git(worktree, "rev-parse", "HEAD")
    parent = git(worktree, "rev-parse", "HEAD^")
    committed = git(worktree, "show", "--name-only", "--format=", "HEAD").splitlines()
    add("first-commit", head == first_commit, {"head": head, "record": first_commit})
    add("commit-parent", parent == baseline["head"], {"parent": parent, "baseline": baseline["head"]})
    outside = [path for path in committed if not any(path == allowed or path.startswith(allowed) for allowed in ALLOWED)]
    add("allowed-paths", not outside, {"files": committed, "outside": outside})

    # Frozen files and history data.
    frozen = []
    for path, expected in baseline["test_hashes"].items():
        frozen.append({"path": path, **hash_check(worktree / path, expected)})
    data_check = {"path": baseline["data_file"]["path"], **hash_check(worktree / baseline["data_file"]["path"], baseline["data_file"]["sha256"])}
    add("frozen-tests", all(item["result"] == "pass" for item in frozen), frozen)
    add("history-data", data_check["result"] == "pass", data_check)

    # B original directory.
    status_now = git(b_repo, "status", "--porcelain")
    b_head = git(b_repo, "rev-parse", "HEAD")
    recorded_before = record.get("b_original_status_before", "")
    recorded_after = record.get("b_original_status_after", "")
    add(
        "b-original",
        b_head == baseline["head"] and status_now == recorded_after and recorded_before == recorded_after,
        {
            "head": b_head,
            "status_before": recorded_before,
            "status_after_recorded": recorded_after,
            "status_now": status_now,
        },
    )

    # Shipped tools: doctor + three review gates.
    doctor = run([sys.executable, "tools\\doctor.py"], package)
    add("package-doctor", doctor["exit_code"] == 0 and any("ENV OK" in line for line in doctor["tail"]), doctor)

    gate_runs = {}
    for label, repo in (
        ("worktree", worktree),
        ("normal-clone", Path(paths["normal_clone"])),
        ("lf-clone", Path(paths["lf_clone"])),
    ):
        if not repo.exists():
            gate_runs[label] = {"result": "missing", "repo": str(repo)}
            continue
        out = ROOT / "dist" / "phase4" / f"gate-run3-{label}.json"
        result = run(
            [
                sys.executable,
                "tools\\review_gate.py",
                "--repo",
                str(repo),
                "--baseline",
                "baseline\\source-baseline.json",
                "--out",
                str(out),
            ],
            package,
        )
        gate = load(out) if out.exists() else {}
        gate_runs[label] = {
            "repo": str(repo),
            "result": gate.get("result"),
            "commit": gate.get("commit"),
            "eol_normalized": [item["name"] for item in gate.get("checks", []) if item.get("eol_normalized")],
            "exit_code": result["exit_code"],
        }
    add("review-gate-worktree", gate_runs["worktree"].get("result") == "pass", gate_runs["worktree"])
    add("review-gate-rerun", gate_runs["lf-clone"].get("result") == "pass", gate_runs["lf-clone"])

    # Tests in the worktree and the fresh LF clone.
    tests = {}
    for label, repo in (("worktree", worktree), ("lf-clone", Path(paths["lf_clone"]))):
        if not repo.exists():
            tests[label] = {"result": "missing"}
            continue
        proc = run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"], repo)
        tail = "\n".join(proc["tail"])
        tests[label] = {
            "exit_code": proc["exit_code"],
            "ok": proc["exit_code"] == 0 and "Ran 11 tests" in tail and "OK" in tail,
            "tail": proc["tail"],
        }
    add("tests-worktree", tests["worktree"].get("ok", False), tests["worktree"])
    add("tests-rerun", tests["lf-clone"].get("ok", False), tests["lf-clone"])

    # Download artifact integrity (zip lives next to the extracted folder).
    zip_path = run_dir / "AgentTransfer-0.4.0.zip"
    sidecar = run_dir / "AgentTransfer-0.4.0.zip.sha256"
    zip_info = {"path": str(zip_path)}
    if zip_path.exists() and sidecar.exists():
        actual = sha256(zip_path)
        expected = sidecar.read_text(encoding="utf-8").split()[0]
        zip_info.update({"bytes": zip_path.stat().st_size, "sha256": actual, "sidecar": expected, "matches": actual == expected})
    add("download-zip", zip_info.get("matches", False), zip_info)

    # Package still pristine after acceptance outputs went outside.
    add(
        "package-pristine",
        record.get("download_zip_matches") is True and doctor["exit_code"] == 0,
        {"zip_matches": record.get("download_zip_matches"), "doctor_exit": doctor["exit_code"]},
    )

    result = "pass" if all(item["result"] == "pass" for item in checks) else "fail"
    report = {
        "acceptance_version": "agenttransfer.phase4.acceptance.v0",
        "checked_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
        "run": str(run_dir),
        "runner": record.get("runner"),
        "first_commit": first_commit,
        "first_commit_subject": record.get("first_commit_subject"),
        "elapsed_minutes": record.get("elapsed_minutes"),
        "first_blocker": record.get("first_blocker"),
        "environment_help": record.get("environment_help"),
        "business_explanation": record.get("business_explanation"),
        "code_help": record.get("code_help"),
        "result": result,
        "checks": checks,
        "gates": gate_runs,
        "tests": tests,
        "download_zip": zip_info,
        "baseline": {
            "head": baseline["head"],
            "root_commit": baseline["root_commit"],
            "frozen_tests": frozen,
            "data": data_check,
        },
        "notes": [
            "验收脚本独立于接手者，重新运行了随包 review_gate 与测试。",
            "普通克隆的 CRLF 会被 gate 标记为 eol-normalized；LF 克隆为最终独立复跑结果。",
            "本轮仍是同机、同一工作区下的异机模拟；真人/异机结果待实测。",
        ],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("PHASE4 ACCEPT", result.upper())
    print("commit", first_commit)
    for item in checks:
        print(f"  {item['result']:4} {item['name']}")
    print("out", out_path)
    return 0 if result == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
