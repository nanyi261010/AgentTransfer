"""Phase 20: isolated TRAE Hooks lab setup and verification helper.

Commands:
  python tools/phase20_lab.py setup [--lab dist/phase20/lab] [--force]
  python tools/phase20_lab.py verify --db <events.db> [--session ID] [--out <json>] [--ui-confirmed]

The lab is an independent project folder under dist/phase20/lab. It never writes
the global %USERPROFILE%/.trae-cn/hooks.json and never touches the main repo's
.trae directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import trae_hooks as th  # noqa: E402

LONG_PROMPT = (
    "第05轮：长文本测试。"
    + "这是一段用于验证 TRAE Hooks 能否完整记录长用户输入的中文文本，包含标点、数字1234567890和英文 words。" * 60
    + "请只回复：长文本已收到。"
)

LAB_PROMPTS = [
    "第01轮：这是一次真实 TRAE Hooks 采集测试，请只回复：收到第01轮。",
    "第02轮：请用中文只回复：中文与标点测试通过（，。！？【】）。",
    "第03轮：请阅读下面的 Python 代码块，只回复输出结果：\n```python\nprint(6 * 7)\n```",
    "第04轮：请只回复两行：\n多行测试第一行\n多行测试第二行",
    LONG_PROMPT,
    '第06轮：请只回复包含英文引号和反斜杠的文本："C:\\temp\\trae" 和 \'single\'。',
    "第07轮：请只回复含表情符号的文本：🚀✅",
    "第08轮：请只回复三行 Markdown 列表：\n- one\n- two\n- three",
    '第09轮：请只回复：{"round": 9, "ok": true}',
    "第10轮：请只回复：HTTP 400、JSON、SQLite、PowerShell 都是测试字符。",
    "第11轮：请只回复：第十一轮已收到。",
    "第12轮：请只回复：第十二轮已收到。",
    "第13轮：请只回复：第十三轮已收到。",
    "第14轮：请只回复：第十四轮已收到。",
    "第15轮：请输出一段不少于 60 行的 Python 示例代码（只放在一个代码块里），用于验证较长 AI 回复的 Stop 采集。",
    "第16轮：请只回复：第十六轮已收到。",
    "第17轮：请只回复：第十七轮已收到。",
    "第18轮：请只回复：第十八轮已收到。",
    "第19轮：请只回复：第十九轮已收到。",
    "第20轮：请只回复：第二十轮已收到，连续20轮测试完成。",
]

EXTRA_TEST_INSTRUCTIONS = """## 附加真实验证（20 轮完成后再做，可另开一个新会话）

1. **H05 用户中途停止生成**：发送“请输出一段很长的 Python 代码，用于测试中途停止生成。”
   后立刻点击停止生成按钮，观察并记录收到哪些 Hook 事件。
2. **H06 重新生成回复**：发送“第R1轮：请只回复：重新生成测试第一版。”
   等回复完成后点击“重新生成”，观察并记录收到哪些 Hook 事件、是否出现重复或缺失。
3. **H09 主程序关闭**：确认 AgentTransfer 桌面程序没有运行（本实验只用独立采集脚本），
   再进行上述测试即可；Hook 由 TRAE 直接调用独立的 Python 采集脚本。
