"""Agent Passport v0 container primitives (phase 9 S1).

Only local file contracts live here: the fixed passport layout, path safety,
atomic writes, sha256, JSON/JSONL helpers, document validation, and mapping a
legacy `.agenttransfer` handoff into `project/`.

No Codex/TRAE adapters and no session synthesis: missing source data is
reported as missing, never invented.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from at_common import render_evidence_md, render_handoff_md  # noqa: E402

SCHEMA_PATH = ROOT / "schema" / "agentpassport.v0.schema.json"
HANDOFF_SCHEMA_PATH = ROOT / "schema" / "handoff.v0.schema.json"

PASSPORT_VERSION = "agentpassport.v0"
TURNS_PATH = "session/turns.jsonl"
PROJECT_DIR = "project"
LAYOUT_DIRS = ("session", "memory", "runtime", "policy", "project")
REQUIRED_FILES = ("manifest.json", "agent.json", TURNS_PATH)
PASSPORT_LAYOUT = (
    "manifest.json",
    "agent.json",
    "session/turns.jsonl",
    "memory/",
    "runtime/",
    "policy/",
    "project/",
)
DOCUMENT_KINDS = ("manifest", "agent", "turn")

TZ = timezone(timedelta(hours=8))
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")


class PassportError(RuntimeError):
    """A passport operation could not be completed without guessing."""


class PassportValidationError(PassportError):
    """A passport document or directory violates the v0 contract."""


# ---------------------------------------------------------------------------
# Time / hashing
# ---------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def tagged_sha256(path: Path) -> str:
    return "sha256:" + sha256_file(path)


def tree_sha256(root: Path) -> str:
    """Deterministic hash over every file path and content under root."""
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sha256_file(path).encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Path rules
# ---------------------------------------------------------------------------


def safe_rel_path(name: str) -> bool:
    """True only for a forward-slash relative path inside the passport."""
    if not isinstance(name, str) or not name:
        return False
    if name.startswith("/") or "\\" in name or ":" in name or "\x00" in name:
        return False
    if _DRIVE_PREFIX.match(name):
        return False
    parts = name.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def passport_path(root: Path, relative: str) -> Path:
    """Join a validated relative path to the passport root, rejecting escapes."""
    if not safe_rel_path(relative):
        raise PassportError(f"不安全的 Passport 相对路径: {relative!r}")
    root = Path(root)
    target = root / relative
    root_abs = root.resolve()
    target_abs = target.resolve()
    if target_abs != root_abs and root_abs not in target_abs.parents:
        raise PassportError(f"Passport 路径越出根目录: {relative!r}")
    return target


# ---------------------------------------------------------------------------
# Atomic writes
# ---------------------------------------------------------------------------


def ensure_parent(path: Path) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def write_atomic(path: Path, data: bytes) -> None:
    path = Path(path)
    ensure_parent(path)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_text_atomic(path: Path, text: str) -> None:
    write_atomic(path, text.encode("utf-8"))


def write_json_atomic(path: Path, document) -> None:
    data = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    write_atomic(path, data)


# ---------------------------------------------------------------------------
# JSON / JSONL
# ---------------------------------------------------------------------------


def read_json(path: Path) -> dict:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise PassportError(f"文件不存在或不可读: {path}") from exc
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PassportError(f"不是有效的 UTF-8 JSON: {path}") from exc
    if not isinstance(document, dict):
        raise PassportError(f"JSON 顶层必须是对象: {path}")
    return document


def read_jsonl(path: Path) -> list[dict]:
    """Read one JSON object per line; blank lines are ignored."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PassportError(f"文件不存在或不可读: {path}") from exc
    records = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PassportError(f"{path} 第 {number} 行不是有效 JSON: {exc.msg}") from exc
        if not isinstance(record, dict):
            raise PassportError(f"{path} 第 {number} 行必须是 JSON 对象")
        records.append(record)
    return records


def write_jsonl_atomic(path: Path, records: list[dict]) -> None:
    lines = []
    for index, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise PassportError(f"JSONL 第 {index} 条记录必须是对象")
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    data = ("\n".join(lines) + "\n").encode("utf-8") if lines else b""
    write_atomic(path, data)


