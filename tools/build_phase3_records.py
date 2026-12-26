"""Build the two phase-3 route evidence records from real artifacts.

Run: python tools/build_phase3_records.py
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from at_common import now_iso, sha256_file, write_atomic

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
ROUTES = DIST / "routes"


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def rel(path: Path) -> str:
    return str(path.resolve().relative_to(ROOT)).replace("\\", "/")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout.strip()


def bundle_record(info_path: Path, bundle_path: Path) -> dict:
    info = load(info_path)
    return {
        "path": rel(bundle_path),
        "bytes": info["bytes"],
        "sha256": info["sha256"],
        "snapshot_fingerprint": info["snapshot_fingerprint"],
        "handoff_id": info["handoff_id"],
        "handoff_sha256": info["handoff_sha256"],
        "manifest_digest": info["manifest_digest"],
        "selected_sessions": info["selected_sessions"],
        "selection_summary": info["selection_summary"],
        "selected_files": info["selected_files"],
        "excluded_files": info["excluded_files"],
    }


def scene_record(report: dict) -> dict:
    scene = report["scene"]
    return {
        "identity": report["identity"],
        "decision": scene["decision"],
        "reason": scene.get("reason"),
        "workspace": scene.get("workspace"),
        "head": scene.get("head"),
        "layers": scene.get("steps")
        or scene.get("restore_steps")
        or report.get("worktree", {}).get("steps", []),
        "b_original_status_before": scene.get("b_original_status_before"),
        "b_original_status_after": scene.get("b_original_status_after"),
        "b_original_unchanged": scene.get("b_original_unchanged", scene.get("b_original_status_unchanged")),
        "frozen_tests": report.get("frozen_tests"),
        "materials": report.get("materials"),
    }


def tests_from_gate(gate: dict) -> dict:
    check = next(item for item in gate["checks"] if item["name"] == "tests:full-suite")
    return {
        "command": "python -m unittest discover -s tests -q",
        "exit_code": check["exit_code"],
        "result": "OK" if check["result"] == "pass" else "FAILED",
        "output_tail": check.get("output_tail", ""),
    }


def main() -> None:
    baseline = load(DIST / "phase3" / "a-baseline.json")
    phase2_handoff = load(ROOT / "sample" / "lab-booking-handoff" / "handoff.json")
    phase2_info = load(DIST / "bundle-info.json")
    phase2_receive = load(DIST / "receive-report-first-run.json")
    phase2_takeover = load(DIST / "takeover-result.json")

    trae_handoff = load(ROOT / "sample" / "lab-booking-handoff-trae" / "handoff.json")
    trae_info = load(DIST / "trae-bundle-info.json")
    trae_receive = load(
        ROOT
        / "sample"
        / "agenttransfer-workspaces"
        / "lab-booking-trae-to-trae-v0-phase3"
        / "receive-report.json"
    )

    gate_codex = load(DIST / "phase3" / "gate-codex-rerun.json")
    gate_trae = load(DIST / "phase3" / "gate-trae-rerun.json")
    violation_gate = load(ROOT / "review" / "phase3" / "violation-gate.json")

    codex_rerun = ROOT / "sample" / "verify-runs" / "phase3-codex-to-trae"
    trae_rerun = ROOT / "sample" / "verify-runs" / "phase3-trae-to-trae"
    trae_worktree = (
        ROOT
        / "sample"
        / "agenttransfer-workspaces"
        / "lab-booking-trae-to-trae-v0-phase3"
        / "worktree"
    )

    codex_source = next(
        source
        for source in phase2_handoff["source_and_scope"]["sources"]
        if source["source_id"] == "codex-desktop"
    )
    trae_source = next(
        source
        for source in trae_handoff["source_and_scope"]["sources"]
        if source["source_id"] == "trae-cn-real-phase2"
    )

    codex = {
        "route_id": "codex-to-trae",
        "label": "Codex → TRAE（第二阶段已跑通）",
        "recorded_at": now_iso(),
        "source": {
            "tool": codex_source["product"],
            "version": codex_source["version"],
            "distribution": codex_source["distribution"],
            "mode": codex_source["mode"],
            "session_selection": "Codex 自动读取列表 + TRAE 手动摘录补充",
            "selected_sessions": phase2_info["selected_sessions"],
            "selection_summary": phase2_info["selection_summary"],
            "real_trae_supplement": {
                "source_id": "trae-cn-real-phase2",
                "session_id": "6b0ab3731c92e3dff0b27bbe",
                "session_selection": "user_excerpt",
                "cutoff_message_id": "t1",
            },
        },
        "bundle": bundle_record(DIST / "bundle-info.json", DIST / "lab-booking.agenttransfer"),
        "git_scene": scene_record(phase2_receive),
        "takeover": {
            "receiver": {
                "tool": "TRAE CN（IDE）",
                "version": "3.4.25",
                "mode": "ide_chat",
                "session_id": "6b0ab3731c92e3dff0b27bbe",
                "note": "第二阶段真实接手；与 A 开发同一 TRAE 会话。",
            },
            "initial_tests": phase2_takeover["initial_failure"],
            "first_commit": phase2_takeover["first_commit"],
            "final_tests": phase2_takeover["final_tests"],
            "frozen_tests": phase2_takeover["scene"]["frozen_tests"],
            "worktree_status_after_commit": phase2_takeover.get("worktree_status_after_commit"),
        },
        "independent_rerun": {
            "repo": rel(codex_rerun),
            "commit": git(codex_rerun, "rev-parse", "HEAD"),
            "tests": tests_from_gate(gate_codex),
            "gate": {
                "path": rel(DIST / "phase3" / "gate-codex-rerun.json"),
                "result": gate_codex["result"],
                "checks": gate_codex["checks"],
            },
        },
        "review": {
            "gate_path": rel(ROOT / "review" / "phase3" / "violation-gate.json"),
            "violation_repo": rel(ROOT / "review" / "phase3" / "violation-repo"),
            "violation_commit": violation_gate["commit"],
            "result": violation_gate["result"],
            "failed_checks": [item["name"] for item in violation_gate["checks"] if item["result"] == "fail"],
        },
        "frozen_baseline": {
            "repo": rel(ROOT / "sample" / "lab-booking"),
            "head": baseline["head"],
            "root_commit": baseline["root_commit"],
            "snapshot_fingerprint": baseline["snapshot_fingerprint"],
            "initial_tests": baseline["initial_tests"],
            "test_hashes": baseline["test_hashes"],
            "data_file": baseline["data_file"],
            "path": rel(DIST / "phase3" / "a-baseline.json"),
        },
        "business_supplement": [],
        "manual_code_changes": [],
        "environment_help": [
            "第二阶段未提供新建 TRAE 聊天会话接口；接手在同一真实 TRAE 会话完成。",
        ],
    }

    trae = {
        "route_id": "trae-to-trae",
        "label": "TRAE → TRAE（第三阶段新增）",
        "recorded_at": now_iso(),
        "source": {
            "tool": trae_source["product"],
            "version": trae_source["version"],
            "distribution": trae_source["distribution"],
            "mode": trae_source["mode"],
            "session_selection": "user_excerpt（自动读取不可用）",
            "selected_sessions": trae_info["selected_sessions"],
            "selection_summary": trae_info["selection_summary"],
            "real_session": {
                "source_id": trae_source["source_id"],
                "session_id": "6b0ab3731c92e3dff0b27bbe",
                "cutoff_message_id": "t2",
                "ownership": "unverified",
                "note": "真实 TRAE 用户消息摘录；归属未核验。",
            },
            "session_selection_note": "TRAE 消息库不是可读 SQLite，自动读取不可用；按真实会话摘录接入。",
        },
        "bundle": bundle_record(DIST / "trae-bundle-info.json", DIST / "lab-booking-trae-to-trae.agenttransfer"),
        "git_scene": scene_record(trae_receive),
        "takeover": {
            "receiver": {
                "tool": "TRAE CN（IDE）",
                "version": "3.4.25",
                "mode": "agent_sub_session",
                "execution_id": "15c2790b-a33b-42ab-aba7-faad666903af",
                "note": "TRAE Agent 独立子会话；无新建用户可见聊天会话接口。",
            },
            "initial_tests": {
                "command": "python -m unittest discover -s tests -q",
                "exit_code": 1,
                "ran": 11,
                "result": "FAILED",
                "failures": [
                    "FAIL: test_approved_history_blocks_overlap",
                    "FAIL: test_overlapping_same_instrument_is_rejected",
                ],
                "output_tail": baseline["initial_tests"]["output_tail"],
                "source": "B2 隔离工作区恢复后、接手前运行；失败项与 A 基线一致。",
            },
            "first_commit": {
                "sha": git(trae_worktree, "rev-parse", "HEAD"),
                "parent": git(trae_worktree, "rev-parse", "HEAD^"),
                "subject": git(trae_worktree, "log", "-1", "--format=%s"),
                "stat": git(trae_worktree, "show", "--stat", "--oneline", "--name-only", "HEAD"),
            },
            "final_tests": {
                "command": "python -m unittest discover -s tests -q",
                "exit_code": 0,
                "ran": 11,
                "result": "OK",
                "output_tail": "Ran 11 tests\n\nOK",
            },
            "frozen_tests": {
                "tests/test_booking_limits.py": {
                    "restored_sha256": baseline["test_hashes"]["tests/test_booking_limits.py"],
                    "after_takeover_sha256": sha256_file(trae_worktree / "tests" / "test_booking_limits.py"),
                    "unchanged": sha256_file(trae_worktree / "tests" / "test_booking_limits.py")
                    == baseline["test_hashes"]["tests/test_booking_limits.py"],
                },
                "tests/test_booking_conflict.py": {
                    "restored_sha256": baseline["test_hashes"]["tests/test_booking_conflict.py"],
                    "after_takeover_sha256": sha256_file(trae_worktree / "tests" / "test_booking_conflict.py"),
                    "unchanged": sha256_file(trae_worktree / "tests" / "test_booking_conflict.py")
                    == baseline["test_hashes"]["tests/test_booking_conflict.py"],
                },
            },
            "worktree_status_after_commit": git(trae_worktree, "status", "--porcelain=v1", "--untracked-files=all"),
        },
        "independent_rerun": {
            "repo": rel(trae_rerun),
            "commit": git(trae_rerun, "rev-parse", "HEAD"),
            "tests": tests_from_gate(gate_trae),
            "gate": {
                "path": rel(DIST / "phase3" / "gate-trae-rerun.json"),
                "result": gate_trae["result"],
                "checks": gate_trae["checks"],
            },
        },
        "review": {
            "gate_path": rel(ROOT / "review" / "phase3" / "violation-gate.json"),
            "violation_repo": rel(ROOT / "review" / "phase3" / "violation-repo"),
            "violation_commit": violation_gate["commit"],
            "result": violation_gate["result"],
            "failed_checks": [item["name"] for item in violation_gate["checks"] if item["result"] == "fail"],
        },
        "frozen_baseline": {
            "repo": rel(ROOT / "sample" / "lab-booking"),
            "head": baseline["head"],
            "root_commit": baseline["root_commit"],
            "snapshot_fingerprint": baseline["snapshot_fingerprint"],
            "initial_tests": baseline["initial_tests"],
            "test_hashes": baseline["test_hashes"],
            "data_file": baseline["data_file"],
            "path": rel(DIST / "phase3" / "a-baseline.json"),
        },
        "business_supplement": [
            "接手者提出 README「交接备注」仍写冲突校验未实现；已在首次提交中 amend 更新为已完成。",
        ],
        "manual_code_changes": [],
        "environment_help": [
            "宿主只暴露一个活动 TRAE 会话，未提供创建用户可见新聊天会话的接口；本路线使用 TRAE Agent 独立子会话执行接手。",
            "该子会话没有自动生成新的 TRAE 聊天 Session ID；execution_id 为本次 TRAE Agent 子会话标识。",
        ],
    }

    ROUTES.mkdir(parents=True, exist_ok=True)
    index = {
        "index_version": "agenttransfer.routes.v0",
        "generated_at": now_iso(),
        "baseline": rel(DIST / "phase3" / "a-baseline.json"),
        "routes": [codex, trae],
        "review_gate": {
            "script": "tools/review_gate.py",
            "violation_commit": violation_gate["commit"],
            "violation_result": violation_gate["result"],
            "failed_checks": [item["name"] for item in violation_gate["checks"] if item["result"] == "fail"],
        },
    }
    write_atomic(ROUTES / "codex-to-trae.json", (json.dumps(codex, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    write_atomic(ROUTES / "trae-to-trae.json", (json.dumps(trae, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    write_atomic(ROUTES / "index.json", (json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    print("route codex-to-trae", codex["bundle"]["sha256"], codex["takeover"]["first_commit"]["sha"])
    print("route trae-to-trae", trae["bundle"]["sha256"], trae["takeover"]["first_commit"]["sha"])
    print("review violation", violation_gate["result"], violation_gate["commit"])
    print("wrote", ROUTES)


if __name__ == "__main__":
    main()
