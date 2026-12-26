"""Receiver environment self-check used by attach and the review gate.

This module is intentionally read-only: it never installs packages, never
executes the handoff verification commands and never changes the workspace.
It only answers "is this machine able to run the declared checks?" so attach
can report the environment honestly and acceptance can fail closed on a bad
environment instead of blaming the code.

Only the standard library is used.
"""
from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import platform
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

ENV_CHECK_NAME = "env-check.json"
ATTACH_REPORT_NAME = "attach-report.json"
ENV_CHECK_VERSION = "agentpassport.env_check.v0"

_PYTHON_NAMES = {"python", "python3", "cpython", "python runtime"}
_VERSION_PART = re.compile(r"^(>=|<=|==|!=|>|<|~=)?\s*(\d+(?:\.\d+)*)(\.\*)?$")
_REQUIREMENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_KNOWN_TOOLS = {
    "git": "git",
    "node": "node",
    "node.js": "node",
    "nodejs": "node",
    "npm": "npm",
    "java": "java",
    "go": "go",
    "golang": "go",
    "cargo": "cargo",
    "rust": "cargo",
    "dotnet": "dotnet",
    "ruby": "ruby",
    "php": "php",
    "dart": "dart",
    "swift": "swift",
    "cmake": "cmake",
    "make": "make",
    "docker": "docker",
}


def now_iso() -> str:
    return datetime.now().astimezone().replace(microsecond=0).isoformat()


def summary(document: dict) -> dict:
    """Small env block embedded in attach-report.json (file keeps declarations)."""
    keys = (
        "schema_version",
        "status",
        "checked_at",
        "handoff_id",
        "interpreter",
        "missing",
        "repair_command",
        "repair_hint",
        "blocking",
    )
    return {key: document.get(key) for key in keys if key in document}


def _version_tuple(text: str) -> tuple[int, ...] | None:
    match = re.search(r"(\d+(?:\.\d+)*)", str(text or ""))
    if not match:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def _pad(left: tuple[int, ...], right: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    size = max(len(left), len(right))
    return left + (0,) * (size - len(left)), right + (0,) * (size - len(right))


def version_satisfies(version: str, hint: str) -> bool | None:
    """Return True/False for a simple PEP 440 style hint, or None if unreadable."""
    current = _version_tuple(version)
    if current is None or not str(hint or "").strip():
        return None
    text = str(hint).strip()
    if text.lower().startswith("python"):
        text = text[6:].strip()
    parts = [part.strip() for part in text.replace(" ", "").split(",") if part.strip()]
    if not parts:
        return None
    for part in parts:
        match = _VERSION_PART.match(part)
        if not match:
            return None
        operator, number, wildcard = match.groups()
        target = tuple(int(piece) for piece in number.split("."))
        left, right = _pad(current, target)
        if operator in (">=", ">", "<=", "<", "==", "!="):
            if operator == ">=" and not left >= right:
                return False
            if operator == ">" and not left > right:
                return False
            if operator == "<=" and not left <= right:
                return False
            if operator == "<" and not left < right:
                return False
            if operator == "==":
                if wildcard:
                    if current[: len(target)] != target:
                        return False
                elif left != right:
                    return False
            if operator == "!=":
                if wildcard:
                    if current[: len(target)] == target:
                        return False
                elif left == right:
                    return False
        elif operator == "~=":
            if left < right:
                return False
            if len(target) >= 3:
                upper = (target[0], target[1] + 1, 0)
            else:
                upper = (target[0] + 1, 0, 0)
            current_padded, upper_padded = _pad(current, upper)
            if current_padded >= upper_padded:
                return False
        else:
            # A bare version is a prefix match, e.g. "3.11" accepts 3.11.x.
            if current[: len(target)] != target:
                return False
    return True


def _required_entries(handoff: dict | None, kind: str) -> list[dict]:
    dependencies = (handoff or {}).get("dependencies") or {}
    rows = dependencies.get("entries") or []
    result = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("kind") or "") != kind:
            continue
        if entry.get("required") is False:
            continue
        result.append(entry)
    return result