# ---------------------------------------------------------------------------
# Passport location index (path-independent lookup by passport_id)
# ---------------------------------------------------------------------------

REGISTRY_VERSION = 1
PASSPORT_REGISTRY_ENV = "AGENTTRANSFER_REGISTRY"


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "AgentTransfer"
    return Path.home() / ".agenttransfer"


def passport_registry_path() -> Path:
    override = os.environ.get(PASSPORT_REGISTRY_ENV)
    if override:
        return Path(override).expanduser()
    return app_data_dir() / "passport-index.json"


def _empty_registry() -> dict:
    return {"version": REGISTRY_VERSION, "passports": {}}


def read_passport_registry(path: Path | None = None) -> dict:
    target = Path(path) if path else passport_registry_path()
    try:
        document = read_json(target)
    except (OSError, PassportError):
        return _empty_registry()
    if not isinstance(document.get("passports"), dict):
        return _empty_registry()
    return document


def record_passport_location(
    passport: Path,
    passport_id: str | None,
    registry_path: Path | None = None,
) -> dict:
    """Remember where a passport_id currently lives; never raises."""
    if not passport_id:
        return {"status": "skipped", "reason": "passport_id_missing"}
    target = Path(registry_path) if registry_path else passport_registry_path()
    document = read_passport_registry(target)
    document["version"] = REGISTRY_VERSION
    document["passports"][str(passport_id)] = {
        "path": str(Path(passport).resolve()),
        "updated_at": now_iso(),
    }
    try:
        write_json_atomic(target, document)
    except (OSError, PassportError) as exc:
        return {
            "status": "skipped",
            "reason": "write_failed",
            "registry": str(target),
            "error": str(exc),
        }
    return {
        "status": "recorded",
        "registry": str(target),
        "passport_id": str(passport_id),
        "path": str(Path(passport).resolve()),
    }


def lookup_passport_location(passport_id: str | None, registry_path: Path | None = None) -> str | None:
    """Return the last recorded path for passport_id; never raises or guesses."""
    if not passport_id:
        return None
    document = read_passport_registry(registry_path)
    item = document["passports"].get(str(passport_id))
    if isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
        return item["path"]
    return None


# ---------------------------------------------------------------------------
# Schema validation
# ---------------------------------------------------------------------------


def load_schema(path: Path = SCHEMA_PATH) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PassportError(f"Schema 不可读: {path}") from exc


def _validate_instance(document, schema: dict, label: str) -> None:
    """Validate with jsonschema when available, otherwise the stdlib fallback."""
    try:
        import jsonschema
    except ImportError:
        from mini_schema import SchemaValidationError, validate

        try:
            validate(document, schema)
        except SchemaValidationError as exc:
            raise PassportValidationError(f"{label} 未通过 Schema 校验: {exc}") from exc
        return
    try:
        jsonschema.Draft202012Validator(schema).validate(document)
    except jsonschema.ValidationError as exc:
        raise PassportValidationError(f"{label} 未通过 Schema 校验: {exc.message}") from exc


def validate_document(document: dict, kind: str) -> None:
    """Validate one manifest / agent / turn document against its `$defs` entry."""
    if kind not in DOCUMENT_KINDS:
        raise PassportError(f"未知的 Passport 文档类型: {kind!r}")
    schema = load_schema()
    wrapper = {"$ref": f"#/$defs/{kind}", "$defs": schema["$defs"]}
    labels = {
        "manifest": "manifest.json",
        "agent": "agent.json",
        "turn": "session/turns.jsonl 行",
    }
    _validate_instance(document, wrapper, labels[kind])


def verify_checksums(root: Path, checksums: dict) -> int:
    for relative, digest in checksums.items():
        target = passport_path(root, relative)
        if not target.is_file():
            raise PassportValidationError(f"manifest.checksums 指向的文件不存在: {relative}")
        actual = tagged_sha256(target)
        if actual != digest:
            raise PassportValidationError(f"manifest.checksums 校验失败: {relative}")
    return len(checksums)


