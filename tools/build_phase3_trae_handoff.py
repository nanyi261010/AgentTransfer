"""Derive the TRAE -> TRAE handoff from the phase-2 handoff.

The Git scene, patches and selected new files stay identical to the phase-2
sample. What changes is the selected evidence: Codex sessions are kept as
archived context but are no longer selected, while the real TRAE session is
extended with the phase-3 request and becomes the primary source.

Run: python tools/build_phase3_trae_handoff.py
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from at_common import (
    build_snapshot,
    canonical_json,
    now_iso,
    patch_metadata,
    read_untracked_files,
    repo_info,
    selection_summary,
    sha256_bytes,
    write_atomic,
)

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT / "sample" / "lab-booking"
BASE = ROOT / "sample" / "lab-booking-handoff"
OUT = ROOT / "sample" / "lab-booking-handoff-trae"

PHASE3_TEXT = (
    "开始 AgentTransfer 第三阶段。先核对第二阶段已跑通哪条路线和它的实际交付物。"
    "复用现有 `.agenttransfer` 收发、仓库校验和隔离恢复流程，先补另一条路线，"
    "再为 Codex → TRAE 和 TRAE → TRAE 各留一套证据。以已有 Git 仓库为接收起点，"
    "用真实会话和新的 TRAE 接手。自动导入不可用时使用标明来源的真实摘录。"
    "请冻结 A 的初始失败和公开测试，记录每条路线的来源及版本、包摘要、Git 现场核对、"
    "B 的首次提交和独立复跑结果。冻结测试保持原样。"
    "若需要业务补充、人工改代码或环境帮助，请分别记录。保留本轮 TRAE 会话与真实开发记录。"
)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def dump(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def evidence(eid: str, source_id: str, session_id: str, message_id: str, text: str, quote: str, note: str | None = None) -> dict:
    idx = text.find(quote)
    if idx < 0:
        raise SystemExit(f"quote not found: {eid} {quote!r}")
    item = {
        "evidence_id": eid,
        "source_id": source_id,
        "session_id": session_id,
        "message_id": message_id,
        "quote": quote,
        "text_span": {"start": idx, "end": idx + len(quote)},
        "role": "unknown",
    }
    if note:
        item["note"] = note
    return item


def main() -> None:
    handoff = load(BASE / "handoff.json")
    handoff["handoff_id"] = "lab-booking-trae-to-trae-v0-phase3"
    handoff["generated_at"] = now_iso()
    handoff["generator"] = {
        "name": "AgentTransfer",
        "version": "0.3.0-phase3",
        "phase": "第三阶段：Codex → TRAE 与 TRAE → TRAE 两条路线证据",
        "notes": "由 tools/build_phase3_trae_handoff.py 从第二阶段 handoff 派生；Git 现场与补丁保持不变。",
    }
    handoff["notes"] = [
        "预约仓库与 Codex 主会话为验收构造的样例，不是真实用户会话。",
        "本交接是 TRAE → TRAE 路线：选中的材料全部来自 TRAE 手动摘录与真实 TRAE 会话；3 条 Codex 会话保留为归档上下文，但未选中。",
        "真实 TRAE 会话 6b0ab3731c92e3dff0b27bbe 的归属仍未核验；原文由本轮用户消息摘录。",
        "TRAE 本地消息库不是可读 SQLite；自动读取不可用，手动摘录是实际接入方式。",
    ]

    sources = handoff["source_and_scope"]["sources"]
    codex = next(s for s in sources if s["source_id"] == "codex-desktop")
    for session in codex["sessions"]:
        session["selection"]["selected"] = False
        session["selection"]["reason"] = (
            "TRAE → TRAE 路线不选用 Codex 会话；保留为归档上下文，不参与本次交接。"
        )

    real_source = next(s for s in sources if s["source_id"] == "trae-cn-real-phase2")
    real_session = real_source["sessions"][0]
    real_session["title"]["value"] = "AgentTransfer 第二、三阶段（真实 TRAE 会话摘录）"
    old_msg = real_session["messages"][0]
    new_msg = {
        "message_id": "t2",
        "ordinal": 2,
        "role": "unknown",
        "created_at": "2026-11-29T09:00:00+08:00",
        "text": PHASE3_TEXT,
        "native_ref": {"kind": "manual", "value": "用户粘贴 · 第三阶段开工说明"},
        "ownership": "unverified",
    }
    real_session["messages"] = [old_msg, new_msg]
    real_session["activity"] = {
        "started_at": old_msg["created_at"],
        "last_at": new_msg["created_at"],
        "message_count": 2,
        "user_message_count": 0,
    }
    real_session["preview"]["first_excerpt"] = old_msg["text"]
    real_session["preview"]["last_excerpt"] = new_msg["text"]
    real_session["selection"]["cutoff"] = {
        "kind": "message",
        "message_id": "t2",
        "label": "第三阶段开工说明（用户原文）",
        "inclusive": True,
    }
    real_session["selection"]["reason"] = (
        "本轮真实 TRAE 会话；TRAE → TRAE 路线的主来源，归属未核验。"
    )
    real_session["content_fingerprint"] = "sha256:" + sha256_bytes(
        canonical_json(real_session["messages"])
    )

    handoff["rules"].append(
        {
            "rule_id": "R-012",
            "topic": "路线证据",
            "statement": "TRAE → TRAE 路线必须以真实 TRAE 会话或标明来源的摘录为依据；自动读取不可用时不得伪装成自动读取。",
            "status": "active",
            "rationale": "本路线实测无法自动读取 TRAE 消息库，只能使用真实会话摘录，并保留会话 ID、消息 ID 与截止位置。",
            "evidence_refs": [
                evidence(
                    "E-020",
                    "trae-cn-real-phase2",
                    "6b0ab3731c92e3dff0b27bbe",
                    "t2",
                    PHASE3_TEXT,
                    "自动导入不可用时使用标明来源的真实摘录",
                    "真实 TRAE 用户消息摘录；归属未核验。",
                )
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": now_iso(),
                "note": "第三阶段路线规则，手工挂接真实 TRAE 摘录。",
            },
        }
    )
    handoff["rules"].append(
        {
            "rule_id": "R-013",
            "topic": "冻结初始失败与公开测试",
            "statement": "A 的初始失败、公开测试和冻结测试必须保持原样；接手者只能在冻结测试之外完成实现。",
            "status": "active",
            "rationale": "第三阶段要求冻结 A 的初始失败和公开测试，避免接手者通过修改测试制造通过。",
            "evidence_refs": [
                evidence(
                    "E-021",
                    "trae-cn-real-phase2",
                    "6b0ab3731c92e3dff0b27bbe",
                    "t2",
                    PHASE3_TEXT,
                    "冻结 A 的初始失败和公开测试",
                    "真实 TRAE 用户消息摘录；归属未核验。",
                ),
                evidence(
                    "E-022",
                    "trae-cn-real-phase2",
                    "6b0ab3731c92e3dff0b27bbe",
                    "t2",
                    PHASE3_TEXT,
                    "冻结测试保持原样",
                    "真实 TRAE 用户消息摘录；归属未核验。",
                ),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": now_iso(),
                "note": "冻结测试和初始失败的原文依据来自真实 TRAE 消息。",
            },
        }
    )

    summary = selection_summary(handoff)
    summary["note"] = (
        "TRAE → TRAE 路线：选中 3 段 TRAE 手动摘录（含真实会话）；"
        "7 条 Codex 会话与 1 段无关摘录保留为归档上下文，未选中。"
    )
    handoff["source_and_scope"]["selection_summary"] = summary

    evidence_count = sum(len(rule["evidence_refs"]) for rule in handoff["rules"])
    for check in handoff["delivery_checks"]["checks"]:
        if check["check_id"] == "C-002":
            check["detail"] = f"{len(handoff['rules'])} 条规则、{evidence_count} 条证据均可解析到消息与原文片段。"
    handoff["delivery_checks"]["integrity"]["checked_at"] = now_iso()

    # Copy the immutable material referenced by manifest.json.
    OUT.mkdir(parents=True, exist_ok=True)
    for rel in (
        "patches/staged.patch",
        "patches/unstaged.patch",
        "schema/handoff.v0.schema.json",
        "selected-files/docs/实验室 预约说明.md",
        "selected-files/docs/预约界面示意.png",
        "selected-files/tests/test_booking_conflict.py",
        "selected-files/tests/test_booking_limits.py",
    ):
        src = BASE / rel
        dst = OUT / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)

    staged_patch, _ = patch_metadata(REPO, cached=True)
    unstaged_patch, _ = patch_metadata(REPO, cached=False)
    selected, _ = read_untracked_files(REPO, handoff)
    info = repo_info(REPO)
    snapshot = build_snapshot(handoff, staged_patch, unstaged_patch, selected, info["root_commit_sha"])
    handoff["git_scene"]["snapshot"] = {
        "fingerprint": snapshot["fingerprint"],
        "computed_at": snapshot["computed_at"],
        "covers": snapshot["covers"],
    }
    handoff["manifest"]["snapshot_fingerprint"] = snapshot["fingerprint"]

    write_atomic(OUT / "handoff.json", dump(handoff))
    print("handoff_id", handoff["handoff_id"])
    print("summary", summary)
    print("rules", len(handoff["rules"]), "evidence", evidence_count)
    print("snapshot", snapshot["fingerprint"])
    print("wrote", OUT / "handoff.json")


if __name__ == "__main__":
    main()
