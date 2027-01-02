"""Phase 29 release builder for AgentTransfer V1.0.1 candidate artifacts.

Outputs:
- dist/phase29/release/AgentTransfer-1.0.1/ (portable folder with AgentTransfer.exe)
- dist/phase29/release/AgentTransfer-1.0.1-portable.zip
- dist/phase29/release/AgentTransfer-1.0.1-Setup.exe (Windows installer/uninstaller)
- SHA256SUMS.txt / *.sha256 / build-info.json

Source workspace stays at 0.9.11 for legacy regression tests; the staged release
copies are stamped 1.0.1 with package-manifest.json release_channel=candidate.
The 1.0.0 artifacts under dist/phase28/release/ are left untouched.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
VERSION = "1.0.1"
APP_NAME = "AgentTransfer"
OUT_DIR = ROOT / "dist" / "phase29"
RELEASE_DIR = OUT_DIR / "release"
BUILD_DIR = OUT_DIR / ".build"
BASE_PACKAGE = ROOT / "dist" / "desktop" / "AgentTransfer-0.9.11"

RUNTIME_HIDDEN_IMPORTS = [
    "agenttransfer_host",
    "attach_dispatch",
    "context_history",
    "context_filter",
    "semantic_selector",
    "model_provider",
    "unified_console",
    "unified_store",
    "unified_data",
    "portable_handoff",
    "switch_engine",
    "dev_memory",
    "reliability",
    "guard",
    "trae_hooks",
    "file_association",
    "host_integrations",
    "claude_native",
    "claude_integrations",
    "claude_desktop",
    "cryptography",
    "cryptography.hazmat.primitives.ciphers.aead",
    "codex_native",
    "cursor_native",
    "antigravity_native",
    "detach_jobs",
    "source_adapters",
    "draft_extract",
    "paste_parse",
    "passport",
    "passport_common",
    "passport_mcp",
    "review_gate",
    "zstd_backend",
    "unittest",
    "unittest.mock",
    "sqlite3",
    "tkinter",
    "tkinter.filedialog",
    "tkinter.messagebox",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def force_rmtree(path: Path) -> None:
    if not path.exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


def runtime_tool_names() -> list[str]:
    names = []
    for path in sorted(TOOLS.glob("*.py")):
        name = path.name
        if name.startswith(("test_", "phase", "build_", "publish_", "freeze_", "init_", "make_", "run_e2e")):
            continue
        names.append(name)
    return names


def copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def stage_release(stage: Path) -> dict:
    stage.mkdir(parents=True, exist_ok=True)
    ui = stage / "ui"
    ui.mkdir()
    for name in ("console.html", "console.js", "console.css", "history-view.js", "index.html", "host.js", "host.css"):
        shutil.copy2(ROOT / "app" / "host" / name, ui / name)
    (ui / "assets").mkdir()
    for name in ("give.png", "receive.png", "mark.png"):
        shutil.copy2(ROOT / "app" / "host" / "assets" / name, ui / "assets" / name)
    shutil.copy2(ROOT / "app" / "desktop" / "phase4.css", ui / "base.css")

    tools_out = stage / "tools"
    tools_out.mkdir()
    tools = runtime_tool_names()
    for name in tools:
        shutil.copy2(TOOLS / name, tools_out / name)
    # Version stamp only the staged release copies; source tree stays 0.9.11.
    for name in ("desktop_app.py", "agenttransfer_host.py"):
        path = tools_out / name
        text = path.read_text(encoding="utf-8")
        stamped = re.sub(r'APP_VERSION = "0\.9\.11"', f'APP_VERSION = "{VERSION}"', text, count=1)
        if stamped == text:
            raise SystemExit(f"未能为 {name} 写入发布版本号")
        path.write_text(stamped, encoding="utf-8", newline="\n")

    zstd_out = stage / "zstd"
    zstd_out.mkdir()
    shutil.copy2(TOOLS / "zstd" / "zstd.exe", zstd_out / "zstd.exe")
    shutil.copy2(TOOLS / "zstd" / "LICENSE", zstd_out / "LICENSE")

    if not BASE_PACKAGE.is_dir():
        raise SystemExit(f"缺少只读基础运行资产：{BASE_PACKAGE}")
    for name in ("baseline", "materials", "a-sample"):
        copy_tree(BASE_PACKAGE / name, stage / name)
    # 示例项目统一使用「会议室预约系统」真实 Git 仓库。
    demo_repo_src = ROOT / "sample" / "meeting-room-booking"
    if (demo_repo_src / ".git").exists():
        demo_repo_dst = stage / "a-sample" / "repo"
        if demo_repo_dst.exists():
            shutil.rmtree(demo_repo_dst)
        copy_tree(demo_repo_src, demo_repo_dst)
    # 当前工作区 schema 是权威契约（含 hook_event / capture_method 等增量）；
    # 基础包仅提供历史只读资产，避免冻结产物落到旧 schema。
    schema_src = ROOT / "schema"
    if not (schema_src / "agentpassport.v0.schema.json").is_file():
        raise SystemExit(f"缺少工作区 schema：{schema_src}")
    copy_tree(schema_src, stage / "schema")
    demo_passport_src = ROOT / "sample" / "agent-passport-demo"
    if not demo_passport_src.is_dir() or not (demo_passport_src / "manifest.json").is_file():
        raise SystemExit(f"缺少 Agent Passport 示例资产：{demo_passport_src}")
    copy_tree(demo_passport_src, stage / "a-sample" / "agent-passport")
    shutil.copy2(BASE_PACKAGE / "handoff.agenttransfer", stage / "handoff.agenttransfer")

    docs_src = {
        "首次连接指南.md": ROOT / "docs" / "首次连接指南.md",
        "操作教程.md": ROOT / "docs" / "操作教程.md",
        "版本说明.md": ROOT / "docs" / "版本说明-1.0.1.md",
        "使用说明.txt": ROOT / "docs" / "使用说明-1.0.1.txt",
    }
    missing = [str(p) for p in docs_src.values() if not p.is_file()]
    if missing:
        raise SystemExit(f"缺少发布文档：{missing}")
    for dest_name, src in docs_src.items():
        shutil.copy2(src, stage / dest_name)
    assets_src = ROOT / "docs" / "assets" / "phase28"
    if assets_src.is_dir():
        copy_tree(assets_src, stage / "assets" / "phase28")

    manifest = {
        "schema_version": "agenttransfer.package-manifest.v1",
        "app": APP_NAME,
        "package_version": VERSION,
        "source_version_before_release_stamp": "0.9.11",
        "release_channel": "candidate_external_validation_pending",
        "built_at": now_iso(),
        "blocked_external_items": [
            "真实 Codex / Claude Code / TRAE 三端首条消息、续聊与按需找回实测",
            "真实模型凭证的智能筛选外发验证",
            "V11 未安装 TRAE 的普通用户验收",
            "V19 最强干扰环境（真人/真实多模型）",
            "A11 真实异机/跨账号/非开发者验收",
            "第二十七阶段真实 27 组对照试验",
        ],
        "runtime_tools": tools,
        "ui": [
            "console.html", "console.js", "console.css", "history-view.js", "index.html", "host.js", "host.css", "base.css",
            "assets/give.png", "assets/receive.png", "assets/mark.png",
        ],
        "docs": list(docs_src),
    }
    (stage / "package-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def _add_data_arg(source: Path, dest: str) -> str:
    return f"{source}{os.pathsep}{dest}"


def build_portable_exe(stage: Path) -> Path:
    release_dir = RELEASE_DIR
    release_dir.mkdir(parents=True, exist_ok=True)
    work_dir = BUILD_DIR / "portable"
    work_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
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
        str(release_dir),
        "--workpath",
        str(work_dir / "work"),
        "--specpath",
        str(work_dir / "spec"),
        "--paths",
        str(stage / "tools"),
        "--collect-all",
        "webview",
        "--add-data",
        _add_data_arg(stage / "ui", "ui"),
        "--add-data",
        _add_data_arg(stage / "schema", "schema"),
        "--add-data",
        _add_data_arg(stage / "baseline", "baseline"),
        "--add-data",
        _add_data_arg(stage / "materials", "materials"),
        "--add-data",
        _add_data_arg(stage / "a-sample", "a-sample"),
        "--add-data",
        _add_data_arg(stage / "handoff.agenttransfer", "."),
        "--add-data",
        _add_data_arg(stage / "package-manifest.json", "."),
        "--add-data",
        _add_data_arg(stage / "tools", "tools"),
        "--add-binary",
        _add_data_arg(stage / "zstd" / "zstd.exe", "zstd"),
        "--add-data",
        _add_data_arg(stage / "zstd" / "LICENSE", "zstd"),
    ]
    for name in ("首次连接指南.md", "操作教程.md", "版本说明.md", "使用说明.txt"):
        cmd += ["--add-data", _add_data_arg(stage / name, ".")]
    if (stage / "assets" / "phase28").is_dir():
        cmd += ["--add-data", _add_data_arg(stage / "assets" / "phase28", "assets/phase28")]
    for hidden in RUNTIME_HIDDEN_IMPORTS:
        cmd += ["--hidden-import", hidden]
    cmd.append(str(stage / "tools" / "desktop_app.py"))
    print("building portable exe ...", flush=True)
    cp = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0:
        tail = (cp.stdout or "")[-3000:] + "\n" + (cp.stderr or "")[-3000:]
        raise SystemExit(f"PyInstaller portable build failed:\n{tail}")
    exe = release_dir / "AgentTransfer.exe"
    if not exe.is_file():
        raise SystemExit("PyInstaller 未生成 AgentTransfer.exe")
    return exe


def assemble_portable(exe: Path, stage: Path) -> dict:
    folder = RELEASE_DIR / f"{APP_NAME}-{VERSION}"
    if folder.exists():
        force_rmtree(folder)
    folder.mkdir(parents=True)
    shutil.copy2(exe, folder / "AgentTransfer.exe")
    exe.unlink()
    for name in ("首次连接指南.md", "操作教程.md", "版本说明.md", "使用说明.txt", "package-manifest.json"):
        shutil.copy2(stage / name, folder / name)
    if (stage / "assets").is_dir():
        copy_tree(stage / "assets", folder / "assets")
    (folder / "AgentTransfer.exe.sha256").write_text(
        f"{sha256(folder / 'AgentTransfer.exe')}  AgentTransfer.exe\n", encoding="utf-8", newline="\n"
    )
    zip_path = RELEASE_DIR / f"{APP_NAME}-{VERSION}-portable.zip"
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                zf.write(path, f"{APP_NAME}-{VERSION}/{path.relative_to(folder).as_posix()}")
    (zip_path.with_name(zip_path.name + ".sha256")).write_text(
        f"{sha256(zip_path)}  {zip_path.name}\n", encoding="utf-8", newline="\n"
    )
    return {
        "portable_folder": str(folder),
        "portable_exe": str(folder / "AgentTransfer.exe"),
        "portable_exe_bytes": (folder / "AgentTransfer.exe").stat().st_size,
        "portable_exe_sha256": sha256(folder / "AgentTransfer.exe"),
        "portable_zip": str(zip_path),
        "portable_zip_bytes": zip_path.stat().st_size,
        "portable_zip_sha256": sha256(zip_path),
    }


def build_installer(payload_folder: Path) -> dict:
    work_dir = BUILD_DIR / "installer"
    work_dir.mkdir(parents=True, exist_ok=True)
    name = f"{APP_NAME}-{VERSION}-Setup"
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        name,
        "--distpath",
        str(RELEASE_DIR),
        "--workpath",
        str(work_dir / "work"),
        "--specpath",
        str(work_dir / "spec"),
        "--add-data",
        _add_data_arg(payload_folder, "payload"),
        "--hidden-import",
        "tkinter",
        "--hidden-import",
        "tkinter.messagebox",
        "--hidden-import",
        "tkinter.filedialog",
        "--hidden-import",
        "winreg",
        str(TOOLS / "phase29_installer.py"),
    ]
    print("building installer exe ...", flush=True)
    cp = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0:
        tail = (cp.stdout or "")[-3000:] + "\n" + (cp.stderr or "")[-3000:]
        raise SystemExit(f"PyInstaller installer build failed:\n{tail}")
    setup = RELEASE_DIR / f"{name}.exe"
    if not setup.is_file():
        raise SystemExit("PyInstaller 未生成安装包")
    (RELEASE_DIR / f"{name}.exe.sha256").write_text(
        f"{sha256(setup)}  {setup.name}\n", encoding="utf-8", newline="\n"
    )
    return {
        "setup_exe": str(setup),
        "setup_bytes": setup.stat().st_size,
        "setup_sha256": sha256(setup),
    }


def write_checksums(items: list[dict]) -> Path:
    lines = []
    for item in items:
        for key in ("portable_exe", "portable_zip", "setup_exe"):
            if item.get(key):
                p = Path(item[key])
                lines.append(f"{sha256(p)}  {p.relative_to(RELEASE_DIR).as_posix()}")
    path = RELEASE_DIR / "SHA256SUMS.txt"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def main() -> int:
    started = time.perf_counter()
    for path in (RELEASE_DIR, BUILD_DIR):
        if path.exists():
            force_rmtree(path)
    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    stage = BUILD_DIR / "stage"
    manifest = stage_release(stage)
    exe = build_portable_exe(stage)
    portable = assemble_portable(exe, stage)
    installer = build_installer(Path(portable["portable_folder"]))
    checksums = write_checksums([portable, installer])
    info = {
        "schema_version": "agenttransfer.phase29-build.v1",
        "generated_at": now_iso(),
        "version": VERSION,
        "release_channel": "candidate_external_validation_pending",
        "source_version": "0.9.11",
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "manifest": manifest,
        "portable": portable,
        "installer": installer,
        "checksums_file": str(checksums),
        "checksums_sha256": sha256(checksums),
    }
    (OUT_DIR / "build-info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(
        {
            "version": VERSION,
            "portable_folder": portable["portable_folder"],
            "portable_zip": portable["portable_zip"],
            "setup_exe": installer["setup_exe"],
            "duration_ms": info["duration_ms"],
        },
        ensure_ascii=False,
        indent=2,
    ), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