def validate_passport(root: Path) -> dict:
    """Validate the fixed layout and documents; return a summary for inspect."""
    root = Path(root)
    if not root.exists():
        raise PassportValidationError(f"Passport 不存在: {root}")
    if not root.is_dir():
        raise PassportValidationError(f"Passport 不是目录: {root}")
    if not any(root.iterdir()):
        raise PassportValidationError(f"Passport 目录为空，缺少 manifest.json 与 agent.json: {root}")

    missing_files = [rel for rel in REQUIRED_FILES if not passport_path(root, rel).is_file()]
    missing_dirs = [name for name in LAYOUT_DIRS if not (root / name).is_dir()]
    if missing_files or missing_dirs:
        parts = []
        if missing_files:
            parts.append("缺文件 " + "、".join(missing_files))
        if missing_dirs:
            parts.append("缺目录 " + "、".join(name + "/" for name in missing_dirs))
        raise PassportValidationError("Passport 结构不完整: " + "；".join(parts))

    manifest = read_json(root / "manifest.json")
    validate_document(manifest, "manifest")
    agent = read_json(root / "agent.json")
    validate_document(agent, "agent")

    turns = read_jsonl(root / TURNS_PATH)
    for index, turn in enumerate(turns, 1):
        try:
            validate_document(turn, "turn")
        except PassportValidationError as exc:
            raise PassportValidationError(f"{TURNS_PATH} 第 {index} 行: {exc}") from exc

    verified = verify_checksums(root, manifest["checksums"])
    return {
        "root": str(root),
        "passport_version": manifest["passport_version"],
        "passport_id": manifest["passport_id"],
        "agent_id": agent["agent_id"],
        "identity_source": agent["identity_source"],
        "source_kind": manifest["source"]["kind"],
        "fidelity": dict(manifest["fidelity"]),
        "turn_count": len(turns),
        "message_count": sum(1 for turn in turns if not turn["tool_calls"]),
        "tool_call_count": sum(len(turn["tool_calls"]) for turn in turns),
        "checksums_verified": verified,
    }