def _python_entry(handoff: dict | None) -> dict | None:
    for entry in _required_entries(handoff, "runtime"):
        if str(entry.get("name") or "").strip().lower() in _PYTHON_NAMES:
            return entry
    return None


def _verification_commands(handoff: dict | None) -> list[dict]:
    task = (handoff or {}).get("current_task") or {}
    commands = (task.get("verification") or {}).get("commands") or []
    return [row for row in commands if isinstance(row, dict)]


def _tool_name(entry: dict) -> str | None:
    name = str(entry.get("name") or "").strip()
    minimal = str(entry.get("minimal_check") or "").strip()
    first = minimal.split()[0].strip("\"'") if minimal else ""
    for token in (first, name):
        lowered = token.strip().strip("\"'").lower()
        if not lowered:
            continue
        if lowered in _PYTHON_NAMES:
            return "python"
        if lowered in _KNOWN_TOOLS:
            return _KNOWN_TOOLS[lowered]
        if re.fullmatch(r"[A-Za-z0-9_.-]+", lowered):
            return lowered
    return None


def _requirement_name(value: str) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = text.split("#", 1)[0].strip()
    if not text or text.startswith("-"):
        return None
    if ";" in text:
        # Conditional requirements are platform specific; do not guess.
        return None
    if " @ " in text:
        text = text.split(" @ ", 1)[0].strip()
    else:
        text = re.split(r"[<>=!~\s\[]", text, maxsplit=1)[0].strip()
    return text if _REQUIREMENT_NAME.fullmatch(text) else None


