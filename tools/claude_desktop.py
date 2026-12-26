"""Make AgentTransfer-prepared Claude Code workspaces visible in Claude Desktop.

Claude Desktop's local agent mode lists projects ("Spaces") from
``local-agent-mode-sessions/<account>/<org>/spaces.json`` under ``%LOCALAPPDATA%/Claude-3p``
(or an explicit ``CLAUDE_DESKTOP_DATA_DIR``). Folders added through the desktop UI carry
an HMAC-SHA256 ``mac`` signed by the per-profile link key stored in
``spaces-present/<account>/<org>/link-key`` (Electron safeStorage).

This module only appends/updates one Space for the prepared workspace. Existing spaces,
user edits, folders, projects and links are preserved; the original file is backed up
before an atomic rewrite. It never edits MCP configuration or folder trust settings.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

SCHEMA_VERSION = "agenttransfer.claude_desktop.v1"
FOLDER_MAC_PREFIX = b"claude-space-folder-v1\0"
BACKUP_SUFFIX = ".agenttransfer.bak"


class ClaudeDesktopError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def desktop_running() -> bool:
    """Best-effort check whether Claude Desktop is currently running (Windows)."""
    if os.name != "nt":
        return False
    try:
        cp = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq claude.exe", "/NH"],
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return b"claude.exe" in (cp.stdout or b"").lower()
    except Exception:  # noqa: BLE001
        return False


def folder_mac(key: bytes, space_id: str, folder_path: str) -> str:
    message = FOLDER_MAC_PREFIX + space_id.encode("utf-8") + b"\0" + folder_path.encode("utf-8")
    return base64.b64encode(hmac.new(key, message, hashlib.sha256).digest()).decode("ascii")


def verify_folder_mac(key: bytes, space_id: str, folder: dict) -> bool:
    expected = folder_mac(key, space_id, str(folder.get("path") or ""))
    actual = folder.get("mac")
    return isinstance(actual, str) and hmac.compare_digest(expected, actual)


def _dpapi_unprotect(blob: bytes) -> bytes | None:
    if os.name != "nt" or not blob:
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buffer = ctypes.create_string_buffer(blob, len(blob))
        in_blob = DATA_BLOB(len(blob), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        out_blob = DATA_BLOB()
        if not crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
        ):
            return None
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)
    except Exception:  # noqa: BLE001
        return None


def _local_state_path(root: Path) -> Path | None:
    for candidate in (
        root / "Local State",
        root / "User Data" / "Local State",
    ):
        if candidate.is_file():
            return candidate
    return None


def _decrypt_link_key(root: Path, marker_dir: Path) -> tuple[bytes | None, str | None]:
    key_path = marker_dir / "link-key"
    if not key_path.is_file():
        return None, "link_key_missing"
    raw = key_path.read_bytes()
    if not raw:
        return None, "link_key_empty"
    local_state = _local_state_path(root)
    if local_state is None:
        return None, "local_state_missing"
    try:
        state = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, "local_state_unreadable"
    encrypted_key = (state.get("os_crypt") or {}).get("encrypted_key")
    if not isinstance(encrypted_key, str) or not encrypted_key:
        return None, "os_crypt_key_missing"
    try:
        encrypted = base64.b64decode(encrypted_key)
    except ValueError:
        return None, "os_crypt_key_invalid"
    if encrypted.startswith(b"DPAPI"):
        encrypted = encrypted[5:]
    os_key = _dpapi_unprotect(encrypted)
    if not os_key or len(os_key) != 32:
        return None, "os_crypt_key_unavailable"
    if not raw.startswith(b"v10"):
        return None, "link_key_unsupported_format"
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        plain = AESGCM(os_key).decrypt(raw[3:15], raw[15:], None)
    except Exception:  # noqa: BLE001
        return None, "link_key_decrypt_failed"
    try:
        link_key = base64.b64decode(plain, validate=True)
    except ValueError:
        return None, "link_key_decode_failed"
    if len(link_key) != 32:
        return None, "link_key_bad_length"
    return link_key, None


def data_roots(env: dict | None = None) -> list[Path]:
    env = os.environ if env is None else env
    override = str(env.get("CLAUDE_DESKTOP_DATA_DIR") or "").strip()
    if override:
        parts = [part for part in override.split(os.pathsep) if part.strip()]
        return [Path(part).expanduser() for part in parts if Path(part).expanduser().is_dir()]
    roots: list[Path] = []
    for base_name in ("LOCALAPPDATA", "APPDATA"):
        base = str(env.get(base_name) or "").strip()
        if not base:
            continue
        for folder in ("Claude-3p", "Claude"):
            candidate = Path(base) / folder
            if candidate.is_dir() and candidate not in roots:
                roots.append(candidate)
    return roots


def _store_candidates(root: Path) -> list[dict]:
    """Find existing local-agent-mode stores under a Claude data root."""
    stores: list[dict] = []
    seen: set[str] = set()

    def add(spaces_file: Path, account: str, org: str, marker_root: Path | None = None) -> None:
        key = os.path.normcase(str(spaces_file))
        if key in seen:
            return
        seen.add(key)
        stores.append(
            {
                "root": root,
                "spaces_file": spaces_file,
                "store_dir": spaces_file.parent,
                "account": account,
                "org": org,
                "marker_dir": (
                    marker_root / account / org
                    if marker_root is not None
                    else root / "spaces-present" / account / org
                ),
            }
        )

    sessions = root / "local-agent-mode-sessions"
    if sessions.is_dir():
        for account in sorted(p for p in sessions.iterdir() if p.is_dir()):
            if account.name in ("plugin-cache", "skills-plugin"):
                continue
            for org in sorted(p for p in account.iterdir() if p.is_dir()):
                spaces_file = org / "spaces.json"
                if spaces_file.is_file() or any(org.glob("local_*.json")):
                    add(spaces_file, account.name, org.name)
    # Older/alternate layouts seen in desktop scans: <root>/cowork/<account>/<org>/spaces.json
    for layout in ("cowork", "code"):
        layout_dir = root / layout
        if not layout_dir.is_dir():
            continue
        for spaces_file in layout_dir.glob("*/*/spaces.json"):
            parts = spaces_file.relative_to(layout_dir).parts
            if len(parts) >= 3:
                add(spaces_file, parts[0], parts[1], marker_root=root / "spaces-present")
        for spaces_file in layout_dir.glob("*/spaces.json"):
            parts = spaces_file.relative_to(layout_dir).parts
            if len(parts) == 2:
                add(spaces_file, parts[0], "00000000", marker_root=root / "spaces-present")
    return stores


def _norm_folder(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _clean_name(name: str | None, fallback: str) -> str:
    text = " ".join(str(name or "").split()).strip()
    if not text:
        text = "AgentTransfer · " + fallback
    return text[:120]


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.agenttransfer-tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _register_in_store(
    store: dict,
    workspace_path: str,
    *,
    name: str | None,
    now_ms: int,
) -> dict:
    spaces_file: Path = store["spaces_file"]
    marker_dir: Path = store["marker_dir"]
    existed = spaces_file.is_file()
    if existed:
        try:
            raw_text = spaces_file.read_text(encoding="utf-8")
            document = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            raise ClaudeDesktopError(
                "spaces_file_invalid",
                f"Claude 桌面端空间文件无法解析，未做修改: {spaces_file}",
                {"spaces_file": str(spaces_file), "detail": str(exc)},
            ) from exc
        if not isinstance(document, dict) or not isinstance(document.get("spaces"), list):
            raise ClaudeDesktopError(
                "spaces_file_invalid",
                f"Claude 桌面端空间文件结构不符合预期，未做修改: {spaces_file}",
                {"spaces_file": str(spaces_file)},
            )
    else:
        raw_text = None
        document = {"spaces": []}

    spaces = document["spaces"]
    target_norm = _norm_folder(workspace_path)
    existing = None
    existing_folder = None
    for space in spaces:
        if not isinstance(space, dict) or not isinstance(space.get("folders"), list):
            continue
        for folder in space["folders"]:
            if isinstance(folder, dict) and _norm_folder(str(folder.get("path") or "")) == target_norm:
                existing = space
                existing_folder = folder
                break
        if existing is not None:
            break

    link_key, sign_reason = _decrypt_link_key(store["root"], marker_dir)
    if existing is not None:
        space = existing
        space_id = str(space.get("id") or uuid.uuid4())
        space["id"] = space_id
        folder = existing_folder if isinstance(existing_folder, dict) else {"path": workspace_path}
        if folder.get("path") != workspace_path:
            folder["path"] = workspace_path
        if link_key is not None:
            mac = folder_mac(link_key, space_id, workspace_path)
            if folder.get("mac") != mac:
                folder["mac"] = mac
        elif "mac" not in folder:
            pass
        if not isinstance(space.get("folders"), list):
            space["folders"] = [folder]
        elif folder not in space["folders"]:
            space["folders"].append(folder)
        # Keep a user-chosen space name; only fill a missing/blank one.
        if not str(space.get("name") or "").strip():
            space["name"] = _clean_name(name, Path(workspace_path).name)
        space["updatedAt"] = now_ms
        created = False
    else:
        space_id = str(uuid.uuid4())
        folder = {"path": workspace_path}
        if link_key is not None:
            folder["mac"] = folder_mac(link_key, space_id, workspace_path)
        space = {
            "id": space_id,
            "name": _clean_name(name, Path(workspace_path).name),
            "folders": [folder],
            "projects": [],
            "links": [],
            "origin": "user",
            "createdAt": now_ms,
            "updatedAt": now_ms,
        }
        spaces.append(space)
        created = True

    signed = isinstance(folder.get("mac"), str) and bool(folder.get("mac"))
    if link_key is not None and not verify_folder_mac(link_key, space_id, folder):
        raise ClaudeDesktopError(
            "folder_sign_failed",
            "Claude 桌面端工作区签名校验失败，未写入空间文件。",
            {"spaces_file": str(spaces_file)},
        )

    backup_path: str | None = None
    changed = True
    # Always persist updatedAt; write atomically with a backup of the previous file.
    if existed:
        backup = spaces_file.with_name(spaces_file.name + BACKUP_SUFFIX)
        try:
            shutil.copy2(spaces_file, backup)
            backup_path = str(backup)
        except OSError:
            backup_path = None
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_written = False
    present = marker_dir / "present"
    if not present.is_file():
        present.write_text("1\n", encoding="utf-8")
        marker_written = True
    text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    spaces_file.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(spaces_file, text)

    # Read back to confirm the entry is on disk.
    try:
        check = json.loads(spaces_file.read_text(encoding="utf-8"))
        verified = any(
            isinstance(item, dict)
            and item.get("id") == space_id
            and any(
                isinstance(f, dict) and _norm_folder(str(f.get("path") or "")) == target_norm
                for f in (item.get("folders") or [])
            )
            for item in check.get("spaces") or []
        )
    except (OSError, ValueError):
        verified = False
    return {
        "root": str(store["root"]),
        "spaces_file": str(spaces_file),
        "account": store["account"],
        "org": store["org"],
        "space_id": space_id,
        "name": space.get("name"),
        "folder": workspace_path,
        "created": created,
        "updated": not created,
        "changed": changed,
        "signed": signed,
        "sign_reason": None if signed else (sign_reason or "link_key_unavailable"),
        "backup": backup_path,
        "marker_written": marker_written,
        "verified_file": verified,
    }


def register_workspace(
    workspace: str | Path,
    *,
    name: str | None = None,
    data_root: str | Path | None = None,
) -> dict:
    """Register ``workspace`` in Claude Desktop's local project/space list.

    Returns a structured result with ``status`` one of:
    - ``registered``: at least one Claude Desktop space store now lists the folder.
    - ``not_available``: no Claude Desktop local workspace store was found.
    - ``error``: a store existed but could not be safely updated (file untouched).
    """
    workspace_path = str(Path(workspace).expanduser().resolve())
    if not Path(workspace_path).is_dir():
        raise ClaudeDesktopError(
            "workspace_missing", "Claude 工作区目录不存在。", {"workspace": workspace_path}
        )
    roots = [Path(data_root).expanduser().resolve()] if data_root else data_roots()
    roots = [root for root in roots if root.is_dir()]
    if not roots:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "not_available",
            "reason": "claude_desktop_data_not_found",
            "registered": False,
            "listed": "not_confirmed",
            "workspace": workspace_path,
            "stores": [],
            "hint": "未检测到 Claude 桌面端本地工作区数据；请先打开一次 Claude 桌面端并进入项目，再重新接手或点击登记。",
        }
    now_ms = int(time.time() * 1000)
    results: list[dict] = []
    errors: list[dict] = []
    missing_roots: list[str] = []
    for root in roots:
        stores = _store_candidates(root)
        if not stores:
            missing_roots.append(str(root))
            continue
        for store in stores:
            try:
                results.append(_register_in_store(store, workspace_path, name=name, now_ms=now_ms))
            except ClaudeDesktopError as exc:
                errors.append(
                    {"root": str(root), "spaces_file": str(store["spaces_file"]), "code": exc.code, "message": exc.message}
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {"root": str(root), "spaces_file": str(store["spaces_file"]), "code": "register_failed", "message": str(exc)}
                )
    if results:
        primary = results[0]
        running = desktop_running()
        if running:
            hint = (
                f"已写入 Claude 桌面端项目列表「{primary['name']}」，但检测到 Claude 桌面端正在运行。"
                "请完全退出 Claude 桌面端（含托盘）后重新打开查看；若重启后仍未出现，请先退出 Claude 桌面端，"
                "再在 AgentTransfer 点一次“用精简上下文重新接手”完成登记，然后打开 Claude 桌面端。"
            )
        elif primary["signed"]:
            hint = (
                f"已登记到 Claude 桌面端项目列表「{primary['name']}」。"
                "请打开 Claude 桌面端，在项目/空间列表中打开该工作区并新建会话。"
            )
        else:
            hint = (
                "已登记到 Claude 桌面端项目列表（未签名，桌面端可能要求你再次确认文件夹）。"
                "请打开 Claude 桌面端查看。"
            )
        return {
            "schema_version": SCHEMA_VERSION,
            "status": "registered",
            "registered": True,
            "listed": "not_confirmed",
            "desktop_app_running": running,
            "workspace": workspace_path,
            "space_id": primary["space_id"],
            "name": primary["name"],
            "signed": primary["signed"],
            "sign_reason": primary.get("sign_reason"),
            "created": primary["created"],
            "updated": primary.get("updated", False),
            "spaces_file": primary["spaces_file"],
            "backup": primary["backup"],
            "stores": results,
            "errors": errors,
            "requires_restart": running,
            "hint": hint,
        }
    if errors:
        error_code = errors[0]["code"]
        message = errors[0]["message"]
    else:
        error_code = "spaces_store_not_found"
        message = "未找到 Claude 桌面端空间文件；请先打开一次 Claude 桌面端并进入项目。"
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "error" if errors else "not_available",
        "code": error_code,
        "reason": error_code,
        "message": message,
        "registered": False,
        "listed": "not_confirmed",
        "workspace": workspace_path,
        "stores": [],
        "errors": errors,
        "missing_roots": missing_roots,
    }
