"""Build the phase-1 lab-booking handoff sample from the real sample repository.

Outputs:
  sample/lab-booking-handoff/handoff.json
  sample/lab-booking-handoff/patches/{staged,unstaged}.patch
  sample/lab-booking-handoff/schema/handoff.v0.schema.json
  sample/lab-booking-handoff/selected-files/tests/test_booking_limits.py
  app/assets/data.js

The page reads app/assets/data.js, which is generated from the same JSON.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

from at_common import (
    build_snapshot,
    canonical_json as _canonical_json,
    normalize_remote,
    patch_metadata,
    repo_info,
    selection_summary,
    sha256_bytes,
)

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT / "sample" / "lab-booking"
OUT = ROOT / "sample" / "lab-booking-handoff"
SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
APP_DATA = ROOT / "app" / "assets" / "data.js"
TZ = timezone(timedelta(hours=8))


def run_git(*args: str) -> str:
    proc = subprocess.run(
        [
            "git",
            "-c", "core.quotepath=false",
            "-c", "core.autocrlf=false",
            "-c", "color.ui=false",
            *args,
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def parse_numstat(*args: str) -> dict[str, tuple[int, int]]:
    result = {}
    for line in run_git(*args).splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, deleted, path = parts
        result[path] = (
            int(added) if added.isdigit() else 0,
            int(deleted) if deleted.isdigit() else 0,
        )
    return result


def parse_name_status(*args: str) -> list[dict]:
    rows = []
    for line in run_git(*args).splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        code = parts[0]
        path = parts[-1]
        kind = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}.get(code[:1], "modified")
        rows.append({"path": path, "change_type": kind, "is_chinese_path": any(ord(c) > 127 for c in path)})
    return rows


def msg(mid, ordinal, role, ts, text, kind="rollout_ordinal", value=None, ownership=None):
    item = {
        "message_id": mid,
        "ordinal": ordinal,
        "role": role,
        "created_at": ts,
        "text": text,
        "native_ref": {"kind": kind, "value": value or str(ordinal)},
    }
    if ownership:
        item["ownership"] = ownership
    return item


# ---------------------------------------------------------------------------
# Illustrative transcripts (marked sample=true at the top level)
# ---------------------------------------------------------------------------
A_ID = "01a2c9f0-4a10-7a21-9d31-0a1b2c3d4e01"
B_ID = "01a2d1b2-5c20-7b32-8e42-1b2c3d4e5f02"
C_ID = "01a2e8f1-9a70-7f87-b197-6f7a8b9c0d07"
UNKNOWN_ID = "01a2e3c4-6d30-7c43-9f53-2c3d4e5f6a03"
RENAMED_ID = "01a2b7a0-3e40-7d54-8a64-3d4e5f6a7b04"
NOTITLE_ID = "01a2f5d6-7e50-7e65-9b75-4e5f6a7b8c05"
UNRELATED_ID = "01a2a1b2-8f60-7f76-ac86-5f6a7b8c9d06"
REAL_TRAE_ID = "6b0ab3731c92e3dff0b27bbe"

A_MSGS = [
    msg("m1", 1, "user", "2026-11-20T10:12:00+08:00",
        "开始做实验室仪器预约。先按 90 分钟实现默认时长，单次最长 120 分钟。"),
    msg("m2", 2, "assistant", "2026-11-20T10:13:00+08:00",
        "已按 90 分钟默认值实现，超过 120 分钟会拒绝。是否要把历史预约也统一改成 120 分钟？"),
    msg("m3", 3, "user", "2026-11-20T10:16:00+08:00",
        "不要动历史预约，已审批的记录保持原样。只改 app/ 和 tests/，data/reservations.json 不要动。"),
    msg("m4", 4, "user", "2026-11-20T10:18:00+08:00",
        "create_reservation 的接口签名别改，后面还有别的模块在调用。"),
    msg("m5", 5, "assistant", "2026-11-20T10:20:00+08:00",
        "明白：接口签名保持不变，历史预约不改。"),
    msg("m6", 6, "user", "2026-11-20T10:31:00+08:00",
        "先这样，我后面再看看。"),
]

B_MSGS = [
    msg("m1", 1, "user", "2026-11-22T15:40:00+08:00",
        "把新预约的默认时长改成 120 分钟，已审批的历史预约还是不要动。"),
    msg("m2", 2, "assistant", "2026-11-22T15:41:00+08:00",
        "会把默认值改为 120，历史记录不改。"),
    msg("m3", 3, "user", "2026-11-22T15:46:00+08:00",
        "超过 120 分钟的预约要拒绝，121 分钟不行。"),
    msg("m4", 4, "assistant", "2026-11-22T15:48:00+08:00",
        "已加入上限校验。"),
    msg("m5", 5, "user", "2026-11-22T15:52:00+08:00",
        "接口签名保持 create_reservation(instrument_id, user, start, duration_minutes=None) 不变。"),
    msg("m6", 6, "assistant", "2026-11-22T15:54:00+08:00",
        "接口签名未变。"),
    msg("m7", 7, "user", "2026-11-22T16:02:00+08:00",
        "有个问题：周末的预约要不要也默认 120？先记着，还没定。"),
]

C_MSGS = [
    msg("m1", 1, "user", "2026-11-25T09:10:00+08:00",
        "同一台仪器不能有两个时间重叠的预约；已审批和待审批都算占用，首尾相接可以。"),
    msg("m2", 2, "assistant", "2026-11-25T09:12:00+08:00",
        "会把冲突校验加到 create_reservation；默认值和接口签名不动。"),
    msg("m3", 3, "user", "2026-11-25T09:15:00+08:00",
        "先写冻结测试 tests/test_booking_conflict.py，我还没实现，当前应该失败。"),
    msg("m4", 4, "assistant", "2026-11-25T09:17:00+08:00",
        "测试已写好：重叠拒绝、首尾相接允许、不同仪器允许、历史已审批占用。"),
]

REAL_TRAE_MSGS = [
    msg(
        "t1", 1, "unknown", "2026-11-28T19:05:00+08:00",
        "接着做 AgentTransfer 的第二阶段。沿用已完成的会话选择页、接手卡和预约案例。"
        "发送端先预览（生成快照指纹防漂移），确认时重算比对并导出实际的 .agenttransfer 文件"
        "（禁用 core.quotepath 并保留二进制/原始字节，写入暂存文件并重读校验后再落盘）。"
        "接收方手上已有 Git 仓库，打开交接先只读校验并看卡片，再优先按根提交与源基线核对仓库身份和改动。"
        "现场完全一致且无多余改动就用现有目录；否则在原仓库外用 git worktree add --detach 建隔离工作区，"
        "按「暂存（--index）→ 未暂存 → 选中新文件」顺序恢复并逐层复核，失败时自动清理残留工作区、保护 B 的原目录。"
        "同时把可读的接手卡与证据解包到不污染 git status 的明确路径，供接手指令引用。"
        "请用真实的 TRAE 新会话完成一条接手路线，在不修改冻结测试的前提下交付实际文件、恢复核对结果、首次提交和测试结果。"
        "自动读取如果暂时不可用，用标明来源的真实摘录先完成接手。请保留这轮 TRAE 开发记录。",
        "manual", "用户粘贴 · 第二阶段开工说明", "unverified",
    ),
]

MANUAL_90_MSGS = [
    msg("t1", 1, "unknown", "2026-11-21T09:20:00+08:00",
        "TRAE 摘录：先按 90 分钟做默认值，最长 120。", "manual", "粘贴摘录第 1 段", "unverified"),
    msg("t2", 2, "unknown", "2026-11-21T09:21:00+08:00",
        "历史预约不要动，接口签名别改。", "manual", "粘贴摘录第 2 段", "unverified"),
    msg("t3", 3, "unknown", "2026-11-21T09:22:00+08:00",
        "好，先这样。", "manual", "粘贴摘录第 3 段", "unverified"),
]

MANUAL_120_MSGS = [
    msg("t1", 1, "unknown", "2026-11-23T11:05:00+08:00",
        "TRAE 摘录：把默认时长改成 120 分钟。", "manual", "粘贴摘录第 1 段", "unverified"),
    msg("t2", 2, "unknown", "2026-11-23T11:06:00+08:00",
        "最多 120，121 要拒绝。", "manual", "粘贴摘录第 2 段", "unverified"),
    msg("t3", 3, "unknown", "2026-11-23T11:07:00+08:00",
        "历史预约保持原样。", "manual", "粘贴摘录第 3 段", "unverified"),
    msg("t4", 4, "unknown", "2026-11-23T11:08:00+08:00",
        "周末范围还没定，先记着。", "manual", "粘贴摘录第 4 段", "unverified"),
]

UNRELATED_MSGS = [
    msg("u1", 1, "unknown", "2026-11-21T14:10:00+08:00",
        "TRAE 摘录：报销单导出格式调整。", "manual", "粘贴摘录第 1 段", "unverified"),
    msg("u2", 2, "unknown", "2026-11-21T14:11:00+08:00",
        "列名改成大写。", "manual", "粘贴摘录第 2 段", "unverified"),
]

RENAMED_MSGS = [
    msg("m1", 1, "user", "2026-11-24T09:10:00+08:00",
        "实验室仪器预约的默认时长最后是 120 吧？"),
    msg("m2", 2, "assistant", "2026-11-24T09:11:00+08:00",
        "是的，默认 120，历史预约不改。"),
    msg("m3", 3, "user", "2026-11-24T09:12:00+08:00",
        "好，确认一下。"),
]

NOTITLE_MSGS = [
    msg("m1", 1, "user", "2026-11-24T18:20:00+08:00",
        "实验室仪器预约的默认时长最后是 120 吧？"),
    msg("m2", 2, "assistant", "2026-11-24T18:21:00+08:00",
        "对，120。历史别动。"),
]

UNRELATED_PROJECT_MSGS = [
    msg("m1", 1, "user", "2026-11-21T09:00:00+08:00",
        "报销单导出后列名不对，帮我看看。"),
    msg("m2", 2, "assistant", "2026-11-21T09:01:00+08:00",
        "先检查导出模板的列名映射。"),
    msg("m3", 3, "user", "2026-11-21T09:05:00+08:00",
        "好的，先改模板。"),
]

MSG_INDEX: dict[tuple[str, str], str] = {}
MSG_ROLE_INDEX: dict[tuple[str, str], str] = {}
for sid, msgs in [
    (A_ID, A_MSGS), (B_ID, B_MSGS), (C_ID, C_MSGS),
    ("trae-import-90min", MANUAL_90_MSGS),
    ("trae-import-120min", MANUAL_120_MSGS),
    ("trae-import-unrelated", UNRELATED_MSGS),
    (REAL_TRAE_ID, REAL_TRAE_MSGS),
    (RENAMED_ID, RENAMED_MSGS), (NOTITLE_ID, NOTITLE_MSGS),
    (UNRELATED_ID, UNRELATED_PROJECT_MSGS),
]:
    for m in msgs:
        MSG_INDEX[(sid, m["message_id"])] = m["text"]
        MSG_ROLE_INDEX[(sid, m["message_id"])] = m["role"]


def evidence(eid, source_id, session_id, message_id, quote, supplementary=False, note=None):
    text = MSG_INDEX[(session_id, message_id)]
    idx = text.find(quote)
    if idx < 0:
        raise SystemExit(f"quote not found: {eid} {session_id}/{message_id}: {quote!r}")
    item = {
        "evidence_id": eid,
        "source_id": source_id,
        "session_id": session_id,
        "message_id": message_id,
        "quote": quote,
        "text_span": {"start": idx, "end": idx + len(quote)},
        "role": MSG_ROLE_INDEX[(session_id, message_id)],
    }
    if supplementary:
        item["supplementary"] = True
        item["note"] = note or "手工摘录，归属未核验；仅作补充审阅。"
    return item


def fingerprint(msgs) -> str:
    return "sha256:" + sha256_bytes(canonical_json(msgs))


def auto_session(
    sid, title, previous, is_dup, started, last, msgs, first_user, last_user,
    project_status, project_method, matched_path, git_sha, selected, previewed,
    reason, title_origin="native", missing=None,
):
    project_link = {
        "status": project_status,
        "method": project_method,
        "matched_path": matched_path,
        "detail": (
            "cwd 前缀与项目根一致；基线提交可由 git 核对。"
            if project_status == "verified"
            else ("cwd 缺失，无法核实归属。" if project_status == "unknown" else "用户声明归属，未核验。")
        ),
    }
    if git_sha:
        project_link["git_sha"] = git_sha
    return {
        "session_id": sid,
        "id_kind": "native",
        "title": {
            "value": title,
            "origin": title_origin,
            "previous_value": previous,
            "is_duplicate": is_dup,
        },
        "activity": {
            "started_at": started,
            "last_at": last,
            "message_count": len(msgs),
            "user_message_count": sum(1 for m in msgs if m["role"] == "user"),
        },
        "project_link": project_link,
        "preview": {
            "role_verified": True,
            "first_user_message": first_user,
            "last_user_message": last_user,
            "first_excerpt": None,
            "last_excerpt": None,
        },
        "selection": {
            "selected": selected,
            "previewed": previewed,
            "cutoff": {"kind": "session_end", "inclusive": True},
            "reason": reason,
        },
        "completeness": {"truncated": False, "missing": missing or []},
        "content_fingerprint": fingerprint(msgs),
        "messages": msgs,
    }


def manual_session(sid, title, msgs, cutoff_message_id, cutoff_label, selected, previewed, reason):
    if cutoff_message_id:
        cutoff = {
            "kind": "message",
            "message_id": cutoff_message_id,
            "label": cutoff_label,
            "inclusive": True,
        }
    else:
        cutoff = {"kind": "none", "inclusive": False}
    return {
        "session_id": sid,
        "id_kind": "derived",
        "title": {
            "value": title,
            "origin": "user",
            "previous_value": None,
            "is_duplicate": False,
        },
        "activity": {
            "started_at": msgs[0]["created_at"],
            "last_at": msgs[-1]["created_at"],
            "message_count": len(msgs),
            "user_message_count": 0,
        },
        "project_link": {
            "status": "unverified",
            "method": "user_declared",
            "matched_path": "",
            "detail": "用户粘贴的摘录；未核验项目归属、角色和原消息时间。",
        },
        "preview": {
            "role_verified": False,
            "first_user_message": None,
            "last_user_message": None,
            "first_excerpt": msgs[0]["text"],
            "last_excerpt": msgs[-1]["text"],
        },
        "selection": {
            "selected": selected,
            "previewed": previewed,
            "cutoff": cutoff,
            "reason": reason,
        },
        "completeness": {
            "truncated": True,
            "missing": ["原消息时间", "角色", "会话真实标题", "项目归属证明"],
        },
        "content_fingerprint": fingerprint(msgs),
        "messages": msgs,
    }


def main():
    if not (REPO / ".git").exists():
        raise SystemExit("sample repo missing; run git init first")

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "patches").mkdir(exist_ok=True)
    (OUT / "schema").mkdir(exist_ok=True)
    (OUT / "selected-files" / "tests").mkdir(parents=True, exist_ok=True)
    APP_DATA.parent.mkdir(parents=True, exist_ok=True)

    baseline_sha = run_git("rev-parse", "HEAD").strip()
    baseline_short = run_git("rev-parse", "--short=7", "HEAD").strip()
    baseline_subject = run_git("show", "-s", "--format=%s", "HEAD").strip()
    baseline_time = run_git("show", "-s", "--format=%cI", "HEAD").strip()
    branch = run_git("branch", "--show-current").strip()
    info = repo_info(REPO)
    remote_url = info["remote"]
    remote_normalized = info["remote_normalized"]

    staged_patch, staged_files = patch_metadata(REPO, cached=True)
    unstaged_patch, unstaged_files = patch_metadata(REPO, cached=False)
    staged_path = OUT / "patches" / "staged.patch"
    unstaged_path = OUT / "patches" / "unstaged.patch"
    staged_path.write_bytes(staged_patch)
    unstaged_path.write_bytes(unstaged_patch)

    staged_num = parse_numstat("diff", "--cached", "--numstat")
    unstaged_num = parse_numstat("diff", "--numstat")
    for row in staged_files:
        add, delete = staged_num.get(row["path"], (0, 0))
        row["additions"], row["deletions"] = add, delete
    for row in unstaged_files:
        add, delete = unstaged_num.get(row["path"], (0, 0))
        row["additions"], row["deletions"] = add, delete

    selected_untracked = [
        "tests/test_booking_limits.py",
        "tests/test_booking_conflict.py",
        "docs/实验室 预约说明.md",
        "docs/预约界面示意.png",
    ]
    excluded_untracked = ["scratch/试用记录.md"]

    selected_entries = []
    selected_manifest = []
    untracked_rows = []
    for rel in selected_untracked:
        src = REPO / rel
        if not src.exists():
            raise SystemExit(f"selected untracked file missing: {rel}")
        data = src.read_bytes()
        dst = OUT / "selected-files" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        selected_entries.append({"path": rel, "data": data})
        selected_manifest.append(
            {
                "path": "selected-files/" + rel,
                "role": "selected_file",
                "bytes": len(data),
                "sha256": sha256_bytes(data),
                "present": True,
            }
        )
        untracked_rows.append(
            {
                "path": rel,
                "bytes": len(data),
                "sha256": sha256_bytes(data),
                "selected": True,
                "content_ref": "selected-files/" + rel,
            }
        )
    for rel in excluded_untracked:
        src = REPO / rel
        if not src.exists():
            raise SystemExit(f"excluded untracked file missing: {rel}")
        data = src.read_bytes()
        untracked_rows.append(
            {
                "path": rel,
                "bytes": len(data),
                "sha256": sha256_bytes(data),
                "selected": False,
                "content_ref": "excluded/" + rel,
                "excluded_reason": "A 未选择；不进入交接包，也不会出现在 B 的工作区。",
            }
        )

    shutil.copyfile(SCHEMA, OUT / "schema" / "handoff.v0.schema.json")

    manifest_files = [
        {
            "path": "schema/handoff.v0.schema.json",
            "role": "schema",
            "bytes": (OUT / "schema" / "handoff.v0.schema.json").stat().st_size,
            "sha256": sha256_file(OUT / "schema" / "handoff.v0.schema.json"),
            "present": True,
        },
        {
            "path": "patches/staged.patch",
            "role": "git_patch",
            "bytes": staged_path.stat().st_size,
            "sha256": sha256_file(staged_path),
            "present": True,
        },
        {
            "path": "patches/unstaged.patch",
            "role": "git_patch",
            "bytes": unstaged_path.stat().st_size,
            "sha256": sha256_file(unstaged_path),
            "present": True,
        },
        *selected_manifest,
    ]
    manifest_files.sort(key=lambda item: item["path"])
    manifest_digest = "sha256:" + sha256_bytes(canonical_json(manifest_files))

    now = now_iso()
    generated_at = now
    checked_at = now

    sources = [
        {
            "source_id": "codex-desktop",
            "tool": "Codex",
            "product": "Codex 桌面端",
            "version": "26.1120.6357.0",
            "runtime_version": "codex-cli 0.171.0-alpha.13.2",
            "distribution": "international",
            "mode": "desktop",
            "access": {
                "method": "auto_read",
                "adapter": "codex-state-sqlite-v1 + rollout-jsonl-v1",
                "adapter_status": "verified",
                "read_only": True,
                "storage_locations": [
                    "%USERPROFILE%\\.codex\\state_5.sqlite",
                    "%USERPROFILE%\\.codex\\thread_history_1.sqlite",
                    "%USERPROFILE%\\.codex\\sessions\\YYYY\\MM\\DD\\rollout-*.jsonl[.zst]",
                    "%USERPROFILE%\\.codex\\session_index.jsonl"
                ],
                "verified_fields": [
                    "stable_session_id",
                    "title",
                    "cwd",
                    "git_sha",
                    "git_branch",
                    "created_at",
                    "updated_at",
                    "first_user_message",
                    "role_preserving_messages",
                    "turn_boundaries"
                ],
                "limitations": [
                    "Codex 本地格式不是公开稳定接口；适配器按 state_5.sqlite 列与 rollout 版本校验，失败时降级为手动导入。",
                    "运行中的 .codex 文件可能被占用；只做只读快照/共享读，不写入。",
                    "桌面端与 CLI 共用 .codex；按 originator 与 cli_version 区分运行模式。",
                    "标题可能为空、重复或被附件前言污染；必须结合预览、活动时间与稳定会话 ID 辨认。"
                ]
            },
            "sessions": [
                auto_session(
                    A_ID, "实验室仪器预约", None, True,
                    "2026-11-20T10:12:00+08:00", "2026-11-20T10:31:00+08:00",
                    A_MSGS,
                    "开始做实验室仪器预约。先按 90 分钟实现默认时长，单次最长 120 分钟。",
                    "先这样，我后面再看看。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    True, True,
                    "90 分钟初版与历史/接口约束来源；已被后续 120 分钟会话取代默认值。",
                ),
                auto_session(
                    B_ID, "实验室仪器预约", None, True,
                    "2026-11-22T15:40:00+08:00", "2026-11-22T16:02:00+08:00",
                    B_MSGS,
                    "把新预约的默认时长改成 120 分钟，已审批的历史预约还是不要动。",
                    "有个问题：周末的预约要不要也默认 120？先记着，还没定。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    True, True,
                    "120 分钟变更、121 上限与周末待确认项来源。",
                ),
                auto_session(
                    C_ID, "同一仪器预约冲突", None, False,
                    "2026-11-25T09:10:00+08:00", "2026-11-25T09:17:00+08:00",
                    C_MSGS,
                    "同一台仪器不能有两个时间重叠的预约；已审批和待审批都算占用，首尾相接可以。",
                    "先写冻结测试 tests/test_booking_conflict.py，我还没实现，当前应该失败。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    True, True,
                    "冲突规则与冻结验收测试来源；A 尚未实现，是本次接手的剩余任务。",
                ),
                auto_session(
                    UNKNOWN_ID, "实验室仪器预约", None, True,
                    "2026-11-23T10:05:00+08:00", "2026-11-23T10:09:00+08:00",
                    [
                        msg("m1", 1, "user", "2026-11-23T10:05:00+08:00",
                            "实验室仪器预约的默认时长是 90 还是 120？"),
                        msg("m2", 2, "assistant", "2026-11-23T10:06:00+08:00",
                            "从当前仓库看是 90，但历史会话里有人改过 120。"),
                        msg("m3", 3, "user", "2026-11-23T10:08:00+08:00",
                            "先别动，我去确认一下。"),
                    ],
                    "实验室仪器预约的默认时长是 90 还是 120？",
                    "先别动，我去确认一下。",
                    "unknown", "none", "", None,
                    False, False,
                    "项目归属不明，保留在未确认分组，等待发送者确认。",
                    missing=["cwd", "git_sha"],
                ),
                auto_session(
                    RENAMED_ID, "实验室仪器预约（规则确认）", "预约系统", True,
                    "2026-11-24T09:10:00+08:00", "2026-11-24T09:12:00+08:00",
                    RENAMED_MSGS,
                    "实验室仪器预约的默认时长最后是 120 吧？",
                    "好，确认一下。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    False, False,
                    "标题已变更（原：预约系统）；预览内容相关，但 v0 只纳入两次主会话。",
                ),
                auto_session(
                    NOTITLE_ID, None, None, False,
                    "2026-11-24T18:20:00+08:00", "2026-11-24T18:21:00+08:00",
                    NOTITLE_MSGS,
                    "实验室仪器预约的默认时长最后是 120 吧？",
                    "对，120。历史别动。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    False, False,
                    "标题缺失；按来源工具、活动时间与首末用户消息辨认，未纳入 v0。",
                    title_origin="none",
                ),
                auto_session(
                    UNRELATED_ID, "报销单导出修复", None, False,
                    "2026-11-21T09:00:00+08:00", "2026-11-21T09:05:00+08:00",
                    UNRELATED_PROJECT_MSGS,
                    "报销单导出后列名不对，帮我看看。",
                    "好的，先改模板。",
                    "verified", "cwd_prefix", "sample/lab-booking", baseline_short,
                    False, False,
                    "同项目但与本任务无关；验证第三条无关会话不会被误选。",
                ),
            ],
        },
        {
            "source_id": "trae-cn-manual",
            "tool": "TRAE",
            "product": "TRAE CN（IDE）",
            "version": "3.4.25",
            "runtime_version": "VS Code base 1.107.1",
            "distribution": "cn",
            "mode": "ide_chat",
            "access": {
                "method": "user_excerpt",
                "adapter_status": "unavailable",
                "read_only": True,
                "storage_locations": [
                    "%APPDATA%\\Trae CN\\User\\globalStorage\\state.vscdb",
                    "%APPDATA%\\Trae CN\\User\\workspaceStorage\\<hash>\\state.vscdb",
                    "%APPDATA%\\Trae CN\\ModularData\\ai-agent\\database.db",
                    "%USERPROFILE%\\.trae-cn\\"
                ],
                "verified_fields": [
                    "workspace_path",
                    "last_active_session_id",
                    "session_agent_map"
                ],
                "limitations": [
                    "database.db 头部不是 SQLite 格式，不是可读的明文消息库；无法读取消息原文、标题与消息时间。",
                    "state.vscdb 只能读到最近会话 ID、session-agent 映射与工作区路径，不能列出完整会话。",
                    "本机 TRAE CN 3.4.25 实测不具备可用的本机会话列表自动读取；按手动导入/摘录处理。",
                    "摘录的角色与归属未核验；截止位置由用户选定。"
                ]
            },
            "sessions": [
                manual_session(
                    "trae-import-90min", "TRAE 摘录 · 90 分钟版本",
                    MANUAL_90_MSGS, "t2", "第 2 段摘录（历史预约不要动，接口签名别改）",
                    True, True,
                    "手工摘录，归属未核验；用于补充 90 分钟初版约束。",
                ),
                manual_session(
                    "trae-import-120min", "TRAE 摘录 · 120 分钟版本",
                    MANUAL_120_MSGS, "t3", "第 3 段摘录（历史预约保持原样）",
                    True, True,
                    "手工摘录，归属未核验；用于补充 120 分钟与上限规则。",
                ),
                manual_session(
                    "trae-import-unrelated", "TRAE 摘录 · 报销单导出",
                    UNRELATED_MSGS, None, "",
                    False, True,
                    "与预约任务无关，已剔除；不纳入交接。",
                ),
            ],
        },
        {
            "source_id": "trae-cn-real-phase2",
            "tool": "TRAE",
            "product": "TRAE CN（IDE，真实开发会话）",
            "version": "3.4.25",
            "runtime_version": "VS Code base 1.107.1",
            "distribution": "cn",
            "mode": "ide_chat",
            "access": {
                "method": "user_excerpt",
                "adapter_status": "unavailable",
                "read_only": True,
                "storage_locations": [
                    "%APPDATA%\\Trae CN\\User\\globalStorage\\state.vscdb",
                    "%APPDATA%\\Trae CN\\User\\workspaceStorage\\<hash>\\state.vscdb",
                    "%APPDATA%\\Trae CN\\ModularData\\ai-agent\\database.db"
                ],
                "verified_fields": [
                    "workspace_path",
                    "last_active_session_id",
                    "workspace_project_id"
                ],
                "limitations": [
                    "消息库不是可读的明文 SQLite；正文由用户在本轮会话中提供，按摘录保存。",
                    "会话属于 AgentTransfer 开发仓库（项目 ID 6b0ab35a1c92e3dff0b27bbc），不是预约样例仓库。",
                    "摘录的角色、消息时间与项目归属未核验；截止位置由用户选定。"
                ]
            },
            "sessions": [
                {
                    "session_id": REAL_TRAE_ID,
                    "id_kind": "native",
                    "title": {
                        "value": "AgentTransfer 第二阶段（真实 TRAE 会话摘录）",
                        "origin": "user",
                        "previous_value": None,
                        "is_duplicate": False,
                    },
                    "activity": {
                        "started_at": "2026-11-28T18:56:51+08:00",
                        "last_at": "2026-11-28T19:53:22+08:00",
                        "message_count": 1,
                        "user_message_count": 0,
                    },
                    "project_link": {
                        "status": "unverified",
                        "method": "user_declared",
                        "matched_path": "",
                        "detail": "真实 TRAE 会话属于 AgentTransfer 开发仓库（项目 ID 6b0ab35a1c92e3dff0b27bbc），不是预约样例仓库；仅作来源路线与开发记录证据。",
                    },
                    "preview": {
                        "role_verified": False,
                        "first_user_message": None,
                        "last_user_message": None,
                        "first_excerpt": REAL_TRAE_MSGS[0]["text"],
                        "last_excerpt": REAL_TRAE_MSGS[0]["text"],
                    },
                    "selection": {
                        "selected": True,
                        "previewed": True,
                        "cutoff": {
                            "kind": "message",
                            "message_id": "t1",
                            "label": "第二阶段开工说明（用户原文）",
                            "inclusive": True,
                        },
                        "reason": "本轮真实 TRAE 开发会话摘录；证明来源路线与开发记录，归属未核验。",
                    },
                    "completeness": {
                        "truncated": True,
                        "missing": ["原消息时间", "角色", "会话真实标题", "项目归属证明"],
                    },
                    "content_fingerprint": fingerprint(REAL_TRAE_MSGS),
                    "messages": REAL_TRAE_MSGS,
                }
            ],
        },
    ]

    summary = selection_summary({"source_and_scope": {"sources": sources}})
    summary["note"] = (
        f"自动读取纳入 {summary['selected_session_count']} 条 Codex 会话；"
        f"手动导入纳入 {summary['selected_manual_entry_count']} 段摘录（含 1 段真实 TRAE 开工说明）；"
        f"另剔除 {summary['excluded_count']} 条无关/未采用会话或摘录。"
    )

    rules = [
        {
            "rule_id": "R-001",
            "topic": "默认时长",
            "statement": "新建预约在未显式传入 duration_minutes 时，默认时长为 120 分钟。",
            "status": "active",
            "rationale": "A 在第二次会话中明确把默认值从 90 分钟改为 120 分钟；第一次的 90 分钟规则已被取代。",
            "evidence_refs": [
                evidence("E-001", "codex-desktop", B_ID, "m1", "把新预约的默认时长改成 120 分钟"),
                evidence("E-002", "codex-desktop", B_ID, "m2", "会把默认值改为 120"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:00:00+08:00",
                "note": "在预览阶段选中原文片段并手工挂接；未使用自动提取。",
            },
        },
        {
            "rule_id": "R-002",
            "topic": "历史数据",
            "statement": "已审批的历史预约保持原记录，不随默认值调整。",
            "status": "active",
            "rationale": "A 在两次会话与一段 TRAE 摘录中重复确认，历史数据不得被批量改写。",
            "evidence_refs": [
                evidence("E-003", "codex-desktop", A_ID, "m3", "已审批的记录保持原样"),
                evidence("E-004", "codex-desktop", B_ID, "m1", "已审批的历史预约还是不要动"),
                evidence("E-005", "trae-cn-manual", "trae-import-120min", "t3", "历史预约保持原样", True),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:01:00+08:00",
                "note": "手工摘录仅作补充；主证据来自 Codex 会话。",
            },
        },
        {
            "rule_id": "R-003",
            "topic": "接口契约",
            "statement": "公共接口 create_reservation(instrument_id, user, start, duration_minutes=None) 保持不变。",
            "status": "active",
            "rationale": "A 明确要求接口签名不变，避免影响其他调用模块。",
            "evidence_refs": [
                evidence("E-006", "codex-desktop", A_ID, "m4", "接口签名别改"),
                evidence("E-007", "codex-desktop", B_ID, "m5", "接口签名保持 create_reservation(instrument_id, user, start, duration_minutes=None) 不变"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:02:00+08:00",
                "note": "选中原文片段后挂接到接口规则。",
            },
        },
        {
            "rule_id": "R-004",
            "topic": "时长上限",
            "statement": "单次预约最长 120 分钟；121 分钟及以上的请求必须拒绝。",
            "status": "active",
            "rationale": "A 在第二次会话中明确 121 分钟不行；手工摘录提供同向补充。",
            "evidence_refs": [
                evidence("E-008", "codex-desktop", B_ID, "m3", "超过 120 分钟的预约要拒绝"),
                evidence("E-009", "trae-cn-manual", "trae-import-120min", "t2", "最多 120，121 要拒绝", True),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:03:00+08:00",
                "note": "上限规则与默认值规则分开标注。",
            },
        },
        {
            "rule_id": "R-005",
            "topic": "改动范围",
            "statement": "只允许修改 app/、tests/、README.md 和 docs/；不得改写 data/reservations.json。",
            "status": "active",
            "rationale": "A 限定了可改动范围，历史数据文件不在其中。",
            "evidence_refs": [
                evidence("E-010", "codex-desktop", A_ID, "m3", "只改 app/ 和 tests/"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:04:00+08:00",
                "note": "范围规则来自同一条用户消息的后半句。",
            },
        },
        {
            "rule_id": "R-006",
            "topic": "默认时长（旧）",
            "statement": "新建预约默认时长 90 分钟。",
            "status": "superseded",
            "rationale": "第一版方案；已被 R-001 的 120 分钟规则取代。",
            "superseded_by_rule_id": "R-001",
            "superseded_note": "旧规则保留用于解释现有历史预约中的 90 分钟记录。",
            "evidence_refs": [
                evidence("E-011", "codex-desktop", A_ID, "m1", "先按 90 分钟实现默认时长"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:05:00+08:00",
                "note": "旧规则显式标为已被 R-001 取代，不删除。",
            },
        },
        {
            "rule_id": "R-007",
            "topic": "历史数据（已放弃方案）",
            "statement": "把历史预约统一改成 120 分钟。",
            "status": "abandoned",
            "rationale": "A 明确拒绝批量修改历史记录；该方案会破坏已审批数据。",
            "evidence_refs": [
                evidence("E-012", "codex-desktop", A_ID, "m2", "是否要把历史预约也统一改成 120 分钟？"),
                evidence("E-013", "codex-desktop", A_ID, "m3", "不要动历史预约"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:06:00+08:00",
                "note": "已放弃方案与拒绝证据同时挂接。",
            },
        },
        {
            "rule_id": "R-008",
            "topic": "周末预约（待确认）",
            "statement": "周末预约是否也使用 120 分钟默认值。",
            "status": "unresolved",
            "rationale": "A 提出问题但尚未决定；接手者不得自行推断。",
            "evidence_refs": [
                evidence("E-014", "codex-desktop", B_ID, "m7", "周末的预约要不要也默认 120？先记着，还没定。"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:07:00+08:00",
                "note": "未决项保留原文，不压成结论。",
            },
        },
        {
            "rule_id": "R-009",
            "topic": "预约冲突",
            "statement": "同一仪器的预约时间段不得重叠；已审批与待审批都算占用，首尾相接允许。",
            "status": "active",
            "rationale": "A 在第三次会话中明确冲突范围；冻结测试已写好，但实现尚未完成。",
            "evidence_refs": [
                evidence("E-015", "codex-desktop", C_ID, "m1", "同一台仪器不能有两个时间重叠的预约"),
                evidence("E-016", "codex-desktop", C_ID, "m1", "已审批和待审批都算占用，首尾相接可以"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:08:00+08:00",
                "note": "同一段原文中的范围与边界分别挂接，避免压成一句总结。",
            },
        },
        {
            "rule_id": "R-010",
            "topic": "冻结测试与接口",
            "statement": "冲突校验不得修改默认值、公共接口签名或冻结验收测试 tests/test_booking_limits.py、tests/test_booking_conflict.py。",
            "status": "active",
            "rationale": "A 要求先写冻结测试，且默认值与接口已在前面确定；接手者只补实现。",
            "evidence_refs": [
                evidence("E-017", "codex-desktop", C_ID, "m2", "默认值和接口签名不动"),
                evidence("E-018", "codex-desktop", C_ID, "m3", "先写冻结测试 tests/test_booking_conflict.py"),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-25T10:09:00+08:00",
                "note": "冻结测试与新规则一起标注；测试文件本身随交接选中发送。",
            },
        },
        {
            "rule_id": "R-011",
            "topic": "交接来源",
            "statement": "接手材料必须保留可核验的真实会话或明确标注来源的摘录；自动读取不可用时使用标明归属未核验的摘录。",
            "status": "active",
            "rationale": "本轮真实 TRAE 会话开工说明要求保留开发记录；TRAE 消息库不可读，只能按摘录保存。",
            "evidence_refs": [
                evidence(
                    "E-019", "trae-cn-real-phase2", REAL_TRAE_ID, "t1",
                    "请保留这轮 TRAE 开发记录",
                    True,
                    "真实 TRAE 会话摘录，角色与归属未核验；仅作来源路线证据。",
                ),
            ],
            "annotation": {
                "method": "manual",
                "annotator": "A（样例）",
                "annotated_at": "2026-11-28T19:55:00+08:00",
                "note": "真实摘录与样例业务规则分开标注；不单独作为执行目标。",
            },
        },
    ]

    handoff = {
        "schema_version": "agenttransfer.handoff.v0",
        "handoff_id": "lab-booking-handoff-v0-phase2",
        "generated_at": generated_at,
        "generator": {
            "name": "AgentTransfer",
            "version": "0.2.0-phase2",
            "phase": "第二阶段：预览导出、隔离工作区恢复与真实接手",
            "notes": "样例由 tools/build_sample.py 生成；页面与 .agenttransfer 包渲染同一份 JSON。",
        },
        "sample": True,
        "data_origin": "illustrative",
        "source_and_scope": {
            "project": {
                "project_key": "lab-booking",
                "display_name": "实验室仪器预约",
                "identity": {
                    "kind": "git_repository",
                    "value": f"sample/lab-booking（本地 Git，根提交 {info['root_commit_sha'][:7]}，无远端）",
                    "verification": "verified",
                    "verified_by": "git_toplevel",
                    "detail": "git rev-parse --show-toplevel、根提交与基线提交均可在样例仓库核对；不以原机绝对路径作身份。",
                },
                "source_path_hint": "sample/lab-booking",
            },
            "sources": sources,
            "selection_summary": summary,
            "gaps": [
                "TRAE CN 3.4.25 的本地消息库不是可读 SQLite，无法自动读取原文；TRAE 材料为手工摘录，归属未核验。",
                "Codex 主会话与预约仓库为验收构造的样例，不是真实用户会话；真实 TRAE 开工说明见 trae-cn-real-phase2。",
                "周末预约规则仍未决，不得由接手者自行推断。",
            ],
        },
        "current_task": {
            "title": "完成 120 分钟默认时长调整，并实现同一仪器预约冲突校验",
            "confirmed_by_user": True,
            "confirmed_at": "2026-11-25T09:10:00+08:00",
            "status": "in_progress",
            "completed": [
                "默认值已在 app/booking.py 中改为 120（暂存）",
                "README、规则文档与边界测试同步为 120",
                "已写好冻结冲突测试 tests/test_booking_conflict.py（当前 2 项失败）",
            ],
            "remaining": [
                "在 app/booking.py 实现同一仪器时间段重叠校验，首尾相接允许",
                "更新 README 交接备注为已完成",
                "运行 11 个测试并确认全部通过",
                "确认周末预约规则（当前未决）不阻塞本次变更",
            ],
            "allowed_paths": ["app/", "tests/", "README.md", "docs/"],
            "do_not_change": [
                "data/reservations.json",
                "已审批历史预约的 duration_minutes 与 status",
                "create_reservation 的公共接口签名",
                "tests/test_booking_limits.py（冻结验收测试）",
                "tests/test_booking_conflict.py（冻结验收测试）",
            ],
            "frozen_tests": [
                "tests/test_booking_limits.py",
                "tests/test_booking_conflict.py",
            ],
            "verification": {
                "commands": [
                    {
                        "command_id": "V-001",
                        "cwd": ".",
                        "command": "python -m unittest discover -s tests -q",
                        "expected": "OK（11 个测试通过）",
                        "notes": "A 当前为 2 项失败；实现冲突校验后应 11 个全部通过。覆盖历史不变、120 上限、121 拒绝、接口签名、重叠拒绝、首尾相接与不同仪器。",
                    },
                    {
                        "command_id": "V-002",
                        "cwd": ".",
                        "command": "python -m unittest tests.test_booking_conflict -q",
                        "expected": "OK（4 个测试通过）",
                        "notes": "只跑冻结冲突测试；接手前应为 2 项失败，完成后应全部通过。",
                    },
                    {
                        "command_id": "V-003",
                        "cwd": ".",
                        "command": "python -m unittest tests.test_booking tests.test_booking_limits -q",
                        "expected": "OK（7 个测试通过）",
                        "notes": "不涉及冲突校验的回归测试；A 与 B 都应通过。",
                    },
                ]
            },
            "open_questions": ["周末预约是否也默认 120 分钟？（R-008）"],
        },
        "rules": rules,
        "git_scene": {
            "project_key": "lab-booking",
            "repository": {
                "root_hint": "sample/lab-booking",
                "branch": branch,
                "remote": remote_url,
                "remote_normalized": remote_normalized,
                "is_dirty": True,
                "root_commit_sha": info["root_commit_sha"],
                "identity_note": "接收端优先比对根提交与基线提交是否在本地对象库；归一化 origin URL 仅作辅助。样例仓库无远端。",
            },
            "baseline_commit": {
                "sha": baseline_sha,
                "short_sha": baseline_short,
                "subject": baseline_subject,
                "committed_at": baseline_time,
                "availability": "required",
            },
            "apply_order": ["staged", "unstaged", "untracked"],
            "staged": {
                "present": True,
                "file_count": len(staged_files),
                "patch_ref": "patches/staged.patch",
                "patch_sha256": sha256_file(staged_path),
                "files": staged_files,
            },
            "unstaged": {
                "present": True,
                "file_count": len(unstaged_files),
                "patch_ref": "patches/unstaged.patch",
                "patch_sha256": sha256_file(unstaged_path),
                "files": unstaged_files,
            },
            "untracked": {
                "selected": True,
                "files": untracked_rows,
            },
            "notes": [
                "按暂存 → 未暂存 → 选中新文件的顺序应用。",
                "README.md 同时出现在暂存与未暂存补丁中（同文件部分暂存），必须先 --index 再应用未暂存补丁。",
                "docs/预约规则.md 含中文路径，docs/实验室 预约说明.md 含中文与空格，docs/预约界面示意.png 为二进制；应用与校验必须保留原始字节。",
                "scratch/试用记录.md 未选中，不进入交接包，也不应出现在 B 的工作区。",
                "data/reservations.json 不在改动集中，必须保持原样。",
            ],
        },
        "dependencies": {
            "status": "declared",
            "entries": [
                {
                    "dependency_id": "DEP-001",
                    "name": "Python",
                    "kind": "runtime",
                    "required": True,
                    "declared_in": ["README.md"],
                    "version_hint": ">=3.11",
                    "config_refs": [],
                    "verification": {
                        "configured": "ok",
                        "reachable": "ok",
                        "invoked": "ok",
                    },
                    "minimal_check": "python --version",
                }
            ],
            "notes": [
                "无第三方 Python 包、无服务、无 MCP 配置。",
                "B 使用本机 Python；不要复用 A 的虚拟环境或机器私有配置。",
            ],
        },
        "delivery_checks": {
            "integrity": {
                "algorithm": "sha256",
                "manifest_digest": manifest_digest,
                "result": "pass",
                "checked_at": checked_at,
                "detail": f"清单 {len(manifest_files)} 个文件哈希与磁盘一致；handoff.json 为根文档，不纳入自引用清单。",
            },
            "checks": [
                {"check_id": "C-001", "name": "接手卡结构", "target": "handoff.json", "result": "pass", "detail": "通过 JSON Schema Draft 2020-12 校验。"},
                {"check_id": "C-002", "name": "证据引用", "target": "rules[].evidence_refs", "result": "pass", "detail": f"{len(rules)} 条规则、{sum(len(r['evidence_refs']) for r in rules)} 条证据均可解析到消息与原文片段。"},
                {"check_id": "C-003", "name": "Git 基线", "target": baseline_sha, "result": "pass", "detail": f"基线提交 {baseline_short} 与根提交 {info['root_commit_sha'][:7]} 均在样例仓库中存在。"},
                {"check_id": "C-004", "name": "暂存补丁", "target": "patches/staged.patch", "result": "pass", "detail": f"哈希一致，包含 {len(staged_files)} 个文件。"},
                {"check_id": "C-005", "name": "未暂存补丁", "target": "patches/unstaged.patch", "result": "pass", "detail": f"哈希一致，包含 {len(unstaged_files)} 个文件（含 README 部分暂存与中文路径）。"},
                {"check_id": "C-006", "name": "选中新文件", "target": "selected-files/", "result": "pass", "detail": f"共 {len(selected_untracked)} 个，含中文/空格路径与二进制 PNG；哈希一致。"},
                {"check_id": "C-007", "name": "A 当前测试", "target": "python -m unittest discover -s tests -q", "result": "fail", "detail": "11 个测试中 2 个冻结冲突测试按设计失败；这是 A 未完成的任务，接手后应全部通过。"},
                {"check_id": "C-008", "name": "依赖声明", "target": "dependencies", "result": "pass", "detail": "仅 Python 运行时；无第三方包、服务或 MCP 配置。"},
                {"check_id": "C-009", "name": "未选新文件", "target": "scratch/试用记录.md", "result": "pass", "detail": "未选中，不进入清单与交接包。"},
            ],
            "missing": [],
            "failures": ["tests/test_booking_conflict.py 当前 2 项失败（A 的未完成任务，预期状态）"],
            "next_step": f"接收端核对根提交 {info['root_commit_sha'][:7]} 与基线 {baseline_short} 后，按 暂存 → 未暂存 → 选中新文件 的顺序恢复，再运行 V-001 至 11 个测试全部通过。",
        },
        "manifest": {
            "bundle_kind": "full",
            "files": manifest_files,
            "file_count": len(manifest_files),
            "digest": manifest_digest,
            "generated_from": "tools/build_sample.py @ " + generated_at,
        },
        "notes": [
            "预约仓库与 Codex 主会话为验收构造的样例，不是真实用户会话。",
            "真实 TRAE 开工说明见 trae-cn-real-phase2，归属未核验；开发记录见 docs/开发会话记录.md。",
            "TRAE 本地消息库不是可读 SQLite，本样例中的 TRAE 材料按手工摘录建模。",
        ],
    }

    snapshot = build_snapshot(
        handoff,
        staged_patch,
        unstaged_patch,
        selected_entries,
        info["root_commit_sha"],
    )
    handoff["git_scene"]["snapshot"] = {
        "fingerprint": snapshot["fingerprint"],
        "computed_at": snapshot["computed_at"],
        "covers": snapshot["covers"],
    }
    handoff["manifest"]["snapshot_fingerprint"] = snapshot["fingerprint"]

    handoff_path = OUT / "handoff.json"
    handoff_path.write_text(
        json.dumps(handoff, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    try:
        import jsonschema
    except ImportError:
        raise SystemExit("jsonschema is required: python -m pip install jsonschema")
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(handoff)

    APP_DATA.write_text(
        "// Generated by tools/build_sample.py from sample/lab-booking-handoff/handoff.json.\n"
        "// Do not edit by hand; run the builder instead.\n"
        "window.AT_DATA = "
        + json.dumps(handoff, ensure_ascii=False, indent=2)
        + ";\n",
        encoding="utf-8",
        newline="\n",
    )

    print("built", handoff_path)
    print("baseline", baseline_sha)
    print("staged", len(staged_files), "files; unstaged", len(unstaged_files), "files")
    print("manifest", manifest_digest)
    print("data.js bytes", APP_DATA.stat().st_size)


if __name__ == "__main__":
    main()
