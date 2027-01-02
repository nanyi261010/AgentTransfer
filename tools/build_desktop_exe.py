"""Build the single-file AgentTransfer desktop executable.

Run with the build interpreter that has PyInstaller and pywebview installed:

  python tools/build_desktop_exe.py

The script stages only runtime assets, then calls PyInstaller with --onefile
--windowed. The resulting exe embeds Python, the local host, the UI, schemas,
baseline, materials and the sample package.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = "0.9.11"
DIST_ROOT = ROOT / "dist" / "desktop"
FINAL_DIR = DIST_ROOT / f"AgentTransfer-{VERSION}"
WORK_DIR = DIST_ROOT / ".build"
SOURCE_ZIP = DIST_ROOT / f"AgentTransfer-{VERSION}.zip"
EXE_ZIP = DIST_ROOT / f"AgentTransfer-{VERSION}-exe.zip"
BACKEND_TOOLS = (
    "agenttransfer.py",
    "review_gate.py",
    "env_check.py",
    "missing_view.py",
    "at_common.py",
    "mini_schema.py",
    "guard.py",
    "agenttransfer_host.py",
    "passport.py",
    "passport_common.py",
    "host_integrations.py",
    "passport_mcp.py",
    "codex_native.py",
    "claude_native.py",
    "cursor_native.py",
    "antigravity_native.py",
    "claude_integrations.py",
    "detach_jobs.py",
    "zstd_backend.py",
    "draft_extract.py",
    "paste_parse.py",
)


def copy_tree(src: Path, dst: Path, ignore=None) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=ignore)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_base_package(target: Path) -> Path:
    if not SOURCE_ZIP.is_file():
        raise SystemExit(f"missing base package: {SOURCE_ZIP}")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    with zipfile.ZipFile(SOURCE_ZIP) as archive:
        archive.extractall(target)
    return target / f"AgentTransfer-{VERSION}"


def stage_assets(base_package: Path, stage: Path) -> None:
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)

    # UI: source files plus the shared base stylesheet.
    ui = stage / "ui"
    ui.mkdir()
    for name in ("index.html", "host.js", "host.css", "history-view.js"):
        shutil.copy2(ROOT / "app" / "host" / name, ui / name)
    shutil.copy2(ROOT / "app" / "desktop" / "phase4.css", ui / "base.css")

    # Backend scripts that the frozen app calls through the Python shim.
    tools_out = stage / "tools"
    tools_out.mkdir()
    for name in BACKEND_TOOLS:
        shutil.copy2(ROOT / "tools" / name, tools_out / name)

    # Bundled zstd so Codex .jsonl.zst rollouts work without any install.
    zstd_out = stage / "zstd"
    zstd_out.mkdir()
    shutil.copy2(ROOT / "tools" / "zstd" / "zstd.exe", zstd_out / "zstd.exe")
    shutil.copy2(ROOT / "tools" / "zstd" / "LICENSE", zstd_out / "LICENSE")

    # Read-only runtime assets from the released package.
    for name in ("schema", "baseline", "materials"):
        copy_tree(base_package / name, stage / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(base_package / "handoff.agenttransfer", stage / "handoff.agenttransfer")
    copy_tree(base_package / "a-sample", stage / "a-sample", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def add_data_arg(source: Path, dest: str) -> str:
    return f"{source}{os.pathsep}{dest}"


def build(stage: Path) -> Path:
    FINAL_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "AgentTransfer",
        "--distpath",
        str(FINAL_DIR),
        "--workpath",
        str(WORK_DIR / "work"),
        "--specpath",
        str(WORK_DIR / "spec"),
        "--collect-all",
        "webview",
        "--hidden-import",
        "unittest",
        "--hidden-import",
        "unittest.__main__",
        "--hidden-import",
        "unittest.mock",
        "--add-data",
        add_data_arg(stage / "ui", "ui"),
        "--add-data",
        add_data_arg(stage / "schema", "schema"),
        "--add-data",
        add_data_arg(stage / "baseline", "baseline"),
        "--add-data",
        add_data_arg(stage / "materials", "materials"),
        "--add-data",
        add_data_arg(stage / "a-sample", "a-sample"),
        "--add-data",
        add_data_arg(stage / "handoff.agenttransfer", "."),
    ]
    for name in BACKEND_TOOLS:
        command += ["--add-data", add_data_arg(stage / "tools" / name, "tools")]
    command += ["--add-binary", add_data_arg(stage / "zstd" / "zstd.exe", "zstd")]
    command += ["--hidden-import", "guard"]
    command.append(str(ROOT / "tools" / "desktop_app.py"))
    print("running:", " ".join(command), flush=True)
    subprocess.run(command, cwd=str(ROOT), check=True)
    exe = FINAL_DIR / "AgentTransfer.exe"
    if not exe.is_file():
        raise SystemExit("PyInstaller did not produce AgentTransfer.exe")
    return exe


def usage_text() -> str:
    return (
        f"AgentTransfer {VERSION} 单文件本地接手应用（阶段 8 守卫样例）\n\n"
        "1. 双击 AgentTransfer.exe。\n"
        "2. 首次使用点“一键示例接手”，应用会自动创建示例目录并完成恢复。\n"
        "3. 示例包是 A 的半成品交接，剩余任务是实现同一仪器冲突校验；\n"
        "   实现前验收会显示失败，属于预期，请在 TRAE 中完成后再验收。\n"
        "4. 恢复后查看“继续接手”里的守卫卡：已编译 / 钩子已安装 / 仅手动守卫。\n"
        "   未安装钩子时，用工作区 materials/guard/guard.cmd 手动运行静态守卫。\n"
        "5. “运行守卫”只做静态检查；“运行验证”会执行任务卡里的验证命令，需要你确认。\n"
        "6. 钩子只装隔离工作区，不写 B 原仓库 .git/hooks；--no-verify 可以绕过。\n"
        "7. 想接自己的项目，点“选择交接包”，选择 .agenttransfer 文件。\n"
        "8. 接手到 TRAE 工作区时，会自动写入 .trae/mcp.json 并真实自检；TRAE 重新加载后可用。\n"
        "   移动 Passport 或 exe 后，在接上结果卡点“检查 / 修复 MCP 配置”即可恢复。\n"
        "9. MCP 由 AgentTransfer.exe --mcp 提供，不需要安装 Python；接上结果卡里可以检查、修复或移除该配置。\n\n"
        "不需要安装 Python；本机需要 Git 和 TRAE（可选）。\n"
        "异机真人接手尚未实测：A11 与 off-machine.json 仍待做。\n"
        "所有数据只在本机处理，不上传。\n"
    )


def write_delivery(exe: Path) -> None:
    (FINAL_DIR / "使用说明.txt").write_text(usage_text(), encoding="utf-8")
    (FINAL_DIR / "AgentTransfer.exe.sha256").write_text(
        f"{sha256(exe)}  AgentTransfer.exe\n",
        encoding="utf-8",
        newline="\n",
    )
    if EXE_ZIP.exists():
        EXE_ZIP.unlink()
    with zipfile.ZipFile(EXE_ZIP, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in ("AgentTransfer.exe", "使用说明.txt", "AgentTransfer.exe.sha256"):
            archive.write(FINAL_DIR / name, f"AgentTransfer-{VERSION}/{name}")
    EXE_ZIP.with_name(EXE_ZIP.name + ".sha256").write_text(
        f"{sha256(EXE_ZIP)}  {EXE_ZIP.name}\n",
        encoding="utf-8",
        newline="\n",
    )
    print(json.dumps({
        "exe": str(exe),
        "exe_bytes": exe.stat().st_size,
        "exe_sha256": sha256(exe),
        "zip": str(EXE_ZIP),
        "zip_bytes": EXE_ZIP.stat().st_size,
        "zip_sha256": sha256(EXE_ZIP),
        "source_zip_untouched": str(SOURCE_ZIP),
    }, ensure_ascii=False, indent=2), flush=True)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="at-build-") as temp:
        temp_path = Path(temp)
        base = extract_base_package(temp_path / "base")
        stage = temp_path / "stage"
        stage_assets(base, stage)
        exe = build(stage)
        write_delivery(exe)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
