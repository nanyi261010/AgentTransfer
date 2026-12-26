"""Phase 25: portable single-file handoff packages and cross-device restore.

Format: a `.agentpassport` file is a ZIP container with:

    manifest.json
    checksums.json
    project/metadata.json, handoff.json, acceptance.json
    session/sessions.json, messages.jsonl
    memory/task.json, requirements.json, decisions.json, evidence.json
    materials/HANDOFF.md, CONTEXT.md
    passport/...            (valid Agent Passport, built from unified data)
    project/files/...       (full_project snapshot only)
    project/git.bundle      (full_project Git bundle when available)

Scopes:
- context: sessions + memory + materials only; code stays on the sender side.
- incremental: context + Git baseline/patches/untracked; receiver must already
  have the same repository history.
- full_project: context + complete working-tree snapshot (+ Git bundle for Git
  projects); receiver needs no original repository.

All package entries are SHA-256 verified on inspect/restore. Path traversal,
symlinks, missing/extra files and checksum mismatches fail closed. Import
preview never executes package code or package-supplied commands.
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
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import dev_memory as dm
import passport as pp
import passport_common as pc
import reliability as rel
import switch_engine as sw
import unified_data as ud

PORTABLE_SCHEMA_VERSION = "agenttransfer.portable.v1"
PORTABLE_OPTIONS_SCHEMA = "agenttransfer.portable.options.v1"
PORTABLE_PREVIEW_SCHEMA = "agenttransfer.portable.preview.v1"
PORTABLE_RESTORE_SCHEMA = "agenttransfer.portable.restore.v1"
PORTABLE_ACCEPTANCE_SCHEMA = "agenttransfer.portable.acceptance.v1"
PORTABLE_TECH_STACK_SCHEMA = "agenttransfer.tech_stack.v1"
PACKAGE_EXTENSION = ".agentpassport"

MAX_PACKAGE_ENTRIES = 6000
MAX_PACKAGE_TOTAL_BYTES = 80 * 1024 * 1024
MAX_PACKAGE_FILE_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_SNAPSHOT_FILES = 1800
MAX_SNAPSHOT_FILE_BYTES = 8 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 40 * 1024 * 1024
MAX_GIT_BUNDLE_BYTES = 20 * 1024 * 1024
DEFAULT_ACCEPTANCE_TIMEOUT = 60.0

SCOPE_LABELS = {
    "context": "上下文包",
    "incremental": "增量交接包",
    "full_project": "完整项目包",
}
SCOPE_DESCRIPTIONS = {
    "context": "会话、任务、决策和证据；不含源码或文件快照，接收方已有项目。",
    "incremental": "上下文、Git 基线、暂存/未暂存补丁及未跟踪新文件；接收方需拥有相同仓库。",
    "full_project": "上下文、完整工作树文件快照，并在可用时包含 Git bundle；接收方无需原仓库。",
}
SCOPES = tuple(SCOPE_LABELS)

SNAPSHOT_EXCLUDE_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".gradle",
    ".idea",
    ".vscode",
    ".runtime",
    "runtime",
    "coverage",
    "htmlcov",
    "bin",
    "obj",
}
SNAPSHOT_EXCLUDE_FILES = {".DS_Store", "Thumbs.db"}
HANDOFF_ARTIFACT_FILES = {
    "AGENTTRANSFER_HANDOFF.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".mcp.json",
    ".trae/mcp.json",
    ".trae/rules/agenttransfer_handoff.md",
}

_STACK_LABELS = {
    "python": "Python",
    "javascript": "JavaScript",
    "typescript": "TypeScript / JavaScript",
    "vue": "Vue",
    "react": "React",
    "java": "Java",
    "rust": "Rust",
    "go": "Go",
    "dotnet": ".NET / C#",
    "generic": "其他 / 通用项目",
}
_TOOL_REQUIREMENTS = {
    "python": ["python"],
    "javascript": ["node"],
    "typescript": ["node"],
    "vue": ["node"],
    "react": ["node"],
    "java": ["java", "javac"],
    "rust": ["cargo"],
    "go": ["go"],
    "dotnet": ["dotnet"],
}


class PortableError(RuntimeError):
    def __init__(self, code: str, message: str, detail: dict | str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or {}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_hash(value: bytes | Path) -> str | None:
    """Hash with CRLF normalized to LF for text files; None for binary data."""
    try:
        data = Path(value).read_bytes() if isinstance(value, (str, Path)) else bytes(value)
    except OSError:
        return None
    if b"\x00" in data:
        return None
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def _hash_matches(actual_hash: str, expected_hash: str | None, path: Path | None = None) -> tuple[bool, bool]:
    """Return (matches, matched_after_crlf_normalization)."""
    expected = str(expected_hash or "").replace("sha256:", "")
    if not expected:
        return True, False
    if actual_hash == expected:
        return True, False
    if path is not None and path.is_file():
        normalized = _normalized_hash(path)
        if normalized is not None and normalized == expected.replace("sha256:", ""):
            return True, True
    return False, False


def _safe_rel_path(value: str) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    text = value.replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return False
    if ":" in text:
        return False
    parts = PurePosixPath(text).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return False
    return True


def _normalize_rel_list(values) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        values = [line.strip() for line in values.splitlines()]
    if not isinstance(values, list):
        raise PortableError("bad_request", "列表字段必须是字符串数组或每行一项的文本。", {})
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip().replace("\\", "/")
        if not text:
            continue
        if not _safe_rel_path(text):
            raise PortableError(
                "bad_relative_path", "文件路径必须是安全的相对路径。", {"path": text}
            )
        if text not in result:
            result.append(text)
    return result


def _normalize_command_list(values) -> list[dict]:
    if values is None:
        return []
    if isinstance(values, str):
        raw_items = [line.strip() for line in values.splitlines() if line.strip()]
    elif isinstance(values, list):
        raw_items = values
    else:
        raise PortableError("bad_request", "检查命令必须是数组或每行一条命令的文本。", {})
    checks: list[dict] = []
    for index, item in enumerate(raw_items, 1):
        if isinstance(item, dict):
            command = str(item.get("command") or "").strip()
            label = str(item.get("label") or "").strip() or f"自定义检查 {index}"
        else:
            command = str(item or "").strip()
            label = f"自定义检查 {index}"
        if not command:
            continue
        checks.append(
            {
                "id": f"custom:{index}",
                "label": label,
                "command": command,
                "origin": "user_configured",
                "auto_run": False,
            }
        )
    return checks


def _read_json(path: Path, *, label: str = "JSON 文件"):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortableError(
            "invalid_json", f"无法读取 {label}。", {"path": str(path), "error": str(exc)}
        ) from exc


def _write_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _force_rmtree(path: Path) -> None:
    """Remove temp/generated trees even when Windows marks files read-only."""
    import stat

    if not Path(path).exists():
        return

    def _onexc(func, target, exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            raise exc

    shutil.rmtree(path, onexc=_onexc)


# ---------------------------------------------------------------------------
# tech stack detection
# ---------------------------------------------------------------------------
def _scan_markers(project_dir: Path) -> dict:
    manifests: list[str] = []
    markers: list[str] = []
    extensions: dict[str, int] = {}
    for dirpath, dirnames, filenames in os.walk(project_dir):
        rel_dir = Path(dirpath).relative_to(project_dir)
        depth = len(rel_dir.parts)
        dirnames[:] = sorted(
            name for name in dirnames if name not in SNAPSHOT_EXCLUDE_DIRS and depth < 4
        )
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix() if rel_dir.parts else name
            if name in SNAPSHOT_EXCLUDE_FILES:
                continue
            if depth <= 1:
                markers.append(rel)
            ext = Path(name).suffix.lower()
            if ext:
                extensions[ext] = extensions.get(ext, 0) + 1
    return {"manifests": sorted(manifests), "markers": markers, "extensions": extensions}


def _read_package_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def detect_tech_stack(project_dir: str | Path) -> dict:
    """Detect project stacks from manifest files and source extensions.

    Read-only: never imports or executes project code. Unknown projects still
    return a valid generic stack record.
    """
    root = Path(project_dir).expanduser()
    if not root.is_dir():
        raise PortableError(
            "project_not_directory", "项目目录不存在或不是目录。", {"path": str(root)}
        )
    scan = _scan_markers(root)
    markers = set(scan["markers"])
    top = {marker for marker in markers if "/" not in marker}
    exts = scan["extensions"]
    detected: list[dict] = []

    def add(
        type_id: str,
        *,
        languages: list[str],
        found_markers: list[str],
        found_manifests: list[str],
        evidence_count: int,
        confidence: str,
    ) -> None:
        detected.append(
            {
                "id": type_id,
                "label": _STACK_LABELS[type_id],
                "languages": languages,
                "markers": sorted(dict.fromkeys(found_markers)),
                "manifests": sorted(dict.fromkeys(found_manifests)),
                "evidence_count": evidence_count,
                "confidence": confidence,
            }
        )

    py_manifests = [name for name in ("pyproject.toml", "requirements.txt", "Pipfile", "setup.py") if name in top]
    if py_manifests or exts.get(".py", 0) > 0:
        found_markers = list(py_manifests)
        add(
            "python",
            languages=["Python"],
            found_markers=found_markers,
            found_manifests=py_manifests,
            evidence_count=len(py_manifests) * 3 + exts.get(".py", 0),
            confidence="high" if py_manifests else "medium",
        )

    if "package.json" in top:
        pkg = _read_package_json(root / "package.json")
        deps = {}
        for key in ("dependencies", "devDependencies", "peerDependencies"):
            block = pkg.get(key)
            if isinstance(block, dict):
                deps.update(block)
        dep_names = set(deps.keys())
        markers_js = ["package.json"]
        if "vue" in dep_names or "nuxt" in dep_names or any(
            (root / name).exists() for name in ("vue.config.js", "vite.config.ts")
        ) and "vue" in dep_names:
            type_id = "vue"
        elif "react" in dep_names or "next" in dep_names:
            type_id = "react"
        elif any(name in dep_names for name in ("typescript", "@types/node")) or "tsconfig.json" in top or exts.get(".ts", 0) or exts.get(".tsx", 0):
            type_id = "typescript"
        else:
            type_id = "javascript"
        languages = ["JavaScript"]
        if type_id in ("typescript", "vue", "react") or exts.get(".ts", 0) or exts.get(".tsx", 0):
            languages.append("TypeScript")
        if type_id == "vue":
            languages.append("Vue")
        if type_id == "react":
            languages.append("React")
        for marker in ("tsconfig.json", "vite.config.js", "vite.config.ts", "vue.config.js"):
            if marker in top:
                markers_js.append(marker)
        add(
            type_id,
            languages=sorted(dict.fromkeys(languages)),
            found_markers=markers_js,
            found_manifests=["package.json"],
            evidence_count=3 + exts.get(".js", 0) + exts.get(".ts", 0) + exts.get(".tsx", 0) + len(dep_names),
            confidence="high",
        )

    java_manifests = [name for name in ("pom.xml", "build.gradle", "build.gradle.kts") if name in top]
    if java_manifests or exts.get(".java", 0) > 0:
        add(
            "java",
            languages=["Java"],
            found_markers=list(java_manifests),
            found_manifests=java_manifests,
            evidence_count=len(java_manifests) * 3 + exts.get(".java", 0),
            confidence="high" if java_manifests else "medium",
        )

    if "Cargo.toml" in top or exts.get(".rs", 0) > 0:
        add(
            "rust",
            languages=["Rust"],
            found_markers=["Cargo.toml"] if "Cargo.toml" in top else [],
            found_manifests=["Cargo.toml"] if "Cargo.toml" in top else [],
            evidence_count=(3 if "Cargo.toml" in top else 0) + exts.get(".rs", 0),
            confidence="high" if "Cargo.toml" in top else "medium",
        )
    if "go.mod" in top or exts.get(".go", 0) > 0:
        add(
            "go",
            languages=["Go"],
            found_markers=["go.mod"] if "go.mod" in top else [],
            found_manifests=["go.mod"] if "go.mod" in top else [],
            evidence_count=(3 if "go.mod" in top else 0) + exts.get(".go", 0),
            confidence="high" if "go.mod" in top else "medium",
        )
    dotnet_markers = [m for m in scan["markers"] if m.lower().endswith((".sln", ".csproj"))]
    if dotnet_markers:
        add(
            "dotnet",
            languages=["C#"],
            found_markers=dotnet_markers,
            found_manifests=dotnet_markers,
            evidence_count=3 + exts.get(".cs", 0),
            confidence="high",
        )

    priority = ["python", "vue", "react", "typescript", "javascript", "java", "rust", "go", "dotnet"]
    detected.sort(key=lambda item: (-item["evidence_count"], priority.index(item["id"])))
    suggested: list[dict] = []
    seen_commands: set[str] = set()

    def add_command(label: str, command: str, source: str, kind: str) -> None:
        if not command or command in seen_commands:
            return
        seen_commands.add(command)
        suggested.append(
            {
                "id": f"suggested:{len(suggested) + 1}",
                "label": label,
                "command": command,
                "source": source,
                "kind": kind,
                "auto_run": False,
            }
        )

    if "package.json" in top:
        pkg = _read_package_json(root / "package.json")
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        if "test" in scripts:
            add_command("Node 测试脚本", "npm test", "package.json scripts.test", "test")
        if "build" in scripts:
            add_command("Node 构建脚本", "npm run build", "package.json scripts.build", "build")
    if py_manifests or exts.get(".py", 0) > 0:
        has_tests = any(
            marker.startswith("tests/") and marker.endswith(".py") for marker in markers
        ) or (root / "tests").is_dir()
        if has_tests:
            add_command("Python 单元测试", "python -m unittest discover -s tests -v", "python project layout", "test")
        else:
            add_command("Python 语法编译检查", "python -m compileall -q .", "python project layout", "build")
    if java_manifests:
        if "pom.xml" in java_manifests:
            add_command("Maven 测试", "mvn test", "pom.xml", "test")
        else:
            add_command("Gradle 测试", "gradle test", "build.gradle", "test")
    if "Cargo.toml" in top:
        add_command("Cargo 测试", "cargo test", "Cargo.toml", "test")
    if "go.mod" in top:
        add_command("Go 测试", "go test ./...", "go.mod", "test")
    if dotnet_markers:
        add_command(".NET 测试", "dotnet test", ".NET 项目文件", "test")

    primary = detected[0] if detected else None
    languages = sorted({lang for item in detected for lang in item["languages"]})
    manifests = sorted({item for item in detected for item in item["manifests"]})
    all_markers = sorted({item for item in detected for item in item["markers"]})
    limitations: list[str] = []
    if not detected:
        limitations.append(
            "未识别到已知技术栈；仍可进行会话导出、开发记忆与代码现场交接，项目特定验收命令需手动配置。"
        )
    else:
        limitations.append("技术栈检测只读取清单与文件扩展名，不导入项目代码、不安装依赖。")
    return {
        "schema_version": PORTABLE_TECH_STACK_SCHEMA,
        "project_dir": str(root.resolve()),
        "primary_type": primary["id"] if primary else "generic",
        "primary_label": primary["label"] if primary else _STACK_LABELS["generic"],
        "matched": bool(detected),
        "detected": bool(detected),
        "types": detected,
        "languages": languages,
        "manifests": manifests,
        "markers": all_markers,
        "suggested_commands": suggested,
        "limitations": limitations,
    }


# ---------------------------------------------------------------------------
# generic acceptance configuration
# ---------------------------------------------------------------------------
def build_acceptance_config(
    project_dir: str | Path,
    stack: dict | None = None,
    *,
    protected_files=None,
    check_commands=None,
    frozen_tests=None,
    business_rules=None,
    forbidden_methods=None,
) -> dict:
    root = Path(project_dir).expanduser()
    stack = stack or detect_tech_stack(root)
    protected_list = _normalize_rel_list(protected_files)
    frozen_list = _normalize_rel_list(frozen_tests)
    commands = _normalize_command_list(check_commands)

    protected_entries = []
    for rel in protected_list:
        target = root / rel
        protected_entries.append(
            {
                "path": rel,
                "exists": target.is_file(),
                "sha256": _sha256_file(target) if target.is_file() else None,
                "bytes": target.stat().st_size if target.is_file() else None,
            }
        )
    dependency_entries = []
    for rel in stack.get("manifests") or []:
        target = root / rel
        if target.is_file():
            dependency_entries.append(
                {
                    "path": rel,
                    "sha256": _sha256_file(target),
                    "bytes": target.stat().st_size,
                }
            )

    suggested = []
    for item in stack.get("suggested_commands") or []:
        command = str(item.get("command") or "").strip()
        if not command:
            continue
        suggested.append(
            {
                "id": item.get("id") or f"suggested:{len(suggested) + 1}",
                "label": item.get("label") or "项目检查",
                "command": command,
                "source": item.get("source") or "stack_detected",
                "origin": "stack_detected",
                "kind": item.get("kind") or "custom",
                "auto_run": False,
            }
        )
    project_checks: list[dict] = []
    seen: set[str] = set()
    # Explicitly configured commands become the active project-specific checks;
    # detected stack commands remain visible as suggestions so missing tools do
    # not block a project whose real checks are configured by the user.
    active_source = commands if commands else suggested
    for index, item in enumerate(active_source, 1):
        command = str(item.get("command") or "").strip()
        if not command or command in seen:
            continue
        seen.add(command)
        project_checks.append(
            {
                "id": item.get("id") or f"project:{index}",
                "label": item.get("label") or f"项目检查 {index}",
                "command": command,
                "source": item.get("source") or item.get("origin") or "configured",
                "origin": item.get("origin") or "stack_detected",
                "kind": item.get("kind") or "custom",
                "auto_run": False,
            }
        )
    rules = [str(x).strip() for x in (business_rules or []) if str(x).strip()]
    forbidden = [str(x).strip() for x in (forbidden_methods or []) if str(x).strip()]
    return {
        "schema_version": PORTABLE_ACCEPTANCE_SCHEMA,
        "generated_at": now_iso(),
        "project": {
            "name": root.name,
            "root_path": str(root.resolve()),
            "tech_stack": {
                "primary_type": stack.get("primary_type"),
                "primary_label": stack.get("primary_label"),
                "languages": stack.get("languages") or [],
                "manifests": stack.get("manifests") or [],
            },
        },
        "common": {
            "description": "通用检查：适用于任意项目，不依赖具体业务函数名或固定测试数量。",
            "checks": [
                {"id": "file_integrity", "label": "文件完整性", "required": True},
                {"id": "git_repo_identity", "label": "Git 仓库身份", "required": True},
                {"id": "code_modification_scope", "label": "代码修改范围", "required": True},
                {"id": "protected_files", "label": "受保护文件", "required": True},
                {"id": "dependency_files", "label": "依赖清单文件", "required": True},
                {"id": "environment_tools", "label": "环境与工具可用性", "required": True},
                {"id": "workspace_restore", "label": "工作区恢复结果", "required": True},
            ],
            "protected_files": protected_entries,
            "dependency_files": dependency_entries,
        },
        "project_specific": {
            "description": "项目特定检查：命令、编译要求、受保护数据与业务规则；未运行不会显示为通过。",
            "checks": project_checks,
            "suggested_commands": suggested,
            "frozen_tests": frozen_list,
            "business_rules": rules,
            "forbidden_methods": forbidden,
        },
        "truth_policy": {
            "not_run_is_not_passed": True,
            "timeout_is_failed": True,
            "missing_dependency_is_failed": True,
            "import_never_executes_commands": True,
        },
    }


def _tool_path(name: str) -> str | None:
    value = shutil.which(name)
    if value:
        return value
    if name == "python":
        return sys.executable if Path(sys.executable).is_file() else None
    return None


def _command_tools(commands: list[str]) -> list[str]:
    found: list[str] = []
    for command in commands:
        text = command.strip()
        if not text:
            continue
        if text.startswith('"'):
            end = text.find('"', 1)
            token = text[1:end] if end > 1 else text.strip('"')
        else:
            token = text.split()[0]
        token = Path(token).name.lower()
        if token.endswith(".exe"):
            token = token[:-4]
        if token and token not in found:
            found.append(token)
    return found


def _git_status_paths(workspace: Path) -> list[str] | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(workspace), "status", "--porcelain", "-z", "--untracked-files=all"],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    tokens = result.stdout.decode("utf-8", errors="replace").split("\x00")
    paths: list[str] = []
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry:
            continue
        if len(entry) < 4:
            continue
        status = entry[:2]
        path = entry[3:].replace("\\", "/")
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            if index < len(tokens):
                index += 1
        if path and path not in HANDOFF_ARTIFACT_FILES:
            paths.append(path)
    return sorted(dict.fromkeys(paths))


def _git_scene_sets(workspace: Path) -> dict:
    """Return staged/unstaged/untracked path sets using repo line-ending config."""
    cp = subprocess.run(
        ["git", "-C", str(workspace), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        capture_output=True,
        timeout=30,
    )
    if cp.returncode != 0:
        raise PortableError(
            "git_status_failed",
            "无法读取 Git 工作树状态。",
            {"error": cp.stderr.decode("utf-8", errors="replace")[:500]},
        )
    tokens = cp.stdout.decode("utf-8", errors="replace").split("\x00")
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if not entry or len(entry) < 4:
            continue
        x, y, path = entry[0], entry[1], entry[3:].replace("\\", "/")
        if x in ("R", "C") or y in ("R", "C"):
            if index < len(tokens):
                index += 1
        if x == "?" and y == "?":
            untracked.append(path)
        else:
            if x not in (" ", "?"):
                staged.append(path)
            if y not in (" ", "?"):
                unstaged.append(path)
    return {
        "staged": sorted(dict.fromkeys(staged)),
        "unstaged": sorted(dict.fromkeys(unstaged)),
        "untracked": sorted(dict.fromkeys(untracked)),
    }


def _walk_workspace_rel_files(workspace: Path) -> list[str]:
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(name for name in dirnames if name != ".git")
        rel_dir = Path(dirpath).relative_to(workspace)
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix() if rel_dir.parts else name
            if rel in HANDOFF_ARTIFACT_FILES:
                continue
            files.append(rel)
    return sorted(files)


def run_acceptance(
    config: dict,
    *,
    workspace: str | Path,
    package_integrity: dict | None = None,
    expected_files: list[dict] | None = None,
    git_expected: dict | None = None,
    restoration: dict | None = None,
    run_project_checks: bool = False,
    timeout: float = DEFAULT_ACCEPTANCE_TIMEOUT,
) -> dict:
    """Evaluate generic + project-specific checks with truthful statuses."""
    workspace = Path(workspace).expanduser()
    checks: list[dict] = []

    def add(check_id: str, label: str, status: str, detail: str, evidence: dict | None = None):
        checks.append(
            {
                "id": check_id,
                "label": label,
                "status": status,
                "detail": detail,
                "evidence": evidence or {},
            }
        )

    expected_map = {item["path"]: item for item in (expected_files or []) if _safe_rel_path(item.get("path", ""))}
    common = config.get("common") or {}

    # 1. file_integrity
    integrity_ok = bool((package_integrity or {}).get("ok")) if package_integrity is not None else True
    mismatched: list[str] = []
    missing_files: list[str] = []
    checked_files = 0
    if expected_map and workspace.is_dir():
        for rel, item in expected_map.items():
            target = workspace / rel
            if not target.is_file():
                missing_files.append(rel)
                continue
            checked_files += 1
            matched, _normalized = _hash_matches(_sha256_file(target), item.get("sha256"), target)
            if not matched:
                mismatched.append(rel)
    if not integrity_ok:
        add(
            "file_integrity",
            "文件完整性",
            "failed",
            "交接包清单校验未通过。",
            {"integrity": package_integrity},
        )
    elif missing_files or mismatched:
        add(
            "file_integrity",
            "文件完整性",
            "failed",
            f"恢复后文件缺失 {len(missing_files)} 个，哈希不一致 {len(mismatched)} 个。",
            {"missing": missing_files[:20], "mismatched": mismatched[:20], "checked": checked_files},
        )
    elif expected_map:
        add(
            "file_integrity",
            "文件完整性",
            "passed",
            f"已核对 {checked_files} 个文件哈希，全部与交接包快照一致。",
            {"checked": checked_files},
        )
    elif package_integrity is not None:
        add(
            "file_integrity",
            "文件完整性",
            "passed",
            f"交接包 {package_integrity.get('verified_files', 0)} 个文件 SHA-256 校验通过。",
            {"verified_files": package_integrity.get("verified_files")},
        )
    else:
        add("file_integrity", "文件完整性", "not_run", "未提供包完整性报告或文件快照。", {})

    # 2. git_repo_identity
    git_info = git_expected or {}
    inside_git = (workspace / ".git").exists()
    if git_info:
        def git_out(*args: str) -> str | None:
            try:
                cp = subprocess.run(
                    ["git", "-C", str(workspace), *args],
                    capture_output=True,
                    text=True,
                    timeout=20,
                    encoding="utf-8",
                    errors="replace",
                )
            except (OSError, subprocess.SubprocessError):
                return None
            return cp.stdout.strip() if cp.returncode == 0 else None

        actual_head = git_out("rev-parse", "HEAD")
        actual_root = git_out("rev-list", "--max-parents=0", "HEAD")
        actual_root_first = actual_root.splitlines()[0].strip() if actual_root else None
        expected_head = git_info.get("head")
        expected_root = git_info.get("root_commit_sha")
        expected_baseline = git_info.get("baseline_sha") or expected_head
        ok_identity = inside_git and bool(actual_head)
        if ok_identity and expected_root and actual_root_first:
            # Multiple roots: accept if expected root is any of them.
            roots = {line.strip() for line in (actual_root or "").splitlines() if line.strip()}
            ok_identity = expected_root in roots
        if ok_identity and expected_baseline and git_info.get("check_baseline_head"):
            ok_identity = actual_head == expected_baseline
        if ok_identity:
            add(
                "git_repo_identity",
                "Git 仓库身份",
                "passed",
                "工作区 Git 仓库身份与交接包基线一致。",
                {
                    "head": actual_head,
                    "root_commit": actual_root_first,
                    "expected_root_commit": expected_root,
                },
            )
        else:
            add(
                "git_repo_identity",
                "Git 仓库身份",
                "failed",
                "工作区不是 Git 仓库，或仓库身份/基线提交与交接包不一致。",
                {
                    "is_git": inside_git,
                    "head": actual_head,
                    "root_commit": actual_root_first,
                    "expected_root_commit": expected_root,
                    "expected_baseline": expected_baseline,
                },
            )
    elif restoration and restoration.get("mode") in ("non_git_file_snapshot", "context_only_existing_repo"):
        add(
            "git_repo_identity",
            "Git 仓库身份",
            "not_applicable",
            "非 Git 项目或上下文包，不校验 Git 仓库身份。",
            {"mode": restoration.get("mode")},
        )
    else:
        add("git_repo_identity", "Git 仓库身份", "not_run", "未提供 Git 身份期望。", {})

    # 3. code_modification_scope
    expected_changes = git_info.get("expected_changes")
    if expected_changes is not None and inside_git:
        observed = _git_status_paths(workspace)
        if observed is None:
            add("code_modification_scope", "代码修改范围", "failed", "无法读取工作区 Git 状态。", {})
        else:
            expected_set = sorted({str(p).replace("\\", "/") for p in expected_changes})
            extra = sorted(set(observed) - set(expected_set))
            missing_changes = sorted(set(expected_set) - set(observed))
            if extra or missing_changes:
                add(
                    "code_modification_scope",
                    "代码修改范围",
                    "failed",
                    "工作区修改范围与交接包 Git 快照不一致。",
                    {"observed": observed, "expected": expected_set, "extra": extra, "missing": missing_changes},
                )
            else:
                add(
                    "code_modification_scope",
                    "代码修改范围",
                    "passed",
                    f"工作区修改范围与 Git 快照一致（{len(observed)} 个路径）。",
                    {"paths": observed},
                )
    elif expected_map and workspace.is_dir():
        actual_files = _walk_workspace_rel_files(workspace)
        expected_paths = sorted(expected_map)
        extra = sorted(set(actual_files) - set(expected_paths))
        missing = sorted(set(expected_paths) - set(actual_files))
        if extra or missing:
            add(
                "code_modification_scope",
                "代码修改范围",
                "failed",
                "恢复目录文件集合与快照清单不一致。",
                {"extra": extra[:20], "missing": missing[:20]},
            )
        else:
            add(
                "code_modification_scope",
                "代码修改范围",
                "passed",
                f"恢复目录文件集合与文件快照一致（{len(actual_files)} 个文件）。",
                {"file_count": len(actual_files)},
            )
    else:
        add(
            "code_modification_scope",
            "代码修改范围",
            "not_applicable",
            "当前交接范围不含代码快照，无法比较修改范围。",
            {},
        )

    # 4. protected_files
    protected = common.get("protected_files") or []
    if not protected:
        add("protected_files", "受保护文件", "not_applicable", "未配置受保护文件。", {})
    elif not workspace.is_dir():
        add("protected_files", "受保护文件", "failed", "工作区目录不存在。", {})
    else:
        violations = []
        checked = 0
        for item in protected:
            rel = item.get("path")
            if not _safe_rel_path(str(rel or "")):
                violations.append({"path": rel, "reason": "unsafe_path"})
                continue
            target = workspace / rel
            expected_exists = item.get("exists", True)
            if expected_exists and not target.is_file():
                violations.append({"path": rel, "reason": "missing"})
                continue
            if not expected_exists and target.exists():
                violations.append({"path": rel, "reason": "unexpected_present"})
                continue
            checked += 1
            expected_hash = item.get("sha256")
            if expected_hash and target.is_file():
                matched, normalized = _hash_matches(_sha256_file(target), expected_hash, target)
                if not matched:
                    violations.append({"path": rel, "reason": "hash_mismatch"})
                elif normalized:
                    # Line ending difference only; content still matches.
                    pass
        if violations:
            add(
                "protected_files",
                "受保护文件",
                "failed",
                f"{len(violations)} 个受保护文件缺失或被修改。",
                {"violations": violations[:20], "checked": checked},
            )
        else:
            add(
                "protected_files",
                "受保护文件",
                "passed",
                f"{checked} 个受保护文件保持与导出时一致。",
                {"checked": checked},
            )

    # 5. dependency_files
    dependencies = common.get("dependency_files") or []
    if not dependencies:
        add("dependency_files", "依赖清单文件", "not_applicable", "未检测到依赖清单文件。", {})
    elif not workspace.is_dir():
        add("dependency_files", "依赖清单文件", "failed", "工作区目录不存在。", {})
    else:
        dep_issues = []
        for item in dependencies:
            rel = item.get("path")
            target = workspace / str(rel or "")
            if not target.is_file():
                dep_issues.append({"path": rel, "reason": "missing"})
            elif item.get("sha256"):
                matched, _normalized = _hash_matches(_sha256_file(target), item.get("sha256"), target)
                if not matched:
                    dep_issues.append({"path": rel, "reason": "hash_mismatch"})
        if dep_issues:
            add(
                "dependency_files",
                "依赖清单文件",
                "failed",
                "依赖清单文件缺失或与交接包不一致。",
                {"issues": dep_issues},
            )
        else:
            add(
                "dependency_files",
                "依赖清单文件",
                "passed",
                f"{len(dependencies)} 个依赖清单文件与交接包一致。",
                {"files": [item.get("path") for item in dependencies]},
            )

    # 6. environment_tools
    stack_type = ((config.get("project") or {}).get("tech_stack") or {}).get("primary_type") or "generic"
    required_tools = list(_TOOL_REQUIREMENTS.get(stack_type, []))
    commands_for_tools = [
        item.get("command", "")
        for item in ((config.get("project_specific") or {}).get("checks") or [])
    ]
    for name in _command_tools(commands_for_tools):
        if name not in required_tools and name not in ("git",):
            required_tools.append(name)
    if git_info:
        if "git" not in required_tools:
            required_tools.append("git")
    tool_results = []
    missing_tools = []
    for name in required_tools:
        path = _tool_path(name)
        tool_results.append({"name": name, "found": bool(path), "path": path})
        if not path:
            missing_tools.append(name)
    if not required_tools:
        add("environment_tools", "环境与工具可用性", "not_applicable", "未识别到需要检查的工具。", {})
    elif missing_tools:
        add(
            "environment_tools",
            "环境与工具可用性",
            "failed",
            "缺少工具：" + ", ".join(missing_tools),
            {"tools": tool_results, "missing": missing_tools},
        )
    else:
        add(
            "environment_tools",
            "环境与工具可用性",
            "passed",
            "所需工具均可用：" + ", ".join(name for name in required_tools),
            {"tools": tool_results},
        )

    # 7. workspace_restore
    if restoration is None:
        add("workspace_restore", "工作区恢复结果", "not_run", "未提供恢复结果。", {})
    elif restoration.get("ok"):
        add(
            "workspace_restore",
            "工作区恢复结果",
            "passed",
            "工作区恢复步骤成功完成。",
            {k: restoration.get(k) for k in ("mode", "workspace", "restored_files", "verified_files", "git_restored")},
        )
    else:
        add(
            "workspace_restore",
            "工作区恢复结果",
            "failed",
            "工作区恢复未成功。",
            {"restoration": restoration},
        )

    # project-specific checks
    project_results = []
    for check in (config.get("project_specific") or {}).get("checks") or []:
        command = str(check.get("command") or "").strip()
        base = {
            "id": check.get("id") or "project:check",
            "label": check.get("label") or "项目检查",
            "command": command,
            "origin": check.get("origin") or "configured",
            "source": check.get("source") or "",
            "scope": "project_specific",
            "executed": False,
        }
        if not command:
            project_results.append({**base, "status": "not_run", "detail": "命令为空。", "evidence": {}})
            continue
        if not run_project_checks:
            project_results.append(
                {
                    **base,
                    "status": "not_run",
                    "detail": "未请求执行项目命令；未执行不会显示为通过。",
                    "evidence": {"reason": "execution_not_requested"},
                }
            )
            continue
        if not workspace.is_dir():
            project_results.append(
                {
                    **base,
                    "status": "failed",
                    "detail": "工作区目录不存在，无法执行命令。",
                    "evidence": {"reason": "workspace_missing"},
                    "executed": False,
                }
            )
            continue
        started = now_iso()
        try:
            proc = subprocess.run(
                command,
                cwd=str(workspace),
                shell=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                encoding="utf-8",
                errors="replace",
            )
            executed = True
            status = "passed" if proc.returncode == 0 else "failed"
            detail = "命令退出码 0。" if proc.returncode == 0 else f"命令退出码 {proc.returncode}。"
            evidence = {
                "exit_code": proc.returncode,
                "stdout": (proc.stdout or "")[:2000],
                "stderr": (proc.stderr or "")[:2000],
                "started_at": started,
                "finished_at": now_iso(),
            }
        except subprocess.TimeoutExpired as exc:
            executed = True
            status = "timeout"
            detail = f"命令超过 {timeout} 秒未完成。"
            evidence = {
                "timed_out": True,
                "stdout": str(exc.stdout or "")[:1000],
                "stderr": str(exc.stderr or "")[:1000],
            }
        except OSError as exc:
            executed = False
            status = "failed"
            detail = f"无法启动命令：{exc}"
            evidence = {"reason": "spawn_failed", "error": str(exc)}
        project_results.append(
            {**base, "status": status, "detail": detail, "evidence": evidence, "executed": executed}
        )

    all_project = project_results
    common_ids = {item.get("id") for item in common.get("checks") or []}
    common_results = [item for item in checks if item["id"] in common_ids]
    failed = [item for item in common_results + all_project if item["status"] in ("failed", "timeout")]
    not_run_projects = [item for item in all_project if item["status"] == "not_run"]
    not_run_common = [
        item for item in common_results if item["status"] == "not_run"
    ]
    if failed:
        overall = "failed"
    elif not_run_projects or not_run_common or not all_project:
        overall = "partial"
    else:
        overall = "passed"
    reasons: list[str] = []
    if not_run_projects:
        reasons.append("project_checks_not_run")
    if not_run_common:
        reasons.append("common_checks_not_run")
    if not all_project:
        reasons.append("no_project_specific_checks_configured")
    if failed:
        reasons.append("checks_failed")
    summary = {
        "common_total": len(common_results),
        "common_passed": sum(1 for item in common_results if item["status"] == "passed"),
        "common_failed": sum(1 for item in common_results if item["status"] in ("failed", "timeout")),
        "common_not_applicable": sum(1 for item in common_results if item["status"] == "not_applicable"),
        "common_not_run": len(not_run_common),
        "project_total": len(all_project),
        "project_passed": sum(1 for item in all_project if item["status"] == "passed"),
        "project_failed": sum(1 for item in all_project if item["status"] in ("failed", "timeout")),
        "project_not_run": len(not_run_projects),
        "executed_project_commands": sum(1 for item in all_project if item.get("executed")),
    }
    return {
        "schema_version": "agenttransfer.portable.acceptance_result.v1",
        "generated_at": now_iso(),
        "workspace": str(workspace),
        "overall": overall,
        "passed": overall == "passed",
        "run_project_checks": bool(run_project_checks),
        "summary": summary,
        "reasons": reasons,
        "common": {"checks": common_results},
        "project_specific": {"checks": all_project},
        "limitations": [
            "未执行、缺依赖或超时的检查不会显示为通过。",
            "通用检查不依赖实验室预约系统的函数名、固定提交 SHA、文件名或测试数量。",
        ],
    }


# ---------------------------------------------------------------------------
# snapshot / git capture
# ---------------------------------------------------------------------------
def _git_run(repo: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )


def _scrub_remote(value: str | None) -> str | None:
    if not value:
        return None
    return re.sub(r"://[^/@]+@", "://***@", value.strip())


def _git_repository_metadata(repo: Path, probe: dict | None = None) -> dict:
    probe = probe or sw._git_probe(repo)
    if not probe.get("is_git"):
        return {
            "is_git": False,
            "head": None,
            "branch": None,
            "root_commit_sha": None,
            "remote": None,
            "dirty_count": None,
        }
    head = probe.get("head")
    branch_cp = _git_run(repo, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_cp.stdout.strip() if branch_cp.returncode == 0 else None
    root_cp = _git_run(repo, "rev-list", "--max-parents=0", "HEAD")
    roots = [line.strip() for line in root_cp.stdout.splitlines() if line.strip()]
    remote_cp = _git_run(repo, "config", "--get", "remote.origin.url")
    remote = _scrub_remote(remote_cp.stdout.strip()) if remote_cp.returncode == 0 else None
    return {
        "is_git": True,
        "head": head,
        "branch": branch,
        "root_commit_sha": roots[0] if roots else None,
        "remote": remote,
        "dirty_count": probe.get("dirty_count"),
    }


def _scan_snapshot_files(
    root: Path,
    *,
    copy_to: Path | None = None,
) -> dict:
    files: list[dict] = []
    excluded: list[dict] = []
    directories: list[str] = []
    total_bytes = 0
    limit_excluded = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        kept_dirs = []
        for name in sorted(dirnames):
            rel = (rel_dir / name).as_posix() if rel_dir.parts else name
            item = Path(dirpath) / name
            if name in SNAPSHOT_EXCLUDE_DIRS:
                excluded.append({"path": rel, "reason": "excluded_directory"})
                continue
            if item.is_symlink():
                excluded.append({"path": rel, "reason": "symlink"})
                limit_excluded += 1
                continue
            kept_dirs.append(name)
            directories.append(rel)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            rel = (rel_dir / name).as_posix() if rel_dir.parts else name
            item = Path(dirpath) / name
            if not _safe_rel_path(rel):
                excluded.append({"path": rel, "reason": "unsafe_path"})
                limit_excluded += 1
                continue
            if name in SNAPSHOT_EXCLUDE_FILES:
                excluded.append({"path": rel, "reason": "excluded_file"})
                continue
            if item.is_symlink():
                excluded.append({"path": rel, "reason": "symlink"})
                limit_excluded += 1
                continue
            if not item.is_file():
                excluded.append({"path": rel, "reason": "not_a_file"})
                continue
            size = item.stat().st_size
            reason = None
            if len(files) >= MAX_SNAPSHOT_FILES:
                reason = "file_limit"
            elif size > MAX_SNAPSHOT_FILE_BYTES:
                reason = "file_too_large"
            elif total_bytes + size > MAX_SNAPSHOT_TOTAL_BYTES:
                reason = "total_size_limit"
            if reason:
                excluded.append({"path": rel, "reason": reason, "bytes": size})
                limit_excluded += 1
                continue
            data = item.read_bytes()
            if copy_to is not None:
                target = copy_to / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            total_bytes += len(data)
            files.append(
                {
                    "path": rel,
                    "size": len(data),
                    "sha256": _sha256_bytes(data),
                }
            )
    return {
        "files": files,
        "directories": sorted(set(directories)),
        "excluded": excluded,
        "limit_excluded": limit_excluded,
        "file_count": len(files),
        "total_bytes": total_bytes,
    }


def _deleted_tracked_files(root: Path, snapshot_paths: set[str]) -> list[str]:
    try:
        cp = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if cp.returncode != 0:
        return []
    deleted = []
    for raw in cp.stdout.decode("utf-8", errors="replace").split("\x00"):
        rel = raw.replace("\\", "/").strip()
        if not rel or not _safe_rel_path(rel):
            continue
        if rel in snapshot_paths:
            continue
        parts = PurePosixPath(rel).parts
        if any(part in SNAPSHOT_EXCLUDE_DIRS for part in parts):
            continue
        target = root / rel
        if not target.exists():
            deleted.append(rel)
    return sorted(dict.fromkeys(deleted))


def _capture_git_bundle(repo: Path, dest: Path, *, meta: dict) -> dict:
    head = meta.get("head")
    if not meta.get("is_git") or not head:
        return {
            "present": False,
            "path": None,
            "reason": "no_git_commits" if meta.get("is_git") else "not_git_repo",
        }
    try:
        cp = _git_run(repo, "bundle", "create", str(dest), "--all", timeout=60.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"present": False, "path": None, "reason": "git_bundle_failed", "error": str(exc)}
    if cp.returncode != 0 or not dest.is_file():
        try:
            dest.unlink()
        except OSError:
            pass
        return {
            "present": False,
            "path": None,
            "reason": "git_bundle_failed",
            "error": (cp.stderr or cp.stdout or "").strip()[:500],
        }
    size = dest.stat().st_size
    if size > MAX_GIT_BUNDLE_BYTES:
        try:
            dest.unlink()
        except OSError:
            pass
        return {
            "present": False,
            "path": None,
            "reason": "git_bundle_too_large",
            "bytes": size,
            "limit": MAX_GIT_BUNDLE_BYTES,
        }
    return {
        "present": True,
        "path": "project/git.bundle",
        "bytes": size,
        "sha256": _sha256_file(dest),
        "head": head,
        "branch": meta.get("branch"),
        "root_commit_sha": meta.get("root_commit_sha"),
        "command": "git bundle create project/git.bundle --all",
    }


def _git_layers_from_passport(passport_dir: Path) -> dict:
    baseline_path = passport_dir / "runtime" / "git" / "baseline.json"
    if not baseline_path.is_file():
        return {"baseline": None, "layers": {}, "expected_changes": [], "files": []}
    document = _read_json(baseline_path, label="runtime/git/baseline.json")
    layers = document.get("layers") or {}
    expected: list[str] = []
    for layer_name in ("staged", "unstaged"):
        for row in layers.get(layer_name, {}).get("files") or []:
            path = row.get("path") if isinstance(row, dict) else row
            if isinstance(path, str) and path:
                expected.append(path.replace("\\", "/"))
    for row in layers.get("untracked", {}).get("selected") or []:
        path = row.get("path") if isinstance(row, dict) else row
        if isinstance(path, str) and path:
            expected.append(path.replace("\\", "/"))
    return {
        "baseline": document.get("baseline_commit") or {"sha": document.get("current_head")},
        "layers": {
            name: {
                "status": (block or {}).get("status"),
                "file_count": len((block or {}).get("files") or (block or {}).get("selected") or []),
            }
            for name, block in layers.items()
            if isinstance(block, dict)
        },
        "expected_changes": sorted(dict.fromkeys(expected)),
        "files": sorted(
            p.relative_to(passport_dir).as_posix()
            for p in (passport_dir / "runtime" / "git").rglob("*")
            if p.is_file()
        )
        if (passport_dir / "runtime" / "git").is_dir()
        else [],
    }


# ---------------------------------------------------------------------------
# package verify / extract / inspect
# ---------------------------------------------------------------------------
def _validate_zip_entries(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if len(infos) > MAX_PACKAGE_ENTRIES:
        raise PortableError(
            "package_too_large", "交接包条目数量超过限制。", {"entries": len(infos), "limit": MAX_PACKAGE_ENTRIES}
        )
    total = 0
    names: set[str] = set()
    file_infos: list[zipfile.ZipInfo] = []
    for info in infos:
        name = info.filename
        if info.is_dir():
            continue
        if not _safe_rel_path(name):
            raise PortableError(
                "invalid_package_path", "交接包包含不安全的文件路径。", {"entry": name}
            )
        if name in names:
            raise PortableError("duplicate_entry", "交接包包含重复条目。", {"entry": name})
        names.add(name)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise PortableError("symlink_entry", "交接包不允许符号链接条目。", {"entry": name})
        if info.flag_bits & 0x1:
            raise PortableError("encrypted_entry", "交接包不允许加密条目。", {"entry": name})
        total += info.file_size
        if info.file_size > MAX_PACKAGE_FILE_BYTES:
            raise PortableError(
                "package_too_large",
                "交接包内单个文件超过大小限制。",
                {"entry": name, "bytes": info.file_size, "limit": MAX_PACKAGE_FILE_BYTES},
            )
        if total > MAX_PACKAGE_TOTAL_BYTES:
            raise PortableError(
                "package_too_large",
                "交接包解压后体积超过限制。",
                {"total_bytes": total, "limit": MAX_PACKAGE_TOTAL_BYTES},
            )
        file_infos.append(info)
    if "manifest.json" not in names:
        raise PortableError("missing_manifest", "交接包缺少 manifest.json。", {})
    if "checksums.json" not in names:
        raise PortableError("missing_checksums", "交接包缺少 checksums.json。", {})
    return file_infos


def _verify_package(package_path: str | Path) -> dict:
    path = Path(package_path).expanduser()
    if not path.is_file():
        raise PortableError("package_missing", "交接包文件不存在。", {"path": str(path)})
    if path.suffix.lower() not in (".agentpassport", ".zip"):
        raise PortableError(
            "bad_package_extension",
            "只支持 .agentpassport（或兼容读取 .zip）交接包。",
            {"path": str(path), "extension": path.suffix},
        )
    size = path.stat().st_size
    if size <= 0 or size > MAX_PACKAGE_TOTAL_BYTES * 2:
        raise PortableError(
            "package_too_large", "交接包文件为空或超过大小限制。", {"bytes": size}
        )
    package_sha = _sha256_file(path)
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise PortableError(
            "invalid_package", "文件不是有效的 .agentpassport（ZIP）交接包。", {"error": str(exc)}
        ) from exc
    with zf:
        infos = _validate_zip_entries(zf)
        names = {info.filename for info in infos}
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            checksums = json.loads(zf.read("checksums.json").decode("utf-8"))
        except (ValueError, UnicodeDecodeError, OSError, KeyError) as exc:
            raise PortableError(
                "invalid_manifest", "manifest.json 或 checksums.json 不是有效 JSON。", {"error": str(exc)}
            ) from exc
        if not isinstance(manifest, dict) or manifest.get("schema_version") != PORTABLE_SCHEMA_VERSION:
            raise PortableError(
                "unsupported_package",
                "不支持的交接包版本。",
                {"schema_version": (manifest or {}).get("schema_version") if isinstance(manifest, dict) else None},
            )
        scope = manifest.get("scope")
        if scope not in SCOPES:
            raise PortableError("bad_scope", "交接包 scope 不合法。", {"scope": scope})
        if not isinstance(checksums, dict) or not isinstance(checksums.get("files"), dict):
            raise PortableError("invalid_checksums", "checksums.json 结构不合法。", {})
        expected_map = checksums["files"]
        expected_names = names - {"checksums.json"}
        missing_in_zip = sorted(set(expected_map) - expected_names)
        extra_entries = sorted(expected_names - set(expected_map))
        mismatched: list[str] = []
        bad_shape: list[str] = []
        for info in infos:
            name = info.filename
            if name == "checksums.json":
                continue
            expected = expected_map.get(name)
            if not isinstance(expected, str):
                if name in expected_names and name not in extra_entries:
                    bad_shape.append(name)
                continue
            actual = "sha256:" + _sha256_bytes(zf.read(name))
            if actual != expected:
                mismatched.append(name)
        audit = {
            "ok": not (missing_in_zip or extra_entries or mismatched or bad_shape),
            "verified_files": len(expected_names) - len(mismatched) - len(bad_shape),
            "expected_files": len(expected_map),
            "missing_in_zip": missing_in_zip,
            "extra_entries": extra_entries,
            "mismatched": mismatched,
            "bad_shape": bad_shape,
        }
        if not audit["ok"]:
            raise PortableError(
                "integrity_failed",
                "交接包完整性校验失败：文件缺失、被篡改或存在未登记文件。",
                audit,
            )
    return {
        "path": str(path.resolve()),
        "package_sha256": package_sha,
        "package_bytes": size,
        "manifest": manifest,
        "checksums": checksums,
        "names": sorted(names),
        "integrity": audit,
    }


def _extract_package(package_path: str | Path, dest_dir: str | Path, names: list[str]) -> Path:
    dest = Path(dest_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(Path(package_path)) as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename not in names:
                continue
            if not _safe_rel_path(info.filename):
                raise PortableError("invalid_package_path", "不允许的条目路径。", {"entry": info.filename})
            target = (dest / info.filename).resolve()
            try:
                target.relative_to(dest)
            except ValueError as exc:
                raise PortableError(
                    "invalid_package_path", "条目路径越出解压目录。", {"entry": info.filename}
                ) from exc
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info.filename))
    return dest


def _portable_dir_checksums(root: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == "checksums.json":
            continue
        mapping[rel] = "sha256:" + _sha256_file(path)
    return mapping


def _inspect_extracted(root: Path, verification: dict) -> dict:
    manifest = _read_json(root / "manifest.json", label="manifest.json")
    metadata = _read_json(root / "project" / "metadata.json", label="project/metadata.json")
    handoff = _read_json(root / "project" / "handoff.json", label="project/handoff.json")
    acceptance = _read_json(root / "project" / "acceptance.json", label="project/acceptance.json")
    sessions_doc = _read_json(root / "session" / "sessions.json", label="session/sessions.json")
    snapshot_path = root / "project" / "snapshot.json"
    snapshot = (
        _read_json(snapshot_path, label="project/snapshot.json")
        if snapshot_path.is_file()
        else {"kind": "none", "file_count": 0, "total_bytes": 0, "files": []}
    )
    redaction_path = root / "project" / "redaction.json"
    if redaction_path.is_file():
        redaction = _read_json(redaction_path, label="project/redaction.json")
    else:
        redaction = manifest.get("redaction") or handoff.get("redaction") or {
            "schema_version": rel.REDACTION_SCHEMA,
            "mode": None,
            "applied": False,
            "findings_count": 0,
            "counts": {},
            "findings": [],
            "snapshot": {
                "scanned": False,
                "findings_count": 0,
                "counts": {},
                "findings": [],
                "auto_modified": False,
                "note": "旧版本交接包未记录脱敏信息。",
            },
            "local_raw_preserved": True,
            "note": "旧版本交接包未记录脱敏信息；本阶段校验保持兼容读取。",
        }
    # Validate embedded Agent Passport with the real validator.
    passport_dir = root / "passport"
    try:
        passport_summary = pc.validate_passport(passport_dir)
        passport_inspect = pp.inspect_passport(passport_dir)
        embedded_manifest = _read_json(passport_dir / "manifest.json", label="passport/manifest.json")
    except Exception as exc:  # noqa: BLE001
        raise PortableError(
            "invalid_passport", "交接包内嵌的 Agent Passport 校验失败。", {"error": str(exc)}
        ) from exc
    context_path = root / "materials" / "CONTEXT.md"
    handoff_path = root / "materials" / "HANDOFF.md"
    context_text = context_path.read_text(encoding="utf-8", errors="replace") if context_path.is_file() else ""
    handoff_text = handoff_path.read_text(encoding="utf-8", errors="replace") if handoff_path.is_file() else ""
    return {
        "schema_version": PORTABLE_SCHEMA_VERSION,
        "package_path": verification["path"],
        "package_sha256": verification["package_sha256"],
        "package_bytes": verification["package_bytes"],
        "package_id": manifest.get("package_id"),
        "created_at": manifest.get("created_at"),
        "scope": manifest.get("scope"),
        "scope_label": SCOPE_LABELS.get(manifest.get("scope"), manifest.get("scope")),
        "scope_description": SCOPE_DESCRIPTIONS.get(manifest.get("scope"), ""),
        "project": metadata.get("project") or manifest.get("project") or {},
        "source": manifest.get("source") or {},
        "sessions": sessions_doc.get("sessions") or [],
        "session_count": len(sessions_doc.get("sessions") or []),
        "message_count": int((manifest.get("contents") or {}).get("messages") or 0),
        "memory_counts": (manifest.get("contents") or {}).get("memory") or {},
        "context": manifest.get("context") or {},
        "tech_stack": metadata.get("tech_stack") or manifest.get("tech_stack") or {},
        "git": metadata.get("git") or manifest.get("git") or {},
        "snapshot": {
            "kind": snapshot.get("kind") or "none",
            "file_count": snapshot.get("file_count"),
            "total_bytes": snapshot.get("total_bytes"),
            "excluded_count": len(snapshot.get("excluded") or []),
            "limit_excluded": snapshot.get("limit_excluded") or 0,
            "git_bundle": snapshot.get("git_bundle") or {"present": False},
            "has_file_snapshot": bool(snapshot.get("files")),
            "expected_changes": snapshot.get("expected_changes") or [],
        },
        "acceptance": {
            "schema_version": acceptance.get("schema_version"),
            "common_checks": [item.get("id") for item in (acceptance.get("common") or {}).get("checks") or []],
            "project_checks": [
                {
                    "id": item.get("id"),
                    "label": item.get("label"),
                    "command": item.get("command"),
                    "origin": item.get("origin"),
                }
                for item in (acceptance.get("project_specific") or {}).get("checks") or []
            ],
            "protected_files": [
                {"path": item.get("path"), "exists": item.get("exists")}
                for item in (acceptance.get("common") or {}).get("protected_files") or []
            ],
            "truth_policy": acceptance.get("truth_policy") or {},
        },
        "materials": {
            "handoff_path": "materials/HANDOFF.md",
            "context_path": "materials/CONTEXT.md",
            "handoff_chars": len(handoff_text),
            "context_chars": len(context_text),
            "handoff_preview": handoff_text[:500],
        },
        "redaction": redaction,
        "integrity": verification["integrity"],
        "passport": {
            "valid": True,
            "passport_id": embedded_manifest.get("passport_id"),
            "summary": passport_summary if isinstance(passport_summary, dict) else {},
            "inspect": passport_inspect,
        },
        "warnings": manifest.get("warnings") or [],
        "limitations": handoff.get("limitations") or manifest.get("limitations") or [],
        "restore_hint": handoff.get("restore") or {},
    }


def inspect_portable_package(
    package_path: str | Path,
    *,
    runtime: str | Path | None = None,
    record_event: str | None = "inspect",
) -> dict:
    """Verify integrity + embedded Passport and return a read-only preview.

    Never extracts to a user directory and never executes package code.
    """
    verification = _verify_package(package_path)
    with tempfile.TemporaryDirectory(prefix="at-portable-inspect-") as tmp:
        root = _extract_package(package_path, tmp, verification["names"])
        report = _inspect_extracted(root, verification)
    report["package_sha256"] = verification["package_sha256"]
    if runtime is not None:
        package_id = report.get("package_id") or verification["manifest"].get("package_id")
        if record_event:
            duplicate = rel.record_package_event(
                runtime,
                package_sha256=verification["package_sha256"],
                package_id=package_id,
                event=record_event,
                path=str(Path(package_path).resolve()),
                filename=Path(package_path).name,
            )
        else:
            duplicate = rel.inspect_ledger(runtime, verification["package_sha256"], package_id)
        report["duplicate_import"] = duplicate
    return report


# ---------------------------------------------------------------------------
# options / preview / create
# ---------------------------------------------------------------------------
def _normalize_source_scope(db_path: Path, *, project_id, source, session_ids):
    source = str(source or "").strip()
    if source not in sw.TOOLS:
        raise PortableError("bad_source", "来源必须是 codex、claude 或 trae。", {"source": source})
    project_id = str(project_id or "").strip()
    if not project_id:
        raise PortableError("project_required", "请选择要打包的项目。", {})
    projects = {item["id"]: item for item in ud.list_projects(db_path, with_counts=True)}
    project = projects.get(project_id)
    if project is None:
        raise PortableError("project_not_found", "找不到所选项目。", {"project_id": project_id})
    if not isinstance(session_ids, list) or not session_ids:
        raise PortableError("session_required", "请至少选择一个来源会话。", {})
    normalized: list[str] = []
    for value in session_ids:
        if not isinstance(value, str) or not value.strip():
            raise PortableError("bad_session", "会话 ID 不合法。", {"value": repr(value)})
        sid = value.strip()
        if sid not in normalized:
            normalized.append(sid)
    all_sessions = ud.list_sessions(db_path, project_id=project_id, limit=5000)
    by_id = {item["id"]: item for item in all_sessions}
    by_source_id = {}
    for item in all_sessions:
        by_source_id.setdefault(item.get("source_session_id"), item)
    selected = []
    for sid in normalized:
        session = by_id.get(sid) or by_source_id.get(sid)
        if session is None:
            raise PortableError("session_not_found", "找不到所选会话。", {"session_id": sid})
        if session.get("project_id") != project_id:
            raise PortableError(
                "session_project_mismatch",
                "所选会话不属于该项目。",
                {"session_id": session["id"], "project_id": project_id},
            )
        if session.get("source") != source:
            raise PortableError(
                "source_mismatch",
                "所选会话不属于所选来源。",
                {"session_id": session["id"], "session_source": session.get("source"), "source": source},
            )
        selected.append(session)
    if not selected:
        raise PortableError("session_required", "请至少选择一个来源会话。", {})
    selected.sort(key=lambda item: (item.get("created_at") or "", item.get("id") or ""))
    return project, source, selected


def _validate_scope(scope: str | None) -> str:
    value = str(scope or "context").strip()
    if value not in SCOPES:
        raise PortableError(
            "bad_scope", "打包范围必须是 context、incremental 或 full_project。", {"scope": value}
        )
    return value


def _validate_redaction_mode(value: str | None) -> str:
    mode = str(value or "redacted").strip().lower()
    if mode not in ("redacted", "raw"):
        raise PortableError(
            "bad_redaction_mode",
            "敏感信息处理模式必须是 redacted（脱敏副本）或 raw（原始副本）。",
            {"redaction_mode": value},
        )
    return mode


def _redact_context_bundle(bundle: dict) -> tuple[dict, dict, list, dict]:
    """Redact all string fields of a context bundle and recompute token stats."""
    redacted = rel.redact_structure(bundle, path="context")
    value = redacted["value"]
    text = str(value.get("text") or "")
    if text or bundle.get("text"):
        stat = dm.token_estimation(text)
        if isinstance(value.get("stats"), dict):
            value["stats"]["chars"] = stat["chars"]
            value["stats"]["estimated_tokens"] = stat["estimated_tokens"]
        if isinstance(value.get("estimation"), dict):
            value["estimation"] = stat
    return value, redacted["findings"], redacted["counts"], redacted


def _scan_snapshot_secrets(files_dir: Path, files_meta: list[dict]) -> tuple[dict, list]:
    counts: dict = {}
    findings: list = []
    for item in files_meta or []:
        rel_path = str(item.get("path") or "")
        if not _safe_rel_path(rel_path):
            continue
        path = files_dir / rel_path
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= 0 or size > 1024 * 1024:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in data:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        result = rel.scan_text(text, f"project/files/{rel_path}")
        for key, val in result["counts"].items():
            counts[key] = counts.get(key, 0) + int(val or 0)
        for finding in result["findings"]:
            if len(findings) < rel.MAX_FINDINGS:
                findings.append(finding)
    return counts, findings


def get_portable_options(db_path, *, project_id: str | None = None) -> dict:
    try:
        base = sw.get_switch_options(db_path, project_id=project_id)
    except sw.SwitchError as exc:
        raise PortableError(exc.code, exc.message, exc.detail) from exc
    selected = base.get("selected_project") or {}
    root_value = selected.get("root_path") if isinstance(selected, dict) else None
    stack = None
    git = None
    if root_value and Path(str(root_value)).is_dir():
        stack = detect_tech_stack(root_value)
        git = _git_repository_metadata(Path(str(root_value)))
    elif root_value:
        git = {"is_git": False, "error": "project_root_missing", "path": root_value}
    options = dict(base)
    options["schema_version"] = PORTABLE_OPTIONS_SCHEMA
    options["portable"] = {
        "scopes": [
            {
                "id": scope,
                "label": SCOPE_LABELS[scope],
                "description": SCOPE_DESCRIPTIONS[scope],
            }
            for scope in SCOPES
        ],
        "default_scope": "context",
        "package_extension": PACKAGE_EXTENSION,
        "upload_max_bytes": MAX_UPLOAD_BYTES,
        "snapshot_limits": {
            "max_files": MAX_SNAPSHOT_FILES,
            "max_file_bytes": MAX_SNAPSHOT_FILE_BYTES,
            "max_total_bytes": MAX_SNAPSHOT_TOTAL_BYTES,
            "max_git_bundle_bytes": MAX_GIT_BUNDLE_BYTES,
        },
        "selected_stack": stack,
        "selected_git": git,
        "initial_open": None,
    }
    return options


def _scope_plan(
    scope: str,
    *,
    project: dict,
    repo: Path | None,
    git_meta: dict | None,
    stack: dict,
    acceptance: dict,
) -> dict:
    warnings: list[str] = []
    limitations: list[str] = []
    if not stack.get("matched"):
        warnings.append("unknown_tech_stack_generic_mode")
    plan = {
        "scope": scope,
        "scope_label": SCOPE_LABELS[scope],
        "scope_description": SCOPE_DESCRIPTIONS[scope],
        "git_required": scope == "incremental",
        "includes_context": True,
        "includes_files_snapshot": scope == "full_project",
        "includes_git_bundle": False,
        "warnings": warnings,
        "limitations": limitations,
    }
    if scope == "context":
        limitations.append("上下文包不包含代码或文件快照，接收方必须已有项目源码。")
        return plan
    if scope == "incremental":
        if not (git_meta or {}).get("is_git"):
            raise PortableError(
                "incremental_requires_git_repo",
                "增量交接包需要 Git 仓库；非 Git 项目请选择完整项目包（文件快照）。",
                {"project": project.get("name"), "repo": str(repo) if repo else None},
            )
        if (git_meta or {}).get("dirty_count"):
            warnings.append("repo_has_uncommitted_changes_captured_as_snapshot")
        plan["git_baseline"] = {
            "head": git_meta.get("head"),
            "branch": git_meta.get("branch"),
            "root_commit_sha": git_meta.get("root_commit_sha"),
            "remote": git_meta.get("remote"),
            "dirty_count": git_meta.get("dirty_count"),
        }
        limitations.append("增量包要求接收方已拥有相同 Git 仓库历史与基线提交；不会补齐缺失提交。")
        return plan
    # full_project
    if repo and repo.is_dir():
        scan = _scan_snapshot_files(repo, copy_to=None)
        plan["snapshot_plan"] = {
            "file_count": scan["file_count"],
            "total_bytes": scan["total_bytes"],
            "excluded_count": len(scan["excluded"]),
            "limit_excluded": scan["limit_excluded"],
        }
        if scan["limit_excluded"]:
            warnings.append("project_snapshot_limit_excluded_files")
        if scan["limit_excluded"]:
            limitations.append(f"{scan['limit_excluded']} 个文件因限制未进入快照。")
    else:
        raise PortableError(
            "project_root_missing", "项目目录不存在，无法创建完整项目包。", {"project": project.get("name")}
        )
    if (git_meta or {}).get("is_git"):
        plan["includes_git_bundle"] = True
        plan["git_baseline"] = {
            "head": git_meta.get("head"),
            "branch": git_meta.get("branch"),
            "root_commit_sha": git_meta.get("root_commit_sha"),
            "dirty_count": git_meta.get("dirty_count"),
        }
        if (git_meta or {}).get("dirty_count"):
            warnings.append("repo_has_uncommitted_changes_captured_as_snapshot")
        limitations.append("完整项目包优先包含 Git bundle 恢复历史，再叠加工作树文件快照恢复未提交现场。")
    else:
        warnings.append("non_git_project_no_git_baseline")
        limitations.append("非 Git 项目无法使用 Git 基线和历史校验；仅通过文件快照交接并明确标注限制。")
    limitations.append("完整项目包不包含被排除目录（如 .git、node_modules、runtime、dist、build）。")
    plan["acceptance_summary"] = {
        "common_checks": len((acceptance.get("common") or {}).get("checks") or []),
        "project_checks": [
            {"label": item.get("label"), "command": item.get("command")}
            for item in (acceptance.get("project_specific") or {}).get("checks") or []
        ],
    }
    return plan


def preview_portable_package(
    db_path,
    *,
    project_id: str | None,
    source: str | None,
    session_ids,
    scope: str = "context",
    context_mode: str = "standard",
    max_tokens=None,
    repo: str | Path | None = None,
    protected_files=None,
    check_commands=None,
    frozen_tests=None,
    business_rules=None,
    forbidden_methods=None,
    redaction_mode: str = "redacted",
) -> dict:
    db_path = Path(db_path)
    project, source, sessions = _normalize_source_scope(
        db_path, project_id=project_id, source=source, session_ids=session_ids
    )
    scope = _validate_scope(scope)
    redaction_mode = _validate_redaction_mode(redaction_mode)
    try:
        mode = sw._validate_context_mode(context_mode)
        budget = sw._validate_max_tokens(max_tokens)
    except sw.SwitchError as exc:
        raise PortableError(exc.code, exc.message, exc.detail) from exc
    repo_value = repo or project.get("root_path")
    repo_path = Path(str(repo_value)).expanduser() if repo_value else None
    probe = sw._git_probe(repo_value)
    git_meta = _git_repository_metadata(repo_path, probe) if repo_path and repo_path.is_dir() else {"is_git": False}
    stack = detect_tech_stack(repo_path) if repo_path and repo_path.is_dir() else {
        "schema_version": PORTABLE_TECH_STACK_SCHEMA,
        "primary_type": "generic",
        "primary_label": _STACK_LABELS["generic"],
        "matched": False,
        "types": [],
        "languages": [],
        "manifests": [],
        "suggested_commands": [],
        "limitations": ["项目目录缺失，无法检测技术栈。"],
    }
    acceptance = build_acceptance_config(
        repo_path if repo_path and repo_path.is_dir() else Path("."),
        stack,
        protected_files=protected_files,
        check_commands=check_commands,
        frozen_tests=frozen_tests,
        business_rules=business_rules,
        forbidden_methods=forbidden_methods,
    ) if repo_path and repo_path.is_dir() else {
        "schema_version": PORTABLE_ACCEPTANCE_SCHEMA,
        "common": {"checks": [], "protected_files": [], "dependency_files": []},
        "project_specific": {"checks": [], "frozen_tests": [], "business_rules": [], "forbidden_methods": []},
    }
    plan = _scope_plan(
        scope,
        project=project,
        repo=repo_path,
        git_meta=git_meta,
        stack=stack,
        acceptance=acceptance,
    )
    messages = []
    for session in sessions:
        detail = ud.get_messages(db_path, session["id"], include_tool_calls=False)
        messages.extend(detail.get("messages") or [])
    bundle = dm.build_context_bundle(
        db_path,
        mode=mode,
        project_id=project["id"],
        session_ids=[s["id"] for s in sessions],
        max_tokens=budget,
    )
    memory = sw._memory_snapshot(db_path, project["id"], sessions)
    warnings = list(plan["warnings"])
    if not (repo_path and repo_path.is_dir()):
        warnings.append("project_root_missing")
    preview_scan = rel.scan_structure(
        {
            "sessions": [sw._session_summary(s) for s in sessions],
            "messages": messages,
            "memory": memory,
            "context_text": bundle.get("text") or "",
        },
        path="preview",
    )
    redaction = rel.build_redaction_report(
        redaction_mode,
        applied=redaction_mode == "redacted",
        counts=preview_scan["counts"],
        findings=preview_scan["findings"],
        note=(
            "预览只读扫描敏感信息；生成时默认导出脱敏副本，本地原始记录保持不变。"
            if redaction_mode == "redacted"
            else "预览只读扫描敏感信息；原始模式不会改写导出内容，请仅在可信设备间传递。"
        ),
    )
    return {
        "schema_version": PORTABLE_PREVIEW_SCHEMA,
        "scope": scope,
        "scope_label": SCOPE_LABELS[scope],
        "scope_description": SCOPE_DESCRIPTIONS[scope],
        "project": {
            "id": project["id"],
            "name": project["name"],
            "root_path": project.get("root_path"),
        },
        "source": source,
        "source_label": sw.TOOL_LABELS[source],
        "sessions": [sw._session_summary(s) for s in sessions],
        "totals": {
            "sessions": len(sessions),
            "messages": len(messages),
            "sources": {source: len(sessions)},
        },
        "memory": {"counts": memory["counts"]},
        "context": sw._context_preview(bundle),
        "redaction": redaction,
        "tech_stack": stack,
        "git": git_meta,
        "plan": plan,
        "acceptance": acceptance,
        "warnings": list(dict.fromkeys(warnings)),
        "limitations": list(
            dict.fromkeys(
                list(plan.get("limitations") or [])
                + ["预览只读取统一数据库与项目目录，不创建交接包、不执行项目命令。"]
            )
        ),
    }


def _memory_documents_portable(memory: dict, project: dict, captured_at: str) -> dict:
    docs = sw._build_memory_documents(memory, project, captured_at)
    return {
        "task": docs["task"],
        "requirements": {
            "schema_version": "agenttransfer.portable.requirements.v1",
            "source": "unified_dev_memory",
            "captured_at": captured_at,
            "requirements": memory["requirements"],
            "conflicts": memory["conflicts"],
            "counts": memory["counts"],
        },
        "decisions": {
            "schema_version": "agenttransfer.portable.decisions.v1",
            "source": "unified_dev_memory",
            "captured_at": captured_at,
            "decisions": memory["decisions"],
            "counts": memory["counts"],
        },
        "evidence": docs["evidence"],
    }


def _handoff_materials_text(
    *,
    package_id: str,
    scope: str,
    project: dict,
    stack: dict,
    git_meta: dict,
    snapshot: dict,
    sessions: list[dict],
    context: dict,
    memory: dict,
    acceptance: dict,
    warnings: list[str],
    limitations: list[str],
    created_at: str,
    redaction: dict | None = None,
) -> str:
    redaction = redaction or {}
    redaction_line = (
        "- 敏感信息处理：已脱敏副本（"
        + str(redaction.get("findings_count") or 0)
        + " 处）；本地原始记录保持不变。"
        if redaction.get("applied")
        else "- 敏感信息处理：未脱敏原始副本；请仅在可信设备间传递。"
    )
    lines = [
        "# AgentTransfer 通用交接包说明",
        "",
        f"- 交接包 ID：`{package_id}`",
        f"- 生成时间：{created_at}",
        f"- 打包范围：{SCOPE_LABELS[scope]}（`{scope}`）",
        f"- 项目：{project.get('name')}（`{project.get('id')}`）",
        f"- 技术栈：{stack.get('primary_label')}（{', '.join(stack.get('languages') or []) or '未识别'}）",
        f"- 来源工具：{sw.TOOL_LABELS.get(project.get('_source') or '', '')}",
        f"- 选中会话：{len(sessions)} 个",
        redaction_line,
        f"- 上下文模式：{context.get('mode_label') or context.get('mode')}；Token 估算："
        f"{(context.get('stats') or {}).get('estimated_tokens')}（{dm.TOKEN_ESTIMATE_METHOD}，非精确 tokenizer）",
        f"- 开发记忆：需求/约束/未决 {memory['counts']['requirements']} 条，决策 {memory['counts']['decisions']} 条，"
        f"任务草稿 {memory['counts']['tasks']} 条，冲突 {memory['counts']['conflicts']} 条",
        "",
        "## 代码现场与恢复方式",
        "",
    ]
    if git_meta.get("is_git"):
        lines.append(f"- Git 基线 HEAD：`{git_meta.get('head')}`（分支 `{git_meta.get('branch')}`）")
        lines.append(f"- 未提交变更数量：{git_meta.get('dirty_count')}")
    else:
        lines.append("- Git：非 Git 项目，无法使用 Git 基线和历史校验。")
    if scope == "context":
        lines.append("- 范围：仅上下文、开发记忆与材料；不含源码或文件快照。接收方需已有项目。")
    elif scope == "incremental":
        lines.append("- 范围：上下文 + Git 暂存/未暂存补丁及未跟踪文件；接收方需拥有相同仓库与基线提交。")
        lines.append("- 恢复：在隔离 Git 工作树中应用基线并逐层复核，不修改接收方原工作区。")
    else:
        lines.append(
            f"- 范围：上下文 + 完整工作树文件快照（{snapshot.get('file_count', 0)} 个文件，"
            f"{snapshot.get('total_bytes', 0)} 字节）。"
        )
        bundle = snapshot.get("git_bundle") or {}
        if bundle.get("present"):
            lines.append("- Git bundle：已包含，可在无原仓库的接收方恢复提交历史并叠加工作树快照。")
        elif git_meta.get("is_git"):
            lines.append("- Git bundle：未包含，仅能恢复文件快照，无法恢复 Git 历史。")
        else:
            lines.append("- 文件快照：非 Git 项目，恢复为普通目录，不创建 Git 历史。")
    lines += [
        "",
        "## 通用验收配置摘要",
        "",
        f"- 通用检查：{len((acceptance.get('common') or {}).get('checks') or [])} 项（完整性、Git 身份、修改范围、受保护文件、依赖文件、环境工具、恢复结果）",
        f"- 项目特定检查：{len((acceptance.get('project_specific') or {}).get('checks') or [])} 项",
    ]
    for item in (acceptance.get("project_specific") or {}).get("checks") or []:
        lines.append(f"  - {item.get('label')}：`{item.get('command')}`（{item.get('origin')}，默认不自动运行）")
    protected = (acceptance.get("common") or {}).get("protected_files") or []
    if protected:
        lines.append("- 受保护文件：" + ", ".join(item["path"] for item in protected))
    else:
        lines.append("- 受保护文件：未配置")
    lines += [
        "",
        "## 限制与提醒",
        "",
    ]
    for item in limitations:
        lines.append(f"- {item}")
    for item in warnings:
        lines.append(f"- 警告：`{item}`")
    lines += [
        "- 导入预览不会执行包内代码或命令；恢复后的项目检查命令需用户显式勾选运行。",
        "- 未执行、缺依赖或超时的检查不会显示为通过。",
        "",
    ]
    return "\n".join(lines)


def _context_materials_text(
    *,
    package_id: str,
    scope: str,
    context_bundle: dict,
    project: dict,
    redaction: dict | None = None,
) -> str:
    redaction = redaction or {}
    redaction_line = (
        f"- 敏感信息处理：已脱敏副本（{redaction.get('findings_count') or 0} 处）；本地原始记录保持不变"
        if redaction.get("applied")
        else "- 敏感信息处理：未脱敏原始副本；请仅在可信设备间传递"
    )
    return "\n".join(
        [
            "# AgentTransfer 交接上下文材料",
            "",
            f"- 交接包：`{package_id}`",
            f"- 范围：{SCOPE_LABELS[scope]}",
            f"- 项目：{project.get('name')}",
            f"- 上下文模式：{context_bundle.get('mode_label')}",
            f"- Token 估算：{(context_bundle.get('stats') or {}).get('estimated_tokens')}（{dm.TOKEN_ESTIMATE_METHOD}）",
            redaction_line,
            "",
            "---",
            "",
            context_bundle.get("text") or "",
            "",
        ]
    )


def create_portable_package(
    db_path,
    *,
    project_id: str | None,
    source: str | None,
    session_ids,
    scope: str = "context",
    context_mode: str = "standard",
    max_tokens=None,
    repo: str | Path | None = None,
    runtime: str | Path | None = None,
    out_path: str | Path | None = None,
    package_name: str | None = None,
    protected_files=None,
    check_commands=None,
    frozen_tests=None,
    business_rules=None,
    forbidden_methods=None,
    redaction_mode: str = "redacted",
) -> dict:
    db_path = Path(db_path)
    project, source, sessions = _normalize_source_scope(
        db_path, project_id=project_id, source=source, session_ids=session_ids
    )
    scope = _validate_scope(scope)
    redaction_mode = _validate_redaction_mode(redaction_mode)
    redacted_mode = redaction_mode == "redacted"
    try:
        mode = sw._validate_context_mode(context_mode)
        budget = sw._validate_max_tokens(max_tokens)
    except sw.SwitchError as exc:
        raise PortableError(exc.code, exc.message, exc.detail) from exc
    repo_value = repo or project.get("root_path")
    repo_path = Path(str(repo_value)).expanduser() if repo_value else None
    probe = sw._git_probe(repo_value)
    git_meta = _git_repository_metadata(repo_path, probe) if repo_path and repo_path.is_dir() else {
        "is_git": False,
        "head": None,
        "branch": None,
        "root_commit_sha": None,
        "remote": None,
        "dirty_count": None,
    }
    if repo_path is None or not repo_path.is_dir():
        raise PortableError(
            "project_root_missing",
            "项目目录不存在，无法读取仓库与代码现场。",
            {"project": project.get("name"), "repo": str(repo_path) if repo_path else None},
        )
    stack = detect_tech_stack(repo_path)
    acceptance = build_acceptance_config(
        repo_path,
        stack,
        protected_files=protected_files,
        check_commands=check_commands,
        frozen_tests=frozen_tests,
        business_rules=business_rules,
        forbidden_methods=forbidden_methods,
    )
    # Validate scope before creating any output directory.
    _scope_plan(scope, project=project, repo=repo_path, git_meta=git_meta, stack=stack, acceptance=acceptance)

    package_id = "pkg_" + uuid.uuid4().hex[:10]
    created_at = now_iso()
    runtime_root = Path(runtime).expanduser() if runtime else pp.dj.default_runtime()
    packages_dir = runtime_root / "packages"
    packages_dir.mkdir(parents=True, exist_ok=True)
    work_dir = packages_dir / f".work-{package_id}"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=False)
    warnings: list[str] = []
    limitations: list[str] = []
    redaction_findings: list = []
    redaction_counts: dict = {}
    snapshot_counts = None
    snapshot_findings = None

    def _merge_findings(findings, counts):
        for finding in findings or []:
            if len(redaction_findings) < rel.MAX_FINDINGS:
                redaction_findings.append(finding)
        for key, val in (counts or {}).items():
            redaction_counts[key] = redaction_counts.get(key, 0) + int(val or 0)

    try:
        # 1. embedded valid Agent Passport built from unified sessions + memory
        context_bundle = dm.build_context_bundle(
            db_path,
            mode=mode,
            project_id=project["id"],
            session_ids=[s["id"] for s in sessions],
            max_tokens=budget,
        )
        memory = sw._memory_snapshot(db_path, project["id"], sessions)
        pack_sessions = sessions
        if redacted_mode:
            context_bundle, findings, counts, _ctx_red = _redact_context_bundle(context_bundle)
            _merge_findings(findings, counts)
            memory_red = rel.redact_structure(memory, path="memory")
            memory = memory_red["value"]
            _merge_findings(memory_red["findings"], memory_red["counts"])
            sessions_red = rel.redact_structure(sessions, path="sessions")
            pack_sessions = sessions_red["value"]
            _merge_findings(sessions_red["findings"], sessions_red["counts"])
        passport_dir = work_dir / "passport"
        try:
            passport_info = sw._build_unified_passport(
                db_path,
                passport_dir,
                project=project,
                source=source,
                sessions=pack_sessions,
                memory=memory,
                context_bundle=context_bundle,
                captured_at=created_at,
                repo_path=repo_path if git_meta.get("is_git") else None,
                text_transform=rel.redact_text_only if redacted_mode else None,
            )
        except sw.SwitchError as exc:
            raise PortableError(exc.code, exc.message, exc.detail) from exc
        except Exception as exc:  # noqa: BLE001
            raise PortableError(
                "passport_build_failed",
                "无法从统一数据构建交接包内嵌的 Agent Passport。",
                {"error": type(exc).__name__, "message": str(exc)},
            ) from exc

        # 2. sessions + messages + memory documents
        messages_rows = []
        total_messages = 0
        for session in sessions:
            detail = ud.get_messages(db_path, session["id"], include_tool_calls=False)
            messages = detail.get("messages") or []
            total_messages += len(messages)
            for message in messages:
                content = str(message.get("content") or "")
                if not content.strip():
                    continue
                if redacted_mode:
                    rr = rel.redact_text(
                        content,
                        path=f"messages[{session['id']}][{message.get('seq') or len(messages_rows) + 1}]",
                    )
                    content = rr["text"]
                    _merge_findings(rr["findings"], rr["counts"])
                messages_rows.append(
                    {
                        "session_id": session["id"],
                        "source": source,
                        "message_id": message.get("id"),
                        "role": message.get("role"),
                        "timestamp": message.get("timestamp") or message.get("created_at"),
                        "content": content,
                    }
                )
        _write_json(
            work_dir / "session" / "sessions.json",
            {
                "schema_version": "agenttransfer.portable.sessions.v1",
                "project_id": project["id"],
                "source": source,
                "sessions": [sw._session_summary(s) for s in pack_sessions],
                "message_count": total_messages,
            },
        )
        messages_path = work_dir / "session" / "messages.jsonl"
        messages_path.parent.mkdir(parents=True, exist_ok=True)
        messages_path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in messages_rows),
            encoding="utf-8",
            newline="\n",
        )
        memory_docs = _memory_documents_portable(memory, project, created_at)
        _write_json(work_dir / "memory" / "task.json", memory_docs["task"])
        _write_json(work_dir / "memory" / "requirements.json", memory_docs["requirements"])
        _write_json(work_dir / "memory" / "decisions.json", memory_docs["decisions"])
        _write_json(work_dir / "memory" / "evidence.json", memory_docs["evidence"])

        # 3. project-specific scope payload
        git_layers = _git_layers_from_passport(passport_dir) if git_meta.get("is_git") else {
            "baseline": None,
            "layers": {},
            "expected_changes": [],
            "files": [],
        }
        snapshot: dict = {
            "schema_version": "agenttransfer.portable.snapshot.v1",
            "kind": "none",
            "file_count": 0,
            "total_bytes": 0,
            "files": [],
            "directories": [],
            "excluded": [],
            "limit_excluded": 0,
            "deleted_from_head": [],
            "expected_changes": [],
            "git_bundle": {"present": False, "path": None, "reason": "scope_without_files_snapshot"},
            "captured_at": created_at,
        }
        if scope == "incremental":
            snapshot.update(
                {
                    "kind": "git_snapshot",
                    "expected_changes": git_layers["expected_changes"],
                    "git_layers": git_layers["layers"],
                    "baseline": git_layers["baseline"],
                }
            )
            if git_meta.get("dirty_count"):
                warnings.append("repo_has_uncommitted_changes_captured_as_snapshot")
            limitations.append("增量包要求接收方已拥有相同 Git 仓库历史与基线提交；不会补齐缺失提交。")
        elif scope == "full_project":
            files_dir = work_dir / "project" / "files"
            scan = _scan_snapshot_files(repo_path, copy_to=files_dir)
            snapshot_counts, snapshot_findings = _scan_snapshot_secrets(files_dir, scan["files"])
            snapshot.update(
                {
                    "kind": "file_snapshot",
                    "file_count": scan["file_count"],
                    "total_bytes": scan["total_bytes"],
                    "files": scan["files"],
                    "directories": scan["directories"],
                    "excluded": scan["excluded"],
                    "limit_excluded": scan["limit_excluded"],
                    "expected_changes": git_layers["expected_changes"],
                }
            )
            if scan["limit_excluded"]:
                warnings.append("project_snapshot_limit_excluded_files")
                limitations.append(f"{scan['limit_excluded']} 个文件因限制未进入快照。")
            if git_meta.get("is_git"):
                snapshot["deleted_from_head"] = _deleted_tracked_files(
                    repo_path, {item["path"] for item in scan["files"]}
                )
                bundle_path = work_dir / "project" / "git.bundle"
                bundle = _capture_git_bundle(repo_path, bundle_path, meta=git_meta)
                snapshot["git_bundle"] = bundle
                if bundle.get("present"):
                    snapshot["kind"] = "git_bundle_plus_file_snapshot"
                else:
                    warnings.append("git_bundle_unavailable")
                    limitations.append("Git 历史未能打包，恢复时仅能还原工作树文件快照。")
                if git_meta.get("dirty_count"):
                    warnings.append("repo_has_uncommitted_changes_captured_as_snapshot")
                limitations.append("完整项目包优先使用 Git bundle 恢复历史，再叠加工作树文件快照恢复未提交现场；不重建暂存区区分。")
            else:
                warnings.append("non_git_project_no_git_baseline")
                limitations.append("非 Git 项目无法使用 Git 基线和历史校验；仅通过文件快照交接。")
            limitations.append("完整项目文件快照不包含被排除目录（如 .git、node_modules、runtime、dist、build）。")
        else:
            limitations.append("上下文包不包含代码或文件快照，接收方必须已有项目源码。")
        redaction_total = sum(redaction_counts.values())
        snapshot_total = sum((snapshot_counts or {}).values())
        if redacted_mode:
            if redaction_total:
                warnings.append("sensitive_information_redacted")
                limitations.append(
                    f"已在导出副本中脱敏 {redaction_total} 处疑似敏感信息；本地原始记录保持不变。"
                )
        else:
            warnings.append("redaction_disabled_raw_copy")
            limitations.append("本次交接包为未脱敏原始副本；请仅在可信设备间传递。")
        if snapshot_total:
            warnings.append("secrets_detected_in_project_snapshot")
            limitations.append(
                f"完整项目文件快照不改写源码，检测到 {snapshot_total} 处疑似敏感信息（仅记录规则与路径，不含原文）；传递前请人工检查。"
            )
        redaction_report = rel.build_redaction_report(
            redaction_mode,
            applied=redacted_mode,
            counts=redaction_counts,
            findings=redaction_findings,
            snapshot_counts=snapshot_counts,
            snapshot_findings=snapshot_findings,
        )
        _write_json(work_dir / "project" / "snapshot.json", snapshot)

        # 4. materials + project metadata/handoff/acceptance
        materials_handoff = _handoff_materials_text(
            package_id=package_id,
            scope=scope,
            project={**project, "_source": source},
            stack=stack,
            git_meta=git_meta,
            snapshot=snapshot,
            sessions=pack_sessions,
            context=sw._context_preview(context_bundle),
            memory=memory,
            acceptance=acceptance,
            warnings=list(dict.fromkeys(warnings)),
            limitations=list(dict.fromkeys(limitations)),
            created_at=created_at,
            redaction=redaction_report,
        )
        _write_text(work_dir / "materials" / "HANDOFF.md", materials_handoff)
        context_text = _context_materials_text(
            package_id=package_id,
            scope=scope,
            context_bundle=context_bundle,
            project=project,
            redaction=redaction_report,
        )
        _write_text(work_dir / "materials" / "CONTEXT.md", context_text)
        _write_json(work_dir / "project" / "acceptance.json", acceptance)
        project_identity = {
            "id": project["id"],
            "name": project["name"],
            "root_path": project.get("root_path"),
            "git_root": project.get("git_root"),
            "identity_kind": project.get("identity_kind"),
        }
        metadata = {
            "schema_version": "agenttransfer.portable.metadata.v1",
            "package_id": package_id,
            "created_at": created_at,
            "scope": scope,
            "project": project_identity,
            "source": {
                "kind": source,
                "label": sw.TOOL_LABELS[source],
                "session_ids": [s["id"] for s in sessions],
            },
            "tech_stack": stack,
            "git": git_meta,
            "snapshot": {
                "kind": snapshot["kind"],
                "file_count": snapshot["file_count"],
                "total_bytes": snapshot["total_bytes"],
                "git_bundle": snapshot["git_bundle"],
                "expected_changes": snapshot["expected_changes"],
            },
            "memory_counts": memory["counts"],
            "context_stats": context_bundle.get("stats"),
            "source_message_count": total_messages,
            "skipped_empty_messages": total_messages - len(messages_rows),
            "redaction": {
                "mode": redaction_report["mode"],
                "applied": redaction_report["applied"],
                "findings_count": redaction_report["findings_count"],
                "counts": redaction_report["counts"],
            },
        }
        _write_json(work_dir / "project" / "metadata.json", metadata)
        _write_json(work_dir / "project" / "redaction.json", redaction_report)
        handoff_doc = {
            "schema_version": "agenttransfer.portable.handoff.v1",
            "package_id": package_id,
            "created_at": created_at,
            "scope": scope,
            "project": project_identity,
            "restore": {
                "context": "需要接收方已有项目目录；恢复只提供上下文与材料。",
                "incremental": "需要接收方已有相同 Git 仓库；在隔离工作树恢复基线并应用快照补丁。",
                "full_project": "恢复文件快照到新的空目录；Git 项目优先用 Git bundle 恢复历史。",
            },
            "limitations": list(dict.fromkeys(limitations + (stack.get("limitations") or []))),
            "redaction": redaction_report,
        }
        _write_json(work_dir / "project" / "handoff.json", handoff_doc)
        manifest = {
            "schema_version": PORTABLE_SCHEMA_VERSION,
            "package_id": package_id,
            "created_at": created_at,
            "scope": scope,
            "project": project_identity,
            "source": {
                "kind": source,
                "label": sw.TOOL_LABELS[source],
                "session_ids": [s["id"] for s in sessions],
            },
            "tech_stack": {
                "primary_type": stack.get("primary_type"),
                "primary_label": stack.get("primary_label"),
                "languages": stack.get("languages") or [],
                "manifests": stack.get("manifests") or [],
                "matched": stack.get("matched"),
            },
            "git": git_meta,
            "passport": {
                "passport_id": (passport_info.get("manifest") or {}).get("passport_id"),
                "embedded_path": "passport",
                "turn_count": passport_info.get("turn_count"),
                "conversation_fidelity": passport_info.get("conversation_fidelity"),
            },
            "contents": {
                "sessions": len(sessions),
                "messages": total_messages,
                "memory": memory["counts"],
                "snapshot_files": snapshot["file_count"],
                "snapshot_bytes": snapshot["total_bytes"],
                "git_bundle": bool((snapshot.get("git_bundle") or {}).get("present")),
            },
            "context": {
                "mode": mode,
                "mode_label": context_bundle.get("mode_label"),
                "stats": context_bundle.get("stats"),
                "estimation": context_bundle.get("estimation"),
                "truncated": context_bundle.get("truncated"),
                "text_chars": len(context_bundle.get("text") or ""),
            },
            "acceptance": {
                "schema_version": acceptance["schema_version"],
                "common_checks": len((acceptance.get("common") or {}).get("checks") or []),
                "project_checks": len((acceptance.get("project_specific") or {}).get("checks") or []),
            },
            "redaction": {
                "schema_version": redaction_report["schema_version"],
                "mode": redaction_report["mode"],
                "applied": redaction_report["applied"],
                "findings_count": redaction_report["findings_count"],
                "counts": redaction_report["counts"],
                "snapshot_findings_count": redaction_report["snapshot"]["findings_count"],
                "local_raw_preserved": True,
            },
            "warnings": list(dict.fromkeys(warnings)),
            "limitations": list(dict.fromkeys(limitations + (stack.get("limitations") or []))),
        }
        _write_json(work_dir / "manifest.json", manifest)
        checksums = {
            "schema_version": "agenttransfer.portable.checksums.v1",
            "algorithm": "sha256",
            "generated_at": created_at,
            "files": _portable_dir_checksums(work_dir),
        }
        _write_json(work_dir / "checksums.json", checksums)

        # 5. output path + atomic zip build
        safe_project = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "-", project["name"]).strip("-") or "project"
        if out_path:
            target = Path(str(out_path)).expanduser()
            if target.exists() and target.is_dir():
                target = target / f"{safe_project}_{scope}_{package_id}{PACKAGE_EXTENSION}"
            elif target.suffix.lower() != PACKAGE_EXTENSION:
                target = target.with_suffix(PACKAGE_EXTENSION)
        else:
            default_name = package_name or f"{safe_project}_{scope}_{package_id}"
            safe_name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "-", default_name).strip("-") or package_id
            if not safe_name.lower().endswith(PACKAGE_EXTENSION):
                safe_name += PACKAGE_EXTENSION
            target = packages_dir / safe_name
        if target.exists():
            raise PortableError("output_exists", "目标交接包文件已存在，未覆盖。", {"path": str(target)})
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_zip = target.parent / f".{target.name}.{uuid.uuid4().hex[:6]}.tmp"
        with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(work_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                rel_name = file_path.relative_to(work_dir).as_posix()
                zf.write(file_path, rel_name)
        os.replace(temp_zip, target)
        package_bytes = target.stat().st_size
        package_sha = _sha256_file(target)
        package_id_for_check = package_id
        inspect_report = inspect_portable_package(target)
        if inspect_report.get("package_id") != package_id_for_check:
            raise PortableError("package_verify_failed", "生成后的交接包回读校验失败。", {"path": str(target)})
        return {
            "schema_version": PORTABLE_SCHEMA_VERSION,
            "package_id": package_id,
            "package_path": str(target.resolve()),
            "package_name": target.name,
            "package_bytes": package_bytes,
            "package_sha256": package_sha,
            "created_at": created_at,
            "scope": scope,
            "scope_label": SCOPE_LABELS[scope],
            "project": project_identity,
            "source": source,
            "source_label": sw.TOOL_LABELS[source],
            "sessions": [sw._session_summary(s) for s in pack_sessions],
            "session_ids": [s["id"] for s in sessions],
            "totals": {
                "sessions": len(sessions),
                "messages": total_messages,
                "snapshot_files": snapshot["file_count"],
                "snapshot_bytes": snapshot["total_bytes"],
                "files_in_package": inspect_report["integrity"]["verified_files"],
            },
            "memory": {"counts": memory["counts"]},
            "context": sw._context_preview(context_bundle),
            "tech_stack": stack,
            "git": git_meta,
            "snapshot": {
                "kind": snapshot["kind"],
                "file_count": snapshot["file_count"],
                "total_bytes": snapshot["total_bytes"],
                "excluded_count": len(snapshot["excluded"]),
                "limit_excluded": snapshot["limit_excluded"],
                "deleted_from_head": snapshot["deleted_from_head"],
                "expected_changes": snapshot["expected_changes"],
                "git_bundle": snapshot["git_bundle"],
            },
            "acceptance_config": acceptance,
            "redaction": redaction_report,
            "integrity": inspect_report["integrity"],
            "passport": inspect_report["passport"],
            "inspect": inspect_report,
            "warnings": list(dict.fromkeys(warnings)),
            "limitations": list(dict.fromkeys(limitations + (stack.get("limitations") or []))),
        }
    finally:
        try:
            _force_rmtree(work_dir)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# upload / restore
# ---------------------------------------------------------------------------
def save_uploaded_package(
    raw: bytes,
    filename: str | None,
    *,
    runtime: str | Path,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> dict:
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise PortableError("empty_upload", "上传的交接包内容为空。", {})
    if len(raw) > max_bytes:
        raise PortableError(
            "package_too_large", "上传的交接包超过大小限制。", {"bytes": len(raw), "limit": max_bytes}
        )
    original = str(filename or "").strip() or "upload.agentpassport"
    base = Path(original.replace("\\", "/")).name
    safe = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "-", base).strip("-.") or "upload.agentpassport"
    if not safe.lower().endswith((".agentpassport", ".zip")):
        safe += PACKAGE_EXTENSION
    raw_bytes = bytes(raw)
    raw_sha = _sha256_bytes(raw_bytes)
    runtime_path = Path(runtime).expanduser()
    imports_dir = runtime_path / "imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    # Duplicate upload protection: reuse an intact previously uploaded copy.
    existing = rel.find_uploaded_package(runtime_path, raw_sha)
    if existing:
        existing_path = Path(str(existing.get("staged_path") or ""))
        try:
            if existing_path.is_file() and _sha256_bytes(existing_path.read_bytes()) == raw_sha:
                report = inspect_portable_package(existing_path)
                package_id = report.get("package_id")
                duplicate = rel.record_package_event(
                    runtime_path,
                    package_sha256=raw_sha,
                    package_id=package_id,
                    event="upload",
                    path=str(existing_path.resolve()),
                    filename=base,
                    staged_path=str(existing_path.resolve()),
                )
                report["package_sha256"] = raw_sha
                report["duplicate_import"] = duplicate
                report["staged_path"] = str(existing_path.resolve())
                report["upload"] = {
                    "filename": base,
                    "bytes": len(raw_bytes),
                    "saved_path": str(existing_path.resolve()),
                    "duplicate": True,
                    "reused": True,
                }
                return report
        except Exception:
            # Existing copy failed verification; fall through and save a new copy.
            pass
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = imports_dir / f"{stamp}_{uuid.uuid4().hex[:8]}_{safe}"
    target.write_bytes(raw_bytes)
    try:
        report = inspect_portable_package(target)
        package_id = report.get("package_id")
        report["package_sha256"] = raw_sha
        report["duplicate_import"] = rel.record_package_event(
            runtime_path,
            package_sha256=raw_sha,
            package_id=package_id,
            event="upload",
            path=str(target.resolve()),
            filename=base,
            staged_path=str(target.resolve()),
        )
    except Exception:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    report["staged_path"] = str(target.resolve())
    report["upload"] = {
        "filename": base,
        "bytes": len(raw_bytes),
        "saved_path": str(target.resolve()),
        "duplicate": False,
        "reused": False,
    }
    return report


def _restore_incremental_worktree(
    extracted_root: Path,
    repo_path: Path,
    workspace_root: Path,
    *,
    package_id: str,
    git_meta: dict,
    snapshot: dict,
    restore_dir: Path,
) -> dict:
    """Restore Git snapshot layers into an isolated worktree without touching repo."""
    probe = sw._git_probe(repo_path)
    if not probe.get("is_git"):
        raise PortableError("not_git_repo", "目标目录不是 Git 工作区。", {"repo": str(repo_path)})
    repo_meta = _git_repository_metadata(repo_path, probe)
    source_root = git_meta.get("root_commit_sha")
    if source_root and repo_meta.get("root_commit_sha") and source_root != repo_meta.get("root_commit_sha"):
        raise PortableError(
            "repository_mismatch",
            "目标仓库与交接包的源仓库身份不匹配。",
            {"source_root": source_root, "target_root": repo_meta.get("root_commit_sha")},
        )
    baseline_sha = (
        (snapshot.get("baseline") or {}).get("sha")
        or git_meta.get("head")
        or (snapshot.get("git_layers") or {}).get("baseline")
    )
    if not baseline_sha:
        raise PortableError("runtime_git_missing", "交接包缺少 Git 基线提交。", {})
    exists_cp = _git_run(repo_path, "cat-file", "-e", f"{baseline_sha}^{{commit}}")
    if exists_cp.returncode != 0:
        raise PortableError(
            "baseline_missing",
            "目标仓库缺少交接包的基线提交，无法增量恢复。",
            {"baseline": baseline_sha, "repo": str(repo_path)},
        )
    try:
        workspace_root.resolve().relative_to(repo_path.resolve())
        raise PortableError(
            "workspace_root_inside_repo",
            "隔离工作区不能位于原仓库内部。",
            {"workspace_root": str(workspace_root)},
        )
    except ValueError:
        pass
    if workspace_root.resolve() == repo_path.resolve():
        raise PortableError(
            "workspace_root_inside_repo",
            "隔离工作区不能使用原仓库目录。",
            {"workspace_root": str(workspace_root)},
        )
    workspace_root.mkdir(parents=True, exist_ok=True)
    parent = workspace_root / f"portable-{package_id}"
    if parent.exists():
        raise PortableError(
            "workspace_exists",
            "该交接包在此工作区根目录下已恢复过；请更换目标目录或先人工处理旧目录。",
            {"target": str(parent)},
        )
    parent.mkdir(parents=False, exist_ok=False)
    worktree = parent / "worktree"
    created_worktree = False
    try:
        add_cp = _git_run(repo_path, "worktree", "add", "--detach", str(worktree), baseline_sha)
        if add_cp.returncode != 0:
            raise PortableError(
                "worktree_create_failed",
                "无法创建隔离 Git 工作树。",
                {"error": (add_cp.stderr or add_cp.stdout or "").strip()[:500]},
            )
        created_worktree = True
        passport_git = extracted_root / "passport" / "runtime" / "git"
        baseline_doc = _read_json(passport_git / "baseline.json", label="runtime/git/baseline.json")
        layers = baseline_doc.get("layers") or {}
        apply_dir = restore_dir / "apply"
        apply_dir.mkdir(parents=True, exist_ok=True)
        steps: list[dict] = []
        for layer_name, flags in (("staged", ["--index"]), ("unstaged", [])):
            patch_path = passport_git / f"{layer_name}.patch"
            patch_data = patch_path.read_bytes() if patch_path.is_file() else b""
            if patch_data:
                tmp_patch = apply_dir / f"{layer_name}.patch"
                tmp_patch.write_bytes(patch_data)
                cp = _git_run(
                    worktree,
                    "apply",
                    *flags,
                    "--binary",
                    "--whitespace=nowarn",
                    str(tmp_patch),
                )
                if cp.returncode != 0:
                    raise PortableError(
                        "git_apply_failed",
                        f"应用 Git {layer_name} 补丁失败。",
                        {"layer": layer_name, "error": (cp.stderr or cp.stdout or "").strip()[:500]},
                    )
            steps.append(
                {
                    "layer": layer_name,
                    "command": f"git apply {' '.join(flags)} --binary <{layer_name}.patch>".replace("  ", " "),
                    "result": "pass",
                    "patch_sha256": _sha256_bytes(patch_data),
                    "bytes": len(patch_data),
                }
            )
        untracked = (layers.get("untracked") or {}).get("selected") or []
        written: list[dict] = []
        for row in untracked:
            rel = row.get("path")
            stored = row.get("stored_path") or f"untracked/{rel}"
            if not _safe_rel_path(str(rel or "")) or not _safe_rel_path(str(stored or "")):
                raise PortableError("invalid_package_path", "未跟踪文件路径不安全。", {"path": rel})
            source = passport_git / stored
            if not source.is_file():
                raise PortableError(
                    "runtime_git_missing", "交接包缺少未跟踪文件快照。", {"path": rel}
                )
            data = source.read_bytes()
            expected = str(row.get("sha256") or "")
            if expected and expected not in (
                "sha256:" + _sha256_bytes(data),
                _sha256_bytes(data),
            ):
                raise PortableError("snapshot_hash_mismatch", "未跟踪文件哈希不一致。", {"path": rel})
            target = worktree / rel
            if target.exists():
                raise PortableError(
                    "untracked_conflict", "隔离工作区中未跟踪文件路径已被占用。", {"path": rel}
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            written.append({"path": rel, "sha256": _sha256_bytes(data), "bytes": len(data)})
        steps.append(
            {
                "layer": "untracked",
                "command": "write captured untracked files as raw bytes",
                "result": "pass",
                "files": written,
            }
        )
        # Verify scene paths against the package snapshot declarations.
        expected_staged = sorted(
            row.get("path") for row in (layers.get("staged") or {}).get("files") or []
            if isinstance(row, dict) and row.get("path")
        )
        expected_unstaged = sorted(
            row.get("path") for row in (layers.get("unstaged") or {}).get("files") or []
            if isinstance(row, dict) and row.get("path")
        )
        expected_untracked = sorted(row.get("path") for row in untracked if row.get("path"))
        actual = _git_scene_sets(worktree)
        expected = {
            "staged": expected_staged,
            "unstaged": expected_unstaged,
            "untracked": expected_untracked,
        }
        diffs = []
        for layer_name in ("staged", "unstaged", "untracked"):
            if actual[layer_name] != expected[layer_name]:
                diffs.append(
                    {
                        "layer": layer_name,
                        "expected": expected[layer_name],
                        "actual": actual[layer_name],
                    }
                )
        if diffs:
            raise PortableError(
                "scene_mismatch",
                "Git 现场逐层复核不一致。",
                {"diffs": diffs},
            )
        report = {
            "schema_version": "agenttransfer.portable.worktree_restore.v1",
            "package_id": package_id,
            "repo": str(repo_path.resolve()),
            "workspace": str(worktree.resolve()),
            "baseline": baseline_sha,
            "root_commit_sha": repo_meta.get("root_commit_sha"),
            "steps": steps,
            "actual": actual,
            "expected": expected,
            "diffs": diffs,
        }
        _write_json(parent / "worktree-restore-report.json", report)
        return {
            "workspace": worktree.resolve(),
            "report_path": str((parent / "worktree-restore-report.json").resolve()),
            "baseline": baseline_sha,
            "current_head": baseline_sha,
            "layers": steps,
            "expected_changes": sorted(set(expected_staged) | set(expected_unstaged) | set(expected_untracked)),
            "restored_files": len(expected_staged) + len(expected_unstaged) + len(expected_untracked),
        }
    except Exception:
        if created_worktree:
            try:
                _git_run(repo_path, "worktree", "remove", "--force", str(worktree), timeout=60)
            except Exception:
                pass
        try:
            _force_rmtree(parent)
        except OSError:
            pass
        raise


def _copy_materials(extracted_root: Path, destination: Path) -> dict:
    destination.mkdir(parents=True, exist_ok=True)
    copied = []
    for name in ("HANDOFF.md", "CONTEXT.md"):
        source = extracted_root / "materials" / name
        if not source.is_file():
            continue
        target = destination / name
        shutil.copyfile(source, target)
        copied.append(
            {"name": name, "path": str(target.resolve()), "bytes": target.stat().st_size, "sha256": _sha256_file(target)}
        )
    return {
        "materials_dir": str(destination.resolve()),
        "files": copied,
        "handoff_file": str((destination / "HANDOFF.md").resolve()),
        "context_file": str((destination / "CONTEXT.md").resolve()),
    }


def _cleanup_empty_dest(dest: Path) -> None:
    try:
        if dest.is_dir() and not any(dest.iterdir()):
            dest.rmdir()
    except OSError:
        pass


def _commit_restore_staging(
    staging_dir: Path,
    final_dir: Path,
    workspace_staging: Path | None,
    workspace_target: Path | None,
    explicit_move: bool,
) -> None:
    """Atomically publish a finished restore staging directory.

    Kept as a separate module-level function so interruption tests can patch
    it to exit the process before the commit point.
    """
    staging_dir = Path(staging_dir)
    final_dir = Path(final_dir)
    if explicit_move:
        target = Path(workspace_target)
        if target.exists():
            if not target.is_dir() or any(target.iterdir()):
                raise PortableError(
                    "restore_target_exists",
                    "目标目录在恢复期间变为非空；为避免覆盖已有文件，未执行提交。",
                    {"target": str(target)},
                )
            target.rmdir()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            try:
                os.replace(str(workspace_staging), str(target))
            except OSError:
                shutil.move(str(workspace_staging), str(target))
        except Exception:
            if target.exists():
                try:
                    if target.is_dir():
                        shutil.rmtree(target, ignore_errors=True)
                    else:
                        target.unlink()
                except OSError:
                    pass
            raise
        try:
            os.replace(str(staging_dir), str(final_dir))
        except Exception:
            try:
                if workspace_staging and target.exists():
                    os.replace(str(target), str(workspace_staging))
            except OSError:
                pass
            raise
    else:
        os.replace(str(staging_dir), str(final_dir))


def restore_portable_package(
    package_path: str | Path,
    *,
    runtime: str | Path | None = None,
    repo: str | Path | None = None,
    target_dir: str | Path | None = None,
    run_project_checks: bool = False,
    timeout: float = DEFAULT_ACCEPTANCE_TIMEOUT,
    restore_root: str | Path | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Restore a verified portable package into an isolated directory/worktree."""
    verification = _verify_package(package_path)
    manifest = verification["manifest"]
    scope = manifest.get("scope")
    package_id = manifest.get("package_id")
    package_sha = verification["package_sha256"]
    runtime_root = Path(runtime).expanduser() if runtime else pp.dj.default_runtime()
    restore_id = "rs_" + uuid.uuid4().hex[:10]
    restore_dir = (
        Path(restore_root).expanduser() / restore_id
        if restore_root
        else runtime_root / "restores" / restore_id
    )
    use_staging = scope in ("context", "full_project")
    work_dir = (
        restore_dir.parent / f".staging-{restore_id}" if use_staging else restore_dir
    )
    # Pre-validation before acquiring locks or creating any directory.
    repo_path: Path | None = None
    target_dest: Path | None = None
    if scope == "context":
        if not repo:
            raise PortableError(
                "repo_required",
                "上下文包需要指定接收方已有项目目录（repo）。",
                {"scope": scope},
            )
        repo_path = Path(repo).expanduser().resolve()
        if not repo_path.is_dir():
            raise PortableError("repo_missing", "接收方项目目录不存在。", {"repo": str(repo_path)})
    elif scope == "incremental":
        if not repo:
            raise PortableError(
                "repo_required",
                "增量交接包需要指定接收方已有同仓库路径（repo）。",
                {"scope": scope},
            )
        repo_path = Path(repo).expanduser().resolve()
        if not repo_path.is_dir():
            raise PortableError("repo_missing", "接收方仓库目录不存在。", {"repo": str(repo_path)})
    elif scope == "full_project" and target_dir:
        target_dest = Path(target_dir).expanduser().resolve()
        if target_dest.exists() and not target_dest.is_dir():
            raise PortableError(
                "restore_target_not_directory",
                "目标路径已存在但不是目录。",
                {"target": str(target_dest)},
            )
        if target_dest.exists() and any(target_dest.iterdir()):
            raise PortableError(
                "restore_target_exists",
                "目标目录已存在且非空；为避免覆盖已有文件，未执行恢复。",
                {"target": str(target_dest)},
            )
    if scope == "full_project":
        destination_key = (
            f"full_project:target:{target_dest}" if target_dest else "full_project:runtime-default"
        )
    elif scope == "incremental":
        destination_key = f"incremental:repo:{repo_path}"
    else:
        destination_key = f"context:repo:{repo_path}"
    final_workspace: Path | None = None
    journal_path: Path | None = None
    started_restore = False
    committed = False
    warnings: list[str] = []
    limitations: list[str] = []
    status = "success"
    restore_info: dict = {
        "ok": False,
        "mode": "none",
        "workspace": None,
        "restored_files": 0,
        "verified_files": 0,
        "git_restored": False,
    }
    workspace: Path | None = None

    try:
        with rel.operation_lock(
            runtime_root,
            "portable-restore",
            timeout=0.0,
            metadata={"restore_id": restore_id, "package_id": package_id, "scope": scope},
        ):
            ledger_info = rel.inspect_ledger(runtime_root, package_sha, package_id)
            if ledger_info.get("identity_conflict"):
                raise PortableError(
                    "package_identity_conflict",
                    "同一交接包 ID 对应了不同内容，已拒绝恢复以保护已有接手工作。",
                    {
                        "package_id": package_id,
                        "package_sha256": package_sha,
                        "conflicting_sha256": ledger_info.get("conflicting_sha256"),
                    },
                )
            if not allow_duplicate:
                previous = rel.find_duplicate_restore(runtime_root, package_sha, destination_key)
                if previous:
                    raise PortableError(
                        "duplicate_restore",
                        "该交接包已成功恢复到相同目标；为避免覆盖已完成工作，已拒绝重复恢复。",
                        {
                            "package_id": package_id,
                            "package_sha256": package_sha,
                            "destination_key": destination_key,
                            "previous_restore": previous,
                            "allow_duplicate_hint": "如需在隔离目录重新恢复，请显式传入 allow_duplicate=true。",
                        },
                    )
            meta = {
                "package_id": package_id,
                "package_sha256": package_sha,
                "scope": scope,
                "destination_key": destination_key,
            }
            if scope == "incremental" and repo_path:
                meta["source_repo"] = str(repo_path)
            journal_path = rel.start_operation(
                runtime_root,
                "portable_restore",
                target=str(restore_dir),
                staging=str(work_dir),
                meta=meta,
            )
            started_restore = True
            work_dir.mkdir(parents=True, exist_ok=False)
            rel.update_operation(journal_path, stage="extracting")
            extracted_root = work_dir / "package"
            try:
                _extract_package(package_path, extracted_root, verification["names"])
            except Exception:
                raise
            manifest = _read_json(extracted_root / "manifest.json", label="manifest.json")
            snapshot = _read_json(extracted_root / "project" / "snapshot.json", label="project/snapshot.json")
            acceptance_config = _read_json(extracted_root / "project" / "acceptance.json", label="project/acceptance.json")
            metadata = _read_json(extracted_root / "project" / "metadata.json", label="project/metadata.json")
            project = metadata.get("project") or manifest.get("project") or {}
            git_meta = metadata.get("git") or manifest.get("git") or {}
            materials = _copy_materials(extracted_root, work_dir / "materials")
            # Phase 29: persist the embedded (already verified/sanitized) Passport so
            # the receiver can recompute its own startup context plan for the actual target.
            embedded_passport_source = extracted_root / "passport"
            restored_passport_copy = None
            if (embedded_passport_source / "manifest.json").is_file():
                try:
                    shutil.copytree(embedded_passport_source, work_dir / "passport")
                    restored_passport_copy = work_dir / "passport"
                except OSError:
                    restored_passport_copy = None
            git_result: dict = {"restored": False, "bundle_used": False, "mode": "none"}
            rel.update_operation(journal_path, stage="restoring_workspace")

            if scope == "context":
                workspace = repo_path
                if git_meta.get("is_git"):
                    probe = sw._git_probe(workspace)
                    if not probe.get("is_git"):
                        raise PortableError(
                            "not_git_repo",
                            "来源是 Git 项目，上下文包需要接收方 Git 仓库。",
                            {"repo": str(workspace)},
                        )
                    accept_meta = _git_repository_metadata(workspace, probe)
                    source_root = (git_meta or {}).get("root_commit_sha")
                    if (
                        source_root
                        and accept_meta.get("root_commit_sha")
                        and source_root != accept_meta.get("root_commit_sha")
                    ):
                        raise PortableError(
                            "repository_mismatch",
                            "接收方仓库身份与来源不一致。",
                            {"source_root": source_root, "target_root": accept_meta.get("root_commit_sha")},
                        )
                    if git_meta.get("head") and accept_meta.get("head") != git_meta.get("head"):
                        warnings.append("receiver_head_differs_from_source_baseline")
                final_workspace = workspace
                restore_info = {
                    "ok": True,
                    "mode": "context_only_existing_repo",
                    "workspace": str(workspace),
                    "restored_files": 0,
                    "verified_files": 0,
                    "git_restored": False,
                }
                git_result = {
                    "restored": False,
                    "bundle_used": False,
                    "mode": "context_only_no_code_change",
                }
                limitations.append("上下文包不修改接收方代码；只恢复材料与上下文。")
            elif scope == "incremental":
                if not repo_path:
                    raise PortableError(
                        "repo_required",
                        "增量交接包需要指定接收方已有同仓库路径（repo）。",
                        {"scope": scope},
                    )
                workspace_root = (
                    Path(target_dir).expanduser().resolve()
                    if target_dir
                    else restore_dir / "workspace"
                )
                restored_git = _restore_incremental_worktree(
                    extracted_root,
                    repo_path,
                    workspace_root,
                    package_id=str(manifest.get("package_id") or "package"),
                    git_meta=git_meta,
                    snapshot=snapshot,
                    restore_dir=restore_dir,
                )
                workspace = Path(restored_git["workspace"]).resolve()
                final_workspace = workspace
                git_result = {
                    "restored": True,
                    "bundle_used": False,
                    "mode": "isolated_git_worktree",
                    "baseline": restored_git.get("baseline"),
                    "current_head": restored_git.get("current_head"),
                    "historical_match": True,
                    "accepted_snapshot": True,
                    "layers": restored_git.get("layers") or [],
                    "diffs_after": [],
                    "worktree_report": restored_git.get("report_path"),
                    "source_repo": str(repo_path),
                    "workspace": str(workspace),
                }
                restore_info = {
                    "ok": True,
                    "mode": "incremental_git_worktree",
                    "workspace": str(workspace),
                    "restored_files": restored_git.get("restored_files"),
                    "verified_files": restored_git.get("restored_files"),
                    "git_restored": True,
                }
                warnings.append("incremental_restored_in_isolated_worktree")
                limitations.append("增量恢复在隔离 Git 工作树中完成，不修改接收方原仓库工作区。")
                limitations.append("增量恢复逐层应用暂存、未暂存补丁与未跟踪文件，并按 Git 状态集合复核修改范围。")
            else:
                # full_project: always materialize into staging, then publish at commit.
                workspace_staging = work_dir / "workspace"
                explicit_move = target_dest is not None
                if explicit_move:
                    final_workspace = target_dest
                else:
                    final_workspace = restore_dir / "workspace"
                workspace_staging.mkdir(parents=True, exist_ok=False)
                dest = workspace_staging
                snapshot_files = snapshot.get("files") or []
                bundle = snapshot.get("git_bundle") or {}
                bundle_path = extracted_root / "project" / "git.bundle"
                git_restored = False
                bundle_used = False
                if bundle.get("present") and bundle_path.is_file():
                    try:
                        init_cp = subprocess.run(
                            ["git", "init", "-q", str(dest)],
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                        if init_cp.returncode != 0:
                            raise RuntimeError(init_cp.stderr or "git init failed")
                        fetch_cp = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(dest),
                                "fetch",
                                str(bundle_path),
                                "+refs/heads/*:refs/remotes/origin/*",
                                "+refs/tags/*:refs/tags/*",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=120,
                        )
                        if fetch_cp.returncode != 0:
                            raise RuntimeError(fetch_cp.stderr or "git fetch failed")
                        head = bundle.get("head") or git_meta.get("head")
                        checkout_cp = subprocess.run(
                            ["git", "-C", str(dest), "checkout", "-q", "--detach", str(head)],
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        if checkout_cp.returncode != 0:
                            raise RuntimeError(checkout_cp.stderr or "git checkout failed")
                        git_restored = True
                        bundle_used = True
                    except Exception as exc:  # noqa: BLE001
                        warnings.append("git_bundle_restore_failed_degraded_to_files")
                        limitations.append(f"Git bundle 恢复失败，已降级为文件快照：{exc}")
                        git_dir = dest / ".git"
                        if git_dir.is_dir():
                            shutil.rmtree(git_dir, ignore_errors=True)
                        for child in list(dest.iterdir()):
                            if child.name == ".git":
                                continue
                            if child.is_dir():
                                shutil.rmtree(child, ignore_errors=True)
                            else:
                                try:
                                    child.unlink()
                                except OSError:
                                    pass
                        status = "degraded"
                restored = 0
                verified = 0
                mismatch = []
                for item in snapshot_files:
                    rel_path = item.get("path")
                    if not _safe_rel_path(str(rel_path or "")):
                        raise PortableError(
                            "invalid_package_path", "快照包含不安全路径。", {"path": rel_path}
                        )
                    source = extracted_root / "project" / "files" / rel_path
                    if not source.is_file():
                        raise PortableError(
                            "snapshot_file_missing", "交接包缺少文件快照内容。", {"path": rel_path}
                        )
                    data = source.read_bytes()
                    data_hash = _sha256_bytes(data)
                    if data_hash != str(item.get("sha256") or "").replace("sha256:", ""):
                        raise PortableError(
                            "snapshot_hash_mismatch", "文件快照哈希不一致。", {"path": rel_path}
                        )
                    target = dest / rel_path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                    restored += 1
                    if (
                        target.is_file()
                        and item.get("sha256")
                        and _sha256_bytes(target.read_bytes())
                        == str(item.get("sha256")).replace("sha256:", "")
                    ):
                        verified += 1
                    else:
                        mismatch.append(rel_path)
                for rel_path in snapshot.get("deleted_from_head") or []:
                    if not _safe_rel_path(str(rel_path or "")):
                        continue
                    target = dest / rel_path
                    try:
                        if target.is_file():
                            target.unlink()
                    except OSError:
                        pass
                if git_restored:
                    try:
                        subprocess.run(
                            ["git", "-C", str(dest), "add", "-A"],
                            capture_output=True,
                            text=True,
                            timeout=60,
                        )
                        subprocess.run(
                            ["git", "-C", str(dest), "reset", "-q", "--mixed", "HEAD"],
                            capture_output=True,
                            text=True,
                            timeout=30,
                        )
                    except (OSError, subprocess.SubprocessError):
                        pass
                if mismatch:
                    raise PortableError(
                        "restore_verify_failed",
                        "恢复后文件哈希复核失败。",
                        {"mismatched": mismatch[:20]},
                    )
                if not snapshot_files and not bundle_used:
                    raise PortableError("empty_snapshot", "完整项目包没有可恢复的文件快照。", {})
                workspace = dest
                restore_info = {
                    "ok": True,
                    "mode": (
                        "git_bundle_plus_file_snapshot"
                        if bundle_used
                        else "non_git_file_snapshot"
                    ),
                    "workspace": str(final_workspace.resolve()),
                    "restored_files": restored,
                    "verified_files": verified,
                    "git_restored": git_restored,
                }
                git_result = {
                    "restored": git_restored,
                    "bundle_used": bundle_used,
                    "mode": (
                        "git_bundle_plus_file_snapshot" if bundle_used else "file_snapshot_only"
                    ),
                    "baseline": git_meta.get("head"),
                    "root_commit_sha": git_meta.get("root_commit_sha"),
                    "workspace": str(final_workspace.resolve()),
                }
                if git_restored:
                    git_result["head"] = (
                        subprocess.run(
                            ["git", "-C", str(dest), "rev-parse", "HEAD"],
                            capture_output=True,
                            text=True,
                            timeout=20,
                        ).stdout.strip()
                        or None
                    )
                    warnings.append("full_project_working_tree_overlay_applied")
                    limitations.append(
                        "完整项目包用 Git bundle 恢复提交历史并叠加工作树文件快照；不重建暂存区区分。"
                    )
                elif git_meta.get("is_git"):
                    warnings.append("git_history_not_restored")
                    limitations.append(
                        "未能恢复 Git 历史；当前目录仅为文件快照，无法使用 Git 基线和历史校验。"
                    )
                else:
                    warnings.append("non_git_project_no_git_baseline")
                    limitations.append(
                        "非 Git 项目无法使用 Git 基线和历史校验；恢复结果仅为文件快照。"
                    )
                if snapshot.get("limit_excluded"):
                    warnings.append("project_snapshot_limit_excluded_files")
                    limitations.append(f"源项目有 {snapshot.get('limit_excluded')} 个文件未进入快照。")

            # acceptance runs against the staged workspace before publish.
            expected_files = snapshot.get("files") if scope == "full_project" else None
            if scope == "incremental":
                git_expected = {
                    "head": (snapshot.get("baseline") or {}).get("sha") or git_meta.get("head"),
                    "baseline_sha": (snapshot.get("baseline") or {}).get("sha") or git_meta.get("head"),
                    "root_commit_sha": git_meta.get("root_commit_sha"),
                    "expected_changes": snapshot.get("expected_changes") or [],
                    "check_baseline_head": True,
                }
            elif scope == "full_project":
                git_expected = (
                    {
                        "head": git_meta.get("head"),
                        "root_commit_sha": git_meta.get("root_commit_sha"),
                        "check_baseline_head": True,
                    }
                    if git_result.get("restored")
                    else None
                )
            else:
                git_expected = None
            rel.update_operation(journal_path, stage="running_acceptance")
            acceptance_result = run_acceptance(
                acceptance_config,
                workspace=workspace,
                package_integrity=verification["integrity"],
                expected_files=expected_files,
                git_expected=git_expected,
                restoration=restore_info,
                run_project_checks=run_project_checks,
                timeout=timeout,
            )

            def _remap(path_value):
                if not path_value:
                    return path_value
                p = Path(str(path_value))
                if use_staging:
                    try:
                        rel_path = p.resolve().relative_to(work_dir.resolve())
                        return str((restore_dir / rel_path).resolve())
                    except (ValueError, OSError):
                        pass
                return str(p.resolve()) if p.is_absolute() else path_value

            final_workspace_path = (
                str(final_workspace.resolve())
                if final_workspace is not None
                else (str(workspace.resolve()) if workspace is not None else None)
            )
            result = {
                "schema_version": PORTABLE_RESTORE_SCHEMA,
                "restore_id": restore_id,
                "restored_at": now_iso(),
                "package_id": manifest.get("package_id"),
                "package_path": verification["path"],
                "package_sha256": package_sha,
                "scope": scope,
                "scope_label": SCOPE_LABELS[scope],
                "status": status,
                "project": project,
                "workspace": final_workspace_path,
                "restore_dir": str(restore_dir.resolve()),
                "materials_dir": _remap(materials["materials_dir"]),
                "handoff_file": _remap(materials["handoff_file"]),
                "context_file": _remap(materials["context_file"]),
                "material_files": materials["files"],
                "passport_dir": _remap(str(restored_passport_copy)) if restored_passport_copy else None,
                "context_plan_note": "接收端接手时按实际目标重新计算并计量启动上下文计划；脱敏包以包内已脱敏文本为依据。",
                "git": git_result,
                "snapshot": {
                    "kind": snapshot.get("kind"),
                    "restored_files": restore_info.get("restored_files"),
                    "verified_files": restore_info.get("verified_files"),
                },
                "restoration": restore_info,
                "acceptance": acceptance_result,
                "warnings": list(dict.fromkeys(warnings)),
                "limitations": list(dict.fromkeys(limitations)),
                "result_path": str((restore_dir / "restore-result.json").resolve()),
            }
            _write_json(work_dir / "restore-result.json", result)
            rel.update_operation(journal_path, stage="committing")
            if use_staging:
                workspace_staging = work_dir / "workspace" if scope == "full_project" else None
                _commit_restore_staging(
                    work_dir,
                    restore_dir,
                    workspace_staging,
                    final_workspace if scope == "full_project" else None,
                    explicit_move=(scope == "full_project" and target_dest is not None),
                )
                committed = True
            else:
                committed = True
            try:
                rel.finish_operation(
                    journal_path,
                    "completed",
                    result={
                        "restore_id": restore_id,
                        "package_id": manifest.get("package_id"),
                        "scope": scope,
                        "workspace": final_workspace_path,
                        "result_path": result["result_path"],
                        "acceptance_overall": acceptance_result.get("overall"),
                    },
                )
            except OSError:
                pass
            try:
                rel.record_restore_result(
                    runtime_root,
                    package_sha256=package_sha,
                    package_id=manifest.get("package_id"),
                    status="success",
                    restore_id=restore_id,
                    destination_key=destination_key,
                    result_path=result["result_path"],
                    workspace=final_workspace_path,
                    scope=scope,
                )
            except Exception:
                result.setdefault("warnings", []).append("restore_ledger_write_failed")
            return result
    except rel.ReliabilityError as exc:
        raise PortableError(exc.code, exc.message, exc.detail) from exc
    except Exception as exc:
        if isinstance(exc, PortableError):
            code, message, detail = exc.code, exc.message, exc.detail
        else:
            code, message, detail = type(exc).__name__, str(exc), {}
        failure = {
            "schema_version": PORTABLE_RESTORE_SCHEMA,
            "restore_id": restore_id,
            "restored_at": now_iso(),
            "package_id": manifest.get("package_id"),
            "package_path": verification["path"],
            "package_sha256": package_sha,
            "scope": scope,
            "status": "failed",
            "error": {"code": code, "message": message, "detail": detail},
            "workspace": str(final_workspace) if final_workspace else (str(workspace) if workspace else None),
            "restore_dir": str(restore_dir.resolve()),
            "warnings": warnings,
            "limitations": limitations,
        }
        if started_restore:
            try:
                if work_dir.exists():
                    _write_json(work_dir / "restore-result.json", failure)
                    if use_staging and not restore_dir.exists():
                        os.replace(str(work_dir), str(restore_dir))
            except OSError:
                pass
            if journal_path is not None:
                try:
                    rel.finish_operation(
                        journal_path,
                        "failed",
                        error={"code": code, "message": message, "detail": detail},
                    )
                except OSError:
                    pass
            try:
                rel.record_restore_result(
                    runtime_root,
                    package_sha256=package_sha,
                    package_id=manifest.get("package_id"),
                    status="failed",
                    restore_id=restore_id,
                    destination_key=destination_key,
                    result_path=str((restore_dir / "restore-result.json").resolve()),
                    workspace=failure.get("workspace"),
                    scope=scope,
                )
            except Exception:
                pass
        if isinstance(exc, PortableError):
            raise
        raise PortableError(code, message, detail) from exc
