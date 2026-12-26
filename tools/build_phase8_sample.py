"""Derive the phase-8 guard sample from the phase-2 lab-booking handoff.

The phase-2 sample directory stays untouched. This builder copies the readable
materials into `sample/lab-booking-guard/`, adds the guard contract fields
(`protected_paths` and one `ast_signature` assertion), recomputes the snapshot
fingerprint and exports `dist/lab-booking-guard.agenttransfer`.

The old `dist/lab-booking.agenttransfer` is never written by this script.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import agenttransfer  # noqa: E402
from at_common import (  # noqa: E402
    build_snapshot,
    now_iso,
    patch_metadata,
    read_untracked_files,
    repo_info,
    sha256_bytes,
    sha256_file,
    tagged_digest,
)

OLD_DIR = ROOT / "sample" / "lab-booking-handoff"
OLD_HANDOFF = OLD_DIR / "handoff.json"
REPO = ROOT / "sample" / "lab-booking"
NEW_DIR = ROOT / "sample" / "lab-booking-guard"
NEW_HANDOFF = NEW_DIR / "handoff.json"
SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
BUNDLE = ROOT / "dist" / "lab-booking-guard.agenttransfer"
PREVIEW = ROOT / "dist" / "phase8" / "preview-lab-booking-guard.json"

GUARD_HANDOFF_ID = "lab-booking-guard-v0-phase8"


def derive_handoff(old: dict) -> dict:
    """Return a deep-copied handoff with the phase-8 guard fields added."""
    handoff = json.loads(json.dumps(old, ensure_ascii=False))
    generated_at = now_iso()
    handoff["handoff_id"] = GUARD_HANDOFF_ID
    handoff["generated_at"] = generated_at
    handoff["generator"] = {
        "name": "AgentTransfer",
        "version": "0.6.0-phase8",
        "phase": "第八阶段：守卫编译器与提交拦截",
        "notes": "由 tools/build_phase8_sample.py 从第二阶段样例派生；业务现场不变，只增加守卫契约字段。",
    }

    task = handoff["current_task"]
    task["protected_paths"] = ["data/reservations.json"]
    task["verification"]["assertions"] = [
        {
            "assertion_id": "A-001",
            "kind": "ast_signature",
            "target": "app/booking.py",
            "function": "create_reservation",
            "params": ["instrument_id", "user", "start", "duration_minutes"],
            "defaults": {"duration_minutes": None},
            "rule_refs": ["R-003", "R-010"],
            "message": "公共接口签名不得改变",
        }
    ]
    for command in task["verification"]["commands"]:
        command["expected_contains"] = "OK"

    handoff["manifest"]["generated_from"] = "tools/build_phase8_sample.py @ " + generated_at
    handoff["notes"] = list(handoff.get("notes", [])) + [
        "第八阶段守卫样例：protected_paths 与 ast_signature 从本文件编译为 guard.json；数据现场与第二阶段一致。",
        "禁止调用/正则断言不在此样例硬造，由 tools/test_phase8_guard.py 的 tax.py 临时仓库证明。",
    ]
    return handoff


def write_materials(handoff: dict, staged_patch: bytes, unstaged_patch: bytes, selected: list[dict]) -> list[dict]:
    """Copy readable materials next to the new handoff and rebuild its manifest."""
    NEW_DIR.mkdir(parents=True, exist_ok=True)
    (NEW_DIR / "patches").mkdir(exist_ok=True)
    (NEW_DIR / "schema").mkdir(exist_ok=True)

    (NEW_DIR / "patches" / "staged.patch").write_bytes(staged_patch)
    (NEW_DIR / "patches" / "unstaged.patch").write_bytes(unstaged_patch)
    for item in selected:
        target = NEW_DIR / "selected-files" / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item["data"])
    (NEW_DIR / "schema" / "handoff.v0.schema.json").write_bytes(SCHEMA.read_bytes())

    manifest_files = [
        {
            "path": "schema/handoff.v0.schema.json",
            "role": "schema",
            "bytes": (NEW_DIR / "schema" / "handoff.v0.schema.json").stat().st_size,
            "sha256": sha256_file(NEW_DIR / "schema" / "handoff.v0.schema.json"),
            "present": True,
        },
        {
            "path": "patches/staged.patch",
            "role": "git_patch",
            "bytes": len(staged_patch),
            "sha256": sha256_bytes(staged_patch),
            "present": True,
        },
        {
            "path": "patches/unstaged.patch",
            "role": "git_patch",
            "bytes": len(unstaged_patch),
            "sha256": sha256_bytes(unstaged_patch),
            "present": True,
        },
    ]
    for item in selected:
        data = item["data"]
        manifest_files.append(
            {
                "path": "selected-files/" + item["path"],
                "role": "selected_file",
                "bytes": len(data),
                "sha256": sha256_bytes(data),
                "present": True,
            }
        )
    manifest_files.sort(key=lambda row: row["path"])

    digest = tagged_digest(manifest_files)
    handoff["manifest"]["files"] = manifest_files
    handoff["manifest"]["file_count"] = len(manifest_files)
    handoff["manifest"]["digest"] = digest
    handoff["delivery_checks"]["integrity"]["manifest_digest"] = digest
    handoff["delivery_checks"]["integrity"]["checked_at"] = now_iso()
    handoff["delivery_checks"]["integrity"]["detail"] = (
        f"清单 {len(manifest_files)} 个文件哈希与磁盘一致；handoff.json 为根文档，不纳入自引用清单。"
    )
    return manifest_files


def main() -> int:
    if not OLD_HANDOFF.is_file():
        raise SystemExit(f"旧样例缺失：{OLD_HANDOFF}；先运行 python tools/build_sample.py")
    if not (REPO / ".git").exists():
        raise SystemExit("sample repo missing; run git init first")

    old = json.loads(OLD_HANDOFF.read_text(encoding="utf-8"))
    handoff = derive_handoff(old)

    staged_patch, _staged_rows = patch_metadata(REPO, cached=True)
    unstaged_patch, _unstaged_rows = patch_metadata(REPO, cached=False)
    selected, _excluded = read_untracked_files(REPO, handoff)
    info = repo_info(REPO)

    if sha256_bytes(staged_patch) != handoff["git_scene"]["staged"]["patch_sha256"]:
        raise SystemExit("当前暂存区与旧 handoff 声明不一致；拒绝生成，请先核对样例仓库现场。")
    if sha256_bytes(unstaged_patch) != handoff["git_scene"]["unstaged"]["patch_sha256"]:
        raise SystemExit("当前未暂存区与旧 handoff 声明不一致；拒绝生成，请先核对样例仓库现场。")

    manifest_files = write_materials(handoff, staged_patch, unstaged_patch, selected)
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])
    handoff["git_scene"]["snapshot"] = {
        "fingerprint": snapshot["fingerprint"],
        "computed_at": snapshot["computed_at"],
        "covers": snapshot["covers"],
    }
    handoff["manifest"]["snapshot_fingerprint"] = snapshot["fingerprint"]

    NEW_HANDOFF.write_text(
        json.dumps(handoff, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    agenttransfer.validate_handoff_doc(handoff)

    PREVIEW.parent.mkdir(parents=True, exist_ok=True)
    rc = agenttransfer.cmd_preview(
        argparse.Namespace(repo=str(REPO), handoff=str(NEW_HANDOFF), out=str(PREVIEW))
    )
    if rc != 0:
        raise SystemExit(f"preview failed with exit {rc}")
    preview = json.loads(PREVIEW.read_text(encoding="utf-8"))
    rc = agenttransfer.cmd_export(
        argparse.Namespace(
            repo=str(REPO),
            handoff=str(NEW_HANDOFF),
            preview=str(PREVIEW),
            confirm=preview["snapshot"]["fingerprint"],
            target=str(BUNDLE),
            info=None,
        )
    )
    if rc != 0:
        raise SystemExit(f"export failed with exit {rc}")

    bundle = agenttransfer.read_bundle(BUNDLE)
    assertion = handoff["current_task"]["verification"]["assertions"][0]
    print("PHASE8 SAMPLE OK")
    print("handoff      ", NEW_HANDOFF)
    print("handoff id   ", handoff["handoff_id"])
    print("protected    ", handoff["current_task"]["protected_paths"])
    print("assertion    ", assertion["assertion_id"], assertion["kind"], assertion["target"], assertion["function"])
    print("manifest     ", handoff["manifest"]["digest"], f"({len(manifest_files)} files)")
    print("snapshot     ", handoff["git_scene"]["snapshot"]["fingerprint"])
    print("bundle       ", BUNDLE)
    print("bundle sha256", bundle["sha256"])
    print("bundle bytes ", bundle["bytes"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
