"""External/stdlib zstd backend for Codex `.jsonl.zst` rollouts.

The backend is chosen in this order: the Python 3.14 ``compression.zstd``
stdlib module, an explicitly selected ``zstd`` executable, ``AGENTTRANSFER_ZSTD``
/ ``ZSTD_BIN`` / ``ZSTD``, the ``zstd.exe`` shipped with the app
(``tools/zstd/zstd.exe``, bundled into the onefile exe since 0.9.5), and finally
``zstd`` on ``PATH``. External runs use fixed arguments, no shell, a timeout and
hard compressed/decompressed limits. When none is available the caller gets
``zstd_backend_unavailable`` and must fail closed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA_VERSION = "agentpassport.zstd_backend.v0"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
MAX_COMPRESSED_BYTES = 256 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_LINES = 2_000_000
DEFAULT_TIMEOUT_SECONDS = 120
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_ENV_NAMES = ("AGENTTRANSFER_ZSTD", "ZSTD_BIN", "ZSTD")


class ZstdError(RuntimeError):
    def __init__(self, code: str, message: str, detail: str = "", details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.details = details or {}


@dataclass
class Backend:
    kind: str
    available: bool
    path: str | None = None
    version: str | None = None
    reason: str | None = None
    detail: str = ""
    limits: dict = field(
        default_factory=lambda: {
            "max_compressed_bytes": MAX_COMPRESSED_BYTES,
            "max_decompressed_bytes": MAX_DECOMPRESSED_BYTES,
            "max_lines": MAX_LINES,
            "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
        }
    )

    def info(self) -> dict:
        return {
            "available": self.available,
            "kind": self.kind,
            "path": self.path,
            "version": self.version,
            "reason": self.reason,
            "limits": dict(self.limits),
        }

    def decompress_to_bytes(
        self,
        path: str | Path,
        max_bytes: int = MAX_DECOMPRESSED_BYTES,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> bytes:
        if not self.available:
            raise ZstdError(
                "zstd_backend_unavailable",
                "没有可用的 zstd 解压后端。",
                self.reason or "",
                {"backend": self.info()},
            )
        source = Path(path)
        try:
            size = source.stat().st_size
        except OSError as exc:
            raise ZstdError("rollout_unreadable", "rollout 文件不可读。", str(exc), {"path": str(source)}) from exc
        if size > MAX_COMPRESSED_BYTES:
            raise ZstdError(
                "rollout_too_large",
                "压缩 rollout 超过上限。",
                f"{size} > {MAX_COMPRESSED_BYTES}",
                {"path": str(source), "compressed_bytes": size},
            )
        try:
            with source.open("rb") as handle:
                magic = handle.read(4)
        except OSError as exc:
            raise ZstdError("rollout_unreadable", "rollout 文件不可读。", str(exc), {"path": str(source)}) from exc
        if magic != ZSTD_MAGIC:
            raise ZstdError(
                "unsupported_rollout_format",
                "文件不是 zstd 压缩格式（魔数不匹配）。",
                magic.hex(),
                {"path": str(source)},
            )
        if self.kind == "stdlib":
            return self._decompress_stdlib(source, max_bytes)
        if self.kind == "external":
            return self._decompress_external(source, max_bytes, timeout)
        raise ZstdError("zstd_backend_unavailable", "未知解压后端。", self.kind)

    def _decompress_stdlib(self, source: Path, max_bytes: int) -> bytes:
        try:
            from compression import zstd as stdlib_zstd  # type: ignore
        except ImportError as exc:
            raise ZstdError(
                "zstd_backend_unavailable", "stdlib zstd 在运行时不可用。", str(exc)
            ) from exc
        try:
            data = stdlib_zstd.decompress(source.read_bytes())
        except Exception as exc:  # noqa: BLE001 - decompression failure is a fact
            raise ZstdError("rollout_corrupt", "stdlib zstd 解压失败。", str(exc)) from exc
        if len(data) > max_bytes:
            raise ZstdError(
                "rollout_too_large",
                "解压结果超过上限。",
                f"{len(data)} > {max_bytes}",
                {"decompressed_bytes": len(data)},
            )
        return data

    def _decompress_external(self, source: Path, max_bytes: int, timeout: int) -> bytes:
        if not self.path:
            raise ZstdError("zstd_backend_unavailable", "外部 zstd 路径为空。")
        fd, temp_name = tempfile.mkstemp(prefix="agentpassport-zstd-", suffix=".jsonl")
        os.close(fd)
        temp_path = Path(temp_name)
        stderr_path = temp_path.with_suffix(temp_path.suffix + ".err")
        try:
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            with temp_path.open("wb") as stdout_handle, stderr_path.open("wb") as stderr_handle:
                try:
                    proc = subprocess.Popen(
                        [self.path, "-d", "-c", "--no-progress", str(source)],
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_handle,
                        stderr=stderr_handle,
                        shell=False,
                        creationflags=creationflags,
                    )
                except OSError as exc:
                    raise ZstdError(
                        "zstd_backend_unavailable",
                        "无法启动外部 zstd。",
                        str(exc),
                        {"path": self.path},
                    ) from exc
                deadline = time.monotonic() + max(1, int(timeout))
                while proc.poll() is None:
                    if time.monotonic() > deadline:
                        proc.kill()
                        proc.wait(timeout=10)
                        raise ZstdError(
                            "rollout_timeout",
                            "外部 zstd 解压超时，进程已被终止。",
                            f"timeout={timeout}s",
                            {"path": str(source), "timeout_seconds": timeout},
                        )
                    try:
                        produced = temp_path.stat().st_size
                    except OSError:
                        produced = 0
                    if produced > max_bytes:
                        proc.kill()
                        proc.wait(timeout=10)
                        raise ZstdError(
                            "rollout_too_large",
                            "解压结果超过上限，进程已被终止。",
                            f"{produced} > {max_bytes}",
                            {"path": str(source), "decompressed_bytes": produced},
                        )
                    time.sleep(0.05)
                if proc.returncode != 0:
                    stderr = ""
                    try:
                        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")[-2000:]
                    except OSError:
                        pass
                    raise ZstdError(
                        "rollout_corrupt",
                        "外部 zstd 解压失败。",
                        stderr,
                        {"path": str(source), "exit_code": proc.returncode},
                    )
            data = temp_path.read_bytes()
            if len(data) > max_bytes:
                raise ZstdError(
                    "rollout_too_large",
                    "解压结果超过上限。",
                    f"{len(data)} > {max_bytes}",
                    {"decompressed_bytes": len(data)},
                )
            return data
        finally:
            for candidate in (temp_path, stderr_path):
                try:
                    candidate.unlink()
                except OSError:
                    pass


def _version_tuple(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(text or "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _external_backend(path: Path) -> Backend:
    if not path.is_file():
        return Backend(kind="none", available=False, path=str(path), reason="zstd_path_missing")
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Backend(
            kind="none",
            available=False,
            path=str(path),
            reason="zstd_version_unreadable",
            detail=str(exc),
        )
    output = (completed.stdout or "") + "\n" + (completed.stderr or "")
    version = _version_tuple(output)
    if completed.returncode != 0 or version is None:
        return Backend(
            kind="none",
            available=False,
            path=str(path),
            reason="zstd_version_unreadable",
            detail=output.strip()[-500:],
        )
    if version < (1, 3, 0) or version >= (3, 0, 0):
        return Backend(
            kind="none",
            available=False,
            path=str(path),
            version=".".join(str(part) for part in version),
            reason="zstd_version_unsupported",
            detail="require zstd >= 1.3.0 and < 3.0.0",
        )
    return Backend(
        kind="external",
        available=True,
        path=str(path),
        version=".".join(str(part) for part in version),
    )


def bundled_zstd_path() -> Path | None:
    """Return the zstd.exe shipped with the app or source package, if present.

    The onefile exe unpacks it next to the other binaries (``_MEIPASS/zstd``);
    the source package keeps it under ``tools/zstd``. Windows only: other
    platforms fall through to env/PATH backends.
    """
    if os.name != "nt":
        return None
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "zstd" / "zstd.exe")
    candidates.append(Path(__file__).resolve().parent / "zstd" / "zstd.exe")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def detect_backend(explicit_path: str | Path | None = None) -> Backend:
    """Detect stdlib first, then explicit/env, then bundled zstd, then PATH."""
    try:
        from compression import zstd as _stdlib_zstd  # type: ignore  # noqa: F401
        return Backend(
            kind="stdlib",
            available=True,
            path="compression.zstd",
            version=f"python-{os.sys.version_info.major}.{os.sys.version_info.minor}",
        )
    except ImportError:
        pass
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(str(explicit_path)))
    for name in _ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            candidates.append(Path(value))
    bundled = bundled_zstd_path()
    if bundled is not None:
        candidates.append(bundled)
    found = shutil.which("zstd")
    if found:
        candidates.append(Path(found))
    seen: set[str] = set()
    last: Backend | None = None
    for candidate in candidates:
        key = str(candidate).lower()
        if key in seen:
            continue
        seen.add(key)
        backend = _external_backend(candidate)
        if backend.available:
            return backend
        last = backend
    if last is not None:
        return last
    return Backend(
        kind="none",
        available=False,
        reason="zstd_backend_missing",
        detail="未找到 compression.zstd、随包 zstd.exe、AGENTTRANSFER_ZSTD、ZSTD_BIN/ZSTD 或 PATH 中的 zstd。",
    )


def parse_jsonl_bytes(data: bytes) -> dict:
    """Parse decompressed JSONL with 1-based physical line numbers."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ZstdError("rollout_corrupt", "解压结果是无效 UTF-8。", str(exc)) from exc
    records: list[dict] = []
    line_numbers: list[int] = []
    invalid: list[int] = []
    line_no = 0
    for raw_line in text.splitlines():
        line_no += 1
        if line_no > MAX_LINES:
            raise ZstdError(
                "rollout_too_large",
                "rollout 行数超过上限。",
                f"{line_no} > {MAX_LINES}",
            )
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line)
        except Exception:  # noqa: BLE001 - invalid line is reported, not raised
            invalid.append(line_no)
            continue
        if isinstance(value, dict):
            records.append(value)
            line_numbers.append(line_no)
        else:
            invalid.append(line_no)
    return {
        "records": records,
        "line_numbers": line_numbers,
        "invalid_json_lines": len(invalid),
        "invalid_line_numbers": invalid,
        "physical_lines": line_no,
    }


