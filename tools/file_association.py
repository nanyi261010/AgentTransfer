"""Windows file association for `.agentpassport` portable handoff packages.

Uses only HKCU (no administrator rights). Registration backs up any previous
association values so `unregister` can restore the prior state instead of
blindly deleting user settings.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent

PROG_ID = "AgentTransfer.PassportPackage"
EXTENSION = ".agentpassport"
DESCRIPTION = "AgentTransfer 通用交接包"
BASE_KEY = r"Software\Classes"


class FileAssociationError(RuntimeError):
    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def _default_runtime() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "AgentTransfer" / "runtime"


def _is_windows() -> bool:
    return os.name == "nt"


def build_open_command(executable: str | Path | None = None, *, frozen: bool | None = None) -> str:
    """Return the shell open command with a quoted `%1` placeholder."""
    if frozen is None:
        frozen = bool(getattr(sys, "frozen", False))
    if executable:
        exe = Path(executable)
        if frozen or exe.suffix.lower() == ".exe":
            return f'"{exe}" --open "%1"'
        return f'"{exe}" "{ROOT / "tools" / "desktop_app.py"}" --open "%1"'
    if frozen:
        return f'"{Path(sys.executable)}" --open "%1"'
    python_exe = Path(sys.executable)
    script = ROOT / "tools" / "desktop_app.py"
    return f'"{python_exe}" "{script}" --open "%1"'


def _winreg():
    if not _is_windows():
        raise FileAssociationError("unsupported_platform", "文件关联仅支持 Windows 注册表。")
    try:
        import winreg  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise FileAssociationError("winreg_unavailable", "当前 Python 缺少 winreg 模块。") from exc
    return winreg


def _read_value(winreg, subkey: str, name: str | None = None):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, name or "")
            return value
    except FileNotFoundError:
        return None
    except OSError:
        return None


def _key_exists(winreg, subkey: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ):
            return True
    except OSError:
        return False


def _set_value(winreg, subkey: str, name: str | None, value: str) -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, name or "", 0, winreg.REG_SZ, value)


def _delete_value(winreg, subkey: str, name: str | None = None) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name or "")
    except OSError:
        pass


def _delete_tree(winreg, subkey: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_tree(winreg, subkey + "\\" + child)
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except OSError:
        pass


def _paths() -> dict:
    ext_key = BASE_KEY + "\\" + EXTENSION
    prog_key = BASE_KEY + "\\" + PROG_ID
    return {
        "ext_key": ext_key,
        "ext_default": "默认扩展名关联 (HKCU)",
        "prog_key": prog_key,
        "prog_default": "文件类型说明",
        "icon_key": prog_key + r"\DefaultIcon",
        "command_key": prog_key + r"\shell\open\command",
        "command": "打开命令",
    }


def _backup_path(runtime: str | Path | None = None) -> Path:
    if runtime:
        return Path(runtime).expanduser() / "file-association-backup.json"
    return _default_runtime() / "file-association-backup.json"


def _read_backup(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def query_file_association(*, executable: str | Path | None = None) -> dict:
    if not _is_windows():
        return {
            "platform": sys.platform,
            "supported": False,
            "registered": False,
            "matches_current": False,
            "reason": "unsupported_platform",
        }
    winreg = _winreg()
    paths = _paths()
    ext_default = _read_value(winreg, paths["ext_key"])
    prog_default = _read_value(winreg, paths["prog_key"])
    command = _read_value(winreg, paths["command_key"])
    expected = build_open_command(executable)
    return {
        "platform": sys.platform,
        "supported": True,
        "registered": ext_default == PROG_ID and bool(command),
        "extension": EXTENSION,
        "prog_id": PROG_ID,
        "extension_default": ext_default,
        "prog_default": prog_default,
        "description": DESCRIPTION,
        "command": command,
        "expected_command": expected,
        "matches_current": bool(command) and _norm(command) == _norm(expected),
        "paths": paths,
    }


def _norm(value: str) -> str:
    return str(value or "").strip().replace("/", "\\").lower()


def register_file_association(*, executable: str | Path | None = None, runtime: str | Path | None = None) -> dict:
    if not _is_windows():
        raise FileAssociationError("unsupported_platform", "文件关联仅支持 Windows。")
    winreg = _winreg()
    paths = _paths()
    backup_path = _backup_path(runtime)
    previous = {
        "captured_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ext_existed": _key_exists(winreg, paths["ext_key"]),
        "ext_default": _read_value(winreg, paths["ext_key"]),
        "prog_existed": _key_exists(winreg, paths["prog_key"]),
        "prog_default": _read_value(winreg, paths["prog_key"]),
        "icon_existed": _key_exists(winreg, paths["icon_key"]),
        "icon_default": _read_value(winreg, paths["icon_key"]),
        "command_existed": _key_exists(winreg, paths["command_key"]),
        "command": _read_value(winreg, paths["command_key"]),
    }
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(previous, ensure_ascii=False, indent=2), encoding="utf-8")
    command = build_open_command(executable)
    icon = f'"{Path(executable)}",0' if executable and (Path(executable).suffix.lower() == ".exe") else f'"{Path(sys.executable)}",0'
    try:
        _set_value(winreg, paths["ext_key"], None, PROG_ID)
        _set_value(winreg, paths["prog_key"], None, DESCRIPTION)
        _set_value(winreg, paths["icon_key"], None, icon)
        _set_value(winreg, paths["command_key"], None, command)
    except OSError as exc:
        # best-effort rollback to the captured state
        try:
            _restore_from_backup(winreg, previous, paths)
        except Exception:
            pass
        raise FileAssociationError(
            "registry_write_failed", "写入 HKCU 文件关联失败。", str(exc)
        ) from exc
    status = query_file_association(executable=executable)
    status.update(
        {
            "action": "register",
            "backup_path": str(backup_path.resolve()),
            "previous": previous,
            "changed": True,
        }
    )
    return status


def _restore_from_backup(winreg, previous: dict, paths: dict) -> None:
    if previous.get("command_existed"):
        if previous.get("command") is not None:
            _set_value(winreg, paths["command_key"], None, previous["command"])
    else:
        _delete_value(winreg, paths["command_key"], None)
    if previous.get("icon_existed"):
        if previous.get("icon_default") is not None:
            _set_value(winreg, paths["icon_key"], None, previous["icon_default"])
    else:
        _delete_value(winreg, paths["icon_key"], None)
    if previous.get("prog_existed"):
        if previous.get("prog_default") is not None:
            _set_value(winreg, paths["prog_key"], None, previous["prog_default"])
    else:
        _delete_tree(winreg, paths["prog_key"])
    if previous.get("ext_existed"):
        if previous.get("ext_default") is not None:
            _set_value(winreg, paths["ext_key"], None, previous["ext_default"])
    else:
        _delete_tree(winreg, paths["ext_key"])


def unregister_file_association(*, executable: str | Path | None = None, runtime: str | Path | None = None) -> dict:
    if not _is_windows():
        raise FileAssociationError("unsupported_platform", "文件关联仅支持 Windows。")
    winreg = _winreg()
    paths = _paths()
    backup_path = _backup_path(runtime)
    previous = _read_backup(backup_path)
    if previous is None:
        # No backup: only remove entries if they point at our ProgID/command.
        current = query_file_association(executable=executable)
        if current.get("registered"):
            _delete_tree(winreg, paths["prog_key"])
            if current.get("extension_default") == PROG_ID:
                _delete_tree(winreg, paths["ext_key"])
        restored = False
    else:
        _restore_from_backup(winreg, previous, paths)
        restored = True
        try:
            backup_path.unlink()
        except OSError:
            pass
    status = query_file_association(executable=executable)
    status.update(
        {
            "action": "unregister",
            "restored_previous": restored,
            "backup_path": str(backup_path.resolve()),
            "previous": previous,
        }
    )
    return status


def perform(action: str, *, executable: str | Path | None = None, runtime: str | Path | None = None) -> dict:
    value = str(action or "status").strip().lower()
    if value in ("status", "query", "inspect"):
        return {"action": "status", **query_file_association(executable=executable)}
    if value in ("register", "install"):
        return register_file_association(executable=executable, runtime=runtime)
    if value in ("unregister", "remove", "uninstall"):
        return unregister_file_association(executable=executable, runtime=runtime)
    raise FileAssociationError(
        "bad_action", "操作必须是 status、register 或 unregister。", {"action": action}
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="管理 .agentpassport 文件关联")
    parser.add_argument("action", nargs="?", default="status", choices=["status", "register", "unregister"])
    parser.add_argument("--executable", default="", help="关联启动的可执行文件路径（可选）")
    parser.add_argument("--runtime", default="", help="备份文件所在 runtime 目录（可选）")
    args = parser.parse_args(argv)
    try:
        result = perform(
            args.action,
            executable=args.executable or None,
            runtime=args.runtime or None,
        )
    except FileAssociationError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": exc.message, "detail": exc.detail}}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