"""


def sha256_file(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _global_hooks_path() -> Path:
    return Path.home() / ".trae-cn" / "hooks.json"


def _build_prompts_markdown() -> str:
    lines = [
        "# 第二十阶段 TRAE Hooks 真实验证：20 轮连续对话提示词",
        "",
        "使用方法：",
        "",
        "1. 在 TRAE 中打开本实验项目目录（`hook-lab-project`）。",
        "2. 到 设置 > Hooks > 配置：选择“项目”，确认 `.trae/hooks.json` 已启用；如目录未信任，按提示信任目录。",
        "3. 新建一个空白对话会话，不要切换会话。按顺序把下面每个代码块内的文字整段发送，一轮只发一条，等 AI 回复完成再发下一条。",
        "4. 第 20 轮完成后，保留这个会话，不要删除。回到终端执行 verify 命令并核对生成的报告。",
        "",
        "注意：必须原样复制每个代码块内的文字（包括换行、代码块、引号、表情符号），不要多复制或少复制字符。",
        "",
        "---",
        "",
    ]
    for index, prompt in enumerate(LAB_PROMPTS, 1):
        lines.append(f"## 第 {index:02d} 轮")
        lines.append("")
        fence = "````"
        while fence in prompt:
            fence += "`"
        lines.append(f"{fence}text")
        lines.append(prompt)
        lines.append(fence)
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(EXTRA_TEST_INSTRUCTIONS)
    return "\n".join(lines) + "\n"


def setup_lab(lab_root: Path, force: bool = False) -> dict:
    lab_root = Path(lab_root)
    project_dir = lab_root / "hook-lab-project"
    db_path = project_dir / ".agenttransfer-hooks" / "events.db"
    global_hooks = _global_hooks_path()
    before_exists = global_hooks.exists()
    before_sha = sha256_file(global_hooks)

    if not force and db_path.exists():
        summary = th.summarize(db_path)
        if summary["total_events"] > 0 or summary["pending_count"] > 0:
            raise RuntimeError(
                f"实验数据库已有采集数据，拒绝覆盖：{db_path}（如需重建请显式传 --force）"
            )

    project_dir.mkdir(parents=True, exist_ok=True)
    readme = project_dir / "README.md"
    readme.write_text(
        "# TRAE Hooks 实验项目（第二十阶段）\n\n"
        "这是 AgentTransfer V1.0 第二十阶段的独立测试项目，只用于验证 TRAE 中国版 Hooks\n"
        "能否真实采集 SessionStart / UserPromptSubmit / Stop 事件。\n\n"
        "- `.trae/hooks.json`：本项目级 Hook 配置（不修改全局配置）。\n"
        "- `.agenttransfer-hooks/events.db`：采集数据库。\n\n"
        "不要在此项目中放置真实密钥或隐私内容。\n",
        encoding="utf-8",
        newline="\n",
    )

    install = th.install_project_hooks(
        project_dir,
        db_path,
        python_exe=sys.executable,
        collector_path=Path(th.__file__).resolve(),
    )

    prompts_md = lab_root / "20-round-prompts.md"
    prompts_json = lab_root / "20-round-prompts.json"
    prompts_md.write_text(_build_prompts_markdown(), encoding="utf-8", newline="\n")
    prompts_json.write_text(
        json.dumps({"count": len(LAB_PROMPTS), "prompts": LAB_PROMPTS}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    after_exists = global_hooks.exists()
    after_sha = sha256_file(global_hooks)
    setup = {
        "phase": 20,
        "created_at": th.now_iso(),
        "lab_root": str(lab_root.resolve()),
        "project_dir": str(project_dir.resolve()),
        "hooks_config": install["config_path"],
        "db_path": str(db_path.resolve()),
        "collector": str(Path(th.__file__).resolve()),
        "python": sys.executable,
        "hook_command": install["command"],
        "events": install["events"],
        "prompts_file": str(prompts_md.resolve()),
        "prompts_count": len(LAB_PROMPTS),
        "prompts_sha256": th.sha256_text(json.dumps(LAB_PROMPTS, ensure_ascii=False)),
        "global_hooks_path": str(global_hooks),
        "global_hooks_existed": before_exists,
        "global_hooks_sha256_before": before_sha,
        "global_hooks_sha256_after": after_sha,
        "global_hooks_unchanged": (before_exists == after_exists) and (before_sha == after_sha),
    }
    (lab_root / "setup.json").write_text(
        json.dumps(setup, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return setup


def verify_session(
    db_path: Path,
    session_id: str | None = None,
    expected_prompts: list[str] | None = None,
    out_path: Path | None = None,
    ui_confirmed: bool = False,
) -> dict:
    expected = list(LAB_PROMPTS if expected_prompts is None else expected_prompts)
    events = th.fetch_events(Path(db_path))
    all_integrity_ok = all(event["integrity_ok"] for event in events) and bool(events)
    sessions: dict[str, list[dict]] = {}
    for event in events:
        sessions.setdefault(event["session_id"] or "(empty)", []).append(event)

    chosen = session_id or ""
    if not chosen:
        scored = sorted(
            sessions.items(),
            key=lambda item: (
                sum(1 for e in item[1] if e["event_type"] == "UserPromptSubmit"),
                item[1][-1]["received_ts"] if item[1] else 0,
            ),
            reverse=True,
        )
        if scored:
            chosen = scored[0][0]
    session_events = sessions.get(chosen, [])
    selected = [event for event in session_events]

    type_counts: dict[str, int] = {}
    field_issues: list[dict] = []
    for event in selected:
        type_counts[event["event_type"]] = type_counts.get(event["event_type"], 0) + 1
        payload = event.get("payload")
        problem = None
        if not isinstance(payload, dict):
            problem = "payload_not_object"
        elif not event["event_type"] or event["event_type"] == "unknown":
            problem = "missing_hook_event_name"
        elif event["event_type"] == "SessionStart" and not isinstance(payload.get("source"), str):
            problem = "missing_source"
        elif event["event_type"] == "UserPromptSubmit" and not isinstance(payload.get("prompt"), str):
            problem = "missing_prompt"
        elif event["event_type"] == "Stop" and not isinstance(payload.get("last_assistant_message"), str):
            problem = "missing_last_assistant_message"
        if not event["integrity_ok"]:
            problem = (problem + ";content_sha256_mismatch") if problem else "content_sha256_mismatch"
        if not event["session_id"]:
            problem = (problem + ";missing_session_id") if problem else "missing_session_id"
        if not event["cwd"]:
            problem = (problem + ";missing_cwd") if problem else "missing_cwd"
        if problem:
            field_issues.append({"id": event["id"], "event_type": event["event_type"], "issue": problem})

    starts = [event for event in selected if event["event_type"] == "SessionStart"]
    user_events = [event for event in selected if event["event_type"] == "UserPromptSubmit"]
    stop_events = [event for event in selected if event["event_type"] == "Stop"]

    user_prompts = []
    for event in user_events:
        payload = event.get("payload") or {}
        user_prompts.append(payload.get("prompt") if isinstance(payload, dict) else None)

    prompt_matches = []
    for index in range(max(len(expected), len(user_prompts))):
        expected_text = expected[index] if index < len(expected) else None
        actual_text = user_prompts[index] if index < len(user_prompts) else None
        matched = (index < len(expected)) and isinstance(actual_text, str) and actual_text == expected_text
        prompt_matches.append(
            {
                "round": index + 1,
                "matched": matched,
                "expected_sha256": th.sha256_text(expected_text) if isinstance(expected_text, str) else None,
                "actual_sha256": th.sha256_text(actual_text) if isinstance(actual_text, str) else None,
                "actual_chars": len(actual_text) if isinstance(actual_text, str) else None,
            }
        )

    assistant_messages = []
    for index, event in enumerate(stop_events, 1):
        payload = event.get("payload") or {}
        message = payload.get("last_assistant_message") if isinstance(payload, dict) else None
        text = message if isinstance(message, str) else None
        assistant_messages.append(
            {
                "round": index,
                "chars": len(text) if text is not None else None,
                "bytes": len(text.encode("utf-8")) if text is not None else None,
                "sha256": th.sha256_text(text) if text is not None else None,
                "preview": (text[:120].replace("\r", "\\r").replace("\n", "\\n") if text is not None else None),
                "stop_hook_active": payload.get("stop_hook_active") if isinstance(payload, dict) else None,
                "loop_count": payload.get("loop_count") if isinstance(payload, dict) else None,
            }
        )

    expected_count = len(expected)
    prompts_matched = sum(1 for item in prompt_matches[:expected_count] if item["matched"])
    prompts_match_all = prompts_matched == expected_count and len(user_prompts) >= expected_count
    extra_prompts = max(0, len(user_prompts) - expected_count)
    stops_at_least_expected = len(stop_events) >= expected_count
    sequence = [event["event_type"] for event in selected]
    integrity_ok = all_integrity_ok and not field_issues and bool(selected)
    collection_complete = bool(prompts_match_all and stops_at_least_expected and integrity_ok)
    max_prompt_bytes = max((len(p.encode("utf-8")) for p in user_prompts if isinstance(p, str)), default=0)
    max_reply_chars = max((m["chars"] or 0 for m in assistant_messages), default=0)
    result = {
        "phase": 20,
        "collector_version": th.COLLECTOR_VERSION,
        "checked_at": th.now_iso(),
        "db_path": str(Path(db_path).resolve()),
        "session_id": chosen,
        "session_count_in_db": len(sessions),
        "sessions": sorted(sessions.keys()),
        "event_counts": type_counts,
        "sequence": sequence,
        "expected_rounds": expected_count,
        "user_prompt_count": len(user_prompts),
        "stop_count": len(stop_events),
        "session_start_count": len(starts),
        "prompts_matched": prompts_matched,
        "prompts_match_all": prompts_match_all,
        "extra_prompts_after_expected": extra_prompts,
        "prompt_matches": prompt_matches,
        "assistant_messages": assistant_messages,
        "max_user_prompt_bytes": max_prompt_bytes,
        "max_assistant_reply_chars": max_reply_chars,
        "integrity_ok": integrity_ok,
        "integrity": {
            "all_events_sha256_ok": all_integrity_ok,
            "field_issues": field_issues,
        },
        "collection_complete": collection_complete,
        "ui_comparison": "confirmed_by_user" if ui_confirmed else "pending_user_review",
        "phase20_pass_criteria_met": bool(collection_complete and ui_confirmed),
    }
    if out_path:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 20 TRAE Hooks lab helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="create isolated lab project and hooks config")
    p_setup.add_argument("--lab", default=str(ROOT / "dist" / "phase20" / "lab"))
    p_setup.add_argument("--force", action="store_true")

    p_verify = sub.add_parser("verify", help="verify captured events for a session")
    p_verify.add_argument("--db", required=True)
    p_verify.add_argument("--session", default="")
    p_verify.add_argument("--out", default="")
    p_verify.add_argument("--ui-confirmed", action="store_true", help="用户已把采集结果与 TRAE 界面原文逐条核对")

    args = parser.parse_args(argv)
    if args.command == "setup":
        try:
            result = setup_lab(Path(args.lab), force=args.force)
        except Exception as exc:
            print(f"实验场创建失败: {exc}", file=sys.stderr)
            return 2
        print(f"实验项目: {result['project_dir']}")
        print(f"Hooks 配置: {result['hooks_config']}")
        print(f"采集数据库: {result['db_path']}")
        print(f"20 轮提示词: {result['prompts_file']}")
        print(f"全局 hooks.json 未改动: {result['global_hooks_unchanged']}")
        print("下一步：用 TRAE 打开实验项目目录，按 20-round-prompts.md 完成 20 轮对话。")
        return 0
    if args.command == "verify":
        out_path = Path(args.out) if args.out else None
        result = verify_session(
            Path(args.db),
            session_id=args.session or None,
            out_path=out_path,
            ui_confirmed=args.ui_confirmed,
        )
        print(f"会话: {result['session_id']}  事件统计: {json.dumps(result['event_counts'], ensure_ascii=False)}")
        print(f"用户提示匹配: {result['prompts_matched']}/{result['expected_rounds']}  Stop 消息: {result['stop_count']}")
        print(f"完整性: {'通过' if result['integrity_ok'] else '失败'}  采集完成: {result['collection_complete']}")
        print(f"界面逐条核对: {result['ui_comparison']}  阶段通过标准: {result['phase20_pass_criteria_met']}")
        if out_path:
            print(f"验证结果已写入: {out_path}")
        return 0 if result["collection_complete"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