def ensure_layout(root: Path, create_turns: bool = True) -> None:
    """Create the fixed passport layout without writing any fake content."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    for name in LAYOUT_DIRS:
        (root / name).mkdir(parents=True, exist_ok=True)
    turns = root / TURNS_PATH
    if create_turns and not turns.exists():
        write_atomic(turns, b"")


# ---------------------------------------------------------------------------
# Legacy .agenttransfer import (project/ submodule only)
# ---------------------------------------------------------------------------


def _rmtree(path: Path) -> None:
    def onerror(func, target, exc_info):
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=onerror)


def _load_handoff_document(raw: bytes, label: str) -> dict:
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PassportError(f"{label} 不是有效的 UTF-8 JSON") from exc
    _validate_instance(document, load_schema(HANDOFF_SCHEMA_PATH), label)
    return document


def load_legacy_handoff(source: Path) -> dict:
    """Read a legacy bundle, handoff.json or unpacked directory (read-only)."""
    source = Path(source)
    if not source.exists():
        raise PassportError(f"旧交接源不存在: {source}")
    if source.is_dir():
        handoff_path = source / "handoff.json"
        if not handoff_path.is_file():
            raise PassportError(f"目录中没有 handoff.json: {source}")
        raw = handoff_path.read_bytes()
        return {
            "kind": "handoff",
            "source": str(source),
            "handoff": _load_handoff_document(raw, str(handoff_path)),
            "handoff_bytes": raw,
            "bundle": None,
        }
    if source.suffix.lower() == ".json":
        raw = source.read_bytes()
        return {
            "kind": "handoff",
            "source": str(source),
            "handoff": _load_handoff_document(raw, str(source)),
            "handoff_bytes": raw,
            "bundle": None,
        }
    import agenttransfer

    try:
        bundle = agenttransfer.read_bundle(source)
    except (agenttransfer.BundleError, OSError) as exc:
        raise PassportError(f"旧交接包读取失败: {exc}") from exc
    return {
        "kind": "bundle",
        "source": str(source),
        "handoff": bundle["handoff"],
        "handoff_bytes": bundle["files"]["handoff.json"],
        "bundle": bundle,
    }


def map_legacy_handoff_to_project(source: Path, project_dir: Path, replace: bool = True) -> dict:
    """Write the legacy handoff into `project/` as a verbatim project projection.

    The old handoff bytes are preserved verbatim so the frozen v0 schema keeps
    validating. Session turns and runtime materials are written by the caller;
    instructions need an attach target and are reported as deferred instead of
    fabricated.
    """
    loaded = load_legacy_handoff(source)
    handoff = loaded["handoff"]
    project_dir = Path(project_dir)
    tmp = project_dir.with_name(project_dir.name + f".tmp-{os.getpid()}")
    _rmtree(tmp)
    files = {
        "handoff.json": loaded["handoff_bytes"],
        "handoff.md": render_handoff_md(handoff).encode("utf-8"),
        "evidence.md": render_evidence_md(handoff).encode("utf-8"),
    }
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            write_atomic(tmp / name, data)
        if project_dir.exists():
            if not replace:
                raise PassportError(f"project 目录已存在，按保护策略不覆盖: {project_dir}")
            if project_dir.is_dir():
                _rmtree(project_dir)
            else:
                project_dir.unlink()
        os.replace(tmp, project_dir)
    finally:
        if tmp.exists():
            _rmtree(tmp)

    deferred = [
        "instructions.md：需要 attach 目标路径，留到 attach 步骤生成",
    ]
    return {
        "source": str(source.resolve()),
        "source_kind": loaded["kind"],
        "handoff_id": handoff["handoff_id"],
        "project_dir": str(project_dir.resolve()),
        "files": sorted(files),
        "checksums": {name: "sha256:" + sha256_bytes(data) for name, data in sorted(files.items())},
        "deferred": deferred,
    }


# ---------------------------------------------------------------------------
# Real project workspace evidence (project-only handoff guard)
# ---------------------------------------------------------------------------

PROJECT_CODE_SKIP_DIRS = {
    ".git",
    ".trae",
    ".claude",
    ".agenttransfer-hooks",
    ".mcp",
    "node_modules",
    "__pycache__",
    "runtime",
    "dist",
    "build",
    "target",
    ".venv",
    "venv",
}
PROJECT_CODE_ARTIFACT_FILES = {
    "AGENTTRANSFER_HANDOFF.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".mcp.json",
    ".agenttransfer-handoff.md",
}


def resolve_project_root(path: str | Path) -> Path:
    """Return the nearest Git root when inside a repo, otherwise the directory itself."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        return resolved
    try:
        if (resolved / ".git").exists():
            return resolved
    except OSError:
        return resolved
    for candidate in resolved.parents:
        try:
            if (candidate / ".git").exists():
                return candidate
        except OSError:
            continue
    return resolved


def project_code_evidence(path: str | Path) -> dict:
    """Inspect whether a directory really contains project code rather than handoff artifacts.

    Only handoff-only directories (such as legacy plain workspaces holding
    AGENTTRANSFER_HANDOFF.md / CLAUDE.md / .trae rules) or empty directories
    fail the check. Symlinks and known build/dependency directories are skipped.
    """
    root = Path(path).expanduser().resolve()
    result = {
        "root": str(root),
        "exists": root.is_dir(),
        "is_git": bool(root.is_dir() and (root / ".git").exists()),
        "has_project_code": False,
        "sample_files": [],
        "checked_artifacts": sorted(PROJECT_CODE_ARTIFACT_FILES),
    }
    if not root.is_dir():
        return result
    sample: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        kept_dirs = []
        for name in dirnames:
            if name in PROJECT_CODE_SKIP_DIRS:
                continue
            child = current / name
            try:
                if child.is_symlink():
                    continue
            except OSError:
                continue
            kept_dirs.append(name)
        dirnames[:] = sorted(kept_dirs)
        for name in sorted(filenames):
            if name in PROJECT_CODE_ARTIFACT_FILES or name.startswith("AGENTTRANSFER_"):
                continue
            if name.endswith(".mcp.json"):
                continue
            item = current / name
            try:
                if item.is_symlink() or not item.is_file():
                    continue
                rel = item.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            sample.append(rel)
            if len(sample) >= 5:
                break
        if len(sample) >= 5:
            break
    result["sample_files"] = sample
    result["has_project_code"] = bool(sample)
    return result
