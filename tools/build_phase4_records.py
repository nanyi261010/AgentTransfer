"""Assemble phase-4 evidence: package, three receiver runs, acceptance, browser, video.

Run after build_phase4_package.py, the receiver runs, the browser check and
the recording:
    python tools/build_phase4_records.py
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PHASE4 = ROOT / "dist" / "phase4"
SHOTS = ROOT / ".screenshots" / "phase4"
DOCS_ASSETS = ROOT / "docs" / "assets"

RUN_NOTES = {
    1: {
        "package": "v1（5c719… 之前）",
        "fix": "review_gate 增加 CRLF→LF 归一化校验，并标记 (EOL normalized)；验收步骤补充独立复跑换行说明。",
    },
    2: {
        "package": "v2（b684a65d…）",
        "fix": "交付目录补充 ZIP 与 .zip.sha256；验收输出改写到包外；补充 detached HEAD 与 2 失败起点的说明。",
    },
    3: {
        "package": "v3（ce998891… 最终件）",
        "fix": "无新增阻塞；最终件复测通过。",
    },
}


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    records = PHASE4 / "records"
    records.mkdir(parents=True, exist_ok=True)
    shots_out = PHASE4 / "screenshots"
    shots_out.mkdir(parents=True, exist_ok=True)
    DOCS_ASSETS.mkdir(parents=True, exist_ok=True)

    runs = []
    for number in (1, 2, 3):
        record_path = ROOT / "sample" / "phase4" / f"run{number}" / "record.json"
        record = load(record_path)
        shutil.copyfile(record_path, records / f"run{number}-record.json")
        runs.append(
            {
                "run": number,
                "package": RUN_NOTES[number]["package"],
                "start_time": record.get("start_time"),
                "end_time": record.get("end_time"),
                "elapsed_minutes": record.get("elapsed_minutes"),
                "first_blocker": record.get("first_blocker"),
                "fix_after_run": RUN_NOTES[number]["fix"],
                "download_zip_sha256": record.get("download_zip_sha256"),
                "download_zip_matches": record.get("download_zip_matches"),
                "first_commit": record.get("first_commit"),
                "first_commit_parent": record.get("first_commit_parent"),
                "tests_before": record.get("tests", {}).get("before"),
                "tests_after": record.get("tests", {}).get("after"),
                "review_gate": record.get("review_gate"),
                "b_original_unchanged": record.get("b_original_unchanged"),
                "environment_help": record.get("environment_help"),
                "business_explanation": record.get("business_explanation"),
                "code_help": record.get("code_help"),
                "record_path": str(record_path),
            }
        )

    package = load(PHASE4 / "package-info.json")
    acceptance = load(PHASE4 / "acceptance-run3.json")
    browser = load(PHASE4 / "browser-check.json")
    video = load(PHASE4 / "video-info.json")

    shot_map = {
        "01-verify-empty.png": "phase4-01-verify-empty.png",
        "02-verify-result.png": "phase4-02-verify-pass.png",
        "03-handoff-card.png": "phase4-03-handoff-card.png",
        "04-evidence-r009.png": "phase4-04-evidence-r009.png",
        "05-repo-commands.png": "phase4-05-repo-commands.png",
        "06-trae-prompt.png": "phase4-06-trae-prompt.png",
        "07-acceptance.png": "phase4-07-acceptance.png",
    }
    screenshots = {}
    for source, target in shot_map.items():
        src = SHOTS / source
        if src.exists():
            shutil.copyfile(src, shots_out / target)
            shutil.copyfile(src, DOCS_ASSETS / target)
            screenshots[source] = str(shots_out / target)

    summary = {
        "summary_version": "agenttransfer.phase4.summary.v0",
        "generated_at": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
        "route": "codex-to-trae",
        "package": package,
        "runs": runs,
        "final_acceptance": {
            "result": acceptance.get("result"),
            "first_commit": acceptance.get("first_commit"),
            "elapsed_minutes": acceptance.get("elapsed_minutes"),
            "checks": acceptance.get("checks"),
            "gates": acceptance.get("gates"),
            "tests": acceptance.get("tests"),
            "path": str(PHASE4 / "acceptance-run3.json"),
        },
        "browser": {
            "result": "pass" if browser.get("verified") else "fail",
            "checked_at": browser.get("checked_at"),
            "page_state": browser.get("page_state"),
            "screenshots": screenshots,
            "path": str(PHASE4 / "browser-check.json"),
        },
        "video": video,
        "trae_proof": {
            "template": "https://forum.trae.cn/t/604504",
            "product_screenshots": len(screenshots),
            "session_ids": [
                {
                    "id": "6b0ab3731c92e3dff0b27bbe",
                    "type": "真实用户可见 TRAE 会话",
                    "coverage": "第一阶段至第四阶段同一会话",
                },
                {
                    "id": "15c2790b-a33b-42ab-aba7-faad666903af",
                    "type": "TRAE Agent 子会话执行 ID（非用户可见聊天 Session）",
                    "coverage": "第三阶段 TRAE → TRAE 独立接手",
                },
                {
                    "id": "7a4c8519-b171-4402-85d0-4e7df9e8d541",
                    "type": "TRAE Agent 子会话执行 ID（非用户可见聊天 Session）",
                    "coverage": "第四阶段最终下载件独立接手",
                },
            ],
            "pending": [
                "官方模板要求至少 3 个用户可见 Session ID；当前只有 1 个真实用户可见会话，另 2 个为 Agent 子会话。",
                "TRAE IDE 开发过程截图未取到（窗口被其他应用遮挡且 PrintWindow 黑屏）；当前用产品截图与真实录屏代替，需在 TRAE 界面补 3 张。",
            ],
        },
        "limitations": [
            "三轮接手均为同机、同一工作区下的异机模拟，不是真人换电脑/换账号；异机结果待实测。",
            "桌面件是离线 HTML + 本地 CLI，Tauri/Electron 原生壳未构建。",
            "未部署公网体验链接；HTML 可从 file:// 打开。",
            "Codex 会话为 illustrative 样例；真实来源是 TRAE 摘录与真实开发会话。",
        ],
    }
    summary_path = PHASE4 / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    readme = [
        "AgentTransfer 第四阶段证据目录",
        "",
        "package-info.json      最终 ZIP / 交接包 / 基线摘要",
        "acceptance-run3.json   最终独立接手验收（13 项）",
        "summary.json           三轮接手、浏览器、录屏、TRAE 证明汇总",
        "browser-check.json     真实 Chrome 验包与五步页面检查",
        "screenshots/           7 张真实浏览器截图",
        "demo.mp4               64.4 秒真实浏览器录屏",
        "demo-poster.jpg        录屏封面",
        "video-info.json        录屏时长、帧数、SHA-256",
        "records/               run1/run2/run3 的接手者记录",
        "gate-run3-*.json       最终三次验收门输出",
        "",
        "限制：同机模拟；异机真人与 TRAE IDE 截图待补。",
    ]
    (PHASE4 / "README.txt").write_text("\n".join(readme) + "\n", encoding="utf-8")
    print("PHASE4 RECORDS OK")
    print("summary", summary_path)
    print("runs", len(runs), "| screenshots", len(screenshots), "| video", video.get("duration_seconds"), "s")


if __name__ == "__main__":
    main()