def probe_sample(
    sample: str | Path,
    backend: Backend | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Decompress one sample and report hashes/counts; never writes the result."""
    backend = backend or detect_backend()
    path = Path(sample)
    result = {
        "path": str(path),
        "compressed_sha256": None,
        "decompressed_sha256": None,
        "compressed_bytes": None,
        "decompressed_bytes": None,
        "records": 0,
        "invalid_lines": 0,
        "invalid_line_numbers": [],
        "line_numbers": [],
        "elapsed_ms": None,
    }
    if not path.is_file():
        raise ZstdError("rollout_missing", "样本文件不存在。", str(path))
    result["compressed_bytes"] = path.stat().st_size
    result["compressed_sha256"] = _sha256_file(path)
    started = time.time()
    data = backend.decompress_to_bytes(path, timeout=timeout)
    result["elapsed_ms"] = int((time.time() - started) * 1000)
    result["decompressed_bytes"] = len(data)
    result["decompressed_sha256"] = hashlib.sha256(data).hexdigest()
    parsed = parse_jsonl_bytes(data)
    result.update(
        {
            "records": len(parsed["records"]),
            "invalid_lines": parsed["invalid_json_lines"],
            "invalid_line_numbers": parsed["invalid_line_numbers"],
            "line_numbers": parsed["line_numbers"],
            "physical_lines": parsed["physical_lines"],
        }
    )
    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_document(sample: str | Path | None = None, zstd_path: str | Path | None = None) -> dict:
    backend = detect_backend(zstd_path)
    document = {
        "schema_version": "agentpassport.zstd_probe.v0",
        "python": f"{os.sys.version_info.major}.{os.sys.version_info.minor}.{os.sys.version_info.micro}",
        "backend": backend.info(),
        "sample": None,
        "limits": dict(backend.limits),
        "decision": {"approved_by_user": True, "option": "A"},
        "limitations": [],
    }
    if not backend.available:
        document["status"] = "unavailable"
        document["error_code"] = "zstd_backend_unavailable"
        document["limitations"].append("没有可用 zstd 后端；不进入 S1，不生成草稿。")
        return document
    document["status"] = "available"
    if sample is None:
        document["limitations"].append("未提供 --sample；只报告后端，不产生解压证据。")
        return document
    try:
        sample_result = probe_sample(sample, backend=backend)
    except ZstdError as exc:
        document["status"] = exc.code
        document["error_code"] = exc.code
        document["error"] = {"code": exc.code, "message": exc.message, "detail": exc.detail}
        document["limitations"].append(exc.message)
        return document
    document["sample"] = sample_result
    if sample_result["invalid_lines"]:
        document["status"] = "rollout_corrupt"
        document["error_code"] = "rollout_corrupt"
        document["limitations"].append(
            f"{sample_result['invalid_lines']} 行无法解析；不生成草稿。"
        )
    return document
