"""Review gate: workspace check and first-commit acceptance.

Two check types:

  workspace      Current checkout only. Frozen tests/data, interface signature
                 and the full suite are checked in place. Can run before any
                 commit; records head_at_check and whether the tree is dirty.
                 Page wording: "工作区检查通过".

  first-commit   Explicit commit acceptance against a frozen baseline. The
                 commit must exist, have exactly one parent equal to the
                 baseline, only touch allowed scopes, and carry frozen tests
                 and data byte-identical to the baseline. The commit is then
                 exported with `git archive` into an independent clean copy,
                 where the interface and full test suite are actually run.

Run:
  python tools/review_gate.py --repo <checkout> --baseline <json> [--out <json>]
  python tools/review_gate.py --check first-commit --repo <checkout> \
      --commit <sha> --baseline <json> --out <json>

When attach wrote env-check.json next to the worktree (or --env-check points
at one), a missing environment fails before frozen checks and tests run.

Exit code 0 = pass, 1 = rejected.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from at_common import is_agenttransfer_projection
import env_check as ec

ROOT = Path(__file__).resolve().parent.parent
GATE_VERSION = "agenttransfer.review.v1"
DEFAULT_ALLOWED = ("app/", "tests/", "README.md", "docs/")
TEST_COMMAND = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"]
SIGNATURE_PARAMS = ["instrument_id", "user", "start", "duration_minutes"]
RAN_PATTERN = re.compile(r"Ran\s+(\d+)\s+tests?\b")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_lf_bytes(data: bytes) -> str:
    """Hash after CRLF -> LF normalization (Windows checkout portability)."""
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def hash_check(path: Path, expected: str, name: str) -> dict:
    if not path.exists():
        return {"name": name, "result": "fail", "expected": expected, "actual": None, "detail": "文件缺失"}
    data = path.read_bytes()
    actual = sha256_bytes(data)
    check = {"name": name, "result": "pass" if actual == expected else "fail", "expected": expected, "actual": actual}
    if actual != expected and sha256_lf_bytes(data) == expected:
        check["result"] = "pass"
        check["eol_normalized"] = True
        check["detail"] = "工作区为 CRLF 检出；按 LF 归一化后与基线一致。"
    return check


def hash_check_bytes(data: bytes | None, expected: str, name: str) -> dict:
    if data is None:
        return {"name": name, "result": "fail", "expected": expected, "actual": None, "detail": "该提交中缺少文件"}
    actual = sha256_bytes(data)
    check = {"name": name, "result": "pass" if actual == expected else "fail", "expected": expected, "actual": actual}
    if actual != expected and sha256_lf_bytes(data) == expected:
        check["result"] = "pass"
        check["eol_normalized"] = True
        check["detail"] = "提交内为 CRLF blob；按 LF 归一化后与基线一致。"
    return check


def run(cmd: list[str], cwd: Path, timeout: float | None = None) -> dict:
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
    except subprocess.TimeoutExpired as exc:
        output = ""
        if exc.stdout:
            output += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
        if exc.stderr:
            output += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode("utf-8", "replace")
        return {"exit_code": None, "output": output, "timeout": True}
    except OSError as exc:
        return {"exit_code": None, "output": str(exc), "timeout": False, "error": str(exc)}
    return {
        "exit_code": proc.returncode,
        "output": (proc.stdout or "") + (proc.stderr or ""),
        "timeout": False,
    }


def git_text(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout.strip()


def git_bytes(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip())
    return proc.stdout


def git_head(repo: Path) -> str:
    try:
        return git_text(repo, "rev-parse", "HEAD")
    except RuntimeError:
        return ""


def resolve_commit(repo: Path, ref: str) -> str:
    try:
        return git_text(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except RuntimeError:
        return ""


def commit_parents(repo: Path, sha: str) -> list[str]:
    parts = git_text(repo, "rev-list", "--parents", "-n", "1", sha).split()
    return parts[1:] if parts else []


def changed_paths(repo: Path, sha: str) -> list[dict]:
    try:
        out = git_text(repo, "diff-tree", "--no-commit-id", "--name-status", "-r", "-M", sha)
    except RuntimeError:
        return []
    rows = []
    for line in out.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            continue
        rows.append({"status": fields[0], "paths": fields[1:]})
    return rows


def path_allowed(path: str, scopes: list[str]) -> bool:
    value = path.replace("\\", "/").strip("/")
    for scope in scopes:
        item = scope.replace("\\", "/").strip()
        if not item:
            continue
        if item.endswith("/"):
            prefix = item.rstrip("/")
            if value.startswith(prefix + "/"):
                return True
        elif value == item:
            return True
    return False


def signature_check(cwd: Path) -> dict:
    code = (
        "import inspect, json\n"
        "from app import booking\n"
        "sig = inspect.signature(booking.create_reservation)\n"
        "print(json.dumps({'params': list(sig.parameters), 'default': sig.parameters['duration_minutes'].default}))\n"
    )
    result = run([sys.executable, "-c", code], cwd, timeout=60)
    try:
        sig = json.loads(result["output"].strip().splitlines()[-1])
    except Exception:
        sig = {"params": None, "default": "<parse-error>", "raw": result["output"][-400:]}
    ok = (
        result["exit_code"] == 0
        and sig.get("params") == SIGNATURE_PARAMS
        and sig.get("default") is None
    )
    return {
        "name": "interface:create_reservation",
        "result": "pass" if ok else "fail",
        "expected": {"params": SIGNATURE_PARAMS, "default": None},
        "actual": sig,
    }


def parse_ran(output: str) -> int | None:
    """Return the last "Ran N tests" count in unittest output, if any."""
    matches = RAN_PATTERN.findall(output)
    return int(matches[-1]) if matches else None


def min_ran_from_baseline(baseline: dict) -> int:
    """Baseline test count floor; a missing or non-positive value fails closed at 1."""
    initial = baseline.get("initial_tests")
    if isinstance(initial, dict):
        value = initial.get("ran")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value
    return 1


def tests_check(result: dict, baseline: dict) -> dict:
    output = result["output"]
    if result.get("timeout"):
        return {
            "name": "tests:full-suite",
            "result": "fail",
            "tests": "timeout",
            "exit_code": None,
            "command": " ".join(TEST_COMMAND),
            "output_tail": "\n".join(output.strip().splitlines()[-10:]),
            "detail": "测试超时，未能在规定时间内确认结果。",
        }
    if result.get("error"):
        return {
            "name": "tests:full-suite",
            "result": "fail",
            "tests": "not_run",
            "exit_code": None,
            "command": " ".join(TEST_COMMAND),
            "output_tail": output[-800:],
            "detail": "测试命令无法执行，结果未确认。",
        }
    min_ran = min_ran_from_baseline(baseline)
    # No "Ran N tests" line means the suite never reported a count; count it as 0.
    ran = parse_ran(output)
    if ran is None:
        ran = 0
    reasons = []
    if result["exit_code"] != 0:
        reasons.append(f"exit_code {result['exit_code']}")
    if "OK" not in output:
        reasons.append("输出缺少 OK")
    if ran < min_ran:
        reasons.append(f"ran {ran} < min {min_ran}")
    check = {
        "name": "tests:full-suite",
        "result": "fail" if reasons else "pass",
        "tests": "executed",
        "exit_code": result["exit_code"],
        "ran": ran,
        "min_ran": min_ran,
        "command": " ".join(TEST_COMMAND),
        "output_tail": "\n".join(output.strip().splitlines()[-10:]),
    }
    if reasons:
        check["detail"] = "；".join(reasons)
    return check


def make_clean_copy(repo: Path, sha: str, root: Path) -> tuple[Path | None, str]:
    zip_path = root / "commit.zip"
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "archive", "--format=zip", "--output", str(zip_path), sha],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout).strip() or "git archive 失败"
    checkout = root / "checkout"
    checkout.mkdir()
    try:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(checkout)
    except (zipfile.BadZipFile, OSError) as exc:
        return None, f"独立副本解包失败: {exc}"
    return checkout, ""


def safe_test_path(value: object) -> str | None:
    """Normalize a baseline test path; reject absolute or escaping paths."""
    if not isinstance(value, str):
        return None
    text = value.replace("\\", "/").strip()
    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def baseline_test_files(baseline: dict) -> list[str]:
    """All test files the baseline records: frozen, public and hash-pinned."""
    paths: set[str] = set()
    for key in ("test_hashes", "frozen_tests", "public_tests"):
        value = baseline.get(key)
        if isinstance(value, dict):
            items = list(value.keys())
        elif isinstance(value, list):
            items = value
        else:
            items = []
        for item in items:
            safe = safe_test_path(item)
            if safe:
                paths.add(safe)
    return sorted(paths)


def clean_copy_material_checks(checkout: Path, baseline: dict) -> list[dict]:
    """Fail when .gitattributes/export-ignore drops frozen or baseline test files."""
    frozen = [safe_test_path(item) for item in (baseline.get("frozen_tests") or [])]
    frozen = [item for item in frozen if item]
    missing_frozen = [item for item in frozen if not (checkout / item).is_file()]
    frozen_check = {
        "name": "clean-copy:frozen-tests",
        "result": "fail" if missing_frozen else "pass",
        "expected": len(frozen),
        "actual": len(frozen) - len(missing_frozen),
        "missing": missing_frozen,
    }
    if missing_frozen:
        frozen_check["detail"] = (
            "冻结测试未进入独立副本（可能被 export-ignore 剔除）: "
            + ", ".join(missing_frozen)
        )

    test_files = baseline_test_files(baseline)
    present = [item for item in test_files if (checkout / item).is_file()]
    missing_tests = [item for item in test_files if item not in set(present)]
    count_check = {
        "name": "clean-copy:test-files",
        "result": "pass" if len(present) >= len(test_files) else "fail",
        "expected": len(test_files),
        "actual": len(present),
        "missing": missing_tests,
    }
    if len(present) < len(test_files):
        count_check["detail"] = (
            f"独立副本测试文件数 {len(present)} < 基线 {len(test_files)}"
            "（可能被 .gitattributes export-ignore 剔除）"
        )
    return [frozen_check, count_check]


def base_record(check_type: str, repo: Path, baseline_path: Path, baseline: dict) -> dict:
    return {
        "gate_version": GATE_VERSION,
        "check_type": check_type,
        "repo": str(repo),
        "baseline": str(baseline_path.resolve()),
        "baseline_commit": baseline.get("head"),
        "checks": [],
        "result": "fail",
    }


def resolve_env_check(repo: Path, explicit: str = "") -> tuple[Path | None, dict | None]:
    """Locate env-check.json written by attach; never guess its contents.

    An explicit path is always enforced. Without it, the file next to the
    worktree is used when present, and a missing file is still an error when
    attach-report.json marks the directory as an attach workspace.
    """
    if explicit.strip():
        path = Path(explicit).resolve()
    else:
        candidate = repo.parent / ec.ENV_CHECK_NAME
        marker = repo.parent / ec.ATTACH_REPORT_NAME
        if not candidate.is_file() and not marker.is_file():
            return None, None
        path = candidate.resolve()
    try:
        data = path.read_text(encoding="utf-8")
        document = json.loads(data)
    except (OSError, ValueError) as exc:
        return path, {
            "status": "missing",
            "checked_at": None,
            "missing": [f"环境自检文件无法读取：{exc}"],
            "checks": [],
            "repair_command": None,
        }
    if not isinstance(document, dict):
        return path, {
            "status": "missing",
            "checked_at": None,
            "missing": ["环境自检文件不是 JSON 对象。"],
            "checks": [],
            "repair_command": None,
        }
    if isinstance(document.get("declarations"), dict):
        fresh = ec.recheck_env(repo, document)
        if fresh is not None:
            fresh["recorded_status"] = document.get("status")
            fresh["recorded_missing"] = document.get("missing") or []
            document = fresh
    return path, document


def env_preflight_check(path: Path | None, document: dict) -> dict:
    missing = [str(item) for item in (document.get("missing") or [])]
    ok = document.get("status") == "ok" and not missing
    if ok:
        detail = f"环境自检通过（checked_at={document.get('checked_at') or '未记录'}）。"
    else:
        detail = "环境自检未通过：这是环境问题，不是代码问题。"
        if missing:
            detail += "缺少：" + "；".join(missing[:10])
            if len(missing) > 10:
                detail += f"；另有 {len(missing) - 10} 项，见 env-check.json"
        hint = document.get("repair_command")
        if hint:
            detail += f"修复命令：{hint}"
    row = {
        "name": "env:preflight",
        "result": "pass" if ok else "fail",
        "status": document.get("status"),
        "checked_at": document.get("checked_at"),
        "path": str(path) if path else None,
        "missing": missing,
        "repair_command": document.get("repair_command"),
        "detail": detail,
    }
    return row


def apply_env_preflight(record: dict, repo: Path, explicit: str = "") -> bool:
    """Append the env check row; return False when acceptance must stop."""
    path, document = resolve_env_check(repo, explicit)
    if document is None:
        return True
    row = env_preflight_check(path, document)
    record["checks"].append(row)
    record["env"] = document
    record["env_check_path"] = str(path) if path else None
    return row["result"] == "pass"


def run_workspace(repo: Path, baseline_path: Path, baseline: dict, env_check_path: str = "") -> dict:
    record = base_record("workspace", repo, baseline_path, baseline)
    checks: list[dict] = record["checks"]

    if not apply_env_preflight(record, repo, env_check_path):
        head = git_head(repo)
        status = run(["git", "-c", "core.quotepath=false", "status", "--porcelain=v1", "--untracked-files=all"], repo)
        dirty_entries = [line for line in status["output"].splitlines() if line.strip()]
        record.update(
            {
                "commit": head,
                "head_at_check": head,
                "dirty": bool(dirty_entries),
                "dirty_entries": len(dirty_entries),
                "tested_sha": None,
                "expected_parent": None,
                "actual_parents": [],
                "changed_paths": [],
                "allowed_scopes": [],
                "frozen_files": [],
                "test_command": " ".join(TEST_COMMAND),
                "test_exit_code": None,
                "tests": "not_run",
            }
        )
        record["notes"] = [
            "环境自检未通过；未运行冻结检查与测试。先按 env-check.json 修复环境，再重新验收。"
        ]
        record["result"] = "fail"
        return record

    for path, expected in baseline["test_hashes"].items():
        checks.append(hash_check(repo / path, expected, f"hash:{path}"))
    data_path = baseline["data_file"]["path"]
    checks.append(hash_check(repo / data_path, baseline["data_file"]["sha256"], f"hash:{data_path}"))

    checks.append(signature_check(repo))

    result = run(TEST_COMMAND, repo)
    tests = tests_check(result, baseline)
    checks.append(tests)

    head = git_head(repo)
    status = run(["git", "-c", "core.quotepath=false", "status", "--porcelain=v1", "--untracked-files=all"], repo)
    dirty_entries = [line for line in status["output"].splitlines() if line.strip()]
    record.update(
        {
            "commit": head,
            "head_at_check": head,
            "dirty": bool(dirty_entries),
            "dirty_entries": len(dirty_entries),
            "tested_sha": None,
            "expected_parent": None,
            "actual_parents": [],
            "changed_paths": [],
            "allowed_scopes": [],
            "frozen_files": [item for item in checks if item["name"].startswith("hash:")],
            "test_command": " ".join(TEST_COMMAND),
            "test_exit_code": tests.get("exit_code"),
            "tests": tests.get("tests", "not_run"),
        }
    )
    record["result"] = "pass" if all(item["result"] == "pass" for item in checks) else "fail"
    return record


def run_first_commit(repo: Path, baseline_path: Path, baseline: dict, sha_arg: str, allowed: list[str], timeout: float, env_check_path: str = "") -> dict:
    record = base_record("first-commit", repo, baseline_path, baseline)
    checks: list[dict] = record["checks"]
    expected_parent = baseline.get("head")
    record.update(
        {
            "commit": sha_arg,
            "tested_sha": None,
            "head_at_check": git_head(repo),
            "dirty": None,
            "dirty_entries": None,
            "expected_parent": expected_parent,
            "actual_parents": [],
            "changed_paths": [],
            "allowed_scopes": allowed,
            "frozen_files": [],
            "test_command": " ".join(TEST_COMMAND),
            "test_exit_code": None,
            "tests": "not_run",
            "clean_copy": {"method": "git archive", "created": False, "removed": False},
        }
    )

    if not apply_env_preflight(record, repo, env_check_path):
        record["notes"] = [
            "环境自检未通过；未检查提交与测试。先按 env-check.json 修复环境，再重新验收。"
        ]
        record["result"] = "fail"
        return record

    resolved = resolve_commit(repo, sha_arg)
    checks.append(
        {
            "name": "commit:exists",
            "result": "pass" if resolved else "fail",
            "input": sha_arg,
            "resolved": resolved or None,
            "detail": None if resolved else "该提交在仓库中不存在，无法验收。",
        }
    )
    if not resolved:
        record["notes"] = ["提交不存在；未执行冻结检查与测试，结果不可确认。"]
        return record
    record["tested_sha"] = resolved
    record["commit"] = resolved

    parents = commit_parents(repo, resolved)
    record["actual_parents"] = parents
    checks.append(
        {
            "name": "commit:single-parent",
            "result": "pass" if len(parents) == 1 else "fail",
            "expected": "恰好 1 个父提交",
            "actual": parents,
            "detail": None if len(parents) == 1 else "合并提交或根提交不能作为首次提交验收。",
        }
    )
    checks.append(
        {
            "name": "commit:parent-is-baseline",
            "result": "pass" if parents == [expected_parent] else "fail",
            "expected": expected_parent,
            "actual": parents,
        }
    )

    changed = changed_paths(repo, resolved)
    record["changed_paths"] = changed
    outside = sorted(
        path
        for row in changed
        for path in row["paths"]
        if not is_agenttransfer_projection(path) and not path_allowed(path, allowed)
    )
    checks.append(
        {
            "name": "commit:allowed-paths",
            "result": "pass" if not outside else "fail",
            "allowed": allowed,
            "files": [path for row in changed for path in row["paths"]],
            "outside": outside,
        }
    )

    frozen_checks = []
    for path, expected in baseline["test_hashes"].items():
        try:
            data = git_bytes(repo, "show", f"{resolved}:{path}")
        except RuntimeError:
            data = None
        frozen_checks.append(hash_check_bytes(data, expected, f"hash:{path}"))
    data_path = baseline["data_file"]["path"]
    try:
        data = git_bytes(repo, "show", f"{resolved}:{data_path}")
    except RuntimeError:
        data = None
    frozen_checks.append(hash_check_bytes(data, baseline["data_file"]["sha256"], f"hash:{data_path}"))
    checks.extend(frozen_checks)
    record["frozen_files"] = frozen_checks

    temp_root = Path(tempfile.mkdtemp(prefix="at-first-commit-"))
    checkout = None
    try:
        checkout, error = make_clean_copy(repo, resolved, temp_root)
        checks.append(
            {
                "name": "clean-copy:git-archive",
                "result": "pass" if checkout else "fail",
                "method": "git archive --format=zip",
                "error": error or None,
                "detail": "从该提交导出独立干净副本；不读取当前工作区。" if checkout else "无法导出独立副本，测试未执行。",
            }
        )
        if checkout:
            checks.extend(clean_copy_material_checks(checkout, baseline))
            checks.append(signature_check(checkout))
            result = run(TEST_COMMAND, checkout, timeout=timeout)
            tests = tests_check(result, baseline)
            checks.append(tests)
            record["tests"] = tests.get("tests", "not_run")
            record["test_exit_code"] = tests.get("exit_code")
        else:
            record["notes"] = ["独立副本创建失败；测试未执行，结果不可确认。"]
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
        record["clean_copy"] = {
            "method": "git archive",
            "created": checkout is not None,
            "removed": True,
        }

    record["result"] = "pass" if all(item["result"] == "pass" for item in checks) else "fail"
    return record


def main() -> int:
    default_baseline = ROOT / "dist" / "phase3" / "a-baseline.json"
    if not default_baseline.exists():
        default_baseline = ROOT / "baseline" / "source-baseline.json"
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--check", choices=("workspace", "first-commit"), default="workspace")
    parser.add_argument("--commit", default="")
    parser.add_argument("--baseline", default=str(default_baseline))
    parser.add_argument("--allowed", default=",".join(DEFAULT_ALLOWED))
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--env-check", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    baseline_path = Path(args.baseline)
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    if args.check == "first-commit":
        if not args.commit.strip():
            parser.error("--check first-commit 需要 --commit <sha>")
        allowed = [item.strip() for item in args.allowed.split(",") if item.strip()]
        record = run_first_commit(repo, baseline_path, baseline, args.commit, allowed, args.timeout, args.env_check)
    else:
        record = run_workspace(repo, baseline_path, baseline, args.env_check)

    text = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if args.out:
        out = Path(args.out).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(text)

    label = "REVIEW GATE"
    print(f"{label} {record['result'].upper()} ({record['check_type']})")
    print("tested", record.get("tested_sha") or record.get("head_at_check") or "")
    if record["check_type"] == "first-commit":
        print("parent expected", record.get("expected_parent"))
        print("parent actual  ", record.get("actual_parents"))
    for item in record["checks"]:
        suffix = " (EOL normalized)" if item.get("eol_normalized") else ""
        print(f"  {item['result']:4} {item['name']}{suffix}")
    env_row = next(
        (item for item in record["checks"] if item["name"] == "env:preflight"), None
    )
    if env_row and env_row["result"] != "pass":
        print("环境自检未通过（这是环境问题，不是代码问题）：")
        for item in env_row.get("missing") or []:
            print(f"  - {item}")
        if env_row.get("repair_command"):
            print(f"  修复命令：{env_row['repair_command']}")
    tests = next((item for item in record["checks"] if item["name"] == "tests:full-suite"), None)
    if record["result"] != "pass" and tests:
        print("tests tail:")
        print(tests.get("output_tail", ""))
    return 0 if record["result"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
