"""Shared primitives for AgentTransfer phase 2.

Read-only Git helpers, snapshot fingerprinting, bundle path rules and
human-readable handoff rendering. Imported by build_sample.py,
agenttransfer.py and the verification scripts.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))
SNAPSHOT_COVERS = [
    "baseline_commit",
    "root_commit",
    "staged_patch",
    "unstaged_patch",
    "selected_untracked_files",
    "selected_sessions",
]
GIT_FLAGS = [
    "-c", "core.quotepath=false",
    "-c", "core.autocrlf=false",
    "-c", "core.safecrlf=false",
    "-c", "color.ui=false",
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "core.pager=cat",
]


class GitError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_json(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def tagged_digest(obj) -> str:
    return "sha256:" + sha256_bytes(canonical_json(obj))


def git_env() -> dict:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git(
    repo: Path,
    *args: str,
    binary: bool = False,
    check: bool = True,
    env_extra: dict | None = None,
) -> bytes | str:
    env = git_env()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *GIT_FLAGS, *args],
        cwd=str(repo),
        capture_output=True,
        env=env,
    )
    if check and proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed in {repo}: "
            + proc.stderr.decode("utf-8", "replace").strip()
        )
    if binary:
        return proc.stdout
    return proc.stdout.decode("utf-8", "replace")


def git_ok(repo: Path, *args: str) -> bool:
    proc = subprocess.run(
        ["git", *GIT_FLAGS, *args],
        cwd=str(repo),
        capture_output=True,
        env=git_env(),
    )
    return proc.returncode == 0


def git_output(repo: Path, *args: str) -> str:
    return str(run_git(repo, *args)).strip()


def normalize_remote(url: str | None) -> str | None:
    if not url:
        return None
    value = url.strip()
    if not value:
        return None
    # scp-like syntax: git@host:org/repo.git
    match = re.match(r"^(?P<user>[^@/]+)@(?P<host>[^:/]+):(?P<path>.+)$", value)
    if match and "://" not in value:
        value = f"https://{match.group('host')}/{match.group('path')}"
    value = re.sub(r"^ssh://(?:[^@/]+@)?", "https://", value)
    value = re.sub(r"^git://", "https://", value)
    value = re.sub(r"^http://", "https://", value)
    value = re.sub(r"\.git$", "", value)
    value = value.rstrip("/")
    # Lowercase scheme and host only; keep repository path case.
    value = re.sub(
        r"^(https://)([^/]+)",
        lambda m: m.group(1) + m.group(2).lower(),
        value,
    )
    return value


def repo_info(repo: Path) -> dict:
    toplevel = Path(git_output(repo, "rev-parse", "--show-toplevel")).resolve()
    head = git_output(repo, "rev-parse", "HEAD")
    roots = [line.strip() for line in str(run_git(repo, "rev-list", "--max-parents=0", "HEAD")).splitlines() if line.strip()]
    branch = git_output(repo, "rev-parse", "--abbrev-ref", "HEAD")
    origin = None
    if git_ok(repo, "remote", "get-url", "origin"):
        origin = git_output(repo, "remote", "get-url", "origin")
    return {
        "toplevel": toplevel,
        "head": head,
        "root_commits": sorted(roots),
        "root_commit_sha": sorted(roots)[0] if roots else None,
        "branch": branch,
        "remote": origin,
        "remote_normalized": normalize_remote(origin),
    }


def commit_exists(repo: Path, sha: str) -> bool:
    return git_ok(repo, "cat-file", "-e", f"{sha}^{{commit}}")


_STATUS_ESCAPE = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}


def _unquote_status_path(raw: str) -> str:
    if not (raw.startswith('"') and raw.endswith('"')):
        return raw
    body = raw[1:-1]
    out = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in _STATUS_ESCAPE:
                out.append(_STATUS_ESCAPE[nxt])
                i += 2
                continue
            if nxt.isdigit() and i + 3 < len(body) and body[i + 2].isdigit() and body[i + 3].isdigit():
                out.append(chr(int(body[i + 1 : i + 4], 8)))
                i += 4
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_status_z(data: bytes) -> list[dict]:
    """Parse `git status --porcelain=v1 -z --untracked-files=all`."""
    tokens = data.split(b"\0")
    entries = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token:
            i += 1
            continue
        text = token.decode("utf-8", "replace")
        if len(text) < 3:
            i += 1
            continue
        x, y = text[0], text[1]
        path = _unquote_status_path(text[3:])
        orig_path = None
        if x in "RC" or y in "RC":
            if i + 1 < len(tokens):
                orig_path = _unquote_status_path(tokens[i + 1].decode("utf-8", "replace"))
                i += 1
        entries.append({"x": x, "y": y, "path": path, "orig_path": orig_path})
        i += 1
    return entries


def status_sets(repo: Path) -> dict:
    data = run_git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", binary=True)
    entries = parse_status_z(data)
    staged, unstaged, untracked = set(), set(), set()
    for entry in entries:
        x, y, path = entry["x"], entry["y"], entry["path"]
        if x == "?" and y == "?":
            untracked.add(path)
            continue
        if x not in " ?":
            staged.add(path)
        if y not in " ?":
            unstaged.add(path)
    return {
        "entries": entries,
        "staged": sorted(staged),
        "unstaged": sorted(unstaged),
        "untracked": sorted(untracked),
    }


def parse_name_status_z(repo: Path, *diff_args: str) -> list[dict]:
    data = run_git(repo, "diff", *diff_args, "--name-status", "-z", binary=True)
    tokens = data.split(b"\0")
    rows = []
    i = 0
    while i < len(tokens):
        status = tokens[i].decode("utf-8", "replace")
        if not status:
            i += 1
            continue
        if status[0] in "RC":
            old = tokens[i + 1].decode("utf-8", "replace")
            new = tokens[i + 2].decode("utf-8", "replace")
            rows.append({"status": status, "path": new, "orig_path": old})
            i += 3
        else:
            path = tokens[i + 1].decode("utf-8", "replace")
            rows.append({"status": status, "path": path, "orig_path": None})
            i += 2
    return rows


def change_type(status: str) -> str:
    return {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "added"}.get(
        status[:1], "modified"
    )


def has_non_ascii(path: str) -> bool:
    return any(ord(ch) > 127 for ch in path)


def patch_metadata(repo: Path, cached: bool) -> tuple[bytes, list[dict]]:
    flag = ["--cached"] if cached else []
    patch = run_git(repo, "diff", *flag, "--binary", "--full-index", "--no-color", "--no-ext-diff", binary=True)
    rows = []
    for row in parse_name_status_z(repo, *flag):
        rows.append(
            {
                "path": row["path"],
                "change_type": change_type(row["status"]),
                "is_chinese_path": has_non_ascii(row["path"]),
            }
        )
    return patch, rows


def selected_session_refs(handoff: dict) -> list[dict]:
    refs = []
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            selection = session["selection"]
            if not selection.get("selected"):
                continue
            cutoff = selection.get("cutoff") or {}
            refs.append(
                {
                    "source_id": source["source_id"],
                    "session_id": session["session_id"],
                    "cutoff_kind": cutoff.get("kind", "none"),
                    "cutoff_message_id": cutoff.get("message_id"),
                    "content_fingerprint": session["content_fingerprint"],
                }
            )
    refs.sort(key=lambda item: (item["source_id"], item["session_id"]))
    return refs


def selection_summary(handoff: dict) -> dict:
    auto = manual = excluded = 0
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            if session["selection"].get("selected"):
                if source["access"]["method"] == "auto_read":
                    auto += 1
                else:
                    manual += 1
            else:
                excluded += 1
    return {
        "selected_session_count": auto,
        "selected_manual_entry_count": manual,
        "excluded_count": excluded,
    }


def build_snapshot(
    handoff: dict,
    staged_patch: bytes,
    unstaged_patch: bytes,
    selected_files: list[dict],
    root_commit_sha: str | None,
) -> dict:
    """Snapshot covers everything that must not drift between preview and export."""
    project = handoff["source_and_scope"]["project"]
    baseline = handoff["git_scene"]["baseline_commit"]
    files = sorted(
        (
            {
                "path": item["path"],
                "bytes": len(item["data"]),
                "sha256": sha256_bytes(item["data"]),
            }
            for item in selected_files
        ),
        key=lambda item: item["path"],
    )
    body = {
        "snapshot_version": "agenttransfer.snapshot.v1",
        "handoff_id": handoff["handoff_id"],
        "schema_version": handoff["schema_version"],
        "project_key": project["project_key"],
        "project_identity": project["identity"]["value"],
        "baseline_sha": baseline["sha"],
        "root_commit_sha": root_commit_sha,
        "staged_patch_sha256": sha256_bytes(staged_patch),
        "staged_patch_bytes": len(staged_patch),
        "unstaged_patch_sha256": sha256_bytes(unstaged_patch),
        "unstaged_patch_bytes": len(unstaged_patch),
        "selected_files": files,
        "selected_sessions": selected_session_refs(handoff),
        "selection_summary": selection_summary(handoff),
    }
    return {
        "fingerprint": tagged_digest(body),
        "computed_at": now_iso(),
        "covers": list(SNAPSHOT_COVERS),
        "basis": body,
    }


def read_untracked_files(repo: Path, handoff: dict) -> tuple[list[dict], list[dict]]:
    selected = []
    excluded = []
    for item in handoff["git_scene"]["untracked"]["files"]:
        path = repo / item["path"]
        if not path.exists():
            raise GitError(f"handoff 中的未跟踪文件不存在: {item['path']}")
        data = path.read_bytes()
        entry = {"path": item["path"], "data": data}
        if item.get("selected"):
            selected.append(entry)
        else:
            excluded.append(entry)
    selected.sort(key=lambda item: item["path"])
    return selected, excluded


def verify_scene_against_handoff(repo: Path, handoff: dict) -> list[str]:
    """Return a list of human-readable drift reasons; empty means in sync."""
    errors: list[str] = []
    info = repo_info(repo)
    scene = handoff["git_scene"]
    baseline = scene["baseline_commit"]["sha"]

    if info["head"] != baseline:
        errors.append(f"HEAD {info['head'][:12]} 不等于 handoff 基线 {baseline[:12]}")
    if commit_exists(repo, baseline) is False:
        errors.append(f"本地缺少基线提交 {baseline}")

    declared_root = scene["repository"].get("root_commit_sha")
    if declared_root and info["root_commits"] and declared_root not in info["root_commits"]:
        errors.append(f"仓库根提交 {declared_root[:12]} 不在本地根提交集合中")

    staged_patch, staged_rows = patch_metadata(repo, cached=True)
    unstaged_patch, unstaged_rows = patch_metadata(repo, cached=False)
    if sha256_bytes(staged_patch) != scene["staged"].get("patch_sha256"):
        errors.append("暂存补丁与 handoff 不一致（内容已变化）")
    if sha256_bytes(unstaged_patch) != scene["unstaged"].get("patch_sha256"):
        errors.append("未暂存补丁与 handoff 不一致（内容已变化）")
    if sorted(row["path"] for row in staged_rows) != sorted(
        item["path"] for item in scene["staged"]["files"]
    ):
        errors.append("暂存文件清单与 handoff 不一致")
    if sorted(row["path"] for row in unstaged_rows) != sorted(
        item["path"] for item in scene["unstaged"]["files"]
    ):
        errors.append("未暂存文件清单与 handoff 不一致")

    status = status_sets(repo)
    expected_untracked = sorted(item["path"] for item in scene["untracked"]["files"])
    if status["untracked"] != expected_untracked:
        errors.append(
            "未跟踪文件集合与 handoff 不一致: 本地 "
            + repr(status["untracked"])
            + "，handoff "
            + repr(expected_untracked)
        )

    try:
        selected, _ = read_untracked_files(repo, handoff)
    except GitError as exc:
        errors.append(str(exc))
        selected = []
    for item in selected:
        declared = next(
            (entry for entry in scene["untracked"]["files"] if entry["path"] == item["path"]),
            None,
        )
        if declared and sha256_bytes(item["data"]) != declared["sha256"]:
            errors.append(f"选中文件 {item['path']} 的内容哈希与 handoff 不一致")

    return errors


def write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def rmtree(path: Path) -> None:
    def onerror(func, target, exc_info):
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=onerror)


def safe_rel_path(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or ":" in name:
        return False
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if re.match(r"^[A-Za-z]:", name):
        return False
    return True


def partition_frozen_tests(values) -> tuple[list[str], list[dict]]:
    """Keep safe relative frozen test paths; record the rest without guessing."""
    valid: list[str] = []
    skipped: list[dict] = []
    for index, value in enumerate(values or []):
        if not isinstance(value, str) or not safe_rel_path(value):
            skipped.append(
                {
                    "index": index,
                    "value": str(value)[:200],
                    "reason": "invalid_relative_path",
                }
            )
            continue
        if value not in valid:
            valid.append(value)
    return valid, skipped


AGENTTRANSFER_PROJECTION_PATHS = ("AGENTS.md", ".agenttransfer/agents-md.json")


def is_agenttransfer_projection(path: str) -> bool:
    """Tool-owned projection files; they are not repository changes."""
    value = path.replace("\\", "/").strip("/")
    return value in AGENTTRANSFER_PROJECTION_PATHS


def render_handoff_md(handoff: dict) -> str:
    project = handoff["source_and_scope"]["project"]
    scene = handoff["git_scene"]
    task = handoff["current_task"]
    lines = [
        f"# 接手卡：{project['display_name']}",
        "",
        f"- handoff_id：`{handoff['handoff_id']}`",
        f"- Schema：`{handoff['schema_version']}`",
        f"- 生成时间：{handoff['generated_at']}",
        f"- 数据来源：{handoff['data_origin']}（sample={str(handoff['sample']).lower()}）",
        f"- 项目标识：`{project['project_key']}` · {project['identity']['value']}",
        f"- 基线提交：`{scene['baseline_commit']['short_sha']}` {scene['baseline_commit']['subject']}",
        f"- 仓库根提交：`{(scene['repository'].get('root_commit_sha') or '未记录')[:12]}`",
        "",
        "## 当前任务",
        "",
        f"**{task['title']}**",
        "",
        f"- 状态：{task['status']}",
        f"- 用户已确认：{str(task['confirmed_by_user']).lower()}（{task['confirmed_at']}）",
        "",
        "### 已完成",
        "",
        *[f"- {item}" for item in task["completed"]],
        "",
        "### 剩余",
        "",
        *[f"- {item}" for item in task["remaining"]],
        "",
        f"- 允许改动：{', '.join('`' + p + '`' for p in task['allowed_paths'])}",
        f"- 不得改动：{'；'.join(task['do_not_change'])}",
    ]
    frozen, _ = partition_frozen_tests(task.get("frozen_tests"))
    if frozen:
        lines += [f"- 冻结测试：{', '.join('`' + p + '`' for p in frozen)}"]
    lines += ["", "## 规则", "", "| ID | 状态 | 主题 | 规则 | 证据 |", "|---|---|---|---|---|"]
    for rule in handoff["rules"]:
        eids = ", ".join(ref["evidence_id"] for ref in rule["evidence_refs"])
        status = rule["status"]
        if rule["status"] == "superseded":
            status += f" → {rule['superseded_by_rule_id']}"
        lines.append(f"| {rule['rule_id']} | {status} | {rule['topic']} | {rule['statement']} | {eids} |")
    lines += [
        "",
        "## Git 现场",
        "",
        f"- 应用顺序：{' → '.join(scene['apply_order'])}",
        f"- 暂存 {scene['staged']['file_count']} 个文件："
        + "、".join(f"`{f['path']}`" for f in scene["staged"]["files"]),
        f"- 未暂存 {scene['unstaged']['file_count']} 个文件："
        + "、".join(f"`{f['path']}`" for f in scene["unstaged"]["files"]),
        f"- 选中新文件："
        + "、".join(
            f"`{f['path']}`" for f in scene["untracked"]["files"] if f.get("selected")
        ),
    ]
    excluded = [f["path"] for f in scene["untracked"]["files"] if not f.get("selected")]
    if excluded:
        lines.append(f"- 未选中/不发送：{'、'.join('`' + p + '`' for p in excluded)}")
    lines += ["", "## 依赖", "", f"- 状态：{handoff['dependencies']['status']}"]
    for dep in handoff["dependencies"]["entries"]:
        lines.append(
            f"- {dep['name']}（{dep['kind']}）：configured={dep['verification']['configured']}，"
            f"reachable={dep['verification']['reachable']}，invoked={dep['verification']['invoked']}"
        )
    lines += ["", "## 验证", ""]
    for command in task["verification"]["commands"]:
        lines.append(f"- `{command['command']}` → {command['expected']}")
    lines += ["", "## 来源与范围", ""]
    for source in handoff["source_and_scope"]["sources"]:
        selected = sum(1 for s in source["sessions"] if s["selection"].get("selected"))
        lines.append(
            f"- {source['product']} {source['version']}（{source['distribution']}，{source['mode']}，"
            f"{source['access']['method']}）：选中 {selected} 条"
        )
    lines += ["", "## 证据缺口", ""]
    lines += [f"- {item}" for item in handoff["source_and_scope"]["gaps"]]
    lines += ["", "---", "", "本文件由 AgentTransfer 从 handoff.json 生成；规则原文见 evidence.md。", ""]
    return "\n".join(lines)


def render_evidence_md(handoff: dict) -> str:
    session_index = {}
    for source in handoff["source_and_scope"]["sources"]:
        for session in source["sessions"]:
            session_index[(source["source_id"], session["session_id"])] = (source, session)
    lines = ["# 证据原文", "", f"handoff_id：`{handoff['handoff_id']}`", ""]
    for rule in handoff["rules"]:
        lines += [
            f"## {rule['rule_id']} · {rule['topic']}",
            "",
            f"- 规则：{rule['statement']}",
            f"- 状态：{rule['status']}",
        ]
        if rule["status"] == "superseded":
            lines.append(f"- 已被：{rule['superseded_by_rule_id']}")
        lines.append("")
        for ref in rule["evidence_refs"]:
            source, session = session_index.get((ref["source_id"], ref["session_id"]), (None, None))
            label = source["product"] + " / " + source["version"] if source else ref["source_id"]
            role = ref.get("role", "unknown")
            span = ref["text_span"]
            lines += [
                f"### {ref['evidence_id']}",
                "",
                f"- 来源：{label}",
                f"- 会话：`{ref['session_id']}`",
                f"- 消息：`{ref['message_id']}` · role={role}",
                f"- 位置：text[{span['start']}:{span['end']}]",
            ]
            if ref.get("supplementary"):
                lines.append(f"- 备注：{ref.get('note', '手工摘录，归属未核验')}")
            lines += ["", "> " + ref["quote"].replace("\n", "\n> "), ""]
        lines.append("")
    lines += ["---", "", "点击页面规则时定位到同一段原文；本文件用于接手指令的只读引用。", ""]
    return "\n".join(lines)


def render_instructions_md(handoff: dict, workspace: Path, materials: Path, mode: str) -> str:
    task = handoff["current_task"]
    scene = handoff["git_scene"]
    frozen = task.get("frozen_tests") or []
    commands = "\n".join(f"- `{c['command']}`（预期：{c['expected']}）" for c in task["verification"]["commands"])
    frozen_text = "、".join(f"`{p}`" for p in frozen) if frozen else "（无）"
    return f"""# 接手指令（复制到新的 TRAE 会话）

你正在接手项目「{handoff['source_and_scope']['project']['display_name']}」。

可读材料目录（只读，不参与提交）：
`{materials.as_posix()}`

可接手的代码目录：
`{workspace.as_posix()}`
（恢复模式：{mode}；基线：`{scene['baseline_commit']['short_sha']}`）

请先只读核对，不要先改代码：

1. 打开 `handoff.md`，说清当前任务、已完成/剩余、允许改动范围和不得改动项。
2. 打开 `evidence.md`，核对关键规则原文；旧规则/已放弃方案不得重新启用。
3. 核对 Git 现场：暂存 {scene['staged']['file_count']} 个文件、未暂存 {scene['unstaged']['file_count']} 个文件、选中新文件 {sum(1 for f in scene['untracked']['files'] if f.get('selected'))} 个。
4. 不得修改冻结测试：{frozen_text}。
5. 保留 A 的半成品，只完成剩余任务；不要改 `data/reservations.json`，不要改公共接口签名。

验证命令（先向用户说明，再执行）：

{commands}

完成后报告：修改文件、测试命令与实际退出码、首次提交 SHA。若材料与工作区不一致，停止并说明具体缺项。
"""


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