def _dedupe(names: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for name in names:
        key = name.lower().replace("_", "-")
        if key in seen:
            continue
        seen.add(key)
        result.append(name)
    return result


def _requirements_names(path: Path, seen: set[Path] | None = None, depth: int = 0) -> list[str]:
    seen = seen or set()
    if depth > 2 or path in seen or not path.is_file():
        return []
    seen.add(path)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    names: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-r ", "--requirement ")):
            value = line.split(None, 1)[1].strip()
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            names.extend(_requirements_names(candidate, seen, depth + 1))
            continue
        if line.startswith("-"):
            continue
        name = _requirement_name(line)
        if name:
            names.append(name)
    return _dedupe(names)


def _pyproject_names(path: Path) -> list[str] | None:
    """Parse [project].dependencies when tomllib is available; None otherwise."""
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    project = data.get("project") if isinstance(data, dict) else None
    rows = project.get("dependencies") if isinstance(project, dict) else None
    if not isinstance(rows, list):
        return []
    names = []
    for row in rows:
        name = _requirement_name(row) if isinstance(row, str) else None
        if name:
            names.append(name)
    return _dedupe(names)


def _package_json_names(path: Path) -> list[str] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    names: list[str] = []
    for key in ("dependencies", "devDependencies", "optionalDependencies"):
        block = data.get(key)
        if isinstance(block, dict):
            names.extend(str(name) for name in block)
    return _dedupe(names)


def distribution_installed(name: str) -> bool:
    try:
        importlib.metadata.distribution(name)
        return True
    except importlib.metadata.PackageNotFoundError:
        return False
    except (OSError, ValueError):
        return False


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def check_env(workspace: Path, handoff: dict | None = None) -> dict:
    """Check the receiver environment without installing or executing anything."""
    workspace = Path(workspace).resolve()
    checks: list[dict] = []
    missing: list[str] = []
    reported_packages: set[str] = set()
    repair_requirements = False
    repair_pyproject: list[str] = []
    repair_node = False
    repair_pytest = False

    def add(
        name: str,
        ok: bool | None,
        detail: str,
        *,
        fix: str | None = None,
    ) -> None:
        if ok is None:
            result = "skip"
        else:
            result = "pass" if ok else "fail"
            if not ok:
                missing.append(detail)
        row = {"name": name, "result": result, "detail": detail}
        if fix:
            row["fix"] = fix
        checks.append(row)

    if not workspace.is_dir():
        missing.append(f"工作区不存在或不是目录：{workspace}")
        checks.append(
            {
                "name": "workspace",
                "result": "fail",
                "detail": f"工作区不存在或不是目录：{workspace}",
            }
        )

    interpreter = {
        "implementation": platform.python_implementation(),
        "version": platform.python_version(),
        "executable": sys.executable,
    }
    declared = _python_entry(handoff)
    if declared is None:
        add(
            "python:version",
            None,
            f"当前 Python {platform.python_version()}；handoff 未声明 Python 运行时版本。",
        )
    else:
        hint = str(declared.get("version_hint") or "").strip()
        if not hint:
            add(
                "python:version",
                True,
                f"当前 Python {platform.python_version()}；handoff 未给出具体版本提示。",
            )
        else:
            satisfied = version_satisfies(platform.python_version(), hint)
            if satisfied is None:
                add(
                    "python:version",
                    None,
                    f"当前 Python {platform.python_version()}；无法解析 handoff 版本提示 “{hint}”，未据此判失败。",
                )
            elif satisfied:
                add(
                    "python:version",
                    True,
                    f"当前 Python {platform.python_version()} 满足 handoff 声明 {hint}。",
                )
            else:
                add(
                    "python:version",
                    False,
                    f"Python 版本不满足：当前 {platform.python_version()}，handoff 声明 {hint}。",
                )

    commands = _verification_commands(handoff)
    unittest_ok = _module_available("unittest")
    add(
        "test_runner:unittest",
        unittest_ok,
        "unittest 可导入。" if unittest_ok else "unittest 不可导入；标准库环境不完整。",
    )
    uses_pytest = any(
        re.search(r"\bpytest\b", str(row.get("command") or "")) for row in commands
    )
    if uses_pytest:
        pytest_ok = _module_available("pytest")
        add(
            "test_runner:pytest",
            pytest_ok,
            "pytest 可导入。" if pytest_ok else "pytest 不可导入，但 handoff 的验证命令需要它。",
        )
        if not pytest_ok:
            repair_pytest = True
            reported_packages.add("pytest")

    seen_tools: set[str] = set()
    for entry in _required_entries(handoff, "runtime"):
        name = str(entry.get("name") or "").strip()
        tool = _tool_name(entry)
        if tool is None:
            add(
                f"tool:{name or 'unknown'}",
                None,
                f"无法从 handoff 确定“{name or '未命名运行时'}”的可执行名；未做 PATH 检查。",
            )
            continue
        if tool == "python":
            continue
        if tool in seen_tools:
            continue
        seen_tools.add(tool)
        found = shutil.which(tool)
        add(
            f"tool:{tool}",
            bool(found),
            f"{name or tool}（{tool}）{'在 PATH 中' if found else '不在 PATH 中'}。",
        )

    if commands:
        for row in commands:
            command_id = str(row.get("command_id") or "unknown")
            cwd_value = str(row.get("cwd") or "").strip()
            if not cwd_value:
                add(
                    f"verification:cwd:{command_id}",
                    False,
                    f"验证命令 {command_id} 未声明 cwd。",
                )
                continue
            cwd_path = Path(cwd_value)
            if not cwd_path.is_absolute():
                cwd_path = workspace / cwd_path
            exists = cwd_path.is_dir()
            add(
                f"verification:cwd:{command_id}",
                exists,
                f"验证命令 {command_id} 的 cwd “{cwd_value}”"
                + ("存在。" if exists else "不存在。"),
            )
    else:
        add("verification:cwd", None, "handoff 未声明验证命令；未检查 cwd。")

    requirements = workspace / "requirements.txt"
    if requirements.is_file():
        names = _requirements_names(requirements)
        absent = [name for name in names if not distribution_installed(name)]
        for name in absent:
            key = name.lower().replace("_", "-")
            if key not in reported_packages:
                missing.append(f"依赖包 {name} 未安装（requirements.txt）。")
            reported_packages.add(key)
        if absent:
            repair_requirements = True
        add(
            "dependencies:requirements.txt",
            not absent,
            (
                f"requirements.txt 声明的 {len(names)} 个包均可导入。"
                if names and not absent
                else (
                    "requirements.txt 缺少已安装包：" + "、".join(absent) + "。"
                    if absent
                    else "requirements.txt 未解析出可检查的包名。"
                )
            ),
        )

    pyproject = workspace / "pyproject.toml"
    if pyproject.is_file():
        names = _pyproject_names(pyproject)
        if names is None:
            add(
                "dependencies:pyproject.toml",
                None,
                "当前 Python 无法解析 pyproject.toml（需要 tomllib）；未检查其中的依赖。",
            )
        else:
            absent = [
                name
                for name in names
                if not distribution_installed(name)
                and name.lower().replace("_", "-") not in reported_packages
            ]
            for name in absent:
                reported_packages.add(name.lower().replace("_", "-"))
                missing.append(f"依赖包 {name} 未安装（pyproject.toml）。")
            if absent:
                repair_pyproject.extend(absent)
            add(
                "dependencies:pyproject.toml",
                not absent,
                (
                    f"pyproject.toml 声明的 {len(names)} 个包均可导入。"
                    if names and not absent
                    else (
                        "pyproject.toml 缺少已安装包：" + "、".join(absent) + "。"
                        if absent
                        else "pyproject.toml 未解析出可检查的包名。"
                    )
                ),
            )

    package_json = workspace / "package.json"
    if package_json.is_file():
        names = _package_json_names(package_json)
        if names is None:
            add(
                "dependencies:package.json",
                False,
                "package.json 无法解析；无法确认 Node 依赖是否安装。",
            )
        else:
            absent = [
                name
                for name in names
                if not (workspace / "node_modules" / name).exists()
            ]
            for name in absent:
                missing.append(f"Node 依赖包 {name} 未安装（package.json / node_modules）。")
            if absent:
                repair_node = True
            add(
                "dependencies:package.json",
                not absent,
                (
                    f"package.json 声明的 {len(names)} 个包均存在于 node_modules。"
                    if names and not absent
                    else (
                        "package.json 缺少已安装包："
                        + "、".join(absent[:10])
                        + ("…" if len(absent) > 10 else "")
                        + "。"
                        if absent
                        else "package.json 未解析出可检查的包名。"
                    )
                ),
            )

    if repair_requirements and requirements.is_file():
        repair_command = "pip install -r requirements.txt"
    elif repair_pyproject:
        repair_command = "python -m pip install " + " ".join(repair_pyproject[:10])
    elif repair_pytest:
        repair_command = "python -m pip install pytest"
    elif repair_node and package_json.is_file():
        lock = workspace / "package-lock.json"
        repair_command = "npm ci" if lock.is_file() else "npm install"
    else:
        repair_command = None

    missing = list(dict.fromkeys(missing))
    if repair_command:
        repair_hint = "在接手工作区执行该命令；装好后重新运行验收。"
    elif missing:
        repair_hint = "请按缺失项手动修复环境后重新运行验收。"
    else:
        repair_hint = ""

    return {
        "schema_version": ENV_CHECK_VERSION,
        "status": "missing" if missing else "ok",
        "checked_at": now_iso(),
        "workspace": str(workspace),
        "handoff_id": (handoff or {}).get("handoff_id"),
        "declarations": {
            "handoff_id": (handoff or {}).get("handoff_id"),
            "current_task": {"verification": {"commands": commands}},
            "dependencies": (handoff or {}).get("dependencies") or {},
        },
        "interpreter": interpreter,
        "missing": missing,
        "checks": checks,
        "repair_command": repair_command,
        "repair_hint": repair_hint,
        "blocking": "acceptance",
        "installed": False,
        "executed_commands": False,
    }


def recheck_env(workspace: Path, document: dict) -> dict | None:
    """Re-run the check from declarations saved in env-check.json.

    Returns None when the document has no declarations (for example a manually
    written file), so callers can fall back to the recorded status.
    """
    declarations = document.get("declarations") if isinstance(document, dict) else None
    if not isinstance(declarations, dict):
        return None
    report = check_env(workspace, declarations)
    report["rechecked"] = True
    report["source"] = "env_check_declarations"
    return report
