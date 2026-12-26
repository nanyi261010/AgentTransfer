"""Compile a handoff card into guard.json and GUARD.md.

This module is the compiler only. It does not touch apply, Git hooks or the
local host. Checks are derived entirely from the handoff document; no project
name, repository path or test command is hard-coded here.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import shlex
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

from at_common import (  # noqa: E402
    GitError,
    commit_exists,
    git_ok,
    git_output,
    is_agenttransfer_projection,
    now_iso,
    parse_name_status_z,
    partition_frozen_tests,
    run_git,
    safe_rel_path,
    sha256_bytes,
    status_sets,
    write_atomic,
)
from mini_schema import SchemaValidationError, validate  # noqa: E402

GUARD_SCHEMA = ROOT / "schema" / "guard.v0.schema.json"
HANDOFF_SCHEMA = ROOT / "schema" / "handoff.v0.schema.json"
GUARD_VERSION = "agenttransfer.guard.v0"


class GuardError(RuntimeError):
    """The handoff cannot be compiled without guessing."""


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def dump_json_bytes(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _validate(document: dict, schema_path: Path, label: str) -> None:
    schema = load_json(schema_path)
    try:
        import jsonschema
    except ImportError:
        try:
            validate(document, schema)
        except SchemaValidationError as exc:
            raise GuardError(f"{label} 未通过 Schema 校验: {exc}") from exc
        return
    try:
        jsonschema.Draft202012Validator(schema).validate(document)
    except jsonschema.ValidationError as exc:
        raise GuardError(f"{label} 未通过 Schema 校验: {exc.message}") from exc


def load_handoff_source(path: Path) -> tuple[dict, str]:
    """Load and validate a handoff file; return the document and its SHA-256."""
    if not path.is_file():
        raise GuardError(f"handoff 不存在: {path}")
    raw = path.read_bytes()
    try:
        handoff = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GuardError(f"handoff 不是有效的 UTF-8 JSON: {path}") from exc
    _validate(handoff, HANDOFF_SCHEMA, "handoff")
    return handoff, sha256_bytes(raw)


def load_bundle_source(path: Path) -> tuple[dict, str]:
    """Read a validated .agenttransfer bundle and return its embedded handoff."""
    import agenttransfer

    bundle = agenttransfer.read_bundle(path)
    raw = bundle["files"]["handoff.json"]
    return bundle["handoff"], sha256_bytes(raw)


def _rule_index(handoff: dict) -> dict[str, dict]:
    return {rule["rule_id"]: rule for rule in handoff["rules"]}


def _dedupe(values: list[str]) -> list[str]:
    seen = set()
    result = []
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _evidence_refs(rule_ids: list[str], rules: dict[str, dict]) -> list[str]:
    evidence = []
    for rule_id in rule_ids:
        rule = rules.get(rule_id)
        if rule is None:
            raise GuardError(f"断言引用了不存在的规则: {rule_id}")
        evidence.extend(ref["evidence_id"] for ref in rule["evidence_refs"])
    return _dedupe(evidence)


def _protected_entries(handoff: dict) -> tuple[list[dict], list[dict]]:
    task = handoff["current_task"]
    rows = []
    seen = set()
    for path in task.get("protected_paths") or []:
        if path not in seen:
            seen.add(path)
            rows.append({"path": path, "source": "current_task.protected_paths"})
    frozen, skipped = partition_frozen_tests(task.get("frozen_tests"))
    for path in frozen:
        if path not in seen:
            seen.add(path)
            rows.append({"path": path, "source": "current_task.frozen_tests"})
    return rows, skipped


def _rules_mentioning(path: str, handoff: dict) -> list[str]:
    """Active rules whose topic or statement names the protected path."""
    matched = []
    for rule in handoff["rules"]:
        if rule["status"] != "active":
            continue
        text = rule["topic"] + "\n" + rule["statement"]
        if path in text:
            matched.append(rule["rule_id"])
    return _dedupe(matched)


def _untracked_hashes(handoff: dict) -> dict[str, str]:
    """Hashes declared for selected untracked files, which baseline lacks."""
    rows = handoff["git_scene"]["untracked"]["files"]
    return {
        row["path"]: row["sha256"]
        for row in rows
        if row.get("selected")
    }


def _protected_check(
    check_id: str,
    entry: dict,
    handoff: dict,
    rules: dict[str, dict],
    untracked: dict[str, str],
) -> dict:
    rule_refs = _rules_mentioning(entry["path"], handoff)
    if entry["source"] == "current_task.frozen_tests":
        message = f"冻结测试不得修改：{entry['path']}"
    else:
        message = f"受保护文件不得改动：{entry['path']}"
    check = {
        "check_id": check_id,
        "kind": "protected_path",
        "target": entry["path"],
        "rule_refs": rule_refs,
        "evidence_refs": _evidence_refs(rule_refs, rules),
        "message": message,
    }
    if entry["path"] in untracked:
        check["expected_sha256"] = untracked[entry["path"]]
        check["expected_source"] = "handoff.git_scene.untracked"
    return check


def _assertion_check(check_id: str, assertion: dict, rules: dict[str, dict]) -> dict:
    rule_refs = _dedupe(list(assertion["rule_refs"]))
    check = {
        "check_id": check_id,
        "kind": assertion["kind"],
        "target": assertion["target"],
        "rule_refs": rule_refs,
        "evidence_refs": _evidence_refs(rule_refs, rules),
        "message": assertion["message"],
    }
    for key in ("function", "params", "defaults", "pattern"):
        if key in assertion:
            check[key] = assertion[key]
    return check


def _command_check(check_id: str, command: dict) -> dict:
    check = {
        "check_id": check_id,
        "kind": "command",
        "target": command["command"],
        "rule_refs": [command["command_id"]],
        "evidence_refs": [],
        "message": f"验证命令：{command['expected']}",
        "command_id": command["command_id"],
        "cwd": command["cwd"],
        "command": command["command"],
        "expected": command["expected"],
        "expected_exit_code": 0,
    }
    if "expected_contains" in command:
        check["expected_contains"] = command["expected_contains"]
    return check


def compile_guard(
    handoff: dict,
    handoff_sha256: str,
    generated_at: str | None = None,
    diagnostics: dict | None = None,
) -> dict:
    """Compile one validated handoff document into a guard document."""
    baseline = handoff["git_scene"]["baseline_commit"]["sha"]
    if not baseline:
        raise GuardError("handoff 缺少基线提交，拒绝编译")
    rules = _rule_index(handoff)
    task = handoff["current_task"]

    protected, skipped_frozen = _protected_entries(handoff)
    if diagnostics is not None:
        diagnostics["skipped_frozen_tests"] = skipped_frozen
    untracked = _untracked_hashes(handoff)
    checks = []
    next_id = 1

    def take_id() -> str:
        nonlocal next_id
        check_id = f"G-{next_id:03d}"
        next_id += 1
        return check_id

    for entry in protected:
        checks.append(_protected_check(take_id(), entry, handoff, rules, untracked))
    for assertion in task["verification"].get("assertions") or []:
        checks.append(_assertion_check(take_id(), assertion, rules))
    for command in task["verification"]["commands"]:
        checks.append(_command_check(take_id(), command))

    guard = {
        "guard_version": GUARD_VERSION,
        "handoff_id": handoff["handoff_id"],
        "handoff_sha256": handoff_sha256,
        "generated_at": generated_at or now_iso(),
        "baseline_commit": baseline,
        "scope": {
            "allowed_paths": list(task["allowed_paths"]),
            "protected_paths": protected,
        },
        "checks": checks,
    }
    _validate(guard, GUARD_SCHEMA, "guard.json")
    return guard


def _render_rule_line(rule: dict) -> str:
    status = rule["status"]
    if status == "superseded":
        marker = "superseded（已被取代，不得重新启用）"
    elif status == "abandoned":
        marker = "abandoned（已放弃，不得重新启用）"
    elif status == "unresolved":
        marker = "unresolved（未决，不得自行推断）"
    else:
        marker = status
    line = f"- `{rule['rule_id']}` **{marker}** · {rule['topic']}：{rule['statement']}"
    if status == "superseded":
        line += f"（由 `{rule['superseded_by_rule_id']}` 取代）"
    return line


def render_guard_md(guard: dict, handoff: dict) -> str:
    project = handoff["source_and_scope"]["project"]
    task = handoff["current_task"]
    lines = [
        f"# 守卫：{project['display_name']}",
        "",
        f"- handoff_id：`{guard['handoff_id']}`",
        f"- handoff SHA-256：`{guard['handoff_sha256']}`",
        f"- 编译时间：{guard['generated_at']}",
        f"- 基线提交：`{guard['baseline_commit']}`",
        f"- 当前任务：{task['title']}",
        "",
        "## 允许改动",
        "",
        *[f"- `{path}`" for path in guard["scope"]["allowed_paths"]],
        "",
        "## 受保护文件",
        "",
        *[
            f"- `{entry['path']}`（来源：`{entry['source']}`）"
            for entry in guard["scope"]["protected_paths"]
        ],
        "",
        "## 运行模式",
        "",
        "- 提交钩子与桌面“运行守卫”使用 `--mode staged`：scope 与受保护文件都按 Git index 校验。",
        "- staged 模式不检查未跟踪文件；未跟踪文件不会被提交。",
        "- 需要查看工作区改动时显式使用 `--mode workspace`，不要复用提交钩子。",
        "",
        "## 检查项",
        "",
    ]
    if not guard["checks"]:
        lines += ["（没有可编译的检查项）", ""]
    for check in guard["checks"]:
        lines += [
            f"### {check['check_id']} · {check['kind']}",
            "",
            f"- target：`{check['target']}`",
            f"- rule_refs：{', '.join(check['rule_refs']) or '（无）'}",
            f"- evidence_refs：{', '.join(check['evidence_refs']) or '（无）'}",
            f"- message：{check['message']}",
        ]
        if check["kind"] == "command":
            lines += [
                f"- command_id：`{check['command_id']}`",
                f"- cwd：`{check['cwd']}`",
                f"- command：`{check['command']}`",
                f"- expected：{check['expected']}",
            ]
            if "expected_contains" in check:
                lines.append(f"- expected_contains：`{check['expected_contains']}`")
            lines.append("- 执行方式：仅在用户显式运行验证时执行；守卫钩子不会自动执行命令。")
        if check["kind"] == "ast_signature":
            lines.append(f"- function：`{check['function']}`")
            lines.append(f"- params：{', '.join(check['params'])}")
            if "defaults" in check:
                lines.append(f"- defaults：`{json.dumps(check['defaults'], ensure_ascii=False)}`")
        if check["kind"] == "ast_forbidden_call":
            lines.append(f"- function：`{check['function']}`")
        if check["kind"] in ("regex_forbidden", "regex_required"):
            lines.append(f"- pattern：`{check['pattern']}`")
        lines.append("")
    lines += [
        "## 规则状态",
        "",
        "以下规则全部来自 handoff；非 active 规则不得重新启用。",
        "",
        *[_render_rule_line(rule) for rule in handoff["rules"]],
        "",
    ]
    return "\n".join(lines)


REPORT_VERSION = "agenttransfer.guard-report.v0"
SUPPORTED_CHECK_KINDS = {
    "scope",
    "protected_path",
    "ast_signature",
    "ast_forbidden_call",
    "regex_forbidden",
    "regex_required",
    "command",
}
SHELL_META = re.compile(r"[|&;<>`$\n\r]")


class GuardRunError(RuntimeError):
    """The guard cannot be evaluated safely; the run must fail closed."""


def _load_guard_doc(path: Path) -> dict:
    if not path.is_file():
        raise GuardRunError(f"guard.json 不存在: {path}")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GuardRunError(f"guard.json 不是有效的 UTF-8 JSON: {path}") from exc
    _validate(document, GUARD_SCHEMA, "guard.json")
    return document


def _verify_handoff_binding(
    guard_path: Path, guard: dict, allow_detached: bool = False
) -> None:
    """Fail closed unless guard.json is exactly the material derived from its handoff."""
    handoff_path = guard_path.resolve().parent.parent / "handoff.json"
    if not handoff_path.is_file():
        if allow_detached:
            return
        raise GuardRunError(
            "guard_handoff_mismatch: 缺少绑定的 handoff.json"
            f"（detached guard 必须显式传 --allow-detached-guard）: {handoff_path}"
        )
    raw = handoff_path.read_bytes()
    actual = sha256_bytes(raw)
    if actual != guard.get("handoff_sha256"):
        raise GuardRunError(
            "guard_handoff_mismatch: handoff.json 哈希与 guard.json 不一致"
            f"（guard={guard.get('handoff_sha256')}, actual={actual}）"
        )
    try:
        handoff = json.loads(raw.decode("utf-8"))
        _validate(handoff, HANDOFF_SCHEMA, "handoff")
        expected = compile_guard(handoff, actual, generated_at=guard["generated_at"])
    except (GuardError, UnicodeDecodeError, json.JSONDecodeError, KeyError) as exc:
        raise GuardRunError(
            f"guard_handoff_mismatch: 无法从 handoff.json 重编译守卫：{exc}"
        ) from exc
    if expected != guard:
        raise GuardRunError(
            "guard_handoff_mismatch: guard.json 与 handoff.json 的派生结果不一致（疑似手改）"
        )


def _resolve_repo(path: Path) -> Path:
    if not path.exists() or not path.is_dir():
        raise GuardRunError(f"工作区不存在或不是目录: {path}")
    try:
        toplevel = git_output(path, "rev-parse", "--show-toplevel")
    except GitError as exc:
        raise GuardRunError(f"不是 Git 工作区: {path}") from exc
    root = Path(toplevel).resolve()
    if not path.resolve().is_relative_to(root):
        raise GuardRunError(f"路径不在 Git 工作区内: {path}")
    return root


def _changed_paths(repo: Path, mode: str) -> list[str]:
    """Both sides of a rename count as changed, so moving out of scope is visible."""
    if mode == "workspace":
        rows = status_sets(repo)["entries"]
    else:
        rows = parse_name_status_z(repo, "--cached", "-M")
    paths = set()
    for row in rows:
        paths.add(row["path"])
        if row.get("orig_path"):
            paths.add(row["orig_path"])
    return sorted(paths)


def _path_allowed(path: str, scopes: list[str]) -> bool:
    value = path.replace("\\", "/").strip("/")
    for scope in scopes:
        item = scope.replace("\\", "/").strip()
        if not item:
            continue
        if item.endswith("/"):
            prefix = item.rstrip("/")
            if value.startswith(prefix + "/"):
                return True
        elif value == item:
            return True
    return False


def _target_path(repo: Path, relative: str) -> Path:
    value = relative.replace("\\", "/")
    if value in ("", "."):
        return repo.resolve()
    if not safe_rel_path(relative):
        raise GuardRunError(f"路径不安全或不是相对路径: {relative}")
    path = (repo / relative).resolve()
    if not path.is_relative_to(repo.resolve()):
        raise GuardRunError(f"路径越出工作区: {relative}")
    return path


def _header(check: dict) -> dict:
    return {
        "check_id": check["check_id"],
        "kind": check["kind"],
        "target": check["target"],
        "rule_refs": list(check.get("rule_refs") or []),
        "evidence_refs": list(check.get("evidence_refs") or []),
    }


def _finish(row: dict, result: str, detail: str, **extra) -> dict:
    row.update({"result": result, "detail": detail})
    row.update(extra)
    return row


def _baseline_blob(repo: Path, baseline: str, path: str) -> bytes | None:
    spec = f"{baseline}:{path}"
    if not git_ok(repo, "cat-file", "-e", spec):
        return None
    data = run_git(repo, "cat-file", "blob", spec, binary=True)
    return data if isinstance(data, bytes) else data.encode("utf-8")


def _run_scope(guard: dict, changed_paths: list[str], mode: str) -> dict:
    allowed = guard["scope"]["allowed_paths"]
    outside = [
        path
        for path in changed_paths
        if not is_agenttransfer_projection(path)
        and not _path_allowed(path, allowed)
    ]
    if mode == "workspace":
        target = "git status --porcelain=v1 --untracked-files=all"
    else:
        target = "git diff --cached --name-status -M -z"
    row = {
        "check_id": "G-SCOPE",
        "kind": "scope",
        "target": target,
        "rule_refs": [],
        "evidence_refs": [],
    }
    if outside:
        return _finish(row, "fail", "变更路径不在 allowed_paths 内: " + ", ".join(outside))
    return _finish(row, "pass", f"{len(changed_paths)} 个变更路径均在 allowed_paths 内")


def _run_protected(repo: Path, baseline: str, check: dict, mode: str) -> dict:
    row = _header(check)
    target = check["target"]
    checked_source = "index" if mode == "staged" else "workspace"
    try:
        path = _target_path(repo, target)
    except GuardRunError as exc:
        return _finish(row, "fail", str(exc), checked_source=checked_source)
    if mode == "staged":
        index_spec = f":{target}"
        if not git_ok(repo, "cat-file", "-e", index_spec):
            return _finish(
                row,
                "fail",
                f"受保护文件不在 index 中: {target}",
                checked_source=checked_source,
            )
        listing = run_git(repo, "ls-files", "-s", "-z", "--", target, binary=True)
        mode_token = listing.split(b" ", 1)[0].decode("ascii", "replace")
        if mode_token in ("120000", "160000"):
            return _finish(
                row,
                "fail",
                f"受保护路径不是普通文件: {target}",
                checked_source=checked_source,
            )
        try:
            actual = sha256_bytes(run_git(repo, "cat-file", "blob", index_spec, binary=True))
        except GitError as exc:
            return _finish(
                row,
                "fail",
                f"受保护文件在 index 中不可读: {exc}",
                checked_source=checked_source,
            )
    else:
        if not path.exists():
            return _finish(
                row, "fail", f"受保护文件不存在: {target}", checked_source=checked_source
            )
        if path.is_symlink() or not path.is_file():
            return _finish(
                row,
                "fail",
                f"受保护路径不是普通文件: {target}",
                checked_source=checked_source,
            )
        try:
            actual = sha256_bytes(path.read_bytes())
        except OSError as exc:
            return _finish(
                row,
                "fail",
                f"受保护文件不可读: {exc}",
                checked_source=checked_source,
            )

    expected = check.get("expected_sha256")
    source = check.get("expected_source", "")
    if expected:
        source = source or "guard.expected_sha256"
    else:
        blob = _baseline_blob(repo, baseline, target)
        if blob is None:
            return _finish(
                row,
                "fail",
                f"基线 {baseline[:7]} 中不存在受保护文件: {target}",
                checked_source=checked_source,
            )
        expected = sha256_bytes(blob)
        source = "git baseline blob"
    result = "pass" if actual == expected else "fail"
    if result == "pass":
        detail = f"与 {source} 哈希一致（{checked_source}）"
    else:
        detail = (
            f"受保护文件{'在 index 中' if mode == 'staged' else ''}被改动: "
            f"期望 {expected[:12]}… 实际 {actual[:12]}…"
        )
    return _finish(
        row,
        result,
        detail,
        expected_sha256=expected,
        expected_source=source,
        actual_sha256=actual,
        checked_source=checked_source,
    )


def _parse_python(repo: Path, target: str) -> tuple[ast.Module | None, str]:
    try:
        path = _target_path(repo, target)
    except GuardRunError as exc:
        return None, str(exc)
    if not path.is_file():
        return None, f"目标文件不存在: {target}"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"目标文件不可读: {exc}"
    try:
        return ast.parse(text, filename=target), ""
    except SyntaxError as exc:
        return None, f"AST 解析失败: 第 {exc.lineno} 行 {exc.msg}"


def _run_signature(repo: Path, check: dict) -> dict:
    row = _header(check)
    tree, error = _parse_python(repo, check["target"])
    if tree is None:
        return _finish(row, "fail", error)
    matches = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == check["function"]
    ]
    if not matches:
        return _finish(row, "fail", f"未找到函数定义: {check['function']}")
    if len(matches) > 1:
        return _finish(row, "fail", f"存在多个同名函数定义: {check['function']}")
    node = matches[0]
    positional = list(node.args.posonlyargs) + list(node.args.args)
    actual_params = [arg.arg for arg in positional]
    expected_params = list(check["params"])
    extras = []
    if node.args.vararg:
        extras.append("*" + node.args.vararg.arg)
    if node.args.kwarg:
        extras.append("**" + node.args.kwarg.arg)
    extras.extend("kwonly:" + arg.arg for arg in node.args.kwonlyargs)

    default_nodes = [None] * (len(positional) - len(node.args.defaults)) + list(node.args.defaults)
    defaults_by_name = {arg.arg: default for arg, default in zip(positional, default_nodes)}
    expected_defaults = check.get("defaults") or {}
    actual_defaults = {}
    default_problems = []
    for name in expected_defaults:
        if name not in actual_params:
            default_problems.append(f"{name} 不是参数")
            continue
        node_default = defaults_by_name.get(name)
        if node_default is None:
            actual_defaults[name] = "<无默认值>"
            default_problems.append(f"{name} 缺少默认值")
            continue
        try:
            value = ast.literal_eval(node_default)
        except (ValueError, TypeError, SyntaxError):
            actual_defaults[name] = "<非字面量>"
            default_problems.append(f"{name} 的默认值不是字面量")
            continue
        actual_defaults[name] = value
        if not _literal_equal(expected_defaults[name], value):
            default_problems.append(
                f"{name} 默认值期望 {expected_defaults[name]!r}，实际 {value!r}"
            )

    problems = []
    if actual_params != expected_params:
        problems.append(f"参数期望 {expected_params}，实际 {actual_params}")
    if extras:
        problems.append("存在额外参数: " + ", ".join(extras))
    problems.extend(default_problems)
    row.update(
        {
            "expected_params": expected_params,
            "actual_params": actual_params,
            "actual_defaults": actual_defaults,
        }
    )
    if problems:
        return _finish(row, "fail", "；".join(problems))
    return _finish(row, "pass", "函数签名与断言一致")


def _literal_equal(expected, actual) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if expected is None:
        return actual is None
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual == expected
    return type(actual) is type(expected) and actual == expected


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _run_forbidden_call(repo: Path, check: dict) -> dict:
    row = _header(check)
    tree, error = _parse_python(repo, check["target"])
    if tree is None:
        return _finish(row, "fail", error)
    function = check["function"]
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name == function or (name and name.endswith("." + function)):
            hits.append(node.lineno)
    if hits:
        return _finish(
            row,
            "fail",
            f"出现禁止调用 {function}（行 {', '.join(str(line) for line in sorted(hits))}）",
        )
    return _finish(row, "pass", f"未出现禁止调用 {function}")


def _read_text_target(repo: Path, target: str, row: dict) -> tuple[str | None, dict | None]:
    try:
        path = _target_path(repo, target)
    except GuardRunError as exc:
        return None, _finish(row, "fail", str(exc))
    if not path.is_file():
        return None, _finish(row, "fail", f"目标文件不存在: {target}")
    try:
        return path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, _finish(row, "fail", f"目标文件不可读: {exc}")


def _run_regex(repo: Path, check: dict, forbidden: bool) -> dict:
    row = _header(check)
    text, failure = _read_text_target(repo, check["target"], row)
    if failure:
        return failure
    try:
        pattern = re.compile(check["pattern"], re.MULTILINE)
    except re.error as exc:
        return _finish(row, "fail", f"正则无效: {exc}")
    match = pattern.search(text)
    if forbidden:
        if match:
            line = text.count("\n", 0, match.start()) + 1
            return _finish(row, "fail", f"出现禁止匹配（行 {line}）")
        return _finish(row, "pass", "未出现禁止匹配")
    if match:
        line = text.count("\n", 0, match.start()) + 1
        return _finish(row, "pass", f"必需匹配出现（行 {line}）")
    return _finish(row, "fail", "缺少必需匹配")


def _parse_command(command: str) -> list[str]:
    if not command.strip():
        raise GuardRunError("命令为空")
    if SHELL_META.search(command):
        raise GuardRunError("命令包含 shell 元字符，拒绝执行")
    lexer = shlex.shlex(command, posix=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    cleaned = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
            token = token[1:-1]
        if token:
            cleaned.append(token)
    if not cleaned:
        raise GuardRunError("命令解析后为空")
    return cleaned


def _commands_to_run(guard: dict) -> list[dict]:
    """Full command list the user is about to run; paths/commands stay verbatim."""
    rows = []
    for check in guard.get("checks") or []:
        if not isinstance(check, dict) or check.get("kind") != "command":
            continue
        rows.append(
            {
                "command_id": str(check.get("command_id") or ""),
                "cwd": str(check.get("cwd") or ""),
                "command": str(check.get("command") or ""),
                "expected": str(check.get("expected") or ""),
            }
        )
    return rows


def _run_command(repo: Path, check: dict, static_only: bool, timeout: int) -> dict:
    row = _header(check)
    row.update(
        {
            "command_id": check["command_id"],
            "cwd": check["cwd"],
            "command": check["command"],
            "expected": check["expected"],
            "expected_exit_code": int(check.get("expected_exit_code", 0)),
        }
    )
    if "expected_contains" in check:
        row["expected_contains"] = check["expected_contains"]
    if static_only:
        return _finish(
            row,
            "skipped",
            "静态模式未运行命令（command_skipped=true）；未运行的命令不计为 pass",
            command_skipped=True,
        )
    try:
        argv = _parse_command(check["command"])
        cwd = _target_path(repo, check["cwd"])
    except GuardRunError as exc:
        return _finish(row, "fail", str(exc), command_skipped=False)
    if not cwd.is_dir():
        return _finish(row, "fail", f"命令工作目录不存在: {check['cwd']}", command_skipped=False)

    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        return _finish(row, "fail", f"命令不存在: {argv[0]}", command_skipped=False)
    except subprocess.TimeoutExpired as exc:
        output = (exc.stdout or "") + (exc.stderr or "")
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
        return _finish(
            row,
            "fail",
            f"命令超时（{timeout} 秒）",
            command_skipped=False,
            exit_code=None,
            output_tail=output[-2000:],
            timeout=True,
            duration_seconds=round(time.monotonic() - started, 2),
        )
    except OSError as exc:
        return _finish(row, "fail", f"命令启动失败: {exc}", command_skipped=False)

    output = (proc.stdout or "") + (proc.stderr or "")
    expected_code = int(check.get("expected_exit_code", 0))
    problems = []
    if proc.returncode != expected_code:
        problems.append(f"退出码 {proc.returncode}（期望 {expected_code}）")
    expected_contains = check.get("expected_contains")
    if expected_contains and expected_contains not in output:
        problems.append(f"输出未包含 {expected_contains!r}")
    result = "fail" if problems else "pass"
    detail = "；".join(problems) if problems else f"退出码 {proc.returncode} 符合期望"
    return _finish(
        row,
        result,
        detail,
        command_skipped=False,
        exit_code=proc.returncode,
        output_tail=output[-2000:],
        duration_seconds=round(time.monotonic() - started, 2),
    )


def _run_check(
    repo: Path,
    baseline: str,
    check: dict,
    static_only: bool,
    timeout: int,
    mode: str,
) -> dict:
    kind = check["kind"]
    if kind == "protected_path":
        return _run_protected(repo, baseline, check, mode)
    if kind == "ast_signature":
        return _run_signature(repo, check)
    if kind == "ast_forbidden_call":
        return _run_forbidden_call(repo, check)
    if kind == "regex_forbidden":
        return _run_regex(repo, check, forbidden=True)
    if kind == "regex_required":
        return _run_regex(repo, check, forbidden=False)
    if kind == "command":
        return _run_command(repo, check, static_only, timeout)
    raise GuardRunError(f"不支持的检查类型: {kind}")


def _assert_guard_ready(guard: dict) -> None:
    seen = set()
    for check in guard["checks"]:
        check_id = check["check_id"]
        if check_id in seen:
            raise GuardRunError(f"check_id 重复: {check_id}")
        seen.add(check_id)
        if check["kind"] not in SUPPORTED_CHECK_KINDS:
            raise GuardRunError(f"不支持的检查类型: {check['kind']}")
    protected_targets = {
        check["target"] for check in guard["checks"] if check["kind"] == "protected_path"
    }
    missing = [
        entry["path"]
        for entry in guard["scope"]["protected_paths"]
        if entry["path"] not in protected_targets
    ]
    if missing:
        raise GuardRunError("守卫缺少受保护文件检查: " + ", ".join(missing))


def _write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, dump_json_bytes(report))


def _error_report(guard: dict | None, mode: str, message: str, static_only: bool) -> dict:
    return {
        "report_version": REPORT_VERSION,
        "guard_version": (guard or {}).get("guard_version", GUARD_VERSION),
        "handoff_id": (guard or {}).get("handoff_id", ""),
        "generated_at": now_iso(),
        "mode": mode,
        "commands_run_by": "hook_skipped" if static_only else "user",
        "result": "fail",
        "exit_code": 2,
        "changed_paths": [],
        "checks": [],
        "blocked_reasons": [message],
        "error": message,
    }


def cmd_run(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    static_only = bool(args.static_only)
    guard = None
    try:
        if args.timeout <= 0:
            raise GuardRunError("--timeout 必须大于 0")
        guard = _load_guard_doc(Path(args.guard))
        _verify_handoff_binding(
            Path(args.guard),
            guard,
            allow_detached=bool(getattr(args, "allow_detached_guard", False)),
        )
        repo = _resolve_repo(Path(args.repo))
        baseline = guard["baseline_commit"]
        if not commit_exists(repo, baseline):
            raise GuardRunError(f"基线提交不存在: {baseline}")
        _assert_guard_ready(guard)
        changed = _changed_paths(repo, args.mode)
        checks = [_run_scope(guard, changed, args.mode)]
        for check in guard["checks"]:
            checks.append(
                _run_check(repo, baseline, check, static_only, args.timeout, args.mode)
            )
    except (GuardError, GuardRunError, GitError, OSError) as exc:
        report = _error_report(guard, args.mode, str(exc), static_only)
        try:
            _write_report(report_path, report)
        except OSError as write_exc:
            print(f"GUARD RUN FAILED: {exc}; 报告写入失败: {write_exc}", file=sys.stderr)
            return 2
        print(f"GUARD RUN FAILED: {exc}", file=sys.stderr)
        print("report       ", report_path)
        return 2

    failed = [row for row in checks if row["result"] == "fail"]
    skipped = [row for row in checks if row["result"] == "skipped"]
    report = {
        "report_version": REPORT_VERSION,
        "guard_version": guard["guard_version"],
        "handoff_id": guard["handoff_id"],
        "generated_at": now_iso(),
        "mode": args.mode,
        "commands_run_by": "hook_skipped" if static_only else "user",
        "result": "fail" if failed else "pass",
        "exit_code": 1 if failed else 0,
        "changed_paths": changed,
        "commands_to_run": _commands_to_run(guard),
        "checks": checks,
        "blocked_reasons": [
            f"{row['check_id']} {row['kind']} {row['target']}: {row['detail']}"
            for row in failed
        ],
    }
    if static_only:
        report["command_checks_skipped"] = len(skipped)
    try:
        _write_report(report_path, report)
    except OSError as exc:
        print(f"GUARD RUN FAILED: 报告写入失败: {exc}", file=sys.stderr)
        return 2
    print("GUARD RUN " + ("PASS" if not failed else "FAIL"))
    print("mode         ", args.mode)
    print("changed      ", len(changed))
    print("checks       ", len(checks), "failed", len(failed), "skipped", len(skipped))
    if failed:
        print("failed       ", ", ".join(row["check_id"] for row in failed))
    print("report       ", report_path)
    return 0 if not failed else 1


def cmd_compile(args: argparse.Namespace) -> int:
    try:
        if args.handoff:
            handoff, handoff_sha = load_handoff_source(Path(args.handoff))
        else:
            handoff, handoff_sha = load_bundle_source(Path(args.bundle))
        guard = compile_guard(handoff, handoff_sha)
    except (GuardError, SchemaValidationError, OSError) as exc:
        print(f"GUARD COMPILE FAILED: {exc}", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    write_atomic(out / "guard.json", dump_json_bytes(guard))
    write_atomic(out / "GUARD.md", render_guard_md(guard, handoff).encode("utf-8"))

    kinds = Counter(check["kind"] for check in guard["checks"])
    print("GUARD COMPILE OK")
    print("handoff      ", guard["handoff_id"])
    print("baseline     ", guard["baseline_commit"])
    print("protected    ", len(guard["scope"]["protected_paths"]))
    print("checks       ", len(guard["checks"]), dict(sorted(kinds.items())))
    print("guard.json   ", out / "guard.json")
    print("GUARD.md     ", out / "GUARD.md")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把 handoff 编译为守卫材料")
    sub = parser.add_subparsers(dest="command", required=True)
    compile_parser = sub.add_parser("compile", help="生成 guard.json 与 GUARD.md")
    source = compile_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--handoff", help="handoff.json 路径")
    source.add_argument("--bundle", help=".agenttransfer 包路径")
    compile_parser.add_argument("--out", required=True, help="输出目录")
    compile_parser.set_defaults(func=cmd_compile)

    run_parser = sub.add_parser("run", help="在工作区运行守卫检查")
    run_parser.add_argument("--repo", required=True, help="Git 工作区根目录")
    run_parser.add_argument("--guard", required=True, help="guard.json 路径")
    run_parser.add_argument("--report", required=True, help="报告输出路径")
    run_parser.add_argument("--mode", required=True, choices=["workspace", "staged"])
    run_parser.add_argument(
        "--static-only",
        action="store_true",
        help="只跑静态检查；命令检查记为 skipped，不记为 pass",
    )
    run_parser.add_argument("--timeout", type=int, default=120, help="单条命令超时秒数")
    run_parser.add_argument(
        "--allow-detached-guard",
        action="store_true",
        help="允许 guard.json 旁没有 handoff.json；默认 fail-closed",
    )
    run_parser.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
