"""Clipboard / manual paste parsing for Agent Passport (S3-2).

The pasted text is user-selected transcript, not a native export. Parsing is
rule-based and conservative: only explicit role prefixes are recognized
(``用户：`` / ``User:`` / ``助手：`` / ``Assistant:`` and a few equivalents).
Everything else keeps ``role="unknown"``; line order is preserved and no
message, timestamp, tool call or decision is inferred.

Every parsed segment is marked ``source="manual_paste"`` and
``attribution="unverified"`` by the Passport writer. Reading the Windows
clipboard uses ctypes only; there is no shell call and no network access.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re

MAX_PASTE_CHARS = 512 * 1024
SOURCE_ID = "manual-paste"
TURN_SOURCE = "manual_paste"
ATTRIBUTION = "unverified"

_ROLE_PATTERNS = (
    ("user", re.compile(r"^(?:用户|我|User|You|Human)\s*[:：]\s*", re.IGNORECASE)),
    (
        "assistant",
        re.compile(r"^(?:助手|Assistant|AI|Agent|TRAE|模型)\s*[:：]\s*", re.IGNORECASE),
    ),
    ("system", re.compile(r"^(?:系统|System)\s*[:：]\s*", re.IGNORECASE)),
    ("tool", re.compile(r"^(?:工具|Tool)\s*[:：]\s*", re.IGNORECASE)),
)


class PasteError(RuntimeError):
    """Paste input or clipboard access failed closed."""

    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def _normalize(text: str) -> str:
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    if value.startswith("\ufeff"):
        value = value[1:]
    return value


def _match_role(line: str) -> tuple[str | None, str]:
    stripped = line.lstrip()
    for role, pattern in _ROLE_PATTERNS:
        match = pattern.match(stripped)
        if match:
            return role, stripped[match.end():]
    return None, line


def parse_pasted_text(text: str) -> dict:
    """Split pasted transcript into ordered segments; never invent roles."""
    if not isinstance(text, str):
        raise PasteError("paste_invalid", "粘贴内容必须是文本。")
    normalized = _normalize(text)
    if not normalized.strip():
        raise PasteError("paste_empty", "粘贴内容为空。")
    if len(normalized) > MAX_PASTE_CHARS:
        raise PasteError(
            "paste_too_large",
            f"粘贴内容过长（{len(normalized)} 字符），上限 {MAX_PASTE_CHARS} 字符。",
        )

    segments: list[dict] = []
    current: dict | None = None
    marker_count = 0

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        content = "\n".join(current["lines"]).strip()
        if content:
            segments.append({"role": current["role"], "text": content})
        current = None

    for line in normalized.split("\n"):
        role, rest = _match_role(line)
        if role is not None:
            marker_count += 1
            flush()
            current = {"role": role, "lines": [rest] if rest else []}
        elif current is None:
            current = {"role": "unknown", "lines": [line]}
        else:
            current["lines"].append(line)
    flush()

    if not segments:
        raise PasteError("paste_empty", "粘贴内容没有可用的文本行。")

    role_counts = {"user": 0, "assistant": 0, "tool": 0, "system": 0, "unknown": 0}
    for segment in segments:
        role_counts[segment["role"]] += 1

    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    warnings = [
        "manual_paste_unverified_attribution",
        "paste_created_at_is_capture_time",
    ]
    if marker_count == 0:
        warnings.append("paste_no_role_markers")
    if role_counts["unknown"]:
        warnings.append("paste_unknown_roles")

    return {
        "session_id": "paste-" + digest[:16],
        "text_sha256": digest,
        "segments": segments,
        "stats": {
            "turn_count": len(segments),
            "role_counts": role_counts,
            "marker_count": marker_count,
            "has_role_markers": marker_count > 0,
            "char_count": len(normalized),
            "line_count": len(normalized.split("\n")),
        },
        "warnings": warnings,
    }


def read_clipboard_text() -> str:
    """Read Windows clipboard text with ctypes; fail closed elsewhere."""
    if os.name != "nt":
        raise PasteError(
            "clipboard_unsupported",
            "当前系统不支持读取剪贴板；请改用 --paste-file。",
            f"os={os.name}",
        )
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
    except (AttributeError, OSError) as exc:
        raise PasteError(
            "clipboard_unavailable", "无法加载 Windows 剪贴板接口。", str(exc)
        ) from exc

    CF_UNICODETEXT = 13
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int

    if not user32.OpenClipboard(None):
        raise PasteError(
            "clipboard_unavailable",
            "无法打开剪贴板；可能有其他程序正在占用。",
            "OpenClipboard 返回 0",
        )
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            raise PasteError("clipboard_empty", "剪贴板没有文本内容。")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            raise PasteError("clipboard_unavailable", "无法锁定剪贴板数据。")
        try:
            text = ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()

    if not text or not text.strip():
        raise PasteError("clipboard_empty", "剪贴板没有可用的文本内容。")
    if len(text) > MAX_PASTE_CHARS:
        raise PasteError(
            "paste_too_large",
            f"剪贴板文本过长（{len(text)} 字符），上限 {MAX_PASTE_CHARS} 字符。",
        )
    return text
