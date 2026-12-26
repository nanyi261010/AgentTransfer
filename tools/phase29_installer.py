"""Phase 29 Windows installer/uninstaller (standalone PyInstaller executable).

Supports:
- GUI launch via Tk when no CLI flags are given.
- Silent install/upgrade: --silent --install-dir ... --data-dir ...
- Silent uninstall: --uninstall --silent --install-dir ... --data-dir ...
- Upgrade preservation of user data directory.
- Start Menu/Desktop shortcuts (override dirs for tests), HKCU uninstall entry.
- Uninstall removes managed TRAE hook entries listed in <data>/runtime/uninstall-hooks.json
  via the installed AgentTransfer.exe, preserving user-owned hook entries.
- Uninstall only removes a .agentpassport file association if it points at this install.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
import winreg
from pathlib import Path

APP_NAME = "AgentTransfer"
APP_VERSION = "1.0.1"
DEFAULT_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AgentTransfer"


def default_data_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AgentTransfer"


def default_install_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Programs" / APP_NAME


def default_start_menu_dir() -> Path:
    appdata = os.environ.get("APPDATA") or str(Path.home())
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def default_desktop_dir() -> Path:
    override = os.environ.get("AT_P29_DESKTOP_DIR")
    if override:
        return Path(override)
    return Path.home() / "Desktop"


def payload_dir() -> Path:
    env = os.environ.get("AT_P29_INSTALLER_PAYLOAD")
    if env and Path(env).is_dir():
        return Path(env).resolve()
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and (Path(meipass) / "payload").is_dir():
        return Path(meipass) / "payload"
    return Path(__file__).resolve().parent.parent / "dist" / "phase29" / "release" / f"{APP_NAME}-{APP_VERSION}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _remove_tree(path: Path) -> None:
    if not path.exists():
        return

    def _retry(func, target, exc):
        try:
            os.chmod(target, 0o700)
            func(target)
        except OSError:
            raise exc

    last_error: OSError | None = None
    for attempt in range(6):
        if not path.exists():
            return
        try:
            shutil.rmtree(path, onexc=_retry)
            return
        except OSError as exc:
            last_error = exc
            if attempt < 5:
                time.sleep(0.5)
    if last_error is not None:
        raise last_error


def _create_shortcut(lnk_path: Path, target: Path, workdir: Path, description: str) -> bool:
    try:
        lnk_path.parent.mkdir(parents=True, exist_ok=True)
        ps = (
            "$w = New-Object -ComObject WScript.Shell; "
            f"$s = $w.CreateShortcut('{str(lnk_path).replace(chr(39), chr(39) * 2)}'); "
            f"$s.TargetPath = '{str(target).replace(chr(39), chr(39) * 2)}'; "
            f"$s.WorkingDirectory = '{str(workdir).replace(chr(39), chr(39) * 2)}'; "
            f"$s.Description = '{description.replace(chr(39), chr(39) * 2)}'; "
            "$s.Save()"
        )
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=20,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return cp.returncode == 0 and lnk_path.is_file()
    except (OSError, subprocess.SubprocessError):
        return False


def _write_registry(key_path: str, values: dict[str, str]) -> None:
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(value))


def _delete_registry(key_path: str) -> bool:
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
        return True
    except FileNotFoundError:
        return False


def _decode_output(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _run_installed(install_dir: Path, args: list[str], timeout: float = 30.0) -> dict:
    exe = install_dir / "AgentTransfer.exe"
    if not exe.is_file():
        return {"ok": False, "returncode": None, "stdout": "", "stderr": "missing AgentTransfer.exe"}
    try:
        cp = subprocess.run(
            [str(exe), *args],
            capture_output=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "ok": cp.returncode == 0,
            "returncode": cp.returncode,
            "stdout": _decode_output(cp.stdout),
            "stderr": _decode_output(cp.stderr),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def install(args: argparse.Namespace) -> dict:
    payload = payload_dir().resolve()
    if not (payload / "AgentTransfer.exe").is_file():
        raise RuntimeError(f"安装包缺少负载目录或 AgentTransfer.exe：{payload}")
    install_dir = Path(args.install_dir).expanduser().resolve() if args.install_dir else default_install_dir()
    data_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else default_data_dir()
    manifest_path = install_dir / "install-manifest.json"
    if install_dir.exists():
        if not install_dir.is_dir():
            raise RuntimeError(f"所选安装位置不是文件夹：{install_dir}")
        if any(install_dir.iterdir()) and not manifest_path.is_file():
            raise RuntimeError(
                "所选安装位置非空且不是已有 AgentTransfer 安装目录；"
                "请选择空文件夹，或选择已有 AgentTransfer 安装目录进行升级。"
            )
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    previous_version = None
    if manifest_path.is_file():
        try:
            previous_version = json.loads(manifest_path.read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError):
            previous_version = None

    staging = install_dir.with_name(install_dir.name + f".staging-{uuid.uuid4().hex[:8]}")
    if staging.exists():
        _remove_tree(staging)
    shutil.copytree(payload, staging)
    if install_dir.exists():
        _remove_tree(install_dir)
    os.replace(staging, install_dir)

    uninstaller = install_dir.parent / f"{APP_NAME}-Uninstall.exe"
    if Path(sys.executable).resolve() != uninstaller.resolve():
        shutil.copyfile(sys.executable, uninstaller)

    manifest = {
        "schema_version": "agenttransfer.install-manifest.v1",
        "app": APP_NAME,
        "version": APP_VERSION,
        "previous_version": previous_version,
        "installed_at": now_iso(),
        "install_dir": str(install_dir),
        "data_dir": str(data_dir),
        "uninstaller": str(uninstaller),
        "registry_key": None if args.no_registry else args.registry_key,
        "shortcuts": [],
        "release_channel": "candidate_external_validation_pending",
    }

    if not args.no_shortcuts:
        start_dir = Path(args.start_menu_dir).expanduser().resolve() if args.start_menu_dir else default_start_menu_dir()
        desktop_dir = Path(args.desktop_dir).expanduser().resolve() if args.desktop_dir else default_desktop_dir()
        targets = [
            start_dir / f"{APP_NAME}.lnk",
            desktop_dir / f"{APP_NAME}.lnk",
        ]
        if args.test_shortcut_dir:
            test_dir = Path(args.test_shortcut_dir).expanduser().resolve()
            targets = [test_dir / f"{APP_NAME}-StartMenu.lnk", test_dir / f"{APP_NAME}-Desktop.lnk"]
        for lnk in targets:
            if _create_shortcut(lnk, install_dir / "AgentTransfer.exe", install_dir, f"{APP_NAME} {APP_VERSION}"):
                manifest["shortcuts"].append(str(lnk))

    if not args.no_registry:
        _write_registry(
            args.registry_key,
            {
                "DisplayName": f"{APP_NAME} {APP_VERSION}",
                "DisplayVersion": APP_VERSION,
                "Publisher": APP_NAME,
                "InstallLocation": str(install_dir),
                "DisplayIcon": str(install_dir / "AgentTransfer.exe"),
                "UninstallString": f'"{uninstaller}" --uninstall --silent --install-dir "{install_dir}" --data-dir "{data_dir}"',
                "QuietUninstallString": f'"{uninstaller}" --uninstall --silent --install-dir "{install_dir}" --data-dir "{data_dir}"',
            },
        )

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result = {
        "action": "install",
        "ok": True,
        "version": APP_VERSION,
        "previous_version": previous_version,
        "upgraded": bool(previous_version and previous_version != APP_VERSION),
        "install_dir": str(install_dir),
        "data_dir": str(data_dir),
        "uninstaller": str(uninstaller),
        "shortcuts": manifest["shortcuts"],
        "registry_key": manifest["registry_key"],
        "files_installed": sum(1 for p in install_dir.rglob("*") if p.is_file()),
    }
    return result


def uninstall(args: argparse.Namespace) -> dict:
    install_dir = Path(args.install_dir).expanduser().resolve() if args.install_dir else default_install_dir()
    data_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else default_data_dir()
    manifest = {}
    manifest_path = install_dir / "install-manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}

    hook_cleanup = []
    manifest_hooks = data_dir / "runtime" / "uninstall-hooks.json"
    if manifest_hooks.is_file():
        try:
            hook_data = json.loads(manifest_hooks.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hook_data = {}
        stable_script = data_dir / "runtime" / "hooks" / "trae_hooks.py"
        fallback_script = install_dir / "tools" / "trae_hooks.py"
        for item in hook_data.get("projects") or []:
            root = str(item.get("root_path") or "")
            if not root:
                continue
            tool_script = stable_script if stable_script.is_file() else fallback_script
            res = _run_installed(install_dir, [str(tool_script), "uninstall", "--project", root])
            hook_cleanup.append(
                {
                    "root_path": root,
                    "ok": res["ok"],
                    "returncode": res["returncode"],
                    "stdout": res["stdout"].strip()[-400:],
                    "stderr": res["stderr"].strip()[-400:],
                }
            )

    association = {"checked": False, "unregistered": False, "reason": "not checked"}
    res = _run_installed(install_dir, ["--file-association-status"])
    if res["returncode"] == 0:
        try:
            status = json.loads(res["stdout"])
            association["checked"] = True
            command = str(status.get("command") or "")
            if status.get("registered") and str(install_dir).lower() in command.lower():
                unreg = _run_installed(install_dir, ["--unregister-file-association"])
                association["unregistered"] = bool(unreg["ok"])
                association["reason"] = "removed association owned by this install"
            elif status.get("registered"):
                association["reason"] = "association points to another executable; left untouched"
            else:
                association["reason"] = "no association registered"
        except ValueError:
            association["reason"] = "status output not JSON"
    else:
        association["reason"] = res.get("stderr") or "installed exe unavailable"

    shortcuts_removed = []
    for shortcut in manifest.get("shortcuts") or []:
        p = Path(shortcut)
        if p.is_file():
            try:
                p.unlink()
                shortcuts_removed.append(str(p))
            except OSError:
                pass
    # Also remove known default shortcuts if manifest missing.
    for lnk in (
        default_start_menu_dir() / f"{APP_NAME}.lnk",
        default_desktop_dir() / f"{APP_NAME}.lnk",
    ):
        if lnk.is_file():
            try:
                lnk.unlink()
                shortcuts_removed.append(str(lnk))
            except OSError:
                pass

    registry_removed = False
    reg_key = manifest.get("registry_key") or (None if args.no_registry else args.registry_key)
    if reg_key:
        registry_removed = _delete_registry(reg_key)

    program_files_removed = False
    if install_dir.exists():
        _remove_tree(install_dir)
        program_files_removed = not install_dir.exists()

    purged_data = False
    if args.purge_data and data_dir.exists():
        _remove_tree(data_dir)
        purged_data = not data_dir.exists()

    if manifest_hooks.is_file() and not args.purge_data:
        try:
            manifest_hooks.unlink()
        except OSError:
            pass

    result = {
        "action": "uninstall",
        "ok": program_files_removed,
        "version": manifest.get("version"),
        "install_dir": str(install_dir),
        "data_dir": str(data_dir),
        "program_files_removed": program_files_removed,
        "shortcuts_removed": shortcuts_removed,
        "registry_removed": registry_removed,
        "hooks_cleanup": hook_cleanup,
        "file_association": association,
        "user_data_preserved": data_dir.exists() and not purged_data,
        "purged_data": purged_data,
    }
    return result


def run_gui() -> int:
    import tkinter as tk
    from tkinter import filedialog, messagebox

    root = tk.Tk()
    root.title(f"{APP_NAME} {APP_VERSION} 安装程序")
    root.geometry("700x480")
    root.resizable(False, False)
    tk.Label(root, text=f"{APP_NAME} {APP_VERSION}", font=("Microsoft YaHei", 18, "bold")).pack(pady=(22, 6))
    tk.Label(root, text="本地优先的 AI 会话管理、开发记忆与项目交接桌面软件").pack()

    install_var = tk.StringVar(value=str(default_install_dir()))
    data_var = tk.StringVar(value=str(default_data_dir()))
    last_install_dir = {"path": ""}

    form = tk.Frame(root)
    form.pack(fill="x", padx=28, pady=(18, 8))

    def choose_directory(var: tk.StringVar, title: str) -> None:
        current = Path(var.get().strip() or str(Path.home())).expanduser()
        initial = current if current.is_dir() else (current.parent if current.parent.is_dir() else Path.home())
        chosen = filedialog.askdirectory(
            parent=root,
            title=title,
            initialdir=str(initial),
            mustexist=False,
        )
        if chosen:
            var.set(str(Path(chosen).resolve()))

    def add_path_row(row: int, label: str, var: tk.StringVar, dialog_title: str) -> None:
        tk.Label(form, text=label, anchor="w").grid(row=row, column=0, sticky="w", pady=6)
        entry = tk.Entry(form, textvariable=var, width=62)
        entry.grid(row=row, column=1, sticky="we", padx=(10, 8), pady=6)
        tk.Button(
            form,
            text="选择位置…",
            width=11,
            command=lambda: choose_directory(var, dialog_title),
        ).grid(row=row, column=2, sticky="e", pady=6)

    add_path_row(0, "安装位置（程序文件）", install_var, "选择 AgentTransfer 安装位置")
    add_path_row(1, "用户数据位置", data_var, "选择 AgentTransfer 用户数据位置")
    form.columnconfigure(1, weight=1)

    tk.Label(
        root,
        text="提示：升级会替换安装位置内的程序文件，请先退出正在运行的 AgentTransfer。\n"
        "卸载默认保留用户数据；卸载程序位于安装位置旁的 AgentTransfer-Uninstall.exe。",
        fg="#64748b",
        justify="left",
        anchor="w",
    ).pack(fill="x", padx=30, pady=(4, 10))

    status = tk.Label(root, text="准备就绪", fg="#0f766e")
    status.pack(pady=4)

    def open_folder(path_text: str | None) -> None:
        target_text = path_text or install_var.get().strip() or str(default_install_dir())
        target = Path(target_text).expanduser()
        if target.is_dir():
            os.startfile(str(target))  # type: ignore[attr-defined]
        else:
            messagebox.showinfo("未找到目录", f"目录不存在：\n{target}", parent=root)

    def do_install() -> None:
        install_dir = install_var.get().strip() or str(default_install_dir())
        data_dir = data_var.get().strip() or str(default_data_dir())
        try:
            status.config(text="正在安装…", fg="#b45309")
            root.update_idletasks()
            result = install(argparse.Namespace(
                install_dir=install_dir,
                data_dir=data_dir,
                no_shortcuts=False,
                no_registry=False,
                registry_key=DEFAULT_REG_KEY,
                start_menu_dir="",
                desktop_dir="",
                test_shortcut_dir="",
            ))
            last_install_dir["path"] = result["install_dir"]
            status.config(text=f"已安装 {result['version']} 到 {result['install_dir']}", fg="#0f766e")
            if messagebox.askyesno(
                "安装完成",
                f"已成功安装到：\n{result['install_dir']}\n\n用户数据目录：\n{result['data_dir']}\n\n是否立即打开安装目录？",
                parent=root,
            ):
                open_folder(result["install_dir"])
        except Exception as exc:  # noqa: BLE001
            status.config(text="安装失败", fg="#b91c1c")
            messagebox.showerror(
                "安装失败",
                f"安装失败：\n{exc}\n\n如果升级失败并提示文件被占用，请先退出正在运行的 AgentTransfer 后重试。",
                parent=root,
            )

    btns = tk.Frame(root)
    btns.pack(pady=12)
    tk.Button(btns, text="安装 / 升级", width=16, command=do_install).pack(side="left", padx=6)
    tk.Button(
        btns,
        text="打开安装目录",
        width=16,
        command=lambda: open_folder(last_install_dir["path"] or install_var.get().strip()),
    ).pack(side="left", padx=6)
    tk.Button(btns, text="退出", width=10, command=root.destroy).pack(side="left", padx=6)
    tk.Label(
        root,
        text="卸载会尝试解除本软件管理的 TRAE Hooks 与文件关联，并默认保留用户数据。",
        fg="#64748b",
        justify="center",
    ).pack(pady=8)
    root.mainloop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="AgentTransfer Windows installer")
    p.add_argument("--version", action="store_true")
    p.add_argument("--silent", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--install-dir", default="")
    p.add_argument("--data-dir", default="")
    p.add_argument("--no-shortcuts", action="store_true")
    p.add_argument("--no-registry", action="store_true")
    p.add_argument("--registry-key", default=DEFAULT_REG_KEY)
    p.add_argument("--start-menu-dir", default="")
    p.add_argument("--desktop-dir", default="")
    p.add_argument("--test-shortcut-dir", default="")
    p.add_argument("--purge-data", action="store_true")
    p.add_argument("--report", default="")
    return p


def _safe_print(text: str) -> None:
    stream = getattr(sys, "stdout", None)
    if stream is None:
        return
    try:
        print(text, file=stream, flush=True)
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.version:
        _safe_print(APP_VERSION)
        return 0
    if not args.silent and not args.uninstall:
        return run_gui()
    try:
        result = uninstall(args) if args.uninstall else install(args)
    except Exception as exc:  # noqa: BLE001
        result = {"action": "uninstall" if args.uninstall else "install", "ok": False, "error": str(exc)}
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _safe_print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
