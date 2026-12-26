"""Read-only environment and package check for the receiver.

Run from the extracted package root:
    python tools\\doctor.py

Checks Python/Git, required files, SHA256SUMS, the bundle digest and a full
read-only bundle validation. Exit code 0 means the package is ready to inspect.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

from agenttransfer import BundleError, read_bundle  # noqa: E402


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_version() -> str:
    try:
        proc = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        return proc.stdout.strip() or proc.stderr.strip() or "未知"
    except OSError as exc:
        return f"不可用（{exc}）"


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append((name, ok, detail))

    version_ok = sys.version_info >= (3, 10)
    add("Python >= 3.10", version_ok, f"{platform.python_version()} ({sys.executable})")
    git_text = git_version()
    add("Git 可用", git_text.lower().startswith("git version"), git_text)

    required = [
        "AgentTransfer.html",
        "ui/index.html",
        "ui/base.css",
        "ui/host.css",
        "ui/host.js",
        "handoff.agenttransfer",
        "package-manifest.json",
        "SHA256SUMS.txt",
        "baseline/source-baseline.json",
        "baseline/agenttransfer-lab-booking.bundle",
        "schema/handoff.v0.schema.json",
        "schema/bundle.v0.schema.json",
        "schema/guard.v0.schema.json",
        "tools/agenttransfer.py",
        "tools/at_common.py",
        "tools/mini_schema.py",
        "tools/review_gate.py",
        "tools/env_check.py",
        "tools/missing_view.py",
        "tools/guard.py",
        "tools/agenttransfer_host.py",
        "materials/guard/guard.json",
        "materials/guard/GUARD.md",
        "materials/guard/guard.cmd",
        "materials/guard/guard-hook.ps1",
        "materials/guard/hooks/pre-commit",
        "materials/rules/agenttransfer.md",
        "materials/rules/system-prompt.md",
    ]
    for rel in required:
        add("文件存在 " + rel, (ROOT / rel).is_file(), rel)

    try:
        import tkinter  # noqa: F401
        add("tkinter 可用", True, "本地宿主需要它打开原生文件/目录选择器")
    except ImportError as exc:
        add("tkinter 可用", False, f"缺少 tkinter：{exc}；请使用带 Tcl/Tk 的 Python")

    trae = ""
    for candidate in (
        Path("D:/ai/Trae CN/Trae CN.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Trae CN" / "Trae CN.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Trae CN" / "Trae CN.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Trae" / "Trae.exe",
    ):
        if candidate.is_file():
            trae = str(candidate)
            break
    add("TRAE CN（可选）", True, trae or "未找到；仍可打开工作区目录后在 TRAE 手动打开")

    manifest_path = ROOT / "package-manifest.json"
    manifest = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        listed = manifest.get("files", [])
        bad = []
        for item in listed:
            target = ROOT / item["path"]
            if not target.is_file():
                bad.append(item["path"] + "（缺失）")
                continue
            actual = sha256(target)
            if actual != item["sha256"] or target.stat().st_size != item["bytes"]:
                bad.append(item["path"] + "（哈希或大小不符）")
        add("package-manifest 文件校验", not bad, f"{len(listed)} 个文件" + ("；" + "；".join(bad) if bad else "全部一致"))

    sums_path = ROOT / "SHA256SUMS.txt"
    if sums_path.is_file():
        bad_sums = []
        lines = [line for line in sums_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for line in lines:
            parts = line.split("  ", 1)
            if len(parts) != 2:
                bad_sums.append(line)
                continue
            expected, rel = parts[0], parts[1].strip()
            target = ROOT / rel
            if not target.is_file() or sha256(target) != expected:
                bad_sums.append(rel)
        add("SHA256SUMS 校验", not bad_sums, f"{len(lines)} 行" + ("；不符：" + "、".join(bad_sums) if bad_sums else "全部一致"))

    bundle_path = ROOT / "handoff.agenttransfer"
    if bundle_path.is_file():
        actual = sha256(bundle_path)
        expected = (manifest.get("bundle") or {}).get("sha256")
        add("交接包摘要", actual == expected, actual if expected else actual + "（清单未声明）")
        try:
            bundle = read_bundle(bundle_path)
            add(
                "只读验包",
                True,
                f"{bundle['manifest']['file_count']} 个文件；{bundle['handoff']['handoff_id']}",
            )
        except (BundleError, OSError, ValueError) as exc:
            add("只读验包", False, str(exc))

    guard_path = ROOT / "materials" / "guard" / "guard.json"
    if guard_path.is_file():
        try:
            guard_doc = json.loads(guard_path.read_text(encoding="utf-8"))
            guard_checks = guard_doc.get("checks") or []
            add(
                "守卫编译产物",
                guard_doc.get("guard_version") == "agenttransfer.guard.v0" and bool(guard_checks),
                f"{len(guard_checks)} 项检查；handoff {guard_doc.get('handoff_id')}",
            )
            expected_handoff = (manifest.get("bundle") or {}).get("handoff_sha256")
            if expected_handoff:
                add(
                    "守卫与交接包一致",
                    guard_doc.get("handoff_sha256") == expected_handoff,
                    guard_doc.get("handoff_sha256", "未声明"),
                )
        except (OSError, ValueError) as exc:
            add("守卫编译产物", False, f"guard.json 无法解析：{exc}")

    try:
        import jsonschema  # noqa: F401
        add("jsonschema（可选）", True, "已安装，优先使用完整 Schema 校验")
    except ImportError:
        add("jsonschema（可选）", True, "未安装；使用包内 mini_schema 校验")

    width = max(len(name) for name, _, _ in checks)
    print("AgentTransfer 环境与交付件检查")
    print("包目录:", ROOT)
    print("-" * 72)
    failed = 0
    for name, ok, detail in checks:
        if not ok:
            failed += 1
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")
    print("-" * 72)
    if failed:
        print(f"ENV FAILED：{failed} 项未通过。先按上面的提示处理，再运行 inspect。")
        return 1
    print("ENV OK：双击启动接手.cmd，或运行 python tools\\agenttransfer_host.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
